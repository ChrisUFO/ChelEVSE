// Firestore data access: realtime subscriptions and command/schedule writes.
// The app starts these only after access is confirmed and stops them on sign-out.

import {
  auth,
  db,
  doc,
  collection,
  addDoc,
  getDoc,
  getDocFromServer,
  getDocs,
  setDoc,
  deleteDoc,
  query,
  where,
  orderBy,
  limit,
  startAfter,
  onSnapshot,
  serverTimestamp,
  documentId,
} from './firebase.js';
import { settingsPayload } from './settings.js';
import { SESSION_LIMIT, sessionsRange } from './history.js';
import { meterRangeWindow, rangeWindow } from './cost.js';
import { acknowledgeableId } from './health.js';

let unsubStatus = null;
let unsubCmds = null;
let unsubSettings = null;
let unsubConfig = null;
let unsubNotifications = null;
let unsubClaims = null;
let unsubSchedule = null;
let unsubRapi = null;
let unsubPending = null;
// The argument object of the most recent startStore(), retained so a screen's
// Retry can re-subscribe without every caller holding the callbacks. It is
// taken only after startStore has stopped the previous subscriptions, and
// stopStore() drops it: a retry after sign-out must not resurrect a listener.
let lastOptions = null;

export function startStore(options) {
  const {
    onStatus,
    onCommands,
    onSettings,
    onSettingsError,
    onConfig,
    onConfigError,
    onNotifications,
    onNotificationsError,
    onClaims,
    onClaimsError,
    onSchedule,
    onScheduleError,
    onRapiCommands,
    onRapiError,
    onAccessDenied,
  } = options;
  stopStore();
  // Retained after the stop, never before: a retry replays exactly the call
  // that is subscribing now, and nothing retained outlives its listeners.
  lastOptions = options;
  const denied = (err) => {
    if (err && err.code === 'permission-denied' && onAccessDenied) {
      onAccessDenied();
      return true;
    }
    return false;
  };
  // Every document subscription hands the snapshot's provenance to its callback
  // alongside the data: a cached snapshot is what the local cache knew before
  // the server answered, which is not the same as the server's answer, and a
  // snapshot with a pending write carries a document the server has not
  // acknowledged yet.
  // `snapshotOptions` rather than `options`: the outer name is the retained
  // argument object, and the two must never be confused for one another.
  const watch = (path, onData, onError, snapshotOptions = {}) =>
    onSnapshot(
      doc(db, path),
      snapshotOptions,
      (snap) =>
        onData(snap && snap.exists() ? snap.data() : null, {
          fromCache: Boolean(snap && snap.metadata && snap.metadata.fromCache),
          pendingWrites: Boolean(snap && snap.metadata && snap.metadata.hasPendingWrites),
        }),
      (err) => {
        if (!denied(err) && onError) onError(err);
      },
    );

  unsubStatus = onSnapshot(
    doc(db, 'status', 'current'),
    { includeMetadataChanges: true },
    (snap) => onStatus(snap),
    (err) => {
      if (!denied(err)) onStatus(null);
    },
  );
  // The status feedback needs the newest settled commands (newest first) and
  // every pending command. Pending state cannot rely on a finite mixed window:
  // a burst of RAPI sends would evict a still-pending stop/auto/set-current and
  // re-enable the controls before the charger applied it. The pending query is
  // a single-field equality, so it needs no composite index.
  let recentCommands = [];
  let pendingCommands = [];
  const emitCommands = () => {
    if (onCommands) onCommands(mergeCommandWindows(recentCommands, pendingCommands));
  };
  unsubCmds = onSnapshot(
    query(collection(db, 'commands'), orderBy('created_at', 'desc'), limit(COMMAND_LIMIT)),
    (snap) => {
      recentCommands = snap.docs.map((d) => ({ id: d.id, ...d.data() }));
      emitCommands();
    },
    denied,
  );
  unsubPending = onSnapshot(
    query(collection(db, 'commands'), where('status', '==', 'pending')),
    (snap) => {
      pendingCommands = snap.docs.map((d) => ({ id: d.id, ...d.data() }));
      emitCommands();
    },
    denied,
  );
  // The settings gate needs the snapshot's provenance: a cached snapshot that
  // reports no document is the local cache answering before the server, not
  // evidence that the owner has no stored plan. `includeMetadataChanges` is what
  // delivers the server's confirmation of an absent document — the data is
  // unchanged (still no document), so a metadata-only change is otherwise
  // filtered out and the gate would never open on a genuinely empty account.
  unsubSettings = watch(
    'settings/current',
    (data, meta) => onSettings && onSettings(data, meta),
    (err) => onSettingsError && onSettingsError(err),
    { includeMetadataChanges: true },
  );
  unsubConfig = watch(
    'status/config',
    (data) => onConfig && onConfig(data),
    (err) => onConfigError && onConfigError(err),
  );
  // Charger health (#158): one document, so no query and no index. It is
  // written only when the advisory projection changes — an absent document is a
  // real answer ("health unknown"), which is why the callback carries null
  // through instead of being dropped.
  unsubNotifications = watch(
    'status/notifications',
    (data) => onNotifications && onNotifications(data),
    (err) => onNotificationsError && onNotificationsError(err),
  );
  // The claims reason (#159) is the same kind of document: written only when
  // the projection changes, so an absent document is a real answer (no
  // confident reason yet) and travels to the screen as null.
  unsubClaims = watch(
    'status/claims',
    (data) => onClaims && onClaims(data),
    (err) => onClaimsError && onClaimsError(err),
  );
  // Schedule metadata travels with the data: a write still queued in the
  // persistent cache across a reload is durable but unacknowledged, and the
  // editor labels it instead of trusting the cached document as server truth.
  // `includeMetadataChanges` is what makes the acknowledgment visible: the
  // backend confirms a write without changing the data, and Firestore filters
  // metadata-only changes unless the listener asks for them.
  unsubSchedule = onSnapshot(
    doc(db, 'schedule', 'current'),
    { includeMetadataChanges: true },
    (snap) =>
      onSchedule &&
      onSchedule(snap && snap.exists() ? snap.data() : null, {
        pendingWrites: Boolean(snap && snap.metadata && snap.metadata.hasPendingWrites),
      }),
    (err) => {
      if (!denied(err) && onScheduleError) onScheduleError(err);
    },
  );
  // The Advanced console keeps its own 20-entry RAPI history: a where+orderBy
  // query needs the declared (type, created_at) composite index.
  unsubRapi = onSnapshot(
    query(
      collection(db, 'commands'),
      where('type', '==', 'rapi'),
      orderBy('created_at', 'desc'),
      limit(RAPI_LIMIT),
    ),
    (snap) => onRapiCommands && onRapiCommands(snap.docs.map((d) => ({ id: d.id, ...d.data() }))),
    (err) => {
      if (!denied(err) && onRapiError) onRapiError(err);
    },
  );
}

export function stopStore() {
  for (const unsub of [
    unsubStatus,
    unsubCmds,
    unsubSettings,
    unsubConfig,
    unsubNotifications,
    unsubClaims,
    unsubSchedule,
    unsubRapi,
    unsubPending,
  ]) {
    if (unsub) unsub();
  }
  unsubStatus =
    unsubCmds =
    unsubSettings =
    unsubConfig =
    unsubNotifications =
    unsubClaims =
    unsubSchedule =
    unsubRapi =
    unsubPending =
      null;
  // Dropped with the handles: nothing retained may outlive the subscriptions it
  // would re-create (sign-out teardown runs through here).
  lastOptions = null;
}

// Re-run the last startStore: the one re-subscribe path every screen's Retry
// shares. startStore stops the previous subscriptions before subscribing, so
// repeated activation cannot stack listeners; with nothing retained (before the
// first start, or after stopStore) this is a no-op rather than a resurrection.
export function retryStore() {
  if (!lastOptions) return false;
  startStore(lastOptions);
  return true;
}

// Every command is created pending; the bridge owns the lifecycle after that.
export function sendCommand(payload) {
  return addDoc(collection(db, 'commands'), {
    ...payload,
    status: 'pending',
    created_at: serverTimestamp(),
  });
}

// Acknowledge one charger-health advisory (#158). The id is checked against the
// firmware's rule-name grammar before anything is written — the bridge and
// firestore.rules both refuse a document outside it, so sending one would only
// leave a failed command nobody can act on. Everything else is the one command
// path: `sendCommand` stamps `status: pending` and `created_at`, and the bridge
// POSTs the charger and settles the document. `write` lets tests inject the
// transport without bypassing this validation.
export function ackNotification(id, write = sendCommand) {
  if (!acknowledgeableId(id)) throw new Error('invalid notification id');
  return write({ type: 'ack_notification', notification_id: id });
}

// The Advanced console's scrollback depth.
export const RAPI_LIMIT = 20;

// The status screen's settled-command window. Pending commands are subscribed
// separately (`where('status', '==', 'pending')`), so this only bounds the
// "latest command" feedback history; CONTROL_TYPES still filters it client-side.
export const COMMAND_LIMIT = 20;

// Combine the newest mixed-type window with the independent pending set. A
// pending command the window already carries is not duplicated, and pending
// entries the window lost are appended: the status renderer gives pending
// precedence, while the settled history keeps its newest-first order.
export function mergeCommandWindows(recent = [], pending = []) {
  const merged = Array.isArray(recent) ? [...recent] : [];
  const seen = new Set(merged.map((doc) => doc && doc.id));
  for (const doc of Array.isArray(pending) ? pending : []) {
    if (!doc || seen.has(doc.id)) continue;
    seen.add(doc.id);
    merged.push(doc);
  }
  return merged;
}

// Both flat fields travel together because firestore.rules rejects a partial
// settings document. The optional rate schedule rides along only when it has
// rows: an empty list is omitted, so flat saves stay byte-identical (and old
// rules versions keep accepting them).
export function saveSettings(values) {
  return setDoc(doc(db, 'settings', 'current'), settingsPayload(values));
}

// Own-token-only, per firestore.rules: the doc id is the FCM token and the uid
// must be the signed-in account.
export function saveFcmToken(token, uid) {
  return setDoc(doc(db, 'fcmTokens', token), {
    uid,
    created_at: serverTimestamp(),
  });
}

// The owner removes its own token document before signing out: FCM hands the
// same browser token to the next account, whose setDoc would otherwise be a
// cross-uid update the rules deny.
export function deleteFcmToken(token) {
  return deleteDoc(doc(db, 'fcmTokens', token));
}

// Exact schedule shape: keys are fixed so no draft-only fields ever reach rules.
// `days` is 0 = Monday … 6 = Sunday, the same convention as the rate windows in
// rates.js (and `DAY_NAMES`), not Date#getDay()'s 0 = Sunday.
export function saveSchedule(schedule) {
  return setDoc(doc(db, 'schedule', 'current'), {
    enabled: schedule.enabled,
    rules: schedule.rules.map((rule) => ({
      id: rule.id,
      days: rule.days,
      start: rule.start,
      end: rule.end,
    })),
  });
}

// A reloaded page's cached schedule already carries a queued write, so the
// pre-write document exists only on the backend. `getDocFromServer` bypasses
// the cache (and rejects while offline) — exactly the baseline Discard needs to
// compensate against after a reload. The caller renders the failure, so this
// reports it instead of throwing (a read racing a route change must not become
// an unhandled rejection).
export async function readScheduleBaseline() {
  try {
    const snap = await getDocFromServer(doc(db, 'schedule', 'current'));
    return { ok: true, data: snap && snap.exists() ? snap.data() : null };
  } catch {
    return { ok: false, data: null };
  }
}

// History is a one-shot read: daily docs use their date as the document id, and
// zero-padded day ids sort lexicographically in calendar order, so an inclusive
// documentId() range is a date range. The SDK resolves an offline read with
// cached docs (often empty) instead of rejecting, so `fromCache` travels with
// the result: the screen must not read a cached empty range as "no history".
// Range summaries and bars use only the recorded kWh from the day document.
// The hourly map is read by the Day period alone.
export async function fetchHistory(startId, endId) {
  const snap = await getDocs(
    query(
      collection(db, 'history'),
      where(documentId(), '>=', startId),
      where(documentId(), '<=', endId),
    ),
  );
  return {
    docs: snap.docs.map((d) => {
      const data = d.data() || {};
      return {
        id: d.id,
        kwh: data.kwh,
      };
    }),
    fromCache: Boolean(snap.metadata && snap.metadata.fromCache),
  };
}

// The Day period reads one document for the day its window names —
// `history/{today}` at the default view, the paged date after Previous — which
// already carries the whole day, so a range query would add nothing and could
// not tell an absent document from one that a cached read never reached. The
// bridge writes `hours.<HH>` with zero-padded, strftime-shaped keys ('00'–'23');
// a day recorded before hourly capture has `kwh` and no `hours` at all, so
// `hours` stays null rather than becoming an empty map — the screen uses that to
// say "no intraday detail" instead of drawing 24 zero bars.
//
// getDoc prefers the server but may resolve from the cache (reported in
// metadata) and rejects while offline when the document is not cached, which the
// screen already classifies as an error. A missing document is `exists: false`
// with zero energy: the caller must not treat that as "nothing was recorded"
// unless the read actually reached the server.
export async function fetchHistoryDay(dayId) {
  const snap = await getDoc(doc(db, 'history', dayId));
  const exists = Boolean(snap && snap.exists());
  const data = exists ? snap.data() || {} : {};
  const kwh = Number(data.kwh);
  const hours = data.hours;
  return {
    id: dayId,
    exists,
    kwh: exists && Number.isFinite(kwh) ? kwh : 0,
    hours: exists && hours && typeof hours === 'object' && !Array.isArray(hours) ? hours : null,
    fromCache: Boolean(snap && snap.metadata && snap.metadata.fromCache),
  };
}

export function historyConnection(user = auth?.currentUser, projectId = db?.app.options.projectId) {
  const cacheKey =
    user?.uid && projectId ? `chelevse:history-meters:${projectId}:${user.uid}` : null;
  return { user, projectId, cacheKey };
}

// REST reads don't populate the SDK cache. Keep one exact range per account
// for offline display; don't persist close markers, status, or session pricing.
export function rememberHistoryMeters({ startId, endId }, days, key) {
  if (!key) return;
  try {
    const meters = days.map(({ id, kwh, hours }) => ({ id, kwh, hours }));
    localStorage.setItem(key, JSON.stringify({ startId, endId, meters }));
  } catch {
    // Storage may be disabled or full. Online snapshots don't depend on it.
  }
}

export function readHistoryMeters({ startId, endId }, key) {
  if (!key) return null;
  try {
    const saved = JSON.parse(localStorage.getItem(key));
    if (saved?.startId === startId && saved.endId === endId && Array.isArray(saved.meters)) {
      return saved.meters;
    }
  } catch {
    // Unavailable storage or invalid data is a cache miss.
  }
  return null;
}

// The browser SDK's Transaction.get accepts only document references. Use the
// Firestore REST read-only transaction API so both range queries can join the
// same snapshot as status, with the same Firebase user and security rules.
async function historyRpc({ user, projectId } = historyConnection()) {
  if (!user) throw new Error('History requires a signed-in user');
  const token = await user.getIdToken();
  const root = `projects/${projectId}/databases/(default)/documents`;
  const signal = AbortSignal.timeout(20_000);
  return {
    root,
    async call(method, body, requestSignal = signal) {
      let response, payload;
      try {
        response = await fetch(`https://firestore.googleapis.com/v1/${root}:${method}`, {
          method: 'POST',
          headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
          cache: 'no-store',
          signal: requestSignal,
        });
        payload = await response.json();
      } catch (cause) {
        if (cause instanceof SyntaxError) throw cause;
        throw Object.assign(new Error('History server unreachable', { cause }), {
          code: 'unavailable',
        });
      }
      const detail = Array.isArray(payload)
        ? payload.find((row) => row.error)?.error
        : payload.error;
      if (!response.ok || detail) {
        throw Object.assign(new Error(detail?.message || `Firestore HTTP ${response.status}`), {
          code: detail?.status?.toLowerCase().replaceAll('_', '-'),
        });
      }
      return payload;
    },
  };
}

function firestoreFields(fields) {
  return Object.fromEntries(
    Object.entries(fields ?? {}).map(([key, value]) => [key, firestoreValue(value)]),
  );
}

function firestoreValue(value) {
  if ('integerValue' in value) return Number(value.integerValue);
  if ('timestampValue' in value) {
    const ms = Date.parse(value.timestampValue);
    return { toMillis: () => ms };
  }
  if ('arrayValue' in value) return (value.arrayValue.values ?? []).map(firestoreValue);
  if ('mapValue' in value) return firestoreFields(value.mapValue.fields);
  return value.doubleValue ?? value.stringValue ?? value.booleanValue ?? null;
}

function filter(fieldPath, op, value) {
  return { fieldFilter: { field: { fieldPath }, op, value } };
}

export async function fetchHistorySnapshot({ startId, endId }, connection) {
  const { root, call } = await historyRpc(connection);
  const rows = await call('batchGet', {
    documents: [`${root}/status/current`],
    newTransaction: { readOnly: {} },
  });
  const transaction = rows.find((row) => row.transaction)?.transaction;
  if (!transaction) throw new Error('Missing Firestore read-only transaction');
  const range = async (collectionId, filters, orderBy) => {
    const rows = await call('runQuery', {
      transaction,
      structuredQuery: {
        from: [{ collectionId }],
        where: { compositeFilter: { op: 'AND', filters } },
        ...(orderBy && { orderBy }),
      },
    });
    return rows.flatMap(({ document }) =>
      document
        ? [{ ...firestoreFields(document.fields), id: document.name.split('/').at(-1) }]
        : [],
    );
  };
  try {
    const statusDoc = rows.find((row) => row.found)?.found;
    const status = statusDoc ? firestoreFields(statusDoc.fields) : null;
    const days = await range('history', [
      filter('__name__', 'GREATER_THAN_OR_EQUAL', { referenceValue: `${root}/history/${startId}` }),
      filter('__name__', 'LESS_THAN_OR_EQUAL', { referenceValue: `${root}/history/${endId}` }),
    ]);
    const window = meterRangeWindow(rangeWindow(startId, endId), days);
    const { start, end } = sessionsRange({ startId, endId }, window);
    const sessions = await range(
      'sessions',
      [
        filter('started_at', 'GREATER_THAN_OR_EQUAL', { timestampValue: start.toISOString() }),
        filter('started_at', 'LESS_THAN', { timestampValue: end.toISOString() }),
      ],
      [{ field: { fieldPath: 'started_at' }, direction: 'DESCENDING' }],
    );
    return { status, days, sessions };
  } finally {
    // The shared read deadline may have expired. Give rollback its own short
    // deadline; if cleanup fails, the server still expires the transaction.
    await call('rollback', { transaction }, AbortSignal.timeout(2_000)).catch(() => {});
  }
}

// The sessions list pages through the whole archive, newest first: page size
// stays 20, a page continues after the previous page's last document snapshot
// (`startAfter`), and an optional started_at range narrows it to one month.
// The range filters the same field the query orders by, so Firestore's
// automatic single-field index serves it — no composite index is involved.
// The number lives in history.js beside the paging model that concludes
// exhaustion from it; re-exported so store importers keep this path.
export { SESSION_LIMIT };

// Pure options passthrough: `after` is the previous page's last document
// snapshot, `start`/`end` a half-open started_at range (Date values convert
// to the Timestamps the bridge stores).
export function sessionsQueryOptions({ after, start, end } = {}) {
  const options = { field: 'started_at', direction: 'desc', limit: SESSION_LIMIT };
  if (after) options.after = after;
  if (start) options.start = start;
  if (end) options.end = end;
  return options;
}

export async function fetchSessions({ after, range } = {}) {
  const {
    field,
    direction,
    limit: max,
    after: cursor,
    start,
    end,
  } = sessionsQueryOptions({
    after,
    start: range ? range.start : undefined,
    end: range ? range.end : undefined,
  });
  const constraints = [];
  if (start) constraints.push(where(field, '>=', start));
  if (end) constraints.push(where(field, '<', end));
  constraints.push(orderBy(field, direction));
  if (cursor) constraints.push(startAfter(cursor));
  constraints.push(limit(max));
  const snap = await getDocs(query(collection(db, 'sessions'), ...constraints));
  return {
    docs: snap.docs.map((d) => ({ id: d.id, ...d.data() })),
    // The snapshot behind the last row: the cursor the next page continues
    // after. Null when the page is empty, which the caller reads as
    // exhaustion (a short page) anyway.
    lastDoc: snap.docs.length ? snap.docs[snap.docs.length - 1] : null,
    fromCache: Boolean(snap.metadata && snap.metadata.fromCache),
  };
}
