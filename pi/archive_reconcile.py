"""The sessions-archive reconciler (issue #212, PR-3): seam B of the chain.

Seam A (:mod:`reconcile`) compares the charger's own period counters with the
``history/{date}`` day documents and never looks at ``sessions`` -- session
layer loss is invisible to it. This module adds the second link: per-day
day-doc totals compared with the sessions archive on the *same observation
basis* the tracker's interval list holds (the allowed per-tick
``session_energy`` deltas), so a day whose intervals lost energy is disclosed
even when the charger-side meters agree.

**The charter, amended for the two-seam world (#212): detection never
corrects; the verdict only discloses.** No measurement field -- ``kwh``,
``hours``, a session's ``wh``, ``elapsed`` or ``intervals`` -- is ever
rewritten, corrected or backfilled by either seam. The only writes this
module ever makes are its own additive disclosure metadata on field paths it
owns: ``gap_wh`` and ``recon_from`` (the date verdicts start; days before it
are legacy/unknown). Verdicts land against the version read or by conditional
create, and the marker uses a field-path merge. Neither touches measurements;
both are counted in the write counter's ``history`` kind
with the repo's write budget (#96): one write per divergent day, once ever,
plus the one marker write on the first run -- ~zero steady-state writes.

``gap_wh`` is three-state, and the states are the read contract: a **number**
is the raw per-day delta (Wh, signed day-doc-minus-sessions); **null** marks
a day this module cannot verdict honestly (a stored interval straddles its
midnight, so the attribution would be the constant-power approximation --
unknown, not verified clean); **absent** for a day at or after ``recon_from``
means evaluated clean. A restart mid-charge can lose the open interval (the
documented in-memory limitation), so the straddle-touched day is exactly
where a real gap can hide -- its null mark keeps the silence impossible.

A day's verdict is **deferred until final**: it is computed only once no open
charging session overlaps the day (checked against the tracker's open
interval, bounded by the ~3-day trailing window versus the 48 h merge cap),
because that is the moment the session's intervals exist in the archive in
their final form. Until then the day is left alone -- an open session's
energy is still moving. The deferral has a horizon, not a silence: a day
still overlapped when the window ages it out (a pathological multi-day
continuous block) carries the explicit ``gap_wh: null`` mark, because its
basis never settled inside the window and absence is the clean verdict.
A day whose final window visit failed or was blocked by session recovery
is retried for one further local day, on a basis the accumulator still
guarantees. An expired recovery retry is marked unknown after recovery;
ordinary failures still expire with a diagnostic. A restart prime covers
that same one-day retry horizon
and re-enrolls its oldest unmarked exact day, so restarting between the
failed final visit and its retry cannot strand the day.
The verdict itself is exact: ``gap_wh`` is the raw
same-basis delta with **no tolerance band** (the band rule stays seam A's);
a session straddling midnight cancels precisely because both sides attribute
each tick's delta to the local day it was observed in. Exactness is also why
a restart's recomputed window verdicts only the days it can attribute
exactly: a stored interval that straddles a midnight can only be split by
the constant-power approximation, so every day it touches gets no verdict
from that process rather than an approximate one -- written once means
exact or absent.

The loop lives in ``bridge.reconcile_loop`` (seam B runs after seam A on the
same cadence; verdict RPCs under the status lock are bounded). This module is
the core plus the restart recompute,
unit-testable with neither Firestore nor a charger.
"""

from datetime import date, datetime, time, timedelta, timezone

from firebase_admin import firestore

from parsing import _is_number
from status_tracker import StatusTracker, _usable_interval, _version_key
from write_counter import WriteCounter

# Verdicts start here on a fresh install: precedes 2026-10-20, so the known
# intervals-short days (Oct 22/31, Nov 1/13 -- the live audit of 2026-11-21)
# get verdicts from the one bounded first-run backfill while staying inside
# its single pass. Days before the marker are legacy/unknown by design.
DEFAULT_RECON_FROM = date(2026, 10, 19)
# The first run backfills verdicts over at most this many trailing days (one
# bounded pass: one day-document range query plus one sessions range read).
BACKFILL_WINDOW_DAYS = 60
# How far back a day may still receive its verdict. A charging block gap
# beyond 48 h starts a new session record (SESSION_MERGE_MAX_GAP), so an
# open session stops overlapping a past day well inside three days; a day
# older than this that is still overlapped (a pathological multi-day
# continuous block) is marked unknown (gap_wh null) rather than verdicted
# from a basis the archive has not settled -- its absence must not read
# as the clean verdict.
TRAILING_WINDOW_DAYS = 3
VERDICT_RPC_TIMEOUT = 1
# The disclosure fields this module owns, on the documents it verdicts.
GAP_FIELD = "gap_wh"
RECON_FROM_FIELD = "recon_from"
# One marker document in ``history`` carrying ``recon_from``. The id is
# underscore-led on purpose: documentId range queries over ``YYYY-MM-DD``
# bounds are digit-led, so the marker can never fall inside a month range.
MARKER_DOC_ID = "_reconciliation"


def log(message):
    # seam: tests patch bridge.log (PLAN.md facade rule)
    import bridge  # lazy, call-time only

    return bridge.log(message)


def _localnow():
    # seam: tests patch bridge._localnow (PLAN.md facade rule)
    import bridge  # lazy, call-time only

    return bridge._localnow()


def _utcnow():
    # seam: tests patch bridge._utcnow (PLAN.md facade rule)
    import bridge  # lazy, call-time only

    return bridge._utcnow()


class SessionBasisAccumulator:
    """Per-day session-basis Wh, from the same applied observations.

    The session-basis twin of :class:`history_accumulator
    .HistoryAccumulator`: where that accumulates the validated
    ``total_energy`` deltas behind a day document's ``kwh``, this accumulates
    the validated ``session_energy`` deltas behind a day's interval energy --
    the same allowed steps ``StatusTracker._track_interval`` attributes, at
    the same instants, so the two sides of the seam-B comparison share one
    attribution rule and midnight-boundary artifacts cancel exactly (a
    session straddling midnight attributes each tick's delta to the local
    day it was observed in, on both sides).

    Everything here is in-memory and apply-locked: mutations run inside the
    tracker (under the status sink's apply lock, like every accumulator
    touchpoint), so readers take the same lock -- the
    ``HistoryAccumulator.pending_for_day`` accessor pattern. On restart the
    trailing window is reseeded from the stored ``sessions`` intervals by
    :class:`ArchiveReconciler` (one bounded range read).
    """

    def __init__(self, keep_days=TRAILING_WINDOW_DAYS + 2):
        # ISO day -> session-basis Wh observed that day.
        self._by_day = {}
        self._keep_days = keep_days
        self._trimmed_before = ""

    def observe(self, delta, moment):
        """Attribute one allowed session delta to the local day of its tick.

        Mirrors ``HistoryAccumulator.observe`` (the caller holds the apply
        lock; the delta is already validated by the tracker).
        """
        if not delta:
            return
        day = moment.date().isoformat()
        self._by_day[day] = self._by_day.get(day, 0.0) + float(delta)
        self.trim(moment.date())

    def seed(self, day, wh):
        """Add restart-recomputed basis for one day (idempotent per process).

        The prime pass calls this only once per run, under the sink's apply
        lock -- ``seed`` is the one accumulator mutation issued off the
        status thread, and ``observe`` mutates the same dict under that
        lock, so the two read-modify-writes must not interleave. Calls land
        after every read and write this depends on, so a retried prime
        cannot double count. Additive on purpose: ``today`` may already hold
        live ticks observed since the process started, and the reseeded
        intervals are the pre-start closed blocks -- disjoint parts of the
        same day.
        """
        if wh:
            self._by_day[day] = self._by_day.get(day, 0.0) + float(wh)

    def basis_for_day(self, day):
        """Session-basis Wh attributed to one day (caller holds the apply lock)."""
        return self._by_day.get(day, 0.0)

    def exclude(self, day, wh):
        """Remove a live delta already represented in a settled prefix."""
        if day in self._by_day:
            self._by_day[day] -= wh

    def retains(self, day):
        """Whether zero basis for this day can still mean no observed energy."""
        return day >= self._trimmed_before

    def trim(self, today):
        """Drop days too old to still receive or await a verdict."""
        cutoff = (today - timedelta(days=self._keep_days)).isoformat()
        self._trimmed_before = max(cutoff, self._trimmed_before)
        self._by_day = {
            day: wh for day, wh in self._by_day.items() if self.retains(day)
        }


class SessionBasisTracker(StatusTracker):
    """A :class:`StatusTracker` that mirrors every allowed session delta.

    The tracker passes its allowed per-tick delta through
    ``_attribute_session_delta`` after applying the interval and plug-in
    guards, including corroborated close growth at the close observation
    instant. Restored-counter jumps never reach the basis. Diffing
    ``session_wh`` across the call used to give the
    same answer because the total only ever moved by ``+= delta``, but a
    plug-in boundary now restarts it at zero before the tick's own step is
    added (#229), so the diff reads negative there and would silently drop
    that tick's energy from the basis; the returned delta cannot.
    Constructed by ``bridge.run``; the basis is injectable so the tests drive
    it without Firestore.
    """

    def __init__(self, db, history=None, counter=None, basis=None):
        super().__init__(db, history=history, counter=counter)
        self.basis = basis

    def _attribute_session_delta(self, delta, observed_local):
        if self.basis is not None and delta > 0:
            self.basis.observe(delta, observed_local)

    def _exclude_seed_overlap(self, day, wh):
        if self.basis is not None:
            self.basis.exclude(day, wh)


def _next_local_midnight(moment, zone):
    """The first local midnight strictly after ``moment`` (aware datetime)."""
    local = moment.astimezone(zone)
    return datetime.combine(local.date() + timedelta(days=1), time.min, tzinfo=zone)


def attribute_interval(started_at, ended_at, wh, zone):
    """``{iso day: Wh}`` for one stored interval, split at local midnights.

    The persisted form of the session basis is the interval summary
    ``{started_at, ended_at, wh}``; re-attributing it across a midnight it
    straddles uses the constant-power split by each part's share of the
    span's real duration -- the same span machinery the web prices and
    covers by (#125) -- while an interval inside one day lands whole. The
    live accumulator needs no split (each tick carries its own instant), so
    this approximation only ever applies to restart/backfill recomputes of
    already-closed intervals -- and an interval that straddles a midnight
    makes every day it touches one this process cannot attribute exactly
    (see :meth:`ArchiveReconciler._prime`), so those days get no verdict
    rather than an approximate one.
    """
    total = (ended_at - started_at).total_seconds()
    if total <= 0:
        return {}
    parts = {}
    cursor = started_at
    while cursor < ended_at:
        boundary = min(_next_local_midnight(cursor, zone), ended_at)
        day = cursor.astimezone(zone).date().isoformat()
        share = (boundary - cursor).total_seconds() / total
        parts[day] = parts.get(day, 0.0) + float(wh) * share
        cursor = boundary
    return parts


class ArchiveReconciler:
    """Day-doc totals vs the sessions archive; verdicts disclose, once.

    One tick is one pass over the trailing window's candidate days
    (yesterday back to ``TRAILING_WINDOW_DAYS``): a day still overlapped by
    the tracker's open charging interval is deferred (its session has not
    settled in the archive); a day nobody has verdicted yet is compared --
    the day document's ``kwh`` plus whatever the history accumulator still
    holds pending for the day, read under the sink's apply lock beside the
    basis, exactly the seam-A gather -- against the session-basis Wh, and
    the raw signed delta is written once as ``gap_wh`` when (and only when)
    it is nonzero. Exactly zero writes nothing: absence of ``gap_wh`` is the
    clean verdict. Reads only otherwise; the write is a ``["gap_wh"]``
    field-path merge that cannot touch ``kwh``/``hours``, counted as a
    ``history`` write (#96).
    """

    def __init__(
        self,
        db,
        counter=None,
        recon_from=DEFAULT_RECON_FROM,
        window_days=TRAILING_WINDOW_DAYS,
        backfill_days=BACKFILL_WINDOW_DAYS,
    ):
        self.db = db
        self.counter = counter or WriteCounter()
        self.recon_from = recon_from
        self.window_days = window_days
        self.backfill_days = backfill_days
        # The live session basis (fed by SessionBasisTracker under the
        # apply lock; reseeded on restart from the stored intervals).
        self.basis = SessionBasisAccumulator(keep_days=window_days + 2)
        # The instant this reconciler was built. The restart reseed only
        # takes intervals closed at or before it: anything closed later is
        # this process's own write, whose per-tick deltas are already (or
        # will be) in the live basis -- seeding them too would double-count
        # a prime that landed after live ticks (a delayed first run).
        self._started_at = _utcnow()
        # The marker date verdicts are judged from, as ISO text once primed.
        self._recon_from_iso = recon_from.isoformat()
        self._primed = False
        self._prime_lower_bound = None
        # Days this process has settled (verdict written, or clean by
        # evaluation) so a steady-state tick re-reads nothing.
        self._evaluated = set()
        # Days this process cannot attribute exactly: a stored interval
        # straddling a midnight contributed to them, and the constant-power
        # split is an approximation the live per-tick basis never makes. A
        # verdict is exact or absent (#212: written once, raw), so these
        # days get no verdict from this process -- the next one, observing
        # their successors tick by tick, has the exact basis again. Their
        # absence is not a clean verdict: they carry an explicit
        # ``gap_wh: null`` mark so downstream readers cannot mistake
        # unknown for verified-clean (the three-state contract: number =
        # raw gap, null = not verdictable, absent = evaluated clean).
        self._inexact = set()
        # The days whose ``gap_wh: null`` mark has not landed yet --
        # inexact straddle days and days whose exact basis aged out -- each
        # mapped to the reason the drain logs. A failed write retries
        # next tick; an unmarked day here would read as clean downstream
        # -- the one silence this module must not keep.
        self._unmarked_inexact = {}
        # Days whose final window visit failed or was recovery-blocked:
        # the next tick's window no longer reaches such a day,
        # and nothing else re-derives it (the backfill is first-run
        # only), so its absence -- the clean verdict -- would be a lie.
        # Each is retried before the offset loop for one further local
        # day, presence-guarded by its own re-read. After expiry, recovery
        # blocks become unknown and ordinary failures are dropped loudly.
        # A restart rebuilds exactly
        # this extra day and re-enrolls it when it is still unmarked.
        self._revisit = {}

    # -- the tick ------------------------------------------------------------

    def tick(self, now_local, sink):
        """One cadence pass: prime once, retry last-visit failures, verdict."""
        today = now_local.date()
        with sink._lock:
            resolve_ack = getattr(sink.tracker, "resolve_boot_close_ack", None)
            if resolve_ack is not None:
                resolve_ack(timeout=VERDICT_RPC_TIMEOUT)
        if not self._primed:
            with sink._lock:
                if getattr(sink.tracker, "session_recovery_pending", False):
                    self._enroll_blocked_final_visit(today)
                    return
        if not self._primed and not self._prime(now_local, sink):
            # The prime retries next tick, but unknown marks it already
            # queued (the straddle scan ran; a verdict or marker write
            # failed after it) must not wait for full prime success:
            # their absence would read as the clean verdict downstream,
            # and the drain's writes fail just as harmlessly-retried
            # during whatever outage is failing the prime.
            with sink._lock:
                if getattr(sink.tracker, "session_recovery_pending", False):
                    self._enroll_blocked_final_visit(today)
                    return
            self._drain_inexact_marks(today, sink)
            return
        zone = now_local.tzinfo
        self._revisit_failed_days(today, sink, zone)
        for offset in range(1, self.window_days + 1):
            day = (today - timedelta(days=offset)).isoformat()
            if day < self._recon_from_iso:
                continue  # before the marker: legacy/unknown by design
            if (
                day in self._evaluated or day in self._inexact
                or day in self._revisit or day in self._unmarked_inexact
            ):
                continue
            last_visit = offset == self.window_days
            outcome = self._consider_day(day, sink, zone, last_visit=last_visit)
            if outcome in ("clean", "written", "verdicted"):
                self._evaluated.add(day)
            elif outcome in ("aged_out", "basis_expired"):
                # The window's oldest day, still deferred: no later tick
                # of this process visits it again, and a restart's reseed
                # reads the same window, so the deferral's wait is over --
                # queue the explicit unknown mark and let this tick's
                # drain land it (a process death with the day queued but
                # unwritten would strand it back into silence).
                self._queue_expired_day(day, outcome)
            elif outcome in ("error", "recovery_blocked") and last_visit:
                # The day leaves the window after this tick: enroll it
                # in the bounded retry, or its silence would read as
                # the clean verdict forever.
                self._revisit[day] = outcome
        self._drain_inexact_marks(today, sink)
        self._trim(today)

    def _enroll_blocked_final_visit(self, today):
        day = (today - timedelta(days=self.window_days)).isoformat()
        self._revisit[day] = "recovery_blocked"

    def _revisit_failed_days(self, today, sink, zone):
        """Retry days whose final window visit failed or was blocked, for one more day.

        A read or verdict-write failure on a day's last visit would
        otherwise strand it: no later tick of this process reaches the
        day, and its absence -- the clean verdict -- would be a lie
        nothing later corrects (the backfill is first-run only). Each
        retry runs the full last-visit evaluation, presence-guarded by
        its own re-read (the write-once charter holds); a day still
        overlapped by the open session ages out into the explicit
        unknown mark here. The wait is bounded at one day past the
        window -- exactly how long the live basis still guarantees the
        day -- because a verdict derived from a trimmed basis would be
        permanently wrong. Past it, a recovery block is carried as unknown
        and an ordinary failure is dropped loudly.
        """
        cutoff = (today - timedelta(days=self.window_days + 1)).isoformat()
        final_day = (today - timedelta(days=self.window_days)).isoformat()
        for day in sorted(self._revisit):
            if day < self._recon_from_iso or day in self._inexact:
                del self._revisit[day]
                continue
            if day < max(cutoff, self._prime_lower_bound or cutoff):
                cause = self._revisit.pop(day)
                if cause == "recovery_blocked":
                    self._unmarked_inexact[day] = "session recovery outlived the exact basis horizon"
                    continue
                log(
                    f"archive reconciliation: day {day} left the retry "
                    f"horizon still unmarked (reads never recovered); "
                    f"its absence reads as clean"
                )
                continue
            if day >= today.isoformat():
                continue
            outcome = self._consider_day(day, sink, zone, last_visit=day <= final_day)
            if outcome in ("clean", "written", "verdicted"):
                del self._revisit[day]
            elif outcome in ("aged_out", "basis_expired"):
                self._queue_expired_day(day, outcome)
                del self._revisit[day]
            elif outcome == "recovery_blocked":
                self._revisit[day] = outcome
            # Deferral after a rollback and later errors keep the original cause.

    def _queue_expired_day(self, day, outcome):
        self._unmarked_inexact[day] = (
            "the observation basis has already been trimmed"
            if outcome == "basis_expired"
            else "the open session outlived the verdict window, so no verdict is honest"
        )

    def _queue_inexact(self, days, lower_bound, reason):
        for day in days:
            if day >= lower_bound:
                self._inexact.add(day)
                self._unmarked_inexact[day] = reason

    def _consider_day(self, day, sink, zone, last_visit=False):
        """Verdict one candidate day; returns the outcome word.

        Deferred while an open charging session overlaps the day: its
        intervals are still moving, and the verdict must wait for the form
        the archive will keep. The deferral has a horizon: a day still
        deferred on its last visit (the window's oldest offset -- no later
        tick of this process reaches it again, and a restart's reseed
        reads the same window) can never be verdicted, so it returns
        ``aged_out`` for the explicit unknown mark instead of slipping
        out the back of the window unevaluated, where its absence would
        read as the clean verdict. The gather (document, pending energy,
        basis, the open interval's start) is one apply-lock hold -- the
        ``_day_totals`` pattern: outside it a flush landing between the
        reads would move energy from pending to the document after the
        document was read.
        """
        try:
            with sink._lock:
                if getattr(sink.tracker, "session_recovery_pending", False):
                    return "recovery_blocked"
                started = sink.tracker.open_session_started_at
                deferred = (
                    isinstance(started, datetime)
                    and started.astimezone(zone).date().isoformat() <= day
                )
                if deferred and not last_visit:
                    return "deferred"
                snapshot = self.db.collection("history").document(day).get(
                    retry=None, timeout=VERDICT_RPC_TIMEOUT,
                )
                data = snapshot.to_dict() or {}
                # ``gap_wh`` presence is the settled test (the three-state
                # contract: number = raw verdict, null = explicitly
                # unknown, absent = not settled yet) -- a stored null must
                # settle the day exactly like a number, so ``in``, not
                # ``is not None``.
                if GAP_FIELD in data:
                    return "verdicted"
                if deferred:
                    return "aged_out"
                if (self._prime_lower_bound is not None and day < self._prime_lower_bound) or not self.basis.retains(day):
                    return "basis_expired"
                kwh = data.get("kwh")
                pending = sink.tracker.history.pending_for_day(day)
                basis = self.basis.basis_for_day(day)
                day_wh = (float(kwh) if _is_number(kwh) else 0.0) + pending
                gap = round(day_wh * 1000.0 - basis, 3)
                if gap == 0.0:
                    return "clean"
                return "written" if self._write_verdict(snapshot, gap, day_wh=day_wh, basis=basis) else "error"
        except Exception as exc:
            # A read failure leaves the day unqueued: the aged-out queue
            # is presence-guarded, and a blind mark could overwrite a
            # stored verdict (the write-once charter). The failure is
            # loud here, and a last-visit failure (read or verdict
            # write) is enrolled in the tick's bounded retry set before
            # the day's silence becomes final.
            log(
                f"archive reconciliation read failed for {day} "
                f"({exc.__class__.__name__}: {exc}); retrying next tick"
            )
            return "error"

    def _write_verdict(self, snapshot, gap, *, day_wh, basis):
        """Publish a numeric verdict under the apply lock, without retrying a stale read."""
        day = snapshot.id
        try:
            self._write_gap(snapshot, gap)
        except Exception as exc:
            self.counter.note_failure(exc)
            log(
                f"archive reconciliation verdict write failed for {day} "
                f"({exc.__class__.__name__}: {exc}); will retry"
            )
            return False
        log(
            f"archive reconciliation verdict (day {day}): day doc "
            f"{day_wh * 1000.0:.1f} Wh vs sessions basis {basis:.1f} Wh, "
            f"gap_wh {gap:+.1f} written; disclosure only -- no measurement "
            f"is ever rewritten"
        )
        return True

    def _write_gap(self, snapshot, gap):
        """Mutate only the verdict field, against the snapshot that authorized it."""
        fields = {GAP_FIELD: gap}
        if snapshot.exists:
            if snapshot.update_time is None:
                raise ValueError("archive verdict snapshot version is unknown")
            snapshot.reference.update(
                fields, option=self.db.write_option(last_update_time=snapshot.update_time),
                retry=None, timeout=VERDICT_RPC_TIMEOUT,
            )
        else:
            snapshot.reference.create(fields, retry=None, timeout=VERDICT_RPC_TIMEOUT)
        self.counter.record("history")

    def _drain_inexact_marks(self, today, sink):
        """Land the pending ``gap_wh: null`` marks for unknown days.

        A queued day's absence would read as verified-clean downstream
        (the three-state contract makes absence the clean verdict), so the
        unknown mark is not optional: each pending day gets one bounded
        write attempt per tick, on the same owned field path, until it
        lands. Skipped silently when nothing is pending -- the steady-state
        tick stays write-free. The drain runs after the candidate loop so
        a day queued on its last visit lands in the same tick: the process
        can die at any instant, and a queued-but-unwritten day is the
        silence the queue exists to prevent. It also runs on the
        prime-failure return, so marks a retrying first run already
        queued do not wait for full prime success.
        """
        for day in sorted(self._unmarked_inexact):
            if day >= today.isoformat():
                continue
            reason = self._unmarked_inexact[day]
            try:
                with sink._lock:
                    if getattr(sink.tracker, "session_recovery_pending", False):
                        return
                    snapshot = self.db.collection("history").document(day).get(
                        retry=None, timeout=VERDICT_RPC_TIMEOUT,
                    )
                    written = GAP_FIELD not in (snapshot.to_dict() or {})
                    if written:
                        self._write_gap(snapshot, None)
            except Exception as exc:
                self.counter.note_failure(exc)
                log(
                    f"archive reconciliation unknown-mark write failed for "
                    f"{day} ({exc.__class__.__name__}: {exc}); will retry"
                )
                continue
            self._unmarked_inexact.pop(day, None)
            self._evaluated.add(day)
            if not written:
                continue
            log(
                f"archive reconciliation: day {day} marked unknown "
                f"(gap_wh null -- {reason}; not verified clean)"
            )

    def _trim(self, today):
        """Keep the settled-day sets bounded with the basis window."""
        cutoff = (today - timedelta(days=self.window_days + 1)).isoformat()
        self._evaluated = {day for day in self._evaluated if day >= cutoff}
        self._inexact = {day for day in self._inexact if day >= cutoff}

    # -- restart / first-run priming -----------------------------------------

    def _prime(self, now_local, sink):
        """Settle the restart state once: marker, backfill, window reseed.

        Returns True when primed; False (and retried next tick) on any
        read, verdict-write or marker-write failure -- the backfill is
        idempotent (days already carrying ``gap_wh`` are skipped, clean
        days write nothing), so a retried first run converges without
        repeating a single verdict write. The marker lands only after a
        complete pass (every verdict written), so a crash or a failed
        write mid-backfill restarts it rather than silently truncating it.
        """
        try:
            marker = self.db.collection("history").document(MARKER_DOC_ID).get()
            stored = marker.to_dict() if marker.exists else None
        except Exception as exc:
            log(
                f"archive reconciliation marker read failed "
                f"({exc.__class__.__name__}: {exc}); retrying next tick"
            )
            return False
        first_run = not (
            isinstance(stored, dict)
            and isinstance(stored.get(RECON_FROM_FIELD), str)
            and stored[RECON_FROM_FIELD]
        )
        today = now_local.date()
        zone = now_local.tzinfo
        restart_revisit_day = None
        if first_run:
            start = max(self.recon_from, today - timedelta(days=self.backfill_days))
        else:
            self._recon_from_iso = stored[RECON_FROM_FIELD]
            restart_revisit = today - timedelta(days=self.window_days + 1)
            marker_start = date.fromisoformat(self._recon_from_iso)
            start = max(
                marker_start,
                restart_revisit,
            )
            if restart_revisit >= marker_start:
                restart_revisit_day = restart_revisit.isoformat()
        window_start = today - timedelta(days=self.window_days)
        try:
            day_snapshots = self._read_day_snapshots(start, today)
            records = self._read_sessions_since(start, zone)
        except Exception as exc:
            log(
                f"archive reconciliation prime read failed "
                f"({exc.__class__.__name__}: {exc}); retrying next tick"
            )
            return False
        # The archived basis over the whole primed range, from the stored
        # intervals -- the persisted form of the same per-tick deltas. Only
        # intervals closed at or before this process started: later ones are
        # its own writes, already accumulating in the live basis. An
        # interval straddling a local midnight marks every day it touched
        # inexact: the constant-power split is an approximation, and a
        # verdict written once must be raw, never approximate.
        lower_bound = start.isoformat()
        self._prime_lower_bound = lower_bound
        with sink._lock:
            if getattr(sink.tracker, "session_recovery_pending", False):
                return False
            prefix = getattr(sink.tracker, "boot_session_prefix", None)
            if prefix is not None and prefix[0] not in records:
                # The aggregate end can predate the query range after a clock
                # rollback even though the measured tail intersects the range.
                try:
                    snapshot = self.db.collection("sessions").document(prefix[0]).get(
                        retry=None, timeout=VERDICT_RPC_TIMEOUT,
                    )
                except Exception as exc:
                    log(f"archive reconciliation boot row read failed ({exc}); retrying next tick")
                    return False
                if snapshot.exists:
                    records[snapshot.id] = (snapshot.to_dict() or {}, _version_key(snapshot.update_time))
            boot_version = getattr(sink.tracker, "boot_session_version", None)
            local_bases = dict(getattr(sink.tracker, "boot_local_projection_bases", {}))
            live_days = set(getattr(sink.tracker, "boot_live_days", ()))
            discarded_days = set(getattr(sink.tracker, "discarded_boot_basis_days", ()))
        self._queue_inexact(discarded_days, lower_bound, "checkpoint conflict discarded live basis")
        prefix_id = None
        projected_live = {}
        excluded_live = {}
        if prefix is not None:
            prefix_id, boot_record = prefix
            if prefix_id in records:
                record, version = records[prefix_id]
                base, base_version, projected_live, excluded_live = local_bases.get(version, (None, None, {}, {}))
                if base is not None:
                    # This exact local version already embeds our live delta.
                    # Reseed the candidate it actually extended, which may
                    # include a foreign advance beyond the boot snapshot.
                    records[prefix_id] = (base, base_version)
                elif version != boot_version and (
                    version in local_bases or record.get("intervals") != boot_record.get("intervals")
                ):
                    affected = set()
                    for projection in (record, boot_record):
                        for entry in projection.get("intervals") or []:
                            interval = _usable_interval(entry)
                            if interval is not None:
                                parts = attribute_interval(
                                    interval["started_at"], interval["ended_at"], interval["wh"], zone,
                                )
                                affected.update(parts)
                                affected.add(interval["ended_at"].astimezone(zone).date().isoformat())
                    if version in local_bases or live_days & affected:
                        self._queue_inexact(affected, lower_bound, "checkpoint provenance cannot separate the live basis")
        archived = {}
        for session_id, (record, _) in records.items():
            for entry in record.get("intervals") or []:
                interval = _usable_interval(entry)
                if interval is None:
                    continue
                if session_id != prefix_id and interval["ended_at"] > self._started_at:
                    continue
                parts = attribute_interval(
                    interval["started_at"], interval["ended_at"], interval["wh"], zone
                )
                if len(parts) > 1:
                    # A boot-prefix straddle can touch days the range read
                    # could not see. Only the date-gated drain may mutate them.
                    self._queue_inexact(parts, lower_bound, "a straddled attribution is approximate, so no verdict is honest")
                end_local = interval["ended_at"].astimezone(zone)
                if end_local.time() == time.min:
                    days = (end_local.date().isoformat(), (end_local.date() - timedelta(days=1)).isoformat())
                    self._queue_inexact(days, self._recon_from_iso, "a cold midnight endpoint has ambiguous attribution")
                for day, wh in parts.items():
                    archived[day] = archived.get(day, 0.0) + wh
        verdicts = 0
        verdict_failed = False
        if first_run:
            # One bounded backfill pass: verdicts for the finalized days the
            # trailing window does not own, from the stored day documents
            # beside the archived basis just read. Days the window will
            # verdict live (deferral included) are left to the tick.
            for day, snapshot in sorted(day_snapshots.items()):
                if day >= window_start.isoformat():
                    break
                if day < self._recon_from_iso or day in self._inexact or day in self._revisit:
                    continue
                data = snapshot.to_dict() or {}
                # Presence (number or null), not number-ness: a stored
                # unknown mark settles the backfill exactly like a
                # verdict.
                if GAP_FIELD in data:
                    continue  # already verdicted or marked unknown: settled
                kwh = data.get("kwh")
                day_wh = float(kwh) if _is_number(kwh) else 0.0
                basis = archived.get(day, 0.0) + projected_live.get(day, 0.0) - excluded_live.get(day, 0.0)
                gap = round(day_wh * 1000.0 - basis, 3)
                if gap == 0.0:
                    continue
                with sink._lock:
                    if getattr(sink.tracker, "session_recovery_pending", False):
                        return False
                    written = self._write_verdict(
                        snapshot, gap, day_wh=day_wh, basis=basis
                    )
                if written:
                    verdicts += 1
                else:
                    # One failed verdict write must abort the pass before
                    # the marker: the marker would strand the day outside
                    # every later path (the tick window never reaches a
                    # backfill day, and the backfill never re-runs), and
                    # its absence is the clean verdict -- the divergence
                    # would read as verified-clean forever.
                    verdict_failed = True
            if verdict_failed:
                log(
                    "archive reconciliation backfill incomplete (a verdict "
                    "write failed); marker withheld, retrying next tick"
                )
                return False
        # Reseed every attributed day in range, including a boot prefix dated
        # after today by a clock rollback. Stored and live ticks are disjoint,
        # so add the archived basis once, after a successful prime.
        # The reseed is the one accumulator mutation off the status thread,
        # so it takes the sink's apply lock:
        # ``observe`` mutates the same ``_by_day`` dict under that lock on
        # the status thread, and either side's read-modify-write landing
        # inside the other's would drop a day's basis -- a corrupted verdict,
        # written once and therefore permanently wrong.
        with sink._lock:
            if getattr(sink.tracker, "session_recovery_pending", False):
                return False
            if first_run and not self._write_marker():
                return False
            for day in archived.keys() | projected_live.keys():
                if day >= lower_bound:
                    wh = archived.get(day, 0.0) - excluded_live.get(day, 0.0)
                    if not self.basis.retains(day):
                        wh += projected_live.get(day, 0.0)
                    self.basis.seed(day, wh)
        if restart_revisit_day is not None:
            snapshot = day_snapshots.get(restart_revisit_day)
            marked = snapshot is not None and GAP_FIELD in (snapshot.to_dict() or {})
            if restart_revisit_day not in self._inexact and not marked:
                # The prior process's final-visit failure was held only in
                # memory. Reconsider the one day that could have been waiting
                # for that retry; clean and already-marked days stay write-free,
                # while a real gap or still-open session gets its verdict or
                # explicit unknown mark through the normal last-visit path.
                self._revisit.setdefault(restart_revisit_day, "error")
        if first_run:
            log(
                f"archive reconciliation backfill: {self.recon_from} through "
                f"{(window_start - timedelta(days=1)).isoformat()}, "
                f"{verdicts} divergent day(s) verdicted, "
                f"{len(day_snapshots)} day document(s) read in one pass"
            )
        self._primed = True
        return True

    def _write_marker(self):
        """Write the one-time ``recon_from`` marker on this module's path."""
        try:
            self.db.collection("history").document(MARKER_DOC_ID).set(
                {RECON_FROM_FIELD: self.recon_from.isoformat()},
                merge=[RECON_FROM_FIELD],
                retry=None, timeout=VERDICT_RPC_TIMEOUT,
            )
        except Exception as exc:
            self.counter.note_failure(exc)
            log(
                f"archive reconciliation marker write failed "
                f"({exc.__class__.__name__}: {exc}); will retry the backfill"
            )
            return False
        self.counter.record("history")
        log(
            f"archive reconciliation: recon_from {self.recon_from} marked "
            f"(days before it are legacy/unknown; absence of gap_wh at or "
            f"after it means clean)"
        )
        return True

    def _read_day_snapshots(self, start, end):
        """``{day: snapshot}`` for ``[start, end)`` -- one documentId range query.

        The bounds are :class:`~google.cloud.firestore.DocumentReference`
        values (byte-lexicographic on the id): the string-bound form is
        rejected by the server (``__key__ filter value must be a Key``), the
        lesson ``bridge._month_totals`` verified live (#208/#214).
        """
        history = self.db.collection("history")
        snapshots = (
            history.where(
                filter=firestore.FieldFilter(
                    "__name__", ">=", history.document(start.isoformat())
                )
            )
            .where(
                filter=firestore.FieldFilter(
                    "__name__", "<", history.document(end.isoformat())
                )
            )
            .stream()
        )
        return {snapshot.id: snapshot for snapshot in snapshots}

    def _read_sessions_since(self, start, zone):
        """Session records ending at/after local midnight of ``start``.

        One bounded range read on ``ended_at`` (a single-field range, the
        automatic index): a record ending before the window cannot hold an
        interval overlapping it. A clean-stop checkpoint is a closed-shaped
        prefix and is visible to this read. An unclean stop can leave the
        pre-restart ticks absent, which is what an exact verdict discloses.
        """
        start_utc = datetime.combine(start, time.min, tzinfo=zone).astimezone(
            timezone.utc
        )
        snapshots = (
            self.db.collection("sessions")
            .where(filter=firestore.FieldFilter("ended_at", ">=", start_utc))
            .stream()
        )
        return {snapshot.id: (snapshot.to_dict() or {}, _version_key(snapshot.update_time)) for snapshot in snapshots}
