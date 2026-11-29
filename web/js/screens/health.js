// The Health tab: the Health card's permanent home, and the shared painter's
// second host beside the Status screen's (health-card.js). The card is shown
// here in every state — the quiet reports that leave Status included — and it
// reads the one report every card reads, so it repaints whenever the Status
// card does. The screen owns nothing but the card's nodes: no subscription and
// no clock of its own, and no teardown either — sign-out resets every host at
// once, from the card's module.

import { $ } from '../ui.js';
import { retryStore } from '../store.js';
import { createHealthCard } from './health-card.js';

// The card's ids are those of its markup in panel-health (web/index.html). A
// host is made once, at boot, before the session's first report can paint it.
export function initHealth() {
  const card = createHealthCard({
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
  });
  // Health's listener shares the one re-subscribe path, and its failure line is
  // the card's own state — so the click clears the detail for the same reason
  // the Status screen's does. The card keeps that half itself.
  $('charger-health-retry').addEventListener('click', () => {
    card.retry();
    retryStore();
  });
}
