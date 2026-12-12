import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import {
  COMMAND_LIMIT,
  ackNotification,
  RAPI_LIMIT,
  SESSION_LIMIT,
  fetchHistorySnapshot,
  mergeCommandWindows,
  retryStore,
  sessionsQueryOptions,
  stopStore,
} from '../../web/js/store.js';

test('History uses one read-only transaction and queries the Denver day from Honolulu', async () => {
  const zone = process.env.TZ;
  process.env.TZ = 'Pacific/Honolulu';
  const root = 'projects/demo-chelevse/databases/(default)/documents';
  const day = '2026-10-19';
  const start = '2026-10-19T06:00:00.000Z';
  const end = '2026-10-20T06:00:00.000Z';
  const document = (path, fields) => ({ name: `${root}/${path}`, fields });
  const requests = [];
  try {
    const snapshot = await fetchHistorySnapshot({ startId: day, endId: day }, async () => ({
      root,
      call: async (method, body) => {
        requests.push([method, body]);
        if (method === 'batchGet') {
          return [
            { transaction: 'tx' },
            {
              found: document('status/current', {
                local_date: { stringValue: '2026-10-20' },
                charger_online: { booleanValue: true },
                pricing_observed_at: { timestampValue: end },
              }),
            },
          ];
        }
        assert.equal(body.transaction, 'tx');
        if (method === 'rollback') return {};
        const q = body.structuredQuery;
        const filters = q.where.compositeFilter.filters.map(({ fieldFilter }) => fieldFilter);
        if (q.from[0].collectionId === 'history') {
          assert.deepEqual(filters, [
            {
              field: { fieldPath: '__name__' },
              op: 'GREATER_THAN_OR_EQUAL',
              value: { referenceValue: `${root}/history/${day}` },
            },
            {
              field: { fieldPath: '__name__' },
              op: 'LESS_THAN_OR_EQUAL',
              value: { referenceValue: `${root}/history/${day}` },
            },
          ]);
          return [
            {
              document: document(`history/${day}`, {
                kwh: { integerValue: '1' },
                closed_kwh: { doubleValue: 1 },
                closed_at: { timestampValue: end },
                reopened: { booleanValue: false },
                day_start: { timestampValue: start },
                day_end: { timestampValue: end },
                hours: { mapValue: { fields: { 13: { integerValue: '1' } } } },
              }),
            },
          ];
        }
        assert.equal(q.from[0].collectionId, 'sessions');
        assert.deepEqual(q.orderBy, [
          { field: { fieldPath: 'started_at' }, direction: 'DESCENDING' },
        ]);
        assert.deepEqual(filters, [
          {
            field: { fieldPath: 'started_at' },
            op: 'GREATER_THAN_OR_EQUAL',
            value: { timestampValue: '2026-10-12T06:00:00.000Z' },
          },
          { field: { fieldPath: 'started_at' }, op: 'LESS_THAN', value: { timestampValue: end } },
        ]);
        return [
          {
            document: document('sessions/s1', {
              wh: { integerValue: '1000' },
              intervals: {
                arrayValue: {
                  values: [{ mapValue: { fields: { wh: { integerValue: '1000' } } } }],
                },
              },
            }),
          },
          { readTime: end },
        ];
      },
    }));
    assert.deepEqual(
      requests.map(([method]) => method),
      ['batchGet', 'runQuery', 'runQuery', 'rollback'],
    );
    assert.deepEqual(requests[0][1], {
      documents: [`${root}/status/current`],
      newTransaction: { readOnly: {} },
    });
    assert.equal(snapshot.status.local_date, '2026-10-20');
    assert.equal(snapshot.status.pricing_observed_at.toMillis(), Date.parse(end));
    assert.equal(snapshot.days[0].closed_at.toMillis(), Date.parse(end));
    assert.equal(snapshot.days[0].closed_kwh, 1);
    assert.equal(snapshot.days[0].reopened, false);
    assert.deepEqual(snapshot.days[0].hours, { 13: 1 });
    assert.deepEqual(snapshot.sessions, [{ id: 's1', wh: 1000, intervals: [{ wh: 1000 }] }]);
  } finally {
    if (zone === undefined) delete process.env.TZ;
    else process.env.TZ = zone;
  }
});

test('an offline snapshot rejects without reading cache or returning a partial tuple', async () => {
  const error = Object.assign(new Error('offline'), { code: 'unavailable' });
  const methods = [];
  await assert.rejects(
    fetchHistorySnapshot({ startId: '2026-10-19', endId: '2026-10-19' }, async () => ({
      root: 'test',
      call: async (method) => {
        methods.push(method);
        if (method === 'batchGet') return [{ transaction: 'tx' }];
        throw error;
      },
    })),
    error,
  );
  assert.deepEqual(methods, ['batchGet', 'runQuery', 'rollback']);
});

test('sessionsQueryOptions selects the 20 newest sessions', () => {
  assert.deepEqual(sessionsQueryOptions(), {
    field: 'started_at',
    direction: 'desc',
    limit: 20,
  });
  assert.equal(SESSION_LIMIT, 20);
});

test('sessionsQueryOptions carries the paging cursor and month range only when asked', () => {
  // The snapshot object is opaque to the options layer — it is passed through
  // untouched for startAfter to consume.
  const cursor = { id: '1760310600', data: () => ({}) };
  const start = new Date(2026, 9, 1);
  const end = new Date(2026, 10, 1);
  assert.deepEqual(sessionsQueryOptions({ after: cursor, start, end }), {
    field: 'started_at',
    direction: 'desc',
    limit: 20,
    after: cursor,
    start,
    end,
  });

  // A bare cursor keeps the range absent, and a bare range keeps the cursor
  // absent: the shape says exactly what the caller asked for.
  const paged = sessionsQueryOptions({ after: cursor });
  assert.equal(paged.after, cursor);
  assert.equal('start' in paged, false);
  assert.equal('end' in paged, false);
  const ranged = sessionsQueryOptions({ start, end });
  assert.equal(ranged.start, start);
  assert.equal(ranged.end, end);
  assert.equal('after' in ranged, false);
});

test('a pending control survives more than twenty newer RAPI docs', () => {
  // The newest mixed window is full of newer RAPI commands, so it does not
  // contain the pending pause at all.
  const recent = Array.from({ length: COMMAND_LIMIT }, (_, index) => ({
    id: `rapi-${index}`,
    type: 'rapi',
    status: 'acked',
    created_at: 1000 - index,
  }));
  const pendingControl = {
    id: 'pause-1',
    type: 'pause',
    status: 'pending',
    created_at: 1,
  };
  assert.equal(
    recent.some((command) => command.id === pendingControl.id),
    false,
  );

  // The independent pending subscription still supplies it, and it reaches the
  // status renderer's array with pending precedence intact.
  const merged = mergeCommandWindows(recent, [pendingControl]);
  assert.equal(merged.length, COMMAND_LIMIT + 1);
  const found = merged.find((command) => command.type === 'pause' && command.status === 'pending');
  assert.equal(found && found.id, 'pause-1');

  // A pending command already inside the window is not duplicated.
  assert.deepEqual(mergeCommandWindows([pendingControl], [pendingControl]), [pendingControl]);
  assert.deepEqual(mergeCommandWindows(null, null), []);
  assert.equal(COMMAND_LIMIT, 20);
  assert.equal(RAPI_LIMIT, 20);
});

test("the history range read carries each day's kWh total and no pricing payload", () => {
  // fetchHistory needs a live Firestore `db`, so its document projection — the
  // seam #114's schedule-pricing tests bypassed by injecting day docs straight
  // into the pure series helpers — is pinned from source (the sw-shell
  // pattern). #123 made every range period session-priced, so the projection's
  // whole job is the day documents' kWh totals: `hours` on a range point is
  // dead carry (#125), the exact payload a maintainer could re-wire into the
  // double-counted bucket pricing the design removed. Whitespace is flattened
  // first so a reformat cannot loosen the pin.
  const source = readFileSync(new URL('../../web/js/store.js', import.meta.url), 'utf8');
  const start = source.indexOf('export async function fetchHistory(');
  assert.ok(start >= 0, 'store.js declares fetchHistory');
  const end = source.indexOf('\n}\n', start);
  assert.ok(end > start, 'store.js closes fetchHistory');
  const body = source.slice(start, end + 2).replace(/\s+/g, ' ');
  assert.match(body, /docs: snap\.docs\.map\(\(d\) => \{/);
  assert.match(body, /id: d\.id,/);
  assert.match(body, /kwh: data\.kwh,/);
  const projectionStart = body.indexOf('return {');
  assert.ok(projectionStart >= 0, 'fetchHistory returns its projection');
  assert.doesNotMatch(body.slice(projectionStart), /hours/);
});

test("the Day period's single-document read keeps its hours normalization", () => {
  // #120's rule lives on exactly one read now: the Day period's day document,
  // whose `hours` map still prices its hour bars. The map rides along only
  // when the stored value is a non-array object — a day recorded before hourly
  // capture has `kwh` and no map and must stay without one rather than gain an
  // empty fabricated map (24 zero bars), so the pinned source shape is the
  // same sw-shell pattern as the range read's.
  const source = readFileSync(new URL('../../web/js/store.js', import.meta.url), 'utf8');
  const start = source.indexOf('export async function fetchHistoryDay(');
  assert.ok(start >= 0, 'store.js declares fetchHistoryDay');
  const end = source.indexOf('\n}\n', start);
  assert.ok(end > start, 'store.js closes fetchHistoryDay');
  const body = source.slice(start, end + 2).replace(/\s+/g, ' ');
  assert.match(
    body,
    /hours: exists && hours && typeof hours === 'object' && !Array\.isArray\(hours\) \? hours : null,/,
  );
});

// ---------- the in-place retry path (#153) ----------
//
// startStore/retryStore cannot be executed here (onSnapshot needs the SDK's
// live `db`), so the subscription order is pinned from source, the same
// sw-shell pattern as the reads above. What *can* run is the no-op contract:
// retryStore() before any store has started must do nothing at all.

function startStoreBody() {
  const source = readFileSync(new URL('../../web/js/store.js', import.meta.url), 'utf8');
  const start = source.indexOf('export function startStore(');
  assert.ok(start >= 0, 'store.js declares startStore');
  const end = source.indexOf('\n}\n', start);
  assert.ok(end > start, 'store.js closes startStore');
  return source.slice(start, end + 2).replace(/\s+/g, ' ');
}

test('startStore retains the options it is subscribing with, after stopping the old ones', () => {
  // The retry contract (R6/R8): one re-subscribe path, in this order. The
  // argument object is taken as given — a rebuilt literal would quietly drop a
  // callback added later, and a Retry would then re-subscribe half a store.
  // Holding it *after* stopStore() is what keeps a retained object from
  // outliving the listeners it belongs to when teardown and start overlap.
  const body = startStoreBody();
  assert.match(body, /^export function startStore\(options\) \{/);
  assert.match(body, /\} = options; stopStore\(\);/);
  const stopAt = body.indexOf('stopStore();');
  const retainAt = body.indexOf('lastOptions = options;');
  assert.ok(retainAt > stopAt, 'the options are retained only after the stop');
  // Nothing may subscribe before the old handles are stopped: that ordering is
  // the whole reason a repeated Retry cannot stack listeners.
  const firstSnapshotAt = body.indexOf('onSnapshot(');
  assert.ok(firstSnapshotAt > stopAt, 'no listener is created before stopStore()');
  assert.ok(retainAt < firstSnapshotAt, 'the retained object is the one about to subscribe');
});

test('retryStore replays the retained call, and is a plain no-op before the first start', () => {
  const source = readFileSync(new URL('../../web/js/store.js', import.meta.url), 'utf8');
  const start = source.indexOf('export function retryStore(');
  assert.ok(start >= 0, 'store.js declares retryStore');
  const end = source.indexOf('\n}\n', start);
  assert.ok(end > start, 'store.js closes retryStore');
  const body = source.slice(start, end + 2).replace(/\s+/g, ' ');
  // No arguments, no local bookkeeping: it hands the retained object back to
  // the one startStore path, which stops before it subscribes.
  assert.match(body, /if \(!lastOptions\) return false;/);
  assert.match(body, /startStore\(lastOptions\);/);
  assert.match(body, /return true;/);

  // Executed: this file never starts a store, so nothing is retained and the
  // two contract cases below are both real. A failed/no-op retry must not
  // throw — a Retry in the error state is wired straight to this.
  assert.equal(retryStore(), false, 'nothing retained, nothing to replay');
  assert.doesNotThrow(() => stopStore(), 'teardown with nothing retained is safe');
  assert.equal(retryStore(), false, 'stopStore() leaves nothing to replay');
});

test('stopStore drops the retained options with the listener handles', () => {
  // R8: sign-out runs through stopStore(); a retained object that survived it
  // would let a later Retry resurrect subscriptions for a session that ended.
  const source = readFileSync(new URL('../../web/js/store.js', import.meta.url), 'utf8');
  const start = source.indexOf('export function stopStore(');
  assert.ok(start >= 0, 'store.js declares stopStore');
  const end = source.indexOf('\n}\n', start);
  assert.ok(end > start, 'store.js closes stopStore');
  const body = source.slice(start, end + 2).replace(/\s+/g, ' ');
  assert.match(body, /lastOptions = null;/);
});

test('the health document is one subscription through the shared watch path', () => {
  // #158 adds `status/notifications`: a single document, so no query and no
  // index — and one `watch` call, which is also what keeps the denied() gate in
  // one place (it routes a revoked grant to onAccessDenied before any screen
  // sees the error).
  const body = startStoreBody();
  assert.match(
    body,
    /unsubNotifications = watch\( 'status\/notifications', \(data\) => onNotifications && onNotifications\(data\), \(err\) => onNotificationsError && onNotificationsError\(err\), \);/,
    'the health listener mirrors the status/config watch idiom',
  );

  // Sign-out teardown must drop it with the rest: a handle left behind would
  // keep a session's listener alive after stopStore.
  const source = readFileSync(new URL('../../web/js/store.js', import.meta.url), 'utf8');
  const start = source.indexOf('export function stopStore(');
  assert.ok(start >= 0, 'store.js declares stopStore');
  const end = source.indexOf('\n}\n', start);
  assert.ok(end > start, 'store.js closes stopStore');
  const stopBody = source.slice(start, end + 2).replace(/\s+/g, ' ');
  assert.match(
    stopBody,
    /unsubConfig, unsubNotifications, unsubClaims, unsubSchedule/,
    'torn down with its siblings',
  );
  assert.match(
    stopBody,
    /unsubNotifications = unsubClaims = unsubSchedule/,
    'the handle is cleared',
  );
});

test('the shared watch hands its callbacks the pending-write flag beside the cache provenance', () => {
  // The Settings list's Prices card reads `pendingWrites` the way the schedule
  // card does (the schedule listener passes it by hand): a document the server
  // has not acknowledged is not stored yet. The settings listener opts into
  // metadata changes, which is what delivers the acknowledgment that clears
  // the flag — without it a card could wait to save for good.
  const body = startStoreBody();
  assert.match(
    body,
    /onData\(snap && snap\.exists\(\) \? snap\.data\(\) : null, \{ fromCache: Boolean\(snap && snap\.metadata && snap\.metadata\.fromCache\), pendingWrites: Boolean\(snap && snap\.metadata && snap\.metadata\.hasPendingWrites\), \}\)/,
  );
  assert.match(body, /'settings\/current',[\s\S]*?\{ includeMetadataChanges: true \},\s*\);/);
});

test('every listener error path still asks denied() first', () => {
  // R7: `permission-denied` routes to onAccessDenied and offers no Retry. A
  // retry refactor is exactly the kind of change that could reorder this, so
  // the gate is pinned where it is: defined before any subscription, its
  // access-denied branch intact, and every error callback opening with it (the
  // two command windows hand `denied` itself to onSnapshot).
  const body = startStoreBody();
  const deniedAt = body.indexOf('const denied = (err) => {');
  assert.ok(deniedAt >= 0, 'startStore defines denied');
  assert.ok(deniedAt < body.indexOf('onSnapshot('), 'denied is defined before any listener');
  const deniedBody = body.slice(deniedAt, body.indexOf('return false;', deniedAt));
  assert.match(deniedBody, /err\.code === 'permission-denied'/);
  assert.match(deniedBody, /onAccessDenied\(\)/);
  assert.match(deniedBody, /return true;/);

  const gated = body.match(/\(err\) => \{ if \(!denied\(err\)/g) || [];
  assert.equal(gated.length, 4, 'the four inline error callbacks all gate on denied(err)');
  const handed = body.match(/denied,/g) || [];
  assert.equal(handed.length, 2, 'both command windows pass denied as the error handler');
});

test('an acknowledgement is one command doc carrying the validated advisory id', () => {
  // `ackNotification` routes through `sendCommand` (which stamps `status` and
  // `created_at`); the injected write is the seam the history range read already
  // uses, so the payload asserted here is the one the shipping call builds.
  const payloads = [];
  const created = { id: 'cmd-7' };
  const write = (payload) => {
    payloads.push(payload);
    return created;
  };
  assert.equal(
    ackNotification('fault.no_ground', write),
    created,
    'the write’s result passes through',
  );
  assert.deepEqual(payloads, [{ type: 'ack_notification', notification_id: 'fault.no_ground' }]);
  assert.deepEqual(Object.keys(payloads[0]).sort(), ['notification_id', 'type']);
});

test('an advisory id the bridge would refuse is never written', () => {
  // The bridge fails such a command with "invalid notification id" and the
  // rules refuse the document, so the client stops before either: a rejected
  // id must not reach Firestore at all.
  for (const id of [
    'Fault.No_Ground',
    'fault no_ground',
    'fault..no_ground',
    // Trailing line terminators the rules' end-of-text `$` refuses.
    'fault.no_ground\n',
    'fault.no_ground\r',
    'fault.no_ground\u2028',
    'fault.no_ground\u2029',
    '',
    'a'.repeat(65),
    null,
    undefined,
    42,
  ]) {
    let written = false;
    const write = () => {
      written = true;
    };
    assert.throws(() => ackNotification(id, write), /invalid notification id/, String(id));
    assert.equal(written, false, `nothing is written for ${String(id)}`);
  }
});
