"""The daily re-match: find tracks Spotify could not match when a set was new.

Spotify's catalog grows, so a track it did not have when a set was first
synced may be there now. Once a day, in the run whose local hour is
:data:`~music_history_cog.config.REMATCH_HOUR`, recent sets (played within
:data:`~music_history_cog.config.REMATCH_LOOKBACK_DAYS`) are searched again,
at most :data:`~music_history_cog.config.REMATCH_MAX_PER_RUN` a run, since
each costs a Spotify search per track. With more sets than that, each day
takes the next ones, by the date alone (:func:`sets_for`).

A set whose search now finds tracks its playlist lacks has its playlist
refilled, in the set's order. If the set is on SwingStation it is republished
with ``replace``, after a dry run: its SwingStation sets keep their ids,
likes and plays, and only the songs change. The radio playlist is never
touched here.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from mini_app_polis import logger as logger_mod
from mini_app_polis.google import GoogleAPI
from mini_app_polis.music import VenueAliases
from mini_app_polis.swingstation import SocialSet, SwingStationAPI, SwingStationEvent

import music_history_cog.config as config
from music_history_cog._shared_deadline import shared_deadline_passed

from .ingest_to_api import read_tracks_from_sheet
from .repair import SetSheet, today
from .spotify_sync import create_spotify_playlist_for_file
from .swingstation_publish import event_for, played_on, spotify_url, start_time

if TYPE_CHECKING:
    from .run_lists import RunLists

log = logger_mod.get_logger()


@dataclass
class RematchResult:
    """What a re-match pass did."""

    #: Sets whose Spotify playlist gained tracks.
    refilled: list[str] = field(default_factory=list)
    #: Sets republished to SwingStation with ``replace``.
    republished: list[str] = field(default_factory=list)
    #: ``(set name, what failed)``, one per failure.
    failed: list[tuple[str, str]] = field(default_factory=list)


def rematch_due(now: dt.datetime | None = None) -> bool:
    """Whether this run is the day's re-match run (local hour)."""
    local = now or dt.datetime.now(ZoneInfo(config.TIMEZONE))
    return local.hour == config.REMATCH_HOUR


def sets_for(day: dt.date, sheets: list[SetSheet], limit: int) -> list[SetSheet]:
    """The day's ``limit`` sets of ``sheets`` (newest first).

    The list is taken ``limit`` at a time, one lot a day, and starts again
    after the last lot, which is filled up from the front of the list. A new
    set joins at the front, so the ones still to come move further back
    rather than being passed over.
    """
    if limit <= 0:
        return []
    if len(sheets) <= limit:
        return sheets
    lots = -(-len(sheets) // limit)
    start = day.toordinal() % lots * limit
    return (sheets + sheets)[start : start + limit]


def _found_uris(sp: Any, tracks: list[dict]) -> list[str]:
    found: list[str] = []
    for t in tracks:
        artist = str(t.get("artist") or "").strip()
        title = str(t.get("title") or "").strip()
        if artist and title:
            uri = sp.search_track(artist, title)
            if uri:
                found.append(uri)
    return found


def rematch_sets(
    g: GoogleAPI,
    lists: RunLists,
    *,
    sp: Any,
    ss: SwingStationAPI | None,
    calendar: Any | None = None,
    on: dt.date | None = None,
    aliases: VenueAliases | None = None,
) -> RematchResult:
    """Search recent sets again; refill playlists that gain tracks and
    republish them to SwingStation. Never raises for one set's failure."""
    result = RematchResult()
    day = on or today()
    since = day - dt.timedelta(days=config.REMATCH_LOOKBACK_DAYS)
    try:
        sheets = lists.set_sheets(since)
        held = lists.api_sets() if ss is not None else {}
        playlists = lists.spotify(sp)
    except Exception as exc:
        log.error("rematch: could not list recent sets: %s", exc)
        result.failed.append(("rematch", f"listing: {exc}"))
        return result

    events: list[SwingStationEvent] | None = None
    for sheet in sets_for(day, sheets, config.REMATCH_MAX_PER_RUN):
        if shared_deadline_passed():
            break
        try:
            existing = playlists.named(sheet.name)
            if existing is None or existing.unfinished:
                continue  # the repair pass makes or finishes it
            playlist_id = existing.id
            tracks = read_tracks_from_sheet(g, sheet.sheet_id)
            found = _found_uris(sp, tracks)
            have = set(sp.playlist_track_uris(playlist_id))
            if not [uri for uri in found if uri not in have]:
                continue
            refill = create_spotify_playlist_for_file(playlists, sheet.name, found)
            if not refill.ok:
                result.failed.append((sheet.name, f"refill: {refill.detail}"))
                continue
            result.refilled.append(sheet.name)

            api_set = held.get(sheet.name)
            if ss is None or api_set is None or not api_set.swingstation_set_id:
                continue
            if events is None:
                events = ss.events()
            event_id, new_event = event_for(sheet.venue, events, aliases)
            if event_id is None and new_event is None:
                result.failed.append(
                    (sheet.name, f"republish: venue {sheet.venue} has no event")
                )
                continue
            starts = start_time(api_set.start_time, calendar, sheet.set_date, tracks)
            social = SocialSet(
                spotify_url=spotify_url(playlist_id),
                date=played_on(sheet.set_date, starts),
                start_time=starts,
                event_id=event_id,
                new_event=new_event,
            )
            ss.publish_social(social, replace=True, dry_run=True)
            ss.publish_social(social, replace=True)
            result.republished.append(sheet.name)
        except Exception as exc:
            log.error("rematch: %s failed: %s", sheet.name, exc)
            result.failed.append((sheet.name, f"{type(exc).__name__}: {exc}"))
    return result
