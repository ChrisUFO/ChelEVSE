"""The charger's address and shared HTTP session (issue #54).

Extracted from ``bridge.py`` (behavior-preserving move): the host grammar and
the runtime-swappable ``ChargerHost``, the startup seed that picks the address
(local-only with auth; otherwise app settings over the env bootstrap), and the
one pooled keep-alive session every charger request runs on. ``HTTP_TIMEOUT`` lives here with the session:
it is the per-request bound every charger-HTTP caller shares.
"""

import re
import threading
from ipaddress import IPv4Address

import requests


def log(message):
    # seam: tests patch bridge.log (PLAN.md facade rule)
    import bridge  # lazy, call-time only
    return bridge.log(message)



HTTP_TIMEOUT = (2, 8)  # connect, read (seconds)
# --- Charger address (issue #54) -------------------------------------------
# Without Basic auth, the charger's address is app-managed:
# ``settings/current.charger_host`` wins over ``CHARGER_HOST``, and
# ``settings_loop`` applies a change without a restart. The grammar below is
# based on the app validator and Firestore rules. Only pinned hosts and the
# probe reject legacy numeric spellings.
DEFAULT_CHARGER_HOST = "192.168.0.145"
CHARGER_HOST_MAX_LEN = 253
CHARGER_HOST_LABEL_MAX_LEN = 63
_CHARGER_HOST_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?")
_CHARGER_HOST_LABEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?")
_NUMERIC_HOST_LABEL_RE = re.compile(r"(?:[0-9]+|0[xX][0-9A-Fa-f]+)")


def _normalize_charger_host(raw, *, strict=False):
    """The charger-host grammar: the host as typed, or None when invalid.

    Trimmed first; empty after trim means unset (None). 1..253 characters of
    ``[A-Za-z0-9.-]`` with an alphanumeric first and last character, so a
    scheme, port, path, userinfo, inner whitespace and a leading or trailing
    dot/hyphen are all rejected by construction. Every dot-separated label is
    1..63 characters with no leading or trailing hyphen. In strict mode
    numeric address spellings must be canonical dotted-decimal IPv4. Otherwise
    four decimal labels need only be in 0..255, as in the app validator.
    Case is preserved as typed; the caller handles logging.
    """
    if not isinstance(raw, str):
        return None
    host = raw.strip()
    if not 1 <= len(host) <= CHARGER_HOST_MAX_LEN:
        return None
    if _CHARGER_HOST_RE.fullmatch(host) is None:
        return None
    labels = host.split(".")
    if any(
        not 1 <= len(label) <= CHARGER_HOST_LABEL_MAX_LEN
        or _CHARGER_HOST_LABEL_RE.fullmatch(label) is None
        for label in labels
    ):
        return None
    if strict and len(labels) <= 4 and all(_NUMERIC_HOST_LABEL_RE.fullmatch(label) for label in labels):
        try:
            IPv4Address(host)
        except ValueError:
            return None
    elif len(labels) == 4 and all(label.isdigit() for label in labels):
        if any(int(label) > 255 for label in labels):
            return None
    return host


class ChargerHost:
    """The charger's current address, swapped at runtime (issue #54).

    Every consumer reads ``base`` per request instead of capturing the string.
    Unless pinned for Basic auth, a saved app setting applies to the next
    request with no restart. Requests pools per host, so a swap opens a new socket.
    """

    def __init__(self, host, *, pinned=False, strict=False):
        self._strict = strict or pinned
        normalized = _normalize_charger_host(host, strict=self._strict)
        if normalized is None:
            raise ValueError(f"invalid charger host {host!r}")
        self._lock = threading.Lock()
        self._host = normalized
        self._pinned = pinned
        self._ignored_override = None

    @property
    def host(self):
        """The bare host the bridge was told to use."""
        with self._lock:
            return self._host

    @property
    def base(self):
        """``http://<host>``: the base every charger URL is built from."""
        with self._lock:
            return f"http://{self._host}"

    def set(self, host):
        """Adopt ``host``; True only when it really changed the address.

        A pinned host or an invalid candidate leaves the address unchanged.
        """
        if self._pinned:
            return False
        normalized = _normalize_charger_host(host, strict=self._strict)
        if normalized is None:
            return False
        with self._lock:
            if normalized == self._host:
                return False
            self._host = normalized
            return True

    def ignore_app_override(self, raw):
        """In pinned mode, report conflicts once without logging app input."""
        if not self._pinned:
            return False
        value = raw.strip().lower() if isinstance(raw, str) else raw
        conflict = None if value in (None, "", self.host.lower()) else value
        if conflict is not None and conflict != self._ignored_override:
            log(
                "charger host: ignoring app override with authentication enabled "
                f"(using {self.base})"
            )
        self._ignored_override = conflict
        return True


def _bootstrap_host(bootstrap):
    """The env bootstrap as a valid host, else the built-in default (logged)."""
    host = _normalize_charger_host(bootstrap)
    if host is None:
        log(f"charger host rejected: {bootstrap} (using {DEFAULT_CHARGER_HOST})")
        return DEFAULT_CHARGER_HOST
    return host


def _read_charger_host(db):
    """The stored ``settings/current.charger_host``, or None when unset.

    Raises on a Firestore read failure; the caller decides how to keep going.
    """
    snapshot = db.collection("settings").document("current").get()
    data = snapshot.to_dict() if snapshot.exists else None
    return data.get("charger_host") if isinstance(data, dict) else None


def seed_host(db, bootstrap, *, pinned=False):
    """The charger host the bridge starts with; logs the choice and its source.

    An authenticated bridge pins the configured address. Otherwise a valid app
    setting wins over the local bootstrap, even across restarts.
    """
    host = ChargerHost(bootstrap if pinned else _bootstrap_host(bootstrap), pinned=pinned)
    try:
        raw = _read_charger_host(db)
    except Exception as exc:
        log(
            f"charger host: settings read failed "
            f"({exc.__class__.__name__}: {exc}); using {host.host}"
        )
        log(f"charger host: {host.base} (environment)")
        return host
    if host.ignore_app_override(raw) or raw is None or (
        isinstance(raw, str) and not raw.strip()
    ):
        log(f"charger host: {host.base} (environment)")
        return host
    stored = _normalize_charger_host(raw)
    if stored is None:
        log(f"charger host rejected: {raw} (using {host.host})")
        log(f"charger host: {host.base} (environment)")
        return host
    host.set(stored)
    log(f"charger host: {host.base} (app settings)")
    return host


def make_charger_session():
    """One direct keep-alive session for the charger, capped at two pooled sockets."""
    session = requests.Session()
    session.trust_env = False
    adapter = requests.adapters.HTTPAdapter(
        pool_connections=1, pool_maxsize=2, max_retries=0
    )
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session

