"""Tests for wsgi_dev.py, the hosted-dev WSGI entry point (PythonAnywhere). Run: python test_wsgi_dev.py"""
import os
import tempfile
from pathlib import Path

os.environ.pop("ANTHROPIC_API_KEY", None)        # canned dev replies: no network in tests
os.environ["DEV_RESPONDER_KEY"] = "test-key"
import wsgi_dev  # noqa: E402

failures = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        failures.append(name)


def call(path="/healthz", headers=None):
    env = {"REQUEST_METHOD": "GET", "PATH_INFO": path, "QUERY_STRING": "", "REMOTE_ADDR": "10.0.0.1",
           "wsgi.input": None, "SERVER_NAME": "x", "SERVER_PORT": "80", "wsgi.url_scheme": "http", **(headers or {})}
    out = {}
    body = b"".join(wsgi_dev.application(env, lambda status, hdrs, exc=None: out.update(status=status)))
    return out["status"], body, env


# ---- hand-off timers run on requests, at most every 2 s
ticks = []
wsgi_dev._svc.tick = lambda: ticks.append(1)
wsgi_dev._last_tick = 0.0
call(); call(); call()
check("timers run on a request, not on every request", len(ticks) == 1)
wsgi_dev._last_tick -= wsgi_dev.TICK_SECONDS
call()
check("timers run again once 2 s have passed", len(ticks) == 2)


def boom():
    raise RuntimeError("x")


wsgi_dev._svc.tick, wsgi_dev._last_tick = boom, 0.0
status, _, _ = call()
check("a failing timer never breaks the request", status.startswith("200"))

# ---- visitor address
_, _, env = call(headers={"HTTP_X_REAL_IP": "203.0.113.9"})
check("X-Real-IP is used as the visitor address", env.get("HTTP_X_FORWARDED_FOR") == "203.0.113.9")
_, _, env = call(headers={"HTTP_X_REAL_IP": "203.0.113.9", "HTTP_X_FORWARDED_FOR": "198.51.100.1"})
check("an existing X-Forwarded-For is kept", env["HTTP_X_FORWARDED_FOR"] == "198.51.100.1")

# ---- .env loading
d = Path(tempfile.mkdtemp())
(d / ".env").write_text('# comment\nWD_TEST_A=one\nWD_TEST_B="two"\n\nnot a setting\nWD_TEST_C=already\n', encoding="utf-8")
os.environ["WD_TEST_C"] = "kept"
wsgi_dev._load_env(d / ".env")
check(".env values are loaded, quotes removed", os.environ.get("WD_TEST_A") == "one" and os.environ.get("WD_TEST_B") == "two")
check("settings already in the environment win over .env", os.environ["WD_TEST_C"] == "kept")
wsgi_dev._load_env(d / "missing.env")
check("a missing .env is not an error", True)

print(f"\n{len(failures)} failure(s)")
raise SystemExit(1 if failures else 0)
