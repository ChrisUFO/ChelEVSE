"""Pure decisions for completing a closed sessions window from daily meters.

Pin single-day totals, then continuous wall-clock shares, then unique daily
remainders oldest-first. If a day remains contested, use the stored balance
of the earliest session with exactly one share left, then retry the daily
remainders. The window-wide shortage must exceed the observation floor; an
isolated pro-rata day shortage is not evidence of missing energy.

The extension gate is per-interval density, not wh/elapsed. For the October
record 1792613313, 12,183.651 Wh over the stored 21,121 s is 2.08 kW, above
the 1.92 kW pilot. But the 21 Oct meter (12.689 kWh) cannot be met by S2's
tail plus S3 at the pilot for its recorded elapsed (at most 11.26 kWh from
S3). The pre-accumulation elapsed must be truncated too. Keep it unchanged;
gate each inferred share against the capacity of its own wall-clock span.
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
)

DEFAULT_CEILING_W = 1920
# Absorb only floating-point cancellation in kWh conversion and subtraction,
# not any meter, polling, or web pricing tolerance.
ROUND_OFF_WH = 1e-8
ONE_DAY = timedelta(days=1)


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
    write_wh: bool = False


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


def classify_session(document, spans, shares, *, ceiling_w, no_extend):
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

    if delta and no_extend:
        # Keep the latest meter-pinned tails; take the withheld extension
        # out of the earliest share(s).
        for day in spans:
            removed = min(delta, shares[day])
            shares[day] -= removed
            delta -= removed
            if not delta:
                break
    extend = delta > 0
    if not extend:
        # Close binary rounding back to stored wh without writing the aggregate.
        largest = max(shares, key=shares.get)
        shares[largest] = stored - math.fsum(wh for day, wh in shares.items() if day != largest)

    intervals = tuple(
        {"started_at": start, "ended_at": end, "wh": shares[day]}
        for day, (start, end) in spans.items() if shares[day] > 0
    )
    density = tuple(shares[day] * 3600 / _seconds(span) for day, span in spans.items())
    total = math.fsum(entry["wh"] for entry in intervals)
    row = replace(row, density_w=density, proposed_wh=total)
    if extend and any(watts > ceiling_w for watts in density):
        return row

    current = document.get("intervals")
    if (
        not extend
        and document.get("intervals_source") == "day-split"
        and isinstance(current, list)
        and len(current) == len(intervals)
        and all(
            isinstance(old, dict)
            and _span(old) == _span(new)
            and _is_number(old.get("wh"))
            and not _zero_noise(old["wh"] - new["wh"])
            for old, new in zip(current, intervals)
        )
        and math.fsum(old["wh"] for old in current) == stored
    ):
        return replace(row, classification="settled", intervals=intervals)
    return replace(row, classification="split", intervals=intervals, write_wh=extend)


def build_split(days, meters, documents, zone, fresh_from, *, ceiling_w=DEFAULT_CEILING_W,
                no_extend=False):
    """Plan the inclusive window; malformed or crossing contributors block it."""
    bounds = {day: (_boundary(day, zone), _boundary(day + ONE_DAY, zone)) for day in days}
    lower, upper = bounds[days[0]][0], bounds[days[-1]][1]
    day_rows = {day: classify_day(day, meters.get(day), fresh_from) for day in days}
    rows, spans, shares = {}, {}, {}
    blocked = any(row.classification in {"no-meter", "too-fresh"} for row in day_rows.values())
    for key, document in sorted(documents.items()):
        start, end = _span(document or {})
        if start is not None and start >= upper:
            continue
        if end is not None and end <= lower and not _is_open(document):
            continue
        row = classify_session(document, {}, {}, ceiling_w=ceiling_w, no_extend=no_extend)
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
            shares[key] = {}
            if len(spans[key]) == 1:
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
        rows[key] = classify_session(
            documents[key], spans[key], shares[key], ceiling_w=ceiling_w, no_extend=no_extend
        )
    for day in days:
        pinned = math.fsum(
            shares[key].get(day, 0.0) for key in contributors[day] if key != takers.get(day)
        )
        amounts = []
        for key in contributors[day]:
            row = rows[key]
            if len(spans[key]) == 1:
                amounts.append(row.stored_wh)
            elif row.classification in {"settled", "split"}:
                amounts.extend(
                    entry["wh"] for entry in row.intervals
                    if entry["started_at"] == spans[key][day][0]
                )
            else:
                break
        else:
            covered = math.fsum(amounts)
            day_rows[day] = classify_day(
                day, meters[day], fresh_from, pinned, covered, takers.get(day)
            )
            continue
        # A failed session gate cannot count towards completed attribution.
        day_rows[day] = classify_day(
            day, meters[day], fresh_from, pinned, taker=takers.get(day)
        )
    # A window-wide residual inside one observation's energy is not evidence
    # of a truncated aggregate, even if pro-rating leaves large daily gaps.
    verdict = "repair" if shortage > INTERVAL_ENERGY_FLOOR_WH else "not-short"
    return SplitPlan(verdict, day_rows, rows, shortage)
