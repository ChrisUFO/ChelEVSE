"""Pin the one-shot auth probe to GET-only, redacted route evidence."""

import importlib.util
import io
import os
import sys
import unittest
from base64 import b64decode
from contextlib import redirect_stdout
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from unittest import mock

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bridge
from charger_host import make_charger_session
from fakes import FakeResponse, FakeSession, _host
from transport import ChargerTransport


SYSTEMD_ENV_CASES = (
    ("STATUS_INTERVAL", '"20', "20"),
    ("CHARGER_PASS", '"abc', "abc"),
    ("CHARGER_PASS", "'first'\"second\"", "firstsecond"),
    ("CHARGER_PASS", '"abc"  # note', "abc# note"),
    ("CHARGER_PASS", '"first" tail"literal"', 'firsttail"literal"'),
    ("CHARGER_PASS", "value  \\", "value  "),
    ("CHARGER_PASS", "'first\n# not a comment\\\nlast'", "first\n# not a comment\\\nlast"),
)

COMMENT_PROBLEM = (
    "private/bridge.env:3: comment ends with a backslash; "
    "systemd versions disagree — remove the backslash"
)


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

        wire_auth = tuple(value.encode("utf-8") for value in auth)
        self.assertEqual(
            [(method, url, kwargs["auth"]) for method, url, kwargs in session.calls],
            [("get", f"http://charger{route}", credentials) for route in routes for credentials in (None, wire_auth)],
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

    def test_non_ascii_basic_credentials_reach_requests_as_utf8(self):
        from probe_charger_auth import GET_ROUTES, probe

        auth = ("usér", f"{token_hex(8)}éλ")
        expected = ":".join(auth).encode("utf-8")
        lines = []

        def send(request, **kwargs):
            self.assertEqual(request.method, "GET")
            header = request.headers.get("Authorization")
            response = requests.Response()
            response.status_code = 401
            if header is not None:
                scheme, encoded = header.split(" ", 1)
                self.assertEqual(scheme, "Basic")
                self.assertTrue(b64decode(encoded, validate=True) == expected)
                response.status_code = 200
            return response

        with make_charger_session() as session, mock.patch.object(session, "send", side_effect=send) as wire:
            probe(ChargerTransport(session), _host(), auth, emit=lines.append)
        self.assertEqual(wire.call_count, len(GET_ROUTES) * 2)
        self.assertEqual(lines[:-1], [
            f"{route}: HTTP 401 (auth required); with credentials: HTTP 200"
            for route in GET_ROUTES
        ])

    def test_invalid_basic_credentials_are_reported_without_sending_them(self):
        from probe_charger_auth import GET_ROUTES, probe

        for auth in (("bad:user", token_hex(8)), ("user", f"{token_hex(8)}\udcff")):
            lines = []
            session = FakeSession([FakeResponse(401)] * len(GET_ROUTES))
            probe(ChargerTransport(session), _host(), auth, emit=lines.append)
            self.assertEqual(len(session.calls), len(GET_ROUTES))
            self.assertEqual(lines[:-1], [
                f"{route}: HTTP 401 (auth required); with credentials: InvalidChargerCredentials"
                for route in GET_ROUTES
            ])

    def test_main_uses_bridge_env_precedence_and_direct_session(self):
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
            mock.patch.object(probe_charger_auth, "ENV_FILE_PROBLEM", None),
            mock.patch.object(probe_charger_auth, "probe") as run_probe,
        ):
            probe_charger_auth.main([])

        transport, host, auth = run_probe.call_args.args
        self.assertIs(transport._session.trust_env, False)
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
            ('"one\r\ntwo"', "one\r\ntwo"),
            ('before\\\n"literal"', 'before"literal"'),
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
                    values, problem = bridge.load_env_file(path)
                    with (
                        mock.patch.object(bridge, "_FILE_ENV", values),
                        mock.patch.object(probe_charger_auth, "ENV_FILE_PROBLEM", problem),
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

    def import_with_env(self, entries, *, probe=False, newline="\n"):
        def load(name, root):
            source = Path(bridge.__file__).with_name(f"{name}.py")
            spec = importlib.util.spec_from_file_location(name, source)
            module = importlib.util.module_from_spec(spec)
            # Resolve bridge.env against the temporary checkout at import time.
            module.__file__ = str(root / "pi" / source.name)
            sys.modules[name] = module
            spec.loader.exec_module(module)
            return module

        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "private").mkdir()
            text = newline.join(("CHARGER_HOST=charger.local", "CHARGER_USER=web-user", entries))
            (root / "private" / "bridge.env").write_bytes(text.encode("utf-8"))
            logs = io.StringIO()
            with mock.patch.dict(sys.modules), redirect_stdout(logs):
                loaded_bridge = load("bridge", root)
                entrypoint = load("probe_charger_auth", root) if probe else loaded_bridge
        return entrypoint, logs.getvalue()

    def test_bridge_import_matches_systemd_values_without_logging_them(self):
        for index, (key, value, expected) in enumerate(SYSTEMD_ENV_CASES):
            with self.subTest(case=index), mock.patch.dict(os.environ, {}, clear=True):
                loaded, logs = self.import_with_env(f"{key}={value}")
                self.assertEqual(logs, "")
                self.assertEqual(loaded.cfg(key), expected)
                self.assertEqual(loaded.cfg("CHARGER_HOST"), "charger.local")

    def test_bridge_import_continues_comments_with_one_redacted_warning(self):
        secret = token_hex(16)
        for marker in ("#", ";"):
            for newline in ("\n", "\r", "\r\n"):
                with self.subTest(marker=marker, newline=newline), mock.patch.dict(os.environ, {}, clear=True):
                    loaded, logs = self.import_with_env(
                        newline.join((
                            f"  {marker} note\\",
                            f"CHARGER_PASS={secret}",
                            f"{marker} another note\\",
                            "STATUS_INTERVAL=999\\",
                            "CONFIG_INTERVAL=888",
                            "STATUS_INTERVAL=20",
                        )),
                        newline=newline,
                    )
                    self.assertEqual(loaded.cfg("CHARGER_HOST"), "charger.local")
                    self.assertEqual(loaded.cfg("CHARGER_USER"), "web-user")
                    self.assertIsNone(loaded.cfg("CHARGER_PASS"))
                    self.assertIsNone(loaded.cfg("CONFIG_INTERVAL"))
                    self.assertEqual(loaded.cfg("STATUS_INTERVAL"), "20")
                    self.assertEqual(
                        [line.split("  ", 1)[1] for line in logs.splitlines()],
                        [f"warning: {COMMENT_PROBLEM}"],
                    )

    def test_probe_refuses_version_dependent_comment_without_a_request(self):
        secret = token_hex(16)
        loaded, logs = self.import_with_env(f"# note\\\nCHARGER_PASS={secret}", probe=True)
        stderr = io.StringIO()
        with (
            mock.patch.object(loaded, "make_charger_session") as make_session,
            mock.patch("sys.stderr", stderr),
            self.assertRaises(SystemExit) as error,
        ):
            loaded.main([])
        self.assertEqual(error.exception.code, 2)
        self.assertTrue(stderr.getvalue().endswith(f": error: {COMMENT_PROBLEM}\n"))
        self.assertNotIn(secret, logs + stderr.getvalue())
        make_session.assert_not_called()

    def test_probe_import_and_main_match_systemd_values(self):
        for index, (key, value, expected) in enumerate(SYSTEMD_ENV_CASES):
            with self.subTest(case=index), mock.patch.dict(os.environ, {}, clear=True):
                loaded, logs = self.import_with_env(f"{key}={value}", probe=True)
                self.assertEqual(logs, "")
                self.assertEqual(loaded.cfg(key), expected)
                with mock.patch.object(loaded, "probe") as run_probe:
                    loaded.main([])
                _, host, auth = run_probe.call_args.args
                self.assertEqual(host.host, "charger.local")
                self.assertEqual(auth, ("web-user", expected if key == "CHARGER_PASS" else ""))

    def test_main_runs_without_a_configured_user(self):
        import probe_charger_auth

        with (
            mock.patch.dict(bridge._FILE_ENV, {"CHARGER_HOST": "file-host"}, clear=True),
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(probe_charger_auth, "ENV_FILE_PROBLEM", None),
            mock.patch.object(probe_charger_auth, "probe") as run_probe,
        ):
            probe_charger_auth.main([])

        _, host, auth = run_probe.call_args.args
        self.assertEqual(host.base, "http://file-host")
        self.assertIsNone(auth)
