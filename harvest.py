"""Pre-harvest every TCIA patient source into one SQLite.

Run from inside the patient-search directory:
    python harvest.py --all
    python harvest.py --idc          # just IDC imaging patients
    python harvest.py --nbia-digests # just NBIA digest PatientID/SeriesUID rows
    python harvest.py --pathdb       # just PathDB pathology patients
    python harvest.py --nifti        # just NIfTI (submitter) patients
    python harvest.py --controlled   # just controlled-access patients
    python harvest.py --cda          # just CDA diagnosis enrichment
    python harvest.py --unified      # rebuild the union `patients` table

The unified `patients` table is a UNION over every patient source, keyed on
(collection short_title, normalized patient_id) — NOT a left-join off IDC. The
WordPress allowlist (snapshot_datasets) is the authority for which collections
are TCIA-published; patients are unioned in from IDC, NBIA digests, PathDB,
NIfTI, and controlled-access metadata, then enriched with CDA diagnosis.

Sources by locality:
    - snapshot / PathDB / controlled / NIfTI : local SQLite (cache/*.sqlite)
    - IDC                                    : local idc-index parquet
    - CDA                                    : remote API (the one slow step)

The three metadata sidecars (controlled/nifti/pathology) are large optional
release assets; fetch them first with each script's `ensure` command:
    python ../scripts/tcia_controlled_access_metadata.py ensure
    python ../scripts/tcia_nifti_metadata.py ensure
    python ../scripts/tcia_pathology_metadata.py ensure
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

import pandas as pd

# Ensure local imports (for config.py) resolve even when launched outside this directory.
APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from config import CONTROLLED_DB, NIFTI_DB, PATHOLOGY_DB, PROTO_DB, SNAPSHOT_DB


# ---------- helpers ----------

def _connect(path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(path)


def _read_ro(path, query: str) -> pd.DataFrame:
    """Read a query from a read-only SQLite; empty frame if the file is absent."""
    if not path.exists():
        print(f"  (skip) {path} not present", flush=True)
        return pd.DataFrame()
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
        return pd.read_sql_query(query, conn)


def _write(df: pd.DataFrame, table: str, db: sqlite3.Connection) -> None:
    df.to_sql(table, db, if_exists="replace", index=False)
    print(f"  wrote {table}: {len(df):,} rows", flush=True)


def _norm_pid(pid: str | None) -> str | None:
    """Key for joining CDA subject_ids, which are commonly 'PROJECT.PATIENTID'."""
    if pid is None or pid == "" or (isinstance(pid, float) and pd.isna(pid)):
        return None
    s = str(pid).strip()
    if "." in s:
        s = s.split(".", 1)[1]
    return s.upper()


def _key_pid(pid: str | None) -> str | None:
    """Union key for real patient identifiers — trim + uppercase only.

    Unlike `_norm_pid` this does NOT strip a dotted prefix: IDC/PathDB/NIfTI/
    controlled patient IDs are authored identifiers whose dots are significant.
    """
    if pid is None or (isinstance(pid, float) and pd.isna(pid)):
        return None
    s = str(pid).strip()
    return s.upper() or None


def _key_collection(title: str | None) -> str | None:
    """Union key for a collection — lowercase alnum of the short_title.

    Matches the snapshot's short_title_key so IDC/PathDB/NIfTI/controlled
    collection names all reconcile to the WordPress allowlist.
    """
    if title is None or (isinstance(title, float) and pd.isna(title)):
        return None
    key = re.sub(r"[^a-z0-9]+", "", str(title).lower())
    return key or None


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


def _first(series):
    return next((v for v in series if isinstance(v, str) and v.strip()), None)


def _join_uniq(series):
    return "|".join(sorted({v.strip() for v in series if isinstance(v, str) and v.strip()})) or None


_URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.I)
_MANIFEST_EXT_RE = re.compile(r"\.(csv|xlsx|xls)(\?|$)", re.I)
_NBIA_DIGEST_RE = re.compile(r"nbia-digest[^\s'\"<>]*\.xls(?:x)?(\?|$)", re.I)


def _extract_http_urls(blob: object) -> list[str]:
    if not isinstance(blob, str) or not blob.strip():
        return []
    found: list[str] = []
    text = blob.strip()
    if text.lower().startswith(("http://", "https://")):
        found.append(text)
    found.extend(m.group(0) for m in _URL_RE.finditer(blob))

    urls: list[str] = []
    seen: set[str] = set()
    for raw in found:
        url = raw.strip().strip("\"'()[]{}<>,;")
        if url and url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


def _candidate_urls(
    download_url: object, download_metadata: object, pattern: re.Pattern[str]
) -> list[tuple[str, str]]:
    """Extract candidate URLs from both fields, tagged by source field."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for field_name, blob in (("download_url", download_url), ("download_metadata", download_metadata)):
        for url in _extract_http_urls(blob):
            if pattern.search(url) and url not in seen:
                seen.add(url)
                out.append((url, field_name))
    return out


# ---------- snapshot: the collection allowlist (the spine) ----------

def harvest_snapshot(db: sqlite3.Connection) -> None:
    print("[snapshot] reading allowlist + DOIs from", SNAPSHOT_DB, flush=True)
    datasets = _read_ro(
        SNAPSHOT_DB,
        """
        SELECT source, short_title, title, doi, link, access_level,
               cancer_types, cancer_locations, species, program, subjects
        FROM agent_datasets
        WHERE hidden = 0
        """,
    )
    dois = _read_ro(SNAPSHOT_DB, "SELECT doi, tcia_short_name, title FROM agent_datacite_dois")

    datasets["doi_norm"] = datasets["doi"].fillna("").str.lower().str.strip()
    datasets["collection_key"] = datasets["short_title"].map(_key_collection)
    dois["doi_norm"] = dois["doi"].fillna("").str.lower().str.strip()
    _write(datasets, "snapshot_datasets", db)
    _write(dois, "snapshot_dois", db)


# ---------- IDC (imaging) ----------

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

    # Group by (collection_id, PatientID, source_DOI): IDC tags source_DOI per
    # series, so one IDC collection carries several DOIs (a base collection plus
    # its derived/annotation datasets). Keeping the DOI in the key means each
    # dataset membership becomes its own row, so a patient who contributes series
    # to LIDC-IDRI *and* DICOM-LIDC-IDRI-Nodules lands in both collections rather
    # than being collapsed (and mislabeled) into one.
    print("[idc] aggregating to (collection, patient, dataset-DOI) level", flush=True)
    agg = (
        df.groupby(["collection_id", "PatientID", "source_DOI_norm"], dropna=False)
        .agg(
            age_years=("PatientAge_years", "max"),
            sex=("PatientSex", _first),
            body_parts=("BodyPartExamined", _join_uniq),
            modalities=("Modality", _join_uniq),
            license=("license_short_name", _first),
            series_count=("PatientID", "size"),
        )
        .reset_index()
        .rename(columns={"source_DOI_norm": "source_doi"})
    )
    agg["patient_id_norm"] = agg["PatientID"].map(_norm_pid)
    _write(agg, "idc_patients", db)


# ---------- PathDB (non-DICOM pathology) ----------

def harvest_pathdb(db: sqlite3.Connection) -> None:
    """Pathology patients from the pathology sidecar's PathDB crosswalk.

    The crosswalk already resolves PathDB collections to WordPress short titles,
    so this is a cleaner collection key than the raw snapshot PathDB rows.
    """
    print("[pathdb] reading pathology sidecar crosswalk from", PATHOLOGY_DB, flush=True)
    df = _read_ro(
        PATHOLOGY_DB,
        """
        SELECT short_title, patient_id, species, cancer_type, cancer_location, modality
        FROM pathdb_slide_crosswalk
        WHERE COALESCE(patient_id, '') != ''
        """,
    )
    if df.empty:
        print("[pathdb] no pathology sidecar rows; falling back to base snapshot", flush=True)
        df = _read_ro(
            SNAPSHOT_DB,
            """
            SELECT collection AS short_title, patient_id, species,
                   cancer_type, cancer_location, modality
            FROM agent_pathdb_slides
            WHERE COALESCE(patient_id, '') != ''
            """,
        )
    if df.empty:
        _write(df.assign(collection_key=None, patient_id_norm=None), "pathdb_patients", db)
        return

    agg = (
        df.groupby(["short_title", "patient_id"], dropna=False)
        .agg(
            species=("species", _first),
            cancer_type=("cancer_type", _join_uniq),
            cancer_location=("cancer_location", _join_uniq),
            modalities=("modality", _join_uniq),
            slide_count=("patient_id", "size"),
        )
        .reset_index()
    )
    agg["collection_key"] = agg["short_title"].map(_key_collection)
    agg["patient_id_norm"] = agg["patient_id"].map(_key_pid)
    _write(agg, "pathdb_patients", db)


# ---------- NIfTI (submitter-provided imaging) ----------

def harvest_nifti(db: sqlite3.Connection) -> None:
    print("[nifti] reading nifti sidecar subjects from", NIFTI_DB, flush=True)
    df = _read_ro(
        NIFTI_DB,
        """
        SELECT short_title, subject_id, source_doi, modality, body_part_examined
        FROM agent_nifti_files
        WHERE COALESCE(subject_id, '') != ''
        """,
    )
    if df.empty:
        _write(df.assign(collection_key=None, patient_id_norm=None), "nifti_patients", db)
        return

    agg = (
        df.groupby(["short_title", "subject_id"], dropna=False)
        .agg(
            source_doi=("source_doi", lambda s: next((str(v).lower().strip() for v in s
                                                      if isinstance(v, str) and v.strip()), None)),
            modalities=("modality", _join_uniq),
            body_parts=("body_part_examined", _join_uniq),
            file_count=("subject_id", "size"),
        )
        .reset_index()
        .rename(columns={"subject_id": "patient_id"})
    )
    agg["collection_key"] = agg["short_title"].map(_key_collection)
    agg["patient_id_norm"] = agg["patient_id"].map(_key_pid)
    _write(agg, "nifti_patients", db)


# ---------- controlled-access (public metadata only) ----------

def harvest_controlled(db: sqlite3.Connection) -> None:
    """Controlled-access patients from public file-grain metadata.

    Only public metadata is stored (per the controlled-access policy); the
    files themselves remain authorization-gated. `access_level` on the unified
    row flags this so the UI can present them as discover-but-request.
    """
    print("[controlled] reading controlled-access sidecar from", CONTROLLED_DB, flush=True)
    df = _read_ro(
        CONTROLLED_DB,
        """
        SELECT short_title, route_system,
               COALESCE(NULLIF(participant_id, ''), patient_id) AS patient_id,
               patient_age, patient_sex, race, ethnicity, species_description,
               diagnosis, modality, body_part_examined
        FROM agent_controlled_files
        WHERE COALESCE(NULLIF(participant_id, ''), patient_id) IS NOT NULL
          AND COALESCE(NULLIF(participant_id, ''), patient_id) != ''
        """,
    )
    if df.empty:
        _write(df.assign(collection_key=None, patient_id_norm=None), "controlled_patients", db)
        return

    df["age_years"] = df["patient_age"].map(_norm_age)
    agg = (
        df.groupby(["short_title", "patient_id"], dropna=False)
        .agg(
            route_system=("route_system", _first),
            age_years=("age_years", "max"),
            sex=("patient_sex", _first),
            race=("race", _first),
            ethnicity=("ethnicity", _first),
            species=("species_description", _first),
            diagnosis=("diagnosis", _join_uniq),
            modalities=("modality", _join_uniq),
            body_parts=("body_part_examined", _join_uniq),
            file_count=("patient_id", "size"),
        )
        .reset_index()
    )
    agg["collection_key"] = agg["short_title"].map(_key_collection)
    agg["patient_id_norm"] = agg["patient_id"].map(_key_pid)
    _write(agg, "controlled_patients", db)


# ---------- analysis-result subject manifests ----------

def _known_patient_ids(db: sqlite3.Connection) -> set[str]:
    """Uppercased patient IDs already staged — used to score manifest columns."""
    known: set[str] = set()
    for table, col in [("idc_patients", "PatientID"), ("pathdb_patients", "patient_id"),
                       ("nifti_patients", "patient_id"), ("controlled_patients", "patient_id"),
                       ("nbia_digest_series", "patient_id")]:
        if _table_exists(db, table):
            known.update(
                str(r[0]).strip().upper()
                for r in db.execute(f"SELECT DISTINCT {col} FROM {table} WHERE {col} IS NOT NULL")
                if str(r[0]).strip()
            )
    return known


def harvest_nbia_digests(db: sqlite3.Connection) -> None:
    """Harvest per-series PatientID links from NBIA digest CSV/XLS(X) files."""
    from manifest_extract import extract_nbia_digest_series

    print("[nbia-digest] scanning download metadata for digest files", flush=True)
    datasets = _read_ro(
        SNAPSHOT_DB,
        """
        SELECT d.short_title, dl.download_url, dl.download_metadata
        FROM agent_datasets d
        JOIN agent_current_downloads dl ON dl.short_title = d.short_title
        WHERE d.hidden = 0
          AND d.source IN ('collections', 'analysis-results')
          AND (
            lower(COALESCE(dl.download_url, '')) LIKE '%nbia-digest%.xlsx%'
            OR lower(COALESCE(dl.download_url, '')) LIKE '%nbia-digest%.xls%'
            OR lower(COALESCE(dl.download_metadata, '')) LIKE '%nbia-digest%.xlsx%'
            OR lower(COALESCE(dl.download_metadata, '')) LIKE '%nbia-digest%.xls%'
          )
        """,
    )

    urls_by_dataset: dict[str, list[tuple[str, str]]] = {}
    for short_title, download_url, download_metadata in datasets.itertuples(index=False, name=None):
        candidates = _candidate_urls(download_url, download_metadata, _NBIA_DIGEST_RE)
        if not candidates:
            continue
        bucket = urls_by_dataset.setdefault(short_title, [])
        seen = {u for u, _ in bucket}
        for url, field_name in candidates:
            if url in seen:
                continue
            bucket.append((url, field_name))
            seen.add(url)

    rows = []
    ok = fail = 0
    for short_title, candidates in sorted(urls_by_dataset.items()):
        chosen = None
        chosen_url = None
        chosen_field = None
        for url, field_name in candidates:
            res = extract_nbia_digest_series(url)
            if res["error"] or not res["rows"]:
                continue
            if chosen is None or res["total"] > chosen["total"]:
                chosen = res
                chosen_url = url
                chosen_field = field_name

        if chosen is None:
            fail += 1
            print(f"[nbia-digest]  skip {short_title}: no usable digest rows in {len(candidates)} file(s)", flush=True)
            continue

        ok += 1
        sheet = f", sheet='{chosen['sheet']}'" if chosen.get("sheet") else ""
        print(
            f"[nbia-digest]  {short_title}: {chosen['total']} rows "
            f"(patient_col='{chosen['patient_column']}', series_col='{chosen['series_column']}'{sheet}, from={chosen_field})",
            flush=True,
        )
        for item in chosen["rows"]:
            rows.append(
                (
                    short_title,
                    item["patient_id"],
                    item["series_instance_uid"],
                    chosen_url,
                    chosen_field,
                )
            )

    dig = pd.DataFrame(
        rows,
        columns=["short_title", "patient_id", "series_instance_uid", "source_url", "source_field"],
    ).drop_duplicates()
    if not dig.empty:
        dig["collection_key"] = dig["short_title"].map(_key_collection)
        dig["patient_id_norm"] = dig["patient_id"].map(_key_pid)
        dig["series_instance_uid_norm"] = dig["series_instance_uid"].fillna("").map(lambda s: str(s).strip())
    else:
        dig = dig.assign(
            collection_key=pd.Series(dtype=str),
            patient_id_norm=pd.Series(dtype=str),
            series_instance_uid_norm=pd.Series(dtype=str),
        )
    _write(dig, "nbia_digest_series", db)
    print(f"[nbia-digest] datasets with rows: {ok}, skipped: {fail}", flush=True)


def harvest_manifests(db: sqlite3.Connection, include_collections: bool = False) -> None:
    """Extract per-subject IDs from analysis-result datasets' public manifests.

    Annotation/derived datasets aren't ingested into IDC/PathDB/NIfTI, so their
    patients never materialize. Each publishes a public CSV/XLS(X) subject manifest;
    we fetch it, pick the patient-ID column by scoring (see manifest_extract), and
    add one membership row per (dataset, subject). Covers analysis-results by
    default; pass include_collections to also try patientless primary collections.
    """
    from manifest_extract import extract_subject_ids

    known = _known_patient_ids(db)
    print(f"[manifest] scoring against {len(known):,} known patient IDs", flush=True)

    # Allowlist collections (not analysis-results), keyed for name-based parent
    # lookup: an `X-Tumor-Annotations` dataset's subjects are the subjects of the
    # gated trial `X`, so we map them back onto `X` when it's a real collection.
    allow = _read_ro(
        SNAPSHOT_DB,
        "SELECT short_title FROM agent_datasets WHERE hidden=0 AND source='collections'",
    )
    parent_by_key = {_key_collection(t): t for t in allow["short_title"] if _key_collection(t)}
    _ANNOTATION_SUFFIX = re.compile(r"^(.*)-tumor-annotations$", re.I)

    def _parent_collection(short_title: str) -> str | None:
        m = _ANNOTATION_SUFFIX.match(short_title)
        if not m:
            return None
        return parent_by_key.get(_key_collection(m.group(1)))

    sources = "('collections','analysis-results')" if include_collections else "('analysis-results')"
    datasets = _read_ro(
        SNAPSHOT_DB,
        f"""
                SELECT d.short_title, d.source, dl.download_url, dl.download_metadata
        FROM agent_datasets d
        JOIN agent_current_downloads dl ON dl.short_title = d.short_title
        WHERE d.hidden = 0 AND d.source IN {sources}
                    AND (
                        lower(COALESCE(dl.download_url, '')) LIKE '%.csv%'
                        OR lower(COALESCE(dl.download_url, '')) LIKE '%.xlsx%'
                        OR lower(COALESCE(dl.download_url, '')) LIKE '%.xls%'
                        OR lower(COALESCE(dl.download_metadata, '')) LIKE '%.csv%'
                        OR lower(COALESCE(dl.download_metadata, '')) LIKE '%.xlsx%'
                        OR lower(COALESCE(dl.download_metadata, '')) LIKE '%.xls%'
                    )
        """,
    )
    # Primary collections only get the manifest pass when no *primary* source
    # (IDC/PathDB/NIfTI/controlled) already covers them — a covered collection has
    # authoritative patients, so re-mining its CSVs only risks false extractions.
    # We deliberately ignore prior manifest coverage here, else a manifest-only
    # collection would be skipped on the next run and vanish. Analysis-results
    # always run.
    covered_now: set[str] = set()
    if include_collections and _table_exists(db, "patients"):
        cols = {r[1] for r in db.execute("PRAGMA table_info(patients)")}
        primary = [c for c in ("in_idc", "in_pathdb", "in_nifti", "in_controlled") if c in cols]
        if primary:
            pred = " OR ".join(f"{c}=1" for c in primary)
            covered_now = {r[0] for r in db.execute(
                f"SELECT DISTINCT collection FROM patients WHERE in_tcia=1 AND ({pred})")}

    # One dataset can have several candidate downloads from url/metadata; try
    # each until one yields a subject column, so we avoid merging junk sheets.
    urls_by_dataset: dict[str, list[tuple[str, str]]] = {}
    for short_title, source, download_url, download_metadata in datasets.itertuples(index=False, name=None):
        if source == "collections" and short_title in covered_now:
            continue
        candidates = _candidate_urls(download_url, download_metadata, _MANIFEST_EXT_RE)
        if not candidates:
            continue
        bucket = urls_by_dataset.setdefault(short_title, [])
        seen = {u for u, _ in bucket}
        for url, field_name in candidates:
            if url in seen:
                continue
            bucket.append((url, field_name))
            seen.add(url)

    rows = []
    ok = fail = 0
    for short_title, urls in sorted(urls_by_dataset.items()):
        # Try every candidate manifest and keep the strongest result.
        # Prefer the result matching the most known patient IDs, then subjects.
        # (A dataset can ship blank-header feature sheets alongside the real
        # subject list; best-of avoids locking onto a junk sheet.)
        chosen = None
        chosen_field = None
        for url, field_name in urls:
            res = extract_subject_ids(url, known)
            if res["error"] or not res["ids"]:
                continue
            if chosen is None or (res["matched_known"], res["total"]) > (chosen["matched_known"], chosen["total"]):
                chosen = res
                chosen_field = field_name
        if chosen is None:
            fail += 1
            print(f"[manifest]  skip {short_title}: no subject column in {len(urls)} file(s)", flush=True)
            continue
        ok += 1
        # A row-index ID column (dense 1..N integers) isn't a real PatientID; make
        # it globally unique by scoping to the collection and tagging it so the
        # value is self-documenting as fabricated: "CDD-CESM-1-appended-id".
        if chosen.get("synthetic"):
            ids = [f"{short_title}-{pid}-appended-id" for pid in chosen["ids"]]
            note = " [row-index → collection-scoped, tagged appended-id]"
        else:
            ids = list(chosen["ids"])
            note = ""
        sheet = f", sheet='{chosen['sheet']}'" if chosen.get("sheet") else ""
        print(f"[manifest]  {short_title}: {chosen['total']} subjects "
              f"(col='{chosen['column']}'{sheet}, from={chosen_field}, {chosen['matched_known']} already indexed){note}",
              flush=True)
        for pid in ids:
            rows.append((short_title, pid))
        # Map an annotation dataset's subjects back onto its gated parent trial,
        # so `A091105-Tumor-Annotations` also fills the empty `A091105` collection.
        parent = _parent_collection(short_title)
        if parent:
            for pid in ids:
                rows.append((parent, pid))
            print(f"[manifest]    ↳ mapped {chosen['total']} subjects back to parent '{parent}'", flush=True)

    man = pd.DataFrame(rows, columns=["short_title", "patient_id"]).drop_duplicates()
    if not man.empty:
        man["collection_key"] = man["short_title"].map(_key_collection)
        man["patient_id_norm"] = man["patient_id"].map(_key_pid)
    else:
        man = man.assign(collection_key=pd.Series(dtype=str), patient_id_norm=pd.Series(dtype=str))
    _write(man, "manifest_patients", db)
    print(f"[manifest] datasets with subjects: {ok}, skipped: {fail}", flush=True)


# ---------- CDA (harmonized diagnosis enrichment) ----------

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

    print("[cda] collapsing duplicates per subject", flush=True)
    sources_per = (
        cda.groupby("subject_id")["_cda_data_source"]
        .apply(lambda s: "|".join(sorted(set(s))))
        .rename("data_sources")
    )
    cda = cda.drop_duplicates(subset=["subject_id"]).merge(sources_per, on="subject_id", how="left")
    cda = cda.drop(columns=["_cda_data_source"], errors="ignore")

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

    # v2 bridge: link CDA subjects to IDC patients by IDC's own published DICOM
    # PatientID (dicom_all.PatientID), not the opaque CDA subject_id.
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
        link = link.sort_values("cda_subject_id").drop_duplicates(subset=["idc_patient_id"])
        dropped = before - len(link)
        if dropped:
            print(f"[cda]  WARN {dropped} PatientID collisions across collections; kept one subject each", flush=True)
    _write(link, "cda_idc_link", db)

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


def _ensure_stub(db: sqlite3.Connection, name: str, ddl: str) -> None:
    if not _table_exists(db, name):
        print(f"[unified] {name} missing — creating empty stub", flush=True)
        db.executescript(ddl)


def build_unified(db: sqlite3.Connection) -> None:
    print("[unified] building union over IDC + NBIA digest + PathDB + NIfTI + controlled", flush=True)

    # Stubs so a partial harvest still builds.
    _ensure_stub(db, "idc_patients", """
        CREATE TABLE idc_patients (
            collection_id TEXT, PatientID TEXT, age_years INTEGER, sex TEXT,
            body_parts TEXT, modalities TEXT, source_doi TEXT, license TEXT,
            series_count INTEGER, patient_id_norm TEXT
        );""")
    _ensure_stub(db, "pathdb_patients", """
        CREATE TABLE pathdb_patients (
            short_title TEXT, patient_id TEXT, species TEXT, cancer_type TEXT,
            cancer_location TEXT, modalities TEXT, slide_count INTEGER,
            collection_key TEXT, patient_id_norm TEXT
        );""")
    _ensure_stub(db, "nifti_patients", """
        CREATE TABLE nifti_patients (
            short_title TEXT, patient_id TEXT, source_doi TEXT, modalities TEXT,
            body_parts TEXT, file_count INTEGER, collection_key TEXT, patient_id_norm TEXT
        );""")
    _ensure_stub(db, "nbia_digest_series", """
        CREATE TABLE nbia_digest_series (
            short_title TEXT, patient_id TEXT, series_instance_uid TEXT,
            source_url TEXT, source_field TEXT,
            collection_key TEXT, patient_id_norm TEXT, series_instance_uid_norm TEXT
        );""")
    _ensure_stub(db, "controlled_patients", """
        CREATE TABLE controlled_patients (
            short_title TEXT, patient_id TEXT, route_system TEXT, age_years INTEGER,
            sex TEXT, race TEXT, ethnicity TEXT, species TEXT, diagnosis TEXT,
            modalities TEXT, body_parts TEXT, file_count INTEGER,
            collection_key TEXT, patient_id_norm TEXT
        );""")
    _ensure_stub(db, "cda_subjects", """
        CREATE TABLE cda_subjects (
            subject_id TEXT, race TEXT, ethnicity TEXT, species TEXT,
            year_of_birth TEXT, year_of_death TEXT, cause_of_death TEXT,
            data_sources TEXT, observation_sex TEXT, observation_vital_status TEXT,
            observation_diagnosis TEXT, observation_morphology TEXT,
            observation_grade TEXT, observation_stage TEXT,
            observation_anatomic_site TEXT, observation_age TEXT
        );""")
    _ensure_stub(db, "cda_idc_link", """
        CREATE TABLE cda_idc_link (cda_subject_id TEXT, idc_patient_id TEXT);""")
    _ensure_stub(db, "manifest_patients", """
        CREATE TABLE manifest_patients (
            short_title TEXT, patient_id TEXT, collection_key TEXT, patient_id_norm TEXT
        );""")

    # Map each dataset DOI -> its WordPress dataset. IDC tags source_DOI per
    # series, and each DOI identifies exactly one TCIA dataset, so we resolve a
    # patient's collection from *their* DOI rather than collapsing an IDC
    # collection_id to one label. When a DOI somehow matches more than one
    # dataset, prefer the base collection over an analysis-result sibling.
    db.executescript("""
        DROP TABLE IF EXISTS dataset_by_doi;
        CREATE TABLE dataset_by_doi AS
        WITH ranked AS (
            SELECT doi_norm, short_title, collection_key, access_level,
                   ROW_NUMBER() OVER (
                       PARTITION BY doi_norm
                       ORDER BY CASE WHEN source='collections' THEN 0 ELSE 1 END, short_title
                   ) AS rn
            FROM snapshot_datasets
            WHERE COALESCE(doi_norm, '') != ''
        )
        SELECT doi_norm, short_title, collection_key, access_level
        FROM ranked WHERE rn = 1;

        DROP TABLE IF EXISTS idc_verified_keys;
        CREATE TABLE idc_verified_keys AS
        SELECT DISTINCT
               COALESCE(dm.collection_key,
                        lower(replace(replace(replace(i.collection_id,'_',''),'-',''),' ',''))) AS collection_key,
               UPPER(TRIM(i.PatientID)) AS patient_id_norm
        FROM idc_patients i
        LEFT JOIN dataset_by_doi dm ON dm.doi_norm = i.source_doi
        WHERE UPPER(TRIM(i.PatientID)) != '';

        CREATE INDEX IF NOT EXISTS idx_idc_verified_keys
            ON idc_verified_keys(collection_key, patient_id_norm);
    """)

    # One normalized row per patient-source contribution. `collection_key` and
    # `patient_id_norm` are the union key; NULL keys are dropped (unmatchable).
    db.executescript("""
        DROP TABLE IF EXISTS patient_source_rows;
        CREATE TABLE patient_source_rows (
            source TEXT, collection_key TEXT, collection_display TEXT,
            patient_id TEXT, patient_id_norm TEXT,
            age_years INTEGER, sex TEXT, race TEXT, ethnicity TEXT, species TEXT,
            diagnosis TEXT, cancer_type TEXT, modalities TEXT, body_parts TEXT,
            source_doi TEXT, license TEXT, route_system TEXT
        );

        -- IDC: one row per (dataset, patient). Attribute to the dataset matching
        -- the series' own source_doi; if the DOI isn't in the allowlist, fall
        -- back to the normalized collection_id (which still reconciles to the
        -- allowlist short_title in the final join when one exists).
        INSERT INTO patient_source_rows
        SELECT 'idc',
               COALESCE(dm.collection_key,
                        lower(replace(replace(replace(i.collection_id,'_',''),'-',''),' ',''))),
               COALESCE(dm.short_title, i.collection_id),
               i.PatientID, UPPER(TRIM(i.PatientID)),
               i.age_years, i.sex, NULL, NULL, NULL,
               NULL, NULL, i.modalities, i.body_parts,
               i.source_doi, i.license, NULL
        FROM idc_patients i
        LEFT JOIN dataset_by_doi dm ON dm.doi_norm = i.source_doi
        WHERE UPPER(TRIM(i.PatientID)) != '';

        -- PathDB pathology
        INSERT INTO patient_source_rows
        SELECT 'pathdb', p.collection_key, p.short_title,
               p.patient_id, p.patient_id_norm,
               NULL, NULL, NULL, NULL, p.species,
               NULL, p.cancer_type, p.modalities, NULL,
               NULL, NULL, NULL
        FROM pathdb_patients p
        WHERE p.collection_key IS NOT NULL AND p.patient_id_norm IS NOT NULL;

        -- NIfTI
        INSERT INTO patient_source_rows
        SELECT 'nifti', n.collection_key, n.short_title,
               n.patient_id, n.patient_id_norm,
               NULL, NULL, NULL, NULL, NULL,
               NULL, NULL, n.modalities, n.body_parts,
               n.source_doi, NULL, NULL
        FROM nifti_patients n
        WHERE n.collection_key IS NOT NULL AND n.patient_id_norm IS NOT NULL;

         -- NBIA digest: per-series patient links from NBIA export files.
         INSERT INTO patient_source_rows
         SELECT 'nbia_digest', n.collection_key, n.short_title,
             n.patient_id, n.patient_id_norm,
             NULL, NULL, NULL, NULL, NULL,
             NULL, NULL, NULL, NULL,
             NULL, NULL, NULL
         FROM nbia_digest_series n
         WHERE n.collection_key IS NOT NULL AND n.patient_id_norm IS NOT NULL;

        -- controlled-access (public metadata only)
        INSERT INTO patient_source_rows
        SELECT 'controlled', c.collection_key, c.short_title,
               c.patient_id, c.patient_id_norm,
               c.age_years, c.sex, c.race, c.ethnicity, c.species,
               c.diagnosis, NULL, c.modalities, c.body_parts,
               NULL, NULL, c.route_system
        FROM controlled_patients c
        WHERE c.collection_key IS NOT NULL AND c.patient_id_norm IS NOT NULL;

        -- manifest: subjects mined from analysis-result public manifests. Carries
        -- only the ID (a membership link); demographics come from the patient's
        -- other memberships when the same PatientID is present elsewhere.
        INSERT INTO patient_source_rows
        SELECT 'manifest', m.collection_key, m.short_title,
               m.patient_id, m.patient_id_norm,
               NULL, NULL, NULL, NULL, NULL,
               NULL, NULL, NULL, NULL,
               NULL, NULL, NULL
        FROM manifest_patients m
        WHERE m.collection_key IS NOT NULL AND m.patient_id_norm IS NOT NULL;
    """)

    # Collapse to one row per (collection_key, patient_id_norm). Non-IDC source
    # flags survive the collapse; `in_idc` is computed from verified IDC
    # membership keys so non-IDC rows can still be marked as present in IDC.
    # Demographics use a documented precedence (IDC first for DICOM-authoritative
    # age/sex; controlled/CDA add clinical fields IDC lacks). CDA is joined only
    # via the IDC PatientID bridge.
    db.executescript("""
        DROP TABLE IF EXISTS patients;
        CREATE TABLE patients AS
        WITH agg AS (
            SELECT
                r.collection_key,
                r.patient_id_norm,
                MAX(CASE WHEN r.source='pathdb'     THEN 1 ELSE 0 END) AS in_pathdb,
                MAX(CASE WHEN r.source='nifti'      THEN 1 ELSE 0 END) AS in_nifti,
                MAX(CASE WHEN r.source='nbia_digest' THEN 1 ELSE 0 END) AS in_nbia_digest,
                MAX(CASE WHEN r.source='controlled' THEN 1 ELSE 0 END) AS in_controlled,
                MAX(CASE WHEN r.source='manifest'   THEN 1 ELSE 0 END) AS in_manifest,
                -- prefer the IDC-published PatientID for display, else any
                MAX(CASE WHEN r.source='idc' THEN r.patient_id END)   AS idc_patient_id,
                COALESCE(MAX(CASE WHEN r.source='idc' THEN r.patient_id END),
                         MAX(r.patient_id))                           AS patient_id,
                -- age/sex: IDC (DICOM) first, then controlled
                COALESCE(MAX(CASE WHEN r.source='idc' THEN r.age_years END),
                         MAX(CASE WHEN r.source='controlled' THEN r.age_years END)) AS age_years,
                COALESCE(MAX(CASE WHEN r.source='idc' THEN r.sex END),
                         MAX(CASE WHEN r.source='controlled' THEN r.sex END))       AS src_sex,
                MAX(r.race)          AS src_race,
                MAX(r.ethnicity)     AS src_ethnicity,
                MAX(r.species)       AS src_species,
                MAX(CASE WHEN r.source='controlled' THEN r.diagnosis END) AS controlled_diagnosis,
                MAX(r.cancer_type)   AS cancer_type,
                MAX(r.route_system)  AS route_system,
                group_concat(NULLIF(r.modalities,''), '|') AS modalities_raw,
                group_concat(NULLIF(r.body_parts,''), '|')  AS body_parts_raw,
                MAX(r.source_doi)    AS source_doi,
                MAX(r.license)       AS license,
                group_concat(DISTINCT r.source) AS patient_sources
            FROM patient_source_rows r
            GROUP BY r.collection_key, r.patient_id_norm
        )
        SELECT
            COALESCE(s.short_title, a.collection_key)      AS collection,
            a.patient_id,
            a.idc_patient_id,
            l.cda_subject_id                               AS cda_subject_id,
            CASE WHEN s.short_title IS NOT NULL THEN 1 ELSE 0 END AS in_tcia,
            CASE WHEN iv.patient_id_norm IS NOT NULL THEN 1 ELSE 0 END AS in_idc,
            a.in_pathdb, a.in_nifti, a.in_nbia_digest, a.in_controlled, a.in_manifest,
            CASE WHEN cda.subject_id IS NOT NULL THEN 1 ELSE 0 END AS in_cda,
            a.age_years,
            COALESCE(a.src_sex, cda.observation_sex)       AS sex,
            COALESCE(a.src_race, cda.race)                 AS race,
            COALESCE(a.src_ethnicity, cda.ethnicity)       AS ethnicity,
            COALESCE(a.src_species, cda.species)           AS species,
            cda.year_of_birth, cda.year_of_death, cda.cause_of_death,
            cda.observation_vital_status                   AS vital_status,
            COALESCE(a.controlled_diagnosis, cda.observation_diagnosis, a.cancer_type) AS diagnosis,
            cda.observation_morphology                     AS morphology,
            cda.observation_grade                          AS grade,
            cda.observation_stage                          AS stage,
            cda.observation_anatomic_site                  AS anatomic_site,
            a.cancer_type,
            a.route_system,
            a.patient_sources,
            cda.data_sources                               AS cda_data_sources,
            a.modalities_raw                               AS modalities,
            a.body_parts_raw                               AS body_parts,
            a.source_doi, a.license,
            s.access_level
        FROM agg a
        LEFT JOIN snapshot_datasets s ON s.collection_key = a.collection_key
                LEFT JOIN idc_verified_keys iv
                    ON iv.collection_key = a.collection_key
                 AND iv.patient_id_norm = a.patient_id_norm
        LEFT JOIN cda_idc_link l  ON l.idc_patient_id = a.idc_patient_id
        LEFT JOIN cda_subjects cda ON cda.subject_id = l.cda_subject_id;
    """)

    # Dedup the group_concat'd modalities/body_parts into clean pipe lists.
    _dedup_pipe(db, "modalities")
    _dedup_pipe(db, "body_parts")

    # Multi-collection membership: how many collections a patient spans (each
    # membership is its own row). Family-aware so bare-integer IDs don't collide.
    _family_aware_pcc(db)

    db.executescript("""
        CREATE INDEX IF NOT EXISTS idx_patients_collection ON patients(collection);
        CREATE INDEX IF NOT EXISTS idx_patients_sex        ON patients(sex);
        CREATE INDEX IF NOT EXISTS idx_patients_age        ON patients(age_years);
        CREATE INDEX IF NOT EXISTS idx_patients_tcia       ON patients(in_tcia);
        CREATE INDEX IF NOT EXISTS idx_patients_idc        ON patients(in_idc);
        CREATE INDEX IF NOT EXISTS idx_patients_pathdb     ON patients(in_pathdb);
        CREATE INDEX IF NOT EXISTS idx_patients_nifti      ON patients(in_nifti);
        CREATE INDEX IF NOT EXISTS idx_patients_nbia_digest ON patients(in_nbia_digest);
        CREATE INDEX IF NOT EXISTS idx_patients_controlled ON patients(in_controlled);
        CREATE INDEX IF NOT EXISTS idx_patients_manifest   ON patients(in_manifest);
        CREATE INDEX IF NOT EXISTS idx_patients_patient    ON patients(patient_id);
    """)
    idc_keys = db.execute("SELECT COUNT(*) FROM idc_verified_keys").fetchone()[0]
    n = db.execute("SELECT COUNT(*) FROM patients").fetchone()[0]
    distinct = db.execute("SELECT COUNT(DISTINCT patient_id) FROM patients").fetchone()[0]
    verified_non_source = db.execute(
        """
        SELECT COUNT(*)
        FROM patients
        WHERE in_idc = 1
          AND (patient_sources IS NULL OR patient_sources NOT LIKE '%idc%')
        """
    ).fetchone()[0]
    print(f"[unified] verified IDC key pairs:             {idc_keys:,}", flush=True)
    print(f"[unified] patient-collection memberships (rows): {n:,}", flush=True)
    print(f"[unified] distinct patients (by PatientID):      {distinct:,}", flush=True)
    print(f"[unified] verified IDC rows from non-IDC source: {verified_non_source:,}", flush=True)
    for src in (
        "in_idc",
        "in_pathdb",
        "in_nifti",
        "in_nbia_digest",
        "in_controlled",
        "in_manifest",
        "in_cda",
        "in_tcia",
    ):
        c = db.execute(f"SELECT COUNT(*) FROM patients WHERE {src}=1").fetchone()[0]
        print(f"[unified]   {src}: {c:,}", flush=True)


_INT_ID = re.compile(r"^\d+$")


def _related_collections(a: str | None, b: str | None) -> bool:
    """Two collection keys are the same family if one is a prefix of the other
    (a base and its derivative, e.g. `ispy1` ⊂ `ispy1tumorsegradiomics`). A short
    floor avoids trivial prefixes linking unrelated collections."""
    if a == b:
        return True
    if not a or not b:
        return False
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    return len(short) >= 4 and long.startswith(short)


def _family_aware_pcc(db: sqlite3.Connection) -> None:
    """Populate patient_collection_count = how many collections a patient spans.

    Globally-unique IDs (e.g. TCGA barcodes) cross-link across all collections.
    But a bare-integer ID is a row/case number many collections reuse, so it only
    cross-links *related* collections (same family) — otherwise `10` in a dozen
    unrelated pathology collections would read as one 12-collection patient.
    """
    from collections import defaultdict

    cols = {r[1] for r in db.execute("PRAGMA table_info(patients)")}
    if "patient_collection_count" not in cols:
        db.execute("ALTER TABLE patients ADD COLUMN patient_collection_count INTEGER")

    by_pid: dict[object, set] = defaultdict(set)
    row_meta: list[tuple] = []
    for rowid, pid, coll in db.execute("SELECT rowid, patient_id, collection FROM patients"):
        ck = _key_collection(coll)
        row_meta.append((rowid, pid, ck))
        if pid is not None:
            by_pid[pid].add(ck)

    updates = []
    for rowid, pid, ck in row_meta:
        keys = by_pid.get(pid) or {ck}
        if pid is not None and _INT_ID.match(str(pid)):
            cc = sum(1 for k in keys if _related_collections(k, ck)) or 1
        else:
            cc = len(keys)
        updates.append((cc, rowid))
    db.executemany("UPDATE patients SET patient_collection_count = ? WHERE rowid = ?", updates)


def _dedup_pipe(db: sqlite3.Connection, column: str) -> None:
    """Collapse a pipe-delimited column to sorted unique tokens, in place."""
    rows = db.execute(
        f"SELECT rowid, {column} FROM patients WHERE {column} IS NOT NULL AND {column} != ''"
    ).fetchall()
    updates = []
    for rowid, val in rows:
        toks = sorted({t.strip() for t in str(val).split("|") if t.strip()})
        updates.append(("|".join(toks) or None, rowid))
    db.executemany(f"UPDATE patients SET {column} = ? WHERE rowid = ?", updates)


# ---------- entry ----------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--snapshot", action="store_true")
    ap.add_argument("--idc", action="store_true")
    ap.add_argument("--nbia-digests", action="store_true",
                    help="Harvest PatientID/SeriesInstanceUID rows from NBIA digest files")
    ap.add_argument("--pathdb", action="store_true")
    ap.add_argument("--nifti", action="store_true")
    ap.add_argument("--controlled", action="store_true")
    ap.add_argument("--manifests", action="store_true",
                    help="Mine subject IDs from analysis-result public CSV/XLS(X) manifests")
    ap.add_argument("--manifest-collections", action="store_true",
                    help="Also try patientless primary collections when mining manifests")
    ap.add_argument("--cda", action="store_true")
    ap.add_argument("--unified", action="store_true")
    ap.add_argument(
        "--cda-sources", default="IDC",
        help=(
            "Comma-separated CDA data_source list (default: IDC). Subjects carry "
            "their full harmonized observations, so the IDC slice already yields "
            "GDC/PDC-derived diagnosis; only IDC-sourced subjects bridge to imaging."
        ),
    )
    ap.add_argument("--cda-limit", type=int, default=None, help="Cap rows for quick smoke tests")
    args = ap.parse_args(argv)

    do_snap = args.all or args.snapshot
    do_idc = args.all or args.idc
    do_nbia_digests = args.all or args.nbia_digests
    do_pathdb = args.all or args.pathdb
    do_nifti = args.all or args.nifti
    do_controlled = args.all or args.controlled
    do_manifests = args.all or args.manifests
    do_cda = args.all or args.cda
    do_uni = args.all or args.unified

    if not any([do_snap, do_idc, do_nbia_digests, do_pathdb, do_nifti, do_controlled, do_manifests, do_cda, do_uni]):
        ap.error(
            "nothing to do (use --all or --snapshot/--idc/--nbia-digests/--pathdb/"
            "--nifti/--controlled/--manifests/--cda/--unified)"
        )

    db = _connect(PROTO_DB)
    try:
        if do_snap:
            harvest_snapshot(db)
        if do_idc:
            harvest_idc(db)
        if do_nbia_digests:
            harvest_nbia_digests(db)
        if do_pathdb:
            harvest_pathdb(db)
        if do_nifti:
            harvest_nifti(db)
        if do_controlled:
            harvest_controlled(db)
        if do_manifests:
            harvest_manifests(db, include_collections=args.manifest_collections)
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
