"""Fakes and event builders for the integration suite. See conftest.py."""

from __future__ import annotations

import csv
import datetime as dt
import itertools
import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import httpx
import respx
from mini_app_polis.deadline import RunDeadlineReached, remaining_seconds
from mini_app_polis.google.types import DriveFile
from mini_app_polis.swingstation import (
    PublishedSet,
    SocialSet,
    SwingStationEvent,
    UploadResult,
)
from mini_app_polis.tidal import TidalPlaylist, TidalTrack

API_BASE = "https://api.deejay.test"
API_KEY = "music-history-cog-test-key"

SOURCE_FOLDER = "folder-csv-source"
DJ_SETS_FOLDER = "folder-dj-sets"
VDJ_HISTORY_FOLDER = "folder-vdj-history"

FOLDER_MIME = "application/vnd.google-apps.folder"
SHEET_MIME = "application/vnd.google-apps.spreadsheet"


# ── Google Drive / Sheets ────────────────────────────────────────────────


def _refuse_past_deadline(method: str) -> None:
    """What the real facade does inside ``run_deadline``: no call starts
    once the deadline has passed. A call already started runs to the end."""
    remaining = remaining_seconds()
    if remaining is not None and remaining <= 0:
        raise RunDeadlineReached(f"Run deadline reached while calling {method}")


@dataclass
class _Node:
    id: str
    name: str
    parents: list[str]
    mime_type: str
    content: str = ""


@dataclass
class _Fault:
    exc: BaseException
    times: int | None  # None: every call


class FakeSheets:
    """The Sheets calls the flows make, over the sheets FakeDrive creates."""

    def __init__(self) -> None:
        self.values: dict[str, list[list[str]]] = {}
        self.formatted: list[str] = []
        self.reads: list[str] = []
        self.formatter = SimpleNamespace(apply_formatting_to_sheet=self._format)
        self._delays: dict[str, float] = {}

    def slow(self, method: str, seconds: float) -> None:
        self._delays[method] = seconds

    def _enter(self, method: str) -> None:
        _refuse_past_deadline(method)
        delay = self._delays.get(method)
        if delay:
            time.sleep(delay)

    def _format(self, spreadsheet_id: str) -> None:
        self._enter("apply_formatting_to_sheet")
        self.formatted.append(spreadsheet_id)

    def get_metadata(self, spreadsheet_id: str, fields: str | None = None) -> dict:  # noqa: ARG002
        self._enter("get_metadata")
        if spreadsheet_id not in self.values:
            raise RuntimeError(f"404: spreadsheet {spreadsheet_id} not found")
        return {"sheets": [{"properties": {"title": "Sheet1"}}]}

    def read_values(self, spreadsheet_id: str, a1_range: str) -> list[list[str]]:  # noqa: ARG002
        self._enter("read_values")
        self.reads.append(spreadsheet_id)
        return [list(row) for row in self.values.get(spreadsheet_id, [])]


class FakeDrive:
    """An in-memory Drive holding the folders the flows read and write.

    Implements the ``DriveFacade`` methods music-history-cog calls, with the
    facade's semantics where they matter: a CSV upload becomes a Google
    Sheet named after the uploaded file, ``get_all_m3u_files`` is
    newest-first by name, and listings exclude trashed and (by default)
    folder entries.

    ``fail(method, exc, times=n)`` makes the next ``n`` calls to a method
    raise, for the failure paths. ``slow(method, s)`` makes each call take
    ``s`` seconds. Past a ``run_deadline``, every call is refused with
    ``RunDeadlineReached``, as the facade's retry loop refuses it.
    """

    def __init__(self, sheets: FakeSheets) -> None:
        self._sheets = sheets
        self._ids = itertools.count(1)
        self.nodes: dict[str, _Node] = {}
        self._faults: dict[str, _Fault] = {}
        self._delays: dict[str, float] = {}
        self.calls: list[str] = []
        for folder_id in (SOURCE_FOLDER, DJ_SETS_FOLDER, VDJ_HISTORY_FOLDER):
            self.nodes[folder_id] = _Node(folder_id, folder_id, [], FOLDER_MIME)
        # The facade's own ``service`` escape hatch, used for a parents read.
        self.service = SimpleNamespace(files=lambda: _FilesResource(self))

    # ── test controls ────────────────────────────────────────────────────

    def add_file(
        self, folder_id: str, name: str, content: str = "", mime_type: str = "text/csv"
    ) -> str:
        file_id = f"file-{next(self._ids)}"
        self.nodes[file_id] = _Node(file_id, name, [folder_id], mime_type, content)
        return file_id

    def fail(self, method: str, exc: BaseException, *, times: int | None = 1) -> None:
        self._faults[method] = _Fault(exc, times)

    def add_sheet(self, folder_id: str, name: str, csv_text: str) -> str:
        """A set sheet an earlier run left in a year folder."""
        sheet_id = self.add_file(folder_id, name, mime_type=SHEET_MIME)
        self._sheets.values[sheet_id] = [
            list(r) for r in csv.reader(line for line in csv_text.splitlines() if line)
        ]
        return sheet_id

    def slow(self, method: str, seconds: float) -> None:
        self._delays[method] = seconds

    def names_in(self, folder_id: str) -> list[str]:
        return sorted(n.name for n in self._children(folder_id, include_folders=False))

    def folder(self, parent_id: str, name: str) -> str | None:
        for n in self._children(parent_id, include_folders=True):
            if n.mime_type == FOLDER_MIME and n.name == name:
                return n.id
        return None

    def path(self, *names: str) -> str | None:
        """The id of a folder by its names under DJ_SETS, or None."""
        current: str | None = DJ_SETS_FOLDER
        for name in names:
            if current is None:
                return None
            current = self.folder(current, name)
        return current

    def sheets_in(self, folder_id: str) -> list[_Node]:
        return [
            n
            for n in self._children(folder_id, include_folders=False)
            if n.mime_type == SHEET_MIME
        ]

    # ── internals ────────────────────────────────────────────────────────

    def _enter(self, method: str) -> None:
        self.calls.append(method)
        _refuse_past_deadline(method)
        delay = self._delays.get(method)
        if delay:
            time.sleep(delay)
        fault = self._faults.get(method)
        if fault is None:
            return
        if fault.times is not None:
            fault.times -= 1
            if fault.times <= 0:
                del self._faults[method]
        raise fault.exc

    def _children(self, folder_id: str, *, include_folders: bool) -> list[_Node]:
        return [
            n
            for n in self.nodes.values()
            if folder_id in n.parents
            and (include_folders or n.mime_type != FOLDER_MIME)
        ]

    def _get(self, file_id: str) -> _Node:
        try:
            return self.nodes[file_id]
        except KeyError:
            raise RuntimeError(f"404: file {file_id} not found") from None

    # ── DriveFacade surface ─────────────────────────────────────────────

    def list_files(
        self,
        folder_id: str,
        *,
        include_folders: bool = True,
        trashed: bool = False,  # noqa: ARG002 — nothing here is ever trashed
        name_contains: str | None = None,
        **_: Any,
    ) -> list[DriveFile]:
        self._enter("list_files")
        return [
            DriveFile(id=n.id, name=n.name, mime_type=n.mime_type)
            for n in self._children(folder_id, include_folders=include_folders)
            if name_contains is None or name_contains in n.name
        ]

    def ensure_folder(self, parent_id: str, name: str) -> str:
        self._enter("ensure_folder")
        existing = self.folder(parent_id, name)
        if existing:
            return existing
        folder_id = f"folder-{next(self._ids)}"
        self.nodes[folder_id] = _Node(folder_id, name, [parent_id], FOLDER_MIME)
        return folder_id

    def rename_file(self, file_id: str, new_name: str) -> None:
        self._enter("rename_file")
        self._get(file_id).name = new_name

    def move_file(
        self, file_id: str, *, new_parent_id: str, remove_from_parents: bool = True
    ) -> None:
        self._enter("move_file")
        node = self._get(file_id)
        node.parents = (
            [new_parent_id] if remove_from_parents else [*node.parents, new_parent_id]
        )

    def delete_file(self, file_id: str) -> None:
        self._enter("delete_file")
        self.nodes.pop(file_id, None)

    def download_file(self, file_id: str, destination: str) -> None:
        self._enter("download_file")
        with open(destination, "w", encoding="utf-8") as f:
            f.write(self._get(file_id).content)

    def upload_csv_as_google_sheet(
        self, filepath: str, *, parent_id: str, dest_name: str | None = None
    ) -> str:
        self._enter("upload_csv_as_google_sheet")
        with open(filepath, encoding="utf-8", newline="") as f:
            rows = [list(r) for r in csv.reader(f)]
        name = dest_name or os.path.basename(filepath)
        sheet_id = f"sheet-{next(self._ids)}"
        self.nodes[sheet_id] = _Node(sheet_id, name, [parent_id], SHEET_MIME)
        self._sheets.values[sheet_id] = rows
        return sheet_id

    def get_all_m3u_files(self, folder_id: str | None = None) -> list[dict]:
        # The facade's semantics since common-python-utils 5.19: a failed
        # listing raises, only names ending in .m3u count, newest first.
        if not folder_id:
            raise ValueError("No VirtualDJ history folder")
        files = [
            f
            for f in self.list_files(
                folder_id, include_folders=False, name_contains=".m3u"
            )
            if (f.name or "").lower().endswith(".m3u")
        ]
        files.sort(key=lambda f: f.name or "", reverse=True)
        return [{"id": f.id, "name": f.name} for f in files]

    def download_m3u_file_data(
        self,
        file_id: str,
        *,
        encoding: str = "utf-8",  # noqa: ARG002
    ) -> list[str]:
        self._enter("download_m3u_file_data")
        return self._get(file_id).content.splitlines()


class _FilesResource:
    def __init__(self, drive: FakeDrive) -> None:
        self._drive = drive

    def get(self, fileId: str, fields: str = "") -> Any:  # noqa: N803, ARG002 — Drive's own spelling
        node = self._drive._get(fileId)
        return SimpleNamespace(execute=lambda: {"parents": list(node.parents)})


@dataclass
class FakeGoogle:
    drive: FakeDrive
    sheets: FakeSheets
    gspread: Any = None


# ── api-kaianolevine-com ─────────────────────────────────────────────────


@dataclass
class FakeApi:
    """The API routes this cog calls, recorded, over respx.

    ``calls[path]`` holds each request body that reached a route, in order,
    whether it was answered with success or with an injected failure.
    ``sets`` is what ``GET /v1/sets`` lists: every set ingested successfully,
    plus any a test seeds with :meth:`has_set`.
    """

    router: respx.MockRouter
    calls: dict[str, list[dict]] = field(default_factory=dict)
    sets: list[dict] = field(default_factory=list)
    stats_readings: list[dict] = field(default_factory=list)
    #: What ``GET /v1/venues/aliases`` answers: ``(alias, venue)`` pairs.
    venue_aliases: list[tuple[str, str]] = field(default_factory=list)
    auth: list[str] = field(default_factory=list)
    hosts: list[str] = field(default_factory=list)
    _faults: dict[str, list[int]] = field(default_factory=dict)
    _delays: dict[str, float] = field(default_factory=dict)

    def fail(self, path: str, status: int, *, times: int = 1) -> None:
        self._faults.setdefault(path, []).extend([status] * times)

    def slow(self, path: str, seconds: float) -> None:
        self._delays[path] = seconds

    def bodies(self, path: str) -> list[dict]:
        return self.calls.get(path, [])

    def has_set(self, source_file: str, set_date: str, venue: str = "Venue") -> None:
        self.sets.append(
            {
                "id": f"00000000-0000-4000-8000-{len(self.sets):012d}",
                "source_file": source_file,
                "set_date": set_date,
                "venue": venue,
            }
        )

    def _store_stats(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        self.calls.setdefault("/v1/swingstation/stats", []).append(body)
        now = dt.datetime.now(dt.UTC).isoformat()
        self.stats_readings.append({**body, "captured_at": now})
        return httpx.Response(
            200,
            json={
                "data": {"captured_at": now},
                "meta": {"count": 1, "total": 1, "version": "test"},
            },
        )

    def _aliases(self, _request: httpx.Request) -> httpx.Response:
        pending = self._faults.get("GET /v1/venues/aliases")
        if pending:
            return httpx.Response(pending.pop(0), json={"detail": "injected"})
        data = [{"alias": a, "venue": v} for a, v in self.venue_aliases]
        return httpx.Response(
            200,
            json={
                "data": data,
                "meta": {"count": len(data), "total": len(data), "version": "test"},
            },
        )

    def _latest_stats(self, _request: httpx.Request) -> httpx.Response:
        if not self.stats_readings:
            return httpx.Response(404, json={"detail": "No SwingStation stats yet"})
        return httpx.Response(
            200,
            json={
                "data": self.stats_readings[-1],
                "meta": {"count": 1, "total": 1, "version": "test"},
            },
        )

    def set_named(self, source_file: str) -> dict:
        return next(s for s in self.sets if s["source_file"] == source_file)

    def _publishing(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        set_id = request.url.path.split("/")[-2]
        self.calls.setdefault("/v1/sets/publishing", []).append(body)
        row = next(s for s in self.sets if s["id"] == set_id)
        row.update(body)
        return httpx.Response(
            200,
            json={
                "data": self._set_item(row),
                "meta": {"count": 1, "total": 1, "version": "test"},
            },
        )

    @staticmethod
    def _set_item(s: dict) -> dict:
        return {
            "id": s["id"],
            "set_date": s["set_date"],
            "year": int(s["set_date"][:4]),
            "venue": s["venue"],
            "source_file": s["source_file"],
            "track_count": 1,
            **{
                k: s.get(k)
                for k in (
                    "spotify_playlist_id",
                    "spotify_playlist_url",
                    "start_time",
                    "swingstation_set_id",
                    "swingstation_url",
                )
            },
        }

    def _list_sets(self, request: httpx.Request) -> httpx.Response:
        self.calls.setdefault("GET /v1/sets", []).append(dict(request.url.params))
        pending = self._faults.get("GET /v1/sets")
        if pending:
            return httpx.Response(pending.pop(0), json={"detail": "injected failure"})
        q = request.url.params
        rows = [
            s
            for s in self.sets
            if (not q.get("date_from") or s["set_date"] >= q["date_from"])
            and (not q.get("date_to") or s["set_date"] <= q["date_to"])
        ]
        offset, limit = int(q.get("offset", 0)), int(q.get("limit", 50))
        page = rows[offset : offset + limit]
        data = [self._set_item(s) for s in page]
        return httpx.Response(
            200,
            json={
                "data": data,
                "meta": {"count": len(data), "total": len(rows), "version": "test"},
            },
        )

    def reports(self) -> list[dict]:
        """Each run report delivered, as its one Discord embed."""
        return [body["embeds"][0] for body in self.bodies("/v1/notify")]

    def severities(self) -> list[str]:
        return [e["footer"]["text"].split(" · ", 1)[0] for e in self.reports()]

    def _handler(self, path: str, data: Callable[[dict], Any]):
        def handle(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content or b"{}")
            self.calls.setdefault(path, []).append(body)
            self.auth.append(request.headers.get("Authorization", ""))
            self.hosts.append(request.url.host)
            delay = self._delays.get(path)
            if delay:
                time.sleep(delay)
            pending = self._faults.get(path)
            if pending:
                status = pending.pop(0)
                return httpx.Response(status, json={"detail": "injected failure"})
            return httpx.Response(
                200,
                json={
                    "data": data(body),
                    "meta": {"count": 1, "total": 1, "version": "test"},
                },
            )

        return handle


def _ingest_answer(api: FakeApi, body: dict) -> dict:
    api.has_set(body["source_file"], body["set_date"], body["venue"])
    return {
        "set_id": api.sets[-1]["id"],
        "tracks_created": len(body.get("tracks", [])),
        "catalog_new": len(body.get("tracks", [])),
        "catalog_updated": 0,
        "catalog_unchanged": 0,
    }


def install_api(router: respx.MockRouter, api: FakeApi, base: str) -> None:
    routes: dict[str, Callable[[dict], Any]] = {
        "/v1/ingest": lambda b: _ingest_answer(api, b),
        "/v1/live-plays": lambda b: {"inserted": len(b.get("plays", [])), "skipped": 0},
        "/v1/spotify/playlists": lambda b: {
            "upserted": len(b.get("playlists", [])),
            "unchanged": 0,
        },
        "/v1/tidal/playlists": lambda b: {
            "upserted": len(b.get("playlists", [])),
            "unchanged": 0,
        },
        "/v1/notify": lambda _b: {
            "forwarded": True,
            "event": "notify",
            "outcome": "sent",
            "reason": "test",
        },
    }
    for path, answer in routes.items():
        router.post(f"{base}{path}").mock(side_effect=api._handler(path, answer))
    router.get(f"{base}/v1/sets").mock(side_effect=api._list_sets)
    router.post(url__regex=rf"{re.escape(base)}/v1/sets/[^/]+/publishing$").mock(
        side_effect=api._publishing
    )
    router.post(f"{base}/v1/swingstation/stats").mock(side_effect=api._store_stats)
    router.get(f"{base}/v1/swingstation/stats").mock(side_effect=api._latest_stats)
    router.get(f"{base}/v1/venues/aliases").mock(side_effect=api._aliases)


# ── Spotify ──────────────────────────────────────────────────────────────


class FakeSpotify:
    """``SpotifyAPI`` as the flow uses it: search, playlists, and the raw client."""

    def __init__(self) -> None:
        self.catalog: dict[tuple[str, str], str] = {}
        self.playlists: dict[str, dict] = {}
        self.added: list[tuple[str, list[str]]] = []
        self.trimmed: list[str] = []
        self.client = SimpleNamespace(current_user_playlists=self._page)
        #: How many times the account's playlists were listed.
        self.listings = 0
        #: Songs one request takes; an add longer than this is several.
        self.batch = 100
        self._faults: dict[str, list[BaseException]] = {}

    def fail(self, method: str, exc: BaseException, *, times: int = 1) -> None:
        self._faults.setdefault(method, []).extend([exc] * times)

    def _enter(self, method: str) -> None:
        pending = self._faults.get(method)
        if pending:
            raise pending.pop(0)

    def search_track(self, artist: str, title: str) -> str | None:
        return self.catalog.get((artist, title))

    def create_playlist(self, name: str, description: str) -> str:
        self._enter("create_playlist")
        pid = f"pl-{len(self.playlists) + 1}"
        self.playlists[pid] = {
            "id": pid,
            "name": name,
            "uris": [],
            "description": description,
        }
        return pid

    def named(self, name: str) -> dict | None:
        """The playlist a test looks for, by name."""
        return next((p for p in self.playlists.values() if p["name"] == name), None)

    def get_playlist(self, playlist_id: str) -> dict:
        self._enter("get_playlist")
        return self._raw(self.playlists[playlist_id])

    def clear_playlist(self, playlist_id: str) -> None:
        self.playlists[playlist_id]["uris"] = []

    def playlist_track_uris(self, playlist_id: str) -> list[str]:
        return list(self.playlists[playlist_id]["uris"])

    def add_tracks_to_specific_playlist(
        self, playlist_id: str, uris: list[str]
    ) -> None:
        self.added.append((playlist_id, list(uris)))
        self.playlists.setdefault(
            playlist_id, {"id": playlist_id, "name": playlist_id, "uris": []}
        )
        for start in range(0, len(uris), self.batch):
            self._enter(f"add_tracks:{playlist_id}")
            self._enter(f"add_tracks:{playlist_id}:batch-{start // self.batch + 1}")
            self.playlists[playlist_id]["uris"] += uris[start : start + self.batch]

    def trim_playlist_to_limit(self, *, playlist_id: str) -> None:
        self.trimmed.append(playlist_id)

    def update_playlist_description(self, playlist_id: str, description: str) -> None:
        self.playlists[playlist_id]["description"] = description

    @staticmethod
    def _raw(p: dict) -> dict:
        return {
            "id": p["id"],
            "name": p["name"],
            "description": p.get("description", ""),
            "uri": f"spotify:playlist:{p['id']}",
            "external_urls": {
                "spotify": f"https://open.spotify.com/playlist/{p['id']}"
            },
            "public": True,
            "collaborative": False,
            "snapshot_id": "snap",
            "tracks": {"total": len(p["uris"])},
            "owner": {"id": "kaiano", "display_name": "Kaiano"},
            "type": "playlist",
        }

    def _page(self, *, limit: int, offset: int) -> dict:
        self.listings += offset == 0
        items = [self._raw(p) for p in self.playlists.values()]
        page = items[offset : offset + limit]
        return {"items": page, "next": "more" if offset + limit < len(items) else None}


class FakeTidal:
    """``TidalAPI`` as the flow uses it: search, playlists and the owner."""

    def __init__(self) -> None:
        #: (artist title query) -> what TIDAL's search answers.
        self.catalog: dict[str, list[TidalTrack]] = {}
        self.playlists: dict[str, dict] = {}
        self.searches: list[str] = []
        self.trimmed: list[tuple[str, int]] = []
        #: How many times the account's playlists were listed.
        self.listings = 0
        #: Songs one request takes; an add longer than this is several.
        self.batch = 100
        self._faults: dict[str, list[BaseException]] = {}

    def fail(self, method: str, exc: BaseException, *, times: int = 1) -> None:
        self._faults.setdefault(method, []).extend([exc] * times)

    def _enter(self, method: str) -> None:
        pending = self._faults.get(method)
        if pending:
            raise pending.pop(0)

    def search_tracks(self, query: str) -> list[TidalTrack]:
        self._enter("search_tracks")
        self.searches.append(query)
        return self.catalog.get(query, [])

    def create_playlist(self, name: str, description: str) -> str:
        self._enter("create_playlist")
        pid = f"td-{len(self.playlists) + 1}"
        self.playlists[pid] = {
            "id": pid,
            "name": name,
            "tracks": [],
            "description": description,
        }
        return pid

    def update_playlist_description(self, playlist_id: str, description: str) -> None:
        self.playlists[playlist_id]["description"] = description

    def named(self, name: str) -> TidalPlaylist | None:
        """The playlist a test looks for, by name."""
        found = (p for p in self.playlists.values() if p["name"] == name)
        return next((self._raw(p) for p in found), None)

    def get_playlist(self, playlist_id: str) -> TidalPlaylist:
        self._enter("get_playlist")
        return self._raw(self.playlists[playlist_id])

    def clear_playlist(self, playlist_id: str) -> None:
        self.playlists[playlist_id]["tracks"] = []

    def add_tracks(self, playlist_id: str, track_ids: list[str]) -> None:
        for start in range(0, len(track_ids), self.batch):
            self._enter(f"add_tracks:{playlist_id}")
            self._enter(f"add_tracks:{playlist_id}:batch-{start // self.batch + 1}")
            self.playlists[playlist_id]["tracks"] += track_ids[
                start : start + self.batch
            ]

    def trim_playlist(self, playlist_id: str, limit: int = 200) -> int:
        tracks = self.playlists[playlist_id]["tracks"]
        excess = max(len(tracks) - limit, 0)
        del tracks[:excess]
        self.trimmed.append((playlist_id, limit))
        return excess

    def owned_playlists(self) -> list[TidalPlaylist]:
        self._enter("owned_playlists")
        self.listings += 1
        return [self._raw(p) for p in self.playlists.values()]

    @staticmethod
    def _raw(p: dict) -> TidalPlaylist:
        return TidalPlaylist(
            p["id"],
            p["name"],
            tracks_total=len(p["tracks"]),
            last_modified_at=dt.datetime(2026, 12, 1, tzinfo=dt.UTC),
            description=p.get("description", ""),
        )

    def user_id(self) -> str:
        return "210011912"


class FakeCalendar:
    """``CalendarFacade`` as the flow uses it: the events on a day."""

    def __init__(self, events: list) -> None:
        self.events = list(events)

    def list_events(self, start, end, *, query=None) -> list:  # noqa: ARG002
        def at(when):  # an all-day event's dates, as the day's start
            if isinstance(when, dt.datetime):
                return when
            return dt.datetime.combine(when, dt.time(0), start.tzinfo)

        return [e for e in self.events if at(e.start) < end and at(e.end) > start]


class FakeSwingStation:
    """``SwingStationAPI`` as the flow uses it: events and social uploads."""

    def __init__(self) -> None:
        self.events_listed: list[SwingStationEvent] = []
        self.uploads: list[SocialSet] = []
        self.dry_runs: list[SocialSet] = []
        self.replaces = 0
        self._faults: list[BaseException] = []

    def fail(self, exc: BaseException) -> None:
        self._faults.append(exc)

    def events(self) -> list[SwingStationEvent]:
        return list(self.events_listed)

    def stats(self) -> dict:
        return {
            "dj": "DJ Marvel",
            "totals": {"sets": 1, "plays": 12, "likes": 3, "followers": 4},
            "sets": [
                {"id": "ss-1", "title": "MADjam", "event": {"id": "e"}, "plays": 12}
            ],
            "top_songs": [
                {"song_id": "t1", "title": "Adorn", "artist": "Miguel", "plays": 5}
            ],
            "audience": {"devices": 9},
        }

    def publish_social(
        self, social: SocialSet, *, replace: bool = False, dry_run: bool = False
    ) -> UploadResult:
        if self._faults:
            raise self._faults.pop(0)
        self.replaces += replace
        (self.dry_runs if dry_run else self.uploads).append(social)
        number = len(self.uploads)
        return UploadResult(
            event_id=social.event_id or f"new-{number}",
            event_new=social.new_event is not None,
            sets=[]
            if dry_run
            else [
                PublishedSet(
                    f"ss-{number}", f"https://www.swingstation.app/s/ss-{number}", 2
                )
            ],
            dry_run=dry_run,
        )


# ── SQS ──────────────────────────────────────────────────────────────────


def run_body(mode: str) -> str:
    """The message api-kaianolevine-com enqueues for ``POST /v1/deejay/runs``."""
    return json.dumps({"type": "deejay.run", "version": 1, "payload": {"mode": mode}})


def sqs_record(body: str, message_id: str, *, receive_count: int = 1) -> dict:
    """One record as the SQS event source mapping delivers it to Lambda."""
    return {
        "messageId": message_id,
        "receiptHandle": f"rh-{message_id}",
        "body": body,
        "attributes": {
            "ApproximateReceiveCount": str(receive_count),
            "SentTimestamp": "1759680000000",
            "SenderId": "AROAEXAMPLE:api-kaianolevine-com",
            "ApproximateFirstReceiveTimestamp": "1759680000001",
        },
        "messageAttributes": {},
        "md5OfBody": "ignored",
        "eventSource": "aws:sqs",
        "eventSourceARN": "arn:aws:sqs:us-east-1:000000000000:deejay-jobs",
        "awsRegion": "us-east-1",
    }


def sqs_event(*records: dict) -> dict:
    return {"Records": list(records)}


@dataclass
class LambdaContext:
    """Enough of the Lambda context for the deadline to arm."""

    remaining_ms: float = 900_000
    aws_request_id: str = "req-1"
    function_name: str = "music-history-cog"
    _started: float = field(default_factory=time.monotonic)

    def get_remaining_time_in_millis(self) -> int:
        elapsed = (time.monotonic() - self._started) * 1000
        return int(self.remaining_ms - elapsed)
