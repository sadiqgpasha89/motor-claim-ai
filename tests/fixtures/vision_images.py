"""Synthetic photographs for the vision tests. These are generated pictures, not real vehicles or real claims."""
from __future__ import annotations

import io

import numpy as np
from PIL import Image, ImageDraw, ImageFilter


def photo(seed: int = 1, w: int = 960, h: int = 720, *, blur: float = 0.0, brightness: float = 1.0, glare: float = 0.0, fmt: str = "PNG", exif_gps: bool = False) -> bytes:
    rng = np.random.default_rng(seed)
    base = rng.integers(40, 215, size=(h // 24, w // 24, 3), dtype=np.uint8)
    img = Image.fromarray(base).resize((w, h), Image.Resampling.BICUBIC)
    fine = rng.normal(0, 18, size=(h, w, 1))
    arr = np.clip(np.asarray(img, dtype=np.float32) + fine, 0, 255).astype(np.uint8)
    img = Image.fromarray(arr)
    d = ImageDraw.Draw(img)
    for _ in range(14):
        x0, y0 = int(rng.integers(0, w - 80)), int(rng.integers(0, h - 80))
        d.rectangle([x0, y0, x0 + int(rng.integers(40, 260)), y0 + int(rng.integers(30, 180))], outline=(int(rng.integers(0, 255)),) * 3, width=3)
    if blur:
        img = img.filter(ImageFilter.GaussianBlur(blur))
    if brightness != 1.0:
        img = Image.fromarray(np.clip(np.asarray(img, dtype=np.float32) * brightness, 0, 255).astype(np.uint8))
    if glare:
        side = int((glare * w * h) ** 0.5)
        ImageDraw.Draw(img).rectangle([w // 4, h // 4, w // 4 + side, h // 4 + side], fill=(255, 255, 255))
    buf = io.BytesIO()
    if fmt == "JPEG":
        exif = None
        if exif_gps:
            ex = Image.Exif()
            ex[0x010F] = "TestCam"  # Make
            ex[0x8825] = {1: "N", 2: (19.0, 4.0, 0.0), 3: "E", 4: (72.0, 52.0, 0.0)}  # GPS IFD
            exif = ex
        img.save(buf, "JPEG", quality=92, **({"exif": exif} if exif else {}))
    else:
        img.save(buf, fmt)
    return buf.getvalue()


def recompressed(data: bytes, scale: float = 0.5, quality: int = 60) -> bytes:
    img = Image.open(io.BytesIO(data)).convert("RGB")
    img = img.resize((int(img.size[0] * scale), int(img.size[1] * scale)), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return buf.getvalue()
