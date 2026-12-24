import datetime as dt
import os
import re
import tempfile
from dataclasses import dataclass, field
from time import monotonic
from typing import Literal
from zoneinfo import ZoneInfo

from mini_app_polis import logger as logger_mod
from mini_app_polis.deadline import RunDeadlineReached, without_run_deadline
from mini_app_polis.environment import api_base_url, env_var_name, is_production
from mini_app_polis.google import GoogleAPI
from mini_app_polis.google.calendar import CalendarFacade
from mini_app_polis.lambda_worker import RunOutOfTime
from mini_app_polis.spotify import SpotifyTokenExpired, rate_limited_until
from mini_app_polis.swingstation import SwingStationAPI, missing_swingstation_key
from mini_app_polis.tidal import TidalAPI, TidalTokenExpired

import music_history_cog.config as config
from music_history_cog._pipeline_eval import (
    REPO,
    RunReport,
    get_prefect_logger,
)
from music_history_cog._shared_deadline import shared_deadline_passed
from music_history_cog.ingest_to_api import (
    build_ingest_payload,
    read_tracks_from_sheet,
)
from music_history_cog.rematch import rematch_due, rematch_sets
from music_history_cog.repair import (
    name_problem,
    parse_set_name,
    repair_recent_sets,
    set_name,
)
from music_history_cog.run_lists import RunLists
from music_history_cog.spotify_sync import (
    get_spotify_client,
    missing_spotify_credentials,
    push_playlists_to_api,
    reauth_url,
    sync_set_to_spotify,
)
from music_history_cog.swingstation_publish import (
    publish_sets,
    pull_stats,
    venue_aliases,
)
from music_history_cog.tidal_sync import (
    get_tidal_client,
    missing_tidal_settings,
    push_tidal_playlists_to_api,
    sign_in_url,
    sync_set_to_tidal,
)

log = logger_mod.get_logger()

#: Put on a CSV whose name does not give a real date and a venue, once the
#: run report has named it: later sweeps pass over it until it is renamed.
RENAME_PREFIX = "RENAME_"


@dataclass
class CsvPipelineStats:
    """Counters for a process_new_files run (used for AI evaluation)."""

    sets_attempted: int = 0
    sets_imported: int = 0
    sets_failed: int = 0
    sets_skipped_non_csv: int = 0
    skipped_bad_filename: int = 0
    duplicate_csv: int = 0
    total_tracks: int = 0
    failed_set_labels: list[str] = field(default_factory=list)
    #: The sets this run actually imported, by filename. The counter
    #: beside it says how many; only this says which, and "3 sets
    #: imported" is not something anyone can go and look at.
    imported_set_labels: list[str] = field(default_factory=list)
    ingest_attempted: int = 0
    ingest_failed: int = 0
    spotify_failed: int = 0
    #: Spotify refused the refresh token. Set once; every Spotify step
    #: after it is skipped rather than counted in spotify_failed, because
    #: none of them can work until the token is renewed.
    spotify_token_expired: bool = False
    #: When Spotify's refusal of the app ends (epoch seconds), if it refused
    #: this run. Like an expired token, every Spotify step after it is
    #: skipped; unlike one, nobody needs to act, so it is a note, not an issue.
    spotify_rate_limited_until: float | None = None
    #: TIDAL's counterparts, kept apart from Spotify's: either service can
    #: fail, or be switched off, without touching the other.
    tidal_failed: int = 0
    tidal_token_expired: bool = False
    #: CSVs left in the drop zone because their name does not give a real
    #: date and a venue: ``(filename, what is wrong)``.
    refused_names: list[tuple[str, str]] = field(default_factory=list)
    ingest_skipped_no_tracks: int = 0
    ingest_skipped_env_missing: int = 0
    #: The API client could not be imported or constructed. Distinct from
    #: ingest_skipped_env_missing, which is a configuration gap, and from
    #: ingest_failed, which means the API answered and said no.
    ingest_client_unavailable: int = 0
    #: Raised before the POST was attempted — reading the sheet or
    #: building the payload. Counted separately because the guard on the
    #: handler below only fires once ingest_attempted has moved.
    ingest_prepare_failed: int = 0
    track_read_failed: int = 0
    #: The Archive move failed after a successful upload. The set is
    #: imported; its CSV is still sitting in the source folder, where the
    #: next run will treat it as a duplicate.
    archive_move_failed: int = 0
    #: Something escaped the ingest or Spotify calls after the set had
    #: already uploaded and been counted. The set IS imported — this is
    #: not sets_failed, and conflating the two is what renamed a
    #: correctly imported CSV to FAILED_.
    post_import_failed: int = 0
    #: A non-CSV file could not be moved out of the input folder, so it
    #: will be seen again every run until someone moves it by hand.
    non_csv_move_failed: int = 0
    #: The duplicate check could not read the destination folder, so
    #: "is this already imported" has no answer this run.
    duplicate_check_failed: int = 0
    #: The ingest failed and the sheet uploaded for it could not be
    #: deleted. The CSV is FAILED_ and will be retried, but the leftover
    #: sheet makes the retry see a duplicate.
    rollback_failed: int = 0
    #: Repair pass (repair.py): sets put back in the API, set playlists
    #: recreated, jobs that failed (``(set, what)``), and jobs left for a
    #: later run by the per-run cap.
    repaired_ingest: list[str] = field(default_factory=list)
    repaired_playlists: list[str] = field(default_factory=list)
    repaired_tidal_playlists: list[str] = field(default_factory=list)
    repair_failures: list[tuple[str, str]] = field(default_factory=list)
    repairs_pending: int = 0
    #: Sets owed a playlist that matched no track (none made): skipped.
    repairs_unmatched: int = 0
    #: The run deadline passed during the repair pass or the playlist
    #: snapshot. Those steps never stop the run — its sets are imported and
    #: reported — so it is said here instead: a failure counted alongside
    #: may be the deadline refusing the call, and what was not reached is
    #: left for the next run.
    stopped_at_deadline: bool = False

    @property
    def repair_failed(self) -> int:
        """How many repair jobs failed this run: one per entry in repair_failures.

        A property rather than a counter field so the count and the named
        list it is reported from cannot disagree.
        """
        return len(self.repair_failures)

    @property
    def set_name_refused(self) -> int:
        """How many CSVs were refused for their name: one per refused_names."""
        return len(self.refused_names)

    #: SwingStation (swingstation_publish.py): sets published, failures
    #: ``(set, what)``, sets skipped for a venue with no event
    #: ``(set, venue)``, sets left for later, and the daily limit reached.
    swingstation_published: list[str] = field(default_factory=list)
    swingstation_failures: list[tuple[str, str]] = field(default_factory=list)
    swingstation_unmapped: list[tuple[str, str]] = field(default_factory=list)
    #: Sets SwingStation cannot take: Spotify matched none of their tracks.
    swingstation_no_playlist: list[str] = field(default_factory=list)
    swingstation_pending: int = 0
    swingstation_daily_limit: bool = False
    #: The daily re-match (rematch.py): sets whose playlist gained tracks,
    #: sets republished to SwingStation, and failures ``(set, what)``.
    rematch_refilled: list[str] = field(default_factory=list)
    rematch_republished: list[str] = field(default_factory=list)
    rematch_failures: list[tuple[str, str]] = field(default_factory=list)
    #: The SwingStation totals stored this run, when a reading was due.
    swingstation_totals: dict[str, float] | None = None
    #: The stats reading was due and could not be taken or stored.
    swingstation_stats_failed: int = 0

    @property
    def swingstation_failed(self) -> int:
        """SwingStation publishes that failed: one per swingstation_failures."""
        return len(self.swingstation_failures)

    @property
    def rematch_failed(self) -> int:
        """Re-match failures: one per rematch_failures."""
        return len(self.rematch_failures)

    @property
    def swingstation_unmapped_venue(self) -> int:
        """Sets skipped because their venue has no SwingStation event."""
        return len(self.swingstation_unmapped)


def _real_issue(stats: CsvPipelineStats) -> bool:
    """Whether this run produced anything a human should look at.

    A set that was never offered to the API is not a set that succeeded.
    ``ingest_skipped_env_missing`` and ``ingest_client_unavailable`` both
    mean the whole ingest path was a no-op for this run, which is
    precisely the state that must not be reported as SUCCESS:
    ``ingest_failed`` stays 0 because nothing was ever attempted, and a
    severity derived only from failures reads that as a clean run.
    """
    return (
        stats.sets_failed > 0
        or stats.ingest_failed > 0
        or stats.ingest_prepare_failed > 0
        or stats.ingest_skipped_env_missing > 0
        or stats.ingest_client_unavailable > 0
        or stats.spotify_failed > 0
        or stats.spotify_token_expired
        or stats.tidal_failed > 0
        or stats.tidal_token_expired
        or stats.set_name_refused > 0
        or stats.track_read_failed > 0
        or stats.archive_move_failed > 0
        or stats.non_csv_move_failed > 0
        or stats.duplicate_check_failed > 0
        or stats.post_import_failed > 0
        or stats.rollback_failed > 0
        or stats.repair_failed > 0
        or stats.swingstation_failed > 0
        or stats.swingstation_stats_failed > 0
        or stats.rematch_failed > 0
        or stats.swingstation_unmapped_venue > 0
        or stats.stopped_at_deadline
    )


#: What can go wrong, in the order it is reported: the counter's name on
#: :class:`CsvPipelineStats`, and the note that says why it matters where
#: the name alone does not. One list so the run report and the warning
#: text cannot drift — they were two hand-written sequences of the same
#: twelve facts, and only one of them ever got a new entry.
_ISSUE_FIELDS: tuple[tuple[str, str | None], ...] = (
    ("sets_failed", None),
    ("ingest_failed", None),
    ("ingest_prepare_failed", None),
    ("ingest_skipped_env_missing", "KAIANO_API_BASE_URL unset — nothing was sent"),
    ("ingest_client_unavailable", "API client could not be built — nothing was sent"),
    ("spotify_failed", None),
    # Its note carries the re-auth link, so it is built in _issue_counts.
    ("spotify_token_expired", None),
    ("tidal_failed", None),
    # Its note carries the sign-in link, built in _issue_counts.
    ("tidal_token_expired", None),
    ("set_name_refused", None),
    ("track_read_failed", None),
    (
        "archive_move_failed",
        "CSV left in the source folder — next run will see it as a duplicate",
    ),
    (
        "non_csv_move_failed",
        "file left in the input folder and will be retried every run",
    ),
    (
        "duplicate_check_failed",
        "flagged possible_duplicate_ rather than risk a double import",
    ),
    ("post_import_failed", "set imported; a playlist sync raised afterwards"),
    (
        "rollback_failed",
        "sheet left in the year folder after a failed ingest — delete it by "
        "hand, or the retry will flag the CSV possible_duplicate_",
    ),
    (
        "stopped_at_deadline",
        "run deadline passed during the repair pass or playlist snapshot — "
        "failures here may be the deadline; the rest is left for the next run",
    ),
    ("repair_failed", "tried again next run"),
    ("swingstation_failed", "tried again next run"),
    ("swingstation_stats_failed", "tried again next run"),
    ("rematch_failed", "tried again at the next day's re-match"),
    (
        "swingstation_unmapped_venue",
        "venue has no SwingStation event: add it to SWINGSTATION_NEW_EVENTS",
    ),
)


def _issue_counts(stats: CsvPipelineStats) -> list[tuple[str, int, str | None]]:
    """Every non-zero problem this run had, as ``(reason, count, note)``."""
    out: list[tuple[str, int, str | None]] = []
    for name, note in _ISSUE_FIELDS:
        count = int(getattr(stats, name, 0) or 0)
        if count:
            if name == "spotify_token_expired":
                note = _token_expired_note()
            elif name == "tidal_token_expired":
                note = _tidal_token_expired_note()
            out.append((name, count, note))
    return out


def _token_expired_note() -> str:
    """What to do about an expired Spotify token, with the link when known."""
    url = reauth_url()
    return "Spotify token expired — " + (
        f"re-authorise: {url}"
        if url
        else "run scripts/get_spotify_refresh_token.py to renew it"
    )


def _tidal_token_expired_note() -> str:
    """What to do about an expired TIDAL token, with the link when known."""
    url = sign_in_url()
    return "TIDAL token expired — " + (
        f"sign in again: {url}" if url else "sign in again through the API"
    )


def _warn_parts(stats: CsvPipelineStats) -> list[str]:
    """The ``k=v`` fragments naming what went wrong, in a fixed order."""
    return [
        f"{reason}={count}" + (f" ({note})" if note else "")
        for reason, count, note in _issue_counts(stats)
    ]


def _common_eval(stats: CsvPipelineStats) -> dict:
    """The counters carried on the run report, whatever its severity."""
    return {
        "sets_imported": stats.sets_imported,
        "sets_failed": stats.sets_failed,
        "sets_skipped": stats.sets_skipped_non_csv,
        "total_tracks": stats.total_tracks,
        "failed_set_labels": list(stats.failed_set_labels),
        # Not "nothing failed" — "something was attempted and none of it
        # failed". Zero failures out of zero attempts is not a success.
        "api_ingest_success": (
            stats.ingest_attempted > 0
            and stats.ingest_failed == 0
            and stats.ingest_prepare_failed == 0
        ),
        "sets_attempted": stats.sets_attempted,
        "collection_update": False,
        "unrecognized_filename_skips": stats.skipped_bad_filename,
        "duplicate_csv_count": stats.duplicate_csv,
        "ingest_skipped_no_tracks": stats.ingest_skipped_no_tracks,
        "ingest_skipped_env_missing": stats.ingest_skipped_env_missing,
        "ingest_client_unavailable": stats.ingest_client_unavailable,
        "ingest_prepare_failed": stats.ingest_prepare_failed,
        "ingest_attempted": stats.ingest_attempted,
        "ingest_failed": stats.ingest_failed,
        "spotify_failed": stats.spotify_failed,
        "spotify_token_expired": stats.spotify_token_expired,
        "tidal_failed": stats.tidal_failed,
        "tidal_token_expired": stats.tidal_token_expired,
        "set_name_refused": stats.set_name_refused,
        "track_read_failed": stats.track_read_failed,
        "archive_move_failed": stats.archive_move_failed,
        "non_csv_move_failed": stats.non_csv_move_failed,
        "duplicate_check_failed": stats.duplicate_check_failed,
        "post_import_failed": stats.post_import_failed,
        "rollback_failed": stats.rollback_failed,
        "repair_failed": stats.repair_failed,
        "repairs_pending": stats.repairs_pending,
        "repairs_unmatched": stats.repairs_unmatched,
        "swingstation_published": len(stats.swingstation_published),
        "swingstation_failed": stats.swingstation_failed,
        "swingstation_pending": stats.swingstation_pending,
        "swingstation_no_playlist": len(stats.swingstation_no_playlist),
        "stopped_at_deadline": stats.stopped_at_deadline,
    }


def _marked_for_rename(filename: str) -> bool:
    """Whether an earlier sweep refused this file for its name."""
    return filename.lower().startswith(RENAME_PREFIX.lower())


def _mark_for_rename(g: GoogleAPI, files: list[dict]) -> None:
    """Mark refused CSVs ``RENAME_``, so later sweeps do not report them again.

    Called once the run report has named them: a run stopped before its
    report leaves them unmarked, and the redelivery reports them. Outside the
    run deadline, so a run that used up its time still marks what it reported.
    """
    logger = get_prefect_logger()
    for file_metadata in files:
        name = file_metadata["name"]
        try:
            with without_run_deadline():
                g.drive.rename_file(file_metadata["id"], f"{RENAME_PREFIX}{name}")
        except Exception as exc:
            logger.error("Could not mark %s for renaming: %s", name, exc)


def normalize_prefixes_in_source(drive) -> None:
    """Remove leading status prefixes from files in the CSV source folder.

    If a file name starts with 'FAILED_', 'possible_duplicate_', or 'Copy of ' (case-insensitive),
    this will attempt to rename it to the stripped base name, but only if that target name does
    not already exist in the source folder.

    A file marked ``RENAME_`` loses the prefix only once the rest of its name
    is a set's name.

    This function expects the new Drive facade / DriveFacade interface.
    """

    FAILED_PREFIX = "FAILED_"
    POSSIBLE_DUPLICATE_PREFIX = "possible_duplicate_"
    COPY_OF_PREFIX = "Copy of "

    try:
        log.debug("normalize_prefixes_in_source: listing source folder files")
        files = drive.list_files(
            config.CSV_SOURCE_FOLDER_ID, include_folders=False, trashed=False
        )
        log.info(f"normalize_prefixes_in_source: found {len(files)} files to inspect")

        # Build a quick lookup of names already present in the folder
        existing_names = {f.name for f in files if f.name}

        for f in files:
            original_name = f.name or ""
            lower = original_name.lower()
            prefix = None

            if lower.startswith(FAILED_PREFIX.lower()):
                prefix = original_name[: len(FAILED_PREFIX)]
            elif lower.startswith(POSSIBLE_DUPLICATE_PREFIX.lower()):
                prefix = original_name[: len(POSSIBLE_DUPLICATE_PREFIX)]
            elif lower.startswith(COPY_OF_PREFIX.lower()):
                prefix = original_name[: len(COPY_OF_PREFIX)]
            elif _marked_for_rename(original_name):
                rest = original_name[len(RENAME_PREFIX) :]
                if name_problem(set_name(rest)) is None:
                    prefix = original_name[: len(RENAME_PREFIX)]

            if not prefix:
                continue

            new_name = original_name[len(prefix) :]
            if not new_name:
                log.warning(
                    f"normalize_prefixes_in_source: derived empty new name for {original_name}, skipping"
                )
                continue

            if new_name in existing_names:
                log.info(
                    f"normalize_prefixes_in_source: target name '{new_name}' already exists in source folder — leaving '{original_name}' as-is"
                )
                continue

            try:
                log.info(
                    f"normalize_prefixes_in_source: renaming '{original_name}' -> '{new_name}'"
                )
                drive.rename_file(f.id, new_name)
                # Keep our local set consistent for subsequent checks in this run
                existing_names.discard(original_name)
                existing_names.add(new_name)
            except Exception as e:
                log.error(
                    f"normalize_prefixes_in_source: failed to rename {original_name}: {e}"
                )

    except Exception as e:
        log.error(f"normalize_prefixes_in_source: unexpected error: {e}")


# --- Utility: remove summary file for a given year ---
def remove_summary_file_for_year(g: GoogleAPI, year: str) -> None:
    """Remove the summary sheet for the given year from Drive if it exists."""
    try:
        summary_folder_id = g.drive.ensure_folder(
            config.DJ_SETS_FOLDER_ID, config.SUMMARY_FOLDER_NAME
        )
        summary_name = f"{year} Summary"

        # List files in the Summary folder and delete any exact name matches
        files = g.drive.list_files(
            summary_folder_id, include_folders=False, trashed=False
        )
        for f in files:
            if (f.name or "") == summary_name:
                g.drive.delete_file(f.id)
                log.info(
                    f"🗑️ Deleted existing summary file '{summary_name}' for year {year}"
                )
    except Exception as e:
        log.error(f"Failed to remove summary file for year {year}: {e}")


# --- Utility: check for duplicate base filename in a folder ---
def file_exists_with_base_name(
    g: GoogleAPI, folder_id: str, base_name: str
) -> bool | None:
    """Whether a file with this base name exists — or None if unknown.

    Three answers, not two. Returning False on a failed listing made a
    Drive rate limit indistinguishable from an empty folder, and the
    caller then imported a set it already had. None says "I could not
    find out", which is a different thing from "it is not there" and the
    caller has to decide what to do about it.
    """
    try:
        candidates = g.drive.list_files(folder_id, include_folders=False, trashed=False)
    except Exception as e:
        log.error(f"Error checking for duplicates in folder {folder_id}: {e}")
        return None
    return any(os.path.splitext(f.name or "")[0] == base_name for f in candidates)


def rename_file_as_duplicate(g: GoogleAPI, file_id: str, filename: str) -> None:
    """Rename a file with a possible_duplicate_ prefix to flag it for review."""
    try:
        new_name = f"possible_duplicate_{filename}"
        g.drive.rename_file(file_id, new_name)
        log.info(f"✏️ Renamed original to '{new_name}'")
    except Exception as rename_exc:
        log.error(f"Failed to rename original to possible_duplicate_: {rename_exc}")


def process_non_csv_file(
    g: GoogleAPI,
    file_metadata: dict,
    year: str,
    stats: CsvPipelineStats | None = None,
) -> None:
    """Move a non-CSV file that starts with a year into the correct year folder."""
    filename = file_metadata["name"]
    file_id = file_metadata["id"]
    log.info(f"\n📄 Moving non-CSV file that starts with year: {filename}")
    try:
        year_folder_id = g.drive.ensure_folder(config.DJ_SETS_FOLDER_ID, year)
        base_name = os.path.splitext(filename)[0]
        exists = file_exists_with_base_name(g, year_folder_id, base_name)
        if exists is None and stats is not None:
            stats.duplicate_check_failed += 1
        if exists is not False:
            rename_file_as_duplicate(g, file_id, filename)
            if stats is not None:
                stats.sets_skipped_non_csv += 1
            return

        g.drive.move_file(
            file_id, new_parent_id=year_folder_id, remove_from_parents=True
        )
        log.info(f"📦 Moved original file to {year} subfolder: {filename}")
        remove_summary_file_for_year(g, year)
        if stats is not None:
            stats.sets_skipped_non_csv += 1
    except Exception as e:
        log.error(f"Failed to move non-CSV file {filename}: {e}")
        if stats is not None:
            stats.non_csv_move_failed += 1


def _extract_year_from_filename(filename: str) -> str | None:
    log.debug(f"extract_year_from_filename called with filename: {filename}")
    match = re.match(r"(\d{4})[-_]", filename)
    year = match.group(1) if match else None
    log.debug(f"Extracted year: {year} from filename: {filename}")
    return year


def _normalize_csv(file_path: str) -> None:
    """
    Normalize a CSV file before upload.

    This does the following, in order:
    1) Removes a leading `sep=...` line if present (case-insensitive).
    2) Drops empty / whitespace-only lines.
    3) Normalizes runs of whitespace at a text level.

    NOTE: This does NOT parse CSV structure.
    """
    logger = get_prefect_logger()
    logger.debug(f"normalize_csv called with file_path: {file_path} - reading file")

    with open(file_path) as f:
        lines = f.readlines()

    cleaned_lines: list[str] = []
    for i, line in enumerate(lines):
        # Strip whitespace and any UTF-8 BOM (Excel often writes BOM + sep=,)
        raw = line.strip().lstrip("\ufeff")

        # Drop empty lines
        if not raw:
            continue

        # Drop Excel-style separator hint (e.g. "sep=,") if it appears as the first line
        if i == 0 and raw.lower().startswith("sep="):
            logger.info(f"Removed CSV separator hint line: {raw}")
            continue

        cleaned = re.sub(r"\s+", " ", raw)
        cleaned_lines.append(cleaned)

    logger.debug(f"Lines after cleaning: {len(cleaned_lines)}")

    with open(file_path, "w") as f:
        f.write("\n".join(cleaned_lines))

    logger.debug(f"✅ Normalized: {file_path}")


def _upload_csv_to_sheets(
    g: GoogleAPI,
    temp_path: str,
    year_folder_id: str,
    year: str,
    filename: str,
    stats: CsvPipelineStats | None = None,
) -> str:
    """Upload normalized CSV as a Google Sheet, apply formatting, invalidate summary.

    Stopped by the deadline after the upload, the sheet is rolled back
    before the stop goes on up: left behind, the redelivery would take the
    CSV for a duplicate of it.
    """
    logger = get_prefect_logger()
    # Named from the Drive file, not the temp path, which is a fixed name.
    sheet_id = g.drive.upload_csv_as_google_sheet(
        temp_path, parent_id=year_folder_id, dest_name=filename
    )
    logger.debug("Uploaded sheet ID: %s", sheet_id)
    try:
        g.sheets.formatter.apply_formatting_to_sheet(sheet_id)
        remove_summary_file_for_year(g, year)
    except (RunOutOfTime, RunDeadlineReached):
        _roll_back_upload(g, sheet_id, filename, stats)
        raise
    logger.debug("upload-to-sheets complete for %s", filename)
    return sheet_id


IngestOutcome = Literal["sent", "skipped", "failed"]


def _ingest_set_to_api(
    spreadsheet_id: str,
    set_date: str,
    venue: str,
    label: str,
    g: GoogleAPI,
    stats: CsvPipelineStats | None = None,
    tracks: list[dict] | None = None,
) -> IngestOutcome:
    """Send one newly uploaded set to api-kaianolevine-com.

    Never raises. Returns what happened, because the caller archives the
    CSV only when the API has the set: ``"sent"``; ``"skipped"`` when there
    was nothing to send (no tracks); ``"failed"`` when the set should have
    reached the API and did not — including no base URL or no client,
    which send nothing just as surely as a 5xx does.

    ``tracks`` are the sheet's rows when the caller has already read them;
    otherwise they are read here.
    """
    logger = get_prefect_logger()

    # The same variable the client below will read: _DEV outside
    # production. Gating on the unsuffixed name skipped every ingest in a
    # correctly configured development run.
    if not api_base_url():
        logger.warning(
            "%s not set — skipping API ingest for %s",
            env_var_name("KAIANO_API_BASE_URL"),
            label,
        )
        if stats is not None:
            stats.ingest_skipped_env_missing += 1
        return "failed"

    try:
        from mini_app_polis.api.errors import KaianoApiError

        from .api_client import api_client
    except Exception as e:
        logger.warning(
            "⚠️ API client not available; skipping ingest for %s: %s", label, e
        )
        if stats is not None:
            stats.ingest_client_unavailable += 1
        return "failed"

    # Per call, not read off the run-wide counter: once any earlier set had
    # been attempted, that counter made this set's pre-POST failure look
    # like a rejected POST.
    attempted = False
    try:
        if tracks is None:
            tracks = read_tracks_from_sheet(g, spreadsheet_id)
        payload = build_ingest_payload(
            set_date=set_date,
            venue=venue,
            source_file=label,
            tracks=tracks,
        )
        final_tracks = payload.tracks
        if not final_tracks:
            logger.warning("⚠️ No tracks to ingest for %s", label)
            if stats is not None:
                stats.ingest_skipped_no_tracks += 1
            return "skipped"

        attempted = True
        if stats is not None:
            stats.ingest_attempted += 1
        client = api_client()
        client.ingest(payload)
        logger.info("✅ Ingested to API: %s (%d tracks)", label, len(final_tracks))
        return "sent"
    except KaianoApiError as e:
        if stats is not None:
            stats.ingest_failed += 1
        logger.error("❌ API ingest failed for %s: %s", label, e)
        return "failed"
    except Exception as e:
        if stats is not None:
            # Which side of the POST this landed on decides which counter
            # moves, but both are failures.
            if attempted:
                stats.ingest_failed += 1
            else:
                stats.ingest_prepare_failed += 1
        logger.error("❌ Unexpected error during API ingest for %s: %s", label, e)
        return "failed"


def _sync_set_to_spotify(
    sheet_id: str,
    set_name: str,
    label: str,
    g: GoogleAPI,
    lists: RunLists,
    stats: CsvPipelineStats | None = None,
    tracks: list[dict] | None = None,
) -> None:
    logger = get_prefect_logger()

    missing = missing_spotify_credentials()
    if missing:
        logger.warning(
            "Spotify credentials incomplete (%s not set) — "
            "skipping Spotify sync for %s",
            ", ".join(missing),
            label,
        )
        return

    if stats is not None and stats.spotify_token_expired:
        # Already reported once this run; every further try fails the same way.
        logger.warning("Spotify token expired — skipping Spotify sync for %s", label)
        return

    try:
        sp = get_spotify_client()
        if sp is None:
            # Credentials are present, so this is a client that would not
            # build, and it says so here rather than only in
            # get_spotify_client's own log line.
            logger.error(
                "❌ Spotify client could not be initialized — "
                "skipping Spotify sync for %s",
                label,
            )
            if stats is not None:
                stats.spotify_failed += 1
            return

        if tracks is None:
            tracks = read_tracks_from_sheet(g, sheet_id)
        outcome = sync_set_to_spotify(sp, set_name, tracks, playlists=lists.spotify(sp))
        if outcome.token_expired:
            _record_token_expired(stats)
        elif not outcome.ok:
            logger.error(
                "❌ Spotify sync failed for %s: %s",
                label,
                outcome.detail,
            )
            if stats is not None:
                stats.spotify_failed += 1
        # The full playlist snapshot is not pushed here: the flow-level
        # push runs unconditionally and covers this, with one enumeration
        # and one POST per run rather than one per file.
    except SpotifyTokenExpired:
        _record_token_expired(stats)
    except Exception as e:
        logger.error("❌ Spotify sync failed for %s: %s", label, e)
        if stats is not None:
            stats.spotify_failed += 1


def _spotify_rate_limited(stats: CsvPipelineStats) -> bool:
    """Whether Spotify refuses the app now; records when the refusal ends."""
    until = rate_limited_until()
    if until is None:
        return False
    if stats.spotify_rate_limited_until is None:
        get_prefect_logger().warning(
            "⚠️ Spotify rate limit until %s — Spotify steps skipped this run",
            _local_time(until),
        )
    stats.spotify_rate_limited_until = until
    return True


def _local_time(epoch: float) -> str:
    """``epoch`` as a time of day where the sets are played, e.g. 12:34 CST."""
    when = dt.datetime.fromtimestamp(epoch, ZoneInfo(config.TIMEZONE))
    return when.strftime("%H:%M %Z")


def _record_token_expired(stats: CsvPipelineStats | None) -> None:
    """Note that Spotify refused the refresh token, logging it once per run."""
    if stats is not None and stats.spotify_token_expired:
        return
    url = reauth_url()
    get_prefect_logger().error(
        "❌ Spotify refresh token expired — re-authorise%s",
        f": {url}" if url else " with scripts/get_spotify_refresh_token.py",
    )
    if stats is not None:
        stats.spotify_token_expired = True


def _sync_set_to_tidal(
    sheet_id: str,
    set_name: str,
    label: str,
    g: GoogleAPI,
    lists: RunLists,
    stats: CsvPipelineStats | None = None,
    tracks: list[dict] | None = None,
) -> None:
    """Publish one set to TIDAL, as _sync_set_to_spotify does to Spotify.

    Never raises, and counts only TIDAL's counters.
    """
    logger = get_prefect_logger()
    missing = missing_tidal_settings()
    if missing:
        logger.warning(
            "TIDAL settings incomplete (%s not set) — skipping TIDAL sync for %s",
            ", ".join(missing),
            label,
        )
        return
    if stats is not None and stats.tidal_token_expired:
        logger.warning("TIDAL token expired — skipping TIDAL sync for %s", label)
        return
    try:
        td = get_tidal_client()
        if td is None:
            # get_tidal_client has logged why, as an error; this says what
            # it costs.
            logger.warning(
                "TIDAL client could not be initialized — skipping TIDAL sync for %s",
                label,
            )
            if stats is not None:
                stats.tidal_failed += 1
            return
        if tracks is None:
            tracks = read_tracks_from_sheet(g, sheet_id)
        outcome = sync_set_to_tidal(td, set_name, tracks, playlists=lists.tidal(td))
        if outcome.token_expired:
            _record_tidal_token_expired(stats)
        elif not outcome.ok:
            logger.error("❌ TIDAL sync failed for %s: %s", label, outcome.detail)
            if stats is not None:
                stats.tidal_failed += 1
    except Exception as e:
        logger.error("❌ TIDAL sync failed for %s: %s", label, e)
        if stats is not None:
            stats.tidal_failed += 1


def _record_tidal_token_expired(stats: CsvPipelineStats | None) -> None:
    """Note that TIDAL refused the refresh token, logging it once per run."""
    if stats is not None and stats.tidal_token_expired:
        return
    get_prefect_logger().error("❌ %s", _tidal_token_expired_note())
    if stats is not None:
        stats.tidal_token_expired = True


def _file_already_in_folder(g: GoogleAPI, file_id: str, folder_id: str) -> bool:
    """Return True if file_id is currently parented under folder_id.

    Makes archive-step moves idempotent: if a prior run of
    process_csv_file archived the file before a later task failed,
    the retry must not crash on "file missing from source parent."

    Best-effort — on any metadata-fetch error, returns False so the
    caller falls through to the normal move path (which will surface
    any real Drive API error).
    """
    try:
        meta = g.drive.service.files().get(fileId=file_id, fields="parents").execute()
        parents = meta.get("parents", []) or []
        return folder_id in parents
    except Exception as exc:
        log.warning(
            "Could not read Drive parents for file_id=%s: %s. Falling through to move.",
            file_id,
            exc,
        )
        return False


def _mark_failed(
    g: GoogleAPI,
    file_id: str,
    filename: str,
    stats: CsvPipelineStats | None,
) -> None:
    """Count a set as failed and rename its CSV FAILED_ for the next run.

    Counted before the rename, not after. Whatever broke the set — a Drive
    quota, an auth expiry — usually breaks the rename too, and a failed set
    that reports SUCCESS is worse than a file left unrenamed.
    """
    logger = get_prefect_logger()
    if stats is not None:
        stats.sets_failed += 1
        stats.failed_set_labels.append(os.path.splitext(filename)[0])
    try:
        failed_name = f"FAILED_{filename}"
        g.drive.rename_file(file_id, failed_name)
        logger.info(f"✏️ Renamed original to '{failed_name}'")
    except Exception as rename_exc:
        logger.error(f"Failed to rename original to FAILED_: {rename_exc}")


def _roll_back_upload(
    g: GoogleAPI,
    sheet_id: str,
    filename: str,
    stats: CsvPipelineStats | None,
) -> None:
    """Delete a sheet this run uploaded for a set it did not finish.

    The sheet is this run's own derivative of the CSV. Left behind, the
    retry would find it, take the CSV for a duplicate and never ingest the
    set — so a set is either uploaded, ingested and archived, or none of
    them.

    Outside the run deadline: a rollback is often *because* the run is out
    of time, and the shared library would refuse the delete past it.
    ``RunOutOfTime`` still bounds it.
    """
    logger = get_prefect_logger()
    try:
        with without_run_deadline():
            g.drive.delete_file(sheet_id)
        logger.info("↩️ Removed the sheet uploaded for %s", filename)
    except Exception as exc:
        logger.error(
            "Could not remove the sheet uploaded for %s (sheet_id=%s): %s",
            filename,
            sheet_id,
            exc,
        )
        if stats is not None:
            stats.rollback_failed += 1


def process_csv_file(
    g: GoogleAPI,
    file_metadata: dict,
    year: str,
    stats: CsvPipelineStats | None = None,
    lists: RunLists | None = None,
) -> str:
    """Process one CSV. Returns imported | failed | duplicate.

    The download goes to a private directory under a fixed file name, and
    the directory goes when this returns, however it returns. The Drive
    name stays out of the path, since a "/" in it (a venue like
    "AC/DC Night") would point the download at a directory that does not
    exist.
    """
    with tempfile.TemporaryDirectory(
        prefix="music-history-cog-", ignore_cleanup_errors=True
    ) as temp_dir:
        return _process_csv_at(
            g,
            file_metadata,
            year,
            stats,
            os.path.join(temp_dir, "set.csv"),
            lists or RunLists(g),
        )


def _process_csv_at(
    g: GoogleAPI,
    file_metadata: dict,
    year: str,
    stats: CsvPipelineStats | None,
    temp_path: str,
    lists: RunLists,
) -> str:
    """:func:`process_csv_file`, downloading to ``temp_path``."""
    logger = get_prefect_logger()
    filename = file_metadata["name"]
    file_id = file_metadata["id"]
    logger.info(f"\n🚧 Processing: {filename}")

    try:
        base_name = os.path.splitext(filename)[0]
        parsed = parse_set_name(base_name)
        if parsed is None:
            # The sweep refuses such a file before it gets here.
            raise ValueError(f"not a set's name: {name_problem(base_name)}")
        set_date, venue = parsed

        g.drive.download_file(file_id, temp_path)
        _normalize_csv(temp_path)
        logger.info(f"Downloaded and normalized file: {filename}")

        year_folder_id = g.drive.ensure_folder(config.DJ_SETS_FOLDER_ID, year)
        exists = file_exists_with_base_name(g, year_folder_id, base_name)
        if exists is None and shared_deadline_passed():
            # The check was refused, not inconclusive. Nothing is written
            # yet; stop, and the redelivery checks again.
            raise RunOutOfTime(f"run deadline reached checking {filename}")
        if exists is None and stats is not None:
            stats.duplicate_check_failed += 1
        if exists is not False:
            logger.warning(
                f"⚠️ Destination already contains file with base name '{base_name}' in year folder {year_folder_id}. Marking original as possible duplicate and skipping."
            )
            rename_file_as_duplicate(g, file_id, filename)
            if stats is not None:
                stats.duplicate_csv += 1
            return "duplicate"

        sheet_id = _upload_csv_to_sheets(
            g, temp_path, year_folder_id, year, filename, stats
        )

        # Ingest before archive. The CSV leaves the drop zone only once the
        # API has the set: archived first, a rejected POST left the set in
        # Sheets and nowhere else, with nothing that would ever retry it.
        try:
            # Read once: the ingest, the run's counters and the Spotify sync
            # all work from these rows. None leaves each to read its own.
            tracks: list[dict] | None
            try:
                tracks = read_tracks_from_sheet(g, sheet_id)
            except Exception as track_exc:
                logger.warning(
                    "Could not read tracks from new sheet %s: %s", sheet_id, track_exc
                )
                if stats is not None:
                    stats.track_read_failed += 1
                tracks = None

            outcome = _ingest_set_to_api(
                spreadsheet_id=sheet_id,
                set_date=set_date.isoformat(),
                venue=venue,
                label=base_name,
                g=g,
                stats=stats,
                tracks=tracks,
            )
        except (RunOutOfTime, RunDeadlineReached) as exc:
            # Stopped between upload and archive. Undo the upload so the
            # redelivery finds the CSV, not a duplicate of it.
            _roll_back_upload(g, sheet_id, filename, stats)
            if isinstance(exc, RunDeadlineReached):
                raise RunOutOfTime(
                    f"run deadline reached ingesting {filename}"
                ) from exc
            raise

        if outcome != "sent" and shared_deadline_passed():
            # The deadline passed during the ingest and was swallowed on
            # the way: a refused sheet read comes back as no tracks
            # ("skipped"), a refused read inside the ingest as "failed".
            # Neither is what happened to the set. Treat it as the stop
            # above.
            _roll_back_upload(g, sheet_id, filename, stats)
            raise RunOutOfTime(
                f"run deadline reached before {filename} reached the API"
            )

        if outcome == "failed":
            _roll_back_upload(g, sheet_id, filename, stats)
            _mark_failed(g, file_id, filename, stats)
            return "failed"

        if stats is not None:
            stats.sets_imported += 1
            stats.total_tracks += len(tracks or [])

        # The set is in the API now; a failed move costs a duplicate flag
        # on the next run, not the set.
        try:
            archive_folder_id = g.drive.ensure_folder(year_folder_id, "Archive")
            if _file_already_in_folder(g, file_id, archive_folder_id):
                logger.info(
                    f"📦 Already archived: {filename} "
                    f"(file_id={file_id}). Skipping move — "
                    "likely a retry after partial-failure."
                )
            else:
                g.drive.move_file(
                    file_id,
                    new_parent_id=archive_folder_id,
                    remove_from_parents=True,
                )
                logger.info(f"📦 Moved original file to Archive subfolder: {filename}")
        except Exception as move_exc:
            logger.error(
                f"Failed to move original file to Archive subfolder: {move_exc}"
            )
            if stats is not None:
                stats.archive_move_failed += 1

        # Contained deliberately: the set is imported, so nothing from
        # here may reach the outer handler and re-brand it FAILED_.
        try:
            _sync_set_to_spotify(
                sheet_id=sheet_id,
                set_name=base_name,
                label=base_name,
                g=g,
                lists=lists,
                stats=stats,
                tracks=tracks,
            )
            # After Spotify's, and contained on its own: a TIDAL
            # failure counts only TIDAL's counters.
            _sync_set_to_tidal(
                sheet_id=sheet_id,
                set_name=base_name,
                label=base_name,
                g=g,
                lists=lists,
                stats=stats,
                tracks=tracks,
            )
        except Exception as post_exc:
            logger.error(
                "Post-import step raised for %s (set is imported): %s",
                base_name,
                post_exc,
                exc_info=True,
            )
            if stats is not None:
                stats.post_import_failed += 1

        return "imported"

    except Exception as e:
        if isinstance(e, RunDeadlineReached) or shared_deadline_passed():
            # Not a failure of this file: the run is out of time. Renamed
            # FAILED_, the redelivery would skip a set that is fine.
            raise RunOutOfTime(f"run deadline reached processing {filename}") from e
        logger.error(f"❌ Failed to upload or format {filename}: {e}")
        _mark_failed(g, file_id, filename, stats)
        return "failed"


def process_new_csv_files_flow(*, run_id: str | None = None) -> None:
    """Normalize new DJ set CSVs, upload to Google Sheets, archive, ingest to API.

    A sweep of the source folder, not one file: whatever is there is
    processed, so a trigger that arrives after its files were already
    handled finds nothing and reports an idle run.

    ``run_id`` is the queue message id when the Lambda worker runs this.
    Passed rather than resolved: ``get_run_id()`` cannot identify a Lambda
    run, so without it every report would arrive as ``"local-run"``.
    """
    started_at = monotonic()
    logger = get_prefect_logger()
    logger.info("Starting main process")
    g = GoogleAPI.from_env()

    # Normalize any leftover status prefixes before processing
    normalize_prefixes_in_source(g.drive)

    listed = g.drive.list_files(
        config.CSV_SOURCE_FOLDER_ID, include_folders=False, trashed=False
    )
    files = [{"id": f.id, "name": f.name} for f in listed]
    logger.info(f"Found {len(files)} files in source folder")

    stats = CsvPipelineStats()
    # What every step below works from, each list read once (run_lists.py).
    lists = RunLists(g)
    # Files refused for their name, marked once the report has gone.
    to_mark: list[dict] = []

    for file_metadata in files:
        filename = file_metadata["name"]
        # Between files, not mid-way through one. Past the shared deadline
        # every Drive call is refused, and the per-file ``except Exception``
        # blocks below would count each refusal as that file's failure and
        # carry on — to a run reported done, its message deleted, and the
        # files it never reached left with nothing to trigger them. Not a
        # cap on the sweep: with time left, every file is processed.
        if shared_deadline_passed():
            raise RunOutOfTime(f"run deadline reached before {filename}")
        logger.debug(f"Processing file: {filename}")

        if filename.lower().endswith(".csv"):
            if _marked_for_rename(filename):
                continue  # reported by the sweep that marked it
            problem = name_problem(set_name(filename))
            if problem is not None:
                logger.warning("⚠️ Not importing %s: %s", filename, problem)
                stats.sets_attempted += 1
                stats.refused_names.append((filename, problem))
                to_mark.append(file_metadata)
                continue

        year = _extract_year_from_filename(filename)
        if not year:
            logger.warning(f"⚠️ Skipping unrecognized filename format: {filename}")
            stats.skipped_bad_filename += 1
            continue

        # If the file is not a CSV but starts with a year, move it straight to the year folder
        if not filename.lower().endswith(".csv"):
            process_non_csv_file(g, file_metadata, year, stats)
            continue

        # At this point we only process CSVs
        stats.sets_attempted += 1
        # Read before the call so the handler below can tell which side of
        # the import the failure landed on. process_csv_file mutates this
        # same stats object, so once it has incremented sets_imported the
        # set IS imported — counting it in sets_failed as well would report
        # one file as both, and put a label in failed_set_labels for a set
        # that is sitting correctly in the Archive folder.
        imported_before = stats.sets_imported
        try:
            process_csv_file(g, file_metadata, year, stats, lists)
        except Exception as e:
            if stats.sets_imported > imported_before:
                logger.error(
                    "❌ Post-import step raised for %s (set is imported): %s",
                    filename,
                    e,
                    exc_info=True,
                )
                stats.post_import_failed += 1
            else:
                logger.error(
                    "❌ Unexpected error processing %s — continuing to next file: %s",
                    filename,
                    e,
                )
                stats.sets_failed += 1

        # Recorded here rather than inside process_csv_file, because this
        # is where the run already decides which side of the import a
        # file landed on. Both paths pass through: a set whose
        # post-import step raised is still imported, and still belongs in
        # the report as something this run created.
        if stats.sets_imported > imported_before:
            stats.imported_set_labels.append(filename)

    # The last file is past the check above: a refusal there was swallowed
    # the same way, and the repair pass and snapshot below would only
    # collect refusals.
    if shared_deadline_passed():
        raise RunOutOfTime("run deadline reached at the end of the sweep")

    logger.info(
        "✅ Done: %d CSVs, %d non-CSV files, %d skipped.",
        stats.sets_attempted,
        stats.sets_skipped_non_csv,
        stats.skipped_bad_filename,
    )

    # One Spotify client for the repair pass and the playlist snapshot.
    sp = None
    missing_credentials = missing_spotify_credentials()
    if stats.spotify_token_expired:
        logger.warning(
            "Spotify token expired — playlists not repaired, snapshot not pushed",
        )
    elif missing_credentials:
        logger.warning(
            "Spotify credentials incomplete (%s not set) — "
            "playlists not repaired, snapshot not pushed",
            ", ".join(missing_credentials),
        )
    else:
        sp = get_spotify_client()
        if sp is None:
            logger.error(
                "❌ Spotify client could not be initialized — "
                "playlists not repaired, snapshot not pushed",
            )
            stats.spotify_failed += 1
        else:
            # Authenticate now, so an expired token is reported once as
            # what it is, even on a run with no sets, rather than as a
            # listing failure in the repair pass and again in the snapshot.
            # After renewal the repair pass rebuilds the playlists missed.
            try:
                _ = sp.client
            except SpotifyTokenExpired:
                _record_token_expired(stats)
                sp = None
            except Exception:
                # Anything else surfaces in the steps below, as before.
                pass
    if sp is not None and _spotify_rate_limited(stats):
        sp = None

    # Finish what earlier runs left undone: recent sets missing from the
    # API or without their playlist (repair.py). Before the snapshot, so a
    # recreated playlist is in it. Sets this run imported are skipped —
    # their jobs ran minutes ago, and a failure there is next run's repair.
    td = _tidal_client_for_run(stats)
    repair = repair_recent_sets(
        g,
        lists,
        sp=sp,
        td=td,
        skip={set_name(label) for label in stats.imported_set_labels},
    )
    stats.repaired_ingest = repair.ingested
    stats.repaired_playlists = repair.published
    stats.repaired_tidal_playlists = repair.tidal_published
    if repair.tidal_token_expired:
        _record_tidal_token_expired(stats)
    stats.repair_failures = repair.failed
    stats.repairs_pending = repair.pending
    stats.repairs_unmatched = len(repair.unmatched)
    if shared_deadline_passed():
        stats.stopped_at_deadline = True
    # A limit that began in the repair pass leaves the re-match, SwingStation
    # and the snapshot alone too: each would only be refused.
    if sp is not None and _spotify_rate_limited(stats):
        sp = None

    # The daily re-match, before SwingStation: a set it refills is
    # republished there with replace.
    _rematch(g, stats, sp, lists)

    # SwingStation, after the repair pass so a rebuilt playlist is there to
    # publish, and only with a Spotify client: it publishes the playlist.
    _publish_to_swingstation(g, stats, sp, lists)

    # The playlist snapshot goes every run, new files or not — unless the
    # deadline has passed, when every Spotify call in it would be refused.
    if sp is not None and stats.stopped_at_deadline:
        logger.warning("⚠️ Run deadline passed — Spotify playlist snapshot skipped")
    elif sp is not None:
        try:
            push = push_playlists_to_api(lists.spotify(sp))
            if push is None:
                # A skip is not a push of None playlists.
                logger.warning(
                    "⚠️ Spotify playlist push skipped — KAIANO_API_BASE_URL not set",
                )
            else:
                upserted, unchanged = push
                logger.info(
                    "✅ Spotify playlist sync complete: %s upserted, %s unchanged",
                    upserted,
                    unchanged,
                )
        except Exception as e:
            logger.error("❌ Spotify playlist sync failed: %s", e)
            stats.spotify_failed += 1
        if shared_deadline_passed():
            stats.stopped_at_deadline = True

    # TIDAL's snapshot, every run, on its own client: a TIDAL failure here
    # never touches Spotify's counters, nor the reverse.
    _push_tidal_snapshot(stats, td, lists)

    # Whether this run had anything in front of it at all. A scheduled
    # sweep over an empty folder is an idle tick; a sweep that saw files
    # reports even when every one of them was skipped, because "there were
    # four files and nothing was imported" is the case that hides a bug.
    # A run that imported something is notable on its own — the outcomes
    # below say so — but this covers the run that saw four files and
    # imported none, which has no outcome to speak for it.
    saw_input = bool(
        stats.sets_attempted
        or stats.sets_skipped_non_csv
        or stats.skipped_bad_filename
        or stats.duplicate_csv
    )

    # Assembled rather than hand-written. The severity is derived from
    # the issues recorded below instead of chosen by ``_real_issue``,
    # which stays as the tested predicate other code reads; a run with
    # any issue is a WARN, which is the same answer.
    report = RunReport(
        flow_name="process-new-csv-files",
        repo=REPO,
        duration_sec=monotonic() - started_at,
        run_id=run_id,
    )
    report.ok(stats.sets_imported)
    for label in stats.imported_set_labels:
        report.created("dj set", label)
    report.count("tracks", stats.total_tracks)
    report.count("attempted", stats.sets_attempted)
    for name in stats.repaired_ingest:
        report.created("dj set in the API (repaired)", name)
    for name in stats.repaired_playlists:
        report.created("spotify playlist (repaired)", name)
    for name in stats.repaired_tidal_playlists:
        report.created("tidal playlist (repaired)", name)
    for name in stats.swingstation_published:
        report.created("swingstation set", name)
    for name in stats.rematch_refilled:
        report.created("spotify playlist (re-matched)", name)
    for name in stats.rematch_republished:
        report.created("swingstation set (republished)", name)
    if stats.swingstation_pending:
        report.count("swingstation_pending", stats.swingstation_pending)
    if stats.swingstation_no_playlist:
        # A count, not an issue: such a set can never be published, so it
        # is no one's to fix, and naming it every run would be noise.
        report.count("swingstation_no_playlist", len(stats.swingstation_no_playlist))
    if stats.swingstation_daily_limit:
        report.note("swingstation_daily_limit")
    if stats.spotify_rate_limited_until is not None:
        report.note(
            "spotify_rate_limited",
            f"until {_local_time(stats.spotify_rate_limited_until)}",
        )
    for key, value in (stats.swingstation_totals or {}).items():
        report.count(f"swingstation_{key}", value)
    if stats.repairs_pending:
        report.count("repairs_pending", stats.repairs_pending)
    if stats.repairs_unmatched:
        report.count("repairs_unmatched", stats.repairs_unmatched)
    if stats.duplicate_csv:
        report.note("duplicate_csv")
    if stats.skipped_bad_filename:
        report.note("unrecognized_filename")

    for reason, count, note in _issue_counts(stats):
        if reason == "set_name_refused":
            for name, problem in stats.refused_names:
                report.issue(
                    reason,
                    name,
                    detail=(
                        f"{problem}: rename it in the drop zone, as "
                        '"YYYY-MM-DD Venue.csv", and the next sweep imports it'
                    ),
                )
            continue
        if reason == "repair_failed":
            # Named, because "a repair failed" is no use without which.
            for name, what in stats.repair_failures:
                report.issue(reason, name, detail=what)
            continue
        if reason == "rematch_failed":
            for name, what in stats.rematch_failures:
                report.issue(reason, name, detail=what)
            continue
        if reason == "swingstation_failed":
            for name, what in stats.swingstation_failures:
                report.issue(reason, name, detail=what)
            continue
        if reason == "swingstation_unmapped_venue":
            for name, venue in stats.swingstation_unmapped:
                report.issue(
                    reason,
                    name,
                    detail=(
                        f"venue {venue}: put its address on the calendar "
                        "event, or add it to SWINGSTATION_NEW_EVENTS"
                    ),
                )
            continue
        for index in range(count):
            # The note rides on the first one only: it explains the
            # reason, not the instance, and repeating it once per count
            # is how one bad run fills the channel.
            report.issue(reason, note if index == 0 else None)

    report.send(notable=saw_input)
    _mark_for_rename(g, to_mark)


def _rematch(
    g: GoogleAPI, stats: CsvPipelineStats, sp: object | None, lists: RunLists
) -> None:
    """The day's re-match, in the run at REMATCH_HOUR. Never raises."""
    if sp is None or not rematch_due():
        return
    if stats.stopped_at_deadline or shared_deadline_passed():
        return
    ss = None if missing_swingstation_key() else SwingStationAPI.from_env()
    calendar = None
    if ss is not None:
        try:
            calendar = CalendarFacade.from_env()
        except Exception:  # noqa: BLE001 - start times fall back without it
            calendar = None
    result = rematch_sets(
        g,
        lists,
        sp=sp,
        ss=ss,
        calendar=calendar,
        aliases=venue_aliases() if ss is not None else None,
    )
    stats.rematch_refilled = result.refilled
    stats.rematch_republished = result.republished
    stats.rematch_failures = result.failed


def _publish_to_swingstation(
    g: GoogleAPI, stats: CsvPipelineStats, sp: object | None, lists: RunLists
) -> None:
    """Publish owed sets to SwingStation, and store its stats when due.
    Never raises.

    Skipped, quietly, without SWINGSTATION_API_KEY. Publishing also needs a
    Spotify client (it publishes the Spotify playlist); the stats do not.
    """
    if missing_swingstation_key():
        return
    if stats.stopped_at_deadline or shared_deadline_passed():
        get_prefect_logger().warning("⚠️ Run deadline passed — SwingStation skipped")
        stats.stopped_at_deadline = True
        return
    ss = SwingStationAPI.from_env()
    if ss is None:
        return
    if sp is not None:
        try:
            calendar = CalendarFacade.from_env()
        except Exception as exc:  # noqa: BLE001 - start times fall back without it
            get_prefect_logger().warning("Calendar not available: %s", exc)
            calendar = None
        try:
            # Imported here: a commons release without it still runs, reading
            # only the addresses calendar locations spell out.
            from mini_app_polis.google.places import PlacesFacade

            places = PlacesFacade.from_env()
        except Exception as exc:  # noqa: BLE001 - only addresses are read without it
            get_prefect_logger().warning("Places lookup not available: %s", exc)
            places = None
        result = publish_sets(
            g,
            lists,
            sp=sp,
            ss=ss,
            calendar=calendar,
            places=places,
            aliases=venue_aliases(),
        )
        stats.swingstation_published = result.published
        stats.swingstation_failures = result.failed
        stats.swingstation_unmapped = result.unmapped
        stats.swingstation_no_playlist = result.no_playlist
        stats.swingstation_pending = result.pending
        stats.swingstation_daily_limit = result.daily_limit

    try:
        totals = pull_stats(ss)
    except Exception as exc:  # noqa: BLE001 - reported, tried again next run
        get_prefect_logger().error("❌ SwingStation stats not stored: %s", exc)
        stats.swingstation_stats_failed += 1
    else:
        if totals is not None:
            stats.swingstation_totals = {
                "plays": totals.plays,
                "likes": totals.likes,
                "followers": totals.followers,
            }


def _tidal_client_for_run(stats: CsvPipelineStats) -> TidalAPI | None:
    """One TIDAL client for the repair pass and the snapshot, or None.

    None when TIDAL is not set up (skipped quietly), its token was already
    refused this run, or the client would not build (counted).
    """
    if stats.tidal_token_expired or missing_tidal_settings():
        return None
    td = get_tidal_client()
    if td is None:
        get_prefect_logger().warning(
            "TIDAL client could not be initialized — "
            "TIDAL playlists not repaired, snapshot not pushed"
        )
        stats.tidal_failed += 1
    return td


def _push_tidal_snapshot(
    stats: CsvPipelineStats, td: TidalAPI | None, lists: RunLists
) -> None:
    """Push the owner's TIDAL playlists to the API. Never raises."""
    logger = get_prefect_logger()
    if td is None or stats.tidal_token_expired:
        # Not set up, refused, or not built: each was said where it happened.
        return
    if stats.stopped_at_deadline or shared_deadline_passed():
        logger.warning("⚠️ Run deadline passed — TIDAL playlist snapshot skipped")
        stats.stopped_at_deadline = True
        return
    try:
        push = push_tidal_playlists_to_api(td, lists.tidal(td))
        if push is None:
            logger.warning(
                "⚠️ TIDAL playlist push skipped — KAIANO_API_BASE_URL not set"
            )
        else:
            logger.info(
                "✅ TIDAL playlist sync complete: %s upserted, %s unchanged", *push
            )
    except TidalTokenExpired:
        _record_tidal_token_expired(stats)
    except Exception as e:
        logger.error("❌ TIDAL playlist sync failed: %s", e)
        stats.tidal_failed += 1


def _refuse_local_sweep_of_production_drive() -> None:
    """Stop a local run from sweeping the production drop zone by default.

    The folder IDs default to the production folders, and outside production
    the API base URL is the development one. A local run left on the defaults
    would move and archive the real CSVs while ingesting them into the
    development API, so production would never receive those sets until a
    repair pass found them. Locally, the source folder must be named
    explicitly.
    """
    if not is_production() and "CSV_SOURCE_FOLDER_ID" not in os.environ:
        raise SystemExit(
            "process-new-files outside production needs CSV_SOURCE_FOLDER_ID "
            "set explicitly: the default is the production drop zone, and a "
            "local run would archive its files into the development API."
        )


if __name__ == "__main__":
    _refuse_local_sweep_of_production_drive()
    process_new_csv_files_flow()
