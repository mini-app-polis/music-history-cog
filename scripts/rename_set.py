"""
Rename a set where its name is kept: its sheet (moved to its new year's
folder), its Spotify playlist and its TIDAL playlist.

A set's name is its identity (docs/PIPELINE.md, "Naming a set's file"), so all
of these must carry it, and so must the set's ``source_file`` and ``set_date``
in the API, which are changed there. SwingStation keeps what it has: it
shows the real date and time, not the set's name.

Everything is found and checked before anything changes. A part already
renamed is left alone, so a run that failed part way can be run again.

Dry run, then apply:
    doppler run -p music-history-cog -c prd -- uv run python scripts/rename_set.py "2026-01-01 Venue" "2025-12-31 Venue"
    doppler run -p music-history-cog -c prd -- uv run python scripts/rename_set.py "2026-01-01 Venue" "2025-12-31 Venue" --apply
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from typing import Any

from mini_app_polis.google import GoogleAPI

import music_history_cog.config as config
from music_history_cog.repair import FOLDER_MIME, SHEET_MIME, set_name
from music_history_cog.spotify_sync import get_spotify_client
from music_history_cog.tidal_sync import get_tidal_client

#: What the Lambda's environment sets; not in Doppler.
REDIRECT_URI = "http://127.0.0.1:8888/callback"

Step = tuple[str, Callable[[], Any]]


class CannotRename(RuntimeError):
    """A part of the set is missing, or the new name is taken."""


def _pick(what: str, found: dict[str, Any], old: str, new: str) -> Any | None:
    """The part named ``old``, or None when it is already named ``new``."""
    if old in found and new in found:
        raise CannotRename(f"{what}: both names exist")
    if old in found:
        return found[old]
    if new in found:
        return None
    raise CannotRename(f"{what}: neither name was found")


def plan(g: Any, sp: Any, td: Any, old: str, new: str) -> list[Step]:
    """What is left to rename, in order; raises before anything changes."""
    years = {
        f.name: f.id
        for f in g.drive.list_files(config.DJ_SETS_FOLDER_ID, include_folders=True)
        if f.mime_type == FOLDER_MIME
    }
    old_folder, new_folder = years.get(old[:4]), years.get(new[:4])
    if old_folder is None or new_folder is None:
        raise CannotRename(f"no year folder for {old[:4]} or {new[:4]}")
    sheets = {
        set_name(f.name or ""): f.id
        for folder in {old_folder, new_folder}
        for f in g.drive.list_files(folder, include_folders=False)
        if f.mime_type == SHEET_MIME
    }
    steps: list[Step] = []
    sheet = _pick("sheet", sheets, old, new)
    if sheet is not None:
        if new_folder != old_folder:
            steps.append(
                (
                    f"sheet: move to {new[:4]}",
                    lambda: g.drive.move_file(sheet, new_parent_id=new_folder),
                )
            )
        steps.append(("sheet: rename", lambda: g.drive.rename_file(sheet, new)))

    def named(playlist_of: Callable[[str], Any]) -> dict[str, Any]:
        return {n: p for n in (old, new) if (p := playlist_of(n)) is not None}

    on_spotify = _pick("Spotify", named(sp.find_playlist_by_name), old, new)
    if on_spotify is not None:
        steps.append(
            (
                "Spotify: rename",
                lambda: sp.client.playlist_change_details(on_spotify["id"], name=new),
            )
        )
    on_tidal = _pick("TIDAL", named(td.find_playlist_by_name), old, new)
    if on_tidal is not None:
        body = {
            "data": {
                "id": on_tidal.id,
                "type": "playlists",
                "attributes": {"name": new},
            }
        }
        steps.append(
            (
                "TIDAL: rename",
                lambda: td._api(
                    "PATCH",
                    f"/playlists/{on_tidal.id}",
                    user=True,
                    context="renaming a TIDAL playlist",
                    body=body,
                ),
            )
        )
    return steps


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("old", help="the set's name now")
    parser.add_argument("new", help="its new name")
    parser.add_argument("--apply", action="store_true", help="rename (default: list)")
    args = parser.parse_args()

    os.environ.setdefault("SPOTIPY_REDIRECT_URI", REDIRECT_URI)
    sp, td = get_spotify_client(), get_tidal_client()
    if sp is None or td is None:
        print("Spotify and TIDAL must both be set up", file=sys.stderr)
        return 1
    try:
        steps = plan(GoogleAPI.from_env(), sp, td, args.old, args.new)
    except CannotRename as exc:
        print(f"Nothing changed. {exc}", file=sys.stderr)
        return 1
    if not steps:
        print("Already renamed everywhere.")
        return 0
    for what, do in steps:
        if args.apply:
            do()
        print(f"{'done ' if args.apply else 'would'}  {what}")
    if not args.apply:
        print("\nNothing changed. Run again with --apply.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
