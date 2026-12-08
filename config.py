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


# ---------- scheduled refresh (see refresh.py / scheduler.py) ----------
#
# A daily job re-installs the TCIA metadata v2 bundle and re-runs harvest.py.
# The app only ever reads PATIENT_SEARCH_DB, and that file is replaced in one
# atomic rename *after* the install, the harvest, and a validation pass have
# all succeeded — so a failed or half-finished refresh never reaches users.


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    return float(raw) if raw not in (None, "") else default


# Master switch for the in-container daily scheduler.
REFRESH_ENABLED = _env_bool("REFRESH_ENABLED", True)

# Local wall-clock time of the daily refresh, 24h "HH:MM".
REFRESH_TIME = os.environ.get("REFRESH_TIME", "03:00")

# IANA time zone for REFRESH_TIME (e.g. "America/Chicago"). Empty = the
# machine's local time (which is UTC inside a container unless TZ is set).
REFRESH_TZ = os.environ.get("REFRESH_TZ", "")

# What to do when the scheduler starts:
#   if_missing — refresh immediately only if there's no harvested DB yet (default)
#   always     — refresh immediately on every start (the old entrypoint behaviour)
#   never      — wait for the first scheduled time
REFRESH_ON_START = os.environ.get("REFRESH_ON_START", "if_missing").strip().lower()

# On a failed refresh, retry this many times, this many minutes apart. The
# previously harvested data stays live throughout.
REFRESH_RETRIES = int(_env_float("REFRESH_RETRIES", 2))
REFRESH_RETRY_DELAY_MINUTES = _env_float("REFRESH_RETRY_DELAY_MINUTES", 30)

# Hard time limits (minutes) for each step; 0 disables the limit.
REFRESH_INSTALL_TIMEOUT_MINUTES = _env_float("REFRESH_INSTALL_TIMEOUT_MINUTES", 180)
REFRESH_HARVEST_TIMEOUT_MINUTES = _env_float("REFRESH_HARVEST_TIMEOUT_MINUTES", 120)

# The tcia-query-skill bundle installer, and the profile to install.
BUNDLE_INSTALLER = Path(
    os.environ.get("BUNDLE_INSTALLER")
    or (TCIA_QUERY_SKILL_DIR / "scripts" / "tcia_v2_bundle.py")
)
BUNDLE_PROFILE = os.environ.get("BUNDLE_PROFILE", "research_detail")

# Sanity guard before swapping in a new harvest: refuse it if its
# patient_search row count is below this fraction of the live one (catches a
# truncated or broken upstream release). 0 disables the comparison.
HARVEST_MIN_ROW_RATIO = _env_float("HARVEST_MIN_ROW_RATIO", 0.5)

# Lock + status files live next to the harvested DB.
REFRESH_LOCK_PATH = PATIENT_SEARCH_DB.parent / ".refresh.lock"
REFRESH_STATUS_PATH = PATIENT_SEARCH_DB.parent / "refresh_status.json"
