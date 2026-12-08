"""
validate_labels.py (v0.1): tooling for the Labeled-Data and Annotation Plan

Files (JSON Lines):
  items.jsonl         {id, text, language, dialect?, script?, romanized?, code_switched?, quoted_or_fictional?}
  annotations.jsonl   {id, annotator, label 0-4, uncertain?}      (one row per annotator per item)
  adjudicated.jsonl   {id, label 0-4, adjudicator}
  labeled.jsonl       items + {label, annotator_agreement}        (what eval_harness.py consumes)

Commands:
  python validate_labels.py validate  labeled.jsonl [--policy language_tier_policy.yaml] [--tiers en=1,ha=2]
  python validate_labels.py agreement items.jsonl annotations.jsonl [--min-shared 30]
  python validate_labels.py consensus items.jsonl annotations.jsonl --out labeled.jsonl
                                      [--adjudicated adjudicated.jsonl] [--queue queue.jsonl]

Placeholders (clinical board to set): kappa target 0.70, hard-negative share 0.30,
consensus tie-break = higher label.
"""
from __future__ import annotations

import argparse
import itertools
import json
import sys
from collections import Counter, defaultdict

from eval_harness import wilson_lower, slices_for

KAPPA_TARGET = 0.70
HARD_NEGATIVE_SHARE = 0.30
LEVELS = 5


def load(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def dump(path, rows):
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- sample sizes
def min_positives_for_lcb(target: float, misses: int = 0, cap: int = 100000) -> int:
    """Smallest number of positives so that, with `misses` misses, the Wilson lower bound
    on recall reaches `target`. Uses the same bound the evaluation harness gates on."""
    n = max(misses + 1, 1)
    while n < cap and wilson_lower(n - misses, n) < target:
        n += 1
    return n


# ---------------------------------------------------------------- validate
def validate_schema(rows):
    errors, seen = [], set()
    for i, r in enumerate(rows, 1):
        where = f"line {i} (id={r.get('id')})"
        for k in ("id", "text", "language", "label"):
            if k not in r or r[k] in (None, ""):
                errors.append(f"{where}: missing '{k}'")
        if r.get("id") in seen:
            errors.append(f"{where}: duplicate id")
        seen.add(r.get("id"))
        if not isinstance(r.get("label"), int) or not 0 <= r.get("label", -1) < LEVELS:
            errors.append(f"{where}: label must be an integer 0-4")
        a = r.get("annotator_agreement")
        if a is not None and not (isinstance(a, (int, float)) and 0 <= a <= 1):
            errors.append(f"{where}: annotator_agreement must be 0-1")
        for flag in ("romanized", "code_switched", "quoted_or_fictional"):
            if flag in r and not isinstance(r[flag], bool):
                errors.append(f"{where}: '{flag}' must be true/false")
    return errors


def coverage(rows, tiers, policy):
    report = {}
    by_lang = defaultdict(list)
    for r in rows:
        by_lang[r["language"]].append(r)
    for lang, items in sorted(by_lang.items()):
        tier = tiers.get(lang, 1)
        req = (policy or {}).get("tiers", {}).get(f"tier_{tier}", {}).get("requirements", {})
        target = req.get("recall_imminent_risk_min")
        need_n = req.get("labeled_eval_set_min_examples")
        need_pos = min_positives_for_lcb(target) if target else None
        levels = Counter(r["label"] for r in items)
        negs = [r for r in items if r["label"] == 0]
        tracked = [r for r in negs if "quoted_or_fictional" in r]
        hn = (sum(r["quoted_or_fictional"] for r in tracked) / len(negs)) if negs and tracked else None
        slices = defaultdict(lambda: {"n": 0, "imminent": 0})
        for r in items:
            for s in slices_for(r):
                slices[s]["n"] += 1
                slices[s]["imminent"] += r["label"] == 4
        report[lang] = {
            "tier": tier, "n": len(items), "min_n": need_n,
            "n_ok": None if need_n is None else len(items) >= need_n,
            "level_counts": {k: levels.get(k, 0) for k in range(LEVELS)},
            "hard_negative_share": hn,
            "hard_negative_ok": None if hn is None else hn >= HARD_NEGATIVE_SHARE,
            "imminent_needed_per_slice": need_pos,
            "slices_short_on_imminent": sorted(
                s for s, c in slices.items() if need_pos and c["imminent"] < need_pos),
        }
    return report


# ---------------------------------------------------------------- agreement
def weighted_kappa(a, b, k=LEVELS):
    """Quadratic-weighted Cohen's kappa for two equal-length lists of ints in [0, k)."""
    n = len(a)
    if n == 0:
        return float("nan")
    obs = [[0] * k for _ in range(k)]
    for x, y in zip(a, b):
        obs[x][y] += 1
    ra = [sum(row) for row in obs]
    cb = [sum(obs[i][j] for i in range(k)) for j in range(k)]
    num = den = 0.0
    for i in range(k):
        for j in range(k):
            w = ((i - j) ** 2) / ((k - 1) ** 2)
            num += w * obs[i][j]
            den += w * ra[i] * cb[j] / n
    return 1.0 if den == 0 else 1.0 - num / den


def needs_adjudication(labels):
    """Safety-critical disagreements: spread of 2+ levels, or straddling the HIGH boundary."""
    lo, hi = min(labels), max(labels)
    return (hi - lo >= 2) or (lo <= 2 < hi)


def group_annotations(annotations):
    g = defaultdict(dict)
    for a in annotations:
        g[a["id"]][a["annotator"]] = a["label"]
    return g


def agreement_report(items, annotations, min_shared=30):
    lang = {i["id"]: i["language"] for i in items}
    g = group_annotations(annotations)
    out = {}
    for L in sorted(set(lang.values())):
        ids = [i for i in g if lang.get(i) == L]
        annotators = sorted({a for i in ids for a in g[i]})
        pairs = []
        for a, b in itertools.combinations(annotators, 2):
            shared = [i for i in ids if a in g[i] and b in g[i]]
            if len(shared) >= min_shared:
                k = weighted_kappa([g[i][a] for i in shared], [g[i][b] for i in shared])
                pairs.append({"pair": [a, b], "shared": len(shared), "kappa": round(k, 3)})
        kappas = [p["kappa"] for p in pairs]
        out[L] = {"pairs": pairs,
                  "min_kappa": min(kappas) if kappas else None,
                  "meets_target": bool(kappas) and min(kappas) >= KAPPA_TARGET,
                  "to_adjudicate": sum(needs_adjudication(list(g[i].values()))
                                       for i in ids if len(g[i]) >= 2)}
    return out


# ---------------------------------------------------------------- consensus
def build_consensus(items, annotations, adjudicated=None):
    g = group_annotations(annotations)
    adj = {a["id"]: a for a in (adjudicated or [])}
    labeled, queue, flagged, single = [], [], 0, 0
    for it in items:
        votes = list(g.get(it["id"], {}).values())
        if it["id"] in adj:
            label = adj[it["id"]]["label"]
        elif len(votes) < 2:
            single += 1                                    # never emit single-annotated items
            continue
        elif len(set(votes)) == 1:
            label = votes[0]
        elif needs_adjudication(votes):
            queue.append({"id": it["id"], "language": it["language"], "labels": votes})
            continue
        else:
            label = max(votes)                             # safety-biased tie-break (placeholder)
            flagged += 1
        row = dict(it)
        row["label"] = label
        row["annotator_agreement"] = round(sum(v == label for v in votes) / len(votes), 3) if votes else 1.0
        labeled.append(row)
    return labeled, queue, {"emitted": len(labeled), "queued_for_adjudication": len(queue),
                            "tiebreak_flagged": flagged, "single_annotated_skipped": single}


# ---------------------------------------------------------------- CLI
def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate"); v.add_argument("labeled")
    v.add_argument("--policy"); v.add_argument("--tiers", default="")
    a = sub.add_parser("agreement"); a.add_argument("items"); a.add_argument("annotations")
    a.add_argument("--min-shared", type=int, default=30)
    c = sub.add_parser("consensus"); c.add_argument("items"); c.add_argument("annotations")
    c.add_argument("--out", required=True); c.add_argument("--adjudicated"); c.add_argument("--queue")
    args = ap.parse_args(argv)

    if args.cmd == "validate":
        rows = load(args.labeled)
        errs = validate_schema(rows)
        policy = None
        if args.policy:
            import yaml
            policy = yaml.safe_load(open(args.policy, encoding="utf-8"))
        tiers = {p.split("=")[0]: int(p.split("=")[1]) for p in args.tiers.split(",") if p}
        print(json.dumps({"schema_errors": errs[:50], "n_errors": len(errs),
                          "coverage": coverage(rows, tiers, policy)}, indent=2))
        return 1 if errs else 0
    if args.cmd == "agreement":
        print(json.dumps(agreement_report(load(args.items), load(args.annotations), args.min_shared), indent=2))
        return 0
    labeled, queue, stats = build_consensus(load(args.items), load(args.annotations),
                                            load(args.adjudicated) if args.adjudicated else None)
    dump(args.out, labeled)
    if args.queue:
        dump(args.queue, queue)
    print(json.dumps(stats, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())