"""scripts/list_short_playlists.py and scripts/rematch_tidal.py: listed
first, and changed only with --apply."""

from __future__ import annotations

import csv
import datetime as dt
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fakes import FakeLists, FakeService
from mini_app_polis.tidal import TidalPlaylist, TidalPlaylistItem, TidalTrack

from music_history_cog import tidal_sync
from music_history_cog.playlists import UNFINISHED_REFILL, Playlist, Playlists
from music_history_cog.repair import SetSheet


def _script(name: str):
    path = Path(__file__).resolve().parents[2] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # its dataclasses look themselves up
    spec.loader.exec_module(module)
    return module


short = _script("list_short_playlists")
rematch = _script("rematch_tidal")


# ── list_short_playlists ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("service", "has", "songs", "other", "listed"),
    [
        ("Spotify", 0, 135, 118, True),  # over 100 songs in one request, refused
        ("TIDAL", 0, 40, None, True),
        ("TIDAL", 50, 90, 80, True),  # the second request failed
        ("TIDAL", 50, 50, 50, False),
        ("Spotify", 50, 60, 55, False),  # not where Spotify's requests end
        ("Spotify", 20, 60, 55, True),
        ("TIDAL", 9, 45, 11, False),  # routines: neither service has the songs
        ("TIDAL", 44, 60, 58, False),
    ],
)
def test_what_counts_as_short(service, has, songs, other, listed) -> None:
    assert bool(short.why_short(service, has, songs, other)) is listed


@pytest.fixture
def account(monkeypatch):
    """Two sets, one of them empty on Spotify."""
    services = {
        "spotify": FakeService(
            Playlist("sp-1", "2025-01-04 Boston", "Set history", 0),
            Playlist("sp-2", "2025-01-25 Freedom", "", 60),
            Playlist("sp-3", "Not a set", "", 0),
        ),
        "tidal": FakeService(
            Playlist("td-1", "2025-01-04 Boston", "", 118),
            Playlist("td-2", "2025-01-25 Freedom", UNFINISHED_REFILL, 0),
        ),
    }
    lists = SimpleNamespace(
        spotify=lambda _sp: Playlists(services["spotify"]),
        tidal=lambda _td: Playlists(services["tidal"]),
        api_sets=lambda: {
            "2025-01-04 Boston": SimpleNamespace(track_count=135),
            "2025-01-25 Freedom": SimpleNamespace(track_count=66),
            "2025-02-01 No playlist": SimpleNamespace(track_count=3),
        },
    )
    monkeypatch.setattr(short, "RunLists", lambda _g: lists)
    monkeypatch.setattr(short.GoogleAPI, "from_env", MagicMock())
    monkeypatch.setattr(short, "get_spotify_client", MagicMock())
    monkeypatch.setattr(short, "get_tidal_client", MagicMock())
    monkeypatch.setenv("SPOTIPY_REDIRECT_URI", "x")
    return services


def _run(module, monkeypatch, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", [module.__name__, *args])
    return module.main()


def test_a_dry_run_lists_the_short_ones_and_marks_none(
    account, monkeypatch, capsys
) -> None:
    assert _run(short, monkeypatch) == 0
    out = capsys.readouterr().out
    assert "2025-01-04 Boston: empty" in out and "1 listed, nothing changed" in out
    assert "Freedom" not in out  # already the repair pass's
    assert account["spotify"].steps == account["tidal"].steps == []


def test_apply_marks_them_for_the_repair_pass(account, monkeypatch) -> None:
    assert _run(short, monkeypatch, "--apply") == 0
    assert account["spotify"].steps == [
        ("describe", "sp-1", f"{UNFINISHED_REFILL} Set history")
    ]
    assert account["tidal"].steps == []


def test_only_leaves_the_other_sets_out(account, monkeypatch, capsys) -> None:
    _run(short, monkeypatch, "--only", "2025-01-25 Freedom", "--apply")
    assert "No set playlist is short." in capsys.readouterr().out
    assert account["spotify"].steps == []


def test_missing_settings_stop_both_scripts(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("SPOTIPY_REDIRECT_URI", "x")
    monkeypatch.setattr(short, "get_spotify_client", lambda: None)
    monkeypatch.setattr(short, "get_tidal_client", lambda: None)
    monkeypatch.setattr(rematch, "get_tidal_client", lambda: None)
    assert _run(short, monkeypatch) == 1
    assert _run(rematch, monkeypatch, "--out", str(tmp_path)) == 1


# ── rematch_tidal ────────────────────────────────────────────────────────

SET = "2016-05-06 Social"


def _track(track_id: str, artist: str, title: str) -> TidalTrack:
    return TidalTrack(track_id, title, None, 200.0, None, (artist,))


@pytest.fixture
def tidal(monkeypatch, tmp_path):
    """One set of five songs, and the playlist title matching gave it."""
    searches = {
        "Rihanna Stay": [
            _track("cover", "Muzziva", "Rihanna Stay"),
            _track("stay", "Rihanna", "Stay"),
        ],
        "Miguel Adorn": [_track("adorn", "Miguel", "Adorn")],
        "Drake Too Good": [_track("good", "Drake", "Too Good")],
        "Nobody Lost": [_track("wrong", "Someone", "Lost")],
    }
    playlist = TidalPlaylist("p", SET, tracks_total=4)
    td = MagicMock()
    td.search_tracks.side_effect = searches.__getitem__
    td.owned_playlists.return_value = [playlist]
    td.get_playlist.return_value = playlist
    td.playlist_items.return_value = [
        TidalPlaylistItem(track_id, "i")
        for track_id in ("cover", "adorn", "wrong", "stray")
    ]
    sheet = SetSheet("s1", SET, dt.date(2016, 5, 6), "Social")
    songs = [
        {"artist": "Rihanna", "title": "Stay", "length": "4:00"},
        {"artist": "Miguel", "title": "Adorn"},
        {"artist": "Drake", "title": "Too Good"},
        {"artist": "Miguel", "title": "Adorn"},
        {"artist": "Nobody", "title": "Lost"},
        {"artist": "", "title": "Talking"},
    ]
    other = SetSheet("s2", "2016-05-07 No playlist", dt.date(2016, 5, 7), "X")
    monkeypatch.setattr(rematch, "RunLists", lambda _g: FakeLists([other, sheet]))
    monkeypatch.setattr(rematch.GoogleAPI, "from_env", MagicMock())
    monkeypatch.setattr(rematch, "get_tidal_client", lambda: td)
    read = MagicMock(return_value=songs)
    monkeypatch.setattr(rematch, "read_tracks_from_sheet", read)
    return SimpleNamespace(td=td, read=read, songs=songs, out=tmp_path)


def test_a_dry_run_writes_what_each_set_would_gain_and_lose(tidal, monkeypatch) -> None:
    assert _run(rematch, monkeypatch, "--out", str(tidal.out)) == 0

    with (tidal.out / "tidal_rematch.csv").open(encoding="utf-8") as f:
        rows = list(csv.reader(f))[1:]
    assert rows == [
        [SET, "replace", "Rihanna - Stay", "Muzziva - Rihanna Stay", "Rihanna - Stay"],
        [SET, "add", "Drake - Too Good", "", "Drake - Too Good"],
        [SET, "remove", "Nobody - Lost", "Someone - Lost", ""],
        [SET, "remove", "", "stray", ""],
    ]
    tidal.td.add_tracks.assert_not_called()
    tidal.td.clear_playlist.assert_not_called()


def test_apply_does_what_the_dry_run_said_without_asking_again(
    tidal, monkeypatch
) -> None:
    _run(rematch, monkeypatch, "--out", str(tidal.out))
    tidal.td.search_tracks.reset_mock()
    tidal.td.playlist_items.reset_mock()
    tidal.read.reset_mock()

    assert _run(rematch, monkeypatch, "--out", str(tidal.out), "--apply") == 0

    tidal.td.add_tracks.assert_called_once_with("p", ["stay", "adorn", "good"])
    tidal.td.trim_playlist.assert_not_called()  # no radio
    for call in (tidal.td.search_tracks, tidal.td.playlist_items, tidal.read):
        call.assert_not_called()

    # A second time there is nothing left to do.
    tidal.td.add_tracks.reset_mock()
    _run(rematch, monkeypatch, "--out", str(tidal.out), "--apply")
    tidal.td.add_tracks.assert_not_called()


def test_another_copy_of_the_same_recording_is_kept(tidal, monkeypatch) -> None:
    """TIDAL has the song on two releases, and the other is a second nearer."""

    def copy(track_id: str, seconds: float) -> TidalTrack:
        return TidalTrack(track_id, "Adorn", None, seconds, None, ("Miguel",))

    tidal.read.return_value = [{"artist": "Miguel", "title": "Adorn", "length": "3:13"}]
    tidal.td.playlist_items.return_value = [TidalPlaylistItem("single", "i")]
    tidal.td.search_tracks.side_effect = lambda _q: [
        copy("album", 193.0),
        copy("single", 194.0),
    ]
    _run(rematch, monkeypatch, "--out", str(tidal.out), "--apply")
    tidal.td.add_tracks.assert_not_called()

    # A different length is a different recording, and the nearer one wins.
    (tidal.out / "tidal_rematch_cache.json").unlink()
    tidal.td.search_tracks.side_effect = lambda _q: [
        copy("album", 193.0),
        copy("single", 240.0),
    ]
    _run(rematch, monkeypatch, "--out", str(tidal.out), "--apply")
    tidal.td.add_tracks.assert_called_once_with("p", ["album"])


def test_a_set_nothing_matches_is_left_alone(tidal, monkeypatch, capsys) -> None:
    tidal.read.return_value = [{"artist": "Nobody", "title": "Lost"}]
    _run(rematch, monkeypatch, "--out", str(tidal.out), "--apply")
    assert "no song matches: left alone" in capsys.readouterr().out
    tidal.td.clear_playlist.assert_not_called()


def test_a_skipped_set_is_not_matched(tidal, monkeypatch) -> None:
    _run(rematch, monkeypatch, "--out", str(tidal.out), "--skip", SET, "--apply")
    tidal.td.search_tracks.assert_not_called()


def test_a_failure_is_named_and_what_was_answered_is_kept(
    tidal, monkeypatch, capsys
) -> None:
    answer = tidal.td.search_tracks.side_effect

    def fails_late(query):
        if query == "Nobody Lost":
            raise RuntimeError("TIDAL 503")
        return answer(query)

    tidal.td.search_tracks.side_effect = fails_late
    assert _run(rematch, monkeypatch, "--out", str(tidal.out), "--apply") == 1
    assert "FAILED: RuntimeError: TIDAL 503" in capsys.readouterr().out
    tidal.td.clear_playlist.assert_not_called()

    tidal.td.search_tracks.reset_mock(side_effect=True)
    tidal.td.search_tracks.side_effect = answer
    assert _run(rematch, monkeypatch, "--out", str(tidal.out)) == 0
    tidal.td.search_tracks.assert_called_once_with("Nobody Lost")


def test_the_rematch_takes_the_owners_choice_over_what_is_on_the_playlist(
    monkeypatch,
) -> None:
    key = tidal_sync._song_key("Bryce Fox", "Bodie")
    monkeypatch.setitem(tidal_sync.CHOSEN, key, "right")
    right = TidalTrack("right", "Bodies", None, 143.0, None, ("Bryce Fox",))
    other = TidalTrack("other", "Something Else", None, 143.0, None, ("Bryce Fox",))

    song = ["Bryce Fox", "Bodie", "2:23"]
    assert rematch._choose([other, right], song, {"other"}) is right
