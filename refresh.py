"""One full data refresh: re-install the TCIA metadata v2 bundle, then re-run
harvest.py. The live database the app reads is only replaced at the very end
(harvest.py's atomic rename, after validation), so if anything fails along the
way the app keeps serving the previous data untouched.

    python3 refresh.py            # run one refresh now
    python3 refresh.py --status   # print the last recorded refresh status

Only one refresh (or manual `python3 harvest.py`) can run at a time; a second
one exits immediately instead of queueing. scheduler.py calls run_refresh()
once a day.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from config import (  # noqa: E402
    BUNDLE_INSTALLER,
    BUNDLE_PROFILE,
    PATIENT_SEARCH_DB,
    REFRESH_HARVEST_TIMEOUT_MINUTES,
    REFRESH_INSTALL_TIMEOUT_MINUTES,
    REFRESH_LOCK_PATH,
    REFRESH_STATUS_PATH,
    TCIA_QUERY_SKILL_DIR,
    V2_INSTALL_DIR,
)

try:  # POSIX only; on Windows refreshes simply aren't mutually excluded.
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None


class RefreshAlreadyRunning(RuntimeError):
    pass


class RefreshFailed(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log(msg: str) -> None:
    print(f"[refresh {_now()}] {msg}", flush=True)


@contextlib.contextmanager
def refresh_lock():
    """Exclusive, non-blocking lock shared by refresh.py and harvest.py.

    Uses flock(), so the kernel releases it if the holder dies — a crashed
    or killed refresh never leaves a stale lock behind.
    """
    REFRESH_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(REFRESH_LOCK_PATH, "a+") as fh:
        if fcntl is not None:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RefreshAlreadyRunning(
                    f"another refresh/harvest holds {REFRESH_LOCK_PATH}"
                ) from None
        fh.seek(0)
        fh.truncate()
        fh.write(f"{os.getpid()}\n")
        fh.flush()
        yield


# ---------- status file (read by the app's /api/refresh_status) ----------

def read_status() -> dict:
    try:
        return json.loads(REFRESH_STATUS_PATH.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def update_status(**fields) -> None:
    status = read_status()
    status.update(fields)
    REFRESH_STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = REFRESH_STATUS_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(status, indent=2) + "\n")
    tmp.replace(REFRESH_STATUS_PATH)


# ---------- steps ----------

def _timeout(minutes: float) -> float | None:
    return minutes * 60 if minutes and minutes > 0 else None


def _run_step(name: str, cmd: list[str], cwd: Path, timeout_minutes: float) -> None:
    _log(f"{name}: {' '.join(cmd)}")
    t0 = time.monotonic()
    try:
        result = subprocess.run(cmd, cwd=cwd, timeout=_timeout(timeout_minutes))
    except subprocess.TimeoutExpired:
        raise RefreshFailed(f"{name} timed out after {timeout_minutes:g} min") from None
    except OSError as exc:
        raise RefreshFailed(f"{name} could not start: {exc}") from None
    if result.returncode != 0:
        raise RefreshFailed(f"{name} exited with status {result.returncode}")
    _log(f"{name}: done in {time.monotonic() - t0:.0f}s")


def _install_bundle() -> None:
    if not BUNDLE_INSTALLER.exists():
        raise RefreshFailed(
            f"bundle installer not found at {BUNDLE_INSTALLER} "
            "(set BUNDLE_INSTALLER or TCIA_QUERY_SKILL_DIR)"
        )
    # The installer is documented as being run from inside its checkout; fall
    # back to its own directory when it's been mounted on its own (Docker).
    cwd = TCIA_QUERY_SKILL_DIR if TCIA_QUERY_SKILL_DIR.is_dir() else BUNDLE_INSTALLER.parent
    _run_step(
        "install bundle",
        [sys.executable, str(BUNDLE_INSTALLER), "install",
         "--profile", BUNDLE_PROFILE, "--install-dir", str(V2_INSTALL_DIR)],
        cwd,
        REFRESH_INSTALL_TIMEOUT_MINUTES,
    )


def _harvest() -> None:
    # Separate process so idc-index/pandas memory is returned to the OS after
    # each run instead of accumulating in the long-lived scheduler. --no-lock
    # because this process already holds the refresh lock.
    _run_step(
        "harvest",
        [sys.executable, str(APP_DIR / "harvest.py"), "--no-lock"],
        APP_DIR,
        REFRESH_HARVEST_TIMEOUT_MINUTES,
    )


def run_refresh() -> None:
    """Install + harvest. Raises RefreshAlreadyRunning or RefreshFailed.

    The live DB is only ever replaced by harvest.py's final atomic rename,
    which happens only if the install succeeded and the new harvest passed
    validation.
    """
    with refresh_lock():
        started = _now()
        t0 = time.monotonic()
        update_status(state="running", started_at=started, finished_at=None, last_error=None)
        _log("starting refresh")
        try:
            _install_bundle()
            _harvest()
        except Exception as exc:
            update_status(
                state="failed", finished_at=_now(),
                last_error=str(exc), last_failure_at=_now(),
            )
            _log(f"FAILED: {exc} — live data left unchanged")
            if isinstance(exc, RefreshFailed):
                raise
            raise RefreshFailed(str(exc)) from exc
        update_status(
            state="succeeded", finished_at=_now(), last_success_at=_now(),
            last_duration_seconds=round(time.monotonic() - t0),
        )
        _log(f"refresh complete; {PATIENT_SEARCH_DB} is live")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--status", action="store_true", help="print last refresh status and exit")
    args = parser.parse_args()
    if args.status:
        print(json.dumps(read_status(), indent=2))
        return 0
    try:
        run_refresh()
    except RefreshAlreadyRunning as exc:
        _log(f"skipped: {exc}")
        return 2
    except RefreshFailed:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
