from __future__ import annotations

import time
import uuid
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session

from apps.api.routes import claims, ev, governance, intelligence, observability, platform, portal, privacy, sla, tp
from apps.api.schemas import LoginRequest
from packages.config import get_settings
from packages.contracts.errors import DomainError, ErrorCode, register_exception_handlers
from packages.observability.logging import correlation_id_var
from packages.observability.telemetry import metrics, parse_traceparent, span, traceparent
from packages.security.auth import Role, UserContext, create_access_token, get_current_user, require_demo_auth
from packages.security.ratelimit import enforce as enforce_rate_limit
from packages.security.secrets import assert_production_secrets
from services.claims.db import SessionLocal, get_db, init_db
from services.claims.models import User
from services.rules_engine.security import security_controls


@asynccontextmanager
async def lifespan(_: FastAPI):
    if get_settings().is_production:
        # Production never creates, alters or seeds schema at startup. Migrations are a separate, gated deployment step.
        from services.claims.db import assert_schema_current

        assert_schema_current()
    else:
        init_db()
    if get_settings().demo_auth_active:
        from scripts.seed_demo import ensure_seeded

        db = SessionLocal()
        try:
            ensure_seeded(db)
        finally:
            db.close()
    stop = None
    task = None
    if get_settings().background_jobs_enabled:
        import asyncio

        from services.events.relay import run_forever

        stop = asyncio.Event()
        task = asyncio.create_task(run_forever(SessionLocal, interval_seconds=get_settings().relay_interval_seconds, stop=stop))
    try:
        yield
    finally:
        if task is not None and stop is not None:
            stop.set()
            await task


def create_app() -> FastAPI:
    settings = get_settings()
    assert_production_secrets(settings)
    from services.evaluation.release import assert_model_release_approved

    from services.agent_runtime.providers import validate_provider_config

    validate_provider_config(settings)  # an unsupported mode or a live mode with no key stops startup
    assert_model_release_approved(settings)  # a live model needs a signed release approval, in every environment
    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        description="Enterprise Motor Claim AI Intelligence Solution (India-first, DEMO / SYNTHETIC)",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def attach_correlation_id(request: Request, call_next):
        parent = parse_traceparent(request.headers.get("traceparent", ""))
        cid = request.headers.get("X-Correlation-ID") or (parent[0] if parent else str(uuid.uuid4()))
        token = correlation_id_var.set(cid)
        t0 = time.perf_counter()
        status = 500
        route = "unmatched"
        try:
            with span("http.request", method=request.method) as sp:
                try:
                    response = await call_next(request)
                    status = response.status_code
                finally:
                    matched = request.scope.get("route")
                    route = getattr(matched, "path", None) or "unmatched"
                    sp.set(route=route, status_code=status)
                    if status >= 500:
                        sp.status = "error"
                response.headers["X-Correlation-ID"] = cid
                response.headers["traceparent"] = traceparent()
                return response
        finally:
            metrics.inc("motorclaim_http_requests_total", help="API requests", method=request.method, route=route, status_class=f"{status // 100}xx")
            metrics.observe("motorclaim_http_request_duration_seconds", time.perf_counter() - t0, help="API request latency", method=request.method, route=route)
            correlation_id_var.reset(token)

    register_exception_handlers(app)

    @app.get("/health")
    def health():
        return {
            "status": "ok",
            "service": "motor-claim-ai-api",
            "mode": "DEMO_SYNTHETIC",
            "environment": settings.app_env,
            "ai_provider_mode": settings.ai_provider_mode,
            "integration_mode": settings.integration_mode,
        }

    @app.get("/ready")
    def ready():
        """Readiness: 503 until the database schema matches the deployed code."""
        from fastapi.responses import JSONResponse

        from services.claims.db import schema_status

        try:
            status = schema_status()
        except Exception as exc:  # noqa: BLE001 - any failure to reach the database means not ready
            return JSONResponse({"ready": False, "error": f"{type(exc).__name__}"}, status_code=503)
        return JSONResponse({"ready": status["ok"], **status}, status_code=200 if status["ok"] else 503)

    @app.post("/api/v1/auth/login", dependencies=[Depends(require_demo_auth)])
    def login(body: LoginRequest, db: Session = Depends(get_db)):
        """DEMO ONLY: email-only login. Not registered as available unless DEMO_AUTH_ENABLED in a non-production env."""
        u = db.query(User).filter(User.email == body.email).first()
        if not u or not u.is_active:
            # Only failed logins count, so a normal user is never throttled.
            enforce_rate_limit("failed_login", body.email.lower(), int(security_controls()["rate_limits_per_minute"]["failed_login"]))
            raise DomainError(ErrorCode.NOT_AUTHORISED, "Invalid or inactive demo user", status_code=401)
        ctx = UserContext(
            user_id=u.id,
            tenant_id=u.tenant_id,
            email=u.email,
            name=u.name,
            role=Role(u.role),
            partner_id=u.partner_id,
            branch=u.branch,
        )
        return {"access_token": create_access_token(ctx), "token_type": "bearer", "user": ctx.model_dump()}

    @app.get("/api/v1/auth/me")
    def me(user: UserContext = Depends(get_current_user)):
        return user.model_dump()

    @app.post("/api/v1/operations/seed-reset", dependencies=[Depends(require_demo_auth)])
    def reset_seed(user: UserContext = Depends(get_current_user), db: Session = Depends(get_db)):
        if user.role not in {Role.ADMIN, Role.CLAIMS_MANAGER}:
            raise DomainError(ErrorCode.NOT_AUTHORISED, "Admin or Claims Manager required to reset demo data", status_code=403)
        from scripts.seed_demo import reset_and_seed

        reset_and_seed(db)
        return {"status": "reseeded", "note": "All DEMO / SYNTHETIC claims reset cleanly."}

    app.include_router(claims.router)
    app.include_router(governance.router)
    app.include_router(tp.router)
    app.include_router(ev.router)
    app.include_router(sla.router)
    app.include_router(observability.router)
    app.include_router(intelligence.router)
    app.include_router(platform.router)
    app.include_router(portal.router)
    app.include_router(privacy.router)
    return app


app = create_app()
