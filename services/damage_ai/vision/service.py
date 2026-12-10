"""Loads a claim's stored photos, checks each against its recorded hash and runs the vision pipeline."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable, Optional

from packages.config import get_settings
from services.damage_ai.vision.pipeline import EvidenceImage, analyze_images


def load_vision_analysis(evidences: Iterable[Any], *, claim_context: Optional[dict[str, Any]] = None) -> Optional[dict[str, Any]]:
    """Returns None in stub mode, where there is no vision model and the demo heuristics stay labelled as such.

    In every live mode it returns an analysis dict, even when the model is unavailable, so the assessor fails closed to a person.
    A missing or changed file becomes an unusable photo; it never silently disappears.
    """
    if get_settings().ai_provider_mode == "stub":
        return None
    images: list[EvidenceImage] = []
    for ev in evidences:
        if not str(ev.mime_type).startswith("image/"):
            continue
        try:
            data = Path(ev.storage_path).read_bytes()
        except OSError:
            data = b""
        images.append(EvidenceImage(evidence_id=ev.id, filename=ev.filename, data=data, expected_sha256=ev.sha256))
    return analyze_images(images, claim_context=claim_context)
