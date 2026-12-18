"""seed_tidal_radio: the radio is filled from the newest set playlists."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from music_history_cog import seed_tidal_radio as mod


def test_set_playlists_are_the_dated_ones_newest_first() -> None:
    found = mod.set_playlists(
        [
            ("r", "Radio"),
            ("a", "2026-12-04 Swingle Bell Rock"),
            ("b", "2026-12-06 Swingle Bell Rock"),
            ("c", "Favorites 2026"),
        ]
    )
    assert found == [
        ("b", "2026-12-06 Swingle Bell Rock"),
        ("a", "2026-12-04 Swingle Bell Rock"),
    ]


def test_the_newest_sets_are_laid_out_oldest_first_and_cut_to_the_limit() -> None:
    tracks = {"new": ["n1", "n2"], "mid": ["m1", "m2", "m3"], "old": ["o1"]}
    seed = mod.plan_seed(
        [("new", "2026-12-06 A"), ("mid", "2026-12-05 A"), ("old", "2026-12-04 A")],
        tracks.__getitem__,
        limit=4,
    )
    assert seed.sets == ["2026-12-05 A", "2026-12-06 A"]
    assert seed.track_ids == ["m2", "m3", "n1", "n2"]


def test_empty_playlists_are_skipped_and_nothing_beyond_the_limit_is_read() -> None:
    read: list[str] = []

    def tracks_of(pid: str) -> list[str]:
        read.append(pid)
        return {"new": [], "mid": ["m1", "m2"], "old": ["o1"]}[pid]

    seed = mod.plan_seed(
        [("new", "2026-12-06 A"), ("mid", "2026-12-05 A"), ("old", "2026-12-04 A")],
        tracks_of,
        limit=2,
    )
    assert seed.sets == ["2026-12-05 A"]
    assert seed.track_ids == ["m1", "m2"]
    assert read == ["new", "mid"]


def _client(radio_items: int = 0) -> MagicMock:
    td = MagicMock()
    td.owned_playlists.return_value = [
        SimpleNamespace(id="radio", name="Radio"),
        SimpleNamespace(id="s1", name="2026-12-06 A"),
    ]

    def items(pid: str) -> list[SimpleNamespace]:
        if pid == "radio":
            return [SimpleNamespace(track_id=f"r{i}") for i in range(radio_items)]
        return [SimpleNamespace(track_id="t1"), SimpleNamespace(track_id="t2")]

    td.playlist_items.side_effect = items
    return td


def test_a_dry_run_changes_nothing(monkeypatch) -> None:
    td = _client()
    monkeypatch.setattr(mod, "radio_playlist_id", lambda: "radio")
    monkeypatch.setattr(mod, "get_tidal_client", lambda: td)
    assert mod.main([]) == 0
    td.clear_playlist.assert_not_called()
    td.add_tracks.assert_not_called()


def test_apply_replaces_the_radio_with_the_seed(monkeypatch) -> None:
    td = _client(radio_items=3)
    monkeypatch.setattr(mod, "radio_playlist_id", lambda: "radio")
    monkeypatch.setattr(mod, "get_tidal_client", lambda: td)
    assert mod.main(["--apply"]) == 0
    td.clear_playlist.assert_called_once_with("radio")
    td.add_tracks.assert_called_once_with("radio", ["t1", "t2"])


def test_no_radio_playlist_id_is_an_error(monkeypatch) -> None:
    monkeypatch.setattr(mod, "radio_playlist_id", lambda: None)
    assert mod.main(["--apply"]) == 1
