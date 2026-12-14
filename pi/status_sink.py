"""The status sink: the one apply path shared by the HTTP poll and MQTT.

Extracted from ``bridge.py`` (behavior-preserving move, issues #93/#94/#96):
applies merge into the tracker and an accumulated field view; the write
policy decides when ``status/current`` is written. Also hosts the MQTT
snapshot queue's coalescing/enqueue helpers, the ``status/health`` transport
facts, and the pending-queue capacity constants.
"""

import queue
import threading
import time
from datetime import date, timedelta
from time import monotonic

from firebase_admin import firestore
from google.api_core.exceptions import FailedPrecondition, NotFound

from day_close import CATCH_UP_DAYS, MARKER_RPC_TIMEOUT
from parsing import _is_number
from status_tracker import capture_observation_clocks
from write_counter import WriteCounter
from write_policy import WritePolicy


def log(message):
    # seam: tests patch bridge.log (PLAN.md facade rule)
    import bridge  # lazy, call-time only

    return bridge.log(message)


def _utcnow():
    from bridge import _utcnow as bridge_utcnow

    return bridge_utcnow()


def _localnow():
    from bridge import _localnow as bridge_localnow

    return bridge_localnow()


OFFLINE = {"charger_online": False, "updated_at": firestore.SERVER_TIMESTAMP}
# Telemetry capacity of the apply queue: only the newest field set of an
# unchanged state and vehicle value matters, so repeated telemetry collapses.
MQTT_PENDING_SNAPSHOTS = 4
# On top of that, keep charge-state and plug edges in order, rather than
# evicting a session transition or confirmation edge as redundant telemetry.
# This bounds a pathological burst of transitions while the worker is stuck;
# exceeding it is logged loudly.
MQTT_PENDING_EDGES = 32
# The queue's real bound: telemetry slots plus the reserved edge backlog.
MQTT_PENDING_QUEUE = MQTT_PENDING_SNAPSHOTS + MQTT_PENDING_EDGES
# Snapshot fields whose change is a discrete trigger: they publish at the next
# scheduler opportunity. Everything else parse_status emits is continuous and
# never triggers a write. ``updated_at`` is transport bookkeeping, never a
# trigger; ``state_label`` is derived from ``state`` and ``manual_override``, so
# it is not covered by the ``state`` trigger: an override flip (Stop vs sleep)
# at a constant state 254 changes the label alone, and that change publishes at
# the next heartbeat rather than arming a write.
TRIGGER_FIELDS = ("state", "vehicle", "pilot", "charger_online")
# Parsed fields that never reach status/current (S2 #159): the per-sensor temps
# are parsed solely for the health observations path (``LiveObservations
# .note_status`` -> the ``thermal.high_temp`` corroboration gate), and the sink
# is the one boundary every parsed observation -- HTTP reply or MQTT snapshot
# -- crosses into the document, so this is where they drop out. The schema is
# additive: values already stored simply stop being written and read.
TEMP_FIELDS = ("temp1", "temp2", "temp3")
# The charger's period counters (#161): parsed solely for the day-reconciliation
# path (``pi/reconcile.py``'s ChargerDayCounter, fed by the status loop from the
# parsed observation), and dropped at this same boundary so no write of any
# flavour carries them either.
PERIOD_COUNTER_FIELDS = ("total_day", "total_month")

EDGE_RECHECK_SEC = 30
EDGE_RECHECKS = 2

SHUTDOWN_STOP_SECONDS = 90
SHUTDOWN_WRITE_TIMEOUT = 5
# Each marker date can need a read and a commit. Leave 2 s for overhead.
SHUTDOWN_MARKER_RESERVE = CATCH_UP_DAYS * 2 * MARKER_RPC_TIMEOUT + 2


class StatusSink:
    """The one status apply path, shared by the HTTP poll and MQTT snapshots.

    Both transports describe the same charger state, so history and sessions run
    here exactly once per real change: the edge is computed against the tracker's
    pre-tick state, which the first source advances, so a second source reporting
    the same state has no edge left. A charge-state edge is not a push (#158, D9):
    the health alert in :mod:`health` owns the advisory pushes, so the status path
    only pushes an outage (:meth:`apply_offline`) and whatever the watchdog sends.

    Applies never write ``status/current`` themselves (issue #93): each one
    updates the tracker, merges into the accumulated field view and hands the
    write decision to :class:`WritePolicy`. The scheduler opportunities are
    the applies themselves (a first snapshot, a discrete trigger whose gap is
    satisfied) and the status loop's tick (deferred triggers, forced writes,
    heartbeats -- see :meth:`publish_pending` and :meth:`publish_heartbeat`).
    The offline edge is the one exception: it still writes immediately, as an
    outage edge, outside the policy's cadences.
    """

    def __init__(
        self,
        db,
        tracker,
        notifier,
        arrivals=None,
        policy=None,
        counter=None,
        day_close=None,
    ):
        self.status_doc = db.collection("status").document("current")
        self.tracker = tracker
        self.notifier = notifier
        self._day_close = day_close
        self._day_close_ready = False
        self._startup_charge_day = None
        # Successful status/current writes are counted here (issue #96);
        # ``run()`` threads one counter through every write site.
        self.counter = counter or WriteCounter()
        # The MQTT source's arrival sequence (``MqttSource.arrival_generation``).
        # An outage decision re-reads it under this lock, so a flush cannot land
        # between the "no snapshot" check and the offline write. It stays
        # ``None`` without an MQTT source: HTTP-only runs never use that path.
        self.arrivals = arrivals
        # The write policy. Injectable clock/config for the tests; the
        # production sink uses monotonic time and the env tunables.
        self.policy = policy or WritePolicy()
        # The accumulated curated view of every applied observation, and how
        # many observations have landed. A heartbeat needs a recent observation
        # that no status write has used yet.
        self._latest = {}
        self._counter_observation = None
        self._counter_arrival = None
        self._published_counter = None
        self._observed_stop = None
        self._status_may_be_charging = True
        self._applies = 0
        self._published_applies = 0
        self._latest_fresh_apply = 0
        self._last_observed_at = None
        # The HTTP poll and the MQTT worker can apply at the same time; the
        # tracker's state machine is not thread-safe on its own.
        self._lock = threading.Lock()
        # State-bearing MQTT applies so far. An HTTP response fetched before this mark
        # describes the charger *before* those applies, so it is dropped rather
        # than allowed to rewind the state machine and re-fire an edge.
        self._mqtt_applies = 0
        # Highest MQTT arrival sequence a reconcile has applied. A queued
        # snapshot at or below it was flushed before that reply, so applying it
        # would replay an older observation over a newer one. Arrival sequences
        # start at 1, so -1 means "no reconcile has applied yet". Only MQTT
        # records are gated on it: an HTTP reply is the newest observation that
        # exists when it applies, so it always applies and only advances the
        # watermark.
        self._reconciled_arrival = -1
        self._outage_arrival = -1
        self._uptime = self._vehicle = None
        self._edge_rechecks = {}

    def mqtt_generation(self):
        """State-bearing MQTT apply count for ordering an in-flight HTTP GET."""
        with self._lock:
            return self._mqtt_applies

    def period_samples(self, day, month):
        """Read both counters without interleaving with the apply callback."""
        with self._lock:
            return (
                (day.latest(), day.apply_id),
                (month.latest(), month.apply_id) if month is not None else (None, None),
            )

    def take_edge_recheck(self, now, mqtt_ready):
        """Spend one due round before I/O, even if its HTTP reply won't apply."""
        with self._lock:
            if not mqtt_ready:
                self._edge_rechecks.clear()  # The faster HTTP fallback covers it.
            due = False
            for edge, (rounds, deadline) in tuple(self._edge_rechecks.items()):
                if now >= deadline:
                    due = True
                    if rounds == 1:
                        del self._edge_rechecks[edge]
                    else:
                        self._edge_rechecks[edge] = (rounds - 1, now + EDGE_RECHECK_SEC)
            return due

    def _observe_edge(self, vehicle, uptime, source, confirm_edges, vehicle_fresh):
        boot = False
        plug = self._vehicle == 0 and vehicle == 1
        if _is_number(uptime) and uptime >= 0:
            boot = self._uptime is not None and uptime < self._uptime
            self._uptime = uptime
        if vehicle in (0, 1):
            self._vehicle = vehicle
        # Applied HTTP settles both old edges; fresh vehicle evidence only
        # settles (or supersedes) a plug. New edges get their own budgets.
        if source == "http":
            self._edge_rechecks.clear()
        elif vehicle_fresh and vehicle in (0, 1):
            self._edge_rechecks.pop("plug", None)
        if confirm_edges and (boot or plug):
            budget = (EDGE_RECHECKS, time.monotonic() + EDGE_RECHECK_SEC)
            if boot:
                self._edge_rechecks["boot"] = budget
            if plug:
                self._edge_rechecks["plug"] = budget

    def apply_status(
        self,
        fields,
        source,
        complete=True,
        mqtt_mark=None,
        seed=None,
        arrival=None,
        counter_fresh=True,
        status_fresh=True,
        observed_at=None,
        after_apply=None,
        uptime=None,
        confirm_edges=False,
        vehicle_fresh=False,
        acquired_wall=None,
        acquired_boot=None,
        counter_arrival=None,
        total_fresh=True,
        meter_record=None,
    ):
        """Merge one parsed status snapshot and run the derived edge logic.

        ``complete`` says the snapshot is a full observation (a parsed
        ``/status`` reply); a partial MQTT snapshot only merges its fields.
        ``counter_fresh`` says ``fields["session_energy"]`` was newly delivered
        rather than replayed from the MQTT snapshot cache (see ``Snapshot``);
        the tracker uses it for both clear-provenance facts -- the two-reading
        clear witness and the counter a block may latch as its opening, and so
        whether the block can open the cleared-epoch branch. ``mqtt_mark`` is the
        ``mqtt_generation()`` taken before an HTTP fetch:
        if a state-bearing MQTT snapshot applied since, the HTTP result is discarded and
        False is returned. ``arrival`` is the MQTT arrival sequence the data
        stands for -- the ``status_arrival_generation()`` taken before an HTTP GET, or
        the arrival carried by a queued MQTT snapshot: a queued snapshot no
        newer than the last reconciled arrival is discarded, and an applied HTTP
        reply records its arrival as that watermark, so records flushed before
        it are dropped. The watermark never rejects the HTTP reply itself: with
        no flush since the previous reconcile the generation it read equals the
        watermark, and that reply is still the newest observation (rejecting it
        would freeze the document on an idle charger and for the whole HTTP
        fallback); a reply's own staleness is decided by ``mqtt_mark`` and
        ``seed``. ``seed`` is a callable that merges the raw ``/status`` payload
        into the MQTT snapshot; it returns ``False`` when that reply is no
        longer current, and it runs in the same critical section as the apply,
        so a reply overtaken by newer MQTT data can neither seed nor rewind the
        snapshot. It may take the MQTT source's lock; the source never takes
        this one while holding its own.

        The edge checker reads raw HTTP ``uptime`` and parsed ``vehicle``
        after applying; neither a recheck-only round nor fallback HTTP sets
        ``confirm_edges``. ``vehicle_fresh`` is MQTT evidence, not a cached
        merge from a previous observation.

        ``status_fresh`` is false for MQTT liveness alone: it can end a
        landed outage but cannot apply fields, satisfy a heartbeat or change
        status ordering. ``observed_at`` is the observation's monotonic
        time, not the time its queued apply eventually runs. ``after_apply``
        receives the original fields and their local observation time under
        the lock, after a successful apply but before another observation
        can advance the tracker. The meter uses that same pre-I/O timestamp.
        """
        observed_local = None
        if source == "http" and acquired_wall is None and acquired_boot is None:
            acquired_wall, acquired_boot = capture_observation_clocks()
            observed_local = _localnow()
        with self._lock:
            if source == "mqtt" and not status_fresh:
                return self._recover_mqtt_outage(arrival)
            if mqtt_mark is not None and mqtt_mark != self._mqtt_applies:
                return False
            # Only a *record* can predate a reconcile reply: it carries the
            # arrival of its flush. An HTTP apply's own arrival is the
            # generation read before its GET, which is the newest observation
            # that exists here -- a flush since then is caught by ``mqtt_mark``
            # and ``seed`` -- so the watermark is recorded, never enforced for
            # it. Enforcing it would discard every reconcile after the first
            # whenever no flush happened in between: an idle charger and the
            # whole HTTP fallback, where it would freeze the status document.
            if (
                source == "mqtt"
                and arrival is not None
                and arrival <= self._reconciled_arrival
            ):
                return False
            if seed is not None and seed() is False:
                return False
            if observed_local is None:
                observed_local = _localnow() if acquired_wall is None else acquired_wall.astimezone()
            self._apply(
                fields, source, complete, counter_fresh, status_fresh, observed_at, observed_local,
                vehicle_fresh=source != "mqtt" or vehicle_fresh,
                acquired_wall=acquired_wall, acquired_boot=acquired_boot, counter_arrival=counter_arrival,
                total_fresh=total_fresh,
                meter_record=meter_record,
            )
            if source == "mqtt" and status_fresh:
                self._mqtt_applies += 1
            elif source == "http" and arrival is not None:
                self._reconciled_arrival = arrival
            if status_fresh:
                self._observe_edge(
                    fields.get("vehicle"), uptime, source, confirm_edges, vehicle_fresh
                )
            if after_apply is not None:
                after_apply(fields, observed_local)
            return True

    def apply_offline(self, reason):
        """Flag the charger offline through the same lock as the applies.

        The tracker and document writes happen under the apply lock, so an MQTT
        snapshot arriving now cannot leave the tracker online with an offline
        document (or a "Charger offline" push racing live data). Returns True
        when the offline *transition* landed (the tracker was not already
        offline) -- the edge a caller wakes other loops on; a re-apply over an
        already-offline charger is not one.
        """
        with self._lock:
            arrival = self.arrivals() if self.arrivals is not None else -1
            return self._apply_offline(reason, arrival)

    def apply_offline_if_no_snapshot(self, expected_arrival, reason):
        """Flag offline only while no MQTT snapshot arrived since ``expected``.

        The caller's "the charger is silent" decision is made outside this lock,
        so it is revalidated here: the source's arrival sequence is read in the
        same critical section as the tracker/document writes. A flush that
        landed in between proves the charger is publishing, and the outage is
        refused instead of writing ``charger_online: false`` and pushing a false
        alert. A flush after this point is simply the newer observation and
        restores the online state by applying.

        Returns True when the offline *transition* was written, False when
        it re-applied an already-offline charger, and None when a fresh
        arrival refused the outage.
        """
        if self.arrivals is None:
            raise RuntimeError("offline guard needs an MQTT arrival source")
        with self._lock:
            if self.arrivals() != expected_arrival:
                return None
            return self._apply_offline(reason, expected_arrival)

    def _apply_offline(self, reason, arrival):
        """The offline transition; the caller holds the apply lock.

        Returns True when this call landed the transition (the tracker was not
        already offline), False when it re-applied an existing one.
        """
        edge = self.tracker.charger_online is not False
        if edge:
            self.tracker.charger_online = False
        # Write the state before notifying so a slow push cannot leave the
        # app showing a stale online status.
        self._write_status(OFFLINE)
        self._outage_arrival = arrival
        # The outage edge writes immediately, outside the policy's rate limit
        # (issue #93 keeps it intact: rare, and the one write that must not
        # wait). The accumulated view and the suppression baseline still have
        # to see it, or the recovery apply's ``charger_online`` change would
        # not read as the discrete trigger it is.
        self._accumulate(OFFLINE)
        self.policy.note_external(OFFLINE)
        self._published_applies = self._applies
        if edge:
            # Journal and notify once per outage, on the edge.
            log(f"charger offline ({reason})")
            self.notifier.enqueue("Charger offline")
        return edge

    def _recover_mqtt_outage(self, arrival):
        if (
            self.tracker.charger_online is not False
            or arrival is None
            or arrival <= self._outage_arrival
        ):
            return False
        # A temperature burst proves reachability, not a new status sample.
        # Merge only the outage flag; no tracker history or heartbeat credit.
        online = {"charger_online": True, "updated_at": firestore.SERVER_TIMESTAMP}
        self._write_status(online)
        self.tracker.charger_online = True
        self._accumulate(online)
        self.policy.note_external(online)
        log("charger online (mqtt)")
        return True

    def maybe_seed(self):
        """Retry the stored baseline under the same lock as the applies."""
        with self._lock:
            self.tracker.maybe_seed()

    def _accumulate(self, fields):
        """Merge one parsed observation into the accumulated view (lock held).

        Returns nothing; a discrete field that moved arms the policy's
        trigger. The baseline is the accumulated view itself, so a change the
        document has not seen yet stays armed across a rate-limited deferral,
        and a burst that returns to the written values is left to no-op
        suppression at publish time.
        """
        changed = [
            name
            for name in TRIGGER_FIELDS
            if name in fields and fields[name] != self._latest.get(name)
        ]
        self._latest.update(fields)
        if changed:
            self.policy.triggered = True

    def _observation_is_recent(self, now):
        return (
            self._last_observed_at is not None
            and now - self._last_observed_at <= self.policy.heartbeat_period(self.tracker.state)
        )

    def _merge_date(self, local_date):
        payload = {"local_date": local_date}
        self._write_status(payload)
        self.policy.note_external(payload)
        return True

    def _write_status(self, payload, *, full=False):
        observation = self._counter_observation if full else None
        guarded_metadata = False
        if not full and self._published_counter is not None:
            previous_observation, previous_revision = self._published_counter
            if self.tracker.proves_status_counter(previous_observation):
                # Inherit the published counter only if the metadata write
                # really updated that published revision.
                write = self.status_doc.update
                option = {"option": self.tracker.db.write_option(last_update_time=previous_revision)}
                observation = previous_observation
                guarded_metadata = True
        if not full and not guarded_metadata and self._status_may_be_charging and self._observed_stop is not None:
            payload = {**self._observed_stop, **payload}
        if observation is None or full:
            write, option = self.status_doc.set, {"merge": True}
        try:
            try:
                result = self.counter.counted("status", write, payload, **option)
            except (FailedPrecondition, NotFound):
                if not guarded_metadata:
                    raise
                # A later revision is not a receipt for this process's counter.
                # Retry only the metadata (and a known stop), without claiming it.
                self._published_counter = None
                observation = None
                if not self.tracker.proves_status_counter(previous_observation) and self._observed_stop is not None:
                    payload = {**self._observed_stop, **payload}
                result = self.counter.counted("status", self.status_doc.set, payload, merge=True)
        except Exception:
            written = self.policy.last_written
            if written and "local_date" in payload and payload["local_date"] != written.get("local_date"):
                # The RPC can fail after the commit. Do not trust the previous
                # date as a safety or no-op baseline until a write lands.
                written.pop("local_date", None)
            if payload.get("state") == 3:
                self._status_may_be_charging = True
            raise
        if "state" in payload:
            self._status_may_be_charging = payload["state"] == 3
        self._published_counter = None
        revision = getattr(result, "update_time", None)
        if revision is not None and self.tracker.proves_status_counter(observation):
            self._published_counter = (observation, revision)
            self.tracker.note_status_revision(observation, revision)

    def _consider_publish(self, heartbeat=False):
        """Publish now when the policy owes a write (the lock is held).

        Heartbeat servicing is the caller's explicit business
        (:meth:`publish_heartbeat`) because it carries a freshness gate; on
        every other path an observation that may be stale must not publish on
        heartbeat grounds alone.
        """
        if not self._latest or not self._applies:
            # Nothing observed yet. The accumulated view may hold only the
            # offline merge, which is bookkeeping for the suppression baseline,
            # not an observation: the first publish follows the first apply
            # (issue #93: the first snapshot after start publishes).
            return False
        local_date = self._latest.get("local_date")
        written = self.policy.last_written or {}
        published_date = written.get("local_date")
        unresolved = self._day_close and self._day_close.oldest_unresolved_reopen
        if unresolved is not None:
            first = unresolved.isoformat()
            if published_date is None or published_date > first or (
                local_date is not None and local_date > first
            ):
                # Withdraw even during cooldown. Keep the observed date in
                # _latest, but do not restore it until the reopen is resolved.
                local_date = None
                if published_date is not None or "local_date" not in written:
                    return self._merge_date(None)

        now = self.policy.clock()
        reason = self.policy.decision(
            now, self.tracker.state, heartbeat=heartbeat, local_date=local_date
        )
        if reason is None:
            return False
        if reason == "date" and not self._observation_is_recent(now):
            # Date safety is independent of the Status screen's liveness.
            self._merge_date(local_date)
            self.policy.record_date_write()
            return True
        payload = dict(self._latest)
        if "total_energy" in payload:
            if self.tracker.seeded and self.tracker.total_energy is not None:
                payload["total_energy"] = self.tracker.total_energy
            else:
                payload.pop("total_energy")
        if local_date is not None or "local_date" in payload or "local_date" in written:
            payload["local_date"] = local_date
        if reason == "trigger" and self.policy.suppressed(payload):
            # The owed trigger's values all match the document: writing them
            # again would move nothing (a due heartbeat is never skipped).
            self.policy.triggered = False
            return False
        self._write_status(payload, full=True)
        self._published_applies = self._applies
        self.policy.record_write(payload, now)
        if reason == "date":
            self.policy.record_date_write()
        return True

    def publish_pending(self):
        """One scheduler tick: resolve a deferred trigger or a forced write.

        Also retries a write that failed (the policy only advances on a write
        that landed). The status loop calls this every tick; the applies call
        the same decision inline.
        """
        with self._lock:
            return self._consider_publish()

    def consider_history_flush(self):
        """Flush pending history when the charging interval elapsed (issue #94).

        The applies run the same check inline; this covers the gaps between
        them (a charger gone silent mid-charge keeps the flush schedule).
        """
        with self._lock:
            self.tracker.consider_history_flush()
            self.tracker.consider_session_checkpoint()
            self._check_day_close()

    def consider_session_checkpoint(self):
        """Service the session checkpoint cadence without waiting for an apply."""
        with self._lock:
            self.tracker.consider_session_checkpoint()

    def drain_history(self, *, started_at=None):
        """Flush history, checkpoint/drain sessions, then check day-close markers.

        The status and MQTT loops are daemon threads ``run()`` never joins,
        so an apply can still be mid-flight when the drain fires; every
        other accumulator touchpoint holds this lock, and the drain must
        too, or it races the accumulator's dict state (a concurrent observe
        can crash the iteration or drop a just-accumulated delta, and a
        concurrent interval flush would double-write pending energy).
        """
        if started_at is None:
            started_at = monotonic()
        write_deadline = started_at + SHUTDOWN_STOP_SECONDS - SHUTDOWN_MARKER_RESERVE

        def write_timeout():
            return min(SHUTDOWN_WRITE_TIMEOUT, write_deadline - monotonic())

        with self._lock:
            self.tracker.history.flush("shutdown", write_timeout=write_timeout)
            self.tracker.drain_session(write_timeout=write_timeout)
            self._check_day_close(draining=True)

    def _check_day_close(self, *, observation_day=None, draining=False):
        history = self.tracker.history
        if self._day_close is None:
            history.last_drained_on = None
            history.last_landed_days.clear()
            return
        drained_on = history.last_drained_on
        landed_days = history.last_landed_days
        reopen_pending = self._day_close.oldest_unresolved_reopen is not None
        if (
            (observation_day is not None or draining or drained_on is not None or landed_days or reopen_pending)
            and self._day_close.check(
                self.tracker, observation_day=observation_day, drained_on=drained_on,
                landed_days=landed_days, startup_charge_day=self._startup_charge_day,
                settlement_ready=self._day_close_ready and not self.tracker.session_recovery_pending,
            )
        ):
            history.last_drained_on = None
            landed_days.clear()

    def heartbeat_due(self):
        """(due, watermark) for a heartbeat write, under the lock.

        ``due`` says a heartbeat write is owed (first snapshot included);
        ``watermark`` is the most recently published apply count.
        """
        with self._lock:
            if not self.policy.heartbeat_due(self.policy.clock(), self.tracker.state):
                return False, 0
            return True, self._published_applies

    def publish_heartbeat(self, watermark):
        """Write the full curated payload a heartbeat owes -- fresh values only.

        Never reuse a published observation or stamp an observation older
        than the active heartbeat period.
        """
        with self._lock:
            now = self.policy.clock()
            if not self.policy.heartbeat_due(now, self.tracker.state):
                return False
            if self._latest_fresh_apply <= max(watermark, self._published_applies):
                return False
            if not self._observation_is_recent(now):
                return False
            return self._consider_publish(heartbeat=True)

    def force_write(self):
        """Publish immediately, bypassing both cadences and the rate limit.

        A completed command owes the app a *status* write: ``holdAfterSnapshot``
        holds its session clock until one lands, and the command document's
        own write does not release it. With no observation yet the flag stays
        armed and the first apply publishes.
        """
        with self._lock:
            self.policy.forced = True
            return self._consider_publish()

    def note_trigger(self, reason):
        """Arm a discrete trigger from outside the apply path.

        Arms only: the value that moved must already be in the accumulated
        view, or the write this trigger causes would not carry it. The
        schedule loop uses :meth:`note_schedule`, which merges and arms
        atomically.
        """
        with self._lock:
            self.policy.note_trigger(reason)

    def note_schedule(self, schedule):
        """Feed the active schedule window in; publish it only when it changes.

        The schedule loop (#95) calls this every ``SCHEDULE_INTERVAL`` with
        ``schedule_state(plan, synced_event_rules)``. The value merges into
        the accumulated view and -- only when it actually moved -- arms the
        write policy, both under one lock hold: the status write this
        trigger causes carries the new window in its own payload, never a
        follow-up write (the same-write guarantee). An unchanged window arms
        nothing and costs zero writes. The publish attempt is inline, like
        an apply, so a crossing whose rate-limit gap is already open lands
        immediately; a deferred trigger resolves on the status loop's next
        tick.

        One narrowing is deliberate: publication still requires a first
        status apply (the ``_applies`` gate in :meth:`_consider_publish`),
        so a window that moves before any observation rides the first
        apply's write instead of publishing on its own -- unlike the old
        unconditional 60 s merge.
        """
        with self._lock:
            if self._latest.get("schedule") == schedule:
                return False
            self._latest["schedule"] = dict(schedule)
            self.policy.note_trigger("schedule window")
            return self._consider_publish()

    def _apply(
        self, fields, source, complete, counter_fresh, status_fresh, observed_at, observed_local,
        *, vehicle_fresh, acquired_wall, acquired_boot, counter_arrival, total_fresh, meter_record,
    ):
        tracker = self.tracker
        # The health-only temps and the reconciliation-only period counters
        # drop out at this boundary: everything below -- the accumulated
        # view, the tracker, every publish -- is the document path, and none
        # of it may carry them (#159, #161).
        drop = TEMP_FIELDS + PERIOD_COUNTER_FIELDS
        fields = {k: v for k, v in fields.items() if k not in drop}
        observation_day = observed_local.date()
        if status_fresh:
            now = self.policy.clock()
            self._last_observed_at = now if observed_at is None else observed_at
            if complete and fields.get("state") is not None:
                fields["local_date"] = observation_day.isoformat()
            # An unrelated MQTT field can replay the cached energy and timer.
            # Keep their anchor unless this observation updates either reading.
            if (
                counter_fresh and fields.get("session_energy") is not None
                or "elapsed" in fields and fields["elapsed"] != self._latest.get("elapsed")
            ):
                fields["pricing_observed_at"] = acquired_wall or _utcnow() - timedelta(
                    seconds=max(0, now - self._last_observed_at)
                )
        # The observation merges into the accumulated view first -- a discrete
        # field it moves arms the write policy's trigger -- and the write
        # itself is decided after the state machine, so the document and the
        # tracker can never disagree (issue #93: MQTT applies, the scheduler
        # writes).
        self._accumulate(fields)
        if fields.get("state") == 3:
            self._observed_stop = None
        if tracker.charger_online is False:
            tracker.charger_online = True
            log(f"charger online ({source})")
        if total_fresh:
            tracker.record_history(fields.get("total_energy"), observed_local=observed_local,
                                   acquired_boot=acquired_boot)
        elif meter_record is not None and meter_record.arrival > self._reconciled_arrival:
            meter_local = (
                meter_record.acquired_wall.astimezone()
                if meter_record.acquired_wall is not None else observed_local
            )
            tracker.record_history(meter_record.fields.get("total_energy"), observed_local=meter_local,
                                   acquired_boot=meter_record.acquired_boot)
        # A pre-seed burst has no state observation to make: absent state
        # would read as "not charging" and stop a session that is still running.
        if complete:
            accepted = tracker.observe(
                fields, counter_fresh=counter_fresh, vehicle_fresh=vehicle_fresh,
                observed_local=observed_local, acquired_wall=acquired_wall, acquired_boot=acquired_boot,
                total_step_wh=tracker.total_step_wh if total_fresh else None,
                total_step_accepted=total_fresh and tracker.total_step_accepted,
            )
            if fields.get("state") != 3:
                self._counter_observation = None
                self._counter_arrival = None
                self._observed_stop = {
                    key: fields[key] for key in ("state", "state_label", "session_energy", "elapsed", "vehicle")
                    if key in fields
                }
            elif counter_fresh:
                self._counter_observation = accepted
                self._counter_arrival = counter_arrival if accepted is not None else None
            elif "session_energy" in fields and (
                counter_arrival is None or counter_arrival != self._counter_arrival
            ):
                self._counter_observation = self._counter_arrival = None
            # The stop stamp rides the accumulated view (issue #122): the
            # tracker's charging_stopped_at is what the document should
            # carry. It merges only once one exists -- seeded from the
            # document or stamped on a stop -- or to clear one that did, so
            # payloads stay byte-identical until the first stamp, and a
            # tracker that never saw a stamp never writes the field at all.
            if (
                tracker.charging_stopped_at is not None
                or tracker.stamp_adopted
                or "charging_stopped_at" in self._latest
            ):
                self._latest["charging_stopped_at"] = tracker.charging_stopped_at
                if fields.get("state") != 3:
                    self._observed_stop["charging_stopped_at"] = tracker.charging_stopped_at
            if tracker.stamp_write_pending:
                # One forced write per charging block's stop: the same write
                # the state change already owes the policy, published at the
                # apply instead of the next gap-open scheduler opportunity,
                # so a reload right after the stop finds the field. The flag
                # is consumed here; a write that fails leaves the policy's
                # forced flag armed for the next tick's publish_pending.
                tracker.stamp_write_pending = False
                self.policy.forced = True
        elif (
            "state" in fields and fields["state"] != 3
            or "session_energy" in fields
        ):
            self._counter_observation = self._counter_arrival = None
        self._applies += 1
        if status_fresh:
            self._latest_fresh_apply = self._applies
        # The history accumulator's charging interval resolves on every apply
        # (issue #94); rollover and session-close flushes fired inside the
        # record/observe calls above.
        tracker.consider_history_flush()
        # Run after the full tracker update: a rollover drain can happen
        # before observe() has updated the open interval in this same apply.
        valid_observation = status_fresh and complete and _is_number(fields.get("state"))
        if (
            self._day_close is not None and valid_observation
            and tracker.seeded and not tracker.session_recovery_pending
        ):
            if tracker.state != 3:
                self._startup_charge_day = None
            elif not self._day_close_ready:
                # History prices the cumulative span, not just this process's
                # measured interval. Keep that older start out of metering.
                anchor = fields.get("pricing_observed_at")
                if anchor is None:
                    delay = 0 if observed_at is None else max(0, self.policy.clock() - observed_at)
                    anchor = _utcnow() - timedelta(seconds=delay)
                elapsed = tracker.last_charging_elapsed
                self._startup_charge_day = date.min
                if _is_number(elapsed) and elapsed >= 0:
                    try:
                        self._startup_charge_day = (
                            anchor - timedelta(seconds=elapsed)
                        ).astimezone().date()
                    except (OverflowError, ValueError):
                        pass  # Unknown start: keep the hold until a confirmed stop.
            self._day_close_ready = True
        self._check_day_close(observation_day=observation_day if valid_observation else None)
        # Finish marker attempts before status can trigger a History read. The
        # shared per-check budget bounds this to three reads and three commits.
        self._consider_publish()
        tracker.consider_session_checkpoint()


def mqtt_health_fields(mqtt):
    """The ``status/health`` transport facts for the current MQTT state.

    ``mqtt_connected`` is the usable path to the charger: our broker link is up
    **and** the gateway has not announced ``disconnected``. The Last Will is
    broker-side evidence that the charger is gone even while our own link stays
    healthy, so it must clear the field. ``mqtt_announced`` keeps the raw
    announce view (``None`` until the first announcement) and
    ``mqtt_last_lwt_at`` when the Last Will last fired.

    The subscription grant is deliberately not part of ``mqtt_connected``: a
    connected broker with a denied subscription is the degraded case where
    ``source`` stays ``http`` while the link is up.
    """
    announced = mqtt.announced
    return {
        "mqtt_connected": mqtt.connected and announced is not False,
        "mqtt_announced": announced,
        "mqtt_last_lwt_at": mqtt.last_lwt_at,
    }


def write_transport_health(
    db, source, mqtt_connected, announced=None, last_lwt_at=None, counter=None
):
    """Publish the active status source into status/health (merge semantics).

    Merged, never replaced: the watchdog owns the rest of the document and its
    writes merge too, so neither can clobber the other's fields. The write
    carries the rolling write counts (issue #96): this document's own
    transition-driven cadence is what exposes them, so the counter never
    costs a write.
    """
    counter = counter or WriteCounter()
    try:
        db.collection("status").document("health").set(
            {
                "source": source,
                "mqtt_connected": mqtt_connected,
                "mqtt_announced": announced,
                "mqtt_last_lwt_at": last_lwt_at,
                "updated_at": firestore.SERVER_TIMESTAMP,
                **counter.health_fields(),
            },
            merge=True,
        )
    except Exception as exc:
        counter.note_failure(exc)
        log(f"health transport write failed ({exc.__class__.__name__}: {exc})")
    else:
        counter.record("health")


# Publish a complete rewrite before the worker can remove its head.
_snapshots_ready = threading.Condition()


def dequeue_latest(snapshots, timeout):
    """Take the head atomically, releasing the rewrite lock while waiting."""
    with _snapshots_ready:
        if not _snapshots_ready.wait_for(lambda: not snapshots.empty(), timeout):
            raise queue.Empty
        return snapshots.get_nowait()


def enqueue_latest(snapshots, snapshot):
    """Queue a delivered snapshot for the apply worker without losing an edge.

    Only the newest telemetry at an unchanged ``state`` and ``vehicle`` is
    worth applying. Changes to either value are kept in order behind the
    queued snapshots so a busy worker can still see both kinds of edges.

    The bound reserves room for the edges: coalescing removes repeated telemetry
    only, and the queue holds ``MQTT_PENDING_SNAPSHOTS`` telemetry slots plus
    ``MQTT_PENDING_EDGES`` distinct-state records, so a blocked worker cannot
    lose a session by having its transitions mistaken for redundant telemetry.
    Past that bound — a genuinely stuck worker — the oldest record is
    dropped and that loss is logged, never silently absorbed.

    The whole ``Snapshot`` record travels, not just its fields: its arrival and
    seeded-at-flush flag are what the worker orders it by.
    """
    with _snapshots_ready:
        pending = []
        while True:
            try:
                pending.append(snapshots.get_nowait())
            except queue.Empty:
                break
        capacity = snapshots.maxsize or MQTT_PENDING_QUEUE
        records = _coalesce(pending + [snapshot])
        if len(records) > capacity:
            overflow = len(records) - capacity
            dropped = records[:overflow]
            records = records[overflow:]
            log(
                f"mqtt snapshot backlog over capacity ({capacity}); dropped {overflow} record(s) "
                f"({_overflow_breakdown(dropped)}), oldest state {dropped[0].fields.get('state')}"
            )
        for record in records:
            snapshots.put_nowait(record)
        _snapshots_ready.notify_all()


def _overflow_breakdown(records):
    count = dict.fromkeys(("state edges", "vehicle reports/edges", "counter witnesses", "telemetry", "liveness"), 0)
    previous = None
    for record in records:
        if not record.status_fresh:
            count["liveness"] += 1
            continue
        if previous is not None and record.fields.get("state") != previous.get("state"):
            count["state edges"] += 1
        elif record.vehicle_fresh or (previous is not None and record.fields.get("vehicle") != previous.get("vehicle")):
            count["vehicle reports/edges"] += 1
        elif record.counter_fresh and _is_number(record.fields.get("session_energy")):
            count["counter witnesses"] += 1
        else:
            count["telemetry"] += 1
        previous = record.fields
    return ", ".join(f"{kind}: {total}" for kind, total in count.items())


def _coalesce(pending):
    """Collapse repeated telemetry; keep edges and explicit vehicle witnesses."""
    kept = []
    liveness = None
    for record in pending:
        if not record.status_fresh:
            if liveness is None or record.arrival > liveness.arrival:
                liveness = record
            continue
        if (
            kept
            and (not kept[-1].vehicle_fresh or record.vehicle_fresh)
            and all(
                kept[-1].fields.get(key) == record.fields.get(key)
                for key in ("state", "vehicle")
            )
        ):
            # Never transfer the witness to a later arrival: HTTP may have
            # put its watermark between the explicit report and cached data.
            previous = kept[-1]
            if not record.total_fresh:
                meter = previous if previous.total_fresh and _is_number(previous.fields.get("total_energy")) else previous.meter_record
                if meter is not None:
                    # Carry the meter's original arrival and clocks, without
                    # promoting its dropped session/vehicle observations.
                    record = record._replace(meter_record=meter)
            kept[-1] = record
        else:
            kept.append(record)
    if liveness is not None:
        # Newer mapped status already proves liveness; otherwise keep one
        # record at the tail, without letting it replace a status observation.
        if not kept or liveness.arrival > kept[-1].arrival:
            kept.append(liveness)
    return kept
