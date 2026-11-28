"""The rain gauge's over-read, corrected for readings taken before its gains were set.

The lake's piezo gauge read ~1.6x the nearest county gauges until its gains were set on
2026-11-28 (calibration log). From ``applies_before`` on the gateway corrects its own readings;
earlier hours -- in the archive and in Home Assistant's history -- are scaled here, so the
model sees one consistent rain record. Applied wherever HA rain enters (``sources.live_ha``) and
once to the stored archive (``lake-rise correct-archive-rain``), with a marker so it can't be
applied twice.
"""

from __future__ import annotations

from datetime import datetime

from .artifact import Artifact, PiezoRainCorrection


def gain_for_hour(corr: PiezoRainCorrection, rain_in: float) -> float:
    """The gains' average effect on an hour that recorded ``rain_in`` (raw)."""
    for upper, gain in corr.hourly_gain_by_total_in:
        if upper is None or rain_in < upper:
            return gain
    return corr.hourly_gain_by_total_in[-1][1]


def corrected(corr: PiezoRainCorrection | None, hour: datetime, rain_in: float | None) -> float | None:
    """``rain_in`` for the clock hour starting at ``hour``, corrected if it was read before the
    gains were set. ``None`` (missing) stays ``None``."""
    if corr is None or rain_in is None or rain_in <= 0.0 or hour >= corr.applies_before:
        return rain_in
    return round(rain_in * gain_for_hour(corr, rain_in), 4)


def correct_hourly(art: Artifact, hours: list[datetime], values: list[float | None]
                   ) -> list[float | None]:
    """An hourly series on ``hours`` (hour starts), corrected hour by hour."""
    corr = art.piezo_rain_correction
    if corr is None:
        return list(values)
    return [corrected(corr, h, v) for h, v in zip(hours, values)] + list(values[len(hours):])


MARKER = ".rain_correction"        # not *.json: the archive loads every .json file as a day shard
RAW_DIR = ".rain_raw"              # the shards as they were before correction, kept for good


def correct_archive(art: Artifact, directory=None, apply: bool = False) -> dict:
    """Correct every archived hour read before ``applies_before`` (``corrected``), restart-safe.

    Before a day file is rewritten, its raw form is copied to ``RAW_DIR`` (once; an existing copy
    is never overwritten). Corrected values are always computed from that raw copy, and hours the
    raw copy doesn't have (appended later, after the cutover) are kept as they are. So an
    interrupted run can be re-run, and a repeat run changes nothing: no hour is ever scaled twice.
    The marker records what was applied. Run it with the service stopped (archive writes are only
    serialized within one process). Returns totals before and after; writes only with ``apply``."""
    import json
    import shutil
    from datetime import timezone

    from .calibration import archive as A

    corr = art.piezo_rain_correction
    if corr is None:
        raise ValueError("the artifact has no piezo_rain_correction")
    d = A._dir(directory)
    raw_dir = d / RAW_DIR
    marker = d / MARKER
    if marker.exists():
        done = json.loads(marker.read_text())
        if done.get("applies_before") != corr.applies_before.isoformat():
            raise RuntimeError(f"the archive was corrected for a different cutover "
                               f"({done.get('applies_before')}); restore it from {RAW_DIR} first")
    raw = fixed = 0.0
    hours = files = 0
    with A._WRITE_LOCK:
        for path in sorted(d.glob("????-??-??.json")):
            backup = raw_dir / path.name
            source = {s.hour: s for s in A._read_day(backup if backup.exists() else path)}
            current = A._read_day(path)
            out, changed = [], False
            for s in current:
                h = datetime.fromisoformat(s.hour).astimezone(timezone.utc)
                r = source.get(s.hour)
                if r is None or h >= corr.applies_before:
                    out.append(s)                     # appended after the copy, or after the cutover
                    continue
                new = corrected(corr, h, r.rain_in)
                if r.rain_in:
                    raw += r.rain_in; fixed += new or 0.0; hours += 1
                if new != s.rain_in:
                    s = s.model_copy(update={"rain_in": new}); changed = True
                out.append(s)
            if changed:
                files += 1
                if apply:
                    if not backup.exists():
                        raw_dir.mkdir(exist_ok=True)
                        tmp = backup.with_suffix(".tmp")
                        shutil.copy2(path, tmp)
                        tmp.replace(backup)           # the raw copy lands whole or not at all
                    A._write_day(path, out)
        if apply:
            marker.write_text(json.dumps({
                "applies_before": corr.applies_before.isoformat(),
                "hourly_gain_by_total_in": [list(p) for p in corr.hourly_gain_by_total_in],
                "raw_dir": RAW_DIR}, indent=1))
    return {"files": files, "hours": hours, "raw_in": round(raw, 3), "corrected_in": round(fixed, 3),
            "applied": apply}
