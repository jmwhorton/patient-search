# TCIA Patient Search (prototype)

A patient-centric search UI over TCIA metadata: filter by diagnosis, stage,
sex, age, species, modality, and more, across both imaged and clinical-only
subjects.

This app does not ship any data. It reads a small, pre-built SQLite database
(`data/patient_search.sqlite`) that is harvested from the TCIA metadata v2
release bundle maintained by the `tcia-query-skill` project, plus the
`idc-index` package's own public-DICOM series index. Both steps below are
required before the app will start.

It also supports turning a search selection (explicit row picks, or "select
all N matching") into a downloadable manifest CSV — real DICOM
`SeriesInstanceUID`s where available, falling back to a direct asset URL,
falling back to the dataset's TCIA page. See `harvest.py`'s module docstring
and `app.py`'s `_build_manifest` for how that resolution works.

## Prerequisites

- Python 3.10+
- A checkout of the `tcia-query-skill` repo *alongside* this one (a sibling
  directory, not a parent — this repo is not nested inside it):
  ```
  work/
    tcia-query-skill/   (scripts/tcia_v2_bundle.py, cache/)
    patient-search/     (this repo)
  ```
  `config.py` assumes this layout by default (`TCIA_QUERY_SKILL_DIR` =
  `../tcia-query-skill` relative to this repo). If your checkout is named
  differently or lives elsewhere, set `TCIA_QUERY_SKILL_DIR` to its path. If
  you don't have a `tcia-query-skill` checkout at all, see "Pointing at an
  existing bundle" below instead.

## First-time setup

From inside this `patient-search/` directory:

```bash
# 1. Install Python dependencies
pip install -r requirements.txt

# 2. Download the TCIA metadata v2 release bundle (several GB; run from
#    inside your sibling tcia-query-skill checkout)
cd ../tcia-query-skill
python3 scripts/tcia_v2_bundle.py install --profile research_detail
cd ../patient-search

# 3. Harvest it into the small, indexed database app.py actually queries.
#    First run downloads/caches idc-index's own public-DICOM series index
#    (tens of seconds to a few minutes); later runs reuse that local cache.
python3 harvest.py

# 4. Run the app
flask --app app run --debug --port 5050
```

Then open http://localhost:5050.

## Running with Docker instead

```bash
docker compose up --build
```

The image is self-contained at build time; `docker-compose.yml` bind-mounts
`scripts/tcia_v2_bundle.py` in from the sibling `tcia-query-skill` checkout
at runtime instead (set `TCIA_QUERY_SKILL_DIR` first if yours isn't a plain
sibling). The web app starts serving immediately; on first start (no
harvested DB in `./data` yet) the bundle is installed and harvested in the
background, and after that it refreshes daily — see "Automatic daily
refresh" below. `./data` is a volume, so restarts serve the last good data
straight away.

## Pointing at an existing bundle

If you don't have a `tcia-query-skill` checkout alongside this one, set
`TCIA_V2_INSTALL_DIR` to point at a directory where the bundle is already
installed (e.g. one a colleague or CI job manages) — this bypasses
`TCIA_QUERY_SKILL_DIR` entirely — then just run `python3 harvest.py`:

```bash
export TCIA_V2_INSTALL_DIR=/path/to/tcia-metadata-v2-latest
python3 harvest.py
```

## Automatic daily refresh

Once a day the app re-installs the bundle and re-runs `harvest.py`
(`refresh.py`), driven by `scheduler.py`. Under gunicorn (including Docker)
the scheduler starts automatically from `gunicorn.conf.py` — once, in its
own process, not per worker. With `flask run`, start it yourself in another
terminal: `python3 scheduler.py`.

The app never sees a partial refresh. It only reads
`data/patient_search.sqlite`, and that file is replaced in a single atomic
rename only after **all** of these succeed:

1. the bundle install exits cleanly (a failed install skips the harvest),
2. the harvest builds a complete new database in a temp file,
3. that database passes validation: SQLite integrity check, non-empty
   `patient_search` / `datasets`, and a row count no lower than
   `HARVEST_MIN_ROW_RATIO` (default 0.5) of the live one.

If any step fails, the previous data stays live, the temp file is removed,
and the run is retried. In-flight requests finish on the old file; the next
request sees the new one, no restart needed. Only one refresh/harvest runs
at a time (a lock in `data/.refresh.lock`).

| Env var | Default | Meaning |
|---|---|---|
| `REFRESH_ENABLED` | `true` | Run the scheduler under gunicorn |
| `REFRESH_TIME` | `03:00` | Daily run time, 24h `HH:MM` |
| `REFRESH_TZ` | local time (`America/Chicago` in compose) | IANA zone for `REFRESH_TIME` |
| `REFRESH_ON_START` | `if_missing` | Refresh at startup: `if_missing`, `always`, or `never` |
| `REFRESH_RETRIES` / `REFRESH_RETRY_DELAY_MINUTES` | `2` / `30` | Retries after a failed run |
| `REFRESH_INSTALL_TIMEOUT_MINUTES` / `REFRESH_HARVEST_TIMEOUT_MINUTES` | `180` / `120` | Per-step time limits (0 = none) |
| `BUNDLE_INSTALLER` | `<tcia-query-skill>/scripts/tcia_v2_bundle.py` | Installer script |
| `BUNDLE_PROFILE` | `research_detail` | Bundle profile to install |
| `HARVEST_MIN_ROW_RATIO` | `0.5` | Shrink guard; `0` disables |

Manual controls:

```bash
python3 refresh.py            # run a full refresh now (install + harvest)
python3 refresh.py --status   # last run, last success/error, next scheduled run
python3 harvest.py            # re-harvest only, from the installed bundle
```

`GET /api/refresh_status` returns the same status plus when the live data
was built. To run refreshes from cron or a separate container instead, set
`REFRESH_ENABLED=false` and call `python3 refresh.py` on your own schedule.
