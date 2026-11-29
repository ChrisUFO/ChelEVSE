// The Health card: a host-scoped painter over one shared report.
//
// The projection, the ordering, the severity pass-through and every string the
// card shows come from health.js; this paint is deliberately dumb, so the whole
// state machine is unit-tested without a DOM. The card adds no staleness verdict
// of its own — the doc is written only on change, and #banner on the Status
// screen already owns bridge liveness (D8).
//
// Two kinds of state live here, and which is which is the module's design:
//
//   Single — one per page, shared by every card: the report's inputs
//   (`health`, `healthError`) and whether it has arrived at all this session
//   (`healthArrived`), the acknowledgement tracker (`acks`), the dismissal
//   store (`dismissals`), the account the dismissals are scoped to and the
//   Dismiss double-click guard. Every card reads one report, one
//   acknowledgement and one set of records: a row acknowledged or dismissed on
//   one card is so on all of them.
//
//   Per host — one per card, private to the instance `createHealthCard`
//   returns: the nodes it addresses (the ids its screen hands in), the row maps
//   (`ackNodes`, `dismissNodes`, `restoreNodes`), the list signature, the ack,
//   dismiss and restore focus ids, the last projection it painted, the retry
//   flag, and whether the card's dismissed panel is open. Anything else that
//   is a card's own transient UI state belongs there too, with nothing to
//   re-plumb: a host is one closure, and `renderHealth` already paints them all.
//
// `createHealthCard(ids, { hideWhenQuiet, focusPanel })` makes a host.
// `showHealth`, `showHealthError`, `showHealthCommands` and `resetHealth` feed
// the one report, which repaints every host. Two screens hold one each. The
// Health tab's is the record's home and is shown in every state; the Status
// screen's hides when the report is quiet (`healthQuiet`, the one rule, in
// health.js), so that a card on the main screen is always worth reading and
// the full record stays one tab away.
//
// The acknowledgement control is the one write this card makes, and it is never
// optimistic: the click sets a busy state on that row, and the row keeps reading
// Recorded/Active until the health snapshot lists the advisory as acknowledged
// (`acks[<id>]`, written by the bridge only after the charger's 2xx — D5 — or
// the gateway's own `acked` flag at the next 300 s poll). Four things end the
// wait, and only the first is success: the snapshot, the command settling
// `failed`, a rejected write, or the bounded wait. A failure paints a short
// reason and leaves the row exactly as it was.
//
// Dismissal (#205) is the card's other control and the opposite kind: a local
// hide for this account in this browser. It writes no command — nothing here
// reaches the bridge or Firestore — so there is nothing to wait for: the click
// records the dismissal and the rebuild it triggers removes the row at once.
// health.js decides what a record hides and when it is retired; the store
// keeps them; this file only hands one the other.
//
// The disclosure (#227) is the card's answer to its own silence. A dismissal
// is instant, final and local, so without it a row could vanish with nothing
// left on the card to say so, and no way back. Whenever rows the report lists
// are hidden the card says how many — a count line — and offers **Show
// dismissed**; the panel that opens lists them with the date each was
// dismissed — the severity each was dismissed at, and the presentation the
// report gives it now — and a **Restore** where Dismiss sat. Restore deletes that
// row's record, through the store's own `read` and `replace` and nothing
// else, so the next report finds nothing to hide the row with. Whether the
// panel is open is each card's own, never stored, and goes with sign-out.

import { $, el, focusAfterRetry, focusFellAway, setText } from '../ui.js';
import { ackNotification } from '../store.js';
import {
  ackControlState,
  createAckTracker,
  dismissControlState,
  healthQuiet,
  healthState,
  restoreControlState,
} from '../health.js';
import { createDismissalStore } from '../health-dismissals.js';
import { auth } from '../firebase.js';

// The one report every card reads. status/notifications — its document, kept
// apart from the listener's failure: an absent document ("health unknown") and
// a failed read are different facts, and only the second owes a Retry.
let health = null;
let healthError = false;

// Whether the listener has reported at all this session — a document, an
// absent one or a failure. A host that hides when quiet stays hidden until it
// has: the pre-data projection is "Health unknown", and every status snapshot
// paints it, but it is no report — shown for it, the card would go up and come
// down again on every load of a quiet charger. The first report shows it
// unless that report is quiet. Cleared with the report, so sign-out resets it.
let healthArrived = false;

// Every card, in the order they were made. A report paints them all.
const hosts = [];

// The acknowledgement state machine (health.js, unit-tested): one click writes
// one command, the snapshot settles it, and every completion repaints only the
// row it belongs to — on whichever cards list it.
const acks = createAckTracker({
  write: (id) => ackNotification(id),
  onChange: (id) => {
    for (const host of hosts) host.repaintRow(id);
  },
});

// The account the Health card's dismissals are scoped to (#205): the same
// accessor screens/notifications.js reads, so the Health card and the
// Notifications card cannot disagree about who is signed in. Empty signed out — and then nothing is read or
// written, because a record under no account would be every visitor's.
function currentUid() {
  return auth && auth.currentUser && typeof auth.currentUser.uid === 'string'
    ? auth.currentUser.uid
    : '';
}

// The reader the card asks; `setHealthAccountUid` is where a different one can
// be handed in.
let accountUid = currentUid;

// Dismissal records: durable per-account state (localStorage, kept by the
// DOM-free store). Sign-out does not clear them — the next session of that
// account expects to find its rows still hidden.
const dismissals = createDismissalStore();

// Until when a further pointer activation of one of the card's local controls
// — Dismiss, Restore, the disclosure toggle — is taken for the second half of
// a double-click and ignored (#205, #227). A dismissal rebuilds the list
// synchronously, so the next row's Dismiss slides under the pointer inside
// the same gesture: without this a double-click hides two advisories, the
// second by accident. Only pointer activations are guarded. A keyboard or
// assistive one carries no click count, and the Dismiss and Restore hand-offs
// have already taken focus to the card, so neither can land on the row that
// slid up.
//
// One window for every card: it is the owner's one gesture that is guarded,
// whichever card an activation lands on. `pointerTaken` is the one way through
// it.
const DISMISS_DOUBLE_CLICK_MS = 500;
let dismissGuardUntil = 0;

// Take one pointer activation through the double-click guard: false for the
// second half of a double-click, which is not a decision the owner made. A
// keyboard or assistive activation is always taken and opens no window. For a
// pointer the window is anchored to the last activation taken, and never
// extended by one ignored.
//
// Each of the three controls moves something under the pointer at once, which
// is why all three go through here. Dismiss slides the next row's control up —
// and, for the last listed row, the count line and the toggle into the list's
// place. Restore slides the next dismissed row's Restore up. A toggle tapped
// twice would open its panel and close it again.
function pointerTaken(pointer) {
  if (!pointer) return true;
  const now = Date.now();
  if (now < dismissGuardUntil) return false;
  dismissGuardUntil = now + DISMISS_DOUBLE_CLICK_MS;
  return true;
}

// One report, painted on every card. The projection is taken once per render
// and the two shared side effects — the store's write-back and the tracker's
// snapshot — run once; only the DOM work is each host's own (`paint`). A
// status snapshot calls it too (`renderStatus`), exactly as a health one does.
export function renderHealth() {
  const uid = accountUid();
  // Signed out, no record is read, so none is applied: the card lists what the
  // charger reports, for everyone.
  const stored = uid ? dismissals.read(uid) : {};
  const state = healthState({
    doc: health,
    error: healthError,
    nowMs: Date.now(),
    dismissals: stored,
  });
  // Persisting the projection's answer is the card's whole write path — it
  // never edits storage itself. The map holds every record this report is no
  // evidence against: one still hiding a row, or one whose advisory a gate
  // that may still close keeps the report silent about. `null` (health
  // unknown) says leave them alone: that state is no evidence an advisory is
  // gone. An unchanged map writes nothing, so a steady report costs no storage
  // write.
  if (uid && state.dismissals) dismissals.replace(uid, state.dismissals);
  // The snapshot is the only success signal: an advisory it no longer lists as
  // acknowledgeable ends whatever acknowledgement was waiting on it, and the
  // row's own rebuild is what makes it read "Acknowledged".
  acks.snapshot(state.advisories);
  for (const host of hosts) host.paint(state);
}

// `uid` reads the signed-in account the Health card's dismissals are scoped
// to. The app passes nothing: the card reads Firebase Auth's current user, the
// way the notification card does. The option exists because that reader is the
// one dependency the DOM harness cannot supply any other way — `firebase.js`
// keeps `auth` unbound until `initFirebase()` runs, and a live binding cannot
// be handed a value from outside the module. A screen hands one in through its
// `init*`; every card reads the one account.
export function setHealthAccountUid(uid = currentUid) {
  accountUid = uid;
}

// status/notifications — the health projection. A null document is a real
// answer ("health unknown"), never a reason to keep the previous card on screen:
// the bridge only writes this document when the advisory list changes, and an
// absent one means it has not reported health at all.
export function showHealth(data) {
  health = data && typeof data === 'object' ? data : null;
  healthError = false;
  healthArrived = true;
  renderHealth();
}

export function showHealthError() {
  // A failed listener has no projection left to show, and the card must not go
  // on presenting the last one as if it were current.
  health = null;
  healthError = true;
  healthArrived = true;
  renderHealth();
}

// Every commands snapshot, for the tracker: the bridge's verdict on a pending
// acknowledgement arrives on this document, never on the health one.
export function showHealthCommands(commands) {
  acks.command(commands);
}

// Sign-out teardown: the next session starts from the pre-data card, on every
// host. The dismissal records are not touched — they are durable per-account
// state, and the next session of that account expects to find its rows hidden.
export function resetHealth() {
  health = null;
  healthError = false;
  healthArrived = false;
  // Sign-out teardown: no acknowledgement may outlive the session that started
  // it — its timers are cancelled and the generation bump drops any settlement
  // still in flight.
  acks.reset();
  // The next session's first click is no one's double-click.
  dismissGuardUntil = 0;
  for (const host of hosts) host.reset();
}

// One card in the page, and everything that is its own. What a host supplies,
// and what it gets back:
//
//   ids   { card, meta, title, detail, caveat, list, count, toggle, dismissed,
//         retry } — the ids of the card's ten nodes, in the order its markup
//         holds them. They are looked up when they are written and never
//         cached, so the stub-DOM harness keeps its contract and a host is
//         only ever a name for nodes its screen owns. One lookup is not
//         deferred: the disclosure toggle's click listener is wired when the
//         card is made, the way a screen wires its Retry.
//
//   hideWhenQuiet, focusPanel   optional. A host made with `hideWhenQuiet` is
//         shown only once the session's first report has arrived and that
//         report is not quiet; `focusPanel` is the id of its screen's panel,
//         which takes any focus the card's leaving displaces. A host made
//         without them is shown in every state.
//
//   paint(state)   write one projection on the card — `renderHealth`'s call
//   repaintRow(id) repaint one row from the tracker's state — the tracker's call
//   retry()        the Retry click's half that is the card's own
//   reset()        sign-out: the card's transient state back to pre-data
//
// A host paints nothing when it is made. The next report paints it, and so
// does every status snapshot, because `renderStatus()` ends in `renderHealth`.
// So a host must exist before the report it is meant to show: one made lazily
// would sit on its static markup until the next poll. That markup is the
// card's pre-paint state: hidden, for a host that hides when quiet.
//
// The two listeners a screen wires itself, the way every retry-carrying screen
// does: its Retry button calls `retry()` and then `retryStore()`.
export function createHealthCard(ids, { hideWhenQuiet = false, focusPanel = null } = {}) {
  // What this card's advisory list currently shows, so a snapshot that only
  // moves the document's write stamp does not rebuild the rows under a text
  // selection.
  let healthSignature = null;
  // The last projection this card painted. The ack control's repaint and the
  // Dismiss click read their row from here, by id, rather than from the object
  // their node was built with — which can be older: the list is rebuilt only
  // when something a row renders changes, so a node can outlive a report that
  // moved something a row does not render.
  let healthView = null;
  // The acknowledgement controls themselves (`id → {button, message}`), so a
  // busy row repaints in place instead of rebuilding the list under the pointer.
  let ackNodes = new Map();
  // The Dismiss controls (`id → button`, #205). They have no states to repaint,
  // so the map exists for one thing: a rebuild destroys every row, and a control
  // that still holds the owner's focus is owed the same hand-off an ack control
  // is (`paint`).
  let dismissNodes = new Map();
  // The row whose Dismiss control the owner just activated (#205). Its click
  // handler re-renders synchronously, and that render is the only one that reads
  // the flag — the control is about to be destroyed with its row — so unlike
  // `ackFocusId` it can never outlive the attempt it describes.
  let dismissFocusId = null;
  // Whether this card's dismissed panel is open (#227). Each card's own — one
  // report can be open on one card and closed on the other — and never
  // stored: it is how the owner is looking, not a fact about the advisories,
  // and it goes with sign-out like every other transient state here. It means
  // something only while rows are hidden; the paint that finds none closes it.
  let dismissedOpen = false;
  // Whether the last paint showed that panel. The markup ships it hidden, and
  // a hidden panel holds no focus — so one of its controls is owed a hand-off
  // only if the panel was shown when the paint began.
  let dismissedShown = false;
  // What the dismissed panel's rows currently show, for the same reason the
  // list has a signature: a report that moves only its stamp rebuilds nothing.
  let dismissedSignature = null;
  // The Restore controls (`id → button`, #227), for the same reason
  // `dismissNodes` is: a paint that hides or rebuilds the panel destroys them,
  // and one that still holds the owner's focus is owed a hand-off.
  let restoreNodes = new Map();
  // The row whose Restore control the owner just activated (#227). Like
  // `dismissFocusId`, it is read by one render only — the click's own — and
  // can never outlive the attempt it describes.
  let restoreFocusId = null;
  // The row whose control held the owner's focus when it was disabled. The browser
  // blurs a control the instant it becomes unfocusable (HTML's focus fix-up rule,
  // down to <body> here), so by the time the success rebuild runs
  // `document.activeElement` no longer names it — this records the displacement
  // where it happens. Whichever comes first then spends it and clears it: the
  // rebuild (`paint`, the row flipped) or the row's own repaint when the
  // attempt ends there instead (a failure — `paintAckRow`). Only a live attempt
  // may leave it set, so no later rebuild can read a finished attempt's flag as
  // "my control was destroyed" and pull focus off whatever the owner is on.
  let ackFocusId = null;
  // Set when the owner activates Retry. The render that clears the failure hides
  // the control that had their focus, so that render — and only a render a retry
  // preceded — has to put focus somewhere useful. Any snapshot moves nothing.
  let healthRetryRequested = false;

  // The disclosure's toggle is the card's own control, so the card wires it
  // itself: once, when it is made. The click count tells a pointer from a
  // keyboard, as it does on Dismiss.
  $(ids.toggle).addEventListener('click', (event) => toggleDismissed(event.detail > 0));

  // One row: the three facts, the Dismiss control every listed row carries,
  // and — while the advisory is not acknowledged — the control that mutes it.
  // The ack button is built once per row and repainted in place (`paintAckRow`),
  // so a click never loses the control it started on while the acknowledgement
  // is in flight. Both controls share the row's one action line.
  //
  // A row a dismissal record hides is built by this same function, from the
  // projection's `hidden` row (#227): the same facts and the same chips as a
  // listed row's — the report's own, so its presentation chip is the current
  // one — the date it was dismissed on its meta line, and — because the
  // projection gives that row neither `dismissible` nor `canAcknowledge` —
  // Restore alone, in Dismiss's slot. `focusable` makes the row itself take a
  // focus, for the one build that hands a restore's focus to the row it
  // brought back.
  function healthRow(row, { focusable = false } = {}) {
    const item = el('li', 'health-item');
    item.setAttribute('data-presentation', row.presentation);
    if (row.severity) item.setAttribute('data-severity', row.severity);
    const head = el('div', 'health-item-head');
    head.append(el('span', 'health-name', row.name));
    head.append(el('span', 'health-chip health-state', row.presentationLabel));
    if (row.severityLabel) {
      const severity = el('span', 'health-chip health-severity', row.severityLabel);
      severity.setAttribute('data-severity', row.severity);
      head.append(severity);
    }
    item.append(head);
    // The raw id rides the meta line: the owner cross-references it in the
    // Advanced console and the firmware's own docs, where the friendly name
    // does not exist. On a dismissed row the line ends with when it was
    // dismissed.
    const meta = el('p', 'health-meta');
    meta.textContent = [row.id, row.seen, row.dismissedLabel].filter(Boolean).join(' · ');
    item.append(meta);
    const actions = el('div', 'health-actions');
    const dismiss = dismissControlState(row);
    if (dismiss.show) {
      const button = el('button', 'btn small ghost', dismiss.label);
      button.type = 'button';
      button.setAttribute('aria-label', dismiss.ariaLabel);
      // `detail` is the click count: 0 for a keyboard or programmatic
      // activation, 1 or more from a pointer. The control hands over its row's
      // id alone — the row itself is read at the click (`dismissRow`).
      button.addEventListener('click', (event) => dismissRow(row.id, event.detail > 0));
      actions.append(button);
      dismissNodes.set(row.id, button);
    }
    // Restore takes Dismiss's slot on a dismissed row (#227). It is the row's
    // one action and the reason the panel exists, so it wears the small
    // button's own surface rather than Dismiss's quiet variant. The count is
    // read the same way, and the row is read at the click (`restoreRow`).
    const restore = restoreControlState(row);
    if (restore.show) {
      const button = el('button', 'btn small', restore.label);
      button.type = 'button';
      button.setAttribute('aria-label', restore.ariaLabel);
      button.addEventListener('click', (event) => restoreRow(row.id, event.detail > 0));
      actions.append(button);
      restoreNodes.set(row.id, button);
    }
    const control = ackControlState(row);
    if (control.show) {
      const button = el('button', 'btn small', control.label);
      button.type = 'button';
      button.setAttribute('aria-label', control.ariaLabel);
      button.disabled = control.disabled;
      button.addEventListener('click', () => acks.start(row));
      // The failure line is its own polite region: it appears while the row stays
      // exactly where it was — still unacknowledged — so it has to be announced.
      const message = el('p', 'health-ack-message');
      message.setAttribute('role', 'status');
      message.hidden = !control.message;
      message.textContent = control.message;
      actions.append(button, message);
      ackNodes.set(row.id, { button, message });
    }
    if (actions.children.length) item.append(actions);
    // Off the tab order and programmatically focusable: the hand-off a restore
    // leaves on this row, for this build alone.
    if (focusable) item.setAttribute('tabindex', '-1');
    return item;
  }

  // Dismiss one advisory for the signed-in account (#205). The record is written
  // through the store and the rebuild the render below performs is what removes
  // the row — the same paint path a snapshot uses, so nothing can drift between
  // a dismissed row and a listed one. `pointer` says the activation came from a
  // pointer.
  //
  // The row is read from the live projection by its id, never taken from the
  // control's own build. The list is rebuilt only when something a row renders
  // changes, and an acknowledged row does not render whether the charger
  // reports the condition present: it reads Acknowledged either way, so its
  // node outlives the report that flips that fact. The record is keyed on the
  // fact (`isDismissed`), so one written from the older row would match
  // nothing — the click would hide no row, and the render below would discard
  // the record: a Dismiss that silently does nothing for as long as nothing
  // else rebuilds.
  function dismissRow(id, pointer) {
    // A control dispatched after its row left the projection — its node went
    // with the rebuild that dropped the advisory — has nothing left to hide.
    const row = healthView?.advisories.find((candidate) => candidate.id === id);
    if (!row) return;
    // The second click of a double-click, landing on the Dismiss that slid
    // under the pointer when the first click's rebuild removed its row: not a
    // decision the owner made, so it is ignored (`pointerTaken`).
    if (!pointerTaken(pointer)) return;
    // The control this click leaves focus on is destroyed by that rebuild, along
    // with its row, and the browser's focus fix-up has already dropped focus to
    // <body> by the time the row is gone. Record the hand-off where it happens,
    // exactly as `paintAckRow` does for a control it disables.
    dismissFocusId = id;
    // Signed out there is no account to scope the dismissal to, so nothing is
    // recorded — and nothing is applied on the next render either.
    const uid = accountUid();
    if (uid) dismissals.dismiss(uid, row);
    // Every card repaints from the one report, so the row goes on all of them;
    // only this card owes the focus hand-off.
    renderHealth();
  }

  // Restore one dismissed advisory (#227): `dismissRow`'s opposite, and local
  // in the same way — nothing here reaches the bridge or Firestore, and the
  // store gains no method for it. The record is dropped through the store's
  // own two calls: `read` the account's map, then `replace` it with itself
  // less this id. The rebuild the render below performs puts the row back on
  // every card, through the same paint path a snapshot uses. No record names
  // the row afterwards, so the next report finds nothing to hide it with: a
  // restore is not a pause.
  //
  // The row is read from the live projection by its id — on `hidden`, this
  // time — because a control dispatched after its row left the disclosure
  // (restored from the other card, or re-rated by a report) has nothing left
  // to bring back. A dismissed row exists only under a signed-in account, so
  // there is one to read; `read` and `replace` guard the account themselves.
  // The pointer guard is Dismiss's: a restore slides the next dismissed row's
  // Restore under the pointer exactly as a dismissal slides the next Dismiss.
  function restoreRow(id, pointer) {
    const row = healthView?.hidden.find((candidate) => candidate.id === id);
    if (!row) return;
    if (!pointerTaken(pointer)) return;
    restoreFocusId = id;
    const uid = accountUid();
    const records = dismissals.read(uid);
    dismissals.replace(
      uid,
      Object.fromEntries(Object.entries(records).filter(([key]) => key !== id)),
    );
    renderHealth();
  }

  // Show or hide this card's dismissed panel (#227). The toggle is a
  // disclosure: it announces itself through `aria-expanded` on the button the
  // owner is on, so focus stays there and the panel is simply the next thing
  // in the tab order. It is the one control on the card that changes no fact —
  // the report, the records and every other card are as they were — so its
  // render is this card's open state turning over and nothing else. It shares
  // the pointer guard: a double-tap leaves the panel open, instead of opening
  // it and closing it again inside one gesture.
  function toggleDismissed(pointer) {
    if (!pointerTaken(pointer)) return;
    dismissedOpen = !dismissedOpen;
    renderHealth();
  }

  // Busy and failure, painted onto the control the row already has. Nothing here
  // can change the row's presentation: only the health snapshot does that.
  function paintAckRow(row) {
    const nodes = ackNodes.get(row.id);
    if (!nodes) return;
    const state = acks.state(row.id);
    const control = ackControlState(row, state);
    // The row offered the control when it was built, and one whose
    // `canAcknowledge` has moved is rebuilt rather than repainted, so `show` is
    // true whenever this runs — it still decides, so the paint has one shape.
    nodes.button.hidden = !control.show;
    nodes.button.textContent = control.label;
    // Disabling the control the owner just activated takes their focus with it
    // inside the same click dispatch: a focused element that becomes unfocusable
    // loses focus to the nearest focusable ancestor — <body> here. Record that here,
    // where it happens, because the rebuild that removes the control cannot see it
    // any more (`document.activeElement` is already <body>).
    if (control.disabled && nodes.button === document.activeElement) ackFocusId = row.id;
    nodes.button.disabled = control.disabled;
    nodes.button.setAttribute('aria-label', control.ariaLabel);
    nodes.message.hidden = !control.show || !control.message;
    setText(nodes.message, control.message);
    // The attempt ended without a rebuild (a failure): retire the flag here, so it
    // cannot outlive the attempt it describes.
    if (!state.pending && ackFocusId === row.id) settleAckFocus(control, nodes);
  }

  // The retry end of the hand-off above: an attempt that ends on the row itself —
  // a rejected write, a command settled `failed`, the bounded wait — re-enables
  // the control instead of removing it, so nothing rebuilds and nothing else would
  // ever spend the flag. It is spent here, the moment the attempt is over, and
  // focus settles at the same time: back on the control that came back enabled
  // (the owner's retry target), or the card's title when the row no longer offers
  // one. The shared fell-away test keeps a focus the owner moved somewhere live in
  // the meantime exactly where they put it.
  function settleAckFocus(control, nodes) {
    ackFocusId = null;
    if (!focusFellAway()) return;
    const target = control.show ? nodes.button : $(ids.title);
    target.focus({ preventScroll: true });
  }

  // An acknowledgement attempt on the row `id` has moved or ended: the tracker
  // has changed, so the row — read from the live projection, by id — repaints
  // from the tracker's state. A card that lists no such row paints nothing.
  function repaintRow(id) {
    if (!healthView) return;
    const row = healthView.advisories.find((candidate) => candidate.id === id);
    if (row) paintAckRow(row);
  }

  // The Retry click's half that is the card's own. The flag is for the render
  // that clears the failure, and the copy goes with the click: a retry that
  // fails again must re-write the line, and an unchanged line is no mutation, so
  // nothing would be announced.
  function retry() {
    healthRetryRequested = true;
    setText($(ids.detail), '');
  }

  // Sign-out: the next session starts from the pre-data card. The row maps go
  // with the rows the render that follows removes, and no focus id or retry flag
  // of the ended session may be spent by the next one's first render.
  function reset() {
    healthRetryRequested = false;
    healthSignature = null;
    ackNodes = new Map();
    ackFocusId = null;
    healthView = null;
    // The disclosure goes with the session: a panel the ended session left
    // open starts the next one closed, and no restore flag of the one may be
    // spent by the other's first render.
    dismissedOpen = false;
    dismissedShown = false;
    dismissedSignature = null;
    restoreNodes = new Map();
    restoreFocusId = null;
  }

  // Show or hide this card for `state`, by its host's own policy, and say
  // whether it has just left its screen. Only a host that hides when quiet
  // calls it: the Health tab's card is the record's home, shown in every
  // state, so nothing is ever written to its `hidden`.
  //
  // A hiding host is shown only once the session's first report has arrived
  // and that report is not quiet. Until then the pre-data projection must not
  // show it, whatever a status snapshot paints; an unknown first report does.
  //
  // The reveal unhides before the copy is written, so the polite live region
  // can announce it. The quiet transition hides first, for the mirror reason:
  // the quiet copy written into a shown region would be announced as the card
  // leaves.
  //
  // A focus inside the card goes to the panel at once, on the fact read
  // before the hide rather than through the shared fell-away test. The
  // browser's focus fix-up waits for its next frame: straight after the hide
  // `document.activeElement` still names a control inside the card, the test
  // calls that a live focus, and a frame later it drops to <body> with nothing
  // left to catch it. The read is the whole card, so it covers the title,
  // Retry and every control a row carries, whichever way the card leaves: the
  // Dismiss that empties the list, a snapshot that leaves nothing to list, the
  // recovery its own Retry triggered.
  function place(state) {
    const card = $(ids.card);
    const shown = healthArrived && !healthQuiet(state);
    const left = !shown && !card.hidden;
    const inside = left && card.contains(document.activeElement);
    card.hidden = !shown;
    if (inside) $(focusPanel).focus({ preventScroll: true });
    return left;
  }

  // Write the disclosure for `state` (#227): the count line, the toggle and
  // the panel the toggle owns, and pay any focus they take away. `restored`
  // says the render is a Restore click's — its hand-off, to the row that came
  // back, is `paint`'s, is paid before the title's own hand-off there, and so
  // outranks anything here. What goes back to `paint` is whether this paint
  // hid the toggle under the focus, the one fact of the disclosure that cannot
  // be read after the paint.
  //
  // The count line is a live region that is always in the page and only
  // sometimes says something. That is deliberate: a `role="status"` region
  // that is revealed and written in the same task is not announced by every
  // screen reader, while a change inside one that was already there is
  // (WCAG 4.1.3). So the line is never hidden — empty while nothing is
  // hidden, which takes no space — and its first words are a change. The
  // toggle and the panel are hidden instead: they are controls, and a control
  // that is not there must not be a tab stop.
  //
  // Two hand-offs are owed here, both read before anything moves — for the
  // reason `place` reads before its hide: Chromium's focus fix-up for a
  // hidden ancestor waits a frame, so asked afterwards this would see a live
  // focus and then find <body> a frame later with nothing left to catch it.
  // A snapshot that takes the last hidden row away under the toggle, or under
  // a Restore, leaves the owner on the card's title; a panel closed while a
  // Restore held the focus, with rows still dismissed, leaves it on the toggle
  // — the control that closed it. A card that has just left its screen owes
  // nothing here: `place` has already taken any focus inside it to the panel,
  // so no control of the disclosure holds one now.
  function paintDismissed(state, restored) {
    const line = $(ids.count);
    const toggle = $(ids.toggle);
    const panel = $(ids.dismissed);
    const hidden = state.hidden;
    // The open state lasts only while there is something to show.
    if (!hidden.length) dismissedOpen = false;
    const shown = dismissedOpen;
    const onRestore = dismissedShown && [...restoreNodes.values()].includes(document.activeElement);
    const onToggle = document.activeElement === toggle;
    const signature = hidden
      .map(
        (row) =>
          `${row.id}|${row.presentation}|${row.severity}|${row.name}|${row.seen}|${row.dismissedLabel}`,
      )
      .join(';');
    const rebuilt = signature !== dismissedSignature;
    if (rebuilt) {
      dismissedSignature = signature;
      restoreNodes = new Map();
      // Called by name, not handed to `map`: the suite's no-write pin reads
      // the calls this paint makes, and a callback passed by reference is one
      // it cannot see. The arrow also keeps `map`'s index out of the
      // builder's options.
      panel.replaceChildren(...hidden.map((row) => healthRow(row)));
    }
    panel.hidden = !shown;
    dismissedShown = shown;
    toggle.hidden = hidden.length === 0;
    toggle.setAttribute('aria-expanded', String(shown));
    setText(toggle, shown ? state.disclosure.hide : state.disclosure.show);
    setText(line, state.disclosure.line);

    // A Restore's hand-off is `paint`'s, paid to the row it brought back. What
    // goes back with it is whether this paint hid the toggle under the focus:
    // read above, before anything moved. Chromium drops the focus in the hide
    // itself when it is the focused node that hides (for an ancestor it waits
    // a frame, as `place` records), so there `paint`'s fell-away test already
    // says yes. An engine that drops it in its own time leaves that test
    // reading a live toggle, and the hand-off would stand down — to find
    // <body> a frame later, with nothing left to catch it. On the fact, the
    // row takes the focus either way.
    if (restored) return onToggle && hidden.length === 0;
    if (onToggle && !hidden.length) {
      $(ids.title).focus({ preventScroll: true });
    } else if (onRestore && (rebuilt || !shown)) {
      // A panel that stays open has just had its rows rebuilt under the
      // control, and one that closes keeps the toggle. A paint that rebuilt
      // nothing and closed nothing — the snapshot every heartbeat delivers,
      // changed or not — owes nothing: the Restore the owner is on is still
      // live, and a focus the owner keeps on a live element is never stolen.
      // Without the gate every status write took the focus off that control
      // and put it on the card's title on a timer.
      const target = hidden.length && !shown && !rebuilt ? toggle : $(ids.title);
      target.focus({ preventScroll: true });
    }
  }

  // Write one report on this card. `state` is the projection `renderHealth` took
  // for every host, so two cards can never show two reports.
  function paint(state) {
    // Spend the dismiss intent here, on every render: the click handler sets it
    // and re-renders at once, so a flag read at the top of this function always
    // describes this render. (A signed-out click records nothing and so rebuilds
    // nothing — clearing it here is what keeps that flag from sitting around for
    // an unrelated rebuild to spend.) The restore intent is spent the same way.
    const dismissed = dismissFocusId;
    dismissFocusId = null;
    const restored = restoreFocusId;
    restoreFocusId = null;
    healthView = state;
    const card = $(ids.card);
    const left = hideWhenQuiet && place(state);
    // The hand-offs below land on the card's title — unless the card has just
    // left its screen, when that title is inside the hidden card and the panel
    // takes them instead. (A restore's lands on the row it brought back, which
    // cannot be in a card that just left: a card with a listed row stays.)
    const focusId = left ? focusPanel : ids.title;
    card.setAttribute('data-state', state.state);
    card.setAttribute('data-tone', state.tone);
    setText($(ids.meta), state.meta);
    // The summary is a polite live region: written on every render, so a changed
    // state is a fresh mutation the region can announce, and an unchanged one is
    // a no-op (setText compares first).
    setText($(ids.title), state.title);
    setText($(ids.detail), state.detail);
    const caveat = $(ids.caveat);
    caveat.hidden = !state.caveat;
    setText(caveat, state.caveat);
    // The disclosure is painted before the list, so that a Restore's control is
    // gone by the time the row it brought back is built: the hand-off below
    // then finds the focus fallen away, as every hand-off here does — or is
    // told the toggle was hidden under the focus, which reads as fallen away
    // only once the engine's own fix-up has run.
    const toggleHiddenUnderFocus = paintDismissed(state, restored);
    // The list is shown for the rows this report lists before they are built.
    // The row a Restore brings back is handed its focus as it is built, and
    // nothing inside a hidden list can take a focus: with every row dismissed
    // the list was hidden, because it was empty, so shown only afterwards the
    // hand-off would be a no-op and the focus would stay on <body>. Only the
    // show is early. The hide stays below, after the rebuild and its
    // hand-offs: no frame is painted between the two either way, and a hide
    // written up here would put the two reads that decide the title's hand-off
    // (`heldRow`, `heldControl`) after it — where an engine that dropped a
    // hidden subtree's focus in the hide itself would read <body>, owe nothing,
    // and lose the focus with the row it was on. Read before anything moves,
    // the way `place` reads.
    if (state.advisories.length) $(ids.list).hidden = false;
    // The signature carries everything the row renders — including whether it
    // offers the ack control: the bridge-capability fact can flip beneath an
    // otherwise identical advisory list (a bridge upgraded under this web), and
    // a rebuild is what makes the control appear or disappear (#159). It is
    // taken over the rows that are listed, after dismissals, so a dismissal is
    // itself a signature change: the row a Dismiss removed, and the one a
    // changed advisory brought back — a new severity, or the charger reporting
    // the condition as present or not — each rebuild the list (#205). Whether
    // the charger reports the condition present is not itself in the signature.
    // A row that is not acknowledged renders it — as its Active or Recorded
    // chip, which is in the signature — so a flip there rebuilds. An
    // acknowledged row reads Acknowledged whichever way it stands, so a flip on
    // a row that stays listed and is acknowledged rebuilds nothing — which is
    // why the Dismiss click reads its row from the live projection
    // (`dismissRow`) and not from its node.
    const signature = state.advisories
      .map(
        (row) =>
          `${row.id}|${row.presentation}|${row.severity}|${row.name}|${row.seen}|${row.canAcknowledge}`,
      )
      .join(';');
    if (signature !== healthSignature) {
      healthSignature = signature;
      // A rebuild recreates every row, so a control the owner was on will not
      // survive it — this is the acknowledgement's own success path, where the
      // control disappears because the row now reads Acknowledged, and the
      // dismissal's, where the whole row goes. Four facts say a focus is about
      // to be destroyed: a control that still holds it (`heldControl` — a
      // remote ack, a Dismiss tabbed to, or a control pressed in a browser that
      // keeps its focus), the row itself holding it (`heldRow` — where a
      // restore left it), the control whose disable displaced it (`ackFocusId`,
      // because the browser had already dropped focus to <body> by now — an
      // attempt that ends as a failure retires that flag in `paintAckRow`
      // instead, so one it left here really was in flight), and the Dismiss
      // control its own click just activated (`dismissed`). Any of them hands
      // focus to the card's title — unless the render is itself a Restore's,
      // whose hand-off, to the row it brought back, is paid first, below —
      // under the same fell-away policy the Retry screens use, so focus that
      // is still on a live element is never stolen.
      const list = $(ids.list);
      const heldRow = [...list.children].includes(document.activeElement);
      const heldControl =
        [...ackNodes.values()].some((nodes) => nodes.button === document.activeElement) ||
        [...dismissNodes.values()].includes(document.activeElement);
      const displaced = ackFocusId || dismissed;
      ackFocusId = null;
      ackNodes = new Map();
      dismissNodes = new Map();
      // The row a restore brought back is the one row built focusable, for the
      // hand-off below.
      const back = restored ? state.advisories.findIndex((row) => row.id === restored) : -1;
      const items = state.advisories.map((row, index) =>
        healthRow(row, { focusable: index === back }),
      );
      list.replaceChildren(...items);
      // A Restore hands focus to the row it brought back (#227): the row is
      // where the owner's action went, and reading it is reading what came
      // back. It is paid before the title's hand-off, because one render can
      // owe both: a restore pressed while an acknowledgement is in flight on
      // another row (`displaced`), or — in a browser whose pointer press does
      // not focus a button — with the focus resting on a row, or a listed
      // row's control, that this rebuild takes (`heldRow`, `heldControl`).
      // Those facts describe an earlier moment; the restore is the owner's
      // latest decision. Paid second, the restore found the title already
      // holding the focus — a live element — and stood down. The same
      // fell-away policy: a focus the owner keeps on a live element elsewhere
      // is left alone. The one focus that is neither live nor yet reading as
      // fallen away is a toggle this paint has just hidden; the fact stands in
      // for the test there.
      if (back >= 0 && (toggleHiddenUnderFocus || focusFellAway())) {
        items[back].focus({ preventScroll: true });
      }
      if ((heldRow || heldControl || displaced) && focusFellAway()) {
        $(focusId).focus({ preventScroll: true });
      }
    }
    // Hidden again with the rows built and the hand-offs paid: a report with
    // nothing listed leaves an empty list, and this keeps the space it would
    // take out of the layout in the same task, with no frame between.
    $(ids.list).hidden = state.advisories.length === 0;
    for (const row of state.advisories) paintAckRow(row);
    const retry = $(ids.retry);
    retry.hidden = state.reason !== 'error';
    // Recovery lands on the card the retry refilled, not at the top of the page.
    if (retry.hidden && healthRetryRequested) {
      healthRetryRequested = false;
      focusAfterRetry(retry, focusId);
    }
  }

  const host = { paint, repaintRow, retry, reset };
  hosts.push(host);
  return host;
}
