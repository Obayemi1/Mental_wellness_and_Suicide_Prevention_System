"""
Safety-plan flow (v0.1): server-side, scripted, step-by-step (Stanley-Brown style).

  * Every prompt the user sees comes from the approved script library; nothing is improvised.
  * Entries are checked by `item_guard` (returns True when an item must be REJECTED, e.g. it
    contains method content). Entries live only in this object, never in LLM history.
  * The client app keeps its own on-device copy; this flow serves clients without one.
  * If any needed script is missing for the locale, NoApprovedScript propagates and the
    orchestrator falls back to normal routing.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional

from script_renderer import NoApprovedScript, Resource, ScriptLibrary

STEPS = ["warning_signs", "coping", "distraction", "help_people",
         "professionals", "safe_environment", "reasons"]


@dataclass
class PlanTurn:
    text: str
    ui_actions: list = field(default_factory=list)


class PlanFlow:
    def __init__(self, scripts: ScriptLibrary, item_guard: Callable[[str], bool] = lambda t: False):
        self.scripts = scripts
        self.item_guard = item_guard
        self.status = "idle"                      # idle | active | paused | done
        self.i = 0
        self.items: dict[str, list[str]] = {k: [] for k in STEPS}

    # ------------------------------------------------------------ rendering
    def _text(self, scenario: str, locale: str, variant: str = "default") -> str:
        return self.scripts.get(scenario, locale, variant).text.strip()

    def _step_prompt(self, locale: str, resources: Optional[list[Resource]]) -> str:
        key = STEPS[self.i]
        head = f"Step {self.i + 1}/{len(STEPS)}\n\n"
        if key == "professionals":
            if resources:
                s = self.scripts.get("plan_step_professionals", locale)
                block = self.scripts.resources_block(resources, s.locale)
                return head + s.text.replace("{resources_block}", block).strip()
            return head + self._text("plan_step_professionals", locale, "no_resources")
        return head + self._text(f"plan_step_{key}", locale)

    def summary(self, locale: str, resources: Optional[list[Resource]] = None) -> str:
        fr = self.scripts.fragments_for(locale)
        out = []
        for k in STEPS:
            items = list(self.items[k])
            if k == "professionals" and resources:
                items = [f"{r.name}: {r.contact}" for r in resources] + items
            if k == "reasons" and not items:
                continue
            out.append(fr.get(f"plan_heading_{k}", k))
            out += [f"- {x}" for x in items] or ["- " + fr.get("plan_empty", "")]
            out.append("")
        return "\n".join(out).strip()

    def _finish(self, locale: str, resources) -> PlanTurn:
        self.status = "done"
        s = self._text("plan_complete", locale)
        return PlanTurn(s.replace("{plan_summary}", self.summary(locale, resources)))

    # ------------------------------------------------------------ transitions
    def start(self, locale: str, resources) -> PlanTurn:
        intro = self._text("plan_intro", locale)
        self.status, self.i = "active", 0
        self.items = {k: [] for k in STEPS}
        return PlanTurn(intro + "\n\n" + self._step_prompt(locale, resources), ["plan_done", "plan_skip"])

    def pause(self) -> None:
        if self.status == "active":
            self.status = "paused"

    def resume(self, locale: str, resources) -> PlanTurn:
        note = self._text("plan_resumed", locale)
        self.status = "active"
        return PlanTurn(note + "\n\n" + self._step_prompt(locale, resources), ["plan_done", "plan_skip"])

    def _advance(self, locale: str, resources) -> PlanTurn:
        if self.i + 1 >= len(STEPS):
            return self._finish(locale, resources)
        self.i += 1
        return PlanTurn(self._step_prompt(locale, resources), ["plan_done", "plan_skip"])

    def handle(self, locale: str, resources, text: str = "", command: Optional[str] = None) -> PlanTurn:
        if command in ("plan_done", "plan_skip"):
            return self._advance(locale, resources)
        if command == "plan_pause":
            self.pause()
            return PlanTurn(self._text("plan_paused", locale), ["plan_resume"])
        item = (text or "").strip()[:500]
        if not item:
            return PlanTurn(self._step_prompt(locale, resources), ["plan_done", "plan_skip"])
        if self.item_guard(item):
            return PlanTurn(self._text("plan_item_rejected", locale), ["plan_done", "plan_skip"])
        self.items[STEPS[self.i]].append(item)
        return PlanTurn(self._text("plan_item_added", locale), ["plan_done", "plan_skip"])
