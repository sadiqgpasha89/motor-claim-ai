"""Model gateway: the single path from the platform to a language model.

Real provider clients (Anthropic, Gemini) sit behind one request/response contract. Every call is bounded by a timeout, a retry policy,
a circuit breaker and token and cost budgets. Output is parsed and validated against `AdvisorySummary`, then checked for decisions only a
rule or a human may make and for raw personal data. The output is advisory. It never sets an amount, a state or a payment.
Stub mode runs no model: its output is prefixed `[STUB]` and the invocation record says `stub`.
"""
from __future__ import annotations

import contextvars
import hashlib
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Optional, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from packages.config import Settings, get_settings
from packages.observability.telemetry import metrics, span
from packages.security.sanitizer import mask_text_pii
from services.agent_runtime import providers as prov
from services.agent_runtime.providers import (  # noqa: F401  (re-exported: other modules import these from here)
    MalformedOutput,
    ModelOutageError,
    ProviderConfigError,
    ProviderRateLimited,
    ProviderRejected,
    ProviderRequest,
    ProviderTimeout,
    ProviderUnavailable,
    SchemaViolation,
    UnsafeOutput,
)
from services.integrations.resilience import CircuitBreaker, CircuitOpenError, RetryPolicy

VISION_TEMPLATE_VERSION = "damage-vision-v1"


def health_record(code: str, *, ok: bool, seconds: float) -> None:
    from services.integrations.health import record_call

    record_call(code, ok=ok, seconds=seconds)


class BudgetExceeded(ModelOutageError):
    outcome = "budget_exceeded"


class ModelNotApproved(ModelOutageError):
    outcome = "not_approved"


MODEL_METADATA_KEYS = {"gemini": ("gemini_model", "gemini_model_version"), "anthropic": ("anthropic_model", "anthropic_model_version")}
STUB_METADATA = ("motorclaim-deterministic-stub", "1.0.0")
UNAVAILABLE_METADATA = ("no-model-available", "none")


def model_metadata_for(provider: str, settings: Optional[Settings] = None) -> tuple[str, str]:
    """The model a release approval would cover. Known providers use their configured model and version label."""
    s = settings or get_settings()
    keys = MODEL_METADATA_KEYS.get(provider)
    return (getattr(s, keys[0]), getattr(s, keys[1])) if keys else STUB_METADATA


class AdvisorySummary(BaseModel):
    """The only shape a model may return. Extra fields (such as an amount or an approval) are rejected."""
    model_config = ConfigDict(extra="forbid")
    summary: str = Field(min_length=1, max_length=1200)
    observations: list[str] = Field(default_factory=list, max_length=8)
    confidence: float = Field(ge=0.0, le=1.0)
    needs_human_review: bool = False


# Which agent is running, so each invocation record carries its prompt version.
_agent_ctx: contextvars.ContextVar[Optional[tuple[str, str]]] = contextvars.ContextVar("model_agent_ctx", default=None)


def set_agent_context(agent: str, prompt_version: str):
    return _agent_ctx.set((agent, prompt_version))


def reset_agent_context(token) -> None:
    _agent_ctx.reset(token)


_lock = threading.Lock()
_records: deque[dict[str, Any]] = deque(maxlen=2000)
_sinks: list[Callable[[dict[str, Any]], None]] = []
_budget: dict[str, Any] = {"day": None, "tokens": 0, "cost_inr": Decimal("0")}
_breakers: dict[str, CircuitBreaker] = {}
_sleep: Callable[[float], None] = time.sleep


def register_invocation_sink(fn: Callable[[dict[str, Any]], None]) -> None:
    _sinks.append(fn)


def recent_invocations(limit: int = 100) -> list[dict[str, Any]]:
    with _lock:
        return list(_records)[-limit:][::-1]


def reset_state() -> None:
    with _lock:
        _records.clear()
        _breakers.clear()
        _budget.update(day=None, tokens=0, cost_inr=Decimal("0"))
    ModelGateway.set_simulated_outage(None)


def _breaker(provider: str, settings: Settings) -> CircuitBreaker:
    if provider not in _breakers:
        _breakers[provider] = CircuitBreaker(f"llm:{provider}", failure_threshold=settings.ai_breaker_failure_threshold, reset_seconds=settings.ai_breaker_reset_seconds)
    return _breakers[provider]


def _roll_budget() -> None:
    today = datetime.now(timezone.utc).date().isoformat()
    if _budget["day"] != today:
        _budget.update(day=today, tokens=0, cost_inr=Decimal("0"))


def budget_status(settings: Optional[Settings] = None) -> dict[str, Any]:
    s = settings or get_settings()
    with _lock:
        _roll_budget()
        return {"day": _budget["day"], "tokens_used": _budget["tokens"], "token_budget": s.ai_daily_token_budget,
                "cost_used_inr": str(_budget["cost_inr"]), "cost_budget_inr": s.ai_daily_cost_budget_inr, "scope": "this API process, UTC day"}


def _spend(tokens: int, cost: Decimal) -> None:
    with _lock:
        _roll_budget()
        _budget["tokens"] += tokens
        _budget["cost_inr"] += cost


def _budget_left(settings: Settings) -> bool:
    with _lock:
        _roll_budget()
        return bool(_budget["tokens"] < settings.ai_daily_token_budget and _budget["cost_inr"] < Decimal(str(settings.ai_daily_cost_budget_inr)))


def _record(rec: dict[str, Any]) -> None:
    with _lock:
        _records.append(rec)
    metrics.inc("motorclaim_model_calls_total", help="Model gateway calls", provider=rec["provider"], outcome=rec["outcome"])
    metrics.observe("motorclaim_model_call_duration_seconds", rec["latency_ms"] / 1000.0, help="Model call latency", provider=rec["provider"])
    for t in ("tokens_input", "tokens_output"):
        if rec.get(t):
            metrics.inc("motorclaim_model_tokens_total", float(rec[t]), help="Model tokens", provider=rec["provider"], direction=t.split("_")[1])
    for sink in list(_sinks):
        try:
            sink(dict(rec))
        except Exception:  # a failing sink must never break a claim
            pass


class ModelGateway:
    """Provider-agnostic gateway: stub, Gemini or Anthropic, with outage fallback."""

    _runtime_outage_override: bool | None = None

    @classmethod
    def set_simulated_outage(cls, enabled: bool | None) -> None:
        cls._runtime_outage_override = enabled

    @classmethod
    def is_outage_active(cls) -> bool:
        if cls._runtime_outage_override is not None:
            return cls._runtime_outage_override
        return get_settings().ai_simulate_outage

    @classmethod
    def get_model_metadata(cls) -> tuple[str, str]:
        """What this process would report as the active model. A provider that cannot be called is never reported as active."""
        s = get_settings()
        mode = s.ai_provider_mode
        if mode == "stub":
            return STUB_METADATA
        if mode in prov.LIVE_PROVIDERS and prov.key_present(s, mode):
            return model_metadata_for(mode, s)
        return UNAVAILABLE_METADATA

    @classmethod
    def status(cls) -> dict[str, Any]:
        """Provider health without a network call."""
        s = get_settings()
        mode = s.ai_provider_mode
        try:
            prov.validate_provider_config(s)
            configured, problem = True, None
        except ProviderConfigError as exc:
            configured, problem = False, str(exc)
        model, version = cls.get_model_metadata()
        last = next(iter(recent_invocations(1)), None)
        br = _breaker(mode, s).snapshot() if mode in prov.LIVE_PROVIDERS else None
        return {"provider_mode": mode, "is_stub": mode == "stub", "client_configured": configured and mode != "stub", "config_problem": problem,
                "active_model": model, "active_model_version": version, "breaker": br, "budget": budget_status(s),
                "outage_flag": cls.is_outage_active(), "last_invocation": last}

    @classmethod
    def live_probe(cls) -> dict[str, Any]:
        """One tiny real call (spends a few tokens). Used by an operator, never by claim processing."""
        try:
            rec = cls.generate_advisory(task="provider_health_probe", facts={"probe": "ok"}, _probe=True)
            return {"ok": True, "provider": rec["provider"], "latency_ms": rec["latency_ms"], "model": rec["response_model"]}
        except ModelOutageError as exc:
            return {"ok": False, "outcome": exc.outcome, "reason": str(exc)}

    @classmethod
    def generate_structured_summary(cls, *, task: str, facts: dict[str, Any]) -> str:
        """Advisory text for a human reviewer. Callers must not derive money, state, approval or payment from it."""
        return str(cls.generate_advisory(task=task, facts=facts)["summary"])

    @classmethod
    def generate_advisory(cls, *, task: str, facts: dict[str, Any], _probe: bool = False) -> dict[str, Any]:
        s = get_settings()
        mode = s.ai_provider_mode
        agent, prompt_version = _agent_ctx.get() or (None, None)
        rec: dict[str, Any] = {
            "invocation_id": f"inv-{uuid.uuid4().hex[:12]}", "at": datetime.now(timezone.utc).isoformat(), "task": task, "agent": agent,
            "provider": mode, "requested_model": None, "response_model": None, "model_version": None, "prompt_version": prompt_version,
            "prompt_template_version": prov.PROMPT_TEMPLATE_VERSION, "outcome": None, "attempts": 0, "latency_ms": 0,
            "tokens_input": None, "tokens_output": None, "token_source": None, "cost_inr": "0", "is_stub": mode == "stub",
        }
        t0 = time.perf_counter()
        try:
            with span("model.generate", provider=mode, task=task, fact_keys=len(facts)) as sp:
                out = cls._invoke(s, task, facts, rec)
                sp.set(outcome=rec["outcome"], attempts=rec["attempts"])
            health_record("model_gateway", ok=True, seconds=time.perf_counter() - t0)
            return out
        except ModelOutageError as exc:
            rec["outcome"] = rec["outcome"] or exc.outcome
            rec["error"] = str(exc)[:200]
            if rec["outcome"] in ("timeout", "rate_limited", "provider_error", "provider_rejected", "circuit_open", "outage_flag"):
                health_record("model_gateway", ok=False, seconds=time.perf_counter() - t0)
            raise
        finally:
            rec["latency_ms"] = int((time.perf_counter() - t0) * 1000)
            _record(rec)

    @classmethod
    def _guard(cls, s: Settings, rec: dict[str, Any]):
        """Checks shared by every model call: outage flag, provider config, release approval, budget and breaker. Returns (client, breaker); (None, None) in stub mode."""
        mode = s.ai_provider_mode
        if cls.is_outage_active():
            rec["outcome"] = "outage_flag"
            raise ModelOutageError("Configured AI model gateway is currently unavailable (circuit open)")
        client = prov.client_for(s)  # unsupported mode or a missing key fails closed here
        if mode == "stub":
            return client, None
        # A live model runs only with a valid signed release approval; otherwise agents degrade to the human route.
        from services.evaluation.release import provider_is_enabled

        if not provider_is_enabled(mode):
            rec["outcome"] = "not_approved"
            raise ModelNotApproved("The configured AI model has no valid signed release approval; routing to human review")
        rec["requested_model"], rec["model_version"] = model_metadata_for(mode, s)
        if not _budget_left(s):
            rec["outcome"] = "budget_exceeded"
            raise BudgetExceeded("The daily model token or cost budget is used up; routing to human review")
        breaker = _breaker(mode, s)
        try:
            breaker.before_call()
        except CircuitOpenError:
            rec["outcome"] = "circuit_open"
            raise ModelOutageError("Configured AI model gateway is currently unavailable (circuit open)") from None
        return client, breaker

    @classmethod
    def _call(cls, client, breaker, req: ProviderRequest, s: Settings, rec: dict[str, Any]) -> prov.ProviderResult:
        try:
            result = cls._call_with_retries(client, req, s, rec)
        except ModelOutageError as exc:
            # Provider health only: a rejected key or a bad envelope counts, a rate limit or outage counts, but not our own validation.
            breaker.record_failure()
            raise exc
        breaker.record_success()
        rec["response_model"] = result.response_model
        cls._account(rec, result, req)
        return result

    @classmethod
    def _invoke(cls, s: Settings, task: str, facts: dict[str, Any], rec: dict[str, Any]) -> dict[str, Any]:
        mode = s.ai_provider_mode
        client, breaker = cls._guard(s, rec)
        if mode == "stub":
            rec.update(outcome="stub", response_model=STUB_METADATA[0], model_version=STUB_METADATA[1], attempts=0)
            return {"summary": f"[STUB: no model was called] [{task}] Processed {len(facts)} minimised claim context keys safely.", "stub": True, **rec}
        req = ProviderRequest(task=task, system=prov.SYSTEM_PROMPT, user=prov.build_user_prompt(task, facts),
                              max_output_tokens=s.ai_max_output_tokens, timeout_seconds=s.ai_timeout_seconds)
        result = cls._call(client, breaker, req, s, rec)
        parsed = cls._validate(result.text, rec)
        rec["outcome"] = "ok"
        return {**parsed.model_dump(), "stub": False, **rec}

    @classmethod
    def generate_vision(cls, *, task: str, system: str, user: str, images: list[prov.ImagePart], parse: Callable[[str], Any]) -> dict[str, Any]:
        """One image-and-text call with the same timeout, retry, breaker, budget and release-approval controls as text calls.

        `parse` turns the model text into validated data or raises MalformedOutput or SchemaViolation. Stub mode has no vision model and raises.
        Returns {"data": parsed, "invocation": record}. The record never holds image bytes, only their hashes.
        """
        s = get_settings()
        mode = s.ai_provider_mode
        agent, prompt_version = _agent_ctx.get() or (None, None)
        rec: dict[str, Any] = {
            "invocation_id": f"inv-{uuid.uuid4().hex[:12]}", "at": datetime.now(timezone.utc).isoformat(), "task": task, "agent": agent,
            "provider": mode, "requested_model": None, "response_model": None, "model_version": None, "prompt_version": prompt_version,
            "prompt_template_version": VISION_TEMPLATE_VERSION, "outcome": None, "attempts": 0, "latency_ms": 0,
            "tokens_input": None, "tokens_output": None, "token_source": None, "cost_inr": "0", "is_stub": mode == "stub",
            "image_count": len(images), "image_sha256": [i.sha256 for i in images],
        }
        t0 = time.perf_counter()
        try:
            with span("model.vision", provider=mode, task=task, images=len(images)) as sp:
                client, breaker = cls._guard(s, rec)
                if mode == "stub":
                    rec["outcome"] = "not_configured"
                    raise ProviderConfigError("The stub provider has no vision model; a human assessor must review the photos")
                req = ProviderRequest(task=task, system=system, user=user, max_output_tokens=s.ai_vision_max_output_tokens,
                                      timeout_seconds=s.ai_vision_timeout_seconds, images=tuple(images))
                result = cls._call(client, breaker, req, s, rec)
                try:
                    data = parse(result.text)
                except ModelOutageError as exc:
                    rec["outcome"] = exc.outcome
                    raise
                rec["outcome"] = "ok"
                rec["output_sha256"] = hashlib.sha256(result.text.encode("utf-8")).hexdigest()
                sp.set(outcome=rec["outcome"], attempts=rec["attempts"])
            health_record("model_gateway", ok=True, seconds=time.perf_counter() - t0)
            return {"data": data, "invocation": dict(rec)}
        except ModelOutageError as exc:
            rec["outcome"] = rec["outcome"] or exc.outcome
            rec["error"] = str(exc)[:200]
            if rec["outcome"] in ("timeout", "rate_limited", "provider_error", "provider_rejected", "circuit_open", "outage_flag"):
                health_record("model_gateway", ok=False, seconds=time.perf_counter() - t0)
            exc.invocation = dict(rec)  # type: ignore[attr-defined]
            raise
        finally:
            rec["latency_ms"] = int((time.perf_counter() - t0) * 1000)
            _record(rec)

    @classmethod
    def _call_with_retries(cls, client, req: ProviderRequest, s: Settings, rec: dict[str, Any]) -> prov.ProviderResult:
        policy = RetryPolicy(max_attempts=max(1, s.ai_max_attempts), base_delay_s=0.5, max_delay_s=5.0)
        deadline = time.monotonic() + s.ai_total_deadline_seconds
        attempt = 0
        while True:
            attempt += 1
            rec["attempts"] = attempt
            try:
                return cast(prov.ProviderResult, client.complete(req))
            except (ProviderTimeout, ProviderRateLimited, ProviderUnavailable) as exc:
                delay = policy.delay(attempt)
                if isinstance(exc, ProviderRateLimited) and exc.retry_after is not None:
                    delay = min(max(delay, exc.retry_after), policy.max_delay_s)
                if attempt >= policy.max_attempts or time.monotonic() + delay >= deadline:
                    rec["outcome"] = exc.outcome
                    raise
                _sleep(delay)

    @classmethod
    def _account(cls, rec: dict[str, Any], result: prov.ProviderResult, req: ProviderRequest) -> None:
        from services.observability.traces import estimate_cost_inr, estimate_tokens

        if result.input_tokens is not None and result.output_tokens is not None:
            tin, tout, src = result.input_tokens, result.output_tokens, "provider_reported"
        else:
            tin, tout, src = estimate_tokens(req.system + req.user), estimate_tokens(result.text), "estimated"
        cost = estimate_cost_inr(rec["requested_model"] or "", tin, tout)
        rec.update(tokens_input=tin, tokens_output=tout, token_source=src, cost_inr=str(cost))
        _spend(tin + tout, cost)

    @classmethod
    def _validate(cls, text: str, rec: dict[str, Any]) -> AdvisorySummary:
        from services.agent_runtime.llm_gateway import validate_model_output

        try:
            data = prov.parse_json_object(text)
        except MalformedOutput:
            rec["outcome"] = "malformed_output"
            raise
        try:
            parsed = AdvisorySummary.model_validate(data)
        except ValidationError as exc:
            rec["outcome"] = "schema_violation"
            raise SchemaViolation(f"model output did not match the advisory schema ({len(exc.errors())} problems)") from None
        joined = " ".join([parsed.summary, *parsed.observations])
        problems = validate_model_output(joined)
        if problems or mask_text_pii(joined) != joined:
            rec["outcome"] = "unsafe_output"
            raise UnsafeOutput("model output made a decision or repeated personal data; a human must review")
        return parsed
