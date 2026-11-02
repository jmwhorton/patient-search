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
sibling). On every container start, `docker-entrypoint.sh` re-installs the
bundle and re-runs `harvest.py` automatically, so no manual setup is needed
beyond `docker compose up`.

## Pointing at an existing bundle

If you don't have a `tcia-query-skill` checkout alongside this one, set
`TCIA_V2_INSTALL_DIR` to point at a directory where the bundle is already
installed (e.g. one a colleague or CI job manages) — this bypasses
`TCIA_QUERY_SKILL_DIR` entirely — then just run `python3 harvest.py`:

```bash
export TCIA_V2_INSTALL_DIR=/path/to/tcia-metadata-v2-latest
python3 harvest.py
```

## Refreshing the data later

The bundle and the harvested database are both point-in-time snapshots. To
pick up new TCIA releases, rerun steps 2 and 3 above (re-install, then
re-harvest). `harvest.py` writes to a temp file and atomically swaps it into
place, so a running app picks up the new data on its next request without
needing a restart.

