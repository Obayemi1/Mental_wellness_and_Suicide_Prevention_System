"""
Persistent state (v0.1): sessions, human-handoff cases, responder status and case messages survive a
restart or crash. Without this, a restart silently drops an open HIGH-risk case.

  * SQLite (WAL) for a single-server pilot. The StateStore interface is small so a Postgres store can
    replace it for multi-server deployments without touching the rest of the code.
  * Everything stored is encrypted at rest (Fernet, AES-128-CBC + HMAC) with STATE_KEY. Conversations,
    safety-plan entries and crisis messages are sensitive health data; the database file alone reveals
    nothing but row counts and timestamps.
  * Session tokens are bearer secrets: rows are keyed by SHA-256(token). The token itself is only
    inside the encrypted blob (needed to restore the session after a restart).
  * Retention: expired sessions are deleted; closed cases and their messages are purged after
    handoff_policy.yaml's transcript_retention_days.

Generate a key:  python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
Keep it in a secrets manager. Losing it makes the stored state unreadable (sessions then start fresh).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections import deque
from dataclasses import asdict, fields
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, last_seen REAL NOT NULL, data BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS case_messages (case_id TEXT PRIMARY KEY, data BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS kv (name TEXT PRIMARY KEY, data BLOB NOT NULL);
"""


class StateKeyError(Exception):
    """The stored state cannot be decrypted with the configured key."""


def valid_key(key: Optional[str]) -> bool:
    try:
        Fernet(key.encode() if isinstance(key, str) else key)
        return True
    except Exception:
        return False


class StateStore:
    def __init__(self, path: str, key: str | bytes):
        self.f = Fernet(key.encode() if isinstance(key, str) else key)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")          # a crisis case must not be lost on power loss
        self.db.executescript(SCHEMA)
        # A wrong key must fail here, at startup, and not later as "no saved cases".
        if self.load("key_check") is None:                  # raises StateKeyError on a key mismatch
            self.save("key_check", "ok")

    # ---- encoding
    def _enc(self, obj) -> bytes:
        return self.f.encrypt(json.dumps(obj, ensure_ascii=False).encode())

    def _dec(self, blob: bytes):
        try:
            return json.loads(self.f.decrypt(blob))
        except InvalidToken:
            raise StateKeyError("stored state cannot be decrypted with STATE_KEY")

    @staticmethod
    def token_hash(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    # ---- sessions
    def save_session(self, token: str, last_seen: float, data: dict) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO sessions VALUES (?,?,?)",
                            (self.token_hash(token), last_seen, self._enc({**data, "token": token})))

    def delete_session(self, token: str) -> None:
        with self.lock:
            self.db.execute("DELETE FROM sessions WHERE token_hash=?", (self.token_hash(token),))

    def load_sessions(self) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT data FROM sessions").fetchall()
        return [self._dec(r[0]) for r in rows]

    def purge_sessions(self, older_than: float) -> int:
        with self.lock:
            return self.db.execute("DELETE FROM sessions WHERE last_seen < ?", (older_than,)).rowcount

    # ---- case messages
    def save_case_messages(self, case_id: str, messages: Optional[list]) -> None:
        with self.lock:
            if messages is None:
                self.db.execute("DELETE FROM case_messages WHERE case_id=?", (case_id,))
            else:
                self.db.execute("INSERT OR REPLACE INTO case_messages VALUES (?,?)", (case_id, self._enc(messages)))

    def load_case_messages(self) -> dict[str, list]:
        with self.lock:
            rows = self.db.execute("SELECT case_id, data FROM case_messages").fetchall()
        return {cid: self._dec(blob) for cid, blob in rows}

    # ---- small named documents (handoff snapshot, notifications)
    def save(self, name: str, obj) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (name, self._enc(obj)))

    def load(self, name: str):
        with self.lock:
            row = self.db.execute("SELECT data FROM kv WHERE name=?", (name,)).fetchone()
        return self._dec(row[0]) if row else None

    def close(self) -> None:
        self.db.close()


# ============================================================ (de)serialization
def session_to_dict(rec) -> dict:
    s = rec.state
    plan = None
    if s.plan is not None:
        plan = {"status": s.plan.status, "i": s.plan.i, "items": s.plan.items}
    return {
        "jurisdiction": rec.jurisdiction, "locale": rec.locale, "created": rec.created, "last_seen": rec.last_seen,
        "events": list(rec.events), "seq": rec.seq, "stamps": list(rec.stamps),
        "state": {
            "id": s.id, "history": [list(h) for h in s.history],
            "tracker": {"window": s.tracker.history.maxlen, "sticky_hours": s.tracker.sticky_hours,
                        "history": [[t, int(l)] for t, l in s.tracker.history], "last_high_ts": s.tracker.last_high_ts},
            "consent_share_transcript": s.consent_share_transcript, "plan_offered": s.plan_offered,
            "resources_shown": s.resources_shown, "moderate_turns": s.moderate_turns, "checkin_done": s.checkin_done,
            "tier3_notified": s.tier3_notified, "plan": plan, "jurisdiction": s.jurisdiction,
            "companion_name": s.companion_name,
        },
    }


def session_from_dict(d: dict, make_plan):
    from api_service import SessionRecord
    from chat_orchestrator import SessionState
    from risk_pipeline import Risk, TrajectoryTracker
    sd, td = d["state"], d["state"]["tracker"]
    tracker = TrajectoryTracker(window=max(td["window"] or 0, TrajectoryTracker().history.maxlen),   # never shrink below today's window
                                sticky_hours=td["sticky_hours"])
    tracker.history.extend((t, Risk(l)) for t, l in td["history"])
    tracker.last_high_ts = td["last_high_ts"]
    plan = None
    if sd.get("plan"):
        plan = make_plan()
        plan.status, plan.i, plan.items = sd["plan"]["status"], sd["plan"]["i"], sd["plan"]["items"]
    state = SessionState(id=sd["id"], tracker=tracker, history=[tuple(h) for h in sd["history"]],
                         consent_share_transcript=sd["consent_share_transcript"], plan_offered=sd["plan_offered"],
                         resources_shown=sd["resources_shown"], moderate_turns=sd["moderate_turns"],
                         checkin_done=sd["checkin_done"], tier3_notified=sd["tier3_notified"], plan=plan,
                         jurisdiction=sd["jurisdiction"], companion_name=sd.get("companion_name"))
    rec = SessionRecord(state, d["jurisdiction"], d["locale"], d["created"], d["last_seen"],
                        seq=d["seq"])
    rec.events = deque(d["events"], maxlen=200)
    rec.stamps = deque(d["stamps"])
    return rec


def handoff_to_dict(h) -> dict:
    def case(c):
        x = asdict(c)
        x["level"], x["max_level"], x["declined"] = int(c.level), int(c.max_level), sorted(c.declined)
        return x

    def resp(r):
        x = asdict(r)
        x["active"] = sorted(r.active)
        return x

    return {"n": h._n, "cases": [case(c) for c in h.cases.values()], "by_session": dict(h.by_session),
            "responders": [resp(r) for r in h.responders.values()]}


def handoff_restore(h, d: dict) -> None:
    """Overlay saved state onto a HandoffManager built from current config. Responders that are no
    longer configured are dropped; their open cases go back to the queue."""
    from handoff_system import Case
    from risk_pipeline import Risk
    names = {f.name for f in fields(Case)}
    h._n = max(h._n, d["n"])
    for x in d["cases"]:
        x = {k: v for k, v in x.items() if k in names}
        x["level"], x["max_level"], x["declined"] = Risk(x["level"]), Risk(x["max_level"]), set(x["declined"])
        c = Case(**x)
        for attr in ("offered_to", "assigned_to"):
            if getattr(c, attr) and getattr(c, attr) not in h.responders:
                setattr(c, attr, None)
                if c.status != "closed":
                    c.status = "queued"
        h.cases[c.id] = c
    h.by_session.update(d["by_session"])
    for x in d["responders"]:
        r = h.responders.get(x["id"])
        if r is None:
            continue
        r.status, r.active = x["status"], set(a for a in x["active"] if a in h.cases)
        r.high_this_shift, r.break_until = x["high_this_shift"], x["break_until"]
        r.last_assigned, r.debrief_due = x["last_assigned"], x["debrief_due"]
