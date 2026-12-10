from __future__ import annotations

import jwt
import pytest

from packages.config import Settings, get_settings
from packages.contracts.errors import DomainError
from packages.security.auth import Role, UserContext, create_access_token, decode_access_token
from packages.security.secrets import assert_production_secrets

STRONG = "x" * 48


def _prod(**kw) -> Settings:
    base = dict(app_env="production", demo_auth_enabled=False, jwt_secret_key=STRONG)
    base.update(kw)
    return Settings(_env_file=None, **base)


def test_production_startup_fails_with_demo_auth_enabled():
    with pytest.raises(RuntimeError, match="DEMO_AUTH_ENABLED"):
        assert_production_secrets(_prod(demo_auth_enabled=True))


@pytest.mark.parametrize("secret", ["demo-synthetic-dev-secret-change-in-prod-32chars", "changeme", "short"])
def test_production_startup_fails_with_dev_or_weak_secret(secret):
    with pytest.raises(RuntimeError, match="JWT_SECRET_KEY"):
        assert_production_secrets(_prod(jwt_secret_key=secret))


def test_production_startup_ok_with_hardened_config():
    assert_production_secrets(_prod())


def test_demo_auth_inactive_in_production_even_if_flag_set():
    assert Settings(_env_file=None, app_env="production", demo_auth_enabled=True).demo_auth_active is False


def test_local_demo_login_still_works(client):
    r = client.post("/api/v1/auth/login", json={"email": "handler@demo.in"})
    assert r.status_code == 200


def test_unknown_email_gets_no_token(client):
    r = client.post("/api/v1/auth/login", json={"email": "nobody@example.com"})
    assert r.status_code == 401
    assert "access_token" not in r.text


def test_demo_endpoints_hidden_when_demo_auth_disabled(client, monkeypatch):
    monkeypatch.setenv("DEMO_AUTH_ENABLED", "false")
    get_settings.cache_clear()
    try:
        assert client.post("/api/v1/auth/login", json={"email": "handler@demo.in"}).status_code == 404
        assert client.get("/api/v1/auth/users").status_code == 404
        assert client.post("/api/v1/operations/seed-reset").status_code == 404
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


def test_inactive_user_cannot_login(client):
    from services.claims.db import SessionLocal
    from services.claims.models import User

    db = SessionLocal()
    try:
        u = db.query(User).filter(User.email == "handler@demo.in").first()
        u.is_active = False
        db.commit()
        assert client.post("/api/v1/auth/login", json={"email": "handler@demo.in"}).status_code == 401
        u.is_active = True
        db.commit()
    finally:
        db.close()


def _ctx() -> UserContext:
    return UserContext(user_id="u1", tenant_id="t1", email="a@b.in", name="A", role=Role.CLAIMS_HANDLER)


def test_token_with_wrong_audience_or_issuer_rejected():
    s = get_settings()
    for claim, bad in (("aud", "other-api"), ("iss", "evil")):
        payload = jwt.decode(create_access_token(_ctx()), options={"verify_signature": False, "verify_aud": False})
        payload[claim] = bad
        tok = jwt.encode(payload, s.jwt_secret_key, algorithm=s.jwt_algorithm)
        with pytest.raises(DomainError):
            decode_access_token(tok)


def test_expired_token_rejected():
    s = get_settings()
    payload = jwt.decode(create_access_token(_ctx()), options={"verify_signature": False, "verify_aud": False})
    payload["exp"] = payload["iat"] - 10
    with pytest.raises(DomainError):
        decode_access_token(jwt.encode(payload, s.jwt_secret_key, algorithm=s.jwt_algorithm))
