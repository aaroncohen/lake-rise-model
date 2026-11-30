"""Reservoir stage-area / stage-storage geometry and the stop-log setting
(Hydrologic Reference 3). All elevations are absolute feet.

The fits are anchored between 338.8 and 343.1 ft. Above that range (dam-crest /
bridge-deck overtopping) the curves are *extrapolated*, not clamped: the model
still produces an estimate — that regime has never been gauged, so there is
nothing to clamp to — but the predictor flags any projection that leaves the
validated band via ``in_valid_range`` so the estimate is never mistaken for a
measured-range result."""

from __future__ import annotations

from datetime import datetime

from .artifact import Artifact, Geometry, SpillwayControl, StopLogs, StopLogSetting


def surface_area_acres(geom: Geometry, h_abs_ft: float) -> float:
    """Surface area A(h) = slope*(h - base) + intercept: the linear fit to the
    documented stage-area hard points (Reference 3.1: 75.1 ac at base pool, 96.1 ac
    at 340.0 ft). This is the area the lake-level update needs (Δh = Q·Δt·0.0826 / A).

    Deliberately NOT dS/dh of ``stage_storage``: the documented area and storage
    tables are mutually inconsistent (dS/dh at base ≈ 69.4 ac vs the documented
    75.1 ac), so no single fit satisfies both -- a source-data inconsistency, not a
    bad fit. Above ~340 ft this is a 2-point extrapolation; ``predict`` flags any
    projection past ``valid_elev_range_ft``. See the 2026-07-03 #1b calibration-log
    entry for why the linear area fit is kept over the storage derivative."""
    x = h_abs_ft - geom.datum_base_elev_ft
    return geom.stage_area.slope * x + geom.stage_area.intercept


def storage_acft(geom: Geometry, h_abs_ft: float) -> float:
    """S(h) = a*x^2 + b*x + c acre-feet (x = h - base): the fit to the documented
    stage-storage hard points (131 / 230 / 486 ac-ft at 338.8 / 340.0 / 342.15 ft).

    Not consumed by the lake-level update (which uses ``surface_area_acres``);
    retained to validate the documented storage (test_geometry_*) and for any future
    volumetric routing. NOT derivative-consistent with ``surface_area_acres`` -- the
    source area/storage tables disagree (see the 2026-07-03 #1b log entry)."""
    x = h_abs_ft - geom.datum_base_elev_ft
    s = geom.stage_storage
    return s.a * x * x + s.b * x + s.c


def in_valid_range(geom: Geometry, h_abs_ft: float) -> bool:
    lo, hi = geom.valid_elev_range_ft
    return lo <= h_abs_ft <= hi


def control_elev_for_stop_logs(art: Artifact, setting: StopLogSetting) -> SpillwayControl:
    """Both spillway legs' stop-log crests (ft, absolute) for a stop-log setting."""
    return art.spillway_control(setting)


def stop_logs_installed(stop_logs: StopLogs, month: int, day: int) -> bool:
    """Whether the summer stop logs are seasonally in place on a given month/day
    (default Mar 15 - Sep 15)."""
    start_m, start_d = (int(x) for x in stop_logs.season_installed.start.split("-"))
    end_m, end_d = (int(x) for x in stop_logs.season_installed.end.split("-"))
    md = (month, day)
    return (start_m, start_d) <= md <= (end_m, end_d)


def default_stop_logs(stop_logs: StopLogs, month: int, day: int) -> StopLogSetting:
    """Date-driven default per the EAP action table: each spillway's summer normal in season
    (main 3 / aux 2), winter normal off season (main 2 / aux 1, the EAP's 0.97 ft winter pool).
    Pulling logs is a reactive, lake-height-driven action, not the default; the main is assumed
    open (the blocked switch is an operator reading)."""
    return stop_logs.seasonal_default(stop_logs_installed(stop_logs, month, day))


def recorded_stop_logs(art: Artifact, main: int | None, at: datetime, aux: int | None = None,
                       main_blocked: bool | None = None) -> StopLogSetting:
    """The setting for counts recorded at ``at`` (helper history, archive hour, storm record),
    read for their era (``StopLogs.setting_from_record``); a missing main count is the seasonal
    default for that date (with the recorded blocked switch)."""
    s = art.stop_logs.setting_from_record(main, aux, main_blocked, at)
    if s is not None:
        return s
    return default_stop_logs(art.stop_logs, at.month, at.day)._replace(main_blocked=bool(main_blocked))
