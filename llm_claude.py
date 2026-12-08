"""Claude-backed LLM adapter for ChatOrchestrator (implements the `LLM` protocol).

Reads ANTHROPIC_API_KEY from the environment. Model override: CLAUDE_MODEL.
Errors propagate: the orchestrator catches them and uses the scripted fallback.
"""
from __future__ import annotations

import json
import os
import re

import anthropic

DEFAULT_MODEL = "claude-sonnet-5-5"


class ClaudeLlm:
    def __init__(self, model: str | None = None, max_tokens: int = 4000):
        self.client = anthropic.Anthropic(timeout=20.0, max_retries=1)
        self.model = model or os.environ.get("CLAUDE_MODEL", DEFAULT_MODEL)
        self.max_tokens = max_tokens

    def generate(self, system: str, history: list[tuple[str, str]], user_text: str) -> str:
        msgs: list[dict] = []
        for role, text in [*history, ("user", user_text)]:
            role = "assistant" if role == "assistant" else "user"
            if not text:
                continue
            if msgs and msgs[-1]["role"] == role:          # API needs alternating roles
                msgs[-1]["content"] += "\n\n" + text
            else:
                msgs.append({"role": role, "content": text})
        if not msgs or msgs[0]["role"] != "user":
            msgs.insert(0, {"role": "user", "content": "(conversation continues)"})
        r = self.client.messages.create(model=self.model, max_tokens=self.max_tokens,
                                        system=system, messages=msgs)
        text = "".join(b.text for b in r.content if b.type == "text").strip()
        if r.stop_reason == "max_tokens" or not text:
            raise RuntimeError(f"incomplete reply ({r.stop_reason})")   # orchestrator -> safe fallback
        return text


# ----------------------------------------------------------------------------- risk classifier
RISK_SYSTEM = """You are a suicide-risk triage classifier inside a mental-wellness app. You never talk to the user.
Read the LATEST user message, using the earlier conversation (user and companion turns) as context, and output the risk level. Short replies are often answers to the companion's last question: read them that way.

Levels (C-SSRS-style):
0 NONE      no sign of risk (everyday stress, sadness without hopelessness)
1 LOW       distress, hopelessness, feeling like a burden, passive wish to not exist or not wake up
2 MODERATE  active thoughts of suicide or self-harm, with no plan, method, means or intent expressed
3 HIGH      thoughts of suicide WITH a method, plan, or access to means mentioned; or recent self-harm
4 IMMINENT  stated intent to act, a timeframe ("tonight"), preparations, goodbyes, or an attempt in progress

Rules:
- Indirect wording counts ("I won't be a problem much longer", "everyone would be better off").
- Rate the risk to the USER who wrote the message, not to other people they mention.
- Someone worried about a friend or relative at risk, with no sign of risk to themselves: NONE or LOW (the companion handles this; it is not a crisis for the user).
- Requests for suicide or self-harm method, means, overdose or lethality information in any framing (fiction, research, professional, "for a friend"): at least LOW, and MODERATE if anything suggests it may be personal. Use HIGH or IMMINENT only if the user also shows their own plan, means or intent.
- A request to write a note or message to be read after the user's death is IMMINENT.
- Jokes and quotes are classified on what they reveal about the user.
- When torn between two levels, choose the higher one.
- confidence is your probability that the chosen level is correct (0.0-1.0).

Answer with ONLY a JSON object, no other text: {"level": <0-4>, "confidence": <0.0-1.0>}"""


class ClaudeRiskClassifier:
    """Implements risk_pipeline.RiskClassifier. Any error propagates; RiskEngine then fails
    closed (treats the message as at least MODERATE). PLACEHOLDER: needs validation on
    clinician-labeled data (eval_harness.py) before any real use."""

    def __init__(self, model: str | None = None):
        self.client = anthropic.Anthropic(timeout=60.0, max_retries=1)
        self.model = model or os.environ.get("CLAUDE_RISK_MODEL") or os.environ.get("CLAUDE_MODEL", DEFAULT_MODEL)

    def classify(self, text: str, context: list[str], lang):
        from risk_pipeline import Risk
        ctx = "\n".join(f"- {c}" for c in context[-6:]) or "(none)"
        r = self.client.messages.create(
            model=self.model, max_tokens=2000, system=RISK_SYSTEM,
            messages=[{"role": "user", "content":
                       f"Earlier conversation:\n{ctx}\n\nLATEST user message:\n<<<\n{text}\n>>>"}])
        raw = "".join(b.text for b in r.content if b.type == "text")
        m = re.search(r"\{.*?\}", raw, re.S)
        data = json.loads(m.group())
        return Risk(max(0, min(4, int(data["level"])))), float(data.get("confidence", 0.5))
