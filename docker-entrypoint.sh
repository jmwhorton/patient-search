#!/bin/sh
# Fetches/refreshes the TCIA metadata v2 release bundle, re-harvests the
# patient_search database from it, then execs the real command (gunicorn).
# Reuses the skill's own installer (tcia_v2_bundle.py, bind-mounted in from a
# sibling tcia-query-skill checkout — see docker-compose.yml) rather than
# reimplementing fetch and hash verification here.
set -e

INSTALL_DIR="${TCIA_V2_INSTALL_DIR:-/app/cache/tcia-metadata-v2-latest}"
python3 tcia_v2_bundle.py install --profile research_detail --install-dir "$INSTALL_DIR"
python3 harvest.py

exec "$@"
