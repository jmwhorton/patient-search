from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPO_ROOT = ROOT.parent

CACHE = REPO_ROOT / "cache"

SNAPSHOT_DB = CACHE / "tcia_snapshot.sqlite"
PROTO_DB = ROOT / "data" / "prototype.sqlite"

# Optional TCIA metadata sidecars (fetched via each script's `ensure` command;
# distributed on the tcia-snapshot-latest GitHub release). Each contributes
# patient-level rows to the unified index. Override with env vars if the
# sidecars live elsewhere.
CONTROLLED_DB = CACHE / "controlled_access_metadata.sqlite"
NIFTI_DB = CACHE / "nifti_metadata.sqlite"
PATHOLOGY_DB = CACHE / "pathology_metadata.sqlite"
