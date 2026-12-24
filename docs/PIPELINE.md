# Drive ingestion pipeline

How **music-history-cog** turns files dropped in Google Drive into sheets, API
records and Spotify playlists. The decision behind the current shape is
[ADR-0006](decisions/ADR-0006-lambda-behind-sqs.md). The music library's
modes (retag-music, new-music and the library jobs) run on
music-catalog-cog, each on a queue of its own.

---

## Trigger path

```
watcher-cog ──POST /v1/deejay/runs {mode}──▶ api-kaianolevine-com
                                                  │ enqueues one message
                                                  ▼
                                  the deejay SQS FIFO queue
                                                  │ event source mapping
                                                  ▼
                       Lambda `music_history_cog.worker.lambda_handler`
                                                  │ one flow run per message
                                                  ▼
                                the flow for the message's mode
```

- **watcher-cog** notices new files in a watched Drive folder (the CSV drop
  zone, the VirtualDJ history folder) and asks the API for a run of the
  matching `mode`.
- **api-kaianolevine-com** validates the mode and enqueues
  `{"type": "deejay.run", "version": 1, "payload": {"mode": "<mode>"}}`. It is
  the queue's only producer. A message queued from a request also carries
  `request` (`id`, `requested_at`, and `caller` when the API knows it).
- **The Lambda** runs one flow per message, under the message id as its run
  id, so a run can be traced from watcher's log to its report.
- Nothing else runs between triggers. The queue, function, dead-letter queue and
  alarms are declared in `mini-app-polis/infra`: a FIFO queue
  with reserved concurrency 1, so two sweeps never race over one folder; a
  600 s timeout; three receives before a message is dead-lettered.

---

## Flow tiers

### Production (run by the Lambda worker)

| Mode | Flow | Module | What it does |
|------|------|--------|--------------|
| `process-new-files` | **process-new-csv-files** | `process_new_files.py` | Sweeps the CSV drop zone: normalise, upload to Sheets, ingest to the API, archive, sync Spotify. |
| `ingest-live-history` | **ingest-live-history** | `ingest_live_history.py` | Sends the plays in the **two newest** VirtualDJ `.m3u` files to `POST /v1/live-plays`. Not the whole history. |

Any other mode on the deejay queue (a library mode routed here by mistake)
is unprocessable: it fails and dead-letters rather than running.

### Local-only (never run by the worker)

| Flow | Module | Role |
|------|--------|------|
| **update-dj-set-collection** | `update_deejay_set_collection.py` | Rebuilds the master collection spreadsheet and JSON snapshot. |
| **generate-summaries** | `generate_summaries.py` | Builds or refreshes per-year summary sheets. |

Both are validation utilities for the PostgreSQL cutover and will be
retired once PostgreSQL is confirmed as the source of truth.

---

## Naming a set's file

`YYYY-MM-DD[-NN] Venue[ - Detail].csv`

| File | Date | Venue | Use |
|------|------|-------|-----|
| `2027-01-15 MADjam.csv` | 2027-01-15 | MADjam | One set that day |
| `2027-01-15-01 MADjam.csv`, `2027-01-15-02 MADjam.csv` | 2027-01-15 | MADjam | Several sets, numbered in order |
| `2027-01-15 MADjam - Novice Finals.csv` | 2027-01-15 | MADjam | A set with a detail of its own |
| `2027-01-15-02 MADjam - Novice Finals.csv` | 2027-01-15 | MADjam | Both |

- **Date:** `YYYY-MM-DD`, then a space. A name with an underscore there
  (`2027-01-15_MADjam.csv`), a date that does not exist or a missing venue is
  not a set's name: the file is not imported ([RENAME_](#file-name-prefixes)).
  A set that starts before 6 AM is a late-night shift owned by the day before,
  and its file carries that day. SwingStation still gets the real date.
- **Number:** two digits (`-01`, not `-1`).
- **Detail:** whatever follows the first dash with a space on both sides, so
  `Tri-State Swing` is all venue. It is not part of the venue; the site shows
  it beside the venue.
- **The whole name, without `.csv`, is the set's identity:** its sheet, its
  `source_file` in the API and its playlists all carry it exactly as written.
  Two sets on one day need different names (a second file of the same name is
  a `possible_duplicate_`), and a set renamed in one place only is no longer
  matched to its playlists. `scripts/rename_set.py` renames the sheet and the
  playlists; the API's record is changed there.
- The API keeps the venue a set was first ingested with; sending the set
  again does not change it.

**Columns** are found by their header, in any order: Title, Artist, Remix,
Label, Comment, Genre, Length, BPM, Year, Play Time (or `Play_Time`). A row
needs a title and an artist to count as a song; a set with none is left alone.
Play Time is 24-hour, `HH:MM` or `HH:MM:SS`. Length is `M:SS` or `H:MM:SS`; for TIDAL matching, one of an hour or more with no seconds
(`3:13:00`) is read as `M:SS`, a spreadsheet having stored it as `H:MM`.

---

## process-new-files, one sweep

A sweep handles whatever is in the drop zone (`CSV_SOURCE_FOLDER_ID`), so a
trigger that arrives after its files were already handled finds nothing.

1. **Clear status prefixes.** `FAILED_`, `possible_duplicate_` and `Copy of `
   are stripped, unless the bare name is already taken, so earlier failures
   are retried. `RENAME_` is stripped only when the rest is a set's name.
2. **Per file:**
   - A CSV whose name does not give a real date and a venue → left in place,
     nothing downloaded, uploaded or archived. The run report names it and
     what is wrong (`set_name_refused`), then it is marked `RENAME_…` so the
     next sweeps pass over it until it is renamed.
   - No four-digit year prefix (`2025-…` / `2025_…`) → left in place.
   - Not a CSV → moved into its year folder.
   - CSV whose name already exists in its year folder → renamed
     `possible_duplicate_…`, not imported.
   - Otherwise:
     1. Download and normalise (BOM, `sep=` hint and blank lines dropped).
     2. Upload as a Google Sheet in the year folder. That year's summary sheet
        is deleted so it is rebuilt.
     3. **Ingest** to `POST /v1/ingest`, using the date and venue from the
        filename ([Naming a set's file](#naming-a-sets-file)).
     4. **Archive** the CSV into the year's `Archive` folder.
     5. **Spotify:** the set's own playlist; if that playlist was newly
        created, its tracks also go on the radio playlist.
     6. **TIDAL:** the same, on TIDAL, independently: a track is matched when
        its artist and its title both match; an artist TIDAL spells a little
        differently counts when none is spelled the same and the length agrees.
        Of several, one that is not a remix, live or other version the sheet
        does not name comes first, then the one with more of the artists the
        sheet names, then the one nearest the sheet's length, which only
        chooses between matches and never refuses one.
        `src/music_history_cog/tidal_songs.json` comes before all of this: the
        track the owner chose for a song the names cannot match.
3. **Repair pass** over recent sets (below), then **SwingStation**: the
   newest sets the API holds without a SwingStation link are published from
   their Spotify playlist (dry run first), two a sweep, working back through
   the whole history (`docs/CONFIGURATION.md`, SwingStation).
4. **Spotify playlist snapshot** pushed to `POST /v1/spotify/playlists`, every
   sweep that has Spotify credentials, and the **TIDAL** one to
   `POST /v1/tidal/playlists`, every sweep that has TIDAL's.
5. **One run report.**

**One read of each list.** The set sheets in Drive, the sets the API holds and
the playlists on each music service are each read once a sweep, the first time
a step needs them (`run_lists.py`). Every step works from that copy and puts
its own changes in it, so a set repaired early in the sweep is there to publish
later in it. A list that cannot be read stops the steps that need it, and no
others. A new music service adds its playlists in one place, there.

**Ingest before archive.** A CSV leaves the drop zone only once the API has
its set. If the ingest fails (an API error, no base URL, no client), the
sheet just uploaded is deleted and the CSV renamed `FAILED_`; the next run
strips the prefix and imports it from scratch. A sheet with no tracks has
nothing to send and is archived.

**The radio follows the set playlist.** A set's tracks are appended to the
radio playlist only when its own playlist is new and has all of its songs —
never when an existing one is refilled — so a set reaches the radio once. If
the radio update fails after the set playlist was finished, the run warns and
the radio update is not retried.

### Unfinished playlists

A playlist's songs go on in several requests, and any of them can fail, or the
run can stop between two. So on both services a set's playlist says in its own
description that it is unfinished before its songs change, and stops saying it
once they are all in (`playlists.py`):

- `Songs are still being added.` — a new set's playlist. When the repair pass
  finishes it, its songs go on the radio playlist, for the first time.
- `Songs are being updated.` — one being filled again. The radio is left alone.

The repair pass treats such a playlist as owed and fills it again. Until then
it is not published to SwingStation, and nothing else changes its description.
The mark is the only record, so it holds however the run ended.

`scripts/list_short_playlists.py` finds playlists left short before they said
so, and with `--apply` marks them for the repair pass.

### Repair pass

One CSV fans out into a sheet, an API set and a Spotify playlist, and the
archive move is one flag for all of them. So every sweep ends by checking
recent sets against the systems themselves (`repair.py`), with nothing
stored:

| Job | Done when | Repair |
|-----|-----------|--------|
| API set | `GET /v1/sets` lists a set whose `source_file` is the sheet's name | Ingest from the sheet |
| Set playlist | The Spotify account has a finished playlist of that name | Build it from the sheet; as a new playlist, it feeds the radio |
| TIDAL playlist | The owner's TIDAL account has a finished playlist of that name | Build it from the sheet; it feeds the TIDAL radio only when it finishes a new set's own |

- **Window:** sheets in the year folders dated within `REPAIR_LOOKBACK_DAYS`
  (183, about six months).
- **Cap:** at most `REPAIR_MAX_PER_RUN` jobs (3) per sweep, newest set first.
  The rest are counted as `repairs_pending` and done by later sweeps.
- **Skipped:** sets imported by this same sweep — their jobs just ran.
- **Reporting:** each repair is an outcome in the run report; a failed repair
  or a failed check is a WARN naming the set, retried next sweep. Neither
  fails the run.
- Playlists are only checked when Spotify credentials are set and the client
  builds; TIDAL's, likewise, only with TIDAL's settings.
- **Playlist backfill:** Spotify playlists are checked back to
  `SPOTIFY_BACKFILL_FROM` and TIDAL ones to `TIDAL_BACKFILL_FROM` (both
  1990-01-01, the whole history), past the window; the window bounds only the
  API ingest check. TIDAL's have a cap of their own, `TIDAL_REPAIR_MAX_PER_RUN`
  (3), so its backfill never takes Spotify's or the API's repairs. A playlist
  made for a set older than the window never feeds a radio playlist. Those
  left over count in `repairs_pending`.
- **No match:** a set none of whose tracks Spotify (or TIDAL) matches gets no
  playlist and stays owed. It is skipped without taking a slot and counted in
  `repairs_unmatched`, and the pass goes on: unmatched sets never stop the
  sets after them from being repaired.
- **No songs:** a set whose sheet has no row with both a title and an artist is
  owed nothing. It is passed over without taking a slot or being counted. A
  sheet that cannot be read is a failed repair, not an empty set.

## ingest-live-history

Reads the two newest `.m3u` files in the VirtualDJ history folder, timestamps
each play in `TIMEZONE` (plays after midnight roll to the next day), and posts
them. Two, because VirtualDJ starts a new file when a set runs past midnight
and the earlier one may still hold plays not sent. Each run re-sends those
files' plays; the API deduplicates. One file failing does not stop the other.

Plays that cannot be sent (the API or the network) fail the run after its
report, so the queue delivers it again. A file that cannot be read or parsed is
only reported: a retry would not help.

---

## Failure handling

| What failed | What happens |
|-------------|--------------|
| One file (upload, ingest, move) | Contained. Counted, the file is renamed where that helps a retry, the sweep carries on, and the run reports WARN. The message is deleted. |
| The run itself (e.g. the drop zone or the history folder cannot be listed) | The flow raises. The worker reports ERROR and returns the message in `batchItemFailures`, so SQS redelivers it. |
| Plays the API did not take (live history) | The other file is still sent and the run reports WARN; then the flow raises, the worker reports ERROR and the message is redelivered. |
| The deadline | 30 s before the function's timeout the run is stopped (`_deadline.RunOutOfTime`). One request timeout before that, the shared library stops retrying Google and Spotify calls (`run_deadline`); past it the sweep stops between files rather than count each refusal as a failure, and live history stops rather than report the refused file as unreadable. The repair pass and playlist snapshot, which come after the sets are done, do not fail the run: they stop starting jobs, leave the rest for the next run, and the WARN report says `stopped_at_deadline`. A sheet uploaded but not yet ingested is deleted (outside the deadline, so the delete is not refused), the worker reports ERROR, and the message is redelivered. |
| An unrecognised message (bad JSON, version, type or mode) | Reported once, on its first receive, then returned until it reaches the dead-letter queue, where its own alarm fires. |

Both flows are safe to run again: archived CSVs are no longer in the drop
zone, and re-sent plays are deduplicated by the API.

---

## Run reports

Each production run sends exactly one report to `POST /v1/notify` (Discord),
built with `RunReport` from common-python-utils and version-stamped by
`_pipeline_eval`:

- **SUCCESS** is sent only when the run had something in front of it (files
  in the drop zone, an `.m3u` to read). An idle sweep is logged, not sent.
- **WARN** when anything was counted as an issue: a failed set, a rejected
  ingest, a Spotify failure, a move that did not happen.
- **ERROR** from the worker, when a run raised or a message was unprocessable.

Every report a queued run sends says who asked for it, when its message
carries a `request`: under **Requested**, the caller (`asked by …`, when the
API knows it) and the request id (`request …`). These are counters, so they
never make a quiet run send or change its severity. A message without a
`request` reports as before. The request is only reported: it changes
neither which run is chosen nor how messages are deduplicated.

Reports are sent only where an API base URL resolves for the environment
(see [CONFIGURATION.md](CONFIGURATION.md)). Local-only flows never send.

---

## File name prefixes

- **`FAILED_`** — the set failed (upload, or ingest rolled back). Cleared and
  retried by the next sweep.
- **`possible_duplicate_`** — a sheet of that name is already in the year
  folder, or the folder could not be read. Cleared and checked again by the
  next sweep.
- **`RENAME_`** — the CSV's name does not give a real date and a venue. It was
  reported once. Rename it as `YYYY-MM-DD Venue.csv`, with or without the
  prefix, and the next sweep imports it.
- **Spotify** runs only when `SPOTIPY_CLIENT_ID`, `SPOTIPY_CLIENT_SECRET` and
  `SPOTIPY_REFRESH_TOKEN` are all set; otherwise it is skipped, not failed.
