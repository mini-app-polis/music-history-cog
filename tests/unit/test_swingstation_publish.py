"""swingstation_publish: start times, events, and the publishing pass."""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fakes import FakeLists, FakeService
from mini_app_polis.api.contract import SetListItem
from mini_app_polis.google.calendar import CalendarEvent
from mini_app_polis.swingstation import (
    NewEvent,
    PublishedSet,
    SwingStationDailyLimit,
    SwingStationError,
    SwingStationEvent,
    UploadResult,
)

from music_history_cog import swingstation_publish as sp_mod
from music_history_cog.playlists import UNFINISHED_REFILL, Playlist
from music_history_cog.repair import SetSheet
from music_history_cog.spotify_sync import DEFAULT_PLAYLIST_DESCRIPTION

DAY = dt.date(2026, 12, 12)
ZONE = sp_mod.ZoneInfo("America/Chicago")


def _at(hour: int, minute: int = 0) -> dt.datetime:
    return dt.datetime.combine(DAY, dt.time(hour, minute), ZONE)


def _event(start: dt.datetime, end: dt.datetime, *, all_day: bool = False):
    return CalendarEvent(id="e", summary="x", start=start, end=end, all_day=all_day)


def _tracks(*times: str) -> list[dict]:
    return [
        {"play_order": i, "title": f"Song {i}", "artist": "A", "play_time": t}
        for i, t in enumerate(times, start=1)
    ]


# ── start time ────────────────────────────────────────────────────────────


def test_the_held_start_time_wins() -> None:
    assert sp_mod.start_time(dt.time(19, 0), None, DAY, _tracks("20:31")) == dt.time(19)


def test_the_overlapping_calendar_event_gives_the_start() -> None:
    calendar = MagicMock()
    calendar.list_events.return_value = [
        _all_day(12, 13, None),
        _event(_at(14), _at(16)),  # no overlap
        _event(_at(20), _at(23)),
    ]
    tracks = _tracks("20:31:00", "21:15:00", "22:40:00")

    assert sp_mod.start_time(None, calendar, DAY, tracks) == dt.time(20, 0)


def test_with_two_overlapping_events_the_bigger_overlap_wins() -> None:
    calendar = MagicMock()
    calendar.list_events.return_value = [
        _event(_at(18), _at(20, 45)),
        _event(_at(20, 45), _at(23)),
    ]
    tracks = _tracks("20:30:00", "22:30:00")
    assert sp_mod.start_time(None, calendar, DAY, tracks) == dt.time(20, 45)


def test_no_event_falls_back_to_the_first_track_then_17() -> None:
    calendar = MagicMock()
    calendar.list_events.return_value = []
    assert sp_mod.start_time(None, calendar, DAY, _tracks("20:31:42")) == dt.time(
        20, 31
    )
    assert sp_mod.start_time(None, None, DAY, _tracks("")) == dt.time(17, 0)


def test_a_calendar_that_fails_is_one_source_lost() -> None:
    calendar = MagicMock()
    calendar.list_events.side_effect = RuntimeError("down")
    assert sp_mod.start_time(None, calendar, DAY, _tracks("21:00")) == dt.time(21)


def _located(start: dt.datetime, end: dt.datetime, location: str | None):
    return CalendarEvent(
        id="l",
        summary="Deejaying",
        start=start,
        end=end,
        all_day=False,
        location=location,
    )


SITN = "1850 Iglehart Ave, St Paul, MN 55104, USA"


def test_without_play_times_the_days_dj_booking_gives_the_start() -> None:
    calendar = MagicMock()
    calendar.list_events.return_value = [
        _event(_at(10), _at(10, 30)),  # teaching
        _located(_at(10, 30), _at(13), SITN),
    ]
    assert sp_mod.start_time(None, calendar, DAY, _tracks("", "")) == dt.time(10, 30)


def test_without_play_times_several_bookings_start_at_the_first() -> None:
    calendar = MagicMock()
    calendar.list_events.return_value = [
        _located(_at(22), _at(23, 59), None),
        _located(_at(11), _at(11, 30), None),
    ]
    assert sp_mod.start_time(None, calendar, DAY, _tracks("")) == dt.time(11, 0)


EASTERN = sp_mod.ZoneInfo("America/New_York")
NEXT = DAY + dt.timedelta(days=1)


def _late_night(note: str | None = "3am-6am", owner: dt.date = DAY) -> CalendarEvent:
    """A 3 AM slot in New York, booked from 11:59 PM on the day that owns it."""
    return CalendarEvent(
        id="n",
        summary="Deejaying",
        start=dt.datetime.combine(owner, dt.time(23, 59), EASTERN),
        end=dt.datetime.combine(owner + dt.timedelta(days=1), dt.time(6), EASTERN),
        all_day=False,
        location="31 Hampshire St, Mansfield, MA 02048, USA",
        description=note,
    )


def _in_new_york() -> MagicMock:
    places = MagicMock()
    places.address.return_value = SimpleNamespace(
        city="Mansfield", region="MA", country="US", time_zone="America/New_York"
    )
    return places


def _start(events: list, *times: str) -> dt.time:
    calendar = MagicMock()
    calendar.list_events.return_value = events
    return sp_mod.start_time(
        None, calendar, DAY, _tracks(*(times or ("",))), places=_in_new_york()
    )


def test_a_time_before_six_is_the_next_morning() -> None:
    assert sp_mod.played_on(DAY, dt.time(3, 5)) == NEXT
    assert sp_mod.played_on(DAY, dt.time(5, 59)) == NEXT
    assert sp_mod.played_on(DAY, dt.time(6)) == DAY
    assert sp_mod.played_on(DAY, dt.time(23, 59)) == DAY


def test_a_sets_day_runs_from_six_to_six() -> None:
    calendar = MagicMock()
    calendar.list_events.return_value = []
    sp_mod.calendar_start(calendar, DAY, [])
    opens, closes = calendar.list_events.call_args.args
    assert (opens, closes) == (_at(6), _at(6) + dt.timedelta(days=1))


def test_a_late_night_set_starts_at_its_first_track() -> None:
    # Tracks are timed in Central: 2:05 there is 3:05 at the venue.
    assert _start([_late_night()], "02:05:00", "03:14:00") == dt.time(3, 5)


@pytest.mark.parametrize(
    ("note", "start"),
    [
        ("3am-6am", dt.time(3)),
        ("130am-330am", dt.time(1, 30)),
        ("1:30 AM - 3:30 AM", dt.time(1, 30)),
        ("1230am-2am", dt.time(0, 30)),
        ("12am-2am", dt.time(0)),
        ("JnJ Finals", dt.time(23, 59)),
        ("99am-6am", dt.time(23, 59)),
        (None, dt.time(23, 59)),
    ],
)
def test_without_play_times_a_late_night_set_starts_at_its_noted_hours(
    note, start
) -> None:
    assert _start([_late_night(note)]) == start


def _booking_start(caplog, booking: CalendarEvent) -> dt.time | None:
    calendar = MagicMock()
    calendar.list_events.return_value = [booking]
    caplog.set_level(logging.INFO)
    return sp_mod.calendar_start(calendar, DAY, [], places=_in_new_york())


def test_a_booking_on_another_date_is_logged_as_skipped(caplog) -> None:
    assert _booking_start(caplog, _late_night(owner=DAY - dt.timedelta(days=1))) is None
    assert "skipped" in caplog.text
    assert "Deejaying" in caplog.text
    assert str(DAY) in caplog.text
    assert str(DAY - dt.timedelta(days=1)) in caplog.text


def test_a_matching_booking_is_not_logged_as_skipped(caplog) -> None:
    assert _booking_start(caplog, _late_night("3am-6am")) == dt.time(3)
    assert "skipped" not in caplog.text


def test_an_evening_booking_ignores_a_description_that_looks_like_hours() -> None:
    evening = CalendarEvent(
        id="e",
        summary="Deejaying",
        start=dt.datetime.combine(DAY, dt.time(20), EASTERN),
        end=dt.datetime.combine(DAY, dt.time(23), EASTERN),
        all_day=False,
        location="31 Hampshire St, Mansfield, MA 02048, USA",
        description="1am-2am",
    )
    assert _start([evening]) == dt.time(20)


def test_the_day_before_owns_its_late_night_booking() -> None:
    theirs = _late_night(owner=DAY - dt.timedelta(days=1))
    assert _start([theirs]) == dt.time(17)
    ours = _located(
        dt.datetime.combine(DAY, dt.time(20), EASTERN),
        dt.datetime.combine(DAY, dt.time(23), EASTERN),
        None,
    )
    assert _start([theirs, ours]) == dt.time(20)


def test_an_evening_set_that_ends_after_midnight_keeps_its_start() -> None:
    evening = _located(_at(20), _at(23, 59), None)
    calendar = MagicMock()
    calendar.list_events.return_value = [evening]
    tracks = _tracks("20:10:00", "23:30:00", "01:09:00")
    assert sp_mod.start_time(None, calendar, DAY, tracks) == dt.time(20)


def test_the_next_days_all_day_event_does_not_place_the_set() -> None:
    calendar = MagicMock()
    calendar.list_events.return_value = [_all_day(13, 14, MORRISTOWN)]
    assert sp_mod.calendar_place(calendar, DAY, []) is None


def test_without_play_times_and_no_booking_the_start_is_17() -> None:
    calendar = MagicMock()
    teaching = CalendarEvent(
        id="t",
        summary="Teaching",
        start=_at(20),
        end=_at(21),
        all_day=False,
        location=SITN,
    )
    calendar.list_events.return_value = [teaching]
    assert sp_mod.start_time(None, calendar, DAY, _tracks("")) == dt.time(17, 0)


# ── event ─────────────────────────────────────────────────────────────────


def test_the_venue_is_the_event(monkeypatch) -> None:
    events = [SwingStationEvent("e1", "TC Rebels", "local event", "Saint Paul", "US")]
    monkeypatch.setattr(
        sp_mod.config,
        "SWINGSTATION_NEW_EVENTS",
        {"New Social": {"city": "Minneapolis"}},
    )

    assert sp_mod.event_for(" tc rebels", events) == ("e1", None)
    assert sp_mod.event_for("TCRebels", events) == ("e1", None)
    assert sp_mod.event_for("T.C. Rebels!", events) == ("e1", None)
    assert sp_mod.event_for("New Social", events) == (
        None,
        NewEvent("New Social", "Minneapolis", "US", "local event"),
    )
    assert sp_mod.event_for("Nowhere", events) == (None, None)


# ── the calendar's place ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("location", "city"),
    [
        (
            "Hyatt Regency Morristown\n3 Speedwell Avenue\nMorristown, NJ, USA 08901",
            "Morristown",
        ),
        (
            "Los Angeles Marriott Burbank Airport\n2500 Hollywood Way\n"
            "Burbank, California 91505 USA",
            "Burbank",
        ),
        ("Hyatt Regency, 3 Speedwell Ave, Morristown, NJ 07960, USA", "Morristown"),
        ("Saint Paul, MN", "Saint Paul"),
        ("Hotel, 1 Main St, New York, New York 10001, USA", "New York"),
        ("Hyatt Regency Dulles", None),
        ("1 Front St, Toronto, ON, Canada", None),
        ("", None),
        (None, None),
    ],
)
def test_city_from_location(location, city) -> None:
    assert sp_mod.city_from_location(location) == city


MORRISTOWN = "Hyatt Regency Morristown\n3 Speedwell Avenue\nMorristown, NJ, USA 08901"


def _all_day(first: int, last: int, location: str | None) -> CalendarEvent:
    return CalendarEvent(
        id="w",
        summary="Staff - Weekend",
        start=dt.date(2026, 12, first),
        end=dt.date(2026, 12, last),
        all_day=True,
        location=location,
    )


def test_a_weekend_all_day_event_places_a_convention() -> None:
    calendar = MagicMock()
    calendar.list_events.return_value = [
        _all_day(11, 14, MORRISTOWN),
        _event(_at(20), _at(23)),  # the set's own block, with no address
    ]
    assert sp_mod.calendar_place(calendar, DAY, [dt.time(21)]) == {
        "city": "Morristown",
        "country": "US",
        "type": "convention",
    }


def test_a_timed_event_with_an_address_places_a_local_event() -> None:
    calendar = MagicMock()
    timed = CalendarEvent(
        id="t",
        summary="Deejaying",
        start=_at(20),
        end=_at(23),
        all_day=False,
        location="Cowboy Jack's, 1 Main St, Saint Paul, MN 55101, USA",
    )
    calendar.list_events.return_value = [_all_day(11, 14, MORRISTOWN), timed]
    assert sp_mod.calendar_place(calendar, DAY, [dt.time(21)]) == {
        "city": "Saint Paul",
        "country": "US",
        "type": "local event",
    }


def test_a_one_day_all_day_event_is_a_local_event() -> None:
    calendar = MagicMock()
    calendar.list_events.return_value = [_all_day(12, 13, MORRISTOWN)]
    assert sp_mod.calendar_place(calendar, DAY, [])["type"] == "local event"


def test_no_event_with_a_placeable_location_places_nothing() -> None:
    calendar = MagicMock()
    calendar.list_events.return_value = [_all_day(11, 14, "Hyatt Regency Dulles")]
    assert sp_mod.calendar_place(calendar, DAY, [dt.time(21)]) is None
    assert sp_mod.calendar_place(None, DAY, [dt.time(21)]) is None


def test_without_play_times_the_days_one_located_event_places_the_set() -> None:
    calendar = MagicMock()
    calendar.list_events.return_value = [
        _event(_at(20), _at(20, 30)),  # teaching: no location
        _located(_at(20, 30), _at(23), SITN),
    ]
    assert sp_mod.calendar_place(calendar, DAY, []) == {
        "city": "St Paul",
        "country": "US",
        "type": "local event",
    }


def test_without_play_times_the_first_placeable_booking_places_the_set() -> None:
    calendar = MagicMock()
    calendar.list_events.return_value = [
        _located(_at(11), _at(11, 30), "Hyatt Regency Dulles"),  # no lookup here
        _located(_at(22), _at(23, 59), MORRISTOWN),
    ]
    assert sp_mod.calendar_place(calendar, DAY, [])["city"] == "Morristown"


def test_without_play_times_a_located_event_that_is_not_a_booking_is_not_used() -> None:
    calendar = MagicMock()
    teaching = CalendarEvent(
        id="t",
        summary="Teaching",
        start=_at(20),
        end=_at(21),
        all_day=False,
        location=SITN,
    )
    calendar.list_events.return_value = [teaching]
    assert sp_mod.calendar_place(calendar, DAY, []) is None


def test_without_play_times_a_convention_still_places_by_its_all_day_event() -> None:
    calendar = MagicMock()
    calendar.list_events.return_value = [
        _all_day(11, 14, MORRISTOWN),
        _event(_at(20), _at(23)),  # the set's own block, with no address
    ]
    assert sp_mod.calendar_place(calendar, DAY, [])["type"] == "convention"


def test_without_play_times_a_named_venue_is_looked_up() -> None:
    from mini_app_polis.google.places import PlaceAddress

    calendar = MagicMock()
    calendar.list_events.return_value = [
        _located(_at(20, 30), _at(23), "The Historic Triune Masonic Temple")
    ]
    places = _Places(
        {"The Historic Triune Masonic Temple": PlaceAddress("Saint Paul", "MN", "US")}
    )
    assert sp_mod.calendar_place(calendar, DAY, [], places=places, cache={}) == {
        "city": "Saint Paul",
        "country": "US",
        "type": "local event",
    }


# ── the pass ──────────────────────────────────────────────────────────────


def _sheet(day: int, venue: str = "TC Rebels") -> SetSheet:
    date = dt.date(2026, 12, day)
    return SetSheet(f"sheet-{day}", f"{date} {venue}", date, venue)


def _held(sheet: SetSheet, **fields) -> SetListItem:
    return SetListItem(
        id=uuid.uuid4(),
        set_date=sheet.set_date,
        year=sheet.set_date.year,
        venue=sheet.venue,
        source_file=sheet.name,
        **fields,
    )


@pytest.fixture
def world(monkeypatch):
    """Two sets owed (newest first), one already published."""
    sheets = [_sheet(12), _sheet(5), _sheet(1)]
    held = {
        sheets[0].name: _held(sheets[0]),
        sheets[1].name: _held(sheets[1], start_time=dt.time(19, 30)),
        sheets[2].name: _held(sheets[2], swingstation_set_id="done"),
    }
    api = MagicMock()
    monkeypatch.setattr(sp_mod, "api_client", lambda: api)
    monkeypatch.setattr(sp_mod, "read_tracks_from_sheet", lambda *_a: _tracks("21:00"))
    monkeypatch.setattr(sp_mod, "shared_deadline_passed", lambda: False)
    service = FakeService(
        *(Playlist(f"pl-{s.name[:10]}", s.name, "old link") for s in sheets)
    )
    ss = MagicMock()
    ss.events.return_value = [
        SwingStationEvent("e1", "TC Rebels", "local event", "Saint Paul", "US")
    ]
    ss.publish_social.return_value = UploadResult(
        event_id="e1", event_new=False, sets=[PublishedSet("s1", "https://ss/s1", 2)]
    )
    lists = FakeLists(sheets, held=held, spotify=service)
    return SimpleNamespace(
        sheets=sheets, held=held, api=api, sp=MagicMock(), ss=ss, lists=lists
    )


def test_owed_sets_are_published_newest_first_and_recorded(world) -> None:
    result = sp_mod.publish_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss, calendar=None
    )

    assert result.published == [world.sheets[0].name, world.sheets[1].name]
    dry_runs = [
        c for c in world.ss.publish_social.call_args_list if c.kwargs.get("dry_run")
    ]
    assert len(dry_runs) == 2
    first = world.ss.publish_social.call_args_list[1].args[0]
    assert first.spotify_url == "https://open.spotify.com/playlist/pl-2026-12-12"
    assert (first.event_id, first.start_time) == ("e1", dt.time(21))
    second = world.ss.publish_social.call_args_list[3].args[0]
    assert second.start_time == dt.time(19, 30)  # the held time wins
    set_id, publishing = world.api.record_set_publishing.call_args_list[0].args
    assert set_id == world.held[world.sheets[0].name].id
    assert (publishing.swingstation_set_id, publishing.swingstation_url) == (
        "s1",
        "https://ss/s1",
    )
    assert world.lists.service.steps == [
        ("describe", f"pl-{sheet.name[:10]}", DEFAULT_PLAYLIST_DESCRIPTION)
        for sheet in world.sheets[:2]
    ]
    # A later step in the run sees what was recorded.
    assert world.lists.recorded == [world.api.record_set_publishing.return_value] * 2


def test_the_cap_leaves_the_rest_pending(world, monkeypatch) -> None:
    monkeypatch.setattr(sp_mod.config, "SWINGSTATION_MAX_PER_RUN", 1)
    result = sp_mod.publish_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss, calendar=None
    )
    assert (result.published, result.pending) == ([world.sheets[0].name], 1)


def test_the_daily_limit_stops_the_pass(world) -> None:
    world.ss.publish_social.side_effect = [
        UploadResult(event_id="e1", event_new=False, sets=[]),
        SwingStationDailyLimit(429, "daily_limit", "", {}),
    ]
    result = sp_mod.publish_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss, calendar=None
    )

    assert result.daily_limit
    assert (result.published, result.pending) == ([], 2)


def test_an_unmapped_venue_is_skipped_and_named(world) -> None:
    world.ss.events.return_value = []
    result = sp_mod.publish_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss, calendar=None
    )
    assert result.unmapped == [
        (world.sheets[0].name, "TC Rebels"),
        (world.sheets[1].name, "TC Rebels"),
    ]
    world.ss.publish_social.assert_not_called()


def test_a_new_event_is_used_by_the_next_set_at_that_venue(world, monkeypatch) -> None:
    world.ss.events.return_value = []
    monkeypatch.setattr(
        sp_mod.config, "SWINGSTATION_NEW_EVENTS", {"TC Rebels": {"city": "Saint Paul"}}
    )
    world.ss.publish_social.return_value = UploadResult(
        event_id="new-e", event_new=True, sets=[PublishedSet("s1", "u", 1)]
    )

    sp_mod.publish_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss, calendar=None
    )

    first = world.ss.publish_social.call_args_list[1].args[0]
    second = world.ss.publish_social.call_args_list[3].args[0]
    assert first.new_event is not None and first.event_id is None
    assert (second.event_id, second.new_event) == ("new-e", None)


def test_a_missing_playlist_is_rebuilt_without_the_radio(world, monkeypatch) -> None:
    built: list[tuple] = []
    service = world.lists.service
    del service.playlists["pl-2026-12-12"]
    monkeypatch.setattr(sp_mod.config, "SWINGSTATION_MAX_PER_RUN", 1)

    def rebuild(_sp, name, _tracks, *, playlists, feed_radio):
        built.append((name, feed_radio))
        playlists.fill(name, ["u1"], DEFAULT_PLAYLIST_DESCRIPTION)

    monkeypatch.setattr(sp_mod, "sync_set_to_spotify", rebuild)

    result = sp_mod.publish_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss, calendar=None
    )

    assert built == [(world.sheets[0].name, False)]
    assert result.published == [world.sheets[0].name]
    # Its description is already the current one.
    assert [step[0] for step in service.steps] == ["create", "add", "describe"]


def test_a_set_with_no_playlist_is_skipped_without_taking_a_slot(
    world, monkeypatch
) -> None:
    # Spotify matches none of the newest set's tracks; the next one has one.
    del world.lists.service.playlists["pl-2026-12-12"]
    monkeypatch.setattr(sp_mod.config, "SWINGSTATION_MAX_PER_RUN", 1)
    monkeypatch.setattr(sp_mod, "sync_set_to_spotify", lambda *_a, **_k: None)

    result = sp_mod.publish_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss, calendar=None
    )

    assert result.no_playlist == [world.sheets[0].name]
    assert result.failed == []
    assert result.published == [world.sheets[1].name]
    assert result.pending == 0


def test_a_refused_upload_is_a_named_failure(world) -> None:
    world.ss.publish_social.side_effect = RuntimeError("spotify_unreadable")
    result = sp_mod.publish_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss, calendar=None
    )
    assert [name for name, _ in result.failed] == [
        world.sheets[0].name,
        world.sheets[1].name,
    ]
    world.api.record_set_publishing.assert_not_called()


@pytest.mark.parametrize(
    ("status", "code", "published"),
    [(409, "event_exists", 1), (429, "rate_limited", 0), (500, "unknown", 0)],
)
def test_only_a_set_swingstation_refuses_gives_its_slot_back(
    world, monkeypatch, status, code, published
) -> None:
    monkeypatch.setattr(sp_mod.config, "SWINGSTATION_MAX_PER_RUN", 1)
    publish = world.ss.publish_social.side_effect
    returned = world.ss.publish_social.return_value
    calls: list[int] = []

    def first_fails(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise SwingStationError(status, code, "", {})
        return publish(*args, **kwargs) if callable(publish) else returned

    world.ss.publish_social.side_effect = first_fails
    result = sp_mod.publish_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss, calendar=None
    )
    assert [name for name, _ in result.failed] == [world.sheets[0].name]
    assert result.published == [s.name for s in world.sheets[1:2]][:published]


def test_a_listing_failure_publishes_nothing(world) -> None:
    world.ss.events.side_effect = RuntimeError("down")
    result = sp_mod.publish_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss, calendar=None
    )
    assert result.failed == [("swingstation", "listing: down")]


def test_the_deadline_leaves_the_rest_pending(world, monkeypatch) -> None:
    monkeypatch.setattr(sp_mod, "shared_deadline_passed", lambda: True)
    result = sp_mod.publish_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss, calendar=None
    )
    assert (result.published, result.pending) == ([], 2)


def test_an_unfinished_playlist_is_not_published_and_keeps_its_mark(
    world, monkeypatch
) -> None:
    monkeypatch.setattr(sp_mod.config, "SWINGSTATION_MAX_PER_RUN", 1)
    unfinished = f"{UNFINISHED_REFILL} {DEFAULT_PLAYLIST_DESCRIPTION}"
    service = world.lists.service
    service.playlists["pl-2026-12-12"] = Playlist(
        "pl-2026-12-12", world.sheets[0].name, unfinished
    )

    result = sp_mod.publish_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss, calendar=None
    )

    # It waits, and the slot it did not take goes to the next set.
    assert result.published == [world.sheets[1].name]
    assert (result.pending, result.failed) == (1, [])
    assert service.playlists["pl-2026-12-12"].description == unfinished


# ── stats ─────────────────────────────────────────────────────────────────


def test_a_reading_keeps_totals_sets_and_top_songs_only() -> None:
    reading = sp_mod.stats_reading(
        {
            "dj": "x",
            "totals": {"plays": 5, "listening_minutes": 2.5, "unknown": 1},
            "sets": [
                {"id": "s1", "event": {"id": "e"}, "plays": 5},
                {"title": "no id"},
            ],
            "top_songs": [{"song_id": "t", "title": "Adorn"}, {"song_id": "u"}],
            "audience": {},
        }
    )
    assert reading.totals.plays == 5 and reading.totals.listening_minutes == 2.5
    assert [s.id for s in reading.sets] == ["s1"]
    assert [s.song_id for s in reading.top_songs] == ["t"]


def _api_with_latest(monkeypatch, latest):
    client = MagicMock()
    if isinstance(latest, Exception):
        client.get_swingstation_stats.side_effect = latest
    else:
        client.get_swingstation_stats.return_value = SimpleNamespace(captured_at=latest)
    monkeypatch.setattr(sp_mod, "api_client", lambda: client)
    return client


def test_stats_are_due_with_none_stored_or_an_old_reading(monkeypatch) -> None:
    from mini_app_polis.api import KaianoApiError

    now = dt.datetime(2026, 12, 16, 12, tzinfo=dt.UTC)
    _api_with_latest(monkeypatch, KaianoApiError(404, "none", "/v1/swingstation/stats"))
    assert sp_mod.stats_due(now)
    _api_with_latest(monkeypatch, now - dt.timedelta(hours=7))
    assert sp_mod.stats_due(now)
    _api_with_latest(monkeypatch, now - dt.timedelta(hours=1))
    assert not sp_mod.stats_due(now)
    _api_with_latest(monkeypatch, KaianoApiError(500, "down", "/v1/swingstation/stats"))
    with pytest.raises(KaianoApiError):
        sp_mod.stats_due(now)


def test_pull_stats_stores_a_reading_only_when_due(monkeypatch) -> None:
    client = _api_with_latest(monkeypatch, dt.datetime.now(dt.UTC))
    ss = MagicMock()
    assert sp_mod.pull_stats(ss) is None
    ss.stats.assert_not_called()

    client.get_swingstation_stats.return_value = SimpleNamespace(
        captured_at=dt.datetime.now(dt.UTC) - dt.timedelta(days=1)
    )
    ss.stats.return_value = {"totals": {"plays": 3}}
    totals = sp_mod.pull_stats(ss)
    assert totals is not None and totals.plays == 3
    client.ingest_swingstation_stats.assert_called_once()


def test_a_new_venue_is_placed_from_the_calendar(world) -> None:
    world.ss.events.return_value = []
    calendar = MagicMock()
    calendar.list_events.return_value = [_all_day(1, 14, MORRISTOWN)]

    result = sp_mod.publish_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss, calendar=calendar
    )

    first = world.ss.publish_social.call_args_list[1].args[0]
    assert first.new_event == NewEvent("TC Rebels", "Morristown", "US", "convention")
    assert result.unmapped == []


def test_an_unplaced_venue_does_not_take_a_slot(world, monkeypatch) -> None:
    monkeypatch.setattr(sp_mod.config, "SWINGSTATION_MAX_PER_RUN", 1)
    world.sheets[0] = _sheet(12, "Nowhere")
    world.held[world.sheets[0].name] = _held(world.sheets[0])

    result = sp_mod.publish_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss, calendar=None
    )

    assert result.unmapped == [(world.sheets[0].name, "Nowhere")]
    assert result.published == [world.sheets[1].name]
    assert result.pending == 0


def test_unmapped_sets_never_stop_the_pass(world) -> None:
    # Twelve sets whose venues cannot be placed come first, newest first;
    # the set after them still publishes.
    unplaced = [_sheet(day, f"Nowhere {day}") for day in range(13, 25)]
    world.sheets[:0] = unplaced
    for sheet in unplaced:
        world.held[sheet.name] = _held(sheet)

    result = sp_mod.publish_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss, calendar=None
    )

    assert len(result.unmapped) == 12
    assert world.sheets[12].name in result.published


class _Places:
    """A Places lookup that answers from a table and counts its calls."""

    def __init__(self, table: dict) -> None:
        self.table = table
        self.asked: list[str] = []

    def address(self, query: str):
        self.asked.append(query)
        answer = self.table[query]
        if isinstance(answer, Exception):
            raise answer
        return answer


def test_a_place_name_is_looked_up_once_a_run() -> None:
    from mini_app_polis.google.places import PlaceAddress

    places = _Places({"Hyatt Regency Dulles": PlaceAddress("Herndon", "VA", "US")})
    cache: dict = {}
    for _ in range(2):
        assert sp_mod.place_of(" Hyatt Regency Dulles", places, cache) == (
            "Herndon",
            "US",
        )
    assert places.asked == ["Hyatt Regency Dulles"]


def test_an_address_is_read_without_a_lookup() -> None:
    places = _Places({})
    assert sp_mod.place_of(MORRISTOWN, places, {}) == ("Morristown", "US")
    assert places.asked == []


def test_a_failed_or_empty_lookup_is_no_place() -> None:
    places = _Places({"Nowhere": None, "Down": RuntimeError("403")})
    assert sp_mod.place_of("Nowhere", places, {}) is None
    assert sp_mod.place_of("Down", places, {}) is None
    assert sp_mod.place_of("Hyatt", None, {}) is None
    assert sp_mod.place_of("  ", places, {}) is None


def test_a_weekend_at_a_named_hotel_is_placed_by_lookup() -> None:
    from mini_app_polis.google.places import PlaceAddress

    calendar = MagicMock()
    calendar.list_events.return_value = [_all_day(11, 14, "Hyatt Regency Dulles")]
    places = _Places({"Hyatt Regency Dulles": PlaceAddress("Herndon", "VA", "US")})
    assert sp_mod.calendar_place(
        calendar, DAY, [dt.time(21)], places=places, cache={}
    ) == {"city": "Herndon", "country": "US", "type": "convention"}


def test_a_lookup_outside_the_us_keeps_its_country(world) -> None:
    from mini_app_polis.google.places import PlaceAddress

    world.ss.events.return_value = []
    calendar = MagicMock()
    calendar.list_events.return_value = [_all_day(1, 14, "Hilton London Heathrow")]
    places = _Places({"Hilton London Heathrow": PlaceAddress("London", None, "GB")})

    sp_mod.publish_sets(
        SimpleNamespace(),
        world.lists,
        sp=world.sp,
        ss=world.ss,
        calendar=calendar,
        places=places,
    )

    first = world.ss.publish_social.call_args_list[1].args[0]
    assert first.new_event == NewEvent("TC Rebels", "London", "GB", "convention")
    assert places.asked == ["Hilton London Heathrow"]  # once for both sets


# ── the venue's time zone ─────────────────────────────────────────────────


def _found(city: str, zone: str | None):
    """A Places answer: what PlacesFacade.address returns, with a time zone."""
    return SimpleNamespace(city=city, region=None, country="US", time_zone=zone)


def test_a_convention_starts_at_the_hotels_local_time() -> None:
    calendar = MagicMock()
    calendar.list_events.return_value = [
        _all_day(11, 14, "Hyatt Regency Dulles"),
        _located(_at(10), _at(10, 30), None),  # 11:00 in Virginia
        _located(_at(22), _at(23, 59), None),
    ]
    places = _Places({"Hyatt Regency Dulles": _found("Herndon", "America/New_York")})
    assert sp_mod.start_time(
        None, calendar, DAY, _tracks(""), places=places, cache={}
    ) == dt.time(11, 0)


def test_a_us_address_is_still_looked_up_for_its_time_zone() -> None:
    calendar = MagicMock()
    calendar.list_events.return_value = [_located(_at(10, 30), _at(13), SITN)]
    places = _Places({SITN: _found("Saint Paul", "America/Chicago")})
    cache: dict = {}

    assert sp_mod.start_time(
        None, calendar, DAY, _tracks(""), places=places, cache=cache
    ) == dt.time(10, 30)
    assert sp_mod.calendar_place(calendar, DAY, [], places=places, cache=cache)
    assert places.asked == [SITN]  # read from the address, looked up once


def test_without_a_time_zone_the_start_is_central() -> None:
    calendar = MagicMock()
    calendar.list_events.return_value = [_located(_at(20), _at(23), SITN)]
    places = _Places({SITN: _found("Saint Paul", None)})
    assert sp_mod.start_time(
        None, calendar, DAY, _tracks(""), places=places, cache={}
    ) == dt.time(20, 0)
    assert sp_mod.start_time(None, calendar, DAY, _tracks("")) == dt.time(20, 0)


def test_an_unknown_or_failed_time_zone_is_none() -> None:
    places = _Places(
        {"Odd": _found("X", "Not/AZone"), "Down": RuntimeError("403"), "Old": None}
    )
    assert sp_mod.zone_of("Odd", places, {}) is None
    assert sp_mod.zone_of("Down", places, {}) is None
    assert sp_mod.zone_of("Old", places, {}) is None
    assert sp_mod.zone_of("Odd", None, {}) is None
    assert sp_mod.zone_of(None, places, {}) is None


def test_a_set_with_play_times_starts_at_its_events_local_time() -> None:
    calendar = MagicMock()
    calendar.list_events.return_value = [_located(_at(20), _at(23), "Hotel Mountain")]
    places = _Places({"Hotel Mountain": _found("Denver", "America/Denver")})
    assert sp_mod.start_time(
        None, calendar, DAY, _tracks("21:00"), places=places, cache={}
    ) == dt.time(19, 0)


# ── venue aliases ─────────────────────────────────────────────────────────


ALIASES = sp_mod.VenueAliases(
    [
        ("GNDC", "Grand National Dance Championship"),
        ("DCSX", "DC Swing eXperience"),
        ("Triune Masonic Temple", "The Historic Triune Masonic Temple"),
    ]
)


def test_an_alias_finds_the_event_by_its_full_name() -> None:
    events = [
        SwingStationEvent("g", "Grand National Dance Championship", "c", "X", "US")
    ]
    assert sp_mod.event_for("GNDC", events, ALIASES) == ("g", None)
    assert sp_mod.event_for("GNDC", events) == (None, None)  # without the list


def test_an_event_swingstation_holds_by_a_short_name_is_found_by_the_long() -> None:
    events = [SwingStationEvent("d", "DCSX", "convention", "Herndon", "US")]
    assert sp_mod.event_for("DC Swing eXperience", events, ALIASES) == ("d", None)


def test_a_new_event_takes_the_resolved_name(monkeypatch) -> None:
    monkeypatch.setattr(
        sp_mod.config, "SWINGSTATION_NEW_EVENTS", {"GNDC": {"city": "Columbus"}}
    )
    assert sp_mod.event_for("GNDC", [], ALIASES) == (
        None,
        NewEvent("Grand National Dance Championship", "Columbus", "US", "local event"),
    )


def test_places_are_asked_by_the_name_a_location_stands_for() -> None:
    places = _Places(
        {"The Historic Triune Masonic Temple": _found("Saint Paul", "America/Chicago")}
    )
    aliased = sp_mod.AliasedPlaces(places, ALIASES)
    assert aliased.address("Triune Masonic Temple").city == "Saint Paul"
    assert places.asked == ["The Historic Triune Masonic Temple"]


def test_unreadable_aliases_are_an_empty_list(monkeypatch) -> None:
    client = MagicMock()
    client.list_venue_aliases.side_effect = RuntimeError("503")
    monkeypatch.setattr(sp_mod, "api_client", lambda: client)
    assert len(sp_mod.venue_aliases()) == 0


# ── backfilling published sets ────────────────────────────────────────────


@pytest.fixture
def published(monkeypatch):
    """Published sets: one at the default start with no place, one with a
    start but no place, one complete, and one not yet published."""
    sheets = [_sheet(12), _sheet(5), _sheet(3), _sheet(1)]
    held = {
        sheets[0].name: _held(
            sheets[0],
            swingstation_set_id="s12",
            spotify_playlist_id="pl12",
            start_time=sp_mod.DEFAULT_START,
        ),
        sheets[1].name: _held(
            sheets[1],
            swingstation_set_id="s5",
            spotify_playlist_id="pl5",
            start_time=dt.time(19, 30),
        ),
        sheets[2].name: _held(
            sheets[2],
            swingstation_set_id="s3",
            spotify_playlist_id="pl3",
            start_time=dt.time(19, 30),
            city="Saint Paul",
        ),
        sheets[3].name: _held(sheets[3]),
    }
    api = MagicMock()
    monkeypatch.setattr(sp_mod, "api_client", lambda: api)
    monkeypatch.setattr(sp_mod, "read_tracks_from_sheet", lambda *_a: _tracks("21:00"))
    calendar = MagicMock()
    calendar.list_events.side_effect = lambda start, _end: [
        _located(
            dt.datetime.combine(start.date(), dt.time(20), ZONE),
            dt.datetime.combine(start.date(), dt.time(23), ZONE),
            "1850 Iglehart Ave, Saint Paul, MN 55104",
        )
    ]
    ss = MagicMock()
    ss.events.return_value = [
        SwingStationEvent("e1", "TC Rebels", "local event", "Saint Paul", "US")
    ]
    return SimpleNamespace(
        sheets=sheets,
        held=held,
        api=api,
        ss=ss,
        calendar=calendar,
        lists=FakeLists(sheets, held=held),
    )


PLACE = {
    "location": "1850 Iglehart Ave, Saint Paul, MN 55104",
    "city": "Saint Paul",
    "region": None,
    "country": "US",
    "time_zone": None,
    "event_type": "local event",
}


def test_a_dry_run_lists_what_sets_lack_and_changes_nothing(published) -> None:
    fixes = sp_mod.backfill_published_sets(
        MagicMock(), published.lists, ss=published.ss, calendar=published.calendar
    )

    assert [(f.name, f.start, f.place, f.applied) for f in fixes] == [
        (published.sheets[0].name, dt.time(20, 0), PLACE, False),
        (published.sheets[1].name, None, PLACE, False),
    ]
    published.ss.publish_social.assert_not_called()
    published.api.record_set_publishing.assert_not_called()


def test_apply_republishes_a_new_start_and_records_start_and_place(
    published,
) -> None:
    fixes = sp_mod.backfill_published_sets(
        MagicMock(),
        published.lists,
        ss=published.ss,
        calendar=published.calendar,
        apply=True,
    )

    assert all(f.applied and f.error is None for f in fixes)
    calls = published.ss.publish_social.call_args_list
    assert [c.kwargs for c in calls] == [
        {"replace": True, "dry_run": True},
        {"replace": True},
    ]
    social = calls[1].args[0]
    assert (social.start_time, social.event_id) == (dt.time(20, 0), "e1")
    assert social.spotify_url == sp_mod.spotify_url("pl12")
    recorded = published.api.record_set_publishing.call_args_list
    first_id, first = recorded[0].args
    assert first_id == published.held[published.sheets[0].name].id
    assert first.model_dump(exclude_unset=True) == {
        "start_time": dt.time(20, 0),
        **PLACE,
    }
    _, second = recorded[1].args
    assert second.model_dump(exclude_unset=True) == PLACE


def test_a_set_the_calendar_gives_nothing_new_is_left_alone(
    published,
) -> None:
    published.calendar.list_events.side_effect = None
    published.calendar.list_events.return_value = []

    fixes = sp_mod.backfill_published_sets(
        MagicMock(),
        published.lists,
        ss=published.ss,
        calendar=published.calendar,
        apply=True,
    )

    assert [(f.name, f.start, f.place) for f in fixes] == [
        (published.sheets[0].name, dt.time(21, 0), None)
    ]
    _, payload = published.api.record_set_publishing.call_args.args
    assert payload.model_dump(exclude_unset=True) == {"start_time": dt.time(21, 0)}


def test_a_given_start_replaces_a_wrong_one(published) -> None:
    complete = published.sheets[2]

    fixes = sp_mod.backfill_published_sets(
        MagicMock(),
        published.lists,
        ss=published.ss,
        calendar=published.calendar,
        starts={complete.name: dt.time(3, 5)},
        apply=True,
    )

    [fix] = [f for f in fixes if f.name == complete.name]
    assert (fix.was, fix.start, fix.place) == (dt.time(19, 30), dt.time(3, 5), None)
    assert fix.applied
    social = published.ss.publish_social.call_args.args[0]
    assert social.start_time == dt.time(3, 5)
    # Recorded under the 3rd, really played the next morning.
    assert social.date == published.sheets[2].set_date + dt.timedelta(days=1)
    set_id, recorded = published.api.record_set_publishing.call_args.args
    assert set_id == published.held[complete.name].id
    assert recorded.start_time == dt.time(3, 5)


def test_one_failure_does_not_stop_the_rest(published) -> None:
    published.ss.publish_social.side_effect = RuntimeError("SwingStation 503")

    fixes = sp_mod.backfill_published_sets(
        MagicMock(),
        published.lists,
        ss=published.ss,
        calendar=published.calendar,
        apply=True,
    )

    assert [(f.applied, bool(f.error)) for f in fixes] == [(False, True), (True, False)]
    published.api.record_set_publishing.assert_called_once()


# ── where a set was played ────────────────────────────────────────────────


def test_set_place_records_the_location_region_and_time_zone() -> None:
    from mini_app_polis.google.places import PlaceAddress

    calendar = MagicMock()
    calendar.list_events.return_value = [
        _all_day(4, 7, "Hyatt Regency Dulles"),
    ]
    places = _Places(
        {
            "Hyatt Regency Dulles": PlaceAddress(
                "Herndon", "VA", "US", "America/New_York"
            )
        }
    )

    assert sp_mod.set_place(calendar, DAY, [], places=places, cache={}) == {
        "location": "Hyatt Regency Dulles",
        "city": "Herndon",
        "region": "VA",
        "country": "US",
        "time_zone": "America/New_York",
        "event_type": "convention",
    }
    assert places.asked == ["Hyatt Regency Dulles"]  # one lookup, cached


def test_set_place_is_none_without_a_placed_event() -> None:
    calendar = MagicMock()
    calendar.list_events.return_value = [_located(_at(20), _at(23), None)]

    assert sp_mod.set_place(calendar, DAY, [dt.time(21)]) is None
    assert sp_mod.set_place(None, DAY, [dt.time(21)]) is None
    calendar.list_events.assert_called_once()


def test_publishing_records_where_the_set_was_played(world) -> None:
    calendar = MagicMock()
    calendar.list_events.return_value = [
        _located(_at(20), _at(23), "1850 Iglehart Ave, Saint Paul, MN 55104")
    ]

    sp_mod.publish_sets(
        SimpleNamespace(), world.lists, sp=world.sp, ss=world.ss, calendar=calendar
    )

    _, publishing = world.api.record_set_publishing.call_args_list[0].args
    assert publishing.model_dump(include=set(PLACE)) == PLACE
