"""Resolve an authenticated MarketScout resource user from the RuoYi authority."""

import os
from uuid import UUID

import httpx
from fastapi import HTTPException
from sqlalchemy import text

from security.rbac.principal import Principal
from security.rbac.repositories import collect_user_permissions


async def resolve_session(db, subject: str, sid: str, version: int | None = None):
    result = await db.execute(
        text("""
        SELECT u.email,u.ms_status AS status,s.auth_version FROM ruoyi.sys_identity_subject s
        JOIN ruoyi.sys_user u USING(user_id) JOIN ruoyi.sys_sso_session t USING(user_id,subject_id)
        WHERE s.subject_id=:subject AND t.sid=:sid AND t.status='active' AND t.revoked_at IS NULL
          AND t.auth_version=s.auth_version AND u.status='0' AND u.del_flag='0'
          AND u.ms_status IN ('active','pending_approval')
          AND t.absolute_expires_at>now() AND t.idle_expires_at>now()
    """),
        {"subject": subject, "sid": sid},
    )
    user = result.mappings().first()
    if user is None or (version is not None and user["auth_version"] != version):
        return None
    roles, permissions = await collect_user_permissions(db, subject)
    return Principal(
        subject,
        user["email"],
        user["status"],
        sid,
        frozenset(roles),
        frozenset(permissions),
        user["auth_version"],
    )


async def authenticate(db, token: str) -> Principal:
    issuer = os.environ["MARKETSCOUT_OIDC_ISSUER"].rstrip("/")
    origin = os.environ.get("MARKETSCOUT_OIDC_ORIGIN", issuer).rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            response = await client.post(
                origin + "/oauth2/introspect",
                auth=("marketscout-resource", os.environ["MARKETSCOUT_OIDC_RESOURCE_SECRET"]),
                data={"token": token, "token_type_hint": "access_token"},
            )
            response.raise_for_status()
            claims = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(503, "identity_provider_unavailable") from exc
    if not isinstance(claims, dict):
        raise HTTPException(503, "invalid_introspection_response")
    audience = claims.get("aud")
    if isinstance(audience, str):
        audience = [audience]
    if (
        claims.get("active") is not True
        or claims.get("iss") != issuer
        or claims.get("token_type") != "Bearer"
        or claims.get("gty") not in {"authorization_code", "refresh_token"}
        or type(claims.get("ver")) is not int
        or issuer + "/resources/marketscout" not in (audience or [])
        or claims.get("client_id") not in {"marketscout-web", "marketscout-cli"}
        or "marketscout.access" not in claims.get("scope", "").split()
        or not claims.get("sid")
    ):
        raise HTTPException(401, "invalid_resource_token")
    try:
        subject = str(UUID(claims["sub"]))
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise HTTPException(401, "invalid_user_subject") from exc
    principal = await resolve_session(db, subject, claims["sid"], claims.get("ver"))
    if principal is None:
        raise HTTPException(401, "session_revoked")
    return principal


async def authorized_cutover_owner(old, principal, owner):
    """Recheck the current user and the original authorization recorded at cutover."""
    from security.rbac.database import session_scope

    if (
        principal is None
        or principal.user_id != owner
        or not principal.is_active
        or not principal.session_id
        or not principal.has("research.run.create")
        or principal.authz_version != old.get("authz_version")
    ):
        return None
    async with session_scope() as db:
        eligible = await db.scalar(
            text("""SELECT EXISTS(SELECT 1 FROM ruoyi.ms_previous_sessions
            WHERE session_id=cast(:sid AS uuid) AND subject_id=cast(:owner AS uuid) AND auth_version=:version)"""),
            {"sid": old["session_id"], "owner": owner, "version": principal.authz_version},
        )
        current = (
            await resolve_session(db, owner, principal.session_id, principal.authz_version)
            if eligible
            else None
        )
    return current if current and current.has("research.run.create") else None


async def rebind_legacy_run(recovery, principal, owner):
    """Only an explicit owner action can replace a pre-cutover session under its run lease."""
    old = recovery.snapshot.application["identity"]
    current = await authorized_cutover_owner(old, principal, owner)
    if current is None:
        return False
    snapshot = recovery.snapshot.model_copy(deep=True)
    snapshot.application["identity"] = {**old, "provider": "ruoyi", "session_id": current.session_id}
    await recovery.save(snapshot)
    return True
