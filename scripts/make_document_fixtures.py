"""Build the golden document fixtures (synthetic data only) and their ground truth.

Run: python scripts/make_document_fixtures.py   (needs Pillow, reportlab and a TrueType font)
Output: tests/fixtures/documents/*.{pdf,png,jpg} and truth.json
Truth boxes are in the page-pixel frame of an upright A4 page at 150 dpi (1240 x 1754), the same frame the extractor reports.
"""
from __future__ import annotations

import io
import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas

OUT = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "documents"
S = 150 / 72  # points to pixels
W, H = 1240, 1754
FONT_PATHS = ["/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]
FONT_SIZE_PT = 12

# (label, value, field) rows. A row with field None is plain text. y is assigned from the row index.
POLICY_P1 = [("", "POLICY SCHEDULE - PRIVATE CAR PACKAGE POLICY", None), ("Policy No:", "POL-IN-DEMO-2026-1001", "policy_number"),
             ("UIN:", "IRDAP12345V012021", "uin"), ("Name of Insured:", "Asha Rao", "insured_name"),
             ("Registration No:", "MH02AB1234", "vehicle_registration"),
             ("Period of Insurance from", "01/04/2026 to 31/03/2027", "period"),
             ("", "Insured's Declared Value 780000   Premium 18250", None), ("", "SYNTHETIC SAMPLE - NOT A REAL DOCUMENT", None)]
POLICY_P2 = [("", "VEHICLE DETAILS", None), ("Chassis No:", "MA3EWDE1S00123456", "vin_chassis"), ("Engine No:", "K12MN1234567", "engine_number"),
             ("", "General exclusions and conditions apply as printed in the policy wording provided with this schedule.", None),
             ("", "Any claim must be notified to the insurer within seven days of the loss.", None), ("", "SYNTHETIC SAMPLE - NOT A REAL DOCUMENT", None)]
RC = [("", "CERTIFICATE OF REGISTRATION", None), ("Regn No:", "MH02AB1234", "vehicle_registration"), ("Chassis No:", "MA3EWDE1S00123456", "vin_chassis"),
      ("Engine No:", "K12MN1234567", "engine_number"), ("Owner:", "Asha Rao", "insured_name"), ("Registering Authority: RTO Mumbai West", "", None),
      ("", "SYNTHETIC SAMPLE - NOT A REAL DOCUMENT", None)]
DL = [("", "DRIVING LICENCE - Transport Department", None), ("DL No:", "MH12 20190001234", "driving_licence_number"), ("Name:", "Asha Rao", "insured_name"),
      ("Valid till:", "14/08/2039", "dl_valid_till"), ("", "Authorised to drive: LMV  MCWG", None), ("", "SYNTHETIC SAMPLE - NOT A REAL DOCUMENT", None)]
ESTIMATE = [("", "REPAIR ESTIMATE - Sunrise Auto Garage", None), ("Vehicle No:", "MH02AB1234", "vehicle_registration"), ("", "Description   Qty   Rate   Amount", None),
            ("", "Front bumper replace 1 12500.00 12500.00", "line_item"), ("", "Headlamp assembly left 1 8400.00 8400.00", "line_item"),
            ("", "Paint and labour 1 15600.00 15600.00", "line_item"), ("Grand Total:", "36500.00", "estimate_total"), ("", "SYNTHETIC SAMPLE - NOT A REAL DOCUMENT", None)]
INVOICE = [("", "TAX INVOICE - Sunrise Auto Garage  GSTIN 27ABCDE1234F1Z5", None), ("Invoice No:", "INV-2026-0457", "invoice_number"),
           ("Vehicle No:", "MH02AB1234", "vehicle_registration"), ("", "Front bumper replace 1 12500.00 12500.00", "line_item"),
           ("", "Headlamp assembly left 1 8400.00 8400.00", "line_item"), ("", "Paint and labour 1 15600.00 15600.00", "line_item"),
           ("Grand Total:", "36500.00", "invoice_total"), ("", "SYNTHETIC SAMPLE - NOT A REAL DOCUMENT", None)]

TOP_PT, STEP_PT, LEFT_PT, VALUE_GAP_PT = 90, 34, 56, 6


def _font(size_px: int) -> ImageFont.FreeTypeFont:
    for p in FONT_PATHS:
        if Path(p).exists():
            return ImageFont.truetype(p, size_px)
    raise SystemExit("No TrueType font found")


def _truth_rows(rows, measure):
    truth = []
    for i, (label, value, field) in enumerate(rows):
        y_pt = TOP_PT + i * STEP_PT
        lw = measure(label + " ") if label else 0
        x_pt = LEFT_PT + lw + (VALUE_GAP_PT if label else 0)
        vw = measure(value)
        if field:
            truth.append({"field": field, "value": value, "x": x_pt * S, "y": (y_pt - FONT_SIZE_PT * 0.1) * S, "w": vw * S, "h": FONT_SIZE_PT * 1.25 * S, "row": i})
    return truth


def _fields(rows, page_no, measure):
    out = []
    for t in _truth_rows(rows, measure):
        f, v = t["field"], t["value"]
        if f == "period":
            a, b = v.split(" to ")
            wa = measure(a + " ")
            out.append({"field": "policy_start_date", "value": "2026-04-01", "page": page_no, "bbox": [t["x"], t["y"], measure(a) * S, t["h"]]})
            out.append({"field": "policy_end_date", "value": "2027-03-31", "page": page_no, "bbox": [t["x"] + (wa + measure("to ")) * S, t["y"], measure(b) * S, t["h"]]})
            continue
        if f == "dl_valid_till":
            v = "2039-08-14"
        if f in ("estimate_total", "invoice_total"):
            pass
        if f == "line_item":
            d, rest = v.rsplit(" ", 3)[0], v.rsplit(" ", 3)[1:]
            v = f"{d} | qty {rest[0]} | rate {rest[1]} | amount {rest[2]}"
        out.append({"field": f, "value": v, "page": page_no, "bbox": [t["x"], t["y"], t["w"], t["h"]]})
    return out


def _pdf_native(name: str, pages):
    c = canvas.Canvas(str(OUT / name), pagesize=A4, pageCompression=0)
    c.setTitle(name)
    c.setCreationDate(None) if hasattr(c, "setCreationDate") else None
    for rows in pages:
        c.setFont("Helvetica", FONT_SIZE_PT)
        for i, (label, value, _f) in enumerate(rows):
            y = 842 - (TOP_PT + i * STEP_PT) - FONT_SIZE_PT
            x = LEFT_PT
            if label:
                c.drawString(x, y, label)
                x += stringWidth(label + " ", "Helvetica", FONT_SIZE_PT) + VALUE_GAP_PT
            c.drawString(x, y, value)
        c.showPage()
    c.save()


def _render_scan(rows) -> Image.Image:
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    font = _font(int(FONT_SIZE_PT * S))
    for i, (label, value, _f) in enumerate(rows):
        y = (TOP_PT + i * STEP_PT) * S
        x = LEFT_PT * S
        if label:
            d.text((x, y), label, font=font, fill=(20, 20, 20))
            x += font.getlength(label + " ") + VALUE_GAP_PT * S
        d.text((x, y), value, font=font, fill=(20, 20, 20))
    return img


def _scan_measure(font):
    return lambda t: font.getlength(t) / S


def _pdf_measure(t: str) -> float:
    return stringWidth(t, "Helvetica", FONT_SIZE_PT)


def _noise(img: Image.Image, seed: int, amount: float = 8.0) -> Image.Image:
    import numpy as np

    rng = np.random.default_rng(seed)
    a = np.asarray(img).astype("float32") + rng.normal(0, amount, (img.height, img.width, 1))
    return Image.fromarray(a.clip(0, 255).astype("uint8"))


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    scan_font = _font(int(FONT_SIZE_PT * S))
    sm = _scan_measure(scan_font)
    truth: dict[str, dict] = {}

    _pdf_native("policy_native.pdf", [POLICY_P1, POLICY_P2])
    truth["policy_native.pdf"] = {"doc_type": "policy_schedule", "kind": "native_pdf", "fields": _fields(POLICY_P1, 1, _pdf_measure) + _fields(POLICY_P2, 2, _pdf_measure)}

    pages = [_render_scan(POLICY_P1), _render_scan(POLICY_P2)]
    pages = [_noise(p, 1 + i, 4) for i, p in enumerate(pages)]
    pages[0].save(OUT / "policy_scan.pdf", "PDF", resolution=150.0, save_all=True, append_images=pages[1:])
    truth["policy_scan.pdf"] = {"doc_type": "policy_schedule", "kind": "scanned_pdf", "fields": _fields(POLICY_P1, 1, sm) + _fields(POLICY_P2, 2, sm)}

    rc = _noise(_render_scan(RC), 11, 4).convert("L")
    rc.save(OUT / "rc_scan.png")
    truth["rc_scan.png"] = {"doc_type": "registration_certificate", "kind": "scanned_image", "fields": _fields(RC, 1, sm)}
    rc.rotate(-90, expand=True).save(OUT / "rc_rotated90.png")  # a phone photo taken sideways: content turned 90 degrees clockwise
    truth["rc_rotated90.png"] = {"doc_type": "registration_certificate", "kind": "rotated_90", "fields": _fields(RC, 1, sm)}
    rc.rotate(4, resample=Image.BICUBIC, fillcolor=255).save(OUT / "rc_skewed.png")
    truth["rc_skewed.png"] = {"doc_type": "registration_certificate", "kind": "skewed_4deg", "fields": _fields(RC, 1, sm)}
    rc.filter(ImageFilter.GaussianBlur(5)).save(OUT / "rc_blurred.png")
    truth["rc_blurred.png"] = {"doc_type": "registration_certificate", "kind": "blurred", "fields": _fields(RC, 1, sm)}

    buf = io.BytesIO()
    _noise(_render_scan(DL), 21, 6).save(buf, "JPEG", quality=55)
    (OUT / "dl_scan.jpg").write_bytes(buf.getvalue())
    truth["dl_scan.jpg"] = {"doc_type": "driving_licence", "kind": "jpeg_scan", "fields": _fields(DL, 1, sm)}
    low = _render_scan(DL).resize((int(W * 0.55), int(H * 0.55)), Image.LANCZOS)
    _noise(low, 22, 14).filter(ImageFilter.GaussianBlur(1.2)).save(OUT / "dl_lowres.png")
    truth["dl_lowres.png"] = {"doc_type": "driving_licence", "kind": "low_resolution", "fields": _fields(DL, 1, sm)}

    _pdf_native("estimate_native.pdf", [ESTIMATE])
    truth["estimate_native.pdf"] = {"doc_type": "repair_estimate", "kind": "native_pdf", "fields": _fields(ESTIMATE, 1, _pdf_measure)}
    _noise(_render_scan(INVOICE), 31, 4).convert("L").save(OUT / "invoice_scan.png")
    truth["invoice_scan.png"] = {"doc_type": "invoice", "kind": "scanned_image", "fields": _fields(INVOICE, 1, sm)}

    for t in truth.values():
        for f in t["fields"]:
            f["bbox"] = [round(v, 1) for v in f["bbox"]]
    (OUT / "truth.json").write_text(json.dumps({"page_px": [W, H], "dpi": 150, "documents": truth}, indent=1) + "\n")
    print("wrote", len(truth), "fixtures to", OUT)


if __name__ == "__main__":
    main()
