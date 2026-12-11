#!/usr/bin/env python3
"""Owner-run day-meter completion for closed local-day windows."""

import argparse
import math
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from archive_reconcile import TRAILING_WINDOW_DAYS
from day_split_repair import DEFAULT_CEILING_W, build_split, parse_window
from repair_session_wh import (
    _named_snapshots,
    _raw_figure,
    fail_no_credentials,
    fail_project_mismatch,
    make_client,
    project_mismatch,
    resolve_service_account_key,
)


def resolve_zone(name):
    """Use an explicit zone, TZ, or the installed localtime zoneinfo file."""
    name = name if name is not None else os.environ.get("TZ")
    candidate = ("/etc/localtime" if name is None else name).removeprefix(":")
    try:
        if candidate.startswith("/"):
            path = Path(candidate)
            key = str(path.resolve()).partition("/zoneinfo/")[2] or candidate
            with path.open("rb") as stream:
                return ZoneInfo.from_file(stream, key=key)
        return ZoneInfo(candidate)
    except (OSError, ValueError, ZoneInfoNotFoundError) as error:
        raise ValueError(f"cannot resolve timezone {candidate!r}; use --tz AREA/CITY") from error


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("window", metavar="FROM..TO", help="inclusive local YYYY-MM-DD dates")
    parser.add_argument("--apply", action="store_true", help="write the proposed splits (default: dry run)")
    parser.add_argument(
        "--ceiling-w", type=float, default=DEFAULT_CEILING_W,
        help=f"extension ceiling per interval, in watts (default: {DEFAULT_CEILING_W})",
    )
    parser.add_argument("--tz", metavar="AREA/CITY", help="timezone (default: $TZ or /etc/localtime)")
    parser.add_argument("--no-extend", action="store_true", help="split intervals without raising stored wh")
    args = parser.parse_args(argv)
    if not math.isfinite(args.ceiling_w) or args.ceiling_w <= 0:
        parser.error("--ceiling-w must be finite and positive")
    try:
        args.window = parse_window(args.window)
        args.zone = resolve_zone(args.tz)
    except ValueError as error:
        parser.error(str(error))
    return args


def _energy(wh, digits=6):
    return "-" if wh is None else f"{wh:.{digits}f}"


def print_report(plan):
    print(f"window: {plan.classification} (meter minus stored: {_energy(plan.shortage_wh)} Wh)")
    if plan.blocked:
        print("refused: window evidence is incomplete, too fresh, or not closed")
    elif plan.classification == "not-short":
        print("window-wide shortage does not clear the observation floor; figures below are projections only")
    print(f"{'day':10} {'meter Wh':>13} {'pinned Wh':>13} {'remainder Wh':>13} {'verdict':<13} taker")
    for day, row in plan.days.items():
        print(
            f"{day.isoformat()} {_energy(row.meter, 3):>13} {_energy(row.pinned, 3):>13} "
            f"{_energy(row.remainder, 3):>13} {row.classification:<13} {row.taker or '-'}"
        )
    print()
    print(
        f"{'session':<12} {'stored Wh':>13} {'interval sum':>13} {'proposed Wh':>13} "
        f"{'delta Wh':>13} {'days':<23} {'density W':<18} verdict"
    )
    writes = plan.writes
    for key, row in plan.sessions.items():
        delta = row.proposed_wh - row.stored_wh if row.proposed_wh is not None else None
        days = ",".join(day.isoformat() for day in row.days) or "-"
        density = ",".join(f"{watts:.1f}" for watts in row.density_w) or "-"
        print(
            f"{key:<12} {_raw_figure(row.stored_wh):>13} {_energy(row.interval_sum):>13} "
            f"{_energy(row.proposed_wh):>13} {_energy(delta):>13} "
            f"{days:<23} {density:<18} {row.classification}"
        )
        if key in writes:
            for entry in row.intervals:
                start, end = (
                    entry[field].isoformat().replace("+00:00", "Z")
                    for field in ("started_at", "ended_at")
                )
                print(f"  {start} -> {end}: {_energy(entry['wh'])} Wh")
    print(f"\nsummary: {len(writes)} to write")


def apply_repairs(db, snapshots, writes):
    applied = failed = 0
    for key, row in writes.items():
        snapshot = snapshots[key]
        payload = {"intervals": list(row.intervals), "intervals_source": "day-split"}
        if row.write_wh:
            payload.update(wh=row.proposed_wh, wh_source="day-meter")
        try:
            if snapshot.update_time is None:
                raise RuntimeError("no snapshot version to condition the write on")
            snapshot.reference.update(
                payload, option=db.write_option(last_update_time=snapshot.update_time)
            )
        except Exception as error:  # noqa: BLE001 — report and require a fresh read
            failed += 1
            print(f"FAILED sessions/{key}: {error}; re-run the dry run")
            break
        applied += 1
        print(f"applied sessions/{key}: {', '.join(payload)}")
    print(f"summary: {applied} applied, {failed} failed, {len(writes) - applied - failed} not attempted")
    return 1 if failed else 0


def run(db, args, *, today=None):
    today = datetime.now(args.zone).date() if today is None else today
    print("APPLY - conditioned session updates" if args.apply else "DRY RUN - no writes")
    print(f"project {db.project} / {args.zone} / {args.window[0]}..{args.window[-1]} / {args.ceiling_w:g} W")
    history = db.collection("history")
    meters = {day: history.document(day.isoformat()).get().to_dict() for day in args.window}
    snapshots = _named_snapshots(db)
    plan = build_split(
        args.window, meters, {key: snap.to_dict() for key, snap in snapshots.items()},
        args.zone, today - timedelta(days=TRAILING_WINDOW_DAYS),
        ceiling_w=args.ceiling_w, no_extend=args.no_extend,
    )
    print_report(plan)
    if plan.blocked:
        return 1
    if args.apply:
        return apply_repairs(db, snapshots, plan.writes)
    return 0


def main(argv=None):
    args = parse_args(argv)
    mismatch = project_mismatch(os.environ)
    if mismatch is not None:
        return fail_project_mismatch(mismatch)
    key_file = resolve_service_account_key(os.environ)
    if not key_file.is_file():
        return fail_no_credentials(apply=args.apply)
    try:
        return run(make_client(key_file), args)
    except Exception as error:  # noqa: BLE001 — operator-facing I/O failure
        print(f"repair_day_split: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
