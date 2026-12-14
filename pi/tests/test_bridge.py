"""Unit tests for pi/bridge.py (stdlib unittest; no charger or Firestore)."""

import json
import os
import random
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from secrets import token_hex
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import requests  # noqa: E402

import bridge  # noqa: E402
import status_tracker  # noqa: E402
from transport import MqttPublishError  # noqa: E402
from fakes import (  # noqa: E402
    FakeDB,
    FakeDocument,
    FakeResponse,
    FakeSession,
    _StopAfter,
    _host,
    _status_payload,
)

UTC = timezone.utc


class FirestoreSafeTests(unittest.TestCase):
    def test_uint64_sentinel_becomes_float(self):
        safe = bridge.firestore_safe(
            {"tesla_created_at": 2**64 - 1, "ok": 42, "big_neg": -(2**63) - 1}
        )
        self.assertEqual(safe["tesla_created_at"], float(2**64 - 1))
        self.assertEqual(safe["ok"], 42)
        self.assertEqual(safe["big_neg"], float(-(2**63) - 1))

    def test_non_finite_floats_become_none(self):
        safe = bridge.firestore_safe([float("nan"), float("inf"), float("-inf")])
        self.assertEqual(safe, [None, None, None])

    def test_bools_and_containers_stay_intact(self):
        data = {"enabled": True, "nested": {"list": [1, False]}}
        self.assertEqual(bridge.firestore_safe(data), data)


class RedactConfigTests(unittest.TestCase):
    def test_secret_fields_are_redacted_and_others_kept(self):
        data = {
            "pass": "wifi-psk",
            "ap_pass": "ap",
            "www_password": "admin",
            "mqtt_pass": "mqtt",
            "emoncms_apikey": "key",
            "ocpp_authkey": "ocpp",
            "tesla_access_token": "access",
            "tesla_refresh_token": "refresh",
            "ssid": "home",
            "firmware": "5.1.5",
            "max_current": 48,
        }
        safe = bridge.redact_config(data)
        for key in (
            "pass",
            "ap_pass",
            "www_password",
            "mqtt_pass",
            "emoncms_apikey",
            "ocpp_authkey",
            "tesla_access_token",
            "tesla_refresh_token",
        ):
            self.assertEqual(safe[key], "***")
        self.assertEqual(safe["ssid"], "home")
        self.assertEqual(safe["firmware"], "5.1.5")
        self.assertEqual(safe["max_current"], 48)
        # The charger payload itself is not mutated.
        self.assertEqual(data["pass"], "wifi-psk")


class ParseStatusTests(unittest.TestCase):
    def test_curated_fields_and_absent_sensors(self):
        fields = bridge.parse_status(
            {
                "state": 3,
                "amp": 15400,
                "voltage": 240,
                "power": 3.8,
                "session_energy": 100,
                "total_energy": 37.26,
                "elapsed": 60,
                "temp1": 250,
                "temp2": False,
                "temp3": 0,
                "pilot": 16,
                "vehicle": 1,
            }
        )
        self.assertEqual(fields["state_label"], "charging")
        self.assertEqual(fields["temp1"], 25.0)
        self.assertIsNone(fields["temp2"])
        self.assertIsNone(fields["temp3"])
        # The tile-only average is gone; the per-sensor readings survive for
        # the health observations path only (never persisted).
        self.assertNotIn("temp_c", fields)
        self.assertEqual(fields["amp"], 15.4)
        self.assertEqual(fields["pilot"], 16)
        self.assertEqual(fields["vehicle"], 1)
        self.assertTrue(fields["charger_online"])

    def test_full_status_requires_state_but_mqtt_snapshot_does_not(self):
        with self.assertRaises(bridge._InvalidStatusResponse):
            bridge.parse_status({})
        snapshot = bridge.parse_snapshot({"amp": 1500})
        self.assertEqual(snapshot["amp"], 1.5)
        self.assertNotIn("state", snapshot)

    def test_full_status_requires_an_integer_state_code(self):
        for state in (3.5, 3.0, "3", True, None):
            with self.subTest(state=state):
                with self.assertRaises(bridge._InvalidStatusResponse) as error:
                    bridge.parse_status({"state": state})
                self.assertFalse(error.exception.retryable)
        self.assertEqual(bridge.parse_status({"state": 99})["state_label"], "unknown")

    def test_malformed_status_fields_are_non_retryable(self):
        for key in (
            "power", "amp", "voltage", "pilot", "session_energy", "total_energy",
            "elapsed", "vehicle", "temp1", "total_day", "uptime", "comm_success",
        ):
            for value in ({"value": 3}, [3], "3", True, float("inf")):
                with self.subTest(key=key, value=value):
                    with self.assertRaises(bridge._InvalidStatusResponse) as error:
                        bridge.parse_status(_status_payload(**{key: value}))
                    self.assertFalse(error.exception.retryable)

        for key, value in (
            ("manual_override", [1]), ("rapi_connected", "0"),
            ("evse_connected", {}), ("status", [1]), ("max_current", {}),
            ("gfcicount", [0]), ("claims_version", [3]),
        ):
            with self.subTest(key=key), self.assertRaises(bridge._InvalidStatusResponse):
                bridge.parse_status(_status_payload(**{key: value}))

    def test_state_254_with_manual_override_is_stopped(self):
        # Firmware 8.2.3 realises a user Stop (pause) as 254 + manual_override 1.
        # The override may arrive as a string in the raw reply (the coercion
        # idiom is ``parsing.as_int``).
        for override in (1, "1"):
            with self.subTest(manual_override=override):
                fields = bridge.parse_status(
                    {"state": 254, "manual_override": override}
                )
                self.assertEqual(fields["state_label"], "stopped")
                # The code itself is passed through untouched.
                self.assertEqual(fields["state"], 254)

    def test_state_254_without_override_is_sleeping(self):
        # A genuinely sleeping charger reports the same 254 with no override.
        for override in (0, "0", None, "", "unknown"):
            with self.subTest(manual_override=override):
                fields = bridge.parse_status(
                    {"state": 254, "manual_override": override}
                )
                self.assertEqual(fields["state_label"], "sleeping")

    def test_state_254_with_manual_override_absent_is_sleeping(self):
        fields = bridge.parse_status({"state": 254})
        self.assertEqual(fields["state_label"], "sleeping")

    def test_state_254_snapshot_label_follows_the_merged_override_fact(self):
        # The MQTT partial path (#159): a snapshot is the /status seed merged
        # with one burst, and the override fact in that merge comes from the
        # seed or from the retained override document the source maps onto it
        # (no status topic publishes it). The label follows that merged fact
        # exactly as the HTTP path would derive it -- never a guess.
        for data, label in (
            ({"state": 254, "manual_override": 1}, "stopped"),
            ({"state": 254, "manual_override": 0}, "sleeping"),
            # Unknown override (never seen): honest about what is knowable.
            ({"state": 254}, "sleeping"),
        ):
            with self.subTest(data=data):
                parsed = bridge.parse_snapshot(data)
                self.assertEqual(parsed["state_label"], label)
                # The flag only ever feeds the label; it is not a curated
                # field, so the document keeps no second override source.
                self.assertNotIn("manual_override", parsed)

    def test_other_states_are_unchanged(self):
        # The 254 disambiguation does not touch the plain mapping, even though
        # manual_override would be 1 for a held current.
        for state, label in (
            (1, "ready"),
            (2, "connected"),
            (3, "charging"),
            (255, "disabled"),
        ):
            with self.subTest(state=state):
                fields = bridge.parse_status({"state": state, "manual_override": 1})
                self.assertEqual(fields["state_label"], label)
        self.assertEqual(bridge.parse_status({"state": 4})["state_label"], "unknown")


class ApplyCommandTests(unittest.TestCase):
    def test_pause_posts_disabled_override(self):
        session = FakeSession([FakeResponse(200)])
        self.assertEqual(
            bridge.apply_command(session, _host(), None, {"type": "pause"}),
            {},
        )
        method, url, kwargs = session.calls[0]
        self.assertEqual((method, url), ("post", "http://charger/override"))
        self.assertEqual(kwargs["json"], {"state": "disabled"})

    def test_resume_deletes_override(self):
        session = FakeSession([FakeResponse(200)])
        bridge.apply_command(session, _host(), None, {"type": "resume"})
        self.assertEqual(session.calls[0][0], "delete")
        self.assertEqual(session.calls[0][1], "http://charger/override")

    def test_resume_500_with_no_override_is_treated_as_acked(self):
        session = FakeSession(
            [
                FakeResponse(500, text="Failed to release"),
                FakeResponse(200, {"manual_override": 0}),
            ]
        )
        self.assertEqual(
            bridge.apply_command(session, _host(), None, {"type": "resume"}),
            {},
        )
        self.assertEqual([call[0] for call in session.calls], ["delete", "get"])

    def test_resume_500_with_override_still_fails(self):
        session = FakeSession(
            [
                FakeResponse(500, text="Failed to release"),
                FakeResponse(200, {"manual_override": 1}),
            ]
        )
        with self.assertRaises(bridge.CommandError):
            bridge.apply_command(session, _host(), None, {"type": "resume"})

    def test_resume_500_with_non_object_status_fails_cleanly(self):
        session = FakeSession(
            [FakeResponse(500, text="Failed to release"), FakeResponse(200, [1, 2])]
        )
        with self.assertRaises(bridge.CommandError):
            bridge.apply_command(session, _host(), None, {"type": "resume"})

    def test_set_current_clamps_to_firmware_limits(self):
        # `_command_amps` is a defensive bound on the send path, not the range
        # check the command loop relies on: `_command_outcome` applies
        # `enforce_current_policy` first and rejects anything outside
        # 6..soft (#163), so 1 A and 99 A never reach this clamp through the
        # loop. The assertions therefore pin a predicate reached only by a
        # hand-built `apply_command` call that skips the policy (#168).
        session = FakeSession([FakeResponse(200), FakeResponse(200)])
        bridge.apply_command(
            session, _host(), None, {"type": "set_current", "amps": 99}
        )
        bridge.apply_command(session, _host(), None, {"type": "set_current", "amps": 1})
        self.assertEqual(session.calls[0][2]["json"]["charge_current"], bridge.MAX_AMPS)
        self.assertEqual(session.calls[1][2]["json"]["max_current"], bridge.MIN_AMPS)

    def test_set_current_rejects_missing_amps_without_calling_charger(self):
        session = FakeSession()
        with self.assertRaises(bridge.CommandError):
            bridge.apply_command(session, _host(), None, {"type": "set_current"})
        self.assertEqual(session.calls, [])

    def test_current_policy_caps_at_soft_limit_not_hard_or_pilot(self):
        config = {"max_current_soft": 32, "max_current_hard": 80}
        self.assertEqual(
            bridge.enforce_current_policy({"type": "set_current", "amps": 16}, config)[
                "amps"
            ],
            16,
        )
        for amps in (5, 33, 48, 80):
            with self.subTest(amps=amps), self.assertRaises(bridge.CommandError):
                bridge.enforce_current_policy(
                    {"type": "set_current", "amps": amps}, config
                )

    def test_current_policy_fails_closed_for_unverified_capabilities(self):
        for config in (
            None,
            {},
            {"max_current_soft": 16},
            {"max_current_soft": 5, "max_current_hard": 24},
            {"max_current_soft": 49, "max_current_hard": 80},
            {"max_current_soft": 25, "max_current_hard": 24},
            {"max_current_soft": 16.5, "max_current_hard": 24},
        ):
            with self.subTest(config=config), self.assertRaises(bridge.CommandError):
                bridge.enforce_current_policy(
                    {"type": "set_current", "amps": 16}, config
                )

    def test_current_policy_rejects_non_integer_commands(self):
        config = {"max_current_soft": 16, "max_current_hard": 80}
        for amps in (True, "16", 15.5, None):
            with self.subTest(amps=amps), self.assertRaises(bridge.CommandError):
                bridge.enforce_current_policy(
                    {"type": "set_current", "amps": amps}, config
                )

    def test_command_outcome_verifies_config_before_sending_current(self):
        session = FakeSession(
            [
                FakeResponse(
                    200,
                    {"max_current_soft": 16, "max_current_hard": 80},
                ),
                FakeResponse(200),
            ]
        )
        self.assertEqual(
            bridge._command_outcome(
                session, _host(), None, {"type": "set_current", "amps": 16}, None
            ),
            {"status": "acked", "transport": "http"},
        )
        self.assertEqual(
            [call[1] for call in session.calls],
            ["http://charger/config", "http://charger/override"],
        )

    def test_command_outcome_rejects_above_soft_limit_without_override(self):
        session = FakeSession(
            [
                FakeResponse(
                    200,
                    {"max_current_soft": 16, "max_current_hard": 80},
                )
            ]
        )
        outcome = bridge._command_outcome(
            session, _host(), None, {"type": "set_current", "amps": 24}, None
        )
        self.assertEqual(outcome["status"], "failed")
        self.assertIn("between 6 and 16 A", outcome["error"])
        self.assertEqual([call[1] for call in session.calls], ["http://charger/config"])

    def test_command_outcome_rejects_bad_amps_before_fetching_config(self):
        session = FakeSession()
        outcome = bridge._command_outcome(
            session, _host(), None, {"type": "set_current", "amps": "16"}, None
        )
        self.assertEqual(outcome["status"], "failed")
        self.assertIn("whole number", outcome["error"])
        self.assertEqual(session.calls, [])

    def test_local_credentials_failure_names_no_transport(self):
        for cmd, fallback in (
            ({"type": "pause"}, False),
            ({"type": "pause"}, True),
            ({"type": "rapi", "command": "$GS"}, True),
            ({"type": "set_current", "amps": 16}, False),
        ):
            with self.subTest(cmd=cmd, fallback=fallback):
                session = FakeSession()
                source = mock.Mock(ready=True) if fallback else None
                if source is not None:
                    source.publish.side_effect = MqttPublishError("publish refused")
                    source.rapi_transaction.side_effect = MqttPublishError("publish refused")
                outcome = bridge._command_outcome(
                    bridge.ChargerTransport(session), _host(),
                    ("invalid:user", token_hex(16)), cmd, source,
                )
                self.assertEqual(outcome, {
                    "status": "failed", "error": "check CHARGER_USER and CHARGER_PASS for Basic auth",
                })
                self.assertEqual(session.calls, [])
                if source is not None:
                    attempt = source.publish if cmd["type"] == "pause" else source.rapi_transaction
                    attempt.assert_called_once()

    def test_command_outcome_fails_a_malformed_config_reply(self):
        session = FakeSession([FakeResponse(200, ["not", "an", "object"])])
        outcome = bridge._command_outcome(
            session, _host(), None, {"type": "set_current", "amps": 16}, None
        )
        self.assertEqual(outcome["status"], "failed")
        self.assertIn("config response is not a JSON object", outcome["error"])
        self.assertNotIn("transport", outcome)
        self.assertEqual([call[1] for call in session.calls], ["http://charger/config"])

    def test_rapi_returns_ret_value(self):
        session = FakeSession([FakeResponse(200, {"ret": "OK"})])
        extra = bridge.apply_command(
            session, _host(), None, {"type": "rapi", "command": "$OK"}
        )
        self.assertEqual(extra, {"result": "OK"})
        self.assertEqual(session.calls[0][2]["data"], {"rapi": "$OK", "json": 1})

    def test_rapi_non_json_reply_is_returned_raw(self):
        session = FakeSession([FakeResponse(200, payload=None, text="  $OK  \n")])
        extra = bridge.apply_command(
            session, _host(), None, {"type": "rapi", "command": "$OK"}
        )
        self.assertEqual(extra, {"result": "$OK"})

    def test_rapi_validation_rejects_without_contacting_charger(self):
        for command in ("OK", "$" + "A" * 32, 42, None):
            session = FakeSession()
            with self.assertRaises(bridge.CommandError):
                bridge.apply_command(
                    session,
                    _host(),
                    None,
                    {"type": "rapi", "command": command},
                )
            self.assertEqual(session.calls, [])

    def test_non_2xx_reply_is_a_command_error_with_http_status(self):
        session = FakeSession([FakeResponse(500, payload=None, text="boom")])
        with self.assertRaises(bridge.CommandError) as raised:
            bridge.apply_command(session, _host(), None, {"type": "pause"})
        self.assertIn("HTTP 500", str(raised.exception))
        self.assertIn("boom", str(raised.exception))

    def test_unknown_type_fails(self):
        with self.assertRaises(bridge.CommandError):
            bridge.apply_command(FakeSession(), _host(), None, {"type": "x"})


def rule(rule_id, days, start, end, amps=16):
    return {
        "id": rule_id,
        "days": days,
        "start": start,
        "end": end,
        "amps": amps,
    }


class NormalizeScheduleTests(unittest.TestCase):
    def test_missing_enabled_is_malformed(self):
        self.assertIsNone(bridge.normalize_schedule({"rules": []}))

    def test_non_list_rules_is_malformed(self):
        self.assertIsNone(bridge.normalize_schedule({"enabled": True, "rules": {}}))

    def test_enabled_with_only_unusable_rules_is_malformed(self):
        self.assertIsNone(
            bridge.normalize_schedule(
                {"enabled": True, "rules": [rule("", [0], "10:00", "11:00")]}
            )
        )

    def test_explicit_disable_with_no_rules_is_a_valid_clear(self):
        self.assertEqual(
            bridge.normalize_schedule({"enabled": False, "rules": []}), (False, [])
        )

    def test_explicit_disable_ignores_unusable_rules(self):
        self.assertEqual(
            bridge.normalize_schedule(
                {"enabled": False, "rules": [{"id": "x", "days": "monday"}]}
            ),
            (False, []),
        )

    def test_valid_rules_are_canonical_and_sorted(self):
        enabled, rules = bridge.normalize_schedule(
            {
                "enabled": True,
                "rules": [
                    rule("b", [6, 6], "22:00", "06:00", amps=20),
                    rule("a", [0], "07:00", "09:00"),
                ],
            }
        )
        self.assertTrue(enabled)
        self.assertEqual([item["id"] for item in rules], ["a", "b"])
        self.assertEqual(rules[1]["days"], [6])

    def test_rule_accept_drop_matrix(self):
        valid = rule("a", [0], "10:00", "11:00")
        cases = [
            (valid, True),
            ("not a rule", False),
            (rule("", [0], "10:00", "11:00"), False),
            (rule("a", [], "10:00", "11:00"), False),
            (rule("a", [7], "10:00", "11:00"), False),
            (rule("a", [True], "10:00", "11:00"), False),
            (rule("a", [0], "7:00", "11:00"), False),
            (rule("a", [0], "10:00", "24:00"), False),
            (rule("a", [0], "10:00", "10:00"), False),
            (rule("a", [0], "10:00", "11:00", amps=True), True),
            (rule("a", [0], "10:00", "11:00", amps=float("inf")), True),
        ]
        for raw, accepted in cases:
            with self.subTest(raw=raw):
                self.assertEqual(bridge._normalize_rule(raw) is not None, accepted)

    def test_legacy_current_fields_are_tolerated_but_not_applied(self):
        raw = {
            **rule("a", [0], "10:00", "11:00", amps=48),
            "feature": "current",
            "feature_value": 48,
        }
        self.assertEqual(
            bridge._normalize_rule(raw),
            {"id": "a", "days": [0], "start": "10:00", "end": "11:00"},
        )

    def test_times_must_be_exact_ascii_hh_mm(self):
        malformed = [
            ("22:00\n", "06:00"),
            ("22:00", "06:00\n"),
            ("٢٢:٠٠", "06:00"),
            ("22:00", "٠٦:٠٠"),
            ("1٢:30", "06:00"),
            ("22:00", "10:3٥"),
            ("22:00\n", "06:00\n"),
        ]
        for start, end in malformed:
            with self.subTest(start=start, end=end):
                self.assertIsNone(bridge._normalize_rule(rule("a", [0], start, end)))
        self.assertEqual(
            bridge._normalize_rule(rule("a", [0], "22:00", "06:00"))["start"], "22:00"
        )

    def test_zero_length_rule_is_rejected(self):
        self.assertIsNone(bridge._normalize_rule(rule("a", [0], "10:00", "10:00")))

    def test_overlapping_rules_drop_the_later_one(self):
        enabled, rules = bridge.normalize_schedule(
            {
                "enabled": True,
                "rules": [
                    rule("a", [0], "10:00", "14:00"),
                    rule("b", [0], "12:00", "13:00"),
                ],
            }
        )
        self.assertEqual([item["id"] for item in rules], ["a"])

    def test_touching_windows_are_rejected(self):
        _, rules = bridge.normalize_schedule(
            {
                "enabled": True,
                "rules": [
                    rule("a", [0], "10:00", "12:00"),
                    rule("b", [0], "12:00", "14:00"),
                ],
            }
        )
        self.assertEqual([item["id"] for item in rules], ["a"])

    def test_rules_on_different_days_do_not_overlap(self):
        _, rules = bridge.normalize_schedule(
            {
                "enabled": True,
                "rules": [
                    rule("a", [0], "10:00", "12:00"),
                    rule("b", [1], "10:00", "12:00"),
                ],
            }
        )
        self.assertEqual(len(rules), 2)

    def test_overnight_spill_overlap_is_detected(self):
        # Sunday 22:00-06:00 occupies Monday 00:00-06:00 too.
        _, rules = bridge.normalize_schedule(
            {
                "enabled": True,
                "rules": [
                    rule("a", [6], "22:00", "06:00"),
                    rule("b", [0], "05:00", "07:00"),
                ],
            }
        )
        self.assertEqual([item["id"] for item in rules], ["a"])

    def test_overnight_ending_at_midnight_has_no_zero_segment(self):
        segments = bridge._rule_segments(rule("a", [0], "22:00", "00:00"))
        self.assertEqual(segments, [(0, 22 * 60, 24 * 60)])


class ScheduleEventsTests(unittest.TestCase):
    def test_day_mapping_and_overnight_end_shift(self):
        events, mapping = bridge.schedule_events([rule("a", [6], "22:00", "06:00")])
        self.assertEqual(events[0]["id"], 1)
        self.assertEqual(events[0]["state"], "active")
        self.assertEqual(events[0]["time"], "22:00:00")
        self.assertEqual(events[0]["days"], ["sunday"])
        self.assertEqual(events[1]["id"], 2)
        self.assertEqual(events[1]["state"], "disabled")
        self.assertEqual(events[1]["time"], "06:00:00")
        self.assertEqual(events[1]["days"], ["monday"])
        self.assertEqual(mapping, {1: "a", 2: "a"})

    def test_monday_maps_to_firmware_monday_and_non_wrapping_days_match(self):
        events, _ = bridge.schedule_events([rule("a", [0, 2], "08:00", "09:00")])
        self.assertEqual(events[0]["days"], ["monday", "wednesday"])
        self.assertEqual(events[1]["days"], ["monday", "wednesday"])

    def test_two_rules_get_distinct_deterministic_ids(self):
        events, mapping = bridge.schedule_events(
            [rule("a", [0], "08:00", "09:00"), rule("b", [1], "10:00", "11:00")]
        )
        self.assertEqual([event["id"] for event in events], [1, 2, 3, 4])
        self.assertEqual(mapping, {1: "a", 2: "a", 3: "b", 4: "b"})


class ScheduleStateTests(unittest.TestCase):
    def test_active_window(self):
        state = bridge.schedule_state(
            {
                "current_event": {"id": 1, "state": "active", "duration": 3600},
                "next_event_delay": 60,
            },
            {1: "a"},
        )
        self.assertEqual(state, {"in_window": True, "active_rule_id": "a"})

    def test_future_or_stale_event_is_not_a_window(self):
        state = bridge.schedule_state(
            {
                "current_event": {"id": 1, "state": "active", "duration": 3600},
                "next_event_delay": 4000,
            },
            {1: "a"},
        )
        self.assertEqual(state, {"in_window": False, "active_rule_id": None})

    def test_disabled_current_event_is_not_a_window(self):
        state = bridge.schedule_state(
            {
                "current_event": {"id": 2, "state": "disabled", "duration": 0},
                "next_event_delay": 0,
            },
            {2: "a"},
        )
        self.assertEqual(state, {"in_window": False, "active_rule_id": None})

    def test_missing_or_false_plan(self):
        for plan in ({}, {"current_event": False}, {"next_event_delay": False}, None):
            with self.subTest(plan=plan):
                self.assertEqual(
                    bridge.schedule_state(plan, {1: "a"}),
                    {"in_window": False, "active_rule_id": None},
                )


class HistoryTests(unittest.TestCase):
    """history/<local date>: deltas accumulate in memory, flush as one write.

    The local clock is patched so the document id and the hour bucket are
    deterministic; every case goes through ``record`` for that reason. A
    flush is one masked-merge write per pending day document (issue #94);
    ``drain`` is the shutdown flush, the one trigger available on demand.
    """

    def setUp(self):
        self.db = FakeDB()
        self.tracker = bridge.StatusTracker(self.db)
        self.tracker.seeded = True
        self.boot = 1000.0
        self._last_when = None

    def record(self, total, when=None):
        when = when or datetime(2026, 10, 21, 21, 30, tzinfo=UTC)
        if self._last_when is not None:
            elapsed = (when - self._last_when).total_seconds()
            self.boot += elapsed if elapsed > 0 else 3600.0
        self._last_when = when
        # CLOCK_BOOTTIME and clock_gettime are Linux-only; create=True keeps the
        # same patch valid on a Windows host, where `_interval_clock` takes its
        # monotonic fallback — patched to the same value right here.
        with (
            mock.patch.object(bridge, "_localnow", return_value=when),
            mock.patch.object(
                bridge.time, "clock_gettime", return_value=self.boot, create=True
            ),
            mock.patch.object(bridge.time, "monotonic", return_value=self.boot),
        ):
            self.tracker.record_history(total)

    def drain(self):
        """The shutdown drain: flush whatever is pending, right now."""
        return self.tracker.history.flush("shutdown")

    def history(self):
        return self.db.data.get("history", {})

    def history_writes(self):
        return [write for write in self.db.writes if write[1] == "history"]

    def test_first_observation_is_only_a_baseline(self):
        self.record(100.0)
        self.drain()
        self.assertEqual(self.history(), {})
        self.assertEqual(self.db.writes, [])
        self.assertEqual(self.tracker.total_energy, 100.0)

    def test_delta_accumulates_the_daily_total_and_its_hour_bucket(self):
        self.record(100.0)
        self.record(112.5)
        self.drain()
        (day,) = self.history()
        self.assertEqual(day, "2026-10-21")
        self.assertAlmostEqual(self.history()[day]["kwh"], 12.5)
        self.assertAlmostEqual(self.history()[day]["hours"]["21"], 12.5)
        # One write carries both counters, and the raw payload is the nested
        # shape the SDK transforms: kwh plus hours.<HH>.
        (write,) = self.db.writes
        self.assertEqual(write[:3], ("set", "history", "2026-10-21"))
        payload, merge = write[3], write[4]
        self.assertIsInstance(payload["kwh"], bridge.firestore.Increment)
        self.assertEqual(list(payload["hours"]), ["21"])
        self.assertIsInstance(payload["hours"]["21"], bridge.firestore.Increment)
        # The field-path merge list (not dotted keys with merge=True, not
        # update()) is what keeps sibling hours and every other field alive.
        self.assertEqual(merge, ["kwh", "hours.`21`", "updated_at"])

    def test_hours_stay_separate_and_kwh_carries_their_sum(self):
        self.record(100.0, datetime(2026, 10, 21, 21, 0, tzinfo=UTC))
        self.record(112.5, datetime(2026, 10, 21, 21, 40, tzinfo=UTC))
        self.record(118.0, datetime(2026, 10, 21, 22, 10, tzinfo=UTC))
        (day,) = self.history()
        self.assertAlmostEqual(self.history()[day]["kwh"], 18.0)
        self.assertEqual(sorted(self.history()[day]["hours"]), ["21", "22"])
        self.assertAlmostEqual(self.history()[day]["hours"]["21"], 12.5)
        self.assertAlmostEqual(self.history()[day]["hours"]["22"], 5.5)
        # The hour rollover flushed both buckets in ONE write.
        (write,) = self.history_writes()
        self.assertEqual(write[4], ["kwh", "hours.`21`", "hours.`22`", "updated_at"])
        # Nothing left pending, so a drain writes nothing more.
        self.assertTrue(self.drain())
        self.assertEqual(len(self.history_writes()), 1)

    def test_local_midnight_rolls_to_the_new_day_and_leaves_the_old_one_alone(self):
        self.record(100.0, datetime(2026, 10, 21, 23, 45, 0, tzinfo=UTC))
        self.record(103.0, datetime(2026, 10, 21, 23, 59, 50, tzinfo=UTC))
        self.record(103.05, datetime(2026, 10, 22, 0, 0, 10, tzinfo=UTC))
        self.assertEqual(sorted(self.history()), ["2026-10-21", "2026-10-22"])
        first = self.history()["2026-10-21"]
        self.assertAlmostEqual(first["kwh"], 3.0)
        self.assertEqual(list(first["hours"]), ["23"])
        self.assertAlmostEqual(first["hours"]["23"], 3.0)
        second = self.history()["2026-10-22"]
        self.assertAlmostEqual(second["kwh"], 0.05)
        self.assertEqual(list(second["hours"]), ["00"])
        self.assertAlmostEqual(second["hours"]["00"], 0.05)
        # One write per day document, each carrying only its own day's hours.
        self.assertEqual(
            [(write[2], write[4]) for write in self.history_writes()],
            [
                ("2026-10-21", ["kwh", "hours.`23`", "updated_at"]),
                ("2026-10-22", ["kwh", "hours.`00`", "updated_at"]),
            ],
        )

    def test_failed_write_keeps_the_delta_for_a_later_retry_hour(self):
        self.record(100.0, datetime(2026, 10, 21, 21, 10, tzinfo=UTC))
        self.db.fail_writes = True
        self.record(110.0, datetime(2026, 10, 21, 21, 55, tzinfo=UTC))
        self.record(115.0, datetime(2026, 10, 21, 22, 15, tzinfo=UTC))
        # Both flush attempts failed (the drain and the 22:15 rollover), so
        # the accumulator kept everything; the baseline advanced on
        # observation and the energy lives in the pending buckets.
        self.assertFalse(self.drain())
        self.assertEqual(self.tracker.total_energy, 115.0)
        self.assertEqual(self.history(), {})
        self.db.fail_writes = False
        self.record(116.0, datetime(2026, 10, 21, 22, 20, tzinfo=UTC))
        # The retry lands every observed delta in its observed hour, in one
        # write, exactly as a shutdown drain would.
        self.assertTrue(self.drain())
        (day,) = self.history()
        self.assertEqual(day, "2026-10-21")
        self.assertAlmostEqual(self.history()[day]["kwh"], 16.0)
        self.assertEqual(sorted(self.history()[day]["hours"]), ["21", "22"])
        self.assertAlmostEqual(self.history()[day]["hours"]["21"], 10.0)
        self.assertAlmostEqual(self.history()[day]["hours"]["22"], 6.0)
        self.assertEqual(self.tracker.total_energy, 116.0)
        self.assertEqual(
            self.db.writes[-1][4],
            ["kwh", "hours.`21`", "hours.`22`", "updated_at"],
        )

    def test_meter_reset_writes_neither_counter_and_rebaselines(self):
        self.record(100.0)
        self.record(90.0)
        self.drain()
        self.assertEqual(self.history(), {})
        self.assertEqual(self.db.writes, [])
        self.assertEqual(self.tracker.total_energy, 90.0)
        self.record(95.0)
        self.drain()
        (day,) = self.history()
        self.assertAlmostEqual(self.history()[day]["kwh"], 5.0)
        self.assertEqual(list(self.history()[day]["hours"]), ["21"])
        self.assertAlmostEqual(self.history()[day]["hours"]["21"], 5.0)

    def test_existing_document_without_hours_gains_a_bucket_and_keeps_its_fields(self):
        self.db.data["history"] = {
            "2026-10-21": {
                "kwh": 40.0,
                "updated_at": "2026-10-20T23:00:00Z",
                "source": "manual-backfill",
            }
        }
        self.record(100.0)
        self.record(110.0)
        self.drain()
        doc = self.history()["2026-10-21"]
        self.assertAlmostEqual(doc["kwh"], 50.0)
        self.assertAlmostEqual(doc["hours"]["21"], 10.0)
        # Fields outside the mask survive the merge untouched.
        self.assertEqual(doc["source"], "manual-backfill")
        self.assertIs(doc["updated_at"], bridge.firestore.SERVER_TIMESTAMP)

    def test_unchanged_tick_performs_no_write(self):
        self.record(100.0)
        self.record(100.0)
        self.record(100.0)
        self.drain()
        self.assertEqual(self.history(), {})
        self.assertEqual(self.db.writes, [])

    def test_unseeded_history_waits_for_the_stored_baseline(self):
        self.tracker.seeded = False
        self.record(100.0)
        self.record(110.0)
        self.drain()
        self.assertEqual(self.history(), {})
        self.db.data["status"] = {"current": {"total_energy": 90.0, "state": 1}}
        self.assertTrue(self.tracker.seed())
        self.record(120.0)
        self.drain()
        (day,) = self.history()
        # 120 - 90, i.e. everything since the last stored reading.
        self.assertAlmostEqual(self.history()[day]["kwh"], 30.0)
        self.assertAlmostEqual(self.history()[day]["hours"]["21"], 30.0)


class SeedTests(unittest.TestCase):
    def test_failed_seed_is_retryable(self):
        db = FakeDB()
        tracker = bridge.StatusTracker(db)
        db.fail_reads = True
        self.assertFalse(tracker.seed())
        self.assertFalse(tracker.seeded)
        db.fail_reads = False
        db.data["status"] = {"current": {"total_energy": 50.0, "state": 1}}
        self.assertTrue(tracker.seed())
        self.assertTrue(tracker.seeded)
        self.assertEqual(tracker.total_energy, 50.0)

    def test_retry_seed_keeps_live_state_and_only_restores_the_baseline(self):
        db = FakeDB()
        tracker = bridge.StatusTracker(db)
        tracker.has_state = True
        tracker.state = 3
        tracker.previous_state = 3
        tracker.charger_online = True
        db.data["status"] = {"current": {"total_energy": 42.0, "state": 1}}
        self.assertTrue(tracker.seed())
        self.assertEqual(tracker.previous_state, 3)
        self.assertEqual(tracker.state, 3)
        self.assertTrue(tracker.charger_online)
        self.assertEqual(tracker.total_energy, 42.0)


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.db = FakeDB()
        self.tracker = bridge.StatusTracker(self.db)
        self.start = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)

    def finalize(self, when, energy, elapsed, vehicle):
        self.tracker.last_charging_energy = energy
        self.tracker.last_charging_elapsed = elapsed
        with mock.patch.object(bridge, "_utcnow", return_value=when):
            self.tracker._finalize_session(
                {"vehicle": vehicle, "session_energy": energy, "elapsed": elapsed}
            )

    def sessions(self):
        return self.db.data.get("sessions", {})

    def test_fresh_session_uses_a_deterministic_id(self):
        self.finalize(self.start + timedelta(hours=1), 6000, 3600, vehicle=0)
        expected = str(int((self.start).timestamp()))
        self.assertEqual(list(self.sessions()), [expected])
        record = self.sessions()[expected]
        self.assertEqual(record["wh"], 6000.0)
        self.assertEqual(record["elapsed"], 3600)

    def test_pause_resume_merges_into_one_cumulative_record(self):
        first = self.start + timedelta(hours=1)
        self.finalize(first, 6000, 3600, vehicle=1)
        second = first + timedelta(hours=2)
        self.finalize(second, 12000, 7200, vehicle=1)
        self.assertEqual(len(self.sessions()), 1)
        (record,) = self.sessions().values()
        self.assertEqual(record["wh"], 12000.0)
        self.assertEqual(record["elapsed"], 7200)
        self.assertEqual(record["started_at"], self.start)
        self.assertEqual(record["ended_at"], second)

    def test_scheduled_stop_across_a_gap_merges_while_plugged_in(self):
        first = self.start + timedelta(hours=1)
        self.finalize(first, 6000, 3600, vehicle=1)
        # Overnight idle gap, still plugged in: counters are cumulative.
        self.finalize(first + timedelta(hours=10), 12000, 7200, vehicle=1)
        self.assertEqual(len(self.sessions()), 1)
        (record,) = self.sessions().values()
        self.assertEqual(record["wh"], 12000.0)

    def test_unplugged_second_session_is_recorded_separately(self):
        first = self.start + timedelta(hours=1)
        self.finalize(first, 6000, 3600, vehicle=0)
        second = first + timedelta(hours=3)
        self.finalize(second, 3000, 1800, vehicle=0)
        self.assertEqual(len(self.sessions()), 2)
        self.assertEqual(
            sorted(record["wh"] for record in self.sessions().values()),
            [3000.0, 6000.0],
        )

    def test_no_negative_or_zero_wh_record(self):
        self.finalize(self.start + timedelta(hours=1), 0, 0, vehicle=0)
        self.assertEqual(self.sessions(), {})
        self.assertFalse(self.tracker.pending_sessions)

    def test_an_accumulated_total_survives_a_zeroed_end_tick(self):
        # Firmware zeroes session_energy on the end tick; after an in-block
        # reset (#195) the per-tick accumulation is the figure to write even
        # though no cumulative remains -- without it the whole plug-in's
        # pre-reset energy would vanish with the zeroed counter.
        self.tracker.session_wh = 8800.0
        self.tracker.session_wh_reset_seen = True
        self.finalize(self.start + timedelta(hours=1), None, 3600, vehicle=0)
        (record,) = self.sessions().values()
        self.assertEqual(record["wh"], 8800.0)
        self.assertEqual(record["elapsed"], 3600)

    def test_failed_session_write_is_retried_next_tick(self):
        self.db.fail_writes = True
        self.finalize(self.start + timedelta(hours=1), 6000, 3600, vehicle=0)
        self.assertEqual(self.sessions(), {})
        self.assertTrue(self.tracker.pending_sessions)
        self.db.fail_writes = False
        self.tracker._flush_pending_session()
        self.assertEqual(len(self.sessions()), 1)
        self.assertFalse(self.tracker.pending_sessions)

    def test_malformed_prior_session_falls_back_to_a_fresh_record(self):
        self.db.data["sessions"] = {
            "old": {"started_at": "not-a-date", "ended_at": "not-a-date", "wh": "x"}
        }
        self.finalize(self.start + timedelta(hours=1), 6000, 3600, vehicle=1)
        fresh = str(int(self.start.timestamp()))
        self.assertEqual(set(self.sessions()), {"old", fresh})
        self.assertEqual(self.sessions()[fresh]["wh"], 6000.0)
        self.assertEqual(self.sessions()[fresh]["elapsed"], 3600)

    def test_unusable_prior_timestamps_fall_back_to_a_fresh_record(self):
        self.db.data["sessions"] = {
            "old": {
                "started_at": "2026-01-01 00:00:00",
                "ended_at": "2026-01-01 00:00:00",
                "wh": 1.0,
                "elapsed": 0,
            }
        }
        self.finalize(self.start + timedelta(hours=1), 6000, 3600, vehicle=1)
        fresh = str(int(self.start.timestamp()))
        self.assertEqual(set(self.sessions()), {"old", fresh})
        self.assertEqual(self.sessions()[fresh]["started_at"], self.start)
        self.assertEqual(self.sessions()[fresh]["wh"], 6000.0)
        self.assertEqual(self.sessions()[fresh]["elapsed"], 3600)


class IntervalTests(unittest.TestCase):
    """Charging intervals: one per contiguous charging block, energy per block.

    Every tick goes through ``observe`` with ``_utcnow`` patched, so an interval
    opens and closes on the state edge the way the status loop drives it.
    """

    def setUp(self):
        self.db = FakeDB()
        self.tracker = bridge.StatusTracker(self.db)
        self.now = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
        self.mono = 1000.0
        self.boot = 5000.0

    def tick(
        self,
        state,
        energy,
        elapsed,
        vehicle=1,
        step=timedelta(minutes=20),
        tracker=None,
        mono_step=None,
        boot_step=None,
    ):
        """One status tick ``step`` later; returns that instant.

        Both clocks move with the step: ``_utcnow`` stamps the interval bounds
        and the interval clock (``CLOCK_BOOTTIME`` here) measures the gap the
        step allowance is derived from. ``mono_step`` advances the plain
        monotonic clock by something else, to reproduce a suspend — where
        monotonic stops but boottime keeps counting. ``boot_step`` does the same
        for the interval clock, so a test can invert the wall clock while
        boottime still advances (a clock step) or hold boottime still (no
        measured span at all). A 20 min default keeps a 2–3 kWh step at ~7 kW,
        i.e. a plausible charger.
        """
        self.now += step
        self.mono += (mono_step if mono_step is not None else step).total_seconds()
        self.boot += (boot_step if boot_step is not None else step).total_seconds()
        with (
            mock.patch.object(bridge, "_utcnow", return_value=self.now),
            mock.patch.object(bridge.time, "monotonic", return_value=self.mono),
            mock.patch.object(
                bridge.time, "clock_gettime", return_value=self.boot, create=True
            ),
        ):
            (tracker or self.tracker).observe(
                {
                    "state": state,
                    "session_energy": energy,
                    "elapsed": elapsed,
                    "vehicle": vehicle,
                }
            )
        return self.now

    def sessions(self):
        return self.db.data.get("sessions", {})

    def test_an_uninterrupted_session_is_one_interval_equal_to_wh(self):
        started = self.tick(3, 0, 0)
        self.tick(3, 3000, 1200)
        self.tick(3, 6000, 2400)
        ended = self.tick(1, 6000, 3600)
        (record,) = self.sessions().values()
        # Aggregates are untouched: the charger's own counters and plug-in span.
        self.assertEqual(record["wh"], 6000.0)
        # elapsed is the last charging tick's timer, as before intervals existed.
        self.assertEqual(record["elapsed"], 2400)
        self.assertEqual(record["started_at"], ended - timedelta(seconds=2400))
        self.assertEqual(record["ended_at"], ended)
        (interval,) = record["intervals"]
        self.assertEqual(interval["started_at"], started)
        self.assertEqual(interval["ended_at"], ended)
        self.assertAlmostEqual(interval["wh"], record["wh"])

    def test_a_pause_and_resume_records_two_intervals_that_sum_to_wh(self):
        block1 = self.tick(3, 0, 0)
        self.tick(3, 2000, 1200)
        paused = self.tick(1, 2000, 2400)
        block2 = self.tick(3, 5000, 3600)
        self.tick(3, 7000, 4800)
        stopped = self.tick(1, 7000, 6000)

        self.assertEqual(len(self.sessions()), 1)
        (record,) = self.sessions().values()
        self.assertEqual(record["wh"], 7000.0)
        self.assertEqual(record["elapsed"], 4800)
        first, second = record["intervals"]
        # The pause closed the first interval; the resume opened a second one
        # and its energy is measured from where the counters stood at the pause.
        self.assertEqual((first["started_at"], first["ended_at"]), (block1, paused))
        self.assertEqual((second["started_at"], second["ended_at"]), (block2, stopped))
        self.assertAlmostEqual(first["wh"], 2000.0)
        self.assertAlmostEqual(second["wh"], 5000.0)
        self.assertAlmostEqual(first["wh"] + second["wh"], record["wh"])
        # The merged write keeps the pre-pause document id.
        self.assertEqual(
            list(self.sessions()), [str(int(record["started_at"].timestamp()))]
        )

    def test_a_restart_mid_charge_keeps_one_interval_and_fabricates_nothing(self):
        self.db.data["status"] = {
            "current": {
                "state": 3,
                "session_energy": 4000,
                "elapsed": 2400,
                "total_energy": 20.0,
            }
        }
        # A new process: the tracker seeds from status/current and must not fold
        # the 4 kWh it never measured into the interval it opens now.
        tracker = bridge.StatusTracker(self.db)
        self.assertTrue(tracker.seed())
        self.tick(3, 4000, 2700, tracker=tracker)
        self.tick(3, 6000, 3900, tracker=tracker)
        self.tick(1, 6000, 5100, tracker=tracker)

        (record,) = self.sessions().values()
        self.assertEqual(record["wh"], 6000.0)
        (interval,) = record["intervals"]
        self.assertAlmostEqual(interval["wh"], 2000.0)
        for entry in record["intervals"]:
            self.assertGreater(entry["wh"], 0)
            self.assertGreater(entry["ended_at"], entry["started_at"])

    def test_a_counter_reset_is_dropped_instead_of_written_as_negative(self):
        self.tick(3, 1000, 600)
        self.tick(3, 3000, 1800)
        self.tick(3, 100, 3000)  # firmware reset mid-session
        self.tick(3, 900, 4200)
        self.tick(1, 900, 5400)
        (record,) = self.sessions().values()
        (interval,) = record["intervals"]
        self.assertGreater(interval["wh"], 0)
        # 3000-1000 growth, then nothing for the reset tick, then 800 from the
        # reset baseline. The first tick only supplies the baseline.
        self.assertAlmostEqual(interval["wh"], 2800.0)

    def test_an_in_block_counter_reset_accumulates_every_epoch_into_wh(self):
        # The 15-19 Nov 2026 live shape (#195): the charger's session counter
        # reset mid-block while charging continued, so its final cumulative is
        # the last epoch's alone -- the record that read 15.96 kWh beside
        # intervals summing 48. wh must carry every epoch's observed energy:
        # the same per-tick deltas the interval list holds.
        self.tick(3, 0, 0)
        self.tick(3, 8000, 5000)
        self.tick(3, 15960, 10000)  # epoch 1 ends where the live record did
        self.tick(3, 300, 10100)  # counter reset mid-block; charging on
        self.tick(3, 8300, 15000)  # epoch 2 growth
        self.tick(3, 16200, 20000)  # epoch 2 passes epoch 1's cumulative
        self.tick(1, 16200, 20000)
        (record,) = self.sessions().values()
        # Every observed step: 8000 + 7960 + nothing for the reset + 8000 +
        # 7900 -- not the 16200 Wh the counter ended at.
        expected = 8000.0 + 7960.0 + 8000.0 + 7900.0
        self.assertAlmostEqual(record["wh"], expected)
        (interval,) = record["intervals"]
        self.assertAlmostEqual(interval["wh"], expected)
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in record["intervals"]), record["wh"]
        )

    def test_post_reset_blocks_merge_into_one_energy_complete_record(self):
        # The rest of the live shape: after an in-block reset the plug-in
        # continues (a pause, then another block on the same counter), and
        # each block's record carries the plug-in-wide accumulation -- so the
        # merge folds them into one document whose wh still reconciles with
        # the whole interval list.
        self.tick(3, 0, 0)
        self.tick(3, 5000, 3000)
        self.tick(3, 200, 3300)  # in-block reset
        self.tick(3, 1500, 4000)  # epoch 2 grows
        self.tick(1, 1500, 4000)  # pause, still plugged in
        self.tick(3, 1500, 4100)  # block 2 baseline (counter unchanged)
        self.tick(3, 4000, 6000)
        self.tick(1, 4000, 6000)  # unplug ends the plug-in
        self.assertEqual(len(self.sessions()), 1)
        (record,) = self.sessions().values()
        # 5000 before the reset + 1300 after it + 2500 in block 2. max, not a
        # sum: the later record's wh already contains the earlier's.
        self.assertAlmostEqual(record["wh"], 8800.0)
        first, second = record["intervals"]
        self.assertAlmostEqual(first["wh"], 6300.0)
        self.assertAlmostEqual(second["wh"], 2500.0)
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in record["intervals"]), record["wh"]
        )

    def test_a_reset_between_blocks_while_plugged_in_converges_wh_with_the_intervals(
        self,
    ):
        # The 21 Nov 2026 live shape (#212): session 1795224371 charged
        # 828.36 Wh, the charger's session counter reset to zero while the
        # vehicle stayed plugged in, and the second block drew 16368.62 Wh
        # from the cleared counter. The old policy shed the first epoch from
        # the accumulated wh, so the merged record read 16368.62 beside
        # intervals summing 17197 and the web's reconciliation band
        # (max(250 Wh, 2%)) rejected the list. While the plug-in persists,
        # the accumulator rebaselines at the reset and keeps every epoch, so
        # wh converges with the interval list.
        started = self.tick(3, 0, 0)
        self.tick(3, 828.36, 1200)  # epoch 1 draws its energy
        self.tick(1, 828.36, 1200)  # charging stops; the vehicle stays plugged in
        self.tick(3, 0, 0, step=timedelta(minutes=33))  # the counter reset to zero
        self.tick(3, 5456.21, 1200)
        self.tick(3, 10912.41, 2400)
        self.tick(3, 16368.62, 3600)  # epoch 2 ends where the live record did
        self.tick(1, 16368.62, 3600, vehicle=0)  # the unplug closes the plug-in
        self.assertEqual(len(self.sessions()), 1)
        (record,) = self.sessions().values()
        expected = 828.36 + 16368.62
        self.assertAlmostEqual(record["wh"], expected)
        first, second = record["intervals"]
        self.assertAlmostEqual(first["wh"], 828.36)
        self.assertAlmostEqual(second["wh"], 16368.62)
        total = sum(entry["wh"] for entry in record["intervals"])
        # The convergence the web's sessionIntervalsValid band asks for --
        # here exactly, not just within max(250 Wh, 2%).
        self.assertAlmostEqual(total, record["wh"])
        self.assertLessEqual(abs(total - record["wh"]), max(250.0, 0.02 * record["wh"]))
        # The reset also restarted the charger's elapsed timer, so the record
        # spans back to the plug-in's observed first charging tick: it merges
        # with the pre-reset block's record (one document) instead of
        # double-counting that energy beside it.
        self.assertEqual(record["started_at"], started)

    def test_a_boundary_counter_drop_after_a_disconnect_restarts_the_cumulative_path(
        self,
    ):
        # A drop between blocks is a new plug-in only once a disconnect was
        # observed in between (#195's replug rule; #212 narrows it to that
        # case): the accumulation restarts there and wh stays exactly the
        # charger's cumulative -- the pre-#195 write, whatever the plug-in
        # before the drop recorded.
        self.tick(3, 0, 0)
        self.tick(3, 4000, 2400)
        self.tick(1, 4000, 2400, vehicle=0)  # unplug: the vehicle was seen gone
        # A real unplug stays gone: the accounting boundary is taken on the
        # second consecutive absent tick (#240).
        self.tick(1, 4000, 2400, vehicle=0, step=timedelta(seconds=60))
        # Two idle hours before the counter shows up lower: the drop is
        # silent (no interval is open), and the shrunken counters do not
        # merge -- a shrink is a new session to the merge predicate.
        self.tick(3, 100, 2500, step=timedelta(hours=2))
        self.tick(3, 2100, 3600)
        self.tick(1, 2100, 3600, vehicle=0)
        self.assertEqual(len(self.sessions()), 2)
        latest = max(self.sessions().values(), key=lambda item: item["ended_at"])
        self.assertEqual(latest["wh"], 2100.0)
        (interval,) = latest["intervals"]
        # The 100 Wh the reset landed on was never observed growing, so only
        # the post-baseline 2000 Wh is in the interval -- the same one-poll
        # baseline caveat every first reading has.
        self.assertAlmostEqual(interval["wh"], 2000.0)

    def test_a_zero_baseline_plug_in_does_not_inherit_the_dead_accumulator(self):
        # The boundary the step < 0 restart cannot see (#195): an in-block
        # reset lands session_energy exactly on 0 as the plug-in's last
        # charging reading, the vehicle unplugs, and the next plug-in starts
        # at the cleared 0 -- a step of 0 against the stale baseline, not a
        # drop. The disconnect is observed, so the dead plug-in's
        # accumulation must not leak into the new plug-in's wh: without the
        # restart the repro's second plug-in records 8000 for the 3000
        # actually drawn.
        self.tick(3, 0, 0)
        self.tick(3, 5000, 3000)
        self.tick(3, 0, 3600)  # reset lands on 0; charging never resumes
        self.tick(
            1, 0, 3600, vehicle=0
        )  # unplug ends the plug-in on the zeroed counter
        self.tick(1, 0, 3600, vehicle=0, step=timedelta(seconds=60))  # still gone
        self.tick(3, 0, 0)  # the next plug-in opens at its cleared counter
        self.tick(3, 3000, 1800)
        self.tick(1, 3000, 1800, vehicle=0)
        self.assertEqual(len(self.sessions()), 2)
        first, second = sorted(
            self.sessions().values(), key=lambda record: record["ended_at"]
        )
        self.assertAlmostEqual(first["wh"], 5000.0)
        self.assertAlmostEqual(second["wh"], 3000.0)
        # Both records reconcile with their own interval lists, so the web's
        # guard prices the intervals instead of the fallback.
        for record in (first, second):
            self.assertAlmostEqual(
                sum(entry["wh"] for entry in record["intervals"]), record["wh"]
            )

    def test_a_zero_baseline_same_plug_in_resume_converges_wh_with_the_intervals(self):
        # The corner #195 could only bound: a reset that lands exactly on 0
        # and stops the charge, with the same plug-in resuming at the
        # cleared 0, is told from a new plug-in by the disconnect that was
        # never observed (#212) -- the resume keeps the accumulation. The
        # merge folds the resumed block back into the pre-reset record, and
        # wh equals the whole interval list, so the web's reconciliation
        # band prices the intervals instead of the pro-rated aggregate.
        self.tick(3, 0, 0)
        self.tick(3, 5000, 3000)
        self.tick(3, 0, 3600)  # reset lands exactly on 0; charging stops
        self.tick(1, 0, 3600)  # still plugged in; block 1 finalizes at 5000
        self.tick(3, 0, 0, step=timedelta(seconds=10))  # same plug-in resumes
        self.tick(3, 3000, 1800, step=timedelta(minutes=30))
        self.tick(1, 3000, 1800, step=timedelta(seconds=10))
        self.assertEqual(len(self.sessions()), 1)
        (record,) = self.sessions().values()
        # The accumulation kept the pre-reset epoch across the resume, so the
        # merged wh is the plug-in's actual 8000 -- not the 5000 the #195
        # policy left in the aggregate.
        self.assertAlmostEqual(record["wh"], 8000.0)
        first, second = record["intervals"]
        self.assertAlmostEqual(first["wh"], 5000.0)
        self.assertAlmostEqual(second["wh"], 3000.0)
        # The merged list holds every epoch and wh holds every epoch: the
        # sum reconciles exactly, inside the web's max(250 Wh, 2%) band.
        total = sum(entry["wh"] for entry in record["intervals"])
        self.assertAlmostEqual(total, 8000.0)
        self.assertAlmostEqual(total, record["wh"])
        self.assertLessEqual(abs(total - record["wh"]), max(250.0, 0.02 * record["wh"]))

    def test_a_replug_on_an_uncleared_counter_records_only_its_own_growth(self):
        # The issue's own shape (#229): the charger did not clear
        # session_energy across an observed replug, so the new plug-in's first
        # reading (11145 Wh) still holds the previous session's 11143.5. The
        # bridge saw the vehicle gone in between, so the replug is a new
        # plug-in whose record owns only what it drew -- the cumulative would
        # put the previous session's energy into a second document.
        self.tick(3, 0, 0)
        self.tick(3, 11143.5, 3600, step=timedelta(hours=1))
        self.tick(1, 11143.5, 3600, vehicle=0)  # unplug: the vehicle was seen gone
        self.tick(1, 11143.5, 3600, vehicle=0, step=timedelta(seconds=60))  # still gone
        self.tick(3, 11145, 0, step=timedelta(minutes=10))  # replug, counter carried
        self.tick(3, 11390.1, 3000)
        self.tick(1, 11390.1, 3000, vehicle=0)
        self.assertEqual(len(self.sessions()), 2)
        first, second = sorted(
            self.sessions().values(), key=lambda record: record["ended_at"]
        )
        # The previous session's document is untouched.
        self.assertAlmostEqual(first["wh"], 11143.5)
        # 1.5 Wh observed at the boundary tick, then the 245.1 after it.
        self.assertAlmostEqual(second["wh"], 246.6)
        (interval,) = second["intervals"]
        self.assertAlmostEqual(interval["wh"], 246.6)
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in second["intervals"]), second["wh"]
        )

    def test_one_spurious_vehicle_gone_tick_does_not_split_a_plug_in(self):
        # The issue's own measurement (#240): one non-charging tick that
        # reports the vehicle absent while the car is still plugged in -- a
        # charger restarting its pilot, or one bad reading -- is not a plug-in
        # boundary. The pause closes the block (6000 Wh), the resume's carried
        # timer reaches back before that close, and the real unplug closes one
        # record: the pre-#239 shape, max(wh) 9000, both intervals, the
        # plug-in's own start.
        started = self.tick(3, 0, 0)
        self.tick(3, 3000, 1200)
        self.tick(3, 6000, 2400)
        self.tick(1, 6000, 2400, step=timedelta(seconds=60))  # pause, plugged in
        (block,) = self.sessions().values()
        plug_in_start = block["started_at"]
        # ONE absent tick, then charging again: the boundary must not be taken.
        self.tick(1, 6000, 2400, vehicle=0, step=timedelta(seconds=60))
        # The resume: the charger's timer carried from the plug-in's own start
        # (61 min), so the block's implied start reaches back before the pause
        # closed the previous record.
        self.tick(3, 6500, 3660, step=timedelta(minutes=20))
        self.tick(3, 9000, 4860)
        ended = self.tick(1, 9000, 4860)  # the real unplug
        self.assertEqual(len(self.sessions()), 1)
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 9000.0)
        first, second = record["intervals"]
        self.assertAlmostEqual(first["wh"], 6000.0)
        self.assertAlmostEqual(second["wh"], 3000.0)
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in record["intervals"]), record["wh"]
        )
        # The plug-in's own start, never the resume's timer origin.
        self.assertEqual(record["started_at"], plug_in_start)
        self.assertEqual(record["ended_at"], ended)

    def test_a_restarted_charger_timer_does_not_split_a_plug_in_the_bridge_saw_continue(
        self,
    ):
        # The 24 Nov 2026 shape (#229), with the journal's own numbers: the
        # vehicle stayed plugged in, the counter carried the session's small
        # positive creep across the pause (11143.5 -> 11145, +1.5 Wh), the
        # charger restarted and its elapsed timer with it, and the top-up
        # closed on a smaller timer than the block before. No tick reported the
        # vehicle gone, so the bridge watched one plug-in continue and the
        # 1.5 Wh boundary step is far inside one observation window: one
        # session, max(wh), both intervals summing to it, started_at the
        # plug-in's own start rather than the restarted timer's.
        started = self.tick(3, 0, 0)
        self.tick(3, 11143.5, 7200, step=timedelta(hours=2))
        pause = self.tick(1, 11143.5, 7200)  # pause, vehicle still plugged in
        # The charger restarted: the counter keeps the creep, the timer restarts.
        self.tick(3, 11145, 0, step=timedelta(minutes=30))
        self.tick(3, 11390.1, 600)
        self.tick(1, 11390.1, 900)
        self.assertEqual(len(self.sessions()), 1)
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 11390.1)
        first, second = record["intervals"]
        self.assertEqual(first["started_at"], started)
        self.assertAlmostEqual(first["wh"], 11143.5)
        self.assertAlmostEqual(second["wh"], 246.6)
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in record["intervals"]), record["wh"]
        )
        # The merged record keeps the plug-in's own start -- the first block's
        # timer origin, the one the plug-in event really began at -- not the
        # top-up's restarted-timer origin, which reaches back only 900 s.
        self.assertEqual(record["started_at"], pause - timedelta(seconds=7200))

    def test_a_blip_sized_boundary_step_does_not_split_a_continued_plug_in(self):
        # A wider creep across the pause -- 120 Wh, still far inside the
        # window -- with the timer restarted, stays one plug-in too: the rule
        # is the observation window, not a flat counter.
        self.tick(3, 0, 0)
        self.tick(3, 6000, 7200, step=timedelta(hours=2))
        self.tick(1, 6000, 7200)  # pause, vehicle still plugged in
        self.tick(3, 6120, 0, step=timedelta(minutes=30))  # timer restarted
        self.tick(3, 6500, 600)
        self.tick(1, 6500, 900)
        self.assertEqual(len(self.sessions()), 1)
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 6500.0)
        first, second = record["intervals"]
        self.assertAlmostEqual(first["wh"], 6000.0)
        self.assertAlmostEqual(second["wh"], 500.0)
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in record["intervals"]), record["wh"]
        )

    def test_a_large_boundary_step_still_merges_on_a_continuous_timer(self):
        # A boundary step beyond one observation window is exactly the shape a
        # replug the bridge missed takes, so it never earns the vouching: the
        # pre-fix continuation test still decides. With the charger's timer
        # still running and the vehicle plugged in, that test merges.
        self.tick(3, 0, 0)
        self.tick(3, 6000, 7200, step=timedelta(hours=2))
        self.tick(1, 6000, 7200)  # pause, vehicle still plugged in
        self.tick(3, 9000, 7800, step=timedelta(minutes=30))
        self.tick(3, 9500, 8400)
        self.tick(1, 9500, 8700)
        self.assertEqual(len(self.sessions()), 1)
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 9500.0)

    def test_a_large_boundary_step_without_provenance_stays_split(self):
        # A large step with the timer restarted, on a previous document with
        # no ``counter_close_wh`` (#245): only the pre-fix test applies, it
        # needs a grown `elapsed`, and so the two blocks stay two records -- the
        # documented limit of an unwitnessed replug for a legacy record, kept
        # rather than guessed at. With provenance the raw delta makes it one
        # exact record (``test_a_large_boundary_step_with_provenance_is_one_exact_record``);
        # this is the #229 supersession's other half.
        self.tick(3, 0, 0)
        self.tick(3, 6000, 7200, step=timedelta(hours=2))
        self.tick(1, 6000, 7200)  # pause, vehicle still plugged in
        (first,) = self.sessions().values()
        first.pop("counter_close_wh")  # a document written before PR-1
        # 1000 Wh exceeds the fixed 120 s allowance (~883 Wh), but fits
        # a 240 s allowance if polling were allowed to widen the window.
        self.tick(3, 7000, 0, step=timedelta(minutes=30))  # missed replug
        self.tick(3, 7500, 600)
        self.tick(1, 7500, 900)
        self.assertEqual(len(self.sessions()), 2)
        self.assertEqual(
            sorted(record["wh"] for record in self.sessions().values()),
            [6000.0, 7500.0],
        )

    def test_a_booted_trackers_first_tick_is_never_a_vouched_block(self):
        # A restart mid-charge seeds the counters, so the first charging tick
        # can step 0 against the seeded baseline -- the shape a `step <= 0`
        # rule vouches. A boot's plug-in began before the tracker could see it,
        # so it must never be vouched; only a block of a plug-in the tracker
        # watched continue may be, which is structural rather than a wall-clock
        # comparison a crash reboot with the clock behind defeats.
        earlier = datetime(2026, 1, 4, 8, 0, tzinfo=UTC)
        self.db.data["sessions"] = {
            "earlier": {
                "started_at": earlier,
                "ended_at": earlier + timedelta(hours=2),
                "wh": 4000.0,
                "elapsed": 7200,
            }
        }
        self.db.data["status"] = {
            "current": {
                "state": 3,
                "session_energy": 4000,
                "elapsed": 2400,
                "total_energy": 20.0,
            }
        }
        tracker = bridge.StatusTracker(self.db)
        self.assertTrue(tracker.seed())
        self.tick(3, 4000, 2700, tracker=tracker)
        self.assertFalse(tracker.block_carried)
        self.assertFalse(tracker.session_wh_carried)
        # And the close cannot fold this plug-in into the stored one, which is
        # a different plug-in's record.
        self.tick(1, 4000, 2700, vehicle=0, tracker=tracker)
        self.assertEqual(len(self.sessions()), 2)

    def test_a_restart_during_a_pause_writes_one_record_on_the_unplug_tick(self):
        # The bridge restarted while the vehicle was plugged in between two
        # blocks (#229): the pre-boot block's record stands, the new process
        # seeds on the pause, resumes, and the plug-in's own unplug closes it.
        # The disconnect is observed on that close tick -- after this plug-in
        # began -- so the record before it is the same plug-in's and the two
        # must merge: one record of the charger's 4600, not a second one
        # carrying the pre-boot block's energy again.
        self.tick(3, 0, 0)
        self.tick(3, 4000, 7200, step=timedelta(hours=2))
        self.tick(1, 4000, 7200)  # pause, vehicle still plugged in: 4000 stored
        self.assertEqual(len(self.sessions()), 1)
        self.db.data["status"] = {
            "current": {
                "state": 1,
                "session_energy": 4000,
                "elapsed": 7200,
                "total_energy": 20.0,
            }
        }
        tracker = bridge.StatusTracker(self.db)
        self.assertTrue(tracker.seed())
        self.tick(3, 4600, 7300, step=timedelta(minutes=30), tracker=tracker)
        self.tick(1, 4600, 7600, vehicle=0, tracker=tracker)
        self.assertEqual(
            sorted(record["wh"] for record in self.sessions().values()), [4600.0]
        )
        # The plug-in began after a boot that saw no disconnect: nothing
        # preceded its opening, whatever the close tick went on to observe.
        self.assertFalse(tracker.plug_in_opened_after_disconnect)

    def test_a_restart_mid_charge_writes_one_record_on_the_unplug_tick(self):
        # The same restart with charging already resumed across the boot: the
        # seeded tracker opens a block on the plug-in's counters and the
        # vehicle-gone tick closes it. The disconnect comes after the plug-in
        # began, so this block is not a different plug-in's from the pre-boot
        # record: one record of 4600 -- the pre-fix merge -- not 4000 beside it.
        self.tick(3, 0, 0)
        self.tick(3, 4000, 7200, step=timedelta(hours=2))
        self.tick(1, 4000, 7200)  # pause, vehicle still plugged in: 4000 stored
        self.tick(3, 4200, 7400, step=timedelta(minutes=30))  # resume pre-boot
        self.db.data["status"] = {
            "current": {
                "state": 3,
                "session_energy": 4200,
                "elapsed": 7400,
                "total_energy": 20.0,
            }
        }
        tracker = bridge.StatusTracker(self.db)
        self.assertTrue(tracker.seed())
        self.tick(3, 4600, 8000, tracker=tracker)  # 400 more
        self.tick(1, 4600, 8000, vehicle=0, tracker=tracker)
        self.assertEqual(
            sorted(record["wh"] for record in self.sessions().values()), [4600.0]
        )

    def test_a_counter_cleared_while_the_vehicle_was_gone_is_not_carried(self):
        # The stale-baseline shape (#229): the previous session ended at 8000
        # Wh, the charger cleared its counter while the vehicle was away, and
        # the replug's first reading (9500 Wh, the energy its own plug-in drew
        # while the bridge could not see it) is that plug-in's own figure on a
        # cleared counter -- not the previous session's 8000 grown. A baseline
        # taken from the last *charging* reading cannot see the clear; the
        # previous tick's raw 0 can.
        self.tick(3, 0, 0)
        self.tick(3, 8000, 2400)
        self.tick(1, 0, 2400, vehicle=0)  # the counter was cleared while gone
        self.tick(1, 0, 2400, vehicle=0, step=timedelta(seconds=60))  # still gone
        self.tick(3, 9500, 0)  # replug on the cleared counter
        self.tick(3, 11000, 900)  # 1500 more
        self.tick(1, 11000, 900, vehicle=0)
        self.assertEqual(len(self.sessions()), 2)
        first, second = sorted(
            self.sessions().values(), key=lambda record: record["ended_at"]
        )
        self.assertAlmostEqual(first["wh"], 8000.0)
        # The plug-in's own 11000 Wh, never the 3000 a carried reading
        # accumulates from a stale 8000 baseline.
        self.assertAlmostEqual(second["wh"], 11000.0)
        self.assertGreater(second["wh"], first["wh"])

    def test_each_replug_on_a_cleared_counter_keeps_its_own_record(self):
        # Three plug-ins in a row, each cleared at the unplug tick and each
        # first seen at its own 1000 Wh: every one is a fresh counter, so every
        # one keeps its own record of 1000 -- a stale baseline reading the
        # previous session's 1000 would call the counter carried, see no growth
        # and write nothing, losing the plug-in entirely.
        for _ in range(3):
            self.tick(3, 1000, 600)
            self.tick(1, 0, 600, vehicle=0)
            # The absent run reaches the boundary on its second tick (#240).
            self.tick(1, 0, 600, vehicle=0, step=timedelta(seconds=60))
        self.assertEqual(len(self.sessions()), 3)
        self.assertEqual(
            [record["wh"] for record in self.sessions().values()],
            [1000.0, 1000.0, 1000.0],
        )
        self.assertAlmostEqual(
            sum(record["wh"] for record in self.sessions().values()), 3000.0
        )

    def test_a_dropped_boundary_step_is_not_carried(self):
        # A replug after an observed disconnect whose first reading jumps
        # further than the charger could have delivered in the gap: the
        # boundary step is dropped, and a dropped jump is no evidence that the
        # counter is still the previous session's. The carried reading is
        # withdrawn and the cumulative is written -- the no-phantom rule must
        # not swallow the record of a plug-in whose only reading was the jump.
        self.tick(3, 0, 0)
        self.tick(3, 2000, 1800)
        self.tick(1, 2000, 1800, vehicle=0)
        self.tick(1, 2000, 1800, vehicle=0, step=timedelta(seconds=60))  # still gone
        self.tick(3, 15000, 0, step=timedelta(seconds=60))  # carried figure, jump
        self.tick(1, 15000, 60, vehicle=0)
        self.assertFalse(self.tracker.session_wh_carried)
        self.assertEqual(len(self.sessions()), 2)
        first, second = sorted(
            self.sessions().values(), key=lambda record: record["ended_at"]
        )
        self.assertAlmostEqual(first["wh"], 2000.0)
        self.assertAlmostEqual(second["wh"], 15000.0)

    def test_a_carried_plug_in_with_no_growth_writes_no_record(self):
        # A replug that opens on the previous session's 8000 Wh and ends
        # without one tick of growth: the counter is still that session's
        # figure, so there is nothing this plug-in could own. A record here
        # would price the previous 8 kWh a second time.
        self.tick(3, 0, 0)
        self.tick(3, 8000, 2400)
        self.tick(1, 8000, 2400, vehicle=0)
        self.tick(1, 8000, 2400, vehicle=0, step=timedelta(seconds=60))  # still gone
        self.tick(3, 8000, 0, step=timedelta(minutes=30))
        self.tick(1, 8000, 0, vehicle=0)
        self.assertEqual(len(self.sessions()), 1)
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 8000.0)

    def test_pause_resume_inside_a_carried_plug_in_merges_on_its_own_energy(self):
        # A carried plug-in's later block must not leak the cumulative into
        # the merged record: the pause stamps the plug-in's own 3000 Wh, the
        # resume's 500 adds to it, and the document reads 3500 -- never the
        # charger's 9500, which still holds the previous session's 6000.
        self.tick(3, 0, 0)
        self.tick(3, 6000, 3600)
        self.tick(1, 6000, 3600, vehicle=0)  # plug-in 1 recorded at 6000
        self.tick(1, 6000, 3600, vehicle=0, step=timedelta(seconds=60))  # still gone
        self.tick(3, 6100, 0, step=timedelta(minutes=30))  # carried replug, +100
        self.tick(3, 9000, 1200)  # 2900 more
        self.tick(1, 9000, 1800)  # pause while plugged in: own energy 3000
        self.tick(3, 9000, 2400, step=timedelta(minutes=10))  # resume, counter stands
        self.tick(3, 9500, 3000)  # 500 more
        self.tick(1, 9500, 3600, vehicle=0)  # the unplug ends the plug-in
        self.assertEqual(len(self.sessions()), 2)
        first, second = sorted(
            self.sessions().values(), key=lambda record: record["ended_at"]
        )
        self.assertAlmostEqual(first["wh"], 6000.0)
        self.assertAlmostEqual(second["wh"], 3500.0)
        first_interval, second_interval = second["intervals"]
        self.assertAlmostEqual(first_interval["wh"], 3000.0)
        self.assertAlmostEqual(second_interval["wh"], 500.0)
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in second["intervals"]), second["wh"]
        )

    def test_a_replug_that_outgrows_its_predecessor_never_merges(self):
        # The latent predicate path: the replug's carried counter outgrows the
        # previous record and its timer runs longer, so every counter test the
        # merge knows says "continuation". Only the observed disconnect says
        # otherwise, and it wins -- the records stay apart.
        self.tick(3, 0, 0)
        self.tick(3, 2000, 1800)
        self.tick(1, 2000, 1800, vehicle=0)
        self.tick(1, 2000, 1800, vehicle=0, step=timedelta(seconds=60))  # still gone
        self.tick(3, 2000, 0, step=timedelta(minutes=30))
        self.tick(3, 15000, 5000, step=timedelta(hours=1))
        self.tick(1, 15000, 6000)  # pause, vehicle still plugged in
        self.assertEqual(len(self.sessions()), 2)
        first, second = sorted(
            self.sessions().values(), key=lambda record: record["ended_at"]
        )
        self.assertAlmostEqual(first["wh"], 2000.0)
        # Its own growth only, though it now reads larger than the record
        # before it.
        self.assertAlmostEqual(second["wh"], 13000.0)
        self.assertGreater(second["wh"], first["wh"])
        (interval,) = second["intervals"]
        self.assertAlmostEqual(interval["wh"], second["wh"])

    def test_a_seeded_session_attributes_its_first_step_without_a_gap(self):
        # The seeded baseline predates the tracker (the bridge was down), so the
        # first step has no measurable gap and must not be judged impossible:
        # dropping it would orphan that energy from the intervals as well.
        self.db.data["status"] = {
            "current": {"state": 3, "session_energy": 4000, "elapsed": 2400}
        }
        tracker = bridge.StatusTracker(self.db)
        self.assertTrue(tracker.seed())
        self.tick(3, 5000, 3600, tracker=tracker)
        self.tick(3, 6000, 4800, tracker=tracker)
        self.tick(1, 6000, 6000, tracker=tracker)
        (record,) = self.sessions().values()
        (interval,) = record["intervals"]
        # Both steps count: 1000 from the seeded baseline, then 1000 more.
        self.assertAlmostEqual(interval["wh"], 2000.0)

    def test_a_reset_step_is_logged_with_its_size_and_gap(self):
        with mock.patch.object(bridge, "log") as log:
            self.tick(3, 1000, 600)
            self.tick(3, 3000, 1800)
            self.tick(3, 100, 3000)  # reset: -2900 Wh
            self.tick(1, 100, 3000)
        messages = [call.args[0] for call in log.call_args_list]
        reset = [line for line in messages if "counter reset" in line]
        self.assertEqual(len(reset), 1, messages)
        self.assertIn("-2900 Wh", reset[0])
        self.assertIn("1200 s", reset[0])

    def test_a_suspend_sized_gap_keeps_a_legitimate_step(self):
        # Two hours of suspend mid-charge: `time.monotonic()` slept through it
        # (60 s of awake time), so a monotonic gap would call 6 kWh impossible.
        # The interval clock includes suspend, so the step is attributed.
        # The guard's only input is the constant's presence, which a non-Linux
        # dev host lacks; patching it in makes the real boottime branch of
        # `_interval_clock` run wherever the suite does, instead of silently
        # asserting the fallback's answer.
        with (
            mock.patch.object(bridge.time, "CLOCK_BOOTTIME", 1, create=True),
            mock.patch.object(bridge, "log") as log,
        ):
            started = self.tick(3, 0, 0)
            self.tick(
                3,
                6000,
                7200,
                step=timedelta(hours=2),
                mono_step=timedelta(seconds=60),
            )
            ended = self.tick(1, 6000, 7260)
        messages = [call.args[0] for call in log.call_args_list]
        self.assertEqual(
            [line for line in messages if "interval step dropped" in line], [], messages
        )
        self.assertEqual(
            [line for line in messages if "counter reset" in line], [], messages
        )
        # A healthy close derives and drops nothing: one stray line here would
        # land in the journal on every interval of every session.
        self.assertEqual(
            [
                line
                for line in messages
                if "interval span derived" in line or "interval dropped" in line
            ],
            [],
            messages,
        )
        # The presumption behind the test: the awake-time gap could not have
        # carried the step, so the boottime gap is what kept it.
        self.assertLess(bridge._interval_step_allowance(60), 6000)
        (record,) = self.sessions().values()
        (interval,) = record["intervals"]
        self.assertAlmostEqual(interval["wh"], 6000.0)
        self.assertEqual(
            (interval["started_at"], interval["ended_at"]), (started, ended)
        )

    def test_a_wall_clock_step_back_keeps_the_interval_with_its_measured_span(self):
        # The Pi's wall clock is corrected backwards mid-session (NTP, a manual
        # set), so the close instant reads *before* the open instant. The
        # duration is not invented: CLOCK_BOOTTIME measured it, and only the
        # wall-clock anchor is re-derived from that measurement. The constant is
        # patched in (as in the suspend test) so the boottime branch measures the
        # span on hosts that lack it; the monotonic fallback does not see
        # ``boot_step`` and would read a negative span here.
        with (
            mock.patch.object(bridge.time, "CLOCK_BOOTTIME", 1, create=True),
            mock.patch.object(bridge, "log") as log,
        ):
            started = self.tick(3, 0, 0)
            self.tick(
                3,
                3000,
                1200,
                step=timedelta(minutes=-40),
                boot_step=timedelta(minutes=20),
                mono_step=timedelta(minutes=20),
            )
            self.tick(
                1,
                3000,
                1200,
                step=timedelta(minutes=-40),
                boot_step=timedelta(minutes=20),
            )
        messages = [call.args[0] for call in log.call_args_list]
        derived = [line for line in messages if "interval span derived" in line]
        self.assertEqual(len(derived), 1, messages)
        self.assertIn("wall clock moved back 4800s", derived[0])
        self.assertIn("2400s measured on CLOCK_BOOTTIME", derived[0])
        self.assertIn("3000 Wh", derived[0])
        self.assertEqual(
            [line for line in messages if "interval dropped" in line], [], messages
        )
        self.assertEqual(
            [line for line in messages if "unusable interval" in line], [], messages
        )
        (record,) = self.sessions().values()
        (interval,) = record["intervals"]
        # The measured span is the two 20-minute polls, not the clock's answer.
        self.assertEqual(interval["started_at"], started)
        self.assertEqual(interval["ended_at"], started + timedelta(seconds=2400))
        self.assertAlmostEqual(interval["wh"], 3000.0)
        # The stored shape is unchanged: no boottime key leaks into Firestore.
        self.assertEqual(set(interval), {"started_at", "ended_at", "wh"})

    def test_a_derived_interval_still_reconciles_with_the_session_wh(self):
        # The money guard in the web layer trusts a list whose energy adds up to
        # `wh`; a re-anchored interval must not break that.
        with mock.patch.object(bridge.time, "CLOCK_BOOTTIME", 1, create=True):
            self.tick(3, 0, 0)
            self.tick(
                3,
                3000,
                1200,
                step=timedelta(minutes=-40),
                boot_step=timedelta(minutes=20),
                mono_step=timedelta(minutes=20),
            )
            self.tick(
                1,
                3000,
                1200,
                step=timedelta(minutes=-40),
                boot_step=timedelta(minutes=20),
            )
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 3000.0)
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in record["intervals"]), record["wh"]
        )

    def test_a_wall_clock_step_back_without_a_measured_span_drops_and_logs_it(self):
        # The interval clock read the same instant at open and close (a frozen
        # or too-coarse clock), so there is no duration to re-anchor the
        # inverted pair to. Nothing is written for it: the measured energy stays
        # in the aggregate, and the line names the wall clock rather than
        # blaming a corrupt entry.
        with mock.patch.object(bridge, "log") as log:
            self.tick(3, 0, 0)
            self.tick(
                3,
                40,
                60,
                step=timedelta(minutes=1),
                boot_step=timedelta(0),
                mono_step=timedelta(0),
            )
            self.tick(
                1,
                40,
                60,
                step=timedelta(minutes=-90),
                boot_step=timedelta(0),
                mono_step=timedelta(0),
            )
        messages = [call.args[0] for call in log.call_args_list]
        dropped = [line for line in messages if "interval dropped" in line]
        self.assertEqual(len(dropped), 1, messages)
        self.assertIn("wall clock stepped backwards and no measured span", dropped[0])
        self.assertIn("40 Wh", dropped[0])
        self.assertEqual(
            [line for line in messages if "interval span derived" in line], [], messages
        )
        self.assertEqual(
            [line for line in messages if "unusable interval" in line], [], messages
        )
        (record,) = self.sessions().values()
        # No interval was written; its energy is still priced through the
        # aggregate, exactly like a record with no measured intervals.
        self.assertNotIn("intervals", record)
        self.assertAlmostEqual(record["wh"], 40.0)

    def test_a_new_plug_in_counter_is_not_logged_as_a_reset(self):
        # The firmware clears session_energy at unplug, so the next plug-in's
        # first reading is a fresh baseline — not a counter that went backwards.
        # The unplug is observed (vehicle 0), so the boundary drop restarts
        # the accumulation rather than absorbing it (#212).
        with mock.patch.object(bridge, "log") as log:
            self.tick(3, 0, 0)
            self.tick(3, 4000, 1200)
            self.tick(1, 0, 0, vehicle=0)  # unplug clears the counters
            # One absent tick is not a disconnect: the boundary is debounced
            # (#240), so the unplug is two consecutive absent ticks.
            self.tick(1, 0, 0, vehicle=0, step=timedelta(seconds=60))
            self.tick(3, 0, 0)  # new plug-in: counter starts at zero
            self.tick(3, 3000, 1200)
            self.tick(1, 3000, 2400, vehicle=0)
        messages = [call.args[0] for call in log.call_args_list]
        self.assertEqual(
            [line for line in messages if "counter reset" in line], [], messages
        )
        opened = [line for line in messages if "interval opened" in line]
        self.assertEqual(len(opened), 2, messages)
        # Nothing but the log changed: each plug-in still carries its own growth.
        stored = sum(
            entry["wh"]
            for record in self.sessions().values()
            for entry in record.get("intervals", [])
        )
        self.assertAlmostEqual(stored, 7000.0)

    def test_a_long_outage_step_is_kept(self):
        # 20 kWh across a 2 h stall is ~10 kW, well inside what the charger could
        # have delivered — the allowance is time-aware, not a fixed 20 kWh cap.
        started = self.tick(3, 0, 0)
        self.tick(3, 20000, 7200, step=timedelta(hours=2))
        ended = self.tick(1, 20000, 7200, step=timedelta(minutes=20))
        (record,) = self.sessions().values()
        (interval,) = record["intervals"]
        self.assertAlmostEqual(interval["wh"], 20000.0)
        self.assertEqual(
            (interval["started_at"], interval["ended_at"]), (started, ended)
        )

    def test_an_impossible_step_is_dropped_logged_and_the_next_tick_attributed(self):
        # 20 kWh in ten seconds would need 7 MW. It is dropped and logged, and the
        # following plausible tick is still attributed (the incident does not
        # poison the rest of the interval).
        with mock.patch.object(bridge, "log") as log:
            self.tick(3, 0, 0)
            self.tick(3, 20000, 10, step=timedelta(seconds=10))
            self.tick(3, 20100, 20, step=timedelta(seconds=10))
            self.tick(1, 20100, 30, step=timedelta(seconds=10))
        messages = [call.args[0] for call in log.call_args_list]
        dropped = [line for line in messages if "interval step dropped" in line]
        self.assertEqual(len(dropped), 1, messages)
        self.assertIn("20000 Wh", dropped[0])
        self.assertIn("10 s", dropped[0])
        (record,) = self.sessions().values()
        (interval,) = record["intervals"]
        # Only the plausible 100 Wh step landed; the aggregate keeps all 20.1 kWh,
        # which is exactly the divergence the web layer falls back on.
        self.assertAlmostEqual(interval["wh"], 100.0)
        self.assertEqual(record["wh"], 20100.0)
        self.assertEqual(self.tracker.interval_energy, 20100.0)

    def test_no_intervals_beside_a_skipped_zero_wh_session(self):
        self.tick(3, 0, 0)
        self.tick(1, 0, 0)
        self.assertEqual(self.sessions(), {})
        self.assertIsNone(self.tracker.open_interval)
        self.assertFalse(self.tracker.pending_sessions)

    def test_a_failed_finalize_write_retries_on_later_ticks_and_persists(self):
        # A Firestore failure at the session close must not lose the record:
        # the write is held pending and retried at the start of the next
        # status tick — one bounded attempt per tick, so a down Firestore
        # cannot loop the bridge — until it lands (#212's writer half).
        self.tick(3, 0, 0)
        self.tick(3, 4000, 2400)
        self.db.fail_writes = True
        self.tick(1, 4000, 2400)  # the close write fails; the record is held
        self.assertEqual(self.sessions(), {})
        self.assertTrue(self.tracker.pending_sessions)
        self.db.fail_writes = False
        self.tick(1, 4000, 2400)  # the next tick retries the pending write
        (record,) = self.sessions().values()
        self.assertEqual(record["wh"], 4000.0)
        (interval,) = record["intervals"]
        self.assertAlmostEqual(interval["wh"], 4000.0)
        self.assertFalse(self.tracker.pending_sessions)

    def test_a_pending_close_retry_keeps_the_watched_clear_evidence(self):
        # The close write fails and the retry happens on each idle tick, but
        # the payload it persists is the *same* candidate. The two 0 Wh idle
        # polls are still a watched clear, so the regrown counter is a new
        # epoch: its own document holds its own energy instead of fusing into
        # the retried 2000 Wh one (the legacy max would write the raw 3200).
        self.tick(3, 0, 0)
        self.tick(3, 2000, 3000)
        self.db.fail_writes = True
        self.tick(1, 2000, 3000)  # the close write fails; the record is held
        self.assertTrue(self.tracker.pending_sessions)
        self.tick(1, 0, 3000)  # the retry fails; low sample 1
        self.tick(1, 0, 3000)  # the retry fails; low sample 2
        self.assertEqual(self.tracker.live_consecutive_wh, 0.0)
        self.db.fail_writes = False
        # The pending 2000 Wh record lands on this opening tick, then the
        # regrown 3000 Wh opens a new epoch of the same plug-in.
        self.tick(3, 3000, 0, step=timedelta(minutes=30))
        self.tick(3, 3200, 200, step=timedelta(seconds=60))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 3200, 300, vehicle=0, step=timedelta(seconds=60))
        self.assertEqual(
            sorted(record["wh"] for record in self.sessions().values()),
            [2000.0, 3200.0],
        )
        self.assertEqual(self.continued_lines(log), [])

    def test_shutdown_drains_a_still_pending_session_record(self):
        # The per-tick retry dies with the loops: without a final attempt at
        # shutdown, a deploy's systemctl restart landing after a failed
        # close write would drop the record forever — the vehicle has
        # unplugged, so nothing re-finalizes it. run() drains the pending
        # session beside the history drain (#212's writer half).
        self.tick(3, 0, 0)
        self.tick(3, 4000, 2400)
        self.db.fail_writes = True
        self.tick(1, 4000, 2400)  # the close write fails; the record is held
        self.assertEqual(self.sessions(), {})
        self.assertTrue(self.tracker.pending_sessions)
        self.db.fail_writes = False
        self.tracker.drain_session(write_timeout=lambda: 5)
        (record,) = self.sessions().values()
        self.assertEqual(record["wh"], 4000.0)
        self.assertFalse(self.tracker.pending_sessions)
        # With nothing pending the drain is a no-op.
        self.tracker.drain_session(write_timeout=lambda: 5)
        self.assertEqual(len(self.sessions()), 1)

    def test_a_seeded_session_without_measured_growth_has_no_intervals(self):
        # Restarted mid-charge, stopped before any tick showed growth: the
        # session is still written from the counters, but it carries no interval
        # — a record with no measured shape falls back to pro-rating.
        self.db.data["status"] = {
            "current": {"state": 3, "session_energy": 5000, "elapsed": 3000}
        }
        tracker = bridge.StatusTracker(self.db)
        self.assertTrue(tracker.seed())
        self.tick(3, 5000, 3300, tracker=tracker)
        self.tick(1, 5000, 3600, tracker=tracker)
        (record,) = self.sessions().values()
        self.assertEqual(record["wh"], 5000.0)
        self.assertNotIn("intervals", record)

    def test_a_new_session_records_the_raw_counter_close(self):
        # #245 provenance: the document carries the charger's raw
        # session_energy at its last charging observation, beside the
        # aggregates it already wrote.
        self.tick(3, 0, 0)
        self.tick(3, 3000, 1200)
        self.tick(3, 6000, 2400)
        self.tick(1, 6000, 3600)
        (record,) = self.sessions().values()
        self.assertEqual(record["wh"], 6000.0)
        self.assertEqual(record["counter_close_wh"], 6000.0)

    def test_a_pause_and_resume_merge_keeps_the_latest_raw_close(self):
        # The merged document's last observation is the new block's close, so
        # the field moves with it; the merged wh is exactly today's figure.
        self.tick(3, 0, 0)
        self.tick(3, 2000, 1200)
        self.tick(1, 2000, 2400)
        self.tick(3, 5000, 3600)
        self.tick(3, 7000, 4800)
        self.tick(1, 7000, 6000)
        self.assertEqual(len(self.sessions()), 1)
        (record,) = self.sessions().values()
        self.assertEqual(record["wh"], 7000.0)
        self.assertEqual(record["counter_close_wh"], 7000.0)

    def test_a_zeroed_close_tick_uses_the_last_charging_reading(self):
        # Firmware may zero session_energy on the end tick. wh already falls
        # back to the last charging reading; the counter close must be the
        # same figure, not the unusable 0.
        self.tick(3, 0, 0)
        self.tick(3, 6000, 2400)
        self.tick(1, 0, 2400)
        (record,) = self.sessions().values()
        self.assertEqual(record["wh"], 6000.0)
        self.assertEqual(record["counter_close_wh"], 6000.0)

    def test_an_ambiguous_zero_close_does_not_carry_an_older_blocks_close(self):
        # The car stays plugged in through a pause, the resume grows the
        # charger's cumulative, then a transient zeroed reading -- which the
        # contract says is indistinguishable from a cleared counter -- ends
        # the block with no usable close. The merge must not substitute the
        # candidate's pre-resume close (3000): the merged wh (5000) already
        # covers the resumed growth, so a continuation using 3000 as R would
        # count those 2000 Wh twice. Unknown stays absent, while the merge
        # decision and wh are unchanged.
        self.tick(3, 0, 0)
        self.tick(3, 3000, 1200)
        self.tick(1, 3000, 1200)  # doc 1: wh 3000, close 3000
        self.tick(3, 3200, 2400)  # pause/resume, same plug-in
        self.tick(3, 5000, 3600)
        self.tick(3, 0, 4800, step=timedelta(seconds=30))  # ambiguous zero
        self.tick(1, 0, 4800, step=timedelta(seconds=30))
        self.assertEqual(len(self.sessions()), 1)
        (record,) = self.sessions().values()
        self.assertEqual(record["wh"], 5000.0)
        self.assertNotIn("counter_close_wh", record)

    def test_a_carried_plug_in_records_the_raw_close_beside_its_own_growth(self):
        # A plug-in that opened on the previous session's counter writes its
        # own growth as wh (#229) and the charger's raw figure as provenance:
        # the two differ by the carried baseline, which is exactly why the
        # field cannot be derived from wh.
        self.tick(3, 0, 0)
        self.tick(3, 6000, 3600)
        self.tick(1, 6000, 3600, vehicle=0)
        self.tick(1, 6000, 3600, vehicle=0, step=timedelta(seconds=60))  # gone
        self.tick(3, 6100, 0, step=timedelta(minutes=30))  # carried replug +100
        self.tick(3, 9500, 1800)  # 3400 more
        self.tick(1, 9500, 2400)
        first, second = sorted(
            self.sessions().values(), key=lambda record: record["ended_at"]
        )
        self.assertEqual(first["wh"], 6000.0)
        self.assertEqual(second["wh"], 3500.0)
        self.assertEqual(second["counter_close_wh"], 9500.0)

    def test_a_reset_seen_plug_in_records_the_raw_close_beside_the_accumulation(self):
        # After an in-block counter reset (#195) wh is the per-tick
        # accumulation across the epochs; provenance stays the raw counter's
        # close, which is the last epoch's figure alone.
        self.tick(3, 1000, 600)
        self.tick(3, 3000, 1800)
        self.tick(3, 100, 3000)  # counter reset mid-block
        self.tick(3, 900, 4200)
        self.tick(1, 900, 5400)
        (record,) = self.sessions().values()
        self.assertEqual(record["wh"], 2800.0)
        self.assertEqual(record["counter_close_wh"], 900.0)

    def test_a_merged_document_carries_the_new_records_close_not_its_wh(self):
        # #212 continuation: a pause/resume inside one plug-in, then a counter
        # reset inside the next interval. The merged wh keeps the accumulated
        # per-tick total (4000), while the carry is the last epoch's raw close
        # (900) -- pinning the carry's *value*, which the other merge test
        # cannot: ``counter_close_wh = merged["wh"]`` passes every test that
        # only compares a merged document whose close equals its wh, and would
        # silently hand PR-2 the aggregate as ``R``.
        self.tick(3, 0, 0)
        self.tick(3, 3000, 1200)
        self.tick(1, 3000, 1800)  # doc 1: wh 3000, close 3000
        self.tick(3, 3200, 2400)  # pause/resume, same plug-in
        self.tick(3, 100, 3000)  # counter reset inside the open interval
        self.tick(3, 900, 4200)
        self.tick(1, 900, 4800)  # close
        self.assertEqual(len(self.sessions()), 1)
        (record,) = self.sessions().values()
        self.assertEqual(record["wh"], 4000.0)
        self.assertEqual(record["counter_close_wh"], 900.0)
        self.assertEqual(
            [entry["wh"] for entry in record["intervals"]], [3000.0, 1000.0]
        )

    def test_a_failed_session_write_retries_with_the_counter_close(self):
        # The pending payload is the whole document, so the provenance rides
        # the retry and the landed write keeps it.
        self.tick(3, 0, 0)
        self.tick(3, 6000, 2400)
        self.db.fail_writes = True
        self.tick(1, 6000, 3600)
        self.assertEqual(self.sessions(), {})
        self.assertTrue(self.tracker.pending_sessions)
        self.db.fail_writes = False
        self.tick(1, 6000, 3600, step=timedelta(seconds=60))
        (record,) = self.sessions().values()
        self.assertEqual(record["wh"], 6000.0)
        self.assertEqual(record["counter_close_wh"], 6000.0)
        self.assertFalse(self.tracker.pending_sessions)

    def test_a_legacy_candidate_merges_to_the_same_wh_and_gains_the_field(self):
        # A candidate written before the field existed takes today's merge
        # decision unchanged (max); the merged write records the new close, so
        # the next merge in the chain has provenance.
        legacy_start = self.now - timedelta(hours=1)
        self.db.data["sessions"] = {
            "legacy": {
                "started_at": legacy_start,
                "ended_at": self.now,
                "wh": 5000.0,
                "elapsed": 3600,
            }
        }
        self.tick(3, 0, 0)
        self.tick(3, 6000, 7200)
        self.tick(1, 6000, 7200)
        self.assertEqual(set(self.sessions()), {"legacy"})
        (record,) = self.sessions().values()
        self.assertEqual(record["wh"], 6000.0)
        self.assertEqual(record["counter_close_wh"], 6000.0)

    def test_a_split_document_carries_its_own_close(self):
        # A witnessed replug (#229) writes the new plug-in's own document;
        # its provenance is that block's close, never the earlier record's.
        self.tick(3, 0, 0)
        self.tick(3, 1000, 600)
        self.tick(1, 1000, 600, vehicle=0)
        self.tick(1, 1000, 600, vehicle=0, step=timedelta(seconds=60))  # gone
        self.tick(3, 0, 0)
        self.tick(3, 500, 300)
        self.tick(1, 500, 300, vehicle=0)
        self.assertEqual(len(self.sessions()), 2)
        closes = {
            record["wh"]: record["counter_close_wh"]
            for record in self.sessions().values()
        }
        self.assertEqual(closes, {1000.0: 1000.0, 500.0: 500.0})

    # -- #245 PR-2: same-epoch continuation (F2) ----------------------------
    #
    # A block whose first live raw reading is at or above the previous
    # document's ``counter_close_wh`` is the same counter epoch, so its energy
    # is the raw difference since that close. Rows 3-5 use §1's synthetic
    # *repaired* prior (``wh 16173.6263``, ``counter_close_wh 15285.94``) --
    # the shape ``sessions/1795538823`` has after the PR-4 repair. A live
    # run's prior is the block-2 document, whose ``wh`` equals its close, so
    # ``max`` and the raw delta agree there and the difference is invisible;
    # the repaired prior is where ``max`` loses the continuation's energy.

    def restart(self, state, energy, elapsed, total_energy=20.0):
        """Restart the bridge mid-run, seeding the tracker from status/current."""
        self.db.data["status"] = {
            "current": {
                "state": state,
                "session_energy": energy,
                "elapsed": elapsed,
                "total_energy": total_energy,
            }
        }
        self.tracker = bridge.StatusTracker(self.db)
        self.assertTrue(self.tracker.seed())
        return self.tracker

    def block_one(self):
        """Plug-in 1: 0 -> 887.6863 Wh, then unplugged (two absent ticks)."""
        self.tick(3, 0, 0)
        self.tick(3, 887.6863, 1740, step=timedelta(minutes=29))
        self.tick(1, 887.6863, 1740, vehicle=0)
        self.tick(1, 887.6863, 1740, vehicle=0, step=timedelta(seconds=60))
        (document,) = self.sessions().values()
        return document

    def static_legacy_prior(self):
        """The one block-2 document the pre-#245 bridge wrote (15,285.94 Wh).

        This was built by a live two-block run, but that run is position 2 of
        the PR-3 matrix: a fresh seed at block 2's opening now splits at the
        cleared boundary, which is the point of the policy. The prior these
        rows continue is therefore stated explicitly -- the cumulative
        document the old bridge stored -- while the end-to-end row keeps its
        own test in ``SessionProvenanceTests``. The same static document
        serves every caller; the seed-history variants are exercised there.
        """
        second_start = self.now - timedelta(seconds=28069)
        self.db.data["sessions"] = {
            "prior": {
                "started_at": self.now - timedelta(seconds=29809),
                "ended_at": self.now,
                "wh": 15285.94,
                "elapsed": 29809,
                "counter_close_wh": 15285.94,
                "intervals": [
                    {
                        "started_at": self.now - timedelta(seconds=29809),
                        "ended_at": self.now - timedelta(seconds=28069),
                        "wh": 887.6863,
                    },
                    {
                        "started_at": second_start,
                        "ended_at": self.now,
                        "wh": 15285.94,
                    },
                ],
            }
        }
        return next(iter(self.sessions().values()))

    def continued_lines(self, log):
        return [
            call.args[0]
            for call in log.call_args_list
            if "counter continued" in call.args[0]
        ]

    def test_a_mid_block_restart_continues_the_same_counter_epoch(self):
        # Row 3: the repaired prior, then the bridge restarts mid-block-3 after
        # 300 Wh has been drawn. The boot's first live reading (15785.94) is
        # above the previous close (15285.94), so the counter continued: the
        # merged figure is the previous figure plus the raw 500 Wh, and the
        # pre-boot 300 Wh lives only in the aggregate (the documented
        # boot-mid-block interval shortfall).
        prior = self.static_legacy_prior()
        prior["wh"] = 16173.6263
        self.tick(3, 15285.94, 30000)
        self.tick(3, 15585.94, 33600, step=timedelta(hours=1))
        self.restart(3, 15585.94, 33600)
        self.tick(3, 15785.94, 34800, step=timedelta(minutes=20))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 15785.94, 34800)
        self.assertEqual(len(self.sessions()), 1)
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 16673.6263)
        self.assertEqual(record["counter_close_wh"], 15785.94)
        (line,) = self.continued_lines(log)
        self.assertIn("session prior", line)
        self.assertIn("from 15285.9 Wh", line)
        self.assertIn("block opened 15785.9 Wh and closed 15785.9 Wh", line)
        self.assertIn("(500 Wh since that close)", line)
        self.assertIn("wh 16173.6 -> 16673.6", line)
        self.assertNotIn("trimmed", line)

    def test_a_boot_in_the_gap_continues_the_same_counter_epoch(self):
        # Row 4: the block-3 document's own figure (15785.94) is *below* the
        # repaired prior's 16173.6263, so today's cumulative/max test cannot
        # merge it. The provenance decision can: the counter's first live
        # reading (15285.94) equals the previous close, so the 500 Wh the block
        # drew is added to the prior's 16173.6263 -- one document, not two.
        prior = self.static_legacy_prior()
        prior["wh"] = 16173.6263
        self.tick(1, 15285.94, 29809, step=timedelta(hours=20))
        self.restart(1, 15285.94, 29809)
        self.tick(3, 15285.94, 30600)
        self.tick(3, 15785.94, 33000, step=timedelta(hours=1))
        self.tick(1, 15785.94, 33000)
        self.assertEqual(len(self.sessions()), 1)
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 16673.6263)
        self.assertEqual(record["counter_close_wh"], 15785.94)

    def test_a_continuation_after_a_raise_adds_the_raw_delta(self):
        # Row 5: the same rule one raise later. The prior's wh equals the
        # counter's 16673.6263 but its close is 15785.94; the next block adds
        # 100 Wh of counter, so the total is 16773.6263 -- max would keep
        # 16673.6263 and lose the block.
        self.db.data["sessions"] = {
            "prior": {
                "started_at": self.now - timedelta(seconds=33000),
                "ended_at": self.now,
                "wh": 16673.6263,
                "elapsed": 33000,
                "counter_close_wh": 15785.94,
                "intervals": [
                    {
                        "started_at": self.now - timedelta(seconds=33000),
                        "ended_at": self.now,
                        "wh": 16673.6263,
                    }
                ],
            }
        }
        self.restart(1, 15785.94, 33000)
        self.tick(3, 15785.94, 33600)
        self.tick(3, 15885.94, 33600, step=timedelta(minutes=4))
        self.tick(1, 15885.94, 33600)
        self.assertEqual(set(self.sessions()), {"prior"})
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 16773.6263)
        self.assertEqual(record["counter_close_wh"], 15885.94)

    def test_a_carried_boot_continuation_keeps_the_raw_total(self):
        # Row 8: a boot on the carried counter (first live reading 900, above
        # the 887.6863 close) is F2, not the legacy max -- the same 16000 Wh in
        # total, but reached by the provenance path. The interval list keeps
        # its documented shortfall (the pre-boot 12.3 Wh lives in wh alone).
        self.block_one()
        self.tick(1, 887.6863, 1740, step=timedelta(hours=20))
        self.restart(1, 900, 3600)
        self.tick(3, 900, 3600)
        self.tick(3, 16000, 30000, step=timedelta(hours=2))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 16000, 30000)
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 16000.0)
        self.assertEqual(record["counter_close_wh"], 16000.0)
        self.assertEqual(
            [entry["wh"] for entry in record["intervals"]], [887.6863, 15100.0]
        )
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in record["intervals"]), 15987.6863
        )
        self.assertEqual(len(self.continued_lines(log)), 1)

    def test_a_carried_prior_continuation_writes_below_the_blocks_cumulative(self):
        # A carried prior (#229) holds only its own growth (3500) while its
        # close is the raw counter (9500), so the continuation deliberately
        # writes *below* the new block's raw cumulative: 3500 + (12000 - 9500)
        # = 6000, not the 12000 a max floor would keep — that floor is exactly
        # the W1 over-count of the carried baseline. The interval list
        # reconciles with the figure: the prior's 3500 plus the block's 2500.
        self.db.data["sessions"] = {
            "prior": {
                "started_at": self.now - timedelta(hours=1),
                "ended_at": self.now,
                "wh": 3500.0,
                "elapsed": 3600,
                "counter_close_wh": 9500.0,
                "intervals": [
                    {
                        "started_at": self.now - timedelta(hours=1),
                        "ended_at": self.now,
                        "wh": 3500.0,
                    }
                ],
            }
        }
        self.restart(1, 9500, 3600)
        self.tick(3, 9500, 3600)
        self.tick(3, 12000, 7200, step=timedelta(hours=2))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 12000, 7200)
        self.assertEqual(set(self.sessions()), {"prior"})
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 6000.0)
        self.assertGreater(record["wh"], 3500.0)
        self.assertLess(record["wh"], 12000.0)
        self.assertEqual(record["counter_close_wh"], 12000.0)
        self.assertEqual(
            [entry["wh"] for entry in record["intervals"]], [3500.0, 2500.0]
        )
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in record["intervals"]), record["wh"]
        )
        (line,) = self.continued_lines(log)
        self.assertIn("from 9500 Wh", line)
        self.assertIn("wh 3500 -> 6000", line)

    def test_a_stale_seed_step_is_trimmed_from_the_new_interval(self):
        # Row 10: the seed's baseline (0) predates the previous close
        # (887.6863), so the block's first measured step contains energy the
        # previous document already holds. F2's raw delta makes wh exact either
        # way; the trim keeps the interval list truthful too, so this document's
        # intervals sum to its wh exactly. No flag: the seed and its first step
        # are live tracker state at finalize.
        self.block_one()
        self.tick(1, 887.6863, 1740, step=timedelta(hours=20))
        self.restart(3, 0, 0)
        self.tick(3, 887.6863, 1740, step=timedelta(seconds=15))
        self.tick(3, 16000, 30000, step=timedelta(hours=2))
        self.tick(1, 16000, 30000)
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 16000.0)
        self.assertEqual(record["counter_close_wh"], 16000.0)
        self.assertEqual(len(record["intervals"]), 2)
        self.assertAlmostEqual(record["intervals"][0]["wh"], 887.6863)
        self.assertAlmostEqual(record["intervals"][1]["wh"], 15112.3137)
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in record["intervals"]), 16000.0
        )

    def test_a_large_boundary_step_with_provenance_is_one_exact_record(self):
        # The #229 limit this removes: a boundary step too large for one
        # observation window is not vouched, so before #245's provenance the
        # two blocks stayed two records. With the previous close stored, the
        # raw delta is exact -- 6000 already counted, 3500 drawn since -- so the
        # two blocks are one record of the counter epoch's whole 9500 Wh. (Main
        # wrote 6000 + 9500, counting the carried baseline twice.)
        self.tick(3, 0, 0)
        self.tick(3, 6000, 7200, step=timedelta(hours=2))
        self.tick(1, 6000, 7200)  # pause, vehicle still plugged in
        self.tick(3, 9000, 0, step=timedelta(minutes=30))  # timer restarted
        self.tick(3, 9500, 600)
        self.tick(1, 9500, 900)
        self.assertEqual(len(self.sessions()), 1)
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 9500.0)
        self.assertEqual(record["counter_close_wh"], 9500.0)

    def test_a_prior_without_provenance_keeps_the_legacy_decision_mid_block(self):
        # Position 3 with the field removed: a document written before #245
        # PR-1 is unknown, not zero, so today's decision stands unchanged. (The
        # live prior's wh equals its close here, so the figures are main's.)
        prior = self.static_legacy_prior()
        prior.pop("counter_close_wh")
        self.tick(3, 15285.94, 30000)
        self.tick(3, 15585.94, 33600, step=timedelta(hours=1))
        self.restart(3, 15585.94, 33600)
        self.tick(3, 15785.94, 34800, step=timedelta(minutes=20))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 15785.94, 34800)
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 15785.94)
        self.assertEqual(self.continued_lines(log), [])

    def test_a_prior_without_provenance_keeps_the_legacy_decision_after_a_raise(self):
        # Position 5 with the field removed: main's max keeps 15785.94 and then
        # 15885.94; no continuation line is logged.
        prior = self.static_legacy_prior()
        prior.pop("counter_close_wh")
        self.tick(1, 15285.94, 29809, step=timedelta(hours=20))
        self.restart(1, 15285.94, 29809)
        self.tick(3, 15285.94, 30600)
        self.tick(3, 15785.94, 33000, step=timedelta(hours=1))
        self.tick(1, 15785.94, 33000)
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 15785.94)
        record.pop("counter_close_wh")
        self.tick(1, 15785.94, 33000, step=timedelta(hours=20))
        self.restart(1, 15785.94, 33000)
        self.tick(3, 15785.94, 33600)
        self.tick(3, 15885.94, 33600, step=timedelta(minutes=4))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 15885.94, 33600)
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 15885.94)
        self.assertEqual(self.continued_lines(log), [])

    def test_a_usable_prior_close_adds_the_raw_delta_instead_of_max(self):
        # The control for the malformed-field cases: the same block, with a
        # usable close (4000), continues the epoch. Main's max would keep the
        # prior's 5000; the raw delta gives 5000 + (6000 - 4000) = 7000.
        self.db.data["sessions"] = {
            "prior": {
                "started_at": self.now - timedelta(hours=1),
                "ended_at": self.now,
                "wh": 5000.0,
                "elapsed": 3600,
                "counter_close_wh": 4000.0,
            }
        }
        self.restart(1, 4000, 3600)
        self.tick(3, 4000, 3600)
        self.tick(3, 6000, 7200, step=timedelta(hours=1))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 6000, 7200)
        self.assertEqual(set(self.sessions()), {"prior"})
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 7000.0)
        self.assertEqual(len(self.continued_lines(log)), 1)

    def test_a_counter_reset_inside_the_block_takes_the_legacy_path(self):
        # A reset inside the block, after it opened: ``block_carried`` was
        # sampled at the open (False), while the record's wh became the
        # per-tick accumulation (2200). The block's raw close (1500) is above
        # the previous close (1000), so the direction test alone would accept
        # the continuation and write 1000 + 500 = 1500 -- dropping 700 Wh the
        # block measured. The reset fact keeps today's max instead.
        self.db.data["sessions"] = {
            "prior": {
                "started_at": self.now - timedelta(hours=1),
                "ended_at": self.now,
                "wh": 1000.0,
                "elapsed": 3600,
                "counter_close_wh": 1000.0,
            }
        }
        self.restart(1, 1000, 3600)
        self.tick(3, 1200, 3600)
        self.tick(3, 2000, 4800)
        self.tick(3, 100, 5400)  # counter reset inside the open interval
        self.tick(3, 1500, 6000)
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 1500, 6000)
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 2200.0)
        self.assertEqual(record["counter_close_wh"], 1500.0)
        self.assertEqual(self.continued_lines(log), [])

    def test_a_stale_boot_close_replay_never_moves_a_stored_close_back(self):
        # The replay of a session the previous process already recorded: the
        # write landed, then the bridge restarted before status/current held
        # the stop, so the boot seeded state 3 with an *older* figure (800)
        # and the first live tick was already idle at the true close (1000).
        # That seed is the record's close (:268-270, :812-819), and it is
        # unconfirmed -- no live charging reading was ever taken in this
        # process. Replacing the stored close (1000) with it would hand the
        # next continuation a baseline 200 Wh below energy the document
        # already holds, and F2 would count those 200 Wh a second time
        # (1000 + (1200 - 800) = 1400 for a true 1200).
        self.db.data["sessions"] = {
            "prior": {
                "started_at": self.now - timedelta(hours=1),
                "ended_at": self.now,
                "wh": 1000.0,
                "elapsed": 3600,
                "counter_close_wh": 1000.0,
                "intervals": [
                    {
                        "started_at": self.now - timedelta(hours=1),
                        "ended_at": self.now,
                        "wh": 1000.0,
                    }
                ],
            }
        }
        self.restart(3, 800, 3600)
        self.tick(1, 1000, 3600, step=timedelta(seconds=10))
        # The redundant replay keeps the existing document and its confirmed
        # close; never the stale seed's 800.
        self.assertEqual(set(self.sessions()), {"prior"})
        (replayed,) = self.sessions().values()
        self.assertAlmostEqual(replayed["wh"], 1000.0)
        self.assertEqual(replayed["counter_close_wh"], 1000.0)

        self.restart(1, 1000, 3600)
        self.tick(3, 1000, 3600, step=timedelta(seconds=30))
        self.tick(3, 1200, 3900, step=timedelta(minutes=5))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 1200, 3900)
        self.assertEqual(set(self.sessions()), {"prior"})
        (record,) = self.sessions().values()
        # 1000 already recorded + the 200 drawn since that close.
        self.assertAlmostEqual(record["wh"], 1200.0)
        self.assertEqual(record["counter_close_wh"], 1200.0)
        self.assertEqual(
            [entry["wh"] for entry in record["intervals"]], [1000.0, 200.0]
        )
        (line,) = self.continued_lines(log)
        self.assertIn("from 1000 Wh", line)
        self.assertIn("wh 1000 -> 1200", line)

    def test_an_observed_idle_clear_is_not_fused_across_the_regrown_epoch(self):
        # The document records 600 Wh. The bridge reboots idle and the charger
        # reports its counter *cleared* (0 Wh) on live connected polls -- this
        # tracker's own evidence of a new epoch. The next block's first reading
        # (800 Wh) is already above the old close because the counter regrew
        # while the bridge was down, so the direction test alone would call it
        # a continuation and fuse the whole new epoch into the old document:
        # 600 + (1000 - 600) = 1000, dropping 600 Wh of genuinely new energy.
        # A live reading below the previous close is a boundary the tracker
        # watched, so F2 must not cross it.
        self.db.data["sessions"] = {
            "prior": {
                "started_at": self.now - timedelta(seconds=3000),
                "ended_at": self.now,
                "wh": 600.0,
                "elapsed": 3000,
                "counter_close_wh": 600.0,
                "intervals": [
                    {
                        "started_at": self.now - timedelta(seconds=3000),
                        "ended_at": self.now,
                        "wh": 600.0,
                    }
                ],
            }
        }
        self.restart(1, 0, 0)
        self.tick(1, 0, 0, step=timedelta(minutes=1))
        self.tick(1, 0, 0, step=timedelta(minutes=1))
        self.tick(3, 800, 0, step=timedelta(minutes=25))
        self.tick(3, 1000, 300, step=timedelta(minutes=5))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 1000, 300, vehicle=0)
        self.assertEqual(self.continued_lines(log), [])
        self.assertEqual(len(self.sessions()), 2)
        self.assertEqual(
            sorted(record["wh"] for record in self.sessions().values()),
            [600.0, 1000.0],
        )
        self.assertAlmostEqual(
            sum(record["wh"] for record in self.sessions().values()), 1600.0
        )
        self.assertEqual(self.sessions()["prior"]["wh"], 600.0)

    def test_a_malformed_prior_close_takes_the_legacy_path(self):
        # A non-number, NaN, a negative and a bool are all unknown, never a
        # baseline (#245): each keeps today's decision (max) and raises nothing.
        for label, value in {
            "a string": "garbage",
            "NaN": float("nan"),
            "a negative figure": -1.0,
            "a bool": True,
        }.items():
            with self.subTest(label):
                self.db = FakeDB()
                self.tracker = bridge.StatusTracker(self.db)
                self.now = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
                self.mono = 1000.0
                self.boot = 5000.0
                self.db.data["sessions"] = {
                    "prior": {
                        "started_at": self.now - timedelta(hours=1),
                        "ended_at": self.now,
                        "wh": 5000.0,
                        "elapsed": 3600,
                        "counter_close_wh": value,
                    }
                }
                self.restart(1, 4000, 3600)
                self.tick(3, 4000, 3600)
                self.tick(3, 6000, 7200, step=timedelta(hours=1))
                with mock.patch.object(bridge, "log") as log:
                    self.tick(1, 6000, 7200)
                self.assertEqual(set(self.sessions()), {"prior"})
                (record,) = self.sessions().values()
                self.assertAlmostEqual(record["wh"], 6000.0)
                self.assertEqual(self.continued_lines(log), [])

    # -- #245 PR-2: the carried/vouched block in the continuation rule ------

    def scoped_continuation(self, stop_energy=12000):
        """A 3500 Wh carried prior (close 9500) continued by a 2500 Wh block.

        Writes one document of ``wh`` 6000 with close 12000 and intervals
        ``[3500, 2500]`` -- the carried baseline counted once. ``stop_energy``
        is what the closing tick reports: the firmware may zero
        ``session_energy`` on that payload alone.
        """
        self.db.data["sessions"] = {
            "prior": {
                "started_at": self.now - timedelta(hours=1),
                "ended_at": self.now,
                "wh": 3500.0,
                "elapsed": 3600,
                "counter_close_wh": 9500.0,
                "intervals": [
                    {
                        "started_at": self.now - timedelta(hours=1),
                        "ended_at": self.now,
                        "wh": 3500.0,
                    }
                ],
            }
        }
        self.restart(1, 9500, 3600)
        self.tick(3, 9500, 3600)
        self.tick(3, 12000, 7200, step=timedelta(hours=2))
        self.tick(1, stop_energy, 7200)
        (document,) = self.sessions().values()
        self.assertAlmostEqual(document["wh"], 6000.0)
        return document

    def test_a_zero_growth_resume_keeps_the_scoped_continuation(self):
        # The carried block's own wh (6000) sits below its close (12000), and
        # a plain pause/resume adds no counter energy. The continuation rule
        # applies to that carried block too, so the document stays 6000 rather
        # than the legacy max re-instating the block's raw 12000 -- the very
        # baseline the first continuation removed.
        self.scoped_continuation()
        self.tick(3, 12000, 7200, step=timedelta(minutes=10))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 12000, 7200, step=timedelta(minutes=10))
        self.assertEqual(len(self.sessions()), 1)
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 6000.0)
        self.assertEqual(record["counter_close_wh"], 12000.0)
        self.assertEqual(
            [entry["wh"] for entry in record["intervals"]], [3500.0, 2500.0]
        )
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in record["intervals"]), record["wh"]
        )
        (line,) = self.continued_lines(log)
        self.assertIn("from 12000 Wh", line)
        self.assertIn("(0 Wh since that close)", line)
        self.assertIn("wh 6000 -> 6000", line)

    def test_a_small_resume_growth_after_a_scoped_continuation_adds_only_it(self):
        # 600 Wh drawn after the pause: 6000 + 600, not the block's 12600.
        self.scoped_continuation()
        self.tick(3, 12000, 7200, step=timedelta(minutes=10))
        self.tick(3, 12600, 7500, step=timedelta(minutes=5))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 12600, 7500, step=timedelta(minutes=10))
        self.assertEqual(len(self.sessions()), 1)
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 6600.0)
        self.assertEqual(record["counter_close_wh"], 12600.0)
        self.assertEqual(
            [entry["wh"] for entry in record["intervals"]], [3500.0, 2500.0, 600.0]
        )
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in record["intervals"]), record["wh"]
        )
        (line,) = self.continued_lines(log)
        self.assertIn("(600 Wh since that close)", line)
        self.assertIn("wh 6000 -> 6600", line)

    def test_a_zeroed_stop_tick_does_not_arm_the_clear_veto(self):
        # The firmware may zero session_energy on the end-of-charge payload
        # alone. One low reading is not the two consecutive sub-close polls
        # (#240's convention) a watched clear needs, so the zero-growth resume
        # after a zeroed pause still continues at 6000 instead of falling to
        # the legacy max's 12000.
        self.scoped_continuation(stop_energy=0)
        (scoped,) = self.sessions().values()
        self.assertAlmostEqual(scoped["wh"], 6000.0)
        self.assertEqual(scoped["counter_close_wh"], 12000.0)
        self.tick(3, 12000, 7200, step=timedelta(minutes=10))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 12000, 7200, step=timedelta(minutes=10))
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 6000.0)
        self.assertEqual(record["counter_close_wh"], 12000.0)
        self.assertEqual(
            [entry["wh"] for entry in record["intervals"]], [3500.0, 2500.0]
        )
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in record["intervals"]), record["wh"]
        )
        (line,) = self.continued_lines(log)
        self.assertIn("(0 Wh since that close)", line)

    def test_a_late_first_live_reading_is_the_blocks_opening(self):
        # The bridge restarts idle, so no seed opens the block, then a charging
        # tick with no session_energy opens it before any live counter. The
        # first usable live reading is the block's opening evidence: without it
        # the continuation falls back to the charger's full cumulative (12500)
        # instead of the 500 Wh drawn since the previous document's close.
        self.scoped_continuation()
        self.restart(1, 12000, 7200)
        self.tick(3, None, 7200)  # opens the block with no usable reading
        self.tick(3, 12500, 7500)  # first usable live counter
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 12500, 7500)
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 6500.0)
        self.assertEqual(record["counter_close_wh"], 12500.0)
        (line,) = self.continued_lines(log)
        self.assertIn("block opened 12500 Wh and closed 12500 Wh", line)
        self.assertIn("(500 Wh since that close)", line)

    def test_a_seeded_opening_yields_to_the_first_live_reading(self):
        # Boot mid-charge on a stale 11500 Wh seed; the first live charging
        # tick reports no counter, so the seed would be the block's opening.
        # The later live 12500 is the live opening: 6000 + (12500 - 12000),
        # with the seed's step trimmed to the 500 Wh drawn past the close.
        self.scoped_continuation()
        self.restart(3, 11500, 7200)
        self.tick(3, None, 7200)  # opens the block on the inherited seed
        self.tick(3, 12500, 7500)  # first usable live counter
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 12500, 7500)
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 6500.0)
        self.assertEqual(record["counter_close_wh"], 12500.0)
        self.assertEqual(
            [entry["wh"] for entry in record["intervals"]], [3500.0, 2500.0, 500.0]
        )
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in record["intervals"]), record["wh"]
        )
        (line,) = self.continued_lines(log)
        self.assertIn("block opened 12500 Wh and closed 12500 Wh", line)
        self.assertIn("stale seed step trimmed by 500 Wh", line)

    def seed_only_block(self, seed):
        """Boot on ``seed``, open a counter-less block, close it unresolved.

        The seed is at or above the previous document's 12000 Wh close and no
        usable live counter ever arrives: the seed is the only opening evidence
        the block has. Returns the merged document and the close tick's log.
        """
        self.scoped_continuation()
        self.restart(3, seed, 7200)
        self.tick(3, None, 7200)  # opens the block on the seed, no live counter
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, seed, 7300)
        (record,) = self.sessions().values()
        return record, log

    def test_a_seed_only_block_above_the_close_keeps_the_continuation(self):
        # The seed alone sits above the previous document's close (13000 >
        # 12000) and no live reading arrives before the close. The seed is
        # still the block's opening for the direction test, so the record
        # continues at 6000 + (13000 - 12000): the legacy max would write the
        # charger's raw 13000 and re-instate the carried baseline F2 removed.
        record, log = self.seed_only_block(13000)
        self.assertAlmostEqual(record["wh"], 7000.0)
        self.assertEqual(record["counter_close_wh"], 13000.0)
        (line,) = self.continued_lines(log)
        self.assertIn("block opened 13000 Wh and closed 13000 Wh", line)
        self.assertIn("(1000 Wh since that close)", line)

    def test_a_seed_only_block_at_the_close_keeps_the_continuation(self):
        # The seed equals the previous close (12000) and no live reading
        # arrives: the direction test still licenses the continuation, and a
        # zero-growth block leaves the document at its 6000 Wh rather than
        # jumping to the charger's raw 12000.
        record, log = self.seed_only_block(12000)
        self.assertAlmostEqual(record["wh"], 6000.0)
        self.assertEqual(record["counter_close_wh"], 12000.0)
        (line,) = self.continued_lines(log)
        self.assertIn("block opened 12000 Wh and closed 12000 Wh", line)
        self.assertIn("(0 Wh since that close)", line)

    def test_a_zero_growth_resume_after_a_raise_keeps_the_raised_continuation(self):
        # Row 5's mirror: the raised prior (wh 16673.6263, close 15785.94) is
        # continued by 100 Wh, then a pause/resume adds another 100. The second
        # continuation adds to 16773.6263 rather than max keeping it, so the
        # document ends at 16873.6263 with its intervals summing to it.
        self.db.data["sessions"] = {
            "prior": {
                "started_at": self.now - timedelta(seconds=33000),
                "ended_at": self.now,
                "wh": 16673.6263,
                "elapsed": 33000,
                "counter_close_wh": 15785.94,
                "intervals": [
                    {
                        "started_at": self.now - timedelta(seconds=33000),
                        "ended_at": self.now,
                        "wh": 16673.6263,
                    }
                ],
            }
        }
        self.restart(1, 15785.94, 33000)
        self.tick(3, 15785.94, 33600)
        self.tick(3, 15885.94, 33600, step=timedelta(minutes=4))
        self.tick(1, 15885.94, 33600)
        (continued,) = self.sessions().values()
        self.assertAlmostEqual(continued["wh"], 16773.6263)
        self.tick(3, 15885.94, 33600, step=timedelta(minutes=10))
        self.tick(3, 15985.94, 34200, step=timedelta(minutes=10))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 15985.94, 34200)
        self.assertEqual(len(self.sessions()), 1)
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 16873.6263)
        self.assertEqual(record["counter_close_wh"], 15985.94)
        self.assertEqual(
            [entry["wh"] for entry in record["intervals"]],
            [16673.6263, 100.0, 100.0],
        )
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in record["intervals"]), record["wh"]
        )
        (line,) = self.continued_lines(log)
        self.assertIn("wh 16773.6 -> 16873.6", line)

    def test_a_rejected_step_inside_a_carried_resume_keeps_the_accepted_basis(self):
        # A carried replug writes its own first block (1000 Wh, close 7000);
        # a pause, then a resume whose 7000 -> 8000 jump the allowance rejects
        # (1000 Wh in 10 s, 119 Wh deliverable) while the counter stays elevated
        # through the close, then 8000 -> 8010 which the tracker accepts. The
        # raw continuation delta (8010 - 7000 = 1010) would re-admit exactly the
        # jump the accumulation dropped, so the block keeps the legacy accepted
        # basis: max(1000, 1010) = 1010, intervals [1000, 10] summing to it,
        # and no counter-continued line.
        self.tick(3, 0, 0)
        self.tick(3, 6000, 3600, step=timedelta(hours=1))
        self.tick(1, 6000, 3600, vehicle=0)
        self.tick(1, 6000, 3600, vehicle=0, step=timedelta(seconds=60))
        (prior,) = self.sessions().values()
        self.assertAlmostEqual(prior["wh"], 6000.0)
        self.assertEqual(prior["counter_close_wh"], 6000.0)
        # Carried replug across the witnessed disconnect: 6000 -> 7000 is the
        # boundary step, accepted because the outage covers it.
        self.tick(3, 7000, 3600, step=timedelta(minutes=20))
        self.tick(1, 7000, 3600, step=timedelta(minutes=1))
        first, replug = sorted(
            self.sessions().values(), key=lambda record: record["ended_at"]
        )
        self.assertAlmostEqual(first["wh"], 6000.0)
        self.assertAlmostEqual(replug["wh"], 1000.0)
        self.assertEqual(replug["counter_close_wh"], 7000.0)
        # Pause, resume, and drop the impossible 1000 Wh jump, then accept 10.
        self.tick(3, 7000, 3600, step=timedelta(minutes=10))
        self.tick(3, 8000, 3610, step=timedelta(seconds=10))
        self.tick(3, 8010, 3620, step=timedelta(seconds=10))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 8010, 3620, step=timedelta(seconds=10))
        self.assertEqual(len(self.sessions()), 2)
        (record,) = [
            value for value in self.sessions().values() if value["wh"] != 6000.0
        ]
        self.assertAlmostEqual(record["wh"], 1010.0)
        self.assertEqual(record["counter_close_wh"], 8010.0)
        self.assertEqual([entry["wh"] for entry in record["intervals"]], [1000.0, 10.0])
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in record["intervals"]), record["wh"]
        )
        self.assertEqual(self.continued_lines(log), [])

    def test_a_rejected_opening_tick_on_a_carried_resume_keeps_the_accepted_basis(
        self,
    ):
        # The same carried-replug shape as above, but the impossible jump lands
        # on the block's *opening* tick: a one-minute pause, then 7000 -> 8000
        # (+10 s) is 1000 Wh in 70 s against a 536 Wh allowance and is dropped
        # while the block opens. The per-block fact must survive that tick, or
        # the raw continuation delta (8010 - 7000 = 1010) re-admits the jump
        # the accumulation excluded and writes 2010 for the accepted 1010.
        self.tick(3, 0, 0)
        self.tick(3, 6000, 3600, step=timedelta(hours=1))
        self.tick(1, 6000, 3600, vehicle=0)
        self.tick(1, 6000, 3600, vehicle=0, step=timedelta(seconds=60))
        (prior,) = self.sessions().values()
        self.assertAlmostEqual(prior["wh"], 6000.0)
        self.assertEqual(prior["counter_close_wh"], 6000.0)
        # Carried replug across the witnessed disconnect: 6000 -> 7000 is the
        # boundary step, accepted because the outage covers it.
        self.tick(3, 7000, 3600, step=timedelta(minutes=20))
        # A short pause closes that block, so the resume below opens a new one.
        self.tick(1, 7000, 3600, step=timedelta(minutes=1))
        ordered = sorted(self.sessions().items(), key=lambda item: item[1]["ended_at"])
        (_, first), (replug_id, replug) = ordered
        self.assertAlmostEqual(first["wh"], 6000.0)
        self.assertEqual(first["counter_close_wh"], 6000.0)
        self.assertAlmostEqual(replug["wh"], 1000.0)
        self.assertEqual(replug["counter_close_wh"], 7000.0)
        # The opening tick itself carries the rejected step.
        self.tick(3, 8000, 3610, step=timedelta(seconds=10))
        self.assertIs(self.tracker.block_step_rejected, True)
        self.tick(3, 8010, 3620, step=timedelta(seconds=10))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 8010, 3620, step=timedelta(seconds=10))
        self.assertIs(self.tracker.block_step_rejected, False)
        self.assertEqual(len(self.sessions()), 2)
        merged = self.sessions()[replug_id]
        self.assertAlmostEqual(merged["wh"], 1010.0)
        self.assertEqual(merged["counter_close_wh"], 8010.0)
        self.assertEqual([entry["wh"] for entry in merged["intervals"]], [1000.0, 10.0])
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in merged["intervals"]), merged["wh"]
        )
        self.assertEqual(self.continued_lines(log), [])

    def test_a_witnessed_carried_replug_after_a_scoped_continuation_still_splits(self):
        # The replug is observed (two absent ticks) and the charger did not
        # clear its counter, so the new plug-in is a different session: its own
        # document holds its own 500 Wh growth, and the scoped 6000 is
        # untouched. The continuation rule never reaches it.
        self.scoped_continuation()
        self.tick(1, 12000, 7200, vehicle=0, step=timedelta(minutes=1))
        self.tick(1, 12000, 7200, vehicle=0, step=timedelta(minutes=1))  # gone
        self.tick(3, 12000, 0, step=timedelta(minutes=30))  # carried replug
        self.tick(3, 12500, 300, step=timedelta(minutes=5))
        self.tick(1, 12500, 300, vehicle=0, step=timedelta(minutes=1))
        self.assertEqual(len(self.sessions()), 2)
        first, second = sorted(
            self.sessions().values(), key=lambda record: record["ended_at"]
        )
        self.assertAlmostEqual(first["wh"], 6000.0)
        self.assertAlmostEqual(second["wh"], 500.0)
        self.assertEqual(second["counter_close_wh"], 12500.0)
        self.assertAlmostEqual(first["wh"] + second["wh"], 6500.0)

    def test_a_cleared_replug_after_a_scoped_continuation_still_splits(self):
        # The counter is cleared while the vehicle is away: the new plug-in's
        # own 600 Wh is its own document beside the scoped 6000.
        self.scoped_continuation()
        self.tick(1, 0, 7200, vehicle=0, step=timedelta(minutes=1))
        self.tick(1, 0, 7200, vehicle=0, step=timedelta(minutes=1))  # gone
        self.tick(3, 0, 0, step=timedelta(minutes=30))
        self.tick(3, 600, 300, step=timedelta(minutes=5))
        self.tick(1, 600, 300, vehicle=0, step=timedelta(minutes=1))
        self.assertEqual(len(self.sessions()), 2)
        first, second = sorted(
            self.sessions().values(), key=lambda record: record["ended_at"]
        )
        self.assertAlmostEqual(first["wh"], 6000.0)
        self.assertAlmostEqual(second["wh"], 600.0)
        self.assertAlmostEqual(first["wh"] + second["wh"], 6600.0)

    def test_a_scoped_prior_without_provenance_keeps_the_legacy_decision(self):
        # The discriminator: the same carried prior with the field removed is
        # unknown, so the legacy max writes the block's raw 12000 and no
        # continuation line is logged.
        self.db.data["sessions"] = {
            "prior": {
                "started_at": self.now - timedelta(hours=1),
                "ended_at": self.now,
                "wh": 3500.0,
                "elapsed": 3600,
                "intervals": [
                    {
                        "started_at": self.now - timedelta(hours=1),
                        "ended_at": self.now,
                        "wh": 3500.0,
                    }
                ],
            }
        }
        self.restart(1, 9500, 3600)
        self.tick(3, 9500, 3600)
        self.tick(3, 12000, 7200, step=timedelta(hours=2))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 12000, 7200)
        self.assertEqual(set(self.sessions()), {"prior"})
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 12000.0)
        self.assertEqual(record["counter_close_wh"], 12000.0)
        self.assertEqual(self.continued_lines(log), [])

    def watched_clear_with_the_vehicle_present(self, provenance):
        """A live clear, a regrown epoch, then a close with the car connected."""
        self.db = FakeDB()
        self.tracker = bridge.StatusTracker(self.db)
        self.now = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
        self.mono = 1000.0
        self.boot = 5000.0
        prior = {
            "started_at": self.now - timedelta(seconds=3000),
            "ended_at": self.now,
            "wh": 600.0,
            "elapsed": 3000,
            "counter_close_wh": 600.0,
            "intervals": [
                {
                    "started_at": self.now - timedelta(seconds=3000),
                    "ended_at": self.now,
                    "wh": 600.0,
                }
            ],
        }
        if not provenance:
            prior.pop("counter_close_wh")
        self.db.data["sessions"] = {"prior": prior}
        self.restart(1, 0, 0)
        self.tick(1, 0, 0, step=timedelta(minutes=1))
        self.tick(1, 0, 0, step=timedelta(minutes=1))
        self.tick(3, 800, 0, step=timedelta(minutes=25))
        self.tick(3, 1000, 3600, step=timedelta(minutes=5))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 1000, 3600)
        cleared_lines = [
            call.args[0]
            for call in log.call_args_list
            if "counter cleared" in call.args[0]
        ]
        return self.sessions(), cleared_lines, self.continued_lines(log)

    def test_a_watched_clear_with_the_vehicle_present_fuses_the_epoch(self):
        # Two idle 0 Wh polls are the two-reading witness, and the block's
        # first charging reading (800) is above the prior's stored close, so
        # the direction test alone calls it a continuation. #245 PR-3's policy
        # owns that boundary now: the witness decides it, and because the block
        # overlaps the prior document (its `elapsed` reaches back across the
        # idle polls) the cleared epoch fuses -- 600 + 1000 = 1600, the earlier
        # figure counted once, its 200 Wh interval kept. The field-popped twin
        # has no readable close, so nothing can decide and the legacy max
        # writes 1000: that is the pre-#245 shape, where the earlier figure is
        # dropped.
        cleared, cleared_lines, cleared_continued = (
            self.watched_clear_with_the_vehicle_present(True)
        )
        legacy, legacy_lines, legacy_continued = (
            self.watched_clear_with_the_vehicle_present(False)
        )
        self.assertEqual(len(cleared), 1)
        (record,) = cleared.values()
        self.assertAlmostEqual(record["wh"], 1600.0)
        self.assertEqual(record["counter_close_wh"], 1000.0)
        # The block's first charging reading (800) is its baseline, so the
        # interval list is short by that observation -- `wh` is the fused
        # figure and no earlier epoch sits beside it.
        self.assertEqual([entry["wh"] for entry in record["intervals"]], [600.0, 200.0])
        self.assertNotAlmostEqual(
            record["wh"],
            record["intervals"][-1]["wh"],
            places=6,
            msg=f"epoch-only wh {record['wh']} beside intervals {record['intervals']}",
        )
        (line,) = cleared_lines
        self.assertIn("counter cleared from 600 Wh", line)
        self.assertIn("block opened 800 Wh and closed 1000 Wh", line)
        self.assertIn("fused into the previous document (wh 600 -> 1600 Wh)", line)
        self.assertEqual(cleared_continued, [])
        self.assertEqual(len(legacy), 1)
        (legacy_record,) = legacy.values()
        self.assertAlmostEqual(legacy_record["wh"], 1000.0)
        self.assertEqual(legacy_lines, [])
        self.assertEqual(legacy_continued, [])

    def test_a_seed_derived_opening_does_not_confirm_the_close(self):
        # The tracked replay: state 3 seeded at 800, the first live tick
        # carries no usable session_energy, so interval_energy (and therefore
        # block_open_wh) is still the seed. That opening is no live
        # confirmation, so the stored close (1000) must not move back to 800 --
        # which would hand the next continuation a baseline 200 Wh below energy
        # the document already holds.
        self.db.data["sessions"] = {
            "prior": {
                "started_at": self.now - timedelta(hours=1),
                "ended_at": self.now,
                "wh": 1000.0,
                "elapsed": 3600,
                "counter_close_wh": 1000.0,
                "intervals": [
                    {
                        "started_at": self.now - timedelta(hours=1),
                        "ended_at": self.now,
                        "wh": 1000.0,
                    }
                ],
            }
        }
        self.restart(3, 800, 3600)
        self.tick(3, None, 3600, step=timedelta(seconds=10))
        self.tick(1, 1000, 3600, step=timedelta(seconds=10))
        (replayed,) = self.sessions().values()
        self.assertAlmostEqual(replayed["wh"], 1000.0)
        self.assertEqual(replayed["counter_close_wh"], 1000.0)
        self.restart(1, 1000, 3600)
        self.tick(3, 1000, 3600, step=timedelta(seconds=30))
        self.tick(3, 1200, 3900, step=timedelta(minutes=5))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 1200, 3900)
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 1200.0)
        self.assertEqual(record["counter_close_wh"], 1200.0)
        self.assertEqual(
            [entry["wh"] for entry in record["intervals"]], [1000.0, 200.0]
        )
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in record["intervals"]), record["wh"]
        )
        (line,) = self.continued_lines(log)
        self.assertIn("from 1000 Wh", line)

    def test_an_equal_opening_live_reading_confirms_the_close(self):
        # Prior 1000/1000; restart with a charging seed 800, but the first live
        # charging tick reports the same 800, then 900, and the block closes at
        # 900. The opening equals the seed, yet a live tick supplied it, so the
        # close is this document's own: 900, not the earlier 1000. Since PR-3
        # that live 800 is also *below* the stored close, so the block is a
        # cleared epoch (contiguous, so fused): its 900 Wh is new energy on top
        # of the previous document's 1000. The next 900 -> 980 continuation
        # then adds the 80 Wh measured after that close.
        self.db.data["sessions"] = {
            "prior": {
                "started_at": self.now - timedelta(hours=1),
                "ended_at": self.now,
                "wh": 1000.0,
                "elapsed": 3600,
                "counter_close_wh": 1000.0,
            }
        }
        self.restart(3, 800, 3600)
        self.tick(3, 800, 3600, step=timedelta(seconds=30))
        self.tick(3, 900, 3900, step=timedelta(minutes=5))
        self.tick(1, 900, 3900)
        (replayed,) = self.sessions().values()
        self.assertAlmostEqual(replayed["wh"], 1900.0)
        self.assertEqual(replayed["counter_close_wh"], 900.0)
        self.restart(1, 900, 3900)
        self.tick(3, 900, 3900, step=timedelta(seconds=30))
        self.tick(3, 980, 3900, step=timedelta(minutes=5))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 980, 3900)
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 1980.0)
        self.assertEqual(record["counter_close_wh"], 980.0)
        (line,) = self.continued_lines(log)
        self.assertIn("from 900 Wh", line)
        self.assertIn("wh 1900 -> 1980", line)

    def test_the_unconfirmed_close_guard_reads_the_openings_provenance(self):
        # A block that booted in state 3 has a seed; the close is unconfirmed
        # only when no live tick supplied the opening. Equality of the value is
        # not the test -- a live opening can equal the seed.
        self.assertIs(status_tracker._seeded_close_unconfirmed(None, False), False)
        self.assertIs(status_tracker._seeded_close_unconfirmed(None, True), False)
        self.assertIs(status_tracker._seeded_close_unconfirmed(800, False), True)
        self.assertIs(status_tracker._seeded_close_unconfirmed(800, True), False)


class SessionProvenanceTests(unittest.TestCase):
    """The #245 restart-position matrix and the cross-document energy invariant.

    A class of its own (its own ``setUp``/``tick``/``sessions``, copied from
    ``IntervalTests``) so the acceptance suite runs independently of the
    parent's fixtures -- a partial matrix passing its own tests is exactly how
    the abandoned coverage floor reached three blocked review rounds (#244).
    Every row asserts the document count, the id set, each document's ``wh``,
    the close a continuation carries, the start a continuation or a split
    claims, and the total across the run; a split that duplicates energy fails
    even when each document looks valid.

    The cleared-epoch policy (#245 PR-3) is the owner's recorded decision: the
    one boundary the stored evidence cannot prove (a counter cleared at an
    unobserved plug-in boundary vs a mid-plug-in firmware clear) is its own
    document. ``status_tracker.cleared_epoch_policy()`` is the one named place
    it is decided, and its pin below makes a flip a deliberate, reviewed change.
    """

    def setUp(self):
        self.db = FakeDB()
        self.tracker = bridge.StatusTracker(self.db)
        self.now = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
        self.mono = 1000.0
        self.boot = 5000.0
        self._reset_world()

    def tick(
        self,
        state,
        energy,
        elapsed,
        vehicle=1,
        step=timedelta(minutes=20),
        tracker=None,
        mono_step=None,
        boot_step=None,
    ):
        """One status tick ``step`` later (see ``IntervalTests.tick``)."""
        self.now += step
        self.mono += (mono_step if mono_step is not None else step).total_seconds()
        self.boot += (boot_step if boot_step is not None else step).total_seconds()
        with (
            mock.patch.object(bridge, "_utcnow", return_value=self.now),
            mock.patch.object(bridge.time, "monotonic", return_value=self.mono),
            mock.patch.object(
                bridge.time, "clock_gettime", return_value=self.boot, create=True
            ),
        ):
            (tracker or self.tracker).observe(
                {
                    "state": state,
                    "session_energy": energy,
                    "elapsed": elapsed,
                    "vehicle": vehicle,
                }
            )
        return self.now

    def sessions(self):
        return self.db.data.get("sessions", {})

    def restart(self, state, energy, elapsed, total_energy=20.0):
        """Restart the bridge, seeding the tracker from status/current."""
        self.db.data["status"] = {
            "current": {
                "state": state,
                "session_energy": energy,
                "elapsed": elapsed,
                "total_energy": total_energy,
            }
        }
        self.tracker = bridge.StatusTracker(self.db)
        self.assertTrue(self.tracker.seed())
        return self.tracker

    def block_one(self):
        """Plug-in 1: 0 -> 887.6863 Wh, then unplugged (two absent ticks)."""
        self.tick(3, 0, 0)
        self.tick(3, 887.6863, 1740, step=timedelta(minutes=29))
        self.tick(1, 887.6863, 1740, vehicle=0)
        self.tick(1, 887.6863, 1740, vehicle=0, step=timedelta(seconds=60))
        (document,) = self.sessions().values()
        return document

    def insert_prior(self, *, wh, close, elapsed=3600, intervals=None):
        """One stored session document, ended now, for the stated matrix prior."""
        record = {
            "started_at": self.now - timedelta(seconds=elapsed),
            "ended_at": self.now,
            "wh": wh,
            "elapsed": elapsed,
        }
        if close is not None:
            record["counter_close_wh"] = close
        if intervals is not None:
            record["intervals"] = [
                {
                    "started_at": self.now - timedelta(seconds=elapsed),
                    "ended_at": self.now,
                    "wh": entry,
                }
                for entry in intervals
            ]
        self.db.data.setdefault("sessions", {})["prior"] = record
        return record

    def continued_lines(self, log):
        return [
            call.args[0]
            for call in log.call_args_list
            if "counter continued" in call.args[0]
        ]

    def cleared_lines(self, log):
        return [
            call.args[0]
            for call in log.call_args_list
            if "counter cleared" in call.args[0]
        ]

    def assert_not_epoch_only(self, record):
        """#242's shape: no document's wh is its last interval beside an earlier."""
        intervals = record.get("intervals") or []
        if len(intervals) > 1:
            self.assertNotAlmostEqual(
                record["wh"],
                intervals[-1]["wh"],
                places=6,
                msg=f"epoch-only wh {record['wh']} beside intervals {intervals}",
            )

    def assert_intervals_sum_to_wh(self, record):
        intervals = record.get("intervals") or []
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in intervals), record["wh"], places=6
        )

    def total_wh(self):
        return sum(record["wh"] for record in self.sessions().values())

    # -- the policy pin ----------------------------------------------------

    def test_the_cleared_epoch_policy_is_the_recorded_split(self):
        # The owner's decision (PLAN §1/§9): an unobserved cleared boundary is
        # its own document. A flip is a deliberate one-line change to the
        # constant, and this test makes that change loud rather than silent.
        self.assertEqual(status_tracker.CLEARED_EPOCH_POLICY, "split")
        self.assertEqual(status_tracker.cleared_epoch_policy(), "split")

    # -- the arbiter's restart-position matrix -----------------------------

    def test_row_1_a_boot_in_the_idle_gap_splits_the_cleared_epoch(self):
        # Position 1: the boot sees 0 in the idle gap, then block 2's first
        # positive sample (20) sits below the previous close and grows to the
        # drawn 15,285.94 Wh: a *new* epoch. The zero alone is no proof (the
        # firmware can zero one payload), the positive sample below the close
        # is. Split: the two documents' total is the energy actually drawn.
        self.block_one()
        prior_id, prior = next(iter(self.sessions().items()))
        self.tick(1, 887.6863, 1740, step=timedelta(hours=20))
        self.restart(1, 0, 0)
        self.tick(3, 0, 0)
        self.tick(3, 20, 15, step=timedelta(seconds=15))
        self.tick(3, 15285.94, 29809, step=timedelta(hours=2))
        with mock.patch.object(bridge, "log") as log:
            ended = self.tick(1, 15285.94, 29809)
        new_id = str(int((ended - timedelta(seconds=29809)).timestamp()))
        self.assertEqual(set(self.sessions()), {prior_id, new_id})
        first, second = (
            record
            for _, record in sorted(
                self.sessions().items(), key=lambda item: item[1]["started_at"]
            )
        )
        self.assertAlmostEqual(first["wh"], 887.6863)
        self.assertEqual(first["counter_close_wh"], 887.6863)
        self.assertEqual(first["started_at"], prior["started_at"])
        self.assertEqual(first["elapsed"], 1740)
        self.assertAlmostEqual(second["wh"], 15285.94)
        self.assertEqual(second["counter_close_wh"], 15285.94)
        self.assertEqual(second["started_at"], ended - timedelta(seconds=29809))
        self.assertEqual(second["elapsed"], 29809)
        self.assert_intervals_sum_to_wh(second)
        self.assertAlmostEqual(self.total_wh(), 16173.6263)
        # The decision line names the document it was compared against; the
        # following "session recorded" line names the split's new id.
        (line,) = self.cleared_lines(log)
        self.assertIn(f"session {prior_id}", line)
        self.assertIn("counter cleared from 887.686 Wh", line)
        self.assertIn("block opened 20 Wh and closed 15285.9 Wh", line)
        self.assertIn("split into a new document", line)

    def test_row_2_a_fresh_seed_at_the_opening_starts_its_own_document(self):
        # Position 2: a *fresh* state 3 / 0 seed at block 2's opening (first
        # live reading 20) is the #242 epoch-only shape's own scenario. It must
        # not write one document whose wh is only the later epoch.
        self.block_one()
        prior_id, prior = next(iter(self.sessions().items()))
        self.tick(1, 887.6863, 1740, step=timedelta(hours=20))
        self.restart(3, 0, 0)
        self.tick(3, 20, 15, step=timedelta(seconds=15))
        self.tick(3, 15285.94, 29809, step=timedelta(hours=2))
        with mock.patch.object(bridge, "log") as log:
            ended = self.tick(1, 15285.94, 29809)
        new_id = str(int((ended - timedelta(seconds=29809)).timestamp()))
        self.assertEqual(set(self.sessions()), {prior_id, new_id})
        first, second = (
            record
            for _, record in sorted(
                self.sessions().items(), key=lambda item: item[1]["started_at"]
            )
        )
        self.assertAlmostEqual(first["wh"], 887.6863)
        self.assertAlmostEqual(second["wh"], 15285.94)
        self.assertEqual(second["counter_close_wh"], 15285.94)
        self.assertEqual(second["started_at"], ended - timedelta(seconds=29809))
        self.assertAlmostEqual(self.total_wh(), 16173.6263)
        for record in self.sessions().values():
            self.assert_not_epoch_only(record)
        self.assert_intervals_sum_to_wh(second)
        self.assertEqual(len(self.cleared_lines(log)), 1)

    def test_row_3_a_mid_block_restart_continues_the_same_epoch(self):
        # Position 3: the repaired prior (wh 16173.6263, close 15285.94) then a
        # restart mid-block 3 after 300 Wh. F2: one document, the exact total.
        prior = self.insert_prior(
            wh=16173.6263, close=15285.94, elapsed=33000, intervals=[16173.6263]
        )
        self.tick(3, 15285.94, 30000)
        self.tick(3, 15585.94, 33600, step=timedelta(hours=1))
        self.restart(3, 15585.94, 33600)
        self.tick(3, 15785.94, 34800, step=timedelta(minutes=20))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 15785.94, 34800)
        self.assertEqual(set(self.sessions()), {"prior"})
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 16673.6263)
        self.assertEqual(record["counter_close_wh"], 15785.94)
        # A continuation keeps the earlier start and the longer timer.
        self.assertEqual(record["started_at"], prior["started_at"])
        self.assertEqual(record["elapsed"], 34800)
        self.assertAlmostEqual(self.total_wh(), 16673.6263)
        self.assertEqual(len(self.continued_lines(log)), 1)
        self.assertEqual(self.cleared_lines(log), [])

    def test_row_4_a_boot_in_the_gap_continues_the_same_epoch(self):
        # Position 4: the block-3 boot opens *at* the stored close (equal), so
        # the counter continued; one document with the exact total.
        prior = self.insert_prior(
            wh=16173.6263, close=15285.94, elapsed=33000, intervals=[16173.6263]
        )
        self.tick(1, 15285.94, 29809, step=timedelta(hours=20))
        self.restart(1, 15285.94, 29809)
        self.tick(3, 15285.94, 30600)
        self.tick(3, 15785.94, 33000, step=timedelta(hours=1))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 15785.94, 33000)
        self.assertEqual(set(self.sessions()), {"prior"})
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 16673.6263)
        self.assertEqual(record["counter_close_wh"], 15785.94)
        self.assertEqual(record["started_at"], prior["started_at"])
        self.assertEqual(record["elapsed"], 33000)
        self.assertAlmostEqual(self.total_wh(), 16673.6263)
        self.assertEqual(len(self.continued_lines(log)), 1)

    def test_row_5_a_continuation_after_a_raise_adds_the_raw_delta(self):
        # Position 5: one raise later, the prior's wh equals the counter's
        # 16673.6263 while its close is 15785.94; max would lose the 100 Wh.
        prior = self.insert_prior(
            wh=16673.6263, close=15785.94, elapsed=33000, intervals=[16673.6263]
        )
        self.restart(1, 15785.94, 33000)
        self.tick(3, 15785.94, 33600)
        self.tick(3, 15885.94, 33600, step=timedelta(minutes=4))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 15885.94, 33600)
        self.assertEqual(set(self.sessions()), {"prior"})
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 16773.6263)
        self.assertEqual(record["counter_close_wh"], 15885.94)
        self.assertEqual(record["started_at"], prior["started_at"])
        self.assertEqual(record["elapsed"], 33600)
        self.assertAlmostEqual(self.total_wh(), 16773.6263)
        self.assertEqual(len(self.continued_lines(log)), 1)

    def test_row_6_a_fresh_cleared_plug_in_writes_its_own_document(self):
        # Position 6 (W2's shape): a boot before a genuinely new plug-in whose
        # cleared counter draws 600 Wh. The old document holds 1087.6863 Wh and
        # closes at 200; the new block is its own document with its own id,
        # start and timer -- never a merge into the old one.
        prior = self.insert_prior(
            wh=1087.6863, close=200.0, elapsed=3600, intervals=[887.6863, 200.0]
        )
        self.tick(1, 200, 3600, step=timedelta(minutes=1))
        self.restart(1, 0, 0)
        self.tick(3, 0, 0)
        # The zero is ambiguous; the first positive sample below the close
        # (100 < 200) is the block's live opening, and the epoch grows to 600.
        self.tick(3, 100, 100, step=timedelta(seconds=100))
        self.tick(3, 600, 600, step=timedelta(minutes=8, seconds=20))
        with mock.patch.object(bridge, "log") as log:
            ended = self.tick(1, 600, 600)
        new_id = str(int((ended - timedelta(seconds=600)).timestamp()))
        self.assertEqual(set(self.sessions()), {"prior", new_id})
        self.assertEqual(self.sessions()["prior"], prior)
        new = self.sessions()[new_id]
        self.assertAlmostEqual(new["wh"], 600.0)
        self.assertEqual(new["counter_close_wh"], 600.0)
        self.assertEqual(new["started_at"], ended - timedelta(seconds=600))
        self.assertEqual(new["elapsed"], 600)
        self.assertAlmostEqual(self.total_wh(), 1687.6863)
        (line,) = self.cleared_lines(log)
        self.assertIn("session prior", line)
        self.assertIn("counter cleared from 200 Wh", line)
        self.assertIn("block opened 100 Wh and closed 600 Wh", line)
        self.assertIn("split into a new document", line)

    def test_row_7_a_witnessed_replug_stays_a_new_document(self):
        # Position 7: the two absent ticks witness the disconnect, so the #229
        # early return writes the new plug-in's own document (unchanged).
        self.block_one()
        prior_id, prior = next(iter(self.sessions().items()))
        self.tick(3, 0, 0)
        self.tick(3, 500, 300)
        with mock.patch.object(bridge, "log") as log:
            ended = self.tick(1, 500, 300, vehicle=0)
        self.assertEqual(len(self.sessions()), 2)
        new_id = str(int((ended - timedelta(seconds=300)).timestamp()))
        self.assertEqual(set(self.sessions()), {prior_id, new_id})
        self.assertEqual(self.sessions()[prior_id]["started_at"], prior["started_at"])
        self.assertEqual(self.sessions()[prior_id]["counter_close_wh"], 887.6863)
        self.assertAlmostEqual(self.sessions()[new_id]["wh"], 500.0)
        self.assertEqual(self.sessions()[new_id]["counter_close_wh"], 500.0)
        self.assertEqual(
            self.sessions()[new_id]["started_at"], ended - timedelta(seconds=300)
        )
        self.assertEqual(self.cleared_lines(log), [])
        self.assertAlmostEqual(self.total_wh(), 1387.6863)

    def test_row_8_a_boot_on_a_carried_counter_stays_one_document(self):
        # Position 8: the first live reading (900) is above the close, so F2:
        # one document with the exact 16,000 Wh and its documented interval
        # shortfall (the pre-boot 12.3 Wh lives in wh alone).
        self.block_one()
        prior_id, prior = next(iter(self.sessions().items()))
        self.tick(1, 887.6863, 1740, step=timedelta(hours=20))
        self.restart(1, 900, 3600)
        self.tick(3, 900, 3600)
        self.tick(3, 16000, 30000, step=timedelta(hours=2))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 16000, 30000)
        self.assertEqual(set(self.sessions()), {prior_id})
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 16000.0)
        self.assertEqual(record["counter_close_wh"], 16000.0)
        self.assertEqual(record["started_at"], prior["started_at"])
        self.assertEqual(record["elapsed"], 30000)
        self.assertEqual(
            [entry["wh"] for entry in record["intervals"]], [887.6863, 15100.0]
        )
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in record["intervals"]), 15987.6863
        )
        self.assertAlmostEqual(self.total_wh(), 16000.0)
        self.assertEqual(len(self.continued_lines(log)), 1)

    def test_row_9_a_legacy_prior_keeps_the_overshoot_max(self):
        # Position 9, unchanged from main: the previous document has no stored
        # close (unknown, not zero), so the legacy decision stands and its max
        # takes the later 7000 Wh. The #195/#212 reset suites pin the reset-to-0
        # variant of this legacy path.
        self.insert_prior(wh=6000.0, close=None, elapsed=3600)
        self.restart(3, 6500, 7200)
        self.tick(3, 6500, 7200)
        self.tick(3, 7000, 7800)
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 7000, 7800)
        self.assertEqual(set(self.sessions()), {"prior"})
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 7000.0)
        self.assertEqual(record["counter_close_wh"], 7000.0)
        # The legacy test's min/max span: the derived start wins here.
        self.assertEqual(record["started_at"], self.now - timedelta(seconds=7800))
        self.assertAlmostEqual(self.total_wh(), 7000.0)
        self.assertEqual(self.continued_lines(log), [])
        self.assertEqual(self.cleared_lines(log), [])

    def test_row_10_a_stale_seed_on_a_carried_counter_trims_the_step(self):
        # Position 10: the boot's stale 0 seed makes the first step contain the
        # previous document's 887.6863 Wh. F2's raw delta keeps wh exact and
        # the trim keeps the interval list truthful too (no flag).
        self.block_one()
        prior_id, prior = next(iter(self.sessions().items()))
        self.tick(1, 887.6863, 1740, step=timedelta(hours=20))
        self.restart(3, 0, 0)
        self.tick(3, 887.6863, 1740, step=timedelta(seconds=15))
        self.tick(3, 16000, 30000, step=timedelta(hours=2))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 16000, 30000)
        self.assertEqual(set(self.sessions()), {prior_id})
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 16000.0)
        self.assertEqual(record["counter_close_wh"], 16000.0)
        # The continuation keeps the earlier document's start and timer.
        self.assertEqual(record["started_at"], prior["started_at"])
        self.assertEqual(record["elapsed"], 30000)
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in record["intervals"]), 16000.0
        )
        self.assertAlmostEqual(self.total_wh(), 16000.0)
        (line,) = self.continued_lines(log)
        self.assertIn("stale seed step trimmed", line)

    # -- #242 AC1: the two-block cleared-counter scenario ------------------

    def test_242_ac1_a_cleared_block_starts_its_own_document(self):
        # #242 AC1: the plug-in persisted while the counter was cleared, so the
        # second block's first live reading is below the prior's stored close.
        # The stored figure must cover every interval and no document may take
        # the epoch-only shape the live record 1795538823 shows.
        self.block_one()
        prior_id, _ = next(iter(self.sessions().items()))
        self.tick(1, 887.6863, 1740, step=timedelta(hours=20))
        self.restart(3, 0, 0)
        self.tick(3, 20, 15, step=timedelta(seconds=15))
        self.tick(3, 15285.94, 29809, step=timedelta(hours=2))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 15285.94, 29809)
        self.assertEqual(len(self.sessions()), 2)
        self.assertEqual(self.cleared_lines(log) != [], True)
        for doc_id, record in self.sessions().items():
            self.assert_not_epoch_only(record)
            self.assert_intervals_sum_to_wh(record)
        self.assertAlmostEqual(self.total_wh(), 16173.6263)

    def test_242_ac1_a_contiguous_cleared_block_fuses_energy_exactly(self):
        # The contiguous shape (#240's replug inside one window): the block
        # overlaps the prior document, so the two epochs are one record whose
        # wh is the previous figure plus the new epoch's raw close -- energy
        # exact, and still no epoch-only figure.
        prior = self.insert_prior(
            wh=5000.0, close=5000.0, elapsed=3600, intervals=[5000.0]
        )
        self.restart(3, 0, 0)
        self.tick(3, 0, 0, step=timedelta(seconds=20))
        # The zero is ambiguous; the first positive sample below the close
        # (20 < 5000) is the block's live opening, and the epoch grows to 5000.
        self.tick(3, 20, 20, step=timedelta(seconds=20))
        self.tick(3, 5000, 7200, step=timedelta(hours=2))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 5000, 7200, step=timedelta(seconds=20))
        self.assertEqual(set(self.sessions()), {"prior"})
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 10000.0)
        self.assertEqual(record["counter_close_wh"], 5000.0)
        self.assertEqual(record["started_at"], prior["started_at"])
        self.assertEqual(
            [entry["wh"] for entry in record["intervals"]], [5000.0, 5000.0]
        )
        self.assert_intervals_sum_to_wh(record)
        self.assert_not_epoch_only(record)
        self.assertAlmostEqual(self.total_wh(), 10000.0)
        (line,) = self.cleared_lines(log)
        self.assertIn("fused into the previous document", line)

    def test_f1_a_transient_zero_does_not_open_a_cleared_epoch(self):
        # The firmware zeroes session_energy on a single end-of-charge payload,
        # so one genuinely fresh zero in front of a counter that stayed in its
        # epoch is ambiguous, not a boundary. The block's first positive sample
        # (900) is at or above the stored close, so the counter continued: one
        # document holding the exact 16000 Wh. Deciding on the zero would split
        # 887.6863 + 16000 = 16887.6863 and duplicate the prior's figure.
        self.block_one()
        prior_id, prior = next(iter(self.sessions().items()))
        self.tick(1, 887.6863, 1740, step=timedelta(hours=20))
        self.restart(3, 887.6863, 1740)  # boot mid-charge on the carried counter
        self.tick(3, 0, 0)  # one fresh payload reporting 0
        self.tick(3, 900, 60)  # the counter recovers into its own epoch
        self.tick(3, 16000, 30000, step=timedelta(hours=2))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 16000, 30000)
        self.assertEqual(set(self.sessions()), {prior_id})
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 16000.0)
        self.assertEqual(record["counter_close_wh"], 16000.0)
        self.assertEqual(record["started_at"], prior["started_at"])
        self.assertEqual(record["elapsed"], 30000)
        self.assertEqual(self.cleared_lines(log), [])
        self.assertEqual(len(self.continued_lines(log)), 1)
        self.assertAlmostEqual(self.total_wh(), 16000.0)

    def test_f1_a_zero_opened_cleared_epoch_still_splits(self):
        # The #242 shape: the block opens on the cleared counter's zero and its
        # first *positive* sample (20) sits below the stored close, so the new
        # epoch is visible and is its own document. The zero alone decides
        # nothing; the positive reading below the close does.
        self.insert_prior(wh=5000.0, close=5000.0, elapsed=3600, intervals=[5000.0])
        self.restart(1, 0, 0)
        self.tick(1, 0, 0, step=timedelta(minutes=20))
        self.tick(3, 0, 0, step=timedelta(seconds=20))
        self.tick(3, 20, 15, step=timedelta(seconds=15))
        self.tick(3, 8000, 5400, step=timedelta(hours=2))
        with mock.patch.object(bridge, "log") as log:
            ended = self.tick(1, 8000, 5400)
        new_id = str(int((ended - timedelta(seconds=5400)).timestamp()))
        self.assertEqual(set(self.sessions()), {"prior", new_id})
        self.assertAlmostEqual(self.sessions()["prior"]["wh"], 5000.0)
        new = self.sessions()[new_id]
        self.assertAlmostEqual(new["wh"], 8000.0)
        self.assertEqual(new["counter_close_wh"], 8000.0)
        self.assertEqual(new["started_at"], ended - timedelta(seconds=5400))
        self.assertEqual(new["elapsed"], 5400)
        self.assert_intervals_sum_to_wh(new)
        self.assert_not_epoch_only(new)
        self.assertAlmostEqual(self.total_wh(), 13000.0)
        (line,) = self.cleared_lines(log)
        self.assertIn("counter cleared from 5000 Wh", line)
        self.assertIn("block opened 20 Wh and closed 8000 Wh", line)
        self.assertIn("split into a new document", line)

    def test_f1_a_witnessed_fresh_zero_fuses_the_new_epoch_on_a_short_prior(self):
        # F-1: the prior document's own close (50) sits far below its figure
        # (5000), so a cleared counter's fresh-zero opening cannot show the
        # boundary -- the block's first positive reading (100) is above that
        # close and the direction test reads a continuation. The run itself
        # watched the counter at 0 twice (the two-reading witness), which is
        # the boundary's independent evidence: the new epoch's whole close is
        # 600 Wh, and because the block is contiguous with the previous
        # document the ratified policy fuses it -- 5000 + 600, not the legacy
        # max's 5000, which lost the whole epoch.
        prior = self.insert_prior(
            wh=5000.0, close=50.0, elapsed=3600, intervals=[5000.0]
        )
        self.restart(1, 0, 0)
        self.tick(1, 0, 0, step=timedelta(seconds=20))  # live idle 0
        self.tick(3, 0, 0, step=timedelta(seconds=20))  # live charging 0
        self.tick(3, 100, 60, step=timedelta(seconds=60))
        self.tick(3, 600, 540, step=timedelta(seconds=480))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 600, 540, step=timedelta(seconds=20))
        self.assertEqual(set(self.sessions()), {"prior"})
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 5600.0)
        self.assertEqual(record["counter_close_wh"], 600.0)
        self.assertEqual(record["started_at"], prior["started_at"])
        self.assertEqual(
            [entry["wh"] for entry in record["intervals"]], [5000.0, 600.0]
        )
        self.assert_intervals_sum_to_wh(record)
        self.assert_not_epoch_only(record)
        self.assertAlmostEqual(self.total_wh(), 5600.0)
        (line,) = self.cleared_lines(log)
        self.assertIn("counter cleared from 50 Wh", line)
        self.assertIn("block opened 100 Wh and closed 600 Wh", line)
        self.assertIn("fused into the previous document (wh 5000 -> 5600 Wh)", line)
        self.assertEqual(self.continued_lines(log), [])

    def test_f2_a_witnessed_non_touching_regrow_writes_two_documents(self):
        # F-2: the prior closes at its own figure (50), and the witnessed
        # clear's new epoch had regrown to 100 before the block's first
        # charging reading, so the direction test reads a continuation and the
        # block does not touch the previous document. The witness decides the
        # boundary: the policy splits, the prior keeps its 50 Wh and its own
        # intervals, and the epoch's own document holds its 600 Wh close --
        # 650 across the run, where the legacy cumulative test wrote one
        # document at 600 and dropped the prior figure.
        prior = self.insert_prior(wh=50.0, close=50.0, elapsed=120, intervals=[50.0])
        self.restart(1, 0, 0)
        self.tick(1, 0, 0, step=timedelta(minutes=22))  # live idle 0
        self.tick(1, 0, 0, step=timedelta(minutes=22))  # live idle 0 (witness)
        self.tick(3, 100, 60, step=timedelta(minutes=1))
        self.tick(3, 600, 600, step=timedelta(minutes=9))
        with mock.patch.object(bridge, "log") as log:
            ended = self.tick(1, 600, 600, step=timedelta(seconds=20))
        new_id = str(int((ended - timedelta(seconds=600)).timestamp()))
        self.assertEqual(set(self.sessions()), {"prior", new_id})
        self.assertEqual(self.sessions()["prior"], prior)
        new = self.sessions()[new_id]
        self.assertAlmostEqual(new["wh"], 600.0)
        self.assertEqual(new["counter_close_wh"], 600.0)
        self.assertEqual(new["started_at"], ended - timedelta(seconds=600))
        self.assertEqual(new["elapsed"], 600)
        # The block's first charging reading (100) is its baseline, so the
        # interval list is short by that observation -- `wh` is the epoch's
        # whole close and no earlier epoch sits beside it.
        self.assertEqual([entry["wh"] for entry in new["intervals"]], [500.0])
        self.assert_not_epoch_only(new)
        self.assertAlmostEqual(self.total_wh(), 650.0)
        (line,) = self.cleared_lines(log)
        self.assertIn("counter cleared from 50 Wh", line)
        self.assertIn("block opened 100 Wh and closed 600 Wh", line)
        self.assertIn("split into a new document", line)

    def test_f2_a_witnessed_zero_baseline_contiguous_clear_fuses_exactly(self):
        # The contiguous variant of F-2: the block opens on the cleared
        # counter's fresh zero -- the opening gate keeps looking for a
        # positive sample, which (100) is above the close -- so only the
        # witness sees the boundary, and contiguity fuses under the policy:
        # 50 + 600 = 650 with intervals [50, 600]. The figure is never the
        # later interval's 600 beside an earlier epoch (the #242 shape).
        prior = self.insert_prior(wh=50.0, close=50.0, elapsed=120, intervals=[50.0])
        self.restart(3, 0, 0)
        self.tick(3, 0, 0, step=timedelta(seconds=20))  # live charging 0
        self.tick(3, 0, 0, step=timedelta(seconds=20))  # live charging 0 (witness)
        self.tick(3, 100, 60, step=timedelta(seconds=60))
        self.tick(3, 600, 600, step=timedelta(seconds=480))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 600, 600, step=timedelta(seconds=20))
        self.assertEqual(set(self.sessions()), {"prior"})
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 650.0)
        self.assertEqual(record["counter_close_wh"], 600.0)
        self.assertEqual(record["started_at"], prior["started_at"])
        self.assertEqual([entry["wh"] for entry in record["intervals"]], [50.0, 600.0])
        self.assert_intervals_sum_to_wh(record)
        self.assert_not_epoch_only(record)
        self.assertAlmostEqual(self.total_wh(), 650.0)
        (line,) = self.cleared_lines(log)
        self.assertIn("counter cleared from 50 Wh", line)
        self.assertIn("fused into the previous document (wh 50 -> 650 Wh)", line)

    def test_252_ac1_a_no_opening_witnessed_clear_fuses_like_a_zero_opening(self):
        # The B half of #252's A/B: a block whose opening tick carried no usable
        # ``session_energy`` and which never received a positive live reading.
        # Formatting that ``None`` opening with ``%g`` raised ``TypeError``, and
        # ``_finalize_session`` swallowed it as a corrupt previous record
        # (``session merge skipped``) and wrote the block standalone -- a
        # logging error deciding the document shape. The shape decision never
        # read the opening (only the direction test does), so this contiguous
        # witnessed clear fuses exactly as the zero-opening A half does
        # (``test_f1_a_witnessed_fresh_zero_fuses_the_new_epoch_on_a_short_prior``):
        # 5000 + 600. The new epoch's 600 Wh arrived on the close tick, so it is
        # in ``wh`` only and no interval holds it -- H.24's shortfall shape.
        prior = self.insert_prior(
            wh=5000.0, close=50.0, elapsed=3600, intervals=[5000.0]
        )
        self.restart(1, 0, 0)
        self.tick(1, 0, 0, step=timedelta(seconds=20))  # live idle 0
        self.tick(1, 0, 0, step=timedelta(seconds=20))  # live idle 0 (witness)
        self.tick(3, None, None, step=timedelta(seconds=20))  # opens: no counter
        self.tick(3, None, None, step=timedelta(seconds=60))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, 600, 540, step=timedelta(seconds=480))
        self.assertEqual(set(self.sessions()), {"prior"})
        (record,) = self.sessions().values()
        self.assertAlmostEqual(record["wh"], 5600.0)
        self.assertEqual(record["counter_close_wh"], 600.0)
        self.assertEqual(record["started_at"], prior["started_at"])
        # Deliberately not ``assert_intervals_sum_to_wh``: the 600 Wh was never
        # measured as an interval, so the fused figure sits over a 5000 list.
        self.assertEqual([entry["wh"] for entry in record["intervals"]], [5000.0])
        self.assertAlmostEqual(self.total_wh(), 5600.0)
        (line,) = self.cleared_lines(log)
        self.assertIn("counter cleared from 50 Wh", line)
        self.assertIn("block opened unknown and closed 600 Wh", line)
        self.assertIn("fused into the previous document (wh 5000 -> 5600 Wh)", line)
        self.assertEqual(self.continued_lines(log), [])
        self.assertEqual(
            [c.args[0] for c in log.call_args_list if "merge skipped" in c.args[0]], []
        )

    def test_252_ac1_a_no_opening_witnessed_clear_splits_when_it_does_not_touch(self):
        # The F-2 layout with the same absent opening: the prior closed earlier,
        # so the witnessed clear is not contiguous and the recorded policy
        # splits. The new epoch's document holds its whole 600 Wh close and no
        # interval (its only reading was the close tick), the prior is
        # unchanged, and the journal line names the unknown opening instead of
        # raising into the corrupt-record guard.
        prior = self.insert_prior(wh=50.0, close=50.0, elapsed=120, intervals=[50.0])
        self.restart(1, 0, 0)
        self.tick(1, 0, 0, step=timedelta(minutes=22))  # live idle 0
        self.tick(1, 0, 0, step=timedelta(minutes=22))  # live idle 0 (witness)
        self.tick(3, None, None, step=timedelta(minutes=1))  # opens: no counter
        self.tick(3, None, None, step=timedelta(minutes=9))
        with mock.patch.object(bridge, "log") as log:
            ended = self.tick(1, 600, 600, step=timedelta(seconds=20))
        new_id = str(int((ended - timedelta(seconds=600)).timestamp()))
        self.assertEqual(set(self.sessions()), {"prior", new_id})
        self.assertEqual(self.sessions()["prior"], prior)
        new = self.sessions()[new_id]
        self.assertAlmostEqual(new["wh"], 600.0)
        self.assertEqual(new["counter_close_wh"], 600.0)
        self.assertEqual(new["started_at"], ended - timedelta(seconds=600))
        self.assertEqual(new["elapsed"], 600)
        self.assertNotIn("intervals", new)
        self.assertAlmostEqual(self.total_wh(), 650.0)
        (line,) = self.cleared_lines(log)
        self.assertIn("counter cleared from 50 Wh", line)
        self.assertIn("block opened unknown and closed 600 Wh", line)
        self.assertIn("split into a new document", line)
        self.assertEqual(
            [c.args[0] for c in log.call_args_list if "merge skipped" in c.args[0]], []
        )

    def test_242_ac1_a_non_zero_opening_keeps_the_pre_observation_energy(self):
        # The same #242 AC1 split when the block's first live reading is a
        # non-zero baseline (2000): the clear happened before that observation,
        # so the 2000 Wh already drawn sits in `wh` only and no interval holds
        # it. `sum(intervals) == wh` is therefore not a general acceptance
        # check (H.24); `wh` is still the epoch's exact close.
        self.insert_prior(wh=5000.0, close=5000.0, elapsed=3600, intervals=[5000.0])
        self.restart(1, 0, 0)
        self.tick(3, 2000, 600)
        self.tick(3, 4000, 1200, step=timedelta(minutes=10))
        with mock.patch.object(bridge, "log") as log:
            ended = self.tick(1, 4000, 1200)
        new_id = str(int((ended - timedelta(seconds=1200)).timestamp()))
        self.assertEqual(set(self.sessions()), {"prior", new_id})
        new = self.sessions()[new_id]
        self.assertAlmostEqual(new["wh"], 4000.0)
        self.assertEqual(new["counter_close_wh"], 4000.0)
        self.assertEqual(new["started_at"], ended - timedelta(seconds=1200))
        self.assertEqual([entry["wh"] for entry in new["intervals"]], [2000.0])
        self.assertAlmostEqual(sum(entry["wh"] for entry in new["intervals"]), 2000.0)
        # The pre-observation 2000 Wh is in `wh` only -- never lost, never in
        # an interval.
        self.assertAlmostEqual(new["wh"] - 2000.0, 2000.0)
        self.assertAlmostEqual(self.total_wh(), 9000.0)
        (line,) = self.cleared_lines(log)
        self.assertIn("block opened 2000 Wh and closed 4000 Wh", line)

    def test_f1_rows_without_provenance_keep_the_legacy_decision(self):
        # A cleared-looking block against a document written before PR-1 is
        # unknown, not zero: main's decision stands for all three F1 positions.
        with self.subTest("row 1"):
            self.setUp()
            self.block_one()
            next(iter(self.sessions().values())).pop("counter_close_wh")
            self.tick(1, 887.6863, 1740, step=timedelta(hours=20))
            self.restart(1, 0, 0)
            self.tick(3, 0, 0)
            self.tick(3, 15285.94, 29809, step=timedelta(hours=2))
            with mock.patch.object(bridge, "log") as log:
                self.tick(1, 15285.94, 29809)
            self.assertEqual(len(self.sessions()), 1)
            (record,) = self.sessions().values()
            self.assertAlmostEqual(record["wh"], 15285.94)
            self.assertEqual(self.cleared_lines(log), [])
        with self.subTest("row 2"):
            self.setUp()
            self.block_one()
            next(iter(self.sessions().values())).pop("counter_close_wh")
            self.tick(1, 887.6863, 1740, step=timedelta(hours=20))
            self.restart(3, 0, 0)
            self.tick(3, 20, 15, step=timedelta(seconds=15))
            self.tick(3, 15285.94, 29809, step=timedelta(hours=2))
            with mock.patch.object(bridge, "log") as log:
                self.tick(1, 15285.94, 29809)
            self.assertEqual(len(self.sessions()), 1)
            (record,) = self.sessions().values()
            self.assertAlmostEqual(record["wh"], 15285.94)
            self.assertEqual(self.cleared_lines(log), [])
        with self.subTest("row 6"):
            self.setUp()
            prior = self.insert_prior(
                wh=1087.6863, close=None, elapsed=3600, intervals=[887.6863, 200.0]
            )
            self.tick(1, 200, 3600, step=timedelta(minutes=1))
            self.restart(1, 0, 0)
            self.tick(3, 0, 0)
            self.tick(3, 600, 600, step=timedelta(minutes=10))
            with mock.patch.object(bridge, "log") as log:
                self.tick(1, 600, 600)
            self.assertEqual(len(self.sessions()), 2)
            self.assertEqual(self.sessions()["prior"], prior)
            self.assertEqual(self.cleared_lines(log), [])
            self.assertAlmostEqual(self.total_wh(), 1687.6863)

    # -- the generated-run invariant --------------------------------------
    #
    # A deterministic RNG drives sequences of continuations, mid-block boots,
    # carried boots, witnessed and unwitnessed clears and resets through the
    # real tracker. ``_model`` is the physical world: every Wh the charger
    # delivered, attributed to the document that should hold it. Every draw
    # adds to exactly one model document, so an exact per-document match
    # proves both ``Σ wh == drawn`` and that no energy is counted twice.

    def _reset_world(self):
        self._counter = 0.0
        self._drawn = 0.0
        self._model = []
        self._elapsed = 600
        self._plugged_in = False
        self._safe_for_legacy = True

    def _new_document(self):
        self._model.append({"wh": 0.0, "close": 0.0})

    def _draw(self, amount):
        self._counter += amount
        self._drawn += amount
        self._model[-1]["wh"] += amount

    def _record_close(self):
        self._model[-1]["close"] = self._counter

    def _assert_world(self, where):
        actual = sorted(
            (round(record["wh"], 6), round(record.get("counter_close_wh", -1.0), 6))
            for record in self.sessions().values()
        )
        expected = sorted(
            (round(doc["wh"], 6), round(doc["close"], 6)) for doc in self._model
        )
        self.assertEqual(actual, expected, where)
        self.assertAlmostEqual(
            sum(record["wh"] for record in self.sessions().values()),
            self._drawn,
            6,
            where,
        )

    def _phase_fresh_plugin(self, rng):
        self.tick(3, 0, 0)
        self._new_document()
        self._draw(rng.uniform(100, 2500))
        self.tick(3, self._counter, self._elapsed)
        self._record_close()
        self.tick(1, self._counter, self._elapsed, vehicle=0)
        self.tick(
            1, self._counter, self._elapsed, vehicle=0, step=timedelta(seconds=60)
        )
        self._elapsed = 600
        self._plugged_in = False
        self._safe_for_legacy = True

    def _phase_cleared_replug(self, rng):
        # The charger cleared its counter while the car was away: a witnessed
        # disconnect starts a new plug-in from zero.
        self.tick(1, 0, self._elapsed, vehicle=0, step=timedelta(hours=20))
        self._counter = 0.0
        self.tick(3, 0, self._elapsed)
        self._new_document()
        self._draw(rng.uniform(100, 2000))
        self.tick(3, self._counter, self._elapsed)
        self._record_close()
        self.tick(1, self._counter, self._elapsed, vehicle=0)
        self.tick(
            1, self._counter, self._elapsed, vehicle=0, step=timedelta(seconds=60)
        )
        self._elapsed = 600
        self._plugged_in = False
        self._safe_for_legacy = True

    def _phase_carried_replug(self, rng):
        # The charger kept its counter across a witnessed replug: the new
        # plug-in's document is its own growth (a carried accumulation).
        self.tick(1, self._counter, self._elapsed, vehicle=0, step=timedelta(hours=20))
        self.tick(3, self._counter, self._elapsed)
        self._new_document()
        self._draw(rng.uniform(100, 2000))
        self.tick(3, self._counter, self._elapsed)
        self._record_close()
        self.tick(1, self._counter, self._elapsed, vehicle=0)
        self.tick(
            1, self._counter, self._elapsed, vehicle=0, step=timedelta(seconds=60)
        )
        self._elapsed = 600
        self._plugged_in = False
        self._safe_for_legacy = True

    def _phase_pause_resume(self, rng):
        # A pause and a resume on the same counter: F2 adds only the resume's
        # raw delta.
        self.tick(1, self._counter, self._elapsed)
        self._record_close()
        self.tick(3, self._counter, self._elapsed, step=timedelta(minutes=5))
        self._draw(rng.uniform(100, 2000))
        self.tick(3, self._counter, self._elapsed)
        self._record_close()
        self.tick(1, self._counter, self._elapsed)
        self._plugged_in = True

    def _phase_mid_block_boot(self, rng):
        # The bridge was down while the car kept charging: the raw delta since
        # the stored close includes the outage's energy.
        if rng.random() < 0.5:
            self._draw(rng.uniform(100, 1500))
        self._elapsed += 600
        self.restart(1, self._counter, self._elapsed)
        self.tick(3, self._counter, self._elapsed)
        self._draw(rng.uniform(100, 2000))
        self.tick(3, self._counter, self._elapsed)
        self._record_close()
        self.tick(1, self._counter, self._elapsed)
        self._plugged_in = True
        # The boot restarted the plug-in's accumulation, so its wh covers only
        # post-boot energy; F2 is exact, but a later legacy max would not be.
        self._safe_for_legacy = False

    def _phase_checkpointed_mid_block_boot(self, rng):
        self._elapsed += 600
        self.tick(3, self._counter, self._elapsed)
        self._draw(rng.uniform(100, 1500))
        self._elapsed += 600
        self.tick(3, self._counter, self._elapsed, step=timedelta(seconds=600))
        with mock.patch.object(bridge.time, "monotonic", return_value=self.mono):
            self.tracker.consider_session_checkpoint()
        self._record_close()
        self._assert_world("open checkpoint")
        (checkpoint,) = (row for row in self.sessions().values() if row.get("open"))
        self.assertEqual(checkpoint["counter_close_wh"], self._counter)
        self.restart(3, self._counter, self._elapsed)
        self._draw(rng.uniform(100, 1500))
        self._elapsed += 600
        self.tick(3, self._counter, self._elapsed)
        self._record_close()
        self.tick(1, self._counter, self._elapsed)
        self.assertFalse(any(row.get("open") for row in self.sessions().values()))
        self._safe_for_legacy = False

    def _phase_unwitnessed_clear(self, rng):
        # The counter was cleared while the bridge was down and observed at
        # zero before the block opens, so the block is a new epoch (F1).
        previous_close = self._model[-1]["close"]
        self._counter = 0.0
        self._elapsed = 600
        self.restart(1, 0, self._elapsed)
        self.tick(1, 0, self._elapsed, step=timedelta(hours=20))
        self._new_document()
        # Below the stored close: the direction test can see the cleared epoch.
        # The gate takes the block's first *positive* reading, so a block that
        # opens on the counter's zero still needs the next sample under the
        # close. An epoch observed from its zero keeps the plug-in accumulation
        # equal to the document, so the legacy-max path stays safe for later
        # phases.
        if rng.random() < 0.5:
            start = 0.0
            self._draw(0.0)
            self.tick(3, self._counter, self._elapsed)
            self._draw(rng.uniform(0.1, max(previous_close * 0.5, 0.1)))
            self.tick(3, self._counter, self._elapsed)
        else:
            start = rng.uniform(0.1, max(previous_close * 0.5, 0.1))
            self._draw(start)
            self.tick(3, self._counter, self._elapsed)
        self._draw(rng.uniform(100, 2000))
        self.tick(3, self._counter, self._elapsed)
        self._record_close()
        self.tick(1, self._counter, self._elapsed)
        self._plugged_in = True
        self._safe_for_legacy = start == 0.0

    def _phase_live_clear(self, rng):
        # A clear the bridge watched while the car stayed plugged in: the
        # tracker's own reset fact keeps the accepted accumulation basis.
        self.tick(1, self._counter, self._elapsed)
        self._record_close()
        self.tick(1, 0, self._elapsed, step=timedelta(minutes=5))
        self.tick(1, 0, self._elapsed, step=timedelta(minutes=5))
        previous_close = self._counter
        self._counter = 0.0
        self.tick(3, 0, self._elapsed, step=timedelta(minutes=5))
        # The block opens on the cleared zero; the first positive sample under
        # the stored close is its live opening (the zero alone is ambiguous).
        self._draw(rng.uniform(0.1, max(previous_close * 0.5, 0.1)))
        self.tick(3, self._counter, self._elapsed)
        self._draw(rng.uniform(100, 2000))
        self.tick(3, self._counter, self._elapsed)
        self._record_close()
        self.tick(1, self._counter, self._elapsed)
        self._plugged_in = True

    def _phase_in_block_reset(self, rng):
        # A counter reset inside an open interval: the record keeps the
        # per-tick accumulation, which the merge's max takes.
        self.tick(3, self._counter, self._elapsed, step=timedelta(minutes=5))
        self._draw(rng.uniform(100, 1500))
        self.tick(3, self._counter, self._elapsed)
        self._counter = 0.0
        self.tick(3, 0, self._elapsed, step=timedelta(seconds=30))
        self._draw(rng.uniform(100, 1500))
        self.tick(3, self._counter, self._elapsed)
        self._record_close()
        self.tick(1, self._counter, self._elapsed)
        self._plugged_in = True

    def _pick_phase(self, rng):
        if self._plugged_in:
            choices = [
                self._phase_pause_resume,
                self._phase_mid_block_boot,
                self._phase_checkpointed_mid_block_boot,
                self._phase_unwitnessed_clear,
            ]
            if self._safe_for_legacy:
                choices += [self._phase_live_clear, self._phase_in_block_reset]
        else:
            choices = [
                self._phase_cleared_replug,
                self._phase_carried_replug,
                self._phase_unwitnessed_clear,
            ]
        return rng.choice(choices)

    def test_generated_runs_conserve_energy(self):
        rng = random.Random(20261201)
        seen = set()
        for run in range(50):
            with self.subTest(run=run):
                self.db = FakeDB()
                self.tracker = bridge.StatusTracker(self.db)
                self.now = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
                self.mono = 1000.0
                self.boot = 5000.0
                self._reset_world()
                self._phase_fresh_plugin(rng)
                self._assert_world(f"run {run} after the first plug-in")
                for phase in range(4):
                    chosen = self._pick_phase(rng)
                    seen.add(chosen.__name__)
                    chosen(rng)
                    self._assert_world(f"run {run} phase {phase + 1}")
                self.assertGreater(len(self._model), 1)
        # Every class of run the plan names appeared at least once.
        self.assertEqual(
            seen,
            {
                "_phase_cleared_replug",
                "_phase_carried_replug",
                "_phase_unwitnessed_clear",
                "_phase_pause_resume",
                "_phase_mid_block_boot",
                "_phase_checkpointed_mid_block_boot",
                "_phase_live_clear",
                "_phase_in_block_reset",
            },
        )

    def test_a_clear_regrown_past_the_stored_close_loses_the_new_epoch_below_it(self):
        # The accepted residual: when a cleared counter has already regrown
        # past the stored close before the first observation, the direction
        # test cannot see the clear and counts the new epoch as a continuation.
        # This fixture models the clear at the stored close, so the loss is
        # exactly that close: the new epoch's energy below it. The general loss
        # is that close plus the energy drawn between the previous close and the
        # clear (the counter's value at the clear), which no document can hold,
        # so it is at least R and can exceed it. Either way the figure never
        # duplicates energy and never falls below the previous one.
        prior_wh = 5000.0
        prior_close = 5000.0
        epoch_close = 8000.0
        self.insert_prior(
            wh=prior_wh, close=prior_close, elapsed=3600, intervals=[prior_wh]
        )
        self.restart(1, 5200.0, 3600)  # cleared, then regrown past R unobserved
        self.tick(3, 5200.0, 3600)
        self.tick(3, epoch_close, 5400, step=timedelta(hours=2))
        with mock.patch.object(bridge, "log") as log:
            self.tick(1, epoch_close, 5400)
        self.assertEqual(len(self.sessions()), 1)
        (record,) = self.sessions().values()
        drawn = prior_wh + epoch_close
        self.assertAlmostEqual(record["wh"], prior_wh + (epoch_close - prior_close))
        self.assertGreaterEqual(record["wh"], prior_wh)
        self.assertGreaterEqual(drawn - record["wh"], 0.0)
        self.assertLessEqual(drawn - record["wh"], prior_close + 1e-6)
        self.assertAlmostEqual(drawn - record["wh"], prior_close)
        # Never duplicated: the prior energy appears once in the one document.
        self.assertEqual(len(self.continued_lines(log)), 1)


class CloseTickCreditTests(unittest.TestCase):
    def setUp(self):
        self.db = FakeDB()
        self.tracker = bridge.StatusTracker(self.db)
        self.sink = bridge.StatusSink(self.db, self.tracker, mock.Mock())
        self.assertTrue(self.tracker.seed())
        self.now = datetime(2026, 12, 7, 20, tzinfo=UTC)
        self.boot = 5000
        journal = mock.patch.object(bridge, "log")
        self.journal = journal.start()
        self.addCleanup(journal.stop)

    def tick(self, state, energy, elapsed, total, *, step=10, vehicle=1,
             fresh=True, total_fresh=True):
        self.now += timedelta(seconds=step)
        self.boot += step
        self.sink.apply_status(
            {"state": state, "session_energy": energy, "elapsed": elapsed,
             "total_energy": total, "vehicle": vehicle, "pilot": 16, "voltage": 120},
            "mqtt", counter_fresh=fresh, total_fresh=total_fresh, vehicle_fresh=True,
            acquired_wall=self.now, acquired_boot=self.boot,
        )

    def charge(self):
        self.tick(3, 0, 0, 700.0)
        for i in range(1, 11):
            self.tick(3, 61.52 * i, 120 * i, 700.0 + 0.06152 * i, step=120)
        self.journal.reset_mock()

    def close(self, energy=1338.2, total=701.3382, **freshness):
        self.tick(2, energy, 1955, total, step=1956, **freshness)

    def assert_close(self, wh, raw_close, intervals):
        (row,) = self.db.data.get("sessions", {}).values()
        self.assertAlmostEqual(row["wh"], wh)
        self.assertAlmostEqual(row["counter_close_wh"], raw_close)
        self.assertEqual(len(row["intervals"]), len(intervals))
        for entry, expected in zip(row["intervals"], intervals):
            self.assertAlmostEqual(entry["wh"], expected)
        return row

    def refusals(self):
        return [line for (line,), _ in self.journal.call_args_list
                if line.startswith("close tick not credited:")]

    def test_c1_outage_credit_leaves_the_charging_timer_unchanged(self):
        self.charge()
        self.close()
        row = self.assert_close(1338.2, 1338.2, [1338.2])
        self.assertEqual(row["elapsed"], 1200)
        self.assertEqual(row["started_at"], self.now - timedelta(seconds=1200))
        self.assertEqual(self.tracker.interval_energy, 1338.2)
        self.assertEqual(self.tracker.interval_seen_at, self.boot)
        self.assertEqual(self.refusals(), [])

    def test_c2_disagreement_closes_on_the_last_charging_reading(self):
        self.charge()
        self.close(total=700.6252)
        self.assert_close(615.2, 615.2, [615.2])
        self.assertEqual(self.refusals(), [
            "close tick not credited: session_energy +723 Wh but total_energy moved +10 Wh; "
            "the interval closes on its last charging reading 615.2 Wh"
        ])

    def test_c3_agreement_does_not_override_the_deliverability_bound(self):
        self.charge()
        self.close(13536.5, 713.5365)
        self.assert_close(615.2, 615.2, [615.2])
        self.assertEqual(self.refusals(), [
            "close tick not credited: +12921 Wh in 1956 s is not energy the charger could deliver; "
            "the interval closes on its last charging reading 615.2 Wh"
        ])

    def test_c4_zero_growth_is_silent(self):
        self.charge()
        self.close(615.2, 700.6152)
        self.assert_close(615.2, 615.2, [615.2])
        self.assertEqual(self.refusals(), [])

    def test_c5_zeroed_counter_is_silent(self):
        self.charge()
        self.close(0)
        self.assert_close(615.2, 615.2, [615.2])
        self.assertEqual(self.refusals(), [])

    def test_c6_cached_session_counter_is_silent(self):
        self.charge()
        self.close(fresh=False)
        self.assert_close(615.2, 615.2, [615.2])
        self.assertEqual(self.refusals(), [])

    def test_c7_basis_includes_the_credit_at_the_close_instant(self):
        basis = mock.Mock()
        self.tracker = bridge.SessionBasisTracker(self.db, basis=basis)
        self.sink = bridge.StatusSink(self.db, self.tracker, mock.Mock())
        self.assertTrue(self.tracker.seed())
        self.charge()
        self.close()
        self.assertAlmostEqual(sum(call.args[0] for call in basis.observe.call_args_list), 1338.2)
        self.assertAlmostEqual(basis.observe.call_args.args[0], 723)
        self.assertEqual(basis.observe.call_args.args[1], self.now)

    def test_c8_the_next_block_only_books_growth_after_the_credited_close(self):
        self.charge()
        self.close()
        self.tick(3, 1400, 3155, 701.4032, step=1200)
        self.tick(2, 1400, 3155, 701.4032)
        self.assert_close(1400, 1400, [1338.2, 61.8])

    def test_c9_a_carried_counter_with_only_close_growth_writes_a_record(self):
        self.tick(1, 5000, 0, 700.0, vehicle=0)
        self.tick(1, 5000, 0, 700.0, vehicle=0)
        self.tick(3, 5000, 0, 700.0)
        self.assertTrue(self.tracker.session_wh_carried)
        self.tick(2, 5005, 10, 700.005)
        self.assert_close(5, 5005, [5])

    def test_close_cannot_borrow_the_previous_total_step(self):
        self.tick(3, 0, 0, 700.0)
        self.tick(3, 100, 180, 700.1, step=180)
        self.tick(2, 200, 360, 700.1, step=180, total_fresh=False)
        self.assert_close(100, 100, [100])
        self.assertEqual(len(self.refusals()), 1)
        self.assertIn("total_energy step is unknown", self.refusals()[0])

    def test_agreement_includes_lifetime_step_50_wh_above_the_session_step(self):
        self.charge()
        self.close(total=701.3882)
        self.assert_close(1338.2, 1338.2, [1338.2])
        self.assertEqual(self.refusals(), [])

    def test_agreement_includes_lifetime_step_50_wh_below_the_session_step(self):
        self.charge()
        self.close(total=701.2882)
        self.assert_close(1338.2, 1338.2, [1338.2])
        self.assertEqual(self.refusals(), [])

    def test_agreement_rejects_a_step_just_outside_50_wh(self):
        self.charge()
        self.close(total=701.388201)
        self.assert_close(615.2, 615.2, [615.2])
        self.assertEqual(len(self.refusals()), 1)

    def test_a_negative_total_step_cannot_corroborate_even_inside_50_wh(self):
        self.tick(3, 0, 0, 700.0)
        self.tick(3, 125, 300, 700.125, step=300)
        self.tick(2, 130, 310, 700.12)
        self.assert_close(125, 125, [125])
        self.assertEqual(len(self.refusals()), 1)
        self.assertIn("total_energy moved -5 Wh", self.refusals()[0])

    def test_a_checkpoint_and_the_first_close_after_boot_do_not_credit(self):
        self.charge()
        self.tracker.checkpoint_session("test", force=True)
        ((session_id, saved),) = self.db.data["sessions"].items()
        self.assertTrue(saved["open"])
        self.assertAlmostEqual(saved["wh"], 615.2)
        self.tracker = bridge.StatusTracker(self.db)
        self.assertTrue(self.tracker.seed())
        self.sink = bridge.StatusSink(self.db, self.tracker, mock.Mock())
        self.tick(2, 1338.2, 1955, 701.3382, step=1956, vehicle=0)
        row = self.assert_close(615.2, 615.2, [615.2])
        self.assertEqual(list(self.db.data["sessions"]), [session_id])
        self.assertNotIn("open", row)
        self.assertEqual(self.refusals(), [])

    def seed_settled_prefix(self, has_raw_close):
        self.now = datetime(2026, 12, 7, 20, tzinfo=UTC)
        self.boot = 5000
        db = self.db = FakeDB()
        start, end = self.now - timedelta(minutes=30), self.now - timedelta(minutes=1)
        prefix = {
            "started_at": start, "ended_at": end, "elapsed": 1740, "wh": 1000,
            "intervals": [{"started_at": start, "ended_at": end, "wh": 1000}],
        }
        if has_raw_close:
            prefix["counter_close_wh"] = 1000
        db.data["sessions"] = {"prefix": prefix}
        db.data["status"] = {"current": {
            "state": 3, "session_energy": 500, "elapsed": 1800, "total_energy": 700,
        }}
        basis = bridge.ArchiveReconciler(db).basis
        self.tracker = bridge.SessionBasisTracker(db, basis=basis)
        self.assertTrue(self.tracker.seed())
        self.sink = bridge.StatusSink(db, self.tracker, mock.Mock())
        return basis

    def test_a_long_pause_with_a_restarted_timer_does_not_rebook_the_prefix(self):
        for raw_close in (True, False):
            for defer in (True, False):
                for close, growth in ((575, 0), (1050, 50)):
                    with self.subTest(raw_close=raw_close, defer=defer, close=close):
                        basis = self.seed_settled_prefix(raw_close)
                        with mock.patch.object(self.tracker, "_latest_session",
                                               wraps=self.tracker._latest_session) as lookup:
                            if defer:
                                lookup.side_effect = OSError("unavailable")
                            self.tick(3, 500, 1810, 700, fresh=False)
                            self.tick(2, 550, 2110, 700.05, step=300)
                            self.tick(3, 550, 0, 700.05, fresh=False, step=600)
                            self.tick(3, 560, 20, 700.06, step=20)
                            self.tick(2, close, 920, 700 + (close - 500) / 1000, step=900)
                            lookup.side_effect = None
                            self.tracker.drain_session(write_timeout=lambda: 5)
                        self.assertEqual(list(self.db.data["sessions"]), ["prefix"])
                        row = self.db.data["sessions"]["prefix"]
                        self.assertEqual(row["wh"], 1000 + growth)
                        self.assertEqual([iv["wh"] for iv in row["intervals"]], [1000, 50] if growth else [1000])
                        self.assertEqual(basis.basis_for_day("2026-12-07"), growth)

    def test_redundant_buffered_telemetry_keeps_only_edge_witnesses_and_latest(self):
        self.seed_settled_prefix(True)
        with mock.patch.object(self.tracker, "_latest_session", side_effect=OSError("unavailable")):
            self.tick(3, 500, 1810, 700, fresh=False)
            self.tick(2, 550, 2110, 700.05, step=300)
            self.tick(3, 550, 0, 700.05, fresh=False)
            opened_at = self.now
            for _ in range(1010):
                self.tick(3, 550, 0, 700.05, fresh=False)
            self.assertLessEqual(len(self.tracker._deferred_observations), 3)
        self.tracker.drain_session(write_timeout=lambda: 5)
        self.assertEqual(self.tracker.open_interval["started_at"], opened_at)
        self.assertEqual(self.tracker.open_interval["wh"], 0)

    def test_deferred_overflow_discards_incomplete_measurement_until_a_fresh_unplug(self):
        basis = self.seed_settled_prefix(True)
        with mock.patch.object(self.tracker, "_latest_session", side_effect=OSError("unavailable")):
            self.tick(3, 500, 1810, 700, fresh=False)
            self.tick(2, 550, 2110, 700.05, step=300)
            self.tick(3, 551, 2120, 700.051)
            receipt = self.sink._counter_observation
            for i in range(2, 281):
                tank = 700.05 + i / 1000
                self.tick(3, 550 + i, 2110 + 10 * i, tank)
            self.assertLessEqual(len(self.tracker._deferred_observations), 256)
            self.assertTrue(self.tracker._session_measurement_incomplete)
            self.assertFalse(self.tracker.proves_status_counter(receipt))
        self.assertEqual(sum("session measurement incomplete" in call.args[0]
                             for call in self.journal.call_args_list), 1)
        meter = 700.33
        self.tick(2, 830, 4910, meter)
        self.assertEqual(list(self.db.data["sessions"]), ["prefix"])
        self.assertEqual(basis.basis_for_day("2026-12-07"), 0)
        self.assertTrue(self.tracker.session_recovery_pending)
        self.tick(1, 0, 0, meter, vehicle=0)
        self.tick(1, 0, 0, meter, vehicle=0)
        self.assertFalse(self.tracker._session_measurement_incomplete)
        self.tick(3, 0, 0, meter)
        self.tick(3, 100, 300, meter + 0.1, step=300)
        self.tick(2, 100, 310, meter + 0.1)
        self.assertEqual(sorted(row["wh"] for row in self.db.data["sessions"].values()), [100, 1000])
        self.assertEqual(basis.basis_for_day("2026-12-07"), 100)
        self.assertAlmostEqual(self.db.data["history"]["2026-12-07"]["kwh"], 0.43)

    def test_a_buffered_stop_publishes_its_own_stamp_before_shutdown_replay(self):
        self.seed_settled_prefix(True)
        with mock.patch.object(self.tracker, "_latest_session", side_effect=OSError("unavailable")):
            self.tick(3, 500, 1810, 700, fresh=False)
            self.tick(2, 550, 2110, 700.05, step=300)
            self.tick(3, 550, 2120, 700.05, fresh=False)
            self.tick(3, 1025, 2840, 700.525, step=720)
            self.sink.force_write()
            charging_stamp = self.db.data["status"]["current"].get("charging_stopped_at")
            self.tick(2, 1050, 2850, 700.55)
            self.sink.force_write()
            live_stamp = self.db.data["status"]["current"]["charging_stopped_at"]
        stopped_at = self.now
        self.sink.drain_history()
        rebooted = bridge.StatusTracker(self.db)
        self.assertTrue(rebooted.seed())
        self.assertEqual(self.db.data["sessions"]["prefix"]["ended_at"], stopped_at)
        self.assertIsNone(charging_stamp)
        self.assertEqual(live_stamp, stopped_at)
        self.assertEqual(self.tracker.charging_stopped_at, stopped_at)
        self.assertEqual(rebooted.charging_stopped_at, stopped_at)

    def test_a_buffered_charging_tick_keeps_its_status_receipts_on_replay(self):
        def run(fail):
            self.now = datetime(2026, 12, 7, 20, tzinfo=UTC)
            self.boot = 5000
            db = self.db = FakeDB()
            start, end = self.now - timedelta(minutes=30), self.now - timedelta(minutes=1)
            db.data["sessions"] = {"prefix": {
                "started_at": start, "ended_at": end, "elapsed": 1740, "wh": 1000,
                "counter_close_wh": 1000,
                "intervals": [{"started_at": start, "ended_at": end, "wh": 1000}],
            }}
            db.data["status"] = {"current": {
                "state": 3, "session_energy": 500, "elapsed": 1800, "total_energy": 700,
            }}
            basis = bridge.ArchiveReconciler(db).basis
            self.tracker = bridge.SessionBasisTracker(db, basis=basis)
            self.assertTrue(self.tracker.seed())
            self.sink = bridge.StatusSink(db, self.tracker, mock.Mock())
            with (
                mock.patch.object(self.tracker, "_latest_session", wraps=self.tracker._latest_session) as lookup,
                mock.patch.object(self.tracker, "_observe_session", wraps=self.tracker._observe_session) as apply,
            ):
                if fail:
                    lookup.side_effect = OSError("unavailable")
                self.tick(3, 500, 1810, 700, fresh=False)
                self.tick(2, 550, 2110, 700.05, step=300)
                self.tick(3, 550, 2120, 700.05, fresh=False)
                self.tick(3, 1025, 2840, 700.525, step=720)
                observation = self.sink._counter_observation
                self.assertIsNotNone(observation)
                self.assertEqual(observation.energy, 1025)
                self.sink.force_write()
                revision = db.document_version("status", "current")
                with mock.patch.object(db, "write_option", wraps=db.write_option) as options:
                    self.sink._write_status({"local_date": self.now.date().isoformat()})
                    options.assert_called_once_with(last_update_time=revision)
                metadata_revision = db.document_version("status", "current")
                self.assertEqual(sum(call.args[0]["session_energy"] == 1025 for call in apply.call_args_list),
                                 0 if fail else 1)
                lookup.side_effect = None
                self.tick(2, 1050, 2850, 700.55)
                self.assertEqual(sum(call.args[0]["session_energy"] == 1025 for call in apply.call_args_list), 1)
            (row,) = db.data["sessions"].values()
            receipts = row["covered_status_updates"]
            for version in (revision, metadata_revision):
                self.assertIn({"seconds": int(version.timestamp()), "nanos": version.microsecond * 1000}, receipts)
            return ({key: value for key, value in row.items() if key != "covered_status_updates"},
                    basis.basis_for_day("2026-12-07"), db.data["history"]["2026-12-07"]["kwh"])

        control = run(fail=False)
        self.assertEqual(control[0]["wh"], 1050)
        self.assertEqual([iv["wh"] for iv in control[0]["intervals"]], [1000, 50])
        self.assertEqual(control[1], 50)
        self.assertAlmostEqual(control[2], 0.55)
        self.assertEqual(run(fail=True), control)

    def test_a_deferred_seed_close_replays_later_growth_after_prefix_selection(self):
        def run(has_raw_close, recovery, fail):
            self.now = datetime(2026, 12, 7, 20, tzinfo=UTC)
            db = self.db = FakeDB()
            start = self.now - timedelta(seconds=1800)
            end = self.now - timedelta(seconds=60)
            prefix = {
                "started_at": start, "ended_at": end, "elapsed": 1740, "wh": 1000,
                "intervals": [{"started_at": start, "ended_at": end, "wh": 1000}],
            }
            if has_raw_close:
                prefix["counter_close_wh"] = 1000
            db.data["sessions"] = {"prefix": prefix}
            db.data["status"] = {"current": {
                "state": 3, "session_energy": 500, "elapsed": 1800, "total_energy": 700,
            }}
            basis = bridge.ArchiveReconciler(db).basis
            self.tracker = bridge.SessionBasisTracker(db, basis=basis)
            self.assertTrue(self.tracker.seed())
            self.sink = bridge.StatusSink(db, self.tracker, mock.Mock())
            day = "2026-12-07"
            with mock.patch.object(self.tracker, "_latest_session", wraps=self.tracker._latest_session) as lookup:
                if fail:
                    lookup.side_effect = OSError("unavailable")
                self.tick(3, 500, 1810, 700, fresh=False)
                self.tick(2, 550, 2110, 700.05, step=300)
                self.tick(3, 550, 2120, 700.05, fresh=False)
                if recovery == "mid-block":
                    self.tick(3, 750, 2480, 700.25, step=360)
                    if fail:
                        self.assertEqual(self.tracker.state, 3)
                        self.assertIsNone(self.tracker.open_interval)
                    lookup.side_effect = None
                    self.tick(3, 750, 2490, 700.25)
                    self.tick(2, 1050, 3030, 700.55, step=540)
                else:
                    self.tick(2, 1050, 3030, 700.55, step=910)
                    lookup.side_effect = None
                    if recovery == "shutdown":
                        self.tracker.drain_session(write_timeout=lambda: 5)
                self.tick(2, 1050, 3040, 700.55)
                self.tick(2, 1050, 3050, 700.55)
            continued = db.data["sessions"]["prefix"]
            continued_basis = basis.basis_for_day(day)
            self.tick(3, 1050, 3060, 700.55, fresh=False)
            self.tick(3, 0, 0, 700.55)
            self.tick(3, 25, 300, 700.575, step=300)
            self.tick(2, 50, 610, 700.6, step=300)
            (reset,) = [row for key, row in db.data["sessions"].items() if key != "prefix"]
            return (
                continued["wh"], [iv["wh"] for iv in continued["intervals"]], continued_basis,
                reset["wh"], [iv["wh"] for iv in reset["intervals"]], basis.basis_for_day(day),
                round(db.data["history"][day]["kwh"], 6),
                [(iv["started_at"], iv["ended_at"]) for iv in continued["intervals"]],
            )

        for known in (True, False):
            for recovery in ("idle", "mid-block", "shutdown"):
                with self.subTest(known=known, recovery=recovery):
                    control = run(known, recovery, fail=False)
                    self.assertEqual(control[:-1], (1050, [1000, 50], 50, 100, [50], 100, 0.6))
                    self.assertEqual(run(known, recovery, fail=True), control)

    def test_credited_close_reconciles_with_a_prefix_ahead_of_the_boot_seed(self):
        for has_raw_close, seed_wh, reading, growth, followup in (
            (True, 950, 1125, 125, None), (False, 950, 1125, 125, None),
            (True, 950, 975, 0, "cached"), (False, 950, 975, 0, "cached"),
            (True, 950, 975, 0, "charging"), (False, 950, 975, 0, "charging"),
            (True, 950, 975, 0, "reset"), (False, 950, 975, 0, "reset"),
            (True, 700, 950, 0, "reset"), (False, 700, 950, 0, "reset"),
            (True, 950, 975, 0, "deferred reset"),
        ):
            with self.subTest(has_raw_close=has_raw_close, seed_wh=seed_wh, reading=reading, followup=followup):
                db = FakeDB()
                start = self.now - timedelta(seconds=1800)
                end = self.now - timedelta(seconds=60)
                prefix = {
                    "started_at": start, "ended_at": end, "elapsed": 1740, "wh": 1000,
                    "intervals": [{"started_at": start, "ended_at": end, "wh": 1000}],
                }
                if has_raw_close:
                    prefix["counter_close_wh"] = 1000
                db.data["sessions"] = {"prefix": prefix}
                db.data["status"] = {"current": {
                    "state": 3, "session_energy": seed_wh, "elapsed": 1800, "total_energy": 700,
                }}
                basis = bridge.ArchiveReconciler(db).basis
                self.db = db
                self.tracker = bridge.SessionBasisTracker(db, basis=basis)
                self.assertTrue(self.tracker.seed())
                self.sink = bridge.StatusSink(db, self.tracker, mock.Mock())
                self.tick(3, seed_wh, 1810, 700, fresh=False)
                self.assertFalse(self.tracker.block_open_live)
                meter = 700 + (250 if seed_wh == 700 else growth) / 1000
                defer = followup == "deferred reset"
                if defer:
                    lookup = mock.patch.object(self.tracker, "_latest_session", side_effect=OSError("unavailable"))
                    lookup.start()
                    self.addCleanup(lookup.stop)
                self.tick(2, reading, 2110, meter, step=300)
                if not defer:
                    self.assertEqual(list(db.data["sessions"]), ["prefix"])
                    self.assertEqual(basis.basis_for_day("2026-12-07"), growth)
                    row = db.data["sessions"]["prefix"]
                    self.assertEqual(row["wh"], 1000 + growth)
                    self.assertEqual([iv["wh"] for iv in row["intervals"]], [1000, growth] if growth else [1000])
                    self.assertEqual(row.get("counter_close_wh"), max(1000, reading) if has_raw_close or growth else None)
                if followup is None:
                    continue
                self.tick(3, reading, 2120, meter, fresh=False)
                if followup == "charging":
                    self.tick(3, 990, 2220, 700, step=100)
                    self.tick(3, 1025, 2320, 700.025, step=100)
                    self.tick(2, 1025, 2330, 700.025)
                elif followup == "reset" or defer:
                    self.tick(3, 0, 0, meter)
                    self.tick(3, 25, 300, meter + 0.025, step=300)
                    if not defer:
                        self.assertEqual(self.tracker.open_interval["wh"], 25)
                    self.tick(2, 50, 610, meter + 0.05, step=300)
                    if defer:
                        self.assertEqual(len(self.tracker._closes_waiting_for_candidate), 1)
                        self.assertEqual(len(self.tracker._deferred_observations), 4)
                        lookup.stop()
                        self.tick(2, 50, 620, meter + 0.05)
                        self.tick(2, 50, 630, meter + 0.05)
                    self.assertEqual(basis.basis_for_day("2026-12-07"), 50)
                    (reset_row,) = [row for key, row in db.data["sessions"].items() if key != "prefix"]
                    self.assertEqual(reset_row["wh"], 50)
                    self.assertEqual(reset_row["counter_close_wh"], 50)
                    self.assertEqual([iv["wh"] for iv in reset_row["intervals"]], [50])
                    continue
                else:
                    self.tick(2, 1025, 2420, 700.025, step=300)
                self.assert_close(1025, 1025, [1000, 25])
                self.assertEqual(basis.basis_for_day("2026-12-07"), 25)


class RestoredCounterTests(unittest.TestCase):
    def setUp(self):
        self.db = FakeDB()
        self.tracker = bridge.StatusTracker(self.db)
        self.now = datetime(2026, 1, 5, 10, tzinfo=UTC)
        self.boot = 5000
        journal = mock.patch.object(bridge, "log")
        self.journal = journal.start()
        self.addCleanup(journal.stop)

    def tick(self, state, energy, elapsed=0, *, vehicle=1, step=10,
             pilot=16, voltage=120, total=None, fresh=True):
        self.now += timedelta(seconds=step)
        self.boot += step
        data = {
            "state": state, "session_energy": energy, "elapsed": elapsed,
            "vehicle": vehicle, "pilot": pilot, "voltage": voltage,
        }
        if total is not None:
            data["total_energy"] = total
            self.tracker.record_history(total, observed_local=self.now, acquired_boot=self.boot)
        return self.tracker.observe(
            data, counter_fresh=fresh, observed_local=self.now,
            acquired_wall=self.now, acquired_boot=self.boot,
        )

    def restart(self, state, energy, elapsed, *, basis=None):
        self.db.data["status"] = {
            "current": {"state": state, "session_energy": energy, "elapsed": elapsed}
        }
        self.tracker = bridge.SessionBasisTracker(self.db, basis=basis)
        self.assertTrue(self.tracker.seed())

    def only(self):
        (item,) = self.db.data["sessions"].items()
        return item

    def assert_figures(self, wh, intervals, close):
        key, row = self.only()
        self.assertAlmostEqual(row["wh"], wh)
        self.assertEqual(len(row["intervals"]), len(intervals))
        for interval, expected in zip(row["intervals"], intervals):
            self.assertAlmostEqual(interval["wh"], expected)
        self.assertAlmostEqual(row["counter_close_wh"], close)
        self.assertNotIn("open", row)
        return key

    def lines(self, text):
        return [call.args[0] for call in self.journal.call_args_list if text in call.args[0]]

    def shape_b_or_c(self):
        self.tick(3, 9557, 18644)
        for i in range(1, 8):
            self.tick(3, 9557 + 750 * i, 18644 + 1200 * i, step=1200)
        self.tick(3, 14890.8, 27644, step=600)
        self.tick(1, 14890.8, 27644, vehicle=0)

    def test_t1_phantom_after_idle_readings(self):
        self.restart(1, 0, 0)
        for _ in range(2):
            self.tick(1, 0, vehicle=0)
        self.shape_b_or_c()
        self.assert_figures(5333.8, [5333.8], 14890.8)
        self.assertEqual(len(self.lines("interval counter rebaselined: +9557 Wh in 10 s exceeds the 57 Wh")), 1)
        self.assertFalse(self.lines("carried counter"))

    def test_t2_phantom_between_blocks(self):
        self.tick(3, 0)
        for i, wh in enumerate((700, 1400, 2100, 2629.64), 1):
            self.tick(3, wh, i * 1200, step=1200)
        self.tick(2, 2629.64, 4800)
        # The 30-minute gap is charging-to-charging, including both 10 s edges.
        self.tick(2, 9557, 4800, step=1780)
        self.tick(3, 9557, 4800)
        for i in range(1, 5):
            self.tick(3, 9557 + 750 * i, 4800 + 1200 * i, step=1200)
        self.tick(2, 12557, 9600)
        self.assert_figures(5629.64, [2629.64, 3000], 12557)
        self.assertEqual(len(self.lines("+6927 Wh in 1800 s exceeds the 1250 Wh")), 1)
        self.assertFalse(self.lines("counter continued"))

    def in_block_rise(self, **capability):
        self.tick(3, 0, **capability)
        self.tick(3, 700, 1200, step=1200, **capability)
        self.tick(3, 17853, 1210, **capability)
        self.tick(3, 18553, 2410, step=1200, **capability)
        self.tick(1, 18553, 2410, **capability)

    def test_t3_phantom_inside_open_block(self):
        basis = mock.Mock()
        self.tracker = bridge.SessionBasisTracker(self.db, basis=basis)
        self.in_block_rise()
        self.assert_figures(1400, [1400], 18553)
        self.assertEqual([call.args[0] for call in basis.observe.call_args_list], [700, 700])
        self.assertEqual(len(self.lines("interval counter rebaselined: +17153 Wh in 10 s")), 1)

    def test_t4_phantom_on_first_checkpoint_resume_step(self):
        self.tick(3, 0)
        for i in range(1, 4):
            self.tick(3, 700 * i, 1200 * i, step=1200)
        self.tracker.drain_session(write_timeout=lambda: 5)
        session_id, prefix = self.only()
        self.assertTrue(prefix["open"])
        self.restart(3, 12000, 3600)
        self.tick(3, 12000, 3600)
        self.tick(3, 12700, 4800, step=1200)
        self.tick(3, 13400, 6000, step=1200)
        self.tick(1, 13400, 6000)
        self.assertEqual(self.assert_figures(3500, [3500], 13400), session_id)
        self.assertEqual(len(self.lines("session resumed:")), 1)
        self.assertEqual(len(self.lines("rebaselined: +9900 Wh in 10 s")), 1)
        self.assertEqual(len(self.lines("resumed accumulation stands on 2100 Wh")), 1)
        self.assertFalse(self.lines("counter continued"))

    def test_t5_genuine_steps_inside_headroom(self):
        for energy in (3696, 4065.6):
            with self.subTest(energy=energy):
                self.db = FakeDB()
                self.tracker = bridge.StatusTracker(self.db)
                self.tick(3, 0)
                self.tick(3, energy, 7200, step=7200)
                self.tick(2, energy, 7200)
                self.assert_figures(energy, [energy], energy)
        self.assertFalse(self.lines("interval counter rebaselined"))
        self.db = FakeDB()
        self.tracker = bridge.StatusTracker(self.db)
        self.tick(3, 0)
        self.tick(3, 4900, 7200, step=7200)
        self.tick(3, 4910, 7210)
        self.tick(2, 4910, 7210)
        self.assert_figures(10, [10], 4910)
        self.assertEqual(len(self.lines("rebaselined: +4900 Wh in 7200 s exceeds the 4850 Wh")), 1)

    def test_t6_rollback_at_new_plug_in(self):
        for _ in range(2):
            self.tick(1, 9557, vehicle=0)
        self.tick(3, 2631, step=1800)
        self.tick(3, 3331, 1200, step=1200)
        self.tick(3, 4031, 2400, step=1200)
        self.tick(1, 4031, 2400, vehicle=0)
        self.assert_figures(1400, [1400], 4031)
        self.assertEqual(len(self.lines("interval counter rolled back: -6926 Wh in 1800 s to 2631 Wh, more than the 1250 Wh")), 1)
        self.assertFalse(self.lines("counter cleared"))
        # With an overlapping prior, neither the opening nor two readings
        # below its close may promote the raw landing level to new energy.
        _, row = self.only()
        prior = {
            "_id": "prior", "started_at": row["started_at"] - timedelta(hours=3),
            "ended_at": row["started_at"] + timedelta(seconds=10),
            "wh": 5000, "counter_close_wh": 9557,
        }
        for opening, pair in ((2631, None), (None, 3331)):
            with self.subTest(opening=opening, pair=pair):
                merged = status_tracker._merge_session(
                    prior, row, True, rolled_back=True, carried_accumulation=True,
                    block_open_wh=opening, block_open_live=opening is not None,
                    live_pair_wh=pair,
                )
                self.assertEqual((merged["_id"], merged["wh"]), ("prior", 5000))
        self.assertFalse(self.lines("counter cleared"))

    def in_block_drop(self, landing):
        self.tick(3, 0)
        self.tick(3, 1000, 3600, step=3600)
        self.tick(3, 2200, 5400, step=1800)
        self.tick(3, landing, 5410)
        self.tick(3, landing + 700, 6610, step=1200)
        self.tick(1, landing + 700, 6610)

    def test_t7_in_block_rollback_keeps_epochs(self):
        self.in_block_drop(500)
        self.assert_figures(2900, [2900], 1200)
        self.assertEqual(len(self.lines("rolled back: -1700 Wh")), 1)
        self.assertFalse(self.lines("counter reset inside the open interval"))

    def test_t8_deliverable_regrowth_still_a_reset(self):
        self.in_block_drop(40)
        self.assert_figures(2900, [2900], 740)
        self.assertEqual(len(self.lines("counter reset inside the open interval (-2160 Wh, 10 s)")), 1)
        self.assertFalse(self.lines("interval counter rolled back"))

    def test_t9_unknown_capability_keeps_generic_basis(self):
        self.in_block_rise(pilot=None, voltage=None)
        self.assert_figures(18553, [1400], 18553)
        self.assertEqual(len(self.lines("interval step dropped: 17153 Wh in 10 s exceeds the 119 Wh")), 1)
        self.assertFalse(self.lines("interval counter rebaselined"))

    def test_t10_replay_does_not_shorten_judged_gap(self):
        self.tick(3, 0)
        self.tick(3, 700, 1200, step=1200)
        # 100 s can deliver 100 Wh with headroom and floor; the last 10 s cannot.
        self.tick(3, 700, 1290, step=90, fresh=False)
        self.tick(3, 800, 1300)
        self.assertEqual(self.tracker.open_interval["wh"], 800)
        self.assertFalse(self.lines("interval counter rebaselined"))

    def test_t11_first_charging_tick_after_seed_has_no_judged_gap(self):
        # See README's accepted limits: the seed has no observed counter time.
        self.restart(1, 0, 0)
        self.shape_b_or_c()
        self.assert_figures(14890.8, [5333.8], 14890.8)
        self.assertFalse(self.lines("interval counter rebaselined"))

    def test_t12_capability_high_water_does_not_shrink(self):
        self.tick(3, 0)
        self.tick(3, 700, 1200, pilot=6, step=1200)
        self.tick(2, 700, 1200, pilot=6)
        self.assert_figures(700, [700], 700)
        self.assertFalse(self.lines("interval counter rebaselined"))

    def test_first_fresh_counter_judges_through_an_unobserved_opening(self):
        for cached in (0, None):
            with self.subTest(cached=cached):
                self.db = FakeDB()
                self.tracker = bridge.StatusTracker(self.db)
                self.journal.reset_mock()
                self.tick(1, 0, vehicle=0)
                self.tick(3, cached, 0, fresh=cached is None)
                self.tick(3, 9557, 10)
                self.tick(3, 10257, 1210, step=1200)
                self.tick(1, 10257, 1210)
                self.assert_figures(700, [700], 10257)
                self.assertEqual(len(self.lines("rebaselined: +9557 Wh in 20 s")), 1)

    def test_rollback_does_not_admit_an_impossible_charging_step(self):
        basis = mock.Mock()
        self.tracker = bridge.SessionBasisTracker(self.db, basis=basis)
        self.tick(3, 0)
        self.tick(3, 700, 1200, step=1200)
        self.tick(2, 9557, 1200)
        self.tick(3, 2631, 1500, step=290)
        self.assertEqual(self.tracker.open_interval["wh"], 0)
        self.assertEqual([call.args[0] for call in basis.observe.call_args_list], [700])
        self.assertEqual(len(self.lines("interval counter rolled back")), 1)
        self.assertFalse(self.lines("interval counter rebaselined"))

    def settled_prefix_then_restart_idle(self, *, basis=None):
        self.tick(3, 0)
        for i in range(1, 4):
            self.tick(3, 700 * i, 1200 * i, step=1200)
        self.tick(2, 2100, 3600)
        session_id, _ = self.only()
        self.restart(2, 2100, 3600, basis=basis)
        self.tick(2, 2100, 3600)
        return session_id

    def test_judgment_survives_zero_growth_pause(self):
        for landing, incident in ((12000, "rebaselined"), (500, "rolled back")):
            with self.subTest(landing=landing):
                self.db = FakeDB()
                self.tracker = bridge.StatusTracker(self.db)
                session_id = self.settled_prefix_then_restart_idle()
                self.journal.reset_mock()
                self.tick(3, landing, 3600)
                self.tick(2, landing, 3600)
                self.assertEqual(self.only()[1]["counter_close_wh"], 2100)
                self.tick(3, landing, 3600)
                self.tick(3, landing + 700, 4800, step=1200)
                self.db.lose_next_write_ack = landing == 500
                self.tick(2, landing + 700, 4800)
                self.assertEqual(self.assert_figures(2800, [2100, 700], landing + 700), session_id)
                self.assertEqual(len(self.lines(f"interval counter {incident}")), 1)
                self.assertFalse(self.lines("counter continued"))
                self.assertFalse(self.lines("counter cleared"))
                # Once that close is confirmed (including by ACK readback),
                # ordinary continuation uses the newly settled raw baseline.
                self.tick(3, landing + 700, 4800)
                self.tick(3, landing + 800, 6000, step=1200)
                self.tick(2, landing + 800, 6000)
                self.assertEqual(self.assert_figures(2900, [2100, 700, 100], landing + 800), session_id)
                self.assertEqual(len(self.lines(f"counter continued from {landing + 700} Wh")), 1)

    def test_drain_updates_rebased_checkpoint_after_ambiguous_ack(self):
        for lost_ack in (False, True):
            with self.subTest(lost_ack=lost_ack):
                self.db = FakeDB()
                self.tracker = bridge.StatusTracker(self.db)
                self.tick(3, 0)
                self.tick(3, 700, 1200, step=1200)
                self.db.lose_next_write_ack = lost_ack
                self.tracker.checkpoint_session("test", force=True)
                session_id, _ = self.only()
                self.tick(3, 1700, 1210)
                self.tracker.drain_session(write_timeout=lambda: 5)
                saved_close = self.only()[1]["counter_close_wh"]
                self.restart(3, 1700, 1210)
                self.tick(3, 1700, 2710, step=1500)
                self.tick(2, 1700, 2710)
                self.assertEqual(self.assert_figures(700, [700], 1700), session_id)
                self.assertEqual(saved_close, 1700)

    def test_rebased_merge_keeps_settled_prefix_and_live_basis(self):
        for checkpoint in (False, True):
            with self.subTest(checkpoint=checkpoint):
                self.db = FakeDB()
                self.tracker = bridge.StatusTracker(self.db)
                basis = mock.Mock()
                session_id = self.settled_prefix_then_restart_idle(basis=basis)
                self.tick(3, 12000, 3600)
                self.tick(3, 12700, 4800, step=1200)
                if checkpoint:
                    self.tracker.checkpoint_session("test", force=True)
                    key, row = self.only()
                    self.assertEqual(key, session_id)
                    self.assertEqual(row["wh"], 2800)
                    self.assertTrue(row["open"])
                self.tick(2, 12700, 4800)
                self.assertEqual(self.assert_figures(2800, [2100, 700], 12700), session_id)
                self.assertEqual([call.args[0] for call in basis.observe.call_args_list], [700])

    def test_rollback_on_first_fresh_counter_only_sets_the_baseline(self):
        for opening in ("direct", "missing", "cached"):
            with self.subTest(opening=opening):
                self.db = FakeDB()
                basis = mock.Mock()
                self.tracker = bridge.SessionBasisTracker(self.db, basis=basis)
                self.journal.reset_mock()
                for _ in range(2):
                    self.tick(1, 9557, vehicle=0)
                if opening != "direct":
                    self.tick(3, 0 if opening == "cached" else None, fresh=opening != "cached")
                self.tick(3, 2631, step=1800)
                self.tick(3, 3331, 1200, step=1200)
                self.tick(3, 4031, 2400, step=1200)
                self.tick(1, 4031, 2400, vehicle=0)
                self.assert_figures(1400, [1400], 4031)
                self.assertEqual([call.args[0] for call in basis.observe.call_args_list], [700, 700])
                self.assertEqual(len(self.lines("interval counter rolled back:")), 1)

    def test_first_fresh_counter_at_idle_level_is_carried(self):
        for opening in ("direct", "missing", "cached"):
            with self.subTest(opening=opening):
                self.db = FakeDB()
                basis = mock.Mock()
                self.tracker = bridge.SessionBasisTracker(self.db, basis=basis)
                self.journal.reset_mock()
                for _ in range(2):
                    self.tick(1, 9557, vehicle=0)
                if opening != "direct":
                    self.tick(3, 0 if opening == "cached" else None, fresh=opening != "cached")
                self.tick(3, 9557)
                self.tick(3, 10257, 1200, step=1200)
                self.tick(1, 10257, 1200, vehicle=0)
                self.assert_figures(700, [700], 10257)
                self.assertEqual([call.args[0] for call in basis.observe.call_args_list], [700])
                self.assertFalse(self.lines("interval step dropped"))

    def test_first_fresh_replug_uses_same_carry_rule_with_or_without_cached_opening(self):
        for landing, gap, expected_wh in ((9607, 20, 700), (700, 1210, 1400)):
            for opening in ("direct", "missing", "cached"):
                with self.subTest(landing=landing, opening=opening):
                    self.db = FakeDB()
                    basis = mock.Mock()
                    self.tracker = bridge.SessionBasisTracker(self.db, basis=basis)
                    self.journal.reset_mock()
                    for _ in range(2):
                        self.tick(1, 9557, vehicle=0)
                    if opening != "direct":
                        self.tick(3, 0 if opening == "cached" else None, fresh=opening != "cached")
                    self.tick(3, landing, step=gap - (10 if opening != "direct" else 0))
                    self.tick(3, landing + 700, 1200, step=1200)
                    self.tick(1, landing + 700, 1200, vehicle=0)
                    self.assert_figures(expected_wh, [700], landing + 700)
                    self.assertEqual([call.args[0] for call in basis.observe.call_args_list], [700])
                    self.assertFalse(self.lines("interval counter rolled back"))
                    self.assertFalse(self.lines("interval counter rebaselined"))

    def test_checkpoint_correction_survives_missing_timer_or_plateau(self):
        for missing_timer in (True, False):
            with self.subTest(missing_timer=missing_timer):
                self.db = FakeDB()
                self.tracker = bridge.StatusTracker(self.db)
                self.tick(3, 0)
                first = self.tick(3, 700, 1200, step=1200)
                self.tracker.note_status_revision(first, self.now)
                self.db.lose_next_write_ack = missing_timer
                self.tracker.checkpoint_session("test", force=True)
                session_id, initial = self.only()
                rejected = self.tick(3, 1700, None if missing_timer else 1210)
                rejected_at = self.now
                self.tracker.note_status_revision(rejected, self.now)
                if missing_timer:
                    self.tracker.drain_session(write_timeout=lambda: 5)
                else:
                    due = self.tracker.open_interval["checkpoint_at"]
                    with mock.patch.object(bridge.time, "monotonic", return_value=due):
                        self.tracker.consider_session_checkpoint()
                    writes = len(self.db.writes)
                    with mock.patch.object(bridge.time, "monotonic", return_value=due + 300):
                        self.tracker.consider_session_checkpoint()
                    self.assertEqual(len(self.db.writes), writes)
                saved = self.only()[1]
                self.restart(3, 1700, 1210)
                self.tick(3, 1700, 2710, step=1500)
                self.tick(2, 1700, 2710)
                self.assertEqual(self.assert_figures(700, [700], 1700), session_id)
                self.assertEqual((saved["wh"], saved["counter_close_wh"], saved["ended_at"]),
                                 (700, 1700, rejected_at))
                if missing_timer:
                    self.assertEqual(saved["intervals"], initial["intervals"])
                    self.assertEqual(saved["covered_status_updates"], initial["covered_status_updates"])

    def test_restored_opening_cannot_use_the_previous_plug_ins_charging_gap(self):
        for idle_hours in (0.5, 4, 30):
            for opening in ("direct", "missing", "cached"):
                with self.subTest(idle_hours=idle_hours, opening=opening):
                    self.db = FakeDB()
                    basis = mock.Mock()
                    self.tracker = bridge.SessionBasisTracker(self.db, basis=basis)
                    self.journal.reset_mock()
                    self.tick(3, 0)
                    for i in range(1, 4):
                        self.tick(3, 700 * i, 1200 * i, step=1200)
                    self.tick(1, 0, 3600, vehicle=0)
                    self.tick(1, 0, 3600, vehicle=0)
                    self.tick(1, 0, vehicle=0, step=idle_hours * 3600)
                    basis.reset_mock()
                    if opening != "direct":
                        self.tick(3, 0 if opening == "cached" else None, fresh=opening != "cached")
                    self.tick(3, 9557, step=20 if opening == "direct" else 10)
                    self.tick(3, 10257, 1200, step=1200)
                    self.tick(1, 10257, 1200, vehicle=0)
                    first, second = sorted(
                        self.db.data["sessions"].values(), key=lambda row: row["ended_at"]
                    )
                    self.assertEqual(first["wh"], 2100)
                    self.assertEqual((second["wh"], second["counter_close_wh"]), (700, 10257))
                    self.assertEqual([iv["wh"] for iv in second["intervals"]], [700])
                    self.assertEqual([call.args[0] for call in basis.observe.call_args_list], [700])
                    self.assertEqual(len(self.lines("interval counter rebaselined:")), 1)

    def test_deliverable_carried_opening_credits_only_growth_since_the_raw_reading(self):
        from archive_reconcile import SessionBasisAccumulator

        start, boot = self.now, self.boot
        for opening_wh, growth, credited in ((30.8, 0, 30.8), (30.8, 700, 30.8), (91, 700, 0)):
            for opening in ("direct", "missing", "cached"):
                with self.subTest(opening_wh=opening_wh, growth=growth, opening=opening):
                    self.now, self.boot = start, boot
                    self.db = FakeDB()
                    basis = SessionBasisAccumulator()
                    self.tracker = bridge.SessionBasisTracker(self.db, basis=basis)
                    self.journal.reset_mock()
                    self.tick(3, 0)
                    for i in range(1, 4):
                        self.tick(3, 700 * i, 1200 * i, step=1200)
                    self.tick(1, 2100, 3600, vehicle=0)
                    self.tick(1, 2100, 3600, vehicle=0)
                    self.tick(1, 2100, vehicle=0, step=4 * 3600)
                    if opening != "direct":
                        self.tick(3, 0 if opening == "cached" else None, fresh=opening != "cached")
                    landing = 2100 + opening_wh
                    self.tick(3, landing, 60, step=60 if opening == "direct" else 50)
                    if not growth and opening == "direct":
                        # A shutdown on the opening tick still has the measured raw span.
                        self.tracker.checkpoint_session("test", force=True)
                        (checkpoint,) = (
                            row for row in self.db.data["sessions"].values() if row.get("open")
                        )
                        self.assertAlmostEqual(checkpoint["intervals"][0]["wh"], credited)
                    if growth:
                        self.tick(3, landing + growth, 1260, step=1200)
                    self.tick(1, landing + growth, 1260 if growth else 60, vehicle=0)
                    self.assertAlmostEqual(basis.basis_for_day(self.now.date().isoformat()), 2100 + credited + growth)
                    first, second = sorted(
                        self.db.data["sessions"].values(), key=lambda row: row["ended_at"]
                    )
                    self.assertEqual(first["wh"], 2100)
                    self.assertAlmostEqual(second["wh"], credited + growth)
                    self.assertAlmostEqual(second["counter_close_wh"], landing + growth)
                    self.assertNotIn("open", second)
                    (interval,) = second["intervals"]
                    self.assertEqual(len(self.lines("interval counter rebaselined:")), int(credited == 0))
                    self.assertAlmostEqual(interval["wh"], credited + growth)

    def test_rebased_stale_seed_deduplicates_an_already_archived_step(self):
        from archive_reconcile import SessionBasisAccumulator

        for checkpoint in (False, True):
            for seed, first_growth, repeat_seed in ((1400, 2100, False), (1400, 2100, True), (1000, 1500, False)):
                with self.subTest(checkpoint=checkpoint, seed=seed, repeat_seed=repeat_seed):
                    self.db = FakeDB()
                    self.tracker = bridge.StatusTracker(self.db)
                    session_id = self.settled_prefix_then_restart_idle()
                    basis = SessionBasisAccumulator()
                    self.restart(3, seed, 3600, basis=basis)
                    if repeat_seed:
                        self.tick(3, seed, 3600)
                    self.tick(3, first_growth, 3600, step=1200)
                    self.tick(3, 12000, 3610)
                    self.tick(3, 12700, 4810, step=1200)
                    if checkpoint:
                        self.tracker.checkpoint_session("test", force=True)
                        key, row = self.only()
                        self.assertEqual((key, row["wh"], row["open"]), (session_id, 2800, True))
                        self.assertEqual([iv["wh"] for iv in row["intervals"]], [2100, 700])
                        self.db.lose_next_write_ack = True
                    self.tick(2, 12700, 4810)
                    if checkpoint:
                        self.assertTrue(self.tracker.session_recovery_pending)
                        self.tick(2, 12700, 4810)
                        self.tick(2, 12700, 4810)
                    self.assertEqual(self.assert_figures(2800, [2100, 700], 12700), session_id)
                    self.assertEqual(basis.basis_for_day(self.now.date().isoformat()), 700)

    def test_continuation_seed_trim_also_excludes_overlap_from_archive_basis(self):
        from archive_reconcile import SessionBasisAccumulator

        session_id = self.settled_prefix_then_restart_idle()
        basis = SessionBasisAccumulator()
        self.restart(3, 1400, 3600, basis=basis)
        self.tick(3, 2100, 3600, step=1200)
        self.tick(3, 2800, 4800, step=1200)
        self.db.lose_next_write_ack = True
        self.tick(2, 2800, 4800)
        self.assertTrue(self.tracker.session_recovery_pending)
        self.tick(2, 2800, 4800)
        self.tick(2, 2800, 4800)
        self.assertEqual(self.assert_figures(2800, [2100, 700], 2800), session_id)
        self.assertEqual(basis.basis_for_day(self.now.date().isoformat()), 700)

    def test_rebased_counter_revisiting_a_cleared_seed_does_not_trim_live_energy(self):
        from archive_reconcile import SessionBasisAccumulator

        for checkpoint in (False, True):
            with self.subTest(checkpoint=checkpoint):
                self.db = FakeDB()
                self.tracker = bridge.StatusTracker(self.db)
                self.journal.reset_mock()
                session_id = self.settled_prefix_then_restart_idle()
                basis = SessionBasisAccumulator()
                self.restart(3, 1400, 3600, basis=basis)
                self.tick(3, 0, 3600)
                self.tick(3, 0, 3600)
                for i in range(1, 4):
                    self.tick(3, 700 * i, 3600 + i * 1200, step=1200)
                self.tick(3, 12000, 7210)
                self.tick(3, 12700, 8410, step=1200)
                if checkpoint:
                    self.tracker.checkpoint_session("test", force=True)
                    key, row = self.only()
                    self.assertEqual((key, row["wh"], row["open"]), (session_id, 4900, True))
                    self.assertEqual([iv["wh"] for iv in row["intervals"]], [2100, 2800])
                self.tick(2, 12700, 8410)
                self.assertEqual(self.assert_figures(4900, [2100, 2800], 12700), session_id)
                self.assertEqual(basis.basis_for_day(self.now.date().isoformat()), 2800)
                self.assertFalse(self.lines("stale seed step trimmed"))

    def test_resume_corrects_timerless_baseline_without_a_live_energy_sample(self):
        self.tick(3, 0)
        self.tick(3, 700, 1200, step=1200)
        self.tracker.checkpoint_session("test", force=True)
        session_id, initial = self.only()
        self.restart(3, 1700, 1200)
        self.tick(3, 1700, None)
        self.db.lose_next_write_ack = True
        self.tracker.drain_session(write_timeout=lambda: 5)
        _, saved = self.only()
        self.assertEqual((saved["wh"], saved["counter_close_wh"], saved["ended_at"]), (700, 1700, self.now))
        self.assertEqual(saved["intervals"], initial["intervals"])
        writes = len(self.db.writes)
        self.tracker.drain_session(write_timeout=lambda: 5)
        self.assertEqual(len(self.db.writes), writes)
        self.restart(3, 1700, 1210)
        self.tick(3, 1700, 2710, step=1500)
        self.tick(2, 1700, 2710)
        self.assertEqual(self.assert_figures(700, [700], 1700), session_id)

    def test_later_ordinary_block_keeps_growth_after_settled_rollback(self):
        basis = mock.Mock()
        session_id = self.settled_prefix_then_restart_idle(basis=basis)
        self.tick(3, 2100, 3600)
        self.tick(3, 2800, 4800, step=1200)
        self.tick(2, 2800, 4800)
        self.assertEqual(self.assert_figures(2800, [2100, 700], 2800), session_id)
        self.tick(3, 500, 4800)
        self.tick(3, 1200, 6000, step=1200)
        self.tick(2, 1200, 6000)
        self.assertEqual(self.assert_figures(3500, [2100, 700, 700], 1200), session_id)
        self.tick(3, 1200, 6000)
        self.tick(3, 1300, 6600, step=600)
        self.tick(2, 1300, 6600)
        self.assertEqual(self.assert_figures(3600, [2100, 700, 700, 100], 1300), session_id)
        self.assertEqual([call.args[0] for call in basis.observe.call_args_list], [700, 700, 100])


class MergeIntervalTests(unittest.TestCase):
    """Interval lists on the merge path: concatenation, order, cap."""

    def record(self, start, intervals, wh, elapsed=3600):
        return {
            "started_at": start,
            "ended_at": start + timedelta(seconds=elapsed),
            "wh": wh,
            "elapsed": elapsed,
            "intervals": intervals,
        }

    def interval(self, start, minutes, wh):
        return {
            "started_at": start,
            "ended_at": start + timedelta(minutes=minutes),
            "wh": wh,
        }

    def test_a_merge_concatenates_intervals_in_start_order(self):
        start = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
        candidate = self.record(start, [self.interval(start, 30, 2000)], 2000)
        candidate["_id"] = "first"
        later = self.interval(start + timedelta(hours=2), 30, 1500)
        record = self.record(start + timedelta(hours=1), [later], 3500)
        merged = bridge._merge_session(candidate, record, vehicle_connected=True)
        self.assertEqual(merged["_id"], "first")
        self.assertEqual(merged["intervals"], [candidate["intervals"][0], later])
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in merged["intervals"]), merged["wh"]
        )

    def scoped_prior_and_block(self):
        """A carried prior (wh 3500, close 9500) and a block to 12000."""
        start = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
        candidate = self.record(start, [self.interval(start, 60, 3500.0)], 3500.0)
        candidate["counter_close_wh"] = 9500.0
        candidate["_id"] = "prior"
        later = self.interval(start + timedelta(minutes=90), 5, 2500.0)
        record = self.record(
            start + timedelta(minutes=90), [later], 12000.0, elapsed=7200
        )
        record["counter_close_wh"] = 12000.0
        return candidate, record

    def test_a_carried_block_on_a_scoped_prior_continues_instead_of_max(self):
        # ``block_carried`` licenses the merge (identity); it does not exempt
        # the block from the energy rule. 3500 + (12000 - 9500) = 6000.
        candidate, record = self.scoped_prior_and_block()
        merged = bridge._merge_session(
            candidate,
            record,
            True,
            plug_in_live=True,
            block_carried=True,
            block_open_wh=12000.0,
            block_seed_wh=None,
        )
        self.assertAlmostEqual(merged["wh"], 6000.0)
        self.assertEqual(merged["counter_close_wh"], 12000.0)
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in merged["intervals"]), merged["wh"]
        )

    def test_a_rejected_step_on_a_scoped_prior_keeps_the_accepted_basis(self):
        # A scoped prior (the 6000 document, wh 6000 below its close 12000) is
        # resumed; the block's accumulation (6010) excludes a 1000 Wh jump the
        # allowance rejected and holds only the 10 Wh it accepted. The raw
        # continuation delta would re-admit that jump as
        # 6000 + (13010 - 12000) = 7010, an over-count of the very energy the
        # tracker dropped, so the merge keeps the legacy accepted basis:
        # max(6000, 6010) = 6010, with the intervals summing to it.
        start = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
        candidate = self.record(
            start,
            [
                self.interval(start, 60, 3500.0),
                self.interval(start + timedelta(hours=1), 5, 2500.0),
            ],
            6000.0,
            elapsed=3900,
        )
        candidate["counter_close_wh"] = 12000.0
        candidate["_id"] = "prior"
        resume = start + timedelta(hours=2)
        record = self.record(
            resume, [self.interval(resume, 1, 10.0)], 6010.0, elapsed=7200
        )
        record["counter_close_wh"] = 13010.0
        merged = bridge._merge_session(
            candidate,
            record,
            True,
            plug_in_live=True,
            block_carried=True,
            block_open_wh=12000.0,
            block_step_rejected=True,
            carried_accumulation=True,
        )
        self.assertAlmostEqual(merged["wh"], 6010.0)
        self.assertNotAlmostEqual(merged["wh"], 7010.0)
        self.assertEqual(merged["counter_close_wh"], 13010.0)
        self.assertEqual(
            [entry["wh"] for entry in merged["intervals"]], [3500.0, 2500.0, 10.0]
        )
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in merged["intervals"]), merged["wh"]
        )

    def test_a_vouched_block_on_a_raised_prior_continues_instead_of_max(self):
        # The raised prior's wh exceeds its close by 887.6863; the block adds
        # its own 100 Wh counter growth: 16673.6263 + 100 = 16773.6263, not
        # max's 16673.6263.
        start = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
        candidate = self.record(
            start, [self.interval(start, 60, 16673.6263)], 16673.6263
        )
        candidate["counter_close_wh"] = 15785.94
        candidate["_id"] = "prior"
        later = self.interval(start + timedelta(minutes=90), 5, 100.0)
        record = self.record(
            start + timedelta(minutes=90), [later], 15885.94, elapsed=7200
        )
        record["counter_close_wh"] = 15885.94
        merged = bridge._merge_session(
            candidate,
            record,
            True,
            plug_in_live=True,
            block_carried=True,
            block_open_wh=15885.94,
            block_seed_wh=None,
        )
        self.assertAlmostEqual(merged["wh"], 16773.6263)
        self.assertEqual(merged["counter_close_wh"], 15885.94)
        self.assertAlmostEqual(
            sum(entry["wh"] for entry in merged["intervals"]), merged["wh"]
        )

    def test_a_reset_seen_block_on_a_scoped_prior_keeps_max(self):
        # ``reset_seen`` stays the one exclusion: the block's wh is the
        # per-tick accumulation, and the legacy max keeps 12000.
        candidate, record = self.scoped_prior_and_block()
        merged = bridge._merge_session(
            candidate,
            record,
            True,
            plug_in_live=True,
            block_carried=True,
            block_open_wh=12000.0,
            reset_seen=True,
        )
        self.assertAlmostEqual(merged["wh"], 12000.0)

    def test_unusable_stored_intervals_are_dropped_on_merge(self):
        start = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
        candidate = self.record(start, [], 2000)
        candidate["intervals"] = [
            {"started_at": "not-a-date", "ended_at": start, "wh": 100},
            {"started_at": start, "ended_at": start, "wh": 100},
            {"started_at": start, "ended_at": start + timedelta(minutes=10), "wh": 0},
            "junk",
        ]
        record = self.record(
            start + timedelta(hours=1), [self.interval(start, 30, 500)], 2500
        )
        with mock.patch.object(bridge, "log") as log:
            merged = bridge._merge_session(candidate, record, vehicle_connected=True)
        # Per entry, not per list: the good block survives, the corrupt ones go.
        self.assertEqual(merged["intervals"], record["intervals"])
        messages = [call.args[0] for call in log.call_args_list]
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("4 unusable interval(s) dropped", messages[0])

    def test_the_cap_keeps_the_most_recent_intervals_and_folds_the_oldest(self):
        start = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)
        stored = [
            self.interval(start + timedelta(minutes=10 * index), 5, 10.0)
            for index in range(bridge.MAX_SESSION_INTERVALS + 20)
        ]
        candidate = self.record(start, stored, 1200)
        candidate["_id"] = "first"
        newest = self.interval(start + timedelta(hours=30), 5, 7.0)
        record = self.record(start + timedelta(hours=29), [newest], 1207.0)
        merged = bridge._merge_session(candidate, record, vehicle_connected=True)
        kept = merged["intervals"]
        self.assertEqual(len(kept), bridge.MAX_SESSION_INTERVALS)
        self.assertEqual(kept[-1], newest)
        starts = [entry["started_at"] for entry in kept]
        self.assertEqual(starts, sorted(starts))
        # The oldest entries fold into one head: nothing is silently unpriced.
        head = len(stored) + 1 - bridge.MAX_SESSION_INTERVALS
        self.assertEqual(kept[0]["started_at"], stored[0]["started_at"])
        self.assertEqual(kept[0]["ended_at"], stored[head]["ended_at"])
        self.assertAlmostEqual(sum(entry["wh"] for entry in kept), 1200.0 + 7.0)
        # Aggregates still cover the whole session.
        self.assertEqual(merged["wh"], 1207.0)
        self.assertEqual(merged["started_at"], start)

    def test_a_cap_fold_is_logged_with_the_session_and_the_dropped_count(self):
        start = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)
        stored = [
            self.interval(start + timedelta(minutes=10 * index), 5, 10.0)
            for index in range(bridge.MAX_SESSION_INTERVALS + 20)
        ]
        candidate = self.record(start, stored, 1200)
        candidate["_id"] = "1792345678"
        newest = self.interval(start + timedelta(hours=30), 5, 7.0)
        record = self.record(start + timedelta(hours=29), [newest], 1207.0)
        with mock.patch.object(bridge, "log") as log:
            bridge._merge_session(candidate, record, vehicle_connected=True)
        messages = [call.args[0] for call in log.call_args_list]
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("session 1792345678", messages[0])
        # 121 entries, 100 kept: 22 oldest fold into the head.
        self.assertIn("22 oldest intervals folded", messages[0])
        self.assertIn("220 Wh", messages[0])

    def test_one_hundred_intervals_are_kept_as_they_are(self):
        start = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)
        stored = [
            self.interval(start + timedelta(minutes=10 * index), 5, 10.0)
            for index in range(bridge.MAX_SESSION_INTERVALS)
        ]
        self.assertEqual(bridge._merge_intervals(stored), stored)


class FcmTests(unittest.TestCase):
    def test_notify_prunes_dead_tokens_and_keeps_good_ones(self):
        db = FakeDB(
            {
                "fcmTokens": {
                    "good": {"token": "good"},
                    "dead": {},
                    "invalid": {},
                }
            }
        )

        def fake_send(message):
            if message.token == "dead":
                raise bridge.messaging.UnregisteredError("gone")
            if message.token == "invalid":
                raise bridge.exceptions.InvalidArgumentError("bad")
            return "ok"

        with mock.patch.object(bridge.messaging, "send", side_effect=fake_send):
            bridge.notify(db, "Charger offline")
        self.assertEqual(set(db.data["fcmTokens"]), {"good"})

    def test_notifier_sends_on_a_background_worker(self):
        db = FakeDB()
        notifier = bridge.Notifier(db)
        with mock.patch.object(bridge, "notify") as fake_notify:
            notifier.enqueue("Charger offline")
            notifier.queue.join()
        fake_notify.assert_called_once_with(
            db, "Charger offline", counter=notifier.counter
        )


class CommandTests(unittest.TestCase):
    def test_missing_created_at_sorts_first(self):
        cmds = [
            {"created_at": datetime(2026, 1, 1, 10, tzinfo=UTC)},
            {},
            {"created_at": datetime(2026, 1, 1, 9, tzinfo=UTC)},
        ]
        ordered = sorted(cmds, key=bridge._command_sort_key)
        self.assertIs(ordered[0], cmds[1])
        self.assertEqual(ordered[1]["created_at"].hour, 9)

    def test_staleness(self):
        now = datetime(2026, 1, 1, 12, tzinfo=UTC)
        fresh = {"created_at": now - timedelta(seconds=60)}
        stale = {"created_at": now - timedelta(seconds=601)}
        self.assertFalse(bridge.command_is_stale(fresh, now))
        self.assertTrue(bridge.command_is_stale(stale, now))
        self.assertFalse(bridge.command_is_stale({}, now))

    def test_pending_commands_filter_and_sort_without_order_by(self):
        db = FakeDB(
            {
                "commands": {
                    "later": {
                        "status": "pending",
                        "created_at": datetime(2026, 1, 1, 10, tzinfo=UTC),
                    },
                    "no-ts": {"status": "pending"},
                    "done": {
                        "status": "acked",
                        "created_at": datetime(2026, 1, 1, 8, tzinfo=UTC),
                    },
                }
            }
        )
        docs = bridge.pending_commands(db)
        self.assertEqual([doc.id for doc in docs], ["no-ts", "later"])


class CommandLoopTests(unittest.TestCase):
    def run_loop(self, db, polls, on_wait=None):
        session = FakeSession()
        transport = bridge.ChargerTransport(session)
        with mock.patch.object(bridge, "_stop", _StopAfter(polls, on_wait)):
            bridge.command_loop(db, _host(), None, transport, 0)
        return session

    def test_stale_command_is_failed_without_contacting_the_charger(self):
        db = FakeDB(
            {
                "commands": {
                    "old": {
                        "status": "pending",
                        "type": "pause",
                        "created_at": datetime.now(UTC)
                        - timedelta(seconds=bridge.COMMAND_MAX_AGE + 60),
                    }
                }
            }
        )
        session = self.run_loop(db, polls=1)
        self.assertEqual(session.calls, [])
        doc = db.data["commands"]["old"]
        self.assertEqual(doc["status"], "failed")
        self.assertIn("stale command", doc["error"])

    def test_failed_ack_write_sends_the_command_only_once(self):
        db = FakeDB(
            {
                "commands": {
                    "cmd": {
                        "status": "pending",
                        "type": "pause",
                        "created_at": datetime.now(UTC),
                    }
                }
            }
        )
        db.fail_writes = True

        def recover():
            db.fail_writes = False

        session = self.run_loop(db, polls=2, on_wait=recover)
        self.assertEqual([call[0] for call in session.calls], ["post"])
        self.assertEqual(db.data["commands"]["cmd"]["status"], "acked")

    def test_a_failed_config_read_settles_failed_without_a_transport(self):
        # The current policy reads /config before any send. That read raising
        # must not settle like a failed send: no `transport` field, and so no
        # "command transport: http (mqtt unavailable before publish)" line for
        # a request that never left the bridge (#168).
        db = FakeDB(
            {
                "commands": {
                    "cmd": {
                        "status": "pending",
                        "type": "set_current",
                        "amps": 16,
                        "created_at": datetime.now(UTC),
                    }
                }
            }
        )
        session = FakeSession([requests.ConnectionError("config down")])
        transport = bridge.ChargerTransport(session)
        logs = []
        with (
            mock.patch.object(bridge, "log", logs.append),
            mock.patch.object(bridge, "_stop", _StopAfter(1)),
        ):
            bridge.command_loop(db, _host(), None, transport, 0)
        doc = db.data["commands"]["cmd"]
        self.assertEqual(doc["status"], "failed")
        self.assertNotIn("transport", doc)
        self.assertIn("config read failed (ConnectionError)", doc["error"])
        # Only the policy read reached the charger; no command was sent.
        self.assertEqual([call[1] for call in session.calls], ["http://charger/config"])
        self.assertFalse([line for line in logs if "command transport" in line], logs)
        self.assertFalse([line for line in logs if "mqtt unavailable" in line], logs)


class AckCommandLoopTests(unittest.TestCase):
    """A successful ack command writes ``status/notifications.acks`` (D5)."""

    def command(self, notification_id="fault.no_ground"):
        return {
            "status": "pending",
            "type": "ack_notification",
            "notification_id": notification_id,
            "created_at": datetime.now(UTC),
        }

    def run_loop(self, db, responses, polls=1, on_wait=None):
        session = FakeSession(responses)
        transport = bridge.ChargerTransport(session)
        with mock.patch.object(bridge, "_stop", _StopAfter(polls, on_wait)):
            bridge.command_loop(db, _host(), None, transport, 0)
        return session

    def test_a_successful_ack_posts_once_and_records_the_ack(self):
        db = FakeDB({"commands": {"cmd": self.command()}})
        session = self.run_loop(db, [FakeResponse(200, text="acknowledged")])

        self.assertEqual(len(session.calls), 1)
        method, url, kwargs = session.calls[0]
        self.assertEqual(method, "post")
        self.assertEqual(url, "http://charger/notifications/ack")
        self.assertEqual(kwargs["params"], {"id": "fault.no_ground"})

        acks = db.data["status"]["notifications"]["acks"]
        self.assertEqual(list(acks), ["fault.no_ground"])
        self.assertIsInstance(acks["fault.no_ground"], int)
        self.assertLess(abs(acks["fault.no_ground"] - int(time.time())), 60)

        doc = db.data["commands"]["cmd"]
        self.assertEqual(doc["status"], "acked")
        self.assertEqual(doc["transport"], "http")

    def test_the_ack_write_is_a_nested_merge_that_spares_the_health_doc(self):
        seed = {
            "reachable": True,
            "source": "http",
            "gates": {"settings_known": True, "relay_health_known": True},
            "counters": {"nogndcount": 7, "gfcicount": 0, "stuckcount": 0},
            "advisories": [{"id": "fault.no_ground", "acked": False}],
            "alerted": {"fault.no_ground:7": 1794177153},
            "checked_at": 1794177153,
            "updated_at": "stamp",
        }
        db = FakeDB(
            {
                "commands": {"cmd": self.command()},
                "status": {"notifications": dict(seed)},
            }
        )
        self.run_loop(db, [FakeResponse(200)])

        stored = db.data["status"]["notifications"]
        self.assertEqual(list(stored["acks"]), ["fault.no_ground"])
        for key, value in seed.items():
            self.assertEqual(stored[key], value, key)
        # A nested merge, not a list-element write: one set(), merge=True.
        write = [w for w in db.writes if w[1] == "status"][0]
        self.assertEqual(write[0], "set")
        self.assertEqual(list(write[3]), ["acks"])
        self.assertEqual(list(write[3]["acks"]), ["fault.no_ground"])
        self.assertIs(write[4], True)

    def test_two_acks_for_different_ids_both_survive(self):
        # Firestore deep-merges a nested map, so successive acks accumulate:
        # the second write must add to the first, not replace the acks map.
        first = self.command("fault.no_ground")
        second = self.command("wear.relay_cold_open")
        second["created_at"] = first["created_at"] + timedelta(seconds=1)
        db = FakeDB({"commands": {"one": first, "two": second}})

        session = self.run_loop(db, [FakeResponse(200), FakeResponse(200)])

        self.assertEqual(
            [call[2]["params"]["id"] for call in session.calls],
            ["fault.no_ground", "wear.relay_cold_open"],
        )
        acks = db.data["status"]["notifications"]["acks"]
        self.assertEqual(set(acks), {"fault.no_ground", "wear.relay_cold_open"})
        self.assertTrue(all(isinstance(value, int) for value in acks.values()))
        self.assertEqual(
            len([w for w in db.writes if w[1] == "status"]),
            2,
        )

    def test_a_404_writes_no_ack_and_fails_with_the_reason(self):
        db = FakeDB({"commands": {"cmd": self.command()}})
        self.run_loop(db, [FakeResponse(404)])

        self.assertNotIn("status", db.data)
        doc = db.data["commands"]["cmd"]
        self.assertEqual(doc["status"], "failed")
        self.assertEqual(doc["error"], "no such active notification")
        self.assertEqual(doc["transport"], "http")

    def test_a_400_writes_no_ack_and_fails_with_the_reason(self):
        db = FakeDB({"commands": {"cmd": self.command()}})
        self.run_loop(db, [FakeResponse(400)])
        self.assertNotIn("status", db.data)
        doc = db.data["commands"]["cmd"]
        self.assertEqual(doc["status"], "failed")
        self.assertEqual(doc["error"], "id required")

    def test_a_405_writes_no_ack_and_fails_with_the_reason(self):
        db = FakeDB({"commands": {"cmd": self.command()}})
        self.run_loop(db, [FakeResponse(405, text="Method Not Allowed")])
        self.assertNotIn("status", db.data)
        doc = db.data["commands"]["cmd"]
        self.assertEqual(doc["status"], "failed")
        self.assertIn("acknowledgement refused", doc["error"])

    def test_an_unreachable_charger_writes_no_ack(self):
        db = FakeDB({"commands": {"cmd": self.command()}})
        self.run_loop(db, [requests.ConnectionError("unreachable")])
        self.assertNotIn("status", db.data)
        doc = db.data["commands"]["cmd"]
        self.assertEqual(doc["status"], "failed")
        self.assertIn("ConnectionError", doc["error"])

    def test_a_malformed_id_fails_before_any_request_or_write(self):
        db = FakeDB({"commands": {"cmd": self.command("Fault.No_Ground")}})
        session = self.run_loop(db, [])
        self.assertEqual(session.calls, [])
        self.assertNotIn("status", db.data)
        doc = db.data["commands"]["cmd"]
        self.assertEqual(doc["status"], "failed")
        self.assertEqual(doc["error"], "invalid notification id")
        self.assertNotIn("transport", doc)

    def test_a_failed_ack_write_still_settles_the_command_acked(self):
        # The charger acknowledged; only Firestore failed. The command is acked
        # and the next poll repairs the visible state from the gateway's flag.
        db = FakeDB({"commands": {"cmd": self.command()}})
        db.fail_writes = True

        def recover():
            db.fail_writes = False

        session = self.run_loop(db, [FakeResponse(200)], polls=2, on_wait=recover)
        self.assertEqual([call[0] for call in session.calls], ["post"])
        self.assertEqual(db.data["commands"]["cmd"]["status"], "acked")

    def test_the_ack_write_precedes_the_command_settlement(self):
        db = FakeDB({"commands": {"cmd": self.command()}})
        self.run_loop(db, [FakeResponse(200)])
        order = [(w[1], w[2]) for w in db.writes]
        self.assertEqual(order, [("status", "notifications"), ("commands", "cmd")])


class FakeMergeTests(unittest.TestCase):
    """Pin the fake's ``merge=True`` semantics against the SDK's write mask."""

    def test_an_empty_map_replaces_the_stored_map(self):
        # The mask names the empty map's own path, so the server clears the
        # field; modelling it as a no-op would hide a clearing writer's bug.
        db = FakeDB({"d": {"doc": {"m": {"a": 1}, "keep": 2}}})
        db.collection("d").document("doc").set({"m": {}}, merge=True)
        self.assertEqual(db.data["d"]["doc"], {"m": {}, "keep": 2})

    def test_a_non_empty_nested_map_still_deep_merges(self):
        db = FakeDB({"d": {"doc": {"m": {"a": 1}}}})
        db.collection("d").document("doc").set({"m": {"b": 2}}, merge=True)
        self.assertEqual(db.data["d"]["doc"]["m"], {"a": 1, "b": 2})


class SyncScheduleTests(unittest.TestCase):
    def test_only_changed_events_are_posted_and_surplus_deleted(self):
        matching = {
            "id": 1,
            "state": "active",
            "time": "10:00:00",
            "days": ["monday"],
        }
        session = FakeSession(
            [
                FakeResponse(200, [matching, {"id": 9, "state": "active"}]),
                FakeResponse(200),
                FakeResponse(200),
            ]
        )
        events = [
            matching,
            {"id": 2, "state": "disabled", "time": "11:00:00", "days": ["monday"]},
        ]
        bridge.sync_schedule(session, _host(), None, events)
        methods = [call[0] for call in session.calls]
        self.assertEqual(methods, ["get", "post", "delete"])
        self.assertEqual(session.calls[1][2]["json"]["id"], 2)
        self.assertTrue(session.calls[2][1].endswith("/schedule/9"))


class SchedulePlanResponseTests(unittest.TestCase):
    """_schedule_plan parsing and the loop's window feed (issue #95)."""

    def _sink(self, db):
        """A real sink whose policy writes every trigger (pinned clock)."""
        tracker = bridge.StatusTracker(db)
        tracker.seeded = True
        tracker.has_state = True
        tracker.state = 1
        tracker.previous_state = 1
        tracker.charger_online = True
        sink = bridge.StatusSink(
            db,
            tracker,
            _RecordingNotifier(),
            policy=bridge.WritePolicy(
                bridge.WritePolicyConfig(min_gap=0), clock=lambda: 0.0
            ),
        )
        # One observation first, so the window ride-alongs a policy that has
        # a baseline write (the bridge start order: status before schedule).
        sink.apply_status(bridge.parse_status(_status_payload()), "http")
        return sink

    def test_an_empty_firmware_plan_is_an_empty_object(self):
        session = FakeSession([FakeResponse(200, [])])
        self.assertEqual(bridge._schedule_plan(session, _host(), None), {})

    def test_a_non_empty_list_is_still_malformed(self):
        session = FakeSession([FakeResponse(200, [1])])
        with self.assertRaises(ValueError):
            bridge._schedule_plan(session, _host(), None)

    def test_an_object_is_returned_unchanged(self):
        plan = {"current_event": {"id": 1}}
        session = FakeSession([FakeResponse(200, plan)])
        self.assertEqual(bridge._schedule_plan(session, _host(), None), plan)

    def test_the_schedule_loop_publishes_the_empty_state_without_an_error(self):
        db = FakeDB()
        sink = self._sink(db)
        stop = _RecordingStop(1)
        transport = bridge.ChargerTransport(FakeSession([FakeResponse(200, [])]))
        logs = []
        with (
            mock.patch.object(bridge, "_stop", stop),
            mock.patch.object(bridge, "log", logs.append),
        ):
            bridge.schedule_loop(db, _host(), None, transport, 60, 300, sink)
        schedule = db.data["status"]["current"].get("schedule")
        self.assertEqual(schedule, {"in_window": False, "active_rule_id": None})
        self.assertFalse([line for line in logs if "schedule plan failed" in line])

    def test_the_schedule_loop_logs_a_malformed_plan(self):
        db = FakeDB()
        sink = mock.Mock()
        stop = _RecordingStop(1)
        transport = bridge.ChargerTransport(FakeSession([FakeResponse(200, [1])]))
        logs = []
        with (
            mock.patch.object(bridge, "_stop", stop),
            mock.patch.object(bridge, "log", logs.append),
        ):
            bridge.schedule_loop(db, _host(), None, transport, 60, 300, sink)
        sink.note_schedule.assert_not_called()
        self.assertTrue(
            any(
                "schedule plan failed (ValueError: schedule plan is not a JSON object)"
                in line
                for line in logs
            )
        )

    def test_the_schedule_loop_feeds_the_window_through_the_sink(self):
        # Issue #95: the loop never writes status/current itself. It hands
        # the firmware's window, mapped through the event-id->rule-id mapping
        # that actually synced, to the write policy -- every tick, changed or
        # not; the sink decides what a change is worth.
        db = FakeDB()
        db.data["schedule"] = {
            "current": {
                "enabled": True,
                "rules": [
                    {
                        "id": "a",
                        "days": [0],
                        "start": "23:00",
                        "end": "23:30",
                        "amps": 20,
                    }
                ],
            }
        }
        sink = mock.Mock()
        plan = {
            "current_event": {"id": 1, "state": "active", "duration": 1800},
            "next_event_delay": 600,
        }
        stop = _RecordingStop(2)
        transport = bridge.ChargerTransport(
            FakeSession(
                [
                    FakeResponse(200, []),  # GET /schedule (first sync)
                    FakeResponse(200),  # POST event 1
                    FakeResponse(200),  # POST event 2
                    FakeResponse(200, plan),  # GET /schedule/plan
                    FakeResponse(200, plan),  # second tick: sync not due again
                ]
            )
        )
        with mock.patch.object(bridge, "_stop", stop):
            bridge.schedule_loop(db, _host(), None, transport, 60, 300, sink)
        window = {"in_window": True, "active_rule_id": "a"}
        self.assertEqual(
            sink.note_schedule.call_args_list,
            [mock.call(window), mock.call(window)],
        )
        # The loop itself wrote nothing: every status/current write belongs
        # to the write policy.
        self.assertEqual(db.writes, [])


class ChargerSessionTests(unittest.TestCase):
    def test_factory_disables_ambient_proxies_and_netrc(self):
        with bridge.make_charger_session() as session:
            self.assertIs(session.trust_env, False)

    def test_factory_bounds_the_pool(self):
        session = bridge.make_charger_session()
        self.addCleanup(session.close)
        for url in ("http://charger", "https://charger"):
            adapter = session.get_adapter(url)
            self.assertEqual(adapter._pool_connections, 1)
            self.assertEqual(adapter._pool_maxsize, 2)
            self.assertEqual(adapter.max_retries.total, 0)

    def test_transport_forwards_utf8_auth_to_the_given_session(self):
        session = FakeSession([FakeResponse(200, {"ok": True}) for _ in range(3)])
        transport = bridge.ChargerTransport(session)
        for method in ("get", "post", "delete"):
            with self.subTest(method=method):
                url = f"http://charger/{method}"
                resp = getattr(transport, method)(url, timeout=(2, 8), auth=("user", "páss"))
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(session.calls[-1], (
                    method, url, {"timeout": (2, 8), "auth": (b"user", b"p\xc3\xa1ss")},
                ))
        self.assertEqual(len(session.calls), 3)


class _SlowSession:
    """Session that records whether two calls were ever in flight together."""

    def __init__(self, delay=0.02):
        self._delay = delay
        self._guard = threading.Lock()
        self._in_flight = 0
        self.overlapped = False
        self.calls = 0

    def get(self, url, **kwargs):
        with self._guard:
            self._in_flight += 1
            if self._in_flight > 1:
                self.overlapped = True
        time.sleep(self._delay)
        with self._guard:
            self._in_flight -= 1
            self.calls += 1
        return FakeResponse(200)


class ChargerTransportTests(unittest.TestCase):
    def test_serialises_concurrent_calls(self):
        session = _SlowSession()
        transport = bridge.ChargerTransport(session)
        threads = [
            threading.Thread(target=transport.get, args=("http://charger/status",))
            for _ in range(4)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertFalse(session.overlapped)
        self.assertEqual(session.calls, 4)

    def test_lock_is_released_when_the_call_raises(self):
        class _FailOnceSession:
            def __init__(self):
                self.calls = 0

            def get(self, url, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    raise requests.ConnectionError("charger unreachable")
                return FakeResponse(200)

        transport = bridge.ChargerTransport(_FailOnceSession())
        with self.assertRaises(requests.ConnectionError):
            transport.get("http://charger/status", timeout=5)

        finished = threading.Event()

        def follow_up():
            transport.get("http://charger/status", timeout=5)
            finished.set()

        # A later call from another thread only runs if the failed call released
        # the lock; the wait is bounded so a leak fails instead of hanging.
        worker = threading.Thread(target=follow_up, daemon=True)
        worker.start()
        worker.join(timeout=5)
        self.assertTrue(finished.is_set(), "lock was not released after the raise")


class _RecordingStop:
    """Stop event stand-in: records each wait and sets after `polls` waits."""

    def __init__(self, polls):
        self._polls = polls
        self.waits = []

    def is_set(self):
        return len(self.waits) >= self._polls

    def wait(self, seconds):
        self.waits.append(seconds)
        return self.is_set()


class LoopJitterTests(unittest.TestCase):
    def run_config(self, polls, interval, **kwargs):
        stop = _RecordingStop(polls)
        transport = bridge.ChargerTransport(FakeSession())
        with mock.patch.object(bridge, "_stop", stop):
            bridge.config_loop(FakeDB(), _host(), None, transport, interval, **kwargs)
        return stop.waits

    def run_schedule(self, polls, interval, **kwargs):
        stop = _RecordingStop(polls)
        transport = bridge.ChargerTransport(FakeSession([FakeResponse(200, {})]))
        with mock.patch.object(bridge, "_stop", stop):
            bridge.schedule_loop(
                FakeDB(), _host(), None, transport, interval, 300, mock.Mock(), **kwargs
            )
        return stop.waits

    def test_config_offsets_only_the_first_iteration(self):
        waits = self.run_config(2, 60, initial_delay=bridge.CONFIG_INITIAL_DELAY)
        self.assertEqual(waits, [bridge.CONFIG_INITIAL_DELAY, 60])

    def test_schedule_offsets_only_the_first_iteration(self):
        waits = self.run_schedule(2, 60, initial_delay=bridge.SCHEDULE_INITIAL_DELAY)
        self.assertEqual(waits, [bridge.SCHEDULE_INITIAL_DELAY, 60])

    def test_no_offset_without_an_initial_delay(self):
        self.assertEqual(self.run_config(1, 60), [60])
        self.assertEqual(self.run_schedule(1, 60), [60])

    def test_a_config_write_failure_in_http_mode_is_one_error_per_interval(self):
        # Flag-off parity: with no MQTT event to wait on, a failed write is the
        # loop's own error and the tail wait is still the interval.
        db = FakeDB()
        db.fail_writes = True
        stop = _RecordingStop(2)
        transport = bridge.ChargerTransport(
            FakeSession([FakeResponse(200, {"firmware": "master"})] * 2)
        )
        logs = []
        with (
            mock.patch.object(bridge, "_stop", stop),
            mock.patch.object(bridge, "log", logs.append),
        ):
            bridge.config_loop(db, _host(), None, transport, 60)
        self.assertEqual(stop.waits, [60, 60])
        self.assertEqual(len(logs), 2)
        self.assertTrue(all(line.startswith("config loop error") for line in logs))

    def test_pollers_start_at_different_offsets(self):
        self.assertTrue(0 < bridge.CONFIG_INITIAL_DELAY < bridge.SCHEDULE_INITIAL_DELAY)


class LoopWiringTests(unittest.TestCase):
    def test_run_shares_charger_transport_and_credentials(self):
        transport = bridge.ChargerTransport(FakeSession())
        host = _host()
        auth = ("bridge-user", token_hex(16))
        calls = {}
        threads = []

        def spy(name):
            def record(*args, **kwargs):
                calls[name] = args

            return record

        class _ThreadSpy:
            def __init__(self, target, args, kwargs=None, daemon=None):
                self.target = target
                self.args = args
                self.kwargs = kwargs or {}
                self.daemon = daemon
                threads.append(self)

            def start(self):
                self.target(*self.args, **self.kwargs)

            def join(self, timeout=None):
                pass  # the reconcile loop's bounded shutdown join (#161)

        settings_spy = spy("settings")
        reconcile_spy = spy("reconcile")
        with (
            mock.patch.object(bridge, "status_loop", spy("status")),
            mock.patch.object(bridge, "config_loop", spy("config")),
            mock.patch.object(bridge, "schedule_loop", spy("schedule")),
            mock.patch.object(bridge, "command_loop", spy("command")),
            mock.patch.object(bridge, "settings_loop", settings_spy),
            mock.patch.object(bridge, "notifications_loop", spy("notifications")),
            mock.patch.object(bridge, "claims_loop", spy("claims")),
            mock.patch.object(bridge, "reconcile_loop", reconcile_spy),
            mock.patch.object(bridge.threading, "Thread", _ThreadSpy),
            # #212 PR-3: run() builds the session-basis tracker (the
            # StatusTracker subclass that mirrors deltas into the archive
            # reconciler's basis), so that is the construction to intercept.
            mock.patch.object(bridge, "SessionBasisTracker") as tracker,
            mock.patch.object(bridge, "Notifier"),
        ):
            bridge.run(
                FakeDB(),
                host,
                auth,
                (10, 60, 60, 300, 5, 60, 300),
                transport,
                bridge.WatchdogConfig(),
            )

        self.assertEqual(
            set(calls),
            {
                "status",
                "config",
                "schedule",
                "command",
                "settings",
                "notifications",
                "claims",
                "reconcile",
            },
        )
        for name, args in calls.items():
            # The reconcile loop (#161) talks to Firestore and the sink, not
            # to the charger: no host, no transport.
            if name != "reconcile":
                self.assertIs(args[1], host, f"{name} loop got another charger host")
            if name not in ("settings", "reconcile"):
                self.assertIs(args[2], auth, f"{name} loop got different charger credentials")
                self.assertIs(args[3], transport, f"{name} loop got another transport")
        self.assertIs(calls["status"][7].auth, auth)
        # #95: the schedule loop feeds the same sink the status loop
        # schedules writes through -- one write policy, one document owner.
        self.assertIs(calls["schedule"][6], calls["status"][10])
        # #159: the claims loop reads the same claims holder the trigger
        # sources feed.
        self.assertIsInstance(calls["claims"][4], bridge.ClaimsObservations)
        # #161: the day reconciler reads the same sink (its gather borrows
        # the sink's apply lock) and gets the charger-side sample stream the
        # status loop feeds, on the validated cadence.
        self.assertIs(calls["reconcile"][1], calls["status"][10])
        self.assertIsInstance(calls["reconcile"][2], bridge.ChargerDayCounter)
        self.assertIsInstance(calls["reconcile"][3], bridge.DayReconciler)
        self.assertEqual(calls["reconcile"][4], 3600.0)
        self.assertEqual(
            calls["settings"], (mock.ANY, host, bridge.DEFAULT_CHARGER_HOST, 60)
        )
        self.assertEqual(len(threads), 7)
        for thread in threads:
            if thread.target not in (settings_spy, reconcile_spy):
                self.assertIs(thread.args[1], host)
                self.assertIs(thread.args[3], transport)
            self.assertTrue(thread.daemon)
        # The health poll classifies against the observations the status and
        # config loops feed it (D6).
        self.assertIsInstance(calls["notifications"][5], bridge.LiveObservations)
        tracker.return_value.seed.assert_called_once_with()

    def test_run_leaves_shutdown_logging_to_main(self):
        """main() owns lifecycle logging: run() must not log a second stop line."""
        transport = bridge.ChargerTransport(FakeSession())
        with (
            mock.patch.object(bridge, "status_loop"),
            mock.patch.object(bridge, "config_loop"),
            mock.patch.object(bridge, "schedule_loop"),
            mock.patch.object(bridge, "notifications_loop"),
            mock.patch.object(bridge, "command_loop"),
            mock.patch.object(bridge.threading, "Thread"),
            mock.patch.object(bridge, "SessionBasisTracker"),
            mock.patch.object(bridge, "Notifier"),
            mock.patch.object(bridge, "log") as fake_log,
        ):
            bridge.run(
                FakeDB(),
                _host(),
                None,
                (10, 60, 60, 300, 5, 60, 300),
                transport,
                bridge.WatchdogConfig(),
            )

        self.assertEqual([call.args[0] for call in fake_log.call_args_list], [])


class WatchdogConfigTests(unittest.TestCase):
    """WATCHDOG_* parsing: defaults, overrides, and loud failures."""

    def parse(self, **env):
        with (
            mock.patch.dict(bridge._FILE_ENV, {}, clear=True),
            mock.patch.dict(os.environ, env, clear=True),
        ):
            return bridge.watchdog_config()

    def test_defaults(self):
        self.assertEqual(self.parse(), bridge.WatchdogConfig(True, 5, 1800.0, 1, False, False))

    def test_overrides(self):
        config = self.parse(
            WATCHDOG_ENABLED="false",
            WATCHDOG_FAILURES="5",
            WATCHDOG_COOLDOWN_SEC="120",
            WATCHDOG_MAX_PER_HOUR="2",
            WATCHDOG_RESTART_WHILE_CHARGING="yes",
            WATCHDOG_AUTO_RESTART="yes",
        )
        self.assertEqual(config, bridge.WatchdogConfig(False, 5, 1800.0, 1, True, True))

    def test_bad_numbers_fail_loudly(self):
        for env in (
            {"WATCHDOG_FAILURES": "three"},
            {"WATCHDOG_FAILURES": "0"},
            {"WATCHDOG_COOLDOWN_SEC": "-1"},
            {"WATCHDOG_COOLDOWN_SEC": "soon"},
            {"WATCHDOG_MAX_PER_HOUR": "0"},
        ):
            with self.subTest(env=env), self.assertRaises(ValueError):
                self.parse(**env)

    def test_bad_boolean_fails_loudly(self):
        with self.assertRaises(ValueError):
            self.parse(WATCHDOG_ENABLED="maybe")
        with self.assertRaises(ValueError):
            self.parse(WATCHDOG_RESTART_WHILE_CHARGING="2")
        with self.assertRaises(ValueError):
            self.parse(WATCHDOG_AUTO_RESTART="maybe")

    def test_non_finite_numbers_fail_loudly(self):
        for name in (
            "WATCHDOG_COOLDOWN_SEC",
            "WATCHDOG_FAILURES",
            "WATCHDOG_MAX_PER_HOUR",
        ):
            for value in ("nan", "inf", "-inf", "Infinity"):
                with (
                    self.subTest(variable=name, value=value),
                    self.assertRaises(ValueError) as raised,
                ):
                    self.parse(**{name: value})
                self.assertIn(name, str(raised.exception))

    def test_finite_numbers_still_parse(self):
        config = self.parse(
            WATCHDOG_COOLDOWN_SEC="3600.5",
            WATCHDOG_FAILURES="1",
            WATCHDOG_MAX_PER_HOUR="24",
        )
        self.assertEqual(config, bridge.WatchdogConfig(True, 1, 3600.5, 1, False))
        # Old env overrides are accepted but cannot weaken the guard.
        self.assertEqual(self.parse(WATCHDOG_COOLDOWN_SEC="0").cooldown, 1800.0)


class WatchdogConfigExitTests(unittest.TestCase):
    """main()'s fail-loud wiring: a bad WATCHDOG_* value stops the bridge."""

    def exit_message(self, **env):
        with (
            mock.patch.dict(bridge._FILE_ENV, {}, clear=True),
            mock.patch.dict(os.environ, env, clear=True),
        ):
            with self.assertRaises(SystemExit) as raised:
                bridge.watchdog_config_or_exit()
        return str(raised.exception.code)

    def test_bad_values_exit_naming_the_variable(self):
        cases = {
            "WATCHDOG_ENABLED": "maybe",
            "WATCHDOG_FAILURES": "three",
            "WATCHDOG_COOLDOWN_SEC": "-1",
            "WATCHDOG_MAX_PER_HOUR": "0",
            "WATCHDOG_RESTART_WHILE_CHARGING": "2",
        }
        for name, value in cases.items():
            with self.subTest(variable=name):
                self.assertIn(name, self.exit_message(**{name: value}))

    def test_non_finite_values_exit_naming_the_variable(self):
        for name in (
            "WATCHDOG_COOLDOWN_SEC",
            "WATCHDOG_FAILURES",
            "WATCHDOG_MAX_PER_HOUR",
        ):
            for value in ("nan", "inf", "-inf"):
                with self.subTest(variable=name, value=value):
                    self.assertIn(name, self.exit_message(**{name: value}))

    def test_a_valid_config_is_returned(self):
        with (
            mock.patch.dict(bridge._FILE_ENV, {}, clear=True),
            mock.patch.dict(os.environ, {"WATCHDOG_FAILURES": "5"}, clear=True),
        ):
            self.assertEqual(
                bridge.watchdog_config_or_exit(),
                bridge.WatchdogConfig(),
            )


class RecoveryDecisionTests(unittest.TestCase):
    """The pure decision matrix: every guard and every action."""

    NOW = datetime(2026, 10, 20, 12, tzinfo=UTC)

    def decide(self, **overrides):
        inputs = {
            "now": self.NOW,
            "consecutive_failures": 3,
            "threshold": 3,
            "http_reachable": True,
            "controller_ok": True,
            "charging": False,
            "last_attempt_at": None,
            "attempts_in_window": (),
            "window": bridge.WATCHDOG_WINDOW,
            "max_attempts": 3,
            "cooldown": 600,
            "restart_while_charging": False,
            "enabled": True,
            "mqtt_ready": False,
            "auto_restart": True,
        }
        inputs.update(overrides)
        return bridge.recovery_decision(**inputs)

    def test_below_threshold_does_nothing(self):
        self.assertEqual(self.decide(consecutive_failures=2)["action"], "none")

    def test_success_resets_the_streak(self):
        self.assertEqual(self.decide(consecutive_failures=0)["action"], "none")

    def test_healthy_controller_behind_failing_http_restarts_the_gateway(self):
        decision = self.decide()
        self.assertEqual(decision["action"], "restart_gateway")
        self.assertEqual(decision["transport"], "http")
        self.assertEqual(decision["alert"], bridge.WATCHDOG_ALERT_RESTART)

    def test_unhealthy_controller_restarts_the_evse(self):
        decision = self.decide(controller_ok=False)
        self.assertEqual(decision["action"], "restart_evse")
        self.assertEqual(decision["transport"], "http")
        self.assertEqual(decision["alert"], bridge.WATCHDOG_ALERT_RESTART_EVSE)

    def test_http_dead_without_mqtt_alerts_and_never_restarts(self):
        decision = self.decide(http_reachable=False)
        self.assertEqual(decision["action"], "alert")
        self.assertEqual(decision["transport"], None)
        self.assertEqual(decision["alert"], bridge.WATCHDOG_ALERT_FAILED)

    def test_http_dead_with_mqtt_ready_alerts_instead_of_restarting(self):
        decision = self.decide(http_reachable=False, mqtt_ready=True)
        self.assertEqual(decision["action"], "alert")
        self.assertIsNone(decision["transport"])
        self.assertEqual(decision["alert"], bridge.WATCHDOG_ALERT_HTTP_ONLY)

    def test_stale_controller_fault_cannot_trigger_an_mqtt_restart(self):
        decision = self.decide(
            http_reachable=False, mqtt_ready=True, controller_ok=False
        )
        self.assertEqual(decision["action"], "alert")
        self.assertIsNone(decision["transport"])
        self.assertEqual(decision["alert"], bridge.WATCHDOG_ALERT_HTTP_ONLY)

    def test_mqtt_ready_does_not_change_the_http_transport(self):
        # A ready link is only the fallback: an answering HTTP server keeps the
        # restart on HTTP.
        decision = self.decide(mqtt_ready=True)
        self.assertEqual(decision["action"], "restart_gateway")
        self.assertEqual(decision["transport"], "http")

    def test_both_transports_down_alerts_only(self):
        decision = self.decide(http_reachable=False, mqtt_ready=False)
        self.assertEqual(decision["action"], "alert")
        self.assertEqual(decision["reason"], "charger unreachable over HTTP and MQTT")
        self.assertIsNone(decision["transport"])
        self.assertEqual(decision["alert"], bridge.WATCHDOG_ALERT_FAILED)

    def test_cooldown_blocks_a_restart(self):
        decision = self.decide(last_attempt_at=self.NOW - timedelta(seconds=60))
        self.assertEqual(decision["action"], "none")
        self.assertIn("cooldown", decision["reason"])
        self.assertEqual(decision["alert"], bridge.WATCHDOG_ALERT_BLOCKED_COOLDOWN)

    def test_cooldown_expires(self):
        decision = self.decide(last_attempt_at=self.NOW - timedelta(seconds=601))
        self.assertEqual(decision["action"], "restart_gateway")

    def test_hourly_cap_blocks_a_restart(self):
        attempts = (self.NOW - timedelta(minutes=5),) * 3
        decision = self.decide(
            attempts_in_window=attempts,
            last_attempt_at=self.NOW - timedelta(hours=1, seconds=1),
        )
        self.assertEqual(decision["action"], "none")
        self.assertIn("hourly cap", decision["reason"])
        self.assertEqual(decision["alert"], bridge.WATCHDOG_ALERT_BLOCKED_CAP)

    def test_window_expiry_frees_the_cap(self):
        attempts = (self.NOW - timedelta(seconds=3601),) * 3
        decision = self.decide(
            attempts_in_window=attempts,
            last_attempt_at=self.NOW - timedelta(seconds=3601),
        )
        self.assertEqual(decision["action"], "restart_gateway")

    def test_charging_blocks_a_restart(self):
        decision = self.decide(charging=True)
        self.assertEqual(decision["action"], "none")
        self.assertIn("charging", decision["reason"])
        self.assertEqual(decision["alert"], bridge.WATCHDOG_ALERT_BLOCKED_CHARGING)
        self.assertIn("WATCHDOG_RESTART_WHILE_CHARGING", decision["alert"])
        self.assertNotEqual(decision["alert"], bridge.WATCHDOG_ALERT_FAILED)

    def test_charging_is_allowed_when_configured(self):
        decision = self.decide(charging=True, restart_while_charging=True)
        self.assertEqual(decision["action"], "restart_gateway")

    def test_guard_precedence_is_charging_then_cap_then_cooldown(self):
        """All guards satisfied at once: the earlier guard owns the push body."""
        cap_spent = (self.NOW - timedelta(minutes=5),) * 3
        recent_attempt = self.NOW - timedelta(seconds=60)
        cases = (
            (
                "charging",
                {
                    "charging": True,
                    "attempts_in_window": cap_spent,
                    "last_attempt_at": recent_attempt,
                },
                "charging in progress; WATCHDOG_RESTART_WHILE_CHARGING is off",
                bridge.WATCHDOG_ALERT_BLOCKED_CHARGING,
            ),
            (
                "cap",
                {
                    "charging": True,
                    "restart_while_charging": True,
                    "attempts_in_window": cap_spent,
                    "last_attempt_at": recent_attempt,
                },
                "hourly cap reached (3/3 attempts)",
                bridge.WATCHDOG_ALERT_BLOCKED_CAP,
            ),
            (
                "cooldown",
                {
                    "charging": True,
                    "restart_while_charging": True,
                    "last_attempt_at": recent_attempt,
                },
                "cooldown after the last attempt (600s)",
                bridge.WATCHDOG_ALERT_BLOCKED_COOLDOWN,
            ),
        )
        for guard, overrides, reason, alert in cases:
            with self.subTest(guard=guard):
                decision = self.decide(**overrides)
                self.assertEqual(decision["action"], "none")
                self.assertEqual(decision["reason"], reason)
                self.assertEqual(decision["alert"], alert)

    def test_disabled_watchdog_does_nothing(self):
        decision = self.decide(enabled=False, http_reachable=False)
        self.assertEqual(decision["action"], "none")
        self.assertIn("disabled", decision["reason"])

    def test_the_mqtt_path_is_below_threshold_too(self):
        decision = self.decide(
            http_reachable=False, mqtt_ready=True, consecutive_failures=2
        )
        self.assertEqual(decision["action"], "none")

    def test_guards_precede_the_mqtt_transport(self):
        """Every guard blocks the MQTT restart exactly as it blocks HTTP."""
        cap_spent = (self.NOW - timedelta(minutes=5),) * 3
        recent_attempt = self.NOW - timedelta(seconds=60)
        cases = (
            (
                "disabled",
                {"enabled": False},
                None,
                "disabled",
            ),
            (
                "charging",
                {"charging": True},
                bridge.WATCHDOG_ALERT_BLOCKED_CHARGING,
                "charging in progress",
            ),
            (
                "cap",
                {"attempts_in_window": cap_spent},
                bridge.WATCHDOG_ALERT_BLOCKED_CAP,
                "hourly cap",
            ),
            (
                "cooldown",
                {"last_attempt_at": recent_attempt},
                bridge.WATCHDOG_ALERT_BLOCKED_COOLDOWN,
                "cooldown",
            ),
        )
        for guard, overrides, alert, reason in cases:
            with self.subTest(guard=guard):
                decision = self.decide(
                    http_reachable=False, mqtt_ready=True, **overrides
                )
                self.assertEqual(decision["action"], "none")
                self.assertIsNone(decision["transport"])
                self.assertIn(reason, decision["reason"])
                self.assertEqual(decision["alert"], alert)

    def test_attempts_within_keeps_the_closed_window(self):
        edge = self.NOW - timedelta(seconds=bridge.WATCHDOG_WINDOW)
        stale = edge - timedelta(seconds=1)
        recent = bridge.attempts_within(self.NOW, (edge, stale), 3600)
        self.assertEqual(recent, [edge])


class ControllerHealthTests(unittest.TestCase):
    """Gateway-versus-controller classification from v5.1.5 status fields."""

    def status(self, **overrides):
        payload = {
            "state": 1,
            "comm_sent": 10,
            "comm_success": 10,
            "rapi_connected": True,
            "evse_connected": True,
        }
        payload.update(overrides)
        return payload

    def test_advancing_counters_are_healthy(self):
        self.assertTrue(
            bridge.controller_healthy(
                self.status(), self.status(comm_sent=12, comm_success=12)
            )
        )

    def test_frozen_success_with_rising_sent_is_controller_side(self):
        self.assertFalse(
            bridge.controller_healthy(
                self.status(), self.status(comm_sent=14, comm_success=10)
            )
        )

    def test_disconnected_flags_are_controller_side(self):
        for flag in ("rapi_connected", "evse_connected"):
            with self.subTest(flag=flag):
                self.assertFalse(
                    bridge.controller_healthy(None, self.status(**{flag: False}))
                )
                self.assertFalse(
                    bridge.controller_healthy(None, self.status(**{flag: 0}))
                )

    def test_missing_fields_are_assumed_healthy(self):
        self.assertTrue(bridge.controller_healthy(None, {"state": 1}))
        self.assertTrue(bridge.controller_healthy({}, {"state": 1}))

    def test_one_sample_uses_flags_only(self):
        self.assertTrue(bridge.controller_healthy(None, self.status(comm_sent=99)))

    def test_counter_reset_is_not_controller_side(self):
        self.assertTrue(
            bridge.controller_healthy(
                self.status(comm_sent=10, comm_success=9),
                self.status(comm_sent=1, comm_success=1),
            )
        )

    def test_non_dict_latest_is_healthy(self):
        self.assertTrue(bridge.controller_healthy(self.status(), None))


class _Clock:
    """Controllable UTC clock: the watchdog reads time through it."""

    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


class _WatchdogSession(FakeSession):
    """Scripted session: each call pops a response or raises a queued error."""

    def __init__(self, script):
        super().__init__()
        self.script = list(script)

    def _call(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        item = (
            self.script.pop(0) if self.script else FakeResponse(200, _status_payload())
        )
        if isinstance(item, Exception):
            raise item
        return item

    def get(self, url, **kwargs):
        return self._call("get", url, **kwargs)

    def post(self, url, **kwargs):
        return self._call("post", url, **kwargs)


class _RecordingNotifier:
    def __init__(self):
        self.bodies = []

    def enqueue(self, body):
        self.bodies.append(body)


class _FakeMqtt:
    """The MQTT source surface the watchdog reads, with a publish recorder."""

    def __init__(self, connected=True, subscribed=True, announced=None):
        self.connected = connected
        self.subscribed = subscribed
        self.announced = announced
        self.last_lwt_at = None
        self.subscription = "chelevse/#"
        self.published = []

    @property
    def mqtt_ready(self):
        return self.connected and self.subscribed

    def publish(self, topic, payload, qos=0):
        self.published.append((topic, payload, qos))


class WatchdogLoopTests(unittest.TestCase):
    """status_loop + Watchdog against a scripted transport and clock."""

    START = datetime(2026, 10, 20, 12, tzinfo=UTC)
    OUTAGE = requests.ConnectionError("charger unreachable")

    def run_loop(self, script, polls, config=None, data=None, step=10, mqtt=None, on_retry=None, auth=None):
        db = FakeDB(data)
        clock = _Clock(self.START)
        # OUTAGE denotes an entire failed status round in the legacy matrix.
        # Explicit exceptions denote individual attempts (or diagnostic probes).
        session = _WatchdogSession(
            [attempt for item in script for attempt in ((item, item) if item is self.OUTAGE else (item,))]
        )
        transport = bridge.ChargerTransport(session)
        notifier = _RecordingNotifier()
        tracker = bridge.StatusTracker(db)
        watchdog = bridge.Watchdog(
            db,
            _host(),
            auth,
            transport,
            notifier,
            config or bridge.WatchdogConfig(threshold=3, auto_restart=True),
            clock,
            mqtt,
        )
        stop = _StopAfter(polls, on_wait=lambda: clock.advance(step))
        with (
            mock.patch.object(bridge, "_stop", stop),
            mock.patch.object(bridge, "_utcnow", clock),
            mock.patch.object(
                bridge, "_wait_status_retry",
                side_effect=None if on_retry is None else lambda: on_retry(transport),
                return_value=False,
            ),
        ):
            bridge.status_loop(
                db,
                _host(),
                auth,
                transport,
                10,
                tracker,
                notifier,
                watchdog,
            )
        return db, session, notifier, watchdog

    @staticmethod
    def posts(session):
        return [call for call in session.calls if call[0] == "post"]

    def health(self, db):
        return db.data["status"]["health"]

    def test_transient_then_success_recovers_without_counting_a_failed_round(self):
        def on_retry(transport):
            self.assertTrue(transport._lock.acquire(blocking=False))
            transport._lock.release()
            return False

        db, session, _, watchdog = self.run_loop(
            [requests.ReadTimeout(), FakeResponse(200, _status_payload())],
            polls=1,
            config=bridge.WatchdogConfig(threshold=1, auto_restart=True),
            on_retry=on_retry,
        )
        self.assertEqual(watchdog.failures, 0)
        self.assertEqual(self.health(db)["state"], "healthy")
        self.assertEqual(self.posts(session), [])
        self.assertEqual(session.pool_resets, ["http://charger/status"])
        self.assertEqual([kwargs["timeout"] for _, _, kwargs in session.calls], [(2, 8)] * 2)
        self.assertTrue(all(kwargs["allow_redirects"] is False for _, _, kwargs in session.calls))
        self.assertEqual(watchdog.transport.counts.snapshot(), {
            "http: HTTP GET /status": 2, "http: status retry recovered": 1,
        })

    def test_two_transients_count_one_failed_round(self):
        db, session, _, watchdog = self.run_loop(
            [FakeResponse(503), requests.ReadTimeout()], polls=1,
            config=bridge.WatchdogConfig(),
        )
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(watchdog.failures, 1)
        self.assertEqual(self.health_writes(db), [])

    def test_unparseable_throttle_counts_one_failed_round_without_restart(self):
        ok = FakeResponse(200, _status_payload())
        unavailable = FakeResponse(503)
        throttle = FakeResponse(429)
        for path, failures in (
            ("regular and retry", [throttle, throttle, unavailable]),
            ("diagnostic", [unavailable, unavailable, throttle]),
        ):
            with self.subTest(path=path), mock.patch.object(
                throttle, "json", side_effect=RecursionError,
            ) as decode:
                db, session, notifier, watchdog = self.run_loop(
                    [ok, *failures], polls=2, auth=("bridge-user", token_hex(16)),
                    config=bridge.WatchdogConfig(threshold=1, auto_restart=True),
                )
                decode.assert_called()
                self.assertEqual(watchdog.failures, 1)
                self.assertEqual([method for method, _, _ in session.calls], ["get"] * 4)
                self.assertFalse(db.data["status"]["current"]["charger_online"])
                health = self.health(db)
                self.assertEqual(health["state"], "unhealthy")
                self.assertEqual(health["auth"], "ok")
                self.assertFalse(health["http_ok"])
                self.assertEqual(health["reason"], "charger unreachable over HTTP and MQTT")
                self.assertNotIn(bridge.WATCHDOG_ALERT_RECOVERED, notifier.bodies)

    def test_auth_and_contract_failures_count_immediately_without_retry(self):
        for reply in (FakeResponse(401), FakeResponse(403), FakeResponse(404),
                      FakeResponse(200, []), FakeResponse(200, {}),
                      FakeResponse(200, {"state": []}), FakeResponse(200, {"state": {}})):
            with self.subTest(reply=reply):
                db, session, _, watchdog = self.run_loop(
                    [reply], polls=1,
                    config=bridge.WatchdogConfig(threshold=1, auto_restart=True),
                )
                self.assertEqual(watchdog.failures, 1)
                self.assertEqual(len(session.calls), 1)
                self.assertEqual(session.pool_resets, [])
                self.assertEqual(self.health(db)["last_action"], "alert")

    def test_rejected_credentials_are_reported_without_leaking_or_restarting(self):
        auth = ("bridge-user", token_hex(16))
        for code in (401, 403):
            with self.subTest(code=code):
                logs = []
                with mock.patch.object(bridge, "log", logs.append):
                    db, session, notifier, watchdog = self.run_loop(
                        [FakeResponse(code, text=auth[1])] * 3, polls=3, auth=auth,
                    )
                self.assertEqual(watchdog.failures, 3)
                self.assertEqual(len(session.calls), 3)
                self.assertEqual(self.posts(session), [])
                self.assertNotIn("restart_gateway", "\n".join(logs))
                self.assertNotIn(auth[1], "\n".join(logs))
                self.assertNotIn(auth[1], repr(db.data))
                self.assertEqual(self.health(db)["auth"], "rejected")
                self.assertIn("authentication", self.health(db)["reason"])
                self.assertTrue(any("authentication" in body for body in notifier.bodies))
                self.assertEqual(
                    [line for line in logs if "authentication" in line and auth[0] in line],
                    [f"watchdog: charger authentication rejected (HTTP {code}, user {auth[0]!r})"],
                )

    def test_default_threshold_publishes_the_auth_state_before_escalation(self):
        auth = ("bridge-user", token_hex(16))
        config = bridge.WatchdogConfig()  # production default: five failed rounds
        self.assertEqual(config.threshold, 5)
        db, session, notifier, watchdog = self.run_loop(
            [FakeResponse(401)], polls=1, config=config, auth=auth,
        )
        self.assertEqual(watchdog.failures, 1)
        self.assertIsNone(watchdog.state)
        self.assertEqual(self.posts(session), [])
        self.assertEqual(self.health(db)["auth"], "rejected")
        self.assertIn("Charger authentication rejected — check the web-admin credentials", notifier.bodies)
        db, _, _, watchdog = self.run_loop(
            [FakeResponse(401)] * 3 + [FakeResponse(200, _status_payload())],
            polls=4, config=config, auth=auth,
        )
        self.assertEqual(watchdog.failures, 0)
        self.assertEqual(self.health(db)["auth"], "ok")

    def test_locked_throttle_as_first_poll_is_auth_rejection(self):
        auth = ("bridge-user", token_hex(16))
        with mock.patch.object(bridge, "log") as log:
            db, session, _, watchdog = self.run_loop(
                [FakeResponse(429, {"msg": "locked"})], polls=1, auth=auth,
            )
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(watchdog.failures, 1)
        self.assertEqual(self.health(db)["auth"], "rejected")
        log.assert_any_call("watchdog: charger authentication rejected (HTTP 429, user 'bridge-user')")
        self.assertNotIn("locked", repr(log.call_args_list))

    def test_401_followed_by_throttle_escalates_as_auth_without_restart(self):
        auth = ("bridge-user", token_hex(16))
        db, session, notifier, _ = self.run_loop(
            [FakeResponse(401), FakeResponse(429, {"msg": "locked"})],
            polls=2, auth=auth,
            config=bridge.WatchdogConfig(threshold=2, auto_restart=True),
        )
        self.assertEqual([method for method, _, _ in session.calls], ["get", "get"])
        self.assertEqual(session.pool_resets, [])
        self.assertEqual(self.health(db)["reason"], "status authentication rejected")
        self.assertIn("Charger authentication rejected — check the web-admin credentials", notifier.bodies)

    def test_unrelated_429s_remain_transient(self):
        for reply in (FakeResponse(429, {"msg": "rate limit"}), FakeResponse(429, text="busy")):
            with self.subTest(reply=reply.text):
                db, session, _, _ = self.run_loop(
                    [reply, FakeResponse(200, _status_payload())], polls=1,
                    auth=("bridge-user", token_hex(16)),
                )
                self.assertEqual(session.pool_resets, ["http://charger/status"])
                self.assertEqual(self.health(db)["auth"], "ok")

    def test_failed_auth_edge_is_retried_without_steady_state_health_writes(self):
        for edge in ("rejected", "ok"):
            with self.subTest(edge=edge):
                attempts = []
                set_document = FakeDocument.set

                def fail_first_edge(doc, data, **kwargs):
                    if (doc.collection, doc.id) == ("status", "health"):
                        attempts.append(data["auth"])
                        if "state" not in data and data["auth"] == edge and attempts.count(edge) == (1 if edge == "rejected" else 2):
                            raise RuntimeError("temporary health merge failure")
                    return set_document(doc, data, **kwargs)

                ok = FakeResponse(200, _status_payload())
                denied = FakeResponse(401)
                script = [ok, denied, denied, denied] if edge == "rejected" else [ok, denied, ok, ok, ok]
                with mock.patch.object(FakeDocument, "set", fail_first_edge):
                    db, _, _, _ = self.run_loop(
                        script, polls=len(script), auth=("bridge-user", token_hex(16)),
                        config=bridge.WatchdogConfig(),
                    )
                expected = ["ok", "rejected"] + (["rejected"] if edge == "rejected" else ["ok", "ok"])
                self.assertEqual(attempts, expected)
                self.assertEqual(self.health(db)["auth"], edge)
                self.assertEqual(len(self.health_writes(db)), len(expected) - 1)

    def assert_full_health_write_retried(self, script, *, auth, threshold, attempts_expected, data=None):
        attempts = []
        set_document = FakeDocument.set

        def fail_first_healthy_write(doc, fields, **kwargs):
            if (doc.collection, doc.id) == ("status", "health"):
                state = fields.get("state")
                elapsed = int((bridge._utcnow() - self.START).total_seconds())
                if state == "healthy" and not any(saved == state for _, saved in attempts):
                    attempts.append((elapsed, state))
                    raise RuntimeError("temporary health merge failure")
                attempts.append((elapsed, state))
            return set_document(doc, fields, **kwargs)

        with mock.patch.object(FakeDocument, "set", fail_first_healthy_write):
            db, session, _, _ = self.run_loop(
                script, polls=len(script), data=data, auth=auth,
                config=bridge.WatchdogConfig(threshold=threshold),
            )
        self.assertEqual(attempts, attempts_expected)
        self.assertEqual(len(session.calls), len(script))
        self.assertEqual(len(self.health_writes(db)), len(attempts_expected) - 1)
        health = self.health(db)
        self.assertEqual(health["auth"], "disabled" if auth is None else "ok")
        self.assertEqual(health["state"], "healthy")
        self.assertEqual(health["reason"], "status polls succeeding")
        self.assertIs(health["http_ok"], True)

    def test_retries_first_health_write_after_restart_with_stale_auth(self):
        stale_health = {
            "auth": "rejected", "state": "unhealthy", "http_ok": False,
            "reason": "status authentication rejected",
        }
        for auth in (("bridge-user", token_hex(16)), None):
            with self.subTest(auth_configured=auth is not None):
                self.assert_full_health_write_retried(
                    [FakeResponse(200, _status_payload())] * 5,
                    auth=auth, threshold=5, data={"status": {"health": stale_health}},
                    attempts_expected=[(0, "healthy"), (10, "healthy")],
                )

    def test_retries_full_recovery_write_on_success_not_subthreshold_failure(self):
        auth = ("bridge-user", token_hex(16))
        ok = FakeResponse(200, _status_payload())
        script = [FakeResponse(401)] * 2 + [ok, FakeResponse(404)]
        self.assert_full_health_write_retried(
            script + [ok] * 3, auth=auth, threshold=2,
            attempts_expected=[(0, None), (10, "unhealthy"), (20, "healthy"), (30, None), (40, "healthy")],
        )

    def test_retries_full_unhealthy_projection_during_identical_401_rounds(self):
        for threshold in (1, 5):
            for auth in (None, ("bridge-user", token_hex(16))):
                with self.subTest(threshold=threshold, auth_configured=auth is not None):
                    reason = (
                        "status authentication or contract failure" if auth is None
                        else "status authentication rejected"
                    )
                    attempts = []
                    set_document = FakeDocument.set

                    def fail_first_full_write(doc, fields, **kwargs):
                        if (doc.collection, doc.id) == ("status", "health"):
                            state = fields.get("state")
                            attempts.append(state)
                            if state == "unhealthy" and attempts.count(state) == 1:
                                raise RuntimeError("temporary health merge failure")
                        return set_document(doc, fields, **kwargs)

                    stale = {
                        "auth": "ok", "state": "healthy", "http_ok": True,
                        "reason": "status polls succeeding",
                    }
                    with mock.patch.object(FakeDocument, "set", fail_first_full_write):
                        db, session, notifier, _ = self.run_loop(
                            [FakeResponse(401)] * 10, polls=10, auth=auth,
                            data={"status": {"health": stale}},
                            config=bridge.WatchdogConfig(threshold=threshold, auto_restart=True),
                        )
                    partial = int(threshold > 1)
                    self.assertEqual(attempts, [None] * partial + ["unhealthy", "unhealthy"])
                    self.assertEqual(len(self.health_writes(db)), partial + 1)
                    counts = bridge.WriteCounter().health_fields()
                    counts["writes_24h"] = counts["writes_by_kind"]["health"] = partial
                    self.assertEqual(self.health(db), {
                        **counts,
                        "auth": "disabled" if auth is None else "rejected",
                        "state": "unhealthy", "http_ok": False, "controller_ok": True,
                        "reason": reason, "last_attempt_at": None, "attempts_last_hour": 0,
                        "last_action": "alert", "last_transport": None,
                        "last_result": f"{reason}; not restarted",
                        "updated_at": bridge.firestore.SERVER_TIMESTAMP,
                    })
                    self.assertEqual([method for method, _, _ in session.calls], ["get"] * 10)
                    self.assertEqual(notifier.bodies.count(
                        "Charger authentication rejected — check the web-admin credentials"
                    ), int(auth is not None))

    def test_full_health_retry_preserves_the_conclusive_diagnosis(self):
        recovery = "diagnostic status answered after authentication rejection"
        rejection = "status authentication rejected"
        for code in (302, 404):
            for order in ("ok then inconclusive", "inconclusive then ok", "rejected then inconclusive"):
                with self.subTest(code=code, order=order):
                    denied = FakeResponse(401)
                    diagnostic_ok = [
                        FakeResponse(503), FakeResponse(503),
                        FakeResponse(200, _status_payload(rapi_connected=False)),
                    ]
                    inconclusive = FakeResponse(code)
                    if order == "ok then inconclusive":
                        script = [denied, *diagnostic_ok, inconclusive]
                        failed = retried = ("ok", True, False, recovery)
                        fail_at = 2
                    elif order == "inconclusive then ok":
                        script = [denied, FakeResponse(503), FakeResponse(503), inconclusive, *diagnostic_ok]
                        failed, retried = ("rejected", False, True, rejection), ("ok", True, False, recovery)
                        fail_at = 2
                    else:
                        script = [denied, inconclusive]
                        failed = retried = ("rejected", False, True, rejection)
                        fail_at = 1
                    attempts = []
                    set_document = FakeDocument.set

                    def fail_projection(doc, fields, **kwargs):
                        if (doc.collection, doc.id) == ("status", "health"):
                            attempts.append(fields.copy())
                            if len(attempts) == fail_at:
                                raise RuntimeError("temporary health merge failure")
                        return set_document(doc, fields, **kwargs)

                    with mock.patch.object(FakeDocument, "set", fail_projection):
                        db, session, _, _ = self.run_loop(
                            script, polls=2 if fail_at == 1 else 3, auth=("bridge-user", token_hex(16)),
                            config=bridge.WatchdogConfig(
                                threshold=2 if order == "inconclusive then ok" else 1,
                                auto_restart=True,
                            ),
                        )
                    self.assertEqual([method for method, _, _ in session.calls], ["get"] * len(script))
                    self.assertEqual(len(attempts), fail_at + 1)
                    keys = ("auth", "http_ok", "controller_ok", "reason")
                    for projection, expected in ((attempts[-2], failed), (attempts[-1], retried),
                                                 (self.health(db), retried)):
                        self.assertEqual(tuple(projection[k] for k in keys), expected)
                    if failed == retried:
                        for key in ("state", "last_action", "last_result", "last_attempt_at"):
                            self.assertEqual(attempts[-1][key], attempts[-2][key])

    def test_escalated_refusals_only_send_credential_push_for_configured_auth(self):
        for where, preceding in (("poll", []), ("diagnostic", [FakeResponse(503)] * 2)):
            for auth in (None, ("bridge-user", token_hex(16))):
                with self.subTest(where=where, auth_configured=auth is not None):
                    script = [*preceding, FakeResponse(401)]
                    db, session, notifier, watchdog = self.run_loop(
                        script, polls=1, auth=auth,
                        config=bridge.WatchdogConfig(threshold=1, auto_restart=True),
                    )
                    self.assertEqual(watchdog.failures, 1)
                    self.assertEqual([method for method, _, _ in session.calls], ["get"] * len(script))
                    health = self.health(db)
                    self.assertEqual(health["state"], "unhealthy")
                    self.assertFalse(health["http_ok"])
                    if auth is None:
                        self.assertEqual(health["auth"], "disabled")
                        self.assertEqual(health["reason"], "status authentication or contract failure")
                        self.assertCountEqual(notifier.bodies, [
                            "Charger status checks rejected — check credentials or firmware compatibility",
                            "Charger offline",
                        ])
                    else:
                        self.assertEqual(health["auth"], "rejected")
                        self.assertEqual(health["reason"], "status authentication rejected")
                        self.assertCountEqual(notifier.bodies, [
                            "Charger authentication rejected — check the web-admin credentials",
                            "Charger offline",
                        ])

    def test_retried_unhealthy_write_keeps_decision_and_probe_fields_together(self):
        attempts = []
        set_document = FakeDocument.set

        def fail_first_health_write(doc, fields, **kwargs):
            if (doc.collection, doc.id) == ("status", "health"):
                attempts.append(fields)
                if len(attempts) == 1:
                    raise RuntimeError("temporary health merge failure")
            return set_document(doc, fields, **kwargs)

        charging = FakeResponse(200, _status_payload(state=3))
        charging_reason = "charging in progress; WATCHDOG_RESTART_WHILE_CHARGING is off"
        for script, first_http_ok, first_reason in (
            (
                [self.OUTAGE, requests.ReadTimeout(), self.OUTAGE, charging],
                False, "charger unreachable over HTTP and MQTT",
            ),
            ([self.OUTAGE, charging, FakeResponse(404)], True, charging_reason),
        ):
            with self.subTest(first_http_ok=first_http_ok):
                attempts.clear()
                with mock.patch.object(FakeDocument, "set", fail_first_health_write):
                    db, session, _, _ = self.run_loop(
                        script, polls=2, config=bridge.WatchdogConfig(threshold=1, auto_restart=True),
                    )

                self.assertEqual(len(attempts), 2)
                self.assertEqual(len(self.health_writes(db)), 1)
                self.assertEqual(self.posts(session), [])
                self.assertIs(attempts[0]["http_ok"], first_http_ok)
                self.assertEqual(attempts[0]["reason"], first_reason)
                health = self.health(db)
                self.assertEqual(health["state"], "unhealthy")
                self.assertIs(health["http_ok"], True)
                self.assertIs(health["controller_ok"], True)
                self.assertEqual(health["reason"], charging_reason)
                self.assertEqual(health["last_action"], "none")
                self.assertEqual(health["last_result"], charging_reason)
                self.assertIsNone(health["last_attempt_at"])

    def test_auth_push_is_latched_until_a_successful_poll(self):
        auth = ("bridge-user", token_hex(16))
        denied = FakeResponse(401)
        ok = FakeResponse(200, _status_payload())
        _, session, notifier, _ = self.run_loop(
            [denied, self.OUTAGE, denied, ok, denied],
            polls=5, auth=auth,
            config=bridge.WatchdogConfig(threshold=1, auto_restart=False),
        )
        rejection = "Charger authentication rejected — check the web-admin credentials"
        recovered = bridge.WATCHDOG_ALERT_RECOVERED
        self.assertEqual(
            [body for body in notifier.bodies if body in (rejection, recovered)],
            [rejection, recovered, rejection],
        )
        self.assertEqual(self.posts(session), [])

    def test_accepted_credentials_allow_status_and_clear_rejection(self):
        auth = ("bridge-user", token_hex(16))
        logs = []
        with mock.patch.object(bridge, "log", logs.append):
            db, session, _, watchdog = self.run_loop(
                [FakeResponse(401)] * 3 + [FakeResponse(200, _status_payload())],
                polls=4, auth=auth,
            )
        self.assertEqual([kwargs["auth"] for _, _, kwargs in session.calls],
                         [tuple(value.encode("utf-8") for value in auth)] * 4)
        self.assertEqual(watchdog.failures, 0)
        self.assertEqual(self.health(db)["auth"], "ok")
        self.assertEqual(db.data["status"]["current"]["state"], 1)
        self.assertNotIn(auth[1], "\n".join(logs))
        self.assertNotIn(auth[1], repr(db.data))

    def test_diagnostic_accepts_credentials_without_restarting_or_recovering(self):
        auth = ("bridge-user", token_hex(16))
        db, session, notifier, watchdog = self.run_loop(
            [FakeResponse(401), FakeResponse(503), FakeResponse(503),
             FakeResponse(200, _status_payload())],
            polls=2, auth=auth,
            config=bridge.WatchdogConfig(threshold=1, auto_restart=True),
        )
        wire_auth = tuple(value.encode("utf-8") for value in auth)
        self.assertEqual(
            [(method, url, kwargs["auth"]) for method, url, kwargs in session.calls],
            [("get", "http://charger/status", wire_auth)] * 4,
        )
        self.assertEqual(watchdog.failures, 2)
        self.assertFalse(watchdog.auth_alerted)
        health = self.health(db)
        self.assertEqual(health["state"], "unhealthy")
        self.assertEqual(health["auth"], "ok")
        self.assertEqual(health["reason"], "diagnostic status answered after authentication rejection")
        self.assertTrue(health["http_ok"])
        self.assertIsNone(health["last_attempt_at"])
        self.assertEqual([write[3]["auth"] for write in self.health_writes(db)], ["rejected", "ok"])
        self.assertEqual(
            notifier.bodies,
            ["Charger authentication rejected — check the web-admin credentials", "Charger offline"],
        )

    def test_inconclusive_status_preserves_auth_badge_and_diagnosis(self):
        invalid_json = requests.Response()
        invalid_json.status_code = 200
        invalid_json._content = b'{"state":'
        redirect = FakeResponse(302)
        for responses in (
            [redirect], [FakeResponse(404)], [FakeResponse(200, {})],
            [FakeResponse(201, _status_payload())], [invalid_json, redirect],
            [FakeResponse(503)] * 3, [requests.ReadTimeout(), requests.ReadTimeout(), redirect],
        ):
            with self.subTest(responses=responses):
                db, session, notifier, watchdog = self.run_loop(
                    [FakeResponse(401), *responses],
                    polls=2, auth=("bridge-user", token_hex(16)),
                    config=bridge.WatchdogConfig(threshold=1, auto_restart=True),
                )
                self.assertEqual(watchdog.failures, 2)
                self.assertEqual(len(session.calls), 1 + len(responses))
                self.assertEqual(self.posts(session), [])
                self.assertEqual(len(self.health_writes(db)), 1)
                self.assertEqual(self.health(db)["auth"], "rejected")
                self.assertEqual(self.health(db)["reason"], "status authentication rejected")
                self.assertEqual(notifier.bodies, [
                    "Charger authentication rejected — check the web-admin credentials",
                    "Charger offline",
                ])

    def test_invalid_status_numbers_are_inconclusive_in_regular_and_diagnostic_polls(self):
        for body in (
            b'{"state": 3.5}', b'{"state": NaN}', b'{"state": Infinity}', b'{"state": 1e999}',
            b'{"state": 1, "other": -Infinity}',
            b'{"state": 1, "power": 1e999}', b'{"state": 1, "power": -1e999}',
            b'{"state": 1, "other": {"samples": [-1e999]}}',
        ):
            for path in ("regular", "diagnostic", "diagnostic without prior evidence"):
                with self.subTest(body=body, path=path):
                    reply = requests.Response()
                    reply.status_code = 200
                    reply._content = body
                    prior_rejection = path != "diagnostic without prior evidence"
                    refusals = [FakeResponse(401)] * 5 if prior_rejection else []
                    retry = [FakeResponse(503)] * 2 if path != "regular" else []
                    script = [*refusals, *retry, reply]
                    db, session, notifier, watchdog = self.run_loop(
                        script, polls=len(refusals) + 1, auth=("bridge-user", token_hex(16)),
                        config=bridge.WatchdogConfig(
                            threshold=5 if prior_rejection else 1, auto_restart=True,
                        ),
                    )
                    self.assertEqual(watchdog.failures, len(refusals) + 1)
                    self.assertEqual([method for method, _, _ in session.calls], ["get"] * len(script))
                    health = self.health(db)
                    self.assertFalse(health["http_ok"])
                    if prior_rejection:
                        self.assertEqual(health["auth"], "rejected")
                        self.assertEqual(health["reason"], "status authentication rejected")
                        self.assertEqual(len(self.health_writes(db)), 2)
                    else:
                        self.assertNotIn("auth", health)
                    self.assertNotIn(bridge.WATCHDOG_ALERT_RECOVERED, notifier.bodies)

    def test_deeply_nested_status_counts_failed_rounds_without_changing_auth(self):
        depth = max(10_000, sys.getrecursionlimit() + 1)
        reply = requests.Response()
        reply.status_code = 200
        reply._content = b'{"state": 1, "other":' + b'[' * depth + b'0' + b']' * depth + b'}'
        db, session, notifier, watchdog = self.run_loop(
            [FakeResponse(401), reply, FakeResponse(503), reply],
            polls=3, auth=("bridge-user", token_hex(16)),
            config=bridge.WatchdogConfig(threshold=1, auto_restart=True),
        )
        self.assertEqual(watchdog.failures, 3)
        self.assertEqual([method for method, _, _ in session.calls], ["get"] * 4)
        self.assertEqual([write[3]["auth"] for write in self.health_writes(db)], ["rejected"])
        self.assertNotIn(bridge.WATCHDOG_ALERT_RECOVERED, notifier.bodies)

    def test_out_of_range_status_integers_are_counted_without_changing_auth(self):
        for key, value in (
            ("total_day", 10**400), ("total_month", 10**400),
            ("state", 2**63), ("power", 10**400), ("voltage", -(2**63) - 1),
            ("session_energy", 2**63), ("total_energy", 2**63),
            ("elapsed", 2**63), ("vehicle", 2**63),
            ("comm_sent", 10**400), ("comm_success", 2**64),
        ):
            for where, preceding in (("poll", []), ("diagnostic", [FakeResponse(503)] * 2)):
                with self.subTest(key=key, where=where):
                    reply = requests.Response()
                    reply.status_code = 200
                    reply._content = json.dumps({"state": 1} | {key: value}).encode("ascii")
                    script = [FakeResponse(401), *preceding, reply]
                    db, session, notifier, watchdog = self.run_loop(
                        script, polls=2, auth=("bridge-user", token_hex(16)),
                        config=bridge.WatchdogConfig(threshold=1, auto_restart=True),
                    )
                    self.assertEqual(watchdog.failures, 2)
                    self.assertEqual([method for method, _, _ in session.calls], ["get"] * len(script))
                    self.assertEqual([write[3]["auth"] for write in self.health_writes(db)], ["rejected"])
                    self.assertEqual(self.health(db)["reason"], "status authentication rejected")
                    self.assertNotIn(bridge.WATCHDOG_ALERT_RECOVERED, notifier.bodies)

    def test_status_observation_keeps_signed_int64_and_raw_uint64_sentinels(self):
        sentinel = 2**64 - 1
        reply = requests.Response()
        reply.status_code = 200
        reply._content = json.dumps({
            "state": 1, "power": 2**63 - 1, "voltage": -(2**63),
            "temp1": sentinel, "comm_sent": sentinel, "other": sentinel,
        }).encode("ascii")
        fields, payload = bridge._observe_status(
            bridge.ChargerTransport(FakeSession([reply])), _host(), None,
        )
        self.assertEqual(fields["power"], 2**63 - 1)
        self.assertEqual(fields["voltage"], -(2**63))
        self.assertEqual(fields["temp1"], round(sentinel / 10, 1))
        self.assertEqual(payload["comm_sent"], sentinel)
        self.assertEqual(payload["other"], sentinel)

    def test_diagnostic_health_distinguishes_contract_failure_from_unreachable(self):
        depth = max(10_000, sys.getrecursionlimit() + 1)
        for label, body, reason in (
            ("truncated JSON", b'{"state":', "charger unreachable over HTTP and MQTT"),
            ("invalid schema", b'{"state":"1"}', "status authentication or contract failure"),
            ("fractional state", b'{"state":3.5}', "status authentication or contract failure"),
            ("map power", b'{"state":1,"power":{"value":3}}', "status authentication or contract failure"),
            ("string elapsed", b'{"state":1,"elapsed":"3"}', "status authentication or contract failure"),
            ("excessive nesting", b'{"state":1,"other":' + b'[' * depth + b'0' + b']' * depth + b'}',
             "status authentication or contract failure"),
            ("integer overflow", f'{{"state":1,"power":{10**400}}}'.encode("ascii"),
             "status authentication or contract failure"),
        ):
            with self.subTest(body=label):
                reply = requests.Response()
                reply.status_code = 200
                reply._content = body
                db, session, _, watchdog = self.run_loop(
                    [FakeResponse(503), FakeResponse(503), reply],
                    polls=1, auth=("bridge-user", token_hex(16)),
                    config=bridge.WatchdogConfig(threshold=1, auto_restart=True),
                )
                self.assertEqual(watchdog.failures, 1)
                self.assertEqual([method for method, _, _ in session.calls], ["get"] * 3)
                health = self.health(db)
                self.assertNotIn("auth", health)
                self.assertFalse(health["http_ok"])
                self.assertEqual(health["last_action"], "alert")
                self.assertEqual(health["reason"], reason)

    def test_malformed_status_poll_does_not_clear_a_credential_rejection(self):
        for fields in ({"power": {"value": 3}}, {"state": 3.5}):
            with self.subTest(fields=fields):
                db, session, notifier, watchdog = self.run_loop(
                    [FakeResponse(401), FakeResponse(200, _status_payload(**fields))],
                    polls=2, auth=("bridge-user", token_hex(16)),
                    config=bridge.WatchdogConfig(threshold=1, auto_restart=True),
                )
                self.assertEqual(watchdog.failures, 2)
                self.assertEqual([method for method, _, _ in session.calls], ["get", "get"])
                self.assertEqual([write[3]["auth"] for write in self.health_writes(db)], ["rejected"])
                self.assertEqual(self.health(db)["reason"], "status authentication rejected")
                self.assertNotIn(bridge.WATCHDOG_ALERT_RECOVERED, notifier.bodies)

    def test_fresh_watchdog_preserves_stored_auth_until_conclusive_evidence(self):
        for auto_restart in (False, True):
            next_observations = (None, "ok", "rejected")
            if auto_restart:
                next_observations += ("diagnostic ok",)
            for next_auth in next_observations:
                with self.subTest(auto_restart=auto_restart, next_auth=next_auth):
                    rejection = "status authentication rejected"
                    script = [requests.ReadTimeout() for _ in range(4)]
                    if auto_restart:
                        script.append(FakeResponse(404))
                    if next_auth == "ok":
                        script.append(FakeResponse(200, _status_payload()))
                    elif next_auth == "rejected":
                        script.append(FakeResponse(401))
                    elif next_auth == "diagnostic ok":
                        script.extend([FakeResponse(503)] * 2 + [FakeResponse(200, _status_payload())])
                    db, session, notifier, _ = self.run_loop(
                        script, polls=2 + (next_auth is not None),
                        auth=("bridge-user", token_hex(16)),
                        data={"status": {"health": {"auth": "rejected", "reason": rejection}}},
                        config=bridge.WatchdogConfig(threshold=2, auto_restart=auto_restart),
                    )
                    self.assertEqual([method for method, _, _ in session.calls], ["get"] * len(script))
                    first, *later = [write[3] for write in self.health_writes(db)]
                    self.assertEqual(first["state"], "unhealthy")
                    self.assertEqual((first["auth"], first["reason"]), ("rejected", rejection))
                    expected = "ok" if next_auth in ("ok", "diagnostic ok") else "rejected"
                    self.assertEqual([write["auth"] for write in later], ["ok"] if expected == "ok" else [])
                    self.assertEqual(self.health(db)["auth"], expected)
                    if next_auth == "diagnostic ok":
                        self.assertTrue(later[0]["http_ok"])
                        self.assertEqual(later[0]["reason"], "diagnostic status answered after authentication rejection")
                    self.assertNotIn("Charger authentication rejected — check the web-admin credentials", notifier.bodies)

    def test_fresh_watchdog_does_not_restart_on_first_valid_diagnostic_after_stored_rejection(self):
        db, session, notifier, _ = self.run_loop(
            [FakeResponse(503)] * 2 + [FakeResponse(200, _status_payload())],
            polls=1, auth=("bridge-user", token_hex(16)),
            data={"status": {"health": {"auth": "rejected", "reason": "status authentication rejected"}}},
            config=bridge.WatchdogConfig(threshold=1, auto_restart=True),
        )
        self.assertEqual([method for method, _, _ in session.calls], ["get"] * 3)
        self.assertEqual(self.health(db)["auth"], "ok")
        self.assertEqual(self.health(db)["reason"], "diagnostic status answered after authentication rejection")
        self.assertNotIn("Charger authentication rejected — check the web-admin credentials", notifier.bodies)

    def test_fresh_watchdog_defers_recovery_if_stored_auth_cannot_be_read(self):
        get_document = FakeDocument.get
        reads = []

        def fail_first_read(doc, *args, **kwargs):
            if (doc.collection, doc.id) == ("status", "health"):
                reads.append(doc.id)
                if len(reads) == 1:
                    raise RuntimeError("temporary health read failure")
            return get_document(doc, *args, **kwargs)

        rejection = "status authentication rejected"
        with mock.patch.object(FakeDocument, "get", fail_first_read):
            db, session, _, _ = self.run_loop(
                [FakeResponse(503)] * 4 + [FakeResponse(404)],
                polls=2, auth=("bridge-user", token_hex(16)),
                data={"status": {"health": {"auth": "rejected", "reason": rejection}}},
                config=bridge.WatchdogConfig(threshold=1, auto_restart=True),
            )
        self.assertEqual(len(reads), 2)
        self.assertEqual([method for method, _, _ in session.calls], ["get"] * 5)
        self.assertEqual(len(self.health_writes(db)), 1)
        self.assertEqual(self.health(db)["reason"], rejection)

    def test_alternating_timeouts_and_refusals_do_not_rewrite_health_or_push(self):
        denied = FakeResponse(401)
        db, session, notifier, watchdog = self.run_loop(
            [denied] * 5 + [requests.ReadTimeout(), requests.ReadTimeout(), denied] * 4,
            polls=13, auth=("bridge-user", token_hex(16)), config=bridge.WatchdogConfig(),
        )
        self.assertEqual(len(session.calls), 17)
        self.assertEqual(watchdog.failures, 13)
        self.assertEqual(self.posts(session), [])
        writes = [write[3] for write in self.health_writes(db)]
        self.assertEqual([(write.get("state"), write["auth"]) for write in writes], [
            (None, "rejected"), ("unhealthy", "rejected"),
        ])
        self.assertEqual(self.health(db)["reason"], "status authentication rejected")
        self.assertEqual(
            notifier.bodies,
            ["Charger authentication rejected — check the web-admin credentials", "Charger offline"],
        )

    def test_unusable_credentials_publish_invalid_without_sending_or_leaking(self):
        for user, suffix in (("bad:user", ""), ("bridge-user", "\0"), ("bridge-user", "\ud800")):
            with self.subTest(user=user, suffix=suffix):
                secret = token_hex(16)
                with mock.patch.object(bridge, "log") as log:
                    db, session, notifier, _ = self.run_loop(
                        [], polls=3, auth=(user, secret + suffix),
                        config=bridge.WatchdogConfig(threshold=2, auto_restart=True),
                    )
                self.assertEqual(session.calls, [])
                self.assertEqual(self.health(db)["auth"], "invalid")
                self.assertEqual(
                    self.health(db)["reason"],
                    "configured charger credentials cannot be used for Basic auth",
                )
                self.assertEqual([write[3]["auth"] for write in self.health_writes(db)], ["invalid", "invalid"])
                self.assertEqual(
                    notifier.bodies,
                    ["Charger offline", "Charger credentials are unusable — check CHARGER_USER and CHARGER_PASS"],
                )
                self.assertNotIn(secret, repr((db.data, log.call_args_list, notifier.bodies)))

    def test_unconfigured_auth_leaves_the_status_poll_unchanged(self):
        db, session, _, watchdog = self.run_loop(
            [FakeResponse(200, _status_payload())], polls=1,
        )
        self.assertIsNone(session.calls[0][2]["auth"])
        self.assertEqual(watchdog.failures, 0)
        self.assertEqual(self.health(db)["state"], "healthy")
        self.assertEqual(self.health(db)["auth"], "disabled")

    def test_subthreshold_anonymous_failure_clears_stale_auth_once(self):
        previous = {"auth": "rejected", "reason": "status authentication rejected", "state": "unhealthy"}
        db, session, notifier, watchdog = self.run_loop(
            [FakeResponse(401)] * 2, polls=2, auth=None,
            data={"status": {"health": previous.copy()}}, config=bridge.WatchdogConfig(),
        )
        self.assertEqual(watchdog.failures, 2)
        self.assertEqual(self.posts(session), [])
        self.assertEqual([write[3] for write in self.health_writes(db)], [{"auth": "disabled"}])
        self.assertEqual(self.health(db), {**previous, "auth": "disabled"})
        self.assertEqual(notifier.bodies, ["Charger offline"])

    def test_truncated_json_retries_instead_of_reporting_a_contract_failure(self):
        reply = requests.Response()
        reply.status_code = 200
        reply._content = b'{"state":'
        db, session, _, watchdog = self.run_loop(
            [reply, FakeResponse(200, _status_payload())], polls=1,
            config=bridge.WatchdogConfig(threshold=1, auto_restart=True),
        )
        self.assertEqual(watchdog.failures, 0)
        self.assertEqual(self.health(db)["state"], "healthy")
        self.assertEqual(len(session.calls), 2)

    def test_two_truncated_replies_run_the_threshold_diagnostic(self):
        reply = requests.Response()
        reply.status_code = 200
        reply._content = b'{"state":'
        for diagnostic_ok, diagnostic in ((True, FakeResponse(200, _status_payload())), (False, reply)):
            with self.subTest(diagnostic_ok=diagnostic_ok):
                db, session, _, watchdog = self.run_loop(
                    [reply, reply, diagnostic], polls=1,
                    config=bridge.WatchdogConfig(threshold=1, auto_restart=True),
                )
                self.assertEqual(watchdog.failures, 1)
                expected_methods = ["get"] * 3 + (["post"] if diagnostic_ok else [])
                self.assertEqual([method for method, _, _ in session.calls], expected_methods)
                self.assertEqual(session.pool_resets, ["http://charger/status"])
                health = self.health(db)
                self.assertIs(health["http_ok"], diagnostic_ok)
                self.assertEqual(health["last_action"], "restart_gateway" if diagnostic_ok else "alert")

    def test_no_escalation_before_the_fifth_failed_round(self):
        db, session, notifier, watchdog = self.run_loop(
            [self.OUTAGE] * 4, polls=4, config=bridge.WatchdogConfig(),
        )
        self.assertEqual(len(session.calls), 8)
        self.assertEqual(watchdog.failures, 4)
        self.assertEqual(self.health_writes(db), [])
        self.assertEqual(notifier.bodies, ["Charger offline"])

    def test_a_mutating_command_is_not_retried(self):
        session = FakeSession([requests.ReadTimeout(), FakeResponse(200)])
        transport = bridge.ChargerTransport(session)
        with self.assertRaises(requests.ReadTimeout):
            bridge.apply_command(transport, _host(), None, {"type": "pause"})
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(session.calls[0][:2], ("post", "http://charger/override"))
        self.assertEqual(session.calls[0][2]["timeout"], (2, 8))

    def test_retry_wait_is_interruptible_and_two_seconds(self):
        with mock.patch.object(bridge, "_stop") as stop:
            stop.wait.return_value = True
            self.assertTrue(bridge._wait_status_retry())
        stop.wait.assert_called_once_with(2)

    def test_five_failed_rounds_with_opt_in_restart_the_gateway_once(self):
        db, session, notifier, watchdog = self.run_loop(
            [self.OUTAGE] * 5 + [
                FakeResponse(200, _status_payload()),
                FakeResponse(200),
            ],
            polls=5,
            config=bridge.WatchdogConfig(auto_restart=True),
        )
        posts = self.posts(session)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][1], "http://charger/restart")
        self.assertEqual(posts[0][2]["json"], {"device": "gateway"})
        self.assertEqual(
            notifier.bodies,
            [
                "Charger offline",
                bridge.WATCHDOG_ALERT_RESTART,
            ],
        )
        health = self.health(db)
        self.assertEqual(health["state"], "unhealthy")
        self.assertEqual(health["reason"], "HTTP answered but the gateway was failing")
        self.assertTrue(health["http_ok"])
        self.assertTrue(health["controller_ok"])
        self.assertEqual(health["last_attempt_at"], self.START + timedelta(seconds=40))
        self.assertEqual(health["attempts_last_hour"], 1)
        self.assertEqual(health["last_action"], "restart_gateway")
        self.assertEqual(health["last_result"], "HTTP 200")
        self.assertEqual(watchdog.failures, 5)

    def test_a_further_failure_inside_the_hour_does_not_restart(self):
        db, session, notifier, watchdog = self.run_loop(
            [
                self.OUTAGE,
                self.OUTAGE,
                self.OUTAGE,
                FakeResponse(200, _status_payload()),
                FakeResponse(200),
                self.OUTAGE,
                FakeResponse(200, _status_payload()),
            ],
            polls=4,
        )
        self.assertEqual(len(self.posts(session)), 1)
        self.assertEqual(
            notifier.bodies,
            ["Charger offline", bridge.WATCHDOG_ALERT_RESTART, bridge.WATCHDOG_ALERT_FAILED],
        )
        self.assertEqual(watchdog.failures, 4)
        self.assertEqual(watchdog.last_attempt_at, self.START + timedelta(seconds=20))

    def test_a_success_clears_the_streak_and_alerts_recovery(self):
        db, session, notifier, watchdog = self.run_loop(
            [
                self.OUTAGE,
                self.OUTAGE,
                self.OUTAGE,
                FakeResponse(200, _status_payload()),
                FakeResponse(200),
                FakeResponse(200, _status_payload()),
            ],
            polls=4,
        )
        self.assertEqual(len(self.posts(session)), 1)
        self.assertEqual(
            notifier.bodies,
            [
                "Charger offline",
                bridge.WATCHDOG_ALERT_RESTART,
                bridge.WATCHDOG_ALERT_RECOVERED,
            ],
        )
        self.assertEqual(watchdog.failures, 0)
        self.assertEqual(watchdog.state, "healthy")
        health = self.health(db)
        self.assertEqual(health["state"], "healthy")
        self.assertEqual(health["reason"], "status polls succeeding")
        self.assertEqual(health["attempts_last_hour"], 1)

    @staticmethod
    def health_writes(db):
        return [
            write for write in db.writes if write[:3] == ("set", "status", "health")
        ]

    def test_a_healthy_charger_writes_health_once(self):
        db, session, notifier, watchdog = self.run_loop([], polls=4)
        self.assertEqual(watchdog.state, "healthy")
        writes = self.health_writes(db)
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0][3]["state"], "healthy")

    def test_recovery_writes_health_once_then_only_ticks(self):
        db, session, notifier, watchdog = self.run_loop(
            [
                self.OUTAGE,
                self.OUTAGE,
                self.OUTAGE,
                FakeResponse(200, _status_payload()),
                FakeResponse(200),
                FakeResponse(200, _status_payload()),
            ],
            polls=5,
        )
        self.assertEqual(watchdog.state, "healthy")
        self.assertEqual(
            [write[3]["state"] for write in self.health_writes(db)],
            ["unhealthy", "healthy"],
        )

    def test_a_frozen_controller_restarts_the_evse(self):
        db, session, notifier, _ = self.run_loop(
            [
                FakeResponse(200, _status_payload()),
                self.OUTAGE,
                self.OUTAGE,
                self.OUTAGE,
                FakeResponse(200, _status_payload(comm_sent=14, comm_success=10)),
                FakeResponse(200),
            ],
            polls=4,
        )
        posts = self.posts(session)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][2]["json"], {"device": "evse"})
        self.assertEqual(notifier.bodies[-1], bridge.WATCHDOG_ALERT_RESTART_EVSE)
        health = self.health(db)
        self.assertFalse(health["controller_ok"])
        self.assertEqual(health["last_action"], "restart_evse")

    def test_http_dead_alerts_without_touching_the_gateway(self):
        db, session, notifier, watchdog = self.run_loop(
            [self.OUTAGE] * 3 + [requests.ConnectTimeout()], polls=3
        )
        self.assertEqual(self.posts(session), [])
        self.assertEqual(
            notifier.bodies,
            ["Charger offline", bridge.WATCHDOG_ALERT_FAILED],
        )
        health = self.health(db)
        self.assertEqual(health["state"], "unhealthy")
        self.assertFalse(health["http_ok"])
        self.assertEqual(health["last_action"], "alert")
        self.assertIsNone(health["last_attempt_at"])
        self.assertEqual(health["attempts_last_hour"], 0)
        self.assertEqual(watchdog.failures, 3)

    def test_spent_attempts_alert_recovery_failed(self):
        db, session, notifier, watchdog = self.run_loop(
            [
                self.OUTAGE,
                self.OUTAGE,
                self.OUTAGE,
                FakeResponse(200, _status_payload()),
                FakeResponse(200),
                self.OUTAGE,
                FakeResponse(200, _status_payload()),
            ],
            polls=4,
            config=bridge.WatchdogConfig(threshold=3, auto_restart=True),
        )
        self.assertEqual(len(self.posts(session)), 1)
        self.assertEqual(
            notifier.bodies,
            [
                "Charger offline",
                bridge.WATCHDOG_ALERT_RESTART,
                bridge.WATCHDOG_ALERT_FAILED,
            ],
        )
        health = self.health(db)
        self.assertEqual(health["last_action"], "restart_gateway")
        self.assertEqual(health["last_result"], "HTTP 200")

    def test_one_recovery_failed_push_per_episode(self):
        db, session, notifier, _ = self.run_loop(
            [
                FakeResponse(200, _status_payload()),
                self.OUTAGE,
                self.OUTAGE,
                self.OUTAGE,
                FakeResponse(200, _status_payload()),
                FakeResponse(200),
                self.OUTAGE,
                self.OUTAGE,
            ],
            polls=6,
            config=bridge.WatchdogConfig(threshold=3, auto_restart=True),
        )
        self.assertEqual(len(self.posts(session)), 1)
        self.assertEqual(
            notifier.bodies,
            [
                "Charger offline",
                bridge.WATCHDOG_ALERT_RESTART,
                bridge.WATCHDOG_ALERT_FAILED,
            ],
        )

    def test_charging_diagnostic_vetoes_restart_with_idle_tracker(self):
        db, session, notifier, _ = self.run_loop(
            [self.OUTAGE, FakeResponse(200, _status_payload(state=3))],
            polls=1,
            data={"status": {"current": {"state": 1}}},
            config=bridge.WatchdogConfig(threshold=1, auto_restart=True),
        )
        self.assertEqual([method for method, _, _ in session.calls], ["get"] * 3)
        self.assertTrue(self.health(db)["http_ok"])
        self.assertEqual(self.health(db)["last_action"], "none")
        self.assertIn(bridge.WATCHDOG_ALERT_BLOCKED_CHARGING, notifier.bodies)

    def test_charging_blocks_the_restart_until_configured(self):
        data = {"status": {"current": {"state": 3}}}
        db, session, notifier, watchdog = self.run_loop(
            [
                self.OUTAGE,
                self.OUTAGE,
                self.OUTAGE,
                FakeResponse(200, _status_payload(state=1)),
            ],
            polls=3,
            data=data,
        )
        self.assertEqual(self.posts(session), [])
        # Cached charging already vetoes recovery: don't even spend the
        # diagnostic GET that could have returned the scripted idle state.
        self.assertEqual(len(session.calls), 6)
        health = self.health(db)
        self.assertEqual(
            health["reason"],
            "charging in progress; WATCHDOG_RESTART_WHILE_CHARGING is off",
        )
        self.assertEqual(health["state"], "unhealthy")
        # A blocked restart needs no diagnostic request.
        self.assertFalse(health["http_ok"])
        # Nothing was attempted, so the guard's reason is the last result and no
        # attempt fields are claimed.
        self.assertEqual(health["last_result"], health["reason"])
        self.assertIsNone(health["last_attempt_at"])
        self.assertEqual(health["attempts_last_hour"], 0)
        # A guard block is not a failed recovery: no "power cycle" advice.
        self.assertEqual(
            notifier.bodies, ["Charger offline", bridge.WATCHDOG_ALERT_BLOCKED_CHARGING]
        )
        self.assertNotIn(bridge.WATCHDOG_ALERT_FAILED, notifier.bodies)
        self.assertEqual(health["last_action"], "none")
        self.assertIn("WATCHDOG_RESTART_WHILE_CHARGING", notifier.bodies[-1])
        self.assertEqual(watchdog.failures, 3)

        db, session, _, _ = self.run_loop(
            [
                self.OUTAGE,
                self.OUTAGE,
                self.OUTAGE,
                FakeResponse(200, _status_payload()),
                FakeResponse(200),
            ],
            polls=3,
            data={"status": {"current": {"state": 3}}},
            config=bridge.WatchdogConfig(threshold=3, auto_restart=True, restart_while_charging=True),
        )
        self.assertEqual(len(self.posts(session)), 1)

    def test_cap_blocked_entry_names_the_cap(self):
        db, session, notifier, watchdog = self.run_loop(
            [
                FakeResponse(200, _status_payload()),
                self.OUTAGE,
                self.OUTAGE,
                self.OUTAGE,
                FakeResponse(200, _status_payload()),
                FakeResponse(200),
                FakeResponse(200, _status_payload()),
                self.OUTAGE,
                self.OUTAGE,
                self.OUTAGE,
                FakeResponse(200, _status_payload()),
            ],
            polls=8,
            config=bridge.WatchdogConfig(threshold=3, auto_restart=True),
        )
        self.assertEqual(len(self.posts(session)), 1)
        self.assertEqual(
            notifier.bodies,
            [
                "Charger offline",
                bridge.WATCHDOG_ALERT_RESTART,
                bridge.WATCHDOG_ALERT_RECOVERED,
                "Charger offline",
                bridge.WATCHDOG_ALERT_BLOCKED_CAP,
            ],
        )
        self.assertNotIn(bridge.WATCHDOG_ALERT_FAILED, notifier.bodies)
        health = self.health(db)
        self.assertIn("hourly cap", health["reason"])
        # The attempt that spent the allowance stays on record.
        self.assertEqual(health["last_action"], "restart_gateway")
        self.assertEqual(health["last_result"], "HTTP 200")

    def test_cooldown_blocked_entry_names_the_cooldown(self):
        db, session, notifier, _ = self.run_loop(
            [
                FakeResponse(200, _status_payload()),
                self.OUTAGE,
                self.OUTAGE,
                self.OUTAGE,
                FakeResponse(200, _status_payload()),
                FakeResponse(200),
                FakeResponse(200, _status_payload()),
                self.OUTAGE,
                self.OUTAGE,
                self.OUTAGE,
                FakeResponse(200, _status_payload()),
            ],
            polls=8,
            config=bridge.WatchdogConfig(threshold=3, auto_restart=True, cooldown=7200),
            step=1000,
        )
        self.assertEqual(len(self.posts(session)), 1)
        self.assertEqual(notifier.bodies[-1], bridge.WATCHDOG_ALERT_BLOCKED_COOLDOWN)
        self.assertNotIn(bridge.WATCHDOG_ALERT_FAILED, notifier.bodies)
        health = self.health(db)
        self.assertIn("cooldown", health["reason"])
        self.assertEqual(health["last_action"], "restart_gateway")

    def test_restart_then_dark_gateway_pushes_one_recovery_failed(self):
        for cap, reason in (
            (1, "hourly cap reached (1/1 attempts)"),
            (2, "charger unreachable over HTTP and MQTT"),
        ):
            with self.subTest(cap=cap):
                db, session, notifier, watchdog = self.run_loop(
                    [self.OUTAGE] * 3
                    + [FakeResponse(200, _status_payload()), FakeResponse(200)]
                    + [self.OUTAGE] * 10,
                    polls=8, config=bridge.WatchdogConfig(
                        threshold=3, auto_restart=True, max_per_hour=cap, cooldown=0,
                    ),
                )
                self.assertEqual(len(self.posts(session)), 1)
                self.assertEqual(notifier.bodies, [
                    "Charger offline",
                    bridge.WATCHDOG_ALERT_RESTART,
                    bridge.WATCHDOG_ALERT_FAILED,
                ])
                self.assertEqual(watchdog.failures, 8)
                self.assertEqual(
                    [(write[3]["http_ok"], write[3]["reason"]) for write in self.health_writes(db)],
                    [(True, "HTTP answered but the gateway was failing"), (False, reason)],
                )
                health = self.health(db)
                self.assertEqual(health["state"], "unhealthy")
                self.assertIs(health["http_ok"], False)
                self.assertEqual(health["reason"], reason)
                self.assertEqual(health["last_attempt_at"], self.START + timedelta(seconds=20))
                self.assertEqual(health["attempts_last_hour"], 1)
                self.assertEqual(health["last_action"], "restart_gateway")
                self.assertEqual(health["last_result"], "HTTP 200")

    def test_health_keeps_the_attempt_after_recovery(self):
        db, session, notifier, _ = self.run_loop(
            [
                self.OUTAGE,
                self.OUTAGE,
                self.OUTAGE,
                FakeResponse(200, _status_payload()),
                FakeResponse(200),
                self.OUTAGE,
                FakeResponse(200, _status_payload()),
            ],
            polls=5,
        )
        self.assertEqual(
            notifier.bodies,
            [
                "Charger offline",
                bridge.WATCHDOG_ALERT_RESTART,
                bridge.WATCHDOG_ALERT_FAILED,
                bridge.WATCHDOG_ALERT_RECOVERED,
            ],
        )
        health = self.health(db)
        self.assertEqual(health["state"], "healthy")
        self.assertEqual(health["last_action"], "restart_gateway")
        self.assertEqual(health["last_result"], "HTTP 200")
        self.assertEqual(health["attempts_last_hour"], 1)

    def test_a_failed_restart_post_is_recorded_and_counts(self):
        db, session, notifier, watchdog = self.run_loop(
            [
                self.OUTAGE,
                self.OUTAGE,
                self.OUTAGE,
                FakeResponse(200, _status_payload()),
                FakeResponse(500),
            ],
            polls=3,
        )
        self.assertEqual(len(self.posts(session)), 1)
        self.assertEqual(
            notifier.bodies,
            ["Charger offline", bridge.WATCHDOG_ALERT_RESTART],
        )
        health = self.health(db)
        self.assertTrue(health["last_result"].startswith("failed ("))
        self.assertEqual(health["last_action"], "restart_gateway")
        self.assertEqual(health["attempts_last_hour"], 1)
        # The failed POST still spends the cooldown, so no immediate retry.
        self.assertEqual(watchdog.last_attempt_at, self.START + timedelta(seconds=20))

    def test_disabled_watchdog_only_flags_the_outage(self):
        db, session, notifier, watchdog = self.run_loop(
            [
                self.OUTAGE,
                self.OUTAGE,
                self.OUTAGE,
                FakeResponse(200, _status_payload()),
            ],
            polls=4,
            config=bridge.WatchdogConfig(enabled=False),
        )
        self.assertEqual(self.posts(session), [])
        # The outage edge pushes once; the restore sends no recovery push even
        # though the disabled watchdog never observed the failure.
        self.assertEqual(notifier.bodies, ["Charger offline"])
        self.assertEqual(watchdog.failures, 0)
        # Restore is status-loop business, not watchdog business: the document
        # returns online while status/health stays absent.
        self.assertTrue(db.data["status"]["current"]["charger_online"])
        self.assertNotIn("health", db.data["status"])

    # MQTT reachability only affects alert wording, never restart routing.

    def test_http_dead_with_mqtt_ready_alerts_without_restarting(self):
        mqtt = _FakeMqtt()
        db, session, notifier, watchdog = self.run_loop(
            [self.OUTAGE, self.OUTAGE, self.OUTAGE, self.OUTAGE],
            polls=3,
            mqtt=mqtt,
        )
        self.assertEqual(self.posts(session), [])
        self.assertEqual(mqtt.published, [])
        self.assertEqual(
            notifier.bodies,
            ["Charger offline", bridge.WATCHDOG_ALERT_HTTP_ONLY],
        )
        health = self.health(db)
        self.assertEqual(health["state"], "unhealthy")
        self.assertEqual(health["last_action"], "alert")
        self.assertIsNone(health["last_transport"])
        self.assertIsNone(health["last_attempt_at"])
        self.assertEqual(health["attempts_last_hour"], 0)
        self.assertIsNone(watchdog.last_transport)

    def test_an_lwt_disconnect_makes_the_outage_alert_only(self):
        mqtt = _FakeMqtt(announced=False)
        db, session, notifier, watchdog = self.run_loop(
            [self.OUTAGE, self.OUTAGE, self.OUTAGE, self.OUTAGE],
            polls=3,
            mqtt=mqtt,
        )
        self.assertEqual(mqtt.published, [])
        self.assertEqual(self.posts(session), [])
        self.assertEqual(
            notifier.bodies,
            ["Charger offline", bridge.WATCHDOG_ALERT_FAILED],
        )
        health = self.health(db)
        self.assertEqual(health["last_action"], "alert")
        self.assertIsNone(health["last_transport"])
        self.assertIsNone(health["last_attempt_at"])
        self.assertEqual(health["attempts_last_hour"], 0)
        self.assertFalse(health["mqtt_connected"])
        self.assertFalse(health["mqtt_announced"])

    def test_an_announced_connected_gateway_is_not_restart_evidence(self):
        mqtt = _FakeMqtt(announced=True)
        db, session, notifier, _ = self.run_loop(
            [self.OUTAGE, self.OUTAGE, self.OUTAGE, self.OUTAGE],
            polls=3,
            mqtt=mqtt,
        )
        self.assertEqual(mqtt.published, [])
        self.assertEqual(notifier.bodies[-1], bridge.WATCHDOG_ALERT_HTTP_ONLY)

    def test_the_charging_guard_applies_even_with_mqtt_ready(self):
        db, session, notifier, _ = self.run_loop(
            [self.OUTAGE, self.OUTAGE, self.OUTAGE, self.OUTAGE],
            polls=3,
            data={"status": {"current": {"state": 3}}},
            mqtt=_FakeMqtt(),
        )
        self.assertEqual(self.posts(session), [])
        health = self.health(db)
        self.assertIn("charging in progress", health["reason"])
        self.assertIsNone(health["last_transport"])
        self.assertEqual(
            notifier.bodies, ["Charger offline", bridge.WATCHDOG_ALERT_BLOCKED_CHARGING]
        )

    def test_repeated_http_failures_with_mqtt_ready_are_alert_only(self):
        mqtt = _FakeMqtt()
        db, session, notifier, _ = self.run_loop(
            [self.OUTAGE] * 10,
            polls=4,
            mqtt=mqtt,
        )
        self.assertEqual(mqtt.published, [])
        self.assertEqual(
            notifier.bodies,
            [
                "Charger offline",
                bridge.WATCHDOG_ALERT_HTTP_ONLY,
            ],
        )
        health = self.health(db)
        self.assertEqual(health["attempts_last_hour"], 0)
        self.assertIn("unreachable over HTTP", health["reason"])

    def test_a_cached_controller_fault_does_not_restart_the_evse_over_mqtt(self):
        mqtt = _FakeMqtt()
        db, session, notifier, _ = self.run_loop(
            [
                FakeResponse(200, _status_payload(rapi_connected=False)),
                self.OUTAGE,
                self.OUTAGE,
                self.OUTAGE,
                self.OUTAGE,
            ],
            polls=4,
            mqtt=mqtt,
        )
        self.assertEqual(self.posts(session), [])
        self.assertEqual(mqtt.published, [])
        self.assertEqual(notifier.bodies[-1], bridge.WATCHDOG_ALERT_HTTP_ONLY)
        health = self.health(db)
        self.assertFalse(health["controller_ok"])
        self.assertEqual(health["last_action"], "alert")
        self.assertIsNone(health["last_transport"])

    def test_auto_restart_false_never_probes_or_tries_either_restart_transport(self):
        mqtt = _FakeMqtt()
        db, session, notifier, watchdog = self.run_loop(
            [self.OUTAGE] * 5,
            polls=5,
            mqtt=mqtt,
            config=bridge.WatchdogConfig(),
        )
        self.assertEqual(self.posts(session), [])
        self.assertEqual(mqtt.published, [])
        self.assertEqual(len(session.calls), 10)
        health = self.health(db)
        self.assertEqual(health["last_action"], "alert")
        self.assertEqual(health["attempts_last_hour"], 0)
        self.assertEqual(notifier.bodies[-1], bridge.WATCHDOG_ALERT_DISABLED)
        self.assertEqual(watchdog.failures, 5)
        self.assertEqual(watchdog.transport.counts.snapshot(), {
            "http: HTTP GET /status": 10,
            "http: watchdog alert no restart": 1,
        })

    def test_recovery_after_an_http_only_outage_preserves_alert_history(self):
        mqtt = _FakeMqtt()
        db, session, notifier, _ = self.run_loop(
            [
                self.OUTAGE,
                self.OUTAGE,
                self.OUTAGE,
                requests.ConnectTimeout(),
                FakeResponse(200, _status_payload()),
            ],
            polls=4,
            mqtt=mqtt,
        )
        self.assertEqual(
            notifier.bodies,
            [
                "Charger offline",
                bridge.WATCHDOG_ALERT_HTTP_ONLY,
                bridge.WATCHDOG_ALERT_RECOVERED,
            ],
        )
        health = self.health(db)
        self.assertEqual(health["state"], "healthy")
        self.assertEqual(health["last_action"], "alert")
        self.assertIsNone(health["last_transport"])


class ChargerHostGrammarTests(unittest.TestCase):
    """The bridge re-validates addresses before using them as destinations."""

    ACCEPTED = (
        "192.168.1.50",
        "192.168.0.145",
        "0.0.0.0",
        "255.255.255.255",
        "evse.local",
        # This Pi's own CHARGER_HOST: mixed case and an mDNS .local name must
        # survive the normalizer untouched.
        "TerranceCharge.local",
        "my-charger.local",
        "host",
        "a",
        "1.2.3.4.5",  # five numeric labels is not an IPv4 literal
    )

    REJECTED = (
        "",
        "   ",
        "http://192.168.1.50",
        "https://evse.local",
        "192.168.1.50:8080",
        "192.168.1.50/status",
        "192.168.1.50 status",
        "192.168. 1.50",
        "a@b",
        "user@192.168.1.50",
        ".192.168.1.50",
        "192.168.1.50.",
        "-charger",
        "charger-",
        "192.168.1.50-",
        "999.1.1.1",
        "192.168.1.256",
        "001.002.003.004",
        "0172.016.0.145",
        "192.168.00.145",
        "0xAC.0x10.0.145",
        "192.168.145",
        "0x7f000001",
        "2130706433",
        "evse_local",
        "charger..local",
    )

    def test_accepted_values_are_returned_as_typed(self):
        for value in self.ACCEPTED:
            with self.subTest(value=value):
                self.assertEqual(bridge._normalize_charger_host(value), value)

    def test_surrounding_whitespace_is_trimmed(self):
        self.assertEqual(
            bridge._normalize_charger_host("  192.168.1.50\t"), "192.168.1.50"
        )
        self.assertIsNone(bridge._normalize_charger_host("   "))

    def test_rejected_values(self):
        for value in self.REJECTED:
            with self.subTest(value=value):
                self.assertIsNone(bridge._normalize_charger_host(value, strict=True))

    def test_non_strings_are_rejected(self):
        for value in (None, 42, 1.5, ["192.168.1.50"], b"192.168.1.50"):
            with self.subTest(value=value):
                self.assertIsNone(bridge._normalize_charger_host(value))

    def test_the_host_length_cap(self):
        labels = ["a" * 63, "b" * 63, "c" * 63, "d" * 61]
        host = ".".join(labels)
        self.assertEqual(len(host), 253)
        self.assertEqual(bridge._normalize_charger_host(host), host)
        self.assertIsNone(bridge._normalize_charger_host(host + "e"))

    def test_the_label_length_cap(self):
        self.assertEqual(
            bridge._normalize_charger_host("a" * 63 + ".local"), "a" * 63 + ".local"
        )
        self.assertIsNone(bridge._normalize_charger_host("a" * 64 + ".local"))


class ChargerHostTests(unittest.TestCase):
    """The holder: one swap point every consumer reads per request."""

    def test_base_and_host_track_the_constructor_value(self):
        host = bridge.ChargerHost("TerranceCharge.local")
        self.assertEqual(host.host, "TerranceCharge.local")
        self.assertEqual(host.base, "http://TerranceCharge.local")

    def test_set_swaps_the_base_and_reports_the_change(self):
        host = _host("192.168.0.145")
        self.assertTrue(host.set("192.168.1.50"))
        self.assertEqual(host.host, "192.168.1.50")
        self.assertEqual(host.base, "http://192.168.1.50")

    def test_the_same_value_reports_no_change(self):
        host = _host("192.168.1.50")
        self.assertFalse(host.set("192.168.1.50"))
        self.assertFalse(host.set(" 192.168.1.50 "))
        self.assertEqual(host.base, "http://192.168.1.50")

    def test_a_malformed_or_missing_value_never_sets(self):
        host = _host("192.168.1.50")
        for value in ("http://192.168.1.50", "192.168.1.50:8080", "", None):
            with self.subTest(value=value):
                self.assertFalse(host.set(value))
                self.assertEqual(host.base, "http://192.168.1.50")

    def test_the_constructor_rejects_an_invalid_host(self):
        with self.assertRaises(ValueError):
            bridge.ChargerHost("http://192.168.1.50")


class SeedHostTests(unittest.TestCase):
    """Startup seeding: a saved app value beats CHARGER_HOST, safely."""

    def seed(self, data=None, bootstrap="192.168.0.145", fail_reads=False):
        db = FakeDB(data)
        db.fail_reads = fail_reads
        logs = []
        with mock.patch.object(bridge, "log", logs.append):
            host = bridge.seed_host(db, bootstrap).host
        return host, logs

    def test_a_stored_value_beats_the_environment(self):
        host, logs = self.seed(
            {"settings": {"current": {"charger_host": "192.168.1.50", "rate": 0.2}}}
        )
        self.assertEqual(host, "192.168.1.50")
        self.assertEqual(logs, ["charger host: http://192.168.1.50 (app settings)"])

    def test_a_stored_hostname_is_accepted(self):
        host, logs = self.seed(
            {"settings": {"current": {"charger_host": "evse.local"}}}
        )
        self.assertEqual(host, "evse.local")
        self.assertEqual(logs, ["charger host: http://evse.local (app settings)"])

    def test_an_existing_legacy_numeric_app_host_is_preserved(self):
        host, _ = self.seed({"settings": {"current": {"charger_host": "192.168.145"}}})
        self.assertEqual(host, "192.168.145")

    def test_a_malformed_stored_value_is_logged_and_ignored(self):
        host, logs = self.seed(
            {"settings": {"current": {"charger_host": "192.168.1.50:8080"}}}
        )
        self.assertEqual(host, "192.168.0.145")
        self.assertEqual(
            logs,
            [
                "charger host rejected: 192.168.1.50:8080 (using 192.168.0.145)",
                "charger host: http://192.168.0.145 (environment)",
            ],
        )

    def test_an_absent_key_uses_the_environment(self):
        for data in ({}, {"settings": {"current": {"rate": 0.2}}}):
            with self.subTest(data=data):
                host, logs = self.seed(data or None)
                self.assertEqual(host, "192.168.0.145")
                self.assertEqual(
                    logs, ["charger host: http://192.168.0.145 (environment)"]
                )

    def test_a_blank_stored_value_uses_the_environment(self):
        host, logs = self.seed({"settings": {"current": {"charger_host": "  "}}})
        self.assertEqual(host, "192.168.0.145")
        self.assertEqual(logs, ["charger host: http://192.168.0.145 (environment)"])

    def test_a_read_failure_falls_back_to_the_environment(self):
        host, logs = self.seed(None, fail_reads=True)
        self.assertEqual(host, "192.168.0.145")
        self.assertEqual(len(logs), 2)
        self.assertTrue(logs[0].startswith("charger host: settings read failed"))
        self.assertEqual(logs[1], "charger host: http://192.168.0.145 (environment)")

    def test_a_malformed_bootstrap_falls_back_to_the_built_in_default(self):
        host, logs = self.seed(None, bootstrap="http://192.168.1.50")
        self.assertEqual(host, bridge.DEFAULT_CHARGER_HOST)
        self.assertEqual(
            logs[0],
            f"charger host rejected: http://192.168.1.50 "
            f"(using {bridge.DEFAULT_CHARGER_HOST})",
        )


class SettingsLoopTests(unittest.TestCase):
    """``settings/current.charger_host`` applied live, by its own thread."""

    def run_loop(
        self,
        data=None,
        host=None,
        bootstrap="192.168.0.145",
        fail_reads=False,
        polls=1,
    ):
        db = FakeDB(data)
        db.fail_reads = fail_reads
        host = host or _host(bootstrap)
        stop = _RecordingStop(polls)
        logs = []
        with (
            mock.patch.object(bridge, "_stop", stop),
            mock.patch.object(bridge, "log", logs.append),
        ):
            bridge.settings_loop(db, host, bootstrap, 60)
        return host, logs, stop

    def test_a_valid_change_is_applied_and_logged(self):
        host, logs, _ = self.run_loop(
            {"settings": {"current": {"charger_host": "192.168.1.50"}}}
        )
        self.assertEqual(host.base, "http://192.168.1.50")
        self.assertEqual(
            logs,
            [
                "charger host: http://192.168.0.145 -> http://192.168.1.50 (app settings)"
            ],
        )

    def test_a_legacy_numeric_app_host_is_applied_live(self):
        host, _, _ = self.run_loop(
            {"settings": {"current": {"charger_host": "192.168.00.145"}}}
        )
        self.assertEqual(host.host, "192.168.00.145")

    def test_a_cleared_key_reverts_to_the_bootstrap(self):
        host, logs, _ = self.run_loop(
            {"settings": {"current": {"rate": 0.2}}}, host=_host("192.168.1.50")
        )
        self.assertEqual(host.base, "http://192.168.0.145")
        self.assertEqual(
            logs,
            ["charger host: http://192.168.1.50 -> http://192.168.0.145 (environment)"],
        )

    def test_a_blank_value_is_a_clear(self):
        host, logs, _ = self.run_loop(
            {"settings": {"current": {"charger_host": "   "}}},
            host=_host("192.168.1.50"),
        )
        self.assertEqual(host.base, "http://192.168.0.145")
        self.assertIn("(environment)", logs[0])

    def test_an_absent_settings_document_reverts_to_the_bootstrap(self):
        host, logs, _ = self.run_loop(host=_host("192.168.1.50"))
        self.assertEqual(host.base, "http://192.168.0.145")
        self.assertEqual(
            logs,
            ["charger host: http://192.168.1.50 -> http://192.168.0.145 (environment)"],
        )

    def test_a_malformed_value_is_rejected_and_the_host_kept(self):
        host, logs, _ = self.run_loop(
            {"settings": {"current": {"charger_host": "192.168.1.50:8080"}}},
            host=_host("192.168.0.145"),
        )
        self.assertEqual(host.base, "http://192.168.0.145")
        self.assertEqual(
            logs,
            ["charger host rejected: 192.168.1.50:8080 (keeping http://192.168.0.145)"],
        )

    def test_a_read_error_keeps_the_current_host(self):
        host, logs, _ = self.run_loop(host=_host("192.168.1.50"), fail_reads=True)
        self.assertEqual(host.base, "http://192.168.1.50")
        self.assertEqual(len(logs), 1)
        self.assertTrue(logs[0].startswith("charger host: settings read failed"))
        self.assertIn("keeping http://192.168.1.50", logs[0])

    def test_an_unchanged_value_logs_nothing(self):
        # The key is absent on every install that never set it: a per-tick log
        # line would fill the journal for no transition at all.
        host, logs, _ = self.run_loop(
            {"settings": {"current": {"rate": 0.2}}}, host=_host("192.168.0.145")
        )
        self.assertEqual(logs, [])

    def test_each_tick_waits_the_refresh_interval(self):
        _, _, stop = self.run_loop(polls=2)
        self.assertEqual(stop.waits, [60, 60])


class _SilentMqtt:
    """An MQTT source that publishes but never confirms: forces the reconcile."""

    ready = True

    def publish(self, topic, payload, qos=0):
        pass

    def wait_for_state(self, predicate, timeout):
        return False


class HostSwapTests(unittest.TestCase):
    """Every consumer builds its URL from the holder, after a live swap."""

    START = datetime(2026, 10, 20, 12, tzinfo=UTC)

    def status_loop(self, host, session, polls, on_wait=None, watchdog=None):
        db = FakeDB()
        tracker = bridge.StatusTracker(db)
        notifier = _RecordingNotifier()
        transport = bridge.ChargerTransport(session)
        watchdog = watchdog or bridge.Watchdog(
            db, host, None, transport, notifier, bridge.WatchdogConfig()
        )
        with mock.patch.object(bridge, "_stop", _StopAfter(polls, on_wait)):
            bridge.status_loop(
                db, host, None, transport, 10, tracker, notifier, watchdog
            )
        return session

    def test_the_status_loop_polls_the_swapped_host(self):
        host = _host()
        session = FakeSession([FakeResponse(200, _status_payload())] * 2)
        self.status_loop(host, session, 2, on_wait=lambda: host.set("192.168.1.50"))
        self.assertEqual(
            [call[1] for call in session.calls],
            ["http://charger/status", "http://192.168.1.50/status"],
        )

    def test_the_config_loop_fetches_from_the_swapped_host(self):
        host = _host()
        session = FakeSession([FakeResponse(200, {"firmware": "5.1.5"})] * 2)
        transport = bridge.ChargerTransport(session)
        with mock.patch.object(
            bridge, "_stop", _StopAfter(2, lambda: host.set("192.168.1.50"))
        ):
            bridge.config_loop(FakeDB(), host, None, transport, 60)
        self.assertEqual(
            [call[1] for call in session.calls],
            ["http://charger/config", "http://192.168.1.50/config"],
        )

    def test_the_schedule_loop_reads_the_plan_from_the_swapped_host(self):
        host = _host()
        session = FakeSession([FakeResponse(200, [])] * 2)
        transport = bridge.ChargerTransport(session)
        with mock.patch.object(
            bridge, "_stop", _StopAfter(2, lambda: host.set("192.168.1.50"))
        ):
            bridge.schedule_loop(FakeDB(), host, None, transport, 60, 300, mock.Mock())
        self.assertEqual(
            [call[1] for call in session.calls],
            ["http://charger/schedule/plan", "http://192.168.1.50/schedule/plan"],
        )

    def test_the_schedule_sync_posts_to_the_swapped_host(self):
        host = _host()
        session = FakeSession([FakeResponse(200, []), FakeResponse(200)])
        host.set("192.168.1.50")
        bridge.sync_schedule(
            session,
            host,
            None,
            [{"id": 1, "state": "active", "time": "10:00:00", "days": []}],
        )
        self.assertTrue(
            all(call[1].startswith("http://192.168.1.50/") for call in session.calls)
        )

    def test_the_command_loop_dispatches_to_the_swapped_host(self):
        host = _host()
        db = FakeDB(
            {
                "commands": {
                    "a": {
                        "status": "pending",
                        "type": "pause",
                        "created_at": datetime.now(UTC),
                    }
                }
            }
        )
        session = FakeSession([FakeResponse(200), FakeResponse(200)])
        transport = bridge.ChargerTransport(session)

        def swap_and_queue():
            host.set("192.168.1.50")
            db.data["commands"]["b"] = {
                "status": "pending",
                "type": "resume",
                "created_at": datetime.now(UTC),
            }

        with mock.patch.object(bridge, "_stop", _StopAfter(2, swap_and_queue)):
            bridge.command_loop(db, host, None, transport, 0)
        self.assertEqual(
            [call[1] for call in session.calls],
            ["http://charger/override", "http://192.168.1.50/override"],
        )

    def test_a_direct_command_after_a_swap_targets_the_new_host(self):
        host = _host()
        session = FakeSession([FakeResponse(200)])
        host.set("192.168.1.50")
        bridge.apply_command(session, host, None, {"type": "set_current", "amps": 16})
        self.assertEqual(session.calls[0][1], "http://192.168.1.50/override")

    def test_the_mqtt_override_reconcile_targets_the_new_host(self):
        host = _host()
        session = FakeSession([FakeResponse(200, {"state": 254, "manual_override": 1})])
        host.set("192.168.1.50")
        extra = bridge._apply_override_mqtt(
            session, host, None, _SilentMqtt(), "pause", {"type": "pause"}, 0
        )
        self.assertEqual(extra, {"transport": "mqtt"})
        self.assertEqual(session.calls[0][1], "http://192.168.1.50/status")

    def test_the_watchdog_probes_and_restarts_the_swapped_host(self):
        host = _host()
        db = FakeDB()
        clock = _Clock(self.START)
        outage = requests.ConnectionError("charger unreachable")
        session = _WatchdogSession([outage] * 6)
        transport = bridge.ChargerTransport(session)
        notifier = _RecordingNotifier()
        tracker = bridge.StatusTracker(db)
        watchdog = bridge.Watchdog(
            db, host, None, transport, notifier,
            bridge.WatchdogConfig(threshold=3, auto_restart=True),
            clock,
        )

        def swap():
            host.set("192.168.1.50")
            clock.advance(10)

        with (
            mock.patch.object(bridge, "_stop", _StopAfter(3, swap)),
            mock.patch.object(bridge, "_wait_status_retry", return_value=False),
        ):
            bridge.status_loop(
                db, host, None, transport, 10, tracker, notifier, watchdog
            )
        urls = [call[1] for call in session.calls]
        self.assertEqual(urls[:2], ["http://charger/status"] * 2)
        self.assertTrue(
            all(url.startswith("http://192.168.1.50/") for url in urls[2:]), urls
        )
        self.assertIn("http://192.168.1.50/restart", urls)

    def test_an_unreachable_swapped_host_keeps_the_loop_cycling(self):
        host = _host()
        outage = requests.ConnectionError("No route to host")
        session = FakeSession([FakeResponse(200, _status_payload())] + [outage] * 4)
        db = FakeDB()
        tracker = bridge.StatusTracker(db)
        notifier = _RecordingNotifier()
        transport = bridge.ChargerTransport(session)
        watchdog = bridge.Watchdog(
            db, host, None, transport, notifier, bridge.WatchdogConfig()
        )
        logs = []
        with (
            mock.patch.object(
                bridge, "_stop", _StopAfter(3, lambda: host.set("192.168.1.50"))
            ),
            mock.patch.object(bridge, "log", logs.append),
            mock.patch.object(bridge, "_wait_status_retry", return_value=False),
        ):
            bridge.status_loop(
                db, host, None, transport, 10, tracker, notifier, watchdog
            )
        # Three rounds: the first on the old address, then two attempts each
        # on an address the charger does not answer.
        self.assertEqual(len(session.calls), 5)
        self.assertEqual(session.calls[1][1], "http://192.168.1.50/status")
        self.assertTrue(any("charger offline" in line for line in logs), logs)
        self.assertFalse(any("status loop error" in line for line in logs), logs)


class ShutdownSignalTests(unittest.TestCase):
    def test_drain_uses_first_signal_time_after_teardown(self):
        sigterm, sigint = bridge.signal.SIGTERM, bridge.signal.SIGINT
        for first, second in ((sigterm, sigint), (sigint, sigterm)):
            with self.subTest(first=first):
                handlers = {}

                def command_loop(*args):
                    clock.return_value = 100
                    handlers[first](first, None)
                    self.assertTrue(bridge._stop.is_set())
                    self.assertEqual(bridge._stop_requested_at, 100)
                    clock.return_value = 102
                    handlers[second](second, None)
                    self.assertEqual(bridge._stop_requested_at, 100)

                def join(*, timeout):
                    clock.return_value += timeout

                def drain(*, started_at):
                    self.assertGreater(clock.return_value, 102)
                    self.assertEqual(started_at, 100)

                with (
                    mock.patch.dict(bridge._FILE_ENV, {}, clear=True),
                    mock.patch.dict(os.environ, {}, clear=True),
                    mock.patch.object(bridge, "init_firestore", return_value=FakeDB()),
                    mock.patch.object(bridge, "make_charger_session"),
                    mock.patch.object(bridge, "log"),
                    mock.patch.object(bridge, "_stop", threading.Event()),
                    mock.patch.object(bridge, "_stop_requested_at", None),
                    mock.patch.object(bridge.time, "monotonic", return_value=0) as clock,
                    mock.patch.object(bridge.signal, "signal", side_effect=handlers.__setitem__),
                    mock.patch.object(bridge.threading, "Thread") as thread,
                    mock.patch.object(bridge, "command_loop", side_effect=command_loop),
                    mock.patch.object(bridge, "StatusSink") as sink,
                ):
                    thread.return_value.join.side_effect = join
                    sink.return_value.drain_history.side_effect = drain
                    bridge.main()
                    sink.return_value.drain_history.assert_called_once_with(started_at=100)


class MainSeedingTests(unittest.TestCase):
    """main() wires the app value over the env bootstrap, and names it."""

    def run_main(self, data=None, env=None, fail_reads=False):
        db = FakeDB(data)
        db.fail_reads = fail_reads
        logs = []
        with (
            mock.patch.dict(bridge._FILE_ENV, {}, clear=True),
            mock.patch.dict(os.environ, env or {}, clear=True),
            mock.patch.object(bridge, "init_firestore", return_value=db),
            mock.patch.object(bridge, "run") as run,
            mock.patch.object(bridge, "log", logs.append),
            mock.patch.object(bridge, "ChargerTransport"),
        ):
            bridge.main()
        return run, logs

    def test_startup_names_auth_mode_once_and_never_logs_the_password(self):
        password = token_hex(16)
        for env, auth, message in (
            ({}, None, "charger authentication: disabled"),
            (
                {"CHARGER_HOST": "charger.local", "CHARGER_USER": "bridge-user", "CHARGER_PASS": password},
                ("bridge-user", password),
                "charger authentication: enabled (user 'bridge-user')",
            ),
        ):
            with self.subTest(enabled=auth is not None):
                run, logs = self.run_main(env=env)
                self.assertEqual(run.call_args.args[2], auth)
                self.assertNotIn(password, "\n".join(logs))
                self.assertEqual([line for line in logs if line.startswith("charger authentication:")], [message])

    def test_auth_pins_local_host_at_startup_and_across_app_changes(self):
        data = {"settings": {"current": {"charger_host": "app-host"}}}
        run, logs = self.run_main(
            data, {"CHARGER_HOST": "local-charger", "CHARGER_USER": "bridge-user"},
        )
        host = run.call_args.args[1]
        self.assertEqual(host.base, "http://local-charger")
        db = FakeDB(data)
        changes = iter(["other-app-host", "other-app-host", "LOCAL-CHARGER", "app-host", None])

        def change_app_host():
            self.assertEqual(host.base, "http://local-charger")
            db.data["settings"]["current"]["charger_host"] = next(changes)

        with (
            mock.patch.object(bridge, "log", logs.append),
            mock.patch.object(bridge, "_stop", _StopAfter(5, change_app_host)),
        ):
            bridge.settings_loop(db, host, "local-charger", 60)
        self.assertEqual(host.base, "http://local-charger")
        self.assertEqual(sum("ignoring app override" in line for line in logs), 3)

    def test_auth_requires_a_valid_local_host(self):
        for host in (None, "http://invalid-host", "0172.016.0.145", "0xAC.0x10.0.145"):
            env = {"CHARGER_USER": "bridge-user"}
            if host is not None:
                env["CHARGER_HOST"] = host
            with self.subTest(env=env), self.assertRaisesRegex(SystemExit, "CHARGER_HOST"):
                self.run_main({"settings": {"current": {"charger_host": "app-host"}}}, env)

    def test_the_app_value_overrides_the_environment_at_startup(self):
        run, logs = self.run_main(
            {"settings": {"current": {"charger_host": "192.168.1.50"}}},
            {"CHARGER_HOST": "192.168.0.145"},
        )
        self.assertIsInstance(run.call_args.args[1], bridge.ChargerHost)
        self.assertEqual(run.call_args.args[1].base, "http://192.168.1.50")
        self.assertIn("charger host: http://192.168.1.50 (app settings)", logs)
        self.assertTrue(
            any(line.startswith("bridge started: http://192.168.1.50") for line in logs)
        )
        self.assertEqual(run.call_args.args[7], "192.168.0.145")

    def test_the_environment_seeds_a_fresh_pi(self):
        run, logs = self.run_main({"settings": {"current": {"rate": 0.2}}})
        self.assertEqual(run.call_args.args[1].base, "http://192.168.0.145")
        self.assertIn("charger host: http://192.168.0.145 (environment)", logs)

    def test_a_malformed_app_value_falls_back_to_the_environment(self):
        run, logs = self.run_main(
            {"settings": {"current": {"charger_host": "192.168.1.50/status"}}},
            {"CHARGER_HOST": "192.168.0.145"},
        )
        self.assertEqual(run.call_args.args[1].base, "http://192.168.0.145")
        self.assertIn(
            "charger host rejected: 192.168.1.50/status (using 192.168.0.145)", logs
        )

    def test_a_settings_read_failure_still_starts_the_bridge(self):
        run, logs = self.run_main(fail_reads=True)
        self.assertEqual(run.call_args.args[1].base, "http://192.168.0.145")
        self.assertTrue(any("settings read failed" in line for line in logs), logs)

    def test_the_settings_interval_is_wired_and_env_overridable(self):
        run, logs = self.run_main(env={"SETTINGS_INTERVAL": "15"})
        self.assertEqual(run.call_args.args[3][5], 15)
        self.assertIn("settings 15s", " ".join(logs))

    def test_the_notifications_interval_defaults_to_five_minutes(self):
        run, logs = self.run_main()
        self.assertEqual(run.call_args.args[3][6], 300)
        self.assertIn("notifications 300s", " ".join(logs))

    def test_the_notifications_interval_is_env_overridable(self):
        run, logs = self.run_main(env={"NOTIFICATIONS_INTERVAL": "120"})
        self.assertEqual(run.call_args.args[3][6], 120)
        self.assertIn("notifications 120s", " ".join(logs))

    def test_a_bad_settings_interval_fails_loudly(self):
        with (
            mock.patch.dict(bridge._FILE_ENV, {}, clear=True),
            mock.patch.dict(os.environ, {"SETTINGS_INTERVAL": "soon"}, clear=True),
            mock.patch.object(bridge, "init_firestore") as init,
        ):
            with self.assertRaises(SystemExit) as raised:
                bridge.main()
        self.assertIn("SETTINGS_INTERVAL", str(raised.exception))
        init.assert_not_called()


class MainExitTests(unittest.TestCase):
    """main()'s startup exits: bad intervals and failed Firestore init.

    Each exit must fire before run() — the bridge never starts polling on a
    broken environment (the fail-loud rule).
    """

    MESSAGE = (
        "STATUS_INTERVAL, CONFIG_INTERVAL, SCHEDULE_INTERVAL, "
        "SCHEDULE_RECONCILE_INTERVAL, COMMAND_INTERVAL, SETTINGS_INTERVAL and "
        "NOTIFICATIONS_INTERVAL must be numbers."
    )

    def exit_main(self, env=None, init_raises=None):
        with (
            mock.patch.dict(bridge._FILE_ENV, {}, clear=True),
            mock.patch.dict(os.environ, env or {}, clear=True),
            mock.patch.object(
                bridge, "init_firestore", side_effect=init_raises
            ) as init,
            mock.patch.object(bridge, "run") as run,
        ):
            with self.assertRaises(SystemExit) as raised:
                bridge.main()
        return str(raised.exception.code), init, run

    def test_any_bad_interval_exits_before_firestore_or_run(self):
        for name in (
            "STATUS_INTERVAL",
            "CONFIG_INTERVAL",
            "SCHEDULE_INTERVAL",
            "SCHEDULE_RECONCILE_INTERVAL",
            "COMMAND_INTERVAL",
            "SETTINGS_INTERVAL",
            "NOTIFICATIONS_INTERVAL",
        ):
            with self.subTest(variable=name):
                code, init, run = self.exit_main(env={name: "not-a-number"})
                self.assertEqual(code, self.MESSAGE)
                init.assert_not_called()
                run.assert_not_called()

    def test_failed_firestore_init_exits_with_the_reason(self):
        reason = "service-account key not found: /nowhere/key.json"
        code, init, run = self.exit_main(init_raises=RuntimeError(reason))
        init.assert_called_once_with()
        self.assertEqual(code, reason)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
