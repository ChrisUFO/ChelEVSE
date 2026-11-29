import { test } from 'node:test';
import assert from 'node:assert/strict';
import { dateLabel } from '../../web/js/format.js';

// The health card's whole state machine is this projection (#158), so it is
// driven here with no DOM and no Firebase: unknown versus known, the firmware
// gates, the three-fact presentation and the copy that must never turn a record
// into an emergency or a gap into health.
import {
  ACK_CONFIRM_MS,
  ACK_ID_MAX,
  HEALTH_STALE_AFTER_MS,
  acknowledgeableId,
  ackControlState,
  advisoryName,
  createAckTracker,
  dismissControlState,
  healthQuiet,
  healthState,
  restoreControlState,
} from '../../web/js/health.js';

// Local timestamps, so a fixture reads the same in every timezone (the date
// labels are local, like the rest of the app).
const at = (year, month, day, hour = 12, minute = 0) =>
  new Date(year, month - 1, day, hour, minute).getTime();
const NOW = at(2026, 11, 16, 9, 30);
const seconds = (ms) => Math.floor(ms / 1000);
// A complete, quiet report: both gates closed, nothing listed. The document
// a current bridge writes (#186): it carries the ack capability fact.
const report = (overrides = {}) => ({
  reachable: true,
  source: 'http',
  checked_at: seconds(at(2026, 11, 16, 9, 15)),
  gates: { settings_known: true, relay_health_known: true },
  counters: { nogndcount: 0, gfcicount: 0, stuckcount: 0 },
  advisories: [],
  alerted: {},
  acks: {},
  ack_command: true,
  ...overrides,
});
const visit = (doc, extra = {}) => healthState({ doc, nowMs: NOW, ...extra });
const NO_FAULT_WORDING = /no faults|all clear|is safe|\bhealthy\b/i;
// "Safety checks aren't reported" is a fact about the report; a verdict
// about the charger is what this guards against.
const NO_SAFETY_CLAIM = /is safe|all clear|\bhealthy\b|no faults/i;
// The all-dismissed card's detail (#227): the owner's copy, typed once.
const DISMISSED_DETAIL =
  'Dismissed on this device, hidden until you restore them or the charger reports them differently.';

// Every string the card can show, flattened for the copy guards — the
// dismissed rows' and the count line's with the rest (#227).
function copyOf(state) {
  return [
    state.title,
    state.detail,
    state.meta,
    state.caveat,
    state.disclosure.line,
    ...state.advisories.flatMap((row) => [
      row.name,
      row.seen,
      row.presentationLabel,
      row.severityLabel,
    ]),
    ...state.hidden.flatMap((row) => [
      row.name,
      row.seen,
      row.dismissedLabel,
      row.presentationLabel,
      row.severityLabel,
    ]),
  ]
    .filter(Boolean)
    .join(' ');
}

test('an absent document is health unknown, never "no faults"', () => {
  for (const state of [visit(null), healthState({ nowMs: NOW }), healthState()]) {
    assert.equal(state.state, 'unknown');
    assert.equal(state.reason, 'absent');
    assert.equal(state.title, 'Health unknown');
    assert.match(state.detail, /hasn’t reported its health yet/);
    assert.equal(state.meta, '');
    assert.deepEqual(state.advisories, []);
    assert.doesNotMatch(copyOf(state), NO_FAULT_WORDING);
  }
});

test('an unreachable, unsupported or unreadable report is health unknown', () => {
  const unreachable = visit(report({ reachable: false }));
  assert.equal(unreachable.reason, 'unreachable');
  assert.equal(unreachable.title, 'Health unknown');
  assert.match(unreachable.detail, /couldn’t reach the charger/);

  const unsupported = visit(report({ source: 'unsupported', reachable: false }));
  assert.equal(unsupported.reason, 'unsupported');
  assert.match(unsupported.detail, /firmware doesn’t report health/);

  // A document that cannot positively say the check succeeded is not health:
  // the absent flag is exactly the silence the card must not read as good news.
  const unusable = visit(report({ reachable: undefined }));
  assert.equal(unusable.reason, 'unusable');
  assert.match(unusable.detail, /couldn’t be read/);

  for (const state of [unreachable, unsupported, unusable]) {
    assert.equal(state.state, 'unknown');
    assert.equal(state.tone, 'muted');
    assert.deepEqual(state.advisories, []);
    assert.doesNotMatch(copyOf(state), NO_FAULT_WORDING);
  }
});

test('a listener error is its own unknown, not a stale report', () => {
  // The screen drops the last projection when the listener fails, so a document
  // cannot ride along here either: the card never presents data as current that
  // no live listener stands behind.
  const state = healthState({ doc: report(), error: true, nowMs: NOW });
  assert.equal(state.state, 'unknown');
  assert.equal(state.reason, 'error');
  assert.equal(state.detail, 'Couldn’t load charger health.');
  assert.equal(state.meta, '');
  assert.deepEqual(state.advisories, []);
});

test('the 24 h guard bounds an ever-change document, not a heartbeat', () => {
  // The document is written only when the advisory projection changes, so a
  // stable, healthy charger writes nothing for days: just inside the guard it is
  // still the current report.
  const fresh = report({ checked_at: seconds(NOW - (HEALTH_STALE_AFTER_MS - 60_000)) });
  const known = visit(fresh);
  assert.equal(known.state, 'none');

  // Exactly at the bound is not yet older than it.
  const edge = visit(report({ checked_at: seconds(NOW - HEALTH_STALE_AFTER_MS) }));
  assert.equal(edge.state, 'none');

  const stale = visit(report({ checked_at: seconds(NOW - HEALTH_STALE_AFTER_MS - 1000) }));
  assert.equal(stale.state, 'unknown');
  assert.equal(stale.reason, 'stale');
  assert.equal(stale.detail, 'The last health report is over a day old.');
  // The stamp of the report we cannot use is still worth showing — it is why the
  // card is unknown.
  assert.match(stale.meta, /^Checked 15 Nov$/);
  assert.doesNotMatch(copyOf(stale), NO_FAULT_WORDING);
});

test('a report with no usable check time is unknown, not trusted', () => {
  for (const checked_at of [undefined, null, 0, 'yesterday', { toMillis: () => NOW }]) {
    const state = visit(report({ checked_at }));
    assert.equal(state.state, 'unknown');
    assert.equal(state.reason, 'stale');
    assert.equal(state.detail, 'The last health report has no usable check time.');
    assert.equal(state.meta, '');
  }
});

test('a complete quiet report is neutral "no advisories", never green', () => {
  const state = visit(report());
  assert.equal(state.state, 'none');
  assert.equal(state.title, 'No advisories');
  assert.equal(state.detail, 'The charger’s last health check listed none.');
  assert.equal(state.tone, 'muted', 'a quiet report earns no colour');
  assert.equal(state.incomplete, false);
  assert.equal(state.caveat, '');
  assert.equal(state.meta, 'Checked 09:15');
  assert.doesNotMatch(copyOf(state), NO_FAULT_WORDING);
});

test('an empty list under an open gate is incomplete health, not health', () => {
  // `relay_health_known: false` is this charger's permanent state (8.2.3 has no
  // `$GL` block): the gateway never evaluates the wear/relay rules, so silence
  // proves nothing about them.
  const relay = visit(report({ gates: { settings_known: true, relay_health_known: false } }));
  assert.equal(relay.state, 'incomplete');
  assert.equal(relay.incomplete, true);
  assert.equal(relay.title, 'Health incomplete');
  assert.equal(relay.tone, 'warn');
  assert.equal(
    relay.detail,
    'Relay health isn’t reported, so some advisory checks may be missing.',
  );
  assert.equal(relay.caveat, '', 'the headline sentence is not repeated as a caveat');
  assert.notEqual(relay.title, 'No advisories');
  assert.doesNotMatch(copyOf(relay), /listed none/);

  const settings = visit(report({ gates: { settings_known: false, relay_health_known: true } }));
  assert.equal(settings.state, 'incomplete');
  assert.equal(
    settings.detail,
    'Safety checks aren’t reported, so some advisory checks may be missing.',
  );

  const both = visit(report({ gates: { settings_known: false, relay_health_known: false } }));
  assert.equal(
    both.detail,
    'Safety and relay checks aren’t reported, so some advisory checks may be missing.',
  );

  // A document that carries no gates at all evaluated nothing it can vouch for.
  const missing = visit(report({ gates: undefined }));
  assert.equal(missing.state, 'incomplete');
  assert.equal(missing.incomplete, true);
});

test('an open gate beside a listed advisory rides the caveat line', () => {
  const state = visit(
    report({
      gates: { settings_known: true, relay_health_known: false },
      advisories: [
        {
          id: 'fault.no_ground',
          severity: 'critical',
          acked: false,
          first_seen: seconds(at(2026, 11, 8)),
          classification: 'historical',
          corroborated: false,
        },
      ],
    }),
  );
  assert.equal(state.state, 'advisories');
  assert.equal(state.incomplete, true);
  assert.equal(
    state.caveat,
    'Relay health isn’t reported, so some advisory checks may be missing.',
  );
  assert.notEqual(state.detail, state.caveat, 'the gate sentence appears once, in one place');
  assert.equal(state.tone, 'warn');
});

test('a firmware that never reports relay health is a neutral fact, not an amber gap', () => {
  // `relay_health_supported: false` is the bridge's capability fact (#181):
  // this generation's silence is permanent, so the card says so plainly
  // instead of waiting for it forever.
  const state = visit(
    report({
      gates: { settings_known: true, relay_health_known: false, relay_health_supported: false },
    }),
  );
  assert.equal(state.state, 'incomplete');
  assert.equal(state.incomplete, true);
  assert.equal(state.title, 'Health incomplete');
  assert.equal(state.tone, 'muted', 'a capability fact is not a warning');
  assert.equal(state.detail, 'Relay health isn’t reported by this firmware.');
  assert.equal(state.caveat, '', 'the headline sentence is not repeated as a caveat');
  assert.notEqual(state.title, 'No advisories');
  assert.doesNotMatch(copyOf(state), /listed none|may be missing/);

  // An explicit `true` is "may report": today's amber gap, unchanged — as is
  // the field's absence everywhere else in this file.
  const mayReport = visit(
    report({
      gates: { settings_known: true, relay_health_known: false, relay_health_supported: true },
    }),
  );
  assert.equal(mayReport.tone, 'warn');
  assert.equal(
    mayReport.detail,
    'Relay health isn’t reported, so some advisory checks may be missing.',
  );

  // Data beats the table: a relay block that arrived closes the gate, and the
  // capability fact neither re-opens it nor appends its sentence.
  const known = visit(
    report({
      gates: { settings_known: true, relay_health_known: true, relay_health_supported: false },
    }),
  );
  assert.equal(known.state, 'none');
  assert.equal(known.caveat, '');
  assert.equal(known.tone, 'muted');
});

test('an unknown safety gate beside an unsupported relay gate warns on safety alone', () => {
  const state = visit(
    report({
      gates: { settings_known: false, relay_health_known: false, relay_health_supported: false },
    }),
  );
  assert.equal(state.state, 'incomplete');
  assert.equal(state.tone, 'warn', 'the safety gate is still an open question');
  assert.equal(
    state.detail,
    'Safety checks aren’t reported, so some advisory checks may be missing. Relay health isn’t reported by this firmware.',
  );
});

test('an unsupported relay gate rides the caveat line neutrally beside advisories', () => {
  const entry = {
    id: 'fault.no_ground',
    severity: 'critical',
    acked: false,
    first_seen: seconds(at(2026, 11, 8)),
    classification: 'historical',
    corroborated: false,
  };
  const state = visit(
    report({
      gates: { settings_known: true, relay_health_known: false, relay_health_supported: false },
      advisories: [entry],
    }),
  );
  assert.equal(state.state, 'advisories');
  assert.equal(state.incomplete, true);
  assert.equal(state.caveat, 'Relay health isn’t reported by this firmware.');
  assert.equal(state.tone, 'muted');

  // The same composition with the safety gate open too: the amber sentence
  // first, the neutral one appended — never merged into one amber claim.
  const mixed = visit(
    report({
      gates: { settings_known: false, relay_health_known: false, relay_health_supported: false },
      advisories: [entry],
    }),
  );
  assert.equal(mixed.state, 'advisories');
  assert.equal(mixed.tone, 'warn');
  assert.equal(
    mixed.caveat,
    'Safety checks aren’t reported, so some advisory checks may be missing. Relay health isn’t reported by this firmware.',
  );

  // An active corroborated advisory beside the unsupported gate keeps its
  // severity's tone: liveness outranks the capability fact, so the card is
  // never muted below a live condition while the caveat stays neutral.
  const active = visit(
    report({
      gates: { settings_known: true, relay_health_known: false, relay_health_supported: false },
      advisories: [{ ...entry, classification: 'active', corroborated: true }],
    }),
  );
  assert.equal(active.state, 'advisories');
  assert.equal(active.tone, 'err');
  assert.equal(active.caveat, 'Relay health isn’t reported by this firmware.');
});

test('a counter-derived critical is recorded, and stays critical', () => {
  // The live shape on this charger: `fault.no_ground` from a real trip, its
  // counter at 7, acknowledged on the gateway. The card must present a record —
  // severity verbatim, no emergency wording, and no tie to charging at all.
  const state = visit(
    report({
      gates: { settings_known: true, relay_health_known: false },
      counters: { nogndcount: 7, gfcicount: 0, stuckcount: 0 },
      advisories: [
        {
          id: 'fault.no_ground',
          category: 'fault',
          severity: 'critical',
          firmware_sticky: false,
          acked: true,
          first_seen: seconds(at(2026, 11, 8, 17, 12)),
          last_seen: seconds(at(2026, 11, 16, 9, 15)),
          classification: 'acknowledged',
          corroborated: false,
          counter_token: 7,
          first_observed: seconds(at(2026, 11, 13)),
        },
      ],
      acks: { 'fault.no_ground': seconds(at(2026, 11, 14)) },
    }),
  );
  assert.equal(state.state, 'advisories');
  assert.equal(state.counts.acknowledged, 1);
  const [row] = state.advisories;
  assert.equal(row.presentation, 'acknowledged');
  assert.equal(row.presentationLabel, 'Acknowledged');
  assert.equal(row.severity, 'critical', 'severity passes through verbatim');
  assert.equal(row.severityLabel, 'Critical');
  assert.equal(row.name, 'No ground');
  assert.equal(row.seen, 'First seen 8 Nov');
  assert.equal(state.title, '1 acknowledged advisory');
  assert.match(state.detail, /Acknowledged on the charger, kept here for the record/);
  // Nothing ties health to whether power is flowing, and nothing calls it fine.
  assert.doesNotMatch(copyOf(state), /charging|is safe|all clear|healthy|emergency/i);
});

test('an unacknowledged historical advisory reads as recorded, not active', () => {
  const state = visit(
    report({
      advisories: [
        {
          id: 'fault.no_ground',
          severity: 'critical',
          acked: false,
          first_seen: seconds(at(2026, 11, 8)),
          classification: 'historical',
          corroborated: false,
        },
      ],
    }),
  );
  const [row] = state.advisories;
  assert.equal(row.presentation, 'recorded');
  assert.equal(row.presentationLabel, 'Recorded');
  assert.equal(state.title, '1 recorded advisory');
  assert.equal(
    state.detail,
    'Recorded by the charger, not reported as present now.',
    'the record says what it is: an event, not a present condition',
  );
  assert.equal(state.tone, 'muted');
});

test('acks[<id>] counts as acknowledged before the next poll reports it', () => {
  // The ack command writes `acks.<id>` immediately; the gateway's own `acked`
  // flag only reaches this document at the next 300 s health poll (D5). An
  // entry the owner just acknowledged must read as acknowledged, not active.
  const entry = {
    id: 'thermal.high_temp',
    severity: 'warning',
    acked: false,
    first_seen: seconds(at(2026, 11, 15)),
    classification: 'active',
    corroborated: true,
  };
  const active = visit(report({ advisories: [entry] }));
  assert.equal(active.advisories[0].presentation, 'active');
  assert.equal(active.title, '1 active advisory');

  const acked = visit(report({ advisories: [entry], acks: { 'thermal.high_temp': 1794875072 } }));
  assert.equal(acked.advisories[0].presentation, 'acknowledged');
  assert.equal(acked.counts.acknowledged, 1);
  // A differently-keyed ack leaves it alone.
  const other = visit(report({ advisories: [entry], acks: { 'fault.no_ground': 1794875072 } }));
  assert.equal(other.advisories[0].presentation, 'active');
});

test('rows order active first (worst severity), then records newest-first, acked last', () => {
  const row = (id, classification, firstSeen, extra = {}) => ({
    id,
    severity: 'info',
    acked: false,
    first_seen: seconds(firstSeen),
    classification,
    corroborated: classification === 'active',
    ...extra,
  });
  const state = visit(
    report({
      advisories: [
        row('wear.relay_life', 'historical', at(2026, 10, 1)),
        row('safety.vent_check', 'active', at(2026, 11, 10), { severity: 'warning' }),
        row('fault.no_ground', 'acknowledged', at(2026, 11, 2)),
        row('fault.stuck_relay', 'active', at(2026, 11, 12), { severity: 'critical' }),
        row('wear.relay_cold_open', 'historical', at(2026, 11, 14)),
      ],
    }),
  );
  assert.deepEqual(
    state.advisories.map((entry) => entry.id),
    [
      'fault.stuck_relay', // active, critical
      'safety.vent_check', // active, warning
      'wear.relay_cold_open', // record, newest first
      'wear.relay_life',
      'fault.no_ground', // acknowledged last
    ],
  );
  assert.deepEqual(state.counts, { active: 2, recorded: 2, acknowledged: 1 });
  assert.equal(state.state, 'advisories');
  // A live critical drives the card's marker; the records stay as they are.
  assert.equal(state.tone, 'err');
  assert.equal(state.severity, undefined);
});

test('a mixed list counts each class and names their totals', () => {
  const state = visit(
    report({
      advisories: [
        {
          id: 'safety.ground_check',
          severity: 'critical',
          acked: false,
          first_seen: seconds(at(2026, 11, 12)),
          classification: 'active',
          corroborated: true,
        },
        {
          id: 'wear.relay_life',
          severity: 'warning',
          acked: false,
          first_seen: seconds(at(2026, 10, 20)),
          classification: 'historical',
          corroborated: false,
        },
        {
          id: 'fault.stuck_relay',
          severity: 'critical',
          acked: true,
          first_seen: seconds(at(2026, 9, 2)),
          classification: 'acknowledged',
        },
      ],
    }),
  );
  assert.equal(state.title, '3 advisories');
  assert.equal(state.detail, '1 active, 1 recorded, 1 acknowledged.');
  assert.equal(state.tone, 'err');
});

test('an active advisory with no usable severity is present, at warning weight', () => {
  const state = visit(
    report({
      advisories: [
        {
          id: 'future.unknown_rule',
          severity: undefined,
          acked: false,
          classification: 'active',
          corroborated: true,
        },
      ],
    }),
  );
  const [row] = state.advisories;
  assert.equal(row.presentation, 'active');
  assert.equal(row.severityLabel, '', 'no invented rating');
  assert.equal(row.name, 'Unknown rule', 'an unknown id still gets a readable name');
  assert.equal(state.tone, 'warn');
});

test('a missing classification falls back to the corroboration fact', () => {
  const bare = visit(
    report({ advisories: [{ id: 'fault.no_ground', severity: 'critical', acked: false }] }),
  );
  assert.equal(bare.advisories[0].presentation, 'recorded');
  const corroborated = visit(
    report({
      advisories: [
        { id: 'fault.no_ground', severity: 'critical', acked: false, corroborated: true },
      ],
    }),
  );
  assert.equal(corroborated.advisories[0].presentation, 'active');
});

test('advisory names cover the firmware rules and fall back to the id', () => {
  assert.equal(advisoryName('fault.gfci_tripped'), 'GFCI tripped');
  assert.equal(advisoryName('wear.stuck_relay_recovery'), 'Stuck relay recovery');
  assert.equal(advisoryName('thermal.high_temp'), 'High temperature');
  assert.equal(advisoryName('notifications_list_full'), 'Notifications list full');
  assert.equal(advisoryName(''), 'Advisory');
  assert.equal(advisoryName(undefined), 'Advisory');
});

test('the check stamp is a clock time today and a date once ambiguous', () => {
  const today = visit(report({ checked_at: seconds(at(2026, 11, 16, 7, 5)) }));
  assert.equal(today.meta, 'Checked 07:05');
  const yesterday = visit(report({ checked_at: seconds(at(2026, 11, 15, 22, 40)) }));
  assert.equal(yesterday.meta, 'Checked 15 Nov');
  const lastYear = visit(report({ checked_at: seconds(at(2025, 12, 30, 8, 0)) }));
  assert.equal(lastYear.meta, 'Checked 30 Dec 2025');
});

test('every state exposes the same shape for the screen to paint', () => {
  const FAULT = {
    id: 'fault.no_ground',
    severity: 'critical',
    acked: false,
    classification: 'historical',
    corroborated: false,
  };
  // A row a record hides: the disclosure's two fields have content here and
  // nowhere above, so its shape is pinned on each side of that line — on a
  // complete report, and under an open gate.
  const hidden = {
    'fault.no_ground': { severity: 'critical', dismissedAt: NOW, reportedPresent: false },
  };
  const states = [
    visit(null),
    healthState({ error: true, nowMs: NOW }),
    visit(report()),
    visit(report({ gates: { settings_known: false, relay_health_known: false } })),
    visit(report({ advisories: [FAULT] })),
    visit(report({ advisories: [FAULT] }), { dismissals: hidden }),
    visit(
      report({
        advisories: [FAULT, { ...FAULT, id: 'fault.stuck_relay' }],
        gates: { settings_known: true, relay_health_known: false },
      }),
      { dismissals: hidden },
    ),
  ];
  for (const state of states) {
    for (const key of ['state', 'tone', 'title', 'detail', 'meta', 'caveat']) {
      assert.equal(typeof state[key], 'string', `${key} is a string in ${state.state}`);
    }
    assert.ok(
      state.reason === null || typeof state.reason === 'string',
      'reason names the unknown case, or is null when the report is known',
    );
    assert.equal(typeof state.incomplete, 'boolean');
    assert.ok(Array.isArray(state.advisories));
    assert.deepEqual(Object.keys(state.counts).sort(), ['acknowledged', 'active', 'recorded']);
    // The records the screen keeps: a map on a usable report, `null` on an
    // unknown state — never a missing key, never an array (#205).
    assert.ok(
      state.dismissals === null ||
        (typeof state.dismissals === 'object' &&
          !Array.isArray(state.dismissals) &&
          Object.getPrototypeOf(state.dismissals) === Object.prototype),
      `${state.state} answers dismissals with a map or null`,
    );
    // The disclosure (#227): the hidden rows are an array of the same rows
    // the list holds, and its copy is one object of three strings — the count
    // line (empty when nothing is hidden) and the toggle's two labels.
    assert.ok(Array.isArray(state.hidden), `${state.state} answers hidden with an array`);
    for (const row of state.hidden) {
      for (const key of [
        'id',
        'name',
        'presentation',
        'presentationLabel',
        'seen',
        'dismissedLabel',
      ]) {
        assert.equal(typeof row[key], 'string', `${key} is a string on a hidden row`);
      }
      assert.ok(row.dismissedAt === null || Number.isFinite(row.dismissedAt));
      assert.equal(typeof row.restorable, 'boolean');
    }
    assert.deepEqual(Object.keys(state.disclosure), ['line', 'show', 'hide']);
    for (const key of ['line', 'show', 'hide']) {
      assert.equal(typeof state.disclosure[key], 'string', `disclosure.${key} is a string`);
    }
    assert.deepEqual(
      [state.disclosure.show, state.disclosure.hide],
      ['Show dismissed', 'Hide dismissed'],
    );
    assert.ok(['unknown', 'incomplete', 'none', 'advisories'].includes(state.state));
    assert.ok(['muted', 'warn', 'err', 'accent'].includes(state.tone));
    assert.doesNotMatch(copyOf(state), NO_SAFETY_CLAIM, `${state.state} makes no safety claim`);
  }
});

// ---------- the quiet predicate ----------
//
// Whether a report leaves the Status screen for the Health tab is
// `healthQuiet`'s alone, read from the two fields of the projection above. The
// whole state × tone grid is pinned first — no cell is decided by accident —
// and then every cell the projection reaches is tied to a report that
// produces it, so the grid is not an abstraction drifting from the projection.

test('only "No advisories" and the muted incomplete report are quiet: the whole state × tone grid', () => {
  const STATES = ['none', 'incomplete', 'unknown', 'advisories'];
  const TONES = ['muted', 'warn', 'err', 'accent'];
  for (const state of STATES) {
    for (const tone of TONES) {
      const quiet = state === 'none' || (state === 'incomplete' && tone === 'muted');
      assert.equal(healthQuiet({ state, tone }), quiet, `${state} × ${tone}`);
    }
  }
  // Neither field settles it alone: `incomplete` is also amber, and `muted` is
  // the tone of every unknown report.
  assert.equal(healthQuiet({ state: 'incomplete', tone: 'warn' }), false);
  assert.equal(healthQuiet({ state: 'unknown', tone: 'muted' }), false);
});

test('every report the projection reaches is quiet exactly as the grid says', () => {
  const FAULT = {
    id: 'fault.no_ground',
    severity: 'critical',
    acked: false,
    first_seen: seconds(at(2026, 11, 8)),
    classification: 'historical',
    corroborated: false,
  };
  const listed = (entry) => report({ advisories: [entry] });
  const active = (entry) => ({ ...entry, classification: 'active', corroborated: true });

  // The two quiet reports: nothing listed on a complete check, and the only
  // open gate one this firmware never reports.
  for (const [cell, state] of [
    [['none', 'muted'], visit(report())],
    [
      ['incomplete', 'muted'],
      visit(
        report({
          gates: { settings_known: true, relay_health_known: false, relay_health_supported: false },
        }),
      ),
    ],
  ]) {
    assert.deepEqual([state.state, state.tone], cell, 'the fixture reaches the cell it names');
    assert.equal(healthQuiet(state), true, `${cell.join(' × ')} is quiet`);
  }

  // Everything else is news: an amber gate, every unknown reason, and any
  // undismissed row — Active, Recorded or Acknowledged, at any severity.
  const news = [
    visit(report({ gates: { settings_known: true, relay_health_known: false } })),
    visit(report({ gates: { settings_known: false, relay_health_known: true } })),
    visit(null),
    healthState({ doc: report(), error: true, nowMs: NOW }),
    visit(report({ reachable: false })),
    visit(report({ source: 'unsupported', reachable: false })),
    visit(report({ reachable: undefined })),
    visit(report({ checked_at: undefined })),
    visit(report({ checked_at: seconds(NOW - HEALTH_STALE_AFTER_MS - 1000) })),
    visit(listed({ ...FAULT, acked: true, classification: 'acknowledged' })),
    visit(listed(FAULT)),
    visit(listed({ ...FAULT, severity: 'info' })),
    visit(listed({ ...FAULT, severity: 'info', acked: true, classification: 'acknowledged' })),
    visit(listed(active({ ...FAULT, severity: 'info' }))),
    visit(listed(active({ ...FAULT, severity: 'warning' }))),
    visit(listed(active(FAULT))),
  ];
  const reached = new Set();
  for (const state of news) {
    reached.add(`${state.state}×${state.tone}`);
    assert.equal(
      healthQuiet(state),
      false,
      `${state.state} × ${state.tone} keeps the card on Status`,
    );
  }
  // Each of the other six reachable cells has a report here.
  assert.deepEqual([...reached].sort(), [
    'advisories×accent',
    'advisories×err',
    'advisories×muted',
    'advisories×warn',
    'incomplete×warn',
    'unknown×muted',
  ]);

  // Dismissed rows count as nothing listed: an all-dismissed complete report
  // is quiet, and under an amber gate it is still incomplete and still news.
  const dismissed = {
    'fault.no_ground': { severity: 'critical', dismissedAt: NOW, reportedPresent: false },
  };
  assert.equal(healthQuiet(visit(listed(FAULT), { dismissals: dismissed })), true);
  assert.equal(
    healthQuiet(
      visit(
        report({ gates: { settings_known: true, relay_health_known: false }, advisories: [FAULT] }),
        { dismissals: dismissed },
      ),
    ),
    false,
  );
});

// ---------- acknowledgement (#158, PR-6) ----------
//
// The control is a projection fact plus a small DOM-free state machine, so both
// halves are driven here: what a row offers, and what a click settles into. The
// successful click is proved by the snapshot alone — nothing in this module can
// mark an advisory acknowledged on its own.

// The live shape on this charger: one counter-derived critical, not muted.
const RECORDED = {
  id: 'fault.no_ground',
  severity: 'critical',
  acked: false,
  first_seen: seconds(at(2026, 11, 8)),
  classification: 'historical',
  corroborated: false,
};
const recordedRow = () => visit(report({ advisories: [RECORDED] })).advisories[0];

// A tracker bound to fake timers and a controllable write, so the bounded wait
// and the generation guard are exercised without a clock.
function trackerHarness({ write, ...rest } = {}) {
  const timers = [];
  const writes = [];
  const repaints = [];
  const tracker = createAckTracker({
    write: (id) => {
      writes.push(id);
      // The default write never settles: the attempt stays in flight.
      return write ? write(id) : new Promise(() => {});
    },
    schedule: (fn, ms) => {
      const timer = { fn, ms, cancelled: false };
      timers.push(timer);
      return timer;
    },
    cancel: (timer) => {
      if (timer) timer.cancelled = true;
    },
    onChange: (id) => repaints.push(id),
    ...rest,
  });
  return { tracker, timers, writes, repaints };
}

const flush = () => new Promise((resolve) => setImmediate(resolve));

test('the acknowledgement id grammar is the bridge’s own', () => {
  for (const id of [
    'a',
    'fault.no_ground',
    'safety.ground_check',
    'notifications_list_full',
    'a.b.c',
    'a'.repeat(ACK_ID_MAX),
  ]) {
    assert.equal(acknowledgeableId(id), true, id);
  }
  for (const id of [
    '',
    'Fault.no_ground',
    'fault..no_ground',
    '.fault',
    'fault.',
    'fault no_ground',
    '1fault',
    '_fault',
    'fault.no-ground',
    // Trailing line terminators: the bridge's `\Z`, the rules' RE2 `$` and
    // JavaScript's `$` are all end-of-input, so none of the four may pass
    // (PR #177 pinned the same set on the bridge/rules side).
    'fault.no_ground\n',
    'fault.no_ground\r',
    'fault.no_ground\u2028',
    'fault.no_ground\u2029',
    'a'.repeat(ACK_ID_MAX + 1),
    null,
    undefined,
    42,
    {},
  ]) {
    assert.equal(acknowledgeableId(id), false, String(id));
  }
});

test('only an unacknowledged advisory with a usable id offers the control', () => {
  assert.equal(recordedRow().canAcknowledge, true);
  // Already muted: nothing left to do.
  assert.equal(
    visit(report({ advisories: [{ ...RECORDED, acked: true, classification: 'acknowledged' }] }))
      .advisories[0].canAcknowledge,
    false,
  );
  // The command's own record counts before the next poll reports it (D5).
  assert.equal(
    visit(report({ advisories: [RECORDED], acks: { 'fault.no_ground': 1794875072 } })).advisories[0]
      .canAcknowledge,
    false,
  );
  // An ack for another advisory does not mute this one.
  assert.equal(
    visit(report({ advisories: [RECORDED], acks: { 'thermal.high_temp': 1794875072 } }))
      .advisories[0].canAcknowledge,
    true,
  );
  // An id the bridge would refuse offers a control that could only fail.
  assert.equal(
    visit(report({ advisories: [{ ...RECORDED, id: 'Fault.No_Ground' }] })).advisories[0]
      .canAcknowledge,
    false,
  );
  // Unknown health lists no advisories, so it offers nothing at all.
  assert.deepEqual(visit(null).advisories, []);
  assert.deepEqual(visit(report({ reachable: false })).advisories, []);
  assert.deepEqual(visit(report({ advisories: [RECORDED] }), { error: true }).advisories, []);
});

test('the control is fail-closed on the bridge’s ack_command capability', () => {
  // Deploy skew (#159): a web deploy ahead of its bridge reads a document
  // with no `ack_command` — an older bridge cannot perform the command the
  // control writes, so every row hides it rather than offering a button
  // that could only fail. Only an explicit `true` shows it.
  const legacy = report({ advisories: [RECORDED] });
  delete legacy.ack_command; // the exact shape an older bridge leaves
  for (const state of [
    visit(legacy),
    visit(report({ advisories: [RECORDED], ack_command: undefined })),
    visit(report({ advisories: [RECORDED], ack_command: null })),
    visit(report({ advisories: [RECORDED], ack_command: false })),
    visit(report({ advisories: [RECORDED], ack_command: 'true' })),
  ]) {
    assert.equal(state.advisories[0].canAcknowledge, false);
    // The control shape the screen paints follows, and even a synthetic row
    // handed straight to the tracker can start no write.
    assert.equal(ackControlState(state.advisories[0]).show, false);
    const tracker = createAckTracker({ write: () => Promise.resolve({}) });
    assert.equal(tracker.start(state.advisories[0]), false);
  }

  assert.equal(visit(report({ advisories: [RECORDED] })).advisories[0].canAcknowledge, true);

  // The firmware-level gate stands regardless of the capability fact: an
  // unsupported source lists no advisories at all, so nothing offers a
  // control on firmware that cannot report health.
  assert.deepEqual(visit(report({ source: 'unsupported' })).advisories, []);
});

test('the control reads idle, busy, then the bridge’s reason — never “acknowledged”', () => {
  const row = recordedRow();
  assert.deepEqual(ackControlState(row), {
    show: true,
    busy: false,
    disabled: false,
    label: 'Acknowledge',
    ariaLabel: 'Acknowledge No ground',
    message: '',
  });

  // Busy: disabled, labelled, and no stale reason under a live attempt.
  const busy = ackControlState(row, { pending: true, failure: { kind: 'send' } });
  assert.equal(busy.busy, true);
  assert.equal(busy.disabled, true);
  assert.equal(busy.label, 'Acknowledging…');
  assert.equal(busy.ariaLabel, 'Acknowledging No ground');
  assert.equal(busy.message, '');

  // The bridge's own reason, in the owner's words where it has a plain one.
  const message = (failure) => ackControlState(row, { failure }).message;
  assert.equal(
    message({ kind: 'command', reason: 'no such active notification' }),
    'Not acknowledged — the charger no longer lists this advisory.',
  );
  assert.equal(
    message({ kind: 'command', reason: 'invalid notification id' }),
    'Not acknowledged — the charger wouldn’t accept this advisory’s id.',
  );
  // An unmapped reason is passed through: it is more specific than a generic line.
  assert.equal(
    message({ kind: 'command', reason: 'acknowledgement refused by the charger (HTTP 403)' }),
    'Not acknowledged — acknowledgement refused by the charger (HTTP 403).',
  );
  assert.equal(message({ kind: 'command' }), 'Not acknowledged — the charger didn’t say why.');
  assert.equal(message({ kind: 'send' }), 'Couldn’t send — check your connection and try again.');
  assert.equal(
    message({ kind: 'timeout' }),
    'The charger didn’t confirm the acknowledgement in time.',
  );
  assert.equal(
    message({ kind: 'late' }),
    'The charger acknowledged it; this screen hasn’t caught up yet.',
  );

  // A row that offers no control paints nothing, whatever the state says.
  const acked = visit(report({ advisories: [{ ...RECORDED, acked: true }] })).advisories[0];
  const none = ackControlState(acked, { pending: true });
  assert.equal(none.show, false);
  assert.equal(none.label, '');
  assert.equal(none.message, '');
});

test('a click writes one command, and a second click while it is in flight writes nothing', () => {
  const { tracker, writes, repaints } = trackerHarness();
  const row = recordedRow();

  assert.equal(tracker.start(row), true);
  assert.deepEqual(
    writes,
    ['fault.no_ground'],
    'the id is the only payload detail the tracker owns',
  );
  // The card is busy before the write leaves, so the row repaints disabled.
  assert.equal(tracker.state(row.id).pending, true);
  assert.equal(ackControlState(row, tracker.state(row.id)).disabled, true);

  assert.equal(tracker.start(row), false);
  assert.equal(writes.length, 1, 'the double click cannot write twice');
  assert.deepEqual(repaints, [row.id], 'one repaint, from the accepted click');

  // Nothing else can start an attempt.
  assert.equal(tracker.start({ ...row, canAcknowledge: false }), false);
  assert.equal(tracker.start({ ...row, id: 'Fault.No_Ground' }), false);
  assert.equal(tracker.start(null), false);
  assert.equal(tracker.start(undefined), false);
  assert.equal(writes.length, 1);
  tracker.reset();
});

test('the snapshot is the success signal: it ends the wait, and the row flips', () => {
  const { tracker, timers } = trackerHarness();
  const row = recordedRow();
  tracker.start(row);

  const acked = visit(
    report({ advisories: [{ ...RECORDED, acked: true, classification: 'acknowledged' }] }),
  );
  tracker.snapshot(acked.advisories);

  assert.equal(tracker.state(row.id).pending, false);
  assert.equal(tracker.state(row.id).failure, null);
  assert.equal(timers[0].cancelled, true, 'the bounded wait is over');
  assert.equal(acked.advisories[0].presentationLabel, 'Acknowledged');
  assert.equal(ackControlState(acked.advisories[0]).show, false);
  tracker.reset();
});

test('a snapshot that still reports the condition leaves the wait running', () => {
  // No optimistic flip in either direction: only an acknowledged listing ends it.
  const { tracker, timers } = trackerHarness();
  const row = recordedRow();
  tracker.start(row);
  tracker.snapshot(visit(report({ advisories: [RECORDED] })).advisories);
  assert.equal(tracker.state(row.id).pending, true);
  assert.equal(timers[0].cancelled, false);
  assert.equal(row.presentation, 'recorded');
  tracker.reset();
});

test('a failed command carries the bridge’s reason and never acknowledges the row', async () => {
  const { tracker } = trackerHarness({ write: () => Promise.resolve({ id: 'cmd-1' }) });
  const row = recordedRow();
  tracker.start(row);
  await flush();

  tracker.command([{ id: 'cmd-1', status: 'failed', error: 'no such active notification' }]);

  const state = tracker.state(row.id);
  assert.equal(state.pending, false);
  assert.deepEqual(state.failure, { kind: 'command', reason: 'no such active notification' });
  assert.equal(
    ackControlState(row, state).message,
    'Not acknowledged — the charger no longer lists this advisory.',
  );
  // The row itself is untouched: still recorded, still offering the control.
  assert.equal(row.presentation, 'recorded');
  assert.equal(row.canAcknowledge, true);
  tracker.reset();
});

test('a rejected write and a lapsed wait both fail without flipping the row', async () => {
  const rejected = trackerHarness({ write: () => Promise.reject(new Error('offline')) });
  const row = recordedRow();
  rejected.tracker.start(row);
  await flush();
  assert.deepEqual(rejected.tracker.state(row.id).failure, { kind: 'send' });
  assert.equal(row.presentation, 'recorded');
  rejected.tracker.reset();

  const timed = trackerHarness();
  timed.tracker.start(row);
  assert.equal(timed.timers[0].ms, ACK_CONFIRM_MS, 'the wait is the card’s own bound');
  timed.timers[0].fn();
  assert.deepEqual(timed.tracker.state(row.id).failure, { kind: 'timeout' });
  assert.equal(timed.timers[0].cancelled, true);
  assert.equal(row.presentation, 'recorded');
  timed.tracker.reset();
});

test('an acknowledgement the snapshot never shows is reported honestly', async () => {
  // The charger accepted it (the command is `acked`) but the health document has
  // not caught up: the wait lapses and says exactly that, rather than claiming
  // the charger refused it.
  const { tracker, timers } = trackerHarness({ write: () => Promise.resolve({ id: 'cmd-2' }) });
  const row = recordedRow();
  tracker.start(row);
  await flush();
  tracker.command([{ id: 'cmd-2', status: 'acked' }]);
  assert.equal(tracker.state(row.id).pending, true, 'the snapshot is still what flips the row');

  timers[0].fn();
  const state = tracker.state(row.id);
  assert.deepEqual(state.failure, { kind: 'late' });
  assert.match(
    ackControlState(row, state).message,
    /The charger acknowledged it; this screen hasn’t caught up yet\./,
  );
  tracker.reset();
});

test('a stale completion cannot repaint a newer attempt', async () => {
  // Attempt 1's write, held open so it can land after attempt 1 has timed out.
  const pendingWrites = [];
  const { tracker, timers } = trackerHarness({
    write: () =>
      new Promise((resolve) => {
        pendingWrites.push(resolve);
      }),
  });
  const row = recordedRow();

  tracker.start(row);
  timers[0].fn();
  assert.deepEqual(tracker.state(row.id).failure, { kind: 'timeout' });

  // A second click after the failure is a fresh attempt.
  assert.equal(tracker.start(row), true);
  assert.equal(tracker.state(row.id).pending, true);
  assert.equal(tracker.state(row.id).failure, null);

  // Attempt 1's write finally lands: it must not settle attempt 2, and its
  // document id must not become attempt 2's.
  pendingWrites[0]({ id: 'stale-cmd' });
  await flush();
  assert.equal(tracker.state(row.id).pending, true);
  assert.equal(tracker.state(row.id).failure, null);
  tracker.command([{ id: 'stale-cmd', status: 'failed', error: 'no such active notification' }]);
  assert.equal(tracker.state(row.id).pending, true, 'the stale command does not settle it');

  // Attempt 2's own document does.
  pendingWrites[1]({ id: 'fresh-cmd' });
  await flush();
  tracker.command([{ id: 'fresh-cmd', status: 'failed', error: 'invalid notification id' }]);
  assert.equal(tracker.state(row.id).pending, false);
  assert.deepEqual(tracker.state(row.id).failure, {
    kind: 'command',
    reason: 'invalid notification id',
  });
  tracker.reset();
});

test('reset cancels a wait and forgets the attempt', () => {
  const { tracker, timers } = trackerHarness();
  const row = recordedRow();
  tracker.start(row);
  tracker.reset();
  assert.equal(timers[0].cancelled, true);
  assert.equal(tracker.state(row.id).pending, false);
  // A fresh attempt after a reset is accepted again.
  assert.equal(tracker.start(row), true);
  tracker.reset();
});

// ---------- dismissal (#205) ----------
//
// A dismissal record hides a row while the severity and the present fact it
// names are the ones the snapshot reports; it is retired when a usable report
// lists the id at another severity or with the other present state, or a
// report that leaves no gate that may still close stops listing it — never on
// an unknown state, nor on the silence of such a gate. The records themselves
// are health-dismissals.js's business (test/web/health-dismissals.test.js);
// what is pinned here is what the one pass that builds the card does with
// them.

const T0 = 1794876000000;
// A record as the store keeps one (#205): the severity it hid, and whether the
// charger reported the advisory as present at the time — the two a row must
// still match to stay hidden.
const record = (severity, reportedPresent) => ({ severity, dismissedAt: T0, reportedPresent });
// One row of each presentation: an active critical, the recorded critical
// from above, and an acknowledged warning.
const ACTIVE = {
  id: 'fault.stuck_relay',
  severity: 'critical',
  acked: false,
  first_seen: seconds(at(2026, 11, 12)),
  classification: 'active',
  corroborated: true,
};
const ACKED = {
  id: 'thermal.high_temp',
  severity: 'warning',
  acked: true,
  first_seen: seconds(at(2026, 11, 2)),
  classification: 'acknowledged',
  corroborated: false,
};
const threeRows = () => report({ advisories: [ACTIVE, RECORDED, ACKED] });
// The standing record tripped again: the same id at the same severity, now
// Active from live controller state.
const TRIPPED = { ...RECORDED, classification: 'active', corroborated: true };
const ids = (state) => state.advisories.map((row) => row.id);

test('a record hides its row while the severity is unchanged, whatever its presentation', () => {
  assert.deepEqual(ids(visit(threeRows())), [
    'fault.stuck_relay',
    'fault.no_ground',
    'thermal.high_temp',
  ]);
  // No records at all: the input is optional and the answer is an empty map.
  assert.deepEqual(visit(threeRows()).dismissals, {});

  // Active, recorded and acknowledged alike.
  const active = visit(threeRows(), {
    dismissals: { 'fault.stuck_relay': record('critical', true) },
  });
  assert.deepEqual(ids(active), ['fault.no_ground', 'thermal.high_temp']);

  const recorded = visit(threeRows(), {
    dismissals: { 'fault.no_ground': record('critical', false) },
  });
  assert.deepEqual(ids(recorded), ['fault.stuck_relay', 'thermal.high_temp']);

  const acked = visit(threeRows(), {
    dismissals: { 'thermal.high_temp': record('warning', false) },
  });
  assert.deepEqual(ids(acked), ['fault.stuck_relay', 'fault.no_ground']);

  // Several at once, and the survivors keep their order.
  const both = visit(threeRows(), {
    dismissals: {
      'fault.no_ground': record('critical', false),
      'thermal.high_temp': record('warning', false),
    },
  });
  assert.deepEqual(ids(both), ['fault.stuck_relay']);

  // A record for an advisory this snapshot does not list hides nothing.
  const elsewhere = visit(threeRows(), {
    dismissals: { 'wear.relay_life': record('info', false) },
  });
  assert.equal(elsewhere.advisories.length, 3);
});

test('a record that does not name the row’s severity hides nothing', () => {
  // The row is shown again — and dismissible again — the moment the firmware
  // rates the condition differently: that is the resurface rule.
  const worsened = visit(threeRows(), {
    dismissals: { 'fault.no_ground': record('warning', false) },
  });
  assert.deepEqual(ids(worsened), ['fault.stuck_relay', 'fault.no_ground', 'thermal.high_temp']);
  assert.equal(worsened.advisories[1].canAcknowledge, true);
  assert.equal(dismissControlState(worsened.advisories[1]).show, true);
  assert.equal(worsened.title, '3 advisories');

  // A record with no severity, one with no present fact, or not a record at
  // all, is not a match either: a record in any other shape shows the row.
  for (const shape of [{ dismissedAt: T0 }, { severity: 'critical', dismissedAt: T0 }]) {
    const shapeless = visit(threeRows(), { dismissals: { 'fault.no_ground': shape } });
    assert.equal(shapeless.advisories.length, 3, JSON.stringify(shape));
    assert.deepEqual(shapeless.dismissals, {}, 'and it is retired with the row shown');
  }
});

test('a record is retired by a severity change, not kept for a return to it', () => {
  // The keying is id, the severity and the present fact, so the record says
  // "this advisory, at this rating, is dealt with" — and it lasts only while
  // it hides a row. The moment the snapshot lists the id at another rating the
  // advisory has changed: it is shown, and its record goes with the report
  // that shows it. So a condition that changes and then returns to the
  // dismissed rating is shown too, until the owner dismisses it again. Pinned
  // so that it is a decision, not an accident.
  const records = { 'fault.no_ground': record('critical', false) };
  // The same ring, with the firmware now rating that advisory `warning`.
  const changed = visit(
    report({ advisories: [ACTIVE, { ...RECORDED, severity: 'warning' }, ACKED] }),
    { dismissals: records },
  );
  assert.deepEqual(
    ids(changed),
    ['fault.stuck_relay', 'fault.no_ground', 'thermal.high_temp'],
    'the changed advisory is listed again',
  );
  assert.deepEqual(changed.dismissals, {}, 'and its record is retired on that report');
  // The input is never mutated: the screen keeps owning the map it passed.
  assert.deepEqual(records, { 'fault.no_ground': record('critical', false) });

  // Back at the dismissed severity without having left the ring: nothing is
  // left to hide it with, and it offers Dismiss again.
  const back = visit(threeRows(), { dismissals: changed.dismissals });
  assert.deepEqual(ids(back), ['fault.stuck_relay', 'fault.no_ground', 'thermal.high_temp']);
  assert.equal(back.title, '3 advisories');
  assert.equal(dismissControlState(back.advisories[1]).show, true);
});

// The third part of the key: whether the charger reported the condition as
// present when the row was dismissed (`reportedPresent`, the fact behind the
// Active chip). For a counter-derived fault it is the part that changes when
// the fault trips again — the id stays in the ring and the severity is the
// rule's fixed rating — so each way round the row returns and its record is
// retired, exactly as for a severity change.

test('a dismissed record returns when the charger starts reporting it as present', () => {
  // Dismissed as it stands on this charger: a counter the controller state no
  // longer backs.
  const records = { 'fault.no_ground': record('critical', false) };
  const standing = visit(report({ advisories: [RECORDED] }), { dismissals: records });
  assert.deepEqual(ids(standing), []);
  assert.deepEqual(standing.dismissals, records);

  // Tripped again. The row is back, as the live condition it now is…
  const live = visit(report({ advisories: [TRIPPED] }), { dismissals: standing.dismissals });
  assert.deepEqual(ids(live), ['fault.no_ground']);
  assert.equal(live.advisories[0].presentation, 'active');
  assert.equal(live.advisories[0].reportedPresent, true);
  assert.equal(live.advisories[0].severity, 'critical', 'the rating never moved');
  assert.equal(live.title, '1 active advisory');
  assert.equal(live.tone, 'err');

  // …and its record went with the very report that shows it: nothing hides it
  // again until the owner dismisses it once more.
  assert.deepEqual(live.dismissals, {});
  assert.equal(dismissControlState(live.advisories[0]).show, true);
  assert.equal(
    visit(report({ advisories: [TRIPPED] }), { dismissals: live.dismissals }).advisories.length,
    1,
    'still shown on the next report',
  );
  // Dismissed again, it is hidden on the fact it now carries.
  const again = visit(report({ advisories: [TRIPPED] }), {
    dismissals: { 'fault.no_ground': record('critical', true) },
  });
  assert.deepEqual(ids(again), []);
  // The input is never mutated.
  assert.deepEqual(records, { 'fault.no_ground': record('critical', false) });
});

test('a dismissed live condition returns when the charger stops reporting it as present', () => {
  // Dismissed while Active, and then the fault clears: the same id at the same
  // severity, a record again.
  const live = visit(report({ advisories: [TRIPPED] }), {
    dismissals: { 'fault.no_ground': record('critical', true) },
  });
  assert.deepEqual(ids(live), []);

  const cleared = visit(report({ advisories: [RECORDED] }), { dismissals: live.dismissals });
  assert.deepEqual(ids(cleared), ['fault.no_ground'], 'not the condition that was dismissed');
  assert.equal(cleared.advisories[0].presentation, 'recorded');
  assert.equal(cleared.advisories[0].reportedPresent, false);
  assert.equal(cleared.title, '1 recorded advisory');
  assert.deepEqual(cleared.dismissals, {}, 'and its record is retired');
});

test('acknowledging a row, or taking that back, leaves its dismissal alone', () => {
  // Acknowledgement is the owner's own action, not something the charger
  // reports, so it is no part of the key: the present fact is read before it
  // is considered — the bridge still reports `corroborated` for an entry it
  // has muted. A dismissed row stays hidden while it is acknowledged, by
  // whatever says so…
  const standing = { 'fault.no_ground': record('critical', false) };
  const live = { 'fault.stuck_relay': record('critical', true) };
  for (const [why, doc, records] of [
    ['the gateway’s flag', report({ advisories: [{ ...RECORDED, acked: true }] }), standing],
    [
      'the bridge’s record of an app acknowledgement',
      report({ advisories: [RECORDED], acks: { 'fault.no_ground': 1 } }),
      standing,
    ],
    [
      'the classification',
      report({ advisories: [{ ...RECORDED, classification: 'acknowledged' }] }),
      standing,
    ],
    [
      'the gateway’s flag, on a live condition',
      report({ advisories: [{ ...ACTIVE, acked: true }] }),
      live,
    ],
    [
      'the classification, on a live condition',
      report({ advisories: [{ ...ACTIVE, acked: true, classification: 'acknowledged' }] }),
      live,
    ],
  ]) {
    // Each fixture really is acknowledged, before any dismissal is applied.
    assert.equal(
      visit(doc).advisories[0].presentation,
      'acknowledged',
      `${why}: the fixture reads as it claims`,
    );
    const state = visit(doc, { dismissals: records });
    assert.deepEqual(ids(state), [], `${why}: the dismissed row stays hidden`);
    assert.deepEqual(state.dismissals, records, `${why}: and its record stands`);
    // …and is disclosed all the same, reading as the report reads it: a hidden
    // row is the report's own row, so its presentation chip is the current
    // one. What the dismissal holds is the severity — the key's own fact.
    assert.equal(state.hidden.length, 1, `${why}: and the disclosure has the row`);
    assert.equal(
      state.hidden[0].presentation,
      visit(doc).advisories[0].presentation,
      `${why}: with the presentation the report gives it, Acknowledged`,
    );
    assert.equal(
      state.hidden[0].presentation,
      'acknowledged',
      `${why}: the chip reads Acknowledged`,
    );
    assert.equal(
      state.hidden[0].severity,
      records[state.hidden[0].id].severity,
      `${why}: at the severity it was dismissed at`,
    );
  }

  // …and after the acknowledgement is undone, on both kinds of row — reading
  // as the report reads it again, which is the same thing seen from the other
  // side: nothing of the presentation was stored with the dismissal.
  for (const [entry, records] of [
    [RECORDED, standing],
    [ACTIVE, live],
  ]) {
    const state = visit(report({ advisories: [entry] }), { dismissals: records });
    assert.deepEqual(ids(state), [], entry.id);
    assert.deepEqual(state.dismissals, records, entry.id);
    assert.equal(
      state.hidden[0].presentation,
      visit(report({ advisories: [entry] })).advisories[0].presentation,
      entry.id,
    );
  }
  // The input is never mutated.
  assert.deepEqual(standing, { 'fault.no_ground': record('critical', false) });
});

test('whether the charger reports a condition present is read the way its presentation is', () => {
  // The fact behind the chip, from the same facts in the same order: the
  // bridge's classification first, the corroboration fact only when it is
  // missing. For a row nothing has acknowledged, it and Active are one
  // statement.
  for (const [entry, present] of [
    [ACTIVE, true],
    [RECORDED, false],
    [{ ...RECORDED, corroborated: true }, false],
    [{ ...ACTIVE, corroborated: false }, true],
    [{ id: 'fault.no_ground', severity: 'critical', acked: false, corroborated: true }, true],
    [{ id: 'fault.no_ground', severity: 'critical', acked: false }, false],
  ]) {
    const row = visit(report({ advisories: [entry] })).advisories[0];
    assert.equal(row.reportedPresent, present, JSON.stringify(entry));
    assert.equal(row.presentation, present ? 'active' : 'recorded');
  }
});

test('absence retires the record, and the projection answers the pruned map', () => {
  // Pruning runs against every id the snapshot lists — including the rows a
  // record hides, so a dismissed row is not "absent" merely because it is
  // hidden.
  const records = {
    'fault.stuck_relay': record('critical', true),
    'fault.no_ground': record('critical', false),
    'thermal.high_temp': record('warning', false),
    'wear.relay_life': record('info', false),
  };
  const allHidden = visit(threeRows(), { dismissals: records });
  assert.deepEqual(allHidden.advisories, []);
  assert.deepEqual(allHidden.dismissals, {
    'fault.stuck_relay': record('critical', true),
    'fault.no_ground': record('critical', false),
    'thermal.high_temp': record('warning', false),
  });
  // The input is never mutated: the screen keeps owning the map it passed.
  assert.deepEqual(Object.keys(records), [
    'fault.stuck_relay',
    'fault.no_ground',
    'thermal.high_temp',
    'wear.relay_life',
  ]);

  // One leaves the ring: its record goes with it, so a later re-listing shows.
  const gone = visit(report({ advisories: [RECORDED, ACKED] }), {
    dismissals: allHidden.dismissals,
  });
  assert.deepEqual(Object.keys(gone.dismissals), ['fault.no_ground', 'thermal.high_temp']);
  const relisted = visit(threeRows(), { dismissals: gone.dismissals });
  assert.deepEqual(ids(relisted), ['fault.stuck_relay']);

  // A quiet, complete report retires everything: nothing is listed.
  const quiet = visit(report(), { dismissals: gone.dismissals });
  assert.deepEqual(quiet.dismissals, {});
  assert.equal(quiet.state, 'none');
});

test('a new advisory id is shown whatever was dismissed before', () => {
  const records = {
    'fault.stuck_relay': record('critical', true),
    'fault.no_ground': record('critical', false),
    'thermal.high_temp': record('warning', false),
  };
  const state = visit(
    report({
      advisories: [
        ACTIVE,
        RECORDED,
        ACKED,
        { ...ACTIVE, id: 'safety.vent_check', severity: 'warning' },
      ],
    }),
    {
      dismissals: records,
    },
  );
  assert.deepEqual(ids(state), ['safety.vent_check']);
  assert.equal(state.title, '1 active advisory');
  assert.equal(dismissControlState(state.advisories[0]).ariaLabel, 'Dismiss Vent check');
});

test('a dismissed row leaves the counts, the summary, the tone and the state', () => {
  const whole = visit(threeRows());
  assert.equal(whole.title, '3 advisories');
  assert.equal(whole.detail, '1 active, 1 recorded, 1 acknowledged.');
  assert.equal(whole.tone, 'err');

  // The live critical gone: nothing live is left, so the marker is muted and
  // the summary counts two.
  const active = visit(threeRows(), {
    dismissals: { 'fault.stuck_relay': record('critical', true) },
  });
  assert.deepEqual(active.counts, { active: 0, recorded: 1, acknowledged: 1 });
  assert.equal(active.title, '2 advisories');
  assert.equal(active.detail, '1 recorded, 1 acknowledged.');
  assert.equal(active.tone, 'muted');

  const one = visit(threeRows(), {
    dismissals: {
      'fault.stuck_relay': record('critical', true),
      'fault.no_ground': record('critical', false),
    },
  });
  assert.deepEqual(one.counts, { active: 0, recorded: 0, acknowledged: 1 });
  assert.equal(one.title, '1 acknowledged advisory');
  assert.equal(one.state, 'advisories');

  // All dismissed: state, tone, counts and caveat are exactly an empty
  // list's — so the report is as quiet as one — but it is not empty, and it
  // no longer reads as "the charger lists none" (#227): the title counts what
  // is hidden and the detail says how it comes back. The copy in full is
  // pinned by state in the disclosure block below.
  const all = visit(threeRows(), {
    dismissals: {
      'fault.stuck_relay': record('critical', true),
      'fault.no_ground': record('critical', false),
      'thermal.high_temp': record('warning', false),
    },
  });
  assert.equal(all.state, 'none');
  assert.equal(all.title, '3 dismissed advisories');
  assert.equal(all.detail, DISMISSED_DETAIL);
  assert.equal(all.tone, 'muted');
  assert.equal(all.caveat, '');
  assert.deepEqual(all.counts, { active: 0, recorded: 0, acknowledged: 0 });
  assert.equal(all.incomplete, false);
  assert.doesNotMatch(copyOf(all), NO_FAULT_WORDING);

  // Under an open gate the same all-dismissed list is incomplete health, as
  // an empty list is — silence under an open gate is never "no advisories".
  // The headline stands as it was; only the count line is added.
  const gate = { settings_known: true, relay_health_known: false };
  const gated = visit(report({ gates: gate, advisories: [ACTIVE, RECORDED, ACKED] }), {
    dismissals: {
      'fault.stuck_relay': record('critical', true),
      'fault.no_ground': record('critical', false),
      'thermal.high_temp': record('warning', false),
    },
  });
  assert.equal(gated.state, 'incomplete');
  assert.equal(gated.incomplete, true);
  assert.equal(gated.title, 'Health incomplete');
  assert.equal(
    gated.detail,
    'Relay health isn’t reported, so some advisory checks may be missing.',
  );
  assert.equal(gated.caveat, '', 'the headline sentence is not repeated as a caveat');
  assert.equal(gated.tone, 'warn');
  assert.equal(gated.disclosure.line, '3 advisories dismissed.');
  // With one row left the list is the headline and the gate rides the caveat.
  // The records are the shape a gateway restart leaves: two still hiding rows
  // the report lists, and one for an advisory the open relay gate keeps the
  // gateway silent about (`wear.*`). Retention is answered in this branch too
  // — the one a restart document with listed fault rows lands in — not only in
  // the `incomplete` one above.
  const partialRecords = {
    'fault.stuck_relay': record('critical', true),
    'fault.no_ground': record('critical', false),
    'wear.relay_life': record('info', false),
  };
  const partial = visit(report({ gates: gate, advisories: [ACTIVE, RECORDED, ACKED] }), {
    dismissals: partialRecords,
  });
  assert.equal(partial.state, 'advisories');
  assert.equal(partial.incomplete, true);
  assert.equal(partial.title, '1 acknowledged advisory');
  assert.equal(
    partial.caveat,
    'Relay health isn’t reported, so some advisory checks may be missing.',
  );
  assert.deepEqual(
    partial.dismissals,
    partialRecords,
    'listed rows beside an open gate: the hidden records and the silent one both stand',
  );
});

test('an unknown state retires nothing: dismissals is null on every unknown path', () => {
  // A bridge outage, a failed listener, a stale or unreadable report — none of
  // them is evidence that an advisory is *gone*. Returning a map here would
  // prune every record the owner holds and resurrect each advisory once the
  // report came back; `null` tells the screen to leave the records alone.
  const records = { 'fault.no_ground': record('critical', false) };
  const stale = report({ checked_at: seconds(NOW - HEALTH_STALE_AFTER_MS - 1000) });
  const undated = report({ checked_at: undefined });
  for (const [why, state] of [
    ['absent', visit(null, { dismissals: records })],
    [
      'listener error',
      visit(report({ advisories: [RECORDED] }), { error: true, dismissals: records }),
    ],
    [
      'unsupported',
      visit(report({ source: 'unsupported', reachable: false }), { dismissals: records }),
    ],
    ['unreachable', visit(report({ reachable: false }), { dismissals: records })],
    ['unreadable', visit(report({ reachable: undefined }), { dismissals: records })],
    ['stale', visit(stale, { dismissals: records })],
    ['undated', visit(undated, { dismissals: records })],
  ]) {
    assert.equal(state.state, 'unknown', why);
    assert.equal(state.dismissals, null, `${why} must not retire a record`);
    assert.deepEqual(state.advisories, []);
    // The same report cannot vouch for a hidden row either, so it discloses
    // none (#227): no row, no count. The records stand, and with them the
    // hide — the row is disclosed again by the first report that lists it.
    assert.deepEqual(state.hidden, [], `${why} discloses nothing`);
    assert.equal(state.disclosure.line, '');
  }
  assert.deepEqual(
    visit(report({ advisories: [RECORDED] }), { dismissals: records }).hidden.map((row) => row.id),
    ['fault.no_ground'],
    'the first usable report lists the row as hidden again',
  );
  // The input is left exactly as it was.
  assert.deepEqual(records, { 'fault.no_ground': record('critical', false) });
});

// ---------- the disclosure (#227) ----------
//
// A dismissal is the owner's own act, so the card never hides a row
// silently: the projection keeps the rows a record hides, each as the report
// lists it, and says how many there are. What a record hides and when one is
// retired is settled above, and none of that moves; pinned here is that the
// hidden rows survive the filter, that the copy is right by state, and that
// an unknown report adds nothing.

test('a hidden row comes back as the report lists it, with the date it was dismissed', () => {
  // Three records, dismissed at three times: at the fixture's stamp, a
  // minute ago, and by a record with no stamp at all. The note is the stamp's
  // own date — built with the formatter the projection reads, never typed, so
  // the expectation holds in any locale and on any clock.
  const records = {
    'fault.stuck_relay': record('critical', true),
    'fault.no_ground': { severity: 'critical', dismissedAt: NOW - 60_000, reportedPresent: false },
    'thermal.high_temp': record('warning', false),
  };
  const state = visit(threeRows(), { dismissals: records });
  assert.deepEqual(ids(state), [], 'every row hidden');

  // The same rows, in the list's order, with every fact the snapshot reports:
  // a hidden row is the listed row plus what the dismissal adds. The control
  // facts are set to undefined rather than dropped, so both sides compare one
  // shape.
  const facts = (row) => ({
    ...row,
    canAcknowledge: undefined,
    dismissible: undefined,
    restorable: undefined,
    dismissedAt: undefined,
    dismissedLabel: undefined,
  });
  assert.deepEqual(
    state.hidden.map(facts),
    visit(threeRows()).advisories.map(facts),
    'the report’s own row, in the order it had',
  );
  assert.deepEqual(
    state.hidden.map((row) => [row.restorable, row.dismissible, row.canAcknowledge]),
    [
      [true, false, false],
      [true, false, false],
      [true, false, false],
    ],
    'a dismissed row offers Restore, and neither Dismiss nor Acknowledge',
  );
  assert.deepEqual(
    state.hidden.map((row) => [row.dismissedAt, row.dismissedLabel]),
    [
      [T0, `Dismissed ${dateLabel(T0 / 1000, NOW)}`],
      [NOW - 60_000, `Dismissed ${dateLabel((NOW - 60_000) / 1000, NOW)}`],
      [T0, `Dismissed ${dateLabel(T0 / 1000, NOW)}`],
    ],
    'the record’s stamp, in milliseconds, and its date on the meta line',
  );

  // The date is read against the clock the projection is handed: the same
  // record a year on carries its year, the way every date on this card does.
  const yearOn = NOW + 365 * 24 * 60 * 60 * 1000;
  const later = visit(report({ ...threeRows(), checked_at: seconds(yearOn) - 900 }), {
    nowMs: yearOn,
    dismissals: records,
  });
  assert.equal(later.state, 'none', 'the fixture is a fresh report a year on');
  assert.equal(later.hidden[0].dismissedLabel, `Dismissed ${dateLabel(T0 / 1000, yearOn)}`);
  assert.notEqual(
    later.hidden[0].dismissedLabel,
    state.hidden[0].dismissedLabel,
    'a date from another year says so',
  );

  // The controls, for a hidden row and for a listed one.
  for (const row of state.hidden) {
    assert.deepEqual(restoreControlState(row), {
      show: true,
      label: 'Restore',
      ariaLabel: `Restore ${row.name}`,
    });
    assert.deepEqual(dismissControlState(row), { show: false, label: '', ariaLabel: '' });
    assert.equal(ackControlState(row).show, false);
  }
  for (const row of visit(threeRows()).advisories) {
    assert.deepEqual(restoreControlState(row), { show: false, label: '', ariaLabel: '' });
    assert.equal(row.restorable, undefined, 'a listed row carries no restore fact');
    assert.equal(row.dismissedLabel, undefined, 'and no dismissed note');
    assert.equal(dismissControlState(row).show, true, 'Dismiss is still on every listed row');
  }
  assert.deepEqual(restoreControlState(null), { show: false, label: '', ariaLabel: '' });
});

test('a record with no usable stamp hides its row as ever, and its note carries no date', () => {
  // The key is the severity and the presence (`isDismissed`), never the
  // stamp, so nothing here tightens the rule: a record in that shape — one the
  // store would not keep, but one the projection can be handed — hides its
  // row exactly as before. It just cannot say when.
  for (const dismissedAt of [undefined, null, 0, -1, Number.NaN, 'yesterday']) {
    const state = visit(report({ advisories: [RECORDED] }), {
      dismissals: {
        'fault.no_ground': { severity: 'critical', dismissedAt, reportedPresent: false },
      },
    });
    assert.deepEqual(ids(state), [], String(dismissedAt));
    assert.equal(state.title, '1 dismissed advisory');
    assert.equal(state.hidden.length, 1);
    assert.equal(state.hidden[0].dismissedAt, null);
    assert.equal(state.hidden[0].dismissedLabel, 'Dismissed');
    assert.equal(
      restoreControlState(state.hidden[0]).show,
      true,
      'and it is restorable all the same',
    );
  }
});

test('the disclosure counts rows, not records', () => {
  // Three records, one row: the other two name advisories this report does
  // not list, so they hide nothing and are disclosed as nothing. On a
  // complete report they are retired, exactly as the rule has it — the
  // disclosure adds no record-keeping of its own.
  const records = {
    'fault.no_ground': record('critical', false),
    'wear.relay_life': record('info', false),
    'safety.vent_check': record('warning', false),
  };
  const state = visit(report({ advisories: [RECORDED] }), { dismissals: records });
  assert.deepEqual(
    state.hidden.map((row) => row.id),
    ['fault.no_ground'],
  );
  assert.equal(state.disclosure.line, '1 advisory dismissed.');
  assert.deepEqual(
    Object.keys(state.dismissals),
    ['fault.no_ground'],
    'only the record still hiding a row stands, as ever on a complete report',
  );
  assert.doesNotMatch(`${state.title} ${state.detail} ${state.disclosure.line}`, /listed none/);

  // The count is the hidden rows', and the line is plural exactly when they
  // are more than one — while a row is still listed, the summary counts that
  // row and the line counts the other two.
  const both = visit(threeRows(), {
    dismissals: { ...records, 'thermal.high_temp': record('warning', false) },
  });
  assert.deepEqual(
    both.hidden.map((row) => row.id),
    ['fault.no_ground', 'thermal.high_temp'],
  );
  assert.equal(both.disclosure.line, '2 advisories dismissed.');
  assert.equal(both.title, '1 active advisory', 'the summary still counts the listed rows');

  // A record kept through an open gate is the case the rule exists for: the
  // gateway reports none of that gate's checks, so the record is kept and
  // still hides nothing — it is not counted.
  const open = { settings_known: false, relay_health_known: true };
  const gated = visit(report({ gates: open, advisories: [RECORDED] }), { dismissals: records });
  assert.deepEqual(
    gated.hidden.map((row) => row.id),
    ['fault.no_ground'],
  );
  assert.deepEqual(
    Object.keys(gated.dismissals).sort(),
    ['fault.no_ground', 'safety.vent_check', 'wear.relay_life'],
    'the silent record is kept',
  );
  assert.equal(gated.disclosure.line, '1 advisory dismissed.', 'and counts for nothing');

  // A record the report contradicts — the advisory re-rated — is retired and
  // was never a hidden row.
  const rerated = visit(report({ advisories: [{ ...RECORDED, severity: 'warning' }] }), {
    dismissals: { 'fault.no_ground': record('critical', false) },
  });
  assert.deepEqual(rerated.hidden, []);
  assert.equal(rerated.disclosure.line, '');
  assert.deepEqual(rerated.dismissals, {});
});

test('what the card says about hidden rows, by state', () => {
  const records = {
    'fault.stuck_relay': record('critical', true),
    'fault.no_ground': record('critical', false),
    'thermal.high_temp': record('warning', false),
  };
  const one = { 'fault.no_ground': record('critical', false) };
  const line = (state) => state.disclosure.line;

  // Nothing hidden: no line, and the summary is exactly what it was.
  const none = visit(threeRows());
  assert.deepEqual(none.hidden, []);
  assert.equal(line(none), '');
  assert.equal(none.title, '3 advisories');
  assert.equal(none.detail, '1 active, 1 recorded, 1 acknowledged.');
  const quiet = visit(report());
  assert.deepEqual(quiet.hidden, []);
  assert.equal(line(quiet), '');
  assert.equal(quiet.title, 'No advisories');
  assert.equal(quiet.detail, 'The charger’s last health check listed none.');

  // Some rows listed, some hidden: the list is the headline — the summary
  // counts what is listed, exactly as before — and the count line discloses
  // the rest.
  const partial = visit(threeRows(), { dismissals: one });
  assert.equal(partial.state, 'advisories');
  assert.equal(partial.title, '2 advisories');
  assert.equal(partial.detail, '1 active, 1 acknowledged.');
  assert.equal(line(partial), '1 advisory dismissed.');
  assert.equal(partial.caveat, '', 'the disclosure is not a caveat');

  // All rows hidden on a complete report: `state` stays `none` and the tone
  // muted — quiet, so the card leaves Status and the disclosure lives on the
  // Health tab — but the summary no longer reads as "the charger lists none".
  const all = visit(threeRows(), { dismissals: records });
  assert.deepEqual([all.state, all.tone], ['none', 'muted']);
  assert.equal(all.title, '3 dismissed advisories');
  assert.equal(all.detail, DISMISSED_DETAIL);
  assert.equal(line(all), '3 advisories dismissed.');
  assert.equal(healthQuiet(all), true, 'quiet: hidden rows do not pull the card back onto Status');
  assert.doesNotMatch(copyOf(all), /listed none/);
  const single = visit(report({ advisories: [RECORDED] }), { dismissals: one });
  assert.equal(single.title, '1 dismissed advisory');
  assert.equal(single.detail, DISMISSED_DETAIL);
  assert.equal(line(single), '1 advisory dismissed.');

  // Under an open gate the headline is the gate's, and the count line is
  // added beneath it — on an amber gate, news, the card on Status too.
  const amber = visit(
    report({
      gates: { settings_known: false, relay_health_known: true },
      advisories: [ACTIVE, RECORDED, ACKED],
    }),
    { dismissals: records },
  );
  assert.deepEqual(
    [amber.state, amber.tone, amber.title],
    ['incomplete', 'warn', 'Health incomplete'],
  );
  assert.equal(
    amber.detail,
    'Safety checks aren’t reported, so some advisory checks may be missing.',
  );
  assert.equal(line(amber), '3 advisories dismissed.');
  assert.equal(healthQuiet(amber), false);

  // …and on this controller's firmware caveat, the gate that never closes:
  // muted, so quiet, with the same headline and the same count line.
  const caveat = visit(
    report({
      gates: { settings_known: true, relay_health_known: false, relay_health_supported: false },
      advisories: [ACTIVE, RECORDED, ACKED],
    }),
    { dismissals: records },
  );
  assert.deepEqual(
    [caveat.state, caveat.tone, caveat.title],
    ['incomplete', 'muted', 'Health incomplete'],
  );
  assert.equal(caveat.detail, 'Relay health isn’t reported by this firmware.');
  assert.equal(line(caveat), '3 advisories dismissed.');
  assert.equal(healthQuiet(caveat), true);

  // Unknown: nothing added — no row, no line — on every unknown path, and the
  // records untouched (pinned path by path above).
  for (const state of [
    visit(null),
    healthState({ error: true, nowMs: NOW }),
    visit(report({ reachable: false })),
  ]) {
    assert.deepEqual(state.hidden, []);
    assert.equal(line(state), '');
  }

  // The toggle's two labels are the projection's, whichever a card shows.
  for (const state of [none, all, visit(null)]) {
    assert.deepEqual(
      [state.disclosure.show, state.disclosure.hide],
      ['Show dismissed', 'Hide dismissed'],
    );
  }
});

test('a gate that may still close keeps the records it is silent about', () => {
  // The gateway reports none of a gate's rules until the gate answers, and a
  // gateway restart leaves it unanswered — so a report under an open gate
  // leaves out advisories that have not changed. That silence is no more a
  // clearing than an outage is: a record for an id the report leaves out is
  // kept, and the row is still hidden once the gate closes and lists it.
  const GROUND = {
    id: 'safety.ground_check',
    severity: 'warning',
    acked: false,
    first_seen: seconds(at(2026, 11, 3)),
    classification: 'active',
    corroborated: true,
  };
  const closed = report({ advisories: [GROUND] });
  const records = { 'safety.ground_check': record('warning', true) };
  const under = (gates, listed = []) =>
    visit(report({ gates, advisories: listed }), { dismissals: records });

  // Each gate the bridge reports as waiting on its own, both together, and a
  // document that cannot say which rules it evaluated.
  for (const [why, gates] of [
    ['settings', { settings_known: false, relay_health_known: true }],
    ['relay', { settings_known: true, relay_health_known: false }],
    ['both', { settings_known: false, relay_health_known: false }],
    ['absent', undefined],
  ]) {
    const silent = under(gates);
    assert.equal(silent.state, 'incomplete', why);
    assert.equal(silent.tone, 'warn', why);
    assert.deepEqual(silent.advisories, [], why);
    assert.deepEqual(silent.dismissals, records, `${why}: silence retires nothing`);
    // The gate closes and the ring lists the advisory again, unchanged: its
    // record is still there to hide it.
    const again = visit(closed, { dismissals: silent.dismissals });
    assert.deepEqual(ids(again), [], `${why}: the row stays hidden`);
    assert.deepEqual(again.dismissals, records, why);
  }

  // What the report does list is evidence whatever the gates say. The advisory
  // re-rated under the gate is shown and its record retired — so it is still
  // shown when the gate closes on it back at the dismissed severity.
  const GATE = { settings_known: false, relay_health_known: true };
  const rerated = under(GATE, [{ ...GROUND, severity: 'critical' }]);
  assert.deepEqual(ids(rerated), ['safety.ground_check']);
  assert.equal(rerated.state, 'advisories');
  assert.deepEqual(rerated.dismissals, {}, 'a listed change retires its record under a gate');
  assert.equal(
    visit(closed, { dismissals: rerated.dismissals }).advisories.length,
    1,
    'and the return to the dismissed severity is shown',
  );
  // The other present state is evidence the same way: a dismissed live check
  // the report now lists as a record.
  const rested = under(GATE, [{ ...GROUND, classification: 'historical', corroborated: false }]);
  assert.deepEqual(ids(rested), ['safety.ground_check']);
  assert.deepEqual(
    rested.dismissals,
    {},
    'a listed change of presence retires its record under a gate',
  );

  // A dismissed row the report still lists stays hidden, record and all.
  const hidden = under(GATE, [GROUND]);
  assert.deepEqual(ids(hidden), []);
  assert.equal(hidden.state, 'incomplete');
  assert.deepEqual(hidden.dismissals, records);

  // A relay gate this firmware never closes is no silence: nothing will ever
  // list its rules, so a report prunes on it exactly as on a complete one.
  const unsupported = visit(
    report({
      gates: { settings_known: true, relay_health_known: false, relay_health_supported: false },
    }),
    {
      dismissals: {
        'safety.ground_check': record('warning', true),
        'wear.relay_life': record('info', false),
      },
    },
  );
  assert.equal(unsupported.state, 'incomplete');
  assert.equal(unsupported.tone, 'muted');
  assert.deepEqual(unsupported.dismissals, {}, 'an unsupported gate prunes on absence');

  // The input is never mutated.
  assert.deepEqual(records, { 'safety.ground_check': record('warning', true) });
});

test('Dismiss is offered on every row and gated by nothing; Acknowledge stays gated', () => {
  const row = visit(threeRows()).advisories[0];
  assert.deepEqual(dismissControlState(row), {
    show: true,
    label: 'Dismiss',
    ariaLabel: 'Dismiss Stuck relay',
  });
  // The same shape when there is nothing to paint.
  assert.deepEqual(dismissControlState({ ...row, dismissible: false }), {
    show: false,
    label: '',
    ariaLabel: '',
  });
  assert.deepEqual(dismissControlState(null), { show: false, label: '', ariaLabel: '' });

  // On the current bridge: Acknowledge only on the unacknowledged rows,
  // Dismiss on all three — including the acknowledged one, which has nothing
  // left to mute but can still be hidden.
  const current = visit(threeRows()).advisories;
  assert.deepEqual(
    current.map((entry) => [entry.canAcknowledge, entry.dismissible]),
    [
      [true, true],
      [true, true],
      [false, true],
    ],
  );

  // Deploy skew (#159): an older bridge's document hides every Acknowledge
  // control. Dismiss never reaches the bridge, so nothing there gates it.
  const legacy = threeRows();
  delete legacy.ack_command;
  for (const entry of visit(legacy).advisories) {
    assert.equal(entry.canAcknowledge, false);
    assert.equal(ackControlState(entry).show, false);
    assert.equal(entry.dismissible, true);
    assert.equal(dismissControlState(entry).show, true);
  }
  for (const ack_command of [false, null, 'true']) {
    assert.equal(
      visit(report({ advisories: [RECORDED], ack_command })).advisories[0].canAcknowledge,
      false,
    );
    assert.equal(
      visit(report({ advisories: [RECORDED], ack_command })).advisories[0].dismissible,
      true,
    );
  }

  // An id the bridge would refuse offers no Acknowledge (it could only fail)
  // and still offers Dismiss (it cannot fail that way).
  const refused = visit(report({ advisories: [{ ...RECORDED, id: 'Fault.No_Ground' }] }));
  assert.equal(refused.advisories[0].canAcknowledge, false);
  assert.equal(refused.advisories[0].dismissible, true);
  assert.equal(dismissControlState(refused.advisories[0]).ariaLabel, 'Dismiss No Ground');

  // Unknown health lists no rows, so it offers no control of either kind.
  assert.deepEqual(visit(null).advisories, []);
});

test('a dismissals input that is not a record map hides nothing', () => {
  for (const dismissals of [
    null,
    undefined,
    [],
    'fault.no_ground',
    42,
    { 'fault.no_ground': null },
  ]) {
    const state = visit(threeRows(), { dismissals });
    assert.equal(state.advisories.length, 3, String(dismissals));
    assert.equal(state.state, 'advisories');
  }

  // A record that is only inherited is not a record: the lookup is by own key,
  // so nothing on a prototype can hide a row.
  const inherited = visit(threeRows(), {
    dismissals: Object.create({ 'fault.no_ground': record('critical', false) }),
  });
  assert.equal(inherited.advisories.length, 3);
  // …and the map it answers is a plain object, never that prototype.
  assert.equal(Object.getPrototypeOf(inherited.dismissals), Object.prototype);
  assert.deepEqual(inherited.dismissals, {});
});
