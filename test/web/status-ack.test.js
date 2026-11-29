import { readFileSync } from 'node:fs';
import { mock, test } from 'node:test';
import assert from 'node:assert/strict';
import { DISMISSALS_KEY, createDismissalStore } from '../../web/js/health-dismissals.js';
import { dateLabel } from '../../web/js/format.js';

// The health card's acknowledgement wiring (#158, PR-6), pinned the repo's way:
// the module-mock-free DOM stub (one element per id, every lookup deferred to
// render time, then a plain `await import` of the real screen). What this can
// see is the control the rows carry, what a click does to it, and where focus
// lands when the control disappears.
//
// The settle semantics themselves are the tracker's, driven without a DOM in
// test/web/health.test.js — the successful click is the snapshot's, not this
// screen's, and the bridge's own failure reason is composed there too. What this
// file adds is that the control the rows carry is the one those states paint. The one path this harness cannot reach is a live Firestore write:
// `firebase.js` keeps `addDoc` unbound until `initFirebase()` runs, so the click
// here reaches the real `ackNotification`, is refused by the unbound SDK, and
// exercises the screen's "couldn't send" arm — a production code path.
//
// The dismissal block at the end (#205) runs on the same harness. It is the one
// place that needs a signed-in account: a record is scoped to one, and
// `firebase.js`'s `auth` binding cannot be handed a user from outside the
// module. `initStatus` takes the account reader for exactly that, and the
// localStorage shim is installed before the screen loads so its store writes
// where these tests can read it back.
//
// The Health tab's card is made here too, by its own screen: the controls are
// driven on either card, since one tracker and one store answer for both.

const focusLog = [];
let activeElement = null;

// When an engine drops the focus of a node that has just been hidden. `at
// once` is in the hide itself: what Chromium 156 does for the focused node
// itself. `deferred` is in the engine's own time, a frame or so later: what
// this harness has always modelled, and what the card's `place()` was written
// against — Chromium behaves that way for a hidden ancestor, and no other
// engine's timing has been observed. A case that turns on the difference runs
// under both, so a hand-off holds whichever way an engine times its fix-up.
// Nothing in the stub reads the clock: `deferred` simply never moves the focus
// for a hide, which is the state the hand-off has to be right about.
let fixup = 'deferred';

function stubElement(tag = '') {
  const classes = new Set();
  const listeners = new Map();
  const attrs = new Map();
  let disabled = false;
  let hidden = false;
  return {
    tag,
    classes,
    listeners,
    attrs,
    classList: {
      add: (name) => classes.add(name),
      remove: (name) => classes.delete(name),
      contains: (name) => classes.has(name),
      toggle(name, on) {
        if (on) classes.add(name);
        else classes.delete(name);
      },
    },
    dataset: {},
    style: { setProperty() {} },
    children: [],
    textContent: '',
    value: '',
    get hidden() {
      return hidden;
    },
    set hidden(value) {
      hidden = Boolean(value);
      if (hidden && fixup === 'at once' && activeElement === this) activeElement = body;
    },
    className: '',
    id: '',
    title: '',
    // The browser's focus fix-up rule, which the real DOM implements: a focused
    // control that becomes unfocusable loses focus to the nearest focusable
    // ancestor — <body> here. Without it this harness would let a disabled button
    // keep focus and hide the click→disable→rebuild timeline the screen exists to
    // handle.
    get disabled() {
      return disabled;
    },
    set disabled(value) {
      disabled = Boolean(value);
      if (disabled && activeElement === this) activeElement = body;
    },
    setAttribute(name, value) {
      attrs.set(name, String(value));
    },
    getAttribute: (name) => (attrs.has(name) ? attrs.get(name) : null),
    replaceChildren(...nodes) {
      this.children = nodes;
    },
    append(...nodes) {
      this.children.push(...nodes);
    },
    addEventListener(type, listener) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(listener);
    },
    focus(options) {
      // Only a node the page renders takes a focus. Nothing inside a `hidden`
      // node is a focusable area, so there `focus()` does nothing: the browser
      // answers <body> before and after, and a hand-off paid into a hidden
      // list is lost (`rendered`, below).
      if (!rendered(this)) return;
      activeElement = this;
      this.focused = options;
      focusLog.push(this.id);
    },
  };
}

const elements = new Map();
const live = new Set();

function element(id) {
  let node = elements.get(id);
  if (!node) {
    node = stubElement();
    node.id = id;
    elements.set(id, node);
    live.add(node);
  }
  return node;
}

const body = stubElement('body');
activeElement = body;

// The cards whose rows the document holds, named as the screens make them
// below. No row control is an id-node — every one is made by `createElement`
// — so what keeps a row, and anything it carries, in the document is its
// place under a card's list, and a rebuild is what takes it out again.
const attached = [];

globalThis.document = {
  body,
  documentElement: { style: { setProperty() {} } },
  getElementById: (id) => element(id),
  createElement: (tag) => stubElement(tag),
  createTextNode: (text) => ({ textContent: text }),
  get activeElement() {
    return activeElement;
  },
  // Whether the document holds `node`: an id-node, or a row or a row's
  // control under a card's two lists. Read afresh on each ask, because a
  // rebuild detaches the rows it replaces. `focusFellAway` reads it to tell a
  // focus the owner keeps on a live element from one left on a node the
  // document no longer contains — the difference between a focus resting on a
  // row and one that row's rebuild has just taken.
  contains: (node) => live.has(node) || attached.some((ids) => holds(ids)(node)),
};

// A localStorage shim over a Map, installed before the screen loads: its
// module-level dismissal store binds to whatever `localStorage` is at that
// moment, as it does in the browser. `sets` counts writes, and `refuse` makes
// each one throw the way a full or private-mode storage does.
const storage = new Map();
const localStorageShim = {
  sets: 0,
  refuse: false,
  getItem: (key) => (storage.has(key) ? storage.get(key) : null),
  setItem(key, value) {
    if (this.refuse) throw new Error('QuotaExceededError');
    this.sets += 1;
    storage.set(key, String(value));
  },
  removeItem: (key) => storage.delete(key),
};
globalThis.localStorage = localStorageShim;

// The signed-in account the card reads — '' until a dismissal case signs one in.
const account = { uid: '' };

const { initStatus, leaveStatus, showHealth, showHealthError, showCommands } =
  await import('../../web/js/screens/status.js');

// The listeners the click cases need are the ones initStatus itself registers.
initStatus({ uid: () => account.uid });

// `contains` for a card stub. The stub has no tree, so a card's nodes are
// named: its own id-nodes, and — recursively — whatever its two lists hold,
// which is where every row control comes from: the advisory list's, and the
// dismissed panel's. Read afresh on each ask, because a rebuild replaces the
// rows.
function holds(ids) {
  return (node) => {
    const held = new Set(Object.values(ids).map(element));
    for (const list of [ids.list, ids.dismissed]) {
      const walk = (parent) => {
        for (const child of parent.children) {
          held.add(child);
          walk(child);
        }
      };
      walk(element(list));
    }
    return held.has(node);
  };
}

// The Status screen's card, by the ids its markup gives it (web/index.html).
const STATUS = {
  card: 'health-card',
  meta: 'health-meta',
  title: 'health-title',
  detail: 'health-detail',
  caveat: 'health-caveat',
  list: 'health-list',
  count: 'health-dismissed-count',
  toggle: 'health-dismissed-toggle',
  dismissed: 'health-dismissed',
  retry: 'health-retry',
};
// It ships hidden: nothing shows it on Status until a report arrives.
element('health-card').hidden = true;
element('health-card').contains = holds(STATUS);

// The Health tab's card: the shipping second host, made by its own screen the
// way the app makes it at boot. It is shown in every state.
const { initHealth } = await import('../../web/js/screens/health.js');
const TAB = {
  card: 'charger-health-card',
  meta: 'charger-health-meta',
  title: 'charger-health-title',
  detail: 'charger-health-detail',
  caveat: 'charger-health-caveat',
  list: 'charger-health-list',
  count: 'charger-health-dismissed-count',
  toggle: 'charger-health-dismissed-toggle',
  dismissed: 'charger-health-dismissed',
  retry: 'charger-health-retry',
};
initHealth();
const tabRows = () => element(TAB.list).children;
// Both cards' rows are the document's from here on.
attached.push(STATUS, TAB);

// Whether the page renders `node`, which is what lets it take a focus: an
// element is a focusable area only while it is being rendered, and nothing
// inside a `hidden` node is. The stub has no tree, so the ancestors are the
// ones `holds` names — a card's own id-nodes, and under a card its two lists,
// where every row and row control lives. The case this exists for: a row a
// Restore brings back while the list is still `hidden` from an all-dismissed
// paint. No browser can focus it there, and before this rule neither could the
// stub tell that hand-off from a working one.
function rendered(node) {
  if (node.hidden) return false;
  for (const ids of attached) {
    if (Object.values(ids).includes(node.id)) return !element(ids.card).hidden;
    for (const key of ['list', 'dismissed']) {
      const under = (parent) => parent === node || parent.children.some(under);
      if (under(element(ids[key]))) {
        return !element(ids.card).hidden && !element(ids[key]).hidden;
      }
    }
  }
  return true;
}

const at = (year, month, day) => Math.floor(new Date(year, month - 1, day, 12).getTime() / 1000);

// A live, complete report with one recorded advisory (the shape on this charger
// once both gates are reported). `ack_command: true` is the current bridge's
// capability fact (#186); the deploy-skew shape (no fact) has its own test.
function doc(overrides = {}) {
  return {
    reachable: true,
    source: 'http',
    checked_at: Date.now() / 1000 - 60,
    gates: { settings_known: true, relay_health_known: true },
    counters: { nogndcount: 7, gfcicount: 0, stuckcount: 0 },
    advisories: [
      {
        id: 'fault.no_ground',
        category: 'fault',
        severity: 'critical',
        firmware_sticky: false,
        acked: false,
        first_seen: at(2026, 11, 8),
        last_seen: Date.now() / 1000,
        classification: 'historical',
        corroborated: false,
        counter_token: 7,
        first_observed: at(2026, 11, 13),
      },
    ],
    alerted: {},
    acks: {},
    ack_command: true,
    ...overrides,
  };
}

// A second advisory, so a case can dismiss one row and watch another.
const GROUND = {
  id: 'safety.ground_check',
  category: 'safety',
  severity: 'warning',
  firmware_sticky: false,
  acked: false,
  first_seen: at(2026, 11, 1),
  last_seen: Date.now() / 1000,
  classification: 'historical',
  corroborated: false,
  counter_token: 0,
  first_observed: at(2026, 11, 1),
};

const rows = () => element('health-list').children;
const rowOf = () => rows()[0];
// Every row's third child is its action line: head, meta, actions (#205 — the
// Dismiss control made it unconditional). It holds the Dismiss button, and on a
// row the bridge can acknowledge the Acknowledge button and its failure line.
const actionsOf = (row) => row.children[2] || null;
const actionChildren = (row) => (actionsOf(row) || { children: [] }).children;
const buttonsOf = (row) => actionChildren(row).filter((node) => node.tag === 'button');
// The two controls, told apart by the Dismiss button's variant class.
const dismissOf = (row) =>
  buttonsOf(row).find((node) => String(node.className).split(/\s+/).includes('ghost')) || null;
const ackOf = (row) =>
  buttonsOf(row).find((node) => !String(node.className).split(/\s+/).includes('ghost')) || null;
const messageOf = (row) => actionChildren(row).find((node) => node.tag === 'p') || null;
const labels = () => rows().flatMap((row) => buttonsOf(row).map((button) => button.textContent));
const chipOf = (row, className) =>
  row.children[0].children.find((node) => String(node.className).split(/\s+/).includes(className));

// A macrotask turn: the click's write settles off the microtask queue.
const flush = () => new Promise((resolve) => setImmediate(resolve));

// An activation of a control. A keyboard one by default — the `click` a
// focused button fires, which carries no click count; a pointer click passes
// its own event, that count being what tells the two apart.
const click = (button, event = { detail: 0 }) => {
  for (const listener of button.listeners.get('click') || []) listener(event);
};

test('an unacknowledged row offers one real button that names its advisory', () => {
  showHealth(doc());
  const row = rowOf();
  const button = ackOf(row);

  assert.equal(button.tag, 'button');
  assert.equal(button.type, 'button');
  assert.equal(button.textContent, 'Acknowledge');
  assert.equal(button.getAttribute('aria-label'), 'Acknowledge No ground');
  assert.equal(button.disabled, false);
  // The failure line is its own polite region and starts empty.
  const message = messageOf(row);
  assert.equal(message.getAttribute('role'), 'status');
  assert.equal(message.hidden, true);
  assert.equal(message.textContent, '');
  // The row still carries the three facts unaltered.
  assert.equal(chipOf(row, 'health-state').textContent, 'Recorded');
  assert.equal(chipOf(row, 'health-severity').textContent, 'Critical');
});

test('a click goes busy and disables the control, so a second one cannot repeat it', () => {
  showHealth(doc());
  const row = rowOf();
  const button = ackOf(row);

  click(button);
  // Synchronously, before the write has an answer: busy, disabled, announced.
  assert.equal(button.textContent, 'Acknowledging…');
  assert.equal(button.disabled, true);
  assert.equal(button.getAttribute('aria-label'), 'Acknowledging No ground');
  // The row is not acknowledged while the command is only in flight.
  assert.equal(chipOf(row, 'health-state').textContent, 'Recorded');

  // A second dispatch (a double click, a held Enter) changes nothing.
  click(button);
  assert.equal(button.textContent, 'Acknowledging…');
  assert.equal(button.disabled, true);
});

test('a write that cannot leave says so and leaves the row unacknowledged', async () => {
  showHealth(doc());
  const row = rowOf();
  const button = ackOf(row);
  click(button);
  await flush();

  // The node is the same one — busy and failure repaint in place.
  assert.equal(rowOf(), row);
  const message = messageOf(row);
  assert.equal(message.hidden, false);
  assert.equal(message.textContent, 'Couldn’t send — check your connection and try again.');
  // Back to idle, ready for another try — and still recorded, never acknowledged.
  assert.equal(button.textContent, 'Acknowledge');
  assert.equal(button.disabled, false);
  assert.equal(chipOf(row, 'health-state').textContent, 'Recorded');
  assert.equal(element('health-title').textContent, '1 recorded advisory');
});

test('acknowledging from the control hands focus to the card, not to <body>', () => {
  showHealth(doc());
  const row = rowOf();
  const button = ackOf(row);
  // The owner activates the control: focus is on it when the click runs, and the
  // synchronous disable takes it away inside that same dispatch (the stub models
  // the browser's focus fix-up rule). The success snapshot lands seconds later,
  // so `document.activeElement` is already <body> by then.
  button.focus({ preventScroll: true });
  assert.equal(document.activeElement, button);
  click(button);
  assert.equal(document.activeElement, body, 'the disable displaced the focus');

  showHealth(doc({ acks: { 'fault.no_ground': at(2026, 11, 16) } }));

  const acked = rowOf();
  assert.equal(acked.getAttribute('data-presentation'), 'acknowledged');
  assert.equal(chipOf(acked, 'health-state').textContent, 'Acknowledged');
  assert.equal(ackOf(acked), null, 'no Acknowledge control remains on an acknowledged row');
  // The row itself can still be dismissed (#205): that control is not the one
  // the acknowledgement retires.
  assert.equal(dismissOf(acked).textContent, 'Dismiss');
  // Focus did not stay on <body>: it moved to the card title the live region
  // announces, even though the browser had already dropped it at click time.
  assert.equal(focusLog.at(-1), 'health-title');
  assert.deepEqual(element('health-title').focused, { preventScroll: true });
});

test('a control the owner tabbed to hands focus over when a remote ack removes it', () => {
  showHealth(doc());
  const button = ackOf(rowOf());
  // Never pressed: the acknowledgement came from elsewhere, so nothing disabled
  // the control and it still holds focus when the snapshot rebuilds the list.
  button.focus({ preventScroll: true });
  assert.equal(document.activeElement, button);

  showHealth(doc({ acks: { 'fault.no_ground': at(2026, 11, 16) } }));

  assert.equal(ackOf(rowOf()), null);
  assert.equal(focusLog.at(-1), 'health-title');
});

test('a rebuild leaves focus alone when the owner has moved to another control', () => {
  showHealth(doc());
  const button = ackOf(rowOf());
  button.focus({ preventScroll: true });
  click(button);
  // The disable dropped focus to <body>; the owner went back to the charger
  // controls while the acknowledgement was still in flight.
  const elsewhere = element('pause');
  elsewhere.focus({ preventScroll: true });
  focusLog.length = 0;

  showHealth(doc({ acks: { 'fault.no_ground': at(2026, 11, 16) } }));

  assert.equal(document.activeElement, elsewhere, 'focus stays where the owner put it');
  assert.deepEqual(focusLog, [], 'no hand-off steals a live focus');
});

test('a failed attempt puts focus back on the control that came back', async () => {
  showHealth(doc());
  const row = rowOf();
  const button = ackOf(row);
  button.focus({ preventScroll: true });
  click(button);
  // The disable displaced focus synchronously, exactly as on the success path.
  assert.equal(document.activeElement, body);

  // Here the write itself is refused (the SDK is unbound), so the attempt ends
  // on the row: the control repaints enabled, under the reason.
  await flush();

  assert.equal(button.disabled, false);
  assert.equal(messageOf(row).hidden, false);
  // Focus went back to the retry target instead of being left on <body>.
  assert.equal(document.activeElement, button);
  assert.deepEqual(button.focused, { preventScroll: true });
});

test('a failed attempt leaves focus alone when the owner has moved to another control', async () => {
  showHealth(doc());
  const row = rowOf();
  const button = ackOf(row);
  button.focus({ preventScroll: true });
  click(button);
  // The disable dropped focus to <body>; while the write is still out the owner
  // went back to the charger controls, exactly as on the rebuild path above.
  const elsewhere = element('pause');
  elsewhere.focus({ preventScroll: true });
  focusLog.length = 0;

  // The write is then refused, so the attempt ends on the row: the control
  // repaints enabled and the reason appears, but the settle must not pull focus
  // off the live control the owner is on.
  await flush();

  assert.equal(button.disabled, false);
  assert.equal(messageOf(row).hidden, false);
  assert.equal(document.activeElement, elsewhere, 'focus stays where the owner put it');
  assert.deepEqual(focusLog, [], 'the settle steals no live focus');
});

test('a failed attempt leaves no flag for a later rebuild to spend', async () => {
  showHealth(doc());
  const button = ackOf(rowOf());
  button.focus({ preventScroll: true });
  click(button);
  await flush();
  assert.equal(button.disabled, false);

  // The owner gave up on the retry and clicked the card's text: focus fell to
  // <body>, so nothing in the list is holding it any more.
  body.focus({ preventScroll: true });
  focusLog.length = 0;

  // An unrelated health update rebuilds the list. Nothing the owner was on is
  // going away, so focus stays where it is; the finished attempt's flag must not
  // pull it to the card title.
  showHealth(doc({ advisories: [...doc().advisories, GROUND] }));

  assert.equal(rows().length, 2, 'the unrelated advisory did rebuild the list');
  assert.equal(document.activeElement, body);
  assert.deepEqual(focusLog, [], 'a finished attempt owns no focus hand-off');
});

test('an already acknowledged advisory and unknown health offer no Acknowledge control', () => {
  showHealth(doc({ acks: { 'fault.no_ground': at(2026, 11, 16) } }));
  assert.equal(ackOf(rowOf()), null);
  assert.equal(messageOf(rowOf()), null, 'nothing left to mute, so no failure line either');

  showHealth(doc({ advisories: [{ ...doc().advisories[0], acked: true }], acks: {} }));
  assert.equal(ackOf(rowOf()), null);

  // Health unknown lists nothing, so there is no row and no control of any kind.
  showHealth(null);
  assert.deepEqual(rows(), []);
  assert.equal(element('health-card').getAttribute('data-state'), 'unknown');
});

test('an older bridge’s document offers no ack control', () => {
  // Deploy skew (#159): a web deploy ahead of its bridge reads a document
  // with no `ack_command` — the control this screen paints would write a
  // command that bridge cannot perform, so the row renders without it.
  // The advisory itself still lists: the report is as good as ever.
  const legacy = doc();
  delete legacy.ack_command;
  showHealth(legacy);
  assert.equal(rows().length, 1);
  // Dismiss alone on the action line — no Acknowledge button, no failure line.
  assert.deepEqual(actionChildren(rowOf()), [dismissOf(rowOf())]);
  assert.equal(ackOf(rowOf()), null);

  // The bridge is then upgraded and the fact arrives on an otherwise
  // identical list: the row must rebuild so the control appears — the
  // rebuild signature carries the capability, not just the advisory facts.
  showHealth(doc());
  assert.notEqual(ackOf(rowOf()), null);

  // And the reverse skew — the fact hand-deleted in the console (A.8) or
  // the bridge rolled back: the same rebuild must remove the control
  // again; the gate is symmetric.
  showHealth(legacy);
  assert.equal(rows().length, 1);
  assert.deepEqual(actionChildren(rowOf()), [dismissOf(rowOf())]);
  assert.equal(ackOf(rowOf()), null);
});

test('sign-out teardown leaves no control or focus behind', () => {
  showHealth(doc());
  assert.notEqual(ackOf(rowOf()), null);
  leaveStatus();
  assert.deepEqual(rows(), []);
  assert.equal(element('health-title').textContent, 'Health unknown');
});

// ---------- dismissal (#205) ----------
//
// The row's other control, on the same harness. Each case signs an account in
// and starts from an empty store: a record is scoped to an account, and the
// screen's store is module state. Clearing the store does reset an account an
// earlier case dismissed under — the store reads storage again once storage
// has taken a write — but never an account whose write was refused: that copy
// is the page's for life, which is the session-only hide. Each sign-in
// therefore starts a fresh account. What a record hides and when it is
// retired is health.js's (test/web/health.test.js); here it is that the
// control, the click, the focus hand-off and the persistence are wired the way
// those rules assume.

// Named accounts for the one case that changes account inside itself.
const OWNER = 'uid-owner';
const OTHER = 'uid-other';

// What the next page load would read, exactly as the store wrote it.
const stored = () => JSON.parse(storage.get(DISMISSALS_KEY) ?? 'null');
const twoRows = () => doc({ advisories: [...doc().advisories, GROUND] });

let accounts = 0;

// Sign in as `uid` (a fresh account by default) with an empty store and the
// card in its pre-data state; sign back out when the case ends. Returns the
// account.
function signIn(t, uid = `uid-case-${++accounts}`) {
  account.uid = uid;
  storage.clear();
  localStorageShim.refuse = false;
  localStorageShim.sets = 0;
  focusLog.length = 0;
  leaveStatus();
  showHealth(doc());
  t.after(() => {
    account.uid = '';
  });
  return uid;
}

// Change account without touching the store, the way a sign-out followed by a
// sign-in in the same page does.
function switchTo(uid) {
  account.uid = uid;
  leaveStatus();
  showHealth(doc());
}

test('every row offers Dismiss: with the capability fact, without it, and once acknowledged', (t) => {
  signIn(t);
  const row = rowOf();
  const dismiss = dismissOf(row);
  const ack = ackOf(row);

  // One action line: Dismiss first, then the ack control and its failure line.
  assert.equal(actionsOf(row).className, 'health-actions');
  assert.deepEqual(actionChildren(row), [dismiss, ack, messageOf(row)]);
  assert.equal(dismiss.tag, 'button');
  assert.equal(dismiss.type, 'button');
  assert.equal(dismiss.textContent, 'Dismiss');
  assert.equal(dismiss.getAttribute('aria-label'), 'Dismiss No ground');
  assert.equal(dismiss.disabled, false);
  // The three facts sit beside it, unaltered.
  assert.equal(chipOf(row, 'health-state').textContent, 'Recorded');
  assert.equal(chipOf(row, 'health-severity').textContent, 'Critical');

  // An older bridge's document: the capability gates Acknowledge only.
  const legacy = doc();
  delete legacy.ack_command;
  showHealth(legacy);
  assert.deepEqual(actionChildren(rowOf()), [dismissOf(rowOf())]);
  assert.equal(dismissOf(rowOf()).getAttribute('aria-label'), 'Dismiss No ground');

  // Acknowledged: nothing left to mute, and still dismissible.
  showHealth(doc({ acks: { 'fault.no_ground': at(2026, 11, 16) } }));
  assert.equal(rowOf().getAttribute('data-presentation'), 'acknowledged');
  assert.deepEqual(actionChildren(rowOf()), [dismissOf(rowOf())]);

  // Active — a live, corroborated condition — is dismissible like the rest,
  // and its Dismiss empties the card exactly as a record's does.
  showHealth(
    doc({ advisories: [{ ...doc().advisories[0], classification: 'active', corroborated: true }] }),
  );
  assert.equal(rowOf().getAttribute('data-presentation'), 'active');
  assert.equal(element('health-card').getAttribute('data-tone'), 'err');
  assert.deepEqual(actionChildren(rowOf()), [
    dismissOf(rowOf()),
    ackOf(rowOf()),
    messageOf(rowOf()),
  ]);
  click(dismissOf(rowOf()));
  assert.deepEqual(rows(), []);
  assert.equal(element('health-card').getAttribute('data-tone'), 'muted');
  // The emptied list is no longer read as "the charger lists none" (#227):
  // the row is hidden, and the summary says so.
  assert.equal(element('health-title').textContent, '1 dismissed advisory');
});

test('activating Dismiss removes the row at once, and the last one empties the card', (t) => {
  signIn(t);
  click(dismissOf(rowOf()));

  assert.deepEqual(rows(), []);
  assert.equal(element('health-list').hidden, true);
  // The list is empty and the report is as quiet as an empty one — `state`
  // and tone are that report's — but the card does not read as "the charger
  // lists none" (#227): the summary counts the row that was dismissed.
  assert.equal(element('health-title').textContent, '1 dismissed advisory');
  assert.equal(
    element('health-detail').textContent,
    'Dismissed on this device, hidden until you restore them or the charger reports them differently.',
  );
  assert.equal(element('health-card').getAttribute('data-state'), 'none');
  assert.equal(element('health-card').getAttribute('data-tone'), 'muted');

  // Two rows, as a fresh account: the other stays, and the summary counts what
  // is left.
  signIn(t, 'uid-second-case');
  showHealth(twoRows());
  assert.equal(rows().length, 2);
  const [first, second] = rows();
  click(dismissOf(second));

  // The dismissal changed the signature beneath the same advisory list, so the
  // list rebuilt: the survivor is a new node, not the one that was there.
  assert.equal(rows().length, 1);
  assert.notEqual(rowOf(), first);
  assert.equal(chipOf(rowOf(), 'health-name').textContent, 'No ground');
  assert.equal(element('health-title').textContent, '1 recorded advisory');

  // And the last one empties the card the same way.
  click(dismissOf(rowOf()));
  assert.deepEqual(rows(), []);
  assert.equal(element('health-list').hidden, true);
  assert.equal(element('health-title').textContent, '2 dismissed advisories');
});

test('dismissing from the control hands focus to the card, never to <body>', (t) => {
  // Two rows, so one is left and the card stays on Status: what happens to the
  // focus when the last row goes is the next cases.
  signIn(t);
  showHealth(twoRows());
  const dismiss = dismissOf(rowOf());
  // Keyboard activation: focus is on the control when the click runs, and the
  // rebuild that follows destroys it with its row.
  dismiss.focus({ preventScroll: true });
  assert.equal(document.activeElement, dismiss);

  click(dismiss);

  // The same target the Acknowledge flow hands focus to, the live region that
  // has just announced the shorter list.
  assert.equal(focusLog.at(-1), 'health-title');
  assert.equal(document.activeElement, element('health-title'));
  assert.deepEqual(element('health-title').focused, { preventScroll: true });
  assert.notEqual(document.activeElement, body);
});

test('a Dismiss activated with nothing focused does not leave focus on <body>', (t) => {
  // A mouse click in a browser that does not focus buttons: the control never
  // held focus, so only the click's own record of what it activated can owe
  // the hand-off. Two rows, so the card stays to take it.
  signIn(t);
  showHealth(twoRows());
  // Nothing focused, established rather than assumed: an earlier case may have
  // left focus on the card title.
  body.focus({ preventScroll: true });
  focusLog.length = 0;
  assert.equal(document.activeElement, body);

  click(dismissOf(rowOf()));

  assert.equal(document.activeElement, element('health-title'));
  assert.deepEqual(focusLog, ['health-title']);
});

test('dismissing the last row takes the card off Status, and a focus that was in it to the panel', (t) => {
  signIn(t);
  const dismiss = dismissOf(rowOf());
  dismiss.focus({ preventScroll: true });
  assert.equal(document.activeElement, dismiss);

  click(dismiss);

  assert.equal(element('health-card').hidden, true, 'nothing left to list, so the card leaves');
  // A complete report with every row dismissed is quiet — `state: 'none'` — so
  // it is hidden with the quiet copy; but that copy is no longer "the charger
  // lists none" (#227). The title is inside the card that just hid, so it is never the target.
  assert.equal(element('health-title').textContent, '1 dismissed advisory');
  assert.equal(focusLog.at(-1), 'panel-status');
  assert.equal(document.activeElement, element('panel-status'));
  assert.deepEqual(element('panel-status').focused, { preventScroll: true });
  assert.notEqual(document.activeElement, body);
  // The Health tab's card keeps the report: all-dismissed, and saying so. The
  // disclosure lives there (D9b) — the count line and the toggle, pinned in
  // the disclosure block below.
  assert.equal(element('charger-health-card').hidden, false);
  assert.equal(element('charger-health-title').textContent, '1 dismissed advisory');
  assert.equal(element('charger-health-card').getAttribute('data-state'), 'none');
});

test('a Dismiss with nothing focused is still owed a hand-off when the card leaves: the panel, never <body>', (t) => {
  signIn(t);
  body.focus({ preventScroll: true });
  focusLog.length = 0;

  click(dismissOf(rowOf()));

  assert.equal(element('health-card').hidden, true);
  assert.deepEqual(focusLog, ['panel-status']);
  assert.equal(document.activeElement, element('panel-status'));

  // A focus the owner keeps on a live control is another matter: the card
  // leaves and takes nothing.
  signIn(t, 'uid-live-focus');
  const elsewhere = element('pause');
  elsewhere.focus({ preventScroll: true });
  focusLog.length = 0;
  click(dismissOf(rowOf()));
  assert.equal(element('health-card').hidden, true);
  assert.deepEqual(focusLog, []);
  assert.equal(document.activeElement, elsewhere);
});

test('Acknowledge on the Health tab’s card behaves as on the Status card’s, and lands on its own title', async (t) => {
  signIn(t);
  showHealth(twoRows());
  const onTab = ackOf(tabRows()[0]);
  const onStatus = ackOf(rowOf());

  // Started from the tab's card, with the owner's focus on that control. One
  // attempt, painted on the control both cards carry for that row.
  onTab.focus({ preventScroll: true });
  click(onTab);
  for (const button of [onTab, onStatus]) {
    assert.equal(button.textContent, 'Acknowledging…');
    assert.equal(button.disabled, true);
  }

  // The write is refused, so the attempt ends on the row: both controls come
  // back enabled under the reason, and focus returns to the one the owner
  // activated — the tab card's, not the Status card's.
  await flush();
  for (const button of [onTab, onStatus]) {
    assert.equal(button.disabled, false);
    assert.equal(button.textContent, 'Acknowledge');
  }
  assert.equal(document.activeElement, onTab);

  // The success path from the same card: both cards rebuild without the
  // control, and focus lands on the title of the card the acknowledgement was
  // started from — never on <body>, and never on the other card.
  click(onTab);
  assert.equal(document.activeElement, body, 'the disable displaced the focus');
  showHealth(doc({ acks: { 'fault.no_ground': at(2026, 11, 16) } }));
  for (const ids of [STATUS, TAB]) {
    assert.equal(element(ids.list).children[0].getAttribute('data-presentation'), 'acknowledged');
    assert.equal(ackOf(element(ids.list).children[0]), null);
    assert.equal(dismissOf(element(ids.list).children[0]).textContent, 'Dismiss');
  }
  assert.equal(focusLog.at(-1), 'charger-health-title');
  assert.equal(document.activeElement, element('charger-health-title'));
  assert.equal(focusLog.includes('health-title'), false, 'the Status card took nothing');
  assert.notEqual(document.activeElement, body);
});

test('Dismiss on the Health tab’s card hides the row on both, and keeps its focus on that card', (t) => {
  const uid = signIn(t);
  showHealth(twoRows());
  const named = (ids) =>
    element(ids.list).children.map((row) => chipOf(row, 'health-name').textContent);

  // One row, from the tab's card, with the focus on its control.
  const dismiss = dismissOf(tabRows()[0]);
  dismiss.focus({ preventScroll: true });
  click(dismiss);
  assert.deepEqual(named(TAB), ['Ground check']);
  assert.deepEqual(named(STATUS), ['Ground check'], 'hidden on the Status card too');
  assert.deepEqual(Object.keys(stored()[uid]), ['fault.no_ground']);
  // The hand-off went to the card the owner dismissed from.
  assert.equal(focusLog.at(-1), 'charger-health-title');
  assert.equal(document.activeElement, element('charger-health-title'));
  assert.notEqual(document.activeElement, body);

  // The last row, from the same card: it stays, and keeps the focus. The
  // Status card, with nothing left to list, leaves — and moves nothing, since
  // no focus was in it. This card's summary says what became of the two rows.
  dismissOf(tabRows()[0]).focus({ preventScroll: true });
  click(dismissOf(tabRows()[0]));
  assert.deepEqual(tabRows(), []);
  assert.equal(element('charger-health-card').hidden, false);
  assert.equal(element('charger-health-title').textContent, '2 dismissed advisories');
  assert.equal(element('health-card').hidden, true);
  assert.deepEqual(rows(), []);
  assert.equal(focusLog.at(-1), 'charger-health-title');
  assert.equal(document.activeElement, element('charger-health-title'));
});

test('a Dismiss control the owner tabbed to hands focus over when a remote change rebuilds', (t) => {
  signIn(t);
  const dismiss = dismissOf(rowOf());
  // Never pressed: the acknowledgement came from elsewhere, so nothing disabled
  // the control and it still holds focus when the snapshot rebuilds the list.
  dismiss.focus({ preventScroll: true });
  assert.equal(document.activeElement, dismiss);

  showHealth(doc({ acks: { 'fault.no_ground': at(2026, 11, 16) } }));

  assert.equal(focusLog.at(-1), 'health-title');
});

test('a rebuild leaves focus alone when the owner moved off a Dismiss control', (t) => {
  signIn(t);
  dismissOf(rowOf()).focus({ preventScroll: true });
  const elsewhere = element('pause');
  elsewhere.focus({ preventScroll: true });
  focusLog.length = 0;

  showHealth(doc({ acks: { 'fault.no_ground': at(2026, 11, 16) } }));

  assert.equal(document.activeElement, elsewhere, 'focus stays where the owner put it');
  assert.deepEqual(focusLog, [], 'no hand-off steals a live focus');
});

test('a spent Dismiss leaves no flag for a later rebuild to spend', (t) => {
  signIn(t);
  // Nothing is focused when the owner activates Dismiss — a mouse click in a
  // browser that does not focus buttons — so the hand-off the click owes is
  // paid by the rebuild the click itself triggers. The last row went, so the
  // card left Status, and the hand-off landed on the panel in its place.
  body.focus({ preventScroll: true });
  click(dismissOf(rowOf()));
  assert.equal(document.activeElement, element('panel-status'));

  // The owner then clicked the card's text: focus fell to <body>, so nothing
  // in the list is holding it any more.
  body.focus({ preventScroll: true });
  focusLog.length = 0;

  // An unrelated health update rebuilds the list. Nothing the owner was on is
  // going away, so focus stays where it is; the spent dismissal's flag must
  // not pull it to the card title a second time.
  showHealth(doc({ advisories: [...doc().advisories, GROUND] }));

  assert.equal(rows().length, 1, 'only the new advisory is listed');
  assert.equal(chipOf(rowOf(), 'health-name').textContent, 'Ground check');
  assert.equal(document.activeElement, body);
  assert.deepEqual(focusLog, [], 'a spent dismissal owns no focus hand-off');
});

test('the record is persisted under the signed-in account, and a steady report writes nothing', (t) => {
  const uid = signIn(t);
  const before = Date.now();
  click(dismissOf(rowOf()));

  const record = stored()?.[uid]?.['fault.no_ground'];
  assert.deepEqual(Object.keys(stored()), [uid]);
  assert.equal(record.severity, 'critical');
  assert.ok(
    Number.isFinite(record.dismissedAt) && record.dismissedAt >= before,
    'the record is stamped at the click',
  );
  // What a later page load reads: a fresh store over the same storage.
  assert.deepEqual(createDismissalStore({ storage: localStorageShim }).read(uid), {
    'fault.no_ground': record,
  });

  // Steady state: the same report again, and one with only its stamp moved,
  // cost no storage write — and the row stays hidden.
  const sets = localStorageShim.sets;
  showHealth(doc());
  showHealth(doc({ checked_at: Date.now() / 1000 - 5 }));
  assert.deepEqual(rows(), []);
  assert.equal(localStorageShim.sets, sets);
});

test('a record an earlier page load wrote is applied on this one', (t) => {
  // The reload case: a record only storage knows about, which no store in
  // this page has committed.
  const EARLIER = 'uid-earlier-page';
  signIn(t, EARLIER);
  assert.equal(rows().length, 1, 'nothing stored: the row lists');

  storage.set(
    DISMISSALS_KEY,
    JSON.stringify({
      [EARLIER]: {
        'fault.no_ground': {
          severity: 'critical',
          dismissedAt: 1794876000000,
          reportedPresent: false,
        },
      },
    }),
  );
  showHealth(doc());

  assert.deepEqual(rows(), []);
  assert.equal(element('health-title').textContent, '1 dismissed advisory');
});

test('dismissals are scoped per account', (t) => {
  signIn(t, OWNER);
  click(dismissOf(rowOf()));
  assert.deepEqual(Object.keys(stored()), [OWNER]);

  // Another allowlisted account in the same browser sees the row…
  switchTo(OTHER);
  assert.equal(rows().length, 1);
  // …and gets its own independent Dismiss state.
  click(dismissOf(rowOf()));
  assert.deepEqual(Object.keys(stored()).sort(), [OTHER, OWNER]);

  // Signed out, no record is applied and none can be written: there is no
  // account to scope a dismissal to.
  switchTo('');
  assert.equal(rows().length, 1);
  click(dismissOf(rowOf()));
  assert.equal(rows().length, 1);
  assert.deepEqual(Object.keys(stored()).sort(), [OTHER, OWNER]);

  // Back as the first account: still hidden, with nothing done again.
  switchTo(OWNER);
  assert.deepEqual(rows(), []);
  assert.equal(element('health-title').textContent, '1 dismissed advisory');
});

test('dismissing a row starts no acknowledgement and leaves the other rows alone', async (t) => {
  signIn(t);
  showHealth(twoRows());
  const [gone] = rows();
  assert.equal(chipOf(gone, 'health-name').textContent, 'No ground');
  assert.equal(ackOf(rows()[1]).textContent, 'Acknowledge');

  click(dismissOf(gone));
  // A macrotask turn: an attempt that had started would by now be busy, or
  // have been refused by the unbound SDK and painted its reason.
  await flush();

  // The other row rebuilt — a rebuild recreates every row — and is still
  // Ground check, with its Acknowledge control in the idle state it was in: no
  // attempt was started on its behalf, and none was painted on it.
  assert.equal(rows().length, 1);
  assert.equal(chipOf(rowOf(), 'health-name').textContent, 'Ground check');
  const ack = ackOf(rowOf());
  assert.equal(ack.textContent, 'Acknowledge');
  assert.equal(ack.getAttribute('aria-label'), 'Acknowledge Ground check');
  assert.equal(ack.disabled, false);
  assert.equal(messageOf(rowOf()).hidden, true);
  assert.equal(messageOf(rowOf()).textContent, '');
  assert.equal(labels().includes('Acknowledging…'), false);
  // The shared command feedback line stays silent too: a Dismiss wired through
  // the screen's own `send` would report its refusal here.
  assert.equal(element('feedback').className, 'feedback');
  assert.equal(element('feedback').textContent, '');
  // The survivor's own Dismiss control is wired once and still live.
  assert.equal(dismissOf(rowOf()).listeners.get('click').length, 1);
  click(dismissOf(rowOf()));
  assert.deepEqual(rows(), []);
});

test('a signed-out Dismiss starts no acknowledgement on the row it was aimed at', async () => {
  // Signed out there is no account to scope a record to, so the row stays
  // listed — and with it the row's own Acknowledge control, which the case
  // above cannot watch: there the dismissed row is gone before anything could
  // be painted on it, and the click's own render ends an attempt started on it
  // without a trace. Here one would show at once — busy and disabled — and
  // again once the unbound SDK's refusal lands, as a reason line.
  switchTo('');
  const row = rowOf();
  const ack = ackOf(row);
  assert.equal(ack.textContent, 'Acknowledge');

  click(dismissOf(row));

  // Nothing is recorded, and the card is exactly as it was: the same row, not
  // rebuilt, its control idle.
  assert.equal(rows().length, 1, 'signed out, the row stays');
  assert.equal(rowOf(), row, 'nothing changed, so no rebuild');
  assert.equal(ackOf(row), ack);
  assert.equal(ack.textContent, 'Acknowledge');
  assert.equal(ack.getAttribute('aria-label'), 'Acknowledge No ground');
  assert.equal(ack.disabled, false);
  assert.equal(messageOf(row).hidden, true);

  // A macrotask on, an attempt's refusal would have been painted.
  await flush();
  assert.equal(ack.textContent, 'Acknowledge');
  assert.equal(ack.disabled, false);
  assert.equal(messageOf(row).hidden, true);
  assert.equal(messageOf(row).textContent, '');
});

// The calls a stretch of the screen makes, by the names it calls them through.
// Comments on lines of their own are dropped first, so a pin reads the code: a
// trailing comment or a string literal can only add a name the pin lacks,
// never hide one. A keyword's parenthesis is always spaced (`if (pointer)`)
// and a call's never is, so a condition is not read as a call.
const codeOnly = (code) => code.replace(/^\s*\/\/.*$/gm, '');
const callsIn = (code) => [...code.matchAll(/([\w$]+(?:\.[\w$]+)*)(?:\?\.)?\(/g)].map((m) => m[1]);
// A tagged template is a call too, and the one `callsIn` cannot see: it has no
// parenthesis. Nothing here detects a tag by what precedes a backtick — such a
// rule both misses a non-ASCII tag (`送\`x!\``) and refuses a template literal
// that follows a keyword (`return \`…\``) — so the backtick itself is counted
// instead: a tag always brings one, and the only pinned units that write a
// template literal at all are the two that build a row signature, each with the
// one literal, opened under the arrow that builds it. Anywhere else a backtick
// is a failure, whatever the tag is spelt with.
// Where a line of `source` begins with `text`, as the index of the newline
// before it, or -1. A pin slices a function from its declaration, and the
// first occurrence of one in a file can be a comment quoting it: the slice
// would then run from that comment to whichever brace closes at the indent the
// pin names, so the pin reads something else and can pass while the function
// goes unchecked. Searched for as the start of a line, only a declaration
// matches — no comment line begins with one. The indentation is part of `text`.
const lineStarting = (source, text) => source.indexOf(`\n${text}`);
// Every name a stretch of code gives a card: the list itself (`hosts`) and
// what is reached through one (`host.paint`).
const cardsIn = (code) => code.match(/\bhosts?\.\w+|\bhosts\b/g) || [];

test('the Dismiss click calls nothing that writes to Firestore', () => {
  // The control's one promise is that it is purely client-side: a record in
  // this browser's storage, and nothing else. Every write path the screen has
  // — the acknowledgement's tracker, and the store's `ackNotification` and
  // `sendCommand` — is refused in this harness (the SDK is unbound), and a
  // call that swallows that refusal paints nothing, so no click case can see
  // it. The click's whole path is therefore pinned from source (the
  // store.test.js pattern): the block that builds the control and registers
  // its listener, the function that listener calls, and the rebuild that
  // function ends in. The first two may call only what is listed, as many
  // times as listed — a write path under any name, a helper that reaches one,
  // a second listener and a rename that leaves one of these names behind all
  // fail.
  //
  // Restore and the disclosure's toggle (#227) are local controls of the same
  // promise, and are pinned the same way: a restore must write a record out,
  // never anything in, and a panel that opens must write nothing at all.
  //
  // The painter is the card module's own now: all three live in
  // screens/health-card.js, one level deeper than they sat in the Status screen
  // — inside `createHealthCard`, so a block or function closes with its brace
  // at one indent more — and the click's render is two functions:
  // `renderHealth` takes the report and hands it to every card, and `paint` is
  // the rebuild one card makes of it.
  const source = readFileSync(
    new URL('../../web/js/screens/health-card.js', import.meta.url),
    'utf8',
  );
  // A control's block in the row builder: from its `if (<control>.show) {` to
  // the brace that closes it, at the row builder's indent.
  const controlBlock = (control) => {
    const match = new RegExp(`if \\(${control}\\.show\\) \\{([\\s\\S]*?)\\n {4}\\}\\n`).exec(
      source,
    );
    assert.ok(match, `screens/health-card.js builds the ${control} control in one block`);
    return match[1];
  };
  // A function's body, from its opening brace to the text that closes it.
  const bodyOf = (declaration, closing) => {
    const start = lineStarting(source, declaration);
    assert.ok(start >= 0, `screens/health-card.js declares ${declaration.trim()}`);
    const end = source.indexOf(closing, start);
    assert.ok(end > start, `screens/health-card.js closes ${declaration.trim()}`);
    return source.slice(source.indexOf('{', start), end + closing.length);
  };
  for (const [what, raw, calls] of [
    // The control's block: the button, its accessible name, one click
    // listener, its place in the row and in the focus map.
    [
      'the Dismiss control',
      controlBlock('dismiss'),
      [
        'actions.append',
        'button.addEventListener',
        'button.setAttribute',
        'dismissNodes.set',
        'dismissRow',
        'el',
      ],
    ],
    // The click: the live lookup, the shared guard, the record, the account it
    // is scoped to, and the rebuild that removes the row.
    [
      'dismissRow',
      bodyOf('  function dismissRow(', '\n  }\n'),
      ['accountUid', 'advisories.find', 'dismissals.dismiss', 'pointerTaken', 'renderHealth'],
    ],
    // Restore (#227) is the same shape, held as tightly: its block, and a
    // click that reaches the hidden rows for its row, the same guard, and the
    // store's own `read` and `replace` — the record dropped, and nothing else.
    [
      'the Restore control',
      controlBlock('restore'),
      [
        'actions.append',
        'button.addEventListener',
        'button.setAttribute',
        'el',
        'restoreNodes.set',
        'restoreRow',
      ],
    ],
    [
      'restoreRow',
      bodyOf('  function restoreRow(', '\n  }\n'),
      [
        'Object.entries',
        'Object.fromEntries',
        'accountUid',
        'dismissals.read',
        'dismissals.replace',
        'filter',
        'hidden.find',
        'pointerTaken',
        'renderHealth',
      ],
    ],
    // The guard every local control passes through — it reaches the clock and
    // its own window, which is no call — and the disclosure's toggle, which
    // reaches the guard and the rebuild and nothing of the store at all: a
    // panel opening changes no fact.
    ['pointerTaken', bodyOf('function pointerTaken(', '\n}\n'), ['Date.now']],
    [
      'toggleDismissed',
      bodyOf('  function toggleDismissed(', '\n  }\n'),
      ['pointerTaken', 'renderHealth'],
    ],
  ]) {
    const code = codeOnly(raw);
    assert.deepEqual(callsIn(code).sort(), calls, `${what} calls only what is listed`);
    // Nothing is called except through a name: a computed member (`x[y](…)`)
    // or a called result (`f(a)(b)`) would have none to list, and a tagged
    // template is a call with no parenthesis for `callsIn` to see.
    assert.doesNotMatch(code, /\]\s*\(|\)\s*\(/, `${what} calls nothing unnamed`);
    // The two rules the four units below are held to, for the same reason: a
    // tracker reference wired as `[acks.start][0]?.(row)` — dormant, behind a
    // branch nothing takes — has no parenthesised call for `callsIn` to see and
    // no `](` for the rule above, so the name itself is refused here too. HEAD
    // names none of them, and writes no template literal: a tag would.
    assert.deepEqual(
      code.match(/\backs\b|\backNotification\b|\bsendCommand\b|\bpostCommand\b|\bsend\b/g) || [],
      [],
      `${what} names no write path`,
    );
    assert.doesNotMatch(code, /[)\]]\s*\?\.\s*\(/, `${what} calls nothing unnamed`);
    assert.doesNotMatch(code, /`/, `${what} tags nothing: it writes no template literal`);
    // A name can be spelt with an escape — `ac\u006Bs` and `ac\x6Bs` are both
    // `acks` — and no pattern for the name will ever see one. Neither spelling
    // is code this module has a use for.
    assert.doesNotMatch(code, /\\u|\\x/, `${what} spells nothing with an escape`);
  }

  // The rebuild is the one place past `dismissRow` that knows a Dismiss just
  // happened — the click sets `dismissFocusId` and the paint spends it — so a
  // write wired there would ride every Dismiss, unseen. Those two functions are
  // every snapshot's paint too, so their calls are too many and too apt to
  // change to list; what they must never reach is named instead: every write
  // path there is — the tracker (`acks`, whose `start` is the write),
  // `ackNotification` (the name the card module itself imports, for the
  // tracker's write), `sendCommand` (the Status screen's command write, which
  // that screen imports as `postCommand`) and that screen's own `send`. It is
  // the name that is forbidden, call or not, so an alias or a callback is
  // caught with the call — and so is a spelling: `acks?.start(`, a dot on the
  // next line, `acks["start"](` and a destructured `start` all name the
  // tracker without writing `acks.start`, which is why it is `acks` itself
  // that is matched, not its member. What is not caught is anything the list
  // does not know — a helper that reaches one of these, a write path imported
  // later — which is why the two units above are allow-listed.
  //
  // The hop between the two is the card module's own, and it is one object:
  // `renderHealth` paints nothing; it hands the report to every host through
  // `host.paint`, and which functions a host has is settled only where the
  // factory ends — past `paint`'s closing brace, in no unit above. A write
  // there names nothing these two forbid: a `paint` wrapped where the host is
  // made, a member added and called in the loop, a helper on the hop, a second
  // object on the list. So the list is held to that host, and the host to the
  // `paint` pinned above:
  //
  //   — in `renderHealth`, a card is named only in the hand-off: the list,
  //     then `paint` directly;
  //   — after the rebuild closes, the factory makes the host from its four
  //     functions, registers it and returns it, and does nothing else;
  //   — and nowhere else in the module is a card named but as listed.
  //
  // The card's visibility is a step on the same path: every Dismiss ends in a
  // render that runs it, so a write wired there would ride every Dismiss
  // exactly as one in the rebuild would. It is one small unit, `place`, which
  // `paint` calls before anything else — so it is allow-listed like the
  // control and the click, and `paint` is held to reaching it through
  // nothing else.
  //
  // A function's code, comments dropped, and where the brace that closes it
  // ends.
  const unit = (declaration, closing) => {
    const at = lineStarting(source, declaration);
    assert.ok(at >= 0, `screens/health-card.js declares ${declaration.trim()}`);
    const close = source.indexOf(closing, at);
    assert.ok(close > at, `screens/health-card.js closes ${declaration.trim()}`);
    return { code: codeOnly(source.slice(at, close)), after: close + closing.length };
  };
  const report = unit('export function renderHealth()', '\n}\n');
  const rebuild = unit('  function paint(state)', '\n  }\n');
  const visibility = unit('  function place(state)', '\n  }\n');
  // The disclosure's paint is a step on the same path — every Dismiss, Restore
  // and toggle press ends in a render that runs it — so it is held like the
  // others: no write path named, and only the calls listed.
  const disclosure = unit('  function paintDismissed(state, restored)', '\n  }\n');
  for (const [what, { code }] of [
    ['renderHealth', report],
    ['paint', rebuild],
    ['place', visibility],
    ['paintDismissed', disclosure],
  ]) {
    // The tracker's name is matched bare, so that no spelling of its `start`
    // passes: as a member written with a literal dot, the pattern let
    // `acks?.start(`, a dot on the next line, `acks["start"](` and a
    // destructured `start` through — seen in `paint` and `renderHealth`, the
    // two of these with no call allow-list behind them. These units may name
    // the tracker in one use, `renderHealth`'s snapshot, and in nothing else.
    const reached =
      code.match(/\backs\b|\backNotification\b|\bsendCommand\b|\bpostCommand\b|\bsend\b/g) || [];
    assert.deepEqual(
      reached,
      what === 'renderHealth' ? ['acks'] : [],
      `${what} names no write path: the tracker only where the snapshot is`,
    );
    assert.equal(
      (code.match(/\backs\.snapshot\(/g) || []).length,
      what === 'renderHealth' ? 1 : 0,
      `${what}: its one use of the tracker, if any, is the snapshot`,
    );
    // A name spelt with an escape is the same name and no pattern for it ever
    // sees one: `ac\u006Bs.start(row)` and `ac\x6Bs.start(row)` are both
    // `acks.start(row)`, and both walk past the rule above. Neither spelling is
    // code this module has a use for.
    assert.doesNotMatch(code, /\\u|\\x/, `${what} spells nothing with an escape`);
  }
  // The backtick, counted rather than read: the two units that build a row
  // signature write exactly one template literal each — opened under the arrow
  // that builds it — and the other two write none at all, so a tag anywhere
  // here changes a count below however it is spelt.
  for (const [what, { code }] of [
    ['renderHealth', report],
    ['place', visibility],
  ]) {
    assert.doesNotMatch(code, /`/, `${what} tags nothing: it writes no template literal`);
  }
  for (const [what, { code }] of [
    ['paint', rebuild],
    ['paintDismissed', disclosure],
  ]) {
    assert.equal(
      (code.match(/`/g) || []).length,
      2,
      `${what} writes one template literal — the row signature — and nothing else`,
    );
    assert.match(
      code,
      /=>\s*`/,
      `${what}: its one literal is the signature, opened under the arrow`,
    );
  }
  assert.deepEqual(
    cardsIn(report.code).sort(),
    ['host.paint', 'hosts'],
    'renderHealth hands the report to paint directly, and to nothing else',
  );
  // From the rebuild's closing brace to the factory's — the next at the left
  // margin — the code is exactly the host.
  assert.equal(
    codeOnly(source.slice(rebuild.after, source.indexOf('\n}\n', rebuild.after)))
      .replace(/\s+/g, ' ')
      .trim(),
    'const host = { paint, repaintRow, retry, reset }; hosts.push(host); return host;',
    'after the rebuild closes, the factory only makes, registers and returns the host',
  );
  assert.deepEqual(
    cardsIn(codeOnly(source)).sort(),
    [
      'host.paint',
      'host.repaintRow',
      'host.reset',
      'hosts', // the list itself: made once, and once per loop over it
      'hosts',
      'hosts',
      'hosts',
      'hosts.push', // the one way in
    ],
    'a card is named nowhere in the module but as listed',
  );

  // The visibility step: the card, the one quiet rule, the focus read before
  // the hide, and the one focus call. The session's fact is read here too —
  // a module variable, so not a call — and nowhere on this path but here.
  assert.deepEqual(
    callsIn(visibility.code).sort(),
    ['$', '$', 'card.contains', 'focus', 'healthQuiet', 'place'],
    'place calls only what is listed',
  );
  assert.doesNotMatch(visibility.code, /\]\s*\(|\)\s*\(/, 'place calls nothing unnamed');

  // The disclosure's paint: the three nodes and the card's title, the row map
  // it reads a focus from, the rebuild — and, by name, the one builder a
  // rebuilt panel calls for each hidden row, which handing the builder to
  // `map` by reference left unseen — the one attribute, the two lines of copy
  // and the two focus calls: a hand-off to the title and one to the toggle.
  // It never reaches the store or the tracker: a panel opening, closing or
  // emptying writes no fact.
  assert.deepEqual(
    callsIn(disclosure.code).sort(),
    [
      '$',
      '$',
      '$',
      '$',
      '$',
      'Map',
      'String',
      'focus',
      'healthRow',
      'hidden.map',
      'includes',
      'join',
      'map',
      'paintDismissed',
      'panel.replaceChildren',
      'restoreNodes.values',
      'setText',
      'setText',
      'target.focus',
      'toggle.setAttribute',
    ],
    'paintDismissed calls only what is listed',
  );
  assert.doesNotMatch(disclosure.code, /\]\s*\(|\)\s*\(/, 'paintDismissed calls nothing unnamed');
  assert.equal(
    (rebuild.code.match(/\bpaintDismissed\(/g) || []).length,
    1,
    'paint paints the disclosure once, before the list is rebuilt',
  );
  // The list's shown/hidden is an ordering with two edges, and both are pinned
  // from source because the harness cannot see either: neither stub model moves
  // the focus of a *descendant* of a node that hides, so a reorder is invisible
  // to it. Only the show may precede the rebuild — the row a Restore brings
  // back cannot take a focus inside a hidden list — and the hide must follow
  // the hand-offs, so the two reads that decide the title's one (`heldRow`,
  // `heldControl`) happen before anything moves, as `place` reads.
  assert.ok(
    rebuild.code.indexOf('$(ids.list).hidden = false') >= 0 &&
      rebuild.code.indexOf('$(ids.list).hidden = false') < rebuild.code.indexOf('const signature'),
    'paint shows the list for the rows a Restore brings back before they are built',
  );
  // The anchor is asserted present first, as the show's edge does: a renamed
  // hand-off would leave `indexOf` at -1, which every hide position beats.
  const handOffAt = rebuild.code.indexOf('$(focusId).focus');
  assert.ok(
    handOffAt >= 0 &&
      rebuild.code.indexOf('$(ids.list).hidden = state.advisories.length === 0') > handOffAt,
    'paint hides the list only after the hand-off that could need the focus it holds',
  );

  // The store is asked for nothing its own interface does not hold (#227:
  // restore is `read` plus `replace`, and health-dismissals.js is unchanged).
  // The import line names the module, not a member, and is no call.
  assert.deepEqual(
    [...new Set(codeOnly(source).match(/(?<![\w-])dismissals\.\w+/g) || [])].sort(),
    ['dismissals.dismiss', 'dismissals.read', 'dismissals.replace'],
    'the dismissal store is reached by dismiss, read and replace alone',
  );

  // The card's listeners: one per control it builds — Dismiss, Acknowledge,
  // Restore — and the disclosure's toggle, which is not built per row and so
  // is wired once where the card is made. That statement is the one listener
  // no unit above allow-lists (the Acknowledge control's block is the write
  // path, and is deliberately not listed), so the module is held to exactly
  // four, and the toggle's to exactly this shape: the click count, and the
  // handler the allow-list above already holds.
  const wired = codeOnly(source);
  assert.equal(
    (wired.match(/\baddEventListener\(/g) || []).length,
    4,
    'the card registers exactly four click listeners',
  );
  assert.equal(
    (wired.match(/\$\(ids\.toggle\)/g) || []).length,
    2,
    'the toggle is looked up where it is wired and where it is painted, and nowhere else',
  );
  assert.match(
    wired,
    /\$\(ids\.toggle\)\.addEventListener\('click', \(event\) => toggleDismissed\(event\.detail > 0\)\);/,
    'the toggle hands its handler the click count, as Dismiss does',
  );
  assert.equal(
    (codeOnly(source).match(/\bhealthArrived\b/g) || []).length,
    5,
    'the session’s fact is declared, set by each report, cleared with the report, and read once',
  );
  // `paint` reaches it through `place` alone: the rule and the fact are not
  // read again there, no other function hides a card, and the flag it answers
  // is declared once and spent once — as the focus target of both hand-offs.
  assert.equal((rebuild.code.match(/\bplace\(/g) || []).length, 1, 'paint calls place once');
  assert.doesNotMatch(
    rebuild.code,
    /\bhealthQuiet\b|\bhealthArrived\b|\bcard\.(hidden|contains)\b/,
    'paint reads neither the rule nor the session’s fact, and hides nothing itself',
  );
  assert.equal((rebuild.code.match(/\bleft\b/g) || []).length, 2, 'declared once, spent once');
  assert.equal(
    (rebuild.code.match(/\bfocusId\b/g) || []).length,
    3,
    'and both hand-offs take that one focus target',
  );
});

test('dismissing a row mid-acknowledgement ends the wait and strands no focus', async (t) => {
  signIn(t);
  const ack = ackOf(rowOf());
  ack.focus({ preventScroll: true });
  click(ack);
  assert.equal(ack.textContent, 'Acknowledging…');
  assert.equal(document.activeElement, body, 'the disable displaced the focus');

  click(dismissOf(rowOf()));

  // The row is gone — the last one, so the card left Status — and focus went
  // with it to the panel, not back to <body>.
  assert.deepEqual(rows(), []);
  assert.equal(focusLog.at(-1), 'panel-status');
  assert.equal(document.activeElement, element('panel-status'));

  // The write's refusal lands a microtask later on a row that no longer
  // exists: nothing is painted, exactly as when a row leaves the snapshot.
  await flush();
  assert.deepEqual(rows(), []);
  assert.equal(element('health-title').textContent, '1 dismissed advisory');
  assert.equal(element('feedback').textContent, '');

  // It was the dismissal that ended the wait, though — not that refusal
  // landing. A second attempt, dismissed the same way, and the advisory then
  // listed again at another severity while its write is still out: only the
  // dismissal can have ended the attempt, and the new row's control is idle.
  showHealth(doc({ advisories: [{ ...doc().advisories[0], severity: 'warning' }] }));
  assert.equal(rows().length, 1, 're-rated, so listed again');
  const second = ackOf(rowOf());
  click(second);
  assert.equal(second.textContent, 'Acknowledging…');

  click(dismissOf(rowOf()));
  assert.deepEqual(rows(), []);
  showHealth(doc());
  assert.equal(rows().length, 1, 'back at the dismissed rating, so listed again');
  const control = ackOf(rowOf());
  assert.notEqual(control, second, 'the row was rebuilt');
  assert.equal(control.textContent, 'Acknowledge');
  assert.equal(control.disabled, false);
  assert.equal(messageOf(rowOf()).hidden, true);

  // The second write's refusal then lands on nothing.
  await flush();
  assert.equal(control.textContent, 'Acknowledge');
  assert.equal(messageOf(rowOf()).hidden, true);
});

test('dismissing another row leaves a surviving row’s acknowledgement in flight', async (t) => {
  signIn(t);
  showHealth(twoRows());
  const [, otherRow] = rows();
  const ack = ackOf(rowOf());
  click(ack);
  assert.equal(ack.textContent, 'Acknowledging…');

  click(dismissOf(otherRow));

  // The rebuild recreated the surviving row, and its new control still reads
  // as the attempt in flight — busy and disabled, no reason — because the
  // snapshot it was rebuilt from still lists that advisory as acknowledgeable.
  assert.equal(rows().length, 1);
  assert.equal(chipOf(rowOf(), 'health-name').textContent, 'No ground');
  const control = ackOf(rowOf());
  assert.notEqual(control, ack, 'the survivor was rebuilt, not repainted');
  assert.equal(control.textContent, 'Acknowledging…');
  assert.equal(control.disabled, true);
  assert.equal(messageOf(rowOf()).hidden, true);

  // The write's refusal then lands on that row: the reason is shown and the
  // control is enabled again, exactly as on a row nothing dismissed.
  await flush();
  assert.equal(control.textContent, 'Acknowledge');
  assert.equal(control.disabled, false);
  assert.equal(messageOf(rowOf()).hidden, false);
  assert.equal(
    messageOf(rowOf()).textContent,
    'Couldn’t send — check your connection and try again.',
  );
});

test('a dismissed row returns when its severity changes, and after it leaves and is relisted', (t) => {
  signIn(t);
  click(dismissOf(rowOf()));
  assert.deepEqual(rows(), []);

  // The firmware rates it differently: listed again, and dismissible again.
  showHealth(doc({ advisories: [{ ...doc().advisories[0], severity: 'warning' }] }));
  assert.equal(rows().length, 1);
  assert.equal(chipOf(rowOf(), 'health-severity').textContent, 'Warning');
  assert.equal(element('health-title').textContent, '1 recorded advisory');
  assert.equal(dismissOf(rowOf()).textContent, 'Dismiss');
  // The record went with that report — it lasts only while it hides a row —
  // so the row would be shown as well if it returned to Critical as it is.
  assert.equal(stored(), null, 'the retired record is not kept');

  // Dismissed at the new rating too, and then the charger clears it: the
  // record goes with it…
  click(dismissOf(rowOf()));
  assert.deepEqual(rows(), []);
  showHealth(doc({ advisories: [] }));
  assert.equal(stored(), null, 'no record is left, so no key either');

  // …so the same advisory, listed again, is shown.
  showHealth(doc());
  assert.equal(rows().length, 1);
  assert.equal(element('health-card').getAttribute('data-state'), 'advisories');
  assert.equal(element('health-list').hidden, false);
});

test('a dismissed record returns when the charger starts reporting it as present', (t) => {
  const uid = signIn(t);
  const standing = doc().advisories[0];
  click(dismissOf(rowOf()));
  assert.deepEqual(rows(), []);
  const record = stored()[uid]['fault.no_ground'];
  assert.equal(record.severity, 'critical');
  assert.equal(record.reportedPresent, false, 'dismissed as the record it was');

  // Tripped again: the same id at the same severity, now Active from live
  // controller state. The row is back, as the live condition it now is…
  const tripped = doc({
    advisories: [{ ...standing, classification: 'active', corroborated: true }],
  });
  showHealth(tripped);
  assert.equal(rows().length, 1, 'the same severity does not keep it hidden');
  assert.equal(rowOf().getAttribute('data-presentation'), 'active');
  assert.equal(chipOf(rowOf(), 'health-severity').textContent, 'Critical');
  assert.equal(element('health-title').textContent, '1 active advisory');
  assert.equal(element('health-card').getAttribute('data-tone'), 'err');
  assert.equal(dismissOf(rowOf()).textContent, 'Dismiss');
  // …and its record went with the report that shows it.
  assert.equal(stored(), null, 'the record is not kept');

  // Dismissed again, the record now says the condition was present.
  click(dismissOf(rowOf()));
  assert.deepEqual(rows(), []);
  assert.equal(stored()[uid]['fault.no_ground'].reportedPresent, true);
});

test('a Dismiss on an acknowledged row records the presence the card holds at the click', (t) => {
  // An acknowledged row's chip stays Acknowledged whichever way the charger
  // reports its condition, so when that fact flips nothing the row renders
  // changes: the list is not rebuilt, and the control is still the one built
  // from the earlier report. The record is keyed on that fact, so the click has
  // to read it from what the card shows now — written from the older row, the
  // record would hide nothing and the click's own render would discard it,
  // leaving a Dismiss that silently does nothing.
  const acknowledged = (corroborated) =>
    doc({
      advisories: [
        {
          ...doc().advisories[0],
          acked: true,
          classification: 'acknowledged',
          corroborated,
        },
      ],
    });
  // The fact flips each way: a fault tripped again, and one that comes to rest.
  for (const [was, now] of [
    [false, true],
    [true, false],
  ]) {
    const uid = signIn(t);
    showHealth(acknowledged(was));
    assert.equal(rowOf().getAttribute('data-presentation'), 'acknowledged');
    const built = dismissOf(rowOf());

    showHealth(acknowledged(now));
    assert.equal(rowOf().getAttribute('data-presentation'), 'acknowledged');
    assert.equal(dismissOf(rowOf()), built, 'nothing the row renders changed, so no rebuild');

    click(built);
    assert.deepEqual(rows(), [], `presence ${was} → ${now}: the row goes`);
    assert.equal(
      stored()[uid]['fault.no_ground'].reportedPresent,
      now,
      'the record carries the fact the card holds now',
    );

    // Hidden on from there, and back the moment the charger reports the other.
    showHealth(acknowledged(now));
    assert.deepEqual(rows(), []);
    showHealth(acknowledged(was));
    assert.equal(rows().length, 1);
  }
});

test('health unknown leaves the records alone', (t) => {
  signIn(t);
  click(dismissOf(rowOf()));
  const before = stored();
  localStorageShim.sets = 0;

  // An outage of any kind — no document, a failed listener — is no evidence
  // that the advisory is gone, so nothing is retired and nothing is written.
  showHealth(null);
  assert.equal(element('health-title').textContent, 'Health unknown');
  showHealthError();
  assert.equal(element('health-retry').hidden, false);
  assert.deepEqual(stored(), before);
  assert.equal(localStorageShim.sets, 0);

  // The report is back: the row is still hidden.
  showHealth(doc());
  assert.deepEqual(rows(), []);
  assert.equal(element('health-title').textContent, '1 dismissed advisory');
});

test('a gate that may still close retires nothing, so the row stays hidden when it closes', (t) => {
  const uid = signIn(t);
  // A safety check — the family a gateway that has not answered its settings
  // query yet reports nothing about.
  showHealth(doc({ advisories: [GROUND] }));
  click(dismissOf(rowOf()));
  assert.deepEqual(rows(), []);
  const before = stored();
  assert.deepEqual(Object.keys(before[uid]), ['safety.ground_check']);
  localStorageShim.sets = 0;

  // The gateway restarts: the report is usable, its safety gate is open, and
  // the advisory is simply not reported. That is silence, not a clearing, so
  // nothing is retired — and nothing is written, the screen's whole write path
  // being the projection's answer.
  const open = { settings_known: false, relay_health_known: true };
  showHealth(doc({ advisories: [], gates: open }));
  assert.equal(element('health-title').textContent, 'Health incomplete');
  assert.deepEqual(stored(), before, 'a report under an open gate retires no record');
  assert.equal(localStorageShim.sets, 0, 'and writes nothing');

  // Steady while the gate stays open: still nothing.
  showHealth(doc({ advisories: [], gates: open, checked_at: Date.now() / 1000 - 5 }));
  assert.deepEqual(stored(), before);
  assert.equal(localStorageShim.sets, 0);

  // The gate closes and the advisory is listed again, unchanged: still hidden.
  showHealth(doc({ advisories: [GROUND] }));
  assert.deepEqual(rows(), []);
  assert.equal(element('health-title').textContent, '1 dismissed advisory');
  assert.deepEqual(stored(), before);

  // A complete report that leaves it out is the clearing that retires it.
  showHealth(doc());
  assert.equal(rows().length, 1, 'the other advisory lists');
  assert.equal(stored(), null, 'the record went with the advisory');
});

test('a restart report that still lists rows retires nothing it is silent about', (t) => {
  const uid = signIn(t);
  const STUCK = { ...doc().advisories[0], id: 'fault.stuck_relay' };
  const rowNamed = (name) => rows().find((row) => chipOf(row, 'health-name').textContent === name);
  // Two dismissed: a fault, which no gate holds back, and a safety check — the
  // family a gateway still waiting on its settings query reports nothing about.
  showHealth(doc({ advisories: [...doc().advisories, GROUND, STUCK] }));
  assert.equal(rows().length, 3);
  click(dismissOf(rowNamed('No ground')));
  click(dismissOf(rowNamed('Ground check')));
  const before = stored();
  assert.deepEqual(Object.keys(before[uid]).sort(), ['fault.no_ground', 'safety.ground_check']);
  localStorageShim.sets = 0;

  // The gateway restarts: both faults are still listed — one dismissed, one
  // not — and the safety check is simply not reported. With a row left to show
  // the state is `advisories`, not `incomplete`, but the silence is no more a
  // clearing here: nothing is retired, and nothing is written.
  const open = { settings_known: false, relay_health_known: true };
  showHealth(doc({ advisories: [doc().advisories[0], STUCK], gates: open }));
  assert.equal(element('health-card').getAttribute('data-state'), 'advisories');
  assert.equal(element('health-title').textContent, '1 recorded advisory');
  assert.deepEqual(
    rows().map((row) => chipOf(row, 'health-name').textContent),
    ['Stuck relay'],
  );
  assert.deepEqual(stored(), before, 'a report under an open gate retires no record');
  assert.equal(localStorageShim.sets, 0, 'and writes nothing');

  // The gate closes and lists the safety check again, unchanged: still hidden.
  showHealth(doc({ advisories: [...doc().advisories, GROUND, STUCK] }));
  assert.deepEqual(
    rows().map((row) => chipOf(row, 'health-name').textContent),
    ['Stuck relay'],
  );
  assert.deepEqual(stored(), before);

  // A report that leaves the safety check out is the clearing that retires it
  // — on this charger's firmware (row 7.12) too: its relay gate never closes, so
  // every report there is `incomplete`, and it prunes on absence all the same,
  // that gate being no answer the gateway still owes.
  const deployed = {
    settings_known: true,
    relay_health_known: false,
    relay_health_supported: false,
  };
  showHealth(doc({ advisories: [...doc().advisories, STUCK], gates: deployed }));
  assert.deepEqual(
    rows().map((row) => chipOf(row, 'health-name').textContent),
    ['Stuck relay'],
  );
  assert.deepEqual(Object.keys(stored()[uid]), ['fault.no_ground']);
});

test('a change the report lists under an open gate retires its record, and the screen keeps that', (t) => {
  const uid = signIn(t);
  click(dismissOf(rowOf()));
  assert.deepEqual(rows(), []);

  // The firmware re-rates the dismissed fault while a gate is still open.
  // What a report lists is evidence whatever the gates say: the row is shown
  // and its record goes — through the screen, which writes under an open gate
  // exactly as under a closed one.
  const open = { settings_known: false, relay_health_known: true };
  showHealth(doc({ advisories: [{ ...doc().advisories[0], severity: 'warning' }], gates: open }));
  assert.equal(rows().length, 1, 're-rated, so listed again');
  assert.equal(stored(), null, 'the record went with the report that shows the row');

  // So the gate closing on it, back at the dismissed rating, hides nothing.
  showHealth(doc());
  assert.equal(rows().length, 1, 'not hidden again at the dismissed rating');
  assert.equal(stored(), null);
});

test('a refused storage write still hides the row for this page', (t) => {
  const uid = signIn(t);
  localStorageShim.refuse = true;

  click(dismissOf(rowOf()));
  assert.deepEqual(rows(), []);
  assert.equal(stored(), null, 'storage never took it');

  // Hidden on every later report while the page lives…
  showHealth(doc());
  assert.deepEqual(rows(), []);

  // …and honestly gone on the next one: a session-only hide, never a record
  // the store pretends to have kept.
  assert.deepEqual(createDismissalStore({ storage: localStorageShim }).read(uid), {});
});

test('sign-out teardown drops the controls and keeps the records', (t) => {
  signIn(t);
  showHealth(twoRows());
  assert.notEqual(dismissOf(rowOf()), null);
  click(dismissOf(rowOf()));
  const before = stored();

  leaveStatus();

  assert.deepEqual(rows(), []);
  assert.equal(element('health-title').textContent, 'Health unknown');
  assert.deepEqual(stored(), before, 'records are durable per-account state');
});

test('a double-click on Dismiss removes one row, not the one that slides under the pointer', (t) => {
  // The clock is held, so the guard's window can be shown to open and lapse.
  mock.timers.enable({ apis: ['Date'], now: Date.now() });
  t.after(() => mock.timers.reset());
  const uid = signIn(t);
  showHealth(twoRows());
  assert.equal(rows().length, 2);

  // A pointer click. The list rebuilds at once, and the next row's Dismiss
  // takes the place of the button just pressed — where the second click of
  // the same gesture lands.
  click(dismissOf(rows()[0]), { detail: 1 });
  assert.equal(rows().length, 1);
  click(dismissOf(rowOf()), { detail: 1 });
  assert.equal(rows().length, 1, 'the second click of the gesture is ignored');
  assert.equal(chipOf(rowOf(), 'health-name').textContent, 'Ground check');
  assert.deepEqual(Object.keys(stored()[uid]), ['fault.no_ground']);

  // The keyboard is never guarded: an activation with no click count is
  // taken at once, inside the window.
  click(dismissOf(rowOf()));
  assert.deepEqual(rows(), []);
  assert.deepEqual(Object.keys(stored()[uid]).sort(), ['fault.no_ground', 'safety.ground_check']);

  // Both dismissed; bring the rows back by a report that leaves them out,
  // and let the first gesture's window lapse.
  showHealth(doc({ advisories: [] }));
  showHealth(twoRows());
  assert.equal(rows().length, 2);
  mock.timers.tick(500);

  // A new gesture opens the window again. One millisecond short of its end
  // the pointer is still guarded…
  click(dismissOf(rows()[0]), { detail: 1 });
  assert.equal(rows().length, 1);
  mock.timers.tick(499);
  click(dismissOf(rowOf()), { detail: 1 });
  assert.equal(rows().length, 1, 'inside the window');
  assert.equal(chipOf(rowOf(), 'health-name').textContent, 'Ground check');

  // …and at its end it is trusted again.
  mock.timers.tick(1);
  click(dismissOf(rowOf()), { detail: 1 });
  assert.deepEqual(rows(), []);
});

test('sign-out drops the Dismiss guard: the next session’s first click is taken', (t) => {
  mock.timers.enable({ apis: ['Date'], now: Date.now() });
  t.after(() => mock.timers.reset());
  const uid = signIn(t);
  showHealth(twoRows());
  click(dismissOf(rows()[0]), { detail: 1 });
  assert.equal(rows().length, 1);

  // Sign out and back in inside the window, then click: the last session's
  // gesture guards nothing.
  switchTo('');
  switchTo(uid);
  showHealth(twoRows());
  assert.equal(rows().length, 1, 'the first row is still dismissed');
  click(dismissOf(rowOf()), { detail: 1 });
  assert.deepEqual(rows(), []);
});

// ---------- the disclosure (#227) ----------
//
// A Dismiss is instant and local, so the card says when it is hiding rows and
// offers them back. On the same harness and the same signed-in account: what
// the card writes for a hidden row, what the toggle reveals, and what a
// restore does to the one record it names. What a record hides and when one
// is retired is not touched by any of it (health.test.js, and the block
// above); here it is that the disclosure is wired the way those rules assume.

// The disclosure's nodes, on either card.
const part = (ids, key) => element(ids[key]);
const countOf = (ids) => part(ids, 'count').textContent;
const toggleOf = (ids) => part(ids, 'toggle');
const revealedOf = (ids) => part(ids, 'dismissed').children;
const rowsOf = (ids) => element(ids.list).children;
const named = (ids) => rowsOf(ids).map((row) => chipOf(row, 'health-name').textContent);
const rowNamed = (ids, name) =>
  rowsOf(ids).find((row) => chipOf(row, 'health-name').textContent === name) || null;
// A row's Restore button, by its label — the one control a revealed row has,
// and one no listed row has. (`ackOf` means "the button that is not Dismiss's
// quiet variant", which on a revealed row is Restore: it is no Acknowledge.)
const restoreOf = (row) => buttonsOf(row).find((node) => node.textContent === 'Restore') || null;
// The Restore of the revealed row named `name`. By name, never by place: the
// panel keeps the report's order, which puts the severer advisory first.
const restoreNamed = (ids, name) => {
  const row = revealedOf(ids).find(
    (candidate) => chipOf(candidate, 'health-name').textContent === name,
  );
  return row ? restoreOf(row) : null;
};
// The names of the rows a card's panel reveals.
const revealedNames = (ids) => revealedOf(ids).map((row) => chipOf(row, 'health-name').textContent);
// An activation of the toggle: a keyboard one by default.
const toggle = (ids, event = { detail: 0 }) => click(toggleOf(ids), event);
// The all-dismissed card's detail (#227): the owner's copy.
const DISMISSED_DETAIL =
  'Dismissed on this device, hidden until you restore them or the charger reports them differently.';
// What the store holds for an account, or null when it holds nothing.
const recordsOf = (uid) => stored()?.[uid] ?? null;

test('a dismissed row is disclosed: a count line and a Show dismissed toggle, on both cards', (t) => {
  signIn(t);
  // Nothing hidden: no line, no toggle, no panel — on either card.
  for (const ids of [STATUS, TAB]) {
    assert.equal(countOf(ids), '');
    assert.equal(toggleOf(ids).hidden, true);
    assert.equal(part(ids, 'dismissed').hidden, true);
    assert.deepEqual(revealedOf(ids), []);
  }

  // One row dismissed, one still listed: the summary counts what is listed,
  // exactly as before, and the count line says what is not.
  showHealth(twoRows());
  click(dismissOf(rows()[1]));
  for (const ids of [STATUS, TAB]) {
    assert.deepEqual(named(ids), ['No ground']);
    assert.equal(countOf(ids), '1 advisory dismissed.');
    assert.equal(toggleOf(ids).hidden, false);
    assert.equal(toggleOf(ids).textContent, 'Show dismissed');
    assert.equal(toggleOf(ids).getAttribute('aria-expanded'), 'false');
    assert.equal(part(ids, 'dismissed').hidden, true, 'closed until the owner opens it');
  }
  assert.equal(element('health-title').textContent, '1 recorded advisory');

  // Both dismissed, on a complete report: the summary says so instead of
  // reading as "the charger lists none", and the report is still quiet —
  // `state: 'none'`, muted — so the card leaves Status. The disclosure lives
  // on the Health tab's card (D9b): hidden rows do not pull it back.
  click(dismissOf(rowOf()));
  for (const ids of [STATUS, TAB]) {
    assert.equal(countOf(ids), '2 advisories dismissed.');
    assert.equal(toggleOf(ids).hidden, false);
    assert.equal(part(ids, 'card').getAttribute('data-state'), 'none');
    assert.equal(part(ids, 'card').getAttribute('data-tone'), 'muted');
    assert.equal(part(ids, 'title').textContent, '2 dismissed advisories');
    assert.equal(part(ids, 'detail').textContent, DISMISSED_DETAIL);
    assert.doesNotMatch(
      `${part(ids, 'title').textContent} ${part(ids, 'detail').textContent}`,
      /listed none/,
    );
  }
  assert.equal(element('health-card').hidden, true, 'quiet: off Status');
  assert.equal(element('charger-health-card').hidden, false, 'and on the Health tab, with it');
});

test('Show dismissed lists a hidden row with the chips it was dismissed with, dated, with Restore where Dismiss sat', (t) => {
  // The clock is held: the note carries the dismissal's date, and both the
  // stamp and the label are read against it. The expectation is built with the
  // formatter the projection reads, never typed, so it holds in any locale.
  mock.timers.enable({ apis: ['Date'], now: Date.now() });
  t.after(() => mock.timers.reset());
  const uid = signIn(t);
  // One live critical and one recorded warning, each to be dismissed as it
  // stands — the two kinds of row whose severity chip is the record's, and
  // whose presentation chip and colour follow the report (asserted below).
  const live = { ...doc().advisories[0], classification: 'active', corroborated: true };
  showHealth(doc({ advisories: [live, GROUND] }));
  const was = rows().map((row) => [
    row.getAttribute('data-presentation'),
    row.getAttribute('data-severity'),
    row.children[0].children.map((chip) => chip.textContent),
    row.children[1].textContent,
  ]);
  const byId = ['fault.no_ground', 'safety.ground_check'];
  click(dismissOf(rows()[0]));
  click(dismissOf(rowOf()));
  assert.deepEqual(rows(), []);

  // Opened on the Health tab's card — the Status card is away, every row
  // being dismissed and the report quiet.
  toggle(TAB);
  assert.equal(part(TAB, 'dismissed').hidden, false);
  assert.equal(toggleOf(TAB).getAttribute('aria-expanded'), 'true');
  assert.equal(toggleOf(TAB).textContent, 'Hide dismissed');
  assert.equal(revealedOf(TAB).length, 2);
  revealedOf(TAB).forEach((row, index) => {
    // Straight after the dismissal, the row with the presentation, severity
    // and chips it was dismissed with — and its meta line ending in the date
    // it was dismissed.
    assert.equal(row.getAttribute('data-presentation'), was[index][0]);
    assert.equal(row.getAttribute('data-severity'), was[index][1]);
    assert.deepEqual(
      row.children[0].children.map((chip) => chip.textContent),
      was[index][2],
    );
    const record = recordsOf(uid)[byId[index]];
    assert.equal(
      row.children[1].textContent,
      `${was[index][3]} · Dismissed ${dateLabel(record.dismissedAt / 1000)}`,
    );
    // Restore alone, in Dismiss's slot: no Dismiss, no Acknowledge, no failure
    // line — a dismissed row is restored before anything else is done to it.
    const restore = restoreOf(row);
    assert.deepEqual(actionChildren(row), [restore]);
    assert.equal(restore.type, 'button');
    assert.equal(restore.textContent, 'Restore');
    assert.equal(restore.getAttribute('aria-label'), `Restore ${was[index][2][0]}`);
    assert.equal(restore.disabled, false);
    assert.deepEqual(buttonsOf(row), [restore], 'no Dismiss and no Acknowledge');
    assert.equal(messageOf(row), null);
  });

  // The open state is the card's own: the Status card is still closed, and
  // nothing was written — a panel opening is no fact about the advisories.
  assert.equal(toggleOf(STATUS).getAttribute('aria-expanded'), 'false');
  assert.equal(part(STATUS, 'dismissed').hidden, true);

  // The report then acknowledges both. The rows stay exactly where they were
  // — hidden, acknowledgement being no part of the key — but what the panel
  // shows is not a picture stored at the dismissal: the severity is the one
  // they were dismissed with (the key's own fact), and the presentation chip
  // is the one the report gives now.
  showHealth(
    doc({
      advisories: [live, GROUND].map((entry) => ({ ...entry, acked: true })),
    }),
  );
  assert.deepEqual(rows(), [], 'still hidden, both');
  assert.equal(revealedNames(TAB).length, 2, 'and still in the panel');
  assert.equal(countOf(TAB), '2 advisories dismissed.');
  revealedOf(TAB).forEach((row) => {
    // `was` and `byId` are in the listed order the dismissal was read in.
    const index = chipOf(row, 'health-name').textContent === 'No ground' ? 0 : 1;
    const dismissedAs = was[index];
    assert.equal(
      row.getAttribute('data-presentation'),
      'acknowledged',
      `${byId[index]}: the chip the report gives now`,
    );
    assert.equal(
      row.getAttribute('data-severity'),
      dismissedAs[1],
      `${byId[index]}: the severity it was dismissed with`,
    );
    assert.deepEqual(
      row.children[0].children.map((chip) => chip.textContent),
      [dismissedAs[2][0], 'Acknowledged', dismissedAs[2][2]],
      `${byId[index]}: the name, today's chip, the severity chip it was dismissed with`,
    );
    // The meta line's date is the record's still, and the row is restorable.
    const record = recordsOf(uid)[byId[index]];
    assert.equal(
      row.children[1].textContent,
      `${dismissedAs[3]} · Dismissed ${dateLabel(record.dismissedAt / 1000)}`,
    );
    assert.equal(restoreOf(row).textContent, 'Restore');
  });
  assert.deepEqual(
    Object.keys(recordsOf(uid)).sort(),
    ['fault.no_ground', 'safety.ground_check'],
    'and the records stand',
  );

  // Hidden again: the panel goes, the rows with it, and the toggle reads as it
  // did — while the rows are as dismissed as before, and still disclosed.
  toggle(TAB);
  assert.equal(part(TAB, 'dismissed').hidden, true);
  assert.equal(toggleOf(TAB).getAttribute('aria-expanded'), 'false');
  assert.equal(toggleOf(TAB).textContent, 'Show dismissed');
  assert.equal(countOf(TAB), '2 advisories dismissed.');
});

test('Restore brings the row back on both cards, deletes its record, and the next report does not hide it again', (t) => {
  const uid = signIn(t);
  showHealth(twoRows());
  click(dismissOf(rows()[1]));
  toggle(STATUS);
  const restore = restoreOf(revealedOf(STATUS)[0]);
  assert.equal(restore.getAttribute('aria-label'), 'Restore Ground check');

  // One change to storage, and it is a removal: no record is left for the
  // account, so there is no entry to keep, and the key itself goes.
  localStorageShim.sets = 0;
  click(restore);

  assert.equal(
    stored(),
    null,
    'no record names the row — and no key, the account having none left',
  );
  assert.equal(localStorageShim.sets, 0, 'the store wrote nothing; it removed');
  for (const ids of [STATUS, TAB]) {
    assert.deepEqual(named(ids), ['No ground', 'Ground check'], 'the row is back on both cards');
    const back = rowNamed(ids, 'Ground check');
    assert.equal(back.getAttribute('data-presentation'), 'recorded');
    assert.equal(chipOf(back, 'health-severity').textContent, 'Warning');
    // The row it was, with the controls a listed row carries — and no note.
    assert.equal(dismissOf(back).textContent, 'Dismiss');
    assert.equal(ackOf(back).textContent, 'Acknowledge');
    assert.equal(restoreOf(back), null);
    assert.doesNotMatch(back.children[1].textContent, /Dismissed/);
    // With nothing hidden, the whole disclosure is gone.
    assert.equal(countOf(ids), '');
    assert.equal(toggleOf(ids).hidden, true);
    assert.equal(part(ids, 'dismissed').hidden, true);
    assert.deepEqual(revealedOf(ids), []);
  }
  // The summary is the list's own again: two records, named as the one class
  // they are.
  assert.equal(element('health-title').textContent, '2 recorded advisories');

  // The next reports find no record to hide it with.
  showHealth(twoRows());
  showHealth(doc());
  assert.deepEqual(named(STATUS), ['No ground']);
  assert.equal(stored(), null);

  // So it is a listed row again, and dismissible like any other.
  click(dismissOf(rowOf()));
  assert.deepEqual(rows(), []);
  assert.deepEqual(Object.keys(recordsOf(uid)), ['fault.no_ground']);
});

test('an unknown report discloses nothing and retires nothing', (t) => {
  signIn(t);
  click(dismissOf(rowOf()));
  toggle(TAB);
  assert.equal(part(TAB, 'dismissed').hidden, false);
  const before = stored();
  localStorageShim.sets = 0;

  // An outage of any kind: the disclosure goes with the report that supported
  // it — no line, no toggle, no panel, closed — and the records stand.
  for (const lost of [() => showHealth(null), showHealthError]) {
    lost();
    for (const ids of [STATUS, TAB]) {
      assert.equal(countOf(ids), '');
      assert.equal(toggleOf(ids).hidden, true);
      assert.equal(part(ids, 'dismissed').hidden, true);
      assert.deepEqual(revealedOf(ids), []);
      assert.equal(toggleOf(ids).getAttribute('aria-expanded'), 'false');
    }
  }
  assert.deepEqual(stored(), before, 'the records stand');
  assert.equal(localStorageShim.sets, 0, 'and nothing is written');

  // The report is back: the row is disclosed again, on a closed panel — the
  // open state lasted only while there was something to show.
  showHealth(doc());
  assert.equal(countOf(STATUS), '1 advisory dismissed.');
  assert.equal(toggleOf(STATUS).hidden, false);
  assert.equal(part(STATUS, 'dismissed').hidden, true);
  assert.equal(toggleOf(STATUS).getAttribute('aria-expanded'), 'false');
});

test('the open state is each card’s own, is never stored, and goes with sign-out', (t) => {
  signIn(t);
  click(dismissOf(rowOf()));
  const before = stored();
  const sets = localStorageShim.sets;

  toggle(TAB);
  assert.equal(part(TAB, 'dismissed').hidden, false);
  assert.equal(part(STATUS, 'dismissed').hidden, true, 'the other card is as it was');
  assert.deepEqual(stored(), before, 'opening a panel writes nothing');
  assert.equal(localStorageShim.sets, sets);

  // Sign-out: the next session finds the panel closed and the record where it
  // was.
  leaveStatus();
  assert.equal(part(TAB, 'dismissed').hidden, true);
  showHealth(doc());
  assert.equal(countOf(TAB), '1 advisory dismissed.');
  assert.equal(toggleOf(TAB).hidden, false);
  assert.equal(part(TAB, 'dismissed').hidden, true, 'the open state did not outlive the session');
  assert.deepEqual(stored(), before);
});

// ---------- the disclosure's focus and announcements ----------
//
// Every control the disclosure adds appears and disappears under the owner,
// so each owes a hand-off. The rule is the card's throughout: a focus the
// paint destroys or hides goes somewhere useful — never <body> — and a focus
// the owner keeps on a live element is never stolen.

// A third advisory, so a case can leave one listed while two are dismissed.
const STUCK = { ...doc().advisories[0], id: 'fault.stuck_relay' };
const threeRows = () => doc({ advisories: [...doc().advisories, GROUND, STUCK] });

test('Restore hands focus to the row it brought back, never to <body>', (t) => {
  signIn(t);
  showHealth(twoRows());
  click(dismissOf(rows()[1]));
  toggle(STATUS);
  const restore = restoreOf(revealedOf(STATUS)[0]);

  // Keyboard activation: focus is on the control when the click runs, and the
  // rebuild that follows destroys it with the panel's row.
  restore.focus({ preventScroll: true });
  assert.equal(document.activeElement, restore);
  focusLog.length = 0;
  click(restore);

  // The restored row, in the list, on the card the owner was on. (A row has
  // no id in this harness, so the log holds the empty string for it.)
  const back = rowNamed(STATUS, 'Ground check');
  assert.equal(document.activeElement, back);
  assert.deepEqual(back.focused, { preventScroll: true });
  assert.deepEqual(focusLog, ['']);
  assert.notEqual(document.activeElement, body);

  // Focusable for that one build alone: off the tab order, and no other row
  // is focusable at all.
  assert.equal(back.getAttribute('tabindex'), '-1');
  for (const row of rowsOf(STATUS)) {
    assert.equal(row.getAttribute('tabindex'), row === back ? '-1' : null);
  }

  // A pointer activation in a browser that does not focus buttons: the
  // control never held focus, and the hand-off is still owed — to the same row.
  signIn(t, 'uid-restore-pointer');
  showHealth(twoRows());
  click(dismissOf(rows()[1]));
  toggle(STATUS);
  body.focus({ preventScroll: true });
  focusLog.length = 0;
  assert.equal(document.activeElement, body);
  click(restoreOf(revealedOf(STATUS)[0]));
  assert.equal(document.activeElement, rowNamed(STATUS, 'Ground check'));
  assert.deepEqual(focusLog, ['']);

  // A focus the owner keeps on a live control elsewhere is left alone.
  signIn(t, 'uid-restore-live');
  showHealth(twoRows());
  click(dismissOf(rows()[1]));
  toggle(STATUS);
  const elsewhere = element('pause');
  elsewhere.focus({ preventScroll: true });
  focusLog.length = 0;
  click(restoreOf(revealedOf(STATUS)[0]));
  assert.deepEqual(named(STATUS), ['No ground', 'Ground check'], 'the row is back all the same');
  assert.equal(document.activeElement, elsewhere);
  assert.deepEqual(focusLog, [], 'no hand-off steals a live focus');
});

// ---------- a Restore outranks the card's other hand-offs ----------
//
// The restore hand-off is the owner's latest decision, so it is paid first.
// Two paths used to let the title's hand-off win the same render: the
// acknowledgement flag a live attempt on another row leaves behind, and — in
// a browser whose pointer press does not focus a button — a focus resting on
// a row or a listed row's control that the rebuild takes. Once the title had
// the focus, the restore hand-off saw a live element and stood down.

test('a Restore outranks the title: an acknowledgement in flight on another row', async (t) => {
  signIn(t);
  showHealth(threeRows());
  // Two dismissed, so the panel stays open after a restore, and a listed row
  // (No ground) keeps its own Acknowledge.
  click(dismissOf(rowNamed(STATUS, 'Ground check')));
  click(dismissOf(rowNamed(STATUS, 'Stuck relay')));
  toggle(STATUS);
  assert.deepEqual(revealedNames(STATUS), ['Stuck relay', 'Ground check']);

  // An attempt started from its own control, still in flight: the control's
  // disable displaced the focus, and the flag for it is the card's.
  const ack = ackOf(rowNamed(STATUS, 'No ground'));
  ack.focus({ preventScroll: true });
  click(ack);
  assert.equal(ack.textContent, 'Acknowledging…');
  assert.equal(document.activeElement, body, 'the disable displaced the focus');

  // The owner then moves to a Restore and presses Enter: the row that came
  // back takes the focus, not the card's title.
  const restore = restoreNamed(STATUS, 'Ground check');
  restore.focus({ preventScroll: true });
  focusLog.length = 0;
  click(restore);
  const back = rowNamed(STATUS, 'Ground check');
  assert.deepEqual(named(STATUS), ['No ground', 'Ground check'], 'the row is back');
  assert.equal(document.activeElement, back, 'the restored row outranks the title');
  assert.deepEqual(back.focused, { preventScroll: true });
  assert.deepEqual(focusLog, [''], 'one hand-off, to the row: the title never took it');
  assert.equal(back.getAttribute('tabindex'), '-1');
  assert.notEqual(document.activeElement, body);

  // The attempt's refusal then lands on its own row — read from the row the
  // rebuild just made, since the restore took the node it started on.
  await flush();
  const settled = ackOf(rowNamed(STATUS, 'No ground'));
  assert.notEqual(settled, ack, 'a rebuilt row, so a new control');
  assert.equal(settled.textContent, 'Acknowledge');
  assert.equal(settled.disabled, false);
  assert.equal(messageOf(rowNamed(STATUS, 'No ground')).hidden, false, 'the reason is shown');
  // Nothing rebuilds for it, and a live focus is not stolen.
  assert.equal(document.activeElement, back, 'the refusal moves nothing');
  assert.deepEqual(focusLog, [''], 'and nothing else moved');

  // A focus the owner keeps on a live element elsewhere is never stolen, with
  // the same flag standing: the Restore is taken by pointer, as a browser
  // that does not focus buttons takes it.
  signIn(t, 'uid-outranks-live');
  showHealth(threeRows());
  click(dismissOf(rowNamed(STATUS, 'Ground check')));
  click(dismissOf(rowNamed(STATUS, 'Stuck relay')));
  toggle(STATUS);
  const flying = ackOf(rowNamed(STATUS, 'No ground'));
  flying.focus({ preventScroll: true });
  click(flying);
  assert.equal(flying.textContent, 'Acknowledging…');
  const elsewhere = element('pause');
  elsewhere.focus({ preventScroll: true });
  focusLog.length = 0;
  click(restoreNamed(STATUS, 'Ground check'), { detail: 1 });
  assert.deepEqual(named(STATUS), ['No ground', 'Ground check'], 'restored all the same');
  assert.equal(document.activeElement, elsewhere);
  assert.deepEqual(focusLog, [], 'no hand-off steals a live focus');

  // The same flag, and the last hidden row: the panel closes under the
  // restore, and the row still takes the focus.
  signIn(t, 'uid-outranks-last');
  showHealth(threeRows());
  click(dismissOf(rowNamed(STATUS, 'Ground check')));
  toggle(STATUS);
  const lastAck = ackOf(rowNamed(STATUS, 'No ground'));
  lastAck.focus({ preventScroll: true });
  click(lastAck);
  assert.equal(lastAck.textContent, 'Acknowledging…');
  const last = restoreNamed(STATUS, 'Ground check');
  last.focus({ preventScroll: true });
  focusLog.length = 0;
  click(last);
  assert.equal(part(STATUS, 'dismissed').hidden, true, 'the panel closed with its last row');
  assert.equal(toggleOf(STATUS).hidden, true);
  assert.equal(countOf(STATUS), '');
  assert.deepEqual(
    named(STATUS),
    ['No ground', 'Stuck relay', 'Ground check'],
    'the whole list is back',
  );
  assert.equal(document.activeElement, rowNamed(STATUS, 'Ground check'));
  assert.deepEqual(focusLog, ['']);
  assert.notEqual(document.activeElement, body);
  await flush();
  assert.equal(
    document.activeElement,
    rowNamed(STATUS, 'Ground check'),
    'the refusal lands and nothing moves',
  );
  assert.deepEqual(focusLog, ['']);
});

test('a Restore outranks the title: a focus resting on a row or control the rebuild takes', (t) => {
  // The clock is held, so the pointer guard's window can be shown to lapse
  // between two pointer restores.
  mock.timers.enable({ apis: ['Date'], now: Date.now() });
  t.after(() => mock.timers.reset());
  signIn(t);
  showHealth(threeRows());
  // Dismissed by keyboard, so no window is open when the case proper begins.
  click(dismissOf(rowNamed(STATUS, 'Ground check')));
  click(dismissOf(rowNamed(STATUS, 'Stuck relay')));
  toggle(STATUS);
  assert.deepEqual(revealedNames(STATUS), ['Stuck relay', 'Ground check']);

  // A pointer press in a browser that does not focus a button, with nothing
  // focused: the control never holds the focus, and the first restore is
  // still owed its hand-off.
  body.focus({ preventScroll: true });
  focusLog.length = 0;
  click(restoreNamed(STATUS, 'Ground check'), { detail: 1 });
  const first = rowNamed(STATUS, 'Ground check');
  assert.equal(document.activeElement, first);
  assert.equal(first.getAttribute('tabindex'), '-1');
  assert.deepEqual(focusLog, ['']);

  // The focus rests on that row — the browser has not moved it — while the
  // next Restore is pressed by pointer, past the guard's window. The rebuild
  // takes the first row with the rest of the list, and the row that just came
  // back takes the focus.
  mock.timers.tick(700);
  focusLog.length = 0;
  click(restoreNamed(STATUS, 'Stuck relay'), { detail: 1 });
  const second = rowNamed(STATUS, 'Stuck relay');
  assert.deepEqual(named(STATUS), ['No ground', 'Stuck relay', 'Ground check']);
  assert.equal(document.activeElement, second, 'the row that just came back');
  assert.deepEqual(second.focused, { preventScroll: true });
  assert.deepEqual(focusLog, [''], 'one hand-off, to the row');
  assert.equal(second.getAttribute('tabindex'), '-1');
  // The first row is a plain row again: focusable for one build alone. Read
  // from the list, which was rebuilt — `first` is the node that went.
  const again = rowNamed(STATUS, 'Ground check');
  assert.notEqual(again, first, 'the list was rebuilt');
  assert.equal(again.getAttribute('tabindex'), null);
  for (const row of rowsOf(STATUS)) {
    assert.equal(row.getAttribute('tabindex'), row === second ? '-1' : null);
  }
  assert.notEqual(document.activeElement, body);
  assert.equal(countOf(STATUS), '', 'nothing left to disclose');

  // The same, with the focus resting on a listed row's own control: the
  // rebuild destroys that Dismiss, and the restored row still takes it.
  signIn(t, 'uid-outranks-control');
  showHealth(threeRows());
  click(dismissOf(rowNamed(STATUS, 'Ground check')));
  toggle(STATUS);
  const dismiss = dismissOf(rowNamed(STATUS, 'No ground'));
  dismiss.focus({ preventScroll: true });
  assert.equal(document.activeElement, dismiss);
  focusLog.length = 0;
  click(restoreNamed(STATUS, 'Ground check'), { detail: 1 });
  assert.deepEqual(named(STATUS), ['No ground', 'Stuck relay', 'Ground check']);
  assert.equal(document.activeElement, rowNamed(STATUS, 'Ground check'));
  assert.deepEqual(focusLog, ['']);
  assert.notEqual(document.activeElement, body);
});

test('a focused restored row hands focus to the title when a later rebuild takes it', (t) => {
  signIn(t);
  showHealth(twoRows());
  click(dismissOf(rows()[1]));
  toggle(STATUS);
  // Restored from the control with the focus on it, so the row starts out
  // holding it.
  const restore = restoreOf(revealedOf(STATUS)[0]);
  restore.focus({ preventScroll: true });
  click(restore);
  const back = rowNamed(STATUS, 'Ground check');
  assert.equal(document.activeElement, back);

  // An unchanged report keeps the row — and the focus on it — exactly where
  // they are.
  focusLog.length = 0;
  showHealth(twoRows());
  assert.equal(document.activeElement, back, 'the same row node survives an unchanged list');
  assert.deepEqual(focusLog, []);

  // One that changes the list rebuilds it: the row the owner was on goes with
  // the rest, and the card's title takes the focus, as it does for any control
  // a rebuild destroys.
  showHealth(threeRows());
  assert.equal(focusLog.at(-1), 'health-title');
  assert.equal(document.activeElement, element('health-title'));
  assert.notEqual(document.activeElement, body);
  // And the rebuilt rows are plain rows again.
  for (const row of rowsOf(STATUS)) {
    assert.equal(
      row.getAttribute('tabindex'),
      null,
      'a focusable row is built for one hand-off only',
    );
  }
});

test('a Restore from the all-dismissed card hands focus to the row it brings back', (t) => {
  // With every row dismissed the list is hidden, because it is empty: the card
  // the reference charger shows, and the Health tab's whenever the report is
  // quiet. The row a Restore brings back is handed its focus as it is built,
  // and nothing inside a hidden list can take a focus (`rendered`, in the
  // harness). So the list is shown for the rows it is about to hold before
  // they are built; paid into the hidden list first, the hand-off was silently
  // lost and the focus stayed on <body>. Every way a Restore is taken lands on
  // the row — from the control, and from nothing focused.
  const allDismissed = (uid) => {
    signIn(t, uid);
    showHealth(doc());
    click(dismissOf(rowOf()));
    assert.deepEqual(rows(), [], 'every row dismissed');
    assert.equal(element('health-card').hidden, true, 'quiet: off Status');
    assert.equal(element(TAB.list).hidden, true, 'and nothing listed, so the list is hidden');
    assert.equal(countOf(TAB), '1 advisory dismissed.');
    toggle(TAB);
    assert.equal(part(TAB, 'dismissed').hidden, false, 'the panel is open');
    assert.equal(revealedOf(TAB).length, 1);
  };

  // From the control, by keyboard: the rebuild destroys the Restore with its
  // row, and the restored row takes the focus — in the list that was hidden.
  allDismissed('uid-from-empty-keyboard');
  const restore = restoreOf(revealedOf(TAB)[0]);
  restore.focus({ preventScroll: true });
  assert.equal(document.activeElement, restore);
  focusLog.length = 0;
  click(restore);
  let back = rowNamed(TAB, 'No ground');
  assert.equal(document.activeElement, back, 'the restored row, never <body>');
  assert.deepEqual(back.focused, { preventScroll: true });
  assert.deepEqual(focusLog, [''], 'one hand-off, to the row');
  assert.equal(back.getAttribute('tabindex'), '-1');
  assert.equal(element(TAB.list).hidden, false, 'the list is back, and shown');
  assert.equal(toggleOf(TAB).hidden, true, 'with nothing left to disclose');
  assert.equal(part(TAB, 'dismissed').hidden, true);
  assert.equal(countOf(TAB), '');
  assert.notEqual(document.activeElement, body);

  // By pointer with nothing focused, as a browser whose press moves no focus
  // takes it: no control ever held the focus, and the hand-off is still owed.
  allDismissed('uid-from-empty-pointer');
  body.focus({ preventScroll: true });
  assert.equal(document.activeElement, body);
  focusLog.length = 0;
  click(restoreOf(revealedOf(TAB)[0]), { detail: 1 });
  back = rowNamed(TAB, 'No ground');
  assert.equal(document.activeElement, back, 'the restored row, never <body>');
  assert.deepEqual(back.focused, { preventScroll: true });
  assert.deepEqual(focusLog, [''], 'one hand-off, to the row');
  assert.notEqual(document.activeElement, body);
});

test('a Restore that hides the toggle under the focus hands it to the restored row', async (t) => {
  // The panel opened from the toggle, by keyboard, so the focus is on it; a
  // Restore is then taken by pointer in a browser whose press does not focus a
  // button, and it is the last hidden row: the paint hides the toggle with the
  // focus still on it. That focus is the restored row's — the owner's latest
  // decision. It must land there whether the engine drops a hidden node's
  // focus in the hide itself (`at once`: Chromium) or in its own time
  // (`deferred`); in the second case the shared fell-away test still sees the
  // toggle when the hand-off is paid, so the fact is read before the hide and
  // carried to `paint`.
  t.after(() => {
    fixup = 'deferred';
  });
  for (const engine of ['at once', 'deferred']) {
    fixup = engine;
    // One row dismissed and two listed, so only the toggle is at issue.
    signIn(t, `uid-toggle-last-${engine}`);
    showHealth(threeRows());
    click(dismissOf(rowNamed(STATUS, 'Ground check')));
    toggleOf(STATUS).focus({ preventScroll: true });
    toggle(STATUS);
    assert.equal(document.activeElement, toggleOf(STATUS), 'the panel opened under the focus');
    focusLog.length = 0;
    click(restoreNamed(STATUS, 'Ground check'), { detail: 1 });
    assert.equal(toggleOf(STATUS).hidden, true, `${engine}: nothing left to disclose`);
    assert.equal(
      document.activeElement,
      rowNamed(STATUS, 'Ground check'),
      `${engine}: the restored row takes the focus`,
    );
    assert.deepEqual(rowNamed(STATUS, 'Ground check').focused, { preventScroll: true });
    assert.deepEqual(focusLog, [''], `${engine}: one hand-off, to the row`);
    assert.notEqual(document.activeElement, toggleOf(STATUS));
    assert.notEqual(document.activeElement, body);

    // Not the last hidden row: the toggle stays, and keeps the focus — a
    // control the owner is on is never stolen from.
    signIn(t, `uid-toggle-keeps-${engine}`);
    showHealth(threeRows());
    click(dismissOf(rowNamed(STATUS, 'Ground check')));
    click(dismissOf(rowNamed(STATUS, 'Stuck relay')));
    toggleOf(STATUS).focus({ preventScroll: true });
    toggle(STATUS);
    focusLog.length = 0;
    click(restoreNamed(STATUS, 'Ground check'), { detail: 1 });
    assert.equal(toggleOf(STATUS).hidden, false, `${engine}: one row is still dismissed`);
    assert.equal(document.activeElement, toggleOf(STATUS), `${engine}: the toggle keeps it`);
    assert.deepEqual(focusLog, [], `${engine}: no hand-off steals a live focus`);

    // Outranking the title: an acknowledgement in flight on another row when
    // the Restore is taken. That render owes the title a hand-off too, and the
    // restore's is paid first. (The panel is opened before the attempt, and
    // the focus is moved back to the toggle with no render in between, so the
    // flag still stands.)
    signIn(t, `uid-toggle-outranks-${engine}`);
    showHealth(threeRows());
    click(dismissOf(rowNamed(STATUS, 'Ground check')));
    toggle(STATUS);
    const ack = ackOf(rowNamed(STATUS, 'No ground'));
    ack.focus({ preventScroll: true });
    click(ack);
    assert.equal(ack.textContent, 'Acknowledging…');
    toggleOf(STATUS).focus({ preventScroll: true });
    focusLog.length = 0;
    click(restoreNamed(STATUS, 'Ground check'), { detail: 1 });
    assert.equal(toggleOf(STATUS).hidden, true);
    assert.equal(
      document.activeElement,
      rowNamed(STATUS, 'Ground check'),
      `${engine}: the restored row outranks the title`,
    );
    assert.deepEqual(focusLog, [''], `${engine}: the title never took it`);
    assert.notEqual(document.activeElement, body);
    // The attempt's refusal then lands on its own row and moves nothing.
    await flush();
    assert.equal(document.activeElement, rowNamed(STATUS, 'Ground check'));
    assert.deepEqual(focusLog, ['']);

    // A focus the owner keeps on a live control elsewhere is left alone.
    signIn(t, `uid-toggle-live-${engine}`);
    showHealth(threeRows());
    click(dismissOf(rowNamed(STATUS, 'Ground check')));
    toggleOf(STATUS).focus({ preventScroll: true });
    toggle(STATUS);
    const elsewhere = element('pause');
    elsewhere.focus({ preventScroll: true });
    focusLog.length = 0;
    click(restoreNamed(STATUS, 'Ground check'), { detail: 1 });
    assert.deepEqual(
      named(STATUS),
      ['No ground', 'Stuck relay', 'Ground check'],
      'restored all the same',
    );
    assert.equal(toggleOf(STATUS).hidden, true);
    assert.equal(document.activeElement, elsewhere);
    assert.deepEqual(focusLog, [], `${engine}: no hand-off steals a live focus`);

    // On the all-dismissed card — the two together: the list was hidden, and
    // the toggle is hidden under the focus by the same paint.
    signIn(t, `uid-toggle-empty-${engine}`);
    showHealth(doc());
    click(dismissOf(rowOf()));
    assert.equal(element(TAB.list).hidden, true);
    toggleOf(TAB).focus({ preventScroll: true });
    toggle(TAB);
    focusLog.length = 0;
    click(restoreOf(revealedOf(TAB)[0]), { detail: 1 });
    assert.equal(toggleOf(TAB).hidden, true);
    assert.equal(document.activeElement, rowNamed(TAB, 'No ground'), `${engine}: the restored row`);
    assert.deepEqual(focusLog, ['']);
    assert.notEqual(document.activeElement, body);
  }
});

test('under an open gate the last-row Dismiss keeps the card on Status, the toggle beneath its title', (t) => {
  signIn(t);
  // A safety gate the gateway has not answered yet: the amber "Health
  // incomplete", which is news — so the card stays on Status with every row
  // dismissed.
  const open = { settings_known: false, relay_health_known: true };
  showHealth(doc({ gates: open }));
  const dismiss = dismissOf(rowOf());
  dismiss.focus({ preventScroll: true });
  click(dismiss);

  assert.equal(element('health-card').hidden, false, 'an amber gate keeps the card on Status');
  assert.equal(element('health-title').textContent, 'Health incomplete');
  assert.equal(countOf(STATUS), '1 advisory dismissed.');
  assert.equal(toggleOf(STATUS).hidden, false, 'the disclosure sits beneath the headline');
  // Today's hand-off: the title. From there the next Tab stop is the toggle —
  // read from the markup in status-health.test.js, as a stub cannot walk a tab
  // order.
  assert.equal(focusLog.at(-1), 'health-title');
  assert.equal(document.activeElement, element('health-title'));
  assert.deepEqual(element('health-title').focused, { preventScroll: true });
  assert.notEqual(document.activeElement, body);
});

test('Hide dismissed pressed while a Restore holds the focus hands it to the toggle', (t) => {
  signIn(t);
  showHealth(threeRows());
  click(dismissOf(rows()[1]));
  toggle(TAB);
  const restore = restoreOf(revealedOf(TAB)[0]);
  restore.focus({ preventScroll: true });
  assert.equal(document.activeElement, restore);

  // A pointer press on the toggle in a browser that does not focus buttons:
  // focus is still on the Restore the panel is about to hide.
  focusLog.length = 0;
  toggle(TAB, { detail: 1 });
  assert.equal(part(TAB, 'dismissed').hidden, true);
  assert.deepEqual(focusLog, ['charger-health-dismissed-toggle']);
  assert.equal(document.activeElement, toggleOf(TAB));
  assert.deepEqual(toggleOf(TAB).focused, { preventScroll: true });
  assert.notEqual(document.activeElement, body);

  // By keyboard, the focus is on the toggle already: the panel opens and
  // closes and nothing moves. The control announces itself through
  // `aria-expanded` on the button the owner is on.
  toggle(TAB);
  assert.equal(part(TAB, 'dismissed').hidden, false, 'open again');
  assert.equal(toggleOf(TAB).getAttribute('aria-expanded'), 'true');
  assert.equal(document.activeElement, toggleOf(TAB), 'the toggle keeps the focus');
  assert.equal(focusLog.length, 1, 'and no focus moved');
  toggle(TAB);
  assert.equal(part(TAB, 'dismissed').hidden, true);
  assert.equal(toggleOf(TAB).getAttribute('aria-expanded'), 'false');
  assert.equal(focusLog.length, 1);
});

test('a snapshot that empties the disclosure under a focused control hands focus to the title', (t) => {
  const uid = signIn(t);
  // Under a Restore, with the panel open: the charger re-rates the dismissed
  // advisory, so it is listed again and there is nothing left to disclose.
  showHealth(threeRows());
  click(dismissOf(rowNamed(STATUS, 'Ground check')));
  toggle(TAB);
  restoreOf(revealedOf(TAB)[0]).focus({ preventScroll: true });
  focusLog.length = 0;
  showHealth(
    doc({ advisories: [...doc().advisories, { ...GROUND, severity: 'critical' }, STUCK] }),
  );
  for (const ids of [STATUS, TAB]) {
    assert.equal(part(ids, 'dismissed').hidden, true);
    assert.equal(toggleOf(ids).hidden, true);
    assert.equal(countOf(ids), '');
    assert.deepEqual(revealedOf(ids), []);
  }
  // The re-rated advisory retired its record, and it was the account's only
  // one: nothing is left, so the key itself is gone.
  assert.equal(recordsOf(uid), null);
  assert.deepEqual(focusLog, ['charger-health-title']);
  assert.equal(document.activeElement, element('charger-health-title'));
  assert.notEqual(document.activeElement, body);

  // Under the toggle, with the panel closed: dismissed again at its new
  // rating, then the charger puts it back — and the toggle goes with the
  // disclosure it belonged to.
  click(dismissOf(rowNamed(TAB, 'Ground check')));
  toggleOf(TAB).focus({ preventScroll: true });
  assert.equal(toggleOf(TAB).hidden, false);
  focusLog.length = 0;
  showHealth(threeRows());
  assert.equal(toggleOf(TAB).hidden, true);
  assert.equal(document.activeElement, element('charger-health-title'));
  assert.deepEqual(focusLog, ['charger-health-title']);

  // A panel rebuilt under a focused Restore — another dismissed row changed,
  // and the one the owner was on did not. Its control is a new node with the
  // rebuild all the same, so the title takes the focus, as for any control.
  click(dismissOf(rowNamed(TAB, 'Ground check')));
  click(dismissOf(rowNamed(TAB, 'Stuck relay')));
  toggle(TAB);
  assert.equal(
    part(TAB, 'dismissed').hidden,
    false,
    'open, as it must be for a Restore to hold focus',
  );
  assert.equal(revealedOf(TAB).length, 2);
  restoreOf(revealedOf(TAB)[1]).focus({ preventScroll: true });
  assert.equal(document.activeElement.textContent, 'Restore');
  focusLog.length = 0;
  showHealth(doc({ advisories: [...doc().advisories, GROUND, { ...STUCK, severity: 'warning' }] }));
  assert.equal(
    part(TAB, 'dismissed').hidden,
    false,
    'one row is still dismissed, so it stays open',
  );
  assert.deepEqual(
    revealedOf(TAB).map((row) => chipOf(row, 'health-name').textContent),
    ['Ground check'],
    'rebuilt with the row that did not change',
  );
  assert.equal(document.activeElement, element('charger-health-title'));
  assert.deepEqual(focusLog, ['charger-health-title']);
});

test('an unchanged report leaves a focused Restore where it is', (t) => {
  // The card's one focus rule: a focus the owner keeps on a live element is
  // never stolen. The commonest render of all is one that changes nothing — the
  // bridge writes status on a heartbeat, and `renderStatus()` ends in
  // `renderHealth()` — and on it the Restore controls of an open panel are
  // exactly the nodes they were. So the panel's hand-off is owed only by a
  // render that rebuilt it or closed it; paid on every paint instead, it took
  // the focus off a Restore and put it on the card's title on a timer, before
  // the owner could press Enter. Each of the four ends is checked on both
  // cards, under both engine timings.
  t.after(() => {
    fixup = 'deferred';
  });
  for (const engine of ['at once', 'deferred']) {
    fixup = engine;
    for (const ids of [STATUS, TAB]) {
      const when = `${engine}: ${ids.card}`;
      signIn(t, `uid-restore-kept-${engine}-${ids.card}`);
      showHealth(threeRows());
      click(dismissOf(rowNamed(ids, 'Ground check')));
      toggle(ids);
      const restore = restoreOf(revealedOf(ids)[0]);
      restore.focus({ preventScroll: true });
      assert.equal(document.activeElement, restore);

      // The identical report: the panel is neither rebuilt nor closed, so
      // nothing is owed and nothing moves.
      focusLog.length = 0;
      showHealth(threeRows());
      assert.equal(document.activeElement, restore, `${when}: the Restore keeps the focus`);
      assert.deepEqual(focusLog, [], `${when}: a render that changes nothing owes no hand-off`);
      assert.notEqual(document.activeElement, body, `${when}: and never <body>`);

      // A second dismissal rebuilds the panel under that Restore: its control
      // is a new node with the rest, so the title takes the focus, as it does
      // for any control a rebuild destroys.
      click(dismissOf(rowNamed(ids, 'Stuck relay')));
      assert.equal(
        document.activeElement,
        element(ids.title),
        `${when}: a rebuilt panel hands it on`,
      );
      assert.notEqual(document.activeElement, body, `${when}: and never <body>`);

      // Hide dismissed pressed while a Restore holds the focus: the panel
      // closes, and the control that closed it keeps the focus — a pointer
      // press, in a browser whose press does not focus a button.
      restoreOf(revealedOf(ids)[0]).focus({ preventScroll: true });
      focusLog.length = 0;
      toggle(ids, { detail: 1 });
      assert.equal(part(ids, 'dismissed').hidden, true, `${when}: closed`);
      assert.equal(document.activeElement, toggleOf(ids), `${when}: the toggle keeps it`);
      assert.deepEqual(focusLog, [toggleOf(ids).id], `${when}: the toggle, once`);
      assert.notEqual(document.activeElement, body, `${when}: and never <body>`);

      // A snapshot that empties the disclosure under that Restore: the control
      // the owner was on is gone with every row in it, so the title takes the
      // focus. (The charger re-rates both dismissed advisories, which retires
      // their records.)
      toggle(ids);
      restoreOf(revealedOf(ids)[0]).focus({ preventScroll: true });
      focusLog.length = 0;
      showHealth(
        doc({
          advisories: [
            ...doc().advisories,
            { ...GROUND, severity: 'critical' },
            { ...STUCK, severity: 'warning' },
          ],
        }),
      );
      assert.deepEqual(revealedOf(ids), [], `${when}: the disclosure emptied`);
      assert.equal(document.activeElement, element(ids.title), `${when}: the title takes it`);
      assert.deepEqual(focusLog, [element(ids.title).id], `${when}: the title, once`);
      assert.notEqual(document.activeElement, body, `${when}: and never <body>`);
    }
  }
});

test('a snapshot that empties the list under a listed row’s control hands focus to the title', (t) => {
  // The other half of the same rule, on the list a rebuild replaces: the
  // control is a listed row's own Dismiss, tabbed to and not pressed, and the
  // snapshot lists nothing at all, so the rebuild takes the row with it.
  //
  // This pins the outcome, not the order that produces it: the stub's `at once`
  // model drops the focus of the *node* that hides, never of a descendant, so a
  // list hidden before the two facts are read is invisible here. That edge is
  // pinned from source in the no-write pin above; this is what it protects.
  t.after(() => {
    fixup = 'deferred';
  });
  for (const engine of ['at once', 'deferred']) {
    fixup = engine;
    const uid = signIn(t, `uid-list-emptied-${engine}`);
    showHealth(threeRows());
    dismissOf(rowNamed(TAB, 'Ground check')).focus({ preventScroll: true });
    focusLog.length = 0;
    showHealth(doc({ advisories: [] }));
    assert.deepEqual(recordsOf(uid), null, 'nothing was dismissed, so there is no record');
    assert.equal(rowsOf(TAB).length, 0, `${engine}: the list is empty`);
    assert.equal(element(TAB.list).hidden, true, `${engine}: and hidden`);
    assert.equal(document.activeElement, element(TAB.title), `${engine}: the title takes it`);
    assert.deepEqual(focusLog, [element(TAB.title).id], `${engine}: the title, once`);
    assert.notEqual(document.activeElement, body, `${engine}: and never <body>`);
  }
});

test('a card that leaves Status with the focus on the toggle or on a Restore takes it to the panel', (t) => {
  signIn(t);
  const open = { settings_known: false, relay_health_known: true };
  showHealth(doc({ gates: open }));
  click(dismissOf(rowOf()));
  assert.equal(element('health-card').hidden, false, 'the amber gate keeps it there');

  // On the toggle, when the gate closes: every row dismissed on a complete
  // report is quiet, and the card leaves.
  toggleOf(STATUS).focus({ preventScroll: true });
  focusLog.length = 0;
  showHealth(doc());
  assert.equal(element('health-card').hidden, true);
  assert.deepEqual(focusLog, ['panel-status']);
  assert.equal(document.activeElement, element('panel-status'));

  // On a Restore, with the panel open, on the same transition.
  showHealth(doc({ gates: open }));
  assert.equal(element('health-card').hidden, false, 'the amber gate brings it back');
  toggle(STATUS);
  restoreOf(revealedOf(STATUS)[0]).focus({ preventScroll: true });
  focusLog.length = 0;
  showHealth(doc());
  assert.equal(element('health-card').hidden, true);
  assert.deepEqual(focusLog, ['panel-status']);
  assert.equal(document.activeElement, element('panel-status'));
  // Never the card's own title: it is inside the card that just hid.
  assert.equal(focusLog.includes('health-title'), false);
  assert.notEqual(document.activeElement, body);
});

// ---------- the pointer guard, shared ----------
//
// The window a Dismiss opens (the double-click guard above) is every local
// control's: Restore and the disclosure toggle both move something under the
// pointer at once — the next dismissed row's Restore slides up, and the count
// line and the toggle move up into an emptied list's place — so a tap that
// lands twice must not reach what has just arrived. The clock is held in
// every case here, so the window can be shown to open and to lapse.

test('a double-tap on Restore restores one row, not the one that slides under the pointer', (t) => {
  mock.timers.enable({ apis: ['Date'], now: Date.now() });
  t.after(() => mock.timers.reset());
  const uid = signIn(t);
  showHealth(threeRows());
  // Dismissed by keyboard, so no window is open when the case proper begins.
  click(dismissOf(rowNamed(STATUS, 'Ground check')));
  click(dismissOf(rowNamed(STATUS, 'Stuck relay')));
  toggle(TAB);
  assert.equal(revealedOf(TAB).length, 2);

  // A pointer tap on the first dismissed row's Restore. The panel rebuilds at
  // once, and the next row's Restore takes its place — where the second tap
  // of the same gesture lands.
  click(restoreOf(revealedOf(TAB)[0]), { detail: 1 });
  assert.equal(revealedOf(TAB).length, 1);
  const survivor = chipOf(revealedOf(TAB)[0], 'health-name').textContent;
  click(restoreOf(revealedOf(TAB)[0]), { detail: 1 });
  assert.equal(revealedOf(TAB).length, 1, 'the second tap of the gesture is ignored');
  assert.equal(chipOf(revealedOf(TAB)[0], 'health-name').textContent, survivor);
  assert.equal(countOf(TAB), '1 advisory dismissed.');
  assert.equal(Object.keys(recordsOf(uid)).length, 1, 'one record gone, one standing');

  // One window for every card: a tap on the other card's Restore is ignored
  // too, with its panel open and the same row under the pointer.
  toggle(STATUS);
  click(restoreOf(revealedOf(STATUS)[0]), { detail: 1 });
  assert.equal(revealedOf(STATUS).length, 1, 'the window one card opened guards the other');
  assert.equal(countOf(STATUS), '1 advisory dismissed.');

  // The keyboard is never guarded: taken at once, inside the window.
  click(restoreOf(revealedOf(TAB)[0]));
  assert.equal(countOf(TAB), '', 'and with the last row back, nothing is left to disclose');

  // At the window's end the pointer is trusted again.
  showHealth(doc({ advisories: [] }));
  showHealth(threeRows());
  click(dismissOf(rowNamed(STATUS, 'Ground check')));
  toggle(TAB);
  mock.timers.tick(500);
  click(restoreOf(revealedOf(TAB)[0]), { detail: 1 });
  assert.equal(countOf(TAB), '');
});

test('a pointer tap on the toggle is ignored inside the window a Dismiss opened', (t) => {
  mock.timers.enable({ apis: ['Date'], now: Date.now() });
  t.after(() => mock.timers.reset());
  signIn(t);
  showHealth(twoRows());
  // One row dismissed by keyboard, so that a single pointer tap empties the
  // list — and moves the count line and the toggle up into its place, under
  // the pointer.
  click(dismissOf(tabRows()[0]));
  assert.deepEqual(named(TAB), ['Ground check'], 'one row left, and it is the one to go');
  click(dismissOf(tabRows()[0]), { detail: 1 });
  assert.deepEqual(tabRows(), []);
  assert.equal(toggleOf(TAB).hidden, false, 'the toggle is now where the list was');

  // The second tap of the same gesture lands on it: not a decision the owner
  // made, so the panel stays closed — on the other card as well.
  toggle(TAB, { detail: 1 });
  assert.equal(part(TAB, 'dismissed').hidden, true);
  assert.equal(toggleOf(TAB).getAttribute('aria-expanded'), 'false');
  toggle(STATUS, { detail: 1 });
  assert.equal(part(STATUS, 'dismissed').hidden, true, 'one window for every card');

  // At the window's end the pointer is trusted again.
  mock.timers.tick(500);
  toggle(TAB, { detail: 1 });
  assert.equal(part(TAB, 'dismissed').hidden, false);
});

test('a double-tap on the toggle opens the panel once, and the keyboard is never guarded', (t) => {
  mock.timers.enable({ apis: ['Date'], now: Date.now() });
  t.after(() => mock.timers.reset());
  signIn(t);
  showHealth(twoRows());
  click(dismissOf(tabRows()[1]));

  // A toggle tapped twice would open its panel and close it again inside one
  // gesture; the second tap is ignored, and the panel stays open.
  toggle(TAB, { detail: 1 });
  assert.equal(part(TAB, 'dismissed').hidden, false);
  toggle(TAB, { detail: 1 });
  assert.equal(part(TAB, 'dismissed').hidden, false, 'still open');
  assert.equal(toggleOf(TAB).getAttribute('aria-expanded'), 'true');

  // The keyboard carries no click count: taken at once, inside the window the
  // pointer opened — on the toggle and on a Restore alike.
  toggle(TAB);
  assert.equal(part(TAB, 'dismissed').hidden, true, 'closed by keyboard, inside the window');
  toggle(TAB);
  assert.equal(part(TAB, 'dismissed').hidden, false);
  click(restoreOf(revealedOf(TAB)[0]));
  assert.equal(countOf(TAB), '', 'restored by keyboard, inside the window');

  // The pointer again, on a fresh dismissal, at the window's end: trusted.
  click(dismissOf(tabRows()[1]));
  assert.equal(toggleOf(TAB).hidden, false);
  mock.timers.tick(500);
  toggle(TAB, { detail: 1 });
  assert.equal(part(TAB, 'dismissed').hidden, false, 'the tap after the window is taken');
});

test('sign-out drops the guard for the toggle too: the next session’s first tap is taken', (t) => {
  mock.timers.enable({ apis: ['Date'], now: Date.now() });
  t.after(() => mock.timers.reset());
  const uid = signIn(t);
  showHealth(twoRows());
  click(dismissOf(tabRows()[0]), { detail: 1 });

  // Sign out and back in inside the window, then tap the toggle: the last
  // session's gesture guards nothing.
  switchTo('');
  switchTo(uid);
  showHealth(twoRows());
  assert.equal(countOf(TAB), '1 advisory dismissed.');
  toggle(TAB, { detail: 1 });
  assert.equal(part(TAB, 'dismissed').hidden, false, 'the first tap of the session is taken');
});
