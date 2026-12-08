"""Patient-centric search over a harvested copy of the TCIA metadata v2 bundle.

Install/refresh the source bundle (from a sibling tcia-query-skill checkout —
see config.py's TCIA_QUERY_SKILL_DIR), then (re)build the harvest:
    python3 scripts/tcia_v2_bundle.py install --profile research_detail
    cd patient-search && python3 harvest.py

Run:
    cd patient-search
    flask --app app run --debug --port 5050
"""
from __future__ import annotations

import csv
import io
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, g, jsonify, render_template, request

# Ensure local imports (for config.py) resolve even when launched outside this directory.
APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from config import PATIENT_SEARCH_DB, REFRESH_STATUS_PATH, clean_program_name

app = Flask(__name__)


# ---------- field registry ----------
# Drives the UI dropdowns and the SQL translation. Columns are the harvested
# `patient_search` table (see harvest.py), not raw bundle tables.

TEXT_OPS = ["contains", "equals", "not_equals", "starts_with", "is_null", "is_not_null"]
ENUM_OPS = ["equals", "not_equals", "in", "not_in", "is_null", "is_not_null"]
NUM_OPS = ["=", "!=", "<", "<=", ">", ">=", "between", "is_null", "is_not_null"]
BOOL_OPS = ["equals"]

FIELDS = {
    "diagnosis":          {"label": "Diagnosis",               "type": "text", "ops": TEXT_OPS, "column": "diagnosis"},
    "stage":              {"label": "Stage",                   "type": "text", "ops": TEXT_OPS, "column": "stage"},
    "grade":              {"label": "Grade",                    "type": "enum", "ops": ENUM_OPS, "column": "grade"},
    "primary_site":       {"label": "Primary site",             "type": "text", "ops": TEXT_OPS, "column": "primary_site"},
    "sex":                {"label": "Sex",                       "type": "enum", "ops": ENUM_OPS, "column": "sex"},
    "race":               {"label": "Race",                      "type": "enum", "ops": ENUM_OPS, "column": "race"},
    "ethnicity":          {"label": "Ethnicity",                 "type": "enum", "ops": ENUM_OPS, "column": "ethnicity"},
    "species":            {"label": "Species",                   "type": "enum", "ops": ENUM_OPS, "column": "species"},
    "subject_category":   {"label": "Subject category",         "type": "enum", "ops": ENUM_OPS, "column": "subject_category"},
    "vital_status":       {"label": "Vital status",              "type": "enum", "ops": ENUM_OPS, "column": "vital_status"},
    "screening_result":   {"label": "Screening result",         "type": "text", "ops": TEXT_OPS, "column": "screening_result"},
    "age_years":          {"label": "Age (years)",                "type": "number", "ops": NUM_OPS, "column": "age_years"},
    "collection":         {"label": "Collection",                 "type": "enum", "ops": ENUM_OPS, "column": "collection"},
    "program":            {"label": "Program",                    "type": "enum", "ops": ENUM_OPS, "column": "program"},
    "group_collection_count": {"label": "# collections for this person", "type": "number", "ops": NUM_OPS, "column": "group_collection_count"},
    "modalities":         {"label": "Modality",                   "type": "text", "ops": TEXT_OPS, "column": "modalities"},
    "data_categories":    {"label": "Data category",             "type": "text", "ops": TEXT_OPS, "column": "data_categories"},
    "source_namespaces":  {"label": "Source(s)",                  "type": "text", "ops": TEXT_OPS, "column": "source_namespaces"},
    "has_imaging":        {"label": "Has published imaging",     "type": "bool", "ops": BOOL_OPS, "column": "has_imaging"},
    "has_open_data":      {"label": "Has open data",              "type": "bool", "ops": BOOL_OPS, "column": "has_open_data"},
    "has_public_dicom":   {"label": "Has public DICOM (IDC)",    "type": "bool", "ops": BOOL_OPS, "column": "has_public_dicom"},
    "has_public_non_dicom": {"label": "Has public non-DICOM",    "type": "bool", "ops": BOOL_OPS, "column": "has_public_non_dicom"},
    "has_controlled_data": {"label": "Has controlled-access data", "type": "bool", "ops": BOOL_OPS, "column": "has_controlled_data"},
    "has_clinical":       {"label": "Has clinical data",         "type": "bool", "ops": BOOL_OPS, "column": "has_clinical"},
    "primary_diagnosis_is_inferred": {"label": "Diagnosis is dataset-scope inference", "type": "bool", "ops": BOOL_OPS, "column": "primary_diagnosis_is_inferred"},
    "primary_site_is_inferred": {"label": "Site is dataset-scope inference", "type": "bool", "ops": BOOL_OPS, "column": "primary_site_is_inferred"},
}

# The clinical bundle carries age at up to four different clinical events per
# subject. Which one best represents "age" depends on the research question,
# so advanced options let the user rank them and exclude ones they don't
# trust — excluding every source available for a given patient leaves their
# age_years/age_source NULL rather than falling back to an unwanted source.
AGE_SOURCES = [
    {"key": "age_at_diagnosis", "label": "Age at diagnosis"},
    {"key": "age_at_treatment_years", "label": "Age at treatment"},
    {"key": "age_at_enrollment_years", "label": "Age at enrollment"},
    {"key": "age_at_imaging_years", "label": "Age at imaging"},
]
AGE_SOURCE_KEYS = {s["key"] for s in AGE_SOURCES}
DEFAULT_AGE_SOURCE_ORDER = [s["key"] for s in AGE_SOURCES]

DEFAULT_COLUMNS = [
    "patient_id", "collection", "program", "group_collection_count", "has_imaging", "sex",
    "age_years", "age_source", "race", "ethnicity", "species", "diagnosis",
    "primary_site", "stage", "grade", "vital_status", "modalities",
    "source_namespaces", "has_public_dicom", "has_public_non_dicom",
    "has_controlled_data", "has_clinical",
]


# ---------- db ----------
#
# patient_search / datasets are pre-built by harvest.py from the installed
# TCIA metadata v2 bundle (participant inventory + clinical + snapshot),
# joined once with indices, instead of being re-joined from the multi-GB
# bundle files on every request.


class BundleNotInstalledError(RuntimeError):
    pass


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        if not PATIENT_SEARCH_DB.exists():
            raise BundleNotInstalledError(
                "Harvested patient_search database is missing. From the patient-search "
                "directory, run:\n"
                "  python3 harvest.py\n"
                "(install/refresh the source bundle first from your tcia-query-skill "
                "checkout if needed: `python3 scripts/tcia_v2_bundle.py install "
                "--profile research_detail`)"
            )
        db = sqlite3.connect(f"file:{PATIENT_SEARCH_DB}?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        g.db = db
    return g.db


@app.teardown_appcontext
def _close(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


@app.errorhandler(BundleNotInstalledError)
def _handle_bundle_missing(err: BundleNotInstalledError):
    return jsonify({"error": str(err)}), 503


# ---------- query AST -> SQL ----------

class QueryError(ValueError):
    pass


def _age_sql_exprs(order: list[str]) -> tuple[str, str]:
    """Build the age_years/age_source SQL expressions for a priority order.

    `order` is filtered to AGE_SOURCE_KEYS below, so it's safe to splice
    directly into SQL text — it only ever contains our own column names.
    """
    seen: set[str] = set()
    cols = [k for k in order if k in AGE_SOURCE_KEYS and not (k in seen or seen.add(k))]
    if not cols:
        return "NULL", "NULL"
    age_years_expr = f"COALESCE({', '.join(cols)})"
    case_lines = " ".join(f"WHEN {k} IS NOT NULL THEN '{k}'" for k in cols)
    age_source_expr = f"(CASE {case_lines} END)"
    return age_years_expr, age_source_expr


def _rule_to_sql(rule: dict, params: list, column_overrides: dict[str, str] | None = None) -> str:
    if "rules" in rule:
        op = rule.get("op", "and").lower()
        if op not in ("and", "or"):
            raise QueryError(f"bad group op: {op}")
        if not rule["rules"]:
            return "1=1"
        joined = f" {op.upper()} ".join(
            _rule_to_sql(r, params, column_overrides) for r in rule["rules"]
        )
        return f"({joined})"

    field_key = rule.get("field")
    op = rule.get("op")
    val = rule.get("value")
    if field_key not in FIELDS:
        raise QueryError(f"unknown field: {field_key}")
    spec = FIELDS[field_key]
    if op not in spec["ops"]:
        raise QueryError(f"op {op} not valid for field {field_key}")
    col = (column_overrides or {}).get(field_key, spec["column"])
    ftype = spec["type"]

    if op == "is_null":
        return f"({col} IS NULL OR {col} = '')"
    if op == "is_not_null":
        return f"({col} IS NOT NULL AND {col} != '')"

    if ftype == "text":
        if op == "contains":
            params.append(f"%{val}%")
            return f"LOWER({col}) LIKE LOWER(?)"
        if op == "starts_with":
            params.append(f"{val}%")
            return f"LOWER({col}) LIKE LOWER(?)"
        if op == "equals":
            params.append(val)
            return f"LOWER({col}) = LOWER(?)"
        if op == "not_equals":
            params.append(val)
            return f"(LOWER({col}) != LOWER(?) OR {col} IS NULL)"
        raise QueryError(f"bad text op: {op}")

    if ftype == "enum":
        if op in ("equals", "not_equals"):
            params.append(val)
            cmp = "=" if op == "equals" else "!="
            return f"{col} {cmp} ?"
        if op in ("in", "not_in"):
            if not isinstance(val, list) or not val:
                raise QueryError(f"{op} needs a non-empty list")
            placeholders = ",".join(["?"] * len(val))
            params.extend(val)
            kw = "IN" if op == "in" else "NOT IN"
            return f"{col} {kw} ({placeholders})"
        raise QueryError(f"bad enum op: {op}")

    if ftype == "number":
        if op == "between":
            if not isinstance(val, list) or len(val) != 2:
                raise QueryError("between needs [min, max]")
            params.extend([val[0], val[1]])
            return f"{col} BETWEEN ? AND ?"
        if op in ("=", "!=", "<", "<=", ">", ">="):
            params.append(val)
            return f"{col} {op} ?"
        raise QueryError(f"bad number op: {op}")

    if ftype == "bool":
        params.append(1 if val else 0)
        return f"{col} = ?"

    raise QueryError(f"unhandled type: {ftype}")


def _where_clause(
    query: dict,
    include_clinical_only: bool,
    age_source_order: list[str] | None = None,
) -> tuple[str, list, dict[str, str]]:
    """Build the WHERE clause (plus its params and age-column overrides) shared
    by /api/search, /api/count, and the bulk-selection path for /api/manifest —
    every "find the matching patient_search rows" entry point funnels through
    this so they can't drift out of sync with each other."""
    age_years_expr, age_source_expr = _age_sql_exprs(
        age_source_order if age_source_order is not None else DEFAULT_AGE_SOURCE_ORDER
    )
    column_overrides = {"age_years": age_years_expr, "age_source": age_source_expr}
    params: list = []
    where = _rule_to_sql(query, params, column_overrides) if query and query.get("rules") else "1=1"
    if not include_clinical_only:
        where = f"(has_imaging = 1) AND ({where})"
    return where, params, column_overrides


def build_sql(
    query: dict,
    limit: int,
    offset: int,
    include_clinical_only: bool,
    age_source_order: list[str] | None = None,
) -> tuple[str, str, str, list]:
    where, params, column_overrides = _where_clause(query, include_clinical_only, age_source_order)
    age_years_expr = column_overrides["age_years"]
    age_source_expr = column_overrides["age_source"]
    # participant_key rides along for the frontend's selection/grouping key but is
    # not one of the rendered table columns (see DEFAULT_COLUMNS / res.columns).
    # age_years/age_source are computed per request from the user's advanced-options
    # priority order rather than being plain columns on patient_search.
    select_cols = [
        f"{age_years_expr} AS age_years" if name == "age_years"
        else f"{age_source_expr} AS age_source" if name == "age_source"
        else name
        for name in DEFAULT_COLUMNS
    ]
    cols = ", ".join(select_cols + ["participant_key"])
    select_sql = f"SELECT {cols} FROM patient_search WHERE {where} ORDER BY collection, patient_id LIMIT ? OFFSET ?"
    # `patient_search` is one row per (patient, collection) membership, so
    # COUNT(*) counts membership rows, not distinct people — a patient in
    # several matching collections is counted once per collection. Report
    # both so the UI never implies "matches" and "patients" are the same.
    count_sql = f"SELECT COUNT(*) AS n FROM patient_search WHERE {where}"
    distinct_sql = f"SELECT COUNT(DISTINCT patient_id) AS n FROM patient_search WHERE {where}"
    return select_sql, count_sql, distinct_sql, params + [limit, offset]


# ---------- routes ----------

@app.route("/")
def index():
    return render_template("index.html")


@app.get("/api/fields")
def api_fields():
    return jsonify({
        "fields": [{"key": k, **{kk: vv for kk, vv in v.items() if kk != "column"}} for k, v in FIELDS.items()],
        "default_columns": DEFAULT_COLUMNS,
    })


@app.get("/api/age_sources")
def api_age_sources():
    return jsonify({"sources": AGE_SOURCES})


@app.get("/api/values")
def api_values():
    field = request.args.get("field", "")
    if field not in FIELDS:
        return jsonify({"error": "unknown field"}), 400
    spec = FIELDS[field]
    if spec["type"] not in ("enum", "text"):
        return jsonify({"values": []})
    col = spec["column"]
    sql = f"""
        SELECT {col} AS v, COUNT(*) AS n
        FROM patient_search
        WHERE {col} IS NOT NULL AND {col} != ''
        GROUP BY {col}
        ORDER BY n DESC, v
        LIMIT 2000
    """
    rows = get_db().execute(sql).fetchall()

    if spec["type"] == "text":
        # Text columns may store multiple "|"-delimited values per patient
        # (e.g. modalities: "CT|SEG|SR"). Split them so suggestions are
        # individual terms rather than whole combinations.
        counts: dict[str, int] = {}
        for r in rows:
            for token in str(r["v"]).split("|"):
                token = token.strip()
                if token:
                    counts[token] = counts.get(token, 0) + r["n"]
        values = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:500]
        return jsonify({"values": [{"value": v, "count": n} for v, n in values]})

    return jsonify({"values": [{"value": r["v"], "count": r["n"]} for r in rows][:500]})


@app.post("/api/count")
def api_count():
    """Cheap match count for the live preview in the query builder — same WHERE
    clause as /api/search but no row fetch, so it's fast enough to call on
    every rule edit."""
    payload = request.get_json(silent=True) or {}
    query = payload.get("query", {"op": "and", "rules": []})
    include_clinical_only = bool(payload.get("include_non_tcia", False))
    raw_age_sources = payload.get("age_sources")
    age_source_order = (
        None
        if raw_age_sources is None
        else [
            item.get("key") for item in raw_age_sources
            if item.get("included") and item.get("key") in AGE_SOURCE_KEYS
        ]
    )
    try:
        where, params, _ = _where_clause(query, include_clinical_only, age_source_order)
    except QueryError as e:
        return jsonify({"error": str(e)}), 400
    # Same total/distinct_patients split as /api/search: total counts
    # (patient, collection) membership rows, distinct_patients the people.
    db = get_db()
    total = db.execute(f"SELECT COUNT(*) AS n FROM patient_search WHERE {where}", params).fetchone()["n"]
    distinct_patients = db.execute(
        f"SELECT COUNT(DISTINCT patient_id) AS n FROM patient_search WHERE {where}", params
    ).fetchone()["n"]
    return jsonify({"total": total, "distinct_patients": distinct_patients})


@app.post("/api/search")
def api_search():
    payload = request.get_json(silent=True) or {}
    query = payload.get("query", {"op": "and", "rules": []})
    limit = max(1, min(int(payload.get("limit", 25)), 200))
    offset = max(0, int(payload.get("offset", 0)))
    include_clinical_only = bool(payload.get("include_non_tcia", False))
    # None (key omitted) means "use the default priority order"; an explicit
    # list — even one that filters down to empty because every source was
    # unchecked — must be honored as-is, not silently replaced by the default.
    raw_age_sources = payload.get("age_sources")
    age_source_order = (
        None
        if raw_age_sources is None
        else [
            item.get("key") for item in raw_age_sources
            if item.get("included") and item.get("key") in AGE_SOURCE_KEYS
        ]
    )
    try:
        select_sql, count_sql, distinct_sql, params = build_sql(
            query, limit, offset, include_clinical_only, age_source_order
        )
    except QueryError as e:
        return jsonify({"error": str(e)}), 400

    db = get_db()
    select_params = params
    count_params = params[:-2]
    rows = db.execute(select_sql, select_params).fetchall()
    total = db.execute(count_sql, count_params).fetchone()["n"]
    distinct_patients = db.execute(distinct_sql, count_params).fetchone()["n"]
    return jsonify({
        "total": total,
        "distinct_patients": distinct_patients,
        "limit": limit,
        "offset": offset,
        "rows": [dict(r) for r in rows],
        "columns": DEFAULT_COLUMNS,
    })


@app.get("/api/stats")
def api_stats():
    db = get_db()
    out = {}
    for q in [
        ("tcia_datasets", "SELECT COUNT(*) AS n FROM datasets"),
        ("tcia_patients", "SELECT COUNT(DISTINCT patient_id) AS n FROM patient_search WHERE has_imaging = 1"),
        ("tcia_collections", "SELECT COUNT(DISTINCT collection) AS n FROM patient_search WHERE has_imaging = 1"),
        ("distinct_patients", "SELECT COUNT(DISTINCT patient_id) AS n FROM patient_search"),
        ("memberships", "SELECT COUNT(*) AS n FROM patient_search"),
        ("multi_collection_patients", "SELECT COUNT(DISTINCT participant_group_id) AS n FROM patient_search WHERE group_collection_count > 1"),
        ("total_patients", "SELECT COUNT(*) AS n FROM patient_search"),
        ("has_public_dicom", "SELECT COUNT(*) AS n FROM patient_search WHERE has_public_dicom = 1"),
        ("has_public_non_dicom", "SELECT COUNT(*) AS n FROM patient_search WHERE has_public_non_dicom = 1"),
        ("has_controlled_data", "SELECT COUNT(*) AS n FROM patient_search WHERE has_controlled_data = 1"),
        ("has_clinical", "SELECT COUNT(*) AS n FROM patient_search WHERE has_clinical = 1"),
        ("with_diagnosis", "SELECT COUNT(*) AS n FROM patient_search WHERE diagnosis IS NOT NULL AND diagnosis != ''"),
        ("clinical_only_patients", "SELECT COUNT(*) AS n FROM patient_search WHERE has_imaging = 0"),
    ]:
        try:
            out[q[0]] = db.execute(q[1]).fetchone()["n"]
        except sqlite3.OperationalError:
            out[q[0]] = None
    return jsonify(out)


@app.get("/api/refresh_status")
def api_refresh_status():
    """When the live data was built, plus the scheduler's last/next run."""
    try:
        status = json.loads(REFRESH_STATUS_PATH.read_text())
    except (FileNotFoundError, ValueError):
        status = {}
    data_built_at = None
    if PATIENT_SEARCH_DB.exists():
        try:
            row = get_db().execute(
                "SELECT value FROM harvest_meta WHERE key = 'built_at_utc'"
            ).fetchone()
            data_built_at = row["value"] if row else None
        except sqlite3.OperationalError:
            pass
    return jsonify({"data_built_at_utc": data_built_at, **status})



# ---------- per-patient dataset detail (drives the expandable row) ----------

@app.post("/api/patient_datasets")
def api_patient_datasets():
    """Collections a patient belongs to, each enriched with dataset metadata and
    a `matches_search` flag = whether that (patient, collection) row satisfies the
    active query. Drives the green/grey coding and the "select matching" cascade.

    Membership across collections is the bundle's curated, evidence-backed
    `participant_group_id` (see references/participant-identity-methods.md) rather
    than a bare-identifier heuristic: two different collections' same-looking raw
    IDs are only treated as one person when the release has reviewed evidence for it.
    """
    payload = request.get_json(silent=True) or {}
    participant_key = payload.get("participant_key", "")
    pid = payload.get("patient_id", "")
    coll = payload.get("collection", "")
    query = payload.get("query") or {}
    include_clinical_only = bool(payload.get("include_non_tcia", False))
    raw_age_sources = payload.get("age_sources")
    age_source_order = (
        None
        if raw_age_sources is None
        else [
            item.get("key") for item in raw_age_sources
            if item.get("included") and item.get("key") in AGE_SOURCE_KEYS
        ]
    )
    age_years_expr, age_source_expr = _age_sql_exprs(
        age_source_order if age_source_order is not None else DEFAULT_AGE_SOURCE_ORDER
    )
    column_overrides = {"age_years": age_years_expr, "age_source": age_source_expr}
    if not participant_key and not pid:
        return jsonify({"error": "participant_key or patient_id required"}), 400
    db = get_db()

    if participant_key:
        group_row = db.execute(
            "SELECT participant_group_id FROM patient_search WHERE participant_key = ?",
            (participant_key,),
        ).fetchone()
        group_id = group_row["participant_group_id"] if group_row else None
        if group_id:
            member_rows = db.execute(
                f"""
                SELECT participant_key, collection, patient_id, has_public_dicom, has_public_non_dicom,
                       has_controlled_data, has_clinical, sex, {age_years_expr} AS age_years, diagnosis,
                       stage, grade, vital_status, modalities, source_namespaces
                FROM patient_search WHERE participant_group_id = ?
                """,
                (group_id,),
            ).fetchall()
        else:
            member_rows = db.execute(
                f"""
                SELECT participant_key, collection, patient_id, has_public_dicom, has_public_non_dicom,
                       has_controlled_data, has_clinical, sex, {age_years_expr} AS age_years, diagnosis,
                       stage, grade, vital_status, modalities, source_namespaces
                FROM patient_search WHERE participant_key = ?
                """,
                (participant_key,),
            ).fetchall()
    else:
        # Clinical-only rows have no participant_key/group; fall back to the exact
        # (collection, patient_id) row rather than grouping by bare identifier.
        member_rows = db.execute(
            f"""
            SELECT participant_key, collection, patient_id, has_public_dicom, has_public_non_dicom,
                   has_controlled_data, has_clinical, sex, {age_years_expr} AS age_years, diagnosis,
                   stage, grade, vital_status, modalities, source_namespaces
            FROM patient_search WHERE patient_id = ? AND collection = ? AND participant_key IS NULL
            """,
            (pid, coll),
        ).fetchall()

    # Which of this patient's collections match the active search? Reuse the
    # exact WHERE the search builds, scoped to this set of rows. Clinical-only
    # rows (no participant_key) are matched by their exact (collection,
    # patient_id) pair instead, since they aren't part of any curated group.
    active_query = bool(query.get("rules"))
    matching: set = set()
    try:
        params: list = []
        where = _rule_to_sql(query, params, column_overrides) if active_query else "1=1"
        if not include_clinical_only:
            where = f"(has_imaging = 1) AND ({where})"
        member_keys = [r["participant_key"] for r in member_rows if r["participant_key"]]
        clinical_only_pairs = [
            (r["collection"], r["patient_id"]) for r in member_rows if not r["participant_key"]
        ]
        identity_clauses = []
        identity_params: list = []
        if member_keys:
            identity_clauses.append(f"participant_key IN ({','.join(['?'] * len(member_keys))})")
            identity_params.extend(member_keys)
        if clinical_only_pairs:
            pair_clause = " OR ".join(
                ["(participant_key IS NULL AND collection = ? AND patient_id = ?)"] * len(clinical_only_pairs)
            )
            identity_clauses.append(f"({pair_clause})")
            for coll_val, pid_val in clinical_only_pairs:
                identity_params.extend([coll_val, pid_val])
        if identity_clauses:
            matching = {
                row["collection"]
                for row in db.execute(
                    f"SELECT DISTINCT collection FROM patient_search "
                    f"WHERE ({' OR '.join(identity_clauses)}) AND ({where})",
                    identity_params + params,
                ).fetchall()
            }
    except QueryError:
        matching = set()

    datasets = []
    for r in member_rows:
        rec = dict(r)
        meta = db.execute(
            """
            SELECT title, doi, link, cancer_types, cancer_locations, program, species, subjects, source
            FROM datasets WHERE short_title = ? LIMIT 1
            """,
            (r["collection"],),
        ).fetchone()
        if meta:
            rec.update(dict(meta))
            rec["program"] = clean_program_name(rec.get("program"))
        rec["is_current"] = (r["collection"] == coll and r["patient_id"] == pid)
        rec["matches_search"] = r["collection"] in matching
        datasets.append(rec)

    datasets.sort(key=lambda d: (not d["is_current"], d["collection"] or ""))
    return jsonify({"patient_id": pid, "datasets": datasets, "active_query": active_query})


# ---------- manifest generation ----------

def _bulk_selection_pairs(db: sqlite3.Connection, payload: dict) -> tuple[list[tuple[str, str]] | None, int]:
    """Resolve a {query, include_non_tcia, scope, age_sources, overrides} bulk
    payload to every matching (patient_id, collection) pair — i.e. "select all
    N matches" rather than an explicit per-patient selection. `scope`:
      - "matching" (default): only the (patient, collection) memberships that
        satisfy the query themselves — same rows the results table shows.
      - "all": every collection each matched patient belongs to, not just the
        ones that matched — expanded via the bundle's curated
        `participant_group_id` membership (same grouping `/api/patient_datasets`
        uses), not a bare-identifier heuristic: two different collections'
        same-looking raw IDs are only one person when the release has
        reviewed evidence for it.
    `overrides` is a list of {patient_id, collection, include} exceptions the UI
    lets the user carve out of the bulk set (uncheck a row to drop it; check a
    non-matching row back in) without enumerating the whole (potentially
    100k-pair) selection — only the exceptions travel over the wire.
    Returns (pairs, matched_patient_count), or (None, 0) if nothing matched.
    """
    query = payload.get("query") or {"op": "and", "rules": []}
    include_clinical_only = bool(payload.get("include_non_tcia", False))
    scope = payload.get("scope", "matching")
    raw_age_sources = payload.get("age_sources")
    age_source_order = (
        None
        if raw_age_sources is None
        else [
            item.get("key") for item in raw_age_sources
            if item.get("included") and item.get("key") in AGE_SOURCE_KEYS
        ]
    )
    try:
        where, params, _ = _where_clause(query, include_clinical_only, age_source_order)
    except QueryError:
        return None, 0

    matched = db.execute(
        f"SELECT DISTINCT patient_id, collection, participant_group_id FROM patient_search WHERE {where}",
        params,
    ).fetchall()
    if not matched:
        return None, 0

    matched_by_pid: dict[str, set[str]] = {}
    for r in matched:
        matched_by_pid.setdefault(r["patient_id"], set()).add(r["collection"])

    if scope != "all":
        pairs = [(pid, coll) for pid, colls in matched_by_pid.items() for coll in colls]
    else:
        group_ids = {r["participant_group_id"] for r in matched if r["participant_group_id"]}
        pairs_set = {(r["patient_id"], r["collection"]) for r in matched if not r["participant_group_id"]}
        if group_ids:
            placeholders = ",".join(["?"] * len(group_ids))
            pairs_set |= {
                (r["patient_id"], r["collection"])
                for r in db.execute(
                    f"SELECT DISTINCT patient_id, collection FROM patient_search "
                    f"WHERE participant_group_id IN ({placeholders})",
                    list(group_ids),
                ).fetchall()
            }
        pairs = list(pairs_set)

    overrides = payload.get("overrides") or []
    exclude = {
        (o.get("patient_id"), o.get("collection"))
        for o in overrides if isinstance(o, dict) and not o.get("include", True)
        and o.get("patient_id") and o.get("collection")
    }
    include_extra = [
        (o["patient_id"], o["collection"])
        for o in overrides if isinstance(o, dict) and o.get("include", True)
        and o.get("patient_id") and o.get("collection")
    ]
    if exclude:
        pairs = [p for p in pairs if p not in exclude]
    if include_extra:
        pairs.extend(include_extra)

    return pairs, len({p[0] for p in pairs})


def _build_manifest(db: sqlite3.Connection, pairs: list[tuple[str, str]], detail: bool) -> dict:
    """Resolve a list of (patient_id, collection) pairs to a CSV manifest.
    Each pair resolves, in order:
      1. Real DICOM SeriesInstanceUIDs from `series_by_collection` (public IDC
         plus controlled-access) — one row per series under the
         SeriesInstanceUID column.
      2. Failing that, real per-asset download URLs from
         `image_url_by_collection` (public non-DICOM: pathology, NIfTI, etc.)
         — one row per asset under the imageUrl column.
      3. Failing that, the dataset's own TCIA page (`datasets.link`) as a
         last resort under the imageUrl column.
    Resolution runs as set-based joins against a temp table rather than one
    query per pair, so this scales to a bulk "select all N matches" selection
    (which can be well over 100k pairs) as well as a small manual multi-select.
    `detail=True` (the manual-selection path) also returns a per-pair
    breakdown; bulk selections only get aggregate counts — a 100k-row
    per-pair array would be both slow to build and useless to a human.
    """
    norm_pairs = []
    seen_pairs = set()
    for pid, coll in pairs:
        if not pid or not coll:
            continue
        key = (str(pid).strip().upper(), coll)
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        norm_pairs.append((key[0], key[1], pid))

    if not norm_pairs:
        return {"error": "no patients selected"}

    db.execute("CREATE TEMP TABLE IF NOT EXISTS _sel_pairs "
               "(patient_id_norm TEXT, collection TEXT, patient_id TEXT)")
    db.execute("DELETE FROM _sel_pairs")
    db.executemany("INSERT INTO _sel_pairs VALUES (?,?,?)", norm_pairs)
    db.execute("CREATE INDEX IF NOT EXISTS idx_sel_pairs ON _sel_pairs(patient_id_norm, collection)")

    series_lines: list[str] = []
    seen_series: set[str] = set()
    series_count_by_pair: dict[tuple[str, str], int] = {}
    for r in db.execute("""
        SELECT sc.series_instance_uid, sp.patient_id_norm, sp.collection
        FROM series_by_collection sc
        JOIN _sel_pairs sp ON sp.patient_id_norm = sc.patient_id_norm AND sp.collection = sc.collection
    """):
        key = (r["patient_id_norm"], r["collection"])
        u = r["series_instance_uid"]
        if u:
            series_count_by_pair[key] = series_count_by_pair.get(key, 0) + 1
            if u not in seen_series:
                seen_series.add(u)
                series_lines.append(u)
    covered_pairs = set(series_count_by_pair)

    fallback_lines: list[str] = []
    seen_links: set[str] = set()
    image_count_by_pair: dict[tuple[str, str], int] = {}
    for r in db.execute("""
        SELECT iu.image_url, sp.patient_id_norm, sp.collection
        FROM image_url_by_collection iu
        JOIN _sel_pairs sp ON sp.patient_id_norm = iu.patient_id_norm AND sp.collection = iu.collection
    """):
        key = (r["patient_id_norm"], r["collection"])
        if key in covered_pairs:
            continue
        u = r["image_url"]
        if u:
            image_count_by_pair[key] = image_count_by_pair.get(key, 0) + 1
            if u not in seen_links:
                seen_links.add(u)
                fallback_lines.append(u)
    image_covered_pairs = set(image_count_by_pair)

    remaining = [(pn, coll, pid) for pn, coll, pid in norm_pairs
                 if (pn, coll) not in covered_pairs and (pn, coll) not in image_covered_pairs]
    remaining_collections = sorted({coll for _, coll, _ in remaining})
    dataset_link_by_collection: dict[str, str | None] = {}
    for coll in remaining_collections:
        row = db.execute("SELECT link FROM datasets WHERE short_title = ? LIMIT 1", (coll,)).fetchone()
        link = row["link"] if row else None
        dataset_link_by_collection[coll] = link
        if link and link not in seen_links:
            seen_links.add(link)
            fallback_lines.append(link)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    filename = f"manifest-{stamp}.csv"
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["SeriesInstanceUID", "imageUrl"])
    for u in series_lines:
        writer.writerow([u, ""])
    for link in fallback_lines:
        writer.writerow(["", link])
    manifest_text = buf.getvalue()

    result = {
        "manifest": manifest_text,
        "filename": filename,
        "series_count": len(seen_series),
        "fallback_count": len(seen_links),
    }

    if detail:
        covered, fallback, unresolved = [], [], []
        for pn, coll, pid in norm_pairs:
            key = (pn, coll)
            if key in covered_pairs:
                covered.append({"patient_id": pid, "collection": coll, "series": series_count_by_pair[key]})
            elif key in image_covered_pairs:
                fallback.append({"patient_id": pid, "collection": coll, "images": image_count_by_pair[key]})
            elif dataset_link_by_collection.get(coll):
                fallback.append({"patient_id": pid, "collection": coll})
            else:
                unresolved.append({"patient_id": pid, "collection": coll})
        result.update(covered=covered, fallback=fallback, unresolved=unresolved)
    else:
        unresolved_collections = sorted(
            c for c in remaining_collections if not dataset_link_by_collection.get(c)
        )
        unresolved_pairs = [p for p in remaining if not dataset_link_by_collection.get(p[1])]
        result.update(
            total_pairs=len(norm_pairs),
            covered_pairs=len(covered_pairs),
            image_fallback_pairs=len(image_covered_pairs),
            dataset_fallback_pairs=len(remaining) - len(unresolved_pairs),
            unresolved_pairs=len(unresolved_pairs),
            unresolved_collections=unresolved_collections[:50],
        )
    return result


@app.post("/api/manifest")
def api_manifest():
    """Build a CSV download manifest either from an explicit selection
    ({selection: [{patient_id, collection}, ...]}) or a bulk "select all N
    matches" request ({query, include_non_tcia, scope, age_sources, overrides})
    — see `_build_manifest` and `_bulk_selection_pairs` for how each pair
    resolves to real data.
    """
    payload = request.get_json(silent=True) or {}
    db = get_db()
    have_tables = {
        r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('series_by_collection', 'image_url_by_collection')"
        )
    }
    if have_tables != {"series_by_collection", "image_url_by_collection"}:
        return jsonify({
            "error": "This harvest predates manifest generation. Rebuild it with "
                     "`python3 harvest.py` from the patient-search directory."
        }), 503

    if "selection" in payload:
        selection = payload.get("selection")
        if not isinstance(selection, list) or not selection:
            return jsonify({"error": "no patients selected"}), 400
        pairs = [
            (item.get("patient_id"), item.get("collection"))
            for item in selection
            if isinstance(item, dict) and item.get("patient_id") and item.get("collection")
        ]
        result = _build_manifest(db, pairs, detail=True)
    else:
        pairs, matched_patients = _bulk_selection_pairs(db, payload)
        if pairs is None:
            return jsonify({"error": "no patients match this search"}), 400
        result = _build_manifest(db, pairs, detail=False)
        if "error" not in result:
            result["matched_patients"] = matched_patients

    if "error" in result:
        return jsonify(result), 400
    return jsonify(result)


if __name__ == "__main__":
    app.run(debug=True, port=5050)
