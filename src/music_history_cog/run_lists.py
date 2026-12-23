"""What a run works from: each list read once, and kept as the run changes it.

A sweep has several steps, and most need the same lists: the set sheets in
Drive, the sets the API holds, the playlists on each music service. Each is
read the first time a step asks and shared by every step after it. A step
that changes something puts the change in the list, so a later step in the
same run sees it.

The lists belong to one run and go with it. A list that cannot be read raises
for the step that asked and is not kept: that step reports it, the others
carry on, and the next one to ask tries again.

A new music service adds its :class:`~music_history_cog.playlists.PlaylistService`
and a method here.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from mini_app_polis.api.contract import SetListItem
from mini_app_polis.google import GoogleAPI

from .api_client import api_client
from .playlists import Playlists
from .repair import SetSheet, year_folders, year_sheets
from .spotify_sync import SpotifyPlaylists
from .tidal_sync import TidalPlaylists

#: Largest page GET /v1/sets serves.
SETS_PAGE = 200


class RunLists:
    """The lists of one run."""

    def __init__(self, g: GoogleAPI) -> None:
        self._g = g
        self._folders: list[tuple[int, str]] | None = None
        self._sheets: dict[str, list[SetSheet]] = {}
        self._api_sets: dict[str, SetListItem] | None = None
        self._spotify: Playlists | None = None
        self._tidal: Playlists | None = None

    def set_sheets(self, since: dt.date) -> list[SetSheet]:
        """Set sheets in the year folders dated ``since`` or later, newest
        first. Only the years asked for are read, each once."""
        if self._folders is None:
            self._folders = year_folders(self._g)
        sheets: list[SetSheet] = []
        for year, folder_id in self._folders:
            if year < since.year:
                continue
            if folder_id not in self._sheets:
                self._sheets[folder_id] = year_sheets(self._g, folder_id)
            sheets += [s for s in self._sheets[folder_id] if s.set_date >= since]
        sheets.sort(key=lambda s: (s.set_date, s.name), reverse=True)
        return sheets

    def api_sets(self) -> dict[str, SetListItem]:
        """Every set the API holds, by its source file: the set's name."""
        if self._api_sets is None:
            client = api_client()
            held: dict[str, SetListItem] = {}
            offset = 0
            while True:
                page = client.list_sets(limit=SETS_PAGE, offset=offset)
                held.update({s.source_file: s for s in page if s.source_file})
                if len(page) < SETS_PAGE:
                    break
                offset += SETS_PAGE
            self._api_sets = held
        return self._api_sets

    def record_set(self, item: SetListItem) -> None:
        """Note a set the run sent to the API, or changed there."""
        if self._api_sets is not None and item.source_file:
            self._api_sets[item.source_file] = item

    def spotify(self, sp: Any) -> Playlists:
        """The playlists on the owner's Spotify account."""
        if self._spotify is None:
            self._spotify = Playlists(SpotifyPlaylists(sp))
        return self._spotify

    def tidal(self, td: Any) -> Playlists:
        """The playlists on the owner's TIDAL account."""
        if self._tidal is None:
            self._tidal = Playlists(TidalPlaylists(td))
        return self._tidal
