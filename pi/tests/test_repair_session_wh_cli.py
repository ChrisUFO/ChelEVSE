"""CLI write-contract tests for ``repair_session_wh.py`` (#195, #229, #242,
#254, #264, #266).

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
intervals sum below PRIOR. The restart-dropped mode (``--restart-dropped``,
#264) writes ``intervals`` as well as ``wh``: each journal-named block is
inserted in start order and ``wh`` becomes the merged list's sum. The two
#266 modes split that difference: stale-restore writes the exact interval sum
to ``wh`` alone, and outage-unticked writes ``wh`` and the one interval the
journalled outage step belongs to — both conditioned on the classified
snapshot's version and both refusing a document carrying ``open: true``.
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


# The four records a mid-charge bridge restart truncated (issue #264): the open
# charging block lived only in memory, so each restart dropped it from the
# record while the charger's counter kept its energy. The first tick after the
# restart journals `interval opened: baseline <N> Wh`, and the counterpart's
# reopen baseline makes each block's energy exact. Every record reconciles
# today — `wh` equals the intervals the post-restart process wrote — which is
# the opposite of every other mode's predicate.
RESTART_TARGETS = (
    "1796411787=2026-12-04T19:16:22Z..2026-12-05T00:52:51Z/10461,"
    "1796172049=2026-12-02T00:40:45Z..2026-12-02T01:50:36Z/2128,"
    "1794770213=2026-11-17T01:19:37Z..2026-11-17T02:23:32Z/1963,"
    "1792959192=started_at..2026-10-25T22:38:39Z/4475"
    "+2026-10-26T00:27:19Z..2026-10-26T01:55:17Z/2676"
    "+2026-10-26T01:55:19Z..2026-10-26T02:37:39Z/1288"
    "+2026-10-26T02:37:40Z..2026-10-26T03:28:58Z/1560"
)
RESTART_1796411787_WH = 25357.210000001603
RESTART_1796172049_WH = 17208.177999999985
RESTART_1794770213_WH = 48037.966995
RESTART_1792959192_WH = 46436.672999999995


def restart_doc(started_at, ended_at, wh, intervals):
    """One stored record: the span, the reconciling aggregate, its intervals."""
    return {
        "started_at": started_at,
        "ended_at": ended_at,
        "wh": wh,
        "elapsed": 0,
        "counter_close_wh": None,
        "intervals": intervals,
    }


def restart_1796411787(wh=RESTART_1796411787_WH):
    return restart_doc(
        datetime(2026, 12, 4, 19, 16, 27, 135019, tzinfo=UTC),
        datetime(2026, 12, 5, 16, 42, 31, 670465, tzinfo=UTC),
        wh,
        [
            {
                "started_at": datetime(2026, 12, 5, 0, 52, 52, 506681, tzinfo=UTC),
                "ended_at": datetime(2026, 12, 5, 4, 28, 19, 135009, tzinfo=UTC),
                "wh": 6693.08,
            },
            {
                "started_at": datetime(2026, 12, 5, 4, 28, 32, 363677, tzinfo=UTC),
                "ended_at": datetime(2026, 12, 5, 14, 31, 52, 899201, tzinfo=UTC),
                "wh": 18554.55,
            },
            {
                "started_at": datetime(2026, 12, 5, 16, 36, 55, 826069, tzinfo=UTC),
                "ended_at": datetime(2026, 12, 5, 16, 42, 31, 670450, tzinfo=UTC),
                "wh": 109.58000000000175,
            },
        ],
    )


def restart_1796172049(wh=RESTART_1796172049_WH):
    return restart_doc(
        datetime(2026, 12, 2, 0, 40, 49, 526383, tzinfo=UTC),
        datetime(2026, 12, 2, 16, 0, 27, 777201, tzinfo=UTC),
        wh,
        [
            {
                "started_at": datetime(2026, 12, 2, 1, 50, 37, 762672, tzinfo=UTC),
                "ended_at": datetime(2026, 12, 2, 8, 20, 49, 526368, tzinfo=UTC),
                "wh": 12039.752999999999,
            },
            {
                "started_at": datetime(2026, 12, 2, 13, 8, 6, 75695, tzinfo=UTC),
                "ended_at": datetime(2026, 12, 2, 16, 0, 27, 777185, tzinfo=UTC),
                "wh": 5168.425,
            },
        ],
    )


def restart_1794770213(wh=RESTART_1794770213_WH):
    return restart_doc(
        datetime(2026, 11, 15, 19, 16, 53, 171191, tzinfo=UTC),
        datetime(2026, 11, 19, 4, 34, 36, 349649, tzinfo=UTC),
        wh,
        [
            {
                "started_at": datetime(2026, 11, 15, 19, 16, 50, 632995, tzinfo=UTC),
                "ended_at": datetime(2026, 11, 15, 19, 21, 40, 171180, tzinfo=UTC),
                "wh": 3.455995,
            },
            {
                "started_at": datetime(2026, 11, 16, 0, 10, 1, 366229, tzinfo=UTC),
                "ended_at": datetime(2026, 11, 16, 1, 13, 8, 764908, tzinfo=UTC),
                "wh": 1917.608,
            },
            {
                "started_at": datetime(2026, 11, 16, 13, 34, 41, 850174, tzinfo=UTC),
                "ended_at": datetime(2026, 11, 16, 14, 56, 59, 194856, tzinfo=UTC),
                "wh": 2352.671,
            },
            {
                "started_at": datetime(2026, 11, 16, 18, 9, 3, 787646, tzinfo=UTC),
                "ended_at": datetime(2026, 11, 16, 19, 47, 2, 741068, tzinfo=UTC),
                "wh": 2929.679,
            },
            {
                "started_at": datetime(2026, 11, 17, 2, 23, 34, 238614, tzinfo=UTC),
                "ended_at": datetime(2026, 11, 17, 8, 12, 16, 447263, tzinfo=UTC),
                "wh": 10736.453,
            },
            {
                "started_at": datetime(2026, 11, 18, 1, 18, 3, 948135, tzinfo=UTC),
                "ended_at": datetime(2026, 11, 18, 8, 57, 57, 685770, tzinfo=UTC),
                "wh": 14141.74,
            },
            {
                "started_at": datetime(2026, 11, 18, 19, 57, 54, 346522, tzinfo=UTC),
                "ended_at": datetime(2026, 11, 19, 4, 34, 36, 349635, tzinfo=UTC),
                "wh": 15956.36,
            },
        ],
    )


def restart_1792959192(wh=RESTART_1792959192_WH):
    return restart_doc(
        datetime(2026, 10, 25, 20, 13, 12, 348617, tzinfo=UTC),
        datetime(2026, 10, 28, 10, 9, 40, 560929, tzinfo=UTC),
        wh,
        [
            {
                "started_at": datetime(2026, 10, 25, 22, 38, 54, 54251, tzinfo=UTC),
                "ended_at": datetime(2026, 10, 25, 23, 35, 47, 348603, tzinfo=UTC),
                "wh": 1788.8369999999995,
            },
            {
                "started_at": datetime(2026, 10, 25, 23, 35, 48, 408064, tzinfo=UTC),
                "ended_at": datetime(2026, 10, 25, 23, 35, 56, 94882, tzinfo=UTC),
                "wh": 0.9539999999997235,
            },
            {
                "started_at": datetime(2026, 10, 26, 3, 29, 0, 559200, tzinfo=UTC),
                "ended_at": datetime(2026, 10, 26, 5, 27, 54, 520183, tzinfo=UTC),
                "wh": 3629.9259999999995,
            },
            {
                "started_at": datetime(2026, 10, 26, 18, 44, 31, 87605, tzinfo=UTC),
                "ended_at": datetime(2026, 10, 26, 23, 51, 5, 572946, tzinfo=UTC),
                "wh": 9469.546,
            },
            {
                "started_at": datetime(2026, 10, 27, 0, 14, 43, 769291, tzinfo=UTC),
                "ended_at": datetime(2026, 10, 27, 7, 15, 29, 996414, tzinfo=UTC),
                "wh": 12948.5,
            },
            {
                "started_at": datetime(2026, 10, 28, 0, 7, 14, 324837, tzinfo=UTC),
                "ended_at": datetime(2026, 10, 28, 10, 9, 40, 560919, tzinfo=UTC),
                "wh": 18598.91,
            },
        ],
    )


def restart_db():
    """All four live records, each still reconciling on its own intervals."""
    return RepairDB(
        {
            "sessions": {
                "1796411787": restart_1796411787(),
                "1796172049": restart_1796172049(),
                "1794770213": restart_1794770213(),
                "1792959192": restart_1792959192(),
            }
        }
    )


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

    def test_an_open_named_document_is_reported_and_never_written(self):
        # The shared write filter refuses a clean stop's checkpoint (#263)
        # before this mode's own shape test, exactly like the other modes.
        self.db.data["sessions"]["1795538823"]["open"] = True
        for apply in (False, True):
            with self.subTest(mode="apply" if apply else "dry-run"):
                argv = ["--epoch-only", EPOCH_TARGET]
                if apply:
                    argv.insert(0, "--apply")
                code, out = run_cli(argv, self.db, self.key)
                self.assertEqual(code, 0)
                self.assertEqual(self.db.writes, [])
                self.assertIn(f"{'1795538823':<20} {'open':<18}", out)
                self.assertIn("0 applied" if apply else "0 to write", out)
                self.assertIn("1 skipped (1 open, 0 already-corrected", out)
                self.assertTrue(self.db.data["sessions"]["1795538823"]["open"])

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

    def test_an_open_named_document_is_reported_and_never_written(self):
        # The shared write filter refuses a clean stop's checkpoint (#263)
        # before this mode's boundary search, exactly like the other modes.
        self.db.data["sessions"]["1795978254"]["open"] = True
        for apply in (False, True):
            with self.subTest(mode="apply" if apply else "dry-run"):
                argv = ["--epoch-suffix", SUFFIX_TARGET]
                if apply:
                    argv.insert(0, "--apply")
                code, out = run_cli(argv, self.db, self.key)
                self.assertEqual(code, 0)
                self.assertEqual(self.db.writes, [])
                self.assertIn(f"{'1795978254':<20} {'open':<18}", out)
                self.assertIn("0 applied" if apply else "0 to write", out)
                self.assertIn("1 skipped (1 open, 0 already-corrected", out)
                self.assertTrue(self.db.data["sessions"]["1795978254"]["open"])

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

    def test_an_open_named_document_is_reported_and_never_written(self):
        # The shared write filter refuses a clean stop's checkpoint (#263)
        # before this mode's shape test, exactly like the other modes.
        self.db.data["sessions"]["1795224371"]["open"] = True
        for apply in (False, True):
            with self.subTest(mode="apply" if apply else "dry-run"):
                argv = ["--epoch-partial", PARTIAL_TARGET]
                if apply:
                    argv.insert(0, "--apply")
                code, out = run_cli(argv, self.db, self.key)
                self.assertEqual(code, 0)
                self.assertEqual(self.db.writes, [])
                self.assertIn(f"{'1795224371':<20} {'open':<18}", out)
                self.assertIn("0 applied" if apply else "0 to write", out)
                self.assertIn("1 skipped (1 open, 0 already-corrected", out)
                self.assertTrue(self.db.data["sessions"]["1795224371"]["open"])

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


class RestartDroppedWriteContract(unittest.TestCase):
    """--restart-dropped (#264): dry run writes nothing, --apply writes wh+intervals.

    The four records a mid-charge restart truncated: each still reconciles on
    the intervals the post-restart process wrote, and the journal names every
    dropped block. The write inserts each block in start order and replaces
    ``wh`` with the merged list's sum — one of the two modes that write
    ``intervals`` too, and it touches no other field.
    """

    def setUp(self):
        self.db = restart_db()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.key = write_key(tmp.name)

    def test_the_dry_run_writes_nothing_and_prints_the_four_rows(self):
        code, out = run_cli(["--restart-dropped", RESTART_TARGETS], self.db, self.key)
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn("DRY RUN", out)
        self.assertIn("restart-dropped mode: 4 named session(s)", out)
        self.assertIn("--before does not apply", out)
        self.assertIn(
            f"{'session':<20} {'verdict':<18} {'stored wh':>12} {'int. sum':>12} "
            f"{'blocks':>6} {'proposed wh':>12}",
            out,
        )
        for row in (
            restart_row("1796411787", "write", "25357.210000001603", "25357.21", 1, "35818.21"),
            restart_row("1796172049", "write", "17208.177999999985", "17208.18", 1, "19336.18"),
            restart_row("1794770213", "write", "48037.966995", "48037.97", 1, "50000.97"),
            restart_row("1792959192", "write", "46436.672999999995", "46436.67", 4, "56435.67"),
        ):
            self.assertIn(row, out)
        self.assertIn("4 to write", out)
        self.assertIn(
            "0 skipped (0 open, 0 already-corrected, 0 changed, 0 missing, "
            "0 block-outside-span, 0 block-overlaps, 0 blocks-unordered)",
            out,
        )
        self.assertIn("named blocks:", out)
        self.assertIn(
            restart_block_row(
                "1796411787", "2026-12-04T19:16:22Z", "2026-12-05T00:52:51Z", "10461.00"
            ),
            out,
        )
        self.assertIn(
            restart_block_row(
                "1792959192", "started_at", "2026-10-25T22:38:39Z", "4475.00"
            ),
            out,
        )

    def test_apply_writes_wh_and_intervals_of_each_named_id(self):
        before = {
            doc_id: dict(document)
            for doc_id, document in self.db.data["sessions"].items()
        }
        code, out = run_cli(
            ["--apply", "--restart-dropped", RESTART_TARGETS], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            [write[2] for write in self.db.writes],
            ["1796411787", "1796172049", "1794770213", "1792959192"],
        )
        for kind, collection, _doc_id, data, _merge in self.db.writes:
            with self.subTest(collection=collection):
                self.assertEqual(kind, "update", f"a {kind}() was issued")
                self.assertEqual(set(data), {"wh", "intervals"})
        stored = self.db.data["sessions"]
        self.assertAlmostEqual(stored["1796411787"]["wh"], 35818.21000000001, places=6)
        self.assertEqual(len(stored["1796411787"]["intervals"]), 4)
        self.assertEqual(
            [entry["wh"] for entry in stored["1796411787"]["intervals"]],
            [10461.0, 6693.08, 18554.55, 109.58000000000175],
        )
        self.assertAlmostEqual(stored["1796172049"]["wh"], 19336.178, places=6)
        self.assertAlmostEqual(stored["1794770213"]["wh"], 50000.966995, places=6)
        self.assertEqual(
            stored["1794770213"]["intervals"][4]["started_at"],
            datetime(2026, 11, 17, 1, 19, 37, tzinfo=UTC),
        )
        self.assertAlmostEqual(stored["1792959192"]["wh"], 56435.673, places=6)
        self.assertEqual(len(stored["1792959192"]["intervals"]), 10)
        self.assertEqual(
            [entry["wh"] for entry in stored["1792959192"]["intervals"]],
            [
                4475.0,
                1788.8369999999995,
                0.9539999999997235,
                2676.0,
                1288.0,
                1560.0,
                3629.9259999999995,
                9469.546,
                12948.5,
                18598.91,
            ],
        )
        # Every other field is untouched — the span, the timer, the counter
        # provenance.
        for doc_id, snapshot in before.items():
            for field in ("started_at", "ended_at", "elapsed", "counter_close_wh"):
                with self.subTest(doc_id=doc_id, field=field):
                    self.assertEqual(stored[doc_id][field], snapshot[field])
        self.assertIn(
            "applied sessions/1796411787: wh 25357.210000001603 -> 35818.21, "
            "1 interval(s) restored",
            out,
        )
        self.assertIn("4 applied, 0 failed", out)

    def test_a_second_run_proposes_nothing(self):
        run_cli(["--apply", "--restart-dropped", RESTART_TARGETS], self.db, self.key)
        first_run = list(self.db.writes)
        code, out = run_cli(
            ["--apply", "--restart-dropped", RESTART_TARGETS], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, first_run)
        self.assertIn(
            "summary: 0 applied, 0 failed, 4 skipped (0 open, 4 already-corrected, "
            "0 changed, 0 missing, 0 block-outside-span, 0 block-overlaps, "
            "0 blocks-unordered)",
            out,
        )
        code, out = run_cli(["--restart-dropped", RESTART_TARGETS], self.db, self.key)
        self.assertEqual(code, 0)
        self.assertIn("already-corrected", out)
        self.assertIn("0 to write", out)
        self.assertIn(
            "4 skipped (0 open, 4 already-corrected, 0 changed, 0 missing, "
            "0 block-outside-span, 0 block-overlaps, 0 blocks-unordered)",
            out,
        )

    def test_a_midpoint_block_energy_reruns_as_already_corrected(self):
        # 10400.14 + the stored list is 35757.35, a sixth-significant-digit
        # midpoint: the written figure must be the one the shape test reads
        # back, or the rerun would report the record changed.
        target = "1796411787=2026-12-04T19:16:22Z..2026-12-05T00:52:51Z/10400.14"
        code, _out = run_cli(["--apply", "--restart-dropped", target], self.db, self.key)
        self.assertEqual(code, 0)
        code, out = run_cli(["--restart-dropped", target], self.db, self.key)
        self.assertEqual(code, 0)
        self.assertIn(
            restart_row(
                "1796411787", "already-corrected", "35757.35", "35757.35", "0 of 1", "-"
            ),
            out,
        )
        self.assertIn("0 to write", out)

    def test_a_split_run_restores_the_blocks_a_first_run_left(self):
        first = "1792959192=started_at..2026-10-25T22:38:39Z/4475"
        code, out = run_cli(["--apply", "--restart-dropped", first], self.db, self.key)
        self.assertEqual(code, 0)
        self.assertIn("1 interval(s) restored", out)
        code, out = run_cli(
            ["--apply", "--restart-dropped", RESTART_TARGETS], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertIn(
            restart_row(
                "1792959192",
                "write",
                "50911.672999999995",
                "50911.67",
                "3 of 4",
                "56435.67",
            ),
            out,
        )
        self.assertIn("3 interval(s) restored", out)
        stored = self.db.data["sessions"]["1792959192"]
        self.assertEqual(len(stored["intervals"]), 10)
        self.assertAlmostEqual(stored["wh"], 56435.673, places=6)

    def test_a_changed_document_is_reported_and_not_written(self):
        self.db.data["sessions"]["1796411787"]["wh"] = 25000.0
        code, out = run_cli(
            ["--apply", "--restart-dropped", RESTART_TARGETS], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual([write[2] for write in self.db.writes], [
            "1796172049",
            "1794770213",
            "1792959192",
        ])
        self.assertEqual(self.db.data["sessions"]["1796411787"]["wh"], 25000.0)
        self.assertIn(
            restart_row("1796411787", "changed", "25000.0", "25357.21", 1, "-"), out
        )

    def test_a_named_absent_document_is_reported_not_written(self):
        code, out = run_cli(
            [
                "--apply",
                "--restart-dropped",
                "1790000000=2026-12-04T19:16:22Z..2026-12-04T20:00:00Z/10",
            ],
            self.db,
            self.key,
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn(
            restart_row("1790000000", "missing", "n/a", "n/a", 1, "-"), out
        )

    def test_an_open_named_document_is_reported_and_never_written(self):
        # The restart-dropped mode writes intervals and must refuse a clean stop's
        # checkpoint: that document reconciles exactly like a dropped-block
        # record, and its list is still growing (#263).
        self.db.data["sessions"]["1796411787"]["open"] = True
        for apply in (False, True):
            with self.subTest(mode="apply" if apply else "dry-run"):
                argv = ["--restart-dropped", RESTART_TARGETS]
                if apply:
                    argv.insert(0, "--apply")
                code, out = run_cli(argv, self.db, self.key)
                self.assertEqual(code, 0)
                self.assertNotIn(
                    "1796411787", [write[2] for write in self.db.writes]
                )
                self.assertIn(
                    restart_row(
                        "1796411787", "open", "25357.210000001603", "25357.21", 1, "-"
                    ),
                    out,
                )
                self.assertIn("3 to write" if not apply else "3 applied", out)
                self.assertIn("1 skipped (1 open, 0 already-corrected", out)
                # The dry run wrote nothing at all; the apply wrote the other
                # three and left the open document byte-identical.
                self.assertEqual(len(self.db.writes), 0 if not apply else 3)
                self.assertTrue(self.db.data["sessions"]["1796411787"]["open"])

    def test_a_block_outside_the_span_is_refused_not_written(self):
        code, out = run_cli(
            [
                "--apply",
                "--restart-dropped",
                "1796411787=2026-12-04T19:16:22Z..2026-12-06T00:52:51Z/10461",
            ],
            self.db,
            self.key,
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn("block-outside-span", out)
        self.assertIn(
            restart_row("1796411787", "block-outside-span", "25357.210000001603", "25357.21", 1, "-"),
            out,
        )

    def test_a_refusal_still_counts_the_block_the_record_already_carries(self):
        # A first run restores the opening block; naming it beside a block
        # whose bounds sit inside that restored interval is refused
        # block-overlaps. The count is what the record would gain, so the
        # present block is excluded even on the refusal path: "1 of 2".
        first = "1792959192=started_at..2026-10-25T22:38:39Z/4475"
        code, _out = run_cli(["--apply", "--restart-dropped", first], self.db, self.key)
        self.assertEqual(code, 0)
        target = first + "+2026-10-25T20:13:12.348617Z..2026-10-25T22:00:00Z/2000"
        code, out = run_cli(["--apply", "--restart-dropped", target], self.db, self.key)
        self.assertEqual(code, 0)
        self.assertEqual([write[2] for write in self.db.writes], ["1792959192"])
        self.assertIn(
            restart_row(
                "1792959192",
                "block-overlaps",
                "50911.672999999995",
                "50911.67",
                "1 of 2",
                "-",
            ),
            out,
        )

    def test_a_document_changed_after_classification_is_not_overwritten(self):
        # The mode writes through the shared conditioned update: the classified
        # snapshot's update_time is the compare-and-set token, so a bridge close
        # or merge in between fails the write instead of installing the old list.
        real_collect = cli.collect_restart
        retained = []

        def collect_then_replace(target_db, targets):
            rows, preconditions = real_collect(target_db, targets)
            retained.append(preconditions)
            target_db.collection("sessions").document("1796411787").set(
                {"wh": 26000.0}, merge=True
            )
            return rows, preconditions

        with mock.patch.object(cli, "collect_restart", side_effect=collect_then_replace):
            code, out = run_cli(
                ["--apply", "--restart-dropped", RESTART_TARGETS], self.db, self.key
            )
        self.assertEqual(set(retained[0]), set(self.db.data["sessions"]))
        self.assertIn(
            "FAILED sessions/1796411787: Failed precondition: "
            "the document changed since it was read",
            out,
        )
        self.assertEqual(code, 1)
        self.assertIn("3 applied, 1 failed", out)
        self.assertEqual(
            [
                write
                for write in self.db.writes
                if write[0] == "update" and write[2] == "1796411787"
            ],
            [],
        )
        stored = self.db.data["sessions"]["1796411787"]
        self.assertEqual(stored["wh"], 26000.0)
        self.assertEqual(len(stored["intervals"]), 3)

    def test_restart_dropped_bypasses_the_before_bound(self):
        for bound in ("2020-01-01T00:00:00Z", "2026-12-01T00:00:00Z"):
            with self.subTest(bound=bound):
                db = restart_db()
                code, out = run_cli(
                    [
                        "--apply",
                        "--before",
                        bound,
                        "--restart-dropped",
                        "1796411787=2026-12-04T19:16:22Z..2026-12-05T00:52:51Z/10461",
                    ],
                    db,
                    self.key,
                )
                self.assertEqual(code, 0)
                self.assertEqual([write[2] for write in db.writes], ["1796411787"])
                self.assertNotIn("era bound:", out)
                self.assertIn("--before does not apply", out)


class RestartDroppedArgumentContract(unittest.TestCase):
    """argparse: the restart-dropped mode's exit-2 refusals."""

    def test_a_restart_target_parses_into_the_args(self):
        args = cli.parse_args(["--restart-dropped", RESTART_TARGETS])
        self.assertEqual(
            [(target.session_id, len(target.blocks)) for target in args.restart_dropped],
            [
                ("1796411787", 1),
                ("1796172049", 1),
                ("1794770213", 1),
                ("1792959192", 4),
            ],
        )
        self.assertEqual(args.carried, [])
        self.assertEqual(args.epoch_only, [])
        self.assertEqual(args.epoch_suffix, [])
        self.assertEqual(args.epoch_partial, [])

    def test_restart_dropped_is_mutually_exclusive_with_each_other_named_mode(self):
        for argv in (
            ["--restart-dropped", RESTART_TARGETS, "--epoch-partial", PARTIAL_TARGET],
            ["--restart-dropped", RESTART_TARGETS, "--epoch-suffix", SUFFIX_TARGET],
            ["--restart-dropped", RESTART_TARGETS, "--epoch-only", EPOCH_TARGET],
            [
                "--carried",
                "1795512899=11390.1/11143.5",
                "--restart-dropped",
                RESTART_TARGETS,
            ],
        ):
            with self.subTest(argv=argv[-2:]):
                err = io.StringIO()
                with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
                    cli.parse_args(argv)
                self.assertEqual(raised.exception.code, 2)
                self.assertIn("not allowed with argument", err.getvalue())

    def test_a_malformed_restart_target_exits_2_with_the_item_named(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
            cli.parse_args(
                ["--restart-dropped", "1796411787=2026-12-04T19:16:22Z..2026-12-04/10"]
            )
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("must carry an explicit offset", err.getvalue())
        self.assertIn("1796411787=2026-12-04T19:16:22Z..2026-12-04/10", err.getvalue())

    def test_a_datetime_limit_instant_exits_2_rather_than_crashing(self):
        # Shifting 0001-01-01 into UTC overflows the datetime range; that is
        # a usage error like any other unusable instant, not a traceback.
        item = "5=0001-01-01T00:00:00+14:00..0001-01-02T00:00:00+14:00/5"
        err = io.StringIO()
        with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
            cli.parse_args(["--restart-dropped", item])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("must be ISO-8601 instants", err.getvalue())
        self.assertIn(item, err.getvalue())

    def test_an_empty_restart_item_names_the_restart_flag(self):
        for value in ("", "   ", ",", f"{RESTART_TARGETS},"):
            with self.subTest(value=value):
                err = io.StringIO()
                with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
                    cli.parse_args(["--restart-dropped", value])
                self.assertEqual(raised.exception.code, 2)
                self.assertIn(
                    "error: empty target in --restart-dropped", err.getvalue()
                )

    def test_no_restart_targets_leaves_the_legacy_mode(self):
        self.assertEqual(cli.parse_args([]).restart_dropped, [])


def restart_row(doc_id, verdict, stored_wh, interval_sum, blocks, proposed):
    """The restart mode's table row, as the run prints it."""
    return (
        f"{doc_id:<20} {verdict:<18} {stored_wh:>12} {interval_sum:>12} "
        f"{blocks:>6} {proposed:>12}"
    )


def restart_block_row(doc_id, start, end, wh):
    """One row of the restart mode's named-blocks table."""
    return f"{doc_id:<20} {start:<21} {end:<21} {wh:>10}"


# The two live #266 records. 1795281665 stores an over-count whose interval
# sum is exact — the inverse of the legacy under-count — and 1796698797
# reconciles while the energy drawn during a gateway outage was never credited
# to either the figure or the interval that carries it.
STALE_1795281665 = "1795281665"
STALE_TARGET = "1795281665=12261.16"
STALE_SUM = 1.7289999999998145 + 5333.549999999999
OUTAGE_1796698797 = "1796698797"
OUTAGE_TARGET = "1796698797=2089.64/2088.68/723.0"
OUTAGE_FIRST_WH = 2088.6789000000003
OUTAGE_SECOND_WH = 0.9629999999999654
OUTAGE_SUM = OUTAGE_FIRST_WH + OUTAGE_SECOND_WH


def stale_restore_1795281665(wh=12261.16):
    return {
        "elapsed": 29061,
        "started_at": datetime(2026, 11, 21, 15, 1, 53, 941859, tzinfo=UTC),
        "ended_at": datetime(2026, 11, 21, 23, 6, 14, 941859, tzinfo=UTC),
        "wh": wh,
        "intervals": [
            {
                "started_at": datetime(2026, 11, 21, 18, 46, 31, 529446, tzinfo=UTC),
                "ended_at": datetime(2026, 11, 21, 18, 48, 29, 878554, tzinfo=UTC),
                "wh": 1.7289999999998145,
            },
            {
                "started_at": datetime(2026, 11, 21, 20, 12, 37, 818113, tzinfo=UTC),
                "ended_at": datetime(2026, 11, 21, 23, 6, 14, 941844, tzinfo=UTC),
                "wh": 5333.549999999999,
            },
        ],
    }


def stale_db():
    return RepairDB({"sessions": {STALE_1795281665: stale_restore_1795281665()}})


def outage_unticked_1796698797(wh=OUTAGE_SUM, first_wh=OUTAGE_FIRST_WH):
    return {
        "elapsed": 4091,
        "started_at": datetime(2026, 12, 8, 2, 27, 22, 259350, tzinfo=UTC),
        "ended_at": datetime(2026, 12, 8, 13, 45, 2, 294324, tzinfo=UTC),
        "counter_close_wh": 1851.104,
        "wh": wh,
        "intervals": [
            {
                "started_at": datetime(2026, 12, 8, 2, 27, 22, 259367, tzinfo=UTC),
                "ended_at": datetime(2026, 12, 8, 4, 8, 8, 509907, tzinfo=UTC),
                "wh": first_wh,
            },
            {
                "started_at": datetime(2026, 12, 8, 13, 43, 54, 725864, tzinfo=UTC),
                "ended_at": datetime(2026, 12, 8, 13, 45, 2, 294315, tzinfo=UTC),
                "wh": OUTAGE_SECOND_WH,
            },
        ],
    }


def outage_db():
    return RepairDB({"sessions": {OUTAGE_1796698797: outage_unticked_1796698797()}})


class StaleRestoreWriteContract(unittest.TestCase):
    """--stale-restore (#266 § 1): dry run writes nothing, --apply writes wh.

    The stored figure sits above an energy-complete interval list because the
    charger restored its counters from a stale checkpoint; the repair writes
    the exact interval sum and leaves the list — and every other field — as it
    was.
    """

    def setUp(self):
        self.db = stale_db()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.key = write_key(tmp.name)

    def test_the_dry_run_writes_nothing_and_prints_the_row(self):
        code, out = run_cli(["--stale-restore", STALE_TARGET], self.db, self.key)
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn("DRY RUN", out)
        self.assertIn("stale-restore mode: 1 named session(s)", out)
        self.assertIn("--before does not apply", out)
        self.assertIn(
            f"{'session':<20} {'verdict':<18} {'stored wh':>12} {'int. sum':>12} "
            f"{'original':>12} {'proposed wh':>12}",
            out,
        )
        self.assertIn(
            stale_row(
                "1795281665", "write", "12261.16", "5335.2790", "12261.1600",
                "5335.2790",
            ),
            out,
        )
        self.assertIn("1 to write", out)
        self.assertIn(
            "0 skipped (0 open, 0 already-corrected, 0 changed, 0 missing, "
            "0 not-stale-restore)",
            out,
        )

    def test_apply_writes_only_wh_of_each_named_id(self):
        before = dict(self.db.data["sessions"][STALE_1795281665])
        code, out = run_cli(
            ["--apply", "--stale-restore", STALE_TARGET], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(self.db.writes), 1)
        kind, collection, doc_id, data, merge = self.db.writes[0]
        self.assertEqual(kind, "update")
        self.assertEqual(collection, "sessions")
        self.assertEqual(doc_id, STALE_1795281665)
        self.assertEqual(set(data), {"wh"})
        self.assertIsNone(merge)
        self.assertEqual(data["wh"], STALE_SUM)
        stored = self.db.data["sessions"][STALE_1795281665]
        self.assertEqual(stored["wh"], STALE_SUM)
        # The delivered intervals and every other field are untouched.
        self.assertEqual(stored["intervals"], before["intervals"])
        for field in ("started_at", "ended_at", "elapsed"):
            self.assertEqual(stored[field], before[field])
        self.assertIn(
            "applied sessions/1795281665: wh 12261.16 -> 5335.2790", out
        )
        self.assertIn("1 applied, 0 failed", out)

    def test_a_second_run_proposes_nothing(self):
        run_cli(["--apply", "--stale-restore", STALE_TARGET], self.db, self.key)
        first_run = list(self.db.writes)
        code, out = run_cli(
            ["--apply", "--stale-restore", STALE_TARGET], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, first_run)
        self.assertIn(
            "summary: 0 applied, 0 failed, 1 skipped (0 open, 1 already-corrected, "
            "0 changed, 0 missing, 0 not-stale-restore)",
            out,
        )
        code, out = run_cli(["--stale-restore", STALE_TARGET], self.db, self.key)
        self.assertEqual(code, 0)
        self.assertIn(
            stale_row(
                "1795281665", "already-corrected", "5335.278999999999",
                "5335.2790", "12261.1600", "-",
            ),
            out,
        )
        self.assertIn("0 to write", out)

    def test_a_changed_document_is_reported_and_not_written(self):
        self.db.data["sessions"][STALE_1795281665]["wh"] = 13000.0
        code, out = run_cli(
            ["--apply", "--stale-restore", STALE_TARGET], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn(
            stale_row(
                "1795281665", "changed", "13000.0", "5335.2790", "12261.1600", "-"
            ),
            out,
        )

    def test_a_named_absent_document_is_reported_not_written(self):
        code, out = run_cli(
            ["--apply", "--stale-restore", "1790000000=12261.16"],
            self.db,
            self.key,
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn(
            stale_row("1790000000", "missing", "n/a", "n/a", "12261.1600", "-"),
            out,
        )

    def test_a_shape_that_does_not_hold_is_refused_not_written(self):
        self.db.data["sessions"][STALE_1795281665]["intervals"] = []
        code, out = run_cli(
            ["--apply", "--stale-restore", STALE_TARGET], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn("not-stale-restore", out)

    def test_an_open_charging_block_is_refused_not_written(self):
        self.db.data["sessions"][STALE_1795281665]["open"] = True
        code, out = run_cli(
            ["--apply", "--stale-restore", STALE_TARGET], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn("open", out)
        self.assertIn("0 applied, 0 failed", out)
        self.assertIn("1 skipped", out)

    def test_a_document_changed_after_classification_is_not_overwritten(self):
        real_collect = cli.collect_stale
        retained = []

        def collect_then_replace(target_db, targets):
            rows, preconditions = real_collect(target_db, targets)
            retained.append(preconditions)
            target_db.collection("sessions").document(STALE_1795281665).set(
                {"wh": 12400.0}, merge=True
            )
            return rows, preconditions

        with mock.patch.object(cli, "collect_stale", side_effect=collect_then_replace):
            code, out = run_cli(
                ["--apply", "--stale-restore", STALE_TARGET], self.db, self.key
            )
        self.assertEqual(set(retained[0]), {STALE_1795281665})
        self.assertIn(
            "FAILED sessions/1795281665: Failed precondition: "
            "the document changed since it was read",
            out,
        )
        self.assertEqual(code, 1)
        self.assertIn("0 applied, 1 failed", out)
        self.assertEqual(self.db.data["sessions"][STALE_1795281665]["wh"], 12400.0)

    def test_stale_restore_bypasses_the_before_bound(self):
        for bound in ("2020-01-01T00:00:00Z", "2026-12-01T00:00:00Z"):
            with self.subTest(bound=bound):
                db = stale_db()
                code, out = run_cli(
                    ["--apply", "--before", bound, "--stale-restore", STALE_TARGET],
                    db,
                    self.key,
                )
                self.assertEqual(code, 0)
                self.assertEqual([write[2] for write in db.writes], [STALE_1795281665])
                self.assertNotIn("era bound:", out)
                self.assertIn("--before does not apply", out)


class OutageUntickedWriteContract(unittest.TestCase):
    """--outage-unticked (#266 § 2): dry run writes nothing, --apply writes
    wh and the one interval the evidenced figure names."""

    def setUp(self):
        self.db = outage_db()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.key = write_key(tmp.name)

    def test_the_dry_run_writes_nothing_and_prints_the_two_tables(self):
        code, out = run_cli(["--outage-unticked", OUTAGE_TARGET], self.db, self.key)
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn("DRY RUN", out)
        self.assertIn("outage-unticked mode: 1 named session(s)", out)
        self.assertIn("--before does not apply", out)
        self.assertIn(
            f"{'session':<20} {'verdict':<18} {'stored wh':>12} {'int. sum':>12} "
            f"{'add':>12} {'proposed wh':>12}",
            out,
        )
        self.assertIn(
            outage_row(
                "1796698797", "write", "2089.6419000000005", "2089.6419",
                "723.0000", "2812.6419",
            ),
            out,
        )
        self.assertIn("1 to write", out)
        self.assertIn("matched interval:", out)
        self.assertIn(
            matched_row(
                "1796698797", "2026-12-08T02:27:22Z", "2026-12-08T04:08:08Z",
                "2088.6789", "2811.6789",
            ),
            out,
        )
        self.assertIn(
            "0 skipped (0 open, 0 already-corrected, 0 changed, 0 missing, "
            "0 not-outage-unticked, 0 ambiguous-interval)",
            out,
        )

    def test_apply_writes_wh_and_the_matched_interval_only(self):
        before = dict(self.db.data["sessions"][OUTAGE_1796698797])
        code, out = run_cli(
            ["--apply", "--outage-unticked", OUTAGE_TARGET], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(self.db.writes), 1)
        kind, collection, doc_id, data, merge = self.db.writes[0]
        self.assertEqual(kind, "update")
        self.assertEqual(collection, "sessions")
        self.assertEqual(doc_id, OUTAGE_1796698797)
        self.assertEqual(set(data), {"wh", "intervals"})
        self.assertIsNone(merge)
        self.assertEqual(data["wh"], OUTAGE_SUM + 723.0)
        self.assertEqual(data["intervals"][0]["wh"], OUTAGE_FIRST_WH + 723.0)
        self.assertEqual(data["intervals"][1], before["intervals"][1])
        stored = self.db.data["sessions"][OUTAGE_1796698797]
        self.assertEqual(stored["wh"], OUTAGE_SUM + 723.0)
        self.assertEqual(stored["intervals"][0]["wh"], OUTAGE_FIRST_WH + 723.0)
        # The span, the timer and the counter provenance stay as they were.
        for field in ("started_at", "ended_at", "elapsed", "counter_close_wh"):
            self.assertEqual(stored[field], before[field])
        self.assertIn(
            "applied sessions/1796698797: wh 2089.6419000000005 -> 2812.6419, "
            "interval 2026-12-08T02:27:22Z..2026-12-08T04:08:08Z "
            "2088.6789 -> 2811.6789",
            out,
        )
        self.assertIn("1 applied, 0 failed", out)

    def test_a_second_run_proposes_nothing(self):
        run_cli(["--apply", "--outage-unticked", OUTAGE_TARGET], self.db, self.key)
        first_run = list(self.db.writes)
        code, out = run_cli(
            ["--apply", "--outage-unticked", OUTAGE_TARGET], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, first_run)
        self.assertIn(
            "summary: 0 applied, 0 failed, 1 skipped (0 open, 1 already-corrected, "
            "0 changed, 0 missing, 0 not-outage-unticked, 0 ambiguous-interval)",
            out,
        )
        code, out = run_cli(
            ["--outage-unticked", OUTAGE_TARGET], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertIn(
            outage_row(
                "1796698797", "already-corrected", "2812.6419000000005",
                "2812.6419", "723.0000", "-",
            ),
            out,
        )
        self.assertIn("0 to write", out)

    def test_a_stored_figure_that_no_longer_matches_the_journal_is_changed(self):
        code, out = run_cli(
            ["--apply", "--outage-unticked", "1796698797=9999/2088.68/723.0"],
            self.db,
            self.key,
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn(
            outage_row(
                "1796698797", "changed", "2089.6419000000005", "2089.6419",
                "723.0000", "-",
            ),
            out,
        )

    def test_no_interval_at_the_evidenced_figure_is_refused(self):
        code, out = run_cli(
            ["--apply", "--outage-unticked", "1796698797=2089.64/1234.5/723.0"],
            self.db,
            self.key,
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn("not-outage-unticked", out)

    def test_an_ambiguous_interval_match_is_refused(self):
        document = outage_unticked_1796698797(
            wh=2088.6789 + 2088.6789 + OUTAGE_SECOND_WH, first_wh=2088.6789
        )
        document["intervals"].insert(
            1,
            {
                "started_at": document["intervals"][0]["ended_at"],
                "ended_at": document["intervals"][1]["started_at"],
                "wh": 2088.6789,
            },
        )
        self.db.data["sessions"][OUTAGE_1796698797] = document
        code, out = run_cli(
            ["--apply", "--outage-unticked", "1796698797=4178.32/2088.68/723.0"],
            self.db,
            self.key,
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn("ambiguous-interval", out)

    def test_an_open_charging_block_is_refused_not_written(self):
        self.db.data["sessions"][OUTAGE_1796698797]["open"] = True
        code, out = run_cli(
            ["--apply", "--outage-unticked", OUTAGE_TARGET], self.db, self.key
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.db.writes, [])
        self.assertIn("open", out)
        self.assertIn("0 applied, 0 failed", out)
        self.assertIn("1 skipped", out)

    def test_a_document_changed_after_classification_is_not_overwritten(self):
        real_collect = cli.collect_outage

        def collect_then_replace(target_db, targets):
            rows, preconditions = real_collect(target_db, targets)
            target_db.collection("sessions").document(OUTAGE_1796698797).set(
                {"wh": 2200.0}, merge=True
            )
            return rows, preconditions

        with mock.patch.object(cli, "collect_outage", side_effect=collect_then_replace):
            code, out = run_cli(
                ["--apply", "--outage-unticked", OUTAGE_TARGET], self.db, self.key
            )
        self.assertIn(
            "FAILED sessions/1796698797: Failed precondition: "
            "the document changed since it was read",
            out,
        )
        self.assertEqual(code, 1)
        self.assertIn("0 applied, 1 failed", out)
        self.assertEqual(
            self.db.data["sessions"][OUTAGE_1796698797]["wh"], 2200.0
        )

    def test_outage_unticked_bypasses_the_before_bound(self):
        for bound in ("2020-01-01T00:00:00Z", "2026-12-20T00:00:00Z"):
            with self.subTest(bound=bound):
                db = outage_db()
                code, out = run_cli(
                    [
                        "--apply",
                        "--before",
                        bound,
                        "--outage-unticked",
                        OUTAGE_TARGET,
                    ],
                    db,
                    self.key,
                )
                self.assertEqual(code, 0)
                self.assertEqual([write[2] for write in db.writes], [OUTAGE_1796698797])
                self.assertNotIn("era bound:", out)
                self.assertIn("--before does not apply", out)


class StaleRestoreArgumentContract(unittest.TestCase):
    """argparse: the stale-restore mode's exit-2 refusals."""

    def test_a_stale_target_parses_into_the_args(self):
        args = cli.parse_args(["--stale-restore", STALE_TARGET])
        self.assertEqual(
            [(target.session_id, target.original) for target in args.stale_restore],
            [("1795281665", 12261.16)],
        )
        self.assertEqual(args.outage_unticked, [])

    def test_stale_restore_is_mutually_exclusive_with_each_named_mode(self):
        for argv in (
            ["--stale-restore", STALE_TARGET, "--outage-unticked", OUTAGE_TARGET],
            ["--stale-restore", STALE_TARGET, "--restart-dropped", RESTART_TARGETS],
            ["--stale-restore", STALE_TARGET, "--epoch-partial", PARTIAL_TARGET],
            ["--stale-restore", STALE_TARGET, "--epoch-suffix", SUFFIX_TARGET],
            ["--stale-restore", STALE_TARGET, "--epoch-only", EPOCH_TARGET],
            ["--carried", "1795512899=11390.1/11143.5",
             "--stale-restore", STALE_TARGET],
        ):
            with self.subTest(argv=argv[-2:]):
                err = io.StringIO()
                with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
                    cli.parse_args(argv)
                self.assertEqual(raised.exception.code, 2)
                self.assertIn("not allowed with argument", err.getvalue())

    def test_a_malformed_stale_target_exits_2_with_the_item_named(self):
        item = "1795281665=abc"
        err = io.StringIO()
        with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
            cli.parse_args(["--stale-restore", item])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("must be a number", err.getvalue())
        self.assertIn(item, err.getvalue())

    def test_an_empty_stale_item_names_the_stale_flag(self):
        for value in ("", "   ", ",", f"{STALE_TARGET},"):
            with self.subTest(value=value):
                err = io.StringIO()
                with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
                    cli.parse_args(["--stale-restore", value])
                self.assertEqual(raised.exception.code, 2)
                self.assertIn("error: empty target in --stale-restore", err.getvalue())


class OutageUntickedArgumentContract(unittest.TestCase):
    """argparse: the outage-unticked mode's exit-2 refusals."""

    def test_an_outage_target_parses_into_the_args(self):
        args = cli.parse_args(["--outage-unticked", OUTAGE_TARGET])
        (target,) = args.outage_unticked
        self.assertEqual(target.session_id, "1796698797")
        self.assertEqual(target.original, 2089.64)
        self.assertEqual(target.interval_wh, 2088.68)
        self.assertEqual(target.add, 723.0)
        self.assertEqual(args.stale_restore, [])

    def test_outage_unticked_is_mutually_exclusive_with_each_named_mode(self):
        for argv in (
            ["--outage-unticked", OUTAGE_TARGET, "--stale-restore", STALE_TARGET],
            ["--outage-unticked", OUTAGE_TARGET, "--restart-dropped", RESTART_TARGETS],
            ["--outage-unticked", OUTAGE_TARGET, "--epoch-partial", PARTIAL_TARGET],
            ["--outage-unticked", OUTAGE_TARGET, "--epoch-suffix", SUFFIX_TARGET],
            ["--outage-unticked", OUTAGE_TARGET, "--epoch-only", EPOCH_TARGET],
            ["--carried", "1795512899=11390.1/11143.5",
             "--outage-unticked", OUTAGE_TARGET],
        ):
            with self.subTest(argv=argv[-2:]):
                err = io.StringIO()
                with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
                    cli.parse_args(argv)
                self.assertEqual(raised.exception.code, 2)
                self.assertIn("not allowed with argument", err.getvalue())

    def test_a_malformed_outage_target_exits_2_with_the_item_named(self):
        item = "1796698797=2089.64/2088.68"
        err = io.StringIO()
        with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
            cli.parse_args(["--outage-unticked", item])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("expected ID=ORIGINAL/INTERVAL/ADD", err.getvalue())
        self.assertIn(item, err.getvalue())

    def test_an_empty_outage_item_names_the_outage_flag(self):
        for value in ("", "   ", ",", f"{OUTAGE_TARGET},"):
            with self.subTest(value=value):
                err = io.StringIO()
                with self.assertRaises(SystemExit) as raised, redirect_stderr(err):
                    cli.parse_args(["--outage-unticked", value])
                self.assertEqual(raised.exception.code, 2)
                self.assertIn(
                    "error: empty target in --outage-unticked", err.getvalue()
                )

    def test_no_outage_targets_leaves_the_legacy_mode(self):
        self.assertEqual(cli.parse_args([]).stale_restore, [])
        self.assertEqual(cli.parse_args([]).outage_unticked, [])


def stale_row(doc_id, verdict, stored_wh, interval_sum, original, proposed):
    """The stale-restore table row, as the run prints it."""
    return (
        f"{doc_id:<20} {verdict:<18} {stored_wh:>12} {interval_sum:>12} "
        f"{original:>12} {proposed:>12}"
    )


def outage_row(doc_id, verdict, stored_wh, interval_sum, add, proposed):
    """The outage-unticked record table row, as the run prints it."""
    return (
        f"{doc_id:<20} {verdict:<18} {stored_wh:>12} {interval_sum:>12} "
        f"{add:>12} {proposed:>12}"
    )


def matched_row(doc_id, start, end, wh, new_wh):
    """One row of the outage mode's matched-interval table."""
    return f"{doc_id:<20} {start:<21} {end:<21} {wh:>12} {new_wh:>12}"


if __name__ == "__main__":
    unittest.main()
