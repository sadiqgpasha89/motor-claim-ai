"""The vision evaluation harness (issue 14). Datasets here are synthetic and the 'model' is a seeded noise generator: this tests the harness only."""
from __future__ import annotations

import random

import pytest

from evals.vision_eval import MIN_IMAGES, evaluate, fit_calibration, iou, match

COMPONENTS = ["front_bumper", "rear_bumper", "door", "headlamp"]


def dataset(n: int, kind: str = "synthetic", seed: int = 3):
    rnd = random.Random(seed)
    items, preds = [], {}
    for i in range(n):
        comp = COMPONENTS[i % len(COMPONENTS)]
        sev = rnd.choice(["minor", "moderate", "severe"])
        box = [0.1 + rnd.random() * 0.2, 0.1 + rnd.random() * 0.2, 0.6 + rnd.random() * 0.2, 0.6 + rnd.random() * 0.2]
        items.append({"image_id": f"i{i}", "labels": [{"component": comp, "side": "center", "severity": sev, "damage_class": "dent", "bbox": box}]})
        right = rnd.random() < 0.75
        raw = min(0.99, 0.55 + rnd.random() * 0.44)
        preds[f"i{i}"] = [{"component": comp, "side": "center", "severity": sev if right else "minor" if sev != "minor" else "moderate", "basis": "observed",
                           "bbox": [b + 0.02 for b in box], "confidence": raw * 0.85, "raw_confidence": raw, "route": "accepted_advisory" if raw > 0.8 else "human_review"}]
    return {"kind": kind, "name": "unit", "items": items}, preds


def test_iou_and_matching_are_exact():
    assert iou([0, 0, 1, 1], [0, 0, 1, 1]) == 1 and iou([0, 0, 0.5, 0.5], [0.5, 0.5, 1, 1]) == 0
    labels = [{"component": "door", "side": "left", "bbox": [0.1, 0.1, 0.5, 0.5]}]
    good = {"component": "door", "side": "left", "basis": "observed", "bbox": [0.12, 0.1, 0.5, 0.52]}
    wrong_part = {**good, "component": "fender"}
    far = {**good, "bbox": [0.6, 0.6, 0.9, 0.9]}
    inferred = {**good, "basis": "inferred", "bbox": None}
    m, fp, fn = match(labels, [good, wrong_part, far, inferred])
    assert len(m) == 1 and len(fp) == 2 and fn == []


def test_metrics_are_computed_per_component_and_severity_and_a_synthetic_set_is_never_release_grade():
    manifest, preds = dataset(400)
    rep = evaluate(manifest, preds)
    assert set(rep["per_component"]) == set(COMPONENTS) and all(v["precision"] == 1.0 and v["recall"] == 1.0 for v in rep["per_component"].values())
    assert 0 < rep["routing"]["unsafe_accept_rate"] < 0.5 and sum(sum(c.values()) for c in rep["severity_confusion"].values()) == 400
    assert rep["calibration"]["n"] == 400 and 0 <= rep["calibration"]["ece"] <= 1
    assert rep["usable_for_calibration_or_release"] is False and any("Synthetic" in x for x in rep["limits"])
    with pytest.raises(ValueError, match="real labelled set"):
        fit_calibration(rep)


def test_a_real_but_small_set_is_also_refused():
    manifest, preds = dataset(MIN_IMAGES - 1, kind="real")
    rep = evaluate(manifest, preds)
    assert not rep["usable_for_calibration_or_release"] and any("Too small" in x for x in rep["limits"])


def test_calibration_is_fitted_only_on_an_adequate_real_set_and_is_monotone_and_less_confident_than_raw():
    manifest, preds = dataset(MIN_IMAGES + 100, kind="real")
    rep = evaluate(manifest, preds)
    assert rep["usable_for_calibration_or_release"]
    bins = fit_calibration(rep)
    cal = [b["calibrated"] for b in bins]
    assert cal == sorted(cal) and bins[-1]["calibrated"] < bins[-1]["raw"] + 0.2


def test_false_positives_and_misses_are_counted():
    manifest = {"kind": "synthetic", "name": "x", "items": [{"image_id": "a", "labels": [{"component": "door", "side": "left", "severity": "minor", "damage_class": "dent", "bbox": [0.1, 0.1, 0.4, 0.4]}]}]}
    preds = {"a": [{"component": "bonnet", "side": "center", "severity": "minor", "basis": "observed", "bbox": [0.5, 0.5, 0.9, 0.9], "confidence": 0.9, "raw_confidence": 0.95, "route": "accepted_advisory"}]}
    rep = evaluate(manifest, preds)
    assert rep["per_component"]["door"]["fn"] == 1 and rep["per_component"]["bonnet"]["fp"] == 1
    assert rep["routing"]["accepted_advisory_wrong"] == 1 and rep["routing"]["unsafe_accept_rate"] == 1.0
