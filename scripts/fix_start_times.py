"""
Correct the start time of sets published to SwingStation at the 5:00 PM
default, from the calendar's DJ booking in the venue's local time.

Sets published before the calendar fallback went out at 17:00. This finds
every published set still recorded at the default, works out its start the
way publishing now does, and lists what would change. With --apply it
republishes each with ``replace`` (its SwingStation set keeps its likes and
plays, and a replace does not count against the daily upload limit) and
records the new start in the API. Sets the calendar still has no start for
are left alone.

Usage (production, since that is where the sets are):
    doppler run -p music-history-cog -c prd -- uv run python scripts/fix_start_times.py
    doppler run -p music-history-cog -c prd -- uv run python scripts/fix_start_times.py --apply
"""

from __future__ import annotations

import argparse
import sys

from mini_app_polis.google import GoogleAPI
from mini_app_polis.google.calendar import CalendarFacade
from mini_app_polis.google.places import PlacesFacade
from mini_app_polis.swingstation import SwingStationAPI

from music_history_cog.swingstation_publish import correct_start_times, venue_aliases


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--apply",
        action="store_true",
        help="republish and record the new start times (default: list them)",
    )
    args = parser.parse_args()

    ss = SwingStationAPI.from_env()
    if ss is None:
        print("SWINGSTATION_API_KEY is not set", file=sys.stderr)
        return 1
    fixes = correct_start_times(
        GoogleAPI.from_env(),
        ss=ss,
        calendar=CalendarFacade.from_env(),
        places=PlacesFacade.from_env(),
        aliases=venue_aliases(),
        apply=args.apply,
    )
    if not fixes:
        print("No published set at the default start has a calendar start.")
        return 0
    failed = 0
    for fix in fixes:
        if fix.error:
            failed += 1
            print(f"FAILED  {fix.name}: {fix.error}")
        elif fix.applied:
            print(f"fixed   {fix.name}: 17:00 -> {fix.start:%H:%M}")
        else:
            print(f"would   {fix.name}: 17:00 -> {fix.start:%H:%M}")
    if not args.apply:
        print("\nNothing changed. Run again with --apply to republish these.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
