process.env.TZ = 'UTC';

import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import {
  periodCostSpans,
  rangeWindow,
  statusCostLabel,
  windowCostSummary,
} from '../../web/js/cost.js';
import { statusForPricing, statusWriteKey } from '../../web/js/format.js';

const snapshots = JSON.parse(
  readFileSync(new URL('../fixtures/delayed-heartbeats.json', import.meta.url), 'utf8'),
);
const timestamp = (iso) => ({ toMillis: () => Date.parse(iso) });

test('delayed bridge heartbeat prices the observation across tariff and midnight boundaries', () => {
  const settings = {
    rate: 0.3,
    currency: 'GBP',
    rates: [{ id: 'night', rate: 0.1, days: [0, 1, 2, 3, 4, 5, 6], start: '00:00', end: '05:00' }],
  };
  const [tariff, midnight] = snapshots.map((snap) => ({
    ...snap,
    pricing_observed_at: timestamp(snap.pricing_observed_at),
    updated_at: timestamp(snap.updated_at),
  }));
  assert.equal(statusCostLabel(statusForPricing(tariff), settings), 'GBP 0.01');
  assert.equal(statusCostLabel(tariff, settings), 'GBP 0.03');
  const { pricing_observed_at: _, ...legacy } = tariff;
  assert.equal(statusForPricing(legacy), legacy);
  assert.equal(statusWriteKey(tariff), `${Date.parse(snapshots[0].updated_at)}|30|charging`);

  const spans = periodCostSpans(statusForPricing(midnight), [], settings, true);
  const prior = windowCostSummary(spans, rangeWindow('2026-11-21', '2026-11-21'), 0.09, settings);
  const next = windowCostSummary(spans, rangeWindow('2026-11-22', '2026-11-22'), 0, settings);
  assert.equal(prior.coveredWh, 90);
  assert.equal(next.coveredWh, 0);
});
