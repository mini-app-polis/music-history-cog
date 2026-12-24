import dataclasses
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from mini_app_polis.api import KaianoApiError

import music_history_cog.ingest_live_history as live


def test_build_live_plays_payload_parses_entries_correctly(monkeypatch) -> None:
    monkeypatch.setattr(live.config, "TIMEZONE", "America/Chicago")
    entries = [
        SimpleNamespace(dt="2024-06-01 14:30", title="Song A", artist="Artist A"),
        SimpleNamespace(dt="2024-06-01 15:00", title="Song B", artist="Artist B"),
    ]
    payload = live.build_live_plays_payload(entries).model_dump(mode="json")
    assert "plays" in payload
    assert len(payload["plays"]) == 2
    assert payload["plays"][0]["title"] == "Song A"
    assert payload["plays"][0]["artist"] == "Artist A"
    assert payload["plays"][1]["title"] == "Song B"
    pa0 = payload["plays"][0]["played_at"]
    assert pa0.startswith("2024-06-01T")
    assert "14:30" in pa0


def test_build_live_plays_payload_skips_unparseable_dt(monkeypatch) -> None:
    monkeypatch.setattr(live.config, "TIMEZONE", "America/Chicago")
    entries = [
        SimpleNamespace(dt="not-a-datetime", title="Song", artist="Artist"),
        SimpleNamespace(dt="2024-06-01 12:00", title="Good", artist="Artist"),
    ]
    payload = live.build_live_plays_payload(entries).model_dump(mode="json")
    assert len(payload["plays"]) == 1
    assert payload["plays"][0]["title"] == "Good"


def test_build_live_plays_payload_skips_missing_title_or_artist(monkeypatch) -> None:
    monkeypatch.setattr(live.config, "TIMEZONE", "America/Chicago")
    entries = [
        SimpleNamespace(dt="2024-06-01 12:00", title="", artist="Artist"),
        SimpleNamespace(dt="2024-06-01 12:01", title="Song", artist=""),
        SimpleNamespace(dt="2024-06-01 12:02", title="Ok", artist="OkArtist"),
    ]
    payload = live.build_live_plays_payload(entries).model_dump(mode="json")
    assert len(payload["plays"]) == 1
    assert payload["plays"][0]["title"] == "Ok"


def test_build_live_plays_payload_shape(monkeypatch) -> None:
    """TEST-004: assert the full key-set of the payload and of each play
    dict. A regression that adds or drops a field would pass the per-
    field tests silently — this test fails loudly."""
    monkeypatch.setattr(live.config, "TIMEZONE", "America/Chicago")
    entries = [
        SimpleNamespace(dt="2024-06-01 14:30", title="Song A", artist="Artist A"),
    ]

    payload = live.build_live_plays_payload(entries).model_dump(mode="json")

    assert set(payload.keys()) == {"plays"}
    assert isinstance(payload["plays"], list)
    assert len(payload["plays"]) == 1

    play = payload["plays"][0]
    assert set(play.keys()) == {"played_at", "title", "artist"}
    assert isinstance(play["played_at"], str)
    assert isinstance(play["title"], str)
    assert isinstance(play["artist"], str)


def test_build_live_plays_payload_empty_entries_shape(monkeypatch) -> None:
    """Shape assertion holds even when all entries are filtered out."""
    monkeypatch.setattr(live.config, "TIMEZONE", "America/Chicago")

    payload = live.build_live_plays_payload([]).model_dump(mode="json")

    assert set(payload.keys()) == {"plays"}
    assert payload["plays"] == []


def test_live_ingest_summary_dataclass_fields() -> None:
    """TEST-004: assert LiveIngestSummary exposes exactly the expected
    field set. Prevents silent field additions/removals."""
    fields = {f.name for f in dataclasses.fields(live.LiveIngestSummary)}
    assert fields == {"plays_sent", "plays_failed", "files_processed", "files_failed"}

    summary = live.LiveIngestSummary(
        plays_sent=1, plays_failed=2, files_processed=3, files_failed=4
    )
    assert summary.plays_sent == 1
    assert summary.plays_failed == 2
    assert summary.files_processed == 3
    assert summary.files_failed == 4


def test_ingest_live_history_skips_when_no_api_url(monkeypatch) -> None:
    monkeypatch.setenv("KAIANO_API_BASE_URL", "")
    mock_drive = SimpleNamespace(
        get_all_m3u_files=MagicMock(),
        download_m3u_file_data=MagicMock(),
    )
    fake_g = SimpleNamespace(drive=mock_drive)
    client = SimpleNamespace(post=MagicMock())

    with (
        patch.object(live.GoogleAPI, "from_env", return_value=fake_g),
        patch.object(live, "api_client", return_value=client) as mock_client,
        patch.object(live.RunReport, "send", autospec=True) as mock_post,
    ):
        summary = live.ingest_live_history()

    mock_post.assert_called_once()
    mock_client.assert_not_called()
    mock_drive.get_all_m3u_files.assert_not_called()
    client.post.assert_not_called()
    assert summary.plays_sent == 0
    assert summary.plays_failed == 0
    assert summary.files_processed == 0
    assert summary.files_failed == 0


def test_ingest_live_history_sends_plays_and_returns_summary(
    monkeypatch, typed_client, envelope
) -> None:
    monkeypatch.setenv("KAIANO_API_BASE_URL", "https://example.test")

    fake_entries = [
        SimpleNamespace(dt="2024-01-15 22:30", title="Track One", artist="Artist One"),
    ]
    parse_mock = MagicMock(return_value=fake_entries)
    m3u_instance = MagicMock()
    m3u_instance.parse = SimpleNamespace(parse_m3u_lines=parse_mock)

    fake_g = SimpleNamespace(
        drive=SimpleNamespace(
            get_all_m3u_files=MagicMock(
                return_value=[{"id": "m3u-1", "name": "2024-01-15.m3u"}]
            ),
            download_m3u_file_data=MagicMock(return_value=["#EXTM3U", "line"]),
        )
    )

    client = typed_client(
        MagicMock(return_value=envelope({"inserted": 1, "skipped": 0}))
    )

    with (
        patch.object(live.GoogleAPI, "from_env", return_value=fake_g),
        patch.object(live, "api_client", return_value=client) as mock_client_cls,
        patch.object(live, "M3UToolbox", return_value=m3u_instance),
        patch.object(live.RunReport, "send", autospec=True) as mock_post,
    ):
        summary = live.ingest_live_history()

    mock_post.assert_called_once()
    mock_client_cls.assert_called_once_with(base_url="https://example.test")
    # This cog's folder, not whatever the shared library's config holds.
    fake_g.drive.get_all_m3u_files.assert_called_once_with(
        live.config.VDJ_HISTORY_FOLDER_ID
    )
    parse_mock.assert_called_once()
    client.post.assert_called_once()
    path, payload = client.post.call_args.args
    assert path == "/v1/live-plays"
    assert "owner_id" not in payload
    assert "plays" in payload
    assert len(payload["plays"]) == 1
    assert payload["plays"][0]["title"] == "Track One"
    assert payload["plays"][0]["artist"] == "Artist One"
    assert "played_at" in payload["plays"][0]

    assert summary.plays_sent == 1
    assert summary.plays_failed == 0
    assert summary.files_processed == 1
    assert summary.files_failed == 0


def test_ingest_live_history_sends_all_parsed_entries(
    monkeypatch, typed_client, envelope
) -> None:
    """Parser returns oldest-first; every parsed entry is posted."""
    monkeypatch.setenv("KAIANO_API_BASE_URL", "https://example.test")

    fake_entries = [
        SimpleNamespace(
            dt=f"2024-01-15 {10 + i:02d}:00", title=f"Track{i}", artist=f"Artist{i}"
        )
        for i in range(6)
    ]
    parse_mock = MagicMock(return_value=fake_entries)
    m3u_instance = MagicMock()
    m3u_instance.parse = SimpleNamespace(parse_m3u_lines=parse_mock)

    fake_g = SimpleNamespace(
        drive=SimpleNamespace(
            get_all_m3u_files=MagicMock(
                return_value=[{"id": "m3u-1", "name": "2024-01-15.m3u"}]
            ),
            download_m3u_file_data=MagicMock(return_value=["#EXTM3U", "line"]),
        )
    )

    client = typed_client(
        MagicMock(return_value=envelope({"inserted": 6, "skipped": 0}))
    )

    with (
        patch.object(live.GoogleAPI, "from_env", return_value=fake_g),
        patch.object(live, "api_client", return_value=client),
        patch.object(live, "M3UToolbox", return_value=m3u_instance),
        patch.object(live.RunReport, "send", autospec=True) as mock_post,
    ):
        summary = live.ingest_live_history()

    mock_post.assert_called_once()
    _, payload = client.post.call_args.args
    assert "owner_id" not in payload
    assert len(payload["plays"]) == 6
    assert [p["title"] for p in payload["plays"]] == [f"Track{i}" for i in range(6)]
    assert summary.plays_sent == 6


def test_the_run_id_reaches_the_report(monkeypatch) -> None:
    """The worker passes the message id; the report must carry it.

    Without it RunReport falls back to get_run_id(), which cannot identify
    a Lambda run and so answers "local-run" for every one.
    """
    monkeypatch.setenv("KAIANO_API_BASE_URL", "")
    fake_g = SimpleNamespace(drive=SimpleNamespace(get_all_m3u_files=MagicMock()))

    with (
        patch.object(live.GoogleAPI, "from_env", return_value=fake_g),
        patch.object(live.RunReport, "send", autospec=True) as sent,
    ):
        live.ingest_live_history(run_id="m-42")

    assert sent.call_args.args[0].run_id == "m-42"


def _run_with(monkeypatch, downloads: list, client) -> tuple:
    """One run over a file per download: ``(result or error, report)``."""
    monkeypatch.setenv("KAIANO_API_BASE_URL", "https://example.test")
    names = ["2024-01-16.m3u", "2024-01-15.m3u", "2024-01-14.m3u"][: len(downloads)]
    drive = SimpleNamespace(
        get_all_m3u_files=MagicMock(return_value=[{"id": n, "name": n} for n in names]),
        download_m3u_file_data=MagicMock(side_effect=downloads),
    )
    entry = SimpleNamespace(dt="2024-01-15 22:30", title="Song", artist="Artist")
    toolbox = MagicMock()
    toolbox.parse.parse_m3u_lines.return_value = [entry]
    with (
        patch.object(
            live.GoogleAPI, "from_env", return_value=SimpleNamespace(drive=drive)
        ),
        patch.object(live, "api_client", return_value=client),
        patch.object(live, "M3UToolbox", return_value=toolbox),
        patch.object(live.RunReport, "send", autospec=True) as sent,
    ):
        try:
            result: object = live.ingest_live_history()
        except live.PlaysNotSent as exc:
            result = exc
    sent.assert_called_once()
    return result, sent.call_args.args[0]


def test_only_the_two_newest_files_are_sent(monkeypatch) -> None:
    client = MagicMock()
    summary, _ = _run_with(monkeypatch, [["a"], ["b"], ["c"]], client)
    assert client.ingest_live_plays.call_count == 2
    assert (summary.files_processed, summary.plays_sent) == (2, 2)


@pytest.mark.parametrize(
    "error",
    [KaianoApiError(503, "down", "/v1/live-plays"), ConnectionError("no route")],
)
def test_a_failed_send_raises_after_the_report(monkeypatch, error) -> None:
    client = MagicMock()
    client.ingest_live_plays.side_effect = [error, None]

    raised, report = _run_with(monkeypatch, [["a"], ["b"]], client)

    assert isinstance(raised, live.PlaysNotSent)
    assert str(raised) == "1 plays not sent from 2024-01-16.m3u"
    assert client.ingest_live_plays.call_count == 2
    assert dict(report.issues) == {"plays_failed": 1, "files_failed": 1}


def test_an_unreadable_file_is_reported_and_does_not_raise(monkeypatch) -> None:
    client = MagicMock()
    summary, report = _run_with(monkeypatch, [RuntimeError("bad"), ["b"]], client)
    assert (summary.files_processed, summary.files_failed) == (1, 1)
    assert client.ingest_live_plays.call_count == 1
    assert dict(report.issues) == {"files_failed": 1}
