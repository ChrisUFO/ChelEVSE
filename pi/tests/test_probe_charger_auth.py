"""Pin the one-shot auth probe to GET-only, redacted route evidence."""

import os
import sys
import unittest
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from unittest import mock

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bridge
from fakes import FakeResponse, FakeSession, _host
from transport import ChargerTransport


class ChargerAuthProbeTests(unittest.TestCase):
    def test_reports_open_and_protected_routes_without_mutating_or_leaking(self):
        from probe_charger_auth import probe

        auth = ("bridge-user", token_hex(16))
        routes = ("/status", "/config", "/schedule", "/schedule/plan", "/claims/target", "/notifications")
        session = FakeSession([
            FakeResponse(200), FakeResponse(200),
            FakeResponse(401, text=auth[1]), FakeResponse(200),
            FakeResponse(403), FakeResponse(403),
            FakeResponse(302), FakeResponse(200),
            requests.Timeout(auth[1]), FakeResponse(200),
            FakeResponse(500), FakeResponse(200),
        ])
        lines = []
        probe(ChargerTransport(session), _host(), auth, emit=lines.append)

        self.assertEqual(
            [(method, url, kwargs["auth"]) for method, url, kwargs in session.calls],
            [("get", f"http://charger{route}", credentials) for route in routes for credentials in (None, auth)],
        )
        self.assertTrue(all(call[2]["allow_redirects"] is False for call in session.calls))
        self.assertTrue(all(call[2]["headers"]["Cookie"] == "" for call in session.calls))
        self.assertEqual(lines, [
            "/status: HTTP 200 unauthenticated; with credentials: HTTP 200",
            "/config: HTTP 401 (auth required); with credentials: HTTP 200",
            "/schedule: HTTP 403 (auth required); with credentials: HTTP 403",
            "/schedule/plan: HTTP 302 (auth requirement unknown); with credentials: HTTP 200",
            "/claims/target: Timeout (auth requirement unknown); with credentials: HTTP 200",
            "/notifications: HTTP 500 (auth requirement unknown); with credentials: HTTP 200",
            "Mutating routes not probed: POST /schedule, DELETE /schedule/{id}, "
            "POST /override, DELETE /override, POST /rapi, POST /notifications, "
            "POST /notifications/ack, POST /restart",
        ])
        self.assertNotIn(auth[1], "\n".join(lines))

    def test_main_uses_bridge_env_precedence_and_disables_implicit_netrc_auth(self):
        import probe_charger_auth

        file_password = token_hex(16)
        with (
            mock.patch.dict(bridge._FILE_ENV, {
                "CHARGER_HOST": "file-host", "CHARGER_USER": "file-user",
                "CHARGER_PASS": file_password,
            }, clear=True),
            mock.patch.dict(os.environ, {
                "CHARGER_HOST": "env-host", "CHARGER_USER": "env-user",
            }, clear=True),
            mock.patch.object(probe_charger_auth, "make_charger_session") as make_session,
            mock.patch.object(probe_charger_auth, "probe") as run_probe,
        ):
            probe_charger_auth.main([])

        session = make_session.return_value.__enter__.return_value
        self.assertIs(session.trust_env, False)
        _, host, auth = run_probe.call_args.args
        self.assertEqual(host.base, "http://env-host")
        self.assertEqual(auth, ("env-user", file_password))

    def test_reports_the_anonymous_surface_without_configured_credentials(self):
        from probe_charger_auth import probe

        routes = ("/status", "/config", "/schedule", "/schedule/plan", "/claims/target", "/notifications")
        session = FakeSession([FakeResponse(200)] * len(routes))
        lines = []
        probe(ChargerTransport(session), _host(), None, emit=lines.append)

        self.assertEqual(
            [(method, url, kwargs["auth"]) for method, url, kwargs in session.calls],
            [("get", f"http://charger{route}", None) for route in routes],
        )
        self.assertEqual(
            lines[0],
            "/status: HTTP 200 unauthenticated; with credentials: skipped (CHARGER_USER unset)",
        )

    def test_real_env_file_preserves_credentials_for_bridge_and_probe(self):
        import probe_charger_auth

        cases = (
            ("'  literal trailing\"'", '  literal trailing"'),
            (r"escaped\ space\\and\"quote", 'escaped space\\and"quote'),
            ('"dollar\\$ and slash\\q, quote\\"" ', 'dollar$ and slash\\q, quote"'),
            ("'line one\nline two'", "line one\nline two"),
            ("before\\\nafter", "beforeafter"),
        )
        with TemporaryDirectory() as directory:
            path = Path(directory) / "bridge.env"
            for index, (written, expected) in enumerate(cases):
                with self.subTest(case=index):
                    path.write_text(
                        f"CHARGER_HOST=charger.local\nCHARGER_USER=web-user\n"
                        f"CHARGER_PASS={written}\nSTATUS_INTERVAL=10\n",
                        encoding="utf-8",
                    )
                    with (
                        mock.patch.object(bridge, "_FILE_ENV", bridge.load_env_file(path)),
                        mock.patch.dict(os.environ, {}, clear=True),
                        mock.patch.object(bridge, "init_firestore"),
                        mock.patch.object(bridge, "run") as run_bridge,
                        mock.patch.object(bridge, "log"),
                        mock.patch.object(bridge, "make_charger_session"),
                        mock.patch.object(probe_charger_auth, "make_charger_session"),
                        mock.patch.object(probe_charger_auth, "probe") as run_probe,
                    ):
                        bridge.main()
                        probe_charger_auth.main([])
                    for args in (run_bridge.call_args.args, run_probe.call_args.args):
                        self.assertEqual(args[1].host, "charger.local")
                        self.assertEqual(args[2], ("web-user", expected))

    def test_main_runs_without_a_configured_user(self):
        import probe_charger_auth

        with (
            mock.patch.dict(bridge._FILE_ENV, {"CHARGER_HOST": "file-host"}, clear=True),
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(probe_charger_auth, "make_charger_session") as make_session,
            mock.patch.object(probe_charger_auth, "probe") as run_probe,
        ):
            probe_charger_auth.main([])

        self.assertIs(make_session.return_value.__enter__.return_value.trust_env, False)
        _, host, auth = run_probe.call_args.args
        self.assertEqual(host.base, "http://file-host")
        self.assertIsNone(auth)
