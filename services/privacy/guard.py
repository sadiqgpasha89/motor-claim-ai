"""Send-time consent guard.

Every Communication that is about to be stored as sent/delivered is checked against the consent ledger in the same flush.
This covers every dispatch path, queued messages that are approved later, and retries: a message whose status changes to
"sent*" is checked again at that moment, so a withdrawal always wins over an earlier decision.
"""
from __future__ import annotations

import logging

from sqlalchemy import event, inspect
from sqlalchemy.orm import Session

log = logging.getLogger("privacy.consent")
_OUTBOUND_PREFIXES = ("sent", "delivered")


def is_outbound(status: str | None) -> bool:
    return bool(status) and str(status).startswith(_OUTBOUND_PREFIXES)


def _check(session: Session, comm) -> None:
    from services.claims.models import Claim
    from services.privacy.consent import decide_dispatch

    if comm.redacted_at is not None or not is_outbound(comm.delivery_status):
        return
    claim = session.get(Claim, comm.claim_id) if comm.claim_id else None
    decision = decide_dispatch(session, claim=claim, channel=comm.channel, template_id=comm.template_id)
    if decision.allowed:
        comm.lawful_basis = decision.basis
        comm.consent_event_id = decision.event_id
        comm.consent_verified = True
        return
    comm.delivery_status = "blocked_no_consent"
    comm.consent_verified = False
    comm.whatsapp_message_id = None
    comm.lawful_basis = None
    comm.consent_event_id = decision.event_id
    comm.context_summary = {**(comm.context_summary or {}), "consent_block": {"channel": comm.channel, "reason": decision.reason}}
    log.warning("blocked outbound %s message %s on claim %s: %s", comm.channel, comm.template_id, comm.claim_id, decision.reason)


def _before_flush(session: Session, flush_context, instances) -> None:  # noqa: ARG001
    from services.claims.models import Communication

    for obj in list(session.new):
        if isinstance(obj, Communication):
            _check(session, obj)
    for obj in list(session.dirty):
        if isinstance(obj, Communication) and inspect(obj).attrs.delivery_status.history.has_changes():
            _check(session, obj)


event.listen(Session, "before_flush", _before_flush)
