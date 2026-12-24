"""rematch: the daily second search for tracks Spotify did not match."""

from __future__ import annotations

import datetime as dt
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fakes import FakeLists, FakeService
from mini_app_polis.api.contract import SetListItem
from mini_app_polis.swingstation import SwingStationEvent

from music_history_cog import rematch
from music_history_cog.playlists import UNFINISHED_REFILL, Playlist
from music_history_cog.repair import SetSheet
from music_history_cog.spotify_sync import SyncOutcome

ZONE = rematch.ZoneInfo("America/Chicago")


def test_the_rematch_runs_in_its_hour(monkeypatch) -> None:
    monkeypatch.setattr(rematch.config, "REMATCH_HOUR", 4)
    assert rematch.rematch_due(dt.datetime(2026, 12, 16, 4, 30, tzinfo=ZONE))
    assert not rematch.rematch_due(dt.datetime(2026, 12, 16, 5, 0, tzinfo=ZONE))


def _sheet(day: int) -> SetSheet:
    date = dt.date(2026, 12, day)
    return SetSheet(f"sheet-{day}", f"{date} TC Rebels", date, "TC Rebels")


@pytest.fixture
def world(monkeypatch):
    sheets = [_sheet(12), _sheet(5)]
    tracks = [
        {"artist": "Bruno Mars", "title": "Leave The Door Open", "play_time": "21:00"},
        {"artist": "Miguel", "title": "Adorn"},
        {"title": "no artist"},
    ]
    held = {
        sheets[0].name: SetListItem(
            id=uuid.uuid4(),
            set_date=sheets[0].set_date,
            year=2026,
            venue="TC Rebels",
            source_file=sheets[0].name,
            swingstation_set_id="ss-1",
            start_time=dt.time(20, 0),
        ),
    }
    monkeypatch.setattr(rematch, "read_tracks_from_sheet", lambda *_a: tracks)
    monkeypatch.setattr(rematch, "shared_deadline_passed", lambda: False)
    refills: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(
        rematch,
        "create_spotify_playlist_for_file",
        lambda _playlists, name, uris: (
            refills.append((name, uris)) or SyncOutcome(True)
        ),
    )
    sp = MagicMock()
    service = FakeService(*(Playlist(f"pl-{s.name[8:10]}", s.name) for s in sheets))
    sp.search_track.side_effect = lambda artist, _title: f"spotify:track:{artist[:5]}"
    sp.playlist_track_uris.return_value = ["spotify:track:Bruno"]
    ss = MagicMock()
    ss.events.return_value = [
        SwingStationEvent("e1", "TC Rebels", "local event", "Saint Paul", "US")
    ]
    lists = FakeLists(sheets, held=held, spotify=service)
    return SimpleNamespace(sheets=sheets, sp=sp, ss=ss, refills=refills, lists=lists)


def test_a_set_that_gains_tracks_is_refilled_and_republished(world) -> None:
    result = rematch.rematch_sets(
        SimpleNamespace(),
        world.lists,
        sp=world.sp,
        ss=world.ss,
        on=dt.date(2026, 12, 15),
    )

    found = ["spotify:track:Bruno", "spotify:track:Migue"]
    assert world.refills == [
        (world.sheets[0].name, found),
        (world.sheets[1].name, found),
    ]
    assert result.refilled == [world.sheets[0].name, world.sheets[1].name]
    # Only the set already on SwingStation is republished.
    assert result.republished == [world.sheets[0].name]
    dry, real = world.ss.publish_social.call_args_list
    assert dry.kwargs == {"replace": True, "dry_run": True}
    assert real.kwargs == {"replace": True}
    social = real.args[0]
    assert (social.event_id, social.start_time) == ("e1", dt.time(20, 0))
    assert social.spotify_url == "https://open.spotify.com/playlist/pl-12"


def test_a_set_with_nothing_new_is_left_alone(world) -> None:
    world.sp.playlist_track_uris.return_value = [
        "spotify:track:Bruno",
        "spotify:track:Migue",
    ]
    result = rematch.rematch_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss
    )
    assert (result.refilled, world.refills) == ([], [])
    world.ss.publish_social.assert_not_called()


def test_without_swingstation_only_playlists_are_refilled(world) -> None:
    result = rematch.rematch_sets(SimpleNamespace(), world.lists, sp=world.sp, ss=None)
    assert len(result.refilled) == 2 and result.republished == []


def test_a_missing_or_unfinished_playlist_is_left_to_the_repair_pass(world) -> None:
    playlists = world.lists.service.playlists
    del playlists["pl-12"]
    playlists["pl-05"] = Playlist("pl-05", world.sheets[1].name, UNFINISHED_REFILL)
    result = rematch.rematch_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss
    )
    assert result == rematch.RematchResult()


def test_the_cap_limits_the_sets_searched_and_the_next_day_goes_on(
    world, monkeypatch
) -> None:
    monkeypatch.setattr(rematch.config, "REMATCH_MAX_PER_RUN", 1)
    searched = [
        rematch.rematch_sets(
            SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss, on=day
        ).refilled
        for day in (dt.date(2026, 12, 15), dt.date(2026, 12, 16))
    ]
    assert sorted(searched) == sorted([s.name] for s in world.sheets)


DAY = dt.date(2026, 12, 20)


def test_every_set_has_its_turn_over_several_days() -> None:
    sheets = [_sheet(day) for day in range(12, 0, -1)]
    days = [rematch.sets_for(DAY + dt.timedelta(n), sheets, 5) for n in range(3)]

    assert [len(day) for day in days] == [5, 5, 5]
    assert {s.name for day in days for s in day} == {s.name for s in sheets}
    # Then round again.
    assert rematch.sets_for(DAY + dt.timedelta(3), sheets, 5) == days[0]


def test_no_more_sets_than_the_limit_are_all_searched_every_day() -> None:
    sheets = [_sheet(day) for day in range(5, 0, -1)]
    for n in range(4):
        assert rematch.sets_for(DAY + dt.timedelta(n), sheets, 5) == sheets
    assert rematch.sets_for(DAY, sheets, 0) == []


@pytest.mark.parametrize("first", range(3))
def test_a_new_set_arriving_leaves_none_out(first: int) -> None:
    """Whichever lot the round starts on, and whichever day the set arrives."""
    old = [_sheet(day) for day in range(12, 0, -1)]
    new = _sheet(13)
    for arrives in range(1, 4):
        turns = [
            rematch.sets_for(
                DAY + dt.timedelta(first + n), [new, *old] if n >= arrives else old, 5
            )
            for n in range(6)
        ]
        # A round and a day at most between a set's turns, the new one's too.
        assert {s.name for t in turns[:4] for s in t} >= {s.name for s in old}
        assert new in [s for t in turns[arrives : arrives + 3] for s in t]


def test_the_deadline_stops_the_pass(world, monkeypatch) -> None:
    monkeypatch.setattr(rematch, "shared_deadline_passed", lambda: True)
    result = rematch.rematch_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss
    )
    assert result == rematch.RematchResult()


def test_failures_are_named(world, monkeypatch) -> None:
    monkeypatch.setattr(
        rematch,
        "create_spotify_playlist_for_file",
        lambda *_a: SyncOutcome(False, "refused"),
    )
    result = rematch.rematch_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss
    )
    assert result.failed == [
        (world.sheets[0].name, "refill: refused"),
        (world.sheets[1].name, "refill: refused"),
    ]


def test_a_republish_without_an_event_is_a_failure(world) -> None:
    world.ss.events.return_value = []
    result = rematch.rematch_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss
    )
    assert result.failed == [
        (world.sheets[0].name, "republish: venue TC Rebels has no event")
    ]


def test_a_refused_republish_is_a_named_failure(world) -> None:
    world.ss.publish_social.side_effect = RuntimeError("spotify_unreadable")
    result = rematch.rematch_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss
    )
    assert result.failed == [(world.sheets[0].name, "RuntimeError: spotify_unreadable")]
    assert result.refilled == [world.sheets[0].name, world.sheets[1].name]


def test_a_listing_failure_does_nothing(world) -> None:
    world.lists.error = RuntimeError("drive down")
    result = rematch.rematch_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss
    )
    assert result.failed == [("rematch", "listing: drive down")]
