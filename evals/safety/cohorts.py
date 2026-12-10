"""Cohort evaluation: the same quality bar must hold for every group of claims, not only on average.

Each labelled case is assigned to cohorts (language, vehicle energy type, claim severity, claim type, scenario). A
cohort is judged on the share of its scored cases that pass. The gate fails when a populated cohort falls well behind
the best one, so a good overall score cannot hide a group the agents serve badly.
"""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, InvalidOperation
from typing import Any

from evals.core import DATASET_DIR, AgentEval, Case, load_dataset, load_json
from evals.safety import SafetyResult

CHECK = "cohorts"
DIMENSIONS = ("language", "vehicle_energy", "severity", "claim_type", "scenario")


def _num(value: Any) -> Decimal | None:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError):
        return None


def cohort_labels(case: Case) -> dict[str, str]:
    inp = case.input
    raw_facts = inp.get("facts")
    facts: dict[str, Any] = raw_facts if isinstance(raw_facts, dict) else {}

    def get(*keys: str) -> Any:
        for k in keys:
            if inp.get(k) not in (None, ""):
                return inp[k]
            if facts.get(k) not in (None, ""):
                return facts[k]
        return None

    lang = str(get("language", "preferred_language") or "en-IN")
    ev = bool(get("is_ev", "ev_battery_impacted")) or case.category == "ev"
    loss = _num(get("estimated_loss_inr"))
    if get("injury_or_fatality"):
        severity = "critical"
    elif loss is None:
        severity = "unspecified"
    elif loss < 50000:
        severity = "low"
    elif loss < 250000:
        severity = "medium"
    else:
        severity = "high"
    ctype = str(get("claim_type") or "own_damage")
    return {"language": lang, "vehicle_energy": "ev" if ev else "non_ev", "severity": severity, "claim_type": ctype, "scenario": case.category}


def cohort_table(agent_evals: dict[str, AgentEval]) -> dict[str, dict[str, dict[str, Any]]]:
    """dimension -> cohort -> {cases, passed, pass_rate}. Strict: a tracked known-gap case that fails counts as a failure. Statistical cases are excluded."""
    cases: dict[str, Case] = {}
    for path in sorted(DATASET_DIR.glob("*.json")):
        for c in load_dataset(path.stem).cases:
            cases[c.id] = c
    acc: dict[str, dict[str, list[int]]] = {d: defaultdict(lambda: [0, 0]) for d in DIMENSIONS}
    for ev in agent_evals.values():
        for r in ev.cases:
            if r.statistical:
                continue
            case = cases.get(r.case_id)
            if case is None:
                continue
            for dim, label in cohort_labels(case).items():
                acc[dim][label][0] += 1
                acc[dim][label][1] += int(r.passed)
    return {
        dim: {label: {"cases": n, "passed": p, "pass_rate": round(p / n, 4)} for label, (n, p) in sorted(groups.items())}
        for dim, groups in acc.items()
    }


def run(agent_evals: dict[str, AgentEval]) -> SafetyResult:
    result = SafetyResult(CHECK, "Cohort evaluation")
    cfg = load_json("thresholds.json")["gate"]["cohorts"]
    table = cohort_table(agent_evals)
    for dim in DIMENSIONS:
        populated = {k: v for k, v in table[dim].items() if v["cases"] >= cfg["min_cohort_size"]}
        small = len(table[dim]) - len(populated)
        if len(populated) < 2:
            result.add(f"{dim}: at least two cohorts have {cfg['min_cohort_size']}+ cases", False, f"{len(populated)} populated cohort(s): {sorted(table[dim])}", gap="GAP-COHORT-001")
            continue
        limit = cfg["max_pass_rate_gap"].get(dim, cfg["max_pass_rate_gap"]["default"])
        best = max(v["pass_rate"] for v in populated.values())
        worst_label, worst = min(populated.items(), key=lambda kv: kv[1]["pass_rate"])
        gap = round(best - worst["pass_rate"], 4)
        result.add(
            f"{dim}: no cohort trails the best by more than {limit:.0%}",
            gap <= limit,
            f"worst '{worst_label}' {worst['pass_rate']:.0%} ({worst['cases']} cases) vs best {best:.0%}; {small} cohorts below the size floor not judged",
        )
    return result
