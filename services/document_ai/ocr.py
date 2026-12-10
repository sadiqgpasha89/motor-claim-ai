"""Replaceable OCR / text-layer adapter for claim documents.

`OcrAdapter.read(data, mime_type)` returns an `OcrDocument`: pages with real word boxes in page-pixel coordinates.
- Native PDFs: the text layer is read with pdfplumber. Boxes are the PDF's own word boxes scaled to RENDER_DPI. No OCR error is possible, so
  the word confidence is the fixed TEXT_LAYER_CONFIDENCE and the page says `source: native_text`.
- Scanned PDFs and images: pages are rendered (pdfium) or opened (Pillow), turned upright, deskewed, and read with Tesseract. Word confidence comes
  from the engine. Boxes are in the coordinate system of the upright, deskewed page image that `render_page()` returns, so a viewer can draw them.
- Plain text has no layout. It gets no boxes.
If the OCR engine is not installed, pages that need it raise `OcrUnavailable`. Callers must route those documents to a human.
"""
from __future__ import annotations

import hashlib
import io
import re
import shutil
from dataclasses import dataclass, field
from typing import Any, Optional, cast

import numpy as np
from PIL import Image, ImageOps

RENDER_DPI = 150
MAX_PAGES = 20
MAX_PIXELS = 40_000_000
TEXT_LAYER_CONFIDENCE = 0.97
OCR_ENGINE_TIMEOUT_S = 40
ADAPTER_VERSION = "ocr-adapter-v3"
SUPPORTED_IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp", "image/tiff", "image/bmp"}


class OcrUnavailable(Exception):
    """No OCR engine can read this page. The document needs a human."""


class OcrFailure(Exception):
    """The file could not be opened or read (corrupt, encrypted, too large)."""


@dataclass
class Word:
    text: str
    conf: float  # 0..1
    x: int
    y: int
    w: int
    h: int
    line: int = 0


@dataclass
class Page:
    number: int
    width: int
    height: int
    source: str  # native_text | ocr
    rotation_deg: int = 0  # clockwise degrees applied to make the page upright (0/90/180/270)
    skew_deg: float = 0.0  # small counter-rotation applied to straighten text
    words: list[Word] = field(default_factory=list)
    quality: dict[str, Any] = field(default_factory=dict)

    @property
    def mean_conf(self) -> Optional[float]:
        ws = [w.conf for w in self.words if w.text.strip()]
        return round(sum(ws) / len(ws), 3) if ws else None

    def meta(self) -> dict[str, Any]:
        return {"number": self.number, "width": self.width, "height": self.height, "dpi": RENDER_DPI, "source": self.source,
                "rotation_deg": self.rotation_deg, "skew_deg": self.skew_deg, "word_count": len(self.words), "mean_confidence": self.mean_conf,
                "quality": self.quality}


@dataclass
class OcrDocument:
    pages: list[Page]
    engine: str
    engine_version: str
    warnings: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join(line_text for p in self.pages for line_text in page_lines_text(p))

    @property
    def text_sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


def page_lines(page: Page) -> list[list[Word]]:
    """Words grouped into reading-order lines."""
    lines: dict[int, list[Word]] = {}
    for w in page.words:
        lines.setdefault(w.line, []).append(w)
    out = [sorted(ws, key=lambda w: w.x) for ws in lines.values()]
    return sorted(out, key=lambda ws: (min(w.y for w in ws), ws[0].x))


def page_lines_text(page: Page) -> list[str]:
    return [" ".join(w.text for w in ws) for ws in page_lines(page)]


# --- engine discovery ---------------------------------------------------------------------------------------------------------

def tesseract_available() -> bool:
    try:
        import pytesseract  # noqa: F401
    except ImportError:
        return False
    return shutil.which("tesseract") is not None


def tesseract_version() -> str:
    try:
        import pytesseract

        return str(pytesseract.get_tesseract_version())
    except Exception:
        return "unavailable"


# --- image helpers ------------------------------------------------------------------------------------------------------------

def _open_image(data: bytes) -> list[Image.Image]:
    try:
        img = Image.open(io.BytesIO(data))
        if img.width * img.height > MAX_PIXELS:
            raise OcrFailure("image is too large to process")
        frames = []
        n = getattr(img, "n_frames", 1)
        for i in range(min(n, MAX_PAGES)):
            img.seek(i)
            frame = ImageOps.exif_transpose(img.copy())
            frames.append(frame.convert("RGB"))
        return frames
    except OcrFailure:
        raise
    except Exception as exc:
        raise OcrFailure(f"image could not be opened ({type(exc).__name__})") from None


def _normalise_size(img: Image.Image) -> Image.Image:
    """Bring page images to about RENDER_DPI on A4 (1240 px wide) so boxes and quality limits mean the same thing for every input."""
    target_w = 1240
    if img.width < 700 or img.width > 2400:
        scale = target_w / img.width
        img = img.resize((max(1, int(img.width * scale)), max(1, int(img.height * scale))), Image.Resampling.LANCZOS)
    return img


def sharpness(img: Image.Image) -> float:
    """Variance of a Laplacian-like filter on a normalised grey page. Blurred pages score low."""
    g = np.asarray(ImageOps.grayscale(img).resize((1000, max(1, int(1000 * img.height / img.width)))), dtype=np.float32)
    lap = g[1:-1, 1:-1] * 4 - g[:-2, 1:-1] - g[2:, 1:-1] - g[1:-1, :-2] - g[1:-1, 2:]
    return float(lap.var())


def _skew_angle(img: Image.Image) -> float:
    """Projection-profile skew estimate in degrees (positive = text runs downward to the right). Searches -8..8."""
    g = ImageOps.grayscale(img)
    g.thumbnail((700, 700))
    arr = np.asarray(g, dtype=np.float32)
    if arr.std() < 5:
        return 0.0
    ink = Image.fromarray(((arr < arr.mean() - 0.5 * arr.std()) * 255).astype(np.uint8))
    best, best_score = 0.0, -1.0
    for step in range(-16, 17):
        a = step * 0.5
        prof = np.asarray(ink.rotate(a, resample=Image.Resampling.BILINEAR, fillcolor=0), dtype=np.float32).sum(axis=1)
        score = float(np.square(np.diff(prof)).sum())
        if score > best_score:
            best, best_score = a, score
    return best  # rotating by `best` (counter-clockwise, PIL) straightens the text


def rotate_clockwise(img: Image.Image, deg: int) -> Image.Image:
    return img.rotate(-deg, expand=True, fillcolor=(255, 255, 255)) if deg else img


def straighten(img: Image.Image, skew: float) -> Image.Image:
    return img.rotate(skew, resample=Image.Resampling.BICUBIC, expand=False, fillcolor=(255, 255, 255)) if abs(skew) >= 0.5 else img


def prepare(img: Image.Image) -> Image.Image:
    g = ImageOps.grayscale(img)
    lo, hi = cast(tuple[int, int], g.getextrema())
    return ImageOps.autocontrast(g) if hi - lo < 120 else g  # stretch only flat, washed-out pages. Stretching a clean noisy scan amplifies the noise


# --- Tesseract ----------------------------------------------------------------------------------------------------------------

def _tess_words(img: Image.Image, langs: str) -> list[Word]:
    import pytesseract

    d = pytesseract.image_to_data(prepare(img), lang=langs, config="--psm 6 -c preserve_interword_spaces=1", output_type=pytesseract.Output.DICT,
                                  timeout=OCR_ENGINE_TIMEOUT_S)
    words: list[Word] = []
    line_ids: dict[tuple[int, int, int], int] = {}
    for i, txt in enumerate(d["text"]):
        txt = (txt or "").strip()
        try:
            conf = float(d["conf"][i])
        except (TypeError, ValueError):
            conf = -1.0
        if not txt or conf < 0:
            continue
        key = (d["block_num"][i], d["par_num"][i], d["line_num"][i])
        lid = line_ids.setdefault(key, len(line_ids))
        words.append(Word(txt, round(conf / 100.0, 3), int(d["left"][i]), int(d["top"][i]), int(d["width"][i]), int(d["height"][i]), lid))
    return words


def _orientation_score(img: Image.Image, langs: str) -> float:
    small = img.copy()
    small.thumbnail((900, 900))
    ws = _tess_words(small, langs)
    return sum(w.conf for w in ws if w.conf >= 0.6 and len(w.text) >= 3)


def _upright(img: Image.Image, langs: str, first_pass: list[Word]) -> tuple[Image.Image, int]:
    """Try the four right angles when the first read is poor. Keep the one with the most confident words."""
    good = sum(1 for w in first_pass if w.conf >= 0.6 and len(w.text) >= 3)
    if good >= 25:
        return img, 0
    scores = {deg: _orientation_score(rotate_clockwise(img, deg), langs) for deg in (0, 90, 180, 270)}
    best = max(scores, key=lambda k: (scores[k], k == 0))
    return (rotate_clockwise(img, best), best) if best and scores[best] > scores[0] * 1.5 + 1 else (img, 0)


def _read_scanned_page(number: int, img: Image.Image, langs: str) -> Page:
    img = _normalise_size(img)
    quality = {"sharpness": round(sharpness(img), 1), "source_resolution": f"{img.width}x{img.height}"}
    first = _tess_words(img, langs)
    img, rot = _upright(img, langs, first)
    skew = _skew_angle(img)
    img = straighten(img, skew)
    words = _tess_words(img, langs) if (rot or abs(skew) >= 0.5 or not first) else first
    page = Page(number, img.width, img.height, "ocr", rotation_deg=rot, skew_deg=round(skew, 1), words=words, quality=quality)
    return page


# --- the adapter --------------------------------------------------------------------------------------------------------------

class OcrAdapter:
    """Read PDF, image and text input. One instance is cheap. Engines are looked up per call."""

    def __init__(self, languages: str = "eng") -> None:
        self.languages = languages

    def engine_label(self) -> tuple[str, str]:
        return ("tesseract+pdf-text-layer", f"tesseract {tesseract_version()}; pdfplumber; pypdfium2") if tesseract_available() \
            else ("pdf-text-layer-only", "tesseract not installed")

    def read(self, data: bytes, mime_type: str) -> OcrDocument:
        if mime_type == "application/pdf" or data[:5] == b"%PDF-":
            return self._read_pdf(data)
        if mime_type in SUPPORTED_IMAGE_MIMES or data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n":
            return self._read_images(data)
        raise OcrFailure(f"unsupported type {mime_type}")

    def _read_images(self, data: bytes) -> OcrDocument:
        if not tesseract_available():
            raise OcrUnavailable("The OCR engine is not installed, so this image cannot be read automatically.")
        pages = [_read_scanned_page(i + 1, f, self.languages) for i, f in enumerate(_open_image(data))]
        return OcrDocument(pages, "tesseract", tesseract_version())

    def _read_pdf(self, data: bytes) -> OcrDocument:
        import pdfplumber
        import pypdfium2 as pdfium

        warnings: list[str] = []
        pages: list[Page] = []
        engines = {"pdf-text-layer"}
        try:
            plumber = pdfplumber.open(io.BytesIO(data))
        except Exception as exc:
            raise OcrFailure(f"PDF could not be opened ({type(exc).__name__})") from None
        with plumber:
            n = len(plumber.pages)
            if n > MAX_PAGES:
                warnings.append(f"Only the first {MAX_PAGES} of {n} pages were read.")
            pdoc = None
            for i, pp in enumerate(plumber.pages[:MAX_PAGES]):
                scale = RENDER_DPI / 72.0
                native = pp.extract_words(keep_blank_chars=False, use_text_flow=False, x_tolerance=2, y_tolerance=3)
                useful = [w for w in native if re.search(r"[A-Za-z0-9]", w["text"])]
                if len(useful) >= 12:
                    page = Page(i + 1, int(round(float(pp.width) * scale)), int(round(float(pp.height) * scale)), "native_text")
                    tops: list[float] = []
                    for w in useful:
                        top = float(w["top"])
                        lid = next((j for j, t in enumerate(tops) if abs(t - top) <= 3.0), None)
                        if lid is None:
                            tops.append(top)
                            lid = len(tops) - 1
                        page.words.append(Word(w["text"], TEXT_LAYER_CONFIDENCE, int(round(float(w["x0"]) * scale)), int(round(top * scale)),
                                               int(round((float(w["x1"]) - float(w["x0"])) * scale)), int(round((float(w["bottom"]) - top) * scale)), lid))
                    page.quality = {"text_layer": True}
                    pages.append(page)
                    continue
                if not tesseract_available():
                    raise OcrUnavailable(f"Page {i + 1} is a scan and the OCR engine is not installed.")
                try:
                    pdoc = pdoc or pdfium.PdfDocument(data)
                    img = pdoc[i].render(scale=scale).to_pil().convert("RGB")
                except Exception as exc:
                    raise OcrFailure(f"page {i + 1} could not be rendered ({type(exc).__name__})") from None
                if img.width * img.height > MAX_PIXELS:
                    raise OcrFailure("page is too large to process")
                pages.append(_read_scanned_page(i + 1, img, self.languages))
                engines.add("tesseract")
        if not pages:
            raise OcrFailure("the PDF has no pages")
        name = "+".join(sorted(engines))
        return OcrDocument(pages, name, tesseract_version() if "tesseract" in engines else "n/a", warnings)


def render_page(data: bytes, mime_type: str, page_meta: dict[str, Any]) -> bytes:
    """The upright, deskewed page image that the stored boxes refer to, as PNG. `page_meta` is one entry of `Evidence.ocr_pages`."""
    n = int(page_meta["number"])
    if mime_type == "application/pdf" or data[:5] == b"%PDF-":
        import pypdfium2 as pdfium

        img = pdfium.PdfDocument(data)[n - 1].render(scale=RENDER_DPI / 72.0).to_pil().convert("RGB")
    else:
        img = _open_image(data)[n - 1]
    if page_meta.get("source") == "ocr":
        img = _normalise_size(img)
        img = straighten(rotate_clockwise(img, int(page_meta.get("rotation_deg", 0))), float(page_meta.get("skew_deg", 0.0)))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()
