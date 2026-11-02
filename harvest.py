"""Pre-build the `patient_search` table app.py queries, once, instead of
re-joining the installed TCIA metadata v2 bundle on every request.

app.py used to ATTACH the participant-inventory, clinical, and snapshot
bundle files (several GB combined) on every request and rebuild a temp
`patient_search` table from scratch before running the user's actual filter
-- that join (plus a per-row correlated subquery for group_collection_count)
was the slow part, not the filter itself. This script does that join once
into a small on-disk SQLite file with indices on every filterable column;
app.py then just opens that file directly.

Install/refresh the source bundle first (from the tcia-query-skill repo root):
    python3 scripts/tcia_v2_bundle.py install --profile research_detail

Then, from inside the patient-search directory:
    python3 harvest.py
"""
from __future__ import annotations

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
    PARTICIPANT_INVENTORY_DB,
    PATIENT_SEARCH_DB,
    SNAPSHOT_DB,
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
    missing = [p for p in (PARTICIPANT_INVENTORY_DB, CLINICAL_DB, SNAPSHOT_DB) if not p.exists()]
    if missing:
        names = "\n".join(f"  - {p}" for p in missing)
        raise SystemExit(
            "TCIA metadata v2 bundle is not installed; missing:\n"
            f"{names}\n"
            "From the tcia-query-skill repo root, run:\n"
            "  python3 scripts/tcia_v2_bundle.py install --profile research_detail"
        )


def build(output_path: Path) -> None:
    _require_source_dbs()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_suffix(output_path.suffix + ".tmp")
    tmp_path.unlink(missing_ok=True)

    t0 = time.monotonic()
    db = sqlite3.connect(tmp_path)
    try:
        db.execute("ATTACH DATABASE ? AS inventory", (f"file:{PARTICIPANT_INVENTORY_DB}?mode=ro",))
        db.execute("ATTACH DATABASE ? AS clinical", (f"file:{CLINICAL_DB}?mode=ro",))
        db.execute("ATTACH DATABASE ? AS snapshot", (f"file:{SNAPSHOT_DB}?mode=ro",))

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

        print("[harvest] indexing", flush=True)
        for stmt in INDEX_STATEMENTS:
            db.execute(stmt)
        db.execute("CREATE UNIQUE INDEX idx_datasets_short_title ON datasets(short_title)")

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
                ("patient_search_rows", str(n_rows)),
                ("dataset_rows", str(n_datasets)),
            ],
        )

        # Bare ANALYZE touches every attached schema, including the read-only
        # inventory/clinical/snapshot bundle files — scope it to the (writable)
        # output database.
        db.execute("ANALYZE main")
        db.commit()
    finally:
        db.close()

    tmp_path.replace(output_path)
    print(f"[harvest] wrote {output_path} in {time.monotonic() - t0:.1f}s", flush=True)


if __name__ == "__main__":
    build(PATIENT_SEARCH_DB)
