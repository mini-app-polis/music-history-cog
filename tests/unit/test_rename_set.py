"""scripts/rename_set.py: every part found first, then renamed."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from music_history_cog.repair import FOLDER_MIME, SHEET_MIME

PATH = Path(__file__).resolve().parents[2] / "scripts" / "rename_set.py"
spec = importlib.util.spec_from_file_location("rename_set", PATH)
assert spec is not None and spec.loader is not None
rename_set = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rename_set)

OLD, NEW = "2026-01-01 Countdown", "2025-12-31 Countdown"


def _file(id_: str, name: str, mime: str) -> SimpleNamespace:
    return SimpleNamespace(id=id_, name=name, mime_type=mime)


@pytest.fixture
def world() -> SimpleNamespace:
    """The set under its old name in Drive, on Spotify and on TIDAL."""
    folders = {
        "y25": [],
        "y26": [_file("s1", OLD, SHEET_MIME), _file("s2", "2026-01-03 X", SHEET_MIME)],
    }
    years = [_file("y25", "2025", FOLDER_MIME), _file("y26", "2026", FOLDER_MIME)]
    g, sp, td = MagicMock(), MagicMock(), MagicMock()
    g.drive.list_files.side_effect = lambda folder, include_folders: (
        years if include_folders else folders[folder]
    )
    spotify, tidal = {OLD: {"id": "sp1"}}, {OLD: SimpleNamespace(id="td1")}
    sp.find_playlist_by_name.side_effect = spotify.get
    td.find_playlist_by_name.side_effect = tidal.get
    return SimpleNamespace(
        g=g, sp=sp, td=td, folders=folders, spotify=spotify, tidal=tidal
    )


def _plan(world: SimpleNamespace) -> list:
    return rename_set.plan(world.g, world.sp, world.td, OLD, NEW)


def test_planning_changes_nothing_and_applying_renames_each_part(world) -> None:
    steps = _plan(world)
    assert [what for what, _ in steps] == [
        "sheet: move to 2025",
        "sheet: rename",
        "Spotify: rename",
        "TIDAL: rename",
    ]
    world.g.drive.move_file.assert_not_called()
    world.td._api.assert_not_called()

    for _, do in steps:
        do()
    world.g.drive.move_file.assert_called_once_with("s1", new_parent_id="y25")
    world.g.drive.rename_file.assert_called_once_with("s1", NEW)
    world.sp.client.playlist_change_details.assert_called_once_with("sp1", name=NEW)
    method, path = world.td._api.call_args.args
    assert (method, path) == ("PATCH", "/playlists/td1")
    assert world.td._api.call_args.kwargs["body"]["data"] == {
        "id": "td1",
        "type": "playlists",
        "attributes": {"name": NEW},
    }


def test_a_second_run_does_only_what_is_left(world) -> None:
    world.folders["y26"].pop(0)
    world.folders["y25"].append(_file("s1", NEW, SHEET_MIME))
    world.spotify[NEW] = world.spotify.pop(OLD)
    assert [what for what, _ in _plan(world)] == ["TIDAL: rename"]


def test_a_sheet_moved_but_not_renamed_is_still_renamed(world) -> None:
    world.folders["y25"].append(world.folders["y26"].pop(0))
    assert "sheet: rename" in [what for what, _ in _plan(world)]


@pytest.mark.parametrize("service", ["spotify", "tidal"])
def test_a_missing_part_or_a_taken_name_stops_it(world, service) -> None:
    lists = getattr(world, service)
    lists[NEW] = lists[OLD]
    with pytest.raises(rename_set.CannotRename, match="both names"):
        _plan(world)
    lists.clear()
    with pytest.raises(rename_set.CannotRename, match="neither"):
        _plan(world)
