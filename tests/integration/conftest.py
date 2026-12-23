"""Integration harness: the Lambda handler, end to end, with the world stubbed.

What runs for real: ``worker.lambda_handler``, both flows, the cog's own
helpers, the shared ``KaianoApiClient`` with its request and response
contract models, and ``RunReport`` delivery to ``/v1/notify``.

What is stubbed, and where:

* **api-kaianolevine-com** at the HTTP boundary, with respx (TEST-007).
  Every request the client sends is matched; an unmatched one fails the
  test, so nothing here can reach a real API.
* **Google Drive and Sheets** at the ``GoogleAPI`` facade, by a stateful
  in-memory fake. The facade belongs to common-python-utils and is tested
  there; googleapiclient speaks httplib2, which respx cannot intercept, and
  a fake at the REST level would have to reimplement Drive's query
  language to answer a folder listing. What matters to this cog is the
  state Drive is left in — where a file sits and what it is called after a
  run — and a stateful fake is what lets a test send the same message twice
  and look at the result.
* **Spotify** at ``SpotifyAPI.from_env``, for the same reason (spotipy
  uses requests). Off unless a test asks for it.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Iterator
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import respx
from harness import (
    API_BASE,
    API_KEY,
    DJ_SETS_FOLDER,
    SOURCE_FOLDER,
    VDJ_HISTORY_FOLDER,
    FakeApi,
    FakeDrive,
    FakeGoogle,
    FakeSheets,
    FakeSpotify,
    FakeSwingStation,
    FakeTidal,
    LambdaContext,
    install_api,
)

# ── fixtures ─────────────────────────────────────────────────────────────


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> FakeGoogle:
    from mini_app_polis.google import GoogleAPI

    import music_history_cog.config as config

    sheets = FakeSheets()
    fake = FakeGoogle(drive=FakeDrive(sheets), sheets=sheets)
    monkeypatch.setattr(GoogleAPI, "from_env", classmethod(lambda _cls, **_: fake))
    monkeypatch.setattr(config, "CSV_SOURCE_FOLDER_ID", SOURCE_FOLDER)
    monkeypatch.setattr(config, "DJ_SETS_FOLDER_ID", DJ_SETS_FOLDER)
    monkeypatch.setattr(config, "VDJ_HISTORY_FOLDER_ID", VDJ_HISTORY_FOLDER)
    monkeypatch.setattr(config, "TIMEZONE", "America/Chicago")
    # No test runs the daily re-match by the clock; the ones that want it ask.
    now = dt.datetime.now(ZoneInfo(config.TIMEZONE))
    monkeypatch.setattr(config, "REMATCH_HOUR", (now.hour + 12) % 24)
    # The .m3u parser reads the shared library's config, not this cog's.
    import mini_app_polis.config as shared_config

    monkeypatch.setattr(shared_config, "TIMEZONE", "America/Chicago", raising=False)
    return fake


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeApi]:
    """The API, stubbed. Production environment, this cog's own key."""
    monkeypatch.setenv("KAIANO_API_BASE_URL", API_BASE)
    monkeypatch.setenv("MUSIC_HISTORY_COG_API_KEY", API_KEY)
    monkeypatch.delenv("KAIANO_API_KEY", raising=False)
    monkeypatch.delenv("KAIANO_API_BASE_URL_DEV", raising=False)
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        fake = FakeApi(router=router)
        install_api(router, fake, API_BASE)
        yield fake


@pytest.fixture(autouse=True)
def _no_retry_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """The API client backs off between read retries; a test needn't wait it out."""
    monkeypatch.setattr(
        "mini_app_polis.api.client._sleep", lambda _seconds: None, raising=False
    )


@pytest.fixture(autouse=True)
def _no_spotify(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("SPOTIPY_CLIENT_ID", "SPOTIPY_CLIENT_SECRET", "SPOTIPY_REFRESH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("SPOTIFY_RADIO_PLAYLIST_ID", raising=False)


@pytest.fixture
def spotify(monkeypatch: pytest.MonkeyPatch) -> FakeSpotify:
    """Spotify credentials present, and a fake account behind them."""
    from mini_app_polis.spotify import SpotifyAPI

    for name in ("SPOTIPY_CLIENT_ID", "SPOTIPY_CLIENT_SECRET", "SPOTIPY_REFRESH_TOKEN"):
        monkeypatch.setenv(name, f"test-{name.lower()}")
    monkeypatch.setenv("SPOTIFY_RADIO_PLAYLIST_ID", "pl-radio")
    fake = FakeSpotify()
    fake.playlists["pl-radio"] = {"id": "pl-radio", "name": "WCS Radio", "uris": []}
    monkeypatch.setattr(SpotifyAPI, "from_env", classmethod(lambda _cls: fake))
    return fake


@pytest.fixture(autouse=True)
def _no_swingstation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SWINGSTATION_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_CALENDAR_ID", raising=False)


@pytest.fixture
def swingstation(monkeypatch: pytest.MonkeyPatch) -> FakeSwingStation:
    """SwingStation's key present, and a fake SwingStation behind it."""
    from mini_app_polis.swingstation import SwingStationAPI, SwingStationEvent

    monkeypatch.setenv("SWINGSTATION_API_KEY", "test-swingstation-key")
    # The fixtures' sets are from 2025, before the default backfill start.
    import datetime as dt

    monkeypatch.setattr(
        "music_history_cog.config.SWINGSTATION_BACKFILL_FROM", dt.date(2025, 1, 1)
    )
    fake = FakeSwingStation()
    fake.events_listed = [
        SwingStationEvent("ev-madjam", "MADjam", "convention", "Reston", "US")
    ]
    monkeypatch.setattr(SwingStationAPI, "from_env", classmethod(lambda _cls: fake))
    return fake


TIDAL_SETTINGS = ("TIDAL_CLIENT_ID", "TIDAL_CLIENT_SECRET", "TIDAL_REFRESH_TOKEN")


@pytest.fixture(autouse=True)
def _no_tidal(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in TIDAL_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("TIDAL_RADIO_PLAYLIST_ID", raising=False)


@pytest.fixture
def tidal(monkeypatch: pytest.MonkeyPatch) -> FakeTidal:
    """TIDAL settings present, and a fake owner account behind them."""
    from mini_app_polis.tidal import TidalAPI

    for name in TIDAL_SETTINGS:
        monkeypatch.setenv(name, f"test-{name.lower()}")
    monkeypatch.setenv("TIDAL_RADIO_PLAYLIST_ID", "td-radio")
    fake = FakeTidal()
    fake.playlists["td-radio"] = {"id": "td-radio", "name": "WCS Radio", "tracks": []}
    monkeypatch.setattr(TidalAPI, "from_env", classmethod(lambda _cls: fake))
    return fake


@pytest.fixture
def handler() -> Callable[..., dict]:
    """``lambda_handler``, imported as Lambda would import it."""
    from music_history_cog.worker import lambda_handler

    def invoke(event: dict, context: Any | None = None) -> dict:
        return lambda_handler(
            event, context if context is not None else LambdaContext()
        )

    return invoke
