"""Extract subject/patient IDs from a TCIA analysis-result's public manifest.

Analysis-result (annotation/derived) datasets don't get ingested into IDC/PathDB/
NIfTI, so their patients never materialize — but each publishes a public manifest
(CSV/XLS(X)) listing its subjects. We fetch that manifest and pick the patient-ID
column by *scoring each column's values* against (a) known index patient IDs and
(b) a TCIA-style ID pattern — rather than trusting a header name, which varies
(PatientID, Tumor, tcia_case_id, or unnamed).

Uses stdlib XML/ZIP parsing for .xlsx and xlrd for legacy .xls workbooks.
"""
from __future__ import annotations

import csv
import io
import re
import urllib.request
import zipfile
import xml.etree.ElementTree as ET

_XLNS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_XLRELNS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_UA = "tcia-query-skill/1.0"

# Header names that commonly hold the subject id (a positive signal, not required).
_ID_HEADER_RE = re.compile(
    r"^(subject[_ ]?id|patient[_ ]?id|case[_ ]?id|tcia[_ ]?case[_ ]?id|"
    r"bcr[_ ]?patient[_ ]?barcode|participant[_ ]?id|patient|subject|case|"
    r"tumor|barcode|pid|rid|tcga[_ ]?id|clid|id)$",
    re.I,
)
# Identifier-shaped values: alphanumerics joined by - or _, containing a digit.
# Excludes DICOM UIDs (dotted) and free text.
_ID_VALUE_RE = re.compile(r"^[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)+$")
_BARE_INT_RE = re.compile(r"^\d+$")


def fetch(url: str, timeout: int = 90) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    return urllib.request.urlopen(req, timeout=timeout).read()


def _detect_format(url: str, body: bytes) -> str:
    low = url.lower()
    if re.search(r"\.xlsx(\?|$)", low):
        return "xlsx"
    if re.search(r"\.xls(\?|$)", low):
        return "xls"
    if re.search(r"\.(csv|tsv)(\?|$)", low):
        return "csv"
    if body[:2] == b"PK":
        return "xlsx"
    if body[:8] == _OLE2_MAGIC:
        return "xls"
    return "csv"


def _rows_from_csv(body: bytes) -> tuple[list[str], list[list[str]]]:
    txt = body.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    reader = csv.reader(io.StringIO(txt))
    rows = [r for r in reader if any(c.strip() for c in r)]
    if not rows:
        return [], []
    return rows[0], rows[1:]


def _col_index(ref: str) -> int:
    letters = re.match(r"[A-Z]+", ref or "")
    if not letters:
        return 0
    n = 0
    for ch in letters.group(0):
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _xlsx_shared_strings(z: zipfile.ZipFile) -> list[str]:
    shared: list[str] = []
    if "xl/sharedStrings.xml" not in z.namelist():
        return shared
    root = ET.fromstring(z.read("xl/sharedStrings.xml"))
    for si in root.findall(f"{_XLNS}si"):
        shared.append("".join(t.text or "" for t in si.iter(f"{_XLNS}t")))
    return shared


def _xlsx_sheet_paths(z: zipfile.ZipFile) -> list[tuple[str, str]]:
    names = set(z.namelist())
    sheets: list[tuple[str, str]] = []
    if "xl/workbook.xml" in names and "xl/_rels/workbook.xml.rels" in names:
        try:
            wb_root = ET.fromstring(z.read("xl/workbook.xml"))
            rel_root = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
            rel_map: dict[str, str] = {}
            for rel in rel_root:
                rid = rel.get("Id")
                target = rel.get("Target")
                if rid and target:
                    rel_map[rid] = target

            for sheet in wb_root.findall(f"{_XLNS}sheets/{_XLNS}sheet"):
                rid = sheet.get(f"{_XLRELNS}id")
                sheet_name = sheet.get("name") or "sheet"
                target = rel_map.get(rid or "")
                if not target:
                    continue
                target = target.replace("\\", "/")
                if target.startswith("/"):
                    sheet_path = target.lstrip("/")
                else:
                    sheet_path = f"xl/{target.lstrip('./')}"
                if sheet_path in names:
                    sheets.append((sheet_name, sheet_path))
        except ET.ParseError:
            sheets = []

    if sheets:
        return sheets

    fallback = sorted(
        n for n in names
        if re.match(r"xl/worksheets/sheet\d+\.xml$", n)
    )
    return [(path.rsplit("/", 1)[-1].replace(".xml", ""), path) for path in fallback]


def _cell_value(c, shared: list[str]) -> str:
    ctype = c.get("t")
    if ctype == "inlineStr":
        inline = c.find(f"{_XLNS}is")
        if inline is None:
            return ""
        return "".join(t.text or "" for t in inline.iter(f"{_XLNS}t"))

    v = c.find(f"{_XLNS}v")
    if v is None or v.text is None:
        return ""

    if ctype == "s":
        try:
            idx = int(v.text)
            if 0 <= idx < len(shared):
                return shared[idx]
        except (TypeError, ValueError):
            return ""
        return ""
    return v.text


def _grid_from_xlsx_sheet(xml_body: bytes, shared: list[str]) -> list[list[str]]:
    root = ET.fromstring(xml_body)
    grid: list[list[str]] = []
    for r in root.findall(f".//{_XLNS}row"):
        cells = r.findall(f"{_XLNS}c")
        if not cells:
            continue
        width = max((_col_index(c.get("r", "")) for c in cells), default=-1) + 1
        row = [""] * max(width, len(cells))
        next_idx = 0
        for c in cells:
            ref = c.get("r", "")
            idx = _col_index(ref) if ref else next_idx
            if idx >= len(row):
                row.extend([""] * (idx - len(row) + 1))
            row[idx] = _cell_value(c, shared)
            next_idx = idx + 1
        if any(cell.strip() for cell in row):
            grid.append(row)
    return grid


def _sheets_from_xlsx(body: bytes) -> list[tuple[str, list[str], list[list[str]]]]:
    z = zipfile.ZipFile(io.BytesIO(body))
    shared = _xlsx_shared_strings(z)
    sheets: list[tuple[str, list[str], list[list[str]]]] = []
    for sheet_name, sheet_path in _xlsx_sheet_paths(z):
        try:
            grid = _grid_from_xlsx_sheet(z.read(sheet_path), shared)
        except (KeyError, ET.ParseError):
            continue
        if not grid:
            continue
        sheets.append((sheet_name, grid[0], grid[1:]))
    return sheets


def _xlrd_cell_to_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else str(value)
    return str(value)


def _sheets_from_xls(body: bytes) -> list[tuple[str, list[str], list[list[str]]]]:
    try:
        import xlrd
    except ImportError as e:
        raise RuntimeError("xlrd is required to parse legacy .xls manifests") from e

    book = xlrd.open_workbook(file_contents=body)
    sheets: list[tuple[str, list[str], list[list[str]]]] = []
    for ws in book.sheets():
        grid: list[list[str]] = []
        for ridx in range(ws.nrows):
            row = [_xlrd_cell_to_text(ws.cell_value(ridx, cidx)) for cidx in range(ws.ncols)]
            if any(cell.strip() for cell in row):
                grid.append(row)
        if not grid:
            continue
        sheets.append((ws.name or "sheet", grid[0], grid[1:]))
    return sheets


def _rows_from_xlsx(body: bytes) -> tuple[list[str], list[list[str]]]:
    sheets = _sheets_from_xlsx(body)
    if not sheets:
        return [], []
    _, header, rows = sheets[0]
    return header, rows


def _rows_from_xls(body: bytes) -> tuple[list[str], list[list[str]]]:
    sheets = _sheets_from_xls(body)
    if not sheets:
        return [], []
    _, header, rows = sheets[0]
    return header, rows


def _load_rows(url: str, body: bytes) -> tuple[list[str], list[list[str]]]:
    fmt = _detect_format(url, body)
    if fmt == "xlsx":
        return _rows_from_xlsx(body)
    if fmt == "xls":
        return _rows_from_xls(body)
    if fmt == "csv":
        return _rows_from_csv(body)
    return [], []


def _score_column(values: list[str], known: set[str]) -> tuple[float, float, float, int]:
    cleaned = [v.strip() for v in values if v and v.strip()]
    distinct = set(v.upper() for v in cleaned)
    if not distinct:
        return 0.0, 0.0, 0.0, 0
    known_rate = sum(1 for v in distinct if v in known) / len(distinct) if known else 0.0
    pat_rate = sum(1 for v in distinct if _ID_VALUE_RE.match(v)) / len(distinct)
    int_rate = sum(1 for v in distinct if _BARE_INT_RE.match(v)) / len(distinct)
    return known_rate, pat_rate, int_rate, len(distinct)


def _select_subject_column(
    header: list[str], rows: list[list[str]], known: set[str]
) -> dict | None:
    if not rows:
        return None

    ncols = max((len(r) for r in rows), default=0)
    header = list(header) + [""] * (ncols - len(header))
    candidates = []
    for ci in range(ncols):
        vals = [r[ci] for r in rows if ci < len(r)]
        known_rate, pat_rate, int_rate, ncard = _score_column(vals, known)
        header_hit = 1.0 if _ID_HEADER_RE.match((header[ci] or "").strip()) else 0.0
        # Cardinality signal: ID columns should trend toward one value per row.
        card_ratio = ncard / len(rows) if rows else 0.0
        score = known_rate * 3.0 + header_hit * 1.0 + pat_rate * 0.8 + card_ratio * 0.3
        has_evidence = known_rate >= 0.30 or pat_rate >= 0.50 or header_hit
        numeric_trap = int_rate > 0.70 and not header_hit
        if has_evidence and not numeric_trap:
            candidates.append((score, known_rate, pat_rate, ncard, ci, header[ci]))

    if not candidates:
        return None

    score, known_rate, pat_rate, _, ci, hdr = max(candidates)
    ids: list[str] = []
    seen: set[str] = set()
    for r in rows:
        if ci < len(r):
            v = (r[ci] or "").strip()
            key = v.upper()
            if v and key not in seen:
                seen.add(key)
                ids.append(v)

    ints = [int(v) for v in ids if _BARE_INT_RE.match(v)]
    synthetic = bool(
        ids and len(ints) / len(ids) > 0.8 and min(ints) <= 2 and max(ints) <= 2 * len(ids)
    )
    return {
        "score": score,
        "ids": ids,
        "column": hdr or f"(col{ci})",
        "col_index": ci,
        "known_rate": known_rate,
        "pattern_rate": pat_rate,
        "matched_known": sum(1 for v in seen if v in known),
        "total": len(ids),
        "synthetic": synthetic,
    }


def _sheets_for_payload(url: str, body: bytes) -> tuple[str, list[tuple[str, list[str], list[list[str]]]]]:
    fmt = _detect_format(url, body)
    if fmt == "xlsx":
        return fmt, _sheets_from_xlsx(body)
    if fmt == "xls":
        return fmt, _sheets_from_xls(body)
    header, rows = _rows_from_csv(body)
    if not header and not rows:
        return fmt, []
    return fmt, [("sheet1", header, rows)]


def extract_subject_ids(url: str, known: set[str]) -> dict:
    """Return {'ids': [...], 'column': hdr, 'col_index': i, 'known_rate':, 'pattern_rate':,
    'matched_known':, 'total':, 'format':, 'error':}."""
    out: dict = {
        "ids": [],
        "column": None,
        "col_index": None,
        "known_rate": 0.0,
        "pattern_rate": 0.0,
        "matched_known": 0,
        "total": 0,
        "format": None,
        "sheet": None,
        "synthetic": False,
        "error": None,
    }
    try:
        body = fetch(url)
    except Exception as e:  # network/HTTP
        out["error"] = f"fetch: {e!r}"
        return out

    try:
        fmt, sheets = _sheets_for_payload(url, body)
    except Exception as e:
        out["error"] = f"parse: {e!r}"
        return out

    out["format"] = fmt
    if not sheets:
        out["error"] = "no data rows"
        return out

    chosen: dict | None = None
    chosen_sheet = None
    for sheet_name, header, rows in sheets:
        cand = _select_subject_column(header, rows, known)
        if not cand or not cand["ids"]:
            continue
        if chosen is None:
            chosen = cand
            chosen_sheet = sheet_name
            continue
        left = (cand["matched_known"], cand["total"], cand["score"])
        right = (chosen["matched_known"], chosen["total"], chosen["score"])
        if left > right:
            chosen = cand
            chosen_sheet = sheet_name

    if chosen is None:
        out["error"] = "no id column (no column passed evidence/numeric guards)"
        return out

    out.update(
        ids=chosen["ids"],
        column=chosen["column"],
        col_index=chosen["col_index"],
        known_rate=chosen["known_rate"],
        pattern_rate=chosen["pattern_rate"],
        matched_known=chosen["matched_known"],
        total=chosen["total"],
        synthetic=chosen["synthetic"],
        sheet=chosen_sheet,
    )
    return out


def _norm_header(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (name or "").strip().lower())


def extract_nbia_digest_series(url: str) -> dict:
    """Return PatientID/SeriesInstanceUID rows from NBIA digest CSV/XLS(X).

    Output shape:
    {
      "rows": [{"patient_id": ..., "series_instance_uid": ...}, ...],
      "format": "csv|xlsx|xls", "sheet": "...", "total": N,
      "patient_column": "...", "series_column": "...", "error": str|None
    }
    """
    out = {
        "rows": [],
        "format": None,
        "sheet": None,
        "total": 0,
        "patient_column": None,
        "series_column": None,
        "error": None,
    }
    try:
        body = fetch(url)
    except Exception as e:
        out["error"] = f"fetch: {e!r}"
        return out

    try:
        fmt, sheets = _sheets_for_payload(url, body)
    except Exception as e:
        out["error"] = f"parse: {e!r}"
        return out

    out["format"] = fmt
    if not sheets:
        out["error"] = "no data rows"
        return out

    best = None
    best_meta = None
    for sheet_name, header, rows in sheets:
        norm = {_norm_header(h): i for i, h in enumerate(header)}
        pid_idx = norm.get("patientid")
        suid_idx = norm.get("seriesinstanceuid") or norm.get("seriesuid")
        if pid_idx is None or suid_idx is None:
            continue

        pairs = []
        seen = set()
        for row in rows:
            pid = (row[pid_idx] if pid_idx < len(row) else "").strip()
            suid = (row[suid_idx] if suid_idx < len(row) else "").strip()
            if not pid or not suid:
                continue
            key = (pid.upper(), suid)
            if key in seen:
                continue
            seen.add(key)
            pairs.append({"patient_id": pid, "series_instance_uid": suid})

        if not pairs:
            continue
        if best is None or len(pairs) > len(best):
            best = pairs
            best_meta = {
                "sheet": sheet_name,
                "patient_column": header[pid_idx] if pid_idx < len(header) else "(col)",
                "series_column": header[suid_idx] if suid_idx < len(header) else "(col)",
            }

    if best is None:
        out["error"] = "no patient/series columns"
        return out

    out.update(
        rows=best,
        total=len(best),
        sheet=best_meta["sheet"],
        patient_column=best_meta["patient_column"],
        series_column=best_meta["series_column"],
    )
    return out


if __name__ == "__main__":  # quick manual probe
    import sys
    print(extract_subject_ids(sys.argv[1], set()))
