"""Repair decisions for stored session ``wh``
(#195, #229, #242, #254, #255, #263, #264, #266).

Every classifier refuses a document carrying ``open: true`` first (#263): a
clean stop's checkpoint is a live block's as-of-now figures whose interval
list still grows in place, and no mode ever proposes a write for it, so
``OPEN`` precedes every mode's own verdict, the era bound included.

That verdict is read from a snapshot, and the write is a separate step. The
six modes that retain the snapshot's ``update_time`` — ``--epoch-only``,
``--epoch-suffix``, ``--epoch-partial``, ``--restart-dropped``,
``--stale-restore`` and ``--outage-unticked`` — condition their update on it,
so a document that gains ``open: true`` between the read and the write fails to
write instead of being rewritten. The two modes that keep no snapshot version —
the legacy scan and ``--carried`` — update unconditionally (documented,
unchanged from the pre-#263 tool): a bridge checkpoint landing on such a target
in that window is overwritten while the summary still reads ``0 open``. The
default era bound keeps the legacy scan off a live checkpoint (its
``ended_at`` is the stop instant, after the bound), and carried targets are
operator-named historic ids, so the window is a single live write;
``pi/README.md``'s accepted limits record it.

Pure logic, no I/O: given a session document as a plain dict (the shape
``.to_dict()`` returns), decide what to write, if anything.

``classify_session`` — the legacy undercount (issue #195). It decides whether
a document's ``wh`` aggregate undercounts an energy-complete interval list —
the class of documents written before the bridge accumulated every counter
epoch's per-tick deltas into ``wh`` (status_tracker, #195). The web's
reconciliation guard (``web/js/cost.js`` ``sessionIntervalsValid``) prices the
interval list only when it adds up to ``wh`` within ``max(250 Wh, 2%)``, so
repairing ``wh`` to the interval sum is what lets those documents price
exactly instead of pro-rating a bounded undercount.

The decision mirrors that guard's own tolerance, so a repaired document
reconciles by construction. Everything else is left alone: a session whose
intervals are short (a mid-charge restart left energy in the aggregate and in
no interval) keeps its ``wh``, because the aggregate is the better figure, and
a document that already reconciles needs nothing.

``classify_carried`` — the over-counted records (issue #229, DoD 2). A record
written by a bridge before #229 can carry the previous session's energy: the
charger did not clear its counter across the plug-in boundary, so the
cumulative ``session_energy`` it closed with includes the whole previous
charge. The repair subtracts the previous record's closing ``wh`` (the
*baseline*) from the figure the journal recorded for this session (the
*original*). Nothing in the document itself proves that reading, so the repair
is **evidence-tied**: it proposes a write only while the stored ``wh`` still
equals the original, compared the way the journal rendered it — ``%g``, six
significant digits, the format of ``session recorded: <id> (<wh:g> Wh)``. A
corrected document therefore never subtracts again, however large its
corrected figure still is against the baseline (1795281665 is corrected to
~12261 against a baseline of ~2630, so a ``wh <= baseline`` idempotency test
would double-subtract it). A document whose ``wh`` is neither the original nor
the corrected figure has changed under the operator's feet and is only
reported.

``classify_epoch_only`` — the under-counted records (issue #242). The inverse
defect: the stored ``wh`` is only the *later* epoch's cumulative while the
interval list still holds every epoch's energy. A counter cleared between two
observed charging blocks while the plug-in persisted leaves exactly this
shape; a bridge boot in the idle gap is a known reproducer, not a journalled
event for the live record. The record's own energy is the exact interval sum.
The document cannot prove that reading either, so the repair names the
journal's evidence: the stored figure (ORIGINAL) must still equal the last
interval's energy, and the earlier intervals must sum to the earlier epoch's
recorded figure (PRIOR). The list must also exceed the *stored* aggregate by
more than the web guard's band — computed from that stored ``wh``, the way
``web/js/cost.js`` does — or the web already prices it and no write is owed. A
document that no longer matches is reported, never written, so a rerun is a
no-op.

``classify_epoch_suffix`` — the split post-clear epoch (issue #255). A counter
cleared in an idle gap and the post-clear epoch then continued across a pause
on the *carried* counter: the epoch was observed as a trailing run of two or
more intervals, each block closing on the carried cumulative, so the stored
``wh`` is the last block's closing figure — the run's sum — and the earlier
epoch sits in the intervals before it. Only the last block's ``session
recorded`` line is ORIGINAL; earlier blocks' lines are intra-epoch
corroboration, not PRIOR. The journal fixes the boundary the way it fixes
every figure: the run's sum (ORIGINAL) and the earlier intervals' sum (PRIOR)
must both match at journal precision, and exactly one split may. The repair
proposes the whole list's exact sum. Three refusals are named: no split matches
(``not-epoch-suffix``), more than one does (``ambiguous-boundary``, real only
for sub-granularity intervals), and a list already inside the web band of its
stored figure (the web prices it; no write is owed). A one-interval tail is the
epoch-only shape and stays outside this mode. Everything else is reported,
never written, so a rerun is a no-op.

``classify_epoch_partial`` — the boot-truncated earlier epoch (issue #254).
The stored ``wh`` is the later epoch's own energy — the last interval — while
the earlier epoch's interval list holds only the part measured after the last
of two mid-charge boots. The journal recorded the earlier epoch's full
cumulative at its close (PRIOR) and both epochs' cleared openings, so the
record's own energy is PRIOR plus the later epoch's exact energy. The shape is
the mirror image of ``classify_epoch_only``: the earlier intervals sum
*strictly below* PRIOR — which is exactly why that mode refuses the record —
and a sum equal to or above PRIOR is refused here. The target is not derivable
from the document (the earlier intervals are short by the unobserved
remainder), and the write leaves the list short by that remainder: the
boot-mid-block shape the README already lists among the accepted limits (the
total exact, the cost and the within-day attribution pro-rated). Everything
else is reported, never written, so a rerun is a no-op.

``classify_restart_dropped`` — the blocks a mid-charge restart dropped (issue
#264). The open charging block lived only in memory, so a restart mid-charge
dropped it from the record while the charger's ``session_energy`` counter kept
its energy. The first tick after the restart journals ``interval opened:
baseline <N> Wh`` with N that counter's figure, and the next reopen baseline
makes the block's energy the difference — so the journal names every dropped
block's open, its close (the previous process's stop) and its exact energy.
Each record therefore *reconciles* — its stored ``wh`` is the sum of the
intervals the post-restart process wrote — which is the inverse of every other
mode's predicate, so nothing else in the tool can select these records. The
repair names each record together with its blocks and, while the document is
still that reconciling shape and no block overlaps a stored interval, inserts
each block at its start-order position and writes the merged list and its sum.
This is one of the two modes that write ``intervals`` as well as ``wh`` (the
other is the outage-unticked repair below); every other verdict is reported,
never written, so a rerun is a no-op.

``classify_stale_restore`` — the over-count a stale counter restore left (issue
#266 § 1). The inverse of the legacy undercount: the stored ``wh`` sits *above*
an energy-complete interval list, past the web band, because a watchdog
gateway restart made the charger restore all its counters from a stale
checkpoint. The 6.9 kWh the record carries above its intervals is not energy —
it is a figure the counter had already carried before the restore — so the
record's own energy is the exact interval sum. The document cannot prove that
alone, so the repair names the journal's figure (ORIGINAL, the stored ``wh``)
and writes the interval sum only while the stored figure still equals it and
the list is usable, start-ordered and below the stored figure past the band.
That shape is necessary, not sufficient: a short list (#229/#254) satisfies it
too, and its stored figure is the better one, so the journal's stale-restore
evidence is what authorises the write. Every other verdict is reported, never
written, so a rerun is a no-op.

``classify_outage_unticked`` — the energy a gateway outage left unticked
(issue #266 § 2). The record *reconciles* — its stored ``wh`` equals its
interval sum — and is still short, because history booked the counter's step
across the outage while the session path measured only charging-to-charging
steps. The target names the record (ORIGINAL), the interval that carries the
energy (INTERVAL, at the journal's precision) and the journalled step across
the gap (ADD); the write adds ADD to that interval and to the figure, so the
list and the aggregate stay reconciled. ``not-outage-unticked`` refuses a list
that does not reconcile or has no interval at INTERVAL, and
``ambiguous-interval`` refuses more than one interval at that figure.
Everything else is reported, never written, so a rerun is a no-op.

The #266 classifiers refuse a document carrying the open charging-block
checkpoint too (``open: true``, #268), as every mode does by the header's rule:
an open record is not a completed plug-in's figure, so no repair may rewrite
it. ``_is_open`` is the shared predicate every mode asks.
"""

import math
import re
from datetime import datetime, timezone
from typing import NamedTuple, Optional

# The web guard's tolerance (INTERVAL_ENERGY_FLOOR_WH / _SHARE in cost.js):
# the floor covers one observation gap of energy at the charger's ceiling,
# the share scales it with the session.
INTERVAL_ENERGY_FLOOR_WH = 250.0
INTERVAL_ENERGY_SHARE = 0.02

# Per-document classifications, most specific defect first.
REPAIR = "repair"
RECONCILE = "reconcile"
INTERVALS_SHORT = "intervals-short"
NO_INTERVALS = "no-intervals"
UNUSABLE_INTERVALS = "unusable-intervals"
# Not in the report's core vocabulary, but a usable interval list beside an
# unusable aggregate fits none of the above and must not be misfiled.
BAD_WH = "bad-wh"
# The era bound's skip: ended_at is not strictly before the bound — absent,
# unparseable, or at/after it. Never a repair, whatever the list says.
AFTER_BOUND = "after-bound"
# A checkpointed, still-open block (#263). Its figures are a clean stop's own
# as-of-now state and its interval list grows in place, so no repair mode may
# read it as a completed record and rewrite its wh.
OPEN = "open"

# The carried-counter mode's verdicts (#229). A different charter from the
# classifications above: the evidence is the journal's recorded figure, not
# the interval list, so these name the state of the stored document against
# that evidence.
CARRIED_WRITE = "write"
CARRIED_CORRECTED = "already-corrected"
CARRIED_CHANGED = "changed"
CARRIED_MISSING = "missing"

# The epoch-only mode's verdicts (#242). Same charter, opposite defect: the
# document's wh is the later epoch alone while its interval list holds every
# epoch, so the repair proposes the exact interval sum. ``not-epoch-only`` is
# the shape refusal — a document (or an interval list) that is not the
# evidenced shape at all, which no write could repair.
EPOCH_WRITE = CARRIED_WRITE
EPOCH_CORRECTED = CARRIED_CORRECTED
EPOCH_CHANGED = CARRIED_CHANGED
EPOCH_MISSING = CARRIED_MISSING
EPOCH_NOT_EPOCH_ONLY = "not-epoch-only"

# The epoch-suffix mode's verdicts (#255). The post-clear epoch was itself
# observed as a trailing run of two or more intervals (a carried counter
# continued across a pause), so the stored wh is one cumulative and the
# record's own energy is the whole list's sum. ``not-epoch-suffix`` is the
# shape refusal; ``ambiguous-boundary`` names the one shape the journal's %g
# precision cannot split uniquely.
SUFFIX_WRITE = CARRIED_WRITE
SUFFIX_CORRECTED = CARRIED_CORRECTED
SUFFIX_CHANGED = CARRIED_CHANGED
SUFFIX_MISSING = CARRIED_MISSING
SUFFIX_NOT_SHAPE = "not-epoch-suffix"
SUFFIX_AMBIGUOUS = "ambiguous-boundary"

# The epoch-partial mode's verdicts (#254). The stored wh is the later
# epoch's own energy while the earlier epoch was boot-truncated: the journal
# holds its full cumulative at its close, the interval list only the part
# observed after the last boot. ``not-epoch-partial`` is the shape refusal —
# a list whose earlier intervals match or exceed the journal's earlier epoch
# is either the epoch-only shape or a different anomaly, and no write here
# could repair it.
PARTIAL_WRITE = CARRIED_WRITE
PARTIAL_CORRECTED = CARRIED_CORRECTED
PARTIAL_CHANGED = CARRIED_CHANGED
PARTIAL_MISSING = CARRIED_MISSING
PARTIAL_NOT_SHAPE = "not-epoch-partial"

# The restart-dropped mode's verdicts (#264). The inverse defect of every mode
# above: the record reconciles (``wh`` is the interval sum) and its interval
# list is missing whole charging blocks the journal names. Besides the four
# document states it names three block-level refusals: a block whose end is
# outside the record's stored span, a block that overlaps a stored interval,
# and named blocks that are not in start order or overlap each other (the
# merged list must be a valid interval sequence, so those are never written).
RESTART_WRITE = CARRIED_WRITE
RESTART_CORRECTED = CARRIED_CORRECTED
RESTART_CHANGED = CARRIED_CHANGED
RESTART_MISSING = CARRIED_MISSING
RESTART_BLOCK_OUTSIDE = "block-outside-span"
RESTART_BLOCK_OVERLAPS = "block-overlaps"
RESTART_BLOCKS_UNORDERED = "blocks-unordered"

# The literal a target may name as a block's start: the record's own stored
# ``started_at``. A block that opened before the journal's first entry (the
# machine rebooted mid-charge) has no journalled open instant, so the record's
# own start is its evidence.
RECORD_START = "started_at"

# The stale-restore mode's verdicts (#266 § 1). The inverse of the legacy
# under-count: the stored ``wh`` sits ABOVE an energy-complete interval list,
# past the web band, because the charger restored its counters from a stale
# checkpoint. ``not-stale-restore`` is the shape refusal — a list that is not
# usable and start-ordered, or whose sum is not below the stored figure past
# the band, is not this defect and no write here could repair it.
STALE_WRITE = CARRIED_WRITE
STALE_CORRECTED = CARRIED_CORRECTED
STALE_CHANGED = CARRIED_CHANGED
STALE_MISSING = CARRIED_MISSING
STALE_NOT_SHAPE = "not-stale-restore"

# The outage-unticked mode's verdicts (#266 § 2). The record reconciles and is
# still short: the energy drawn during a gateway outage was booked by history
# and never credited to the session. ``not-outage-unticked`` is the shape
# refusal; ``ambiguous-interval`` names the one shape the journal's %g
# precision cannot resolve — more than one interval at the evidenced energy.
OUTAGE_WRITE = CARRIED_WRITE
OUTAGE_CORRECTED = CARRIED_CORRECTED
OUTAGE_CHANGED = CARRIED_CHANGED
OUTAGE_MISSING = CARRIED_MISSING
OUTAGE_NOT_SHAPE = "not-outage-unticked"
OUTAGE_AMBIGUOUS = "ambiguous-interval"

def energy_tolerance(wh):
    """The reconciliation band, identical to the web guard's."""
    return max(INTERVAL_ENERGY_FLOOR_WH, INTERVAL_ENERGY_SHARE * wh)


def parse_before(value):
    """Epoch milliseconds for an ISO-8601 timestamp (the ``--before`` bound).

    Accepts a trailing ``Z``, honours explicit offsets, and reads a naive
    timestamp as UTC; anything unparseable is None.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        ms = parsed.timestamp() * 1000.0
    except (OverflowError, OSError, ValueError):
        return None
    return ms if math.isfinite(ms) else None


class RepairDecision(NamedTuple):
    """One document's verdict: a class, the repaired ``wh`` (or None) and the
    figures the report prints. ``repaired_wh`` is set only for REPAIR."""

    classification: str
    repaired_wh: Optional[float]
    wh: Optional[float]
    interval_sum: Optional[float]


def _is_number(value):
    """True for a real finite int/float; ``bool`` is not energy."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)


def _is_open(document):
    """True when the document is a checkpointed, still-open block (#263).

    One predicate for every mode's refusal, so a new mode cannot drift from
    the others on what an ``open`` document is. Its sole writer stores the
    boolean ``True``; a hand-edited truthy value is not that marker.
    """
    return isinstance(document, dict) and document.get(OPEN) is True


def _endpoint_ms(value):
    """Milliseconds since epoch for a parseable interval endpoint, else None.

    Firestore returns the stored timestamps as ``datetime`` (its timestamp
    class subclasses it); a raw finite number counts as epoch milliseconds,
    the same leniency the web's ``valueMillis`` applies.
    """
    if isinstance(value, datetime):
        try:
            ms = value.timestamp() * 1000.0
        except (OverflowError, OSError, ValueError):
            return None
        return ms if math.isfinite(ms) else None
    if _is_number(value):
        return float(value)
    return None


def usable_interval(entry):
    """True for one usable interval: finite positive ``wh`` over a real span.

    The same rules the bridge's merge path applies to a stored entry
    (``status_tracker._usable_interval``): a dict with both endpoints
    parseable and ordered, and energy a positive finite number.
    """
    if not isinstance(entry, dict):
        return False
    wh = entry.get("wh")
    if not _is_number(wh) or wh <= 0:
        return False
    started_at = _endpoint_ms(entry.get("started_at"))
    ended_at = _endpoint_ms(entry.get("ended_at"))
    if started_at is None or ended_at is None:
        return False
    return started_at < ended_at


def _ended_before(ended_at, before_ms):
    """True when the session's own ``ended_at`` is strictly before the bound."""
    ended_ms = _endpoint_ms(ended_at)
    return ended_ms is not None and ended_ms < before_ms


def classify_session(document, before=None):
    """Classify one session document and propose the repaired ``wh``.

    REPAIR — and ``repaired_wh`` set to the float interval sum — exactly when
    every criterion holds: ``wh`` is a finite number ≥ 0, ``intervals`` is a
    non-empty list, every interval is usable, and the interval sum exceeds
    ``wh + max(250 Wh, 2%·wh)``. Every other shape keeps ``wh`` as it is.

    ``before`` (epoch milliseconds, the CLI's ``--before`` bound) era-gates
    the decision: a document whose own ``ended_at`` is not strictly before
    it — absent, unparseable, or at/after the bound — is AFTER_BOUND and is
    never repaired, whatever its interval list says. That is what keeps the
    tool off the post-#195 "reset-to-exactly-0" resume corner
    (ARCHITECTURE §4), where the interval list legitimately exceeds ``wh``
    and ``wh`` is the better figure; ``None`` leaves the decision unbounded
    for direct callers. A document carrying ``open: true`` (#263) is OPEN and
    never repaired in any mode: its figures are a checkpoint's as-of-now
    state and its list grows in place.
    """
    if not isinstance(document, dict):
        return RepairDecision(NO_INTERVALS, None, None, None)
    if _is_open(document):
        return RepairDecision(
            OPEN, None, _aggregate_wh(document), _interval_sum(document.get("intervals"))
        )
    if before is not None and not _ended_before(document.get("ended_at"), before):
        return RepairDecision(AFTER_BOUND, None, _aggregate_wh(document), None)
    intervals = document.get("intervals")
    if not isinstance(intervals, (list, tuple)) or not intervals:
        return RepairDecision(NO_INTERVALS, None, _aggregate_wh(document), None)
    if not all(usable_interval(entry) for entry in intervals):
        return RepairDecision(UNUSABLE_INTERVALS, None, _aggregate_wh(document), None)
    interval_sum = float(sum(float(entry["wh"]) for entry in intervals))
    raw_wh = document.get("wh")
    if not _is_number(raw_wh) or raw_wh < 0:
        return RepairDecision(BAD_WH, None, None, interval_sum)
    wh = float(raw_wh)
    tolerance = energy_tolerance(wh)
    if interval_sum > wh + tolerance:
        return RepairDecision(REPAIR, interval_sum, wh, interval_sum)
    if interval_sum < wh - tolerance:
        return RepairDecision(INTERVALS_SHORT, None, wh, interval_sum)
    return RepairDecision(RECONCILE, None, wh, interval_sum)


def _aggregate_wh(document):
    """The document's own ``wh`` as a float, or None when unusable."""
    raw_wh = document.get("wh")
    if not _is_number(raw_wh) or raw_wh < 0:
        return None
    return float(raw_wh)


def repair_wh(document, before=None):
    """The repaired ``wh`` for one session document, or None when it must be
    left alone — the one-call contract the CLI's write step uses. Pass the
    same era bound (``before``, epoch ms) the CLI runs with."""
    return classify_session(document, before).repaired_wh


# The carried-counter repair (#229).


class CarriedTarget(NamedTuple):
    """One named carried-counter repair.

    ``session_id`` is the record's id, ``original`` the ``wh`` the journal
    recorded for it (``session recorded: <id> (<wh:g> Wh)``) and ``baseline``
    the previous record's closing ``wh`` — the energy this session did not
    itself deliver.
    """

    session_id: str
    original: float
    baseline: float


class CarriedDecision(NamedTuple):
    """One named record's verdict and the figures the report prints."""

    classification: str
    stored_wh: object
    interval_sum: Optional[float]
    baseline: float
    original: float
    proposed_wh: Optional[float]


def _journal_figure(value):
    """A figure as the bridge's journal renders it: ``%g``, six significant
    digits (``session recorded: <id> (<wh:g> Wh)``)."""
    return "%g" % value


def same_at_journal_precision(stored, evidenced):
    """True when two energy figures are indistinguishable in the journal.

    The journal rounds to six significant digits, so that is the only
    precision at which a stored ``wh`` can be matched to a recorded one: a
    float carrying binary noise (``14890.800000000001``) matches the logged
    ``14890.8``. Non-numbers and non-finite values never match.
    """
    if not _is_number(stored) or not _is_number(evidenced):
        return False
    return _journal_figure(stored) == _journal_figure(evidenced)


def _carried_target(item):
    """One ``ID=ORIGINAL/BASELINE`` item as a target; ValueError if malformed.

    The three parts are stripped, so ``5 = 100/5`` names session ``5``: the
    figures already tolerate that spacing, and accepting it for the id but not
    for its figures was a trap. An id still carrying whitespace or ``/``
    inside it is rejected rather than compared literally — ``5 `` never
    matched an existing ``5``, and two spellings of one id slipped past the
    duplicate check.
    """
    session_id, sep, figures = item.partition("=")
    original, slash, baseline = figures.partition("/")
    session_id = session_id.strip()
    original = original.strip()
    baseline = baseline.strip()
    if not sep or not session_id or not slash or "/" in baseline:
        raise ValueError(f"expected ID=ORIGINAL/BASELINE, got {item!r}")
    if "/" in session_id or any(character.isspace() for character in session_id):
        raise ValueError(f"session id must not contain whitespace or '/', got {item!r}")
    try:
        original_value = float(original)
        baseline_value = float(baseline)
    except ValueError:
        raise ValueError(
            f"original and baseline must be numbers, got {item!r}"
        ) from None
    if not (math.isfinite(original_value) and math.isfinite(baseline_value)):
        raise ValueError(f"original and baseline must be finite, got {item!r}")
    if not 0 < baseline_value < original_value:
        raise ValueError(
            f"baseline must be positive and below the original, got {item!r}"
        )
    return CarriedTarget(session_id, original_value, baseline_value)


def parse_carried_targets(values):
    """Expand the ``--carried`` arguments into targets.

    Each argument is ``ID=ORIGINAL/BASELINE``; one argument may list several
    comma-separated targets and the flag repeats, so a paste of the evidenced
    table works as-is. Order is the operator's. Each of the three parts is
    stripped of surrounding whitespace. Raises ValueError naming the
    offending item: a malformed target, an id with whitespace or ``/`` inside
    it, a non-number, a baseline that is not positive and below the original
    (nothing was carried), or the same session named twice (which of the two
    would win?).
    """
    targets = []
    seen = set()
    for value in values:
        for item in value.split(","):
            item = item.strip()
            if not item:
                raise ValueError("empty target in --carried")
            target = _carried_target(item)
            if target.session_id in seen:
                raise ValueError(f"duplicate target for session {target.session_id}")
            seen.add(target.session_id)
            targets.append(target)
    return targets


def _interval_sum(intervals):
    """The usable interval list's energy, or None when absent or unusable."""
    if not isinstance(intervals, (list, tuple)) or not intervals:
        return None
    if not all(usable_interval(entry) for entry in intervals):
        return None
    return float(sum(float(entry["wh"]) for entry in intervals))


def classify_carried(document, original, baseline):
    """Verdict for one named record: write, already-corrected or changed.

    A write is proposed exactly when the document's stored ``wh`` still
    equals ``original`` at the journal's precision; ``proposed_wh`` is then
    ``original - baseline``. A document already carrying that figure — at the
    same precision — is CARRIED_CORRECTED, and any other value, unusable ones
    included, is CARRIED_CHANGED: neither is ever written, so every rerun is a
    no-op. A missing document is CARRIED_MISSING, and a document carrying
    ``open: true`` is OPEN -- checked before every other verdict (#263).

    ``interval_sum`` is reported for a cross-check only: an outage can leave
    energy unticked (1795281665's list sums ~5.3 kWh against an own energy of
    ~12.26 kWh), so the aggregate — ``original - baseline`` — is the figure to
    write, never the sum.
    """
    original = float(original)
    baseline = float(baseline)
    proposed = original - baseline
    if document is None:
        return CarriedDecision(CARRIED_MISSING, None, None, baseline, original, None)
    if not isinstance(document, dict):
        return CarriedDecision(CARRIED_CHANGED, None, None, baseline, original, None)
    if _is_open(document):
        return CarriedDecision(
            OPEN,
            document.get("wh"),
            _interval_sum(document.get("intervals")),
            baseline,
            original,
            None,
        )
    stored = document.get("wh")
    interval_sum = _interval_sum(document.get("intervals"))
    if same_at_journal_precision(stored, original):
        return CarriedDecision(
            CARRIED_WRITE, stored, interval_sum, baseline, original, proposed
        )
    if same_at_journal_precision(stored, proposed):
        return CarriedDecision(
            CARRIED_CORRECTED, stored, interval_sum, baseline, original, None
        )
    return CarriedDecision(
        CARRIED_CHANGED, stored, interval_sum, baseline, original, None
    )


# The epoch-only repair (#242).


class EpochTarget(NamedTuple):
    """One named epoch-only repair.

    ``session_id`` is the record's id, ``original`` the ``wh`` the journal
    recorded for it (``session recorded: <id> (<wh:g> Wh)``) — the later
    epoch's cumulative the document stored — and ``prior`` the earlier epoch's
    figure, the energy only the interval list still holds.
    """

    session_id: str
    original: float
    prior: float


class EpochDecision(NamedTuple):
    """One named record's verdict and the figures the report prints."""

    classification: str
    stored_wh: object
    interval_sum: Optional[float]
    prior: float
    original: float
    proposed_wh: Optional[float]


def _epoch_target(item):
    """One ``ID=ORIGINAL/PRIOR`` item as a target; ValueError if malformed.

    The grammar mirrors ``_carried_target``: the three parts are stripped, an
    id still carrying whitespace or ``/`` inside it is rejected rather than
    compared literally, and both figures must be finite and positive. Unlike
    the carried mode's baseline there is no ordering between the figures — the
    prior is the earlier epoch's recorded figure and may be anything against
    the later one — so only positivity is checked here; the document's shape
    checks are what tie the figures to the record.
    """
    session_id, sep, figures = item.partition("=")
    original, slash, prior = figures.partition("/")
    session_id = session_id.strip()
    original = original.strip()
    prior = prior.strip()
    if not sep or not session_id or not slash or "/" in prior:
        raise ValueError(f"expected ID=ORIGINAL/PRIOR, got {item!r}")
    if "/" in session_id or any(character.isspace() for character in session_id):
        raise ValueError(f"session id must not contain whitespace or '/', got {item!r}")
    try:
        original_value = float(original)
        prior_value = float(prior)
    except ValueError:
        raise ValueError(f"original and prior must be numbers, got {item!r}") from None
    if not (math.isfinite(original_value) and math.isfinite(prior_value)):
        raise ValueError(f"original and prior must be finite, got {item!r}")
    if not (0 < original_value and 0 < prior_value):
        raise ValueError(f"original and prior must be positive, got {item!r}")
    return EpochTarget(session_id, original_value, prior_value)


def parse_epoch_targets(values, flag="--epoch-only"):
    """Expand a named epoch mode's arguments into targets.

    ``flag`` names the mode in the empty-item refusal, so each caller's
    message names the flag it was invoked with; the default preserves
    ``--epoch-only``'s wording. Each argument is ``ID=ORIGINAL/PRIOR``; one
    argument may list several comma-separated targets and the flag repeats, so
    a paste of the evidenced table works as-is. Order is the operator's. Each
    of the three parts is stripped of surrounding whitespace. Raises
    ValueError naming the offending item: a malformed target, an id with
    whitespace or ``/`` inside it, a non-number, a figure that is not finite
    and positive, or the same session named twice (which of the two would
    win?).
    """
    targets = []
    seen = set()
    for value in values:
        for item in value.split(","):
            item = item.strip()
            if not item:
                raise ValueError(f"empty target in {flag}")
            target = _epoch_target(item)
            if target.session_id in seen:
                raise ValueError(f"duplicate target for session {target.session_id}")
            seen.add(target.session_id)
            targets.append(target)
    return targets


# The restart-dropped repair (#264).


class RestartBlock(NamedTuple):
    """One named dropped charging block: its bounds and its journalled energy.

    ``started_at`` is a timezone-aware ``datetime`` or the literal
    ``RECORD_START`` — the record's own stored ``started_at``, for a block that
    opened before the journal's first entry. ``ended_at`` is the previous
    process's stop instant and ``wh`` the reopen baseline's difference.
    """

    started_at: object
    ended_at: datetime
    wh: float


class RestartTarget(NamedTuple):
    """One named record and the charging blocks the journal says it dropped."""

    session_id: str
    blocks: tuple


def _restart_instant(text, item):
    """One ISO-8601 instant with an explicit offset, as a UTC ``datetime``.

    Unlike ``parse_before`` this refuses a naive timestamp: an instant without
    an offset could be any local hour, and the journal's own lines are UTC.
    """
    candidate = text.strip()
    if candidate.endswith(("Z", "z")):
        candidate = candidate[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        raise ValueError(
            f"block start and end must be ISO-8601 instants, got {item!r}"
        ) from None
    if parsed.tzinfo is None:
        raise ValueError(
            f"block start and end must carry an explicit offset, got {item!r}"
        )
    try:
        return parsed.astimezone(timezone.utc)
    except (OverflowError, OSError, ValueError):
        # An instant near the datetime limits cannot be shifted into UTC;
        # like an unparseable one it is a usage error, not a traceback.
        raise ValueError(
            f"block start and end must be ISO-8601 instants, got {item!r}"
        ) from None


def _split_restart_blocks(text):
    """Split one target's block list on ``+``.

    A ``+`` also opens a numeric UTC offset (``+00:00``), so only a ``+`` that
    begins a date or the ``started_at`` token separates blocks.
    """
    return re.split(r"\+(?=\d{4}-|started_at)", text)


def _restart_block(text, item):
    """One ``START..END/WH`` block; ValueError if malformed."""
    span, slash, energy = text.partition("/")
    start_text, dots, end_text = span.partition("..")
    start_text = start_text.strip()
    end_text = end_text.strip()
    energy = energy.strip()
    if not slash or not dots or not start_text or not end_text or "/" in energy:
        raise ValueError(f"expected START..END/WH, got {item!r}")
    starts_at_record_start = start_text == RECORD_START
    started = (
        RECORD_START
        if starts_at_record_start
        else _restart_instant(start_text, item)
    )
    ended = _restart_instant(end_text, item)
    try:
        wh = float(energy)
    except ValueError:
        raise ValueError(f"block energy must be a number, got {item!r}") from None
    if not math.isfinite(wh):
        raise ValueError(f"block energy must be finite, got {item!r}")
    if not wh > 0:
        raise ValueError(f"block energy must be positive, got {item!r}")
    if not starts_at_record_start and started >= ended:
        raise ValueError(
            f"block start must be strictly before its end, got {item!r}"
        )
    return RestartBlock(started, ended, wh)


def _restart_target(item):
    """One ``ID=START..END/WH[+…]`` item as a target; ValueError if malformed.

    The grammar mirrors the epoch modes' where it can: the id is stripped and
    rejected while it still carries whitespace or ``/`` inside, and the energy
    must be finite and positive. A block's bounds are ISO-8601 instants with an
    explicit offset, except that the start may be the literal ``started_at`` —
    the record's own start, for a block that opened before the journal's first
    entry — and its start must precede its end.
    """
    session_id, sep, blocks_text = item.partition("=")
    session_id = session_id.strip()
    if not sep or not session_id or not blocks_text.strip():
        raise ValueError(f"expected ID=START..END/WH, got {item!r}")
    if "/" in session_id or any(character.isspace() for character in session_id):
        raise ValueError(f"session id must not contain whitespace or '/', got {item!r}")
    blocks = tuple(
        _restart_block(part, item)
        for part in _split_restart_blocks(blocks_text.strip())
    )
    return RestartTarget(session_id, blocks)


def parse_restart_targets(values):
    """Expand the ``--restart-dropped`` arguments into targets.

    Each argument is ``ID=START..END/WH[+START..END/WH…]``; one argument may
    list several comma-separated targets and the flag repeats, so a paste of
    the evidenced table works as-is. Order is the operator's. Raises
    ValueError naming the offending item: a malformed target, an id with
    whitespace or ``/`` inside it, an instant that is not ISO-8601 with an
    explicit offset, a non-number, a non-positive energy, a block whose start
    is not strictly before its end, or the same session named twice (which of
    the two would win?). Several blocks for one id are the operator's block
    list; their order is the classifier's to judge, because only the record
    can tell whether the named sequence is the unrecorded one.
    """
    targets = []
    seen = set()
    for value in values:
        for item in value.split(","):
            item = item.strip()
            if not item:
                raise ValueError("empty target in --restart-dropped")
            target = _restart_target(item)
            if target.session_id in seen:
                raise ValueError(f"duplicate target for session {target.session_id}")
            seen.add(target.session_id)
            targets.append(target)
    return targets


def _is_epoch_only_shape(document, original, prior):
    """True when every interval-list fact of the #242 shape holds.

    The evidence, all at journal precision: at least two usable, non-
    overlapping intervals in start order, the last interval's energy equal to
    the record's stored figure (ORIGINAL — the later epoch's cumulative), and
    the earlier intervals summing to the earlier epoch's recorded figure
    (PRIOR). None of these checks reads the document's current ``wh``: a
    changed figure is reported as CHANGED after the shape passes, so the
    precedence cannot depend on the value being repaired.

    The band test is deliberately *not* here. ``web/js/cost.js`` computes the
    excess and the band from the stored ``wh``, so the write decision needs
    the stored figure — which may already have moved away from ORIGINAL. See
    ``_exceeds_web_band`` and ``classify_epoch_only``.
    """
    intervals = document.get("intervals")
    if not isinstance(intervals, (list, tuple)) or len(intervals) < 2:
        return False
    if not all(usable_interval(entry) for entry in intervals):
        return False
    previous_end = None
    for entry in intervals:
        started_at = _endpoint_ms(entry["started_at"])
        if previous_end is not None and started_at < previous_end:
            return False
        previous_end = _endpoint_ms(entry["ended_at"])
    if not same_at_journal_precision(intervals[-1]["wh"], original):
        return False
    earlier = float(sum(float(entry["wh"]) for entry in intervals[:-1]))
    return same_at_journal_precision(earlier, prior)


def _exceeds_web_band(stored, total):
    """True when ``total`` exceeds the stored aggregate by more than the band.

    ``web/js/cost.js`` (``sessionIntervalsValid``) computes both the excess and
    the band from the document's stored ``wh`` — the figure it prices — so the
    write decision must too. Using the journal-rounded ORIGINAL here would
    shrink the band (``%g`` rounds 15285.94 down to 15285.9) and admit a list
    the web already accepts. The caller has established that ``stored`` is a
    finite number matching ORIGINAL at journal precision.
    """
    return total - float(stored) > energy_tolerance(float(stored))


def epoch_candidate(document):
    """True when a document's shape *could* be the epoch-only under-count.

    The owner scan's discovery predicate, not proof. It reads no journal
    figure: the stored ``wh`` must equal the last interval's energy at the
    journal's precision (the same ``%g`` comparison the classifier uses), an
    earlier interval must exist, and the interval sum must exceed that stored
    figure by more than the web band computed from it. A positive hit still
    needs the record's own ORIGINAL/PRIOR from the journal and a
    ``classify_epoch_only`` dry run. The scan deliberately does not check the
    interval endpoints' usability or overlap — the classifier does — so a hit
    is candidate evidence only, and may still be refused there.
    """
    if not isinstance(document, dict):
        return False
    intervals = document.get("intervals")
    stored = document.get("wh")
    if not isinstance(intervals, (list, tuple)) or len(intervals) < 2:
        return False
    if not _is_number(stored) or stored < 0:
        return False
    figures = [
        entry.get("wh") if isinstance(entry, dict) else None for entry in intervals
    ]
    if not all(_is_number(figure) and figure >= 0 for figure in figures):
        return False
    if not same_at_journal_precision(figures[-1], stored):
        return False
    return _exceeds_web_band(stored, float(sum(figures)))


def classify_epoch_only(document, original, prior):
    """Verdict for one named record: write, already-corrected, changed, etc.

    Precedence, most specific state first: a document carrying ``open: true``
    is OPEN, checked before all of them (#263); a missing document is
    EPOCH_MISSING; a document already carrying the interval sum — at the
    journal's precision — is EPOCH_CORRECTED; a document that is not the
    evidenced interval shape is EPOCH_NOT_EPOCH_ONLY; a stored figure that no
    longer equals ``original`` is EPOCH_CHANGED; a document whose interval
    list is already inside the web guard's band of its stored figure is
    EPOCH_NOT_EPOCH_ONLY (the web prices it, so there is no under-count to
    repair); only then is the write proposed, with ``proposed_wh`` the exact
    interval sum.

    The order puts the idempotency check first, so the corrected figure can
    never be mistaken for a shape refusal (the corrected document's stored
    ``wh`` is no longer the last interval's energy, so the shape checks would
    otherwise reject it). The band gate follows the ``changed`` check: a
    stored figure that moved is reported as changed however near the list it
    now sits, while a figure still matching the evidence is refused as
    not-epoch-only when the list needs no repair. Nothing outside the write
    state is ever written.
    """
    original = float(original)
    prior = float(prior)
    if document is None:
        return EpochDecision(EPOCH_MISSING, None, None, prior, original, None)
    if not isinstance(document, dict):
        return EpochDecision(EPOCH_CHANGED, None, None, prior, original, None)
    stored = document.get("wh")
    interval_sum = _interval_sum(document.get("intervals"))
    if _is_open(document):
        return EpochDecision(OPEN, stored, interval_sum, prior, original, None)
    if interval_sum is not None and same_at_journal_precision(stored, interval_sum):
        return EpochDecision(
            EPOCH_CORRECTED, stored, interval_sum, prior, original, None
        )
    if not _is_epoch_only_shape(document, original, prior):
        return EpochDecision(
            EPOCH_NOT_EPOCH_ONLY, stored, interval_sum, prior, original, None
        )
    if not same_at_journal_precision(stored, original):
        return EpochDecision(EPOCH_CHANGED, stored, interval_sum, prior, original, None)
    if not _exceeds_web_band(stored, interval_sum):
        return EpochDecision(
            EPOCH_NOT_EPOCH_ONLY, stored, interval_sum, prior, original, None
        )
    return EpochDecision(
        EPOCH_WRITE, stored, interval_sum, prior, original, interval_sum
    )


# The epoch-suffix repair (#255).


class EpochSuffixDecision(NamedTuple):
    """One named record's verdict, its figures and the selected tail.

    The six fields mirror ``EpochDecision``; ``tail`` is the matched run's
    interval count (0 when no run matched) and ``tail_from`` is the boundary
    interval's ``started_at`` as stored — the instant the dry run ties to the
    journal's ``interval opened: baseline 0 Wh`` line.
    """

    classification: str
    stored_wh: object
    interval_sum: Optional[float]
    prior: float
    original: float
    proposed_wh: Optional[float]
    tail: int
    tail_from: object


def _suffix_boundary(document, original, prior):
    """Every split the journal evidence admits, as indices into ``intervals``.

    An empty list means the shape does not hold at all: fewer than three
    usable intervals, not in start order or overlapping (the same pairwise test
    ``_is_epoch_only_shape`` applies), or no ``k`` whose suffix sums to
    ``original`` while its prefix sums to ``prior`` — all at journal precision.
    More than one index is the ambiguity the caller must refuse; ``k`` runs
    from 1 to n−2, so the tail is always two or more intervals (a one-interval
    tail is the epoch-only shape).
    """
    intervals = document.get("intervals")
    if not isinstance(intervals, (list, tuple)) or len(intervals) < 3:
        return []
    if not all(usable_interval(entry) for entry in intervals):
        return []
    previous_end = None
    for entry in intervals:
        started_at = _endpoint_ms(entry["started_at"])
        if previous_end is not None and started_at < previous_end:
            return []
        previous_end = _endpoint_ms(entry["ended_at"])
    figures = [float(entry["wh"]) for entry in intervals]
    splits = []
    for k in range(1, len(figures) - 1):
        suffix = sum(figures[k:])
        if same_at_journal_precision(suffix, original) and same_at_journal_precision(
            sum(figures[:k]), prior
        ):
            splits.append(k)
    return splits


def classify_epoch_suffix(document, original, prior):
    """Verdict for one split post-clear epoch: write, corrected, changed, etc.

    Precedence, most specific state first: a document carrying ``open: true``
    is OPEN, checked before all of them (#263); a missing document is
    SUFFIX_MISSING; a document already carrying the interval sum — at the
    journal's precision — is SUFFIX_CORRECTED; a document whose interval list
    admits no unique journal-precision split into (PRIOR, ORIGINAL) is
    SUFFIX_NOT_SHAPE, or SUFFIX_AMBIGUOUS when more than one split matches; a
    stored figure that no longer equals ``original`` is SUFFIX_CHANGED; a list
    already inside the web guard's band of its stored figure is
    SUFFIX_NOT_SHAPE (the web prices it, so no write is owed); only then is the
    write proposed, with ``proposed_wh`` the exact interval sum.

    The idempotency check comes first so the corrected figure is never mistaken
    for a shape refusal, and the shape is judged before the stored figure so a
    document that is not the evidenced shape is reported as such even when its
    ``wh`` has also moved. Nothing outside the write state is ever written.
    """
    original = float(original)
    prior = float(prior)
    if document is None:
        return EpochSuffixDecision(
            SUFFIX_MISSING, None, None, prior, original, None, 0, None
        )
    if not isinstance(document, dict):
        return EpochSuffixDecision(
            SUFFIX_CHANGED, None, None, prior, original, None, 0, None
        )
    stored = document.get("wh")
    interval_sum = _interval_sum(document.get("intervals"))
    if _is_open(document):
        return EpochSuffixDecision(
            OPEN, stored, interval_sum, prior, original, None, 0, None
        )
    if interval_sum is not None and same_at_journal_precision(stored, interval_sum):
        return EpochSuffixDecision(
            SUFFIX_CORRECTED, stored, interval_sum, prior, original, None, 0, None
        )
    splits = _suffix_boundary(document, original, prior)
    if len(splits) > 1:
        return EpochSuffixDecision(
            SUFFIX_AMBIGUOUS, stored, interval_sum, prior, original, None, 0, None
        )
    if not splits:
        return EpochSuffixDecision(
            SUFFIX_NOT_SHAPE, stored, interval_sum, prior, original, None, 0, None
        )
    boundary = splits[0]
    tail = len(document["intervals"]) - boundary
    tail_from = document["intervals"][boundary]["started_at"]
    if not same_at_journal_precision(stored, original):
        return EpochSuffixDecision(
            SUFFIX_CHANGED, stored, interval_sum, prior, original, None, tail, tail_from
        )
    if not _exceeds_web_band(stored, interval_sum):
        return EpochSuffixDecision(
            SUFFIX_NOT_SHAPE,
            stored,
            interval_sum,
            prior,
            original,
            None,
            tail,
            tail_from,
        )
    return EpochSuffixDecision(
        SUFFIX_WRITE,
        stored,
        interval_sum,
        prior,
        original,
        interval_sum,
        tail,
        tail_from,
    )


def suffix_candidate(document):
    """True when a document's shape *could* be the split post-clear epoch.

    The owner scan's discovery predicate, not proof, and it reads no journal
    figure: at least three intervals with finite non-negative figures, a stored
    ``wh`` that equals some trailing run's sum at journal precision, and a
    whole list that exceeds that stored figure by more than the web band. A
    ``write`` requires the same suffix/stored match and band test — ORIGINAL
    equals the run's sum and the stored figure equals ORIGINAL — so the
    predicate cannot omit a record the mode would write. A positive hit still
    needs the record's own ORIGINAL/PRIOR from the journal and a dry run; the
    scan deliberately skips the classifier's usability and ordering checks, so
    a hit may still be refused there.
    """
    if not isinstance(document, dict):
        return False
    intervals = document.get("intervals")
    stored = document.get("wh")
    if not isinstance(intervals, (list, tuple)) or len(intervals) < 3:
        return False
    if not _is_number(stored) or stored < 0:
        return False
    figures = [
        entry.get("wh") if isinstance(entry, dict) else None for entry in intervals
    ]
    if not all(_is_number(figure) and figure >= 0 for figure in figures):
        return False
    # The classifier sums ``float`` figures; summing the stored ints here would
    # render differently above 2^53 and let the scan miss a record the mode
    # writes.
    figures = [float(figure) for figure in figures]
    if not any(
        same_at_journal_precision(sum(figures[k:]), stored)
        for k in range(1, len(figures) - 1)
    ):
        return False
    return _exceeds_web_band(stored, sum(figures))


# The epoch-partial repair (#254).


def partial_candidate(document):
    """True when a document's shape *could* be the boot-truncated earlier epoch.

    The owner scan's discovery predicate, not proof, and it reads no journal
    figure: at least two intervals with finite non-negative figures, and a
    finite non-negative stored ``wh`` equal to the **last** interval's energy
    at journal precision. There is deliberately **no band test**: the
    unmeasured energy is in no interval, so the list's excess over ``wh`` is
    only the measured remainder — which a boot-truncated record can leave
    inside the web band that ``epoch_candidate`` tests. Completeness: a
    ``write`` requires every entry usable, the last interval equal to ORIGINAL
    and the stored figure equal to ORIGINAL, hence the last interval equals
    the stored figure, so the predicate cannot omit a record the mode would
    write. A positive hit still needs the record's own ORIGINAL/PRIOR from the
    journal and a dry run; the scan deliberately skips the classifier's
    usability and ordering checks, so a hit may still be refused there.
    """
    if not isinstance(document, dict):
        return False
    intervals = document.get("intervals")
    stored = document.get("wh")
    if not isinstance(intervals, (list, tuple)) or len(intervals) < 2:
        return False
    if not _is_number(stored) or stored < 0:
        return False
    figures = [
        entry.get("wh") if isinstance(entry, dict) else None for entry in intervals
    ]
    if not all(_is_number(figure) and figure >= 0 for figure in figures):
        return False
    return same_at_journal_precision(figures[-1], stored)


class PartialDecision(NamedTuple):
    """One named record's verdict and the figures the report prints."""

    classification: str
    stored_wh: object
    interval_sum: Optional[float]
    prior: float
    original: float
    proposed_wh: Optional[float]


def _partial_last_wh(document):
    """The last interval's usable energy, or None when it is not usable."""
    intervals = document.get("intervals")
    if not isinstance(intervals, (list, tuple)) or not intervals:
        return None
    if not usable_interval(intervals[-1]):
        return None
    return float(intervals[-1]["wh"])


def _is_partial_shape(document, original, prior):
    """True when every interval-list fact of the #254 shape holds.

    The evidence, all at journal precision: at least two usable, non-
    overlapping intervals in start order, the last interval's energy equal to
    the record's stored figure (ORIGINAL — the later epoch's own energy), and
    the earlier intervals summing *strictly below* the earlier epoch's
    recorded figure (PRIOR). A sum equal to PRIOR is the epoch-only shape,
    which that mode repairs; a sum above it means the list carries more than
    the journal recorded, a different anomaly this repair cannot name. The
    strictly-below check is what makes the target non-derivable from the
    document: the shortfall is exactly the energy the boots left unmeasured.
    """
    intervals = document.get("intervals")
    if not isinstance(intervals, (list, tuple)) or len(intervals) < 2:
        return False
    if not all(usable_interval(entry) for entry in intervals):
        return False
    previous_end = None
    for entry in intervals:
        started_at = _endpoint_ms(entry["started_at"])
        if previous_end is not None and started_at < previous_end:
            return False
        previous_end = _endpoint_ms(entry["ended_at"])
    if not same_at_journal_precision(intervals[-1]["wh"], original):
        return False
    earlier = float(sum(float(entry["wh"]) for entry in intervals[:-1]))
    if same_at_journal_precision(earlier, prior) or earlier > prior:
        return False
    return True


def classify_epoch_partial(document, original, prior):
    """Verdict for one boot-truncated earlier epoch: write, corrected, etc.

    Precedence, most specific state first: a document carrying ``open: true``
    is OPEN, checked before all of them (#263); a missing document is
    PARTIAL_MISSING; a document already carrying PRIOR plus the last
    interval's energy — at the journal's precision — is PARTIAL_CORRECTED; a
    document that is not the evidenced interval shape is PARTIAL_NOT_SHAPE; a
    stored figure that no longer equals ``original`` is PARTIAL_CHANGED; a
    document whose proposed figure sits inside the web guard's band of its
    stored figure is PARTIAL_NOT_SHAPE (the correction is not owed); only then
    is the write proposed, with ``proposed_wh`` PRIOR plus the later epoch's
    exact energy.

    The idempotency check comes first so the corrected figure is never mistaken
    for a shape refusal, and the shape is judged before the stored figure so a
    document that is not the evidenced shape is reported as such even when its
    ``wh`` has also moved. Nothing outside the write state is ever written.
    """
    original = float(original)
    prior = float(prior)
    if document is None:
        return PartialDecision(PARTIAL_MISSING, None, None, prior, original, None)
    if not isinstance(document, dict):
        return PartialDecision(PARTIAL_CHANGED, None, None, prior, original, None)
    stored = document.get("wh")
    interval_sum = _interval_sum(document.get("intervals"))
    if _is_open(document):
        return PartialDecision(OPEN, stored, interval_sum, prior, original, None)
    last_wh = _partial_last_wh(document)
    if last_wh is not None and same_at_journal_precision(stored, prior + last_wh):
        return PartialDecision(
            PARTIAL_CORRECTED, stored, interval_sum, prior, original, None
        )
    if not _is_partial_shape(document, original, prior):
        return PartialDecision(
            PARTIAL_NOT_SHAPE, stored, interval_sum, prior, original, None
        )
    if not same_at_journal_precision(stored, original):
        return PartialDecision(
            PARTIAL_CHANGED, stored, interval_sum, prior, original, None
        )
    proposed = prior + last_wh
    if not _exceeds_web_band(stored, proposed):
        return PartialDecision(
            PARTIAL_NOT_SHAPE, stored, interval_sum, prior, original, None
        )
    return PartialDecision(
        PARTIAL_WRITE, stored, interval_sum, prior, original, proposed
    )


# The restart-dropped repair (#264).


class RestartDecision(NamedTuple):
    """One named record's verdict, its figures and the proposed interval list.

    ``intervals`` is the merged list the write installs — the stored entries
    with each missing block inserted at its start-order position — and is set
    only for RESTART_WRITE. ``blocks`` is the target's block list, so the
    report can name every block the evidence supplied; ``present`` is the
    subset the stored list already carries, which the write leaves in place.
    """

    classification: str
    stored_wh: object
    interval_sum: Optional[float]
    proposed_wh: Optional[float]
    intervals: Optional[tuple]
    blocks: tuple
    present: tuple = ()


def _block_bounds(block, document):
    """``(start_ms, end_ms, start_value)`` for one named block.

    ``start_value`` is what the new interval carries: the block's own instant,
    or the record's stored ``started_at`` when the target names the token.
    """
    if block.started_at == RECORD_START:
        start_value = document.get("started_at")
    else:
        start_value = block.started_at
    return _endpoint_ms(start_value), _endpoint_ms(block.ended_at), start_value


def _is_restart_shape(document):
    """True when the stored record reconciles and its list is usable, ordered.

    The evidence, all at journal precision: ``wh`` a finite number ≥ 0, a
    non-empty list of usable intervals in start order, and ``wh`` equal to the
    list's sum. The equality is the module's ``%g`` comparison, not bit
    equality: two of the four records carry float noise in ``wh``
    (25357.210000001603 against a list summing 25357.21), and reconciling at
    that precision is exactly what makes them the mode's candidates. Binary
    noise alone also reconciles: the bridge accumulates ``wh`` tick by tick
    while this sums the stored list, so a total sitting on a ``%g`` midpoint
    can render one digit apart in the two, and a difference that small is
    never a different figure.
    """
    intervals = document.get("intervals")
    if not isinstance(intervals, (list, tuple)) or not intervals:
        return False
    if not all(usable_interval(entry) for entry in intervals):
        return False
    previous_end = None
    for entry in intervals:
        started_at = _endpoint_ms(entry["started_at"])
        if previous_end is not None and started_at < previous_end:
            return False
        previous_end = _endpoint_ms(entry["ended_at"])
    stored = document.get("wh")
    if not _is_number(stored) or stored < 0:
        return False
    total = float(sum(float(entry["wh"]) for entry in intervals))
    return same_at_journal_precision(stored, total) or math.isclose(
        float(stored), total, rel_tol=1e-12
    )


def _block_is_present(document, block):
    """True when the stored list already carries this block.

    The idempotency test: bounds and energy must match a stored interval
    exactly, which is what the repair itself writes. The blocks of one target
    never overlap each other, so each match is a distinct interval.
    """
    intervals = document.get("intervals")
    if not isinstance(intervals, (list, tuple)):
        return False
    start_ms, end_ms, _start_value = _block_bounds(block, document)
    return any(
        isinstance(entry, dict)
        and start_ms == _endpoint_ms(entry.get("started_at"))
        and end_ms == _endpoint_ms(entry.get("ended_at"))
        and _is_number(entry.get("wh"))
        and float(entry["wh"]) == block.wh
        for entry in intervals
    )


def _restart_block_refusal(document, blocks):
    """The first block-level refusal, or None when every block fits a gap.

    The checks, in the order the evidence reads: a block's own bounds must be
    ordered, the named blocks must be a start-ordered, non-overlapping
    sequence, each block must end inside the record's stored span (its open may
    precede the record's start — the journal timestamps the block's open and
    ``started_at`` the charger's timer, derived at close), and no block may
    overlap a stored interval. The span test is on the block's end because the
    record's own start is derived from that timer: 1796411787's block opened at
    19:16:22Z and the record starts at 19:16:27.135019Z, five seconds later.
    """
    resolved = [_block_bounds(block, document) for block in blocks]
    previous_end = None
    for start_ms, end_ms, _start_value in resolved:
        if start_ms is None or end_ms is None or not start_ms < end_ms:
            return RESTART_BLOCK_OUTSIDE
        if previous_end is not None and start_ms < previous_end:
            return RESTART_BLOCKS_UNORDERED
        previous_end = end_ms
    span_start = _endpoint_ms(document.get("started_at"))
    span_end = _endpoint_ms(document.get("ended_at"))
    for _start_ms, end_ms, _start_value in resolved:
        if span_start is None or span_end is None:
            return RESTART_BLOCK_OUTSIDE
        if end_ms < span_start or end_ms > span_end:
            return RESTART_BLOCK_OUTSIDE
    for start_ms, end_ms, _start_value in resolved:
        for entry in document["intervals"]:
            interval_start = _endpoint_ms(entry["started_at"])
            interval_end = _endpoint_ms(entry["ended_at"])
            if start_ms < interval_end and interval_start < end_ms:
                return RESTART_BLOCK_OVERLAPS
    return None


def _merged_intervals(document, blocks):
    """The stored list with each missing block inserted in start order.

    A restart drops whichever block was open, so a record that kept charging
    after it reopens writes later intervals too: 1794770213's dropped block
    belongs between its 16 Nov and 17 Nov sessions. The blocks have already
    been checked against every stored interval, so sorting the two sets by
    start is the merged list with no overlap.
    """
    merged = []
    for block in blocks:
        _start_ms, _end_ms, start_value = _block_bounds(block, document)
        merged.append(
            (
                _endpoint_ms(start_value),
                {
                    "started_at": start_value,
                    "ended_at": block.ended_at,
                    "wh": block.wh,
                },
            )
        )
    merged.extend(
        (_endpoint_ms(entry["started_at"]), entry) for entry in document["intervals"]
    )
    merged.sort(key=lambda item: item[0])
    return tuple(entry for _start_ms, entry in merged)


def classify_restart_dropped(document, blocks):
    """Verdict for one record and the blocks the journal says it dropped.

    Precedence, most specific state first: a missing document is
    RESTART_MISSING; a document still carrying ``open: true`` (#263) is OPEN,
    checked before the shape so a live block is never read as a completed
    record whatever its figures say (its list grows in place, so the two modes
    that write intervals must not touch it); a document that already carries
    every named block and whose ``wh`` equals the stored list's sum is
    RESTART_CORRECTED (the rerun state); a document that does not reconcile —
    unusable or unordered
    intervals, a ``wh`` that is no longer the list's sum — is
    RESTART_CHANGED; a named block whose bounds do not form an ordered,
    non-overlapping sequence, whose end is outside the stored span or which
    overlaps a stored interval is refused as RESTART_BLOCKS_UNORDERED,
    RESTART_BLOCK_OUTSIDE or RESTART_BLOCK_OVERLAPS; only then is the write
    proposed, with ``intervals`` the stored list plus the missing blocks in
    start order and ``proposed_wh`` its exact sum.

    The idempotency check comes first so a corrected record is never mistaken
    for a changed one, and a block a previous run already restored is dropped
    from the insert rather than refused for overlapping itself, so a split run
    (or a newly found block beside restored ones) still repairs the record.
    The record's shape is judged before the blocks so a document that has moved
    is reported as such even when the target also names blocks it can no
    longer take. Nothing outside the write state is ever written.
    """
    blocks = tuple(blocks)
    if document is None:
        return RestartDecision(RESTART_MISSING, None, None, None, None, blocks)
    if not isinstance(document, dict):
        return RestartDecision(RESTART_CHANGED, None, None, None, None, blocks)
    stored = document.get("wh")
    interval_sum = _interval_sum(document.get("intervals"))
    if _is_open(document):
        return RestartDecision(OPEN, stored, interval_sum, None, None, blocks)
    if not _is_restart_shape(document):
        return RestartDecision(
            RESTART_CHANGED, stored, interval_sum, None, None, blocks
        )
    present = []
    missing = []
    for block in blocks:
        if _block_is_present(document, block):
            present.append(block)
        else:
            missing.append(block)
    present = tuple(present)
    missing = tuple(missing)
    if not missing:
        return RestartDecision(
            RESTART_CORRECTED, stored, interval_sum, None, None, blocks, present
        )
    refusal = _restart_block_refusal(document, missing)
    if refusal is not None:
        return RestartDecision(
            refusal, stored, interval_sum, None, None, blocks, present
        )
    intervals = _merged_intervals(document, missing)
    total = float(sum(float(entry["wh"]) for entry in intervals))
    return RestartDecision(
        RESTART_WRITE, stored, interval_sum, total, intervals, blocks, present
    )


# The stale-restore over-count (#266 § 1).


class StaleTarget(NamedTuple):
    """One named stale-restore repair.

    ``session_id`` is the record's id and ``original`` the record's stored
    ``wh`` — the figure the operator reads before the repair (1795281665's is
    the 12261.16 ``--carried`` wrote; the journal's own last line holds the
    pre-carried 14890.8). It is the anchor that makes the repair evidence-tied
    and idempotent, not the target: the write is the interval sum.
    """

    session_id: str
    original: float


class StaleDecision(NamedTuple):
    """One named record's verdict and the figures the report prints."""

    classification: str
    stored_wh: object
    interval_sum: Optional[float]
    original: float
    proposed_wh: Optional[float]


def _stale_target(item):
    """One ``ID=ORIGINAL`` item as a target; ValueError if malformed.

    The grammar is the carried mode's with one figure: the two parts are
    stripped, an id still carrying whitespace or ``/`` inside it is rejected
    rather than compared literally, and the figure must be finite and
    positive.
    """
    session_id, sep, original = item.partition("=")
    session_id = session_id.strip()
    original = original.strip()
    if not sep or not session_id or not original or "/" in original:
        raise ValueError(f"expected ID=ORIGINAL, got {item!r}")
    if "/" in session_id or any(character.isspace() for character in session_id):
        raise ValueError(f"session id must not contain whitespace or '/', got {item!r}")
    try:
        original_value = float(original)
    except ValueError:
        raise ValueError(f"original must be a number, got {item!r}") from None
    if not math.isfinite(original_value):
        raise ValueError(f"original must be finite, got {item!r}")
    if not 0 < original_value:
        raise ValueError(f"original must be positive, got {item!r}")
    return StaleTarget(session_id, original_value)


def parse_stale_targets(values):
    """Expand the ``--stale-restore`` arguments into targets.

    Each argument is ``ID=ORIGINAL``; one argument may list several
    comma-separated targets and the flag repeats, so a paste of the evidenced
    table works as-is. Order is the operator's. Each part is stripped of
    surrounding whitespace. Raises ValueError naming the offending item: a
    malformed target, an id with whitespace or ``/`` inside it, a non-number,
    a figure that is not finite and positive, or the same session named twice
    (which of the two would win?).
    """
    targets = []
    seen = set()
    for value in values:
        for item in value.split(","):
            item = item.strip()
            if not item:
                raise ValueError("empty target in --stale-restore")
            target = _stale_target(item)
            if target.session_id in seen:
                raise ValueError(f"duplicate target for session {target.session_id}")
            seen.add(target.session_id)
            targets.append(target)
    return targets


def _ordered_usable_intervals(document):
    """The stored interval list when every entry is usable and in start order.

    The same pairwise test every epoch mode applies: a non-empty list whose
    entries are usable (finite positive energy over a real span) and whose
    starts do not move backwards. Returns None for any other shape.
    """
    intervals = document.get("intervals")
    if not isinstance(intervals, (list, tuple)) or not intervals:
        return None
    if not all(usable_interval(entry) for entry in intervals):
        return None
    previous_end = None
    for entry in intervals:
        started_at = _endpoint_ms(entry["started_at"])
        if previous_end is not None and started_at < previous_end:
            return None
        previous_end = _endpoint_ms(entry["ended_at"])
    return intervals


def classify_stale_restore(document, original):
    """Verdict for one stale-restore over-count: write, corrected, changed…

    Precedence, most specific state first: a missing document is
    STALE_MISSING; a document carrying the open charging-block checkpoint is
    OPEN; a stored ``wh`` already equal to the interval sum at journal
    precision is STALE_CORRECTED (the rerun state); a document that is not the
    evidenced interval shape is STALE_NOT_SHAPE; a stored figure that no longer
    equals ``original`` is STALE_CHANGED; only then is the write proposed, with
    ``proposed_wh`` the exact interval sum.

    The shape is the inverse of the legacy predicate: an empty, unusable or
    unordered interval list, or one whose sum is *not below* the stored figure
    by more than the web guard's band, is refused. The band is computed from
    the stored figure — the figure the web prices — exactly as
    ``web/js/cost.js`` computes it. A corrected record's stored figure is the
    sum, which reconciles, so the idempotency check has to come first or that
    shape would be refused as not below itself. Nothing outside the write
    state is ever written.
    """
    original = float(original)
    if document is None:
        return StaleDecision(STALE_MISSING, None, None, original, None)
    if not isinstance(document, dict):
        return StaleDecision(STALE_CHANGED, None, None, original, None)
    stored = document.get("wh")
    interval_sum = _interval_sum(document.get("intervals"))
    if _is_open(document):
        return StaleDecision(OPEN, stored, interval_sum, original, None)
    if interval_sum is not None and same_at_journal_precision(stored, interval_sum):
        return StaleDecision(STALE_CORRECTED, stored, interval_sum, original, None)
    if (
        _ordered_usable_intervals(document) is None
        or not _is_number(stored)
        or stored < 0
        or not float(stored) - interval_sum > energy_tolerance(float(stored))
    ):
        return StaleDecision(STALE_NOT_SHAPE, stored, interval_sum, original, None)
    if not same_at_journal_precision(stored, original):
        return StaleDecision(STALE_CHANGED, stored, interval_sum, original, None)
    return StaleDecision(STALE_WRITE, stored, interval_sum, original, interval_sum)


# The outage-unticked shortfall (#266 § 2).


class OutageTarget(NamedTuple):
    """One named outage-unticked repair.

    ``original`` is the ``wh`` the journal recorded for the record,
    ``interval_wh`` the energy the journalled interval carries, and ``add`` the
    step the counter took across the outage — the energy history booked and the
    session path never credited.
    """

    session_id: str
    original: float
    interval_wh: float
    add: float


class OutageDecision(NamedTuple):
    """One named record's verdict, its figures and the updated interval list.

    ``intervals`` is the list the write installs — the stored entries with the
    matched interval's energy raised by ADD — and is set only for
    OUTAGE_WRITE. ``matched`` is that interval's index (None when the shape did
    not hold), and the four matched fields name it for the report and the
    apply log.
    """

    classification: str
    stored_wh: object
    interval_sum: Optional[float]
    original: float
    interval_wh: float
    add: float
    proposed_wh: Optional[float]
    proposed_intervals: Optional[tuple]
    matched: Optional[int] = None
    matched_started_at: object = None
    matched_ended_at: object = None
    matched_wh: Optional[float] = None
    proposed_interval_wh: Optional[float] = None


def _outage_target(item):
    """One ``ID=ORIGINAL/INTERVAL/ADD`` item; ValueError if malformed.

    The parts are stripped, an id still carrying whitespace or ``/`` inside it
    is rejected rather than compared literally, and all three figures must be
    finite and positive — ADD is the energy to add, so zero adds nothing.
    """
    session_id, sep, figures = item.partition("=")
    original, slash_one, rest = figures.partition("/")
    interval_wh, slash_two, add = rest.partition("/")
    session_id = session_id.strip()
    original = original.strip()
    interval_wh = interval_wh.strip()
    add = add.strip()
    if not sep or not session_id or not slash_one or not slash_two or "/" in add:
        raise ValueError(f"expected ID=ORIGINAL/INTERVAL/ADD, got {item!r}")
    if "/" in session_id or any(character.isspace() for character in session_id):
        raise ValueError(f"session id must not contain whitespace or '/', got {item!r}")
    try:
        original_value = float(original)
        interval_value = float(interval_wh)
        add_value = float(add)
    except ValueError:
        raise ValueError(
            f"original, interval and add must be numbers, got {item!r}"
        ) from None
    if not all(
        math.isfinite(value) for value in (original_value, interval_value, add_value)
    ):
        raise ValueError(
            f"original, interval and add must be finite, got {item!r}"
        )
    if not 0 < original_value:
        raise ValueError(f"original must be positive, got {item!r}")
    if not 0 < interval_value:
        raise ValueError(f"interval must be positive, got {item!r}")
    if not 0 < add_value:
        raise ValueError(f"add must be positive, got {item!r}")
    return OutageTarget(session_id, original_value, interval_value, add_value)


def parse_outage_targets(values):
    """Expand the ``--outage-unticked`` arguments into targets.

    Each argument is ``ID=ORIGINAL/INTERVAL/ADD``; one argument may list
    several comma-separated targets and the flag repeats, so a paste of the
    evidenced table works as-is. Order is the operator's. Each part is stripped
    of surrounding whitespace. Raises ValueError naming the offending item: a
    malformed target, an id with whitespace or ``/`` inside it, a non-number,
    a figure that is not finite and positive (ADD included — zero adds
    nothing), or the same session named twice.
    """
    targets = []
    seen = set()
    for value in values:
        for item in value.split(","):
            item = item.strip()
            if not item:
                raise ValueError("empty target in --outage-unticked")
            target = _outage_target(item)
            if target.session_id in seen:
                raise ValueError(f"duplicate target for session {target.session_id}")
            seen.add(target.session_id)
            targets.append(target)
    return targets


def _reconciles(stored, total):
    """True when a stored figure equals an interval total at journal precision.

    The module's ``%g`` comparison, widened by one part in 10^12 for the two
    additions' binary noise: the bridge accumulates ``wh`` tick by tick while
    this sums the stored list, so the tool's own write can land on the other
    side of a sixth-significant-digit midpoint. A difference that small is
    never a different figure.
    """
    if not _is_number(stored) or total is None:
        return False
    return same_at_journal_precision(stored, total) or math.isclose(
        float(stored), float(total), rel_tol=1e-12
    )


def _outage_interval_matches(intervals, figure):
    """The indices of the intervals whose energy matches ``figure`` at ``%g``."""
    return [
        index
        for index, entry in enumerate(intervals)
        if same_at_journal_precision(entry["wh"], figure)
    ]


def _outage_corrected(stored, intervals, interval_wh, add):
    """True when the document carries the state the outage write installs.

    The write adds ADD to the matched interval's own figure and to the stored
    ``wh``, so the corrected document reconciles and carries exactly one
    interval at INTERVAL + ADD — the named figure plus the named step, at
    journal precision. Recognising that artefact, instead of comparing the
    aggregate with ORIGINAL + ADD, is what makes the rerun a no-op for every
    named ADD: 723.004 writes ``wh`` 2812.6459, whose ``%g`` reads 2812.65
    while ORIGINAL + ADD still reads 2812.64, so the aggregate comparison
    alone would call the repaired record ``not-outage-unticked``.
    """
    total = float(sum(float(entry["wh"]) for entry in intervals))
    if not _reconciles(stored, total):
        return False
    return (
        sum(
            1
            for entry in intervals
            if same_at_journal_precision(float(entry["wh"]) - add, interval_wh)
        )
        == 1
    )


def classify_outage_unticked(document, original, interval_wh, add):
    """Verdict for one outage-unticked shortfall: write, corrected, changed…

    Precedence, most specific state first: a missing document is
    OUTAGE_MISSING; a document carrying the open charging-block checkpoint is
    OPEN; a document carrying the write's own artefacts — its list reconciled
    with the stored figure and exactly one interval at ``interval_wh + add`` —
    is OUTAGE_CORRECTED (the rerun state); a document whose list is unusable,
    unordered or not reconciled with the stored figure is OUTAGE_NOT_SHAPE; a
    list with no interval at ``interval_wh`` is OUTAGE_NOT_SHAPE, and more than
    one is OUTAGE_AMBIGUOUS; a stored figure that no longer equals ``original``
    is OUTAGE_CHANGED; only then is the write proposed, adding ``add`` to the
    matched interval's energy and to the stored figure.

    The idempotency check comes first so the corrected figure — which no
    longer carries the evidenced interval energy — is never mistaken for a
    shape refusal. The shape is judged before the stored figure so a document
    that is not the evidenced shape is reported as such even when its ``wh``
    has also moved. Nothing outside the write state is ever written.
    """
    original = float(original)
    interval_wh = float(interval_wh)
    add = float(add)
    if document is None:
        return OutageDecision(
            OUTAGE_MISSING, None, None, original, interval_wh, add, None, None
        )
    if not isinstance(document, dict):
        return OutageDecision(
            OUTAGE_CHANGED, None, None, original, interval_wh, add, None, None
        )
    stored = document.get("wh")
    interval_sum = _interval_sum(document.get("intervals"))
    if _is_open(document):
        return OutageDecision(
            OPEN, stored, interval_sum, original, interval_wh, add, None, None
        )
    intervals = _ordered_usable_intervals(document)
    if intervals is not None and _outage_corrected(
        stored, intervals, interval_wh, add
    ):
        return OutageDecision(
            OUTAGE_CORRECTED,
            stored,
            interval_sum,
            original,
            interval_wh,
            add,
            None,
            None,
        )
    if intervals is None or not _is_number(stored) or stored < 0:
        return OutageDecision(
            OUTAGE_NOT_SHAPE,
            stored,
            interval_sum,
            original,
            interval_wh,
            add,
            None,
            None,
        )
    total = float(sum(float(entry["wh"]) for entry in intervals))
    if not _reconciles(stored, total):
        return OutageDecision(
            OUTAGE_NOT_SHAPE,
            stored,
            interval_sum,
            original,
            interval_wh,
            add,
            None,
            None,
        )
    matches = _outage_interval_matches(intervals, interval_wh)
    if not matches:
        return OutageDecision(
            OUTAGE_NOT_SHAPE,
            stored,
            interval_sum,
            original,
            interval_wh,
            add,
            None,
            None,
        )
    if len(matches) > 1:
        return OutageDecision(
            OUTAGE_AMBIGUOUS,
            stored,
            interval_sum,
            original,
            interval_wh,
            add,
            None,
            None,
        )
    matched = matches[0]
    matched_entry = intervals[matched]
    matched_wh = float(matched_entry["wh"])
    matched_started_at = matched_entry["started_at"]
    matched_ended_at = matched_entry["ended_at"]
    if not same_at_journal_precision(stored, original):
        return OutageDecision(
            OUTAGE_CHANGED,
            stored,
            interval_sum,
            original,
            interval_wh,
            add,
            None,
            None,
            matched,
            matched_started_at,
            matched_ended_at,
            matched_wh,
        )
    proposed_interval_wh = matched_wh + add
    proposed_intervals = tuple(
        dict(entry, wh=proposed_interval_wh) if index == matched else entry
        for index, entry in enumerate(intervals)
    )
    return OutageDecision(
        OUTAGE_WRITE,
        stored,
        interval_sum,
        original,
        interval_wh,
        add,
        float(stored) + add,
        proposed_intervals,
        matched,
        matched_started_at,
        matched_ended_at,
        matched_wh,
        proposed_interval_wh,
    )
