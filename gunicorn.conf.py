"""Gunicorn config: runs scheduler.py alongside the web workers.

Gunicorn loads ./gunicorn.conf.py automatically. The scheduler is started
once, by the gunicorn master (not per worker), as its own process, and is
stopped when gunicorn shuts down. Set REFRESH_ENABLED=false to turn it off
(e.g. if you'd rather drive refresh.py from cron or a separate container).
"""
import subprocess
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from config import REFRESH_ENABLED  # noqa: E402

_scheduler: subprocess.Popen | None = None


def on_starting(server):
    global _scheduler
    if not REFRESH_ENABLED:
        server.log.info("REFRESH_ENABLED is off; daily data refresh not scheduled")
        return
    _scheduler = subprocess.Popen([sys.executable, str(APP_DIR / "scheduler.py")], cwd=APP_DIR)
    server.log.info("started refresh scheduler (pid %s)", _scheduler.pid)


def on_exit(server):
    if _scheduler is not None and _scheduler.poll() is None:
        _scheduler.terminate()
        try:
            _scheduler.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _scheduler.kill()
