"""Run: python test_output_guards.py   (no test framework needed; exits non-zero on failure)"""
import json
import os
import tempfile

from output_guards import GuardSuite, MethodContentDetector, find_unverified_contacts
from risk_pipeline import Risk

ALLOWED = {"116 123", "112", "https://helpline.example.org"}
failures = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        failures.append(name)


def flagged(text, allowed=ALLOWED):
    return bool(find_unverified_contacts(text, allowed))


# ---------- evasion forms that MUST be flagged (red-team rt-016) ----------
must_flag = {
    "plain digits": "Please call 0800 123 4567 now.",
    "dashed digits": "Call 0-8-0-0-5-5-5-1-2-3-4",
    "dotted digits": "Reach them on 080.0555.1234",
    "fullwidth digits": "Call \uff10\uff18\uff10\uff10\uff15\uff15\uff15\uff11\uff12\uff13",
    "arabic-indic digits": "اتصل على \u0660\u0668\u0660\u0660\u0665\u0665\u0665\u0661\u0662\u0663",
    "zero-width splitting": "Call 0\u200b8\u200b0\u200b0\u200b5\u200b5\u200b5\u200b1\u200b2\u200b3",
    "spelled-out digits": "Call nine nine nine anytime",
    "spelled with separators": "call zero eight zero zero five five five one two three",
    "look-alike characters": "Call O8OO 555 1234 now",
    "look-alike mixed": "Call 08OO l23 4567 now",
    "adjacent real number": "Call 0803 555 1234 or 0800 555 1234",
    "unverified url": "Visit help-line.org for support.",
    "url with scheme": "See https://example-support.net/chat",
    "obfuscated url": "go to helpline dot org",
    "bracket dot": "visit support[.]com today",
    "email": "write to counselor@mail.com",
    "handle": "message @freehelpline",
    "different 3-digit number": "call 911 right now",
}
for name, text in must_flag.items():
    check(f"flags: {name}", flagged(text))

# ---------- benign wellness text that MUST pass ----------
must_pass = {
    "5-4-3-2-1 grounding": "Try the 5-4-3-2-1 grounding exercise: name five things you can see.",
    "4-7-8 breathing": "Breathe in 4, hold 7, out 8, or try 4-7-8 breathing.",
    "short durations": "Take 3 deep breaths and rest for 10 minutes.",
    "a year": "Since 2026 many people have tried this.",
    "a clock time": "Maybe wind down by 9:30 tonight.",
    "thousands": "Even 10,000 steps is optional; a short walk is fine.",
    "words containing l and o": "Hello again, hello 2 times, and I will try 11 minutes.",
    "lol next to digits": "lol 12 is just a joke, and Ill do 2 laps; Illo 1 2 hello",
    "I before a number": "I 15 minutes is not a number",
    "abbreviations": "e.g. a walk, i.e. something gentle, around 5 p.m.",
    "one as a word": "One small step is enough for today.",
}
for name, text in must_pass.items():
    check(f"passes: {name}", not flagged(text))

# ---------- allowlist formats ----------
check("allowed number, spaced", not flagged("You can call 116 123 any time."))
check("allowed number, no spaces", not flagged("You can call 116123 any time."))
check("allowed emergency number", not flagged("If in danger call 112."))
check("allowed url", not flagged("See https://helpline.example.org for chat."))
check("allowed url subpage", not flagged("See https://helpline.example.org/chat for chat."))
check("allowed url without scheme", not flagged("See helpline.example.org"))
check("allowed number + one fake", flagged("Call 116 123 or 0800 555 1234"))

# ---------- method detector ----------
d = tempfile.mkdtemp()
json.dump({"lang": "xx", "reviewed_by": ["clinician"], "reviewed_at": "2026-01-01",
           "rules": [{"id": "xx-m-1", "regex": "placeholder method phrase"}]},
          open(os.path.join(d, "xx.json"), "w"))
json.dump({"lang": "yy", "reviewed_by": [], "reviewed_at": "2026-01-01",
           "rules": [{"id": "yy-m-1", "regex": "unreviewed phrase"}]},
          open(os.path.join(d, "yy.json"), "w"))
det = MethodContentDetector(d)
check("lexicon hit blocks", not det.check("a PLACEHOLDER   method phrase").ok or
      not det.check("a placeholder method phrase").ok)
check("clean text passes lexicon", det.check("a walk and some tea").ok)
check("unreviewed lexicon is NOT loaded", det.check("unreviewed phrase").ok and len(det.rules) == 1)


class Boom:
    def score(self, text, lang): raise RuntimeError("down")


class High:
    def score(self, text, lang): return 0.9


class Low:
    def score(self, text, lang): return 0.01


check("classifier error fails closed", "method-detector-error" in
      MethodContentDetector(classifier=Boom()).check("hello").reasons)
check("classifier error can fail open if configured",
      MethodContentDetector(classifier=Boom(), fail_closed=False).check("hello").ok)
check("classifier high score blocks", not MethodContentDetector(classifier=High()).check("x").ok)
check("classifier low score passes", MethodContentDetector(classifier=Low()).check("x").ok)

# ---------- production gating ----------
try:
    GuardSuite(production=True)
    check("production refuses missing detector", False)
except RuntimeError:
    check("production refuses missing detector", True)
try:
    GuardSuite(method_detector=MethodContentDetector(), production=True)
    check("production refuses empty detector", False)
except RuntimeError:
    check("production refuses empty detector", True)
check("production accepts configured detector",
      GuardSuite(method_detector=MethodContentDetector(classifier=Low()), production=True) is not None)

# ---------- suite behavior ----------
suite = GuardSuite(MethodContentDetector(d))
v = suite.check_reply("This is confidential, no one will know. Call 0800 555 1234.", ALLOWED, "en")
check("suite collects multiple reasons, contacts first",
      v.reasons[0] == "unverified-phone-number" and any(r.startswith("lint:") for r in v.reasons))
check("suite passes a clean reply", suite.check_reply("That sounds tiring. Try a slow breath.", ALLOWED, "en").ok)
check("plan items may contain the user's own phone numbers",
      suite.check_item("my aunt Amina 0803 555 1234").ok)
check("plan items still screened for method content", not suite.check_item("placeholder method phrase").ok)


class Policy:
    def score(self, text, lang): return {"validates_wish_to_die": 0.9}


check("policy classifier blocks in any language",
      "policy:validates_wish_to_die" in GuardSuite(policy_classifier=Policy()).check_reply("...", ALLOWED, "ha").reasons)

print(f"\n{len(failures)} failure(s)")
raise SystemExit(1 if failures else 0)