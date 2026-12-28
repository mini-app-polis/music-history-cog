"""Publishing sets to SwingStation, newest first, and backfilling the history.

One pass, at the end of every sweep: every set sheet whose set the API holds
without a SwingStation link is owed a publish. The newest are published
first, at most :data:`~music_history_cog.config.SWINGSTATION_MAX_PER_RUN` a
run, until SwingStation's 10-a-day upload limit stops the pass for the day.
So a set imported this run is published by the same pass that, over the days
that follow, works back through the whole history.

For each set:

- **Playlist.** SwingStation reads only a public Spotify playlist. The set's
  is found by name, or rebuilt from its sheet when it is missing (an old
  set's rebuilt playlist does not feed the radio). One that says it is
  unfinished is not published: the set waits for the repair pass. Its description is set to
  the current one, which still links the old site on early playlists.
- **Event.** The set's venue is the event: SwingStation's event of that name
  when it has one, else a new event from
  :data:`~music_history_cog.config.SWINGSTATION_NEW_EVENTS` (venue to city and
  country), else a new event from the calendar: the city and country of the
  location of the event the set falls in (read from the address, or looked
  up by the place's name with Google's Places API) (a timed event its play times
  overlap, or, for a set with no play times, the day's first DJ booking whose
  location can be placed; else an all-day event on its date), a convention
  when that event spans days. A venue none of these place is skipped and named in the run
  report, and does not take one of the run's publishing slots; so is a set
  none of whose tracks Spotify can match, since there is no playlist to
  publish.
- **Start time.** The set's own start time the API holds, else the start of
  the calendar event its tracks' play times overlap (for a set with no play
  times, the start of the day's first DJ booking), as a local time where the
  set was played (the venue's time zone, from its address with Google's
  Places API), else its first track's play time, else 17:00.
- **Date.** The real one. A set that starts before
  :data:`~music_history_cog.config.LATE_NIGHT_UNTIL` is recorded under the
  day before, so it is published on the next morning's date
  (:func:`played_on`).
- **Publish.** A dry run first, then the upload; the playlist, start time and
  SwingStation set are recorded with the set in the API.

The DJ's SwingStation stats are read and stored in the API every
:data:`~music_history_cog.config.SWINGSTATION_STATS_EVERY_HOURS` hours, for
reporting and the wcs site.

Every set goes up as a social. Nothing is stored here: the API's SwingStation
link on a set is what says it is done.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from mini_app_polis import logger as logger_mod
from mini_app_polis.api import KaianoApiError
from mini_app_polis.api.contract import (
    SetPublishing,
    SwingStationStatsIngest,
    SwingStationTotals,
)
from mini_app_polis.google import GoogleAPI
from mini_app_polis.music import VenueAliases
from mini_app_polis.music.catalog_key import build_ingest_tracks
from mini_app_polis.swingstation import (
    NewEvent,
    SocialSet,
    SwingStationAPI,
    SwingStationDailyLimit,
    SwingStationError,
    SwingStationEvent,
)

import music_history_cog.config as config
from music_history_cog._shared_deadline import shared_deadline_passed

from .api_client import api_client
from .ingest_to_api import read_tracks_from_sheet
from .playlists import Playlists, UnfinishedPlaylist
from .repair import SetSheet
from .spotify_sync import DEFAULT_PLAYLIST_DESCRIPTION, sync_set_to_spotify

if TYPE_CHECKING:
    from .run_lists import RunLists

log = logger_mod.get_logger()

#: When a set has no other start time.
DEFAULT_START = dt.time(17, 0)


def spotify_url(playlist_id: str) -> str:
    """The public Spotify link of a playlist, for a set's SwingStation page."""
    return f"https://open.spotify.com/playlist/{playlist_id}"


@dataclass
class PublishResult:
    """What a publishing pass did, and what it still owes."""

    #: Sets published this pass, by name.
    published: list[str] = field(default_factory=list)
    #: Sets skipped because their venue has no event: ``(set, venue)``.
    unmapped: list[tuple[str, str]] = field(default_factory=list)
    #: Sets skipped because Spotify has no playlist for them and none could
    #: be made (no track matched): they cannot be published.
    no_playlist: list[str] = field(default_factory=list)
    #: ``(set name, what failed)``, one per failure.
    failed: list[tuple[str, str]] = field(default_factory=list)
    #: Sets owed a publish that this pass left for a later one.
    pending: int = 0
    #: SwingStation's daily upload limit stopped the pass.
    daily_limit: bool = False


# ── Start time ────────────────────────────────────────────────────────────

#: The hours a late-night booking's description opens with: "130am-330am".
_NOTED_HOURS = re.compile(r"\s*(\d{1,2}?):?(\d{2})?\s*am\s*-", re.IGNORECASE)


def play_times(tracks: list[dict]) -> list[dt.time]:
    """The play times the sheet records, in play order."""
    return [t.play_time for t in build_ingest_tracks(tracks) if t.play_time]


def played_on(set_date: dt.date, at: dt.time) -> dt.date:
    """The real date of a time in a set recorded under ``set_date``: the next
    morning's for one before :data:`~music_history_cog.config.LATE_NIGHT_UNTIL`."""
    return set_date + dt.timedelta(days=1 if at < config.LATE_NIGHT_UNTIL else 0)


def _played(
    set_date: dt.date, times: list[dt.time], zone: ZoneInfo
) -> tuple[dt.datetime, dt.datetime]:
    """When a set's first and last tracks were really played. Play times are
    the DJ laptop's, kept in :data:`~music_history_cog.config.TIMEZONE`."""
    moments = [dt.datetime.combine(played_on(set_date, t), t, zone) for t in times]
    return min(moments), max(moments)


def _days_events(calendar: Any, set_date: dt.date, zone: ZoneInfo) -> list[Any]:
    """The calendar events of a set's day, which runs from one late-night
    cutoff to the next, less the next day's all-day ones."""
    opens = dt.datetime.combine(set_date, config.LATE_NIGHT_UNTIL, zone)
    return [
        e
        for e in calendar.list_events(opens, opens + dt.timedelta(days=1))
        if not (e.all_day and e.start > set_date)
    ]


def _noted_start(event: Any, starts: dt.time) -> dt.time:
    """A booking's real start. A late-night slot is booked from 11:59 PM, to
    keep it on the day that owns it, with its hours in the description
    ("3am-6am", "130am-330am")."""
    if starts >= dt.time(23, 59):
        noted = _NOTED_HOURS.match(event.description or "")
        if noted and 1 <= int(noted[1]) <= 12 and int(noted[2] or 0) < 60:
            return dt.time(int(noted[1]) % 12, int(noted[2] or 0))
    return starts


def dj_bookings(events: list[Any]) -> list[Any]:
    """The day's DJ bookings among ``events``, earliest first: its timed
    events whose title contains
    :data:`~music_history_cog.config.SWINGSTATION_DJ_EVENT_WORD`.

    What a set with no play times falls in. A day's set usually covers all
    of its bookings (a convention's daytime and late-night slots), so it
    starts at the first.
    """
    word = config.SWINGSTATION_DJ_EVENT_WORD.casefold()
    found = [
        e for e in events if not e.all_day and word in (e.summary or "").casefold()
    ]
    return sorted(found, key=lambda e: e.start)


def _day_zone(
    events: list[Any],
    chosen: Any,
    places: Any | None,
    cache: dict[str, Any] | None,
) -> ZoneInfo | None:
    """The time zone of where the set was played, from the address: the
    chosen event's location, else another booking's, else the day's all-day
    event's (a convention's hotel). None when none can be looked up."""
    candidates = [chosen, *dj_bookings(events), *(e for e in events if e.all_day)]
    for event in candidates:
        zone = zone_of(event.location, places, cache)
        if zone is not None:
            return zone
    return None


def calendar_start(
    calendar: Any,
    set_date: dt.date,
    times: list[dt.time],
    *,
    places: Any | None = None,
    cache: dict[str, Any] | None = None,
) -> dt.time | None:
    """The start of the timed calendar event the set's play times overlap,
    as a local time where the set was played.

    With several, the one that overlaps most. All-day events are ignored;
    no overlapping event is no answer. A set with no play times (most set
    files have none) takes the start of the day's first DJ booking
    (:func:`dj_bookings`). The time zone is the venue's, from its address
    (:func:`_day_zone`), else :data:`~music_history_cog.config.TIMEZONE`.

    A late-night slot booked from before midnight starts when it really did:
    at the set's first track, else at the hours the booking notes
    (:func:`_noted_start`). A booking the day before owns is not this set's.
    """
    if calendar is None:
        return None
    zone = ZoneInfo(config.TIMEZONE)
    events = _days_events(calendar, set_date, zone)
    if not times:
        for booking in dj_bookings(events):
            local = _day_zone(events, booking, places, cache) or zone
            starts = booking.start.astimezone(local)
            at = starts.time().replace(second=0, microsecond=0)
            if starts.date() == played_on(set_date, at):
                return _noted_start(booking, at)
            log.info(
                "swingstation: DJ booking %r skipped: starts on %s, not the set's %s",
                booking.summary,
                starts.date(),
                set_date,
            )
        return None
    first, last = _played(set_date, times, zone)
    if last <= first:
        last = first + dt.timedelta(minutes=1)
    chosen: Any | None = None
    best = 0.0
    for event in events:
        if event.all_day:
            continue
        overlap = (min(event.end, last) - max(event.start, first)).total_seconds()
        if overlap > best:
            best, chosen = overlap, event
    if chosen is None:
        return None
    local = _day_zone(events, chosen, places, cache) or zone
    starts = chosen.start.astimezone(local)
    if starts.date() < first.astimezone(local).date():
        starts = first.astimezone(local)
    return starts.time().replace(second=0, microsecond=0)


def start_time(
    held: dt.time | None,
    calendar: Any,
    set_date: dt.date,
    tracks: list[dict],
    *,
    places: Any | None = None,
    cache: dict[str, Any] | None = None,
) -> dt.time:
    """The most specific start time there is (module docstring). ``places``
    finds the venue's time zone from its address (:func:`calendar_start`)."""
    if held is not None:
        return held
    times = play_times(tracks)
    try:
        from_calendar = calendar_start(
            calendar, set_date, times, places=places, cache=cache
        )
    except Exception as exc:  # noqa: BLE001 - the calendar is one source of several
        log.warning("swingstation: calendar not read for %s: %s", set_date, exc)
        from_calendar = None
    if from_calendar is not None:
        return from_calendar
    if times:
        return times[0].replace(second=0, microsecond=0)
    return DEFAULT_START


# ── Event ─────────────────────────────────────────────────────────────────


def event_key(name: str) -> str:
    """A venue or event name as names are compared: letters and digits only,
    case ignored."""
    return re.sub(r"[^0-9a-z]", "", name.casefold())


def venue_aliases() -> VenueAliases:
    """The API's venue and event alias list, as a resolver; an empty one
    (every name as written) when it cannot be read, so publishing goes on."""
    try:
        return VenueAliases.from_items(api_client().list_venue_aliases())
    except Exception as exc:  # noqa: BLE001 - names are compared as written
        log.warning("swingstation: venue aliases not read: %s", exc)
        return VenueAliases()


def event_for(
    venue: str,
    events: list[SwingStationEvent],
    aliases: VenueAliases | None = None,
) -> tuple[str | None, NewEvent | None]:
    """``(event_id, None)``, ``(None, new_event)``, or ``(None, None)`` when
    the venue is in neither SwingStation nor the new-events map.

    Names match as SwingStation matches them, ignoring case, spaces and
    punctuation: a set file's "TCRebels" is SwingStation's "TC Rebels", which
    refuses a new event of that name. Both names are resolved through the
    alias list first, so a set file's "GNDC" finds SwingStation's "Grand
    National Dance Championship", and an event SwingStation holds under a
    short name is found by the long one. A new event takes the resolved name.
    """
    names = aliases or VenueAliases()
    resolved = names.resolve(venue)
    wanted = event_key(resolved)
    for event in events:
        if event_key(names.resolve(event.name)) == wanted:
            return event.id, None
    place = config.SWINGSTATION_NEW_EVENTS.get(
        resolved
    ) or config.SWINGSTATION_NEW_EVENTS.get(venue.strip())
    if place is None:
        return None, None
    return None, NewEvent(
        name=resolved,
        city=place["city"],
        country=place.get("country", "US"),
        type=place.get("type", "local event"),
    )


class AliasedPlaces:
    """A Places lookup that asks by the name a calendar location stands for
    (the alias list's "The Historic Triune Masonic Temple" for "Triune
    Masonic Temple"), so one place is looked up, and cached, one way."""

    def __init__(self, places: Any, aliases: VenueAliases) -> None:
        self._places = places
        self._aliases = aliases

    def address(self, query: str) -> Any:
        """The Places address for a location, looked up by the name its
        alias stands for."""
        return self._places.address(self._aliases.resolve(query))


# US states and territories, by code and by name, as calendar locations
# spell them: the part after the city. A US address is read from a location
# as it is; any other location is looked up by name (place_of).
_US_STATES = {
    "AL": "Alabama",
    "AK": "Alaska",
    "AZ": "Arizona",
    "AR": "Arkansas",
    "CA": "California",
    "CO": "Colorado",
    "CT": "Connecticut",
    "DE": "Delaware",
    "DC": "District of Columbia",
    "FL": "Florida",
    "GA": "Georgia",
    "HI": "Hawaii",
    "ID": "Idaho",
    "IL": "Illinois",
    "IN": "Indiana",
    "IA": "Iowa",
    "KS": "Kansas",
    "KY": "Kentucky",
    "LA": "Louisiana",
    "ME": "Maine",
    "MD": "Maryland",
    "MA": "Massachusetts",
    "MI": "Michigan",
    "MN": "Minnesota",
    "MS": "Mississippi",
    "MO": "Missouri",
    "MT": "Montana",
    "NE": "Nebraska",
    "NV": "Nevada",
    "NH": "New Hampshire",
    "NJ": "New Jersey",
    "NM": "New Mexico",
    "NY": "New York",
    "NC": "North Carolina",
    "ND": "North Dakota",
    "OH": "Ohio",
    "OK": "Oklahoma",
    "OR": "Oregon",
    "PA": "Pennsylvania",
    "PR": "Puerto Rico",
    "RI": "Rhode Island",
    "SC": "South Carolina",
    "SD": "South Dakota",
    "TN": "Tennessee",
    "TX": "Texas",
    "UT": "Utah",
    "VT": "Vermont",
    "VA": "Virginia",
    "WA": "Washington",
    "WV": "West Virginia",
    "WI": "Wisconsin",
    "WY": "Wyoming",
}
_STATE_WORDS = {code.casefold() for code in _US_STATES} | {
    name.casefold() for name in _US_STATES.values()
}


def _is_state(part: str) -> bool:
    """Whether ``part`` opens with a US state ("NJ", "NJ 07960",
    "California 91505 USA", "New York")."""
    words = part.replace(".", "").split()
    return any(
        " ".join(words[:n]).casefold() in _STATE_WORDS for n in (3, 2, 1) if words
    )


def city_from_location(location: str | None) -> str | None:
    """The US city in a calendar location, or None.

    Locations are a venue, a street and "City, State ZIP", on lines or
    separated by commas, as Google Calendar fills them in: the city is the
    part just before the state.
    """
    if not location:
        return None
    parts = [p.strip() for p in re.split(r"[,\n]", location) if p.strip()]
    for index in range(1, len(parts)):
        city = parts[index - 1]
        if _is_state(parts[index]) and not city[:1].isdigit():
            return city
    return None


def lookup(
    location: str | None,
    places: Any | None,
    cache: dict[str, Any] | None = None,
) -> Any | None:
    """The Places answer for a calendar location (a
    :class:`~mini_app_polis.google.places.PlaceAddress`), or None.

    Kept in ``cache``, one lookup per location a run; a failed lookup is no
    answer.
    """
    if places is None or not location or not location.strip():
        return None
    key = location.strip()
    if cache is not None and key in cache:
        return cache[key]
    try:
        found = places.address(key)
    except Exception as exc:  # noqa: BLE001 - the venue is reported as unmapped
        log.warning("swingstation: looking up %r failed: %s", key, exc)
        found = None
    if cache is not None:
        cache[key] = found
    return found


def place_of(
    location: str | None,
    places: Any | None,
    cache: dict[str, Any] | None = None,
) -> tuple[str, str] | None:
    """``(city, country)`` for a calendar location, or None.

    A US address in the location is read as it is. Otherwise the location
    is looked up with ``places`` (a :class:`~mini_app_polis.google.PlacesFacade`):
    Google Calendar keeps only the name of a place picked from Maps, so the
    location is often just "Hyatt Regency Dulles" (:func:`lookup`).
    """
    if not location or not location.strip():
        return None
    city = city_from_location(location)
    if city:
        return city, "US"
    found = lookup(location, places, cache)
    return (found.city, found.country) if found is not None else None


def zone_of(
    location: str | None,
    places: Any | None,
    cache: dict[str, Any] | None = None,
) -> ZoneInfo | None:
    """The time zone of a calendar location, from Places (:func:`lookup`),
    or None. Looked up even for an address the city is read from, since an
    address does not say its time zone."""
    zone = getattr(lookup(location, places, cache), "time_zone", None)
    if not zone:
        return None
    try:
        return ZoneInfo(zone)
    except (KeyError, ValueError):
        log.warning("swingstation: unknown time zone %r for %r", zone, location)
        return None


def _placed_event(
    calendar: Any,
    set_date: dt.date,
    times: list[dt.time],
    places: Any | None,
    cache: dict[str, Any] | None,
) -> tuple[str, tuple[str, str], str] | None:
    """``(location, (city, country), event type)`` of the calendar event
    the set falls in, as :func:`calendar_place` describes it, or None."""
    if calendar is None:
        return None
    zone = ZoneInfo(config.TIMEZONE)
    events = [
        e
        for e in _days_events(calendar, set_date, zone)
        if e.location and e.location.strip()
    ]
    if times:
        first, last = _played(set_date, times, zone)
        timed = [
            e for e in events if not e.all_day and not (e.start > last or e.end < first)
        ]
    else:
        timed = dj_bookings(events)
    for event in timed:
        found = place_of(event.location, places, cache)
        if found is not None:
            return event.location, found, "local event"
    for event in events:
        if not event.all_day:
            continue
        found = place_of(event.location, places, cache)
        if found is not None:
            days = (event.end - event.start).days
            return event.location, found, "convention" if days > 1 else "local event"
    return None


def calendar_place(
    calendar: Any,
    set_date: dt.date,
    times: list[dt.time],
    *,
    places: Any | None = None,
    cache: dict[str, Any] | None = None,
) -> dict[str, str] | None:
    """The city, country and type of the calendar event the set falls in,
    for a venue SwingStation does not have, or None.

    The event is a timed one the set's play times overlap, when its location
    can be placed (:func:`place_of`) (for a set with no play times, the day's
    first DJ booking whose location can, :func:`dj_bookings`), else an
    all-day event on the set's date whose location can: a convention's whole weekend is usually one all-day
    event, and its location is the hotel. An all-day event of more than one
    day is a convention; anything else is a local event.
    """
    placed = _placed_event(calendar, set_date, times, places, cache)
    if placed is None:
        return None
    _, (city, country), kind = placed
    return {"city": city, "country": country, "type": kind}


def set_place(
    calendar: Any,
    set_date: dt.date,
    times: list[dt.time],
    *,
    places: Any | None = None,
    cache: dict[str, Any] | None = None,
) -> dict[str, str | None] | None:
    """Where the set was played, as the API stores it (the place fields of
    :class:`~mini_app_polis.api.contract.SetPublishing`), or None.

    The same event as :func:`calendar_place`; the region and time zone come
    from Places (:func:`lookup`) and are None without it."""
    placed = _placed_event(calendar, set_date, times, places, cache)
    if placed is None:
        return None
    location, (city, country), kind = placed
    found = lookup(location, places, cache)
    return {
        "location": location.strip(),
        "city": city,
        "region": getattr(found, "region", None),
        "country": country,
        "time_zone": getattr(found, "time_zone", None),
        "event_type": kind,
    }


def _place_or_none(
    calendar: Any,
    sheet: SetSheet,
    tracks: list[dict],
    *,
    places: Any | None,
    cache: dict[str, Any] | None,
) -> dict[str, str | None] | None:
    """:func:`set_place` for a set, or None when the calendar cannot be
    read: a set's place is recorded when found, never required."""
    try:
        return set_place(
            calendar, sheet.set_date, play_times(tracks), places=places, cache=cache
        )
    except Exception as exc:  # noqa: BLE001 - the place is optional
        log.warning("swingstation: no place recorded for %s: %s", sheet.name, exc)
        return None


# ── The pass ──────────────────────────────────────────────────────────────


def _playlist(
    sp: Any, playlists: Playlists, sheet: SetSheet, tracks: list[dict]
) -> str | None:
    """The set's Spotify playlist id, rebuilt from the sheet when missing,
    with its description brought up to date. Raises
    :class:`UnfinishedPlaylist` for one that does not hold all its songs."""
    existing = playlists.named(sheet.name)
    if existing is None:
        sync_set_to_spotify(
            sp, sheet.name, tracks, playlists=playlists, feed_radio=False
        )
        existing = playlists.named(sheet.name)
        if existing is None:
            return None
    if existing.unfinished:
        raise UnfinishedPlaylist(sheet.name)
    if not existing.described_as(DEFAULT_PLAYLIST_DESCRIPTION):
        playlists.describe(existing.id, DEFAULT_PLAYLIST_DESCRIPTION)
    return existing.id


def _refused(exc: Exception) -> bool:
    """Whether SwingStation refused this set itself, so the next one may
    still publish. A rate limit or a fault of its own would meet them all."""
    return (
        isinstance(exc, SwingStationError)
        and 400 <= exc.status < 500
        and exc.status not in (401, 403, 429)
    )


def publish_sets(
    g: GoogleAPI,
    lists: RunLists,
    *,
    sp: Any,
    ss: SwingStationAPI,
    calendar: Any | None,
    places: Any | None = None,
    aliases: VenueAliases | None = None,
    skip: Collection[str] = (),
) -> PublishResult:
    """Publish the newest unpublished sets. Never raises for a set's failure:
    it is reported and tried again next run. ``places`` looks up a calendar
    location that is only a place's name (:func:`place_of`); ``aliases``
    resolves venue, event and location names (:func:`event_for`)."""
    names = aliases or VenueAliases()
    if places is not None and len(names):
        places = AliasedPlaces(places, names)
    result = PublishResult()
    try:
        held = lists.api_sets()
        sheets = [
            s
            for s in lists.set_sheets(config.SWINGSTATION_BACKFILL_FROM)
            if s.name not in skip
        ]
        events = ss.events()
    except Exception as exc:
        log.error("swingstation: could not list what is owed: %s", exc)
        result.failed.append(("swingstation", f"listing: {exc}"))
        return result

    owed = [
        (sheet, held[sheet.name])
        for sheet in sheets
        if sheet.name in held and not held[sheet.name].swingstation_set_id
    ]
    cap = max(config.SWINGSTATION_MAX_PER_RUN, 0)
    # A set whose venue cannot be placed, that has no playlist, or that
    # SwingStation refuses does not take a slot and the pass goes on: however
    # many there are, they never hold up the sets after them. The cap and the
    # run's deadline end a pass.
    attempts = 0
    reached = 0
    looked_up: dict[str, Any] = {}

    for sheet, api_set in owed:
        if attempts >= cap or shared_deadline_passed():
            break
        event_id, new_event = event_for(sheet.venue, events, names)
        tracks: list[dict] | None = None
        where: dict[str, str | None] | None = None
        if event_id is None and new_event is None:
            try:
                tracks = read_tracks_from_sheet(g, sheet.sheet_id)
                where = set_place(
                    calendar,
                    sheet.set_date,
                    play_times(tracks),
                    places=places,
                    cache=looked_up,
                )
            except Exception as exc:  # noqa: BLE001 - reported as unmapped
                log.warning("swingstation: no place for %s: %s", sheet.name, exc)
                where = None
            if where is not None:
                new_event = NewEvent(
                    name=names.resolve(sheet.venue),
                    city=str(where["city"]),
                    country=str(where["country"]),
                    type=str(where["event_type"]),
                )
        if event_id is None and new_event is None:
            result.unmapped.append((sheet.name, sheet.venue))
            reached += 1
            continue
        attempts += 1
        try:
            if tracks is None:
                tracks = read_tracks_from_sheet(g, sheet.sheet_id)
            playlist_id = _playlist(sp, lists.spotify(sp), sheet, tracks)
            if playlist_id is None:
                # Nothing on Spotify matches its tracks (a routines set of
                # dancers' names, say): it can never be published, so it is
                # skipped like an unplaced venue and does not take a slot.
                result.no_playlist.append(sheet.name)
                reached += 1
                attempts -= 1
                continue
            starts = start_time(
                api_set.start_time,
                calendar,
                sheet.set_date,
                tracks,
                places=places,
                cache=looked_up,
            )
            if where is None:
                where = _place_or_none(
                    calendar, sheet, tracks, places=places, cache=looked_up
                )
            social = SocialSet(
                spotify_url=spotify_url(playlist_id),
                date=played_on(sheet.set_date, starts),
                start_time=starts,
                event_id=event_id,
                new_event=new_event,
            )
            ss.publish_social(social, dry_run=True)
            upload = ss.publish_social(social)
            published = upload.sets[0] if upload.sets else None
            recorded = api_client().record_set_publishing(
                api_set.id,
                SetPublishing(
                    spotify_playlist_id=playlist_id,
                    spotify_playlist_url=spotify_url(playlist_id),
                    start_time=starts,
                    swingstation_set_id=published.id if published else None,
                    swingstation_url=published.url if published else None,
                    **(where or {}),
                ),
            )
            lists.record_set(recorded)
            if new_event is not None and upload.event_id:
                # The event exists now: later sets at this venue use it.
                events.append(
                    SwingStationEvent(
                        upload.event_id,
                        new_event.name,
                        new_event.type,
                        new_event.city,
                        new_event.country,
                    )
                )
            result.published.append(sheet.name)
        except UnfinishedPlaylist:
            # Left pending, and takes no slot: the repair pass finishes the
            # playlist, and a later run publishes it.
            log.info("swingstation: %s waits for its playlist", sheet.name)
            attempts -= 1
            continue
        except SwingStationDailyLimit as exc:
            log.warning("swingstation: daily upload limit reached: %s", exc)
            result.daily_limit = True
            break
        except Exception as exc:
            log.error("swingstation: publishing %s failed: %s", sheet.name, exc)
            result.failed.append((sheet.name, f"{type(exc).__name__}: {exc}"))
            if _refused(exc):
                attempts -= 1
        reached += 1

    result.pending = len(owed) - reached
    return result


@dataclass
class SetBackfill:
    """What a published set gains: a start time in place of the default,
    where it was played, or both."""

    name: str
    #: The calendar's start, when the set was published at the default, or
    #: the start given for it.
    start: dt.time | None = None
    #: The start the set has now.
    was: dt.time | None = None
    #: The place fields (:func:`set_place`), when none were recorded.
    place: dict[str, str | None] | None = None
    #: Recorded (and republished, for a new start), not a dry run.
    applied: bool = False
    #: What failed, when it did.
    error: str | None = None


def backfill_published_sets(
    g: GoogleAPI,
    lists: RunLists,
    *,
    ss: SwingStationAPI,
    calendar: Any,
    places: Any | None = None,
    aliases: VenueAliases | None = None,
    starts: Mapping[str, dt.time] | None = None,
    apply: bool = False,
) -> list[SetBackfill]:
    """Published sets that went out at :data:`DEFAULT_START`, or with no
    place recorded, with what the calendar gives them now. ``starts`` gives
    the right start, by set name, of sets whose recorded one is wrong.

    With ``apply``, a new start is republished with ``replace`` (after a dry
    run), which keeps the SwingStation set, its likes and plays, and does not
    count against the daily upload limit; then the start and place are
    recorded in the API. Without it nothing changes. A set the calendar
    gives nothing new is left out; one set's failure is reported and the
    rest go on."""
    names = aliases or VenueAliases()
    if places is not None and len(names):
        places = AliasedPlaces(places, names)
    held = lists.api_sets()
    sheets = lists.set_sheets(config.SWINGSTATION_BACKFILL_FROM)
    events = ss.events()
    looked_up: dict[str, Any] = {}
    out: list[SetBackfill] = []
    for sheet in sheets:
        api_set = held.get(sheet.name)
        if (
            api_set is None
            or not api_set.swingstation_set_id
            or not api_set.spotify_playlist_id
        ):
            continue
        given = (starts or {}).get(sheet.name)
        needs_start = given is None and api_set.start_time in (None, DEFAULT_START)
        needs_place = api_set.city is None
        if not (needs_start or needs_place or given is not None):
            continue
        fix = SetBackfill(sheet.name, was=api_set.start_time)
        if given != api_set.start_time:
            fix.start = given
        try:
            tracks = read_tracks_from_sheet(g, sheet.sheet_id)
            if needs_start:
                found_start = start_time(
                    None,
                    calendar,
                    sheet.set_date,
                    tracks,
                    places=places,
                    cache=looked_up,
                )
                if found_start != DEFAULT_START:
                    fix.start = found_start
            if needs_place:
                fix.place = set_place(
                    calendar,
                    sheet.set_date,
                    play_times(tracks),
                    places=places,
                    cache=looked_up,
                )
        except Exception as exc:  # noqa: BLE001 - reported, the rest go on
            fix.error = str(exc)
            out.append(fix)
            continue
        if fix.start is None and fix.place is None:
            continue
        out.append(fix)
        if not apply:
            continue
        try:
            if fix.start is not None:
                event_id, _ = event_for(sheet.venue, events, names)
                if event_id is None:
                    fix.error = f"venue {sheet.venue} has no SwingStation event"
                    continue
                social = SocialSet(
                    spotify_url=spotify_url(api_set.spotify_playlist_id),
                    date=played_on(sheet.set_date, fix.start),
                    start_time=fix.start,
                    event_id=event_id,
                )
                ss.publish_social(social, replace=True, dry_run=True)
                ss.publish_social(social, replace=True)
            found: dict[str, Any] = dict(fix.place or {})
            if fix.start is not None:
                found["start_time"] = fix.start
            api_client().record_set_publishing(api_set.id, SetPublishing(**found))
            fix.applied = True
        except Exception as exc:  # noqa: BLE001 - reported, the rest go on
            fix.error = f"{type(exc).__name__}: {exc}"
    return out


# ── Stats ─────────────────────────────────────────────────────────────────

_TOTALS = (
    "sets",
    "views",
    "plays",
    "auto_plays",
    "listeners",
    "listening_minutes",
    "likes",
    "song_likes",
    "followers",
)
_SET_FIELDS = ("id", "title", "date", "url", "views", "plays", "listeners", "likes")
_SONG_FIELDS = ("song_id", "set_id", "title", "artist", "plays", "likes")


def stats_reading(raw: dict[str, Any]) -> SwingStationStatsIngest:
    """SwingStation's ``GET /stats`` answer, as the API stores it: totals,
    each set's numbers and the top songs. The rest (daily numbers, audience,
    who liked what) is not kept."""

    def pick(row: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
        return {k: row[k] for k in keys if row.get(k) is not None}

    return SwingStationStatsIngest.model_validate(
        {
            "totals": pick(raw.get("totals") or {}, _TOTALS),
            "sets": [
                pick(s, _SET_FIELDS) for s in raw.get("sets") or [] if s.get("id")
            ],
            "top_songs": [
                pick(s, _SONG_FIELDS)
                for s in raw.get("top_songs") or []
                if s.get("song_id") and s.get("title")
            ],
        }
    )


def stats_due(now: dt.datetime | None = None) -> bool:
    """Whether the latest stored reading is older than
    :data:`~music_history_cog.config.SWINGSTATION_STATS_EVERY_HOURS`."""
    try:
        latest = api_client().get_swingstation_stats()
    except KaianoApiError as exc:
        if exc.status_code == 404:
            return True
        raise
    age = (now or dt.datetime.now(dt.UTC)) - latest.captured_at
    return age >= dt.timedelta(hours=config.SWINGSTATION_STATS_EVERY_HOURS)


def pull_stats(ss: SwingStationAPI) -> SwingStationTotals | None:
    """Read SwingStation's stats and store them, when due: the totals
    stored, or None when not due. Raises on failure."""
    if not stats_due():
        return None
    reading = stats_reading(ss.stats())
    api_client().ingest_swingstation_stats(reading)
    return reading.totals
