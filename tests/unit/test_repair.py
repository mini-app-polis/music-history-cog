"""The repair pass's pure parts: names, dates, and which sheets count."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fakes import FakeLists

from music_history_cog import config, repair
from music_history_cog.playlists import UNFINISHED_NEW, UNFINISHED_REFILL, Playlist

SONGS = [{"title": "Adorn", "artist": "Miguel"}]


@pytest.mark.parametrize(
    ("sheet", "expected"),
    [
        ("2026-10-02 TC Rebels.csv", "2026-10-02 TC Rebels"),
        ("2026-10-02 TC Rebels.CSV", "2026-10-02 TC Rebels"),
        ("2026-10-02 TC Rebels", "2026-10-02 TC Rebels"),
        ("2026-03-01 St. Paul Swing", "2026-03-01 St. Paul Swing"),
    ],
)
def test_set_name_drops_only_a_trailing_csv(sheet, expected) -> None:
    assert repair.set_name(sheet) == expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("2026-10-02 TC Rebels", (dt.date(2026, 10, 2), "TC Rebels")),
        ("2022-03-25-01 Warmup", (dt.date(2022, 3, 25), "Warmup")),
        ("2022-03-25-02 Social", (dt.date(2022, 3, 25), "Social")),
        ("2022-03-25-02", None),
        ("2027-01-15 MADjam - Novice Finals", (dt.date(2027, 1, 15), "MADjam")),
        ("2027-01-15-02 MADjam - Finals - Part 2", (dt.date(2027, 1, 15), "MADjam")),
        ("2027-01-15 Tri-State Swing", (dt.date(2027, 1, 15), "Tri-State Swing")),
        ("2026-10-02_untitled", None),
        ("2026-13-40 Nowhere", None),
        ("2026-10-02 ", None),
        ("notes", None),
    ],
)
def test_parse_set_name(name, expected) -> None:
    assert repair.parse_set_name(name) == expected


@pytest.mark.parametrize(
    ("name", "problem"),
    [
        ("2026-10-02 TC Rebels", None),
        ("2026-10-02_untitled", "it has no venue after its date"),
        ("2026-10-02 ", "it has no venue after its date"),
        ("2026-13-40 Nowhere", "it does not start with a real date"),
        ("untitled", "it does not start with a real date"),
    ],
)
def test_name_problem_says_what_is_wrong(name, problem) -> None:
    assert repair.name_problem(name) == problem


def test_nothing_recent_means_no_api_or_spotify_calls(monkeypatch) -> None:
    monkeypatch.setattr(repair, "api_base_url", lambda: "https://api.test")
    lists = FakeLists()
    sp = MagicMock()

    result = repair.repair_recent_sets(SimpleNamespace(), lists, sp=sp)

    assert result == repair.RepairResult()
    assert (lists.api_reads, lists.service.listings) == (0, 0)
    assert sp.mock_calls == []


def test_skip_leaves_this_runs_sets_alone(monkeypatch) -> None:
    sheet = repair.SetSheet("s1", "2026-10-04 Today", dt.date(2026, 10, 4), "Today")
    monkeypatch.setattr(repair, "api_base_url", lambda: "https://api.test")
    lists = FakeLists([sheet])

    result = repair.repair_recent_sets(
        SimpleNamespace(), lists, sp=None, skip={"2026-10-04 Today"}
    )

    assert result == repair.RepairResult()
    assert lists.api_reads == 0


def test_today_is_the_sets_timezone(monkeypatch) -> None:
    # 2026-12-23 12:00 UTC: already the 24th at UTC+14, still the 22nd at UTC-11.
    class Noon(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return dt.datetime(2026, 12, 23, 12, tzinfo=dt.UTC).astimezone(tz)

    monkeypatch.setattr(repair.dt, "datetime", Noon)
    monkeypatch.setattr(config, "TIMEZONE", "Pacific/Kiritimati")  # UTC+14
    assert repair.today() == dt.date(2026, 12, 24)
    monkeypatch.setattr(config, "TIMEZONE", "Pacific/Pago_Pago")  # UTC-11
    assert repair.today() == dt.date(2026, 12, 23)


def _tidal_sheets(monkeypatch, *days: int) -> FakeLists:
    sheets = [
        repair.SetSheet(f"s{d}", f"2026-10-0{d} Social", dt.date(2026, 10, d), "Social")
        for d in sorted(days, reverse=True)
    ]
    monkeypatch.setattr(repair, "api_base_url", lambda: "")
    monkeypatch.setattr(repair, "read_tracks_from_sheet", lambda *_a, **_k: SONGS)
    monkeypatch.setattr(repair, "shared_deadline_passed", lambda: False)
    return FakeLists(sheets)


def test_a_failed_tidal_listing_is_reported_and_owes_nothing(monkeypatch) -> None:
    lists = _tidal_sheets(monkeypatch, 4)
    td = MagicMock()
    td.owned_playlists.side_effect = RuntimeError("down")

    result = repair.repair_recent_sets(
        SimpleNamespace(), lists, sp=None, td=td, on=dt.date(2026, 10, 5)
    )

    assert result.failed == [("tidal playlists", "listing: down")]
    assert not result.tidal_token_expired


def test_tidal_job_failures_are_named(monkeypatch) -> None:
    lists = _tidal_sheets(monkeypatch, 3, 4)
    td = MagicMock()
    td.owned_playlists.return_value = []
    outcomes = iter(
        [RuntimeError("boom"), repair.TidalTokenExpired("x")]  # type: ignore[attr-defined]
    )

    def fake_sync(*_a, **_k):
        exc = next(outcomes)
        raise exc

    monkeypatch.setattr(repair, "sync_set_to_tidal", fake_sync)

    result = repair.repair_recent_sets(
        SimpleNamespace(), lists, sp=None, td=td, on=dt.date(2026, 10, 5)
    )

    assert [what for _, what in result.failed] == [
        "tidal playlist: boom",
        "tidal playlist: x",
    ]


def test_a_refused_tidal_token_leaves_the_rest_pending(monkeypatch) -> None:
    from music_history_cog.tidal_sync import TidalOutcome

    lists = _tidal_sheets(monkeypatch, 2, 3, 4)
    monkeypatch.setattr(repair.config, "TIDAL_REPAIR_MAX_PER_RUN", 3)
    td = MagicMock()
    td.owned_playlists.return_value = []
    calls: list[str] = []

    def fake_sync(_td, name, _tracks, *, playlists, feed_radio):  # noqa: ARG001
        assert feed_radio is False
        calls.append(name)
        return TidalOutcome(False, "refused", token_expired=True)

    monkeypatch.setattr(repair, "sync_set_to_tidal", fake_sync)

    result = repair.repair_recent_sets(
        SimpleNamespace(), lists, sp=None, td=td, on=dt.date(2026, 10, 5)
    )

    assert calls == ["2026-10-04 Social"]
    assert result.tidal_token_expired
    assert result.pending == 2
    assert result.failed == []


def test_a_not_ok_tidal_outcome_is_a_named_failure(monkeypatch) -> None:
    from music_history_cog.tidal_sync import TidalOutcome

    lists = _tidal_sheets(monkeypatch, 4)
    td = MagicMock()
    td.owned_playlists.return_value = []
    monkeypatch.setattr(
        repair,
        "sync_set_to_tidal",
        lambda *_a, **_k: TidalOutcome(False, "radio: x", created=True, filled=True),
    )

    result = repair.repair_recent_sets(
        SimpleNamespace(), lists, sp=None, td=td, on=dt.date(2026, 10, 5)
    )

    assert result.tidal_published == ["2026-10-04 Social"]
    assert result.failed == [("2026-10-04 Social", "tidal playlist: radio: x")]


def _old_and_new(monkeypatch) -> FakeLists:
    """One set inside the lookback (Oct 2026) and one from 2018, far outside."""
    sheets = [
        repair.SetSheet("new", "2026-10-04 Social", dt.date(2026, 10, 4), "Social"),
        repair.SetSheet("old", "2018-05-01 Social", dt.date(2018, 5, 1), "Social"),
    ]
    monkeypatch.setattr(repair, "api_base_url", lambda: "")
    monkeypatch.setattr(repair, "read_tracks_from_sheet", lambda *_a, **_k: SONGS)
    monkeypatch.setattr(repair, "shared_deadline_passed", lambda: False)
    return FakeLists(sheets)


def test_spotify_backfills_past_the_lookback_without_feeding_the_radio(
    monkeypatch,
) -> None:
    from music_history_cog.spotify_sync import SyncOutcome

    lists = _old_and_new(monkeypatch)
    monkeypatch.setattr(repair.config, "SPOTIFY_BACKFILL_FROM", dt.date(1990, 1, 1))
    calls: list[tuple[str, bool]] = []

    def fake_sync(_sp, name, _tracks, *, playlists, feed_radio):  # noqa: ARG001
        calls.append((name, feed_radio))
        return SyncOutcome(True, created=True, filled=True)

    monkeypatch.setattr(repair, "sync_set_to_spotify", fake_sync)

    result = repair.repair_recent_sets(
        SimpleNamespace(), lists, sp=MagicMock(), on=dt.date(2026, 10, 5)
    )

    assert calls == [("2026-10-04 Social", True), ("2018-05-01 Social", False)]
    assert result.published == ["2026-10-04 Social", "2018-05-01 Social"]


def test_the_spotify_backfill_stops_at_its_start(monkeypatch) -> None:
    from music_history_cog.spotify_sync import SyncOutcome

    lists = _old_and_new(monkeypatch)
    monkeypatch.setattr(repair.config, "SPOTIFY_BACKFILL_FROM", dt.date(2026, 1, 1))
    calls: list[str] = []
    monkeypatch.setattr(
        repair,
        "sync_set_to_spotify",
        lambda _sp, name, _t, **_k: (
            calls.append(name) or SyncOutcome(True, created=True, filled=True)
        ),
    )

    repair.repair_recent_sets(
        SimpleNamespace(), lists, sp=MagicMock(), on=dt.date(2026, 10, 5)
    )

    assert calls == ["2026-10-04 Social"]


def test_a_set_nothing_matches_does_not_take_a_slot(monkeypatch) -> None:
    from music_history_cog.spotify_sync import SyncOutcome

    lists = _old_and_new(monkeypatch)
    monkeypatch.setattr(repair.config, "SPOTIFY_BACKFILL_FROM", dt.date(1990, 1, 1))
    monkeypatch.setattr(repair.config, "REPAIR_MAX_PER_RUN", 1)

    synced: list[str] = []

    def fake_sync(_sp, name, _tracks, **_k):
        synced.append(name)
        # The newest set is a routines set: no track matches, no playlist.
        if name.startswith("2026"):
            return SyncOutcome.success()
        return SyncOutcome(True, created=True, filled=True)

    monkeypatch.setattr(repair, "sync_set_to_spotify", fake_sync)

    result = repair.repair_recent_sets(
        SimpleNamespace(), lists, sp=MagicMock(), on=dt.date(2026, 10, 5)
    )

    # The unmatched set is tried first, newest first, and the slot it did not
    # take goes to the older set.
    assert synced == ["2026-10-04 Social", "2018-05-01 Social"]
    assert result.unmatched == ["2026-10-04 Social"]
    assert result.published == ["2018-05-01 Social"]
    assert result.pending == 0


def test_unmatched_sets_never_stop_the_pass(monkeypatch) -> None:
    from music_history_cog.tidal_sync import TidalOutcome

    lists = _tidal_sheets(monkeypatch, 1, 2, 3, 4)
    td = MagicMock()
    td.owned_playlists.return_value = []
    # Every set but the oldest matches nothing: sets of dancers' names, say.
    monkeypatch.setattr(
        repair,
        "sync_set_to_tidal",
        lambda _td, name, *_a, **_k: TidalOutcome(
            True, filled=name.startswith("2026-10-01")
        ),
    )

    result = repair.repair_recent_sets(
        SimpleNamespace(), lists, sp=None, td=td, on=dt.date(2026, 10, 5)
    )

    assert result.unmatched == [
        "2026-10-04 Social",
        "2026-10-03 Social",
        "2026-10-02 Social",
    ]
    assert result.tidal_published == ["2026-10-01 Social"]
    assert result.pending == 0


# ── Sets with no songs ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    "rows",
    [[], [{"title": "", "artist": ""}], [{"title": "Adorn", "artist": ""}]],
    ids=["empty", "blank row", "no artist"],
)
def test_a_set_with_no_songs_is_owed_nothing(monkeypatch, rows) -> None:
    lists = _tidal_sheets(monkeypatch, 4)
    monkeypatch.setattr(repair, "read_tracks_from_sheet", lambda *_a, **_k: rows)
    monkeypatch.setattr(repair, "api_base_url", lambda: "https://api.test")
    client, spotify, tidal = MagicMock(), MagicMock(), MagicMock()
    monkeypatch.setattr(repair, "api_client", lambda: client)
    monkeypatch.setattr(repair, "sync_set_to_spotify", spotify)
    monkeypatch.setattr(repair, "sync_set_to_tidal", tidal)
    td = MagicMock()
    td.owned_playlists.return_value = []

    result = repair.repair_recent_sets(
        SimpleNamespace(), lists, sp=MagicMock(), td=td, on=dt.date(2026, 10, 5)
    )

    assert result == repair.RepairResult()
    client.ingest.assert_not_called()
    spotify.assert_not_called()
    tidal.assert_not_called()


def test_a_sheet_that_cannot_be_read_is_a_failure_not_an_empty_set(
    monkeypatch,
) -> None:
    lists = _tidal_sheets(monkeypatch, 4)

    def unreadable(*_a, **_k):
        raise RuntimeError("403")

    monkeypatch.setattr(repair, "read_tracks_from_sheet", unreadable)
    td = MagicMock()
    td.owned_playlists.return_value = []

    result = repair.repair_recent_sets(
        SimpleNamespace(), lists, sp=None, td=td, on=dt.date(2026, 10, 5)
    )

    assert result.failed == [("2026-10-04 Social", "tidal playlist: 403")]
    assert result.unmatched == []


# ── Spotify refusing the app ─────────────────────────────────────────────


def _limited(monkeypatch, *, from_call: int = 0) -> list[int]:
    """Spotify refuses the app from the ``from_call``-th check on."""
    checks = [0]

    def until():
        checks[0] += 1
        return 9e12 if checks[0] > from_call else None

    monkeypatch.setattr(repair, "rate_limited_until", until)
    return checks


def test_a_rate_limited_listing_is_not_a_failure(monkeypatch) -> None:
    lists = _old_and_new(monkeypatch)
    monkeypatch.setattr(repair.config, "SPOTIFY_BACKFILL_FROM", dt.date(1990, 1, 1))
    _limited(monkeypatch)
    sp = MagicMock()
    synced: list[str] = []
    refused = RuntimeError("Spotify rate limit while listing playlists")
    lists.service.fail("listing", refused)
    monkeypatch.setattr(
        repair, "sync_set_to_spotify", lambda _sp, name, *_a, **_k: synced.append(name)
    )

    result = repair.repair_recent_sets(
        SimpleNamespace(), lists, sp=sp, on=dt.date(2026, 10, 5)
    )

    assert synced == []
    assert result.failed == []
    assert result.published == []


def test_no_playlist_job_runs_while_rate_limited(monkeypatch) -> None:
    lists = _old_and_new(monkeypatch)
    monkeypatch.setattr(repair.config, "SPOTIFY_BACKFILL_FROM", dt.date(1990, 1, 1))
    _limited(monkeypatch)
    synced: list[str] = []
    monkeypatch.setattr(
        repair, "sync_set_to_spotify", lambda _sp, name, *_a, **_k: synced.append(name)
    )

    result = repair.repair_recent_sets(
        SimpleNamespace(), lists, sp=MagicMock(), on=dt.date(2026, 10, 5)
    )

    assert synced == []
    assert result.pending == 2
    assert result.failed == []


def test_a_limit_that_starts_mid_pass_leaves_the_rest_pending(monkeypatch) -> None:
    from music_history_cog.spotify_sync import SyncOutcome

    lists = _old_and_new(monkeypatch)
    monkeypatch.setattr(repair.config, "SPOTIFY_BACKFILL_FROM", dt.date(1990, 1, 1))
    # Free for the listing and the first job's start; refused after it.
    _limited(monkeypatch, from_call=1)
    synced: list[str] = []

    def fake_sync(_sp, name, *_a, **_k):
        synced.append(name)
        return SyncOutcome.failure(RuntimeError("Spotify rate limit"))

    monkeypatch.setattr(repair, "sync_set_to_spotify", fake_sync)

    result = repair.repair_recent_sets(
        SimpleNamespace(), lists, sp=MagicMock(), on=dt.date(2026, 10, 5)
    )

    assert synced == ["2026-10-04 Social"]
    assert result.failed == []
    assert result.pending == 2


def test_tidal_carries_on_while_spotify_is_rate_limited(monkeypatch) -> None:
    from music_history_cog.tidal_sync import TidalOutcome

    lists = _old_and_new(monkeypatch)
    monkeypatch.setattr(repair.config, "SPOTIFY_BACKFILL_FROM", dt.date(1990, 1, 1))
    monkeypatch.setattr(repair.config, "TIDAL_BACKFILL_FROM", dt.date(1990, 1, 1))
    _limited(monkeypatch)
    td = MagicMock()
    td.owned_playlists.return_value = []
    monkeypatch.setattr(
        repair,
        "sync_set_to_tidal",
        lambda _td, _name, *_a, **_k: TidalOutcome(True, created=True, filled=True),
    )

    result = repair.repair_recent_sets(
        SimpleNamespace(), lists, sp=MagicMock(), td=td, on=dt.date(2026, 10, 5)
    )

    assert result.tidal_published == ["2026-10-04 Social", "2018-05-01 Social"]
    assert result.failed == []


# ── Unfinished playlists ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("mark", "created"), [(UNFINISHED_NEW, True), (UNFINISHED_REFILL, False)]
)
def test_an_unfinished_playlist_is_owed_and_reported_once_filled(
    monkeypatch, mark, created
) -> None:
    from music_history_cog.spotify_sync import SyncOutcome

    lists = _old_and_new(monkeypatch)
    monkeypatch.setattr(repair.config, "SPOTIFY_BACKFILL_FROM", dt.date(1990, 1, 1))
    for playlist in (
        Playlist("a", "2026-10-04 Social", "Set history"),
        Playlist("b", "2018-05-01 Social", f"{mark} Set history"),
    ):
        lists.service.playlists[playlist.id] = playlist
    synced: list[str] = []
    monkeypatch.setattr(
        repair,
        "sync_set_to_spotify",
        lambda _sp, name, *_a, **_k: (
            synced.append(name) or SyncOutcome(True, created=created, filled=True)
        ),
    )

    result = repair.repair_recent_sets(
        SimpleNamespace(), lists, sp=MagicMock(), on=dt.date(2026, 10, 5)
    )

    assert synced == ["2018-05-01 Social"]
    assert result.published == ["2018-05-01 Social"]
    assert result.unmatched == []


def test_a_repaired_ingest_is_put_in_the_runs_sets(monkeypatch) -> None:
    lists = _old_and_new(monkeypatch)
    monkeypatch.setattr(repair, "api_base_url", lambda: "https://api.test")
    client = MagicMock()
    client.ingest.return_value = SimpleNamespace(
        set_id="00000000-0000-4000-8000-000000000009", tracks_created=1
    )
    monkeypatch.setattr(repair, "api_client", lambda: client)

    result = repair.repair_recent_sets(
        SimpleNamespace(), lists, sp=None, on=dt.date(2026, 10, 5)
    )

    assert result.ingested == ["2026-10-04 Social"]
    [item] = lists.recorded
    assert (item.source_file, item.venue, item.track_count) == (
        "2026-10-04 Social",
        "Social",
        1,
    )
