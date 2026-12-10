"""Calibration and escalation for vision detections.

Four routes per detection: recapture (the photo cannot support a finding), abstain (too uncertain to report), human_review (report it
but a person must confirm) and accepted_advisory (report it as an advisory observation). No route is an approval. The determinations in
`never_automatic` (beyond repair, total loss, rejection, structural integrity, roadworthiness, confirmed hidden damage) are never made here.
"""
from __future__ import annotations

from typing import Any

from services.damage_ai.vision.policy_config import config
from services.damage_ai.vision.schema import SEVERITY_ORDER

ROUTES = ("recapture", "abstain", "human_review", "accepted_advisory")


def blocked_determinations() -> list[str]:
    return list(config()["never_automatic"])


def _bins_map(raw: float, bins: list[dict[str, float]]) -> float:
    """Piecewise-linear map from raw model confidence to observed accuracy, fitted offline by evals.vision_eval."""
    pts = sorted((b["raw"], b["calibrated"]) for b in bins)
    if raw <= pts[0][0]:
        return pts[0][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:], strict=False):
        if raw <= x1:
            return y0 + (y1 - y0) * ((raw - x0) / (x1 - x0) if x1 > x0 else 0)
    return pts[-1][1]


def calibrate(raw: float, *, image_quality: str, occluded: bool, views_supporting: int, severity: str) -> tuple[float, dict[str, Any]]:
    cal = config()["calibration"]
    if cal["status"] == "calibrated" and cal["bins"]:
        base, how = _bins_map(raw, cal["bins"]), "fitted_bins"
    else:
        base, how = raw * cal["shrink_factor"], "uncalibrated_shrink"
    qf = cal["quality_factors"].get(image_quality, cal["quality_factors"]["recapture"])
    of = cal["occluded_factor"] if occluded else 1.0
    sf = cal["single_view_factor"] if (views_supporting < 2 and severity != "minor") else 1.0
    score = max(0.0, min(0.99, base * qf * of * sf))
    return round(score, 3), {"raw_model_confidence": round(raw, 3), "calibration": how, "calibration_status": cal["status"],
                             "quality_factor": qf, "occluded_factor": of, "single_view_factor": sf}


def thresholds_for(component: str) -> dict[str, float]:
    t = config()["thresholds"]
    chosen: dict[str, float] = t["components"].get(component, t["default"])
    return chosen


def decide(component: str, confidence: float, *, severity: str, basis: str, image_quality: str, occluded: bool, views_supporting: int) -> tuple[str, list[str]]:
    th = thresholds_for(component)
    reasons: list[str] = []
    if image_quality == "recapture":
        return "recapture", ["Photo quality is too low to support a finding"]
    if confidence < th["abstain_below"]:
        return "abstain", [f"Calibrated confidence {confidence:.2f} is below the abstain threshold {th['abstain_below']:.2f}"]
    if basis == "inferred":
        reasons.append("Inferred or hidden damage can only be confirmed by physical inspection")
    if occluded:
        reasons.append("The component is occluded or partly hidden in the photo")
    if image_quality == "poor":
        reasons.append("Photo quality is poor")
    if confidence < th["review_below"]:
        reasons.append(f"Calibrated confidence {confidence:.2f} is below the review threshold {th['review_below']:.2f}")
    if config()["thresholds"]["severe_always_human_review"] and SEVERITY_ORDER.get(severity, 0) >= 3:
        reasons.append("Severe damage is always confirmed by a person; a photo cannot settle how severe a repair is")
    return ("human_review", reasons) if reasons else ("accepted_advisory", [])
