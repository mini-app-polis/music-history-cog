"""tidal_sync: matching, playlists, radio and snapshot."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fakes import FakeService
from mini_app_polis.tidal import TidalPlaylist, TidalTokenExpired, TidalTrack

from music_history_cog import tidal_sync as ts
from music_history_cog.playlists import Playlist, Playlists


def _track(
    track_id: str, title: str, seconds: float | None = None, *artists: str
) -> TidalTrack:
    return TidalTrack(
        id=track_id,
        title=title,
        version=None,
        duration_seconds=seconds,
        isrc=None,
        artists=artists or ("A",),
    )


def _picked(candidates, artist, title, length=None) -> str | None:
    track = ts.pick_track(candidates, artist, title, length)
    return track.id if track else None


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        ("4:02", 242.0),
        ("1:02:03", 3723.0),
        ("0:03:13", 193.0),
        ("3:13:00", 193.0),  # M:SS stored by a spreadsheet as H:MM
        (" 3:13 ", 193.0),
        ("", None),
        (None, None),
        ("abc", None),
        ("4", None),
        ("0:00", None),
    ],
)
def test_parse_length(value, seconds) -> None:
    assert ts.parse_length(value) == seconds


def test_the_same_title_by_another_artist_is_no_match() -> None:
    """The first result TIDAL gave for "Rihanna Stay", with its length right."""
    cover = _track("cover", "Rihanna Stay", 240.0, "Muzziva")
    assert _picked([cover], "Rihanna", "Stay", 240.0) is None
    song = _track("song", "Stay", 240.0, "Rihanna")
    assert _picked([cover, song], "Rihanna", "Stay", 240.0) == "song"


def test_a_short_title_inside_a_longer_one_is_no_match() -> None:
    longer = _track("longer", "Stay With Me", 200.0, "Rihanna")
    assert _picked([longer], "Rihanna", "Stay", 200.0) is None


def test_the_length_chooses_between_matches_and_never_refuses_one() -> None:
    album = _track("album", "Adorn", 193.0, "Miguel")
    edit = _track("edit", "Adorn", 150.0, "Miguel")
    unknown = _track("unknown", "Adorn", None, "Miguel")

    assert _picked([unknown, album, edit], "Miguel", "Adorn", 155.0) == "edit"
    # A DJ's edit is shorter than anything on TIDAL: the song still matches.
    assert _picked([album], "Miguel", "Adorn", 90.0) == "album"
    assert _picked([unknown], "Miguel", "Adorn", 193.0) == "unknown"


def test_without_a_length_tidals_order_decides() -> None:
    first = _track("first", "Adorn", 150.0, "Miguel")
    second = _track("second", "Adorn", 193.0, "Miguel")
    assert _picked([first, second], "Miguel", "Adorn") == "first"


@pytest.mark.parametrize(
    ("artist", "title"),
    [
        ("Drake feat. Rihanna", "Too Good"),
        ("Drake", "Too Good (feat. Rihanna)"),
        ("Drake & Rihanna", "Too Good"),
        ("Drake", "Too Good"),
    ],
)
def test_a_featured_artist_is_written_many_ways(artist, title) -> None:
    song = _track("song", "Too Good", 263.0, "Drake", "Rihanna")
    assert _picked([song], artist, title, 263.0) == "song"


def test_the_in_an_artists_name_does_not_matter() -> None:
    song = _track("song", "Macho Man", 200.0, "Village People")
    assert _picked([song], "The Village People", "Macho Man") == "song"
    band = _track("band", "This Is the Day", 200.0, "The The")
    assert _picked([band], "The The", "This Is the Day") == "band"


def test_a_version_the_set_did_not_name_comes_after_the_song_itself() -> None:
    song = _track("song", "Hush", 180.0, "The Marías")
    remix = _track("remix", "Hush (Still Woozy Remix)", 150.0, "The Marías")
    live = _track("live", "Hush (Live)", 151.0, "The Marías")

    # Its length is nearer a remix, but the DJ's edit is of the song.
    assert _picked([remix, live, song], "The Marías", "Hush (93 Edit)", 150.0) == "song"
    assert _picked([song, live, remix], "The Marías", "Hush (A Remix)", 180.0) == "song"
    assert _picked([remix, live], "The Marías", "Hush (Live)", 150.0) == "live"
    # The only one there is still counts.
    assert _picked([live], "The Marías", "Hush", 180.0) == "live"


def test_the_owners_choice_comes_before_any_other_match(monkeypatch) -> None:
    monkeypatch.setitem(
        ts.CHOSEN, ts._song_key("Bobby Brown", "My Perogative"), "right"
    )
    karaoke = _track("karaoke", "My Perogative (Karaoke Version)", 272.0, "Bobby Brown")
    right = _track("right", "My Prerogative", 292.0, "Bobby Brown")

    assert _picked([karaoke, right], "bobby brown", "My Perogative", 272.0) == "right"
    # When TIDAL does not find it, the song is matched like any other.
    assert _picked([karaoke], "Bobby Brown", "My Perogative", 272.0) == "karaoke"


def test_each_song_the_owner_chose_a_track_for_is_listed_once() -> None:
    songs = json.loads(
        Path(ts.__file__).with_name("tidal_songs.json").read_text(encoding="utf-8")
    )
    assert len(ts.CHOSEN) == len(songs)
    assert all(key[0] and key[1] and track for key, track in ts.CHOSEN.items())


@pytest.mark.parametrize("version", ["Commentary", "Extended"])
def test_a_commentary_or_extended_version_comes_after_the_song_itself(version) -> None:
    song = _track("song", "Adorn", 193.0, "Miguel")
    other = _track("other", f"Adorn ({version})", 150.0, "Miguel")

    # Its length is nearer the other version, but the set did not name one.
    assert _picked([other, song], "Miguel", "Adorn", 150.0) == "song"
    assert _picked([song, other], "Miguel", f"Adorn ({version})", 150.0) == "other"


@pytest.mark.parametrize(
    ("ours", "tidals"),
    [
        ("Grace Gaustad", "Gaustad"),
        ("Mar", "Mar Omin"),
        ("Soul Decision", "soulDecision"),
        ("Amber Mack", "Amber Mark"),
    ],
)
def test_an_artist_spelled_a_little_differently_is_the_last_choice(
    ours, tidals
) -> None:
    near = _track("near", "Sandman", 200.0, tidals)
    assert _picked([near], ours, "Sandman", 200.0) == "near"
    same = _track("same", "Sandman", 260.0, ours)
    assert _picked([near, same], ours, "Sandman", 200.0) == "same"
    # The title still has to be the same one.
    other = _track("other", "Sandcastle", 200.0, tidals)
    assert _picked([other], ours, "Sandman", 200.0) is None


def test_a_name_only_near_needs_the_length_to_agree() -> None:
    near = _track("near", "Just a Friend", 150.0, "Mario Vazquez")
    assert _picked([near], "Mario", "Just a Friend", 200.0) is None
    # Words before the name make it someone else's.
    other = _track("other", "Hello", 200.0, "Ryan Mackin Adele")
    assert _picked([other], "Adele", "Hello", 200.0) is None


def test_a_featured_artist_the_set_names_comes_first() -> None:
    solo = _track("solo", "G Train", 200.0, "Thirdstory")
    both = _track("both", "G Train", 230.0, "Thirdstory", "Pusha T")
    pair = [solo, both]
    assert _picked(pair, "Thirdstory", "G Train (Feat. Pusha T)", 200.0) == "both"
    assert _picked(pair, "Thirdstory feat. Pusha T", "G Train", 200.0) == "both"


def test_an_artist_the_set_leaves_out_matters_less_than_the_length() -> None:
    """The sheet says only Sam Smith; a live one of him alone is longer."""
    song = _track("song", "Dancing With A Stranger", 171.0, "Sam Smith", "Normani")
    alone = _track("alone", "Dancing With A Stranger", 240.0, "Sam Smith")
    wanted = ("Sam Smith", "Dancing With A Stranger")
    assert _picked([alone, song], *wanted, 171.0) == "song"
    assert _picked([song, alone], *wanted) == "alone"


def test_a_track_with_no_artist_is_no_match() -> None:
    nameless = TidalTrack(
        id="t", title="Adorn", version=None, duration_seconds=193.0, isrc=None
    )
    assert _picked([nameless], "Miguel", "Adorn", 193.0) is None


def test_missing_settings_name_the_refresh_token(monkeypatch) -> None:
    for name in ("TIDAL_CLIENT_ID", "TIDAL_CLIENT_SECRET", "TIDAL_REFRESH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    assert ts.missing_tidal_settings() == [
        "TIDAL_CLIENT_ID",
        "TIDAL_CLIENT_SECRET",
        "TIDAL_REFRESH_TOKEN",
    ]
    assert ts.get_tidal_client() is None


def test_a_sets_playlist_says_whether_it_is_new() -> None:
    service = FakeService(Playlist("p1", "Old"))
    playlists = Playlists(service)

    old = ts.create_tidal_playlist_for_set(playlists, "Old", ["a", "b", "a"])
    new = ts.create_tidal_playlist_for_set(playlists, "New", ["a"])

    assert old == ts.TidalOutcome(True, filled=True)
    assert new == ts.TidalOutcome(True, created=True, filled=True)
    assert service.tracks["p1"] == ["a", "b"]


def test_no_tracks_makes_no_playlist() -> None:
    service = FakeService()
    outcome = ts.create_tidal_playlist_for_set(Playlists(service), "Set", [])
    assert (outcome.ok, outcome.filled) == (True, False)
    assert (service.steps, service.listings) == ([], 0)


def test_tidal_as_a_playlist_service() -> None:
    raw = TidalPlaylist("p", "Mix", tracks_total=4, description="d")
    td = MagicMock()
    td.owned_playlists.return_value = [raw]
    td.get_playlist.return_value = raw
    td.create_playlist.return_value = "new"
    service = ts.TidalPlaylists(td)

    mix = Playlist("p", "Mix", "d", 4, raw)
    assert (service.listing(), service.read("p")) == ([mix], mix)
    assert service.create("Set", "d") == "new"
    service.clear("p")
    service.add("p", ["t"])
    service.describe("p", "d2")
    td.clear_playlist.assert_called_once_with("p")
    td.add_tracks.assert_called_once_with("p", ["t"])
    td.update_playlist_description.assert_called_once_with("p", "d2")


def test_a_new_set_feeds_the_radio_unless_told_not_to(monkeypatch) -> None:
    monkeypatch.setenv("TIDAL_RADIO_PLAYLIST_ID", "radio")
    td = MagicMock()
    td.search_tracks.return_value = [_track("t1", "Song", 200.0)]
    service = FakeService()
    tracks = [{"artist": "A", "title": "Song", "length": "3:20"}, {"title": "x"}]

    outcome = ts.sync_set_to_tidal(td, "Set", tracks, playlists=Playlists(service))

    assert outcome.created and outcome.ok
    td.search_tracks.assert_called_once_with("A Song")
    assert service.tracks[service.named("Set").id] == ["t1"]
    td.add_tracks.assert_called_once_with("radio", ["t1"])
    td.trim_playlist.assert_called_once_with("radio", ts.RADIO_LIMIT)

    td.add_tracks.reset_mock()
    ts.sync_set_to_tidal(
        td, "Other", tracks, playlists=Playlists(service), feed_radio=False
    )
    assert service.tracks[service.named("Other").id] == ["t1"]
    td.add_tracks.assert_not_called()


def test_an_unset_radio_is_skipped_not_failed(monkeypatch) -> None:
    monkeypatch.delenv("TIDAL_RADIO_PLAYLIST_ID", raising=False)
    td = MagicMock()
    assert ts.update_tidal_radio_playlist(td, ["t1"]).ok
    td.add_tracks.assert_not_called()


def test_a_failed_radio_keeps_the_created_flag(monkeypatch) -> None:
    monkeypatch.setenv("TIDAL_RADIO_PLAYLIST_ID", "radio")
    td = MagicMock()
    td.search_tracks.return_value = [_track("t1", "Song")]
    td.trim_playlist.side_effect = TidalTokenExpired("refused")

    outcome = ts.sync_set_to_tidal(
        td,
        "Set",
        [{"artist": "A", "title": "Song"}],
        playlists=Playlists(FakeService()),
    )

    assert (outcome.ok, outcome.created, outcome.token_expired) == (False, True, True)
    assert outcome.detail.startswith("radio: ")


def test_a_search_failure_is_an_outcome_not_a_raise() -> None:
    td = MagicMock()
    td.search_tracks.side_effect = RuntimeError("down")
    outcome = ts.sync_set_to_tidal(
        td,
        "Set",
        [{"artist": "A", "title": "S"}],
        playlists=Playlists(FakeService()),
    )
    assert not outcome.ok and "RuntimeError" in outcome.detail


def test_the_snapshot_is_skipped_without_an_api_url(monkeypatch) -> None:
    monkeypatch.setattr(ts, "api_base_url", lambda: "")
    td = MagicMock()
    service = FakeService()
    assert ts.push_tidal_playlists_to_api(td, Playlists(service)) is None
    assert service.listings == 0
    assert td.mock_calls == []


def test_the_snapshot_carries_the_owner_and_each_playlist(monkeypatch) -> None:
    monkeypatch.setattr(ts, "api_base_url", lambda: "https://api.example")
    client = MagicMock()
    client.ingest_tidal_playlists.return_value = MagicMock(upserted=1, unchanged=0)
    monkeypatch.setattr(ts, "api_client", lambda: client)
    td = MagicMock()
    td.user_id.return_value = "210011912"
    td.owned_playlists.return_value = [
        TidalPlaylist(
            "p1",
            "Set",
            tracks_total=3,
            last_modified_at=dt.datetime(2026, 12, 1, tzinfo=dt.UTC),
        ),
        TidalPlaylist("", "nameless id"),
    ]

    assert ts.push_tidal_playlists_to_api(td, Playlists(ts.TidalPlaylists(td))) == (
        1,
        0,
    )

    (payload,) = client.ingest_tidal_playlists.call_args.args
    (sent,) = payload.playlists
    assert (sent.id, sent.url, sent.owner_id) == (
        "p1",
        "https://tidal.com/playlist/p1",
        "210011912",
    )


def test_the_sign_in_link_comes_from_the_api_url(monkeypatch) -> None:
    monkeypatch.setattr(ts, "api_base_url", lambda: "https://api.example/")
    assert ts.sign_in_url() == "https://api.example/v1/tidal/authorize"
    monkeypatch.setattr(ts, "api_base_url", lambda: "")
    assert ts.sign_in_url() is None
