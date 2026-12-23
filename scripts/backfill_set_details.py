"""
Fill in what published sets are missing: a start time in place of the
5:00 PM default, and where the set was played.

Sets published before the calendar fallback went out at 17:00, and sets
published before places were recorded have none. This finds every published
set missing either, works them out from the calendar the way publishing now
does (the DJ booking in the venue's local time; the event's location, city,
region, country, time zone and event type), and lists what it found. With
--apply it republishes each set whose start changed with ``replace`` (its
SwingStation set keeps its likes and plays, and a replace does not count
against the daily upload limit) and records the start and place in the API.
Sets the calendar gives nothing new are left alone. A published set whose
recorded start is wrong takes the one given with --start, a local time where
it was played.

Usage (production, since that is where the sets are):
    doppler run -p music-history-cog -c prd -- uv run python scripts/backfill_set_details.py
    doppler run -p music-history-cog -c prd -- uv run python scripts/backfill_set_details.py --apply
    ... scripts/backfill_set_details.py --start "2026-01-01 Countdown Swing Boston" 03:05 --apply
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys

from mini_app_polis.google import GoogleAPI
from mini_app_polis.google.calendar import CalendarFacade
from mini_app_polis.google.places import PlacesFacade
from mini_app_polis.swingstation import SwingStationAPI

from music_history_cog.run_lists import RunLists
from music_history_cog.swingstation_publish import (
    DEFAULT_START,
    SetBackfill,
    backfill_published_sets,
    venue_aliases,
)


def describe(fix: SetBackfill) -> str:
    """One line of what a set gains."""
    parts = []
    if fix.start is not None:
        parts.append(f"{fix.was or DEFAULT_START:%H:%M} -> {fix.start:%H:%M}")
    if fix.place is not None:
        where = ", ".join(
            str(fix.place[k]) for k in ("city", "region", "country") if fix.place[k]
        )
        parts.append(
            f"{fix.place['location']} ({where}, {fix.place['time_zone']}, "
            f"{fix.place['event_type']})"
        )
    return "; ".join(parts)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--apply",
        action="store_true",
        help="republish and record what was found (default: list it)",
    )
    parser.add_argument(
        "--start",
        action="append",
        default=[],
        nargs=2,
        metavar=("SET", "HH:MM"),
        help="correct this published set's start time (repeatable)",
    )
    args = parser.parse_args()

    ss = SwingStationAPI.from_env()
    if ss is None:
        print("SWINGSTATION_API_KEY is not set", file=sys.stderr)
        return 1
    g = GoogleAPI.from_env()
    fixes = backfill_published_sets(
        g,
        RunLists(g),
        ss=ss,
        calendar=CalendarFacade.from_env(),
        places=PlacesFacade.from_env(),
        aliases=venue_aliases(),
        starts={name: dt.time.fromisoformat(at) for name, at in args.start},
        apply=args.apply,
    )
    if not fixes:
        print("No published set is missing anything the calendar has.")
        return 0
    failed = 0
    for fix in fixes:
        if fix.error:
            failed += 1
            print(f"FAILED  {fix.name}: {fix.error}")
        else:
            verb = "fixed " if fix.applied else "would "
            print(f"{verb}  {fix.name}: {describe(fix)}")
    if not args.apply:
        print("\nNothing changed. Run again with --apply to record these.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
