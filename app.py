"""Patient-centric search prototype for TCIA data.

Run:
    cd prototype
    flask --app app run --debug --port 5050
"""
from __future__ import annotations

import sqlite3
from contextlib import closing

from flask import Flask, g, jsonify, render_template, request

from prototype.config import PROTO_DB

app = Flask(__name__)


# ---------- field registry ----------
# Drives the UI dropdowns and the SQL translation.

TEXT_OPS = ["contains", "equals", "not_equals", "starts_with", "is_null", "is_not_null"]
ENUM_OPS = ["equals", "not_equals", "in", "not_in", "is_null", "is_not_null"]
NUM_OPS = ["=", "!=", "<", "<=", ">", ">=", "between", "is_null", "is_not_null"]
BOOL_OPS = ["equals"]

FIELDS = {
    "diagnosis":         {"label": "Diagnosis",         "type": "text", "ops": TEXT_OPS, "column": "diagnosis"},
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
    "modalities":        {"label": "Modality",          "type": "text", "ops": TEXT_OPS, "column": "modalities"},
    "body_parts":        {"label": "Body part",         "type": "text", "ops": TEXT_OPS, "column": "body_parts"},
    "access_level":      {"label": "Access level",      "type": "enum", "ops": ENUM_OPS, "column": "access_level"},
    "in_tcia":           {"label": "TCIA-published",    "type": "bool", "ops": BOOL_OPS, "column": "in_tcia"},
    "in_idc":            {"label": "In IDC",            "type": "bool", "ops": BOOL_OPS, "column": "in_idc"},
    "in_cda":            {"label": "In CDA",            "type": "bool", "ops": BOOL_OPS, "column": "in_cda"},
}

DEFAULT_COLUMNS = [
    "patient_id", "collection", "in_tcia", "sex", "age_years", "race", "ethnicity",
    "species", "year_of_birth", "diagnosis", "stage", "modalities",
    "in_idc", "in_cda", "access_level",
]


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


def build_sql(query: dict, limit: int, offset: int, include_non_tcia: bool) -> tuple[str, str, list]:
    params: list = []
    where = _rule_to_sql(query, params) if query and query.get("rules") else "1=1"
    if not include_non_tcia:
        where = f"(in_tcia = 1) AND ({where})"
    cols = ", ".join(DEFAULT_COLUMNS)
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
        LIMIT 500
    """
    rows = get_db().execute(sql).fetchall()
    return jsonify({"values": [{"value": r["v"], "count": r["n"]} for r in rows]})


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


@app.get("/api/stats")
def api_stats():
    db = get_db()
    out = {}
    for q in [
        ("tcia_datasets", "SELECT COUNT(*) AS n FROM snapshot_datasets"),
        ("tcia_patients", "SELECT COUNT(*) AS n FROM patients WHERE in_tcia = 1"),
        ("tcia_collections", "SELECT COUNT(DISTINCT collection) AS n FROM patients WHERE in_tcia = 1"),
        ("total_patients", "SELECT COUNT(*) AS n FROM patients"),
        ("in_idc", "SELECT COUNT(*) AS n FROM patients WHERE in_idc = 1"),
        ("in_cda", "SELECT COUNT(*) AS n FROM patients WHERE in_cda = 1"),
        ("with_diagnosis", "SELECT COUNT(*) AS n FROM patients WHERE diagnosis IS NOT NULL AND diagnosis != ''"),
        ("non_tcia_patients", "SELECT COUNT(*) AS n FROM patients WHERE in_tcia = 0"),
    ]:
        try:
            out[q[0]] = db.execute(q[1]).fetchone()["n"]
        except sqlite3.OperationalError:
            out[q[0]] = None
    return jsonify(out)


if __name__ == "__main__":
    app.run(debug=True, port=5050)
