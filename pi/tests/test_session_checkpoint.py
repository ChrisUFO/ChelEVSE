"""Clean-stop projections, resume identity and ambiguous Firestore writes."""

import json
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from queue import Queue
from threading import Event, Thread, current_thread
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bridge  # noqa: E402
from fakes import FakeDB, FakeDocument, FakeQuery  # noqa: E402
from mqtt_source import Snapshot  # noqa: E402


class SessionCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.db = FakeDB()
        self.tracker = bridge.StatusTracker(self.db)
        self.start = self.now = datetime(2026, 1, 5, 10, tzinfo=UTC)
        self.clock = 1000
        for target, name, effect in (
            (bridge, "_utcnow", lambda: self.now),
            (bridge.time, "monotonic", lambda: self.clock),
            (bridge.time, "clock_gettime", lambda *_: self.clock),
        ):
            patch = mock.patch.object(target, name, side_effect=effect)
            patch.start()
            self.addCleanup(patch.stop)

    def tick(self, state, wh, elapsed, *, seconds=900, vehicle=1, **provenance):
        self.now += timedelta(seconds=seconds)
        self.clock += seconds
        data = {"state": state, "session_energy": wh, "elapsed": elapsed}
        if vehicle is not None:
            data["vehicle"] = vehicle
        self.tracker.observe(data, **provenance)

    def begin(self, wh=6000):
        self.tick(3, 0, 0, seconds=0)
        self.tick(3, wh, 3600, seconds=3600)

    def checkpoint(self):
        self.tracker.checkpoint_session("test")

    def stop(self):
        self.tracker.drain_session(write_timeout=lambda: 5)

    def restart(self, *, wh=6000, state=3, block_id=None):
        self.db.data["status"] = {
            "current": {
                "state": state, "session_energy": wh, "elapsed": 3600,
                "charging_block_id": block_id,
            }
        }
        self.tracker = bridge.StatusTracker(self.db)
        self.tracker.seed()

    def only(self):
        (item,) = self.db.data.get("sessions", {}).items()
        return item

    def assert_closed(self, wh, *, intervals=1):
        _, record = self.only()
        self.assertEqual(record["wh"], wh)
        self.assertEqual(len(record["intervals"]), intervals)
        self.assertAlmostEqual(sum(iv["wh"] for iv in record["intervals"]), wh)
        self.assertFalse({"open", "writer", "seq"} & record.keys())
        return record

    def test_projection_rewrites_one_interval_and_keeps_id(self):
        self.begin()
        self.checkpoint()
        session_id, first = self.only()
        self.tick(3, 7000, 4500)
        self.checkpoint()
        updated_id, second = self.only()
        self.assertEqual(updated_id, session_id)
        self.assertIs(second["open"], True)
        self.assertEqual(second["writer"], first["writer"])
        self.assertGreater(second["seq"], first["seq"])
        self.assertEqual(len(second["intervals"]), 1)
        self.assertGreater(second["intervals"][0]["ended_at"], first["intervals"][0]["ended_at"])
        self.assertEqual(second["intervals"][0]["wh"], 7000)

    def test_in_block_reset_projection_is_byte_identical_at_close(self):
        results = []
        for checkpointed in (False, True):
            self.db = FakeDB()
            self.tracker = bridge.StatusTracker(self.db)
            self.now = self.start
            with mock.patch("status_tracker.uuid4", return_value=mock.Mock(hex="same-block")):
                self.begin()
            if checkpointed:
                self.checkpoint()
            self.tick(3, 0, 0)
            self.tick(3, 2000, 900)
            if checkpointed:
                self.checkpoint()
            self.tick(1, 2000, 900)
            results.append(json.dumps(self.assert_closed(8000), sort_keys=True, default=str).encode())
        self.assertEqual(results[0], results[1])

    def test_clean_stop_resumes_from_checkpoint_not_newer_status_seed(self):
        self.begin()
        self.stop()
        session_id, stored = self.only()
        self.assertIs(stored["open"], True)
        self.restart(wh=6500)
        with mock.patch.object(bridge, "log") as log:
            self.tick(3, 7000, 4500)
            self.tick(1, 7000, 4500)
        self.assertEqual(self.only()[0], session_id)
        self.assert_closed(7000)
        lines = [call.args[0] for call in log.call_args_list]
        self.assertTrue(any("counter continued from 6000 Wh" in line for line in lines))
        self.assertFalse(any("stale seed step trimmed" in line for line in lines))

    def test_between_block_reset_keeps_resumed_base(self):
        self.begin()
        self.stop()
        self.restart()
        self.tick(3, 7000, 4500)
        self.tick(1, 0, 0)
        self.tick(3, 0, 0)
        self.tick(3, 2000, 900)
        self.tick(1, 2000, 900)
        self.assert_closed(9000, intervals=2)

    def test_in_block_reset_after_resume_keeps_resumed_base(self):
        self.begin()
        self.stop()
        self.restart()
        self.tick(3, 7000, 4500)
        self.tick(3, 0, 0)
        self.tick(3, 2000, 900)
        self.tick(1, 2000, 900)
        self.assert_closed(9000)

    def test_resume_uses_archived_wh_and_raw_close_from_same_reset_observation(self):
        self.begin()
        self.tick(3, 0, 0)
        self.tick(3, 2000, 900)
        self.stop()
        self.assertEqual((self.only()[1]["wh"], self.only()[1]["counter_close_wh"]), (8000, 2000))
        self.restart(wh=2300)
        self.tick(3, 0, 0, seconds=1)  # A single zero does not replace the boot baseline.
        self.tick(3, 2500, 1200)
        self.tick(3, 0, 0)
        self.tick(3, 1000, 900)
        self.tick(1, 1000, 900)
        self.assert_closed(9500)

    def test_stop_at_in_block_zero_resumes_from_zero_without_splitting(self):
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.db = FakeDB()
                self.tracker = bridge.StatusTracker(self.db)
                self.now = self.start
                self.begin()
                self.tick(3, 0, 3601, seconds=1)
                if restart:
                    self.tick(3, 0, 3601, seconds=0, counter_fresh=False)
                    self.stop()
                    session_id, checkpoint = self.only()
                    self.assertEqual((checkpoint["wh"], checkpoint["counter_close_wh"]), (6000, 0))
                    self.restart()
                self.tick(3, 0, 3602, seconds=1)
                self.tick(3, 2000, 4501)
                self.tick(1, 2000, 4501)
                if restart:
                    self.assertEqual(self.only()[0], session_id)
                self.assert_closed(8000)

    def test_stop_at_isolated_zero_does_not_rearchive_a_one_second_rebound(self):
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.db = FakeDB()
                self.tracker = bridge.StatusTracker(self.db)
                self.now = self.start
                self.begin()
                self.tick(3, 0, 3601, seconds=1)
                if restart:
                    self.stop()
                    session_id, _ = self.only()
                    self.restart()
                self.tick(3, 6000, 3602, seconds=1)
                self.tick(1, 6000, 3602)
                if restart:
                    self.assertEqual(self.only()[0], session_id)
                self.assert_closed(6000)

    def test_checkpoint_zero_keeps_accumulated_base_across_a_live_pause(self):
        self.begin()
        self.tick(3, 0, 3601, seconds=1)
        self.stop()
        session_id, _ = self.only()
        self.restart()
        self.tick(1, 0, 3601, vehicle=1)
        self.tick(3, 2000, 4501)
        self.tick(1, 2000, 4501)
        self.assertEqual(self.only()[0], session_id)
        self.assert_closed(8000, intervals=2)

    def test_crash_before_first_checkpoint_keeps_legacy_behavior(self):
        self.begin()
        self.restart()
        self.assertFalse(self.db.data.get("sessions"))
        self.tick(3, 7000, 4500)
        self.tick(1, 7000, 4500)
        _, record = self.only()
        self.assertEqual(record["wh"], 7000)
        self.assertEqual(record["intervals"][0]["wh"], 1000)

    def test_idle_restart_and_shutdown_write_nothing(self):
        self.restart(wh=0, state=1)
        self.tick(1, 0, 0, vehicle=0)
        self.stop()
        self.assertEqual(self.db.writes, [])

    def test_live_absence_clears_exact_document_and_severs_identity(self):
        self.begin()
        self.stop()
        session_id, original = self.only()
        self.db.collection("sessions").document("later").set(
            {"started_at": self.now, "ended_at": self.now + timedelta(seconds=1), "wh": 1}
        )
        self.restart(wh=0, state=1)
        self.tick(1, 0, 0, vehicle=0)
        closed = self.db.data["sessions"][session_id]
        self.assertEqual(closed, {k: v for k, v in original.items() if k not in {"open", "writer", "seq"}})
        self.tick(3, 0, 0)
        self.tick(3, 2000, 900)
        self.tick(1, 2000, 900)
        self.assertEqual(sorted(row["wh"] for row in self.db.data["sessions"].values()), [1, 2000, 6000])

    def test_live_pause_keeps_plug_in_identity(self):
        self.begin()
        self.stop()
        self.restart(state=1)
        self.tick(1, 6000, 3600)
        self.assert_closed(6000)
        self.tick(3, 6100, 3700)
        self.tick(3, 7000, 4500)
        self.tick(1, 7000, 4500)
        self.assert_closed(7000, intervals=2)

    def test_missing_boolean_and_cached_vehicle_do_not_sever_identity(self):
        self.begin()
        self.stop()
        self.restart(state=1)
        for vehicle in (None, False, "0"):
            self.tick(1, 0, 0, vehicle=vehicle)
        self.tick(1, 0, 0, vehicle=0, vehicle_fresh=False)
        self.assertIs(self.only()[1]["open"], True)
        self.tick(3, 7000, 4500)
        self.tick(1, 7000, 4500)
        self.assert_closed(7000)

    def test_cleared_counter_after_outage_splits_and_removes_marker(self):
        self.begin()
        self.stop()
        old_id, _ = self.only()
        self.restart()
        self.tick(3, 100, 0, seconds=20000)
        self.tick(3, 1200, 900)
        self.tick(1, 1200, 900)
        self.assertEqual(sorted(row["wh"] for row in self.db.data["sessions"].values()), [1200, 6000])
        self.assertNotIn("open", self.db.data["sessions"][old_id])

    def test_two_fresh_boot_zeros_witness_a_distant_clear_before_regrowth(self):
        for fresh in (True, False):
            with self.subTest(second_zero_fresh=fresh):
                self.db = FakeDB()
                self.tracker = bridge.StatusTracker(self.db)
                self.now = self.start
                self.begin(100)
                self.stop()
                old_id, _ = self.only()
                self.restart(wh=100)
                self.tick(3, 0, 0, seconds=20000)
                self.assertTrue(self.only()[1]["open"])
                self.tick(3, 0, 1, seconds=1, counter_fresh=fresh)
                self.tick(3, 300, 901)
                self.tick(3, 400, 1801)
                self.tick(1, 400, 1801)
                rows = self.db.data["sessions"]
                self.assertEqual(sorted(row["wh"] for row in rows.values()),
                                 [100, 400] if fresh else [400])
                self.assertEqual(rows[old_id]["wh"], 100 if fresh else 400)
                for row in rows.values():
                    self.assertNotIn("open", row)
                    self.assertEqual(sum(iv["wh"] for iv in row["intervals"]), row["wh"])

    def test_mqtt_backlog_preserves_distinct_fresh_boot_zeros(self):
        for second_fresh, watermark in ((True, False), (False, False), (True, True)):
            with self.subTest(second_fresh=second_fresh, watermark=watermark):
                self.db = FakeDB()
                self.tracker = bridge.StatusTracker(self.db)
                self.now = self.start
                self.begin(100)
                self.stop()
                self.restart(wh=100)
                sink = bridge.StatusSink(self.db, self.tracker, mock.Mock())
                pending = Queue(bridge.MQTT_PENDING_QUEUE)
                self.now += timedelta(seconds=20000)
                self.clock += 20000
                zero = {"state": 3, "session_energy": 0, "elapsed": 1, "vehicle": 1}
                bridge.enqueue_latest(pending, Snapshot(zero, 1, True, observed_at=self.clock))
                bridge.enqueue_latest(
                    pending, Snapshot(zero, 2, True, second_fresh, observed_at=self.clock + 1),
                )
                if watermark:
                    sink.apply_status(zero, "http", arrival=1, counter_fresh=False)
                with mock.patch.object(bridge, "_stop") as stop:
                    stop.is_set.side_effect = pending.empty
                    bridge.mqtt_status_loop(sink, pending)
                self.tick(3, 300, 901)
                self.tick(3, 400, 1801)
                self.tick(1, 400, 1801)
                rows = self.db.data["sessions"].values()
                self.assertEqual(
                    sorted(row["wh"] for row in rows),
                    [100, 400] if second_fresh and not watermark else [400],
                )
                for row in rows:
                    self.assertEqual(sum(iv["wh"] for iv in row["intervals"]), row["wh"])

    def test_mqtt_worker_cannot_pop_past_the_head_during_queue_rewrite(self):
        self.begin(100)
        self.stop()
        self.restart(wh=100)
        sink = bridge.StatusSink(self.db, self.tracker, mock.Mock())
        first_removed, consumer_ready, consumer_applied, refilled = (Event() for _ in range(4))
        arrivals = []
        when = self.now + timedelta(seconds=20000)
        clock = self.clock + 20000

        class InterleavedQueue(Queue):
            def get_nowait(queue):
                record = super().get_nowait()
                if current_thread() is producer and not first_removed.is_set():
                    first_removed.set()
                    if consumer_ready.wait(2):
                        consumer_applied.wait(0.2)
                return record

        pending = InterleavedQueue(bridge.MQTT_PENDING_QUEUE)

        def snapshot(arrival, wh, offset, *, vehicle_fresh=False):
            return Snapshot(
                {"state": 3, "vehicle": 1, "session_energy": wh, "elapsed": offset},
                arrival, True, observed_at=clock + offset, vehicle_fresh=vehicle_fresh,
            )

        for record in (snapshot(1, 0, 0), snapshot(2, 0, 1), snapshot(3, 300, 901, vehicle_fresh=True)):
            pending.put_nowait(record)

        def produce():
            bridge.enqueue_latest(pending, snapshot(4, 400, 1801))
            refilled.set()

        apply = sink.apply_status

        def observe(fields, source, *, arrival, observed_at, **kwargs):
            arrivals.append(arrival)
            self.clock = observed_at
            self.now = when + timedelta(seconds=observed_at - clock)
            applied = apply(fields, source, arrival=arrival, observed_at=observed_at, **kwargs)
            consumer_applied.set()
            refilled.wait(2)
            return applied

        def should_stop():
            consumer_ready.set()
            return len(arrivals) >= 4 or (refilled.is_set() and pending.empty())

        producer = Thread(target=produce, daemon=True)
        worker = Thread(target=bridge.mqtt_status_loop, args=(sink, pending), daemon=True)
        with (
            mock.patch.object(bridge._stop, "is_set", side_effect=should_stop),
            mock.patch.object(sink, "apply_status", side_effect=observe),
        ):
            producer.start()
            self.assertTrue(first_removed.wait(2))
            worker.start()
            producer.join(3)
            worker.join(3)
            self.assertFalse(producer.is_alive() or worker.is_alive())
        self.assertEqual(arrivals, [1, 2, 3, 4])
        self.tick(1, 400, 1801)
        self.assertEqual(sorted(row["wh"] for row in self.db.data["sessions"].values()), [100, 400])

    def test_repeated_boot_before_a_live_observation_is_idempotent(self):
        self.begin()
        self.stop()
        _, original = self.only()
        self.restart()
        self.stop()
        self.restart()
        self.assertEqual(self.only()[1], original)
        self.tick(3, 7000, 4500)
        self.tick(1, 7000, 4500)
        self.assert_closed(7000)

    def test_distant_proven_boot_clear_survives_zero_growth_pause_and_close_read_retry(self):
        self.begin()
        self.stop()
        old_id, _ = self.only()
        self.restart()
        self.tick(3, 0, 0, seconds=20000)
        self.tick(3, 0, 1, seconds=1)
        self.tick(1, 0, 1)
        self.assert_closed(6000)
        self.tick(3, 6500, 1800)
        self.tick(3, 7000, 1900)
        with mock.patch.object(FakeQuery, "stream", side_effect=RuntimeError("lookup offline")):
            self.tick(1, 7000, 1900)
        self.assertTrue(self.tracker.session_recovery_pending)
        self.tick(1, 0, 0)
        rows = self.db.data["sessions"]
        self.assertEqual(sorted(row["wh"] for row in rows.values()), [6000, 7000])
        self.assertEqual(rows[old_id]["wh"], 6000)
        for row in rows.values():
            self.assertEqual(sum(iv["wh"] for iv in row["intervals"]), row["wh"])

    def test_contiguous_proven_boot_clear_after_pause_still_fuses(self):
        self.begin(100)
        self.stop()
        old_id, _ = self.only()
        self.restart(wh=100)
        self.tick(3, 0, 0, seconds=1)
        self.tick(3, 0, 1, seconds=1)
        self.tick(1, 0, 1, seconds=1)
        self.tick(3, 300, 43, seconds=42)
        self.tick(3, 400, 63, seconds=20)
        self.tick(1, 400, 63, seconds=1)
        self.assertEqual(self.only()[0], old_id)
        self.assert_closed(500, intervals=2)

    def test_commit_then_raise_reprojects_and_closes_without_counting_twice(self):
        self.begin()
        self.db.lose_next_write_ack = True
        self.checkpoint()
        self.assertFalse(self.tracker.pending_sessions)
        self.assertEqual(self.only()[1]["wh"], 6000)
        self.checkpoint()
        self.assertEqual(self.only()[1]["wh"], 6000)
        self.tick(3, 7000, 4500)
        self.db.lose_next_write_ack = True
        self.checkpoint()
        self.tick(1, 7000, 4500)
        self.assert_closed(7000)

    def test_commit_then_raise_followed_immediately_by_restart(self):
        self.begin()
        self.db.lose_next_write_ack = True
        self.stop()
        self.restart()
        self.tick(3, 6000, 3600, seconds=1)
        self.tick(1, 6000, 3600)
        self.assert_closed(6000)

    def test_seed_receipt_survives_reset_and_ack_lost_final_close(self):
        sink = bridge.StatusSink(self.db, self.tracker, mock.Mock())
        for wh, elapsed in ((0, 0), (6000, 3600)):
            self.now = self.start + timedelta(seconds=elapsed)
            self.clock = 1000 + elapsed
            sink.apply_status(
                {"state": 3, "session_energy": wh, "elapsed": elapsed, "vehicle": 1},
                "http",
            )
        sink.force_write()
        receipt = self.db.data["status"]["current"].get("charging_block_id")
        self.stop()
        session_id, _ = self.only()
        self.tracker = bridge.StatusTracker(self.db)
        self.tracker.seed()
        self.tick(3, 6000, 3600, seconds=1)
        self.tick(3, 0, 0)
        self.tick(3, 2000, 900)
        self.db.lose_next_write_ack = True
        self.tick(1, 2000, 900)
        self.tracker = bridge.StatusTracker(self.db)
        self.tracker.seed()
        self.tick(1, 0, 0, seconds=3 * 86400, vehicle=0)
        record = self.assert_closed(8000)
        self.assertEqual(self.only()[0], session_id)
        self.assertEqual(record["counter_close_wh"], 2000)
        self.assertIsNotNone(receipt)
        self.assertIn(receipt, record["covered_seed_blocks"])

    def test_distinct_small_seed_is_not_covered_by_older_large_close(self):
        self.begin(9000)
        self.tick(1, 9000, 3600)
        old_id, original = self.only()
        self.db.collection("status").document("current").set(
            {"state": 3, "session_energy": 2000, "elapsed": 900, "charging_block_id": "new"},
        )
        self.tracker = bridge.StatusTracker(self.db)
        self.tracker.seed()
        self.tick(1, 0, 0, seconds=3 * 86400, vehicle=0)
        rows = self.db.data["sessions"]
        self.assertEqual(rows[old_id], original)
        self.assertEqual(sorted(row["wh"] for row in rows.values()), [2000, 9000])

    def test_unplugged_during_downtime_cannot_lend_its_receipt_to_a_new_plug_in(self):
        self.begin()
        old_token = self.tracker.charging_block_id
        self.stop()
        old_id, _ = self.only()
        self.restart(block_id=old_token)
        self.tick(1, 0, 0, vehicle=0)
        self.assert_closed(6000)

        sink = bridge.StatusSink(self.db, self.tracker, mock.Mock())
        for seconds, wh, elapsed in ((3600, 0, 0), (900, 4000, 900)):
            self.now += timedelta(seconds=seconds)
            self.clock += seconds
            sink.apply_status({"state": 3, "session_energy": wh, "elapsed": elapsed, "vehicle": 1}, "http")
        sink.force_write()
        new_token = self.db.data["status"]["current"]["charging_block_id"]
        self.tracker = bridge.StatusTracker(self.db)
        self.tracker.seed()
        self.tick(1, 0, 0, seconds=3 * 86400, vehicle=0)

        rows = self.db.data["sessions"]
        self.assertEqual(rows[old_id]["covered_seed_blocks"], [old_token])
        self.assertEqual(sorted(row["wh"] for row in rows.values()), [4000, 6000])
        self.assertTrue(new_token)
        self.assertNotEqual(new_token, old_token)
        self.assertIn([new_token], [row["covered_seed_blocks"] for row in rows.values()])

    def test_a_seed_receipt_ending_after_the_idle_tick_cannot_suppress_it(self):
        self.begin(9000)
        token = self.tracker.charging_block_id
        self.tick(1, 9000, 3600)
        self.restart(wh=4000, block_id=token)
        self.tick(1, 0, 0, seconds=-3 * 86400, vehicle=0)
        self.assertEqual(sorted(row["wh"] for row in self.db.data["sessions"].values()), [4000, 9000])

    def test_seed_receipt_read_failure_keeps_frozen_close_behind_newer_candidate(self):
        self.begin()
        block_id = self.tracker.charging_block_id
        self.tick(1, 6000, 3600)
        old_id, original = self.only()
        self.db.collection("sessions").document("newer").set(
            {"started_at": self.now, "ended_at": self.now + timedelta(seconds=900), "wh": 1000}
        )
        self.restart(block_id=block_id)
        stream = FakeQuery.stream

        def fail_receipts(query, **kwargs):
            if any(f.op_string == "array_contains" for f in query._filters):
                raise RuntimeError("receipt read unavailable")
            return stream(query, **kwargs)

        with mock.patch.object(FakeQuery, "stream", fail_receipts):
            self.tick(1, 0, 0, seconds=3 * 86400, vehicle=0)
        self.assertTrue(self.tracker.session_recovery_pending)
        self.tick(1, 0, 0, vehicle=0)
        self.assertFalse(self.tracker.session_recovery_pending)
        self.assertEqual(set(self.db.data["sessions"]), {old_id, "newer"})
        self.assertEqual(self.db.data["sessions"][old_id], original)

    def test_restart_with_stale_charging_status_after_marker_removal(self):
        def archive_proof():
            rows = self.db.data["sessions"]
            session_id, record = self.only()
            return session_id, record["wh"], sum(iv["wh"] for iv in record["intervals"]), sum(
                row["wh"] for row in rows.values()
            )

        self.begin()
        self.tick(3, 6000, 4500)
        self.tick(1, 6000, 4500, seconds=0)
        uninterrupted = archive_proof()
        for removal in ("normal close", "lost final close ack", "vehicle left"):
            for restart in (False, True):
                with self.subTest(removal=removal, restart=restart):
                    self.db = FakeDB()
                    self.tracker = bridge.StatusTracker(self.db)
                    self.now = self.start
                    self.begin()
                    block_id = self.tracker.charging_block_id
                    self.stop()
                    session_id, _ = self.only()
                    self.restart(block_id=block_id)
                    if removal == "vehicle left":
                        self.tick(1, 0, 0, vehicle=0)
                    else:
                        self.tick(3, 6000, 3600, seconds=1)
                        self.db.lose_next_write_ack = removal == "lost final close ack"
                        self.tick(1, 6000, 3600)
                        self.assertEqual(bool(self.tracker.pending_sessions),
                                         removal == "lost final close ack")
                    expected = self.assert_closed(6000)
                    if restart:
                        self.restart(block_id=block_id)
                    self.tick(1, 0, 0, seconds=3 * 86400, vehicle=0)
                    rows = self.db.data["sessions"]
                    self.assertEqual(sum(row["wh"] for row in rows.values()), 6000)
                    self.assertEqual(self.only()[0], session_id)
                    self.assertEqual(self.assert_closed(6000), expected)
                    self.assertEqual(archive_proof(), uninterrupted)

    def test_first_idle_seed_above_archived_close_still_writes(self):
        self.begin()
        self.tick(1, 6000, 3600)
        self.restart(wh=7000)
        self.tick(1, 0, 0, seconds=3 * 86400, vehicle=0)
        self.assertEqual(sorted(row["wh"] for row in self.db.data["sessions"].values()), [6000, 7000])

    def test_tokenless_seed_below_archived_close_still_writes(self):
        self.begin()
        self.tick(1, 6000, 3600)
        self.restart(wh=2000)
        self.tick(1, 0, 0, seconds=3 * 86400, vehicle=0)
        self.assertEqual(sorted(row["wh"] for row in self.db.data["sessions"].values()), [2000, 6000])

    def test_retirement_conflict_retries_exact_id_before_next_checkpoint_and_boot(self):
        self.begin()
        self.stop()
        old_id, _ = self.only()
        self.restart()
        update = FakeDocument.update
        get = FakeDocument.get
        refreshes = 0

        def race(ref, *args, **kwargs):
            update(ref, {"foreign": "preserve"})
            return update(ref, *args, **kwargs)

        def offline(ref, *args, **kwargs):
            nonlocal refreshes
            if ref.id == old_id:
                refreshes += 1
                if refreshes > 1:
                    raise RuntimeError("retirement refresh offline")
            return get(ref, *args, **kwargs)

        with (
            mock.patch.object(FakeDocument, "update", race),
            mock.patch.object(FakeDocument, "get", offline),
        ):
            self.tick(1, 0, 0, vehicle=0)
            self.tick(3, 0, 0)
            self.tick(3, 2000, 900)
            self.checkpoint()
            self.assertEqual([key for key, row in self.db.data["sessions"].items() if row.get("open")],
                             [old_id])
        self.tick(3, 2000, 901, seconds=1)
        self.checkpoint()
        rows = self.db.data["sessions"]
        self.assertEqual(rows[old_id]["foreign"], "preserve")
        self.assertNotIn("open", rows[old_id])
        (next_id,) = [key for key, row in rows.items() if row.get("open")]
        self.restart(wh=2000)
        self.tick(3, 2500, 1800)
        self.tick(1, 2500, 1800)
        self.assertEqual(rows[next_id]["wh"], 2500)
        self.assertNotIn("open", rows[next_id])

    def test_ordinary_close_retains_interval_when_candidate_read_fails(self):
        self.begin()
        with mock.patch.object(FakeQuery, "stream", side_effect=RuntimeError("offline")):
            self.tick(1, 6000, 3600)
        ended = self.now
        self.assertFalse(self.db.data.get("sessions"))
        self.tick(1, 0, 0, vehicle=0)
        record = self.assert_closed(6000)
        self.assertEqual(record["ended_at"], ended)
        self.assertEqual(record["intervals"][0]["ended_at"], ended)

    def test_shutdown_retries_completed_blocks_in_order_after_candidate_reads_recover(self):
        self.begin()
        with mock.patch.object(FakeQuery, "stream", side_effect=RuntimeError("offline")):
            self.tick(1, 0, 0, vehicle=0)
            self.tick(1, 0, 0, vehicle=0)
            self.tick(3, 0, 0)
            self.tick(3, 2000, 900)
            self.tick(1, 2000, 900)
        self.assertFalse(self.db.data.get("sessions"))
        self.stop()
        rows = list(self.db.data["sessions"].values())
        self.assertEqual([row["wh"] for row in rows], [6000, 2000])
        for row in rows:
            self.assertEqual(sum(iv["wh"] for iv in row["intervals"]), row["wh"])

    def test_retirement_does_not_strip_a_different_marker_generation(self):
        self.begin()
        self.stop()
        old_id, _ = self.only()
        self.restart()
        self.db.collection("sessions").document(old_id).set({"writer": "other"}, merge=True)
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 0, 0, vehicle=0)
            self.tick(3, 0, 0)
            self.tick(3, 2000, 900)
            self.checkpoint()
        self.assertTrue(self.tracker.session_recovery_pending)
        self.assertEqual(self.only()[1]["writer"], "other")
        self.assertTrue(self.only()[1]["open"])
        self.assertTrue(any(old_id in call.args[0] and "generation changed" in call.args[0]
                            for call in log.call_args_list))

    def test_boot_lookup_failure_defers_close_and_replays_after_backoff(self):
        self.begin()
        self.stop()
        before = len(self.db.writes)
        with mock.patch.object(FakeQuery, "stream", side_effect=RuntimeError("offline")) as query:
            self.restart(wh=6900)
            self.tick(3, 7000, 4500, seconds=1)
            self.tick(1, 7000, 4500, seconds=1)
            self.assertEqual(query.call_count, 1)
            self.assertEqual(len(self.db.writes), before)
        self.tick(1, 7000, 4500)
        self.assert_closed(7000)

    def test_create_collision_does_not_overwrite_occupied_id(self):
        self.begin()
        self.db.collection("sessions").document(str(int(self.start.timestamp()))).set({"foreign": 1})
        self.checkpoint()
        self.assertEqual(self.only()[1], {"foreign": 1})

    def test_cas_does_not_write_without_snapshot_version(self):
        self.begin()
        self.stop()
        original = self.only()[1]
        with mock.patch.object(self.db, "document_version", return_value=None):
            self.tick(3, 7000, 4500)
            self.checkpoint()
        self.assertEqual(self.only()[1], original)

    def test_mutation_between_lookup_and_update_is_not_overwritten(self):
        self.begin()
        self.stop()
        self.tick(3, 7000, 4500)
        original_update = FakeDocument.update
        raced = False

        def race(ref, *args, **kwargs):
            nonlocal raced
            if not raced:
                raced = True
                ref.set({"wh": 9999, "writer": "foreign"}, merge=True)
            return original_update(ref, *args, **kwargs)

        with mock.patch.object(FakeDocument, "update", race):
            self.checkpoint()
        self.assertTrue(raced)
        self.assertEqual(self.only()[1]["wh"], 9999)
        self.assertEqual(self.only()[1]["writer"], "foreign")

    def test_stale_pending_close_cannot_overwrite_later_write(self):
        self.begin()
        self.stop()
        self.db.fail_writes = True
        self.tick(1, 6000, 3600)
        self.assertTrue(self.tracker.pending_sessions)
        self.db.fail_writes = False
        session_id, _ = self.only()
        self.db.collection("sessions").document(session_id).set(
            {"wh": 7000, "writer": "other", "seq": 1}, merge=True
        )
        self.tick(1, 6000, 3600)
        self.assertEqual(self.only()[1]["wh"], 7000)
        self.assertFalse(self.tracker.pending_sessions)

    def test_final_close_cas_conflict_retires_only_the_named_generation(self):
        for foreign in (False, True):
            with self.subTest(foreign_generation=foreign):
                self.db = FakeDB()
                self.tracker = bridge.StatusTracker(self.db)
                self.now = self.start
                self.begin()
                self.stop()
                old_id, _ = self.only()
                self.restart()
                self.tick(3, 6500, 4200)
                update = FakeDocument.update
                changed = {"foreign_field": True, "wh": 6200}
                if foreign:
                    changed.update(writer="foreign", seq=1)
                raced = False

                def race(ref, *args, **kwargs):
                    nonlocal raced
                    if ref.id == old_id and not raced:
                        raced = True
                        ref.set(changed, merge=True)
                    return update(ref, *args, **kwargs)

                with mock.patch.object(FakeDocument, "update", race):
                    self.tick(1, 6500, 4200, vehicle=0)
                self.assertFalse(self.tracker.pending_sessions)
                self.assertTrue(self.tracker.session_recovery_pending)
                self.tick(1, 0, 0, vehicle=0)
                self.tick(3, 0, 0)
                self.tick(3, 4000, 900)
                self.stop()
                rows = self.db.data["sessions"]
                self.assertEqual(rows[old_id]["wh"], 6200)
                self.assertTrue(rows[old_id]["foreign_field"])
                self.assertEqual(sum(row.get("open") is True for row in rows.values()), 1)
                self.assertEqual(rows[old_id].get("open") is True, foreign)
                self.restart(wh=4000)
                self.assertIsNotNone(self.tracker.boot_session_prefix)

    def test_landed_unacknowledged_create_gates_a_second_open_id(self):
        self.begin()
        self.db.lose_next_write_ack = True
        self.checkpoint()
        old_id, _ = self.only()
        get = FakeDocument.get

        def offline(ref, **kwargs):
            if ref.collection == "sessions" and ref.id == old_id:
                raise RuntimeError("marker readback offline")
            return get(ref, **kwargs)

        with mock.patch.object(FakeDocument, "get", offline):
            self.tick(1, 6000, 3600, vehicle=0)
            self.tick(1, 0, 0, vehicle=0)
            self.tick(3, 0, 0)
            self.tick(3, 4000, 900)
            self.assertTrue(self.tracker.session_recovery_pending)
            self.stop()
        self.assertEqual([key for key, row in self.db.data["sessions"].items() if row.get("open")], [old_id])
        self.stop()
        rows = self.db.data["sessions"]
        self.assertEqual(rows[old_id]["wh"], 6000)
        self.assertNotIn("open", rows[old_id])
        self.assertEqual([row["wh"] for row in rows.values() if row.get("open")], [4000])
        self.restart(wh=4000)
        self.assertIsNotNone(self.tracker.boot_session_prefix)

    def test_shutdown_resolves_blocking_pause_before_projecting_measured_tail(self):
        self.begin()
        self.stop()
        old_id, _ = self.only()
        self.restart()
        self.tick(3, 7000, 4500)
        self.db.fail_writes = True
        self.tick(1, 7000, 4500)
        self.tick(3, 8000, 5400)
        self.assertTrue(self.tracker.pending_sessions)
        self.db.fail_writes = False
        before = len(self.db.writes)
        self.tracker.drain_session(write_timeout=lambda: 0)
        self.assertEqual(len(self.db.writes), before)
        self.assertTrue(self.tracker.session_recovery_pending)
        sink = bridge.StatusSink(self.db, self.tracker, mock.Mock())
        sink.drain_history()
        session_id, record = self.only()
        self.assertEqual(session_id, old_id)
        self.assertIs(record["open"], True)
        self.assertEqual((record["wh"], sum(iv["wh"] for iv in record["intervals"])), (8000, 8000))
        prefix, tail = record["intervals"]
        self.assertEqual((prefix["wh"], tail["wh"]), (7000, 1000))
        self.assertEqual(tail["started_at"], prefix["ended_at"])
        self.assertEqual(tail["ended_at"] - tail["started_at"], timedelta(minutes=15))
        self.assertFalse(self.tracker.pending_sessions)

    def test_pending_pause_does_not_clobber_own_checkpoint_with_lost_ack(self):
        self.begin()
        self.db.fail_writes = True
        self.tick(1, 6000, 3600)
        self.tick(3, 6100, 3700)
        self.tick(3, 7000, 4500)
        self.assertTrue(self.tracker.pending_sessions)
        self.db.fail_writes = False
        self.db.lose_next_write_ack = True
        self.stop()
        self.assertFalse(self.tracker.pending_sessions)
        self.assertIs(self.only()[1]["open"], True)
        self.assertEqual(self.only()[1]["wh"], 7000)
        self.tick(1, 7000, 4500)
        self.assert_closed(7000, intervals=2)
