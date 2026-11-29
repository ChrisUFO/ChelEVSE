// Charger health presentation (#158): the Health card on the Health tab, and
// on the Status screen while the report has something to say.
//
// Pure and DOM-free: `healthState` projects the bridge's `status/notifications`
// document — the gateway's live advisory ring in the three-fact model — into
// exactly what the health card paints. `test/web/health.test.js` drives it
// directly; `screens/health-card.js` only writes the result into the DOM, and
// `healthQuiet` says whether a report leaves the Status screen.
//
// The three facts are never merged into one verdict:
//
//   severity      the firmware's own rating, passed through verbatim. A cleared
//                 ground fault stays "critical" — liveness never rewrites it;
//   acknowledged  the owner's mute: the gateway's own `acked` flag, or the
//                 `acks[<id>]` record the ack command writes immediately (D5);
//   liveness      the bridge's `classification`: whether a live signal the
//                 bridge already polls corroborates the condition *now*.
//
// So a counter-derived critical reads as **recorded**, not as a live emergency,
// and an acknowledged entry stays listed as acknowledged-and-kept-for-the-record
// rather than disappearing. The card never infers safety: "No advisories" is a
// statement about the gateway's list, an open firmware gate makes even that
// incomplete, and a missing/unreadable/stale document is "Health unknown".
// Nothing here reads `status/current`, so no copy can tie health to whether the
// charger is charging.
//
// Bridge liveness is not this module's business at all: the freshness banner on
// `status/current` owns it (D8). The document is written only when its content
// changes, so `checked_at` dates the last change, not a heartbeat — the 24 h
// bound below is a last-resort guard on an ever-change document, never a poll-
// cadence staleness test.
//
// Acknowledgement (#158, PR-6) is the one thing the owner can do from this card
// that reaches the charger. Its rules are projection facts, so they live here:
// an advisory offers the control only while it is *not* acknowledged and its
// id is one the bridge would accept, and the control's own states (idle, busy,
// failed with the reason) are a function of the row plus what the screen is
// doing — no DOM, no timers. Nothing here ever marks a row acknowledged: the
// snapshot does, once the bridge's `acks[<id>]` record or the gateway's own
// `acked` flag says so.
//
// Dismissal (#205) is the other thing the owner can do from this card, and it
// is not acknowledgement. The gateway's `acked` flag is the charger's own mute
// of an advisory the ring still lists; a dismissal is this account's local
// hide in one browser (`health-dismissals.js` keeps the records, and nothing
// is written to Firestore). Neither rewrites the other: an acknowledged entry
// stays listed until it is dismissed as well, and dismissing one changes
// nothing the charger reports.
//
// A dismissal record is keyed by advisory id, the severity it hid, and
// whether the charger reported the condition as present when it was dismissed
// (`reportedPresent` — the fact behind the Active chip, read before
// acknowledgement is considered). It lasts only while it hides a row: it is
// retired the moment a usable report lists that id at another severity or
// with that fact the other way, or a report that leaves no gate that may
// still close stops listing it. A row therefore returns exactly when the
// advisory genuinely changes — the firmware rates the condition differently,
// the charger starts or stops reporting the condition now (a fault tripped
// again), or it cleared and was raised again — and an unchanged one stays
// hidden. A changed advisory stays shown from then on: if it returns to the
// dismissed severity and presence without leaving the ring, nothing hides it
// again until the owner dismisses it once more. Acknowledgement is no part of
// the key — it is the owner's own action, not something the charger reports —
// so acknowledging a dismissed row, or taking that back, leaves it hidden.
// Silence is not a change either: while a firmware gate may still close, the
// gateway reports none of that gate's checks, so a report under one retires
// only what it lists changed and keeps the records of the ids it leaves out —
// for the same reason an unknown state keeps them all. `counter_token` was
// considered as the discriminator and set aside: it is the bridge's
// classification watermark (`pi/health.py`), a bridge-internal detail, so
// keying on it would turn a future refinement of that classifier into a
// silent web behaviour change. Severity, presence and absence are the facts
// the owner can see.
//
// The disclosure (#227) is what the card says about a hidden row. A hide is
// the owner's own act, so it is never silent: the rows a report lists and a
// record hides come back on the projection as `hidden` — each the report's own
// row, at the severity it was dismissed at, with the date it was dismissed —
// beside the `advisories` that are listed, and a count line says how many.
// Nothing here changes what a record hides or
// when one is retired. A restore is the record being deleted, and the next
// report then finds nothing to hide the row with. A complete report whose
// every row is hidden is still `state: 'none'` — quiet, so it leaves the
// Status screen — but it no longer reads as "the charger lists none": its
// title counts the dismissed rows instead. Under an open gate the title stays
// "Health incomplete" and only the count line is added. An unknown report
// discloses nothing and, as ever, retires nothing.

import { dateLabel } from './format.js';

// The guard window, not a heartbeat: a health document older than this cannot
// vouch for the charger any more, whatever its content. Deliberately generous —
// a stable, healthy charger legitimately writes nothing for days.
export const HEALTH_STALE_AFTER_MS = 24 * 60 * 60 * 1000;

// The firmware's three severities, labelled for display. Anything else is
// passed through capitalised rather than silently dropped.
const SEVERITY_LABEL = { critical: 'Critical', warning: 'Warning', info: 'Info' };
// Ordering and tone both run off this: a live condition is ranked by how the
// firmware rated it, and a live entry with no usable severity is reported at
// warning weight (present, but not shouted).
const SEVERITY_RANK = { critical: 3, warning: 2, info: 1 };
const TONE = { critical: 'err', warning: 'warn', info: 'accent' };

const PRESENTATION_LABEL = { active: 'Active', recorded: 'Recorded', acknowledged: 'Acknowledged' };
// Active first, then the records newest-first, then what the owner muted.
const ORDER = { active: 0, recorded: 1, acknowledged: 2 };

// How long the card waits for the snapshot to confirm an acknowledgement. The
// bridge polls `commands` every 5 s and writes `acks[<id>]` immediately after the
// charger's 2xx (D5), so three polls is generous; past it, the wait is reported
// as a failure and the row is left exactly as it was.
export const ACK_CONFIRM_MS = 15000;
// The grammar the bridge validates `notification_id` against, and that
// firestore.rules accepts: a firmware rule name such as `fault.no_ground`.
//
// `$` is end-of-input in JavaScript — unlike Python's, which also stops before a
// trailing newline (why pi/transport.py anchors with `\Z`) — so this already
// refuses every trailing line terminator the bridge and the rules refuse. The
// four cases are pinned in test/web/health.test.js.
export const ACK_ID_MAX = 64;
const ACK_ID_RE = /^[a-z][a-z0-9_]*(\.[a-z0-9_]+)*$/;

// Would the bridge accept this id? Checked before anything is written: a refused
// command would sit in the feed as a failure the owner cannot act on, and the
// rules would refuse the document before the bridge ever saw it.
export function acknowledgeableId(id) {
  return typeof id === 'string' && id.length <= ACK_ID_MAX && ACK_ID_RE.test(id);
}

// Why an acknowledgement failed, in the owner's words. `command` carries the
// bridge's own reason — more specific than anything this module could invent —
// and the two it names for an ack a person would hit are translated, because the
// bridge's phrasing addresses the operator, not the owner.
const ACK_FAILURE = {
  send: 'Couldn’t send — check your connection and try again.',
  timeout: 'The charger didn’t confirm the acknowledgement in time.',
  late: 'The charger acknowledged it; this screen hasn’t caught up yet.',
};
const ACK_REASON = {
  'no such active notification': 'the charger no longer lists this advisory',
  'invalid notification id': 'the charger wouldn’t accept this advisory’s id',
};

function ackFailureMessage(failure) {
  if (!failure || typeof failure !== 'object') return '';
  if (failure.kind === 'command') {
    const said = typeof failure.reason === 'string' ? failure.reason.trim() : '';
    if (!said) return 'Not acknowledged — the charger didn’t say why.';
    return `Not acknowledged — ${ACK_REASON[said] || said}.`;
  }
  return ACK_FAILURE[failure.kind] || ACK_FAILURE.send;
}

/**
 * The acknowledgement control's state for one row.
 *
 * `pending` is the tracker's fact (a click is in flight), `failure` its reason
 * for the last attempt (`{kind, reason}`, or null). A row that offers no control
 * returns `show: false` with an empty label, so the screen has one shape to
 * paint whichever row it holds.
 *
 * The message is empty while pending: the button already says "Acknowledging…",
 * and a stale reason must not sit under a live attempt.
 */
export function ackControlState(row, { pending = false, failure = null } = {}) {
  if (!row || row.canAcknowledge !== true) {
    return { show: false, busy: false, disabled: true, label: '', ariaLabel: '', message: '' };
  }
  const busy = pending === true;
  return {
    show: true,
    busy,
    // Disabled while pending: a second click cannot write a second command.
    disabled: busy,
    label: busy ? 'Acknowledging…' : 'Acknowledge',
    // The accessible name names the advisory, so a list of controls is usable
    // from a screen reader without seeing which row each one belongs to.
    ariaLabel: `${busy ? 'Acknowledging' : 'Acknowledge'} ${row.name}`,
    message: busy ? '' : ackFailureMessage(failure),
  };
}

/**
 * The dismissal control's state for one row (#205).
 *
 * Every advisory row offers it, whatever its presentation and whether or not
 * the bridge can perform an acknowledgement: a dismissal is a local hide that
 * never reaches the bridge, so there is no capability to be gated on. The
 * shape mirrors `ackControlState` — `show`, `label`, `ariaLabel` — for
 * parity, not because the projection ever withholds the control: the row
 * builder sets `dismissible` on every row, so `show: false` is a shape no
 * projected row produces, and the screen builds this button separately from
 * the Acknowledge one. The copy lives here with the card's other copy,
 * unit-tested without a DOM.
 */
export function dismissControlState(row) {
  if (!row || row.dismissible !== true) {
    return { show: false, label: '', ariaLabel: '' };
  }
  return {
    show: true,
    label: 'Dismiss',
    // Names the advisory, for the same reason the ack control does.
    ariaLabel: `Dismiss ${row.name}`,
  };
}

/**
 * The restore control's state for one dismissed row (#227).
 *
 * Only a row a dismissal record hides offers it: `hidden` carries that row
 * with `restorable` set, and with neither of the listed row's controls — a
 * dismissed row offers no Acknowledge (restore first) and has nothing left to
 * Dismiss. The shape mirrors `dismissControlState` for the same reason: the
 * copy lives here with the card's other copy, unit-tested without a DOM.
 */
export function restoreControlState(row) {
  if (!row || row.restorable !== true) {
    return { show: false, label: '', ariaLabel: '' };
  }
  return {
    show: true,
    label: 'Restore',
    ariaLabel: `Restore ${row.name}`,
  };
}

/**
 * The acknowledgement state machine, DOM-free.
 *
 * `start(row)` is the click and `state(id)` what the control paints; `write(id)`
 * is the one command write (`store.ackNotification`), and the clock is injected
 * so the bounded wait and the generation guard are drivable in a test. Four
 * things end an attempt, and only the first is success:
 *
 *   `snapshot(advisories)` lists the advisory as acknowledged → settled, silent
 *   `command(commands)` reports the document `failed`         → the bridge's reason
 *   `write` rejects                                           → "couldn't send"
 *   the bounded wait (`wait`, default ACK_CONFIRM_MS) lapses  → "didn't confirm"
 *
 * Nothing here ever marks an advisory acknowledged: the row flips only when a
 * snapshot says so, so a failed or unresolved acknowledgement leaves it exactly
 * as it was. Every completion is generation-guarded — a late write, settlement
 * or deadline from an attempt that has already ended cannot repaint a newer one.
 */
export function createAckTracker({
  write,
  onChange = () => {},
  schedule = setTimeout,
  cancel = clearTimeout,
  wait = ACK_CONFIRM_MS,
} = {}) {
  const inFlight = new Map();
  const failures = new Map();
  let lastCommands = [];
  let generation = 0;

  const owns = (id, gen) => {
    const entry = inFlight.get(id);
    return Boolean(entry) && entry.generation === gen;
  };

  // End one attempt. A generation that no longer owns the id is a stale result
  // and paints nothing.
  function end(id, gen, failure) {
    if (!owns(id, gen)) return;
    const entry = inFlight.get(id);
    cancel(entry.timer);
    inFlight.delete(id);
    if (failure) failures.set(id, failure);
    else failures.delete(id);
    onChange(id);
  }

  // The bridge's verdict on the document this attempt created. Called on every
  // commands snapshot and again once the write returns the document's id, since
  // the document can settle before its reference reaches us.
  function reconcile() {
    for (const [id, entry] of inFlight) {
      if (!entry.commandId) continue;
      const command = lastCommands.find(
        (candidate) => candidate && candidate.id === entry.commandId,
      );
      if (!command) continue;
      if (command.status === 'failed') {
        end(id, entry.generation, { kind: 'command', reason: command.error });
      } else if (command.status === 'acked') {
        // The charger took it. The snapshot is still what flips the row, so the
        // wait stays and reports honestly if it never arrives.
        entry.acked = true;
      }
    }
  }

  return {
    // One click, one command. Returns false for a row that offers no control and
    // for a repeated click while an attempt is in flight — the control is
    // disabled too, but a held Enter or a synthetic click must not write twice.
    // The id is re-checked here so nothing outside the projection can hand the
    // store an advisory name it would refuse.
    start(row) {
      if (!row || row.canAcknowledge !== true) return false;
      if (!acknowledgeableId(row.id)) return false;
      if (inFlight.has(row.id)) return false;
      if (typeof write !== 'function') return false;
      const id = row.id;
      const gen = ++generation;
      const entry = { generation: gen, commandId: null, acked: false, timer: null };
      inFlight.set(id, entry);
      failures.delete(id);
      entry.timer = schedule(() => end(id, gen, { kind: entry.acked ? 'late' : 'timeout' }), wait);
      onChange(id);
      let started;
      try {
        started = Promise.resolve(write(id));
      } catch (error) {
        started = Promise.reject(error);
      }
      started.then(
        (ref) => {
          if (!owns(id, gen)) return;
          entry.commandId = ref && typeof ref.id === 'string' ? ref.id : null;
          reconcile();
        },
        () => end(id, gen, { kind: 'send' }),
      );
      return true;
    },

    command(commands) {
      lastCommands = Array.isArray(commands) ? commands : [];
      reconcile();
    },

    // The snapshot is the success signal. An advisory it no longer lists as
    // acknowledgeable has been answered — acknowledged, gone, or refused by the
    // gateway — and the wait for it is over.
    snapshot(advisories) {
      const rows = Array.isArray(advisories) ? advisories : [];
      for (const [id, entry] of inFlight) {
        const row = rows.find((candidate) => candidate && candidate.id === id);
        if (row && row.canAcknowledge) continue;
        cancel(entry.timer);
        inFlight.delete(id);
        failures.delete(id);
      }
    },

    state(id) {
      return { pending: inFlight.has(id), failure: failures.get(id) || null };
    },

    // Sign-out: nothing an attempt scheduled may outlive the session, and the
    // generation bump drops any settlement still on its way.
    reset() {
      for (const entry of inFlight.values()) cancel(entry.timer);
      inFlight.clear();
      failures.clear();
      lastCommands = [];
      generation += 1;
    },
  };
}

// Human names for the firmware's own rule ids, so the card reads as English and
// the raw id rides the meta line for cross-referencing. The table is the
// firmware's bounded rule set (15 ids, `notifications_rules.cpp`); a newer rule
// falls back to its id's tail rather than disappearing.
const NAMES = {
  'safety.ground_check': 'Ground check',
  'safety.relay_check': 'Relay check',
  'safety.diode_check': 'Diode check',
  'safety.vent_check': 'Vent check',
  'safety.temp_check': 'Temperature check',
  'fault.gfci_tripped': 'GFCI tripped',
  'fault.no_ground': 'No ground',
  'fault.stuck_relay': 'Stuck relay',
  'thermal.high_temp': 'High temperature',
  'thermal.relay_thermal': 'Relay temperature',
  'thermal.throttling': 'Throttling',
  'wear.relay_life': 'Relay life',
  'wear.relay_cold_open': 'Relay cold open',
  'wear.relay_transit_drift': 'Relay transit drift',
  'wear.stuck_relay_recovery': 'Stuck relay recovery',
};

// Why there is no health to show. Each is a different fact about the report, so
// each gets its own sentence — none of them is "no faults".
const UNKNOWN_DETAIL = {
  absent: 'The charger hasn’t reported its health yet.',
  unreachable: 'The bridge couldn’t reach the charger at its last check.',
  unsupported: 'This charger’s firmware doesn’t report health.',
  unusable: 'The health report couldn’t be read.',
  error: 'Couldn’t load charger health.',
};
const STALE_DETAIL = 'The last health report is over a day old.';
const UNDATED_DETAIL = 'The last health report has no usable check time.';

function epochSeconds(value) {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : null;
}

function capitalise(text) {
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function humanise(id) {
  const tail = id.includes('.') ? id.slice(id.lastIndexOf('.') + 1) : id;
  const words = tail.replace(/_/g, ' ').trim();
  return words ? capitalise(words) : 'Advisory';
}

export function advisoryName(id) {
  if (typeof id !== 'string' || !id) return 'Advisory';
  return NAMES[id] || humanise(id);
}

// "Checked 14:32" while the report is from today, "Checked 8 Nov" once a clock
// time would be ambiguous. A fixed stamp, not a relative age: this card is not
// repainted by the status ticker, so an age string would silently drift.
function checkedLabel(seconds, nowMs) {
  const date = new Date(seconds * 1000);
  const now = new Date(nowMs);
  const sameDay =
    date.getFullYear() === now.getFullYear() &&
    date.getMonth() === now.getMonth() &&
    date.getDate() === now.getDate();
  if (!sameDay) return `Checked ${dateLabel(seconds, nowMs)}`;
  const hh = String(date.getHours()).padStart(2, '0');
  const mm = String(date.getMinutes()).padStart(2, '0');
  return `Checked ${hh}:${mm}`;
}

// What the card says when a firmware gate is open. The gateway evaluates its
// rules from caches that can still be unknown and stays silent while they are,
// so silence under an open gate is a gap, never health (D7). "Safety" is the
// `$GE` settings word (the `safety.*` family), "relay health" the `$GL` block
// (`wear.*` and `thermal.relay_thermal`). An open relay gate on a firmware the
// bridge says never reports it is not a gap but a capability fact: its sentence
// is neutral, appended beside — never inside — the amber one.
const RELAY_UNSUPPORTED_DETAIL = 'Relay health isn’t reported by this firmware.';

function gateSentence(gates, relaySupported) {
  const safety = gates.settings_known === true ? '' : 'safety';
  // An unsupported relay gate never counts as amber: it is not a check that
  // may be missing, but one this firmware never runs.
  const relay = !relaySupported || gates.relay_health_known === true ? '' : 'relay';
  const parts = [];
  if (safety && relay) {
    parts.push('Safety and relay checks aren’t reported, so some advisory checks may be missing.');
  } else if (safety) {
    parts.push('Safety checks aren’t reported, so some advisory checks may be missing.');
  } else if (relay) {
    parts.push('Relay health isn’t reported, so some advisory checks may be missing.');
  }
  if (!relaySupported && gates.relay_health_known !== true) {
    parts.push(RELAY_UNSUPPORTED_DETAIL);
  }
  return parts.join(' ');
}

function plural(count, one, many) {
  return `${count} ${count === 1 ? one : many}`;
}

// The counts sentence (or the single-class sentence), and the title. Mixed
// lists count everything; a one-class list names that class and says what it
// means for the record.
function summary(counts) {
  const { active, recorded, acknowledged } = counts;
  const total = active + recorded + acknowledged;
  if (total === 0) {
    return { title: 'No advisories', detail: 'The charger’s last health check listed none.' };
  }
  const classes = [active, recorded, acknowledged].filter((count) => count > 0).length;
  if (classes > 1) {
    const parts = [];
    if (active) parts.push(`${active} active`);
    if (recorded) parts.push(`${recorded} recorded`);
    if (acknowledged) parts.push(`${acknowledged} acknowledged`);
    return { title: plural(total, 'advisory', 'advisories'), detail: `${parts.join(', ')}.` };
  }
  if (active) {
    return {
      title: plural(active, 'active advisory', 'active advisories'),
      detail:
        active === 1
          ? 'The charger reports this condition now.'
          : 'The charger reports these conditions now.',
    };
  }
  if (recorded) {
    return {
      title: plural(recorded, 'recorded advisory', 'recorded advisories'),
      // The classification's own meaning, in the owner's words: a counter or
      // lifetime record with no live signal behind it. This is what keeps a
      // critical fault from reading as a live emergency.
      detail: 'Recorded by the charger, not reported as present now.',
    };
  }
  return {
    title: plural(acknowledged, 'acknowledged advisory', 'acknowledged advisories'),
    detail: 'Acknowledged on the charger, kept here for the record.',
  };
}

// What the card says when a complete report lists rows and a record hides
// every one (#227). The report is as quiet as an empty one, but it is not an
// empty one: the title says what is hidden, and the detail says where it went
// and the two ways it comes back.
const DISMISSED_DETAIL =
  'Dismissed on this device, hidden until you restore them or the charger reports them differently.';
function dismissedSummary(count) {
  return {
    title: plural(count, 'dismissed advisory', 'dismissed advisories'),
    detail: DISMISSED_DETAIL,
  };
}

// The disclosure's copy (#227): the count line, and the toggle's two labels.
// Which label a card shows is that card's own fact — whether its panel is
// open — so both are the projection's. The line counts rows, not records: a
// record the report hides nothing with is in no `hidden` list and is not
// counted.
function disclosureOf(hidden) {
  return {
    line: hidden.length
      ? plural(hidden.length, 'advisory dismissed.', 'advisories dismissed.')
      : '',
    show: 'Show dismissed',
    hide: 'Hide dismissed',
  };
}

// The five reason-specific states are one shape, so the screen paints one
// thing whichever of them it is.
function unknownState(reason, checkedAt, nowMs) {
  const detail =
    reason === 'stale'
      ? checkedAt
        ? STALE_DETAIL
        : UNDATED_DETAIL
      : UNKNOWN_DETAIL[reason] || UNKNOWN_DETAIL.absent;
  return {
    state: 'unknown',
    reason,
    tone: 'muted',
    title: 'Health unknown',
    detail,
    // The stamp of a report we cannot use is still worth showing: it is why the
    // card is unknown, and it dates the last thing the bridge managed to write.
    meta: checkedAt ? checkedLabel(checkedAt, nowMs) : '',
    incomplete: false,
    gates: null,
    caveat: '',
    advisories: [],
    counts: { active: 0, recorded: 0, acknowledged: 0 },
    // Not "no records": an unknown state is no evidence that an advisory is
    // gone, so it must never retire one (`healthState`).
    dismissals: null,
    // Nothing is disclosed of a report that cannot vouch for anything.
    hidden: [],
    disclosure: disclosureOf([]),
  };
}

// Whether the charger reports the condition as present now: the fact that
// makes a row Active before acknowledgement is considered, and the third part
// of a dismissal's key (#205). Read where the presentation is, from the same
// facts in the same order — the bridge's classification first, the
// corroboration fact only when it is missing — so the two can never disagree.
// It deliberately ignores every acknowledgement: that is the owner's own
// action, and the bridge still reports `corroborated` for an entry it has
// muted (`pi/health.py`, `classify`).
function reportedPresentOf(entry) {
  return (
    entry.classification === 'active' ||
    (entry.classification !== 'historical' && entry.corroborated === true)
  );
}

// Acknowledged wins over the rest: `acks[<id>]` is the ack command's own
// record, written before the next 300 s poll can report the gateway's `acked`
// flag (D5). An entry nothing has acknowledged is Active or Recorded by
// whether the charger reports it as present.
function presentationOf(entry, acks) {
  if (entry.acked === true) return 'acknowledged';
  if (typeof entry.id === 'string' && acks && Object.hasOwn(acks, entry.id)) {
    return 'acknowledged';
  }
  if (entry.classification === 'acknowledged') return 'acknowledged';
  return reportedPresentOf(entry) ? 'active' : 'recorded';
}

function advisoryRow(entry, acks, nowMs, canAckCommand) {
  const id = typeof entry.id === 'string' ? entry.id : '';
  const severity = typeof entry.severity === 'string' ? entry.severity : '';
  const presentation = presentationOf(entry, acks);
  const firstSeen = epochSeconds(entry.first_seen);
  return {
    id,
    name: advisoryName(id),
    severity,
    severityLabel: severity ? SEVERITY_LABEL[severity] || capitalise(severity) : '',
    presentation,
    presentationLabel: PRESENTATION_LABEL[presentation],
    // The charger's own fact, kept apart from the presentation so that an
    // acknowledgement cannot move it: a dismissed row stays hidden only while
    // this is still what it was when dismissed (`isDismissed`).
    reportedPresent: reportedPresentOf(entry),
    seen: firstSeen ? `First seen ${dateLabel(firstSeen, nowMs)}` : '',
    since: firstSeen || 0,
    // An acknowledged advisory has nothing left to mute, so it offers no
    // control; an id the bridge would refuse offers one that could only fail.
    // `canAckCommand` is the bridge-capability gate: an older bridge's
    // document carries no `ack_command`, and a control it could only reject
    // is worse than none, so the fact must positively be `true`.
    canAcknowledge: canAckCommand && presentation !== 'acknowledged' && acknowledgeableId(id),
    // Dismissal is the owner's local hide (#205): it depends on nothing the
    // bridge reports, so no presentation and no capability fact gates it.
    dismissible: true,
  };
}

// Active first (worst severity, then newest), then the records newest-first,
// then the muted ones. A stable, meaningful order so the list does not
// reshuffle between snapshots.
function compareRows(a, b) {
  const group = ORDER[a.presentation] - ORDER[b.presentation];
  if (group) return group;
  if (a.presentation === 'active') {
    const severity = (SEVERITY_RANK[b.severity] || 0) - (SEVERITY_RANK[a.severity] || 0);
    if (severity) return severity;
  }
  return b.since - a.since;
}

// The card's marker colour: only a live corroborated condition (its severity)
// or a transiently incomplete check (amber) earns one. A complete report with
// no advisories stays neutral — green would read as a safety verdict the app
// has no basis for.
function toneFor(rows, transientIncomplete) {
  const actives = rows.filter((row) => row.presentation === 'active');
  if (actives.length) {
    const worst = actives.reduce(
      (rank, row) => Math.max(rank, SEVERITY_RANK[row.severity] || 0),
      0,
    );
    const severity = Object.keys(SEVERITY_RANK).find((key) => SEVERITY_RANK[key] === worst);
    return (severity && TONE[severity]) || 'warn';
  }
  return transientIncomplete ? 'warn' : 'muted';
}

function countRows(rows) {
  const counts = { active: 0, recorded: 0, acknowledged: 0 };
  for (const row of rows) counts[row.presentation] += 1;
  return counts;
}

// A dismissal record in the shape `health-dismissals.js` stores, matching the
// row on every part of the key: the id (the lookup), the severity it hid, and
// whether the charger reported the condition as present. Anything else — a
// null, a record with no severity or no present fact — hides nothing, whatever
// else it says: a record that is not in the key's shape shows the row.
function isDismissed(records, row) {
  if (!Object.hasOwn(records, row.id)) return false;
  const record = records[row.id];
  return (
    Boolean(record) &&
    typeof record === 'object' &&
    record.severity === row.severity &&
    record.reportedPresent === row.reportedPresent
  );
}

// A row a dismissal record hides (#227): the report's own row, kept for the
// card's disclosure. Its facts — presentation, severity, name, first seen —
// are the snapshot's, read exactly as a listed row reads them; what changes
// is its controls. So the panel shows the severity the row was dismissed at
// — the key's own fact (`isDismissed`) — while its presentation chip follows
// every later snapshot: a row dismissed Active or Recorded reads Acknowledged
// once the report says so, and stays hidden all the while. A dismissed row
// offers neither of the listed row's controls, and offers Restore instead
// (`restoreControlState`). `dismissedAt` is the record's stamp in
// milliseconds, as the store wrote it. The key is severity and presence
// (`isDismissed`), so a record with no usable stamp hides its row all the
// same: the note then reads "Dismissed" with no date rather than the row
// coming back by accident.
function dismissedRow(row, record, nowMs) {
  const stamp =
    Number.isFinite(record.dismissedAt) && record.dismissedAt > 0 ? record.dismissedAt : null;
  const day = stamp ? dateLabel(stamp / 1000, nowMs) : '';
  return {
    ...row,
    canAcknowledge: false,
    dismissible: false,
    restorable: true,
    dismissedAt: stamp,
    dismissedLabel: day ? `Dismissed ${day}` : 'Dismissed',
  };
}

// The records that outlive a usable report. A record is retired by evidence
// that its advisory changed, and by nothing else: the snapshot lists the id at
// another severity or with the other present state — the record was about the
// rating and the presence it hid — or a snapshot that leaves no gate that may
// still close does not list the id at all. Under such a gate (`gateOpen`) the
// gateway reports none of that gate's rules, so an id the snapshot leaves out
// may merely be unreported: its record is kept until a snapshot that can list
// it does not. What the snapshot does list is evidence whatever the gates
// say. An unknown state returns no map instead, precisely so it retires
// nothing.
function retainedDismissals(records, rows, gateOpen) {
  const listed = new Set(rows.map((row) => row.id));
  const hidden = new Set(rows.filter((row) => isDismissed(records, row)).map((row) => row.id));
  return Object.fromEntries(
    Object.entries(records).filter(([id]) => hidden.has(id) || (gateOpen && !listed.has(id))),
  );
}

/**
 * Project `status/notifications` into the health card's render state.
 *
 * `doc` is the document's data (null/absent when the listener reported no
 * document), `error` says the listener failed, `nowMs` is the clock the 24 h
 * guard and the date labels read, and `dismissals` is the signed-in account's
 * record map (`{ "<id>": { severity, dismissedAt, reportedPresent } }`; none by
 * default).
 *
 * Returns `{state, reason, tone, title, detail, meta, incomplete, gates,
 * caveat, advisories, hidden, disclosure, counts, dismissals}`:
 *   state      `unknown` | `incomplete` (gate open, nothing listed) |
 *              `none` (both gates closed, nothing listed) | `advisories`
 *   tone       `muted` | `warn` | `err` | `accent` — the card's marker colour
 *   caveat     the open-gate sentence when advisories are listed beside one
 *              (never at the same time as an `incomplete` headline)
 *   advisories the rows to list — the snapshot's, less the dismissed ones
 *   hidden     the rows the report lists and a record hides (#227): each the
 *              report's own row — the severity it was dismissed at, the
 *              presentation the report gives it now — with `restorable`,
 *              `dismissedAt` (milliseconds) and `dismissedLabel`; none on an
 *              unknown report
 *   disclosure the disclosure's copy (#227): `line` — "N advisories
 *              dismissed.", or '' when nothing is hidden — and the toggle's
 *              `show` and `hide` labels, whichever a card's own open state
 *              calls for
 *   dismissals the records the screen should keep: on a usable report, the
 *              input less every record the report is evidence against — its
 *              advisory is listed at another severity or with the other present
 *              state, or left out of a report that leaves no gate that may
 *              still close; `null` on every unknown state
 *
 * A row offers its Acknowledge control only when the document positively
 * carries `ack_command: true` — the bridge-build capability fact — so a web
 * deploy ahead of its bridge shows no control it could not serve (#159).
 *
 * Dismissals (#205) are applied here, in the same pass, so the card has one
 * notion of what is listed: a row whose record names the severity and the
 * presence the snapshot reports is left out before the counts, the summary,
 * the tone and the state are taken, so as far as those go an all-dismissed
 * list reads exactly like an empty one. Acknowledgement is no part of that
 * match — a dismissed row stays hidden through one and through its undo.
 *
 * The hidden rows are not lost, though (#227): the same pass keeps them, each
 * as the report lists it, on `hidden`, and the summary of a complete report whose
 * every row is hidden counts them — "2 dismissed advisories" — instead of
 * claiming the charger listed none. The state, the tone and the counts are
 * taken from the listed rows as before, so that report is still `none` and
 * still quiet; under an open gate the "Health incomplete" headline stands and
 * only the count line is added. `hidden` holds what the report lists: a
 * record for an advisory the report leaves out hides nothing and is disclosed
 * as nothing, whoever keeps it.
 *
 * Pruning goes the other way and only on a usable report: an unknown state
 * (absent document, listener error, unreachable, unsupported, unreadable,
 * stale) is not evidence that an advisory is *gone* — a bridge outage would
 * otherwise resurrect every advisory the owner had dismissed — so it returns
 * `dismissals: null` and the screen leaves the records untouched.
 *
 * Silence under a gate that may still close is the same kind of non-evidence:
 * the gateway reports none of that gate's rules until it answers, and a
 * gateway restart leaves the gates open until it does, so such a report keeps
 * the records of the ids it leaves out — otherwise the restart would resurrect
 * every dismissed advisory of those families. A row the report does list is
 * evidence all the same. An unsupported relay gate never closes and its rules
 * are never reported, so it is no silence: there the report prunes.
 */
export function healthState({ doc, error = false, nowMs = Date.now(), dismissals = {} } = {}) {
  if (error) return unknownState('error', null, nowMs);
  if (!doc || typeof doc !== 'object') return unknownState('absent', null, nowMs);
  if (doc.source === 'unsupported') return unknownState('unsupported', null, nowMs);
  if (doc.reachable === false) return unknownState('unreachable', null, nowMs);
  // Anything that does not positively report a successful check is unknown, not
  // health: an absent flag is exactly the silence this card must not read as
  // good news.
  if (doc.reachable !== true) return unknownState('unusable', null, nowMs);
  const checkedAt = epochSeconds(doc.checked_at);
  if (checkedAt == null) return unknownState('stale', null, nowMs);
  if (nowMs - checkedAt * 1000 > HEALTH_STALE_AFTER_MS) {
    return unknownState('stale', checkedAt, nowMs);
  }

  // Strict `true`: an absent gate object is a report that cannot say which
  // rules it evaluated, which is an open gate — never a closed one.
  const gates = {
    settings_known: doc.gates && doc.gates.settings_known === true,
    relay_health_known: doc.gates && doc.gates.relay_health_known === true,
  };
  // The bridge's capability fact, absent on an older bridge's document: only
  // an explicit `false` says this firmware never reports relay health. Nothing
  // here inspects the firmware string itself.
  const relaySupported = doc.gates?.relay_health_supported !== false;
  const incomplete = !gates.settings_known || !gates.relay_health_known;
  // Only a relay gate that may still close keeps its amber meaning; an
  // unsupported one is a permanent neutral fact, not an open question.
  const transientIncomplete =
    !gates.settings_known || (!gates.relay_health_known && relaySupported);
  const caveat = gateSentence(gates, relaySupported);
  // The bridge's ack capability, strict `true` (deploy-skew guard, #159): a
  // document without `ack_command` is an older bridge that cannot perform the
  // command this control writes, so the control stays hidden rather than
  // offering a button that could only fail. Null fail-closed, like every
  // capability fact this projection reads.
  const canAckCommand = doc.ack_command === true;
  const acks = doc.acks && typeof doc.acks === 'object' ? doc.acks : null;
  const entries = Array.isArray(doc.advisories) ? doc.advisories : [];
  const listed = entries
    .filter((entry) => entry && typeof entry === 'object')
    .map((entry) => advisoryRow(entry, acks, nowMs, canAckCommand))
    .sort(compareRows);
  // Dismissals (#205): a row is hidden only while its record names the
  // severity and the presence the snapshot reports — a different rating, or
  // the charger reporting the condition as present or not, is a changed
  // advisory — and a changed advisory's record retires on the very report
  // that shows it. A gate that may still close keeps the gateway silent about
  // that gate's checks, so the report retires nothing it merely leaves out
  // (`retainedDismissals`); an unsupported relay gate is not one waiting to
  // close, and prunes like a complete report.
  const records =
    dismissals && typeof dismissals === 'object' && !Array.isArray(dismissals) ? dismissals : {};
  const kept = retainedDismissals(records, listed, transientIncomplete);
  // One pass sorts the pre-filter rows into the two lists the card shows
  // (#205, #227): what is listed, and what a record hides — the disclosure's
  // rows, each kept as the report lists it, with the date it was dismissed.
  const advisories = [];
  const hidden = [];
  for (const row of listed) {
    if (isDismissed(records, row)) hidden.push(dismissedRow(row, records[row.id], nowMs));
    else advisories.push(row);
  }
  const counts = countRows(advisories);
  const meta = checkedLabel(checkedAt, nowMs);
  const disclosure = disclosureOf(hidden);

  // Silence under an open gate is incomplete health, never "no advisories".
  // With something listed, the list is the headline and the gate rides the
  // caveat line instead, so the same sentence never appears twice. A row a
  // record hides changes nothing here: the gate's headline stands, and the
  // count line beneath it is the disclosure's.
  if (!advisories.length && incomplete) {
    return {
      state: 'incomplete',
      reason: null,
      // Warn only while a gate may still close; an unsupported relay gate is
      // incomplete but not a warning.
      tone: transientIncomplete ? 'warn' : 'muted',
      title: 'Health incomplete',
      detail: caveat,
      meta,
      incomplete,
      gates,
      caveat: '',
      advisories,
      hidden,
      disclosure,
      counts,
      dismissals: kept,
    };
  }

  // A complete report with nothing listed and something hidden is not "No
  // advisories" (#227): it counts what the owner dismissed. With a row still
  // listed the summary is that list's, and the count line does the disclosing.
  const said =
    !advisories.length && hidden.length ? dismissedSummary(hidden.length) : summary(counts);
  return {
    state: advisories.length ? 'advisories' : 'none',
    reason: null,
    tone: toneFor(advisories, transientIncomplete),
    title: said.title,
    detail: said.detail,
    meta,
    incomplete,
    gates,
    caveat: advisories.length ? caveat : '',
    advisories,
    hidden,
    disclosure,
    counts,
    dismissals: kept,
  };
}

/**
 * Whether a report is *quiet* — worth no place on the Status screen, where
 * the card has to have something to say. The Health tab shows it either way.
 *
 * A pure function of the `healthState()` result, and the only place this rule
 * lives: a card never reads it back off its own `data-state` / `data-tone`.
 * Quiet iff `state === 'none'`, or `state === 'incomplete'` and `tone ===
 * 'muted'`: a complete report with nothing listed, or one whose only open gate
 * is relay health on a firmware that never reports it — a capability fact,
 * neither an error nor a warning. Neither field settles it alone: `incomplete`
 * is also the amber state of a gate still waiting, and `muted` is the tone of
 * every unknown report.
 *
 * Everything else is news and keeps the card on Status: any undismissed row,
 * Active, Recorded or Acknowledged, at any severity; an amber gate; and any
 * unknown report, whatever its reason.
 */
export function healthQuiet(state) {
  return state.state === 'none' || (state.state === 'incomplete' && state.tone === 'muted');
}
