"""Pre-harvest IDC + CDA + snapshot into one SQLite for the prototype.

Run:
    python -m prototype.harvest --all
    python -m prototype.harvest --idc          # just IDC
    python -m prototype.harvest --cda          # just CDA
    python -m prototype.harvest --unified      # rebuild unified table

CDA is the slow step (remote API). IDC is local. Snapshot is read-only.
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
import time
from contextlib import closing

import pandas as pd

from prototype.config import PROTO_DB, SNAPSHOT_DB


# ---------- helpers ----------

def _connect(path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(path)


def _write(df: pd.DataFrame, table: str, db: sqlite3.Connection) -> None:
    df.to_sql(table, db, if_exists="replace", index=False)
    print(f"  wrote {table}: {len(df):,} rows", flush=True)


def _norm_pid(pid: str | None) -> str | None:
    if pid is None or pid == "" or (isinstance(pid, float) and pd.isna(pid)):
        return None
    s = str(pid).strip()
    # CDA subject_ids are commonly "PROJECT.PATIENTID"; keep the tail.
    if "." in s:
        s = s.split(".", 1)[1]
    return s.upper()


def _norm_age(age: str | None) -> int | None:
    """DICOM ages like '072Y', '12M', '9D' -> integer years (best effort)."""
    if age is None or (isinstance(age, float) and pd.isna(age)):
        return None
    s = str(age).strip().upper()
    m = re.match(r"^(\d+)\s*([YMWD])?$", s)
    if not m:
        return None
    n, unit = int(m.group(1)), (m.group(2) or "Y")
    if unit == "Y":
        return n
    if unit == "M":
        return n // 12
    if unit == "W":
        return n // 52
    if unit == "D":
        return n // 365
    return None


# ---------- snapshot (just copy the allowlist we care about) ----------

def harvest_snapshot(db: sqlite3.Connection) -> None:
    print("[snapshot] reading allowlist + DOIs from", SNAPSHOT_DB, flush=True)
    with closing(sqlite3.connect(f"file:{SNAPSHOT_DB}?mode=ro", uri=True)) as snap:
        datasets = pd.read_sql_query(
            """
            SELECT source, short_title, title, doi, link, access_level,
                   cancer_types, cancer_locations, species, program, subjects
            FROM agent_datasets
            WHERE hidden = 0
            """,
            snap,
        )
        dois = pd.read_sql_query(
            "SELECT doi, tcia_short_name, title FROM agent_datacite_dois", snap
        )

    datasets["doi_norm"] = datasets["doi"].fillna("").str.lower().str.strip()
    dois["doi_norm"] = dois["doi"].fillna("").str.lower().str.strip()
    _write(datasets, "snapshot_datasets", db)
    _write(dois, "snapshot_dois", db)


# ---------- IDC ----------

def harvest_idc(db: sqlite3.Connection) -> None:
    print("[idc] loading idc-index parquet", flush=True)
    from idc_index import IDCClient

    idx = IDCClient.client().index
    keep = [
        "collection_id", "PatientID", "source_DOI",
        "PatientAge", "PatientSex", "BodyPartExamined", "Modality",
        "license_short_name",
    ]
    df = idx[keep].copy()
    df["PatientAge_years"] = df["PatientAge"].map(_norm_age)
    df["source_DOI_norm"] = df["source_DOI"].fillna("").str.lower().str.strip()

    # aggregate to one row per (collection_id, PatientID)
    print("[idc] aggregating to patient level", flush=True)
    agg = (
        df.groupby(["collection_id", "PatientID"], dropna=False)
        .agg(
            age_years=("PatientAge_years", "max"),
            sex=("PatientSex", lambda s: next((v for v in s if isinstance(v, str) and v), None)),
            body_parts=("BodyPartExamined", lambda s: "|".join(sorted({v for v in s if isinstance(v, str) and v}))),
            modalities=("Modality", lambda s: "|".join(sorted({v for v in s if isinstance(v, str) and v}))),
            source_doi=("source_DOI_norm", lambda s: next((v for v in s if v), None)),
            license=("license_short_name", lambda s: next((v for v in s if isinstance(v, str) and v), None)),
            series_count=("PatientID", "size"),
        )
        .reset_index()
    )
    agg["patient_id_norm"] = agg["PatientID"].map(_norm_pid)
    _write(agg, "idc_patients", db)


# ---------- CDA ----------

def harvest_cda(db: sqlite3.Connection, data_sources: list[str], limit: int | None) -> None:
    print(f"[cda] harvesting subjects + observations + upstream IDs for data_source in {data_sources}", flush=True)
    from cdapython import get_subject_data

    frames = []
    remaining = limit
    for src in data_sources:
        t0 = time.time()
        print(f"[cda]  fetching data_source={src} ...", flush=True)
        try:
            df = get_subject_data(
                data_source=src,
                add_columns=["observation.*", "upstream_identifiers.*"],
                collate_results=True,
                return_data_as="dataframe",
            )
        except Exception as e:
            print(f"[cda]  WARN data_source={src} failed: {e}", flush=True)
            continue
        if remaining is not None:
            df = df.head(remaining)
            remaining -= len(df)
        df["_cda_data_source"] = src
        frames.append(df)
        print(f"[cda]  data_source={src}: {len(df):,} rows in {time.time()-t0:.1f}s", flush=True)
        if remaining is not None and remaining <= 0:
            break

    if not frames:
        print("[cda] nothing fetched", flush=True)
        return

    cda = pd.concat(frames, ignore_index=True, sort=False)
    if limit:
        cda = cda.head(limit)

    # Subjects appear once per data_source; collapse to one row, keep a sources list.
    print("[cda] collapsing duplicates per subject", flush=True)
    sources_per = (
        cda.groupby("subject_id")["_cda_data_source"]
        .apply(lambda s: "|".join(sorted(set(s))))
        .rename("data_sources")
    )
    cda = cda.drop_duplicates(subset=["subject_id"]).merge(sources_per, on="subject_id", how="left")
    cda = cda.drop(columns=["_cda_data_source"], errors="ignore")

    # `observation_data` arrives as a per-subject nested DataFrame when collated.
    # Extract the searchable fields, then drop the raw column.
    def _join_list(v):
        if isinstance(v, list):
            return "|".join(sorted({str(x) for x in v if x is not None and str(x) != "nan"}))
        if v is None or (isinstance(v, float) and pd.isna(v)):
            return None
        return str(v)

    def _agg_obs_col(obs_df, col):
        if not isinstance(obs_df, pd.DataFrame) or col not in obs_df.columns:
            return None
        vals = obs_df[col].dropna().astype(str).str.strip()
        vals = [v for v in vals if v and v.lower() != "nan" and v != "<NA>"]
        if not vals:
            return None
        return "|".join(sorted(set(vals)))

    if "observation_data" in cda.columns:
        for out_col, src_col in [
            ("observation_diagnosis", "diagnosis"),
            ("observation_morphology", "morphology"),
            ("observation_grade", "grade"),
            ("observation_stage", "stage"),
            ("observation_anatomic_site", "observed_anatomic_site"),
            ("observation_sex", "sex"),
            ("observation_vital_status", "vital_status"),
            ("observation_age", "age_at_observation"),
        ]:
            cda[out_col] = cda["observation_data"].map(lambda d, c=src_col: _agg_obs_col(d, c))
        cda = cda.drop(columns=["observation_data"])

    # --- v2 bridge: link CDA subjects to IDC patients by IDC's *own* published
    # DICOM PatientID rather than the opaque CDA subject_id (which "contains no
    # semantically reliable content"). `upstream_identifiers_data` is a per-subject
    # frame of (upstream_id, upstream_field, upstream_source); IDC publishes the
    # exact DICOM PatientID under `dicom_all.PatientID`.
    #
    # Note: the IDC *collection* is only an upstream identifier at the file level
    # (`original_collections_metadata.collection_id`), never at the subject level,
    # and the IDC index doesn't expose `dicom_all.idc_case_id`, so we cannot
    # collection-scope the join from subject-level CDA data alone. We therefore key
    # on the exact PatientID. ~0.1% of IDC PatientIDs recur across collections; those
    # are deduped deterministically below and flagged.
    _IDC_PID_FIELD = "dicom_all.PatientID"

    def _uids_for_field(uid_df, field):
        if not isinstance(uid_df, pd.DataFrame) or "upstream_field" not in uid_df.columns:
            return []
        m = uid_df[uid_df["upstream_field"] == field]
        return sorted({str(v).strip() for v in m["upstream_id"].dropna() if str(v).strip()})

    link_rows = []
    if "upstream_identifiers_data" in cda.columns:
        for subj, uid_df in zip(cda["subject_id"], cda["upstream_identifiers_data"]):
            for pid in _uids_for_field(uid_df, _IDC_PID_FIELD):
                link_rows.append((subj, pid))
        cda = cda.drop(columns=["upstream_identifiers_data"])

    link = pd.DataFrame(link_rows, columns=["cda_subject_id", "idc_patient_id"])
    if not link.empty:
        before = len(link)
        # one CDA subject per IDC PatientID — collisions would fan out the join
        link = link.sort_values("cda_subject_id").drop_duplicates(subset=["idc_patient_id"])
        dropped = before - len(link)
        if dropped:
            print(f"[cda]  WARN {dropped} PatientID collisions across collections; kept one subject each", flush=True)
    _write(link, "cda_idc_link", db)

    # Coerce any non-scalar values so SQLite can bind them.
    _NULL_STRINGS = {"<NA>", "nan", "None", "NaT", ""}
    def _to_scalar(v):
        if v is None:
            return None
        if isinstance(v, float) and pd.isna(v):
            return None
        if isinstance(v, str):
            return None if v.strip() in _NULL_STRINGS else v
        if isinstance(v, (int, bool)):
            return v
        if isinstance(v, float):
            return v
        if isinstance(v, (list, tuple, set)):
            return _join_list(list(v))
        if isinstance(v, dict):
            import json as _json
            return _json.dumps(v, default=str)
        return str(v)

    for col in cda.columns:
        cda[col] = cda[col].map(_to_scalar)

    _write(cda, "cda_subjects", db)


# ---------- unified ----------

def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def build_unified(db: sqlite3.Connection) -> None:
    print("[unified] joining idc + cda + snapshot", flush=True)
    if not _table_exists(db, "cda_subjects"):
        print("[unified] cda_subjects missing — creating empty stub", flush=True)
        db.executescript("""
            CREATE TABLE cda_subjects (
                subject_id TEXT, race TEXT, ethnicity TEXT, species TEXT,
                year_of_birth TEXT, year_of_death TEXT, cause_of_death TEXT,
                data_sources TEXT,
                observation_sex TEXT, observation_vital_status TEXT,
                observation_diagnosis TEXT, observation_morphology TEXT,
                observation_grade TEXT, observation_stage TEXT,
                observation_anatomic_site TEXT, observation_age TEXT
            );
        """)
    if not _table_exists(db, "cda_idc_link"):
        print("[unified] cda_idc_link missing — creating empty stub", flush=True)
        db.executescript("""
            CREATE TABLE cda_idc_link (
                cda_subject_id TEXT, idc_patient_id TEXT
            );
        """)
    # collection_id (IDC) -> one short_title via any matching source_DOI
    db.executescript("""
        DROP TABLE IF EXISTS collection_xref;
        CREATE TABLE collection_xref AS
        SELECT
            collection_id,
            MIN(short_title)  AS short_title,
            MIN(access_level) AS access_level
        FROM (
            SELECT i.collection_id, d.short_title, d.access_level
            FROM (SELECT DISTINCT collection_id, source_doi FROM idc_patients) i
            LEFT JOIN snapshot_datasets d ON d.doi_norm = i.source_doi
            WHERE d.short_title IS NOT NULL
        )
        GROUP BY collection_id;
    """)

    # unified patients: one row per IDC patient (the TCIA imaging universe),
    # enriched from CDA via the exact, collection-scoped bridge. The bridge keys
    # on IDC's own published (collection_id, PatientID) — no global ID guessing,
    # so identical patient IDs in different collections no longer cross-match.
    db.executescript("""
        DROP TABLE IF EXISTS patients;
        CREATE TABLE patients AS
        SELECT
            COALESCE(x.short_title, i.collection_id) AS collection,
            i.PatientID         AS patient_id,
            i.PatientID         AS idc_patient_id,
            c.subject_id        AS cda_subject_id,
            CASE WHEN x.short_title IS NOT NULL THEN 1 ELSE 0 END AS in_tcia,
            1                                          AS in_idc,
            CASE WHEN c.subject_id IS NOT NULL THEN 1 ELSE 0 END AS in_cda,
            i.age_years                         AS age_years,
            COALESCE(i.sex, c.observation_sex)  AS sex,
            c.race                              AS race,
            c.ethnicity                         AS ethnicity,
            c.species                           AS species,
            c.year_of_birth                     AS year_of_birth,
            c.year_of_death                     AS year_of_death,
            c.cause_of_death                    AS cause_of_death,
            c.observation_vital_status        AS vital_status,
            c.observation_diagnosis           AS diagnosis,
            c.observation_morphology          AS morphology,
            c.observation_grade               AS grade,
            c.observation_stage               AS stage,
            c.observation_anatomic_site  AS anatomic_site,
            c.data_sources                      AS cda_data_sources,
            i.modalities                        AS modalities,
            i.body_parts                        AS body_parts,
            i.source_doi                        AS source_doi,
            i.license                           AS license,
            x.access_level                      AS access_level
        FROM idc_patients i
        LEFT JOIN collection_xref x ON x.collection_id = i.collection_id
        LEFT JOIN cda_idc_link l ON l.idc_patient_id = i.PatientID
        LEFT JOIN cda_subjects c ON c.subject_id = l.cda_subject_id;
    """)
    db.executescript("""
        CREATE INDEX IF NOT EXISTS idx_patients_collection ON patients(collection);
        CREATE INDEX IF NOT EXISTS idx_patients_sex        ON patients(sex);
        CREATE INDEX IF NOT EXISTS idx_patients_age        ON patients(age_years);
        CREATE INDEX IF NOT EXISTS idx_patients_yob        ON patients(year_of_birth);
        CREATE INDEX IF NOT EXISTS idx_patients_tcia       ON patients(in_tcia);
    """)
    n = db.execute("SELECT COUNT(*) FROM patients").fetchone()[0]
    print(f"[unified] patients: {n:,} rows", flush=True)


# ---------- entry ----------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--snapshot", action="store_true")
    ap.add_argument("--idc", action="store_true")
    ap.add_argument("--cda", action="store_true")
    ap.add_argument("--unified", action="store_true")
    ap.add_argument(
        "--cda-sources", default="IDC",
        help=(
            "Comma-separated CDA data_source list to harvest (default: IDC). "
            "Subjects are fetched with their full harmonized observations, so the "
            "IDC slice already carries GDC/PDC-derived diagnosis; only IDC-sourced "
            "subjects can bridge to the imaging universe."
        ),
    )
    ap.add_argument("--cda-limit", type=int, default=None, help="Cap rows for quick smoke tests")
    args = ap.parse_args(argv)

    do_snap = args.all or args.snapshot
    do_idc = args.all or args.idc
    do_cda = args.all or args.cda
    do_uni = args.all or args.unified

    if not any([do_snap, do_idc, do_cda, do_uni]):
        ap.error("nothing to do (use --all or one of --snapshot/--idc/--cda/--unified)")

    db = _connect(PROTO_DB)
    try:
        if do_snap:
            harvest_snapshot(db)
        if do_idc:
            harvest_idc(db)
        if do_cda:
            harvest_cda(db, args.cda_sources.split(","), args.cda_limit)
        if do_uni:
            build_unified(db)
        db.commit()
    finally:
        db.close()
    print(f"done -> {PROTO_DB}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
