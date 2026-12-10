from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from services.claims.models import RuleVersion
from services.rules_engine.governance import content_hash, resolve_rule

RULES_DIR = Path(__file__).resolve().parents[2] / "rules"


def load_rule_files() -> dict[str, dict[str, Any]]:
    rules: dict[str, dict[str, Any]] = {}
    for path in sorted(RULES_DIR.rglob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        rule_id = data["rule_id"]
        rules[rule_id] = data
    return rules


def sync_rules_to_db(db: Session) -> list[RuleVersion]:
    file_rules = load_rule_files()
    synced: list[RuleVersion] = []
    for rule_id, payload in file_rules.items():
        existing = (
            db.query(RuleVersion)
            .filter(RuleVersion.rule_id == rule_id, RuleVersion.version == payload["version"])
            .first()
        )
        if not existing:
            eff = datetime.fromisoformat(payload["effective_from"].replace("Z", "+00:00"))
            existing = RuleVersion(
                rule_id=rule_id,
                version=payload["version"],
                jurisdiction=payload.get("jurisdiction", "IN"),
                title=payload["title"],
                source_reference=payload["source_reference"],
                owner=payload["owner"],
                status=payload.get("status", "published"),
                payload=payload,
                effective_from=eff,
                approved_by="Synthetic Demo Compliance Seed",
                origin="demo_seed",  # never production sign-off, whatever the file says; see services/rules_engine/governance.py
                content_hash=content_hash(payload),
                change_rationale="Bundled demo rule loaded from rules/*.json",
            )
            db.add(existing)
        synced.append(existing)
    db.commit()
    return synced


def get_active_rule(db: Session | None, rule_id: str, *, as_of: datetime | None = None, tenant_id: str | None = None, product: str = "*") -> dict[str, Any]:
    """Payload of the rule in force. Production resolves only governed, fully approved versions (RuleNotApprovedError otherwise)."""
    return dict(resolve_rule(db, rule_id, as_of=as_of, tenant_id=tenant_id, product=product).payload)
