"""History close decisions and the status/flush hooks, with no network I/O."""

import os
import sys
import time
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bridge  # noqa: E402
import status_tracker  # noqa: E402
from day_close import DayClosePublisher, closable  # noqa: E402
from fakes import FakeDB, FakeDocument, FakeTransaction  # noqa: E402
from write_counter import WriteCounter  # noqa: E402


DAY = "2026-10-31"
TODAY = date(2026, 11, 1)
DAY_DOC = {"kwh": 2.5, "hours": {"23": 2.5}, "gap_wh": 12, "other": "keep"}


class PredicateTests(unittest.TestCase):
    def test_eligibility_matrix(self):
        past = date.fromisoformat(DAY)
        for case, day, pending, started, exists, expected in (
            ("final", past, 0, None, True, True),
            ("open since today", past, 0, TODAY, True, True),
            ("pending", past, 0.1, None, True, False),
            ("pending unknown", past, None, None, True, False),
            ("straddling", past, 0, past, True, False),
            ("older start", past, 0, date(2026, 10, 30), True, False),
            ("current", TODAY, 0, None, True, False),
            ("future", date(2026, 11, 2), 0, None, True, False),
            ("missing", past, 0, None, False, False),
            ("existence unknown", past, 0, None, None, False),
        ):
            with self.subTest(case=case):
                self.assertIs(closable(day, TODAY, pending, started, exists), expected)


class CloseTransaction(FakeTransaction):
    def __init__(self, db, lock, now):
        super().__init__(db)
        self.lock = lock
        self.now = now

    def get(self, ref):
        assert self.lock.locked()
        return super().get(ref)

    def set(self, ref, data, merge):
        assert self.lock.locked()
        assert merge == ["closed_at", "closed_kwh"]
        assert data == {
            "closed_at": bridge.firestore.SERVER_TIMESTAMP,
            "closed_kwh": ref.get().to_dict()["kwh"],
        }
        super().set(ref, data, merge=merge)

    def _commit(self):
        assert self.lock.locked()
        write = self._write
        super()._commit()
        if write is not None:
            ref, _, _ = write
            ref._db.data["history"][ref.id]["closed_at"] = self.now()


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(time.tzset)
        self.enterContext(mock.patch.dict(os.environ, {"TZ": "UTC"}))
        time.tzset()
        self.db = FakeDB()
        self.db.data["history"] = {DAY: dict(DAY_DOC)}
        self.now = datetime(2026, 11, 1, 1, tzinfo=UTC)
        self.clock = 0
        self.boot = 0
        self.counter = WriteCounter()
        self.logs = self.enterContext(mock.patch.object(bridge, "log"))
        self.enterContext(
            mock.patch.object(bridge, "_localnow", side_effect=lambda: self.now)
        )
        self.enterContext(
            mock.patch.object(bridge, "_utcnow", side_effect=lambda: self.now.astimezone(UTC))
        )
        self.enterContext(
            mock.patch.object(status_tracker, "_interval_clock", side_effect=lambda: self.boot)
        )
        self.sink = self.new_sink()
        self.transactions = self.enterContext(
            mock.patch.object(
                self.db,
                "transaction",
                side_effect=lambda: CloseTransaction(self.db, self.sink._lock, lambda: self.now),
            )
        )

    def new_sink(self):
        history = bridge.HistoryAccumulator(self.db, clock=lambda: self.clock)
        tracker = bridge.StatusTracker(self.db, history=history)
        tracker.seeded = True
        return bridge.StatusSink(
            self.db,
            tracker,
            mock.Mock(),
            day_close=DayClosePublisher(
                self.db, counter=self.counter, localnow=bridge._localnow
            ),
        )

    def observe(self, state=2, total=100, session=1.0):
        self.boot += 120
        self.sink.apply_status(
            {"state": state, "total_energy": total, "session_energy": session}, "http"
        )

    def marker_writes(self):
        return [
            (write[2], write[3], write[4])
            for write in self.db.writes
            if write[1] == "history" and "closed_at" in write[3]
        ]

    def close_logs(self):
        return [
            args[0] for args, _kwargs in self.logs.call_args_list
            if args[0].startswith("history closed ")
        ]

    def test_startup_catch_up_is_bounded_and_write_once(self):
        existing = datetime(2026, 10, 31, tzinfo=UTC)
        self.db.data["history"].update({
            "2026-10-30": {**DAY_DOC, "closed_at": existing, "closed_kwh": 2.5},
            "2026-10-29": dict(DAY_DOC),
            "2026-10-28": dict(DAY_DOC),
        })
        self.sink.apply_status({"total_energy": 100}, "mqtt", complete=False)
        self.assertEqual(self.transactions.call_count, 0)
        self.observe()
        self.assertEqual([day for day, _, _ in self.marker_writes()], ["2026-10-29", DAY])
        self.assertEqual(self.db.data["history"]["2026-10-30"]["closed_at"], existing)
        self.assertNotIn("closed_at", self.db.data["history"]["2026-10-28"])
        self.assertEqual(self.counter.health_fields()["writes_by_kind"]["history"], 2)
        self.assertEqual(len(self.close_logs()), 2)
        self.assertIn("2.5 kWh (startup catch-up)", self.close_logs()[0])
        before = dict(self.db.data["history"])
        self.sink = self.new_sink()
        self.now += timedelta(hours=1)
        self.observe()
        self.assertEqual(self.db.data["history"], before)
        self.assertEqual(len(self.marker_writes()), 2)
        self.assertEqual(len(self.close_logs()), 2)

    def test_live_gap_enrolls_oldest_three_then_the_rest(self):
        self.now = datetime(2026, 10, 31, tzinfo=UTC)
        self.observe()
        days = [DAY, "2026-11-01", "2026-11-02", "2026-11-03"]
        self.db.data["history"].update({day: dict(DAY_DOC) for day in days})
        self.now = datetime(2026, 11, 4, tzinfo=UTC)
        self.observe()
        self.assertEqual([day for day, _, _ in self.marker_writes()], days[:3])
        self.observe()
        self.assertEqual([day for day, _, _ in self.marker_writes()], days)

    def test_idle_midnight_closes_without_flushing_and_preserves_payload(self):
        self.now = datetime(2026, 10, 31, 23, 59, tzinfo=UTC)
        with mock.patch.object(self.sink.tracker.history, "flush") as flush:
            self.observe()
            self.assertFalse(self.marker_writes())
            self.now = datetime(2026, 11, 1, tzinfo=UTC)
            self.observe()
            reads = self.transactions.call_count
            self.observe()
            self.assertEqual(self.transactions.call_count, reads)
            flush.assert_not_called()
        self.assertEqual(self.marker_writes(), [
            (
                DAY,
                {"closed_at": bridge.firestore.SERVER_TIMESTAMP, "closed_kwh": 2.5},
                ["closed_at", "closed_kwh"],
            )
        ])
        doc = dict(self.db.data["history"][DAY])
        doc.pop("closed_at")
        doc.pop("closed_kwh")
        self.assertEqual(doc, DAY_DOC)
        self.assertIn("status observation", self.close_logs()[0])

    def test_missing_document_is_not_created(self):
        self.db.data["history"].clear()
        self.observe()
        self.assertFalse(self.marker_writes())
        self.assertEqual(self.db.data["history"], {})

    def test_read_failure_keeps_day_for_next_observation(self):
        self.db.fail_reads = True
        self.observe()
        self.assertFalse(self.marker_writes())
        self.db.fail_reads = False
        self.observe()
        self.assertEqual(len(self.marker_writes()), 1)

    def test_write_failure_keeps_day_for_next_observation(self):
        with mock.patch.object(CloseTransaction, "_commit", side_effect=RuntimeError):
            self.observe()
        self.assertFalse(self.marker_writes())
        self.assertFalse(self.close_logs())
        self.observe()
        self.assertEqual(len(self.marker_writes()), 1)

    def test_missing_seed_defers_startup(self):
        self.sink.tracker.seeded = False
        self.observe()
        self.assertEqual(self.transactions.call_count, 0)
        self.sink.tracker.seeded = True
        self.observe()
        self.assertEqual(len(self.marker_writes()), 1)

    def test_pending_or_lock_failure_prevents_a_close(self):
        tracker = self.sink.tracker
        with mock.patch.object(tracker.history, "pending_for_day", side_effect=RuntimeError):
            self.observe()
        self.assertFalse(self.marker_writes())
        with mock.patch.object(self.sink, "_lock") as lock:
            lock.__enter__.side_effect = RuntimeError("apply lock unavailable")
            with self.assertRaisesRegex(RuntimeError, "apply lock unavailable"):
                self.observe()
        self.assertFalse(self.marker_writes())
        self.observe()
        self.assertEqual(len(self.marker_writes()), 1)

    def test_unknown_open_interval_start_is_not_treated_as_no_interval(self):
        self.observe()
        self.now = datetime(2026, 11, 2, tzinfo=UTC)
        new_day = TODAY.isoformat()
        self.db.data["history"][new_day] = dict(DAY_DOC)
        self.sink.tracker.open_interval = {"started_at": None}
        self.sink.apply_status({"total_energy": 100}, "mqtt", complete=False)
        self.assertNotIn("closed_at", self.db.data["history"][new_day])
        self.sink.tracker.open_interval = None
        self.observe()
        self.assertIn("closed_at", self.db.data["history"][new_day])

    def test_rollover_drain_does_not_close_straddling_interval(self):
        self.now = datetime(2026, 10, 31, 23, 58, tzinfo=UTC)
        self.observe(state=3)
        self.observe(state=3, total=100.1)
        self.now = datetime(2026, 11, 1, 0, 1, tzinfo=UTC)
        self.observe(state=3, total=100.2)
        self.assertAlmostEqual(self.db.data["history"][DAY]["kwh"], 2.6)
        self.assertEqual(self.sink.tracker.history.pending_for_day(DAY), 0)
        self.assertFalse(self.marker_writes())
        self.observe(total=100.2)
        self.assertEqual(len(self.marker_writes()), 1)
        self.assertIn("session close", self.close_logs()[0])

    def test_failed_straddling_session_holds_close_through_retry(self):
        self.now = datetime(2026, 10, 31, 23, 58, tzinfo=UTC)
        self.observe(state=3)
        self.observe(state=3, total=100.1, session=101)
        self.now = datetime(2026, 11, 1, 0, 1, tzinfo=UTC)
        self.observe(state=3, total=100.2, session=201)
        write = FakeDocument.set

        def fail_session(ref, *args, **kwargs):
            if ref.collection == "sessions":
                raise RuntimeError("session-only write failure")
            return write(ref, *args, **kwargs)

        tracker = self.sink.tracker
        with mock.patch.object(FakeDocument, "set", fail_session):
            self.observe(total=100.3, session=201)
            self.assertIsNone(tracker.open_interval)
            self.assertTrue(tracker.pending_session["intervals"])
            self.assertAlmostEqual(self.db.data["history"]["2026-11-01"]["kwh"], 0.2)
            self.assertEqual(tracker.history.pending_kwh, 0)
            self.assertFalse(self.marker_writes())
        self.observe(total=100.3, session=201)
        self.assertIsNone(tracker.pending_session)
        self.assertEqual(len(self.marker_writes()), 1)
        self.assertEqual([write[1] for write in self.db.writes[-2:]], ["sessions", "history"])

    def test_pending_aggregate_holds_close_and_shutdown_retries_under_lock(self):
        tracker = self.sink.tracker
        tracker.pending_session = {
            "_id": "straddler",
            "started_at": datetime(2026, 10, 31, 23, tzinfo=UTC),
            "ended_at": self.now,
            "wh": 500,
        }
        with mock.patch.object(tracker, "_flush_pending_session"):
            self.observe()
        self.assertFalse(self.marker_writes())
        retry = tracker._flush_pending_session

        def locked_retry():
            self.assertTrue(self.sink._lock.locked())
            self.assertFalse(self.marker_writes())
            retry()

        with mock.patch.object(tracker, "_flush_pending_session", side_effect=locked_retry):
            self.sink.drain_history()
        self.assertIsNone(tracker.pending_session)
        self.assertEqual(len(self.marker_writes()), 1)
        self.assertEqual([write[1] for write in self.db.writes[-2:]], ["sessions", "history"])

    def test_backward_clock_growth_recloses_with_new_meter(self):
        for flush_during_rollback in (True, False):
            with self.subTest(flush_during_rollback=flush_during_rollback):
                self.db.data["history"] = {DAY: dict(DAY_DOC)}
                self.db.writes.clear()
                self.sink = self.new_sink()
                self.now = datetime(2026, 11, 1, 0, 1, tzinfo=UTC)
                self.observe()
                first = self.db.data["history"][DAY]["closed_at"]
                self.now = datetime(2026, 10, 31, 23, 59, tzinfo=UTC)
                self.observe(total=100.1)
                if flush_during_rollback:
                    self.sink.drain_history()
                    self.assertAlmostEqual(self.db.data["history"][DAY]["kwh"], 2.6)
                    self.assertEqual(self.db.data["history"][DAY]["closed_at"], first)
                    self.assertEqual(self.db.data["history"][DAY]["closed_kwh"], 2.5)
                self.now = first + timedelta(minutes=1)
                if flush_during_rollback:
                    self.observe(total=100.1)
                else:
                    self.sink.drain_history()
                doc = self.db.data["history"][DAY]
                self.assertGreater(doc["closed_at"], first)
                self.assertAlmostEqual(doc["kwh"], 2.6)
                self.assertAlmostEqual(doc["hours"]["23"], 2.6)
                self.assertEqual(doc["closed_kwh"], doc["kwh"])
                self.assertTrue(any(
                    call.args[0].startswith(f"history re-closed {DAY}: 2.5 -> ")
                    for call in self.logs.call_args_list
                ))
                writes = [write for write in self.db.writes if write[1:3] == ("history", DAY)]
                self.assertEqual(len(writes), 3)
                self.assertIsInstance(writes[1][3]["kwh"], bridge.firestore.Increment)
                self.assertFalse(self.sink.tracker.history.last_landed_days)
                self.sink = self.new_sink()
                self.now += timedelta(minutes=1)
                self.observe(total=100.1)
                self.assertEqual(self.db.data["history"][DAY], doc)
                self.assertEqual(len(self.marker_writes()), 2)

    def test_partial_flush_rechecks_landed_prior_day(self):
        self.observe()
        tracker = self.sink.tracker
        first = self.db.data["history"][DAY]["closed_at"]
        self.now += timedelta(minutes=1)
        tracker.history.observe(0.1, datetime(2026, 10, 31, 23, 59, tzinfo=UTC))
        write = FakeDocument.set

        def fail_current_day(ref, *args, **kwargs):
            if ref.collection == "history" and ref.id == TODAY.isoformat():
                raise RuntimeError("current-day write failure")
            return write(ref, *args, **kwargs)

        with self.sink._lock, mock.patch.object(FakeDocument, "set", fail_current_day):
            tracker.history.observe(0.2, self.now)
            self.assertIsNone(tracker.history.last_drained_on)
            self.sink._check_day_close()
        self.assertAlmostEqual(tracker.history.pending_for_day(TODAY.isoformat()), 0.2)
        self.assertEqual(tracker.history.pending_for_day(DAY), 0)
        self.assertFalse(tracker.history.last_landed_days)
        doc = self.db.data["history"][DAY]
        self.assertGreater(doc["closed_at"], first)
        self.assertAlmostEqual(doc["closed_kwh"], 2.6)

    def test_restart_leaves_sub_tolerance_difference_untouched(self):
        first = datetime(2026, 11, 1, tzinfo=UTC)
        self.db.data["history"][DAY].update(closed_at=first, closed_kwh=2.5000005)
        self.observe()
        self.assertEqual(self.db.data["history"][DAY]["closed_at"], first)
        self.assertFalse(self.marker_writes())

    def test_hour_rollover_drain_checks_after_attribution(self):
        self.now = datetime(2026, 10, 31, 23, 59, tzinfo=UTC)
        self.observe()
        self.observe(total=100.1)
        self.now = datetime(2026, 11, 1, tzinfo=UTC)
        self.observe(total=100.2)
        self.assertAlmostEqual(self.db.data["history"][DAY]["kwh"], 2.6)
        self.assertEqual(len(self.marker_writes()), 1)
        self.assertIn("hour rollover", self.close_logs()[0])

    def test_scheduler_interval_drain_checks_without_applied_observation(self):
        self.now = datetime(2026, 10, 31, 23, 59, tzinfo=UTC)
        self.observe()
        self.observe(total=100.1)
        self.now = datetime(2026, 11, 1, tzinfo=UTC)
        self.observe(state=3, total=100.1)
        self.assertFalse(self.marker_writes())
        self.clock = 300
        self.sink.consider_history_flush()
        self.assertEqual(len(self.marker_writes()), 1)
        self.assertIn("charging interval", self.close_logs()[0])

    def test_shutdown_checks_only_after_successful_drain(self):
        self.now = datetime(2026, 10, 31, 23, 59, tzinfo=UTC)
        self.observe()
        self.observe(total=100.1)
        self.now = datetime(2026, 11, 1, tzinfo=UTC)
        self.db.fail_writes = True
        self.sink.drain_history()
        self.assertFalse(self.marker_writes())
        self.assertAlmostEqual(self.sink.tracker.history.pending_for_day(DAY), 0.1)
        self.db.fail_writes = False
        self.sink.drain_history()
        self.assertEqual(len(self.marker_writes()), 1)
        self.assertIn("shutdown", self.close_logs()[0])

    def test_record_history_and_close_share_local_ids_at_month_end_and_dst(self):
        zone = ZoneInfo("America/Denver")
        for month, day, following_month, following_day in ((10, 31, 11, 1), (11, 1, 11, 2)):
            with self.subTest(month=month, day=day):
                self.db.data["history"] = {}
                self.sink = self.new_sink()
                self.now = datetime(2026, month, day, 23, 59, tzinfo=zone)
                day_id = self.now.date().isoformat()
                self.observe()
                self.observe(total=100.1)
                self.sink.drain_history()
                self.assertNotIn("closed_at", self.db.data["history"][day_id])
                self.now = datetime(2026, following_month, following_day, tzinfo=zone)
                self.observe(total=100.1)
                self.assertIn("closed_at", self.db.data["history"][day_id])

    def test_straddling_start_uses_offset_at_start_instant(self):
        os.environ["TZ"] = "America/Denver"
        time.tzset()
        # Mar 7 23:30 MST is Mar 8 06:30 UTC; the post-transition
        # offset (MDT) would misclassify that start as Mar 8.
        self.db.data["history"] = {"2026-03-07": dict(DAY_DOC)}
        self.now = datetime(2026, 3, 8, 6, 30, tzinfo=UTC).astimezone()
        self.observe(state=3)
        self.now = datetime(2026, 3, 8, 10, tzinfo=UTC).astimezone()
        self.observe(state=3)
        self.assertFalse(self.marker_writes())
