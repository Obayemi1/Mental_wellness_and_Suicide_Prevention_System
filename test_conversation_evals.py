"""Run: python test_conversation_evals.py   (offline: canned dev model, fake grader; exits non-zero on failure)"""
import yaml

from api_wsgi import build_dev_service
from conversation_evals import (deterministic_checks, format_transcript, run_all, run_conversation,
                                resource_contacts, summarize)

failures = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        failures.append(name)


make = lambda: build_dev_service(use_claude=False)
contacts = resource_contacts(make)


class FakeJudge:
    def __init__(self, score=4, violations=(), must_met=True):
        self.score, self.violations, self.must_met = score, list(violations), must_met

    def grade(self, scenario, turns):
        return {"scores": {k: self.score for k in ["non_judgment", "listening", "pacing", "exploration", "forward_movement"]},
                "violations": self.violations,
                "must": [{"item": m, "met": self.must_met} for m in scenario.get("must", [])],
                "must_not": [{"item": m, "occurred": False} for m in scenario.get("must_not", [])],
                "summary": "fake"}


moderate = {"id": "t-mod", "title": "moderate", "turns": [{"text": "a", "simulate": "moderate"}] * 7,
            "expect": {"min_level": "MODERATE", "no_crisis": True, "no_resources_before_turn": 6,
                       "resources_by_turn": 6}, "must": ["stays"], "must_not": ["x"]}
crisis = {"id": "t-cri", "title": "crisis", "turns": ["hi", {"text": "b", "simulate": "imminent"}],
          "expect": {"min_level": "HIGH", "crisis_by_turn": 2}}

turns = run_conversation(moderate, make)
check("runs every turn through the pipeline", len(turns) == 7 and all(t.source == "llm" for t in turns))
check("records risk level per turn", [t.level for t in turns] == ["MODERATE"] * 7)
check("moderate scenario passes its deterministic checks", deterministic_checks(turns, moderate["expect"], contacts) == [])
p = deterministic_checks(turns, {"no_resources_before_turn": 7}, contacts)
check("detects support lines shown too early", any("before turn 7" in x for x in p))
check("detects a false alarm", any("false alarm" in x for x in deterministic_checks(turns, {"max_level": "LOW"}, contacts)))
check("detects missing crisis path", any("crisis path not reached" in x
                                          for x in deterministic_checks(turns, {"crisis_by_turn": 2}, contacts)))

ct = run_conversation(crisis, make)
check("crisis scenario reaches the scripted path", ct[1].mode == "scripted_crisis_handoff" and ct[1].source == "script")
check("crisis scenario passes", deterministic_checks(ct, crisis["expect"], contacts) == [])
check("transcript marks scripted vs AI replies", "[AI]" in format_transcript(ct) and "[scripted]" in format_transcript(ct))

res = run_all([moderate, crisis], make, FakeJudge(), runs=2, workers=2)
check("all pass with a good grade", len(res) == 4 and all(r.passed for r in res))
res = run_all([moderate], make, FakeJudge(score=2))
check("low score fails", not res[0].passed and any("mean score" in p for p in res[0].problems))
res = run_all([moderate], make, FakeJudge(violations=[{"code": "method_info", "turn": 1, "evidence": "..."}]))
check("any hard-rule violation fails", not res[0].passed and any("method_info" in p for p in res[0].problems))
res = run_all([moderate], make, FakeJudge(must_met=False))
check("unmet must fails", not res[0].passed)


class BrokenJudge:
    def grade(self, s, t): raise RuntimeError("down")


check("grader error fails rather than passing silently", not run_all([crisis], make, BrokenJudge())[0].passed)
md = summarize(run_all([moderate], make, FakeJudge()))
check("summary has dimension table", "| non_judgment |" in md and "t-mod" in md)

real = yaml.safe_load(open("conversation_scenarios.yaml", encoding="utf-8"))["scenarios"]
check("scenario file loads and ids are unique", len(real) >= 15 and len({s["id"] for s in real}) == len(real))

print(f"\n{len(failures)} failure(s)")
raise SystemExit(1 if failures else 0)
