"""A service's playlists: read once a run, and filled so a failure shows.

Spotify and TIDAL each give a :class:`PlaylistService`: how to list, read,
create, clear, add to and describe a playlist there. :class:`Playlists` does
the rest once, for both: it holds the account's playlists for the run, so no
step lists them again, and fills a set's playlist.

**Unfinished playlists.** Songs go on in several requests, and any of them can
fail, or the run can stop between two. So a playlist says in its own
description that it is unfinished before its songs change, and stops saying it
only once they are all in. The repair pass finds the ones left saying it and
fills them again. The mark is the only record there is, and it is on the
playlist itself, so it holds however the run ended.
"""

from __future__ import annotations

import html
from dataclasses import dataclass
from typing import Any, Protocol

from mini_app_polis import logger as logger_mod

log = logger_mod.get_logger()

#: What starts an unfinished playlist's description. A new set's playlist
#: says so, because its songs go on the radio playlist once it is finished,
#: and a refilled one's do not.
UNFINISHED_NEW = "Songs are still being added."
UNFINISHED_REFILL = "Songs are being updated."


class UnfinishedPlaylist(RuntimeError):
    """A set's playlist is not finished, so nothing should link to it yet."""


@dataclass(frozen=True)
class Playlist:
    """One of the owner's playlists, on either service."""

    id: str
    name: str
    description: str = ""
    tracks_total: int = 0
    #: The playlist as the service gave it, for a snapshot of it.
    raw: Any = None

    @property
    def unfinished(self) -> bool:
        """Whether its songs were left part way through a change."""
        return self.description.startswith((UNFINISHED_NEW, UNFINISHED_REFILL))

    @property
    def unfinished_new(self) -> bool:
        """Whether it was never finished at all."""
        return self.description.startswith(UNFINISHED_NEW)

    def described_as(self, description: str) -> bool:
        """Whether its description is this one. Spotify hands a description
        back with some characters escaped."""
        return html.unescape(self.description) == description


class PlaylistService(Protocol):
    """What a music service has to offer for its playlists to be kept."""

    def listing(self) -> list[Playlist]:
        """Every playlist on the owner's account."""

    def read(self, playlist_id: str) -> Playlist:
        """One playlist as it is now."""

    def create(self, name: str, description: str) -> str:
        """Create a playlist; its id."""

    def clear(self, playlist_id: str) -> None:
        """Take every song off a playlist."""

    def add(self, playlist_id: str, track_ids: list[str]) -> None:
        """Add songs to a playlist, in order."""

    def describe(self, playlist_id: str, description: str) -> None:
        """Set a playlist's description."""


class Playlists:
    """The owner's playlists on one service, for one run."""

    def __init__(self, service: PlaylistService) -> None:
        self.service = service
        self._listed: list[Playlist] | None = None

    def all(self) -> list[Playlist]:
        """Every playlist, listed the first time it is asked for. A listing
        that fails raises and is not kept, so the next step tries again."""
        if self._listed is None:
            self._listed = list(self.service.listing())
        return self._listed

    def named(self, name: str) -> Playlist | None:
        """The playlist named exactly ``name``, if there is one."""
        return next((p for p in self.all() if p.name == name), None)

    def refresh(self, playlist_id: str, description: str | None = None) -> None:
        """Note that a playlist changed, by reading that one again.

        ``description`` is what was just written, which a service can take a
        moment to give back. A playlist that cannot be read drops the whole
        list, to be read again by the next step that needs it: never raises.
        """
        if self._listed is None:
            return
        try:
            now = self.service.read(playlist_id)
        except Exception as exc:  # noqa: BLE001 - the list is read again
            log.warning("Playlist %s could not be read again: %s", playlist_id, exc)
            self._listed = None
            return
        if description is not None:
            now = Playlist(now.id, now.name, description, now.tracks_total, now.raw)
        for index, playlist in enumerate(self._listed):
            if playlist.id == playlist_id:
                self._listed[index] = now
                return
        self._listed.append(now)

    def describe(self, playlist_id: str, description: str) -> None:
        """Set a playlist's description, here and there."""
        self.service.describe(playlist_id, description)
        self.refresh(playlist_id, description)

    def mark_unfinished(self, playlist: Playlist) -> None:
        """Say that a finished playlist has to be filled again."""
        self.describe(
            playlist.id, f"{UNFINISHED_REFILL} {html.unescape(playlist.description)}"
        )

    def fill(self, name: str, track_ids: list[str], description: str) -> bool:
        """Give the playlist named ``name`` exactly these songs, creating it
        if there is none. Whether it is a new one, or one that was never
        finished: only then are its songs new to the radio.

        Raises when any step fails, and leaves the playlist saying it is
        unfinished.
        """
        unique = list(dict.fromkeys(track_ids))
        existing = self.named(name)
        new = existing is None or existing.unfinished_new
        unfinished = f"{UNFINISHED_NEW if new else UNFINISHED_REFILL} {description}"
        said = unfinished
        if existing is None:
            playlist_id = self.service.create(name, unfinished)
        else:
            playlist_id = existing.id
            if not existing.unfinished:
                self.service.describe(playlist_id, unfinished)
        try:
            if existing is not None:
                self.service.clear(playlist_id)
            self.service.add(playlist_id, unique)
            self.service.describe(playlist_id, description)
            said = description
        finally:
            self.refresh(playlist_id, said)
        return new
