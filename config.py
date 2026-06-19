from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPO_ROOT = ROOT.parent

SNAPSHOT_DB = REPO_ROOT / "cache" / "tcia_snapshot.sqlite"
PROTO_DB = ROOT / "data" / "prototype.sqlite"
