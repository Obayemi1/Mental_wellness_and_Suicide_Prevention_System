"""
Human handoff manager (v0.1)

Principles:
  * A user in HIGH/IMMINENT risk is never left waiting silently: the system
    escalates, widens the responder pool, then tells the user honestly and
    gives direct resources, while still trying to connect them.
  * One case per session (deduplicated); risk only ever escalates the case.
  * Routing respects language, jurisdiction, partner agreement and responder
    wellbeing limits.
  * Emergency dispatch is never automatic; it requires a human responder and
    a legal profile that allows it.
  * Responders see minimum necessary context; transcripts only with consent.
  * Everything is appended to an audit log.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, Optional

import yaml  # pip install pyyaml

from risk_pipeline import Risk


# ---------------------------------------------------------------- models
@dataclass
class Partner:
    id: str
    languages: dict[str, str]                 # bcp47 base -> 'native_staff' | 'interpreter'
    jurisdictions: set[str] = field(default_factory=set)   # empty = any
    accepts_min_level: Risk = Risk.MODERATE
    agreement_id: str = ""


@dataclass
class Responder:
    id: str
    partner_id: str
    shift_end: float
    status: str = "available"                 # available | busy | break | offline
    active: set[str] = field(default_factory=set)
    high_this_shift: int = 0
    break_until: float = 0.0
    last_assigned: float = 0.0
    debrief_due: bool = False


@dataclass
class Case:
    id: str
    session: str                              # pseudonymous session id
    level: Risk
    language: str
    jurisdiction: Optional[str]
    reasons: list[str]
    consent_share_transcript: bool
    created_at: float
    status: str = "queued"                    # queued | offered | active | closed
    offered_to: Optional[str] = None
    offered_at: float = 0.0
    assigned_to: Optional[str] = None
    declined: set[str] = field(default_factory=set)
    offers_made: int = 0
    widen: int = 0                            # 0 = native staff only, 1 = interpreters ok
    supervisor_paged: bool = False
    user_told_unavailable: bool = False
    supervisor_override_cap: bool = False
    max_level: Risk = Risk.NONE
    closed_at: float = 0.0                    # for retention: messages are purged a set time after closing


@dataclass
class Action:
    kind: str       # offer | page_supervisor | user_script | widen | release_offer
    case_id: str
    detail: str = ""


# --------------------------------------------------------------- manager
class HandoffManager:
    def __init__(self, policy_path: str, partners: list[Partner],
                 responders: list[Responder], clock: Callable[[], float] = time.time):
        self.policy = yaml.safe_load(open(policy_path, encoding="utf-8"))
        self.partners = {p.id: p for p in partners}
        self.responders = {r.id: r for r in responders}
        self.cases: dict[str, Case] = {}
        self.by_session: dict[str, str] = {}
        self.audit: list[dict] = []
        self.clock = clock
        self._n = 0

    # ---- audit
    def _log(self, event: str, case: Optional[Case] = None, **kw):
        self.audit.append({"ts": self.clock(), "event": event,
                           "case": case.id if case else None, **kw})

    # ---- case lifecycle
    def open_case(self, session: str, level: Risk, language: str,
                  jurisdiction: Optional[str], reasons: list[str],
                  consent_share_transcript: bool) -> tuple[Case, list[Action]]:
        base = language.split("-")[0]
        if session in self.by_session:                       # dedupe: one case per session
            case = self.cases[self.by_session[session]]
            if case.status != "closed":
                if level > case.level:
                    case.level = level                       # escalate only upward
                    self._log("case_escalated", case, level=level.name)
                case.max_level = max(case.max_level, level)
                return case, []
        self._n += 1
        case = Case(f"C{self._n:05d}", session, level, base, jurisdiction,
                    reasons, consent_share_transcript, self.clock(), max_level=level)
        self.cases[case.id] = case
        self.by_session[session] = case.id
        self._log("case_opened", case, level=level.name, lang=base)

        actions: list[Action] = []
        if not self._candidates(case, widen=0) and not self._candidates(case, widen=1):
            case.user_told_unavailable = True
            actions.append(Action("user_script", case.id, "handoff_unavailable"))
            self._log("no_responder_any_pool", case)
        else:
            actions.append(Action("user_script", case.id, "handoff_waiting"))
        actions += self._try_offer(case)
        return case, actions

    def _sla(self, case: Case) -> dict:
        return self.policy["sla"][case.level.name if case.level >= Risk.MODERATE else "MODERATE"]

    # ---- routing
    def _candidates(self, case: Case, widen: int) -> list[Responder]:
        now = self.clock()
        wb = self.policy["wellbeing"]
        scored = []
        for r in self.responders.values():
            if r.status != "available" or r.shift_end <= now or r.id in case.declined:
                continue
            if (case.level >= Risk.HIGH and r.high_this_shift >= wb["max_high_cases_per_shift"]
                    and not case.supervisor_override_cap):
                continue
            p = self.partners[r.partner_id]
            if case.level < p.accepts_min_level:
                continue
            if p.jurisdictions and case.jurisdiction and case.jurisdiction not in p.jurisdictions:
                continue
            support = p.languages.get(case.language)
            if support is None or (widen == 0 and support != "native_staff"):
                continue
            scored.append(((0 if support == "native_staff" else 1, len(r.active), r.last_assigned), r))
        return [r for _, r in sorted(scored, key=lambda x: x[0])]

    def _try_offer(self, case: Case) -> list[Action]:
        if case.status != "queued":
            return []
        if case.offers_made >= self.policy["escalation"]["max_offers_per_case"]:
            return []
        cands = self._candidates(case, case.widen)
        if not cands:
            return []
        r = cands[0]
        case.status, case.offered_to, case.offered_at = "offered", r.id, self.clock()
        case.offers_made += 1
        r.last_assigned = self.clock()
        self._log("offered", case, responder=r.id)
        return [Action("offer", case.id, r.id)]

    def accept(self, case_id: str, responder_id: str) -> bool:
        case, r = self.cases[case_id], self.responders[responder_id]
        if case.status != "offered" or case.offered_to != responder_id:
            return False
        case.status, case.assigned_to = "active", responder_id
        r.active.add(case_id)
        r.status = "busy"
        self._log("accepted", case, responder=responder_id,
                  wait_s=round(self.clock() - case.created_at, 1))
        return True

    def decline(self, case_id: str, responder_id: str) -> list[Action]:
        case = self.cases[case_id]
        if case.offered_to == responder_id and case.status == "offered":
            case.declined.add(responder_id)
            case.status, case.offered_to = "queued", None
            self._log("declined", case, responder=responder_id)
            return self._try_offer(case)
        return []

    def close(self, case_id: str, responder_id: str, outcome: str) -> None:
        case, r = self.cases[case_id], self.responders[responder_id]
        case.status, case.closed_at = "closed", self.clock()
        r.active.discard(case_id)
        wb = self.policy["wellbeing"]
        now = self.clock()
        r.status = "available"
        if case.max_level >= Risk.HIGH:
            r.high_this_shift += 1
            mins = (wb["mandatory_break_minutes_after_imminent"] if case.max_level == Risk.IMMINENT
                    else wb["mandatory_break_minutes_after_high"])
            r.status, r.break_until = "break", now + mins * 60
            r.debrief_due = r.debrief_due or (
                case.max_level == Risk.IMMINENT and wb["debrief_required_after_imminent"])
        self._log("closed", case, responder=responder_id, outcome=outcome)

    # ---- time-driven escalation. Call every few seconds.
    def tick(self) -> list[Action]:
        now, esc, actions = self.clock(), self.policy["escalation"], []
        for r in self.responders.values():                    # end of mandatory break
            if r.status == "break" and now >= r.break_until:
                r.status = "available"
        for case in list(self.cases.values()):
            if case.status == "closed":
                continue
            sla = self._sla(case)
            # offer timed out -> release and try the next responder
            if case.status == "offered" and now - case.offered_at > sla["offer_ack_seconds"]:
                case.declined.add(case.offered_to)
                self._log("offer_timeout", case, responder=case.offered_to)
                actions.append(Action("release_offer", case.id, case.offered_to))
                case.status, case.offered_to = "queued", None
            if case.status == "queued":
                actions += self._try_offer(case)
            if case.status == "active":
                continue
            waited, limit = now - case.created_at, sla["first_contact_seconds"]
            if waited >= limit * esc["page_supervisor_at_fraction_of_sla"] and not case.supervisor_paged:
                case.supervisor_paged = True
                actions.append(Action("page_supervisor", case.id, f"waited {int(waited)}s"))
                self._log("supervisor_paged", case)
            if waited >= limit * esc["widen_to_interpreter_at_fraction"] and case.widen == 0:
                case.widen = 1                                # keep declined/timed-out responders excluded
                actions.append(Action("widen", case.id, "interpreter-supported responders"))
                self._log("widened_pool", case)
                if case.status == "queued":
                    actions += self._try_offer(case)
            if waited >= limit * esc["tell_user_unavailable_at_fraction"] and not case.user_told_unavailable:
                case.user_told_unavailable = True             # honest message + direct resources;
                actions.append(Action("user_script", case.id, "handoff_unavailable"))   # case stays open
                self._log("user_told_unavailable", case)
        return actions

    # ---- responder-facing views
    def queue_view(self) -> list[dict]:
        now = self.clock()
        open_cases = [c for c in self.cases.values() if c.status in ("queued", "offered")]
        open_cases.sort(key=lambda c: (-c.level, c.created_at))
        return [{"case": c.id, "level": c.level.name, "lang": c.language,
                 "waiting_s": int(now - c.created_at), "status": c.status,
                 "supervisor_paged": c.supervisor_paged} for c in open_cases]

    def responder_view(self, case_id: str) -> dict:
        c = self.cases[case_id]
        view = {"session": c.session, "risk_level": c.level.name,
                "language": c.language, "reason_codes": c.reasons}
        if c.consent_share_transcript and self.policy["context_sharing"]["share_transcript_requires_consent"]:
            view["transcript_available"] = True
        return view

    # ---- emergency dispatch guardrail
    def request_emergency_dispatch(self, case_id: str, responder_id: str,
                                   legal_auto_escalation_allowed: bool, reason: str) -> tuple[bool, str]:
        case = self.cases[case_id]
        if case.assigned_to != responder_id:
            return False, "only the assigned responder may request dispatch"
        if not reason.strip():
            return False, "reason required"
        if not legal_auto_escalation_allowed:
            self._log("dispatch_blocked_by_legal_profile", case, responder=responder_id)
            return False, "blocked: jurisdiction legal profile does not allow contacting authorities"
        self._log("dispatch_requested", case, responder=responder_id, reason=reason)
        return True, "dispatch requested; follow partner protocol"