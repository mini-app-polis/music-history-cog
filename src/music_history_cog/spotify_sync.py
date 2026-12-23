"""Spotify sync for DJ sets sourced from Google Sheets (CSV pipeline).

Updates the radio playlist and per-set playlists from sheet track rows, and
pushes a full Spotify playlist snapshot to the Kaiano API when configured.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

from mini_app_polis import logger as logger_mod
from mini_app_polis.api import KaianoApiError
from mini_app_polis.api.contract import (
    SpotifyPlaylistIngest,
    SpotifyPlaylistsIngest,
)
from mini_app_polis.environment import api_base_url, env_var_name
from mini_app_polis.spotify import SpotifyAPI, SpotifyTokenExpired
from pydantic import ValidationError

from .api_client import api_client
from .playlists import Playlist, Playlists

log = logger_mod.get_logger()


@dataclass(frozen=True)
class SyncOutcome:
    """What a Spotify operation actually did.

    ``None`` was doing three jobs — "nothing to do", "worked, nothing to
    return" and "broke" — and the caller could not tell them apart, so
    the flow's spotify_failed counter never moved and a lost sync
    reported SUCCESS.
    """

    ok: bool
    detail: str = ""
    #: A set playlist was created rather than refilled. Only a new set
    #: playlist puts its tracks on the radio playlist.
    created: bool = False
    #: A set playlist was given its songs, created or refilled. False when
    #: none of the set's songs matched, so there was nothing to give it.
    filled: bool = False
    #: Spotify refused the refresh token. Not a sync failure: nothing will
    #: work until someone re-authorises, so the run reports that once.
    token_expired: bool = False

    @classmethod
    def success(cls) -> SyncOutcome:
        """An outcome meaning the operation ran and did what it was asked.

        Carries no detail: there is nothing for a caller to report beyond
        the fact that the sync landed, and the flow's success counter is
        the only thing that reads it.
        """
        return cls(True)

    @classmethod
    def failure(cls, exc: BaseException) -> SyncOutcome:
        """An outcome meaning the operation raised, built from the exception.

        ``detail`` is rendered as ``ExceptionType: message`` so the run
        report names the failure without the caller having to hold on to
        the exception object or re-raise it to find out what broke.

        Args:
            exc: The exception the Spotify operation raised.
        """
        return cls(
            False,
            f"{type(exc).__name__}: {exc}",
            token_expired=isinstance(exc, SpotifyTokenExpired),
        )


# Credentials are read lazily, on every access, the way mini_app_polis.config
# reads its own. A module-level constant frozen at import diverged from it in
# any process that outlives its import.
#
# The radio playlist ID is not one of these: credentials decide whether a
# Spotify client can exist at all, while a missing playlist ID breaks only the
# radio playlist and is reported by update_spotify_radio_playlist.
SPOTIFY_CREDENTIAL_ENV = (
    "SPOTIPY_CLIENT_ID",
    "SPOTIPY_CLIENT_SECRET",
    "SPOTIPY_REFRESH_TOKEN",
)

DEFAULT_PLAYLIST_DESCRIPTION = (
    "Generated automatically by Deejay Marvel Automation Tools. "
    "Set history: https://wcs.kaianolevine.com/sets/"
)


def radio_playlist_id() -> str | None:
    """The long-running radio playlist ID, or None when unset."""
    return os.getenv("SPOTIFY_RADIO_PLAYLIST_ID")


#: Where the API starts Spotify's sign-in to renew the refresh token.
REAUTH_PATH = "/v1/spotify/authorize"


def reauth_url() -> str | None:
    """The link that renews the refresh token, or None without an API URL."""
    base = api_base_url().rstrip("/")
    return f"{base}{REAUTH_PATH}" if base else None


def missing_spotify_credentials() -> list[str]:
    """Credential env vars this path needs and does not have.

    The one "is Spotify usable" check. There were three: two copies in the
    flow over these three names, and one in ``get_spotify_client`` over two
    of them, so a run missing only ``SPOTIPY_CLIENT_SECRET`` passed.
    """
    return [name for name in SPOTIFY_CREDENTIAL_ENV if not os.getenv(name)]


def _first_attr(obj: Any, names: list[str]) -> Any:
    """Return the first existing attribute value on obj from a list of names."""
    for n in names:
        if hasattr(obj, n):
            return getattr(obj, n)
    return None


def _extract_external_url(playlist: dict) -> str:
    # Spotify returns external_urls: {spotify: 'https://open.spotify.com/playlist/...'}
    external = playlist.get("external_urls") or {}
    if isinstance(external, dict):
        return external.get("spotify", "") or ""
    return ""


def _normalize_playlist_item(p: dict) -> dict:
    """Normalize a Spotify playlist object into a stable JSON-friendly dict."""
    owner = p.get("owner") or {}
    tracks = p.get("tracks") or {}

    return {
        "id": p.get("id", ""),
        "name": p.get("name", ""),
        "url": _extract_external_url(p),
        "uri": p.get("uri", ""),
        "type": p.get("type", "playlist"),
        "public": p.get("public"),
        "collaborative": p.get("collaborative"),
        "snapshot_id": p.get("snapshot_id", ""),
        "tracks_total": tracks.get("total"),
        "owner": {
            "id": owner.get("id", ""),
            "display_name": owner.get("display_name", ""),
        },
    }


def fetch_all_playlists(sp: Any) -> list[dict]:
    """Fetch all playlists visible to the account.

    Through ``SpotifyAPI.list_playlists`` where the client has it, so the
    listing keeps the run deadline and the rate-limit rules: a long
    ``Retry-After`` raises ``SpotifyRateLimited`` instead of sleeping the
    run into its timeout. Otherwise pages ``current_user_playlists`` on the
    underlying spotipy client.

    Expected return shape is a list of raw Spotify playlist dicts.
    """
    list_playlists = getattr(sp, "list_playlists", None)
    if callable(list_playlists):
        return list(list_playlists())

    client = _first_attr(sp, ["client", "spotify", "sp", "_client", "_sp"])
    if client is None:
        return []

    fn = getattr(client, "current_user_playlists", None)
    if not callable(fn):
        return []

    items: list[dict] = []
    limit = 50
    offset = 0

    while True:
        page = fn(limit=limit, offset=offset)
        if not isinstance(page, dict):
            break

        page_items = page.get("items") or []
        if isinstance(page_items, list):
            items.extend(page_items)

        if page.get("next"):
            offset += limit
            continue

        break

    return items


class SpotifyPlaylists:
    """Spotify, as :class:`~music_history_cog.playlists.Playlists` needs it."""

    def __init__(self, sp: SpotifyAPI) -> None:
        self._sp = sp

    @staticmethod
    def _playlist(raw: dict) -> Playlist:
        return Playlist(
            id=str(raw.get("id") or ""),
            name=str(raw.get("name") or ""),
            description=str(raw.get("description") or ""),
            tracks_total=int((raw.get("tracks") or {}).get("total") or 0),
            raw=raw,
        )

    def listing(self) -> list[Playlist]:
        """Every playlist visible to the account."""
        return [
            self._playlist(raw)
            for raw in fetch_all_playlists(self._sp)
            if isinstance(raw, dict)
        ]

    def read(self, playlist_id: str) -> Playlist:
        """One playlist as it is now."""
        return self._playlist(self._sp.get_playlist(playlist_id))

    def create(self, name: str, description: str) -> str:
        """Create a playlist; raises when Spotify made none."""
        playlist_id = self._sp.create_playlist(name, description)
        if not playlist_id:
            raise RuntimeError(f"Spotify returned no playlist id for '{name}'")
        return playlist_id

    def clear(self, playlist_id: str) -> None:
        """Take every song off a playlist."""
        self._sp.clear_playlist(playlist_id)

    def add(self, playlist_id: str, track_ids: list[str]) -> None:
        """Add songs to a playlist, in order."""
        self._sp.add_tracks_to_specific_playlist(playlist_id, track_ids)

    def describe(self, playlist_id: str, description: str) -> None:
        """Set a playlist's description."""
        self._sp.update_playlist_description(playlist_id, description)


def push_playlists_to_api(playlists: Playlists) -> tuple[int, int] | None:
    """Push the run's playlists to the Kaiano API as a full snapshot.

    Returns ``(upserted, unchanged)`` on success, or None if the push was
    skipped because ``KAIANO_API_BASE_URL`` is not set. Both counts, because
    "0 pushed" could not distinguish every playlist already being current
    from an empty snapshot. A skip is not a push, and callers log it as one.

    A ``KaianoApiError`` from the POST is re-raised after logging, so a
    failed push never reads as a ``None`` return. A response outside the contract — no ``upserted`` count,
    say — is also a failed push: the client raises pydantic's
    ``ValidationError``, a ``ValueError``, rather than returning ``None`` or
    a sentinel, so the caller cannot claim the sync completed.
    """
    if not api_base_url():
        log.warning(
            "%s not set — skipping Spotify playlist push to API",
            env_var_name("KAIANO_API_BASE_URL"),
        )
        return None

    normalized = [_normalize_playlist_item(p.raw) for p in playlists.all()]

    payload = SpotifyPlaylistsIngest(
        playlists=[
            SpotifyPlaylistIngest(
                id=p["id"],
                name=p["name"],
                url=p["url"],
                uri=p["uri"],
                type=p["type"],
                public=p["public"] if p["public"] is not None else True,
                collaborative=p["collaborative"]
                if p["collaborative"] is not None
                else False,
                snapshot_id=p["snapshot_id"],
                tracks_total=p["tracks_total"] if p["tracks_total"] is not None else 0,
                owner_id=p["owner"]["id"],
                owner_name=p["owner"].get("display_name"),
            )
            for p in normalized
            if p.get("id") and p.get("name")
        ]
    )

    try:
        client = api_client()
        result = client.ingest_spotify_playlists(payload)
    except (KaianoApiError, ValidationError) as e:
        log.error("Spotify playlist push to API failed: %s", e)
        # Raised, not returned. Both call sites read None as success and
        # the flow logged "complete: None playlists pushed" on a total
        # failure. The callers below now count it.
        raise

    log.info(
        "✅ Spotify playlists pushed to API: %s upserted, %s unchanged",
        result.upserted,
        result.unchanged,
    )
    return result.upserted, result.unchanged


def update_spotify_radio_playlist(
    sp: SpotifyAPI, playlist_id: str | None, found_uris: list[str]
) -> SyncOutcome:
    """Append tracks to the main radio playlist and trim it to the limit.

    A missing ``playlist_id`` is a misconfiguration, not a no-op. It used
    to share a ``SyncOutcome.success()`` with "there was nothing to add",
    which is the exact conflation SyncOutcome exists to remove.
    """
    if not playlist_id:
        return SyncOutcome(
            False,
            "SPOTIFY_RADIO_PLAYLIST_ID is not set — the radio playlist was not updated",
        )

    if not found_uris:
        return SyncOutcome.success()

    try:
        sp.add_tracks_to_specific_playlist(playlist_id, found_uris)
        sp.trim_playlist_to_limit(playlist_id=playlist_id)
    except Exception as e:
        log.error("Error updating Spotify radio playlist: %s", e, exc_info=True)
        return SyncOutcome.failure(e)
    return SyncOutcome.success()


def create_spotify_playlist_for_file(
    playlists: Playlists, set_name: str, found_uris: list[str]
) -> SyncOutcome:
    """Give a set's Spotify playlist its songs, creating it if there is none.

    With no songs there is nothing to publish and no playlist is made. The
    outcome says whether the playlist is new (``created``), which one left
    unfinished when it was new still is.

    Returns a ``SyncOutcome``. Failures come back as an outcome, as they do
    from its sibling, rather than raising and being flattened into a generic
    failure a level up; the playlist is left saying it is unfinished, and the
    repair pass fills it again.
    """
    if not found_uris:
        return SyncOutcome.success()
    try:
        new = playlists.fill(set_name, found_uris, DEFAULT_PLAYLIST_DESCRIPTION)
    except Exception as e:
        log.error(
            "Failed creating/updating playlist '%s': %s",
            set_name,
            e,
            exc_info=True,
        )
        return SyncOutcome.failure(e)
    return SyncOutcome(True, created=new, filled=True)


def get_spotify_client() -> SpotifyAPI | None:
    """Return SpotifyAPI.from_env() or None if it cannot be built."""
    missing = missing_spotify_credentials()
    if missing:
        log.warning(
            "Spotify credentials incomplete (%s not set) — "
            "skipping Spotify client initialization.",
            ", ".join(missing),
        )
        return None
    try:
        return SpotifyAPI.from_env()
    except Exception as e:
        log.error("Failed to initialize Spotify client: %s", e)
        return None


def sync_set_to_spotify(
    sp: SpotifyAPI,
    set_name: str,
    tracks: list[dict],
    *,
    playlists: Playlists,
    feed_radio: bool = True,
) -> SyncOutcome:
    """Search Spotify for each track and publish the set's playlist.

    The radio playlist is fed by playlist creation: a set's tracks are
    appended to it only when its own playlist is first finished, not when an
    existing one is refilled. So a set reaches the radio once, however many
    times it is synced. A radio update that fails after the set playlist
    was created is reported and not retried — the set playlist exists, and
    nothing will create it again. ``feed_radio`` False leaves the radio
    alone: an old set's playlist rebuilt for publishing does not belong on it.
    """
    try:
        found_uris: list[str] = []
        matched: list[tuple[str, str]] = []
        not_found = 0

        for t in tracks:
            artist = str(t.get("artist") or "").strip()
            title = str(t.get("title") or "").strip()
            if not artist or not title:
                continue
            uri = sp.search_track(artist, title)
            if uri:
                found_uris.append(uri)
                matched.append((artist, title))
            else:
                not_found += 1

        log.info(
            "%s: %d found on Spotify, %d not found",
            set_name,
            len(matched),
            not_found,
        )

        per_set = create_spotify_playlist_for_file(playlists, set_name, found_uris)
        if not per_set.ok or not per_set.created or not feed_radio:
            return per_set

        radio_id = radio_playlist_id()
        radio = update_spotify_radio_playlist(sp, radio_id, found_uris)
        if radio_id:
            playlists.refresh(radio_id)
        if not radio.ok:
            return SyncOutcome(
                False, f"radio: {radio.detail}", created=True, filled=True
            )
        return per_set
    except Exception as e:
        log.error("sync_set_to_spotify failed: %s", e, exc_info=True)
        return SyncOutcome.failure(e)
