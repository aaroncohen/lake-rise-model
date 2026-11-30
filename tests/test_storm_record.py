"""Storm-truth records + offline scoring. Pure: no network."""

from datetime import datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

from lake_rise import model, storm_record as SR
from lake_rise.artifact import StopLogSetting, load_artifact
from lake_rise.cli import app
from lake_rise.geometry import control_elev_for_stop_logs

runner = CliRunner()


def _self_truth_record(art, label="synthetic", perturb_truth=0.0) -> SR.StormRecord:
    """Build a StormRecord whose 'observed' gauge IS the model's own forward trajectory
    (optionally offset by ``perturb_truth`` ft), so scoring the same artifact gives ~0 error."""
    control = control_elev_for_stop_logs(art, art.stop_logs.seasonal_default(True))
    rain_start = datetime(2026, 3, 1, tzinfo=timezone.utc)
    t0 = rain_start + timedelta(hours=24)
    now = t0 + timedelta(hours=24)
    rain = [0.05] * 24 + [0.1] * 24
    state, _ = model.hindcast(art, rain[:24], h0=control.spill_start_ft, start=rain_start, control_elev=control)
    state.h = control.spill_start_ft
    _, recs = model.run(art, state, rain[24:], start=t0, control_elev=control)
    truth = {t0.isoformat(): round(control.spill_start_ft + perturb_truth, 3)}
    truth.update({r.t.isoformat(): round(r.h + perturb_truth, 3) for r in recs})
    return SR.StormRecord(
        label=label, captured_at=now.isoformat(), source="synthetic", notes="model self-truth",
        rain_start=rain_start.isoformat(), rain_hourly=rain, level_by_hour=truth,
        t0=t0.isoformat(), now=now.isoformat(), control_elev=control.spill_start_ft,
        stop_log_count=3, aux_stop_log_count=2, stop_log_unit="per_spillway",
    )


def test_storm_record_roundtrip(art, tmp_path):
    rec = _self_truth_record(art)
    p = tmp_path / "s.json"
    SR.save(rec, p)
    assert SR.load(p) == rec


def test_score_reproduces_self_truth_and_is_artifact_sensitive(art):
    rec = _self_truth_record(art)
    m_same = SR.score(art, rec)["metrics"]
    assert m_same["rmse_ft"] == pytest.approx(0.0, abs=1e-6)      # model predicts its own truth
    perturbed = load_artifact()
    perturbed.hspf.PERC_coeff = 0.15                              # move a tunable parameter
    m_diff = SR.score(perturbed, rec)["metrics"]
    assert m_diff["rmse_ft"] > m_same["rmse_ft"]                  # scoring reacts to the artifact


def test_score_dataset_aggregate(art):
    recs = [_self_truth_record(art, "a"), _self_truth_record(art, "b", perturb_truth=0.05)]
    out = SR.score_dataset(art, recs)
    assert out["aggregate"]["n_records"] == 2
    assert out["aggregate"]["n_scored"] == 2
    assert out["aggregate"]["mean_rmse_ft"] >= 0.0
    assert {s["label"] for s in out["per_storm"]} == {"a", "b"}


def test_load_dataset_reads_a_directory(art, tmp_path):
    SR.save(_self_truth_record(art, "one"), tmp_path / "one.json")
    SR.save(_self_truth_record(art, "two"), tmp_path / "two.json")
    (tmp_path / "not-a-record.json").write_text("{}")            # junk is skipped, not fatal
    labels = {r.label for r in SR.load_dataset(tmp_path)}
    assert labels == {"one", "two"}


def test_cli_backtest_offline_scores_a_record(art, tmp_path):
    SR.save(_self_truth_record(art, "cli-storm"), tmp_path / "storm.json")
    result = runner.invoke(app, ["backtest-offline", str(tmp_path / "storm.json")])
    assert result.exit_code == 0
    assert "cli-storm" in result.stdout
    assert "RMSE" in result.stdout


def test_cli_backtest_offline_scores_a_directory(art, tmp_path):
    SR.save(_self_truth_record(art, "s1"), tmp_path / "s1.json")
    SR.save(_self_truth_record(art, "s2"), tmp_path / "s2.json")
    result = runner.invoke(app, ["backtest-offline", str(tmp_path)])
    assert result.exit_code == 0
    assert "aggregate" in result.stdout


def test_cli_backtest_offline_missing_path_fails(tmp_path):
    result = runner.invoke(app, ["backtest-offline", str(tmp_path / "nope.json")])
    assert result.exit_code == 1


def test_from_archive_freezes_spinup_evaporation_and_scores_offline(art):
    """An archive capture carries the T0 replay state and the recorded evaporation, and scores
    like any other record -- no HA, no retention deadline."""
    from datetime import datetime, timedelta, timezone

    from lake_rise.calibration.archive import ContinuousRecord, HourSample

    start = datetime(2026, 9, 1, tzinfo=timezone.utc)
    t0 = start + timedelta(days=40)
    end = t0 + timedelta(hours=48)
    samples = []
    for i in range(int((end - start).total_seconds() // 3600) + 24):   # whole local days, as the CLI loads
        t = start + timedelta(hours=i)
        samples.append(HourSample(hour=t.isoformat(), elev_ft=338.9, rain_in=0.0,
                                  air_temp_f=55.0, air_temp_raw_f=59.0, rh_pct=70.0, wind_mph=2.0,
                                  water_temp_f=57.0))
    rec = SR.from_archive(art, ContinuousRecord(samples=samples), t0, end, label="arch")
    assert rec.source == "archive" and rec.spinup_state is not None
    assert rec.spinup_state.history_days >= 39
    assert rec.lake_evap_in_per_day and all(v is not None for v in rec.lake_evap_in_per_day)
    assert len(rec.lake_evap_in_per_day) == 48
    res = SR.score(art, rec)
    assert res["gw_seed_source"] == "assimilated" and res["metrics"]["rmse_ft"] is not None


def test_from_archive_uses_the_recorded_stop_log_count(art):
    """The count archived at T0 beats the seasonal default (Oct 11 -> 1 log); an archived board
    count (before the helper switched to logs) converts; an explicit override still wins."""
    from datetime import datetime, timedelta, timezone

    from lake_rise.calibration.archive import ContinuousRecord, HourSample

    start = datetime(2026, 9, 1, tzinfo=timezone.utc)
    t0 = start + timedelta(days=40)
    end = t0 + timedelta(hours=24)
    rec = ContinuousRecord(samples=[
        HourSample(hour=(start + timedelta(hours=i)).isoformat(), elev_ft=338.9, rain_in=0.0,
                   stop_log_count=3)            # 3 boards, recorded before the switch
        for i in range(int((end - start).total_seconds() // 3600) + 1)])
    captured = SR.from_archive(art, rec, t0, end, label="a")
    # 3 boards = 2 EAP logs = main 3 / aux 2, frozen per spillway.
    assert (captured.stop_log_count, captured.aux_stop_log_count, captured.stop_log_unit) == (3, 2, "per_spillway")
    assert SR.record_stop_logs(art, captured) == StopLogSetting(3, 2)
    over = SR.from_archive(art, rec, t0, end, label="a", stop_logs=StopLogSetting(2, 0))
    assert SR.record_stop_logs(art, over) == StopLogSetting(2, 0)
    # A record of boards from before the switch replays as logs.
    legacy = captured.model_copy(update={"stop_log_count": 3, "stop_log_unit": "boards",
                                         "aux_stop_log_count": None})
    assert SR.record_stop_logs(art, legacy) == StopLogSetting(3, 2)


@pytest.mark.parametrize("update, setting", [
    ({"stop_log_count": 3, "stop_log_unit": "boards"}, StopLogSetting(3, 2)),     # 3 boards = 2 logs
    ({"stop_log_count": 1, "stop_log_unit": "boards"}, StopLogSetting(2, 0)),
    ({"stop_log_count": 1, "stop_log_unit": "logs"}, StopLogSetting(2, 1)),
    ({"stop_log_count": 3, "stop_log_unit": "logs"}, StopLogSetting(4, 3)),
    ({"stop_log_count": 3, "aux_stop_log_count": 1, "stop_log_unit": "per_spillway"}, StopLogSetting(3, 1)),
    ({"stop_log_count": 3, "aux_stop_log_count": None, "stop_log_unit": "per_spillway"}, StopLogSetting(3, 2)),
    ({"stop_log_count": 2, "aux_stop_log_count": 1, "stop_log_unit": "per_spillway", "main_blocked": True},
     StopLogSetting(2, 1, True)),
    ({"stop_log_count": None, "stop_log_unit": "per_spillway"}, StopLogSetting(2, 1)),   # Mar 2: winter default
])
def test_a_records_setting_reads_every_unit(art, update, setting):
    rec = _self_truth_record(art).model_copy(update=update)
    assert SR.record_stop_logs(art, rec) == setting


def test_a_per_spillway_record_round_trips_and_replays_its_crests(art, tmp_path):
    rec = _self_truth_record(art).model_copy(update={"stop_log_count": 2, "aux_stop_log_count": 0,
                                                     "main_blocked": True})
    p = tmp_path / "s.json"
    SR.save(rec, p)
    back = SR.load(p)
    assert back == rec and SR.record_stop_logs(art, back) == StopLogSetting(2, 0, True)
    # The blocked main changes the replay: the record no longer matches its own (open) truth.
    assert SR.score(art, back)["metrics"]["rmse_ft"] > SR.score(art, _self_truth_record(art))["metrics"]["rmse_ft"]


def test_from_archive_freezes_the_archived_aux_count_and_blocked_switch(art):
    """In the per-spillway era the archived aux helper and blocked switch at T0 are what the
    record freezes; before it the aux reading is ignored (the EAP count sets both)."""
    from lake_rise.calibration.archive import ContinuousRecord, HourSample

    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    t0 = start + timedelta(days=40)
    end = t0 + timedelta(hours=24)
    rec = ContinuousRecord(samples=[
        HourSample(hour=(start + timedelta(hours=i)).isoformat(), elev_ft=338.9, rain_in=0.0,
                   stop_log_count=3, aux_stop_log_count=1, main_blocked=True)
        for i in range(int((end - start).total_seconds() // 3600) + 1)])
    eap = art.model_copy(update={"stop_logs": art.stop_logs.model_copy(
        update={"main_counts_from": None})})
    eap_era = SR.from_archive(eap, rec, t0, end, label="a")
    assert SR.record_stop_logs(eap, eap_era) == StopLogSetting(4, 3, True)        # 3 EAP logs
    per = art.model_copy(update={"stop_logs": art.stop_logs.model_copy(
        update={"main_counts_from": start})})
    captured = SR.from_archive(per, rec, t0, end, label="a")
    assert (captured.stop_log_count, captured.aux_stop_log_count, captured.main_blocked) == (3, 1, True)
    assert SR.record_stop_logs(per, captured) == StopLogSetting(3, 1, True)
