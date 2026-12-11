"""Publish the bridge's write-once close marker for settled history days."""

from datetime import datetime, timedelta

from firebase_admin import firestore


def log(message):
    import bridge

    return bridge.log(message)


CATCH_UP_DAYS = 3


def closable(day, today, pending_kwh, started_day, document_exists):
    """Decide from known inputs; ``started_day=None`` means no open interval."""
    return (
        day < today
        and pending_kwh == 0
        and (started_day is None or started_day > day)
        and document_exists is True
    )


def _set_close(transaction, ref, day, today, pending_kwh, started_day):
    snapshot = next(transaction.get(ref))
    if not isinstance(snapshot.exists, bool):
        raise ValueError("history document existence is unknown")
    if not closable(day, today, pending_kwh, started_day, snapshot.exists):
        return False
    if "closed_at" in snapshot.to_dict():
        return False
    transaction.set(
        ref, {"closed_at": firestore.SERVER_TIMESTAMP}, merge=["closed_at"]
    )
    return True


class DayClosePublisher:
    def __init__(self, db, *, counter, localnow):
        self.db = db
        self.counter = counter
        self.localnow = localnow
        self._checked_on = None
        self._candidates = set()

    def check(self, tracker, *, drained_on=None):
        """Enroll elapsed local days and retry held ones, under the sink apply lock."""
        try:
            today = self.localnow().date()
        except Exception as exc:
            log(f"history close check has no local day ({exc}); will retry")
            return
        startup = self._checked_on is None
        if today != self._checked_on:
            elapsed = CATCH_UP_DAYS if startup else (today - self._checked_on).days
            self._candidates.update(
                today - timedelta(days=offset)
                for offset in range(1, min(elapsed, CATCH_UP_DAYS) + 1)
            )
            self._checked_on = today
        reason = drained_on or ("startup catch-up" if startup else "status observation")
        for day in sorted(self._candidates):
            if self._consider(day, today, tracker, reason):
                self._candidates.remove(day)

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
            if not closable(day, today, pending, started_day, True):
                return False
            ref = self.db.collection("history").document(day_id)
            # Atomic presence check + field-only write, even if two bridge
            # processes briefly overlap or the document changes during the read.
            written = firestore.transactional(_set_close)(
                self.db.transaction(), ref, day, today, pending, started_day
            )
        except Exception as exc:
            self.counter.note_failure(exc)
            log(f"history close check failed for {day_id} ({exc}); will retry")
            return False
        if written:
            self.counter.record("history")
            log(f"history closed {day_id}: {pending:.3f} kWh pending ({reason})")
        return True
