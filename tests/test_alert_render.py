"""Template rendering: Pacific-time conversion (PST vs PDT), deep-link, override dir."""

import re
from datetime import datetime, timezone

from lake_rise.alerting.render import render, to_pacific
from lake_rise.alerting.rules import AlertDecision, TriggeredThreshold
from lake_rise.artifact import StopLogSetting


def _decision(start, *, rank=4, name="DANGER", p_crest=0.35):
    cross = start.replace(hour=start.hour) if False else None  # placeholder
    th = (
        TriggeredThreshold("early_warning", 341.0, 0.8, start, start),
        TriggeredThreshold("dam_crest", 342.2, p_crest,
                           median_cross_at=start, earliest_cross_at=start),
    )
    return AlertDecision(
        generated_at=start, horizon_hours=72, current_elevation=341.5, freeboard_ft=0.7,
        datum_offset_ft=338.375, data_fresh=True, active_rank=rank, active_level_name=name,
        probabilities={"early_warning": 0.8, "dam_crest": p_crest}, thresholds=th,
        peak_elevation=342.6, peak_at=start, peak_elevation_high=343.1,
        forecast_total_in=2.4, peak_rain_hour=6, confidence_pct=70,
        confidence_label="Medium", test_active=False,
    )


def test_pacific_conversion_pst_and_pdt():
    # January 15 16:00 UTC -> 08:00 PST (UTC-8).
    winter = to_pacific(datetime(2026, 1, 15, 16, 0, tzinfo=timezone.utc), "America/Los_Angeles")
    assert "PST" in winter and "8:00 AM" in winter
    # July 15 16:00 UTC -> 09:00 PDT (UTC-7).
    summer = to_pacific(datetime(2026, 7, 15, 16, 0, tzinfo=timezone.utc), "America/Los_Angeles")
    assert "PDT" in summer and "9:00 AM" in summer
    assert to_pacific(None, "America/Los_Angeles") is None


def test_email_and_sms_contain_key_facts(make_alert_config):
    cfg = make_alert_config()
    start = datetime(2026, 7, 15, 16, 0, tzinfo=timezone.utc)  # PDT
    out = render(_decision(start), cfg, kind="LEVEL", level_name="DANGER")

    assert "DANGER" in out.subject and "35%" in out.subject
    for body in (out.text_body, out.html_body):
        assert "4.23 ft" in body              # peak level (gauge reading)
        assert "PDT" in body                 # Pacific tz on times
        assert "35%" in body                 # crest probability
        assert "http://nas.local:8077/" in body  # deep-link
    # SMS is compact but still carries the headline + link.
    assert "Crystal Lake DANGER" in out.sms_body
    assert "http://nas.local:8077/" in out.sms_body



def test_rain_is_in_inches_written_as_a_double_quote(make_alert_config):
    """Inches are written " in the emails and the SMS, as on the page (D45), never "in"."""
    start = datetime(2026, 7, 15, 16, 0, tzinfo=timezone.utc)
    out = render(_decision(start), make_alert_config(), kind="LEVEL", level_name="DANGER")
    assert 'Rain            : 2.4"' in out.text_body
    assert '2.4"' in out.html_body or "2.4&#34;" in out.html_body
    assert 'Rain 2.4".' in out.sms_body
    for body in (out.subject, out.text_body, out.html_body, out.sms_body):
        assert not re.search(r"\b\d+(?:\.\d+)? ?in\b(?! (?:Mar|10|the))", body), body

def test_alert_link_opens_the_field_view(make_alert_config):
    out = render(_decision(datetime(2026, 7, 15, 16, tzinfo=timezone.utc)), make_alert_config(),
                 kind="LEVEL", level_name="DANGER")
    for body in (out.text_body, out.html_body, out.sms_body):
        links = re.findall(r'http://nas\.local:8077[^\s"<]*', body)
        assert links and all(link.endswith("/") and "?mode=" not in link for link in links)


def test_email_header_color_tracks_alert_severity(make_alert_config):
    """The email masthead should visually distinguish every step in the alert ladder.

    Lower tiers start green/olive, then progress through amber/orange to red for the
    highest tiers.  In particular, an advisory must no longer look like an evacuation.
    """
    cfg = make_alert_config()
    start = datetime(2026, 7, 15, 16, 0, tzinfo=timezone.utc)
    expected = {
        "ADVISORY": "#2f7a52",
        "WARNING": "#7a7126",
        "WATCH": "#996020",
        "DANGER": "#b34a1a",
        "CRITICAL": "#9c1f24",
        "EVACUATE": "#6d1220",
    }

    for level_name, color in expected.items():
        out = render(_decision(start), cfg, kind="LEVEL", level_name=level_name)
        # The accent bar and the alert name at the very top use the tier color.
        assert out.html_body.count(color) >= 2

    assert len(expected.values()) == len(set(expected.values()))


def test_peak_rain_uses_absolute_local_date_and_time(make_alert_config):
    """Rain timing should not make recipients add a relative hour to the issue time."""
    from dataclasses import replace

    cfg = make_alert_config()
    # 11:00 PM PDT, with the heaviest rain in forecast hour 3.  The absolute label
    # therefore needs to cross midnight and show the following calendar date.
    start = datetime(2026, 7, 16, 6, 0, tzinfo=timezone.utc)
    decision = replace(_decision(start), peak_rain_hour=3)
    out = render(decision, cfg, kind="LEVEL", level_name="DANGER")

    for body in (out.text_body, out.html_body):
        assert "heaviest around Thu Jul 16, 1:00 AM PDT" in body
        assert "heaviest around hour" not in body


def test_observed_eap_email_leads_with_actions_and_retains_forecast(make_alert_config):
    cfg = make_alert_config()
    detected = datetime(2026, 7, 16, 6, 5, tzinfo=timezone.utc)
    out = render(
        _decision(detected), cfg, kind="EAP_CROSSING", level_name="Emergency Level 3",
        observed_rank=5, observed_gauge_ft=4.45, observed_detected_at=detected,
        observed_previous_rank=0,
    )

    assert "EAP THRESHOLD CROSSED" in out.subject
    assert "Emergency Level 3" in out.subject and "4.45 ft" in out.subject
    for body in (out.text_body, out.html_body):
        assert body.index("REQUIRED EAP STEPS") < body.index("2. STATUS")
        assert "Emergency Level 1" in body and "Lower Stop Logs" in body
        assert "Emergency Level 2" in body and "Bridge Closure" in body
        assert "Emergency Level 3" in body and "NORCOM" in body and "KCOEM" in body
        assert "imminent failure of the dam" in body
        assert "no level active" not in body.lower()
        assert "Forecast peak" in body and "Threshold likelihoods" in body
        assert "Wed Jul 15, 11:05 PM PDT" in body
    assert "ACTION REQUIRED NOW" in out.sms_body
    assert "See email" in out.sms_body


def test_degraded_observed_email_is_qualified(make_alert_config):
    cfg = make_alert_config()
    detected = datetime(2026, 1, 15, 16, 5, tzinfo=timezone.utc)
    out = render(
        _decision(detected), cfg, kind="EAP_CROSSING", level_name="Emergency Level 2",
        observed_rank=3, observed_gauge_ft=3.35, observed_detected_at=detected,
        observed_degraded=True, observed_degraded_reason="history unavailable",
    )
    assert "THRESHOLD INDICATED" in out.subject
    for body in (out.text_body, out.html_body):
        assert "instantaneous gauge reading" in body
        assert "history unavailable" in body


def test_test_and_all_clear_banners(make_alert_config):
    cfg = make_alert_config()
    start = datetime(2026, 1, 15, 16, 0, tzinfo=timezone.utc)
    test = render(_decision(start), cfg, kind="TEST")
    assert "[TEST]" in test.subject and "TEST notification" in test.text_body

    clear = render(_decision(start), cfg, kind="ALL_CLEAR", level_name="DANGER")
    assert "All clear" in clear.subject
    assert "clearing the prior DANGER notice" in clear.text_body


def test_test_clear_is_labeled_test_and_names_its_own_track(make_alert_config):
    """TEST_CLEAR closes out a TEST notice and must keep the [TEST] labeling all the way
    through -- otherwise the closing message reads as an unrelated, unlabeled ALL CLEAR
    with no obvious tie back to the earlier test notice. It also must not literally print
    the word "None" for the level it's clearing (it isn't tied to any ladder level)."""
    cfg = make_alert_config()
    start = datetime(2026, 1, 15, 16, 0, tzinfo=timezone.utc)

    clear = render(_decision(start), cfg, kind="TEST_CLEAR")
    assert "[TEST]" in clear.subject and "All clear" in clear.subject
    assert "[TEST]" in clear.sms_body
    for body in (clear.text_body, clear.html_body):
        assert "None" not in body
        assert "clearing the prior Test Rain Advisory notice" in body
        assert "TEST notification" in body


def test_all_clear_includes_peak_current_and_24h_context(make_alert_config):
    from dataclasses import replace

    cfg = make_alert_config()
    start = datetime(2026, 7, 15, 16, 0, tzinfo=timezone.utc)
    # Post-storm: receded to 340.3 (below early-warning), peaked at 342.4 (above dam crest),
    # forecast holding ~340.0 over the next 24 h.
    d = replace(_decision(start), current_elevation=340.3, episode_peak_elevation=342.4,
                forecast_elev_24h=340.0, forecast_elev_24h_high=340.6)
    out = render(d, cfg, kind="ALL_CLEAR", level_name="DANGER")
    for body in (out.text_body, out.html_body):
        assert "Event peak" in body
        assert "Dam Overtop" in body          # the highest threshold the peak exceeded
        assert "Next 24" in body
        assert "1.93" in body                  # current gauge: 340.3 - 338.375
        assert "SAFETY INSPECTION" in body     # peak (342.4) overtopped the dam crest
    # SMS is compact but still carries peak + 24h + the road-reopening note.
    assert "peak 4.02ft" in out.sms_body and "24h" in out.sms_body
    assert "safety inspection" in out.sms_body.lower()


def test_bridge_deck_level_is_named_for_what_it_is(art, make_alert_config):
    """The bridge-deck level must not read as 'you, evacuate': the EAP (2026-11) calls bridge-deck
    overtopping "imminent failure of the dam", and its action spelling that out must come
    with it."""
    from lake_rise.alerting.preview import synthetic_decision

    cfg = make_alert_config()
    d = synthetic_decision(art, cfg)   # forecast peak overtops the bridge deck
    out = render(d, cfg, kind="LEVEL", level_name="EVACUATE")
    assert "Imminent Failure" in out.subject and "EVACUATE" not in out.subject
    for body in (out.text_body, out.html_body):
        assert "Imminent Failure" in body
        assert "imminent failure of the dam" in body      # the EAP action itself
        assert "NORCOM" in body and "KCOEM" in body       # ...and who to call
        assert "vacuate" not in body                      # the EAP no longer says evacuate
    assert out.sms_body.startswith("Crystal Lake Imminent Failure")


def test_all_clear_road_note_only_after_dam_crest(make_alert_config):
    from dataclasses import replace

    cfg = make_alert_config()
    start = datetime(2026, 1, 15, 16, 0, tzinfo=timezone.utc)
    # Peaked at early-warning only (341.3 ft, below the dam crest) -> road was never closed.
    d = replace(_decision(start), current_elevation=339.5, episode_peak_elevation=341.3)
    out = render(d, cfg, kind="ALL_CLEAR", level_name="WARNING")
    assert "SAFETY INSPECTION" not in out.text_body
    assert "safety inspection" not in out.sms_body.lower()


def test_template_dir_override_is_honored(make_alert_config, tmp_path):
    # Provide just the subject template in an override dir; the rest fall back to built-ins.
    (tmp_path / "email_subject.txt").write_text("CUSTOM {{ banner }} {{ p_crest_pct }}")
    cfg = make_alert_config()
    object.__setattr__(cfg, "template_dir", tmp_path)  # frozen dataclass; set for the test

    start = datetime(2026, 1, 15, 16, 0, tzinfo=timezone.utc)
    out = render(_decision(start), cfg, kind="LEVEL", level_name="DANGER")
    assert out.subject == "CUSTOM DANGER 35"
    # Body still rendered from the packaged default.
    assert "Crystal Lake Dam".upper() in out.text_body.upper()


def test_notice_is_three_sections_and_carries_no_resident_content(make_alert_config):
    """Recipients are the dam management team and EAP contacts. Every notice is a summary
    with an action verdict, then status, then forecast — and nothing addressed to lake
    residents, who are not notified automatically."""
    cfg = make_alert_config()
    start = datetime(2026, 7, 15, 16, 0, tzinfo=timezone.utc)
    out = render(_decision(start), cfg, kind="LEVEL", level_name="DANGER")

    for body in (out.text_body.lower(), out.html_body.lower()):
        assert "1. summary" in body and "2. status" in body and "3. forecast" in body
        assert "action" in body                       # the verdict
        assert "for lake residents" not in body       # no resident-audience section
        assert "move your vehicles" not in body       # ...and no resident-directed advice
        assert "not an instruction for you" not in body
    assert "ACTION" in out.sms_body


def test_action_verdict_tracks_the_eap_levels_in_play(make_alert_config):
    """The verdict is the one line a reader must take away, so it has to follow the EAP
    levels the lake is at or forecast to reach — gauge 2.30 ft is the lowest (Emergency
    Level 1), i.e. 340.675 ft absolute."""
    from dataclasses import replace

    cfg = make_alert_config()
    start = datetime(2026, 1, 15, 16, 0, tzinfo=timezone.utc)

    def verdict(current, peak, peak_high):
        d = replace(_decision(start), current_elevation=current, peak_elevation=peak,
                    peak_elevation_high=peak_high, freeboard_ft=342.2 - current)
        return render(d, cfg, kind="LEVEL", level_name="ADVISORY").subject

    # Not even the wettest scenario reaches an EAP level.
    assert "NO EAP ACTION FORECAST" in verdict(339.5, 340.0, 340.5)
    # Only the wettest scenario reaches Emergency Level 1.
    assert "MONITOR — NO EAP ACTION NOW" in verdict(340.0, 340.5, 340.8)
    # The median scenario reaches it.
    assert "ACTION LIKELY REQUIRED" in verdict(340.0, 340.8, 341.0)
    # The lake is already above it.
    assert "ACTION REQUIRED NOW" in verdict(340.8, 341.0, 341.2)


def test_high_end_only_eap_levels_are_a_heads_up_not_a_job_list(make_alert_config):
    """A level only the wettest scenario touches must not print its full EAP action list.
    Doing so puts 'lower the stop logs / alert DSO' next to a single-digit overtop
    probability, which reads as a call to act and buries the levels that need staging."""
    from dataclasses import replace

    cfg = make_alert_config()
    start = datetime(2026, 1, 15, 16, 0, tzinfo=timezone.utc)
    # Median peak 2.13 ft gauge stays under the 2.30 ft Emergency Level 1; only the wettest
    # scenario (2.43 ft) reaches it.
    d = replace(_decision(start), current_elevation=340.0, peak_elevation=340.5,
                peak_elevation_high=340.8, freeboard_ft=2.2)
    out = render(d, cfg, kind="LEVEL", level_name="WARNING")

    for body in (out.text_body, out.html_body):
        assert "Emergency Level 1" in body          # still surfaced...
        assert "HIGH-END SCENARIO ONLY" in body.upper()
        assert "monitor daily" not in body          # ...but without the action list
        assert "EAP LEVELS TO PREPARE FOR" not in body.upper()

    # Once the median scenario reaches it, the actions do appear.
    d2 = replace(d, peak_elevation=340.8, peak_elevation_high=341.0)
    prep = render(d2, cfg, kind="LEVEL", level_name="WARNING")
    for body in (prep.text_body, prep.html_body):
        assert "EAP LEVELS TO PREPARE FOR" in body.upper()
        assert "monitor daily" in body


def test_preventative_measures_scale_to_the_situation(make_alert_config, art):
    """A fixed list reads as boilerplate and gets skipped. Pulling boards is an
    over-reaction at a 0%-overtop advisory and impossible when they are already out.
    Monitoring cadence is deliberately not a specific EAP-unsourced number -- just a
    plain instruction to increase frequency, present whenever the section shows at all."""
    from dataclasses import replace

    cfg = make_alert_config()
    start = datetime(2026, 1, 15, 16, 0, tzinfo=timezone.utc)

    def measures(d, level="ADVISORY"):
        return render(d, cfg, kind="LEVEL", level_name=level).text_body.split(
            "PREVENTATIVE MEASURES")[1]

    # Quiet advisory: nothing near an EAP level, negligible crest risk -> nothing in the
    # message warrants preventative action, so the whole section is omitted.
    quiet = replace(_decision(start, p_crest=0.0), current_elevation=339.5,
                    peak_elevation=340.2, peak_elevation_high=340.6, freeboard_ft=2.7,
                    probabilities={"early_warning": 0.35, "dam_crest": 0.0},
                    stop_logs=StopLogSetting(3, 2), stop_logs_floor=art.stop_logs.floor())
    assert "PREVENTATIVE MEASURES" not in render(quiet, cfg, kind="LEVEL",
                                                 level_name="ADVISORY").text_body

    # Real rise coming, logs still in -> pull them, by spillway.
    rising = replace(quiet, peak_elevation=341.8, peak_elevation_high=342.1,
                     probabilities={"early_warning": 0.9, "dam_crest": 0.35})
    assert "Pull 1 log from the main and 2 from the aux (down to main 2 · aux 0" in measures(rising)
    assert "Increase monitoring frequency." in measures(rising)

    # Same situation at the pull sequence's floor -> say only the emergency step is left.
    bare = replace(rising, stop_logs=StopLogSetting(2, 0))
    assert "Stop logs are down to main 2 · aux 0." in measures(bare) and "Pull " not in measures(bare)

    # A blocked main -> clearing it comes first.
    blocked = replace(rising, stop_logs=StopLogSetting(3, 2, main_blocked=True))
    m = measures(blocked)
    assert "The main spillway is marked blocked" in m
    assert m.index("The main spillway is marked blocked") < m.index("Pull 1 log from the main")


def test_zero_risk_test_notice_omits_preventative_measures(make_alert_config):
    """A rain-triggered TEST notice can fire on forecast rain alone, entirely independent
    of the ladder -- so it can carry 0% overtop probability and no EAP level anywhere in
    play. Printing 'inspect spillways / increase monitoring' under those numbers implies
    the situation warrants action when the message itself says otherwise."""
    from dataclasses import replace

    cfg = make_alert_config()
    start = datetime(2026, 1, 15, 16, 0, tzinfo=timezone.utc)
    # Elevations well below every EAP gauge level: eap_active/eap_forecast are computed
    # from current/peak elevation, not from the probabilities dict below, so both must be
    # lowered together for this to actually be a zero-risk scenario.
    quiet = replace(_decision(start, p_crest=0.0), current_elevation=339.5,
                    peak_elevation=340.2, peak_elevation_high=340.6, freeboard_ft=2.7,
                    probabilities={"early_warning": 0.0, "dam_crest": 0.0})

    out = render(quiet, cfg, kind="TEST")
    for body in (out.text_body, out.html_body):
        assert "PREVENTATIVE MEASURES" not in body.upper()
        assert "Increase monitoring frequency" not in body


def test_every_eap_action_has_a_short_label():
    from lake_rise.alerting.eap import EAP_LEVELS
    for level in EAP_LEVELS:
        assert len(level.short_actions) == len(level.actions)


def test_preventative_short_labels_follow_the_same_conditions(art):
    from lake_rise.alerting.render import preventative_actions
    kw = dict(eap_active=False, eap_likely=False, floor=art.stop_logs.floor())
    pull = preventative_actions(stop_logs=StopLogSetting(3, 2), p_crest_pct=10, **kw)
    assert [(i, s) for i, _, s in pull] == [
        ("pull_logs", "Pull 1 main + 2 aux logs"), ("inspect", "Inspect spillways · clear debris"),
        ("monitor", "Monitor more often")]
    out = preventative_actions(stop_logs=StopLogSetting(2, 0), p_crest_pct=10, **kw)
    assert out[0][::2] == ("logs_out", "Logs at main 2 · aux 0")
    assert preventative_actions(stop_logs=None, p_crest_pct=10, **kw)[0][2] == "Pull stop logs"
    assert preventative_actions(stop_logs=StopLogSetting(3, 2), p_crest_pct=10, eap_active=False,
                                eap_likely=False)[0][2] == "Pull stop logs"     # no floor given
    quiet = preventative_actions(stop_logs=StopLogSetting(3, 2), p_crest_pct=9, **kw)
    assert [i for i, _, _ in quiet] == ["inspect", "monitor"]


def test_preventative_pull_texts_name_each_spillway(art):
    from lake_rise.alerting.render import preventative_actions
    kw = dict(eap_active=True, eap_likely=False, p_crest_pct=0, floor=art.stop_logs.floor())

    def pull(setting):
        return next(a for a in preventative_actions(stop_logs=setting, **kw) if a[0] == "pull_logs")

    _, long, short = pull(StopLogSetting(3, 2))
    assert long.startswith("Pull 1 log from the main and 2 from the aux (down to main 2 · aux 0:")
    assert short == "Pull 1 main + 2 aux logs"
    _, long, short = pull(StopLogSetting(2, 1))
    assert long.startswith("Pull the aux log (down to main 2 · aux 0:")
    assert short == "Pull 1 log from the aux"
    _, long, short = pull(StopLogSetting(3, 0))
    assert long.startswith("Pull 1 log from the main (down to") and short == "Pull 1 log from the main"
    at_floor = preventative_actions(stop_logs=StopLogSetting(2, 0), **kw)
    assert [i for i, _, _ in at_floor][0] == "logs_out" and "pull_logs" not in [i for i, _, _ in at_floor]
    # A blocked main puts clearing it first, still with the pull; the label drops "blocked".
    blocked = preventative_actions(stop_logs=StopLogSetting(2, 0, main_blocked=True), **kw)
    assert [(i, s) for i, _, s in blocked][:2] == [("clear_main", "Clear the main spillway"),
                                                   ("logs_out", "Logs at main 2 · aux 0")]
    # Even on a quiet day a blocked main is worth clearing.
    quiet = preventative_actions(stop_logs=StopLogSetting(3, 2, True), eap_active=False,
                                 eap_likely=False, p_crest_pct=0, floor=art.stop_logs.floor())
    assert [i for i, _, _ in quiet] == ["clear_main", "inspect", "monitor"]
