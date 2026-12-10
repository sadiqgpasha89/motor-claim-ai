"""Strict schema for vision model output and the fixed vocabulary the platform understands. Unknown values are rejected, not guessed."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

Component = Literal["front_bumper", "rear_bumper", "bonnet", "windshield", "headlamp", "tail_lamp", "fender", "door", "side_mirror", "other"]
Side = Literal["left", "right", "center", "unknown"]
DamageClass = Literal["scratch", "dent", "crack", "shatter", "deformation", "tear", "missing_part", "paint_loss", "other"]
Severity = Literal["minor", "moderate", "severe"]
Basis = Literal["observed", "inferred"]
View = Literal["front", "rear", "left", "right", "front_left", "front_right", "rear_left", "rear_right", "underbody", "odometer",
               "vin_plate", "interior", "closeup", "unknown", "not_a_vehicle"]

COMPONENTS = ("front_bumper", "rear_bumper", "bonnet", "windshield", "headlamp", "tail_lamp", "fender", "door", "side_mirror", "other")
VIEWS = ("front", "rear", "left", "right", "front_left", "front_right", "rear_left", "rear_right", "underbody", "odometer",
         "vin_plate", "interior", "closeup", "unknown", "not_a_vehicle")
SEVERITY_ORDER = {"minor": 1, "moderate": 2, "severe": 3}


class VisionDetection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    component: Component
    side: Side = "unknown"
    damage_class: DamageClass
    severity: Severity
    basis: Basis
    # Normalised [x0, y0, x1, y1] in the image the detection belongs to. Required for anything claimed as observed.
    bbox: Optional[list[float]] = None
    confidence: float = Field(ge=0.0, le=1.0)
    occluded: bool = False
    description: str = Field(default="", max_length=240)

    @field_validator("bbox")
    @classmethod
    def _bbox(cls, v: Optional[list[float]]) -> Optional[list[float]]:
        if v is None:
            return v
        if len(v) != 4 or any(not (0.0 <= x <= 1.0) for x in v) or v[2] <= v[0] or v[3] <= v[1]:
            raise ValueError("bbox must be [x0, y0, x1, y1] inside 0..1 with x1>x0 and y1>y0")
        if (v[2] - v[0]) * (v[3] - v[1]) < 0.0004:
            raise ValueError("bbox is too small to be a region")
        return [round(x, 4) for x in v]


class VisionImageReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image_index: int = Field(ge=0)
    view: View
    view_confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    vehicle_visible: bool = True
    detections: list[VisionDetection] = Field(default_factory=list, max_length=12)


class VisionFindings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    images: list[VisionImageReport] = Field(max_length=16)
