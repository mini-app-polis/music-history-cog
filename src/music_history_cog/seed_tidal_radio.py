"""Seed the TIDAL radio playlist from the newest TIDAL set playlists.

The radio is fed only when a new set's playlist is created; the backfill
that built every old set's TIDAL playlist never feeds it, so the radio
started empty. This fills it once, as if the newest sets had arrived in
order: their tracks, oldest set first and each set in play order, keeping
the newest :data:`~music_history_cog.tidal_sync.RADIO_LIMIT`. After this,
new sets keep it current as they do Spotify's.

Set playlists are the owner's playlists named ``YYYY-MM-DD ...``; their date
orders them. Whatever is on the radio is replaced.

Dry run (logs the plan, changes nothing), then apply::

    doppler run -p music-history-cog -c prd -- uv run python -m music_history_cog.seed_tidal_radio
    doppler run -p music-history-cog -c prd -- uv run python -m music_history_cog.seed_tidal_radio --apply
"""

from __future__ import annotations

import argparse
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field

from mini_app_polis import logger as logger_mod

from .tidal_sync import RADIO_LIMIT, get_tidal_client, radio_playlist_id

log = logger_mod.get_logger()

#: A set playlist's name: the set's date first.
SET_NAME = re.compile(r"^\d{4}-\d{2}-\d{2} ")


@dataclass
class Seed:
    """What the radio would hold."""

    #: Track ids, oldest first, at most the limit.
    track_ids: list[str] = field(default_factory=list)
    #: The set playlists drawn on, oldest first.
    sets: list[str] = field(default_factory=list)


def set_playlists(playlists: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    """The ``(id, name)`` set playlists among ``playlists``, newest first."""
    found = [(pid, name) for pid, name in playlists if SET_NAME.match(name)]
    return sorted(found, key=lambda p: p[1], reverse=True)


def plan_seed(
    newest_first: Sequence[tuple[str, str]],
    tracks_of: Callable[[str], list[str]],
    limit: int = RADIO_LIMIT,
) -> Seed:
    """The radio's tracks: the newest sets' tracks, read newest set first
    until ``limit`` are gathered, then laid out oldest set first."""
    taken: list[tuple[str, list[str]]] = []
    count = 0
    for pid, name in newest_first:
        if count >= limit:
            break
        ids = tracks_of(pid)
        if ids:
            taken.append((name, ids))
            count += len(ids)
    taken.reverse()
    track_ids = [tid for _name, ids in taken for tid in ids]
    return Seed(
        track_ids=track_ids[-limit:] if limit > 0 else [], sets=[n for n, _ in taken]
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Log the plan; with ``--apply``, fill the radio. Returns the exit code."""
    parser = argparse.ArgumentParser(
        prog="seed_tidal_radio",
        description="Fill the TIDAL radio playlist from the newest set playlists.",
    )
    parser.add_argument(
        "--apply", action="store_true", help="Fill it (default: dry run)."
    )
    args = parser.parse_args(argv)

    radio_id = radio_playlist_id()
    if not radio_id:
        log.error("TIDAL_RADIO_PLAYLIST_ID is not set.")
        return 1
    td = get_tidal_client()
    if td is None:
        log.error("TIDAL client could not be built (see the log).")
        return 1

    playlists = set_playlists((p.id, p.name) for p in td.owned_playlists())
    seed = plan_seed(
        playlists, lambda pid: [i.track_id for i in td.playlist_items(pid)]
    )
    current = len(td.playlist_items(radio_id))

    log.info("Sets drawn on (oldest first): %s", ", ".join(seed.sets) or "none")
    log.info(
        "Radio holds %d tracks; seeding would leave %d.", current, len(seed.track_ids)
    )
    if not args.apply:
        log.info("Dry run: nothing changed. Run again with --apply to seed.")
        return 0
    if not seed.track_ids:
        log.error("No set playlist has tracks: nothing to seed.")
        return 1

    td.clear_playlist(radio_id)
    td.add_tracks(radio_id, seed.track_ids)
    log.info("✅ TIDAL radio seeded with %d tracks.", len(seed.track_ids))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
