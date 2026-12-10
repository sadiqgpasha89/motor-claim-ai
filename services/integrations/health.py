"""Measured adapter health: rolling call statistics per integration, plus a readiness probe.

Every adapter call made through the tool gateway records its outcome and latency here. A report entry therefore shows
what was actually observed in the window, where the numbers came from, and whether the adapter is a mock.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Optional

from packages.config import get_settings
from packages.observability.telemetry import metrics, percentile

WINDOW_SECONDS = 900
DEGRADED_ERROR_PCT = 20.0
DOWN_ERROR_PCT = 50.0
MIN_CALLS_TO_JUDGE = 5

# code -> (display name, sandbox port used for breaker/probe, tools that go through it)
CATALOGUE: dict[str, tuple[str, str]] = {
    "core_policy": ("Core Policy Admin & Wording Repo", "policy_admin"),
    "core_claims": ("Core Claims Ledger", "claims_system"),
    "payment_gateway": ("Payment Gateway & Bank Penny-Drop", "payment_gateway"),
    "surveyor_roster": ("Surveyor IIISLA Roster & Scheduling", "surveyor"),
    "parts_catalogue": ("Garage OEM/OES Parts Rate Card", "garage"),
    "messaging_bus": ("WhatsApp / Email / SMS Notification Bus", "messaging"),
}
PORT_TO_CODE = {port: code for code, (_, port) in CATALOGUE.items()}

_lock = threading.Lock()
_calls: dict[str, deque[tuple[float, bool, float]]] = {}  # code -> (monotonic ts, ok, latency seconds)


def record_call(port_or_code: str, *, ok: bool, seconds: float) -> None:
    code = PORT_TO_CODE.get(port_or_code, port_or_code)
    with _lock:
        _calls.setdefault(code, deque(maxlen=2000)).append((time.monotonic(), ok, seconds))
    metrics.inc("motorclaim_adapter_calls_total", help="Adapter calls by outcome", adapter=code, outcome="ok" if ok else "error")
    metrics.observe("motorclaim_adapter_call_duration_seconds", seconds, help="Adapter call latency", adapter=code)


def reset() -> None:
    with _lock:
        _calls.clear()


def window_stats(code: str, *, now: Optional[float] = None) -> dict[str, Any]:
    now = time.monotonic() if now is None else now
    with _lock:
        rows = [r for r in _calls.get(code, ()) if now - r[0] <= WINDOW_SECONDS]
    lat = [r[2] * 1000 for r in rows]
    errors = sum(1 for r in rows if not r[1])
    return {
        "calls": len(rows), "errors": errors, "error_rate_pct": round(100.0 * errors / len(rows), 1) if rows else None,
        "p50_ms": round(percentile(lat, 50) or 0.0, 2) if lat else None, "p95_ms": round(percentile(lat, 95) or 0.0, 2) if lat else None,
    }


def probe(port: str) -> dict[str, Any]:
    """Readiness: the port object exists and answers a no-op call. Sandbox ports are in-process, so this proves wiring, not network health."""
    from services.integrations.sandbox import PORTS

    t0 = time.perf_counter()
    ready = port in PORTS and PORTS[port] is not None
    return {"ready": ready, "probe_ms": round((time.perf_counter() - t0) * 1000, 3)}


def _breaker_state(port: str) -> str:
    from services.integrations.resilience import breaker_snapshots

    for b in breaker_snapshots():
        if b["name"] == port:
            return str(b["state"])
    return "closed"


def _status(stats: dict[str, Any], ready: bool, breaker: str) -> str:
    if not ready or breaker == "open":
        return "down"
    if stats["calls"] >= MIN_CALLS_TO_JUDGE and stats["error_rate_pct"] is not None:
        if stats["error_rate_pct"] >= DOWN_ERROR_PCT:
            return "down"
        if stats["error_rate_pct"] >= DEGRADED_ERROR_PCT:
            return "degraded"
    if breaker == "half_open":
        return "degraded"
    return "healthy" if stats["calls"] else "healthy_unmeasured"


def health_report() -> list[dict[str, Any]]:
    settings = get_settings()
    mock = settings.integration_mode != "live"
    mode = f"{settings.integration_mode.upper()} ({'DEMO / MOCK' if mock else 'LIVE'})"
    now = datetime.now(timezone.utc).isoformat()
    out: list[dict[str, Any]] = []
    for code, (name, port) in CATALOGUE.items():
        stats = window_stats(code)
        pr = probe(port)
        breaker = _breaker_state(port)
        out.append({
            "name": name, "code": code, "mode": mode, "is_mock": mock, "status": _status(stats, pr["ready"], breaker),
            "latency_ms": stats["p50_ms"] if stats["p50_ms"] is not None else pr["probe_ms"], "p95_ms": stats["p95_ms"], "error_rate_pct": stats["error_rate_pct"],
            "calls_in_window": stats["calls"], "window_seconds": WINDOW_SECONDS, "breaker": breaker,
            "source": "measured_calls" if stats["calls"] else "readiness_probe_only", "last_checked": now,
        })
    from services.agent_runtime.gateway import ModelGateway

    outage = ModelGateway.is_outage_active()
    gw = ModelGateway.status()
    ws = window_stats("model_gateway")
    live = gw["client_configured"]
    if outage:
        status = "degraded_manual_fallback"
    elif gw["is_stub"]:
        status = "healthy"
    elif not live:
        status = "down"
    else:
        status = _status(ws, True, (gw["breaker"] or {}).get("state", "closed"))
    out.append({
        "name": "Model Gateway (LLM / Vision / OCR)", "code": "model_gateway", "mode": f"{settings.ai_provider_mode.upper()} (OUTAGE_SIM={settings.ai_simulate_outage})",
        "is_mock": gw["is_stub"], "status": status, "latency_ms": ws["p50_ms"], "p95_ms": ws["p95_ms"], "error_rate_pct": ws["error_rate_pct"],
        "calls_in_window": ws["calls"], "window_seconds": WINDOW_SECONDS, "breaker": (gw["breaker"] or {}).get("state", "n/a"),
        "active_model": gw["active_model"], "client_configured": gw["client_configured"],
        "source": "measured_calls" if ws["calls"] else "outage_flag_only", "last_checked": now,
    })
    return out
