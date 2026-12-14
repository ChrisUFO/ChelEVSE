"""Exercise the operator CLI against versioned in-memory History documents."""

import io
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, date, datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import repair_day_bounds as repair  # noqa: E402
from day_close import DayClosePublisher  # noqa: E402
from fakes import FakeBatch, FakeDB  # noqa: E402
from write_counter import WriteCounter  # noqa: E402


WINDOW = "2026-10-31..2026-11-02"
TODAY = date(2026, 11, 4)
LEGACY = {"closed_at": datetime(2026, 11, 3, tzinfo=UTC), "closed_kwh": 2.5, "kwh": 2.5}


class RepairBoundsTests(unittest.TestCase):
    def setUp(self):
        self.db = FakeDB({"history": {
            "2026-10-30": dict(LEGACY),
            "2026-10-31": {**LEGACY, "reopened": True},
            "2026-11-01": dict(LEGACY),
            "2026-11-02": {"kwh": 2.5},
        }})
        self.db.project = "fake"
        self.output = io.StringIO()
        self.enterContext(redirect_stdout(self.output))

    def run_tool(self, *flags):
        args = repair.parse_args([WINDOW, "--tz", "America/Denver", *flags])
        return repair.run(self.db, args, today=TODAY)

    def test_dry_run_lists_only_eligible_days_with_zone_and_dst_bounds(self):
        self.assertEqual(self.run_tool(), 0)
        report = self.output.getvalue()
        self.assertIn("DRY RUN - no writes", report)
        self.assertIn("Attribution zone assumption: America/Denver", report)
        self.assertIn("2026-11-01: 2026-11-01T06:00:00+00:00 -> 2026-11-02T07:00:00+00:00", report)
        self.assertIn("summary: 1 day(s) to write", report)
        self.assertEqual(self.db.writes, [])

    def test_apply_only_writes_bounds_in_approved_range_and_refuses_reapply(self):
        self.assertEqual(self.run_tool("--apply"), 0)
        fields = {
            "day_start": datetime(2026, 11, 1, 6, tzinfo=UTC),
            "day_end": datetime(2026, 11, 2, 7, tzinfo=UTC),
        }
        self.assertEqual(self.db.writes, [("update", "history", "2026-11-01", fields, None)])
        self.assertEqual(self.db.data["history"]["2026-11-01"], {**LEGACY, **fields})
        self.assertEqual(self.run_tool("--apply"), 1)
        self.assertEqual(len(self.db.writes), 1)

    def test_apply_backfills_day_first_marked_by_startup_catch_up(self):
        day = "2026-11-01"
        self.db.data["history"] = {day: {"kwh": 2.5}}
        tracker = mock.Mock(open_interval=None, pending_sessions={})
        tracker.history.pending_for_day.return_value = 0
        publisher = DayClosePublisher(
            self.db, counter=WriteCounter(), localnow=lambda: datetime(2026, 11, 4, tzinfo=UTC),
            historical_days=3,
        )
        with mock.patch("day_close.log"):
            publisher.check(tracker, observation_day=datetime(2026, 11, 4, tzinfo=UTC).date())
        closed = dict(self.db.data["history"][day])
        self.assertEqual(closed["kwh"], closed["closed_kwh"])
        self.assertIsNotNone(closed["closed_at"])
        self.assertIs(closed["reopened"], False)
        self.assertTrue({"day_start", "day_end"}.isdisjoint(closed))

        self.assertEqual(self.run_tool("--apply"), 0)
        self.assertEqual(self.db.data["history"][day], {
            **closed,
            "day_start": datetime(2026, 11, 1, 6, tzinfo=UTC),
            "day_end": datetime(2026, 11, 2, 7, tzinfo=UTC),
        })

    def test_existing_pair_or_partial_bounds_refuse_entire_range(self):
        for bounds in ({"day_start": None}, {"day_start": None, "day_end": None}):
            with self.subTest(bounds=bounds):
                self.db.data["history"]["2026-11-02"] = {**LEGACY, **bounds}
                self.assertEqual(self.run_tool("--apply"), 1)
                self.assertFalse(self.db.writes)
                self.assertFalse(self.db.commits)

    def test_concurrent_update_aborts_entire_batch_without_overwriting_bounds(self):
        self.db.data["history"]["2026-11-02"] = dict(LEGACY)
        commit = FakeBatch.commit
        concurrent_bounds = {"day_start": TODAY, "day_end": TODAY}

        def concurrent_repair(batch, **kwargs):
            self.db.collection("history").document("2026-11-02").update(concurrent_bounds)
            return commit(batch, **kwargs)

        with mock.patch.object(FakeBatch, "commit", concurrent_repair):
            with self.assertRaisesRegex(RuntimeError, "Failed precondition"):
                self.run_tool("--apply")
        self.assertEqual(self.db.data["history"]["2026-11-01"], LEGACY)
        self.assertEqual(self.db.data["history"]["2026-11-02"], {**LEGACY, **concurrent_bounds})
        self.assertFalse(self.db.commits)

    def test_window_must_end_before_today_and_zone_must_be_explicit_and_valid(self):
        for flags in ([], ["--tz", "Not/AZone"]):
            with self.subTest(flags=flags), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    repair.parse_args([WINDOW, *flags])
                self.assertEqual(raised.exception.code, 2)
        args = repair.parse_args([WINDOW, "--tz", "UTC", "--apply"])
        self.assertEqual(repair.run(self.db, args, today=args.window[-1]), 1)
        self.assertFalse(self.db.writes)
