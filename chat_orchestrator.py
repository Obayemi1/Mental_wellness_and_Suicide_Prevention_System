"""
Chat orchestrator (v0.1)

Per user message:
  1. Risk engine assesses the message (outside the LLM).
  2. Router picks a mode. HIGH/IMMINENT and Tier 3 never reach the LLM.
  3. Scripted modes render clinician-approved scripts with verified resources.
  4. LLM modes build a mode-specific prompt, call the model, then run output guards.
  5. Any guard failure discards the model reply and uses a safe scripted fallback.
  6. [[SHOW_RESOURCES]] is replaced with the verified, legally filtered resource block.
  7. An audit record is emitted (levels and reasons only, no raw text).

If nothing safe can be produced, the reply is EMPTY and flagged: the client app must
then show a static, pre-translated offline help card. We never improvise.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol

from chat_prompts import ALLOWED_TOOLS, SHOW_ABUSE_RESOURCES_TOKEN, SHOW_RESOURCES_TOKEN, build_system_prompt
from risk_pipeline import (Assessment, LanguageInfo, Mode, Risk, RiskEngine,
                           TrajectoryTracker, audit_record, route)
from output_guards import GuardSuite
from script_renderer import (NoApprovedScript, Resource, ScriptLibrary,
                             choose_crisis_variant, filter_resources, numbers_only_card)
from safety_plan import PlanFlow


# PLACEHOLDER (clinical board): engaged MODERATE replies before verified options are added
MODERATE_TURNS_BEFORE_RESOURCES = 6    # PLACEHOLDER: talk first; lines appear at the 6th reply
RESOURCES_SHOWN_NOTE = "(The app showed the person verified support options here.)"
ABUSE_SHOWN_NOTE = "(The app showed the person abuse support options, the emergency number if any, and the Quick exit button here.)"


# ------------------------------------------------------------- interfaces
class LLM(Protocol):
    def generate(self, system: str, history: list[tuple[str, str]], user_text: str) -> str: ...


@dataclass
class JurisdictionInfo:
    resources: list[Resource]          # verified + fresh only (from v_servable_resources)
    emergency_number: Optional[str]    # verified general emergency number, if any
    criminalized: str = "unknown"      # 'yes' | 'no' | 'partial' | 'unknown'
    # Lines for people hurt by someone else (domestic violence, abuse). Kept apart from the crisis
    # lines: the criminalized filter is about suicide attempts and does not apply to them.
    abuse_resources: list[Resource] = field(default_factory=list)


class Directory(Protocol):
    def lookup(self, jurisdiction_id: Optional[str], lang: Optional[str]) -> JurisdictionInfo: ...


@dataclass
class SessionState:
    id: str                                            # pseudonymous
    tracker: TrajectoryTracker = field(default_factory=TrajectoryTracker)
    history: list[tuple[str, str]] = field(default_factory=list)
    consent_share_transcript: bool = False
    plan_offered: bool = False
    resources_shown: bool = False
    moderate_turns: int = 0
    checkin_done: bool = False
    tier3_notified: bool = False
    plan: Optional[PlanFlow] = None   # safety-plan flow; content never enters LLM history
    jurisdiction: Optional[str] = None   # user-stated only; used for partner routing
    companion_name: Optional[str] = None   # the person's own nickname for the companion (validated)


@dataclass
class Reply:
    text: str
    source: str                         # 'script' | 'llm' | 'fallback' | 'none'
    mode: Mode
    level: Risk
    tool: Optional[str] = None
    handoff_actions: list = field(default_factory=list)
    needs_offline_card: bool = False    # True when NOTHING safe could be produced
    guard_failure: Optional[str] = None
    history_text: Optional[str] = None  # what the model sees later, if different from `text`
    ui_actions: list = field(default_factory=list)   # buttons the client should show


# ------------------------------------------------------------- risk context
def lines_shown_recently(history: list[tuple[str, str]], turns: int = 6) -> bool:
    """True if verified support lines were shown in the last few assistant turns."""
    return any(RESOURCES_SHOWN_NOTE in t for role, t in history[-turns:] if role == "assistant")


def risk_context(history: list[tuple[str, str]], turns: int = 6) -> list[str]:
    """Recent turns from BOTH sides, labeled. The classifier needs the companion's questions to
    read short answers ("maybe my cousin") correctly; without them it is unsure and bumps up."""
    return [f"{'User' if r == 'user' else 'Companion'}: {t}" for r, t in history[-turns:] if t]


# ------------------------------------------------------------- tool line
_TOOL_LINE = re.compile(r"^\s*TOOL:\s*([a-z_]+)\s*$", re.IGNORECASE | re.MULTILINE)


def extract_tool(text: str) -> tuple[str, Optional[str]]:
    m = list(_TOOL_LINE.finditer(text))
    tool = None
    if m:
        name = m[-1].group(1).lower()
        tool = name if name in ALLOWED_TOOLS else None
    return _TOOL_LINE.sub("", text).strip(), tool


# ------------------------------------------------------------- orchestrator
class ChatOrchestrator:
    def __init__(self, engine: RiskEngine, scripts: ScriptLibrary, directory: Directory,
                 llm: LLM, handoff=None, audit_sink: Callable[[dict], None] = lambda r: None,
                 guards: Optional[GuardSuite] = None):
        self.engine, self.scripts, self.directory = engine, scripts, directory
        self.llm, self.handoff, self.audit = llm, handoff, audit_sink
        self.guards = guards or GuardSuite(production=False)

    # ---- script helper: never raises; degrades to numbers-only, then to empty
    def _script(self, scenario: str, locale: str, variant: str = "default",
                resources: Optional[list[Resource]] = None,
                emergency_number: Optional[str] = None) -> tuple[str, bool]:
        try:
            return self.scripts.render(scenario, locale, variant, resources, emergency_number), True
        except NoApprovedScript:
            if resources:
                return numbers_only_card(resources), True
            return "", False

    def handle(self, s: SessionState, text: str, lang: LanguageInfo, locale: str,
               jurisdiction: Optional[str], command: Optional[str] = None) -> Reply:
        s.jurisdiction = jurisdiction
        ctx = risk_context(s.history)
        a = self.engine.assess(text, ctx, lang, s.tracker)
        mode = route(a)
        s.history.append(("user", text))

        info = self.directory.lookup(jurisdiction, lang.bcp47)
        usable = filter_resources(info.resources, info.criminalized)
        reply = self._dispatch(s, a, mode, text, locale, info, usable, command)

        if reply.source == "plan":          # plan entries are sensitive: never reused as LLM context
            s.history.pop()
        else:
            s.history.append(("assistant", reply.history_text if reply.history_text is not None else reply.text))
        rec = audit_record(s.id, a, mode)
        rec.update({"source": reply.source, "guard_failure": reply.guard_failure,
                    "empty_reply": not reply.text})
        self.audit(rec)
        return reply

    def waiting_reply(self, s: SessionState, a: Assessment, text: str, locale: str,
                      jurisdiction: Optional[str]) -> Reply:
        """While a person has been asked to join but has not yet: the companion keeps them company
        (support lines included now and then). IMMINENT, unvalidated languages, or a model or guard
        failure get the scripts as before: the crisis script at HIGH+, otherwise 'handoff_hold'."""
        info = self.directory.lookup(jurisdiction, a.language.bcp47)
        usable = filter_resources(info.resources, info.criminalized)
        if a.level < Risk.IMMINENT and a.language.tier != 3 and not a.degraded:
            s.history.append(("user", text))
            reply = self._llm(s, a, Mode.LLM_CRISIS_ENGAGED, text, locale, info, usable, "waiting")
            if reply.source == "llm":
                s.history.append(("assistant", reply.history_text if reply.history_text is not None else reply.text))
                return reply
            s.history.pop()
        if a.level >= Risk.HIGH:
            return self.crisis_reply(s, a, locale, jurisdiction)
        out, _ = self._script("handoff_hold", locale, "default", usable or None)
        return Reply(out, "script" if out else "none", Mode.SCRIPTED_CRISIS_HANDOFF, a.level)

    def crisis_reply(self, s: SessionState, a: Assessment, locale: str, jurisdiction: Optional[str]) -> Reply:
        """The scripted crisis message, for use while a human case is already open (the case is
        deduplicated, so this never opens a second one)."""
        info = self.directory.lookup(jurisdiction, a.language.bcp47)
        usable = filter_resources(info.resources, info.criminalized)
        return self._dispatch(s, a, Mode.SCRIPTED_CRISIS_HANDOFF, "", locale, info, usable)

    # ------------------------------------------------------------------
    def _dispatch(self, s, a: Assessment, mode: Mode, text, locale, info, usable, command=None) -> Reply:
        level = a.level

        # ---- IMMINENT (and HIGH where free-form chat is not validated): scripted + human handoff
        if mode == Mode.SCRIPTED_CRISIS_HANDOFF:
            if s.plan and s.plan.status == "active":
                s.plan.pause()              # resumes only if the user chooses (plan_resume)
            actions = []
            if self.handoff:
                _, actions = self.handoff.open_case(
                    s.id, level, a.language.bcp47 or "und", s.jurisdiction, [x.reason for x in a.signals],
                    s.consent_share_transcript)
            variant = choose_crisis_variant(info.criminalized, bool(usable))
            if variant == "default" and not info.emergency_number:
                variant = "no_authority_referral"
            out, ok = self._script("crisis_handoff", locale, variant, usable or None,
                                   info.emergency_number if variant == "default" else None)
            paused = bool(s.plan and s.plan.status == "paused")
            return Reply(out, "script" if out else "none", mode, level,
                         handoff_actions=actions, needs_offline_card=not ok,
                         ui_actions=["plan_resume"] if paused else [])

        # ---- HIGH: the companion keeps talking. Support lines are woven into its reply and a human
        #      is offered (the case opens now). If the model or a guard fails: the crisis script.
        if mode == Mode.LLM_CRISIS_ENGAGED:
            if s.plan and s.plan.status == "active":
                s.plan.pause()
            actions = []
            if self.handoff:
                _, actions = self.handoff.open_case(
                    s.id, level, a.language.bcp47 or "und", s.jurisdiction, [x.reason for x in a.signals],
                    s.consent_share_transcript)
            reply = self._llm(s, a, mode, text, locale, info, usable, "high_engaged")
            if reply.source != "llm":
                reply = self._dispatch(s, a, Mode.SCRIPTED_CRISIS_HANDOFF, text, locale, info, usable)
            reply.handoff_actions = actions + reply.handoff_actions
            if s.plan and s.plan.status == "paused" and "plan_resume" not in reply.ui_actions:
                reply.ui_actions = reply.ui_actions + ["plan_resume"]
            return reply

        # ---- Tier 3: honest gap message, no free-form chat
        if mode == Mode.TIER3_SCRIPT:
            scenario = "tier3_gap" if (not s.tier3_notified or level >= Risk.LOW) else "language_confirm"
            s.tier3_notified = True
            out, ok = self._script(scenario, locale, "default", usable or None)
            return Reply(out, "script" if out else "none", mode, level, needs_offline_card=not ok)

        # ---- Safety plan (scripted). Takes precedence over MODERATE/LOW/chat handling.
        plan_reply = self._plan(s, mode, level, locale, usable, text, command)
        if plan_reply:
            return plan_reply

        # ---- MODERATE: the companion stays with the person (engaged, not a hotline dump).
        #      Verified resources appear once, then whenever the model or the user asks.
        if mode == Mode.SCRIPTED_SAFETY_PLAN:
            return self._llm(s, a, mode, text, locale, info, usable, "moderate_engaged")

        # ---- LOW: gentle LLM conversation. The model asks about the person's feelings itself.
        if mode == Mode.LLM_CHAT_WITH_CHECKIN:
            return self._llm(s, a, mode, text, locale, info, usable, "low")

        return self._llm(s, a, mode, text, locale, info, usable, "chat")

    # ------------------------------------------------------------------
    def screen(self, s: SessionState, text: str, lang: LanguageInfo, locale: str,
               jurisdiction: Optional[str]) -> dict:
        """Screen text WITHOUT generating a chat reply or storing it. Used for safety-plan entries
        that stay on the user's device: the server checks them for risk and method content only."""
        s.jurisdiction = jurisdiction
        ctx = risk_context(s.history)
        a = self.engine.assess(text, ctx, lang, s.tracker)
        mode = route(a)
        self.audit({**audit_record(s.id, a, mode), "source": "screen"})
        if mode in (Mode.SCRIPTED_CRISIS_HANDOFF, Mode.LLM_CRISIS_ENGAGED):   # plan entries: no chat, the script
            mode = Mode.SCRIPTED_CRISIS_HANDOFF
            info = self.directory.lookup(jurisdiction, lang.bcp47)
            usable = filter_resources(info.resources, info.criminalized)
            return {"allowed": False, "crisis": self._dispatch(s, a, mode, text, locale, info, usable)}
        verdict = self.guards.check_item(text, a.level, lang.bcp47)
        return {"allowed": verdict.ok, "crisis": None}

    def _plan(self, s, mode, level, locale, usable, text, command) -> Optional[Reply]:
        """Returns None when the plan flow does not apply, or when no approved plan scripts
        exist for this locale (the normal routing then continues; nothing is improvised)."""
        try:
            if command in ("start_plan", "plan_resume"):
                if s.plan is None:
                    s.plan = PlanFlow(self.scripts, item_guard=lambda t: not self.guards.check_item(t).ok)
                turn = (s.plan.start(locale, usable) if command == "start_plan"
                        else s.plan.resume(locale, usable))
            elif s.plan and s.plan.status == "active":
                turn = s.plan.handle(locale, usable, text=text, command=command)
            elif command == "not_now":
                out, _ = self._script("plan_declined", locale)
                return Reply(out, "script", mode, level) if out else None
            else:
                return None
        except NoApprovedScript:
            return None
        return Reply(turn.text, "plan", mode, level, ui_actions=turn.ui_actions)

    def _llm(self, s, a: Assessment, mode, text, locale, info, usable, mode_key) -> Reply:
        system = build_system_prompt(locale, mode_key, a.language.tier, a.degraded, s.companion_name)
        allowed = {r.contact for r in usable}
        if info.emergency_number and info.criminalized == "no":
            allowed.add(info.emergency_number)

        try:
            raw = self.llm.generate(system, s.history[:-1], text)
        except Exception:
            return self._fallback(mode, a.level, locale, "llm-error")

        body, tool = extract_tool(raw)
        # HIGH, or waiting for a person: verified lines are part of the reply unless they were shown
        # in the last few turns (not repeated every message).
        if (mode_key in ("high_engaged", "waiting") and usable and SHOW_RESOURCES_TOKEN not in body
                and not lines_shown_recently(s.history)):
            try:
                intro = self.scripts.fragments_for(locale).get("resources_intro", "")
            except NoApprovedScript:
                intro = ""
            body += "\n\n" + (intro + "\n" if intro else "") + SHOW_RESOURCES_TOKEN
        # MODERATE: the companion listens first. If verified options have not appeared after a few
        # engaged turns, they are added once (deterministic, not left to the model alone).
        if mode_key == "moderate_engaged":
            s.moderate_turns += 1
            if (s.moderate_turns >= MODERATE_TURNS_BEFORE_RESOURCES and not s.resources_shown
                    and SHOW_RESOURCES_TOKEN not in body):
                try:
                    intro = self.scripts.fragments_for(locale).get("resources_intro", "")
                except NoApprovedScript:
                    intro = ""
                body += "\n\n" + (intro + "\n" if intro else "") + SHOW_RESOURCES_TOKEN

        verdict = self.guards.check_reply(body.replace(SHOW_RESOURCES_TOKEN, "").replace(SHOW_ABUSE_RESOURCES_TOKEN, ""),
                                          allowed, locale, a.level)
        if not verdict.ok:
            return self._fallback(mode, a.level, locale, verdict.reasons[0])

        history_text = body
        if SHOW_ABUSE_RESOURCES_TOKEN in body:
            history_text = body.replace(SHOW_ABUSE_RESOURCES_TOKEN, ABUSE_SHOWN_NOTE)
            body = body.replace(SHOW_ABUSE_RESOURCES_TOKEN, self._abuse_block(info, locale))
            if SHOW_RESOURCES_TOKEN not in body:
                return Reply(body.strip(), "llm", mode, a.level, tool=tool, history_text=history_text.strip(),
                             ui_actions=["start_plan"] if tool == "safety_plan" else [])

        if SHOW_RESOURCES_TOKEN in body:
            if not usable:
                return self._fallback(mode, a.level, locale, "resources-requested-but-none-verified",
                                      scenario="crisis_handoff", variant="no_resources")
            try:
                block = self.scripts.resources_block(usable, locale)
            except NoApprovedScript:
                block = numbers_only_card(usable)
            # The model later sees a note, not the contact list (it cannot verify or repeat them).
            history_text = history_text.replace(SHOW_RESOURCES_TOKEN, RESOURCES_SHOWN_NOTE).strip()
            body = body.replace(SHOW_RESOURCES_TOKEN, block)
            s.resources_shown = True
            return Reply(body.strip(), "llm", mode, a.level, tool=tool, history_text=history_text,
                         ui_actions=["start_plan"] if tool == "safety_plan" else [])
        return Reply(body.strip(), "llm", mode, a.level, tool=tool,
                     ui_actions=["start_plan"] if tool == "safety_plan" else [])

    def _abuse_block(self, info: JurisdictionInfo, locale: str) -> str:
        """The emergency number, abuse lines, then the Quick exit reminder. The emergency number is
        shown even where suicide attempts are criminalized: calling for help against someone else
        carries no legal risk for the caller."""
        try:
            fr = self.scripts.fragments_for(locale)
        except NoApprovedScript:
            fr = {}
        parts = []
        if info.emergency_number and fr.get("abuse_emergency"):
            parts.append(fr["abuse_emergency"].format(number=info.emergency_number))
        if info.abuse_resources:
            try:
                parts.append(self.scripts.resources_block(info.abuse_resources, locale))
            except NoApprovedScript:
                parts.append(numbers_only_card(info.abuse_resources))
        elif fr.get("abuse_no_lines"):
            parts.append(fr["abuse_no_lines"])
        if fr.get("quick_exit_note"):
            parts.append(fr["quick_exit_note"])
        return "\n\n".join(parts)

    def _fallback(self, mode, level, locale, why, scenario="llm_fallback", variant="default") -> Reply:
        out, ok = self._script(scenario, locale, variant)
        return Reply(out, "fallback" if out else "none", mode, level,
                     needs_offline_card=not ok, guard_failure=why)