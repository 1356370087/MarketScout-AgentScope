"""FastAPI HTTP application factory and CLI entrypoint for the Sandbox Gateway."""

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


from market_scout.sandbox.gateway_models import (
    GATEWAY_CREDENTIAL_SWEEP_SECONDS,
    GatewayRunRegistrationRequest,
    GatewayRunUnregisterRequest,
)

logger = logging.getLogger(__name__)


def create_gateway_app(
    runtime: GatewayRuntime,
    *,
    credential_sweep_seconds: float = GATEWAY_CREDENTIAL_SWEEP_SECONDS,
) -> FastAPI:
    """Create the task-data and trusted-control Gateway application."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        reaper = getattr(runtime, "reap_expired_runs", None)
        if not callable(reaper):
            try:
                yield
            finally:
                close_runtime = getattr(runtime, "aclose", None)
                if callable(close_runtime):
                    await close_runtime()
            return
        task = asyncio.create_task(
            reaper(interval_seconds=credential_sweep_seconds)
        )
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            close_runtime = getattr(runtime, "aclose", None)
            if callable(close_runtime):
                await close_runtime()
            from market_scout.documents.database import close_document_pool
            from market_scout.documents.embeddings import close_embedding_clients

            try:
                await close_embedding_clients()
            finally:
                await close_document_pool()
            from market_scout.agentscope_runtime.telemetry import (
                shutdown as shutdown_telemetry,
            )

            with suppress(Exception):
                await asyncio.to_thread(shutdown_telemetry)

    app = FastAPI(
        title="MarketScout Sandbox Gateway",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        evict = getattr(runtime, "evict_expired_runs", None)
        if callable(evict):
            evict()
        from market_scout.platform import runtime as platform_runtime
        response = {"status": "ok", "registered_runs": len(runtime.runs)}
        if platform_runtime.enabled():
            from market_scout.sandbox.schema import load_policy_bundle, policy_digest
            response["policy_digest"] = policy_digest(load_policy_bundle(runtime.configurable.sandbox_policy_path))
            response["platform_revision_id"] = (platform_runtime.snapshot() or {}).get("revision_id")
        return response

    @app.post("/internal/v1/runs/register")
    async def register_run(request: GatewayRunRegistrationRequest) -> dict[str, str]:
        try:
            runtime.register(request)
        except ValueError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        return {"status": "registered"}

    @app.post("/internal/v1/runs/unregister")
    async def unregister_run(
        request: GatewayRunUnregisterRequest,
    ) -> dict[str, str]:
        try:
            runtime.unregister(request)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"status": "unregistered"}


    @app.post("/v2/models/lookup", response_model=GatewayModelOutcomeV2 | None)
    @app.post("/v2/models/complete", response_model=GatewayModelOutcomeV2)
    async def complete_model_v2(
        request: GatewayModelRequestV2,
        http_request: Request,
        authorization: str = Header(default="", alias="Authorization"),
        timestamp: float = Header(alias="X-Sandbox-Timestamp"),
        nonce: str = Header(alias="X-Sandbox-Nonce"),
        service_signature: str = Header(
            default="",
            alias="X-Sandbox-Service-Signature",
        ),
        fence_token: int | None = Header(
            default=None,
            alias="X-Sandbox-Fence-Token",
        ),
        traceparent: str | None = Header(default=None, alias="traceparent"),
    ) -> GatewayModelOutcomeV2:
        """Complete one governed Wire V2 model request."""
        try:
            if authorization.startswith("Bearer "):
                _claims, context = runtime.authorize_task(
                    request,
                    authorization=authorization,
                    timestamp=timestamp,
                    nonce=nonce,
                )
            else:
                if fence_token is None or not service_signature:
                    raise ValueError("sandbox_model_auth_missing")
                context = runtime.authorize_api_model(
                    request,
                    timestamp=timestamp,
                    nonce=nonce,
                    fence_token=fence_token,
                    signature=service_signature,
                )
        except ValueError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        if http_request.url.path == "/v2/models/lookup":
            return await runtime.lookup_model_operation_v2(request, context)
        from market_scout.agentscope_runtime.telemetry import (
            _set_span_error,
            gateway_span,
        )

        with gateway_span(
            "model",
            run_id=request.run_id,
            task_id=request.task_id,
            role=request.role,
            traceparent=traceparent,
            model=request.model,
        ) as span:
            outcome = await runtime.invoke_model_operation_v2(request, context)
            if outcome.served_model:
                span.set_attribute("gen_ai.response.model", outcome.served_model)
            if outcome.provider:
                span.set_attribute("gen_ai.provider.name", outcome.provider)
            if outcome.usage.get("input_tokens") is not None:
                span.set_attribute(
                    "gen_ai.usage.input_tokens", outcome.usage["input_tokens"]
                )
            if outcome.usage.get("output_tokens") is not None:
                span.set_attribute(
                    "gen_ai.usage.output_tokens", outcome.usage["output_tokens"]
                )
            if outcome.status != "completed":
                _set_span_error(span, outcome.error_code or outcome.status)
            return outcome



    @app.post(
        "/v1/tools/catalog",
        response_model=GatewayToolCatalogOutcomeV1,
    )
    async def tool_catalog(
        request: GatewayToolCatalogRequestV1,
        authorization: str = Header(default="", alias="Authorization"),
        timestamp: float = Header(alias="X-Sandbox-Timestamp"),
        nonce: str = Header(alias="X-Sandbox-Nonce"),
    ) -> GatewayToolCatalogOutcomeV1:
        try:
            _claims, context = runtime.authorize_task(
                request,
                authorization=authorization,
                timestamp=timestamp,
                nonce=nonce,
            )
        except ValueError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        return await runtime.tool_catalog(request, context)

    @app.post("/v1/tools/call", response_model=GatewayToolOutcomeV1)
    async def invoke_tool(
        request: GatewayToolRequestV1,
        authorization: str = Header(default="", alias="Authorization"),
        timestamp: float = Header(alias="X-Sandbox-Timestamp"),
        nonce: str = Header(alias="X-Sandbox-Nonce"),
        traceparent: str | None = Header(default=None, alias="traceparent"),
    ) -> GatewayToolOutcomeV1:
        try:
            _claims, context = runtime.authorize_task(
                request,
                authorization=authorization,
                timestamp=timestamp,
                nonce=nonce,
            )
        except ValueError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        from market_scout.agentscope_runtime.telemetry import (
            _set_span_error,
            gateway_span,
        )

        with gateway_span(
            "tool",
            run_id=request.run_id,
            task_id=request.task_id,
            role=request.role,
            traceparent=traceparent,
            tool_name=request.tool_name,
        ) as span:
            outcome = await runtime.invoke_tool(request, context)
            if outcome.status == "failed" or outcome.error:
                err_type = (
                    outcome.error.get("error_type")
                    if isinstance(outcome.error, dict)
                    else None
                )
                _set_span_error(span, str(err_type or "gateway_tool_failed"))
            return outcome

    @app.post("/v1/tools/lookup", response_model=GatewayToolOutcomeV1 | None)
    async def lookup_tool(
        request: GatewayToolRequestV1,
        authorization: str = Header(default="", alias="Authorization"),
        timestamp: float = Header(alias="X-Sandbox-Timestamp"),
        nonce: str = Header(alias="X-Sandbox-Nonce"),
    ):
        try:
            _claims, context = runtime.authorize_task(request, authorization=authorization,
                timestamp=timestamp, nonce=nonce)
        except ValueError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        return await runtime.lookup_tool_operation(request, context)

    @app.post("/v1/tools/authorize-local", response_model=GatewayToolOutcomeV1)
    async def authorize_local_tool(
        request: GatewayToolRequestV1,
        authorization: str = Header(default="", alias="Authorization"),
        timestamp: float = Header(alias="X-Sandbox-Timestamp"),
        nonce: str = Header(alias="X-Sandbox-Nonce"),
    ) -> GatewayToolOutcomeV1:
        try:
            _claims, context = runtime.authorize_task(
                request,
                authorization=authorization,
                timestamp=timestamp,
                nonce=nonce,
            )
        except ValueError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        return await runtime.authorize_local_tool(request, context)

    return app


def main() -> None:
    """Run the Gateway service on the internal task network."""
    import asyncio

    import uvicorn

    configurable = Configuration.from_runnable_config(None)
    if not configurable.sandbox_enabled:
        raise SystemExit("SANDBOX_ENABLED must be true for sandbox-gateway")
    if config_getenv("SANDBOX_GATEWAY_FAKE_PROVIDER", "false").lower() in {
        "1",
        "true",
        "yes",
        "on",
    } and config_getenv("APP_ENV", "production").lower() not in {
        "development",
        "test",
    }:
        raise SystemExit(
            "SANDBOX_GATEWAY_FAKE_PROVIDER is restricted to development/test"
        )
    from market_scout.sandbox.gateway import GatewayRuntime

    runtime = GatewayRuntime(configurable)

    async def serve() -> None:
        from market_scout.sandbox.egress_proxy import GatewayEgressProxy

        proxy = GatewayEgressProxy(runtime)
        proxy_server = await asyncio.start_server(
            proxy.handle,
            "0.0.0.0",
            int(config_getenv("SANDBOX_GATEWAY_PROXY_PORT", "8080")),
        )
        server = uvicorn.Server(
            uvicorn.Config(
                create_gateway_app(runtime),
                host="0.0.0.0",
                port=int(config_getenv("SANDBOX_GATEWAY_PORT", "8081")),
                log_level="info",
            )
        )
        async with proxy_server:
            # start_server already accepts connections. Let the HTTP server's
            # signal handling end this scope and close the proxy listener too.
            await server.serve()

    asyncio.run(serve())
