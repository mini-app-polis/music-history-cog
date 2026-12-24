"""``ingest-live-history`` through the Lambda handler, end to end."""

from __future__ import annotations

import pytest
from harness import (
    API_BASE,
    VDJ_HISTORY_FOLDER,
    FakeApi,
    FakeGoogle,
    LambdaContext,
    install_api,
    run_body,
    sqs_event,
    sqs_record,
)

MODE = "ingest-live-history"


def _line(time: str, artist: str, title: str) -> str:
    return (
        f"#EXTVDJ:<time>{time}</time><artist>{artist}</artist>"
        f"<title>{title}</title><songlength>240</songlength>"
    )


# A night that runs past midnight: the last play belongs to the next day.
TONIGHT = "\n".join(
    [
        "#EXTM3U",
        _line("21:04", "Bruno Mars", "Leave The Door Open"),
        "C:\\Music\\leave.mp3",
        _line("23:50", "Miguel", "Adorn"),
        "C:\\Music\\adorn.mp3",
        _line("00:15", "H.E.R.", "Best Part"),
        "C:\\Music\\best.mp3",
    ]
)
LAST_WEEK = "\n".join(["#EXTM3U", _line("20:00", "Old", "Song")])


def _event(message_id: str = "msg-1", *, receive_count: int = 1) -> dict:
    return sqs_event(
        sqs_record(run_body(MODE), message_id, receive_count=receive_count)
    )


def test_the_two_newest_history_files_are_sent_as_live_plays(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    google.drive.add_file(VDJ_HISTORY_FOLDER, "2025-09-20.m3u", LAST_WEEK)
    google.drive.add_file(VDJ_HISTORY_FOLDER, "2025-09-27.m3u", LAST_WEEK)
    google.drive.add_file(VDJ_HISTORY_FOLDER, "2025-10-04.m3u", TONIGHT)

    result = handler(_event())

    assert result == {"batchItemFailures": []}
    body, before = api.bodies("/v1/live-plays")
    assert [p["played_at"] for p in before["plays"]] == ["2025-09-27T20:00:00-05:00"]
    assert [(p["artist"], p["title"]) for p in body["plays"]] == [
        ("Bruno Mars", "Leave The Door Open"),
        ("Miguel", "Adorn"),
        ("H.E.R.", "Best Part"),
    ]
    # Local Chicago time (CDT in October), and the after-midnight play
    # lands on the 5th.
    assert [p["played_at"] for p in body["plays"]] == [
        "2025-10-04T21:04:00-05:00",
        "2025-10-04T23:50:00-05:00",
        "2025-10-05T00:15:00-05:00",
    ]
    [report] = api.reports()
    assert api.severities() == ["SUCCESS"]
    assert "ingest-live-history" in report["title"]
    assert "3 from 2025-10-04.m3u" in report["description"]
    assert "1 from 2025-09-27.m3u" in report["description"]


def test_no_history_files_is_an_idle_tick(
    google: FakeGoogle,  # noqa: ARG001
    api: FakeApi,
    handler,
) -> None:
    assert handler(_event()) == {"batchItemFailures": []}
    assert api.calls == {}


def test_the_same_message_twice_sends_identical_plays(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    """TEST-015 redelivery: one effect, by way of the API's deduplication.

    This flow re-sends the newest files on every run, so the cog's half of
    "one effect" is that a redelivery sends exactly the same plays —
    same timestamps, same order — for the API's upsert to collapse.
    """
    google.drive.add_file(VDJ_HISTORY_FOLDER, "2025-10-04.m3u", TONIGHT)

    handler(_event("msg-1"))
    handler(_event("msg-1", receive_count=2))

    first, second = api.bodies("/v1/live-plays")
    assert first == second


@pytest.mark.parametrize("status", [503, 422])
def test_plays_the_api_did_not_take_are_reported_and_redelivered(
    google: FakeGoogle, api: FakeApi, handler, status: int
) -> None:
    google.drive.add_file(VDJ_HISTORY_FOLDER, "2025-10-04.m3u", TONIGHT)
    api.fail("/v1/live-plays", status)

    result = handler(_event("msg-1"))

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-1"}]}
    # The run's own report, then the worker's that it failed.
    assert api.severities() == ["WARN", "ERROR"]
    description = api.reports()[0]["description"]
    assert "plays_failed" in description
    assert "2025-10-04.m3u (not sent — the run is tried again)" in description
    assert "PlaysNotSent" in api.reports()[1]["description"]

    again = handler(_event("msg-1", receive_count=2))

    assert again == {"batchItemFailures": []}
    refused, taken = api.bodies("/v1/live-plays")
    assert refused == taken


def test_one_file_not_sent_does_not_stop_the_other(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    google.drive.add_file(VDJ_HISTORY_FOLDER, "2025-09-27.m3u", LAST_WEEK)
    google.drive.add_file(VDJ_HISTORY_FOLDER, "2025-10-04.m3u", TONIGHT)
    api.fail("/v1/live-plays", 503)  # the newest, which goes first

    result = handler(_event("msg-1"))

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-1"}]}
    assert [len(b["plays"]) for b in api.bodies("/v1/live-plays")] == [3, 1]
    assert "1 from 2025-09-27.m3u" in api.reports()[0]["description"]


def test_a_history_file_with_no_plays_is_reported(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    """A file was there and nothing was sent: the run worth a message."""
    google.drive.add_file(VDJ_HISTORY_FOLDER, "2025-10-04.m3u", "#EXTM3U\n")

    handler(_event())

    assert api.bodies("/v1/live-plays") == []
    assert api.severities() == ["SUCCESS"]


def test_a_drive_outage_is_reported_and_redelivered(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    """Drive being down is not "no history yet": the message comes back."""
    google.drive.add_file(VDJ_HISTORY_FOLDER, "2025-10-04.m3u", TONIGHT)
    google.drive.fail("list_files", RuntimeError("503 backendError"), times=None)

    result = handler(_event("msg-7"))

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-7"}]}
    assert api.bodies("/v1/live-plays") == []
    [report] = api.reports()
    assert api.severities() == ["ERROR"]
    assert "ingest-live-history" in report["title"]
    assert "503 backendError" in report["description"]


def test_only_m3u_files_are_considered(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    google.drive.add_file(VDJ_HISTORY_FOLDER, "2025-09-27.m3u", TONIGHT)
    google.drive.add_file(VDJ_HISTORY_FOLDER, "2025-10-04.m3u8", LAST_WEEK)

    handler(_event())

    assert "2025-09-27.m3u" in api.reports()[0]["description"]


def test_an_unreadable_history_file_warns(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    """Reported, not redelivered, and the file beside it is still sent."""
    google.drive.add_file(VDJ_HISTORY_FOLDER, "2025-09-27.m3u", LAST_WEEK)
    google.drive.add_file(VDJ_HISTORY_FOLDER, "2025-10-04.m3u", TONIGHT)
    google.drive.fail("download_m3u_file_data", RuntimeError("500 backendError"))

    assert handler(_event()) == {"batchItemFailures": []}
    [body] = api.bodies("/v1/live-plays")
    assert [p["title"] for p in body["plays"]] == ["Song"]
    assert api.severities() == ["WARN"]
    description = api.reports()[0]["description"]
    assert "2025-10-04.m3u (cannot be read — check the .m3u)" in description


# ── regressions: the deadline and the per-environment API URL ───────────

DEV_BASE = "https://dev.api.deejay.test"


def test_a_development_run_sends_plays_to_the_development_api(
    google: FakeGoogle, api: FakeApi, handler, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("KAIANO_API_BASE_URL_DEV", DEV_BASE)
    dev = FakeApi(router=api.router)
    install_api(api.router, dev, DEV_BASE)
    google.drive.add_file(VDJ_HISTORY_FOLDER, "2025-10-04.m3u", TONIGHT)

    handler(_event())

    assert api.bodies("/v1/live-plays") == [], f"posted to {API_BASE}"
    assert len(dev.bodies("/v1/live-plays")) == 1


def test_a_download_refused_at_the_deadline_is_redelivered_not_warned(
    google: FakeGoogle, api: FakeApi, handler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reported as an unreadable file, the message would be deleted and these
    plays never sent once newer files took its place."""
    from music_history_cog import worker

    monkeypatch.setattr(worker, "DEADLINE_MARGIN_SECONDS", 0)
    monkeypatch.setattr(worker, "REQUEST_HEADROOM_SECONDS", 4.7)  # at 0.3 s
    google.drive.add_file(VDJ_HISTORY_FOLDER, "2025-10-04.m3u", TONIGHT)
    google.drive.slow("list_files", 0.6)  # the listing ends past the deadline

    result = handler(_event("msg-late"), LambdaContext(remaining_ms=5_000))

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-late"}]}
    assert api.bodies("/v1/live-plays") == []
    assert api.severities() == ["WARN"]  # a deadline stop is planned, not a crash

    google.drive.slow("list_files", 0)
    handler(_event("msg-late", receive_count=2))
    assert len(api.bodies("/v1/live-plays")) == 1
