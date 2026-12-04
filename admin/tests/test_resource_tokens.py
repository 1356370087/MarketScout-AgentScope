from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException

from security.ruoyi import provider
from security.ruoyi.limits import introspection_bucket


def test_only_verified_resource_introspection_has_its_own_budget(monkeypatch):
    monkeypatch.setenv("MARKETSCOUT_OIDC_RESOURCE_SECRET", "fixture")
    monkeypatch.setenv("RUOYI_INTROSPECTION_PER_MINUTE", "450")
    for endpoint, client, secret in [
        ("token", "marketscout-resource", "fixture"),
        ("introspect", "other", "fixture"),
        ("introspect", "marketscout-resource", "incorrect"),
    ]:
        assert introspection_bucket(endpoint, client, secret, "key", 60) == ("key", 60)
    assert introspection_bucket("introspect", "marketscout-resource", "fixture", "key", 60) == (
        "key:verified-resource",
        450,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ({}, 200),
        ({"client_id": "marketscout-cli"}, 200),
        ({"active": False}, 401),
        ({"token_type": "refresh_token"}, 401),
        ({"gty": "client_credentials"}, 401),
        ({"client_id": "other"}, 401),
        ({"aud": "other"}, 401),
        ({"scope": "openid"}, 401),
        ({"ver": None}, 401),
        ({"iss": "https://other.example"}, 401),
    ],
)
async def test_user_resource_profile(monkeypatch, override, expected):
    issuer = "https://identity.example"
    claims = {
        "active": True,
        "iss": issuer,
        "token_type": "Bearer",
        "gty": "authorization_code",
        "client_id": "marketscout-web",
        "aud": [issuer + "/resources/marketscout"],
        "sub": str(uuid4()),
        "sid": str(uuid4()),
        "scope": "openid marketscout.access",
        "ver": 3,
        **override,
    }
    monkeypatch.setenv("MARKETSCOUT_OIDC_ISSUER", issuer)
    monkeypatch.setenv("MARKETSCOUT_OIDC_RESOURCE_SECRET", "fixture")
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=claims))
    )
    monkeypatch.setattr(provider.httpx, "AsyncClient", lambda **kwargs: client)
    current = AsyncMock(return_value=object())
    monkeypatch.setattr(provider, "resolve_session", current)
    if expected == 200:
        assert await provider.authenticate(None, "fixture-token") is current.return_value
        current.assert_awaited_once_with(None, claims["sub"], claims["sid"], 3)
    else:
        with pytest.raises(HTTPException) as error:
            await provider.authenticate(None, "fixture-token")
        assert error.value.status_code == expected
        current.assert_not_awaited()
