"""playlists: one listing a run, and a fill that shows when it stopped."""

from __future__ import annotations

import pytest
from fakes import FakeService

from music_history_cog.playlists import (
    UNFINISHED_NEW,
    UNFINISHED_REFILL,
    Playlist,
    Playlists,
)

SET = "2026-12-12 Social"
ABOUT = "Set history"


def test_the_account_is_listed_once_and_only_when_asked() -> None:
    service = FakeService(Playlist("a", SET))
    playlists = Playlists(service)
    assert service.listings == 0

    assert playlists.named(SET) and playlists.named("other") is None
    playlists.all()
    assert service.listings == 1


def test_a_failed_listing_is_tried_again_by_the_next_step() -> None:
    service = FakeService(Playlist("a", SET))
    service.fail("listing", RuntimeError("down"))
    playlists = Playlists(service)

    with pytest.raises(RuntimeError, match="down"):
        playlists.all()
    assert [p.id for p in playlists.all()] == ["a"]


def test_a_new_playlist_says_unfinished_until_its_songs_are_in() -> None:
    service = FakeService()
    playlists = Playlists(service)

    assert playlists.fill(SET, ["a", "b", "a"], ABOUT) is True

    playlist_id = service.named(SET).id
    assert service.steps == [
        ("create", SET, f"{UNFINISHED_NEW} {ABOUT}"),
        ("add", playlist_id, ["a", "b"]),
        ("describe", playlist_id, ABOUT),
    ]
    # The run's list has it, with what it holds now, and no second listing.
    held = playlists.named(SET)
    assert held is not None
    assert (held.tracks_total, held.description, held.unfinished) == (2, ABOUT, False)
    assert service.listings == 1


def test_a_refill_says_unfinished_before_its_songs_are_cleared() -> None:
    service = FakeService(Playlist("p", SET, ABOUT))
    assert Playlists(service).fill(SET, ["a"], ABOUT) is False
    assert service.steps == [
        ("describe", "p", f"{UNFINISHED_REFILL} {ABOUT}"),
        ("clear", "p"),
        ("add", "p", ["a"]),
        ("describe", "p", ABOUT),
    ]


@pytest.mark.parametrize("step", ["add", "describe"])
def test_a_new_playlist_that_failed_is_still_new_when_it_is_filled(step) -> None:
    service = FakeService()
    service.fail(step, RuntimeError("503"))
    first = Playlists(service)
    with pytest.raises(RuntimeError, match="503"):
        first.fill(SET, ["a"], ABOUT)
    held = first.named(SET)
    assert held is not None and held.unfinished_new

    # The next run: its songs have not reached the radio, so it is new.
    assert Playlists(service).fill(SET, ["a"], ABOUT) is True
    assert service.tracks[service.named(SET).id] == ["a"]
    assert Playlists(service).fill(SET, ["a"], ABOUT) is False


@pytest.mark.parametrize("step", ["clear", "add"])
def test_a_refill_that_failed_is_not_new_when_it_is_filled(step) -> None:
    service = FakeService(Playlist("p", SET, ABOUT))
    service.fail(step, RuntimeError("503"))
    with pytest.raises(RuntimeError, match="503"):
        Playlists(service).fill(SET, ["a"], ABOUT)
    assert service.named(SET).unfinished

    assert Playlists(service).fill(SET, ["a"], ABOUT) is False
    assert not service.named(SET).unfinished


def test_a_playlist_that_cannot_be_marked_is_left_as_it_was() -> None:
    service = FakeService(Playlist("p", SET, ABOUT))
    service.fail("describe", RuntimeError("503"))
    with pytest.raises(RuntimeError, match="503"):
        Playlists(service).fill(SET, ["a"], ABOUT)
    assert service.steps == []


def test_a_playlist_that_cannot_be_read_again_drops_the_list() -> None:
    service = FakeService(Playlist("p", SET, ABOUT))
    playlists = Playlists(service)
    service.fail("read", RuntimeError("503"))
    playlists.fill(SET, ["a"], ABOUT)
    assert playlists.named(SET) is not None
    assert service.listings == 2


def test_nothing_is_read_again_before_the_list_is() -> None:
    service = FakeService(Playlist("p", SET))
    service.fail("read", AssertionError("read"))
    Playlists(service).refresh("p")


def test_an_escaped_description_is_the_same_one() -> None:
    playlist = Playlist("p", SET, "Kaiano&#x27;s sets &amp; more")
    assert playlist.described_as("Kaiano's sets & more")

    service = FakeService(playlist)
    playlists = Playlists(service)
    playlists.mark_unfinished(playlist)
    marked = playlists.named(SET)
    assert marked is not None
    assert marked.unfinished and not marked.unfinished_new
    assert marked.description == f"{UNFINISHED_REFILL} Kaiano's sets & more"
