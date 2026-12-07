"""Credential-owning sandbox Gateway (compatibility facade).

Cohesive sub-modules:
- ``gateway_models``: DTOs, run contexts, remote budget/egress ledgers, and v2 model execution
- ``gateway_egress``: egress precheck, approvals, classifier, and hybrid outbound inspection
- ``gateway_tools``: governed tool catalog, execution, lookup, and local authorization
- ``gateway_app``: FastAPI application factory and process entrypoint
"""

from __future__ import annotations

from market_scout.platform.runtime import getenv as config_getenv

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from pydantic import ConfigDict, Field

from market_scout.agentscope_runtime.sandbox_catalog import native_tools_scope
from market_scout.agentscope_runtime.sandbox_provider import (
    STRUCTURED_OUTPUT_TOOL_NAME,
    NativeGatewayProvider,
)
from market_scout.configuration import Configuration
from market_scout.models.protocol_errors import ModelGatewayError, parse_structured_json
from market_scout.sandbox.approvals import SecurityApproval, SecurityApprovalStore
from market_scout.sandbox.crypto import (
    NonceReplayCache,
    SandboxDerivedKeys,
    decode_task_token,
    validate_timestamp,
    verify_payload,
)
from market_scout.sandbox.egress_classifier import (
    EgressClassificationEntry,
    EgressClassifier,
    EgressClassifierLimits,
    EgressModelCall,
    EgressModelReply,
)
from market_scout.sandbox.egress_mode import (
    effective_egress_mode,
    policy_baseline_mode,
)
from market_scout.sandbox.internal_api import (
    ApprovalConsumeRequest,
    ApprovalCreateRequest,
    ApprovalWaitRequest,
    BudgetFailRequest,
    BudgetReserveRequest,
    BudgetSettleRequest,
    EgressClassificationLoadRequest,
    EgressClassificationRecordRequest,
    EgressHealthRequest,
    EgressModeGetRequest,
    EgressTargetCheckRequest,
    OperationGetRequest,
    OperationTransitionRequest,
    SandboxInternalClient,
    ServiceRequest,
    TaskActivityPublishRequest,
    ToolBudgetReserveRequest,
    ToolBudgetSettleRequest,
    ToolOperationGetRequest,
)
from market_scout.sandbox.policy import egress_target_from_url
from market_scout.sandbox.schema import (
    SandboxProfile,
    command_policy_decision,
    domain_matches,
    filesystem_path_allowed,
    policy_digest,
    resolve_profile,
    tool_policy_decision,
)
from market_scout.sandbox.wire import (
    GatewayCatalogToolV1,
    GatewayModelOutcomeV2,
    GatewayModelRequestV2,
    GatewayToolCatalogOutcomeV1,
    GatewayToolCatalogRequestV1,
    GatewayToolOutcomeV1,
    GatewayToolRequestV1,
)


from market_scout.sandbox.gateway_app import create_gateway_app, main
from market_scout.sandbox.gateway_egress import GatewayEgressMixin
from market_scout.sandbox.gateway_models import (
    GATEWAY_CREDENTIAL_MAX_TTL_SECONDS,
    GATEWAY_CREDENTIAL_SWEEP_SECONDS,
    _EGRESS_MODE_CACHE_TTL_SECONDS,
    EgressPrecheck,
    GatewayModelExecutionMixin,
    GatewayRunContext,
    GatewayRunRegistrationRequest,
    GatewayRunUnregisterRequest,
    RemoteBudgetGate,
    RemoteEgressLedger,
    _wire_message_payload,
    _wire_message_text,
    _wire_structured_args,
    approval_deadline,
)
from market_scout.sandbox.gateway_tools import GatewayToolsMixin

logger = logging.getLogger(__name__)


class GatewayRuntime(
    GatewayEgressMixin,
    GatewayToolsMixin,
    GatewayModelExecutionMixin,
):
    """In-memory credential vault and governed model/tool/egress gateway."""

    def __init__(self, configurable: Configuration) -> None:
        """Initialize credentials, run registry and API authority client."""
        self.configurable = configurable
        self.keys = SandboxDerivedKeys.from_env(
            configurable.sandbox_root_signing_key or "", role="gateway"
        )
        self.runs: dict[str, GatewayRunContext] = {}
        self.operation_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self.model_gateways: dict[str, NativeGatewayProvider] = {}
        self.egress_classifiers: dict[str, EgressClassifier] = {}
        self.native_fetch_ledgers = {}
        self.research_cache_locks = {}
        self._native_model_app = None
        self._internal_asgi_client: httpx.AsyncClient | None = None
        self._internal_asgi_loop: asyncio.AbstractEventLoop | None = None
        self._egress_classifier_locks: dict[str, asyncio.Lock] = {}
        self._egress_mode_cache: dict[str, tuple[float, str | None]] = {}
        self.nonces = NonceReplayCache()
        self.internal = SandboxInternalClient(
            config_getenv("SANDBOX_API_INTERNAL_URL", "http://api:2024"),
            configurable.sandbox_root_signing_key or "",
        )

    def get_internal_asgi_client(self) -> httpx.AsyncClient:
        """Return a pooled stateless ASGI transport client for internal model RPCs."""
        loop = asyncio.get_running_loop()
        if self._native_model_app is None:
            self._native_model_app = create_gateway_app(self)
        if (
            self._internal_asgi_client is None
            or self._internal_asgi_client.is_closed
            or self._internal_asgi_loop is not loop
        ):
            self._internal_asgi_client = httpx.AsyncClient(
                transport=httpx.ASGITransport(self._native_model_app),
                base_url="http://gateway-internal",
            )
            self._internal_asgi_loop = loop
        return self._internal_asgi_client

    async def aclose(self) -> None:
        """Release pooled HTTP/ASGI transports cleanly on Gateway shutdown."""
        if self._internal_asgi_client is not None and not self._internal_asgi_client.is_closed:
            await self._internal_asgi_client.aclose()
        self._internal_asgi_client = None
        self._internal_asgi_loop = None
        if hasattr(self.internal, "aclose"):
            await self.internal.aclose()

    def register(self, request: GatewayRunRegistrationRequest) -> None:
        """Register a signed frozen run and ephemeral credentials in memory."""
        validate_timestamp(request.service_timestamp)
        if not verify_payload(
            request.signed_payload(), request.service_signature, self.keys.service_auth
        ):
            raise ValueError("sandbox_service_auth_invalid")
        self.nonces.consume(
            f"gateway-register:{request.run_id}",
            request.service_nonce,
            expires_at=time.time() + 60,
        )
        now = time.time()
        if request.expires_at <= now:
            raise ValueError("sandbox_gateway_registration_expired")
        if request.expires_at > now + GATEWAY_CREDENTIAL_MAX_TTL_SECONDS + 30:
            raise ValueError("sandbox_gateway_registration_ttl_out_of_range")
        self.evict_expired_runs(now=now)
        existing = self.runs.get(request.run_id)
        if existing is not None and existing.fence_token > request.fence_token:
            raise ValueError("stale_fence")
        if existing is not None and existing.fence_token == request.fence_token:
            current_fingerprint = str(
                existing.config.get("metadata", {}).get("run_config_fingerprint")
                or ""
            )
            next_fingerprint = str(
                request.frozen_config.get("metadata", {}).get(
                    "run_config_fingerprint"
                )
                or ""
            )
            if (
                current_fingerprint
                and next_fingerprint
                and current_fingerprint != next_fingerprint
            ):
                raise ValueError("sandbox_gateway_frozen_config_mismatch")
        if existing is not None and existing.fence_token < request.fence_token:
            self._remove_run_context(request.run_id)
            existing = None
        # A task-level registration refreshes the frozen config and expiry but
        # intentionally carries no model credential.  Replacing the whole map
        # here would erase the Run-scoped LiteLLM key installed by the API just
        # before workers are admitted.  Preserve same-fence credentials and
        # overlay any explicitly refreshed values; a new fence still starts
        # from an empty vault.
        merged_api_keys = (
            dict(existing.api_keys)
            if existing is not None and existing.fence_token == request.fence_token
            else {}
        )
        credentials_changed = (
            existing is not None
            and existing.fence_token == request.fence_token
            and any(
                existing.api_keys.get(k) != v for k, v in request.api_keys.items()
            )
        )
        merged_api_keys.update(request.api_keys)
        if credentials_changed:
            stale_gateway = self.model_gateways.pop(request.run_id, None)
            if stale_gateway is not None:
                try:
                    asyncio.get_running_loop().create_task(stale_gateway.aclose())
                except RuntimeError:
                    pass
        config = {
            "configurable": dict(request.frozen_config.get("configurable") or {}),
            "metadata": {
                **dict(request.frozen_config.get("metadata") or {}),
                "sandbox_gateway_physical": True,
                "run_fence_token": request.fence_token,
            },
        }
        # Same-fence task registrations may carry an older copy of the run.
        # Never let them revoke an API-approved fetch extension.
        if existing is not None and existing.fence_token == request.fence_token:
            prior = existing.config.get("metadata", {}).get("fetch_budget_extension", {})
            incoming = config["metadata"].get("fetch_budget_extension", {})
            if int(prior.get("extra_fetches", 0)) > int(incoming.get("extra_fetches", 0)):
                config["metadata"]["fetch_budget_extension"] = dict(prior)
        # Physical observability is returned to the API; Gateway never opens .runs.
        config["configurable"].update(
            {
                "token_usage_accounting_enabled": False,
                "sqlite_observability_enabled": False,
                "event_log_enabled": False,
                "apiKeys": dict(merged_api_keys),
                "_sandbox_credential_vault": {},
            }
        )
        if request.api_keys.get("mcp_subject_token"):
            config["configurable"]["mcp_subject_token"] = request.api_keys[
                "mcp_subject_token"
            ]
        if existing is not None and existing.fence_token == request.fence_token:
            prior_vault = existing.config.get("configurable", {}).get(
                "_sandbox_credential_vault"
            )
            if isinstance(prior_vault, dict):
                config["configurable"]["_sandbox_credential_vault"] = prior_vault
        self.runs[request.run_id] = GatewayRunContext(
            config=config,
            frozen_config=request.frozen_config,
            fence_token=request.fence_token,
            api_keys=merged_api_keys,
            registered_at=(
                existing.registered_at
                if existing is not None
                and existing.fence_token == request.fence_token
                else time.time()
            ),
            expires_at=(
                max(existing.expires_at, request.expires_at)
                if existing is not None
                and existing.fence_token == request.fence_token
                else request.expires_at
            ),
        )

    @staticmethod
    def _wipe_run_context(context: GatewayRunContext) -> None:
        """Remove every in-memory reference to per-run credential material."""
        configurable = context.config.get("configurable")
        if isinstance(configurable, dict):
            for key in ("apiKeys", "_sandbox_credential_vault"):
                secret_map = configurable.pop(key, None)
                if isinstance(secret_map, dict):
                    secret_map.clear()
            configurable.pop("mcp_subject_token", None)
        context.api_keys.clear()
        context.config.clear()

    def _remove_run_context(
        self,
        run_id: str,
        *,
        clear_fetch_budget: bool = False,
    ) -> bool:
        """Wipe one run context and all per-operation synchronization state."""
        context = self.runs.pop(run_id, None)
        gateway = self.model_gateways.pop(run_id, None)
        if gateway is not None:
            try:
                asyncio.get_running_loop().create_task(gateway.aclose())
            except RuntimeError:
                pass
        self.egress_classifiers.pop(run_id, None)
        self._egress_classifier_locks.pop(run_id, None)
        self._egress_mode_cache.pop(run_id, None)
        if context is not None:
            self._wipe_run_context(context)
        for key in [key for key in self.operation_locks if key[0] == run_id]:
            self.operation_locks.pop(key, None)
        if clear_fetch_budget:
            from market_scout.web.pipeline import clear_run_web_cache

            self.native_fetch_ledgers.pop(run_id, None)
            self.research_cache_locks.pop(run_id, None)
            clear_run_web_cache(run_id)
        return context is not None

    def evict_expired_runs(self, *, now: float | None = None) -> list[str]:
        """Wipe run credentials after their maximum registered task-token TTL."""
        current = time.time() if now is None else now
        expired = sorted(
            run_id
            for run_id, context in self.runs.items()
            if context.expires_at <= current
        )
        for run_id in expired:
            self._remove_run_context(run_id, clear_fetch_budget=True)
        return expired

    async def reap_expired_runs(
        self,
        *,
        interval_seconds: float = GATEWAY_CREDENTIAL_SWEEP_SECONDS,
    ) -> None:
        """Continuously enforce Credential Vault expiry without API cleanup."""
        while True:
            self.evict_expired_runs()
            await asyncio.sleep(max(0.01, interval_seconds))

    def unregister(self, request: GatewayRunUnregisterRequest) -> None:
        """Replay-protected deletion of ephemeral run credentials and locks."""
        validate_timestamp(request.service_timestamp)
        if not verify_payload(
            request.signed_payload(), request.service_signature, self.keys.service_auth
        ):
            raise ValueError("sandbox_service_auth_invalid")
        self.nonces.consume(
            f"gateway-unregister:{request.run_id}",
            request.service_nonce,
            expires_at=time.time() + 60,
        )
        context = self.runs.get(request.run_id)
        if context is not None and context.fence_token != request.fence_token:
            raise ValueError("stale_fence")
        self._remove_run_context(request.run_id, clear_fetch_budget=True)

    def authorize_task(
        self,
        request: (
            GatewayModelRequestV2
            | GatewayToolRequestV1
            | GatewayToolCatalogRequestV1
        ),
        *,
        authorization: str,
        timestamp: float,
        nonce: str,
    ) -> tuple[Any, GatewayRunContext]:
        """Validate task claims, timestamp, nonce and live ownership epoch."""
        validate_timestamp(timestamp)
        if not authorization.startswith("Bearer "):
            raise ValueError("sandbox_task_token_missing")
        claims = decode_task_token(authorization[7:], self.keys)
        self.nonces.consume(claims.jti, nonce, expires_at=claims.expires_at)
        self.evict_expired_runs()
        context = self.runs.get(request.run_id)
        if context is None:
            raise ValueError("sandbox_gateway_run_not_registered")
        if (
            claims.run_id != request.run_id
            or claims.task_id != request.task_id
            or claims.fence_token != context.fence_token
        ):
            raise ValueError("sandbox_task_token_claim_mismatch")
        bundle, _profile_id, _profile = resolve_profile(
            Configuration.from_runnable_config(context.config)
        )
        if bundle is not None:
            expected_policy_digest = policy_digest(bundle)
            if claims.policy_digest != expected_policy_digest:
                raise ValueError("sandbox_task_token_policy_mismatch")
        # Only the host-issued Supervisor task can exercise that tool role.
        # Model roles are independent and keep their existing role contract.
        if isinstance(request, (GatewayToolRequestV1, GatewayToolCatalogRequestV1)) and (
            request.role not in {"researcher", "supervisor"}
            or (request.role == "supervisor" and claims.task_id != "supervisor")
        ):
            raise ValueError("sandbox_task_tool_role_mismatch")
        return claims, context

    def authorize_api_model(
        self,
        request: GatewayModelRequestV2,
        *,
        timestamp: float,
        nonce: str,
        fence_token: int,
        signature: str,
    ) -> GatewayRunContext:
        """Authenticate one trusted API model request with the service key."""
        validate_timestamp(timestamp)
        self.evict_expired_runs()
        context = self.runs.get(request.run_id)
        if context is None:
            raise ValueError("sandbox_gateway_run_not_registered")
        if context.fence_token != fence_token:
            raise ValueError("stale_fence")
        signed = {
            "request": request.model_dump(mode="json"),
            "timestamp": timestamp,
            "nonce": nonce,
            "fence_token": fence_token,
        }
        if not verify_payload(signed, signature, self.keys.service_auth):
            raise ValueError("sandbox_service_auth_invalid")
        self.nonces.consume(
            f"api-model:{request.run_id}:{fence_token}",
            nonce,
            expires_at=time.time() + 60,
        )
        return context


if __name__ == "__main__":
    main()
