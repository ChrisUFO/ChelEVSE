// Boot only: load Firebase, wire the sign-in/out shell, then hand control to
// the auth lifecycle. Screen rendering lives in js/screens/.

import { initFirebase, loadMessaging } from './js/firebase.js';
import {
  authErrorMessage,
  completeRedirect,
  retryAccess,
  signInWithGoogle,
  signOutUser,
  subscribeAuth,
} from './js/auth.js';
import { createBootGuard } from './js/boot.js';
import { startStore, stopStore } from './js/store.js';
import { $, initNetwork, initTabbar, routeFor, setCached, setText } from './js/ui.js';
import { createPushDeduper, notificationFromPush } from './js/push.js';
import {
  enterStatus,
  focusStatus,
  blurStatus,
  initStatus,
  leaveStatus,
  showClaims,
  showCommands,
  showConfig as showStatusConfig,
  showHealth,
  showHealthError,
  showSettings,
  showStatus,
  showStatusError,
  showStatusSchedule,
} from './js/screens/status.js';
import {
  initConfig,
  resetConfig,
  showConfigData,
  showConfigError,
  showLifetimeEnergy,
} from './js/screens/config.js';
import {
  initSettings,
  resetSettings,
  confirmLeaveSettings,
  isSettingsDirty,
  showSettingsData,
  showSettingsError,
} from './js/screens/settings.js';
import { settingsLeaveNeedsConfirm } from './js/settings.js';
import {
  activateNotifications,
  enterNotifications,
  initNotifications,
  releaseNotifications,
  resetNotifications,
  resubscribeNotifications,
} from './js/screens/notifications.js';
import { accessDenialRelease } from './js/notifications.js';
import {
  enterAdvanced,
  initAdvanced,
  leaveAdvanced,
  resetAdvanced,
  showRapiCommands,
  showRapiError,
} from './js/screens/advanced.js';
import {
  activateHistory,
  enterHistory,
  initHistory,
  resetHistory,
  showHistorySettings,
  showHistoryStatus,
} from './js/screens/history.js';
import { initHealth } from './js/screens/health.js';
import {
  activateSchedule,
  enterSchedule,
  initSchedule,
  resetSchedule,
  showLiveStatus,
  showSchedule,
  showScheduleError,
} from './js/screens/schedule.js';
import {
  resetSettingsList,
  showListConfig,
  showListConfigError,
  showListNotifications,
  showListSchedule,
  showListScheduleError,
  showListSettings,
  showListSettingsError,
} from './js/screens/settings-list.js';

const SCREENS = ['booting', 'boot-error', 'signin', 'noaccess', 'app'];

let activeUser = null;
let currentScreen = 'booting';
const BOOT_TIMEOUT_MS = 12000;
// Created by main() so boot owns the timer start; showScreen stops it on every
// exit from the boot screen.
let bootGuard = null;

function wireBootRetry() {
  const retry = $('boot-retry');
  if (retry) retry.addEventListener('click', () => location.reload());
}

function showScreen(id) {
  const changed = currentScreen !== id;
  currentScreen = id;
  if (id !== 'booting') bootGuard?.clear();
  for (const name of SCREENS) $(name).hidden = name !== id;
  return changed;
}

function bootFail(title, body) {
  setText($('boot-title'), title);
  setText($('boot-body'), body);
  showScreen('boot-error');
  $('boot-title').focus({ preventScroll: true });
}

// If the redirect fallback never navigates (installed PWAs and some in-app
// browsers swallow it), the page stays here with a disabled button. Restore
// the button after a bounded wait so retrying does not need a reload.
const REDIRECT_RECOVERY_MS = 4000;
// Sign-out waits for the token release, but never indefinitely.
const SIGN_OUT_RELEASE_MS = 3000;
// How long an in-app push toast stays on screen (a later one replaces it).
const PUSH_TOAST_MS = 6000;

// One deduper for both foreground paths: the SW's `chelevse-push` message (the
// only path a plain service worker can use) and the SDK's defensive onMessage.
const acceptPush = createPushDeduper();
let pushToastTimer = null;

// A push is in-app feedback, so it only paints while the page is visible; when
// it is hidden the service worker shows the OS notification instead.
function showPushToast(notification) {
  if (!acceptPush(notification)) return;
  if (typeof document === 'undefined' || document.visibilityState !== 'visible') return;
  const toast = $('push-toast');
  if (!toast) return;
  // Unhide before the text lands so the live region announces the update.
  toast.hidden = false;
  setText($('push-toast-title'), notification.title);
  const body = $('push-toast-body');
  setText(body, notification.body);
  if (body) body.hidden = !notification.body;
  clearTimeout(pushToastTimer);
  pushToastTimer = setTimeout(() => {
    toast.hidden = true;
  }, PUSH_TOAST_MS);
}

// The service worker posts one message per push when this page is visible. The
// payload is the same shape as a raw FCM message (plus the dedupe id). It also
// forwards `pushsubscriptionchange` (`chelevse-resubscribe`) after the browser
// rotated the subscription, so this page re-acquires and re-saves its token
// instead of waiting for the next app open.
function listenForPush() {
  if (typeof navigator === 'undefined' || !('serviceWorker' in navigator)) return;
  navigator.serviceWorker.addEventListener('message', (event) => {
    const data = event && event.data;
    if (!data) return;
    if (data.type === 'chelevse-resubscribe') {
      // Never prompts and no-ops without the grant; the failure is contained to
      // the notification card, exactly as a manual refresh would be.
      resubscribeNotifications();
      return;
    }
    if (data.type !== 'chelevse-push') return;
    showPushToast(notificationFromPush(data));
  });
}

// Defensive only: the SDK's onMessage needs its own Firebase-managed service
// worker, which this app does not use, so it never fires here (the SW message
// above is the real foreground path). It is still registered when notifications
// are granted so a second path could never double-toast — both share
// `acceptPush`. Registering only for a granted page keeps the "messaging loads
// on first use" rule for everyone else.
function listenForSdkPush() {
  if (typeof Notification === 'undefined' || Notification.permission !== 'granted') return;
  loadMessaging()
    .then((messaging) =>
      messaging.onMessage(messaging.getMessaging(), (payload) => {
        showPushToast(notificationFromPush(payload));
      }),
    )
    .catch(() => {
      // Unsupported browser or no registration: the SW path still delivers.
    });
}

function setSignInBusy(busy) {
  $('google-signin').disabled = busy;
  setText($('google-signin-label'), busy ? 'Signing in…' : 'Sign in with Google');
}

function closeApp() {
  stopStore();
  leaveStatus();
  resetHistory();
  resetSchedule();
  resetConfig();
  resetSettings();
  // The list's states go first: resetNotifications ends in a render that
  // reports the notification card's signed-out state to the list again.
  resetSettingsList();
  resetNotifications();
  resetAdvanced();
  activeUser = null;
}

function showSignedOut() {
  closeApp();
  setSignInBusy(false);
  showScreen('signin');
  $('google-signin').focus({ preventScroll: true });
}

function showNoAccess(user, reason) {
  // A revoked grant ends this device's registration the same way sign-out does:
  // the token delete is keyed on the account's uid, so it must start while that
  // user is still the authenticated session, and before closeApp resets the
  // notification state (which drops an in-flight token). The release is bounded
  // and best-effort; the blocked screen never waits for it. A failed access
  // *check* (reason 'error') releases nothing — the grant may still be intact.
  if (accessDenialRelease(reason)) releaseNotifications();
  closeApp();
  setSignInBusy(false);
  const checkFailed = reason === 'error';
  const account = user && (user.email || user.displayName);
  setText($('noaccess-email'), account || 'Signed-in account');
  setText($('noaccess-eyebrow'), checkFailed ? 'Connection problem' : 'Access restricted');
  setText($('noaccess-title'), checkFailed ? "Couldn't check access" : "You're not on the list");
  $('noaccess-glyph').setAttribute('href', checkFailed ? '#i-retry' : '#i-lock');
  const retry = $('noaccess-retry');
  retry.hidden = !checkFailed;
  setText(
    $('noaccess-reason'),
    reason === 'error'
      ? "We couldn't check your access. Check your connection and try again."
      : 'Ask the owner to add your email to the charger, then sign in again.',
  );
  if (showScreen('noaccess')) $('noaccess-title').focus({ preventScroll: true });
}

// Route activation: start/stop the status clock and load history on first visit.
// Screens keep their own state; only the visible work changes.
function handleRoute(route) {
  if (!activeUser) return;
  if (route === 'status') focusStatus();
  else blurStatus();
  if (route === 'history') activateHistory();
  if (route === 'schedule') activateSchedule();
  // The notification card is its own screen, and the Settings list shows its
  // state: both re-read the permission.
  if (route === 'config' || route === 'notifications') activateNotifications();
  // The RAPI gate is per visit: entering the tab re-arms it; leaving drops any
  // pending confirmation. Re-clicking the active tab is not a new entry.
  if (route === 'advanced') enterAdvanced();
  else leaveAdvanced();
}

function enterApp(user) {
  activeUser = user;
  setSignInBusy(false);
  showScreen('app');
  startStore({
    onStatus: (snap) => {
      if (!snap) {
        showStatusError();
        showLiveStatus(null);
        showLifetimeEnergy(null);
        showHistoryStatus(null);
        return;
      }
      setCached(snap.metadata.fromCache);
      const data = snap.data();
      showStatus(snap);
      showLiveStatus(data);
      // Lifetime kWh lives on the Charger screen now (#116).
      showLifetimeEnergy(data && data.total_energy);
      // History prices the in-progress session from the same snapshot (#126).
      showHistoryStatus(data);
    },
    onCommands: showCommands,
    onSettings: (settings, meta) => {
      showSettings(settings);
      showHistorySettings(settings);
      // The gate needs the snapshot's provenance: a cached "no document" is not
      // an absent document.
      showSettingsData(settings, meta);
      showListSettings(settings, meta);
    },
    onSettingsError: (err) => {
      showSettingsError(err);
      showListSettingsError();
    },
    onConfig: (data) => {
      showStatusConfig(data);
      showConfigData(data);
      showListConfig(data);
    },
    onConfigError: (err) => {
      showStatusConfig(null);
      showConfigError(err);
      showListConfigError();
    },
    // Charger health rides the same fan-out as the other status documents; the
    // screen owns how an absent document and a failed listener read on screen.
    onNotifications: showHealth,
    onNotificationsError: showHealthError,
    // The claims reason line rides the same fan-out. A failed listener is a
    // null document to the screen: the line hides rather than going on
    // presenting the last reason as if it were current (retryStore re-subscribes
    // every listener, so the screen's own Retry paths cover recovery).
    onClaims: showClaims,
    onClaimsError: () => showClaims(null),
    // The editor needs the write metadata; the status badge resolves only the
    // active window from the data.
    onSchedule: (data, meta) => {
      showSchedule(data, meta);
      showStatusSchedule(data);
      showListSchedule(data, meta);
    },
    onScheduleError: (err) => {
      showScheduleError(err);
      showListScheduleError();
    },
    onRapiCommands: showRapiCommands,
    onRapiError: showRapiError,
    onAccessDenied: () => {
      if (activeUser) showNoAccess(activeUser, 'no-access');
    },
  });
  enterStatus();
  enterHistory();
  enterSchedule();
  enterNotifications();
  handleRoute(routeFor(location.hash));
  const activeTab = document.querySelector('.tab[aria-selected="true"]');
  if (activeTab) activeTab.focus({ preventScroll: true });
}

async function handleGoogleSignIn() {
  setText($('signin-error'), '');
  setSignInBusy(true);
  try {
    const result = await signInWithGoogle();
    if (result && result.redirected) {
      setTimeout(() => {
        if (currentScreen !== 'signin' || !$('google-signin').disabled) return;
        setSignInBusy(false);
        setText(
          $('signin-error'),
          'Sign-in did not finish. Try again, or open this page in your browser.',
        );
        $('google-signin').focus();
      }, REDIRECT_RECOVERY_MS);
    }
  } catch (err) {
    setSignInBusy(false);
    setText($('signin-error'), authErrorMessage(err && err.code));
    $('google-signin').focus();
  }
}

async function handleRetryAccess() {
  const btn = $('noaccess-retry');
  btn.disabled = true;
  setText($('noaccess-reason'), 'Checking access…');
  await retryAccess();
  btn.disabled = false;
}

async function handleSignOut() {
  setText($('signin-error'), '');
  // Release this device's push registration while the old account is still
  // signed in (the rules key the delete on its uid), then end the session. A
  // stalled backend must not trap the user in a session they asked to leave, so
  // the release is best-effort and bounded.
  await Promise.race([
    releaseNotifications(),
    new Promise((resolve) => setTimeout(resolve, SIGN_OUT_RELEASE_MS)),
  ]);
  signOutUser();
}

function wireUi() {
  $('google-signin').addEventListener('click', handleGoogleSignIn);
  $('noaccess-retry').addEventListener('click', handleRetryAccess);
  $('noaccess-signout').addEventListener('click', handleSignOut);
  $('signout').addEventListener('click', handleSignOut);
  initNetwork();
  listenForPush();
  listenForSdkPush();
}

async function main() {
  wireBootRetry();
  bootGuard = createBootGuard({
    timeoutMs: BOOT_TIMEOUT_MS,
    isBooting: () => currentScreen === 'booting',
    onTimeout: () =>
      bootFail(
        'Still starting…',
        'The app could not finish starting. Check your connection and reload this page.',
      ),
  });
  bootGuard.arm();
  try {
    await initFirebase();
  } catch (err) {
    if (err && err.kind === 'config') {
      bootFail(
        'Configuration missing',
        'Copy web/firebase-config.example.js to web/firebase-config.js, fill in your Firebase project values, and reload this page.',
      );
    } else {
      bootFail(
        'Could not load the app',
        'The Firebase SDK failed to load. Check your connection and reload this page.',
      );
    }
    return;
  }

  initStatus();
  // The Health tab's card is the Health painter's second host, beside the
  // Status screen's. Both are made here, before the session's first report
  // can paint either.
  initHealth();
  initHistory();
  initSchedule();
  initConfig();
  initSettings();
  // The Settings list's Notifications card shows this card's state (#228).
  initNotifications({ onState: showListNotifications });
  initAdvanced();
  // Unsaved-changes guard (#129): leaving the Prices screen with a dirty
  // settings form asks first. The gating decision is the pure helper; the
  // dialog and the dirty flag live in the settings screen.
  initTabbar({
    onRoute: handleRoute,
    confirmLeave: (from, to) =>
      settingsLeaveNeedsConfirm({ from, to, dirty: isSettingsDirty() })
        ? confirmLeaveSettings()
        : null,
  });
  wireUi();

  // The redirect fallback lands back here; surface a failure on the sign-in
  // card, then let onAuthStateChanged emit the restored session.
  const redirectError = await completeRedirect();
  subscribeAuth({
    onSignedOut: showSignedOut,
    onGranted: enterApp,
    onNoAccess: showNoAccess,
    onAccessError: (user) => showNoAccess(user, 'error'),
  });
  if (redirectError) setText($('signin-error'), redirectError);
}

main().catch((err) => {
  console.error('ChelEVSE failed to start', err);
  if (currentScreen === 'booting') {
    bootFail(
      'Could not start',
      'Something went wrong while starting the app. Reload to try again.',
    );
  }
});
