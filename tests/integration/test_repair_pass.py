"""The repair pass, end to end: recent sets missing from the API or Spotify.

Dates are relative to today in the cog's own timezone (TEST-020), so a set
"three days old" is three days old whenever the suite runs.
"""

from __future__ import annotations

import datetime as dt

import pytest
from harness import (
    DJ_SETS_FOLDER,
    SOURCE_FOLDER,
    FakeApi,
    FakeGoogle,
    FakeSpotify,
    FakeSwingStation,
    FakeTidal,
    run_body,
    sqs_event,
    sqs_record,
)
from mini_app_polis.tidal import TidalTokenExpired, TidalTrack

from music_history_cog import repair

SET_CSV = (
    "Label,Title,Remix,Artist,Comment,Genre,Length,BPM,Year\n"
    "Atlantic,Leave The Door Open,,Bruno Mars,,R&B,4:02,74,2021\n"
    "Columbia,Adorn,,Miguel,,R&B,3:13,88,2012\n"
)
LEAVE = "spotify:track:leave"
ADORN = "spotify:track:adorn"


def _days_ago(n: int) -> dt.date:
    return repair.today() - dt.timedelta(days=n)


def _name(days_ago: int, venue: str) -> str:
    return f"{_days_ago(days_ago).isoformat()} {venue}"


def _event(message_id: str = "msg-1") -> dict:
    return sqs_event(sqs_record(run_body("process-new-files"), message_id))


def _imported_earlier(
    google: FakeGoogle, name: str, *, in_api: FakeApi | None = None
) -> str:
    """A set an earlier run uploaded and archived; optionally ingested too."""
    drive = google.drive
    year = drive.ensure_folder(DJ_SETS_FOLDER, name[:4])
    sheet_id = drive.add_sheet(year, f"{name}.csv", SET_CSV)
    if in_api is not None:
        in_api.has_set(name, name[:10], name[11:])
    return sheet_id


@pytest.fixture
def catalog(spotify: FakeSpotify) -> FakeSpotify:
    spotify.catalog[("Bruno Mars", "Leave The Door Open")] = LEAVE
    spotify.catalog[("Miguel", "Adorn")] = ADORN
    return spotify


# ── the case that started this ───────────────────────────────────────────


def test_a_set_whose_spotify_sync_failed_gets_its_playlist_next_run(
    google: FakeGoogle, api: FakeApi, catalog: FakeSpotify, handler
) -> None:
    """2026-10-02 TC Rebels: imported and ingested, Spotify failed, archived.

    The next sweep — even one with nothing new in the drop zone — builds the
    missing playlist, and because it is a new playlist its tracks go on the
    radio playlist too.
    """
    name = _name(3, "TC Rebels")
    _imported_earlier(google, name, in_api=api)

    result = handler(_event())

    assert result == {"batchItemFailures": []}
    playlist = catalog.find_playlist_by_name(name)
    assert playlist is not None and playlist["uris"] == [LEAVE, ADORN]
    assert catalog.playlists["pl-radio"]["uris"] == [LEAVE, ADORN]
    assert api.bodies("/v1/ingest") == []  # the API already had it
    [snapshot] = api.bodies("/v1/spotify/playlists")
    assert name in {p["name"] for p in snapshot["playlists"]}
    [report] = api.reports()
    assert api.severities() == ["SUCCESS"]
    assert "spotify playlist (repaired)" in report["description"]
    assert name in report["description"]


def test_the_full_story_fail_then_heal(
    google: FakeGoogle, api: FakeApi, catalog: FakeSpotify, handler
) -> None:
    name = _name(1, "TC Rebels")
    google.drive.add_file(SOURCE_FOLDER, f"{name}.csv", SET_CSV)
    catalog.fail("create_playlist", RuntimeError("503 from Spotify"))

    handler(_event("msg-1"))

    assert catalog.find_playlist_by_name(name) is None
    assert api.severities() == ["WARN"]
    assert google.drive.names_in(SOURCE_FOLDER) == []  # imported and archived

    handler(_event("msg-2"))

    assert catalog.find_playlist_by_name(name)["uris"] == [LEAVE, ADORN]
    assert catalog.playlists["pl-radio"]["uris"] == [LEAVE, ADORN]
    assert len(api.bodies("/v1/ingest")) == 1
    assert api.severities() == ["WARN", "SUCCESS"]


# ── what counts as missing ───────────────────────────────────────────────


def test_a_set_missing_from_the_api_is_ingested_from_its_sheet(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    name = _name(10, "MADjam")
    _imported_earlier(google, name)

    handler(_event())

    [body] = api.bodies("/v1/ingest")
    assert body["source_file"] == name
    assert body["set_date"] == name[:10]
    assert body["venue"] == "MADjam"
    assert [t["title"] for t in body["tracks"]] == ["Leave The Door Open", "Adorn"]
    assert "dj set in the API (repaired)" in api.reports()[0]["description"]


def test_a_complete_set_is_left_alone(
    google: FakeGoogle, api: FakeApi, catalog: FakeSpotify, handler
) -> None:
    name = _name(10, "MADjam")
    _imported_earlier(google, name, in_api=api)
    catalog.create_playlist(name, "")

    handler(_event())

    assert api.bodies("/v1/ingest") == []
    assert [a for a in catalog.added if a[0] == "pl-radio"] == []
    assert api.severities() == []  # nothing new, nothing repaired: an idle tick


def test_sets_older_than_the_lookback_are_not_ingested_but_get_a_playlist(
    google: FakeGoogle, api: FakeApi, catalog: FakeSpotify, handler
) -> None:
    name = _name(200, "Old Event")
    _imported_earlier(google, name)

    handler(_event())

    # The lookback bounds the API ingest check only; the playlist backfill
    # reaches the whole history, and a backfilled playlist feeds no radio.
    assert api.bodies("/v1/ingest") == []
    assert catalog.find_playlist_by_name(name) is not None
    assert [a for a in catalog.added if a[0] == "pl-radio"] == []


def test_a_venue_with_a_dot_keeps_its_whole_name(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    name = _name(5, "St. Paul Swing")
    _imported_earlier(google, name)

    handler(_event())

    [body] = api.bodies("/v1/ingest")
    assert body["source_file"] == name
    assert body["venue"] == "St. Paul Swing"


# ── bounds and failures ──────────────────────────────────────────────────


def test_repairs_are_capped_per_run_newest_first(
    google: FakeGoogle,
    api: FakeApi,
    handler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from music_history_cog import config

    monkeypatch.setattr(config, "REPAIR_MAX_PER_RUN", 2)
    names = [_name(n, f"Event {n}") for n in (5, 10, 20)]
    for name in names:
        _imported_earlier(google, name)

    handler(_event("msg-1"))

    assert [b["source_file"] for b in api.bodies("/v1/ingest")] == names[:2]
    assert "1 repairs pending" in api.reports()[0]["description"]

    handler(_event("msg-2"))

    assert [b["source_file"] for b in api.bodies("/v1/ingest")] == names
    assert "repairs_pending" not in api.reports()[1]["description"]


def test_sets_that_match_nothing_never_stop_the_backfill(
    google: FakeGoogle, api: FakeApi, catalog: FakeSpotify, handler
) -> None:
    # Six sets that can never get a playlist, newer than one that can: sets of
    # dancers' names, more than any per-run limit would let past.
    drive = google.drive
    routines = (
        "Label,Title,Remix,Artist,Comment,Genre,Length,BPM,Year\n"
        ",A Leader & A Follower,,ProAm,,,,,\n"
    )
    for n in range(300, 306):
        name = _name(n, f"Test {n}")
        drive.add_sheet(
            drive.ensure_folder(DJ_SETS_FOLDER, name[:4]), f"{name}.csv", routines
        )
    older = _name(400, "Old Event")
    _imported_earlier(google, older)

    handler(_event())

    assert catalog.find_playlist_by_name(older) is not None
    assert "6 repairs unmatched" in api.reports()[0]["description"]


def test_empty_sets_are_neither_errors_nor_counted(
    google: FakeGoogle,
    api: FakeApi,
    catalog: FakeSpotify,
    tidal_catalog: FakeTidal,
    handler,
) -> None:
    """A set that exists with no songs in it, recent or old, is left alone."""
    drive = google.drive
    header = "Label,Title,Remix,Artist,Comment,Genre,Length,BPM,Year\n"
    names = [_name(4, "The Dancing Fools"), _name(300, "Choreo Camp")]
    for name in names:
        drive.add_sheet(
            drive.ensure_folder(DJ_SETS_FOLDER, name[:4]), f"{name}.csv", header
        )
    real = _name(400, "Old Event")
    _imported_earlier(google, real)

    handler(_event())

    assert api.bodies("/v1/ingest") == []
    for name in names:
        assert catalog.find_playlist_by_name(name) is None
        assert tidal_catalog.find_playlist_by_name(name) is None
    assert catalog.find_playlist_by_name(real) is not None
    assert api.severities() == ["SUCCESS"]
    description = api.reports()[0]["description"]
    assert "unmatched" not in description
    assert "repair_failed" not in description


def test_two_sets_on_one_day_each_get_their_own(
    google: FakeGoogle,
    api: FakeApi,
    catalog: FakeSpotify,
    tidal_catalog: FakeTidal,
    handler,
) -> None:
    """2022-03-25-01 ESS Camp Boston Warmup, and -02 the social after it."""
    day = _days_ago(3).isoformat()
    names = [f"{day}-01 Camp Warmup", f"{day}-02 Camp Social"]
    year = google.drive.ensure_folder(DJ_SETS_FOLDER, day[:4])
    for name in names:
        google.drive.add_sheet(year, f"{name}.csv", SET_CSV)

    handler(_event())

    sent = {
        b["source_file"]: (b["set_date"], b["venue"]) for b in api.bodies("/v1/ingest")
    }
    assert sent == {names[0]: (day, "Camp Warmup"), names[1]: (day, "Camp Social")}

    handler(_event("msg-2"))

    for name in names:
        assert catalog.find_playlist_by_name(name) is not None
        assert tidal_catalog.find_playlist_by_name(name) is not None


def test_sets_told_apart_by_a_detail_share_their_venue(
    google: FakeGoogle, api: FakeApi, catalog: FakeSpotify, handler
) -> None:
    """Two new files for one event and day, each with its own detail."""
    day = _days_ago(1).isoformat()
    names = [f"{day} MADjam - Novice Finals", f"{day} MADjam - Open Finals"]
    for name in names:
        google.drive.add_file(SOURCE_FOLDER, f"{name}.csv", SET_CSV)

    handler(_event())

    sent = {b["source_file"]: b["venue"] for b in api.bodies("/v1/ingest")}
    assert sent == dict.fromkeys(names, "MADjam")
    for name in names:
        assert catalog.find_playlist_by_name(name) is not None


def test_play_times_reach_the_api_from_a_play_time_column(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    """The header the set files from VirtualDJ carry: "Play Time"."""
    name = _name(3, "MADjam")
    drive = google.drive
    drive.add_sheet(
        drive.ensure_folder(DJ_SETS_FOLDER, name[:4]),
        f"{name}.csv",
        "Title,Artist,Length,Play Time\nAdorn,Miguel,3:13,21:04\n",
    )

    handler(_event())

    [body] = api.bodies("/v1/ingest")
    assert [t["play_time"] for t in body["tracks"]] == ["21:04:00"]


def test_a_failed_repair_warns_by_name_and_is_tried_again(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    name = _name(4, "Swingtime")
    _imported_earlier(google, name)
    api.fail("/v1/ingest", 503)

    result = handler(_event("msg-1"))

    assert result == {"batchItemFailures": []}  # the run's own work succeeded
    assert api.severities() == ["WARN"]
    description = api.reports()[0]["description"]
    assert "repair_failed" in description
    assert name in description

    handler(_event("msg-2"))

    assert len(api.bodies("/v1/ingest")) == 2
    assert api.severities() == ["WARN", "SUCCESS"]


def test_an_api_outage_while_checking_does_not_fail_the_sweep(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    _imported_earlier(google, _name(4, "Swingtime"))
    # Down for longer than the client retries a read (common-utils 6.7):
    # one 503 is now retried and answered, which is a blip, not an outage.
    api.fail("GET /v1/sets", 503, times=10)

    result = handler(_event())

    assert result == {"batchItemFailures": []}
    assert api.bodies("/v1/ingest") == []
    assert api.severities() == ["WARN"]
    assert "api sets" in api.reports()[0]["description"]


def test_without_spotify_only_the_api_is_repaired(
    google: FakeGoogle, api: FakeApi, handler
) -> None:
    """No credentials: playlists are left alone rather than counted missing."""
    _imported_earlier(google, _name(4, "Swingtime"))

    handler(_event())

    assert len(api.bodies("/v1/ingest")) == 1
    assert api.severities() == ["SUCCESS"]


# ── the radio follows playlist creation ──────────────────────────────────


def test_a_radio_failure_after_creation_is_reported_and_not_retried(
    google: FakeGoogle, api: FakeApi, catalog: FakeSpotify, handler
) -> None:
    name = _name(2, "TC Rebels")
    _imported_earlier(google, name, in_api=api)
    catalog.fail("add_tracks:pl-radio", RuntimeError("radio is read-only"))

    handler(_event("msg-1"))

    assert catalog.find_playlist_by_name(name)["uris"] == [LEAVE, ADORN]
    assert catalog.playlists["pl-radio"]["uris"] == []
    assert api.severities() == ["WARN"]
    assert "radio: " in api.reports()[0]["description"]

    handler(_event("msg-2"))

    # The playlist exists, so nothing is owed: the radio is not revisited.
    assert catalog.playlists["pl-radio"]["uris"] == []
    assert len(api.reports()) == 1


def test_a_set_imported_this_run_is_not_repaired_in_the_same_run(
    google: FakeGoogle, api: FakeApi, catalog: FakeSpotify, handler
) -> None:
    name = _name(1, "TC Rebels")
    google.drive.add_file(SOURCE_FOLDER, f"{name}.csv", SET_CSV)

    handler(_event())

    assert len(api.bodies("/v1/ingest")) == 1
    assert catalog.playlists["pl-radio"]["uris"] == [LEAVE, ADORN]  # once
    assert "(repaired)" not in api.reports()[0]["description"]


# ── the shared run deadline ──────────────────────────────────────────────


def test_repairs_stop_at_the_deadline_and_the_rest_wait_for_the_next_run(
    google: FakeGoogle, api: FakeApi, handler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep's own work is done, so the run is not failed — but it says
    the deadline cut the repair short, rather than list refusals as
    repairs that failed."""
    from harness import LambdaContext

    from music_history_cog import worker

    monkeypatch.setattr(worker, "DEADLINE_MARGIN_SECONDS", 0)
    monkeypatch.setattr(worker, "REQUEST_HEADROOM_SECONDS", 4.7)  # at 0.3 s
    names = [_name(n, f"Event {n}") for n in (5, 10)]
    for name in names:
        _imported_earlier(google, name)
    api.slow("/v1/ingest", 0.6)  # the first repair ends past the deadline

    result = handler(_event("msg-1"), LambdaContext(remaining_ms=5_000))

    assert result == {"batchItemFailures": []}
    assert [b["source_file"] for b in api.bodies("/v1/ingest")] == names[:1]
    assert api.severities() == ["WARN"]
    description = api.reports()[0]["description"]
    assert "stopped_at_deadline" in description
    assert "1 repairs pending" in description
    assert "repair_failed" not in description

    api.slow("/v1/ingest", 0)
    handler(_event("msg-2"))

    assert [b["source_file"] for b in api.bodies("/v1/ingest")] == names


# ── TIDAL: repair and backfill ───────────────────────────────────────────


@pytest.fixture
def tidal_catalog(tidal: FakeTidal) -> FakeTidal:
    tidal.catalog["Bruno Mars Leave The Door Open"] = [
        TidalTrack("t-leave", "Leave The Door Open", None, 242.0, None)
    ]
    tidal.catalog["Miguel Adorn"] = [TidalTrack("t-adorn", "Adorn", None, 193.0, None)]
    return tidal


def _set_named(google: FakeGoogle, name: str, api: FakeApi) -> None:
    drive = google.drive
    year = drive.ensure_folder(DJ_SETS_FOLDER, name[:4])
    drive.add_sheet(year, f"{name}.csv", SET_CSV)
    api.has_set(name, name[:10], name[11:])


def test_a_set_without_a_tidal_playlist_gets_one_without_feeding_the_radio(
    google: FakeGoogle, api: FakeApi, tidal_catalog: FakeTidal, handler
) -> None:
    name = _name(3, "TC Rebels")
    _imported_earlier(google, name, in_api=api)

    handler(_event())

    playlist = tidal_catalog.find_playlist_by_name(name)
    assert playlist is not None
    assert tidal_catalog.playlists[playlist.id]["tracks"] == ["t-leave", "t-adorn"]
    assert tidal_catalog.playlists["td-radio"]["tracks"] == []
    assert "tidal playlist (repaired)" in api.reports()[0]["description"]
    [snapshot] = api.bodies("/v1/tidal/playlists")
    assert name in {p["name"] for p in snapshot["playlists"]}


def test_the_backfill_reaches_back_to_its_date_beyond_the_lookback(
    google: FakeGoogle,
    api: FakeApi,
    catalog: FakeSpotify,
    tidal_catalog: FakeTidal,
    handler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each playlist backfill goes back to its own date, past the lookback."""
    monkeypatch.setattr("music_history_cog.config.REPAIR_LOOKBACK_DAYS", 10)
    monkeypatch.setattr("music_history_cog.config.TIDAL_BACKFILL_FROM", _days_ago(40))
    monkeypatch.setattr("music_history_cog.config.SPOTIFY_BACKFILL_FROM", _days_ago(20))
    old = _name(30, "Old Social")
    too_old = _name(50, "Ancient Social")
    for name in (old, too_old):
        _set_named(google, name, api)

    handler(_event())

    assert tidal_catalog.find_playlist_by_name(old) is not None
    assert tidal_catalog.find_playlist_by_name(too_old) is None
    assert catalog.find_playlist_by_name(old) is None


def test_the_tidal_backfill_has_its_own_cap_newest_first(
    google: FakeGoogle,
    api: FakeApi,
    tidal_catalog: FakeTidal,
    handler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("music_history_cog.config.TIDAL_REPAIR_MAX_PER_RUN", 2)
    names = [_name(days, f"Social {days}") for days in (2, 4, 6)]
    for name in names:
        _set_named(google, name, api)

    handler(_event())

    made = {p["name"] for p in tidal_catalog.playlists.values()} - {"WCS Radio"}
    assert made == set(names[:2])
    assert "1 repairs pending" in api.reports()[0]["description"]

    handler(_event("msg-2"))
    made = {p["name"] for p in tidal_catalog.playlists.values()} - {"WCS Radio"}
    assert made == set(names)


def test_an_expired_tidal_token_in_the_backfill_is_reported_once(
    google: FakeGoogle, api: FakeApi, tidal_catalog: FakeTidal, handler
) -> None:
    for days in (2, 4):
        _set_named(google, _name(days, f"Social {days}"), api)
    tidal_catalog.fail("owned_playlists", TidalTokenExpired("refused"))

    handler(_event())

    description = api.reports()[0]["description"]
    assert description.count("tidal_token_expired") == 1
    assert "/v1/tidal/authorize" in description
    assert api.bodies("/v1/tidal/playlists") == []


def test_lengths_stored_as_hours_still_match_on_tidal(
    google: FakeGoogle, api: FakeApi, tidal_catalog: FakeTidal, handler
) -> None:
    """2022-11-19 DCSX Saturday: every 3:13 in its sheet reads 3:13:00."""
    name = _name(3, "DCSX Saturday")
    drive = google.drive
    drive.add_sheet(
        drive.ensure_folder(DJ_SETS_FOLDER, name[:4]),
        f"{name}.csv",
        SET_CSV.replace("4:02", "4:02:00").replace("3:13", "3:13:00"),
    )
    api.has_set(name, name[:10], name[11:])

    handler(_event())

    playlist = tidal_catalog.find_playlist_by_name(name)
    assert playlist is not None
    assert tidal_catalog.playlists[playlist.id]["tracks"] == ["t-leave", "t-adorn"]


# ── The daily re-match ────────────────────────────────────────────────────


@pytest.fixture
def rematch_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make this run the day's re-match run."""
    from zoneinfo import ZoneInfo

    from music_history_cog import config

    now = dt.datetime.now(ZoneInfo(config.TIMEZONE))
    monkeypatch.setattr("music_history_cog.config.REMATCH_HOUR", now.hour)


def test_the_rematch_refills_a_playlist_and_republishes_it(
    google: FakeGoogle,
    api: FakeApi,
    spotify: FakeSpotify,
    swingstation: FakeSwingStation,
    rematch_hour,  # noqa: ARG001
    handler,
) -> None:
    """Adorn was not on Spotify when the set was synced; now it is."""
    name = _name(3, "MADjam")
    _imported_earlier(google, name, in_api=api)
    spotify.playlists["pl-old"] = {"id": "pl-old", "name": name, "uris": [LEAVE]}
    api.set_named(name).update(swingstation_set_id="ss-9", start_time="20:00:00")
    spotify.catalog[("Bruno Mars", "Leave The Door Open")] = LEAVE
    spotify.catalog[("Miguel", "Adorn")] = ADORN

    handler(_event())

    assert spotify.playlists["pl-old"]["uris"] == [LEAVE, ADORN]
    assert spotify.playlists["pl-radio"]["uris"] == []
    [dry_run] = [s for s in swingstation.dry_runs if s.spotify_url.endswith("pl-old")]
    [upload] = [s for s in swingstation.uploads if s.spotify_url.endswith("pl-old")]
    assert upload == dry_run and swingstation.replaces == 2
    assert upload.start_time.isoformat() == "20:00:00"
    description = api.reports()[0]["description"]
    assert "spotify playlist (re-matched)" in description
    assert "swingstation set (republished)" in description


def test_outside_its_hour_the_rematch_does_not_run(
    google: FakeGoogle, api: FakeApi, spotify: FakeSpotify, handler, monkeypatch
) -> None:
    from zoneinfo import ZoneInfo

    from music_history_cog import config

    hour = dt.datetime.now(ZoneInfo(config.TIMEZONE)).hour
    monkeypatch.setattr("music_history_cog.config.REMATCH_HOUR", (hour + 12) % 24)
    name = _name(3, "MADjam")
    _imported_earlier(google, name, in_api=api)
    spotify.playlists["pl-old"] = {"id": "pl-old", "name": name, "uris": [LEAVE]}
    spotify.catalog[("Miguel", "Adorn")] = ADORN

    handler(_event())

    assert spotify.playlists["pl-old"]["uris"] == [LEAVE]


# ── Spotify refusing the app ─────────────────────────────────────────────


def test_a_spotify_rate_limit_skips_spotify_and_tidal_carries_on(
    google: FakeGoogle,
    api: FakeApi,
    catalog: FakeSpotify,
    tidal_catalog: FakeTidal,
    handler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spotify answers the playlist listing with Retry-After: 10090.

    The run does not wait that out: it leaves Spotify alone for the rest of
    the run, repairs TIDAL, and says when Spotify will take requests again.
    """
    from mini_app_polis.spotify import SpotifyRateLimited
    from mini_app_polis.spotify import spotify as spotify_mod

    name = _name(3, "TC Rebels")
    _imported_earlier(google, name, in_api=api)
    monkeypatch.setattr(spotify_mod, "_rate_limited_until", 0.0)

    def refused(**_kw):
        until = spotify_mod._record_rate_limit(10_090)
        raise SpotifyRateLimited(until, "listing playlists")

    catalog.client.current_user_playlists = refused

    result = handler(_event())

    assert result == {"batchItemFailures": []}
    assert catalog.find_playlist_by_name(name) is None
    assert tidal_catalog.find_playlist_by_name(name) is not None
    assert api.bodies("/v1/spotify/playlists") == []  # no snapshot attempted
    [report] = api.reports()
    assert api.severities() == ["SUCCESS"]
    assert "spotify_rate_limited" in report["description"]
    assert "tidal playlist (repaired)" in report["description"]


def test_a_known_spotify_rate_limit_asks_spotify_nothing(
    google: FakeGoogle,
    api: FakeApi,
    catalog: FakeSpotify,
    tidal_catalog: FakeTidal,
    handler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A warm container still holds the limit from its last run."""
    import time

    from mini_app_polis.spotify import spotify as spotify_mod

    _imported_earlier(google, _name(3, "TC Rebels"), in_api=api)
    monkeypatch.setattr(spotify_mod, "_rate_limited_until", time.time() + 3_600)
    listed: list[int] = []
    catalog.client.current_user_playlists = lambda **_kw: listed.append(1)

    handler(_event())

    assert listed == []
    assert api.severities() == ["SUCCESS"]
    [report] = api.reports()
    assert "spotify_rate_limited" in report["description"]
    assert "tidal playlist (repaired)" in report["description"]
