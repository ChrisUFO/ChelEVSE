"""Clean-stop projections, resume identity and ambiguous Firestore writes."""

import json
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from queue import Queue
from threading import Event, Thread, current_thread
from unittest import mock

from google.api_core.exceptions import DeadlineExceeded, PermissionDenied

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bridge  # noqa: E402
import status_sink  # noqa: E402
from fakes import FakeBatch, FakeDB, FakeDocument, FakeQuery  # noqa: E402
from mqtt_source import MqttSource, Snapshot  # noqa: E402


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
        self.tracker.checkpoint_session("test", force=True)

    def stop(self):
        self.tracker.drain_session(write_timeout=lambda: 5)

    def restart(self, *, wh=6000, state=3):
        self.db.data["status"] = {
            "current": {"state": state, "session_energy": wh, "elapsed": 3600}
        }
        self.db.bump_version("status", "current")
        self.reboot()

    def reboot(self):
        self.tracker = bridge.StatusTracker(self.db)
        self.tracker.seed()

    def publish_seed(self, wh=6000, elapsed=3600):
        sink = bridge.StatusSink(self.db, self.tracker, mock.Mock())
        sink.apply_status({"state": 3, "session_energy": wh, "elapsed": elapsed, "vehicle": 1}, "http")
        snapshot = self.db.collection("status").document("current").get()
        timestamp = snapshot.update_time
        return {"seconds": int(timestamp.timestamp()), "nanos": timestamp.microsecond * 1000}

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

    def test_periodic_checkpoint_requires_deadline_and_new_growth(self):
        consider = self.tracker.consider_session_checkpoint
        self.tick(3, 0, 0, seconds=0)
        self.tick(3, 0, 150, seconds=150)
        consider()
        self.tick(3, 100, 299, seconds=149)
        consider()
        self.assertFalse(self.db.writes)
        self.tick(3, 100, 300, seconds=1)
        consider()
        self.assertEqual(self.only()[1]["wh"], 100)
        self.tick(3, 100, 600, seconds=300)
        for _ in range(2):
            consider()
        self.assertEqual(len(self.db.writes), 1)
        self.tick(3, 200, 620, seconds=20)
        consider()
        self.assertEqual(self.only()[1]["wh"], 200)
        self.tick(1, 200, 620)
        consider()
        self.assertEqual(len(self.db.writes), 3)
        self.assert_closed(200)

    def test_periodic_checkpoint_does_not_write_a_positive_baseline_without_growth(self):
        self.tick(3, 6000, 3600, seconds=0)
        self.tick(3, 6000, 3900, seconds=300)
        self.tracker.consider_session_checkpoint()
        self.assertFalse(self.db.writes)

    def test_rejected_periodic_write_retries_at_next_cadence_without_growth(self):
        self.tick(3, 0, 0, seconds=0)
        self.tick(3, 100, 300, seconds=300)
        with mock.patch.object(FakeDocument, "create", side_effect=PermissionDenied("denied")):
            self.tracker.consider_session_checkpoint()
        self.assertFalse(self.db.writes)
        self.assertFalse(self.tracker.pending_sessions)
        self.assertIsNone(self.tracker._checkpoint_base)
        self.assertIsNone(self.tracker._checkpoint_target)
        self.assertEqual(self.tracker.open_interval.get("checkpoint_wh", 0), 0)
        self.tick(3, 100, 599, seconds=299)
        self.tracker.consider_session_checkpoint()
        self.assertFalse(self.db.writes)
        self.tick(3, 100, 600, seconds=1)
        self.tracker.consider_session_checkpoint()
        self.assertEqual(self.only()[1]["wh"], 100)
        self.assertEqual(self.tracker.open_interval["checkpoint_wh"], 100)
        self.assertEqual(len(self.db.writes), 1)

    def test_periodic_lost_ack_confirms_plateau_without_rewriting(self):
        self.tick(3, 0, 0, seconds=0)
        self.tick(3, 100, 300, seconds=300)
        self.db.lose_next_write_ack = True
        self.tracker.consider_session_checkpoint()
        original = self.only()
        self.assertEqual(self.tracker.open_interval.get("checkpoint_wh", 0), 0)
        self.assertEqual(self.tracker._checkpoint_target.attempted, original[1])
        self.tick(3, 100, 600, seconds=300)
        self.tracker.consider_session_checkpoint()
        self.assertEqual(self.only(), original)
        self.assertEqual(self.tracker.open_interval["checkpoint_wh"], 100)
        self.assertIsNone(self.tracker._checkpoint_target.attempted)
        self.assertEqual(len(self.db.writes), 1)

    def test_stalled_periodic_lookup_releases_lock_for_shutdown_checkpoint(self):
        self.tick(3, 0, 0, seconds=0)
        self.tick(3, 100, 300, seconds=300)
        sink = bridge.StatusSink(self.db, self.tracker, mock.Mock())
        stalled, draining = Event(), Event()
        options = []
        stream = FakeQuery.stream

        def lookup(query, **kwargs):
            options.append(kwargs)
            if len(options) == 1:
                stalled.set()
                if not draining.wait(2):
                    raise AssertionError("drain did not start")
                self.clock += kwargs.get("timeout", 300)
                raise DeadlineExceeded("periodic lookup stalled")
            return stream(query, **kwargs)

        def drain():
            started_at = self.clock
            draining.set()
            sink.drain_history(started_at=started_at)

        periodic = Thread(target=sink.consider_session_checkpoint)
        shutdown = Thread(target=drain)
        with mock.patch.object(FakeQuery, "stream", lookup), mock.patch.object(
            status_sink, "monotonic", side_effect=lambda: self.clock,
        ):
            periodic.start()
            try:
                self.assertTrue(stalled.wait(2))
                self.assertTrue(sink._lock.locked())
            finally:
                shutdown.start()
                periodic.join(2)
                shutdown.join(2)
        self.assertFalse(periodic.is_alive() or shutdown.is_alive())
        self.assertEqual(options, [{"retry": None, "timeout": 5}] * 2)
        self.assertEqual(self.only()[1]["wh"], 100)
        self.assertIs(self.only()[1]["open"], True)
        self.assertEqual(len(self.db.writes), 1)

    def test_periodic_lookup_and_write_share_one_rpc_budget(self):
        self.tick(3, 0, 0, seconds=0)
        self.tick(3, 100, 300, seconds=300)
        stream = FakeQuery.stream
        options = []

        def lookup(query, **kwargs):
            options.append(kwargs)
            self.clock += 3
            return stream(query, **kwargs)

        with mock.patch.object(FakeQuery, "stream", lookup), mock.patch.object(
            FakeDocument, "create", autospec=True, side_effect=FakeDocument.create,
        ) as create:
            self.tracker.consider_session_checkpoint()
        self.assertEqual(options, [{"retry": None, "timeout": 5}])
        self.assertEqual(create.call_args.kwargs, {"retry": None, "timeout": 2})
        self.assertEqual(self.only()[1]["wh"], 100)

    def test_failed_periodic_lookup_latches_nothing_then_merges_real_previous_row(self):
        self.begin()
        self.tick(1, 6000, 3600)
        original = self.only()
        self.tick(3, 6000, 3600)
        self.tick(3, 6100, 3900, seconds=300)
        with mock.patch.object(FakeQuery, "stream", side_effect=RuntimeError("offline")) as stream:
            self.tracker.consider_session_checkpoint()
            self.tracker.consider_session_checkpoint()
        self.assertEqual(stream.call_count, 1)
        self.assertEqual(len(self.db.writes), 1)
        self.assertEqual(self.only(), original)
        self.assertIsNone(self.tracker._checkpoint_base)
        self.assertIsNone(self.tracker._checkpoint_target)
        self.tick(3, 6200, 4200, seconds=300)
        self.tracker.consider_session_checkpoint()
        session_id, row = self.only()
        self.assertEqual(session_id, original[0])
        self.assertEqual(row["wh"], 6200)
        self.assertEqual([i["wh"] for i in row["intervals"]], [6000, 200])

    def test_periodic_lookup_failure_at_boot_cannot_publish_until_open_is_resolved(self):
        self.begin()
        self.stop()
        original = self.only()
        with mock.patch.object(FakeQuery, "stream", side_effect=RuntimeError("offline")):
            self.restart()
            self.tick(3, 6100, 3900, seconds=300)
            self.tracker.consider_session_checkpoint()
        self.assertEqual(len(self.db.writes), 1)
        self.assertEqual(self.only(), original)
        self.assertIsNone(self.tracker._checkpoint_base)
        self.assertIsNone(self.tracker._checkpoint_target)
        self.tick(3, 6200, 4200, seconds=300)
        self.tracker.consider_session_checkpoint()
        self.assertEqual(self.only(), original)
        self.tick(3, 6200, 4500, seconds=300)
        self.tracker.consider_session_checkpoint()
        self.assertEqual(self.only()[0], original[0])
        self.assertEqual(self.only()[1]["wh"], 6200)
        self.assertEqual(len(self.only()[1]["intervals"]), 1)
        self.assertEqual(len(self.db.writes), 2)

    def test_periodic_checkpoints_leave_identical_final_document_after_reset(self):
        def run(periodic):
            self.db = FakeDB()
            self.tracker = bridge.StatusTracker(self.db)
            self.now, self.clock = self.start, 1000
            self.begin()
            self.tick(1, 6000, 3600)
            session_id, _ = self.only()
            for wh, elapsed, step in ((6000, 3600, 600), (6200, 3900, 300),
                                      (0, 0, 10), (100, 300, 300)):
                self.tick(3, wh, elapsed, seconds=step)
                if periodic:
                    self.tracker.consider_session_checkpoint()
                    if wh in (6200, 100):
                        checkpoint_id, row = self.only()
                        self.assertEqual(checkpoint_id, session_id)
                        self.assertIs(row["open"], True)
                        self.assertEqual(len(row["intervals"]), 2)
            self.tick(1, 100, 300, seconds=10)
            self.assertEqual(len(self.db.writes), 4 if periodic else 2)
            self.assert_closed(6300, intervals=2)
            return json.dumps(self.only(), default=str, sort_keys=True).encode()

        self.assertEqual(run(True), run(False))

    def test_reset_after_idle_reboot_revokes_provisional_checkpoint_merge(self):
        def run(periodic):
            self.db = FakeDB()
            self.tracker = bridge.StatusTracker(self.db)
            self.now, self.clock = self.start, 1000
            self.begin()
            self.tick(1, 6000, 3600)
            old_id, old_row = self.only()
            self.restart(state=1)
            for wh, elapsed, step in ((6000, 3600, 600), (6100, 3900, 300),
                                      (0, 0, 10), (100, 300, 300)):
                self.tick(3, wh, elapsed, seconds=step)
                if periodic:
                    self.tracker.consider_session_checkpoint()
                    if wh == 6100:
                        early_id, early = self.only()
                        self.assertEqual(early_id, old_id)
                        self.assertIs(early["open"], True)
                        self.assertEqual(early["wh"], 6100)
                    elif wh == 100:
                        self.assertEqual(self.only(), (early_id, early))
            self.tick(1, 100, 300, seconds=10)
            rows = self.db.data["sessions"]
            self.assertEqual(rows[old_id], old_row)
            self.assertEqual(len(rows), 2)
            for row in rows.values():
                self.assertFalse({"open", "writer", "seq"} & row.keys())
                self.assertEqual(row["wh"], sum(iv["wh"] for iv in row["intervals"]))
            self.assertEqual(sorted(row["wh"] for row in rows.values()), [200, 6000])
            self.assertEqual(sum(row["wh"] for row in rows.values()), 6200)
            new = next(row for key, row in rows.items() if key != old_id)
            self.assertEqual(new["counter_close_wh"], 100)
            self.assertEqual(len(new["intervals"]), 1)
            return rows

        self.assertEqual(run(False), run(True))

    def provisional_merge_then_reset(self):
        self.begin()
        self.tick(1, 6000, 3600)
        old_id, original = self.only()
        self.restart(state=1)
        self.tick(3, 6000, 3600, seconds=600)
        self.tick(3, 6100, 3900, seconds=300)
        self.tracker.consider_session_checkpoint()
        self.assertEqual((self.only()[0], self.only()[1]["wh"]), (old_id, 6100))
        self.tick(3, 0, 0, seconds=10)
        self.tick(3, 100, 300, seconds=300)
        return old_id, original

    def assert_split_reset_rows(self, old_id, original, *, opened=False):
        rows = self.db.data["sessions"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[old_id], original)
        tail = next(row for key, row in rows.items() if key != old_id)
        self.assertEqual((tail["wh"], tail["counter_close_wh"]), (200, 100))
        self.assertEqual([iv["wh"] for iv in tail["intervals"]], [200])
        self.assertEqual({key for key in ("open", "writer", "seq") if key in tail},
                         {"open", "writer", "seq"} if opened else set())
        self.assertEqual(sum(row["wh"] for row in rows.values()), 6200)

    def test_elapsed_recovery_merges_a_provisional_split_into_legacy_row(self):
        def run(periodic):
            self.db = FakeDB()
            self.tracker = bridge.StatusTracker(self.db)
            self.now, self.clock = self.start, 1000
            self.begin()
            self.tick(1, 6000, 3600)
            old_id, legacy = self.only()
            del legacy["counter_close_wh"]
            self.db.bump_version("sessions", old_id)
            self.restart(state=1)
            self.tick(3, 6000, 0, seconds=600)
            self.tick(3, 6100, 300, seconds=300)
            if periodic:
                self.tracker.consider_session_checkpoint()
                self.assertEqual(len(self.db.data["sessions"]), 2)
            self.tick(3, 7300, 3900, seconds=3600)
            if periodic:
                self.tracker.consider_session_checkpoint()
            self.tick(1, 7300, 3900, seconds=10)
            self.assertEqual(self.only()[0], old_id)
            row = self.assert_closed(7300, intervals=2)
            self.assertEqual([iv["wh"] for iv in row["intervals"]], [6000, 1300])
            return json.dumps(self.db.data["sessions"], default=str, sort_keys=True)

        self.assertEqual(run(False), run(True))

    def test_shutdown_moves_invalidated_checkpoint_before_absent_reboot(self):
        old_id, original = self.provisional_merge_then_reset()
        self.tracker.consider_session_checkpoint()
        self.assertEqual(self.only()[1]["wh"], 6100)
        self.stop()
        self.assert_split_reset_rows(old_id, original, opened=True)
        self.restart(wh=0, state=1)
        self.tick(1, 0, 0, vehicle=0)
        self.assert_split_reset_rows(old_id, original)

    def test_rejected_atomic_split_leaves_the_prior_checkpoint_on_reboot(self):
        old_id, _ = self.provisional_merge_then_reset()
        prior = self.only()
        with mock.patch.object(FakeDocument, "create", side_effect=PermissionDenied("denied")):
            self.tick(1, 100, 300, seconds=10)
        self.assertEqual(self.only(), prior)
        self.restart(wh=0, state=1)
        self.tick(1, 0, 0, vehicle=0)
        self.assertEqual(self.only()[0], old_id)
        self.assert_closed(6100, intervals=2)

    def test_split_commit_with_lost_ack_survives_reboot_before_retry(self):
        old_id, original = self.provisional_merge_then_reset()
        self.db.lose_next_write_ack = True
        get = FakeDocument.get

        def reads_unavailable_after_commit(ref, **kwargs):
            if not self.db.lose_next_write_ack:
                raise DeadlineExceeded("split readback unavailable")
            return get(ref, **kwargs)

        with mock.patch.object(FakeDocument, "get", reads_unavailable_after_commit):
            self.tick(1, 100, 300, seconds=10)
        self.assertTrue(self.tracker.session_recovery_pending)
        self.assert_split_reset_rows(old_id, original)
        self.restart(wh=0, state=1)
        self.tick(1, 0, 0, vehicle=0)
        self.assert_split_reset_rows(old_id, original)

    def test_lost_atomic_split_ack_adopts_both_exact_results_without_rewriting(self):
        old_id, original = self.provisional_merge_then_reset()
        self.db.lose_next_write_ack = True
        with mock.patch.object(FakeBatch, "commit", autospec=True, side_effect=FakeBatch.commit) as commit:
            self.tick(1, 100, 300, seconds=10)
        commit.assert_called_once_with(mock.ANY, retry=None)
        self.assert_split_reset_rows(old_id, original)
        self.assertFalse(self.tracker.session_recovery_pending)
        self.assertEqual(len(self.db.commits), 1)
        self.assertEqual(len(self.db.commits[0]), 2)

    def test_foreign_version_during_split_retires_only_marker_and_unblocks_next_block(self):
        old_id, _ = self.provisional_merge_then_reset()
        doc = self.db.collection("sessions").document(old_id)
        doc.update({"foreign": True})
        self.tick(1, 100, 300, seconds=10)
        self.assertEqual(doc.get().to_dict()["wh"], 6100)
        self.assertTrue(doc.get().to_dict()["foreign"])
        self.assertNotIn("open", doc.get().to_dict())
        self.assertFalse(self.tracker.session_recovery_pending)
        self.tick(1, 0, 0, vehicle=0)
        self.tick(1, 0, 0, vehicle=0)
        self.tick(3, 0, 0)
        self.tick(3, 300, 300, seconds=300)
        self.tracker.consider_session_checkpoint()
        self.tick(1, 300, 300, seconds=10)
        self.assertEqual(sorted(row["wh"] for row in self.db.data["sessions"].values()), [300, 6100])
        self.assertFalse(self.tracker.session_recovery_pending)

    def test_move_conflict_cannot_retire_a_foreign_open_generation(self):
        old_id, _ = self.provisional_merge_then_reset()
        doc = self.db.collection("sessions").document(old_id)
        doc.update({"writer": "foreign", "seq": 1})
        foreign = doc.get().to_dict()
        self.tick(1, 100, 300, seconds=10)
        self.assertFalse(self.tracker.session_recovery_pending)
        self.tick(1, 0, 0, vehicle=0)
        self.tick(1, 0, 0, vehicle=0)
        self.tick(3, 0, 0)
        self.tick(3, 300, 300, seconds=300)
        self.tracker.consider_session_checkpoint()
        self.assertEqual(self.only(), (old_id, foreign))
        self.tick(1, 300, 300, seconds=10)
        self.assertEqual(doc.get().to_dict(), foreign)
        self.assertEqual(sorted(row["wh"] for row in self.db.data["sessions"].values()), [300, 6100])
        self.assertFalse(self.tracker.session_recovery_pending)

    def test_move_ack_readback_requires_exact_source_and_destination(self):
        old_id, original = self.provisional_merge_then_reset()
        self.db.lose_next_write_ack = True
        get = FakeDocument.get

        def change_source_after_commit(ref, **kwargs):
            if ref.id == old_id:
                ref.update({"foreign": True})
            return get(ref, **kwargs)

        with mock.patch.object(FakeDocument, "get", change_source_after_commit):
            self.tick(1, 100, 300, seconds=10)
        self.assert_split_reset_rows(old_id, {**original, "foreign": True})
        self.assertFalse(self.tracker.session_recovery_pending)
        self.assertNotEqual(self.tracker._last_finalized_session_id, next(
            row_id for row_id in self.db.data["sessions"] if row_id != old_id
        ))

    def test_repeated_periodic_ack_loss_does_not_duplicate_writes_or_rebase(self):
        self.begin()
        self.tick(1, 6000, 3600)
        session_id, _ = self.only()
        self.tick(3, 6000, 3600)
        for index in range(1, 4):
            wh = 6000 + index * 100
            self.tick(3, wh, 3600 + index * 300, seconds=300)
            self.db.lose_next_write_ack = True
            self.tracker.consider_session_checkpoint()
            self.tracker.consider_session_checkpoint()
            checkpoint_id, row = self.only()
            self.assertEqual(checkpoint_id, session_id)
            self.assertEqual((row["seq"], row["wh"]), (index, wh))
            self.assertEqual(len(self.db.writes), index + 1)
        self.tick(3, 6300, 4800, seconds=300)
        self.tracker.consider_session_checkpoint()
        self.assertEqual(len(self.db.writes), 4)
        self.tick(1, 6300, 4500)
        self.assert_closed(6300, intervals=2)
        self.assertEqual(len(self.db.writes), 5)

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

    def test_checkpoint_does_not_bill_post_sample_zero_pair(self):
        self.begin()
        self.stop()
        session_id, _ = self.only()
        self.restart()
        self.tick(3, 7000, 4500)
        self.tick(3, 8000, 5400)
        self.tick(3, 0, 5401, seconds=1)
        self.tick(3, 0, 5402, seconds=1)
        self.stop()
        actual_id, row = self.only()
        self.assertEqual(actual_id, session_id)
        self.assertEqual((row["wh"], row["counter_close_wh"], sum(i["wh"] for i in row["intervals"])),
                         (8000, 8000, 8000))

    def test_http_acquisition_before_seed_preserves_the_mqtt_step_and_checkpoint_span(self):
        for offset, reading, expected in ((90, 340, 340), (90, 100040, 6040), (0, 100040, 6040)):
            with self.subTest(offset=offset, reading=reading):
                self.db = FakeDB()
                self.tracker = bridge.StatusTracker(self.db)
                self.now, self.clock = self.start, 1000
                if reading > 340:
                    self.begin()
                    self.tick(3, 0, 0, seconds=30)
                else:
                    self.tracker.seed()
                self.clock = 4600
                acquired = self.now
                sink = bridge.StatusSink(self.db, self.tracker, mock.Mock())
                fields = {"state": 3, "session_energy": 40, "elapsed": 0, "vehicle": 1,
                          "total_energy": 100}

                def seed_with_concurrent_delivery():
                    self.clock = 4720
                    self.now = acquired + timedelta(seconds=120)
                    return True

                sink.apply_status(fields, "http", seed=seed_with_concurrent_delivery)
                sink.apply_status(
                    {**fields, "session_energy": reading, "elapsed": 30, "total_energy": 100.3}, "mqtt",
                    acquired_wall=acquired + timedelta(seconds=offset), acquired_boot=4600 + offset,
                )
                if reading != 340:
                    self.tick(1, reading, 60, seconds=30)
                else:
                    sink.drain_history()
                    self.assertAlmostEqual(self.db.data["history"][acquired.date().isoformat()]["kwh"], 0.3)
                _, row = self.only()
                self.assertEqual(row["wh"], expected)
                self.assertEqual([i["wh"] for i in row["intervals"]], [300 if reading == 340 else 6040])

    def test_cached_pilot_publish_cannot_hide_a_meter_delta_from_drain_and_reboot(self):
        self.tracker.seed()
        sink = bridge.StatusSink(self.db, self.tracker, mock.Mock())
        pending = Queue()
        mqtt = MqttSource("test", on_status=lambda record: bridge.enqueue_latest(pending, record))
        self.addCleanup(mqtt.stop)
        fields = {"state": 1, "session_energy": 0, "total_energy": 100, "vehicle": 1}
        self.assertTrue(bridge._apply_http_status(sink, mqtt, fields, fields, 0, 0))
        self.clock += 60
        mqtt._pending["total_energy"] = 100.04
        mqtt.flush()
        mqtt._pending["pilot"] = 32
        mqtt.flush()
        with mock.patch.object(bridge._stop, "is_set", side_effect=pending.empty):
            bridge.mqtt_status_loop(sink, pending)
        sink.force_write()
        sink.drain_history()
        self.reboot()
        self.assertEqual(self.tracker.total_energy, 100.04)
        self.assertAlmostEqual(sum(day["kwh"] for day in self.db.data.get("history", {}).values()), 0.040)

    def test_unpublished_growth_retains_the_last_acknowledged_seed_receipt(self):
        self.begin()
        receipt = self.publish_seed()
        self.tick(3, 6040, 3606, seconds=6)
        self.stop()
        old_id, row = self.only()
        self.assertEqual(row["wh"], 6040)
        self.reboot()
        self.tick(1, 0, 0, vehicle=0)
        self.now += timedelta(days=3)
        self.reboot()
        self.tick(1, 0, 0, vehicle=0)
        self.assertEqual(self.only()[0], old_id)
        self.assert_closed(6040)
        self.assertIn(receipt, self.only()[1]["covered_status_updates"])

    def test_fresh_zero_prevents_a_legacy_stale_positive_seed_close(self):
        self.begin()
        self.tick(1, 6000, 3600)
        original = self.only()
        self.restart()
        self.now += timedelta(days=3)
        self.tick(3, 0, 0)
        self.tick(1, 0, 0, vehicle=0)
        self.assertEqual(self.only(), original)

    def test_late_seed_does_not_initialize_session_from_its_own_queued_publication(self):
        sink = bridge.StatusSink(self.db, self.tracker, mock.Mock())
        self.db.fail_reads = True
        self.assertFalse(self.tracker.seed())
        for state, wh in ((1, 0), (3, 0), (3, 100)):
            self.now += timedelta(minutes=1)
            self.clock += 60
            sink.apply_status({"state": state, "session_energy": wh, "elapsed": 60, "vehicle": 1}, "http")
        sink.force_write()
        self.db.fail_reads = False
        self.tracker._open_retry_at = 0
        self.assertTrue(self.tracker.seed())
        self.tick(3, 400, 120, seconds=60)
        self.tick(1, 400, 120)
        self.assert_closed(400)

    def test_checkpoint_uses_vehicle_evidence_from_its_positive_sample(self):
        self.begin()
        self.tick(1, 6000, 3600, seconds=1)
        session_id, _ = self.only()
        ref = self.db.collection("sessions").document(session_id)
        ref.update({"counter_close_wh": bridge.firestore.DELETE_FIELD})
        self.restart(state=1, wh=6000)
        self.tick(3, 6000, 3600, seconds=7200)
        self.tick(3, 6500, 4500)
        self.tick(3, 0, 4501, seconds=1, vehicle=0)
        self.stop()
        self.assertEqual(self.only()[0], session_id)
        self.assertEqual(self.only()[1]["wh"], 6500)

    def test_contiguous_clear_does_not_certify_the_unarchived_part_of_a_seed(self):
        self.begin()
        self.tick(1, 6000, 3600, seconds=0)
        session_id, _ = self.only()
        status = self.db.collection("status").document("current")
        version = status.set({"state": 3, "session_energy": 6100, "elapsed": 3600}).update_time
        revision = {"seconds": int(version.timestamp()), "nanos": version.microsecond * 1000}
        self.reboot()
        self.tick(3, 100, 0, seconds=1)
        self.tick(3, 1200, 900, seconds=900)
        self.tick(1, 1200, 901, seconds=1)
        self.assertEqual(self.only()[0], session_id)
        self.assertEqual(self.only()[1]["wh"], 7200)
        self.assertNotIn(revision, self.only()[1].get("covered_status_updates", ()))
        self.now += timedelta(days=3)
        self.reboot()
        self.tick(1, 0, 0, vehicle=0)
        self.assertEqual(sorted(row["wh"] for row in self.db.data["sessions"].values()), [6100, 7200])

    def test_checkpoint_keeps_zero_elapsed_from_the_positive_sample(self):
        self.begin()
        self.stop()
        self.restart()
        self.tick(3, 6000, 0, seconds=0)
        self.tick(3, 0, 3700)
        self.stop()
        _, row = self.only()
        self.assertEqual(row["started_at"], self.start)
        self.assertEqual(row["elapsed"], 3600)  # The prior checkpoint's elapsed wins the merge.

    def test_checkpoint_receipt_does_not_cover_a_later_sample_without_elapsed(self):
        self.begin()
        self.publish_seed()
        self.now += timedelta(minutes=15)
        self.clock += 900
        self.publish_seed(8000, elapsed=None)
        self.stop()
        old_id, checkpoint = self.only()
        self.assertEqual(checkpoint["wh"], 6000)
        self.reboot()
        self.tick(1, 0, 0, vehicle=0)
        self.reboot()
        self.tick(1, 0, 4500, seconds=1, vehicle=0)
        self.assertEqual(self.only()[0], old_id)
        self.assertEqual(self.only()[1]["wh"], 8000)

    def test_cleared_epoch_split_does_not_cover_the_seed_it_discarded(self):
        self.begin()
        self.publish_seed()
        self.stop()
        old_id, _ = self.only()
        self.now += timedelta(minutes=15)
        self.clock += 900
        receipt = self.publish_seed(8000, elapsed=4500)
        self.reboot()
        self.tick(1, 0, 0, seconds=0, vehicle=0)
        idle_at = self.now
        self.now -= timedelta(days=3)
        self.reboot()
        self.tick(3, 100, 0)
        self.tick(3, 1200, 900)
        self.tick(1, 1200, 900)
        new_id, new_row = next((key, row) for key, row in self.db.data["sessions"].items() if key != old_id)
        self.assertEqual(new_row["wh"], 1200)
        self.now = idle_at
        self.reboot()
        self.tick(1, 0, 4500, seconds=1, vehicle=0)
        self.assertEqual({key: row["wh"] for key, row in self.db.data["sessions"].items()},
                         {old_id: 8000, new_id: 1200})
        self.assertNotIn(receipt, new_row.get("covered_status_updates", []))

    def test_http_receipt_advances_through_the_mqtt_seed_cache(self):
        self.begin()
        sink = bridge.StatusSink(self.db, self.tracker, mock.Mock())
        pending = Queue()
        mqtt = MqttSource("test", on_status=lambda record: bridge.enqueue_latest(pending, record))
        self.addCleanup(mqtt.stop)
        fields = {"state": 3, "session_energy": 6000, "elapsed": 3600, "vehicle": 1}
        self.assertTrue(bridge._apply_http_status(sink, mqtt, fields, fields, 0, 0))
        mqtt._pending["pilot"] = 32
        mqtt.flush()
        with mock.patch.object(bridge._stop, "is_set", side_effect=pending.empty):
            bridge.mqtt_status_loop(sink, pending)
        sink.force_write()
        self.stop()
        original_id, _ = self.only()
        self.reboot()
        self.tick(1, 0, 0, vehicle=0)
        self.now -= timedelta(days=3)
        self.reboot()
        self.tick(1, 0, 0, vehicle=0)
        self.assertEqual(self.only()[0], original_id)
        self.assert_closed(6000)

    def test_offline_after_lost_charging_ack_cannot_restore_old_idle_payload(self):
        sink = bridge.StatusSink(self.db, self.tracker, mock.Mock())
        sink.apply_status({"state": 1, "session_energy": 0, "vehicle": 0}, "http")
        sink.apply_status({"state": 3, "session_energy": 4000, "elapsed": 900, "vehicle": 1}, "http")
        self.db.lose_next_write_ack = True
        with self.assertRaisesRegex(RuntimeError, "acknowledgement lost"):
            sink.force_write()
        sink.apply_offline("test")
        status = self.db.data["status"]["current"]
        self.assertEqual((status["state"], status["session_energy"]), (3, 4000))
        self.reboot()
        self.tick(1, 0, 0, vehicle=0)
        self.assertEqual(self.only()[1]["wh"], 4000)

    def test_in_block_reset_projection_is_byte_identical_at_close(self):
        results = []
        for checkpointed in (False, True):
            self.db = FakeDB()
            self.tracker = bridge.StatusTracker(self.db)
            self.now = self.start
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

    def test_first_resumed_tick_is_enough_to_extend_the_persisted_tail(self):
        self.begin()
        self.stop()
        old_id, _ = self.only()
        self.restart()
        self.tick(3, 7000, 4500, seconds=900)
        self.stop()
        session_id, row = self.only()
        self.assertEqual(session_id, old_id)
        self.assertEqual((row["wh"], row["counter_close_wh"]), (7000, 7000))
        self.assertEqual(row["intervals"], [{"started_at": self.start, "ended_at": self.now, "wh": 7000}])

    def test_rollback_anchored_tail_uses_the_retained_prefix_bound(self):
        self.begin()
        prefix_end = self.now
        self.stop()
        self.restart()
        self.now -= timedelta(minutes=30)
        self.tick(3, 6000, 3600, seconds=0)
        self.tick(1, 6000, 3600, seconds=900)
        self.tick(3, 8000, 5100, seconds=600)
        self.stop()
        _, row = self.only()
        self.assertEqual(row["wh"], 8000)
        self.assertEqual(row["intervals"], [
            {"started_at": self.start, "ended_at": prefix_end, "wh": 6000},
            {"started_at": prefix_end, "ended_at": prefix_end + timedelta(minutes=25), "wh": 2000},
        ])

    def test_cached_absence_holds_the_disconnect_debounce(self):
        self.begin()
        self.stop()
        self.restart()
        self.tick(3, 7000, 4500)
        for expected, fresh in ((1, True), (1, False), (2, True)):
            self.tick(1, 7000, 4500, vehicle=0, vehicle_fresh=fresh)
            self.assertEqual(self.tracker.vehicle_absent_ticks, expected)
        self.tick(3, 0, 0)
        self.tick(3, 4000, 900)
        self.tick(1, 4000, 900)
        rows = self.db.data["sessions"].values()
        self.assertEqual(sorted((row["wh"], sum(iv["wh"] for iv in row["intervals"])) for row in rows),
                         [(4000, 4000), (7000, 7000)])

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
                    self.assertEqual((checkpoint["wh"], checkpoint["counter_close_wh"]), (6000, 6000))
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

    def test_last_positive_checkpoint_survives_a_connected_paused_boot(self):
        for unusable, regrowth, gap, expected_wh in ((0, 6000, 1, 6000), (None, 2000, 900, 8000)):
            with self.subTest(last_counter=unusable, regrowth=regrowth):
                self.db = FakeDB()
                self.tracker = bridge.StatusTracker(self.db)
                self.now = self.start
                self.begin()
                positive_end = self.now
                self.tick(3, unusable, 3601, seconds=1)
                self.stop()
                session_id, record = self.only()
                self.assertEqual((record["wh"], record["counter_close_wh"], record["elapsed"]), (6000, 6000, 3600))
                self.assertEqual(record["ended_at"], positive_end)
                self.assertEqual(record["intervals"][0]["ended_at"], positive_end)
                self.assertNotIn("counter_zero", record)
                self.restart(state=1, wh=0)
                self.tick(1, 0, 0, vehicle=1)
                self.stop()
                self.assertIs(self.only()[1]["open"], True)
                self.reboot()
                self.tick(3, 0, 0, seconds=1)
                self.tick(3, regrowth, 3602, seconds=gap)
                self.tick(1, regrowth, 3602)
                self.assertEqual(self.only()[0], session_id)
                self.assert_closed(expected_wh)

    def test_checkpoint_zero_keeps_accumulated_base_across_a_live_pause(self):
        self.begin()
        self.tick(3, 0, 3601, seconds=1)
        self.stop()
        session_id, _ = self.only()
        self.restart()
        self.tick(1, 0, 3601, vehicle=1)
        self.tick(3, 0, 3602, seconds=1)
        self.tick(3, 2000, 4501)
        self.tick(1, 2000, 4501)
        self.assertEqual(self.only()[0], session_id)
        self.assert_closed(8000)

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

        def snapshot(arrival, wh, offset, *, vehicle=1, vehicle_fresh=False):
            return Snapshot(
                {"state": 3, "vehicle": vehicle, "session_energy": wh, "elapsed": offset},
                arrival, True, observed_at=clock + offset, vehicle_fresh=vehicle_fresh,
                acquired_wall=when + timedelta(seconds=offset), acquired_boot=clock + offset,
            )

        for record in (
            snapshot(1, 0, 0), snapshot(2, 0, 1, vehicle=0), snapshot(3, 300, 901, vehicle_fresh=True),
        ):
            pending.put_nowait(record)

        def produce():
            bridge.enqueue_latest(pending, snapshot(4, 400, 1801))
            refilled.set()

        apply = sink.apply_status

        def observe(fields, source, *, arrival, observed_at, **kwargs):
            arrivals.append(arrival)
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
        self.now = when + timedelta(seconds=1801)
        self.clock = clock + 1801
        self.tick(1, 400, 1801)
        self.assert_closed(500)

    def test_superseded_mqtt_zero_does_not_bill_rebound_twice(self):
        self.begin(40)
        sink = bridge.StatusSink(self.db, self.tracker, mock.Mock())
        pending = Queue(bridge.MQTT_PENDING_QUEUE)
        for arrival, wh in enumerate((0, 40), 1):
            bridge.enqueue_latest(pending, Snapshot(
                {"state": 3, "vehicle": 1, "session_energy": wh, "elapsed": 3600 + arrival},
                arrival, True, acquired_wall=self.now + timedelta(seconds=arrival),
                acquired_boot=self.clock + arrival,
            ))
        with mock.patch.object(bridge._stop, "is_set", side_effect=pending.empty):
            bridge.mqtt_status_loop(sink, pending)
        self.tick(1, 40, 3602)
        self.assert_closed(40)

    def test_repeated_counter_noise_cannot_evict_an_idle_edge(self):
        pending = Queue(bridge.MQTT_PENDING_QUEUE)
        for arrival in range(1, 41):
            bridge.enqueue_latest(pending, Snapshot(
                {"state": 1 if arrival == 2 else 3, "vehicle": 1, "session_energy": arrival % 2},
                arrival, True,
            ))
        self.assertEqual([pending.get_nowait().arrival for _ in range(3)], [1, 2, 40])
        self.assertTrue(pending.empty())

    def test_queued_acquisition_gaps_meter_new_epoch_after_witnessed_disconnect(self):
        self.begin(100)
        self.stop()
        self.restart(wh=100)
        self.tick(1, 0, 0, vehicle=0)
        sink = bridge.StatusSink(self.db, self.tracker, mock.Mock())
        pending = Queue(bridge.MQTT_PENDING_QUEUE)
        start = self.now + timedelta(hours=5)
        boot = self.clock + 18000
        for arrival, (wh, seconds, vehicle) in enumerate(((0, 0, 1), (300, 901, 1), (400, 1801, None)), 1):
            fields = {"state": 3, "session_energy": wh, "elapsed": seconds}
            if vehicle is not None:
                fields["vehicle"] = vehicle
            bridge.enqueue_latest(pending, Snapshot(
                fields, arrival, True, vehicle_fresh=arrival == 1,
                acquired_wall=start + timedelta(seconds=seconds), acquired_boot=boot + seconds,
            ))
        self.now = start + timedelta(seconds=1802)
        self.clock = boot + 1802
        with mock.patch.object(bridge._stop, "is_set", side_effect=pending.empty):
            bridge.mqtt_status_loop(sink, pending)
        self.tick(1, 400, 1802)
        rows = self.db.data["sessions"].values()
        self.assertEqual(sorted((row["wh"], sum(iv["wh"] for iv in row["intervals"])) for row in rows),
                         [(100, 100), (400, 400)])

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
        timestamp = self.db.collection("status").document("current").get().update_time
        receipt = {"seconds": int(timestamp.timestamp()), "nanos": timestamp.microsecond * 1000}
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
        self.assertIn(receipt, record["covered_status_updates"])

    def test_published_revision_covers_a_counterless_replay_past_a_newer_candidate(self):
        sink = bridge.StatusSink(self.db, self.tracker, mock.Mock())
        for wh, elapsed in ((0, 0), (6000, 3600)):
            self.now = self.start + timedelta(seconds=elapsed)
            self.clock = 1000 + elapsed
            sink.apply_status(
                {"state": 3, "session_energy": wh, "elapsed": elapsed, "vehicle": 1}, "http",
            )
        sink.force_write()
        self.stop()
        session_id, _ = self.only()
        self.tracker = bridge.StatusTracker(self.db)
        self.tracker.seed()
        self.tick(3, 6000, 3600, seconds=1)
        self.tick(3, 0, 0)
        self.tick(3, 2000, 900)
        self.db.lose_next_write_ack = True
        self.tick(1, 2000, 900)
        self.db.collection("sessions").document("unrelated").set({
            "started_at": self.now, "ended_at": self.now + timedelta(minutes=1), "wh": 9000,
        })
        self.tracker = bridge.StatusTracker(self.db)
        self.tracker.seed()
        self.tick(3, None, None)
        self.tick(1, 0, 0, seconds=3 * 86400, vehicle=0)
        rows = self.db.data["sessions"]
        self.assertEqual(set(rows), {session_id, "unrelated"})
        self.assertEqual(rows[session_id]["wh"], 8000)
        self.assertEqual(rows[session_id]["counter_close_wh"], 2000)
        self.assertEqual(sum(iv["wh"] for iv in rows[session_id]["intervals"]), 8000)

    def test_distinct_small_seed_is_not_covered_by_older_large_close(self):
        self.begin(9000)
        self.tick(1, 9000, 3600)
        old_id, original = self.only()
        self.db.collection("status").document("current").set(
            {"state": 3, "session_energy": 2000, "elapsed": 900},
        )
        self.tracker = bridge.StatusTracker(self.db)
        self.tracker.seed()
        self.tick(1, 0, 0, seconds=3 * 86400, vehicle=0)
        rows = self.db.data["sessions"]
        self.assertEqual(rows[old_id], original)
        self.assertEqual(sorted(row["wh"] for row in rows.values()), [2000, 9000])

    def test_unplugged_during_downtime_cannot_lend_its_receipt_to_a_new_plug_in(self):
        self.begin()
        old_receipt = self.publish_seed()
        self.stop()
        old_id, _ = self.only()
        self.reboot()
        self.tick(1, 0, 0, vehicle=0)
        self.assert_closed(6000)

        sink = bridge.StatusSink(self.db, self.tracker, mock.Mock())
        # Reboot the second plug-in before cadence: this pins the uncheckpointed
        # seed-only close rather than retirement of an already archived block.
        for seconds, wh, elapsed in ((3600, 0, 0), (250, 1000, 250)):
            self.now += timedelta(seconds=seconds)
            self.clock += seconds
            sink.apply_status({"state": 3, "session_energy": wh, "elapsed": elapsed, "vehicle": 1}, "http")
        sink.force_write()
        revision = self.db.collection("status").document("current").get().update_time
        new_receipt = {"seconds": int(revision.timestamp()), "nanos": revision.microsecond * 1000}
        self.tracker = bridge.StatusTracker(self.db)
        self.tracker.seed()
        self.tick(1, 0, 0, seconds=3 * 86400, vehicle=0)

        rows = self.db.data["sessions"]
        self.assertEqual(rows[old_id]["covered_status_updates"], [old_receipt])
        self.assertEqual(sorted(row["wh"] for row in rows.values()), [1000, 6000])
        self.assertNotEqual(new_receipt, old_receipt)
        self.assertIn([new_receipt], [row["covered_status_updates"] for row in rows.values()])

    def test_deferred_equal_counter_cannot_borrow_the_seed_receipt(self):
        self.begin()
        receipt = self.publish_seed()
        self.tick(1, 6000, 3600)
        old_id, _ = self.only()
        with mock.patch.object(FakeQuery, "stream", side_effect=RuntimeError("lookup offline")):
            self.reboot()
            sink = bridge.StatusSink(self.db, self.tracker, mock.Mock())
            for state, wh, elapsed, vehicle in ((1, 0, 0, 0), (3, 0, 0, 1), (3, 6000, 3600, 1)):
                self.now += timedelta(hours=1)
                self.clock += 3600
                sink.apply_status(
                    {"state": state, "vehicle": vehicle, "session_energy": wh, "elapsed": elapsed}, "http",
                )
            sink.force_write()
        self.reboot()
        self.tick(1, 0, 0, seconds=3 * 86400, vehicle=0)
        rows = self.db.data["sessions"]
        self.assertEqual(sorted(row["wh"] for row in rows.values()), [6000, 6000])
        self.assertEqual(rows[old_id]["covered_status_updates"], [receipt])

    def test_unacknowledged_status_write_does_not_invent_a_receipt(self):
        for lands in (False, True):
            with self.subTest(committed=lands):
                self.db = FakeDB()
                self.tracker = bridge.StatusTracker(self.db)
                self.now = self.start
                self.begin()
                sink = bridge.StatusSink(self.db, self.tracker, mock.Mock())
                sink.apply_status({"state": 3, "session_energy": 6000, "elapsed": 3600, "vehicle": 1}, "http")
                old_version = self.db.document_version("status", "current")
                self.db.lose_next_write_ack = lands
                self.db.fail_writes = not lands
                with self.assertRaises(RuntimeError):
                    sink.force_write()
                self.db.fail_writes = False
                self.assertEqual(self.db.document_version("status", "current") != old_version, lands)
                self.stop()
                self.assertEqual(self.only()[1]["covered_status_updates"], [{
                    "seconds": int(old_version.timestamp()), "nanos": old_version.microsecond * 1000,
                }])

    def test_receipt_cap_pins_consumed_boot_and_latest_proven_cached_revision(self):
        self.restart()
        boot = self.db.document_version("status", "current")
        self.tick(3, 6000, 3600, seconds=1)
        self.now += timedelta(minutes=15)
        self.clock += 900
        sink = bridge.StatusSink(self.db, self.tracker, mock.Mock())
        fields = {"state": 3, "session_energy": 7000, "elapsed": 4500, "vehicle": 1}
        sink.apply_status(fields, "mqtt", arrival=1, counter_arrival=1)
        for _ in range(9):
            sink.force_write()
        sink.apply_status(fields, "mqtt", arrival=2, counter_arrival=1, counter_fresh=False)
        sink.force_write()
        sink.apply_offline("test")
        latest = self.db.document_version("status", "current")
        self.stop()
        receipts = self.only()[1]["covered_status_updates"]
        self.assertEqual(len(receipts), 8)
        self.assertEqual(len({(item["seconds"], item["nanos"]) for item in receipts}), 8)
        for timestamp in (boot, latest):
            self.assertIn({"seconds": int(timestamp.timestamp()), "nanos": timestamp.microsecond * 1000}, receipts)

    def test_authentic_seed_revision_stays_covered_after_clock_rollback(self):
        self.begin()
        self.publish_seed()
        self.stop()
        self.reboot()
        self.tick(1, 0, 0, vehicle=0)
        self.reboot()
        self.now -= timedelta(days=3)
        self.tick(1, 0, 0, seconds=0, vehicle=0)
        self.assert_closed(6000)

    def test_seed_receipt_read_failure_keeps_frozen_close_behind_newer_candidate(self):
        self.begin()
        self.publish_seed()
        self.tick(1, 6000, 3600)
        old_id, original = self.only()
        self.db.collection("sessions").document("newer").set(
            {"started_at": self.now, "ended_at": self.now + timedelta(seconds=900), "wh": 1000}
        )
        self.reboot()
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
                    self.publish_seed()
                    self.stop()
                    session_id, _ = self.only()
                    self.reboot()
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
                        self.reboot()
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

    def test_shutdown_does_not_retire_marker_when_owning_close_retry_fails(self):
        self.begin()
        self.stop()
        self.restart()
        self.tick(3, 7000, 4500)
        self.db.fail_writes = True
        self.tick(1, 7000, 4500)
        self.tick(3, 8000, 5400)
        self.db.fail_writes = False
        session_id, checkpoint = self.only()
        version = self.db.document_version("sessions", session_id)
        owner = self.tracker._pending_targets[session_id]
        update = FakeDocument.update

        def fail_only_close(ref, fields, *args, **kwargs):
            if fields.get("wh") == 7000:
                raise RuntimeError("owning close remains offline")
            return update(ref, fields, *args, **kwargs)

        with mock.patch.object(FakeDocument, "update", fail_only_close):
            self.stop()
        self.assertEqual(self.only()[1], checkpoint)
        self.assertIs(self.only()[1]["open"], True)
        self.assertEqual(self.db.document_version("sessions", session_id), version)
        self.assertEqual(self.tracker.pending_sessions[session_id]["wh"], 7000)
        self.assertIs(self.tracker._pending_targets[session_id], owner)

    def test_drain_retries_newer_close_sharing_the_attempted_owners_target(self):
        self.begin()
        self.stop()
        self.restart()
        self.tick(3, 7000, 4500)
        self.db.fail_writes = True
        self.tick(1, 7000, 4500)
        self.db.fail_writes = False
        session_id, _ = self.only()
        target = self.tracker._pending_targets[session_id]
        update = FakeDocument.update
        attempts = []

        def fail_newer_once(ref, fields, *args, **kwargs):
            if fields.get("wh") == 8000:
                attempts.append(fields["wh"])
                if len(attempts) == 1:
                    raise RuntimeError("newer close temporarily offline")
            return update(ref, fields, *args, **kwargs)

        def newly_unblocked(*, write_timeout):
            if self.tracker._retiring_marker is not None:
                return False
            self.assertEqual(self.only()[1]["wh"], 7000)
            self.tracker._write_session(
                session_id, {**target.stored, "wh": 8000}, target=target, write_timeout=write_timeout,
            )
            self.assertEqual(self.tracker.pending_sessions[session_id]["wh"], 8000)
            return True

        self.tracker._closes_waiting_for_candidate.append(newly_unblocked)
        with mock.patch.object(FakeDocument, "update", fail_newer_once):
            self.stop()
        self.assertEqual(attempts, [8000, 8000])
        self.assertEqual(self.only()[1]["wh"], 8000)
        self.assertFalse(self.tracker.pending_sessions)

    def test_shutdown_retries_measured_close_after_metadata_retirement(self):
        self.begin()
        self.stop()
        self.restart()
        self.db.fail_writes = True
        self.tick(1, 0, 0, vehicle=0)
        self.tick(3, 0, 0)
        self.tick(3, 7000, 3600, seconds=3600)
        self.tick(1, 7000, 3600)
        self.assertTrue(self.tracker.session_recovery_pending)
        self.assertTrue(self.tracker._closes_waiting_for_candidate)
        self.db.fail_writes = False
        self.stop()
        rows = self.db.data["sessions"].values()
        self.assertEqual(sorted((row["wh"], sum(iv["wh"] for iv in row["intervals"])) for row in rows),
                         [(6000, 6000), (7000, 7000)])
        self.assertFalse(self.tracker.session_recovery_pending)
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
