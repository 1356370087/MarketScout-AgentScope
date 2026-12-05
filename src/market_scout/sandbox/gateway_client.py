"""API-side trusted control client for sandbox-gateway."""

from __future__ import annotations

from market_scout.platform.runtime import getenv as config_getenv

import asyncio
import os
import secrets
import time
from typing import Any

import httpx

from market_scout.configuration import Configuration
from market_scout.sandbox.crypto import SandboxDerivedKeys, sign_payload
from market_scout.sandbox.gateway import (
    GATEWAY_CREDENTIAL_MAX_TTL_SECONDS,
    GatewayRunRegistrationRequest,
    GatewayRunUnregisterRequest,
)
from market_scout.sandbox.schema import resolve_profile

GATEWAY_UNREGISTER_MAX_ATTEMPTS = 3
GATEWAY_UNREGISTER_RETRY_BASE_SECONDS = 0.1
_GATEWAY_ENV_CREDENTIAL_KEYS = (
    "TAVILY_API_KEY",
    "FIRECRAWL_API_KEY",
    "BRAVE_API_KEY",
    "DEEPSEEK_API_KEY",
)


def _default_registration_expiry(
    configurable: Configuration,
    *,
    now: float,
) -> float:
    """Bound the Vault entry to the maximum expected task-token lifetime."""
    _bundle, _profile_id, profile = resolve_profile(configurable)
    ttl = float(profile.resources.timeout_seconds + 60)
    if configurable.run_deadline_seconds is not None:
        ttl = max(ttl, float(configurable.run_deadline_seconds + 60))
    return now + min(ttl, GATEWAY_CREDENTIAL_MAX_TTL_SECONDS)


def split_gateway_registration(
    config: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, str]]:
    """Separate frozen non-secrets from ephemeral per-run credentials."""
    configurable = dict(config.get("configurable", {}))
    configurable.pop("sandbox_root_signing_key", None)
    raw_api_keys = configurable.pop("apiKeys", {})
    credentials = (
        {
            str(key): str(value)
            for key, value in raw_api_keys.items()
            if isinstance(value, str)
        }
        if isinstance(raw_api_keys, dict)
        else {}
    )
    # In the normal self-hosted mode, credentials come from the API process
    # environment instead of configurable.apiKeys.  Copy only the explicit
    # search/fetch allowlist into the in-memory Gateway Vault; never serialize
    # these values into the frozen config or Worker payload.
    if config_getenv("GET_API_KEYS_FROM_CONFIG", "false").lower() != "true":
        for key in _GATEWAY_ENV_CREDENTIAL_KEYS:
            value = (config_getenv(key) or "").strip()
            if value:
                credentials[key] = value
    for key in list(configurable):
        normalized = key.lower()
        if normalized == "mcp_subject_token" or normalized.endswith(
            ("_api_key", "_secret_key", "_access_token", "_auth_token")
        ):
            value = configurable.pop(key)
            if isinstance(value, str) and value:
                credentials[key] = value
    return (
        {
            "configurable": configurable,
            "metadata": dict(config.get("metadata", {})),
        },
        credentials,
    )


class SandboxGatewayControlClient:
    """Register frozen run configuration and ephemeral credentials in Gateway."""

    def __init__(self, configurable: Configuration) -> None:
        """Initialize the trusted Gateway control client."""
        self.configurable = configurable
        self.keys = SandboxDerivedKeys.from_env(
            configurable.sandbox_root_signing_key or "", role="api"
        )
        self._client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None

    def _http_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if (
            self._client is None
            or self._client.is_closed
            or self._client_loop is not loop
        ):
            self._client = httpx.AsyncClient(
                base_url=self.configurable.sandbox_gateway_url,
                timeout=30.0,
                limits=httpx.Limits(max_connections=50, max_keepalive_connections=10),
            )
            self._client_loop = loop
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None
        self._client_loop = None

    async def register_run(
        self,
        *,
        run_id: str,
        fence_token: int,
        frozen_config: dict[str, Any],
        api_keys: dict[str, str],
        expires_at: float | None = None,
    ) -> None:
        """Register one frozen run and its non-persistent OAP credentials."""
        now = time.time()
        request = GatewayRunRegistrationRequest(
            run_id=run_id,
            fence_token=fence_token,
            frozen_config=frozen_config,
            api_keys=api_keys,
            expires_at=(
                expires_at
                if expires_at is not None
                else _default_registration_expiry(self.configurable, now=now)
            ),
            service_timestamp=now,
            service_nonce=secrets.token_urlsafe(24),
            service_signature="pending",
        )
        request.service_signature = sign_payload(
            request.signed_payload(), self.keys.service_auth
        )
        response = await self._http_client().post(
            "/internal/v1/runs/register",
            content=request.model_dump_json(),
            headers={"Content-Type": "application/json"},
        )
        response.raise_for_status()

    async def unregister_run(self, *, run_id: str, fence_token: int) -> None:
        """Erase credentials with fresh-nonce retries for transient failures."""
        last_error: Exception | None = None
        client = self._http_client()
        for attempt in range(GATEWAY_UNREGISTER_MAX_ATTEMPTS):
            request = GatewayRunUnregisterRequest(
                run_id=run_id,
                fence_token=fence_token,
                service_timestamp=time.time(),
                service_nonce=secrets.token_urlsafe(24),
                service_signature="pending",
            )
            request.service_signature = sign_payload(
                request.signed_payload(), self.keys.service_auth
            )
            try:
                response = await client.post(
                    "/internal/v1/runs/unregister",
                    content=request.model_dump_json(),
                    headers={"Content-Type": "application/json"},
                )
                response.raise_for_status()
                return
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code < 500:
                    raise
                last_error = exc
            except httpx.RequestError as exc:
                last_error = exc
            if attempt + 1 < GATEWAY_UNREGISTER_MAX_ATTEMPTS:
                await asyncio.sleep(
                    GATEWAY_UNREGISTER_RETRY_BASE_SECONDS * (2**attempt)
                )
        if last_error is not None:
            raise last_error
        raise RuntimeError("sandbox_gateway_unregister_failed")
