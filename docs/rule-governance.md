# Regulatory rule governance

Rules that drive claim decisions (thresholds, SLAs, escalation) are versioned records, not files.

## Trust levels

| Label | Meaning |
|---|---|
| `demo` | Seeded from the bundled files (`origin=demo_seed`). Usable in development, **never resolved in production**, cannot be approved. |
| `draft` | Governed version proposed but not yet fully approved. |
| `approved_production` | Governed version with the required number of distinct approvals, published or scheduled. |
| `retired` | Withdrawn; kept for replay of earlier decisions. |

## Lifecycle

`draft → validated → approved → published | scheduled → superseded | retired`

1. A claims manager or admin proposes a version (`POST /api/v1/rules/{rule_id}/versions`) with source reference, source version, owner, effective date and a change rationale.
2. Validation records a content hash, runs registered regression checks and lists the changed paths against the version currently in force.
3. `rule_required_approvals` (default 2) **distinct** auditors or admins approve. The author can never approve their own change (maker-checker). Editing the payload after validation invalidates the validation.
4. Publishing supersedes the previous version at the new `effective_from`. Overlaps are rejected. A retroactive effective date needs `allow_retroactive` plus a rationale.
5. Rollback creates a **new** version copied from an earlier approved one, so history is never rewritten.

The old one-click `POST /rules/{rule_id}/publish` returns 409.

## Resolution and replay

`resolve_rule(rule_id, as_of, tenant_id, jurisdiction, product)` is deterministic: the most specific scope (tenant, product) wins, there is no cross-jurisdiction fallback, and in production only governed, fully approved versions qualify (`RuleNotApprovedError` otherwise, with no bundled-file fallback).

Each decision stores a `RuleApplication` (rule id, version, content hash, origin, as-of date), so a claim can be replayed with the exact rule it was decided under even after later versions or a retirement.

## Not covered

External regulator feeds, a four-eyes UI for drafting payloads, and automated impact simulation against historical claims.
