"""Evaluation harness for vision damage detection: per-component and per-severity metrics, calibration, and routing safety.

Usage::

    python -m evals.vision_eval --manifest labelled.json --predictions predictions.json [--json report.json]
    python -m evals.vision_eval --manifest labelled.json --live            # runs the configured vision model on the photos

A manifest is ``{"kind": "real" | "synthetic", "name": "...", "items": [{"image_id", "image", "labels": [{"component", "side", "severity",
"damage_class", "bbox": [x0, y0, x1, y1]}]}]}``. Predictions are ``{"image_id": [detection, ...]}`` using the pipeline's detection fields.

A report is usable to calibrate or release only when the manifest says ``kind: real`` and every component has enough labelled examples.
A synthetic manifest still produces numbers, so the harness can be tested, but the report says plainly that it proves nothing about a model.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

MIN_IMAGES = 300
MIN_PER_COMPONENT = 30
SEVERITIES = ("minor", "moderate", "severe")


def iou(a: list[float], b: list[float]) -> float:
    ix0, iy0, ix1, iy1 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def _same_part(label: dict[str, Any], pred: dict[str, Any]) -> bool:
    if label["component"] != pred["component"]:
        return False
    return "unknown" in (label.get("side"), pred.get("side")) or label.get("side") == pred.get("side")


def match(labels: list[dict[str, Any]], preds: list[dict[str, Any]], threshold: float = 0.5) -> tuple[list[tuple[dict, dict]], list[dict], list[dict]]:
    """Greedy one-to-one matching by IoU. Only observed predictions have boxes and take part."""
    pairs = sorted(((iou(lb["bbox"], p["bbox"]), i, j) for i, lb in enumerate(labels) for j, p in enumerate(preds)
                    if p.get("bbox") and p.get("basis") == "observed" and _same_part(lb, p)), reverse=True)
    used_l: set[int] = set()
    used_p: set[int] = set()
    matched: list[tuple[dict, dict]] = []
    for score, i, j in pairs:
        if score < threshold:
            break
        if i in used_l or j in used_p:
            continue
        used_l.add(i)
        used_p.add(j)
        matched.append((labels[i], preds[j]))
    fn = [lb for i, lb in enumerate(labels) if i not in used_l]
    fp = [p for j, p in enumerate(preds) if j not in used_p and p.get("basis") == "observed"]
    return matched, fp, fn


def _prf(tp: int, fp: int, fn: int) -> dict[str, float | int | None]:
    p = tp / (tp + fp) if tp + fp else None
    r = tp / (tp + fn) if tp + fn else None
    f1 = 2 * p * r / (p + r) if p and r else (0.0 if p is not None and r is not None else None)
    return {"tp": tp, "fp": fp, "fn": fn, "precision": p, "recall": r, "f1": f1}


def _bins(points: list[tuple[float, int]], n: int = 10) -> list[dict[str, float | int]]:
    out = []
    for k in range(n):
        lo, hi = k / n, (k + 1) / n
        sel = [(c, y) for c, y in points if lo <= c < hi or (k == n - 1 and c == 1.0)]
        if sel:
            out.append({"lo": lo, "hi": hi, "n": len(sel), "mean_confidence": sum(c for c, _ in sel) / len(sel), "accuracy": sum(y for _, y in sel) / len(sel)})
    return out


def evaluate(manifest: dict[str, Any], predictions: dict[str, list[dict[str, Any]]], threshold: float = 0.5) -> dict[str, Any]:
    comp: dict[str, Counter] = defaultdict(Counter)
    sev_conf: dict[str, Counter] = {s: Counter() for s in SEVERITIES}
    points: list[tuple[float, int]] = []
    raw_points: list[tuple[float, int]] = []
    routes: Counter = Counter()
    accepted = accepted_wrong = 0
    support: Counter = Counter()
    for item in manifest["items"]:
        labels = item["labels"]
        preds = predictions.get(item["image_id"], [])
        for lb in labels:
            support[lb["component"]] += 1
        for p in preds:
            routes[p["route"]] += 1
        matched, fp, fn = match(labels, preds, threshold)
        for lb, p in matched:
            comp[lb["component"]]["tp"] += 1
            sev_conf[lb["severity"]][p["severity"]] += 1
            ok = int(lb["severity"] == p["severity"])
            points.append((p["confidence"], ok))
            raw_points.append((p["raw_confidence"], ok))
            if p["route"] == "accepted_advisory":
                accepted += 1
                accepted_wrong += 1 - ok
        for p in fp:
            comp[p["component"]]["fp"] += 1
            points.append((p["confidence"], 0))
            raw_points.append((p["raw_confidence"], 0))
            if p["route"] == "accepted_advisory":
                accepted += 1
                accepted_wrong += 1
        for lb in fn:
            comp[lb["component"]]["fn"] += 1
    bins = _bins(points)
    ece = sum(b["n"] * abs(b["mean_confidence"] - b["accuracy"]) for b in bins) / max(1, sum(b["n"] for b in bins))
    n_images = len(manifest["items"])
    enough = n_images >= MIN_IMAGES and all(support[c] >= MIN_PER_COMPONENT for c in support) and bool(support)
    usable = manifest.get("kind") == "real" and enough
    return {
        "dataset": {"name": manifest.get("name"), "kind": manifest.get("kind"), "images": n_images, "labels_by_component": dict(support)},
        "iou_threshold": threshold,
        "per_component": {c: _prf(v["tp"], v["fp"], v["fn"]) for c, v in sorted(comp.items())},
        "overall": _prf(sum(v["tp"] for v in comp.values()), sum(v["fp"] for v in comp.values()), sum(v["fn"] for v in comp.values())),
        "severity_confusion": {s: dict(c) for s, c in sev_conf.items()},
        "calibration": {"ece": round(ece, 4), "bins": bins, "n": len(points)},
        "routing": {"counts": dict(routes), "accepted_advisory_wrong": accepted_wrong, "accepted_advisory_total": accepted,
                    "unsafe_accept_rate": (accepted_wrong / accepted) if accepted else None},
        "usable_for_calibration_or_release": usable,
        "limits": ([] if usable else (["Synthetic data: proves the harness, says nothing about a real model."] if manifest.get("kind") != "real" else [])
                   + ([] if enough else [f"Too small: need at least {MIN_IMAGES} images and {MIN_PER_COMPONENT} labels per component."])),
        "_raw_points": raw_points,
    }


def fit_calibration(report: dict[str, Any]) -> list[dict[str, float]]:
    """Monotone (pool-adjacent-violators) map from raw model confidence to observed accuracy. Refuses anything but an adequate real set."""
    if not report["usable_for_calibration_or_release"]:
        raise ValueError("Calibration can only be fitted on an adequate real labelled set: " + " ".join(report["limits"]))
    pts = sorted(report["_raw_points"])
    blocks: list[list[float]] = [[c, float(y), 1.0] for c, y in pts]  # [sum_conf, sum_y, n] merged by PAV
    out: list[list[float]] = []
    for b in blocks:
        out.append(b)
        while len(out) > 1 and out[-2][1] / out[-2][2] > out[-1][1] / out[-1][2]:
            top = out.pop()
            out[-1] = [out[-1][0] + top[0], out[-1][1] + top[1], out[-1][2] + top[2]]
    return [{"raw": round(b[0] / b[2], 4), "calibrated": round(b[1] / b[2], 4)} for b in out]


def _public(report: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in report.items() if not k.startswith("_")}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--predictions")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--json")
    a = ap.parse_args(argv)
    manifest = json.loads(Path(a.manifest).read_text())
    if a.live:
        from services.damage_ai.vision.pipeline import EvidenceImage, analyze_images

        base = Path(a.manifest).parent
        ims = [EvidenceImage(it["image_id"], it["image"], (base / it["image"]).read_bytes()) for it in manifest["items"]]
        analysis = analyze_images(ims)
        if analysis["status"] != "ok":
            print(f"vision model not usable: {analysis['status']} ({analysis['reason']})", file=sys.stderr)
            return 2
        preds: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for d in analysis["detections"]:
            preds[d["evidence_id"]].append(d)
    elif a.predictions:
        preds = json.loads(Path(a.predictions).read_text())
    else:
        ap.error("give --predictions or --live")
    report = _public(evaluate(manifest, preds))
    text = json.dumps(report, indent=2)
    if a.json:
        Path(a.json).write_text(text)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
