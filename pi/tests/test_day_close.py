"""History close decisions and the status/flush hooks, with no network I/O."""

import os
import re
import sys
import time
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bridge  # noqa: E402
import status_sink  # noqa: E402
import status_tracker  # noqa: E402
from day_close import DayClosePublisher, closable  # noqa: E402
from fakes import FakeBatch, FakeDB, FakeDocument, FakeQuery  # noqa: E402
from write_policy import WritePolicy  # noqa: E402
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


class ShutdownBudgetTests(unittest.TestCase):
    def test_stop_budget_matches_shipped_systemd_unit(self):
        unit = Path(__file__).resolve().parents[1] / "chelevse-bridge.service"
        section = None
        continued = ""
        timeouts = []
        for raw in unit.read_text(encoding="utf-8").split("\n"):
            line = raw.strip(" \t\r")
            if line.startswith(("#", ";")):
                continue
            line = continued + line
            if line.endswith("\\"):
                continued = line[:-1] + " "
                continue
            continued = ""
            if line.startswith("[") and line.endswith("]"):
                section = line
            elif section == "[Service]":
                key, sep, value = line.partition("=")
                if sep and key.rstrip(" \t") == "TimeoutStopSec":
                    timeouts.append(value.strip(" \t"))
        self.assertEqual(len(timeouts), 1, "expected exactly one [Service] TimeoutStopSec")
        self.assertTrue(re.fullmatch(r"[0-9]+", timeouts[0]), "expected integer seconds")
        self.assertEqual(int(timeouts[0]), status_sink.SHUTDOWN_STOP_SECONDS)


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(time.tzset)
        self.enterContext(mock.patch.dict(os.environ, {"TZ": "UTC"}))
        time.tzset()
        self.db = FakeDB()
        self.db.data["history"] = {DAY: dict(DAY_DOC)}
        self.now = datetime(2026, 11, 1, 1, tzinfo=UTC)
        self.clock = 0
        self.status_clock = 0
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
        self.marker_reads = []
        read = FakeDocument.get
        update = FakeDocument.update

        def observe_read(ref, **kwargs):
            if ref.collection == "history":
                self.assert_marker_rpc(kwargs)
                self.marker_reads.append(ref.id)
            return read(ref, **kwargs)

        def observe_update(ref, fields, *, option, **kwargs):
            if ref.collection == "history":
                self.assert_marker_rpc(kwargs)
                self.assertIsNotNone(option)
            result = update(ref, fields, option=option, **kwargs)
            if ref.collection == "history" and "closed_at" in fields:
                self.db.data["history"][ref.id]["closed_at"] = self.now
            return result

        self.enterContext(mock.patch.object(FakeDocument, "get", observe_read))
        self.enterContext(mock.patch.object(FakeDocument, "update", observe_update))

    def assert_marker_rpc(self, kwargs):
        assert self.sink._lock.locked()
        assert kwargs == {"retry": None, "timeout": 1}, kwargs

    def new_sink(self, historical_days=3):
        history = bridge.HistoryAccumulator(self.db, clock=lambda: self.clock)
        tracker = bridge.StatusTracker(self.db, history=history)
        tracker.seeded = True
        return bridge.StatusSink(
            self.db,
            tracker,
            mock.Mock(),
            policy=WritePolicy(clock=lambda: self.status_clock),
            day_close=DayClosePublisher(
                self.db, counter=self.counter, localnow=bridge._localnow, clock=lambda: self.clock,
                **({} if historical_days is None else {"historical_days": historical_days}),
            ),
        )

    def observe(self, state=2, total=100, session=1.0, elapsed=0, **extra):
        self.boot += 120
        self.sink.apply_status(
            {"state": state, "total_energy": total, "session_energy": session,
             "elapsed": elapsed, **extra}, "http"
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

    def test_rollback_reopens_observed_day_even_if_clock_advances_after_meter_record(self):
        self.observe()
        self.observe()
        self.assertEqual(self.db.data["status"]["current"]["local_date"], TODAY.isoformat())
        self.assertIs(self.db.data["history"][DAY]["reopened"], False)
        advanced = self.now
        self.now -= timedelta(hours=2)
        tracker = self.sink.tracker
        record = tracker.record_history

        def record_then_step(*args, **kwargs):
            record(*args, **kwargs)
            self.now = advanced

        with mock.patch.object(tracker, "record_history", side_effect=record_then_step):
            self.observe(total=100.1)

        self.assertAlmostEqual(tracker.history.pending_for_day(DAY), 0.1)
        self.assertIs(self.db.data["history"][DAY]["reopened"], True)
        self.assertEqual(
            [(write[1], write[2]) for write in self.db.writes[-2:]],
            [("history", DAY), ("status", "current")],
        )
        self.assertEqual(self.db.writes[-1][3]["local_date"], DAY)

    def test_date_only_replay_publishes_inside_trigger_gap_and_does_not_change_health(self):
        self.db.data["history"].clear()
        self.observe(session=None)
        advanced = self.now
        unchanged = self.db.data["status"]["current"]
        mqtt = mock.Mock(connected=True, announced=True, mqtt_ready=True)
        transport = ("mqtt", True, True)
        self.assertFalse(bridge._mqtt_transport_state(mqtt, transport)[-1])

        self.now -= timedelta(hours=2)
        self.observe(session=None)
        self.assertEqual(self.db.writes[-1][2:4], ("current", {**unchanged, "local_date": DAY}))
        self.now = advanced
        self.observe(session=None)
        self.assertEqual(self.db.data["status"]["current"]["local_date"], DAY)
        self.status_clock = 10
        self.assertTrue(self.sink.publish_pending())
        self.assertEqual(self.db.writes[-1][3], unchanged)
        self.assertFalse(bridge._mqtt_transport_state(mqtt, transport)[-1])
        self.assertNotIn("health", self.db.data["status"])

    def test_date_flapping_writes_at_most_once_per_ten_seconds(self):
        advanced = self.now
        replay = advanced - timedelta(hours=2)
        self.db.data["history"].clear()
        self.observe(session=None)
        self.db.writes.clear()
        for window, first, second in ((0, replay, advanced), (10, advanced, replay), (20, replay, advanced)):
            self.status_clock = window
            for _ in range(8):
                self.now = first
                self.observe(session=None)
                self.now = second
                self.observe(session=None)
            self.assertEqual(len(self.db.writes), window // 10 + 1)
            self.assertEqual(self.db.writes[-1][3]["local_date"], first.date().isoformat())
        self.status_clock = 29.99
        self.assertFalse(self.sink.publish_pending())
        self.status_clock = 30
        self.assertTrue(self.sink.publish_pending())
        self.assertEqual(self.db.writes[-1][3]["local_date"], TODAY.isoformat())

    def test_offline_and_mqtt_liveness_merges_preserve_settlement_metadata(self):
        self.observe()
        self.observe()
        self.now -= timedelta(hours=2)
        self.sink.apply_offline("test")
        self.sink.apply_status({}, "mqtt", arrival=1, status_fresh=False)
        for write in self.db.writes[-2:]:
            self.assertEqual(set(write[3]), {"charger_online", "updated_at"})
        current = self.db.data["status"]["current"]
        self.assertEqual(current["local_date"], TODAY.isoformat())

    def enter_published_cooldown(self):
        advanced = self.now
        self.now -= timedelta(hours=2)
        self.observe()
        self.now = advanced
        self.observe()
        self.observe()
        self.assertEqual(self.db.data["status"]["current"]["local_date"], TODAY.isoformat())
        self.assertIn("day_start", self.db.data["history"][DAY])
        self.status_clock = self.clock = 1
        self.now -= timedelta(hours=2)
        return advanced

    def rollback_with_failed_reopen(self):
        advanced = self.enter_published_cooldown()
        with mock.patch.object(FakeBatch, "commit", side_effect=RuntimeError("reopen failed")):
            self.observe(total=100.1)
        self.assertIsNone(self.db.data["status"]["current"]["local_date"])
        self.assertEqual(self.db.writes[-1][1:], ("status", "current", {"local_date": None}, True))
        self.assertIs(self.db.data["history"][DAY]["reopened"], False)
        self.assertAlmostEqual(self.sink.tracker.history.pending_for_day(DAY), 0.1)
        return advanced

    def test_failed_reopen_withdraws_date_during_cooldown_until_reopen_lands(self):
        self.rollback_with_failed_reopen()
        self.status_clock = self.clock = 10
        self.observe(total=100.1)
        self.assertIsNone(self.db.data["status"]["current"]["local_date"])
        self.assertFalse(self.sink.publish_pending())
        self.status_clock = self.clock = 31
        self.observe(total=100.1)
        self.assertIs(self.db.data["history"][DAY]["reopened"], True)
        self.assertEqual(self.db.data["status"]["current"]["local_date"], DAY)
        self.assertEqual([write[1] for write in self.db.writes[-2:]], ["history", "status"])

    def test_failed_reopen_retries_observed_day_after_clock_advances(self):
        advanced = self.rollback_with_failed_reopen()
        self.now = advanced
        self.status_clock = self.clock = 2
        self.observe(total=100.1)
        self.assertIs(self.db.data["history"][DAY]["reopened"], False)
        self.assertIsNone(self.db.data["status"]["current"]["local_date"])
        self.status_clock = self.clock = 10
        self.assertFalse(self.sink.publish_pending())

        self.status_clock = self.clock = 31
        self.observe(total=100.1)
        self.assertIs(self.db.data["history"][DAY]["reopened"], True)
        self.assertEqual(self.db.data["status"]["current"]["local_date"], TODAY.isoformat())
        self.assertFalse(self.sink.publish_pending())

    def test_unacknowledged_withdrawal_retries_without_telemetry(self):
        self.enter_published_cooldown()
        current = dict(self.db.data["status"]["current"])
        write = self.sink.status_doc.set

        def lost_ack(*args, **kwargs):
            write(*args, **kwargs)
            raise RuntimeError("lost status acknowledgement")

        with (
            mock.patch.object(FakeBatch, "commit", side_effect=RuntimeError("reopen failed")),
            mock.patch.object(self.sink.status_doc, "set", side_effect=lost_ack),
        ):
            with self.assertRaisesRegex(RuntimeError, "lost status acknowledgement"):
                self.observe(total=100.1)
        self.assertIsNone(self.db.data["status"]["current"]["local_date"])
        self.assertEqual(self.sink.policy.last_write_at, 0)
        self.status_clock = 302
        self.assertTrue(self.sink.publish_pending())
        self.assertEqual(self.db.writes[-1][1:], ("status", "current", {"local_date": None}, True))
        self.assertEqual(self.db.data["status"]["current"], {**current, "local_date": None})
        self.assertEqual(self.sink.policy.last_write_at, 0)
        self.assertFalse(self.sink.publish_pending())

    def test_stale_date_retry_merges_only_date_without_refreshing_liveness(self):
        self.db.data["history"].clear()
        self.observe(state=3, updated_at=self.now, power=100)
        current = dict(self.db.data["status"]["current"])
        original_watermarks = (self.sink._published_applies, self.sink.policy.last_write_at)
        self.now -= timedelta(hours=2)
        self.status_clock = 1
        with mock.patch.object(self.sink.status_doc, "set", side_effect=RuntimeError("status failed")):
            with self.assertRaisesRegex(RuntimeError, "status failed"):
                self.observe(state=3, updated_at=bridge.firestore.SERVER_TIMESTAMP, power=200)
        self.status_clock = 62
        due, watermark = self.sink.heartbeat_due()
        self.assertTrue(due)
        self.assertFalse(self.sink.publish_heartbeat(watermark))
        self.assertTrue(self.sink.publish_pending())
        self.assertEqual(self.db.writes[-1], ("update", "status", "current", {"local_date": DAY}, None))
        self.assertEqual(self.db.data["status"]["current"], {**current, "local_date": DAY})
        self.assertEqual(
            (self.sink._published_applies, self.sink.policy.last_write_at), original_watermarks,
        )
        self.assertFalse(self.sink.publish_pending())

    def test_startup_catch_up_is_bounded_and_write_once(self):
        existing = datetime(2026, 10, 31, tzinfo=UTC)
        self.db.data["history"].update({
            "2026-10-30": {**DAY_DOC, "closed_at": existing, "closed_kwh": 2.5},
            "2026-10-29": dict(DAY_DOC),
            "2026-10-28": dict(DAY_DOC),
        })
        self.sink.apply_status({"total_energy": 100}, "mqtt", complete=False)
        self.assertFalse(self.marker_reads)
        self.observe()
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
        self.observe()
        self.assertEqual(self.db.data["history"], before)
        self.assertEqual(len(self.marker_writes()), 2)
        self.assertEqual(len(self.close_logs()), 2)

    def test_legacy_utc_closed_day_is_not_backfilled_after_zone_change(self):
        closed = self.now - timedelta(minutes=30)
        legacy = {**DAY_DOC, "closed_at": closed, "closed_kwh": 2.5, "reopened": False}
        self.db.data["history"][DAY] = dict(legacy)
        with mock.patch.dict(os.environ, {"TZ": "Asia/Kathmandu"}):
            time.tzset()
            self.now = self.now.astimezone()
            self.observe()
            self.observe()
        self.assertIn(DAY, self.marker_reads)
        self.assertEqual(self.db.data["history"][DAY], legacy)
        self.assertFalse(self.db.commits)

    def test_catch_up_leaves_partial_and_out_of_window_bounds_provisional(self):
        legacy = {**DAY_DOC, "closed_at": self.now, "closed_kwh": 2.5}
        outside = (TODAY - timedelta(days=91)).isoformat()
        partial = {**legacy, "day_start": self.now - timedelta(days=1)}
        self.sink = self.new_sink(historical_days=None)
        self.db.data["history"] = {DAY: partial, outside: legacy}
        for _ in range(31):
            self.observe()
        self.assertEqual(self.db.data["history"], {DAY: partial, outside: legacy})
        self.assertNotIn(outside, self.marker_reads)
        self.assertFalse(self.db.commits)

    def test_reclose_after_zone_change_keeps_original_bounds(self):
        advanced = self.now
        self.now -= timedelta(hours=2)
        self.observe()
        self.now = advanced
        self.observe()
        self.observe()
        original = self.db.data["history"][DAY]
        bounds = {key: original[key] for key in ("day_start", "day_end")}
        with mock.patch.dict(os.environ, {"TZ": "Asia/Kathmandu"}):
            time.tzset()
            self.now = datetime(2026, 10, 31, 10).astimezone()
            self.observe(total=100.1)
            self.assertIs(self.db.data["history"][DAY]["reopened"], True)
            self.now = datetime(2026, 11, 1, 10).astimezone()
            self.observe(total=100.1)
            self.sink.drain_history()
        doc = self.db.data["history"][DAY]
        self.assertIs(doc["reopened"], False)
        self.assertAlmostEqual(doc["closed_kwh"], 2.6)
        self.assertEqual({key: doc[key] for key in bounds}, bounds)
        self.assertTrue(bounds.keys().isdisjoint(self.marker_writes()[-1][1]))

    def test_startup_checks_ninety_days_oldest_first_with_three_date_budget(self):
        self.sink = self.new_sink(historical_days=None)
        days = [(TODAY - timedelta(days=n)).isoformat() for n in range(90, 0, -1)]
        outside = (TODAY - timedelta(days=91)).isoformat()
        self.db.data["history"] = {day: dict(DAY_DOC) for day in [outside, *days]}
        for _ in range(31):
            before = len(self.marker_reads)
            self.observe()
            self.assertLessEqual(len(self.marker_reads) - before, 3)
        self.assertEqual([day for day, _, _ in self.marker_writes()], days)
        for day in days:
            with self.subTest(day=day):
                self.assertTrue({"day_start", "day_end"}.isdisjoint(self.db.data["history"][day]))
        self.assertNotIn(outside, self.marker_reads)
        before = len(self.marker_reads)
        self.observe()
        self.assertEqual(len(self.marker_reads), before)

    def test_live_gap_enrolls_oldest_three_then_the_rest(self):
        self.now = datetime(2026, 10, 31, tzinfo=UTC)
        self.observe()
        self.observe()
        days = [DAY, "2026-11-01", "2026-11-02", "2026-11-03"]
        self.db.data["history"].update({day: dict(DAY_DOC) for day in days})
        self.now = datetime(2026, 11, 4, tzinfo=UTC)
        current = self.now.date().isoformat()
        self.db.data["history"][current] = dict(DAY_DOC)
        before = len(self.marker_reads)
        self.observe()
        self.assertEqual(self.marker_reads[before:], [current, *days[:2]])
        self.assertEqual(self.db.data["history"][current], DAY_DOC)
        self.assertEqual([day for day, _, _ in self.marker_writes()], days[:2])
        self.observe()
        self.assertEqual([day for day, _, _ in self.marker_writes()], days)
        for day in days:
            with self.subTest(day=day):
                self.assertTrue({"day_start", "day_end"}.isdisjoint(self.db.data["history"][day]))

    def test_idle_midnight_closes_without_flushing_and_preserves_payload(self):
        self.now = datetime(2026, 10, 31, 23, 59, tzinfo=UTC)
        with mock.patch.object(self.sink.tracker.history, "flush") as flush:
            self.observe()
            self.assertFalse(self.marker_writes())
            self.now = datetime(2026, 11, 1, tzinfo=UTC)
            self.observe()
            reads = len(self.marker_reads)
            self.observe()
            self.assertEqual(len(self.marker_reads), reads)
            flush.assert_not_called()
        self.assertEqual(self.marker_writes(), [
            (
                DAY,
                {"closed_at": bridge.firestore.SERVER_TIMESTAMP, "closed_kwh": 2.5,
                  "reopened": False,
                  "day_start": datetime(2026, 10, 31, tzinfo=UTC),
                  "day_end": datetime(2026, 11, 1, tzinfo=UTC)},
                None,
            )
        ])
        doc = dict(self.db.data["history"][DAY])
        doc.pop("closed_at")
        doc.pop("closed_kwh")
        doc.pop("reopened")
        doc.pop("day_start")
        doc.pop("day_end")
        self.assertEqual(doc, DAY_DOC)
        self.assertIn("status observation", self.close_logs()[0])
        self.assertEqual(self.db.commits, [[self.db.writes[-2]]])
        self.assertEqual(set(self.db.data["status"]), {"current"})

    def test_midnight_settlement_waits_for_failed_open_lookup_and_live_classification(self):
        self.now = datetime(2026, 11, 1, tzinfo=UTC)
        started = self.now - timedelta(hours=1)
        self.db.collection("sessions").document("overnight").set({
            "started_at": started, "ended_at": self.now - timedelta(seconds=1),
            "wh": 6000, "counter_close_wh": 6000, "elapsed": 3599,
            "intervals": [{"started_at": started, "ended_at": self.now - timedelta(seconds=1),
                           "wh": 6000}],
            "open": True, "writer": "prior", "seq": 1,
        })
        self.db.data["status"] = {"current": {"state": 1, "total_energy": 100}}
        tracker = self.sink.tracker
        tracker.seeded = False
        with mock.patch.object(FakeQuery, "stream", side_effect=RuntimeError("offline")):
            tracker.seed()
            self.observe(state=3, session=6000, elapsed=3600, vehicle=1)
            self.assertFalse(self.marker_writes())
            self.assertTrue(tracker.session_recovery_pending)
        tracker._open_retry_at = 0
        self.observe(state=3, session=6100, elapsed=3720, vehicle=1)
        self.assertFalse(tracker.session_recovery_pending)
        self.assertFalse(self.marker_writes())
        self.observe(state=1, session=6100, elapsed=3720, vehicle=1)
        self.assertFalse(tracker.pending_sessions)
        self.assertNotIn("open", self.db.data["sessions"]["overnight"])
        self.observe(state=1, session=6100, elapsed=3720, vehicle=1)
        self.assertEqual([day for day, _, _ in self.marker_writes()], [DAY])

    def test_failed_open_lookup_does_not_lose_observed_day_bounds(self):
        self.now = datetime(2026, 10, 31, 23, 59, tzinfo=UTC)
        tracker = self.sink.tracker
        with mock.patch.object(FakeQuery, "stream", side_effect=RuntimeError("offline")):
            self.observe()
            self.assertTrue(tracker.session_recovery_pending)
            self.assertFalse(self.marker_writes())
        self.now += timedelta(minutes=2)
        tracker._open_retry_at = 0
        self.observe()
        self.observe()
        doc = self.db.data["history"][DAY]
        self.assertEqual((doc["closed_kwh"], doc.get("day_start"), doc.get("day_end")), (
            2.5, datetime(2026, 10, 31, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC),
        ))

    def test_two_midnights_keep_bounds_through_recovery_and_a_failed_commit(self):
        self.now = datetime(2026, 10, 31, 23, 59, tzinfo=UTC)
        tracker = self.sink.tracker
        self.db.data["history"][TODAY.isoformat()] = {
            **DAY_DOC, "closed_at": self.now, "closed_kwh": 2.0,
        }
        with mock.patch.object(FakeQuery, "stream", side_effect=RuntimeError("offline")):
            self.observe()
            self.now += timedelta(minutes=2)
            self.sink.drain_history()  # Scheduler time cannot witness a midnight.
            tracker._open_retry_at = 0
            self.observe()
            self.assertIs(self.db.data["history"][TODAY.isoformat()].get("reopened"), True)
            self.now += timedelta(days=1)
            tracker._open_retry_at = 0
            self.observe()
            self.assertFalse(self.marker_writes())

        tracker._open_retry_at = 0
        with mock.patch.object(FakeBatch, "commit", side_effect=RuntimeError("offline")):
            self.observe()
        self.assertFalse(self.marker_writes())
        self.clock += 3600
        self.observe()
        doc = self.db.data["history"][DAY]
        self.assertEqual((doc["closed_kwh"], doc.get("day_start"), doc.get("day_end")), (
            2.5, datetime(2026, 10, 31, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC),
        ))

    def test_slow_markers_delay_status_but_keep_the_observation(self):
        self.observe()
        self.observe()
        previous_status = dict(self.db.data["status"]["current"])
        self.now += timedelta(days=3)
        current = self.now.date().isoformat()
        for day in (TODAY.isoformat(), "2026-11-02"):
            self.db.data["history"][day] = dict(DAY_DOC)
        self.db.data["history"][current] = {**DAY_DOC, "closed_at": self.now, "closed_kwh": 2.5}
        read, commit = FakeDocument.get, FakeBatch.commit

        def delay(rpc, *args, **kwargs):
            self.assert_marker_rpc(kwargs)
            self.assertEqual(self.db.data["status"]["current"], previous_status)
            self.status_clock += kwargs["timeout"]
            return rpc(*args, **kwargs)

        delivered = mock.Mock()
        with (
            mock.patch.object(FakeDocument, "get", lambda *a, **kw: delay(read, *a, **kw)),
            mock.patch.object(FakeBatch, "commit", lambda *a, **kw: delay(commit, *a, **kw)),
        ):
            self.sink.apply_status({"state": 2, "power": 42}, "http", after_apply=delivered)
        self.assertEqual(self.status_clock, 6)
        self.assertEqual(self.sink.policy.last_write_at, 6)
        self.assertEqual(self.db.data["status"]["current"]["local_date"], current)
        self.assertEqual(self.db.data["status"]["current"]["power"], 42)
        self.assertIs(self.db.data["history"][current]["reopened"], True)
        self.assertEqual([write[1] for write in self.db.writes[-4:]], ["history"] * 3 + ["status"])
        delivered.assert_called_once_with({"state": 2, "power": 42}, self.now)

    def test_missing_document_is_not_created(self):
        self.db.data["history"].clear()
        self.observe()
        self.assertFalse(self.marker_writes())
        self.assertEqual(self.db.data["history"], {})

    def test_read_failure_backs_off_and_stays_within_three_date_budget(self):
        self.sink = self.new_sink(historical_days=None)
        self.sink.tracker._resume_open_session()
        self.db.fail_reads = True
        for _ in range(31):
            before = len(self.marker_reads)
            self.observe()
            self.assertLessEqual(len(self.marker_reads) - before, 3)
        self.assertFalse(self.marker_writes())
        self.assertEqual(len(self.marker_reads), 91)
        self.db.fail_reads = False
        before = len(self.marker_reads)
        self.observe()
        self.assertEqual(len(self.marker_reads), before)
        self.clock = 30
        for _ in range(31):
            before = len(self.marker_reads)
            self.observe()
            self.assertLessEqual(len(self.marker_reads) - before, 3)
        self.assertEqual(len(self.marker_writes()), 1)

    def test_write_conflict_retries_from_a_fresh_snapshot_after_backoff(self):
        self.observe()
        commit = FakeBatch.commit

        def concurrent_increment(batch, **kwargs):
            ref = self.db.collection("history").document(DAY)
            ref.set({"kwh": 3.5, "gap_wh": 99}, merge=True)
            return commit(batch, **kwargs)

        with mock.patch.object(FakeBatch, "commit", concurrent_increment):
            self.observe()
        self.assertFalse(self.marker_writes())
        self.assertFalse(self.close_logs())
        self.observe()
        self.assertEqual(self.marker_reads.count(DAY), 1)
        self.clock = 30
        self.observe()
        self.assertEqual(self.marker_reads.count(DAY), 2)
        self.assertEqual(self.marker_writes()[0][1]["closed_kwh"], 3.5)
        self.assertEqual(self.db.data["history"][DAY]["gap_wh"], 99)

    def test_meterless_archive_day_retires_until_landed_flush(self):
        self.db.data["history"][DAY] = {"gap_wh": None}
        for _ in range(10):
            self.clock += 30
            self.observe()
        self.assertEqual(self.marker_reads.count(DAY), 1)
        self.assertFalse(self.marker_writes())
        self.assertEqual(self.db.data["history"][DAY], {"gap_wh": None})
        self.sink.tracker.history.observe(0.1, self.now - timedelta(hours=2))
        self.sink.drain_history()
        self.assertEqual(self.marker_reads.count(DAY), 2)
        self.assertEqual(self.marker_writes()[0][1]["closed_kwh"], 0.1)

    def test_missing_seed_defers_settlement_but_not_the_current_day_reopen_check(self):
        self.sink.tracker.seeded = False
        self.observe()
        self.assertEqual(self.marker_reads, [TODAY.isoformat()])
        self.assertFalse(self.marker_writes())
        self.sink.tracker.seeded = True
        self.observe()
        self.observe()
        self.assertEqual(len(self.marker_writes()), 1)

    def test_later_midnight_observation_adds_bounds_to_scheduler_settlement(self):
        self.assert_scheduler_bounds_after_midnight(lost_ack=False)

    def test_lost_scheduler_ack_preserves_later_midnight_bounds_eligibility(self):
        self.assert_scheduler_bounds_after_midnight(lost_ack=True)

    def assert_scheduler_bounds_after_midnight(self, *, lost_ack):
        self.now = datetime(2026, 10, 31, 23, 59, tzinfo=UTC)
        self.observe()
        self.now = datetime(2026, 11, 1, 0, 1, tzinfo=UTC)
        batch = self.db.batch()
        commit = batch.commit

        def commit_then_raise(**kwargs):
            commit(**kwargs)
            raise RuntimeError("lost scheduler close acknowledgement")

        if lost_ack:
            with mock.patch.object(batch, "commit", side_effect=commit_then_raise), mock.patch.object(
                self.db, "batch", return_value=batch
            ):
                self.sink.drain_history()
        else:
            self.sink.drain_history()
        settled = dict(self.db.data["history"][DAY])
        self.assertEqual(settled["closed_kwh"], 2.5)
        self.assertNotIn("day_start", settled)
        self.now += timedelta(minutes=1)
        self.clock += 60
        self.observe()
        bounds = {"day_start": datetime(2026, 10, 31, tzinfo=UTC), "day_end": datetime(2026, 11, 1, tzinfo=UTC)}
        self.assertEqual(self.db.data["history"][DAY], {**settled, **bounds})
        self.assertEqual([write[3] for write in self.db.writes if write[2] == DAY][-1], bounds)

    def test_reopen_only_midnight_cannot_extend_the_first_eligible_history_window(self):
        self.sink = self.new_sink(historical_days=None)
        old_day = "2026-08-03"
        self.db.data["history"][old_day] = dict(DAY_DOC)
        tracker = self.sink.tracker
        self.now = datetime(2026, 11, 1, 23, 59, tzinfo=UTC)
        with mock.patch.object(FakeQuery, "stream", side_effect=RuntimeError("offline")):
            self.observe()
        self.now += timedelta(minutes=2)
        self.sink.drain_history()
        tracker._open_retry_at = 0
        self.observe()
        self.assertNotIn("closed_at", self.db.data["history"][old_day])
        self.assertNotIn(old_day, self.marker_reads)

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

    def test_seeded_overnight_charge_holds_prior_day_without_backdating_metering(self):
        self.now = datetime(2026, 11, 1, 0, 1, tzinfo=UTC)
        tracker = self.sink.tracker
        tracker.seeded = False
        self.db.data["status"] = {"current": {
            "state": 3, "total_energy": 100, "session_energy": 500, "elapsed": 1860,
        }}
        self.assertTrue(tracker.seed())
        self.observe(state=3, session=500, elapsed=1860)
        self.assertEqual(tracker.open_interval["started_at"], self.now)
        self.observe(state=3, session=500, elapsed=1860)
        self.assertNotIn(DAY, self.marker_reads)
        with mock.patch.object(FakeDocument, "create", side_effect=RuntimeError("session-only write failure")):
            self.observe(session=500)
        self.assertFalse(self.marker_writes())
        self.observe(session=500)
        record, = self.db.data["sessions"].values()
        self.assertEqual(record["started_at"], datetime(2026, 10, 31, 23, 30, tzinfo=UTC))
        self.assertEqual([write[1] for write in self.db.writes[-2:]], ["sessions", "history"])

    def test_failed_straddling_session_holds_close_through_retry(self):
        self.now = datetime(2026, 10, 31, 23, 58, tzinfo=UTC)
        self.observe(state=3)
        self.observe(state=3, total=100.1, session=101)
        self.now = datetime(2026, 11, 1, 0, 1, tzinfo=UTC)
        self.observe(state=3, total=100.2, session=201)
        tracker = self.sink.tracker
        with mock.patch.object(FakeDocument, "create", side_effect=RuntimeError("session-only write failure")):
            self.observe(total=100.3, session=201)
            self.assertIsNone(tracker.open_interval)
            self.assertTrue(next(iter(tracker.pending_sessions.values()))["intervals"])
            self.assertAlmostEqual(self.db.data["history"]["2026-11-01"]["kwh"], 0.2)
            self.assertEqual(tracker.history.pending_kwh, 0)
            self.assertFalse(self.marker_writes())
        self.observe(total=100.3, session=201)
        self.assertFalse(tracker.pending_sessions)
        self.assertEqual(len(self.marker_writes()), 1)
        self.assertEqual([write[1] for write in self.db.writes[-2:]], ["sessions", "history"])

    def test_failed_straddler_survives_a_separate_session_finalize(self):
        self.now = datetime(2026, 10, 31, 23, 58, tzinfo=UTC)
        self.observe(state=3, session=100)
        self.now = datetime(2026, 11, 1, 0, 1, tzinfo=UTC)
        self.observe(state=3, total=100.1, session=200, elapsed=180)
        first_id = str(int((self.now - timedelta(seconds=180)).timestamp()))
        write = FakeDocument.create
        attempts = []
        failing = {first_id}

        def fail_selected(ref, *args, **kwargs):
            if ref.collection == "sessions":
                attempts.append(ref.id)
                if ref.id in failing:
                    raise RuntimeError("session-only write failure")
            return write(ref, *args, **kwargs)

        pending = self.sink.tracker.pending_sessions
        with mock.patch.object(FakeDocument, "create", fail_selected):
            self.observe(total=100.1, session=0, vehicle=0)
            self.observe(total=100.1, session=0, vehicle=0)
            self.now += timedelta(minutes=10)
            self.observe(state=3, total=100.1, session=50, vehicle=1)
            self.now += timedelta(minutes=2)
            self.observe(state=3, total=100.2, session=150, vehicle=1, elapsed=120)
            attempts.clear()
            self.observe(total=100.2, session=150, vehicle=1)
            first_retry, second_id = attempts
            self.assertEqual(first_retry, first_id)
            self.assertNotEqual(second_id, first_id)
            self.assertEqual(list(self.db.data["sessions"]), [second_id])
            self.assertEqual(list(pending), [first_id])
            self.assertFalse(self.marker_writes())
        self.observe(total=100.2, session=150, vehicle=1)
        self.assertFalse(pending)
        self.assertIn(first_id, self.db.data["sessions"])
        self.assertEqual([day for day, _, _ in self.marker_writes()], [DAY])

    def test_retry_rotates_failed_ids_and_holds_for_older_overlapping_payload(self):
        tracker = self.sink.tracker
        tracker.pending_sessions.update({
            "older": {"started_at": self.now - timedelta(hours=2), "ended_at": self.now, "wh": 1},
            "newer": {"started_at": self.now - timedelta(minutes=1), "ended_at": self.now, "wh": 1},
        })
        attempted = []
        write = FakeDocument.create

        def record_failure(ref, *args, **kwargs):
            if ref.collection == "sessions":
                attempted.append(ref.id)
                raise RuntimeError("write failed")
            return write(ref, *args, **kwargs)

        with mock.patch.object(FakeDocument, "create", record_failure):
            self.observe()
            self.observe()
        self.assertEqual(attempted, ["older", "newer"])
        self.assertFalse(self.marker_writes())

    def test_shutdown_flushes_meter_then_retries_session_under_lock_before_close(self):
        tracker = self.sink.tracker
        tracker.pending_sessions["straddler"] = {
            "_id": "straddler",
            "started_at": datetime(2026, 10, 31, 23, tzinfo=UTC),
            "ended_at": self.now,
            "wh": 500,
        }
        with mock.patch.object(tracker, "_flush_pending_session"):
            self.observe()
        self.assertFalse(self.marker_writes())
        tracker.history.observe(0.1, self.now - timedelta(hours=2))
        self.assertGreater(tracker.history.pending_for_day(DAY), 0)
        write = FakeDocument.set
        attempts = []

        def fail_session(ref, *args, **kwargs):
            self.assertTrue(self.sink._lock.locked())
            attempts.append(ref.collection)
            if ref.collection == "sessions":
                raise RuntimeError("session-only write failure")
            return write(ref, *args, **kwargs)

        with (mock.patch.object(FakeDocument, "set", fail_session),
              mock.patch.object(FakeDocument, "create", fail_session)):
            self.sink.drain_history()
        self.assertEqual(attempts, ["history", "sessions"])
        self.assertFalse(self.marker_writes())
        self.assertIn("straddler", tracker.pending_sessions)
        self.sink.drain_history()
        self.assertFalse(tracker.pending_sessions)
        self.assertEqual(len(self.marker_writes()), 1)
        self.assertEqual([write[1] for write in self.db.writes[-3:]], ["history", "sessions", "history"])

    def test_shutdown_attempts_all_pending_sessions_once_before_close(self):
        for fail_older in (False, True):
            with self.subTest(fail_older=fail_older):
                self.db.data["history"] = {DAY: dict(DAY_DOC)}
                self.db.data["sessions"] = {}
                self.db.writes.clear()
                self.sink = self.new_sink()
                tracker = self.sink.tracker
                pending = tracker.pending_sessions
                older = {
                    "_id": "older", "started_at": self.now - timedelta(hours=2),
                    "ended_at": self.now, "wh": 500,
                }
                # The live retry rotation can leave the oldest payload at the tail.
                pending.update({
                    "newer": {
                        "_id": "newer", "started_at": self.now - timedelta(minutes=1),
                        "ended_at": self.now, "wh": 100,
                    },
                    "older": older,
                })
                with mock.patch.object(tracker, "_flush_pending_session"):
                    self.observe()
                tracker.history.observe(0.1, self.now - timedelta(hours=2))
                attempts = []
                write = FakeDocument.set
                create = FakeDocument.create
                check = self.sink._check_day_close

                def track_write(ref, *args, **kwargs):
                    self.assertTrue(self.sink._lock.locked())
                    attempts.append(ref.id if ref.collection == "sessions" else ref.collection)
                    if ref.collection == "sessions" and ref.id == "older" and fail_older:
                        raise RuntimeError("session-only write failure")
                    operation = create if ref.collection == "sessions" else write
                    return operation(ref, *args, **kwargs)

                def track_check(**kwargs):
                    attempts.append("close check")
                    return check(**kwargs)

                with (
                    mock.patch.object(FakeDocument, "set", track_write),
                    mock.patch.object(FakeDocument, "create", track_write),
                    mock.patch.object(self.sink, "_check_day_close", side_effect=track_check),
                ):
                    self.sink.drain_history()
                self.assertEqual(attempts, [
                    "history", "older", "newer", "close check",
                ])
                self.assertEqual(pending, {"older": older} if fail_older else {})
                self.assertEqual(
                    list(self.db.data["sessions"]), ["newer"] if fail_older else ["older", "newer"]
                )
                self.assertEqual(
                    [day for day, _, _ in self.marker_writes()], [] if fail_older else [DAY]
                )

    def test_shutdown_reserves_time_for_markers_when_session_commits_are_slow(self):
        class StopCutoff(BaseException):
            pass

        for commit_latency in (50, 0.5):
            with self.subTest(commit_latency=commit_latency):
                self.clock = 0
                self.db.data["history"] = {}
                self.db.data["sessions"] = {}
                self.db.writes.clear()
                self.logs.reset_mock()
                self.sink = self.new_sink()
                tracker = self.sink.tracker
                self.observe()
                self.db.data["history"][DAY] = dict(DAY_DOC)
                tracker.history.observe(0.1, self.now - timedelta(hours=2))
                for session_id, minutes in (("newer", 10), ("older", 30)):
                    tracker.pending_sessions[session_id] = {
                        "_id": session_id,
                        "started_at": self.now - timedelta(minutes=minutes),
                        "ended_at": self.now,
                        "wh": 100,
                    }

                pending = dict(tracker.pending_sessions)
                attempts = []
                write = FakeDocument.set
                create = FakeDocument.create
                read_marker = FakeDocument.get
                write_marker = FakeBatch.commit

                def advance(seconds):
                    self.clock += seconds
                    if self.clock >= 90:
                        raise StopCutoff()

                def commit(ref, data, *, retry, timeout, **kwargs):
                    if ref.collection == "status":
                        return write(ref, data, retry=retry, timeout=timeout, **kwargs)
                    attempts.append((ref.id, timeout))
                    self.assertIsNone(retry)
                    latency = commit_latency if ref.collection == "sessions" else 1
                    advance(min(latency, timeout))
                    if latency > timeout:
                        raise TimeoutError("simulated Firestore deadline")
                    operation = create if ref.collection == "sessions" else write
                    return operation(ref, data, **kwargs)

                def marker_read(ref, **kwargs):
                    advance(1)
                    return read_marker(ref, **kwargs)

                def marker_write(batch, **kwargs):
                    advance(1)
                    self.assert_marker_rpc(kwargs)
                    return write_marker(batch, **kwargs)

                # The command loop/teardown can already have used part of the
                # stop window before handing control to the sink.
                if commit_latency == 50:
                    self.clock = 78
                with (
                    mock.patch.object(status_sink, "monotonic", lambda: self.clock),
                    mock.patch.object(FakeDocument, "set", commit),
                    mock.patch.object(FakeDocument, "create", commit),
                    mock.patch.object(FakeDocument, "get", marker_read),
                    mock.patch.object(FakeBatch, "commit", marker_write),
                ):
                    try:
                        self.sink.drain_history(started_at=0)
                    except StopCutoff:
                        self.fail(f"90 s stop cutoff skipped marker publication; writes: {attempts}")

                self.assertEqual([day for day, _, _ in self.marker_writes()], [DAY])
                self.assertLess(self.clock, 90)
                if commit_latency == 50:
                    self.assertEqual(attempts, [(DAY, 4), ("older", 3)])
                    self.assertEqual(self.clock, 84)
                    self.assertEqual(tracker.pending_sessions, pending)
                    self.assertFalse(self.db.data["sessions"])
                    self.logs.assert_any_call(
                        "shutdown write budget exhausted; unattempted session IDs: newer"
                    )
                else:
                    self.assertEqual(attempts, [(DAY, 5), ("older", 5), ("newer", 5)])
                    self.assertEqual(list(self.db.data["sessions"]), ["older", "newer"])
                    self.assertFalse(tracker.pending_sessions)

    def test_budget_skipped_straddler_holds_marker_until_written(self):
        tracker = self.sink.tracker
        tracker.pending_sessions.update({
            "straddler": {
                "_id": "straddler", "started_at": self.now - timedelta(hours=2),
                "ended_at": self.now, "wh": 500,
            },
            "newer": {
                "_id": "newer", "started_at": self.now - timedelta(minutes=1),
                "ended_at": self.now, "wh": 100,
            },
        })
        with mock.patch.object(tracker, "_flush_pending_session"):
            self.observe()
        self.assertFalse(self.marker_writes())
        pending = dict(tracker.pending_sessions)
        first_write = len(self.db.writes)

        self.clock = status_sink.SHUTDOWN_STOP_SECONDS - status_sink.SHUTDOWN_MARKER_RESERVE
        with mock.patch.object(status_sink, "monotonic", return_value=self.clock):
            self.sink.drain_history(started_at=0)
            self.assertFalse(self.marker_writes())
            self.assertEqual(tracker.pending_sessions, pending)
            self.assertEqual(self.db.writes[first_write:], [])

            self.sink.drain_history(started_at=self.clock)

        self.assertFalse(tracker.pending_sessions)
        self.assertEqual([day for day, _, _ in self.marker_writes()], [DAY])
        self.assertEqual(
            [(write[1], write[2]) for write in self.db.writes[first_write:]],
            [("sessions", "straddler"), ("sessions", "newer"), ("history", DAY)],
        )

    def test_backward_clock_growth_recloses_with_new_meter(self):
        for flush_during_rollback in (True, False):
            with self.subTest(flush_during_rollback=flush_during_rollback):
                self.db.data["history"] = {DAY: dict(DAY_DOC)}
                self.db.writes.clear()
                self.sink = self.new_sink()
                self.now = datetime(2026, 11, 1, 0, 1, tzinfo=UTC)
                self.observe()
                self.observe()
                first = self.db.data["history"][DAY]["closed_at"]
                self.now = datetime(2026, 10, 31, 23, 59, tzinfo=UTC)
                self.observe(total=100.1)
                doc = self.db.data["history"][DAY]
                self.assertGreater(self.sink.tracker.history.pending_for_day(DAY), 0)
                self.assertEqual(doc["closed_at"], first)
                self.assertEqual(doc["kwh"], doc["closed_kwh"])
                self.assertIs(doc["reopened"], True)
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
                self.assertIs(doc["reopened"], False)
                self.assertTrue(any(
                    call.args[0].startswith(f"history re-closed {DAY}: 2.5 -> ")
                    for call in self.logs.call_args_list
                ))
                writes = [write for write in self.db.writes if write[1:3] == ("history", DAY)]
                self.assertEqual(len(writes), 4)
                self.assertEqual(writes[1][3], {"reopened": True})
                self.assertIsInstance(writes[2][3]["kwh"], bridge.firestore.Increment)
                self.assertFalse(self.sink.tracker.history.last_landed_days)
                self.sink = self.new_sink()
                self.now += timedelta(minutes=1)
                self.observe(total=100.1)
                self.observe(total=100.1)
                self.assertEqual(self.db.data["history"][DAY], doc)
                self.assertEqual(len(self.marker_writes()), 2)

    def test_restart_on_a_marked_current_day_reopens_and_recloses_without_new_energy(self):
        first = self.now
        self.db.data["history"][DAY].update(closed_at=first, closed_kwh=2.5)
        self.now -= timedelta(hours=2)
        self.observe()
        self.assertIs(self.db.data["history"][DAY]["reopened"], True)
        self.assertFalse(self.marker_writes())
        self.now = first + timedelta(minutes=1)
        self.observe()
        doc = self.db.data["history"][DAY]
        self.assertEqual(doc["closed_at"], self.now)
        self.assertEqual(doc["kwh"], doc["closed_kwh"])
        self.assertIs(doc["reopened"], False)

    def test_forward_replay_reopens_the_next_marked_day_before_flush(self):
        replay_day = "2026-11-01"
        self.db.data["history"][replay_day] = dict(DAY_DOC)
        first_close = datetime(2026, 11, 2, 0, 1, tzinfo=UTC)
        self.now = first_close
        self.observe()
        self.observe()
        self.assertEqual(self.db.data["history"][replay_day]["closed_at"], first_close)
        self.assertIs(self.db.data["history"][replay_day]["reopened"], False)

        self.now = datetime(2026, 10, 31, 23, 58, tzinfo=UTC)
        self.observe()
        self.assertIs(self.db.data["history"][DAY]["reopened"], True)

        self.now = datetime(2026, 11, 1, 0, 1, tzinfo=UTC)
        self.observe()
        self.now += timedelta(minutes=1)
        self.observe(total=100.1)
        history = self.sink.tracker.history
        doc = self.db.data["history"][replay_day]
        self.assertAlmostEqual(history.pending_for_day(replay_day), 0.1)
        self.assertEqual(doc["closed_at"], first_close)
        self.assertEqual(doc["kwh"], doc["closed_kwh"])
        self.assertIs(doc["reopened"], True)

        self.now = first_close + timedelta(minutes=1)
        self.sink.drain_history()
        doc = self.db.data["history"][replay_day]
        self.assertEqual(history.pending_for_day(replay_day), 0)
        self.assertEqual(doc["closed_at"], self.now)
        self.assertAlmostEqual(doc["kwh"], 2.6)
        self.assertEqual(doc["kwh"], doc["closed_kwh"])
        self.assertIs(doc["reopened"], False)

    def test_partial_flush_rechecks_landed_prior_day(self):
        self.observe()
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
        os.environ["TZ"] = "America/Denver"
        time.tzset()
        for day_id, start, end in (
            ("2026-03-08", "2026-03-08T07:00+00:00", "2026-03-09T06:00+00:00"),
            ("2026-10-31", "2026-10-31T06:00+00:00", "2026-11-01T06:00+00:00"),
            ("2026-11-01", "2026-11-01T06:00+00:00", "2026-11-02T07:00+00:00"),
            ("2026-11-02", "2026-11-02T07:00+00:00", "2026-11-03T07:00+00:00"),
        ):
            with self.subTest(day=day_id):
                self.db.data["history"] = {}
                self.sink = self.new_sink()
                end = datetime.fromisoformat(end)
                self.now = (end - timedelta(minutes=1)).astimezone()
                self.observe()
                self.observe(total=100.1)
                self.sink.drain_history()
                self.assertNotIn("closed_at", self.db.data["history"][day_id])
                self.assertEqual(self.db.data["status"]["current"]["local_date"], day_id)
                self.now = end.astimezone()
                self.observe(total=100.1)
                doc = self.db.data["history"][day_id]
                self.assertEqual(doc["day_start"], datetime.fromisoformat(start))
                self.assertEqual(doc["day_end"], end)
                self.assertIs(doc["day_start"].tzinfo, UTC)
                self.assertIs(doc["day_end"].tzinfo, UTC)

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
