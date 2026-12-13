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

    def test_invalid_redirect_does_not_abort_probe_or_leak_location(self):
        from probe_charger_auth import GET_ROUTES, probe

        secret = token_hex(16)
        def send(request, **kwargs):
            response = requests.Response()
            response.url = request.url
            response.status_code = 200
            response._content = b""
            if request.path_url == "/status":
                response.status_code = 302
                response.headers["Location"] = location
            return response

        for location in (f"http://elsewhere/{secret}é", f"http://[{secret}/status"):
            with self.subTest(location=location), make_charger_session() as session:
                lines = []
                adapter = session.get_adapter("http://charger/")
                with mock.patch.object(adapter, "send", side_effect=send) as wire:
                    probe(ChargerTransport(session), _host(), ("user", "test"), emit=lines.append)
                self.assertEqual(
                    [call.args[0].path_url for call in wire.call_args_list],
                    [route for route in GET_ROUTES for _ in range(2)],
                )
                self.assertEqual(
                    lines[0],
                    "/status: invalid redirect (auth requirement unknown); "
                    "with credentials: invalid redirect (auth requirement unknown)",
                )
                self.assertEqual(lines[-2], "/notifications: HTTP 200 unauthenticated; with credentials: HTTP 200")
                self.assertNotIn(secret, "\n".join(lines))

    def test_unclassifiable_throttle_does_not_abort_probe(self):
        from probe_charger_auth import GET_ROUTES, probe

        secret = token_hex(16)
        throttle = requests.Response()
        throttle.url = "http://charger/status"
        throttle.status_code = 429
        throttle._content = secret.encode()

        def send(request, **kwargs):
            if request.path_url == "/status":
                return throttle
            response = requests.Response()
            response.url = request.url
            response.status_code = 200
            response._content = b""
            return response

        lines = []
        with make_charger_session() as session:
            adapter = session.get_adapter("http://charger/")
            with (
                mock.patch.object(adapter, "send", side_effect=send) as wire,
                mock.patch.object(throttle, "json", side_effect=RecursionError(secret)) as decode,
            ):
                probe(ChargerTransport(session), _host(), ("user", "test"), emit=lines.append)
        self.assertEqual(decode.call_count, 2)
        self.assertEqual(
            [call.args[0].path_url for call in wire.call_args_list],
            [route for route in GET_ROUTES for _ in range(2)],
        )
        self.assertEqual(lines[0], "/status: HTTP 429 (auth requirement unknown); with credentials: HTTP 429")
        self.assertNotIn(secret, "\n".join(lines))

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

    def import_with_env(self, entries, *, newline="\n", prefix=""):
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
            (root / "private" / "bridge.env").write_bytes((prefix + text).encode("utf-8"))
            with mock.patch.dict(sys.modules):
                loaded_bridge = load("bridge", root)
                loaded_probe = load("probe_charger_auth", root)
        return loaded_bridge, loaded_probe

    def test_probe_and_bridge_read_simple_lines(self):
        for entries, expected, newline in (
            ("CHARGER_PASS=unquoted # literal  ", "unquoted # literal", "\n"),
            ("CHARGER_PASS='  single quoted '  ", "  single quoted ", "\n"),
            ('CHARGER_PASS="  double quoted "  ', "  double quoted ", "\r\n"),
            (" \tCHARGER_PASS \t= \t\u00a0\u2007token\u3000\v \t", "\u00a0\u2007token\u3000\v", "\r\n"),
            ("CHARGER_PASS=\n \t\n # CHARGER_PASS=ignored\n;CHARGER_PASS=ignored", "", "\n"),
            ("# a backslash followed by space \\ \nCHARGER_PASS=kept", "kept", "\n"),
            ('OTHER=a=b # literal\nOTHER_QUOTED="  value  "\nCHARGER_PASS=unquoted', "unquoted", "\n"),
        ):
            with self.subTest(entries=entries), mock.patch.dict(os.environ, {}, clear=True):
                direct, loaded = self.import_with_env(entries, newline=newline)
                self.assertIsNone(direct.ENV_FILE_PROBLEM)
                self.assertEqual(direct.cfg("CHARGER_PASS"), expected)
                with mock.patch.object(loaded, "probe") as run_probe:
                    loaded.main([])
                _, host, auth = run_probe.call_args.args
                self.assertEqual(host.host, "charger.local")
                self.assertEqual(auth, ("web-user", expected))

    def test_probe_refuses_bom_before_opening_a_session(self):
        secret = token_hex(16)
        for line, entry in (
            (1, f"\ufeffCHARGER_PASS={secret}"),
            (3, f"\ufeffCHARGER_PASS={secret}"),
            (3, f"CHARGER_PASS={secret}\ufeffvalue"),
        ):
            with self.subTest(line=line), mock.patch.dict(os.environ, {}, clear=True):
                direct, loaded = (
                    self.import_with_env("", prefix=entry + "\n") if line == 1
                    else self.import_with_env(entry)
                )
                problem = f"private/bridge.env:{line}: UTF-8 byte order mark is not supported"
                self.assertEqual(direct.ENV_FILE_PROBLEM, problem)
                self.assertEqual(direct.cfg("CHARGER_USER"), "web-user")
                self.assertIsNone(direct.cfg("CHARGER_PASS"))
                stderr = io.StringIO()
                with (
                    mock.patch.object(loaded, "make_charger_session") as make_session,
                    mock.patch("sys.stderr", stderr),
                    self.assertRaises(SystemExit) as error,
                ):
                    loaded.main([])
                self.assertEqual(error.exception.code, 2)
                self.assertIn(f"error: {problem}\n", stderr.getvalue())
                self.assertNotIn(secret, stderr.getvalue())
                make_session.assert_not_called()

    def test_systemd_environment_disables_the_file_fallback(self):
        with mock.patch.dict(
            os.environ, {"INVOCATION_ID": "service-run", "CHARGER_HOST": "exported.local"}, clear=True,
        ):
            direct, _ = self.import_with_env("CHARGER_PASS=not-exported")
            self.assertIsNone(direct.ENV_FILE_PROBLEM)
            self.assertEqual(direct._FILE_ENV["CHARGER_USER"], "web-user")
            self.assertIsNone(direct.cfg("CHARGER_USER"))
            self.assertEqual(direct.cfg("CHARGER_PASS", "default"), "default")
            self.assertEqual(direct.cfg("CHARGER_HOST"), "exported.local")

    def test_probe_uses_file_credentials_with_inherited_invocation_id(self):
        password = token_hex(16)
        with mock.patch.dict(os.environ, {"INVOCATION_ID": "service-run"}, clear=True):
            _, loaded = self.import_with_env(f"CHARGER_PASS={password}")
            session = FakeSession(
                [FakeResponse(401), FakeResponse(200)] * len(loaded.GET_ROUTES)
            )
            with (
                mock.patch.object(loaded, "make_charger_session") as make_session,
                redirect_stdout(io.StringIO()),
            ):
                make_session.return_value.__enter__.return_value = session
                loaded.main([])
        self.assertEqual(
            [(method, url, kwargs["auth"]) for method, url, kwargs in session.calls],
            [
                ("get", f"http://charger.local{route}", auth)
                for route in loaded.GET_ROUTES
                for auth in (None, (b"web-user", password.encode("utf-8")))
            ],
        )

    def test_probe_refuses_unassigned_unicode_before_opening_a_session(self):
        secret = token_hex(16)
        for char in ("\ufdd0", "\U0010ffff", "\u0378"):
            with self.subTest(char=char), mock.patch.dict(os.environ, {}, clear=True):
                direct, loaded = self.import_with_env(f"CHARGER_PASS={secret}{char}")
                problem = "private/bridge.env:3: unassigned Unicode code point is not supported"
                self.assertEqual(direct.ENV_FILE_PROBLEM, problem)
                self.assertIsNone(direct.cfg("CHARGER_PASS"))
                stderr = io.StringIO()
                with (
                    mock.patch.object(loaded, "make_charger_session") as make_session,
                    mock.patch("sys.stderr", stderr),
                    self.assertRaises(SystemExit) as error,
                ):
                    loaded.main([])
                self.assertEqual(error.exception.code, 2)
                self.assertIn(f"error: {problem}\n", stderr.getvalue())
                self.assertNotIn(secret, stderr.getvalue())
                make_session.assert_not_called()

    def test_probe_refuses_bare_cr_in_credential_assignment(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            direct, loaded = self.import_with_env(
                "CHARGER_PASS=before\nCHARGER_PASS=alpha\rCHARGER_PASS=beta\nSTATUS_INTERVAL=20"
            )
            problem = "private/bridge.env:4: bare carriage return is not supported"
            self.assertEqual(direct.ENV_FILE_PROBLEM, problem)
            self.assertEqual(direct.cfg("CHARGER_PASS"), "before")
            self.assertEqual(direct.cfg("STATUS_INTERVAL"), "20")
            stderr = io.StringIO()
            with (
                mock.patch.object(loaded, "make_charger_session") as make_session,
                mock.patch("sys.stderr", stderr),
                self.assertRaises(SystemExit) as error,
            ):
                loaded.main([])
            self.assertEqual(error.exception.code, 2)
            self.assertIn(f"error: {problem}\n", stderr.getvalue())
            self.assertNotIn("alpha", stderr.getvalue())
            self.assertNotIn("beta", stderr.getvalue())
            make_session.assert_not_called()

    def test_probe_refuses_unsupported_values_that_direct_run_warns_about(self):
        secret = token_hex(16)
        for value in (f"{secret}\\", f"'{secret}", f'"{secret}" trailing'):
            with self.subTest(form=value.replace(secret, "<redacted>")), mock.patch.dict(os.environ, {}, clear=True):
                direct, loaded = self.import_with_env(f"CHARGER_PASS={value}\nCHARGER_USER='also open")
                problem = direct.ENV_FILE_PROBLEM
                self.assertEqual(problem, "private/bridge.env:3: expected a simple one-line value without escapes")
                self.assertEqual(direct.cfg("CHARGER_PASS"), value.strip("'\""))
                stderr = io.StringIO()
                with (
                    mock.patch.object(loaded, "make_charger_session") as make_session,
                    mock.patch("sys.stderr", stderr),
                    self.assertRaises(SystemExit) as error,
                ):
                    loaded.main([])
                self.assertEqual(error.exception.code, 2)
                self.assertIn(f"error: {problem}\n", stderr.getvalue())
                self.assertNotIn(secret, stderr.getvalue())
                make_session.assert_not_called()
                logs = io.StringIO()
                with (
                    redirect_stdout(logs),
                    mock.patch.object(direct, "init_firestore", side_effect=RuntimeError("stop before polling")),
                    self.assertRaises(SystemExit),
                ):
                    direct.main()
                self.assertEqual(logs.getvalue().split("  ", 1)[1], f"warning: {problem}\n")

    def test_probe_refuses_unsupported_lines_even_for_unrelated_settings(self):
        secret = token_hex(16)
        for line in (
            "OTHER=a\\", r"OTHER=a\b", "OTHER='unclosed", 'OTHER="value" trailing',
            "bad-key=value", "not an assignment",
        ):
            with self.subTest(line=line), mock.patch.dict(os.environ, {}, clear=True):
                direct, loaded = self.import_with_env(f"CHARGER_PASS=before\n{line}\nCHARGER_PASS={secret}")
                self.assertTrue(direct.ENV_FILE_PROBLEM.startswith("private/bridge.env:4: "))
                self.assertEqual(direct.cfg("CHARGER_PASS"), secret)
                stderr = io.StringIO()
                with (
                    mock.patch.object(loaded, "make_charger_session") as make_session,
                    mock.patch("sys.stderr", stderr),
                    self.assertRaises(SystemExit) as error,
                ):
                    loaded.main([])
                self.assertEqual(error.exception.code, 2)
                self.assertIn(f"error: {direct.ENV_FILE_PROBLEM}\n", stderr.getvalue())
                self.assertNotIn(secret, stderr.getvalue())
                self.assertNotIn(line, stderr.getvalue())
                make_session.assert_not_called()

    def test_probe_refuses_backslash_ending_comments_and_only_lf_continues(self):
        old, swallowed, note = (token_hex(16) for _ in range(3))
        for newline in ("\n", "\r\n"):
            for marker in ("#", ";"):
                with self.subTest(newline=newline, marker=marker), mock.patch.dict(os.environ, {}, clear=True):
                    direct, loaded = self.import_with_env(
                        newline.join((
                            f"CHARGER_PASS={old}", f" \t{marker} {note} \\",
                            f"CHARGER_PASS={swallowed}", "STATUS_INTERVAL=20",
                        )),
                        newline=newline,
                    )
                    problem = "private/bridge.env:4: a comment ending in a backslash is not supported"
                    self.assertEqual(direct.ENV_FILE_PROBLEM, problem)
                    self.assertEqual(direct.cfg("CHARGER_PASS"), old if newline == "\n" else swallowed)
                    self.assertEqual(direct.cfg("CHARGER_USER"), "web-user")
                    self.assertEqual(direct.cfg("STATUS_INTERVAL"), "20")
                    stderr = io.StringIO()
                    with (
                        mock.patch.object(loaded, "make_charger_session") as make_session,
                        mock.patch("sys.stderr", stderr),
                        self.assertRaises(SystemExit) as error,
                    ):
                        loaded.main([])
                    self.assertEqual(error.exception.code, 2)
                    self.assertIn(f"error: {problem}\n", stderr.getvalue())
                    make_session.assert_not_called()
                    with (
                        mock.patch.object(direct, "log") as log,
                        mock.patch.object(direct, "init_firestore", side_effect=RuntimeError("stop before polling")),
                        self.assertRaises(SystemExit),
                    ):
                        direct.main()
                    log.assert_called_once_with(f"warning: {problem}")
                    for secret in (old, swallowed, note):
                        self.assertNotIn(secret, stderr.getvalue())

    def test_probe_refuses_nul_even_on_an_unrelated_line_or_comment(self):
        secret = token_hex(16)
        for prefix in ("OTHER=", "# comment: "):
            with self.subTest(prefix=prefix), mock.patch.dict(os.environ, {}, clear=True):
                direct, loaded = self.import_with_env(f"{prefix}{secret}\0value\nCHARGER_PASS=test")
                problem = "private/bridge.env:3: NUL byte is not supported"
                self.assertEqual(direct.ENV_FILE_PROBLEM, problem)
                self.assertIsNone(direct.cfg("OTHER"))
                self.assertEqual(direct.cfg("CHARGER_PASS"), "test")
                stderr = io.StringIO()
                with (
                    mock.patch.object(loaded, "make_charger_session") as make_session,
                    mock.patch("sys.stderr", stderr),
                    self.assertRaises(SystemExit) as error,
                ):
                    loaded.main([])
                self.assertEqual(error.exception.code, 2)
                self.assertIn(f"error: {problem}\n", stderr.getvalue())
                self.assertNotIn(secret, stderr.getvalue())
                make_session.assert_not_called()
                logs = io.StringIO()
                with (
                    redirect_stdout(logs),
                    mock.patch.object(direct, "init_firestore", side_effect=RuntimeError("stop before polling")) as init_firestore,
                    self.assertRaises(SystemExit),
                ):
                    direct.main()
                init_firestore.assert_called_once()
                self.assertEqual(logs.getvalue().split("  ", 1)[1], f"warning: {problem}\n")

    def test_main_rejects_legacy_numeric_host_even_without_auth(self):
        import probe_charger_auth

        with (
            mock.patch.dict(bridge._FILE_ENV, {"CHARGER_HOST": "192.168.145"}, clear=True),
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(probe_charger_auth, "ENV_FILE_PROBLEM", None),
            mock.patch.object(probe_charger_auth, "make_charger_session") as make_session,
            mock.patch("sys.stderr", io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            probe_charger_auth.main([])
        make_session.assert_not_called()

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
