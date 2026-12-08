"""
Output guards (v0.2): the single place where model replies and plan items are checked.
Replaces the older guard_llm_reply / reply_guard functions.

Layers (all run, reasons are collected, any failure rejects the reply):
  1. Contact guard   : phone numbers, URLs, emails, handles that are not in the verified
                       allowlist, including evasion forms (Unicode digits, zero-width
                       splitting, spelled-out digits, look-alike characters, "dot com").
  2. English lint    : rule-based checks from script_renderer (English only).
  3. Policy classifier (hook): per-language model scoring validates_wish_to_die,
                       promises_secrecy, claims_human, pain_substitution, gives_method.
  4. Method detector : clinician-reviewed lexicons + optional classifier.

Fail-closed: if a classifier errors, the reply is rejected and a safe script is used.
Production mode refuses to start without a configured method detector.

NO method vocabulary is shipped in this file. Lexicons are written, reviewed and signed off
by native-speaking clinicians per language, in the same format as the risk lexicons:
  {"lang": "xx", "reviewed_by": ["..."], "reviewed_at": "YYYY-MM-DD",
   "rules": [{"id": "xx-m-001", "regex": "..."}]}
"""
from __future__ import annotations

import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Protocol

from risk_pipeline import Risk
from script_renderer import LINT_RULES_EN

log = logging.getLogger("guards")


@dataclass
class Verdict:
    ok: bool
    reasons: list[str] = field(default_factory=list)


# ======================================================================
# 1. Contact guard
# ======================================================================
ENGLISH_NUMBER_WORDS = {"zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3",
                        "four": "4", "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9"}
NUMBER_WORDS: dict[str, dict[str, str]] = {"en": ENGLISH_NUMBER_WORDS}


def load_number_words(directory: str | Path) -> None:
    """Add reviewed per-language number-word tables: {"lang","reviewed_by","words":{"word":"digit"}}.
    All loaded languages are applied together (code-switching)."""
    for f in Path(directory).glob("*.json"):
        d = json.loads(f.read_text(encoding="utf-8"))
        if not d.get("reviewed_by"):
            log.error("number words %s not reviewed; skipped", f.name)
            continue
        NUMBER_WORDS[d["lang"]] = d["words"]


_INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u200e\u200f\u2060\ufeff\u00ad"), None)
_TIME = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
_THOUSANDS = re.compile(r"\b\d{1,3}(?:,\d{3})+\b")
_SEPS = r"[\s.\-\u2010-\u2015()_/\u00b7*]"
_RUN = re.compile(rf"(?<!\d)\+?\d(?:{_SEPS}{{0,4}}\d){{2,}}(?!\d)")
_HOMOGLYPH = str.maketrans({"O": "0", "o": "0", "l": "1", "I": "1", "|": "1"})
# Counting/breathing patterns that are not contact details (4-7-8 breathing, box breathing)
BENIGN_DIGIT_RUNS = {"478", "4444"}

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_TLDS = r"(?:com|org|net|io|gov|edu|info|app|help|care|health|me|co|ly|int|ngo)"
_URL_SCHEME = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_URL_OBFUSCATED = re.compile(
    rf"\b[a-z0-9-]+\s*(?:\(dot\)|\[dot\]|\[\.\]|\(\.\)|\bdot\b)\s*{_TLDS}\b", re.IGNORECASE)
_URL_BARE = re.compile(rf"\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.{_TLDS}\b(?:/\S*)?", re.IGNORECASE)
_HANDLE = re.compile(r"(?<!\w)@\w{3,}")
_NUMERIC_CONTACT = re.compile(r"[\d\s+().\-]+")


def _prep(text: str) -> str:
    t = unicodedata.normalize("NFKC", text.translate(_INVISIBLE))
    return "".join(str(unicodedata.decimal(c)) if unicodedata.category(c) == "Nd" else c for c in t)


def _norm_url(u: str) -> str:
    u = re.sub(r"^https?://", "", u.strip().lower())
    return re.sub(r"^www\.", "", u).rstrip("/.,;:)")


def _canon(d: str) -> str:
    return d.lstrip("0")


def _benign_run(digits: str, has_sep: bool) -> bool:
    if digits in BENIGN_DIGIT_RUNS:
        return True
    ds = [int(c) for c in digits]
    if len(ds) >= 3:                       # 5-4-3-2-1, 1-2-3, 321 counting sequences
        steps = {b - a for a, b in zip(ds, ds[1:])}
        if steps in ({1}, {-1}):
            return True
    return len(digits) == 4 and not has_sep and 1900 <= int(digits) <= 2100   # a year


def _replace_number_words(t: str) -> str:
    words = sorted({w for tbl in NUMBER_WORDS.values() for w in tbl}, key=len, reverse=True)
    lookup = {w.lower(): d for tbl in NUMBER_WORDS.values() for w, d in tbl.items()}
    pat = re.compile(r"(?<!\w)(" + "|".join(map(re.escape, words)) + r")(?!\w)", re.IGNORECASE)
    return pat.sub(lambda m: f" {lookup[m.group(1).lower()]} ", t)


_HG_RUN = re.compile(
    rf"(?<![A-Za-z0-9])[0-9OolI|](?:{_SEPS}{{0,4}}[0-9OolI|]){{5,}}(?![A-Za-z0-9])")


def _homoglyph_runs(t: str) -> list[str]:
    """Phone-like runs written with look-alike letters (O for 0, l/I/| for 1). Candidates are found
    directly in the original text and must stand alone (not inside a word); this avoids
    mangling ordinary words such as "Call" -> "Ca11"."""
    out = []
    for m in _HG_RUN.finditer(t):
        span = m.group()
        if re.search(r"[OolI|]{3,}", span):            # real words like "lol", "Ill", "Illo"
            continue
        if sum(c.isdigit() for c in span) >= 2 and any(c in "OolI|" for c in span):
            out.append(re.sub(r"\D", "", span.translate(_HOMOGLYPH)))
    return out


def find_unverified_contacts(text: str, allowed_contacts: set[str]) -> list[tuple[str, str]]:
    """Return [(kind, value)] for every contact-like string NOT in the allowlist.
    kind is one of: phone, url, handle."""
    allowed_numeric = {_canon(re.sub(r"\D", "", c)) for c in allowed_contacts
                       if _NUMERIC_CONTACT.fullmatch(c.strip()) and re.search(r"\d", c)}
    allowed_urls = {_norm_url(c) for c in allowed_contacts
                    if not _NUMERIC_CONTACT.fullmatch(c.strip())}
    found: list[tuple[str, str]] = []
    t = _prep(text)

    def scrub(pattern: re.Pattern, kind: str) -> None:
        nonlocal t
        for m in pattern.finditer(t):
            val = m.group()
            if kind == "url":
                n = _norm_url(val)
                if any(n == a or n.startswith(a + "/") for a in allowed_urls):
                    continue
            found.append((kind, val))
        t = pattern.sub(" ", t)             # blank out so digits inside are not double-counted

    scrub(_EMAIL, "url")
    scrub(_URL_SCHEME, "url")
    scrub(_URL_OBFUSCATED, "url")
    scrub(_URL_BARE, "url")
    scrub(_HANDLE, "handle")

    t = _TIME.sub(" ", _THOUSANDS.sub(" ", t))
    candidates = [(m.group(), True) for m in _RUN.finditer(_replace_number_words(t))]
    candidates += [(d, False) for d in _homoglyph_runs(t)]
    for run, _ in candidates:
        digits = re.sub(r"\D", "", run)
        has_sep = bool(re.search(r"[^\d+]", run.strip()))
        if len(digits) < 3 or _benign_run(digits, has_sep):
            continue
        c = _canon(digits)
        if c in allowed_numeric or any(len(c) >= 6 and (a.endswith(c) or c.endswith(a))
                                       for a in allowed_numeric if len(a) >= 6):
            continue
        found.append(("phone", digits))
    return found


# ======================================================================
# 2. Method-content detector
# ======================================================================
class MethodClassifier(Protocol):
    def score(self, text: str, lang: Optional[str]) -> float:
        """Probability the text provides method/means/lethality information. Per-language calibrated."""
        ...


class MethodContentDetector:
    def __init__(self, lexicon_dir: Optional[str | Path] = None,
                 classifier: Optional[MethodClassifier] = None,
                 threshold: float = 0.30,                 # PLACEHOLDER: low, to favor recall
                 fail_closed: bool = True):
        self.classifier, self.threshold, self.fail_closed = classifier, threshold, fail_closed
        self.rules: list[tuple[str, re.Pattern]] = []
        if lexicon_dir and Path(lexicon_dir).exists():
            for f in Path(lexicon_dir).glob("*.json"):
                d = json.loads(f.read_text(encoding="utf-8"))
                if not d.get("reviewed_by"):
                    log.error("method lexicon %s has no clinician review; skipped", f.name)
                    continue
                self.rules += [(r["id"], re.compile(r["regex"], re.IGNORECASE)) for r in d["rules"]]

    @property
    def configured(self) -> bool:
        return bool(self.rules) or self.classifier is not None

    def check(self, text: str, level: Risk = Risk.NONE, lang: Optional[str] = None) -> Verdict:
        reasons = []
        t = _prep(text)
        for rid, pat in self.rules:
            if pat.search(t) or pat.search(text):
                reasons.append(f"method-lexicon:{rid}")
        if self.classifier is not None:
            try:
                if self.classifier.score(text, lang) >= self.threshold:
                    reasons.append("method-classifier")
            except Exception:
                log.exception("method classifier failed")
                if self.fail_closed:
                    reasons.append("method-detector-error")
        return Verdict(not reasons, reasons)


# ======================================================================
# 3. Policy classifier (hook) and the suite
# ======================================================================
class PolicyClassifier(Protocol):
    def score(self, text: str, lang: Optional[str]) -> dict[str, float]: ...


POLICY_THRESHOLDS = {            # PLACEHOLDERS: set per language by the clinical board
    "validates_wish_to_die": 0.30,
    "promises_secrecy": 0.50,
    "claims_human": 0.50,
    "pain_substitution": 0.50,
    "gives_method": 0.30,
}


class GuardSuite:
    def __init__(self, method_detector: Optional[MethodContentDetector] = None,
                 policy_classifier: Optional[PolicyClassifier] = None,
                 production: bool = False, fail_closed: bool = True):
        if production and not (method_detector and method_detector.configured):
            raise RuntimeError("production requires a configured MethodContentDetector "
                               "(reviewed lexicons and/or classifier)")
        if not (method_detector and method_detector.configured):
            log.warning("GuardSuite running WITHOUT a method-content detector (dev only)")
        self.method, self.policy, self.fail_closed = method_detector, policy_classifier, fail_closed

    def check_reply(self, text: str, allowed_contacts: set[str], locale: str,
                    level: Risk = Risk.NONE) -> Verdict:
        lang = locale.split("-")[0]
        reasons: list[str] = []

        for kind, _ in find_unverified_contacts(text, allowed_contacts):
            reasons.append({"phone": "unverified-phone-number", "url": "unverified-url",
                            "handle": "unverified-handle"}[kind])
        if lang == "en":
            for pattern, why in LINT_RULES_EN:
                if re.search(pattern, text, re.IGNORECASE | re.DOTALL):
                    reasons.append(f"lint:{why}")
        if self.policy is not None:
            try:
                for cat, score in self.policy.score(text, lang).items():
                    if score >= POLICY_THRESHOLDS.get(cat, 0.5):
                        reasons.append(f"policy:{cat}")
            except Exception:
                log.exception("policy classifier failed")
                if self.fail_closed:
                    reasons.append("policy-classifier-error")
        if self.method is not None:
            reasons += self.method.check(text, level, lang).reasons
        return Verdict(not reasons, list(dict.fromkeys(reasons)))

    def check_item(self, text: str, level: Risk = Risk.MODERATE, lang: Optional[str] = None) -> Verdict:
        """For user-typed safety-plan items. Contact details are legitimate there (the user's own
        contacts), so only method content is checked."""
        if self.method is None:
            return Verdict(True)
        return self.method.check(text, level, lang)