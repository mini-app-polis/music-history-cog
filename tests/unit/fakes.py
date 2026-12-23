"""Stand-ins the unit tests share: a playlist service, and a run's lists."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from music_history_cog.playlists import Playlist, Playlists
from music_history_cog.tidal_sync import TidalPlaylists


class FakeService:
    """A music service's playlists, kept in memory.

    ``steps`` is every call that changed something, in order. ``fail`` names
    a method, and which of its calls raises.
    """

    def __init__(self, *playlists: Playlist) -> None:
        self.playlists = {p.id: p for p in playlists}
        self.tracks: dict[str, list[str]] = {p.id: [] for p in playlists}
        self.steps: list[tuple] = []
        self.listings = 0
        self._faults: dict[str, dict[int, Exception]] = {}
        self._calls: dict[str, int] = {}

    def fail(self, method: str, exc: Exception, *, call: int = 1) -> None:
        self._faults.setdefault(method, {})[call] = exc

    def _enter(self, method: str) -> None:
        self._calls[method] = self._calls.get(method, 0) + 1
        fault = self._faults.get(method, {}).get(self._calls[method])
        if fault is not None:
            raise fault

    def named(self, name: str) -> Playlist:
        return next(p for p in self.playlists.values() if p.name == name)

    def listing(self) -> list[Playlist]:
        self._enter("listing")
        self.listings += 1
        return list(self.playlists.values())

    def read(self, playlist_id: str) -> Playlist:
        self._enter("read")
        playlist = self.playlists[playlist_id]
        return replace(playlist, tracks_total=len(self.tracks[playlist_id]))

    def create(self, name: str, description: str) -> str:
        self._enter("create")
        playlist_id = f"new-{len(self.playlists) + 1}"
        self.playlists[playlist_id] = Playlist(playlist_id, name, description)
        self.tracks[playlist_id] = []
        self.steps.append(("create", name, description))
        return playlist_id

    def clear(self, playlist_id: str) -> None:
        self._enter("clear")
        self.tracks[playlist_id] = []
        self.steps.append(("clear", playlist_id))

    def add(self, playlist_id: str, track_ids: list[str]) -> None:
        self._enter("add")
        self.tracks[playlist_id] += track_ids
        self.steps.append(("add", playlist_id, track_ids))

    def describe(self, playlist_id: str, description: str) -> None:
        self._enter("describe")
        old = self.playlists[playlist_id]
        self.playlists[playlist_id] = replace(old, description=description)
        self.steps.append(("describe", playlist_id, description))


class FakeLists:
    """A run's lists, as RunLists has them, given rather than read."""

    def __init__(
        self,
        sheets: list | None = None,
        *,
        held: dict | None = None,
        spotify: FakeService | None = None,
    ) -> None:
        self.sheets = sheets if sheets is not None else []
        self.held = held if held is not None else {}
        self.service = spotify or FakeService()
        self._spotify = Playlists(self.service)
        self.error: Exception | None = None
        self.api_reads = 0
        self.recorded: list[Any] = []

    def set_sheets(self, _since) -> list:
        if self.error is not None:
            raise self.error
        return self.sheets

    def api_sets(self) -> dict:
        self.api_reads += 1
        return self.held

    def record_set(self, item: Any) -> None:
        self.recorded.append(item)

    def spotify(self, _sp) -> Playlists:
        return self._spotify

    def tidal(self, td) -> Playlists:
        return Playlists(TidalPlaylists(td))
