// History screen: a Day / Week / Month / Year energy chart over hand-rolled SVG
// bars, plus the sessions list — the 20 most recent by default, pageable deeper
// into the archive and browsable one month at a time. One-shot reads on first
// tab activation, on Refresh and on a period switch — deliberately no realtime
// listener here — with one pushed input beside them (#126): the status snapshot
// the app's listener fans out, which prices the in-progress session into the
// current bucket and drives event-based rechecks of invalidated days.

import { $, el, setText } from '../ui.js';
import { fetchHistory, fetchHistoryDay, fetchSessions, fetchSessionsInRange } from '../store.js';
import {
  DEFAULT_PERIOD,
  PERIODS,
  chartIndexAt,
  dayId,
  dayIdsInRange,
  dayLabel,
  emptySessionsView,
  historyReadState,
  hourRange,
  hourReadFailure,
  hourReadState,
  maxSeries,
  nextSessionsView,
  periodAnchor,
  periodBounds,
  periodById,
  periodSeries,
  periodSpan,
  sectionView,
  sessionsControls,
  sessionsRange,
  sumSeries,
} from '../history.js';
import {
  aggregateCostLabel,
  costSettings,
  hasMatchingMeterClose,
  hasRateSchedule,
  hourCost,
  liveSessionSpan,
  meterAdjustmentLabel,
  periodCostSpans,
  rangeWindow,
  sessionBucketCost,
  sessionCostLabel,
  sessionCostSpans,
  seriesWindowUncovered,
  spanShare,
  windowCostSummary,
} from '../cost.js';
import { planHasUnpriced } from '../settings.js';
import {
  fmtK,
  fmtRate,
  formatDuration,
  fmtMoney,
  liveCharging,
  statusForPricing,
  toNumber,
} from '../format.js';
import { BASE, BAR_RATIO, VIEW_W, buildBar, svgEl } from './history-chart.js';

let active = false;
let loaded = false;
let historyFlight = null;
let queuedHistory = null;
// Full cost settings ({rate, currency, rates}), re-read on every render:
// per-session costs, the flat aggregate and the schedule-priced aggregates
// below all take it per call, so a saved schedule re-prices the whole screen
// with nothing stored. Nothing here is ever written back to history/*.
let settings = null;
// Selected chart range (a PERIODS id), and the read that owns the chart. Every
// history read takes a sequence number so a period switch cannot be repainted by
// the read it superseded.
let periodId = DEFAULT_PERIOD;
let historySeq = 0;
let series = [];
let selectedId = null;
// How many whole calendar units back the chart is paged; 0 is the current unit
// (this month at the default period), and nothing beyond the present is
// reachable. The window itself — its anchor, document range, calendar span and
// the local date the anchor was taken on — is built once per read by
// buildWindow; all window arithmetic stays in js/history.js.
let periodOffset = 0;
let chartWindow = null;
// The window the series on screen was built for: the span every string that names
// the drawn window is painted from. `chartWindow` is the window the *newest read*
// started, and a reload rebuilds it from a fresh clock before its read settles —
// after local midnight the two name different days, and a failed read would
// otherwise relabel the bars it retained with a window they do not cover. The
// label follows the series, never the read; the read's own window still names the
// loading copy, which paints only with no series on screen.
let seriesSpan = null;
// The ms window the applied series was built for — the span pass's window
// (#210): the summary prices exactly the window its points and sessions were
// read for, never the window a newer, failed read names. Set with the series
// in applyHistory and cleared with it.
let seriesWindowMs = null;
// The sessions list's whole view state — page one of the recent list or of a
// browsed month, plus every page appended since. Kept as one object because
// the paging rules (accumulate, adopt a view, conclude exhaustion) belong to
// `nextSessionsView`, which maps one settled read onto the next view.
let sessionsView = emptySessionsView();
// Every sessions read takes a sequence number, like the chart's: a month
// switch, a refresh and a "show more" can supersede each other, and only the
// newest read may paint. `sessionsBusy` marks a read in flight so the
// "show more" control cannot stack a second page onto one already loading.
let sessionsSeq = 0;
let sessionsBusy = false;
// Latest settled read per section: idle | loading | fresh | empty | cached |
// offline | error | no-intraday. Tracked separately so one section's outcome
// never speaks for the other, and so freshness is never inferred from how much
// data is on screen.
let historyState = 'idle';
// Session spans and daily meters are applied together for the viewed window.
let periodSessions = [];
let periodMeters = null;
// The latest status/current snapshot pushed by the app's listener (#126) — the
// input the live contribution prices today's bucket from, kept beside the
// period payload so either input may land first: the contribution is decided
// against the merged state at render time, never at arrival time.
let liveStatus = null;
let serverStatus = null;
// Trigger               | Read (one flight, coalesced)        | Clear invalidation
// Online server stop    | Visible charged or past days      | Same revision, server marker:
// Server Pi-day advance | Visible days passed by the Pi     | D < captured Pi date, closed_at,
// Activation            | Eligible days, join existing read | matching closed kWh, not reopened.
// Cache-only delivery   | None                              | Never.
// A miss waits for another eligible trigger; there is no timer.
// Legacy status has no Pi date: use observed overlap and wait for an online stop.
const RECHECK_DELAYS_MS = [0, 10 * 60_000, 20 * 60_000, 40 * 60_000];
const invalidatedDates = new Map();
const pendingRecheck = new Set();
let invalidationRevision = 0;
// Today's daily total, kept separately because a day with no hourly buckets has
// a real total the series cannot carry (the chart refuses to draw it as zeros).
let dayTotal = null;
// Whether the payload currently on screen came from an answer the server gave
// (fresh/empty). Cached, offline, and failed reads never set it.
let historyServer = false;
let barEls = [];
let generation = 0;
let scrubbing = false;
let scrubPointer = null;

// ---------- summary + chart costing ----------

// Expose the pricing functions used by the History test harness.
export {
  meterAdjustmentLabel,
  periodCostSpans,
  rangeWindow,
  sessionBucketCost,
  seriesWindowUncovered,
  windowCostSummary,
} from '../cost.js';

// Merge the live contribution before pricing either the window or its buckets.
function pricingSpans() {
  return periodCostSpans(
    liveStatus,
    periodSessions,
    settings,
    series.some((point) => point.isCurrent),
    seriesWindowMs,
  );
}

function pricingMeters() {
  // A cached status cannot establish which day the bridge is currently on.
  if (!periodMeters || liveStatus?.fromCache) return undefined;
  const localDate = liveStatus?.local_date;
  return {
    ...periodMeters,
    localDate,
    liveSpan: localDate ? null : liveSessionSpan(liveStatus),
    invalidatedDates,
  };
}

function summaryCostLabel(summary, markProvisional = true) {
  if (summary?.cost == null) return null;
  const cost = fmtMoney(summary.cost, settings.currency);
  return markProvisional && summary.provisional ? `${cost} (provisional)` : cost;
}

// Hour bars price timed meter buckets; day and month bars price spans and
// reconcile only settled meters.
function seriesCost(point) {
  if (!hasRateSchedule(settings)) return aggregateCostLabel(point.kwh, settings);
  if (currentPeriod().bucket === 'hour') {
    const cost = hourCost(point.dayId, point.id, point.kwh, settings);
    return cost == null ? null : fmtMoney(cost, settings.currency);
  }
  return summaryCostLabel(bucketTotals(point));
}

// Cache each bucket’s cost for both the chart and the selection readout.
let attribution = null;

function bucketTotals(point) {
  if (
    !attribution ||
    attribution.series !== series ||
    attribution.sessions !== periodSessions ||
    attribution.settings !== settings ||
    attribution.status !== liveStatus
  ) {
    attribution = {
      series,
      sessions: periodSessions,
      settings,
      status: liveStatus,
      spans: pricingSpans(),
      meters: pricingMeters(),
      buckets: new Map(),
    };
  }
  if (!attribution.buckets.has(point.id)) {
    attribution.buckets.set(
      point.id,
      sessionBucketCost(attribution.spans, point.id, point.kwh, settings, attribution.meters),
    );
  }
  return attribution.buckets.get(point.id);
}

// ---------- summary + chart ----------

// A saved plan with any instant no rate row covers advertises it on History:
// such an instant costs the stored flat rate (#188) — 0.00 only when no
// finite flat rate is stored. Kept as a pure predicate so the wiring is
// testable without a DOM.
export function showPlanBanner(data) {
  const normalized = costSettings(data);
  return hasRateSchedule(normalized) && planHasUnpriced(normalized.rates);
}

function renderPlanBanner() {
  const banner = $('history-plan-banner');
  if (!banner) return;
  banner.hidden = !showPlanBanner(settings);
  if (banner.hidden) return;
  // The banner names a coverage gap, not only under-pricing, so it keeps
  // appearing while a finite flat fallback prices the gap (#188) — but then the
  // copy must say that price instead of claiming 0.00. Only a missing fallback
  // keeps the 0.00 wording.
  setText(
    $('history-plan-banner-text'),
    settings.rate != null
      ? `Some dates or hours fall outside every season window and are priced at your flat rate ${fmtRate(settings.rate, settings.currency)}.`
      : 'Some dates or hours have no price and are shown at 0.00.',
  );
}

// The per-window rate-scope flag (#193): the plan banner above speaks for the
// whole saved plan — it fires on any gap anywhere — while this line speaks for
// the window on screen only. A season that expired mid-month makes a November
// week partly flat-priced (the line names the fallback) while a July week of
// the same plan is fully row-priced (no line), and a flat-only plan never
// flags. The predicate is pure (seriesWindowUncovered, js/cost.js) over the
// series' own bucket windows — exactly the spans the period's figures price —
// so the sentence's "this week/month/year/day" names the same window the
// summary does. The settled meter adjustment, if any, has its own line under
// the figure; this note adds a separate sentence beneath the card.
function renderWindowNote() {
  const note = $('history-window-note');
  if (!note) return;
  const uncovered = seriesWindowUncovered(series, currentPeriod().bucket, settings);
  note.hidden = !uncovered;
  if (note.hidden) return;
  // The #192 copy rule: name the stored flat rate while one is finite; only a
  // missing fallback keeps the 0.00 sentence.
  const unit = currentPeriod().unit;
  setText(
    note,
    settings.rate != null
      ? `Part of this ${unit} prices at your flat rate ${fmtRate(settings.rate, settings.currency)}.`
      : `Part of this ${unit} has no price and is shown at 0.00.`,
  );
}

function currentPeriod() {
  return periodById(periodId);
}

function periodHeading(descriptor) {
  return descriptor.noun.charAt(0).toUpperCase() + descriptor.noun.slice(1);
}

// The chart heading, summary label and SVG label name the selected period's
// calendar unit; the segment control is static markup, so the period copy is
// applied here instead of being duplicated across the markup. Every one of those
// strings comes from the descriptor's copy(span) — the window the chart is
// actually drawing — so a paged window is named by its own month, week, year or
// date ("September 2026", "Mon 5 – Sun 11 Oct 2026") and never by the window the
// clock happens to be in.
function paintPeriodCopy() {
  const descriptor = currentPeriod();
  const span = currentSpan();
  const copy = descriptor.copy(span);
  setText($('chart-heading'), periodHeading(descriptor));
  setText($('history-total-label'), span.label);
  // One sentence for every unit and every offset, in the span's prose register —
  // the same register the SVG label beside it reads. A bare label plus "summary"
  // would glue a hard-spaced date range ("Mon 5 – Sun 11 Oct 2026 summary") where
  // only a month or year noun reads.
  $('history-summary').setAttribute('aria-label', `Energy summary for ${span.phrase}`);
  $('history-chart').setAttribute('aria-label', copy.chartLabel);
  paintPagingControls(descriptor);
}

// The description of the window on screen. The series owns it whenever there is
// one: a read for a different window (a reload that re-anchored at the new local
// date) may not relabel bars it did not produce, so the label keeps naming the
// window those bars were read for. With no series the window being read is the
// honest one — the loading, empty, offline and error copy all name what was
// asked for. Before the first read (and after a reset) there is no window at all,
// so the default view's wording is the honest one — the same strings the read at
// offset 0 would paint. Both ends of that fallback span come from one clock read:
// two `new Date()` calls could straddle local midnight and name two different
// days.
function currentSpan() {
  if (seriesSpan) return seriesSpan;
  if (chartWindow) return chartWindow.span;
  const now = new Date();
  return periodSpan(currentPeriod(), now, now);
}

// "Previous week" / "Next month": the calendar unit the period pages by, so the
// accessible name says what activating the control does.
function pagingName(descriptor, direction) {
  return `${direction} ${descriptor.unit}`;
}

// Next is offered only while a past window is shown: offset 0 is the present and
// no window beyond it exists.
function paintPagingControls(descriptor) {
  const prev = $('chart-prev');
  const next = $('chart-next');
  if (prev) prev.setAttribute('aria-label', pagingName(descriptor, 'Previous'));
  if (!next) return;
  next.setAttribute('aria-label', pagingName(descriptor, 'Next'));
  // A control that disables itself while focused drops the focus to <body> — the
  // next Tab then restarts at the top of the page — so paging back to the
  // present hands it on to the only move left. Disabled controls are not
  // focusable, which is why the destination is Previous rather than itself.
  const handoff = periodOffset === 0 && document.activeElement === next;
  next.disabled = periodOffset === 0;
  if (handoff && prev) prev.focus({ preventScroll: true });
}

function periodButtons() {
  return [...document.querySelectorAll('#period-switch [data-period]')];
}

// Roving tabindex, like the rate-mode control: one stop for the whole group.
function paintPeriodSwitch() {
  for (const button of periodButtons()) {
    const selected = button.dataset.period === periodId;
    button.setAttribute('aria-checked', String(selected));
    button.tabIndex = selected ? 0 : -1;
  }
}

function renderSummary() {
  renderPlanBanner();
  renderWindowNote();
  const isDay = currentPeriod().source === 'day';
  const summary =
    hasRateSchedule(settings) && series.length && seriesWindowMs
      ? windowCostSummary(
          pricingSpans(),
          seriesWindowMs,
          isDay ? dayTotal : sumSeries(series),
          settings,
          pricingMeters(),
        )
      : null;
  const total = summary
    ? summary.recordedWh / 1000
    : historyState === 'no-intraday' && dayTotal != null
      ? dayTotal
      : series.length
        ? sumSeries(series)
        : null;
  if (total == null) {
    setText($('history-total'), '—');
    $('history-cost-cell').hidden = true;
    // The rate-scope note names the pricing of figures this branch removes, so
    // it hides with them (the same rule the no-data branch at the offline
    // return applies): a note beside — would describe a figure the summary does
    // not show — the "shown at 0.00" wording literally so.
    $('history-window-note').hidden = true;
    $('history-cost-coverage').hidden = true;
    setText($('history-cost-coverage'), '');
    $('history-summary').classList.add('solo');
    return;
  }
  setText($('history-total'), fmtK(total));
  const cost = summary ? summaryCostLabel(summary, isDay) : aggregateCostLabel(total, settings);
  const disclosure = meterAdjustmentLabel(summary, settings?.currency);
  if (summary && !cost) $('history-window-note').hidden = true;
  $('history-cost-cell').hidden = !cost;
  $('history-summary').classList.toggle('solo', !cost);
  setText($('history-cost'), cost || '');
  $('history-cost-coverage').hidden = !(cost && disclosure);
  setText($('history-cost-coverage'), disclosure || '');
  $('history-cost-coverage').title = disclosure
    ? 'Uses the period’s blended rate for the meter difference; it does not estimate when the energy was drawn.'
    : '';
}

// The chart's hint names only what the state on screen can do — two dimensions,
// one source. The selection keys need bars to move through; and the paging
// register depends on the window shown: at the present, Next is disabled and
// PageDown is deliberately not consumed (it scrolls the page), so neither is
// advertised, while a paged window offers both directions.
const CHART_HINT = {
  bars: {
    present: 'Tap or ← → · PageUp pages back',
    paged: 'Tap or ← → · PageUp/PageDown pages',
  },
  paging: {
    present: 'Use ‹ or PageUp to page back',
    paged: 'Use ‹ › or PageUp/PageDown to page',
  },
};

function paintChartHint(barsDrawn) {
  const register = periodOffset === 0 ? 'present' : 'paged';
  setText($('chart-hint'), (barsDrawn ? CHART_HINT.bars : CHART_HINT.paging)[register]);
}

function showChartEmpty(title, line) {
  $('history-chart').setAttribute('hidden', '');
  // With no bars there is nothing to tap or arrow through: the hint keeps the
  // pager it does offer and drops the selection clause.
  paintChartHint(false);
  // The head is never hidden: the paging controls live in it, and an empty window
  // is still a window the owner has to be able to page out of. Its readout
  // describes a bar that is no longer drawn, so it returns to its initial
  // "nothing selected" state instead of naming the previous window.
  setText($('chart-day'), '—');
  setText($('chart-kwh'), '—');
  $('chart-cost').hidden = true;
  setText($('chart-cost'), '');
  $('chart-empty').hidden = false;
  // A hidden chart must not keep another period's points in the DOM; the next
  // paint rebuilds them from the selected range.
  $('chart-bars').replaceChildren();
  barEls = [];
  setText($('chart-empty-title'), title);
  setText($('chart-empty-line'), line);
}

function renderChart() {
  const svg = $('history-chart');
  const bars = $('chart-bars');
  bars.replaceChildren();
  bars.append(
    svgEl('line', {
      class: 'chart-base',
      x1: '0',
      y1: String(BASE),
      x2: String(VIEW_W),
      y2: String(BASE),
    }),
  );
  // Geometry follows the series: every rendered bucket fills the viewBox, so a
  // 7-bar week, a 28–31-bar month, a part-year's 10 months and 24 hours all use
  // the full width and the hit test has no dead slots. The slot width is the one
  // thing a variable-length period costs, and it is derived here.
  const slot = VIEW_W / Math.max(1, series.length);
  const barW = slot * BAR_RATIO;
  // The screen resolves each bar's inputs — the period's bucket kind, the
  // resolved cost label, the kWh the bar prints and the series maximum over
  // those printed figures; the chart module owns the geometry.
  const bucket = currentPeriod().bucket;
  const max = maxSeries(series);
  barEls = series.map((point, index) => {
    const group = buildBar(point, index, slot, barW, {
      bucket,
      cost: seriesCost(point),
      kwh: point.kwh,
      max,
    });
    bars.append(group);
    return group;
  });
  svg.removeAttribute('hidden');
  $('chart-empty').hidden = true;
  paintChartHint(true);
  const index = Math.max(
    0,
    series.findIndex((point) => point.id === selectedId),
  );
  selectedId = series[index] ? series[index].id : null;
  paintSelection(index);
}

function paintSelection(index) {
  if (!series.length) return;
  const descriptor = currentPeriod();
  const x = Math.max(0, Math.min(series.length - 1, index));
  const point = series[x];
  selectedId = point.id;
  // The readout uses the drawn bar's two inputs: its recorded kWh and the
  // separately calculated bucket cost.
  const cost = seriesCost(point);
  // The Day period names the selected hour's span; every other period names its
  // bucket (a day or a month). "Today ·" prefixes only a day bucket that the
  // clock marks current — the bucket containing today, in the window that is
  // being drawn — so a paged window and a Year's month bucket never claim it.
  const label = descriptor.bucket === 'hour' ? hourRange(point.id) : point.label;
  const prefix = descriptor.bucket === 'day' && point.isCurrent ? 'Today · ' : '';
  setText($('chart-day'), `${prefix}${label}`);
  setText($('chart-kwh'), fmtK(point.kwh));
  $('chart-cost').hidden = !cost;
  setText($('chart-cost'), cost || '');
  barEls.forEach((bar, i) => {
    const selected = i === x;
    bar.classList.toggle('selected', selected);
    bar.setAttribute('tabindex', selected ? '0' : '-1');
    if (selected) bar.setAttribute('aria-current', 'true');
    else bar.removeAttribute('aria-current');
  });
}

function selectIndex(index, { focus = false } = {}) {
  paintSelection(index);
  const target = barEls[Math.max(0, Math.min(series.length - 1, index))];
  if (focus && target) target.focus({ preventScroll: true });
}

// Focus continuity across a read: the loading paint removes the bars, so the bar
// that held the focus is gone long before the new window is drawn. A caller that
// repaints under a keyboard user hands the focus back here — to the bar the new
// window selected, or to the pager when it drew none — so the paging keys stay
// deliverable and the focus never comes to rest on <body>, where PageUp/PageDown
// scroll the page instead of paging.
function chartHasFocus() {
  return $('history-chart').contains(document.activeElement);
}

function focusChart() {
  const index = series.findIndex((point) => point.id === selectedId);
  const target = barEls[index] || $('chart-prev');
  if (target) target.focus({ preventScroll: true });
}

// True from the moment a read parks the focus on the pager until the repaint that
// hands it back. It is screen state, not a per-read snapshot: a read superseded
// before it settles must not lose the reservation (the read that supersedes it
// starts with the bars already gone, so it would capture nothing), and only the
// repaint that lands may consume it. Both read paths paint and release under their
// own sequence guard, so a superseded read — a paged read or a reload — leaves the
// reservation to the read that superseded it, and that newest read always owns the
// settle focus however many reads it superseded.
let chartFocusReserved = false;

// Reserve the chart's focus before a paint that removes the focused bar: the bar
// is about to leave the document, so the focus moves to Previous first — a control
// the always-visible head renders, that is never disabled, and that lives inside
// #chart-card where the paging keys are bound. A press arriving *during* the read
// (a double tap, or every key-repeat event of a held key) therefore still pages
// instead of scrolling the viewport from <body>.
function parkChartFocus() {
  const prev = $('chart-prev');
  if (!prev || !chartHasFocus()) return;
  chartFocusReserved = true;
  prev.focus({ preventScroll: true });
}

// Hand the reserved focus to the window that just landed. Skipped when the reader
// has since tabbed or clicked elsewhere: the reservation only starts from the
// pager this interaction parked the focus on, so nobody is yanked back into the
// chart from a control they moved to themselves.
function releaseChartFocus() {
  if (!chartFocusReserved) return;
  chartFocusReserved = false;
  const at = document.activeElement;
  if (at === $('chart-prev') || chartHasFocus()) focusChart();
}

const OFFLINE_TITLE = "You're offline — history isn't available.";
const NO_HISTORY_COPY = {
  title: 'No history yet',
  line: 'Daily totals appear once the charger logs a day.',
};

function setHistoryNote(text) {
  const note = $('history-state');
  if (!note) return;
  note.hidden = !text;
  setText(note, text);
}

// A section note always describes the last read, never the points on screen.
function historyNote(view) {
  if (!view.stale) return '';
  const noun = currentPeriod().noun;
  if (historyState === 'cached') return `Showing cached ${noun} — reconnect to refresh.`;
  if (historyState === 'offline') return `You're offline — showing the last ${noun} loaded.`;
  return `Couldn't refresh ${noun} — showing the last values loaded.`;
}

function renderHistory() {
  const descriptor = currentPeriod();
  paintPeriodCopy();
  const copy = descriptor.copy(currentSpan());
  const hasData = historyServer && sumSeries(series) > 0;
  const view = sectionView(historyState, hasData);
  if (historyState === 'loading' && !series.length) {
    renderSummary();
    showChartEmpty(`Loading ${descriptor.noun}…`, copy.loadingLine);
    setHistoryNote('');
    return;
  }
  if (historyState === 'no-intraday') {
    // Missing hourly detail does not hide the day meter or its available cost.
    renderSummary();
    showChartEmpty(copy.noIntradayTitle, copy.noIntradayLine);
    setHistoryNote('');
    return;
  }
  if (!view.showData) {
    // Nothing current to draw: never paint zeroes for a read that did not reach
    // the server, or a cache miss would read as "no energy recorded". A day with
    // a total but no hourly buckets is a message for the same reason — its hours
    // were never recorded and must not be drawn as 24 empty bars.
    setText($('history-total'), '—');
    $('history-cost-cell').hidden = true;
    $('history-window-note').hidden = true;
    $('history-cost-coverage').hidden = true;
    setText($('history-cost-coverage'), '');
    $('history-summary').classList.add('solo');
    // The rescue line names the window the next Refresh will load, which is the
    // one this render is reporting: a series the server answered with nothing
    // draws no bars, so a failed re-entry over it has no drawn window to defend
    // and must not send the owner back to the superseded dates (see currentSpan
    // for the label, which still names what that read covered).
    const offlineLine = chartWindow
      ? descriptor.copy(chartWindow.span).offlineLine
      : copy.offlineLine;
    const message =
      historyState === 'offline'
        ? { title: OFFLINE_TITLE, line: offlineLine }
        : historyState === 'error'
          ? {
              title: `Couldn't load ${descriptor.noun}.`,
              line: 'Check your connection and refresh.',
            }
          : NO_HISTORY_COPY;
    showChartEmpty(message.title, message.line);
    setHistoryNote('');
    return;
  }
  renderSummary();
  if (view.claimEmpty || (sumSeries(series) === 0 && !view.stale)) {
    // Zero days inside a rendered period are real zero-height bars; only a read
    // that found nothing in the whole range uses the empty panel.
    showChartEmpty(copy.emptyTitle, copy.emptyLine);
  } else {
    renderChart();
  }
  setHistoryNote(historyNote(view));
}

function indexAt(clientX) {
  return chartIndexAt(clientX, $('history-chart').getBoundingClientRect(), series.length);
}

// ---------- sessions ----------

function toDate(value) {
  if (value && typeof value.toDate === 'function') return value.toDate();
  if (typeof value === 'number') return new Date(value);
  return null;
}

function renderSession(item) {
  const li = el('li', 'session');
  const started = toDate(item.started_at);
  const when = el('div', 'session-when');
  if (started) {
    const date = el('span', 'session-date', dayLabel(dayId(started)));
    const time = el('span', 'session-time');
    time.textContent = started.toLocaleTimeString('en-GB', {
      hour: '2-digit',
      minute: '2-digit',
    });
    when.append(date, time);
  } else {
    when.append(el('span', 'session-date', 'Date unknown'));
  }

  const what = el('div', 'session-what');
  const wh = toNumber(item.wh);
  const kwh = Number.isFinite(wh) ? wh / 1000 : null;
  what.append(el('span', 'session-kwh', kwh == null ? '— kWh' : `${fmtK(kwh)} kWh`));
  const meta = el('span', 'session-meta');
  const duration = formatDuration(item.elapsed);
  meta.textContent = duration === '—' ? '—' : `${duration} h`;
  const cost = sessionCostLabel(item, settings);
  if (cost) {
    const dot = el('span', 'session-dot', '·');
    dot.setAttribute('aria-hidden', 'true');
    meta.append(dot, el('span', 'session-cost', cost));
  }
  what.append(meta);
  li.append(when, what);
  return li;
}

// ---------- sessions view (pure) ----------

// The sessions paging model lives in js/history.js beside its read-state
// helpers; re-exported here so the screen's harness keeps its import path.
export { mergeSessions, nextSessionsView, sessionsControls } from '../history.js';

// A month id's half-open [start, end) range: Date values convert to the
// Timestamps `started_at` stores, and the filter rides the orderBy's automatic
// single-field index. Null (the recent view) reads the unfiltered newest page.
export function monthRange(month) {
  if (!month) return null;
  const [year, index] = month.split('-').map(Number);
  return { start: new Date(year, index - 1, 1), end: new Date(year, index, 1) };
}

// 'YYYY-MM' from the month picker, or null when it is empty or holds something
// the native control would not have produced (a browser without it falls back
// to a text input). An unparsable value reads the recent view rather than
// firing a query with garbage bounds.
function pickedMonth() {
  const input = $('sessions-month');
  const value = input && typeof input.value === 'string' ? input.value : '';
  return /^\d{4}-\d{2}$/.test(value) ? value : null;
}

function sessionsMessage() {
  if (sessionsView.state === 'loading') {
    // The picker names the read being started; the view still holds the
    // previous month until the first page lands, so the copy must not read it.
    return pickedMonth() ? 'Loading sessions…' : 'Loading recent sessions…';
  }
  if (sessionsView.state === 'offline') return "You're offline — sessions aren't available.";
  if (sessionsView.state === 'error') {
    // View-agnostic: a failed month switch keeps the previous view's list, so
    // the message must not promise which read failed.
    return "Couldn't load sessions. Check your connection and refresh.";
  }
  return sessionsView.month
    ? 'No sessions recorded in this month.'
    : 'No completed sessions yet. They appear after a car unplugs.';
}

function sessionsNote() {
  if (sessionsView.state === 'cached') return 'Showing cached sessions — reconnect to refresh.';
  if (sessionsView.state === 'offline') return "You're offline — showing the last sessions loaded.";
  return "Couldn't refresh sessions — showing the last list loaded.";
}

function renderSessions() {
  const list = $('sessions-list');
  const state = $('sessions-state');
  list.replaceChildren();
  setText(
    $('sessions-count'),
    sessionsView.sessions.length
      ? `${sessionsView.sessions.length} session${sessionsView.sessions.length === 1 ? '' : 's'}`
      : '',
  );
  const controls = sessionsControls(sessionsView);
  const more = $('sessions-more');
  if (more) {
    more.hidden = !controls.more;
    more.disabled = sessionsBusy;
  }
  // Rows exist, whatever their provenance: an offline or failed read keeps a
  // cached view's list on screen (with its stale note) instead of hiding it
  // beside a still-painted count.
  const hasData = sessionsView.sessions.length > 0;
  const view = sectionView(sessionsView.state, hasData);
  if (sessionsView.state === 'empty' || !view.showData) {
    list.hidden = true;
    state.hidden = false;
    state.className = sessionsView.state === 'error' ? 'section-state err' : 'section-state';
    setText(state, sessionsMessage());
    return;
  }
  const note = view.stale ? sessionsNote() : '';
  state.hidden = !note;
  state.className = 'section-state';
  setText(state, note);
  list.hidden = false;
  for (const item of sessionsView.sessions) list.append(renderSession(item));
}

// ---------- loading ----------

function setRefreshBusy(busy) {
  const btn = $('history-refresh');
  btn.disabled = busy;
  setText(btn, busy ? 'Refreshing…' : 'Refresh');
  $('panel-history').setAttribute('aria-busy', String(busy));
}

function setFeedback(text, kind) {
  const fb = $('history-feedback');
  fb.className = `feedback${kind ? ` ${kind}` : ''}`;
  setText(fb, text);
}

// Page-level feedback only reports work in progress or a fully successful
// refresh. Offline/cached/error outcomes are section-specific and are reported
// beside the section they belong to, so a mixed refresh never speaks for both.
function renderLoadFeedback() {
  const answered = (state) => state === 'fresh' || state === 'empty';
  if (!answered(historyState) || !answered(sessionsView.state)) {
    setFeedback('', '');
    return;
  }
  const stamp = new Date().toLocaleTimeString('en-GB', {
    hour: '2-digit',
    minute: '2-digit',
  });
  setFeedback(`Updated ${stamp}.`, 'ok');
}

function windowStale() {
  // The day the window was anchored to, never the day its range ends: a paged
  // window's endId is a past date, so comparing that would make every read
  // permanently stale and re-enter it in a loop.
  return !chartWindow || chartWindow.anchorDay !== dayId(new Date());
}

function historyVisible() {
  return active && !$('panel-history').hidden;
}

function requestHistory(full = false) {
  // The latest window owns the chart. Retain any queued request to refresh
  // the sessions list as well, even if the user pages before it starts.
  full ||= queuedHistory?.full ?? false;
  queuedHistory?.resolve();
  const request = { full, seq: ++historySeq };
  const done = new Promise((resolve, reject) => Object.assign(request, { resolve, reject }));
  queuedHistory = request;
  if (!full) preparePeriod();
  drainHistory();
  return done;
}

function drainHistory() {
  if (historyFlight) return false;
  if (!queuedHistory) {
    if (!historyVisible()) return false;
    // A read crossing browser midnight still owes the new display window,
    // independently of the bridge-date gate used for settlement.
    if (chartWindow && windowStale()) {
      requestHistory(true);
      return true;
    }
    const bounds = buildWindow(currentPeriod(), new Date()).bounds;
    if (
      !canRecheck() ||
      ![...pendingRecheck].some((id) => invalidatedDates.has(id) && inWindow(id, bounds))
    ) {
      return false;
    }
    requestHistory();
    return true;
  }
  const request = queuedHistory;
  queuedHistory = null;
  historyFlight = request;
  const descriptor = currentPeriod();
  const now = new Date();
  const readWindow = buildWindow(descriptor, now);
  chartWindow = readWindow;
  const observation = historyObservation();
  if (canRecheck()) {
    for (const id of pendingRecheck) {
      if (!inWindow(id, readWindow.bounds)) continue;
      pendingRecheck.delete(id);
      const day = invalidatedDates.get(id);
      const past = Boolean(observation.localDate && id < observation.localDate);
      const attempts = (retryFor(day, past)?.attempts ?? 0) + 1;
      day.retry = {
        past,
        attempts,
        nextAt: +now + (RECHECK_DELAYS_MS[attempts - 1] ?? Infinity),
      };
    }
  }
  const read = request.full ? loadAll : readHistory;
  read(request.seq, descriptor, now, readWindow, observation).then(
    () => finishHistory(request),
    (error) => finishHistory(request, error),
  );
  return true;
}

function finishHistory(request, error) {
  if (error) request.reject(error);
  else request.resolve();
  if (historyFlight !== request) return;
  historyFlight = null;
  drainHistory();
}

// The window the selected period is paged to. `now` is captured once per read,
// and the anchor, the bounds, the span wording and the midnight check all come
// from it: the anchor decides which window is drawn, `now` decides which bucket
// (if any) is current. Every bit of window arithmetic happens in js/history.js.
function buildWindow(descriptor, now) {
  const anchor = periodAnchor(descriptor, periodOffset, now);
  return {
    anchor,
    bounds: periodBounds(descriptor, anchor, now),
    span: periodSpan(descriptor, anchor, now),
    anchorDay: dayId(now),
  };
}

// The store reads behind one period: a single day or range plus its session
// archive. The screen harness substitutes these reads to drive successful
// payloads and control when they arrive without binding Firestore.
export const periodReads = {
  day: (day) => fetchHistoryDay(day),
  range: (startId, endId) => fetchHistory(startId, endId),
  sessions: fetchSessionsInRange,
};

// The selected period's read, chosen by the descriptor: the Day period reads its
// one document, every other period its contiguous day-id range. Both resolve to
// the input applyHistory classifies, so no caller special-cases a period id.
function fetchPeriod(descriptor, bounds) {
  return descriptor.source === 'day'
    ? periodReads.day(bounds.endId)
    : periodReads.range(bounds.startId, bounds.endId);
}

// The period's session archive read, the $ counterpart of fetchPeriod (#123,
// #210): every session overlapping the range — the Day period's included,
// because its summary prices the same session basis every period does; its
// hour bars alone price the day document's own buckets (display). A rejected
// range read settles empty in the callers' allSettled. Keep provenance beside
// the docs: cached archive data can price spans but cannot confirm recovery.
export function fetchPeriodSessions(bounds, readRange = periodReads.sessions) {
  const range = sessionsRange(bounds);
  return range ? readRange(range) : Promise.resolve({ docs: [], fromCache: false });
}

// Apply one settled history read. A failed read and an offline cache miss set
// the state only: points already on screen must never be relabelled as the newly
// selected period. `sessions` is the same read's session payload and is applied
// with the points it prices — the previous period's sessions must never price
// this one's bars. `anchor` is the window the read was built for and `now` the
// clock it was captured at (defaulting to the anchor, the pre-paging shape): the
// series marks a current bucket only when its window contains now, so a paged
// window marks none. Exported for the fetch→apply test harness.
export function applyHistory(
  descriptor,
  result,
  failure,
  anchor,
  sessions = [],
  now = anchor,
  observation = historyObservation(),
) {
  const day = descriptor.source === 'day';
  if (result) historyState = day ? hourReadState(result) : historyReadState(result);
  else historyState = day ? hourReadFailure(failure) : 'error';
  if (historyState === 'offline' || historyState === 'error') return;
  // A Day read's payload is the day document itself; a range read's is its list
  // of daily documents.
  periodSessions = Array.isArray(sessions) ? sessions : [];
  series = periodSeries(descriptor, day ? result : result.docs, anchor, now);
  // The window these points were built for — the only place a series acquires the
  // window it is labelled by (see seriesSpan), and the one the span pass prices
  // (see seriesWindowMs).
  seriesSpan = periodSpan(descriptor, anchor, now);
  const bounds = periodBounds(descriptor, anchor, now);
  seriesWindowMs = rangeWindow(bounds.startId, bounds.endId);
  const kwh = Number(result.kwh);
  dayTotal = day && Number.isFinite(kwh) && kwh > 0 ? kwh : null;
  historyServer = historyState === 'fresh' || historyState === 'empty';
  // A cached marker may have been invalidated by a later write.
  periodMeters = result.fromCache
    ? null
    : { days: day ? (result.exists ? [result] : []) : result.docs };
  applyMeterCloses(periodMeters?.days ?? [], observation, sessions);
  if (!series.some((point) => point.id === selectedId)) {
    // Prefer the slot the series marks as current (today, this month, the hour
    // in progress), else the newest slot — which is what a paged window, whose
    // buckets are all in the past, lands on.
    const current = series.findIndex((point) => point.isCurrent);
    selectedId = series.length ? series[current >= 0 ? current : series.length - 1].id : null;
  }
}

// A period switch re-reads history only: the sessions list keeps its own read.
// The chart is cleared before the read, so a cache miss shows that period's
// offline copy instead of the previous range's bars.
function preparePeriod() {
  chartWindow = buildWindow(currentPeriod(), new Date());
  // A paging keystroke arrives with the focus on a bar, and the loading paint
  // below removes it; the pager holds the focus until the settled window hands it
  // back (see releaseChartFocus).
  parkChartFocus();
  series = [];
  selectedId = null;
  dayTotal = null;
  periodSessions = [];
  periodMeters = null;
  historyServer = false;
  // The previous window's series leaves with its span and its pricing window:
  // the new read's own window names the loading copy, and a failed read falls
  // back to its panel.
  seriesSpan = null;
  seriesWindowMs = null;
  historyState = 'loading';
  renderHistory();
}

async function readHistory(seq, descriptor, now, readWindow, observation) {
  const { bounds } = readWindow;
  // The session read is a sibling: a failure hides cost, not meter readings.
  const [hist, sess] = await Promise.allSettled([
    fetchPeriod(descriptor, bounds),
    fetchPeriodSessions(bounds),
  ]);
  if (seq !== historySeq) return;
  applyHistory(
    descriptor,
    hist.status === 'fulfilled' ? hist.value : null,
    hist.status === 'rejected' ? hist.reason : null,
    readWindow.anchor,
    sess.value?.docs,
    now,
    { ...observation, archiveServer: sess.status === 'fulfilled' && !sess.value.fromCache },
  );
  renderHistory();
  releaseChartFocus();
}

async function switchPeriod(id) {
  const next = periodById(id);
  if (!next || next.id === periodId) return;
  periodId = next.id;
  // A Week offset of 4 has no meaning as a Month offset, so a switch returns to
  // the default view.
  periodOffset = 0;
  paintPeriodSwitch();
  await requestHistory();
}

// Page the window by one calendar unit: +1 goes back in time, -1 toward the
// present. Offset 0 is the current unit, so Next cannot advance past it (and the
// control is disabled there); no window beyond the present is reachable.
async function pageBy(step) {
  const next = Math.max(0, periodOffset + step);
  if (next === periodOffset) return;
  periodOffset = next;
  await requestHistory();
}

// Page one of the view the picker names (a month, or the recent list when it
// is cleared): the previous view keeps the screen until this read lands, and a
// failed read leaves it there for a retry. Refresh, a month pick and the
// Recent reset all funnel through here.
async function readSessionsFirstPage() {
  const seq = ++sessionsSeq;
  const gen = generation;
  const month = pickedMonth();
  sessionsBusy = true;
  // The list on screen still belongs to the previous view; the loading state
  // only says a new one is being fetched, and a failure brings the old list
  // back with the error note beside it.
  sessionsView = { ...sessionsView, state: 'loading' };
  renderSessions();
  let read = null;
  try {
    read = await fetchSessions({ range: monthRange(month) });
  } catch {
    read = null;
  }
  if (gen !== generation || seq !== sessionsSeq) return;
  sessionsBusy = false;
  sessionsView = nextSessionsView(sessionsView, read, { kind: 'first', month });
  renderSessions();
}

// The next page of the rendered view, continued after its cursor: appended
// without duplicates, and a failed page keeps the list and the control for a
// retry.
async function loadMoreSessions() {
  if (sessionsBusy || historyFlight?.full) return;
  const seq = ++sessionsSeq;
  const gen = generation;
  sessionsBusy = true;
  renderSessions();
  let read = null;
  try {
    read = await fetchSessions({
      after: sessionsView.cursor,
      range: monthRange(sessionsView.month),
    });
  } catch {
    read = null;
  }
  if (gen !== generation || seq !== sessionsSeq) return;
  sessionsBusy = false;
  sessionsView = nextSessionsView(sessionsView, read, { kind: 'more' });
  renderSessions();
}

async function loadAll(seq, descriptor, now, readWindow, observation) {
  loaded = true;
  const gen = generation;
  // The same focus continuity a paged read keeps: this reload can land under a
  // keyboard user (the midnight re-entry a paged read triggers), and its repaint
  // must not leave the focus on <body>.
  parkChartFocus();
  const first = historyState === 'idle' && sessionsView.state === 'idle';
  if (first) {
    historyState = 'loading';
    sessionsView = { ...sessionsView, state: 'loading' };
    renderHistory();
    renderSessions();
  }
  setRefreshBusy(true);
  setFeedback('Refreshing…');
  // The sessions read takes its own sequence: a month pick or a "show more"
  // during the refresh supersedes this page, and this page supersedes theirs.
  const sessSeq = ++sessionsSeq;
  sessionsBusy = true;
  const { bounds } = readWindow;
  // Refresh re-reads the current view's first page — the month the picker
  // names, or the recent list when none is picked — beside the period's own
  // day documents and overlapping sessions.
  const month = pickedMonth();
  const [hist, sess, periodSess] = await Promise.allSettled([
    fetchPeriod(descriptor, bounds),
    fetchSessions({ range: monthRange(month) }),
    fetchPeriodSessions(bounds),
  ]);
  // Signed out (or reset) while the reads were in flight.
  if (gen !== generation) return;

  setRefreshBusy(false);
  // A queued period change owns the chart and its parked focus, even when
  // this refresh still owns the sessions list and refresh control.
  if (seq === historySeq) {
    applyHistory(
      descriptor,
      hist.status === 'fulfilled' ? hist.value : null,
      hist.status === 'rejected' ? hist.reason : null,
      readWindow.anchor,
      periodSess.value?.docs,
      now,
      {
        ...observation,
        archiveServer: periodSess.status === 'fulfilled' && !periodSess.value.fromCache,
      },
    );
    renderHistory();
    releaseChartFocus();
  }
  // Same contract for the sessions view: only the newest sessions read paints,
  // and a failed read or an offline cache miss keeps the previous payload with
  // `nextSessionsView` deciding whether it is still safe to show as stale.
  if (sessSeq === sessionsSeq) {
    sessionsBusy = false;
    sessionsView = nextSessionsView(sessionsView, sess.status === 'fulfilled' ? sess.value : null, {
      kind: 'first',
      month,
    });
  }
  renderSessions();
  renderLoadFeedback();
}

// ---------- screen lifecycle ----------

export function initHistory() {
  $('history-refresh').addEventListener('click', () => requestHistory(true));
  // The sessions browse controls: a month pick swaps the read to that month's
  // first page, Recent clears it back, and "show more" pages the rendered view
  // deeper. All three keep the read path shared — only the request differs.
  const monthInput = $('sessions-month');
  if (monthInput) {
    monthInput.addEventListener('change', () => {
      // The Recent reset is offered exactly while a month is in the picker —
      // including one whose read failed, so the way back is always visible.
      const recent = $('sessions-recent');
      if (recent) recent.hidden = !pickedMonth();
      return readSessionsFirstPage();
    });
  }
  const recentButton = $('sessions-recent');
  if (recentButton) {
    recentButton.addEventListener('click', () => {
      if (monthInput) monthInput.value = '';
      recentButton.hidden = true;
      return readSessionsFirstPage();
    });
  }
  const moreButton = $('sessions-more');
  if (moreButton) moreButton.addEventListener('click', loadMoreSessions);
  // The chart's paging controls: one window back, one window toward the present.
  const prevButton = $('chart-prev');
  if (prevButton) prevButton.addEventListener('click', () => pageBy(1));
  const nextButton = $('chart-next');
  if (nextButton) nextButton.addEventListener('click', () => pageBy(-1));
  const periodSwitch = $('period-switch');
  if (periodSwitch) {
    periodSwitch.addEventListener('click', (e) => {
      const button = e.target.closest('[data-period]');
      if (!button || !periodSwitch.contains(button)) return;
      switchPeriod(button.dataset.period);
    });
    // Arrow keys move through the radiogroup and wrap at the ends, matching the
    // rate-mode control. One tab stop — the checked option — owns the group.
    periodSwitch.addEventListener('keydown', (e) => {
      if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(e.key)) return;
      e.preventDefault();
      const index = PERIODS.findIndex((period) => period.id === periodId);
      const step = e.key === 'ArrowLeft' || e.key === 'ArrowUp' ? -1 : 1;
      const next = PERIODS[(index + step + PERIODS.length) % PERIODS.length];
      const button = periodSwitch.querySelector(`[data-period="${next.id}"]`);
      if (button) button.focus({ preventScroll: true });
      switchPeriod(next.id);
    });
    paintPeriodSwitch();
  }
  // The paging keys are bound to the card that holds the chart and its pager, not
  // to the SVG: a paged read clears the bars (and the loading/empty/offline states
  // hide the SVG outright), so the chart cannot keep the focus the key needs. The
  // pager in the always-visible head can, and the hint beside it advertises the
  // keys in exactly those states.
  const card = $('chart-card');
  if (card) {
    card.addEventListener('keydown', (e) => {
      // Modified keys and every other key belong to the browser (back/forward,
      // tab switching, scrolling), so they are never consumed here.
      if (e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
      if (e.key !== 'PageUp' && e.key !== 'PageDown') return;
      // The present is the newest window, so PageDown there moves nothing: the key
      // stays the browser's and scrolls, instead of being swallowed by an action
      // that does not happen. PageUp always has a window to go back to.
      if (e.key === 'PageDown' && periodOffset === 0) return;
      e.preventDefault();
      pageBy(e.key === 'PageUp' ? 1 : -1);
    });
  }
  const svg = $('history-chart');
  svg.addEventListener('keydown', (e) => {
    // Modified keys and every other key belong to the browser (back/forward,
    // tab switching, scrolling), so they are never consumed here.
    if (e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
    // ←/→ move the bar selection inside the window already drawn; paging belongs
    // to the card (above), which survives the repaint the paged read performs.
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
    if (!series.length) return;
    e.preventDefault();
    const current = series.findIndex((point) => point.id === selectedId);
    const base = current < 0 ? series.length - 1 : current;
    selectIndex(e.key === 'ArrowLeft' ? base - 1 : base + 1, { focus: true });
  });
  svg.addEventListener('pointerdown', (e) => {
    const index = indexAt(e.clientX);
    if (index == null) return;
    selectIndex(index, { focus: true });
    if (e.pointerType === 'touch' || e.pointerType === 'pen') {
      scrubbing = true;
      scrubPointer = e.pointerId;
      try {
        svg.setPointerCapture(e.pointerId);
      } catch {
        // Synthetic pointers have no capture target; scrubbing still works.
      }
    }
  });
  svg.addEventListener('pointermove', (e) => {
    if (e.pointerType === 'touch' || e.pointerType === 'pen') {
      if (!scrubbing || e.pointerId !== scrubPointer) return;
    }
    const index = indexAt(e.clientX);
    if (index != null && series[index].id !== selectedId) selectIndex(index);
  });
  const endScrub = (e) => {
    if (!scrubbing || e.pointerId !== scrubPointer) return;
    scrubbing = false;
    scrubPointer = null;
    try {
      svg.releasePointerCapture(e.pointerId);
    } catch {
      // Nothing captured (synthetic pointer or the browser already released it).
    }
  };
  svg.addEventListener('pointerup', endScrub);
  svg.addEventListener('pointercancel', endScrub);
  // Returning to the tab or restoring the app from the back/forward cache must
  // re-check the local date: no route change happens, so the router hook alone
  // would leave yesterday's window on screen.
  const resume = () => {
    if (!active) return;
    if ($('panel-history').hidden) {
      // Off-screen: mark the window stale so the next activation reloads it.
      if (windowStale()) loaded = false;
      return;
    }
    activateHistory();
  };
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') resume();
  });
  addEventListener('pageshow', resume);
}

export function enterHistory() {
  active = true;
}

function invalidateDate(id, { charge, rearm = false, reopened = false } = {}) {
  const day = invalidatedDates.get(id) ?? {};
  // Duplicate status/reopened observations still fence off older reads, but
  // only new evidence about this day should replenish its retry budget.
  if (
    rearm ||
    (reopened && !day.reopened) ||
    (charge &&
      (charge.started_at !== day.charge?.started_at ||
        charge.ended_at !== day.charge?.ended_at ||
        charge.wh !== day.charge?.wh))
  ) {
    day.retry = null;
  }
  if (charge) day.charge = charge;
  if (reopened) day.reopened = true;
  invalidatedDates.set(id, day);
  invalidationRevision += 1;
}

function canRecheck() {
  return liveStatus?.fromCache === false && liveStatus.charger_online !== false;
}

function serverStopped() {
  return canRecheck() && Boolean(liveStatus.state_label) && !liveCharging(liveStatus);
}

function historyObservation() {
  return {
    revision: invalidationRevision,
    localDate: canRecheck() ? liveStatus.local_date : undefined,
    legacyStopped: serverStopped() && !liveStatus.local_date,
    archiveServer: true,
  };
}

function applyMeterCloses(days, observation, sessions) {
  if (canRecheck() && observation.revision === invalidationRevision) {
    // Commit all closes from this observation as one batch against its revision.
    let cleared = 0;
    for (const doc of days) {
      if (
        !invalidatedDates.has(doc.id) ||
        !hasMatchingMeterClose(doc) ||
        !(observation.localDate ? doc.id < observation.localDate : observation.legacyStopped)
      ) {
        continue;
      }
      // A close certifies the meter, not that a retried session is readable.
      const { charge } = invalidatedDates.get(doc.id);
      const window = charge && rangeWindow(doc.id, doc.id);
      if (window && spanShare(charge, window)) {
        if (
          !observation.archiveServer ||
          !sessions.some((session) =>
            sessionCostSpans(session)?.some((span) => span.wh > 0 && spanShare(span, window)),
          )
        ) {
          continue;
        }
      }
      invalidatedDates.delete(doc.id);
      pendingRecheck.delete(doc.id);
      cleared += 1;
    }
    invalidationRevision += cleared;
  }
  for (const doc of days) {
    if (doc.reopened) invalidateDate(doc.id, { reopened: true });
    else {
      const day = invalidatedDates.get(doc.id);
      if (day) day.reopened = false;
    }
  }
}

function inWindow(id, bounds) {
  return id >= bounds.startId && id <= bounds.endId;
}

function retryFor(day, past) {
  // The first observation past D can qualify its marker even if stops on D
  // exhausted their budget. Further advances don't re-arm that same past day.
  return past && !day.retry?.past ? undefined : day.retry;
}

function queueRecheck({ stopped = false, past = false }) {
  if (!canRecheck()) return false;
  const now = new Date();
  const bounds = buildWindow(currentPeriod(), now).bounds;
  const date = liveStatus.local_date;
  let queued = false;
  for (const [id, day] of invalidatedDates) {
    const isPast = Boolean(date && id < date);
    const retry = retryFor(day, isPast);
    if (
      inWindow(id, bounds) &&
      ((past && isPast) || (stopped && (day.charge || !date || isPast))) &&
      (!retry || +now >= retry.nextAt)
    ) {
      pendingRecheck.add(id);
      queued = true;
    }
  }
  return queued;
}

export function activateHistory() {
  if (!active) return;
  // Activation joins a read already underway rather than reserving a retry
  // with the same observation. Status events can still queue a later check.
  if (historyFlight) return;
  queueRecheck({ stopped: serverStopped(), past: true });
  if (!loaded || windowStale()) requestHistory(true);
  else if (!drainHistory()) renderKeepingFocus();
}

// settings/current — costs update in place; no reload needed. The whole document
// is kept: sessions are priced over their own interval, and a schedule also
// decides that the aggregate cost is hidden.
export function showHistorySettings(data) {
  settings = costSettings(data);
  renderPlanBanner();
  renderKeepingFocus();
  if (sessionsView.sessions.length) renderSessions();
}

// status/current — the live session's pricing input (#126). The snapshot is
// priced per render, with the same observation anchor as the Status tab so it cannot
// slide on a repaint. A cached snapshot can withhold pricing, but it cannot
// establish a stop or a Pi-day advance.
export function showHistoryStatus(data, { fromCache = false } = {}) {
  const previous = liveStatus;
  // A null push is the listener's error state, not a charger observation:
  // keep the last write rather than dropping the screen's input — the figure
  // is anchored to that write and cannot slide while it is held.
  if (data) liveStatus = { ...statusForPricing(data), fromCache };
  const live = liveSessionSpan(liveStatus);
  if (data && !fromCache) {
    const previousServer = serverStatus;
    const previousDate = previousServer?.local_date;
    const localDate = data.local_date;
    const offline = data.charger_online === false;
    // A cold start can see a cached day before the first confirmed status.
    // If the server has moved past it, do not trust a marker read in between.
    if (!serverStatus && previous?.fromCache && previous.local_date < localDate) {
      invalidateDate(previous.local_date);
    }
    serverStatus = liveStatus;
    // The bridge can reopen its current date even while idle. A charger
    // outage is not a stop; keep invalidating the last observed charging span.
    const currentDate = localDate ?? (offline ? previousDate : undefined);
    const observedSpan = live ?? (offline ? liveSessionSpan(previousServer) : null);
    const rearm =
      localDate !== previousDate || offline !== (previousServer?.charger_online === false);
    if (currentDate) invalidateDate(currentDate, { charge: observedSpan, rearm });
    else if (observedSpan) {
      const start = dayId(new Date(observedSpan.started_at));
      const last = dayId(new Date(observedSpan.ended_at - 1)); // Exclusive end.
      for (const id of dayIdsInRange(start, last)) {
        invalidateDate(id, { charge: observedSpan, rearm });
      }
    } else if (offline) {
      for (const [id, day] of invalidatedDates) {
        if (day.charge) invalidateDate(id, { rearm });
      }
    }
    if (
      historyVisible() &&
      queueRecheck({
        stopped: serverStopped(),
        past: Boolean(localDate && localDate > (previousDate ?? '')),
      }) &&
      drainHistory()
    ) {
      return;
    }
  }
  if (!historyVisible()) return;
  if (
    series.length &&
    (live ||
      liveSessionSpan(previous) ||
      liveStatus?.local_date !== previous?.local_date ||
      Boolean(liveStatus?.fromCache) !== Boolean(previous?.fromCache))
  ) {
    renderKeepingFocus();
  }
}

// A repaint that keeps chart focus: the rebuild replaces the bars, so a
// keyboard user scrubbing them keeps the selected one focused.
function renderKeepingFocus() {
  if (!series.length) return;
  const hadFocus = chartHasFocus();
  renderHistory();
  if (hadFocus) focusChart();
}

export function resetHistory() {
  generation += 1;
  historySeq += 1;
  sessionsSeq += 1;
  active = false;
  loaded = false;
  queuedHistory?.resolve();
  queuedHistory = null;
  historyFlight = null;
  settings = null;
  periodId = DEFAULT_PERIOD;
  const planBanner = $('history-plan-banner');
  if (planBanner) planBanner.hidden = true;
  const windowNote = $('history-window-note');
  if (windowNote) windowNote.hidden = true;
  series = [];
  selectedId = null;
  dayTotal = null;
  periodOffset = 0;
  chartWindow = null;
  seriesSpan = null;
  seriesWindowMs = null;
  periodSessions = [];
  attribution = null;
  periodMeters = null;
  liveStatus = null;
  serverStatus = null;
  invalidatedDates.clear();
  invalidationRevision += 1;
  pendingRecheck.clear();
  chartFocusReserved = false;
  sessionsView = emptySessionsView();
  sessionsBusy = false;
  historyState = 'idle';
  historyServer = false;
  barEls = [];
  scrubbing = false;
  scrubPointer = null;
  if ($('sessions-list')) $('sessions-list').replaceChildren();
  if ($('chart-bars')) $('chart-bars').replaceChildren();
  if ($('history-total')) {
    paintPeriodSwitch();
    paintPeriodCopy();
    setText($('history-total'), '—');
    $('history-cost-cell').hidden = true;
    $('history-summary').classList.add('solo');
    setText($('history-cost'), '');
    $('history-cost-coverage').hidden = true;
    setText($('history-cost-coverage'), '');
    setText($('sessions-count'), '');
    setFeedback('', '');
    setRefreshBusy(false);
    showChartEmpty(NO_HISTORY_COPY.title, NO_HISTORY_COPY.line);
    const note = $('history-state');
    if (note) {
      note.hidden = true;
      setText(note, '');
    }
    const state = $('sessions-state');
    state.hidden = true;
    state.className = 'section-state';
    // The browse controls reset with the view: no month picked, no Recent
    // offered, no page to continue.
    const monthInput = $('sessions-month');
    if (monthInput) monthInput.value = '';
    const recentButton = $('sessions-recent');
    if (recentButton) recentButton.hidden = true;
    const moreButton = $('sessions-more');
    if (moreButton) {
      moreButton.hidden = true;
      moreButton.disabled = false;
    }
  }
}
