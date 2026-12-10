"""Loads governance/damage_vision.json. Thresholds live in governance so a change is reviewed like any other rule change."""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

PATH = Path(__file__).resolve().parents[3] / "governance" / "damage_vision.json"


@lru_cache(maxsize=1)
def _load() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(PATH.read_text(encoding="utf-8"))
    return data


def config() -> dict[str, Any]:
    cfg: dict[str, Any] = _load()
    return cfg


def reload() -> None:
    _load.cache_clear()
