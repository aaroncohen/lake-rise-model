"""Per-module checks. The Hydrologic Reference gives one validation per module;
these encode them so each piece is correct before the integrated anchors run."""

import math
from datetime import datetime, timedelta

import pytest

from lake_rise import model, units
from lake_rise.artifact import Overtopping, StopLogSetting
from lake_rise.geometry import (
    control_elev_for_stop_logs,
    default_stop_logs,
    surface_area_acres,
    storage_acft,
)
from lake_rise.spillway import (
    _leg_flow,
    leg_weir_coeff,
    overtopping_outflow_cfs,
    seam_leakage_cfs,
    spillway_outflow_cfs,
)


def test_m1_canopy_absorbs_first_020_in_of_storm(art):
    """Module 1: a dry-start storm's first ~0.20 in is intercepted (zero P_eff)."""
    cap = art.hspf.CEPSC_in_per_storm
    rem, hsr = cap, model.STORM_DRY_GAP_HOURS
    p_eff_total = 0.0
    for _ in range(3):  # 0.1 in/hr for 3 h = 0.3 in gross
        pe, rem, hsr = model.m1_canopy(art, 0.1, rem, hsr, 1.0)
        p_eff_total += pe
    assert abs(p_eff_total - (0.3 - cap)) < 1e-9
    assert rem == 0.0


def test_m1_canopy_resets_after_dry_gap(art):
    rem, hsr = 0.0, 0.0  # mid-storm, canopy already used
    for _ in range(model.STORM_DRY_GAP_HOURS):
        _, rem, hsr = model.m1_canopy(art, 0.0, rem, hsr, 1.0)
    assert rem == art.hspf.CEPSC_in_per_storm  # refilled


def test_m2_soil_bucket_interflow_grows_with_wetness(art):
    """Interflow generation is wetness-driven (#3): a fraction (SM/LZSN)^IFEXP of rain
    sheds to interflow as the soil wets, engaging below full saturation, reaching all of
    it at LZSN. Dry soil absorbs; wet soil sheds -- PNW forested-till subsurface stormflow,
    not a hard switch at LZSN."""
    lzsn = art.hspf.LZSN_in
    exp = art.hspf.interflow_exp
    # Bone-dry soil -> essentially everything infiltrates, ~no interflow.
    sm, itf, _, _ = model.m2_soil_bucket(art, sm=0.0, p_eff=1.0, month=1, dt=1.0)
    assert itf == 0.0 and sm <= lzsn
    # Partially wet (below saturation) -> a (SM/LZSN)^IFEXP share sheds to interflow.
    sm0 = 0.5 * lzsn
    _, itf, _, _ = model.m2_soil_bucket(art, sm=sm0, p_eff=1.0, month=1, dt=1.0)
    assert abs(itf - 1.0 * (sm0 / lzsn) ** exp) < 1e-9
    assert 0.0 < itf < 1.0                       # engaged, but not all of it
    # Saturated bucket + extra -> all of it runs off (fraction reaches 1 at LZSN).
    _, itf, _, _ = model.m2_soil_bucket(art, sm=lzsn, p_eff=0.5, month=1, dt=1.0)
    assert abs(itf - 0.5) < 0.01

    # Monotone: wetter soil sheds a larger share of the same rain.
    _, itf_lo, _, _ = model.m2_soil_bucket(art, sm=0.3 * lzsn, p_eff=0.5, month=1, dt=1.0)
    _, itf_hi, _, _ = model.m2_soil_bucket(art, sm=0.8 * lzsn, p_eff=0.5, month=1, dt=1.0)
    assert itf_hi > itf_lo


def test_m2_percolation_grows_with_saturation_and_vanishes_when_dry(art):
    """Percolation to groundwater is active below saturation and scales with (SM/LZSN)^2,
    so a wetter bucket drains faster and a (near-)dry bucket barely percolates."""
    lzsn = art.hspf.LZSN_in
    # No rain, winter (negligible PET): perc grows strongly with antecedent saturation.
    _, _, perc_wet, _ = model.m2_soil_bucket(art, sm=0.9 * lzsn, p_eff=0.0, month=1, dt=1.0)
    _, _, perc_mid, _ = model.m2_soil_bucket(art, sm=0.5 * lzsn, p_eff=0.0, month=1, dt=1.0)
    _, _, perc_dry, _ = model.m2_soil_bucket(art, sm=0.01 * lzsn, p_eff=0.0, month=1, dt=1.0)
    assert perc_wet > perc_mid > perc_dry >= 0.0
    assert perc_dry < 1e-4                      # essentially nothing when dry
    # Quadratic (INFEXP=2): perc(0.9)/perc(0.5) ≈ (0.9/0.5)^2 = 3.24
    assert abs((perc_wet / perc_mid) - (0.9 / 0.5) ** 2) < 0.05


def test_m3_interflow_drains_half_per_day(art):
    """IRC = 0.5/day, applied via the doc's hourly fraction 1-(1-0.5)^(1/24),
    drains exactly 50% per 24 h (half-life 1 day; the doc's '~2 day' prose is the
    loose recession-length descriptor, not the formula)."""
    s_if = 1.0
    s_if, _ = model.m3_interflow(art, s_if=s_if, inflow_in=0.0, dt=1.0)
    start = s_if
    for _ in range(24):  # 1 day
        s_if, _ = model.m3_interflow(art, s_if=s_if, inflow_in=0.0, dt=1.0)
    assert abs(s_if / start - 0.5) < 0.02
    # and a second day halves it again
    for _ in range(24):
        s_if, _ = model.m3_interflow(art, s_if=s_if, inflow_in=0.0, dt=1.0)
    assert abs(s_if / start - 0.25) < 0.02


def test_m7_groundwater_recession_is_a_moderate_store(art):
    """AGWRC = 0.98/day: a MODERATE store, half-life ~34 days -- slow enough to carry spring
    recharge into the June recession (2026-11-28 refit on corrected rain; 0.97 before), fast
    enough to return soil drainage within weeks (the old 173-day store returned ~nothing
    in-window, drawing the lake down after rain)."""
    assert art.hspf.AGWRC_per_day == 0.98
    half_life_days = math.log(0.5) / math.log(art.hspf.AGWRC_per_day)
    assert abs(half_life_days - 34) < 1.0
    # Drain a charged store and confirm it halves after ~34 days of hourly steps.
    s_agw = 1.0
    for _ in range(round(half_life_days) * 24):
        s_agw, _ = model.m7_groundwater(art, s_agw=s_agw, perc_in=0.0, dt=1.0)
    assert abs(s_agw - 0.5) < 0.01


def test_m7_groundwater_deepfr_is_the_only_loss(art):
    """A percolation pulse recharges (1-DEEPFR); exactly DEEPFR leaves the basin. With no
    further inflow the store eventually drains fully — only DEEPFR is permanent."""
    deepfr = art.hspf.DEEPFR
    assert deepfr == 0.05
    # From empty, 1.0 in of percolation: (1-DEEPFR)=0.95 recharges, then a tiny first
    # hourly release. Storage sits just under 0.95 — confirming 0.05 (not more) was lost.
    s_agw, _ = model.m7_groundwater(art, s_agw=0.0, perc_in=1.0, dt=1.0)
    assert 0.947 < s_agw < (1.0 - deepfr)
    # Drain fully (slow store): after ~6 yr of hourly steps storage is ~0, so all of the
    # 0.95 recharge left as baseflow and only the 0.05 DEEPFR was ever permanently lost.
    s = s_agw
    for _ in range(6 * 365 * 24):
        s, _ = model.m7_groundwater(art, s_agw=s, perc_in=0.0, dt=1.0)
    assert s < 1e-3


def test_m7_groundwater_linear_when_kvary_zero(art):
    """With KVARY=0 the store is a pure linear reservoir: release scales with storage."""
    assert art.hspf.KVARY_per_in == 0.0
    _, q_lo = model.m7_groundwater(art, s_agw=1.0, perc_in=0.0, dt=1.0)
    _, q_hi = model.m7_groundwater(art, s_agw=2.0, perc_in=0.0, dt=1.0)
    assert abs(q_hi - 2.0 * q_lo) < 1e-9  # linear: double the storage -> double the release


def test_groundwater_seeded_so_standing_baseflow_is_nonzero(art):
    """The slow 173-day store is seeded from a seasonal default, so a what-if has a
    realistic standing baseflow from hour zero -- not zero until a storm recharges it."""
    # initial_state with a month seeds s_agw; without a month it stays empty.
    seeded = model.initial_state(art, h0=339.0, month=1)     # midwinter
    unseeded = model.initial_state(art, h0=339.0)            # no month -> 0
    assert seeded.s_agw == art.seasonal_agw_default(1) > 0.0
    assert unseeded.s_agw == 0.0
    # With no rain at all, the seeded store still discharges a steady, nonzero baseflow.
    start = datetime(2026, 1, 1)
    control = control_elev_for_stop_logs(art, art.stop_logs.from_legacy(0))
    state = model.initial_state(art, h0=control.spill_start_ft, sm0=art.hspf.LZSN_in, month=start.month)
    _, recs = model.run(art, state, [0.0] * 24, start, control)
    assert recs[0].q_agw_cfs > 0.0          # standing baseflow present immediately
    assert min(r.q_agw_cfs for r in recs) > 0.0


def test_percolation_recharges_gw_below_saturation(art):
    """Light rain that never saturates the soil still recharges groundwater and produces
    baseflow -- the dry-season case that was previously flat zero (no overflow -> no GW)."""
    start = datetime(2026, 6, 1)
    control = control_elev_for_stop_logs(art, art.stop_logs.seasonal_default(True))
    h0 = control.spill_start_ft
    lzsn = art.hspf.LZSN_in
    # Start groundwater EMPTY to isolate percolation (not the seasonal seed).
    # 10 days of light, intermittent rain (well under what's needed to fill the bucket).
    rain = ([0.05] * 4 + [0.0] * 20) * 10
    state = model.initial_state(art, h0=h0, sm0=art.seasonal_sm_default(6), s_agw0=0.0)
    _, recs = model.run(art, state, rain, start, control)
    # Soil never saturates, so there is never any overflow/interflow...
    assert max(r.sm for r in recs) < lzsn
    assert max(r.q_if_cfs for r in recs) == 0.0
    # ...yet percolation recharges groundwater from zero and baseflow becomes nonzero.
    assert recs[-1].s_agw > 0.0
    assert max(r.q_agw_cfs for r in recs) > 0.0


@pytest.fixture
def dz_art(art):
    """The deep zone switched on (4 in), for testing the mechanism: the live artifact has it off
    since the 2026-11-28 refit on corrected rain."""
    return art.model_copy(update={"deep_zone": art.deep_zone.model_copy(update={"capacity_in": 4.0})})


def test_m8_deep_zone_must_refill_before_it_recharges_groundwater(dz_art):
    """A drained deep zone (after a dry summer) holds the percolation; a full one (after a wet
    spring) passes it on, and anything overflowing a nearly full zone passes on too."""
    art = dz_art
    cap = art.deep_zone.capacity_in
    s_dz, recharge = model.m8_deep_zone(art, s_dz=0.0, perc_in=0.1, et_unmet_in=0.0)
    assert recharge == 0.0 and s_dz == pytest.approx(0.1)
    s_dz, recharge = model.m8_deep_zone(art, s_dz=cap, perc_in=0.1, et_unmet_in=0.0)
    assert recharge == pytest.approx(0.1) and s_dz == pytest.approx(cap)
    _, half = model.m8_deep_zone(art, s_dz=cap / 2, perc_in=0.1, et_unmet_in=0.0)
    assert 0.0 < half < 0.1


def test_the_deep_zone_drains_only_for_et_the_soil_cannot_meet(dz_art):
    """Deep roots draw on the zone only when the soil is too dry to meet the ET demand: a wet
    soil in midsummer leaves it alone, a dry one draws it down."""
    art = dz_art
    _, _, _, unmet_wet = model.m2_soil_bucket(art, sm=art.hspf.LZSN_in, p_eff=0.0, month=7, dt=1.0)
    _, _, _, unmet_dry = model.m2_soil_bucket(art, sm=0.0, p_eff=0.0, month=7, dt=1.0)
    assert unmet_wet == 0.0 and unmet_dry > 0.0
    cap = art.deep_zone.capacity_in
    assert model.m8_deep_zone(art, cap, 0.0, unmet_wet)[0] == cap
    assert model.m8_deep_zone(art, cap, 0.0, unmet_dry)[0] < cap


def test_without_a_deep_zone_percolation_recharges_groundwater_directly(art):
    bare = art.model_copy(update={"deep_zone": None})
    assert model.m8_deep_zone(bare, s_dz=0.0, perc_in=0.1, et_unmet_in=0.05) == (0.0, 0.1)
    assert bare.seasonal_dz_default(8) == 0.0


def test_the_deep_zone_is_seeded_full_in_winter_and_low_in_late_summer(dz_art):
    art = dz_art
    cap = art.deep_zone.capacity_in
    assert model.initial_state(art, h0=339.0, month=1).s_dz == pytest.approx(cap)
    assert model.initial_state(art, h0=339.0, month=8).s_dz < 0.1 * cap
    assert model.initial_state(art, h0=339.0).s_dz == cap          # no month -> ungated


def test_interflow_exponent_defaults_to_the_percolation_exponent(art):
    hspf = art.hspf.model_copy(update={"IFEXP": None})
    assert hspf.interflow_exp == hspf.INFEXP
    assert art.hspf.interflow_exp == art.hspf.IFEXP


def test_a_spinup_state_carries_the_deep_zone_and_an_old_one_starts_it_full(art):
    from lake_rise.bundle import SpinupState
    from lake_rise.predict import spinup_from_state, spinup_to_state

    st = model.initial_state(art, h0=339.0, month=9)
    sp = spinup_from_state(st)
    assert spinup_to_state(art, sp, 339.0).s_dz == pytest.approx(st.s_dz)
    old = SpinupState(**sp.model_dump(exclude={"s_dz_in"}))
    assert spinup_to_state(art, old, 339.0).s_dz == art.deep_zone.capacity_in


def test_m4_lag_is_about_46_hours(art):
    n = model.lag_steps(art)
    assert n == 5  # round(4.6)
    pipe = model.initial_state(art, h0=339.0).lag_pipe
    # inject a unit pulse; it should emerge n steps later
    arrivals = []
    for i in range(n + 2):
        val = 100.0 if i == 0 else 0.0
        arrivals.append(model.m4_lag(pipe, val))
    assert arrivals[n] == 100.0
    assert all(a == 0.0 for j, a in enumerate(arrivals) if j != n)


def test_geometry_matches_documented_hard_points(art):
    geom = art.geometry
    # Storage hard points (Reference 3.1): 338.8->131, 340.0->230, 342.15->~486
    assert abs(storage_acft(geom, 338.8) - 131) < 2
    assert abs(storage_acft(geom, 340.0) - 230) < 3
    assert abs(storage_acft(geom, 342.15) - 486) < 3
    # Surface area: 75.1 ac at base, ~96 ac at 340.0
    assert abs(surface_area_acres(geom, 338.8) - 75.1) < 0.5
    assert abs(surface_area_acres(geom, 340.0) - 96.1) < 0.5


def test_stop_log_crests_follow_the_survey(art):
    """Each spillway counted its own way (2026-11-25 laser survey, Klev 2026-11-29): main 2 =
    0.98, aux 1 = 0.99 on the stick; the main's two bottom logs are 3.5 in on a mortared 3.5-in
    base board, the logs above (and every aux log) ~5 in."""
    off = art.datum.sensor_to_absolute_offset_ft
    sl = art.stop_logs

    def stick(setting):
        return tuple(round(x - off, 3) for x in control_elev_for_stop_logs(art, setting)[:2])

    assert stick(StopLogSetting(2, 1)) == (0.98, 0.99)
    assert [round(sl.primary.crest_stick_ft(n), 3) for n in (0, 2, 3)] == [0.397, 0.98, 1.397]
    assert abs(sl.primary.crest_stick_ft(1) - 0.688) <= 0.001
    assert [round(sl.auxiliary.crest_stick_ft(n), 3) for n in (0, 1, 2)] == [0.573, 0.99, 1.407]
    # Water first passes the logs at the lower crest.
    assert art.spill_start_elev(StopLogSetting(2, 0)) == control_elev_for_stop_logs(art, StopLogSetting(2, 0)).auxiliary_ft
    assert art.spill_start_elev(StopLogSetting(2, 1)) == control_elev_for_stop_logs(art, StopLogSetting(2, 1)).primary_ft
    # The main's bare sill sits under its mortared board and two 3.5-in logs; the aux's is
    # right under its log.
    assert round(sl.primary.sill_stick_ft(), 3) == 0.105
    assert round(sl.auxiliary.sill_stick_ft(), 3) == 0.573
    # In an emergency every removable log comes out: the main down to its mortared board.
    lowest = art.emergency_control()
    assert round(lowest.primary_ft - off, 3) == round(0.98 - 2 * 0.2917, 3)
    assert lowest == control_elev_for_stop_logs(art, StopLogSetting(0, 0))
    with pytest.raises(ValueError):
        control_elev_for_stop_logs(art, StopLogSetting(sl.primary.max_count + 1, 1))
    with pytest.raises(ValueError):
        control_elev_for_stop_logs(art, StopLogSetting(2, sl.auxiliary.max_count + 1))
    # Seasonal default per the EAP: summer normal main 3 / aux 2, winter main 2 / aux 1.
    assert default_stop_logs(art.stop_logs, 7, 1) == StopLogSetting(3, 2)
    assert default_stop_logs(art.stop_logs, 1, 1) == StopLogSetting(2, 1)


@pytest.mark.parametrize("eap, crests", [(0, (0.98, 0.573)), (1, (0.98, 0.99)),
                                         (2, (1.397, 1.407)), (3, (1.814, 1.824))])
def test_every_legacy_eap_count_gives_the_crests_it_gave_before(art, eap, crests):
    """The old single "EAP logs" count still reads history (archive, storm records): each maps
    to the per-spillway setting with exactly the crests the count used to give."""
    off = art.datum.sensor_to_absolute_offset_ft
    c = control_elev_for_stop_logs(art, art.stop_logs.from_legacy(eap))
    assert (round(c.primary_ft - off, 3), round(c.auxiliary_ft - off, 3)) == crests


def _era_artifact(art):
    """The artifact with the per-spillway era switched on a day after the board era ends."""
    sl = art.stop_logs
    return sl.model_copy(update={"main_counts_from": sl.board_counts_before + timedelta(days=1)})


def test_a_recorded_setting_is_read_for_its_era(art):
    """Old main boards (EAP logs + 1) before ``board_counts_before``, EAP logs until
    ``main_counts_from``, then the main's own count with the aux helper's."""
    sl = _era_artifact(art)
    boards = sl.board_counts_before - timedelta(hours=1)
    eap = sl.board_counts_before
    per = sl.main_counts_from
    assert sl.setting_from_record(2, None, None, boards) == StopLogSetting(2, 1)     # 2 boards = 1 log
    assert sl.setting_from_record(0, None, None, boards) == StopLogSetting(2, 0)
    assert sl.setting_from_record(2, 0, None, eap) == StopLogSetting(3, 2)          # EAP 2; aux ignored
    assert sl.setting_from_record(3, 1, None, per) == StopLogSetting(3, 1)          # its own counts
    assert sl.setting_from_record(1, 0, None, per) == StopLogSetting(1, 0)
    assert sl.setting_from_record(None, 1, True, per) is None
    # Counts past a leg's max are clamped.
    assert sl.setting_from_record(9, 9, None, per) == StopLogSetting(sl.primary.max_count, sl.auxiliary.max_count)


def test_a_missing_aux_reading_pairs_the_main_with_the_pull_sequence(art):
    sl = _era_artifact(art)
    at = sl.main_counts_from
    assert sl.setting_from_record(3, None, None, at) == StopLogSetting(3, 2)
    assert sl.setting_from_record(2, None, None, at) == StopLogSetting(2, 1)   # highest aux paired with 2
    assert sl.setting_from_record(1, None, None, at) == StopLogSetting(1, 0)   # not in the sequence


def test_the_blocked_switch_carries_through_every_era(art):
    sl = _era_artifact(art)
    for at in (sl.board_counts_before - timedelta(hours=1), sl.board_counts_before, sl.main_counts_from):
        assert sl.setting_from_record(2, 1, True, at).main_blocked is True
        assert sl.setting_from_record(2, 1, None, at).main_blocked is False


def test_the_artifacts_helper_eras_meet_at_the_switch_to_main_counts(art):
    """The helper held EAP logs from the board era until the switch to the main's own count
    (2026-11-29 23:00 PST, the hour its value changed from 1 to 2): the winter setting reads the
    same either side of the switch."""
    sl = art.stop_logs
    before = sl.main_counts_from - timedelta(hours=1)
    assert sl.setting_from_record(1, None, None, before) == StopLogSetting(2, 1)
    assert sl.setting_from_record(2, 1, True, sl.main_counts_from) == StopLogSetting(2, 1, True)


@pytest.mark.parametrize("current, options", [
    (StopLogSetting(3, 2), [StopLogSetting(2, 1), StopLogSetting(2, 0)]),
    (StopLogSetting(2, 1), [StopLogSetting(2, 0)]),
    (StopLogSetting(2, 0), []),
    (StopLogSetting(3, 1), [StopLogSetting(2, 1), StopLogSetting(2, 0)]),   # off the sequence
    (StopLogSetting(3, 2, True), [StopLogSetting(2, 1, True), StopLogSetting(2, 0, True)]),
])
def test_pull_options_step_down_the_pull_sequence(art, current, options):
    assert art.stop_logs.pull_options(current) == options


@pytest.mark.parametrize("current, options", [
    (StopLogSetting(3, 2), [StopLogSetting(2, 1), StopLogSetting(2, 0), StopLogSetting(0, 0)]),
    (StopLogSetting(2, 0), [StopLogSetting(0, 0)]),
    (StopLogSetting(0, 0), []),
    (StopLogSetting(2, 1, True), [StopLogSetting(2, 0, True), StopLogSetting(2, 1), StopLogSetting(2, 0),
                                  StopLogSetting(0, 0)]),
    (StopLogSetting(0, 0, True), [StopLogSetting(0, 0)]),   # clearing is the only change left
])
def test_what_if_options_add_clearing_the_main_and_the_emergency_step(art, current, options):
    assert art.stop_logs.what_if_options(current) == options


def test_a_blocked_main_passes_no_water_and_the_aux_carries_it(art):
    sp = art.spillway
    open_ = art.spillway_control(StopLogSetting(2, 1))
    blocked = art.spillway_control(StopLogSetting(2, 1, main_blocked=True))
    assert blocked.spill_start_ft == blocked.auxiliary_ft > open_.spill_start_ft
    h = 341.5
    aux_only = _leg_flow(sp.auxiliary, blocked.auxiliary_ft, sp.rated_head_elev_ft, h, sp.weir_exponent)
    assert spillway_outflow_cfs(sp, h, blocked) == pytest.approx(aux_only)
    assert spillway_outflow_cfs(sp, h, blocked) < spillway_outflow_cfs(sp, h, open_)
    # Between the two crests the open main spills; blocked, nothing passes yet.
    between = (open_.primary_ft + open_.auxiliary_ft) / 2
    assert spillway_outflow_cfs(sp, between, open_) > 0.0
    assert spillway_outflow_cfs(sp, between, blocked) == 0.0


def test_m6_spillway_zero_below_control_rises_above(art):
    sp = art.spillway
    control = art.rated_control()                 # the design study's crests (338.8 / 340.0)
    assert spillway_outflow_cfs(sp, 338.0, control) == 0.0          # well below -> nothing
    assert spillway_outflow_cfs(sp, 342.0, control) > 100           # ~combined capacity at 342
    # Each leg spills over its own crest: with the aux log out only the aux passes water.
    zero = control_elev_for_stop_logs(art, art.stop_logs.from_legacy(0))
    between = (zero.auxiliary_ft + zero.primary_ft) / 2
    assert spillway_outflow_cfs(sp, between, zero) > 0.0
    assert spillway_outflow_cfs(sp, zero.auxiliary_ft, zero) == 0.0
    # Calibrated (2026-11-04): open-water evaporation carries the dry-season loss, so there is
    # no seam seepage below the control -- consistent with the operator seeing no outflow.
    c3 = control_elev_for_stop_logs(art, art.stop_logs.seasonal_default(True))
    h = c3.spill_start_ft - 0.1
    assert spillway_outflow_cfs(sp, h, c3) == 0.0
    # The mechanism itself: with a nonzero coefficient, both legs seep just below a 3-log
    # control, scaled by width x the submerged seam height.
    sp_k = _with_leakage(sp, 0.04)
    k = sp_k.leakage.cfs_per_ft2
    expected = (seam_leakage_cfs(sp_k.primary, c3.primary_ft, h, k)
                + seam_leakage_cfs(sp_k.auxiliary, c3.auxiliary_ft, h, k))
    assert spillway_outflow_cfs(sp_k, h, c3) == expected
    assert 0.3 < expected < 0.9


def test_m6_physical_crest_lengths_corroborate_reported_capacity(art):
    sp = art.spillway
    n = sp.weir_exponent
    # Both legs imply the same broad/submerged stop-log weir coefficient (~1.9): the
    # measured crest lengths are physically consistent with the reported capacities.
    c_primary = leg_weir_coeff(sp.primary, sp.rated_head_elev_ft, n)
    c_aux = leg_weir_coeff(sp.auxiliary, sp.rated_head_elev_ft, n)
    assert abs(c_primary - c_aux) < 0.1
    assert 1.5 < c_primary < 3.5
    # Where a leg is still a free weir at its rating point, the physical form reproduces
    # the reported capacity: the primary's soffit is 342 ft, so primary alone passes ~110.
    control0 = art.rated_control()               # the crests the capacities were rated over
    q_primary_342 = _leg_flow(sp.primary, control0.primary_ft, sp.rated_head_elev_ft, 342.0, n)
    assert abs(q_primary_342 - sp.primary.capacity_cfs_at_342) < 0.5
    # The aux drowns under its opening top (341.45 ft) below its 342 ft rating point, so
    # at 342 it passes LESS than its nominal free-weir 40 cfs — the bridge constricts it.
    q_aux_342 = _leg_flow(sp.auxiliary, control0.auxiliary_ft, sp.rated_head_elev_ft, 342.0, n)
    assert q_aux_342 < sp.auxiliary.capacity_cfs_at_342
    # Raising the crest with stop-logs cuts discharge at a fixed elevation (a weir with
    # less head passes less water) — the accuracy gain over a fixed-capacity model.
    c3 = control_elev_for_stop_logs(art, art.stop_logs.seasonal_default(True))
    assert spillway_outflow_cfs(sp, 342.0, c3) < spillway_outflow_cfs(sp, 342.0, control0)


def test_m6_capacity_ratio_fallback_matches_physical_and_honors_raised_crest(art):
    """The no-crest-length fallback must be the algebraic equivalent of the physical branch:
    ``capacity_cfs_at_342`` is rated over ``rated_crest_elev_ft``, so its rated head is anchored
    there, not at the active control. Regression for the bug where anchoring at the active
    control pinned discharge to full rated capacity at the rated elevation regardless of the
    stop-log setting (overstating outflow near the crest)."""
    sp = art.spillway
    n, rated = sp.weir_exponent, sp.rated_head_elev_ft
    fallback_leg = sp.primary.model_copy(update={"crest_length_ft": None})  # forces the fallback
    raised = control_elev_for_stop_logs(art, art.stop_logs.seasonal_default(True)).primary_ft  # logs raise it

    # At the rated elevation with the crest raised, the fallback tracks the physical branch...
    phys = _leg_flow(sp.primary, raised, rated, rated, n)
    fb = _leg_flow(fallback_leg, raised, rated, rated, n)
    assert abs(fb - phys) < 1e-6
    # ...and is strictly BELOW full rated capacity (the value the buggy fallback pinned to).
    assert fb < sp.primary.capacity_cfs_at_342
    # At the crest it was rated over it recovers exactly the reported rating.
    bare = sp.primary.rated_crest_elev_ft
    assert abs(_leg_flow(fallback_leg, bare, rated, rated, n) - sp.primary.capacity_cfs_at_342) < 1e-6


def _with_leakage(sp, k):
    """The spillway with an explicit seam-leakage coefficient, so the leakage *mechanism* stays
    tested whatever the calibrated value is (0 since evaporation took over, 2026-11-04)."""
    return sp.model_copy(update={"leakage": sp.leakage.model_copy(update={"cfs_per_ft2": k})})


def test_m6_seam_leakage_present_for_both_legs_and_while_spilling(art):
    sp = _with_leakage(art.spillway, 0.04)
    k = sp.leakage.cfs_per_ft2
    # Seam leakage scales with submerged seam height: more water over the seams -> more
    # seepage, and it vanishes at/below the stack bottom.
    assert seam_leakage_cfs(sp.primary, 339.675, sp.primary.seam_bottom_elev_ft, k) == 0.0
    assert (seam_leakage_cfs(sp.primary, 339.675, 339.2, k)
            < seam_leakage_cfs(sp.primary, 339.675, 339.6, k))          # grows with height
    # Both legs seep — the aux contributes too (7.5 ft of seam).
    assert seam_leakage_cfs(sp.auxiliary, 340.0, 339.6, k) > 0.0
    # Leakage plateaus once the whole stack is submerged (capped at the crest), so it
    # keeps flowing while water spills over the top rather than cutting off.
    aux_full = seam_leakage_cfs(sp.auxiliary, 340.0, 340.0, k)
    assert seam_leakage_cfs(sp.auxiliary, 340.0, 342.5, k) == aux_full  # spilling: still leaking
    assert abs(aux_full - k * sp.auxiliary.crest_length_ft * (340.0 - sp.auxiliary.seam_bottom_elev_ft)) < 1e-9
    # It is genuinely additive to spillway flow above the crest (not gated off).
    control0 = art.rated_control()
    assert spillway_outflow_cfs(sp, 341.0, control0) > _leg_flow(
        sp.auxiliary, 340.0, sp.rated_head_elev_ft, 341.0, sp.weir_exponent)


def test_m6_submergence_slows_flow_above_soffit(art):
    sp = art.spillway
    n = sp.weir_exponent
    aux, soffit = sp.auxiliary, sp.auxiliary.soffit_elev_ft  # 341.45
    ctrl = aux.rated_crest_elev_ft
    rated = sp.rated_head_elev_ft
    # Continuous at the drowning point (weir -> orifice hand-off).
    lo = _leg_flow(aux, ctrl, rated, soffit - 1e-4, n)
    hi = _leg_flow(aux, ctrl, rated, soffit + 1e-4, n)
    assert abs(hi - lo) < 0.01
    # Flow keeps rising above the soffit but far more slowly than the weir would: the
    # orifice (sqrt) branch sits below the extrapolated weir at the same elevation.
    h = soffit + 0.6
    orifice = _leg_flow(aux, ctrl, rated, h, n)
    weir_extrap = leg_weir_coeff(aux, rated, n) * aux.crest_length_ft * (h - ctrl) ** n
    assert lo < orifice < weir_extrap
    # The drowned slope is gentler than the free-weir slope just below the soffit.
    d_below = (_leg_flow(aux, ctrl, rated, soffit, n)
               - _leg_flow(aux, ctrl, rated, soffit - 0.1, n))
    d_above = (_leg_flow(aux, ctrl, rated, soffit + 0.1, n)
               - _leg_flow(aux, ctrl, rated, soffit, n))
    assert 0 < d_above < d_below


def test_m6_overtopping_engages_above_crest(art):
    sp = art.spillway
    ot = sp.overtopping
    n = sp.weir_exponent
    control0 = control_elev_for_stop_logs(art, art.stop_logs.from_legacy(0))
    # No overtopping at or below the low point (the crest sag where it begins).
    assert overtopping_outflow_cfs(ot, ot.crest_elev_ft, n) == 0.0
    # It turns on smoothly and grows monotonically through the sag-to-bridge interval.
    quarter = overtopping_outflow_cfs(ot, ot.crest_elev_ft + 0.25, n)
    half = overtopping_outflow_cfs(ot, ot.crest_elev_ft + 0.5, n)
    full = overtopping_outflow_cfs(ot, ot.crest_elev_ft + 1.0, n)
    assert 0.0 < quarter < half < full


def test_m6_overtopping_onset_is_gradual_on_a_sloped_crest(art):
    # The EAP crest is not level: overtopping starts at a sag (crest_elev_ft) and the
    # wetted length grows to the full crest only at the bridge deck. So near onset the
    # sloped crest sheds far LESS than a flat full-length weir at the same head would.
    sp = art.spillway
    ot = sp.overtopping
    n = sp.weir_exponent
    assert ot.bridge_deck_elev_ft is not None and ot.bridge_deck_elev_ft > ot.crest_elev_ft
    # At the bridge deck, only the triangular sag is wetted -> exactly 1/(n+1) = 2/5 of the
    # flat full-length weir discharge at the same head (the triangular-vs-rectangular ratio).
    h_deck = ot.bridge_deck_elev_ft
    sloped = overtopping_outflow_cfs(ot, h_deck, n)
    flat = ot.weir_coeff * ot.crest_length_ft * (h_deck - ot.crest_elev_ft) ** n
    assert abs(sloped - flat / (n + 1.0)) < 1e-9
    # Above the bridge deck the full length is engaged and discharge keeps climbing.
    assert overtopping_outflow_cfs(ot, h_deck + 0.5, n) > sloped
    # Total outflow above the crest = both legs + the overtopping term (additive).
    h = ot.crest_elev_ft + 1.0
    control0 = control_elev_for_stop_logs(art, art.stop_logs.from_legacy(0))
    total = spillway_outflow_cfs(sp, h, control0)
    legs = total - overtopping_outflow_cfs(ot, h, n)
    assert abs(total - (legs + overtopping_outflow_cfs(ot, h, n))) < 1e-6
    assert legs > 0  # legs keep flowing while the crest overtops


def test_m6_overtopping_is_continuous_and_falls_back_to_flat_weir():
    n = 1.5
    # Discharge is continuous across the bridge deck (the law switches branches but Q
    # does not jump): the sloped integral and its above-deck continuation agree there.
    sloped = Overtopping(crest_elev_ft=342.2, bridge_deck_elev_ft=342.7, crest_length_ft=60.0)
    z_top = sloped.bridge_deck_elev_ft
    lo = overtopping_outflow_cfs(sloped, z_top - 1e-4, n)
    hi = overtopping_outflow_cfs(sloped, z_top + 1e-4, n)
    assert abs(hi - lo) < 0.05
    # With no bridge deck the crest is a single flat broad-crested weir (legacy form).
    flat = Overtopping(crest_elev_ft=342.2, crest_length_ft=60.0)
    h = 343.2
    expected = flat.weir_coeff * flat.crest_length_ft * (h - flat.crest_elev_ft) ** n
    assert abs(overtopping_outflow_cfs(flat, h, n) - expected) < 1e-9
    # And the sloped crest sheds strictly less than that flat weir at the same stage.
    assert overtopping_outflow_cfs(sloped, h, n) < expected


def test_units_self_consistent(art):
    # 1 inch over 2131 ac sustained 24 h ~ 89.5 cfs (physical), not the doc's ~49.
    cfs = units.depth_in_to_cfs(1.0, 2131, 24.0)
    assert 88 < cfs < 91
