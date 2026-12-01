"""The predictor: a pure function of (bundle, artifact). Spins up internal state
via a trailing-rainfall hindcast (trusting the live gauge for elevation), then
projects each scenario forward and shapes the output for Home Assistant (spec 6).
"""

from __future__ import annotations

import math
from collections import deque
from datetime import datetime, timedelta

from pydantic import BaseModel

from . import model
from .artifact import Artifact
from .bundle import InputBundle, ScenarioRain, SpinupState
from .factors import factor_breakdown
from .geometry import control_elev_for_stop_logs, in_valid_range

# The low/median/high scenarios are the ~10th/50th/90th percentiles of the rainfall
# band; peak elevation is monotonic in rainfall, so those three peaks are the same
# quantiles of peak elevation. We interpolate a CDF through them (linear interior,
# log-linear tails) to get a smooth P(peak >= threshold) instead of crude fixed
# weights. A wider band (longer lead, summer) spreads the high peak further out,
# which fattens the upper tail and makes the risk lean wetter when the forecast is
# uncertain -- the desired behavior. NOTE: because the low/high branches are
# comonotonic per-hour ratios (see scenarios.py), summing them over a storm gives an
# *upper bound* on the dispersion of the total/peak, not the true 10th/90th of the
# total -- so these quantile labels are conservative-wide. That applies only to the fallback:
# the live forecast normally runs the calibrated ensemble's members instead (below), whose
# low/median/high are real members' coherent rain.
_SCENARIO_QUANTILE = {"low": 0.10, "median": 0.50, "high": 0.90}
# With an ensemble, the hourly elevation bands are these quantiles across the members. The
# crossing chances are not smoothed: each is the share of members whose peak reaches the
# threshold (see ``predict``).
_ENSEMBLE_QUANTILES = (0.05, 0.10, 0.25, 0.50, 0.75, 0.90, 0.95)


def _exceedance_probability(points: list[tuple[float, float]], threshold: float) -> float:
    """P(peak >= threshold) given quantile points (peak_elevation, cdf).

    Piecewise-linear CDF in the *interior* (between the lowest and highest support
    elevations, where the synthetic quantiles actually anchor it), with log-linear
    (exponential-survival) *tails* outside that range. The tails decay smoothly --
    survival -> 0 above, -> 1 below -- and never hit a hard zero. Each tail's
    heaviness is set by the spacing of the nearest interior segment, so a wider
    (more uncertain) band yields a fatter upper tail and a genuinely higher chance
    of crossing a threshold that sits *above* the high scenario. That under-forecast
    upper tail is the dangerous direction for the EAP thresholds, so surfacing it --
    rather than clamping it to 0 -- is the point (see docs/forecast-uncertainty.md).
    """
    pts = sorted(points)
    # Collapse duplicate elevations (e.g. band off -> all three equal); keep higher cdf.
    dedup: list[tuple[float, float]] = []
    for e, p in pts:
        if dedup and e == dedup[-1][0]:
            dedup[-1] = (e, max(dedup[-1][1], p))
        else:
            dedup.append((e, p))
    pts = dedup
    if len(pts) == 1:                                   # no spread -> step function
        return 1.0 if threshold <= pts[0][0] else 0.0

    x_bot, p_bot = pts[0]
    x_top, p_top = pts[-1]

    if threshold >= x_top:                              # upper tail: exponential survival -> 0
        s_top = 1.0 - p_top                             # survival at the highest peak
        if s_top <= 0.0:
            return 0.0
        x_prev, p_prev = pts[-2]
        s_prev = 1.0 - p_prev
        if s_prev <= s_top:                             # degenerate -> clamped-linear fallback
            cdf = p_top + (p_top - p_prev) * (threshold - x_top) / (x_top - x_prev)
            return max(0.0, min(1.0, 1.0 - cdf))
        scale = (x_top - x_prev) / math.log(s_prev / s_top)
        return s_top * math.exp(-(threshold - x_top) / scale)

    if threshold <= x_bot:                              # lower tail: exponential cdf -> 0 (survival -> 1)
        if p_bot <= 0.0:
            return 1.0
        x_next, p_next = pts[1]
        if p_next <= p_bot:                             # degenerate -> clamped-linear fallback
            cdf = p_bot + (p_next - p_bot) * (threshold - x_bot) / (x_next - x_bot)
            return max(0.0, min(1.0, 1.0 - cdf))
        scale = (x_next - x_bot) / math.log(p_next / p_bot)
        cdf = p_bot * math.exp(-(x_bot - threshold) / scale)
        return max(0.0, min(1.0, 1.0 - cdf))

    # interior: piecewise-linear CDF through the support points
    (x0, p0), (x1, p1) = next((a, b) for a, b in zip(pts, pts[1:]) if a[0] <= threshold <= b[0])
    cdf = p0 + (p1 - p0) * (threshold - x0) / (x1 - x0)
    return max(0.0, min(1.0, 1.0 - cdf))


def _quantile(sorted_values: list[float], q: float) -> float:
    """Linear-interpolated quantile of an ascending list."""
    pos = (len(sorted_values) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


class TrajectoryPoint(BaseModel):
    valid_at: datetime
    elevation: float


class ScenarioResult(BaseModel):
    name: str
    trajectory: list[TrajectoryPoint]
    peak_elevation: float
    hours_to_crest: float | None
    hours_to_early_warning: float | None = None
    hours_to_bridge_deck: float | None = None
    # The ensemble member (index into ``InputBundle.ensemble_members``) this scenario is.
    ensemble_member: int | None = None


class ThresholdProbability(BaseModel):
    threshold_abs_ft: float
    label: str
    p_cross_within_horizon: float


class PredictionResult(BaseModel):
    # Flat headline fields -> one HA entity each (spec 6).
    generated_at: datetime
    model_version: str
    horizon_hours: int
    current_elevation: float
    freeboard_ft: float
    hours_to_crest_high_scenario: float | None
    p_cross_341: float
    p_cross_crest: float
    p_cross_bridge_deck: float = 0.0   # P(bridge-deck overtopping / road closure) within horizon
    data_fresh: bool
    # True when any scenario peak leaves the elevation band the geometry fits were
    # anchored to (geometry.valid_elev_range_ft). Above it the stage-area/storage
    # curves are extrapolated into the never-gauged overtopping regime, so the
    # elevation numbers are directional, not measured-range accurate (spec: flag,
    # don't clamp). Defaults False so existing constructors are unaffected.
    peak_outside_validated_geometry: bool = False

    # Hindcast end-state (soil moisture bucket and interflow storage).
    # Populated in both the hindcast and the initial-state branch.
    state_sm_in: float = 0.0
    state_s_if_in: float = 0.0
    state_s_agw_in: float = 0.0
    state_s_dz_in: float = 0.0

    # Nested detail for the dashboard.
    scenarios: list[ScenarioResult]
    # With an ensemble: each hour's lake elevation across all members at the
    # ``_ENSEMBLE_QUANTILES`` (keys "5", "10", ... "95"), aligned with the trajectories.
    elevation_bands_ft: dict[str, list[float]] | None = None
    # With an ensemble: every member's 3-day lake peak (absolute ft), ascending. The crossing
    # chances are the share of these that reach each threshold.
    ensemble_peaks_ft: list[float] | None = None
    # With an ensemble: the share (%) of members whose lake peak is within
    # ``ensemble_rain.agreement_tolerance_ft`` of the middle case's -- the forecast's confidence.
    ensemble_agreement_pct: int | None = None
    threshold_probabilities: list[ThresholdProbability]
    input_summary: dict
    factors: dict | None = None


def _hours_to_crest(start: datetime, points: list[TrajectoryPoint], crest: float,
                    current: float) -> float | None:
    """Hours from `start` until the trajectory first reaches `crest`, or None if it never does.
    Returns 0.0 when the lake is already at/above the threshold at T0: a forward-only scan of
    the post-issue points would otherwise report a spurious future crossing (or None) when we
    are already over -- understating urgency in the dangerous direction."""
    if current >= crest:
        return 0.0
    for p in points:
        if p.elevation >= crest:
            return (p.valid_at - start).total_seconds() / 3600.0
    return None


def scenario_rain(bundle: InputBundle, result: PredictionResult) -> list[ScenarioRain]:
    """The rain behind each of the result's scenarios: its ensemble member's, or the bundle's
    scenario of the same name."""
    by_name = {s.name: s.hourly_in for s in bundle.forecast_scenarios}
    return [ScenarioRain(name=sc.name, hourly_in=(
        bundle.ensemble_members[sc.ensemble_member].hourly_in if sc.ensemble_member is not None
        else by_name.get(sc.name, []))) for sc in result.scenarios]


def spinup_to_state(art: Artifact, sp: SpinupState, h: float) -> model.State:
    """The model state for a caller-supplied spin-up, with the lake at elevation ``h`` (the
    gauge). Shared by the live predictor and the backtest so both start identically."""
    n = model.lag_steps(art)
    pipe = (list(sp.lag_pipe_cfs) + [0.0] * n)[:n]
    return model.State(
        sm=sp.sm_in, s_if=sp.s_if_in, s_agw=sp.s_agw_in, h=h, lag_pipe=deque(pipe, maxlen=n),
        canopy_remaining=sp.canopy_remaining_in, hours_since_rain=sp.hours_since_rain,
        s_dz=sp.s_dz_in if sp.s_dz_in is not None else art.seasonal_dz_default(None),
    )


def spinup_from_state(state: model.State, history_days: float | None = None,
                      source: str = "archive_replay",
                      baseflow_scale: float | None = None) -> SpinupState:
    """The inverse of ``spinup_to_state``: a spun-up model state as a serializable SpinupState."""
    return SpinupState(
        sm_in=state.sm, s_if_in=state.s_if, s_agw_in=state.s_agw, lag_pipe_cfs=list(state.lag_pipe),
        canopy_remaining_in=state.canopy_remaining, hours_since_rain=state.hours_since_rain,
        s_dz_in=state.s_dz, source=source, history_days=history_days, baseflow_scale=baseflow_scale,
    )


def predict(bundle: InputBundle, art: Artifact) -> PredictionResult:
    as_of = bundle.as_of
    control_elev = control_elev_for_stop_logs(art, bundle.stop_logs)
    crest = art.thresholds_abs_ft.dam_crest
    early_warning = art.thresholds_abs_ft.early_warning
    bridge_deck = art.thresholds_abs_ft.bridge_deck

    # --- spin up internal state -------------------------------------------------
    spinup = "seasonal"
    if bundle.initial_sm_in is not None or (not bundle.trailing_rainfall_in
                                            and bundle.spinup_state is None):
        end_state = model.initial_state(
            art, h0=bundle.current_elevation_abs_ft,
            sm0=bundle.initial_sm_in, s_if0=bundle.initial_s_if_in, month=as_of.month,
        )
    elif bundle.spinup_state is not None:
        # Spun up by the caller from recorded history; start the lake at the measured gauge.
        sp = bundle.spinup_state
        end_state = spinup_to_state(art, sp, bundle.current_elevation_abs_ft)
        spinup = sp.source
        if bundle.rainfall_has_gaps:                  # same one-directional #4 floor as below
            end_state.sm = max(end_state.sm, art.seasonal_sm_default(as_of.month))
            end_state.s_agw = max(end_state.s_agw, art.seasonal_agw_default(as_of.month))
            end_state.s_dz = max(end_state.s_dz, art.seasonal_dz_default(as_of.month))
    else:
        spinup = "trailing_hindcast"
        hind_start = as_of - timedelta(hours=len(bundle.trailing_rainfall_in))
        end_state, _ = model.hindcast(
            art, bundle.trailing_rainfall_in, h0=bundle.current_elevation_abs_ft,
            start=hind_start, control_elev=control_elev, s_if0=bundle.initial_s_if_in,
        )
        # Trust the measured gauge for elevation; the hindcast only seeds SM/S_if/lag.
        end_state.h = bundle.current_elevation_abs_ft
        # Gappy/degraded trailing rain under-charges the hindcast toward "too dry"
        # (missing hours read as no rain), biasing the forecast low -- the dangerous
        # direction, and gaps correlate with the very storms we warn about. Don't let a
        # degraded record drive the subsurface below the month's climatological normal:
        # floor SM/AGW at the same seasonal seed the no-trailing-rain path already uses
        # (#4). Absent reliable recent rain, assume normal wetness for the season, not a
        # dry basin. One-directional (max only), so a genuinely wet hindcast is untouched.
        if bundle.rainfall_has_gaps:
            end_state.sm = max(end_state.sm, art.seasonal_sm_default(as_of.month))
            end_state.s_agw = max(end_state.s_agw, art.seasonal_agw_default(as_of.month))
            end_state.s_dz = max(end_state.s_dz, art.seasonal_dz_default(as_of.month))

    # --- project each scenario forward -----------------------------------------
    cur = bundle.current_elevation_abs_ft

    def project(name: str, rain: list[float], member: int | None = None):
        records = model.forecast(art, end_state, rain, start=as_of, control_elev=control_elev)
        points = [TrajectoryPoint(valid_at=r.t, elevation=r.h) for r in records]
        # The lake starts at the measured gauge elevation (end_state.h); a recession from an
        # already-high lake produces forward points all *below* T0, so fold the current
        # elevation into the peak. Omitting it understates the horizon peak, feeding low
        # quantile anchors into _exceedance_probability and biasing p_cross_* downward -- the
        # dangerous direction when the lake is already near a threshold.
        peak = max([cur, *(p.elevation for p in points)])
        return ScenarioResult(
            name=name, trajectory=points, peak_elevation=peak,
            hours_to_crest=_hours_to_crest(as_of, points, crest, cur),
            hours_to_early_warning=_hours_to_crest(as_of, points, early_warning, cur),
            hours_to_bridge_deck=(_hours_to_crest(as_of, points, bridge_deck, cur)
                                  if bridge_deck is not None else None),
            ensemble_member=member,
        ), records

    scenarios: list[ScenarioResult] = []
    median_records: list | None = None
    bands: dict[str, list[float]] | None = None
    agreement: int | None = None
    peaks: list[float] | None = None
    members = bundle.ensemble_members
    if members:
        # Every member is run; ordered by peak (ties by rain), the members at the 10th/50th/
        # 90th percentile are low/median/high, and the crossing chances are the share of all
        # the peaks that reach each threshold.
        runs = [project(m.name, m.hourly_in, i) for i, m in enumerate(members)]
        order = sorted(range(len(runs)),
                       key=lambda i: (runs[i][0].peak_elevation, sum(members[i].hourly_in)))
        for name, q in _SCENARIO_QUANTILE.items():
            sc, records = runs[order[round(q * (len(order) - 1))]]
            scenarios.append(sc.model_copy(update={"name": name}))
            if name == "median":
                median_records = records
        peaks = [runs[i][0].peak_elevation for i in order]
        by_hour = [sorted(hour) for hour in zip(*(
            [p.elevation for p in sc.trajectory] for sc, _ in runs))]
        bands = {str(round(q * 100)): [round(_quantile(h, q), 3) for h in by_hour]
                 for q in _ENSEMBLE_QUANTILES}
        tol = art.ensemble_rain.agreement_tolerance_ft if art.ensemble_rain else 0.0
        middle = scenarios[1].peak_elevation
        agreement = round(100 * sum(abs(p - middle) <= tol for p in peaks) / len(peaks))
    else:
        for sc in bundle.forecast_scenarios:
            result, records = project(sc.name, sc.hourly_in)
            scenarios.append(result)
            if sc.name == "median":
                median_records = records
        by_name = {s.name: s for s in scenarios}
        quantile_points = [(by_name[n].peak_elevation, q)
                           for n, q in _SCENARIO_QUANTILE.items() if n in by_name]

    # --- factor breakdown on the median scenario --------------------------------
    factors: dict | None = None
    if median_records is not None:
        factors = factor_breakdown(art, median_records, end_state.h)

    # --- threshold-crossing probabilities --------------------------------------
    by_name = {s.name: s for s in scenarios}

    def p_cross(threshold: float) -> float:
        if bundle.current_elevation_abs_ft >= threshold:
            return 1.0                       # already over it: crossing is certain, not ~0.9
        if peaks:                            # ensemble: the share of members that reach it
            return round(sum(p >= threshold for p in peaks) / len(peaks), 3)
        return round(_exceedance_probability(quantile_points, threshold), 3)

    th = art.thresholds_abs_ft
    threshold_probs = [
        ThresholdProbability(threshold_abs_ft=th.early_warning, label="early_warning",
                             p_cross_within_horizon=p_cross(th.early_warning)),
        ThresholdProbability(threshold_abs_ft=th.dam_crest, label="dam_crest",
                             p_cross_within_horizon=p_cross(th.dam_crest)),
    ]
    if th.bridge_deck is not None:
        threshold_probs.append(
            ThresholdProbability(threshold_abs_ft=th.bridge_deck, label="bridge_deck",
                                 p_cross_within_horizon=p_cross(th.bridge_deck)))

    # Flag when the projection climbs out of the geometry's validated band (into the
    # extrapolated overtopping regime). Estimates are still returned; the flag just
    # marks them as out-of-validated-range.
    peak_outside = any(
        not in_valid_range(art.geometry, s.peak_elevation) for s in scenarios
    )

    high = by_name.get("high")
    return PredictionResult(
        generated_at=as_of,
        model_version=art.version,
        horizon_hours=bundle.horizon_hours,
        current_elevation=bundle.current_elevation_abs_ft,
        freeboard_ft=crest - bundle.current_elevation_abs_ft,
        hours_to_crest_high_scenario=high.hours_to_crest if high else None,
        p_cross_341=p_cross(th.early_warning),
        p_cross_crest=p_cross(th.dam_crest),
        p_cross_bridge_deck=p_cross(th.bridge_deck) if th.bridge_deck is not None else 0.0,
        data_fresh=not (bundle.rainfall_has_gaps or bundle.lake_gauge_degraded),
        peak_outside_validated_geometry=peak_outside,
        state_sm_in=end_state.sm,
        state_s_if_in=end_state.s_if,
        state_s_agw_in=end_state.s_agw,
        state_s_dz_in=end_state.s_dz,
        scenarios=scenarios,
        elevation_bands_ft=bands,
        ensemble_peaks_ft=peaks,
        ensemble_agreement_pct=agreement,
        threshold_probabilities=threshold_probs,
        input_summary={
            "stop_logs": bundle.stop_logs.as_dict(),
            "control_elev_ft": control_elev.spill_start_ft,   # where water first passes the logs
            "spillway_crests_ft": {"primary": control_elev.primary_ft,
                                   "auxiliary": control_elev.auxiliary_ft,
                                   "primary_blocked": control_elev.primary_blocked},
            "trailing_rain_hours": len(bundle.trailing_rainfall_in),
            "trailing_rain_total_in": round(sum(bundle.trailing_rainfall_in), 3),
            "spinup": spinup,
            "spinup_history_days": (bundle.spinup_state.history_days
                                    if bundle.spinup_state is not None else None),
            "spinup_baseflow_scale": (bundle.spinup_state.baseflow_scale
                                      if bundle.spinup_state is not None else None),
            "rain_source": "ensemble" if members else "point_forecast",
            "ensemble_cycle": (bundle.ensemble_cycle.isoformat()
                               if members and bundle.ensemble_cycle else None),
            "ensemble_members": len(members),
        },
        factors=factors,
    )
