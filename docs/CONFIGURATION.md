# Configuration reference

How **music-history-cog**'s configuration reaches it, and what each part does when
a value is missing. Every variable, what it does, its default and whether it
is required, is listed in [`.env.example`](../.env.example).

**In production** the Lambda gets its configuration from two places, both
declared in `mini-app-polis/infra`:

- **Secrets and tunable settings** come from SSM Parameter Store, synced
  from Doppler (`mini_app_polis.load_secrets`). They are loaded when the
  package is first imported and **read again at the start of every
  invocation**, so a value changed in Doppler applies to the next run once
  the sync has run — no deploy or cold start. Required ones fail the run
  when missing; optional ones are left unset, and one deleted from Doppler
  is unset at the next run. If SSM cannot be reached on a refresh, the
  values already loaded are kept. Only `SENTRY_DSN_COGS`, read once at import,
  still needs a cold start.
- **Plain settings** are set on the function's environment.

**Locally**, everything comes from this repo's own Doppler `dev` config: run
`doppler setup` once per clone (it reads `doppler.yaml`), then
`doppler run -- …`. No `.env` file is read, and local commands use `dev`: a
command that must act on production would say `--config prd` explicitly
(ecosystem-standards CFG-003), and none in this repository does.
`.env.example` lists the names; `uv run check-doppler-keys` (from
miniapppolis-common-utils) checks that `dev` holds every one.

---

## Environment and API

Every API call resolves the base URL the same way
(`mini_app_polis.environment.api_base_url()`): ingest, live plays, the
Spotify snapshot and the run report. With no URL resolved:

- **process-new-files** counts each set as a failed ingest. The CSV is not
  archived, and the sheet uploaded for it is removed.
- **ingest-live-history** skips.
- **Run reports** are logged, not sent.

---

## Google
## Google

The folder IDs default to the production folders in `config.py`; there is
no separate development Drive. Outside production, `process_new_files.py`
refuses to run unless `CSV_SOURCE_FOLDER_ID` is set explicitly, so a local
run cannot archive the production drop zone into the development API.

---

## Spotify

All three credentials must be set, or every Spotify step is skipped (logged,
not counted as a failure).

A refresh token Spotify refuses (`invalid_grant`, usually because it has
passed its six-month expiry) is reported once per run as
`spotify_token_expired`, with the re-auth link, and the run skips the rest of
its Spotify steps; see [SPOTIFY_SETUP.md](SPOTIFY_SETUP.md#when-the-token-has-expired).

---

## TIDAL

`TIDAL_CLIENT_ID`, `TIDAL_CLIENT_SECRET` and the owner's
`TIDAL_REFRESH_TOKEN` must all be set, or every TIDAL step is skipped (logged,
not counted as a failure). The refresh token comes from signing in once at
the API's `/v1/tidal/authorize`, which saves it to Doppler.

`TIDAL_RADIO_PLAYLIST_ID` is the TIDAL radio playlist, trimmed to its newest
200 tracks after each new set, as Spotify's is. Unset, new sets'
tracks are not added to a radio playlist, with a warning; it is not a failure.

Only a new set feeds the radio, so the backfill leaves it empty. To fill it
once from the newest set playlists, run `python -m music_history_cog.seed_tidal_radio`
(a dry run), then again with `--apply`; it replaces what the radio holds.

The repair pass gives every set played on or after `TIDAL_BACKFILL_FROM`
(default 1990-01-01, the whole history) its TIDAL playlist, at most
`TIDAL_REPAIR_MAX_PER_RUN` (default 3) per sweep, and likewise every set on or
after `SPOTIFY_BACKFILL_FROM` (default 1990-01-01) its Spotify playlist, under
`REPAIR_MAX_PER_RUN`; a backfilled playlist never feeds a radio playlist. A set
none of whose tracks match is skipped without taking a slot
(`repairs_unmatched`), and the pass goes on to the sets after it: however many
there are, they never stop the backfill. A set with no songs in its sheet is
passed over uncounted.

Set playlists from before songs were matched by artist can hold the right title
by the wrong artist. `scripts/rematch_tidal.py --out ~/tidal-rematch` matches
them all again and writes what would change to `tidal_rematch.csv` there; with
`--apply` it fills the playlists that differ. The radio is not touched.

TIDAL is independent of Spotify: its failures count as `tidal_failed`, and a
refused token as `tidal_token_expired` (reported once per run, with the
sign-in link), never as Spotify's.

---

## The daily re-match

Spotify's catalog grows, so once a day, in the run whose local hour
(`TIMEZONE`) is `REMATCH_HOUR` (default 4), sets played within
`REMATCH_LOOKBACK_DAYS` (default 30) are searched on Spotify again, at most
`REMATCH_MAX_PER_RUN` (default 5) a run. With more sets than that, they are
taken in turn: the sets of the window, newest first, that many a day, starting
again at the newest after the last. The day's turn is worked out from the date
(the day number, modulo how many days a round takes), so nothing is stored; when
the number of sets changes how long a round is, the turn can jump, and a set
waits for the next round. With no more sets than the limit, all are searched
every day. A set that now has tracks its
playlist lacks has the playlist refilled, and if it is on SwingStation it is
republished with `replace` (after a dry run), keeping its likes and plays.
The radio playlist is not touched.

---

## SwingStation

With `SWINGSTATION_API_KEY` set (and Spotify's credentials, since
SwingStation publishes the Spotify playlist), every sweep publishes the
newest sets the API holds without a SwingStation link: at most
`SWINGSTATION_MAX_PER_RUN` (default 2) a run, back to
`SWINGSTATION_BACKFILL_FROM` (default 2026-01-01), until
SwingStation's 10-uploads-a-day limit stops it for the day. Without the key,
SwingStation is skipped (logged, not a failure).

A set's venue is its SwingStation event, found by name. Venue, event and calendar location names are first resolved through the API's alias list (`GET /v1/venues/aliases`), so a set file's "GNDC" finds SwingStation's "Grand National Dance Championship", a new event takes the full name, and a location is looked up in Places by the name it stands for. Without the list (the API cannot be read), names are used as written. A venue SwingStation
does not have yet is created from the `GOOGLE_CALENDAR_ID` event the set falls
in: the city and country of that event's location, read from a US address
or, when the location is only a place's name (as a place picked from Maps
is kept), looked up with Google's Places API as the service account (the
Places API must be enabled in its project), from a timed event its play
times overlap (for a set with no play times, as most set files are, the
day's first DJ booking whose location can be placed: a timed event whose
title contains `SWINGSTATION_DJ_EVENT_WORD`, "deejay", in `config.py`), else
an all-day event on
its date; an all-day event of more than one day makes it a convention, else a
local event. A venue the calendar cannot place (no event with a location,
or one Places cannot find) needs an entry in `SWINGSTATION_NEW_EVENTS` (`config.py`):
its city, and optionally country and type. Until then its sets are skipped
and named in the run report (`swingstation_unmapped_venue`), without taking
a publishing slot. A set none of whose tracks Spotify can match (a routines
set of dancers' names, say) has no playlist to publish; it is skipped the same
way and counted (`swingstation_no_playlist`). However many sets are
skipped, the pass goes on to the ones after them.

With the key, the DJ's SwingStation stats (totals, each set's numbers and
the top songs) are also read and stored in the API every
`SWINGSTATION_STATS_EVERY_HOURS` (default 6) hours, with or without Spotify;
the run report counts the plays, likes and followers when it takes one.

A set's start time is the one the API holds, else the start of the
`GOOGLE_CALENDAR_ID` event its tracks' play times overlap (for a set with no
play times, the start of the day's first DJ booking), in the venue's time
zone (found from the event's address with the Places API: the booking's
location, else the day's all-day event's; Central when none can be looked
up), else its first
track's play time, else 17:00. A set that starts before
6 AM (`LATE_NIGHT_UNTIL`) is recorded under the day before, and published
to SwingStation with its real date, the next morning's. Its booking is made
from 11:59 PM to keep it on the day that owns it; the real start is the set's
first track, in the venue's time zone, else the hours the booking's
description opens with ("3am-6am"), else 11:59 PM.

Where the set was played is recorded in the API with its start time: the
calendar event's location, the venue's city, region, country and time zone
(from Places), and whether it was a convention or a local event, so nothing
that needs them later looks them up again. A set whose event has no
location that can be placed is published without one.

`scripts/backfill_set_details.py` fills in sets published before either was
recorded: those still at 17:00 get the calendar's start (republished with
`replace`, which does not count against the daily upload limit) and those
with no place get theirs. `--start "<set name>" HH:MM` corrects a wrong
start (local time at the venue). It lists what it found; `--apply` records it.

---

## Local-only flows

The columns and column order of summary sheets (`ALLOWED_HEADERS`,
`desiredOrder`) are constants in `config.py`, not environment variables.
