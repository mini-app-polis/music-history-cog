"""tidal_sync: matching by title and length, playlists, radio and snapshot."""

from __future__ import annotations

import datetime as dt
from unittest.mock import MagicMock

import pytest
from mini_app_polis.tidal import TidalPlaylist, TidalTokenExpired, TidalTrack

from music_history_cog import tidal_sync as ts


def _track(track_id: str, title: str, seconds: float | None = None) -> TidalTrack:
    return TidalTrack(
        id=track_id, title=title, version=None, duration_seconds=seconds, isrc=None
    )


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


def test_with_a_length_only_a_close_duration_matches() -> None:
    candidates = [
        _track("ext", "Leave The Door Open (Extended)", 330.0),
        _track("none", "Leave The Door Open", None),
        _track("ok", "Leave The Door Open", 244.5),
    ]
    assert ts.pick_track(candidates, "Leave The Door Open", 242.0).id == "ok"
    assert ts.pick_track(candidates, "Leave The Door Open", 200.0) is None


def test_without_a_length_the_first_title_match_wins() -> None:
    candidates = [_track("other", "Something Else"), _track("t", "Adorn (Remix)")]
    assert ts.pick_track(candidates, "Adorn", None).id == "t"
    assert ts.pick_track(candidates, "Nothing Like It", None) is None
    assert ts.pick_track(candidates, "(  )", None) is None


def test_missing_settings_name_the_refresh_token(monkeypatch) -> None:
    for name in ("TIDAL_CLIENT_ID", "TIDAL_CLIENT_SECRET", "TIDAL_REFRESH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    assert ts.missing_tidal_settings() == [
        "TIDAL_CLIENT_ID",
        "TIDAL_CLIENT_SECRET",
        "TIDAL_REFRESH_TOKEN",
    ]
    assert ts.get_tidal_client() is None


def test_an_existing_set_playlist_is_refilled_not_created() -> None:
    td = MagicMock()
    td.find_playlist_by_name.return_value = TidalPlaylist("p1", "Set")

    outcome = ts.create_tidal_playlist_for_set(td, "Set", ["a", "b", "a"])

    assert outcome == ts.TidalOutcome(True)
    td.clear_playlist.assert_called_once_with("p1")
    td.add_tracks.assert_called_once_with("p1", ["a", "b"])
    td.create_playlist.assert_not_called()


def test_no_tracks_makes_no_playlist() -> None:
    td = MagicMock()
    assert ts.create_tidal_playlist_for_set(td, "Set", []).ok
    td.find_playlist_by_name.assert_not_called()


def test_a_new_set_feeds_the_radio_unless_told_not_to(monkeypatch) -> None:
    monkeypatch.setenv("TIDAL_RADIO_PLAYLIST_ID", "radio")
    td = MagicMock()
    td.search_tracks.return_value = [_track("t1", "Song", 200.0)]
    td.find_playlist_by_name.return_value = None
    td.create_playlist.return_value = "new"
    tracks = [{"artist": "A", "title": "Song", "length": "3:20"}, {"title": "x"}]

    outcome = ts.sync_set_to_tidal(td, "Set", tracks)

    assert outcome.created and outcome.ok
    td.search_tracks.assert_called_once_with("A Song")
    assert td.add_tracks.call_args_list[-1].args == ("radio", ["t1"])
    td.trim_playlist.assert_called_once_with("radio", ts.RADIO_LIMIT)

    td.reset_mock()
    td.search_tracks.return_value = [_track("t1", "Song", 200.0)]
    td.find_playlist_by_name.return_value = None
    td.create_playlist.return_value = "new"
    ts.sync_set_to_tidal(td, "Set", tracks, feed_radio=False)
    assert [c.args[0] for c in td.add_tracks.call_args_list] == ["new"]


def test_an_unset_radio_is_skipped_not_failed(monkeypatch) -> None:
    monkeypatch.delenv("TIDAL_RADIO_PLAYLIST_ID", raising=False)
    td = MagicMock()
    assert ts.update_tidal_radio_playlist(td, ["t1"]).ok
    td.add_tracks.assert_not_called()


def test_a_failed_radio_keeps_the_created_flag(monkeypatch) -> None:
    monkeypatch.setenv("TIDAL_RADIO_PLAYLIST_ID", "radio")
    td = MagicMock()
    td.search_tracks.return_value = [_track("t1", "Song")]
    td.find_playlist_by_name.return_value = None
    td.create_playlist.return_value = "new"
    td.add_tracks.side_effect = [None, None]
    td.trim_playlist.side_effect = TidalTokenExpired("refused")

    outcome = ts.sync_set_to_tidal(td, "Set", [{"artist": "A", "title": "Song"}])

    assert (outcome.ok, outcome.created, outcome.token_expired) == (False, True, True)
    assert outcome.detail.startswith("radio: ")


def test_a_search_failure_is_an_outcome_not_a_raise() -> None:
    td = MagicMock()
    td.search_tracks.side_effect = RuntimeError("down")
    outcome = ts.sync_set_to_tidal(td, "Set", [{"artist": "A", "title": "S"}])
    assert not outcome.ok and "RuntimeError" in outcome.detail


def test_the_snapshot_is_skipped_without_an_api_url(monkeypatch) -> None:
    monkeypatch.setattr(ts, "api_base_url", lambda: "")
    td = MagicMock()
    assert ts.push_tidal_playlists_to_api(td) is None
    td.owned_playlists.assert_not_called()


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

    assert ts.push_tidal_playlists_to_api(td) == (1, 0)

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
