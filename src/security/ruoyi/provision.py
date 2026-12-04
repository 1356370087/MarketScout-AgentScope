"""Register the first-party OIDC client/resource and bootstrap the issuer signing key."""

import asyncio
import hashlib
import json
import os

from sqlalchemy import text

from .server import configure_upstream


async def provision():
    configure_upstream()
    from config.database import DataSourceRegistry
    from config.get_redis import RedisUtil
    from module_identity.security.client_auth import (
        hash_client_secret,
        verify_client_secret,
    )
    from module_identity.service.key_service import OidcKeyManagementService

    issuer = os.environ["MARKETSCOUT_OIDC_ISSUER"].rstrip("/")
    redis = await RedisUtil.create_redis_pool(log_enabled=False)
    try:
        await redis.ping()
        async with DataSourceRegistry.session() as db:
            await db.execute(text("SELECT pg_advisory_xact_lock(1297306449,26)"))
            ids = {}
            for client, grants, variable in (
                (
                    "marketscout-web",
                    ["authorization_code", "refresh_token"],
                    "MARKETSCOUT_OIDC_WEB_SECRET",
                ),
                ("marketscout-resource", ["client_credentials"], "MARKETSCOUT_OIDC_RESOURCE_SECRET"),
            ):
                secret = os.environ[variable]
                if not 32 <= len(secret.encode()) <= 72:
                    raise ValueError(f"{variable} must contain 32–72 bytes")
                args = {
                    "client": client,
                    "grants": json.dumps(grants),
                    "responses": json.dumps(["code"] if client == "marketscout-web" else []),
                }
                await db.execute(
                    text("""INSERT INTO sys_oauth_client(client_id,client_name,client_type,
                    token_endpoint_auth_method,grant_types,response_types,require_pkce,require_consent,
                    trusted_client,create_time,update_time) VALUES(:client,:client,'confidential',
                    'client_secret_basic',cast(:grants AS jsonb),cast(:responses AS jsonb),1,0,1,now(),now())
                    ON CONFLICT(client_id) DO NOTHING"""),
                    args,
                )
                pk = await db.scalar(
                    text("SELECT client_pk FROM sys_oauth_client WHERE client_id=:client"), args
                )
                ids[client] = pk
                hashes = (
                    (
                        await db.execute(
                            text(
                                "SELECT secret_hash FROM sys_oauth_client_secret WHERE client_pk=:pk AND status='active'"
                            ),
                            {"pk": pk},
                        )
                    )
                    .scalars()
                    .all()
                )
                if hashes and not any(verify_client_secret(secret, item) for item in hashes):
                    raise ValueError(f"{variable} differs from the registered client secret")
                if not hashes:
                    await db.execute(
                        text("""INSERT INTO sys_oauth_client_secret(secret_id,client_pk,secret_hash,
                        secret_hint,not_before,create_by,create_time) VALUES(gen_random_uuid()::text,:pk,:hash,
                        'configured',now(),'deploy',now())"""),
                        {"pk": pk, "hash": hash_client_secret(secret)},
                    )
            await db.execute(
                text("""INSERT INTO sys_oauth_client(client_id,client_name,client_type,token_endpoint_auth_method,
                grant_types,response_types,require_pkce,require_consent,trusted_client,create_time,update_time)
                VALUES('marketscout-cli','MarketScout 命令行','public','none','["authorization_code","refresh_token"]',
                '["code"]',1,1,0,now(),now()) ON CONFLICT(client_id) DO NOTHING""")
            )
            cli = await db.scalar(
                text("SELECT client_pk FROM sys_oauth_client WHERE client_id='marketscout-cli'")
            )
            web = ids["marketscout-web"]
            audience = issuer + "/resources/marketscout"
            await db.execute(
                text("""INSERT INTO sys_oauth_resource(resource_id,resource_name,audience,
                introspection_client_pk,allowed_claims,create_by,update_by,create_time,update_time)
                VALUES('marketscout','MarketScout',:aud,:pk,'["sub"]','deploy','deploy',now(),now())
                ON CONFLICT(resource_id) DO UPDATE SET allowed_claims=excluded.allowed_claims
                WHERE sys_oauth_resource.audience=excluded.audience AND sys_oauth_resource.introspection_client_pk=excluded.introspection_client_pk"""),
                {"aud": audience, "pk": ids["marketscout-resource"]},
            )
            resource = await db.scalar(
                text(
                    "SELECT resource_pk FROM sys_oauth_resource WHERE resource_id='marketscout' AND audience=:aud"
                ),
                {"aud": audience},
            )
            if resource is None:
                raise ValueError("issuer differs from registered resource audience")
            await db.execute(
                text("""INSERT INTO sys_oauth_scope(scope_code,scope_name,scope_type,resource_pk,
                claims,consent_required,sensitive,create_by,update_by,create_time,update_time)
                VALUES('marketscout.access','MarketScout','resource',:resource,'[]',0,0,'deploy','deploy',now(),now())
                ON CONFLICT(scope_code) DO NOTHING"""),
                {"resource": resource},
            )
            for pk in (web, cli):
                await db.execute(
                    text("""INSERT INTO sys_oauth_client_resource(client_pk,resource_pk,is_default,create_time)
                    VALUES(:pk,:resource,1,now()) ON CONFLICT DO NOTHING"""),
                    {"pk": pk, "resource": resource},
                )
                await db.execute(
                    text("""INSERT INTO sys_oauth_client_scope(client_pk,scope_pk,is_default,pre_authorized,create_time)
                    SELECT :pk,scope_pk,1,:trusted,now() FROM sys_oauth_scope
                    WHERE scope_code IN ('openid','offline_access','marketscout.access') ON CONFLICT DO NOTHING"""),
                    {"pk": pk, "trusted": int(pk == web)},
                )
            for pk, kind, path in (
                (web, "redirect", "/api/auth/oidc/callback"),
                (web, "post_logout", "/login"),
                (cli, "redirect", "/auth-center/cli"),
            ):
                uri = issuer + path
                await db.execute(
                    text("""INSERT INTO sys_oauth_client_uri(client_pk,uri_type,uri,uri_hash,is_default,create_time)
                    VALUES(:web,:kind,:uri,:digest,1,now()) ON CONFLICT DO NOTHING"""),
                    {
                        "web": pk,
                        "kind": kind,
                        "uri": uri,
                        "digest": hashlib.sha256(uri.encode()).hexdigest(),
                    },
                )
            await db.commit()
            await OidcKeyManagementService.bootstrap(
                db, kid="marketscout-initial", actor="deploy", redis=redis
            )
    finally:
        await redis.aclose()
        await DataSourceRegistry.dispose_all()


if __name__ == "__main__":
    asyncio.run(provision())
