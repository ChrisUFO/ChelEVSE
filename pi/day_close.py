"""Publish the bridge's meter settlement for prior history days."""

from datetime import UTC, date, datetime, timedelta
from math import isfinite

from firebase_admin import firestore


def log(message):
    import bridge

    return bridge.log(message)


CATCH_UP_DAYS = 3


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


def _set_close(transaction, ref, day, today, pending_kwh, started_day, session_overlaps):
    snapshot = next(transaction.get(ref))
    if not closable(
        day, today, pending_kwh, started_day, snapshot.exists,
        session_overlaps=session_overlaps,
    ):
        return None
    doc = snapshot.to_dict()
    meter = doc.get("kwh")
    if not _valid_meter(meter):
        raise ValueError("history meter is unknown")
    previous = doc.get("closed_kwh")
    revision = "closed_at" in doc
    if revision and _valid_meter(previous) and abs(meter - previous) < 1e-6:
        return None
    transaction.set(
        ref,
        {"closed_at": firestore.SERVER_TIMESTAMP, "closed_kwh": meter},
        merge=["closed_at", "closed_kwh"],
    )
    return meter, revision, previous


class DayClosePublisher:
    def __init__(self, db, *, counter, localnow):
        self.db = db
        self.counter = counter
        self.localnow = localnow
        self._next_day = None
        self._candidates = set()

    def check(self, tracker, *, drained_on=None, landed_days=()):
        """Enroll elapsed local days and retry held ones, under the sink apply lock."""
        try:
            today = self.localnow().date()
        except Exception as exc:
            log(f"history close check has no local day ({exc}); will retry")
            return False
        startup = self._next_day is None
        if startup:
            self._next_day = today - timedelta(days=CATCH_UP_DAYS)
        for _ in range(CATCH_UP_DAYS):
            if self._next_day >= today:
                break
            self._candidates.add(self._next_day)
            self._next_day += timedelta(days=1)
        for day_id in landed_days:
            day = date.fromisoformat(day_id)
            # A clock rollback can touch an already-enrolled date that is
            # temporarily not in the past. Retain it until the date elapses.
            if day < today or day < self._next_day:
                self._candidates.add(day)
        reason = drained_on
        if reason is None:
            reason = "startup catch-up" if startup else "status observation"
            if landed_days:
                reason = "history flush"
        for day in sorted(self._candidates):
            if day < today and self._consider(day, today, tracker, reason):
                self._candidates.remove(day)
        return True

    def _consider(self, day, today, tracker, reason):
        """Return True when this candidate no longer needs a check."""
        day_id = day.isoformat()
        try:
            pending = tracker.history.pending_for_day(day_id)
            started_day = None
            if tracker.open_interval is not None:
                started = tracker.open_interval["started_at"]
                if not isinstance(started, datetime) or started.utcoffset() is None:
                    raise ValueError("open interval start is unknown")
                # Resolve the system-local offset at the start instant, not
                # today's offset (which may differ across a DST transition).
                started_day = started.astimezone().date()
            overlaps = _pending_session_overlaps(tracker.pending_session, day)
            if not closable(day, today, pending, started_day, True, session_overlaps=overlaps):
                return False
            ref = self.db.collection("history").document(day_id)
            # Read the accumulator's persisted meter and update its settlement
            # atomically with respect to other writes to the day document.
            written = firestore.transactional(_set_close)(
                self.db.transaction(), ref, day, today, pending, started_day, overlaps
            )
        except Exception as exc:
            self.counter.note_failure(exc)
            log(f"history close check failed for {day_id} ({exc}); will retry")
            return False
        if written is not None:
            meter, revision, previous = written
            self.counter.record("history")
            if revision:
                log(f"history re-closed {day_id}: {previous} -> {meter} kWh ({reason})")
            else:
                log(f"history closed {day_id}: {meter} kWh ({reason})")
        return True
