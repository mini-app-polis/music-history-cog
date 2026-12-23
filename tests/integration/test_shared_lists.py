"""One read of each list a run, and playlists that say they are unfinished.

End to end through the Lambda handler, with every service behind a fake.
"""

from __future__ import annotations

import datetime as dt

import pytest
from harness import (
    DJ_SETS_FOLDER,
    SOURCE_FOLDER,
    FakeApi,
    FakeGoogle,
    FakeSpotify,
    FakeSwingStation,
    FakeTidal,
    run_body,
    sqs_event,
    sqs_record,
)
from mini_app_polis.tidal import TidalTrack

from music_history_cog import repair
from music_history_cog.playlists import UNFINISHED_NEW, UNFINISHED_REFILL

SONGS = [("Miguel", "Adorn"), ("Rihanna", "Stay"), ("Bruno Mars", "Treasure")]
SET_CSV = "Title,Artist,Length\n" + "".join(f"{t},{a},3:13\n" for a, t in SONGS)
URIS = [f"spotify:track:{title}" for _, title in SONGS]
TIDAL_IDS = [f"t-{title}" for _, title in SONGS]


def _name(days_ago: int, venue: str = "MADjam") -> str:
    return f"{(repair.today() - dt.timedelta(days=days_ago)).isoformat()} {venue}"


def _event(message_id: str) -> dict:
    return sqs_event(sqs_record(run_body("process-new-files"), message_id))


def _earlier(google: FakeGoogle, name: str) -> None:
    """A set an earlier run uploaded and archived."""
    year = google.drive.ensure_folder(DJ_SETS_FOLDER, name[:4])
    google.drive.add_sheet(year, f"{name}.csv", SET_CSV)


@pytest.fixture
def rematch_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every step runs, the daily re-match too."""
    from zoneinfo import ZoneInfo

    from music_history_cog import config

    now = dt.datetime.now(ZoneInfo(config.TIMEZONE))
    monkeypatch.setattr(config, "REMATCH_HOUR", now.hour)


@pytest.fixture
def music(spotify: FakeSpotify, tidal: FakeTidal, rematch_hour):  # noqa: ARG001
    """Both services with every song, two to a request."""
    for artist, title in SONGS:
        spotify.catalog[(artist, title)] = f"spotify:track:{title}"
        tidal.catalog[f"{artist} {title}"] = [
            TidalTrack(f"t-{title}", title, None, 193.0, None, (artist,))
        ]
    spotify.batch = tidal.batch = 2
    return spotify, tidal


# ── one read of each list ────────────────────────────────────────────────


def test_a_run_reads_each_list_once_whatever_it_does(
    google: FakeGoogle,
    api: FakeApi,
    music,
    swingstation: FakeSwingStation,
    handler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """New sets, repairs, the re-match, publishing and both snapshots."""
    monkeypatch.setattr("music_history_cog.config.REPAIR_MAX_PER_RUN", 9)
    spotify, tidal = music
    for days in (3, 4):
        google.drive.add_file(SOURCE_FOLDER, f"{_name(days)}.csv", SET_CSV)
    for days in (10, 11):
        _earlier(google, _name(days))

    handler(_event("one"))

    assert (spotify.listings, tidal.listings) == (1, 1)
    assert len(api.calls["GET /v1/sets"]) == 1
    names = {_name(days) for days in (3, 4, 10, 11)} | {"WCS Radio"}
    for service in (spotify, tidal):
        assert {p["name"] for p in service.playlists.values()} == names
    # What the run made is in the snapshots, with its songs, unread again.
    for path in ("/v1/spotify/playlists", "/v1/tidal/playlists"):
        [snapshot] = api.bodies(path)
        totals = {p["name"]: p["tracks_total"] for p in snapshot["playlists"]}
        assert set(totals) == names
        assert {totals[n] for n in names - {"WCS Radio"}} == {len(SONGS)}


def test_publishing_sees_the_set_and_playlist_repaired_before_it(
    google: FakeGoogle,
    api: FakeApi,
    music,
    swingstation: FakeSwingStation,
    handler,
) -> None:
    """The API did not have the set when the run read its sets."""
    spotify, _ = music
    name = _name(5)
    _earlier(google, name)

    handler(_event("one"))

    [upload] = swingstation.uploads
    assert upload.spotify_url.endswith(spotify.named(name)["id"])
    assert api.set_named(name)["swingstation_set_id"] == "ss-1"
    assert len(api.calls["GET /v1/sets"]) == 1


def test_a_list_that_fails_stops_only_the_steps_that_need_it(
    google: FakeGoogle, api: FakeApi, music, handler
) -> None:
    spotify, tidal = music
    name = _name(5)
    _earlier(google, name)
    api.fail("GET /v1/sets", 400)

    handler(_event("one"))

    assert api.bodies("/v1/ingest") == []
    assert spotify.named(name)["uris"] == URIS
    assert tidal.playlists[tidal.named(name).id]["tracks"] == TIDAL_IDS
    assert api.severities() == ["WARN"]


# ── unfinished playlists ─────────────────────────────────────────────────


@pytest.mark.parametrize(("batch", "left"), [(1, 0), (2, 2)])
def test_a_playlist_left_unfinished_is_filled_next_run_and_feeds_the_radio_once(
    google: FakeGoogle,
    api: FakeApi,
    music,
    swingstation: FakeSwingStation,
    handler,
    batch: int,
    left: int,
) -> None:
    """The first request fails, or a later one."""
    spotify, tidal = music
    name = _name(1)
    google.drive.add_file(SOURCE_FOLDER, f"{name}.csv", SET_CSV)
    spotify.fail(f"add_tracks:pl-2:batch-{batch}", RuntimeError("502"))
    tidal.fail(f"add_tracks:td-2:batch-{batch}", RuntimeError("502"))

    handler(_event("one"))

    playlist = spotify.named(name)
    assert len(playlist["uris"]) == left
    assert playlist["description"].startswith(UNFINISHED_NEW)
    assert len(tidal.playlists["td-2"]["tracks"]) == left
    assert tidal.named(name).description.startswith(UNFINISHED_NEW)
    # Not a playlist to send anyone to, and its songs are not on the radio.
    assert swingstation.uploads == []
    assert spotify.playlists["pl-radio"]["uris"] == []
    assert tidal.playlists["td-radio"]["tracks"] == []

    for message in ("two", "three"):
        handler(_event(message))
        assert playlist["uris"] == URIS
        assert not playlist["description"].startswith(UNFINISHED_NEW)
        assert tidal.playlists["td-2"]["tracks"] == TIDAL_IDS
        assert not tidal.named(name).description.startswith(UNFINISHED_NEW)
        assert spotify.playlists["pl-radio"]["uris"] == URIS
        assert tidal.playlists["td-radio"]["tracks"] == TIDAL_IDS
        assert len(swingstation.uploads) == 1


def test_a_refill_that_failed_is_finished_next_run_without_the_radio(
    google: FakeGoogle, api: FakeApi, music, handler
) -> None:
    """The daily re-match found a song more, and clearing came first."""
    spotify, _ = music
    name = _name(5)
    _earlier(google, name)
    api.has_set(name, name[:10], name[11:])
    api.set_named(name).update(swingstation_set_id="ss-9", start_time="20:00:00")
    spotify.playlists["pl-old"] = {"id": "pl-old", "name": name, "uris": URIS[:2]}
    spotify.fail("add_tracks:pl-old:batch-1", RuntimeError("502"))

    handler(_event("one"))

    playlist = spotify.playlists["pl-old"]
    assert playlist["uris"] == []
    assert playlist["description"].startswith(UNFINISHED_REFILL)

    handler(_event("two"))

    assert playlist["uris"] == URIS
    assert "being updated" not in playlist["description"]
    assert spotify.playlists["pl-radio"]["uris"] == []


def test_a_run_killed_between_two_requests_is_put_right_by_the_next(
    google: FakeGoogle, api: FakeApi, music, handler
) -> None:
    """Nothing gets to tidy up: Lambda has stopped the process."""
    spotify, tidal = music
    name = _name(5)
    _earlier(google, name)
    api.has_set(name, name[:10], name[11:])

    class Killed(BaseException):
        pass

    spotify.fail("add_tracks:pl-2:batch-2", Killed())
    with pytest.raises(Killed):
        handler(_event("one"))
    assert spotify.named(name)["uris"] == URIS[:2]
    assert spotify.named(name)["description"].startswith(UNFINISHED_NEW)

    handler(_event("two"))

    assert spotify.named(name)["uris"] == URIS
    assert spotify.playlists["pl-radio"]["uris"] == URIS
    assert tidal.playlists[tidal.named(name).id]["tracks"] == TIDAL_IDS


# ── matching on TIDAL ────────────────────────────────────────────────────


def test_a_tidal_playlist_leaves_out_another_artists_song(
    google: FakeGoogle, api: FakeApi, music, handler
) -> None:
    _, tidal = music
    tidal.catalog["Rihanna Stay"] = [
        TidalTrack("t-cover", "Rihanna Stay", None, 193.0, None, ("Muzziva",)),
        TidalTrack("t-longer", "Stay With Me", None, 193.0, None, ("Rihanna",)),
        TidalTrack("t-Stay", "Stay", None, 240.0, None, ("Rihanna", "Mikky Ekko")),
    ]
    name = _name(1)
    google.drive.add_file(SOURCE_FOLDER, f"{name}.csv", SET_CSV)

    handler(_event("one"))

    assert tidal.playlists[tidal.named(name).id]["tracks"] == TIDAL_IDS
