"""The day-split CLI's write contract, with Firestore-shaped fakes."""

import io
import math
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from unittest.mock import patch

from test_day_split_repair import NOV, OCT, S1, S2, S3, document, fixture

import repair_day_split as cli


class Snapshot:
    def __init__(self, ref):
        self.reference = ref
        self.id = ref.id
        self.update_time = ref.version
        self.data = None if ref.data is None else dict(ref.data)

    def to_dict(self):
        return self.data


class Reference:
    def __init__(self, name, data):
        self.id = name
        self.data = data
        self.version = object()
        self.updates = []
        self.fail_once = False

    def get(self):
        return Snapshot(self)

    def update(self, payload, *, option):
        self.updates.append((payload, option))
        if option is not self.version:
            raise RuntimeError("last_update_time mismatch")
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError("injected write failure")
        self.data.update(payload)
        self.version = object()


class Collection(dict):
    def document(self, name):
        return self.get(name, Reference(name, None))

    def stream(self):
        return (ref.get() for ref in self.values())


class Database:
    project = "fake"

    def __init__(self, window):
        _, meters, sessions = fixture(window)
        self.history = Collection((str(day), Reference(str(day), doc)) for day, doc in meters.items())
        self.sessions = Collection((key, Reference(key, doc)) for key, doc in sessions.items())

    def collection(self, name):
        return {"history": self.history, "sessions": self.sessions}[name]

    def write_option(self, *, last_update_time):
        return last_update_time


def run(db, window=OCT, *flags, today=date(2026, 12, 11)):
    args = cli.parse_args([window, "--tz", "America/Denver", *flags])
    with redirect_stdout(io.StringIO()) as out:
        code = cli.run(db, args, today=today)
    return code, out.getvalue()


class RepairDaySplitCliTests(unittest.TestCase):
    def test_dry_run_prints_targets_and_never_updates(self):
        db = Database(OCT)
        code, output = run(db)
        self.assertEqual(code, 0)
        for text in (
            "DRY RUN - no writes", "1267.232 unreachable", "1350.311 unreachable",
            "6288.073457 Wh", "47.755000 Wh", "density W", "3 to write",
        ):
            self.assertIn(text, output)
        self.assertTrue(all(not ref.updates for ref in db.sessions.values()))
        self.assertTrue(all(not ref.updates for ref in db.history.values()))
        self.assertEqual(db.sessions[S3].data["wh"], 10833.34)

    def test_apply_payload_and_rerun_convergence(self):
        db = Database(OCT)
        versions = {key: ref.version for key, ref in db.sessions.items()}
        stored = {key: ref.data["wh"] for key, ref in db.sessions.items()}
        db.sessions[S3].data["gap_wh"] = 17
        self.assertIn("3 applied, 0 failed", run(db, OCT, "--apply")[1])
        for key, ref in db.sessions.items():
            self.assertEqual(ref.data["wh"], stored[key])
            if key not in (S1, S2, S3):
                self.assertFalse(ref.updates)
                continue
            [(payload, option)] = ref.updates
            self.assertIs(option, versions[key])
            self.assertEqual(set(payload), {"intervals", "intervals_source"})
            self.assertEqual(payload["intervals_source"], "day-split")
            self.assertEqual(math.fsum(iv["wh"] for iv in payload["intervals"]), stored[key])
        self.assertEqual(db.sessions[S3].data["gap_wh"], 17)
        self.assertTrue(all(not ref.updates for ref in db.history.values()))
        code, output = run(db, OCT, "--apply")
        self.assertEqual(code, 0)
        self.assertIn("0 to write", output)
        self.assertTrue(all(len(db.sessions[key].updates) == 1 for key in (S1, S2, S3)))

    def test_orphan_day_does_not_strand_an_unrelated_split_after_partial_apply(self):
        window = "2026-10-19..2026-10-23"
        for first_source in ("day-split", "observed"):
            with self.subTest(first_source=first_source):
                db = Database(OCT)
                db.history = Collection(
                    (day.isoformat(), Reference(day.isoformat(), {"kwh": 0.5}))
                    for day in cli.parse_window(window)
                )
                first = Reference("first", document("2026-10-20T05:00", "2026-10-20T07:00", 1000, None))
                second = Reference("second", document("2026-10-22T05:00", "2026-10-22T07:00", 1000, None))
                db.sessions = Collection(first=first, second=second)
                second.fail_once = True

                code, output = run(db, window, "--apply")
                self.assertEqual(code, 1)
                self.assertIn("2 to write, 1 unreachable", output)
                self.assertIn("1 applied, 1 failed", output)
                self.assertEqual(first.data["intervals_source"], "day-split")
                if first_source == "observed":
                    first.data["intervals_source"] = first_source

                code, output = run(db, window)
                self.assertEqual(code, 0)
                self.assertIn("1 to write, 1 unreachable", output)
                self.assertRegex(output, r"(?m)^first .* settled$")
                code, output = run(db, window, "--apply")
                self.assertEqual(code, 0)
                self.assertIn("1 applied, 0 failed", output)
                self.assertEqual(len(first.updates), 1)
                self.assertEqual([entry["wh"] for entry in second.data["intervals"]], [500, 500])

                code, output = run(db, window)
                self.assertEqual(code, 0)
                self.assertIn("window: repair (meter minus stored: 500.000000 Wh)", output)
                self.assertEqual(output.count("0.000 complete"), 4)
                self.assertRegex(output, r"2026-10-23 +500\.000 +0\.000 +500\.000 unreachable")
                self.assertIn("0 to write, 1 unreachable", output)
                self.assertRegex(output, r"(?m)^second .* settled$")

    def test_retry_after_partial_apply(self):
        keys = (S1, S2, S3)
        expected = Database(OCT)
        self.assertEqual(run(expected, OCT, "--apply")[0], 0)
        for prefix in (1, 2):
            with self.subTest(successful_writes=prefix):
                db = Database(OCT)
                db.sessions[keys[prefix]].fail_once = True
                code, output = run(db, OCT, "--apply")
                self.assertEqual(code, 1)
                self.assertIn(f"{prefix} applied, 1 failed, {2 - prefix} not attempted", output)
                for key in keys[:prefix]:
                    self.assertIn("intervals_source", db.sessions[key].data)
                for key in keys[prefix:]:
                    self.assertNotIn("intervals_source", db.sessions[key].data)
                code, output = run(db)
                self.assertEqual(code, 0)
                self.assertIn("window: repair", output)
                self.assertIn(f"{3 - prefix} to write", output)
                code, output = run(db, OCT, "--apply")
                self.assertEqual(code, 0)
                self.assertIn(f"{3 - prefix} applied, 0 failed", output)
                for key in keys:
                    self.assertEqual(db.sessions[key].data, expected.sessions[key].data)
                self.assertTrue(all(len(db.sessions[key].updates) == 1 for key in keys[:prefix]))
                self.assertIn("0 to write", run(db)[1])

    def test_cas_failure_does_not_overwrite_or_continue(self):
        db = Database(OCT)
        ref = db.sessions[S1]
        get = ref.get

        def concurrent_write():
            snapshot = get()
            ref.data["wh"] = 999
            ref.version = object()
            return snapshot

        ref.get = concurrent_write
        code, output = run(db, OCT, "--apply")
        self.assertEqual(code, 1)
        self.assertIn("last_update_time mismatch; re-run", output)
        self.assertEqual(ref.data["wh"], 999)
        self.assertFalse(db.sessions[S2].updates)
        self.assertFalse(db.sessions[S3].updates)

    def test_refused_windows_never_write(self):
        for verdict in ("open", "no-meter", "too-fresh", "boundary-session"):
            with self.subTest(verdict=verdict):
                db = Database(OCT)
                today = date(2026, 12, 11)
                if verdict == "open":
                    db.sessions[S3].data["open"] = True
                elif verdict == "no-meter":
                    del db.history["2026-10-20"]
                elif verdict == "too-fresh":
                    today = date(2026, 10, 24)
                else:
                    db.sessions[S1].data["started_at"] = db.sessions[S1].data["started_at"].replace(day=18)
                code, output = run(db, OCT, "--apply", today=today)
                self.assertEqual(code, 1)
                self.assertIn(verdict, output)
                self.assertTrue(all(not ref.updates for ref in db.sessions.values()))

    def test_november_artifact_is_not_short(self):
        db = Database(NOV)
        code, output = run(db, NOV, "--apply")
        self.assertEqual(code, 0)
        self.assertIn("window: not-short (meter minus stored: 38.107000 Wh)", output)
        self.assertIn("0 to write", output)
        self.assertTrue(all(not ref.updates for ref in db.sessions.values()))

    def test_bad_zone_refuses_before_credentials(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exit:
            cli.parse_args([OCT, "--tz", "invalid/zone"])
        self.assertEqual(exit.exception.code, 2)
        with patch.dict("os.environ", {"TZ": "GMT"}):
            self.assertEqual(str(cli.resolve_zone(None)), "GMT")
