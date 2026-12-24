"""``process-new-files`` through the Lambda handler, end to end.

Each test drops files into a fake Drive, sends the SQS event the API would
enqueue, and asserts on what a person would check afterwards: where the
files are, what the API received, what the run report said, and whether
the message was handed back to the queue.
"""

from __future__ import annotations

import pytest
from harness import (
    API_KEY,
    SOURCE_FOLDER,
    FakeApi,
    FakeCalendar,
    FakeGoogle,
    FakeSpotify,
    FakeSwingStation,
    FakeTidal,
    LambdaContext,
    install_api,
    run_body,
    sqs_event,
    sqs_record,
)
from mini_app_polis.tidal import TidalTokenExpired, TidalTrack

MODE = "process-new-files"

# What VirtualDJ's history export looks like when Excel has touched it: a
# BOM, a separator hint, a blank line, and a run of spaces in a cell.
SET_CSV = (
    "﻿sep=,\n"
    "Label,Title,Remix,Artist,Comment,Genre,Length,BPM,Year\n"
    "\n"
    "Atlantic,Leave The Door Open,,Bruno Mars,opener,R&B,4:02,74,2021\n"
    "Columbia,Adorn,Radio  Edit,Miguel,,R&B,3:13,88,2012\n"
    ",No Artist Row,,,,,,,\n"
)

SET_NAME = "2025-10-04 MADjam"


def _event(message_id: str = "msg-1", *, receive_count: int = 1) -> dict:
    return sqs_event(
        sqs_record(run_body(MODE), message_id, receive_count=receive_count)
    )


def _deadlines(monkeypatch: pytest.MonkeyPatch, *, headroom: float) -> None:
    """The alarm (RunOutOfTime) at the context's remaining time, and the
    shared library's run deadline ``headroom`` seconds before it — the
    production order, compressed. The fake Drive and Sheets refuse calls
    past the shared deadline, as the facade does."""
    from music_history_cog import worker

    monkeypatch.setattr(worker, "DEADLINE_MARGIN_SECONDS", 0)
    monkeypatch.setattr(worker, "REQUEST_HEADROOM_SECONDS", headroom)


# ── the path that matters ────────────────────────────────────────────────


def test_a_new_set_is_uploaded_archived_ingested_and_reported(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    drive = google.drive
    drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)

    result = handler(_event())

    assert result == {"batchItemFailures": []}

    # Drive: one sheet in the year folder, the CSV in its Archive, the
    # drop zone empty.
    year = drive.path("2025")
    assert year is not None
    sheets = drive.sheets_in(year)
    assert [s.name for s in sheets] == [f"{SET_NAME}.csv"]
    assert drive.names_in(drive.path("2025", "Archive")) == [f"{SET_NAME}.csv"]
    assert drive.names_in(SOURCE_FOLDER) == []
    assert google.sheets.formatted == [sheets[0].id]

    # The CSV was normalised before upload: no BOM/sep line, no blank row.
    header, *rows = google.sheets.values[sheets[0].id]
    assert header[:2] == ["Label", "Title"]
    assert len(rows) == 3

    # The API received the set, built from the sheet, with this cog's key.
    [ingest] = api.bodies("/v1/ingest")
    assert ingest["set_date"] == "2025-10-04"
    assert ingest["venue"] == "MADjam"
    assert ingest["source_file"] == SET_NAME
    assert [t["title"] for t in ingest["tracks"]] == ["Leave The Door Open", "Adorn"]
    first = ingest["tracks"][0]
    assert first["length_secs"] == 242
    assert first["bpm"] == 74.0
    assert first["release_year"] == 2021
    assert first["play_order"] == 1
    # Whitespace runs inside a cell are collapsed by the normaliser.
    assert ingest["tracks"][1]["remix"] == "Radio Edit"
    assert set(api.auth) == {f"Bearer {API_KEY}"}

    # One report, SUCCESS, naming the set and carrying the message id.
    [report] = api.reports()
    assert api.severities() == ["SUCCESS"]
    assert "process-new-csv-files" in report["title"]
    assert f"{SET_NAME}.csv" in report["description"]
    assert "run msg-1" in report["footer"]["text"]


def test_an_idle_sweep_sends_nothing(google: FakeGoogle, api: FakeApi, handler) -> None:
    """A trigger that finds an empty drop zone is an idle tick: no POSTs at all."""
    result = handler(_event())

    assert result == {"batchItemFailures": []}
    assert api.calls == {}
    assert google.drive.calls.count("upload_csv_as_google_sheet") == 0


# ── TEST-015: redelivery ─────────────────────────────────────────────────


def test_the_same_message_delivered_twice_imports_the_set_once(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    """SQS is at-least-once. The second delivery finds the CSV archived."""
    google.drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)

    first = handler(_event("msg-1"))
    second = handler(_event("msg-1", receive_count=2))

    assert first == second == {"batchItemFailures": []}
    assert len(google.drive.sheets_in(google.drive.path("2025"))) == 1
    assert len(api.bodies("/v1/ingest")) == 1
    # The redelivery is an idle sweep, so it reports nothing.
    assert api.severities() == ["SUCCESS"]


# ── TEST-015: a bad record in a batch ────────────────────────────────────


def test_a_bad_record_is_returned_and_the_rest_of_the_batch_completes(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    google.drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)
    event = sqs_event(
        sqs_record(run_body(MODE), "good-1"),
        sqs_record(
            '{"type": "deejay.run", "version": 1, "payload": {"mode": "guess"}}',
            "bad-1",
        ),
        sqs_record("not json at all", "bad-2"),
        sqs_record(run_body("ingest-live-history"), "good-2"),
    )

    result = handler(event)

    assert result == {
        "batchItemFailures": [{"itemIdentifier": "bad-1"}, {"itemIdentifier": "bad-2"}]
    }
    # The good process-new-files record did its work regardless.
    assert len(api.bodies("/v1/ingest")) == 1
    # One ERROR per unprocessable message (first receive), plus the
    # good run's SUCCESS. The idle live-history sweep reports nothing.
    assert sorted(api.severities()) == ["ERROR", "ERROR", "SUCCESS"]


def test_an_unprocessable_message_is_reported_only_on_its_first_receive(
    google: FakeGoogle,  # noqa: ARG001
    api: FakeApi,
    handler,
) -> None:
    bad = (
        '{"type": "deejay.run", "version": 2, "payload": {"mode": "process-new-files"}}'
    )

    for attempt in (1, 2, 3):
        result = handler(sqs_event(sqs_record(bad, "bad-1", receive_count=attempt)))
        assert result == {"batchItemFailures": [{"itemIdentifier": "bad-1"}]}

    assert api.severities() == ["ERROR"]


def test_a_run_that_cannot_list_the_drop_zone_is_redelivered_and_reported(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    google.drive.fail("list_files", RuntimeError("503 backendError"), times=None)

    result = handler(_event("msg-9"))

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-9"}]}
    [report] = api.reports()
    assert api.severities() == ["ERROR"]
    assert "process-new-csv-files" in report["title"]
    assert "503 backendError" in report["description"]


# ── what each file outcome leaves behind ─────────────────────────────────


def test_a_set_already_in_its_year_folder_is_flagged_not_reimported(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    drive = google.drive
    year = drive.ensure_folder(drive.path() or "", "2025")
    drive.add_file(
        year, SET_NAME, "", mime_type="application/vnd.google-apps.spreadsheet"
    )
    drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)

    result = handler(_event())

    assert result == {"batchItemFailures": []}
    assert drive.names_in(SOURCE_FOLDER) == [f"possible_duplicate_{SET_NAME}.csv"]
    assert api.bodies("/v1/ingest") == []
    # Saw input, imported nothing: reported, so it is not silent.
    assert api.severities() == ["SUCCESS"]
    assert "duplicate_csv" in api.reports()[0]["description"]


def test_a_failed_upload_renames_the_csv_and_warns(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    drive = google.drive
    drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)
    drive.fail("upload_csv_as_google_sheet", RuntimeError("403 storageQuotaExceeded"))

    result = handler(_event())

    # A per-file failure is contained: the run completes and is not retried.
    assert result == {"batchItemFailures": []}
    assert drive.names_in(SOURCE_FOLDER) == [f"FAILED_{SET_NAME}.csv"]
    assert api.bodies("/v1/ingest") == []
    assert api.severities() == ["WARN"]
    assert "sets_failed" in api.reports()[0]["description"]


def test_a_failed_csv_is_retried_by_the_next_run(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    """FAILED_ is not a parking state: the next run strips it and tries again.

    Documents current behaviour. A CSV that fails for a reason that will
    not go away (a malformed file) fails, and warns, on every trigger.
    """
    drive = google.drive
    drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)
    drive.fail("upload_csv_as_google_sheet", RuntimeError("500"), times=1)

    handler(_event("msg-1"))
    handler(_event("msg-2"))

    assert drive.names_in(SOURCE_FOLDER) == []
    assert len(api.bodies("/v1/ingest")) == 1
    assert api.severities() == ["WARN", "SUCCESS"]


def test_an_api_rejection_rolls_the_set_back_for_the_next_run(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    """Ingest before archive: a set the API refused stays in the drop zone.

    The sheet uploaded for it is removed and the CSV renamed FAILED_, so
    the next run — which strips the prefix — imports it from scratch.
    """
    drive = google.drive
    drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)
    api.fail("/v1/ingest", 503)

    first = handler(_event("msg-1"))

    assert first == {"batchItemFailures": []}
    assert drive.names_in(SOURCE_FOLDER) == [f"FAILED_{SET_NAME}.csv"]
    assert drive.sheets_in(drive.path("2025")) == []
    assert drive.path("2025", "Archive") is None
    assert api.severities() == ["WARN"]
    description = api.reports()[0]["description"]
    assert "ingest_failed\n  1" in description
    assert "sets_failed\n  1" in description

    handler(_event("msg-2"))

    assert len(api.bodies("/v1/ingest")) == 2  # refused, then accepted
    assert drive.names_in(SOURCE_FOLDER) == []
    assert len(drive.sheets_in(drive.path("2025"))) == 1
    assert drive.names_in(drive.path("2025", "Archive")) == [f"{SET_NAME}.csv"]
    assert api.severities() == ["WARN", "SUCCESS"]


def test_a_rollback_that_cannot_delete_the_sheet_says_so(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    drive = google.drive
    drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)
    api.fail("/v1/ingest", 503)
    drive.fail("delete_file", RuntimeError("403 insufficientPermissions"))

    handler(_event())

    assert drive.names_in(SOURCE_FOLDER) == [f"FAILED_{SET_NAME}.csv"]
    assert len(drive.sheets_in(drive.path("2025"))) == 1
    assert api.severities() == ["WARN"]
    assert "rollback_failed" in api.reports()[0]["description"]


def test_a_run_stopped_mid_ingest_leaves_the_csv_for_the_redelivery(
    google: FakeGoogle, api: FakeApi, handler, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both deadlines pass during the POST, so the rollback runs past the
    # shared one — and must not be refused by it.
    _deadlines(monkeypatch, headroom=0.1)
    drive = google.drive
    drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)
    api.slow("/v1/ingest", 1.0)

    result = handler(_event("msg-late"), LambdaContext(remaining_ms=400))

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-late"}]}
    assert drive.names_in(SOURCE_FOLDER) == [f"{SET_NAME}.csv"]
    assert drive.sheets_in(drive.path("2025")) == []
    assert api.severities() == ["WARN"]  # a deadline stop is planned, not a crash

    # The redelivery, with time to spare, imports it.
    api.slow("/v1/ingest", 0)
    handler(_event("msg-late", receive_count=2))
    assert drive.names_in(drive.path("2025", "Archive")) == [f"{SET_NAME}.csv"]


def test_an_archive_failure_still_ingests_and_the_next_run_does_not_double_ingest(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    drive = google.drive
    drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)
    drive.fail("move_file", RuntimeError("500 backendError"))

    handler(_event("msg-1"))
    handler(_event("msg-2"))

    assert len(api.bodies("/v1/ingest")) == 1
    assert len(drive.sheets_in(drive.path("2025"))) == 1
    # Left in the drop zone, then flagged by the second run.
    assert drive.names_in(SOURCE_FOLDER) == [f"possible_duplicate_{SET_NAME}.csv"]
    assert api.severities()[0] == "WARN"
    assert "archive_move_failed" in api.reports()[0]["description"]


@pytest.mark.parametrize(
    ("name", "problem"),
    [
        ("2025-10-04_untitled.csv", "it has no venue after its date"),
        ("2025-13-40 MADjam.csv", "it does not start with a real date"),
        ("untitled.csv", "it does not start with a real date"),
    ],
)
def test_a_file_whose_name_is_not_a_sets_is_refused_and_reported_once(
    google: FakeGoogle, api: FakeApi, handler, name: str, problem: str
) -> None:
    drive = google.drive
    drive.add_file(SOURCE_FOLDER, name, SET_CSV)
    drive.fail("download_file", AssertionError("downloaded"), times=None)

    handler(_event("msg-1"))

    # Still in the drop zone; no sheet, no archive, nothing ingested.
    assert drive.names_in(SOURCE_FOLDER) == [f"RENAME_{name}"]
    assert drive.path("2025") is None
    assert api.bodies("/v1/ingest") == []
    assert api.severities() == ["WARN"]
    description = api.reports()[0]["description"]
    assert "set_name_refused" in description
    assert name in description
    assert problem in description
    assert "1 to look at" in description
    assert "processed" not in description

    handler(_event("msg-2"))

    assert drive.names_in(SOURCE_FOLDER) == [f"RENAME_{name}"]
    assert len(api.reports()) == 1


@pytest.mark.parametrize("new_name", [f"{SET_NAME}.csv", f"RENAME_{SET_NAME}.csv"])
def test_a_refused_file_imports_on_the_first_sweep_after_it_is_renamed(
    google: FakeGoogle, api: FakeApi, handler, new_name: str
) -> None:
    """With or without the prefix the sweep put on it."""
    drive = google.drive
    file_id = drive.add_file(SOURCE_FOLDER, "2025-10-04_MADjam.csv", SET_CSV)
    handler(_event("msg-1"))
    assert api.bodies("/v1/ingest") == []

    drive.rename_file(file_id, new_name)
    handler(_event("msg-2"))

    [ingest] = api.bodies("/v1/ingest")
    assert (ingest["source_file"], ingest["venue"]) == (SET_NAME, "MADjam")
    assert drive.names_in(SOURCE_FOLDER) == []
    assert drive.names_in(drive.path("2025", "Archive")) == [f"{SET_NAME}.csv"]
    assert api.severities() == ["WARN", "SUCCESS"]


def test_a_refused_file_does_not_stop_the_sets_beside_it(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    google.drive.add_file(SOURCE_FOLDER, "2025-10-03_untitled.csv", SET_CSV)
    google.drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)

    handler(_event())

    assert [b["source_file"] for b in api.bodies("/v1/ingest")] == [SET_NAME]
    description = api.reports()[0]["description"]
    assert "1 processed, 1 to look at" in description


def test_non_csv_and_unrecognised_files(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    drive = google.drive
    drive.add_file(
        SOURCE_FOLDER, "2025-10-04 MADjam.m4a", "audio", mime_type="audio/mp4"
    )
    drive.add_file(SOURCE_FOLDER, "notes.txt", "hello", mime_type="text/plain")

    result = handler(_event())

    assert result == {"batchItemFailures": []}
    assert drive.names_in(drive.path("2025")) == ["2025-10-04 MADjam.m4a"]
    assert drive.names_in(SOURCE_FOLDER) == ["notes.txt"]
    assert api.bodies("/v1/ingest") == []
    assert api.severities() == ["SUCCESS"]


def test_a_venue_with_a_slash_in_its_name_imports(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    """The Drive name never becomes a path, so "/" and ".." are just text."""
    drive = google.drive
    drive.add_file(SOURCE_FOLDER, "2025-10-04 AC/DC Night.csv", SET_CSV)
    drive.add_file(SOURCE_FOLDER, "2025-10-05 ../../Escape.csv", SET_CSV)

    handler(_event())

    assert {b["venue"] for b in api.bodies("/v1/ingest")} == {
        "AC/DC Night",
        "../../Escape",
    }
    assert sorted(s.name for s in drive.sheets_in(drive.path("2025"))) == [
        "2025-10-04 AC/DC Night.csv",
        "2025-10-05 ../../Escape.csv",
    ]
    assert drive.names_in(SOURCE_FOLDER) == []
    assert api.severities() == ["SUCCESS"]


def test_several_sets_in_one_sweep_are_each_imported(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    drive = google.drive
    drive.add_file(SOURCE_FOLDER, "2024-12-31 NYE Swing.csv", SET_CSV)
    drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)

    handler(_event())

    assert {b["venue"] for b in api.bodies("/v1/ingest")} == {"NYE Swing", "MADjam"}
    assert len(drive.sheets_in(drive.path("2024"))) == 1
    assert len(drive.sheets_in(drive.path("2025"))) == 1
    assert api.severities() == ["SUCCESS"]


def test_an_import_invalidates_that_years_summary_sheet(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    drive = google.drive
    summary = drive.ensure_folder(drive.path() or "", "Summary")
    drive.add_file(
        summary, "2025 Summary", mime_type="application/vnd.google-apps.spreadsheet"
    )
    drive.add_file(
        summary, "2024 Summary", mime_type="application/vnd.google-apps.spreadsheet"
    )
    drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)

    handler(_event())

    assert drive.names_in(summary) == ["2024 Summary"]
    assert api.severities() == ["SUCCESS"]


def test_status_prefixes_are_stripped_unless_the_name_is_taken(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    """Copy of / possible_duplicate_ / FAILED_ are cleared before the sweep."""
    drive = google.drive
    drive.add_file(SOURCE_FOLDER, f"Copy of {SET_NAME}.csv", SET_CSV)
    drive.add_file(
        SOURCE_FOLDER, "possible_duplicate_2024-12-31 NYE Swing.csv", SET_CSV
    )
    # Both a prefixed and an unprefixed copy: the prefixed one is left alone.
    drive.add_file(SOURCE_FOLDER, "FAILED_notes.txt", "x", mime_type="text/plain")
    drive.add_file(SOURCE_FOLDER, "notes.txt", "x", mime_type="text/plain")

    handler(_event())

    assert {b["venue"] for b in api.bodies("/v1/ingest")} == {"MADjam", "NYE Swing"}
    assert drive.names_in(SOURCE_FOLDER) == ["FAILED_notes.txt", "notes.txt"]


# ── Spotify ──────────────────────────────────────────────────────────────


def test_spotify_gets_a_set_playlist_the_radio_tracks_and_a_snapshot(
    google: FakeGoogle, api: FakeApi, spotify: FakeSpotify, handler
) -> None:
    spotify.catalog[("Bruno Mars", "Leave The Door Open")] = "spotify:track:1"
    google.drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)

    result = handler(_event())

    assert result == {"batchItemFailures": []}
    set_playlist = spotify.named(SET_NAME)
    assert set_playlist is not None and set_playlist["uris"] == ["spotify:track:1"]
    assert spotify.playlists["pl-radio"]["uris"] == ["spotify:track:1"]
    assert spotify.trimmed == ["pl-radio"]
    [snapshot] = api.bodies("/v1/spotify/playlists")
    assert {p["name"] for p in snapshot["playlists"]} == {"WCS Radio", SET_NAME}
    assert api.severities() == ["SUCCESS"]
    # Ingest, counters and Spotify share one read of the new sheet.
    assert len(google.sheets.reads) == 1


def test_a_rejected_playlist_snapshot_warns_without_failing_the_run(
    google: FakeGoogle,
    api: FakeApi,
    spotify: FakeSpotify,
    handler,  # noqa: ARG001
) -> None:
    google.drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)
    api.fail("/v1/spotify/playlists", 500)

    result = handler(_event())

    assert result == {"batchItemFailures": []}
    assert len(api.bodies("/v1/ingest")) == 1
    assert api.severities() == ["WARN"]
    assert "spotify_failed" in api.reports()[0]["description"]


# ── TIDAL ────────────────────────────────────────────────────────────────


def _tidal_track(
    track_id: str, title: str, seconds: float | None, artist: str = "Bruno Mars"
) -> TidalTrack:
    return TidalTrack(track_id, title, None, seconds, None, (artist,))


def test_tidal_gets_a_set_playlist_the_radio_tracks_and_a_snapshot(
    google: FakeGoogle, api: FakeApi, tidal: FakeTidal, handler
) -> None:
    # The sheet says 4:02: the 5:30 mix is passed over for the closer one.
    # Adorn is there only by someone else.
    tidal.catalog["Bruno Mars Leave The Door Open"] = [
        _tidal_track("ext", "Leave The Door Open (Extended)", 330.0),
        _tidal_track("t1", "Leave The Door Open", 243.0),
    ]
    tidal.catalog["Miguel Adorn"] = [_tidal_track("cover", "Adorn", 193.0)]
    google.drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)

    result = handler(_event())

    assert result == {"batchItemFailures": []}
    set_playlist = tidal.named(SET_NAME)
    assert set_playlist is not None
    assert tidal.playlists[set_playlist.id]["tracks"] == ["t1"]
    assert tidal.playlists["td-radio"]["tracks"] == ["t1"]
    assert tidal.trimmed == [("td-radio", 200)]
    [snapshot] = api.bodies("/v1/tidal/playlists")
    assert {p["name"] for p in snapshot["playlists"]} == {"WCS Radio", SET_NAME}
    assert {p["owner_id"] for p in snapshot["playlists"]} == {"210011912"}
    assert api.severities() == ["SUCCESS"]


def test_a_tidal_failure_leaves_spotify_alone(
    google: FakeGoogle,
    api: FakeApi,
    spotify: FakeSpotify,
    tidal: FakeTidal,
    handler,
) -> None:
    spotify.catalog[("Bruno Mars", "Leave The Door Open")] = "spotify:track:1"
    tidal.catalog["Bruno Mars Leave The Door Open"] = [
        _tidal_track("t1", "Leave The Door Open", 242.0)
    ]
    tidal.fail("create_playlist", RuntimeError("TIDAL is down"))
    google.drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)

    handler(_event())

    set_playlist = spotify.named(SET_NAME)
    assert set_playlist is not None and set_playlist["uris"] == ["spotify:track:1"]
    assert len(api.bodies("/v1/spotify/playlists")) == 1
    assert api.severities() == ["WARN"]
    description = api.reports()[0]["description"]
    assert "tidal_failed" in description
    assert "spotify_failed" not in description


def test_an_expired_tidal_token_is_reported_once_with_the_sign_in_link(
    google: FakeGoogle, api: FakeApi, tidal: FakeTidal, handler
) -> None:
    tidal.catalog["Bruno Mars Leave The Door Open"] = [
        _tidal_track("t1", "Leave The Door Open", 242.0)
    ]
    tidal.fail("owned_playlists", TidalTokenExpired("refused"))
    google.drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)

    handler(_event())

    assert api.bodies("/v1/tidal/playlists") == []
    assert api.severities() == ["WARN"]
    description = api.reports()[0]["description"]
    assert description.count("tidal_token_expired") == 1
    assert "/v1/tidal/authorize" in description


def test_without_tidal_settings_the_run_skips_tidal_quietly(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    google.drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)

    handler(_event())

    assert api.bodies("/v1/tidal/playlists") == []
    assert api.severities() == ["SUCCESS"]


# ── SwingStation ─────────────────────────────────────────────────────────


def test_a_new_set_is_published_to_swingstation_and_recorded(
    google: FakeGoogle,
    api: FakeApi,
    spotify: FakeSpotify,
    swingstation: FakeSwingStation,
    handler,
) -> None:
    spotify.catalog[("Bruno Mars", "Leave The Door Open")] = "spotify:track:1"
    google.drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)

    handler(_event())

    [dry_run] = swingstation.dry_runs
    [upload] = swingstation.uploads
    assert upload == dry_run
    playlist = spotify.named(SET_NAME)
    assert playlist is not None
    assert upload.spotify_url == f"https://open.spotify.com/playlist/{playlist['id']}"
    assert (upload.event_id, upload.date.isoformat()) == ("ev-madjam", "2025-10-04")
    assert upload.start_time.isoformat() == "17:00:00"  # no play times, no calendar
    recorded = api.set_named(SET_NAME)
    assert recorded["swingstation_set_id"] == "ss-1"
    assert recorded["spotify_playlist_id"] == playlist["id"]
    assert "swingstation set" in api.reports()[0]["description"]
    assert api.severities() == ["SUCCESS"]


def test_a_published_set_is_not_published_again(
    google: FakeGoogle,
    api: FakeApi,
    spotify: FakeSpotify,
    swingstation: FakeSwingStation,
    handler,
) -> None:
    google.drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)
    spotify.catalog[("Bruno Mars", "Leave The Door Open")] = "spotify:track:1"
    handler(_event())

    handler(_event("msg-2"))

    assert len(swingstation.uploads) == 1


def test_a_venue_swingstation_lacks_is_skipped_and_named(
    google: FakeGoogle,
    api: FakeApi,
    spotify: FakeSpotify,
    swingstation: FakeSwingStation,
    handler,
) -> None:
    swingstation.events_listed = []
    spotify.catalog[("Bruno Mars", "Leave The Door Open")] = "spotify:track:1"
    google.drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)

    handler(_event())

    assert swingstation.uploads == []
    description = api.reports()[0]["description"]
    assert "swingstation_unmapped_venue" in description
    assert "SWINGSTATION_NEW_EVENTS" in description


def test_a_set_without_play_times_is_placed_by_its_days_dj_booking(
    google: FakeGoogle,
    api: FakeApi,
    spotify: FakeSpotify,
    swingstation: FakeSwingStation,
    handler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import datetime as dt
    from zoneinfo import ZoneInfo

    from mini_app_polis.google.calendar import CalendarEvent, CalendarFacade
    from mini_app_polis.google.places import PlacesFacade

    zone = ZoneInfo("America/Chicago")
    day = dt.date(2025, 10, 4)
    calendar = FakeCalendar(
        [
            CalendarEvent(
                id="teach",
                summary="Teaching",
                start=dt.datetime.combine(day, dt.time(20), zone),
                end=dt.datetime.combine(day, dt.time(20, 30), zone),
                all_day=False,
                location="1 Main St, Minneapolis, MN 55401, USA",
            ),
            CalendarEvent(
                id="dj",
                summary="Deejaying",
                start=dt.datetime.combine(day, dt.time(20, 30), zone),
                end=dt.datetime.combine(day, dt.time(23), zone),
                all_day=False,
                location="1850 Iglehart Ave, St Paul, MN 55104, USA",
            ),
        ]
    )
    monkeypatch.setattr(CalendarFacade, "from_env", classmethod(lambda _cls: calendar))
    monkeypatch.setattr(PlacesFacade, "from_env", classmethod(lambda _cls: None))
    swingstation.events_listed = []
    spotify.catalog[("Bruno Mars", "Leave The Door Open")] = "spotify:track:1"
    google.drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)  # no play times

    handler(_event())

    [upload] = swingstation.uploads
    assert upload.event_id is None
    assert (upload.new_event.name, upload.new_event.city) == ("MADjam", "St Paul")
    assert upload.new_event.type == "local event"
    assert upload.start_time.isoformat() == "20:30:00"
    assert "swingstation_unmapped_venue" not in api.reports()[0]["description"]


def test_a_set_out_of_town_starts_at_the_venues_local_time(
    google: FakeGoogle,
    api: FakeApi,
    spotify: FakeSpotify,
    swingstation: FakeSwingStation,
    handler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import datetime as dt
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo

    from mini_app_polis.google.calendar import CalendarEvent, CalendarFacade
    from mini_app_polis.google.places import PlacesFacade

    day = dt.date(2025, 10, 4)
    central = ZoneInfo("America/Chicago")
    hotel = "Hyatt Regency Dulles"
    calendar = FakeCalendar(
        [
            CalendarEvent(
                id="weekend",
                summary="Staff - MADjam",
                start=day,
                end=day + dt.timedelta(days=3),
                all_day=True,
                location=hotel,
            ),
            CalendarEvent(
                id="dj",
                summary="Deejaying",
                start=dt.datetime.combine(day, dt.time(21), central),
                end=dt.datetime.combine(day, dt.time(23), central),
                all_day=False,
            ),
        ]
    )
    answer = SimpleNamespace(
        city="Herndon", region="VA", country="US", time_zone="America/New_York"
    )
    places = SimpleNamespace(address=lambda _query: answer)
    monkeypatch.setattr(CalendarFacade, "from_env", classmethod(lambda _cls: calendar))
    monkeypatch.setattr(PlacesFacade, "from_env", classmethod(lambda _cls: places))
    spotify.catalog[("Bruno Mars", "Leave The Door Open")] = "spotify:track:1"
    google.drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)  # no play times

    handler(_event())

    [upload] = swingstation.uploads
    assert upload.event_id == "ev-madjam"
    assert upload.start_time.isoformat() == "22:00:00"  # 9 PM Central, in Virginia
    stored = api.set_named(SET_NAME)
    assert stored["start_time"] == "22:00:00"
    assert {k: stored[k] for k in ("location", "city", "region", "country")} == {
        "location": hotel,
        "city": "Herndon",
        "region": "VA",
        "country": "US",
    }
    assert (stored["time_zone"], stored["event_type"]) == (
        "America/New_York",
        "convention",
    )


def test_a_venue_spelled_without_spaces_uses_swingstations_event(
    google: FakeGoogle,
    api: FakeApi,
    spotify: FakeSpotify,
    swingstation: FakeSwingStation,
    handler,
) -> None:
    from mini_app_polis.swingstation import SwingStationEvent

    swingstation.events_listed = [
        SwingStationEvent("ev-madjam", "MAD jam", "convention", "Reston", "US")
    ]
    spotify.catalog[("Bruno Mars", "Leave The Door Open")] = "spotify:track:1"
    google.drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)  # "MADjam"

    handler(_event())

    [upload] = swingstation.uploads
    assert (upload.event_id, upload.new_event) == ("ev-madjam", None)


def test_a_venues_alias_finds_swingstations_event_by_its_full_name(
    google: FakeGoogle,
    api: FakeApi,
    spotify: FakeSpotify,
    swingstation: FakeSwingStation,
    handler,
) -> None:
    from mini_app_polis.swingstation import SwingStationEvent

    api.venue_aliases = [("MADjam", "Mid Atlantic Dance Jam")]
    swingstation.events_listed = [
        SwingStationEvent("ev-full", "Mid Atlantic Dance Jam", "convention", "", "US")
    ]
    spotify.catalog[("Bruno Mars", "Leave The Door Open")] = "spotify:track:1"
    google.drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)  # "MADjam"

    handler(_event())

    [upload] = swingstation.uploads
    assert (upload.event_id, upload.new_event) == ("ev-full", None)


def test_unreadable_aliases_leave_names_as_written(
    google: FakeGoogle,
    api: FakeApi,
    spotify: FakeSpotify,
    swingstation: FakeSwingStation,
    handler,
) -> None:
    api.venue_aliases = [("MADjam", "Mid Atlantic Dance Jam")]
    api.fail("GET /v1/venues/aliases", 503, times=5)
    spotify.catalog[("Bruno Mars", "Leave The Door Open")] = "spotify:track:1"
    google.drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)

    handler(_event())

    [upload] = swingstation.uploads
    assert upload.event_id == "ev-madjam"


def test_swingstation_stats_are_stored_when_due_and_reported(
    google: FakeGoogle,
    api: FakeApi,
    swingstation: FakeSwingStation,  # noqa: ARG001
    handler,
) -> None:
    google.drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)
    handler(_event())
    handler(_event("msg-2"))  # within six hours of the first: not due

    [reading] = api.bodies("/v1/swingstation/stats")
    assert reading["totals"] == {"sets": 1, "plays": 12, "likes": 3, "followers": 4}
    assert reading["sets"] == [{"id": "ss-1", "title": "MADjam", "plays": 12}]
    assert reading["top_songs"][0]["title"] == "Adorn"
    assert "audience" not in reading
    assert "12 swingstation plays" in api.reports()[0]["description"]


def test_without_the_key_swingstation_is_skipped_quietly(
    google: FakeGoogle, api: FakeApi, spotify: FakeSpotify, handler
) -> None:
    spotify.catalog[("Bruno Mars", "Leave The Door Open")] = "spotify:track:1"
    google.drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)

    handler(_event())

    assert api.bodies("/v1/sets/publishing") == []
    assert api.severities() == ["SUCCESS"]


# ── regressions: the deadline and the per-environment API URL ───────────


def test_a_run_that_reaches_the_deadline_is_returned_to_the_queue(
    google: FakeGoogle, api: FakeApi, handler, monkeypatch: pytest.MonkeyPatch
) -> None:
    _deadlines(monkeypatch, headroom=0.1)
    drive = google.drive
    drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)
    drive.slow("download_file", 1.0)

    result = handler(_event("msg-late"), LambdaContext(remaining_ms=400))

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-late"}]}
    assert drive.names_in(SOURCE_FOLDER) == [f"{SET_NAME}.csv"]
    assert api.severities() == ["WARN"]  # a deadline stop is planned, not a crash


def test_a_development_run_ingests_to_the_development_api(
    google: FakeGoogle, api: FakeApi, handler, monkeypatch: pytest.MonkeyPatch
) -> None:
    dev_base = "https://dev.api.deejay.test"
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.delenv("KAIANO_API_BASE_URL")
    monkeypatch.setenv("KAIANO_API_BASE_URL_DEV", dev_base)
    dev = FakeApi(router=api.router)
    install_api(api.router, dev, dev_base)
    google.drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)

    handler(_event())

    assert len(dev.bodies("/v1/ingest")) == 1
    # The set reaches the development API; its run report stays in the logs,
    # since nothing is posted to the channels outside production.
    assert dev.severities() == []


# ── the shared run deadline (mini_app_polis.deadline) ────────────────────
#
# The shared deadline at 0.3 s, the alarm well after it at 5 s: what these
# exercise is the library refusing calls, and the flow not mistaking those
# refusals for ordinary failures.

OTHER_SET = "2025-10-05 Swingtime"


def _shared_deadline_at_0_3s(monkeypatch: pytest.MonkeyPatch) -> LambdaContext:
    _deadlines(monkeypatch, headroom=4.7)
    return LambdaContext(remaining_ms=5_000)


def test_a_deadline_passed_during_the_upload_rolls_the_sheet_back(
    google: FakeGoogle, api: FakeApi, handler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The upload finishes past the deadline and the formatting is refused.
    Left behind, the sheet would make the CSV a duplicate next time."""
    drive = google.drive
    drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)
    drive.slow("upload_csv_as_google_sheet", 0.6)

    result = handler(_event("msg-late"), _shared_deadline_at_0_3s(monkeypatch))

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-late"}]}
    assert drive.names_in(SOURCE_FOLDER) == [f"{SET_NAME}.csv"]
    assert drive.sheets_in(drive.path("2025")) == []
    assert google.sheets.formatted == []
    assert api.bodies("/v1/ingest") == []
    assert api.severities() == ["WARN"]  # a deadline stop is planned, not a crash

    drive.slow("upload_csv_as_google_sheet", 0)
    handler(_event("msg-late", receive_count=2))
    assert drive.names_in(drive.path("2025", "Archive")) == [f"{SET_NAME}.csv"]
    assert len(api.bodies("/v1/ingest")) == 1


def test_a_deadline_swallowed_by_the_track_read_does_not_lose_the_set(
    google: FakeGoogle, api: FakeApi, handler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refused sheet read comes back as "no tracks", so the ingest says
    "skipped". Taken at its word, the set was counted imported and never
    reached the API, and the sheet made the CSV a duplicate next time."""
    drive = google.drive
    drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)
    google.sheets.slow("apply_formatting_to_sheet", 0.6)

    result = handler(_event("msg-late"), _shared_deadline_at_0_3s(monkeypatch))

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-late"}]}
    assert drive.names_in(SOURCE_FOLDER) == [f"{SET_NAME}.csv"]
    assert drive.sheets_in(drive.path("2025")) == []
    assert api.bodies("/v1/ingest") == []
    assert api.severities() == ["WARN"]  # a deadline stop is planned, not a crash

    google.sheets.slow("apply_formatting_to_sheet", 0)
    handler(_event("msg-late", receive_count=2))
    assert drive.names_in(drive.path("2025", "Archive")) == [f"{SET_NAME}.csv"]
    assert len(api.bodies("/v1/ingest")) == 1


def test_a_refused_duplicate_check_stops_rather_than_flagging_the_csv(
    google: FakeGoogle, api: FakeApi, handler, monkeypatch: pytest.MonkeyPatch
) -> None:
    drive = google.drive
    drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)
    drive.slow("ensure_folder", 0.6)

    result = handler(_event("msg-late"), _shared_deadline_at_0_3s(monkeypatch))

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-late"}]}
    assert drive.names_in(SOURCE_FOLDER) == [f"{SET_NAME}.csv"]
    assert drive.calls.count("upload_csv_as_google_sheet") == 0
    assert "rename_file" not in drive.calls  # not flagged possible_duplicate_
    assert api.severities() == ["WARN"]  # a deadline stop is planned, not a crash


def test_the_sweep_stops_between_files_at_the_deadline(
    google: FakeGoogle, api: FakeApi, handler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the deadline, the next file is not started: each of its Drive
    calls would be refused, counted as its failure, and the run reported
    done with the file still in the drop zone and nothing to retry it."""
    drive = google.drive
    drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)
    drive.add_file(SOURCE_FOLDER, f"{OTHER_SET}.csv", SET_CSV)
    api.slow("/v1/ingest", 0.6)  # the first set's POST ends past it

    result = handler(_event("msg-late"), _shared_deadline_at_0_3s(monkeypatch))

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-late"}]}
    [ingest] = api.bodies("/v1/ingest")
    assert ingest["source_file"] == SET_NAME
    assert f"{OTHER_SET}.csv" in drive.names_in(SOURCE_FOLDER)
    assert drive.calls.count("download_file") == 1  # the second never started
    assert api.severities() == ["WARN"]  # a deadline stop is planned, not a crash

    # The redelivery imports the second set. The first, imported but not
    # archived (that move was refused), is flagged as before.
    api.slow("/v1/ingest", 0)
    handler(_event("msg-late", receive_count=2))
    assert [b["source_file"] for b in api.bodies("/v1/ingest")] == [
        SET_NAME,
        OTHER_SET,
    ]
    assert drive.names_in(drive.path("2025", "Archive")) == [f"{OTHER_SET}.csv"]


def test_a_refusal_on_the_last_file_is_not_reported_as_a_finished_sweep(
    google: FakeGoogle, api: FakeApi, handler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-CSV file's move, refused and contained, is the last thing the
    sweep did. It stops there, rather than run the repair pass and report
    a sweep that left the file behind as done."""
    drive = google.drive
    drive.add_file(SOURCE_FOLDER, "2025-10-04 notes.txt", "", mime_type="text/plain")
    drive.slow("ensure_folder", 0.6)

    result = handler(_event("msg-late"), _shared_deadline_at_0_3s(monkeypatch))

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-late"}]}
    assert drive.names_in(SOURCE_FOLDER) == ["2025-10-04 notes.txt"]
    assert api.severities() == ["WARN"]  # a deadline stop is planned, not a crash


def test_a_set_before_the_swingstation_backfill_is_not_published(
    google: FakeGoogle,
    api: FakeApi,
    spotify: FakeSpotify,
    swingstation: FakeSwingStation,
    handler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import datetime as dt

    monkeypatch.setattr(
        "music_history_cog.config.SWINGSTATION_BACKFILL_FROM", dt.date(2026, 1, 1)
    )
    spotify.catalog[("Bruno Mars", "Leave The Door Open")] = "spotify:track:1"
    google.drive.add_file(SOURCE_FOLDER, f"{SET_NAME}.csv", SET_CSV)

    handler(_event())

    assert swingstation.uploads == []
