import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# patient-search is expected to sit *alongside* a tcia-query-skill checkout,
# not nested inside it:
#   work/
#     tcia-query-skill/   (scripts/tcia_v2_bundle.py, cache/)
#     patient-search/     (this directory)
# Override with TCIA_QUERY_SKILL_DIR if that checkout lives somewhere else
# (a different sibling name, or not alongside this repo at all).
TCIA_QUERY_SKILL_DIR = Path(
    os.environ.get("TCIA_QUERY_SKILL_DIR") or (ROOT.parent / "tcia-query-skill")
)

# Installed TCIA metadata v2 release bundle (see
# <tcia-query-skill>/scripts/tcia_v2_bundle.py and
# <tcia-query-skill>/references/snapshots.md). Install/refresh with:
#   python3 scripts/tcia_v2_bundle.py install --profile research_detail
# (run from inside the tcia-query-skill checkout). Override with
# TCIA_V2_INSTALL_DIR to point at an install dir directly — e.g. one a
# colleague or CI job already manages — bypassing TCIA_QUERY_SKILL_DIR
# entirely, matching that script's own env var convention.
V2_INSTALL_DIR = Path(
    os.environ.get("TCIA_V2_INSTALL_DIR")
    or (TCIA_QUERY_SKILL_DIR / "cache" / "tcia-metadata-v2-latest")
)

SNAPSHOT_DB = V2_INSTALL_DIR / "tcia_snapshot.sqlite"
PARTICIPANT_INVENTORY_DB = V2_INSTALL_DIR / "participant_inventory.sqlite"
CLINICAL_DB = V2_INSTALL_DIR / "clinical_metadata.sqlite"
CONTROLLED_DB = V2_INSTALL_DIR / "controlled_access_metadata.sqlite"
PUBLIC_NON_DICOM_DB = V2_INSTALL_DIR / "public_non_dicom_metadata.sqlite"

# Pre-joined, indexed harvest of the above three bundles — see harvest.py.
# app.py queries this directly instead of attaching and re-joining the (multi-
# GB) bundle files on every request. Rebuild with:
#   python3 harvest.py
PATIENT_SEARCH_DB = Path(
    os.environ.get("PATIENT_SEARCH_DB") or (ROOT / "data" / "patient_search.sqlite")
)


# The upstream snapshot's `program` column is sometimes the whole raw
# WordPress field flattened to text — "program_name: X; related_collections:
# <every other dataset in that program>; related_analysis_results: ..." —
# rather than just the program name. Pull out only the name. Datasets where
# the column is already clean (no "program_name:" marker) pass through
# unchanged. Shared by harvest.py (bakes the clean value into patient_search)
# and app.py (cleans the live snapshot.agent_datasets row for dataset detail).
_PROGRAM_NAME_RE = re.compile(r"program_name:\s*([^;]*)")


def clean_program_name(raw: str | None) -> str | None:
    if not raw:
        return raw
    match = _PROGRAM_NAME_RE.search(raw)
    return match.group(1).strip() if match else raw
