from __future__ import annotations

import dataclasses
import datetime
from time import monotonic
from typing import Any

import pytz
from mini_app_polis import logger as logger_mod
from mini_app_polis.api.contract import LivePlayIngest, LivePlaysIngest
from mini_app_polis.environment import api_base_url, env_var_name
from mini_app_polis.google import GoogleAPI
from mini_app_polis.lambda_worker import RunOutOfTime
from mini_app_polis.vdj.m3u import M3UToolbox

import music_history_cog.config as config
from music_history_cog._pipeline_eval import (
    REPO,
    RunReport,
    get_prefect_logger,
)
from music_history_cog._shared_deadline import shared_deadline_passed

from .api_client import api_client

log = logger_mod.get_logger()

#: How many of the newest .m3u files a run sends. VirtualDJ starts a new file
#: when a set runs past midnight, so the one before the newest may hold plays
#: added since the last run.
FILES_PER_RUN = 2


class PlaysNotSent(RuntimeError):
    """Plays the API did not take: raised after the report, so the queue
    delivers the run again."""


@dataclasses.dataclass
class LiveIngestSummary:
    """What one live-history run sent: plays and files, ok and failed."""

    plays_sent: int
    plays_failed: int
    files_processed: int
    files_failed: int


def _success_text(
    summary: LiveIngestSummary,
    *,
    base_url_set: bool,
    had_files: bool,
) -> str:
    if not base_url_set:
        return "Run completed successfully. Skipped (KAIANO_API_BASE_URL not set)."
    if not had_files:
        return "Run completed successfully. No .m3u files found."
    return "Run completed successfully."


def build_live_plays_payload(entries: list) -> LivePlaysIngest:
    """
    Convert parsed M3U entries into a POST /v1/live-plays payload.
    Each entry has .dt (datetime string), .title, .artist.
    Entries where dt cannot be parsed to a full datetime are skipped.
    """
    plays = []
    for entry in entries:
        try:
            played_at = datetime.datetime.strptime(entry.dt, "%Y-%m-%d %H:%M")
            tz = pytz.timezone(config.TIMEZONE)
            played_at = tz.localize(played_at)
        except Exception:
            log.warning("Skipping entry with unparseable dt: %s", entry.dt)
            continue

        if not entry.title or not entry.artist:
            log.warning("Skipping entry with missing title or artist: %s", entry)
            continue

        plays.append(
            LivePlayIngest(
                played_at=played_at,
                title=entry.title,
                artist=entry.artist,
            )
        )

    return LivePlaysIngest(plays=plays)


def process_m3u_file(
    g: GoogleAPI,
    m3u_file: dict[str, Any],
    client: Any,
) -> tuple[int, int, bool]:
    """
    Process one .m3u file: parse, POST /v1/live-plays.

    Returns (plays_sent, plays_failed, file_ok).
    file_ok is True on success or empty skip. A failed send counts its plays in
    plays_failed; a file that cannot be read or parsed fails with none.
    """
    logger = get_prefect_logger()
    m3u_tool = M3UToolbox()
    filename = m3u_file.get("name", "")
    logger.info("Processing: %s", filename)
    try:
        lines = g.drive.download_m3u_file_data(m3u_file["id"])
        file_date_str = filename.replace(".m3u", "").strip()
        parsed_entries = m3u_tool.parse.parse_m3u_lines(lines, set(), file_date_str)

        payload = build_live_plays_payload(parsed_entries)
        if not payload.plays:
            logger.info("No valid plays in %s, skipping", filename)
            return (0, 0, True)

    except Exception as e:
        if shared_deadline_passed():
            # Refused by the run deadline, not a bad file. Reported as one,
            # the message would be deleted, and newer files could take its
            # place among the newest before anything sent these plays.
            raise RunOutOfTime(f"run deadline reached processing {filename}") from e
        logger.error("❌ Could not read %s: %s", filename, e)
        return (0, 0, False)

    logger.info("Sending %d plays from %s to API...", len(payload.plays), filename)
    try:
        client.ingest_live_plays(payload)
    except Exception as e:
        logger.error("❌ Could not send the plays in %s: %s", filename, e)
        return (0, len(payload.plays), False)
    logger.info("✅ Sent %d plays from %s", len(payload.plays), filename)
    return (len(payload.plays), 0, True)


def ingest_live_history(*, run_id: str | None = None) -> LiveIngestSummary:
    """
    Read .m3u files from Drive, parse them, and send plays to POST /v1/live-plays.

    Processes the :data:`FILES_PER_RUN` newest .m3u files, not all of them; one
    failing does not stop the other. Raises :class:`PlaysNotSent` after the
    report when plays could not be sent, so the message comes back; the API
    ignores the plays it already has. A file that cannot be read is only
    reported, since a retry would not help.

    ``run_id`` is the queue message id when the Lambda worker runs this.
    Passed rather than resolved: ``get_run_id()`` cannot identify a Lambda
    run, so without it every report would arrive as ``"local-run"``.
    """
    started_at = monotonic()
    #: What each file came to: ``(name, plays sent, plays failed, ok)``.
    results: list[tuple[str, int, int, bool]] = []
    logger = get_prefect_logger()
    g = GoogleAPI.from_env()
    # Resolved the way the API client resolves it: KAIANO_API_BASE_URL in
    # production, KAIANO_API_BASE_URL_DEV everywhere else. Reading the
    # unsuffixed name here sent a development run's plays to production.
    base_url = api_base_url().strip()
    m3u_files: list[dict[str, Any]] = []

    if not base_url:
        logger.warning(
            "%s not set — skipping live history ingest",
            env_var_name("KAIANO_API_BASE_URL"),
        )
        summary = LiveIngestSummary(
            plays_sent=0, plays_failed=0, files_processed=0, files_failed=0
        )
    else:
        client = api_client(base_url=base_url)
        # Raises when Drive cannot be listed (common-python-utils >= 5.19),
        # so an outage fails the run and the message is redelivered rather
        # than passing for an empty history folder and an idle tick.
        m3u_files = g.drive.get_all_m3u_files(config.VDJ_HISTORY_FOLDER_ID)
        if not m3u_files:
            logger.info("No .m3u files found. Nothing to ingest.")
            summary = LiveIngestSummary(
                plays_sent=0, plays_failed=0, files_processed=0, files_failed=0
            )
        else:
            for m3u_file in m3u_files[:FILES_PER_RUN]:
                name = str(m3u_file.get("name", "") or "")
                results.append((name, *process_m3u_file(g, m3u_file, client)))
            plays_sent = sum(sent for _, sent, _, _ in results)
            plays_failed = sum(failed for _, _, failed, _ in results)
            files_processed = sum(ok for *_, ok in results)
            files_failed = len(results) - files_processed
            logger.info(
                "Live history ingest complete. plays_sent=%d plays_failed=%d files_processed=%d files_failed=%d",
                plays_sent,
                plays_failed,
                files_processed,
                files_failed,
            )
            summary = LiveIngestSummary(
                plays_sent=plays_sent,
                plays_failed=plays_failed,
                files_processed=files_processed,
                files_failed=files_failed,
            )

    report = RunReport(
        flow_name="ingest-live-history",
        repo=REPO,
        duration_sec=monotonic() - started_at,
        run_id=run_id,
    )
    report.ok(summary.files_processed)
    report.count("plays_sent", summary.plays_sent)

    for name, sent, failed, ok in results:
        if sent:
            report.created("live play", f"{sent} from {name}")
        for _ in range(failed):
            report.issue("plays_failed", name)
        if not ok:
            report.issue(
                "files_failed",
                name,
                detail=(
                    "not sent — the run is tried again"
                    if failed
                    else "cannot be read — check the .m3u"
                ),
            )
    if not base_url:
        report.note("skipped_no_base_url")
    elif not m3u_files:
        report.note("no_m3u_files")

    # A poll that found no .m3u is an idle tick and stays silent. A poll
    # that found one reports either way — "there was a file and zero
    # plays were sent" is the run worth explaining, and it looks
    # identical to success in the counters.
    report.send(notable=bool(m3u_files))

    if summary.plays_failed:
        raise PlaysNotSent(
            f"{summary.plays_failed} plays not sent from "
            + ", ".join(name for name, _, failed, _ in results if failed)
        )
    return summary


if __name__ == "__main__":
    ingest_live_history()
