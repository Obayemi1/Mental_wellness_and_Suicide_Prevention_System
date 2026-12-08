"""
WSGI entry point for hosting the DEV build on PythonAnywhere (or any WSGI host that
gives no background threads). Testers only: web-sourced (not call-tested) help lines, draft
scripts, simulated risk enabled.

PythonAnywhere's WSGI configuration file needs only:

    import sys
    sys.path.insert(0, "/home/<username>/wellness")
    from wsgi_dev import application

Secrets go in a .env file next to this one (never committed; see .gitignore):

    ANTHROPIC_API_KEY=...
    DEV_RESPONDER_KEY=...
"""
import logging
import os
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load_env(path: Path) -> None:
    """KEY=VALUE lines from .env into the environment. Values already set win."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


os.chdir(HERE)                                   # the app reads its YAML and HTML files relative to here
_load_env(HERE / ".env")
os.environ.setdefault("TRUST_PROXY", "1")
os.environ.setdefault("SESSIONS_PER_IP_PER_MIN", "5")   # limits how fast one visitor can start chats
logging.basicConfig(level=logging.INFO)

from api_wsgi import build_dev_app  # noqa: E402  (settings above must be in place first)

_svc, _app, _rkey = build_dev_app()
if not os.environ.get("DEV_RESPONDER_KEY"):      # only when no key was configured; shows in the server log
    logging.getLogger("api").warning("No DEV_RESPONDER_KEY set; responder key for this run: %s", _rkey)

TICK_SECONDS = 2.0
_last_tick = 0.0
_tick_lock = threading.Lock()


def _tick_if_due() -> None:
    """Hand-off timers normally run on a background thread every 2 s. Hosts without
    background threads run them here instead, at most every 2 s, as requests arrive.
    The page polls /v1/events while a chat is open, so timers keep moving then."""
    global _last_tick
    now = time.monotonic()
    if now - _last_tick < TICK_SECONDS or not _tick_lock.acquire(blocking=False):
        return
    try:
        _last_tick = now
        _svc.tick()
    except Exception:
        logging.getLogger("api").exception("tick failed")
    finally:
        _tick_lock.release()


def application(environ, start_response):
    # PythonAnywhere gives the visitor's address in X-Real-IP; the per-visitor limit reads X-Forwarded-For.
    if "HTTP_X_FORWARDED_FOR" not in environ and environ.get("HTTP_X_REAL_IP"):
        environ["HTTP_X_FORWARDED_FOR"] = environ["HTTP_X_REAL_IP"]
    _tick_if_due()
    return _app(environ, start_response)
