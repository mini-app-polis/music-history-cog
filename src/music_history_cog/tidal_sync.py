"""TIDAL sync for DJ sets, alongside Spotify's (spotify_sync.py).

Each processed set gets a TIDAL playlist of its own, a new set's tracks go on
the TIDAL radio playlist, and the owner's TIDAL playlists are pushed to the
Kaiano API. Every step here is independent of Spotify's: a TIDAL failure is
counted on its own and never stops the Spotify sync, nor the reverse.

A song is found on TIDAL by its artist and title: both must match, as
:func:`mini_app_polis.music.match_level` judges it (a featured artist, ``&``,
punctuation, an artist's ``The`` and a version such as ``- Radio Edit``
aside). An artist TIDAL spells a little differently ("Gaustad" for "Grace
Gaustad") is matched when none is spelled the same and the length agrees. Of
several matches, one that is not a remix, live or other version the set did
not name comes first, then the one with more of the artists the set names,
and then the one nearest the sheet's length: the length chooses between
matches and never refuses one, since a set can be played from a different
edit than the one TIDAL has.

A song the names alone cannot match is in ``tidal_songs.json`` with the track
the owner chose for it.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

from mini_app_polis import logger as logger_mod
from mini_app_polis.api.contract import TidalPlaylistIngest, TidalPlaylistsIngest
from mini_app_polis.environment import api_base_url, env_var_name
from mini_app_polis.music import MatchLevel, match_level
from mini_app_polis.music.matching import fold
from mini_app_polis.tidal import (
    TidalAPI,
    TidalPlaylist,
    TidalTokenExpired,
    TidalTrack,
    missing_tidal_credentials,
)

from .api_client import api_client
from .playlists import Playlist, Playlists

log = logger_mod.get_logger()

#: The owner's refresh token, needed for every playlist write. The client
#: credentials are mini_app_polis.tidal's missing_tidal_credentials().
REFRESH_TOKEN_ENV = "TIDAL_REFRESH_TOKEN"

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
    #: A set playlist was given its songs, created or refilled.
    filled: bool = False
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

#: The levels at which TIDAL's track is the set's song, best first.
_MATCHES = (MatchLevel.EXACT, MatchLevel.LIKELY)

#: Words that name a different recording of a song. A set that does not say one
#: was not playing it, as far as its sheet goes.
_VERSION = re.compile(
    r"\b(acoustic|a ?cappella|commentary|cover|demo|extended|instrumental|karaoke|live|mashup|"
    r"nightcore|orchestral|remix|re-?recorded|reverb|sessions?|slowed|sped up|"
    r"unplugged)\b",
    re.IGNORECASE,
)
_THE = re.compile(r"\bthe\s+", re.IGNORECASE)

#: How alike two spellings of an artist's name are, from 0 to 1, to be one
#: name written differently ("Amber Mack" and "Amber Mark").
NEAR_NAME = 0.85

#: How close a track's duration is to the set's, in seconds, to be the same
#: recording.
SAME_RECORDING_SECONDS = 3.0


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


def _versions(title: str) -> set[str]:
    """The kinds of version a title says it is."""
    return {found.lower() for found in _VERSION.findall(title)}


def _near_name(a: str, b: str) -> bool:
    """Whether two artists' names are one name written differently: spaced
    differently, misspelled, or one with words the other leaves out ("Gaustad"
    and "Grace Gaustad", "Mar" and "Mar Omin").

    ``a`` is the set's name. Words TIDAL adds must follow it: "Adele" is not
    "Ryan Mackin Adele".
    """
    words_a, words_b = fold(a).split(), fold(b).split()
    if not words_a or not words_b:
        return False
    if set(words_b) <= set(words_a) or words_b[: len(words_a)] == words_a:
        return True
    likeness = SequenceMatcher(None, "".join(words_a), "".join(words_b)).ratio()
    return likeness >= NEAR_NAME


#: How good a match is, lowest best: whether the artist's name is only near,
#: whether it is a version the set did not name, (less) how many of its artists
#: the set names, whether its duration is another recording's, how many of its
#: artists the set does not name, how closely title and artist match, and how
#: far its duration is from the set's.
MatchRank = tuple[bool, bool, int, bool, int, int, float]


def match_rank(
    track: TidalTrack, artist: str, title: str, length: float | None
) -> MatchRank | None:
    """How good a match ``track`` is for this song, lowest best, or None when
    it is another song.

    Its artist and title must both match (:data:`_MATCHES`). An artist whose
    name is only near counts too, after any whose name is the same, and only
    where the duration agrees: two things that nearly match are not one that
    does. A track with no duration is the farthest from any length.
    """
    if not track.artists:
        return None
    name = f"{track.title} ({track.version})" if track.version else track.title
    wanted = _THE.sub("", artist) or artist
    artists = [_THE.sub("", a) or a for a in track.artists]
    level = match_level((title, wanted), (name, ", ".join(artists)))
    near = level not in _MATCHES
    if near:
        # The title alone: does it match, whoever the artist?
        level = match_level((title, wanted), (name, wanted))
        if level not in _MATCHES or not any(_near_name(wanted, a) for a in artists):
            return None
    # The set names a featured artist in either column.
    credits = f" {fold(f'{wanted} {title}')} "
    named = sum(f" {fold(a)} " in credits for a in artists)
    off = 0.0
    if length is not None:
        seconds = track.duration_seconds
        off = float("inf") if seconds is None else abs(seconds - length)
    if near and off > SAME_RECORDING_SECONDS:
        return None
    return (
        near,
        bool(_versions(name) - _versions(title)),
        -named,
        off > SAME_RECORDING_SECONDS,
        len(artists) - named,
        _MATCHES.index(level),
        off,
    )


def _song_key(artist: str, title: str) -> tuple[str, str]:
    return fold(artist), fold(title)


#: The track the owner chose for a song, by the set's artist and title.
CHOSEN: dict[tuple[str, str], str] = {
    _song_key(song["artist"], song["title"]): song["tidal_id"]
    for song in json.loads(
        Path(__file__).with_name("tidal_songs.json").read_text(encoding="utf-8")
    )
}


def chosen_track(
    candidates: list[TidalTrack], artist: str, title: str
) -> TidalTrack | None:
    """The owner's choice for this song, if there is one and TIDAL has it."""
    track_id = CHOSEN.get(_song_key(artist, title))
    return next((t for t in candidates if t.id == track_id), None)


def pick_track(
    candidates: list[TidalTrack], artist: str, title: str, length: float | None
) -> TidalTrack | None:
    """The candidate that is this song, or None when none is: the owner's
    choice, else the one of the best :func:`match_rank`, the first TIDAL gave
    of several as good."""
    chosen = chosen_track(candidates, artist, title)
    if chosen is not None:
        return chosen
    best: TidalTrack | None = None
    best_rank: MatchRank | None = None
    for track in candidates:
        rank = match_rank(track, artist, title, length)
        if rank is not None and (best_rank is None or rank < best_rank):
            best, best_rank = track, rank
    return best


def find_track(td: TidalAPI, artist: str, title: str, length: object) -> str | None:
    """The TIDAL track id for one sheet row, or None when there is no match."""
    candidates = td.search_tracks(f"{artist} {title}")
    track = pick_track(candidates, artist, title, parse_length(length))
    return track.id if track else None


# ── Playlists ──────────────────────────────────────────────────────────────


class TidalPlaylists:
    """TIDAL, as :class:`~music_history_cog.playlists.Playlists` needs it."""

    def __init__(self, td: TidalAPI) -> None:
        self._td = td

    @staticmethod
    def _playlist(raw: TidalPlaylist) -> Playlist:
        return Playlist(raw.id, raw.name, raw.description, raw.tracks_total, raw)

    def listing(self) -> list[Playlist]:
        """Every playlist the owner's account owns."""
        return [self._playlist(p) for p in self._td.owned_playlists()]

    def read(self, playlist_id: str) -> Playlist:
        """One playlist as it is now."""
        return self._playlist(self._td.get_playlist(playlist_id))

    def create(self, name: str, description: str) -> str:
        """Create a playlist; its id."""
        return self._td.create_playlist(name, description)

    def clear(self, playlist_id: str) -> None:
        """Take every song off a playlist."""
        self._td.clear_playlist(playlist_id)

    def add(self, playlist_id: str, track_ids: list[str]) -> None:
        """Add songs to a playlist, in order."""
        self._td.add_tracks(playlist_id, track_ids)

    def describe(self, playlist_id: str, description: str) -> None:
        """Set a playlist's description."""
        self._td.update_playlist_description(playlist_id, description)


def create_tidal_playlist_for_set(
    playlists: Playlists, set_name: str, track_ids: list[str]
) -> TidalOutcome:
    """Give the set's playlist its songs, creating it if there is none. As
    spotify_sync.create_spotify_playlist_for_file, for TIDAL."""
    if not track_ids:
        return TidalOutcome.success()
    try:
        new = playlists.fill(set_name, track_ids, DEFAULT_PLAYLIST_DESCRIPTION)
    except Exception as e:
        log.error("Failed creating/updating TIDAL playlist '%s': %s", set_name, e)
        return TidalOutcome.failure(e)
    return TidalOutcome(True, created=new, filled=True)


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
    td: TidalAPI,
    set_name: str,
    tracks: list[dict],
    *,
    playlists: Playlists,
    feed_radio: bool = True,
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

        per_set = create_tidal_playlist_for_set(playlists, set_name, found)
        if not per_set.ok or not per_set.created or not feed_radio:
            return per_set
        radio = update_tidal_radio_playlist(td, found)
        if radio_id := radio_playlist_id():
            playlists.refresh(radio_id)
        if not radio.ok:
            return TidalOutcome(
                False,
                f"radio: {radio.detail}",
                created=True,
                filled=True,
                token_expired=radio.token_expired,
            )
        return per_set
    except Exception as e:
        log.error("sync_set_to_tidal failed: %s", e)
        return TidalOutcome.failure(e)


def push_tidal_playlists_to_api(
    td: TidalAPI, playlists: Playlists
) -> tuple[int, int] | None:
    """Push the owner's TIDAL playlists, as the run holds them, to the API.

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
            for p in (playlist.raw for playlist in playlists.all())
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
