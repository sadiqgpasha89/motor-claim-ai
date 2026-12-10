"""Controlled business configuration for regulatory/policy rules.

Lifecycle: draft -> validated -> approved -> published (or scheduled if effective in the future) -> superseded | retired.
Only versions with origin "governed" count as production sign-off. Bundled JSON files and demo-seeded rows
(origin "demo_seed") are for local demos: production never resolves them.

Resolution is deterministic (see `resolve_rule`). Every decision should call `record_rule_application` so a claim can be
replayed later with the exact version it used, even after newer versions were published or this one was retired.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy.orm import Session

from packages.config import get_settings
from packages.contracts.errors import DomainError, ErrorCode
from packages.security.auth import Role, UserContext
from services.claims.audit import record_audit_event
from services.claims.models import RuleApplication, RuleVersion

MAKER_ROLES = {Role.CLAIMS_MANAGER, Role.ADMIN}
APPROVER_ROLES = {Role.AUDITOR, Role.ADMIN}  # legal / compliance / product sign-off holders
ACTIVE_STATUSES = ("published", "scheduled", "superseded")  # superseded stays resolvable for dates before its effective_to
FAR_FUTURE = datetime(9999, 1, 1, tzinfo=timezone.utc)


class RuleNotApprovedError(RuntimeError):
    """No production-approved version of the rule is effective. Production fails closed rather than using a demo rule."""


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def content_hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _err(msg: str, status: int = 409, code: ErrorCode = ErrorCode.STATE_CONFLICT) -> DomainError:
    return DomainError(code, msg, status_code=status)


def _need_role(user: UserContext, allowed: set[Role], what: str) -> None:
    if user.role not in allowed:
        raise _err(f"Role '{user.role.value}' is not authorised to {what}", 403, ErrorCode.NOT_AUTHORISED)


def _audit(db: Session, user: UserContext, action: str, rv: RuleVersion, **details: Any) -> None:
    record_audit_event(db, tenant_id=user.tenant_id, claim_id=None, actor_id=user.user_id, actor_role=user.role.value,
                       action=action, object_type="rule_version", object_id=rv.id,
                       details={"rule_id": rv.rule_id, "version": rv.version, "content_hash": rv.content_hash, **details})


def trust_label(rv: RuleVersion) -> str:
    """What the UI shows: demo, draft, approved_production or retired."""
    if rv.status == "retired":
        return "retired"
    if rv.origin != "governed":
        return "demo"
    if rv.status in ("draft", "validated", "approved"):
        return "draft"
    return "approved_production" if len(rv.approvals or []) >= get_settings().rule_required_approvals else "draft"


# --- workflow ---------------------------------------------------------------------------------------------------------

def create_draft(
    db: Session, user: UserContext, *, rule_id: str, version: str, payload: dict[str, Any], jurisdiction: str, source_reference: str,
    source_version: str, owner: str, title: str, effective_from: datetime, change_rationale: str, product_scope: str = "*",
    tenant_scoped: bool = False,
) -> RuleVersion:
    _need_role(user, MAKER_ROLES, "propose a rule version")
    if not change_rationale or len(change_rationale.strip()) < 10:
        raise _err("A change rationale of at least 10 characters is required", 422, ErrorCode.VALIDATION_ERROR)
    if payload.get("rule_id") != rule_id or str(payload.get("version")) != version:
        raise _err("Payload rule_id/version must match the version being created", 422, ErrorCode.VALIDATION_ERROR)
    if db.query(RuleVersion).filter(RuleVersion.rule_id == rule_id, RuleVersion.version == version, RuleVersion.origin == "governed").first():
        raise _err(f"Version {version} of {rule_id} already exists")
    rv = RuleVersion(
        rule_id=rule_id, version=version, jurisdiction=jurisdiction, title=title, source_reference=source_reference, owner=owner,
        status="draft", payload=payload, effective_from=_aware(effective_from), origin="governed", product_scope=product_scope,
        tenant_id=user.tenant_id if tenant_scoped else None, content_hash=content_hash(payload), source_version=source_version,
        change_rationale=change_rationale.strip(), maker_id=user.user_id, approvals=[], approved_by=None,
    )
    db.add(rv)
    db.flush()
    _audit(db, user, "RULE_DRAFT_CREATED", rv, effective_from=rv.effective_from.isoformat())
    return rv


# Extra regression checks per rule id: fn(candidate_payload, current_payload_or_None) -> list of failure strings.
_REGRESSION_CHECKS: dict[str, list[Callable[[dict[str, Any], Optional[dict[str, Any]]], list[str]]]] = {}


def register_regression_check(rule_id: str, fn: Callable[[dict[str, Any], Optional[dict[str, Any]]], list[str]]) -> None:
    _REGRESSION_CHECKS.setdefault(rule_id, []).append(fn)


def _diff_keys(old: dict[str, Any], new: dict[str, Any], prefix: str = "") -> list[str]:
    out: list[str] = []
    for k in sorted(set(old) | set(new)):
        a, b = old.get(k), new.get(k)
        path = f"{prefix}{k}"
        if isinstance(a, dict) and isinstance(b, dict):
            out += _diff_keys(a, b, path + ".")
        elif a != b:
            out.append(path)
    return out


def validate_version(db: Session, user: UserContext, rv: RuleVersion) -> RuleVersion:
    _need_role(user, MAKER_ROLES | APPROVER_ROLES, "validate a rule version")
    if rv.origin != "governed" or rv.status not in ("draft", "validated"):
        raise _err("Only a governed draft can be validated")
    failures: list[str] = []
    payload = rv.payload or {}
    if content_hash(payload) != rv.content_hash:
        failures.append("Payload no longer matches the recorded content hash")
    for key in ("rule_id", "version", "title"):
        if not payload.get(key):
            failures.append(f"Payload is missing '{key}'")
    current = None
    try:
        current = resolve_rule(db, rv.rule_id, as_of=_aware(rv.effective_from), tenant_id=rv.tenant_id, jurisdiction=rv.jurisdiction, product=rv.product_scope, allow_demo=True)
    except (KeyError, RuleNotApprovedError):
        pass
    for fn in _REGRESSION_CHECKS.get(rv.rule_id, []):
        failures += fn(payload, current.payload if current else None)
    changed = _diff_keys(current.payload, payload) if current else []
    rv.validation = {
        "passed": not failures, "failures": failures, "content_hash": rv.content_hash, "compared_to_version": current.version if current else None,
        "changed_paths": changed, "validated_by": user.user_id, "validated_at": datetime.now(timezone.utc).isoformat(),
    }
    rv.status = "validated" if not failures else "draft"
    _audit(db, user, "RULE_VALIDATED", rv, passed=not failures, changed_paths=changed)
    return rv


def approve_version(db: Session, user: UserContext, rv: RuleVersion, *, comment: str = "") -> RuleVersion:
    _need_role(user, APPROVER_ROLES, "approve a rule version")
    if rv.origin != "governed":
        raise _err("Demo-seeded rules cannot be approved; propose a governed version instead")
    if rv.status not in ("validated", "approved"):
        raise _err("The version must pass validation before approval")
    if not (rv.validation or {}).get("passed") or (rv.validation or {}).get("content_hash") != rv.content_hash or content_hash(rv.payload or {}) != rv.content_hash:
        raise _err("Validation is missing or stale for this content")
    if user.user_id == rv.maker_id:
        raise _err("Maker-checker: the author of a rule version cannot approve it", 403, ErrorCode.NOT_AUTHORISED)
    if any(a["approver_id"] == user.user_id for a in rv.approvals or []):
        raise _err("This approver has already approved the version")
    rv.approvals = [*(rv.approvals or []), {"approver_id": user.user_id, "name": user.name, "role": user.role.value, "comment": comment, "at": datetime.now(timezone.utc).isoformat()}]
    if len(rv.approvals) >= get_settings().rule_required_approvals:
        rv.status = "approved"
        rv.approved_by = ", ".join(a["name"] for a in rv.approvals)[:120]
    _audit(db, user, "RULE_APPROVED", rv, approvals=len(rv.approvals))
    return rv


def _predecessors(db: Session, rv: RuleVersion) -> list[RuleVersion]:
    q = db.query(RuleVersion).filter(
        RuleVersion.rule_id == rv.rule_id, RuleVersion.jurisdiction == rv.jurisdiction, RuleVersion.product_scope == rv.product_scope,
        RuleVersion.origin == "governed", RuleVersion.status.in_(("published", "scheduled")), RuleVersion.id != rv.id,
    )
    q = q.filter(RuleVersion.tenant_id.is_(None)) if rv.tenant_id is None else q.filter(RuleVersion.tenant_id == rv.tenant_id)
    return q.all()


def publish_version(db: Session, user: UserContext, rv: RuleVersion, *, allow_retroactive: bool = False, now: Optional[datetime] = None) -> RuleVersion:
    _need_role(user, APPROVER_ROLES, "publish a rule version")
    now = now or datetime.now(timezone.utc)
    if rv.origin != "governed" or rv.status != "approved":
        raise _err("Only an approved governed version can be published")
    if len(rv.approvals or []) < get_settings().rule_required_approvals or any(a["approver_id"] == rv.maker_id for a in rv.approvals):
        raise _err("Verified approval metadata is incomplete")
    if (rv.validation or {}).get("content_hash") != rv.content_hash or content_hash(rv.payload) != rv.content_hash:
        raise _err("Content changed after validation; validate and approve again")
    start = _aware(rv.effective_from)
    if start is None:
        raise _err("A valid effective_from is required", 422, ErrorCode.VALIDATION_ERROR)
    retro = start < now
    if retro and not (allow_retroactive and len((rv.change_rationale or "").strip()) >= 10):
        raise _err("Effective date is in the past: retroactive publication needs allow_retroactive and a rationale")
    for p in _predecessors(db, rv):
        p_start = _aware(p.effective_from)
        if p_start is not None and p_start >= start:
            raise _err(f"Overlaps {p.version}, which starts at or after this version's effective date; retire it first or choose a later date")
        p.effective_to = start
        p.status = "superseded"
    rv.status = "published" if start <= now else "scheduled"
    _audit(db, user, "RULE_PUBLISHED", rv, effective_from=start.isoformat(), retroactive=retro)
    return rv


def retire_version(db: Session, user: UserContext, rv: RuleVersion, *, rationale: str) -> RuleVersion:
    _need_role(user, APPROVER_ROLES, "retire a rule version")
    if len((rationale or "").strip()) < 10:
        raise _err("A rationale of at least 10 characters is required", 422, ErrorCode.VALIDATION_ERROR)
    rv.status = "retired"
    rv.effective_to = rv.effective_to or datetime.now(timezone.utc)
    _audit(db, user, "RULE_RETIRED", rv, rationale=rationale)
    return rv


def rollback_to(db: Session, user: UserContext, target: RuleVersion, *, rationale: str, now: Optional[datetime] = None) -> RuleVersion:
    """Immediately re-activate a previously approved version by publishing an exact copy as a new version (history is kept)."""
    _need_role(user, APPROVER_ROLES, "roll back a rule")
    now = now or datetime.now(timezone.utc)
    if len((rationale or "").strip()) < 10:
        raise _err("A rationale of at least 10 characters is required", 422, ErrorCode.VALIDATION_ERROR)
    if target.origin != "governed" or target.status not in ("published", "superseded") or len(target.approvals or []) < get_settings().rule_required_approvals:
        raise _err("Only a previously approved and published governed version can be rolled back to")
    n = db.query(RuleVersion).filter(RuleVersion.rule_id == target.rule_id, RuleVersion.version.like(f"{target.version}-rollback-%")).count() + 1
    payload = {**target.payload, "version": f"{target.version}-rollback-{n}"}
    copy = RuleVersion(
        rule_id=target.rule_id, version=payload["version"], jurisdiction=target.jurisdiction, title=target.title, source_reference=target.source_reference,
        owner=target.owner, status="approved", payload=payload, effective_from=now, origin="governed", tenant_id=target.tenant_id,
        product_scope=target.product_scope, content_hash=content_hash(payload), source_version=target.source_version,
        change_rationale=f"Rollback to {target.version}: {rationale.strip()}", maker_id=user.user_id,
        approvals=list(target.approvals), approved_by=target.approved_by,
        validation={**(target.validation or {}), "content_hash": content_hash(payload), "passed": True, "rolled_back_from": target.version},
    )
    db.add(copy)
    db.flush()
    publish_version(db, user, copy, now=now)
    _audit(db, user, "RULE_ROLLED_BACK", copy, rolled_back_to=target.version, rationale=rationale)
    return copy


# --- resolution -------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class ResolvedRule:
    payload: dict[str, Any]
    version_id: Optional[str]
    version: str
    content_hash: str
    origin: str  # governed | demo_seed | bundled_file


def resolve_rule(
    db: Optional[Session], rule_id: str, *, as_of: Optional[datetime] = None, tenant_id: Optional[str] = None, jurisdiction: str = "IN",
    product: str = "*", allow_demo: Optional[bool] = None,
) -> ResolvedRule:
    """Pick the rule version in force at `as_of`.

    Candidates must match rule_id and jurisdiction, apply to the tenant (tenant-specific or global) and product (specific or "*"),
    be published/scheduled/superseded (never draft or retired) and satisfy effective_from <= as_of < effective_to.
    Ties are broken deterministically: governed over demo, tenant-specific over global, product-specific over "*", latest
    effective_from, then highest version string, then id. Production never uses demo or bundled rules and raises
    RuleNotApprovedError when no approved version is effective. Outside production a demo/bundled rule is used as a fallback.
    """
    settings = get_settings()
    as_of = _aware(as_of) or datetime.now(timezone.utc)
    allow_demo = (not settings.is_production) if allow_demo is None else allow_demo
    if db is not None:
        rows = db.query(RuleVersion).filter(RuleVersion.rule_id == rule_id, RuleVersion.jurisdiction == jurisdiction,
                                           RuleVersion.status.in_(ACTIVE_STATUSES)).all()
        cands = []
        for r in rows:
            if r.origin != "governed" and not allow_demo:
                continue
            if r.origin == "governed" and len(r.approvals or []) < settings.rule_required_approvals:
                continue  # governed but without complete approval metadata: never active
            if r.tenant_id not in (None, tenant_id) or r.product_scope not in ("*", product):
                continue
            start, end = _aware(r.effective_from), _aware(r.effective_to) or FAR_FUTURE
            if start is not None and start <= as_of < end:
                cands.append(r)
        if cands:
            best = sorted(cands, key=lambda r: (r.origin == "governed", r.tenant_id is not None, r.product_scope != "*", _aware(r.effective_from), r.version, r.id), reverse=True)[0]
            return ResolvedRule(best.payload, best.id, best.version, best.content_hash or content_hash(best.payload), best.origin)
    if not allow_demo:
        raise RuleNotApprovedError(f"No production-approved version of rule '{rule_id}' is effective at {as_of.isoformat()}")
    from services.rules_engine.loader import load_rule_files

    files = load_rule_files()
    if rule_id not in files:
        raise KeyError(f"Rule '{rule_id}' not found")
    return ResolvedRule(files[rule_id], None, str(files[rule_id].get("version", "")), content_hash(files[rule_id]), "bundled_file")


def record_rule_application(db: Session, *, tenant_id: str, claim_id: str, decision: str, resolved: ResolvedRule, rule_id: str, as_of: Optional[datetime] = None) -> RuleApplication:
    app = RuleApplication(tenant_id=tenant_id, claim_id=claim_id, decision=decision, rule_id=rule_id, rule_version_id=resolved.version_id,
                          version=resolved.version, content_hash=resolved.content_hash, origin=resolved.origin, as_of=_aware(as_of) or datetime.now(timezone.utc))
    db.add(app)
    return app


def replay_payload(db: Session, application: RuleApplication) -> dict[str, Any]:
    """The exact rule content that was applied, even if the version has since been superseded or retired."""
    if application.rule_version_id:
        rv = db.get(RuleVersion, application.rule_version_id)
        if rv is not None:
            return rv.payload
    from services.rules_engine.loader import load_rule_files

    payload = load_rule_files().get(application.rule_id)
    if payload is None or content_hash(payload) != application.content_hash:
        raise KeyError("The bundled rule content that was applied is no longer available")
    return payload
