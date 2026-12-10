from __future__ import annotations

from typing import Any

from packages.config import get_settings


class ModelOutageError(Exception):
    """Raised when the configured LLM/vision provider is unavailable."""


MODEL_METADATA: dict[str, tuple[str, str]] = {
    "gemini": ("gemini-2.5-flash", "2026-04"),
    "anthropic": ("claude-sonnet-4", "2026-04"),
}
STUB_METADATA = ("motorclaim-deterministic-stub", "1.0.0")


def model_metadata_for(provider: str) -> tuple[str, str]:
    return MODEL_METADATA.get(provider, STUB_METADATA)


class ModelGateway:
    """Provider-agnostic gateway supporting stub, Gemini, and Anthropic with outage fallback."""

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
        return model_metadata_for(get_settings().ai_provider_mode)

    @classmethod
    def generate_structured_summary(cls, *, task: str, facts: dict[str, Any]) -> str:
        if cls.is_outage_active():
            raise ModelOutageError("Configured AI model gateway is currently unavailable (circuit open)")
        # A live model runs only with a valid signed release approval; otherwise agents degrade to the human route like in an outage.
        from services.evaluation.release import provider_is_enabled

        if not provider_is_enabled(get_settings().ai_provider_mode):
            raise ModelOutageError("The configured AI model has no valid signed release approval; routing to human review")
        return f"[{task}] Processed {len(facts)} minimised claim context keys safely."
