import datetime as dt
import os

# Settings come from the process environment only: Doppler locally
# (`doppler run -- …`), SSM and the function environment on Lambda. No .env
# file is read.

# Google Drive folder IDs
CSV_SOURCE_FOLDER_ID = os.getenv(
    "CSV_SOURCE_FOLDER_ID", "1t4d_8lMC3ZJfSyainbpwInoDta7n69hC"
)
DJ_SETS_FOLDER_ID = os.getenv("DJ_SETS_FOLDER_ID", "1A0tKQ2DBXI1Bt9h--olFwnBNne3am-rL")
VDJ_HISTORY_FOLDER_ID = os.getenv(
    "VDJ_HISTORY_FOLDER_ID", "1HGxEr5ocY9JLtXcJqDRIOD95rXU6QLUW"
)

# Spreadsheet config
OUTPUT_NAME = os.getenv("OUTPUT_NAME", "DJ Set Collection")
TEMP_TAB_NAME = os.getenv("TEMP_TAB_NAME", "TempClear")
SUMMARY_TAB_NAME = os.getenv("SUMMARY_TAB_NAME", "Summary_Tab")
SUMMARY_FOLDER_NAME = os.getenv("SUMMARY_FOLDER_NAME", "Summary")

# Collection snapshot path (update_deejay_set_collection)
DEEJAY_SET_COLLECTION_JSON_PATH = os.getenv(
    "DEEJAY_SET_COLLECTION_JSON_PATH",
    "v1/deejay-sets/deejay_set_collection.json",
)

# Live history timezone (ingest_live_history), and "today" for the repair pass
TIMEZONE = os.getenv("TIMEZONE", "America/Chicago")

# Repair pass (repair.py): how far back sets are checked for a missing API
# set or Spotify playlist, and how many repairs one run may make.
REPAIR_LOOKBACK_DAYS = int(os.getenv("REPAIR_LOOKBACK_DAYS", "183"))
REPAIR_MAX_PER_RUN = int(os.getenv("REPAIR_MAX_PER_RUN", "3"))

# The repair pass doubles as the playlists' backfill: every set played on or
# after SPOTIFY_BACKFILL_FROM gets a Spotify playlist, and every one on or
# after TIDAL_BACKFILL_FROM a TIDAL one, past REPAIR_LOOKBACK_DAYS (which
# bounds only the API ingest check). Both default to the whole history. A
# backfilled playlist never feeds a radio playlist. TIDAL's jobs have a cap of
# their own, TIDAL_REPAIR_MAX_PER_RUN, so its backfill never starves Spotify's.
SPOTIFY_BACKFILL_FROM = dt.date.fromisoformat(
    os.getenv("SPOTIFY_BACKFILL_FROM") or "1990-01-01"
)
TIDAL_BACKFILL_FROM = dt.date.fromisoformat(
    os.getenv("TIDAL_BACKFILL_FROM") or "1990-01-01"
)
# The three dates are settings in the Doppler vault; an empty one keeps the
# default here.
# A set none of whose tracks Spotify (or TIDAL) can match gets no playlist,
# so it stays owed: it is skipped without taking a repair slot, at most this
# many a run for each service, so a run of them never stalls the backfill.
REPAIR_MAX_SKIPS_PER_RUN = int(os.getenv("REPAIR_MAX_SKIPS_PER_RUN", "5"))
TIDAL_REPAIR_MAX_PER_RUN = int(os.getenv("TIDAL_REPAIR_MAX_PER_RUN", "3"))

# SwingStation (swingstation_publish.py): sets played on or after
# SWINGSTATION_BACKFILL_FROM are published, newest first, at most
# SWINGSTATION_MAX_PER_RUN a run (SwingStation takes 10 uploads a day).
SWINGSTATION_BACKFILL_FROM = dt.date.fromisoformat(
    os.getenv("SWINGSTATION_BACKFILL_FROM") or "2026-01-01"
)
SWINGSTATION_MAX_PER_RUN = int(os.getenv("SWINGSTATION_MAX_PER_RUN", "2"))
# The daily re-match (rematch.py): in the run whose local hour is
# REMATCH_HOUR, sets played within REMATCH_LOOKBACK_DAYS are searched on
# Spotify again, at most REMATCH_MAX_PER_RUN a run.
REMATCH_HOUR = int(os.getenv("REMATCH_HOUR", "4"))
REMATCH_LOOKBACK_DAYS = int(os.getenv("REMATCH_LOOKBACK_DAYS", "30"))
REMATCH_MAX_PER_RUN = int(os.getenv("REMATCH_MAX_PER_RUN", "5"))

# How often SwingStation's stats are read and stored (hours).
SWINGSTATION_STATS_EVERY_HOURS = float(os.getenv("SWINGSTATION_STATS_EVERY_HOURS", "6"))

# A set's venue is its SwingStation event. A venue SwingStation already has
# is found by name; one it does not have is created from its entry here, else
# from the location of the set's calendar event (swingstation_publish.py), so
# this is only for a venue the calendar cannot place (no calendar event with
# a location, or one Google's Places API cannot find): venue name (exactly as the set files spell it) -> city,
# and optionally country (2-letter ISO, default US) and type ("local event" or
# "convention", default "local event"). A venue none of these place is
# skipped and reported.
SWINGSTATION_NEW_EVENTS: dict[str, dict[str, str]] = {
    "Swingle Bell Rock": {"city": "Morristown", "type": "convention"},
}
# A set with no play times (most set files have none) is matched to the day's
# DJ bookings on the calendar: its timed events whose title contains this
# word (case ignored), e.g. "Deejaying". One set a day: it starts at the first
# booking, and its venue is the first booking's location that can be placed.
SWINGSTATION_DJ_EVENT_WORD = "deejay"
# At most this many such sets are skipped a run before the pass stops.
SWINGSTATION_MAX_SKIPS_PER_RUN = int(os.getenv("SWINGSTATION_MAX_SKIPS_PER_RUN", "10"))

# SPOTIPY_REDIRECT_URI and LOGGING_LEVEL are read by common-python-utils
# (mini_app_polis.config, mini_app_polis.logger), not here.


def effective_settings() -> dict[str, object]:
    """The settings above by environment variable name, as resolved."""
    return {
        "CSV_SOURCE_FOLDER_ID": CSV_SOURCE_FOLDER_ID,
        "DJ_SETS_FOLDER_ID": DJ_SETS_FOLDER_ID,
        "VDJ_HISTORY_FOLDER_ID": VDJ_HISTORY_FOLDER_ID,
        "OUTPUT_NAME": OUTPUT_NAME,
        "TEMP_TAB_NAME": TEMP_TAB_NAME,
        "SUMMARY_TAB_NAME": SUMMARY_TAB_NAME,
        "SUMMARY_FOLDER_NAME": SUMMARY_FOLDER_NAME,
        "DEEJAY_SET_COLLECTION_JSON_PATH": DEEJAY_SET_COLLECTION_JSON_PATH,
        "TIMEZONE": TIMEZONE,
        "REPAIR_LOOKBACK_DAYS": REPAIR_LOOKBACK_DAYS,
        "REPAIR_MAX_PER_RUN": REPAIR_MAX_PER_RUN,
        "SPOTIFY_BACKFILL_FROM": SPOTIFY_BACKFILL_FROM.isoformat(),
        "TIDAL_BACKFILL_FROM": TIDAL_BACKFILL_FROM.isoformat(),
        "REPAIR_MAX_SKIPS_PER_RUN": REPAIR_MAX_SKIPS_PER_RUN,
        "TIDAL_REPAIR_MAX_PER_RUN": TIDAL_REPAIR_MAX_PER_RUN,
        "SWINGSTATION_BACKFILL_FROM": SWINGSTATION_BACKFILL_FROM.isoformat(),
        "SWINGSTATION_MAX_PER_RUN": SWINGSTATION_MAX_PER_RUN,
        "SWINGSTATION_MAX_SKIPS_PER_RUN": SWINGSTATION_MAX_SKIPS_PER_RUN,
        "SWINGSTATION_STATS_EVERY_HOURS": SWINGSTATION_STATS_EVERY_HOURS,
        "REMATCH_HOUR": REMATCH_HOUR,
        "REMATCH_LOOKBACK_DAYS": REMATCH_LOOKBACK_DAYS,
        "REMATCH_MAX_PER_RUN": REMATCH_MAX_PER_RUN,
    }


# Summary sheet columns (generate_summaries)
ALLOWED_HEADERS = [
    "title",
    "artist",
    "remix",
    "comment",
    "genre",
    "length",
    "bpm",
    "year",
]
desiredOrder = [
    "Title",
    "Remix",
    "Artist",
    "Comment",
    "Genre",
    "Year",
    "BPM",
    "Length",
]
