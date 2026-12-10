"""Field extraction from OCR pages: values, page numbers, real word boxes and calibrated confidence.

Every fact carries the page number and the union box of the words it was read from. Confidence = word confidence (the OCR engine's own, or the fixed
text-layer value) x a format factor x a label factor. Nothing here marks a value `verified`. A regex match is `ocr_extracted`.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional, cast

from services.document_ai.ocr import OcrDocument, Page, Word, page_lines

THRESHOLDS_PATH = Path(__file__).resolve().parents[2] / "governance" / "document_extraction.json"

REG_RE = re.compile(r"\b([A-Z]{2})[-\s]?(\d{2})[-\s]?([A-Z]{1,3})[-\s]?(\d{4})\b")
VIN_RE = re.compile(r"\b[A-HJ-NPR-Z0-9]{15,17}\b")
DL_RE = re.compile(r"\b[A-Z]{2}\d{2}[-\s]?\d{4,11}\b")
POLICY_RE = re.compile(r"\b(?:POL-[A-Z0-9-]+|[A-Z]{2,6}/[A-Z0-9/-]{6,28}|\d{10,20})\b")
UIN_RE = re.compile(r"\b(?=[A-Z0-9]*[A-Z])(?=[A-Z0-9]*\d)[A-Z0-9]{12,25}\b")
DATE_RES = [
    (re.compile(r"\b(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{4})\b"), "dmy"),
    (re.compile(r"\b(\d{1,2})[ -]([A-Za-z]{3,9})[ ,-]+(\d{4})\b"), "dMy"),
]
MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
AMOUNT_RE = re.compile(r"(?:₹|Rs\.?|INR)?\s*(\d{1,3}(?:,\d{2,3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)\b")
LETTER_FOR_DIGIT = {"0": "O", "1": "I", "5": "S", "8": "B", "2": "Z"}
DIGIT_FOR_LETTER = {v: k for k, v in LETTER_FOR_DIGIT.items()}
UNTRUSTED_HINT = re.compile(r"(ignore|disregard|system prompt|you are now|approve|reject|assistant)", re.I)


@lru_cache(maxsize=1)
def thresholds() -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(THRESHOLDS_PATH.read_text(encoding="utf-8")))


def field_rule(name: str) -> dict[str, Any]:
    cfg = thresholds()
    key = "line_item" if name.startswith("line_item") else name
    return {**cfg["default"], **cfg["fields"].get(key, {})}


@dataclass
class Candidate:
    field_name: str
    value: str
    page: Page
    words: list[Word]
    format_factor: float = 1.0
    labelled: bool = True
    normalised: bool = False
    raw_text: str = ""
    alternatives: Optional[list] = None  # other labelled values of the same field in this document


def _line_text(ws: list[Word]) -> tuple[str, list[tuple[int, int, Word]]]:
    out: list[str] = []
    spans: list[tuple[int, int, Word]] = []
    pos = 0
    for w in ws:
        if out:
            pos += 1
        spans.append((pos, pos + len(w.text), w))
        out.append(w.text)
        pos += len(w.text)
    return " ".join(out), spans


def _words_for_span(spans: list[tuple[int, int, Word]], start: int, end: int) -> list[Word]:
    return [w for s, e, w in spans if e > start and s < end]


def union_box(words: list[Word], page: Page) -> dict[str, Any]:
    x0, y0 = min(w.x for w in words), min(w.y for w in words)
    x1, y1 = max(w.x + w.w for w in words), max(w.y + w.h for w in words)
    return {"x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0, "page_width": page.width, "page_height": page.height, "unit": "px", "dpi": 150}


def confidence_for(c: Candidate) -> float:
    base = min(w.conf for w in c.words) * 0.5 + (sum(w.conf for w in c.words) / len(c.words)) * 0.5 if c.words else 0.5
    return round(max(0.0, min(0.99, base * c.format_factor * (1.0 if c.labelled else 0.9) * (0.9 if c.normalised else 1.0))), 3)


# --- value parsers --------------------------------------------------------------------------------------------------------------

def parse_date(text: str) -> Optional[tuple[str, str]]:
    for rx, kind in DATE_RES:
        m = rx.search(text)
        if not m:
            continue
        try:
            if kind == "dmy":
                d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
            else:
                d, mo, y = int(m.group(1)), MONTHS.get(m.group(2)[:3].lower(), 0), int(m.group(3))
            return date(y, mo, d).isoformat(), m.group(0)
        except ValueError:
            continue
    return None


def parse_amount(text: str) -> Optional[tuple[str, str]]:
    ms = list(AMOUNT_RE.finditer(text))
    if not ms:
        return None
    m = ms[-1]
    raw = m.group(1).replace(",", "")
    try:
        return f"{float(raw):.2f}", m.group(0).strip()
    except ValueError:
        return None


def fix_registration(raw: str) -> tuple[Optional[str], bool]:
    """Strict plate format, or a plate that becomes strict after position-aware O/0, I/1, S/5, B/8 repairs."""
    s = re.sub(r"[^A-Z0-9]", "", raw.upper())
    m = REG_RE.fullmatch(s)
    if m:
        return "".join(m.groups()), False
    if len(s) < 9 or len(s) > 11:
        return None, False
    chars = list(s)
    # state letters at 0-1, district digits at 2-3, series letters, last four digits
    for i in (0, 1):
        chars[i] = LETTER_FOR_DIGIT.get(chars[i], chars[i])
    for i in (2, 3):
        chars[i] = DIGIT_FOR_LETTER.get(chars[i], chars[i])
    for i in range(len(chars) - 4, len(chars)):
        chars[i] = DIGIT_FOR_LETTER.get(chars[i], chars[i])
    for i in range(4, len(chars) - 4):
        chars[i] = LETTER_FOR_DIGIT.get(chars[i], chars[i])
    fixed = "".join(chars)
    m = REG_RE.fullmatch(fixed)
    return ("".join(m.groups()), True) if m else (None, False)


# --- label based extraction ------------------------------------------------------------------------------------------------------

LABELS: dict[str, list[str]] = {
    "policy_number": [r"policy\s*(?:no|number|#)\.?"],
    "uin": [r"\bUIN\b"],
    "insured_name": [r"name\s+of\s+(?:the\s+)?insured", r"insured(?:'s)?\s+name", r"\bowner(?:'s)?(?:\s+name)?\b", r"^\s*name\b", r"\binsured\b"],
    "vehicle_registration": [r"regn?\.?\s*(?:no|number)\.?", r"registration\s*(?:no|number)\.?", r"vehicle\s*(?:no|reg)\.?"],
    "vin_chassis": [r"chassis\s*(?:no|number)\.?", r"\bVIN\b"],
    "engine_number": [r"engine\s*(?:no|number)\.?"],
    "driving_licence_number": [r"(?:DL|licen[cs]e|driving\s+licen[cs]e)\s*(?:no|number)\.?"],
    "dl_valid_till": [r"valid\s*(?:till|upto|up\s+to|until)", r"validity"],
    "policy_start_date": [r"period\s+of\s+insurance\s+from", r"(?:policy\s+)?(?:start|from)\s+date", r"valid\s+from"],
    "policy_end_date": [r"(?:policy\s+)?(?:end|to)\s+date", r"\bto\b\s*(?=\d)"],
    "date_of_loss": [r"date\s+of\s+(?:loss|accident|incident)"],
    "estimate_total": [r"(?:grand\s+|estimate\s+)?total(?:\s+estimate)?"],
    "invoice_number": [r"invoice\s*(?:no|number|#)\.?"],
    "invoice_total": [r"(?:grand\s+)?total(?:\s+(?:amount|payable))?", r"net\s+payable"],
}
DOC_FIELDS: dict[str, list[str]] = {
    "policy_schedule": ["policy_number", "uin", "insured_name", "vehicle_registration", "vin_chassis", "engine_number", "policy_start_date", "policy_end_date"],
    "registration_certificate": ["vehicle_registration", "vin_chassis", "engine_number", "insured_name"],
    "driving_licence": ["driving_licence_number", "dl_valid_till", "insured_name"],
    "repair_estimate": ["vehicle_registration", "estimate_total"],
    "invoice": ["invoice_number", "invoice_total", "vehicle_registration"],
    "survey_report": ["vehicle_registration", "date_of_loss", "policy_number"],
    "fir": ["vehicle_registration", "date_of_loss"],
    "claim_document": ["policy_number", "vehicle_registration", "vin_chassis"],
}


def _after_label(line: str, spans, label_rx: str, page: Page, lines_after: list[tuple[str, list]]) -> Optional[tuple[str, list[Word]]]:
    m = re.search(label_rx, line, re.I)
    if not m:
        return None
    rest_start = m.end()
    while rest_start < len(line) and line[rest_start] in " :-–.=|":
        rest_start += 1
    rest = line[rest_start:]
    if rest.strip():
        return rest, _words_for_span(spans, rest_start, len(line))
    if lines_after:  # the value sits on the next line
        nl, nspans = lines_after[0]
        return nl, _words_for_span(nspans, 0, len(nl))
    return None


def _candidate(field: str, value_text: str, words: list[Word], page: Page, labelled: bool) -> Optional[Candidate]:
    t = value_text.strip()
    if field == "vehicle_registration":
        # the value is the first plate-like thing; allow a short run of tokens
        for n in (1, 2, 3, 4):
            seg = words[:n]
            plate, fixed = fix_registration(" ".join(w.text for w in seg))
            if plate:
                return Candidate(field, plate, page, seg, 1.0, labelled, normalised=fixed and page.source == "ocr", raw_text=" ".join(w.text for w in seg))
        return None
    if field == "vin_chassis":
        m = VIN_RE.search(t.upper().replace(" ", ""))
        if m:
            return Candidate(field, m.group(0), page, words, 1.0, labelled, raw_text=t)
        return None
    if field == "engine_number":
        m = re.search(r"[A-Z0-9]{6,20}", t.upper().replace(" ", ""))
        return Candidate(field, m.group(0), page, words, 0.9, labelled, raw_text=t) if m else None
    if field == "driving_licence_number":
        m = DL_RE.search(t.upper())
        return Candidate(field, m.group(0), page, words, 1.0, labelled, raw_text=t) if m else None
    if field == "policy_number":
        m = POLICY_RE.search(t.upper())
        return Candidate(field, m.group(0), page, words, 1.0 if m and m.group(0).startswith("POL-") else 0.9, labelled, raw_text=t) if m else None
    if field == "uin":
        m = UIN_RE.search(t.upper().replace(" ", ""))
        return Candidate(field, m.group(0), page, words, 1.0, labelled, raw_text=t) if m else None
    if field in ("policy_start_date", "policy_end_date", "dl_valid_till", "date_of_loss"):
        d = parse_date(t)
        return Candidate(field, d[0], page, words, 1.0, labelled, raw_text=d[1]) if d else None
    if field in ("estimate_total", "invoice_total"):
        a = parse_amount(t)
        return Candidate(field, a[0], page, words, 1.0, labelled, raw_text=a[1]) if a else None
    if field == "invoice_number":
        m = re.search(r"[A-Z0-9][A-Z0-9/-]{2,24}", t.upper())
        return Candidate(field, m.group(0), page, words, 0.95, labelled, raw_text=t) if m else None
    if field == "insured_name":
        name = re.split(r"\s{2,}|\||(?:\bPolicy\b)", t)[0].strip(" :-")
        if re.fullmatch(r"[A-Za-z][A-Za-z .'-]{2,60}", name):
            return Candidate(field, name, page, words[: len(name.split())], 0.95, labelled, raw_text=name)
        return None
    return None


def _scan_page(page: Page, wanted: list[str]) -> list[Candidate]:
    out: list[Candidate] = []
    rendered = [_line_text(ws) for ws in page_lines(page)]
    for idx, (line, spans) in enumerate(rendered):
        after = rendered[idx + 1: idx + 2]
        for field in wanted:
            for rx in LABELS.get(field, []):
                got = _after_label(line, spans, rx, page, after)
                if not got:
                    continue
                value_text, words = got
                if not words:
                    continue
                if field == "policy_start_date" and "period" in rx:  # "Period of insurance from A to B": the end date is on the same line
                    dates = [parse_date(s) for s in re.split(r"\bto\b", value_text, flags=re.I)]
                    if len(dates) >= 2 and dates[0] and dates[1]:
                        out.append(Candidate("policy_start_date", dates[0][0], page, words[: max(1, len(words) // 2)], 1.0, True, raw_text=dates[0][1]))
                        out.append(Candidate("policy_end_date", dates[1][0], page, words[len(words) // 2:], 1.0, True, raw_text=dates[1][1]))
                        continue
                c = _candidate(field, value_text, words, page, True)
                if c:
                    out.append(c)
                    break
    # unlabelled plates and policy numbers anywhere: lower confidence
    for line, spans in rendered:
        if "vehicle_registration" in wanted:
            for m in REG_RE.finditer(line.upper()):
                ws = _words_for_span(spans, m.start(), m.end())
                if ws:
                    out.append(Candidate("vehicle_registration", "".join(m.groups()), page, ws, 1.0, False, raw_text=m.group(0)))
        if "policy_number" in wanted:
            for m in re.finditer(r"\bPOL-[A-Z0-9-]+\b", line.upper()):
                ws = _words_for_span(spans, m.start(), m.end())
                if ws:
                    out.append(Candidate("policy_number", m.group(0), page, ws, 1.0, False, raw_text=m.group(0)))
    return out


def line_items(page: Page) -> list[Candidate]:
    """Table rows: some description text, then an amount at the end. Header and total rows are skipped."""
    items: list[Candidate] = []
    for ws in page_lines(page):
        line, spans = _line_text(ws)
        low = line.lower()
        if re.search(r"\b(total|subtotal|gst|tax|description|particulars|qty|amount|invoice|estimate|date)\b", low) and not re.search(r"[A-Za-z]{3,}.*\d", low):
            continue
        if re.match(r"\s*(sub\s*)?total|grand|gst|cgst|sgst|igst", low):
            continue
        m = re.search(r"^(?:\d{1,2}[.)]?\s+)?([A-Za-z][A-Za-z0-9 /&().,'-]{2,60}?)\s+(?:(\d{1,3})\s+)?(?:(\d[\d,]*\.\d{2})\s+)?(\d[\d,]*\.\d{2})\s*$", line)
        if not m:
            continue
        desc, qty, rate, amt = m.group(1).strip(" ."), m.group(2), m.group(3), m.group(4)
        if re.match(r"(?i)(sub)?total|grand", desc):
            continue
        value = " | ".join(p for p in [desc, f"qty {qty}" if qty else "", f"rate {rate.replace(',', '')}" if rate else "", f"amount {amt.replace(',', '')}"] if p)
        items.append(Candidate("line_item", value, page, ws, 1.0, True, raw_text=line))
    return items


def extract(doc: OcrDocument, doc_type: str) -> list[Candidate]:
    wanted = DOC_FIELDS.get(doc_type, DOC_FIELDS["claim_document"])
    cands: list[Candidate] = []
    for page in doc.pages:
        cands.extend(_scan_page(page, wanted))
        if doc_type in ("repair_estimate", "invoice"):
            cands.extend(line_items(page))
    # keep the best candidate per field (line items are all kept); labelled beats unlabelled, then confidence
    best: dict[str, Candidate] = {}
    result: list[Candidate] = []
    for c in cands:
        if c.field_name == "line_item":
            result.append(c)
            continue
        cur = best.get(c.field_name)
        key = (c.labelled, confidence_for(c))
        if cur is None or key > (cur.labelled, confidence_for(cur)):
            best[c.field_name] = c
    result.extend(best.values())
    for c in result:
        if c.field_name == "line_item":
            continue
        c.alternatives = sorted({o.value for o in cands if o.field_name == c.field_name and o.labelled and o.value != c.value})
    return result
