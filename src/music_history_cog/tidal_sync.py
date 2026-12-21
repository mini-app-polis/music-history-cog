"""TIDAL sync for DJ sets, alongside Spotify's (spotify_sync.py).

Each processed set gets a TIDAL playlist of its own, a new set's tracks go on
the TIDAL radio playlist, and the owner's TIDAL playlists are pushed to the
Kaiano API. Every step here is independent of Spotify's: a TIDAL failure is
counted on its own and never stops the Spotify sync, nor the reverse.

Tracks are found on TIDAL by artist and title. Where the sheet has the
track's length, a result counts only if TIDAL's duration is within
:data:`LENGTH_TOLERANCE_SECONDS` of it, so a track Spotify could not find can
still be found here, by length; Spotify's matches are never changed by
TIDAL's.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from mini_app_polis import logger as logger_mod
from mini_app_polis.api.contract import TidalPlaylistIngest, TidalPlaylistsIngest
from mini_app_polis.environment import api_base_url, env_var_name
from mini_app_polis.tidal import (
    TidalAPI,
    TidalTokenExpired,
    TidalTrack,
    missing_tidal_credentials,
)

from .api_client import api_client

log = logger_mod.get_logger()

#: The owner's refresh token, needed for every playlist write. The client
#: credentials are mini_app_polis.tidal's missing_tidal_credentials().
REFRESH_TOKEN_ENV = "TIDAL_REFRESH_TOKEN"

#: How far TIDAL's duration may be from the sheet's length for a match.
LENGTH_TOLERANCE_SECONDS = 3.0

DEFAULT_PLAYLIST_DESCRIPTION = (
    "Generated automatically by Deejay Marvel Automation Tools. "
    "Set history: https://wcs.kaianolevine.com/sets/"
)

#: Tracks the TIDAL radio playlist keeps, the newest; as Spotify's radio.
RADIO_LIMIT = 200

#: Where the API starts the owner's TIDAL sign-in.
SIGN_IN_PATH = "/v1/tidal/authorize"


@dataclass(frozen=True)
class TidalOutcome:
    """What a TIDAL operation did. As spotify_sync.SyncOutcome, for TIDAL."""

    ok: bool
    detail: str = ""
    #: A set playlist was created rather than refilled.
    created: bool = False
    #: TIDAL refused the refresh token: nothing works until the owner signs
    #: in again, so the run reports that once.
    token_expired: bool = False

    @classmethod
    def success(cls) -> TidalOutcome:
        """The outcome of a TIDAL step that did what it set out to."""
        return cls(True)

    @classmethod
    def failure(cls, exc: BaseException) -> TidalOutcome:
        """The outcome of a TIDAL step that raised ``exc``: its reason, and
        whether the refresh token has expired (which stops later steps)."""
        return cls(
            False,
            f"{type(exc).__name__}: {exc}",
            token_expired=isinstance(exc, TidalTokenExpired),
        )


def radio_playlist_id() -> str | None:
    """The TIDAL radio playlist's id, or None when unset."""
    return (os.getenv("TIDAL_RADIO_PLAYLIST_ID") or "").strip() or None


def sign_in_url() -> str | None:
    """The link that renews the TIDAL token, or None without an API URL."""
    base = api_base_url().rstrip("/")
    return f"{base}{SIGN_IN_PATH}" if base else None


def missing_tidal_settings() -> list[str]:
    """What this path needs and does not have: the client credentials and
    the owner's refresh token."""
    missing = missing_tidal_credentials()
    if not (os.getenv(REFRESH_TOKEN_ENV) or "").strip():
        missing.append(REFRESH_TOKEN_ENV)
    return missing


def get_tidal_client() -> TidalAPI | None:
    """A client from the environment, or None when TIDAL cannot be used."""
    missing = missing_tidal_settings()
    if missing:
        log.warning(
            "TIDAL settings incomplete (%s not set) — skipping TIDAL.",
            ", ".join(missing),
        )
        return None
    try:
        return TidalAPI.from_env()
    except Exception as e:
        log.error("Failed to initialize TIDAL client: %s", e)
        return None


# ── Matching ───────────────────────────────────────────────────────────────

_PARENS = re.compile(r"[\(\[].*?[\)\]]")
_NON_WORD = re.compile(r"[^0-9a-z]+")


def _normalize(text: str) -> str:
    """Lower case, without bracketed parts and punctuation."""
    return _NON_WORD.sub(" ", _PARENS.sub(" ", text.lower())).strip()


def parse_length(value: object) -> float | None:
    """Seconds in a sheet length (``M:SS`` or ``H:MM:SS``), or None.

    A length of an hour or more with no seconds is ``M:SS`` that a spreadsheet
    stored as ``H:MM``: "3:13:00" is 3:13, not three hours.
    """
    parts = str(value or "").strip().split(":")
    if len(parts) not in (2, 3):
        return None
    try:
        numbers = [float(p) for p in parts]
    except ValueError:
        return None
    if len(numbers) == 3 and numbers[0] >= 1 and numbers[2] == 0:
        numbers.pop()
    seconds = 0.0
    for number in numbers:
        seconds = seconds * 60 + number
    return seconds if seconds > 0 else None


def pick_track(
    candidates: list[TidalTrack], title: str, length: float | None
) -> TidalTrack | None:
    """The first candidate that is this track, best first.

    The title must match (either containing the other, once normalized).
    With a length, TIDAL's duration must also be within the tolerance; a
    candidate with no duration cannot be checked and does not count.
    """
    wanted = _normalize(title)
    if not wanted:
        return None
    for track in candidates:
        found = _normalize(track.title)
        if not found or (wanted not in found and found not in wanted):
            continue
        if length is not None and (
            track.duration_seconds is None
            or abs(track.duration_seconds - length) > LENGTH_TOLERANCE_SECONDS
        ):
            continue
        return track
    return None


def find_track(td: TidalAPI, artist: str, title: str, length: object) -> str | None:
    """The TIDAL track id for one sheet row, or None when there is no match."""
    candidates = td.search_tracks(f"{artist} {title}")
    track = pick_track(candidates, title, parse_length(length))
    return track.id if track else None


# ── Playlists ──────────────────────────────────────────────────────────────


def create_tidal_playlist_for_set(
    td: TidalAPI, set_name: str, track_ids: list[str]
) -> TidalOutcome:
    """Create the set's playlist, or refill it if it exists."""
    if not track_ids:
        return TidalOutcome.success()
    unique = list(dict.fromkeys(track_ids))
    try:
        existing = td.find_playlist_by_name(set_name)
        if existing is not None:
            td.clear_playlist(existing.id)
            td.add_tracks(existing.id, unique)
            return TidalOutcome.success()
        playlist_id = td.create_playlist(set_name, DEFAULT_PLAYLIST_DESCRIPTION)
        td.add_tracks(playlist_id, unique)
        return TidalOutcome(True, created=True)
    except Exception as e:
        log.error("Failed creating/updating TIDAL playlist '%s': %s", set_name, e)
        return TidalOutcome.failure(e)


def update_tidal_radio_playlist(td: TidalAPI, track_ids: list[str]) -> TidalOutcome:
    """Append a new set's tracks to the TIDAL radio playlist, then trim it
    to its newest :data:`RADIO_LIMIT` tracks.

    Unset ``TIDAL_RADIO_PLAYLIST_ID`` skips the step with a warning rather
    than a failure: the radio playlist is optional until it has been made.
    """
    playlist_id = radio_playlist_id()
    if not playlist_id:
        log.warning("TIDAL_RADIO_PLAYLIST_ID is not set — TIDAL radio not updated")
        return TidalOutcome.success()
    if not track_ids:
        return TidalOutcome.success()
    try:
        td.add_tracks(playlist_id, track_ids)
        td.trim_playlist(playlist_id, RADIO_LIMIT)
    except Exception as e:
        log.error("Error updating TIDAL radio playlist: %s", e)
        return TidalOutcome.failure(e)
    return TidalOutcome.success()


def sync_set_to_tidal(
    td: TidalAPI, set_name: str, tracks: list[dict], *, feed_radio: bool = True
) -> TidalOutcome:
    """Find each track on TIDAL and publish the set's playlist.

    A new set playlist's tracks go on the radio playlist when ``feed_radio``;
    the backfill passes False, so old sets do not flood it.
    """
    try:
        found: list[str] = []
        not_found = 0
        for t in tracks:
            artist = str(t.get("artist") or "").strip()
            title = str(t.get("title") or "").strip()
            if not artist or not title:
                continue
            track_id = find_track(td, artist, title, t.get("length"))
            if track_id:
                found.append(track_id)
            else:
                not_found += 1
        log.info("%s: %d found on TIDAL, %d not found", set_name, len(found), not_found)

        per_set = create_tidal_playlist_for_set(td, set_name, found)
        if not per_set.ok or not per_set.created or not feed_radio:
            return per_set
        radio = update_tidal_radio_playlist(td, found)
        if not radio.ok:
            return TidalOutcome(
                False,
                f"radio: {radio.detail}",
                created=True,
                token_expired=radio.token_expired,
            )
        return per_set
    except Exception as e:
        log.error("sync_set_to_tidal failed: %s", e)
        return TidalOutcome.failure(e)


def push_tidal_playlists_to_api(td: TidalAPI) -> tuple[int, int] | None:
    """Push the owner's TIDAL playlists to the API.

    ``(upserted, unchanged)``, or None when ``KAIANO_API_BASE_URL`` is unset.
    Raises on any failure, as push_playlists_to_api does for Spotify.
    """
    if not api_base_url():
        log.warning(
            "%s not set — skipping TIDAL playlist push to API",
            env_var_name("KAIANO_API_BASE_URL"),
        )
        return None
    owner_id = td.user_id()
    payload = TidalPlaylistsIngest(
        playlists=[
            TidalPlaylistIngest(
                id=p.id,
                name=p.name,
                url=p.url,
                public=p.public,
                tracks_total=p.tracks_total,
                last_modified_at=p.last_modified_at,
                owner_id=owner_id,
            )
            for p in td.owned_playlists()
            if p.id and p.name
        ]
    )
    result = api_client().ingest_tidal_playlists(payload)
    log.info(
        "✅ TIDAL playlists pushed to API: %s upserted, %s unchanged",
        result.upserted,
        result.unchanged,
    )
    return result.upserted, result.unchanged
