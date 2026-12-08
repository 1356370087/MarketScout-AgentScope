"""Worker-side Tool proxy for Gateway-owned implementations."""

# Delegating properties intentionally mirror the structural Tool protocol.

from __future__ import annotations

from market_scout.platform.runtime import environment as config_environment

import asyncio
import hashlib
import json
import os
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
from pydantic import BaseModel, SecretStr

from market_scout.sandbox.wire import GatewayToolOutcomeV1, GatewayToolRequestV1
from market_scout.tools.base import (
    ProgressCallback,
    Tool,
    ToolContext,
    ToolExecutionZone,
    ToolResult,
)
from market_scout.tools.governance import (
    ApprovalPendingError,
    ToolError,
    ToolOutcomeError,
)

TOOL_RECEIPT_LOOKUP_SECONDS = 60


def _request_for(
    tool: Tool,
    input: BaseModel,
    context: ToolContext,
) -> GatewayToolRequestV1:
    from market_scout.agentscope_runtime.runtime_limits import current_deadline_at
    metadata = context.config.get("metadata", {})
    arguments = input.model_dump(mode="json")
    stable = {
        "run_id": metadata.get("run_id"),
        "task_id": metadata.get("task_id"),
        "tool_call_id": context.tool_call_id,
        "tool": tool.name,
        "arguments": arguments,
    }
    logical_id = context.operation_id or (
        "gateway-tool:"
        + hashlib.sha256(
            json.dumps(stable, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    )
    return GatewayToolRequestV1(
        run_id=str(metadata.get("run_id") or "default"),
        task_id=str(metadata.get("task_id") or "researcher"),
        role=context.role,
        stage=str(metadata.get("sandbox_tool_stage") or "researching"),
        execution_zone=getattr(
            tool.execution_zone,
            "value",
            str(tool.execution_zone),
        ),
        logical_operation_id=logical_id,
        tool_call_id=context.tool_call_id,
        tool_name=tool.name,
        arguments=arguments,
        wave_id=str(metadata.get("research_wave_id") or ""),
        deadline_at=current_deadline_at(),
    )


async def _call_gateway(
    path: str,
    tool: Tool,
    input: BaseModel,
    context: ToolContext,
    *, gateway_url: str | None = None, task_token: SecretStr | None = None,
) -> GatewayToolOutcomeV1:
    gateway_url = gateway_url if gateway_url is not None else config_environment.get("SANDBOX_GATEWAY_URL", "")
    task_token = task_token.get_secret_value() if task_token is not None else config_environment.get("SANDBOX_TASK_TOKEN", "")
    if not gateway_url or not task_token:
        raise RuntimeError("sandbox_gateway_not_configured")
    request = _request_for(tool, input, context)
    from market_scout.agentscope_runtime.telemetry import current_traceparent

    traceparent = current_traceparent(request.run_id)

    def headers():
        return {"Authorization": f"Bearer {task_token}",
                "Content-Type": "application/json",
                "X-Sandbox-Timestamp": str(time.time()),
                "X-Sandbox-Nonce": secrets.token_urlsafe(24),
                "traceparent": traceparent}
    async with httpx.AsyncClient(base_url=gateway_url, timeout=None) as client:
        try:
            response = await client.post(path, content=request.model_dump_json(), headers=headers())
            response.raise_for_status()
        except (httpx.RequestError, httpx.HTTPStatusError) as exc:
            if path != "/v1/tools/call" or (
                isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500
            ):
                raise
            outcome = None
            deadline = time.monotonic() + TOOL_RECEIPT_LOOKUP_SECONDS
            while (remaining := deadline - time.monotonic()) > 0:
                try:
                    response = await client.post("/v1/tools/lookup", content=request.model_dump_json(),
                        headers=headers(), timeout=min(5, remaining))
                    response.raise_for_status()
                    if response.json() is not None:
                        outcome = GatewayToolOutcomeV1.model_validate(response.json())
                        break
                except httpx.HTTPStatusError as error:
                    if error.response.status_code < 500:
                        break
                except httpx.RequestError:
                    pass
                await asyncio.sleep(min(2, max(0, deadline - time.monotonic())))
            if outcome is None:
                raise  # Preserve unknown execution; never repeat the tool POST.
        else:
            outcome = GatewayToolOutcomeV1.model_validate(response.json())
        if (outcome.logical_operation_id != request.logical_operation_id
                or outcome.tool_call_id != request.tool_call_id):
            raise RuntimeError("sandbox_gateway_tool_response_mismatch")
        return outcome


@dataclass(frozen=True, slots=True)
class GatewayToolProxy:
    """Preserve a tool's model contract while moving physical execution to Gateway."""

    remote_execution = True

    delegate: Tool
    gateway_url: str | None = None
    task_token: SecretStr | None = field(default=None, repr=False)

    @property
    def name(self):
        return self.delegate.name

    @property
    def input_schema(self):
        return self.delegate.input_schema

    @property
    def origin(self):
        return self.delegate.origin

    @property
    def effect(self):
        return self.delegate.effect

    @property
    def retryable(self):
        return self.delegate.retryable

    @property
    def concurrency_safe(self):
        return self.delegate.concurrency_safe

    @property
    def supports_idempotency(self):
        return getattr(self.delegate, "supports_idempotency", False)

    @property
    def max_output_chars(self):
        return self.delegate.max_output_chars

    @property
    def execution_zone(self) -> ToolExecutionZone:
        return ToolExecutionZone.GATEWAY

    async def description(self, input: BaseModel | None = None) -> str:
        return await self.delegate.description(input)

    def prompt(self, config):
        return self.delegate.prompt(config)

    def is_enabled(self, config):
        return self.delegate.is_enabled(config)

    def egress_urls(self, input: dict[str, Any]) -> list[str]:
        return self.delegate.egress_urls(input)

    async def call(
        self,
        input: BaseModel,
        context: ToolContext,
        on_progress: ProgressCallback[Any] | None = None,
    ) -> ToolResult[Any]:
        del on_progress
        outcome = await _call_gateway(
            "/v1/tools/call",
            self.delegate,
            input,
            context,
            gateway_url=self.gateway_url, task_token=self.task_token,
        )
        if outcome.status == "approval_required":
            raise ApprovalPendingError(
                str(
                    (outcome.error or {}).get("message")
                    or "sandbox egress approval pending"
                ),
                approval_id=str(outcome.approval_id or ""),
                domain=str((outcome.error or {}).get("domain") or ""),
            )
        if outcome.status != "completed":
            message = (outcome.error or {}).get("message") or "sandbox_gateway_tool_failed"
            raise ToolOutcomeError(ToolError(
                error_type=(outcome.error or {}).get("error_type", "unknown"),
                tool_name=self.name, message=str(message),
                detail=(outcome.error or {}).get("detail") or {},
            ))
        return ToolResult(output=outcome.output, metadata=outcome.metadata)


@dataclass(frozen=True, slots=True)
class AuthorizedLocalToolProxy(GatewayToolProxy):
    """Require Gateway authorization before invoking a Worker-local tool."""

    @property
    def execution_zone(self) -> ToolExecutionZone:
        return ToolExecutionZone.SANDBOX_LOCAL

    async def call(
        self,
        input: BaseModel,
        context: ToolContext,
        on_progress: ProgressCallback[Any] | None = None,
    ) -> ToolResult[Any]:
        outcome = await _call_gateway(
            "/v1/tools/authorize-local",
            self.delegate,
            input,
            context,
            gateway_url=self.gateway_url, task_token=self.task_token,
        )
        if outcome.status != "completed":
            message = (outcome.error or {}).get("message") or "sandbox_local_tool_denied"
            raise RuntimeError(str(message))
        return await self.delegate.call(input, context, on_progress)


def proxy_gateway_tools(tools: list[Tool]) -> list[Tool]:
    """Proxy Gateway tools and authorize every sandbox-local execution."""
    return [
        GatewayToolProxy(tool)
        if getattr(tool, "execution_zone", ToolExecutionZone.GATEWAY)
        is ToolExecutionZone.GATEWAY
        else AuthorizedLocalToolProxy(tool)
        for tool in tools
    ]
