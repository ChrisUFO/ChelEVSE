"""CLI write-contract tests for ``repair_session_wh.py`` (#195, #229, #242, #254).

The out-of-repo fake-Firestore smoke, ported in-repo against
``pi/tests/fakes.py``: this is a production-write tool, so its write
contract is pinned here — dry-run writes nothing, ``--apply`` touches only
the ``wh`` field through single-field ``update()`` (never ``set()``), a
rerun finds nothing to repair, and every refusal path exits non-zero
without building a client. The era bound (``--before``) and the
GAC-vs-bridge-key project refusal are pinned end to end for the legacy mode,
and the carried mode (``--carried``, #229) is pinned to the same contract
plus its own: it bypasses ``--before``, reports the evidencing figures, and
writes nothing on a second run. The epoch-only mode (``--epoch-only``, #242)
carries that same contract to the inverse defect: the named id's ``wh`` alone
is updated to the interval sum, a changed or non-shape document is reported
and never written, and the rerun is ``already-corrected`` with ``0 to write``.
The epoch-suffix mode (``--epoch-suffix``, #255) is the same contract for the
split post-clear epoch, plus the tail column that names the matched trailing
run and its ``ambiguous-boundary`` refusal. The epoch-partial mode
(``--epoch-partial``, #254) carries it to the boot-truncated earlier epoch:
PRIOR plus the later epoch's exact energy, written only while the earlier
intervals sum below PRIOR.
"""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import repair_session_wh as cli  # noqa: E402
from fakes import FakeCollection, FakeDB  # noqa: E402

UTC = timezone.utc
# The default --before: the instant the Pi restarted onto the #195 bridge.
DEPLOY = datetime(2026, 11, 20, 18, 41, 52, tzinfo=UTC)
PRE_FIX_END = datetime(2026, 11, 19, 6, 30, tzinfo=UTC)  # strictly before it
POST_FIX_END = datetime(2026, 11, 20, 19, 12, tzinfo=UTC)  # after it
# A carried-counter record (#229) closed long after every bound the legacy
# mode could be given for the pre-#195 era.
CARRIED_END = datetime(2026, 11, 24, 20, 22, tzinfo=UTC)


class RepairDB(FakeDB):
    """The fake plus the ``project`` attribute the report header reads."""

    project = "chelevse-test"


def undercount(ended_at):
    """The 15956-vs-48038 document shape, closed at ``ended_at``.

    Post-#195 this exact shape is the reset-to-exactly-0 corner (a list
    legitimately exceeding wh); pre-#195 it is the undercount the tool
    exists to repair. Only the close instant separates them.
    """
    start = ended_at - timedelta(hours=4)
    span = timedelta(minutes=30)
    return {
        "started_at": start,
        "ended_at": ended_at,
        "wh": 15956,
        "intervals": [
            {"started_at": start, "ended_at": start + span, "wh": 24019.0},
            {
                "started_at": start + timedelta(hours=2),
                "ended_at": start + timedelta(hours=2) + span,
                "wh": 24019.0,
            },
        ],
    }


def seeded_db():
    """One eligible legacy document and one post-bound lookalike."""
    return RepairDB(
        {
            "sessions": {
                "s_legacy": undercount(PRE_FIX_END),
                "s_post": undercount(POST_FIX_END),
            }
        }
    )


def carried_doc(wh, interval_total=5300.0, ended_at=CARRIED_END):
    """One carried-counter record (#229): the stored ``wh`` includes the
    previous session's energy, and the interval list is a cross-check only."""
    start = ended_at - timedelta(hours=4)
    return {
        "started_at": start,
        "ended_at": ended_at,
        "wh": wh,
        "intervals": [
            {
                "started_at": start,
                "ended_at": start + timedelta(minutes=30),
                "wh": interval_total,
            }
        ],
    }


# The seven records' invocation, as the operator pastes it (the subset the
# fake stores is in CARRIED_IN_DB).
CARRIED_TARGETS = ",".join(
    [
        "1793445062=12197.2/12194.7",
        "1793541882=7237.31/7226.82",
        "1795281665=14890.8/2629.64",
        "1795341292=14893.5/14890.8",
        "1795443319=7323.35/7320.45",
        "1795512899=11390.1/11143.5",
        "1795687051=15923.2/15285.9",
    ]
)
CARRIED_IN_DB = (
    "1793445062",
    "1795281665",
    "1795512899",
)


def carried_db():
    """The three stored carried shapes: a 2.5 Wh top-up, the re-run trap and
    the issue's own record."""
    return RepairDB(
        {
            "sessions": {
                "1793445062": carried_doc(12197.2, interval_total=2.5),
                "1795281665": carried_doc(14890.8),
                "1795512899": carried_doc(11390.1, interval_total=5400.0),
            }
        }
    )


# The live #242 record: sessions/1795538823 closed on 26 Nov 2026 with two
# observed blocks (the first closed 24 Nov 17:16:03Z, the second opened
# 26 Nov 00:50:14Z). The journal shows the later block opening on a cleared
# counter (``baseline 0 Wh``) but no boot line between the blocks, and leaves
# same plug-in versus an unobserved replug open; a bridge boot in the idle gap
# is one reproducer of that shape, not a journalled event. Its stored ``wh`` is
# the later block's cumulative; the earlier 887.6863 Wh epoch is in the
# interval list only.
EPOCH_START = datetime(2026, 11, 24, 16, 47, 3, 236642, tzinfo=UTC)
EPOCH_FIRST_START = datetime(2026, 11, 24, 16, 47, 2, 100000, tzinfo=UTC)
EPOCH_FIRST_END = datetime(2026, 11, 24, 17, 16, 3, 236000, tzinfo=UTC)
EPOCH_SECOND_START = datetime(2026, 11, 26, 0, 50, 14, 7000, tzinfo=UTC)
EPOCH_END = datetime(2026, 11, 26, 9, 7, 7, 542194, tzinfo=UTC)
EPOCH_TARGET = "1795538823=15285.9/887.686"
EPOCH_SUM = 887.6863 + 15285.94


def epoch_doc(wh=15285.94):
    """The live #242 document: ``wh`` is the later epoch's cumulative."""
    return {
        "started_at": EPOCH_START,
        "ended_at": EPOCH_END,
        "wh": wh,
        "elapsed": 29809,
        "counter_close_wh": 15285.94,
        "intervals": [
            {
                "started_at": EPOCH_FIRST_START,
                "ended_at": EPOCH_FIRST_END,
                "wh": 887.6863,
            },
            {
                "started_at": EPOCH_SECOND_START,
                "ended_at": EPOCH_END,
                "wh": 15285.94,
            },
        ],
    }


def epoch_db(wh=15285.94):
    return RepairDB({"sessions": {"1795538823": epoch_doc(wh)}})


# The live #255 record: sessions/1795978254 closed 30 Nov 2026 23:59:59Z. A
# counter cleared in the 17.39 h idle gap (iv1 closed 20:59:16Z; iv2 opened
# 14:22:27Z the next day on a cleared counter, so the epoch boundary is
# iv1 │ iv2) and the post-clear epoch then continued across a 4.58 h pause on
# the *carried* counter (iv3 opened 23:59:48Z on baseline 9211 Wh). The record
# therefore closed once per block and the pre-#245 merge kept the last
# cumulative: the stored ``wh`` is iv2 + iv3, and iv1 is the earlier epoch.
# The middle journal line (9210.58 Wh) is intra-epoch corroboration
# (9210.577 + 0.54 = 9211.117), not PRIOR.
SUFFIX_START = datetime(2026, 11, 29, 18, 50, 54, 675000, tzinfo=UTC)
SUFFIX_IV1_START = datetime(2026, 11, 29, 18, 50, 51, tzinfo=UTC)
SUFFIX_IV1_END = datetime(2026, 11, 29, 20, 59, 16, tzinfo=UTC)
SUFFIX_IV2_START = datetime(2026, 11, 30, 14, 22, 27, tzinfo=UTC)
SUFFIX_IV2_END = datetime(2026, 11, 30, 19, 25, 4, tzinfo=UTC)
SUFFIX_IV3_START = datetime(2026, 11, 30, 23, 59, 48, tzinfo=UTC)
SUFFIX_IV3_END = datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC)
SUFFIX_END = datetime(2026, 11, 30, 23, 59, 59, 270000, tzinfo=UTC)
SUFFIX_TARGET = "1795978254=9211.12/3951.91"
SUFFIX_SUM = 3951.91 + 9210.577 + 0.54


def suffix_doc(wh=9211.117, intervals=None):
    """The live #255 document: ``wh`` is the post-clear epoch's closing
    cumulative, and the list holds the earlier epoch then that epoch's two
    blocks."""
    return {
        "started_at": SUFFIX_START,
        "ended_at": SUFFIX_END,
        "wh": wh,
        "elapsed": 18162,
        "counter_close_wh": None,
        "intervals": (
            [
                {
                    "started_at": SUFFIX_IV1_START,
                    "ended_at": SUFFIX_IV1_END,
                    "wh": 3951.91,
                },
                {
                    "started_at": SUFFIX_IV2_START,
                    "ended_at": SUFFIX_IV2_END,
                    "wh": 9210.577,
                },
                {
                    "started_at": SUFFIX_IV3_START,
                    "ended_at": SUFFIX_IV3_END,
                    "wh": 0.54,
                },
            ]
            if intervals is None
            else intervals
        ),
    }


def suffix_db(wh=9211.117):
    return RepairDB({"sessions": {"1795978254": suffix_doc(wh)}})


# The live #254 record: sessions/1795224371 closed 21 Nov 2026 13:40:51.531Z.
# The counter opened cleared at 01:26:07Z and epoch 1 closed at its full
# cumulative 5211.95 Wh, but two mid-charge boots (baselines 485, then 4405)
# left only the post-boot 828.364 Wh in the interval list. Epoch 2 opened
# cleared at 04:48:43Z with no ``vehicle gone`` between, and the pre-#245
# merge fused it into the same id with ``max(wh)``: the stored ``wh`` is epoch
# 2's own energy and epoch 1's recorded figure survives only in the journal.
PARTIAL_START = datetime(2026, 11, 21, 1, 26, 11, 680000, tzinfo=UTC)
PARTIAL_IV1_START = datetime(2026, 11, 21, 3, 49, 11, tzinfo=UTC)
PARTIAL_IV1_END = datetime(2026, 11, 21, 4, 15, 28, tzinfo=UTC)
PARTIAL_IV2_START = datetime(2026, 11, 21, 4, 48, 43, tzinfo=UTC)
PARTIAL_END = datetime(2026, 11, 21, 13, 40, 51, 531000, tzinfo=UTC)
PARTIAL_TARGET = "1795224371=16368.6/5211.95"
PARTIAL_LATER = 16368.62
PARTIAL_SUM = 828.364 + PARTIAL_LATER
PARTIAL_TARGET_WH = 5211.95 + PARTIAL_LATER


def partial_doc(wh=PARTIAL_LATER):
    """The live #254 document: ``wh`` is epoch 2's own energy."""
    return {
        "started_at": PARTIAL_START,
        "ended_at": PARTIAL_END,
        "wh": wh,
        "elapsed": 31926,
        "counter_close_wh": None,
        "intervals": [
            {
                "started_at": PARTIAL_IV1_START,
                "ended_at": PARTIAL_IV1_END,
                "wh": 828.364,
            },
            {
                "started_at": PARTIAL_IV2_START,
                "ended_at": PARTIAL_END,
                "wh": PARTIAL_LATER,
            },
        ],
    }


def partial_db(wh=PARTIAL_LATER):
    return RepairDB({"sessions": {"1795224371": partial_doc(wh)}})


class RejectedDocument:
    """A document reference whose one write the server refuses."""

    def __init__(self, document):
        self._document = document

    def update(self, data, option=None):
        raise RuntimeError("503 The service is currently unavailable.")


class RejectedCollection(FakeCollection):
    """The fake collection, refusing writes to the ids in ``db.rejected``."""

    def document(self, doc_id):
        if doc_id in self._db.rejected:
            return RejectedDocument(super().document(doc_id))
        return super().document(doc_id)


class OneWriteRejectedDB(RepairDB):
    """The fake plus a settable set of ids whose ``update()`` is rejected."""

    def __init__(self, data, rejected=()):
        super().__init__(data)
        self.rejected = set(rejected)

    def collection(self, name):
        return RejectedCollection(self, name)


def all_carried_db(rejected=()):
    """All seven records, each still holding its evidenced original."""
    targets = cli.parse_args(["--carried", CARRIED_TARGETS]).carried
    return OneWriteRejectedDB(
        {"sessions": {t.session_id: carried_doc(t.original) for t in targets}},
        rejected,
    )


def write_key(directory, name="service-account.json", project="chelevse-test"):
    """A real key file on disk, so the CLI's ``is_file()`` checks pass."""
    path = Path(directory) / name
    path.write_text(json.dumps({"project_id": project}))
    return path


def run_cli(argv, db, key):
    """``main(argv)`` against the fake client; captured stdout and code."""
    out = io.StringIO()
    with (
        redirect_stdout(out),
        mock.patch.object(cli, "resolve_service_account_key", return_value=key),
        mock.patch.object(cli, "make_client", return_value=db),
    ):
        code = cli.main(argv)
    return code, out.getvalue()


class WriteContract(unittest.TestCase):
    """Dry-run writes nothing; --apply writes only wh via update(); rerun 0."""

    def setUp(self):
        self.db = seeded_db()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.key = write_key(tmp.name)

    def test_dry_run_writes_nothing(self):
        code, out = run_cli(["--dry-run"], self.db, self.key)
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn("DRY RUN", out)

    def test_apply_writes_only_wh_of_eligible_documents_via_update(self):
        code, _ = run_cli(["--apply"], self.db, self.key)
        self.assertEqual(code, 0)
        self.assertTrue(self.db.writes)
        for kind, collection, doc_id, data, merge in self.db.writes:
            self.assertEqual(kind, "update", f"a {kind}() was issued")
            self.assertEqual(collection, "sessions")
            self.assertEqual(set(data), {"wh"})
            self.assertEqual(data["wh"], 48038.0)
        self.assertEqual({w[2] for w in self.db.writes}, {"s_legacy"})
        # The stored document keeps every other field exactly as it was.
        self.assertEqual(self.db.data["sessions"]["s_legacy"]["wh"], 48038.0)
        self.assertEqual(
            self.db.data["sessions"]["s_legacy"]["intervals"],
            undercount(PRE_FIX_END)["intervals"],
        )

    def test_the_post_bound_document_is_never_written_in_either_mode(self):
        for argv in ([], ["--apply"]):
            with self.subTest(mode=argv or "dry-run"):
                db = seeded_db()
                code, out = run_cli(argv, db, self.key)
                self.assertEqual(code, 0)
                self.assertNotIn("s_post", {w[2] for w in db.writes})
                self.assertEqual(db.data["sessions"]["s_post"]["wh"], 15956)
                self.assertIn("after-bound", out)
                self.assertIn("1 after-bound", out)

    def test_rerun_finds_nothing_to_repair(self):
        run_cli(["--apply"], self.db, self.key)
        after_first = list(self.db.writes)
        code, out = run_cli(["--apply"], self.db, self.key)
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, after_first)
        self.assertIn("0 repaired", out)

    def test_missing_key_refusal_exits_1_in_both_modes(self):
        missing = self.key.parent / "absent.json"
        for argv in ([], ["--apply"]):
            with self.subTest(mode=argv or "dry-run"):
                err = io.StringIO()
                with (
                    redirect_stderr(err),
                    mock.patch.object(
                        cli, "resolve_service_account_key", return_value=missing
                    ),
                ):
                    code = cli.main(argv)
                self.assertEqual(code, 1)
                self.assertIn("no service-account key", err.getvalue())
                self.assertEqual(self.db.writes, [])

    def test_apply_refusal_names_the_apply_mode(self):
        err = io.StringIO()
        with (
            redirect_stderr(err),
            mock.patch.object(
                cli,
                "resolve_service_account_key",
                return_value=self.key.parent / "absent.json",
            ),
        ):
            code = cli.main(["--apply"])
        self.assertEqual(code, 1)
        self.assertIn("--apply refused", err.getvalue())

    def test_the_report_names_the_era_bound(self):
        _, out = run_cli([], self.db, self.key)
        self.assertIn("era bound: sessions ended strictly before", out)
        self.assertIn("2026-11-20T18:41:52", out)

    def test_an_open_document_is_reported_and_never_written(self):
        # A checkpointed, still-open block (#263) must never be repaired, even
        # though its shape is the legacy undercount.
        db = seeded_db()
        db.data["sessions"]["s_legacy"]["open"] = True
        for argv in ([], ["--apply"]):
            with self.subTest(mode=argv or "dry-run"):
                code, out = run_cli(argv, db, self.key)
                self.assertEqual(code, 0)
                self.assertEqual(db.writes, [])
                self.assertIn(f"{'s_legacy':<20} {'open':<20}", out)
                self.assertIn("1 open", out)
                self.assertEqual(db.data["sessions"]["s_legacy"]["wh"], 15956)

    def test_the_report_shows_each_rows_ended_era(self):
        # The dry-run table is the approval gate: every row carries the
        # ended_at era the bound judged it by, n/a when the document has
        # nothing parseable (a live session).
        db = RepairDB(
            {
                "sessions": {
                    "s_legacy": undercount(PRE_FIX_END),
                    "s_post": undercount(POST_FIX_END),
                    "s_live": {
                        "started_at": POST_FIX_END - timedelta(hours=1),
                        "wh": 15956,
                        "intervals": undercount(PRE_FIX_END)["intervals"],
                    },
                }
            }
        )
        code, out = run_cli([], db, self.key)
        self.assertEqual(code, 0)
        self.assertIn(
            f"{'s_legacy':<20} {'repair':<20} {'2026-11-19 06:30Z':<17} "
            f"{'15956.0':>12} {'48038.0':>13} {'48038.0':>12}",
            out,
        )
        self.assertIn(
            f"{'s_post':<20} {'after-bound':<20} {'2026-11-20 19:12Z':<17} "
            f"{'15956.0':>12} {'n/a':>13} {'-':>12}",
            out,
        )
        self.assertIn(
            f"{'s_live':<20} {'after-bound':<20} {'n/a':<17} "
            f"{'15956.0':>12} {'n/a':>13} {'-':>12}",
            out,
        )


class CarriedWriteContract(unittest.TestCase):
    """--carried (#229): dry run writes nothing, --apply writes only wh.

    The evidence-tied contract: a write is proposed only while the stored
    ``wh`` still equals the journal's recorded figure, so the second run of
    the same invocation proposes nothing.
    """

    def setUp(self):
        self.db = carried_db()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.key = write_key(tmp.name)

    def test_the_dry_run_writes_nothing_and_prints_the_figures(self):
        code, out = run_cli(
            ["--carried", "1795281665=14890.8/2629.64"], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn("DRY RUN", out)
        self.assertIn("carried mode: 1 named session(s)", out)
        self.assertIn("--before does not apply", out)
        # Stored wh, interval sum, baseline, original, proposed wh, verdict.
        self.assertIn(
            f"{'1795281665':<20} {'write':<18} {'14890.8':>12} "
            f"{'5300.00':>12} {'2629.64':>10} {'14890.80':>10} {'12261.16':>12}",
            out,
        )
        self.assertIn("1 to write", out)

    def test_apply_writes_only_wh_of_the_named_ids(self):
        code, _ = run_cli(["--apply", "--carried", CARRIED_TARGETS], self.db, self.key)
        self.assertEqual(code, 0)
        self.assertEqual({w[2] for w in self.db.writes}, set(CARRIED_IN_DB))
        for kind, collection, _doc_id, data, _merge in self.db.writes:
            self.assertEqual(kind, "update", f"a {kind}() was issued")
            self.assertEqual(collection, "sessions")
            self.assertEqual(set(data), {"wh"})
        written = {w[2]: w[3]["wh"] for w in self.db.writes}
        self.assertAlmostEqual(written["1795281665"], 12261.16, places=6)
        self.assertAlmostEqual(written["1795512899"], 246.6, places=6)
        self.assertAlmostEqual(written["1793445062"], 2.5, places=6)
        # Every other field — the interval list included — is untouched.
        self.assertEqual(
            self.db.data["sessions"]["1795281665"]["intervals"],
            carried_doc(14890.8)["intervals"],
        )

    def test_an_open_named_document_is_reported_and_never_written(self):
        self.db.data["sessions"]["1795281665"]["open"] = True
        for apply in (False, True):
            with self.subTest(mode="apply" if apply else "dry-run"):
                argv = ["--carried", "1795281665=14890.8/2629.64"]
                if apply:
                    argv.insert(0, "--apply")
                code, out = run_cli(argv, self.db, self.key)
                self.assertEqual(code, 0)
                self.assertEqual(self.db.writes, [])
                self.assertIn(f"{'1795281665':<20} {'open':<18}", out)
                self.assertIn("0 applied" if apply else "0 to write", out)
                # The refusal is named, like the epoch modes' own breakdown.
                self.assertIn("1 skipped (1 open, 0 already-corrected", out)

    def test_a_corrected_document_is_reported_and_not_rewritten(self):
        self.db.data["sessions"]["1795281665"]["wh"] = 14890.8 - 2629.64
        code, out = run_cli(
            ["--apply", "--carried", "1795281665=14890.8/2629.64"],
            self.db,
            self.key,
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn("already-corrected", out)
        self.assertIn("summary: 0 applied, 0 failed, 1 skipped", out)

    def test_a_changed_document_is_reported_and_not_written(self):
        self.db.data["sessions"]["1795512899"]["wh"] = 11390.0
        code, out = run_cli(
            ["--apply", "--carried", "1795512899=11390.1/11143.5"],
            self.db,
            self.key,
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertEqual(self.db.data["sessions"]["1795512899"]["wh"], 11390.0)
        self.assertIn("changed", out)

    def test_carried_bypasses_the_before_bound(self):
        # Every carried record closed after the #195 bound, so the legacy
        # mode would file it after-bound and never write it.
        legacy = carried_db()
        code, out = run_cli(["--apply"], legacy, self.key)
        self.assertEqual(code, 0)
        self.assertEqual(legacy.writes, [])
        self.assertIn("after-bound", out)
        # The carried mode ignores the bound (and says so) and writes.
        code, out = run_cli(
            ["--apply", "--carried", "1795281665=14890.8/2629.64"],
            self.db,
            self.key,
        )
        self.assertEqual(code, 0)
        self.assertEqual({w[2] for w in self.db.writes}, {"1795281665"})
        self.assertNotIn("era bound:", out)
        self.assertIn("--before does not apply", out)

    def test_an_explicit_before_bound_is_ignored_too(self):
        # An explicit bound is ignored in either direction: a legacy-era bound
        # that would exclude the record and one that would include it.
        for bound in ("2020-01-01T00:00:00Z", "2026-12-01T00:00:00Z"):
            with self.subTest(bound=bound):
                db = carried_db()
                code, out = run_cli(
                    [
                        "--apply",
                        "--before",
                        bound,
                        "--carried",
                        "1795281665=14890.8/2629.64",
                    ],
                    db,
                    self.key,
                )
                self.assertEqual(code, 0)
                self.assertEqual({w[2] for w in db.writes}, {"1795281665"})
                self.assertNotIn("era bound:", out)

    def test_a_second_run_proposes_nothing(self):
        run_cli(["--apply", "--carried", CARRIED_TARGETS], self.db, self.key)
        first_run = list(self.db.writes)
        code, out = run_cli(
            ["--apply", "--carried", CARRIED_TARGETS], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, first_run)
        self.assertIn(
            "summary: 0 applied, 0 failed, 7 skipped "
            "(0 open, 3 already-corrected, 0 changed, 4 missing)",
            out,
        )
        for doc_id in CARRIED_IN_DB:
            self.assertIn(f"{doc_id:<20} {'already-corrected':<18}", out)

    def test_a_named_absent_document_is_reported_not_written(self):
        code, out = run_cli(
            ["--apply", "--carried", "1790000000=100.0/90.0"], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn(f"{'1790000000':<20} {'missing':<18} {'n/a':>12}", out)

    def test_a_write_failure_is_reported_and_exits_1(self):
        self.db.fail_writes = True
        code, out = run_cli(
            ["--apply", "--carried", "1795281665=14890.8/2629.64"],
            self.db,
            self.key,
        )
        self.assertEqual(code, 1)
        self.assertIn("FAILED sessions/1795281665", out)
        self.assertIn("1 write(s) failed", out)

    def test_a_mid_run_failure_reports_the_outcome_and_the_rerun_writes_it(self):
        # Six writes land and one is rejected: the summary must report that
        # outcome, not restate the seven-row pre-write plan, and the re-run
        # must write only the id that failed.
        db = all_carried_db(rejected={"1793541882"})
        code, out = run_cli(["--apply", "--carried", CARRIED_TARGETS], db, self.key)
        self.assertEqual(code, 1)
        self.assertIn("FAILED sessions/1793541882", out)
        self.assertIn("summary: 6 applied, 1 failed, 0 skipped", out)
        self.assertNotIn("7 to write", out)
        self.assertEqual(len(db.writes), 6)
        self.assertEqual(db.data["sessions"]["1793541882"]["wh"], 7237.31)

        db.rejected.clear()
        code, out = run_cli(["--apply", "--carried", CARRIED_TARGETS], db, self.key)
        self.assertEqual(code, 0)
        self.assertIn("summary: 1 applied, 0 failed, 6 skipped", out)
        self.assertEqual([write[2] for write in db.writes[6:]], ["1793541882"])

    def test_the_missing_key_refusal_applies_to_the_carried_mode(self):
        missing = self.key.parent / "absent.json"
        for argv in (
            ["--carried", "1795281665=14890.8/2629.64"],
            ["--apply", "--carried", "1795281665=14890.8/2629.64"],
        ):
            with self.subTest(mode="apply" if argv[0] == "--apply" else "dry-run"):
                err = io.StringIO()
                with (
                    redirect_stderr(err),
                    mock.patch.object(
                        cli, "resolve_service_account_key", return_value=missing
                    ),
                ):
                    code = cli.main(argv)
                self.assertEqual(code, 1)
                self.assertIn("no service-account key", err.getvalue())
                self.assertEqual(
                    "--apply refused" in err.getvalue(), argv[0] == "--apply"
                )
                self.assertEqual(self.db.writes, [])


class EpochOnlyWriteContract(unittest.TestCase):
    """--epoch-only (#242): dry run writes nothing, --apply writes only wh.

    The same evidence-tied contract as the carried mode: the stored ``wh``
    must still equal the journal's recorded figure (ORIGINAL) and the list
    must be the evidenced epoch-only shape, so the second run of the same
    invocation proposes nothing.
    """

    def setUp(self):
        self.db = epoch_db()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.key = write_key(tmp.name)

    def test_the_dry_run_writes_nothing_and_prints_the_figures(self):
        code, out = run_cli(["--epoch-only", EPOCH_TARGET], self.db, self.key)
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn("DRY RUN", out)
        self.assertIn("epoch-only mode: 1 named session(s)", out)
        self.assertIn("--before does not apply", out)
        # Session, verdict, stored wh, interval sum, prior, original, proposed.
        self.assertIn(
            f"{'1795538823':<20} {'write':<18} {'15285.94':>12} "
            f"{'16173.63':>12} {'887.69':>10} {'15285.90':>10} {'16173.63':>12}",
            out,
        )
        self.assertIn("1 to write", out)

    def test_apply_writes_only_wh_of_the_named_id(self):
        before = epoch_doc()
        code, _ = run_cli(["--apply", "--epoch-only", EPOCH_TARGET], self.db, self.key)
        self.assertEqual(code, 0)
        self.assertEqual([write[2] for write in self.db.writes], ["1795538823"])
        kind, collection, _doc_id, data, _merge = self.db.writes[0]
        self.assertEqual(kind, "update", f"a {kind}() was issued")
        self.assertEqual(collection, "sessions")
        self.assertEqual(set(data), {"wh"})
        self.assertAlmostEqual(data["wh"], EPOCH_SUM, places=6)
        stored = self.db.data["sessions"]["1795538823"]
        self.assertAlmostEqual(stored["wh"], EPOCH_SUM, places=6)
        # Every other field is untouched — intervals, elapsed, the span, the
        # counter provenance.
        for field in (
            "started_at",
            "ended_at",
            "elapsed",
            "intervals",
            "counter_close_wh",
        ):
            with self.subTest(field=field):
                self.assertEqual(stored[field], before[field])

    def test_a_second_run_proposes_nothing(self):
        run_cli(["--apply", "--epoch-only", EPOCH_TARGET], self.db, self.key)
        first_run = list(self.db.writes)
        code, out = run_cli(
            ["--apply", "--epoch-only", EPOCH_TARGET], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, first_run)
        self.assertIn(
            "summary: 0 applied, 0 failed, 1 skipped "
            "(0 open, 1 already-corrected, 0 changed, 0 missing, 0 not-epoch-only)",
            out,
        )
        code, out = run_cli(["--epoch-only", EPOCH_TARGET], self.db, self.key)
        self.assertEqual(code, 0)
        self.assertIn("already-corrected", out)
        self.assertIn("0 to write", out)

    def test_a_changed_document_is_reported_and_not_written(self):
        self.db.data["sessions"]["1795538823"]["wh"] = 15000.0
        code, out = run_cli(
            ["--apply", "--epoch-only", EPOCH_TARGET], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertEqual(self.db.data["sessions"]["1795538823"]["wh"], 15000.0)
        self.assertIn("changed", out)

    def test_a_named_absent_document_is_reported_not_written(self):
        code, out = run_cli(
            ["--apply", "--epoch-only", "1790000000=100.0/90.0"], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn(f"{'1790000000':<20} {'missing':<18} {'n/a':>12}", out)

    def test_a_document_changed_after_classification_is_not_overwritten(self):
        # A bridge close/merge can replace the named document between the
        # classification read and the update. The write is conditioned on the
        # classified snapshot's update_time, so it must fail rather than
        # install the old interval sum over the newer aggregate.
        real_collect = cli.collect_epoch
        retained = []

        def collect_then_replace(target_db, targets):
            rows, preconditions = real_collect(target_db, targets)
            retained.append(preconditions)
            target_db.collection("sessions").document("1795538823").set(
                {"wh": 17000.0, "counter_close_wh": 17000.0}, merge=True
            )
            return rows, preconditions

        with mock.patch.object(cli, "collect_epoch", side_effect=collect_then_replace):
            code, out = run_cli(
                ["--apply", "--epoch-only", EPOCH_TARGET], self.db, self.key
            )
        # The classified snapshot's version is retained for the write...
        self.assertEqual(set(retained[0]), {"1795538823"})
        # ...and that precondition refuses it. Without it the write would hit
        # the "no snapshot version" fallback, whose failure line satisfies the
        # counts below just as well, so name the arm that has to have run.
        self.assertIn(
            "FAILED sessions/1795538823: Failed precondition: "
            "the document changed since it was read",
            out,
        )
        self.assertEqual(code, 1)
        self.assertIn("0 applied, 1 failed", out)
        self.assertEqual(
            [write for write in self.db.writes if write[0] == "update"], []
        )
        stored = self.db.data["sessions"]["1795538823"]
        self.assertEqual(stored["wh"], 17000.0)
        self.assertEqual(stored["counter_close_wh"], 17000.0)

    def test_a_write_failure_is_reported_and_the_rerun_writes_it(self):
        self.db.fail_writes = True
        code, out = run_cli(
            ["--apply", "--epoch-only", EPOCH_TARGET], self.db, self.key
        )
        self.assertEqual(code, 1)
        self.assertIn("FAILED sessions/1795538823", out)
        self.assertIn("1 write(s) failed", out)
        self.assertEqual(self.db.data["sessions"]["1795538823"]["wh"], 15285.94)

        self.db.fail_writes = False
        code, out = run_cli(
            ["--apply", "--epoch-only", EPOCH_TARGET], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertIn("summary: 1 applied, 0 failed, 0 skipped", out)
        self.assertAlmostEqual(
            self.db.data["sessions"]["1795538823"]["wh"], EPOCH_SUM, places=6
        )

    def test_epoch_only_bypasses_the_before_bound(self):
        # The record closed after the #195 bound, so the legacy mode would
        # file it after-bound and never write it.
        legacy = epoch_db()
        code, out = run_cli(["--apply"], legacy, self.key)
        self.assertEqual(code, 0)
        self.assertEqual(legacy.writes, [])
        self.assertIn("after-bound", out)
        # An explicit bound is ignored too, and the mode says so.
        for bound in ("2020-01-01T00:00:00Z", "2026-12-01T00:00:00Z"):
            with self.subTest(bound=bound):
                db = epoch_db()
                code, out = run_cli(
                    ["--apply", "--before", bound, "--epoch-only", EPOCH_TARGET],
                    db,
                    self.key,
                )
                self.assertEqual(code, 0)
                self.assertEqual({write[2] for write in db.writes}, {"1795538823"})
                self.assertNotIn("era bound:", out)
                self.assertIn("--before does not apply", out)

    def test_the_missing_key_refusal_applies_to_the_epoch_mode(self):
        missing = self.key.parent / "absent.json"
        for argv in (
            ["--epoch-only", EPOCH_TARGET],
            ["--apply", "--epoch-only", EPOCH_TARGET],
        ):
            with self.subTest(mode="apply" if argv[0] == "--apply" else "dry-run"):
                err = io.StringIO()
                with (
                    redirect_stderr(err),
                    mock.patch.object(
                        cli, "resolve_service_account_key", return_value=missing
                    ),
                ):
                    code = cli.main(argv)
                self.assertEqual(code, 1)
                self.assertIn("no service-account key", err.getvalue())
                self.assertEqual(
                    "--apply refused" in err.getvalue(), argv[0] == "--apply"
                )
                self.assertEqual(self.db.writes, [])


class EpochSuffixWriteContract(unittest.TestCase):
    """--epoch-suffix (#255): dry run writes nothing, --apply writes only wh.

    The epoch-only contract carried to the split post-clear epoch: the stored
    ``wh`` must still equal ORIGINAL and exactly one split of the interval list
    must match the journal's PRIOR/ORIGINAL, so a second run of the same
    invocation proposes nothing.
    """

    def setUp(self):
        self.db = suffix_db()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.key = write_key(tmp.name)

    def test_the_dry_run_writes_nothing_and_prints_the_figures_and_tail(self):
        code, out = run_cli(["--epoch-suffix", SUFFIX_TARGET], self.db, self.key)
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn("DRY RUN", out)
        self.assertIn("epoch-suffix mode: 1 named session(s)", out)
        self.assertIn("--before does not apply", out)
        self.assertIn("tail", out)
        # Session, verdict, stored wh, interval sum, prior, original, proposed,
        # and the selected trailing run (count and the instant it begins).
        self.assertIn(
            f"{'1795978254':<20} {'write':<18} {'9211.117':>12} "
            f"{'13163.03':>12} {'3951.91':>10} {'9211.12':>10} {'13163.03':>12} "
            f"{'2 from 2026-11-30T14:22:27Z':>27}",
            out,
        )
        self.assertIn("1 to write", out)

    def test_apply_writes_only_wh_of_the_named_id(self):
        before = suffix_doc()
        code, out = run_cli(
            ["--apply", "--epoch-suffix", SUFFIX_TARGET], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual([write[2] for write in self.db.writes], ["1795978254"])
        kind, collection, _doc_id, data, _merge = self.db.writes[0]
        self.assertEqual(kind, "update", f"a {kind}() was issued")
        self.assertEqual(collection, "sessions")
        self.assertEqual(set(data), {"wh"})
        self.assertAlmostEqual(data["wh"], SUFFIX_SUM, places=6)
        stored = self.db.data["sessions"]["1795978254"]
        self.assertAlmostEqual(stored["wh"], SUFFIX_SUM, places=6)
        # Every other field is untouched — intervals, elapsed, the span, the
        # counter provenance.
        for field in (
            "started_at",
            "ended_at",
            "elapsed",
            "intervals",
            "counter_close_wh",
        ):
            with self.subTest(field=field):
                self.assertEqual(stored[field], before[field])
        self.assertIn(
            "applied sessions/1795978254: wh 9211.117 -> 13163.03", out
        )

    def test_a_second_run_proposes_nothing(self):
        run_cli(["--apply", "--epoch-suffix", SUFFIX_TARGET], self.db, self.key)
        first_run = list(self.db.writes)
        code, out = run_cli(
            ["--apply", "--epoch-suffix", SUFFIX_TARGET], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, first_run)
        self.assertIn(
            "summary: 0 applied, 0 failed, 1 skipped "
            "(0 open, 1 already-corrected, 0 changed, 0 missing, 0 not-epoch-suffix, "
            "0 ambiguous-boundary)",
            out,
        )
        code, out = run_cli(["--epoch-suffix", SUFFIX_TARGET], self.db, self.key)
        self.assertEqual(code, 0)
        self.assertIn("already-corrected", out)
        self.assertIn("0 to write", out)

    def test_a_changed_document_is_reported_and_not_written(self):
        self.db.data["sessions"]["1795978254"]["wh"] = 15000.0
        code, out = run_cli(
            ["--apply", "--epoch-suffix", SUFFIX_TARGET], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertEqual(self.db.data["sessions"]["1795978254"]["wh"], 15000.0)
        self.assertIn("changed", out)

    def test_a_named_absent_document_is_reported_not_written(self):
        code, out = run_cli(
            ["--apply", "--epoch-suffix", "1790000000=100.0/90.0"],
            self.db,
            self.key,
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn(f"{'1790000000':<20} {'missing':<18} {'n/a':>12}", out)

    def test_a_document_changed_after_classification_is_not_overwritten(self):
        # The suffix mode writes through the same conditioned update as the
        # epoch mode: the classified snapshot's update_time is the
        # compare-and-set token, so a bridge close or merge in between fails
        # the write instead of installing the old interval sum.
        real_collect = cli.collect_suffix
        retained = []

        def collect_then_replace(target_db, targets):
            rows, preconditions = real_collect(target_db, targets)
            retained.append(preconditions)
            target_db.collection("sessions").document("1795978254").set(
                {"wh": 14000.0, "counter_close_wh": 14000.0}, merge=True
            )
            return rows, preconditions

        with mock.patch.object(cli, "collect_suffix", side_effect=collect_then_replace):
            code, out = run_cli(
                ["--apply", "--epoch-suffix", SUFFIX_TARGET], self.db, self.key
            )
        self.assertEqual(set(retained[0]), {"1795978254"})
        self.assertIn(
            "FAILED sessions/1795978254: Failed precondition: "
            "the document changed since it was read",
            out,
        )
        self.assertEqual(code, 1)
        self.assertIn("0 applied, 1 failed", out)
        self.assertEqual([write for write in self.db.writes if write[0] == "update"], [])
        stored = self.db.data["sessions"]["1795978254"]
        self.assertEqual(stored["wh"], 14000.0)
        self.assertEqual(stored["counter_close_wh"], 14000.0)

    def test_an_ambiguous_split_is_reported_and_writes_nothing(self):
        # Two splits match at journal precision: a sub-granularity 0.001 Wh
        # interval before iv2 moves neither the suffix nor the prefix at %g.
        db = RepairDB(
            {
                "sessions": {
                    "1795978254": suffix_doc(
                        intervals=[
                            {
                                "started_at": SUFFIX_IV1_START,
                                "ended_at": SUFFIX_IV1_END,
                                "wh": 3951.91,
                            },
                            {
                                "started_at": SUFFIX_IV2_START,
                                "ended_at": SUFFIX_IV2_START + timedelta(seconds=30),
                                "wh": 0.001,
                            },
                            {
                                "started_at": SUFFIX_IV2_START + timedelta(minutes=1),
                                "ended_at": SUFFIX_IV2_END,
                                "wh": 9210.577,
                            },
                            {
                                "started_at": SUFFIX_IV3_START,
                                "ended_at": SUFFIX_IV3_END,
                                "wh": 0.54,
                            },
                        ]
                    )
                }
            }
        )
        for argv in (
            ["--epoch-suffix", SUFFIX_TARGET],
            ["--apply", "--epoch-suffix", SUFFIX_TARGET],
        ):
            with self.subTest(mode="apply" if argv[0] == "--apply" else "dry-run"):
                code, out = run_cli(argv, db, self.key)
                self.assertEqual(code, 0)
                self.assertIn("ambiguous-boundary", out)
                self.assertEqual(db.writes, [])
                self.assertEqual(db.data["sessions"]["1795978254"]["wh"], 9211.117)

    def test_epoch_suffix_bypasses_the_before_bound(self):
        # The record closed after the default #195 bound, and the shared
        # run_named seam never reads args.before: an explicit bound — past or
        # future — must not turn the #255 record into a silent skip.
        for bound in ("2020-01-01T00:00:00Z", "2026-12-01T00:00:00Z"):
            with self.subTest(bound=bound):
                db = suffix_db()
                code, out = run_cli(
                    ["--apply", "--before", bound, "--epoch-suffix", SUFFIX_TARGET],
                    db,
                    self.key,
                )
                self.assertEqual(code, 0)
                self.assertEqual([write[2] for write in db.writes], ["1795978254"])
                kind, _collection, _doc_id, data, _merge = db.writes[0]
                self.assertEqual(kind, "update", f"a {kind}() was issued")
                self.assertEqual(set(data), {"wh"})
                self.assertAlmostEqual(data["wh"], SUFFIX_SUM, places=6)
                self.assertNotIn("era bound:", out)
                self.assertIn("--before does not apply", out)


class EpochPartialWriteContract(unittest.TestCase):
    """--epoch-partial (#254): dry run writes nothing, --apply writes only wh.

    The boot-truncated earlier epoch: the stored ``wh`` must still equal the
    last interval (ORIGINAL) and the earlier intervals must sum *below* the
    journal's PRIOR, so the write replaces the later epoch's energy with PRIOR
    plus that energy and a second run proposes nothing.
    """

    def setUp(self):
        self.db = partial_db()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.key = write_key(tmp.name)

    def test_the_dry_run_writes_nothing_and_prints_the_figures(self):
        code, out = run_cli(["--epoch-partial", PARTIAL_TARGET], self.db, self.key)
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn("DRY RUN", out)
        self.assertIn("epoch-partial mode: 1 named session(s)", out)
        self.assertIn("--before does not apply", out)
        # Session, verdict, stored wh, interval sum, prior, original, proposed.
        self.assertIn(
            f"{'1795224371':<20} {'write':<18} {'16368.62':>12} "
            f"{'17196.98':>12} {'5211.95':>10} {'16368.60':>10} {'21580.57':>12}",
            out,
        )
        self.assertIn("1 to write", out)

    def test_apply_writes_only_wh_of_the_named_id(self):
        before = partial_doc()
        code, out = run_cli(
            ["--apply", "--epoch-partial", PARTIAL_TARGET], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual([write[2] for write in self.db.writes], ["1795224371"])
        kind, collection, _doc_id, data, _merge = self.db.writes[0]
        self.assertEqual(kind, "update", f"a {kind}() was issued")
        self.assertEqual(collection, "sessions")
        self.assertEqual(set(data), {"wh"})
        self.assertAlmostEqual(data["wh"], PARTIAL_TARGET_WH, places=6)
        stored = self.db.data["sessions"]["1795224371"]
        self.assertAlmostEqual(stored["wh"], PARTIAL_TARGET_WH, places=6)
        # Every other field is untouched — intervals, elapsed, the span, the
        # counter provenance.
        for field in (
            "started_at",
            "ended_at",
            "elapsed",
            "intervals",
            "counter_close_wh",
        ):
            with self.subTest(field=field):
                self.assertEqual(stored[field], before[field])
        self.assertIn("applied sessions/1795224371: wh 16368.62 -> 21580.57", out)

    def test_a_second_run_proposes_nothing(self):
        run_cli(["--apply", "--epoch-partial", PARTIAL_TARGET], self.db, self.key)
        first_run = list(self.db.writes)
        code, out = run_cli(
            ["--apply", "--epoch-partial", PARTIAL_TARGET], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, first_run)
        self.assertIn(
            "summary: 0 applied, 0 failed, 1 skipped "
            "(0 open, 1 already-corrected, 0 changed, 0 missing, 0 not-epoch-partial)",
            out,
        )
        code, out = run_cli(["--epoch-partial", PARTIAL_TARGET], self.db, self.key)
        self.assertEqual(code, 0)
        self.assertIn("already-corrected", out)
        self.assertIn("0 to write", out)

    def test_a_changed_document_is_reported_and_not_written(self):
        self.db.data["sessions"]["1795224371"]["wh"] = 15000.0
        code, out = run_cli(
            ["--apply", "--epoch-partial", PARTIAL_TARGET], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertEqual(self.db.data["sessions"]["1795224371"]["wh"], 15000.0)
        self.assertIn("changed", out)

    def test_a_named_absent_document_is_reported_not_written(self):
        code, out = run_cli(
            ["--apply", "--epoch-partial", "1790000000=100.0/90.0"],
            self.db,
            self.key,
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn(f"{'1790000000':<20} {'missing':<18} {'n/a':>12}", out)

    def test_a_document_changed_after_classification_is_not_overwritten(self):
        # The partial mode writes through the shared conditioned update: the
        # classified snapshot's update_time is the compare-and-set token, so a
        # bridge close or merge in between fails the write instead of
        # installing the old figure.
        real_collect = cli.collect_partial
        retained = []

        def collect_then_replace(target_db, targets):
            rows, preconditions = real_collect(target_db, targets)
            retained.append(preconditions)
            target_db.collection("sessions").document("1795224371").set(
                {"wh": 17000.0, "counter_close_wh": 17000.0}, merge=True
            )
            return rows, preconditions

        with mock.patch.object(cli, "collect_partial", side_effect=collect_then_replace):
            code, out = run_cli(
                ["--apply", "--epoch-partial", PARTIAL_TARGET], self.db, self.key
            )
        self.assertEqual(set(retained[0]), {"1795224371"})
        self.assertIn(
            "FAILED sessions/1795224371: Failed precondition: "
            "the document changed since it was read",
            out,
        )
        self.assertEqual(code, 1)
        self.assertIn("0 applied, 1 failed", out)
        self.assertEqual([write for write in self.db.writes if write[0] == "update"], [])
        stored = self.db.data["sessions"]["1795224371"]
        self.assertEqual(stored["wh"], 17000.0)
        self.assertEqual(stored["counter_close_wh"], 17000.0)

    def test_epoch_partial_bypasses_the_before_bound(self):
        for bound in ("2020-01-01T00:00:00Z", "2026-12-01T00:00:00Z"):
            with self.subTest(bound=bound):
                db = partial_db()
                code, out = run_cli(
                    ["--apply", "--before", bound, "--epoch-partial", PARTIAL_TARGET],
                    db,
                    self.key,
                )
                self.assertEqual(code, 0)
                self.assertEqual([write[2] for write in db.writes], ["1795224371"])
                self.assertNotIn("era bound:", out)
                self.assertIn("--before does not apply", out)


class EpochPartialArgumentContract(unittest.TestCase):
    """argparse: the epoch-partial mode's exit-2 refusals."""

    def test_an_epoch_partial_target_parses_into_the_args(self):
        args = cli.parse_args(["--epoch-partial", PARTIAL_TARGET])
        self.assertEqual(
            [(t.session_id, t.original, t.prior) for t in args.epoch_partial],
            [("1795224371", 16368.6, 5211.95)],
        )
        self.assertEqual(args.carried, [])
        self.assertEqual(args.epoch_only, [])
        self.assertEqual(args.epoch_suffix, [])

    def test_epoch_partial_is_mutually_exclusive_with_each_other_named_mode(self):
        for argv in (
            ["--epoch-partial", PARTIAL_TARGET, "--epoch-only", EPOCH_TARGET],
            ["--epoch-partial", PARTIAL_TARGET, "--epoch-suffix", SUFFIX_TARGET],
            ["--carried", "1795512899=11390.1/11143.5", "--epoch-partial", PARTIAL_TARGET],
        ):
            with self.subTest(argv=argv):
                err = io.StringIO()
                with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
                    cli.parse_args(argv)
                self.assertEqual(raised.exception.code, 2)
                self.assertIn("not allowed with argument", err.getvalue())

    def test_a_malformed_epoch_partial_target_exits_2_with_the_item_named(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
            cli.parse_args(["--epoch-partial", "1795224371=16368.6"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("expected ID=ORIGINAL/PRIOR", err.getvalue())
        self.assertIn("1795224371=16368.6", err.getvalue())

    def test_an_empty_epoch_partial_item_names_the_partial_flag(self):
        for value in ("", "   ", ",", f"{PARTIAL_TARGET},"):
            with self.subTest(value=value):
                err = io.StringIO()
                with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
                    cli.parse_args(["--epoch-partial", value])
                self.assertEqual(raised.exception.code, 2)
                self.assertIn("error: empty target in --epoch-partial", err.getvalue())

    def test_no_epoch_partial_targets_leaves_the_legacy_mode(self):
        self.assertEqual(cli.parse_args([]).epoch_partial, [])


class EpochSuffixArgumentContract(unittest.TestCase):
    """argparse: the epoch-suffix mode's exit-2 refusals."""

    def test_an_epoch_suffix_target_parses_into_the_args(self):
        args = cli.parse_args(["--epoch-suffix", SUFFIX_TARGET])
        self.assertEqual(
            [(t.session_id, t.original, t.prior) for t in args.epoch_suffix],
            [("1795978254", 9211.12, 3951.91)],
        )
        self.assertEqual(args.carried, [])
        self.assertEqual(args.epoch_only, [])

    def test_epoch_suffix_and_epoch_only_are_mutually_exclusive(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
            cli.parse_args(
                [
                    "--epoch-suffix",
                    SUFFIX_TARGET,
                    "--epoch-only",
                    EPOCH_TARGET,
                ]
            )
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("not allowed with argument", err.getvalue())

    def test_epoch_suffix_and_carried_are_mutually_exclusive(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
            cli.parse_args(
                [
                    "--carried",
                    "1795512899=11390.1/11143.5",
                    "--epoch-suffix",
                    SUFFIX_TARGET,
                ]
            )
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("not allowed with argument", err.getvalue())

    def test_a_malformed_epoch_suffix_target_exits_2_with_the_item_named(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
            cli.parse_args(["--epoch-suffix", "1795978254=9211.12"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("expected ID=ORIGINAL/PRIOR", err.getvalue())
        self.assertIn("1795978254=9211.12", err.getvalue())

    def test_an_empty_epoch_suffix_item_names_the_suffix_flag(self):
        for value in ("", "   ", ",", f"{SUFFIX_TARGET},"):
            with self.subTest(value=value):
                err = io.StringIO()
                with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
                    cli.parse_args(["--epoch-suffix", value])
                self.assertEqual(raised.exception.code, 2)
                self.assertIn("error: empty target in --epoch-suffix", err.getvalue())

    def test_the_epoch_only_empty_item_still_names_its_own_flag(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
            cli.parse_args(["--epoch-only", ""])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("error: empty target in --epoch-only", err.getvalue())

    def test_no_epoch_suffix_targets_leaves_the_legacy_mode(self):
        self.assertEqual(cli.parse_args([]).epoch_suffix, [])


class EpochOnlyArgumentContract(unittest.TestCase):
    """argparse: the epoch mode's exit-2 refusals."""

    def test_an_epoch_target_parses_into_the_args(self):
        args = cli.parse_args(["--epoch-only", EPOCH_TARGET])
        self.assertEqual(
            [(t.session_id, t.original, t.prior) for t in args.epoch_only],
            [("1795538823", 15285.9, 887.686)],
        )
        self.assertEqual(args.carried, [])

    def test_carried_and_epoch_only_are_mutually_exclusive(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
            cli.parse_args(
                [
                    "--carried",
                    "1795512899=11390.1/11143.5",
                    "--epoch-only",
                    EPOCH_TARGET,
                ]
            )
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("not allowed with argument", err.getvalue())

    def test_a_malformed_epoch_target_exits_2_with_the_item_named(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
            cli.parse_args(["--epoch-only", "1795538823=15285.9"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("expected ID=ORIGINAL/PRIOR", err.getvalue())
        self.assertIn("1795538823=15285.9", err.getvalue())

    def test_a_duplicate_epoch_target_exits_2(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
            cli.parse_args(["--epoch-only", EPOCH_TARGET, "--epoch-only", EPOCH_TARGET])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("duplicate target for session 1795538823", err.getvalue())

    def test_no_epoch_targets_leaves_the_legacy_mode(self):
        self.assertEqual(cli.parse_args([]).epoch_only, [])


class ArgumentContract(unittest.TestCase):
    """argparse: the exit-2 refusals and the --before bound."""

    def test_unknown_flag_exits_2(self):
        with self.assertRaises(SystemExit) as raised, redirect_stderr(io.StringIO()):
            cli.parse_args(["--wet-run"])
        self.assertEqual(raised.exception.code, 2)

    def test_abbreviated_flag_exits_2(self):
        with self.assertRaises(SystemExit) as raised, redirect_stderr(io.StringIO()):
            cli.parse_args(["--app"])
        self.assertEqual(raised.exception.code, 2)

    def test_conflicting_modes_exit_2(self):
        with self.assertRaises(SystemExit) as raised, redirect_stderr(io.StringIO()):
            cli.parse_args(["--dry-run", "--apply"])
        self.assertEqual(raised.exception.code, 2)

    def test_malformed_before_exits_2(self):
        with self.assertRaises(SystemExit) as raised, redirect_stderr(io.StringIO()):
            cli.parse_args(["--before", "yesterday"])
        self.assertEqual(raised.exception.code, 2)

    def test_the_default_bound_is_the_deploy_instant(self):
        self.assertEqual(cli.DEFAULT_BEFORE, "2026-11-20T18:41:52Z")
        args = cli.parse_args([])
        self.assertEqual(args.before, DEPLOY.timestamp() * 1000.0)
        self.assertEqual(
            args.before, cli.parse_args(["--before", cli.DEFAULT_BEFORE]).before
        )

    def test_an_explicit_bound_parses_to_epoch_ms(self):
        args = cli.parse_args(["--before", "2026-11-01T00:00:00Z"])
        self.assertEqual(
            args.before, datetime(2026, 11, 1, tzinfo=UTC).timestamp() * 1000.0
        )

    def test_no_carried_targets_leaves_the_legacy_mode(self):
        self.assertEqual(cli.parse_args([]).carried, [])

    def test_a_carried_target_parses_into_the_args(self):
        args = cli.parse_args(
            [
                "--carried",
                "1795512899=11390.1/11143.5, 1793445062=12197.2/12194.7",
            ]
        )
        self.assertEqual(
            [(t.session_id, t.original, t.baseline) for t in args.carried],
            [
                ("1795512899", 11390.1, 11143.5),
                ("1793445062", 12197.2, 12194.7),
            ],
        )

    def test_a_malformed_carried_target_exits_2_with_the_item_named(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
            cli.parse_args(["--carried", "1795512899=11390.1"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("expected ID=ORIGINAL/BASELINE", err.getvalue())
        self.assertIn("1795512899=11390.1", err.getvalue())

    def test_a_duplicate_carried_target_exits_2(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
            cli.parse_args(
                [
                    "--carried",
                    "1795512899=11390.1/11143.5",
                    "--carried",
                    "1795512899=11390.1/11000",
                ]
            )
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("duplicate target for session 1795512899", err.getvalue())


class ProjectMismatchRefusal(unittest.TestCase):
    """GAC and the bridge key naming different projects: refuse, exit 1."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        # A hermetic bridge.env: the real private/bridge.env must not leak
        # FIREBASE_SERVICE_ACCOUNT into these tests.
        self.quiet_env = Path(self.dir) / "bridge.env"

    def key(self, name, project):
        return write_key(self.dir, name, project)

    def environ(self, gac=None, fsa=None):
        env = {}
        if gac is not None:
            env["GOOGLE_APPLICATION_CREDENTIALS"] = str(gac)
        if fsa is not None:
            env["FIREBASE_SERVICE_ACCOUNT"] = str(fsa)
        return env

    def run_with_environ(self, argv, environ, db=None, client=None):
        out, err = io.StringIO(), io.StringIO()
        make = client if client is not None else mock.MagicMock(return_value=db)
        with (
            mock.patch.dict(os.environ, environ, clear=True),
            mock.patch.object(cli, "BRIDGE_ENV", self.quiet_env),
            mock.patch.object(cli, "make_client", make),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue(), make

    def test_differing_projects_refuse_in_both_modes(self):
        gac = self.key("deploy.json", "deploy-proj")
        fsa = self.key("bridge.json", "bridge-proj")
        guard = mock.MagicMock(side_effect=AssertionError("client built"))
        for argv in ([], ["--apply"]):
            with self.subTest(mode=argv or "dry-run"):
                code, _, err, _ = self.run_with_environ(
                    argv, self.environ(gac, fsa), client=guard
                )
                self.assertEqual(code, 1)
                self.assertIn(str(gac), err)
                self.assertIn(str(fsa), err)
                self.assertIn("deploy-proj", err)
                self.assertIn("bridge-proj", err)
                self.assertIn("unset GOOGLE_APPLICATION_CREDENTIALS", err)
        guard.assert_not_called()

    def test_the_same_project_proceeds(self):
        gac = self.key("deploy.json", "chelevse-test")
        fsa = self.key("bridge.json", "chelevse-test")
        db = seeded_db()
        code, out, _, _ = self.run_with_environ([], self.environ(gac, fsa), db=db)
        self.assertEqual(code, 0)
        self.assertIn("DRY RUN", out)
        self.assertEqual(db.writes, [])

    def test_differing_projects_refuse_in_the_carried_mode_too(self):
        gac = self.key("deploy.json", "deploy-proj")
        fsa = self.key("bridge.json", "bridge-proj")
        guard = mock.MagicMock(side_effect=AssertionError("client built"))
        for argv in (
            ["--carried", "1795281665=14890.8/2629.64"],
            ["--apply", "--carried", "1795281665=14890.8/2629.64"],
        ):
            with self.subTest(mode="apply" if argv[0] == "--apply" else "dry-run"):
                code, _, err, _ = self.run_with_environ(
                    argv, self.environ(gac, fsa), client=guard
                )
                self.assertEqual(code, 1)
                self.assertIn(str(gac), err)
                self.assertIn(str(fsa), err)
                self.assertIn("unset GOOGLE_APPLICATION_CREDENTIALS", err)
        guard.assert_not_called()

    def test_differing_projects_refuse_in_the_epoch_mode_too(self):
        gac = self.key("deploy.json", "deploy-proj")
        fsa = self.key("bridge.json", "bridge-proj")
        guard = mock.MagicMock(side_effect=AssertionError("client built"))
        for argv in (
            ["--epoch-only", EPOCH_TARGET],
            ["--apply", "--epoch-only", EPOCH_TARGET],
        ):
            with self.subTest(mode="apply" if argv[0] == "--apply" else "dry-run"):
                code, _, err, _ = self.run_with_environ(
                    argv, self.environ(gac, fsa), client=guard
                )
                self.assertEqual(code, 1)
                self.assertIn(str(gac), err)
                self.assertIn(str(fsa), err)
                self.assertIn("unset GOOGLE_APPLICATION_CREDENTIALS", err)
        guard.assert_not_called()

    def test_gac_alone_still_wins_without_a_refusal(self):
        # No second key, no cross-check: the exported variable is the
        # operator's explicit choice and keeps its documented precedence.
        gac = self.key("deploy.json", "deploy-proj")
        db = seeded_db()
        code, _, _, client = self.run_with_environ([], self.environ(gac=gac), db=db)
        self.assertEqual(code, 0)
        client.assert_called_once_with(gac)

    def test_an_unreadable_bridge_key_does_not_refuse(self):
        gac = self.key("deploy.json", "deploy-proj")
        db = seeded_db()
        code, _, _, client = self.run_with_environ(
            [], self.environ(gac, self.dir / "missing.json"), db=db
        )
        self.assertEqual(code, 0)
        client.assert_called_once_with(gac)


if __name__ == "__main__":
    unittest.main()
