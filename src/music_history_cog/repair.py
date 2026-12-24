"""The repair pass: finish the follow-up work earlier runs left undone.

One CSV fans out into several jobs — a sheet, an API set, a Spotify
playlist — and the CSV's move to ``Archive`` is a single bit standing for
all of them. A set whose ingest or playlist failed after that move was never
looked at again.

This pass asks the systems themselves rather than keeping a record, from the
lists the run shares (run_lists.py). For every set sheet dated within
:data:`~music_history_cog.config.REPAIR_LOOKBACK_DAYS`:

- **ingested** means ``GET /v1/sets`` lists a set whose ``source_file`` is
  the sheet's name;
- **published** means the Spotify account has a playlist of that name that
  does not say it is unfinished (playlists.py);
- **on TIDAL** means the same of the owner's TIDAL account.

The playlist checks reach back to
:data:`~music_history_cog.config.SPOTIFY_BACKFILL_FROM` and
:data:`~music_history_cog.config.TIDAL_BACKFILL_FROM` rather than the lookback,
so this pass is also the playlists' backfill, TIDAL's under a per-run cap of
its own. A playlist made for a set older than the lookback never feeds a radio
playlist, and neither does one this pass makes on TIDAL: those are old sets. A
new set's playlist that was left unfinished feeds the radio once it is filled,
on either service. A set none of whose tracks match gets no playlist; it is
skipped without taking a slot. A set
with no songs in its sheet is owed nothing: it is passed over uncounted.

Whatever is missing is redone from the sheet, newest set first, at most
:data:`~music_history_cog.config.REPAIR_MAX_PER_RUN` jobs per run so a backlog
cannot run a sweep into its deadline. A recreated playlist feeds the radio
playlist exactly as a new one does; a radio update that fails after the
playlist exists is reported and, by design, not retried.

Nothing is stored, so there is nothing to backfill or to drift: the first
run finds everything ever missed inside the window, and a playlist deleted
by hand is rebuilt.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from mini_app_polis import logger as logger_mod
from mini_app_polis.api.contract import SetListItem
from mini_app_polis.environment import api_base_url
from mini_app_polis.google import GoogleAPI
from mini_app_polis.spotify import rate_limited_until
from mini_app_polis.tidal import TidalTokenExpired

import music_history_cog.config as config
from music_history_cog._shared_deadline import shared_deadline_passed

from .api_client import api_client
from .ingest_to_api import build_ingest_payload, read_tracks_from_sheet
from .playlists import Playlists
from .spotify_sync import sync_set_to_spotify
from .tidal_sync import sync_set_to_tidal

if TYPE_CHECKING:
    from .run_lists import RunLists

log = logger_mod.get_logger()

SHEET_MIME = "application/vnd.google-apps.spreadsheet"
FOLDER_MIME = "application/vnd.google-apps.folder"

#: A set's name: its date, a number when the day had more than one set
#: ("2022-03-25-01 Warmup", "2022-03-25-02 Social"), then its venue, then any
#: detail after a spaced dash ("2027-01-15 MADjam - Novice Finals"). The detail
#: tells the day's sets apart and is not part of the venue.
SET_NAME = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:-\d{2})?\s+(\S.*?)(?:\s+[-–—]\s+\S.*)?$")


@dataclass(frozen=True)
class SetSheet:
    """A set's Google Sheet, with what its name says about the set."""

    sheet_id: str
    #: The name the set goes by everywhere: the sheet's name without
    #: ".csv". It is the API's ``source_file`` and the playlist's name.
    name: str
    set_date: dt.date
    venue: str


@dataclass
class RepairResult:
    """What a repair pass did, and what it still owes."""

    ingested: list[str] = field(default_factory=list)
    published: list[str] = field(default_factory=list)
    #: Sets given their TIDAL playlist (repaired or backfilled).
    tidal_published: list[str] = field(default_factory=list)
    #: TIDAL refused the refresh token during the pass.
    tidal_token_expired: bool = False
    #: ``(set name, what failed)``, one per failed job.
    failed: list[tuple[str, str]] = field(default_factory=list)
    #: Jobs found missing but left for a later run by the per-run cap.
    pending: int = 0
    #: Sets whose playlist was owed but none of whose tracks matched, so
    #: none was made: skipped without taking a slot, and owed again.
    unmatched: list[str] = field(default_factory=list)


def set_name(sheet_name: str) -> str:
    """A sheet's set name: its name without a trailing ".csv".

    Not ``os.path.splitext``, which would cut "2026-03-01 St. Paul Swing"
    at the dot in the venue.
    """
    name = sheet_name.strip()
    return name[:-4] if name.lower().endswith(".csv") else name


def parse_set_name(name: str) -> tuple[dt.date, str] | None:
    """``(date, venue)`` from a set's name (:data:`SET_NAME`), or None."""
    match = SET_NAME.match(name.strip())
    if not match:
        return None
    try:
        return dt.date.fromisoformat(match.group(1)), match.group(2)
    except ValueError:
        return None


def name_problem(name: str) -> str | None:
    """What keeps a set's name from giving its date and venue, or None."""
    name = name.strip()
    if parse_set_name(name) is not None:
        return None
    try:
        dt.date.fromisoformat(name[:10])
    except ValueError:
        return "it does not start with a real date"
    return "it has no venue after its date"


def today() -> dt.date:
    """Today where the sets are played, not in UTC."""
    return dt.datetime.now(ZoneInfo(config.TIMEZONE)).date()


def year_folders(g: GoogleAPI) -> list[tuple[int, str]]:
    """The year folders the set sheets are in: ``(year, folder id)``."""
    return [
        (int(f.name), f.id)
        for f in g.drive.list_files(config.DJ_SETS_FOLDER_ID, include_folders=True)
        if f.mime_type == FOLDER_MIME and (f.name or "").isdigit()
    ]


def year_sheets(g: GoogleAPI, folder_id: str) -> list[SetSheet]:
    """The set sheets in one year's folder."""
    sheets: list[SetSheet] = []
    for f in g.drive.list_files(folder_id, include_folders=False):
        if f.mime_type != SHEET_MIME:
            continue
        name = set_name(f.name or "")
        parsed = parse_set_name(name)
        if parsed is not None:
            sheets.append(SetSheet(f.id, name, parsed[0], parsed[1]))
    return sheets


def _songs(g: GoogleAPI, sheet: SetSheet) -> list[dict[str, Any]]:
    """The sheet's rows, or [] when none has both a title and an artist.

    Raises when the sheet cannot be read, so that is never taken for a set
    with no songs.
    """
    rows = read_tracks_from_sheet(g, sheet.sheet_id, strict=True)
    if any(row.get("title") and row.get("artist") for row in rows):
        return rows
    log.info("repair: %s has no songs; nothing to do", sheet.name)
    return []


def _ingest(sheet: SetSheet, tracks: list[dict[str, Any]], lists: RunLists) -> None:
    """Send one set to the API, and note it in the run's sets. Raises on any
    failure."""
    payload = build_ingest_payload(
        set_date=sheet.set_date.isoformat(),
        venue=sheet.venue,
        source_file=sheet.name,
        tracks=tracks,
    )
    answer = api_client().ingest(payload)
    lists.record_set(
        SetListItem(
            id=answer.set_id,
            set_date=sheet.set_date,
            year=sheet.set_date.year,
            venue=sheet.venue,
            source_file=sheet.name,
            track_count=answer.tracks_created,
        )
    )


def _work(
    g: GoogleAPI,
    sp: Any | None,
    td: Any | None,
    jobs: list[tuple[SetSheet, str]],
    cap: int,
    recent: Collection[str],
    result: RepairResult,
    lists: RunLists,
) -> None:
    """Do ``jobs`` in order until ``cap`` of them did something.

    A playlist job that matched no track made no playlist and did nothing:
    the set stays owed, so it is skipped without taking a slot, and the pass
    goes on to the next. A set with no songs is passed over the same way, and
    is not counted either. However many such sets there are, they never stall
    the jobs after them; the cap and the run's deadline are what end a pass.
    The jobs not reached count as pending.
    """
    done = 0
    for index, (sheet, job) in enumerate(jobs):
        if done >= cap:
            result.pending += len(jobs) - index
            return
        if shared_deadline_passed():
            # Each job left would only be refused and counted failed. Left
            # for the next run instead, as the cap leaves them.
            log.warning(
                "repair: run deadline passed; %d job(s) left", len(jobs) - index
            )
            result.pending += len(jobs) - index
            return
        log.info("repair: %s for %s", job, sheet.name)
        if job == "ingest":
            try:
                tracks = _songs(g, sheet)
                if not tracks:
                    continue
                _ingest(sheet, tracks, lists)
                done += 1
                result.ingested.append(sheet.name)
            except Exception as exc:
                done += 1
                log.error("repair: ingest failed for %s: %s", sheet.name, exc)
                result.failed.append((sheet.name, f"ingest: {exc}"))
            continue

        if job == "tidal":
            if result.tidal_token_expired:
                result.pending += 1
                continue
            try:
                tracks = _songs(g, sheet)
                if not tracks:
                    continue
                assert td is not None  # TIDAL jobs are only owed with a client
                left = lists.tidal(td).named(sheet.name)
                tidal = sync_set_to_tidal(
                    td,
                    sheet.name,
                    tracks,
                    playlists=lists.tidal(td),
                    # Only a new set's own playlist, left before its songs
                    # were all in: the backfill's never feed the radio.
                    feed_radio=sheet.name in recent
                    and left is not None
                    and left.unfinished_new,
                )
            except Exception as exc:
                done += 1
                log.error("repair: TIDAL playlist failed for %s: %s", sheet.name, exc)
                result.failed.append((sheet.name, f"tidal playlist: {exc}"))
                continue
            if tidal.ok and not tidal.filled and not tidal.token_expired:
                result.unmatched.append(sheet.name)
                continue
            done += 1
            if tidal.filled:
                result.tidal_published.append(sheet.name)
            if tidal.token_expired:
                result.tidal_token_expired = True
            elif not tidal.ok:
                result.failed.append((sheet.name, f"tidal playlist: {tidal.detail}"))
            continue

        assert sp is not None  # playlist jobs are only owed with a client
        if rate_limited_until() is not None:
            # Spotify refuses the app: every job would fail without a
            # request. Owed again next run, as the cap leaves them.
            result.pending += 1
            continue
        try:
            tracks = _songs(g, sheet)
            if not tracks:
                continue
            outcome = sync_set_to_spotify(
                sp,
                sheet.name,
                tracks,
                playlists=lists.spotify(sp),
                feed_radio=sheet.name in recent,
            )
        except Exception as exc:
            if rate_limited_until() is not None:
                result.pending += 1
                continue
            done += 1
            log.error("repair: playlist failed for %s: %s", sheet.name, exc)
            result.failed.append((sheet.name, f"playlist: {exc}"))
            continue
        if not outcome.ok and rate_limited_until() is not None:
            # The limit began during this job; not a failure of the set.
            result.pending += 1
            continue
        if outcome.ok and not outcome.filled and not outcome.token_expired:
            result.unmatched.append(sheet.name)
            continue
        done += 1
        if outcome.filled:
            result.published.append(sheet.name)
        if not outcome.ok:
            result.failed.append((sheet.name, f"playlist: {outcome.detail}"))


def _finished(playlists: Playlists) -> set[str]:
    """The names of the playlists that hold all their songs."""
    return {p.name for p in playlists.all() if not p.unfinished}


def repair_recent_sets(
    g: GoogleAPI,
    lists: RunLists,
    *,
    sp: Any | None,
    td: Any | None = None,
    skip: Collection[str] = (),
    on: dt.date | None = None,
) -> RepairResult:
    """Redo the missing ingests and playlists of recent sets, and the
    playlists left unfinished.

    ``sp`` is the Spotify client, or None to leave playlists alone (no
    credentials, or a client that would not build); ``td`` is TIDAL's, the
    same way. ``skip`` names sets
    this run already handled. Never raises for a failed check or job — the
    run's own work is done, and a repair that fails is reported and tried
    again next run.
    """
    result = RepairResult()
    since = (on or today()) - dt.timedelta(days=config.REPAIR_LOOKBACK_DAYS)
    listed_from = since
    if sp is not None:
        listed_from = min(listed_from, config.SPOTIFY_BACKFILL_FROM)
    if td is not None:
        listed_from = min(listed_from, config.TIDAL_BACKFILL_FROM)

    try:
        listed = [s for s in lists.set_sheets(listed_from) if s.name not in skip]
    except Exception as exc:
        log.error("repair: could not list the set sheets: %s", exc)
        result.failed.append(("set sheets", f"listing: {exc}"))
        return result
    if not listed:
        return result
    sheets = [s for s in listed if s.set_date >= since]

    owed: list[tuple[SetSheet, str]] = []
    if api_base_url():
        try:
            have = lists.api_sets()
            owed += [(s, "ingest") for s in sheets if s.name not in have]
        except Exception as exc:
            log.error("repair: could not list the API's sets: %s", exc)
            result.failed.append(("api sets", f"listing: {exc}"))
    if sp is not None:
        try:
            playlists = _finished(lists.spotify(sp))
            owed += [
                (s, "playlist")
                for s in listed
                if s.set_date >= config.SPOTIFY_BACKFILL_FROM
                and s.name not in playlists
            ]
        except Exception as exc:
            if rate_limited_until() is not None:
                # Reported once by the flow as spotify_rate_limited.
                log.warning("repair: Spotify playlists not listed: %s", exc)
            else:
                log.error("repair: could not list the Spotify playlists: %s", exc)
                result.failed.append(("spotify playlists", f"listing: {exc}"))

    # Newest set first; for one set, its ingest before its playlist.
    owed.sort(key=lambda job: (job[0].set_date, job[0].name, job[1] == "ingest"))
    owed.reverse()

    tidal_owed: list[tuple[SetSheet, str]] = []
    if td is not None:
        try:
            on_tidal = _finished(lists.tidal(td))
            tidal_owed = [
                (s, "tidal")
                for s in listed
                if s.set_date >= config.TIDAL_BACKFILL_FROM and s.name not in on_tidal
            ]
        except Exception as exc:
            log.error("repair: could not list the TIDAL playlists: %s", exc)
            result.failed.append(("tidal playlists", f"listing: {exc}"))
            result.tidal_token_expired = isinstance(exc, TidalTokenExpired)

    # A set whose playlist was owed only because the set is recent fed the
    # radio, as a new set would have; an older one, backfilled, does not.
    recent = {s.name for s in sheets}
    for jobs, cap in (
        (owed, config.REPAIR_MAX_PER_RUN),
        (tidal_owed, config.TIDAL_REPAIR_MAX_PER_RUN),
    ):
        _work(g, sp, td, jobs, max(cap, 0), recent, result, lists)
    return result
