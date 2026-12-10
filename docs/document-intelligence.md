# Document intelligence: OCR, extraction and review

## What reads a document

`services/document_ai/ocr.py` is a replaceable adapter (`OcrAdapter.read(bytes, mime) -> OcrDocument`). It reads:

| Input | How |
|---|---|
| PDF with a text layer | The text layer through pdfplumber. Boxes are the PDF's own word boxes. No OCR error is possible, so the page is labelled `native_text` and words get a fixed confidence of 0.97. |
| Scanned PDF, JPEG, PNG, WebP, TIFF, BMP | Pages are rendered (pdfium) or opened (Pillow), turned upright (0/90/180/270), deskewed (about -8 to 8 degrees), and read with Tesseract (`OCR_LANGUAGES`, default `eng`; add the `hin` pack and set `eng+hin` for bilingual forms). Word confidence is the engine's. |
| Mixed PDFs | Each page is decided on its own. |
| Plain text, or text supplied by the caller | No layout, so no boxes (`bbox: null`) and the source is `plain_text` or `caller_text`. |

Limits: 20 pages, 40 million pixels per page, 40 s per OCR call. A corrupt, encrypted or oversize file is routed to a person (`unreadable_file`). If Tesseract is not installed, scans are routed to a person (`ocr_unavailable`) and text-layer PDFs still work. Nothing passes silently.

## Boxes

Every box is in page pixels at 150 dpi, in the frame of the upright, deskewed page image. `GET /api/v1/claims/{id}/evidence/{evidence_id}/pages/{n}` returns exactly that image, after re-checking the stored file against its SHA-256. The box carries `page_width`, `page_height`, `unit` and `dpi`, so a viewer scales it to any display size.

## Fields

Labelled fields are read from the lines of each page (`services/document_ai/fields.py`): policy number, UIN, insured or owner name, vehicle registration, chassis/VIN, engine number, policy start and end dates, driving licence number and validity, date of loss, estimate and invoice totals, invoice number and line items (description, quantity, rate, amount). Dates become ISO dates and amounts plain decimals. A plate that is wrong only by look-alike characters (O/0, I/1, S/5, B/8) is repaired by position and marked down. Fields with no label are accepted at lower confidence.

Confidence = engine word confidence (average and minimum of the words) x a format factor x a label factor (0.9 when unlabelled, 0.9 when repaired).

## Trust states

| `value_state` | Meaning |
|---|---|
| `ocr_extracted` | Read from the file. Nobody has checked it. |
| `cross_checked` | Equals the value on the claim record (policy number, registration). It is evidence, not verification. |
| `user_corrected` | A person changed it. |
| `verified` | A second person confirmed it against the original. The extractor and the last corrector cannot do this. A reason is required. |

A regex or format match alone never makes a value `verified`. Old rows marked `verified` by the earlier code were moved to `cross_checked` (or `user_corrected` when a person had touched them) by the migration.

## Review routing

`governance/document_extraction.json` holds, per field, a minimum confidence and whether the field is critical, plus the critical fields for each document type and the page quality limits. A fact is flagged (`needs_review`) when it is below its threshold, disagrees with the claim record, has a second different labelled value in the same document, or carries text that looks like an instruction. The document is routed to a person (`extraction_review.required`) for a missing critical field, an unreadable page (blur, little text, low engine confidence), line items that do not add up to the total, an unreadable file, or no OCR engine. The result lists guidance for recapture. The evidence status becomes `needs_manual_review`.

The thresholds were set on the synthetic fixtures. Re-tune them on real labelled documents before relying on them.

## Provenance and history

`Evidence` keeps the original file hash, the OCR engine and version, a hash of the extracted text, per-page geometry, rotation, skew and quality, and the review decision. Every correction or verification adds an append-only `extracted_fact_changes` row: previous and new value and state, actor and role, reason, the evidence hash and the engine version at the time. `GET .../evidence/{id}/facts` returns the facts with their boxes and history. The claim page shows the source page with the evidence highlighted, the state of each value, and the history.

## Tests and measured accuracy

`tests/fixtures/documents` holds ten synthetic documents built by `scripts/make_document_fixtures.py`: a native and a scanned two-page policy schedule (facts on page 2), an RC scan, the same RC rotated 90 degrees and skewed 4 degrees, a heavily blurred RC, a JPEG driving licence, a low-resolution licence, a native repair estimate, and a scanned invoice. `tests/integration/test_document_ocr.py` measures per-document-type exact-match accuracy (text layer: 100%; clean scans: at least 85% per type), checks that nothing wrong is accepted without review on any fixture, that confidence never exceeds measured accuracy, box overlap with the true location (IoU 0.35 or more) and ink under the stored box, page numbers, rotation and skew detection, routing of the blurred and low-resolution files, and the API history flow. CI installs Tesseract and sets `REQUIRE_OCR=1`, so the OCR tests cannot be skipped there.

## Limits

- The fixtures are synthetic, in English, in one layout style. Real Indian RCs, licences and handwritten or stamped documents will read worse. No real document was available.
- Indian-script text needs the Tesseract language pack and a real evaluation before it is trusted. This was not measured.
- Tables are read as lines with an amount at the end. Multi-line cells and skewed tables are not handled.
- Tesseract's confidence is conservative on identifiers: correct plates often score 0.8. The thresholds reflect that, so some correct reads go to a person.
- Tracked in `evals/` as before: the text-override path used by the eval harness has no layout. Its boxes are `null`.
- The viewer was type-checked (`tsc`) but not rendered in a browser.
- Photos of damage are not read for text. Damage assessment is issue 14.
