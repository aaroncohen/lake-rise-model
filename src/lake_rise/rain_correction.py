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


MARKER = ".rain_correction"   # not *.json: the archive loads every .json file as a day shard


def correct_archive(art: Artifact, directory=None, apply: bool = False) -> dict:
    """Scale every archived hour read before ``applies_before`` (``corrected``), once. A marker
    file in the archive records what was applied; a second run with the same correction refuses,
    so the archive can't be scaled twice. Re-pulls from HA after this are corrected on the way in
    (``sources.live_ha``). Returns totals before and after; writes only with ``apply``."""
    import json
    from datetime import timezone

    from .calibration import archive as A

    corr = art.piezo_rain_correction
    if corr is None:
        raise ValueError("the artifact has no piezo_rain_correction")
    d = A._dir(directory)
    marker = d / MARKER
    stamp = {"applies_before": corr.applies_before.isoformat(),
             "hourly_gain_by_total_in": [list(p) for p in corr.hourly_gain_by_total_in]}
    if marker.exists():
        done = json.loads(marker.read_text())
        raise RuntimeError(f"already corrected ({done.get('applies_before')}); not applying again")
    raw = fixed = 0.0
    hours = files = 0
    with A._WRITE_LOCK:
        for path in sorted(d.glob("????-??-??.json")):
            samples = A._read_day(path)
            changed = False
            out = []
            for s in samples:
                h = datetime.fromisoformat(s.hour).astimezone(timezone.utc)
                new = corrected(corr, h, s.rain_in)
                if new != s.rain_in:
                    raw += s.rain_in; fixed += new; hours += 1; changed = True
                    s = s.model_copy(update={"rain_in": new})
                out.append(s)
            if changed:
                files += 1
                if apply:
                    A._write_day(path, out)
        if apply:
            marker.write_text(json.dumps({**stamp, "hours": hours, "raw_in": round(raw, 3),
                                          "corrected_in": round(fixed, 3)}, indent=1))
    return {"files": files, "hours": hours, "raw_in": round(raw, 3), "corrected_in": round(fixed, 3),
            "applied": apply}
