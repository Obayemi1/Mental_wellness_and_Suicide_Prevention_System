"""
Script renderer (v0.1)

Guarantees:
  * In PRODUCTION mode only scripts with status == 'approved' AND a named
    reviewer are served. Drafts are refused (DEV mode serves them, watermarked).
  * Scripts are linted against safe-messaging rules at load time.
  * Resource content comes only from the verified directory (caller passes it in).
  * If no approved script exists for the user's locale, we NEVER substitute
    another language's prose. We fall back to a prose-free, numbers-only card
    built from verified contact values, which are language-neutral.
  * Variant selection respects the jurisdiction's legal profile: where attempts
    are criminalized, partial, or unknown, authority-involving options are
    not offered and the 'no_authority_referral' variant is used.
"""
from __future__ import annotations

import random
import re
from dataclasses import dataclass
from typing import Optional

import yaml  # pip install pyyaml


class NoApprovedScript(Exception):
    pass


@dataclass
class Script:
    id: str
    scenario: str
    variant: str
    locale: str
    status: str
    reviewed_by: list
    required_slots: list
    text: str


@dataclass
class Resource:
    name: str
    contact: str
    hours_24_7: bool = False
    hours: Optional[str] = None
    languages: Optional[list] = None
    cost: Optional[str] = None
    may_involve_authorities: Optional[bool] = None   # None = unknown
    is_emergency_number: bool = False
    link: Optional[str] = None                       # e.g. sms:85258?body=SHOUT; default is a tel: link


# ----------------------------------------------------------------------
# Lint: English rules as an example. Each locale needs native-clinician
# review; this catches regressions, it does not replace review.
# ----------------------------------------------------------------------
LINT_RULES_EN = [
    (r"\bconfidential\b|\bno one will (ever )?know\b|\bwon'?t (tell|report|contact)\b|\bwill (call|contact|notify) (the )?(police|authorities)\b",
     "makes a categorical claim about confidentiality or authority involvement"),
    (r"\bmakes sense\b.*\b(die|end (your|it))\b|\b(understandable|reasonable)\b.*\b(die|suicid)",
     "validates a wish to die"),
    (r"\bice cube|rubber band|cold water|snap\b", "pain/shock substitution technique"),
    (r"\bI'?m (a )?(human|real person|your therapist)\b", "implies human identity or clinical role"),
    (r"\bit'?s your (choice|decision) to\b.*\b(die|end)", "frames suicide as a choice to respect"),
]
HIGH_RISK_SCENARIOS = {"crisis_handoff"}


def lint(script: Script) -> list[str]:
    problems = []
    if script.locale.split("-")[0] == "en":
        for pattern, why in LINT_RULES_EN:
            if re.search(pattern, script.text, re.IGNORECASE | re.DOTALL):
                problems.append(why)
    if script.scenario in HIGH_RISK_SCENARIOS and script.text.count("?") > 0:
        problems.append("probing question in HIGH/IMMINENT script (one clear action only)")
    declared = set(re.findall(r"\{(\w+)\}", script.text))
    missing = declared - set(script.required_slots)
    if missing:
        problems.append(f"slots used but not declared: {sorted(missing)}")
    return problems


# ----------------------------------------------------------------------
class ScriptLibrary:
    def __init__(self, path: str, mode: str = "production"):
        assert mode in ("production", "dev")
        self.mode = mode
        self.choose = random.choice          # tests replace this to get repeatable lines
        raw = yaml.safe_load(open(path, encoding="utf-8"))
        self.fragments = raw["fragments"]
        self.scripts = [Script(**s) for s in raw["scripts"]]
        failures = {s.id: lint(s) for s in self.scripts if lint(s)}
        if failures:
            raise ValueError(f"Script lint failures: {failures}")

    def _eligible(self, s: Script) -> bool:
        if self.mode == "dev":
            return True
        return s.status == "approved" and bool(s.reviewed_by)

    def get(self, scenario: str, locale: str, variant: str = "default") -> Script:
        base = locale.split("-")[0]
        for loc in (locale, base):                    # exact locale, then base language
            for s in self.scripts:
                if (s.scenario, s.variant, s.locale) == (scenario, variant, loc) and self._eligible(s):
                    return s
        raise NoApprovedScript(f"{scenario}/{variant}/{locale}")

    def pick(self, scenario: str, locale: str) -> Optional[str]:
        """The text of one eligible script of this scenario, any variant, chosen at random (exact
        locale first, then the base language), or None. Used for lines that may vary per visit."""
        base = locale.split("-")[0]
        for loc in (locale, base):
            texts = [s.text.strip() for s in self.scripts
                     if s.scenario == scenario and s.locale == loc and self._eligible(s)]
            if texts:
                return self.choose(texts)
        return None

    def fragments_for(self, locale: str) -> dict:
        fr = self.fragments.get(locale) or self.fragments.get(locale.split("-")[0])
        if fr is None:
            raise NoApprovedScript(f"fragments/{locale}")
        return fr

    # ---- composing slots -------------------------------------------------
    def resources_block(self, resources: list[Resource], locale: str) -> str:
        fr = self.fragments.get(locale) or self.fragments.get(locale.split("-")[0])
        if fr is None:
            raise NoApprovedScript(f"fragments/{locale}")
        lines = []
        for r in resources:
            avail = fr["availability_24_7"] if r.hours_24_7 else (
                fr["availability_hours"].format(hours=r.hours) if r.hours else "")
            line = fr["resource_line"].format(name=r.name, contact=r.contact, availability=avail)
            if r.languages and fr.get("language_note"):
                line += fr["language_note"].format(languages=", ".join(r.languages))
            if r.cost:
                line += fr["cost_note"].format(cost=r.cost[:1].upper() + r.cost[1:])
            lines.append("- " + line)
        return "\n".join(lines)

    def render(self, scenario: str, locale: str, variant: str = "default",
               resources: Optional[list[Resource]] = None,
               emergency_number: Optional[str] = None) -> str:
        s = self.get(scenario, locale, variant)
        slots = {}
        if "resources_block" in s.required_slots:
            if not resources:
                raise NoApprovedScript("resources required but none verified")
            slots["resources_block"] = self.resources_block(resources, s.locale)
        if "emergency_number" in s.required_slots:
            if not emergency_number:
                raise NoApprovedScript("emergency number required but not verified")
            slots["emergency_number"] = emergency_number
        text = re.sub(r"\{(\w+)\}", lambda m: slots[m.group(1)], s.text).strip()
        if self.mode == "dev":
            text = "[DRAFT: NOT CLINICALLY APPROVED]\n" + text
        return text


# ----------------------------------------------------------------------
# Selection helpers
# ----------------------------------------------------------------------
def choose_crisis_variant(criminalized: str, have_resources: bool) -> str:
    """criminalized in {'yes','no','partial','unknown'} from legal_profiles."""
    if not have_resources:
        return "no_resources"
    return "default" if criminalized == "no" else "no_authority_referral"


def filter_resources(resources: list[Resource], criminalized: str) -> list[Resource]:
    """Where attempts are criminalized/partial/unknown, drop anything that may
    involve authorities (including unknown), plus general emergency numbers."""
    if criminalized == "no":
        return resources
    return [r for r in resources
            if r.may_involve_authorities is False and not r.is_emergency_number]


def numbers_only_card(resources: list[Resource]) -> str:
    """Last-resort fallback when no approved script exists for the user's locale.
    No prose in any language: just verified contact values."""
    return "\n".join(f"{r.name} \u2014 {r.contact}" for r in resources)