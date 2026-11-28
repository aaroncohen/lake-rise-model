"""Rain read before the gauge's gains were set is scaled once, wherever it enters."""

from datetime import datetime, timedelta, timezone

import pytest

from lake_rise import rain_correction as RC
from lake_rise.calibration import archive as A

U = timezone.utc


def test_hours_before_the_cutover_are_scaled_by_their_total_and_later_ones_are_not(art):
    cut = art.piezo_rain_correction.applies_before
    hours = [cut - timedelta(hours=2), cut - timedelta(hours=1), cut + timedelta(hours=1)]
    out = RC.correct_hourly(art, hours, [0.01, 0.40, 0.40])
    assert out[0] == pytest.approx(0.01 * 0.69)        # light hour
    assert out[1] == pytest.approx(0.40 * 0.58)        # heavy hour
    assert out[2] == 0.40                               # the gateway already corrected it
    assert RC.correct_hourly(art, hours, [None, 0.0, None]) == [None, 0.0, None]


def _shard_with(art, tmp_path, hours_back, rain_in):
    cut = art.piezo_rain_correction.applies_before
    h = (cut - timedelta(hours=hours_back)).replace(minute=0, second=0, microsecond=0)
    A.append_samples([A.HourSample(hour=h.isoformat(), rain_in=rain_in, elev_ft=339.0)], tmp_path)
    return h


def test_the_archive_correction_never_scales_an_hour_twice(art, tmp_path):
    """Re-running, or re-running after an interruption, gives the same archive as one run:
    corrected values always come from the kept raw copy."""
    _shard_with(art, tmp_path, 72, 0.40)
    _shard_with(art, tmp_path, 120, 0.04)
    RC.correct_archive(art, tmp_path, apply=True)
    once = [s.rain_in for s in A.load(tmp_path).samples]
    assert once == [pytest.approx(0.04 * 0.67), pytest.approx(0.40 * 0.58)]
    RC.correct_archive(art, tmp_path, apply=True)                   # a repeat run
    (tmp_path / RC.MARKER).unlink()                                  # an interrupted run's state
    RC.correct_archive(art, tmp_path, apply=True)
    assert [s.rain_in for s in A.load(tmp_path).samples] == once     # the marker isn't a shard


def test_hours_appended_after_the_correction_are_left_alone(art, tmp_path):
    h = _shard_with(art, tmp_path, 3, 0.40)
    RC.correct_archive(art, tmp_path, apply=True)
    later = h + timedelta(hours=1)                                    # same day, appended later
    A.append_samples([A.HourSample(hour=later.isoformat(), rain_in=0.30, elev_ft=339.0)], tmp_path)
    RC.correct_archive(art, tmp_path, apply=True)
    rains = {s.hour: s.rain_in for s in A.load(tmp_path).samples}
    assert rains[h.isoformat()] == pytest.approx(0.40 * 0.58)
    assert rains[later.isoformat()] == 0.30


def test_rain_from_home_assistant_is_corrected_on_the_way_in(art, monkeypatch):
    """The HA statistics backfill (one of the places HA rain enters) applies the correction."""
    import httpx

    from lake_rise.settings import HAConfig
    from lake_rise.sources.live_ha import LiveHASource

    corr = art.piezo_rain_correction.model_copy(
        update={"applies_before": datetime.now(U) + timedelta(days=1)})   # every hour is "before"
    src = LiveHASource(art.model_copy(update={"piezo_rain_correction": corr}),
                       HAConfig(base_url="http://test", token="x"),
                       client=httpx.Client(base_url="http://test"))
    monkeypatch.setattr(src, "_get_statistics", lambda sid, start, end: [
        {"start": start.timestamp() * 1000, "change": 0.40}])
    assert src.statistics_rain_samples(days=1)[0].rain_in == pytest.approx(0.40 * 0.58)


def test_the_live_trailing_rain_is_corrected_before_the_cutover(art, monkeypatch):
    """The hindcast's trailing rain (the live forecast's main rain input) is corrected, and its
    raw total is returned for comparing with the gauge's own monthly accumulator."""
    import httpx

    from lake_rise.settings import HAConfig
    from lake_rise.sources.live_ha import LiveHASource

    now = datetime.now(U).replace(minute=30, second=0, microsecond=0)
    corr = art.piezo_rain_correction.model_copy(update={"applies_before": now + timedelta(days=1)})
    src = LiveHASource(art.model_copy(update={"piezo_rain_correction": corr}),
                       HAConfig(base_url="http://test", token="x"),
                       client=httpx.Client(base_url="http://test"))
    two_h = now.replace(minute=0) - timedelta(hours=2)
    rows = [{"state": "0.0", "last_changed": (two_h - timedelta(days=11)).isoformat()},
            {"state": "0.0", "last_changed": two_h.isoformat()},
            {"state": "0.4", "last_changed": (two_h + timedelta(minutes=30)).isoformat()}]
    monkeypatch.setattr(src, "_get_history", lambda entity, start, end: rows)
    series, degraded, raw = src._trailing_rain(now)
    assert raw == pytest.approx(0.4)
    assert sum(series) == pytest.approx(0.4 * 0.58)
