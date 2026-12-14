"""In-memory Firestore and HTTP fakes for the pi bridge unit tests.

Nothing here touches the charger, Firestore, or FCM; the fakes implement only
the small surface bridge.py and acl.py use. The module also hosts the helpers
shared across test modules (loop-stop stand-in, host and status factories).
"""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import requests
from firebase_admin import firestore
from google.api_core.exceptions import AlreadyExists, FailedPrecondition, NotFound

import bridge


def _is_number(value):
    """True for int/float but not bool (bool is a subclass of int)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _field_path_segments(path):
    """Split ``a.b`` or ``a.`21`.c`` into segments (backticks quote a segment).

    Firestore field paths cannot carry a bare numeric segment -- the SDK's
    parser rejects ``hours.21`` -- so a write mask names the hour bucket as
    ``hours.`21```. The fake enforces the same rule, so a mask that only works
    on the fake cannot pass here.
    """
    segments = []
    current = []
    in_quotes = False
    was_quoted = False
    for char in path:
        if char == "`":
            in_quotes = not in_quotes
            was_quoted = True
        elif char == "." and not in_quotes:
            segments.append(("".join(current), was_quoted))
            current = []
            was_quoted = False
        else:
            current.append(char)
    segments.append(("".join(current), was_quoted))
    if in_quotes:
        raise ValueError(f"unterminated quote in field path {path!r}")
    for name, quoted in segments:
        if not name:
            raise ValueError(f"empty segment in field path {path!r}")
        if not quoted and name.isdigit():
            raise ValueError(f"numeric segment must be quoted in {path!r}")
    return [name for name, _ in segments]


def _leaf_write(existing, value, field):
    """One leaf of a write: an Increment accumulates, a plain value replaces."""
    if isinstance(value, firestore.Increment):
        if existing is None:
            return value._value
        if not _is_number(existing):
            raise TypeError(f"Increment on non-numeric field {field!r}")
        return existing + value._value
    return value


def _merge_recursive(existing, data):
    """``set(..., merge=True)``: Firestore's deep map merge.

    Map values merge recursively, so ``{"acks": {"a": 1}}`` followed by
    ``{"acks": {"b": 2}}`` keeps both entries. Lists, scalars and an empty map
    replace the stored value outright, which is why the ack map (a non-empty
    map, not a list) is the shape that accumulates: the SDK's mask names the
    empty map's own path, so the server clears that field. A ``DELETE_FIELD``
    sentinel in the payload removes the field it is named at, which is the only
    way a merge write can drop one entry of a stored map.
    """
    merged = dict(existing)
    for key, value in data.items():
        if value is firestore.DELETE_FIELD:
            merged.pop(key, None)
            continue
        current = merged.get(key)
        if isinstance(value, dict) and value:
            base = current if isinstance(current, dict) else {}
            merged[key] = _merge_recursive(base, value)
        else:
            merged[key] = _leaf_write(current, value, key)
    return merged


def _write_path(target, segments, value):
    """Write one masked field path, copying each map so siblings survive."""
    head = segments[0]
    existing = target.get(head)
    if len(segments) == 1:
        if value is firestore.DELETE_FIELD:
            target.pop(head, None)
        else:
            target[head] = _leaf_write(existing, value, ".".join(segments))
        return
    if existing is None:
        child = {}
    elif isinstance(existing, dict):
        child = dict(existing)
    else:
        # The server rejects creating a nested field under a non-map value.
        raise TypeError(f"cannot write {'.'.join(segments)!r} under a non-map field")
    _write_path(child, segments[1:], value)
    target[head] = child


def _merge_field_paths(existing, data, field_paths):
    """``set(..., merge=[paths])``: write exactly the named leaves.

    The payload is addressed by the same nested shape the caller sent (the hour
    bucket lives under ``hours``), and only the masked leaf is written, so
    sibling leaves and every unmasked field stay exactly as they were. A mask
    naming a field the payload does not carry raises, as the server would.
    """
    merged = dict(existing)
    for path in field_paths:
        segments = _field_path_segments(path)
        value = data
        for segment in segments:
            value = value[segment]
        _write_path(merged, segments, value)
    return merged


class _LastUpdate:
    """The fake's ``write_option(last_update_time=...)`` marker."""

    def __init__(self, value):
        self.value = value


class _Exists:
    def __init__(self, value):
        self.value = value


class _FakePrecondition(FailedPrecondition, RuntimeError):
    """Keep legacy fake diagnostics while exposing the SDK error category."""

    def __str__(self):
        return self.message


class FakeSnapshot:
    """A document snapshot with the reference used by mutating callers."""

    def __init__(self, db, collection, doc_id, data, exists=True):
        self.id = doc_id
        self.exists = exists
        self._data = data
        self.reference = FakeDocument(db, collection, doc_id)
        self.update_time = db.document_version(collection, doc_id) if exists else None

    def to_dict(self):
        if self._data is None:
            return None
        return dict(self._data)


class FakeDocument:
    """Document reference backed by a FakeDB dictionary."""

    def __init__(self, db, collection, doc_id):
        self._db = db
        self.collection = collection
        self.id = doc_id

    @property
    def reference(self):
        return self

    def get(self, *, retry=None, timeout=None):
        if self._db.fail_reads:
            raise RuntimeError("read failed")
        store = self._db.data.get(self.collection, {})
        if self.id not in store:
            return FakeSnapshot(self._db, self.collection, self.id, None, exists=False)
        return FakeSnapshot(self._db, self.collection, self.id, store[self.id])

    def set(self, data, merge=False, *, retry=None, timeout=None):
        """Model ``DocumentReference.set``, including the three merge forms.

        ``merge=False`` replaces the document, ``merge=True`` deep-merges maps
        (Firestore merges nested maps recursively; lists, scalars and an empty
        map replace),
        and a list of field paths merges exactly those leaves (creating the
        document when absent, with no existence precondition).
        ``Increment`` transforms resolve to numbers here, so ``db.data`` reads
        like a stored document; ``db.writes`` keeps the raw payload and the
        merge argument the caller passed, for payload/mask assertions.
        """
        if self._db.write_error is not None:
            raise self._db.write_error
        if self._db.fail_writes:
            raise RuntimeError("write failed")
        self._db.writes.append(("set", self.collection, self.id, data, merge))
        store = self._db.data.setdefault(self.collection, {})
        existing = store.get(self.id)
        if merge is True:
            store[self.id] = _merge_recursive(existing or {}, data)
        elif isinstance(merge, (list, tuple)):
            store[self.id] = _merge_field_paths(existing or {}, data, merge)
        elif merge:
            raise TypeError(f"unsupported merge argument {merge!r}")
        else:
            store[self.id] = _merge_recursive({}, data)
        return self._committed()

    def create(self, data, *, retry=None, timeout=None):
        if self.id in self._db.data.get(self.collection, {}):
            raise AlreadyExists(self.id)
        if self._db.write_error is not None:
            raise self._db.write_error
        if self._db.fail_writes:
            raise RuntimeError("write failed")
        self._db.writes.append(("create", self.collection, self.id, data, None))
        self._db.data.setdefault(self.collection, {})[self.id] = _merge_recursive({}, data)
        return self._committed()

    def update(self, data, option=None, *, retry=None, timeout=None):
        if self._db.write_error is not None:
            raise self._db.write_error
        if self._db.fail_writes:
            raise RuntimeError("write failed")
        if isinstance(option, _LastUpdate):
            # Model the server's last-update-time precondition: the write lands
            # only while the document is the version the caller read.
            if self.id not in self._db.data.get(self.collection, {}):
                raise _FakePrecondition("Failed precondition: no document to update")
            if self._db.document_version(self.collection, self.id) != option.value:
                raise _FakePrecondition(
                    "Failed precondition: the document changed since it was read"
                )
        self._db.writes.append(("update", self.collection, self.id, data, None))
        store = self._db.data.setdefault(self.collection, {})
        if self.id not in store:
            raise NotFound(self.id)
        updated = dict(store[self.id])
        for path, value in data.items():
            _write_path(updated, _field_path_segments(path), value)
        store[self.id] = updated
        return self._committed()

    def _committed(self):
        self._db.bump_version(self.collection, self.id)
        if self._db.lose_next_write_ack:
            self._db.lose_next_write_ack = False
            raise RuntimeError("write committed; acknowledgement lost")
        return SimpleNamespace(update_time=self._db.document_version(self.collection, self.id))

    def delete(self, option=None, *, retry=None, timeout=None):
        if self._db.write_error is not None:
            raise self._db.write_error
        if self._db.fail_deletes:
            raise RuntimeError("delete failed")
        exists = self.id in self._db.data.get(self.collection, {})
        if isinstance(option, _Exists) and option.value != exists:
            raise _FakePrecondition("Failed precondition: unexpected document existence")
        if isinstance(option, _LastUpdate) and (
            not exists
            or self._db.document_version(self.collection, self.id) != option.value
        ):
            raise _FakePrecondition("Failed precondition: the document changed since it was read")
        self._db.writes.append(("delete", self.collection, self.id, None, None))
        self._db.data.get(self.collection, {}).pop(self.id, None)
        self._db.bump_version(self.collection, self.id)
        return SimpleNamespace(update_time=None)


class FakeQuery:
    """Equality and range filters, one order_by, and a limit.

    Range filters cover the documentId (``__name__``) paths too -- the
    history collection's month range query (#161) filters on the document
    id, exactly like the web store's ``documentId()`` ranges.
    """

    def __init__(self, db, collection, filters=(), order=None, count=None):
        self._db = db
        self._collection = collection
        self._filters = tuple(filters)
        self._order = order
        self._count = count

    def where(self, filter=None, **kwargs):
        return FakeQuery(
            self._db,
            self._collection,
            self._filters + (filter,),
            self._order,
            self._count,
        )

    def order_by(self, field, direction=None):
        return FakeQuery(
            self._db, self._collection, self._filters, (field, direction), self._count
        )

    def limit(self, count):
        return FakeQuery(self._db, self._collection, self._filters, self._order, count)

    def stream(self, *, retry=None, timeout=None):
        if self._db.fail_reads:
            raise RuntimeError("read failed")
        rows = [
            FakeSnapshot(self._db, self._collection, doc_id, data)
            for doc_id, data in self._db.data.get(self._collection, {}).items()
        ]
        for condition in self._filters:
            if condition is None:
                continue
            rows = [row for row in rows if self._matches(row, condition)]
        if self._order is not None:
            field, direction = self._order
            reverse = str(direction).endswith("DESCENDING")

            def sort_key(row):
                value = (row.to_dict() or {}).get(field)
                return value if value is not None else ""

            rows.sort(key=sort_key, reverse=reverse)
        if self._count is not None:
            rows = rows[: self._count]
        return rows

    @staticmethod
    def _matches(row, condition):
        if condition.field_path == "__name__":
            # A documentId filter compares the id; the server's contract is
            # reference bounds (production Firestore rejects strings on
            # __name__: "__key__ filter value must be a Key",
            # googleapis/python-firestore#153), so the value is unwrapped
            # when it carries one. Plain strings still compare -- narrow
            # local uses keep working; the fake does not emulate the
            # server's rejection.
            value = row.id
            bound = getattr(condition.value, "id", condition.value)
        else:
            value = (row.to_dict() or {}).get(condition.field_path)
            bound = condition.value
        op = condition.op_string
        if op == "==":
            return value == bound
        if op == "array_contains":
            return isinstance(value, list) and bound in value
        if op == ">=":
            return value is not None and value >= bound
        if op == "<":
            return value is not None and value < bound
        raise AssertionError(f"fake query does not support {op}")


class FakeCollection:
    def __init__(self, db, name):
        self._db = db
        self.name = name

    def document(self, doc_id):
        return FakeDocument(self._db, self.name, doc_id)

    def stream(self):
        return FakeQuery(self._db, self.name).stream()

    def where(self, filter=None, **kwargs):
        return FakeQuery(self._db, self.name).where(filter=filter, **kwargs)

    def order_by(self, field, direction=None):
        return FakeQuery(self._db, self.name).order_by(field, direction=direction)

    def limit(self, count):
        return FakeQuery(self._db, self.name).limit(count)


class FakeBatch:
    """Stage writes and roll them all back on any failed precondition/write."""

    def __init__(self, db):
        self.db = db
        self.operations = []

    def update(self, ref, fields, option=None):
        self.operations.append((ref.update, (fields,), {"option": option}))

    def create(self, ref, fields):
        self.operations.append((ref.create, (fields,), {}))

    def delete(self, ref, option=None):
        self.operations.append((ref.delete, (), {"option": option}))

    def commit(self, *, retry=None, timeout=None):
        before = {
            name: {doc_id: dict(doc) for doc_id, doc in docs.items()}
            for name, docs in self.db.data.items()
        }
        versions = dict(self.db._versions)
        start = len(self.db.writes)
        lose_ack = self.db.lose_next_write_ack
        self.db.lose_next_write_ack = False
        try:
            results = [
                write(*args, **kwargs, retry=retry, timeout=timeout)
                for write, args, kwargs in self.operations
            ]
        except Exception:
            self.db.data.clear()
            self.db.data.update(before)
            self.db._versions = versions
            del self.db.writes[start:]
            self.db.lose_next_write_ack = lose_ack
            raise
        self.db.commits.append(self.db.writes[start:])
        if lose_ack:
            raise RuntimeError("batch committed; acknowledgement lost")
        return results


class FakeDB:
    """Minimal Firestore client: {collection: {doc_id: dict}} plus fault flags."""

    def __init__(self, data=None):
        self.data = data or {}
        self.writes = []
        self.commits = []
        self.fail_reads = False
        self.fail_writes = False
        self.fail_deletes = False
        self.lose_next_write_ack = False
        # An exception to raise from every write instead of the generic
        # RuntimeError (tests simulating a specific Firestore failure).
        self.write_error = None
        # Per-document version standing in for Firestore's update_time, so
        # ``write_option(last_update_time=...)`` has something to condition on.
        self._versions = {}

    def document_version(self, collection, doc_id):
        version = self._versions.get((collection, doc_id), 0)
        if collection == "status" and doc_id == "current":
            return datetime(2026, 1, 1, tzinfo=UTC) + timedelta(microseconds=version)
        return version

    def bump_version(self, collection, doc_id):
        self._versions[(collection, doc_id)] = (
            self._versions.get((collection, doc_id), 0) + 1
        )

    @staticmethod
    def write_option(**kwargs):
        """The fake's counterpart to ``Client.write_option``."""
        if len(kwargs) != 1:
            raise TypeError("exactly one write option must be provided")
        name, value = kwargs.popitem()
        if name == "last_update_time":
            return _LastUpdate(value)
        if name == "exists":
            return _Exists(value)
        raise TypeError(f"{name!r} was provided")

    def collection(self, name):
        return FakeCollection(self, name)

    def batch(self):
        return FakeBatch(self)

class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self.text = text or (json.dumps(payload) if payload is not None else "")
        self._payload = payload

    def json(self, **kwargs):
        if self._payload is None:
            raise ValueError("not JSON")
        if kwargs:
            return json.loads(self.text, **kwargs)
        return self._payload

    def raise_for_status(self):
        if not 200 <= self.status_code < 300:
            raise requests.HTTPError(response=self)


class FakeSession:
    """Scripted requests.Session: records calls and pops one response each."""

    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls = []
        self.pool_resets = []

    def get_adapter(self, url):
        self.pool_resets.append(url)
        return self

    def close(self):
        pass

    def _call(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if not self.responses:
            return FakeResponse()
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def get(self, url, **kwargs):
        return self._call("get", url, **kwargs)

    def post(self, url, **kwargs):
        return self._call("post", url, **kwargs)

    def delete(self, url, **kwargs):
        return self._call("delete", url, **kwargs)


class FakeMessage:
    """Just the paho message surface the source reads."""

    def __init__(self, topic, payload, retain=False):
        self.topic = topic
        self.retain = retain
        if isinstance(payload, bytes):
            self.payload = payload
        else:
            self.payload = str(payload).encode()


class FakeMqttPublishInfo:
    """paho's MQTTMessageInfo surface: the bridge only reads ``rc``."""

    def __init__(self, rc=0):
        self.rc = rc


class FakeMqttClient:
    """Stand-in for paho's Client: no broker, callbacks are called by hand.

    ``connect()``/``drop()`` simulate the network loop's connection callbacks;
    ``ack_subscribe()`` simulates a SUBACK and ``deliver()`` feeds one message
    as the broker would. ``publish()`` records the call and returns rc 0 unless
    ``publish_rc`` is set (which simulates a client that refuses the send).
    """

    def __init__(self, client_id=None):
        self.client_id = client_id
        self.connected = False
        self.subscriptions = []
        self.subscribe_mid = 0
        self.credentials = None
        self.reconnect_delay = None
        self.connect_args = None
        self.looping = False
        self.disconnected = False
        self.published = []
        self.publish_rc = 0
        self.on_publish = None
        self.on_connect = None
        self.on_disconnect = None
        self.on_subscribe = None
        self.on_message = None
        self.on_connect_fail = None

    def username_pw_set(self, username, password=None):
        self.credentials = (username, password)

    def reconnect_delay_set(self, min_delay=1, max_delay=120):
        self.reconnect_delay = (min_delay, max_delay)

    def connect_async(self, host, port, keepalive=60):
        self.connect_args = (host, port, keepalive)

    def loop_start(self):
        self.looping = True

    def loop_stop(self):
        self.looping = False

    def subscribe(self, topic, qos=0):
        self.subscriptions.append((topic, qos))
        self.subscribe_mid += 1
        return (0, self.subscribe_mid)

    def publish(self, topic, payload=None, qos=0, retain=False):
        self.published.append((topic, payload, qos))
        if self.on_publish is not None:
            self.on_publish(topic, payload)
        return FakeMqttPublishInfo(self.publish_rc)

    def is_connected(self):
        return self.connected

    def disconnect(self):
        self.disconnected = True
        self.connected = False

    # -- test helpers ------------------------------------------------------

    def connect(self, reason_code=0):
        self.connected = not getattr(reason_code, "is_failure", bool(reason_code))
        if self.on_connect is not None:
            self.on_connect(self, None, {}, reason_code, None)

    def drop(self, reason_code=0):
        self.connected = False
        if self.on_disconnect is not None:
            self.on_disconnect(self, None, None, reason_code, None)

    def fail_connect(self):
        self.connected = False
        if self.on_connect_fail is not None:
            self.on_connect_fail(self, None)

    def ack_subscribe(self, reason_codes, mid=1):
        """Grant/deny one SUBACK. Default mid 1 is the status subscription."""
        if self.on_subscribe is not None:
            self.on_subscribe(self, None, mid, reason_codes, None)

    def deliver(self, topic, payload, retain=False):
        if self.on_message is not None:
            self.on_message(self, None, FakeMessage(topic, payload, retain))


class FakeMqttFactory:
    """Client factory for MqttSource(client_factory=...)."""

    def __init__(self):
        self.clients = []

    def __call__(self, client_id):
        client = FakeMqttClient(client_id)
        self.clients.append(client)
        return client

    @property
    def client(self):
        return self.clients[-1]


# -- shared loop-test helpers --------------------------------------------


def _host(value="charger"):
    """A fresh charger-address holder: loops must not share mutable state."""
    return bridge.ChargerHost(value)


class _StopAfter:
    """Stand-in for the module stop event: ends the loop after N polls."""

    def __init__(self, polls, on_wait=None):
        self._polls = polls
        self._waited = 0
        self._on_wait = on_wait

    def is_set(self):
        return self._waited >= self._polls

    def wait(self, interval):
        self._waited += 1
        if self._on_wait is not None:
            self._on_wait()
        return True


def _status_payload(**overrides):
    """A healthy /status reply for the loop and watchdog tests.

    The period counters model this charger's firmware (8.2.3, gateway ≥ 4.2.2):
    every reply carries ``total_day``/``total_month`` in full-precision kWh.
    Pass ``total_day=None`` (and ``total_month=None``) to model a pre-4.2.2
    gateway whose replies carry no period counters at all — parsed to None,
    the same absence the day reconciler treats as inactive (#161).
    """
    payload = {
        "state": 1,
        "amp": 0,
        "voltage": 240,
        "power": 0,
        "session_energy": 0,
        "total_energy": 100,
        "elapsed": 0,
        "vehicle": 0,
        "total_day": 12.5,
        "total_month": 220.4,
        "comm_sent": 10,
        "comm_success": 10,
        "rapi_connected": True,
        "evse_connected": True,
    }
    payload.update(overrides)
    return payload
