"""Run: python test_safety_plan.py   (stdlib only; exits non-zero on failure)"""
from safety_plan import PlanFlow, STEPS
from script_renderer import Resource, ScriptLibrary, NoApprovedScript

failures = []
def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond: failures.append(name)

lib = ScriptLibrary("script_library.yaml", "dev")
res = [Resource("Example line", "PLACEHOLDER-000", hours_24_7=True)]
p = PlanFlow(lib, item_guard=lambda t: "bad" in t)
t = p.start("en", res)
check("start is active at step 1", p.status == "active" and p.i == 0 and "Step 1/7" in t.text)
check("add item", "Added" in p.handle("en", res, text="walk").text and p.items["warning_signs"] == ["walk"])
check("guarded item rejected", "can't add" in p.handle("en", res, text="bad thing").text and len(p.items["warning_signs"]) == 1)
p.pause(); check("pause", p.status == "paused")
check("resume", p.resume("en", res).text.count("Step 1/7") == 1 and p.status == "active")
for _ in range(len(STEPS) - 1): t = p.handle("en", res, command="plan_skip")
check("reaches the last step", p.i == len(STEPS) - 1)
t = p.handle("en", res, command="plan_done")
check("completes with summary", p.status == "done" and "My warning signs" in t.text and "walk" in t.text and "PLACEHOLDER-000" in t.text and "{" not in t.text)
try:
    PlanFlow(ScriptLibrary("script_library.yaml", "production")).start("en", res); check("production refuses draft", False)
except NoApprovedScript: check("production refuses draft", True)
print(f"\n{len(failures)} failure(s)")
raise SystemExit(1 if failures else 0)
