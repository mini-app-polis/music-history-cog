"""run_lists: each list read once a run, and kept as the run changes it."""

from __future__ import annotations

import datetime as dt
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from mini_app_polis.api.contract import SetListItem

from music_history_cog import config, run_lists
from music_history_cog.run_lists import RunLists

FOLDER = "application/vnd.google-apps.folder"
SHEET = "application/vnd.google-apps.spreadsheet"


def _file(id_, name, mime):
    return SimpleNamespace(id=id_, name=name, mime_type=mime)


@pytest.fixture
def drive(monkeypatch):
    """Two year folders, and a sheet of the owner's that is not a set."""
    folders = {
        "root": [
            _file("y26", "2026", FOLDER),
            _file("y25", "2025", FOLDER),
            _file("other", "Summaries", FOLDER),
        ],
        "y26": [
            _file("a", "2026-10-04 Tonight", SHEET),
            _file("b", "2026-09-01 Older", SHEET),
            _file("c", "2026-10-05 raw.csv", "text/csv"),
            _file("d", "Notes", SHEET),
        ],
        "y25": [_file("e", "2025-01-04 Boston", SHEET)],
    }
    read: list[str] = []

    def list_files(folder_id, **_kwargs):
        read.append(folder_id)
        return folders[folder_id]

    monkeypatch.setattr(config, "DJ_SETS_FOLDER_ID", "root")
    g = SimpleNamespace(drive=SimpleNamespace(list_files=list_files))
    return SimpleNamespace(g=g, read=read, folders=folders)


def _set(name: str) -> SetListItem:
    date = dt.date.fromisoformat(name[:10])
    return SetListItem(
        id=uuid.uuid4(), set_date=date, year=date.year, venue="V", source_file=name
    )


def test_only_the_years_asked_for_are_read_each_once(drive) -> None:
    lists = RunLists(drive.g)

    recent = lists.set_sheets(dt.date(2026, 9, 15))
    assert [s.name for s in recent] == ["2026-10-04 Tonight"]
    assert drive.read == ["root", "y26"]

    every = lists.set_sheets(dt.date(1990, 1, 1))
    assert [s.sheet_id for s in every] == ["a", "b", "e"]  # newest first
    assert lists.set_sheets(dt.date(2026, 1, 1)) == every[:2]
    assert drive.read == ["root", "y26", "y25"]


def test_a_drive_list_that_failed_is_tried_again(drive) -> None:
    lists = RunLists(drive.g)
    broken = drive.folders.pop("y26")
    with pytest.raises(KeyError):
        lists.set_sheets(dt.date(2026, 1, 1))
    drive.folders["y26"] = broken
    assert len(lists.set_sheets(dt.date(2026, 1, 1))) == 2


def test_the_apis_sets_are_read_once_page_by_page(monkeypatch) -> None:
    first = [_set("2026-10-04 Tonight")] * run_lists.SETS_PAGE
    client = MagicMock()
    client.list_sets.side_effect = [first, [_set("2025-01-04 Boston")]]
    monkeypatch.setattr(run_lists, "api_client", lambda: client)
    lists = RunLists(SimpleNamespace())

    assert set(lists.api_sets()) == {"2026-10-04 Tonight", "2025-01-04 Boston"}
    assert [c.kwargs for c in client.list_sets.call_args_list] == [
        {"limit": 200, "offset": 0},
        {"limit": 200, "offset": 200},
    ]

    new = _set("2026-12-12 New")
    lists.record_set(new)
    assert lists.api_sets()["2026-12-12 New"] is new
    assert client.list_sets.call_count == 2


def test_a_set_recorded_before_the_list_is_read_waits_for_it(monkeypatch) -> None:
    """The API already has it, so the read will bring it."""
    client = MagicMock()
    client.list_sets.return_value = []
    monkeypatch.setattr(run_lists, "api_client", lambda: client)
    lists = RunLists(SimpleNamespace())
    lists.record_set(_set("2026-12-12 New"))
    assert lists.api_sets() == {}
    client.list_sets.assert_called_once()


def test_each_services_playlists_are_shared_by_every_step() -> None:
    lists = RunLists(SimpleNamespace())
    sp, td = MagicMock(), MagicMock()
    sp.list_playlists.return_value, td.owned_playlists.return_value = [], []

    for _ in range(3):
        lists.spotify(sp).all()
        lists.tidal(td).all()

    sp.list_playlists.assert_called_once()
    td.owned_playlists.assert_called_once()
