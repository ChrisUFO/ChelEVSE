"""Production-shaped, read-only fixtures and pure split decisions."""

import math
import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from day_split_repair import build_split, classify_session, parse_window  # noqa: E402

ZONE = ZoneInfo("America/Denver")
OCT = "2026-10-19..2026-10-22"
NOV = "2026-11-19..2026-11-22"
S1, S2, S3 = "1792455533", "1792543109", "1792613313"
FRESH_FROM = date(2026, 12, 8)


def instant(value):
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)


def document(start, end, wh, elapsed, interval_wh=None):
    doc = dict(started_at=instant(start), ended_at=instant(end), wh=wh, elapsed=elapsed)
    if interval_wh is not None:
        doc["intervals"] = [
            dict(started_at=doc["started_at"], ended_at=doc["ended_at"], wh=interval_wh)
        ]
    return doc


def fixture(window=OCT):
    if window == OCT:
        figures = (11.76865841, 7.247711439999996, 12.689240000000005, 3.0475600000000043)
        docs = {
            S1: document("2026-10-20T00:18:53.282942", "2026-10-20T06:31:10.282942", 11461.06461, 22337),
            S2: document("2026-10-21T00:38:29.165891", "2026-10-21T07:00:02.333024", 6841.417, 13351),
            S3: document("2026-10-21T20:08:33.178086", "2026-10-22T07:00:01.400917", 10833.34, 21121, 3134.83),
            "1792698073": document("2026-10-22T19:41:13.544698", "2026-10-22T20:39:39.544698", 1795.504, 3506, 1795.504),
            "1792719618": document("2026-10-23T01:40:18.333686", "2026-10-23T02:19:27.333686", 1204.301, 2349, 1204.301),
        }
    else:
        figures = (10.6431, 22.704, 20.2956, 7.3226)
        docs = {
            "1795135713": document("2026-11-20T00:48:33.247763", "2026-11-20T02:47:28.247763", 3661.096, 7135, 3661.096),
            "1795144391": document("2026-11-20T03:13:11.471459", "2026-11-20T14:16:08.471459", 20397.45, 39777, 20397.45),
            "1795224371": document("2026-11-21T01:26:11.067972", "2026-11-21T13:40:51.530815", 21580.57, 31926),
            "1795275660": document("2026-11-21T15:41:00.253080", "2026-11-21T17:06:26.253080", 2629.644, 5126, 2629.644),
            "1795281665": document("2026-11-21T15:01:53.941859", "2026-11-21T23:06:14.941859", 5335.279, 29061),
            "1795341292": document("2026-11-22T09:54:52.797601", "2026-11-22T18:01:27.797601", 2.7, 29195, 2.62),
            "1795401609": document("2026-11-23T02:40:09.915524", "2026-11-23T06:39:28.915524", 7320.454, 14359, 7320.454),
        }
    days = parse_window(window)
    return days, {day: {"kwh": kwh, "gap_wh": None} for day, kwh in zip(days, figures)}, docs


class DaySplitTests(unittest.TestCase):
    def test_window_format(self):
        self.assertEqual(len(parse_window(OCT)), 4)
        for value in ("2026-10-22..2026-10-19", "20261022..20261023", "2026-10-22", "2026-02-29..2026-03-01"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_window(value)

    def test_october_targets_from_raw_meter_and_endpoints(self):
        days, meters, docs = fixture()
        plan = build_split(days, meters, docs, ZONE, FRESH_FROM)
        self.assertEqual(plan.classification, "repair")
        self.assertEqual(list(plan.writes), [S1, S2, S3])
        targets = {
            S1: (10501.426626, 959.637984),
            S2: (6288.073016, 553.343984),
            S3: (12135.896016, 47.755),
        }
        for key, expected in targets.items():
            row = plan.writes[key]
            first, tail = row.intervals
            self.assertEqual(first["started_at"], docs[key]["started_at"])
            self.assertEqual(first["ended_at"], tail["started_at"])
            self.assertEqual(tail["started_at"], instant(f"{row.days[1]}T06:00:00"))
            self.assertEqual(tail["ended_at"], docs[key]["ended_at"])
            # The live Oct 20 meter is 7247.711440 Wh, not 7247.711 Wh.
            # Also retain the stored microseconds in S1's wall-clock share.
            for entry, wh in zip(row.intervals, expected):
                self.assertAlmostEqual(entry["wh"], wh, delta=0.000441)
            self.assertEqual(math.fsum(entry["wh"] for entry in row.intervals), row.proposed_wh)
            self.assertEqual(row.write_wh, key == S3)
            self.assertLess(max(row.density_w), 1920)
        self.assertEqual(plan.writes[S1].proposed_wh, 11461.06461)
        self.assertEqual(plan.writes[S2].proposed_wh, 6841.417)
        self.assertAlmostEqual(plan.writes[S3].proposed_wh, 12183.651456509, places=8)
        self.assertGreater(plan.writes[S3].proposed_wh * 3600 / docs[S3]["elapsed"], 1920)
        self.assertEqual(plan.days[days[0]].classification, "unreachable")
        self.assertAlmostEqual(plan.days[days[0]].remainder, 1267.231783491, places=8)
        self.assertEqual([plan.days[day].remainder for day in days[1:]], [0.0] * 3)

    def test_ceiling_and_intervals_only_fallback(self):
        days, meters, docs = fixture()
        refused = build_split(days, meters, docs, ZONE, FRESH_FROM, ceiling_w=1200)
        self.assertNotIn(S3, refused.writes)
        self.assertGreater(refused.sessions[S3].density_w[0], 1200)
        self.assertEqual(refused.days[days[2]].classification, "unreachable")
        fallback = build_split(days, meters, docs, ZONE, FRESH_FROM, no_extend=True)
        self.assertTrue(all(not row.write_wh for row in fallback.writes.values()))
        self.assertEqual(fallback.writes[S3].proposed_wh, 10833.34)
        self.assertAlmostEqual(fallback.writes[S3].intervals[1]["wh"], 47.755, places=8)
        self.assertAlmostEqual(fallback.days[days[2]].meter - fallback.days[days[2]].remainder, 11338.929, places=3)
        self.assertEqual(fallback.days[days[3]].remainder, 0)

    def test_no_meter_and_too_fresh(self):
        days, meters, docs = fixture()
        meters[days[0]]["kwh"] = True
        plan = build_split(days, meters, docs, ZONE, days[-1])
        self.assertTrue(plan.blocked)
        self.assertFalse(plan.writes)
        self.assertEqual(plan.days[days[0]].classification, "no-meter")
        self.assertEqual(plan.days[days[-1]].classification, "too-fresh")

    def test_session_refusals(self):
        days, meters, docs = fixture()
        for field, value, verdict in [
            ("open", True, "open"),
            ("started_at", instant("2026-10-18T18:00"), "boundary-session"),
            ("ended_at", None, "unsplittable"),
            ("wh", -1, "changed"),
        ]:
            with self.subTest(field=field):
                altered = {**docs, S1: {**docs[S1], field: value}}
                blocked = build_split(days, meters, altered, ZONE, FRESH_FROM)
                self.assertTrue(blocked.blocked)
                self.assertFalse(blocked.writes)
                self.assertEqual(blocked.sessions[S1].classification, verdict)
        self.assertEqual(
            classify_session(None, {}, {}, ceiling_w=1920, no_extend=False).classification,
            "missing",
        )

    def test_demand_below_stored_never_reduces_wh(self):
        days, meters, docs = fixture()
        docs[S3]["wh"] = 12200
        plan = build_split(days, meters, docs, ZONE, FRESH_FROM)
        self.assertEqual(plan.sessions[S3].classification, "demand-below-stored")
        self.assertNotIn(S3, plan.writes)

    def test_dst_wall_clock_and_zero_share(self):
        days = parse_window("2026-11-01..2026-11-02")
        zone = ZoneInfo("America/Denver")
        doc = document("2026-11-01T06:00", "2026-11-02T08:00", 2600, 26 * 3600)
        meters = {days[0]: {"kwh": 2.5}, days[1]: {"kwh": 1}}
        plan = build_split(days, meters, {"dst": doc}, zone, FRESH_FROM)
        self.assertEqual([it["wh"] for it in plan.writes["dst"].intervals], [2500, 100])
        doc["elapsed"] = 3600
        meters[days[0]]["kwh"] = 3
        meters[days[1]]["kwh"] = 0
        plan = build_split(days, meters, {"dst": doc}, zone, FRESH_FROM)
        self.assertEqual([it["wh"] for it in plan.writes["dst"].intervals], [3000])
