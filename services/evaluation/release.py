"""Signed model release approvals.

A live model or prompt set may be enabled only when a release record exists whose manifest binds the exact model, the
prompt versions, the evaluation datasets, the rules and the thresholds it was evaluated with, shows a passing gate, and is
signed (Ed25519) by a registered approver. A later signed revocation switches it off again, which is the rollback path.
Only the public keys of approvers live in the repository.
"""
from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

from packages.config import Settings
from services.agent_runtime.gateway import model_metadata_for

ROOT = Path(__file__).resolve().parents[2]
RELEASES_PATH = ROOT / "governance" / "model_releases.json"
APPROVERS_PATH = ROOT / "governance" / "release_approvers.json"
APPROVER_ROLES = {"admin", "auditor"}
PASSING_VERDICT = "RELEASE ALLOWED"
BOUND_KEYS = ("provider", "model_id", "model_version", "prompt_fingerprint", "dataset_hash", "rules_hash", "thresholds_hash")


class ModelNotApprovedError(RuntimeError):
    """A live model or prompt set has no valid signed release approval."""


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256_files(paths: list[Path]) -> str:
    h = hashlib.sha256()
    for p in sorted(paths):
        h.update(p.relative_to(ROOT).as_posix().encode())
        h.update(p.read_bytes())
    return h.hexdigest()


def dataset_hash() -> str:
    return sha256_files(list((ROOT / "evals" / "datasets").glob("*.json")) + [ROOT / "evals" / "known_gaps.json"])


def rules_hash() -> str:
    return sha256_files(list((ROOT / "rules").rglob("*.json")))


def thresholds_hash() -> str:
    return sha256_files([ROOT / "evals" / "thresholds.json"])


def prompt_versions() -> dict[str, str]:
    from agents import AGENT_REGISTRY

    return {name: agent.prompt_version for name, agent in sorted(AGENT_REGISTRY.items())}


def current_binding(provider: str) -> dict[str, str]:
    """What would be enabled right now. provider is the AI_PROVIDER_MODE value."""
    versions = prompt_versions()
    model_id, model_version = _model_for(provider)
    return {
        "provider": provider, "model_id": model_id, "model_version": model_version,
        "prompt_fingerprint": hashlib.sha256(canonical(versions)).hexdigest()[:16],
        "dataset_hash": dataset_hash(), "rules_hash": rules_hash(), "thresholds_hash": thresholds_hash(),
    }


def _model_for(provider: str) -> tuple[str, str]:
    return model_metadata_for(provider)


# --- keys and signatures ----------------------------------------------------------------------------------------------------

def generate_keypair() -> tuple[str, str]:
    key = Ed25519PrivateKey.generate()
    priv = key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    pub = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return base64.b64encode(priv).decode(), base64.b64encode(pub).decode()


def _payload(record: dict[str, Any]) -> bytes:
    return canonical({k: record[k] for k in ("decision", "manifest", "approver_id", "approver_role", "decided_at", "reason")})


def sign_record(*, decision: str, manifest: dict[str, Any], approver_id: str, approver_role: str, private_key_b64: str, reason: str = "",
                decided_at: Optional[datetime] = None) -> dict[str, Any]:
    if decision not in ("approved", "revoked"):
        raise ValueError("decision must be 'approved' or 'revoked'")
    record = {"decision": decision, "manifest": manifest, "approver_id": approver_id, "approver_role": approver_role, "reason": reason,
              "decided_at": (decided_at or datetime.now(timezone.utc)).isoformat()}
    key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(private_key_b64))
    record["signature"] = base64.b64encode(key.sign(_payload(record))).decode()
    return record


def _load(path: Path, key: str) -> list[dict[str, Any]]:
    return json.loads(path.read_text(encoding="utf-8")).get(key, []) if path.exists() else []


def load_approvers() -> dict[str, dict[str, Any]]:
    return {a["id"]: a for a in _load(APPROVERS_PATH, "approvers")}


def load_records() -> list[dict[str, Any]]:
    return _load(RELEASES_PATH, "releases")


def verify_record(record: dict[str, Any], approvers: Optional[dict[str, dict[str, Any]]] = None) -> list[str]:
    approvers = load_approvers() if approvers is None else approvers
    problems: list[str] = []
    who = approvers.get(record.get("approver_id", ""))
    if who is None:
        return [f"approver '{record.get('approver_id')}' is not registered"]
    if who.get("role") not in APPROVER_ROLES or record.get("approver_role") != who.get("role"):
        problems.append("approver role is not allowed to approve model releases")
    try:
        Ed25519PublicKey.from_public_bytes(base64.b64decode(who["public_key"])).verify(base64.b64decode(record["signature"]), _payload(record))
    except (InvalidSignature, KeyError, ValueError):
        problems.append("signature does not match the record")
    if record.get("decision") == "approved":
        ev = record.get("manifest", {}).get("evidence", {})
        if ev.get("gate_verdict") != PASSING_VERDICT:
            problems.append("the gate did not pass for this release")
        for field in ("metrics", "calibration", "cohorts"):
            if field not in ev:
                problems.append(f"release evidence is missing '{field}'")
    return problems


def _same_binding(manifest: dict[str, Any], binding: dict[str, str], keys: tuple[str, ...]) -> bool:
    b = manifest.get("binding", {})
    return all(b.get(k) == binding.get(k) for k in keys)


def release_status(provider: str, *, records: Optional[list[dict[str, Any]]] = None, approvers: Optional[dict[str, dict[str, Any]]] = None) -> dict[str, Any]:
    """Is the model/prompt set that would be enabled now covered by a valid, unrevoked, signed approval?"""
    records = load_records() if records is None else records
    binding = current_binding(provider)
    runtime_keys = ("provider", "model_id", "model_version", "prompt_fingerprint")  # what the running service can recompute without the eval files
    valid = [r for r in records if not verify_record(r, approvers)]
    matching = [r for r in valid if _same_binding(r["manifest"], binding, runtime_keys)]
    matching.sort(key=lambda r: r["decided_at"])
    latest = matching[-1] if matching else None
    approved = latest is not None and latest["decision"] == "approved"
    fresh = latest is not None and approved and _same_binding(latest["manifest"], binding, BOUND_KEYS)
    history = [{"release_id": r["manifest"].get("release_id"), "decision": r["decision"], "approver_id": r["approver_id"], "decided_at": r["decided_at"],
                "provider": r["manifest"]["binding"]["provider"], "model_id": r["manifest"]["binding"]["model_id"],
                "prompt_fingerprint": r["manifest"]["binding"]["prompt_fingerprint"], "gate_verdict": r["manifest"].get("evidence", {}).get("gate_verdict")}
               for r in sorted(valid, key=lambda r: r["decided_at"])]
    previous = [h for h in history if h["decision"] == "approved" and not (latest and h["release_id"] == latest["manifest"].get("release_id"))]
    return {
        "provider": provider, "binding": binding, "approved": approved, "evaluation_current": bool(fresh),
        "release_id": latest["manifest"].get("release_id") if latest is not None and approved else None, "approver_id": latest["approver_id"] if latest is not None and approved else None,
        "revoked": bool(latest and latest["decision"] == "revoked"), "invalid_records": len(records) - len(valid),
        "rollback_ready": bool(previous), "rollback_target": previous[-1] if previous else None, "history": history,
    }


def assert_model_release_approved(settings: Settings) -> None:
    """Fail closed: a non-deterministic provider may not run without a signed, unrevoked approval for this exact model and prompt set."""
    if settings.ai_provider_mode == "stub":
        return
    status = release_status(settings.ai_provider_mode)
    if not status["approved"]:
        why = "its approval was revoked" if status["revoked"] else "no valid signed release approval covers this model and prompt set"
        raise ModelNotApprovedError(f"AI provider '{settings.ai_provider_mode}' is not enabled: {why}.")


def provider_is_enabled(provider: str) -> bool:
    return provider == "stub" or release_status(provider)["approved"]
