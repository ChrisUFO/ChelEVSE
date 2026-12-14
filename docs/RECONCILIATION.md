# Energy-history reconciliation runbook (issue #161)

The bridge audits its own energy archive every hour against the charger's
independent day/month meters (`total_day`/`total_month`). When the two
disagree beyond tolerance, something lost energy on one side — the bridge
journals one line and **touches nothing**. This page is what to do when you
see that line. Design detail lives in
[../pi/README.md](../pi/README.md) § "Day reconciliation" and § "Month
reconciliation".

## Anatomy of a warning

```
day reconciliation warning (day 2026-11-21): bridge history 11.420 kwh
(archive 10.100 + pending 1.320) vs charger total_day 11.995 kwh, gap
0.575 kwh (bridge low); likely outage window [2026-11-21 09:00 ->
2026-11-21 12:00] local; no history or session data modified
```

| Field                                         | Meaning                                                                                                                                                                                                                                            |
| --------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `day`/`month reconciliation`                  | Which period drifted. The month line is identical in shape with `(month 2026-11)` and `total_month`.                                                                                                                                               |
| `warning` vs `note`                           | A **warning** means the bridge has proven both sides measure the same period (see below). A `note (…, informational, warning authority not yet granted)` means the same divergence without that proof — read it the same way, with less certainty. |
| `bridge history 11.420 kwh`                   | The bridge's total for the period: today's `history/{date}` document **plus energy still pending** in the accumulator, read together under one lock.                                                                                               |
| `(archive 10.100 + pending 1.320)`            | That total's split: written doc kWh + not-yet-flushed kWh.                                                                                                                                                                                         |
| `vs charger total_day 11.995 kwh`             | The charger's own period counter, from the same `/status` replies the bridge consumes. Both sides are **kWh**.                                                                                                                                     |
| `gap 0.575 kwh (bridge low)`                  | How far apart, and which side is short. Tolerance is `max(0.2 kWh, 1% of the larger side)`.                                                                                                                                                        |
| `likely outage window [09:00 -> 12:00] local` | Last clean evaluation → first divergent observation, Pi-local. The event that lost energy fell in this window (`no clean evaluation yet` = since bridge start).                                                                                    |
| `no history or session data modified`         | The promise: this check never writes, corrects or backfills anything.                                                                                                                                                                              |

Two cousins you may see beside it:

- `… reconciliation rejected (…): charger total_day … is about 1000x the
bridge history …` — not lost energy; the charger counter looks Wh-scaled
  (firmware variant or misconfiguration). Nothing reconciled; check the
  firmware.
- `day/month reconciliation read failed (…)` — Firestore read failed; the
  next tick retries. Not a divergence.

## Investigating a warning

1. Pull the full picture from the journal (the bridge logs to journald as
   `chelevse-bridge`):

   ```sh
   sudo journalctl -u chelevse-bridge --since "2026-11-21 08:00" --no-pager \
     | grep -E "reconciliation"
   sudo journalctl -u chelevse-bridge -b --no-pager | grep -E "(counter (rollover|step dropped|did not reset)|history step dropped)"
   ```

   The counter lines show what the bridge itself observed: rollovers
   (the counter rebasing at its boundary), dropped implausible steps, and
   midnights that passed without a reset; `history step dropped` is the
   same implausibility check applied to the history feed itself.

   For the separate **sessions seam** (`gap_wh`), a successful clean-stop
   checkpoint preserves the measured block across the restart and adds no
   gap of its own. The basis only sees allowed interval deltas, never the
   restored-counter over-count (#267); `interval counter rebaselined:` and
   `interval counter rolled back:` explain those observations without changing
   the verdict contract or rewriting archived records. An outage close that
   passes the two-counter check credits the session basis at the same instant
   as the accepted history step, so matching growth leaves no seam-B gap. A
   lifetime meter step rejected by history cannot corroborate the close. If the
   counters agree only within the 50 Wh allowance, the actual difference can
   remain. A refused or otherwise uncredited close still discloses any
   shortfall on an evaluable day; check for `close tick not credited:` in the
   journal. The archive uses the
   boot snapshot for that prefix, even if
   a backward wall-clock step made its measured interval end appear after
   startup. Reconciliation waits for unresolved marker lookup, live
   classification, or retirement before gathering a verdict. Periodic open-block
   checkpoints limit the unsaved window during growing charge, with healthy
   observations and successful scheduled checkpoints, to the 300 s cadence plus the saved sample's age
   at checkpoint start and the delay in starting and committing the next
   checkpoint. For example, t=300 can save the t=296 sample; a crash at t=599
   then leaves 303 s since the saved sample. Missed observations, failed
   checkpoints, an invalidated provisional merge or split waiting for close or clean shutdown,
   and downtime can still
   leave the session archive short despite a complete day meter. Check the
   last `session checkpoint:` and the subsequent `session resumed:` before
   treating a restart as covered.

2. Read the gap direction:

   - **`bridge low`** (archive < charger): the bridge recorded less than the
     charger delivered — missed intervals. Typical causes: a bridge restart
     or offline span inside the outage window, the charger unreachable for
     part of the day, a power cut while charging (each side loses its own
     unsaved tail — see _Firmware caveats_; the gap can land on either
     side), or implausible charger steps the validator dropped
     (`counter step dropped` lines).
   - **`bridge high`** (archive > charger): the bridge recorded energy the
     charger's period counter does not account for — usually a charger
     counter event: `/emeter.json` loss with a lifetime re-import from RAPI
     `$GU` (the double-count class), a mid-day firmware reflash/reset, or a
     period counter zeroed by a boot before NTP; a power cut while
     charging can land here too when the charger's unsaved tail was the
     longer one (see _Firmware caveats_).

3. Corroborate inside the window: bridge restarts (`journalctl -u
chelevse-bridge --list-boots`, gaps in the log), charger reachability
   lines, `counter step dropped` entries, and the web app's day total for
   the same date.

4. Compare by hand if you need the number: the `history/{date}` document's
   `kwh` + that day's still-pending energy vs the charger's `total_day`
   read over HTTP. The warning's own totals were gathered this way — a
   hand check confirms, it does not extend, the finding.

5. Stop there. The check never repairs anything, and there is no tool to
   run: a divergence is evidence for a human decision (accept the gap,
   or correct history deliberately as an explicit, reviewed change).
   An episode journals one line and stays quiet unless the gap flips
   direction or grows ≥ 1 kWh — silence later in the day is bounding,
   not recovery.

## Charger counter semantics

- **Units**: `total_day`/`total_week`/`total_month`/`total_year`/
  `total_energy` are all **kWh**; lifetime `total_energy` never auto-resets.
- **Boundaries**: period counters reset at the **charger's local midnight**
  (firmware `time_zone` setting), not the Pi's. Weeks start Sunday
  (`total_week` is not compared today).
- **Reboots**: counters survive via `/emeter.json` on the charger's
  filesystem, saved every 5 minutes **while charging**.

## Verifying a known-good day / timezone alignment

The bridge must earn the right to warn (warning authority is **in-memory
only**; every restart — each deploy — drops it and re-earns it, so ~24 h of
informational notes after a deploy is expected, not a fault):

- A `total_day` rollover observed within ±1 h of Pi-local midnight grants
  authority — both sides provably measure the same day in the same zone.
  Journaled as `day reconciliation: warning authority granted (…period and
time-zone alignment verified)`.
- A rollover at the wrong hour **while authority is still unproven**
  keeps comparisons informational with a one-time
  `time-zone or period mismatch suspected` note; once granted, a
  mid-day reset is the restart scenario — no note, and comparisons keep
  warning. A midnight the counter crosses **without** resetting revokes
  authority outright.
- The month needs one clean day comparison first (`month reconciliation:
warning authority granted (one clean day comparison…)`).

To check alignment yourself: read the charger's `time_zone` from its
`/config` endpoint (the same one the bridge polls) and compare with the
Pi's zone (`timedatectl`). If they differ, fix the charger's `time_zone`
and let the next midnight rollover re-grant authority.

## When a day comparison is held

For an accepted HTTP reply, the bridge captures one local observation time
under the apply lock before writes. The meter delta, day and month samples,
and the day checkpoint all use that timestamp. A write that crosses midnight
cannot redate a reply or spend the new month's first comparison slot.

The bridge can accept energy after its last `/status` sample. Before calling
an in-tolerance day clean, it subtracts that later growth from the current
archive-plus-pending total, regardless of whether the energy has flushed.
Accepted energy is tracked per local date for the life of the process, so
advancing past midnight and correcting back cannot erase growth. For each
date, `Δ(archive + pending) = Δ(accepted day kWh)` for the bridge's own
deltas: each accepted delta enters both totals once, and flushing only moves
energy from pending to archive.

There are two ways skew can hold a day comparison:

- An apparently clean comparison hides a charger-high gap beyond tolerance
  at the sample's checkpoint.
- An apparently bridge-high gap could have accumulated since sampling at or
  below ceiling power, and the checkpoint does not show a material bridge-high
  gap already present then. If it does, the comparison follows the usual
  warning rules rather than holding.

A hold produces neither a clean verdict nor a new warning, keeps any existing
day episode open, and leaves the monthly slot unspent. A newer eligible day
and month pair from the same reply can resolve that slot once the day yields
a verdict that is neither skew-held nor rejected.

The day-close marker is separate: it certifies that the **recorded meter**
has settled, with no pending meter delta or overlapping open or pending
session write. It certifies neither charger agreement nor complete session
attribution. History must not gate settlement on `held`.

## Firmware caveats

- Needs gateway firmware **≥ 4.2.2** (this charger runs 8.2.3). Older
  firmware reports no period counters; the bridge logs one startup line
  (`day reconciliation inactive: the charger reports no total_day period
counter (firmware below 4.2.2?); nothing to reconcile`) and stays
  inactive.
- A boot before NTP sync can zero period counters (a 1970 date) — shows up
  as `bridge high`.
- Losing `/emeter.json` re-imports lifetime from RAPI `$GU` and can
  double-count — the classic `bridge high` cause.
- A power cut while charging loses up to 5 minutes of energy on each
  side independently: the charger's tail since its last `/emeter.json`
  save (the 5-minute save cadence) and the bridge's tail since its last
  accumulator flush (the 5-minute flush interval — the
  unclean-power-loss window). At typical charging power (6–11 kW) that
  is 0.5–0.9 kWh per side, well beyond the 0.2 kWh floor — the floor
  covers only ~59 s at ceiling power — so a mid-charge power cut is a
  plausible real divergence cause, in either direction: the side that
  lost more of its unsaved tail reads low.

## What the check never does

Zero Firestore writes. No history or session document is created, mutated
or backfilled; nothing is auto-corrected; no status doc, UI card or push
notification exists for it. Journal lines only.

## Disabling / tuning

`RECONCILE_INTERVAL` in `private/bridge.env` (default `3600` s, hourly)
sets the cadence; `0` disables the loop (confirmed at startup by
`day reconciliation: disabled (RECONCILE_INTERVAL=0)`). The tolerance —
`max(0.2 kWh, 1% of the larger side)` — and the sample freshness window —
one configured feed interval, capped at 240 s — apply to both counters.
A regular tick that skips stale data or holds for skew can retry once on
a new accepted sample without adding a gateway poll. A bridge-high day
gap that already exceeded tolerance at the day checkpoint is not held for
skew. A held month slot is verified on a newer eligible day/month pair
from the same applied reply.
