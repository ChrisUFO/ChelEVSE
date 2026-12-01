"""The status tracker: status-derived state across ticks and restarts.

Extracted from ``bridge.py`` (behavior-preserving move): the charging-state
machine, session finalize/merge logic and interval attribution (issue #122's
stop stamp included), plus the module-level session-merge helpers the tracker
calls. History deltas flow to the accumulator; writes to the tracker's
dependencies.
"""

import math
import time
from datetime import datetime, timedelta

from firebase_admin import firestore

from env_config import MQTT_RECONCILE_SEC
from history_accumulator import HistoryAccumulator
from parsing import (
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


def _localnow():
    # seam: tests patch bridge._localnow (PLAN.md facade rule)
    import bridge  # lazy, call-time only

    return bridge._localnow()


# Retry a failed status/current seed at most this often while running.
SEED_RETRY_INTERVAL = 30
# Two session records whose intervals touch within this window are the same
# charger session (the firmware keeps cumulative counters while plugged in).
SESSION_MERGE_TOLERANCE = 120
# The reconciliation band the web layer prices an interval list by
# (``web/js/cost.js`` ``sessionIntervalsValid``: INTERVAL_ENERGY_FLOOR_WH,
# INTERVAL_ENERGY_SHARE) and the owner-run repair uses
# (``session_wh_repair.energy_tolerance``). The merge's coverage floor (#242)
# uses the same band so a raised figure reconciles by construction. Kept local:
# the runtime module must not import the CLI repair module.
INTERVAL_ENERGY_FLOOR_WH = 250.0
INTERVAL_ENERGY_SHARE = 0.02
# While plugged in, a cumulative continuation may span a long idle gap (nightly
# scheduled charging); beyond this the previous record is too old to assume the
# same plug-in event and is left as its own session.
SESSION_MERGE_MAX_GAP = 48 * 3600
# The counter step across a block boundary that still reads as one continuous
# counter: the energy the charger could deliver in one observation window, two
# reconcile cadences wide (~883 Wh at 25 kW and a 60 s cadence), so a boundary
# the bridge saw within one cadence on either side of it fits (#229, Half B).
# The two cadences are the *default* one, deliberately not the configured
# MQTT_RECONCILE_SEC: this is a constant bound, not a reading of the live
# observation gap, which is the charger's own MQTT publish stream in MQTT mode
# and the status poll interval (STATUS_INTERVAL) in HTTP mode. So a reconcile
# cadence wider than the default only raises the MQTT stream's upper bound, and
# a restarted-timer block whose creep outgrows this window is then split; a
# narrower one leaves the bound unchanged. Derive this from the configured
# cadence if that ever needs matching.
# The real carried cases creep 0.05-2.1 Wh across the boundary, and a replug
# the bridge missed moves the counter far more than a window can deliver.
BOUNDARY_STEP_WINDOW_S = 2 * MQTT_RECONCILE_SEC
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
        self.history_seen_at = None
        self.state = None
        self.charger_online = None
        self.session_energy = None
        self.elapsed = None
        self.previous_state = None
        self.has_state = False
        self.last_charging_energy = None
        self.last_charging_elapsed = None
        self.seeded = False
        self.seed_retry_at = 0.0
        # The seed that established the state machine read a *charging* state,
        # so the baseline ``interval_energy`` predates the tracker. The first
        # step after the boot is measured against it with no gap (see
        # ``_track_interval``); ``block_seeded_first_step`` records when such a
        # step opened the block being written, because it may carry energy the
        # record written before this boot already holds -- a pause's write can
        # have failed, leaving a stale charging snapshot (#242 follow-up).
        self.seeded_charging = False
        self.block_seeded_first_step = False
        self.pending_session = None
        self._history_paused_logged = False
        # Charging intervals: the open one while state 3 and the session_energy
        # baseline the next tick's grown-by delta is measured from.
        self.open_interval = None
        self.interval_energy = None
        self.interval_seen_at = None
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
        # This plug-in's counter was carried across an observed replug: it
        # still holds the previous session's energy, so the plug-in's ``wh``
        # is its own per-tick growth and never the charger's cumulative.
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

    def seed(self):
        """Seed state from status/current; return True when the read worked.

        A failure leaves ``seeded`` false so later ticks retry: until the
        stored total_energy is known, history cannot attribute downtime energy.
        """
        try:
            data = (
                self.db.collection("status").document("current").get().to_dict() or {}
            )
        except Exception as exc:
            log(f"status seed failed ({exc.__class__.__name__}: {exc})")
            return False
        if not isinstance(data, dict):
            data = {}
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
        if not self.has_state:
            # Only the first successful seed establishes the state machine. A
            # retry after live ticks must restore the stored baseline without
            # rewinding previous_state and inventing a transition.
            self.state = state
            self.charger_online = data.get("charger_online")
            self.previous_state = state
            self.has_state = _is_number(state)
            self.session_energy = data.get("session_energy")
            self.elapsed = data.get("elapsed")
            if state == 3:
                self.seeded_charging = True
                if _is_number(self.session_energy) and self.session_energy > 0:
                    self.last_charging_energy = self.session_energy
                if _is_number(self.elapsed) and self.elapsed >= 0:
                    self.last_charging_elapsed = self.elapsed
                # A restart mid-charge must not fold the whole session's energy
                # into the interval it opens on the first tick: the stored
                # session_energy is the baseline that tick's delta grows from.
                if _is_number(self.session_energy) and self.session_energy >= 0:
                    self.interval_energy = self.session_energy
        self.seeded = True
        self._history_paused_logged = False
        log(f"status seeded: state={state} total_energy={self.total_energy}")
        return True

    def maybe_seed(self):
        """Retry a failed seed on later ticks, at most once per interval."""
        if self.seeded:
            return
        now = time.monotonic()
        if now < self.seed_retry_at:
            return
        self.seed_retry_at = now + SEED_RETRY_INTERVAL
        self.seed()

    def observe(self, data):
        """Track charging state from a successful tick; finalize ended sessions."""
        # Half B of #229: the plug-in a close tick ends was the tracker's own
        # if it was live when the tick arrived -- ``_track_interval`` clears
        # the flag below, before the finalize that needs it.
        self.plug_in_live_before = self.plug_in_live
        self._flush_pending_session()
        state = data.get("state")
        previous_energy = self.interval_energy
        # Seconds between the two charging readings a step is measured across.
        # A monotonic timebase, so a wall-clock jump cannot inflate the
        # allowance; boottime on Linux, so a suspend mid-charge is included and
        # the gap stays the elapsed time rather than the awake time. It spans an
        # outage on purpose, because the energy drawn during one legitimately
        # lands in the recovering tick.
        now = _interval_clock()
        gap = None if self.interval_seen_at is None else now - self.interval_seen_at
        if state == 3:
            energy = data.get("session_energy")
            if _is_number(energy) and energy >= 0:
                self.last_charging_energy = energy
                self.interval_energy = energy
            elapsed = data.get("elapsed")
            if _is_number(elapsed) and elapsed >= 0:
                self.last_charging_elapsed = elapsed
            self.interval_seen_at = now
        self._track_interval(state == 3, previous_energy, gap, _vehicle_connected(data))
        if self.has_state and self.previous_state == 3 and state != 3:
            # A seeded state lets the first tick after a restart close a
            # session that ended while the bridge was down; with no seed the
            # first tick only establishes state.
            self._finalize_session(data)
            # The session edge is a history flush point (issue #94): the
            # energy observed during the session lands before the tracker
            # goes quiet. An empty accumulator is a no-op, so an interval
            # flush that just fired cannot double it.
            self.history.flush("session close")
            self._note_stop_stamp(data)
        # A session reset while charging had already stopped (the vehicle
        # disconnected after a plugged-in-complete stretch): the counters
        # zeroed, so the plug-in is over and its stop stamp is void. The
        # same energy gate the web's hold uses, so the field is meaningful
        # exactly while a later snapshot could still adopt it. A stop tick
        # that disconnects outright is covered by _note_stop_stamp above.
        new_energy = data.get("session_energy")
        if (
            state != 3
            and _is_number(self.session_energy)
            and self.session_energy > 0
            and not (_is_number(new_energy) and new_energy > 0)
        ):
            self.charging_stopped_at = None
        self.previous_state = state
        self.has_state = True
        self.state = state
        self.session_energy = data.get("session_energy")
        self.elapsed = data.get("elapsed")

    def _track_interval(self, charging, previous_energy, gap, connected):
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
        ``gap`` seconds (``MAX_INTERVAL_POWER_W`` plus a small floor), so an
        outage's legitimate energy is kept while a corrupt jump is not. A step
        with no measurable gap — the first reading after a seed, where the
        baseline predates the tracker — is attributed, because it is real
        counter growth and there is nothing to judge it against. A non-positive
        step is never negative energy: it is dropped and the tick's reading
        becomes the next baseline. Inside an open interval a negative step is a
        mid-session counter reset (a firmware restart) and is logged with its
        size and gap; the first reading of a fresh interval is only a baseline —
        a new plug-in legitimately starts its counter at zero — so it stays
        silent and the opening is logged instead. Every dropped step is logged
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
        never spans two plug-ins (#195, #229). A plug-in that opens on a
        counter the charger carried across the disconnect is then carried
        itself: ``session_wh_carried`` says its ``wh`` is its own growth (the
        carried fact is the previous tick's raw reading — 0 means the charger
        cleared its counter while the vehicle was away, a figure means it did
        not — and a boundary step the allowance drops withdraws it), and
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
            self.vehicle_absent_ticks = (
                0 if connected else self.vehicle_absent_ticks + 1
            )
            if self.vehicle_absent_ticks >= VEHICLE_GONE_TICKS:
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
            return 0.0
        # Charging means the car is plugged in: a charging tick breaks any run
        # of absent readings, so the debounce never carries one across a block.
        self.vehicle_absent_ticks = 0
        # This tick continues the plug-in the accumulation is summing when no
        # disconnect has been observed since its first charging tick; a boot
        # or a replug starts one here.
        same_plug_in = self.plug_in_live
        current = self.interval_energy
        if not same_plug_in:
            self.plug_in_live = True
            self.plug_in_started_at = _utcnow()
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
            self.session_wh_reset_seen = False
            # The baseline the carried test reads: the previous tick's *raw*
            # reading, whatever state it reported, falling back to the last
            # charging reading only when that tick had no reading at all. The
            # raw one is what tells a cleared counter from a carried one: the
            # charger that cleared it while the vehicle was away reports 0 on
            # the unplug ticks, and one that did not keeps the figure -- the
            # last *charging* reading cannot see that difference, because it
            # predates the unplug (#229).
            baseline = (
                self.session_energy
                if _is_number(self.session_energy)
                else previous_energy
            )
            # The counter was carried across an observed replug (#229): the
            # firmware does not always clear session_energy at unplug, so this
            # plug-in's first reading can still hold the previous session's
            # energy. Its figure is then its own growth, never the charger's
            # cumulative.
            #
            # A baseline of zero (or none) carries nothing -- a cleared counter
            # is a fresh start, and comparing against 0 would be vacuous and
            # would hide a first reading no tick ever stepped from, the one
            # figure the cumulative exists to carry. The first reading must
            # also be at or above that baseline: a counter that dropped is not
            # the previous one. No step allowance is applied here: a boundary
            # step the step rule later drops as undeliverable clears the
            # carried reading instead (below), so a jump too large to be this
            # plug-in's own growth never leaves it vouched either.
            self.session_wh_carried = bool(
                self.plug_in_opened_after_disconnect
                and _is_number(current)
                and float(current) > 0
                and _is_number(baseline)
                and float(baseline) > 0
                and float(current) >= float(baseline)
            )
            if self.session_wh_carried:
                log(
                    f"session opened on a carried counter: "
                    f"{float(current):.0f} Wh at or above the previous "
                    f"session's {float(baseline):.0f} Wh after an observed "
                    f"disconnect; this plug-in records only its own growth"
                )
        step = None
        delta = 0.0
        if _is_number(current) and _is_number(previous_energy):
            step = float(current) - float(previous_energy)
            if step <= 0:
                # A reset is a counter that went backwards *inside* an interval.
                # A first reading has no interval open yet and no earlier
                # baseline it could contradict: a new plug-in's cleared counter
                # is a fresh start, not an incident worth chasing in the journal.
                if step < 0 and self.open_interval is not None:
                    # Mid-interval, the dropped step is a counter reset: the
                    # epochs after it still belong to this plug-in, so the
                    # accumulated total keeps what came before and the
                    # charger's cumulative is from here on only the last
                    # epoch's (#195).
                    self.session_wh_reset_seen = True
                    log(
                        f"interval step skipped: counter reset inside the open "
                        f"interval ({step:.0f} Wh, {_gap_seconds(gap)}); "
                        f"rebaselining"
                    )
                elif step < 0 and same_plug_in:
                    # Between blocks with the plug-in still connected, the
                    # same drop is a reset the plug-in survived, not a new
                    # plug-in: the total keeps the pre-reset epochs, the
                    # charger's cumulative restarts, and the record will span
                    # back to the plug-in's observed start so it merges with
                    # the pre-reset block's record (#212).
                    self.session_wh_reset_seen = True
                    self.session_wh_spanned_reset = True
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
                    if not same_plug_in:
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
                    and _is_number(step)
                    and step <= _interval_step_allowance(BOUNDARY_STEP_WINDOW_S)
                )
            )
            # A block that opens on the first charging tick since boot measured
            # this tick against the persisted baseline with no gap (the delta
            # rule above). When that baseline was a persisted *charging*
            # reading, the step is real counter growth but may also be energy
            # the record written before this boot already holds: the bridge
            # cannot tell a fresh snapshot from one whose pause write failed.
            # The merge's coverage floor must not count it as newly measured
            # energy (#242 follow-up).
            self.block_seeded_first_step = bool(
                self.seeded_charging and not _is_number(gap) and delta > 0
            )
            # The wall clock anchors the stored bounds; the boottime stamp is the
            # same instant on the clock a wall-clock step cannot move, so an
            # interval whose endpoints a step inverts still has a measured span.
            self.open_interval = {
                "started_at": _utcnow(),
                "started_boot": _interval_clock(),
                "wh": 0.0,
            }
            baseline = f"{float(current):.0f} Wh" if _is_number(current) else "unknown"
            log(f"interval opened: baseline {baseline}")
            # A new charging block voids the previous block's stop stamp: the
            # web re-anchors on this block's own writes, and the next stop
            # restamps. Cleared here rather than on the state edge so the
            # restart-mid-charge case (no state change, but no open interval
            # either) clears too.
            self.charging_stopped_at = None
        self.open_interval["wh"] += delta
        # The plug-in total takes the same allowed step the interval does, so
        # a finalized `wh` and the interval list share one observation basis
        # (#195).
        self.session_wh += delta
        return delta

    def _note_stop_stamp(self, data):
        """Record ``charging_stopped_at`` on the charging-state stop edge.

        The edge the session machinery already sees (``_finalize_session``
        runs beside this): charging ended, and ``vehicle`` says whether the
        plug-in continues. Still connected -- the plugged-in-complete end
        state the web's frozen anchor covers -- stamps the stop instant and
        asks the sink for one prompt write; disconnected is the session's
        own end, when the counters zero and there is nothing to anchor (the
        web hides the figure on reset regardless), so any earlier stamp from
        the same plug-in is cleared instead. The stamp is the observation
        time of the first not-charging tick, the same convention a closed
        interval's ``ended_at`` uses.
        """
        if _vehicle_connected(data):
            self.charging_stopped_at = _utcnow()
            self.stamp_write_pending = True
            self.stamp_adopted = True
        else:
            self.charging_stopped_at = None

    def _close_interval(self):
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
        self.open_interval = None
        if interval is None:
            return []
        wh = interval.get("wh")
        started_at = interval.get("started_at")
        if not (_is_number(wh) and wh > 0):
            return []
        ended_at = _utcnow()
        if not isinstance(started_at, datetime):
            return []
        closed_boot = _interval_clock()
        if ended_at <= started_at:
            started_boot = interval.get("started_boot")
            span = None
            if _is_number(started_boot) and _is_number(closed_boot):
                span = float(closed_boot) - float(started_boot)
            if span is None or span <= 0:
                log(
                    f"interval dropped: wall clock stepped backwards and no "
                    f"measured span ({float(wh):.0f} Wh)"
                )
                return []
            step = (started_at - ended_at).total_seconds()
            ended_at = started_at + timedelta(seconds=span)
            log(
                f"interval span derived: wall clock moved back {step:g}s; "
                f"{span:g}s measured on CLOCK_BOOTTIME ({float(wh):.0f} Wh)"
            )
        return [{"started_at": started_at, "ended_at": ended_at, "wh": float(wh)}]

    def _latest_session(self):
        """Most recent session record (a pending write wins), or None."""
        if self.pending_session is not None:
            return self.pending_session
        try:
            docs = list(
                self.db.collection("sessions")
                .order_by("ended_at", direction=firestore.Query.DESCENDING)
                .limit(1)
                .stream()
            )
        except Exception as exc:
            log(f"session lookup failed ({exc.__class__.__name__}: {exc})")
            return None
        if not docs:
            return None
        try:
            data = docs[0].to_dict() or {}
        except Exception as exc:
            log(f"session lookup failed ({exc.__class__.__name__}: {exc})")
            return None
        if not isinstance(data, dict):
            return None
        data["_id"] = docs[0].id
        return data

    def _finalize_session(self, data):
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
        aggregates keep their meaning exactly: ``wh`` is the charger's
        cumulative session_energy — unless a counter reset was observed while
        the plug-in persisted, inside an open interval (#195) or between
        blocks (#212), or the plug-in opened on a counter the charger carried
        across an observed replug (#229), when that cumulative covers more than
        this plug-in and ``wh`` becomes the tracker's per-tick accumulation,
        the same deltas the interval list holds — ``elapsed`` its own timer,
        and ``started_at``/``ended_at`` the plug-in span — so an older reader,
        or a session with no interval (a restart that never saw growth), still
        works. A between-blocks reset also restarts the charger's timer, so a
        spanned record adopts the plug-in's observed first charging tick as its
        earliest start: it then covers (and merges with) the pre-reset block's
        own record instead of pricing the same energy twice.
        """
        intervals = self._close_interval()
        # Read-and-clear: the flag belongs to the block this finalize writes.
        seeded_first_step = self.block_seeded_first_step
        self.block_seeded_first_step = False
        energy = self.last_charging_energy
        if not (_is_number(energy) and energy > 0):
            # Firmware may zero session_energy on the end tick; use it if the
            # last charging tick had nothing useful (or was before a restart).
            tick_energy = data.get("session_energy")
            energy = (
                tick_energy if _is_number(tick_energy) and tick_energy > 0 else None
            )
        # A reset seen while the plug-in persisted — inside an open interval
        # (#195) or between blocks (#212) — makes the charger's cumulative the
        # last epoch's alone (the record that read 15.96 kWh beside intervals
        # summing 48); a plug-in opened on a carried counter (#229) holds the
        # previous session's energy in it outright. In both cases the
        # accumulated per-tick total is this plug-in's observed energy. With
        # neither, the charger's own cumulative is written exactly as before.
        accumulated = (
            self.session_wh
            if (self.session_wh_reset_seen or self.session_wh_carried)
            else None
        )
        if not (_is_number(accumulated) and accumulated > 0):
            accumulated = None
        if self.session_wh_carried and accumulated is None:
            # A carried plug-in nothing was ever observed growing in: the
            # counters still hold the previous session's energy, so there is
            # no figure this record could own. Writing the cumulative would
            # be a phantom carrying it into a second document.
            self.last_charging_energy = None
            self.last_charging_elapsed = None
            return
        if energy is None and accumulated is None:
            self.last_charging_energy = None
            self.last_charging_elapsed = None
            return
        elapsed = self.last_charging_elapsed
        if not (_is_number(elapsed) and elapsed > 0):
            tick_elapsed = data.get("elapsed")
            if _is_number(tick_elapsed) and tick_elapsed > 0:
                elapsed = tick_elapsed
            elif not (_is_number(elapsed) and elapsed >= 0):
                elapsed = 0
        ended_at = _utcnow()
        started_at = ended_at - timedelta(seconds=elapsed)
        if self.session_wh_spanned_reset:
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
            "wh": float(accumulated if accumulated is not None else energy),
            "elapsed": int(elapsed),
        }
        if intervals:
            record["intervals"] = intervals
        try:
            merged = _merge_session(
                self._latest_session(),
                record,
                _vehicle_connected(data),
                plug_in_live=self.plug_in_live_before,
                block_carried=self.block_carried,
                plug_in_started_at=self.plug_in_started_at,
                opened_after_disconnect=self.plug_in_opened_after_disconnect,
                block_seeded_first_step=seeded_first_step,
            )
        except (TypeError, ValueError) as exc:
            # A corrupt previous record must not cost us the current session.
            log(f"session merge skipped ({exc.__class__.__name__}: {exc})")
            merged = dict(record)
        session_id = merged.pop("_id", None)
        if session_id is None:
            session_id = str(int(merged["started_at"].timestamp()))
        self.last_charging_energy = None
        self.last_charging_elapsed = None
        self._write_session(session_id, merged)

    def _write_session(self, session_id, record):
        """Upsert one session; on failure keep it for the next tick."""
        payload = {key: value for key, value in record.items() if key != "_id"}
        try:
            self.db.collection("sessions").document(session_id).set(payload)
        except Exception as exc:
            self.counter.note_failure(exc)
            self.pending_session = {**payload, "_id": session_id}
            log(f"session write failed ({exc.__class__.__name__}: {exc}); will retry")
        else:
            self.counter.record("session")
            self.pending_session = None
            log(f"session recorded: {session_id} ({payload['wh']:g} Wh)")

    def _flush_pending_session(self):
        """Retry a session write that failed on an earlier tick."""
        if self.pending_session is None:
            return
        record = self.pending_session
        self._write_session(record.get("_id"), record)

    def drain_session(self):
        """Give a still-pending session record one final, bounded attempt.

        The per-tick retry keeps a failed finalize alive only while the
        loops run; the shutdown path in ``run`` calls this beside the
        history drain (#94's exit honesty, applied to sessions), so a stop
        or restart — a deploy's ``systemctl restart`` above all — cannot
        drop the one record whose write failed in its final window. One
        attempt, not a loop: a failure is logged by the write itself and
        the record is lost with the process, exactly the bounded loss the
        history drain keeps.
        """
        self._flush_pending_session()

    def record_history(self, total):
        """Accumulate the total_energy delta into the history accumulator.

        One flush later moves both counters -- the daily ``kwh`` total and
        the ``hours.<HH>`` bucket for the hour each delta was observed in --
        as a single masked-merge write per day document (issue #94). The
        baseline advances on observation; the accumulator holds the energy
        until a write lands, so a failed flush retries the same deltas
        instead of losing them.

        Like ``_track_interval``, an upward step must fit within
        ``_interval_step_allowance(gap)`` over the elapsed monotonic gap
        since the last observation (``history_seen_at``) so a corrupt meter
        jump cannot pollute daily history, while a transient ``0`` reading
        when ``total_energy > 0`` is ignored without wiping the baseline.
        """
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
        now = _interval_clock()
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
        if delta < 0:
            log("total_energy reset; rebaselining history")
            self.total_energy = total
            self.history_seen_at = now
            return
        if delta == 0:
            self.total_energy = total
            self.history_seen_at = now
            return
        allowed_wh = _interval_step_allowance(gap) if _is_number(gap) else None
        delta_wh = delta * 1000.0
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
        self.history.observe(delta, _localnow())

    def consider_history_flush(self):
        """Flush pending history when the charging interval elapsed (issue #94).

        The other flush points call ``history.flush`` directly: the hour
        rollover inside the accumulator, the session close in ``observe``,
        and the shutdown drain in ``run``.
        """
        self.history.consider(self.state == 3)


def _vehicle_connected(data):
    """True when the charger reports a plugged-in vehicle (counters persist)."""
    vehicle = data.get("vehicle")
    return _is_number(vehicle) and vehicle != 0


def _merge_session(
    candidate,
    record,
    vehicle_connected,
    *,
    plug_in_live=False,
    block_carried=False,
    plug_in_started_at=None,
    opened_after_disconnect=False,
    block_seeded_first_step=False,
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
    into the block at no more than one observation window's growth -- so
    ``max`` is safe without the timer comparison. A boot is never vouched,
    structurally: the tracker only sets ``block_carried`` on a block of a
    plug-in it watched continue, and a boot's plug-in began before it could
    observe it.

    The counters the continuation test compares are not always like for like:
    the coverage floor may have raised the previous document's ``wh`` to its
    merged interval sum across a cleared-counter epoch (#242), so that
    aggregate can sit above the raw reading its charger last reported. On a
    later block whose earlier list is energy-complete, whose own block measured
    something, and whose merged intervals are disjoint before any cap fold, the
    raw counter only has to reach the energy the earlier document's last block
    measured -- the figure its own counter had reached at that block's close --
    and ``max`` stays the merge's lower bound; the floor re-adds the measured
    increments. A block of a plug-in the tracker watched continue is vouched
    for that comparison; a block the bridge booted into is not, because its
    plug-in began while the bridge was down, so it also has to corroborate the
    reading: the energy its own intervals measured must be the counter's growth
    past that last block's close, not the whole cumulative of a counter that
    regrew from below (``_record_measures_the_increment``). A cleared counter
    with a real gap therefore still splits. ``block_seeded_first_step`` says
    this record's first step was measured against a persisted charging
    baseline with no gap, so it may carry energy the earlier document already
    holds; the floor stays on ``max`` then, because nothing the merge can see
    proves a new epoch.
    """
    if not candidate:
        return dict(record)
    try:
        existing_start = candidate["started_at"]
        existing_end = candidate["ended_at"]
        existing_wh = float(candidate["wh"])
        existing_elapsed = float(candidate.get("elapsed") or 0)
    except (KeyError, TypeError, ValueError):
        return dict(record)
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
        return dict(record)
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
    # Merge the interval evidence once, normalized but *not* capped: the
    # coverage floor's disjointness test has to see the whole list, because a
    # cap fold can hide an overlap inside its head (#242 follow-up).
    entries, unusable = _normalized_intervals(
        candidate.get("intervals"), record.get("intervals")
    )
    gap = (record["started_at"] - existing_end).total_seconds()
    counter_continues = record["wh"] >= existing_wh
    if not counter_continues:
        last_block_wh = _last_interval_wh(candidate.get("intervals"))
        # ``existing_wh`` is not always the charger's raw reading: the coverage
        # floor may have raised it to the merged interval sum across a
        # cleared-counter epoch (#242), so a later raw counter can sit below it
        # while still continuing the same charger epoch. Compare like for like
        # instead, from the *pre-raise* base: the raw counter must at least
        # reach the energy the earlier document's last block measured -- a
        # necessary condition for it to have continued from that block's close.
        # A vouched block has that structurally (the tracker watched its
        # plug-in, so the counters are the same epoch by construction); a block
        # the bridge booted into does not, because its plug-in began while the
        # bridge was down, so it needs the measurement: its own intervals must
        # account for the counter's growth past that reading
        # (``_record_measures_the_increment``). The rest of the evidence
        # decides that it is a continuation and not a fold: the earlier list is
        # energy-complete for its own ``wh``, the later block measured
        # something, and the two are disjoint before any cap fold. ``max``
        # stays the merge's lower bound and the floor re-adds the measured
        # increments, so the corrected total is never lowered.
        counter_continues = bool(
            last_block_wh is not None
            and record["wh"] >= last_block_wh
            and (vouched or _record_measures_the_increment(record, last_block_wh))
            and _intervals_reconcile(candidate.get("intervals"), existing_wh)
            and _has_usable_interval(record.get("intervals"))
            and _intervals_disjoint(entries)
        )
    cumulative = (
        gap <= SESSION_MERGE_MAX_GAP
        and counter_continues
        and (vouched or (vehicle_connected and record["elapsed"] >= existing_elapsed))
    )
    if not (overlaps or close_start or cumulative):
        return dict(record)
    merged = dict(record)
    merged["started_at"] = min(existing_start, record["started_at"])
    merged["ended_at"] = max(existing_end, record["ended_at"])
    # max, not sum: wh on either side already covers the whole plug-in -- the
    # charger's cumulative when no reset was seen, or the per-tick
    # accumulation across the counter's epochs once one was (#195) or the
    # plug-in opened on a carried counter (#229) -- so the later record
    # contains the earlier's energy and summing would double-count. That
    # assumption fails for one shape (#242): a later block opened on a
    # *cleared* counter, whose cumulative is that block's own epoch alone.
    # ``_raise_wh_to_interval_coverage`` raises the figure to the merged
    # interval sum there (never lowers it), gated on the earlier document's
    # own list reconciling with its ``wh``.
    merged["wh"] = max(existing_wh, record["wh"])
    merged["elapsed"] = int(max(existing_elapsed, record["elapsed"]))
    if unusable:
        log(
            f"session {candidate.get('_id') or 'pending'}: "
            f"{unusable} unusable interval(s) dropped"
        )
    intervals = _fold_intervals(entries, session_id=candidate.get("_id"))
    if intervals:
        merged["intervals"] = intervals
        _raise_wh_to_interval_coverage(
            merged,
            candidate.get("intervals"),
            record.get("intervals"),
            existing_wh,
            candidate.get("_id"),
            unfurled=entries,
            record_first_step_seeded=block_seeded_first_step,
        )
    else:
        # Never carry an empty list: a session with no measured interval stays
        # shaped like a legacy record and is priced by the fallback.
        merged.pop("intervals", None)
    if candidate.get("_id") is not None:
        merged["_id"] = candidate["_id"]
    return merged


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


def _has_usable_interval(intervals):
    """True when a list contributes at least one usable interval."""
    return isinstance(intervals, (list, tuple)) and any(
        _usable_interval(entry) is not None for entry in intervals
    )


def _last_interval_wh(intervals):
    """The energy the latest usable stored interval measured, or None.

    A block's close leaves one interval whose ``wh`` is the charger counter's
    growth across that block. For a block that opened on a cleared counter the
    counter's own value at that close is exactly this figure, so it is the
    like-for-like raw reading a later block's cumulative must reach to have
    continued the same epoch (#242).
    """
    latest = None
    if not isinstance(intervals, (list, tuple)):
        return None
    for entry in intervals:
        interval = _usable_interval(entry)
        if interval is not None and (
            latest is None or interval["started_at"] > latest["started_at"]
        ):
            latest = interval
    return None if latest is None else latest["wh"]


def _interval_wh_sum(intervals):
    """The energy a list's usable intervals measured, or None when it has none."""
    if not _has_usable_interval(intervals):
        return None
    return sum(
        interval["wh"]
        for interval in (_usable_interval(entry) for entry in intervals)
        if interval is not None
    )


def _record_measures_the_increment(record, last_block_wh):
    """True when ``record``'s own intervals measured its counter's increment.

    A later block whose cumulative sits between the earlier document's last
    measured block (``last_block_wh``) and that document's total has two
    possible shapes, and the counters alone cannot tell them apart (#242): it
    continued the charger epoch that block closed on, or it opened a fresh
    counter that regrew from below to here. A continuation's own intervals
    measure exactly the growth past ``last_block_wh`` -- ``record["wh"]`` minus
    ``last_block_wh``, less any idle creep the interval list cannot see --
    while a regrown counter measures its whole cumulative from its own zero, so
    its list sums to ``record["wh"]`` instead. The band is the web layer's
    reconciliation tolerance, wide enough for a real pause's creep and far
    narrower than the earlier epoch a regrown counter would re-count, so the
    ambiguous shape fails closed to a split.
    """
    if record["wh"] < last_block_wh:
        return False
    growth = _interval_wh_sum(record.get("intervals"))
    if growth is None:
        return False
    increment = record["wh"] - last_block_wh
    return abs(growth - increment) <= max(
        INTERVAL_ENERGY_FLOOR_WH, INTERVAL_ENERGY_SHARE * increment
    )


def _normalized_intervals(*groups):
    """Usable intervals from the given lists, oldest first, and the drop count.

    Entries that are not usable intervals (a hand-edited document, a
    half-written one) are dropped individually, so one corrupt entry cannot
    discard a session's good blocks. This normalizes without capping: the merge
    needs the whole list for its floor-evidence checks, and it logs the drop
    itself once it decides to merge.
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
    entries.sort(key=lambda item: item["started_at"])
    return entries, unusable


def _fold_intervals(entries, session_id=None):
    """Cap an oldest-first list at MAX_SESSION_INTERVALS by folding its head.

    Past the cap the oldest entries are folded into the oldest retained
    interval (its start becomes the earliest dropped start and its energy their
    sum): the list keeps the most recent MAX_SESSION_INTERVALS intervals in
    start order, no energy is lost, and only that folded head is pro-rated over
    the idle stretch it spans — the same approximation a legacy record gets. A
    fold is logged, because it changes what the session can be priced from.
    """
    if len(entries) <= MAX_SESSION_INTERVALS:
        return list(entries)
    head = entries[: len(entries) - MAX_SESSION_INTERVALS + 1]
    tail = entries[len(entries) - MAX_SESSION_INTERVALS + 1 :]
    folded = {
        "started_at": head[0]["started_at"],
        "ended_at": head[-1]["ended_at"],
        "wh": sum(interval["wh"] for interval in head),
    }
    log(
        f"session {session_id or 'pending'}: {len(head)} oldest intervals "
        f"folded into {folded['started_at'].isoformat()}–"
        f"{folded['ended_at'].isoformat()} ({folded['wh']:.0f} Wh); "
        f"{len(tail)} kept"
    )
    return [folded] + tail


def _merge_intervals(*groups, session_id=None):
    """Concatenate interval lists oldest-first, capped at MAX_SESSION_INTERVALS.

    A merged record's aggregates cover the whole plug-in, so the interval list
    has to as well without growing without bound. ``_normalized_intervals``
    drops unusable entries and orders what is left; ``_fold_intervals`` keeps
    the most recent MAX_SESSION_INTERVALS of them without losing the folded
    energy. A fold and any dropped entries are logged, because both change what
    the session can be priced from.
    """
    entries, unusable = _normalized_intervals(*groups)
    if unusable:
        log(
            f"session {session_id or 'pending'}: "
            f"{unusable} unusable interval(s) dropped"
        )
    return _fold_intervals(entries, session_id=session_id)


def _intervals_reconcile(intervals, wh):
    """True when a stored list is energy-complete for its own recorded ``wh``.

    Every entry must be usable (one corrupt entry fails closed) and the list's
    sum must sit inside the web layer's reconciliation band
    (``max(250 Wh, 2%)``, ``web/js/cost.js`` ``sessionIntervalsValid`` and
    ``session_wh_repair.energy_tolerance``). That is the evidence a merge's
    coverage floor leans on: a list this complete is the per-tick measurement
    of the document's own energy.
    """
    if not _is_number(wh) or wh <= 0:
        return False
    if not isinstance(intervals, (list, tuple)) or not intervals:
        return False
    total = 0.0
    for entry in intervals:
        interval = _usable_interval(entry)
        if interval is None:
            return False
        total += interval["wh"]
    return abs(total - float(wh)) <= max(
        INTERVAL_ENERGY_FLOOR_WH, INTERVAL_ENERGY_SHARE * float(wh)
    )


def _intervals_disjoint(intervals):
    """True when a list is start-ordered and no pair overlaps beyond tolerance.

    A merged list whose blocks overlap is not evidence of a continuous
    measurement — an over-counting candidate or a hand-edited document — so the
    coverage floor fails closed on it. The merge's own tolerance decides what
    "overlap" means, the same 120 s two touching intervals are merged by.
    """
    if not isinstance(intervals, (list, tuple)) or not intervals:
        return False
    tolerance = timedelta(seconds=SESSION_MERGE_TOLERANCE)
    previous = None
    for entry in intervals:
        interval = _usable_interval(entry)
        if interval is None:
            return False
        if previous is not None:
            if interval["started_at"] < previous["started_at"]:
                return False
            if interval["started_at"] < previous["ended_at"] - tolerance:
                return False
        previous = interval
    return True


def _raise_wh_to_interval_coverage(
    merged,
    candidate_intervals,
    record_intervals,
    existing_wh,
    session_id=None,
    *,
    unfurled,
    record_first_step_seeded=False,
):
    """Lift a merged ``wh`` to the merged interval sum when the evidence holds.

    The merge's ``max`` assumes the later figure already contains the earlier
    block's energy. A later block opened on a *cleared* counter breaks that:
    its cumulative is that block's own epoch, so ``max`` keeps the later epoch
    and drops the earlier one (#242). The interval list is the tracker's
    per-tick measurement of both epochs, so the floor raises the figure to the
    merged list's sum — but only while the **earlier document's** own list is
    energy-complete for its own ``wh`` (the shape ``max`` is unsafe on), the
    **later record contributes at least one usable interval** (otherwise the
    merged list is the earlier document's alone and the sum is not this
    record's energy), and the merged intervals are usable and pairwise
    non-overlapping. ``unfurled`` is that merged list before the cap folded its
    oldest entries, and is required: folding sums energy into one head span, so
    an overlap inside the folded head is invisible afterwards and the folded
    list is not sound evidence on its own. ``record_first_step_seeded`` marks a
    later block whose first step
    was measured against a persisted charging baseline with no gap; that step
    may be energy the earlier document already holds, and nothing in the merge
    proves a new epoch, so the floor keeps ``max``. Anything else — a carried
    cumulative (short list), a legacy overshoot, an unmeasured record, a
    corrupt entry — keeps today's ``max``. It never lowers a figure, and one
    journal line records a raise so a changed figure is diagnosable.
    """
    if record_first_step_seeded:
        return
    if not _intervals_reconcile(candidate_intervals, existing_wh):
        return
    if not _has_usable_interval(record_intervals):
        return
    intervals = merged.get("intervals")
    if not isinstance(intervals, (list, tuple)) or not intervals:
        return
    if not _intervals_disjoint(unfurled):
        return
    interval_sum = sum(entry["wh"] for entry in intervals)
    if interval_sum <= merged["wh"]:
        return
    log(
        f"session {session_id or 'pending'}: wh raised from "
        f"{merged['wh']:g} to the interval sum {interval_sum:g} Wh "
        f"({len(intervals)} intervals)"
    )
    merged["wh"] = interval_sum
