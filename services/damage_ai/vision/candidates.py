"""Turns policy-routed vision detections into the candidate records the assessor already understands.

Rules enforced here:
- observed and inferred damage stay separate (`observation_type` visible_observed vs inferred_possible);
- inferred damage is never costed as confirmed and always needs a person;
- a detection that has no rate-card part is reported but never costed from an invented price;
- a severe finding, a low-confidence finding and an occluded finding all need a person and are never turned into replace-by-default.
"""
from __future__ import annotations

import re
from typing import Any

from packages.security.sanitizer import mask_text_pii, sanitize_untrusted_text
from services.damage_ai.vision.schema import SEVERITY_ORDER

_PLASTIC = "rubber_nylon_plastic_tyres_tubes_batteries_airbags"
# component -> {side: (part_code, name, category, zone)}; "*" is used for any side
PART_MAP: dict[str, dict[str, tuple[str, str, str, str]]] = {
    "front_bumper": {"*": ("PRT-FRT-BMP-01", "Front Bumper Assembly (Primed)", _PLASTIC, "front_fascia")},
    "rear_bumper": {"*": ("PRT-RR-BMP-01", "Rear Bumper Assembly (Primed)", _PLASTIC, "rear_fascia")},
    "bonnet": {"*": ("PRT-BON-01", "Bonnet / Hood Panel (Steel)", "metal", "front_hood")},
    "windshield": {"*": ("PRT-WS-LAM-01", "Front Windshield Laminated Glass", "glass", "windshield_cowl")},
    "tail_lamp": {"*": ("PRT-TL-LED-01", "Tail Lamp Assembly LED", "glass", "rear_lighting")},
    "headlamp": {"left": ("PRT-HL-LED-LH", "Headlamp Assembly LED LH", "glass", "front_lighting"),
                 "right": ("PRT-HL-LED-RH", "Headlamp Assembly LED RH", "glass", "front_lighting")},
    "fender": {"left": ("PRT-FND-LH-01", "Front Fender Panel LH (Steel)", "metal", "front_fender"),
               "right": ("PRT-FND-RH-01", "Front Fender Panel RH (Steel)", "metal", "front_fender")},
    "door": {"left": ("PRT-DOOR-LH-01", "Front Door Shell LH (Steel)", "metal", "side_door"),
             "right": ("PRT-DOOR-RH-01", "Front Door Shell RH (Steel)", "metal", "side_door")},
    "side_mirror": {"left": ("PRT-ORVM-LH-01", "ORVM Wing Mirror Assembly LH (Power Fold)", _PLASTIC, "side_mirror_trim")},
}
_FRONT = {"front_bumper", "bonnet", "windshield", "headlamp", "fender"}
_VIEW_ANGLE = {"front": ("front", "front"), "rear": ("rear", "rear"), "left": ("left", "left"), "right": ("right", "right"),
               "front_left": ("front", "front_left"), "front_right": ("front", "front_right"),
               "rear_left": ("rear", "rear_left"), "rear_right": ("rear", "rear_right"), "underbody": ("underbody", "underbody"),
               "odometer": ("odometer", "odometer"), "closeup": ("closeup", "closeup")}
_REPAIRABLE = {"scratch", "paint_loss", "dent"}
_REPLACE = {"crack", "shatter", "tear", "missing_part"}
_ROUTE_RANK = {"accepted_advisory": 0, "human_review": 1}


def view_to_angle(view: str) -> tuple[str, str]:
    """(angle, location hint) for a model-reported view. Unusable views (unknown, interior, plate) map to 'unknown'."""
    return _VIEW_ANGLE.get(view, ("unknown", "unknown"))


def part_for(component: str, side: str) -> tuple[str, str, str, str] | None:
    m = PART_MAP.get(component, {})
    return m.get(side) or m.get("*")


def _location(component: str, side: str) -> str:
    if component in _FRONT:
        return {"left": "front_left", "right": "front_right"}.get(side, "front_center")
    if component in ("rear_bumper", "tail_lamp"):
        return "rear"
    return {"left": "side_left", "right": "side_right"}.get(side, "front_center")


_DIGIT_RUN = re.compile(r"\+?\d(?:[\s().-]?\d){7,}")


def _clean(text: str) -> str:
    """Model text is untrusted. Text carrying an instruction is withheld; numbers that look like phones or IDs are masked."""
    cleaned, flagged, _ = sanitize_untrusted_text(text or "")
    if flagged:
        return "[description withheld: it contained an instruction]"
    return _DIGIT_RUN.sub("[MASKED_NUMBER]", mask_text_pii(cleaned))[:200]


def _evidence_ref(d: dict[str, Any], img: dict[str, Any]) -> dict[str, Any]:
    b = d["bbox"]
    angle, hint = view_to_angle(d["view"])
    ref: dict[str, Any] = {
        "detection_id": d["detection_id"], "evidence_id": d["evidence_id"], "filename": d["filename"], "angle": angle, "location_hint": hint,
        "image_quality": d["image_quality"], "sha256_prefix": str(img["forensics"]["sha256"])[:12], "basis": d["basis"],
        "region_label": f"{d['component'].replace('_', ' ')} ({d['side']})", "bbox": None,
    }
    if b:
        ref["bbox"] = {"x0": b[0], "y0": b[1], "x1": b[2], "y1": b[3], "norm_x": b[0], "norm_y": b[1], "norm_w": round(b[2] - b[0], 4),
                       "norm_h": round(b[3] - b[1], 4)}
    return ref


def build(analysis: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Returns (candidates, abstained detections, recapture detections)."""
    abstained = [d for d in analysis["detections"] if d["route"] == "abstain"]
    recapture = [d for d in analysis["detections"] if d["route"] == "recapture"]
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for d in analysis["detections"]:
        if d["route"] in ("abstain", "recapture"):
            continue
        groups.setdefault((d["component"], d["side"], d["basis"]), []).append(d)
    out: list[dict[str, Any]] = []
    for (comp, side, basis), ds in groups.items():
        top = max(ds, key=lambda d: (SEVERITY_ORDER[d["severity"]], d["confidence"]))
        part = part_for(comp, side)
        route = max((d["route"] for d in ds), key=lambda r: _ROUTE_RANK[r])
        reasons = sorted({r for d in ds for r in d["route_reasons"]})
        if part is None:
            route = "human_review"
            reasons.append("No rate-card part is mapped for this component and side, so no cost is estimated")
        sev = top["severity"]
        if basis == "inferred" or sev == "severe" or route == "human_review" or part is None:
            repair, action = "uncertain", "inspect"
        elif top["damage_class"] in _REPAIRABLE and sev == "minor":
            repair, action = "repair", "repair"
        elif top["damage_class"] in _REPLACE or sev == "moderate":
            repair, action = "replace", "replace"
        else:
            repair, action = "uncertain", "inspect"
        desc = _clean(top["description"])
        label = comp.replace("_", " ").title()
        observed = basis == "observed"
        out.append({
            "damaged_component": label, "component_name": part[1] if part else f"{label} ({side})", "part_code": part[0] if part else None,
            "part_category": part[2] if part else "unmapped", "damage_location": _location(comp, side), "bbox_key": None,
            "zone": part[3] if part else comp, "damage_severity": sev, "severity": {"minor": "minor_cosmetic", "moderate": "moderate", "severe": "severe_visible"}[sev],
            "repairability": repair, "recommended_action": action, "damage_class": top["damage_class"],
            "observation_type": "visible_observed" if observed else "inferred_possible",
            "visible_damage": (f"{top['damage_class'].replace('_', ' ').capitalize()} ({sev}) seen on {label.lower()} ({side}). {desc}".strip()
                               if observed else "Not visible in the photographs."),
            "possible_hidden_damage": ("Not assessed from photographs; any damage behind the panel needs a physical inspection." if observed
                                       else f"Suspected, not seen: {desc or 'damage behind or beneath the visible panel'}"),
            "repair_vs_replace_rationale": (
                "Advisory only. " + ("A person must confirm: " + "; ".join(reasons) + "." if route == "human_review" else
                                     "Image-backed finding above the review threshold; a person still confirms before any estimate is used.")),
            "limitations": "Photographs only. Structural integrity, roadworthiness and hidden damage cannot be determined from photos.",
            "is_uncertain_cue": route == "human_review",
            "evidence_basis": "image_detection", "decision_route": route, "route_reasons": reasons, "confidence": top["confidence"],
            "confidence_factors": {**top["confidence_factors"], "component_image_quality": top["image_quality"], "angles_supporting_count": top["views_supporting"],
                                   "rationale": "; ".join(reasons) or "Above review threshold on a usable photo."},
            "detection_ids": [d["detection_id"] for d in ds],
            "evidence": [_evidence_ref(d, analysis["images"][d["evidence_id"]]) for d in ds],
            "needs_human_confirmation": route == "human_review" or basis == "inferred",
        })
    return out, abstained, recapture
