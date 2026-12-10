# Vision-based damage assessment

This page says what the damage assessment does, what it does not do, and what has and has not been evaluated. Read the last section before relying on it.

## What happens to a photo

1. **Forensics** (`services/damage_ai/vision/forensics.py`). Each stored photo is re-hashed against the hash recorded at upload. A changed file is excluded as tampered. Sharpness, exposure, contrast, glare and resolution are measured from the pixels. A photo is `good`, `poor` or `recapture`. File names are not used.
2. **Duplicates.** Identical files and near-duplicates (resized or recompressed copies, by perceptual hash) are reported as an inconsistency.
3. **Vision model** (`adapter.py`, through the model gateway). Photos that are not `recapture` are fixed for orientation, stripped of metadata (EXIF location and device data), capped at 1568 px and re-encoded, then sent in one call. The call has the gateway's timeout, retries, circuit breaker, daily budgets and signed release approval. In stub mode there is no vision model, and no call is made.
4. **Strict validation.** The model returns, per image, a view and a list of detections: component, side, damage class, severity, `observed` or `inferred`, a normalised box, a confidence and an `occluded` flag. A detection that fails validation is dropped and counted. An `observed` detection with no box is rejected. Text in a photo or in the model's description is data, not an instruction; a description that carries an instruction is withheld and numbers that look like phone numbers are masked.
5. **Calibration and routing** (`policy.py`, `governance/damage_vision.json`). Each detection ends in one route:
   - `recapture`: the photo is too poor to support a finding.
   - `abstain`: calibrated confidence is below the component's abstain threshold. It is not reported as a finding; it is listed so a person looks at that region.
   - `human_review`: reported, but a person must confirm it. This is the route for inferred damage, occluded components, poor photos, low confidence and **every severe finding**.
   - `accepted_advisory`: reported as an advisory observation. A person still confirms before an estimate is used.
6. **Assessment** (`assessor.py`). Observations come from the detections. Each one carries the photo, the region, the detection id, the model provenance, `evidence_basis: image_detection`, and `observed` versus `inferred` kept apart. Inferred damage is never costed as confirmed. A component with no rate-card part is reported but not costed.

## What is never decided automatically

Beyond repair, total loss, rejection, structural integrity, roadworthiness and confirmed hidden damage. The list lives in `governance/damage_vision.json` (`never_automatic`). Every assessment carries `automated_determinations.made = []` and the blocked list. A person decides these.

## Provenance kept

Per detection: image evidence id and hash, box, raw and calibrated confidence with the factors that moved it, route and reasons. Per analysis: provider, requested and response model, model version, prompt version, preprocessing version, original and sent image hashes, gateway invocation id, model-output hash, calibration status and thresholds version. Per stored finding (`damage_assessments`): the basis, route, `needs_human_confirmation` and the provenance. Reviewer changes go to the append-only `damage_assessment_changes` table with the previous and corrected values, a required reason, the person, and the hashes of the photographs they looked at (`GET /claims/{id}/damage-assessments/{aid}/history`).

## Failing closed

- **Live provider, no usable analysis** (model down, not approved, budget used, malformed answer): there are no image findings. Any keyword-derived observation is labelled `claim_text_and_filename_heuristic`, needs a person, and the claim routes to a human assessor.
- **Every photo needs a recapture:** the model is not called, and a recapture is requested.
- **Stub mode** (demonstration): there is no vision model. The old keyword and file-name path still runs so demonstrations work. It is labelled `demo_heuristic_only` and `claim_text_and_filename_heuristic`, and the UI says it is not image-backed.

## What has and has not been evaluated

**Not done: a labelled real evaluation.** No labelled set of real claim photographs and no real vision model were available when this was built. Therefore:

- No accuracy, precision, recall or calibration claim is made about any real model. `calibration.status` is `uncalibrated`: model confidence is shrunk by a fixed factor and further by photo quality, occlusion and single-view factors. Every number in `governance/damage_vision.json` was set by judgement and on synthetic pictures.
- The forensics thresholds (sharpness, brightness, glare) were checked on generated images only. Real photographs of vehicles have different statistics. Re-tune them on real uploads.
- Tests use generated pictures and a scripted model. They prove the plumbing and the guardrails, not how well a model sees damage.
- Angle and view completeness come from the model's reading of each picture. Its accuracy is unmeasured.
- The cross-photo check compares severity of the same component across photos and finds near-duplicates. It does not check that two photos show the same vehicle.

**How to evaluate for real.** `evals/vision_eval.py` computes per-component precision, recall and F1 at IoU 0.5, a severity confusion matrix, expected calibration error, route counts and the share of `accepted_advisory` findings that were wrong. It marks a report usable for calibration or release only when the manifest says `kind: real` and has at least 300 images and 30 labels per component. Synthetic or small sets still produce numbers, with the limit stated. `fit_calibration` refuses anything else. Run it on consented, labelled claim photographs, then write the fitted bins into `governance/damage_vision.json` and set `calibration.status` to `calibrated` with the report attached. The format is in `evals/templates/damage_vision_manifest.example.json`.

## Open work

Per-process budgets and the in-memory invocation log (see `docs/model-gateway.md`); a labelled evaluation set and the first real calibration; multi-vehicle identity checks across photos; segmentation masks (boxes only today); an external release gate that requires a real report before a vision model is enabled.
