"""
List the set playlists that have too few songs, and ask for them to be filled.

A playlist used to be left empty or half full when a request to add its songs
failed. It now says so itself (docs/PIPELINE.md, "Unfinished playlists"); this
finds the ones from before that. Each set's playlist on Spotify and on TIDAL is
compared with the set and with the other service, and listed when it:

- is empty;
- stopped exactly at the end of a request, short of the set's songs;
- has far fewer songs than the other service's.

A set of competition routines is short because no service has its songs, so
the list is for reading before --apply. That marks the playlists listed as
unfinished, and the hourly repair pass fills them, a few a run. None of them
feeds a radio playlist.

    doppler run -p music-history-cog -c prd -- uv run python scripts/list_short_playlists.py
    doppler run -p music-history-cog -c prd -- uv run python scripts/list_short_playlists.py --apply
    ... scripts/list_short_playlists.py --only "2025-01-04 Countdown Swing Boston" --apply
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from mini_app_polis.google import GoogleAPI

from music_history_cog.playlists import Playlist, Playlists
from music_history_cog.run_lists import RunLists
from music_history_cog.spotify_sync import get_spotify_client
from music_history_cog.tidal_sync import get_tidal_client

#: What the Lambda's environment sets; not in Doppler.
REDIRECT_URI = "http://127.0.0.1:8888/callback"

#: The songs each service takes in one request.
BATCH = {"Spotify": 100, "TIDAL": 50}

#: Below this share of the other service's songs, a playlist is listed.
FAR_FEWER = 0.6


@dataclass(frozen=True)
class Short:
    """One playlist with too few songs."""

    service: str
    playlist: Playlist
    #: Songs in the set, and in the other service's playlist when it has one.
    songs: int
    other: int | None
    why: str


def why_short(service: str, has: int, songs: int, other: int | None) -> str | None:
    """Why a playlist with ``has`` songs is listed, or None when it is not."""
    if has == 0:
        return "empty"
    if has % BATCH[service] == 0 and has < songs:
        return "stopped at the end of a request"
    if other is not None and has < other * FAR_FEWER:
        return "far fewer than the other service"
    return None


def short_playlists(
    songs: Mapping[str, int], services: Mapping[str, Iterable[Playlist]]
) -> list[Short]:
    """The short playlists of the sets in ``songs``, newest set first."""
    held = {
        service: {p.name: p for p in playlists}
        for service, playlists in services.items()
    }
    found: list[Short] = []
    for name in sorted(songs, reverse=True):
        for service, playlists in held.items():
            playlist = playlists.get(name)
            if playlist is None or playlist.unfinished:
                continue  # already the repair pass's to make or fill
            others = [
                other[name].tracks_total
                for key, other in held.items()
                if key != service and name in other
            ]
            other = max(others) if others else None
            why = why_short(service, playlist.tracks_total, songs[name], other)
            if why:
                found.append(Short(service, playlist, songs[name], other, why))
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument(
        "--apply",
        action="store_true",
        help="mark the playlists listed, for the repair pass to fill",
    )
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="SET",
        help="only this set (repeatable)",
    )
    args = parser.parse_args()

    os.environ.setdefault("SPOTIPY_REDIRECT_URI", REDIRECT_URI)
    sp, td = get_spotify_client(), get_tidal_client()
    if sp is None or td is None:
        print("Spotify or TIDAL settings are missing (see above).", file=sys.stderr)
        return 1
    lists = RunLists(GoogleAPI.from_env())
    services: dict[str, Playlists] = {
        "Spotify": lists.spotify(sp),
        "TIDAL": lists.tidal(td),
    }
    # The API reports each set's songs, so no sheet has to be read.
    songs = {
        name: item.track_count or 0
        for name, item in lists.api_sets().items()
        if not args.only or name in args.only
    }
    found = short_playlists(songs, {k: v.all() for k, v in services.items()})
    for short in found:
        other = "none" if short.other is None else short.other
        print(
            f"{short.service:<8} {short.playlist.tracks_total:>4} of {short.songs:<4} "
            f"(other service: {other})  {short.playlist.name}: {short.why}"
        )
        if args.apply:
            services[short.service].mark_unfinished(short.playlist)
    if not found:
        print("No set playlist is short.")
    elif args.apply:
        print(f"\nMarked {len(found)}. The hourly repair pass fills them.")
    else:
        print(f"\n{len(found)} listed, nothing changed. --apply marks them.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
