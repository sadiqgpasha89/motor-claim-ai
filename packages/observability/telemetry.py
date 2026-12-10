"""Traces and metrics that are safe to ship: W3C trace context, in-process metrics, and PII redaction on everything recorded.

Spans follow the OpenTelemetry data model (trace id, span id, parent, attributes, status, duration) and the W3C
`traceparent` format, so an OTLP exporter can be attached with `register_span_exporter` without changing call sites.
The trace id is derived from the correlation id, so every hop that carries the correlation id (API request, outbox event,
relay worker, adapter call) lands in the same trace.
"""
from __future__ import annotations

import hashlib
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from packages.observability.logging import correlation_id_var, get_correlation_id
from packages.security.sanitizer import mask_text_pii

REDACTED = "[REDACTED]"
# Attribute names whose values are never recorded: free text, documents, prompts, contact and account details, health data.
SENSITIVE_KEY_PARTS = (
    "prompt", "body", "text", "content", "document", "description", "narrative", "transcript", "notes", "address", "name", "phone", "email", "account",
    "iban", "ifsc", "upi", "pan", "aadhaar", "licence", "license", "password", "token", "secret", "medical", "injury", "diagnosis", "payload", "facts",
    "policy_doc", "wording",
)
BANK_RE = re.compile(r"\b\d{9,18}\b")
UPI_RE = re.compile(r"\b[A-Za-z0-9._-]{2,}@[A-Za-z]{2,}\b")
IFSC_RE = re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b")
MAX_VALUE_LEN = 160


def mask_sensitive_text(value: str) -> str:
    masked = mask_text_pii(value)
    masked = UPI_RE.sub("[MASKED_UPI]", masked)
    masked = IFSC_RE.sub("[MASKED_IFSC]", masked)
    masked = BANK_RE.sub("[MASKED_NUMBER]", masked)
    return masked[:MAX_VALUE_LEN]


def redact_attribute(key: str, value: Any) -> Any:
    low = key.lower()
    if any(part in low for part in SENSITIVE_KEY_PARTS):
        return REDACTED
    if isinstance(value, str):
        return mask_sensitive_text(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return mask_sensitive_text(str(value))


def redact_attributes(attrs: dict[str, Any]) -> dict[str, Any]:
    return {k: redact_attribute(k, v) for k, v in attrs.items()}


# --- tracing -----------------------------------------------------------------------------------------------------------------

def trace_id_for(correlation_id: str) -> str:
    cid = correlation_id.replace("-", "").lower()
    if re.fullmatch(r"[0-9a-f]{32}", cid):
        return cid
    return hashlib.sha256(correlation_id.encode()).hexdigest()[:32]


@dataclass
class Span:
    name: str
    trace_id: str
    span_id: str
    parent_id: Optional[str]
    correlation_id: str
    started_at: datetime
    attributes: dict[str, Any] = field(default_factory=dict)
    status: str = "ok"  # ok | error
    error_type: Optional[str] = None
    duration_ms: float = 0.0

    def set(self, **attrs: Any) -> None:
        self.attributes.update(redact_attributes(attrs))

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "trace_id": self.trace_id, "span_id": self.span_id, "parent_id": self.parent_id, "correlation_id": self.correlation_id,
                "started_at": self.started_at.isoformat(), "duration_ms": round(self.duration_ms, 3), "status": self.status, "error_type": self.error_type,
                "attributes": dict(self.attributes)}


_current: ContextVar[Optional[Span]] = ContextVar("current_span", default=None)
_finished: deque[Span] = deque(maxlen=5000)
_exporters: list[Callable[[Span], None]] = []
_lock = threading.Lock()


def register_span_exporter(fn: Callable[[Span], None]) -> None:
    """Attach e.g. an OTLP exporter. Spans are already redacted when they reach it."""
    _exporters.append(fn)


def traceparent() -> str:
    cur = _current.get()
    tid = cur.trace_id if cur else trace_id_for(get_correlation_id())
    sid = cur.span_id if cur else uuid.uuid4().hex[:16]
    return f"00-{tid}-{sid}-01"


def parse_traceparent(header: str) -> Optional[tuple[str, str]]:
    m = re.fullmatch(r"00-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}", (header or "").strip().lower())
    return (m.group(1), m.group(2)) if m and m.group(1) != "0" * 32 else None


@contextmanager
def span(name: str, **attrs: Any) -> Iterator[Span]:
    cid = get_correlation_id()
    parent = _current.get()
    s = Span(name=name, trace_id=parent.trace_id if parent else trace_id_for(cid), span_id=uuid.uuid4().hex[:16], parent_id=parent.span_id if parent else None,
             correlation_id=cid, started_at=datetime.now(timezone.utc), attributes=redact_attributes(attrs))
    token = _current.set(s)
    t0 = time.perf_counter()
    try:
        yield s
    except BaseException as exc:
        s.status, s.error_type = "error", type(exc).__name__
        raise
    finally:
        s.duration_ms = (time.perf_counter() - t0) * 1000
        _current.reset(token)
        with _lock:
            _finished.append(s)
        for fn in list(_exporters):
            try:
                fn(s)
            except Exception:  # noqa: BLE001 - an exporter must never break a claim request
                pass


@contextmanager
def continue_trace(correlation_id: str) -> Iterator[None]:
    """Run a block (outbox consumer, worker job) under the correlation id of the request that caused it."""
    token = correlation_id_var.set(correlation_id or get_correlation_id())
    cur = _current.set(None)
    try:
        yield
    finally:
        _current.reset(cur)
        correlation_id_var.reset(token)


def recent_spans(*, correlation_id: Optional[str] = None, limit: int = 200) -> list[dict[str, Any]]:
    with _lock:
        spans = list(_finished)
    if correlation_id:
        spans = [s for s in spans if s.correlation_id == correlation_id]
    return [s.to_dict() for s in spans[-limit:]]


def reset_spans() -> None:
    with _lock:
        _finished.clear()


# --- metrics -----------------------------------------------------------------------------------------------------------------

LATENCY_BUCKETS = (0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)


class MetricsRegistry:
    """Tiny Prometheus-compatible registry. Labels must be bounded (route templates, outcomes), never ids or free text."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
        self._hist: dict[tuple[str, tuple[tuple[str, str], ...]], list[float]] = {}
        self._help: dict[str, str] = {}

    @staticmethod
    def _key(name: str, labels: dict[str, str]) -> tuple[str, tuple[tuple[str, str], ...]]:
        return name, tuple(sorted((k, mask_sensitive_text(str(v))[:60]) for k, v in labels.items()))

    def inc(self, name: str, value: float = 1.0, *, help: str = "", **labels: str) -> None:
        with self._lock:
            k = self._key(name, labels)
            self._counters[k] = self._counters.get(k, 0.0) + value
            self._help.setdefault(name, help)

    def observe(self, name: str, seconds: float, *, help: str = "", **labels: str) -> None:
        with self._lock:
            self._hist.setdefault(self._key(name, labels), []).append(seconds)
            self._help.setdefault(name, help)

    def counter_value(self, name: str, **labels: str) -> float:
        return self._counters.get(self._key(name, labels), 0.0)

    def samples(self, name: str, **labels: str) -> list[float]:
        return list(self._hist.get(self._key(name, labels), []))

    def reset(self) -> None:
        with self._lock:
            self._counters.clear()
            self._hist.clear()

    def render(self) -> str:
        def fmt(labels: tuple[tuple[str, str], ...], extra: str = "") -> str:
            parts = [f'{k}="{v}"' for k, v in labels] + ([extra] if extra else [])
            return "{" + ",".join(parts) + "}" if parts else ""

        lines: list[str] = []
        with self._lock:
            for name in sorted({n for n, _ in self._counters}):
                lines += [f"# HELP {name} {self._help.get(name, '')}", f"# TYPE {name} counter"]
                lines += [f"{name}{fmt(lab)} {val:g}" for (n, lab), val in sorted(self._counters.items()) if n == name]
            for name in sorted({n for n, _ in self._hist}):
                lines += [f"# HELP {name} {self._help.get(name, '')}", f"# TYPE {name} histogram"]
                for (n, lab), vals in sorted(self._hist.items()):
                    if n != name:
                        continue
                    for b in LATENCY_BUCKETS:
                        lines.append(f'{name}_bucket{fmt(lab, f"le=\"{b}\"")} {sum(1 for v in vals if v <= b)}')
                    lines.append(f'{name}_bucket{fmt(lab, "le=\"+Inf\"")} {len(vals)}')
                    lines += [f"{name}_sum{fmt(lab)} {sum(vals):.6f}", f"{name}_count{fmt(lab)} {len(vals)}"]
        return "\n".join(lines) + ("\n" if lines else "")


metrics = MetricsRegistry()


def percentile(values: list[float], pct: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(pct / 100.0 * (len(ordered) - 1)))))
    return ordered[idx]
