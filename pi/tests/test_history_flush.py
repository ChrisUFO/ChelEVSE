"""History accumulator tests (issue #94): the cadence of history/<day> writes.

No broker, charger, Firestore or FCM is touched: the accumulator runs against
the in-memory fakes with injected wall and monotonic clocks, so every flush
boundary -- hour rollover, midnight, the charging interval, session close,
shutdown -- is tested at exact simulated times.
"""

import os
import sys
import threading
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bridge  # noqa: E402
from fakes import FakeDB  # noqa: E402
from test_mqtt import _RecordingNotifier, status_payload  # noqa: E402
from test_write_policy import _Clock  # noqa: E402


class HistoryBase(unittest.TestCase):
    """A tracker whose accumulator runs on the injected monotonic clock."""

    FLUSH = 300.0

    def setUp(self):
        self.db = FakeDB()
        self.clock = _Clock()
        self.boot = 1000.0
        self._last_when = None
        self.tracker = self._build_tracker()
        self.tracker.seeded = True

    def _build_tracker(self):
        return bridge.StatusTracker(
            self.db,
            history=bridge.HistoryAccumulator(
                self.db, flush_sec=self.FLUSH, clock=self.clock
            ),
        )

    def record(self, total, when):
        """One observation at an exact wall-clock instant (the local clock)."""
        if self._last_when is not None:
            self.boot += max(0.0, (when - self._last_when).total_seconds())
        self._last_when = when
        with mock.patch.object(bridge, "_localnow", return_value=when), mock.patch.object(
            bridge.time, "clock_gettime", return_value=self.boot, create=True
        ), mock.patch.object(bridge.time, "monotonic", return_value=self.boot):
            self.tracker.record_history(total)

    def history_writes(self):
        return [write for write in self.db.writes if write[1] == "history"]


class AttributionTests(HistoryBase):
    """Deltas land in the hour they were observed in, not the flush hour."""

    def test_multi_hour_accumulation_flushes_each_observed_bucket(self):
        start = datetime(2026, 10, 21, 20, 50, tzinfo=UTC)
        self.record(100.0, start)
        # Energy creeps through three local hours. No flush point fires
        # until each rollover, so each flush writes the buckets it holds.
        self.record(101.0, start + timedelta(minutes=11))  # 21:01 -> hours 21
        self.record(101.3, start + timedelta(minutes=12))  # 21:02
        self.record(102.3, start + timedelta(minutes=70))  # 22:00 -> rollover
        # One write spans both buckets: kwh plus every touched hours.<HH>.
        (first,) = self.history_writes()
        self.assertEqual(first[2], "2026-10-21")
        self.assertEqual(
            first[4], ["kwh", "hours.`21`", "hours.`22`", "updated_at"]
        )
        self.assertAlmostEqual(first[3]["hours"]["21"]._value, 1.3)
        self.assertAlmostEqual(first[3]["hours"]["22"]._value, 1.0)
        self.assertAlmostEqual(first[3]["kwh"]._value, 2.3)
        # The flush hour (22:00) did not steal the 21:xx energy.
        self.assertAlmostEqual(
            self.db.data["history"]["2026-10-21"]["hours"]["21"], 1.3
        )
        # More energy in 22, then the 23:00 rollover flushes again.
        self.record(102.6, start + timedelta(minutes=71))
        self.record(
            104.1, start + timedelta(minutes=130)
        )  # 23:00 -> rollover
        (first, second) = self.history_writes()
        self.assertEqual(
            second[4], ["kwh", "hours.`22`", "hours.`23`", "updated_at"]
        )
        doc = self.db.data["history"]["2026-10-21"]
        self.assertAlmostEqual(doc["kwh"], 4.1)
        self.assertAlmostEqual(doc["hours"]["21"], 1.3)
        self.assertAlmostEqual(doc["hours"]["22"], 1.3)
        self.assertAlmostEqual(doc["hours"]["23"], 1.5)

    def test_a_flush_spanning_midnight_is_one_write_per_day_document(self):
        start = datetime(2026, 10, 21, 23, 58, tzinfo=UTC)
        self.record(100.0, start)
        self.record(100.3, start + timedelta(seconds=110))  # 23:59:50, hour 23
        self.record(100.4, start + timedelta(seconds=130))  # 00:00:10, hour 00
        # The midnight rollover flushed both days at once: one write per day
        # document, each carrying only its own day's deltas.
        self.assertEqual(
            [(write[2], write[4]) for write in self.history_writes()],
            [
                ("2026-10-21", ["kwh", "hours.`23`", "updated_at"]),
                ("2026-10-22", ["kwh", "hours.`00`", "updated_at"]),
            ],
        )
        first = self.db.data["history"]["2026-10-21"]
        self.assertAlmostEqual(first["kwh"], 0.3)
        self.assertAlmostEqual(first["hours"]["23"], 0.3)
        second = self.db.data["history"]["2026-10-22"]
        self.assertAlmostEqual(second["kwh"], 0.1)
        self.assertAlmostEqual(second["hours"]["00"], 0.1)

    def test_a_session_spanning_midnight_attributes_to_both_days(self):
        # The session-close and midnight cases compose: energy observed
        # before midnight stays in the old day even though the session (and
        # its close flush) land in the new one.
        start = datetime(2026, 10, 21, 23, 30, tzinfo=UTC)
        self.record(100.0, start)
        self.record(104.0, start + timedelta(minutes=29))  # 23:59, hour 23
        self.record(104.5, start + timedelta(minutes=31))  # 00:01 -> rollover
        self.record(105.5, start + timedelta(minutes=45))  # 00:15, still hour 00
        self.tracker.history.flush("session close")
        self.assertEqual(sorted(self.db.data["history"]), ["2026-10-21", "2026-10-22"])
        self.assertAlmostEqual(self.db.data["history"]["2026-10-21"]["kwh"], 4.0)
        self.assertAlmostEqual(self.db.data["history"]["2026-10-21"]["hours"]["23"], 4.0)
        self.assertAlmostEqual(self.db.data["history"]["2026-10-22"]["kwh"], 1.5)
        self.assertAlmostEqual(self.db.data["history"]["2026-10-22"]["hours"]["00"], 1.5)


class FailureRetentionTests(HistoryBase):
    """A failed flush keeps the accumulator; the retry never drops energy."""

    def test_a_failed_flush_is_retained_and_the_retry_lands_both_deltas(self):
        start = datetime(2026, 10, 21, 21, 0, tzinfo=UTC)
        self.record(100.0, start)
        self.tracker.state = 3  # the interval trigger is charging-gated
        self.db.fail_writes = True
        self.record(102.0, start + timedelta(minutes=10))  # +2, hour 21
        self.clock.advance(self.FLUSH)
        self.tracker.consider_history_flush()  # the interval flush fails
        self.assertAlmostEqual(self.tracker.history.pending_kwh, 2.0)
        self.record(107.0, start + timedelta(minutes=65))  # 22:05 -> rollover fails
        self.assertAlmostEqual(self.tracker.history.pending_kwh, 7.0)
        self.assertNotIn("history", self.db.data)
        self.db.fail_writes = False
        self.clock.advance(self.FLUSH)
        self.tracker.consider_history_flush()  # the retry lands everything
        (write,) = self.history_writes()
        self.assertEqual(
            write[4], ["kwh", "hours.`21`", "hours.`22`", "updated_at"]
        )
        self.assertAlmostEqual(write[3]["hours"]["21"]._value, 2.0)
        self.assertAlmostEqual(write[3]["hours"]["22"]._value, 5.0)
        self.assertAlmostEqual(self.tracker.history.pending_kwh, 0.0)
        doc = self.db.data["history"]["2026-10-21"]
        self.assertAlmostEqual(doc["kwh"], 7.0)
        self.assertAlmostEqual(doc["hours"]["21"], 2.0)
        self.assertAlmostEqual(doc["hours"]["22"], 5.0)

    def test_a_partial_midnight_failure_keeps_only_the_failed_day(self):
        start = datetime(2026, 10, 21, 23, 59, tzinfo=UTC)
        self.record(100.0, start)
        self.record(100.2, start + timedelta(seconds=30))  # 23:59:30, hour 23
        # Only the second day's document write fails.
        real_collection = self.db.collection

        def failing_second_day(name):
            collection = real_collection(name)

            if name != "history":
                return collection
            document = collection.document

            def maybe_failing(doc_id):
                reference = document(doc_id)
                if doc_id == "2026-10-22":
                    set_ = reference.set

                    def set_raising(_data, merge=False):
                        raise RuntimeError("write failed")

                    reference.set = set_raising
                    return reference
                return reference

            collection.document = maybe_failing
            return collection

        self.db.collection = failing_second_day
        self.record(100.4, start + timedelta(seconds=70))  # 00:00:10 -> rollover
        # Day one landed and was cleared; day two is still pending.
        self.assertEqual(list(self.db.data["history"]), ["2026-10-21"])
        self.assertAlmostEqual(self.db.data["history"]["2026-10-21"]["kwh"], 0.2)
        self.assertAlmostEqual(
            self.tracker.history.pending_hours[("2026-10-22", "00")], 0.2
        )
        self.assertAlmostEqual(self.tracker.history.pending_kwh, 0.2)
        self.db.collection = real_collection
        self.assertTrue(self.tracker.history.flush("shutdown"))
        self.assertAlmostEqual(self.db.data["history"]["2026-10-22"]["kwh"], 0.2)
        self.assertAlmostEqual(self.db.data["history"]["2026-10-21"]["kwh"], 0.2)


class FlushLoggingTests(HistoryBase):
    """A flush that landed says so: the journal is the write-budget check."""

    def test_a_successful_flush_logs_the_landed_energy(self):
        logs = []
        start = datetime(2026, 10, 21, 21, 0, tzinfo=UTC)
        self.record(100.0, start)
        self.record(100.3, start + timedelta(minutes=1))
        with mock.patch.object(bridge, "log", logs.append):
            self.assertTrue(self.tracker.history.flush("charging interval"))
        self.assertEqual(logs, ["history flush on charging interval: "
                                "0.300 kWh across 1 bucket(s), 1 day doc(s)"])

    def test_a_flush_with_nothing_pending_stays_silent(self):
        logs = []
        with mock.patch.object(bridge, "log", logs.append):
            self.assertTrue(self.tracker.history.flush("shutdown"))
        self.assertEqual(logs, [])

    def test_a_failed_flush_logs_only_the_failure(self):
        logs = []
        start = datetime(2026, 10, 21, 21, 0, tzinfo=UTC)
        self.record(100.0, start)
        self.db.fail_writes = True
        self.record(100.3, start + timedelta(minutes=1))
        with mock.patch.object(bridge, "log", logs.append):
            self.assertFalse(self.tracker.history.flush("charging interval"))
        self.assertEqual(len(logs), 1)
        self.assertIn("history flush failed", logs[0])


class SessionCloseTests(HistoryBase):
    """The 3 -> not-3 edge is a flush point, exactly once per close."""

    def observe(self, state, **fields):
        payload = {"vehicle": 1, "session_energy": 0, "elapsed": 0}
        payload.update(fields)
        when = datetime(2026, 10, 21, 22, 0, tzinfo=UTC)
        with mock.patch.object(bridge, "_utcnow", return_value=when):
            self.tracker.observe({"state": state, **payload})

    def test_a_session_close_flushes_exactly_once(self):
        start = datetime(2026, 10, 21, 21, 0, tzinfo=UTC)
        self.tracker.has_state = True
        self.tracker.state = 3
        self.tracker.previous_state = 3
        self.record(100.0, start)
        self.record(110.0, start + timedelta(minutes=30))  # pending 10
        self.observe(1)
        (write,) = self.history_writes()
        self.assertEqual(write[2], "2026-10-21")
        self.assertAlmostEqual(self.db.data["history"]["2026-10-21"]["kwh"], 10.0)
        # Later ticks have no edge left and add no writes.
        self.observe(1)
        self.observe(1)
        self.assertEqual(len(self.history_writes()), 1)

    def test_a_close_with_nothing_pending_writes_nothing(self):
        self.tracker.has_state = True
        self.tracker.state = 3
        self.tracker.previous_state = 3
        self.observe(1)
        self.assertEqual(self.history_writes(), [])


class BudgetSimulationTests(HistoryBase):
    """The write budget: <= 12/hour charging, 0 idle, +1 per boundary (issue #94)."""

    def test_two_charging_hours_then_an_idle_hour(self):
        start = datetime(2026, 10, 21, 20, 0, tzinfo=UTC)
        total = 100.0
        self.record(total, start)  # the baseline
        cumulative = []
        # One observation per 10 s (the HTTP poll cadence), 2 h charging at
        # 3.6 kW (10 Wh per tick), then 1 h idle.
        for second in range(10, 3 * 3600, 10):
            charging = second < 2 * 3600
            if charging:
                total += 10.0 / 3600.0
                self.record(total, start + timedelta(seconds=second))
            self.clock.advance(10)
            self.tracker.state = 3 if charging else 1
            self.tracker.consider_history_flush()
            cumulative.append(len(self.history_writes()))
        first_hour = cumulative[358]  # writes through 20:59:50 (t=3590)
        second_hour = cumulative[718]  # through 21:59:50 (t=7190)
        idle_hour = cumulative[-1]  # through 22:59:50
        # Charging hours: 11 interval flushes in hour one, 11 plus the one
        # rollover write in hour two -- both inside the 12/hour bound.
        self.assertEqual(first_hour, 11)
        self.assertEqual(second_hour - first_hour, 12)
        self.assertLessEqual(first_hour, 12)
        self.assertLessEqual(second_hour - first_hour, 13)
        # The idle hour wrote nothing at all, and the tail of the charge
        # (after 21:55's flush) is still pending for shutdown.
        self.assertEqual(idle_hour, second_hour)
        self.assertEqual(len(self.history_writes()), 23)
        self.assertGreater(self.tracker.history.pending_kwh, 0.0)
        # The shutdown drain is the one remaining write.
        self.assertTrue(self.tracker.history.flush("shutdown"))
        self.assertEqual(len(self.history_writes()), 24)
        doc = self.db.data["history"]["2026-10-21"]
        self.assertAlmostEqual(doc["kwh"], total - 100.0)
        self.assertEqual(sorted(doc["hours"]), ["20", "21"])
        self.assertAlmostEqual(doc["kwh"], doc["hours"]["20"] + doc["hours"]["21"])


class SinkIntervalTests(unittest.TestCase):
    """The apply path and the scheduler tick both resolve the interval."""

    def setUp(self):
        self.db = FakeDB()
        self.notifier = _RecordingNotifier()
        self.clock = _Clock()
        self.tracker = bridge.StatusTracker(
            self.db,
            history=bridge.HistoryAccumulator(
                self.db, flush_sec=300.0, clock=self.clock
            ),
        )
        self.tracker.seeded = True
        self.sink = bridge.StatusSink(self.db, self.tracker, self.notifier)

    def apply(self, when, **overrides):
        boot = self.clock()
        with mock.patch.object(bridge, "_localnow", return_value=when), mock.patch.object(
            bridge.time, "clock_gettime", return_value=boot, create=True
        ), mock.patch.object(bridge.time, "monotonic", return_value=boot):
            fields = bridge.parse_status(status_payload(**overrides))
            self.sink.apply_status(fields, "http")

    def history_writes(self):
        return [write for write in self.db.writes if write[1] == "history"]

    def test_charging_applies_flush_on_the_interval(self):
        start = datetime(2026, 10, 21, 21, 0, tzinfo=UTC)
        self.apply(start, total_energy=100)
        self.apply(start, state=3, session_energy=0, elapsed=0, total_energy=100)
        # The interval is measured from the first pending delta, not from
        # the charging start: energy that just arrived is not due yet.
        self.clock.advance(290)
        self.apply(start + timedelta(seconds=290), state=3, total_energy=101)
        self.assertEqual(self.history_writes(), [])
        self.clock.advance(290)
        self.apply(start + timedelta(seconds=580), state=3, total_energy=102)
        self.assertEqual(self.history_writes(), [])  # 290 s of pending: not due
        self.clock.advance(10)
        self.apply(start + timedelta(seconds=590), state=3, total_energy=102.1)
        (write,) = self.history_writes()
        self.assertEqual(write[2], "2026-10-21")
        self.assertEqual(write[4], ["kwh", "hours.`21`", "updated_at"])
        self.assertAlmostEqual(write[3]["kwh"]._value, 2.1)

    def test_the_scheduler_tick_flushes_without_a_new_apply(self):
        # A charger gone silent mid-charge: the pending energy still flushes
        # on schedule, from the status loop's tick.
        start = datetime(2026, 10, 21, 21, 0, tzinfo=UTC)
        self.apply(start, state=3, session_energy=100, elapsed=600, total_energy=100)
        self.apply(start, state=3, session_energy=140, elapsed=700, total_energy=100.04)
        self.assertAlmostEqual(self.tracker.history.pending_kwh, 0.04)
        self.clock.advance(300)
        self.sink.consider_history_flush()
        (write,) = self.history_writes()
        self.assertAlmostEqual(write[3]["kwh"]._value, 0.04)

    def test_apply_checkpoints_a_growing_block(self):
        start = datetime(2026, 10, 21, 21, 0, tzinfo=UTC)
        self.apply(start, state=3, session_energy=0, elapsed=0, total_energy=100)
        self.clock.advance(300)
        self.apply(start + timedelta(seconds=300), state=3, session_energy=150,
                   elapsed=300, total_energy=100.15)
        (row,) = self.db.data["sessions"].values()
        self.assertEqual(row["wh"], 150)
        self.assertIs(row["open"], True)

    def test_scheduler_covers_a_silent_charger_without_duplicate_writes(self):
        start = datetime(2026, 10, 21, 21, 0, tzinfo=UTC)
        self.apply(start, state=3, session_energy=0, elapsed=0, total_energy=100)
        self.clock.advance(60)
        self.apply(start + timedelta(seconds=60), state=3, session_energy=30,
                   elapsed=60, total_energy=100.03)
        self.assertFalse(self.db.data.get("sessions"))
        self.clock.advance(300)
        checkpoint = self.tracker.consider_session_checkpoint
        with mock.patch.object(bridge.time, "clock_gettime", return_value=self.clock()):
            with mock.patch.object(self.tracker, "consider_session_checkpoint") as consider:
                def locked_checkpoint():
                    self.assertTrue(self.sink._lock.locked())
                    checkpoint()

                consider.side_effect = locked_checkpoint
                bridge._status_scheduler_tick(self.sink)
                self.assertEqual(consider.call_count, 2)
        self.assertEqual([w[1] for w in self.db.writes if w[1] in ("history", "sessions")],
                         ["history", "sessions"])
        (row,) = self.db.data["sessions"].values()
        self.assertEqual(row["wh"], 30)

    def test_idle_energy_waits_for_a_non_interval_flush_point(self):
        # Standby creep while idle never triggers the interval (0 idle
        # writes); the energy rides until a rollover, close or shutdown.
        start = datetime(2026, 10, 21, 21, 0, tzinfo=UTC)
        self.apply(start, total_energy=100)
        self.clock.advance(600)
        self.apply(start + timedelta(seconds=600), total_energy=100.01)
        self.assertEqual(self.history_writes(), [])
        self.assertAlmostEqual(self.tracker.history.pending_kwh, 0.01)
        self.assertTrue(self.tracker.history.flush("shutdown"))
        (write,) = self.history_writes()
        self.assertAlmostEqual(write[3]["kwh"]._value, 0.01)

    def test_a_session_close_through_the_sink_flushes_once(self):
        start = datetime(2026, 10, 21, 21, 0, tzinfo=UTC)
        self.apply(start, total_energy=100)
        self.apply(start, state=3, session_energy=0, elapsed=0, total_energy=100)
        self.clock.advance(1800)
        self.apply(
            start + timedelta(minutes=30),
            state=3,
            session_energy=500,
            total_energy=105,
        )
        self.assertEqual(self.history_writes(), [])  # pending, no flush point yet
        self.clock.advance(60)
        self.apply(
            start + timedelta(minutes=31),
            state=1,
            session_energy=500,
            total_energy=105,
        )
        (write,) = self.history_writes()
        self.assertEqual(write[3]["kwh"]._value, 5.0)
        self.clock.advance(60)
        self.apply(start + timedelta(minutes=32), state=1, total_energy=105)
        self.assertEqual(len(self.history_writes()), 1)


class ShutdownDrainTests(unittest.TestCase):
    """run() drains the accumulator once the loops stop (the SIGTERM path)."""

    def test_stop_drains_pending_history_before_checkpointing_the_open_block(self):
        db = FakeDB()

        def stopped_charging(
            _db, _host, _auth, _transport, _interval, _source, sink, _counter
        ):
            # The sink the loops share: one baseline observation, then a
            # charging burst, then the stop event (SIGTERM/SIGINT) ends the
            # command loop with the energy still pending.
            start = datetime(2026, 10, 21, 21, tzinfo=UTC)
            for elapsed, wh in ((0, 0), (60, 40)):
                with (
                    mock.patch.object(bridge, "_utcnow", return_value=start + timedelta(seconds=elapsed)),
                    mock.patch.object(bridge.time, "clock_gettime", return_value=100 + elapsed),
                ):
                    sink.apply_status(bridge.parse_status(status_payload(
                        state=3, total_energy=100 + wh / 1000, session_energy=wh, elapsed=elapsed,
                    )), "http")

        with mock.patch.object(bridge, "status_loop"), mock.patch.object(
            bridge, "config_loop"
        ), mock.patch.object(bridge, "settings_loop"), mock.patch.object(
            bridge, "schedule_loop"
        ), mock.patch.object(
            bridge, "notifications_loop"
        ), mock.patch.object(
            bridge, "claims_loop"
        ), mock.patch.object(
            bridge, "command_loop", side_effect=stopped_charging
        ):
            bridge.run(
                db,
                bridge.ChargerHost("charger"),
                None,
                (10, 60, 60, 300, 5, 60, 300),
                object(),  # every consumer is mocked
                bridge.WatchdogConfig(enabled=False),
            )
        history = db.data.get("history", {})
        (day,) = history
        self.assertAlmostEqual(history[day]["kwh"], 0.04)
        (hour,) = history[day]["hours"]
        self.assertAlmostEqual(history[day]["hours"][hour], 0.04)
        (checkpoint,) = db.data["sessions"].values()
        self.assertIs(checkpoint["open"], True)
        self.assertEqual(checkpoint["wh"], 40)
        self.assertEqual(checkpoint["intervals"][0]["wh"], 40)
        self.assertEqual([write[1] for write in db.writes if write[1] in ("history", "sessions")],
                          ["history", "sessions"])

    def test_real_shutdown_joins_then_drains_history_checkpoint_and_pending_before_day_close(self):
        db = FakeDB()
        events = []
        start = datetime(2026, 10, 21, 21, tzinfo=UTC)

        class IdleThread:
            def __init__(self, *, target, **_kwargs):
                self.target = target

            def start(self):
                pass

            def join(self, *, timeout):
                events.append(f"join:{self.target.__name__}")

        def stopped_charging(*args):
            sink = args[-2]
            for elapsed, wh in ((0, 0), (60, 40)):
                with (
                    mock.patch.object(bridge, "_utcnow", return_value=start + timedelta(seconds=elapsed)),
                    mock.patch.object(bridge.time, "clock_gettime", return_value=100 + elapsed),
                ):
                    sink.apply_status(bridge.parse_status(status_payload(
                        state=3, total_energy=100 + wh / 1000, session_energy=wh, elapsed=elapsed,
                    )), "http")
            db.fail_writes = True
            sink.tracker._write_session("earlier", {
                "started_at": start - timedelta(days=1), "ended_at": start - timedelta(hours=23),
                "wh": 1000, "elapsed": 3600,
            })
            db.fail_writes = False
            self.assertIn("earlier", sink.tracker.pending_sessions)

        check = bridge.StatusSink._check_day_close

        def record_check(sink, **kwargs):
            if kwargs.get("draining"):
                self.assertTrue(sink._lock.locked())
                events.extend(
                    "history" if collection == "history" else
                    "checkpoint" if payload.get("open") else "pending retry"
                    for _, collection, _, payload, _ in db.writes
                    if collection in ("history", "sessions")
                )
                self.assertFalse(sink.tracker.pending_sessions)
                events.append("day-close")
            return check(sink, **kwargs)

        with (
            mock.patch.object(bridge.threading, "Thread", IdleThread),
            mock.patch.object(bridge, "command_loop", side_effect=stopped_charging),
            mock.patch.object(bridge.StatusSink, "_check_day_close", record_check),
        ):
            bridge.run(
                db, bridge.ChargerHost("charger"), None, (10, 60, 60, 300, 5, 60, 300),
                object(), bridge.WatchdogConfig(enabled=False), reconcile=bridge.ReconcileConfig(3600),
            )
        self.assertEqual(events, [
            "join:reconcile_loop", "history", "checkpoint", "pending retry", "day-close",
        ])

    def test_the_drain_waits_for_an_apply_holding_the_sink_lock(self):
        # The drain must serialize with the applies on the sink's lock, not
        # touch the accumulator beside them: with the lock held (an apply
        # mid-flight on a still-running daemon loop thread), the drain
        # blocks; once released it flushes the pending energy.
        db = FakeDB()
        notifier = _RecordingNotifier()
        tracker = bridge.StatusTracker(
            db, history=bridge.HistoryAccumulator(db)
        )
        tracker.seeded = True
        sink = bridge.StatusSink(db, tracker, notifier)
        start = datetime(2026, 10, 21, 21, 0, tzinfo=UTC)
        with mock.patch.object(bridge, "_localnow", return_value=start):
            tracker.record_history(100.0)
            tracker.record_history(100.04)
        started = threading.Event()
        drained = threading.Event()

        def drain():
            started.set()
            sink.drain_history()
            drained.set()

        with sink._lock:
            thread = threading.Thread(target=drain, daemon=True)
            thread.start()
            self.assertTrue(started.wait(5))
            # An unlockable drain would finish near-instantly here.
            self.assertFalse(drained.wait(0.2))
        self.assertTrue(drained.wait(5))
        thread.join(5)
        (write,) = [w for w in db.writes if w[1] == "history"]
        self.assertEqual(write[2], "2026-10-21")
        self.assertAlmostEqual(write[3]["kwh"]._value, 0.04)


class HistoryEnvTests(unittest.TestCase):
    """main() parses the new tunable like the other intervals."""

    def run_main(self, env=None):
        with mock.patch.dict(bridge._FILE_ENV, {}, clear=True), mock.patch.dict(
            os.environ, env or {}, clear=True
        ), mock.patch.object(
            bridge, "init_firestore", return_value=FakeDB()
        ), mock.patch.object(
            bridge, "run"
        ) as run, mock.patch.object(
            bridge, "log"
        ), mock.patch.object(
            bridge, "ChargerTransport"
        ):
            bridge.main()
        return run

    def test_defaults(self):
        run = self.run_main()
        self.assertEqual(run.call_args.kwargs["history"], bridge.HistoryConfig(300.0))

    def test_overrides(self):
        run = self.run_main({"HISTORY_FLUSH_SEC": "120"})
        self.assertEqual(run.call_args.kwargs["history"], bridge.HistoryConfig(120.0))

    def assert_bad_tunable_exits(self, name, raw):
        """main() must stop on a bad tunable, and only on that.

        init_firestore is patched (a missing service-account key exits just
        as loudly), so the tunable validation at the top of main() is the
        only exit source exercised, and the message must name the offending
        tunable.
        """
        with mock.patch.dict(bridge._FILE_ENV, {}, clear=True), mock.patch.dict(
            os.environ, {name: raw}, clear=True
        ), mock.patch.object(
            bridge, "init_firestore", return_value=FakeDB()
        ), mock.patch.object(
            bridge, "run"
        ), mock.patch.object(
            bridge, "log"
        ), mock.patch.object(
            bridge, "ChargerTransport"
        ):
            with self.assertRaises(SystemExit) as cm:
                bridge.main()
        self.assertIn(name, str(cm.exception))

    def test_unparseable_values_exit_loudly(self):
        self.assert_bad_tunable_exits("HISTORY_FLUSH_SEC", "soon")

    def test_non_finite_values_exit_loudly(self):
        for raw in ("nan", "inf"):
            with self.subTest(raw=raw):
                self.assert_bad_tunable_exits("HISTORY_FLUSH_SEC", raw)

    def test_non_positive_values_exit_loudly(self):
        for raw in ("-1", "0"):
            with self.subTest(raw=raw):
                self.assert_bad_tunable_exits("HISTORY_FLUSH_SEC", raw)


class HistoryPlausibilityTests(HistoryBase):
    """record_history plausibility ceiling and transient-zero guard (#148)."""

    def test_one_second_spike_from_zero_is_rejected_logged_and_rebaselined(self):
        start = datetime(2026, 11, 8, 22, 32, 31, tzinfo=UTC)
        logs = []
        with mock.patch.object(bridge, "log", logs.append):
            self.record(0.0, start)
            self.record(385.284, start + timedelta(seconds=1))
        self.assertEqual(self.tracker.history.pending_kwh, 0.0)
        self.assertEqual(self.history_writes(), [])
        self.assertEqual(self.tracker.total_energy, 385.284)
        self.assertEqual(len(logs), 1)
        self.assertIn("history step dropped", logs[0])
        self.assertIn("385.284 kWh", logs[0])
        self.assertIn("1 s", logs[0])
        # Subsequent plausible step after rebaselining is attributed cleanly.
        self.record(386.0, start + timedelta(minutes=10, seconds=1))
        self.assertAlmostEqual(self.tracker.history.pending_kwh, 0.716)

    def test_implausible_jump_from_nonzero_baseline_is_rejected(self):
        start = datetime(2026, 11, 8, 22, 32, 31, tzinfo=UTC)
        logs = []
        with mock.patch.object(bridge, "log", logs.append):
            self.record(385.284, start)
            self.record(770.568, start + timedelta(seconds=1))
        self.assertEqual(self.tracker.history.pending_kwh, 0.0)
        self.assertEqual(self.tracker.total_energy, 770.568)
        self.assertTrue(any("history step dropped" in line for line in logs))

    def test_transient_zero_does_not_wipe_baseline_or_cause_spike(self):
        start = datetime(2026, 11, 8, 22, 32, 20, tzinfo=UTC)
        logs = []
        with mock.patch.object(bridge, "log", logs.append):
            self.record(385.284, start)
            self.record(0.0, start + timedelta(seconds=11))
            self.assertEqual(self.tracker.total_energy, 385.284)
            self.record(385.284, start + timedelta(seconds=12))
        self.assertEqual(self.tracker.history.pending_kwh, 0.0)
        self.assertEqual(self.history_writes(), [])
        self.assertEqual(self.tracker.total_energy, 385.284)
        self.assertEqual(len(logs), 1)
        self.assertIn("transient total_energy=0", logs[0])

    def test_transient_zero_preserves_outage_gap_for_legitimate_recovery(self):
        start = datetime(2026, 11, 8, 20, 0, 0, tzinfo=UTC)
        self.record(385.284, start)
        # Charger goes offline for 2 hours, reconnects with transient 0, then
        # reports +4.716 kWh 1 second later: gap must still measure from start.
        self.record(0.0, start + timedelta(hours=2))
        self.record(390.0, start + timedelta(hours=2, seconds=1))
        self.assertAlmostEqual(self.tracker.history.pending_kwh, 4.716)
        self.assertEqual(self.tracker.total_energy, 390.0)

    def test_transient_zero_after_seed_preserves_seeded_baseline(self):
        self.db.data["status"] = {"current": {"total_energy": 385.284, "state": 1}}
        tracker = bridge.StatusTracker(
            self.db,
            history=bridge.HistoryAccumulator(
                self.db, flush_sec=self.FLUSH, clock=self.clock
            ),
        )
        self.assertTrue(tracker.seed())
        now = datetime(2026, 11, 8, 22, 32, 31, tzinfo=UTC)
        with mock.patch.object(bridge, "_localnow", return_value=now), mock.patch.object(
            bridge.time, "clock_gettime", return_value=1000.0, create=True
        ), mock.patch.object(bridge.time, "monotonic", return_value=1000.0):
            tracker.record_history(0.0)
            self.assertEqual(tracker.total_energy, 385.284)
            tracker.record_history(385.5)
        self.assertAlmostEqual(tracker.history.pending_kwh, 0.216)

    def test_genuine_nonzero_reset_still_rebaselines(self):
        start = datetime(2026, 11, 8, 21, 0, 0, tzinfo=UTC)
        logs = []
        with mock.patch.object(bridge, "log", logs.append):
            self.record(100.0, start)
            self.record(40.0, start + timedelta(seconds=10))
        self.assertEqual(self.tracker.total_energy, 40.0)
        self.assertEqual(self.tracker.history.pending_kwh, 0.0)
        self.assertEqual(logs, ["total_energy reset; rebaselining history"])
        self.record(41.0, start + timedelta(minutes=10))
        self.assertAlmostEqual(self.tracker.history.pending_kwh, 1.0)

    def test_legitimate_multi_hour_outage_recovery_is_accepted(self):
        start = datetime(2026, 11, 8, 18, 0, 0, tzinfo=UTC)
        self.record(385.284, start)
        self.record(395.284, start + timedelta(hours=2))
        self.assertAlmostEqual(self.tracker.history.pending_kwh, 10.0)
        self.assertEqual(self.tracker.total_energy, 395.284)

    def test_non_finite_readings_are_ignored(self):
        start = datetime(2026, 11, 8, 21, 0, 0, tzinfo=UTC)
        self.record(100.0, start)
        self.record(float("nan"), start + timedelta(seconds=10))
        self.record(float("inf"), start + timedelta(seconds=20))
        self.assertEqual(self.tracker.total_energy, 100.0)
        self.assertEqual(self.tracker.history.pending_kwh, 0.0)


if __name__ == "__main__":
    unittest.main()
