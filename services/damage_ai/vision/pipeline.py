"""Runs forensics, the vision model and the policy over a claim's photos and returns one analysis dict the assessor consumes.

Provenance kept per analysis: provider, model and version, prompt and preprocessing versions, the hash of every original image and of
every image sent, the invocation id and the model-output hash. A detection always points at an image, a region and that provenance.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Optional

from packages.config import get_settings
from services.agent_runtime.providers import ModelOutageError
from services.damage_ai.vision import adapter, forensics, policy
from services.damage_ai.vision.policy_config import config
from services.damage_ai.vision.schema import SEVERITY_ORDER

ANALYSIS_VERSION = "damage-vision-analysis-v1"
REQUIRED_VIEW_GROUPS = {"front": {"front", "front_left", "front_right"}, "rear": {"rear", "rear_left", "rear_right"},
                        "left": {"left", "front_left", "rear_left"}, "right": {"right", "front_right", "rear_right"},
                        "odometer": {"odometer"}, "closeup": {"closeup"}}


@dataclass
class EvidenceImage:
    evidence_id: str
    filename: str
    data: bytes
    expected_sha256: Optional[str] = None


def completeness(views: list[str]) -> list[str]:
    """Missing standard views, judged from the views the model saw in the pictures, not from file names."""
    present = set(views)
    return [name for name, group in REQUIRED_VIEW_GROUPS.items() if not (present & group)]


def analyze_images(images: list[EvidenceImage], *, claim_context: dict[str, Any] | None = None) -> dict[str, Any]:
    s = get_settings()
    result: dict[str, Any] = {
        "analysis_version": ANALYSIS_VERSION, "status": "skipped", "reason": "", "provider": s.ai_provider_mode, "images": {}, "detections": [],
        "duplicates": [], "rejected_detections": [], "views_detected": [], "provenance": None, "blocked_determinations": policy.blocked_determinations(),
    }
    usable: list[tuple[EvidenceImage, forensics.ImageForensics]] = []
    for im in images:
        f = forensics.analyze(im.data)
        entry: dict[str, Any] = {"filename": im.filename, "forensics": f.as_dict(), "view": "unknown", "view_confidence": 0.0, "vehicle_visible": None}
        if im.expected_sha256 and f.sha256 != im.expected_sha256:
            entry["tamper"] = True
            entry["forensics"]["quality"] = "recapture"
            entry["forensics"]["issues"] = ["Stored file no longer matches its recorded hash"] + entry["forensics"]["issues"]
        result["images"][im.evidence_id] = entry
        if f.decodable and not entry.get("tamper"):
            usable.append((im, f))
    result["duplicates"] = forensics.near_duplicates([(im.evidence_id, f) for im, f in usable])
    if not images:
        result["reason"] = "no photos"
        return result
    sendable = [(im, f) for im, f in usable if f.quality != "recapture"]
    if not sendable:
        result["reason"] = "no photo is good enough to send to a vision model"
        return result
    if s.ai_provider_mode == "stub":
        result.update(status="unavailable", reason="no vision model is configured (stub mode)")
        return result

    prepared = [adapter.prepare_image(im.evidence_id, im.data) for im, _ in sendable]
    try:
        out = adapter.run(prepared, claim_context=claim_context)
    except ModelOutageError as exc:
        inv = getattr(exc, "invocation", None)
        result.update(status="unavailable", reason=f"{exc.outcome}: {str(exc)[:160]}",
                      provenance={"invocation_id": (inv or {}).get("invocation_id"), "outcome": exc.outcome})
        return result

    ids = [p.evidence_id for p in prepared]
    by_idx = {r.image_index: r for r in out.findings.images}
    views: list[str] = []
    # views_supporting: how many different photos show the same component and side as observed damage
    support: dict[tuple[str, str], set[int]] = {}
    for idx, rep in by_idx.items():
        for d in rep.detections:
            if d.basis == "observed":
                support.setdefault((d.component, d.side), set()).add(idx)
    n = 0
    for idx, rep in sorted(by_idx.items()):
        eid = ids[idx]
        entry = result["images"][eid]
        entry.update(view=rep.view, view_confidence=rep.view_confidence, vehicle_visible=rep.vehicle_visible)
        if rep.vehicle_visible and rep.view not in ("unknown", "not_a_vehicle", "interior", "vin_plate"):
            views.append(rep.view)
        elif rep.view in ("vin_plate", "interior"):
            views.append(rep.view)
        quality = entry["forensics"]["quality"]
        for d in rep.detections:
            n += 1
            vs = len(support.get((d.component, d.side), {idx})) if d.basis == "observed" else 0
            conf, factors = policy.calibrate(d.confidence, image_quality=quality, occluded=d.occluded, views_supporting=vs, severity=d.severity)
            route, reasons = policy.decide(d.component, conf, severity=d.severity, basis=d.basis, image_quality=quality, occluded=d.occluded, views_supporting=vs)
            if not rep.vehicle_visible:
                route, reasons = "abstain", ["The model reports no vehicle in this photo"]
            result["detections"].append({
                "detection_id": f"det-{n}", "evidence_id": eid, "filename": entry["filename"], "image_index": idx, "view": rep.view,
                "component": d.component, "side": d.side, "damage_class": d.damage_class, "severity": d.severity, "basis": d.basis,
                "bbox": d.bbox, "raw_confidence": d.confidence, "confidence": conf, "confidence_factors": factors, "occluded": d.occluded,
                "views_supporting": vs, "image_quality": quality, "route": route, "route_reasons": reasons, "description": d.description,
            })
    for r in out.rejected:
        rej_eid = ids[r["image_index"]] if isinstance(r.get("image_index"), int) and 0 <= r["image_index"] < len(ids) else None
        result["rejected_detections"].append({**r, "evidence_id": rej_eid})
    result["views_detected"] = sorted(set(views))
    result["conflicts"] = _conflicts(result["detections"])
    inv = out.invocation
    result.update(status="ok", reason="", provenance={
        "provider": inv.get("provider"), "requested_model": inv.get("requested_model"), "response_model": inv.get("response_model"),
        "model_version": inv.get("model_version"), "prompt_version": adapter.PROMPT_VERSION, "preprocessing": out.preprocessing,
        "invocation_id": inv.get("invocation_id"), "output_sha256": inv.get("output_sha256"), "tokens_input": inv.get("tokens_input"),
        "tokens_output": inv.get("tokens_output"), "attempts": inv.get("attempts"),
        "calibration_status": config()["calibration"]["status"], "thresholds_version": config()["version"],
    })
    return result


def _conflicts(dets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Same component and side seen as observed damage in several photos with very different severity."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for d in dets:
        if d["basis"] == "observed" and d["route"] != "recapture":
            groups.setdefault((d["component"], d["side"]), []).append(d)
    out: list[dict[str, Any]] = []
    for (comp, side), ds in groups.items():
        if len({d["evidence_id"] for d in ds}) < 2:
            continue
        sev = [SEVERITY_ORDER[d["severity"]] for d in ds]
        if max(sev) - min(sev) >= 2:
            out.append({"component": comp, "side": side, "detections": [d["detection_id"] for d in ds],
                        "summary": f"{comp.replace('_', ' ')} ({side}) is minor in one photo and severe in another"})
    return out


def digest(analysis: dict[str, Any]) -> str:
    import json

    return hashlib.sha256(json.dumps(analysis, sort_keys=True, default=str).encode()).hexdigest()
