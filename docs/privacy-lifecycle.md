# Consent, data-subject rights and retention

## Consent

- Nothing is consented by default. `Customer.consent_*`, `Claim.whatsapp_consent` and the FNOL `whatsapp_consent` field all default to `false`.
- The ledger (`consent_events`) is the source of truth. Each event records subject, channel (`whatsapp`, `sms`, `email`, or `*` for a withdrawal of everything), purpose (`claim_updates`, `service_feedback`, `marketing`), grant or withdrawal, the wording/template version shown, source, actor, evidence reference and time. A grant without a wording version is refused.
- The newest event for a channel (or `*`) decides. The flags on `customers` are a cached projection kept in step by `record_consent`.
- **Send-time guard** (`services/privacy/guard.py`): every `Communication` stored as sent or delivered is checked in the same flush. A message that cannot show a lawful basis is rewritten to `blocked_no_consent`. A message that later changes status to sent (human approval, retry) is checked again, so a withdrawal always wins over an earlier decision.
- Lawful bases: `consent` (WhatsApp, SMS, e-mail), `legal_obligation` (statutory notices by e-mail only), `vital_interest` (EV safety instructions), `service_portal` (in-app). The basis and the consent event used are stored on the message.
- Existing flags from before the ledger carry no wording or timestamp, so migration `b6c7d8e9f0a1` resets them. Customers opt in again.

## Data inventory

| Data | Where | Purpose | Retention rule |
|---|---|---|---|
| Customer identity (name, masked contact, token) | `customers` | Claim servicing | Anonymised when every claim is past the `claim_record` schedule, or on erasure when allowed |
| Claim driver name / licence reference | `claims` | Claim handling | Cleared with the customer |
| Messages (subject, body, context) | `communications` | Customer service evidence | Redacted after the `communications` schedule; redaction keeps channel, template, status, lawful basis |
| Consent events | `consent_events` | Proof of opt-in/out | Kept; they hold no contact details |
| Audit events | `audit_events` | Tamper-evident record | Kept (append-only); they reference ids, not contact details |
| Data-subject requests | `data_subject_requests` | Proof of handling | Kept |

## Data-subject requests

`POST /api/v1/privacy/requests` with `access`, `correction`, `erasure` or `grievance`. A policyholder can only raise requests about their own record; staff can raise on behalf. Each request has a due date (`dsr_response_days`, default 30), a status (`received`, `in_review`, `fulfilled`, `partially_fulfilled`, `rejected`) and a documented outcome or rationale. Only claims managers and admins fulfil or reject; rejection needs a written rationale.

- **Access**: profile, current consent, consent history, claims and message metadata.
- **Correction**: name, preferred language, preferred channel only; before and after are stored.
- **Erasure**: statutory retention and legal holds override deletion. If anything blocks it, the request is `partially_fulfilled`: all consents are withdrawn and proactive updates stop, the blocking reasons are recorded, and the claim record stays. Otherwise the customer is anonymised, claim PII is cleared and messages are redacted.

## Retention and legal holds

- Schedules are per category and jurisdiction, effective-dated, and need a different person to approve them. A draft, a future-dated schedule, or a missing schedule never deletes anything.
- Legal holds (customer or claim scope) need a reason and a written-approval reference, and block both erasure and the sweep until released. Placing and releasing are audited.
- `POST /api/v1/privacy/retention/sweep` (admin) applies approved schedules. Claim "age" is the claim's last update time once it is in a terminal status.

## Not covered yet

- PII minimisation in logs, model prompts and analytics, and a scan of test fixtures.
- Scheduling the sweep (it is run on demand).
- Retention of documents and photos in object storage (see the evidence-storage issue).
- Jurisdictions other than `IN`; the schedule model supports them, no schedules are seeded.
- A UI for consent and requests; the API is the interface.
