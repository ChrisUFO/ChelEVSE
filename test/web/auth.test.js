import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';

const moduleUrl = (source) => `data:text/javascript,${encodeURIComponent(source)}`;

test('subscribeAuth resets once on account switch and sign-out, not on token refresh', async () => {
  const firebaseUrl = moduleUrl(`
    export const auth = {}, db = {}, stub = {};
    export const onAuthStateChanged = (_, listener) => { stub.emit = listener; };
    export const doc = (_, collection, uid) => uid;
    export const getDoc = (uid) => stub.getDoc(uid);
    export const getRedirectResult = undefined, GoogleAuthProvider = undefined,
      signInWithPopup = undefined, signInWithRedirect = undefined, signOut = undefined;
  `);
  const { stub } = await import(firebaseUrl);
  const source = readFileSync(new URL('../../web/js/auth.js', import.meta.url), 'utf8');
  // Run the real subscriber with just its Firebase import redirected.
  const { subscribeAuth } = await import(
    moduleUrl(source.replace("'./firebase.js'", JSON.stringify(firebaseUrl)))
  );

  const events = [];
  const granted = { exists: () => true, data: () => ({ allowed: true }) };
  let grantB;
  stub.getDoc = (uid) => {
    events.push(`check:${uid}`);
    return uid === 'A' ? Promise.resolve(granted) : new Promise((resolve) => (grantB = resolve));
  };
  const reset = (reason) => events.push(`reset:${reason}`);
  subscribeAuth({
    onSignedOut: () => reset('signed-out'),
    onAccountChanged: () => reset('account-changed'),
    onGranted: ({ uid }) => events.push(`granted:${uid}`),
  });

  stub.emit({ uid: 'A' });
  await setImmediate();
  assert.deepEqual(events.splice(0), ['check:A', 'granted:A']);

  stub.emit({ uid: 'A' });
  await setImmediate();
  assert.deepEqual(events, []);

  stub.emit({ uid: 'B' });
  assert.deepEqual(events.splice(0), ['reset:account-changed', 'check:B']);
  grantB(granted);
  await setImmediate();
  assert.deepEqual(events.splice(0), ['granted:B']);

  stub.emit(null);
  await setImmediate();
  assert.deepEqual(events, ['reset:signed-out']);
});
