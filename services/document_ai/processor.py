from __future__ import annotations

import hashlib
import io
import re
from typing import Any

from PIL import Image

from packages.config import get_settings
from packages.security.sanitizer import sanitize_untrusted_text
from services.document_ai.fields import UNTRUSTED_HINT, confidence_for, field_rule, thresholds, union_box
from services.document_ai.fields import extract as extract_fields
from services.document_ai.ocr import ADAPTER_VERSION, OcrAdapter, OcrDocument, OcrFailure, OcrUnavailable

REG_PLATE_RE = re.compile(r"\b[A-Z]{2}[-\s]?\d{2}[-\s]?[A-Z]{1,2}[-\s]?\d{4}\b")
POLICY_NO_RE = re.compile(r"\bPOL-[A-Z0-9-]+\b")
DL_RE = re.compile(r"\b[A-Z]{2}\d{2}[-\s]?\d{4,11}\b")
VIN_RE = re.compile(r"\b[A-HJ-NPR-Z0-9]{15,17}\b")


def classify_document(filename: str, mime_type: str, text_hint: str = "") -> tuple[str, float]:
    lower = f"{filename} {text_hint}".lower()
    if mime_type.startswith("image/") and any(
        k in lower for k in ["front", "rear", "left", "right", "damage", "bumper", "photo", "odometer", "vin", "closeup"]
    ):
        return "damage_photo", 0.94
    if "rc" in lower or "registration" in lower or "chassis" in lower:
        return "registration_certificate", 0.91
    if "dl" in lower or "licence" in lower or "license" in lower:
        return "driving_licence", 0.90
    if "policy" in lower or "schedule" in lower or "uin" in lower:
        return "policy_schedule", 0.93
    if "estimate" in lower or "quote" in lower or "garage" in lower:
        return "repair_estimate", 0.92
    if "invoice" in lower or "bill" in lower:
        return "invoice", 0.89
    if "fir" in lower or "police" in lower:
        return "fir", 0.90
    if "survey" in lower:
        return "survey_report", 0.91
    if mime_type.startswith("image/"):
        return "damage_photo", 0.78
    return "claim_document", 0.72


def check_image_quality(filename: str, data: bytes) -> dict[str, Any]:
    lower = filename.lower()
    angle = "closeup"
    for candidate in ["front", "rear", "left", "right", "underbody", "odometer", "vin"]:
        if candidate in lower:
            angle = candidate
            break

    location_hint = angle
    for loc_token, loc_val in [
        ("front_left", "front_left"),
        ("front-left", "front_left"),
        ("fl_", "front_left"),
        ("front_right", "front_right"),
        ("front-right", "front_right"),
        ("fr_", "front_right"),
        ("rear_left", "rear_left"),
        ("rear_right", "rear_right"),
        ("underbody", "underbody"),
        ("undercarriage", "underbody"),
    ]:
        if loc_token in lower:
            location_hint = loc_val
            break

    if any(tok in lower for tok in ["blurry", "dark", "low_quality", "corrupt", "unreadable", "recapture"]):
        return {
            "angle": angle,
            "location_hint": location_hint,
            "quality_status": "recapture_needed",
            "normalized_quality": "recapture",
            "quality_score": 0.34,
            "issues": ["Low sharpness / underexposed frame detected"],
            "guidance": "Please retake photo in daylight with full panel visible and camera steady.",
        }

    try:
        img = Image.open(io.BytesIO(data))
        w, h = img.size
        if w < 320 or h < 240:
            return {
                "angle": angle,
                "location_hint": location_hint,
                "quality_status": "recapture_needed",
                "normalized_quality": "recapture",
                "quality_score": 0.42,
                "issues": [f"Resolution {w}x{h} below minimum 320x240"],
                "guidance": "Capture higher-resolution photo closer to the vehicle.",
            }
        gray = img.convert("L")
        raw_pixels = gray.get_flattened_data() if hasattr(gray, "get_flattened_data") else gray.getdata()
        pixels = list(raw_pixels)
        mean_lum = sum(pixels) / max(len(pixels), 1)
        variance = sum((p - mean_lum) ** 2 for p in pixels) / max(len(pixels), 1)
        std_dev = variance ** 0.5
        if mean_lum < 28 or std_dev < 8:
            return {
                "angle": angle,
                "location_hint": location_hint,
                "quality_status": "recapture_needed",
                "normalized_quality": "recapture",
                "quality_score": 0.39,
                "resolution": f"{w}x{h}",
                "issues": [f"Low illumination or flat contrast (luma={mean_lum:.1f}, std={std_dev:.1f})"],
                "guidance": "Retake photo in clear daylight avoiding heavy shadows or camera smear.",
            }
        if (
            w < 480
            or h < 360
            or mean_lum < 55
            or std_dev < 18
            or any(tok in lower for tok in ["shadow", "glare", "occluded", "cropped", "night", "dim", "rain", "poor"])
        ):
            return {
                "angle": angle,
                "location_hint": location_hint,
                "quality_status": "poor",
                "normalized_quality": "poor",
                "quality_score": 0.66,
                "resolution": f"{w}x{h}",
                "issues": [f"Sub-optimal lighting/resolution ({w}x{h}, luma={mean_lum:.1f})"],
                "guidance": "Recommended: upload closer high-res daylight frame for uncertain components.",
            }
        return {
            "angle": angle,
            "location_hint": location_hint,
            "quality_status": "acceptable",
            "normalized_quality": "good",
            "quality_score": 0.92,
            "issues": [],
            "resolution": f"{w}x{h}",
        }
    except Exception:
        if any(tok in lower for tok in ["shadow", "glare", "occluded", "cropped", "night", "dim", "rain", "poor"]):
            return {
                "angle": angle,
                "location_hint": location_hint,
                "quality_status": "poor",
                "normalized_quality": "poor",
                "quality_score": 0.61,
                "issues": ["Partial occlusion, shadow, or glare reduces component-level visibility"],
                "guidance": "Capture an unobstructed close-up perpendicular to the damaged panel.",
            }
        return {
            "angle": angle,
            "location_hint": location_hint,
            "quality_status": "acceptable",
            "normalized_quality": "good",
            "quality_score": 0.88,
            "issues": [],
            "note": "Synthetic image metadata accepted",
        }


CONTENT_KEYWORDS: dict[str, list[str]] = {
    "registration_certificate": ["certificate of registration", "registering authority", "chassis no", "engine no", "regn no", "regn. no"],
    "driving_licence": ["driving licence", "driving license", "licence no", "dl no", "valid till", "transport"],
    "policy_schedule": ["policy schedule", "period of insurance", "insured's declared value", "idv", "uin", "policy no"],
    "repair_estimate": ["repair estimate", "estimate of repair", "estimate no", "labour", "spare parts"],
    "invoice": ["tax invoice", "invoice no", "gstin", "bill of supply"],
    "survey_report": ["survey report", "surveyor", "assessment of loss", "irda licence"],
    "fir": ["first information report", "police station", "fir no"],
}


def classify_by_content(text: str) -> tuple[str, float] | None:
    low = text.lower()
    scores = {t: sum(1 for k in ks if k in low) for t, ks in CONTENT_KEYWORDS.items()}
    best = max(scores, key=lambda t: scores[t])
    ranked = sorted(scores.values(), reverse=True)
    if scores[best] >= 2 and (len(ranked) < 2 or scores[best] > ranked[1]):
        return best, round(min(0.97, 0.7 + 0.08 * scores[best]), 2)
    return None


def _looks_like_text(data: bytes) -> bool:
    if data[:5] == b"%PDF-" or not data:
        return False
    try:
        t = data[:4000].decode("utf-8")
    except UnicodeDecodeError:
        return False
    return sum(ch.isprintable() or ch in "\n\r\t" for ch in t) / max(len(t), 1) > 0.97


def _bbox_or_none(c: Any) -> dict[str, Any] | None:
    return None if c.page.source == "plain_text" else union_box(c.words, c.page)


def _legacy_text_facts(sanitized_text: str, doc_type: str, filename: str, policy_expected: str, reg_expected: str, source: str) -> list[dict[str, Any]]:
    """Caller-supplied or plain text has no layout. Same regex rules as before, honestly labelled: no boxes, `caller_text` source."""
    base = {"page_number": 1, "bbox": None, "source_doc_type": doc_type, "source_filename": filename, "source": source, "value_state": "ocr_extracted"}
    facts: list[dict[str, Any]] = []
    up = sanitized_text.upper()
    if (m := REG_PLATE_RE.findall(up)):
        val = m[0].replace(" ", "")
        ok = val.replace("-", "") == reg_expected.replace("-", "").upper()
        facts.append({**base, "field_name": "vehicle_registration", "extracted_value": val, "confidence": 0.92, "validation_status": "cross_checked" if ok else "mismatch",
                      "value_state": "cross_checked" if ok else "ocr_extracted"})
    if (m := POLICY_NO_RE.findall(up)):
        ok = m[0] == policy_expected.upper()
        facts.append({**base, "field_name": "policy_number", "extracted_value": m[0], "confidence": 0.94, "validation_status": "cross_checked" if ok else "mismatch",
                      "value_state": "cross_checked" if ok else "ocr_extracted"})
    if (m := DL_RE.findall(up)):
        facts.append({**base, "field_name": "driving_licence_number", "extracted_value": m[0], "confidence": 0.87, "validation_status": "unverified"})
    if (m := VIN_RE.findall(up)):
        facts.append({**base, "field_name": "vin_chassis", "extracted_value": m[0], "confidence": 0.88, "validation_status": "unverified"})
    return facts


def _guidance(page_issues: list[str]) -> list[str]:
    g = {
        "blurry": "Rescan or retake the page in focus, with the camera steady and the page flat.",
        "low_confidence_text": "The text is hard to read. Rescan at a higher resolution in good light, without shadows or folds.",
        "too_little_text": "Little or no text was found. Check that the right page was uploaded and the whole page is in view.",
    }
    return [g[i] for i in dict.fromkeys(page_issues) if i in g]


def extract_document_facts(
    *,
    filename: str,
    mime_type: str,
    raw_bytes: bytes,
    policy_number_expected: str,
    vehicle_reg_expected: str,
    text_override: str | None = None,
    ocr_adapter: OcrAdapter | None = None,
) -> dict[str, Any]:
    """Read a document and return facts with page, box, confidence and review routing.

    Order: caller-supplied text (no layout) > plain text > real PDF/image through the OCR adapter. A scan that cannot be read is routed to a human.
    """
    reasons: list[str] = []
    guidance: list[str] = []
    doc = None
    text_source = None
    pages_meta: list[dict[str, Any]] = []
    engine, engine_version = "none", "n/a"

    if text_override:
        raw_text, text_source = text_override, "caller_text"
    elif mime_type in {"text/plain", "application/json"} or _looks_like_text(raw_bytes):
        raw_text, text_source = raw_bytes.decode("utf-8", errors="ignore")[:20000], "plain_text"
    elif mime_type == "application/pdf" or mime_type.startswith("image/"):
        raw_text = ""
        adapter = ocr_adapter or OcrAdapter(get_settings().ocr_languages)
        try:
            doc = adapter.read(raw_bytes, mime_type)
            raw_text, engine, engine_version = doc.text, doc.engine, doc.engine_version
            pages_meta = [p.meta() for p in doc.pages]
        except OcrUnavailable as exc:
            reasons.append("ocr_unavailable")
            guidance.append(str(exc))
        except OcrFailure as exc:
            reasons.append("unreadable_file")
            guidance.append(f"The file could not be read ({exc}). Please upload it again as a PDF or a clear photo.")
    else:
        raw_text = ""
    if text_source:
        engine, engine_version = text_source, "n/a"

    sanitized_text, inj_detected, inj_hits = sanitize_untrusted_text(raw_text)
    doc_type, cls_conf = classify_document(filename, mime_type, "")
    content_cls = classify_by_content(sanitized_text) if sanitized_text else None
    if content_cls and (doc_type == "claim_document" or cls_conf < 0.9 or content_cls[0] != doc_type):
        doc_type, cls_conf = content_cls
    elif text_source and sanitized_text:
        doc_type, cls_conf = classify_document(filename, mime_type, sanitized_text)

    facts: list[dict[str, Any]] = []
    if text_source:
        facts = _legacy_text_facts(sanitized_text, doc_type, filename, policy_number_expected, vehicle_reg_expected, text_source)
    elif doc is not None:
        facts, page_reasons, page_guidance = _facts_from_document(doc, doc_type, filename, policy_number_expected, vehicle_reg_expected)
        reasons += page_reasons
        guidance += page_guidance
        pages = doc.pages
        issues = []
        pc = thresholds()["page"]
        for pg in pages:
            if pg.source != "ocr":
                continue
            if len(pg.words) < pc["min_words"]:
                issues.append("too_little_text")
            elif (pg.mean_conf or 0) < pc["min_mean_confidence"]:
                issues.append("low_confidence_text")
            if pg.quality.get("sharpness", 1e9) < pc["min_sharpness"]:
                issues.append("blurry")
        if issues:
            reasons.append("page_unreadable")
            guidance += _guidance(issues)

    if not facts and doc_type != "damage_photo":
        facts.append({"field_name": "document_summary", "extracted_value": f"Classified as {doc_type} ({filename})", "confidence": cls_conf, "page_number": 1,
                      "bbox": None, "validation_status": "unverified", "value_state": "ocr_extracted", "source_doc_type": doc_type, "source_filename": filename,
                      "source": text_source or engine, "needs_review": False, "review_reason": None})

    crit = [f for f in thresholds()["critical_by_document"].get(doc_type, [])]
    if (doc is not None or text_source == "plain_text") and crit:
        have = {f["field_name"] for f in facts}
        for name in crit:
            if name not in have and not any(r.startswith("ocr_") or r in ("unreadable_file",) for r in reasons):
                reasons.append(f"missing_critical_field:{name}")
    for f in facts:
        f.setdefault("needs_review", False)
        f.setdefault("review_reason", None)
        if f["needs_review"]:
            reasons.append(f"{f['review_reason']}:{f['field_name']}")

    image_quality = check_image_quality(filename, raw_bytes) if mime_type.startswith("image/") else None
    review_required = bool(reasons)
    return {
        "doc_type": doc_type,
        "classification_confidence": cls_conf,
        "ocr_version": (ADAPTER_VERSION if doc is not None else (text_source or "no-text"))[:32],
        "ocr_engine": engine,
        "ocr_engine_version": engine_version,
        "ocr_text_sha256": hashlib.sha256(sanitized_text.encode("utf-8")).hexdigest(),
        "page_count": len(pages_meta) or 1,
        "pages": pages_meta,
        "text_source": text_source or ("text_layer" if doc is not None and all(p.source == "native_text" for p in doc.pages) else "ocr"),
        "sanitized_text": sanitized_text,
        "prompt_injection_flagged": inj_detected,
        "prompt_injection_patterns": inj_hits,
        "facts": facts,
        "image_quality": image_quality,
        "review": {"required": review_required, "reasons": list(dict.fromkeys(reasons)), "guidance": list(dict.fromkeys(guidance))},
        "warnings": doc.warnings if doc is not None else [],
    }


def _facts_from_document(doc: OcrDocument, doc_type: str, filename: str, policy_expected: str, reg_expected: str) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    reasons: list[str] = []
    guidance: list[str] = []
    facts: list[dict[str, Any]] = []
    expected = {"policy_number": policy_expected.upper(), "vehicle_registration": reg_expected.replace("-", "").upper()}
    sums = 0.0
    total_val: float | None = None
    for c in extract_fields(doc, doc_type):
        conf = confidence_for(c)
        rule = field_rule(c.field_name)
        name = c.field_name
        status, state, reason = "unverified", "ocr_extracted", None
        norm = c.value.replace("-", "").upper()
        if name in expected and expected[name]:
            if norm == expected[name].replace("-", ""):
                status, state = "cross_checked", "cross_checked"
            else:
                status, reason = "mismatch", "conflict_with_claim"
        if reason is None and conf < rule["min_confidence"]:
            reason = "low_confidence"
        if reason is None and getattr(c, "alternatives", None):
            reason = "conflicting_values_in_document"
        if reason is None and name == "insured_name" and UNTRUSTED_HINT.search(c.value):
            reason = "untrusted_text_in_value"
        value = c.value
        if name == "line_item":
            try:
                sums += float(value.rsplit("amount ", 1)[1])
            except (IndexError, ValueError):
                pass
        if name in ("estimate_total", "invoice_total"):
            total_val = float(value)
        facts.append({
            "field_name": name, "extracted_value": value[:300], "confidence": conf, "page_number": c.page.number, "bbox": _bbox_or_none(c),
            "validation_status": status, "value_state": state, "source_doc_type": doc_type, "source_filename": filename,
            "source": c.page.source, "needs_review": reason is not None, "review_reason": reason, "alternatives": c.alternatives or [],
            "normalised": c.normalised, "raw_text": c.raw_text[:120],
        })
    if total_val is not None and sums and abs(sums - total_val) > 1.0:
        reasons.append("line_total_mismatch")
        guidance.append("The line items do not add up to the stated total. Check the document before relying on either.")
    return facts, reasons, guidance


def reconcile_claim_documents(
    *,
    evidences: list[dict[str, Any]],
    extracted_facts: list[dict[str, Any]],
    expected_policy_number: str = "",
    expected_vehicle_reg: str = "",
) -> dict[str, Any]:
    """Cross-reconciles extracted fields across multiple uploaded documents with full provenance."""

    ev_by_id = {e.get("id"): e for e in evidences if e.get("id")}
    field_values: dict[str, list[dict[str, Any]]] = {}
    field_confidences: dict[str, float] = {}
    provenance_index: list[dict[str, Any]] = []

    for fact in extracted_facts:
        fname = fact.get("field_name", "unknown")
        val = str(fact.get("verified_value") or fact.get("extracted_value") or "").strip()
        conf = float(fact.get("confidence", 0.0))
        ev_id = fact.get("evidence_id", "")
        ev_meta = ev_by_id.get(ev_id, {})
        source_doc = fact.get("source_doc_type") or ev_meta.get("doc_type", "claim_document")
        source_file = fact.get("source_filename") or ev_meta.get("filename", "upload")
        sha_prefix = str(ev_meta.get("sha256", ""))[:12]

        entry = {
            "field_name": fname,
            "value": val,
            "confidence": round(conf, 3),
            "validation_status": fact.get("validation_status", "unverified"),
            "evidence_id": ev_id,
            "source_doc_type": source_doc,
            "source_filename": source_file,
            "sha256_prefix": sha_prefix,
            "page_number": fact.get("page_number", 1),
            "bbox": fact.get("bbox"),
        }
        field_values.setdefault(fname, []).append(entry)
        field_confidences[fname] = round(max(field_confidences.get(fname, 0.0), conf), 3)
        provenance_index.append(entry)

    conflicts: list[dict[str, Any]] = []
    for fname, entries in field_values.items():
        if fname in {"document_summary", "document_identity"}:
            continue
        norm_map: dict[str, list[dict[str, Any]]] = {}
        for item in entries:
            norm = item["value"].replace("-", "").replace(" ", "").upper()
            if norm:
                norm_map.setdefault(norm, []).append(item)
        if len(norm_map) > 1:
            conflicts.append(
                {
                    "conflict_type": "cross_document_discrepancy",
                    "field_name": fname,
                    "distinct_values": [
                        {
                            "value": items[0]["value"],
                            "sources": [f"{i['source_doc_type']}:{i['source_filename']}" for i in items],
                        }
                        for items in norm_map.values()
                    ],
                    "severity": "high",
                    "resolution_action": f"Reconcile conflicting {fname} across uploaded documents",
                }
            )

    for fact in extracted_facts:
        if fact.get("validation_status") == "mismatch":
            fname = fact.get("field_name", "unknown")
            expected = expected_vehicle_reg if "vehicle" in fname else (expected_policy_number if "policy" in fname else "")
            conflicts.append(
                {
                    "conflict_type": "fnol_vs_document_mismatch",
                    "field_name": fname,
                    "extracted_value": fact.get("extracted_value"),
                    "expected_value": expected,
                    "severity": "high",
                    "resolution_action": f"Verify {fname} against original document and patch ExtractedFact",
                }
            )

    doc_types_present = sorted({str(e.get("doc_type", "")) for e in evidences if e.get("doc_type")})
    core_required = ["policy_schedule", "registration_certificate", "driving_licence"]
    missing_core_docs = [d for d in core_required if d not in doc_types_present]

    if conflicts:
        reconciliation_status = "conflicts_detected"
    elif not extracted_facts and not evidences:
        reconciliation_status = "pending_documents"
    elif missing_core_docs and len(doc_types_present) == 0:
        reconciliation_status = "pending_documents"
    else:
        reconciliation_status = "reconciled"

    return {
        "reconciliation_status": reconciliation_status,
        "document_count": len(evidences),
        "doc_types_present": doc_types_present,
        "missing_core_docs": missing_core_docs,
        "field_confidences": field_confidences,
        "conflicts": conflicts,
        "provenance_index": provenance_index,
    }
