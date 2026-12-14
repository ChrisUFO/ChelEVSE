#!/usr/bin/env python3
"""ChelEVSE bridge agent: OpenEVSE charger <-> Firebase Firestore.

Failure-isolated loops (daemon threads; the service never crash-loops):
  status from MQTT snapshots plus periodic GET /status (or HTTP polling
    alone) -> publish through the status/current write policy
  config every CONFIG_INTERVAL: GET /config -> replace status/config
  schedule every SCHEDULE_INTERVAL: schedule/current -> firmware scheduler,
    GET /schedule/plan -> the active window published on change (issue #95)
  notifications every NOTIFICATIONS_INTERVAL: GET /notifications -> the live
    advisory ring projected into status/notifications, written on change only
    (issue #158; see health.py)
  claims on changed facts or outage/recovery edges (debounced), plus a safety
    poll: GET /claims/target -> the one authoritative
    "why isn't it charging?" projected into status/claims, written on change
    only (issue #159; see claims.py)
  commands every COMMAND_INTERVAL: pending commands/ docs -> charger HTTP API
  settings every SETTINGS_INTERVAL: apply settings/current.charger_host live
    without Basic auth; otherwise keep the locally configured CHARGER_HOST
  day reconciliation every RECONCILE_INTERVAL: history/<day> vs the charger's
    own total_day meter, and once per local day the month's documents vs
    total_month -- read-only, journal-only, zero writes (issue #161)
With MQTT_ENABLED=true the status topics arrive on the MQTT source and /status
becomes reconciliation only (MQTT_RECONCILE_SEC); /config runs on a
config_version change. Everything still flows through one apply_status path.
Config: env vars with fallback to <repo root>/private/bridge.env.
"""

import json
import math
import os
import queue
import re
import signal
import sys
import threading
import time
import unicodedata
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
import firebase_admin
from firebase_admin import credentials, exceptions, firestore, messaging

from mqtt_source import MqttSource

# --- Extracted-module facade --------------------------------------------------
# Behavior-preserving re-exports: everything referenced as ``bridge.X`` (tests,
# acl.py, the loops below) keeps resolving here as the god file is decomposed.
# The extracted modules never import bridge at load time; their call-time seams
# resolve through this module, so mock patches on bridge keep working.
from write_counter import (  # noqa: E402
    WRITE_BUDGET_WARNING_AT,
    WRITE_KINDS,
    WRITE_SUMMARY_INTERVAL,
    WRITE_WINDOW_SEC,
    WriteCounter,
    quota_exceeded,
)
from history_accumulator import HistoryAccumulator  # noqa: E402
from day_close import DayClosePublisher  # noqa: E402
from write_policy import (  # noqa: E402
    WritePolicy,
    WritePolicyConfig,
)
from notify import Notifier, notify  # noqa: E402
from charger_host import (  # noqa: E402
    DEFAULT_CHARGER_HOST,
    HTTP_TIMEOUT,
    ChargerHost,
    _bootstrap_host,
    _normalize_charger_host,
    _read_charger_host,
    make_charger_session,
    seed_host,
)
from env_config import (  # noqa: E402
    MQTT_RECONCILE_SEC,
    HistoryConfig,
    MqttConfig,
    ReconcileConfig,
    WatchdogConfig,
    history_config_or_exit,
    mqtt_config,
    mqtt_config_or_exit,
    reconcile_config_or_exit,
    watchdog_config,
    watchdog_config_or_exit,
    write_policy_config_or_exit,
)
from parsing import (  # noqa: E402
    CommandError,
    _InvalidStatusResponse,
    _interval_step_allowance,
    _is_number,
    parse_fault_counters,
    parse_notifications,
    parse_snapshot,
    parse_status,
)
from health import (  # noqa: E402
    CONTENT_FIELDS,
    LiveObservations,
    alert_plan,
    comparable,
    project,
)
from claims import (  # noqa: E402
    ClaimsObservations,
    normalize_target,
    project as claims_project,
)
from claims import comparable as claims_comparable  # noqa: E402
from claims import CONTENT_FIELDS as CLAIMS_CONTENT_FIELDS  # noqa: E402
from schedule import (  # noqa: E402
    _normalize_rule,
    _rule_segments,
    _schedule_plan,
    normalize_schedule,
    schedule_events,
    schedule_hash,
    schedule_state,
    sync_schedule,
)
from transport import (  # noqa: E402
    ChargerTransport,
    InvalidChargerCredentials,
    MAX_AMPS,
    MIN_AMPS,
    _apply_override_mqtt,
    _http_reason,
    _override_confirms,
    _require_ok,
    apply_command,
    auth_rejection,
    enforce_current_policy,
    mqtt_command_ready,
    validate_current_request,
)
from status_tracker import (  # noqa: E402
    MAX_SESSION_INTERVALS,
    StatusTracker,
    _merge_intervals,
    _merge_session,
)
from reconcile import (  # noqa: E402
    ChargerDayCounter,
    DayReconciler,
    DayVerdict,
    MonthReconciler,
    covered_window_sec,
)
from archive_reconcile import (  # noqa: E402
    ArchiveReconciler,
    SessionBasisTracker,
)
from status_sink import (  # noqa: E402
    MQTT_PENDING_QUEUE,
    StatusSink,
    dequeue_latest,
    enqueue_latest,
    mqtt_health_fields,
    write_transport_health,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
# First-iteration offsets so /status, /config and /schedule/plan do not fire
# together against the gateway.
CONFIG_INITIAL_DELAY = 3
SCHEDULE_INITIAL_DELAY = 7
# The health poll starts after the first config sync and a status observation, so
# its first projection carries known gates where the charger allows them instead
# of a transient "gates closed" document that would be rewritten seconds later.
NOTIFICATIONS_INITIAL_DELAY = 15
# The claims loop wakes for changed claims facts or outage/recovery edges
# and debounces those wakes -- a trigger inside the
# window is deferred to its close, not dropped -- so a flapping state cannot
# turn it into a hot loop against the gateway.
CLAIMS_DEBOUNCE_SEC = 5.0
# Safety cadence only: with no trigger ever firing (a wiring bug, or a status
# loop that never applies), the claims document still refreshes this often.
CLAIMS_INTERVAL_SEC = 300.0
CLAIMS_TICK_SEC = 1.0
CLAIMS_INITIAL_DELAY = 11
# Retry a failed /config sync with this bounded backoff while MQTT is healthy
# (the periodic poll is skipped then, so a failure would otherwise strand the
# config until the charger's next setting change).
CONFIG_RETRY_MIN_SEC = 5
CONFIG_RETRY_MAX_SEC = 60
# The day reconciler (#161) starts after the status loop has had a chance to
# apply its first observations (the charger-side sample needs one applied
# /status reply); from then on one evaluation is one history/<day> read plus
# at most one journal line -- never a write.
RECONCILE_INITIAL_DELAY = 30
# Bounded join on shutdown: a tick mid-read when the stop event lands must not
# straddle the history drain that follows, which takes the same sink lock.
RECONCILE_JOIN_SEC = 5.0
# Default freshness follows the shipped MQTT feed; run() resolves it
# from the configured MQTT or HTTP cadence.
RECONCILE_SAMPLE_MAX_AGE_SEC = covered_window_sec(MQTT_RECONCILE_SEC)
# How often the status/config loops re-check the MQTT connection. The MQTT
# client itself reconnects in its own network loop; this only bounds how long a
# fallback or a config-version reaction can take.
MQTT_TICK_SEC = 1.0
# Consecutive failed reconciles, with no MQTT snapshot in between, before a
# silent charger is treated as an outage. An idle charger publishes nothing for
# minutes, so one failed HTTP poll next to that silence proves nothing; the
# broker-side LWT is #45.
MQTT_OUTAGE_FAILURES = 2
# A granted subscription that never delivers a ``config_version`` still leaves
# ``status/config`` stale: sync once over HTTP straight away, then keep this
# slow safety resync until a version is observed.
CONFIG_SAFETY_RESYNC_SEC = 600
# A pending command older than this is failed without touching the charger.
COMMAND_MAX_AGE = 600
# How long an MQTT-published override command waits for the firmware's retained
# <base>/override document (or the status field) to confirm it.
COMMAND_CONFIRM_SEC = 5
# Pending commands handled per poll.
COMMAND_BATCH = 10
# Settled-but-unwritten command ids remembered per process (acked or failed), so
# a failed status write is retried instead of re-applying the command.
COMMAND_ACK_MEMORY = 256
# --- Watchdog (issue #39) ---------------------------------------------------
# A restart of the ESP32 gateway or the EVSE controller is bounded: at most this
# many attempts per trailing hour and at least a cooldown after each one, so a
# charger that stays unreachable (or is simply powered off) is never looped on.
WATCHDOG_WINDOW = 3600
STATUS_RETRY_SEC = 2
WATCHDOG_ALERT_DISABLED = "Charger status checks failing — automatic restart disabled"
WATCHDOG_ALERT_HTTP_ONLY = "Charger unreachable over HTTP — no automatic MQTT restart"
WATCHDOG_ALERT_MQTT_FRESH = "Charger status checks failing — MQTT is still reporting"
WATCHDOG_ALERT_RESTART = "Charger gateway unresponsive — restart attempted"
WATCHDOG_ALERT_RESTART_EVSE = "Charger controller unresponsive — restart attempted"
WATCHDOG_ALERT_RECOVERED = "Charger recovered"
WATCHDOG_ALERT_FAILED = "Recovery failed — power cycle may be required"
_WATCHDOG_AUTH_FAULTS = {
    "rejected": (
        "status authentication rejected",
        "Charger authentication rejected — check the web-admin credentials",
    ),
    "invalid": (
        "configured charger credentials cannot be used for Basic auth",
        "Charger credentials are unusable — check CHARGER_USER and CHARGER_PASS",
    ),
}
WATCHDOG_ALERT_BLOCKED_CHARGING = (
    "Charger unresponsive — restart blocked while charging "
    "(set WATCHDOG_RESTART_WHILE_CHARGING=true to allow)"
)
WATCHDOG_ALERT_BLOCKED_CAP = (
    "Charger unresponsive — restart blocked (hourly restart cap reached)"
)
WATCHDOG_ALERT_BLOCKED_COOLDOWN = (
    "Charger unresponsive — restart blocked (waiting out the cooldown)"
)
WATCHDOG_RESTART_ACTIONS = frozenset({"restart_gateway", "restart_evse"})
# /config fields that must never be replicated into the cloud-readable doc.
SECRET_CONFIG_KEYS = frozenset(
    {
        "ap_pass",
        "emoncms_apikey",
        "mqtt_pass",
        "ocpp_authkey",
        "pass",
        "tesla_access_token",
        "tesla_refresh_token",
        "www_password",
    }
)
REDACTED = "***"

_stop = threading.Event()
_stop_requested_at = None


def log(message):
    """One timestamped line to stdout; journald captures it."""
    print(
        f"{datetime.now(timezone.utc).isoformat(timespec='seconds')}  {message}",
        flush=True,
    )


def _utcnow():
    """Current aware UTC time; one seam for tests."""
    return datetime.now(timezone.utc)


def _localnow():
    """Current aware local time; the seam the day/hour attribution reads.

    Pi-local wall clock is authoritative for ``history/<date>``: one read per
    tick keeps the document id and its hour bucket on the same instant.
    """
    return datetime.now().astimezone()


def load_env_file(path):
    """Return fallback values and a redacted probe error, if any."""
    values = {}
    problem = None
    label = os.path.relpath(path, REPO_ROOT)
    try:
        with path.open(encoding="utf-8", newline="\n") as stream:
            lines = stream.readlines()
    except FileNotFoundError:
        return values, None
    except (OSError, UnicodeError):
        return values, f"{label}: cannot read as a UTF-8 env file"
    whitespace = " \t"
    continued_comment = False
    for number, line in enumerate(lines, 1):
        crlf = line.endswith("\r\n")
        line = line[:-2] if crlf else line.removesuffix("\n")
        content = line.lstrip(whitespace)
        is_comment = continued_comment or content.startswith(("#", ";"))
        escaped_comment = is_comment and line.endswith("\\")
        # With CRLF, systemd escapes the CR, leaving LF to end the comment.
        continued_comment = escaped_comment and not crlf
        if "\r" in line:
            if problem is None:
                problem = f"{label}:{number}: bare carriage return is not supported"
            continued_comment = False
            continue
        if "\0" in line:
            if problem is None:
                problem = f"{label}:{number}: NUL byte is not supported"
            continue
        if "\ufeff" in line:
            if problem is None:
                problem = f"{label}:{number}: UTF-8 byte order mark is not supported"
            continue
        if any(unicodedata.category(char) == "Cn" for char in line):
            if problem is None:
                problem = f"{label}:{number}: unassigned Unicode code point is not supported"
            continue
        if is_comment:
            if escaped_comment and problem is None:
                problem = f"{label}:{number}: a comment ending in a backslash is not supported"
            continue
        if not content:
            continue
        key, sep, value = content.partition("=")
        key = key.strip(whitespace)
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key):
            if problem is None:
                problem = f"{label}:{number}: expected a simple KEY=VALUE assignment"
            continue
        value = value.strip(whitespace)
        quoted = value.startswith(("'", '"'))
        if "\\" in value or (quoted and value.find(value[0], 1) != len(value) - 1):
            if problem is None:
                problem = f"{label}:{number}: expected a simple one-line value without escapes"
            values[key] = value.strip("'\"")
        else:
            values[key] = value[1:-1] if quoted else value
    return values, problem


_FILE_ENV, ENV_FILE_PROBLEM = load_env_file(REPO_ROOT / "private" / "bridge.env")


def cfg(name, default=None):
    """Use the process environment alone under systemd; fall back on direct runs."""
    if "INVOCATION_ID" in os.environ:
        return os.environ.get(name, default)
    return os.environ.get(name, _FILE_ENV.get(name, default))


def service_account_file():
    """Resolved path to the Firebase service-account key, or None if unset."""
    key_path = cfg("FIREBASE_SERVICE_ACCOUNT")
    if not key_path:
        return None
    key_file = Path(key_path)
    if not key_file.is_absolute():
        key_file = REPO_ROOT / key_file
    return key_file


def init_firestore():
    """Initialize the Admin SDK (idempotent) and return a Firestore client."""
    key_file = service_account_file()
    if key_file is None:
        raise RuntimeError(
            "FIREBASE_SERVICE_ACCOUNT not set — see private.example/README.md"
        )
    if not key_file.is_file():
        raise RuntimeError(f"service-account key not found: {key_file}")
    try:
        firebase_admin.get_app()
    except ValueError:
        firebase_admin.initialize_app(credentials.Certificate(str(key_file)))
    return firestore.client()


FIRESTORE_INT_MIN = -(2**63)
FIRESTORE_INT_MAX = 2**63 - 1


def firestore_safe(value):
    """Coerce JSON values Firestore cannot store: uint64 sentinels, NaN, inf.

    The charger reports absent numeric settings as 18446744073709551615
    (2**64 - 1), outside Firestore's signed 64-bit integer range.
    """
    if isinstance(value, dict):
        return {key: firestore_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [firestore_safe(item) for item in value]
    if isinstance(value, bool):  # bool subclasses int; keep it a bool
        return value
    if isinstance(value, int):
        if FIRESTORE_INT_MIN <= value <= FIRESTORE_INT_MAX:
            return value
        return float(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def redact_config(data):
    """Copy /config, replacing credential values with a sentinel.

    status/config is readable by every allowlisted account, so charger and
    integration secrets must never leave the LAN. Non-secret fields stay raw.
    """
    return {
        key: REDACTED if key in SECRET_CONFIG_KEYS else value
        for key, value in data.items()
    }


def settings_loop(db, host, bootstrap, interval, initial_delay=0):
    """Apply ``settings/current.charger_host`` to the running bridge.

    With auth configured, app overrides are ignored and conflicts are logged.
    Otherwise an address saved in the app reaches every consumer within one
    interval with no restart and the same PID. Each tick:

    - a valid, changed value is adopted and logged as an old -> new transition;
    - an absent or cleared key reverts to the env bootstrap (same log, named
      ``environment``), so clearing the field in the app is the way back;
    - a malformed value is rejected with a log line and the current host is
      kept: a console-written scheme or port must not build a broken URL;
    - a read failure is logged and the current host is kept.

    Nothing reverts because the charger stopped answering: a saved value is
    honoured until the owner changes it.
    """
    fallback = _bootstrap_host(bootstrap)
    if initial_delay:
        _stop.wait(initial_delay)
    while not _stop.is_set():
        try:
            raw = _read_charger_host(db)
        except Exception as exc:
            log(
                f"charger host: settings read failed "
                f"({exc.__class__.__name__}: {exc}); keeping {host.base}"
            )
        else:
            if not host.ignore_app_override(raw):
                cleared = raw is None or (isinstance(raw, str) and not raw.strip())
                target = fallback if cleared else _normalize_charger_host(raw)
                if target is None:
                    log(f"charger host rejected: {raw} (keeping {host.base})")
                elif target != host.host:
                    previous = host.base
                    host.set(target)
                    source = "environment" if cleared else "app settings"
                    log(f"charger host: {previous} -> {host.base} ({source})")
        _stop.wait(interval)


def mqtt_status_loop(sink, snapshots, claims=None):
    """Apply debounced MQTT status and liveness as they arrive.

    Runs on its own thread so a Firestore write never blocks paho's network
    loop. Every snapshot is parsed here with the same ``parse_status`` the HTTP
    poll uses, so units and derived fields match the HTTP path and only curated
    fields reach the document. A snapshot counts as a complete observation only
    once the source held a ``/status`` seed **when it was flushed** and it
    carries a numeric state; before that it is a field update only, and a seed
    that lands afterwards does not promote it. A snapshot no newer than the last
    applied reconcile is dropped: that reply already carries a later view of the
    charger. Writes are the write policy's decision (issue #93): the apply
    publishes only when a first snapshot, a discrete trigger past its rate
    limit, or a forced write is due, and the status loop's scheduler tick
    resolves the rest.

    ``claims`` (optional) is the run's claims holder: an applied snapshot that
    changes a claims fact wakes the claims loop immediately
    (#159) -- the HTTP reconcile is too slow to answer "why did it
    stop?" -- while unchanged telemetry never does. The retained claim-family
    documents this loop's source ingests are evidence and never wake it.
    """
    while not _stop.is_set():
        try:
            record = dequeue_latest(snapshots, MQTT_TICK_SEC)
        except queue.Empty:
            continue
        try:
            fields = parse_snapshot(record.fields) if record.status_fresh else {}
            complete = bool(record.complete) and _is_number(fields.get("state"))
            applied = sink.apply_status(
                fields,
                "mqtt",
                complete=complete,
                arrival=record.arrival,
                counter_fresh=record.counter_fresh,
                status_fresh=record.status_fresh,
                observed_at=record.observed_at,
                acquired_wall=record.acquired_wall,
                acquired_boot=record.acquired_boot,
                counter_arrival=record.counter_arrival,
                total_fresh=record.total_fresh,
                meter_record=record.meter_record,
                confirm_edges=True,
                vehicle_fresh=record.vehicle_fresh,
            )
            if not applied and record.status_fresh:
                log("mqtt snapshot dropped (a reconcile applied a newer view)")
            elif applied and claims is not None and claims.note_status(fields):
                claims.wake()
        except Exception as exc:
            log(f"mqtt status apply failed ({exc.__class__.__name__}: {exc})")


def attempts_within(now, attempts, window):
    """Attempt timestamps inside the trailing ``window`` seconds.

    An attempt exactly ``window`` seconds old still counts, so the cap is a
    closed hour rather than one that silently forgets its oldest entry.
    """
    return [at for at in attempts if (now - at).total_seconds() <= window]


def _decision(action, reason, alert=None, transport=None):
    """One watchdog decision; ``alert`` is the push body when one is due.

    ``transport`` names the path a restart action used (``"http"``);
    it is ``None`` for an alert or a guard-blocked ``none``.
    """
    return {"action": action, "reason": reason, "alert": alert, "transport": transport}


def recovery_decision(
    *,
    now,
    consecutive_failures,
    threshold,
    http_reachable,
    controller_ok,
    charging,
    last_attempt_at,
    attempts_in_window,
    window,
    max_attempts,
    cooldown,
    restart_while_charging,
    enabled,
    mqtt_ready=False,
    auto_restart=False,
    mqtt_fresh=False,
    restart_eligible=True,
    auth_rejected=False,
    invalid_credentials=False,
):
    """Decide what the watchdog does about the current failure streak.

    Pure: every input, the clock included, is injected, so the whole guard
    matrix is testable without a charger or Firestore. ``attempts_in_window`` is
    the sequence of previous attempt times; entries older than ``window``
    seconds are ignored here, so the caller can keep the full history and let
    the window expire it.

    Returns ``{action, reason, alert, transport}``: action is ``none``,
    ``alert``, ``restart_gateway`` or ``restart_evse``, ``alert`` is the body
    the caller should push when it enters an unhealthy episode (it owns edge
    detection), and ``transport`` is the path a restart would use. A
    guard-blocked ``none`` carries a body naming the guard, so a blocked episode
    never reads as a failed restart.

    Only an opted-in, HTTP-confirmed recovery can restart a device. A ready
    MQTT link does not turn HTTP failure into evidence for an MQTT restart.
    """
    if not enabled:
        return _decision("none", "watchdog disabled")
    if consecutive_failures < threshold:
        return _decision(
            "none", f"{consecutive_failures}/{threshold} consecutive failures"
        )
    if auth_rejected:
        return _decision("alert", *_WATCHDOG_AUTH_FAULTS["rejected"])
    if invalid_credentials:
        return _decision("alert", *_WATCHDOG_AUTH_FAULTS["invalid"])
    if mqtt_fresh:
        return _decision("alert", "fresh MQTT observation", WATCHDOG_ALERT_MQTT_FRESH)
    if not auto_restart:
        return _decision("alert", "automatic restart disabled", WATCHDOG_ALERT_DISABLED)
    if not restart_eligible:
        return _decision(
            "alert",
            "status authentication or contract failure",
            "Charger status checks rejected — check credentials or firmware compatibility",
        )
    if charging and not restart_while_charging:
        return _decision(
            "none",
            "charging in progress; WATCHDOG_RESTART_WHILE_CHARGING is off",
            WATCHDOG_ALERT_BLOCKED_CHARGING,
        )
    recent = attempts_within(now, attempts_in_window, window)
    if len(recent) >= max_attempts:
        return _decision(
            "none",
            f"hourly cap reached ({len(recent)}/{max_attempts} attempts)",
            WATCHDOG_ALERT_BLOCKED_CAP,
        )
    if last_attempt_at is not None:
        if (now - last_attempt_at).total_seconds() < cooldown:
            return _decision(
                "none",
                f"cooldown after the last attempt ({cooldown:g}s)",
                WATCHDOG_ALERT_BLOCKED_COOLDOWN,
            )
    if not http_reachable:
        if mqtt_ready:
            return _decision("alert", "charger unreachable over HTTP", WATCHDOG_ALERT_HTTP_ONLY)
        return _decision("alert", "charger unreachable over HTTP and MQTT", WATCHDOG_ALERT_FAILED)
    if controller_ok:
        return _decision(
            "restart_gateway",
            "HTTP answered but the gateway was failing",
            WATCHDOG_ALERT_RESTART,
            "http",
        )
    return _decision(
        "restart_evse", "controller is not answering", WATCHDOG_ALERT_RESTART_EVSE, "http"
    )


def _counter_delta(before, after):
    """Increment of a cumulative firmware counter, or None when unusable."""
    if not (_is_number(before) and _is_number(after)):
        return None
    delta = after - before
    return delta if delta >= 0 else None


def controller_healthy(previous, latest):
    """True when the EVSE controller looks alive from two ``/status`` samples.

    Firmware v5.1.5 reports cumulative ``comm_sent``/``comm_success`` counters
    (RAPI commands sent to the controller and answered) plus ``rapi_connected``
    and ``evse_connected``. A frozen success count while commands keep being
    sent, or a dropped connection flag, is a controller-side failure; a healthy
    controller behind an HTTP server that stopped answering is gateway-side.
    Missing fields (other firmware) are assumed healthy: the watchdog must not
    invent a controller fault it cannot see.
    """
    if not isinstance(latest, dict):
        return True
    for flag in ("rapi_connected", "evse_connected"):
        value = latest.get(flag)
        if value is not None and not value:
            return False
    if isinstance(previous, dict):
        sent = _counter_delta(previous.get("comm_sent"), latest.get("comm_sent"))
        success = _counter_delta(
            previous.get("comm_success"), latest.get("comm_success")
        )
        if sent is not None and success is not None and sent > 0 and success <= 0:
            return False
    return True


class Watchdog:
    """Bounded recovery for a stalled gateway or controller (issue #39).

    Holds the failure streak, the last two successful ``/status`` samples and
    the restart-attempt history; ``recovery_decision`` stays pure. This class
    only feeds it, performs the restart, publishes ``status/health`` and raises
    the edge notifications (one per unhealthy episode, one on recovery, one when
    a restart did not bring the charger back or the allowance is spent).

    The opt-in recovery probe is the only source of controller classification:
    ``comm_*`` and ``rapi_connected`` are not published over MQTT.
    """

    def __init__(
        self,
        db,
        host,
        auth,
        transport,
        notifier,
        config,
        clock=None,
        mqtt=None,
        counter=None,
    ):
        self.db = db
        self.host = host
        self.auth = auth
        self._credential_state = None
        self.auth_alerted = False
        self._auth_pending = False
        self._stored_auth_checked = False
        self._anonymous_auth_checked = False
        self._pending_health_probe = None
        self.transport = transport
        self.notifier = notifier
        self.config = config
        self.clock = clock or _utcnow
        self.mqtt = mqtt
        # Successful health writes are counted here (issue #96); the same
        # counter as every other write site's.
        self.counter = counter or WriteCounter()
        self.health_doc = db.collection("status").document("health")
        self.failures = 0
        self.samples = []
        self.attempts = []
        self.last_attempt_at = None
        self.state = None  # None (no observation yet) | "healthy" | "unhealthy"
        self.reason = "starting"
        self.last_action = None
        self.last_transport = None
        self.last_result = None
        self.last_decision = None
        self.failed_alerted = False
        self.episode_attempts = 0

    def _remember(self, payload):
        """Keep the last two successful samples for controller classification."""
        self.samples.append(payload)
        del self.samples[:-2]

    def _controller_ok(self):
        latest = self.samples[-1] if self.samples else None
        previous = self.samples[-2] if len(self.samples) > 1 else None
        return controller_healthy(previous, latest)

    def _probe(self):
        """One fresh ``/status`` request: ``(payload, failure)``.

        A restart is only worth attempting when the gateway answers this request
        with a usable ``/status`` reply. A failed probe is classified as a
        transport, auth or contract failure; only a successful regular poll
        clears the streak.
        """
        try:
            _, payload = _observe_status(self.transport, self.host, self.auth)
        except (requests.RequestException, ValueError) as exc:
            log(f"watchdog: probe failed ({_offline_reason(exc)})")
            return None, exc
        return payload, None

    def _mqtt_ready(self):
        """True when the link and gateway announcement allow MQTT status.

        The link and its subscription must be granted, and the gateway must not
        have announced ``disconnected``: a Last Will means the charger is gone
        (or rebooting) even though our own broker connection is healthy.
        """
        mqtt = self.mqtt
        if mqtt is None:
            return False
        return bool(mqtt.mqtt_ready and mqtt.announced is not False)

    def _decide(
        self, now, charging, http_ok, controller_ok, mqtt_fresh, restart_eligible, auth_state
    ):
        return recovery_decision(
            now=now,
            consecutive_failures=self.failures,
            threshold=self.config.threshold,
            http_reachable=http_ok,
            controller_ok=controller_ok,
            charging=charging,
            last_attempt_at=self.last_attempt_at,
            attempts_in_window=self.attempts,
            window=WATCHDOG_WINDOW,
            max_attempts=self.config.max_per_hour,
            cooldown=self.config.cooldown,
            restart_while_charging=self.config.restart_while_charging,
            enabled=self.config.enabled,
            mqtt_ready=self._mqtt_ready(),
            auto_restart=self.config.auto_restart,
            mqtt_fresh=mqtt_fresh,
            restart_eligible=restart_eligible,
            auth_rejected=self.auth is not None and auth_state == "rejected",
            invalid_credentials=self.auth is not None and auth_state == "invalid",
        )

    def _note_auth_state(self, state, code=None):
        if state == "ok":
            self.auth_alerted = False
        if state is None or state == self._credential_state:
            return
        if state == "rejected":
            user = (
                f"user {self.auth[0]!r}" if self.auth is not None else "no configured user"
            )
            log(f"watchdog: charger authentication rejected (HTTP {code}, {user})")
        self._credential_state = state
        self._auth_pending = self.auth is not None

    def _alert_auth_fault(self, state):
        if not self.auth_alerted:
            self.auth_alerted = True
            self.notifier.enqueue(_WATCHDOG_AUTH_FAULTS[state][1])

    def _restart(self, device):
        """POST /restart for one device; return a short result string."""
        try:
            resp = self.transport.post(
                f"{self.host.base}/restart",
                json={"device": device},
                auth=self.auth,
                timeout=HTTP_TIMEOUT,
            )
            _require_ok(resp)
        except (CommandError, requests.RequestException) as exc:
            return f"failed ({exc})"
        return f"HTTP {resp.status_code}"

    def _attempt(self, action, http_ok, controller_ok, charging, transport):
        """Send one restart and record its outcome."""
        device = "evse" if action == "restart_evse" else "gateway"
        inputs = (
            f"failures={self.failures} http_ok={http_ok} "
            f"controller_ok={controller_ok} charging={charging}"
        )
        log(f"watchdog: {action} -> POST /restart device={device} ({inputs})")
        self.last_result = self._restart(device)
        # Start the guard from the attempt, not the potentially slow probe.
        now = self.clock()
        self.last_attempt_at = now
        self.attempts = attempts_within(now, self.attempts, WATCHDOG_WINDOW) + [now]
        self.last_action = action
        self.last_transport = transport
        self.episode_attempts += 1
        log(f"watchdog: restart device={device} via {transport} -> {self.last_result}")

    def _cap_reached(self, now):
        recent = attempts_within(now, self.attempts, WATCHDOG_WINDOW)
        return len(recent) >= self.config.max_per_hour

    def _log_decision(self, decision):
        self.transport.counts.record(
            f"watchdog {decision['action']} {decision['transport'] or 'no restart'}"
        )
        key = (decision["action"], decision["reason"])
        if key != self.last_decision:
            self.last_decision = key
            log(f"watchdog: {decision['action']} ({decision['reason']})")

    def _auth_state(self):
        """The published auth state; anonymous requests always show disabled."""
        return "disabled" if self.auth is None else self._credential_state

    def _restore_rejection(self):
        """Seed the restart veto before the first inconclusive recovery decision."""
        if self.auth is None or self._credential_state is not None or self._stored_auth_checked:
            return True
        try:
            previous = self.health_doc.get().to_dict() or {}
        except Exception as exc:
            log(f"watchdog: health read failed ({exc.__class__.__name__})")
            return False
        self._stored_auth_checked = True
        if previous.get("auth") == "rejected":
            self._credential_state = "rejected"
            self.auth_alerted = True
        return True

    def _flush_auth_state(self):
        """Publish a pending auth edge without waiting for watchdog escalation."""
        if self.auth is None and not self._anonymous_auth_checked:
            self._anonymous_auth_checked = True
            try:
                previous = self.health_doc.get().to_dict() or {}
            except Exception as exc:
                log(f"watchdog: health read failed ({exc.__class__.__name__})")
                self._auth_pending = True
            else:
                self._auth_pending = "auth" in previous and previous["auth"] != "disabled"
        if self._auth_pending:
            document = {"auth": self._auth_state()}
            if self.auth is not None:
                document["updated_at"] = firestore.SERVER_TIMESTAMP
            self._merge_health(document)

    def _merge_health(self, document):
        try:
            self.health_doc.set(document, merge=True)
        except Exception as exc:
            self.counter.note_failure(exc)
            log(f"watchdog: health write failed ({exc.__class__.__name__}: {exc})")
            return False
        self._auth_pending = False
        self._anonymous_auth_checked = True
        self.counter.record("health")
        return True

    def write_health(self, http_ok, controller_ok):
        """Publish status/health; a failed write is a log line, not a crash.

        Called on transitions, restart attempts, failed recovery and write retries,
        not on every tick. Merged so neither writer erases the
        other's fields: the transport fields (``source``, ``mqtt_connected``,
        the Last Will pair) are refreshed from the live source here, so a
        watchdog write cannot leave a stale announcement behind. The write
        also carries the rolling write counts (issue #96) -- riding this
        document's transition cadence is how the counter is exposed without
        costing a write.
        """
        now = self.clock()
        document = {
            "state": self.state,
            "reason": self.reason,
            "http_ok": http_ok,
            "controller_ok": controller_ok,
            "last_attempt_at": self.last_attempt_at,
            "attempts_last_hour": len(
                attempts_within(now, self.attempts, WATCHDOG_WINDOW)
            ),
            "last_action": self.last_action,
            "last_transport": self.last_transport,
            "last_result": self.last_result,
            "updated_at": firestore.SERVER_TIMESTAMP,
        }
        auth_state = self._auth_state()
        if auth_state is not None:
            document["auth"] = auth_state
        if self.mqtt is not None:
            document.update(mqtt_health_fields(self.mqtt))
        document.update(self.counter.health_fields())
        self._pending_health_probe = (
            None if self._merge_health(document) else (http_ok, controller_ok)
        )

    def record_success(self, payload):
        """A successful ``/status`` poll: clear the streak and note recovery."""
        if not self.config.enabled:
            return
        self._remember(payload)
        self.failures = 0
        self._note_auth_state("ok")
        if self.state == "healthy":
            if self._pending_health_probe is not None:
                self.write_health(True, self._controller_ok())
            else:
                self._flush_auth_state()
            return
        previous, self.state = self.state, "healthy"
        self.reason = "status polls succeeding"
        self.last_decision = None
        self.failed_alerted = False
        self.episode_attempts = 0
        self.write_health(True, self._controller_ok())
        if previous == "unhealthy":
            log("watchdog: charger recovered")
            self.notifier.enqueue(WATCHDOG_ALERT_RECOVERED)

    def observe_failure(self, charging, failure, *, mqtt_fresh=lambda: False):
        """Count one failed round; act once the streak reaches the threshold.

        ``charging`` is the tracker's last known charging flag. Either this
        flag or a charging diagnostic can veto a restart.
        """
        if not self.config.enabled:
            return
        auth_state, auth_code = _status_auth_evidence(failure)
        self.failures += 1
        if self.failures < self.config.threshold:
            self._note_auth_state(auth_state, auth_code)
            # Retry only an auth edge here, not a failed full health projection.
            self._flush_auth_state()
            if self.auth is not None and auth_state == "rejected":
                self._alert_auth_fault(auth_state)
            return
        if auth_state is None and not self._restore_rejection():
            # Do not restart or replace the diagnosis before checking for a stored veto.
            return
        now = self.clock()
        http_ok = False
        controller_ok = self._controller_ok()
        mqtt_ready = self._mqtt_ready()
        # First check whether a restart could be allowed, without spending a
        # diagnostic GET on an alert-only or guard-blocked round.
        decision = self._decide(
            now, charging, True, controller_ok, mqtt_fresh(),
            _transient_status_failure(failure), auth_state,
        )
        if decision["action"] in WATCHDOG_RESTART_ACTIONS:
            payload, probe_failure = self._probe()
            http_ok = probe_failure is None
            auth_state, auth_code = _status_auth_evidence(probe_failure, observation=payload)
            if payload is not None:
                self._remember(payload)
                controller_ok = self._controller_ok()
                charging = charging or payload["state"] == 3
            decision = self._decide(
                now, charging, http_ok, controller_ok, mqtt_fresh(),
                http_ok or _transient_status_failure(probe_failure), auth_state,
            )
            if (
                decision["action"] in WATCHDOG_RESTART_ACTIONS
                and self._credential_state == "rejected"
                and self.auth is not None
            ):
                # Clearing a credential fault is not evidence a restart is needed.
                decision = _decision(
                    "none", "diagnostic status answered after authentication rejection"
                )
        self._note_auth_state(auth_state, auth_code)
        auth_fault = self.auth is not None and self._credential_state in _WATCHDOG_AUTH_FAULTS
        if auth_fault:
            decision = _decision("alert", *_WATCHDOG_AUTH_FAULTS[self._credential_state])
        action = decision["action"]
        entered = self.state != "unhealthy"
        if entered:
            self.state = "unhealthy"
            self.failed_alerted = False
            self.episode_attempts = 0
            log(
                f"watchdog: unhealthy after {self.failures} failed polls "
                f"(http_ok={http_ok} controller_ok={controller_ok} "
                f"charging={charging} mqtt_ready={mqtt_ready})"
            )
        self._log_decision(decision)

        if auth_fault:
            self._alert_auth_fault(self._credential_state)
            alert = None
        else:
            alert = decision["alert"] if entered else None
        attempted = action in WATCHDOG_RESTART_ACTIONS
        if attempted:
            self._attempt(
                action, http_ok, controller_ok, charging, decision["transport"]
            )
        elif action == "alert":
            if not auth_fault and self.episode_attempts and not self.failed_alerted:
                # The probe cannot reach a gateway that a restart was meant to
                # revive: automatic recovery has failed, which is exactly what
                # the operator has to hear. Once per episode.
                alert = WATCHDOG_ALERT_FAILED
        elif (
            not auth_fault and self.episode_attempts
            and self._cap_reached(now) and not self.failed_alerted
        ):
            # This episode already spent an attempt and the hour's allowance is
            # gone while the charger is still down. The last attempt stays on
            # record.
            alert = WATCHDOG_ALERT_FAILED

        pending = self._pending_health_probe
        publish_edge = entered or attempted or alert == WATCHDOG_ALERT_FAILED
        refresh = self._auth_pending if pending is None else auth_state is not None
        if publish_edge or refresh:
            self.reason = decision["reason"]
            if self.last_attempt_at is None:
                # Without an attempt, describe the decision instead.
                self.last_action = "alert" if action == "alert" else "none"
                self.last_result = (
                    f"{self.reason}; not restarted" if action == "alert" else self.reason
                )
            self.write_health(http_ok, controller_ok)
        elif pending is not None:
            # An inconclusive round retries the pending diagnosis with its original probe fields.
            self.write_health(*pending)
        if alert == WATCHDOG_ALERT_FAILED:
            # One "recovery failed" push per unhealthy episode.
            self.failed_alerted = True
        if alert is not None:
            self.notifier.enqueue(alert)


def _offline_reason(exc):
    """Classify a failed status poll for the journal (auth/HTTP/transport)."""
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return _http_reason(exc.response, include_body=400 <= exc.response.status_code < 600)
    detail = str(exc).strip()[:120]
    reason = exc.__class__.__name__
    return f"{reason}: {detail}" if detail else reason


def run_loop(name, tick, wait):
    """Drive one poll loop: every tick guarded, every tick followed by its wait.

    This is the one whole-tick guard the status, config, command and schedule
    loops share: a tick that dies for any reason (a Firestore blip, a novel
    bug) is logged as ``<name> loop error (<Type>: <msg>)`` and the loop
    carries on — the bridge must never lose a poller. ``wait()`` is evaluated
    after every tick, guard-caught ones included, because the interval can
    depend on state the tick itself changed (MQTT mode). ``tick()`` returns
    True only when it already waited on an event instead of falling through
    (config_loop's version-event waits must not stack a second wait on top);
    a tick that raises never skips the wait — the failure path keeps the poll
    cadence.
    """
    while not _stop.is_set():
        waited_on_event = False
        try:
            waited_on_event = tick()
        except Exception as exc:  # anything else (e.g. Firestore blip): log, keep going
            log(f"{name} loop error ({exc.__class__.__name__}: {exc})")
        if not waited_on_event:
            wait()


def _mqtt_transport_state(mqtt, transport_state):
    """Read the MQTT transport view one status tick decides against.

    Returns ``(announced, mqtt_connected, mqtt_ready, current, changed)``:
    the gateway's announcement, whether the broker link is a usable path to
    the charger, whether the topics are a status source yet, the source
    that implies, and whether the (source, link, announcement) triplet
    moved — the edge the loop logs and health-records. Without MQTT the
    view is the idle one, the source ``http``, and the triplet never
    changes.
    """
    if mqtt is None:
        return None, False, False, "http", False
    announced = mqtt.announced
    # The usable path to the charger, not just our link: a gateway that has
    # announced `disconnected` (its Last Will) is gone even while the broker
    # connection stays up, so status falls back to HTTP and health says so.
    mqtt_connected = mqtt.connected and announced is not False
    # A granted subscription is what makes the topics a status source: a
    # broker that accepts the connection and then denies ``<topic>/#``
    # delivers nothing, which looks exactly like an idle charger. Until the
    # SUBACK grants it the HTTP poll is the source, and a denial keeps it
    # there (logged once per source change) at the fallback cadence.
    mqtt_ready = mqtt.mqtt_ready and announced is not False
    current = "mqtt" if mqtt_ready else "http"
    # The triplet, not just the source: a link that drops while the source
    # stays ``http`` (a denied subscription, then a disconnect) still has to
    # refresh ``status/health.mqtt_connected``, and the first announcement
    # must land even though nothing else changed.
    changed = (current, mqtt_connected, announced) != transport_state
    return announced, mqtt_connected, mqtt_ready, current, changed


def _announce_status_source(
    db, mqtt, sink, previous_state, source, mqtt_connected, announced, mqtt_ready
):
    """Log one status transport-source change and record its health.

    ``previous_state`` is the pre-change triplet: its source words the edge
    (a disconnect says what stopped). The health write rides the same edge
    even when nothing else changed — the first announcement must land, and a
    link that drops while the source stays ``http`` still has to refresh
    ``status/health.mqtt_connected``.
    """
    previous = previous_state[0] if previous_state is not None else None
    if mqtt_ready:
        detail = "mqtt connected"
    elif mqtt.connected and not mqtt.mqtt_ready:
        detail = f"mqtt connected, {mqtt.subscription} not subscribed"
    elif mqtt.connected:
        detail = "mqtt connected, gateway announced disconnected"
    elif previous == "mqtt":
        detail = f"mqtt disconnected after {mqtt.messages} messages"
    else:
        detail = "mqtt not connected"
    log(f"status source: {source} ({detail})")
    write_transport_health(
        db,
        source,
        mqtt_connected,
        announced,
        mqtt.last_lwt_at,
        counter=sink.counter,
    )


def _next_status_deadline(now, mqtt_ready, interval, reconcile_interval):
    """The next poll deadline, computed to be set before the poll body.

    The deadline advances before the poll body: a Firestore failure inside
    the apply must not leave it overdue, or the 1 s tick turns into a 1 Hz
    charger poll for the whole outage.
    """
    return now + (reconcile_interval if mqtt_ready else interval)


def _poll_marks(sink, mqtt):
    """MQTT generation marks bracketing one HTTP attempt.

    MQTT applies that land while the GET is in flight make this response
    stale: it was generated before them. A flush that is only queued has
    not applied yet, so the apply counter stands still; its arrival counter
    is what catches that race.
    """
    if mqtt is None:
        return None, None
    return sink.mqtt_generation(), mqtt.status_arrival_generation()


def _reject_json_constant(_constant):
    raise ValueError("non-standard JSON constant")


def _parse_finite_float(literal):
    value = float(literal)
    if not math.isfinite(value):
        raise ValueError("JSON number is not finite")
    return value


def _observe_status(transport, host, auth, *, fresh=False):
    """Fetch and parse one /status observation from the charger.

    Returns ``(fields, payload)`` — the raw payload rides along because the
    MQTT seed and the watchdog read it. Anything but a JSON object shaped
    like a status response raises into the caller's outage handling.
    """
    resp = transport.get(
        f"{host.base}/status", auth=auth, timeout=HTTP_TIMEOUT, fresh=fresh,
        allow_redirects=False,
    )
    resp.raise_for_status()
    if resp.status_code != 200:
        raise requests.HTTPError(response=resp)
    try:
        payload = resp.json(
            parse_constant=_reject_json_constant, parse_float=_parse_finite_float,
        )
    except (ValueError, RecursionError) as exc:
        raise _InvalidStatusResponse(
            "status response is not valid JSON",
            retryable=isinstance(exc, requests.exceptions.JSONDecodeError),
        ) from None
    fields = parse_status(payload)
    # Curated status fields reach Firestore as-is. The controller counters
    # stay in the raw sample and may use the firmware's unsigned range.
    if any(
        type(value) is int and not FIRESTORE_INT_MIN <= value <= FIRESTORE_INT_MAX
        for value in fields.values()
    ) or any(
        type(value) is int and not FIRESTORE_INT_MIN <= value < 2**64
        for value in (payload.get("comm_sent"), payload.get("comm_success"))
    ):
        raise _InvalidStatusResponse("status response contains an out-of-range number")
    return fields, payload


def _status_auth_evidence(exc, *, observation=None):
    """Return only conclusive credential evidence, including a validated status."""
    if observation is not None:
        return "ok", None
    if isinstance(exc, InvalidChargerCredentials):
        return "invalid", None
    if isinstance(exc, requests.HTTPError) and auth_rejection(exc.response):
        return "rejected", exc.response.status_code
    return None, None


def _transient_status_failure(exc):
    if isinstance(exc, _InvalidStatusResponse):
        return exc.retryable
    if isinstance(exc, requests.HTTPError):
        if auth_rejection(exc.response):
            return False
        code = exc.response.status_code if exc.response is not None else None
        return code in (408, 429, 500, 502, 503, 504)
    return isinstance(
        exc,
        (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError),
    ) and not isinstance(exc, requests.exceptions.SSLError)


def _wait_status_retry():
    return _stop.wait(STATUS_RETRY_SEC)


def _snapshot_arrived(mqtt, mqtt_ready, mqtt_snapshots):
    """Whether the charger published since the last reconcile baseline.

    The snapshots moved, so the charger is publishing: the failure belongs
    to the reconciliation path, not to the charger.
    """
    return mqtt_ready and mqtt.snapshots != mqtt_snapshots


def _escalate_reconcile_failure(
    sink, mqtt_snapshots, reconcile_failures, exc, claims=None
):
    """Escalate one failed reconcile with no snapshot since the last one.

    The charger may be idle (normal) or gone, and one failed poll cannot
    tell them apart, so ask for consecutive evidence before writing an
    outage and pushing it. Returns True when a flush landed between the
    comparison and the offline decision — the same proof of life a fresh
    snapshot is, so the caller refuses the outage and restarts the streak
    from this snapshot.

    ``claims`` (the run's claims holder) is woken when the offline
    *transition* is written: ``status/claims`` must never assert a
    confident reason over a charger the tracker just flagged offline
    (#159) -- the fetch that follows fails outright (``reachable: false``)
    or answers with the offline fact folded in (``reason: "unknown"``) --
    not wait out the safety cadence. A re-apply over an already-offline
    charger is not that transition and wakes nothing: the reconciles that
    follow a landed outage add no claims fact.
    """
    if reconcile_failures < MQTT_OUTAGE_FAILURES:
        log(
            f"status reconcile failed ({_offline_reason(exc)}); "
            "no mqtt snapshot, outage unconfirmed"
        )
        return False
    landed = sink.apply_offline_if_no_snapshot(mqtt_snapshots, _offline_reason(exc))
    if landed is None:
        log(
            f"status reconcile failed ({_offline_reason(exc)}); "
            "mqtt snapshot arrived, outage refused"
        )
        return True
    if landed and claims is not None:
        claims.note_outage()
        claims.wake()
    return False


def _apply_http_status(
    sink, mqtt, fields, payload, mqtt_mark, mqtt_arrivals, after_apply=None,
    *, confirm_edges=False,
):
    """Apply one fresh HTTP observation through the sink's locked merge.

    Seed before applying: the snapshot then carries the fields MQTT never
    publishes (comm_*, rapi_connected). The seed stays raw; every delivery
    is parsed. Freshness and seed are one compare-and-merge in the source,
    and the apply is one locked decision with it, so a reply a flush or an
    apply overtook can neither rewind the snapshot nor be applied. Returns
    whether the observation applied; a state-bearing MQTT flush or apply
    in flight invalidates the reply so it cannot rewind the tracker and
    re-fire a transition (a stale state=3 after an MQTT stop).
    """
    counter_arrival = object()
    seed_snapshot = (
        (lambda: mqtt.seed_if_current(mqtt_arrivals, payload, counter_arrival=counter_arrival))
        if mqtt is not None
        else None
    )
    if not sink.apply_status(
        fields,
        "http",
        mqtt_mark=mqtt_mark,
        seed=seed_snapshot,
        arrival=mqtt_arrivals,
        counter_arrival=counter_arrival,
        after_apply=after_apply,
        uptime=payload.get("uptime"),
        confirm_edges=confirm_edges,
    ):
        log("status reconcile discarded (mqtt advanced during the poll)")
        return False
    return True


def _publish_due_heartbeat(sink, heartbeat, watermark):
    """Publish the heartbeat, but only from a fresher observation.

    A scheduled poll or an unconsumed MQTT observation can serve the write;
    the heartbeat itself never causes a request.
    """
    if heartbeat:
        sink.publish_heartbeat(watermark)


def _status_scheduler_tick(sink):
    """Run the write-policy scheduler's per-tick hand-offs.

    Deferred triggers, forced writes and owed retries resolve here, one
    scheduler tick at a time. The history accumulator's charging interval
    resolves here too (issue #94): applies carry it between ticks, and a
    tick covers an apply gap. The write counter's hourly journal summary
    (issue #96) rides the same tick: the counter keeps its own lock and its
    own clock, so this is just the scheduler opportunity.
    """
    sink.publish_pending()
    sink.consider_history_flush()
    sink.consider_session_checkpoint()
    sink.counter.maybe_summary()


def status_loop(
    db,
    host,
    auth,
    transport,
    interval,
    tracker,
    notifier,
    watchdog,
    mqtt=None,
    reconcile_interval=MQTT_RECONCILE_SEC,
    sink=None,
    observations=None,
    claims=None,
    day_counters=None,
    month_counters=None,
):
    """Poll /status and apply it; with MQTT, poll only to reconcile.

    With ``mqtt`` the status topics are the primary source (applied by
    ``mqtt_status_loop``) and this loop polls every ``reconcile_interval`` for
    staleness cover and to seed the snapshot with HTTP-only fields. When the
    broker is down it falls back to ``interval`` and flags offline exactly as
    before; an HTTP failure while MQTT is connected is logged and feeds the
    watchdog, but only marks the charger offline after repeated failures with no
    MQTT snapshot in between (an idle charger is silent by design).
    A boot and a plug edge each get up to two confirmation rounds. They
    share a request when both are due and don't delay the regular cadence.

    The loop is also the write-policy scheduler's tick (issue #93): each pass
    resolves a deferred trigger or a forced write. A due heartbeat can publish
    fresh MQTT data or use the next scheduled HTTP observation.

    ``observations`` is the run's :class:`health.LiveObservations`: every applied
    HTTP observation hands the health projection the controller state, the sensor
    temperatures and the ``$GF`` fault counters from the reply it already has --
    no second charger GET, and no new field on ``status/current`` (D6).

    ``claims`` is the run's :class:`claims.ClaimsObservations`: every applied
    HTTP observation feeds the claims loop too (#159) -- the holder records
    ``claims_version`` and state and only wakes the fetch on a changed fact.
    A charger-offline transition landed by the failure branches wakes it too,
    so ``status/claims`` never asserts a confident reason over a charger the
    tracker has flagged offline (the offline fact folds into
    ``reason: "unknown"``; ``reachable`` tracks the endpoint, not the
    tracker).

    ``day_counters`` is the run's :class:`reconcile.ChargerDayCounter`: every
    applied HTTP observation also hands the day reconciler its ``total_day``
    sample (#161) -- the one field the sink drops at the document boundary,
    read here from the full parse. No new charger GET, no new document field.
    ``month_counters`` is its month twin (``total_month``, #161 PR-2): the
    same applied observation, the same treatment, so both period counters
    of one reply reach their reconcilers from one family.
    """
    sink = sink or StatusSink(
        db,
        tracker,
        notifier,
        arrivals=mqtt.arrival_generation if mqtt is not None else None,
    )
    source = None
    transport_state = None
    next_poll = 0.0
    mqtt_snapshots = 0
    # Consecutive failed reconciles with no MQTT snapshot in between: one
    # failure next to a silent idle charger is not outage evidence.
    reconcile_failures = 0

    def note_period_counters(fields, observed):
        apply_id = object()
        if day_counters is not None:
            day_counters.note(
                fields.get("total_day"),
                observed_local=observed,
                bridge_observed_kwh=sink.tracker.history.observed_for_day(
                    observed.date().isoformat()
                ),
                apply_id=apply_id,
            )
        if month_counters is not None:
            month_counters.note(
                fields.get("total_month"), observed_local=observed, apply_id=apply_id,
            )

    after_apply = (
        note_period_counters
        if day_counters is not None or month_counters is not None
        else None
    )

    def one_tick():
        nonlocal source, transport_state, next_poll
        nonlocal mqtt_snapshots, reconcile_failures

        now = time.monotonic()
        transport.counts.maybe_summary()
        (
            announced,
            mqtt_connected,
            mqtt_ready,
            current,
            changed,
        ) = _mqtt_transport_state(mqtt, transport_state)
        if changed:
            previous, transport_state = (
                transport_state,
                (
                    current,
                    mqtt_connected,
                    announced,
                ),
            )
            source = current
            transport.counts.set_mode(source)
            if mqtt_ready:
                mqtt_snapshots = mqtt.snapshots
            _announce_status_source(
                db,
                mqtt,
                sink,
                previous,
                source,
                mqtt_connected,
                announced,
                mqtt_ready,
            )
            reconcile_failures = 0
            next_poll = now
        heartbeat, watermark = sink.heartbeat_due()
        regular_poll = mqtt is None or now >= next_poll
        edge_recheck = mqtt is not None and sink.take_edge_recheck(now, mqtt_ready)
        if regular_poll or edge_recheck:
            if regular_poll:
                next_poll = _next_status_deadline(
                    now, mqtt_ready, interval, reconcile_interval
                )
            sink.maybe_seed()
            marks = _poll_marks(sink, mqtt)
            try:
                try:
                    fields, payload = _observe_status(transport, host, auth)
                except (requests.RequestException, ValueError) as first:
                    if not _transient_status_failure(first):
                        raise
                    if _wait_status_retry():
                        return
                    marks = _poll_marks(sink, mqtt)
                    fields, payload = _observe_status(transport, host, auth, fresh=True)
                    transport.counts.record("status retry recovered")
            except (requests.RequestException, ValueError) as exc:
                snapshots_before_round = mqtt_snapshots

                def mqtt_fresh():
                    return _snapshot_arrived(
                        mqtt,
                        mqtt is not None and mqtt.mqtt_ready and mqtt.announced is not False,
                        snapshots_before_round,
                    )

                watchdog.observe_failure(
                    tracker.state == 3,
                    failure=exc,
                    mqtt_fresh=mqtt_fresh,
                )
                _, _, mqtt_ready, _, _ = _mqtt_transport_state(mqtt, transport_state)
                if _snapshot_arrived(mqtt, mqtt_ready, mqtt_snapshots):
                    log(f"status reconcile failed ({_offline_reason(exc)})")
                    # Compare the next failure against this check, not the
                    # last successful poll (which may be long past).
                    mqtt_snapshots = mqtt.snapshots
                    reconcile_failures = 0
                elif mqtt_ready:
                    reconcile_failures += 1
                    if _escalate_reconcile_failure(
                        sink, mqtt_snapshots, reconcile_failures, exc, claims
                    ):
                        mqtt_snapshots = mqtt.snapshots
                        reconcile_failures = 0
                else:
                    # Charger unreachable or sent garbage: flag offline
                    # through the sink lock, so the tracker and document
                    # writes cannot interleave with an MQTT apply. Journal
                    # and push once per outage.
                    if sink.apply_offline(_offline_reason(exc)) and claims is not None:
                        # The landed offline transition is claims-relevant
                        # too: the loop must never assert a confident
                        # reason over a charger the tracker just flagged
                        # offline, not wait out the safety cadence (#159).
                        # The debounce bounds the extra fetch.
                        claims.note_outage()
                        claims.wake()
            else:
                mqtt_mark, mqtt_arrivals = marks
                try:
                    applied = _apply_http_status(
                        sink, mqtt, fields, payload, mqtt_mark, mqtt_arrivals, after_apply,
                        confirm_edges=mqtt_ready and regular_poll,
                    )
                finally:
                    # Link success is independent of the Firestore projection.
                    watchdog.record_success(payload)
                if applied:
                    if mqtt is not None:
                        mqtt_snapshots = mqtt.snapshots
                    reconcile_failures = 0
                    if observations is not None:
                        observations.note_status(fields, parse_fault_counters(payload))
                    if claims is not None and claims.note_status(fields, payload):
                        claims.wake()
        _publish_due_heartbeat(sink, heartbeat, watermark)
        _status_scheduler_tick(sink)

    run_loop(
        "status",
        one_tick,
        lambda: _stop.wait(interval if mqtt is None else MQTT_TICK_SEC),
    )


def _config_transport_view(mqtt, config_event):
    """Read the MQTT surface one config tick decides against.

    Returns ``(connected, mqtt_mode)``: whether the broker link is up at
    all, and whether the version event can drive this tick. A granted
    subscription is what makes the event a sync trigger: a broker that
    accepts the connection and then denies ``<topic>/#`` delivers no
    ``config_version`` ever, so waiting on the event would freeze
    ``status/config`` for as long as the link stays up. A gateway that
    announced ``disconnected`` publishes nothing at all, so it is
    treated the same way: no event will arrive, and the HTTP poll
    resumes.
    """
    if mqtt is None:
        return False, False
    connected = mqtt.connected
    mqtt_mode = (
        connected
        and mqtt.announced is not False
        and config_event is not None
        and mqtt.subscribed
    )
    return connected, mqtt_mode


def _config_source_detail(mqtt, config_event, connected, mqtt_mode):
    """Word the config source edge: what just changed about the version feed."""
    if mqtt_mode:
        return "mqtt connected"
    if not connected:
        return "mqtt not connected"
    if mqtt.announced is False:
        return "mqtt connected, gateway announced disconnected"
    if config_event is None:
        return "mqtt connected, no config version trigger"
    return f"mqtt connected, {mqtt.subscription} not subscribed"


def _config_source_edge(mqtt, config_event, source, connected, mqtt_mode):
    """Decide whether the config source moved, and word the journal edge.

    Returns ``(current, detail)`` when the source word moved, ``(None,
    None)`` when it did not (or there is no MQTT surface at all). The
    caller owns the ``source`` write, which must land before the journal
    line: a log failure mid-edge must not replay the edge next tick.
    """
    if mqtt is None:
        return None, None
    current = "mqtt" if mqtt_mode else "http"
    if current != source:
        return current, _config_source_detail(mqtt, config_event, connected, mqtt_mode)
    return None, None


def _note_config_version(mqtt, version_missing_logged):
    """Track ``config_version`` and the silent-subscription one-shot.

    A granted subscription can be silent too (topic mismatch,
    charger-side MQTT off, no retained version): waiting on an event
    that never comes would leave ``status/config`` stale forever. The
    degraded state is worth exactly one journal line per bout, so the
    flag arms on the first version-less tick and clears once a version
    arrives. Returns ``(version_known, version_missing_logged)``.
    """
    version_known = getattr(mqtt, "config_version", None) is not None
    if version_known:
        return True, False
    if not version_missing_logged:
        log(
            "config: mqtt subscribed but no config_version observed; "
            f"syncing over HTTP every {CONFIG_SAFETY_RESYNC_SEC:g}s "
            "until one arrives"
        )
    return False, True


def _config_safety_resync_due(version_known, pending, now, next_sync):
    """Whether a version-less, nothing-owed tick should idle on the event.

    That wait is the bootstrap cadence: HTTP safety syncs every
    ``CONFIG_SAFETY_RESYNC_SEC`` until a ``config_version`` arrives.
    """
    return not version_known and not pending and now < next_sync


def _wait_out_config_backoff(pending, now, retry_at, config_event, tick):
    """Wait out a failed sync's backoff unless the version event fires.

    A new version is a reason to retry now rather than when the backoff
    expires. Returns True when the wait ran out still pending — that
    event wait was the tick's wait, so the caller skips its tail wait.
    """
    if pending and now < retry_at:
        return not config_event.wait(min(tick, retry_at - now))
    return False


def _idle_config_wait(version_known, pending, config_event, tick):
    """Idle-wait one tick for a ``config_version`` change.

    Only a config_version change (or a reconnect republish) syncs while
    the subscription is live, a version is known and nothing is owed.
    Returns True when the wait timed out with no change (again: that
    wait was the tick's).
    """
    if version_known and not pending:
        return not config_event.wait(tick)
    return False


def _fetch_config(transport, host, auth):
    """Fetch and validate ``/config``; returns the parsed JSON object."""
    resp = transport.get(f"{host.base}/config", auth=auth, timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict):
        raise ValueError("config response is not a JSON object")
    return data


def _write_config_doc(config_doc, data):
    """Replace-write ``status/config``: redact, then coerce, then set.

    Returns the view that was written, which the health holder keeps: the gates
    and safety corroboration read exactly what the document says, redaction and
    Firestore coercion included.
    """
    redacted = redact_config(data)
    safe_data = firestore_safe(redacted)
    config_doc.set({**safe_data, "updated_at": firestore.SERVER_TIMESTAMP})
    return safe_data


def _consume_config_version_trigger(mqtt, config_event, mqtt_mode, version):
    """Consume the version trigger after a good write; re-arm on a move."""
    if config_event is not None:
        config_event.clear()
        if mqtt_mode and getattr(mqtt, "config_version", None) != version:
            # The version moved while the fetch was in flight: keep the
            # newer change pending instead of losing it.
            config_event.set()


def _log_config_synced(data, last_synced):
    """Journal one config sync — only when the document would change.

    This loop runs every minute and would otherwise spam the journal.
    Returns the new last-synced snapshot (unchanged when the config did
    not move); the caller owns the write, which lands after the lines —
    a log failure must leave the old snapshot so the lines replay.
    """
    if data != last_synced:
        secret_count = sum(1 for key in data if key in SECRET_CONFIG_KEYS)
        if secret_count:
            log(f"config: redacted {secret_count} credential fields")
        if firestore_safe(data) != data:
            log("config: coerced values Firestore cannot store")
        log("config synced")
        return data
    return last_synced


def config_loop(
    db,
    host,
    auth,
    transport,
    interval,
    initial_delay=0,
    mqtt=None,
    config_event=None,
    tick=MQTT_TICK_SEC,
    counter=None,
    observations=None,
):
    """Sync /config; with MQTT, only when ``config_version`` changed.

    The version event is set by the MQTT source. While the broker is connected
    *and the subscription is granted* the periodic HTTP poll is skipped; the
    ``tick`` wait bounds how long a disconnect can go unnoticed (then the 60 s
    poll resumes). A denied ``<base>/#`` subscription delivers no
    ``config_version`` at all, so it cannot be the trigger: the poll stays the
    source (logged once per source change) instead of freezing the config.

    A *granted* subscription can be silent too (topic mismatch, charger-side
    MQTT off, no retained version). Waiting on an event that never comes would
    leave ``status/config`` stale forever, so until a ``config_version`` is
    observed the loop bootstraps over HTTP immediately and then resyncs at
    ``CONFIG_SAFETY_RESYNC_SEC``, logging the degraded state once.

    A failed sync must not leave the config stale until the charger's next
    setting change, so the failed trigger is consumed and the retry is owed
    under ``pending``/``retry_at`` with a bounded backoff. A write that fails
    after a good fetch is the same failure as a failed fetch: the document is
    equally stale. A version change that arrives meanwhile (the retained value
    republished on a reconnect is one) retries immediately.

    ``observations`` is the run's :class:`health.LiveObservations`: the view this
    loop writes is what the health projection reads for its gates and the
    ``safety.*`` corroboration, so it is the written view (redacted and coerced),
    noted only after a successful write.
    """
    config_doc = db.collection("status").document("config")
    # Successful config writes are counted here (issue #96).
    counter = counter or WriteCounter()
    last_synced = None
    # A sync is owed after a failure; retry_at is the current backoff deadline.
    pending = False
    retry_delay = 0.0
    retry_at = 0.0
    # When the next HTTP safety sync is due while no config_version is observed.
    next_sync = 0.0
    # The silent-subscription state is degraded and worth one journal line.
    version_missing_logged = False
    # Reset at the top of every tick; the tail wait reads the last
    # value so a mid-tick failure still waits the mode it died in.
    mqtt_mode = False

    if initial_delay:
        # Offset from the other pollers; only the first iteration is delayed.
        _stop.wait(initial_delay)
    source = None

    def one_tick():
        nonlocal mqtt_mode, source, next_sync, version_missing_logged
        nonlocal pending, retry_delay, retry_at, last_synced

        def retry(exc):
            """Consume the trigger and arm the bounded retry after a failed sync.

            Kept as one_tick's own closure on purpose: unpicking it into
            a module-level helper would move ``pending = True`` (and the
            backoff writes) across the journal ``log()`` call that ends
            the sequence — a log failure after a failed sync must still
            leave the retry armed, so the state writes stay right here
            in their original order around ``config_event.clear()`` and
            ``log()`` (the exception-path divergence class this
            decomposition must not introduce).
            """
            nonlocal retry_delay, retry_at, pending
            retry_delay = min(
                max(retry_delay * 2, CONFIG_RETRY_MIN_SEC), CONFIG_RETRY_MAX_SEC
            )
            retry_at = time.monotonic() + retry_delay
            # The owed retry is tracked here, so the trigger is consumed; a *new*
            # version still retries immediately.
            config_event.clear()
            pending = True
            log(
                f"config sync failed ({exc.__class__.__name__}); "
                f"retrying in {retry_delay:g}s"
            )

        mqtt_mode = False
        version = None
        connected, mode = _config_transport_view(mqtt, config_event)
        mqtt_mode = mode
        current, detail = _config_source_edge(
            mqtt, config_event, source, connected, mqtt_mode
        )
        if current is not None:
            source = current
            log(f"config source: {current} ({detail})")
        if mqtt_mode:
            now = time.monotonic()
            version_known, version_missing_logged = _note_config_version(
                mqtt, version_missing_logged
            )
            if _config_safety_resync_due(version_known, pending, now, next_sync):
                config_event.wait(min(tick, next_sync - now))
                return True  # waited on the event; skip the tail wait
            if _wait_out_config_backoff(pending, now, retry_at, config_event, tick):
                return True  # waited on the event; skip the tail wait
            elif _idle_config_wait(version_known, pending, config_event, tick):
                return True  # waited on the event; skip the tail wait
            # Advance the safety deadline before the fetch: a failure must
            # not leave it in the past and turn the tick into a hot loop.
            next_sync = time.monotonic() + CONFIG_SAFETY_RESYNC_SEC
            version = getattr(mqtt, "config_version", None)
        try:
            data = _fetch_config(transport, host, auth)
        except (requests.RequestException, ValueError) as exc:
            if mqtt_mode:
                retry(exc)
            else:
                log(f"config sync failed ({exc.__class__.__name__})")
        else:
            try:
                view = _write_config_doc(config_doc, data)
            except Exception as exc:
                counter.note_failure(exc)
                if not mqtt_mode:
                    # Unchanged flag-off path: the loop's error handler logs
                    # a non-fetch failure.
                    raise
                # A failed write leaves the config as stale as a failed
                # fetch, so it takes the same bounded retry instead of
                # escaping with the trigger still set (a hot loop).
                retry(exc)
            else:
                if observations is not None:
                    # The health projection reads the view that is now in
                    # status/config -- one config poll, two consumers (D6).
                    observations.note_config(view)
                counter.record("config")
                _consume_config_version_trigger(mqtt, config_event, mqtt_mode, version)
                pending = False
                retry_delay = 0.0
                retry_at = 0.0
                last_synced = _log_config_synced(data, last_synced)

    def wait_one_tick():
        if mqtt_mode:
            # Never spin: the tail wait bounds every MQTT-mode iteration, so
            # even a failure that escaped the backoff costs at most one tick.
            _stop.wait(tick)
        else:
            _stop.wait(interval)

    run_loop("config", one_tick, wait_one_tick)


def _command_created_at(cmd):
    """created_at as an aware datetime, or None when absent/malformed."""
    value = cmd.get("created_at")
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    timestamp = getattr(value, "timestamp", None)
    if callable(timestamp):
        try:
            seconds = timestamp()
        except Exception:
            return None
        if _is_number(seconds):
            return datetime.fromtimestamp(float(seconds), timezone.utc)
    if _is_number(value):
        return datetime.fromtimestamp(float(value), timezone.utc)
    return None


def _command_sort_key(cmd):
    """Oldest first; docs without created_at sort first (they cannot be aged)."""
    created = _command_created_at(cmd)
    return (created is not None, created.timestamp() if created is not None else 0.0)


def command_is_stale(cmd, now=None):
    """True when a pending command is older than COMMAND_MAX_AGE."""
    created = _command_created_at(cmd)
    if created is None:
        # Rules do not require created_at; tolerate such docs rather than
        # leaving them pending forever. They cannot be proven stale.
        return False
    now = now or _utcnow()
    return (now - created).total_seconds() > COMMAND_MAX_AGE


def _command_data(doc):
    """Document data as a dict; malformed docs become empty (and fail closed)."""
    data = doc.to_dict()
    return data if isinstance(data, dict) else {}


def pending_commands(db):
    """Pending commands, oldest first, without a composite index.

    Filtering on status alone uses Firestore's automatic single-field index;
    ordering by created_at would exclude docs missing the field (and needs a
    composite index). Sort in Python instead, tolerating missing timestamps.
    """
    query = db.collection("commands").where(
        filter=firestore.FieldFilter("status", "==", "pending")
    )
    docs = sorted(query.stream(), key=lambda doc: _command_sort_key(_command_data(doc)))
    return docs[:COMMAND_BATCH]


def _fail_stale_command(doc, counter):
    """Settle one stale command as failed in Firestore; retried when it fails."""
    reason = f"stale command (older than {COMMAND_MAX_AGE}s)"
    try:
        doc.reference.update({"status": "failed", "error": reason})
    except Exception as exc:
        counter.note_failure(exc)
        log(f"command {doc.id} stale update failed ({exc.__class__.__name__}: {exc})")
        return
    counter.record("command")
    log(f"command {doc.id} failed: {reason}")


def _fetch_policy_config(transport, host, auth):
    """Fetch ``/config`` for the current policy, as a pre-send ``CommandError``.

    Nothing is sent on this path, so a failed read must not be settled like a
    failed send: ``CommandError`` carries no transport, which keeps the
    ``transport: "http"`` edge log for commands that really reached HTTP.
    """
    try:
        return _fetch_config(transport, host, auth)
    except InvalidChargerCredentials:
        raise
    except requests.RequestException as exc:
        raise CommandError(
            f"charger config read failed ({exc.__class__.__name__})"
        ) from exc


def _record_notification_ack(db, counter, notification_id):
    """Merge one acknowledgement into ``status/notifications`` (D5).

    The write is a **nested map merge** -- ``{"acks": {<id>: <epoch seconds>}}``
    with ``merge=True`` -- so it is additive by construction: the health loop
    merges only its own content fields (``CONTENT_FIELDS``; ``acks`` is not one
    of them), so a poll can never clobber an acknowledgement and no
    read-modify-write of the ``advisories`` list is needed. The map is bounded
    by the firmware's 15 advisory ids, so it is never pruned.

    Called only after ``POST /notifications/ack`` answered 2xx. A failed write
    is logged and dropped: the charger really did acknowledge the advisory, so
    the command still settles ``acked``, and the next 300 s poll repairs the
    visible state from the gateway's own ``acked`` flag.
    """
    write = {"acks": {notification_id: int(time.time())}}
    doc = db.collection("status").document("notifications")
    try:
        counter.counted("health", doc.set, write, merge=True)
    except Exception as exc:
        counter.note_failure(exc)
        log(
            f"ack write for {notification_id} failed "
            f"({exc.__class__.__name__}: {exc}); the next poll repairs it"
        )
    else:
        log(f"acknowledgement of {notification_id} recorded")


def _command_outcome(transport, host, auth, cmd, source, db=None, counter=None):
    """Apply one command; the status fields to settle it with, either way.

    ``db`` is where a successful ``ack_notification`` records the
    acknowledgement (D5), before the command document is settled -- so a
    charger 2xx that cannot reach Firestore still settles ``acked`` and lets
    the next poll repair the visible state. It is ``None`` only in unit tests
    that exercise the charger side alone.
    """
    try:
        if cmd.get("type") == "set_current":
            cmd = validate_current_request(cmd)
            cmd = enforce_current_policy(
                cmd, _fetch_policy_config(transport, host, auth)
            )
        extra = apply_command(transport, host, auth, cmd, source=source)
    except CommandError as exc:
        # `transport` names the path that carried the request;
        # a command rejected before any send has none.
        fields = {"status": "failed", "error": str(exc)}
        if exc.transport is not None:
            fields["transport"] = exc.transport
    except InvalidChargerCredentials:
        fields = {"status": "failed", "error": "check CHARGER_USER and CHARGER_PASS for Basic auth"}
    except requests.RequestException as exc:
        # Only an HTTP command send reaches here now: a failed /config
        # read is raised as a CommandError above, and the MQTT
        # reconcile catches its own request errors.
        fields = {
            "status": "failed",
            "error": f"charger request failed ({exc.__class__.__name__})",
            "transport": "http",
        }
    except ValueError as exc:
        # A malformed config reply happened before the command was sent.
        fields = {"status": "failed", "error": f"charger config invalid ({exc})"}
    else:
        extra.setdefault("transport", "http")
        fields = {"status": "acked", **extra}
        if cmd.get("type") == "ack_notification" and db is not None:
            _record_notification_ack(db, counter, cmd.get("notification_id"))
    return fields


def _transport_edge_detail(used, selected):
    """Why the transport edge log names this transport for this command."""
    if used == "mqtt":
        return "mqtt connected and subscribed"
    if selected == "mqtt":
        return "mqtt publish was refused"
    return "mqtt unavailable before publish"


def _complete_command(doc, cmd, fields, sink):
    """Log the settled outcome; an acked command also forces a status write."""
    if fields["status"] == "acked":
        log(f"command {doc.id} acked: {cmd.get('type')}")
        # The app's holdAfterSnapshot holds its session clock until
        # a *status* write lands; this document's own write does
        # not release it, so a completed command forces one
        # immediately, bypassing the write policy's cadences
        # (issue #93). A failed command forces nothing: the app
        # clears its hold only when the send itself fails
        # client-side, so a bridge-reported failure leaves the
        # held clock frozen until the next heartbeat (<=60 s
        # while charging) -- self-clearing, and cheaper than a
        # write per failed command.
        if sink is not None:
            try:
                sink.force_write()
            except Exception as exc:
                log(
                    f"forced status write failed "
                    f"({exc.__class__.__name__}: {exc}); will retry"
                )
    else:
        log(f"command {doc.id} failed: {fields['error']}")


def _settle_command_doc(
    doc,
    db,
    settled,
    transport,
    host,
    auth,
    source,
    sink,
    counter,
    last_transport,
    selected,
):
    """Dispatch one pending command document.

    A doc already in ``settled`` was applied — acked or failed — and only its
    status write is retried, never the command (an accepted MQTT publish must
    not be repeated). Returns ``(last_transport, selected)``: both outlive a
    single doc and tick, because the transport edge log compares against the
    previous command's transport and a retried settled doc reuses the last
    selection for its wording.

    ``db`` reaches ``_command_outcome`` for the one command whose success also
    writes to Firestore (``ack_notification``'s ``status/notifications.acks``),
    and that write lands before this document is settled.
    """
    cmd = _command_data(doc)
    if doc.id in settled:
        # Already settled; only its status write still needs to land.
        fields = settled[doc.id]
    else:
        if command_is_stale(cmd):
            _fail_stale_command(doc, counter)
            return last_transport, selected
        # Readiness from the command being picked up, used only to word the
        # transport edge log (a retried settled doc may reuse it).
        selected = "mqtt" if mqtt_command_ready(source) else "http"
        fields = _command_outcome(transport, host, auth, cmd, source, db, counter)
        settled[doc.id] = fields
        while len(settled) > COMMAND_ACK_MEMORY:
            settled.popitem(last=False)
    used = fields.get("transport")
    if used is not None and used != last_transport:
        log(f"command transport: {used} ({_transport_edge_detail(used, selected)})")
        last_transport = used
    try:
        doc.reference.update(fields)
    except Exception as exc:
        counter.note_failure(exc)
        log(
            f"command {doc.id} status update failed "
            f"({exc.__class__.__name__}: {exc}); will retry without re-applying"
        )
        return last_transport, selected
    counter.record("command")
    settled.pop(doc.id, None)
    _complete_command(doc, cmd, fields, sink)
    return last_transport, selected


def command_loop(
    db, host, auth, transport, interval, source=None, sink=None, counter=None
):
    # Commands already applied — acked or failed — whose status write did not
    # land. Retry the write, never the command: an accepted MQTT publish must
    # not be repeated (over MQTT or HTTP). Bounded and process-local, so a gap
    # spanning a restart can still re-apply (at-least-once across restarts).
    settled = OrderedDict()
    # Successful command status writes are counted here (issue #96).
    counter = counter or WriteCounter()
    last_transport = None
    # Readiness from the last command picked up, used only to word the
    # transport edge log (a retried settled doc may reuse it).
    selected = "http"

    def one_tick():
        nonlocal last_transport, selected

        for doc in pending_commands(db):
            last_transport, selected = _settle_command_doc(
                doc,
                db,
                settled,
                transport,
                host,
                auth,
                source,
                sink,
                counter,
                last_transport,
                selected,
            )

    run_loop("command", one_tick, lambda: _stop.wait(interval))


def schedule_loop(
    db,
    host,
    auth,
    transport,
    interval,
    reconcile_interval,
    sink,
    initial_delay=0,
    claims=None,
):
    """Mirror schedule/current into the firmware and publish the live window.

    ``sink`` is the run's :class:`StatusSink`: the firmware's active window
    reaches ``status/current.schedule`` only through its write policy (issue
    #95), never a write of this loop's own. ``claims`` (optional) is the run's
    claims holder and receives the same window dict, so a timer claim's reason
    can name the active schedule rule (#159) without a second ``/schedule/plan``
    fetch.
    """
    last_hash = None
    synced_event_rules = {}
    last_sync = None
    missing_logged = False
    malformed_logged = False
    if initial_delay:
        # Offset from the other pollers; only the first iteration is delayed.
        _stop.wait(initial_delay)

    def one_tick():
        nonlocal last_hash, synced_event_rules, last_sync
        nonlocal missing_logged, malformed_logged

        snapshot = db.collection("schedule").document("current").get()
        if not snapshot.exists:
            # Safety: a never-created schedule doc must not erase whatever
            # the charger already has (e.g. configured from its own UI).
            if not missing_logged:
                log("schedule/current missing; firmware schedule left untouched")
                missing_logged = True
        else:
            missing_logged = False
            normalized = normalize_schedule(snapshot.to_dict() or {})
            if normalized is None:
                # Malformed is not "disabled": leave the firmware untouched.
                if not malformed_logged:
                    log(
                        "schedule/current is malformed; "
                        "firmware schedule left untouched"
                    )
                    malformed_logged = True
            else:
                malformed_logged = False
                enabled, rules = normalized
                digest = schedule_hash(enabled, rules)
                events, desired_event_rules = schedule_events(rules if enabled else [])
                now = time.monotonic()
                changed = digest != last_hash
                due = (
                    changed
                    or last_sync is None
                    or now - last_sync >= reconcile_interval
                )
                if due:
                    try:
                        sync_schedule(transport, host, auth, events)
                    except (
                        CommandError,
                        requests.RequestException,
                        ValueError,
                    ) as exc:
                        log(f"schedule sync failed ({exc.__class__.__name__}: {exc})")
                    else:
                        last_hash = digest
                        last_sync = now
                        synced_event_rules = desired_event_rules

        # Publish the firmware's own view of the active window, mapped
        # through the last event set that actually synced -- on change
        # only (issue #95): the value feeds the sink's accumulated view
        # and a change arms its write-policy trigger, so the window
        # lands inside the status write it causes. The per-tick
        # republish is gone; an unchanged window costs zero writes.
        try:
            plan = _schedule_plan(transport, host, auth)
            window = schedule_state(plan, synced_event_rules)
            sink.note_schedule(window)
            if claims is not None:
                claims.note_schedule(window)
        except (CommandError, requests.RequestException, ValueError) as exc:
            log(f"schedule plan failed ({exc.__class__.__name__}: {exc})")

    run_loop("schedule", one_tick, lambda: _stop.wait(interval))


def _seed_notifications(doc):
    """Read the stored projection once: content, alert watermark, first observations.

    Returns ``(content, alerted, first_observed)``. ``content`` is None for an
    absent or unreadable document, so the first poll writes the whole projection;
    ``alerted`` (PR-7's watermark) and each advisory's ``first_observed`` survive
    a restart because they are seeded here, before the first poll. A read failure
    is a log line, never a crash: the loop must outlive a Firestore blip, and the
    first successful poll rewrites the document anyway.
    """
    try:
        snapshot = doc.get()
        data = snapshot.to_dict() if snapshot.exists else None
    except Exception as exc:
        log(f"notifications seed read failed ({exc.__class__.__name__}: {exc})")
        return None, {}, {}
    if not isinstance(data, dict):
        return None, {}, {}
    alerted = data.get("alerted")
    alerted = dict(alerted) if isinstance(alerted, dict) else {}
    first_observed = {}
    entries = data.get("advisories")
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        token = entry.get("counter_token")
        stamp = entry.get("first_observed")
        # Tolerate a hand-edited or older document: only a real epoch second and
        # a scalar token can key the watermark.
        if not isinstance(stamp, int) or isinstance(stamp, bool):
            continue
        if token is not None and not isinstance(token, (str, int, float)):
            continue
        first_observed[(entry.get("id"), token)] = stamp
    return {key: data.get(key) for key in CONTENT_FIELDS}, alerted, first_observed


def notifications_loop(
    db,
    host,
    auth,
    transport,
    interval,
    observations,
    *,
    notifier,
    initial_delay=0,
    counter=None,
    clock=time.time,
):
    """Poll the gateway's advisory ring; project ``status/notifications``.

    One tick is one ``GET /notifications``. The projection is compared with the
    last one written and only a content change reaches Firestore, so a steady
    state adds **zero** writes: ``checked_at`` records the observation that
    produced the last write, it is not a heartbeat (D8 -- bridge liveness stays
    ``status/current``'s freshness banner). The comparison is
    :func:`health.comparable` of the content, which drops each entry's moving
    ``last_seen`` (the gateway re-stamps it every ~5 s for every live advisory,
    so the raw content differs on every poll); the written document still
    carries the fresh ``last_seen`` whenever it is written.

    ``observations`` (:class:`health.LiveObservations`) supplies the live signals
    the classifier corroborates with: the counters, state and temperatures the
    status loop already fetched and the config view the config loop wrote. This
    loop never polls the charger for anything but the ring.

    A failed poll projects ``reachable: false`` and is written on its transition
    only. The merge write leaves the last known gates/counters/advisories in the
    document under that flag: a poll that failed must never look like "no
    faults". A 404 (endpoint absent) is recorded as ``source: "unsupported"``,
    and a 200 that is not the notification contract the same way.

    ``alerted`` (the alert watermark, D3) and each advisory's ``first_observed``
    are seeded from the stored document before the first poll, so a restart
    neither forgets a watermark nor re-stamps an observation -- which is exactly
    why a restart sends no alert for an advisory the previous run already
    announced, as long as that seed read succeeded. A failed seed read starts
    from an empty watermark, so that restart re-alerts each live critical
    advisory once.

    This loop is also the push site for that one alert (D9): a newly observed
    ``critical`` unacknowledged advisory gets one body, and the watermark that
    silences it is carried by the **same** write pass. A repeat poll or a failed
    write therefore cannot push twice: the watermark makes a repeat impossible
    whenever both the decision and the write complete. Delivery is at most once,
    so the loss side stays open -- a full notifier queue, or a crash between the
    write and the enqueue, loses that one push rather than repeating it.
    Watchdog and offline pushes are not this loop's.
    """
    doc = db.collection("status").document("notifications")
    counter = counter or WriteCounter()
    stored, alerted, first_observed = _seed_notifications(doc)
    last_stable = comparable(stored)
    if initial_delay:
        # Offset from the other pollers; only the first iteration is delayed.
        _stop.wait(initial_delay)

    def one_tick():
        nonlocal last_stable, first_observed, alerted

        checked_at = int(clock())
        alerts = []
        watermark = alerted
        try:
            resp = transport.get(
                f"{host.base}/notifications", auth=auth, timeout=HTTP_TIMEOUT
            )
            resp.raise_for_status()
        except requests.HTTPError as exc:
            # 404: the firmware has no such endpoint (an older gateway build).
            code = getattr(getattr(exc, "response", None), "status_code", None)
            log(f"notifications poll failed ({_offline_reason(exc)})")
            content = {
                "reachable": False,
                "source": "unsupported" if code == 404 else "http",
            }
        except InvalidChargerCredentials as exc:
            log(f"notifications poll skipped ({_offline_reason(exc)})")
            content = {"reachable": False, "source": "unusable-credentials"}
        except requests.RequestException as exc:
            log(f"notifications poll failed ({_offline_reason(exc)})")
            content = {"reachable": False, "source": "http"}
        else:
            try:
                payload = resp.json()
            except ValueError:
                # The charger answered, so this is not a transport failure: the
                # body is not the notification contract (a proxy or captive
                # portal in front of an older gateway, say).
                payload = None
            parsed = parse_notifications(payload)
            if parsed is None:
                log(
                    "notifications poll unsupported "
                    "(payload is not the notification contract)"
                )
                content = {"reachable": False, "source": "unsupported"}
            else:
                content, first_observed = project(
                    parsed,
                    observations.snapshot(),
                    first_observed,
                    checked_at,
                    alerted,
                )
                # The one alert (D9): one body per newly observed critical
                # unacknowledged advisory, decided from the projection and
                # written into it, so this pass's write is the watermark's
                # write. `alert_plan` also prunes keys whose advisory left the
                # ring, which keeps the map bounded.
                alerts, watermark = alert_plan(
                    content["advisories"], content["alerted"], checked_at
                )
                content["alerted"] = watermark
        stable = comparable(content)
        if stable == last_stable:
            return
        write = {
            **content,
            "checked_at": checked_at,
            "updated_at": firestore.SERVER_TIMESTAMP,
        }
        # A merge write deep-merges maps, so a key `alert_plan` pruned would
        # survive in the stored document for the life of the install: name each
        # departed key with the delete sentinel, which is the only way a merge
        # write drops one entry of a stored map. A map that empties outright
        # needs none -- an empty map replaces the stored value.
        if watermark:
            departed = {
                key: firestore.DELETE_FIELD for key in alerted if key not in watermark
            }
            if departed:
                write["alerted"] = {**watermark, **departed}
        try:
            counter.counted("health", doc.set, write, merge=True)
        except Exception as exc:
            # Keep the projection unwritten so the next poll retries it; the
            # loop already read the charger, so this is a stale write, not a
            # stale observation. The alerts stay unsent with it: their
            # watermark never landed, and the next poll re-decides them.
            log(f"notifications write failed ({exc.__class__.__name__}: {exc})")
        else:
            last_stable = stable
            alerted = watermark
            # Only now, with the watermark durable, may the pushes go out.
            for alert in alerts:
                notifier.enqueue(alert["body"])

    run_loop("notifications", one_tick, lambda: _stop.wait(interval))


def _seed_claims(doc):
    """Read the stored claims projection once: its content fields, or None.

    A restart seeds ``last_stable`` from the stored document, so a claims
    answer identical to the one the previous run wrote costs no write -- and
    a read failure is a log line, never a crash: the first successful poll
    rewrites the document anyway.
    """
    try:
        snapshot = doc.get()
        data = snapshot.to_dict() if snapshot.exists else None
    except Exception as exc:
        log(f"claims seed read failed ({exc.__class__.__name__}: {exc})")
        return None
    if not isinstance(data, dict):
        return None
    return {key: data.get(key) for key in CLAIMS_CONTENT_FIELDS}


def _unanswered_claims(source):
    """The content of a poll that produced no authoritative answer.

    ``reason: "unknown"`` is the answer itself (#159: unavailable target =>
    unknown, never a guess from retained evidence), so the failure
    transitions write it beside the source word; the merge leaves the last
    known winners in the document under it, exactly like the health loop's
    unreachable projection keeps its last gates.
    """
    return {"reachable": False, "source": source, "reason": "unknown"}


def claims_loop(
    db,
    host,
    auth,
    transport,
    observations,
    *,
    tracker=None,
    counter=None,
    clock=time.time,
    monotonic=time.monotonic,
    interval=CLAIMS_INTERVAL_SEC,
    debounce=CLAIMS_DEBOUNCE_SEC,
    tick=CLAIMS_TICK_SEC,
    initial_delay=0,
):
    """Fetch the gateway's claim arbitration; project ``status/claims``.

    One pass is one ``GET /claims/target``. Status observation sets
    ``observations.trigger`` only on a changed claims fact (such as
    ``claims_version`` or ``state``/``state_label``) or an outage/recovery
    edge, with ``debounce`` the
    floor between two fetches and ``interval`` the safety cadence that
    refreshes the document even if no trigger ever fires. Not a second
    poller: one loop, woken by the trigger flag. The debounce is
    trailing-edge: a trigger that lands inside the window stays armed, so
    the first tick after the window closes fetches -- a transition is
    answered within ``debounce`` plus one tick, never left for the next
    trigger or the safety cadence.

    The projection is compared with the last one written and only a content
    change reaches Firestore, so a steady charger adds **zero** writes; the
    comparison is :func:`claims.comparable`, which drops the write stamps and
    the boost countdown (a retained boost ticks its ``remaining`` down on its
    own). ``checked_at`` records the observation that produced the last
    write, it is not a heartbeat.

    A failed poll projects ``reason: "unknown"`` under ``reachable: false``
    and is written on its transition only. A 404 (firmware below 4.1.5, no
    such endpoint) is ``source: "unsupported"``, as is a 200 that is not the
    claims contract. ``tracker`` supplies the process's charger-online fact:
    a gateway that answers while the charger is flagged offline still cannot
    make a stale arbitration current.
    """
    doc = db.collection("status").document("claims")
    counter = counter or WriteCounter()
    stored = _seed_claims(doc)
    last_stable = claims_comparable(stored)
    # The detail keys the stored document carries, as of the last write (or
    # the seed). A loop-level baseline, not a view of ``last_stable``: a
    # failure write carries no ``detail`` (it deliberately leaves the last
    # known winners in the document), so deriving the baseline from
    # ``last_stable`` would lose it across every failure transition and the
    # recovery write could no longer name the departed keys.
    last_detail = stored.get("detail") if isinstance(stored, dict) else None
    last_fetch = None
    trigger = getattr(observations, "trigger", None)
    if initial_delay:
        # Offset from the other pollers; only the first iteration is delayed.
        _stop.wait(initial_delay)

    def one_tick():
        nonlocal last_stable, last_fetch, last_detail

        now = monotonic()
        since = None if last_fetch is None else now - last_fetch
        forced = trigger is not None and trigger.is_set()
        if since is not None and since < debounce:
            # Trailing-edge debounce: a trigger inside the window stays
            # armed, so the first tick past the window close fetches -- a
            # transition is answered within the debounce, never parked for
            # the next trigger or the safety cadence.
            return
        if not forced and since is not None and since < interval:
            return
        if trigger is not None:
            # Consume the trigger only as the fetch it woke begins: a wake
            # landing beside it either precedes the request (the fetch
            # reflects it) or re-arms the event for a later tick.
            trigger.clear()
        last_fetch = now

        checked_at = int(clock())
        try:
            resp = transport.get(
                f"{host.base}/claims/target", auth=auth, timeout=HTTP_TIMEOUT
            )
            resp.raise_for_status()
        except requests.HTTPError as exc:
            # 404: the firmware has no such endpoint (below 4.1.5).
            code = getattr(getattr(exc, "response", None), "status_code", None)
            log(f"claims poll failed ({_offline_reason(exc)})")
            content = _unanswered_claims("unsupported" if code == 404 else "http")
        except InvalidChargerCredentials as exc:
            log(f"claims poll skipped ({_offline_reason(exc)})")
            content = _unanswered_claims("unusable-credentials")
        except requests.RequestException as exc:
            log(f"claims poll failed ({_offline_reason(exc)})")
            content = _unanswered_claims("http")
        else:
            try:
                payload = resp.json()
            except ValueError:
                # The charger answered, so this is not a transport failure:
                # the body is not the claims contract.
                payload = None
            target = normalize_target(payload)
            if target is None:
                log("claims poll unsupported (payload is not the claims contract)")
                content = _unanswered_claims("unsupported")
            else:
                facts = observations.snapshot()
                if tracker is not None:
                    facts["charger_online"] = getattr(tracker, "charger_online", None)
                content = claims_project(target, facts)
        stable = claims_comparable(content)
        if stable == last_stable:
            return
        write = {
            **content,
            "checked_at": checked_at,
            "updated_at": firestore.SERVER_TIMESTAMP,
        }
        # A merge write deep-merges maps, so a detail key carried by the
        # previous reason would survive the transition in the stored
        # document -- evidence for a restriction that no longer explains
        # the reason, and (because the seed reads it back) one write per
        # restart that still cannot drop it. The same holds one level
        # down: a retained document that keeps its detail key but drops a
        # subkey (a limit that loses ``auto_release``) would keep the
        # stale leaf deep-merged for the life of the install. Name each
        # departed leaf -- top-level key or subkey -- with the delete
        # sentinel, the only way a merge write drops one entry of a
        # stored map. A map that empties outright needs none -- an
        # empty map replaces the stored value.
        detail = content.get("detail")
        previous = last_detail if isinstance(last_detail, dict) else None
        if detail and isinstance(previous, dict):
            departed = {}
            for key, old in previous.items():
                if key not in detail:
                    departed[key] = firestore.DELETE_FIELD
                elif isinstance(old, dict) and isinstance(detail[key], dict):
                    gone = {
                        sub: firestore.DELETE_FIELD
                        for sub in old
                        if sub not in detail[key]
                    }
                    if gone:
                        departed[key] = {**detail[key], **gone}
            if departed:
                write["detail"] = {**detail, **departed}
        try:
            counter.counted("claims", doc.set, write, merge=True)
        except Exception as exc:
            # Keep the projection unwritten so the next poll retries it.
            log(f"claims write failed ({exc.__class__.__name__}: {exc})")
        else:
            last_stable = stable
            # The baseline tracks the stored document. A write that carried
            # ``detail`` leaves the stored map equal to it (the sentinels
            # above delete the departed keys); a write with no ``detail``
            # key -- a failure transition -- leaves the stored map alone,
            # and so must the baseline.
            if detail is not None:
                last_detail = dict(detail)

    run_loop("claims", one_tick, lambda: _stop.wait(tick))


def _day_totals(db, sink, day):
    """Archive, pending and observed day kWh, under the sink's apply lock.

    Every accumulator mutation -- ``observe``, ``flush``, the shutdown drain
    -- runs under that lock (the sink owns it; this read-only gather borrows
    it, #161), so the history document read and the pending sum are taken
    inside one hold: outside it, a flush landing between the two would move
    its energy from pending to the document after the document was read, and
    the day's total would silently lose it. Reads only; a read failure is
    one journal line and None, never a crash -- the next tick retries.
    """
    try:
        with sink._lock:
            if _localnow().date().isoformat() != day:
                return None  # the evaluation date already rolled over
            snapshot = db.collection("history").document(day).get()
            data = snapshot.to_dict() if snapshot.exists else None
            archive = data.get("kwh") if isinstance(data, dict) else None
            archive_kwh = float(archive) if _is_number(archive) else 0.0
            pending_kwh = sink.tracker.history.pending_for_day(day)
            observed_kwh = sink.tracker.history.observed_for_day(day)
    except Exception as exc:
        log(f"day reconciliation read failed ({exc.__class__.__name__}: {exc})")
        return None
    return archive_kwh, pending_kwh, observed_kwh


def _month_totals(db, sink, now_local):
    """``(archive_kwh, pending_kwh)`` for the local month, under the apply lock.

    The month side of the #161 comparison: one documentId range query over
    ``history/{YYYY-MM-DD}`` (the month's first day inclusive to the next
    month's first day exclusive -- the same wall-clock keys the accumulator
    writes), plus every month day's still-pending energy, gathered in the
    same lock hold as the read for the same flush-race reason as
    :func:`_day_totals`. Reads only; a read failure is one journal line and
    None, never a crash -- the day's tick retries.

    Verified 2026-11-21 from the Pi against live Firestore (project
    chelevse) with ``pi/smoke_month_range.py`` (#208): the string-bound
    form merged in #207 is rejected by the server (``InvalidArgument:
    __key__ filter value must be a Key`` -- the Python SDK sends
    ``__name__`` string bounds verbatim; reference values are the
    documented requirement, googleapis/python-firestore#153), so the
    range passes ``DocumentReference`` bounds, byte-lexicographic on the
    id within the collection. That reference form returned exactly the
    month's documents (2026-10: 13 docs / 223.350 kWh, 2026-11: 21 docs /
    331.452 kWh, equal to an independent client-side control) with both
    bounds' inclusivity/exclusivity confirmed via ``history/2026-11-01``
    (upper exclusive, lower inclusive); re-run the smoke to re-verify.
    """
    month_start = now_local.date().replace(day=1)
    next_month = (
        month_start.replace(year=month_start.year + 1, month=1)
        if month_start.month == 12
        else month_start.replace(month=month_start.month + 1)
    )
    try:
        with sink._lock:
            history = db.collection("history")
            snapshots = (
                history.where(
                    filter=firestore.FieldFilter(
                        "__name__", ">=", history.document(month_start.isoformat())
                    )
                )
                .where(
                    filter=firestore.FieldFilter(
                        "__name__", "<", history.document(next_month.isoformat())
                    )
                )
                .stream()
            )
            archive_kwh = 0.0
            for snapshot in snapshots:
                data = snapshot.to_dict()
                kwh = data.get("kwh") if isinstance(data, dict) else None
                if _is_number(kwh):
                    archive_kwh += float(kwh)
            pending_kwh = 0.0
            day = month_start
            while day <= now_local.date():
                pending_kwh += sink.tracker.history.pending_for_day(day.isoformat())
                day += timedelta(days=1)
    except Exception as exc:
        log(f"month reconciliation read failed ({exc.__class__.__name__}: {exc})")
        return None
    return archive_kwh, pending_kwh


def reconcile_loop(
    db,
    sink,
    counter,
    reconciler,
    interval,
    *,
    initial_delay=0,
    sample_max_age=RECONCILE_SAMPLE_MAX_AGE_SEC,
    month_counter=None,
    month_reconciler=None,
    archive_reconciler=None,
):
    """Cross-check the archive against the charger's own meters (#161).

    One tick is one day evaluation plus (at most) one month evaluation: the
    day charger side is the latest validated ``total_day`` sample the
    status loop fed ``counter``, the bridge side is today's
    ``history/<day>.kwh`` plus the accumulator's still-pending energy for
    the day (:func:`_day_totals`); the month comparison rides the same tick
    **once per local day** (its bridge side is one documentId range query,
    :func:`_month_totals`, so the cadence bounds the reads) against the
    latest validated ``total_month`` sample from the same observation
    family (``month_counter``, fed by the same applied observations as the
    day counter). The tolerance, the episode rule, the unit-mismatch
    rejection and the warning-authority rules live in
    :class:`reconcile.DayReconciler`/:class:`reconcile.MonthReconciler`;
    this loop only gathers and journals. **Zero Firestore writes, ever** --
    reconciliation is read-only (#161's invariant); a repair, if one is ever
    wanted, is a human decision made on the journal's evidence, never an
    automatic correction or backfill.

    ``archive_reconciler`` (optional, #212 seam B) runs after the day and
    month comparisons on the same tick: the day-doc ↔ sessions-archive
    verdict pass, which reads only except for its own additive ``gap_wh``/
    ``recon_from`` disclosure writes (field paths it owns -- measurements
    are never rewritten). It runs even when the charger-counter seams are
    inactive (firmware below 4.2.2): it needs no period counters, only the
    tracker's applied observations and the archive.

    Each tick first feeds the day counter's boundary evidence (observed
    rollovers and non-resets) to ``reconciler.consider_evidence``: authority
    is evidence-driven, independent of whether an evaluation runs. The
    month reconciler consumes the same non-resets: a grant the evidence
    disproves falls for both periods, and the month counter's own boundary
    evidence beside them: a ``total_month`` that sails across its month
    line without resetting revokes and withholds the month's grant until
    that counter is observed resetting -- a cumulative month counter is an
    informational mismatch, not an endless false warning. A
    charger whose replies carry no period counters at all (firmware below
    4.2.2) makes the loop inactive after one informational line: nothing to
    reconcile, nothing to warn about. A rejected (implausible) sample
    suppresses the evaluation that would have compared it, so a corrupt
    reading can neither clear nor damn the day. So does a sample that
    predates local midnight (the month's: local month): an unreachable
    charger across a boundary leaves the counter holding the previous
    period's total, which cannot clear or damn the new one. And so does a
    sample older than ``sample_max_age`` (one feed interval, bounded by
    ``reconcile.covered_window_sec`` and shared by both counters). Even an
    admitted sample can hide a gap if the bridge grew after it: the day
    reconciler checks the bridge total at the sample's apply before it calls
    a day clean, or to distinguish actual day divergence from post-sample
    growth. A skew hold keeps the month slot open until a newer, eligible
    day/month pair yields a non-skew verdict. A regular tick that hits stale
    data, a period boundary or a skew hold gets one recovery tick on new,
    eligible samples for all owed comparisons, without fetching status or
    running the archive seam again.
    """
    inactive_logged = False
    month_done_day = None  # the local day the month was last compared for
    held_month_samples = {}
    owed_day = owed_month = False
    regular = True
    deadline = 0.0
    tick_samples = None
    recovery = None
    if initial_delay:
        # Offset from the pollers; only the first iteration is delayed, and
        # the first evaluation needs an applied observation behind it.
        _stop.wait(initial_delay)

    def in_period(observed, now, *, month=False):
        if month:
            return (observed.year, observed.month) == (now.year, now.month)
        return observed.date() == now.date()

    def eligible(sample, now, *, month=False):
        return (
            sample is not None
            and sample[2]
            and in_period(sample[1], now, month=month)
            and (now - sample[1]).total_seconds() <= sample_max_age
        )

    def paired(samples):
        (day_sample, day_id), (month_sample, month_id) = samples
        return (
            day_sample is not None
            and month_sample is not None
            and day_sample[1] == month_sample[1]
            and day_id is month_id
        )

    def seam_a_tick(compare_day, now, samples):
        nonlocal inactive_logged, month_done_day, owed_day, owed_month

        if not counter.fed:
            # No status observation has applied yet (a startup race): stay
            # quiet rather than declaring a firmware that has not spoken.
            return
        # Boundary evidence first (#161 PR-2): each observed rollover or
        # non-reset is judged exactly once, whether or not an evaluation
        # runs this tick. The month rides the day's non-resets: a counter
        # that stopped resetting disproves the shared clock for both
        # periods, so a month grant one contradicts falls here too,
        # before the month's next comparison. The month counter's own
        # boundary evidence follows beside it: a total_month that sails
        # across its month line is not measuring this month, so its
        # non-reset revokes and withholds the month's grant until the
        # counter is observed resetting there.
        reconciler.consider_evidence(counter.rollovers, counter.non_resets)
        if month_reconciler is not None:
            month_reconciler.consider_evidence(counter.rollovers, counter.non_resets)
            if month_counter is not None:
                month_reconciler.consider_month_evidence(
                    month_counter.rollovers, month_counter.non_resets
                )
        if not counter.present:
            if not inactive_logged:
                log(
                    "day reconciliation inactive: the charger reports no "
                    "total_day period counter (firmware below 4.2.2?); "
                    "nothing to reconcile"
                )
                inactive_logged = True
            return
        (day_sample, _), (month_sample, _) = samples
        day = now.date().isoformat()

        # -- the day comparison -------------------------------------------
        day_result = None
        charger_observed = None
        if compare_day and day_sample is not None and day_sample[2]:
            # A usable sample: None or a just-rejected one means comparing
            # it would reconcile corruption.
            charger_kwh, charger_observed, _, bridge_checkpoint = day_sample
            if not eligible(day_sample, now):
                # Old-period totals cannot be compared, even if still fresh.
                owed_day = True
            else:
                totals = _day_totals(db, sink, day)
                if totals is not None:
                    day_result = reconciler.evaluate(
                        day=day,
                        now_local=now,
                        archive_kwh=totals[0],
                        pending_kwh=totals[1],
                        charger_kwh=charger_kwh,
                        charger_observed_local=charger_observed,
                        bridge_growth_kwh=totals[2] - bridge_checkpoint,
                    )

        # -- the month comparison (once per local day) --------------------
        if day_result is DayVerdict.HELD_FOR_SKEW:
            owed_day = True
        if month_counter is None or month_reconciler is None:
            return
        if day_result is DayVerdict.HELD_FOR_SKEW:
            held_month_samples[day] = charger_observed
            owed_month = month_done_day != day and month_counter.present
            return
        if day_result == "clean":
            # The month's authority gate (#161): one clean day comparison
            # proves the shared semantics; the grant itself is idempotent.
            month_reconciler.note_clean_day(now)
        if month_done_day == day or not month_counter.fed:
            return
        if not month_counter.present:
            return  # no total_month at all: a firmware the day line covers
        held_at = held_month_samples.get(day)
        if month_sample is None or not month_sample[2]:
            if held_at is not None:
                owed_day = owed_month = True
            return
        month_kwh, month_observed = month_sample[0], month_sample[1]
        if not eligible(month_sample, now, month=True):
            owed_month = True
            owed_day |= held_at is not None
            return
        if held_at is not None and (
            day_result in (None, "rejected")
            or not paired(samples)
            or month_observed <= held_at
        ):
            owed_day = owed_month = True
            return
        month_totals = _month_totals(db, sink, now)
        if month_totals is None:
            return
        month_result = month_reconciler.evaluate(
            day=f"{now:%Y-%m}",
            now_local=now,
            archive_kwh=month_totals[0],
            pending_kwh=month_totals[1],
            charger_kwh=month_kwh,
            charger_observed_local=month_observed,
        )
        if month_result is DayVerdict.HELD_FOR_SKEW:
            held_month_samples[day] = month_observed
            owed_day = owed_month = True
        else:
            held_month_samples.pop(day, None)
            month_done_day = day

    def one_tick():
        nonlocal deadline, owed_day, owed_month, tick_samples
        compare_day = regular or owed_day
        owed_day = owed_month = False
        if regular:
            deadline = time.monotonic() + interval
            tick_samples = sink.period_samples(counter, month_counter)
            now, samples = _localnow(), tick_samples
        else:
            now, samples = recovery
        seam_a_tick(compare_day, now, samples)
        # Seam B stays on the regular cadence, even if seam A is inactive.
        if regular and archive_reconciler is not None:
            archive_reconciler.tick(_localnow(), sink)

    def wait():
        nonlocal regular, recovery
        if regular and (owed_day or owed_month):
            # Watch the in-memory samples only while owed. Status is still
            # fed by the existing scheduler; a discarded reply can't wake
            # this pass, and even another miss can't rearm it.
            while not _stop.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                samples = sink.period_samples(counter, month_counter)
                now = _localnow()
                (day_sample, _), (month_sample, _) = samples
                held_at = held_month_samples.get(now.date().isoformat())
                if (
                    (not owed_day or (
                        samples[0] != tick_samples[0] and eligible(day_sample, now)
                    ))
                    and (not owed_month or (
                        samples[1] != tick_samples[1] and eligible(month_sample, now, month=True)
                    ))
                    and (not (owed_day and owed_month) or paired(samples))
                    and (held_at is None or not owed_month or month_sample[1] > held_at)
                    and time.monotonic() < deadline
                ):
                    recovery = now, samples
                    regular = False
                    return
                _stop.wait(min(MQTT_TICK_SEC, remaining))
        regular = True
        remaining = deadline - time.monotonic()
        if remaining > 0 and not _stop.is_set():
            _stop.wait(remaining)

    run_loop("reconcile", one_tick, wait)


def run(
    db,
    host,
    auth,
    intervals,
    transport,
    watchdog_config,
    mqtt=None,
    bootstrap=DEFAULT_CHARGER_HOST,
    write_policy=None,
    history=None,
    reconcile=None,
):
    """Start the pollers; blocks on the command loop until the stop event.

    Every loop gets the same ``transport``: one Session and one bounded
    keep-alive pool per process. With ``mqtt`` (an enabled MqttConfig) the
    source is started and its snapshots are applied on their own worker; the
    status and config loops then reconcile instead of polling.

    ``host`` is the one charger-address holder every loop reads per request, so
    ``settings_loop`` can swap it live. ``bootstrap`` is the env address that
    refresh reverts to when the app clears the setting. ``write_policy`` is the
    validated WritePolicyConfig from env; the sink owns the WritePolicy itself
    and with it every ``status/current`` write (issue #93). ``history`` is the
    validated HistoryConfig (issue #94): the tracker's accumulator flushes
    history/<day> on its cadence and on the shutdown drain below. ``reconcile``
    is the validated ReconcileConfig (#161): its loop cross-checks
    ``history/<day>`` against the charger's ``total_day`` on the given
    cadence (zero disables it) and the month's documents against
    ``total_month`` once per local day, and the sessions archive against the
    day documents per day (seam B, #212: verdicts land only on the
    reconciler's own ``gap_wh`` disclosure field), and is joined, bounded,
    before the shutdown drain --
    its gather shares the sink's apply lock with the drain. One
    :class:`WriteCounter` (issue #96) is built here and threaded through
    every write site, ``status/health`` and the status loop's summary tick,
    so the journal's counts cover the whole process.
    """
    (
        status_interval,
        config_interval,
        schedule_interval,
        reconcile_interval,
        command_interval,
        settings_interval,
        notifications_interval,
    ) = intervals
    # The process's one write counter (issue #96): every write site records
    # here, ``status/health``'s transition writes expose the rolling count,
    # and the status loop logs the hourly summary. Built once, threaded
    # everywhere, so the totals are the process's.
    counter = WriteCounter()
    # The live observations the health poll classifies against (D6): fed by the
    # status and config loops, read by the notifications loop -- no extra charger
    # GET and no new ``status/current`` field.
    observations = LiveObservations()
    # The claims facts (#159): the same holder pattern, fed by the status,
    # schedule and MQTT loops, read by the claims loop beside its own fetch.
    claims = ClaimsObservations()
    # The day reconciler's two halves (#161): the charger-side sample stream
    # (fed by the status loop's applied observations) and the comparison
    # state (divergence episodes, warning authority). The month comparison
    # (PR-2) adds one counter stream of its own -- total_month from the same
    # observations -- and its reconciler, whose warning authority is the day
    # comparison's one clean evaluation. Seam B (#212 PR-3) adds the archive
    # reconciler and the session-basis tracker that feeds it: the day-doc ↔
    # sessions-archive verdicts, whose only writes are its own additive
    # gap_wh/recon_from disclosure fields.
    day_counters = ChargerDayCounter()
    day_reconciler = DayReconciler()
    month_counters = ChargerDayCounter(period="month")
    month_reconciler = MonthReconciler()
    archive_reconciler = ArchiveReconciler(db, counter=counter)
    tracker = SessionBasisTracker(
        db,
        history=HistoryAccumulator(
            db, flush_sec=(history or HistoryConfig()).flush_sec, counter=counter
        ),
        counter=counter,
        basis=archive_reconciler.basis,
    )
    tracker.seed()
    notifier = Notifier(db, counter=counter)

    source = None
    snapshots = None
    config_event = None
    mqtt_status_args = None
    if mqtt is not None and mqtt.enabled:
        # Telemetry slots plus the reserved edge backlog: a blocked worker must
        # not lose a session edge to queue capacity.
        snapshots = queue.Queue(maxsize=MQTT_PENDING_QUEUE)
        config_event = threading.Event()
        source = MqttSource(
            host=mqtt.host,
            port=mqtt.port,
            topic=mqtt.topic,
            user=mqtt.user,
            password=mqtt.password,
            client_id=mqtt.client_id,
            announce_topic=mqtt.announce_topic,
            on_status=lambda record: enqueue_latest(snapshots, record),
            on_config_version=lambda _version: config_event.set(),
            on_evidence=claims.note_evidence,
            log=log,
            on_publish=lambda topic: transport.counts.record(f"MQTT publish {topic}"),
        )
    # Built after the source: the watchdog needs its link and presence for health.
    watchdog = Watchdog(
        db,
        host,
        auth,
        transport,
        notifier,
        watchdog_config,
        mqtt=source,
        counter=counter,
    )
    sink = StatusSink(
        db,
        tracker,
        notifier,
        arrivals=source.arrival_generation if source is not None else None,
        policy=WritePolicy(write_policy),
        counter=counter,
        day_close=DayClosePublisher(db, counter=counter, localnow=_localnow),
    )
    if source is not None:
        mqtt_status_args = (sink, snapshots, claims)

    status_args = (
        db,
        host,
        auth,
        transport,
        status_interval,
        tracker,
        notifier,
        watchdog,
        source,
        mqtt.reconcile_sec if source is not None else MQTT_RECONCILE_SEC,
        sink,
    )
    threading.Thread(
        target=status_loop,
        args=status_args,
        kwargs={
            "observations": observations,
            "claims": claims,
            "day_counters": day_counters,
            "month_counters": month_counters,
        },
        daemon=True,
    ).start()
    config_args = (
        db,
        host,
        auth,
        transport,
        config_interval,
        CONFIG_INITIAL_DELAY,
        source,
        config_event,
    )
    # ``counter`` binds by keyword: it follows defaulted parameters (``tick``
    # among them), and the positional form once landed it in ``tick`` — a
    # WriteCounter where seconds belong, fatal to the MQTT-mode tail wait.
    threading.Thread(
        target=config_loop,
        args=config_args,
        kwargs={"counter": counter, "observations": observations},
        daemon=True,
    ).start()
    settings_args = (db, host, bootstrap, settings_interval)
    threading.Thread(target=settings_loop, args=settings_args, daemon=True).start()
    schedule_args = (
        db,
        host,
        auth,
        transport,
        schedule_interval,
        reconcile_interval,
        sink,
        SCHEDULE_INITIAL_DELAY,
    )
    threading.Thread(
        target=schedule_loop,
        args=schedule_args,
        kwargs={"claims": claims},
        daemon=True,
    ).start()
    notifications_args = (
        db,
        host,
        auth,
        transport,
        notifications_interval,
        observations,
    )
    # ``notifier`` binds by keyword: it is keyword-only, after the defaulted
    # parameters, so a future caller adding a positional argument cannot land it
    # in ``initial_delay`` and lose the first push (the ``config_loop`` lesson).
    threading.Thread(
        target=notifications_loop,
        args=notifications_args,
        kwargs={
            "notifier": notifier,
            "initial_delay": NOTIFICATIONS_INITIAL_DELAY,
            "counter": counter,
        },
        daemon=True,
    ).start()
    claims_thread_args = (db, host, auth, transport, claims)
    # ``tracker`` binds by keyword: the claims loop derives its offline
    # precedence from the tracker's own online fact.
    threading.Thread(
        target=claims_loop,
        args=claims_thread_args,
        kwargs={
            "tracker": tracker,
            "counter": counter,
            "initial_delay": CLAIMS_INITIAL_DELAY,
        },
        daemon=True,
    ).start()
    # The day reconciler (#161): hourly by default, RECONCILE_INTERVAL=0
    # leaves it out entirely. Started after the sink exists (its gather
    # borrows the sink's apply lock) and joined before the shutdown drain.
    # The sample freshness window is one interval of the live feed
    # cadence -- MQTT mode feeds the day counter at the HTTP reconcile
    # cadence, plain polling at the status cadence -- up to the hard age
    # cap (reconcile.covered_window_sec).
    reconcile_conf = reconcile or ReconcileConfig()
    reconcile_feed_sec = mqtt.reconcile_sec if source is not None else status_interval
    reconcile_thread = None
    if reconcile_conf.interval > 0:
        reconcile_thread = threading.Thread(
            target=reconcile_loop,
            args=(db, sink, day_counters, day_reconciler, reconcile_conf.interval),
            kwargs={
                "initial_delay": RECONCILE_INITIAL_DELAY,
                "sample_max_age": covered_window_sec(reconcile_feed_sec),
                "month_counter": month_counters,
                "month_reconciler": month_reconciler,
                "archive_reconciler": archive_reconciler,
            },
            daemon=True,
        )
        reconcile_thread.start()
    if mqtt_status_args is not None:
        threading.Thread(
            target=mqtt_status_loop, args=mqtt_status_args, daemon=True
        ).start()
        source.start()
    command_loop(db, host, auth, transport, command_interval, source, sink, counter)
    if source is not None:
        source.stop()
    if reconcile_thread is not None:
        # The reconciler never writes, but its gather holds the sink's apply
        # lock: join it (bounded) before the history drain takes the same
        # lock, so a last evaluation cannot straddle the drain.
        reconcile_thread.join(timeout=RECONCILE_JOIN_SEC)
    # With the command loop down, try pending meter and session writes
    # within the remaining stop budget before checking close.
    # The sink lock serializes all three with still-running daemon threads.
    # A failed drain is logged; whatever remains pending is lost on exit.
    # One apply-lock hold orders the meter flush, session checkpoint/retries,
    # and day-close check within the shared systemd stop budget.
    sink.drain_history(started_at=_stop_requested_at)


def main():
    if ENV_FILE_PROBLEM and "INVOCATION_ID" not in os.environ:
        log(f"warning: {ENV_FILE_PROBLEM}")
    user = cfg("CHARGER_USER")
    auth = (user, cfg("CHARGER_PASS", "")) if user is not None else None  # blank OK
    try:
        status_interval = float(cfg("STATUS_INTERVAL") or 10)
        config_interval = float(cfg("CONFIG_INTERVAL") or 60)
        schedule_interval = float(cfg("SCHEDULE_INTERVAL") or 60)
        reconcile_interval = float(cfg("SCHEDULE_RECONCILE_INTERVAL") or 300)
        command_interval = float(cfg("COMMAND_INTERVAL") or 5)
        settings_interval = float(cfg("SETTINGS_INTERVAL") or 60)
        notifications_interval = float(cfg("NOTIFICATIONS_INTERVAL") or 300)
    except ValueError:
        sys.exit(
            "STATUS_INTERVAL, CONFIG_INTERVAL, SCHEDULE_INTERVAL, "
            "SCHEDULE_RECONCILE_INTERVAL, COMMAND_INTERVAL, SETTINGS_INTERVAL and "
            "NOTIFICATIONS_INTERVAL must be numbers."
        )
    write_policy = write_policy_config_or_exit()
    history = history_config_or_exit()
    reconcile = reconcile_config_or_exit()

    try:
        db = init_firestore()
    except RuntimeError as exc:
        sys.exit(str(exc))

    bootstrap = cfg("CHARGER_HOST", DEFAULT_CHARGER_HOST if auth is None else None)
    if auth is not None and _normalize_charger_host(bootstrap, strict=True) is None:
        sys.exit("CHARGER_HOST must be a bare hostname or IPv4 address when CHARGER_USER is set.")
    host = seed_host(db, bootstrap, pinned=auth is not None)

    watchdog = watchdog_config_or_exit()
    mqtt = mqtt_config_or_exit()

    def stop(signum, _frame):
        global _stop_requested_at
        if _stop_requested_at is None:
            _stop_requested_at = time.monotonic()
        log(f"received signal {signum}, stopping")
        _stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop)

    log(
        f"bridge started: {host.base}, polls {status_interval:g}s/"
        f"{config_interval:g}s/{schedule_interval:g}s/{command_interval:g}s, "
        f"schedule reconcile {reconcile_interval:g}s, "
        f"settings {settings_interval:g}s, "
        f"notifications {notifications_interval:g}s, "
        f"status writes gap >={write_policy.min_gap:g}s, "
        f"heartbeats {write_policy.charging_heartbeat:g}s charging/"
        f"{write_policy.idle_heartbeat:g}s idle, "
        f"history flush {history.flush_sec:g}s charging"
    )
    if auth is not None:
        log(f"charger authentication: enabled (user {user!r})")
    else:
        log("charger authentication: disabled")
    log(
        f"watchdog: enabled={watchdog.enabled} failures={watchdog.threshold} "
        f"auto_restart={watchdog.auto_restart} "
        f"cooldown={watchdog.cooldown:g}s cap={watchdog.max_per_hour}/h "
        f"restart_while_charging={watchdog.restart_while_charging}"
    )
    if mqtt.enabled:
        # Host/topic only: the broker password never reaches the journal.
        log(
            f"mqtt: enabled host={mqtt.host}:{mqtt.port} topic={mqtt.topic} "
            f"announce={mqtt.announce_topic} "
            f"reconcile={mqtt.reconcile_sec:g}s client_id={mqtt.client_id} "
            f"user={'set' if mqtt.user else 'none'}"
        )
    else:
        log("mqtt: disabled (HTTP status polling)")
    if reconcile.interval > 0:
        log(
            f"day reconciliation: every {reconcile.interval:g}s against the "
            f"charger's total_day (reads only)"
        )
        log(
            "sessions-archive reconciliation: per-day verdicts on the same "
            "cadence (gap_wh disclosure writes only)"
        )
    else:
        log("day reconciliation: disabled (RECONCILE_INTERVAL=0)")
    intervals = (
        status_interval,
        config_interval,
        schedule_interval,
        reconcile_interval,
        command_interval,
        settings_interval,
        notifications_interval,
    )
    run(
        db,
        host,
        auth,
        intervals,
        ChargerTransport(make_charger_session()),
        watchdog,
        mqtt,
        bootstrap,
        write_policy=write_policy,
        history=history,
        reconcile=reconcile,
    )
    log("bridge stopped")


if __name__ == "__main__":
    # Script mode ("python pi/bridge.py"): expose this module as "bridge" so
    # the extracted modules' call-time seams resolve here, not to a second
    # copy of this file.
    sys.modules.setdefault("bridge", sys.modules[__name__])
    main()
