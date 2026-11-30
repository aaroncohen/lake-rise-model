"""Storm-truth records: frozen real storm windows for OFFLINE backtesting.

The live ``/backtest`` only sees the last ~10 days of Home Assistant history, and the
historical-storm catalog has no paired observed lake levels. To score parameters against
real storms -- repeatedly, offline, without a live HA connection -- we snapshot the exact
inputs ``run_backtest`` consumes (trailing+forward rain, the observed hourly gauge, the T0
anchor, control elevation) into a ``StormRecord`` JSON. A growing ``data/backtest_storms/``
set then becomes the objective ground truth the sensitivity sweep and the auto-calibrator
optimise against.

A record freezes the OBSERVATIONS, never the model output -- scoring re-runs the model, so a
record stays valid as the model/parameters change. ``run_backtest`` is pure and
network-free, so scoring is deterministic and side-effect-free.

Data-quality caveats travel with each record (``data_fresh``, ``notes``): the gauge is
per-hour-median denoised (~0.2 in residual noise), rain is the daily accumulator's per-hour
rise (hours it was unavailable drive as 0.0 and are counted in ``notes``), and raw retention is
~10 d, so capture promptly. Treat a single storm as weak evidence --
the whole point of the dataset is to accumulate many.
"""

from __future__ import annotations

import json
import statistics
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from . import backtest
from .artifact import Artifact, StopLogSetting
from .bundle import SpinupState
from .geometry import control_elev_for_stop_logs, default_stop_logs, recorded_stop_logs
from .calibration.archive import ContinuousRecord
from .predict import spinup_from_state, spinup_to_state
from .fsutil import atomic_write_text

DEFAULT_STORM_DIR = Path(__file__).resolve().parents[2] / "data" / "backtest_storms"


class StormRecord(BaseModel):
    """The frozen inputs to one ``run_backtest`` call, plus capture provenance. All times are
    ISO-8601 (tz-aware). ``level_by_hour`` maps ISO hour -> observed ABSOLUTE elevation (ft)."""
    # provenance / metadata
    label: str
    captured_at: str
    source: str = "live_ha"
    notes: str = ""
    data_fresh: bool = True                     # was the gauge/feed healthy over the window?

    # frozen run_backtest inputs (the observations -- never the model output)
    rain_start: str
    rain_hourly: list[float]
    level_by_hour: dict[str, float]
    t0: str
    now: str
    control_elev: float                         # where water first passed the logs (informational)
    stop_log_count: int | None = None
    # How ``stop_log_count`` counts: "boards" (records captured before 2026-11-26: main-spillway
    # boards, one more than the EAP's logs), "logs" (the EAP's single count, through
    # ``StopLogs.legacy_eap_counts``) or "per_spillway" (the main's own count, with
    # ``aux_stop_log_count`` and ``main_blocked``). The replay rebuilds both legs' crests from it
    # (``record_stop_logs``).
    stop_log_unit: Literal["boards", "logs", "per_spillway"] = "boards"
    aux_stop_log_count: int | None = None
    main_blocked: bool = False
    anchor_h0: float | None = None
    sm0: float | None = None
    # The T0 watershed state the live backtest spun up from the archive (archive replay); None
    # in records captured before 2026-11-05 or when the archive couldn't cover T0 -> the short
    # seasonal-seed hindcast, exactly as the live backtest would have run.
    spinup_state: SpinupState | None = None
    # Lake-evaporation rate (in/day) per forward hour from T0, estimated from the archived weather;
    # None entries (or a None list, in older records) use the monthly table.
    lake_evap_in_per_day: list[float | None] | None = None


# Hours of rain before T0 an archive capture freezes: the live capture's trailing window.
ARCHIVE_CAPTURE_TRAILING_HOURS = 240


def from_archive(art: Artifact, record: ContinuousRecord, t0: datetime, end: datetime, label: str,
                 notes: str = "", stop_logs: StopLogSetting | None = None) -> StormRecord:
    """Freeze ``[t0, end]`` from the continuous archive into a StormRecord -- the offline twin of
    ``LiveHASource.capture_storm``, with no ~10-day retention deadline (the archive keeps true
    hourly rain, the de-spiked gauge, and the weather). Freezes the same T0 spin-up
    (``antecedent.replay_subsurface``) and the recorded lake evaporation the live backtest uses.
    Rain hours the archive is missing drive as 0.0 and are counted in ``notes``."""
    from datetime import timedelta, timezone

    from . import antecedent, evaporation
    from .hourly import floor_hour

    t0_h, end_h = floor_hour(t0), floor_hour(end)
    rain_start = t0_h - timedelta(hours=ARCHIVE_CAPTURE_TRAILING_HOURS)
    by_hour = {datetime.fromisoformat(s.hour): s for s in record.samples}
    n = int((end_h - rain_start).total_seconds() // 3600)
    hours = [rain_start + timedelta(hours=i) for i in range(n)]
    rain = [by_hour[h].rain_in if h in by_hour else None for h in hours]
    level = {h: by_hour[h].elev_ft for h in by_hour
             if t0_h - timedelta(hours=2) <= h <= end_h and by_hour[h].elev_ft is not None}
    if not level:
        raise ValueError(f"no archived lake level between {t0_h.isoformat()} and {end_h.isoformat()}")
    s0 = by_hour.get(t0_h)
    setting = (stop_logs if stop_logs is not None
               else recorded_stop_logs(art, s0.stop_log_count if s0 else None, t0_h,
                                       s0.aux_stop_log_count if s0 else None,
                                       s0.main_blocked if s0 else None))
    gaps = sum(r is None for r in rain)
    if gaps:
        notes = f"{notes}; {gaps} h of rain missing in the archive (driven as 0.0)" if notes else             f"{gaps} h of rain missing in the archive (driven as 0.0)"
    replay = antecedent.replay_with_assimilated_baseflow(art, record, t0_h)
    evap = (evaporation.hourly_rates(art, record.samples, t0_h, int((end_h - t0_h).total_seconds() // 3600))
            if art.lake_evaporation_model is not None else None)
    return StormRecord(
        label=label, captured_at=datetime.now(timezone.utc).isoformat(), source="archive",
        notes=notes, data_fresh=len(level) >= int((end_h - t0_h).total_seconds() // 3600),
        rain_start=rain_start.isoformat(), rain_hourly=[0.0 if r is None else r for r in rain],
        level_by_hour={k.isoformat(): round(v, 3) for k, v in sorted(level.items())},
        t0=t0_h.isoformat(), now=end_h.isoformat(),
        control_elev=control_elev_for_stop_logs(art, setting).spill_start_ft,
        stop_log_count=setting.main, aux_stop_log_count=setting.aux,
        main_blocked=setting.main_blocked, stop_log_unit="per_spillway",
        spinup_state=(spinup_from_state(replay[0], replay[1]["history_days"],
                                        baseflow_scale=replay[1]["baseflow_assimilation"].get("scale"))
                      if replay else None),
        lake_evap_in_per_day=evap,
    )


def save(record: StormRecord, path: str | Path) -> None:
    atomic_write_text(path, record.model_dump_json(indent=2) + "\n")


def load(path: str | Path) -> StormRecord:
    return StormRecord.model_validate_json(Path(path).read_text())


def load_dataset(directory: str | Path | None = None) -> list[StormRecord]:
    """Load every ``*.json`` StormRecord in a directory (default ``data/backtest_storms``),
    sorted by capture time. Skips files that don't parse as a StormRecord."""
    d = Path(directory) if directory is not None else DEFAULT_STORM_DIR
    records: list[StormRecord] = []
    if not d.exists():
        return records
    for p in sorted(d.glob("*.json")):
        try:
            records.append(load(p))
        except Exception:  # noqa: BLE001 -- a stray/invalid file shouldn't break the dataset
            continue
    records.sort(key=lambda r: r.captured_at)
    return records


def record_stop_logs(art: Artifact, record: StormRecord) -> StopLogSetting:
    """The record's stop-log setting: a board count (older records) is one more than the EAP's
    logs, which map through ``StopLogs.legacy_eap_counts``; a per-spillway record is read as is;
    a missing count is the seasonal default at T0."""
    t0 = datetime.fromisoformat(record.t0)
    sl = art.stop_logs
    if record.stop_log_count is None:
        return default_stop_logs(sl, t0.month, t0.day)._replace(main_blocked=record.main_blocked)
    if record.stop_log_unit == "per_spillway":
        main = max(0, min(record.stop_log_count, sl.primary.max_count))
        aux = (sl.aux_for_main(main) if record.aux_stop_log_count is None
               else max(0, min(record.aux_stop_log_count, sl.auxiliary.max_count)))
        return StopLogSetting(main, aux, record.main_blocked)
    n = record.stop_log_count - 1 if record.stop_log_unit == "boards" else record.stop_log_count
    return sl.from_legacy(n)._replace(main_blocked=record.main_blocked)


def score(art: Artifact, record: StormRecord) -> dict[str, Any]:
    """Replay one stored storm against ``art`` and return the ``run_backtest`` result
    (metrics + trajectories). Pure: no network, no mutation of ``art`` or the record."""
    level_by_hour = {datetime.fromisoformat(k): v for k, v in record.level_by_hour.items()}
    return backtest.run_backtest(
        art,
        rain_hourly=record.rain_hourly,
        rain_start=datetime.fromisoformat(record.rain_start),
        level_by_hour=level_by_hour,
        t0=datetime.fromisoformat(record.t0),
        now=datetime.fromisoformat(record.now),
        control_elev=control_elev_for_stop_logs(art, record_stop_logs(art, record)),
        sm0=record.sm0,
        anchor_h0=record.anchor_h0,
        state0=(spinup_to_state(art, record.spinup_state, 0.0)        # h <- gauge at T0
                if record.spinup_state is not None else None),
        lake_evap_in_per_day=record.lake_evap_in_per_day,
    )


# error metrics we aggregate across the dataset (the objective an optimiser minimises)
_MAGNITUDE = ("rmse_ft", "mae_ft", "max_err_ft")


def score_dataset(art: Artifact, records: list[StormRecord]) -> dict[str, Any]:
    """Score ``art`` against every record and return per-storm metrics plus an aggregate
    (mean magnitude error, mean |peak| and |timing| error, and within-target counts).
    Records whose windows share no predicted/actual hours (metrics all None) are skipped in
    the aggregate but still listed."""
    per_storm: list[dict[str, Any]] = []
    scored: list[dict[str, Any]] = []
    for rec in records:
        m = score(art, rec)["metrics"]
        per_storm.append({"label": rec.label, "data_fresh": rec.data_fresh, **m})
        if m.get("rmse_ft") is not None:
            scored.append(m)

    def _mean(key: str, abs_: bool = False) -> float | None:
        vals = [abs(m[key]) if abs_ else m[key] for m in scored if m.get(key) is not None]
        return round(statistics.mean(vals), 3) if vals else None

    aggregate: dict[str, Any] = {
        "n_records": len(records),
        "n_scored": len(scored),
        "mean_rmse_ft": _mean("rmse_ft"),
        "mean_mae_ft": _mean("mae_ft"),
        "mean_abs_peak_err_ft": _mean("peak_err_ft", abs_=True),
        "mean_abs_peak_timing_err_h": _mean("peak_timing_err_h", abs_=True),
        "peak_within_target": sum(1 for m in scored if m.get("peak_within_target")),
        "timing_within_target": sum(1 for m in scored if m.get("timing_within_target")),
    }
    return {"aggregate": aggregate, "per_storm": per_storm}
