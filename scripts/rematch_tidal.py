"""
Match every set's TIDAL playlist again, by artist and title.

Playlists made when a song was matched by its title alone can hold the right
title by the wrong artist, and lack songs whose length was a little off. This
matches each set's songs the way a new set's are matched now, and compares the
result with what its playlist holds.

A song already there as another copy of the same recording is kept: TIDAL often
has one song on several releases, and swapping them would change nothing heard.

The dry run writes a table of what would change, one row a song, to
``tidal_rematch.csv`` in --out. With --apply each playlist that would change is
filled again with the songs matched. No radio playlist is touched. A set none
of whose songs match is listed and left alone.

What TIDAL answered is kept beside the table, so a run that stopped carries on
where it was, and --apply does just what the dry run said without asking TIDAL
for every song again. The first run takes an hour or more, at TIDAL's pace.
Delete ``tidal_rematch_cache.json`` to start over.

    doppler run -p music-history-cog -c prd -- uv run python scripts/rematch_tidal.py --out ~/tidal-rematch
    doppler run -p music-history-cog -c prd -- uv run python scripts/rematch_tidal.py --out ~/tidal-rematch --apply
    ... scripts/rematch_tidal.py --out ~/tidal-rematch --only "2025-10-03 TC Rebels" --apply
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from mini_app_polis.google import GoogleAPI
from mini_app_polis.tidal import TidalAPI, TidalTrack

from music_history_cog.ingest_to_api import read_tracks_from_sheet
from music_history_cog.run_lists import RunLists
from music_history_cog.tidal_sync import (
    DEFAULT_PLAYLIST_DESCRIPTION,
    get_tidal_client,
    match_rank,
    parse_length,
    pick_track,
)

#: Answers kept between two writes of the cache.
SAVE_EVERY = 25

#: Two copies of a song this many seconds apart, or less, are one recording.
SAME_RECORDING_SECONDS = 3.0


class Answers:
    """What Drive and TIDAL answered, kept in a file between runs."""

    def __init__(self, path: Path, g: Any, td: TidalAPI) -> None:
        self._path, self._g, self._td = path, g, td
        self._kept: dict[str, dict[str, Any]] = {
            "songs": {},
            "searches": {},
            "playlists": {},
        }
        if path.exists():
            self._kept.update(json.loads(path.read_text(encoding="utf-8")))
        self._unsaved = 0

    def _get(self, kind: str, key: str, ask: Any) -> Any:
        if key not in self._kept[kind]:
            self._kept[kind][key] = ask()
            self._unsaved += 1
            if self._unsaved >= SAVE_EVERY:
                self.save()
        return self._kept[kind][key]

    def save(self) -> None:
        """Write the file, whole or not at all."""
        part = self._path.with_suffix(".part")
        part.write_text(json.dumps(self._kept), encoding="utf-8")
        part.replace(self._path)
        self._unsaved = 0

    def songs(self, sheet_id: str) -> list[list[str]]:
        """``[artist, title, length]`` for each song in a set's sheet."""

        def ask() -> list[list[str]]:
            rows = [
                [str(t.get(k) or "").strip() for k in ("artist", "title", "length")]
                for t in read_tracks_from_sheet(self._g, sheet_id, strict=True)
            ]
            return [row for row in rows if row[0] and row[1]]

        kept: list[list[str]] = self._get("songs", sheet_id, ask)
        return kept

    def search(self, artist: str, title: str) -> list[TidalTrack]:
        """What TIDAL finds for a song."""
        query = f"{artist} {title}"
        kept = self._get(
            "searches",
            query,
            lambda: [asdict(t) for t in self._td.search_tracks(query)],
        )
        return [TidalTrack(**{**t, "artists": tuple(t["artists"])}) for t in kept]

    def playlist(self, playlist_id: str) -> list[str]:
        """The track ids on a playlist, in order."""
        kept: list[str] = self._get(
            "playlists",
            playlist_id,
            lambda: [i.track_id for i in self._td.playlist_items(playlist_id)],
        )
        return kept

    def filled(self, playlist_id: str, track_ids: list[str]) -> None:
        """Note what a playlist was just given."""
        self._kept["playlists"][playlist_id] = track_ids
        self.save()


@dataclass
class Plan:
    """What one set's playlist would gain and lose."""

    name: str
    #: The tracks it would hold, in the set's order.
    track_ids: list[str] = field(default_factory=list)
    #: ``(change, song, on the playlist now, instead)``.
    changes: list[tuple[str, str, str, str]] = field(default_factory=list)


def _called(track: TidalTrack) -> str:
    version = f" ({track.version})" if track.version else ""
    return f"{', '.join(track.artists)} - {track.title}{version}"


def _choose(
    candidates: list[TidalTrack], song: list[str], now: set[str]
) -> TidalTrack | None:
    """The match for a song: the best there is, or the one on the playlist now
    when it is the same recording."""
    artist, title, length = song[0], song[1], parse_length(song[2])
    best = pick_track(candidates, artist, title, length)
    if best is None or best.id in now:
        return best
    wanted = match_rank(best, artist, title, None)
    for track in candidates:
        if track.id not in now or match_rank(track, artist, title, None) != wanted:
            continue
        a, b = track.duration_seconds, best.duration_seconds
        if a is None or b is None or abs(a - b) <= SAME_RECORDING_SECONDS:
            return track
    return best


def plan_set(name: str, playlist_id: str, songs: list, answers: Answers) -> Plan:
    """Match a set's songs, and compare them with its playlist."""
    plan = Plan(name)
    now = answers.playlist(playlist_id)
    left = set(now)
    known: dict[str, str] = {}
    matches: list[tuple[str, list[TidalTrack], TidalTrack | None]] = []
    for song in songs:
        candidates = answers.search(song[0], song[1])
        known.update({t.id: _called(t) for t in candidates})
        track = _choose(candidates, song, left)
        matches.append((f"{song[0]} - {song[1]}", candidates, track))
    plan.track_ids = list(dict.fromkeys(t.id for _, _, t in matches if t))
    left -= set(plan.track_ids)
    seen = set(now)
    for song, candidates, track in matches:
        was = next((t for t in candidates if t.id in left), None)
        if track is not None and track.id in seen:
            continue  # it is there already, or a row above added it
        if was is not None:
            left.discard(was.id)
        if track is not None:
            seen.add(track.id)
            change = "replace" if was else "add"
            plan.changes.append(
                (change, song, _called(was) if was else "", _called(track))
            )
        elif was is not None:
            plan.changes.append(("remove", song, _called(was), ""))
    plan.changes += [
        ("remove", "", known.get(track_id, track_id), "")
        for track_id in dict.fromkeys(now)
        if track_id in left
    ]
    return plan


def write_table(path: Path, plans: list[Plan]) -> None:
    """The changes, one row a song, for a spreadsheet."""
    with path.open("w", encoding="utf-8", newline="") as f:
        rows = csv.writer(f)
        rows.writerow(["set", "change", "song", "on the playlist now", "instead"])
        for plan in plans:
            rows.writerows([plan.name, *change] for change in plan.changes)


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="folder for the table and what TIDAL answered",
    )
    parser.add_argument(
        "--apply", action="store_true", help="fill the playlists that would change"
    )
    parser.add_argument(
        "--only", action="append", default=[], metavar="SET", help="only this set"
    )
    parser.add_argument(
        "--skip", action="append", default=[], metavar="SET", help="leave this set"
    )
    args = parser.parse_args()

    td = get_tidal_client()
    if td is None:
        print("TIDAL settings are missing (see above).", file=sys.stderr)
        return 1
    args.out.expanduser().mkdir(parents=True, exist_ok=True)
    out = args.out.expanduser()
    g = GoogleAPI.from_env()
    lists = RunLists(g)
    playlists = lists.tidal(td)
    answers = Answers(out / "tidal_rematch_cache.json", g, td)

    sheets = [
        (sheet, playlist)
        for sheet in lists.set_sheets(dt.date(1990, 1, 1))
        if (playlist := playlists.named(sheet.name)) is not None
        and (not args.only or sheet.name in args.only)
        and sheet.name not in args.skip
    ]
    plans: list[Plan] = []
    failed = 0
    try:
        for number, (sheet, playlist) in enumerate(sheets, start=1):
            try:
                songs = answers.songs(sheet.sheet_id)
                plan = plan_set(sheet.name, playlist.id, songs, answers)
                if plan.changes:
                    plans.append(plan)
                note = f"{len(plan.changes)} change(s)"
                if plan.changes and not plan.track_ids:
                    note = "no song matches: left alone"
                elif plan.changes and args.apply:
                    playlists.fill(
                        sheet.name, plan.track_ids, DEFAULT_PLAYLIST_DESCRIPTION
                    )
                    answers.filled(playlist.id, plan.track_ids)
                    note += ", filled"
            except Exception as exc:  # noqa: BLE001 - the other sets go on
                failed += 1
                note = f"FAILED: {type(exc).__name__}: {exc}"
            print(f"{number}/{len(sheets)}  {sheet.name}: {note}", flush=True)
    finally:
        answers.save()
        write_table(out / "tidal_rematch.csv", plans)

    counts = {
        change: sum(c[0] == change for p in plans for c in p.changes)
        for change in ("add", "replace", "remove")
    }
    print(
        f"\n{len(plans)} of {len(sheets)} playlists differ: {counts['add']} songs "
        f"added, {counts['replace']} replaced, {counts['remove']} removed. "
        f"{failed} failed.\nThe list is in {out / 'tidal_rematch.csv'}"
    )
    if not args.apply:
        print("Nothing changed. --apply fills them.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
