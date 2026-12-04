"""Run the upstream OIDC protocol and MarketScout account adapter in one service."""

import json
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException
from sqlalchemy import text
from sqlalchemy.engine import make_url


def configure_upstream():
    if int(os.getenv("RUOYI_INTROSPECTION_PER_MINUTE", "600")) < 1:
        raise ValueError("RUOYI_INTROSPECTION_PER_MINUTE must be positive")
    database = make_url(os.environ["IAM_DATABASE_URL"])
    issuer = os.environ["MARKETSCOUT_OIDC_ISSUER"].rstrip("/")
    os.environ.setdefault("REDIS_HOST", os.getenv("LITELLM_REDIS_HOST") or "172.22.208.30")
    os.environ.setdefault("REDIS_PORT", os.getenv("LITELLM_REDIS_PORT") or "6379")
    os.environ.setdefault("REDIS_DATABASE", os.getenv("RUOYI_REDIS_DATABASE") or "2")
    os.environ.setdefault("REDIS_PASSWORD", os.getenv("RUOYI_REDIS_PASSWORD") or "")
    if os.environ.get("APP_ENV") == "development":
        os.environ["APP_ENV"] = "dev"
    os.environ.update(
        IAM_IDENTITY_PROVIDER="ruoyi",
        OIDC_ENABLED="true",
        OIDC_ISSUER=issuer,
        OIDC_PUBLIC_BASE_URL=issuer,
        OIDC_INTERACTION_LOGIN_URL=issuer + "/auth-center/login",
        OIDC_INTERACTION_CONSENT_URL=issuer + "/auth-center/consent",
        OIDC_INTERACTION_ERROR_URL=issuer + "/auth-center/error",
        DB_SOURCES=json.dumps(
            {
                "primary": {
                    "db_type": "postgresql",
                    "db_host": database.host,
                    "db_port": database.port or 5432,
                    "db_username": database.username,
                    "db_password": database.password,
                    "db_database": database.database,
                    "db_echo": False,
                }
            }
        ),
    )


def create_app():
    configure_upstream()
    from config.database import DataSourceRegistry
    from config.get_redis import RedisUtil
    from exceptions.handle import handle_exception
    from module_identity.controller.auth_center_controller import auth_center_controller
    from module_identity.controller.authorization_controller import (
        authorization_controller,
    )
    from module_identity.controller.discovery_controller import discovery_controller
    from module_identity.controller.interaction_controller import interaction_controller
    from module_identity.controller.token_controller import token_controller
    from module_identity.service.runtime_service import OidcRuntimeService

    from security.rbac.database import dispose_engine, get_db, get_engine
    from security.rbac.dependencies import (
        _extract_bearer,
        get_current_principal,
        require_active_user,
        require_permissions,
    )
    from security.rbac.routers import admin_router, auth_router

    from .provider import authenticate

    @asynccontextmanager
    async def lifespan(app):
        app.state.redis = await RedisUtil.create_redis_pool(log_enabled=False)
        try:
            await app.state.redis.ping()
            async with get_engine().connect() as conn:
                if not await conn.scalar(text("SELECT EXISTS(SELECT 1 FROM ruoyi.ms_cutover)")):
                    raise RuntimeError("ruoyi_identity_cutover_pending")
            await OidcRuntimeService.validate_runtime(app)
            await OidcRuntimeService.start_background_tasks(app)
            yield
        finally:
            await OidcRuntimeService.stop_background_tasks(app)
            await app.state.redis.aclose()
            await DataSourceRegistry.dispose_all()
            await dispose_engine()

    app = FastAPI(title="MarketScout 若依身份服务", lifespan=lifespan)
    handle_exception(app)
    # Upstream formats its native HTTP errors differently. MarketScout routes
    # use real HTTP status codes so the BFF can distinguish logout and denial.
    from fastapi.exception_handlers import http_exception_handler

    app.add_exception_handler(HTTPException, http_exception_handler)
    from fastapi.responses import JSONResponse

    from market_scout.platform import runtime as platform_runtime
    from market_scout.platform.store import PlatformError, get_store

    @app.middleware("http")
    async def mail_policy(request, call_next):
        path = request.url.path
        mail_route = path in {
            "/auth/register",
            "/auth/verify-email",
            "/auth/email-verification/resend",
            "/auth/password/forgot",
            "/auth/password/reset",
        } or path.endswith("/send-password-reset")
        if not mail_route or not platform_runtime.enabled():
            return await call_next(request)
        try:
            row = await get_store().active()
        except PlatformError as exc:
            if exc.detail != "platform_configuration_required":
                return JSONResponse({"detail": exc.detail}, status_code=exc.status)
            document = {}
        else:
            document = row["document"]
        services = {k: v for k, v in document.get("services", {}).items() if k.startswith("IAM_")}
        services.setdefault("IAM_PUBLIC_BASE_URL", os.environ["MARKETSCOUT_OIDC_ISSUER"])
        config = {"services": services, "credential_refs": document.get("credential_refs", {})}
        secrets = await platform_runtime.credential_values(
            config, None, allowed_names={"IAM_SMTP_PASSWORD"}
        )
        with platform_runtime.scope(config, secrets=secrets):
            from security.rbac.settings import get_settings

            settings = get_settings()
            if settings.is_production and settings.mail_backend != "smtp":
                return JSONResponse({"detail": "production_requires_smtp"}, status_code=503)
            return await call_next(request)

    async def current(authorization: str | None = Header(default=None), db=Depends(get_db)):
        return await authenticate(db, _extract_bearer(authorization))

    app.dependency_overrides[get_current_principal] = current
    for controller in (
        auth_center_controller,
        discovery_controller,
        authorization_controller,
        interaction_controller,
        token_controller,
    ):
        app.include_router(controller)
    from fastapi import APIRouter

    accounts = APIRouter()
    accounts.routes.extend(
        route for route in auth_router.routes if route.path not in {"/auth/login", "/auth/refresh"}
    )
    app.include_router(accounts)
    app.include_router(admin_router)

    @app.get("/admin/menus")
    async def menus(principal=Depends(require_active_user), db=Depends(get_db)):
        rows = await db.execute(
            text("""SELECT path,menu_name AS label,remark FROM ruoyi.sys_menu
            WHERE menu_type='C' AND status='0' AND visible='0' ORDER BY order_num""")
        )
        return [
            {"path": r.path, "label": r.label}
            for r in rows
            if principal.permissions.intersection(r.remark.split(","))
        ]

    @app.get("/admin/identity-events", dependencies=[Depends(require_permissions("iam.audit.read"))])
    async def identity_events(db=Depends(get_db)):
        from market_scout.research_time import business_time_fields

        rows = await db.execute(
            text("""SELECT event_id::text AS id,create_time,event_type,subject_id,
            client_id,result FROM ruoyi.sys_oauth_audit_log ORDER BY event_id DESC LIMIT 100""")
        )
        return [business_time_fields(row) for row in rows.mappings()]

    @app.get("/readyz")
    async def ready(db=Depends(get_db)):
        if not await db.scalar(text("SELECT EXISTS(SELECT 1 FROM ruoyi.ms_cutover)")):
            raise HTTPException(503, "identity_cutover_pending")
        await app.state.redis.ping()
        readiness = await OidcRuntimeService.inspect_readiness(db)
        if not readiness.ready:
            raise HTTPException(503, "signing_key_unavailable")
        return {"ready": True}

    return app
