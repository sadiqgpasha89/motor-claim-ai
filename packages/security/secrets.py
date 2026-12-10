"""Secrets access. The env provider is for local work. Production should use a secrets manager behind the same interface."""
from __future__ import annotations

import os
from typing import Protocol

from packages.config import Settings

DEMO_SECRET_PREFIX = "demo-"


class SecretsProvider(Protocol):
    def get(self, name: str) -> str | None: ...


class EnvSecretsProvider:
    def get(self, name: str) -> str | None:
        return os.environ.get(name.upper())


KNOWN_DEV_SECRETS = {
    "demo-synthetic-dev-secret-change-in-prod-32chars",
    "changeme",
    "secret",
    "dev-secret",
}
MIN_PROD_SECRET_LENGTH = 32


def assert_production_secrets(settings: Settings) -> None:
    """Fail closed: refuse to start in production with demo auth, a development secret or a weak signing key."""
    if not settings.is_production:
        return
    problems: list[str] = []
    if settings.demo_auth_enabled:
        problems.append("DEMO_AUTH_ENABLED must be false in production (email-only login is demo-only)")
    key = settings.jwt_secret_key
    if key.startswith(DEMO_SECRET_PREFIX) or key.lower() in KNOWN_DEV_SECRETS:
        problems.append("JWT_SECRET_KEY is a known development/demo value")
    elif len(key) < MIN_PROD_SECRET_LENGTH:
        problems.append(f"JWT_SECRET_KEY must be at least {MIN_PROD_SECRET_LENGTH} characters")
    if problems:
        raise RuntimeError("Refusing to start in production: " + "; ".join(problems) + ".")
