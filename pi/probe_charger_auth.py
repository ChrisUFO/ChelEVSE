"""Compare the gateway's GET routes with and without web-admin HTTP Basic auth.

Without ``CHARGER_USER`` the anonymous leg alone is reported (which routes answer
200 unauthenticated), so the currently-open surface can be recorded before a
password is configured.
"""

import argparse

import requests

from bridge import ENV_FILE_PROBLEM, cfg
from charger_host import (
    DEFAULT_CHARGER_HOST,
    HTTP_TIMEOUT,
    ChargerHost,
    make_charger_session,
)
from transport import ChargerTransport, _http_reason, auth_rejection


GET_ROUTES = (
    "/status", "/config", "/schedule", "/schedule/plan", "/claims/target", "/notifications",
)
MUTATING_ROUTES = (
    "POST /schedule", "DELETE /schedule/{id}", "POST /override", "DELETE /override",
    "POST /rapi", "POST /notifications", "POST /notifications/ack", "POST /restart",
)


def probe(transport, host, auth, *, emit=print):
    def check(url, credentials):
        try:
            response = transport.get(
                url, auth=credentials, timeout=HTTP_TIMEOUT, allow_redirects=False,
                headers={"Cookie": ""},  # Neither leg should reuse a session login.
            )
        except requests.RequestException as exc:
            return type(exc).__name__, " (auth requirement unknown)"
        except ValueError:  # Requests can parse Location even with redirects disabled.
            return "invalid redirect (auth requirement unknown)", ""
        if 200 <= response.status_code < 300:
            requirement = " unauthenticated"
        else:
            try:
                rejected = auth_rejection(response)
            except RecursionError:  # An excessively nested 429 body is not evidence.
                rejected = False
            requirement = " (auth required)" if rejected else " (auth requirement unknown)"
        return _http_reason(response, include_body=False), requirement

    for route in GET_ROUTES:
        url = f"{host.base}{route}"
        anonymous, requirement = check(url, None)
        if auth is None:
            authenticated = "skipped (CHARGER_USER unset)"
        else:
            authenticated, _ = check(url, auth)
        emit(f"{route}: {anonymous}{requirement}; with credentials: {authenticated}")
    emit(f"Mutating routes not probed: {', '.join(MUTATING_ROUTES)}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    if ENV_FILE_PROBLEM:
        parser.error(ENV_FILE_PROBLEM)
    user = cfg("CHARGER_USER")
    auth = None if user is None else (user, cfg("CHARGER_PASS", ""))
    try:
        host = ChargerHost(
            cfg("CHARGER_HOST", DEFAULT_CHARGER_HOST if auth is None else None), strict=True
        )
    except ValueError:
        parser.error("CHARGER_HOST must be a bare hostname or IPv4 address")
    with make_charger_session() as session:
        probe(ChargerTransport(session), host, auth)


if __name__ == "__main__":
    main()
