"""Extract subject/patient IDs from a TCIA analysis-result's public manifest.

Analysis-result (annotation/derived) datasets don't get ingested into IDC/PathDB/
NIfTI, so their patients never materialize — but each publishes a public manifest
(CSV/XLSX) listing its subjects. We fetch that manifest and pick the patient-ID
column by *scoring each column's values* against (a) known index patient IDs and
(b) a TCIA-style ID pattern — rather than trusting a header name, which varies
(PatientID, Tumor, tcia_case_id, or unnamed).

Stdlib only: an .xlsx is zipped XML, so no openpyxl is required.
"""
from __future__ import annotations

import csv
import io
import re
import urllib.request
import zipfile
import xml.etree.ElementTree as ET

_XLNS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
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


def _rows_from_csv(body: bytes) -> tuple[list[str], list[list[str]]]:
    txt = body.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    reader = csv.reader(io.StringIO(txt))
    rows = [r for r in reader if any(c.strip() for c in r)]
    if not rows:
        return [], []
    return rows[0], rows[1:]


def _rows_from_xlsx(body: bytes) -> tuple[list[str], list[list[str]]]:
    z = zipfile.ZipFile(io.BytesIO(body))
    shared: list[str] = []
    if "xl/sharedStrings.xml" in z.namelist():
        root = ET.fromstring(z.read("xl/sharedStrings.xml"))
        for si in root.findall(f"{_XLNS}si"):
            shared.append("".join(t.text or "" for t in si.iter(f"{_XLNS}t")))
    sheet = next((n for n in z.namelist() if re.match(r"xl/worksheets/sheet1\.xml$", n)), None)
    if not sheet:
        return [], []
    root = ET.fromstring(z.read(sheet))

    def col_index(ref: str) -> int:
        letters = re.match(r"[A-Z]+", ref or "")
        if not letters:
            return 0
        n = 0
        for ch in letters.group(0):
            n = n * 26 + (ord(ch) - 64)
        return n - 1

    def cell_val(c) -> str:
        v = c.find(f"{_XLNS}v")
        if v is None or v.text is None:
            return ""
        return shared[int(v.text)] if c.get("t") == "s" else v.text

    grid: list[list[str]] = []
    for r in root.findall(f".//{_XLNS}row"):
        cells = r.findall(f"{_XLNS}c")
        width = max((col_index(c.get("r", "")) for c in cells), default=-1) + 1
        row = [""] * width
        for c in cells:
            row[col_index(c.get("r", ""))] = cell_val(c)
        grid.append(row)
    if not grid:
        return [], []
    return grid[0], grid[1:]


def _load_rows(url: str, body: bytes) -> tuple[list[str], list[list[str]]]:
    low = url.lower()
    if low.endswith("xlsx"):
        return _rows_from_xlsx(body)
    if re.search(r"\.(csv|tsv)(\?|$)", low):
        return _rows_from_csv(body)
    # content sniff: PK zip magic -> xlsx, else csv
    if body[:2] == b"PK":
        return _rows_from_xlsx(body)
    return _rows_from_csv(body)


def _score_column(values: list[str], known: set[str]) -> tuple[float, float, float, int]:
    cleaned = [v.strip() for v in values if v and v.strip()]
    distinct = set(v.upper() for v in cleaned)
    if not distinct:
        return 0.0, 0.0, 0.0, 0
    known_rate = sum(1 for v in distinct if v in known) / len(distinct) if known else 0.0
    pat_rate = sum(1 for v in distinct if _ID_VALUE_RE.match(v)) / len(distinct)
    int_rate = sum(1 for v in distinct if _BARE_INT_RE.match(v)) / len(distinct)
    return known_rate, pat_rate, int_rate, len(distinct)


def extract_subject_ids(url: str, known: set[str]) -> dict:
    """Return {'ids': [...], 'column': hdr, 'col_index': i, 'known_rate':, 'pattern_rate':,
    'matched_known':, 'total':, 'format':, 'error':}."""
    out: dict = {"ids": [], "column": None, "col_index": None, "known_rate": 0.0,
                 "pattern_rate": 0.0, "matched_known": 0, "total": 0, "format": None,
                 "synthetic": False, "error": None}
    try:
        body = fetch(url)
    except Exception as e:  # network/HTTP
        out["error"] = f"fetch: {e!r}"
        return out
    out["format"] = "xlsx" if (url.lower().endswith("xlsx") or body[:2] == b"PK") else "csv"
    try:
        header, rows = _load_rows(url, body)
    except Exception as e:
        out["error"] = f"parse: {e!r}"
        return out
    if not rows:
        out["error"] = "no data rows"
        return out

    ncols = max((len(r) for r in rows), default=0)
    header = list(header) + [""] * (ncols - len(header))
    candidates = []
    for ci in range(ncols):
        vals = [r[ci] for r in rows if ci < len(r)]
        known_rate, pat_rate, int_rate, ncard = _score_column(vals, known)
        header_hit = 1.0 if _ID_HEADER_RE.match((header[ci] or "").strip()) else 0.0
        # cardinality signal: an ID column is high-cardinality (≈ one per subject)
        card_ratio = ncard / len(rows) if rows else 0.0
        score = known_rate * 3.0 + header_hit * 1.0 + pat_rate * 0.8 + card_ratio * 0.3
        # Positive evidence this is an ID column at all.
        has_evidence = known_rate >= 0.30 or pat_rate >= 0.50 or header_hit
        # Reject numeric feature columns: bare-integer values match integer
        # patient IDs elsewhere by coincidence (e.g. radiomics bin indices),
        # so only trust an all-integer column when its header names an ID.
        numeric_trap = int_rate > 0.70 and not header_hit
        if has_evidence and not numeric_trap:
            candidates.append((score, known_rate, pat_rate, ncard, ci, header[ci]))

    if not candidates:
        out["error"] = "no id column (no column passed evidence/numeric guards)"
        return out
    score, known_rate, pat_rate, ncard, ci, hdr = max(candidates)

    ids = []
    seen = set()
    for r in rows:
        if ci < len(r):
            v = (r[ci] or "").strip()
            if v and v.upper() not in seen:
                seen.add(v.upper())
                ids.append(v)

    # A dense 1..N integer sequence is a row/case index, not a real PatientID —
    # such bare integers collide across collections in a global rollup. Flag them
    # so the caller can scope them to their collection (e.g. "CDD-CESM-1").
    ints = [int(v) for v in ids if _BARE_INT_RE.match(v)]
    out["synthetic"] = bool(
        ids and len(ints) / len(ids) > 0.8 and min(ints) <= 2 and max(ints) <= 2 * len(ids)
    )
    out.update(ids=ids, column=hdr or f"(col{ci})", col_index=ci, known_rate=known_rate,
               pattern_rate=pat_rate, matched_known=sum(1 for v in seen if v in known), total=len(ids))
    return out


if __name__ == "__main__":  # quick manual probe
    import sys
    print(extract_subject_ids(sys.argv[1], set()))
