"""Patient-centric search for TCIA data.

Run:
    cd patient-search
    flask --app app run --debug --port 5050
"""
from __future__ import annotations

import csv
import io
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, g, jsonify, render_template, request

# Ensure local imports (for config.py) resolve even when launched outside this directory.
APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from config import PROTO_DB

app = Flask(__name__)


# ---------- field registry ----------
# Drives the UI dropdowns and the SQL translation.

TEXT_OPS = ["contains", "equals", "not_equals", "starts_with", "is_null", "is_not_null"]
ENUM_OPS = ["equals", "not_equals", "in", "not_in", "is_null", "is_not_null"]
NUM_OPS = ["=", "!=", "<", "<=", ">", ">=", "between", "is_null", "is_not_null"]
BOOL_OPS = ["equals"]

FIELDS = {
    "diagnosis":         {"label": "Diagnosis",         "type": "text", "ops": TEXT_OPS, "column": "diagnosis"},
    "cancer_type":       {"label": "Cancer type (pathology)", "type": "text", "ops": TEXT_OPS, "column": "cancer_type"},
    "morphology":        {"label": "Morphology",        "type": "text", "ops": TEXT_OPS, "column": "morphology"},
    "stage":             {"label": "Stage",             "type": "text", "ops": TEXT_OPS, "column": "stage"},
    "grade":             {"label": "Grade",             "type": "enum", "ops": ENUM_OPS, "column": "grade"},
    "anatomic_site":     {"label": "Anatomic site",     "type": "text", "ops": TEXT_OPS, "column": "anatomic_site"},
    "sex":               {"label": "Sex",               "type": "enum", "ops": ENUM_OPS, "column": "sex"},
    "race":              {"label": "Race",              "type": "enum", "ops": ENUM_OPS, "column": "race"},
    "ethnicity":         {"label": "Ethnicity",         "type": "enum", "ops": ENUM_OPS, "column": "ethnicity"},
    "species":           {"label": "Species",           "type": "enum", "ops": ENUM_OPS, "column": "species"},
    "vital_status":      {"label": "Vital status",      "type": "enum", "ops": ENUM_OPS, "column": "vital_status"},
    "age_years":         {"label": "Age (years)",       "type": "number", "ops": NUM_OPS, "column": "age_years"},
    "year_of_birth":     {"label": "Year of birth",     "type": "number", "ops": NUM_OPS, "column": "year_of_birth"},
    "collection":        {"label": "Collection",        "type": "enum", "ops": ENUM_OPS, "column": "collection"},
    "patient_collection_count": {"label": "# collections for patient", "type": "number", "ops": NUM_OPS, "column": "patient_collection_count"},
    "modalities":        {"label": "Modality",          "type": "text", "ops": TEXT_OPS, "column": "modalities"},
    "body_parts":        {"label": "Body part",         "type": "text", "ops": TEXT_OPS, "column": "body_parts"},
    "access_level":      {"label": "Access level",      "type": "enum", "ops": ENUM_OPS, "column": "access_level"},
    "route_system":      {"label": "Controlled route",  "type": "enum", "ops": ENUM_OPS, "column": "route_system"},
    "patient_sources":   {"label": "Source(s)",         "type": "text", "ops": TEXT_OPS, "column": "patient_sources"},
    "in_tcia":           {"label": "TCIA-published",    "type": "bool", "ops": BOOL_OPS, "column": "in_tcia"},
    "in_idc":            {"label": "In IDC (imaging)",  "type": "bool", "ops": BOOL_OPS, "column": "in_idc"},
    "in_pathdb":         {"label": "In PathDB (pathology)", "type": "bool", "ops": BOOL_OPS, "column": "in_pathdb"},
    "in_nifti":          {"label": "In NIfTI",          "type": "bool", "ops": BOOL_OPS, "column": "in_nifti"},
    "in_controlled":     {"label": "In controlled-access", "type": "bool", "ops": BOOL_OPS, "column": "in_controlled"},
    "in_manifest":       {"label": "In manifest (analysis-result)", "type": "bool", "ops": BOOL_OPS, "column": "in_manifest"},
    "in_cda":            {"label": "In CDA",            "type": "bool", "ops": BOOL_OPS, "column": "in_cda"},
}

DEFAULT_COLUMNS = [
    "patient_id", "collection", "patient_collection_count", "in_tcia", "sex",
    "age_years", "race", "ethnicity", "species", "diagnosis", "cancer_type",
    "stage", "modalities", "patient_sources", "in_idc", "in_pathdb", "in_nifti",
    "in_controlled", "in_manifest", "in_cda", "access_level",
]

# `age_years` stays a plain numeric column for filtering/sorting (see FIELDS),
# but for display we show the age_min-age_max range when the underlying source
# reported more than one distinct age for this patient-collection row (e.g.
# scanned at 40 and again at 45), and fall back to the single value otherwise.
COLUMN_SELECT_OVERRIDES = {
    "age_years": (
        "CASE WHEN age_min IS NOT NULL AND age_max IS NOT NULL AND age_min != age_max "
        "THEN age_min || '-' || age_max ELSE age_years END AS age_years"
    ),
}


def _column_sql(col: str) -> str:
    return COLUMN_SELECT_OVERRIDES.get(col, col)


# ---------- db ----------

def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = sqlite3.connect(f"file:{PROTO_DB}?mode=ro", uri=True)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def _close(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


# ---------- query AST -> SQL ----------

class QueryError(ValueError):
    pass


def _rule_to_sql(rule: dict, params: list) -> str:
    if "rules" in rule:
        op = rule.get("op", "and").lower()
        if op not in ("and", "or"):
            raise QueryError(f"bad group op: {op}")
        if not rule["rules"]:
            return "1=1"
        joined = f" {op.upper()} ".join(_rule_to_sql(r, params) for r in rule["rules"])
        return f"({joined})"

    field_key = rule.get("field")
    op = rule.get("op")
    val = rule.get("value")
    if field_key not in FIELDS:
        raise QueryError(f"unknown field: {field_key}")
    spec = FIELDS[field_key]
    if op not in spec["ops"]:
        raise QueryError(f"op {op} not valid for field {field_key}")
    col = spec["column"]
    ftype = spec["type"]

    if op == "is_null":
        return f"({col} IS NULL OR {col} = '')"
    if op == "is_not_null":
        return f"({col} IS NOT NULL AND {col} != '')"

    if ftype == "text":
        if op == "contains":
            # `value` is normally a list of terms (a comma-delimited search list
            # parsed client-side, e.g. ["lung", "breast", "stage IV, advanced"]);
            # a bare string is also accepted for backward compatibility with
            # older saved/NL-generated single-term queries. Matches if the
            # column contains ANY term (OR'd LIKE clauses).
            terms = val if isinstance(val, list) else [val]
            terms = [t for t in terms if t not in (None, "")]
            if not terms:
                raise QueryError("contains needs at least one term")
            clauses = []
            for t in terms:
                params.append(f"%{t}%")
                clauses.append(f"LOWER({col}) LIKE LOWER(?)")
            return "(" + " OR ".join(clauses) + ")"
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


def _build_where(query: dict, include_non_tcia: bool) -> tuple[str, list]:
    params: list = []
    where = _rule_to_sql(query, params) if query and query.get("rules") else "1=1"
    if not include_non_tcia:
        where = f"(in_tcia = 1) AND ({where})"
    return where, params


def build_sql(query: dict, limit: int, offset: int, include_non_tcia: bool) -> tuple[str, str, list]:
    where, params = _build_where(query, include_non_tcia)
    cols = ", ".join(_column_sql(c) for c in DEFAULT_COLUMNS)
    select_sql = f"SELECT {cols} FROM patients WHERE {where} ORDER BY collection, patient_id LIMIT ? OFFSET ?"
    count_sql = f"SELECT COUNT(*) AS n FROM patients WHERE {where}"
    return select_sql, count_sql, params + [limit, offset]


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
        FROM patients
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


@app.post("/api/search")
def api_search():
    payload = request.get_json(silent=True) or {}
    query = payload.get("query", {"op": "and", "rules": []})
    limit = max(1, min(int(payload.get("limit", 25)), 200))
    offset = max(0, int(payload.get("offset", 0)))
    include_non_tcia = bool(payload.get("include_non_tcia", False))
    try:
        select_sql, count_sql, params = build_sql(query, limit, offset, include_non_tcia)
    except QueryError as e:
        return jsonify({"error": str(e)}), 400

    db = get_db()
    select_params = params
    count_params = params[:-2]
    rows = db.execute(select_sql, select_params).fetchall()
    total = db.execute(count_sql, count_params).fetchone()["n"]
    return jsonify({
        "total": total,
        "limit": limit,
        "offset": offset,
        "rows": [dict(r) for r in rows],
        "columns": DEFAULT_COLUMNS,
    })


@app.post("/api/count")
def api_count():
    """Cheap match count for the live preview in the query builder — same WHERE
    clause as /api/search but no row fetch, so it's fast enough to call on
    every rule edit."""
    payload = request.get_json(silent=True) or {}
    query = payload.get("query", {"op": "and", "rules": []})
    include_non_tcia = bool(payload.get("include_non_tcia", False))
    try:
        where, params = _build_where(query, include_non_tcia)
    except QueryError as e:
        return jsonify({"error": str(e)}), 400
    total = get_db().execute(f"SELECT COUNT(*) AS n FROM patients WHERE {where}", params).fetchone()["n"]
    return jsonify({"total": total})


@app.get("/api/stats")
def api_stats():
    db = get_db()
    out = {}
    for q in [
        ("tcia_datasets", "SELECT COUNT(*) AS n FROM snapshot_datasets"),
        ("tcia_patients", "SELECT COUNT(DISTINCT patient_id) AS n FROM patients WHERE in_tcia = 1"),
        ("tcia_collections", "SELECT COUNT(DISTINCT collection) AS n FROM patients WHERE in_tcia = 1"),
        ("distinct_patients", "SELECT COUNT(DISTINCT patient_id) AS n FROM patients"),
        ("memberships", "SELECT COUNT(*) AS n FROM patients"),
        ("multi_collection_patients", "SELECT COUNT(DISTINCT patient_id) AS n FROM patients WHERE patient_collection_count > 1"),
        ("total_patients", "SELECT COUNT(*) AS n FROM patients"),
        ("in_idc", "SELECT COUNT(*) AS n FROM patients WHERE in_idc = 1"),
        ("in_pathdb", "SELECT COUNT(*) AS n FROM patients WHERE in_pathdb = 1"),
        ("in_nifti", "SELECT COUNT(*) AS n FROM patients WHERE in_nifti = 1"),
        ("in_controlled", "SELECT COUNT(*) AS n FROM patients WHERE in_controlled = 1"),
        ("in_manifest", "SELECT COUNT(*) AS n FROM patients WHERE in_manifest = 1"),
        ("in_cda", "SELECT COUNT(*) AS n FROM patients WHERE in_cda = 1"),
        ("with_diagnosis", "SELECT COUNT(*) AS n FROM patients WHERE diagnosis IS NOT NULL AND diagnosis != ''"),
        ("non_tcia_patients", "SELECT COUNT(*) AS n FROM patients WHERE in_tcia = 0"),
    ]:
        try:
            out[q[0]] = db.execute(q[1]).fetchone()["n"]
        except sqlite3.OperationalError:
            out[q[0]] = None
    return jsonify(out)


# ---------- per-patient dataset detail (drives the expandable row) ----------

_INT_ID = re.compile(r"^\d+$")


def _collection_key(title: str | None) -> str | None:
    if not title:
        return None
    return re.sub(r"[^a-z0-9]+", "", title.lower()) or None


def _related_collection(a: str | None, b: str | None) -> bool:
    """Same family if one key is a prefix of the other (base ↔ derivative)."""
    if a == b:
        return True
    if not a or not b:
        return False
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    return len(short) >= 4 and long.startswith(short)


@app.post("/api/patient_datasets")
def api_patient_datasets():
    """Collections a patient belongs to, each enriched with dataset metadata and
    a `matches_search` flag = whether that (patient, collection) row satisfies the
    active query. Drives the green/grey coding and the "select matching" cascade.

    For bare-integer patient IDs (row/case numbers many collections reuse) we
    scope to collections related to the clicked one — mirroring how
    patient_collection_count is computed — so we don't list unrelated datasets
    that merely share the integer.
    """
    payload = request.get_json(silent=True) or {}
    pid = payload.get("patient_id", "")
    coll = payload.get("collection", "")
    query = payload.get("query") or {}
    include_non_tcia = bool(payload.get("include_non_tcia", False))
    if not pid:
        return jsonify({"error": "patient_id required"}), 400
    db = get_db()

    # Which of this patient's collections match the active search? Reuse the
    # exact WHERE the search builds, scoped to this patient.
    active_query = bool(query.get("rules"))
    matching: set = set()
    try:
        params: list = []
        where = _rule_to_sql(query, params) if active_query else "1=1"
        if not include_non_tcia:
            where = f"(in_tcia = 1) AND ({where})"
        matching = {
            row["collection"]
            for row in db.execute(
                f"SELECT DISTINCT collection FROM patients WHERE patient_id = ? AND ({where})",
                [pid] + params,
            ).fetchall()
        }
    except QueryError:
        matching = set()

    member_rows = db.execute(
        """
        SELECT collection, in_idc, in_pathdb, in_nifti, in_controlled, in_manifest, in_cda,
               sex, age_years, diagnosis, cancer_type, stage, modalities, body_parts, access_level
        FROM patients WHERE patient_id = ?
        """,
        (pid,),
    ).fetchall()

    base_key = _collection_key(coll)
    scope_to_family = bool(_INT_ID.match(pid)) and base_key is not None

    datasets = []
    for r in member_rows:
        ck = _collection_key(r["collection"])
        if scope_to_family and not _related_collection(ck, base_key):
            continue
        rec = dict(r)
        meta = db.execute(
            """
            SELECT title, doi, link, cancer_types, cancer_locations, program, species, subjects, source
            FROM snapshot_datasets WHERE short_title = ? LIMIT 1
            """,
            (r["collection"],),
        ).fetchone()
        if meta:
            rec.update(dict(meta))
        # `program` is stored as a blob: "program_name: NCTN; related_collections:
        # …(long dump)…". Keep only the program name — the rest is noise here.
        prog = rec.get("program")
        if prog:
            m = re.search(r"program_name:\s*([^;]+)", prog)
            rec["program"] = m.group(1).strip() if m else prog
        rec["is_current"] = (r["collection"] == coll)
        rec["matches_search"] = r["collection"] in matching
        datasets.append(rec)

    datasets.sort(key=lambda d: (not d["is_current"], d["collection"] or ""))
    return jsonify({"patient_id": pid, "datasets": datasets, "active_query": active_query})


def _bulk_selection_pairs(db: sqlite3.Connection, payload: dict) -> tuple[list[tuple[str, str]] | None, int]:
    """Resolve a {query, include_non_tcia, scope, overrides} bulk payload to every
    matching (patient_id, collection) pair — i.e. "select all N matches" rather
    than an explicit per-patient selection. `scope`:
      - "matching" (default): only the (patient, collection) memberships that
        satisfy the query themselves — same rows the results table shows.
      - "all": every collection each matched patient belongs to, not just the
        ones that matched. Bare-integer patient IDs (row/case numbers many
        unrelated collections reuse) are expanded family-scoped only, mirroring
        `/api/patient_datasets` — otherwise `10` in a dozen unrelated pathology
        collections would sweep them all in as one patient's "other" datasets.
    `overrides` is a list of {patient_id, collection, include} exceptions the UI
    lets the user carve out of the bulk set (uncheck a row to drop it; check a
    non-matching row back in) without enumerating the whole (potentially
    100k-pair) selection — only the exceptions travel over the wire.
    Returns (pairs, matched_patient_count), or (None, 0) if nothing matched.
    """
    query = payload.get("query") or {"op": "and", "rules": []}
    include_non_tcia = bool(payload.get("include_non_tcia", False))
    scope = payload.get("scope", "matching")

    params: list = []
    try:
        where = _rule_to_sql(query, params) if query and query.get("rules") else "1=1"
    except QueryError:
        return None, 0
    if not include_non_tcia:
        where = f"(in_tcia = 1) AND ({where})"

    matched = db.execute(
        f"SELECT DISTINCT patient_id, collection FROM patients WHERE {where}", params
    ).fetchall()
    if not matched:
        return None, 0

    matched_by_pid: dict[str, set[str]] = {}
    for r in matched:
        matched_by_pid.setdefault(r["patient_id"], set()).add(r["collection"])

    if scope != "all":
        pairs = [(pid, coll) for pid, colls in matched_by_pid.items() for coll in colls]
    else:
        pid_norms = [(str(pid).strip().upper(),) for pid in matched_by_pid if pid]
        db.execute("CREATE TEMP TABLE IF NOT EXISTS _sel_pids (pid_norm TEXT PRIMARY KEY)")
        db.execute("DELETE FROM _sel_pids")
        db.executemany("INSERT OR IGNORE INTO _sel_pids VALUES (?)", pid_norms)
        all_rows = db.execute("""
            SELECT DISTINCT p.patient_id, p.collection
            FROM patients p
            JOIN _sel_pids s ON UPPER(TRIM(p.patient_id)) = s.pid_norm
        """).fetchall()

        pairs = []
        seen = set()
        for r in all_rows:
            pid, coll = r["patient_id"], r["collection"]
            matched_colls = matched_by_pid.get(pid)
            if matched_colls is None:
                continue
            if _INT_ID.match(str(pid)):
                ck = _collection_key(coll)
                if not any(_related_collection(ck, _collection_key(mc)) for mc in matched_colls):
                    continue
            key = (pid, coll)
            if key not in seen:
                seen.add(key)
                pairs.append(key)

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
      1. Real DICOM SeriesInstanceUIDs from `series_by_collection` (IDC, plus
         controlled-access and the slice of NIfTI sourced from real metadata) —
         one row per series under the SeriesInstanceUID column.
      2. Failing that, real per-slide image URLs from `image_url_by_collection`
         (PathDB) — one row per slide under the imageUrl column. These are actual
         downloadable files, unlike a collection browse page.
      3. Failing that, the dataset's own primary download (an actual CSV/XLSX/ZIP/
         .tcia file from `snapshot_datasets.primary_download_url`), or as a last
         resort its TCIA collection page `link` — under the imageUrl column.
    Resolution runs as set-based joins against a temp table rather than one query
    per pair, so this scales to a bulk "select all N matches" selection (which can
    be well over 100k pairs) as well as a small manual multi-select.
    `detail=True` (the manual-selection path) also returns a per-pair breakdown;
    bulk selections only get aggregate counts — a 100k-row per-pair array would be
    both slow to build and useless to a human.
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
        row = db.execute(
            "SELECT primary_download_url, link FROM snapshot_datasets WHERE short_title = ? LIMIT 1",
            (coll,),
        ).fetchone()
        link = (row["primary_download_url"] or row["link"]) if row else None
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
    ({selection: {patient_id: [collection, ...]}}) or a bulk "select all N
    matches" request ({query, include_non_tcia, scope}) — see `_build_manifest`
    and `_bulk_selection_pairs` for how each pair resolves to real data.
    """
    payload = request.get_json(silent=True) or {}
    db = get_db()

    if "selection" in payload:
        selection = payload.get("selection") or {}
        if not isinstance(selection, dict) or not selection:
            return jsonify({"error": "no patients selected"}), 400
        pairs = [
            (pid, coll)
            for pid, collections in selection.items()
            if pid and isinstance(collections, list)
            for coll in collections if coll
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
