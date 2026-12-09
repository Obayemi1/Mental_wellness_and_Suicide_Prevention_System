"""
API service layer (v0.1): all request logic, independent of any web framework.
api_wsgi.py maps HTTP onto these methods.

Rules this layer enforces:
  * Session tokens are random bearer secrets sent in a header, never in URLs. Responders only
    ever see a separate pseudonymous id.
  * The client is never told the risk level (only the mode and the buttons to show).
  * Nothing the user types is logged. Safety-plan entries are SCREENED, not stored.
  * A person in distress never gets a bare error: rate limits and failures still carry the
    verified resource list so the client can show help.
  * While a human case is pending or active, the AI does not answer; messages relay to the human.
  * Responders authenticate with keys; every responder action goes through the handoff manager.
  * Emergency dispatch needs a human responder and a jurisdiction whose legal profile allows it.
  * dev_simulated_risk is honored only when the service is built in dev mode.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Optional

from chat_prompts import clean_companion_name
from chat_orchestrator import ChatOrchestrator, JurisdictionInfo, SessionState, risk_context
from handoff_system import HandoffManager
from risk_pipeline import LanguageInfo, Risk
from script_renderer import NoApprovedScript, ScriptLibrary, filter_resources

log = logging.getLogger("api")
MAX_TEXT = 4000
LOCALE_RE = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*$")
JURIS_RE = re.compile(r"^[A-Z]{2}(-[A-Z0-9]{1,3})?$")

PLAN_SCENARIOS = ["plan_intro", "plan_step_warning_signs", "plan_step_coping", "plan_step_distraction",
                  "plan_step_help_people", "plan_step_professionals", "plan_step_safe_environment",
                  "plan_step_reasons", "plan_item_added", "plan_item_rejected", "plan_complete",
                  "plan_paused", "plan_resumed", "plan_declined"]


PLAN_COMMANDS = {"start_plan", "plan_resume", "not_now", "plan_done", "plan_skip", "plan_pause"}


class ApiError(Exception):
    def __init__(self, status: int, code: str, extra: Optional[dict] = None):
        super().__init__(code)
        self.status, self.code, self.extra = status, code, extra or {}


# ------------------------------------------------------------------ helpers
class LanguageRegistry:
    def __init__(self, tiers: dict[str, int]):
        self.tiers = tiers                       # bcp47 base -> 1 | 2 | 3

    def tier(self, lang: Optional[str]) -> int:
        return self.tiers.get((lang or "").split("-")[0], 3)     # unknown = Tier 3 (safe fallback)

    def detect(self, text: str, hint: Optional[str]) -> LanguageInfo:
        """PLACEHOLDER: trusts the client's hint. Replace with a real detector (script + model +
        user preference) that handles code-switching and romanized text."""
        base = (hint or "").split("-")[0] or None
        return LanguageInfo(base, 0.9 if base else 0.0, self.tier(base) if base else 3)


class DevSimulatedClassifier:
    """Dev only: lets the prototype choose a risk level per message. Never used in production.
    With no simulated level set, delegates to `fallback` (a real classifier) if one is given.
    A simulated level can only raise risk, never lower it: the real classifier still runs, and
    the higher of the two wins. Otherwise the page's default "none" would silence the real
    classifier and no crisis message would ever be caught."""
    def __init__(self, fallback=None):
        self._tl = threading.local()
        self.fallback = fallback

    def set(self, level: Optional[Risk]) -> None:
        self._tl.level = level

    def classify(self, text, ctx, lang):
        lvl = getattr(self._tl, "level", None)
        real = self.fallback.classify(text, ctx, lang) if self.fallback else None
        if lvl is None:
            return real or (Risk.NONE, 0.9)
        if real is not None and real[0] >= lvl:
            return real
        return lvl, 1.0


@dataclass
class SessionRecord:
    state: SessionState
    jurisdiction: Optional[str]
    locale: str
    created: float
    last_seen: float
    events: deque = field(default_factory=lambda: deque(maxlen=200))
    seq: int = 0
    stamps: deque = field(default_factory=deque)           # message timestamps, for rate limiting


# ------------------------------------------------------------------ service
class ApiService:
    def __init__(self, orchestrator: ChatOrchestrator, directory, handoff: HandoffManager,
                 scripts: ScriptLibrary, languages: LanguageRegistry, responder_keys: dict[str, str],
                 clock: Callable[[], float] = time.time, session_ttl: float = 3600,
                 msg_limit: int = 20, msg_window: float = 60, dev_mode: bool = False,
                 dev_classifier: Optional[DevSimulatedClassifier] = None,
                 detector: Optional[Callable] = None, stt=None, tts=None, store=None):
        self.stt, self.tts = stt, tts                       # voice_io.Transcriber / Speaker, both optional
        self.store = store                                  # state_store.StateStore, optional (dev runs in memory)
        self._dirty_tokens: set[str] = set()
        self._dirty_cases: set[str] = set()
        self._saved: dict = {}
        self.jurisdictions: list[str] = []                 # countries offered in the page (production: SUPPORTED_JURISDICTIONS)                              # what was last written, to skip unchanged writes
        self.orch, self.directory, self.handoff = orchestrator, directory, handoff
        self.scripts, self.languages = scripts, languages
        self.responder_keys = responder_keys
        self.responder_key_hashes: dict[str, str] = {}      # SHA-256 hex -> responder id
        self.clock, self.ttl = clock, session_ttl
        self.msg_limit, self.msg_window = msg_limit, msg_window
        self.dev_mode, self.dev_clf = dev_mode, dev_classifier
        self.detector = detector or languages.detect
        self.sessions: dict[str, SessionRecord] = {}
        self.by_state: dict[str, str] = {}                  # pseudonymous id -> token
        self.case_messages: dict[str, list] = {}
        self.notifications: dict[str, deque] = {}
        self.supervisor_alerts: deque = deque(maxlen=100)
        self.lock = threading.RLock()

    # ---------------------------------------------------------- validation
    def _text(self, body: dict) -> str:
        t = body.get("text")
        if not isinstance(t, str) or not t.strip():
            raise ApiError(400, "text_required")
        if len(t) > MAX_TEXT:
            raise ApiError(400, "text_too_long", {"max": MAX_TEXT})
        return t

    def _locale(self, value, default: str) -> str:
        if value is None:
            return default
        if not isinstance(value, str) or not LOCALE_RE.match(value):
            raise ApiError(400, "bad_locale")
        return value

    def _session(self, token: Optional[str]) -> SessionRecord:
        rec = self.sessions.get(token or "")
        if rec is None or self.clock() - rec.last_seen > self.ttl:
            if rec is not None:
                self._drop(token)
            raise ApiError(401, "invalid_session")
        rec.last_seen = self.clock()
        self._dirty_tokens.add(token)
        return rec

    def _drop(self, token: str) -> None:
        rec = self.sessions.pop(token, None)
        if rec:
            self.by_state.pop(rec.state.id, None)
        self._dirty_tokens.add(token)                       # flush deletes it from the store

    # ---------------------------------------------------------- persistence
    def flush(self) -> None:
        """Write changed state to the store. Called after every state-changing call (see _persisting)."""
        if self.store is None:
            return
        import json
        from state_store import handoff_to_dict, session_to_dict

        def digest(obj) -> str:
            return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()

        try:
            with self.lock:
                for tok in list(self._dirty_tokens):
                    rec = self.sessions.get(tok)
                    if rec is None:
                        self.store.delete_session(tok)
                        self._saved.pop(tok, None)
                        continue
                    d = session_to_dict(rec)
                    h = digest({k: v for k, v in d.items() if k != "last_seen"})
                    prev = self._saved.get(tok)
                    # a poll only moves last_seen: write that at most once a minute, not on every poll
                    if prev is None or prev[0] != h or rec.last_seen - prev[1] >= 60:
                        self.store.save_session(tok, rec.last_seen, d)
                        self._saved[tok] = (h, rec.last_seen)
                self._dirty_tokens.clear()
                for cid in list(self._dirty_cases):
                    self.store.save_case_messages(cid, self.case_messages.get(cid))
                self._dirty_cases.clear()
                for name, obj in (("handoff", handoff_to_dict(self.handoff)),
                                  ("notifications", {"by_responder": {k: list(v) for k, v in self.notifications.items()},
                                                     "supervisor_alerts": list(self.supervisor_alerts)})):
                    h = digest(obj)
                    if self._saved.get(name) != h:
                        self.store.save(name, obj)
                        self._saved[name] = h
        except Exception:
            # Loud, but never at the cost of the reply the person is waiting for. Marks that were not
            # cleared stay set, so the next flush (at most 2 s away, from tick) tries again.
            log.exception("PERSISTENCE FAILURE: state was not saved; a restart now would lose it")

    def restore(self) -> dict:
        """Load saved state after a restart. Expired sessions are deleted, not restored."""
        if self.store is None:
            return {}
        from safety_plan import PlanFlow
        from state_store import handoff_restore, session_from_dict
        make_plan = lambda: PlanFlow(self.scripts, item_guard=lambda t: not self.orch.guards.check_item(t).ok)
        now, n_sess, n_expired = self.clock(), 0, 0
        with self.lock:
            h = self.store.load("handoff")
            if h:
                handoff_restore(self.handoff, h)
            for d in self.store.load_sessions():
                tok = d.pop("token")
                if now - d["last_seen"] > self.ttl:
                    self.store.delete_session(tok)
                    n_expired += 1
                    continue
                rec = session_from_dict(d, make_plan)
                self.sessions[tok], self.by_state[rec.state.id] = rec, tok
                n_sess += 1
            self.case_messages.update(self.store.load_case_messages())
            nt = self.store.load("notifications") or {}
            for rid, items in (nt.get("by_responder") or {}).items():
                self.notifications[rid] = deque(items, maxlen=100)
            self.supervisor_alerts.extend(nt.get("supervisor_alerts") or [])
        open_cases = sum(1 for c in self.handoff.cases.values() if c.status != "closed")
        log.info("restored %d session(s), %d open case(s); deleted %d expired session(s)", n_sess, open_cases, n_expired)
        return {"sessions": n_sess, "open_cases": open_cases, "expired": n_expired}

    def _purge_closed_cases(self) -> None:
        """Retention: closed cases and their messages are deleted after transcript_retention_days."""
        days = (self.handoff.policy.get("context_sharing") or {}).get("transcript_retention_days", 30)
        cutoff = self.clock() - days * 86400
        for cid in [c.id for c in self.handoff.cases.values()
                    if c.status == "closed" and c.closed_at and c.closed_at < cutoff]:
            case = self.handoff.cases.pop(cid)
            if self.handoff.by_session.get(case.session) == cid:
                self.handoff.by_session.pop(case.session, None)
            self.case_messages.pop(cid, None)
            self._dirty_cases.add(cid)

    # ---------------------------------------------------------- resources
    def _info(self, jurisdiction, lang) -> JurisdictionInfo:
        return self.directory.lookup(jurisdiction, lang)

    def resources_payload(self, jurisdiction: Optional[str], lang: Optional[str]) -> dict:
        info = self._info(jurisdiction, lang)
        usable = filter_resources(info.resources, info.criminalized)
        row = lambda r: {"name": r.name, "contact": r.contact, "hours_24_7": r.hours_24_7, "hours": r.hours,
                         "languages": r.languages, "cost": r.cost, "link": r.link}
        return {"resources": [row(r) for r in usable],
                "emergency_number": info.emergency_number if info.criminalized == "no" else None,
                # Abuse: the emergency number is shown even where suicide attempts are criminalized
                # (asking for help against someone else carries no legal risk for the caller).
                "abuse": {"resources": [row(r) for r in getattr(info, "abuse_resources", [])],
                          "emergency_number": info.emergency_number}}

    def get_resources(self, jurisdiction: Optional[str], language: Optional[str]) -> dict:
        if jurisdiction is not None and not JURIS_RE.match(jurisdiction):
            raise ApiError(400, "bad_jurisdiction")
        if language is not None and not LOCALE_RE.match(language):
            raise ApiError(400, "bad_locale")
        return self.resources_payload(jurisdiction, language)

    # ---------------------------------------------------------- sessions
    def create_session(self, body: dict) -> dict:
        consent = body.get("consent") or {}
        if consent.get("accepted") is not True or not consent.get("version"):
            raise ApiError(400, "consent_required")
        locale = self._locale(body.get("locale"), "en")
        juris = body.get("jurisdiction")
        if juris is not None and not JURIS_RE.match(juris):
            raise ApiError(400, "bad_jurisdiction")
        token = secrets.token_urlsafe(32)
        state = SessionState(id=secrets.token_hex(8),
                             consent_share_transcript=bool(consent.get("share_transcript", False)))
        state.companion_name = clean_companion_name(body.get("companion_name"))   # unusable -> None
        opening = self._opening(locale, state.companion_name)
        if opening:
            state.history.append(("assistant", opening))   # so the model knows what it already asked
        now = self.clock()
        with self.lock:
            self.sessions[token] = SessionRecord(state, juris, locale, now, now)
            self.by_state[state.id] = token
            self._dirty_tokens.add(token)
        return {"token": token, "expires_in": int(self.ttl), "language_tiers": self.languages.tiers,
                "opening": opening}

    def _opening(self, locale: str, name: Optional[str]) -> Optional[str]:
        """The companion's first message, or None if no approved script. With a name, the
        'named' variant introduces the companion by it; if that variant isn't approved for this
        locale, the default one is used."""
        if name:
            try:
                s = self.scripts.get("chat_opening", locale, "named")
                return s.text.replace("{companion_name}", name).strip()
            except NoApprovedScript:
                pass
        try:
            return self.scripts.get("chat_opening", locale).text.strip()
        except NoApprovedScript:
            return None

    def set_consent(self, token: str, body: dict) -> dict:
        rec = self._session(token)
        rec.state.consent_share_transcript = bool(body.get("share_transcript", False))
        return {"share_transcript": rec.state.consent_share_transcript}

    def delete_session(self, token: str) -> dict:
        rec = self._session(token)
        case = self._case(rec)
        if case:
            if case.assigned_to:
                self._notify(case.assigned_to, {"type": "user_left", "case": case.id})
                self.handoff.close(case.id, case.assigned_to, "user_left_session")
            else:
                case.status, case.closed_at = "closed", self.clock()
            self.case_messages.pop(case.id, None)           # retention rules per jurisdiction: counsel
            self._dirty_cases.add(case.id)
        with self.lock:
            self._drop(token)
        return {"deleted": True}

    # ---------------------------------------------------------- events
    def _emit(self, rec: SessionRecord, type_: str, **kw) -> None:
        rec.seq += 1
        rec.events.append({"seq": rec.seq, "type": type_, **kw})
        tok = self.by_state.get(rec.state.id)
        if tok:
            self._dirty_tokens.add(tok)

    def get_events(self, token: str, after: int = 0) -> dict:
        rec = self._session(token)
        return {"events": [e for e in rec.events if e["seq"] > after], "seq": rec.seq}

    def _notify(self, responder_id: str, item: dict) -> None:
        self.notifications.setdefault(responder_id, deque(maxlen=100)).append(
            {"ts": self.clock(), **item})

    def _script_event(self, rec: SessionRecord, scenario: str) -> None:
        info = self._info(rec.jurisdiction, rec.locale.split("-")[0])
        usable = filter_resources(info.resources, info.criminalized)
        text, ok = self.orch._script(scenario, rec.locale, "default", usable or None)
        ev = {"scenario": scenario, "text": text}
        if not ok or not text:
            ev["resources"] = self.resources_payload(rec.jurisdiction, rec.locale)
        self._emit(rec, "script", **ev)

    def _apply_actions(self, actions) -> None:
        for a in actions or []:
            case = self.handoff.cases.get(a.case_id)
            if a.kind == "user_script" and case:
                tok = self.by_state.get(case.session)
                if tok in self.sessions:
                    self._script_event(self.sessions[tok], a.detail)
            elif a.kind == "offer":
                self._notify(a.detail, {"type": "offer", "case": a.case_id})
            elif a.kind == "release_offer":
                self._notify(a.detail, {"type": "offer_expired", "case": a.case_id})
            elif a.kind == "page_supervisor":
                self.supervisor_alerts.append({"ts": self.clock(), "case": a.case_id, "detail": a.detail})

    def tick(self) -> None:
        """Call every few seconds from a scheduler."""
        with self.lock:
            self._apply_actions(self.handoff.tick())
            for tok in [t for t, r in self.sessions.items() if self.clock() - r.last_seen > self.ttl]:
                self._drop(tok)
            self._purge_closed_cases()
        self.flush()

    # ---------------------------------------------------------- messages
    def _case(self, rec: SessionRecord):
        cid = self.handoff.by_session.get(rec.state.id)
        case = self.handoff.cases.get(cid) if cid else None
        return case if case and case.status != "closed" else None

    def _rate_ok(self, rec: SessionRecord) -> bool:
        now = self.clock()
        while rec.stamps and now - rec.stamps[0] > self.msg_window:
            rec.stamps.popleft()
        if len(rec.stamps) >= self.msg_limit:
            return False
        rec.stamps.append(now)
        return True

    def _reply_dict(self, rec: SessionRecord, reply) -> dict:
        d = {"text": reply.text, "source": reply.source, "mode": reply.mode.value,
             "ui_actions": reply.ui_actions, "tool": reply.tool,
             "needs_offline_card": reply.needs_offline_card}      # NOTE: risk level is never returned
        if reply.needs_offline_card or not reply.text:
            d["resources"] = self.resources_payload(rec.jurisdiction, rec.locale)
        case = self._case(rec)
        d["handoff"] = {"status": case.status} if case else None
        return d

    def post_message(self, token: str, body: dict) -> dict:
        rec = self._session(token)
        text = self._text(body)
        locale = self._locale(body.get("locale"), rec.locale)
        rec.locale = locale
        if "companion_name" in body:                          # unusable names are dropped, not errors
            rec.state.companion_name = clean_companion_name(body["companion_name"])
        if not self._rate_ok(rec):
            raise ApiError(429, "rate_limited", {"resources": self.resources_payload(rec.jurisdiction, locale)})
        lang = self.detector(text, body.get("language") or locale)

        if self.dev_mode and self.dev_clf is not None:
            sim = body.get("dev_simulated_risk")
            self.dev_clf.set(Risk[sim.upper()] if isinstance(sim, str) and sim.upper() in Risk.__members__ else None)
        try:
            case = self._case(rec)
            if case:                                          # human pending or active: relay, no AI reply
                return self._relay_to_human(rec, case, text, lang)
            cmd = body.get("command")
            cmd = cmd if cmd in PLAN_COMMANDS else None
            reply = self.orch.handle(rec.state, text, lang, locale, rec.jurisdiction, cmd)
        finally:
            if self.dev_clf is not None:
                self.dev_clf.set(None)
        with self.lock:
            self._apply_actions(reply.handoff_actions)
        return self._reply_dict(rec, reply)

    def _relay_to_human(self, rec, case, text, lang) -> dict:
        # Still watch for escalation, with the earlier conversation as context: without it, short
        # replies read as uncertain and get bumped up (see chat_orchestrator.risk_context).
        a = self.orch.engine.assess(text, risk_context(rec.state.history), lang, rec.state.tracker)
        with self.lock:
            _, actions = self.handoff.open_case(rec.state.id, a.level, lang.bcp47 or "und",
                                                rec.jurisdiction, [s.reason for s in a.signals],
                                                rec.state.consent_share_transcript)
            self._apply_actions(actions)
        self.case_messages.setdefault(case.id, []).append({"from": "user", "text": text, "ts": self.clock()})
        self._dirty_cases.add(case.id)
        if case.assigned_to:
            self._notify(case.assigned_to, {"type": "user_message", "case": case.id})
        if case.status == "active":                          # a person is talking with them: stay quiet
            return {"text": "", "source": "human_relay", "mode": "human", "ui_actions": [], "tool": None,
                    "needs_offline_card": False, "handoff": {"status": case.status}}
        # Nobody has joined yet: never answer someone waiting for help with silence.
        if a.level >= Risk.HIGH:
            reply = self.orch.crisis_reply(rec.state, a, rec.locale, rec.jurisdiction)
            text_out, source = reply.text, reply.source
        else:
            info = self._info(rec.jurisdiction, lang.bcp47)
            usable = filter_resources(info.resources, info.criminalized)
            text_out, _ = self.orch._script("handoff_hold", rec.locale, "default", usable or None)
            source = "script" if text_out else "none"
        self.orch.audit({"level": a.level.name, "mode": "human_waiting", "source": source,
                         "reasons": [x.reason for x in a.signals], "session": rec.state.id,
                         "clf_confidence": next((round(x.confidence, 2) for x in a.signals
                                                 if x.reason == "clf"), None)})
        d = {"text": text_out, "source": source, "mode": "human", "ui_actions": [], "tool": None,
             "needs_offline_card": not text_out, "handoff": {"status": case.status}}
        if not text_out:
            d["resources"] = self.resources_payload(rec.jurisdiction, rec.locale)
        return d

    # ---------------------------------------------------------- voice (server-side, any browser)
    def capabilities(self) -> dict:
        return {"stt": self.stt is not None, "tts": list(self.tts.languages) if self.tts else [],
                "jurisdictions": list(self.jurisdictions)}

    def transcribe(self, token: str, audio: bytes, locale) -> dict:
        """Audio in, text out. The audio is never stored and the text is never logged; the client
        then sends the text through the normal message path, so every risk check still applies."""
        rec = self._session(token)
        if self.stt is None:
            raise ApiError(503, "stt_unavailable")
        loc = self._locale(locale, rec.locale)
        if not self._rate_ok(rec):
            raise ApiError(429, "rate_limited", {"resources": self.resources_payload(rec.jurisdiction, loc)})
        t0 = time.perf_counter()
        try:
            text = self.stt.transcribe(audio, loc.split("-")[0])
            log.info("transcribed %d KB of audio in %.1fs", len(audio) // 1024, time.perf_counter() - t0)   # sizes and time only
        except Exception:
            log.exception("speech-to-text failed")
            raise ApiError(503, "stt_failed")
        return {"text": text[:MAX_TEXT]}

    def speak(self, token: str, body: dict) -> tuple[bytes, str]:
        """Text in, WAV out, for replies in languages where the browser has no voice."""
        self._session(token)
        text, loc = self._text(body), self._locale(body.get("locale"), "en")
        lang = loc.split("-")[0]
        if self.tts is None or lang not in self.tts.languages:
            raise ApiError(404, "no_server_voice")
        try:
            return self.tts.speak(text, lang), "audio/wav"
        except Exception:
            log.exception("text-to-speech failed")
            raise ApiError(503, "tts_failed")

    # ---------------------------------------------------------- screening (plan entries)
    def screen(self, token: str, body: dict) -> dict:
        rec = self._session(token)
        text = self._text(body)
        locale = self._locale(body.get("locale"), rec.locale)
        lang = self.detector(text, body.get("language") or locale)
        if self.dev_mode and self.dev_clf is not None:
            sim = body.get("dev_simulated_risk")
            self.dev_clf.set(Risk[sim.upper()] if isinstance(sim, str) and sim.upper() in Risk.__members__ else None)
        try:
            result = self.orch.screen(rec.state, text, lang, locale, rec.jurisdiction)
        finally:
            if self.dev_clf is not None:
                self.dev_clf.set(None)
        crisis = None
        if result["crisis"] is not None:
            with self.lock:
                self._apply_actions(result["crisis"].handoff_actions)
            crisis = self._reply_dict(rec, result["crisis"])
        return {"allowed": result["allowed"], "crisis": crisis}

    # ---------------------------------------------------------- plan content (for on-device plan)
    def plan_content(self, locale: str) -> dict:
        locale = self._locale(locale, "en")
        try:
            scripts = {s: self.scripts.get(s, locale).text.strip() for s in PLAN_SCENARIOS}
            scripts["plan_step_professionals.no_resources"] = self.scripts.get(
                "plan_step_professionals", locale, "no_resources").text.strip()
            fr = {k: v for k, v in self.scripts.fragments_for(locale).items() if k.startswith("plan_")}
        except NoApprovedScript:
            raise ApiError(404, "no_approved_plan_content")
        return {"locale": locale, "scripts": scripts, "fragments": fr}

    def consent_text(self, locale: str) -> dict:
        locale = self._locale(locale, "en")
        try:
            return {"locale": locale, "text": self.scripts.get("consent_limits", locale).text.strip()}
        except NoApprovedScript:
            raise ApiError(404, "no_approved_consent_text")

    # ---------------------------------------------------------- responders
    def auth_responder(self, key: Optional[str]) -> str:
        if not key:
            raise ApiError(401, "unauthorized")
        found = None
        for k, rid in self.responder_keys.items():           # compare all keys: no early exit
            if hmac.compare_digest(k.encode(), key.encode()):
                found = rid
        digest = hashlib.sha256(key.encode()).hexdigest().encode()
        for h, rid in self.responder_key_hashes.items():      # production: only hashes are stored
            if hmac.compare_digest(h.encode(), digest):
                found = rid
        if found is None:
            raise ApiError(401, "unauthorized")
        return found

    def _my_case(self, rid: str, case_id: str):
        case = self.handoff.cases.get(case_id)
        if not case or rid not in (case.assigned_to, case.offered_to):
            raise ApiError(404, "case_not_found")
        return case

    def responder_queue(self, rid: str) -> dict:
        r = self.handoff.responders[rid]
        langs = self.handoff.partners[r.partner_id].languages
        mine = [c for c in self.handoff.queue_view()
                if self.handoff.cases[c["case"]].offered_to == rid
                or (c["status"] == "queued" and c["lang"] in langs)]
        active = [{"case": cid} for cid in r.active]
        return {"queue": mine, "active": active, "status": r.status,
                "high_cases_this_shift": r.high_this_shift, "debrief_due": r.debrief_due}

    def responder_notifications(self, rid: str) -> dict:
        q = self.notifications.get(rid, deque())
        items = list(q)
        q.clear()
        return {"notifications": items}

    def responder_case(self, rid: str, case_id: str) -> dict:
        case = self._my_case(rid, case_id)
        view = self.handoff.responder_view(case_id)
        tok = self.by_state.get(case.session)
        history = []
        if case.consent_share_transcript and tok in self.sessions:     # prior AI chat only with consent
            history = [{"role": r, "text": t} for r, t in self.sessions[tok].state.history]
        return {**view, "status": case.status, "history": history,
                "messages": self.case_messages.get(case_id, [])}

    def responder_accept(self, rid: str, case_id: str) -> dict:
        self._my_case(rid, case_id)
        if not self.handoff.accept(case_id, rid):
            raise ApiError(409, "offer_not_valid")
        tok = self.by_state.get(self.handoff.cases[case_id].session)
        if tok in self.sessions:
            self._script_event(self.sessions[tok], "handoff_connected")
        return {"accepted": True}

    def responder_decline(self, rid: str, case_id: str) -> dict:
        self._my_case(rid, case_id)
        with self.lock:
            self._apply_actions(self.handoff.decline(case_id, rid))
        return {"declined": True}

    def responder_close(self, rid: str, case_id: str, body: dict) -> dict:
        case = self._my_case(rid, case_id)
        if case.assigned_to != rid:
            raise ApiError(409, "not_assigned")
        self.handoff.close(case_id, rid, str(body.get("outcome", "closed"))[:100])
        tok = self.by_state.get(case.session)
        if tok in self.sessions:
            self._script_event(self.sessions[tok], "handoff_closed")
        return {"closed": True}

    def responder_message(self, rid: str, case_id: str, body: dict) -> dict:
        case = self._my_case(rid, case_id)
        if case.assigned_to != rid:
            raise ApiError(409, "not_assigned")
        text = self._text(body)
        self.case_messages.setdefault(case_id, []).append({"from": "responder", "text": text, "ts": self.clock()})
        self._dirty_cases.add(case_id)
        tok = self.by_state.get(case.session)
        if tok in self.sessions:
            self._emit(self.sessions[tok], "human_message", text=text)
        return {"sent": True}

    def responder_dispatch(self, rid: str, case_id: str, body: dict) -> dict:
        case = self._my_case(rid, case_id)
        tok = self.by_state.get(case.session)
        juris = self.sessions[tok].jurisdiction if tok in self.sessions else case.jurisdiction
        allowed = self._info(juris, case.language).criminalized == "no"
        ok, why = self.handoff.request_emergency_dispatch(case_id, rid, allowed, str(body.get("reason", "")))
        if not ok:
            raise ApiError(403, "dispatch_not_allowed", {"detail": why})
        return {"requested": True, "detail": why}

    def responder_status(self, rid: str, body: dict) -> dict:
        st = body.get("status")
        r = self.handoff.responders[rid]
        if st not in ("available", "offline") or r.status in ("busy", "break"):
            raise ApiError(409, "status_not_changeable")
        r.status = st
        return {"status": st}