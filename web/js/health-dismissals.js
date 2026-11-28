// Per-account dismissal records for the Health card (#205) — kept for
// screens/health-card.js, which hands it a signed-in uid and an advisory.
// DOM-free and storage-injected, modelled on notification-session.js, it keeps
//
//   { "<uid>": { "<advisory id>": { severity, dismissedAt, reportedPresent } } }
//
// under one localStorage key. What a record hides and when one is retired is
// health.js's decision (an advisory is hidden while its severity and the fact
// of whether the charger reported it as present are both unchanged, and a
// record leaves once the snapshot lists its id at another severity or with
// that fact turned, or a snapshot that leaves no gate that may still close
// stops listing it) — this module only keeps them, so that logic stays
// unit-testable without any storage. `reportedPresent` comes from the row the
// card hands `dismiss`, never from anything here.
//
// Tolerant by design, three ways: a store that is unreadable or not this shape
// reads as empty rather than throwing into a render; a refused write is
// swallowed; and because that refusal must not undo the click the owner just
// made, every change is kept in an in-memory copy as well. That copy is a
// fallback only — `read` goes to storage first, so pages that share the key
// stay in step — and answers for an account whose last write was refused, or
// when storage cannot be read. So a private-mode or over-quota storage
// degrades to a hide that lasts this page's session, instead of to a button
// that does nothing.

export const DISMISSALS_KEY = 'chelevse.healthDismissals';

function safeStorage() {
  try {
    if (typeof localStorage !== 'undefined' && localStorage) return localStorage;
  } catch {
    // Access can throw in private mode; the card then keeps dismissals in
    // memory for this page only.
  }
  return null;
}

// An account to scope to. Nothing is read or written without one: a record
// under no uid would be every signed-out visitor's.
function isUid(uid) {
  return typeof uid === 'string' && uid !== '';
}

// Every field is required: a record that lacks one is not in this module's
// shape and is no record.
function isRecord(value) {
  return (
    Boolean(value) &&
    typeof value === 'object' &&
    !Array.isArray(value) &&
    typeof value.severity === 'string' &&
    typeof value.dismissedAt === 'number' &&
    Number.isFinite(value.dismissedAt) &&
    typeof value.reportedPresent === 'boolean'
  );
}

// Only records in the exact shape this module writes survive a read — a
// hand-edited or older-shaped entry is dropped, never guessed at. Built from
// entries so an id cannot become a prototype (`__proto__` stays an own key).
// That goes for `reportedPresent` with no fallback: this record shape is
// unreleased, so there is no earlier shape to read a record without it back
// from. One is wrong-shaped, dropped here, and its row lists — the safe
// direction, a shown advisory rather than a hidden one.
function recordsOf(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return {};
  return Object.fromEntries(
    Object.entries(value)
      .filter(([, record]) => isRecord(record))
      .map(([id, record]) => [
        id,
        {
          severity: record.severity,
          dismissedAt: record.dismissedAt,
          reportedPresent: record.reportedPresent,
        },
      ]),
  );
}

function sameRecords(a, b) {
  const ids = Object.keys(a);
  return (
    ids.length === Object.keys(b).length &&
    ids.every(
      (id) =>
        Object.hasOwn(b, id) &&
        b[id].severity === a[id].severity &&
        b[id].dismissedAt === a[id].dismissedAt &&
        b[id].reportedPresent === a[id].reportedPresent,
    )
  );
}

// `storage` is a localStorage-compatible adapter (tests pass a Map wrapper);
// `now` stamps each record, injected so the stamp is assertable.
export function createDismissalStore({
  storage = safeStorage(),
  key = DISMISSALS_KEY,
  now = Date.now,
} = {}) {
  // Each account's map as this page last committed it — kept whatever storage
  // did with it, but a fallback, never the first answer. Storage is the
  // record: two tabs of one account share the one key, so a page whose write
  // was taken reads what storage holds *now*, and sees another page's change.
  // A page that preferred its own copy would keep hiding an advisory another
  // tab's report had retired, and would rewrite the account's whole map from
  // that copy on its next dismissal. The copy answers only for an account in
  // `refused` — storage did not take its last commit, so the copy is the only
  // record of it — or when storage cannot be read at all.
  const written = new Map();
  const refused = new Set();

  // The whole store as stored, or null when there is no storage to read. A
  // storage that will not answer rejects, so `read` can tell that from an
  // empty key and fall back to the copy.
  function readRaw() {
    if (!storage) return null;
    return storage.getItem(key);
  }

  // Both answer whether storage took the change, which is what `read` goes by.
  function write(raw) {
    if (!storage) return false;
    try {
      storage.setItem(key, raw);
    } catch {
      // Private-mode and quota failures must not break the card.
      return false;
    }
    return true;
  }

  function remove() {
    if (!storage) return false;
    try {
      storage.removeItem(key);
    } catch {
      // Same tolerance as write.
      return false;
    }
    return true;
  }

  // The copy — empty for an account this page has never committed.
  function copyOf(uid) {
    return { ...(written.get(uid) || {}) };
  }

  function read(uid) {
    if (!isUid(uid)) return {};
    // A commit storage refused exists only here: the hide this page made.
    if (refused.has(uid)) return copyOf(uid);
    let raw;
    try {
      raw = readRaw();
    } catch {
      // Unreadable: the copy is the best this page has.
      return copyOf(uid);
    }
    let all;
    try {
      all = JSON.parse(raw);
    } catch {
      return {};
    }
    // Own key only: an account spelled like an inherited name must read as
    // absent, not as `Object.prototype`'s member.
    return recordsOf(
      all && typeof all === 'object' && !Array.isArray(all) && Object.hasOwn(all, uid)
        ? all[uid]
        : null,
    );
  }

  // One account's whole map, written through. `records` is already in this
  // module's shape. An empty map retires the account's entry, and the key
  // itself goes once no account is left, so the store never grows a tombstone.
  function commit(uid, records) {
    written.set(uid, { ...records });
    let all = {};
    try {
      const parsed = JSON.parse(readRaw());
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) all = parsed;
    } catch {
      // An unreadable store is replaced, not merged into.
    }
    const others = { ...all };
    delete others[uid];
    const next = Object.keys(records).length ? { ...others, [uid]: records } : others;
    // Whether storage took it decides which of the two `read` believes next.
    const took = Object.keys(next).length ? write(JSON.stringify(next)) : remove();
    if (took) refused.delete(uid);
    else refused.add(uid);
  }

  return {
    read,

    // Hide one advisory for this account. Returns the record, or null when
    // there is no account, no advisory to key it by, or a row that does not
    // carry every part of the key.
    dismiss(uid, advisory) {
      if (!isUid(uid) || !advisory) return null;
      const { id, severity, reportedPresent } = advisory;
      if (
        typeof id !== 'string' ||
        typeof severity !== 'string' ||
        typeof reportedPresent !== 'boolean'
      ) {
        return null;
      }
      const record = { severity, dismissedAt: now(), reportedPresent };
      commit(uid, { ...read(uid), [id]: record });
      return record;
    },

    // Make `records` this account's whole map — the path the card uses for
    // the records health.js found still hiding a row. Records outside the
    // stored shape are dropped, and an unchanged map writes nothing.
    replace(uid, records) {
      if (!isUid(uid)) return {};
      const next = recordsOf(records);
      if (!sameRecords(read(uid), next)) commit(uid, next);
      return next;
    },
  };
}
