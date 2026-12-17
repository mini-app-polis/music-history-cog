"""Rename the old "YYYY-MM-DD History Set" Spotify playlists to their sets' names.

Before Spotify moved into this cog's lineage, each set's playlist was named
for its date ("2026-03-08 History Set"). Every playlist since is named for
its set ("2026-03-08 MADjam", the set's ``source_file``), and the site, the
repair pass and SwingStation publishing all find a set's playlist by that
name, so the old ones were linked from nothing and would be rebuilt as
duplicates. This renames each to the name of the one set played that day.

A playlist is left as it is, and listed, when no set or more than one set
has its date, or when a playlist with the new name already exists. The sets
come from the public ``GET /v1/sets``.

Dry run (prints the plan, changes nothing), then apply::

    doppler run -p music-history-cog -c prd -- uv run python -m music_history_cog.rename_history_playlists
    doppler run -p music-history-cog -c prd -- uv run python -m music_history_cog.rename_history_playlists --apply

The playlist snapshot on the API picks the new names up in the next sweep.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

#: The old naming: a set's date, then "History Set".
HISTORY_NAME = re.compile(r"^(\d{4}-\d{2}-\d{2}) History Set$")
#: Where the sets are read when KAIANO_API_BASE_URL is not set.
DEFAULT_API_URL = "https://api.kaianolevine.com"
_PAGE = 200


@dataclass
class Plan:
    """What the rename would do."""

    #: ``(playlist id, old name, new name)``
    renames: list[tuple[str, str, str]] = field(default_factory=list)
    #: ``(old name, why it is left as it is)``
    left: list[tuple[str, str]] = field(default_factory=list)


def set_name(source_file: str) -> str:
    """A set's playlist name: its source file without ``.csv``."""
    name = source_file.strip()
    return name[:-4] if name.lower().endswith(".csv") else name


def plan_renames(playlists: Iterable[dict[str, Any]], sets: Iterable[str]) -> Plan:
    """Which old playlists become which set names.

    ``playlists`` are Spotify playlist objects (``id``, ``name``); ``sets``
    are the sets' source files, each starting with its date.
    """
    by_date: dict[str, list[str]] = defaultdict(list)
    for source_file in sets:
        name = set_name(source_file)
        if name:
            by_date[name[:10]].append(name)
    taken = {str(p.get("name") or "").strip() for p in playlists}

    plan = Plan()
    for playlist in playlists:
        old = str(playlist.get("name") or "").strip()
        match = HISTORY_NAME.match(old)
        if not match:
            continue
        names = sorted(set(by_date.get(match.group(1), [])))
        if not names:
            plan.left.append((old, "no set on that date"))
        elif len(names) > 1:
            plan.left.append((old, f"{len(names)} sets that date: {', '.join(names)}"))
        elif names[0] in taken:
            plan.left.append((old, f"a playlist named {names[0]!r} already exists"))
        else:
            plan.renames.append((str(playlist["id"]), old, names[0]))
            taken.add(names[0])
    plan.renames.sort(key=lambda r: r[1])
    plan.left.sort()
    return plan


def fetch_set_names(base_url: str, http: httpx.Client | None = None) -> list[str]:
    """Every set's source file, from the public ``GET /v1/sets``."""
    client = http or httpx.Client(timeout=30.0)
    names: list[str] = []
    offset = 0
    while True:
        response = client.get(
            f"{base_url.rstrip('/')}/v1/sets",
            params={"limit": _PAGE, "offset": offset},
        )
        response.raise_for_status()
        page = response.json().get("data") or []
        names.extend(str(s["source_file"]) for s in page if s.get("source_file"))
        if len(page) < _PAGE:
            return names
        offset += _PAGE


def main(argv: Sequence[str] | None = None) -> int:
    """Print the plan; with ``--apply``, rename. Returns the exit code."""
    parser = argparse.ArgumentParser(
        prog="rename_history_playlists",
        description="Rename 'YYYY-MM-DD History Set' playlists to their sets' names.",
    )
    parser.add_argument(
        "--apply", action="store_true", help="Rename (default: dry run)."
    )
    args = parser.parse_args(argv)

    from music_history_cog.spotify_sync import fetch_all_playlists, get_spotify_client

    sp = get_spotify_client()
    if sp is None:
        print("Spotify client could not be built (see the log).", file=sys.stderr)
        return 1
    base_url = os.environ.get("KAIANO_API_BASE_URL") or DEFAULT_API_URL
    plan = plan_renames(fetch_all_playlists(sp), fetch_set_names(base_url))

    for _id, old, new in plan.renames:
        print(f"rename  {old}  ->  {new}")
    for old, why in plan.left:
        print(f"leave   {old}  ({why})")
    print(f"{len(plan.renames)} to rename, {len(plan.left)} left as they are.")
    if not args.apply:
        print("Dry run: nothing changed. Run again with --apply to rename.")
        return 0

    failed = 0
    for playlist_id, old, new in plan.renames:
        try:
            sp.client.playlist_change_details(playlist_id, name=new)
        except Exception as exc:  # noqa: BLE001 - report each and carry on
            failed += 1
            print(f"failed  {old}: {exc}", file=sys.stderr)
    print(f"Renamed {len(plan.renames) - failed} of {len(plan.renames)}.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
