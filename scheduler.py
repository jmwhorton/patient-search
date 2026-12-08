"""Long-running daily scheduler for refresh.py.

Runs one full refresh (bundle install + harvest) every day at REFRESH_TIME
in REFRESH_TZ, with retries on failure. The app keeps serving the previous
data the whole time; it only switches over once a refresh fully succeeds.

    python3 scheduler.py

Under gunicorn (Docker), gunicorn.conf.py starts this automatically in its
own process. Configure with env vars — see the "scheduled refresh" section of
config.py: REFRESH_ENABLED, REFRESH_TIME, REFRESH_TZ, REFRESH_ON_START,
REFRESH_RETRIES, REFRESH_RETRY_DELAY_MINUTES.
"""
from __future__ import annotations

import signal
import sys
import time
from datetime import datetime, time as dtime, timedelta
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from config import (  # noqa: E402
    PATIENT_SEARCH_DB,
    REFRESH_ON_START,
    REFRESH_RETRIES,
    REFRESH_RETRY_DELAY_MINUTES,
    REFRESH_TIME,
    REFRESH_TZ,
)
from refresh import (  # noqa: E402
    RefreshAlreadyRunning,
    RefreshFailed,
    run_refresh,
    update_status,
)

# Wake at least this often while waiting, so clock changes (DST, NTP jumps,
# host sleep) are noticed rather than slept through.
_POLL_SECONDS = 30


def _log(msg: str) -> None:
    print(f"[scheduler {datetime.now().isoformat(timespec='seconds')}] {msg}", flush=True)


def parse_refresh_time(raw: str) -> dtime:
    try:
        hh, mm = raw.strip().split(":")
        return dtime(int(hh), int(mm))
    except ValueError:
        raise SystemExit(f"REFRESH_TIME must be 24h HH:MM (e.g. 03:00), got {raw!r}") from None


def resolve_tz(name: str):
    """ZoneInfo for an IANA name, or None for the machine's local time."""
    if not name.strip():
        return None
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        return ZoneInfo(name.strip())
    except ZoneInfoNotFoundError:
        raise SystemExit(f"REFRESH_TZ {name!r} is not a known IANA time zone") from None


def now_in(tz) -> datetime:
    return datetime.now(tz) if tz is not None else datetime.now()


def next_run_after(now: datetime, at: dtime, tz) -> datetime:
    """Next occurrence of wall-clock `at` strictly after `now`."""
    candidate = datetime.combine(now.date(), at)
    if tz is not None:
        candidate = candidate.replace(tzinfo=tz)
    if candidate <= now:
        day = now.date() + timedelta(days=1)
        candidate = datetime.combine(day, at)
        if tz is not None:
            candidate = candidate.replace(tzinfo=tz)
    return candidate


def wait_until(target: datetime, tz) -> None:
    while True:
        remaining = (target - now_in(tz)).total_seconds()
        if remaining <= 0:
            return
        time.sleep(min(remaining, _POLL_SECONDS))


def refresh_with_retries() -> None:
    for attempt in range(REFRESH_RETRIES + 1):
        try:
            run_refresh()
            return
        except RefreshAlreadyRunning as exc:
            _log(f"skipping: {exc}")
            return
        except RefreshFailed as exc:
            left = REFRESH_RETRIES - attempt
            if left <= 0:
                _log(f"refresh failed ({exc}); giving up until the next scheduled run")
                return
            _log(f"refresh failed ({exc}); retrying in {REFRESH_RETRY_DELAY_MINUTES:g} min ({left} left)")
            time.sleep(REFRESH_RETRY_DELAY_MINUTES * 60)
        except Exception as exc:  # never let one bad run kill the scheduler
            _log(f"unexpected error during refresh: {exc!r}")
            return


def main() -> int:
    at = parse_refresh_time(REFRESH_TIME)
    tz = resolve_tz(REFRESH_TZ)
    tz_label = REFRESH_TZ or "local time"

    # Exit cleanly on SIGTERM (gunicorn shutdown / docker stop).
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    if REFRESH_ON_START not in {"if_missing", "always", "never"}:
        raise SystemExit(f"REFRESH_ON_START must be if_missing|always|never, got {REFRESH_ON_START!r}")
    if REFRESH_ON_START == "always" or (
        REFRESH_ON_START == "if_missing" and not PATIENT_SEARCH_DB.exists()
    ):
        _log(f"initial refresh (REFRESH_ON_START={REFRESH_ON_START})")
        refresh_with_retries()

    while True:
        target = next_run_after(now_in(tz), at, tz)
        update_status(next_run_at=target.isoformat(timespec="minutes"), schedule=f"daily {REFRESH_TIME} {tz_label}")
        _log(f"next refresh at {target.isoformat(timespec='minutes')} ({tz_label})")
        wait_until(target, tz)
        refresh_with_retries()


if __name__ == "__main__":
    sys.exit(main())
