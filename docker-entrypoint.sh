#!/bin/sh
# Starts the web app immediately. Fetching the TCIA metadata v2 bundle and
# re-harvesting no longer happens here (which used to block startup for the
# whole multi-GB download and kill the container if it failed): gunicorn
# launches scheduler.py (see gunicorn.conf.py), which
#   - does an initial refresh in the background if there's no harvested DB
#     yet (REFRESH_ON_START, default if_missing), then
#   - refreshes daily at REFRESH_TIME (REFRESH_TZ).
# The app keeps serving the previous data until a refresh fully succeeds.
#
# To refresh by hand inside the container:  python3 refresh.py
set -e

exec "$@"
