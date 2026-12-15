import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from music_history_cog import update_deejay_set_collection as collection
from music_history_cog.update_deejay_set_collection import (
    _create_collection_snapshot,
    _extract_date_and_title,
    _write_json_snapshot,
)

SHEET = "application/vnd.google-apps.spreadsheet"

# -- _extract_date_and_title ---------------------------------------------------


def test_extract_date_and_title_parses_standard_filename():
    date, title = _extract_date_and_title("2024-03-15_MADjam_WCS.csv")
    assert date == "2024-03-15"
    assert title == "MADjam_WCS.csv"


def test_extract_date_and_title_strips_leading_separators():
    date, title = _extract_date_and_title("2024-03-15 - My Set")
    assert date == "2024-03-15"
    assert title == "My Set"


def test_extract_date_and_title_returns_empty_date_when_no_match():
    date, title = _extract_date_and_title("No Date Here")
    assert date == ""
    assert title == "No Date Here"


def test_extract_date_and_title_handles_date_only():
    date, title = _extract_date_and_title("2024-01-01")
    assert date == "2024-01-01"
    assert title == ""


# -- _create_collection_snapshot ----------------------------------------------


def test_create_collection_snapshot_returns_dict_with_key():
    result = _create_collection_snapshot("folders")
    assert result == {"folders": []}


def test_create_collection_snapshot_uses_given_key():
    result = _create_collection_snapshot("items")
    assert "items" in result
    assert result["items"] == []


# -- _write_json_snapshot ------------------------------------------------------


def test_write_json_snapshot_writes_valid_json(tmp_path):
    data = {"folders": [{"name": "2024", "items": []}]}
    out = tmp_path / "output.json"
    _write_json_snapshot(data, str(out))
    assert out.exists()
    loaded = json.loads(out.read_text(encoding="utf-8"))
    assert loaded == data


def test_write_json_snapshot_creates_parent_dirs(tmp_path):
    data = {"folders": []}
    out = tmp_path / "nested" / "deep" / "snapshot.json"
    _write_json_snapshot(data, str(out))
    assert out.exists()


def test_write_json_snapshot_writes_formatted_json(tmp_path):
    data = {"folders": [{"name": "2024"}]}
    out = tmp_path / "snap.json"
    _write_json_snapshot(data, str(out))
    content = out.read_text(encoding="utf-8")
    assert "\n" in content  # formatted, not single-line


# -- generate_dj_set_collection ------------------------------------------------


def _file(file_id: str, name: str, mime_type: str = SHEET) -> SimpleNamespace:
    return SimpleNamespace(id=file_id, name=name, mime_type=mime_type)


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """A GoogleAPI whose DJ_SETS folder holds a year, a summary and an archive."""
    from mini_app_polis.google import GoogleAPI

    g = MagicMock()
    g.drive.find_or_create_spreadsheet.return_value = "collection-sheet"
    g.drive.get_all_subfolders.return_value = [
        SimpleNamespace(id="f-2024", name="2024"),
        SimpleNamespace(id="f-summary", name="Summary"),
        SimpleNamespace(id="f-archive", name="Archive"),
    ]
    g.drive.get_files_in_folder.side_effect = lambda folder_id, **_: {
        "f-2024": [
            _file("s-1", "2024-03-15 MADjam"),
            _file("s-2", "2024-05-01_Swingtime"),
            _file("csv", "2024-05-01_Swingtime.csv", "text/csv"),
        ],
        "f-summary": [_file("sum-2024", "2024 Summary")],
    }[folder_id]
    monkeypatch.setattr(GoogleAPI, "from_env", classmethod(lambda _cls, **_: g))
    return g


def test_generate_writes_a_tab_per_year_and_the_summary(
    google: MagicMock, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "collection.json"
    monkeypatch.setattr(collection.config, "DEEJAY_SET_COLLECTION_JSON_PATH", str(out))
    finding = MagicMock()
    monkeypatch.setattr(collection, "post_run_finding", finding)

    collection.generate_dj_set_collection()

    tabs = {c.args[1]: c.args[2] for c in google.sheets.insert_rows.call_args_list}
    assert tabs["2024"][0] == ["Date", "Name", "Link"]
    assert [row[0] for row in tabs["2024"][1:]] == ["'2024-05-01", "'2024-03-15"]
    assert tabs[collection.config.SUMMARY_TAB_NAME][0] == ["Link"]
    assert "Archive" not in tabs

    snapshot = json.loads(out.read_text(encoding="utf-8"))
    folders = {f["name"]: f for f in snapshot["folders"]}
    assert set(folders) == {"2024", "Summary"}
    assert [i["title"] for i in folders["2024"]["items"]] == [
        "Swingtime",
        "MADjam",
    ]

    google.sheets.formatter.reorder_sheets.assert_called_once()
    assert finding.call_args.kwargs["total_sets"] == 2
    assert finding.call_args.kwargs["json_snapshot_written"] is True
    assert finding.call_args.kwargs["production_only"] is False


def test_generate_carries_on_when_the_snapshot_cannot_be_written(
    google: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(_data: dict, _path: str) -> None:
        raise OSError("read-only")

    monkeypatch.setattr(collection, "_write_json_snapshot", refuse)
    finding = MagicMock()
    monkeypatch.setattr(collection, "post_run_finding", finding)

    collection.generate_dj_set_collection()

    assert finding.call_args.kwargs["json_snapshot_written"] is False
    google.sheets.delete_sheet_by_name.assert_any_call(
        "collection-sheet", collection.config.TEMP_TAB_NAME
    )
