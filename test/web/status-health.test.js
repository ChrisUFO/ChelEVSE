import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dateLabel } from '../../web/js/format.js';
import { HEALTH_STALE_AFTER_MS } from '../../web/js/health.js';

// The health card's DOM wiring: the paint of the state projection, the
// listener-failure recovery, the teardown reset, and where each card is shown.
// It uses the repo's module-mock-free stub harness (the one
// test/web/status-error.test.js proves): one stub element per id, every lookup
// deferred to render time, then a plain `await import` of the real modules —
// so the call sites under test are the shipping ones, and both cards are too:
// the Status screen's own instance and the Health tab's (js/screens/health.js).
//
// The projection itself is pinned in test/web/health.test.js. What this file
// adds is that the screen writes it faithfully — that no state the card can
// reach ever renders "no faults", and that the Status screen shows the card
// only while the report has something to say, while the Health tab always
// does. The stub also keeps the order of what is written to a named node —
// its text, its `hidden` flag — so "unhide before the copy" is read, not
// assumed.
//
// What this cannot see: layout, real DOM events, or a screen reader. `role` and
// the focus target are therefore pinned from source, beside the copy the stub
// DOM can read.

const focusLog = [];
// Every write to a named node's text or `hidden` flag, in order: [id, what].
const writes = [];
let activeElement = null;

function stubElement(tag = '') {
  const classes = new Set();
  const listeners = new Map();
  const attrs = new Map();
  let hidden = false;
  let text = '';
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
    get textContent() {
      return text;
    },
    set textContent(value) {
      text = String(value);
      if (this.id) writes.push([this.id, 'text']);
    },
    get hidden() {
      return hidden;
    },
    // A node that hides while it holds the focus loses it to <body> at once —
    // the browser's focus fix-up rule, as Chromium runs it for the focused node
    // itself. A node inside a card that hides keeps the focus for now: there
    // the fix-up waits for the next frame, which is the case the card's own
    // read before the hide exists for.
    set hidden(value) {
      hidden = Boolean(value);
      if (this.id) writes.push([this.id, `hidden=${hidden}`]);
      if (hidden && activeElement === this) activeElement = body;
    },
    disabled: false,
    className: '',
    id: '',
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
  let el = elements.get(id);
  if (!el) {
    el = stubElement();
    el.id = id;
    elements.set(id, el);
    live.add(el);
  }
  return el;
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
  // Every node this harness hands out stands for a node in the page; the shared
  // retry-focus policy asks whether focus is still inside the document. A row
  // is built, not handed out, so a control a rebuild destroyed is out of it —
  // the browser's own answer a node removed from the document.
  contains: (node) => live.has(node),
};

const { initStatus, leaveStatus, showHealth, showHealthError, showStatus } =
  await import('../../web/js/screens/status.js');
const { initHealth } = await import('../../web/js/screens/health.js');

// The two screens wire their own cards, as the app does at boot.
initStatus();
initHealth();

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

// The two cards, by the ids their markup gives them (web/index.html).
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
const node = (ids, part) => element(ids[part]);
// The Status card ships hidden — nothing shows it until a report arrives — and
// the Health tab's ships shown, as their markup says.
element('health-card').hidden = true;
for (const ids of [STATUS, TAB]) node(ids, 'card').contains = holds(ids);

// Local timestamps, so the labels read the same in every timezone.
const at = (year, month, day, hour = 12, minute = 0) =>
  Math.floor(new Date(year, month - 1, day, hour, minute).getTime() / 1000);
const now = () => Date.now();

// The live shape on this charger: one acknowledged, counter-derived critical
// from a real trip, on a controller that never reports its relay health.
function liveDoc(overrides = {}) {
  return {
    reachable: true,
    source: 'http',
    checked_at: now() / 1000 - 60,
    gates: { settings_known: true, relay_health_known: false },
    counters: { nogndcount: 7, gfcicount: 0, stuckcount: 0 },
    advisories: [
      {
        id: 'fault.no_ground',
        category: 'fault',
        severity: 'critical',
        firmware_sticky: false,
        acked: true,
        first_seen: at(2026, 11, 8, 17, 12),
        last_seen: now() / 1000,
        classification: 'acknowledged',
        corroborated: false,
        counter_token: 7,
        first_observed: at(2026, 11, 13),
      },
    ],
    alerted: {},
    acks: { 'fault.no_ground': at(2026, 11, 14) },
    ...overrides,
  };
}

// Every string under a node, so the copy guards cover the list too.
function textOf(node) {
  if (!node) return '';
  const own = typeof node.textContent === 'string' ? node.textContent : '';
  const children = Array.isArray(node.children) ? node.children.map(textOf).join(' ') : '';
  return `${own} ${children}`.trim();
}

const cardText = () => textOf(element('health-card'));
const title = () => element('health-title').textContent;
const detail = () => element('health-detail').textContent;

function rows() {
  return element('health-list').children;
}

function chipOf(row, className) {
  const head = row.children[0];
  return head.children.find((node) => String(node.className).split(/\s+/).includes(className));
}

// The controls a row's action line carries: Dismiss, then Acknowledge.
const controlsOf = (row) => row.children[2].children.filter((child) => child.tag === 'button');

// The reports the card's placement turns on, all on this charger's shape.
const QUIET = () =>
  liveDoc({ gates: { settings_known: true, relay_health_known: true }, advisories: [] });
// The steady state on this controller: the only open gate is relay health on a
// firmware that never reports it.
const FIRMWARE_CAVEAT = () =>
  liveDoc({
    gates: { settings_known: true, relay_health_known: false, relay_health_supported: false },
    advisories: [],
  });
// One unacknowledged record, so a row offers both controls.
const LISTED = () =>
  liveDoc({
    acks: {},
    advisories: [
      {
        ...liveDoc().advisories[0],
        acked: false,
        classification: 'historical',
        corroborated: false,
      },
    ],
  });

// One row as a card paints it.
const rowShape = (row) => [
  row.getAttribute('data-presentation'),
  row.getAttribute('data-severity'),
  row.children[0].children.map((chip) => chip.textContent),
  row.children[1].textContent,
  controlsOf(row).map((button) => [button.textContent, button.getAttribute('aria-label')]),
];
// What a card says, everything but where it is shown. Two cards are compared
// through this, never against a typed literal: the copy is the projection's
// and its dates are the locale's. The disclosure is in it — the count line,
// the toggle and the panel's rows — though nothing signs in in this file, so
// only the empty disclosure is ever compared here; the filled one is
// test/web/status-ack.test.js's.
const said = (ids) => ({
  state: node(ids, 'card').getAttribute('data-state'),
  tone: node(ids, 'card').getAttribute('data-tone'),
  meta: node(ids, 'meta').textContent,
  title: node(ids, 'title').textContent,
  detail: node(ids, 'detail').textContent,
  caveat: [node(ids, 'caveat').hidden, node(ids, 'caveat').textContent],
  listHidden: node(ids, 'list').hidden,
  rows: node(ids, 'list').children.map(rowShape),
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

test('a snapshot renders the card: severity verbatim, the record kept as one', (t) => {
  // A frozen clock. Two labels below carry a date — the stamp and the row's
  // first-seen — and the projection formats both against "now": the year joins
  // a date once it is not the current one, and a stamp reads as a clock time
  // only while it is from today. Typed against the real clock they went red on
  // New Year's Day, and for the minute after local midnight, when a stamp a
  // minute old is yesterday's. The formatting rules are pinned with their own
  // fixed clock in test/web/health.test.js; this file's question is whether the
  // screen writes them, so the date-bearing expectation is built with the same
  // formatter, on the same document.
  t.mock.timers.enable({ apis: ['Date'], now: at(2026, 11, 28, 14, 32) * 1000 });
  const doc = liveDoc();
  showHealth(doc);

  const card = element('health-card');
  assert.equal(card.getAttribute('data-state'), 'advisories');
  assert.equal(card.getAttribute('data-tone'), 'warn', 'the open relay gate is the caveat in play');
  assert.equal(title(), '1 acknowledged advisory');
  assert.match(detail(), /Acknowledged on the charger, kept here for the record/);
  assert.match(element('health-meta').textContent, /^Checked \d\d:\d\d$/);

  const caveat = element('health-caveat');
  assert.equal(caveat.hidden, false);
  assert.equal(
    caveat.textContent,
    'Relay health isn’t reported, so some advisory checks may be missing.',
  );

  assert.equal(element('health-list').hidden, false);
  const list = rows();
  assert.equal(list.length, 1);
  const [row] = list;
  assert.equal(row.tag, 'li');
  assert.equal(row.getAttribute('data-presentation'), 'acknowledged');
  assert.equal(row.getAttribute('data-severity'), 'critical');

  const name = chipOf(row, 'health-name');
  assert.equal(name.textContent, 'No ground');
  const state = chipOf(row, 'health-state');
  assert.equal(state.textContent, 'Acknowledged');
  const severity = chipOf(row, 'health-severity');
  assert.equal(severity.textContent, 'Critical');
  assert.equal(severity.getAttribute('data-severity'), 'critical');

  // The raw rule id and the record's date, for cross-referencing.
  const meta = row.children[1];
  assert.equal(meta.tag, 'p');
  assert.equal(
    meta.textContent,
    `fault.no_ground · First seen ${dateLabel(doc.advisories[0].first_seen)}`,
  );

  // The acceptance copy guard: a recorded critical is never an emergency, and
  // charging is not part of anything the card says.
  assert.doesNotMatch(cardText(), /no faults|all clear|is safe|\bhealthy\b|emergency|charging/i);
  assert.equal(element('health-retry').hidden, true);
});

test('a complete quiet report is neutral, and the list stands down', () => {
  showHealth(
    liveDoc({
      gates: { settings_known: true, relay_health_known: true },
      advisories: [],
    }),
  );
  assert.equal(element('health-card').getAttribute('data-state'), 'none');
  assert.equal(element('health-card').getAttribute('data-tone'), 'muted');
  assert.equal(title(), 'No advisories');
  assert.equal(element('health-caveat').hidden, true);
  assert.equal(element('health-list').hidden, true);
  assert.equal(rows().length, 0);
  assert.doesNotMatch(cardText(), /no faults|all clear|is safe|\bhealthy\b/i);
  // Nothing to say, so the card is not on Status; the Health tab shows it.
  assert.equal(element('health-card').hidden, true);
  assert.equal(node(TAB, 'card').hidden, false);
  assert.deepEqual(said(TAB), said(STATUS));
});

test('the firmware caveat alone is quiet too: off Status, on the Health tab', () => {
  showHealth(FIRMWARE_CAVEAT());
  assert.equal(
    element('health-card').hidden,
    true,
    'this controller’s steady state has no card on Status',
  );
  assert.equal(element('health-card').getAttribute('data-state'), 'incomplete');
  assert.equal(element('health-card').getAttribute('data-tone'), 'muted');
  assert.equal(node(TAB, 'card').hidden, false);
  assert.equal(node(TAB, 'title').textContent, 'Health incomplete');
  assert.equal(node(TAB, 'detail').textContent, 'Relay health isn’t reported by this firmware.');
  assert.match(node(TAB, 'meta').textContent, /^Checked /, 'with its stamp');
  assert.deepEqual(said(TAB), said(STATUS));
});

test('a steady report a day on is news again: the card returns to Status, unknown, with no row', () => {
  // The bridge writes the document only when its content changes, so on a steady
  // charger nothing refreshes the stamp that dates the last change. The
  // projection compares that stamp with the clock, so a stamp a day older here
  // stands for the same document read a day later — at the next status
  // snapshot, sign-in or reload. An unknown report is news whatever its reason,
  // stale included: it is not treated as quiet.
  const dayOn = () => ({
    ...FIRMWARE_CAVEAT(),
    checked_at: now() / 1000 - HEALTH_STALE_AFTER_MS / 1000 - 60,
  });
  showHealth(FIRMWARE_CAVEAT());
  assert.equal(node(STATUS, 'card').hidden, true, 'quiet while the report is usable');

  showHealth(dayOn());

  assert.equal(node(STATUS, 'card').hidden, false, 'the card is back on Status');
  assert.equal(node(TAB, 'card').hidden, false);
  assert.deepEqual(said(TAB), said(STATUS), 'one report, on both');
  for (const ids of [STATUS, TAB]) {
    assert.equal(node(ids, 'card').getAttribute('data-state'), 'unknown');
    assert.equal(node(ids, 'title').textContent, 'Health unknown');
    assert.equal(node(ids, 'detail').textContent, 'The last health report is over a day old.');
    assert.match(node(ids, 'meta').textContent, /^Checked /, 'the old stamp is still shown');
    assert.equal(node(ids, 'list').hidden, true);
    assert.deepEqual(
      node(ids, 'list').children,
      [],
      'no row is listed, so there is nothing to dismiss',
    );
    assert.equal(node(ids, 'retry').hidden, true, 'and no Retry: the listener is fine');
  }

  // The same document as a new session's first report: shown, like any unknown.
  leaveStatus();
  assert.equal(node(STATUS, 'card').hidden, true, 'pre-data again');
  showHealth(dayOn());
  assert.equal(node(STATUS, 'card').hidden, false, 'an unknown first report shows it');

  // It leaves again when the bridge writes, which dates the report afresh.
  showHealth(FIRMWARE_CAVEAT());
  assert.equal(node(STATUS, 'card').hidden, true, 'quiet again once the report is usable');
  assert.equal(node(TAB, 'card').hidden, false);
});

test('an empty list under an open gate never reads as health', () => {
  showHealth(liveDoc({ advisories: [] }));
  assert.equal(element('health-card').getAttribute('data-state'), 'incomplete');
  assert.equal(title(), 'Health incomplete');
  assert.match(detail(), /Relay health isn’t reported/);
  assert.notEqual(title(), 'No advisories');
  assert.equal(element('health-caveat').hidden, true);
  // A gate still waiting is an open question: news, so the card is on Status.
  assert.equal(element('health-card').hidden, false);
});

test('an absent document is health unknown, with nothing left over from before', () => {
  // Start from a rendered record so the unknown state must take it away.
  showHealth(liveDoc());
  assert.equal(rows().length, 1);

  showHealth(null);
  assert.equal(element('health-card').getAttribute('data-state'), 'unknown');
  assert.equal(title(), 'Health unknown');
  assert.match(detail(), /hasn’t reported its health yet/);
  assert.equal(element('health-meta').textContent, '');
  assert.equal(element('health-list').hidden, true);
  assert.equal(rows().length, 0);
  assert.equal(element('health-caveat').hidden, true);
  assert.equal(element('health-retry').hidden, true);
  assert.doesNotMatch(cardText(), /no faults|all clear|is safe|\bhealthy\b/i);
});

test('a listener error states the failure and offers the one re-subscribe path', () => {
  showHealth(liveDoc());
  showHealthError();

  assert.equal(element('health-card').getAttribute('data-state'), 'unknown');
  assert.equal(title(), 'Health unknown');
  assert.equal(detail(), 'Couldn’t load charger health.');
  assert.doesNotMatch(detail(), /reload/i);
  assert.equal(element('health-list').hidden, true);
  assert.deepEqual(rows(), [], 'the last projection does not survive the failure');
  assert.equal(element('health-retry').hidden, false);
  // The control's label lives in the markup, not in JS (pinned below).
});

test('a snapshot after the failure puts the card back', () => {
  showHealthError();
  assert.equal(element('health-retry').hidden, false);

  showHealth(liveDoc());
  assert.equal(element('health-retry').hidden, true);
  assert.equal(title(), '1 acknowledged advisory');
  assert.equal(rows().length, 1);
});

test('activating Retry clears the detail so a repeat failure writes it again', () => {
  // Same reason as the status screen's failure line: an unchanged line is no
  // mutation, so nothing would be announced on a second identical failure.
  const listeners = element('health-retry').listeners.get('click') || [];
  assert.equal(listeners.length, 1, 'initStatus wired #health-retry once');

  showHealthError();
  assert.equal(detail(), 'Couldn’t load charger health.');
  focusLog.length = 0;
  listeners[0]();
  assert.equal(detail(), '', 'the click leaves the line empty for the next answer');
  assert.deepEqual(focusLog, [], 'a pending retry leaves focus where the click put it');

  showHealthError();
  assert.equal(detail(), 'Couldn’t load charger health.');
});

test('the render that clears the failure moves focus to the card', () => {
  // The retry control leaves the tree with the failure, so the card the retry
  // refilled takes the focus rather than <body>.
  const listeners = element('health-retry').listeners.get('click') || [];
  showHealthError();
  focusLog.length = 0;
  listeners[0]();
  showHealth(liveDoc());
  assert.equal(element('health-retry').hidden, true);
  assert.equal(focusLog.at(-1), 'health-title');
  assert.deepEqual(element('health-title').focused, { preventScroll: true });
});

test('a snapshot no retry preceded moves no focus', () => {
  showHealth(liveDoc());
  focusLog.length = 0;
  showHealth(liveDoc());
  showHealth(liveDoc({ advisories: [] }));
  assert.deepEqual(focusLog, []);
});

test('the count line is a live region that is written and never hidden', async (t) => {
  // A dismissal is disclosed by a count line (#227). The line is in the page
  // from the start and only its text changes, and that is the point: a live
  // region that is revealed and written in the same task is not announced by
  // every screen reader, while a change inside one that was already there is
  // (WCAG 4.1.3). So across the life of a disclosure — an outage, and the
  // report back — this log must show the line's text written and never a
  // `hidden` flag on it. The toggle beside it is a control, not an
  // announcement: that one does hide and show.
  //
  // This file's screens are made without an account, so one is handed to the
  // card here; its store has no storage in this harness, which only means a
  // record lives in memory for the page — enough to hide a row.
  const { setHealthAccountUid } = await import('../../web/js/screens/health-card.js');
  setHealthAccountUid(() => 'uid-count-line');
  t.after(() => setHealthAccountUid(() => ''));
  const writesTo = (ids, key) => writes.filter(([id]) => id === ids[key]).map(([, kind]) => kind);

  showHealth(LISTED());
  const dismiss = controlsOf(rows()[0])[0];
  dismiss.focus({ preventScroll: true });
  for (const listener of dismiss.listeners.get('click')) listener({ detail: 0 });
  for (const ids of [STATUS, TAB]) {
    assert.equal(node(ids, 'count').textContent, '1 advisory dismissed.');
    assert.equal(
      node(ids, 'toggle').hidden,
      false,
      'open gate: the disclosure is under the headline',
    );
    assert.equal(node(ids, 'title').textContent, 'Health incomplete');
  }
  writes.length = 0;

  showHealth(null);
  showHealth(LISTED());

  for (const ids of [STATUS, TAB]) {
    assert.deepEqual(
      writesTo(ids, 'count'),
      ['text', 'text'],
      `${ids.count}: emptied and refilled by writing it — never hidden`,
    );
    assert.equal(node(ids, 'count').hidden, false);
    assert.deepEqual(writesTo(ids, 'toggle'), ['hidden=true', 'hidden=false']);
    assert.equal(node(ids, 'count').textContent, '1 advisory dismissed.');
  }
});

test('the Status card stays hidden until the session’s first report; the Health tab’s never is', () => {
  // Pre-data: the projection is "Health unknown", and every status snapshot
  // paints it — none of which is a report.
  leaveStatus();
  showStatus(snapshot);
  assert.equal(title(), 'Health unknown', 'painted like any snapshot');
  assert.equal(node(STATUS, 'card').hidden, true, 'and not shown for it');
  assert.equal(node(TAB, 'card').hidden, false, 'the tab keeps its pre-data card');
  assert.equal(node(TAB, 'title').textContent, 'Health unknown');

  // A quiet first report is still nothing to say.
  showHealth(QUIET());
  assert.equal(node(STATUS, 'card').hidden, true);
  assert.equal(node(TAB, 'title').textContent, 'No advisories');
  assert.match(node(TAB, 'meta').textContent, /^Checked /, 'with its stamp');

  // An unknown first report is.
  leaveStatus();
  assert.equal(node(STATUS, 'card').hidden, true);
  showHealth(null);
  assert.equal(node(STATUS, 'card').hidden, false);
  assert.equal(title(), 'Health unknown');
  // And so is a failed first listener.
  leaveStatus();
  showHealthError();
  assert.equal(node(STATUS, 'card').hidden, false);
  assert.equal(node(STATUS, 'retry').hidden, false);
});

test('the card follows the report on and off Status, and both cards show one report at every step', () => {
  const steps = [
    [liveDoc(), false, 'a listed advisory'],
    [QUIET(), true, 'nothing listed'],
    [FIRMWARE_CAVEAT(), true, 'the firmware caveat alone'],
    [liveDoc({ advisories: [] }), false, 'a gate still waiting'],
    [null, false, 'an absent document'],
    ['error', false, 'a failed listener'],
    [liveDoc(), false, 'listed again'],
  ];
  for (const [report, leaves, what] of steps) {
    if (report === 'error') showHealthError();
    else showHealth(report);
    assert.equal(node(STATUS, 'card').hidden, leaves, `${what}: ${leaves ? 'off' : 'on'} Status`);
    assert.equal(node(TAB, 'card').hidden, false, `${what}: the Health tab shows the card`);
    assert.deepEqual(said(TAB), said(STATUS), `${what}: one report, on both`);
  }
});

test('the card is unhidden before its copy is written, and hidden before the quiet copy', () => {
  const firstWrite = (id, what) =>
    writes.findIndex(([nodeId, kind]) => nodeId === id && kind.startsWith(what));
  // Hidden on a quiet report, then news: the card is a live region before its
  // text changes, so the change is there to announce.
  showHealth(QUIET());
  writes.length = 0;
  showHealth(liveDoc());
  const unhidden = firstWrite('health-card', 'hidden=false');
  assert.ok(unhidden >= 0, 'the card is unhidden');
  assert.ok(unhidden < firstWrite('health-title', 'text'), 'before its title is written');

  // Shown, then quiet: it is gone before the quiet copy lands, so nothing
  // announces a card that is leaving.
  writes.length = 0;
  showHealth(QUIET());
  const hidden = firstWrite('health-card', 'hidden=true');
  assert.ok(hidden >= 0, 'the card is hidden');
  assert.ok(hidden < firstWrite('health-title', 'text'), 'before its title is written');

  // The Health tab's card is never hidden, whatever the report.
  writes.length = 0;
  showHealth(liveDoc());
  showHealth(QUIET());
  showHealthError();
  assert.deepEqual(
    writes.filter(([id]) => id === 'charger-health-card'),
    [],
    'nothing is ever written to the tab card’s hidden flag',
  );
});

test('a snapshot that leaves nothing to list takes a focus inside the card to the Status panel', () => {
  showHealth(LISTED());
  // On a row's control: the rebuild destroys it with its row.
  const dismiss = controlsOf(rows()[0])[0];
  dismiss.focus({ preventScroll: true });
  assert.equal(document.activeElement, dismiss);
  focusLog.length = 0;

  showHealth(QUIET());

  assert.deepEqual(focusLog, ['panel-status']);
  assert.equal(document.activeElement, element('panel-status'));
  assert.deepEqual(element('panel-status').focused, { preventScroll: true });
  assert.equal(node(STATUS, 'card').hidden, true);
  assert.equal(node(TAB, 'card').hidden, false, 'the Health tab keeps the card');
  // Never the card's own title: it is inside the card that just hid.
  assert.notEqual(document.activeElement, element('health-title'));
  assert.notEqual(document.activeElement, body);

  // On the card's title: a node the rebuild keeps, so the focus is still
  // inside the card after the copy is written — it must land the same way.
  showHealth(LISTED());
  element('health-title').focus({ preventScroll: true });
  focusLog.length = 0;

  showHealth(QUIET());

  assert.deepEqual(focusLog, ['panel-status']);
  assert.equal(document.activeElement, element('panel-status'));
});

test('a card that leaves takes no focus from a live element elsewhere', () => {
  showHealth(LISTED());
  const elsewhere = element('pause');
  elsewhere.focus({ preventScroll: true });
  focusLog.length = 0;

  showHealth(QUIET());

  assert.equal(node(STATUS, 'card').hidden, true);
  assert.deepEqual(focusLog, []);
  assert.equal(document.activeElement, elsewhere);
});

test('the recovery its own Retry triggered lands on the Status panel when the report is quiet', () => {
  const listeners = element('health-retry').listeners.get('click');
  showHealthError();
  // The owner activates Retry: focus is on it when the click runs, and the
  // render that clears the failure hides the card the control is in.
  element('health-retry').focus({ preventScroll: true });
  focusLog.length = 0;
  listeners[0]();

  showHealth(QUIET());

  assert.equal(node(STATUS, 'retry').hidden, true);
  assert.equal(node(STATUS, 'card').hidden, true);
  assert.deepEqual(focusLog, ['panel-status']);
  assert.equal(document.activeElement, element('panel-status'));

  // Activated with nothing focused — a mouse click in a browser that does not
  // focus buttons — the same recovery still owes a landing, and it is the
  // panel's: nothing was inside the card to move, so this is the retry's own
  // hand-off taking the panel in the title's place.
  showHealthError();
  body.focus({ preventScroll: true });
  focusLog.length = 0;
  listeners[0]();
  showHealth(QUIET());
  assert.equal(node(STATUS, 'card').hidden, true);
  assert.deepEqual(focusLog, ['panel-status']);
  assert.equal(document.activeElement, element('panel-status'));

  // The Health tab's own Retry, into the same quiet report: that card stays,
  // so the focus is its title's — as it is on Status for a report with
  // something to say.
  showHealthError();
  const tabRetry = element('charger-health-retry');
  const tabListeners = tabRetry.listeners.get('click');
  assert.equal(tabListeners.length, 1, 'initHealth wired #charger-health-retry once');
  tabRetry.focus({ preventScroll: true });
  focusLog.length = 0;
  tabListeners[0]();
  assert.equal(node(TAB, 'detail').textContent, '', 'the click clears its own card’s line');

  showHealth(QUIET());

  assert.equal(node(TAB, 'card').hidden, false);
  assert.deepEqual(focusLog, ['charger-health-title']);
  assert.equal(document.activeElement, node(TAB, 'title'));
});

// A status snapshot, for the renders that paint the card without reporting.
const snapshot = {
  exists: () => true,
  data: () => ({
    state: 3,
    state_label: 'charging',
    charger_online: true,
    updated_at: { toMillis: () => Date.now() },
    elapsed: 600,
    session_energy: 2000,
    amp: 16,
    pilot: 16,
  }),
};

test('the list is not rebuilt when only the check stamp moved', () => {
  // A rebuilt row would drop a text selection the owner is copying; the screen
  // rebuilds only when a row's own facts change.
  showHealth(liveDoc());
  const [first] = rows();
  showHealth(liveDoc({ checked_at: now() / 1000 - 5 }));
  assert.equal(rows()[0], first, 'the same row node survives an unchanged list');
  showHealth(liveDoc({ advisories: [] }));
  showHealth(
    liveDoc({
      acks: {},
      advisories: [{ ...liveDoc().advisories[0], classification: 'historical', acked: false }],
    }),
  );
  assert.equal(rows().length, 1);
  assert.equal(
    rows()[0].getAttribute('data-presentation'),
    'recorded',
    'a re-classified row is a new fact, so the list rebuilds with it',
  );
});

test('sign-out teardown returns both cards to their pre-data state', () => {
  showHealth(LISTED());
  assert.equal(rows().length, 1);
  assert.equal(node(TAB, 'list').children.length, 1);
  leaveStatus();
  for (const ids of [STATUS, TAB]) {
    assert.equal(node(ids, 'card').getAttribute('data-state'), 'unknown');
    assert.equal(node(ids, 'title').textContent, 'Health unknown');
    assert.match(node(ids, 'detail').textContent, /hasn’t reported its health yet/);
    assert.deepEqual(node(ids, 'list').children, [], 'no row of the ended session survives');
    assert.equal(node(ids, 'list').hidden, true);
    assert.equal(node(ids, 'retry').hidden, true);
  }
  // Pre-data means hidden on Status and shown on the Health tab, as at boot.
  assert.equal(node(STATUS, 'card').hidden, true);
  assert.equal(node(TAB, 'card').hidden, false);
});

test('index.html ships the card twice: hidden on Status, shown on the Health tab', () => {
  // The stub answers any id on demand, so the markup facts are pinned from
  // source (the status-error/config-lifetime convention): each card's nodes
  // and pre-paint copy, where each sits, and which of them ships hidden.
  const source = readFileSync(new URL('../../web/index.html', import.meta.url), 'utf8');
  const openTag = (id) => {
    const match = new RegExp(`<[a-z][a-z0-9]*\\b[^>]*\\bid="${id}"[^>]*>`).exec(source);
    assert.ok(match, `#${id} is in web/index.html`);
    return match[0].replace(/\s+/g, ' ').replace(/\s*>$/, '>');
  };
  const at = (marker) => {
    const position = source.indexOf(marker);
    assert.notEqual(position, -1, `${marker} is missing from web/index.html`);
    return position;
  };

  // One card, twice: the Status screen's (`health-*`) and the Health tab's
  // (`charger-health-*`), the same nodes and the same pre-paint state.
  for (const [prefix, shipsHidden] of [
    ['health', true],
    ['charger-health', false],
  ]) {
    const markup = source.slice(
      at(`id="${prefix}-card"`),
      source.indexOf('</section>', at(`id="${prefix}-card"`)) + '</section>'.length,
    );
    assert.match(openTag(`${prefix}-card`), /^<section class="card-block health-card" /);
    assert.match(openTag(`${prefix}-card`), / data-state="unknown" data-tone="muted"/);
    assert.match(openTag(`${prefix}-card`), new RegExp(` aria-labelledby="${prefix}-heading"`));
    assert.equal(
      /\bhidden\b/.test(openTag(`${prefix}-card`)),
      shipsHidden,
      `${prefix}-card ships ${shipsHidden ? 'hidden' : 'shown'}`,
    );
    assert.match(openTag(`${prefix}-heading`), /^<h2 /);
    assert.match(source, new RegExp(`<h2 id="${prefix}-heading">Health</h2>`));
    assert.match(source, new RegExp(`<span class="section-note" id="${prefix}-meta"></span>`));
    assert.match(markup, /<div class="health-copy" role="status" aria-live="polite">/);
    assert.match(
      source,
      new RegExp(`<p class="health-title" id="${prefix}-title" tabindex="-1">Health unknown</p>`),
    );
    assert.match(
      source,
      new RegExp(
        `<p class="block-sub" id="${prefix}-detail">\\s*The charger hasn’t reported its health yet\\.\\s*</p>`,
      ),
    );
    assert.match(source, new RegExp(`<p class="health-caveat" id="${prefix}-caveat" hidden></p>`));
    assert.match(source, new RegExp(`<ul class="health-list" id="${prefix}-list" hidden></ul>`));
    assert.match(
      source,
      new RegExp(
        `<button id="${prefix}-retry" class="btn small" type="button" hidden>\\s*Try again\\s*</button>`,
      ),
    );
    // The card opens in the unknown state, never in a "no advisories" one: the
    // static markup must not claim health before a report has arrived.
    assert.doesNotMatch(source, new RegExp(`id="${prefix}-title"[^>]*>No advisories`));

    // The disclosure (#227), the same on both cards. The count line is a
    // status message that ships empty and is never hidden: a live region has
    // to be in the page before it changes, for the change to be announced.
    // The toggle owns the panel after it (`aria-controls`) and ships collapsed;
    // the panel ships hidden — a list of its own, with a name.
    const countTag = openTag(`${prefix}-dismissed-count`);
    assert.equal(
      countTag,
      `<p class="block-sub health-dismissed-count" id="${prefix}-dismissed-count" role="status">`,
    );
    assert.doesNotMatch(countTag, /\bhidden\b/, `${prefix}-dismissed-count is never hidden`);
    // Empty: whitespace alone within the tag and between it and its close (the
    // markup is wrapped across lines), never text or a child — so the card's
    // first words on it are a change.
    assert.match(
      markup.replace(/<!--[\s\S]*?-->/g, '').replace(/\s+/g, ' '),
      new RegExp(
        `<p class="block-sub health-dismissed-count" id="${prefix}-dismissed-count" role="status"\\s*>\\s*</p>`,
      ),
      `${prefix}-dismissed-count ships empty`,
    );
    assert.equal(
      openTag(`${prefix}-dismissed-toggle`),
      `<button id="${prefix}-dismissed-toggle" class="btn small ghost health-dismissed-toggle" type="button" aria-expanded="false" aria-controls="${prefix}-dismissed" hidden>`,
    );
    assert.match(
      source,
      new RegExp(`id="${prefix}-dismissed-toggle"[^>]*>\\s*Show dismissed\\s*</button>`),
    );
    assert.equal(
      openTag(`${prefix}-dismissed`),
      `<ul class="health-list health-dismissed" id="${prefix}-dismissed" aria-label="Dismissed advisories" hidden>`,
    );
    // The join between the stylesheet and the markup: the disclosure's rules
    // select by class, and a class a node does not carry is a rule that styles
    // nothing — which no stub DOM can show. (It shipped once: a toggle with no
    // class, and a margin rule that matched nothing on either card.) So each
    // node is held to carrying the class its rules are held to selecting.
    const styles = readFileSync(new URL('../../web/styles.css', import.meta.url), 'utf8');
    for (const [part, cls] of [
      ['dismissed-count', 'health-dismissed-count'],
      ['dismissed-toggle', 'health-dismissed-toggle'],
      ['dismissed', 'health-dismissed'],
    ]) {
      assert.match(styles, new RegExp(`\\.${cls}[\\s.{:]`), `styles.css has a rule for .${cls}`);
      assert.match(
        openTag(`${prefix}-${part}`),
        new RegExp(` class="[^"]*\\b${cls}\\b[^"]*"`),
        `#${prefix}-${part} carries .${cls}, the class its styles select`,
      );
    }
    // In the card's order: the list, then the count line and the toggle, then
    // the panel the toggle owns — it is the next thing after its control — and
    // the Retry last, where it was.
    const order = ['-list', '-dismissed-count', '-dismissed-toggle', '-dismissed', '-retry'].map(
      (part) => at(`id="${prefix}${part}"`),
    );
    assert.deepEqual(
      order,
      [...order].sort((a, b) => a - b),
      `${prefix}: list, count line, toggle, panel, retry`,
    );
    // The toggle is the next Tab stop after the title when the list is empty —
    // where a last-row Dismiss leaves the focus (D9): between the two, the
    // title's own tabindex is the only tab stop and there is no control of any
    // kind. (With rows listed, their controls come first, as they always did.)
    // The stub cannot walk a tab order, so it is read from the markup;
    // comments dropped first, so one cannot hide a control.
    const between = source
      .slice(
        source.lastIndexOf('<p', at(`id="${prefix}-title"`)),
        source.lastIndexOf('<button', at(`id="${prefix}-dismissed-toggle"`)),
      )
      .replace(/<!--[\s\S]*?-->/g, '');
    assert.deepEqual(
      between.match(/<button|<a\s|<input|<select|<textarea|tabindex/g),
      ['tabindex'],
      `${prefix}: nothing focusable between the title and the toggle`,
    );
  }

  // The Status card is the last block of its panel, below the controls.
  const status = at('id="panel-status"');
  const controls = at('id="controls"');
  const card = at('id="health-card"');
  const history = at('id="panel-history"');
  assert.ok(
    status < controls && controls < card && card < history,
    'the health card sits below the controls, inside the status panel',
  );

  // The Health tab: third in the bar, its panel between History and Settings,
  // headed "Charger health", holding the second card and nothing else that moves.
  assert.ok(
    at('id="tab-status"') < at('id="tab-history"') &&
      at('id="tab-history"') < at('id="tab-health"') &&
      at('id="tab-health"') < at('id="tab-config"') &&
      at('id="tab-config"') < at('id="tab-advanced"'),
    'the bar holds Status, History, Health, Settings, Advanced in that order',
  );
  assert.equal(
    openTag('tab-health'),
    '<button class="tab" id="tab-health" type="button" role="tab" aria-selected="false" aria-controls="panel-health" data-route="health" tabindex="-1">',
  );
  assert.match(
    source.slice(at('id="tab-health"'), at('id="tab-config"')),
    /<svg class="tab-icon" aria-hidden="true"><use href="#i-health" \/><\/svg>\s*<span>Health<\/span>/,
  );
  // The symbol is drawn like its neighbours: the same opening tag as the one
  // before it, apart from the id.
  const symbol = (id) => openTag(id).replace(`id="${id}"`, 'id=…');
  assert.equal(symbol('i-health'), symbol('i-history'));
  assert.equal(
    openTag('panel-health'),
    '<section id="panel-health" class="panel" role="tabpanel" aria-labelledby="tab-health" tabindex="0" hidden>',
  );
  const health = at('id="panel-health"');
  const tabCard = at('id="charger-health-card"');
  assert.ok(history < health && health < tabCard && tabCard < at('id="panel-config"'));
  assert.match(
    source.slice(health, tabCard),
    /<p class="eyebrow">Health<\/p>\s*<h1>Charger health<\/h1>/,
    'the panel is headed "Charger health"',
  );
  // Nothing focusable between the heading and the card, and the panel holds
  // that one card: the Health screen owns no control of its own.
  const panel = source.slice(health, at('id="panel-config"'));
  assert.equal((panel.match(/<section\b/g) || []).length, 2, 'the panel and its card');
  assert.deepEqual(
    [...panel.matchAll(/\bid="([^"]+)"/g)].map((match) => match[1]),
    [
      'panel-health',
      'charger-health-card',
      'charger-health-heading',
      'charger-health-meta',
      'charger-health-title',
      'charger-health-detail',
      'charger-health-caveat',
      'charger-health-list',
      'charger-health-dismissed-count',
      'charger-health-dismissed-toggle',
      'charger-health-dismissed',
      'charger-health-retry',
    ],
    'the panel carries the card’s ids and no others',
  );
});

test('the Health screen makes one card from those ids, wires its Retry, and does nothing else', () => {
  // No test enumerates the init*() calls, and a card made late would sit on
  // its static markup until the next report, so both are pinned from source:
  // the screen hands the factory exactly the markup's ids and no options — a
  // host with nothing to hide — and its only listener is the Retry click.
  // Comments dropped, and the blank lines they leave with them.
  const code = (url) =>
    readFileSync(new URL(url, import.meta.url), 'utf8')
      .replace(/^\s*\/\/.*$/gm, '')
      .replace(/\n{2,}/g, '\n');
  const screen = code('../../web/js/screens/health.js');
  const html = readFileSync(new URL('../../web/index.html', import.meta.url), 'utf8');

  const made = /createHealthCard\(\{([^}]*)\}\);/.exec(screen);
  assert.ok(made, 'the screen makes its card with one argument: no options');
  const ids = [...made[1].matchAll(/'([^']+)'/g)].map((match) => match[1]);
  assert.deepEqual(
    ids,
    Object.values(TAB),
    'the ids are the second card’s, in the factory’s order',
  );
  for (const id of ids) {
    assert.ok(html.includes(`id="${id}"`), `#${id} is in web/index.html`);
  }
  // Every call the module makes: its own declaration, the factory, the Retry
  // lookup, the one listener and the two halves of its click — the card's own
  // and the one re-subscribe path. A subscription, a clock or another listener
  // would be a call under some name.
  const calls = [...screen.matchAll(/([\w$]+(?:\.[\w$]+)*)(?:\?\.)?\(/g)].map((m) => m[1]);
  assert.deepEqual(calls.sort(), [
    '$',
    'addEventListener',
    'card.retry',
    'createHealthCard',
    'initHealth',
    'retryStore',
  ]);
  assert.match(
    screen,
    /\$\('charger-health-retry'\)\.addEventListener\('click', \(\) => \{\s*card\.retry\(\);\s*retryStore\(\);\s*\}\);/,
    'wired as every retry-carrying screen wires one',
  );

  // The app makes both hosts at boot, before any report can paint either.
  const app = code('../../web/app.js');
  assert.match(
    app,
    /\n {2}initStatus\(\);\n {2}initHealth\(\);\n {2}initHistory\(\);\n/,
    'main() initialises the Health screen between the Status and History screens',
  );
});
