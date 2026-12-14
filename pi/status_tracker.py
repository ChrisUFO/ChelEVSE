"""The status tracker: status-derived state across ticks and restarts.

Extracted from ``bridge.py`` (behavior-preserving move): the charging-state
machine, session finalize/merge logic and interval attribution (issue #122's
stop stamp included), plus the module-level session-merge helpers the tracker
calls. History deltas flow to the accumulator; writes to the tracker's
dependencies.
"""

import math
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from functools import partial
from uuid import uuid4

from firebase_admin import firestore
from google.api_core.exceptions import (
    AlreadyExists, FailedPrecondition, InvalidArgument, NotFound, PermissionDenied, Unauthenticated,
)
from google.cloud.firestore_v1 import FieldFilter
from google.cloud.firestore_v1.field_path import FieldPath

from history_accumulator import HISTORY_FLUSH_SEC, HistoryAccumulator
from parsing import (
    INTERVAL_STEP_FLOOR_WH,
    _gap_seconds,
    _interval_clock,
    _interval_step_allowance,
    _is_number,
)
from write_counter import WriteCounter


def log(message):
    # seam: tests patch bridge.log (PLAN.md facade rule)
    import bridge  # lazy, call-time only

    return bridge.log(message)


def _utcnow():
    # seam: tests patch bridge._utcnow (PLAN.md facade rule)
    import bridge  # lazy, call-time only

    return bridge._utcnow()


def capture_observation_clocks():
    """Capture the wall/boottime pair before waiting to apply a status response."""
    return _utcnow(), _interval_clock()


def _localnow():
    # seam: tests patch bridge._localnow (PLAN.md facade rule)
    import bridge  # lazy, call-time only

    return bridge._localnow()


# Retry a failed status/current seed at most this often while running.
SEED_RETRY_INTERVAL = 30
# Two session records whose intervals touch within this window are the same
# charger session (the firmware keeps cumulative counters while plugged in).
SESSION_MERGE_TOLERANCE = 120
# While plugged in, a cumulative continuation may span a long idle gap (nightly
# scheduled charging); beyond this the previous record is too old to assume the
# same plug-in event and is left as its own session.
SESSION_MERGE_MAX_GAP = 48 * 3600
# The owner's decision for a counter cleared at a boundary no observation
# covered (#245 PR-3). The merge's direction test sees that the counter was
# cleared (the block's first live reading is below the previous document's
# stored close) but cannot see *whether the car stayed plugged in* across it: a
# firmware clear mid-plug-in and an unplug/replug during the bridge's downtime
# produce the same stored evidence -- a prior document and a from-zero block.
# "split" makes the cleared epoch its own document (exact energy, honest id and
# spans); "fuse" folds it into the previous one (exact energy, but a genuine
# replug after a short prior block would take the old id and start). The
# arbiter ranked a false merge the worse direction, so the recorded decision is
# split. Flip the constant to "fuse" to change it: the code has no second copy.
CLEARED_EPOCH_POLICY = "split"
# The counter step across a block boundary that still reads as one continuous
# counter: ~883 Wh at the plausibility ceiling over 120 s (#229, Half B).
# This is a fixed vouching limit, not the live observation gap: changing
# polling must not make missed replugs more likely to fuse.
# The real carried cases creep 0.05-2.1 Wh across the boundary, and a replug
# the bridge missed moves the counter far more than a window can deliver.
BOUNDARY_STEP_WINDOW_S = 120.0
# Consecutive not-charging ticks that must report the vehicle absent before the
# plug-in boundary is taken. One absent reading is not a disconnect: a charger
# restarting its pilot, or one corrupt snapshot, reports the car gone while it
# is still plugged in, and acting on that tick splits one plug-in into two
# records (#240). A genuine unplug stays absent for many ticks, so the boundary
# lands one poll later and is otherwise unchanged.
VEHICLE_GONE_TICKS = 2
# Charging intervals kept per session record. A merge appends the newly closed
# interval and folds anything past this many into the oldest retained one, so the
# retained list still accounts for the session's whole energy while the document
# stays small (a record is one Firestore document).
MAX_SESSION_INTERVALS = 100
OPEN_FIELD = "open"
COVERED_STATUS_UPDATES = "covered_status_updates"
MAX_STATUS_RECEIPTS = 8
SESSION_CHECKPOINT_SEC = HISTORY_FLUSH_SEC
# Bound the periodic lock hold well below the systemd 90 s stop window.
PERIODIC_SESSION_RPC_BUDGET_SEC = 5
MAX_DEFERRED_SESSION_OBSERVATIONS = 256


@dataclass
class _SessionTarget:
    """CAS state only; never used to recalculate a latched block's figures."""

    id: str
    stored: dict | None = None
    version: object = None
    attempted: dict | None = None
    settles_rebase: tuple | None = None
    seed_overlap: tuple | None = None

    @classmethod
    def from_snapshot(cls, snapshot):
        return cls(snapshot.id, snapshot.to_dict(), snapshot.update_time)


@dataclass(eq=False)
class _CounterObservation:
    block: object
    ordinal: int
    energy: float
    revisions: tuple = ()


@dataclass(frozen=True)
class _CounterRebase:
    energy: float
    at: datetime


@dataclass
class _SeedCloseOverlap:
    wh: float = 0.0


@dataclass(frozen=True)
class _PositiveSample:
    energy: float
    elapsed: float
    at: datetime
    boot: float
    interval_wh: float
    session_wh: float
    reset_seen: bool
    carried: bool
    spanned_reset: bool
    live_pair_wh: float | None
    step_rejected: bool
    rolled_back: bool
    counter_rebase: _CounterRebase | None
    counter: _CounterObservation
    vehicle_connected: bool
    plug_in_live_before: bool
    basis_days: tuple


@dataclass
class _MarkerObligation:
    id: str
    target: _SessionTarget
    generation: tuple | None
    attempted_open: dict | None
    adopted_open: bool = False
    retirement_attempt: dict | None = None
    retirement_basis: tuple | None = None
    release_if_foreign: bool = False
    metadata_only: bool = False

    def adopts(self, payload):
        return self.attempted_open is not None and payload == self.attempted_open

    def authorizes(self, generation):
        return generation is not None and (
            generation == self.generation
            or (self.adopted_open and generation == _session_generation(self.attempted_open))
        )


def _session_generation(payload):
    if (
        payload and payload.get(OPEN_FIELD) is True
        and all(payload.get(key) is not None for key in ("writer", "seq"))
    ):
        return payload["writer"], payload["seq"]
    return None


class _SessionConflict(Exception):
    """The target no longer contains the version this projection owns."""


class _MoveResult(Enum):
    CONFIRMED = auto()
    RETRY = auto()
    CONFLICT = auto()


@dataclass
class _CheckpointMove:
    source: _SessionTarget
    destination: _SessionTarget
    source_after: dict | None
    payload: dict
    checkpoint: bool
    local_basis: tuple | None
    acknowledgement_uncertain: bool = False


def _session_update_fields(stored, payload):
    fields = {
        FieldPath(key).to_api_repr(): value for key, value in payload.items()
        if key not in stored or stored[key] != value
    }
    fields.update({
        FieldPath(key).to_api_repr(): firestore.DELETE_FIELD
        for key in stored.keys() - payload.keys()
    })
    # A no-op still validates the version the projection was built against.
    return fields or {"wh": payload["wh"]}


def _session_rpc_options(write_timeout):
    if write_timeout is None:
        return {}
    timeout = write_timeout()
    if timeout <= 0:
        raise TimeoutError("session RPC budget exhausted")
    return {"retry": None, "timeout": timeout}


class StatusTracker:
    """Status-derived state carried across ticks and bridge restarts."""

    def __init__(self, db, history=None, counter=None):
        self.db = db
        # The history accumulator (issue #94): record_history attributes
        # deltas here; the flush points are rollover / session close / the
        # charging interval / shutdown. Injectable for the tests.
        self.history = history or HistoryAccumulator(db, counter=counter)
        # Successful session writes are counted here (issue #96); the same
        # counter as the accumulator's, so one injected instance counts all
        # of a run's writes.
        self.counter = counter or WriteCounter()
        self.total_energy = None
        self.total_step_wh = None
        self.total_step_accepted = False
        self.history_seen_at = None
        self.state = None
        self.charger_online = None
        self.session_energy = None
        self.elapsed = None
        self.previous_state = None
        self.has_state = False
        self.last_charging_energy = None
        self.last_charging_elapsed = None
        self._last_positive = None
        self.seeded = False
        self.seed_retry_at = 0.0
        self.pending_sessions = {}
        self._pending_targets = {}
        self._pending_live_basis = {}
        self._closes_waiting_for_candidate = deque()
        self._prefix_close_pending = None
        self.writer = uuid4().hex
        self._seq = 0
        self._seed_revision = None
        self._seed_only = False
        self._receipt_block = object()
        self._buffered_receipt_block = object()
        self._receipt_ordinal = 0
        self._last_acknowledged_counter = None
        self._charging_observation = None
        self._checkpoint_base = None
        self._checkpoint_target = None
        self._checkpoint_move = None
        self._foreign_open_after_move = set()
        self._last_observation = None
        self._open_lookup_done = False
        self._open_retry_at = 0.0
        self._deferred_observations = deque()
        self._session_measurement_incomplete = False
        self._incomplete_absent_ticks = 0
        self._boot_open = None
        self._retiring_marker = None
        self.boot_session_prefix = None
        self.boot_session_version = None
        self.boot_local_projection_bases = {}
        self.boot_live_days = set()
        self.discarded_boot_basis_days = set()
        self._resume_target = None
        self._resume_wh = None
        self._resume_close_at = None
        self._resumed_tail = False
        self._boot_disconnect = False
        self._last_finalized_session_id = None
        self._history_paused_logged = False
        # Charging intervals: the open one while state 3 and the session_energy
        # baseline the next tick's grown-by delta is measured from.
        self.open_interval = None
        self.interval_energy = None
        # Whether *this* observation delivered ``interval_energy`` itself, as a
        # usable charging reading (``counter_fresh``), rather than inheriting it
        # from the MQTT snapshot cache or the persisted boot seed. Per-tick:
        # reset on every observation, set only by a fresh delivery. The
        # continuation rule reads it as the block's opening provenance: only a
        # counter actually delivered while charging may open a cleared epoch
        # (#245 PR-2/PR-3), and an opening equal to the seed is a replay
        # because no tick supplied it.
        self.interval_energy_fresh = False
        self.interval_seen_at = None
        self.interval_fresh_at = None
        self.raw_seen_at = self.raw_reading_wh = None
        self.deliverable_w = None
        self._deliverable_pilot_voltage = None
        # The plug-in's energy accumulated per tick (the same allowed deltas
        # ``_track_interval`` attributes), summed across the counter's epochs.
        # While the charger's session_energy stays monotone it equals the
        # cumulative anyway, but a counter reset -- inside an open interval
        # (#195) or between blocks while the plug-in persisted (#212) --
        # makes that cumulative the last epoch's alone, and this total is
        # then the only energy-complete figure. It restarts at every plug-in
        # boundary -- a boot, or a disconnect observed since boot -- so it
        # never spans two plug-ins, whether or not the charger cleared its
        # counter at the boundary (#229).
        self.session_wh = 0.0
        self._seed_close_overlap = _SeedCloseOverlap()
        self.session_wh_reset_seen = False
        # The plug-in this accumulation is summing is still connected:
        # charging has been observed and the vehicle has not been reported
        # gone across VEHICLE_GONE_TICKS consecutive ticks since. While this
        # holds, a counter that goes backwards at a block boundary -- or lands
        # on exactly 0 -- is a reset the plug-in survived, not a new plug-in:
        # the accumulation rebaselines and keeps every epoch (#212). Two
        # consecutive vehicle-absent ticks clear it, and the next plug-in
        # starts its own accumulation whichever way the charger's counter went
        # (#195, #229, #240).
        self.plug_in_live = False
        self.plug_in_counter_seen = False
        # Consecutive not-charging ticks that have reported the vehicle absent.
        # The boundary above is taken when the run reaches VEHICLE_GONE_TICKS:
        # one bad reading cannot end a plug-in the car never left (#240). Any
        # charging tick resets the run -- charging means the car is plugged in
        # -- and so does a not-charging tick that still reports it present.
        self.vehicle_absent_ticks = 0
        # The accumulation has crossed such a between-blocks reset: the
        # record it closes must span back to the plug-in's observed start
        # (``plug_in_started_at``) so it merges with the pre-reset block's
        # record instead of double-counting it beside it.
        self.session_wh_spanned_reset = False
        # ``plug_in_live`` as the current tick found it, snapshotted at the
        # top of ``observe``: ``_track_interval`` clears it on an unplug-close
        # tick, and ``_finalize_session`` -- which runs after that clear --
        # still has to know the plug-in was the tracker's own (Half B of
        # #229).
        self.plug_in_live_before = False
        # A disconnect has been observed since boot (#229): a plug-in opened
        # after it is the one a carried (un-cleared) counter can belong to.
        # Disconnect means the vehicle was reported absent across
        # VEHICLE_GONE_TICKS consecutive ticks (`_track_interval`), not one bad
        # reading (#240). Monotone -- the fact that *a* disconnect was seen is
        # what licenses the carried test, not how recently. The flag is set
        # once the second consecutive absent tick is observed, which can
        # precede a later close in the same plug-in, so the merge must not read
        # it directly: sampling it into ``plug_in_opened_after_disconnect`` at
        # each plug-in boundary keeps the merge independent of that timing.
        self.vehicle_gone_seen = False
        # Whether that disconnect had already been observed when this plug-in
        # opened (#229): only then is the record before this plug-in a
        # *different* plug-in's, and only then must nothing merge across it.
        # A block the bridge booted into did not see the disconnect that ended
        # the record before it -- the plug-in simply began before the tracker
        # could watch it -- so it keeps the pre-fix merge test, and a boot
        # followed by the plug-in's own unplug still writes one record.
        self.plug_in_opened_after_disconnect = False
        # The counter includes energy carried from a previous plug-in (#229)
        # or a restored counter (#267): use this plug-in's measured growth,
        # not the charger's cumulative.
        self.session_wh_carried = False
        # The block being written up has a ``wh`` figure that covers the
        # whole plug-in -- the per-tick accumulation (a reset was seen, or
        # the plug-in opened carried), or a counter the charger carried into
        # this block at most one observation window's growth and only on a
        # block of a plug-in the tracker watched continue. Only then may the
        # merge trust ``max`` without comparing the charger's timers (Half B
        # of #229); a boot therefore never earns it.
        self.block_carried = False
        # The wall-clock first charging tick of that plug-in: the earliest
        # instant a spanned record may claim.
        self.plug_in_started_at = None
        # The provenance facts of the charging block being written (#245 PR-2),
        # kept per block and read once at finalize: the block's opening counter
        # reading (``block_open_wh`` -- its first live tick's reading, or the
        # seed while no live reading has replaced it), the seeded baseline that
        # tick's step was measured from when the process booted into state 3
        # (``block_seed_wh``, else None), and the first delta that step
        # attributed (``block_first_step_wh``). A merge compares the block's
        # opening with the previous document's ``counter_close_wh`` to decide
        # that the counter continued, and the seeded pair tells it when that
        # step contains energy the previous document already holds. A block
        # that opened on a live edge has no seed, so it never trims.
        self.block_open_wh = None
        self.block_seed_wh = None
        self._seed_step_pending = False
        self.block_first_step_wh = None
        # Whether the block's opening reading came from a usable live charging
        # tick rather than the persisted seed: the guard that rolls a
        # seed-derived close forward reads it so an opening that merely equals
        # the seed is not mistaken for a replay (#245 PR-2). It is also the
        # cleared-epoch gate (#245 PR-3): only an opening this flag marks can
        # prove a boundary, and it is set only from ``counter_fresh`` -- the
        # same per-delivery fact that gates the two-reading clear witness below
        # -- so a seed, an MQTT-cached replay or a non-positive reading never
        # opens F1.
        self.block_open_live = False
        # A positive step this block dropped as undeliverable (#245 PR-2). Its
        # accumulation ``wh`` deliberately excludes that jump, so the raw
        # continuation delta would re-admit exactly the energy the allowance
        # rejected; the merge keeps the legacy accepted basis instead.
        self.block_step_rejected = False
        self.block_rolled_back = False
        # Unlike block-local facts, the veto survives a pause with no write.
        # Identity lets a delayed close acknowledge only the rebase it saw.
        self._counter_rebase = None
        self._settled_close_wh = None
        self._settled_prefix_id = None
        self._counter_epoch = object()
        # The higher figure of the lowest *pair of consecutive* live
        # ``session_energy`` readings this process has observed since the record
        # it is compared with was finalized (#245 PR-2): the tracker's own
        # evidence of a counter epoch boundary. Within one epoch the counter only
        # rises, so two consecutive readings below a stored close mean the
        # counter was cleared, and the continuation rule must not fuse across
        # it. Two, not one, on #240's convention: the firmware can zero
        # ``session_energy`` on a single end-of-charge payload, and one
        # anomalous tick is not a boundary the tracker watched -- acting on it
        # would re-instate, through the legacy ``max``, a baseline the previous
        # block had just corrected. A run is broken by any reading at or above
        # the close, which the pair's own maximum carries. A boot starts it
        # empty -- ``seed`` reads a *persisted* figure, never a live one -- and
        # every newly finalized record restarts it, so the fact covers exactly
        # the readings taken after the candidate it is compared with. Retrying
        # persistence of that same payload is not a new candidate and does not
        # restart it: the retries' own readings are still evidence about it.
        self.live_consecutive_wh = None
        # The last usable live reading observed since that record, the other
        # half of the pair above. Restarted with it, so no pair spans one
        # document's boundary.
        self.live_reading_wh = None
        # The ``charging_stopped_at`` view for status/current (issue #122):
        # the instant charging last ended while still plugged in, or None.
        # The web adopts it as the reconstructed cost anchor on a cold open,
        # so the value is frozen once written (a literal timestamp, never
        # SERVER_TIMESTAMP: the accumulated view republishes it on every
        # later write, and a server stamp would re-resolve each time and
        # move the anchored figure). ``stamp_write_pending`` is the one-shot
        # flag that promotes the stop transition's own status write to a
        # forced write, so the field lands promptly even inside the
        # rate-limit gap; the sink consumes it under the apply lock.
        # ``stamp_adopted`` says the tracker has held a stamp at least once
        # (seeded from the document or stamped on a stop): from then on the
        # field rides every payload -- its value, or None once cleared --
        # so a clear always reaches the document. Before the first stamp
        # the field stays out of the payloads entirely.
        self.charging_stopped_at = None
        self.stamp_write_pending = False
        self.stamp_adopted = False
        self._stop_observation = None

    def seed(self):
        """Seed state from status/current; return True when the read worked.

        A failure leaves ``seeded`` false so later ticks retry: until the
        stored total_energy is known, history cannot attribute downtime energy.
        """
        try:
            snapshot = self.db.collection("status").document("current").get()
            data = snapshot.to_dict() or {}
        except Exception as exc:
            log(f"status seed failed ({exc.__class__.__name__}: {exc})")
            return False
        if not isinstance(data, dict):
            data = {}
        self._note_capability(data)
        total = data.get("total_energy")
        if _is_number(total):
            self.total_energy = float(total)
        state = data.get("state")
        # A stored stop stamp outlives a restart: adopting it keeps the
        # tracker's view aligned with the document, so the first write of
        # the new process carries it forward (writing None here would
        # null the field a cold-opened page still needs) and a later
        # clear -- a new charge or the session's reset -- really clears.
        # This sits outside the ``has_state`` gate below on purpose: a
        # boot seed that failed and retried after live ticks already has
        # state, and skipping adoption there would strand the stored
        # stamp -- the sink's merge gate never opens, so no later clear
        # could reach the document. ``stamp_adopted`` keeps a retry from
        # resurrecting: once this process has held a stamp -- stamped on
        # a stop or adopted -- the stored value never overwrites the view.
        stored_stamp = data.get("charging_stopped_at")
        if isinstance(stored_stamp, datetime) and not self.stamp_adopted:
            self.charging_stopped_at = stored_stamp
            self.stamp_adopted = True
        if not self.has_state and not self._deferred_observations and not self._session_measurement_incomplete:
            # Only the first successful seed establishes the state machine. A
            # retry after live ticks (including queued ticks) restores only
            # the meter baseline, not a newer session state ahead of the FIFO.
            self.state = state
            self.charger_online = data.get("charger_online")
            self.previous_state = state
            self.has_state = _is_number(state)
            self.session_energy = data.get("session_energy")
            self.elapsed = data.get("elapsed")
            if self._stop_observation is None:
                self._stop_observation = (state, self.session_energy)
            if state == 3:
                if _is_number(self.session_energy) and self.session_energy > 0:
                    self.last_charging_energy = self.session_energy
                if _is_number(self.elapsed) and self.elapsed >= 0:
                    self.last_charging_elapsed = self.elapsed
                # A restart mid-charge must not fold the whole session's energy
                # into the interval it opens on the first tick: the stored
                # session_energy is the baseline that tick's delta grows from.
                if _is_number(self.session_energy) and self.session_energy >= 0:
                    self.interval_energy = self.session_energy
                    # A persisted baseline, not this process's observation: a
                    # block opening on it is a replay whose close the seed
                    # alone supplies (#245 PR-2). ``interval_energy_fresh`` is
                    # per-tick, so a seed never marks it.
                    # Kept as the stale-seed evidence the merge trims with
                    # (#245 PR-2): a baseline below the previous document's
                    # close means this step already counts energy that document
                    # holds.
                    self.block_seed_wh = float(self.session_energy)
                    self._seed_step_pending = True
                    if _usable_opening(self.session_energy) is not None:
                        self._seed_revision = _status_revision(getattr(snapshot, "update_time", None))
                        self._seed_only = True
        self.seeded = True
        self._history_paused_logged = False
        log(f"status seeded: state={state} total_energy={self.total_energy}")
        self._resume_open_session()
        return True

    def _resume_open_session(self, *, write_timeout=None):
        """Resolve the explicit marker before accepting any session observations."""
        if self._open_lookup_done:
            return True
        now = time.monotonic()
        if now < self._open_retry_at:
            return False
        self._open_retry_at = now + SEED_RETRY_INTERVAL
        try:
            snapshots = list(
                self.db.collection("sessions")
                .where(filter=FieldFilter(OPEN_FIELD, "==", True))
                .limit(2)
                .stream(**_session_rpc_options(write_timeout))
            )
            if len(snapshots) > 1:
                raise ValueError("multiple open session documents")
            if snapshots:
                target = _SessionTarget.from_snapshot(snapshots[0])
                if target.version is None:
                    raise ValueError("open session has no update time")
                # An open document in this writer's namespace is already its
                # own projection, never a previous process's merge base.
                if target.stored.get("writer") != self.writer:
                    self._boot_open = target
                    self.boot_session_prefix = (target.id, target.stored)
                    self.boot_session_version = _version_key(target.version)
            self._open_lookup_done = True
        except Exception as exc:
            log(f"open session lookup failed ({exc.__class__.__name__}: {exc}); will retry")
        return self._open_lookup_done

    def _classify_open_session(self, data, counter_fresh, vehicle_fresh, write_timeout):
        """A cached state or an omitted vehicle field cannot decide a boundary."""
        target = self._boot_open
        state = data.get("state")
        vehicle = data.get("vehicle")
        charging = state == 3
        stored = target.stored
        close = _usable_reading(stored.get("counter_close_wh"))
        if charging:
            reading = _usable_reading(data.get("session_energy"))
            if not counter_fresh or reading is None:
                return False
        elif not (_is_number(state) and vehicle_fresh and _usable_reading(vehicle) is not None):
            return False

        wh = _usable_reading(stored.get("wh"))
        disconnected = not charging and vehicle == 0
        self._boot_open = None
        self.last_charging_energy = self.last_charging_elapsed = None
        self.previous_state = None
        self.interval_energy = self.block_seed_wh = None
        self._seed_step_pending = False
        if disconnected:
            self._clear_status_receipts()
            self.vehicle_gone_seen = True
            self._boot_disconnect = True
        elif close is not None and wh is not None:
            self._seed_revision, self._seed_only = None, False
            self.interval_energy = self.block_seed_wh = close
            self._seed_step_pending = True
            self.plug_in_started_at = stored.get("started_at")
            self.plug_in_live = True
            self.plug_in_counter_seen = True  # The stored close was already observed.
            self._resume_target = target
            self._resume_wh = wh
            log(f"session resumed: {target.id} left open at {wh:g} Wh (close {close:g} Wh)")
            corroborated_stop = counter_fresh and close > 0 and _usable_reading(data.get("session_energy")) == close
            if charging or not corroborated_stop:
                self._resumed_tail = True
                ended_at = stored.get("ended_at")
                if isinstance(ended_at, datetime) and ended_at.utcoffset() is not None:
                    self._resume_close_at = ended_at
                self._checkpoint_base = (
                    {**stored, "_id": target.id}, target, (stored, _version_key(target.version), {}, {}),
                )
                return True

        if self._resume_target is not target:
            self._clear_status_receipts()
        self._close_open_document(target, write_timeout=write_timeout)
        return True

    def _owe_marker(self, target, *, metadata_only=False):
        if target is None:
            return None
        obligation = self._retiring_marker
        if obligation is not None:
            return obligation if obligation.target is target else None
        generation = _session_generation(target.stored)
        attempted_open = target.attempted if _session_generation(target.attempted) else None
        if not attempted_open and (target.stored or {}).get(OPEN_FIELD) is not True and not metadata_only:
            return None
        obligation = _MarkerObligation(target.id, target, generation, attempted_open,
                                       metadata_only=metadata_only)
        self._retiring_marker = obligation
        return obligation

    def _close_open_document(self, target, *, write_timeout=None):
        obligation = self._owe_marker(target, metadata_only=True)
        if obligation is None:
            return False
        return self._probe_marker(obligation, write_timeout=write_timeout, refresh=False)

    def _probe_marker(self, obligation, *, write_timeout, refresh=True):
        """Resolve exactly the frozen marker, allowing only metadata deletion."""
        if self._owning_close(obligation) is not None:
            return False
        target = obligation.target
        fields = {key: firestore.DELETE_FIELD for key in (OPEN_FIELD, "writer", "seq")}
        current = target
        committed_retirement = False
        try:
            ref = self.db.collection("sessions").document(obligation.id)
            for _ in range(2):
                if refresh or obligation.attempted_open is not None or obligation.retirement_attempt is not None:
                    current = _SessionTarget.from_snapshot(ref.get(**_session_rpc_options(write_timeout)))
                generation = _session_generation(current.stored)
                if current.stored is None or current.stored.get(OPEN_FIELD) is not True:
                    if obligation.retirement_attempt is not None and current.stored == obligation.retirement_attempt:
                        self.counter.record("session")
                        committed_retirement = True
                    break
                if self._hand_back_marker(obligation, current):
                    return True
                if obligation.adopts(current.stored):
                    if not obligation.adopted_open and target.stored != current.stored:
                        self.counter.record("session")
                    obligation.adopted_open = True
                elif not obligation.authorizes(generation):
                    if obligation.release_if_foreign:
                        self._foreign_open_after_move.add(obligation.id)
                        self._retiring_marker = None
                        return True
                    raise _SessionConflict("marker generation changed")
                if current.version is None:
                    raise _SessionConflict("marker has no update time")
                payload = {key: value for key, value in current.stored.items() if key not in fields}
                rpc_options = _session_rpc_options(write_timeout)
                obligation.retirement_attempt = payload
                if self.boot_session_prefix is not None and obligation.id == self.boot_session_prefix[0]:
                    obligation.retirement_basis = self.boot_local_projection_bases.get(_version_key(current.version))
                try:
                    result = ref.update(
                        fields, option=self.db.write_option(last_update_time=current.version), **rpc_options,
                    )
                except (FailedPrecondition, NotFound):
                    refresh = True
                    continue
                current = _SessionTarget(obligation.id, payload, result.update_time)
                committed_retirement = True
                self.counter.record("session")
                break
            else:
                raise _SessionConflict("marker CAS retry exhausted")
        except Exception as exc:
            self.counter.note_failure(exc)
            log(f"session marker retirement pending for {obligation.id} ({exc}); will retry")
            return False
        self._retiring_marker = None
        if committed_retirement and obligation.retirement_basis is not None:
            self.boot_local_projection_bases[_version_key(current.version)] = obligation.retirement_basis
        if obligation.metadata_only:
            if committed_retirement:
                target.stored, target.version, target.attempted = current.stored, current.version, None
                if target is self._resume_target and self._checkpoint_base is None:
                    self._resume_wh = _usable_reading(target.stored.get("wh"))
            elif target is self._resume_target:
                self._resume_target = self._resume_wh = None
        elif target is self._resume_target:
            self._resume_target = self._resume_wh = None
        log(f"session marker retired: {obligation.id}")
        return True

    def _hand_back_marker(self, obligation, current):
        active = self._checkpoint_target
        generation = _session_generation(current.stored)
        if (
            active is not None and active.id == obligation.id and self.open_interval is not None
            and generation is not None and generation[0] == self.writer
            and generation not in (obligation.generation, _session_generation(obligation.attempted_open))
            and (current.stored == active.attempted or current.stored == active.stored)
        ):
            if current.stored == active.attempted:
                self.counter.record("session")
            active.stored, active.version, active.attempted = current.stored, current.version, None
            self._retiring_marker = None
            return True
        return False

    def _retry_marker_retirement(self, *, write_timeout=None):
        if self._retiring_marker is not None:
            self._probe_marker(self._retiring_marker, write_timeout=write_timeout)

    def _owning_close(self, marker):
        if marker is not None and self._pending_targets.get(marker.id) is marker.target:
            return self.pending_sessions.get(marker.id)
        return None

    def maybe_seed(self):
        """Retry a failed seed on later ticks, at most once per interval."""
        if self.seeded:
            if self._resume_open_session():
                self._replay_session_observations()
            return
        now = time.monotonic()
        if now < self.seed_retry_at:
            return
        self.seed_retry_at = now + SEED_RETRY_INTERVAL
        self.seed()

    def observe(
        self, data, counter_fresh=True, *, vehicle_fresh=True, observed_local=None,
        acquired_wall=None, acquired_boot=None, total_step_wh=None, total_step_accepted=False,
    ):
        """Track charging state from a successful tick; finalize ended sessions.

        ``counter_fresh`` says this observation's ``session_energy`` was newly
        delivered (a fresh HTTP poll, or an MQTT burst that carried the counter
        field), rather than inherited from the MQTT snapshot cache by a
        liveness-only burst. Only a new delivery can supply clear evidence,
        a live block opening or close-tick credit. ``total_step_wh`` is the
        lifetime meter's step on this observation, not a cached reading.
        ``total_step_accepted`` says history accepted that same step.

        Return a receipt handle for a usable charging sample. If its session
        update is buffered, the handle can acknowledge status writes now,
        but joins the session's receipts only when the sample is replayed.
        """
        observation = (
            data.copy(), counter_fresh, vehicle_fresh,
            _utcnow() if acquired_wall is None else acquired_wall,
            _interval_clock() if acquired_boot is None else acquired_boot,
            _localnow() if observed_local is None else observed_local,
            total_step_wh, total_step_accepted,
        )
        self._observe_stop_stamp(data, observation[3])
        if self._session_measurement_incomplete:
            self.state = data.get("state")
            if not self._resume_open_session() or not self._resolve_prefix_close():
                return
            # Do not join either side of lost evidence. Only a fresh unplug
            # boundary can restart measurement without inheriting that epoch.
            if self.state == 3 or not vehicle_fresh or _usable_reading(data.get("vehicle")) != 0:
                self._incomplete_absent_ticks = 0
                return
            self._incomplete_absent_ticks += 1
            if self._incomplete_absent_ticks < VEHICLE_GONE_TICKS:
                return
            self._session_measurement_incomplete = False
            self.previous_state = None
            self.last_charging_energy = self.last_charging_elapsed = None
            self.interval_energy = self.interval_seen_at = None
            self.raw_reading_wh = self.raw_seen_at = None
            self.vehicle_absent_ticks = VEHICLE_GONE_TICKS - 1
            log("session measurement resumed after a confirmed unplug")
        self._queue_session_observation(observation)
        accepted = self._replay_session_observations() if self._resume_open_session() else None
        if len(self._deferred_observations) > MAX_DEFERRED_SESSION_OBSERVATIONS:
            self._deferred_observations.clear()
            self._buffered_receipt_block = object()
            self._session_measurement_incomplete = True
            self._incomplete_absent_ticks = 0
            self.state = data.get("state")
            log("session measurement incomplete: deferred observation limit exceeded; "
                "discarded backlog and waiting for a confirmed unplug")
            return
        if accepted is not None or self._prefix_close_pending is None or not self._deferred_observations:
            return accepted
        if data.get("state") != 3:
            # Metadata after a buffered stop must not inherit the charging counter.
            self._buffered_receipt_block = object()
            return None
        energy = _usable_opening(data.get("session_energy")) if counter_fresh else None
        if energy is not None:
            # A receipt belongs to this exact sample, not to the last processed
            # counter. Hold status acknowledgments with it until session replay.
            buffered = _CounterObservation(self._buffered_receipt_block, 0, energy)
            self._deferred_observations[-1] = (*observation, buffered)
            return buffered

    def _queue_session_observation(self, observation):
        pending = self._deferred_observations
        if len(pending) >= 3 and pending[-1][4] <= observation[4] and all(
            _redundant_session_telemetry(pending[i], observation) for i in (-3, -2, -1)
        ):
            # Keep the first two witnesses (edge and debounce) and the latest
            # clock. Never transfer a meter step or receipt to another sample.
            pending.pop()
        pending.append(observation)

    def _resolve_prefix_close(self, *, write_timeout=None):
        if self._prefix_close_pending is not None:
            self._retry_marker_retirement(write_timeout=write_timeout)
            self._flush_pending_session(write_timeout=write_timeout)
            while self._prefix_close_pending is not None:
                if not self._retry_close_candidate(write_timeout=write_timeout):
                    return False
        return True

    def _replay_session_observations(self, *, write_timeout=None, draining=False):
        accepted = None
        while self._deferred_observations:
            if self._prefix_close_pending is not None:
                if draining:
                    break  # The drain retries closes and marker retirement under its timeout.
                if not self._resolve_prefix_close(write_timeout=write_timeout):
                    # Status and the watchdog still need the latest live
                    # state; the session edge uses previous_state instead.
                    self.state = self._deferred_observations[-1][0].get("state")
                    return None
            if write_timeout is not None and write_timeout() <= 0:
                break
            observation = self._deferred_observations.popleft()
            accepted = self._observe_session(*observation, write_timeout=write_timeout, draining=draining)
        return accepted

    @property
    def session_recovery_pending(self):
        return (
            not self._open_lookup_done or self._boot_open is not None
            or self._session_measurement_incomplete
            or self._retiring_marker is not None or bool(self._closes_waiting_for_candidate)
            or self._checkpoint_move is not None
            or bool(self._pending_live_basis)
            or any(target.seed_overlap is not None for target in self._pending_targets.values())
        )

    @property
    def open_session_started_at(self):
        if not isinstance(self.open_interval, dict):
            return None
        started = self.open_interval.get("started_at")
        if isinstance(started, datetime) and self._resumed_tail and self.boot_session_prefix is not None:
            tail = self.boot_session_prefix[1].get("intervals") or []
            interval = _usable_interval(tail[-1]) if isinstance(tail, list) and tail else None
            if interval is not None:
                return min(interval["started_at"], started)
        return started

    def _observe_session(self, data, counter_fresh, vehicle_fresh, observed_at, now,
                         observed_local, total_step_wh, total_step_accepted, buffered_counter=None,
                         *, write_timeout=None, draining=False):
        if buffered_counter is not None:
            buffered_counter.block = None  # Only a replayed live charging sample can claim it.
        self._last_observation = (data, observed_at, now)
        if not draining:
            self._retry_marker_retirement(write_timeout=write_timeout)
        if self._boot_open is not None and not self._classify_open_session(
            data, counter_fresh, vehicle_fresh, write_timeout
        ):
            return
        # Half B of #229: the plug-in a close tick ends was the tracker's own
        # if it was live when the tick arrived -- ``_track_interval`` clears
        # the flag below, before the finalize that needs it.
        self.plug_in_live_before = self.plug_in_live
        if not draining:
            self._flush_pending_session(write_timeout=write_timeout)
            self._retry_close_candidate(write_timeout=write_timeout)
        state = data.get("state")
        self._note_capability(data)
        if state == 3 and not self.plug_in_live:
            # A new plug-in cannot deliver energy over the previous one's
            # charging gap. Reset before stamping this tick's fresh reading.
            self.interval_fresh_at = None
        step_gap = None if self.interval_fresh_at is None else max(0, now - self.interval_fresh_at)
        raw_gap = None if self.raw_seen_at is None else max(0, now - self.raw_seen_at)
        previous_energy = self.interval_energy
        # Seconds between the two charging readings a step is measured across.
        # A monotonic timebase, so a wall-clock jump cannot inflate the
        # allowance; boottime on Linux, so a suspend mid-charge is included and
        # the gap stays the elapsed time rather than the awake time. It spans an
        # outage on purpose, because the energy drawn during one legitimately
        # lands in the recovering tick.
        previous_charging_at = self.interval_seen_at
        gap = None if previous_charging_at is None else now - previous_charging_at
        if gap is None and self.open_interval is not None:
            # A cached opening can witness when charging started without
            # becoming the genuine counter clock used for later steps.
            opened_boot = self.open_interval.get("started_boot")
            if _is_number(opened_boot):
                gap = now - opened_boot
        if gap is not None and gap < 0:
            # Delivery order can disagree with acquisition order. Do not let
            # a backwards timestamp grant elapsed time or remove the power cap.
            gap = 0
        # Reset here and set only by this tick's own delivery: a cached or
        # seeded figure is timing evidence, never a counter opening (#245
        # PR-3).
        self.interval_energy_fresh = False
        if state == 3:
            energy = data.get("session_energy")
            if not counter_fresh and (self._resumed_tail or self.interval_energy is not None):
                energy = None
            if _is_number(energy) and energy >= 0:
                self.last_charging_energy = energy
                self.interval_energy = energy
                # This tick itself supplied the reading a block opening here
                # would use, so that opening is a live observation -- but only
                # when the counter was newly delivered, not replayed from the
                # MQTT snapshot cache (#245 PR-2/PR-3).
                self.interval_energy_fresh = bool(counter_fresh)
                if counter_fresh and _usable_reading(energy) is not None:
                    self._seed_only = False
                    self.interval_seen_at = now if self.interval_seen_at is None else max(self.interval_seen_at, now)
                    self.interval_fresh_at = now if self.interval_fresh_at is None else max(self.interval_fresh_at, now)
            elapsed = data.get("elapsed")
            if _is_number(elapsed) and elapsed >= 0:
                self.last_charging_elapsed = elapsed
        vehicle = _usable_reading(data.get("vehicle")) if vehicle_fresh else None
        connected = None if vehicle is None else vehicle != 0
        delta = self._track_interval(
            state == 3, previous_energy, gap, connected, observed_at, now,
            step_gap=step_gap, raw_gap=raw_gap, previous_charging_at=previous_charging_at,
        )
        closing = self.has_state and self.previous_state == 3 and state != 3
        close_credited = False
        if closing and self.open_interval is not None and counter_fresh:
            credit = self._credit_close_tick(
                data.get("session_energy"), total_step_wh, total_step_accepted, now, gap, step_gap,
            )
            if credit is not None:
                delta, close_credited = credit, True
        self._attribute_session_delta(delta, observed_local)
        if delta > 0:
            basis_days = self.open_interval.setdefault("basis_days", {})
            day = observed_local.date().isoformat()
            basis_days[day] = basis_days.get(day, 0.0) + delta
        if (
            delta > 0 and self._resume_target is not None and self.boot_session_prefix is not None
            and self._resume_target.id == self.boot_session_prefix[0]
        ):
            self.boot_live_days.add(observed_local.date().isoformat())
        if closing:
            # A seeded state lets the first tick after a restart close a
            # session that ended while the bridge was down; with no seed the
            # first tick only establishes state.
            self._finalize_session(data, observed_at=observed_at, observed_boot=now, close_credited=close_credited,
                                   write_timeout=write_timeout)
            # The session edge is a history flush point (issue #94): the
            # energy observed during the session lands before the tracker
            # goes quiet. An empty accumulator is a no-op, so an interval
            # flush that just fired cannot double it.
            self.history.flush("session close", write_timeout=write_timeout)
        if (
            state != 3 and self.vehicle_absent_ticks >= VEHICLE_GONE_TICKS
            and self._resumed_tail and self.open_interval is None and self._resume_target is not None
        ):
            self._close_open_document(self._resume_target, write_timeout=write_timeout)
            self._resumed_tail = False
            self._resume_close_at = None
            self._checkpoint_base = self._checkpoint_target = None
        self.previous_state = state
        self.has_state = True
        self.state = state
        self.session_energy = data.get("session_energy")
        self.elapsed = data.get("elapsed")
        # This tick's live reading for the continuation rule's boundary
        # evidence (#245 PR-2). Sampled after the finalize above so a close
        # tick's own reading lands in the fact: that reading is the first
        # observation *after* the document just written, and a cleared counter
        # reports 0 on the unplug ticks while a carried one keeps its figure.
        # A value an MQTT liveness-only burst replayed from the snapshot cache
        # is not a new sample (``counter_fresh``): counting it would let one
        # reported zero arm the two-reading veto and re-instate the carried
        # baseline the continuation rule had just removed.
        reading = _usable_reading(self.session_energy) if counter_fresh else None
        if reading is not None:
            if state != 3 and _live_clear_witnessed(
                max(self.live_reading_wh, reading) if self.live_reading_wh is not None else None,
                self.interval_energy,
            ):
                self._clear_settled_close()
            self.raw_seen_at = now if self.raw_seen_at is None else max(self.raw_seen_at, now)
            self.raw_reading_wh = reading
            if self.live_reading_wh is not None:
                pair = max(self.live_reading_wh, reading)
                if self.live_consecutive_wh is None or pair < self.live_consecutive_wh:
                    self.live_consecutive_wh = pair
            self.live_reading_wh = reading
        if state == 3 and self.interval_energy_fresh and _usable_opening(reading) is not None:
            self._receipt_ordinal += 1
            observation = buffered_counter or _CounterObservation(self._receipt_block, self._receipt_ordinal, reading)
            observation.block, observation.ordinal = self._receipt_block, self._receipt_ordinal
            self._charging_observation = observation
            if observation.revisions:
                self._last_acknowledged_counter = observation
            if _usable_reading(elapsed) is not None:
                self._last_positive = _PositiveSample(
                    energy, elapsed, observed_at, now, self.open_interval["wh"], self.session_wh,
                    self.session_wh_reset_seen, self.session_wh_carried, self.session_wh_spanned_reset,
                    self.live_consecutive_wh, self.block_step_rejected, self.block_rolled_back,
                    self._counter_rebase,
                    self._charging_observation,
                    _vehicle_connected(data), self.plug_in_live_before,
                    tuple(self.open_interval.get("basis_days", {}).items()),
                )
            return self._charging_observation

    def _clear_status_receipts(self):
        self._seed_revision = self._charging_observation = None
        self._seed_only = False
        self._receipt_block = object()
        self._last_acknowledged_counter = None

    def proves_status_counter(self, observation):
        return isinstance(observation, _CounterObservation) and observation.block in (
            self._receipt_block, self._buffered_receipt_block,
        )

    def note_status_revision(self, observation, update_time):
        if self.proves_status_counter(observation):
            revision = _status_revision(update_time)
            if revision is not None:
                observation.revisions = _recent_revisions((revision, *observation.revisions))
                if observation.block is self._receipt_block:
                    self._last_acknowledged_counter = observation

    def _attribute_session_delta(self, delta, observed_local):
        """Hook for archive reconciliation's per-observation basis."""

    def _credit_close_tick(self, energy, total_step_wh, total_step_accepted, now, gap, step_gap):
        reading = _usable_reading(energy)
        previous = _usable_reading(self.interval_energy)
        if reading is None or previous is None or reading <= previous:
            return None
        step = reading - previous
        elapsed = 0 if gap is None else gap
        deliverable_gap = elapsed if step_gap is None else step_gap
        if step > _interval_step_allowance(elapsed) or self._judged_rise(
            reading, previous, deliverable_gap, report=False,
        ):
            reason = f"{step:+.0f} Wh in {_gap_seconds(elapsed)} is not energy the charger could deliver"
        elif (
            total_step_wh is None or total_step_wh < 0
            # Converting a difference of cumulative kWh floats to Wh can put
            # an exact decimal tie a fraction above the inclusive boundary.
            or abs(total_step_wh - step) > INTERVAL_STEP_FLOOR_WH + 1e-7
        ):
            meter = (
                "total_energy step is unknown" if total_step_wh is None
                else f"total_energy moved {total_step_wh:+.0f} Wh"
            )
            reason = f"session_energy {step:+.0f} Wh but {meter}"
        elif not total_step_accepted:
            reason = f"history rejected the total_energy step of {total_step_wh:+.0f} Wh"
        else:
            step = self._unsettled_step(step, previous)
            self._note_seed_step(previous, reading, step)
            self.open_interval["wh"] += step
            self.session_wh += step
            self.last_charging_energy = self.interval_energy = reading
            self.interval_seen_at = now if self.interval_seen_at is None else max(self.interval_seen_at, now)
            self.interval_fresh_at = now if self.interval_fresh_at is None else max(self.interval_fresh_at, now)
            self._seed_only = False
            return step
        log(
            f"close tick not credited: {reason}; "
            f"the interval closes on its last charging reading {previous:g} Wh"
        )
        return None

    def _clear_settled_close(self):
        self._settled_close_wh = None
        self._settled_prefix_id = None
        self._counter_epoch = object()

    def _unsettled_step(self, step, previous):
        # Use the raw step for plausibility and agreement, then exclude the
        # part already represented by the selected prefix.
        if step > 0 and self._settled_close_wh is not None:
            step -= min(step, max(0.0, self._settled_close_wh - previous))
        return step

    def _exclude_seed_overlap(self, day, wh):
        """Hook for a live step already represented by a settled prefix."""

    def _note_capability(self, data):
        pilot = _usable_opening(data.get("pilot"))
        voltage = _usable_opening(data.get("voltage"))
        if pilot is None or voltage is None:
            return
        power_w = _usable_opening(pilot * voltage)
        if power_w is not None and (self.deliverable_w is None or power_w > self.deliverable_w):
            self.deliverable_w = power_w
            self._deliverable_pilot_voltage = pilot, voltage

    def _judged_rise(self, current, baseline, gap, *, report=True):
        if self.deliverable_w is None or gap is None or baseline is None or current is None:
            return False
        allowed = _interval_step_allowance(gap, self.deliverable_w)
        step = current - baseline
        if step <= allowed:
            return False
        if report:
            pilot, voltage = self._deliverable_pilot_voltage
            log(
                f"interval counter rebaselined: {step:+.0f} Wh in {_gap_seconds(gap)} "
                f"exceeds the {allowed:.0f} Wh deliverable at {pilot:g} A x {voltage:g} V; "
                f"a restored counter, not energy -- the block records only its own "
                f"growth from {current:g} Wh"
            )
        return True

    def _judge_rollback(self, current, raw_gap):
        previous = self.raw_reading_wh
        if (
            self.deliverable_w is None or raw_gap is None
            or current is None or previous is None or current >= previous
        ):
            return False
        allowed = _interval_step_allowance(raw_gap, self.deliverable_w)
        if current <= allowed:
            return False
        log(
            f"interval counter rolled back: {current - previous:+.0f} Wh in {_gap_seconds(raw_gap)} "
            f"to {current:g} Wh, more than the {allowed:.0f} Wh a cleared counter could have "
            f"regrown; older energy, not a cleared epoch -- rebaselining"
        )
        return True

    def _track_interval(self, charging, previous_energy, gap, connected, observed_at, now,
                        *, step_gap=None, raw_gap=None, previous_charging_at=None):
        """Open a charging interval on the edge and attribute this tick to it.

        An interval starts when the bridge first sees state 3 (the charger's
        transition happened between two polls, so its start is observation
        time, not the aggregate's charger-timer start) and ends when it first
        sees the state leave 3. Each charging tick adds its session_energy
        growth, which the charger keeps cumulative per plug-in. It clears that
        counter at unplug on the tested firmware (v5.1.5) but not reliably
        (#229): a replug can open on the previous session's figure, and a
        charger restart mid-plug-in restarts only its own ``elapsed`` timer, so
        the intervals of one session account for its ``wh`` except where a
        restart, a counter reset or a dropped impossible step intervened.

        A step is only attributed when the charger could have delivered it in
        the measured gap (capability with headroom, or ``MAX_INTERVAL_POWER_W``
        when unknown, plus a small floor). A judged restore starts a new
        baseline and excludes the jump from both interval and plug-in Wh. A step
        with no measurable gap — the first reading after a seed, where the
        baseline predates the tracker — is attributed, because it is real
        counter growth and there is nothing to judge it against. A non-positive
        step is never negative energy: it is dropped and the tick's reading
        becomes the next baseline. Inside an open interval a negative step is a
        mid-session counter reset (a firmware restart) and is logged with its
        size and gap; a fresh cleared opening just sets the baseline. A
        corroborated carried replug can include growth since its last raw
        reading. Every dropped step is logged
        once with its size, gap and reason — a session priced from a short list
        is otherwise undiagnosable.

        Every allowed step also accumulates into ``session_wh``, the plug-in's
        per-tick total across the counter's epochs. A reset inside an open
        interval freezes that total (the step itself adds nothing) and the
        epochs after it keep accumulating on top, so ``_finalize_session`` can
        write an energy-complete ``wh`` once the charger's own cumulative
        covers only the last epoch (#195). A reset *between* blocks while the
        plug-in persisted — no disconnect observed since its first charging
        tick — is the same incident split across the block boundary, so it is
        absorbed the same way: the total keeps the pre-reset epochs and the
        record spans back to the plug-in's observed start (#212). A disconnect
        is observed only once VEHICLE_GONE_TICKS consecutive ticks report the
        vehicle absent, so one bad reading keeps the plug-in alive (#240). The
        total restarts at *every* plug-in boundary — a boot, or a disconnect
        observed since boot — whether or not the counter went backwards, so it
        never spans two plug-ins (#195, #229). ``session_wh_carried`` selects
        per-tick growth when the counter includes older energy: a counter
        carried across a replug, a judged rise, or a rollback opening a new
        plug-in. The legacy generic bound can withdraw the replug inference,
        not a timed restore judgment. Separately,
        ``block_carried`` says the block being written covers the plug-in, the
        fact the merge leans on when the charger restarted its timer (Half B).
        That block's boundary step may carry the charger's own creep but no more
        than one observation window can deliver
        (``_interval_step_allowance(BOUNDARY_STEP_WINDOW_S)``), and only on a
        block of a plug-in the tracker watched continue — a boot is never
        vouched.

        Returns the ``delta`` this tick contributed to the open interval (0.0
        when it attributed nothing), so the archive basis can mirror the
        observation rather than diff ``session_wh`` across a boundary that
        restarts it.
        """
        if not charging:
            # The plug-in boundary is a debounced disconnect (#240): the
            # accumulation ends only once VEHICLE_GONE_TICKS consecutive ticks
            # report the vehicle absent, so one bad reading -- a pilot restart,
            # a corrupt snapshot -- cannot split a plug-in the car never left.
            # A genuine unplug stays absent for many ticks, so the boundary
            # lands one poll later. Whatever charges next is a new plug-in,
            # whose counter -- cleared or carried -- starts the accumulation
            # fresh (#229).
            if connected is not None:
                self.vehicle_absent_ticks = 0 if connected else self.vehicle_absent_ticks + 1
            if self.vehicle_absent_ticks >= VEHICLE_GONE_TICKS:
                if self.vehicle_absent_ticks == VEHICLE_GONE_TICKS:
                    self._clear_settled_close()
                if self.plug_in_live:
                    # The single edge the session machinery acts on, logged
                    # once per plug-in (the vehicle stays gone for many ticks).
                    # Without it the journal cannot tell a replug from a
                    # charger that restarted its timer while the vehicle
                    # stayed plugged in -- the two mechanisms behind an
                    # over-counted record (#229).
                    log(
                        "vehicle gone: the plug-in ended; the next charging "
                        "block opens a new plug-in's accounting"
                    )
                self.plug_in_live = False
                self.vehicle_gone_seen = True
                self._counter_rebase = None
                self._seed_step_pending = False
                self._clear_status_receipts()
            return 0.0
        # Charging means the car is plugged in: a charging tick breaks any run
        # of absent readings, so the debounce never carries one across a block.
        self.vehicle_absent_ticks = 0
        # This tick continues the plug-in the accumulation is summing when no
        # disconnect has been observed since its first charging tick; a boot
        # or a replug starts one here.
        same_plug_in = self.plug_in_live
        earlier_charging_sample = same_plug_in and self.plug_in_counter_seen
        timed_charging_baseline = step_gap is not None or (
            self.deliverable_w is None and previous_charging_at is not None
        )
        current = self.interval_energy
        reading = None
        judged = False
        rolled = False
        if self.interval_energy_fresh:
            reading = _usable_reading(current)
            rolled = self._judge_rollback(reading, raw_gap)
            self.block_rolled_back |= rolled
            baseline = _usable_reading(previous_energy)
            if self._resume_close_at is not None:
                wall_gap = (observed_at - self._resume_close_at).total_seconds()
                step_gap = wall_gap if wall_gap >= 0 else None
                self._resume_close_at = None
            elif step_gap is None:
                # A cached or missing opening may start the interval clock
                # without delivering a charging baseline. Use the timed raw
                # reading until the first usable charging delivery.
                baseline, step_gap = self.raw_reading_wh, raw_gap
            # The last raw reading and the last charging reading can be on
            # opposite sides of this landing. Keep the rollback line, but
            # still enforce the bound on the charging-to-charging step.
            judged = self._judged_rise(reading, baseline, step_gap, report=not rolled)
        if not same_plug_in:
            if self.vehicle_gone_seen:
                self._clear_status_receipts()
            self._resume_target = self._resume_wh = None
            self.plug_in_live = True
            self.plug_in_counter_seen = False
            self.plug_in_started_at = observed_at
            self.session_wh_spanned_reset = False
            # The disconnect a carried (un-cleared) counter can follow, and the
            # one the merge must not cross, is the one seen *before* this
            # plug-in opened. Sampled here, not read at finalize: the flag is
            # monotone and is set once the second consecutive absent tick is
            # observed, which can precede a later close in the same plug-in --
            # and a block the bridge booted into would then refuse to merge
            # with its own earlier record anyway (#229).
            self.plug_in_opened_after_disconnect = self.vehicle_gone_seen
            # Every plug-in starts its own accumulation, whatever the charger
            # did to its counter across the boundary (#195): the previous
            # plug-in's energy is never inherited.
            self.session_wh = 0.0
            self._seed_close_overlap = _SeedCloseOverlap()
            self.session_wh_reset_seen = False
        first_fresh = reading is not None and not earlier_charging_sample
        timed_opening = first_fresh and raw_gap is not None
        if first_fresh or not same_plug_in:
            # The same #229 carry test applies whether charging opened on this
            # delivery or on a cache/missing tick. Only a fresh raw observation
            # establishes a timed pre-opening level; keep the legacy fallback
            # when no such reading is available.
            baseline = (
                self.raw_reading_wh if timed_opening
                else self.session_energy if _is_number(self.session_energy) else previous_energy
            )
            # Zero carries nothing. A lower reading that could have regrown
            # stays cumulative; judged rollbacks and impossible rises have
            # their own accounting paths below.
            self.session_wh_carried = bool(
                self.plug_in_opened_after_disconnect
                and _is_number(current)
                and float(current) > 0
                and _is_number(baseline)
                and float(baseline) > 0
                and float(current) >= float(baseline)
            )
            if first_fresh and self.session_wh_carried and not (judged or rolled):
                log(
                    f"session opened on a carried counter: "
                    f"{float(current):.0f} Wh at or above the previous "
                    f"session's {float(baseline):.0f} Wh after an observed "
                    f"disconnect; this plug-in records only its own growth"
                )
        if reading is not None:
            self.plug_in_counter_seen = True
        # With a timed raw reading but no fresh charging baseline in this
        # plug-in, the first delivery uses only the raw evidence. Unknown
        # capability keeps the legacy step from the last measured charge.
        opening_baseline = (timed_opening and not timed_charging_baseline) or (
            rolled and not earlier_charging_sample
        )
        if rolled:
            # Keep the accepted plug-in sum, but let the rebase token (not
            # the legacy sticky reset flag) veto raw arithmetic. A settled
            # rollback is a usable continuation baseline for the next block.
            self.session_wh_carried = True
        if judged or rolled:
            self._counter_rebase = _CounterRebase(reading, observed_at)
        if judged or rolled or (
            reading is not None and _is_number(previous_energy) and reading < previous_energy
        ):
            self._clear_settled_close()
        step = None
        delta = 0.0
        opening_growth_gap = None
        if judged:
            self.session_wh_carried = self.block_carried = True
            self.block_step_rejected = True
        elif opening_baseline:
            if (
                timed_opening and not rolled and self.session_wh_carried
                and previous_charging_at is not None and self.raw_seen_at > previous_charging_at
                and self.raw_reading_wh == previous_energy
            ):
                # The later raw reading confirmed the carried closing level.
                # Credit only growth since that reading, never the previous
                # plug-in's charging gap or a cached opening value.
                step = reading - self.raw_reading_wh
                if 0 < step <= _interval_step_allowance(raw_gap, self.deliverable_w):
                    delta = step
                    opening_growth_gap = raw_gap
        elif _is_number(current) and _is_number(previous_energy):
            step = float(current) - float(previous_energy)
            if step <= 0:
                # A reset is a counter that went backwards *inside* an interval.
                # A first reading has no interval open yet and no earlier
                # baseline it could contradict: a new plug-in's cleared counter
                # is a fresh start, not an incident worth chasing in the journal.
                if step < 0 and (self.open_interval is not None or (self._resumed_tail and current == 0)):
                    # Mid-interval, the dropped step is a counter reset: the
                    # epochs after it still belong to this plug-in, so the
                    # accumulated total keeps what came before and the
                    # charger's cumulative is from here on only the last
                    # epoch's (#195).
                    if not rolled:
                        self.session_wh_reset_seen = True
                        log(
                            f"interval step skipped: counter reset inside the open "
                            f"interval ({step:.0f} Wh, {_gap_seconds(gap)}); "
                            f"rebaselining"
                        )
                elif step < 0 and same_plug_in and not self._resumed_tail:
                    # Between blocks with the plug-in still connected, the
                    # same drop is a reset the plug-in survived, not a new
                    # plug-in: the total keeps the pre-reset epochs, the
                    # charger's cumulative restarts, and the record will span
                    # back to the plug-in's observed start so it merges with
                    # the pre-reset block's record (#212).
                    self.session_wh_spanned_reset = True
                    if not rolled:
                        self.session_wh_reset_seen = True
                        log(
                            f"interval step skipped: counter reset between "
                            f"charging blocks while still plugged in "
                            f"({step:.0f} Wh, {_gap_seconds(gap)}); rebaselining"
                        )
                # A drop on a new plug-in's first reading needs no restart of
                # its own: the plug-in boundary above always starts the
                # accumulation fresh, cleared counter or not (#229).
            else:
                # An unmeasurable gap has no allowance to compare against.
                allowed = _interval_step_allowance(gap) if _is_number(gap) else None
                if allowed is None or step <= allowed:
                    delta = step
                else:
                    # The allowance rejected a positive step. Record it for the
                    # block being written: its accumulation ``wh`` will drop the
                    # jump, so the continuation delta must not re-admit it even
                    # though the counter stays at the elevated figure through
                    # the close (#245 PR-2).
                    self.block_step_rejected = True
                    if not same_plug_in or first_fresh:
                        # This tick opened the plug-in, so the dropped jump is
                        # the boundary step: too large to be one window's
                        # growth, it is no evidence that the counter is still
                        # the previous session's -- a cleared counter that
                        # regrew, or a corrupt reading. The carried reading is
                        # withdrawn and the plug-in keeps the cumulative path
                        # it had before #229, rather than writing no record at
                        # all for a phantom's lack of growth. A jump inside an
                        # opened plug-in cannot withdraw it: the carried
                        # figure was already established at this plug-in's
                        # boundary, and the cumulative would put the previous
                        # session's energy back into the record.
                        self.session_wh_carried = False
                    log(
                        f"interval step dropped: {step:.0f} Wh in "
                        f"{_gap_seconds(gap)} exceeds the {allowed:.0f} Wh the "
                        f"charger could deliver; energy stays in the charger's "
                        f"cumulative, and a reset-seen or carried plug-in "
                        f"drops it from wh too, keeping the interval basis"
                    )
        delta = self._unsettled_step(delta, previous_energy)
        if first_fresh and self.session_wh_carried:
            self.block_carried = True
        if self.open_interval is None:
            # A plug-in boundary the step < 0 test cannot see (#195): a reset
            # that landed exactly on 0 as the plug-in's last charging reading
            # leaves the next plug-in's counter stepping 0 against the stale
            # baseline. A counter at 0 mid-accumulation means the firmware
            # cleared it, and only a plug-in the tracker saw continue can carry
            # a non-empty accumulation into a block boundary -- a new plug-in
            # restarted it above -- so the incident it survived is absorbed
            # (#212): the total keeps every epoch and the record will span back
            # to the observed start.
            if _is_number(current) and float(current) == 0.0 and self.session_wh:
                self.session_wh_reset_seen = True
                self.session_wh_spanned_reset = True
            # Half B of #229: the figure this block writes covers the whole
            # plug-in -- the accumulation (a reset was seen, or the plug-in
            # opened on a carried counter), or the charger's cumulative while
            # the counter the previous block closed on is still the one in
            # force. Only a block of a plug-in the tracker watched continue can
            # be vouched, so a boot -- whose plug-in began before the tracker
            # could see it, and whose first tick's step is measured against a
            # seeded reading -- never earns it structurally, whatever the
            # wall clock says. On such a block the boundary step may carry the
            # charger's own creep (the real cases move 0.05-2.1 Wh across the
            # pause, and a restart restarts only its own timer), so it must be
            # no more than the charger could deliver in one observation
            # window; a replug the bridge missed moves the counter far more
            # than a window can deliver, and a step in that shape already fell
            # to the step allowance above.
            self.block_carried = bool(
                self.session_wh_reset_seen
                or self.session_wh_carried
                or (
                    same_plug_in
                    and not self._resumed_tail
                    and _is_number(step)
                    and step <= _interval_step_allowance(BOUNDARY_STEP_WINDOW_S)
                )
            )
            # This block's reading for the continuation decision, compared with
            # the previous document's ``counter_close_wh`` (#245 PR-2). It is
            # whatever the tracker holds -- this tick's counter when it carried
            # one, otherwise the last reading it holds, which may be the boot
            # seed or an MQTT-cached replay -- so a block that never receives a
            # live counter still has a value to test. The latch below replaces a
            # seed-, cache- or zero-derived opening with the block's first
            # *positive* freshly delivered reading. ``block_open_live`` is False
            # until that delivery: only a counter actually observed on a
            # charging observation can prove a cleared epoch (#245 PR-3), a
            # cached replay may post-date a restart while idle with a stale
            # zero, and a fresh zero on its own is ambiguous -- the firmware
            # zeroes the counter on a single payload -- so it cannot open the
            # cleared-epoch branch (``_usable_opening``).
            self.block_open_wh = _usable_reading(current)
            self.block_open_live = bool(
                self.interval_energy_fresh and _usable_opening(current) is not None
            )
            # The rejected-step fact is per block, and ``_finalize_session``
            # owns its lifetime: the step classification above set it earlier in
            # *this* call when the allowance dropped the block's opening step,
            # and finalize clears it before every early return (it is the only
            # caller of ``_close_interval``), so no block can open without the
            # previous block's finalize. Clearing it here would erase a
            # rejection recorded on this very tick and hand the merge an
            # accumulation that re-admits the jump it dropped (#248).
            # The wall clock anchors the stored bounds; the boottime stamp is the
            # same instant on the clock a wall-clock step cannot move, so an
            # interval whose endpoints a step inverts still has a measured span.
            # The step this block attributes was measured across ``gap``. The
            # stored span keeps that baseline: a block that opens and closes on
            # one observation (a shutdown checkpoint) would otherwise have no
            # duration for the energy it measured. Ordinary blocks still start
            # at the observation; ``_close_interval`` uses the gap only when the
            # wall and boottime endpoints measure no span at all.
            span_gap = (
                float(gap)
                if same_plug_in and _is_number(previous_energy)
                and _is_number(gap) and gap > 0
                else None
            )
            self.open_interval = {
                "started_at": observed_at,
                "started_boot": now,
                "span_gap": span_gap,
                "wh": 0.0,
                # Cadence starts when applied, not when a queued sample was acquired.
                "checkpoint_at": time.monotonic() + SESSION_CHECKPOINT_SEC,
            }
            baseline = f"{float(current):.0f} Wh" if _is_number(current) else "unknown"
            log(f"interval opened: baseline {baseline}")
        if opening_growth_gap is not None:
            # A checkpoint on the opening tick needs the measured raw span.
            self.open_interval["span_gap"] = opening_growth_gap
        if not self.block_open_live and self.interval_energy_fresh:
            # The block opened without a positive freshly delivered counter --
            # on the seed, a cached replay, a zero, or nothing -- and this tick
            # has now supplied one: that reading is the block's live opening,
            # and it replaces the seed, cached or zero value the direction test
            # was standing on. Gated on the per-tick proof, not on
            # ``block_open_wh is None``, so the seed keeps carrying the
            # direction test when no fresh positive reading ever arrives -- a
            # block whose only evidence is the boot seed still continues the
            # epoch instead of falling to the legacy ``max``. A non-positive
            # reading never latches: an isolated zero cannot prove a cleared
            # epoch, and the first positive sample after it is the opening this
            # rule compares with the stored close (``_usable_opening``). Once
            # latched, later readings leave it alone (only the first positive
            # freshly delivered one is the opening).
            reading = _usable_opening(current)
            if reading is not None:
                self.block_open_wh = reading
                self.block_open_live = True
        self.open_interval["wh"] += delta
        # The plug-in total takes the same allowed step the interval does, so
        # a finalized `wh` and the interval list share one observation basis
        # (#195).
        self.session_wh += delta
        if reading is not None:
            self._note_seed_step(previous_energy, reading, delta)
        return delta

    def _note_seed_step(self, previous_energy, reading, delta):
        if self._seed_step_pending:
            # An equal delivery leaves the seed eligible. Once a fresh
            # reading supplants it, revisiting its value does not make a
            # later live step seed-derived.
            measured_from_seed = previous_energy == self.block_seed_wh and self._counter_rebase is None
            if measured_from_seed and delta > 0:
                self.block_first_step_wh = delta
            self._seed_step_pending = measured_from_seed and reading == self.block_seed_wh

    def _observe_stop_stamp(self, data, observed_at):
        """Update the status anchor on intake, never from session replay."""
        previous_state, previous_energy = self._stop_observation or (None, None)
        state, energy = data.get("state"), data.get("session_energy")
        self._stop_observation = (state, energy)
        if state == 3:
            self.charging_stopped_at = None
            return
        if previous_state == 3:
            if _vehicle_connected(data):
                self.charging_stopped_at = observed_at
                self.stamp_write_pending = True
                self.stamp_adopted = True
            else:
                self.charging_stopped_at = None
        # A reset while paused removes the energy the web would anchor.
        if _usable_opening(previous_energy) is not None and _usable_opening(energy) is None:
            self.charging_stopped_at = None

    def _close_interval(self, *, detach=True, ended_at=None, closed_boot=None, energy_wh=None):
        """Detach the open interval for the record being written, ending now.

        Returns the just-closed interval as a one-item list, or an empty list
        when there is nothing trustworthy to store: an interval with no energy
        (a zero-wh plug-in, or a restart whose counters never grew) is dropped
        rather than fabricated.

        An interval whose wall-clock endpoints do not span time — the clock
        stepped backwards between open and close — is *not* dropped while its
        boottime stamps measure a duration: the duration is observed, so only
        the wall-clock anchor is inferred and ``ended_at`` becomes
        ``started_at + measured``. Storing it keeps measured energy in a priced
        session, and the derivation is logged distinctly from a corrupt entry so
        the journal shows the clock moved rather than the data being bad. With
        no measured span (a missing/non-numeric stamp, or a non-advancing one)
        there is nothing to anchor the interval to: it is dropped and logged.
        In both cases the stored shape stays ``{started_at, ended_at, wh}``.
        """
        interval = self.open_interval
        if detach:
            self.open_interval = None
        if interval is None:
            return []
        wh = interval.get("wh") if energy_wh is None else energy_wh
        started_at = interval.get("started_at")
        if not (_is_number(wh) and wh > 0):
            return []
        if ended_at is None:
            ended_at = _utcnow()
        if not isinstance(started_at, datetime):
            return []
        if closed_boot is None:
            closed_boot = _interval_clock()
        if ended_at <= started_at:
            started_boot = interval.get("started_boot")
            span = None
            if _is_number(started_boot) and _is_number(closed_boot):
                span = float(closed_boot) - float(started_boot)
            if span is not None and span > 0:
                step = (started_at - ended_at).total_seconds()
                ended_at = started_at + timedelta(seconds=span)
                log(
                    f"interval span derived: wall clock moved back {step:g}s; "
                    f"{span:g}s measured on CLOCK_BOOTTIME ({float(wh):.0f} Wh)"
                )
            else:
                # A block opened and closed on one observation (a shutdown
                # checkpoint) has no span of its own, but its step was measured
                # across the gap from the previous charging observation. That
                # gap is the block's measured duration; without it the energy
                # would be dropped from a session that priced it.
                anchor = interval.get("span_gap")
                if _is_number(anchor) and anchor > 0:
                    started_at = ended_at - timedelta(seconds=float(anchor))
                    if ended_at <= started_at:
                        log(f"interval dropped: no measured span after the preceding close ({wh:.0f} Wh)")
                        return []
                    log(
                        f"interval span anchored: {(ended_at - started_at).total_seconds():g}s "
                        f"within the measured charging gap ({float(wh):.0f} Wh)"
                    )
                else:
                    log(
                        f"interval dropped: wall clock stepped backwards and no "
                        f"measured span ({float(wh):.0f} Wh)"
                    )
                    return []
        return [{"started_at": started_at, "ended_at": ended_at, "wh": float(wh)}]

    def _latest_session(self, *, resume_target, disconnected, write_timeout=None):
        """Return one arithmetic base and the corresponding CAS target."""
        if disconnected:
            return None, None
        target = resume_target
        session_id = target.id if target is not None else self._last_finalized_session_id
        pending = self.pending_sessions.get(session_id)
        if pending is not None:
            return pending, self._pending_targets[session_id]
        if target is not None:
            return {**target.stored, "_id": target.id}, target
        docs = list(
            self.db.collection("sessions")
            .order_by("ended_at", direction=firestore.Query.DESCENDING)
            .limit(1)
            .stream(**_session_rpc_options(write_timeout))
        )
        if not docs:
            return None, None
        target = _SessionTarget.from_snapshot(docs[0])
        return {**target.stored, "_id": target.id}, target

    def _finalize_session(
        self, data, *, checkpoint=False, force=False, observed_at=None, observed_boot=None,
        write_timeout=None, close_credited=False,
    ):
        """Write (or merge into) the record for a just-ended charging session.

        Firmware v5.1.5 keeps session_energy/elapsed cumulative for the whole
        plug-in event and clears them when the vehicle disconnects -- except
        that it does not always clear them (#229): a replug can open on the
        previous session's figure, and a charger restart mid-plug-in restarts
        the ``elapsed`` timer while the counter keeps its value. A pause,
        scheduled stop, or manual stop ends the charging *state* but not the
        session, so a record per stop would double-count the same Wh. Merge
        into the previous record while the counters keep growing (vehicle
        still connected / intervals overlap / the tracker saw the plug-in
        continue) and write one document; never across a disconnect observed
        *before* this plug-in opened, where the previous record is a different
        plug-in's. A block the bridge booted into keeps the pre-fix path: the
        plug-in began before the tracker could watch it, so its own unplug
        tick's disconnect is not a boundary the record before it lies across.

        The just-closed charging interval is written beside the aggregates. The
        default ``wh`` is the charger's cumulative session_energy. A reset
        inside or between blocks (#195/#212), a carried replug (#229), or a
        judged restore (#267) instead uses the per-tick accumulation. When a
        rebased block merges with an existing row, it adds only its accepted
        live growth to the archived prefix, not the raw jump or already
        represented plug-in energy. ``elapsed`` remains the charger's timer,
        and ``started_at``/``ended_at`` the plug-in span — so an older reader,
        or a session with no interval (a restart that never saw growth), still
        works. A between-blocks reset also restarts the charger's timer, so a
        spanned record adopts the plug-in's observed first charging tick as its
        earliest start: it then covers (and merges with) the pre-reset block's
        own record instead of pricing the same energy twice.

        Beside the aggregates the record carries ``counter_close_wh`` (#245):
        the charger's raw ``session_energy`` at this document's last usable
        reading — the same figure ``wh`` falls back to, ``energy`` here: the
        credited close when the two counters agree, otherwise the last
        positive charging observation or the close tick's own positive
        figure if there was no such charging observation. A checkpoint uses
        the last trustworthy positive charging sample for energy and receipts;
        a newer judged reading may separately update its raw resume baseline.
        It is otherwise written on every
        session write (a new document, a merged one, a pending retry) and
        omitted when this write's own record has no usable raw figure, which
        includes a close whose last charging reading is a zeroed counter and
        whose close tick reports nothing usable: that reading is unknown, not
        zero. A merge also omits it when the new record lacks it, even if the
        previous document had one: it never substitutes an older document's
        close for one it lacks (see ``_merge_session``). So a stored figure
        always belongs to *this* document's own last observation and is a
        usable delta baseline for a continuation decision — never a value from
        an earlier block that the merged ``wh`` already covers. It describes
        the **counter**, not the document's energy, so it is written even when
        ``wh`` becomes the accumulated per-tick total (a reset seen, or a
        carried plug-in) and the two then differ. The field is durable
        provenance for a later merge's continuation decision, which compares
        the next block's first live reading with it (see ``_merge_session``).
        """
        # This block's provenance facts (#245 PR-2) describe this record only:
        # take them before any early return and clear them for the next block.
        block_open_wh = self.block_open_wh
        block_seed_wh = self.block_seed_wh
        block_first_step_wh = self.block_first_step_wh
        block_open_live = self.block_open_live
        block_step_rejected = self.block_step_rejected
        rolled_back = self.block_rolled_back
        energy = self.last_charging_energy
        elapsed = self.last_charging_elapsed
        resume_tail = self._resumed_tail
        sample = self._last_positive if checkpoint else None
        counter_rebase = self._counter_rebase if sample is None else sample.counter_rebase
        baseline_override = self._counter_rebase if checkpoint and self._counter_rebase is not counter_rebase else None
        if checkpoint:
            if sample is None:
                return
            energy, elapsed = sample.energy, sample.elapsed
            observed_at, observed_boot = sample.at, sample.boot
        session_wh = self.session_wh if sample is None else sample.session_wh
        reset_seen = self.session_wh_reset_seen if sample is None else sample.reset_seen
        carried = self.session_wh_carried if sample is None else sample.carried
        spanned_reset = self.session_wh_spanned_reset if sample is None else sample.spanned_reset
        seed_revision = self._seed_revision
        counter = self._charging_observation if sample is None else sample.counter
        revisions = counter.revisions if counter is not None else ()
        acknowledged = self._last_acknowledged_counter
        if (
            counter is not None and acknowledged is not None and acknowledged.block is counter.block
            and acknowledged.ordinal < counter.ordinal
            and (acknowledged.energy <= counter.energy or (
                (reset_seen or rolled_back) and acknowledged.energy <= session_wh
            ))
        ):
            revisions = _recent_revisions((*revisions, *acknowledged.revisions), acknowledged.revisions[:1])
        seed_only = self._seed_only and block_seed_wh is not None and block_seed_wh > 0
        if seed_only:
            energy = block_seed_wh
        if not checkpoint:
            self._clear_status_receipts()
            self.block_open_wh = None
            self.block_seed_wh = None
            self._seed_step_pending = False
            self.block_first_step_wh = None
            self.block_open_live = False
            self.block_step_rejected = False
            self.block_rolled_back = False
            self.last_charging_energy = None
            self.last_charging_elapsed = None
            self._last_positive = None
            self._resumed_tail = False
        interval = self.open_interval or {}
        basis_days = dict(interval.get("basis_days", {}) if sample is None else sample.basis_days)
        live_wh = interval.get("wh", 0.0) if sample is None else sample.interval_wh
        live_end = observed_at
        start_boot = interval.get("started_boot")
        live_span = observed_boot - start_boot if _is_number(start_boot) and _is_number(observed_boot) else 0.0
        if live_span <= 0:
            live_span = interval.get("span_gap") or 0.0
        intervals = self._close_interval(
            detach=not checkpoint, ended_at=observed_at, closed_boot=observed_boot,
            energy_wh=None if sample is None else sample.interval_wh,
        )
        if checkpoint and not intervals and not resume_tail:
            # The persisted tail is the live block, not the preceding pause.
            return
        if not checkpoint and resume_tail and not intervals and _usable_opening(energy) is None:
            # A zero/no-growth pause does not replace the trustworthy prefix.
            self._resumed_tail = True
            self.live_consecutive_wh = self.live_reading_wh = None
            return
        if not (_is_number(energy) and energy > 0):
            # Firmware may zero session_energy on the end tick; use it if the
            # last charging tick had nothing useful (or was before a restart).
            tick_energy = data.get("session_energy")
            energy = (
                tick_energy if _is_number(tick_energy) and tick_energy > 0 else None
            )
        # A reset seen while the plug-in persisted — inside an open interval
        # (#195) or between blocks (#212) — makes the charger's cumulative the
        # last epoch's alone; a carried or restored counter may contain older
        # energy (#229/#267). Use the per-tick total for this plug-in in either
        # case; otherwise use the charger's cumulative. The merge handles any
        # archived prefix.
        accumulated = (
            session_wh
            if (reset_seen or carried)
            else None
        )
        if not (_is_number(accumulated) and accumulated > 0):
            accumulated = None
        if resume_tail and (reset_seen or carried) and self._resume_target is not None and accumulated is None:
            accumulated = 0.0
        if carried and accumulated is None and not resume_tail:
            # A carried plug-in nothing was ever observed growing in: the
            # counters still hold the previous session's energy, so there is
            # no figure this record could own. Writing the cumulative would
            # be a phantom carrying it into a second document.
            return
        if energy is None and accumulated is None and not resume_tail:
            return
        if not checkpoint and not (_is_number(elapsed) and elapsed > 0):
            tick_elapsed = data.get("elapsed")
            if _is_number(tick_elapsed) and tick_elapsed > 0:
                elapsed = tick_elapsed
            elif not (_is_number(elapsed) and elapsed >= 0):
                elapsed = 0
        ended_at = _utcnow() if observed_at is None else observed_at
        started_at = ended_at - timedelta(seconds=elapsed)
        if spanned_reset:
            # The accumulation crossed a between-blocks reset the plug-in
            # survived (#212): the charger's post-reset timer reaches back
            # only to the reset, so the record adopts the plug-in's observed
            # first charging tick as its earliest start. It then overlaps the
            # pre-reset block's own record — the merge keeps one document,
            # and the accumulated ``wh`` cannot double-count beside it. The
            # observed start is never later than the plug-in the energy was
            # measured in, so it cannot reach into another session either.
            observed_start = self.plug_in_started_at
            if isinstance(observed_start, datetime) and observed_start < started_at:
                started_at = observed_start
        record = {
            "started_at": started_at,
            "ended_at": ended_at,
            "wh": float(accumulated if accumulated is not None else energy or 0),
            "elapsed": int(elapsed),
        }
        if revisions:
            record[COVERED_STATUS_UPDATES] = [_revision_value(revision) for revision in revisions]
        raw_close = _usable_counter_close(energy)
        if raw_close is not None:
            record["counter_close_wh"] = raw_close
        if intervals:
            record["intervals"] = intervals
        merge_facts = dict(
            plug_in_live=self.plug_in_live_before if sample is None else sample.plug_in_live_before,
            block_carried=self.block_carried,
            plug_in_started_at=self.plug_in_started_at,
            opened_after_disconnect=self.plug_in_opened_after_disconnect,
            block_open_wh=block_open_wh,
            block_seed_wh=block_seed_wh,
            block_first_step_wh=block_first_step_wh,
            block_open_live=block_open_live,
            close_credited=close_credited,
            settled_close_wh=self._settled_close_wh,
            settled_prefix_id=self._settled_prefix_id,
            block_step_rejected=block_step_rejected if sample is None else sample.step_rejected,
            rolled_back=rolled_back if sample is None else sample.rolled_back,
            counter_rebased=counter_rebase is not None,
            carried_accumulation=carried,
            reset_seen=reset_seen,
            live_pair_wh=self.live_consecutive_wh if sample is None else sample.live_pair_wh,
            resume_tail=resume_tail,
            live_wh=live_wh, live_end=live_end, live_span=live_span,
        )
        project = partial(
            self._project_session, record,
            _vehicle_connected(data) if sample is None else sample.vehicle_connected, merge_facts,
            checkpoint=checkpoint, force=force, seed_revision=seed_revision, seed_only=seed_only,
            counter_rebase=counter_rebase, baseline_override=baseline_override,
            basis_days=basis_days,
            counter_epoch=self._counter_epoch,
            seed_close_overlap=self._seed_close_overlap,
            uses_accumulation=accumulated is not None,
            disconnected=self._boot_disconnect, resume_target=self._resume_target,
            resume_wh=self._resume_wh,
        )
        if not checkpoint:
            self._boot_disconnect = False
            # Even if its read fails, this completed block owns these facts;
            # later observations belong to the next block, not to its retry.
            self.live_consecutive_wh = self.live_reading_wh = None
            if self._closes_waiting_for_candidate or not project(write_timeout=write_timeout):
                self._closes_waiting_for_candidate.append(project)
                if close_credited and not block_open_live and block_first_step_wh is not None:
                    # Later steps cannot know their unsettled share until this
                    # seed-derived close identifies the prefix it belongs to.
                    self._prefix_close_pending = project
        else:
            return project(write_timeout=write_timeout)

    def _project_session(
        self, record, vehicle_connected, merge_facts, *, checkpoint, force, seed_revision, seed_only, basis_days,
        counter_rebase, baseline_override, disconnected, resume_target, resume_wh, write_timeout,
        counter_epoch, seed_close_overlap, uses_accumulation,
    ):
        """Return false if the projection still needs a read or an atomic move."""
        marker = self._retiring_marker
        if marker is not None:
            return False
        if self._checkpoint_move is not None:
            move = self._checkpoint_move
            result = self._read_checkpoint_move(move, write_timeout=write_timeout)
            if result is _MoveResult.CONFLICT:
                return not checkpoint
            if result is _MoveResult.CONFIRMED and not move.checkpoint:
                return True
            if self._checkpoint_move is not None:
                return False
        try:
            if self._checkpoint_base is not None:
                candidate, target, candidate_basis = self._checkpoint_base
            else:
                candidate, target = self._latest_session(
                    resume_target=resume_target, disconnected=disconnected, write_timeout=write_timeout,
                )
                candidate_basis = (None, None, {}, {})
                if target is not None:
                    version = _version_key(target.version)
                    if candidate is self.pending_sessions.get(target.id):
                        candidate_basis = self._pending_live_basis.get(target.id, candidate_basis)
                    elif version is not None:
                        candidate_basis = self.boot_local_projection_bases.get(version, (candidate, version, {}, {}))
            if seed_only and seed_revision is not None and self._closed_seed_receipt(
                target, seed_revision, write_timeout
            ):
                return not checkpoint
        except Exception as exc:
            suffix = "" if checkpoint else "; close retained for retry"
            log(f"session lookup failed ({exc.__class__.__name__}: {exc}){suffix}")
            return False
        if uses_accumulation and seed_close_overlap.wh:
            # A queued close's gross accumulation may predate the earlier
            # close's merge. Apply the plug-in debit at projection time.
            wh = max(0.0, record["wh"] - seed_close_overlap.wh)
            if not wh and not merge_facts["resume_tail"] and (
                merge_facts["carried_accumulation"] or "counter_close_wh" not in record
            ):
                return not checkpoint
            record = {**record, "wh": wh}
        resumed = target is not None and target is resume_target
        active_target = self._checkpoint_target
        intervals = record.get("intervals")
        try:
            merged, seed_represented, trim_wh = _merge_session_projection(
                candidate,
                record,
                vehicle_connected,
                resumed=resumed,
                resume_wh=resume_wh if resumed else None,
                checkpoint=checkpoint,
                latched_merge=(target is active_target if resumed and active_target is not None else None),
                **merge_facts,
            )
        except (TypeError, ValueError) as exc:
            # A corrupt previous record must not cost us the current session.
            log(f"session merge skipped ({exc.__class__.__name__}: {exc})")
            merged = dict(record)
            seed_represented = seed_only
            trim_wh = 0.0
        if merged is None:
            return not checkpoint
        if baseline_override is not None:
            # The rejected tick need not have a timer. Keep the older
            # sample's interval, energy and receipts, but resume from the raw
            # counter and acquisition time of the judgment.
            merged.update(counter_close_wh=baseline_override.energy, ended_at=baseline_override.at)
        merged_id = merged.pop("_id", None)
        if merged_id in self._foreign_open_after_move and target.stored.get(OPEN_FIELD) is True:
            log(f"session {merged_id} is open under foreign ownership; discarded overlapping close")
            return not checkpoint
        if checkpoint and not intervals and merged_id is None:
            return False
        reverse = active_target is not None and target is not active_target and merged_id is not None
        split = active_target is not None and active_target is target and not resumed and merged_id is None
        if (reverse or split) and checkpoint and not force:
            # Keep the durable projection in place until close or clean stop.
            return False
        id_start = merge_facts["plug_in_started_at"] if disconnected else merged["started_at"]
        destination = target if reverse else (None if split else active_target) or (
            target if merged_id is not None else _SessionTarget(str(int(id_start.timestamp())))
        )
        session_id = destination.id
        split_resume = resumed and merged_id is None
        publications = _covered_revisions(record)
        # A shared row ID is not proof that a cleared epoch archived the seed.
        used_seed = seed_revision if seed_represented else None
        pins = (() if used_seed is None else (used_seed,)) + publications[:1]
        prefix = _covered_revisions(candidate) if merged_id is not None else ()
        coverage = _recent_revisions((*prefix, *publications), pins)
        if coverage:
            merged[COVERED_STATUS_UPDATES] = [_revision_value(revision) for revision in coverage]
        local_basis = None
        if merged_id is not None and basis_days:
            base, version, prior_days, prior_excluded = candidate_basis
            live_days = dict(prior_days)
            excluded = dict(prior_excluded)
            for day, wh in basis_days.items():
                live_days[day] = live_days.get(day, 0.0) + wh
            if trim_wh:
                first_day = next(iter(basis_days))
                excluded[first_day] = excluded.get(first_day, 0.0) + trim_wh
            local_basis = (base, version, live_days, excluded)
        if not checkpoint:
            close = record.get("counter_close_wh")
            if (
                merge_facts["close_credited"] and not merge_facts["block_open_live"]
                and merge_facts["block_first_step_wh"] is not None
            ):
                # The seed-derived step occurs once per plug-in. Remember the
                # selected trim across counter resets without debiting retries twice.
                seed_close_overlap.wh = trim_wh
            if (
                merge_facts["close_credited"] and trim_wh and merged_id is not None
                and counter_epoch is self._counter_epoch
            ):
                # A lower, fully absorbed close leaves live overlap to consume.
                # A legacy merge's aggregate is only an accounting floor.
                settled = merged.get("counter_close_wh", merged["wh"])
                if settled > close:
                    self._settled_close_wh = settled
                    self._settled_prefix_id = merged_id
            destination.settles_rebase = (
                (counter_rebase, close) if counter_rebase is not None and close is not None
                and close == merged.get("counter_close_wh") else None
            )
            # The boot-prefix projection already carries its exclusion into
            # archive priming. Ordinary closed prefixes need the live debit.
            boot_row = self.boot_session_prefix is not None and session_id == self.boot_session_prefix[0]
            destination.seed_overlap = (
                (next(iter(basis_days)), trim_wh)
                if trim_wh and basis_days and not boot_row else None
            )
        if reverse or split:
            if checkpoint:
                self._seq += 1
                merged.update({OPEN_FIELD: True, "writer": self.writer, "seq": self._seq})
            source_after = {key: value for key, value in candidate.items() if key != "_id"} if split else None
            move = _CheckpointMove(active_target, destination, source_after, merged, checkpoint, local_basis)
            result = self._commit_checkpoint_move(move, write_timeout=write_timeout)
            return result is _MoveResult.CONFIRMED or (not checkpoint and result is _MoveResult.CONFLICT)
        if split_resume and target.stored.get(OPEN_FIELD) is True:
            # Retire the previous marker before latching/writing another one.
            cleared = self._close_open_document(target, write_timeout=write_timeout)
            if checkpoint and not cleared:
                return False
        if checkpoint:
            attempted_before = destination.attempted
            if attempted_before is not None and (
                self.open_interval.get("checkpoint_attempt_wh") == merge_facts["live_wh"]
                and attempted_before.get("counter_close_wh") == merged.get("counter_close_wh")
                and (baseline_override is None or attempted_before.get("ended_at") == baseline_override.at)
            ):
                # On an unchanged plateau, resolve or retry the exact payload.
                merged = attempted_before
            else:
                # A rebase changes the resume baseline without adding Wh.
                # _commit_session resolves the earlier payload before CAS.
                self._seq += 1
                merged.update({OPEN_FIELD: True, "writer": self.writer, "seq": self._seq})
        else:
            self._owe_marker(destination)
            self._checkpoint_base = self._checkpoint_target = None
        if split_resume and not checkpoint:
            if self._resume_target is resume_target:
                self._resume_target = self._resume_wh = None
        if not checkpoint:
            self._last_finalized_session_id = session_id
        confirmed = self._write_session(
            session_id, merged, target=destination, checkpoint=checkpoint,
            write_timeout=write_timeout, local_basis=local_basis,
        )
        if not checkpoint:
            return True
        generation = _session_generation(destination.attempted)
        ambiguous = generation is not None and generation[0] == self.writer
        if not ambiguous:
            self.open_interval.pop("checkpoint_attempt_wh", None)
        elif destination.attempted is not attempted_before:
            self.open_interval["checkpoint_attempt_wh"] = merge_facts["live_wh"]
        if confirmed or ambiguous:
            # Keep the original arithmetic base only for a saved projection
            # or while the exact attempted payload may already be on disk.
            self._checkpoint_base = (candidate, target, candidate_basis)
            self._checkpoint_target = destination
            if split_resume:
                if self._resume_target is resume_target:
                    self._resume_target = self._resume_wh = None
                self._checkpoint_base = (None, None, (None, None, {}, {}))
                self._resumed_tail = False
        return confirmed

    def _commit_checkpoint_move(self, move, *, write_timeout):
        source, destination = move.source, move.destination
        sessions = self.db.collection("sessions")
        try:
            if source.id == destination.id:
                raise _SessionConflict("checkpoint move needs distinct document IDs")
            for target in (source, destination):
                if target.attempted is None and (target.stored is None or target.version is not None):
                    continue
                snapshot = sessions.document(target.id).get(**_session_rpc_options(write_timeout))
                stored = snapshot.to_dict()
                if target.attempted is not None and stored == target.attempted:
                    self.counter.record("session")
                elif stored != target.stored or (
                    target.version is not None and snapshot.update_time != target.version
                ):
                    raise _SessionConflict(f"session {target.id} changed")
                target.stored, target.version, target.attempted = stored, snapshot.update_time, None
            batch = self.db.batch()
            for target, payload in ((source, move.source_after), (destination, move.payload)):
                ref = sessions.document(target.id)
                if payload is None:
                    option = self.db.write_option(
                        **({"exists": False} if target.stored is None else {"last_update_time": target.version})
                    )
                    batch.delete(ref, option=option)
                elif target.stored is None:
                    batch.create(ref, payload)
                else:
                    if target.version is None:
                        raise _SessionConflict(f"session {target.id} has no update time")
                    option = self.db.write_option(last_update_time=target.version)
                    batch.update(ref, _session_update_fields(target.stored, payload), option=option)
            # A retried commit can turn a lost acknowledgement into a
            # precondition error. Resolve it ourselves against both results.
            rpc_options = {"retry": None, **_session_rpc_options(write_timeout)}
        except _SessionConflict as exc:
            log(str(exc))
            return self._read_checkpoint_move(move, write_timeout=write_timeout)
        except Exception as exc:
            self.counter.note_failure(exc)
            log(f"session move preparation failed ({exc}); will retry")
            return _MoveResult.RETRY
        try:
            results = batch.commit(**rpc_options)
        except (AlreadyExists, FailedPrecondition, NotFound) as exc:
            log(f"session move precondition failed ({exc})")
            return self._read_checkpoint_move(move, write_timeout=write_timeout)
        except (InvalidArgument, PermissionDenied, Unauthenticated) as exc:
            self.counter.note_failure(exc)
            log(f"session move rejected ({exc}); will retry")
            return _MoveResult.RETRY
        except Exception as exc:
            self.counter.note_failure(exc)
            log(f"session move acknowledgement uncertain ({exc}); checking both rows")
            move.acknowledgement_uncertain = True
            return self._read_checkpoint_move(move, write_timeout=write_timeout)
        self._confirm_checkpoint_move(move, tuple(result.update_time for result in results))
        return _MoveResult.CONFIRMED

    def _read_checkpoint_move(self, move, *, write_timeout):
        rows = self.db.collection("sessions")
        targets = (move.source, move.destination)
        try:
            snapshots = tuple(
                rows.document(target.id).get(**_session_rpc_options(write_timeout)) for target in targets
            )
        except Exception as exc:
            self._checkpoint_move = move
            log(f"session move readback unavailable ({exc}); will retry")
            return _MoveResult.RETRY
        payloads = tuple(snapshot.to_dict() for snapshot in snapshots)
        versions = tuple(snapshot.update_time for snapshot in snapshots)
        self._checkpoint_move = None
        if move.acknowledgement_uncertain and payloads == (move.source_after, move.payload) and all(
            payload is None or version is not None for payload, version in zip(payloads, versions)
        ):
            self._confirm_checkpoint_move(move, versions)
            return _MoveResult.CONFIRMED
        if move.source.id != move.destination.id and tuple(zip(payloads, versions)) == tuple(
            (target.stored, target.version) for target in targets
        ):
            return _MoveResult.RETRY
        self._resolve_checkpoint_move_conflict(move, snapshots, write_timeout=write_timeout)
        return _MoveResult.CONFLICT

    def _resolve_checkpoint_move_conflict(self, move, snapshots, *, write_timeout):
        """Discard the superseded move, and retire only a marker we still own."""
        self._checkpoint_base = self._checkpoint_target = None
        owned = None
        for target, snapshot in zip((move.source, move.destination), snapshots):
            current = _SessionTarget.from_snapshot(snapshot)
            if not current.stored or current.stored.get(OPEN_FIELD) is not True:
                continue
            generation = _session_generation(current.stored)
            authorized = (
                generation == _session_generation(target.stored) or current.stored == target.attempted
                or (target is move.destination and move.acknowledgement_uncertain
                    and generation == _session_generation(move.payload))
            )
            if owned is None and generation is not None and generation[0] == self.writer and authorized:
                owned = current
            else:
                self._foreign_open_after_move.add(current.id)
        if owned is not None:
            marker = self._owe_marker(owned, metadata_only=True)
            marker.release_if_foreign = True
            self._probe_marker(marker, write_timeout=write_timeout, refresh=False)
        log(f"session move {move.source.id} -> {move.destination.id} superseded; preserved authoritative rows")

    def _confirm_checkpoint_move(self, move, versions):
        for target, payload, version in zip(
            (move.source, move.destination), (move.source_after, move.payload), versions,
        ):
            target.stored, target.version, target.attempted = payload, version, None
            self.counter.record("session")
        source_basis = (
            self._checkpoint_base[2] if move.source_after is not None and self.boot_session_prefix
            and move.source.id == self.boot_session_prefix[0] else None
        )
        self._confirm_session_write(move.source, source_basis)
        boot_row = self.boot_session_prefix and move.destination.id == self.boot_session_prefix[0]
        self._confirm_session_write(move.destination, move.local_basis if boot_row else None,
                                    checkpoint=move.checkpoint)
        if move.checkpoint:
            self._checkpoint_target = move.destination
            if self.open_interval is not None:
                self.open_interval.pop("checkpoint_attempt_wh", None)
        else:
            self._checkpoint_base = self._checkpoint_target = None
            self._last_finalized_session_id = move.destination.id
        log(f"session moved: {move.source.id} -> {move.destination.id} ({move.payload['wh']:g} Wh)")

    def _closed_seed_receipt(self, target, revision, write_timeout):
        def covers(payload):
            return payload and payload.get(OPEN_FIELD) is not True and revision in _covered_revisions(payload)

        if target is not None and covers(target.stored):
            return True
        return any(
            covers(snapshot.to_dict())
            for snapshot in self.db.collection("sessions").where(
                filter=FieldFilter(COVERED_STATUS_UPDATES, "array_contains", _revision_value(revision))
            ).stream(**_session_rpc_options(write_timeout))
        )

    def _retry_close_candidate(self, *, write_timeout=None):
        if not self._closes_waiting_for_candidate:
            return True
        project = self._closes_waiting_for_candidate[0]
        if not project(write_timeout=write_timeout):
            return False
        self._closes_waiting_for_candidate.popleft()
        if project is self._prefix_close_pending:
            self._prefix_close_pending = None
        return True

    def _commit_session(self, target, payload, *, write_timeout, retrying):
        ref = self.db.collection("sessions").document(target.id)
        for _ in range(2):
            if target.attempted is not None or (target.stored is not None and target.version is None):
                snapshot = ref.get(**_session_rpc_options(write_timeout))
                stored = snapshot.to_dict()
                if target.attempted is not None and stored == target.attempted:
                    # The exact payload (including writer/seq on a checkpoint)
                    # landed. Adopt only its CAS version, not its arithmetic.
                    target.stored = stored
                    target.version = snapshot.update_time
                    target.attempted = None
                    self.counter.record("session")
                    if stored == payload:
                        return
                    marker = self._retiring_marker
                    owned_open = marker is not None and marker.target is target and marker.adopts(stored)
                    if owned_open:
                        marker.adopted_open = True
                    if retrying and stored.get(OPEN_FIELD) is True and not owned_open:
                        raise _SessionConflict(
                            f"session {target.id} already checkpointed; discarded older pending close"
                        )
                elif stored != target.stored or (
                    target.version is not None and snapshot.update_time != target.version
                ):
                    raise _SessionConflict(f"session {target.id} changed; preserved stored version")
                target.version = snapshot.update_time
                target.attempted = None
            if target.stored is not None and target.version is None:
                raise _SessionConflict(f"session {target.id} has no update time")
            rpc_options = _session_rpc_options(write_timeout)
            try:
                if target.stored is None:
                    target.attempted = payload
                    result = ref.create(payload, **rpc_options)
                else:
                    fields = _session_update_fields(target.stored, payload)
                    option = self.db.write_option(last_update_time=target.version)
                    target.attempted = payload
                    result = ref.update(fields, option=option, **rpc_options)
            except (InvalidArgument, PermissionDenied, Unauthenticated):
                # These rejections cannot have committed. Transport errors
                # are not proof of failure; retain the payload for readback.
                target.attempted = None
                raise
            except (AlreadyExists, FailedPrecondition, NotFound):
                # Refresh on the next iteration. A foreign version cannot
                # authorize writing this stale projection.
                continue
            target.stored = payload
            target.version = result.update_time
            target.attempted = None
            self.counter.record("session")
            return
        raise RuntimeError(f"session {target.id} CAS retry exhausted")

    def _write_session(
        self, session_id, record, *, target=None, checkpoint=False, write_timeout=None,
        retrying=False, local_basis=None,
    ):
        """Persist one absolute projection; only closes are retained for retry."""
        payload = {key: value for key, value in record.items() if key != "_id"}
        if target is None:
            target = _SessionTarget(session_id)
        if retrying:
            local_basis = self._pending_live_basis.get(session_id)
        boot_row = self.boot_session_prefix is not None and session_id == self.boot_session_prefix[0]
        local_basis = (
            local_basis or self.boot_local_projection_bases.get(_version_key(target.version))
            if boot_row else None
        )
        try:
            self._commit_session(target, payload, write_timeout=write_timeout, retrying=retrying)
        except _SessionConflict as exc:
            if checkpoint:
                target.attempted = None
            if local_basis is not None:
                self.discarded_boot_basis_days.update(local_basis[2])
            self.pending_sessions.pop(session_id, None)
            self._pending_targets.pop(session_id, None)
            self._pending_live_basis.pop(session_id, None)
            log(str(exc))
            return False
        except Exception as exc:
            self.counter.note_failure(exc)
            if not checkpoint:
                self.pending_sessions[session_id] = {**payload, "_id": session_id}
                self._pending_targets[session_id] = target
                if local_basis is not None:
                    self._pending_live_basis[session_id] = local_basis
                else:
                    self._pending_live_basis.pop(session_id, None)
            kind = "checkpoint" if checkpoint else "write"
            suffix = "" if checkpoint else "; will retry"
            log(f"session {kind} failed ({exc.__class__.__name__}: {exc}){suffix}")
            return False
        else:
            self._confirm_session_write(target, local_basis, checkpoint=checkpoint)
            kind = "checkpoint" if checkpoint else "recorded"
            log(f"session {kind}: {session_id} ({payload['wh']:g} Wh)")
            return True

    def _confirm_session_write(self, target, local_basis, *, checkpoint=False):
        self.pending_sessions.pop(target.id, None)
        self._pending_targets.pop(target.id, None)
        self._pending_live_basis.pop(target.id, None)
        if local_basis is not None:
            self.boot_local_projection_bases[_version_key(target.version)] = local_basis
        if not checkpoint and target.settles_rebase is not None:
            rebase, close = target.settles_rebase
            target.settles_rebase = None
            if self._counter_rebase is rebase and (target.stored or {}).get("counter_close_wh") == close:
                self._counter_rebase = None
        if not checkpoint and target.seed_overlap is not None:
            self._exclude_seed_overlap(*target.seed_overlap)
            target.seed_overlap = None
        marker = self._retiring_marker
        if not checkpoint and marker is not None and marker.target is target:
            self._retiring_marker = None

    def resolve_boot_close_ack(self, *, timeout):
        """Confirm an ambiguous boot-row close by readback without issuing a write."""
        if self.boot_session_prefix is None:
            return
        session_id = self.boot_session_prefix[0]
        target = self._pending_targets.get(session_id)
        record = self.pending_sessions.get(session_id)
        if target is None or record is None:
            return
        expected = {key: value for key, value in record.items() if key != "_id"}
        if target.attempted != expected:
            return
        try:
            snapshot = self.db.collection("sessions").document(session_id).get(retry=None, timeout=timeout)
        except Exception as exc:
            log(f"boot close readback unavailable for {session_id} ({exc}); will retry")
            return
        if snapshot.update_time is not None and snapshot.to_dict() == expected:
            target.stored, target.version, target.attempted = expected, snapshot.update_time, None
            self._confirm_session_write(target, self._pending_live_basis.get(session_id))
            self.counter.record("session")

    def _flush_pending_session(self, *, write_timeout=None):
        """Retry at most one write per tick, rotating failures to the back."""
        if self.pending_sessions:
            session_id = next(iter(self.pending_sessions))
            self._write_session(session_id, self.pending_sessions.pop(session_id),
                                target=self._pending_targets.get(session_id),
                                write_timeout=write_timeout, retrying=True)

    def consider_session_checkpoint(self):
        """Checkpoint a growing open block on its five-minute cadence."""
        self.checkpoint_session("charging interval")

    def checkpoint_session(self, reason, force=False, *, write_timeout=None):
        """Persist the last charging observation without consuming block facts."""
        interval, sample = self.open_interval, self._last_positive
        if interval is None or self._last_observation is None:
            return
        target = self._checkpoint_target or (self._resume_target if self._resumed_tail else None)
        rebase = self._counter_rebase
        correction_due = (
            target is not None and rebase is not None and interval.get("checkpoint_rebase") is not rebase
        )
        if sample is None and not correction_due:
            return
        data, observed_at, observed_boot = self._last_observation
        if data.get("state") != 3:
            return
        if not force:
            if not correction_due and sample.interval_wh <= interval.get("checkpoint_wh", 0.0):
                return
            now = time.monotonic()
            if now < interval["checkpoint_at"]:
                return
            # Failed attempts wait for the next cadence rather than spinning.
            interval["checkpoint_at"] = now + SESSION_CHECKPOINT_SEC
            if write_timeout is None:
                deadline = now + PERIODIC_SESSION_RPC_BUDGET_SEC
                write_timeout = lambda: deadline - time.monotonic()
        if self._retiring_marker is not None:
            log(f"session checkpoint skipped on {reason}: marker {self._retiring_marker.id} unresolved")
            return
        if self._closes_waiting_for_candidate:
            log(f"session checkpoint skipped on {reason}: previous close candidate unresolved")
            return
        if self._foreign_open_after_move:
            try:
                for session_id in tuple(self._foreign_open_after_move):
                    row = self.db.collection("sessions").document(session_id).get(
                        **_session_rpc_options(write_timeout)
                    ).to_dict()
                    if row and row.get(OPEN_FIELD) is True:
                        return
                    self._foreign_open_after_move.discard(session_id)
            except Exception as exc:
                log(f"session checkpoint ownership lookup failed ({exc}); will retry")
                return
        if sample is None:
            # A timer-less first tick after resuming can correct the inherited
            # baseline without producing a new measured sample.
            confirmed = self._checkpoint_baseline(target, rebase, write_timeout=write_timeout)
        else:
            confirmed = self._finalize_session(
                data, checkpoint=True, force=force, observed_at=observed_at,
                observed_boot=observed_boot, write_timeout=write_timeout,
            )
        if confirmed:
            # Only a write or an exact CAS readback confirms saved growth.
            if sample is not None:
                interval["checkpoint_wh"] = sample.interval_wh
            interval["checkpoint_rebase"] = rebase

    def _checkpoint_baseline(self, target, rebase, *, write_timeout):
        if self._checkpoint_move is not None:
            return False  # Only the regular projection can resolve a pending row move.
        stored = target.attempted or target.stored or {}
        if stored.get(OPEN_FIELD) is not True:
            return False
        if (stored.get("counter_close_wh"), stored.get("ended_at")) == (rebase.energy, rebase.at):
            payload = stored  # Confirm an ambiguous write without another generation.
        else:
            self._seq += 1
            payload = {**stored, "counter_close_wh": rebase.energy, "ended_at": rebase.at,
                       "writer": self.writer, "seq": self._seq}
        if self._write_session(target.id, payload, target=target, checkpoint=True, write_timeout=write_timeout):
            self._checkpoint_target = target
            return True
        return False

    def drain_session(self, *, write_timeout):
        """Clear checkpoint prerequisites before spending budget on unrelated closes."""
        attempted_owners = []
        if write_timeout() > 0 and self._resume_open_session(write_timeout=write_timeout):
            while write_timeout() > 0:
                self._replay_session_observations(write_timeout=write_timeout, draining=True)
                while self._closes_waiting_for_candidate and write_timeout() > 0:
                    if not self._retry_close_candidate(write_timeout=write_timeout):
                        break
                if self._deferred_observations and self._prefix_close_pending is None and write_timeout() > 0:
                    continue
                marker = self._retiring_marker
                if marker is None or write_timeout() <= 0:
                    break
                owner = self._owning_close(marker)
                if owner is not None:
                    attempted_owners.append((marker, owner))
                    self._write_session(marker.id, owner, target=marker.target,
                                        write_timeout=write_timeout, retrying=True)
                    if self._owning_close(marker) is not None:
                        break
                if self._retiring_marker is marker:
                    if write_timeout() <= 0 or not self._probe_marker(marker, write_timeout=write_timeout):
                        break
            if write_timeout() > 0:
                self.checkpoint_session("shutdown", force=True, write_timeout=write_timeout)
        pending = sorted(
            (
                (key, record) for key, record in self.pending_sessions.items()
                if not any(
                    marker is self._retiring_marker and marker.id == key
                    and marker.target is self._pending_targets.get(key) and record == payload
                    for marker, payload in attempted_owners
                )
            ),
            key=lambda item: (item[1]["started_at"], item[0]),
        )
        for index, (session_id, record) in enumerate(pending):
            timeout = write_timeout()
            if timeout <= 0:
                skipped = ", ".join(session_id for session_id, _ in pending[index:])
                log(f"shutdown write budget exhausted; unattempted session IDs: {skipped}")
                break
            self._write_session(session_id, record, target=self._pending_targets.get(session_id),
                                write_timeout=write_timeout, retrying=True)

    def record_history(self, total, *, observed_local=None, acquired_boot=None):
        """Accumulate the total_energy delta into the history accumulator.

        One flush later moves both counters -- the daily ``kwh`` total and
        the ``hours.<HH>`` bucket for the hour each delta was observed in --
        as a single masked-merge write per day document (issue #94). The
        baseline advances on observation; the accumulator holds the energy
        until a write lands, so a failed flush retries the same deltas
        instead of losing them. A paired HTTP period sample supplies its
        local observation time so the meter delta uses the same date.

        Like ``_track_interval``, an upward step must fit within
        ``_interval_step_allowance(gap)`` over the elapsed monotonic gap
        since the last observation (``history_seen_at``) so a corrupt meter
        jump cannot pollute daily history, while a transient ``0`` reading
        when ``total_energy > 0`` is ignored without wiping the baseline.
        Expose the raw step in Wh and its acceptance for a session observation
        on the same tick. Acceptance does not depend on a successful flush.
        """
        self.total_step_wh = None
        self.total_step_accepted = False
        if not _is_number(total) or not math.isfinite(total):
            return
        total = float(total)
        if not self.seeded:
            # No trustworthy baseline yet: keep a provisional one and retry the
            # seed, so the eventual delta starts at the last stored reading.
            self.total_energy = total
            if not self._history_paused_logged:
                log("history paused: status seed unavailable (retrying)")
                self._history_paused_logged = True
            return
        now = _interval_clock() if acquired_boot is None else acquired_boot
        if self.history_seen_at is not None:
            now = max(self.history_seen_at, now)
        previous = self.total_energy
        if previous is None:
            self.total_energy = total
            self.history_seen_at = now
            return  # first observation is a baseline only
        if total == 0 and previous > 0:
            log(
                f"history reading ignored: transient total_energy=0 "
                f"(keeping baseline {previous:g} kWh)"
            )
            return
        gap = None if self.history_seen_at is None else now - self.history_seen_at
        delta = total - previous
        self.total_step_wh = delta_wh = delta * 1000.0
        if delta < 0:
            log("total_energy reset; rebaselining history")
            self.total_energy = total
            self.history_seen_at = now
            return
        if delta == 0:
            self.total_step_accepted = True
            self.total_energy = total
            self.history_seen_at = now
            return
        allowed_wh = _interval_step_allowance(gap) if _is_number(gap) else None
        if allowed_wh is not None and delta_wh > allowed_wh:
            log(
                f"history step dropped: {delta:.3f} kWh ({delta_wh:.0f} Wh) in "
                f"{_gap_seconds(gap)} exceeds the {allowed_wh:.0f} Wh the "
                f"charger could deliver; rebaselining history"
            )
            self.total_energy = total
            self.history_seen_at = now
            return
        self.total_energy = total
        self.history_seen_at = now
        self.total_step_accepted = True
        self.history.observe(
            delta, observed_local if observed_local is not None else _localnow()
        )

    def consider_history_flush(self):
        """Flush pending history when the charging interval elapsed (issue #94).

        The other flush points call ``history.flush`` directly: the hour
        rollover inside the accumulator, the session close in ``observe``,
        and the shutdown drain in ``run``.
        """
        self.history.consider(self.state == 3)


def _redundant_session_telemetry(previous, current):
    # A queued receipt extends the observation tuple and cannot be coalesced.
    if len(previous) != len(current) or previous[6] not in (None, 0) or previous[6:] != current[6:]:
        return False
    return previous[1:3] == current[1:3] and all(
        previous[0].get(field) == current[0].get(field)
        for field in ("state", "session_energy", "elapsed", "vehicle", "pilot", "voltage")
    )


def _vehicle_connected(data):
    """True when the charger reports a plugged-in vehicle (counters persist)."""
    vehicle = data.get("vehicle")
    return _is_number(vehicle) and vehicle != 0


def _status_revision(value):
    if not isinstance(value, datetime) or value.tzinfo is None:
        return None
    epoch = value.replace(microsecond=0) - datetime(1970, 1, 1, tzinfo=UTC)
    nanos = getattr(value, "nanosecond", 0) or value.microsecond * 1000
    return epoch.days * 86400 + epoch.seconds, nanos


def _version_key(value):
    return _status_revision(value) if isinstance(value, datetime) else value


def _revision_value(revision):
    return {"seconds": revision[0], "nanos": revision[1]}


def _recent_revisions(revisions, pins=()):
    return tuple(dict.fromkeys((*pins, *sorted(set(revisions), reverse=True))))[:MAX_STATUS_RECEIPTS]


def _covered_revisions(record):
    revisions = (record or {}).get(COVERED_STATUS_UPDATES)
    if not isinstance(revisions, list):
        return ()
    return tuple(
        (item["seconds"], item["nanos"]) for item in revisions
        if isinstance(item, dict) and type(item.get("seconds")) is int and type(item.get("nanos")) is int
        and 0 <= item["nanos"] < 1_000_000_000
    )


def _usable_reading(value):
    """A usable raw counter reading (Wh), or None when it is unknown.

    The charger's ``session_energy`` is a counter: only a finite, non-negative
    number is a reading. A bool is not a number (``_is_number``), and a NaN,
    inf, negative or non-numeric value cannot be a baseline, so every caller
    treats it as absent rather than as zero (#245).
    """
    if not _is_number(value):
        return None
    value = float(value)
    return value if math.isfinite(value) and value >= 0 else None


def _usable_opening(value):
    """A fresh counter reading a block may latch as its live opening (#245).

    The cleared-epoch direction test reads the block's opening counter, and it
    may do so only from a *positive* fresh reading. A zero is ambiguous, not
    evidence: the firmware zeroes ``session_energy`` on a single end-of-charge
    payload (``pi/README.md``), so a lone zero can sit in front of a counter
    that never left its epoch. An opening decided by it would call the
    recovered counter a new epoch and split the block against the previous
    document's close, counting that document's whole figure again. The gate
    therefore keeps looking past non-positive readings: the block's opening is
    its first *positive* fresh one, and a block that never receives one has no
    live opening at all (a zero, a seed or a cached replay is no proof) and is
    decided by the continuation rule, which never duplicates. Values a real
    clear produces are small but positive -- any poll after the clear -- so
    this needs no magnitude band.
    """
    reading = _usable_reading(value)
    return reading if reading is not None and reading > 0 else None


def _usable_counter_close(value):
    """The stored raw-counter close, or None when it is unknown (#245).

    ``counter_close_wh`` is optional and additive: a document written before
    the field existed has none, and a corrupt value (a non-number, a bool,
    NaN/inf, or a negative figure) is unknown rather than an error. The writer,
    the merge's carry and its continuation decision all read it this way.
    """
    return _usable_reading(value)


def _merge_session(candidate, record, vehicle_connected, **facts):
    """Return the merged row without the tracker's receipt eligibility facts."""
    return _merge_session_projection(candidate, record, vehicle_connected, **facts)[0]


def _merge_session_projection(
    candidate,
    record,
    vehicle_connected,
    *,
    plug_in_live=False,
    block_carried=False,
    plug_in_started_at=None,
    opened_after_disconnect=False,
    block_open_wh=None,
    block_seed_wh=None,
    block_first_step_wh=None,
    block_open_live=False,
    close_credited=False,
    settled_close_wh=None,
    settled_prefix_id=None,
    block_step_rejected=False,
    rolled_back=False,
    counter_rebased=False,
    carried_accumulation=False,
    reset_seen=False,
    live_pair_wh=None,
    resumed=False,
    resume_wh=None,
    resume_tail=False,
    checkpoint=False,
    latched_merge=None,
    live_wh=None,
    live_end=None,
    live_span=0.0,
):
    """Merge one session record into the previous one when it is a continuation.

    Returns a copy of ``record`` (with the previous ``_id`` when merged) and
    never lowers wh/elapsed, so a merged write cannot double-count or go
    negative.

    Two facts the tracker alone knows steer the decision (#229) and neither is
    readable from the documents, so both default to the conservative answer for
    a caller with no tracker (the direct-merge tests, a manual reconstruction):
    ``opened_after_disconnect`` -- a disconnect was observed *before* the
    plug-in this record was measured in opened (a disconnect is
    ``VEHICLE_GONE_TICKS`` consecutive vehicle-absent ticks, so one bad reading
    is not one, #240) -- and the plug-in the record was measured in
    (``plug_in_live`` as the tick found it, ``block_carried`` for the block
    being written, ``plug_in_started_at``).

    Across a disconnect observed *before* this plug-in opened the previous
    record is a *different* plug-in's, so there is no merge at all: the
    charger's counter may still hold that session's energy, and folding this
    record into its document -- or it into this one -- would count the energy
    twice. The disconnect must precede the plug-in: a block the bridge booted
    into has its own earlier record from before the restart, and a plug-in's
    own close tick comes after the open the flag was sampled at, so it keeps
    the pre-fix tests below. Inside a plug-in the bridge saw
    continue, a charger that restarted its own timer (a smaller ``elapsed``, or
    a close tick that also reports the vehicle gone) must not split it:
    ``block_carried`` says this record's ``wh`` already covers the plug-in's
    energy -- the per-tick accumulation, or a counter the charger carried
    into the block at no more than one observation window's growth -- so the
    merge needs no timer comparison and the record lands in the earlier
    document. A boot is never vouched, structurally: the tracker only sets
    ``block_carried`` on a block of a plug-in it watched continue, and a
    boot's plug-in began before it could observe it. ``block_carried`` is an
    identity fact (whether the merge is licensed), never an energy one: it does
    not exempt the block from the continuation rule below, because that record's
    ``wh`` covers energy only up to its own close and the raw difference since
    that close is exactly the rest.

    The merged document also carries ``counter_close_wh`` forward (#245):
    ``_write_session`` replaces the whole document, so every field the merged
    record keeps must be copied by hand. Its value is the new record's raw
    close -- the document's last observation -- and nothing at all when the
    new record has none. The candidate's older close is deliberately not
    substituted: it can sit below energy the merged ``wh`` already covers
    (the ambiguous zeroed close after a resumed block), so presenting it as
    this document's close would hand a continuation decision a delta baseline
    from an earlier block and count that energy twice. Absence is unknown and
    sends that document down the legacy path. The one exception is a close no
    live charging reading confirmed -- a replay of a session the previous
    process already wrote, whose close came from the boot seed
    (``_seeded_close_unconfirmed``): the seed can predate the stored close, so
    it may never move that close backwards (the roll keeps the later reading,
    safe because within one epoch the higher one is the later) and it is
    omitted when the candidate has no readable close.

    The continuation decision (#245 PR-2) reads that stored close: within one
    counter epoch the charger's counter is monotone, so a block whose first
    live reading (``block_open_wh``) is at or above the previous document's
    ``counter_close_wh`` is the same epoch, and the energy drawn since that
    close is exactly ``block_close - counter_close_wh`` -- whichever plug-in
    drew it (a same-plug-in continuation, a mid-block boot, an unwitnessed
    carried replug alike). The merged ``wh`` is the previous figure plus that
    delta instead of the two documents' ``max``: a raised or accumulated figure
    (whose ``wh`` exceeds its own close) then still gains the continuation's
    energy, and the document's close moves to the block's. ``started_at`` and
    ``elapsed`` keep today's ``min``/``max``. The same monotonicity vetoes the
    decision when this run has itself read the counter below that close twice
    in a row (``live_pair_wh``): two consecutive live readings under it prove a
    clear, so the block is a new epoch's however far it regrew before its first
    charging reading, and a fusion across that boundary would lose the new
    epoch's energy below the close. One reading alone is not enough (#240's
    convention): the firmware can zero ``session_energy`` on the close tick,
    and treating that as a clear would veto a genuine pause/resume and let the
    legacy ``max`` re-instate the raw cumulative the previous block had just
    corrected. ``_live_clear_witnessed`` holds that fact; absent evidence
    leaves the direction test as it was. That same witness *decides* the
    boundary where the direction test cannot see it: a block that opened on a
    fresh zero and regrew past the close before its first positive reading has
    no opening below the close to compare, but the witness is independent
    evidence, so ``cleared_boundary`` is set and the policy below writes the
    document instead of the legacy ``max``.

    A block whose first live reading is *below* the stored close is a cleared
    counter (#245 PR-3), and so is a block whose run watched the counter below
    that close twice in a row: within one epoch the counter never falls, so the
    charger cleared it between the two observations. The block's *own* energy is
    exact either way -- the new epoch starts at zero, so its whole raw close is
    new energy and fusing writes ``previous.wh + block_close`` -- but the
    *identity* of a cleared epoch at a boundary no observation covered is not
    provable: a firmware clear mid-plug-in and an unplug/replug while the
    bridge was down leave the same stored evidence (a prior document and a
    from-zero block), and no tick, journal line or field distinguishes them.
    ``cleared_epoch_policy()`` holds the owner's recorded decision: split, so
    the record becomes its own document with its own id, start, elapsed and
    close. The exception is a block contiguous with the previous document
    (``overlaps``/``close_start``): there the #240 replug-inside-one-window
    blind spot would otherwise price one window twice, so the two epochs are
    fused as ``previous.wh + block_close``. One journal line states every
    cleared decision.

    The trim keeps the interval list truthful on that path. A boot seed's first
    step is measured from the *persisted* baseline, which can predate the
    previous document's close; the energy between the two is already in the
    previous document, so it is removed from the new block's first interval
    (``block_seed_wh``/``block_first_step_wh`` are the evidence; there is no
    flag). Only the new record's list is trimmed -- the candidate's intervals
    belong to earlier blocks. The arithmetic cannot tell that stale seed from a
    fresh one of a cleared epoch, so on a misclassified fusion it also removes
    genuinely measured new-epoch energy.

    ``block_open_wh``, ``block_seed_wh`` and ``block_first_step_wh`` default to
    None, the conservative legacy answer, so a caller with no tracker (the
    direct-merge tests, a manual reconstruction) keeps today's decision. The
    continuation path also requires a usable stored close and a non-negative
    delta; a run that has itself read the counter below that close twice takes
    the same path (``live_pair_wh``). A carried or vouched block is *not*
    excluded: the raw difference applies there too, because a ``wh`` that
    covers the plug-in still covers energy only up to the document's own close,
    so counting from that close counts each Wh once -- ``max`` is correct only
    where the block's close equals the stored one (no growth). ``reset_seen``
    remains the primary exclusion, the tracker's own counter-reset fact,
    passed explicitly because
    ``block_carried`` is sampled when the block opens: a reset inside the block
    leaves it False while the record's ``wh`` has become the per-tick
    accumulation, and the raw delta would then be smaller than that
    accumulation -- a lowered figure, which no merge may write. A
    ``block_step_rejected`` accumulation (``carried_accumulation``) is the
    second: its ``wh`` deliberately excludes a jump the allowance called
    physically impossible, so the raw delta would re-admit exactly that energy.
    A judged restore additionally vetoes raw provenance across an empty
    pause. If the existing identity rules select a merge, only the new
    block's accepted delta is added to the settled prefix.
    """
    seed_represented = (
        not (rolled_back or counter_rebased) and _usable_opening(block_seed_wh) is not None
        and record["wh"] >= block_seed_wh
        and not (block_open_live and _cleared_boundary(
            block_seed_wh, _usable_opening(block_open_wh), _usable_counter_close(record.get("counter_close_wh")),
        ))
    )
    settled_epoch = settled_close_wh is not None and not (
        reset_seen or rolled_back or counter_rebased or block_step_rejected or opened_after_disconnect
    )
    if settled_epoch and (
        not candidate or candidate.get("_id") != settled_prefix_id or latched_merge is False
    ):
        # Even if the prefix cannot be updated, only measured new growth can
        # stand alone. A raw cumulative would bill the settled energy again.
        return ({**record, "wh": live_wh} if live_wh else None), False, 0.0
    if not candidate or latched_merge is False:
        return dict(record), seed_represented, 0.0
    try:
        existing_start = candidate["started_at"]
        existing_end = candidate["ended_at"]
        existing_wh = float(candidate["wh"])
        existing_elapsed = float(candidate.get("elapsed") or 0)
    except (KeyError, TypeError, ValueError):
        return dict(record), seed_represented, 0.0
    if (
        opened_after_disconnect
        and isinstance(plug_in_started_at, datetime)
        and existing_end < plug_in_started_at
    ):
        # The previous record closed before this plug-in opened, and the
        # disconnect between them was seen: a different plug-in, whose energy
        # stays in its own document (#229). The flag is per plug-in, so a
        # disconnect observed on *this* plug-in's close tick -- including a
        # block the bridge booted into -- does not qualify.
        return dict(record), False, 0.0
    tolerance = timedelta(seconds=SESSION_MERGE_TOLERANCE)
    overlaps = (
        existing_end + tolerance >= record["started_at"]
        and record["ended_at"] + tolerance >= existing_start
    )
    close_start = abs(record["started_at"] - existing_start) <= tolerance
    # While plugged in the charger counters are cumulative; neither value may
    # shrink (a shrink means a firmware counter reset, i.e. a new session).
    # The tracker's vouching replaces the timer and vehicle half of that test
    # for the one case the counters' shape cannot show: a plug-in it watched
    # from its first charging tick to this close, whose record already holds
    # the plug-in's whole energy.
    vouched = (
        plug_in_live
        and block_carried
        and isinstance(plug_in_started_at, datetime)
        and existing_end >= plug_in_started_at
    )
    gap = (record["started_at"] - existing_end).total_seconds()
    cumulative = (
        gap <= SESSION_MERGE_MAX_GAP
        and record["wh"] >= existing_wh
        and (vouched or (vehicle_connected and record["elapsed"] >= existing_elapsed))
    )
    # The continuation decision (#245 PR-2) is its own arm: the provenance
    # evidence can license a merge the legacy tests refuse, because a record
    # whose figure is a per-tick accumulation (or a raised prior's) need not
    # exceed the previous document's wh to be the same counter epoch.
    previous_close = _usable_counter_close(candidate.get("counter_close_wh"))
    block_open = _usable_reading(block_open_wh)
    block_close = _usable_counter_close(record.get("counter_close_wh"))
    # The journal's opening field is formatted here, once, from a value that
    # is never ``None``. Formatting ``block_open`` directly raises
    # ``TypeError`` for a block whose opening tick carried no usable counter,
    # and that error reaches ``_finalize_session``'s corrupt-record guard --
    # which treats it as a corrupt *previous* record, logs ``session merge
    # skipped`` and writes this block standalone. A logging error must never
    # decide the document shape (#252), so an unknown opening is named instead
    # (``block opened unknown``, no unit) and the split/fuse decision below is
    # made exactly as it is for a zero opening.
    opening_text = "unknown" if block_open is None else f"{block_open:g} Wh"
    delta = None
    cleared_boundary = False
    settled_continuation = settled_epoch and candidate.get("_id") == settled_prefix_id
    # A judged rollback proves neither continuation nor regrowth from zero:
    # the landing level is old energy, even if it is below the stored close.
    if not (reset_seen or rolled_back or counter_rebased or (block_step_rejected and carried_accumulation)):
        # ``reset_seen`` is the first exclusion: a reset inside this block made
        # its wh the per-tick accumulation, and the raw delta can sit below
        # that accumulation, which no merge may write. A carried or vouched
        # block on a clean accumulation is *not* excluded -- that record's wh
        # covers energy only up to its own close, so the raw difference since
        # that close counts each Wh once, and letting ``max`` run instead would
        # re-instate the carried baseline this rule already corrected (a
        # zero-growth pause/resume would jump back to the block's raw
        # cumulative).
        #
        # A step this block dropped as undeliverable is the second exception
        # (#245 PR-2): its accumulation ``wh`` excludes the rejected jump, so
        # the raw delta since the stored close would re-admit exactly that
        # energy -- an over-count the tracker already ruled physically
        # impossible. Only an accumulation record is affected (``reset_seen``
        # is handled above and ``carried_accumulation`` is the carried one); a
        # block whose ``wh`` is still the charger's cumulative never subtracted
        # the jump, so the raw delta adds nothing it did not already hold.
        #
        # A first *positive live* reading below the stored close is the
        # cleared-epoch direction test (#245 PR-3): the counter fell, so the
        # charger cleared it and this block belongs to a new epoch.
        # ``block_open_live`` is required because a boot seed is a persisted
        # baseline no observation of this process confirmed -- it can predate
        # the stored close (the replay PR-2's roll-forward guards) -- and a
        # fresh zero is ambiguous (the firmware zeroes one payload), so neither
        # can prove a boundary.
        # The evidence can also arrive after the block opened: two consecutive
        # live readings below the stored close (#240's convention) are a clear
        # this process watched, and they decide the same boundary when the
        # direction test is blind to it -- a block that opened on the counter's
        # zero, took its first positive reading only after the new epoch had
        # regrew past the close, and so has no opening below it to compare.
        # Both facts prove the boundary; ``cleared_epoch_policy()`` -- split by
        # default -- owns the document shape either way, so a witnessed clear
        # is not left to the legacy ``max`` (whose premise, that the later
        # figure contains the earlier one, is false across a clear). Only a
        # usable block close can decide, since the new epoch's energy is that
        # figure; without it neither policy could write an exact document.
        if not settled_continuation and block_open_live and _cleared_boundary(
            previous_close, block_open, block_close
        ):
            cleared_boundary = True
        elif not settled_continuation and block_close is not None and _live_clear_witnessed(
            live_pair_wh, previous_close
        ):
            cleared_boundary = True
        else:
            delta = _continuation_delta(previous_close, block_open, block_close)
    if cleared_boundary and not (overlaps or close_start or latched_merge):
        # What the boundary *is* stays the owner's policy, not evidence: even a
        # witnessed clear does not say whether the car stayed plugged in, so a
        # mid-plug-in firmware clear and a replug during downtime are the same
        # stored shape. The recorded decision splits them so the new epoch owns
        # its id, start and elapsed.
        if cleared_epoch_policy() == "split":
            log(
                f"session {candidate.get('_id') or 'pending'}: counter cleared "
                f"from {previous_close:g} Wh; block opened {opening_text} and "
                f"closed {block_close:g} Wh; split into a new document "
                f"(wh {record['wh']:g} Wh)"
            )
            return dict(record), False, 0.0
    if (
        delta is None
        and not cleared_boundary
        and not (overlaps or close_start or cumulative or resumed or latched_merge or settled_continuation)
    ):
        return dict(record), seed_represented, 0.0
    credited_seed_step = close_credited and not block_open_live and block_first_step_wh is not None
    if (
        credited_seed_step and delta is None and not cleared_boundary
        and not (reset_seen or rolled_back or counter_rebased or block_step_rejected)
        and previous_close is not None and block_close is not None
    ):
        # The selected prefix already covers the stale part of the seed step.
        # The close measures growth within that merge, not the block's identity.
        delta = max(0.0, block_close - previous_close)
    merged = dict(record)
    # ``_write_session`` replaces the whole projection, so a
    # merged write must copy every field it keeps by hand. Provenance belongs
    # to the document's last observation -- the new record's close, or nothing
    # at all (#245). An older candidate close is never substituted: it can sit
    # below energy the merged ``wh`` already covers, so presenting it as this
    # document's close would make a continuation's ``D.wh + (N.close - R)``
    # count that energy twice. Absence is unknown and takes the legacy path.
    provenance = _usable_counter_close(record.get("counter_close_wh"))
    # A fused cleared epoch's close is the block's own raw close: the new epoch
    # restarted at zero, so that figure is this document's last observation and
    # a later merge's baseline. The seed-roll guard below does not apply to it:
    # it protects a close no live reading confirmed from moving *backwards*,
    # and a cleared epoch's close is a different epoch's figure.
    if (
        not cleared_boundary
        and not close_credited
        and provenance is not None
        and _seeded_close_unconfirmed(block_seed_wh, block_open_live)
    ):
        # The one close no live charging reading ever confirmed: a replay of a
        # session the previous process already wrote, whose close came from the
        # boot seed (:268-270, then :812-819). The seed is the *persisted*
        # baseline, so it can predate the stored document's own close (the
        # bridge restarted before status/current held the stop) -- moving that
        # confirmed close back would hand the next continuation a baseline
        # below energy the document already holds, and F2 would count the
        # difference again. Forwards is safe: within one epoch the higher
        # reading is the later one, and the merged ``wh`` (``max``) already
        # holds the outage's growth. A candidate with no readable close leaves
        # the figure unknown, so it is omitted and the next merge takes the
        # legacy path rather than inventing a baseline.
        stored_close = _usable_counter_close(candidate.get("counter_close_wh"))
        provenance = None if stored_close is None else max(stored_close, provenance)
    if provenance is not None:
        merged["counter_close_wh"] = provenance
    else:
        merged.pop("counter_close_wh", None)
    merged["started_at"] = min(existing_start, record["started_at"])
    merged["ended_at"] = max(existing_end, record["ended_at"])
    new_intervals = record.get("intervals")
    trim_wh = None
    if settled_continuation:
        # The already selected prefix, not a restarted timer or a raw
        # cumulative, owns the block. The interval measured only its new tail.
        merged["wh"] = existing_wh + (live_wh or 0.0)
        if previous_close is not None:
            merged["counter_close_wh"] = max(previous_close, block_close or 0.0)
        elif block_close is None or block_close < settled_close_wh:
            merged.pop("counter_close_wh", None)
    elif cleared_boundary:
        # A contiguous cleared counter (#240's replug inside one observation
        # window): the two epochs stay one record, and the new epoch's energy is
        # its raw close -- counted once, on top of the previous figure.
        merged["wh"] = existing_wh + block_close
        log(
            f"session {candidate.get('_id') or 'pending'}: counter cleared "
            f"from {previous_close:g} Wh; block opened {opening_text} and "
            f"closed {block_close:g} Wh; fused into the previous document "
            f"(wh {existing_wh:g} -> {merged['wh']:g} Wh)"
        )
    elif delta is None and counter_rebased and not resumed and live_wh is not None:
        # Identity was decided above. The candidate is the settled prefix (or
        # the latched pre-checkpoint base), so only this block's accepted
        # growth is new. Neither the process-wide plug-in sum nor the raw
        # counter can tell how much of that prefix this process observed.
        # Compare the accepted seed step to the selected prefix, not the
        # latched opening or the rebased close. Even a step that ends below
        # the prior close can be entirely represented by that prefix.
        overlap = _stale_seed_trim(block_seed_wh, block_first_step_wh, previous_close)
        if overlap is not None:
            trim_wh = min(overlap, block_first_step_wh, live_wh)
            new_intervals = _trim_first_interval(new_intervals, trim_wh)
            log(f"rebased merge: stale seed step trimmed by {trim_wh:g} Wh")
        merged["wh"] = existing_wh + live_wh - (trim_wh or 0.0)
    elif delta is None:
        # max, not sum: wh on either side already covers the whole plug-in --
        # the charger's cumulative when no reset was seen, or the per-tick
        # accumulation across the counter's epochs once one was (#195) or the
        # plug-in opened on a carried counter (#229) -- so the later record
        # contains the earlier's energy and summing would double-count. This is
        # the legacy decision, reached only where the provenance rule cannot
        # decide: no usable stored close, a watched clear that regrew past the
        # close first, a reset seen inside this block, or a rejected step.
        projected = record["wh"]
        if resumed and resume_wh is not None and (reset_seen or carried_accumulation):
            log(f"resumed accumulation stands on {resume_wh:g} Wh")
            projected += resume_wh
        merged["wh"] = max(existing_wh, projected)
        if credited_seed_step and previous_close is None and not (
            carried_accumulation or reset_seen or counter_rebased or rolled_back
        ):
            # A legacy prefix has no raw baseline. It can settle only the
            # part of this seed-derived step the merged aggregate adds.
            trim_wh = max(0.0, block_first_step_wh - (merged["wh"] - existing_wh))
            if trim_wh:
                new_intervals = _trim_first_interval(new_intervals, trim_wh)
                if block_close is not None and block_close < existing_wh:
                    merged.pop("counter_close_wh", None)
        if (
            previous_close is None and settled_close_wh is not None and block_close is not None
            and block_close < settled_close_wh
        ):
            merged.pop("counter_close_wh", None)
    else:
        # The counter continued: the raw difference is the energy drawn since
        # the previous document's own close, so it adds to the previous figure
        # exactly once -- and ``min(..., record.wh)`` is not involved, because
        # the two figures have different bases (the prior's wh may already hold
        # an earlier epoch, and the block's may be the accumulation).
        merged["wh"] = existing_wh + delta
        merged["counter_close_wh"] = max(previous_close, block_close) if credited_seed_step else block_close
        trim_wh = _stale_seed_trim(block_seed_wh, block_first_step_wh, previous_close)
        trimmed_note = ""
        if trim_wh is not None:
            if credited_seed_step:
                trim_wh = min(trim_wh, block_first_step_wh)
            new_intervals = _trim_first_interval(new_intervals, trim_wh)
            trimmed_note = f"; stale seed step trimmed by {trim_wh:g} Wh"
        log(
            f"session {candidate.get('_id') or 'pending'}: counter continued "
            f"from {previous_close:g} Wh; block opened {opening_text} and "
            f"closed {block_close:g} Wh ({delta:g} Wh since that close), wh "
            f"{existing_wh:g} -> {merged['wh']:g}{trimmed_note}"
        )
    merged["elapsed"] = int(max(existing_elapsed, record["elapsed"]))
    prior_intervals = candidate.get("intervals")
    tail = (
        _usable_interval(prior_intervals[-1])
        if resume_tail and not cleared_boundary and isinstance(prior_intervals, list)
        and prior_intervals else None
    )
    if tail is not None:
        # In an open projection the last entry is this very block. Replace
        # that tail, independent of the charger's aggregate timer or span.
        prior_intervals = prior_intervals[:-1]
        if live_wh is not None and isinstance(live_end, datetime):
            trim_wh = None  # The resumed tail uses the original live delta.
            ended_at = max(tail["ended_at"], live_end)
            if live_end < tail["ended_at"] and live_wh > 0 and live_span > 0:
                ended_at = tail["ended_at"] + timedelta(seconds=live_span)
            tail = {**tail, "ended_at": ended_at, "wh": tail["wh"] + live_wh}
            if resumed and resume_wh is not None:
                merged["wh"] = resume_wh + live_wh
        elif new_intervals:
            continued = new_intervals[0]
            tail = {
                "started_at": tail["started_at"],
                "ended_at": max(tail["ended_at"], continued["ended_at"]),
                "wh": tail["wh"] + continued["wh"],
            }
        new_intervals = [tail]
    elif new_intervals and isinstance(live_end, datetime) and prior_intervals:
        prior_ends = [
            entry["ended_at"] for raw in prior_intervals if (entry := _usable_interval(raw)) is not None
        ]
        first = new_intervals[0]
        if prior_ends and first["started_at"] < max(prior_ends):
            bound = max(prior_ends)
            end = live_end
            if end <= bound and live_span > 0:
                end = bound + timedelta(seconds=live_span)
            new_intervals = (
                [{**first, "started_at": bound, "ended_at": end}, *new_intervals[1:]]
                if end > bound else new_intervals[1:]
            )
    if checkpoint and not new_intervals:
        return None, False, 0.0  # No trustworthy live tail to identify on boot.
    intervals = _merge_intervals(
        prior_intervals,
        new_intervals,
        session_id=candidate.get("_id"),
        live_tail=checkpoint,
    )
    if intervals:
        merged["intervals"] = intervals
    else:
        # Never carry an empty list: a session with no measured interval stays
        # shaped like a legacy record and is priced by the fallback.
        merged.pop("intervals", None)
    if candidate.get("_id") is not None:
        merged["_id"] = candidate["_id"]
    return merged, seed_represented and not cleared_boundary, trim_wh or 0.0


def cleared_epoch_policy():
    """The owner's recorded decision for a cleared epoch (#245 PR-3): split.

    The merge can prove the counter was cleared (the block's first live reading
    is below the stored close) and that its energy is its whole raw close, but
    not whether the car stayed plugged in across the boundary: a firmware clear
    mid-plug-in and an unplug/replug during the bridge's downtime are the same
    stored evidence. The arbiter ranked a false merge the worse direction (a
    fused document takes the old id, start and span for what may be a genuine
    new plug-in), so the owner chose the split: two documents whose total is the
    already recorded previous figure plus the new epoch's whole close. That is
    exact for the two epochs it joins -- neither duplicates nor lowers the
    other -- but it does not include the energy drawn between the previous
    document's close and the clear, which no document can hold (the residual
    the merge documents). This one function is the decision; flip
    ``CLEARED_EPOCH_POLICY`` to "fuse" to change it, and
    ``SessionProvenanceTests`` pins the value so the change is deliberate.
    """
    return CLEARED_EPOCH_POLICY


def _cleared_boundary(previous_close, block_open, block_close):
    """True when the block's first positive live reading is below the close.

    The cleared-epoch direction test (#245 PR-3): within one counter epoch the
    charger's counter only rises, so a first reading under the previous
    document's close means the charger cleared the counter between the two
    observations. The reading must be the block's first *positive* fresh one
    (``_usable_opening``): a zero is ambiguous, because the firmware zeroes the
    counter on a single payload, so it may sit in front of a counter that never
    left its epoch. Deciding on it would split that recovered epoch against the
    stored close and duplicate the previous document's whole figure; a block
    that never shows a positive reading has no direction to read here and is
    left to the continuation rule or to the two-reading witness
    (``_live_clear_witnessed``), which decides the same boundary when it
    watched the counter below the close. Only usable
    figures can decide; an absent or corrupt close or reading is unknown, not a
    boundary. ``block_close`` is required because the epoch's energy is its raw
    close -- without it neither policy could write an exact figure, so the
    legacy path stays.
    """
    if previous_close is None or block_open is None or block_close is None:
        return False
    if block_open <= 0:
        # No positive opening was observed, so there is no direction to read.
        return False
    return block_open < previous_close - 1e-6


def _continuation_delta(previous_close, block_open, block_close):
    """Energy drawn since the previous document's close, or None (#245 PR-2).

    The direction test, not a magnitude band: within one counter epoch the
    charger's counter is monotone, so a block whose first live reading is at or
    above the previous document's stored close continues that epoch, and the
    energy drawn in between is exactly the raw difference. None is the legacy
    answer, for every case this unit must not decide: an absent or malformed
    close (a document written before the field, a corrupt value), a block
    without usable readings, a first reading *below* the close (the counter was
    cleared -- ``_cleared_boundary`` owns that decision and is checked first),
    and a negative difference (a corrupt field). Callers pass only usable
    figures, from ``_usable_reading``.
    """
    if previous_close is None or block_open is None or block_close is None:
        return None
    if block_open < previous_close - 1e-6:
        return None
    difference = block_close - previous_close
    return difference if difference >= 0 else None


def _seeded_close_unconfirmed(block_seed_wh, block_open_live):
    """True when the record's close came only from a boot seed (#245 PR-2).

    ``block_seed_wh`` is set when the seed reported state 3 with a usable
    reading, and ``block_open_live`` says whether the block's opening reading
    came from a usable live charging tick. Apart from a separately credited
    close, a block whose first live readings carried no usable
    ``session_energy`` keeps the seeded baseline as its opening (the tracker's
    ``interval_energy`` is still the seed and no live tick supplied it), and
    that provenance -- not the values matching -- is the replay case: the
    figure is the *persisted* baseline the process booted with, which no
    observation of this process confirmed. It can be older than the stored
    document's close, so the merge may not let it replace that close backwards.
    An opening a live tick reported is a live close even when it equals the
    seed.
    """
    if block_seed_wh is None:
        return False
    return not block_open_live


def _live_clear_witnessed(live_pair_wh, previous_close):
    """True when two consecutive live readings sat below the stored close.

    Within one counter epoch the charger's counter only rises, so two
    consecutive ``session_energy`` readings under the previous document's
    ``counter_close_wh`` are this tracker's own evidence that a new epoch
    began -- a boundary it watched, whether in a charging block or across an
    idle stretch. F2 must not fuse across it (#245 PR-2): when that epoch
    regrew past the close before the first charging reading, the direction test
    alone would count the new epoch's energy as the old one's continuation.
    The same evidence decides the boundary (#245 PR-3): ``_merge_session`` sets
    ``cleared_boundary`` on it where the direction test cannot see the clear,
    so the block takes the ``cleared_epoch_policy()`` document shape rather
    than the legacy ``max``.

    ``live_pair_wh`` is the higher figure of the lowest consecutive pair, so a
    run is broken by any reading at or above the close, and one anomalous tick
    is not a witness (#240's two-reading convention): firmware may zero
    ``session_energy`` on a single end-of-charge payload, and vetoing the
    continuation for that would let the legacy ``max`` re-instate a baseline
    the previous block had corrected. No usable evidence (no pair since the
    document was written, or no usable close) is not evidence of a boundary, so
    the direction test stands.
    """
    pair = _usable_reading(live_pair_wh)
    close = _usable_counter_close(previous_close)
    if pair is None or close is None:
        return False
    return pair < close - 1e-6


def _stale_seed_trim(seed_wh, first_step_wh, previous_close):
    """Energy a stale boot seed's first step already counted, or None.

    A boot seed measures its first step from the *persisted* baselines
    (``status/current``), which can predate the previous session document's
    close. The energy between the two was already written into that document,
    so the step contains it again, and the interval list must not build it into
    a second block. ``first_step_wh`` is the evidence that such a step was
    attributed (None otherwise), and ``seed_wh`` is the seeded reading -- None
    unless the seed reported state 3 with a usable reading, which also keeps a
    live-edge block from ever trimming. The caller subtracts at most the first
    interval's own energy. The arithmetic infers staleness from ``seed_wh <
    previous_close`` alone, so a *fresh* seed of a cleared epoch looks the same;
    when the continuation rule has misclassified that epoch (its own accepted
    limit) this removes genuinely measured energy as well.
    """
    if first_step_wh is None or previous_close is None:
        return None
    if not (_is_number(seed_wh) and math.isfinite(float(seed_wh))):
        return None
    stale = float(previous_close) - float(seed_wh)
    return stale if stale > 0 else None


def _trim_first_interval(intervals, trim_wh):
    """The new record's intervals with ``trim_wh`` taken off its first entry.

    Only the first entry can carry the seeded step, and it is copied rather
    than mutated (the record is the caller's). An entry that is entirely
    pre-close energy is dropped instead of written as zero or negative, and an
    unusable first entry is left for ``_merge_intervals`` to drop and log --
    there is no measured step there to trim.
    """
    trimmed = list(intervals or [])
    if not trimmed:
        return trimmed
    usable = _usable_interval(trimmed[0])
    if usable is None:
        return trimmed
    usable["wh"] = usable["wh"] - float(trim_wh)
    if usable["wh"] <= 0:
        return trimmed[1:]
    trimmed[0] = usable
    return trimmed


def _usable_interval(entry):
    """One stored interval as {started_at, ended_at, wh}, or None if unusable.

    A stored document carries no boottime sample (the shape has no room for
    one), so a reversed pair read back from Firestore cannot be re-anchored and
    is dropped — the bridge only derives a span from the live tracker, before
    the entry is written. Callers log the drop.
    """
    if not isinstance(entry, dict):
        return None
    started_at = entry.get("started_at")
    ended_at = entry.get("ended_at")
    wh = entry.get("wh")
    if not isinstance(started_at, datetime) or not isinstance(ended_at, datetime):
        return None
    if ended_at <= started_at:
        return None
    if not _is_number(wh) or wh <= 0:
        return None
    return {"started_at": started_at, "ended_at": ended_at, "wh": float(wh)}


def _merge_intervals(*groups, session_id=None, live_tail=False):
    """Concatenate interval lists oldest-first, capped at MAX_SESSION_INTERVALS.

    A merged record's aggregates cover the whole plug-in, so the interval list
    has to as well without growing without bound. Past the cap the oldest
    entries are folded into the oldest retained interval (its start becomes the
    earliest dropped start and its energy their sum): the list keeps the most
    recent MAX_SESSION_INTERVALS intervals in start order, no energy is lost,
    and only that folded head is pro-rated over the idle stretch it spans — the
    same approximation a legacy record gets. Entries that are not usable
    intervals (a hand-edited document, a half-written one) are dropped
    individually, so one corrupt entry cannot discard a session's good blocks;
    a fold and any dropped entries are logged, because both change what the
    session can be priced from.
    """
    entries = []
    unusable = 0
    for group in groups:
        if not isinstance(group, (list, tuple)):
            continue
        for entry in group:
            interval = _usable_interval(entry)
            if interval is None:
                unusable += 1
            else:
                entries.append(interval)
    label = session_id or "pending"
    if unusable:
        log(f"session {label}: {unusable} unusable interval(s) dropped")
    if not entries:
        return []
    # With the marker present the last item is structurally the live block,
    # even when a wall-clock step moved it before a preceding block.
    live = [entries.pop()] if live_tail else []
    entries.sort(key=lambda item: item["started_at"])
    entries.extend(live)
    if len(entries) <= MAX_SESSION_INTERVALS:
        return entries
    head = entries[: len(entries) - MAX_SESSION_INTERVALS + 1]
    tail = entries[len(entries) - MAX_SESSION_INTERVALS + 1 :]
    folded = {
        "started_at": head[0]["started_at"],
        "ended_at": head[-1]["ended_at"],
        "wh": sum(interval["wh"] for interval in head),
    }
    log(
        f"session {label}: {len(head)} oldest intervals folded into "
        f"{folded['started_at'].isoformat()}–{folded['ended_at'].isoformat()} "
        f"({folded['wh']:.0f} Wh); {len(tail)} kept"
    )
    return [folded] + tail
