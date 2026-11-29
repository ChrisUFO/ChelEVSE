import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { DISMISSALS_KEY } from '../../web/js/health-dismissals.js';

// Health cards over one report.
//
// The card's painter is host-scoped: `createHealthCard`
// (web/js/screens/health-card.js) makes one card's worth of state — the nodes
// it addresses, its row maps, its list signature, its focus ids, its retry flag
// — while what it paints is the module's and single: the report (the
// `status/notifications` document and its listener's failure), whether it has
// arrived this session, the acknowledgement tracker, the dismissal store, the
// account and the double-click guard. Two screens make one card each; those
// two are driven together in test/web/status-health.test.js and
// test/web/status-ack.test.js. This file makes more, with ids of their own, to
// pin that the seam is where the module says it is — what must be each card's
// own is, and what must be one is — and the factory's contract for a host.
//
// The harness is the repo's module-mock-free stub (the one
// test/web/status-error.test.js proves, with the focus fix-up rule
// test/web/status-ack.test.js adds): one stub element per id, every lookup
// deferred to render time, then a plain `await import` of the real modules — so
// every card here is made by the shipping factory, and the first is the Status
// screen's own instance, driven through the Status screen's own functions.
// What this cannot see: layout, real DOM events, a screen reader.
//
// The cases run in order on the one report, as the Status screen's own suites
// do: nothing here depends on a card made by an earlier case except where a
// case says so.

const focusLog = [];
let activeElement = null;

function stubElement(tag = '') {
  const classes = new Set();
  const listeners = new Map();
  const attrs = new Map();
  let disabled = false;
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
    hidden: false,
    className: '',
    id: '',
    title: '',
    // The browser's focus fix-up rule, which the real DOM implements: a focused
    // control that becomes unfocusable loses focus to the nearest focusable
    // ancestor — <body> here. Without it this harness would let a disabled button
    // keep focus and hide the click→disable→rebuild timeline the card exists to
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

globalThis.document = {
  body,
  documentElement: { style: { setProperty() {} } },
  getElementById: (id) => element(id),
  createElement: (tag) => stubElement(tag),
  createTextNode: (text) => ({ textContent: text }),
  get activeElement() {
    return activeElement;
  },
  contains: (node) => live.has(node),
};

// A localStorage shim over a Map, installed before the card module loads: its
// dismissal store binds to whatever `localStorage` is at that moment, as it does
// in the browser. `sets` counts writes, and `refuse` makes each one throw the
// way a full or private-mode storage does.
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

// The signed-in account both cards read — '' until a dismissal case signs one in.
const account = { uid: '' };

const { initStatus, leaveStatus, showHealth, showHealthError } =
  await import('../../web/js/screens/status.js');
// The module instance the Status screen imported: ES modules are cached by
// URL, so a card made here shares the one report the Status screen's card reads.
const { createHealthCard } = await import('../../web/js/screens/health-card.js');

// The listeners the retry case needs on the Status card are initStatus's own.
initStatus({ uid: () => account.uid });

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
// It ships hidden, and nothing shows it on Status until a report arrives; the
// second card ships shown.
element('health-card').hidden = true;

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
element('health-card').contains = holds(STATUS);

// A second card, made the way the next host makes one: the same factory, ids of
// its own, and its Retry wired as every retry-carrying screen wires one.
const OTHER = {
  card: 'other-card',
  meta: 'other-meta',
  title: 'other-title',
  detail: 'other-detail',
  caveat: 'other-caveat',
  list: 'other-list',
  count: 'other-count',
  toggle: 'other-toggle',
  dismissed: 'other-dismissed',
  retry: 'other-retry',
};
const other = createHealthCard(OTHER);
// Every write to this card's `hidden` flag, for the host that must never get
// one.
const hiddenWrites = [];
{
  let hidden = false;
  Object.defineProperty(element(OTHER.card), 'hidden', {
    get: () => hidden,
    set: (value) => {
      hidden = Boolean(value);
      hiddenWrites.push(hidden);
    },
    configurable: true,
  });
}
element('other-retry').addEventListener('click', other.retry);

const at = (year, month, day) => Math.floor(new Date(year, month - 1, day, 12).getTime() / 1000);

// A live, complete report with one recorded advisory — the shape
// test/web/status-ack.test.js drives the Status card with.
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
const twoRows = () => doc({ advisories: [...doc().advisories, GROUND] });
const acknowledged = () => doc({ acks: { 'fault.no_ground': at(2026, 11, 16) } });

const BOTH = [STATUS, OTHER];
const node = (ids, part) => element(ids[part]);
const rowsOf = (ids) => node(ids, 'list').children;
// Every row's third child is its action line: head, meta, actions. It holds the
// Dismiss button and, on a row the bridge can acknowledge, the Acknowledge
// button and its failure line.
const actionChildren = (row) => (row.children[2] || { children: [] }).children;
const buttonsOf = (row) => actionChildren(row).filter((child) => child.tag === 'button');
const isDismiss = (button) => String(button.className).split(/\s+/).includes('ghost');
const dismissOf = (row) => buttonsOf(row).find(isDismiss) || null;
const ackOf = (row) => buttonsOf(row).find((button) => !isDismiss(button)) || null;
const messageOf = (row) => actionChildren(row).find((child) => child.tag === 'p') || null;
const chipOf = (row, className) =>
  row.children[0].children.find((child) =>
    String(child.className).split(/\s+/).includes(className),
  );
const names = (ids) => rowsOf(ids).map((row) => chipOf(row, 'health-name').textContent);

// One row as a card paints it.
const rowShape = (row) => [
  row.getAttribute('data-presentation'),
  row.getAttribute('data-severity'),
  row.children[0].children.map((chip) => chip.textContent),
  row.children[1].textContent,
  buttonsOf(row).map((button) => [button.textContent, button.getAttribute('aria-label')]),
];
// Everything a card writes on a report. Two cards compared through this, never
// against a typed literal: the copy is the projection's (test/web/health.test.js)
// and its dates are the locale's, so this case reads the same under any. The
// disclosure is in it — the count line, the toggle and the panel's rows —
// though only a signed-in case ever fills it (test/web/status-ack.test.js).
const painted = (ids) => ({
  state: node(ids, 'card').getAttribute('data-state'),
  tone: node(ids, 'card').getAttribute('data-tone'),
  meta: node(ids, 'meta').textContent,
  title: node(ids, 'title').textContent,
  detail: node(ids, 'detail').textContent,
  caveat: [node(ids, 'caveat').hidden, node(ids, 'caveat').textContent],
  listHidden: node(ids, 'list').hidden,
  rows: rowsOf(ids).map(rowShape),
  disclosure: {
    line: node(ids, 'count').textContent,
    toggle: [
      node(ids, 'toggle').hidden,
      node(ids, 'toggle').textContent,
      node(ids, 'toggle').getAttribute('aria-expanded'),
    ],
    panelHidden: node(ids, 'dismissed').hidden,
    rows: node(ids, 'dismissed').children.map(rowShape),
  },
  retryHidden: node(ids, 'retry').hidden,
});

// A macrotask turn: the click's write settles off the microtask queue.
const flush = () => new Promise((resolve) => setImmediate(resolve));

// An activation of a control. A keyboard one by default — the `click` a
// focused button fires, which carries no click count; a pointer click passes
// its own event, that count being what tells the two apart.
const click = (button, event = { detail: 0 }) => {
  for (const listener of button.listeners.get('click') || []) listener(event);
};

// What the next page load would read, exactly as the store wrote it.
const stored = () => JSON.parse(storage.get(DISMISSALS_KEY) ?? 'null');

let accounts = 0;

// Sign in under a fresh account with an empty store, both cards in their
// pre-data state; sign back out when the case ends.
function signIn(t) {
  const uid = `uid-two-cards-${++accounts}`;
  account.uid = uid;
  storage.clear();
  localStorageShim.refuse = false;
  localStorageShim.sets = 0;
  leaveStatus();
  showHealth(doc());
  t.after(() => {
    account.uid = '';
  });
  return uid;
}

test('two cards paint one report, each on nodes of its own', () => {
  // Every state the card can reach, in turn: the two cards always agree, down
  // to each chip, each control and each accessible name.
  for (const report of [doc(), twoRows(), doc({ advisories: [] }), null]) {
    showHealth(report);
    assert.deepEqual(painted(OTHER), painted(STATUS));
  }
  showHealthError();
  assert.deepEqual(painted(OTHER), painted(STATUS));
  assert.equal(node(OTHER, 'title').textContent, 'Health unknown');
  assert.equal(node(OTHER, 'retry').hidden, false, 'the failure offers Retry on both cards');

  // The agreement is one report written twice, not one set of nodes under two
  // names: each card is its own node, and builds its own rows and controls.
  showHealth(twoRows());
  assert.notEqual(node(OTHER, 'card'), node(STATUS, 'card'));
  assert.notEqual(node(OTHER, 'title'), node(STATUS, 'title'));
  assert.deepEqual(names(OTHER), names(STATUS), 'the same report, the same order');
  const [statusRow] = rowsOf(STATUS);
  const [otherRow] = rowsOf(OTHER);
  assert.notEqual(otherRow, statusRow, 'each card builds its own rows');
  assert.notEqual(dismissOf(otherRow), dismissOf(statusRow));
  assert.notEqual(ackOf(otherRow), ackOf(statusRow));
  // Each control is wired once, on the card that built it.
  assert.equal(dismissOf(otherRow).listeners.get('click').length, 1);
  assert.equal(ackOf(otherRow).listeners.get('click').length, 1);
  assert.equal(dismissOf(otherRow).getAttribute('aria-label'), 'Dismiss No ground');
});

test('a card made after the others have painted builds its own list and disturbs nothing', () => {
  showHealth(doc());
  const statusRow = rowsOf(STATUS)[0];
  const otherRow = rowsOf(OTHER)[0];
  // The owner's focus is on the Status card's Dismiss control throughout.
  const dismiss = dismissOf(statusRow);
  dismiss.focus({ preventScroll: true });
  focusLog.length = 0;

  // A third card joins, after the others have painted.
  const LATE = {
    card: 'late-card',
    meta: 'late-meta',
    title: 'late-title',
    detail: 'late-detail',
    caveat: 'late-caveat',
    list: 'late-list',
    count: 'late-count',
    toggle: 'late-toggle',
    dismissed: 'late-dismissed',
    retry: 'late-retry',
  };
  createHealthCard(LATE);

  // An unchanged report. The signature is each card's own: the new card has
  // never painted, so its first paint builds its list, while the two that had
  // painted keep the very rows they had.
  showHealth(doc());
  assert.deepEqual(names(LATE), names(STATUS), 'the new card shows the same report');
  assert.equal(rowsOf(STATUS)[0], statusRow, 'the Status card did not rebuild');
  assert.equal(rowsOf(OTHER)[0], otherRow, 'nor did the second card');

  // So are the row maps. The Status card's Dismiss control is the same node it
  // was, it still holds the focus, and no card was handed anything.
  assert.equal(dismissOf(rowsOf(STATUS)[0]), dismiss);
  assert.equal(document.activeElement, dismiss);
  assert.deepEqual(focusLog, [], 'a card joining moves no focus');

  // A report that changes the list rebuilds every card, and each reads it from
  // its own maps: the hand-off goes to the one card whose control held the
  // focus, and to no other.
  showHealth(acknowledged());
  for (const ids of [STATUS, OTHER, LATE]) {
    assert.equal(rowsOf(ids)[0].getAttribute('data-presentation'), 'acknowledged');
  }
  assert.deepEqual(focusLog, ['health-title']);
});

test('one tracker: an acknowledgement started on either card paints both, and keeps its focus on its own card', async () => {
  showHealth(doc());
  // A clean log, established rather than assumed: the case before ended on a
  // hand-off of its own.
  focusLog.length = 0;
  const statusRow = rowsOf(STATUS)[0];
  const otherRow = rowsOf(OTHER)[0];
  const onStatus = ackOf(statusRow);
  const onOther = ackOf(otherRow);
  assert.equal(onStatus.textContent, 'Acknowledge');
  assert.equal(onOther.textContent, 'Acknowledge');

  // Started from the second card, with the owner's focus on that control.
  onOther.focus({ preventScroll: true });
  click(onOther);
  // One attempt, painted on the control both cards carry for that row — in
  // place, on the same row nodes (nothing rebuilt).
  for (const button of [onStatus, onOther]) {
    assert.equal(button.textContent, 'Acknowledging…');
    assert.equal(button.disabled, true);
    assert.equal(button.getAttribute('aria-label'), 'Acknowledging No ground');
  }
  assert.equal(rowsOf(STATUS)[0], statusRow);
  assert.equal(rowsOf(OTHER)[0], otherRow);

  // The write is refused (the SDK is unbound here), so the attempt ends on the
  // row: both controls come back enabled under the reason…
  await flush();
  for (const [row, button] of [
    [statusRow, onStatus],
    [otherRow, onOther],
  ]) {
    assert.equal(button.disabled, false);
    assert.equal(button.textContent, 'Acknowledge');
    assert.equal(messageOf(row).hidden, false);
  }
  // …and focus returns to the control the owner activated — the second card's.
  // No card's title was handed the focus: that is the success path's hand-off.
  assert.equal(document.activeElement, onOther);
  assert.deepEqual(
    focusLog.filter((id) => id.endsWith('-title')),
    [],
  );

  // The success path, from the same card: the snapshot flips the row, both
  // cards rebuild without the control, and focus lands on the title of the card
  // the acknowledgement was started from.
  focusLog.length = 0;
  click(onOther);
  assert.equal(onOther.textContent, 'Acknowledging…');
  assert.equal(document.activeElement, body, 'the disable displaced the focus');
  showHealth(acknowledged());
  for (const ids of BOTH) {
    assert.equal(rowsOf(ids)[0].getAttribute('data-presentation'), 'acknowledged');
    assert.equal(ackOf(rowsOf(ids)[0]), null, 'no Acknowledge control remains');
    assert.equal(dismissOf(rowsOf(ids)[0]).textContent, 'Dismiss', 'Dismiss remains');
  }
  assert.deepEqual(focusLog, ['other-title']);
});

test('one store: a dismissal recorded through either card hides the row on both', (t) => {
  const uid = signIn(t);
  showHealth(twoRows());
  assert.deepEqual(names(STATUS), ['No ground', 'Ground check']);
  assert.deepEqual(names(OTHER), ['No ground', 'Ground check']);

  // Nothing focused, established rather than assumed.
  body.focus({ preventScroll: true });
  focusLog.length = 0;

  // Dismissed from the second card. The record is written once, under the one
  // account…
  click(dismissOf(rowsOf(OTHER)[0]));
  assert.deepEqual(Object.keys(stored()), [uid]);
  assert.deepEqual(Object.keys(stored()[uid]), ['fault.no_ground']);
  // …and the same render has already taken the row off the Status card…
  assert.deepEqual(names(STATUS), ['Ground check']);
  assert.deepEqual(names(OTHER), ['Ground check']);
  // …while the hand-off goes to the card the owner dismissed from, and to no
  // other: the intent is that card's own.
  assert.deepEqual(focusLog, ['other-title']);

  // The next report hides it on both still, and writes nothing more: an
  // unchanged map is no storage write, whoever painted last.
  const sets = localStorageShim.sets;
  showHealth(twoRows());
  assert.deepEqual(names(STATUS), ['Ground check']);
  assert.deepEqual(names(OTHER), ['Ground check']);
  assert.equal(localStorageShim.sets, sets);

  // And from the Status card: the last row goes on both. The second card keeps
  // the card's existing presentation for an empty list; the Status card has
  // nothing left to say there, so it leaves its screen — and the hand-off the
  // click owes lands on the Status panel, since the card title is hidden with
  // it.
  body.focus({ preventScroll: true });
  focusLog.length = 0;
  click(dismissOf(rowsOf(STATUS)[0]));
  assert.deepEqual(rowsOf(STATUS), []);
  assert.deepEqual(rowsOf(OTHER), []);
  assert.deepEqual(focusLog, ['panel-status']);
  assert.equal(node(STATUS, 'card').hidden, true);
  assert.equal(node(OTHER, 'card').hidden, false);
  assert.deepEqual(painted(OTHER), painted(STATUS));
  assert.deepEqual(Object.keys(stored()[uid]).sort(), ['fault.no_ground', 'safety.ground_check']);
});

test('a dismissal whose storage write is refused still hides the row on every card', (t) => {
  // The store keeps a refused commit in memory, so the owner's click still
  // holds for this page. That copy is the one store's, so it answers for every
  // card — not only the one the owner dismissed from.
  signIn(t);
  localStorageShim.refuse = true;
  showHealth(twoRows());

  click(dismissOf(rowsOf(OTHER)[0]));
  assert.equal(stored(), null, 'storage never took it');
  assert.deepEqual(names(OTHER), ['Ground check']);
  assert.deepEqual(names(STATUS), ['Ground check'], 'and the Status card hides it all the same');

  // Hidden on every later report while the page lives, on both.
  showHealth(twoRows());
  showHealth(doc());
  assert.deepEqual(names(OTHER), []);
  assert.deepEqual(names(STATUS), []);
});

test('one double-click guard: a pointer activation on either card opens the window for both', (t) => {
  signIn(t);
  showHealth(twoRows());
  assert.equal(rowsOf(STATUS).length, 2);

  // A pointer click on the second card's first row.
  click(dismissOf(rowsOf(OTHER)[0]), { detail: 1 });
  assert.equal(rowsOf(OTHER).length, 1);
  assert.equal(rowsOf(STATUS).length, 1);

  // The second click of the same gesture, landing on the other card: not a
  // decision the owner made, so it is ignored there too.
  click(dismissOf(rowsOf(STATUS)[0]), { detail: 1 });
  assert.equal(rowsOf(STATUS).length, 1, 'the window one card opened guards the other');
  assert.deepEqual(names(STATUS), ['Ground check']);

  // The keyboard is never guarded, on any card.
  click(dismissOf(rowsOf(STATUS)[0]));
  assert.deepEqual(rowsOf(STATUS), []);
  assert.deepEqual(rowsOf(OTHER), []);
});

test('one record, one restore: the disclosure is each card’s to open and every card’s to show', (t) => {
  // What must be each card's own is the open state; what must be one is the
  // report, the record and the restore (#227). Nothing is typed from the
  // projection: the two cards are read through each other.
  const uid = signIn(t);
  showHealth(twoRows());
  click(dismissOf(rowsOf(STATUS)[1]));
  const restoreOf = (row) => buttonsOf(row).find((button) => button.textContent === 'Restore');
  for (const ids of BOTH) {
    assert.deepEqual(names(ids), ['No ground'], 'the row is hidden on both');
    assert.equal(node(ids, 'count').textContent, '1 advisory dismissed.');
    assert.equal(node(ids, 'toggle').hidden, false);
    assert.equal(node(ids, 'toggle').textContent, 'Show dismissed');
    assert.equal(node(ids, 'toggle').getAttribute('aria-expanded'), 'false');
    assert.equal(node(ids, 'dismissed').hidden, true);
  }
  assert.deepEqual(Object.keys(stored()[uid]), ['safety.ground_check']);

  // Opened on the second card alone: the Status card's panel stays closed.
  click(node(OTHER, 'toggle'));
  assert.equal(node(OTHER, 'dismissed').hidden, false);
  assert.equal(node(STATUS, 'dismissed').hidden, true);
  assert.deepEqual(
    [node(OTHER, 'toggle').textContent, node(STATUS, 'toggle').textContent],
    ['Hide dismissed', 'Show dismissed'],
    'each card reads its own open state',
  );

  // Restored from the second card: on every card the row is back and the
  // disclosure gone — the one record is no card's to keep.
  click(restoreOf(node(OTHER, 'dismissed').children[0]));
  for (const ids of BOTH) {
    assert.deepEqual(names(ids), ['No ground', 'Ground check']);
    assert.equal(node(ids, 'count').textContent, '');
    assert.equal(node(ids, 'toggle').hidden, true);
    assert.equal(node(ids, 'dismissed').hidden, true);
  }
  assert.equal(stored(), null, 'the account has no record left, so no key');

  // Hidden again and left open on the second card: sign-out closes it there
  // too, whatever a card owes nothing else.
  click(dismissOf(rowsOf(OTHER)[1]));
  click(node(OTHER, 'toggle'));
  assert.equal(node(OTHER, 'dismissed').hidden, false);
  leaveStatus();
  assert.equal(node(OTHER, 'dismissed').hidden, true, 'the open state goes with the session');
  assert.equal(node(OTHER, 'toggle').hidden, true, 'and an unknown report discloses nothing');
});

test('the retry flag is each card’s own, and sign-out resets every card', () => {
  // Nothing focused, established rather than assumed.
  body.focus({ preventScroll: true });
  showHealth(doc());
  showHealthError();
  assert.deepEqual(painted(OTHER), painted(STATUS));
  assert.equal(node(STATUS, 'retry').hidden, false);
  assert.equal(node(OTHER, 'retry').hidden, false);

  // Retry from the second card alone: its line is cleared for the next answer
  // and its flag is set; the Status card's are not.
  focusLog.length = 0;
  click(element('other-retry'));
  assert.equal(node(OTHER, 'detail').textContent, '');
  assert.equal(node(STATUS, 'detail').textContent, 'Couldn’t load charger health.');

  // The report that clears the failure lands focus on the card whose Retry was
  // pressed, and on no other.
  showHealth(doc());
  assert.equal(node(STATUS, 'retry').hidden, true);
  assert.equal(node(OTHER, 'retry').hidden, true);
  assert.deepEqual(focusLog, ['other-title']);

  // Sign-out: every card back to the pre-data state, whatever it held.
  showHealth(twoRows());
  assert.equal(rowsOf(STATUS).length, 2);
  assert.equal(rowsOf(OTHER).length, 2);
  leaveStatus();
  assert.deepEqual(painted(OTHER), painted(STATUS));
  assert.equal(node(STATUS, 'title').textContent, 'Health unknown');
  assert.deepEqual(rowsOf(STATUS), []);
  assert.deepEqual(rowsOf(OTHER), []);
  assert.equal(node(OTHER, 'retry').hidden, true);

  // And a retry the ended session asked for is not carried into the next one:
  // the second card's pending flag goes with the sign-out, so nothing in the
  // new session moves focus on its behalf.
  showHealthError();
  body.focus({ preventScroll: true });
  click(element('other-retry'));
  focusLog.length = 0;
  leaveStatus();
  showHealth(doc());
  assert.deepEqual(focusLog, [], 'a retry of the ended session owns no hand-off');
});

test('a host made without the options is shown in every state', () => {
  // Nothing is ever written to its `hidden` flag — not by the pre-data
  // projection, a quiet report, a failure, or sign-out — while the Status
  // card, made with them, is hidden by the same reports.
  showHealth(doc());
  hiddenWrites.length = 0;

  leaveStatus();
  showHealth(doc());
  showHealth(doc({ advisories: [] }));
  assert.equal(node(STATUS, 'card').hidden, true, 'the Status card is hidden on the quiet report');
  showHealthError();
  leaveStatus();

  assert.deepEqual(hiddenWrites, []);
  assert.equal(node(OTHER, 'card').hidden, false);
  assert.equal(
    node(OTHER, 'title').textContent,
    'Health unknown',
    'shown, and painted like every card',
  );
});

test('the factory’s contract for where a card is shown is two options, and the rule is read once', () => {
  // Pinned from source (the store.test.js pattern): the options are the whole
  // of a host's say in its visibility — whether it hides when quiet, and the
  // panel that takes a focus the hide displaces — and the quiet rule is read
  // through `healthQuiet` alone, never derived again from what a card shows.
  const source = readFileSync(
    new URL('../../web/js/screens/health-card.js', import.meta.url),
    'utf8',
  );
  assert.match(
    source,
    /\nexport function createHealthCard\(ids, \{ hideWhenQuiet = false, focusPanel = null \} = \{\}\) \{\n/,
    'a host takes exactly these two options',
  );
  const code = source.replace(/^\s*\/\/.*$/gm, '');
  assert.equal((code.match(/\bhealthQuiet\(/g) || []).length, 1, 'the rule is read in one place');
  assert.doesNotMatch(
    code,
    /\bstate\.state\s*[!=]==|\bstate\.tone\s*[!=]==|\.dataset\.(state|tone)\b|\bdata-(state|tone)['"]\s*\)/,
    'and never derived again from the projection or from a card’s own attributes',
  );
});
