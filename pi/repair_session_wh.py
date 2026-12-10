#!/usr/bin/env python3
"""Owner-run repair for stored session ``wh`` (#195, #229, #242, #254, #255,
#264, #266).

Eight modes, all dry-run by default with ``--apply`` as the only write mode.
Six of them write only the ``wh`` field of the documents they select and
nothing else; the restart-dropped mode writes ``wh`` and ``intervals``,
because the energy it restores has known instants, and the outage-unticked
mode writes both because the energy it restores belongs to a stored interval.

**The legacy mode (the default) — issue #195.** Sessions written before the
bridge accumulated every counter epoch's per-tick deltas into ``wh`` can carry
the last epoch's cumulative beside an energy-complete interval list — `wh`
15956 against a list summing 48038. The web's guard (`web/js/cost.js`
`sessionIntervalsValid`) refuses to price such a list, so the session falls
back to pro-rating a bounded undercount. This mode repairs exactly those
documents: it sets `wh` to the interval sum when the sum exceeds `wh` by more
than the guard's own `max(250 Wh, 2%)` band (decision logic in
`session_wh_repair.py`), and touches nothing else.

The decision is idempotent: once `wh` equals the interval sum the document
reconciles (`|sum - wh| == 0`), so a rerun classifies it `reconcile` and
writes nothing. Every other shape — intervals short, no intervals, unusable
intervals, already reconciling — is reported and left alone. Deliberately
not an automatic backfill: detection-only reconciliation (#161) is the
standing policy; this is the one-time cleanup of the pre-#195 documents.

This mode is era-bounded to that charter: only sessions whose `ended_at`
is strictly before `--before` (default `2026-11-20T18:41:52Z`, the instant
the Pi restarted onto the #195 bridge) are eligible, and a document with no
parseable `ended_at` — anything the bridge has not closed — is skipped, with
one closed at or after the bound, as `after-bound`, never written. A
document carrying `open: true` (a clean stop's checkpoint, #263) is refused
as `open` before the bound, so a live checkpoint is never filed as
`after-bound` (an unmarked document a stop left unclosed keeps its bound
verdict: only the marker proves a block is live).
The bound is the second fence, not the only one: sessions
closed by the post-fix bridge reconcile by construction (the first fence),
but the same-plug-in "reset-to-exactly-0" resume documented in
ARCHITECTURE §4 legitimately has an interval list that exceeds `wh` — there
`wh` is the better figure — and only the era bound keeps the tool off it.
Same-day pre-fix closes before the restart instant remain eligible.

**The carried mode — `--carried ID=ORIGINAL/BASELINE` (#229, DoD 2).**
Records written by a bridge before #229 can carry the previous session's
energy: the charger did not clear its counter across the plug-in boundary, so
the cumulative `session_energy` the record closed with includes the whole
previous charge. Each target names the record, the `wh` the journal recorded
for it (`session recorded: <id> (<wh:g> Wh)`) and the baseline — the previous
record's closing `wh`. A write is proposed only while the document's stored
`wh` still equals the evidenced original, compared at the journal's own
precision (`%g`); the new `wh` is `original - baseline`. That match, not a
`wh <= baseline` test, is what makes the mode idempotent: 1795281665 is
corrected to ~12261 against a baseline of ~2629, so a rerun must recognise
the corrected figure (~12261.2 at journal precision) and skip it. A document
carrying anything else has already been corrected or has changed, is reported
as such, and is never written. `--before` does not apply to these records —
they closed long after that bound.

**The epoch-only mode — `--epoch-only ID=ORIGINAL/PRIOR` (#242).** The
inverse defect: the stored `wh` is only the *later* epoch's cumulative while
the interval list still holds every epoch — `sessions/1795538823` reads
15285.94 against a list summing 16173.6263. A counter cleared in the gap
between two observed charging blocks while the record continued leaves
exactly this shape; a bridge boot in the idle gap is a known reproducer, not
a journalled event for this record (corroborate the later block's cleared
opening, `baseline 0 Wh`, in the journal). Each target names the record, the
`wh` the journal recorded for it (ORIGINAL, the later epoch) and the earlier
epoch's figure (PRIOR); a write is proposed only while the document is still
that exact shape — its stored `wh` equals ORIGINAL, the last interval equals
it, the earlier intervals sum to PRIOR, and the interval sum exceeds the
stored `wh` by more than the web band computed from that stored figure — and
then writes the exact interval sum. A corrected document reads
`already-corrected`, anything else `changed` or `not-epoch-only`, and a named
id with no document `missing`; none of those is ever written, so a rerun is a
no-op. Because classification reads one snapshot and the write follows, the
update is conditioned on that snapshot's `update_time`: a document replaced by
a bridge close or merge in between fails as a write failure and must be
re-classified by a fresh run, never overwritten with the old interval sum.
`--before` does not apply here either.

**The epoch-suffix mode — `--epoch-suffix ID=ORIGINAL/PRIOR` (#255).** The
same merge's other shape: the counter cleared in an idle gap and the post-clear
epoch then continued across a pause on the *carried* counter, so the record
closed once per block and the pre-#245 merge kept the last cumulative.
`sessions/1795978254` reads 9211.117 against a list of 3951.91, 9210.577 and
0.54: the stored figure is the closing cumulative of a two-interval trailing
run, and the earlier epoch sits before it. Each target names the record,
ORIGINAL — the last block's `session recorded` line, which is that epoch's
closing cumulative and the run's sum — and PRIOR, the earlier epoch's line (a
middle line on the same epoch is corroboration, not a figure). A write is
proposed only while exactly one split of the interval list matches both
figures at journal precision, the stored `wh` still equals ORIGINAL, and the
list exceeds it by more than the web band; the write is the exact interval
sum. No split is `not-epoch-suffix`, more than one is `ambiguous-boundary`
(real only for sub-granularity intervals), and a list already inside the band
is `not-epoch-suffix` too. A one-interval tail is the epoch-only shape and
stays outside this mode. A corrected document reads `already-corrected`,
anything else `changed` or `missing`; none of those is ever written, so a
rerun is a no-op. The write is conditioned on the classified snapshot's
`update_time`, exactly as the epoch-only mode's is. `--before` does not apply.

**The epoch-partial mode — `--epoch-partial ID=ORIGINAL/PRIOR` (#254).** The
merge's third shape: the stored `wh` is the later epoch's own energy, but the
earlier epoch was *boot-truncated* — two mid-charge boots left only the part
measured after the last of them in the interval list, while the journal
recorded the epoch's full cumulative at its close. `sessions/1795224371`
reads 16368.62 (epoch 2's energy, the last interval) against a list of 828.364
and 16368.62: epoch 1 closed at 5211.95 in the journal, so the record's own
energy is 5211.95 + 16368.62 = 21580.57. This is the mirror image of the
epoch-only shape: the earlier intervals sum *strictly below* PRIOR, which is
exactly why `--epoch-only` refuses the record. Each target names the record,
ORIGINAL — the last `session recorded` line, which is the later epoch's own
energy — and PRIOR, the earlier epoch's recorded cumulative at its close. A
write is proposed only while the document is still that shape (at least two
usable, non-overlapping intervals in start order, the last equal to ORIGINAL,
the earlier ones summing strictly below PRIOR, and the proposed figure outside
the web band of the stored `wh`), and the write is PRIOR plus the last
interval's energy. An earlier sum equal to or above PRIOR is
`not-epoch-partial` (that is the epoch-only shape, or a different anomaly), as
is a correction already inside the band. A corrected document reads
`already-corrected`, anything else `changed` or `missing`; none of those is
ever written, so a rerun is a no-op. The write is conditioned on the
classified snapshot's `update_time`, exactly as the epoch modes' is.

**The restart-dropped mode — `--restart-dropped ID=START..END/WH[+…]`
(#264).** The inverse defect: the open charging block lived only in memory, so
a bridge restart mid-charge dropped it from the record while the charger's
`session_energy` counter kept its energy. The first tick after each restart
journals `interval opened: baseline <N> Wh`, and the next reopen's baseline
makes the block's energy the difference — so the journal names every dropped
block's open, its end (the previous process's systemd stop) and its exact
energy. Each record therefore *reconciles*: its stored `wh` is the sum of the
intervals the post-restart process wrote, the opposite of every other mode's
predicate, so nothing else in the tool selects these records. Each target
names the record and its blocks; a block whose start opened before the
journal's first entry may name the record's own stored `started_at` with the
literal token `started_at`. A write is proposed only while the document is
still that reconciling shape (a usable, start-ordered interval list whose sum
equals the stored `wh` at journal precision), every block ends inside the
stored span, and no block overlaps a stored interval. The write inserts each
block at its start-order position — a restart drops whichever block was open,
which a record that kept charging after it records no interval for — and sets
`wh` to the merged list's exact sum. A block outside the span reads
`block-outside-span`, one overlapping a stored interval `block-overlaps`, a
named sequence that is not start-ordered or overlaps itself
`blocks-unordered`, and a record that has moved `changed` or `missing`; none of
those is ever written, so a rerun reports `already-corrected`. A record still
carrying `open: true` (a clean stop's checkpoint, #263) reads `open`, checked
before the shape because it reconciles exactly like a dropped-block record
while its list is still growing — the mode must never touch it. This is one of
the two modes that also write `intervals` (the other is `--outage-unticked`);
every other field stays as it was, and the
write is conditioned on the classified snapshot's `update_time` exactly as the
epoch modes' is.

**The stale-restore mode — `--stale-restore ID=ORIGINAL` (#266 § 1).** The
inverse of the legacy mode: the stored `wh` sits *above* an energy-complete
interval list, past the web band, because a watchdog gateway restart made the
charger restore all its counters from a stale checkpoint. `sessions/1795281665`
reads 12261.16 against a list summing 5335.279 (1.729 + 5333.55); the 6.9 kWh
above the list is a figure the counter had already carried before the restore,
not energy, and the record was later "repaired" by `--carried` on an unsound
premise. Each target names the record and ORIGINAL, the stored figure the
operator reads for it (here the 12261.16 `--carried` wrote; the journal's own
last line holds the pre-carried 14890.8). A write is proposed only while the
document is still that shape (a usable, start-ordered list whose sum sits below
the stored figure by more than the web band computed from it) and the stored
`wh` still equals ORIGINAL at journal precision, and the write is the exact
interval sum. A list inside the band, above the stored figure, or unusable is
`not-stale-restore`, a moved figure `changed`, a named id with no document
`missing`, an open charging block `open`; none of those is ever written, so a
rerun reports `already-corrected`. The shape is **necessary, not sufficient**:
a legitimately short list (#229/#254) satisfies it too and its stored `wh` is
the better figure — `1795224371`, `1794598243` and `1792613313` must never be
named, and the journal's stale-restore evidence is what authorises a write.
The write is conditioned on the classified
snapshot's `update_time` exactly as the epoch modes' is.

**The outage-unticked mode — `--outage-unticked ID=ORIGINAL/INTERVAL/ADD`
(#266 § 2).** The record *reconciles* and is still short: the charger gateway
went unreachable while charging, history booked the counter's step across the
gap, and the session path — which measures charging-to-charging steps — closed
the block on the recovering tick without credit. `sessions/1796698797` reads
2089.6419 against its own intervals (2088.6789 + 0.963); the journalled step
across the 31-minute outage was 0.723 kWh, so the figure and the first
interval are each 723 Wh short. Each target names the record (ORIGINAL), the
energy the interval carries (INTERVAL, matched against exactly one stored
interval at journal precision) and the step across the gap (ADD). A write is
proposed only while the record still reconciles, one interval matches and the
stored `wh` still equals ORIGINAL, and it raises that interval's energy and the
record's `wh` by ADD in one conditioned update. No interval at INTERVAL reads
`not-outage-unticked`, more than one `ambiguous-interval`, a moved figure
`changed`, a named id with no document `missing`, an open charging block
`open`; none of those is ever written, so a rerun reports `already-corrected`.
Every other field — the span, `elapsed`, `counter_close_wh` and the other
interval's entry — stays exactly as it was.

Credentials resolve the way the bridge's tooling does —
`GOOGLE_APPLICATION_CREDENTIALS` (the deploy guard's variable), else
`FIREBASE_SERVICE_ACCOUNT` from the environment or `private/bridge.env`
(the bridge's `cfg` semantics, real environment winning, relative paths
anchored at the repo root), else `private/service-account.json` (the deploy
guard's default). When both `GOOGLE_APPLICATION_CREDENTIALS` and the
bridge's `FIREBASE_SERVICE_ACCOUNT` resolve to keys whose `project_id`s
differ, the tool refuses to run at all — in dry-run too — because the
exported deploy variable would silently retarget it to another project
(the deploy guard's own cross-check, `scripts/check-firebase-project.mjs`);
unset `GOOGLE_APPLICATION_CREDENTIALS` or point it at the bridge key.
Run on the Pi with the venv that has google-cloud-firestore:

    pi/.venv/bin/python pi/repair_session_wh.py            # dry run (default)
    pi/.venv/bin/python pi/repair_session_wh.py --apply
    pi/.venv/bin/python pi/repair_session_wh.py \\
        --carried 1795512899=11390.1/11143.5             # one named record
    pi/.venv/bin/python pi/repair_session_wh.py \\
        --epoch-only 1795538823=15285.9/887.686          # the #242 record
    pi/.venv/bin/python pi/repair_session_wh.py \\
        --epoch-suffix 1795978254=9211.12/3951.91        # the #255 record
    pi/.venv/bin/python pi/repair_session_wh.py \\
        --epoch-partial 1795224371=16368.6/5211.95       # the #254 record
    pi/.venv/bin/python pi/repair_session_wh.py \\
        --restart-dropped 1796411787=2026-12-04T19:16:22Z..2026-12-05T00:52:51Z/10461
    pi/.venv/bin/python pi/repair_session_wh.py \\
        --stale-restore 1795281665=12261.16               # the stale restore
    pi/.venv/bin/python pi/repair_session_wh.py \\
        --outage-unticked 1796698797=2089.64/2088.68/723.0
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from session_wh_repair import (  # noqa: E402
    AFTER_BOUND,
    BAD_WH,
    CARRIED_CHANGED,
    CARRIED_CORRECTED,
    CARRIED_MISSING,
    CARRIED_WRITE,
    EPOCH_CHANGED,
    EPOCH_CORRECTED,
    EPOCH_MISSING,
    EPOCH_NOT_EPOCH_ONLY,
    EPOCH_WRITE,
    INTERVALS_SHORT,
    NO_INTERVALS,
    OPEN,
    OUTAGE_AMBIGUOUS,
    OUTAGE_CHANGED,
    OUTAGE_CORRECTED,
    OUTAGE_MISSING,
    OUTAGE_NOT_SHAPE,
    OUTAGE_WRITE,
    PARTIAL_CHANGED,
    PARTIAL_CORRECTED,
    PARTIAL_MISSING,
    PARTIAL_NOT_SHAPE,
    PARTIAL_WRITE,
    RECONCILE,
    REPAIR,
    RESTART_BLOCKS_UNORDERED,
    RESTART_BLOCK_OUTSIDE,
    RESTART_BLOCK_OVERLAPS,
    RESTART_CHANGED,
    RESTART_CORRECTED,
    RESTART_MISSING,
    RESTART_WRITE,
    STALE_CHANGED,
    STALE_CORRECTED,
    STALE_MISSING,
    STALE_NOT_SHAPE,
    STALE_WRITE,
    SUFFIX_AMBIGUOUS,
    SUFFIX_CHANGED,
    SUFFIX_CORRECTED,
    SUFFIX_MISSING,
    SUFFIX_NOT_SHAPE,
    SUFFIX_WRITE,
    UNUSABLE_INTERVALS,
    _endpoint_ms,
    classify_carried,
    classify_epoch_only,
    classify_epoch_partial,
    classify_epoch_suffix,
    classify_outage_unticked,
    classify_restart_dropped,
    classify_session,
    classify_stale_restore,
    parse_before,
    parse_carried_targets,
    parse_epoch_targets,
    parse_outage_targets,
    parse_restart_targets,
    parse_stale_targets,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
BRIDGE_ENV = REPO_ROOT / "private" / "bridge.env"
DEFAULT_KEY = REPO_ROOT / "private" / "service-account.json"
SESSIONS = "sessions"

# The default era bound: the instant the Pi restarted onto the #195 bridge.
# Documents closed strictly before it are the tool's charter (the pre-#195
# undercounts, same-day pre-fix closes included); documents closed at or
# after it are after-bound and never written, which keeps the tool off the
# post-#195 reset-to-exactly-0 resume corner (ARCHITECTURE §4) where wh is
# the better figure. A document carrying `open: true` is refused by its own
# `open` verdict, checked before the bound (#263), so a live checkpoint is
# never mistaken for after-bound.
DEFAULT_BEFORE = "2026-11-20T18:41:52Z"

# The named modes' skip breakdowns, in the report's verdict order.
CARRIED_REFUSALS = (
    OPEN,
    CARRIED_CORRECTED,
    CARRIED_CHANGED,
    CARRIED_MISSING,
)
EPOCH_REFUSALS = (
    OPEN,
    EPOCH_CORRECTED,
    EPOCH_CHANGED,
    EPOCH_MISSING,
    EPOCH_NOT_EPOCH_ONLY,
)
SUFFIX_REFUSALS = (
    OPEN,
    SUFFIX_CORRECTED,
    SUFFIX_CHANGED,
    SUFFIX_MISSING,
    SUFFIX_NOT_SHAPE,
    SUFFIX_AMBIGUOUS,
)
PARTIAL_REFUSALS = (
    OPEN,
    PARTIAL_CORRECTED,
    PARTIAL_CHANGED,
    PARTIAL_MISSING,
    PARTIAL_NOT_SHAPE,
)
RESTART_REFUSALS = (
    OPEN,
    RESTART_CORRECTED,
    RESTART_CHANGED,
    RESTART_MISSING,
    RESTART_BLOCK_OUTSIDE,
    RESTART_BLOCK_OVERLAPS,
    RESTART_BLOCKS_UNORDERED,
)
STALE_REFUSALS = (
    OPEN,
    STALE_CORRECTED,
    STALE_CHANGED,
    STALE_MISSING,
    STALE_NOT_SHAPE,
)
OUTAGE_REFUSALS = (
    OPEN,
    OUTAGE_CORRECTED,
    OUTAGE_CHANGED,
    OUTAGE_MISSING,
    OUTAGE_NOT_SHAPE,
    OUTAGE_AMBIGUOUS,
)

EXPECTED_KEY_PATHS = (
    "  1. $GOOGLE_APPLICATION_CREDENTIALS (absolute, or relative to the "
    "working directory)",
    "  2. $FIREBASE_SERVICE_ACCOUNT, from the environment or "
    f"{BRIDGE_ENV.relative_to(REPO_ROOT)} (relative paths resolve from the "
    "repo root)",
    f"  3. {DEFAULT_KEY.relative_to(REPO_ROOT)} (the deploy guard's default)",
)


def _before_timestamp(value):
    """argparse type: an ISO-8601 instant as epoch milliseconds."""
    ms = parse_before(value)
    if ms is None:
        raise argparse.ArgumentTypeError(f"not an ISO-8601 timestamp: {value!r}")
    return ms


def parse_args(argv):
    """--dry-run is the default; --apply must be explicit and exclusive."""
    parser = argparse.ArgumentParser(
        prog="repair_session_wh.py",
        description=(
            "Owner-run repair of stored session wh, in eight modes. Legacy "
            "mode (#195): sets wh to the interval sum when the sum exceeds "
            "wh by more than max(250 Wh, 2%), era-bounded by --before. "
            "Carried mode (#229): for each --carried target, sets wh to "
            "original - baseline while the stored wh still equals original. "
            "Epoch-only mode (#242): for each --epoch-only target, sets wh "
            "to the exact interval sum while the document is still that "
            "evidenced shape. Epoch-suffix mode (#255): for each "
            "--epoch-suffix target, sets wh to the exact interval sum while "
            "exactly one trailing run of the list matches the journal's "
            "figures. Epoch-partial mode (#254): for each --epoch-partial "
            "target, sets wh to the journal's earlier-epoch figure plus the "
            "later epoch's exact energy while the earlier "
            "intervals sum below that figure. Restart-dropped mode (#264): "
            "for each --restart-dropped target, inserts the journal's dropped "
            "charging blocks in start order and sets wh to the merged list's "
            "sum. Stale-restore mode (#266): for each --stale-restore target, "
            "sets wh to the exact interval sum when the stored figure sits "
            "above an energy-complete list past the web band. "
            "Outage-unticked mode (#266): for each --outage-unticked target, "
            "adds the journalled outage step to the stored figure and to the "
            "one interval that carries it. Dry-run by default; --apply writes "
            "only the wh field of the selected documents, except in "
            "restart-dropped and outage-unticked mode, which also write "
            "intervals."
        ),
        epilog=(
            "Idempotent in every mode: repaired documents reconcile (legacy), "
            "carry the corrected figure (carried), the interval sum "
            "(epoch-only), the whole list's sum (epoch-suffix), the "
            "journal's earlier epoch plus the later epoch's energy "
            "(epoch-partial), the merged interval list (restart-dropped), the "
            "interval sum (stale-restore) or the corrected figure and "
            "interval (outage-unticked), and are skipped on rerun. A record "
            "carrying the open charging-block checkpoint (open: true) is "
            "refused by both new modes."
        ),
        allow_abbrev=False,
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="classify and print the plan without writing (the default)",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help=(
            "write the repaired wh field - plus intervals in restart-dropped "
            "and outage-unticked mode - to Firestore"
        ),
    )
    parser.add_argument(
        "--before",
        metavar="ISO-8601",
        type=_before_timestamp,
        default=_before_timestamp(DEFAULT_BEFORE),
        help=(
            "repair only sessions whose ended_at is strictly before this "
            f"instant (default: {DEFAULT_BEFORE}, the instant the Pi "
            "restarted onto the #195 bridge). Sessions with no parseable "
            "ended_at - live ones included - and sessions closed at or "
            "after the bound are skipped as 'after-bound', and a document "
            "carrying open: true (a clean stop's checkpoint, #263) is "
            "refused as 'open' before the bound - neither is ever "
            "written: post-#195 the same-plug-in reset-to-exactly-0 resume "
            "(ARCHITECTURE §4) legitimately exceeds wh, and there wh is the "
            "better figure. Same-day pre-fix closes before the bound stay "
            "eligible. Does not apply to --carried, --epoch-only, "
            "--epoch-suffix, --epoch-partial, --restart-dropped, "
            "--stale-restore or --outage-unticked targets."
        ),
    )
    named = parser.add_mutually_exclusive_group()
    named.add_argument(
        "--carried",
        metavar="ID=ORIGINAL/BASELINE",
        action="append",
        default=[],
        help=(
            "repair a named record that carries the previous session's "
            "energy (#229) instead of running the era-bounded legacy "
            "classification. ID is the session id, ORIGINAL the wh the "
            "journal recorded for it and BASELINE the previous record's "
            "closing wh; a write is proposed only while the stored wh still "
            "equals ORIGINAL and sets it to ORIGINAL - BASELINE. Comma lists "
            "and repeated flags both work; --before does not apply."
        ),
    )
    named.add_argument(
        "--epoch-suffix",
        metavar="ID=ORIGINAL/PRIOR",
        action="append",
        default=[],
        help=(
            "repair a named record whose wh is the closing cumulative of a "
            "post-clear counter epoch observed as a trailing run of two or "
            "more intervals (#255). ID is the session id, ORIGINAL the "
            "closing cumulative the journal recorded for the run's last "
            "block and PRIOR the earlier epoch's figure; a write is "
            "proposed only while exactly one split of the interval list "
            "matches both at journal precision and sets wh to the exact "
            "interval sum. Comma lists and repeated flags both work; "
            "--before does not apply."
        ),
    )
    named.add_argument(
        "--epoch-partial",
        metavar="ID=ORIGINAL/PRIOR",
        action="append",
        default=[],
        help=(
            "repair a named record whose wh is the later counter epoch's "
            "own energy while its earlier epoch was boot-truncated: the "
            "journal holds that epoch's full cumulative at its close and the "
            "interval list only the post-boot part (#254). ID is the session "
            "id, ORIGINAL the later epoch's recorded energy and PRIOR the "
            "earlier epoch's recorded figure; a write is proposed only while "
            "the earlier intervals sum strictly below PRIOR and sets wh to "
            "PRIOR plus the last interval's energy. Comma lists and repeated "
            "flags both work; --before does not apply."
        ),
    )
    named.add_argument(
        "--restart-dropped",
        metavar="ID=START..END/WH[+…]",
        action="append",
        default=[],
        help=(
            "repair a named record that a mid-charge bridge restart truncated: "
            "the open block lived only in memory, so the record reconciles on "
            "the intervals the post-restart process wrote while the journal "
            "names each dropped block's open, end and exact energy (#264). ID "
            "is the session id; each block is START..END/WH, where the instants "
            "are ISO-8601 with an explicit offset and START may be the literal "
            "'started_at' for a block that opened before the journal's first "
            "entry. A write is proposed only while the record still reconciles "
            "and no block overlaps a stored interval, and inserts every block "
            "in start order, setting wh to the merged list's sum — one of the "
            "two modes that also write intervals (the other is "
            "--outage-unticked). Comma lists, repeated flags and "
            "several '+' blocks per id all work; --before does not apply."
        ),
    )
    named.add_argument(
        "--stale-restore",
        metavar="ID=ORIGINAL",
        action="append",
        default=[],
        help=(
            "repair a named record whose stored wh sits above an "
            "energy-complete interval list, past the web band, because a "
            "watchdog gateway restart made the charger restore its counters "
            "from a stale checkpoint (#266). ID is the session id and ORIGINAL "
            "the stored wh the operator reads for it (the journal's own last "
            "line only while the bridge wrote that figure); a write is "
            "proposed only while the stored wh still equals ORIGINAL and sets "
            "it to the exact interval sum, leaving intervals and every other "
            "field untouched. Comma lists and repeated flags both work; "
            "--before does not apply."
        ),
    )
    named.add_argument(
        "--outage-unticked",
        metavar="ID=ORIGINAL/INTERVAL/ADD",
        action="append",
        default=[],
        help=(
            "repair a named record that reconciles with its interval list "
            "while the energy drawn during a charger-gateway outage was never "
            "credited to it (#266). ID is the session id, ORIGINAL the wh the "
            "journal recorded, INTERVAL the energy the affected interval "
            "carries and ADD the journalled step across the outage; a write is "
            "proposed only while the record still reconciles, exactly one "
            "interval matches INTERVAL and the stored wh still equals "
            "ORIGINAL, and adds ADD to that interval and to wh in one "
            "conditioned update. Comma lists and repeated flags both work; "
            "--before does not apply."
        ),
    )
    named.add_argument(
        "--epoch-only",
        metavar="ID=ORIGINAL/PRIOR",
        action="append",
        default=[],
        help=(
            "repair a named record whose wh is only the later counter "
            "epoch's cumulative while its interval list holds every epoch "
            "(#242). ID is the session id, ORIGINAL the wh the journal "
            "recorded for it and PRIOR the earlier epoch's figure; a write "
            "is proposed only while the document is still that shape and "
            "sets wh to the exact interval sum. Comma lists and repeated "
            "flags both work; --before does not apply."
        ),
    )
    args = parser.parse_args(argv)
    try:
        args.carried = parse_carried_targets(args.carried)
        args.epoch_only = parse_epoch_targets(args.epoch_only)
        args.epoch_suffix = parse_epoch_targets(args.epoch_suffix, flag="--epoch-suffix")
        args.epoch_partial = parse_epoch_targets(
            args.epoch_partial, flag="--epoch-partial"
        )
        args.restart_dropped = parse_restart_targets(args.restart_dropped)
        args.stale_restore = parse_stale_targets(args.stale_restore)
        args.outage_unticked = parse_outage_targets(args.outage_unticked)
    except ValueError as error:
        # A usage error, exit 2, before any credential or collection is read.
        parser.error(str(error))
    return args


def load_env_file(path):
    """KEY=VALUE lines; blanks, comments and lines without '=' skipped.

    The same semantics as ``bridge.load_env_file``, kept local so this
    script does not import the whole bridge.
    """
    values = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip().strip("'\"")
    return values


def _resolve_key_file(key_path):
    """Anchor a possibly-relative key path: the working directory first,
    then the repo root (the bridge anchors FIREBASE_SERVICE_ACCOUNT there;
    GOOGLE_APPLICATION_CREDENTIALS is conventionally CWD-relative)."""
    key_file = Path(key_path)
    if key_file.is_absolute():
        return key_file
    candidates = [key_file, REPO_ROOT / key_file]
    return next(
        (candidate for candidate in candidates if candidate.is_file()),
        candidates[0],
    )


def resolve_service_account_key(environ):
    """The service-account key path (the deploy-guard default when unset).

    Real environment first, then ``private/bridge.env`` — the bridge's own
    precedence — with the deploy guard's variable and default on either
    side: GOOGLE_APPLICATION_CREDENTIALS, FIREBASE_SERVICE_ACCOUNT,
    private/service-account.json.
    """
    file_env = load_env_file(BRIDGE_ENV)

    def cfg(name):
        return environ.get(name) or file_env.get(name)

    key_path = (
        environ.get("GOOGLE_APPLICATION_CREDENTIALS")
        or cfg("FIREBASE_SERVICE_ACCOUNT")
        or str(DEFAULT_KEY)
    )
    return _resolve_key_file(key_path)


def _key_project_id(key_file):
    """The key file's ``project_id``, or None when the key is unreadable."""
    try:
        key = json.loads(key_file.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(key, dict):
        return None
    project = key.get("project_id")
    return project if isinstance(project, str) and project else None


def project_mismatch(environ):
    """The GAC-vs-bridge-key clash, when both name different projects.

    GOOGLE_APPLICATION_CREDENTIALS silently wins the precedence above, so a
    deploy key exported for the web tooling would retarget this repair to
    another project without a word. When both it and the bridge's
    FIREBASE_SERVICE_ACCOUNT resolve to readable keys whose project_ids
    differ, return ``(gac_path, fsa_path, gac_project, fsa_project)``;
    anything else — either variable unset, either key unreadable, the same
    file, or the same project — is None and the normal resolution stands
    (the cross-check the deploy guard performs,
    ``scripts/check-firebase-project.mjs``).
    """
    file_env = load_env_file(BRIDGE_ENV)
    gac = environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    fsa = environ.get("FIREBASE_SERVICE_ACCOUNT") or file_env.get(
        "FIREBASE_SERVICE_ACCOUNT"
    )
    if not gac or not fsa:
        return None
    gac_file = _resolve_key_file(gac)
    fsa_file = _resolve_key_file(fsa)
    if str(gac_file) == str(fsa_file):
        return None
    gac_project = _key_project_id(gac_file)
    fsa_project = _key_project_id(fsa_file)
    if gac_project is None or fsa_project is None or gac_project == fsa_project:
        return None
    return gac_file, fsa_file, gac_project, fsa_project


def make_client(key_file):
    """A google-cloud-firestore client for the key's own project."""
    from google.cloud import firestore
    from google.oauth2 import service_account

    try:
        key = json.loads(key_file.read_text())
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(
            f"cannot read service-account key {key_file}: {error}"
        ) from None
    if not key.get("project_id"):
        raise RuntimeError(f"no project_id in service-account key: {key_file}")
    credentials = service_account.Credentials.from_service_account_file(str(key_file))
    return firestore.Client(project=key["project_id"], credentials=credentials)


def fail_no_credentials(apply):
    """Print the exact paths the key is expected at; a non-zero exit."""
    print(
        "repair_session_wh: no service-account key - Firestore is unreachable.",
        file=sys.stderr,
    )
    if apply:
        print(
            "--apply refused: writes require explicit credentials.",
            file=sys.stderr,
        )
    print("Expected the key at one of:", file=sys.stderr)
    for line in EXPECTED_KEY_PATHS:
        print(line, file=sys.stderr)
    return 1


def fail_project_mismatch(mismatch):
    """The refusal: both paths, both projects, the remedy; a non-zero exit."""
    gac_file, fsa_file, gac_project, fsa_project = mismatch
    print(
        "repair_session_wh: refusing to run - the credential variables "
        "point at two projects.",
        file=sys.stderr,
    )
    print(
        f"  GOOGLE_APPLICATION_CREDENTIALS: {gac_file} (project {gac_project})",
        file=sys.stderr,
    )
    print(
        f"  FIREBASE_SERVICE_ACCOUNT:       {fsa_file} (project {fsa_project})",
        file=sys.stderr,
    )
    print(
        "unset GOOGLE_APPLICATION_CREDENTIALS or point it at the bridge key.",
        file=sys.stderr,
    )
    return 1


def collect(db, before=None):
    """Classify every sessions document, id-sorted for a stable report.

    Each row carries the document's raw ``ended_at`` beside the decision,
    so the report can show the era the bound judged it by.
    """
    rows = []
    for snapshot in db.collection(SESSIONS).stream():
        document = snapshot.to_dict() or {}
        decision = classify_session(document, before)
        rows.append((snapshot.id, decision, document.get("ended_at")))
    rows.sort(key=lambda row: row[0])
    return rows


def _format_ended(ended_at):
    """The row's era evidence: ``YYYY-MM-DD HH:MMZ`` in UTC, or ``n/a`` when
    the document carries nothing parseable (a live session, a malformed
    value).

    Parsed with the decision's own endpoint rules, so the column shows
    exactly the instant the ``--before`` bound was evaluated against.
    """
    ms = _endpoint_ms(ended_at)
    if ms is None:
        return "n/a"
    try:
        ended = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return "n/a"
    return ended.strftime("%Y-%m-%d %H:%MZ")


def print_report(rows):
    """The table: every classification but reconcile, its figures, and the
    ``ended_at`` era the bound judged each row by."""
    shown = [row for row in rows if row[1].classification != RECONCILE]
    if not shown:
        print(f"no {SESSIONS} document diverges; nothing to repair.")
        return
    header = (
        f"{'session':<20} {'class':<20} {'ended':<17} {'wh':>12} "
        f"{'interval sum':>13} {'proposed wh':>12}"
    )
    print(header)
    print("-" * len(header))
    for doc_id, decision, ended_at in shown:
        wh = f"{decision.wh:.1f}" if decision.wh is not None else "n/a"
        total = (
            f"{decision.interval_sum:.1f}"
            if decision.interval_sum is not None
            else "n/a"
        )
        proposed = (
            f"{decision.repaired_wh:.1f}" if decision.repaired_wh is not None else "-"
        )
        print(
            f"{doc_id:<20} {decision.classification:<20} "
            f"{_format_ended(ended_at):<17} {wh:>12} {total:>13} "
            f"{proposed:>12}"
        )


def print_summary(rows):
    counts = {}
    for _, decision, _ended in rows:
        counts[decision.classification] = counts.get(decision.classification, 0) + 1
    skipped = ", ".join(
        f"{counts.get(name, 0)} {name}"
        for name in (
            OPEN,
            RECONCILE,
            AFTER_BOUND,
            INTERVALS_SHORT,
            NO_INTERVALS,
            UNUSABLE_INTERVALS,
            BAD_WH,
        )
    )
    print(
        f"summary: {counts.get(REPAIR, 0)} repaired, "
        f"{len(rows) - counts.get(REPAIR, 0)} skipped ({skipped})"
    )


def apply_repairs(db, rows):
    """Write only the wh field of each repair document; log every write."""
    failures = 0
    for doc_id, decision, _ended in rows:
        if decision.classification != REPAIR:
            continue
        try:
            # A single-field update: every other field — intervals included —
            # is untouched, and no document is ever replaced.
            db.collection(SESSIONS).document(doc_id).update(
                {"wh": decision.repaired_wh}
            )
        except Exception as error:  # noqa: BLE001 — report and keep going
            failures += 1
            print(f"FAILED sessions/{doc_id}: {error}")
            continue
        print(
            f"applied sessions/{doc_id}: wh {decision.wh:.1f} -> "
            f"{decision.repaired_wh:.1f}"
        )
    return failures


def _named_documents(db):
    """One read of the collection as ``{id: document}`` for a named verdict.

    The collection holds one document per completed plug-in, so a
    whole-collection snapshot is cheap and gives every named verdict the same
    evidence snapshot.
    """
    documents = {}
    for snapshot in db.collection(SESSIONS).stream():
        documents[snapshot.id] = snapshot.to_dict() or {}
    return documents


def _named_snapshots(db):
    """One read of the collection as ``{id: snapshot}``, version included.

    The epoch mode needs each snapshot's ``update_time`` as the compare-and-set
    precondition for its write: classification and write are separate steps,
    and a bridge close or merge between them replaces the document. Keeping the
    snapshot (not just ``to_dict()``) retains that version.
    """
    snapshots = {}
    for snapshot in db.collection(SESSIONS).stream():
        snapshots[snapshot.id] = snapshot
    return snapshots


def collect_carried(db, targets):
    """The verdict for every named target, in the operator's order.

    A named id that is absent is reported, not guessed.
    """
    documents = _named_documents(db)
    return [
        (
            target.session_id,
            classify_carried(
                documents.get(target.session_id), target.original, target.baseline
            ),
        )
        for target in targets
    ]


def _raw_figure(value):
    """A stored value exactly as Firestore returned it (or ``n/a``)."""
    return "n/a" if value is None else str(value)


def _energy(value):
    """A figure the operator compares with the evidenced table: hundredths of
    a Wh, which is the precision that table carries."""
    return f"{value:.2f}"


def _energy4(value):
    """A figure at the precision the #266 evidence carries: ten-thousandths of
    a Wh (2812.6419), because both modes' targets are named that way."""
    return f"{value:.4f}"


def print_carried_report(rows):
    """The carried mode's table: per named record, the stored ``wh``, the
    interval sum (a cross-check only), the baseline, the evidenced original,
    the proposed ``wh`` and the verdict."""
    header = (
        f"{'session':<20} {'verdict':<18} {'stored wh':>12} {'int. sum':>12} "
        f"{'baseline':>10} {'original':>10} {'proposed wh':>12}"
    )
    print(header)
    print("-" * len(header))
    for doc_id, decision in rows:
        total = (
            _energy(decision.interval_sum)
            if decision.interval_sum is not None
            else "n/a"
        )
        proposed = (
            _energy(decision.proposed_wh) if decision.proposed_wh is not None else "-"
        )
        print(
            f"{doc_id:<20} {decision.classification:<18} "
            f"{_raw_figure(decision.stored_wh):>12} {total:>12} "
            f"{_energy(decision.baseline):>10} {_energy(decision.original):>10} "
            f"{proposed:>12}"
        )


def print_carried_summary(rows):
    counts = {}
    for _, decision in rows:
        counts[decision.classification] = counts.get(decision.classification, 0) + 1
    skipped = ", ".join(
        f"{counts.get(name, 0)} {name}" for name in CARRIED_REFUSALS
    )
    print(
        f"summary: {counts.get(CARRIED_WRITE, 0)} to write, "
        f"{len(rows) - counts.get(CARRIED_WRITE, 0)} skipped ({skipped})"
    )


def _write_wh_rows(db, rows, verdict, preconditions=None, energy=_energy):
    """Write only the wh field of each row carrying ``verdict``; log every write.

    Returns ``(applied, failed)`` — what actually happened, not what the plan
    proposed, so the apply-mode summary can report the outcome. A single-field
    update: every other field — intervals included — is untouched, and no
    document is ever replaced.

    With ``preconditions`` (``{id: update_time}``, the epoch mode) each update
    is a compare-and-set: the write succeeds only while the document is still
    the version that was classified, so a bridge close or merge that replaced
    it between classification and write fails as a write failure instead of
    installing the old interval sum over a newer aggregate. A row without a
    retained version is never written. Without ``preconditions`` (the carried
    mode) the update is unconditional, exactly as before. ``energy`` formats
    the proposed figure in the log: the default two decimals, or the #266
    modes' four for the precision their evidence carries.
    """
    applied = 0
    failures = 0
    for doc_id, decision in rows:
        if decision.classification != verdict:
            continue
        options = {}
        if preconditions is not None:
            precondition = preconditions.get(doc_id)
            if precondition is None:
                failures += 1
                print(
                    f"FAILED sessions/{doc_id}: no snapshot version to condition "
                    "the write on; re-run"
                )
                continue
            options["option"] = db.write_option(last_update_time=precondition)
        try:
            db.collection(SESSIONS).document(doc_id).update(
                {"wh": decision.proposed_wh}, **options
            )
        except Exception as error:  # noqa: BLE001 — report and keep going
            failures += 1
            print(f"FAILED sessions/{doc_id}: {error}")
            continue
        applied += 1
        print(
            f"applied sessions/{doc_id}: wh {_raw_figure(decision.stored_wh)} -> "
            f"{energy(decision.proposed_wh)}"
        )
    return applied, failures


def apply_carried(db, rows):
    """Write only the wh field of each 'write' row; log every write.

    Returns ``(applied, failed)`` — what actually happened, not what the plan
    proposed, so the apply-mode summary can report the outcome.
    """
    return _write_wh_rows(db, rows, CARRIED_WRITE)


def print_carried_outcome(rows, applied, failed):
    """The apply mode's summary: what the writes did, not what the plan said.

    The pre-write plan's ``N to write`` goes stale the moment one write fails
    (every row it counted was a ``write`` when it printed), so apply mode
    restates the outcome instead: how many writes landed, how many failed, and
    which rows were skipped for reasons no write could change.
    """
    counts = {}
    for _, decision in rows:
        counts[decision.classification] = counts.get(decision.classification, 0) + 1
    skipped = ", ".join(
        f"{counts.get(name, 0)} {name}" for name in CARRIED_REFUSALS
    )
    print(
        f"summary: {applied} applied, {failed} failed, "
        f"{len(rows) - counts.get(CARRIED_WRITE, 0)} skipped ({skipped})"
    )


def run_carried(db, key_file, args):
    """The carried mode's run: its own report and summary, --before unused."""
    mode = (
        "APPLY - writing only the wh field of 'write' rows"
        if args.apply
        else "DRY RUN - no writes"
    )
    print(mode)
    print(f"project {db.project} / collection {SESSIONS} / key {key_file}")
    print(
        f"carried mode: {len(args.carried)} named session(s); --before does not apply"
    )
    print()

    rows = collect_carried(db, args.carried)
    print_carried_report(rows)
    print()
    if args.apply:
        applied, failures = apply_carried(db, rows)
        if failures:
            print(f"\n{failures} write(s) failed")
        print()
        print_carried_outcome(rows, applied, failures)
        return 1 if failures else 0
    print("dry run: no writes. Re-run with --apply to write the proposed wh.")
    print()
    print_carried_summary(rows)
    return 0


def _collect_named(db, targets, classify):
    """One evidence snapshot, one verdict per named target.

    ``classify`` is the mode's verdict: ``classify_epoch_only``,
    ``classify_epoch_suffix`` or ``classify_epoch_partial``. Every verdict sees
    the same snapshot, and a named id that is absent is reported, not guessed.
    Returns ``(rows, preconditions)``, where ``preconditions`` maps each named
    id to the snapshot's ``update_time`` — the compare-and-set token its write
    must still match when ``--apply`` runs.
    """
    snapshots = _named_snapshots(db)
    rows = []
    preconditions = {}
    for target in targets:
        snapshot = snapshots.get(target.session_id)
        document = snapshot.to_dict() if snapshot is not None else None
        rows.append(
            (
                target.session_id,
                classify(document, target.original, target.prior),
            )
        )
        if snapshot is not None:
            preconditions[target.session_id] = snapshot.update_time
    return rows, preconditions


def collect_epoch(db, targets):
    """The verdict for every named target, in the operator's order.

    The epoch-only mode's call: ``classify_epoch_only`` over the shared
    one-snapshot read. The retained snapshot versions are the write's
    compare-and-set preconditions (see ``_collect_named``).
    """
    return _collect_named(db, targets, classify_epoch_only)


def collect_suffix(db, targets):
    """The verdict for every named target, in the operator's order.

    The epoch-suffix mode's call: the same one-snapshot read and retained
    versions as the epoch mode, with ``classify_epoch_suffix`` as the verdict.
    """
    return _collect_named(db, targets, classify_epoch_suffix)


def collect_partial(db, targets):
    """The verdict for every named target, in the operator's order.

    The epoch-partial mode's call: the same one-snapshot read and retained
    versions as the epoch modes, with ``classify_epoch_partial`` as the
    verdict.
    """
    return _collect_named(db, targets, classify_epoch_partial)


def collect_restart(db, targets):
    """The verdict for every named target, in the operator's order.

    The restart-dropped mode's read: one collection snapshot for every named
    verdict, with the snapshot's ``update_time`` retained as the write's
    compare-and-set token. A named id that is absent is reported, not guessed.
    """
    snapshots = _named_snapshots(db)
    rows = []
    preconditions = {}
    for target in targets:
        snapshot = snapshots.get(target.session_id)
        document = snapshot.to_dict() if snapshot is not None else None
        rows.append(
            (
                target.session_id,
                classify_restart_dropped(document, target.blocks),
            )
        )
        if snapshot is not None:
            preconditions[target.session_id] = snapshot.update_time
    return rows, preconditions


def collect_stale(db, targets):
    """The verdict for every named target, in the operator's order.

    The stale-restore mode's read: one collection snapshot for every named
    verdict, with the snapshot's ``update_time`` retained as the write's
    compare-and-set token. A named id that is absent is reported, not guessed.
    """
    snapshots = _named_snapshots(db)
    rows = []
    preconditions = {}
    for target in targets:
        snapshot = snapshots.get(target.session_id)
        document = snapshot.to_dict() if snapshot is not None else None
        rows.append(
            (
                target.session_id,
                classify_stale_restore(document, target.original),
            )
        )
        if snapshot is not None:
            preconditions[target.session_id] = snapshot.update_time
    return rows, preconditions


def collect_outage(db, targets):
    """The verdict for every named target, in the operator's order.

    The outage-unticked mode's read: the same one-snapshot evidence and
    retained versions, with each target's three figures handed to the
    classifier.
    """
    snapshots = _named_snapshots(db)
    rows = []
    preconditions = {}
    for target in targets:
        snapshot = snapshots.get(target.session_id)
        document = snapshot.to_dict() if snapshot is not None else None
        rows.append(
            (
                target.session_id,
                classify_outage_unticked(
                    document,
                    target.original,
                    target.interval_wh,
                    target.add,
                ),
            )
        )
        if snapshot is not None:
            preconditions[target.session_id] = snapshot.update_time
    return rows, preconditions


def print_epoch_report(rows):
    """The epoch-only table: per named record, the stored ``wh``, the interval
    sum (the proposed figure), the prior, the evidenced original, the proposed
    ``wh`` and the verdict."""
    _print_named_report(rows)


def print_suffix_report(rows):
    """The epoch-suffix table: the epoch-only columns plus the selected run.

    The last column names the trailing run the evidence selected — its
    interval count and the instant it begins, the boundary the operator ties
    to the journal's ``interval opened: baseline 0 Wh`` line — or ``-`` when
    no run matched.
    """
    _print_named_report(rows, tail=True)


def print_partial_report(rows):
    """The epoch-partial table: the epoch-only columns, no tail column."""
    _print_named_report(rows)


def print_restart_report(rows):
    """The restart-dropped tables: per record, then every named block.

    The record table prints the stored ``wh`` (raw), the stored interval sum,
    the block count (the repair is additive, so the count is what the record
    gains — ``N of M`` when the stored list already carries some of the named
    blocks), the proposed merged sum and the verdict. The block table then
    names each block the evidence supplied — its start (``started_at`` when the
    target used the record's own start token), its end and its energy — so
    every figure can be compared with the issue's table and the journal.
    """
    header = (
        f"{'session':<20} {'verdict':<18} {'stored wh':>12} {'int. sum':>12} "
        f"{'blocks':>6} {'proposed wh':>12}"
    )
    print(header)
    print("-" * len(header))
    for doc_id, decision in rows:
        total = (
            _energy(decision.interval_sum) if decision.interval_sum is not None else "n/a"
        )
        proposed = (
            _energy(decision.proposed_wh) if decision.proposed_wh is not None else "-"
        )
        missing = len(decision.blocks) - len(decision.present)
        blocks = (
            f"{missing} of {len(decision.blocks)}"
            if decision.present
            else str(missing)
        )
        print(
            f"{doc_id:<20} {decision.classification:<18} "
            f"{_raw_figure(decision.stored_wh):>12} {total:>12} "
            f"{blocks:>6} {proposed:>12}"
        )
    print()
    print("named blocks:")
    header = f"{'session':<20} {'start':<21} {'end':<21} {'wh':>10}"
    print(header)
    print("-" * len(header))
    for doc_id, decision in rows:
        for block in decision.blocks:
            start = (
                block.started_at
                if isinstance(block.started_at, str)
                else _format_instant(block.started_at)
            )
            print(
                f"{doc_id:<20} {start:<21} "
                f"{_format_instant(block.ended_at):<21} {_energy(block.wh):>10}"
            )


def print_stale_report(rows):
    """The stale-restore table: per named record, the stored ``wh`` (raw), the
    interval sum (the proposed figure), the evidenced original, the proposed
    ``wh`` and the verdict."""
    header = (
        f"{'session':<20} {'verdict':<18} {'stored wh':>12} {'int. sum':>12} "
        f"{'original':>12} {'proposed wh':>12}"
    )
    print(header)
    print("-" * len(header))
    for doc_id, decision in rows:
        total = (
            _energy4(decision.interval_sum)
            if decision.interval_sum is not None
            else "n/a"
        )
        proposed = (
            _energy4(decision.proposed_wh)
            if decision.proposed_wh is not None
            else "-"
        )
        print(
            f"{doc_id:<20} {decision.classification:<18} "
            f"{_raw_figure(decision.stored_wh):>12} {total:>12} "
            f"{_energy4(decision.original):>12} {proposed:>12}"
        )


def print_outage_report(rows):
    """The outage-unticked tables: per record, then the matched interval.

    The record table prints the stored ``wh`` (raw), the stored interval sum,
    the journalled ADD, the proposed figure and the verdict. The second table
    names the interval the evidence selected — its stored span, its current
    energy and the energy the write gives it (``-`` when no write is proposed)
    — so the operator can tie every figure to the journal and the issue's
    table.
    """
    header = (
        f"{'session':<20} {'verdict':<18} {'stored wh':>12} {'int. sum':>12} "
        f"{'add':>12} {'proposed wh':>12}"
    )
    print(header)
    print("-" * len(header))
    for doc_id, decision in rows:
        total = (
            _energy4(decision.interval_sum)
            if decision.interval_sum is not None
            else "n/a"
        )
        proposed = (
            _energy4(decision.proposed_wh)
            if decision.proposed_wh is not None
            else "-"
        )
        print(
            f"{doc_id:<20} {decision.classification:<18} "
            f"{_raw_figure(decision.stored_wh):>12} {total:>12} "
            f"{_energy4(decision.add):>12} {proposed:>12}"
        )
    print()
    print("matched interval:")
    header = (
        f"{'session':<20} {'start':<21} {'end':<21} {'wh':>12} {'new wh':>12}"
    )
    print(header)
    print("-" * len(header))
    for doc_id, decision in rows:
        if decision.matched is None:
            continue
        new_wh = (
            _energy4(decision.proposed_interval_wh)
            if decision.proposed_interval_wh is not None
            else "-"
        )
        print(
            f"{doc_id:<20} {_format_instant(decision.matched_started_at):<21} "
            f"{_format_instant(decision.matched_ended_at):<21} "
            f"{_energy4(decision.matched_wh):>12} {new_wh:>12}"
        )


def _format_instant(value):
    """A stored interval endpoint rendered as UTC ``YYYY-MM-DDTHH:MM:SSZ``."""
    ms = _endpoint_ms(value)
    if ms is None:
        return "n/a"
    try:
        instant = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return "n/a"
    return instant.strftime("%Y-%m-%dT%H:%M:%SZ")


def _tail(decision):
    """The selected trailing run: ``N from <instant>``, or ``-`` when none."""
    if decision.tail == 0:
        return "-"
    return f"{decision.tail} from {_format_instant(decision.tail_from)}"


def _print_named_report(rows, tail=False):
    """The shared named-mode table; ``tail`` adds the selected-run column."""
    header = (
        f"{'session':<20} {'verdict':<18} {'stored wh':>12} {'int. sum':>12} "
        f"{'prior':>10} {'original':>10} {'proposed wh':>12}"
    )
    if tail:
        header += f" {'tail':>27}"
    print(header)
    print("-" * len(header))
    for doc_id, decision in rows:
        total = (
            _energy(decision.interval_sum) if decision.interval_sum is not None else "n/a"
        )
        proposed = (
            _energy(decision.proposed_wh) if decision.proposed_wh is not None else "-"
        )
        row = (
            f"{doc_id:<20} {decision.classification:<18} "
            f"{_raw_figure(decision.stored_wh):>12} {total:>12} "
            f"{_energy(decision.prior):>10} {_energy(decision.original):>10} "
            f"{proposed:>12}"
        )
        if tail:
            row += f" {_tail(decision):>27}"
        print(row)


def _skipped(counts, refused):
    """The skip breakdown, in the report's verdict order."""
    return ", ".join(f"{counts.get(name, 0)} {name}" for name in refused)


def print_epoch_summary(rows):
    _print_named_summary(rows, EPOCH_WRITE, EPOCH_REFUSALS)


def print_suffix_summary(rows):
    _print_named_summary(rows, SUFFIX_WRITE, SUFFIX_REFUSALS)


def print_partial_summary(rows):
    _print_named_summary(rows, PARTIAL_WRITE, PARTIAL_REFUSALS)


def print_restart_summary(rows):
    _print_named_summary(rows, RESTART_WRITE, RESTART_REFUSALS)


def print_stale_summary(rows):
    _print_named_summary(rows, STALE_WRITE, STALE_REFUSALS)


def print_outage_summary(rows):
    _print_named_summary(rows, OUTAGE_WRITE, OUTAGE_REFUSALS)


def _print_named_summary(rows, verdict, refused):
    counts = {}
    for _, decision in rows:
        counts[decision.classification] = counts.get(decision.classification, 0) + 1
    print(
        f"summary: {counts.get(verdict, 0)} to write, "
        f"{len(rows) - counts.get(verdict, 0)} skipped "
        f"({_skipped(counts, refused)})"
    )


def print_epoch_outcome(rows, applied, failed):
    """The apply mode's summary: what the writes did, not what the plan said."""
    _print_named_outcome(rows, applied, failed, EPOCH_WRITE, EPOCH_REFUSALS)


def print_suffix_outcome(rows, applied, failed):
    """The epoch-suffix apply summary: writes landed, failed and skips."""
    _print_named_outcome(rows, applied, failed, SUFFIX_WRITE, SUFFIX_REFUSALS)


def print_partial_outcome(rows, applied, failed):
    """The epoch-partial apply summary: writes landed, failed and skips."""
    _print_named_outcome(rows, applied, failed, PARTIAL_WRITE, PARTIAL_REFUSALS)


def print_restart_outcome(rows, applied, failed):
    """The restart-dropped apply summary: writes landed, failed and skips."""
    _print_named_outcome(rows, applied, failed, RESTART_WRITE, RESTART_REFUSALS)


def print_stale_outcome(rows, applied, failed):
    """The stale-restore apply summary: writes landed, failed and skips."""
    _print_named_outcome(rows, applied, failed, STALE_WRITE, STALE_REFUSALS)


def print_outage_outcome(rows, applied, failed):
    """The outage-unticked apply summary: writes landed, failed and skips."""
    _print_named_outcome(rows, applied, failed, OUTAGE_WRITE, OUTAGE_REFUSALS)


def _print_named_outcome(rows, applied, failed, verdict, refused):
    counts = {}
    for _, decision in rows:
        counts[decision.classification] = counts.get(decision.classification, 0) + 1
    print(
        f"summary: {applied} applied, {failed} failed, "
        f"{len(rows) - counts.get(verdict, 0)} skipped "
        f"({_skipped(counts, refused)})"
    )


def apply_epoch(db, rows, preconditions):
    """Write only the wh field of each 'write' row, conditioned on its version.

    Returns ``(applied, failed)``. Every write is a compare-and-set against the
    ``update_time`` retained by ``collect_epoch``: a document replaced between
    classification and write fails the precondition and is reported as a write
    failure, so the run must be redone against the new evidence.
    """
    return _write_wh_rows(db, rows, EPOCH_WRITE, preconditions)


def apply_suffix(db, rows, preconditions):
    """Write only the wh field of each 'write' row, conditioned on its version.

    The epoch mode's conditioned write for the suffix verdict: a document
    replaced between classification and write fails the precondition and is
    reported as a write failure, so the run must be redone against the new
    evidence.
    """
    return _write_wh_rows(db, rows, SUFFIX_WRITE, preconditions)


def apply_partial(db, rows, preconditions):
    """Write only the wh field of each 'write' row, conditioned on its version.

    The epoch modes' conditioned write for the partial verdict: a document
    replaced between classification and write fails the precondition and is
    reported as a write failure, so the run must be redone against the new
    evidence.
    """
    return _write_wh_rows(db, rows, PARTIAL_WRITE, preconditions)


def apply_restart(db, rows, preconditions):
    """Write wh and intervals of each 'write' row, conditioned on its version.

    One of the two modes that write ``intervals`` (the other is
    ``apply_outage``): the classified merged list replaces
    the stored one and ``wh`` becomes its sum, in one update that touches no
    other field. Every write is a compare-and-set against the ``update_time``
    retained by ``collect_restart``, so a document replaced between
    classification and write fails the precondition and is reported as a write
    failure instead of installing the old list over newer evidence.
    """
    applied = 0
    failures = 0
    for doc_id, decision in rows:
        if decision.classification != RESTART_WRITE:
            continue
        precondition = preconditions.get(doc_id)
        if precondition is None:
            failures += 1
            print(
                f"FAILED sessions/{doc_id}: no snapshot version to condition "
                "the write on; re-run"
            )
            continue
        try:
            db.collection(SESSIONS).document(doc_id).update(
                {"wh": decision.proposed_wh, "intervals": list(decision.intervals)},
                option=db.write_option(last_update_time=precondition),
            )
        except Exception as error:  # noqa: BLE001 — report and keep going
            failures += 1
            print(f"FAILED sessions/{doc_id}: {error}")
            continue
        applied += 1
        print(
            f"applied sessions/{doc_id}: wh {_raw_figure(decision.stored_wh)} -> "
            f"{_energy(decision.proposed_wh)}, "
            f"{len(decision.blocks) - len(decision.present)} "
            "interval(s) restored"
        )
    return applied, failures


def apply_stale(db, rows, preconditions):
    """Write only the wh field of each 'write' row, conditioned on its version.

    The stale-restore mode's conditioned write: the figure becomes the exact
    interval sum in a single-field update, and a document replaced between
    classification and write fails the precondition instead of being
    overwritten.
    """
    return _write_wh_rows(db, rows, STALE_WRITE, preconditions, energy=_energy4)


def apply_outage(db, rows, preconditions):
    """Write wh and intervals of each 'write' row, conditioned on its version.

    The outage-unticked write adds ADD to the stored figure and to the matched
    interval's energy in one update. Every other field — the span, ``elapsed``,
    ``counter_close_wh`` and the other interval's entry — is untouched, and a
    document replaced between classification and write fails the precondition
    instead of installing the old list over newer evidence.
    """
    applied = 0
    failures = 0
    for doc_id, decision in rows:
        if decision.classification != OUTAGE_WRITE:
            continue
        precondition = preconditions.get(doc_id)
        if precondition is None:
            failures += 1
            print(
                f"FAILED sessions/{doc_id}: no snapshot version to condition "
                "the write on; re-run"
            )
            continue
        try:
            db.collection(SESSIONS).document(doc_id).update(
                {
                    "wh": decision.proposed_wh,
                    "intervals": list(decision.proposed_intervals),
                },
                option=db.write_option(last_update_time=precondition),
            )
        except Exception as error:  # noqa: BLE001 — report and keep going
            failures += 1
            print(f"FAILED sessions/{doc_id}: {error}")
            continue
        applied += 1
        print(
            f"applied sessions/{doc_id}: wh {_raw_figure(decision.stored_wh)} -> "
            f"{_energy4(decision.proposed_wh)}, interval "
            f"{_format_instant(decision.matched_started_at)}"
            f"..{_format_instant(decision.matched_ended_at)} "
            f"{_energy4(decision.matched_wh)} -> "
            f"{_energy4(decision.proposed_interval_wh)}"
        )
    return applied, failures


def run_named(
    db,
    key_file,
    args,
    label,
    targets,
    collect,
    report,
    apply_rows,
    summary,
    outcome,
    write_fields="the wh field",
    write_target="the proposed wh",
):
    """One named-target mode's run: header, report, write or dry-run summary.

    The modes differ only in their label, verdict and output callables, so the
    dry-run default, the conditioned apply and the exit code live here once.
    ``write_fields``/``write_target`` name what ``--apply`` writes: the modes
    that write only ``wh`` keep the defaults, and restart-dropped names both
    fields because it also restores the interval list. ``--before`` is never
    read: these modes repair records long after that bound.
    """
    mode = (
        f"APPLY - writing only {write_fields} of 'write' rows"
        if args.apply
        else "DRY RUN - no writes"
    )
    print(mode)
    print(f"project {db.project} / collection {SESSIONS} / key {key_file}")
    print(
        f"{label} mode: {len(targets)} named session(s); --before does not apply"
    )
    print()

    rows, preconditions = collect(db, targets)
    report(rows)
    print()
    if args.apply:
        applied, failures = apply_rows(db, rows, preconditions)
        if failures:
            print(f"\n{failures} write(s) failed")
        print()
        outcome(rows, applied, failures)
        return 1 if failures else 0
    print(f"dry run: no writes. Re-run with --apply to write {write_target}.")
    print()
    summary(rows)
    return 0


def run_epoch(db, key_file, args):
    """The epoch-only mode's run: its own report and summary, --before unused."""
    return run_named(
        db,
        key_file,
        args,
        "epoch-only",
        args.epoch_only,
        collect_epoch,
        print_epoch_report,
        apply_epoch,
        print_epoch_summary,
        print_epoch_outcome,
    )


def run_suffix(db, key_file, args):
    """The epoch-suffix mode's run: its own report and summary, --before unused."""
    return run_named(
        db,
        key_file,
        args,
        "epoch-suffix",
        args.epoch_suffix,
        collect_suffix,
        print_suffix_report,
        apply_suffix,
        print_suffix_summary,
        print_suffix_outcome,
    )


def run_partial(db, key_file, args):
    """The epoch-partial mode's run: its own report and summary, --before unused."""
    return run_named(
        db,
        key_file,
        args,
        "epoch-partial",
        args.epoch_partial,
        collect_partial,
        print_partial_report,
        apply_partial,
        print_partial_summary,
        print_partial_outcome,
    )


def run_restart(db, key_file, args):
    """The restart-dropped mode's run: its own report and summary, --before unused."""
    return run_named(
        db,
        key_file,
        args,
        "restart-dropped",
        args.restart_dropped,
        collect_restart,
        print_restart_report,
        apply_restart,
        print_restart_summary,
        print_restart_outcome,
        write_fields="the wh and intervals fields",
        write_target="the proposed wh and intervals",
    )


def run_stale(db, key_file, args):
    """The stale-restore mode's run: its own report and summary, --before unused."""
    return run_named(
        db,
        key_file,
        args,
        "stale-restore",
        args.stale_restore,
        collect_stale,
        print_stale_report,
        apply_stale,
        print_stale_summary,
        print_stale_outcome,
    )


def run_outage(db, key_file, args):
    """The outage-unticked mode's run: its own report and summary."""
    return run_named(
        db,
        key_file,
        args,
        "outage-unticked",
        args.outage_unticked,
        collect_outage,
        print_outage_report,
        apply_outage,
        print_outage_summary,
        print_outage_outcome,
        write_fields="the wh and intervals fields",
        write_target="the proposed wh and intervals",
    )


def main(argv=None):
    args = parse_args(argv)
    mismatch = project_mismatch(dict(os.environ))
    if mismatch is not None:
        return fail_project_mismatch(mismatch)
    key_file = resolve_service_account_key(dict(os.environ))
    if not key_file.is_file():
        return fail_no_credentials(apply=args.apply)
    try:
        db = make_client(key_file)
    except RuntimeError as error:
        print(f"repair_session_wh: {error}", file=sys.stderr)
        return 1

    if args.stale_restore:
        return run_stale(db, key_file, args)

    if args.outage_unticked:
        return run_outage(db, key_file, args)

    if args.restart_dropped:
        return run_restart(db, key_file, args)

    if args.epoch_suffix:
        return run_suffix(db, key_file, args)

    if args.epoch_partial:
        return run_partial(db, key_file, args)

    if args.epoch_only:
        return run_epoch(db, key_file, args)

    if args.carried:
        return run_carried(db, key_file, args)

    bound = datetime.fromtimestamp(args.before / 1000.0, tz=timezone.utc)
    mode = (
        "APPLY - writing only the wh field of 'repair' rows"
        if args.apply
        else "DRY RUN - no writes"
    )
    print(mode)
    print(f"project {db.project} / collection {SESSIONS} / key {key_file}")
    print(f"era bound: sessions ended strictly before {bound.isoformat()}")
    print()

    rows = collect(db, args.before)
    print_report(rows)
    print()
    failures = 0
    if args.apply:
        failures = apply_repairs(db, rows)
        if failures:
            print(f"\n{failures} write(s) failed")
    else:
        print("dry run: no writes. Re-run with --apply to write the proposed wh.")
    print()
    print_summary(rows)
    return 1 if args.apply and failures else 0


if __name__ == "__main__":
    sys.exit(main())
