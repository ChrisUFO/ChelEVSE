#!/usr/bin/env python3
"""Repair legacy closed-day bounds using an operator-verified attribution zone."""

import argparse
import os
import sys
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from day_split_repair import parse_window
from repair_session_wh import (
    fail_no_credentials,
    fail_project_mismatch,
    make_client,
    project_mismatch,
    resolve_service_account_key,
)


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("window", metavar="FROM..TO", help="inclusive local YYYY-MM-DD dates")
    parser.add_argument("--tz", required=True, metavar="IANA_ZONE",
                        help="historical attribution zone for the entire range")
    parser.add_argument("--apply", action="store_true",
                        help="write bounds, affirming the zone for this range (default: dry run)")
    args = parser.parse_args(argv)
    try:
        args.window = parse_window(args.window)
        args.zone = ZoneInfo(args.tz)
    except (ValueError, ZoneInfoNotFoundError) as error:
        parser.error(str(error))
    if len(args.window) > 500:
        parser.error("use ranges of at most 500 days for a single atomic batch")
    return args


def run(db, args, *, today=None):
    today = datetime.now(args.zone).date() if today is None else today
    print("APPLY - conditioned day bounds" if args.apply else "DRY RUN - no writes")
    print(f"project {db.project} / inclusive range {args.window[0]}..{args.window[-1]}")
    print(f"Attribution zone assumption: {args.zone.key} for the entire range "
          "(must be verified by the operator; not inferred from Firestore or the Pi).")
    if args.window[-1] >= today:
        print("Refused: range must be entirely in the past in the supplied zone.")
        return 1

    history = db.collection("history")
    plan = []
    refused = False
    for day in args.window:
        snapshot = history.document(day.isoformat()).get()
        doc = snapshot.to_dict() or {}
        if "day_start" in doc or "day_end" in doc:
            print(f"{day}: refused (existing or partial bounds)")
            refused = True
        elif doc.get("closed_at") is not None and doc.get("reopened") is not True:
            start = datetime.combine(day, time.min, args.zone).astimezone(UTC)
            end = datetime.combine(day + timedelta(days=1), time.min, args.zone).astimezone(UTC)
            if end <= start or snapshot.update_time is None:
                print(f"{day}: refused (nonpositive day span or missing snapshot version)")
                refused = True
                continue
            print(f"{day}: {start.isoformat()} -> {end.isoformat()}")
            plan.append((snapshot, {"day_start": start, "day_end": end}))

    if refused:
        print("Refused: no bounds written for this range.")
        return 1
    if args.apply and plan:
        batch = db.batch()
        for snapshot, fields in plan:
            batch.update(snapshot.reference, fields,
                         option=db.write_option(last_update_time=snapshot.update_time))
        batch.commit(retry=None)
        print(f"Applied bounds to {len(plan)} day(s) using {args.zone.key}.")
    else:
        print(f"summary: {len(plan)} day(s) to write")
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
    except Exception as error:  # operator-facing I/O and version conflicts
        print(f"repair_day_bounds: {error}; re-run the dry run to verify the range", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
