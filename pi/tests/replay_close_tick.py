"""Replay the normalized Dec 7 outage fixture against an offline bridge.

Run from the repository root with ``PYTHONPATH=pi pi/.venv/bin/python
pi/tests/replay_close_tick.py``. To replay the same inputs on older code,
point ``PYTHONPATH`` at that checkout's ``pi`` directory instead.
"""

from datetime import datetime, timedelta
from unittest import mock

import bridge
import status_sink
from archive_reconcile import SessionBasisAccumulator
from fakes import FakeDB


def main():
    db = FakeDB()
    db.data["status"] = {"current": {
        "state": 2, "vehicle": 0, "session_energy": 0, "elapsed": 0, "total_energy": 700.0,
    }}
    basis = SessionBasisAccumulator()
    tracker = bridge.SessionBasisTracker(db, basis=basis)
    tracker.seed()
    sink = bridge.StatusSink(db, tracker, mock.Mock())

    # The exact last and recovering times and the 723 Wh outage step come
    # from the incident shape. The measured prefix and 3 Wh of opening loss
    # are normalized inputs, not the historical record.
    start = datetime.fromisoformat("2026-12-07T20:15:33-07:00")
    ticks = [(start, 3, 0, 700.003)]
    for i in range(1, 11):
        wh = i * 61.521
        ticks.append((start + timedelta(seconds=120 * i), 3, wh, 700.003 + wh / 1000))
    recovery = datetime.fromisoformat("2026-12-07T21:08:08-07:00")
    ticks.append((recovery, 2, 1338.21, 701.34121))

    for when, state, wh, total in ticks:
        elapsed = (when - start).total_seconds()
        data = {
            "state": state, "elapsed": elapsed, "session_energy": wh, "total_energy": total,
            "vehicle": 1, "pilot": 16, "voltage": 120,
        }
        with (
            mock.patch.object(bridge, "_localnow", return_value=when),
            mock.patch.object(status_sink, "capture_observation_clocks", return_value=(when, 10000 + elapsed)),
        ):
            sink.apply_status(data, "http")

    (session,) = db.data["sessions"].values()
    (interval,) = session["intervals"]
    day = start.date().isoformat()
    meter = db.data["history"][day]["kwh"] * 1000
    observed = basis.basis_for_day(day)
    print(
        f"wh={session['wh']:.2f}, interval={interval['wh']:.2f}, "
        f"counter_close_wh={session['counter_close_wh']:.2f}, "
        f"day={meter:.2f}, basis={observed:.2f}, residual={meter - observed:.2f} Wh"
    )


if __name__ == "__main__":
    main()
