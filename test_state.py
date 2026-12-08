"""Run: python test_state.py   (offline; exits non-zero on failure)

Persistent state: a restart (deploy, crash, power loss) must not drop a person's conversation or an
open human-handoff case, and nothing readable may sit in the database file.
"""
import io
import json
import sqlite3
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet

from api_wsgi import build_dev_service, make_app
from state_store import StateKeyError, StateStore

R = {"X-Responder-Key": "dev-responder-key"}


class Clock:
    t = 1000.0
    def __call__(self): return self.t


def call(app, method, path, body=None, headers=None, query=""):
    data = json.dumps(body).encode() if body is not None else b""
    env = {"REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": query,
           "CONTENT_LENGTH": str(len(data)), "wsgi.input": io.BytesIO(data)}
    for k, v in (headers or {}).items():
        env["HTTP_" + k.upper().replace("-", "_")] = v
    st = []
    out = b"".join(app(env, lambda s, h: st.append(s)))
    return int(st[0].split()[0]), json.loads(out or b"{}"), {}


def new_session(app, share=False):
    st, r, _ = call(app, "POST", "/v1/sessions", {"consent": {"accepted": True, "version": "v0", "share_transcript": share},
                                                  "locale": "en", "jurisdiction": "NG"})
    assert st == 200, r
    return {"X-Session-Token": r["token"]}


def say(app, h, text="hello", **kw):
    return call(app, "POST", "/v1/messages", {"text": text, **kw}, h)

failures = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        failures.append(name)


D = Path(tempfile.mkdtemp())
DB, KEY = str(D / "state.db"), Fernet.generate_key()
clock = Clock()


def boot():
    """One server process: a fresh service from config, then whatever the store holds."""
    svc = build_dev_service(clock)
    svc.store = StateStore(DB, KEY)
    info = svc.restore()
    return svc, make_app(svc, []), info


# ---------------------------------------------------------------- before the restart
svc, app, _ = boot()
h = new_session(app, share=True)
say(app, h, "I've had a rough week", companion_name="Amani")
_, r, _ = say(app, h, "x", dev_simulated_risk="high")
check("setup: HIGH risk opens a handoff case", r["handoff"] and r["handoff"]["status"] == "offered")
_, n, _ = call(app, "GET", "/v1/responder/notifications", headers=R)
cid = next(x["case"] for x in n["notifications"] if x["type"] == "offer")
call(app, "POST", f"/v1/responder/cases/{cid}/accept", {}, R)
say(app, h, "are you still there")
call(app, "POST", f"/v1/responder/cases/{cid}/messages", {"text": "Yes, I'm here."}, R)
plan_user = new_session(app)
say(app, plan_user, "x", command="start_plan")
say(app, plan_user, "go for a walk")
old_state = svc.sessions[h["X-Session-Token"]].state
old_plan = svc.sessions[plan_user["X-Session-Token"]].state.plan
_, ev_before, _ = call(app, "GET", "/v1/events", headers=h, query="after=0")
svc.store.close()

# ---------------------------------------------------------------- encrypted at rest
raw = Path(DB).read_bytes() + (Path(DB + "-wal").read_bytes() if Path(DB + "-wal").exists() else b"")
check("nothing readable in the database file (messages, names, tokens)",
      not any(s.encode() in raw for s in ["rough week", "are you still there", "Yes, I'm here", "go for a walk",
                                         "Amani", h["X-Session-Token"]]))
rows = sqlite3.connect(DB).execute("SELECT token_hash FROM sessions").fetchall()
check("session rows are keyed by a hash of the token, not the token", len(rows) == 2
      and all(len(t) == 64 and t != h["X-Session-Token"] for (t,) in rows))

# ---------------------------------------------------------------- after the restart
svc, app, info = boot()
check("restore reports the sessions and the open case", info == {"sessions": 2, "open_cases": 1, "expired": 0})
st, _, _ = call(app, "GET", "/v1/events", headers=h, query="after=0")
check("the person's token still works", st == 200)
s = svc.sessions[h["X-Session-Token"]].state
check("conversation history survives", s.history == old_state.history and len(s.history) > 0)
check("companion name survives", s.companion_name == "Amani")
check("risk memory survives (24 h sticky HIGH)", s.tracker.last_high_ts == old_state.tracker.last_high_ts
      and list(s.tracker.history) == list(old_state.tracker.history))
_, ev_after, _ = call(app, "GET", "/v1/events", headers=h, query="after=0")
check("event stream survives, numbering continues", ev_after["events"] == ev_before["events"]
      and ev_after["seq"] == ev_before["seq"])
case = svc.handoff.cases[cid]
check("the open case is still active with the same responder", case.status == "active" and case.assigned_to == "r1")
check("responder still busy with that case", cid in svc.handoff.responders["r1"].active)
_, r, _ = say(app, h, "thank you")
check("after restart the person's messages still go to the human, not the AI",
      r["mode"] == "human" and r["source"] == "human_relay")
_, view, _ = call(app, "GET", f"/v1/responder/cases/{cid}", headers=R)
check("case messages survive", [m["text"] for m in view["messages"]] == ["are you still there", "Yes, I'm here.", "thank you"])
p = svc.sessions[plan_user["X-Session-Token"]].state.plan
check("safety-plan progress survives", p is not None and p.i == old_plan.i and p.items == old_plan.items)
_, r, _ = say(app, plan_user, "call my sister")
check("the plan carries on from the same step", r["source"] == "plan")
other = new_session(app)
say(app, other, "x", dev_simulated_risk="high")
check("case numbers continue, not reused",
      svc.handoff.by_session[svc.sessions[other["X-Session-Token"]].state.id] == "C00002")

# ---------------------------------------------------------------- deletion and retention
gone = new_session(app)
say(app, gone, "hello")
check("delete works", call(app, "DELETE", "/v1/session", {}, gone)[0] == 200)
svc.store.close()
svc, app, info = boot()
check("a deleted session is gone after restart", gone["X-Session-Token"] not in svc.sessions)

call(app, "POST", f"/v1/responder/cases/{cid}/close", {"outcome": "connected_to_local_support"}, R)
clock.t += 3600 * 2                                     # sessions idle past their TTL
svc.tick()
check("expired sessions are dropped", svc.sessions == {})
check("expired sessions are deleted from the store", svc.store.load_sessions() == [])
days = svc.handoff.policy["context_sharing"]["transcript_retention_days"]
check("closed case messages kept inside the retention window", cid in svc.store.load_case_messages())
clock.t += (days + 1) * 86400
svc.tick()
check("closed cases and their messages are purged after the retention window",
      cid not in svc.handoff.cases and cid not in svc.store.load_case_messages())
svc.store.close()
svc, app, info = boot()
check("purged case does not come back after restart", cid not in svc.handoff.cases)
svc.store.close()

# ---------------------------------------------------------------- expiry while the server was down
svc, app, _ = boot()
idle = new_session(app)
svc.store.close()
clock.t += 3600 * 2
svc, app, info = boot()
check("sessions that expired while the server was down are not restored", info["expired"] == 1
      and idle["X-Session-Token"] not in svc.sessions and svc.store.load_sessions() == [])
svc.store.close()

# ---------------------------------------------------------------- wrong key
try:
    StateStore(DB, Fernet.generate_key())
    check("a wrong key is refused at startup", False)
except StateKeyError:
    check("a wrong key is refused at startup", True)

# ---------------------------------------------------------------- unchanged polls do not rewrite
svc, app, _ = boot()
w = new_session(app)
writes = []
orig = svc.store.save_session
svc.store.save_session = lambda *a: (writes.append(a[0]), orig(*a))
for _ in range(5):
    call(app, "GET", "/v1/events", headers=w, query="after=0")
check("polling does not rewrite an unchanged session", writes == [])
say(app, w, "hi")
check("a real change is written", writes == [w["X-Session-Token"]])

print(f"\n{len(failures)} failure(s)")
raise SystemExit(1 if failures else 0)
