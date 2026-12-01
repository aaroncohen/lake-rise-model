# Per-spillway stop-log counts and a "main blocked" switch

Status: approved by the operator 2026-11-29 (choices below); implementing.

## Why

Klev's 2026-11-29 dam visit cleared up the counting. The EAP's "winter 2 / summer 3" counts the
**main** spillway: two removable logs (3.5 in boards) on its mortared base board in winter, a 5 in
log added on top in summer. The **aux** carries one 5 in log in winter, two in summer. One shared
count (the 2026-11-25 "EAP logs") can't describe pulling logs from one spillway and not the other,
and below the winter setting the two spillways move differently.

The same visit found **no flow over the main**: debris under the bridge holds the water back, with
a flush planned for Dec 12. The main carries ~3/4 of the rated spillway capacity, so the forecast
needs to be able to assume it is blocked.

## Operator choices (2026-11-29)

1. Count each spillway Klev's way: main = removable logs above the mortared board (winter 2,
   summer 3), aux = its logs (winter 1, summer 2).
2. Summer: one 5 in log on each (main 3 / aux 2), as surveyed (crests 1.397 / 1.407 stick).
3. Home Assistant: the existing `input_number.crystal_lake_stop_logs` becomes the **main** count
   (set back to 2 at deploy; its "boards" unit label stays). A new helper holds the aux count.
4. Debris: log it and add an operator "main blocked" switch (a new `input_boolean`) that the
   forecast honours: blocked = no flow over the main, the aux carries everything.

## Design

- `StopLogSetting(main, aux, main_blocked=False)` (artifact.py) replaces the single int
  everywhere a count travelled: bundle (`stop_logs`, `stop_logs_is_default`), snapshot, live
  conditions, API requests, CLI options, alert decisions, field options, storm records.
- Per-leg geometry in the artifact (`stop_logs.primary` / `.auxiliary`): the surveyed crest at a
  surveyed count, removable log heights bottom first (main 3.5, 3.5, 5 in; aux 5 in; counts past
  the list repeat the last), fixed (mortared) boards, and the leg's winter / summer / max count.
  `crest_stick_ft(n) = crest_at_surveyed - sum(logs[n:surveyed]) + sum(logs[surveyed:n])`.
  Every crest the old single count produced is reproduced exactly (tests pin them).
- `SpillwayControl` gains `primary_blocked`; the spillway gives the primary no flow when set and
  `spill_start_ft` is then the aux crest.
- Recorded counts (archive, helper history, storm records) go through one function,
  `StopLogs.setting_from_record(main_raw, aux_raw, blocked_raw, at)`:
  - before `board_counts_before`: old boards b, EAP logs b - 1, then the legacy table;
  - until `main_counts_from`: EAP logs n through `legacy_eap_counts` (0 → main 2 / aux 0,
    1 → 2/1, 2 → 3/2, 3 → 4/3);
  - from then on: the helper is the main count, the aux helper the aux count (missing: the
    highest aux the pull sequence pairs with that main, else 0).
  The live value goes through the same function (it used to skip it).
- What-if options and alert text follow `stop_logs.pull_sequence` (artifact data, highest
  first: 4/3, 3/2, 2/1, 2/0). Options are the later entries at or below the current setting on both
  spillways, which gives the old [k-1 .. 0] options for every normal setting. Below the last entry
  (the main's two 3.5 in logs) is the EAP's emergency step, text only, as before.
- The field page's stop-log card (operator, 2026-11-30). Candidates, gentlest first
  (`StopLogs.what_if_options`): the pull options; with the main blocked, the main cleared at
  today's logs, then cleared with each pull; last "Pull all", the EAP's emergency step (every
  removable log out, the main cleared too, since a blocked main passes nothing however low its
  logs go). The card shows the useful ones (`field.pick_stop_log_options`), in priority order:
  1. today's setting;
  2. for the worst level today's setting has a chance of reaching (and the lake hasn't), the
     gentlest option that clearly avoids it (no forecast reaches it), else the one leaving the
     least chance of it;
  3. the gentlest step of each lever on its own, if it does anything: pulling logs, and with the
     main blocked, clearing it;
  4. for each milder level, worst first, the gentlest option that clearly avoids it.
  An option no better than a gentler pick (no level's chance lower, middle peak not 0.05 ft lower)
  is skipped; at most five bars, gentlest first. Under each bar is the chance of the worst level
  that option can still reach ("22% Overtop" next to "22% EAP 2"), not always overtopping. The
  chart's scale reaches every level a bar names, so its threshold line is always drawn.
- Archive / gauge-minute store gain `aux_stop_log_count` and `main_blocked`; the forecast log
  stores `stop_logs` {main, aux, main_blocked}.

## Not changing

EAP levels, pool numbers and action text numbers; the Step 6 anchor (rated crests); the old
helper's unit label; the stop-log crest survey values.

## Verification

All tests, both anchors, and an explicit test that every legacy count gives the crests it gave
before. Deploy only after the helpers exist (operator approves creating them).
