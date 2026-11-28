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


def test_the_archive_is_corrected_once(art, tmp_path):
    day = art.piezo_rain_correction.applies_before - timedelta(days=3)
    h = datetime(day.year, day.month, day.day, 5, tzinfo=U)
    A.append_samples([A.HourSample(hour=h.isoformat(), rain_in=0.40, elev_ft=339.0)], tmp_path)
    first = RC.correct_archive(art, tmp_path, apply=True)
    assert first["hours"] == 1 and first["corrected_in"] == pytest.approx(0.232)
    with pytest.raises(RuntimeError):
        RC.correct_archive(art, tmp_path, apply=True)
    loaded = A.load(tmp_path).samples                  # the marker isn't read as a day shard
    assert [s.rain_in for s in loaded] == [pytest.approx(0.232)]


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
