# music-history-cog

The owner's DJ set history, sent to **api-kaianolevine-com**: set CSVs from
Google Drive turned into Google Sheets (organized by year) and ingested as
sets, live plays from VirtualDJ's history, each set's Spotify playlist and the
radio playlist, and the repair pass that fills in what a sweep missed. It is
deejay-cog's set-history side, moved here whole (ecosystem-standards
ADR-0020): same modes, same function and queue, same settings. The music
library (retag-music, new-music, the library jobs, fingerprinting) runs on
music-catalog-cog.

---

## What this cog does

It reads CSV files from a Google Drive drop zone, normalizes and uploads them
as Google Sheets into year folders, ingests each set to the API, archives the
CSV and builds the set's Spotify playlist. It also sends the plays in the
two newest VirtualDJ `.m3u` files to the API, and keeps two local-only tools for
cross-checks during the PostgreSQL migration: the master collection
spreadsheet with its JSON snapshot, and per-year summary sheets.

**Production** runs on AWS Lambda as the `deejay` function, behind its FIFO
SQS queue, declared in [`mini-app-polis/infra`](https://github.com/mini-app-polis/infra)
([ADR-0006](docs/decisions/ADR-0006-lambda-behind-sqs.md)). **watcher-cog**
detects Drive changes and POSTs `/v1/deejay/runs` with a `mode`;
api-kaianolevine-com enqueues one message on the deejay queue, and the
handler runs the matching flow. Nothing runs between triggers.

| Function | Handler | Runs |
|----------|---------|------|
| `deejay` | `music_history_cog.worker.lambda_handler` | `process-new-files` and `ingest-live-history`; any other mode fails and dead-letters |

The queue message:
`{"type": "deejay.run", "version": 1, "payload": {"mode": "<mode>"}}`, with an
optional `request`.

---

## Modes

### Production (run by the Lambda worker, one flow per queue message)

| Mode | Underlying flow | Script | Notes |
|------|-----------------|--------|--------|
| `process-new-files` | **process-new-csv-files** | `process_new_files.py` | New CSVs → Sheets → API ingest → archive; Spotify and TIDAL sync; then the repair pass over recent sets. |
| `ingest-live-history` | **ingest-live-history** | `ingest_live_history.py` | The two newest VirtualDJ `.m3u` files from Drive → `POST /v1/live-plays` (not every history file). |

### Local-only (not served; PostgreSQL cutover helpers)

| Flow | Script |
|------|--------|
| **update-dj-set-collection** | `update_deejay_set_collection.py` |
| **generate-summaries** | `generate_summaries.py` |

---

## Inputs

- **Source location**: Google Drive folder (`CSV_SOURCE_FOLDER_ID`) — drop zone for files to process.
- **File format**: CSVs named for the set, date first: `2027-01-15 MADjam.csv`. A day with several sets can number them (`2027-01-15-01 MADjam.csv`) or describe them (`2027-01-15 MADjam - Novice Finals.csv`); [docs/PIPELINE.md](docs/PIPELINE.md#naming-a-sets-file) has the rules. Non-CSV files that start with a year are moved into the year folder without conversion.
- **Live history**: the VirtualDJ history folder (`VDJ_HISTORY_FOLDER_ID`).
- **Origin**: Files are placed in the folders by your Drive workflow; **watcher-cog** asks the API to enqueue a run when new files appear.

---

## Outputs

- **Google Sheets in year folders** — Each processed CSV becomes a Sheet under `DJ_SETS_FOLDER_ID`; originals go to each year’s `Archive` folder.
- **API** — Sets go to `POST /v1/ingest`, live plays to `POST /v1/live-plays`, the Spotify and TIDAL playlist catalogs to `POST /v1/spotify/playlists` and `POST /v1/tidal/playlists`, and one run report per production run to `POST /v1/notify`, under `repo="music-history-cog"`.
- **Spotify** — Each set's playlist, and new sets' tracks on the radio playlist.
- **TIDAL** — The same on TIDAL, independently of Spotify.
- **Master collection** (local flow) — `update_deejay_set_collection.py` rebuilds the master spreadsheet and JSON snapshot (`DEEJAY_SET_COLLECTION_JSON_PATH`).
- **Summary sheets** (local flow) — `generate_summaries.py` builds “{Year} Summary” sheets using `deduplicate_summary.py`.

---

## Scripts

| Script | Purpose |
|--------|--------|
| **worker.py** | The Lambda handler: one queue message, one flow run. |
| **process_new_files.py** | Production CSV pipeline (the `process-new-files` mode). |
| **ingest_to_api.py** | Builds the `POST /v1/ingest` payload from a set sheet. |
| **repair.py** | The repair pass: recent sets missing from the API or Spotify are repaired, a few per sweep. |
| **spotify_sync.py** | Set and radio playlists, and the playlist snapshot sent to the API. |
| **tidal_sync.py** | The same for TIDAL, with matching by artist and title. |
| **playlists.py** | A service's playlists: listed once a run, and filled so that a playlist says when it is unfinished. |
| **run_lists.py** | The lists a run works from: set sheets, API sets and playlists, each read once. |
| **rematch.py** | The daily re-match: recent sets searched on Spotify again, in turn; playlists that gain tracks are refilled and republished to SwingStation. |
| **swingstation_publish.py** | Publishes sets to SwingStation from their Spotify playlists, newest first, and backfills the history. |
| **ingest_live_history.py** | Production live-play ingest from the two newest `.m3u` files. |
| **update_deejay_set_collection.py** | Local-only collection + JSON rebuild. |
| **generate_summaries.py** | Local-only summary generation. |
| **deduplicate_summary.py** | CLI / helper to deduplicate summary spreadsheets. |

---

## Environment variables

Every variable this cog reads is listed, with its default and whether it is
required, in [`.env.example`](.env.example).
[docs/CONFIGURATION.md](docs/CONFIGURATION.md) covers how the deployed
worker loads them and what each part does when one is missing. The API key
is this cog's own, `MUSIC_HISTORY_COG_API_KEY` (machine name
`music-history-cog`). Spotify's refresh token is set up once:
[docs/SPOTIFY_SETUP.md](docs/SPOTIFY_SETUP.md).

---

## Running locally with uv (DOC-013)

**Prerequisites:** Python ≥ 3.14, [uv](https://docs.astral.sh/uv/), and the
[Doppler CLI](https://docs.doppler.com/docs/install-cli). Secrets come from
this repo's own Doppler `dev` config — nothing reads a `.env` file, and local
commands use `dev`. A command that must act on production would say
`--config prd` explicitly (ecosystem-standards CFG-003); none here does.

```bash
brew install gnupg dopplerhq/cli/doppler   # once per machine
doppler login                              # once per machine

git clone git@github.com:mini-app-polis/music-history-cog.git
cd music-history-cog
doppler setup                              # reads doppler.yaml: music-history-cog / dev
uv sync --all-extras
uv run pre-commit install
uv run pre-commit run --all-files
uv run check-doppler-keys                  # every required .env.example name is in dev
```

Anything that needs secrets runs under `doppler run -- …`; the tests do not.

**Production flows** — the worker runs them on Lambda; locally, run one directly:

```bash
doppler run -- uv run python -u src/music_history_cog/process_new_files.py
doppler run -- uv run python -u src/music_history_cog/ingest_live_history.py
```

The folder IDs default to the production folders, and a local run ingests
into the development API. `process_new_files.py` therefore refuses to run
outside production unless `CSV_SOURCE_FOLDER_ID` is set in your shell (a
test drop-zone folder): left on the default it would archive the real drop
zone's CSVs into the development API.

**Local-only flows** — run modules directly. These call `post_run_finding(..., production_only=False)`, so their run reports are logged and never sent, whatever is set in your shell:

```bash
doppler run -- uv run python -m music_history_cog.generate_summaries
doppler run -- uv run python -m music_history_cog.update_deejay_set_collection
```

**deduplicate_summary** (spreadsheet IDs as arguments):

```bash
doppler run -- uv run python -u src/music_history_cog/deduplicate_summary.py <spreadsheet_id> [spreadsheet_id ...]
```

---

## Running tests

`tests/unit/` holds the unit tests; `tests/integration/` runs the Lambda
handler end to end on SQS events, with the API stubbed by respx and Drive,
Sheets and Spotify by in-memory fakes. One `uv run pytest` runs both.

```bash
uv sync --all-extras
uv run pytest
```

With coverage:

```bash
uv run pytest --cov=src --cov-report=term-missing
```

---

## Running pre-commit

```bash
uv run pre-commit install
```

```bash
uv run pre-commit run --all-files
```

Hooks match CI (ruff and related checks).

---

## Versioning

**semantic-release** on merge to `main`: conventional commits drive version bumps; do not hand-edit `pyproject.toml` or `CHANGELOG.md`.

---

## Dependencies

- **common-python-utils** — shared Google, Spotify, VirtualDJ and pipeline helpers ([GitHub](https://github.com/mini-app-polis/common-python-utils)).

---

## License

MIT © Kaiano Levine
