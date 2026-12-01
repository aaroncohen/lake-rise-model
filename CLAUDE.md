# CLAUDE.md — guidance for agents working in this repo

Crystal Lake lake-rise model: a small, interpretable HSPF-style interflow-bucket model that
estimates the lake's elevation and projects it forward for dam early-warning. See
[`README.md`](README.md) for orientation and commands.

## Calibration is grounded in field & gauge data — reference and maintain the log

**[`docs/calibration-log.md`](docs/calibration-log.md) is the source of truth for why each
calibrated parameter has the value it does.** It records dam field measurements and
gauge-derived analysis with provenance.

- **Before changing any calibrated parameter** (e.g. `PERC_coeff`, `AGWRC_per_day`,
  `seasonal_agw_default_in`, spillway/leakage terms, the datum offset), **read its entry in
  `docs/calibration-log.md` and the inline `*_comment` in
  [`artifacts/crystal_lake_v0.json`](artifacts/crystal_lake_v0.json) first.** Several values
  are anchored to real observations — do not silently re-tune them away from a gauge number.
- **After any model/calibration change, update the log**: add a dated entry, update the
  parameter table, and keep the artifact `*_comment` in sync. New field/gauge observations go
  there too.
- Some parameters are **deliberately not to be changed without strong cause** — notably the
  spillway weir exponent (1.5), which is corroborated and test-enforced. The log flags these.

## Always-true guardrails

- **Anchors must pass.** After any change touching hydrology or the spillway, run
  `.venv/bin/lake-rise validate` (Step 6 peak 343.1 ± 0.5; summer (2-log) dry-equilibrium 339.6–339.8)
  and `.venv/bin/pytest -q`. Step 6 sits at **~343.00 ft** with `PERC_coeff = 0.30`,
  `IFEXP = 1.5` and `LZSN_in` 9 (2026-11-30): ~0.4 ft above the 342.6 floor, and
  raising `PERC_coeff` or `IFEXP` lowers it. Re-verify both anchors on any subsurface edit.
- **Our rain gauge read ~1.6x the true rain until 2026-11-28 07:50Z** (calibration log
  2026-11-28; Brightwater / Cottage Lake / Hollywood Hill county gauges). Its gains are set on
  the gateway since then; earlier readings are scaled by `piezo_rain_correction`
  (`rain_correction`), applied wherever HA rain enters (`sources.live_ha`, the lake-filter study)
  and once to the stored archive (`lake-rise correct-archive-rain`). Never fit anything on
  uncorrected rain. The correction is provisional: check the gauge against the county gauges
  (Brightwater first) after storms. Run `correct-archive-rain` with the service stopped. If the gains are
  changed on the gateway, the correction needs a new cutover, not an edit of the old one.
- **Stop logs are counted per spillway** (`stop_logs`, `StopLogSetting(main, aux, main_blocked)`,
  2026-11-29): main = removable logs above its mortared base board (winter 2, summer 3), aux = its
  logs (winter 1, summer 2). Crests come from the 2026-11-25 laser survey (main 0.98 / aux 0.99 at
  winter normal, stick ft). The old single "EAP log" count survives only to read history
  (`legacy_eap_counts`, `board_counts_before`, `main_counts_from`), and every old count gives the
  crest it gave before (test-pinned). The `main_blocked` switch (debris under the bridge) gives the
  main no flow. The EAP's levels and pool numbers (0.65 / 0.97 / 1.30) stay as written. Step 6
  runs on the design study's rated crests (`Artifact.rated_control`).
- **Open-water evaporation carries the dry-season lake loss** (`lake_evaporation_in_per_day`,
  derived from on-site data), and stop-log seam leakage is 0. The summer dry-equilibrium anchor
  is held by evaporation, not leakage — change one and re-check the other.
- **The live forecast spins up from the archive** (`antecedent.replay_subsurface`, via
  `LiveHASource.with_archive_spinup`), and `PERC_coeff` is fitted on that same replay. Change one
  and re-check the other. The live forecast, backtest and archive storm records then scale the
  groundwater store to the lake's measured water balance over the prior week
  (`antecedent.replay_with_assimilated_baseflow`, `baseflow_assimilation` in the artifact); the
  `PERC_coeff` fit uses the *pure* replay. On corrected rain it does real work (without it the
  3-month backtest ends +0.47 ft instead of +0.10, 2026-11-28); keep it.
- **The subsurface was refit on corrected rain (2026-11-28):** `AGWRC_per_day` 0.98 (half-life
  ~34 d) carries spring recharge into June, `PERC_coeff` 0.30, and the deep zone is off
  (`deep_zone.capacity_in` 0; the code stays). The deep zone existed only because the over-read
  rain made the fall look like it delivered nothing. Change any of these and re-check the June 13
  06Z delivery (3.07 cfs vs target 3.10), the fall below-crest storms, the storm backtests, the
  multi-week runs (they show error building across storms) and Step 6.
- **Watershed ET and the soil store are new and must be re-checked on every storm** (2026-11-28):
  `monthly_pet_in` is the weather station's reference ET, `LZETP` 0.85, `LZSN_in` 9. After each
  storm, re-run the storm backtests, the multi-week runs and the fall-storm balance (calibration
  log, top open item). The watershed's runoff ramps up progressively as the fall wets the soil
  (2026-11-30: `IFEXP` 3 → 1.5, fitted on the two storms the laser read cleanly, Nov 9 and 15);
  keep tuning it on several storms, never one, and re-check June and Step 6.
- **The lake laser degraded at the 2026-11-27 field visit** (calibration log 2026-11-30): 2–5 valid
  minutes an hour instead of 40–50, and it steps ~0.1 ft in rain and across dropouts. Don't fit
  on its readings from 2026-11-26 22Z until it is checked against the stick and fixed.
- **The live forecast's rain is the calibrated ECMWF ensemble** (`ensemble_rain`,
  `scenarios.ensemble_members`): all 50 members are run; low/median/high and the crossing
  probabilities come from their peaks. `calibration_by_day` is fitted to the corrected gauge
  (2026-11-28 log entry), with a storm-size exponent (`size_exp` 1.4) that shrinks light days
  more than heavy ones. Refit it, don't hand-tune it. The `uncertainty` band is only the fallback (no run
  under `max_run_age_h`) and the page simulator's.
- The live lake reading is filtered (`lake_filter`; docs/plans/lake-filter.md): rain-adaptive and
  model-assisted, falling back to the 30-min median. In rain, or with the rain gauge offline, the
  live reading is today's 30-min median; the filter runs in dry weather only. That median counts
  only minutes with a valid water-surface reading (`lake_filter.median_anchor`, P17), so a
  far-echo gap holds the last valid half hour, not the smoothed sensor's held sample. Its parameters are set by
  `lake-rise lake-filter-study`. Re-run it after the first wet-season storm, after the laser
  remount, and on any change to the replay's inflows or the spillway. Known limit: a rise while
  the rain gauge reads zero (snowmelt, a frozen piezo) keeps the filter stiff, so it lags (+0.05 ft
  at 60 min on a blind 0.1 ft/h rise); it stays until snowmelt is modelled (2026-11-16 dry-only log entry).
- **Flood-peak vs post-rain-recession trade-off (largely relieved, 2026-07-03 #3).** It used to
  be that a single saturation-triggered interflow store couldn't make the Step 6 peak *and*
  sustain the recession from one knob. The #3 wetness-driven interflow generation (interflow
  engages below saturation) added the fast path, so `PERC_coeff` could rise to strengthen the
  slow-store recession without hurting the peak. Interflow *release* is still one timescale
  (IRC); a fuller distributed routing is a future refinement (see the log's "Structural findings").
- The model is pure/framework-free in `model.py`; parameters live only in the JSON artifact
  (no magic numbers in code). Keep it that way.

## Development process

- Major features follow the dev-process skills: design → plan → implement → test.
- Design: [`docs/design.md`](docs/design.md) (the field view, approved 2026-11-14); slice plans go in `docs/plans/`.
- Tests: `.venv/bin/pytest -q`, plus `.venv/bin/lake-rise validate` for the anchors.
