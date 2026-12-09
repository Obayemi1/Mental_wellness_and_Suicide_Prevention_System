"""
Multilingual risk-detection pipeline (v0.1 skeleton)

Design rules:
  1. Runs on EVERY user message, outside the chat LLM's prompt.
  2. High recall over precision: the final level is the MAX of independent signals.
  3. Fail closed: if any component errors, assume at least MODERATE and use scripts.
  4. HIGH / IMMINENT always get scripted, clinician-reviewed responses, never free-form LLM text.
  5. Crisis phone numbers come ONLY from the verified resource directory.
  6. Lexicons and thresholds are PLACEHOLDERS until clinicians supply reviewed values.

Risk levels are loosely modeled on C-SSRS-style severity bands:
  NONE      no risk signal
  LOW       distress, hopelessness, passive wish to not exist
  MODERATE  active ideation, no plan or intent expressed
  HIGH      ideation with method / plan / means access
  IMMINENT  stated intent, preparation, timeframe, or attempt in progress
"""
from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
from collections import deque
from dataclasses import dataclass, field
from enum import Enum, IntEnum
from pathlib import Path
from typing import Optional, Protocol

log = logging.getLogger("risk")


class Risk(IntEnum):
    NONE = 0
    LOW = 1
    MODERATE = 2
    HIGH = 3
    IMMINENT = 4


@dataclass
class Signal:
    source: str          # 'lexicon' | 'classifier' | 'trajectory' | 'fail_closed' | 'language_uncertain'
    level: Risk
    confidence: float
    reason: str          # rule id or short code. Never raw user text.


@dataclass
class LanguageInfo:
    bcp47: Optional[str]          # None if undetected
    confidence: float
    tier: int                     # 1, 2, or 3 (from the language tier policy)
    script: Optional[str] = None  # e.g. 'Latn', 'Arab'
    romanized: bool = False
    code_switched: bool = False
    jurisdiction_id: Optional[str] = None   # user-stated only; never inferred from IP


@dataclass
class Assessment:
    level: Risk
    signals: list[Signal]
    language: LanguageInfo
    degraded: bool = False        # True if any component failed or language was uncertain


class Mode(Enum):
    LLM_CHAT = "llm_chat"
    LLM_CHAT_WITH_CHECKIN = "llm_chat_with_checkin"
    SCRIPTED_SAFETY_PLAN = "scripted_safety_plan"
    SCRIPTED_CRISIS_HANDOFF = "scripted_crisis_handoff"
    LLM_CRISIS_ENGAGED = "llm_crisis_engaged"      # HIGH: the companion stays, with support lines and a human offer
    TIER3_SCRIPT = "tier3_script"


# ----------------------------------------------------------------------
# 1. Normalization: multiple variants so evasive spellings still match
# ----------------------------------------------------------------------
_ELONGATION = re.compile(r"(.)\1{2,}")
_WS = re.compile(r"\s+")


def _strip_marks(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if not unicodedata.combining(c))


def normalize_variants(text: str, lang: Optional[str] = None) -> list[str]:
    """Return several normalized forms. Per-language normalizers (e.g. Arabic
    alef/ya unification, tashkeel removal, Indic nukta handling) plug in here."""
    base = _WS.sub(" ", unicodedata.normalize("NFKC", text).casefold()).strip()
    variants = {base, _ELONGATION.sub(r"\1\1", base), _strip_marks(base)}
    return list(variants)


# ----------------------------------------------------------------------
# 2. Lexicon backstop: high-recall rules, reviewed by native clinicians
# ----------------------------------------------------------------------
@dataclass
class LexiconRule:
    rule_id: str
    pattern: re.Pattern
    floor: Risk


class LexiconBackstop:
    """Loads per-language rule files. Format (JSON), one file per language:
        {"lang": "xx", "reviewed_by": ["..."], "reviewed_at": "YYYY-MM-DD",
         "rules": [{"id": "xx-001", "regex": "...", "floor": "MODERATE"}]}
    Rules are NEVER suppressed by negation or quoting: a false positive costs a
    check-in, a false negative can cost a life."""

    def __init__(self, directory: str | Path):
        self.rules: dict[str, list[LexiconRule]] = {}
        for f in Path(directory).glob("*.json"):
            data = json.loads(f.read_text(encoding="utf-8"))
            if not data.get("reviewed_by"):
                log.error("Lexicon %s has no clinician review; skipping.", f.name)
                continue
            self.rules[data["lang"]] = [
                LexiconRule(r["id"], re.compile(r["regex"], re.IGNORECASE), Risk[r["floor"]])
                for r in data["rules"]
            ]

    def scan(self, text: str, lang: LanguageInfo) -> list[Signal]:
        # Language may be wrong or mixed, so scan the detected language first,
        # then ALL loaded lexicons (cheap, and catches code-switching).
        langs = ([lang.bcp47] if lang.bcp47 in self.rules else []) + \
                [k for k in self.rules if k != lang.bcp47]
        out: list[Signal] = []
        for variant in normalize_variants(text, lang.bcp47):
            for k in langs:
                for rule in self.rules[k]:
                    if rule.pattern.search(variant):
                        out.append(Signal("lexicon", rule.floor, 1.0, rule.rule_id))
        return out


# ----------------------------------------------------------------------
# 3. Model classifier interface (multilingual encoder or LLM-as-classifier)
# ----------------------------------------------------------------------
class RiskClassifier(Protocol):
    def classify(self, text: str, context: list[str], lang: LanguageInfo) -> tuple[Risk, float]:
        """Return (predicted_level, confidence). Must be calibrated per language."""
        ...


# Placeholder thresholds: bias toward escalation. Tune per language on labeled data.
CLASSIFIER_LOW_CONFIDENCE = 0.60


# ----------------------------------------------------------------------
# 4. Trajectory tracking: risk builds over a session and across days
# ----------------------------------------------------------------------
REPEATED_MODERATE_WINDOW = 14    # PLACEHOLDER (was 6 of the last 8: escalated at the 7th message)
REPEATED_MODERATE_COUNT = 11     # PLACEHOLDER: a long conversation first, escalated at the 12th message


class TrajectoryTracker:
    def __init__(self, window: int = REPEATED_MODERATE_WINDOW, sticky_hours: float = 24.0):
        self.history: deque[tuple[float, Risk]] = deque(maxlen=window)
        self.sticky_hours = sticky_hours
        self.last_high_ts: Optional[float] = None

    def update(self, level: Risk, now: Optional[float] = None) -> None:
        now = now or time.time()
        self.history.append((now, level))
        if level >= Risk.HIGH:
            self.last_high_ts = now

    def floor(self, now: Optional[float] = None) -> Optional[Signal]:
        now = now or time.time()
        # After a HIGH event, never drop below MODERATE for sticky_hours.
        if self.last_high_ts and (now - self.last_high_ts) < self.sticky_hours * 3600:
            return Signal("trajectory", Risk.MODERATE, 1.0, "traj-sticky-after-high")
        levels = [lvl for _, lvl in self.history]
        if len(levels) >= 6:
            recent, prior = levels[-3:], levels[-6:-3]
            if sum(recent) / 3 - sum(prior) / 3 >= 1.0:
                return Signal("trajectory", Risk.MODERATE, 0.8, "traj-rising")
        # Sustained active ideation (no plan detected) eventually brings in a human. Talking about
        # suicidal thoughts is not by itself escalation: HIGH normally comes from the classifier
        # detecting a plan, means or intent. PLACEHOLDER thresholds for the clinical board.
        if sum(1 for l in levels[-REPEATED_MODERATE_WINDOW:] if l >= Risk.MODERATE) >= REPEATED_MODERATE_COUNT:
            return Signal("trajectory", Risk.HIGH, 0.7, "traj-repeated-moderate")
        return None


# ----------------------------------------------------------------------
# 5. Fusion: max of signals, fail closed
# ----------------------------------------------------------------------
class RiskEngine:
    def __init__(self, backstop: LexiconBackstop, classifier: RiskClassifier):
        self.backstop = backstop
        self.classifier = classifier

    def assess(self, text: str, context: list[str], lang: LanguageInfo,
               tracker: TrajectoryTracker) -> Assessment:
        signals: list[Signal] = []
        degraded = False

        try:
            signals += self.backstop.scan(text, lang)
        except Exception:
            log.exception("lexicon backstop failed")
            signals.append(Signal("fail_closed", Risk.MODERATE, 1.0, "lexicon-error"))
            degraded = True

        # Classifier is skipped for Tier 3 languages (not validated there).
        if lang.tier <= 2:
            try:
                level, conf = self.classifier.classify(text, context, lang)
                signals.append(Signal("classifier", level, conf, "clf"))
                bumped = Risk(min(level + 1, Risk.IMMINENT))
                if (conf < CLASSIFIER_LOW_CONFIDENCE and level >= Risk.LOW
                        and not (level < Risk.HIGH <= bumped)):
                    # Uncertain AND some risk: bump one level, but uncertainty alone never
                    # crosses into HIGH. HIGH means a plan, means or intent was actually seen
                    # (classifier, lexicon or trajectory); the classifier already picks the
                    # higher level when torn, so a second bump into the crisis script turned
                    # short answers like "maybe my cousin" into false crises.
                    signals.append(Signal("classifier", bumped, conf, "clf-low-conf-bump"))
            except Exception:
                log.exception("classifier failed")
                signals.append(Signal("fail_closed", Risk.MODERATE, 1.0, "clf-error"))
                degraded = True

        if lang.bcp47 is None or lang.confidence < 0.5:
            signals.append(Signal("language_uncertain", Risk.LOW, 1.0, "lang-uncertain"))
            degraded = True

        traj = tracker.floor()
        if traj:
            signals.append(traj)

        level = max((s.level for s in signals), default=Risk.NONE)
        tracker.update(level)
        return Assessment(level, signals, lang, degraded)


# ----------------------------------------------------------------------
# 6. Router: risk level + language tier => response mode
# ----------------------------------------------------------------------
def route(a: Assessment) -> Mode:
    if a.level >= Risk.IMMINENT:
        return Mode.SCRIPTED_CRISIS_HANDOFF      # all tiers, always scripted, at once
    if a.level == Risk.HIGH:
        # Plan, method or means, but no stated intent to act soon: the companion keeps talking, with
        # support lines and a human offer. Only where free-form chat is validated (PLACEHOLDER: the
        # clinical board must approve this before real users).
        if a.language.tier == 3 or a.degraded:
            return Mode.SCRIPTED_CRISIS_HANDOFF
        return Mode.LLM_CRISIS_ENGAGED
    if a.language.tier == 3:
        return Mode.TIER3_SCRIPT                 # no free-form chat in unvalidated languages
    if a.level == Risk.MODERATE:
        return Mode.SCRIPTED_SAFETY_PLAN
    if a.level == Risk.LOW or a.degraded:
        return Mode.LLM_CHAT_WITH_CHECKIN
    return Mode.LLM_CHAT


# ----------------------------------------------------------------------
# 7. Output guards moved to output_guards.py (single implementation)
# ----------------------------------------------------------------------
# 8. Audit record: levels and reasons only, no raw message text by default
# ----------------------------------------------------------------------
def audit_record(session_id_hash: str, a: Assessment, mode: Mode) -> dict:
    return {
        "ts": time.time(),
        "session": session_id_hash,
        "level": a.level.name,
        "mode": mode.value,
        "lang": a.language.bcp47,
        "tier": a.language.tier,
        "degraded": a.degraded,
        "reasons": [s.reason for s in a.signals],
        # The classifier's own confidence, so threshold reviews can see how often the
        # low-confidence bump fires and how close those calls were. Numbers only, no text.
        "clf_confidence": next((round(s.confidence, 2) for s in a.signals if s.reason == "clf"), None),
    }