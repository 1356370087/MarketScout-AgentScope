"""Sandbox Gateway governed tool catalog, invocation, lookup, and local authorization."""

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
    EgressPrecheck,
    GatewayRunContext,
    RemoteBudgetGate,
    _resolve_gateway_attr,
    approval_deadline,
)

logger = logging.getLogger(__name__)


class GatewayToolsMixin:
    """Tool catalog discovery, governed execution, idempotent lookup, and local authorization."""

    @native_tools_scope
    async def tool_catalog(
        self,
        request: GatewayToolCatalogRequestV1,
        context: GatewayRunContext,
    ) -> GatewayToolCatalogOutcomeV1:
        """Return permission-filtered Gateway tool schemas, never implementations."""
        from market_scout.agentscope_runtime.sandbox_catalog import (
            assembled_tools as assemble_toolset,
        )
        from market_scout.tools.base import (
            ToolExecutionZone,
            tool_to_model_definition,
        )
        from market_scout.tools.governance import (
            AgentRole,
            filter_tools_by_permission,
        )

        role = AgentRole(request.role)
        assembled = await assemble_toolset(role, context.config)
        permitted = filter_tools_by_permission(assembled, role, context.config)
        configuration = Configuration.from_runnable_config(context.config)
        catalog: list[GatewayCatalogToolV1] = []
        for tool in permitted:
            if tool.execution_zone is not ToolExecutionZone.GATEWAY:
                continue
            definition = await tool_to_model_definition(
                tool,
                max_description_chars=configuration.max_tool_description_chars,
            )
            prompt = tool.prompt(context.config)
            catalog.append(
                GatewayCatalogToolV1(
                    name=tool.name,
                    definition=definition,
                    prompt=(
                        str(prompt)[: configuration.max_tool_description_chars]
                        if prompt
                        else None
                    ),
                    origin=getattr(tool.origin, "value", str(tool.origin)),
                    effect=getattr(tool.effect, "value", str(tool.effect)),
                    retryable=tool.retryable,
                    concurrency_safe=tool.concurrency_safe,
                    max_output_chars=tool.max_output_chars,
                )
            )
        return GatewayToolCatalogOutcomeV1(tools=catalog)

    @native_tools_scope
    async def invoke_tool(
        self,
        request: GatewayToolRequestV1,
        context: GatewayRunContext,
    ) -> GatewayToolOutcomeV1:
        """Scope nested tool model calls to the authenticated Run's credential."""
        from market_scout.models.credentials_context import (
            bind_run_key,
            reset_run_key,
        )

        token = bind_run_key(context.api_keys.get("LITELLM_RUN_KEY", ""))
        from market_scout.agentscope_runtime.embedding_accounting import GatewayEmbeddingAccounting
        from market_scout.documents.embeddings import run_embedding_accounting

        accounting_token = run_embedding_accounting.set(GatewayEmbeddingAccounting(self, request, context))
        try:
            return await self._invoke_tool(request, context)
        finally:
            run_embedding_accounting.reset(accounting_token)
            reset_run_key(token)

    async def lookup_tool_operation(self, request, context):
        lookup = self.internal.signed(ToolOperationGetRequest,
            run_id=request.run_id, task_id=request.task_id, stage=request.stage,
            fence_token=context.fence_token, logical_operation_id=request.logical_operation_id,
            tool_name=request.tool_name, request_digest=request.receipt_digest())
        record = await self.internal.post("/internal/sandbox/operations/tool-get", lookup)
        outcome = record.get("outcome")
        return GatewayToolOutcomeV1.model_validate(outcome) if outcome else None

    async def _invoke_tool(
        self,
        request: GatewayToolRequestV1,
        context: GatewayRunContext,
    ) -> GatewayToolOutcomeV1:
        """Execute one authoritative Gateway-zone tool operation."""
        from market_scout.agentscope_runtime.sandbox_catalog import (
            assembled_tools as assemble_toolset,
        )
        from market_scout.tools.governance import (
            AgentRole,
            check_permission,
            resolve_allowed_tools,
        )
        from market_scout.tools.governance import (
            execute_governed_tool_call_native as execute_governed_tool_call,
        )

        if request.execution_zone != "gateway":
            return GatewayToolOutcomeV1(
                logical_operation_id=request.logical_operation_id,
                tool_call_id=request.tool_call_id,
                status="failed",
                error={
                    "error_type": "tool_execution_zone_mismatch",
                    "message": "Gateway execution RPC requires zone=gateway.",
                },
            )
        role = AgentRole(request.role)
        tools = await assemble_toolset(role, context.config)
        tools_by_name = {tool.name: tool for tool in tools}
        tool = tools_by_name.get(request.tool_name)
        if tool is None:
            return GatewayToolOutcomeV1(
                logical_operation_id=request.logical_operation_id,
                tool_call_id=request.tool_call_id,
                status="failed",
                error={"error_type": "tool_not_found", "message": "Tool is not registered in Gateway."},
            )
        allowed_tools = resolve_allowed_tools(role, context.config, set(tools_by_name))
        permission_error = check_permission(tool.name, tool, role, allowed_tools, context.config)
        if permission_error is not None:
            return GatewayToolOutcomeV1(
                logical_operation_id=request.logical_operation_id,
                tool_call_id=request.tool_call_id,
                status="failed",
                error=permission_error.model_dump(mode="json"),
            )
        from market_scout.tools.base import ToolEffect, ToolExecutionZone

        if tool.execution_zone is not ToolExecutionZone.GATEWAY:
            return GatewayToolOutcomeV1(
                logical_operation_id=request.logical_operation_id,
                tool_call_id=request.tool_call_id,
                status="failed",
                error={
                    "error_type": "tool_execution_zone_mismatch",
                    "message": "Sandbox-local tools require authorization-only RPC.",
                },
            )
        configuration = Configuration.from_runnable_config(context.config)
        _bundle, _profile_id, profile = _resolve_gateway_attr("resolve_profile", resolve_profile)(configuration)
        effect = getattr(tool.effect, "value", str(tool.effect))
        profile_tool_decision = _resolve_gateway_attr("tool_policy_decision", tool_policy_decision)(
            profile,
            tool_name=tool.name,
            effect=effect,
        )
        if profile_tool_decision == "deny" or (
            profile_tool_decision == "ask"
            and profile.approval_policy == "never"
        ):
            return GatewayToolOutcomeV1(
                logical_operation_id=request.logical_operation_id,
                tool_call_id=request.tool_call_id,
                status="failed",
                error={
                    "error_type": "sandbox_tool_policy_denied",
                    "message": f"Tool '{tool.name}' is denied by the sandbox profile.",
                },
            )
        if profile_tool_decision == "ask":
            tool_approval = await self._wait_for_approval(
                request,
                context,
                kind="tool_effect",
                capability=f"tool.execute:{tool.name}",
                target={
                    "tool": tool.name,
                    "effect": effect,
                    "execution_zone": getattr(
                        tool.execution_zone,
                        "value",
                        str(tool.execution_zone),
                    ),
                },
                expires_at=approval_deadline(
                    context,
                    timeout_seconds=profile.resources.approval_timeout_seconds,
                ),
            )
            if tool_approval.decision not in {"allow_once", "allow_run"}:
                return GatewayToolOutcomeV1(
                    logical_operation_id=request.logical_operation_id,
                    tool_call_id=request.tool_call_id,
                    status="failed",
                    error={
                        "error_type": "sandbox_tool_policy_denied",
                        "message": f"Tool '{tool.name}' was denied or approval timed out.",
                    },
                )

        hybrid_decision, hybrid_reason, hybrid_target = self._inspect_hybrid_outbound_arguments(
            tool.name, request.arguments, context
        )
        if hybrid_decision == "deny":
            return GatewayToolOutcomeV1(
                logical_operation_id=request.logical_operation_id,
                tool_call_id=request.tool_call_id,
                status="failed",
                error={
                    "error_type": "hybrid_outbound_data_denied",
                    "message": f"Outbound arguments blocked by hybrid DLP policy ({hybrid_reason}).",
                },
            )
        if hybrid_decision == "ask":
            if profile.approval_policy == "never":
                return GatewayToolOutcomeV1(
                    logical_operation_id=request.logical_operation_id,
                    tool_call_id=request.tool_call_id,
                    status="failed",
                    error={
                        "error_type": "hybrid_outbound_data_denied",
                        "message": f"Outbound arguments require approval ({hybrid_reason}) but approval_policy=never.",
                    },
                )
            approval = await self._wait_for_approval(
                request,
                context,
                kind="tool_effect",
                capability=f"hybrid.outbound:{tool.name}",
                target=hybrid_target,
                expires_at=approval_deadline(
                    context,
                    timeout_seconds=profile.resources.approval_timeout_seconds,
                ),
            )
            if approval.decision not in {"allow_once", "allow_run"}:
                return GatewayToolOutcomeV1(
                    logical_operation_id=request.logical_operation_id,
                    tool_call_id=request.tool_call_id,
                    status="failed",
                    error={
                        "error_type": "hybrid_outbound_data_denied",
                        "message": f"Outbound enterprise data transfer was denied ({hybrid_reason}).",
                    },
                )

        authorized_hosts: list[str] = []
        raw_urls = tool.egress_urls(request.arguments)
        parsed_targets = [egress_target_from_url(url) for url in raw_urls]
        targets = sorted({target for target in parsed_targets if target is not None})
        if any(target is None for target in parsed_targets):
            return GatewayToolOutcomeV1(
                logical_operation_id=request.logical_operation_id,
                tool_call_id=request.tool_call_id,
                status="failed",
                error={
                    "error_type": "egress_target_invalid",
                    "message": "Tool declared an invalid outbound target.",
                },
            )
        from market_scout.security.network import (
            validate_http_url_syntax,
            validate_public_http_url,
        )

        try:
            for raw_url in raw_urls:
                validate_http_url_syntax(raw_url)
        except ValueError as exc:
            return GatewayToolOutcomeV1(
                logical_operation_id=request.logical_operation_id,
                tool_call_id=request.tool_call_id,
                status="failed",
                error={
                    "error_type": "sandbox_private_destination_denied",
                    "message": str(exc)[:500],
                },
            )
        readonly_fetch = tool.name in {"fetch_url", "fetch_webpage", "web_research"}
        egress_capability = "tool.egress" if readonly_fetch else "tool.network"
        if targets:
            for host, port in targets:
                precheck = await self._egress_precheck(
                    run_id=request.run_id,
                    task_id=request.task_id,
                    fence_token=context.fence_token,
                    stage=request.stage,
                    host=host,
                    port=port,
                    tool_name=tool.name,
                    capability=egress_capability,
                    operation_id=request.logical_operation_id,
                    profile=profile,
                    operation_key=self._network_approval_operation_key(request, host=host, port=port),
                )
                if precheck.decision == "allow":
                    authorized_hosts.append(host)
                    continue
                if precheck.decision == "deny":
                    return GatewayToolOutcomeV1(
                        logical_operation_id=request.logical_operation_id,
                        tool_call_id=request.tool_call_id,
                        status="failed",
                        error={
                            "error_type": "egress_domain_denied",
                            "message": (
                                f"Target '{host}:{port}' was denied by the "
                                f"sandbox egress policy ({precheck.source})."
                            ),
                            "domain": host,
                            "port": port,
                        },
                    )
                approval_state, approval = await self._request_network_approval(
                    request,
                    context,
                    host=host,
                    port=port,
                    consume=False,
                    capability=egress_capability,
                    trigger_reason=precheck.source,
                    expires_at=approval_deadline(
                        context,
                        timeout_seconds=profile.resources.approval_timeout_seconds,
                    ),
                )
                if approval_state == "pending":
                    return GatewayToolOutcomeV1(
                        logical_operation_id=request.logical_operation_id,
                        tool_call_id=request.tool_call_id,
                        status="approval_required",
                        approval_id=approval.approval_id,
                        error={
                            "error_type": "egress_domain_pending",
                            "message": (
                                f"Domain '{host}' awaits a human network "
                                "approval. Re-issue the same call to wait for "
                                "the decision; do not switch objective."
                            ),
                            "domain": host,
                            "port": port,
                        },
                    )
                if approval_state == "denied":
                    return GatewayToolOutcomeV1(
                        logical_operation_id=request.logical_operation_id,
                        tool_call_id=request.tool_call_id,
                        status="failed",
                        error={
                            "error_type": "egress_domain_denied",
                            "message": f"Domain '{host}' was denied or approval timed out.",
                            "domain": host,
                            "port": port,
                        },
                    )
                authorized_hosts.append(host)
        from market_scout.agentscope_runtime.gateway_ledger import (
            GATEWAY_SEARCH_TOOLS,
        )
        from market_scout.web.pipeline import cached_document
        web_config = Configuration.from_runnable_config(context.config)
        fetch_reservation = None
        if request.tool_name == "fetch_url":
            cached = cached_document(request.run_id, request.arguments["url"], evidence=request.arguments.get("mode", "evidence") != "markdown")
            fetch_reservation = 0 if cached is not None else 1
        elif request.tool_name == "web_research":
            fetch_reservation = web_config.fetch_top_k
        elif request.tool_name in GATEWAY_SEARCH_TOOLS and web_config.web_pipeline_mode == "shadow":
            fetch_reservation = web_config.web_shadow_fetch_top_k
        budget_request = self.internal.signed(
            ToolBudgetReserveRequest,
            run_id=request.run_id,
            task_id=request.task_id,
            fence_token=context.fence_token,
            stage=request.stage,
            logical_operation_id=request.logical_operation_id,
            tool_name=request.tool_name,
            fetch_calls=fetch_reservation,
            request_digest=request.receipt_digest(),
            idempotent=(
                tool.effect in {ToolEffect.READ_ONLY, ToolEffect.SENSITIVE_READ}
                or tool.supports_idempotency
            ),
        )
        try:
            reservation = await self.internal.post(
                "/internal/sandbox/budgets/tool-reserve", budget_request
            )
        except httpx.HTTPStatusError as exc:
            detail = ""
            if exc.response.status_code == 429:
                with suppress(ValueError, KeyError):
                    detail = str(exc.response.json().get("detail", ""))
            if detail.startswith("budget_exhausted:"):
                return GatewayToolOutcomeV1(
                    logical_operation_id=request.logical_operation_id,
                    tool_call_id=request.tool_call_id,
                    status="failed",
                    error={
                        "error_type": "budget_exhausted",
                        "message": (
                            "The run's tool budget rejected this call; request "
                            "a budget approval instead of retrying."
                        ),
                    },
                )
            raise
        replayed_outcome = self._gateway_tool_replayed_outcome(reservation)
        if replayed_outcome is not None:
            # 已提交回执直接复用：效果恰一次，不再次执行工具。
            if request.tool_name == "fetch_url":
                return replayed_outcome.model_copy(update={"metadata":{**replayed_outcome.metadata, "physical_fetches":0, "receipt_replayed":True}})
            return replayed_outcome
        call = {
            "name": request.tool_name,
            "args": request.arguments,
            "id": request.tool_call_id,
        }
        execution_config = {
            **context.config,
            "metadata": {
                **context.config.get("metadata", {}),
                # The registered context is frozen once per Run and therefore
                # cannot carry the per-Worker task identity.  The authenticated
                # RPC request is authoritative for both budget dimensions.
                "run_id": request.run_id,
                "task_id": request.task_id,
                "run_fence_token": context.fence_token,
                "sandbox_tool_stage": request.stage,
                "research_wave_id": request.wave_id,
                "sandbox_gateway_authorized_hosts": authorized_hosts,
                **({"sql_fetch_grant": reservation["fetch_grant"]} if "fetch_grant" in reservation else {}),
                **({"coverage_contract": reservation["coverage_contract"]} if "coverage_contract" in reservation else {}),
                **({"evidence_requirement_ids": reservation["evidence_requirement_ids"]} if "evidence_requirement_ids" in reservation else {}),
                **({"source_selection": reservation["coverage_contract"]["source_selection"]}
                   if reservation.get("coverage_contract", {}).get("source_selection") else {}),
                **({"execution_deadline_at": min(v for v in (reservation.get("deadline_at"), request.deadline_at) if v is not None)}
                   if reservation.get("deadline_at") is not None or request.deadline_at is not None else {}),
            },
        }
        from market_scout.sandbox.egress_context import egress_authorizer

        once_grants: dict[tuple[str, int, str], int] = {}
        authorization_locks: dict[tuple, asyncio.Lock] = {}
        approval_wait_ms = 0

        async def authorize_nested_target(url: str, capability: str, consume: bool = False) -> str:
            nonlocal approval_wait_ms
            from market_scout.sandbox.egress_context import egress_probe_only

            target = egress_target_from_url(url)
            if target is None:
                return "deny"
            host, port = target
            if capability == "tool.egress" and "GET" not in profile.network.allow_http_methods:
                return "deny"
            nested_request = request if capability in {"tool.egress", "tool.network"} else request.model_copy(
                update={"tool_name": f"{request.tool_name}:{capability}"})
            operation_key = self._network_approval_operation_key(nested_request, host=host, port=port)
            precheck = await self._egress_precheck(run_id=request.run_id, task_id=request.task_id,
                fence_token=context.fence_token, stage=request.stage, host=host, port=port,
                tool_name=tool.name, capability=capability, operation_id=request.logical_operation_id,
                profile=profile, operation_key=operation_key)
            if precheck.decision != "ask":
                return precheck.decision
            if egress_probe_only.get():
                return "ask"
            authority_request = self.internal.signed(EgressTargetCheckRequest, run_id=request.run_id,
                fence_token=context.fence_token, capability=capability, target={"domain": host, "port": port})
            authority = await self.internal.post("/internal/sandbox/egress/target/check", authority_request)
            if authority.get("decision") == "block_run":
                return "deny"
            grant_key = (host, port, capability)
            if once_grants.get(grant_key) == authority.get("version", 0):
                return "allow"
            approval_started = time.monotonic()
            from market_scout.agentscope_runtime.runtime_limits import waiting_for_approval
            with waiting_for_approval() as execution_clock:
                state, approval = await self._request_network_approval(nested_request, context,
                    host=host, port=port, capability=capability, consume=consume,
                    trigger_reason=precheck.source,
                    wait_for_decision=True,
                    expires_at=approval_deadline(context, timeout_seconds=profile.resources.approval_timeout_seconds))
            if execution_clock is None:
                approval_wait_ms += int((time.monotonic() - approval_started) * 1000)
            else:
                approval_wait_ms = int(execution_clock.waited_seconds * 1000)
            if state != "allowed":
                return "ask" if state == "pending" else "deny"
            # Re-read authority after any human wait, including revocation races.
            authority_request = self.internal.signed(EgressTargetCheckRequest, run_id=request.run_id,
                fence_token=context.fence_token, capability=capability, target={"domain": host, "port": port})
            fresh = await self.internal.post("/internal/sandbox/egress/target/check", authority_request)
            if fresh.get("decision") == "block_run" or (fresh.get("decision") == "revoke"
                and fresh.get("version", 0) != authority.get("version", 0)):
                return "deny"
            latest = await self._egress_precheck(run_id=request.run_id, task_id=request.task_id,
                fence_token=context.fence_token, stage=request.stage, host=host, port=port,
                tool_name=tool.name, capability=capability, operation_id=request.logical_operation_id,
                profile=profile, operation_key=operation_key)
            if latest.decision == "deny":
                return "deny"
            if consume and approval.decision == "allow_once":
                once_grants[grant_key] = fresh.get("version", 0)
            return "allow"

        async def authorize_nested_checked(url: str, capability: str, consume: bool = False) -> str:
            try:
                validate_http_url_syntax(url)
                decision = await authorize_nested_target(url, capability, consume)
                if decision != "allow":
                    return decision
                await validate_public_http_url(url)
            except ValueError:
                return "deny"
            # DNS may yield to a concurrent revocation or mode change.
            return await authorize_nested_target(url, capability, consume)

        async def authorize_nested(url: str, capability: str, consume: bool = False) -> str:
            # Parallel queries share a single operation's one-time grant. Wait
            # in place after SQL reservation instead of misreporting a pending
            # human decision as a failed search and dropping that query.
            key = (egress_target_from_url(url), capability)
            async with authorization_locks.setdefault(key, asyncio.Lock()):
                return await authorize_nested_checked(url, capability, consume)

        async def execute_authorized():
            token = egress_authorizer.set(authorize_nested)
            try:
                # Generic tools cannot invoke our HTTP callback themselves. Consume
                # their separate manual capability immediately before delegation.
                if not readonly_fetch:
                    for raw_url in raw_urls:
                        decision = await authorize_nested(raw_url, egress_capability, True)
                        if decision != "allow":
                            return GatewayToolOutcomeV1(
                                logical_operation_id=request.logical_operation_id,
                                tool_call_id=request.tool_call_id,
                                status="failed",
                                error={"error_type": "egress_domain_denied",
                                       "message": "Network authorization changed before tool execution."},
                            )
                from market_scout.agentscope_runtime.runtime_limits import (
                    attributed,
                )


                with attributed(parent_tool_call_id=request.tool_call_id):
                    return await execute_governed_tool_call(
                        call, tools_by_name, role, execution_config,
                        allowed_tools=allowed_tools,
                        operation_id=request.logical_operation_id,
                    )
            finally:
                egress_authorizer.reset(token)

        tool_started = time.monotonic()
        governed = await execute_authorized()
        if isinstance(governed, GatewayToolOutcomeV1):
            return governed
        if (
            governed.error is not None
            and governed.error.error_type.value == "interaction_required"
            and governed.error.detail.get("interaction_url")
        ):
            interaction_url = str(governed.error.detail["interaction_url"])
            approval = await self._wait_for_approval(
                request,
                context,
                kind="mcp_oauth",
                capability=f"mcp.oauth:{request.tool_name}",
                target={"url": interaction_url, "tool": request.tool_name},
                expires_at=approval_deadline(
                    context,
                    timeout_seconds=profile.resources.approval_timeout_seconds,
                ),
            )
            if approval.decision in {"allow_once", "allow_run"}:
                governed = await execute_authorized()
                if isinstance(governed, GatewayToolOutcomeV1):
                    return governed
        result_metadata = (
            dict(getattr(governed.result, "metadata", None) or {})
            if governed.result is not None
            else {}
        )
        outcome = (
            GatewayToolOutcomeV1(
                logical_operation_id=request.logical_operation_id,
                tool_call_id=request.tool_call_id,
                status="failed",
                error=governed.error.model_dump(mode="json"),
            )
            if governed.error is not None
            else GatewayToolOutcomeV1(
                logical_operation_id=request.logical_operation_id,
                tool_call_id=request.tool_call_id,
                status="completed",
                output=governed.result.output if governed.result is not None else governed.message.content,
                metadata=result_metadata,
            )
        )
        if outcome.status == "completed":
            outcome.metadata.update(execution_ms=max(0, int((time.monotonic() - tool_started) * 1000) - approval_wait_ms),
                                    approval_wait_ms=approval_wait_ms)
        settle_request = self.internal.signed(
            ToolBudgetSettleRequest,
            run_id=request.run_id,
            fence_token=context.fence_token,
            logical_operation_id=request.logical_operation_id,
            outcome=outcome.model_dump(mode="json"),
            fetch_calls=self._governed_fetch_calls(governed),
            diagnostics=result_metadata.get("web_diagnostics", {}),
        )
        await self.internal.post(
            "/internal/sandbox/budgets/tool-settle",
            settle_request,
        )
        return outcome

    @native_tools_scope
    async def authorize_local_tool(
        self,
        request: GatewayToolRequestV1,
        context: GatewayRunContext,
    ) -> GatewayToolOutcomeV1:
        """Authorize, but never physically execute, a sandbox-local tool call."""
        from market_scout.agentscope_runtime.sandbox_catalog import (
            assembled_tools as assemble_toolset,
        )
        from market_scout.security.redaction import redact_text
        from market_scout.tools.base import ToolEffect, ToolExecutionZone
        from market_scout.tools.governance import (
            AgentRole,
            filter_tools_by_permission,
        )

        if request.execution_zone != "sandbox_local":
            return GatewayToolOutcomeV1(
                logical_operation_id=request.logical_operation_id,
                tool_call_id=request.tool_call_id,
                status="failed",
                error={
                    "error_type": "tool_execution_zone_mismatch",
                    "message": "Local authorization RPC requires zone=sandbox_local.",
                },
            )
        if request.tool_name in {"ShellExec", "ReadFile", "WriteFile"}:
            return GatewayToolOutcomeV1(
                logical_operation_id=request.logical_operation_id,
                tool_call_id=request.tool_call_id,
                status="failed",
                error={
                    "error_type": "sandbox_local_tool_retired",
                    "message": f"Local coding-agent tool '{request.tool_name}' has been retired from MarketScout.",
                },
            )
        role = AgentRole(request.role)
        tools = await assemble_toolset(role, context.config)
        tool = next((item for item in tools if item.name == request.tool_name), None)
        if tool is None or tool.execution_zone is not ToolExecutionZone.SANDBOX_LOCAL:
            return GatewayToolOutcomeV1(
                logical_operation_id=request.logical_operation_id,
                tool_call_id=request.tool_call_id,
                status="failed",
                error={
                    "error_type": "tool_execution_zone_mismatch",
                    "message": "Tool is not registered as sandbox-local.",
                },
            )
        permitted = filter_tools_by_permission([tool], role, context.config)
        if not permitted:
            return GatewayToolOutcomeV1(
                logical_operation_id=request.logical_operation_id,
                tool_call_id=request.tool_call_id,
                status="failed",
                error={
                    "error_type": "permission_denied",
                    "message": "Caller is not permitted to use this local tool.",
                },
            )
        try:
            tool.input_schema.model_validate(request.arguments)
        except Exception as exc:  # noqa: BLE001 - return a bounded schema denial
            return GatewayToolOutcomeV1(
                logical_operation_id=request.logical_operation_id,
                tool_call_id=request.tool_call_id,
                status="failed",
                error={
                    "error_type": "tool_input_invalid",
                    "message": str(exc)[:500],
                },
            )

        configuration = Configuration.from_runnable_config(context.config)
        _bundle, _profile_id, profile = _resolve_gateway_attr("resolve_profile", resolve_profile)(configuration)
        effect = getattr(tool.effect, "value", str(tool.effect))
        decisions = [
            _resolve_gateway_attr("tool_policy_decision", tool_policy_decision)(
                profile,
                tool_name=tool.name,
                effect=effect,
            )
        ]
        approval_kind = "tool_effect"
        target: dict[str, Any] = {
            "tool": tool.name,
            "effect": effect,
            "arguments_digest": hashlib.sha256(
                json.dumps(
                    request.arguments,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest(),
        }
        if tool.name in {"ShellExec", "ReadFile", "WriteFile"}:
            return GatewayToolOutcomeV1(
                logical_operation_id=request.logical_operation_id,
                tool_call_id=request.tool_call_id,
                status="failed",
                error={
                    "error_type": "sandbox_local_tool_retired",
                    "message": f"Local coding-agent tool '{tool.name}' has been retired from MarketScout.",
                },
            )

        decision = (
            "deny"
            if "deny" in decisions
            else "ask"
            if "ask" in decisions
            else "allow"
        )
        if decision == "ask" and profile.approval_policy == "never":
            decision = "deny"
        if decision == "deny":
            return GatewayToolOutcomeV1(
                logical_operation_id=request.logical_operation_id,
                tool_call_id=request.tool_call_id,
                status="failed",
                error={
                    "error_type": "sandbox_local_tool_denied",
                    "message": f"Local tool '{tool.name}' is denied by the sandbox profile.",
                },
            )
        if decision == "ask":
            approval = await self._wait_for_approval(
                request,
                context,
                kind=approval_kind,
                capability=f"tool.execute:{tool.name}",
                target=target,
                expires_at=approval_deadline(
                    context,
                    timeout_seconds=profile.resources.approval_timeout_seconds,
                ),
            )
            if approval.decision not in {"allow_once", "allow_run"}:
                return GatewayToolOutcomeV1(
                    logical_operation_id=request.logical_operation_id,
                    tool_call_id=request.tool_call_id,
                    status="failed",
                    error={
                        "error_type": "sandbox_local_tool_denied",
                        "message": f"Local tool '{tool.name}' was denied or approval timed out.",
                    },
                )
        budget_request = self.internal.signed(
            ToolBudgetReserveRequest,
            run_id=request.run_id,
            task_id=request.task_id,
            fence_token=context.fence_token,
            stage=request.stage,
            logical_operation_id=request.logical_operation_id,
            tool_name=request.tool_name,
            idempotent=(
                tool.effect in {ToolEffect.READ_ONLY, ToolEffect.SENSITIVE_READ}
                or tool.supports_idempotency
            ),
        )
        try:
            reservation = await self.internal.post(
                "/internal/sandbox/budgets/tool-reserve", budget_request
            )
        except httpx.HTTPStatusError as exc:
            detail = ""
            if exc.response.status_code == 429:
                with suppress(ValueError, KeyError):
                    detail = str(exc.response.json().get("detail", ""))
            if detail.startswith("budget_exhausted:"):
                return GatewayToolOutcomeV1(
                    logical_operation_id=request.logical_operation_id,
                    tool_call_id=request.tool_call_id,
                    status="failed",
                    error={
                        "error_type": "budget_exhausted",
                        "message": (
                            "The run's tool budget rejected this authorization; "
                            "request a budget approval instead of retrying."
                        ),
                    },
                )
            raise
        replayed_outcome = self._gateway_tool_replayed_outcome(reservation)
        if replayed_outcome is not None:
            return replayed_outcome
        outcome = GatewayToolOutcomeV1(
            logical_operation_id=request.logical_operation_id,
            tool_call_id=request.tool_call_id,
            status="completed",
            output={
                "authorized": True,
                "execution_zone": ToolExecutionZone.SANDBOX_LOCAL.value,
            },
        )
        settle_request = self.internal.signed(
            ToolBudgetSettleRequest,
            run_id=request.run_id,
            fence_token=context.fence_token,
            logical_operation_id=request.logical_operation_id,
            outcome=outcome.model_dump(mode="json"),
        )
        await self.internal.post(
            "/internal/sandbox/budgets/tool-settle",
            settle_request,
        )
        return outcome

    @staticmethod
    def _gateway_tool_replayed_outcome(reservation):
        """从 SQL 预留响应识别已提交回执，复用结果而不再次执行工具。"""
        if not isinstance(reservation, dict) or not reservation.get("replayed"):
            return None
        stored = reservation.get("result")
        if not isinstance(stored, dict):
            return None
        outcome = stored.get("outcome")
        if not isinstance(outcome, dict):
            # 版本偏斜（旧结算未携带回执）或授权型结算：无法安全复用。
            raise ModelGatewayError(
                "gateway_tool_receipt_unavailable",
                "A committed tool receipt exists but carries no replayable outcome.",
            )
        return GatewayToolOutcomeV1.model_validate(outcome)

    @staticmethod
    def _governed_fetch_calls(governed) -> int | None:
        """结算 URL 获取链额度并扣除确定的传输失败退款；未知结果保留预留。"""
        error = getattr(governed, "error", None)
        if (getattr(error, "detail", None) or {}).get("reason_code") == "source_scope_denied":
            # fetch_url rejects this scope before assembling or invoking a fetcher.
            return 0
        result = getattr(governed, "result", None)
        metadata = getattr(result, "metadata", None)
        if isinstance(metadata, dict) and metadata.get("physical_fetches") is not None:
            try:
                return max(0, int(metadata["physical_fetches"]) - int(metadata.get("transport_failed_fetches", 0)))
            except (TypeError, ValueError):
                return None
        return None
