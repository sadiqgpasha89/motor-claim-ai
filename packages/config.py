from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "local"
    app_name: str = "MotorClaim AI Intelligence Solution"
    log_level: str = "INFO"

    database_url: str = "sqlite:///./motor_claim_ai.db"
    redis_url: str = "redis://localhost:6379/0"

    jwt_secret_key: str = "demo-synthetic-dev-secret-change-in-prod-32chars"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 480
    # HMAC key for audit checkpoints. Falls back to the JWT secret; use a separate key held outside the database host in production.
    audit_signing_key: str = ""
    jwt_issuer: str = "motor-claim-ai"
    jwt_audience: str = "motor-claim-ai-api"

    # Email-only demo login. Honoured only in local/demo environments; production startup fails if enabled.
    demo_auth_enabled: bool = True

    evidence_storage_dir: str = "./evidence_store"
    max_upload_size_mb: int = 25
    ocr_languages: str = "eng"  # Tesseract language codes, for example eng+hin when the hin language pack is installed

    ai_provider_mode: str = "stub"  # stub | gemini | anthropic
    ai_simulate_outage: bool = False
    gemini_api_key: str = ""
    anthropic_api_key: str = ""
    # Provider clients. Secrets come from the environment or a secret manager only and are never logged.
    anthropic_model: str = "claude-sonnet-4"
    anthropic_model_version: str = "2026-04"
    anthropic_base_url: str = "https://api.anthropic.com"
    gemini_model: str = "gemini-2.5-flash"
    gemini_model_version: str = "2026-04"
    gemini_base_url: str = "https://generativelanguage.googleapis.com"
    ai_timeout_seconds: float = 20.0
    ai_total_deadline_seconds: float = 45.0
    ai_max_attempts: int = 3
    ai_max_output_tokens: int = 600
    ai_vision_max_output_tokens: int = 2000
    ai_vision_timeout_seconds: float = 45.0
    ai_breaker_failure_threshold: int = 3
    ai_breaker_reset_seconds: float = 30.0
    ai_daily_token_budget: int = 2_000_000
    ai_daily_cost_budget_inr: float = 1000.0

    integration_mode: str = "mock"  # mock | live

    mfa_step_up_enabled: bool = False

    # Distinct approvers (never the maker) needed before a governed rule version can be published.
    rule_required_approvals: int = 2
    dsr_response_days: int = 30

    # Outbox relay + SLA sweeps inside the API process. Off by default; production runs services.events.worker instead or enables this.
    background_jobs_enabled: bool = False
    relay_interval_seconds: float = 5.0

    @property
    def is_production(self) -> bool:
        return self.app_env.strip().lower() in {"production", "prod"}

    @property
    def demo_auth_active(self) -> bool:
        """Demo auth is on only when explicitly enabled AND the environment is not production."""
        return self.demo_auth_enabled and not self.is_production

    @property
    def rules_dir(self) -> Path:
        return PROJECT_ROOT / "rules"

    @property
    def knowledge_dir(self) -> Path:
        return PROJECT_ROOT / "knowledge"


@lru_cache
def get_settings() -> Settings:
    return Settings()
