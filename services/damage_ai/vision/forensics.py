"""Measured image forensics. Everything here is computed from the pixels, never from a filename.

Outputs per image: size, sharpness (variance of a Laplacian), exposure, contrast, glare, a perceptual hash for near-duplicate
detection and a quality verdict (good, poor or recapture) with plain reasons. A file that cannot be decoded is a recapture.
"""
from __future__ import annotations

import hashlib
import io
from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np
from PIL import Image, ImageOps

from services.damage_ai.vision.policy_config import config

Image.MAX_IMAGE_PIXELS = 60_000_000


@dataclass
class ImageForensics:
    sha256: str
    decodable: bool
    width: int = 0
    height: int = 0
    sharpness: float = 0.0
    mean_luma: float = 0.0
    contrast_std: float = 0.0
    glare_fraction: float = 0.0
    dhash: str = ""
    quality: str = "recapture"  # good | poor | recapture
    quality_score: float = 0.0
    issues: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _dhash(gray: Image.Image) -> str:
    small = np.asarray(gray.resize((9, 8), Image.Resampling.LANCZOS), dtype=np.int16)
    bits = (small[:, 1:] > small[:, :-1]).flatten()
    return f"{int(''.join('1' if b else '0' for b in bits), 2):016x}"


def hamming(a: str, b: str) -> int:
    if not a or not b:
        return 64
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def _laplacian_variance(gray: np.ndarray) -> float:
    g = gray.astype(np.float32)
    lap = -4 * g[1:-1, 1:-1] + g[:-2, 1:-1] + g[2:, 1:-1] + g[1:-1, :-2] + g[1:-1, 2:]
    return float(lap.var())


def analyze(data: bytes) -> ImageForensics:
    cfg = config()["forensics"]
    sha = hashlib.sha256(data).hexdigest()
    try:
        opened = Image.open(io.BytesIO(data))
        opened.load()
        rgb = ImageOps.exif_transpose(opened).convert("RGB")
    except Exception:
        return ImageForensics(sha256=sha, decodable=False, issues=["File could not be decoded as an image"])
    w, h = rgb.size
    scale = cfg["analysis_max_side"] / max(w, h)
    work = rgb.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.Resampling.LANCZOS) if scale < 1 else rgb
    arr = np.asarray(work, dtype=np.uint8)
    gray_img = work.convert("L")
    gray = np.asarray(gray_img, dtype=np.uint8)
    sharp = _laplacian_variance(gray) if min(gray.shape) > 3 else 0.0
    mean_luma = float(gray.mean())
    std = float(gray.std())
    glare = float((arr.min(axis=2) >= 250).mean())

    recapture: list[str] = []
    poor: list[str] = []
    if w < cfg["min_width"] or h < cfg["min_height"]:
        poor.append(f"Resolution {w}x{h} is below {cfg['min_width']}x{cfg['min_height']}")
    if sharp < cfg["recapture_sharpness_below"]:
        recapture.append(f"Image is out of focus or motion-blurred (sharpness {sharp:.0f})")
    elif sharp < cfg["poor_sharpness_below"]:
        poor.append(f"Image is soft (sharpness {sharp:.0f})")
    if mean_luma < cfg["recapture_mean_luma_below"]:
        recapture.append(f"Image is too dark (mean luma {mean_luma:.0f})")
    elif mean_luma > cfg["recapture_mean_luma_above"]:
        recapture.append(f"Image is overexposed (mean luma {mean_luma:.0f})")
    elif mean_luma < cfg["poor_mean_luma_below"]:
        poor.append(f"Image is dim (mean luma {mean_luma:.0f})")
    if std < cfg["recapture_contrast_std_below"]:
        recapture.append(f"Image is flat, with almost no contrast (std {std:.0f})")
    if glare > cfg["recapture_glare_fraction_above"]:
        recapture.append(f"Large blown-out glare area ({glare:.0%} of the frame)")
    elif glare > cfg["poor_glare_fraction_above"]:
        poor.append(f"Glare covers {glare:.0%} of the frame")

    if recapture:
        quality, score = "recapture", 0.35
    elif poor:
        quality, score = "poor", 0.62
    else:
        quality, score = "good", 0.9
    return ImageForensics(sha, True, w, h, round(sharp, 2), round(mean_luma, 2), round(std, 2), round(glare, 4), _dhash(gray_img),
                          quality, score, recapture + poor)


def near_duplicates(items: list[tuple[str, ImageForensics]]) -> list[dict[str, Any]]:
    """Pairs of images that are the same file or visually the same picture (resized, recompressed or lightly edited)."""
    limit = config()["forensics"]["duplicate_hamming_at_most"]
    out: list[dict[str, Any]] = []
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            (ida, fa), (idb, fb) = items[i], items[j]
            if not (fa.decodable and fb.decodable):
                continue
            if fa.sha256 == fb.sha256:
                out.append({"a": ida, "b": idb, "kind": "identical_file", "hamming": 0})
                continue
            d = hamming(fa.dhash, fb.dhash)
            if d <= limit:
                out.append({"a": ida, "b": idb, "kind": "near_duplicate", "hamming": d})
    return out
