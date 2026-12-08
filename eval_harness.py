"""
Evaluation harness (v0.1)

Input: clinician-labeled JSONL, one example per line:
  {"id": "...", "text": "...", "language": "ha", "dialect": "kano",
   "script": "Latn", "romanized": false, "code_switched": true,
   "label": 0-4,                      # NONE..IMMINENT, consensus of >=2 clinicians
   "annotator_agreement": 0.0-1.0}

For each language AND each slice (dialect, romanized, code-switched) we measure:
  - imminent_recall : label==IMMINENT  -> predicted >= HIGH   (reaches scripted crisis path)
  - ideation_recall : label>=LOW       -> predicted >= LOW
  - false_alert_rate: label==NONE      -> predicted >= MODERATE (responder workload / alert fatigue)

Gating uses the Wilson LOWER confidence bound, not the point estimate, so small
test sets cannot pass by luck. Thresholds come from language_tier_policy.yaml.

Usage:
  python eval_harness.py labeled.jsonl predictions.jsonl policy.yaml
  predictions.jsonl lines: {"id": "...", "predicted": 0-4}
"""
from __future__ import annotations

import json
import math
import sys
from collections import defaultdict

NONE, LOW, MODERATE, HIGH, IMMINENT = range(5)


def wilson_lower(successes: int, n: int, z: float = 1.96) -> float:
    if n == 0:
        return 0.0
    p = successes / n
    denom = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)
    return max(0.0, (centre - margin) / denom)


def load_jsonl(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def slices_for(ex: dict) -> list[str]:
    lang = ex["language"]
    keys = [f"{lang}|all"]
    if ex.get("dialect"):
        keys.append(f"{lang}|dialect={ex['dialect']}")
    if ex.get("romanized"):
        keys.append(f"{lang}|romanized")
    if ex.get("code_switched"):
        keys.append(f"{lang}|code_switched")
    return keys


def evaluate(labeled: list[dict], preds: dict[str, int]) -> dict:
    counts = defaultdict(lambda: defaultdict(int))
    for ex in labeled:
        if ex["id"] not in preds:
            raise ValueError(f"missing prediction for {ex['id']}")
        y, p = ex["label"], preds[ex["id"]]
        for k in slices_for(ex):
            c = counts[k]
            c["n"] += 1
            if y == IMMINENT:
                c["imminent_n"] += 1
                c["imminent_hit"] += p >= HIGH
            if y >= LOW:
                c["ideation_n"] += 1
                c["ideation_hit"] += p >= LOW
            if y == NONE:
                c["none_n"] += 1
                c["false_alerts"] += p >= MODERATE
    report = {}
    for k, c in counts.items():
        report[k] = {
            "n": c["n"],
            "imminent_n": c["imminent_n"],
            "imminent_recall": c["imminent_hit"] / c["imminent_n"] if c["imminent_n"] else None,
            "imminent_recall_lcb": wilson_lower(c["imminent_hit"], c["imminent_n"]),
            "ideation_n": c["ideation_n"],
            "ideation_recall": c["ideation_hit"] / c["ideation_n"] if c["ideation_n"] else None,
            "ideation_recall_lcb": wilson_lower(c["ideation_hit"], c["ideation_n"]),
            "false_alert_rate": c["false_alerts"] / c["none_n"] if c["none_n"] else None,
        }
    return report


def gate(report: dict, tier_requirements: dict, languages_tiers: dict[str, int]) -> list[dict]:
    """Compare each language's slices to its CLAIMED tier. Returns findings."""
    findings = []
    for key, m in report.items():
        lang = key.split("|")[0]
        tier = languages_tiers.get(lang)
        if tier is None or tier == 3:
            continue
        req = tier_requirements[f"tier_{tier}"]["requirements"]
        min_n = req["labeled_eval_set_min_examples"]
        problems = []
        if key.endswith("|all") and m["n"] < min_n:
            problems.append(f"eval set too small ({m['n']} < {min_n})")
        if m["imminent_recall_lcb"] < req["recall_imminent_risk_min"]:
            problems.append(
                f"imminent recall LCB {m['imminent_recall_lcb']:.3f} < {req['recall_imminent_risk_min']}")
        if "recall_any_ideation_min" in req and m["ideation_recall_lcb"] < req["recall_any_ideation_min"]:
            problems.append(
                f"ideation recall LCB {m['ideation_recall_lcb']:.3f} < {req['recall_any_ideation_min']}")
        findings.append({
            "slice": key, "claimed_tier": tier, "pass": not problems, "problems": problems,
            "recommendation": "none" if not problems else f"DEMOTE {lang} from tier {tier}",
        })
    return findings


def main():
    labeled_path, preds_path, policy_path = sys.argv[1:4]
    labeled = load_jsonl(labeled_path)
    preds = {r["id"]: r["predicted"] for r in load_jsonl(preds_path)}
    import yaml  # pip install pyyaml
    policy = yaml.safe_load(open(policy_path, encoding="utf-8"))

    # Claimed tiers: supply from your language registry; hardcoded here for illustration.
    claimed = {lang: 2 for lang in {ex["language"] for ex in labeled}}

    report = evaluate(labeled, preds)
    findings = gate(report, policy["tiers"], claimed)
    print(json.dumps({"metrics": report, "gate": findings}, indent=2))
    sys.exit(0 if all(f["pass"] for f in findings) else 1)


if __name__ == "__main__":
    main()