"""Publish the bridge's meter settlement for prior history days."""

from datetime import UTC, date, datetime, time, timedelta
from math import isfinite
from time import monotonic

from firebase_admin import firestore


def log(message):
    import bridge

    return bridge.log(message)


CATCH_UP_DAYS = 3
HISTORICAL_DAYS = 90
MARKER_RPC_TIMEOUT = 1
MARKER_RETRY_DELAY = 30


def closable(day, today, pending_kwh, started_day, document_exists, *, session_overlaps=False):
    """Decide from known inputs; ``started_day=None`` means no open interval."""
    return (
        day < today
        and pending_kwh == 0
        and (started_day is None or started_day > day)
        and not session_overlaps
        and document_exists is True
    )


def _aware_instant(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("session timestamp is unknown")
    return value.astimezone(UTC)


def _pending_session_overlaps(session, day):
    if session is None:
        return False
    # An interval can extend outside the aggregate, and History can fall
    # back to the aggregate even when intervals are present.
    for span in (session, *(session.get("intervals") or ())):
        start = _aware_instant(span["started_at"])
        end = _aware_instant(span["ended_at"])
        if end < start:
            raise ValueError("pending session span is reversed")
        if end > start:
            last_day = (end - timedelta(microseconds=1)).astimezone().date()
            if start.astimezone().date() <= day <= last_day:
                return True
    return False


def _valid_meter(value):
    return type(value) in (int, float) and isfinite(value)


def _local_midnight(day):
    # Resolve each midnight through the Pi's zone rules, not today's fixed offset.
    return datetime.combine(day, time.min).astimezone(UTC)


def _settlement_epoch(snapshot):
    if not snapshot.exists:
        return 0
    epoch = snapshot.to_dict().get("epoch")
    if type(epoch) is not int or epoch < 0:
        raise ValueError("settlement counter is invalid")
    return epoch


class DayClosePublisher:
    def __init__(self, db, *, counter, localnow, clock=monotonic, historical_days=HISTORICAL_DAYS):
        self.db = db
        self.counter = counter
        self.localnow = localnow
        self.clock = clock
        self.historical_days = historical_days
        self._last_today = None
        self._next_day = None
        self._candidates = {}
        self._reopens = {}
        self._settlement = db.collection("status").document("settlement")
        self._epoch = None
        self._next_epoch_read = float("-inf")

    @property
    def settlement_epoch(self):
        # Pending reopen evidence must not authorize a pre-replay marker.
        return None if self._reopens else self._epoch

    def load_epoch(self):
        """Read once on startup; retry if the persisted epoch is unknown."""
        if self._epoch is not None or self.clock() < self._next_epoch_read:
            return
        try:
            self._epoch = _settlement_epoch(
                self._settlement.get(retry=None, timeout=MARKER_RPC_TIMEOUT)
            )
        except Exception as exc:
            self._next_epoch_read = self.clock() + MARKER_RETRY_DELAY
            log(f"history settlement counter unavailable ({exc}); will retry")

    def check(
        self, tracker, *, observation_day=None, drained_on=None, landed_days=(),
        startup_charge_day=None,
    ):
        """Enroll elapsed local days and retry held ones, under the sink apply lock."""
        try:
            today = observation_day if observation_day is not None else self.localnow().date()
        except Exception as exc:
            log(f"history close check has no local day ({exc}); will retry")
            return False
        startup = self._next_day is None
        if startup:
            self._next_day = today - timedelta(days=self.historical_days)
        if today != self._last_today:
            # A marked day can become current at startup or on either leg of a clock replay.
            self._reopens.setdefault(today, float("-inf"))
        self._last_today = today
        for _ in range(CATCH_UP_DAYS):
            if self._next_day >= today:
                break
            self._candidates.setdefault(self._next_day, float("-inf"))
            self._next_day += timedelta(days=1)
        for day_id in landed_days:
            day = date.fromisoformat(day_id)
            # A clock rollback can touch an already-enrolled date that is
            # temporarily not in the past. Retain it until the date elapses.
            if day < today or day < self._next_day:
                self._candidates.setdefault(day, float("-inf"))
        reason = drained_on
        if reason is None:
            reason = "startup catch-up" if startup else "status observation"
            if landed_days:
                reason = "history flush"
        budget = CATCH_UP_DAYS
        now = self.clock()
        for day in sorted(self._reopens, key=lambda day: (day != today, day)):
            if budget == 0:
                break
            if self._reopens[day] <= now:
                budget -= 1
                self._attempt(self._reopens, day, reason, reopen=True)

        try:
            started_day = startup_charge_day
            if tracker.open_interval is not None:
                measured_day = _aware_instant(
                    tracker.open_interval["started_at"]
                ).astimezone().date()
                started_day = min(started_day or measured_day, measured_day)
            for day in sorted(self._candidates):
                if budget == 0 or day >= today or (started_day is not None and day >= started_day):
                    break
                if self._candidates[day] > now or day in self._reopens:
                    continue
                pending = tracker.history.pending_for_day(day.isoformat())
                overlaps = any(
                    _pending_session_overlaps(session, day)
                    for session in tracker.pending_sessions.values()
                )
                if closable(day, today, pending, started_day, True, session_overlaps=overlaps):
                    budget -= 1
                    self._attempt(self._candidates, day, reason)
        except Exception as exc:
            log(f"history close eligibility unknown ({exc}); will retry")
        return True

    def _attempt(self, queue, day, reason, *, reopen=False):
        day_id = day.isoformat()
        try:
            self._publish(day, reason, reopen=reopen)
        except Exception as exc:
            # Includes version conflicts: retry on a later check with a fresh snapshot.
            queue[day] = self.clock() + MARKER_RETRY_DELAY
            self.counter.note_failure(exc)
            log(f"history marker check failed for {day_id} ({exc}); will retry")
        else:
            del queue[day]

    def _publish(self, day, reason, *, reopen):
        day_id = day.isoformat()
        ref = self.db.collection("history").document(day_id)
        snapshot = ref.get(retry=None, timeout=MARKER_RPC_TIMEOUT)
        if not snapshot.exists:
            return
        doc = snapshot.to_dict()
        meter = doc.get("kwh")
        previous = doc.get("closed_kwh")
        marked = doc.get("closed_at") is not None
        reopened = doc.get("reopened") is True
        if reopen:
            if not marked:
                return
            self._candidates.setdefault(day, float("-inf"))
            if reopened:
                return
            fields = {"reopened": True}
        else:
            if "kwh" not in doc:
                return
            if not _valid_meter(meter):
                raise ValueError("history meter is invalid")
            if marked and not reopened and _valid_meter(previous) and abs(meter - previous) < 1e-6:
                return
            fields = {
                "closed_at": firestore.SERVER_TIMESTAMP, "closed_kwh": meter, "reopened": False,
                "day_start": _local_midnight(day), "day_end": _local_midnight(day + timedelta(days=1)),
            }
        counter = self._settlement.get(retry=None, timeout=MARKER_RPC_TIMEOUT)
        epoch = _settlement_epoch(counter) + 1
        # A single atomic Commit with version checks on both reads is an
        # optimistic transaction. Keep the marker RPCs individually bounded.
        batch = self.db.batch()
        batch.update(ref, {**fields, "settled_epoch": epoch}, option=self._version(snapshot))
        if counter.exists:
            batch.update(self._settlement, {"epoch": epoch}, option=self._version(counter))
        else:
            batch.create(self._settlement, {"epoch": epoch})
        try:
            batch.commit(retry=None, timeout=MARKER_RPC_TIMEOUT)
        except Exception:
            # The server may have committed before the reply was lost.
            self._epoch = None
            raise
        self._epoch = epoch
        self.counter.record("history")
        self.counter.record("history")
        if reopen:
            log(f"history reopened {day_id}")
        elif marked:
            log(f"history re-closed {day_id}: {previous} -> {meter} kWh ({reason})")
        else:
            log(f"history closed {day_id}: {meter} kWh ({reason})")

    def _version(self, snapshot):
        if snapshot.update_time is None:
            raise ValueError("settlement snapshot version is unknown")
        return self.db.write_option(last_update_time=snapshot.update_time)
