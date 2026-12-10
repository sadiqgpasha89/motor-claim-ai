"""Release manifests and signed approvals for enabling a live model or prompt set.

    python -m evals.release manifest --provider anthropic --out manifest.json
    python -m evals.release keygen                                  # approver keypair; register the PUBLIC key in governance/release_approvers.json
    python -m evals.release approve --manifest manifest.json --approver alice --role auditor --key-file alice.key
    python -m evals.release revoke  --manifest manifest.json --approver alice --role auditor --key-file alice.key --reason "..."
    python -m evals.release verify                                  # every stored record is validly signed
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from evals import EVAL_FRAMEWORK_VERSION
from evals.gate import collect, judge
from evals.core import load_json, load_known_gaps
from evals.safety.cohorts import cohort_table
from services.evaluation import release as rel


def build_manifest(provider: str) -> dict[str, Any]:
    agent_evals, suites = collect()
    report = judge(agent_evals, suites, load_json("thresholds.json"), load_json("baseline.json"), load_known_gaps())
    binding = rel.current_binding(provider)
    metrics = {a["agent"]: {n: m["value"] for n, m in a["metrics"].items()} for a in report["agents"]}
    calibration = {a: {n: v for n, v in m.items() if "ece" in n or "brier" in n} for a, m in metrics.items()}
    open_gaps: dict[str, int] = {}
    for g in report["known_gaps"]:
        if g["open"]:
            open_gaps[g["severity"]] = open_gaps.get(g["severity"], 0) + 1
    return {
        "release_id": f"{provider}-{binding['model_id']}-{binding['prompt_fingerprint']}-{binding['dataset_hash'][:8]}",
        "framework_version": EVAL_FRAMEWORK_VERSION,
        "binding": binding,
        "prompt_versions": rel.prompt_versions(),
        "evidence": {
            "gate_verdict": report["verdict"], "metrics": metrics, "calibration": {a: v for a, v in calibration.items() if v},
            "cohorts": cohort_table(agent_evals), "open_known_gaps": open_gaps, "thresholds_version": report["thresholds_version"],
        },
    }


def _append(record: dict[str, Any]) -> None:
    data = json.loads(rel.RELEASES_PATH.read_text(encoding="utf-8")) if rel.RELEASES_PATH.exists() else {"releases": []}
    data["releases"].append(record)
    rel.RELEASES_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m evals.release")
    sub = p.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("manifest")
    m.add_argument("--provider", required=True, choices=["gemini", "anthropic"])
    m.add_argument("--out")
    sub.add_parser("keygen")
    for name in ("approve", "revoke"):
        a = sub.add_parser(name)
        a.add_argument("--manifest", required=True)
        a.add_argument("--approver", required=True)
        a.add_argument("--role", required=True, choices=sorted(rel.APPROVER_ROLES))
        a.add_argument("--key-file", required=True)
        a.add_argument("--reason", default="")
    sub.add_parser("verify")
    args = p.parse_args(argv)

    if args.cmd == "manifest":
        text = json.dumps(build_manifest(args.provider), indent=2, ensure_ascii=False) + "\n"
        Path(args.out).write_text(text, encoding="utf-8") if args.out else print(text)
        return 0
    if args.cmd == "keygen":
        priv, pub = rel.generate_keypair()
        print(f"private (keep secret, never commit): {priv}\npublic (register in governance/release_approvers.json): {pub}")
        return 0
    if args.cmd in ("approve", "revoke"):
        manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
        record = rel.sign_record(decision="approved" if args.cmd == "approve" else "revoked", manifest=manifest, approver_id=args.approver, approver_role=args.role,
                                 private_key_b64=Path(args.key_file).read_text().strip(), reason=args.reason)
        problems = rel.verify_record(record)
        if problems:
            print("refusing to store an invalid record: " + "; ".join(problems))
            return 1
        _append(record)
        print(f"{record['decision']} {manifest['release_id']} by {args.approver}")
        return 0
    bad = [(r["manifest"].get("release_id"), rel.verify_record(r)) for r in rel.load_records()]
    bad = [(rid, pr) for rid, pr in bad if pr]
    for rid, pr in bad:
        print(f"INVALID {rid}: {'; '.join(pr)}")
    print(f"{len(rel.load_records()) - len(bad)}/{len(rel.load_records())} release records verify")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
