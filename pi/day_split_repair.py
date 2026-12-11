"""Pure decisions for completing a closed sessions window from daily meters.

Pin reconciling intervals, single-day totals and continuous wall-clock shares,
then unique daily remainders oldest-first. If a day remains contested, use
the stored balance of the earliest session with exactly one share left, then
retry the daily remainders. The window-wide shortage must exceed the
observation floor; an isolated pro-rata day shortage is not evidence of
missing energy. Meter remainders inform attribution but never change the
stored session total.
"""

import math
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone

from session_wh_repair import (
    INTERVAL_ENERGY_FLOOR_WH,
    _aggregate_wh,
    _interval_sum,
    _is_number,
    _is_open,
    energy_tolerance,
)

# Absorb only floating-point cancellation in kWh conversion and subtraction,
# not any meter, polling, or web pricing tolerance.
ROUND_OFF_WH = 1e-8
ONE_DAY = timedelta(days=1)
DAY_SPLIT_SOURCE = "day-split"


@dataclass(frozen=True)
class DayDecision:
    classification: str
    meter: float | None
    pinned: float = 0.0
    remainder: float | None = None
    taker: str | None = None


@dataclass(frozen=True)
class SessionDecision:
    classification: str
    stored_wh: float | None = None
    interval_sum: float | None = None
    proposed_wh: float | None = None
    days: tuple = ()
    density_w: tuple = ()
    intervals: tuple = ()


@dataclass(frozen=True)
class SplitPlan:
    classification: str
    days: dict
    sessions: dict
    shortage_wh: float | None
    blocked: bool = False

    @property
    def writes(self):
        if self.classification != "repair":
            return {}
        return {
            key: row for key, row in self.sessions.items()
            if row.classification == "split"
        }


def parse_window(value):
    """Parse an inclusive YYYY-MM-DD..YYYY-MM-DD window into ordered dates."""
    try:
        first, last = (date.fromisoformat(part) for part in value.split(".."))
        if value != f"{first}..{last}" or first > last or last == date.max:
            raise ValueError
    except ValueError:
        raise ValueError(f"expected an ordered YYYY-MM-DD..YYYY-MM-DD window: {value!r}") from None
    return tuple(first + i * ONE_DAY for i in range((last - first).days + 1))


def _zero_noise(wh):
    return 0.0 if abs(wh) <= ROUND_OFF_WH else wh


def classify_day(day, document, fresh_from, pinned=0.0, covered=None, taker=None):
    kwh = (document or {}).get("kwh")
    meter = kwh * 1000.0 if _is_number(kwh) and kwh >= 0 else None
    if meter is None or not math.isfinite(meter):
        return DayDecision("no-meter", None)
    if day >= fresh_from:
        return DayDecision("too-fresh", meter)
    if covered is None:
        excess = _zero_noise(meter - pinned)
        if excess < 0:
            return DayDecision("over-covered", meter, pinned, excess, taker)
        return DayDecision("unreachable", meter, pinned, taker=taker)
    remainder = _zero_noise(meter - covered)
    verdict = "over-covered" if remainder < 0 else "unreachable" if remainder else "complete"
    return DayDecision(verdict, meter, pinned, remainder, taker)


def _instant(value):
    try:
        if isinstance(value, datetime) and value.tzinfo is not None:
            return value.astimezone(timezone.utc)
        if _is_number(value):
            return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        pass
    return None


def _span(document):
    return _instant(document.get("started_at")), _instant(document.get("ended_at"))


def _seconds(span):
    return (span[1] - span[0]).total_seconds()


def _boundary(day, zone):
    return datetime.combine(day, time.min, zone).astimezone(timezone.utc)


def classify_session(document, spans, shares):
    """Classify a structurally eligible session against its pinned shares."""
    if document is None:
        return SessionDecision("missing")
    stored = _aggregate_wh(document)
    row = SessionDecision(
        "unsplittable", stored, _interval_sum(document.get("intervals")), days=tuple(spans)
    )
    if _is_open(document):
        return replace(row, classification="open")
    if stored is None:
        return replace(row, classification="changed")
    if not spans:
        return row
    if len(spans) == 1:
        return replace(row, classification="settled", proposed_wh=stored)
    if spans.keys() != shares.keys():
        return row

    shares = dict(shares)
    total = math.fsum(shares.values())
    delta = _zero_noise(total - stored)
    if delta < 0:
        return replace(row, classification="demand-below-stored", proposed_wh=total)

    if delta:
        # Preserve the latest meter-pinned tails and leave excess demand
        # unattributed on the earliest day(s).
        for day in spans:
            removed = min(delta, shares[day])
            shares[day] -= removed
            delta -= removed
            if not delta:
                break
    largest = max(shares, key=shares.get)
    shares[largest] = stored - math.fsum(wh for day, wh in shares.items() if day != largest)

    intervals = tuple(
        {"started_at": start, "ended_at": end, "wh": shares[day]}
        for day, (start, end) in spans.items() if shares[day] > 0
    )
    density = tuple(shares[day] * 3600 / _seconds(span) for day, span in spans.items())
    total = math.fsum(entry["wh"] for entry in intervals)
    settled = (
        document.get("intervals_source") == DAY_SPLIT_SOURCE
        and document.get("intervals") == list(intervals)
    )
    return replace(row, classification="settled" if settled else "split", density_w=density,
                   proposed_wh=total, intervals=intervals)


def _fixed_shares(document, row, spans, bounds):
    if (document.get("intervals_source") == DAY_SPLIT_SOURCE
            or row.interval_sum is None
            or abs(row.interval_sum - row.stored_wh) > energy_tolerance(row.stored_wh)):
        return None
    # Same-day observations can extend past session endpoints without changing
    # their day. Use the full day so that none of their energy is clipped.
    start, end = _span(document)
    if len(spans) == 1:
        day = next(iter(spans))
        start, end = bounds[day]
        spans = {day: (start, end)}
    # For cross-day sessions keep the endpoint guard and attribute by interval
    # overlap, not by pro-rating the entire session.
    amounts = {day: [] for day in spans}
    for entry in document["intervals"]:
        lo, hi = _span(entry)
        if lo is None or hi is None or not start <= lo < hi <= end:
            return {}
        duration = _seconds((lo, hi))
        for day, (left, right) in spans.items():
            overlap = (min(hi, right) - max(lo, left)).total_seconds()
            if overlap > 0:
                amounts[day].append(entry["wh"] * (overlap / duration))
    return {day: math.fsum(parts) for day, parts in amounts.items()}


def build_split(days, meters, documents, zone, fresh_from):
    """Plan the inclusive window; malformed or crossing contributors block it."""
    bounds = {day: (_boundary(day, zone), _boundary(day + ONE_DAY, zone)) for day in days}
    lower, upper = bounds[days[0]][0], bounds[days[-1]][1]
    day_rows = {day: classify_day(day, meters.get(day), fresh_from) for day in days}
    rows, spans, shares, fixed = {}, {}, {}, set()
    fixed_conflict = False
    blocked = any(row.classification in {"no-meter", "too-fresh"} for row in day_rows.values())
    for key, document in sorted(documents.items()):
        start, end = _span(document or {})
        if start is not None and start >= upper:
            continue
        if end is not None and end <= lower and not _is_open(document):
            continue
        row = classify_session(document, {}, {})
        if row.classification != "unsplittable":
            rows[key] = row
            blocked = True
        elif start is None or end is None or start >= end:
            rows[key] = row
            blocked = True
        elif start < lower or end > upper:
            rows[key] = replace(row, classification="boundary-session")
            blocked = True
        else:
            spans[key] = {
                day: (max(lo, start), min(hi, end)) for day, (lo, hi) in bounds.items()
                if max(lo, start) < min(hi, end)
            }
            observed = _fixed_shares(document, row, spans[key], bounds)
            shares[key] = observed if observed is not None else {}
            if observed is not None:
                fixed.add(key)
                fixed_conflict |= not observed
                rows[key] = replace(
                    row, classification="settled" if observed else "fixed-intervals-conflict",
                    days=tuple(spans[key]), proposed_wh=row.stored_wh,
                )
            elif len(spans[key]) == 1:
                shares[key][next(iter(spans[key]))] = row.stored_wh
            else:
                elapsed = document.get("elapsed")
                span = _seconds((start, end))
                if _is_number(elapsed) and elapsed >= 0 and abs(elapsed - span) <= 1:
                    shares[key] = {
                        day: row.stored_wh * (_seconds(part) / span)
                        for day, part in spans[key].items()
                    }
    if blocked:
        return SplitPlan("not-short", day_rows, rows, None, blocked=True)

    shortage = _zero_noise(
        math.fsum(row.meter for row in day_rows.values())
        - math.fsum(documents[key]["wh"] for key in spans)
    )
    if fixed_conflict:
        return SplitPlan("fixed-intervals-conflict", day_rows, rows, shortage, blocked=True)
    contributors = {day: [key for key in spans if day in spans[key]] for day in days}
    takers = {}
    session_order = sorted(spans, key=lambda key: (_span(documents[key])[0], key))
    while True:
        progress = False
        for day in days:
            unpinned = [key for key in contributors[day] if day not in shares[key]]
            pinned = math.fsum(shares[key].get(day, 0.0) for key in contributors[day])
            remainder = _zero_noise(day_rows[day].meter - pinned)
            if len(unpinned) == 1 and remainder >= 0:
                takers[day] = unpinned[0]
                shares[unpinned[0]][day] = remainder
                progress = True
        if progress:
            continue
        # Preserve the earlier session's stored total when two sessions still
        # need a share on the same day. Revisit the meters before using a second
        # stored balance, so the later session can take the newly unique demand.
        for key in session_order:
            pending = spans[key].keys() - shares[key].keys()
            if len(pending) != 1:
                continue
            day = next(iter(pending))
            if sum(day not in shares[other] for other in contributors[day]) < 2:
                continue
            balance = _zero_noise(documents[key]["wh"] - math.fsum(shares[key].values()))
            if balance >= 0:
                shares[key][day] = balance
                break
        else:
            break

    for key in spans:
        if key not in fixed:
            rows[key] = classify_session(documents[key], spans[key], shares[key])
    for day in days:
        fixed_wh = math.fsum(shares[key][day] for key in contributors[day] if key in fixed)
        fixed_conflict |= _zero_noise(fixed_wh - day_rows[day].meter) > 0
        pinned = math.fsum(
            shares[key].get(day, 0.0) for key in contributors[day] if key != takers.get(day)
        )
        amounts = []
        for key in contributors[day]:
            row = rows[key]
            if key in fixed:
                amounts.append(shares[key][day])
            elif len(spans[key]) == 1:
                amounts.append(row.stored_wh)
            elif row.classification in {"settled", "split"}:
                amounts.extend(
                    entry["wh"] for entry in row.intervals
                    if entry["started_at"] == spans[key][day][0]
                )
            else:
                fixed_conflict |= fixed_wh > 0
                break
        else:
            covered = math.fsum(amounts)
            day_row = classify_day(day, meters[day], fresh_from, pinned, covered, takers.get(day))
            fixed_conflict |= fixed_wh > 0 and day_row.classification == "over-covered"
            day_rows[day] = day_row
            continue
        # A failed session gate cannot count towards completed attribution.
        day_rows[day] = classify_day(
            day, meters[day], fresh_from, pinned, taker=takers.get(day)
        )
    if shortage <= INTERVAL_ENERGY_FLOOR_WH:
        return SplitPlan("not-short", day_rows, rows, shortage)
    # Preserve the refusal when all splits are observed and the only deficit
    # is on orphan days. An orphan must not veto unrelated split candidates.
    cross_day = {key for key in spans if len(spans[key]) > 1}
    disjoint_observed_shortage = (
        bool(cross_day) and cross_day <= fixed
        and all(not contributors[day] or row.classification == "complete"
                for day, row in day_rows.items())
        and any(not contributors[day] and row.classification == "unreachable"
                for day, row in day_rows.items())
    )
    if fixed_conflict or disjoint_observed_shortage:
        return SplitPlan("fixed-intervals-conflict", day_rows, rows, shortage, blocked=True)
    return SplitPlan("repair", day_rows, rows, shortage)
