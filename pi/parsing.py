"""Charger status parsing and interval arithmetic.

Extracted from ``bridge.py`` (behavior-preserving move): ``CommandError``,
the ``/status`` JSON parsers (full and partial MQTT snapshot), the numeric
coercion helpers, and the charging-interval clock/step-allowance arithmetic
the session tracker attributes energy with.
"""

import math
import time

from firebase_admin import firestore


STATE_LABELS = {
    1: "ready",
    2: "connected",
    3: "charging",
    254: "sleeping",
    255: "disabled",
}
# Plausibility ceiling for one interval-attribution step, as a power: a step can
# only carry the energy the charger could have delivered in the time that passed
# between the two readings. The charger's own ceiling is 48 A (MAX_AMPS) at ~240 V
# ≈ 11.5 kW, so 25 kW is more than twice what it can draw and still rejects a
# corrupt counter jump; using power × elapsed time (rather than a fixed Wh cap)
# keeps a legitimate step after a long outage — 20 kWh is ~1.7 h of full-power
# charging, not an impossible instant jump. The floor absorbs sub-second gaps and
# clock resolution so two ticks that land together cannot reject a real step.
MAX_INTERVAL_POWER_W = 25000.0
INTERVAL_STEP_FLOOR_WH = 50.0
DELIVERABLE_HEADROOM = 1.25


class CommandError(ValueError):
    """Command document cannot be applied to the charger.

    ``transport`` names the path that produced the failure (``"mqtt"`` or
    ``"http"``), so the command document can record it. It is None when the
    failure was decided before a transport was chosen.
    """

    def __init__(self, message, transport=None):
        super().__init__(message)
        self.transport = transport


def _state_label(state, manual_override):
    """Raw EVSE state code -> the label the web renders.

    ``STATE_LABELS`` carries the plain mapping; the one state it cannot express
    alone is 254. Firmware 8.2.3 realises a user Stop (``pause``) as ``state
    254`` **with** ``manual_override 1``, while a genuinely sleeping charger is
    the same ``254`` with ``manual_override 0``. ``manual_override`` exists in
    the raw ``/status`` reply but never in the curated document, so the label is
    derived here — the web has no second source to disambiguate with.

    A ``manual_override`` that is not the integer 1 (absent, 0, a non-numeric
    string) leaves the state sleeping rather than guessing: the override field
    is the only signal, so its absence means "no evidence of a Stop".
    """
    if state == 254 and as_int(manual_override) == 1:
        return "stopped"
    return STATE_LABELS.get(state, "unknown")


class _InvalidStatusResponse(ValueError):
    """A 2xx status reply with an unusable body, not a transport failure."""

    def __init__(self, message, *, retryable=False):
        super().__init__(message)
        self.retryable = retryable


def _finite_status_number(value):
    return _is_number(value) and (isinstance(value, int) or math.isfinite(value))


def parse_status(data):
    """Validate an HTTP /status object before using it as credential evidence."""
    if not isinstance(data, dict):
        raise _InvalidStatusResponse("status response is not a JSON object")
    if type(data.get("state")) is not int:
        raise _InvalidStatusResponse("status response has no integer state")
    for key in _NUMERIC_STATUS_FIELDS:
        value = data.get(key)
        if value is None or (key in _STATUS_SENSORS and value is False):
            continue
        if not _finite_status_number(value):
            raise _InvalidStatusResponse(f"status response has invalid {key}")
    for key in ("manual_override", "max_current", "nogndcount", "gfcicount", "stuckcount", "claims_version"):
        value = data.get(key)
        if value is not None and not (isinstance(value, str) or _finite_status_number(value)):
            raise _InvalidStatusResponse(f"status response has invalid {key}")
    for key in ("rapi_connected", "evse_connected"):
        value = data.get(key)
        if value is not None and not isinstance(value, bool) and value not in (0, 1):
            raise _InvalidStatusResponse(f"status response has invalid {key}")
    if data.get("status") is not None and not isinstance(data["status"], str):
        raise _InvalidStatusResponse("status response has invalid status")
    try:
        return _project_status(data)
    except OverflowError:
        raise _InvalidStatusResponse("status response contains an out-of-range number") from None


def _project_status(data):
    """Project status fields shared by the full HTTP and partial MQTT paths.

    The per-sensor ``temp1``-``temp3`` readings are parsed here for the health
    observations path only (``LiveObservations.note_status`` -> the
    ``thermal.high_temp`` corroboration gate, #159's plan amendment): the status
    sink drops them before anything reaches ``status/current``, and the
    tile-only average ``temp_c`` is not computed at all. ``_sensor_temp`` keeps
    the absent-sensor sentinels (0/``false``/negative -> None) so the gate never
    sees a phantom reading.

    The ``total_day``/``total_month`` period counters are parsed the same way
    for the day-reconciliation path only (#161, `pi/reconcile.py`): the status
    sink drops them beside the temps, so they never reach ``status/current``.
    """
    state = data.get("state")
    return {
        "state": state,
        "state_label": _state_label(state, data.get("manual_override")),
        "amp": _amps(data.get("amp")),
        "voltage": data.get("voltage"),
        "power": data.get("power"),
        "session_energy": data.get("session_energy"),
        "total_energy": data.get("total_energy"),
        "elapsed": data.get("elapsed"),
        "vehicle": data.get("vehicle"),
        "temp1": _sensor_temp(data.get("temp1")),
        "temp2": _sensor_temp(data.get("temp2")),
        "temp3": _sensor_temp(data.get("temp3")),
        "total_day": _period_counter(data.get("total_day")),
        "total_month": _period_counter(data.get("total_month")),
        "pilot": _pilot(data.get("pilot")),
        "charger_online": True,
        "updated_at": firestore.SERVER_TIMESTAMP,
    }


# parse_status outputs that keep the raw key's name. The per-sensor temps are
# deliberately absent: a snapshot never carries them into the write path (the
# health gate reads them from the full parse, not from snapshots). So are the
# period counters (#161): the day reconciler is fed by the status loop's
# applied observations, never by an MQTT partial.
_SNAPSHOT_FIELDS = (
    "state",
    "amp",
    "voltage",
    "power",
    "session_energy",
    "total_energy",
    "elapsed",
    "vehicle",
    "pilot",
)
_STATUS_SENSORS = ("temp1", "temp2", "temp3")
_NUMERIC_STATUS_FIELDS = _SNAPSHOT_FIELDS + _STATUS_SENSORS + (
    "total_day", "total_month", "uptime", "comm_sent", "comm_success",
)


def parse_snapshot(data):
    """parse_status for an MQTT snapshot, which may carry only changed fields.

    A snapshot is the last ``/status`` seed merged with the fields of one
    burst, so before that seed it holds only what changed (``{"amp": …}``).
    Parsing it as a full reply would merge ``None`` over every field the burst
    did not carry, so only the fields the snapshot actually has are emitted.
    ``charger_online`` and ``updated_at`` are transport facts — a snapshot
    proves the charger is publishing — and are always set.

    ``manual_override`` rides the merged data the same way (from the seed, or
    from the retained override document the source maps onto it) and only
    feeds the label: it is never an emitted field, so the curated document
    keeps no second source of the 254 disambiguation — the label is the one
    derived fact, from the firmware's own override state.
    """
    fields = _project_status(data)
    parsed = {
        "charger_online": fields["charger_online"],
        "updated_at": fields["updated_at"],
    }
    for key in _SNAPSHOT_FIELDS:
        if key in data:
            parsed[key] = fields[key]
    if "state" in data:
        parsed["state_label"] = fields["state_label"]
    return parsed


def parse_fault_counters(data):
    """The latched ``$GF`` fault counters of a ``/status`` reply.

    Absent or mistyped counters are None (unknown), never 0: a zero is a record
    that no trip happened, and the health projection must not invent one.
    """
    data = data if isinstance(data, dict) else {}
    return {
        name: as_int(data.get(name))
        for name in ("nogndcount", "gfcicount", "stuckcount")
    }


def parse_notifications(data):
    """The ``/notifications`` ring, normalized for the health projection.

    Returns the live advisories, or None when the payload is not that contract
    at all -- a non-object body or no ``notifications`` list -- which the caller
    records as unsupported rather than raising.

    Every field is tolerated: an entry that is not an object, or has no string
    ``id``, is dropped (there is nothing to key it on). ``category`` and
    ``severity`` are copied verbatim -- the firmware's rating is the only
    severity there is -- and ``sticky`` is renamed ``firmware_sticky`` because it
    is a literal per-rule constant, never a liveness signal. ``acked`` defaults
    to False and the two epoch fields coerce to int or None.
    """
    if not isinstance(data, dict):
        return None
    entries = data.get("notifications")
    if not isinstance(entries, list):
        return None
    parsed = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            continue
        if not entry["id"]:
            continue
        parsed.append(
            {
                "id": entry["id"],
                "category": (
                    entry.get("category")
                    if isinstance(entry.get("category"), str)
                    else None
                ),
                "severity": (
                    entry.get("severity")
                    if isinstance(entry.get("severity"), str)
                    else None
                ),
                "firmware_sticky": entry.get("sticky") is True,
                "acked": entry.get("acked") is True,
                "first_seen": as_int(entry.get("first_seen")),
                "last_seen": as_int(entry.get("last_seen")),
            }
        )
    return parsed


def _is_number(value):
    """True for int/float but not bool (bool is a subclass of int)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def as_int(value):
    """int(value) for numeric-ish input, else None (never raises).

    The one numeric coercion in ``pi/``: ``transport`` imports it from here.
    The raw ``/status`` reply may carry a number as a string, and a bool is not
    a number.
    """
    if isinstance(value, bool):
        return None
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        # OverflowError: json.loads accepts ``Infinity``/``1e999`` as float
        # inf, and int(inf) overflows rather than failing to coerce.
        return None
    # Firestore stores every integer as int64 and rejects an out-of-range
    # value while building the write, before any RPC: a coerced number
    # beyond that range (e.g. a firmware arithmetic slip's UINT64_MAX
    # "no limit" sentinel) is absent, never carried into a projection.
    if not -(2**63) <= result <= 2**63 - 1:
        return None
    return result


def _sensor_temp(value):
    """Raw tenths-of-°C reading -> °C, or None for absent-sensor sentinels.

    Kept for the health observations path only (``thermal.high_temp``
    corroboration): the values never reach ``status/current``.
    """
    if _is_number(value) and value > 0:
        return round(value / 10, 1)
    return None


def _period_counter(value):
    """One full-precision kWh period counter, or None when unusable.

    The gateway firmware's ``total_day``/``total_month`` counters (>= 4.2.2;
    this charger runs 8.2.3) are already kWh with no unit coercion to do.
    Anything but a finite non-negative number is absent -- older firmware
    omits the keys entirely, and a bool is not a number. Kept for the
    day-reconciliation path only (#161): the sink drops these fields before
    anything reaches ``status/current``, exactly like the sensor temps.
    """
    if _is_number(value) and value >= 0 and math.isfinite(value):
        return float(value)
    return None


def _amps(value):
    """OpenEVSE reports charge current in milliamps; the contract is amps."""
    if _is_number(value) and value >= 0:
        return round(value / 1000, 2)
    return None


def _pilot(value):
    """Pilot setpoint in amps, or None when the charger reports nothing."""
    if _is_number(value) and value >= 0:
        return value
    return None


def _interval_clock():
    """Seconds on the clock the charging-interval gap is measured with.

    ``CLOCK_BOOTTIME`` advances across suspend, which is what the gap needs:
    ``time.monotonic()`` stops while the Pi sleeps, so a charge that suspends
    mid-session would report a shorter gap than the time actually elapsed and
    the time-aware step allowance could judge a legitimate step impossible.
    Linux provides it; the monotonic fallback keeps every other platform (and a
    test run without the constant) working, simply excluding suspend there.
    """
    if hasattr(time, "CLOCK_BOOTTIME"):
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    return time.monotonic()


def _interval_step_allowance(gap, power_w=None):
    """Energy deliverable in ``gap`` seconds at the optional capability.

    Capability gets supply/current headroom, capped by the generic limit
    used when it is unknown. The floor covers sampling jitter and rounding.
    Callers pass only a measured gap: an unknown one has nothing to judge.
    """
    if not _is_number(gap) or gap <= 0:
        return INTERVAL_STEP_FLOOR_WH
    ceiling = MAX_INTERVAL_POWER_W if power_w is None else min(
        MAX_INTERVAL_POWER_W, DELIVERABLE_HEADROOM * power_w
    )
    return ceiling * float(gap) / 3600.0 + INTERVAL_STEP_FLOOR_WH


def _gap_seconds(gap):
    """The observation gap for a journal line."""
    if not _is_number(gap) or gap < 0:
        return "no earlier reading"
    return f"{float(gap):.0f} s"
