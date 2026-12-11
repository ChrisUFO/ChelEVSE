"""Repair-decision tests for stored session ``wh`` (#195, #229, #242, #254,
#255, #264, #266).

No Firestore, bridge or web import: the decisions are pure, so every
criterion, boundary and classification is tested on plain dicts — the shapes
``.to_dict()`` returns, datetimes and numbers included. The live documents
that motivated the repairs (November 2026) appear here as fixtures so the
exact production cases stay pinned: the eight undercounts the legacy mode
repairs (#195), the seven over-counted records the carried mode corrects
(#229) with their evidencing figures, the one epoch-only under-count the
named mode corrects to its interval sum (#242), the split post-clear tails
the suffix mode reconciles (#255), the one boot-truncated earlier epoch the
partial mode restores from the journal (#254), and the four records a
mid-charge restart truncated, which the restart-dropped mode restores from
the journal's own blocks (#264), and the two records that misstate their own
energy in #266's shapes — a stale counter restore's over-count and an
outage's unticked energy.
"""

import math
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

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
    RestartBlock,
    RestartTarget,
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
    classify_carried,
    classify_epoch_only,
    classify_epoch_partial,
    classify_epoch_suffix,
    classify_outage_unticked,
    classify_restart_dropped,
    classify_session,
    classify_stale_restore,
    energy_tolerance,
    epoch_candidate,
    parse_before,
    parse_carried_targets,
    parse_epoch_targets,
    parse_outage_targets,
    parse_restart_targets,
    parse_stale_targets,
    partial_candidate,
    repair_wh,
    same_at_journal_precision,
    suffix_candidate,
    usable_interval,
)

START = datetime(2026, 11, 1, 23, 0, 0)


def interval(wh, minutes=30, start=START):
    """One usable charging interval: positive wh over a real span."""
    return {
        "started_at": start,
        "ended_at": start + timedelta(minutes=minutes),
        "wh": wh,
    }


def session(wh, intervals):
    return {
        "started_at": START,
        "ended_at": START + timedelta(hours=8),
        "wh": wh,
        "intervals": intervals,
    }


def split(total, parts=2):
    """One usable interval list whose wh values sum to ``total``."""
    each = total / parts
    return [interval(each) for _ in range(parts)]


class RepairLiveDocuments(unittest.TestCase):
    """The eight live November-2026 documents: each repairs to its sum."""

    LIVE = [
        (15956, 48038),
        (11360, 24981),
        (23744, 29317),
        (14086, 22758),
        (11738, 20265),
        (11013, 19236),
        (12121, 14146),
        (8375, 10960),
    ]

    def test_every_live_undercount_repairs_to_the_interval_sum(self):
        for wh, total in self.LIVE:
            with self.subTest(wh=wh):
                decision = classify_session(session(wh, split(total)))
                self.assertEqual(decision.classification, REPAIR)
                self.assertEqual(decision.repaired_wh, float(total))
                self.assertEqual(decision.wh, float(wh))
                self.assertEqual(decision.interval_sum, float(total))

    def test_the_repaired_value_reconciles_within_the_web_guard(self):
        # The tolerance is the web's own, so a repaired document prices its
        # intervals by construction (|sum - wh| == 0 <= max(250, 2%)).
        for wh, total in self.LIVE:
            with self.subTest(wh=wh):
                repaired = repair_wh(session(wh, split(total)))
                self.assertLessEqual(abs(repaired - total), energy_tolerance(repaired))

    def test_the_live_short_and_matching_documents_are_left_alone(self):
        # 7237/10 and 13978/9447 are interval-short: wh is the better figure.
        for wh, total in [(7237, 10), (13978, 9447)]:
            with self.subTest(wh=wh):
                decision = classify_session(session(wh, split(total)))
                self.assertEqual(decision.classification, INTERVALS_SHORT)
                self.assertIsNone(decision.repaired_wh)


class RepairBoundaries(unittest.TestCase):
    """The tolerance band and its exact edges."""

    def test_a_sum_above_wh_within_the_band_reconciles(self):
        # 250 Wh floor: 1000 + 250 is still inside, not a repair.
        self.assertEqual(
            classify_session(session(1000, split(1250))).classification, RECONCILE
        )

    def test_a_sum_just_past_the_band_repairs(self):
        self.assertEqual(
            classify_session(session(1000, split(1250.01))).classification, REPAIR
        )

    def test_the_two_percent_branch_scales_with_the_session(self):
        # wh 30000: 2% (600) overtakes the 250 Wh floor.
        self.assertEqual(energy_tolerance(30000), 600.0)
        self.assertEqual(
            classify_session(session(30000, split(30600))).classification, RECONCILE
        )
        self.assertEqual(
            classify_session(session(30000, split(30601))).classification, REPAIR
        )

    def test_the_floor_governs_small_sessions(self):
        self.assertEqual(energy_tolerance(0), 250.0)
        self.assertEqual(energy_tolerance(10000), 250.0)

    def test_a_zero_wh_with_a_complete_list_repairs(self):
        # wh 0 is a finite number >= 0: the aggregate undercounts a list that
        # alone exceeds the 250 Wh floor.
        self.assertEqual(
            classify_session(session(0, split(300))).classification, REPAIR
        )
        self.assertEqual(repair_wh(session(0, split(300))), 300.0)

    def test_a_zero_wh_with_a_tiny_list_reconciles(self):
        self.assertEqual(
            classify_session(session(0, split(200))).classification, RECONCILE
        )

    def test_an_equal_sum_reconciles(self):
        self.assertEqual(
            classify_session(session(15956, split(15956))).classification, RECONCILE
        )

    def test_a_short_sum_below_wh_within_the_band_reconciles(self):
        self.assertEqual(
            classify_session(session(1000, split(800))).classification, RECONCILE
        )

    def test_a_sum_far_below_wh_is_intervals_short(self):
        self.assertEqual(
            classify_session(session(1000, split(100))).classification, INTERVALS_SHORT
        )

    def test_a_reconciling_decision_carries_both_figures_and_no_repair(self):
        decision = classify_session(session(1000, split(1000)))
        self.assertIsNone(decision.repaired_wh)
        self.assertEqual(decision.wh, 1000.0)
        self.assertEqual(decision.interval_sum, 1000.0)


class IntervalUsability(unittest.TestCase):
    """One unusable entry makes the whole list untrustworthy."""

    def test_every_criterion_failure_is_unusable(self):
        span = timedelta(minutes=30)
        cases = {
            "zero wh": {"started_at": START, "ended_at": START + span, "wh": 0},
            "negative wh": {"started_at": START, "ended_at": START + span, "wh": -5},
            "missing wh": {"started_at": START, "ended_at": START + span},
            "string wh": {"started_at": START, "ended_at": START + span, "wh": "300"},
            "nan wh": {"started_at": START, "ended_at": START + span, "wh": math.nan},
            "inf wh": {"started_at": START, "ended_at": START + span, "wh": math.inf},
            "bool wh": {"started_at": START, "ended_at": START + span, "wh": True},
            "missing start": {"ended_at": START + span, "wh": 300},
            "missing end": {"started_at": START, "wh": 300},
            "string start": {
                "started_at": "2026-11-01",
                "ended_at": START + span,
                "wh": 300,
            },
            "equal endpoints": {"started_at": START, "ended_at": START, "wh": 300},
            "inverted span": {"started_at": START + span, "ended_at": START, "wh": 300},
        }
        for name, entry in cases.items():
            with self.subTest(case=name):
                self.assertFalse(usable_interval(entry))
                self.assertEqual(
                    classify_session(session(1000, [entry])).classification,
                    UNUSABLE_INTERVALS,
                )

    def test_a_non_dict_entry_is_unusable(self):
        for entry in [None, 42, "interval", [START, START, 300]]:
            with self.subTest(entry=entry):
                self.assertFalse(usable_interval(entry))

    def test_one_unusable_entry_disqualifies_the_whole_list(self):
        # A repair must never rest on a list with a corrupt member: the sum
        # of the survivors is not known to be energy-complete.
        intervals = [
            interval(40000),
            {"started_at": START, "ended_at": START, "wh": 8000},
        ]
        decision = classify_session(session(15956, intervals))
        self.assertEqual(decision.classification, UNUSABLE_INTERVALS)
        self.assertIsNone(decision.repaired_wh)

    def test_epoch_millisecond_endpoints_are_parseable(self):
        entry = {
            "started_at": 1_789_000_000_000,
            "ended_at": 1_789_001_800_000,
            "wh": 300,
        }
        self.assertTrue(usable_interval(entry))
        # wh 10 + the 250 Wh floor is 260: a 300 Wh list exceeds it.
        self.assertEqual(classify_session(session(10, [entry])).classification, REPAIR)

    def test_equal_epoch_millisecond_endpoints_are_unusable(self):
        entry = {
            "started_at": 1_789_000_000_000,
            "ended_at": 1_789_000_000_000,
            "wh": 300,
        }
        self.assertFalse(usable_interval(entry))

    def test_a_usable_interval(self):
        self.assertTrue(usable_interval(interval(0.5, minutes=1)))


class DocumentShape(unittest.TestCase):
    """Everything that is not a repairable undercount, by document shape."""

    def test_missing_intervals(self):
        self.assertEqual(classify_session({"wh": 15956}).classification, NO_INTERVALS)

    def test_empty_interval_list(self):
        self.assertEqual(
            classify_session(session(15956, [])).classification, NO_INTERVALS
        )

    def test_null_intervals(self):
        self.assertEqual(
            classify_session({"wh": 15956, "intervals": None}).classification,
            NO_INTERVALS,
        )

    def test_non_list_intervals(self):
        self.assertEqual(
            classify_session({"wh": 15956, "intervals": "many"}).classification,
            NO_INTERVALS,
        )

    def test_a_non_dict_document(self):
        self.assertEqual(classify_session(None).classification, NO_INTERVALS)
        self.assertEqual(classify_session("sessions/1").classification, NO_INTERVALS)

    def test_bad_wh_beside_good_intervals(self):
        # An unusable aggregate cannot reconcile anything (the web guard
        # agrees) and must not be repaired from a list nothing can check.
        for wh in [None, "15956", -1, math.inf, math.nan, True]:
            with self.subTest(wh=wh):
                decision = classify_session(session(wh, split(48038)))
                self.assertEqual(decision.classification, BAD_WH)
                self.assertIsNone(decision.repaired_wh)
                self.assertEqual(decision.interval_sum, 48038.0)

    def test_no_intervals_beside_bad_wh_still_reports_no_intervals(self):
        self.assertEqual(classify_session({"wh": None}).classification, NO_INTERVALS)

    def test_a_negative_wh_with_unusable_intervals_reports_the_intervals(self):
        decision = classify_session(session(-1, [{"wh": 0}]))
        self.assertEqual(decision.classification, UNUSABLE_INTERVALS)

    def test_an_int_wh_is_read_as_a_float(self):
        decision = classify_session(session(15956, split(48038)))
        self.assertIsInstance(decision.wh, float)
        self.assertIsInstance(decision.repaired_wh, float)


class OpenDocumentRefusal(unittest.TestCase):
    """The legacy and named Wh-only modes refuse an eligible open record.

    Its figures are a clean stop's as-of-now state and its interval list grows
    in place, so even a shape that would otherwise be an exact repair target
    must be reported as ``open`` and left alone while the plug-in is live.
    """

    def test_the_legacy_scan_refuses_an_open_document(self):
        document = session(1000.0, split(3000.0))
        document["open"] = True
        for before in (
            None,
            parse_before("2026-11-01T23:00:00Z"),
            parse_before("2026-11-02T23:00:00Z"),
        ):
            with self.subTest(before=before):
                decision = classify_session(document, before)
                self.assertEqual(decision.classification, OPEN)
                self.assertIsNone(decision.repaired_wh)
                self.assertIsNone(repair_wh(document, before))

    def test_the_carried_mode_refuses_an_open_document(self):
        document = {"wh": 14890.8, "intervals": split(12261.16)}
        self.assertEqual(
            classify_carried(document, 14890.8, 2629.64).classification, CARRIED_WRITE
        )
        decision = classify_carried(dict(document, open=True), 14890.8, 2629.64)
        self.assertEqual(decision.classification, OPEN)
        self.assertIsNone(decision.proposed_wh)

    def test_the_epoch_only_mode_refuses_an_open_document(self):
        document = {
            "wh": 15285.94,
            "intervals": [
                interval(887.6863),
                interval(15285.94, start=START + timedelta(hours=1)),
            ],
        }
        self.assertEqual(
            classify_epoch_only(document, 15285.9, 887.686).classification, EPOCH_WRITE
        )
        decision = classify_epoch_only(dict(document, open=True), 15285.9, 887.686)
        self.assertEqual(decision.classification, OPEN)
        self.assertIsNone(decision.proposed_wh)

    def test_the_epoch_suffix_mode_refuses_an_open_document(self):
        document = {
            "wh": 9211.117,
            "intervals": [
                interval(3951.91),
                interval(9210.577, start=START + timedelta(hours=1)),
                interval(0.54, start=START + timedelta(hours=2)),
            ],
        }
        self.assertEqual(
            classify_epoch_suffix(document, 9211.12, 3951.91).classification,
            SUFFIX_WRITE,
        )
        decision = classify_epoch_suffix(dict(document, open=True), 9211.12, 3951.91)
        self.assertEqual(decision.classification, OPEN)
        self.assertIsNone(decision.proposed_wh)
        self.assertEqual(decision.tail, 0)

    def test_the_epoch_partial_mode_refuses_an_open_document(self):
        document = {
            "wh": 16368.62,
            "intervals": [
                interval(828.364),
                interval(16368.62, start=START + timedelta(hours=4)),
            ],
        }
        self.assertEqual(
            classify_epoch_partial(document, 16368.6, 5211.95).classification,
            PARTIAL_WRITE,
        )
        decision = classify_epoch_partial(dict(document, open=True), 16368.6, 5211.95)
        self.assertEqual(decision.classification, OPEN)
        self.assertIsNone(decision.proposed_wh)

    def test_a_closed_document_with_the_same_shape_still_repairs(self):
        document = session(1000.0, split(3000.0))
        self.assertEqual(classify_session(document).classification, REPAIR)


class EraBound(unittest.TestCase):
    """The --before era bound: post-bound documents are never repairs.

    The bound is what keeps the tool off the post-#195 "reset-to-exactly-0"
    resume corner (ARCHITECTURE §4): such a document satisfies every repair
    criterion — its interval list legitimately exceeds wh — and only its
    ended_at era disqualifies it.
    """

    # The default bound: the instant the Pi restarted onto the #195 bridge.
    BEFORE = datetime(2026, 11, 20, 18, 41, 52, tzinfo=timezone.utc)
    BEFORE_MS = BEFORE.timestamp() * 1000.0

    def ended_session(self, ended_at):
        """The 15956-vs-48038 undercount shape, closed at ``ended_at``."""
        return {
            "started_at": datetime(2026, 11, 1, 23, 0, tzinfo=timezone.utc),
            "ended_at": ended_at,
            "wh": 15956,
            "intervals": split(48038),
        }

    def test_a_post_bound_undercount_shape_is_after_bound(self):
        # The finding-1 corner: repair criteria all hold, era does not.
        ended = self.BEFORE + timedelta(seconds=1)
        decision = classify_session(self.ended_session(ended), self.BEFORE_MS)
        self.assertEqual(decision.classification, AFTER_BOUND)
        self.assertIsNone(decision.repaired_wh)
        self.assertEqual(decision.wh, 15956.0)

    def test_a_session_closed_exactly_at_the_bound_is_after_bound(self):
        # Strictly before only: the boundary instant itself is excluded.
        decision = classify_session(self.ended_session(self.BEFORE), self.BEFORE_MS)
        self.assertEqual(decision.classification, AFTER_BOUND)

    def test_a_session_closed_just_before_the_bound_repairs(self):
        # Same-day pre-fix closes before the restart instant stay eligible.
        ended = self.BEFORE - timedelta(seconds=1)
        decision = classify_session(self.ended_session(ended), self.BEFORE_MS)
        self.assertEqual(decision.classification, REPAIR)
        self.assertEqual(decision.repaired_wh, 48038.0)

    def test_a_live_session_without_ended_at_is_after_bound(self):
        decision = classify_session(self.ended_session(None), self.BEFORE_MS)
        self.assertEqual(decision.classification, AFTER_BOUND)
        self.assertIsNone(decision.repaired_wh)

    def test_a_malformed_ended_at_is_after_bound(self):
        document = self.ended_session(self.BEFORE + timedelta(hours=1))
        document["ended_at"] = "2026-11-20T19:00:00Z"
        self.assertEqual(
            classify_session(document, self.BEFORE_MS).classification, AFTER_BOUND
        )

    def test_an_epoch_millisecond_ended_at_honours_the_bound(self):
        after = self.ended_session(
            (self.BEFORE + timedelta(hours=1)).timestamp() * 1000
        )
        self.assertEqual(
            classify_session(after, self.BEFORE_MS).classification, AFTER_BOUND
        )
        before = self.ended_session(
            (self.BEFORE - timedelta(hours=1)).timestamp() * 1000
        )
        self.assertEqual(
            classify_session(before, self.BEFORE_MS).classification, REPAIR
        )

    def test_no_bound_leaves_the_decision_unbounded(self):
        # Direct callers default to the unbounded decision; the bound is an
        # explicit argument, not a hidden global.
        ended = self.BEFORE + timedelta(hours=1)
        self.assertEqual(
            classify_session(self.ended_session(ended)).classification, REPAIR
        )

    def test_the_bound_gates_before_any_interval_analysis(self):
        # A post-bound document is after-bound even when its list is corrupt:
        # the era disqualifies it before the shape is even read.
        document = self.ended_session(self.BEFORE + timedelta(hours=1))
        document["intervals"] = [{"wh": 0}]
        self.assertEqual(
            classify_session(document, self.BEFORE_MS).classification, AFTER_BOUND
        )

    def test_repair_wh_honours_the_bound(self):
        post = self.ended_session(self.BEFORE + timedelta(hours=1))
        pre = self.ended_session(self.BEFORE - timedelta(hours=1))
        self.assertIsNone(repair_wh(post, self.BEFORE_MS))
        self.assertEqual(repair_wh(pre, self.BEFORE_MS), 48038.0)
        self.assertEqual(repair_wh(post), 48038.0)


class BeforeParsing(unittest.TestCase):
    """``parse_before``: ISO-8601 instants to epoch milliseconds."""

    def test_the_deploy_instant_parses(self):
        self.assertEqual(
            parse_before("2026-11-20T18:41:52Z"),
            datetime(2026, 11, 20, 18, 41, 52, tzinfo=timezone.utc).timestamp()
            * 1000.0,
        )

    def test_a_lowercase_z_is_accepted(self):
        self.assertEqual(
            parse_before("2026-11-20T18:41:52z"), parse_before("2026-11-20T18:41:52Z")
        )

    def test_a_naive_timestamp_is_read_as_utc(self):
        self.assertEqual(
            parse_before("2026-11-20T18:41:52"), parse_before("2026-11-20T18:41:52Z")
        )

    def test_an_explicit_offset_is_honoured(self):
        self.assertEqual(
            parse_before("2026-11-20T19:41:52+01:00"),
            parse_before("2026-11-20T18:41:52Z"),
        )

    def test_unparseable_input_is_none(self):
        for value in ["not-a-time", "", "   ", "2026-13-45T99:00:00Z", None, 42]:
            with self.subTest(value=value):
                self.assertIsNone(parse_before(value))


class RepairContract(unittest.TestCase):
    """``repair_wh`` is the one-call write guard the CLI uses."""

    def test_returns_the_float_sum_for_a_repairable_document(self):
        self.assertEqual(repair_wh(session(15956, split(48038))), 48038.0)

    def test_returns_none_for_every_left_alone_shape(self):
        for document in [
            session(1000, split(1000)),  # reconcile
            session(7237, split(10)),  # intervals-short
            {"wh": 15956},  # no intervals
            session(1000, [{"wh": 0}]),  # unusable intervals
            session(None, split(48038)),  # bad wh
        ]:
            with self.subTest(document=document):
                self.assertIsNone(repair_wh(document))


class CarriedRecords(unittest.TestCase):
    """The seven over-counted records (#229, DoD 2).

    Each recorded ``wh`` carries the previous session's energy because the
    charger never cleared its counter; the repair writes the record's own
    energy = the journal's recorded ``wh`` (the *original*) minus the previous
    record's closing ``wh`` (the *baseline*). The figures are the evidenced
    ones: the journal's ``session recorded: <id> (<wh:g> Wh)`` lines.
    """

    RECORDS = [
        ("1793445062", 12197.2, 12194.7, 2.5),
        ("1793541882", 7237.31, 7226.82, 10.49),
        ("1795281665", 14890.8, 2629.64, 12261.16),
        ("1795341292", 14893.5, 14890.8, 2.7),
        ("1795443319", 7323.35, 7320.45, 2.9),
        ("1795512899", 11390.1, 11143.5, 246.6),
        ("1795687051", 15923.2, 15285.9, 637.3),
    ]

    def test_a_matching_original_proposes_original_minus_baseline(self):
        for doc_id, original, baseline, own in self.RECORDS:
            with self.subTest(session=doc_id):
                decision = classify_carried(
                    {"wh": original, "intervals": split(own)}, original, baseline
                )
                self.assertEqual(decision.classification, CARRIED_WRITE)
                self.assertAlmostEqual(decision.proposed_wh, own, places=6)
                self.assertEqual(decision.stored_wh, original)
                self.assertEqual(decision.original, original)
                self.assertEqual(decision.baseline, baseline)

    def test_a_corrected_document_is_skipped(self):
        for doc_id, original, baseline, _own in self.RECORDS:
            with self.subTest(session=doc_id):
                corrected = original - baseline
                decision = classify_carried({"wh": corrected}, original, baseline)
                self.assertEqual(decision.classification, CARRIED_CORRECTED)
                self.assertIsNone(decision.proposed_wh)

    def test_a_corrected_wh_still_above_its_baseline_is_skipped(self):
        # The trap: 1795281665 corrects to ~12261 Wh, far above its ~2630 Wh
        # baseline, so a `wh <= baseline` idempotency test would subtract
        # again. Only the original-value match makes the rerun a no-op.
        original, baseline = 14890.8, 2629.64
        corrected = original - baseline
        self.assertGreater(corrected, baseline)
        for stored in (corrected, 12261.16):
            with self.subTest(stored=stored):
                decision = classify_carried({"wh": stored}, original, baseline)
                self.assertEqual(decision.classification, CARRIED_CORRECTED)
                self.assertIsNone(decision.proposed_wh)

    def test_a_changed_document_is_skipped(self):
        for stored in (14000.0, 14890.0, 14891.0, 0.0, 2629.64):
            with self.subTest(stored=stored):
                decision = classify_carried({"wh": stored}, 14890.8, 2629.64)
                self.assertEqual(decision.classification, CARRIED_CHANGED)
                self.assertIsNone(decision.proposed_wh)
                self.assertEqual(decision.stored_wh, stored)

    def test_a_g_equal_but_not_byte_equal_original_matches(self):
        # The journal logs %g (six significant digits), so a stored float
        # carrying binary noise is the same evidence as the logged figure.
        decision = classify_carried({"wh": 14890.800000000001}, 14890.8, 2629.64)
        self.assertEqual(decision.classification, CARRIED_WRITE)
        self.assertAlmostEqual(decision.proposed_wh, 12261.16, places=6)
        # An int aggregate is the same figure as its float rendering.
        decision = classify_carried({"wh": 7320}, 7320.0, 7000.0)
        self.assertEqual(decision.classification, CARRIED_WRITE)

    def test_the_comparison_is_the_journals_own_precision(self):
        self.assertTrue(same_at_journal_precision(14890.800000000001, 14890.8))
        self.assertFalse(same_at_journal_precision(14891.0, 14890.8))
        self.assertFalse(same_at_journal_precision(None, 14890.8))
        self.assertFalse(same_at_journal_precision("14890.8", 14890.8))
        self.assertFalse(same_at_journal_precision(math.inf, math.inf))

    def test_the_interval_sum_is_a_cross_check_only(self):
        # 1795281665's intervals sum to ~5.3 kWh — a bridge restart and a
        # charger outage left ~6.9 kWh unticked — so the aggregate, not the
        # list, is the figure to write.
        decision = classify_carried(
            {"wh": 14890.8, "intervals": split(5300)}, 14890.8, 2629.64
        )
        self.assertEqual(decision.interval_sum, 5300.0)
        self.assertAlmostEqual(decision.proposed_wh, 12261.16, places=6)

    def test_an_unusable_interval_list_reports_no_sum(self):
        for intervals in (None, [], [{"wh": 0}], "many"):
            with self.subTest(intervals=intervals):
                decision = classify_carried(
                    {"wh": 14890.8, "intervals": intervals}, 14890.8, 2629.64
                )
                self.assertIsNone(decision.interval_sum)
                self.assertEqual(decision.classification, CARRIED_WRITE)

    def test_an_unusable_stored_wh_is_changed(self):
        for stored in (None, "14890.8", math.inf, math.nan, True, -1):
            with self.subTest(stored=stored):
                decision = classify_carried({"wh": stored}, 14890.8, 2629.64)
                self.assertEqual(decision.classification, CARRIED_CHANGED)
                self.assertIsNone(decision.proposed_wh)

    def test_a_missing_document_is_missing(self):
        decision = classify_carried(None, 14890.8, 2629.64)
        self.assertEqual(decision.classification, CARRIED_MISSING)
        self.assertIsNone(decision.stored_wh)
        self.assertIsNone(decision.proposed_wh)

    def test_a_non_dict_document_is_changed(self):
        for document in ("sessions/1", [1], 7):
            with self.subTest(document=document):
                self.assertEqual(
                    classify_carried(document, 14890.8, 2629.64).classification,
                    CARRIED_CHANGED,
                )

    def test_the_carried_shapes_stay_out_of_the_legacy_repair(self):
        # The legacy mode's charter is the opposite defect: it files a list
        # short of wh as intervals-short and proposes nothing, whatever the
        # era. That is why the carried records need their own mode.
        for doc_id, original, baseline, own in self.RECORDS:
            with self.subTest(session=doc_id):
                decision = classify_session(session(original, split(own)))
                self.assertEqual(decision.classification, INTERVALS_SHORT)
                self.assertIsNone(decision.repaired_wh)
                self.assertEqual(decision.wh, float(original))


class CarriedTargetParsing(unittest.TestCase):
    """``--carried ID=ORIGINAL/BASELINE``: one target, comma lists, repeats."""

    def test_one_target_parses_its_three_figures(self):
        (target,) = parse_carried_targets(["1795512899=11390.1/11143.5"])
        self.assertEqual(target.session_id, "1795512899")
        self.assertEqual(target.original, 11390.1)
        self.assertEqual(target.baseline, 11143.5)

    def test_the_documented_invocation_parses_to_the_seven_targets(self):
        # The table the operator pastes is one comma-separated argument.
        text = ",".join(
            f"{doc_id}={original}/{baseline}"
            for doc_id, original, baseline, _own in CarriedRecords.RECORDS
        )
        targets = parse_carried_targets([text])
        self.assertEqual(
            [target.session_id for target in targets],
            [record[0] for record in CarriedRecords.RECORDS],
        )
        self.assertEqual(
            [target.original for target in targets],
            [record[1] for record in CarriedRecords.RECORDS],
        )
        self.assertEqual(
            [target.baseline for target in targets],
            [record[2] for record in CarriedRecords.RECORDS],
        )

    def test_a_comma_list_and_repeated_flags_both_work(self):
        targets = parse_carried_targets(
            [
                "1793445062=12197.2/12194.7, 1793541882=7237.31/7226.82",
                "1795512899=11390.1/11143.5",
            ]
        )
        self.assertEqual(
            [target.session_id for target in targets],
            ["1793445062", "1793541882", "1795512899"],
        )

    def test_surrounding_whitespace_is_stripped_from_all_three_parts(self):
        # The figures already tolerated it ("5=100 / 50"); the id did not, so
        # "5 = 100/5" parsed an id of "5 " that never matched a stored "5".
        for item in ("5 = 100/5", "5\t=100/5", " 5 = 100 / 5 "):
            with self.subTest(item=item):
                (target,) = parse_carried_targets([item])
                self.assertEqual(target.session_id, "5")
                self.assertEqual(target.original, 100.0)
                self.assertEqual(target.baseline, 5.0)

    def test_an_id_with_inner_whitespace_or_a_slash_is_rejected(self):
        for item in ("5 4=100/5", "a/b=100/5"):
            with self.subTest(item=item):
                with self.assertRaises(ValueError) as raised:
                    parse_carried_targets([item])
                self.assertIn("session id must not contain", str(raised.exception))
                self.assertIn(item, str(raised.exception))

    def test_spaced_spellings_of_one_id_are_still_a_duplicate(self):
        # "5=100/5, 5 = 200/5" slipped past the duplicate check as '5' and
        # '5 ', naming one session twice.
        with self.assertRaises(ValueError) as raised:
            parse_carried_targets(["5=100/5, 5 = 200/5"])
        self.assertIn("duplicate target for session 5", str(raised.exception))

    def test_no_targets_is_an_empty_list(self):
        self.assertEqual(parse_carried_targets([]), [])

    def test_malformed_targets_are_rejected_with_the_item_named(self):
        cases = {
            "1795512899": "expected ID=ORIGINAL/BASELINE",
            "1795512899=": "expected ID=ORIGINAL/BASELINE",
            "=11390.1/11143.5": "expected ID=ORIGINAL/BASELINE",
            "1795512899=11390.1": "expected ID=ORIGINAL/BASELINE",
            "1795512899=11390.1/": "must be numbers",
            "1795512899=11390.1/11143.5/1": "expected ID=ORIGINAL/BASELINE",
            "1795512899=abc/11143.5": "must be numbers",
            "1795512899=11390.1/abc": "must be numbers",
            "1795512899=nan/11143.5": "must be finite",
            "1795512899=inf/11143.5": "must be finite",
            "1795512899=11390.1/0": "positive and below the original",
            "1795512899=11390.1/11390.1": "positive and below the original",
            "1795512899=11390.1/12000": "positive and below the original",
        }
        for item, message in cases.items():
            with self.subTest(item=item):
                with self.assertRaises(ValueError) as raised:
                    parse_carried_targets([item])
                self.assertIn(message, str(raised.exception))
                self.assertIn(item, str(raised.exception))

    def test_an_empty_item_is_rejected(self):
        for value in ("", " ", "1795512899=11390.1/11143.5,"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as raised:
                    parse_carried_targets([value])
                self.assertIn("empty target", str(raised.exception))

    def test_the_same_session_named_twice_is_rejected(self):
        with self.assertRaises(ValueError) as raised:
            parse_carried_targets(
                [
                    "1795512899=11390.1/11143.5",
                    "1795512899=11390.1/11000",
                ]
            )
        self.assertIn("duplicate target for session 1795512899", str(raised.exception))


# The live #242 record: sessions/1795538823, closed 2026-11-26T09:07:07.542194Z
# with a counter cleared in the idle gap between its two blocks (the first
# closed 24 Nov 17:16:03Z, the second opened 26 Nov 00:50:14Z). Its stored
# ``wh`` is only the later block's cumulative; the earlier 887.6863 Wh epoch
# sits in the interval list alone, so the record's own energy is the list's
# exact sum.
EPOCH_START = datetime(2026, 11, 24, 16, 47, 3, 236642, tzinfo=timezone.utc)
EPOCH_FIRST_START = datetime(2026, 11, 24, 16, 47, 2, 100000, tzinfo=timezone.utc)
EPOCH_FIRST_END = datetime(2026, 11, 24, 17, 16, 3, 236000, tzinfo=timezone.utc)
EPOCH_SECOND_START = datetime(2026, 11, 26, 0, 50, 14, 7000, tzinfo=timezone.utc)
EPOCH_END = datetime(2026, 11, 26, 9, 7, 7, 542194, tzinfo=timezone.utc)
EPOCH_ORIGINAL = 15285.9
EPOCH_PRIOR = 887.686
EPOCH_SUM = 887.6863 + 15285.94


def epoch_interval(wh, started_at, ended_at):
    return {"started_at": started_at, "ended_at": ended_at, "wh": wh}


def epoch_only_intervals():
    """The live list: the earlier epoch, then the later epoch's cumulative."""
    return [
        epoch_interval(887.6863, EPOCH_FIRST_START, EPOCH_FIRST_END),
        epoch_interval(15285.94, EPOCH_SECOND_START, EPOCH_END),
    ]


def epoch_only_session(wh=15285.94, intervals=None):
    """The live #242 document shape: wh is the later epoch alone."""
    return {
        "started_at": EPOCH_START,
        "ended_at": EPOCH_END,
        "wh": wh,
        "elapsed": 29809,
        "intervals": epoch_only_intervals() if intervals is None else intervals,
    }


class EpochOnlyRepair(unittest.TestCase):
    """The epoch-only under-count (#242): sessions/1795538823.

    The stored ``wh`` is only the later block's cumulative — the later
    interval's figure — while the interval list still holds the earlier epoch.
    The journal shows the later block opening on a cleared counter
    (``baseline 0 Wh``), which leaves exactly this shape; a bridge boot in the
    idle gap is one known reproducer, not a journalled event for this record,
    and the journal leaves same plug-in versus an unobserved replug open. The
    record's own energy is the list's exact sum, and the journal ties the
    repair to it: the recorded ``wh`` is the later epoch's figure (ORIGINAL)
    and the earlier intervals sum to the earlier epoch's (PRIOR).
    """

    def test_the_live_242_document_proposes_its_interval_sum(self):
        decision = classify_epoch_only(
            epoch_only_session(), EPOCH_ORIGINAL, EPOCH_PRIOR
        )
        self.assertEqual(decision.classification, EPOCH_WRITE)
        self.assertAlmostEqual(decision.proposed_wh, EPOCH_SUM, places=6)
        self.assertEqual(decision.stored_wh, 15285.94)
        self.assertAlmostEqual(decision.interval_sum, EPOCH_SUM, places=6)
        self.assertEqual(decision.original, EPOCH_ORIGINAL)
        self.assertEqual(decision.prior, EPOCH_PRIOR)

    def test_a_rerun_on_the_corrected_document_proposes_nothing(self):
        decision = classify_epoch_only(
            epoch_only_session(wh=EPOCH_SUM), EPOCH_ORIGINAL, EPOCH_PRIOR
        )
        self.assertEqual(decision.classification, EPOCH_CORRECTED)
        self.assertIsNone(decision.proposed_wh)
        self.assertAlmostEqual(decision.interval_sum, EPOCH_SUM, places=6)

    def test_the_corrected_figure_matches_at_journal_precision(self):
        # A stored float carrying binary noise is the same evidence as the
        # exact sum, the way the carried mode reads the journal's %g.
        decision = classify_epoch_only(
            epoch_only_session(wh=16173.626300000001), EPOCH_ORIGINAL, EPOCH_PRIOR
        )
        self.assertEqual(decision.classification, EPOCH_CORRECTED)

    def test_a_changed_stored_figure_is_reported_and_not_written(self):
        for stored in (15000.0, 15285.0, 16173.0, 0.0):
            with self.subTest(stored=stored):
                decision = classify_epoch_only(
                    epoch_only_session(wh=stored), EPOCH_ORIGINAL, EPOCH_PRIOR
                )
                self.assertEqual(decision.classification, EPOCH_CHANGED)
                self.assertIsNone(decision.proposed_wh)
                self.assertEqual(decision.stored_wh, stored)

    def test_an_unusable_stored_wh_is_changed(self):
        for stored in (None, "15285.9", math.inf, math.nan, True, -1):
            with self.subTest(stored=stored):
                decision = classify_epoch_only(
                    epoch_only_session(wh=stored), EPOCH_ORIGINAL, EPOCH_PRIOR
                )
                self.assertEqual(decision.classification, EPOCH_CHANGED)
                self.assertIsNone(decision.proposed_wh)

    def test_a_missing_document_is_missing(self):
        decision = classify_epoch_only(None, EPOCH_ORIGINAL, EPOCH_PRIOR)
        self.assertEqual(decision.classification, EPOCH_MISSING)
        self.assertIsNone(decision.stored_wh)
        self.assertIsNone(decision.proposed_wh)

    def test_a_non_dict_document_is_changed(self):
        for document in ("sessions/1795538823", [1], 7):
            with self.subTest(document=document):
                self.assertEqual(
                    classify_epoch_only(
                        document, EPOCH_ORIGINAL, EPOCH_PRIOR
                    ).classification,
                    EPOCH_CHANGED,
                )

    def test_an_integer_original_matches_its_float_rendering(self):
        intervals = [
            epoch_interval(500.0, EPOCH_START, EPOCH_START + timedelta(hours=1)),
            epoch_interval(6000, EPOCH_START + timedelta(hours=1), EPOCH_END),
        ]
        decision = classify_epoch_only(epoch_only_session(6000, intervals), 6000, 500)
        self.assertEqual(decision.classification, EPOCH_WRITE)
        self.assertEqual(decision.proposed_wh, 6500.0)

    def test_the_owner_scan_matches_at_journal_precision(self):
        # The scan's stored/last comparison uses the classifier's %g
        # comparison, not an absolute epsilon. The live last interval 15285.94
        # and a stored 15285.93 render as the same journal figure and the
        # document is a write, but |15285.94 - 15285.93| = 0.01 sits far beyond
        # 1e-6, so the old scan omitted the row entirely.
        self.assertTrue(same_at_journal_precision(15285.94, 15285.93))
        self.assertGreater(abs(15285.94 - 15285.93), 1e-6)
        self.assertTrue(epoch_candidate(epoch_only_session(wh=15285.93)))
        decision = classify_epoch_only(
            epoch_only_session(wh=15285.93), EPOCH_ORIGINAL, EPOCH_PRIOR
        )
        self.assertEqual(decision.classification, EPOCH_WRITE)


class EpochOnlyShapeRefusals(unittest.TestCase):
    """Everything that is not the evidenced epoch-only shape."""

    def assert_not_epoch_only(
        self, document, original=EPOCH_ORIGINAL, prior=EPOCH_PRIOR
    ):
        decision = classify_epoch_only(document, original, prior)
        self.assertEqual(decision.classification, EPOCH_NOT_EPOCH_ONLY)
        self.assertIsNone(decision.proposed_wh)

    def test_one_interval_is_refused(self):
        document = epoch_only_session()
        document["intervals"] = [epoch_interval(16000.0, EPOCH_START, EPOCH_END)]
        self.assert_not_epoch_only(document)

    def test_no_intervals_is_refused(self):
        for intervals in (None, [], "many"):
            with self.subTest(intervals=intervals):
                document = epoch_only_session()
                document["intervals"] = intervals
                self.assert_not_epoch_only(document)

    def test_a_last_interval_that_is_not_the_original_is_refused(self):
        intervals = epoch_only_intervals()
        intervals[-1]["wh"] = 15285.0
        self.assert_not_epoch_only(epoch_only_session(intervals=intervals))

    def test_an_earlier_sum_that_is_not_the_prior_is_refused(self):
        intervals = epoch_only_intervals()
        intervals[0]["wh"] = 900.0
        self.assert_not_epoch_only(epoch_only_session(intervals=intervals))

    def test_a_split_earlier_epoch_summing_to_the_prior_is_accepted(self):
        split_at = EPOCH_START + timedelta(hours=6)
        intervals = [
            epoch_interval(400.0, EPOCH_START, split_at),
            epoch_interval(487.6863, split_at, split_at + timedelta(hours=6)),
            epoch_interval(15285.94, split_at + timedelta(hours=6), EPOCH_END),
        ]
        decision = classify_epoch_only(
            epoch_only_session(intervals=intervals), EPOCH_ORIGINAL, EPOCH_PRIOR
        )
        self.assertEqual(decision.classification, EPOCH_WRITE)

    def test_an_unusable_entry_is_refused(self):
        intervals = epoch_only_intervals()
        intervals[0]["wh"] = 0
        self.assert_not_epoch_only(epoch_only_session(intervals=intervals))

    def test_overlapping_intervals_are_refused(self):
        # The earlier epoch's last entry reaching into the later one is not
        # two blocks: the same energy would be counted twice.
        split_at = EPOCH_START + timedelta(hours=12)
        intervals = [
            epoch_interval(887.6863, EPOCH_START, split_at + timedelta(hours=1)),
            epoch_interval(15285.94, split_at, EPOCH_END),
        ]
        self.assert_not_epoch_only(epoch_only_session(intervals=intervals))

    def test_a_sum_inside_the_web_band_is_refused(self):
        # Within max(250 Wh, 2%) the web already prices the list, so the
        # document is not the epoch-only under-count (the legacy mode files
        # it reconcile); nothing is written.
        intervals = epoch_only_intervals()
        intervals[0]["wh"] = 120.0
        self.assert_not_epoch_only(
            epoch_only_session(intervals=intervals), EPOCH_ORIGINAL, 120.0
        )

    def test_a_sum_inside_the_stored_figures_band_is_refused(self):
        # The band is computed from the stored aggregate, the way web/js/cost.js
        # does — not from the journal-rounded ORIGINAL. Stored 15285.94 has the
        # same %g rendering as ORIGINAL 15285.9, but its band is 305.7188 Wh
        # and this list exceeds it by exactly 305.70: inside the band, so the
        # web already prices the list and no write is owed.
        intervals = [
            epoch_interval(305.7, EPOCH_FIRST_START, EPOCH_FIRST_END),
            epoch_interval(15285.94, EPOCH_SECOND_START, EPOCH_END),
        ]
        decision = classify_epoch_only(
            epoch_only_session(intervals=intervals), 15285.9, 305.7
        )
        self.assertEqual(decision.classification, EPOCH_NOT_EPOCH_ONLY)
        self.assertIsNone(decision.proposed_wh)

    def test_the_stored_figure_sets_the_band(self):
        # One constant list, two stored figures either side of the cutoff:
        # stored 15285.94 leaves an excess of 305.70, inside its 305.7188 band
        # (refused); stored 15285.92 makes the same list's excess 305.72,
        # outside its 305.7184 band (write). The superseded ORIGINAL basis
        # measured 305.74 against 305.718 and admitted both.
        intervals = [
            epoch_interval(305.7, EPOCH_FIRST_START, EPOCH_FIRST_END),
            epoch_interval(15285.94, EPOCH_SECOND_START, EPOCH_END),
        ]
        refused = classify_epoch_only(
            epoch_only_session(wh=15285.94, intervals=intervals), 15285.9, 305.7
        )
        permitted = classify_epoch_only(
            epoch_only_session(wh=15285.92, intervals=intervals), 15285.9, 305.7
        )
        self.assertEqual(refused.classification, EPOCH_NOT_EPOCH_ONLY)
        self.assertEqual(permitted.classification, EPOCH_WRITE)

    def test_the_shape_is_judged_before_a_changed_stored_figure(self):
        # Precedence: a document that is not the shape is reported as such,
        # even when its stored wh has changed too.
        intervals = [epoch_interval(15285.94, EPOCH_START, EPOCH_END)]
        decision = classify_epoch_only(
            epoch_only_session(wh=15000.0, intervals=intervals),
            EPOCH_ORIGINAL,
            EPOCH_PRIOR,
        )
        self.assertEqual(decision.classification, EPOCH_NOT_EPOCH_ONLY)

    def test_the_carried_classifier_does_not_distinguish_these_shapes(self):
        # Mode choice is the operator's, not the document's. The carried
        # classifier only checks wh against the journal figure, so it happily
        # proposes a subtractive write (14398.214 here) for this same
        # epoch-only record — the numbers alone do not prove which defect it is.
        # The epoch-only mode's interval evidence is what distinguishes them.
        decision = classify_carried(epoch_only_session(), EPOCH_ORIGINAL, EPOCH_PRIOR)
        self.assertEqual(decision.classification, CARRIED_WRITE)
        self.assertAlmostEqual(
            decision.proposed_wh, EPOCH_ORIGINAL - EPOCH_PRIOR, places=6
        )


class EpochScanCandidate(unittest.TestCase):
    """The owner scan's discovery predicate (``epoch_candidate``)."""

    def test_the_live_shape_is_a_candidate(self):
        self.assertTrue(epoch_candidate(epoch_only_session()))

    def test_a_single_interval_is_not_a_candidate(self):
        document = epoch_only_session()
        document["intervals"] = document["intervals"][-1:]
        self.assertFalse(epoch_candidate(document))

    def test_a_list_inside_the_stored_band_is_not_a_candidate(self):
        intervals = [
            epoch_interval(120.0, EPOCH_FIRST_START, EPOCH_FIRST_END),
            epoch_interval(15285.94, EPOCH_SECOND_START, EPOCH_END),
        ]
        self.assertFalse(epoch_candidate(epoch_only_session(intervals=intervals)))

    def test_a_stored_figure_that_does_not_match_the_last_interval_is_out(self):
        intervals = [
            epoch_interval(305.7, EPOCH_FIRST_START, EPOCH_FIRST_END),
            epoch_interval(15285.94, EPOCH_SECOND_START, EPOCH_END),
        ]
        self.assertFalse(
            epoch_candidate(epoch_only_session(wh=14000.0, intervals=intervals))
        )


# The live #255 record: sessions/1795978254, closed 2026-11-30T23:59:59Z. A
# counter cleared in the 29 Nov idle gap and its post-clear epoch then continued
# across a pause on the *carried* counter, so it was observed as two blocks
# (iv2 9210.577, iv3 0.54) that each closed on the carried cumulative — the
# journal's 9210.58, then 9211.12. The earlier epoch is iv1 alone and closed at
# the journal's 3951.91, so the boundary is iv1 │ iv2 and the record's own
# energy is the whole list's sum.
SUFFIX_START = datetime(2026, 11, 29, 18, 50, 54, 675000, tzinfo=timezone.utc)
SUFFIX_FIRST_START = datetime(2026, 11, 29, 18, 50, 51, tzinfo=timezone.utc)
SUFFIX_FIRST_END = datetime(2026, 11, 29, 20, 59, 16, tzinfo=timezone.utc)
SUFFIX_SECOND_START = datetime(2026, 11, 30, 14, 22, 27, tzinfo=timezone.utc)
SUFFIX_SECOND_END = datetime(2026, 11, 30, 19, 25, 4, tzinfo=timezone.utc)
SUFFIX_TAIL_START = datetime(2026, 11, 30, 23, 59, 48, tzinfo=timezone.utc)
SUFFIX_END = datetime(2026, 11, 30, 23, 59, 59, 270000, tzinfo=timezone.utc)
SUFFIX_ORIGINAL = 9211.12
SUFFIX_PRIOR = 3951.91
SUFFIX_SUM = 3951.91 + 9210.577 + 0.54


def suffix_intervals():
    """The live list: the earlier epoch, then the post-clear epoch's two blocks."""
    return [
        epoch_interval(3951.91, SUFFIX_FIRST_START, SUFFIX_FIRST_END),
        epoch_interval(9210.577, SUFFIX_SECOND_START, SUFFIX_SECOND_END),
        epoch_interval(0.54, SUFFIX_TAIL_START, SUFFIX_END),
    ]


def suffix_session(wh=9211.117, intervals=None):
    """The live #255 document shape: wh is the post-clear epoch's cumulative."""
    return {
        "started_at": SUFFIX_START,
        "ended_at": SUFFIX_END,
        "wh": wh,
        "elapsed": 18162,
        "intervals": suffix_intervals() if intervals is None else intervals,
    }


class EpochSuffixRepair(unittest.TestCase):
    """The split post-clear epoch (#255): sessions/1795978254.

    The counter cleared in the idle gap and the post-clear epoch then continued
    across a pause on the *carried* counter, so it was observed as two blocks
    (the tail), 9210.577 then 0.54, that closed once per block on the carried
    cumulative and sum to the journal's 9211.12. The earlier epoch closed at
    the journal's 3951.91 and is the document's iv1 alone, so the boundary is
    iv1 │ iv2. The stored ``wh`` is the post-clear epoch's closing cumulative,
    exactly the tail's sum; the record's own energy is the whole list's exact
    sum.
    """

    def test_the_live_255_document_proposes_its_interval_sum(self):
        decision = classify_epoch_suffix(
            suffix_session(), SUFFIX_ORIGINAL, SUFFIX_PRIOR
        )
        self.assertEqual(decision.classification, SUFFIX_WRITE)
        self.assertAlmostEqual(decision.proposed_wh, SUFFIX_SUM, places=6)
        self.assertEqual(decision.stored_wh, 9211.117)
        self.assertAlmostEqual(decision.interval_sum, SUFFIX_SUM, places=6)
        self.assertEqual(decision.original, SUFFIX_ORIGINAL)
        self.assertEqual(decision.prior, SUFFIX_PRIOR)
        self.assertEqual(decision.tail, 2)
        self.assertEqual(decision.tail_from, SUFFIX_SECOND_START)

    def test_a_rerun_on_the_corrected_document_proposes_nothing(self):
        decision = classify_epoch_suffix(
            suffix_session(wh=SUFFIX_SUM), SUFFIX_ORIGINAL, SUFFIX_PRIOR
        )
        self.assertEqual(decision.classification, SUFFIX_CORRECTED)
        self.assertIsNone(decision.proposed_wh)

    def test_the_corrected_figure_matches_at_journal_precision(self):
        # A stored float carrying binary noise is the same evidence as the
        # exact sum, the way the carried mode reads the journal's %g.
        decision = classify_epoch_suffix(
            suffix_session(wh=13163.027000000001), SUFFIX_ORIGINAL, SUFFIX_PRIOR
        )
        self.assertEqual(decision.classification, SUFFIX_CORRECTED)

    def test_a_changed_stored_figure_is_reported_and_not_written(self):
        for stored in (15000.0, 9210.577, 0.54, 0.0):
            with self.subTest(stored=stored):
                decision = classify_epoch_suffix(
                    suffix_session(wh=stored), SUFFIX_ORIGINAL, SUFFIX_PRIOR
                )
                self.assertEqual(decision.classification, SUFFIX_CHANGED)
                self.assertIsNone(decision.proposed_wh)
                self.assertEqual(decision.stored_wh, stored)

    def test_an_unusable_stored_wh_is_changed(self):
        for stored in (None, "9211.12", math.inf, math.nan, True, -1):
            with self.subTest(stored=stored):
                decision = classify_epoch_suffix(
                    suffix_session(wh=stored), SUFFIX_ORIGINAL, SUFFIX_PRIOR
                )
                self.assertEqual(decision.classification, SUFFIX_CHANGED)
                self.assertIsNone(decision.proposed_wh)

    def test_a_missing_document_is_missing(self):
        decision = classify_epoch_suffix(None, SUFFIX_ORIGINAL, SUFFIX_PRIOR)
        self.assertEqual(decision.classification, SUFFIX_MISSING)
        self.assertIsNone(decision.stored_wh)
        self.assertIsNone(decision.proposed_wh)

    def test_a_non_dict_document_is_changed(self):
        for document in ("sessions/1795978254", [1], 7):
            with self.subTest(document=document):
                self.assertEqual(
                    classify_epoch_suffix(
                        document, SUFFIX_ORIGINAL, SUFFIX_PRIOR
                    ).classification,
                    SUFFIX_CHANGED,
                )

    def test_the_tail_is_found_across_interval_counts(self):
        # A four-interval list holds the same evidence in two shapes: the
        # earlier epoch split in two leaves a two-interval tail; the post-clear
        # epoch split at its own pause leaves a three-interval tail. The
        # boundary is fixed by the journal figures, not by N, so both propose
        # the same figure.
        split_prior = SUFFIX_FIRST_START + timedelta(hours=1)
        two_tail = [
            epoch_interval(2000.0, SUFFIX_FIRST_START, split_prior),
            epoch_interval(1951.91, split_prior, SUFFIX_FIRST_END),
            epoch_interval(9210.577, SUFFIX_SECOND_START, SUFFIX_SECOND_END),
            epoch_interval(0.54, SUFFIX_TAIL_START, SUFFIX_END),
        ]
        split_tail = SUFFIX_SECOND_START + timedelta(hours=2)
        three_tail = [
            epoch_interval(3951.91, SUFFIX_FIRST_START, SUFFIX_FIRST_END),
            epoch_interval(9000.577, SUFFIX_SECOND_START, split_tail),
            epoch_interval(210.0, split_tail, SUFFIX_SECOND_END),
            epoch_interval(0.54, SUFFIX_TAIL_START, SUFFIX_END),
        ]
        for intervals, tail in ((two_tail, 2), (three_tail, 3)):
            with self.subTest(tail=tail):
                decision = classify_epoch_suffix(
                    suffix_session(intervals=intervals),
                    SUFFIX_ORIGINAL,
                    SUFFIX_PRIOR,
                )
                self.assertEqual(decision.classification, SUFFIX_WRITE)
                self.assertAlmostEqual(decision.proposed_wh, SUFFIX_SUM, places=6)
                self.assertEqual(decision.tail, tail)
                self.assertEqual(decision.tail_from, SUFFIX_SECOND_START)
                # Every write is discoverable by the owner scan's predicate.
                self.assertTrue(suffix_candidate(suffix_session(intervals=intervals)))

    def test_integer_figures_match_their_float_rendering(self):
        intervals = [
            epoch_interval(3952, SUFFIX_FIRST_START, SUFFIX_FIRST_END),
            epoch_interval(9211, SUFFIX_SECOND_START, SUFFIX_SECOND_END),
            epoch_interval(0.12, SUFFIX_TAIL_START, SUFFIX_END),
        ]
        decision = classify_epoch_suffix(
            suffix_session(9211.12, intervals), 9211.12, 3952
        )
        self.assertEqual(decision.classification, SUFFIX_WRITE)
        self.assertAlmostEqual(decision.proposed_wh, 13163.12, places=6)
        # Integer figures reach the same discovery as their float rendering.
        self.assertTrue(suffix_candidate(suffix_session(9211.12, intervals)))


class EpochSuffixShapeRefusals(unittest.TestCase):
    """Everything that is not the evidenced split post-clear epoch shape."""

    def assert_not_epoch_suffix(
        self, document, original=SUFFIX_ORIGINAL, prior=SUFFIX_PRIOR
    ):
        decision = classify_epoch_suffix(document, original, prior)
        self.assertEqual(decision.classification, SUFFIX_NOT_SHAPE)
        self.assertIsNone(decision.proposed_wh)

    def test_a_below_granularity_interval_makes_the_boundary_ambiguous(self):
        # A 0.001 Wh interval whose own %g rendering disappears: the boundary
        # matches both before and after it, so the journal cannot name it.
        intervals = [
            epoch_interval(SUFFIX_PRIOR, SUFFIX_FIRST_START, SUFFIX_FIRST_END),
            epoch_interval(0.001, SUFFIX_FIRST_END, SUFFIX_SECOND_START),
            epoch_interval(9210.577, SUFFIX_SECOND_START, SUFFIX_SECOND_END),
            epoch_interval(0.54, SUFFIX_TAIL_START, SUFFIX_END),
        ]
        decision = classify_epoch_suffix(
            suffix_session(intervals=intervals), SUFFIX_ORIGINAL, SUFFIX_PRIOR
        )
        self.assertEqual(decision.classification, SUFFIX_AMBIGUOUS)
        self.assertIsNone(decision.proposed_wh)

    def test_a_tail_that_already_reconciles_is_refused(self):
        # The prefix sits inside the web band of the stored figure, so the web
        # prices the list and no write is owed.
        intervals = [
            epoch_interval(10.0, SUFFIX_FIRST_START, SUFFIX_FIRST_END),
            epoch_interval(100.0, SUFFIX_SECOND_START, SUFFIX_SECOND_END),
            epoch_interval(200.0, SUFFIX_TAIL_START, SUFFIX_END),
        ]
        self.assert_not_epoch_suffix(
            suffix_session(wh=300.0, intervals=intervals), 300.0, 10.0
        )

    def test_the_stored_figure_sets_the_band(self):
        # One 251 Wh prefix, two stored figures either side of the band's
        # max(250 Wh, 2%) cutoff at 12500 Wh: stored 12500 leaves a 251 Wh
        # excess outside its 250 Wh band (write); stored 12600 leaves the same
        # excess inside its 252 Wh band (refused).
        permitted_doc = suffix_session(
            wh=12500.0,
            intervals=[
                epoch_interval(251.0, SUFFIX_FIRST_START, SUFFIX_FIRST_END),
                epoch_interval(6000.0, SUFFIX_SECOND_START, SUFFIX_SECOND_END),
                epoch_interval(6500.0, SUFFIX_TAIL_START, SUFFIX_END),
            ],
        )
        refused_doc = suffix_session(
            wh=12600.0,
            intervals=[
                epoch_interval(251.0, SUFFIX_FIRST_START, SUFFIX_FIRST_END),
                epoch_interval(6100.0, SUFFIX_SECOND_START, SUFFIX_SECOND_END),
                epoch_interval(6500.0, SUFFIX_TAIL_START, SUFFIX_END),
            ],
        )
        permitted = classify_epoch_suffix(permitted_doc, 12500.0, 251.0)
        refused = classify_epoch_suffix(refused_doc, 12600.0, 251.0)
        self.assertEqual(permitted.classification, SUFFIX_WRITE)
        self.assertEqual(refused.classification, SUFFIX_NOT_SHAPE)
        # The discovery predicate cuts on the same band as the verdict.
        self.assertTrue(suffix_candidate(permitted_doc))
        self.assertFalse(suffix_candidate(refused_doc))

    def test_a_trailing_interval_outside_the_matched_run_is_refused(self):
        intervals = suffix_intervals()
        intervals.append(
            epoch_interval(5.0, SUFFIX_END, SUFFIX_END + timedelta(minutes=10))
        )
        self.assert_not_epoch_suffix(suffix_session(intervals=intervals))

    def test_an_overlap_inside_the_run_is_refused(self):
        # The tail's last block reaching into the block before it would count
        # the same energy twice.
        intervals = suffix_intervals()
        intervals[2]["started_at"] = SUFFIX_SECOND_END - timedelta(minutes=1)
        self.assert_not_epoch_suffix(suffix_session(intervals=intervals))

    def test_a_run_out_of_start_order_is_refused(self):
        intervals = suffix_intervals()
        intervals[1], intervals[2] = intervals[2], intervals[1]
        self.assert_not_epoch_suffix(suffix_session(intervals=intervals))

    def test_a_one_interval_tail_is_outside_this_mode(self):
        # k = n−1 is the epoch-only shape: the last interval alone is the
        # stored figure and the earlier intervals sum to the prior. That mode
        # owns it; this one refuses rather than duplicate the write. The
        # earlier epoch is split in two blocks so the refusal comes from the
        # k-range's own upper bound, not from the three-interval guard.
        intervals = [
            epoch_interval(2000.0, SUFFIX_FIRST_START, SUFFIX_FIRST_END),
            epoch_interval(1951.91, SUFFIX_FIRST_END, SUFFIX_SECOND_START),
            epoch_interval(SUFFIX_ORIGINAL, SUFFIX_SECOND_START, SUFFIX_END),
        ]
        document = suffix_session(wh=SUFFIX_ORIGINAL, intervals=intervals)
        self.assert_not_epoch_suffix(document)
        self.assertFalse(suffix_candidate(document))
        self.assertEqual(
            classify_epoch_only(document, SUFFIX_ORIGINAL, SUFFIX_PRIOR).classification,
            EPOCH_WRITE,
        )

    def test_fewer_than_three_intervals_is_refused(self):
        for count in (0, 1, 2):
            with self.subTest(count=count):
                self.assert_not_epoch_suffix(
                    suffix_session(intervals=suffix_intervals()[:count])
                )

    def test_an_unusable_entry_is_refused(self):
        intervals = suffix_intervals()
        intervals[0]["wh"] = 0
        self.assert_not_epoch_suffix(suffix_session(intervals=intervals))

    def test_a_prefix_that_is_not_the_prior_is_refused(self):
        self.assert_not_epoch_suffix(suffix_session(), SUFFIX_ORIGINAL, 4000.0)

    def test_the_shape_is_judged_before_a_changed_stored_figure(self):
        document = suffix_session(
            wh=15000.0,
            intervals=[epoch_interval(SUFFIX_ORIGINAL, SUFFIX_START, SUFFIX_END)],
        )
        self.assert_not_epoch_suffix(document)


class EpochSuffixCrossMode(unittest.TestCase):
    """The existing modes are not widened to cover the new shape."""

    def test_the_epoch_only_classifier_still_refuses_the_suffix_shape(self):
        decision = classify_epoch_only(
            suffix_session(), SUFFIX_ORIGINAL, SUFFIX_PRIOR
        )
        self.assertEqual(decision.classification, EPOCH_NOT_EPOCH_ONLY)
        self.assertIsNone(decision.proposed_wh)


class EpochSuffixScanCandidate(unittest.TestCase):
    """The owner scan's discovery predicate (``suffix_candidate``)."""

    def test_the_live_shape_is_a_candidate(self):
        self.assertTrue(suffix_candidate(suffix_session()))

    def test_the_242_two_interval_shape_is_not_a_candidate(self):
        self.assertFalse(suffix_candidate(epoch_only_session()))

    def test_a_list_inside_the_stored_band_is_not_a_candidate(self):
        intervals = [
            epoch_interval(10.0, SUFFIX_FIRST_START, SUFFIX_FIRST_END),
            epoch_interval(9210.577, SUFFIX_SECOND_START, SUFFIX_SECOND_END),
            epoch_interval(0.54, SUFFIX_TAIL_START, SUFFIX_END),
        ]
        self.assertFalse(suffix_candidate(suffix_session(intervals=intervals)))

    def test_a_stored_figure_matching_no_trailing_run_is_not_a_candidate(self):
        self.assertFalse(suffix_candidate(suffix_session(wh=14000.0)))

    def test_integer_figures_above_2_to_the_53_are_still_a_candidate(self):
        # Above 2^53 an integer sum and the float sum of the same figures
        # render differently at journal precision; the scan must sum what the
        # classifier sums, or it misses a record the mode writes.
        document = suffix_session(
            wh=9007205000000002,
            intervals=[
                epoch_interval(300000000000000, SUFFIX_FIRST_START, SUFFIX_FIRST_END),
                epoch_interval(9007204999999999, SUFFIX_FIRST_END, SUFFIX_SECOND_START),
                epoch_interval(2, SUFFIX_SECOND_START, SUFFIX_END),
            ],
        )
        decision = classify_epoch_suffix(document, 9007205000000002, 300000000000000)
        self.assertEqual(decision.classification, SUFFIX_WRITE)
        self.assertTrue(suffix_candidate(document))


# The live #254 record: sessions/1795224371, closed 2026-11-21T13:40:51.531Z.
# Epoch 1 opened on a cleared counter (``baseline 0 Wh``, 01:26:07Z) and closed
# at its full cumulative 5211.95 Wh — but two mid-charge boots (baselines 485,
# then 4405) left only the post-boot 828.364 Wh in the interval list. Epoch 2
# opened on a cleared counter (``baseline 0 Wh``, 04:48:43Z) with no ``vehicle
# gone`` between, and the pre-#245 merge fused it into the same id with
# ``max(wh)``, so the stored figure is epoch 2's own energy (16368.62) and
# epoch 1's recorded figure survives only in the journal.
PARTIAL_START = datetime(2026, 11, 21, 1, 26, 11, 680000, tzinfo=timezone.utc)
PARTIAL_IV1_START = datetime(2026, 11, 21, 3, 49, 11, tzinfo=timezone.utc)
PARTIAL_IV1_END = datetime(2026, 11, 21, 4, 15, 28, tzinfo=timezone.utc)
PARTIAL_IV2_START = datetime(2026, 11, 21, 4, 48, 43, tzinfo=timezone.utc)
PARTIAL_END = datetime(2026, 11, 21, 13, 40, 51, 531000, tzinfo=timezone.utc)
PARTIAL_ORIGINAL = 16368.6
PARTIAL_PRIOR = 5211.95
PARTIAL_LATER = 16368.62
PARTIAL_SUM = 828.364 + PARTIAL_LATER
PARTIAL_TARGET = PARTIAL_PRIOR + PARTIAL_LATER


def partial_intervals():
    """The live list: epoch 1's post-boot remainder, then epoch 2's energy."""
    return [
        epoch_interval(828.364, PARTIAL_IV1_START, PARTIAL_IV1_END),
        epoch_interval(PARTIAL_LATER, PARTIAL_IV2_START, PARTIAL_END),
    ]


def partial_session(wh=PARTIAL_LATER, intervals=None):
    """The live #254 document shape: ``wh`` is epoch 2's own energy."""
    return {
        "started_at": PARTIAL_START,
        "ended_at": PARTIAL_END,
        "wh": wh,
        "elapsed": 31926,
        "intervals": partial_intervals() if intervals is None else intervals,
    }


class EpochPartialRepair(unittest.TestCase):
    """The boot-truncated earlier epoch (#254): sessions/1795224371.

    The stored ``wh`` is the later epoch's own energy, exactly the last
    interval, while the earlier epoch's interval list holds only the part
    measured after the last of two mid-charge boots. The journal recorded that
    epoch's full cumulative at its close (5211.95 Wh) and both epochs' cleared
    openings, so the record's own energy is PRIOR plus the later epoch's exact
    energy. The list sums to less than PRIOR, which is exactly why
    ``--epoch-only`` refuses this shape.
    """

    def test_the_live_254_document_proposes_prior_plus_the_last_interval(self):
        decision = classify_epoch_partial(
            partial_session(), PARTIAL_ORIGINAL, PARTIAL_PRIOR
        )
        self.assertEqual(decision.classification, PARTIAL_WRITE)
        self.assertAlmostEqual(decision.proposed_wh, PARTIAL_TARGET, places=6)
        self.assertAlmostEqual(decision.proposed_wh, 21580.57, places=2)
        self.assertEqual(decision.stored_wh, PARTIAL_LATER)
        self.assertAlmostEqual(decision.interval_sum, PARTIAL_SUM, places=6)
        self.assertEqual(decision.original, PARTIAL_ORIGINAL)
        self.assertEqual(decision.prior, PARTIAL_PRIOR)

    def test_a_rerun_on_the_corrected_document_proposes_nothing(self):
        decision = classify_epoch_partial(
            partial_session(wh=PARTIAL_TARGET), PARTIAL_ORIGINAL, PARTIAL_PRIOR
        )
        self.assertEqual(decision.classification, PARTIAL_CORRECTED)
        self.assertIsNone(decision.proposed_wh)

    def test_the_corrected_record_stays_short_and_leaves_every_scan(self):
        # The stated residual, pinned: the list stays past the corrected
        # figure's band (the web pro-rates), the legacy mode files it
        # intervals-short and no scan predicate selects it again.
        corrected = partial_session(wh=PARTIAL_TARGET)
        self.assertGreater(
            PARTIAL_TARGET - PARTIAL_SUM, energy_tolerance(PARTIAL_TARGET)
        )
        self.assertEqual(classify_session(corrected).classification, INTERVALS_SHORT)
        self.assertIsNone(classify_session(corrected).repaired_wh)
        for predicate in (epoch_candidate, partial_candidate, suffix_candidate):
            self.assertFalse(predicate(corrected))

    def test_the_corrected_figure_matches_at_journal_precision(self):
        # A stored float carrying binary noise is the same evidence as the
        # exact target, the way the carried mode reads the journal's %g.
        decision = classify_epoch_partial(
            partial_session(wh=21580.570000000001),
            PARTIAL_ORIGINAL,
            PARTIAL_PRIOR,
        )
        self.assertEqual(decision.classification, PARTIAL_CORRECTED)

    def test_a_changed_stored_figure_is_reported_and_not_written(self):
        for stored in (15000.0, 5211.95, 828.364, 0.0):
            with self.subTest(stored=stored):
                decision = classify_epoch_partial(
                    partial_session(wh=stored), PARTIAL_ORIGINAL, PARTIAL_PRIOR
                )
                self.assertEqual(decision.classification, PARTIAL_CHANGED)
                self.assertIsNone(decision.proposed_wh)
                self.assertEqual(decision.stored_wh, stored)

    def test_an_unusable_stored_wh_is_changed(self):
        for stored in (None, "16368.62", math.inf, math.nan, True, -1):
            with self.subTest(stored=stored):
                decision = classify_epoch_partial(
                    partial_session(wh=stored), PARTIAL_ORIGINAL, PARTIAL_PRIOR
                )
                self.assertEqual(decision.classification, PARTIAL_CHANGED)
                self.assertIsNone(decision.proposed_wh)

    def test_a_missing_document_is_missing(self):
        decision = classify_epoch_partial(None, PARTIAL_ORIGINAL, PARTIAL_PRIOR)
        self.assertEqual(decision.classification, PARTIAL_MISSING)
        self.assertIsNone(decision.stored_wh)
        self.assertIsNone(decision.proposed_wh)

    def test_a_non_dict_document_is_changed(self):
        for document in ("sessions/1795224371", [1], 7):
            with self.subTest(document=document):
                self.assertEqual(
                    classify_epoch_partial(
                        document, PARTIAL_ORIGINAL, PARTIAL_PRIOR
                    ).classification,
                    PARTIAL_CHANGED,
                )

    def test_an_integer_original_matches_its_float_rendering(self):
        intervals = [
            epoch_interval(500, PARTIAL_IV1_START, PARTIAL_IV1_END),
            epoch_interval(6000, PARTIAL_IV2_START, PARTIAL_END),
        ]
        decision = classify_epoch_partial(partial_session(6000, intervals), 6000, 600)
        self.assertEqual(decision.classification, PARTIAL_WRITE)
        self.assertEqual(decision.proposed_wh, 6600.0)


class EpochPartialShapeRefusals(unittest.TestCase):
    """Everything that is not the evidenced boot-truncated shape."""

    def assert_not_epoch_partial(
        self, document, original=PARTIAL_ORIGINAL, prior=PARTIAL_PRIOR
    ):
        decision = classify_epoch_partial(document, original, prior)
        self.assertEqual(decision.classification, PARTIAL_NOT_SHAPE)
        self.assertIsNone(decision.proposed_wh)

    def test_the_epoch_only_shape_is_refused_and_that_mode_writes_it(self):
        # The earlier intervals sum to PRIOR: the document is the #242 shape,
        # whose exact interval sum --epoch-only already writes. This mode must
        # not duplicate it.
        intervals = [
            epoch_interval(PARTIAL_PRIOR, PARTIAL_IV1_START, PARTIAL_IV1_END),
            epoch_interval(PARTIAL_LATER, PARTIAL_IV2_START, PARTIAL_END),
        ]
        document = partial_session(intervals=intervals)
        self.assert_not_epoch_partial(document)
        self.assertEqual(
            classify_epoch_only(document, PARTIAL_ORIGINAL, PARTIAL_PRIOR).classification,
            EPOCH_WRITE,
        )

    def test_earlier_intervals_above_the_prior_are_refused(self):
        intervals = [
            epoch_interval(6000.0, PARTIAL_IV1_START, PARTIAL_IV1_END),
            epoch_interval(PARTIAL_LATER, PARTIAL_IV2_START, PARTIAL_END),
        ]
        self.assert_not_epoch_partial(partial_session(intervals=intervals))

    def test_the_stored_figure_sets_the_band(self):
        # One 200 Wh earlier list with a 12500 Wh later interval: target
        # 12750. Stored 12499.96 and 12500.04 both render as the journal's
        # 12500, but the excess is 250.04 against the first band (max(250,
        # 2%·stored) = 250) and 249.96 against the second (250.0008) — outside
        # then inside, so one writes and one is refused. The pair pins the
        # 250 Wh cutoff but not the band's basis: the journal-rounded ORIGINAL
        # (12500, band 250) also refuses both, so the next test supplies the
        # case that separates the stored figure from ORIGINAL.
        intervals = [
            epoch_interval(200.0, PARTIAL_IV1_START, PARTIAL_IV1_END),
            epoch_interval(12500.0, PARTIAL_IV2_START, PARTIAL_END),
        ]
        permitted = classify_epoch_partial(
            partial_session(12499.96, intervals), 12500.0, 250.0
        )
        refused = classify_epoch_partial(
            partial_session(12500.04, intervals), 12500.0, 250.0
        )
        self.assertEqual(permitted.classification, PARTIAL_WRITE)
        self.assertEqual(refused.classification, PARTIAL_NOT_SHAPE)

    def test_the_band_follows_the_stored_figure_not_the_journal_original(self):
        # stored = last = 12500.04, ORIGINAL 12500.0, PRIOR 250.0005: the
        # proposed excess 250.0005 sits inside the stored figure's band
        # (250.0008) and outside the journal-rounded ORIGINAL's (250.0), so
        # only the stored-figure basis refuses; an ORIGINAL basis would write.
        intervals = [
            epoch_interval(249.5, PARTIAL_IV1_START, PARTIAL_IV1_END),
            epoch_interval(12500.04, PARTIAL_IV2_START, PARTIAL_END),
        ]
        decision = classify_epoch_partial(
            partial_session(12500.04, intervals), 12500.0, 250.0005
        )
        self.assertEqual(decision.classification, PARTIAL_NOT_SHAPE)
        self.assertIsNone(decision.proposed_wh)

    def test_one_interval_is_refused(self):
        document = partial_session()
        document["intervals"] = [epoch_interval(PARTIAL_LATER, PARTIAL_START, PARTIAL_END)]
        self.assert_not_epoch_partial(document)

    def test_no_intervals_is_refused(self):
        for intervals in (None, [], "many"):
            with self.subTest(intervals=intervals):
                document = partial_session()
                document["intervals"] = intervals
                self.assert_not_epoch_partial(document)

    def test_an_unusable_entry_is_refused(self):
        intervals = partial_intervals()
        intervals[0]["wh"] = 0
        self.assert_not_epoch_partial(partial_session(intervals=intervals))

    def test_overlapping_intervals_are_refused(self):
        intervals = partial_intervals()
        intervals[1]["started_at"] = PARTIAL_IV1_END - timedelta(minutes=1)
        self.assert_not_epoch_partial(partial_session(intervals=intervals))

    def test_a_last_interval_that_is_not_the_original_is_refused(self):
        intervals = partial_intervals()
        intervals[-1]["wh"] = 16000.0
        self.assert_not_epoch_partial(partial_session(intervals=intervals))

    def test_the_shape_is_judged_before_a_changed_stored_figure(self):
        document = partial_session(
            wh=15000.0,
            intervals=[epoch_interval(PARTIAL_ORIGINAL, PARTIAL_START, PARTIAL_END)],
        )
        self.assert_not_epoch_partial(document)


class EpochPartialCrossMode(unittest.TestCase):
    """The existing evidence tests are not widened for the new shape."""

    def test_the_epoch_only_classifier_still_refuses_the_partial_shape(self):
        # The refusal #254 records, reproduced as a test: the list sums to
        # less than PRIOR, so the earlier intervals cannot match it.
        decision = classify_epoch_only(
            partial_session(), PARTIAL_ORIGINAL, PARTIAL_PRIOR
        )
        self.assertEqual(decision.classification, EPOCH_NOT_EPOCH_ONLY)
        self.assertIsNone(decision.proposed_wh)

    def test_the_suffix_classifier_refuses_the_partial_shape(self):
        decision = classify_epoch_suffix(
            partial_session(), PARTIAL_ORIGINAL, PARTIAL_PRIOR
        )
        self.assertEqual(decision.classification, SUFFIX_NOT_SHAPE)
        self.assertIsNone(decision.proposed_wh)

    def test_the_owner_scan_already_selects_this_shape(self):
        # The live record stays an ``epoch_candidate`` hit — its remainder,
        # 828.364 Wh, is past the band — so the epoch-only discovery query
        # returns it and the triage is the dry run's refusal above.
        # ``partial_candidate`` covers the records whose remainder the band
        # test cannot see.
        self.assertTrue(epoch_candidate(partial_session()))


class EpochPartialScanCandidate(unittest.TestCase):
    """``partial_candidate``: the owner scan's predicate for #254.

    The live record stays an ``epoch_candidate`` hit because its measured
    remainder (828.364 Wh) is past the band; the partial predicate adds the
    records whose remainder sits inside it, which no other predicate selects.
    """

    def test_the_live_shape_is_a_candidate(self):
        self.assertTrue(partial_candidate(partial_session()))

    def test_a_remainder_inside_the_band_is_written_and_still_selected(self):
        # The regression: a 200 Wh measured remainder sits inside the stored
        # figure's band (327.37), so ``epoch_candidate``'s whole-list excess
        # test misses the record the mode writes. ``partial_candidate`` has no
        # band test, because the unmeasured energy is in no interval.
        intervals = [
            epoch_interval(200.0, PARTIAL_IV1_START, PARTIAL_IV1_END),
            epoch_interval(PARTIAL_LATER, PARTIAL_IV2_START, PARTIAL_END),
        ]
        document = partial_session(intervals=intervals)
        self.assertEqual(
            classify_epoch_partial(
                document, PARTIAL_ORIGINAL, PARTIAL_PRIOR
            ).classification,
            PARTIAL_WRITE,
        )
        self.assertTrue(partial_candidate(document))
        self.assertFalse(epoch_candidate(document))
        self.assertFalse(suffix_candidate(document))

    def test_one_interval_is_not_a_candidate(self):
        document = partial_session()
        document["intervals"] = [
            epoch_interval(PARTIAL_LATER, PARTIAL_START, PARTIAL_END)
        ]
        self.assertFalse(partial_candidate(document))

    def test_a_stored_figure_unequal_to_the_last_interval_is_not_a_candidate(self):
        self.assertFalse(partial_candidate(partial_session(wh=15000.0)))

    def test_an_unusable_stored_figure_is_not_a_candidate(self):
        for stored in (None, "16368.62", math.inf, math.nan, True, -1):
            with self.subTest(stored=stored):
                self.assertFalse(partial_candidate(partial_session(wh=stored)))

    def test_a_non_mapping_is_not_a_candidate(self):
        for document in ("sessions/1795224371", [1], 7, None):
            with self.subTest(document=document):
                self.assertFalse(partial_candidate(document))

    def test_an_unusable_interval_figure_is_not_a_candidate(self):
        intervals = partial_intervals()
        intervals[0]["wh"] = None
        self.assertFalse(partial_candidate(partial_session(intervals=intervals)))


class EpochTargetParsing(unittest.TestCase):
    """``--epoch-only ID=ORIGINAL/PRIOR``: one target, comma lists, repeats."""

    def test_one_target_parses_its_three_parts(self):
        (target,) = parse_epoch_targets(["1795538823=15285.9/887.686"])
        self.assertEqual(target.session_id, "1795538823")
        self.assertEqual(target.original, 15285.9)
        self.assertEqual(target.prior, 887.686)

    def test_a_comma_list_and_repeated_flags_both_work(self):
        targets = parse_epoch_targets(
            [
                "1795538823=15285.9/887.686, 1790000001=100.0/90.0",
                "1790000002=200.0/50.0",
            ]
        )
        self.assertEqual(
            [target.session_id for target in targets],
            ["1795538823", "1790000001", "1790000002"],
        )
        self.assertEqual([target.prior for target in targets], [887.686, 90.0, 50.0])

    def test_surrounding_whitespace_is_stripped_from_all_three_parts(self):
        for item in (
            " 1795538823 = 15285.9 / 887.686 ",
            "1795538823\t=15285.9/887.686",
        ):
            with self.subTest(item=item):
                (target,) = parse_epoch_targets([item])
                self.assertEqual(target.session_id, "1795538823")
                self.assertEqual(target.original, 15285.9)
                self.assertEqual(target.prior, 887.686)

    def test_an_id_with_inner_whitespace_or_a_slash_is_rejected(self):
        for item in ("1795 538823=15285.9/887.686", "a/b=1/2"):
            with self.subTest(item=item):
                with self.assertRaises(ValueError) as raised:
                    parse_epoch_targets([item])
                self.assertIn("session id must not contain", str(raised.exception))
                self.assertIn(item, str(raised.exception))

    def test_spaced_spellings_of_one_id_are_still_a_duplicate(self):
        with self.assertRaises(ValueError) as raised:
            parse_epoch_targets(["5=100/5, 5 = 200/5"])
        self.assertIn("duplicate target for session 5", str(raised.exception))

    def test_no_targets_is_an_empty_list(self):
        self.assertEqual(parse_epoch_targets([]), [])

    def test_malformed_targets_are_rejected_with_the_item_named(self):
        cases = {
            "1795538823": "expected ID=ORIGINAL/PRIOR",
            "1795538823=": "expected ID=ORIGINAL/PRIOR",
            "=15285.9/887.686": "expected ID=ORIGINAL/PRIOR",
            "1795538823=15285.9": "expected ID=ORIGINAL/PRIOR",
            "1795538823=15285.9/": "must be numbers",
            "1795538823=15285.9/887.686/1": "expected ID=ORIGINAL/PRIOR",
            "1795538823=abc/887.686": "must be numbers",
            "1795538823=15285.9/abc": "must be numbers",
            "1795538823=nan/887.686": "must be finite",
            "1795538823=inf/887.686": "must be finite",
            "1795538823=15285.9/inf": "must be finite",
            "1795538823=0/887.686": "must be positive",
            "1795538823=-1/887.686": "must be positive",
            "1795538823=15285.9/0": "must be positive",
        }
        for item, message in cases.items():
            with self.subTest(item=item):
                with self.assertRaises(ValueError) as raised:
                    parse_epoch_targets([item])
                self.assertIn(message, str(raised.exception))
                self.assertIn(item, str(raised.exception))

    def test_an_empty_item_is_rejected(self):
        for value in ("", " ", "1795538823=15285.9/887.686,"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as raised:
                    parse_epoch_targets([value])
                self.assertIn("empty target", str(raised.exception))

    def test_the_same_session_named_twice_is_rejected(self):
        with self.assertRaises(ValueError) as raised:
            parse_epoch_targets(
                [
                    "1795538823=15285.9/887.686",
                    "1795538823=15285.9/800",
                ]
            )
        self.assertIn("duplicate target for session 1795538823", str(raised.exception))

    def test_the_prior_may_exceed_the_original(self):
        # The two figures are named evidence, not an ordering: a prior above
        # the original is the operator's claim about the journal, and the
        # shape checks refuse a document that does not match it.
        (target,) = parse_epoch_targets(["5=100/200"])
        self.assertEqual((target.original, target.prior), (100.0, 200.0))


# The four records a mid-charge bridge restart truncated (issue #264). The open
# charging block lived only in memory, so each restart dropped it from the
# record while the charger's `session_energy` counter kept its energy: the first
# tick after the restart journals `interval opened: baseline <N> Wh` with N the
# counter's figure, which the next reopen baseline makes the block's exact
# energy. Every record reconciles today — its stored `wh` equals the sum of the
# intervals the post-restart process wrote — which is the opposite of every
# other mode's predicate, so nothing else in the tool selects them.
RESTART_1796411787 = "1796411787"
RESTART_1796172049 = "1796172049"
RESTART_1794770213 = "1794770213"
RESTART_1792959192 = "1792959192"
RESTART_1796411787_WH = 25357.210000001603
RESTART_1796172049_WH = 17208.177999999985
RESTART_1794770213_WH = 48037.966995
RESTART_1792959192_WH = 46436.672999999995


def restart_document(started_at, ended_at, wh, intervals):
    """One stored session record: the shape the restart mode repairs."""
    return {
        "started_at": started_at,
        "ended_at": ended_at,
        "wh": wh,
        "elapsed": 0,
        "counter_close_wh": None,
        "intervals": intervals,
    }


def restart_1796411787(wh=RESTART_1796411787_WH):
    """The 4 Dec record: its opening block ended at the 00:52:51Z restart."""
    return restart_document(
        datetime(2026, 12, 4, 19, 16, 27, 135019, tzinfo=timezone.utc),
        datetime(2026, 12, 5, 16, 42, 31, 670465, tzinfo=timezone.utc),
        wh,
        [
            epoch_interval(
                6693.08,
                datetime(2026, 12, 5, 0, 52, 52, 506681, tzinfo=timezone.utc),
                datetime(2026, 12, 5, 4, 28, 19, 135009, tzinfo=timezone.utc),
            ),
            epoch_interval(
                18554.55,
                datetime(2026, 12, 5, 4, 28, 32, 363677, tzinfo=timezone.utc),
                datetime(2026, 12, 5, 14, 31, 52, 899201, tzinfo=timezone.utc),
            ),
            epoch_interval(
                109.58000000000175,
                datetime(2026, 12, 5, 16, 36, 55, 826069, tzinfo=timezone.utc),
                datetime(2026, 12, 5, 16, 42, 31, 670450, tzinfo=timezone.utc),
            ),
        ],
    )


def restart_1796172049(wh=RESTART_1796172049_WH):
    """The 2 Dec record: its opening block ended at the 01:50:36Z restart."""
    return restart_document(
        datetime(2026, 12, 2, 0, 40, 49, 526383, tzinfo=timezone.utc),
        datetime(2026, 12, 2, 16, 0, 27, 777201, tzinfo=timezone.utc),
        wh,
        [
            epoch_interval(
                12039.752999999999,
                datetime(2026, 12, 2, 1, 50, 37, 762672, tzinfo=timezone.utc),
                datetime(2026, 12, 2, 8, 20, 49, 526368, tzinfo=timezone.utc),
            ),
            epoch_interval(
                5168.425,
                datetime(2026, 12, 2, 13, 8, 6, 75695, tzinfo=timezone.utc),
                datetime(2026, 12, 2, 16, 0, 27, 777185, tzinfo=timezone.utc),
            ),
        ],
    )


def restart_1794770213(wh=RESTART_1794770213_WH):
    """The 17 Nov record: the restart dropped the block between its two
    later charging sessions, so the block is inserted mid-list."""
    return restart_document(
        datetime(2026, 11, 15, 19, 16, 53, 171191, tzinfo=timezone.utc),
        datetime(2026, 11, 19, 4, 34, 36, 349649, tzinfo=timezone.utc),
        wh,
        [
            epoch_interval(
                3.455995,
                datetime(2026, 11, 15, 19, 16, 50, 632995, tzinfo=timezone.utc),
                datetime(2026, 11, 15, 19, 21, 40, 171180, tzinfo=timezone.utc),
            ),
            epoch_interval(
                1917.608,
                datetime(2026, 11, 16, 0, 10, 1, 366229, tzinfo=timezone.utc),
                datetime(2026, 11, 16, 1, 13, 8, 764908, tzinfo=timezone.utc),
            ),
            epoch_interval(
                2352.671,
                datetime(2026, 11, 16, 13, 34, 41, 850174, tzinfo=timezone.utc),
                datetime(2026, 11, 16, 14, 56, 59, 194856, tzinfo=timezone.utc),
            ),
            epoch_interval(
                2929.679,
                datetime(2026, 11, 16, 18, 9, 3, 787646, tzinfo=timezone.utc),
                datetime(2026, 11, 16, 19, 47, 2, 741068, tzinfo=timezone.utc),
            ),
            epoch_interval(
                10736.453,
                datetime(2026, 11, 17, 2, 23, 34, 238614, tzinfo=timezone.utc),
                datetime(2026, 11, 17, 8, 12, 16, 447263, tzinfo=timezone.utc),
            ),
            epoch_interval(
                14141.74,
                datetime(2026, 11, 18, 1, 18, 3, 948135, tzinfo=timezone.utc),
                datetime(2026, 11, 18, 8, 57, 57, 685770, tzinfo=timezone.utc),
            ),
            epoch_interval(
                15956.36,
                datetime(2026, 11, 18, 19, 57, 54, 346522, tzinfo=timezone.utc),
                datetime(2026, 11, 19, 4, 34, 36, 349635, tzinfo=timezone.utc),
            ),
        ],
    )


def restart_1792959192(wh=RESTART_1792959192_WH):
    """The 25-28 Oct record: four restarts dropped four blocks, the first of
    which opened before the journal's first entry."""
    return restart_document(
        datetime(2026, 10, 25, 20, 13, 12, 348617, tzinfo=timezone.utc),
        datetime(2026, 10, 28, 10, 9, 40, 560929, tzinfo=timezone.utc),
        wh,
        [
            epoch_interval(
                1788.8369999999995,
                datetime(2026, 10, 25, 22, 38, 54, 54251, tzinfo=timezone.utc),
                datetime(2026, 10, 25, 23, 35, 47, 348603, tzinfo=timezone.utc),
            ),
            epoch_interval(
                0.9539999999997235,
                datetime(2026, 10, 25, 23, 35, 48, 408064, tzinfo=timezone.utc),
                datetime(2026, 10, 25, 23, 35, 56, 94882, tzinfo=timezone.utc),
            ),
            epoch_interval(
                3629.9259999999995,
                datetime(2026, 10, 26, 3, 29, 0, 559200, tzinfo=timezone.utc),
                datetime(2026, 10, 26, 5, 27, 54, 520183, tzinfo=timezone.utc),
            ),
            epoch_interval(
                9469.546,
                datetime(2026, 10, 26, 18, 44, 31, 87605, tzinfo=timezone.utc),
                datetime(2026, 10, 26, 23, 51, 5, 572946, tzinfo=timezone.utc),
            ),
            epoch_interval(
                12948.5,
                datetime(2026, 10, 27, 0, 14, 43, 769291, tzinfo=timezone.utc),
                datetime(2026, 10, 27, 7, 15, 29, 996414, tzinfo=timezone.utc),
            ),
            epoch_interval(
                18598.91,
                datetime(2026, 10, 28, 0, 7, 14, 324837, tzinfo=timezone.utc),
                datetime(2026, 10, 28, 10, 9, 40, 560919, tzinfo=timezone.utc),
            ),
        ],
    )


def restart_block(started_at, ended_at, wh):
    """One named dropped block as a target's block."""
    return RestartBlock(started_at, ended_at, wh)


def restart_target(session_id, *blocks):
    """One named record and its blocks, without going through the parser."""
    return RestartTarget(session_id, blocks)


def utc(*parts):
    """A UTC instant for a test block."""
    return datetime(*parts, tzinfo=timezone.utc)


class RestartDroppedRepair(unittest.TestCase):
    """The blocks a mid-charge restart dropped (#264): all four live records.

    Every stored record reconciles — its ``wh`` is the sum of the intervals the
    post-restart process wrote — and the journal names each dropped block's
    open, its close and its exact energy (the reopen baseline is the counter's
    figure at the block's end, so the block's energy is that baseline less the
    previous one). The repair inserts each block in start order and writes the
    merged list's sum.
    """

    def test_the_live_1796411787_record_restores_its_opening_block(self):
        decision = classify_restart_dropped(
            restart_1796411787(),
            [
                restart_block(
                    utc(2026, 12, 4, 19, 16, 22),
                    utc(2026, 12, 5, 0, 52, 51),
                    10461,
                )
            ],
        )
        self.assertEqual(decision.classification, RESTART_WRITE)
        self.assertEqual(decision.stored_wh, RESTART_1796411787_WH)
        self.assertAlmostEqual(decision.interval_sum, 25357.21, places=6)
        self.assertAlmostEqual(decision.proposed_wh, 35818.21, places=6)
        self.assertEqual(decision.intervals[0]["started_at"], utc(2026, 12, 4, 19, 16, 22))
        self.assertEqual(decision.intervals[0]["ended_at"], utc(2026, 12, 5, 0, 52, 51))
        self.assertEqual(decision.intervals[0]["wh"], 10461.0)
        self.assertEqual(len(decision.intervals), 4)

    def test_an_open_record_is_refused_even_when_eligible(self):
        document = restart_1796411787()
        blocks = [
            restart_block(
                utc(2026, 12, 4, 19, 16, 22),
                utc(2026, 12, 5, 0, 52, 51),
                10461,
            )
        ]
        self.assertEqual(
            classify_restart_dropped(document, blocks).classification, RESTART_WRITE
        )

        document["open"] = True
        decision = classify_restart_dropped(document, blocks)
        self.assertEqual(decision.classification, OPEN)
        self.assertIsNone(decision.proposed_wh)
        self.assertIsNone(decision.intervals)

    def test_an_open_record_takes_precedence_over_a_shape_refusal(self):
        document = restart_1796411787()
        document["wh"] += 1000
        blocks = [
            restart_block(
                utc(2026, 12, 4, 19, 16, 22),
                utc(2026, 12, 5, 0, 52, 51),
                10461,
            )
        ]
        self.assertEqual(
            classify_restart_dropped(document, blocks).classification, RESTART_CHANGED
        )

        document["open"] = True
        decision = classify_restart_dropped(document, blocks)
        self.assertEqual(decision.classification, OPEN)
        self.assertIsNone(decision.proposed_wh)
        self.assertIsNone(decision.intervals)

    def test_the_live_1796172049_record_restores_its_opening_block(self):
        decision = classify_restart_dropped(
            restart_1796172049(),
            [
                restart_block(
                    utc(2026, 12, 2, 0, 40, 45),
                    utc(2026, 12, 2, 1, 50, 36),
                    2128,
                )
            ],
        )
        self.assertEqual(decision.classification, RESTART_WRITE)
        self.assertAlmostEqual(decision.interval_sum, 17208.178, places=6)
        self.assertAlmostEqual(decision.proposed_wh, 19336.178, places=6)
        self.assertEqual(decision.intervals[0]["wh"], 2128.0)
        self.assertEqual(len(decision.intervals), 3)

    def test_the_live_1794770213_record_inserts_its_block_in_start_order(self):
        # A restart drops the block that was open when it happened, which is
        # mid-record whenever the plug-in continued afterwards. This record's
        # later sessions start 02:23:34Z, so the block belongs between iv3 and
        # iv4 — not ahead of the whole list.
        decision = classify_restart_dropped(
            restart_1794770213(),
            [
                restart_block(
                    utc(2026, 11, 17, 1, 19, 37),
                    utc(2026, 11, 17, 2, 23, 32),
                    1963,
                )
            ],
        )
        self.assertEqual(decision.classification, RESTART_WRITE)
        self.assertEqual(decision.proposed_wh, 50000.966995)
        starts = [entry["started_at"] for entry in decision.intervals]
        self.assertEqual(starts[4], utc(2026, 11, 17, 1, 19, 37))
        self.assertEqual(starts[5], utc(2026, 11, 17, 2, 23, 34, 238614))
        self.assertEqual(decision.intervals[4]["wh"], 1963.0)
        self.assertEqual(len(decision.intervals), 8)

    def test_the_live_1792959192_record_restores_every_named_block(self):
        document = restart_1792959192()
        target = parse_restart_targets(
            [
                "1792959192=started_at..2026-10-25T22:38:39Z/4475"
                "+2026-10-26T00:27:19Z..2026-10-26T01:55:17Z/2676"
                "+2026-10-26T01:55:19Z..2026-10-26T02:37:39Z/1288"
                "+2026-10-26T02:37:40Z..2026-10-26T03:28:58Z/1560"
            ]
        )[0]
        decision = classify_restart_dropped(document, target.blocks)
        self.assertEqual(decision.classification, RESTART_WRITE)
        self.assertAlmostEqual(decision.proposed_wh, 56435.673, places=6)
        starts = [entry["started_at"] for entry in decision.intervals]
        self.assertEqual(
            starts[:7],
            [
                document["started_at"],
                utc(2026, 10, 25, 22, 38, 54, 54251),
                utc(2026, 10, 25, 23, 35, 48, 408064),
                utc(2026, 10, 26, 0, 27, 19),
                utc(2026, 10, 26, 1, 55, 19),
                utc(2026, 10, 26, 2, 37, 40),
                utc(2026, 10, 26, 3, 29, 0, 559200),
            ],
        )
        self.assertEqual(
            [entry["wh"] for entry in decision.intervals[:6]],
            [4475.0, 1788.8369999999995, 0.9539999999997235, 2676.0, 1288.0, 1560.0],
        )
        self.assertEqual(len(decision.intervals), 10)

    def test_the_named_started_at_token_resolves_to_the_stored_start(self):
        document = restart_1792959192()
        target = parse_restart_targets(
            ["1792959192=started_at..2026-10-25T22:38:39Z/4475"]
        )[0]
        decision = classify_restart_dropped(document, target.blocks)
        self.assertEqual(decision.classification, RESTART_WRITE)
        self.assertIs(decision.intervals[0]["started_at"], document["started_at"])

    def test_the_proposed_figure_is_the_merged_lists_sum(self):
        cases = [
            (
                restart_1796411787(),
                [
                    restart_block(
                        utc(2026, 12, 4, 19, 16, 22), utc(2026, 12, 5, 0, 52, 51), 10461
                    )
                ],
            ),
            (
                restart_1796172049(),
                [
                    restart_block(
                        utc(2026, 12, 2, 0, 40, 45), utc(2026, 12, 2, 1, 50, 36), 2128
                    )
                ],
            ),
            (
                restart_1794770213(),
                [
                    restart_block(
                        utc(2026, 11, 17, 1, 19, 37),
                        utc(2026, 11, 17, 2, 23, 32),
                        1963,
                    )
                ],
            ),
            (
                restart_1792959192(),
                [
                    restart_block(
                        "started_at", utc(2026, 10, 25, 22, 38, 39), 4475
                    ),
                    restart_block(
                        utc(2026, 10, 26, 0, 27, 19),
                        utc(2026, 10, 26, 1, 55, 17),
                        2676,
                    ),
                    restart_block(
                        utc(2026, 10, 26, 1, 55, 19),
                        utc(2026, 10, 26, 2, 37, 39),
                        1288,
                    ),
                    restart_block(
                        utc(2026, 10, 26, 2, 37, 40),
                        utc(2026, 10, 26, 3, 28, 58),
                        1560,
                    ),
                ],
            ),
        ]
        for document, blocks in cases:
            with self.subTest(session=document["started_at"]):
                decision = classify_restart_dropped(document, blocks)
                # An exactly rounded sum, computed independently of the
                # production loop: a replay of that loop cannot catch an
                # addition-order difference, and the shape test reads the
                # stored figure back with `sum()`.
                self.assertEqual(
                    decision.proposed_wh,
                    math.fsum(float(entry["wh"]) for entry in decision.intervals),
                )

    def test_a_midpoint_block_energy_reruns_as_already_corrected(self):
        # 35757.35 sits on a sixth-significant-digit midpoint: summed one way
        # it renders 35757.3, the other 35757.4. The proposal must therefore be
        # the same float the shape test reads back, or the run's own write
        # would classify as changed on the rerun.
        blocks = [
            restart_block(
                utc(2026, 12, 4, 19, 16, 22), utc(2026, 12, 5, 0, 52, 51), 10400.14
            )
        ]
        decision = classify_restart_dropped(restart_1796411787(), blocks)
        self.assertEqual(decision.classification, RESTART_WRITE)
        corrected = restart_1796411787(decision.proposed_wh)
        corrected["intervals"] = list(decision.intervals)
        rerun = classify_restart_dropped(corrected, blocks)
        self.assertEqual(rerun.classification, RESTART_CORRECTED)
        self.assertIsNone(rerun.proposed_wh)

    def test_a_bridge_accumulated_midpoint_rerun_is_already_corrected(self):
        # The bridge accumulates wh tick by tick (``self.session_wh += delta``),
        # so the same total can land on the other side of a sixth-significant-
        # digit midpoint than this module's compensated sum. That is binary
        # noise, not a moved figure, so the rerun must still read corrected.
        blocks = [
            restart_block(
                utc(2026, 12, 4, 19, 16, 22), utc(2026, 12, 5, 0, 52, 51), 10400.14
            )
        ]
        decision = classify_restart_dropped(restart_1796411787(), blocks)
        accumulated = 0.0
        for entry in decision.intervals:
            accumulated += float(entry["wh"])
        self.assertNotEqual("%g" % accumulated, "%g" % decision.proposed_wh)
        stored = restart_1796411787(accumulated)
        stored["intervals"] = list(decision.intervals)
        self.assertEqual(
            classify_restart_dropped(stored, blocks).classification, RESTART_CORRECTED
        )

    def test_a_bridge_accumulated_midpoint_record_still_repairs(self):
        # The mirror: a record the bridge wrote (its wh the naive accumulation
        # of its own list, on a rounding midpoint) is still the mode's
        # candidate, so a missing block beside that noise is written rather
        # than skipped as changed.
        document = restart_document(
            utc(2026, 12, 1, 0, 0, 0),
            utc(2026, 12, 1, 12, 0, 0),
            45581.850000000006,
            [
                epoch_interval(
                    7028.35, utc(2026, 12, 1, 0, 5, 0), utc(2026, 12, 1, 3, 0, 0)
                ),
                epoch_interval(
                    24622.48, utc(2026, 12, 1, 3, 0, 0), utc(2026, 12, 1, 8, 0, 0)
                ),
                epoch_interval(
                    13931.02, utc(2026, 12, 1, 8, 0, 0), utc(2026, 12, 1, 11, 0, 0)
                ),
            ],
        )
        self.assertNotEqual(
            "%g" % document["wh"],
            "%g" % float(sum(entry["wh"] for entry in document["intervals"])),
        )
        decision = classify_restart_dropped(
            document,
            [restart_block(utc(2026, 12, 1, 11, 0, 5), utc(2026, 12, 1, 11, 55, 0), 500)],
        )
        self.assertEqual(decision.classification, RESTART_WRITE)

    def test_a_rerun_on_the_corrected_document_proposes_nothing(self):
        blocks = [
            restart_block(
                utc(2026, 12, 4, 19, 16, 22), utc(2026, 12, 5, 0, 52, 51), 10461
            )
        ]
        decision = classify_restart_dropped(restart_1796411787(), blocks)
        corrected = restart_1796411787(decision.proposed_wh)
        corrected["intervals"] = list(decision.intervals)
        rerun = classify_restart_dropped(corrected, blocks)
        self.assertEqual(rerun.classification, RESTART_CORRECTED)
        self.assertIsNone(rerun.proposed_wh)

    def test_a_target_naming_a_restored_block_beside_missing_ones_writes(self):
        # Blocks can be named in two runs, or a newly found block named beside
        # one a previous run restored: a stored block is dropped from the
        # insert rather than refused for overlapping itself.
        target = parse_restart_targets(
            [
                "1792959192=started_at..2026-10-25T22:38:39Z/4475"
                "+2026-10-26T00:27:19Z..2026-10-26T01:55:17Z/2676"
                "+2026-10-26T01:55:19Z..2026-10-26T02:37:39Z/1288"
                "+2026-10-26T02:37:40Z..2026-10-26T03:28:58Z/1560"
            ]
        )[0]
        first = classify_restart_dropped(restart_1792959192(), target.blocks[:1])
        stored = restart_1792959192(first.proposed_wh)
        stored["intervals"] = list(first.intervals)
        decision = classify_restart_dropped(stored, target.blocks)
        self.assertEqual(decision.classification, RESTART_WRITE)
        self.assertEqual(decision.present, target.blocks[:1])
        self.assertEqual(decision.blocks, target.blocks)
        # The split run converges on the record one run would have written.
        single = classify_restart_dropped(restart_1792959192(), target.blocks)
        self.assertEqual(decision.intervals, single.intervals)
        self.assertEqual(decision.proposed_wh, single.proposed_wh)

    def test_the_stored_wh_that_no_longer_reconciles_is_changed(self):
        for wh in (25000.0, 35818.21, 0.0):
            with self.subTest(wh=wh):
                decision = classify_restart_dropped(
                    restart_1796411787(wh),
                    [
                        restart_block(
                            utc(2026, 12, 4, 19, 16, 22),
                            utc(2026, 12, 5, 0, 52, 51),
                            10461,
                        )
                    ],
                )
                self.assertEqual(decision.classification, RESTART_CHANGED)
                self.assertIsNone(decision.proposed_wh)
                self.assertIsNone(decision.intervals)

    def test_an_unusable_aggregate_is_changed(self):
        for wh in (None, "25357.21", math.inf, math.nan, True, -1):
            with self.subTest(wh=wh):
                decision = classify_restart_dropped(
                    restart_1796411787(wh),
                    [
                        restart_block(
                            utc(2026, 12, 4, 19, 16, 22),
                            utc(2026, 12, 5, 0, 52, 51),
                            10461,
                        )
                    ],
                )
                self.assertEqual(decision.classification, RESTART_CHANGED)

    def test_an_unusable_or_unordered_interval_list_is_changed(self):
        cases = {}
        document = restart_1796411787()
        document["intervals"] = None
        cases["none"] = document
        document = restart_1796411787()
        document["intervals"] = []
        cases["empty"] = document
        document = restart_1796411787()
        document["intervals"][1]["wh"] = 0
        cases["zero"] = document
        document = restart_1796411787()
        document["intervals"][1]["started_at"] = document["intervals"][0][
            "ended_at"
        ] - timedelta(minutes=1)
        cases["overlap"] = document
        for name, document in cases.items():
            with self.subTest(case=name):
                decision = classify_restart_dropped(
                    document,
                    [
                        restart_block(
                            utc(2026, 12, 4, 19, 16, 22),
                            utc(2026, 12, 5, 0, 52, 51),
                            10461,
                        )
                    ],
                )
                self.assertEqual(decision.classification, RESTART_CHANGED)
                self.assertIsNone(decision.proposed_wh)

    def test_a_missing_document_is_missing(self):
        decision = classify_restart_dropped(
            None,
            [
                restart_block(
                    utc(2026, 12, 4, 19, 16, 22), utc(2026, 12, 5, 0, 52, 51), 10461
                )
            ],
        )
        self.assertEqual(decision.classification, RESTART_MISSING)
        self.assertIsNone(decision.stored_wh)
        self.assertIsNone(decision.proposed_wh)
        self.assertIsNone(decision.intervals)

    def test_a_non_dict_document_is_changed(self):
        for document in ("sessions/1796411787", [1], 7):
            with self.subTest(document=document):
                decision = classify_restart_dropped(
                    document,
                    [
                        restart_block(
                            utc(2026, 12, 4, 19, 16, 22),
                            utc(2026, 12, 5, 0, 52, 51),
                            10461,
                        )
                    ],
                )
                self.assertEqual(decision.classification, RESTART_CHANGED)

    def test_the_stored_figures_reconcile_at_journal_precision(self):
        # Both figures are the sum the bridge wrote; the float noise
        # (25357.210000001603) is why the match is the module's journal-precision
        # comparison and not bit equality.
        for document in (restart_1796411787(), restart_1796172049()):
            with self.subTest(session=document["started_at"]):
                total = 0.0
                for entry in document["intervals"]:
                    total += float(entry["wh"])
                self.assertNotEqual(document["wh"], total)
                self.assertTrue(same_at_journal_precision(document["wh"], total))


class RestartBlockRefusals(unittest.TestCase):
    """Every target whose blocks do not fit the record's unrecorded gaps."""

    def assert_refused(self, document, blocks, verdict):
        decision = classify_restart_dropped(document, blocks)
        self.assertEqual(decision.classification, verdict)
        self.assertIsNone(decision.proposed_wh)
        self.assertIsNone(decision.intervals)

    def test_a_block_ending_after_the_record_is_outside_its_span(self):
        self.assert_refused(
            restart_1796411787(),
            [
                restart_block(
                    utc(2026, 12, 4, 19, 16, 22),
                    utc(2026, 12, 5, 20, 0, 0),
                    10461,
                )
            ],
            RESTART_BLOCK_OUTSIDE,
        )

    def test_a_block_ending_before_the_record_is_outside_its_span(self):
        self.assert_refused(
            restart_1796411787(),
            [
                restart_block(
                    utc(2026, 12, 4, 18, 0, 0),
                    utc(2026, 12, 4, 19, 0, 0),
                    900,
                )
            ],
            RESTART_BLOCK_OUTSIDE,
        )

    def test_a_record_whose_own_span_is_unreadable_refuses_its_blocks(self):
        for field in ("started_at", "ended_at"):
            with self.subTest(field=field):
                document = restart_1796411787()
                document[field] = None
                self.assert_refused(
                    document,
                    [
                        restart_block(
                            utc(2026, 12, 4, 19, 16, 22),
                            utc(2026, 12, 5, 0, 52, 51),
                            10461,
                        )
                    ],
                    RESTART_BLOCK_OUTSIDE,
                )

    def test_a_block_overlapping_a_stored_interval_is_refused(self):
        document = restart_1796411787()
        self.assert_refused(
            document,
            [
                restart_block(
                    utc(2026, 12, 5, 0, 52, 51),
                    utc(2026, 12, 5, 1, 30, 0),
                    400,
                )
            ],
            RESTART_BLOCK_OVERLAPS,
        )

    def test_named_blocks_out_of_order_are_refused(self):
        self.assert_refused(
            restart_1796411787(),
            [
                restart_block(
                    utc(2026, 12, 4, 21, 0, 0),
                    utc(2026, 12, 4, 22, 0, 0),
                    500,
                ),
                restart_block(
                    utc(2026, 12, 4, 19, 20, 0),
                    utc(2026, 12, 4, 20, 0, 0),
                    400,
                ),
            ],
            RESTART_BLOCKS_UNORDERED,
        )

    def test_named_blocks_that_overlap_each_other_are_refused(self):
        self.assert_refused(
            restart_1796411787(),
            [
                restart_block(
                    utc(2026, 12, 4, 19, 20, 0),
                    utc(2026, 12, 4, 20, 30, 0),
                    500,
                ),
                restart_block(
                    utc(2026, 12, 4, 20, 0, 0),
                    utc(2026, 12, 4, 21, 0, 0),
                    400,
                ),
            ],
            RESTART_BLOCKS_UNORDERED,
        )

    def test_a_mixed_violation_reports_the_sequence_refusal_first(self):
        # The README lists the refusals in the classifier's precedence: an
        # unordered pair is blocks-unordered even when a block also ends
        # outside the span.
        self.assert_refused(
            restart_1792959192(),
            [
                restart_block(
                    utc(2026, 10, 25, 20, 13, 12),
                    utc(2026, 10, 25, 22, 38, 39),
                    4475,
                ),
                restart_block(
                    utc(2026, 10, 25, 19, 0, 0),
                    utc(2026, 10, 25, 20, 0, 0),
                    100,
                ),
            ],
            RESTART_BLOCKS_UNORDERED,
        )


class RestartCrossMode(unittest.TestCase):
    """The other modes cannot select or write a reconciled restart record."""

    def test_the_live_records_are_reconcile_for_the_legacy_mode(self):
        for document in (
            restart_1796411787(),
            restart_1796172049(),
            restart_1794770213(),
            restart_1792959192(),
        ):
            with self.subTest(session=document["started_at"]):
                decision = classify_session(document)
                self.assertEqual(decision.classification, RECONCILE)
                self.assertIsNone(decision.repaired_wh)

    def test_the_document_scans_do_not_select_the_live_records(self):
        for document in (
            restart_1796411787(),
            restart_1796172049(),
            restart_1794770213(),
            restart_1792959192(),
        ):
            with self.subTest(session=document["started_at"]):
                self.assertFalse(epoch_candidate(document))
                self.assertFalse(suffix_candidate(document))
                self.assertFalse(partial_candidate(document))


class RestartTargetParsing(unittest.TestCase):
    """``--restart-dropped ID=START..END/WH[+…]``: one target, comma lists."""

    def test_one_target_parses_its_block(self):
        (target,) = parse_restart_targets(
            ["1796411787=2026-12-04T19:16:22Z..2026-12-05T00:52:51Z/10461"]
        )
        self.assertEqual(target.session_id, "1796411787")
        (block,) = target.blocks
        self.assertEqual(block.started_at, utc(2026, 12, 4, 19, 16, 22))
        self.assertEqual(block.ended_at, utc(2026, 12, 5, 0, 52, 51))
        self.assertEqual(block.wh, 10461.0)

    def test_the_documented_invocation_parses_to_the_four_targets(self):
        targets = parse_restart_targets(
            [
                "1796411787=2026-12-04T19:16:22Z..2026-12-05T00:52:51Z/10461,"
                "1796172049=2026-12-02T00:40:45Z..2026-12-02T01:50:36Z/2128,"
                "1794770213=2026-11-17T01:19:37Z..2026-11-17T02:23:32Z/1963,"
                "1792959192=started_at..2026-10-25T22:38:39Z/4475"
                "+2026-10-26T00:27:19Z..2026-10-26T01:55:17Z/2676"
                "+2026-10-26T01:55:19Z..2026-10-26T02:37:39Z/1288"
                "+2026-10-26T02:37:40Z..2026-10-26T03:28:58Z/1560"
            ]
        )
        self.assertEqual(
            [target.session_id for target in targets],
            [
                "1796411787",
                "1796172049",
                "1794770213",
                "1792959192",
            ],
        )
        self.assertEqual(
            [len(target.blocks) for target in targets], [1, 1, 1, 4]
        )
        self.assertEqual(targets[-1].blocks[0].started_at, "started_at")
        self.assertEqual(
            [block.wh for block in targets[-1].blocks], [4475.0, 2676.0, 1288.0, 1560.0]
        )

    def test_a_comma_list_and_repeated_flags_both_work(self):
        targets = parse_restart_targets(
            [
                "1=2026-12-04T19:16:22Z..2026-12-04T20:00:00Z/10,"
                "2=2026-12-04T19:16:22Z..2026-12-04T20:00:00Z/20",
                "3=2026-12-04T19:16:22Z..2026-12-04T20:00:00Z/30",
            ]
        )
        self.assertEqual([target.session_id for target in targets], ["1", "2", "3"])

    def test_surrounding_whitespace_is_stripped_from_every_part(self):
        (target,) = parse_restart_targets(
            [" 1796411787 = 2026-12-04T19:16:22Z .. 2026-12-05T00:52:51Z / 10461 "]
        )
        self.assertEqual(target.session_id, "1796411787")
        self.assertEqual(target.blocks[0].wh, 10461.0)

    def test_a_numeric_offset_parses_and_normalizes_to_utc(self):
        # A '+' also opens an offset, so the block splitter must not read
        # "+00:00" as a block separator.
        (target,) = parse_restart_targets(
            [
                "5=2026-12-04T19:16:22+00:00..2026-12-05T00:52:51+00:00/10"
                "+2026-12-05T01:10:00-07:00..2026-12-05T01:20:00-07:00/5"
            ]
        )
        self.assertEqual(len(target.blocks), 2)
        self.assertEqual(target.blocks[1].started_at, utc(2026, 12, 5, 8, 10, 0))

    def test_an_id_with_inner_whitespace_or_a_slash_is_rejected(self):
        for item in (
            "1796 411787=2026-12-04T19:16:22Z..2026-12-04T20:00:00Z/10",
            "a/b=2026-12-04T19:16:22Z..2026-12-04T20:00:00Z/10",
        ):
            with self.subTest(item=item):
                with self.assertRaises(ValueError) as raised:
                    parse_restart_targets([item])
                self.assertIn("session id must not contain", str(raised.exception))
                self.assertIn(item, str(raised.exception))

    def test_spaced_spellings_of_one_id_are_still_a_duplicate(self):
        with self.assertRaises(ValueError) as raised:
            parse_restart_targets(
                [
                    "5=2026-12-04T19:16:22Z..2026-12-04T20:00:00Z/10",
                    " 5 =2026-12-04T19:16:22Z..2026-12-04T20:00:00Z/20",
                ]
            )
        self.assertIn("duplicate target for session 5", str(raised.exception))

    def test_no_targets_is_an_empty_list(self):
        self.assertEqual(parse_restart_targets([]), [])

    def test_malformed_targets_are_rejected_with_the_item_named(self):
        cases = {
            "1796411787": "expected ID=START..END/WH",
            "1796411787=": "expected ID=START..END/WH",
            "=2026-12-04T19:16:22Z..2026-12-04T20:00:00Z/10": "expected ID=START..END/WH",
            "1796411787=2026-12-04T19:16:22Z/10": "expected START..END/WH",
            "1796411787=2026-12-04T19:16:22Z..2026-12-04T20:00:00Z": "expected START..END/WH",
            "1796411787=2026-12-04T19:16:22Z..2026-12-04T20:00:00Z/10/2": (
                "expected START..END/WH"
            ),
            "1796411787=nope..2026-12-04T20:00:00Z/10": "must be ISO-8601",
            "1796411787=0001-01-01T00:00:00+14:00..0001-01-02T00:00:00+14:00/5": (
                "must be ISO-8601"
            ),
            "1796411787=2026-12-04T19:16:22..2026-12-04T20:00:00Z/10": "explicit offset",
            "1796411787=2026-12-04T19:16:22Z..2026-12-04T20:00:00Z/abc": "must be a number",
            "1796411787=2026-12-04T19:16:22Z..2026-12-04T20:00:00Z/inf": "must be finite",
            "1796411787=2026-12-04T19:16:22Z..2026-12-04T20:00:00Z/nan": "must be finite",
            "1796411787=2026-12-04T19:16:22Z..2026-12-04T20:00:00Z/0": "must be positive",
            "1796411787=2026-12-04T19:16:22Z..2026-12-04T20:00:00Z/-1": "must be positive",
            "1796411787=2026-12-04T20:00:00Z..2026-12-04T19:16:22Z/10": (
                "strictly before its end"
            ),
            "1796411787=2026-12-04T19:16:22Z..2026-12-04T19:16:22Z/10": (
                "strictly before its end"
            ),
        }
        for item, message in cases.items():
            with self.subTest(item=item):
                with self.assertRaises(ValueError) as raised:
                    parse_restart_targets([item])
                self.assertIn(message, str(raised.exception))
                self.assertIn(item, str(raised.exception))

    def test_the_started_at_token_is_rejected_as_a_block_end(self):
        with self.assertRaises(ValueError) as raised:
            parse_restart_targets(
                ["1796411787=2026-12-04T19:16:22Z..started_at/10"]
            )
        self.assertIn("must be ISO-8601", str(raised.exception))

    def test_an_empty_item_is_rejected(self):
        valid = "1796411787=2026-12-04T19:16:22Z..2026-12-04T20:00:00Z/10"
        for value in ("", " ", f"{valid},", f",{valid}"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as raised:
                    parse_restart_targets([value])
                self.assertIn("empty target", str(raised.exception))


# The two live #266 records. Both misstate their own energy in ways no earlier
# mode names: 1795281665 stores an over-count whose interval sum is exact
# (the inverse of the legacy under-count), and 1796698797 stores a figure that
# reconciles with its intervals while the energy drawn during a gateway outage
# was never credited to either.
STALE_1795281665 = "1795281665"
STALE_ORIGINAL = 12261.16
STALE_SUM = 1.7289999999998145 + 5333.549999999999
OUTAGE_1796698797 = "1796698797"
OUTAGE_ORIGINAL = 2089.64
OUTAGE_INTERVAL = 2088.68
OUTAGE_ADD = 723.0
OUTAGE_FIRST_WH = 2088.6789000000003
OUTAGE_SECOND_WH = 0.9629999999999654
OUTAGE_SUM = OUTAGE_FIRST_WH + OUTAGE_SECOND_WH


def stale_restore_1795281665(wh=STALE_ORIGINAL):
    """The live #266 record: a stored 12.26 kWh above a 5.34 kWh interval sum.

    The watchdog restarted the charger gateway on 21 Nov and the charger
    restored *all* its counters from a ~9.5 h-old checkpoint, so the record was
    closed at 14890.8 Wh — 9557 Wh of which the counter had already carried —
    and ``--carried`` subtracted the previous session's 2629.64, leaving
    12261.16. The two intervals are the energy that was actually delivered.
    """
    return {
        "elapsed": 29061,
        "started_at": datetime(2026, 11, 21, 15, 1, 53, 941859, tzinfo=timezone.utc),
        "ended_at": datetime(2026, 11, 21, 23, 6, 14, 941859, tzinfo=timezone.utc),
        "wh": wh,
        "intervals": [
            {
                "started_at": datetime(
                    2026, 11, 21, 18, 46, 31, 529446, tzinfo=timezone.utc
                ),
                "ended_at": datetime(
                    2026, 11, 21, 18, 48, 29, 878554, tzinfo=timezone.utc
                ),
                "wh": 1.7289999999998145,
            },
            {
                "started_at": datetime(
                    2026, 11, 21, 20, 12, 37, 818113, tzinfo=timezone.utc
                ),
                "ended_at": datetime(
                    2026, 11, 21, 23, 6, 14, 941844, tzinfo=timezone.utc
                ),
                "wh": 5333.549999999999,
            },
        ],
    }


def outage_unticked_1796698797(wh=OUTAGE_SUM, first_wh=OUTAGE_FIRST_WH):
    """The live #266 record: a reconciling 2089.64 Wh that misses 723 Wh.

    The gateway went unreachable while charging and charging ended during the
    outage. History booked the counter's step across the gap (0.723 kWh); the
    session path measures charging-to-charging steps and closed the block on
    the recovering tick without credit, so both the figure and the first
    interval are 723 Wh short. The second, 0.963 Wh interval proves the block
    did not end with the outage.
    """
    return {
        "elapsed": 4091,
        "started_at": datetime(2026, 12, 8, 2, 27, 22, 259350, tzinfo=timezone.utc),
        "ended_at": datetime(2026, 12, 8, 13, 45, 2, 294324, tzinfo=timezone.utc),
        "counter_close_wh": 1851.104,
        "wh": wh,
        "intervals": [
            {
                "started_at": datetime(
                    2026, 12, 8, 2, 27, 22, 259367, tzinfo=timezone.utc
                ),
                "ended_at": datetime(
                    2026, 12, 8, 4, 8, 8, 509907, tzinfo=timezone.utc
                ),
                "wh": first_wh,
            },
            {
                "started_at": datetime(
                    2026, 12, 8, 13, 43, 54, 725864, tzinfo=timezone.utc
                ),
                "ended_at": datetime(
                    2026, 12, 8, 13, 45, 2, 294315, tzinfo=timezone.utc
                ),
                "wh": OUTAGE_SECOND_WH,
            },
        ],
    }


class StaleRestoreRepair(unittest.TestCase):
    """The stale-restore over-count (#266 § 1): the inverse of the legacy mode.

    The stored figure sits *above* an energy-complete interval list, past the
    web band, because the charger restored its counters from a stale
    checkpoint. The repair writes the exact interval sum; the aggregate is
    the phantom, not the list.
    """

    def test_the_live_1795281665_record_writes_the_interval_sum(self):
        decision = classify_stale_restore(stale_restore_1795281665(), STALE_ORIGINAL)
        self.assertEqual(decision.classification, STALE_WRITE)
        self.assertEqual(decision.stored_wh, STALE_ORIGINAL)
        self.assertAlmostEqual(decision.interval_sum, 5335.279, places=6)
        self.assertEqual(decision.original, STALE_ORIGINAL)
        self.assertEqual(decision.proposed_wh, decision.interval_sum)
        self.assertEqual(
            decision.proposed_wh,
            math.fsum(
                float(entry["wh"])
                for entry in stale_restore_1795281665()["intervals"]
            ),
        )

    def test_the_interval_sum_is_the_two_delivered_blocks(self):
        decision = classify_stale_restore(stale_restore_1795281665(), STALE_ORIGINAL)
        self.assertEqual(
            decision.interval_sum,
            math.fsum([1.7289999999998145, 5333.549999999999]),
        )
        # The 6.9 kWh phantom is not energy: 5335.279 Wh is past the band the
        # web computes from the stored figure.
        self.assertLess(
            decision.interval_sum,
            STALE_ORIGINAL - energy_tolerance(STALE_ORIGINAL),
        )

    def test_a_rerun_on_the_corrected_document_proposes_nothing(self):
        first = classify_stale_restore(stale_restore_1795281665(), STALE_ORIGINAL)
        document = stale_restore_1795281665(first.proposed_wh)
        rerun = classify_stale_restore(document, STALE_ORIGINAL)
        self.assertEqual(rerun.classification, STALE_CORRECTED)
        self.assertIsNone(rerun.proposed_wh)
        self.assertEqual(rerun.interval_sum, first.proposed_wh)

    def test_a_stored_figure_that_no_longer_matches_the_journal_is_changed(self):
        for wh in (13000.0, 14890.8):
            with self.subTest(wh=wh):
                decision = classify_stale_restore(
                    stale_restore_1795281665(wh), STALE_ORIGINAL
                )
                self.assertEqual(decision.classification, STALE_CHANGED)
                self.assertIsNone(decision.proposed_wh)

    def test_a_list_inside_the_web_band_of_the_stored_figure_is_refused(self):
        # The inverse of the legacy predicate: a sum that is not below the
        # stored figure past max(250 Wh, 2%) is not this over-count.
        for gap in (200.0, energy_tolerance(10000.0)):
            with self.subTest(gap=gap):
                original = math.fsum([10000.0, gap])
                document = session(original, [interval(10000.0)])
                decision = classify_stale_restore(document, original)
                self.assertEqual(decision.classification, STALE_NOT_SHAPE)
                self.assertIsNone(decision.proposed_wh)

    def test_a_sum_above_the_stored_figure_is_refused(self):
        document = session(1000.0, [interval(5000.0)])
        decision = classify_stale_restore(document, 1000.0)
        self.assertEqual(decision.classification, STALE_NOT_SHAPE)

    def test_the_shape_alone_does_not_identify_the_defect(self):
        """A short list satisfies the shape and reads ``write`` too.

        The shape is necessary, not sufficient. A read-only census of
        production ``sessions`` found four records with ``wh`` above their
        interval sum past the band, and all four classify ``write`` with their
        own stored figure: the target ``1795281665`` and three that must never
        be named — ``1795224371`` (the #254 epoch-partial repair, 21580.57
        over 17196.984), ``1794598243`` (13977.85 over 9446.787) and
        ``1792613313`` (10833.34 over 3134.83). The last three are short
        lists (#229/#254 classes) whose stored ``wh`` is the better figure,
        so naming them would discard 4.4–7.7 kWh of valid energy and the
        rerun would then read ``already-corrected``, hiding the mistake. This
        pin keeps that class from being re-discovered as a repair: the
        classifier stays as issue #266 specifies, and the operator's journal
        evidence is the sufficiency test.
        """
        records = (
            ("1795224371", 21580.57, 17196.984),
            ("1794598243", 13977.85, 9446.787),
            ("1792613313", 10833.34, 3134.83),
        )
        for session_id, stored_wh, interval_sum in records:
            with self.subTest(session_id=session_id):
                document = session(
                    stored_wh,
                    [
                        interval(interval_sum * 0.05),
                        interval(
                            interval_sum * 0.95, start=START + timedelta(hours=1)
                        ),
                    ],
                )
                decision = classify_stale_restore(document, stored_wh)
                self.assertEqual(decision.classification, STALE_WRITE)
                self.assertEqual(decision.original, stored_wh)
                self.assertEqual(decision.proposed_wh, decision.interval_sum)

    def test_an_unusable_or_unordered_interval_list_is_refused(self):
        cases = {}
        document = stale_restore_1795281665()
        document["intervals"] = None
        cases["none"] = document
        document = stale_restore_1795281665()
        document["intervals"] = []
        cases["empty"] = document
        document = stale_restore_1795281665()
        document["intervals"][1]["wh"] = 0
        cases["zero"] = document
        document = stale_restore_1795281665()
        document["intervals"][1]["started_at"] = document["intervals"][0][
            "ended_at"
        ] - timedelta(minutes=1)
        cases["overlap"] = document
        for name, document in cases.items():
            with self.subTest(case=name):
                decision = classify_stale_restore(document, STALE_ORIGINAL)
                self.assertEqual(decision.classification, STALE_NOT_SHAPE)
                self.assertIsNone(decision.proposed_wh)

    def test_an_unusable_stored_figure_is_refused(self):
        for wh in (None, "12261.16", math.inf, math.nan, True, -1):
            with self.subTest(wh=wh):
                decision = classify_stale_restore(
                    stale_restore_1795281665(wh), STALE_ORIGINAL
                )
                self.assertEqual(decision.classification, STALE_NOT_SHAPE)

    def test_a_missing_document_is_missing(self):
        decision = classify_stale_restore(None, STALE_ORIGINAL)
        self.assertEqual(decision.classification, STALE_MISSING)
        self.assertIsNone(decision.stored_wh)
        self.assertIsNone(decision.interval_sum)
        self.assertIsNone(decision.proposed_wh)

    def test_a_non_dict_document_is_changed(self):
        for document in ("sessions/1795281665", [1], 7):
            with self.subTest(document=document):
                decision = classify_stale_restore(document, STALE_ORIGINAL)
                self.assertEqual(decision.classification, STALE_CHANGED)

    def test_an_open_charging_block_is_refused(self):
        document = stale_restore_1795281665()
        document["open"] = True
        decision = classify_stale_restore(document, STALE_ORIGINAL)
        self.assertEqual(decision.classification, OPEN)
        self.assertIsNone(decision.proposed_wh)
        # Open wins over already-corrected: an open record is never written.
        corrected = stale_restore_1795281665(STALE_SUM)
        corrected["open"] = True
        self.assertEqual(
            classify_stale_restore(corrected, STALE_ORIGINAL).classification, OPEN
        )


class StaleRestoreTargetParsing(unittest.TestCase):
    """``--stale-restore ID=ORIGINAL``: one target, comma lists, refusals."""

    def test_one_target_parses_its_original(self):
        (target,) = parse_stale_targets(["1795281665=12261.16"])
        self.assertEqual(target.session_id, "1795281665")
        self.assertEqual(target.original, 12261.16)

    def test_a_comma_list_and_repeated_flags_both_work(self):
        targets = parse_stale_targets(
            ["1=2.5,2=3.5", "3=4.5"]
        )
        self.assertEqual([target.session_id for target in targets], ["1", "2", "3"])
        self.assertEqual([target.original for target in targets], [2.5, 3.5, 4.5])

    def test_surrounding_whitespace_is_stripped_from_every_part(self):
        (target,) = parse_stale_targets([" 1795281665 = 12261.16 "])
        self.assertEqual(target.session_id, "1795281665")
        self.assertEqual(target.original, 12261.16)

    def test_spaced_spellings_of_one_id_are_still_a_duplicate(self):
        with self.assertRaises(ValueError) as raised:
            parse_stale_targets(["5=1.5", " 5 =2.5"])
        self.assertIn("duplicate target for session 5", str(raised.exception))

    def test_no_targets_is_an_empty_list(self):
        self.assertEqual(parse_stale_targets([]), [])

    def test_malformed_targets_are_rejected_with_the_item_named(self):
        cases = {
            "1795281665": "expected ID=ORIGINAL",
            "1795281665=": "expected ID=ORIGINAL",
            "=12261.16": "expected ID=ORIGINAL",
            "1795281665=12261.16/2": "expected ID=ORIGINAL",
            "1795281665=abc": "must be a number",
            "1795281665=inf": "must be finite",
            "1795281665=nan": "must be finite",
            "1795281665=0": "must be positive",
            "1795281665=-1": "must be positive",
        }
        for item, message in cases.items():
            with self.subTest(item=item):
                with self.assertRaises(ValueError) as raised:
                    parse_stale_targets([item])
                self.assertIn(message, str(raised.exception))
                self.assertIn(item, str(raised.exception))

    def test_an_id_with_inner_whitespace_or_a_slash_is_rejected(self):
        for item in ("17 95281665=1.5", "a/b=1.5"):
            with self.subTest(item=item):
                with self.assertRaises(ValueError) as raised:
                    parse_stale_targets([item])
                self.assertIn("session id must not contain", str(raised.exception))

    def test_an_empty_item_names_the_stale_flag(self):
        for value in ("", " ", ",", "1795281665=1.5,"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as raised:
                    parse_stale_targets([value])
                self.assertIn("empty target in --stale-restore", str(raised.exception))


class OutageUntickedRepair(unittest.TestCase):
    """The outage-unticked shortfall (#266 § 2): a reconciling record short.

    The stored figure equals its interval sum, so every earlier mode prices it
    and moves on; the energy drawn during the gateway outage is simply absent
    from both. The repair adds the journalled step to the figure and to the one
    interval the evidenced figure names.
    """

    def test_the_live_1796698797_record_writes_the_figure_and_its_interval(self):
        document = outage_unticked_1796698797()
        decision = classify_outage_unticked(
            document, OUTAGE_ORIGINAL, OUTAGE_INTERVAL, OUTAGE_ADD
        )
        self.assertEqual(decision.classification, OUTAGE_WRITE)
        self.assertEqual(decision.stored_wh, OUTAGE_SUM)
        self.assertAlmostEqual(decision.interval_sum, OUTAGE_SUM, places=6)
        self.assertEqual(decision.matched, 0)
        self.assertEqual(decision.matched_wh, OUTAGE_FIRST_WH)
        self.assertAlmostEqual(decision.proposed_wh, 2812.6419, places=6)
        self.assertEqual(decision.proposed_wh, OUTAGE_SUM + OUTAGE_ADD)
        self.assertAlmostEqual(decision.proposed_interval_wh, 2811.6789, places=6)
        self.assertEqual(decision.proposed_interval_wh, OUTAGE_FIRST_WH + OUTAGE_ADD)
        self.assertEqual(len(decision.proposed_intervals), 2)
        self.assertEqual(
            decision.proposed_intervals[0]["wh"], OUTAGE_FIRST_WH + OUTAGE_ADD
        )
        # Every other interval is carried through verbatim.
        self.assertEqual(decision.proposed_intervals[1], document["intervals"][1])
        self.assertEqual(
            decision.proposed_intervals[1]["wh"], OUTAGE_SECOND_WH
        )

    def test_classification_does_not_mutate_the_stored_document(self):
        # The stored interval dicts are carried through, so a copy of the
        # matched entry must be the only interval the decision rewrites.
        document = outage_unticked_1796698797()
        classify_outage_unticked(
            document, OUTAGE_ORIGINAL, OUTAGE_INTERVAL, OUTAGE_ADD
        )
        self.assertEqual(document, outage_unticked_1796698797())

    def test_the_interval_match_is_at_journal_precision(self):
        decision = classify_outage_unticked(
            outage_unticked_1796698797(), OUTAGE_ORIGINAL, 2088.6789, OUTAGE_ADD
        )
        self.assertEqual(decision.classification, OUTAGE_WRITE)
        self.assertEqual(decision.matched, 0)

    def test_a_rerun_on_the_corrected_document_proposes_nothing(self):
        document = outage_unticked_1796698797()
        first = classify_outage_unticked(
            document, OUTAGE_ORIGINAL, OUTAGE_INTERVAL, OUTAGE_ADD
        )
        document["wh"] = first.proposed_wh
        document["intervals"] = list(first.proposed_intervals)
        rerun = classify_outage_unticked(
            document, OUTAGE_ORIGINAL, OUTAGE_INTERVAL, OUTAGE_ADD
        )
        self.assertEqual(rerun.classification, OUTAGE_CORRECTED)
        self.assertIsNone(rerun.proposed_wh)
        self.assertIsNone(rerun.proposed_intervals)

    def test_the_rerun_recognises_the_write_for_any_named_add(self):
        # The corrected state is the write's own artefacts — the list
        # reconciles with the stored wh and exactly one interval carries
        # INTERVAL + ADD — not "%g(stored) == %g(ORIGINAL + ADD)": 723.004
        # writes wh 2812.6459, whose %g reads 2812.65 while ORIGINAL + ADD
        # still reads 2812.64, so the aggregate comparison alone reported the
        # repaired record not-outage-unticked.
        for add in (OUTAGE_ADD, 723.004, 722.996):
            with self.subTest(add=add):
                document = outage_unticked_1796698797()
                first = classify_outage_unticked(
                    document, OUTAGE_ORIGINAL, OUTAGE_INTERVAL, add
                )
                self.assertEqual(first.classification, OUTAGE_WRITE)
                document["wh"] = first.proposed_wh
                document["intervals"] = list(first.proposed_intervals)
                rerun = classify_outage_unticked(
                    document, OUTAGE_ORIGINAL, OUTAGE_INTERVAL, add
                )
                self.assertEqual(rerun.classification, OUTAGE_CORRECTED)
                self.assertIsNone(rerun.proposed_wh)
                self.assertIsNone(rerun.proposed_intervals)

    def test_a_stored_figure_that_no_longer_matches_the_journal_is_changed(self):
        document = outage_unticked_1796698797()
        decision = classify_outage_unticked(
            document, 9999.0, OUTAGE_INTERVAL, OUTAGE_ADD
        )
        self.assertEqual(decision.classification, OUTAGE_CHANGED)
        self.assertIsNone(decision.proposed_wh)
        self.assertEqual(decision.matched, 0)

    def test_a_record_that_does_not_reconcile_is_refused(self):
        document = outage_unticked_1796698797()
        document["wh"] = OUTAGE_SUM + 1
        decision = classify_outage_unticked(
            document, OUTAGE_SUM + 1, OUTAGE_INTERVAL, OUTAGE_ADD
        )
        self.assertEqual(decision.classification, OUTAGE_NOT_SHAPE)
        self.assertIsNone(decision.proposed_wh)

    def test_no_interval_at_the_evidenced_figure_is_refused(self):
        decision = classify_outage_unticked(
            outage_unticked_1796698797(), OUTAGE_ORIGINAL, 1234.5, OUTAGE_ADD
        )
        self.assertEqual(decision.classification, OUTAGE_NOT_SHAPE)
        self.assertIsNone(decision.proposed_wh)

    def test_more_than_one_interval_at_the_evidenced_figure_is_ambiguous(self):
        document = outage_unticked_1796698797(
            wh=2088.6789 + 2088.6789 + OUTAGE_SECOND_WH,
            first_wh=2088.6789,
        )
        document["intervals"].insert(
            1, {"started_at": document["intervals"][0]["ended_at"],
                "ended_at": document["intervals"][1]["started_at"],
                "wh": 2088.6789}
        )
        decision = classify_outage_unticked(
            document, document["wh"], 2088.6789, OUTAGE_ADD
        )
        self.assertEqual(decision.classification, OUTAGE_AMBIGUOUS)
        self.assertIsNone(decision.proposed_wh)

    def test_an_unusable_or_unordered_interval_list_is_refused(self):
        cases = {}
        document = outage_unticked_1796698797()
        document["intervals"] = None
        cases["none"] = document
        document = outage_unticked_1796698797()
        document["intervals"] = []
        cases["empty"] = document
        document = outage_unticked_1796698797()
        document["intervals"][1]["wh"] = 0
        cases["zero"] = document
        document = outage_unticked_1796698797()
        document["intervals"][1]["started_at"] = document["intervals"][0][
            "ended_at"
        ] - timedelta(minutes=1)
        cases["overlap"] = document
        for name, document in cases.items():
            with self.subTest(case=name):
                decision = classify_outage_unticked(
                    document, OUTAGE_ORIGINAL, OUTAGE_INTERVAL, OUTAGE_ADD
                )
                self.assertEqual(decision.classification, OUTAGE_NOT_SHAPE)
                self.assertIsNone(decision.proposed_wh)

    def test_a_missing_document_is_missing(self):
        decision = classify_outage_unticked(
            None, OUTAGE_ORIGINAL, OUTAGE_INTERVAL, OUTAGE_ADD
        )
        self.assertEqual(decision.classification, OUTAGE_MISSING)
        self.assertIsNone(decision.stored_wh)
        self.assertIsNone(decision.proposed_wh)

    def test_a_non_dict_document_is_changed(self):
        for document in ("sessions/1796698797", [1], 7):
            with self.subTest(document=document):
                decision = classify_outage_unticked(
                    document, OUTAGE_ORIGINAL, OUTAGE_INTERVAL, OUTAGE_ADD
                )
                self.assertEqual(decision.classification, OUTAGE_CHANGED)

    def test_an_open_charging_block_is_refused(self):
        document = outage_unticked_1796698797()
        document["open"] = True
        decision = classify_outage_unticked(
            document, OUTAGE_ORIGINAL, OUTAGE_INTERVAL, OUTAGE_ADD
        )
        self.assertEqual(decision.classification, OPEN)
        self.assertIsNone(decision.proposed_wh)
        self.assertIsNone(decision.proposed_intervals)


class OutageUntickedTargetParsing(unittest.TestCase):
    """``--outage-unticked ID=ORIGINAL/INTERVAL/ADD``: one target, refusals."""

    def test_one_target_parses_its_three_figures(self):
        (target,) = parse_outage_targets(["1796698797=2089.64/2088.68/723.0"])
        self.assertEqual(target.session_id, "1796698797")
        self.assertEqual(target.original, 2089.64)
        self.assertEqual(target.interval_wh, 2088.68)
        self.assertEqual(target.add, 723.0)

    def test_a_comma_list_and_repeated_flags_both_work(self):
        targets = parse_outage_targets(["1=10/9/1,2=20/19/1", "3=30/29/1"])
        self.assertEqual([target.session_id for target in targets], ["1", "2", "3"])

    def test_surrounding_whitespace_is_stripped_from_every_part(self):
        (target,) = parse_outage_targets(
            [" 1796698797 = 2089.64 / 2088.68 / 723.0 "]
        )
        self.assertEqual(target.session_id, "1796698797")
        self.assertEqual(target.add, 723.0)

    def test_spaced_spellings_of_one_id_are_still_a_duplicate(self):
        with self.assertRaises(ValueError) as raised:
            parse_outage_targets(["5=10/9/1", " 5 =20/19/1"])
        self.assertIn("duplicate target for session 5", str(raised.exception))

    def test_no_targets_is_an_empty_list(self):
        self.assertEqual(parse_outage_targets([]), [])

    def test_malformed_targets_are_rejected_with_the_item_named(self):
        cases = {
            "1796698797": "expected ID=ORIGINAL/INTERVAL/ADD",
            "1796698797=": "expected ID=ORIGINAL/INTERVAL/ADD",
            "=10/9/1": "expected ID=ORIGINAL/INTERVAL/ADD",
            "1796698797=10/9": "expected ID=ORIGINAL/INTERVAL/ADD",
            "1796698797=10/9/1/2": "expected ID=ORIGINAL/INTERVAL/ADD",
            "1796698797=abc/9/1": "must be numbers",
            "1796698797=10/abc/1": "must be numbers",
            "1796698797=10/9/abc": "must be numbers",
            "1796698797=inf/9/1": "must be finite",
            "1796698797=10/9/nan": "must be finite",
            "1796698797=0/9/1": "must be positive",
            "1796698797=10/0/1": "must be positive",
            "1796698797=10/9/0": "must be positive",
            "1796698797=10/9/-1": "must be positive",
        }
        for item, message in cases.items():
            with self.subTest(item=item):
                with self.assertRaises(ValueError) as raised:
                    parse_outage_targets([item])
                self.assertIn(message, str(raised.exception))
                self.assertIn(item, str(raised.exception))

    def test_an_id_with_inner_whitespace_or_a_slash_is_rejected(self):
        for item in ("17 96698797=10/9/1", "a/b=10/9/1"):
            with self.subTest(item=item):
                with self.assertRaises(ValueError) as raised:
                    parse_outage_targets([item])
                self.assertIn("session id must not contain", str(raised.exception))

    def test_an_empty_item_names_the_outage_flag(self):
        for value in ("", " ", ",", "1796698797=10/9/1,"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as raised:
                    parse_outage_targets([value])
                self.assertIn(
                    "empty target in --outage-unticked", str(raised.exception)
                )


class StaleRestoreOutageCrossMode(unittest.TestCase):
    """No earlier mode names either #266 record."""

    def test_the_stale_restore_record_is_intervals_short_for_the_legacy_mode(self):
        decision = classify_session(stale_restore_1795281665())
        self.assertEqual(decision.classification, INTERVALS_SHORT)
        self.assertIsNone(decision.repaired_wh)

    def test_the_outage_record_reconciles_for_the_legacy_mode(self):
        decision = classify_session(outage_unticked_1796698797())
        self.assertEqual(decision.classification, RECONCILE)
        self.assertIsNone(decision.repaired_wh)

    def test_the_epoch_scans_do_not_select_either_record(self):
        for document in (
            stale_restore_1795281665(),
            outage_unticked_1796698797(),
        ):
            with self.subTest(session=document["started_at"]):
                self.assertFalse(epoch_candidate(document))
                self.assertFalse(suffix_candidate(document))
                self.assertFalse(partial_candidate(document))


if __name__ == "__main__":
    unittest.main()
