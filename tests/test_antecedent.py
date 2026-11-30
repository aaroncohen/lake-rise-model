"""Antecedent groundwater inference: recover S_agw from an observed rain-free recession.

The strongest check is a round-trip: run the real model forward with zero rain from a known
groundwater state, feed the resulting (hour, elev, rain=0) trajectory back into
``infer_s_agw``, and confirm it recovers the model's groundwater storage at the anchor. That
exercises the exact water-balance / recession-inversion the seeding relies on."""

from datetime import datetime, timedelta, timezone

import pytest

from lake_rise import antecedent, model
from lake_rise.calibration.archive import ContinuousRecord, HourSample
from lake_rise.geometry import control_elev_for_stop_logs


def _recession(art, *, s_agw0, hours, control_elev, h0=339.9):
    """Drive the model forward with zero rain from a chosen groundwater state; return the
    observation tuples plus the model's own final-hour groundwater storage (the truth)."""
    state = model.initial_state(art, h0=h0, sm0=0.5, s_if0=0.0, s_agw0=s_agw0, month=7)
    start = datetime(2026, 7, 1, tzinfo=timezone.utc)
    _, recs = model.run(art, state, [0.0] * hours, start=start, control_elev=control_elev)
    obs = [(r.t, r.h, 0.0) for r in recs]
    return obs, recs[-1].s_agw, recs[-1].t


def test_roundtrip_recovers_model_groundwater_state(art):
    control = control_elev_for_stop_logs(art, art.stop_logs.seasonal_default(True))
    obs, truth_s_agw, anchor = _recession(art, s_agw0=0.30, hours=200, control_elev=control)

    seed = antecedent.infer_s_agw(art, obs, at=anchor, control_elev=control)
    assert seed is not None
    # Recover the store at the anchor to within ~8% (quadratic local-rate fit).
    assert abs(seed.s_agw_in - truth_s_agw) / truth_s_agw < 0.08
    assert seed.baseflow_cfs > 0.0
    assert seed.evidence["recession_hours"] >= 72


def test_roundtrip_across_seed_levels(art):
    """A higher antecedent store must invert to a higher inferred seed (monotone)."""
    control = control_elev_for_stop_logs(art, art.stop_logs.seasonal_default(True))
    seeds = []
    for s0 in (0.15, 0.30, 0.55):
        obs, _truth, anchor = _recession(art, s_agw0=s0, hours=200, control_elev=control)
        seed = antecedent.infer_s_agw(art, obs, at=anchor, control_elev=control)
        assert seed is not None
        seeds.append(seed.s_agw_in)
    assert seeds[0] < seeds[1] < seeds[2]


def test_none_when_recession_too_short(art):
    control = control_elev_for_stop_logs(art, art.stop_logs.seasonal_default(True))
    obs, _truth, anchor = _recession(art, s_agw0=0.30, hours=40, control_elev=control)
    assert antecedent.infer_s_agw(art, obs, at=anchor, control_elev=control) is None


def test_none_when_recent_rain_breaks_the_run(art):
    """Rain inside the trailing window truncates the rain-free run below the gate -> None
    (we must not read interflow rise as baseflow)."""
    control = control_elev_for_stop_logs(art, art.stop_logs.seasonal_default(True))
    obs, _truth, anchor = _recession(art, s_agw0=0.30, hours=200, control_elev=control)
    # Drop 0.5 in of rain 24 h before the anchor: the clean run ending at the anchor is now
    # only ~24 h, below min_recession_hours.
    obs = [(t, e, (0.5 if (anchor - t).total_seconds() / 3600.0 == 24 else 0.0)) for t, e, _ in obs]
    assert antecedent.infer_s_agw(art, obs, at=anchor, control_elev=control) is None


def test_none_when_recession_is_noise_dominated(art):
    """A recession buried in gauge noise (poor fit) must not seed off noise -> None."""
    import random

    control = control_elev_for_stop_logs(art, art.stop_logs.seasonal_default(True))
    obs, _truth, anchor = _recession(art, s_agw0=0.30, hours=200, control_elev=control)
    rng = random.Random(0)
    noisy = [(t, e + rng.uniform(-0.08, 0.08), r) for t, e, r in obs]   # ~0.05 ft RMS jitter
    assert antecedent.infer_s_agw(art, noisy, at=anchor, control_elev=control) is None


def _synthetic_record(art, control, *, s_agw0, hours, rain=None, month=9, h0=339.75, sm0=0.5):
    """A model run turned into a ContinuousRecord (rain aligned so rain[i] drove hour i)."""
    from lake_rise.calibration.archive import ContinuousRecord, HourSample
    rain = rain if rain is not None else [0.0] * hours
    state = model.initial_state(art, h0=h0, sm0=sm0, s_if0=0.0, s_agw0=s_agw0, month=month)
    start = datetime(2026, month, 1, tzinfo=timezone.utc)
    _, recs = model.run(art, state, rain, start=start, control_elev=control)
    samples = [HourSample(hour=start.isoformat(), elev_ft=round(h0, 3), rain_in=rain[0])]
    for i, r in enumerate(recs):
        samples.append(HourSample(hour=r.t.isoformat(), elev_ft=round(r.h, 3),
                                  rain_in=(rain[i + 1] if i + 1 < len(rain) else 0.0)))
    return ContinuousRecord(samples=samples), recs


def test_estimate_state_recovers_end_state_after_the_drainage_window(art):
    """Over a > 5-half-life record with periodic storms, the seasonal seed has drained and the
    assimilated T0 groundwater tracks the model's true end state within ~20%."""
    control = control_elev_for_stop_logs(art, art.stop_logs.seasonal_default(True))
    days = round(5.7 * antecedent.groundwater_half_life_days(art))   # > 5 half-lives
    hours = days * 24
    rain = [0.0] * hours
    for d0 in range(6, days, 11):                        # a storm every ~11 days
        for h in range(d0 * 24, d0 * 24 + 16):
            rain[h] = 0.10
    rec, recs = _synthetic_record(art, control, s_agw0=0.5, hours=hours, rain=rain, month=3,
                                  sm0=art.hspf.LZSN_in / 3)      # a third full
    est = antecedent.estimate_state(art, rec, recs[-1].t, control)
    assert est is not None
    # ~15 %, loosened to 20 % with the 8-in soil store (2026-11-28): the seed's wetter spring soil
    # percolates longer before the two runs' soils converge, and groundwater remembers it.
    assert abs(est.state.s_agw - recs[-1].s_agw) / recs[-1].s_agw < 0.20


def test_estimate_state_blends_seasonal_to_historical_smoothly(art):
    """No abrupt regime switch: the estimator engages on *any* usable history (leaning on the
    seasonal seed when short), and as dry history accumulates the seed drains -- so groundwater
    falls monotonically toward the drained truth."""
    from lake_rise.calibration.archive import ContinuousRecord

    control = control_elev_for_stop_logs(art, art.stop_logs.seasonal_default(True))
    full, recs = _synthetic_record(art, control, s_agw0=0.20, hours=120 * 24, month=6, sm0=1.0, h0=339.85)
    at = recs[-1].t

    def est_with(n_days):
        sub = [s for s in full.samples
               if datetime.fromisoformat(s.hour) >= at - timedelta(days=n_days)]
        e = antecedent.estimate_state(art, ContinuousRecord(samples=sub), at, control)
        assert e is not None                              # always engages when data exists
        return e

    short, mid, long = est_with(10), est_with(45), est_with(90)
    assert short.state.s_agw > mid.state.s_agw > long.state.s_agw     # more dry history -> more drained
    assert long.state.s_agw < art.seasonal_agw_default(at.month)      # seed largely gone by then


def test_estimate_state_caps_lookback_and_drains_the_seed(art):
    """Beyond the cap (default 8 half-lives ≈ 182 d) the lookback stops growing and the seasonal
    seed has drained to ~nothing -- so at/past the cap we don't rely on the seasonal prior."""
    control = control_elev_for_stop_logs(art, art.stop_logs.seasonal_default(True))
    days = round(antecedent.groundwater_half_life_days(art) * antecedent.DEFAULT_CAP_HALF_LIVES) + 20
    hours = days * 24                                     # past the cap
    rain = [0.0] * hours
    for d0 in range(6, days, 12):                         # periodic storms (realistic multi-month)
        for h in range(d0 * 24, d0 * 24 + 14):
            rain[h] = 0.08
    rec, recs = _synthetic_record(art, control, s_agw0=0.4, hours=hours, rain=rain, month=3, sm0=1.5)
    est = antecedent.estimate_state(art, rec, recs[-1].t, control)
    assert est is not None
    assert abs(est.evidence["history_days"] - est.evidence["cap_days"]) <= 1.0   # lookback capped
    assert est.evidence["seasonal_seed_residual"] < 0.02     # seed effectively gone at the cap

    # The cap is a parameter: a shorter cap reads less history.
    shorter = antecedent.estimate_state(art, rec, recs[-1].t, control, cap_half_lives=4.0)
    assert shorter.evidence["history_days"] < est.evidence["history_days"]


def test_backtest_state0_lowers_forecast_vs_undrained_seasonal_seed(art):
    """End-to-end: after a long dry stretch the true groundwater is nearly drained, so seeding the
    backtest from the assimilated state tracks the (flat) gauge, where an undrained seasonal seed
    drifts the forward run up. This is the dry-backtest drift the feature exists to fix."""
    from lake_rise import backtest
    from lake_rise.hourly import floor_hour

    control = control_elev_for_stop_logs(art, art.stop_logs.seasonal_default(True))
    rec, recs = _synthetic_record(art, control, s_agw0=0.06, hours=150 * 24, month=7, sm0=0.5, h0=339.75)
    level_by_hour = {r.t: r.h for r in recs}
    rain_hourly = [0.0] * len(recs)
    start = recs[0].t - timedelta(hours=1)
    t0, now = recs[130 * 24].t, recs[-1].t               # >= 130 d of history before T0

    est = antecedent.estimate_state(art, rec, t0, control)
    assert est is not None

    def net_pred(state0):
        res = backtest.run_backtest(art, rain_hourly, floor_hour(start), level_by_hour,
                                    t0, now, control, state0=state0)
        p = [x["elevation"] for x in res["predicted"]]
        a = [x["elevation"] for x in res["actual"]]
        return p[-1] - p[0], a[-1] - a[0], res["gw_seed_source"]

    # An undrained seasonal seed (what a short HA hindcast can't drain) vs the assimilated state.
    seasonal_state = model.initial_state(
        art, h0=level_by_hour[t0], sm0=art.seasonal_sm_default(t0.month),
        s_agw0=art.seasonal_agw_default(t0.month), month=t0.month)
    assimilated_net, actual_net, src = net_pred(est.state)
    seasonal_net, _, _ = net_pred(seasonal_state)
    assert src == "assimilated"
    assert net_pred(None)[2] == "seasonal_default"       # no state0 -> seasonal spin-up path
    assert seasonal_net > assimilated_net + 0.005        # undrained seasonal seed drifts higher
    assert abs(assimilated_net - actual_net) < abs(seasonal_net - actual_net)


def test_none_on_empty_observations(art):
    control = control_elev_for_stop_logs(art, art.stop_logs.seasonal_default(True))
    assert antecedent.infer_s_agw(art, [], at=datetime(2026, 7, 1, tzinfo=timezone.utc),
                                  control_elev=control) is None


def test_gauge_gap_at_anchor_truncates_run(art):
    """A missing gauge reading (elev None) at the anchor ends the run -> None when what's
    left is too short."""
    control = control_elev_for_stop_logs(art, art.stop_logs.seasonal_default(True))
    obs, _truth, anchor = _recession(art, s_agw0=0.30, hours=200, control_elev=control)
    obs = [(t, (None if (anchor - t).total_seconds() / 3600.0 < 30 else e), r) for t, e, r in obs]
    # Only <30 h of gap-free data remains contiguous at the anchor... actually the gap is at
    # the anchor end, so the run ending at the anchor breaks immediately -> None.
    assert antecedent.infer_s_agw(art, obs, at=anchor, control_elev=control) is None


# --- replay_subsurface: the live spin-up from recorded rain ------------------------------



def _rain_record(start, rain):
    return ContinuousRecord(samples=[
        HourSample(hour=(start + timedelta(hours=i)).isoformat(), rain_in=r, elev_ft=None)
        for i, r in enumerate(rain)])


def test_replay_subsurface_is_a_plain_forward_run_from_the_seasonal_seed(art):
    """The replayed state is exactly the model run from the seasonal seed over the record --
    no lake-level fit involved (the record here has no levels at all)."""
    start = datetime(2026, 9, 1, tzinfo=timezone.utc)
    rain = ([0.0] * 200 + [0.05] * 10) * 3 + [0.0] * 200
    rec = _rain_record(start, rain)
    end = start + timedelta(hours=len(rain))
    st, ev = antecedent.replay_subsurface(art, rec, end)
    control = art.spillway_control(art.stop_logs.from_legacy(0))
    want, _ = model.run(art, model.initial_state(art, h0=control.spill_start_ft, month=9), rain, start, control)
    assert (st.sm, st.s_if, st.s_agw) == (want.sm, want.s_if, want.s_agw)
    assert list(st.lag_pipe) == list(want.lag_pipe)
    assert ev["history_days"] == round(len(rain) / 24, 1)


def test_replay_subsurface_needs_enough_history_ending_at_end(art):
    start = datetime(2026, 9, 1, tzinfo=timezone.utc)
    short = _rain_record(start, [0.0] * (9 * 24))                       # 9 d < 10 d minimum
    assert antecedent.replay_subsurface(art, short, start + timedelta(days=9)) is None
    full = _rain_record(start, [0.0] * (20 * 24))
    # The record stops 2 h before `end`: the newest hours are unknown -> no replay.
    assert antecedent.replay_subsurface(art, full, start + timedelta(days=20, hours=2)) is None
    # A >= 6 h gap 5 days before `end` cuts the usable history below the minimum.
    gappy = _rain_record(start, [0.0] * (15 * 24) + [None] * 8 + [0.0] * (5 * 24))
    assert antecedent.replay_subsurface(art, gappy, start + timedelta(hours=20 * 24 + 8)) is None


def test_replay_subsurface_reflects_a_dry_spell_instead_of_the_seasonal_seed(art):
    """A dry fall shows up in the state: after weeks without rain the replayed soil and
    groundwater sit well below November's climatological seed."""
    start = datetime(2026, 8, 15, tzinfo=timezone.utc)
    end = datetime(2026, 11, 5, tzinfo=timezone.utc)
    hours = int((end - start).total_seconds() // 3600)
    st, _ = antecedent.replay_subsurface(art, _rain_record(start, [0.0] * hours), end)
    seed = model.initial_state(art, h0=338.8, month=11)
    assert st.sm < seed.sm and st.s_agw < seed.s_agw


# --- assimilate_baseflow: the groundwater store matched to the lake's water balance ---------

_A_START = datetime(2026, 9, 1, tzinfo=timezone.utc)
_A_END = datetime(2026, 11, 5, tzinfo=timezone.utc)


@pytest.fixture
def ungated(art):
    """The artifact without its deep zone, so the synthetic wet September charges the
    groundwater store (with the zone it mostly refills the deep zone) and there is baseflow
    for the assimilation to scale."""
    return art.model_copy(update={"deep_zone": None})


def _balance_record(art, rate_ft_per_day, *, window_rain_in=0.0, h0=338.9):
    """A wet September (charges the groundwater store), then a dry spell to ``_A_END``. Over the
    final 8 days the lake loses the monthly-table evaporation and gains ``rate_ft_per_day`` of
    watershed inflow (it holds at ``h0`` before -- outside the fit window it doesn't matter);
    ``window_rain_in`` falls as one burst three days before the end."""
    hours = int((_A_END - _A_START).total_seconds() // 3600)
    rain = [0.0] * hours
    for i in range(20 * 24, 20 * 24 + 40):
        rain[i] = 0.05
    if window_rain_in:
        for i in range(hours - 72, hours - 62):
            rain[i] = window_rain_in / 10
    samples, h = [], h0
    for i in range(hours):
        t = _A_START + timedelta(hours=i)
        if i >= hours - 8 * 24:
            h += rate_ft_per_day / 24 - art.lake_evap_for_month(t.month) / 24 / 12 + rain[i] / 12
        samples.append(HourSample(hour=t.isoformat(), rain_in=rain[i], elev_ft=round(h, 4)))
    return ContinuousRecord(samples=samples)


def _fit(art, rec):
    _, ev = antecedent.replay_subsurface(art, rec, _A_END)
    return antecedent.assimilate_baseflow(art, rec, ev["records"], _A_END)


def test_a_lake_showing_no_inflow_empties_the_groundwater_store(ungated):
    fit = _fit(ungated, _balance_record(ungated, 0.0))
    assert fit["model_baseflow_cfs"] > ungated.baseflow_assimilation.min_model_baseflow_cfs
    assert abs(fit["observed_inflow_cfs"]) < 0.01 and fit["se_cfs"] < 0.01
    assert fit["scale"] == 0.0


def test_the_scale_matches_the_observed_baseflow(ungated):
    """A lake rising at twice the model's baseflow (plus its quickflow) scales the store 2x --
    the cautious direction is allowed too, up to scale_max."""
    probe = _fit(ungated, _balance_record(ungated, 0.0))
    from lake_rise.geometry import surface_area_acres
    to_cfs = surface_area_acres(ungated.geometry, 338.9) * 43560 / 86400
    want_cfs = probe["model_quickflow_cfs"] + 2 * probe["model_baseflow_cfs"]
    fit = _fit(ungated, _balance_record(ungated, want_cfs / to_cfs))
    assert fit["scale"] == pytest.approx(2.0, abs=0.1)     # area is taken at the window median


@pytest.mark.parametrize("kw, reason", [({"window_rain_in": 2.0}, "window rain"),
                                        ({"h0": 339.5}, "crest")])
def test_untrustworthy_windows_keep_the_pure_replay(ungated, kw, reason):
    fit = _fit(ungated, _balance_record(ungated, 0.0, **kw))
    assert fit["scale"] is None and reason in fit["skipped"]


def test_replay_with_assimilated_baseflow_scales_the_store(ungated):
    rec = _balance_record(ungated, 0.0)
    pure, _ = antecedent.replay_subsurface(ungated, rec, _A_END)
    st, ev = antecedent.replay_with_assimilated_baseflow(ungated, rec, _A_END)
    assert pure.s_agw > 0 and st.s_agw == 0.0
    assert (st.sm, st.s_if) == (pure.sm, pure.s_if)          # only the groundwater store moves
    assert ev["baseflow_assimilation"]["scale"] == 0.0 and "records" not in ev


def test_archive_replays_inflows_end_at_as_of_and_match_the_replay_records(ungated):
    """The live filter's expected inflow: one value per replayed hour, the last the hour ending at
    ``as_of``, from the pure replay -- the baseflow scale (0 here) moves the state, not these."""
    from lake_rise.calibration import archive

    rec = _balance_record(ungated, 0.0)                       # a wet-September rain burst
    archive.append_samples(rec.samples)
    spinup, inflow = antecedent.archive_replay(ungated, _A_END, [])
    _, ev = antecedent.replay_subsurface(ungated, rec, _A_END)
    last = ev["records"][-1]
    assert spinup.baseflow_scale == 0.0 and spinup.s_agw_in == 0.0
    assert len(inflow) == len(ev["records"]) == round(ev["history_days"] * 24)
    assert last.t == _A_END                                   # records are stamped at hour end
    assert inflow[-1] == last.q_in_cfs + last.q_agw_cfs > 0
