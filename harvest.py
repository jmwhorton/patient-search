"""Pre-build the `patient_search` table app.py queries, once, instead of
re-joining the installed TCIA metadata v2 bundle on every request.

app.py used to ATTACH the participant-inventory, clinical, and snapshot
bundle files (several GB combined) on every request and rebuild a temp
`patient_search` table from scratch before running the user's actual filter
-- that join (plus a per-row correlated subquery for group_collection_count)
was the slow part, not the filter itself. This script does that join once
into a small on-disk SQLite file with indices on every filterable column;
app.py then just opens that file directly.

It also builds the per-series/per-asset lookup tables manifest generation
needs (`series_by_collection`, `image_url_by_collection`): real DICOM
SeriesInstanceUIDs from IDC (via the idc-index package's local series index
— not in any installed bundle file) and controlled-access collections, plus
direct asset URLs for public non-DICOM data (pathology, NIfTI, etc).

Install/refresh the source bundle first (from a sibling tcia-query-skill
checkout — see config.py's TCIA_QUERY_SKILL_DIR):
    python3 scripts/tcia_v2_bundle.py install --profile research_detail

Then, from inside the patient-search directory:
    python3 harvest.py

The new database is built in a temp file, validated (integrity check, non-empty
core tables, and no drastic row-count drop vs. the live copy — see
HARVEST_MIN_ROW_RATIO), and only then atomically renamed over the live file.
If any step fails the live database is left exactly as it was.

refresh.py / scheduler.py run this automatically each day after re-installing
the bundle; see config.py's "scheduled refresh" section.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from pathlib import Path

# Ensure local imports (for config.py) resolve even when launched elsewhere.
APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from config import (
    CLINICAL_DB,
    CONTROLLED_DB,
    HARVEST_MIN_ROW_RATIO,
    PARTICIPANT_INVENTORY_DB,
    PATIENT_SEARCH_DB,
    PUBLIC_NON_DICOM_DB,
    SNAPSHOT_DB,
    TCIA_QUERY_SKILL_DIR,
    clean_program_name,
)

# Same shape as app.py's old PATIENT_SEARCH_VIEW_SQL, minus the per-row
# correlated subquery (replaced by the `group_counts` temp table below) and
# with source tables qualified by the attachment aliases used here.
PATIENT_SEARCH_SQL = """
CREATE TABLE patient_search AS
SELECT p.participant_key, p.short_title AS collection, p.display_participant_id AS patient_id,
       1 AS has_imaging,
       p.has_open_data, p.has_controlled_data, p.has_public_dicom, p.has_public_non_dicom, p.has_clinical,
       p.data_domains, p.data_categories, p.data_types, p.modalities, p.file_formats,
       p.source_namespaces,
       g.participant_group_id, g.species, g.subject_category,
       gc.group_collection_count,
       c.sex_at_birth AS sex, c.race, c.ethnicity,
       CAST(NULLIF(c.age_at_diagnosis, '') AS REAL) AS age_at_diagnosis,
       CAST(NULLIF(c.age_at_treatment_years, '') AS REAL) AS age_at_treatment_years,
       CAST(NULLIF(c.age_at_enrollment_years, '') AS REAL) AS age_at_enrollment_years,
       CAST(NULLIF(c.age_at_imaging_years, '') AS REAL) AS age_at_imaging_years,
       c.primary_diagnosis AS diagnosis, c.primary_diagnosis_is_inferred,
       c.primary_site, c.primary_site_is_inferred, c.stage, c.grade, c.vital_status, c.screening_result,
       pl.program AS program
FROM inventory.agent_participant_search p
LEFT JOIN inventory.agent_participant_group_members g ON g.participant_key = p.participant_key
LEFT JOIN group_counts gc ON gc.participant_group_id = g.participant_group_id
LEFT JOIN clinical.agent_clinical_all_subjects c
  ON c.short_title = p.short_title AND c.subject_id = p.display_participant_id COLLATE NOCASE
LEFT JOIN program_lookup pl ON pl.short_title = p.short_title
UNION ALL
SELECT NULL, c.short_title, c.subject_id,
       0,
       NULL, NULL, NULL, NULL, 1,
       NULL, NULL, NULL, NULL, NULL,
       NULL,
       NULL, NULL, NULL,
       NULL,
       c.sex_at_birth, c.race, c.ethnicity,
       CAST(NULLIF(c.age_at_diagnosis, '') AS REAL),
       CAST(NULLIF(c.age_at_treatment_years, '') AS REAL),
       CAST(NULLIF(c.age_at_enrollment_years, '') AS REAL),
       CAST(NULLIF(c.age_at_imaging_years, '') AS REAL),
       c.primary_diagnosis, c.primary_diagnosis_is_inferred, c.primary_site, c.primary_site_is_inferred,
       c.stage, c.grade, c.vital_status, c.screening_result,
       pl.program
FROM clinical.agent_clinical_all_subjects c
LEFT JOIN program_lookup pl ON pl.short_title = c.short_title
WHERE c.has_imaging = 0;
"""

INDEX_STATEMENTS = [
    "CREATE INDEX idx_ps_participant_key ON patient_search(participant_key) WHERE participant_key IS NOT NULL",
    "CREATE INDEX idx_ps_collection_patient ON patient_search(collection, patient_id)",
    "CREATE INDEX idx_ps_patient_id ON patient_search(patient_id)",
    "CREATE INDEX idx_ps_participant_group_id ON patient_search(participant_group_id)",
    "CREATE INDEX idx_ps_has_imaging ON patient_search(has_imaging)",
    "CREATE INDEX idx_ps_sex ON patient_search(sex)",
    "CREATE INDEX idx_ps_race ON patient_search(race)",
    "CREATE INDEX idx_ps_ethnicity ON patient_search(ethnicity)",
    "CREATE INDEX idx_ps_species ON patient_search(species)",
    "CREATE INDEX idx_ps_subject_category ON patient_search(subject_category)",
    "CREATE INDEX idx_ps_vital_status ON patient_search(vital_status)",
    "CREATE INDEX idx_ps_grade ON patient_search(grade)",
    "CREATE INDEX idx_ps_program ON patient_search(program)",
    "CREATE INDEX idx_ps_diagnosis ON patient_search(diagnosis)",
    "CREATE INDEX idx_ps_stage ON patient_search(stage)",
    "CREATE INDEX idx_ps_primary_site ON patient_search(primary_site)",
    "CREATE INDEX idx_ps_group_collection_count ON patient_search(group_collection_count)",
    "CREATE INDEX idx_ps_has_open_data ON patient_search(has_open_data)",
    "CREATE INDEX idx_ps_has_controlled_data ON patient_search(has_controlled_data)",
    "CREATE INDEX idx_ps_has_public_dicom ON patient_search(has_public_dicom)",
    "CREATE INDEX idx_ps_has_public_non_dicom ON patient_search(has_public_non_dicom)",
    "CREATE INDEX idx_ps_has_clinical ON patient_search(has_clinical)",
]


def _require_source_dbs() -> None:
    missing = [
        p for p in (
            PARTICIPANT_INVENTORY_DB, CLINICAL_DB, SNAPSHOT_DB,
            CONTROLLED_DB, PUBLIC_NON_DICOM_DB,
        )
        if not p.exists()
    ]
    if missing:
        names = "\n".join(f"  - {p}" for p in missing)
        raise SystemExit(
            "TCIA metadata v2 bundle is not installed; missing:\n"
            f"{names}\n"
            f"Install it by running, from {TCIA_QUERY_SKILL_DIR}:\n"
            "  python3 scripts/tcia_v2_bundle.py install --profile research_detail\n"
            f"(resolved tcia-query-skill checkout: {TCIA_QUERY_SKILL_DIR} — override "
            "with TCIA_QUERY_SKILL_DIR, or set TCIA_V2_INSTALL_DIR directly if an "
            "install already exists elsewhere)"
        )


def _dataset_doi_map(db: sqlite3.Connection) -> dict[str, str]:
    """doi (lowercased) -> short_title, preferring a primary collection over
    an analysis-result/derived dataset when the same DOI is reused — mirrors
    how IDC's `source_DOI` can map to either, and a collection is the more
    useful manifest grouping."""
    best: dict[str, tuple[int, str]] = {}
    for doi, short_title, source in db.execute(
        "SELECT doi, short_title, source FROM datasets WHERE COALESCE(doi, '') != ''"
    ):
        doi_norm = doi.strip().lower()
        rank = 0 if source == "collections" else 1
        current = best.get(doi_norm)
        if current is None or rank < current[0]:
            best[doi_norm] = (rank, short_title)
    return {doi_norm: short_title for doi_norm, (_, short_title) in best.items()}


def _harvest_series_by_collection(db: sqlite3.Connection) -> None:
    """Real DICOM SeriesInstanceUIDs, keyed the same way `patient_search` is:
    (collection = short_title, patient_id_norm = UPPER(TRIM(patient_id))).

    Public (IDC) series aren't in any installed bundle file — only in the
    idc-index package's own local series index — so this is the one step
    that depends on it rather than the bundle. Controlled-access series come
    straight from the bundle's own pre-linked tables, which is simpler than
    the old pipeline needed (it had to scrape NBIA metadata digests for this).
    """
    import pandas as pd
    from idc_index import IDCClient

    db.execute(
        """
        CREATE TABLE series_by_collection (
            collection TEXT NOT NULL,
            patient_id_norm TEXT NOT NULL,
            series_instance_uid TEXT NOT NULL
        )
        """
    )

    print("[harvest] loading idc-index (public DICOM series)", flush=True)
    doi_map = _dataset_doi_map(db)
    idx = IDCClient.client().index[
        ["collection_id", "PatientID", "SeriesInstanceUID", "source_DOI"]
    ].copy()
    doi_norm = idx["source_DOI"].fillna("").str.lower().str.strip()
    # Fall back to IDC's own collection_id when its DOI doesn't match a known
    # WordPress short_title (rare) — same fallback the old pipeline used.
    idx["short_title"] = doi_norm.map(doi_map).fillna(idx["collection_id"])
    idx["patient_id_norm"] = idx["PatientID"].fillna("").str.strip().str.upper()
    idc_rows = idx[
        (idx["patient_id_norm"] != "")
        & idx["SeriesInstanceUID"].notna()
        & (idx["SeriesInstanceUID"] != "")
    ][["short_title", "patient_id_norm", "SeriesInstanceUID"]].drop_duplicates()
    db.executemany(
        "INSERT INTO series_by_collection VALUES (?, ?, ?)",
        idc_rows.itertuples(index=False, name=None),
    )
    print(f"[harvest]   {len(idc_rows):,} public IDC series rows", flush=True)

    print("[harvest] linking controlled-access series", flush=True)
    before = db.execute("SELECT COUNT(*) FROM series_by_collection").fetchone()[0]
    db.execute(
        """
        INSERT INTO series_by_collection
        SELECT cf.short_title, UPPER(TRIM(cf.participant_id)), l.SeriesInstanceUID
        FROM controlled.idc_series_links l
        JOIN controlled.controlled_files cf ON cf.controlled_file_id = l.controlled_file_id
        WHERE COALESCE(cf.participant_id, '') != ''
          AND COALESCE(l.SeriesInstanceUID, '') != ''
        """
    )
    after = db.execute("SELECT COUNT(*) FROM series_by_collection").fetchone()[0]
    print(f"[harvest]   {after - before:,} controlled-access series rows", flush=True)

    db.execute(
        "CREATE INDEX idx_series_by_collection ON series_by_collection(collection, patient_id_norm)"
    )


def _harvest_image_url_by_collection(db: sqlite3.Connection) -> None:
    """Direct asset URLs for public non-DICOM data (pathology, NIfTI,
    segmentations, etc.) — the manifest's fallback tier for a selected
    patient with no DICOM series at all."""
    print("[harvest] linking public non-DICOM asset URLs", flush=True)
    db.execute(
        """
        CREATE TABLE image_url_by_collection AS
        SELECT a.short_title AS collection,
               UPPER(TRIM(a.subject_id)) AS patient_id_norm,
               l.access_url AS image_url
        FROM public_non_dicom.public_non_dicom_assets a
        JOIN public_non_dicom.public_non_dicom_locations l ON l.asset_id = a.asset_id
        WHERE COALESCE(a.subject_id, '') != '' AND COALESCE(l.access_url, '') != ''
        """
    )
    (n,) = db.execute("SELECT COUNT(*) FROM image_url_by_collection").fetchone()
    print(f"[harvest]   {n:,} rows", flush=True)
    db.execute(
        "CREATE INDEX idx_image_url_by_collection ON image_url_by_collection(collection, patient_id_norm)"
    )


def build(output_path: Path) -> None:
    _require_source_dbs()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_suffix(output_path.suffix + ".tmp")
    tmp_path.unlink(missing_ok=True)

    t0 = time.monotonic()
    try:
        _build_into(tmp_path)
        _validate(tmp_path, output_path)
    except BaseException:
        # Never leave a half-built file around; the live DB is untouched.
        tmp_path.unlink(missing_ok=True)
        raise

    tmp_path.replace(output_path)
    print(f"[harvest] wrote {output_path} in {time.monotonic() - t0:.1f}s", flush=True)


class HarvestValidationError(RuntimeError):
    pass


def _validate(new_path: Path, live_path: Path) -> None:
    """Refuse to swap in a harvest that looks broken."""
    print("[harvest] validating", flush=True)
    db = sqlite3.connect(f"file:{new_path}?mode=ro", uri=True)
    try:
        (check,) = db.execute("PRAGMA quick_check").fetchone()
        if check != "ok":
            raise HarvestValidationError(f"integrity check failed: {check}")
        (new_rows,) = db.execute("SELECT COUNT(*) FROM patient_search").fetchone()
        (new_datasets,) = db.execute("SELECT COUNT(*) FROM datasets").fetchone()
    finally:
        db.close()
    if new_rows == 0 or new_datasets == 0:
        raise HarvestValidationError(
            f"new harvest is empty (patient_search={new_rows}, datasets={new_datasets})"
        )

    if HARVEST_MIN_ROW_RATIO > 0 and live_path.exists():
        try:
            live = sqlite3.connect(f"file:{live_path}?mode=ro", uri=True)
            try:
                (old_rows,) = live.execute("SELECT COUNT(*) FROM patient_search").fetchone()
            finally:
                live.close()
        except sqlite3.Error:
            old_rows = 0  # live copy unreadable — nothing sensible to compare to
        if old_rows and new_rows < old_rows * HARVEST_MIN_ROW_RATIO:
            raise HarvestValidationError(
                f"patient_search shrank from {old_rows:,} to {new_rows:,} rows "
                f"(below HARVEST_MIN_ROW_RATIO={HARVEST_MIN_ROW_RATIO:g}); keeping the "
                "live database. Set HARVEST_MIN_ROW_RATIO=0 to accept it anyway."
            )
    print(f"[harvest]   ok ({new_rows:,} patient_search rows)", flush=True)


def _build_into(tmp_path: Path) -> None:
    db = sqlite3.connect(tmp_path)
    try:
        db.execute("ATTACH DATABASE ? AS inventory", (f"file:{PARTICIPANT_INVENTORY_DB}?mode=ro",))
        db.execute("ATTACH DATABASE ? AS clinical", (f"file:{CLINICAL_DB}?mode=ro",))
        db.execute("ATTACH DATABASE ? AS snapshot", (f"file:{SNAPSHOT_DB}?mode=ro",))
        db.execute("ATTACH DATABASE ? AS controlled", (f"file:{CONTROLLED_DB}?mode=ro",))
        db.execute("ATTACH DATABASE ? AS public_non_dicom", (f"file:{PUBLIC_NON_DICOM_DB}?mode=ro",))

        print("[harvest] cleaning program names", flush=True)
        db.execute("CREATE TEMP TABLE program_lookup (short_title TEXT PRIMARY KEY, program TEXT)")
        db.executemany(
            "INSERT INTO program_lookup (short_title, program) VALUES (?, ?)",
            [
                (row[0], clean_program_name(row[1]))
                for row in db.execute("SELECT short_title, program FROM snapshot.agent_datasets")
            ],
        )

        print("[harvest] precomputing per-group collection counts", flush=True)
        db.execute(
            """
            CREATE TEMP TABLE group_counts AS
            SELECT participant_group_id, COUNT(DISTINCT short_title) AS group_collection_count
            FROM inventory.agent_participant_group_members
            GROUP BY participant_group_id
            """
        )

        print("[harvest] building patient_search (participants UNION clinical-only subjects)", flush=True)
        db.execute(PATIENT_SEARCH_SQL)
        (n_rows,) = db.execute("SELECT COUNT(*) FROM patient_search").fetchone()
        print(f"[harvest]   {n_rows:,} rows", flush=True)

        print("[harvest] copying dataset metadata", flush=True)
        db.execute("CREATE TABLE datasets AS SELECT * FROM snapshot.agent_datasets")
        (n_datasets,) = db.execute("SELECT COUNT(*) FROM datasets").fetchone()
        print(f"[harvest]   {n_datasets:,} rows", flush=True)

        db.execute("CREATE UNIQUE INDEX idx_datasets_short_title ON datasets(short_title)")
        _harvest_series_by_collection(db)
        _harvest_image_url_by_collection(db)
        (n_series,) = db.execute("SELECT COUNT(*) FROM series_by_collection").fetchone()
        (n_image_urls,) = db.execute("SELECT COUNT(*) FROM image_url_by_collection").fetchone()

        print("[harvest] indexing", flush=True)
        for stmt in INDEX_STATEMENTS:
            db.execute(stmt)

        db.execute(
            "CREATE TABLE harvest_meta (key TEXT PRIMARY KEY, value TEXT)"
        )
        db.executemany(
            "INSERT INTO harvest_meta (key, value) VALUES (?, ?)",
            [
                ("built_at_utc", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
                ("participant_inventory_db", str(PARTICIPANT_INVENTORY_DB)),
                ("clinical_db", str(CLINICAL_DB)),
                ("snapshot_db", str(SNAPSHOT_DB)),
                ("controlled_db", str(CONTROLLED_DB)),
                ("public_non_dicom_db", str(PUBLIC_NON_DICOM_DB)),
                ("patient_search_rows", str(n_rows)),
                ("dataset_rows", str(n_datasets)),
                ("series_by_collection_rows", str(n_series)),
                ("image_url_by_collection_rows", str(n_image_urls)),
            ],
        )

        # Bare ANALYZE touches every attached schema, including the read-only
        # bundle files attached above — scope it to the (writable) output
        # database.
        db.execute("ANALYZE main")
        db.commit()
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Build the patient_search database.")
    parser.add_argument(
        "--no-lock", action="store_true",
        help="skip the refresh lock (used by refresh.py, which already holds it)",
    )
    args = parser.parse_args()
    try:
        if args.no_lock:
            build(PATIENT_SEARCH_DB)
        else:
            from refresh import RefreshAlreadyRunning, refresh_lock
            try:
                with refresh_lock():
                    build(PATIENT_SEARCH_DB)
            except RefreshAlreadyRunning as exc:
                print(f"[harvest] {exc}; not starting a second harvest", file=sys.stderr)
                return 2
    except HarvestValidationError as exc:
        print(f"[harvest] validation failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
