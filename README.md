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
- This directory checked out inside (or alongside) a checkout of the
  `tcia-query-skill` repo, so that `../scripts/tcia_v2_bundle.py` and
  `../cache/` are reachable. If you only have this repo, see "Pointing at an
  existing bundle" below instead.

## First-time setup

From inside this `patient-search/` directory:

```bash
# 1. Install Python dependencies
pip install -r requirements.txt

# 2. Download the TCIA metadata v2 release bundle (several GB; run from the
#    tcia-query-skill repo root, or adjust the path to scripts/tcia_v2_bundle.py)
python3 ../scripts/tcia_v2_bundle.py install --profile research_detail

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

`docker-compose.yml` builds from the parent (`tcia-query-skill`) repo root so
the image can reach `scripts/tcia_v2_bundle.py`. On every container start,
`docker-entrypoint.sh` re-installs the bundle and re-runs `harvest.py`
automatically, so no manual setup is needed beyond `docker compose up`.

## Pointing at an existing bundle

If you don't have a `tcia-query-skill` checkout alongside this one, set
`TCIA_V2_INSTALL_DIR` to point at a directory where the bundle is already
installed (e.g. one a colleague or CI job manages), then just run
`python3 harvest.py`:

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

