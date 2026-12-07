"""Sandbox Gateway egress precheck, approvals, classifier, and hybrid outbound inspection."""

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
    _EGRESS_MODE_CACHE_TTL_SECONDS,
    EgressPrecheck,
    GatewayRunContext,
    RemoteEgressLedger,
    _wire_message_payload,
    _wire_message_text,
    _wire_structured_args,
    approval_deadline,
)

logger = logging.getLogger(__name__)


class GatewayEgressMixin:
    """Egress approval waiting, reuse matching, classification, and hybrid DLP checks."""

    async def _wait_for_approval(
        self,
        request: GatewayToolRequestV1,
        context: GatewayRunContext,
        *,
        kind: str,
        capability: str,
        target: dict[str, Any],
        expires_at: float,
    ) -> SecurityApproval:
        """Reuse or durably wait for one run-scoped security decision."""
        fingerprint = SecurityApprovalStore.fingerprint(kind, capability, target)
        current_request = self.internal.signed(
            ApprovalWaitRequest,
            run_id=request.run_id,
            fence_token=context.fence_token,
            after_version=0,
            timeout_seconds=0.1,
        )
        current = await self.internal.post(
            "/internal/sandbox/approvals/wait", current_request
        )
        approval = self._match_reusable_approval(
            current.get("approvals", []),
            fence_token=context.fence_token,
            fingerprint=fingerprint,
            operation_id=request.logical_operation_id,
        )
        if approval is None:
            create = self.internal.signed(
                ApprovalCreateRequest,
                run_id=request.run_id,
                task_id=request.task_id,
                fence_token=context.fence_token,
                kind=kind,
                capability=capability,
                target=target,
                operation_id=request.logical_operation_id,
                expires_at=expires_at,
                stage=request.stage,
            )
            approval = SecurityApproval.model_validate(
                await self.internal.post(
                    "/internal/sandbox/approvals/request", create
                )
            )
            version = int(current.get("version", 0))
            while approval.status == "pending":
                remaining = expires_at - time.time()
                if remaining <= 0:
                    break
                wait = self.internal.signed(
                    ApprovalWaitRequest,
                    run_id=request.run_id,
                    fence_token=context.fence_token,
                    after_version=version,
                    timeout_seconds=min(25.0, remaining),
                )
                update = await self.internal.post(
                    "/internal/sandbox/approvals/wait", wait
                )
                version = int(update.get("version", version))
                match = next(
                    (
                        item
                        for item in update.get("approvals", [])
                        if item.get("approval_id") == approval.approval_id
                    ),
                    None,
                )
                if match is not None:
                    approval = SecurityApproval.model_validate(match)
        if approval.decision in {"allow_once", "allow_run"}:
            await self._post_approval_consumption(request, context, approval)
        if kind == "network" and approval.decision is not None:
            await self._record_network_human_decision(
                request.run_id,
                context,
                host=str(target.get("domain") or ""),
                port=int(target.get("port") or 0),
                allowed=approval.decision in {"allow_once", "allow_run"},
            )
        return approval

    async def _post_approval_consumption(
        self,
        request: GatewayToolRequestV1,
        context: GatewayRunContext,
        approval: SecurityApproval,
    ) -> None:
        """Send the canonical approval-consumption request."""
        consume = self.internal.signed(
            ApprovalConsumeRequest,
            run_id=request.run_id,
            fence_token=context.fence_token,
            approval_id=approval.approval_id,
            operation_id=(
                approval.operation_id
                if approval.decision == "allow_once"
                else request.logical_operation_id
            ),
        )
        await self.internal.post(
            "/internal/sandbox/approvals/consume",
            consume,
        )

    async def _consume_network_approval(
        self,
        request: GatewayToolRequestV1,
        context: GatewayRunContext,
        approval: SecurityApproval,
    ) -> None:
        """Consume an allowed decision and ledger the human network choice."""
        if approval.decision in {"allow_once", "allow_run"} and approval.status != "consumed":
            await self._post_approval_consumption(request, context, approval)
        await self._record_network_human_decision(
            request.run_id,
            context,
            host=str(approval.target.get("domain") or ""),
            port=int(approval.target.get("port") or 0),
            allowed=approval.decision in {"allow_once", "allow_run"},
        )

    async def _request_network_approval(
        self,
        request: GatewayToolRequestV1,
        context: GatewayRunContext,
        *,
        host: str,
        port: int,
        expires_at: float,
        capability: str = "tool.egress",
        consume: bool = True,
        trigger_reason: str = "",
        wait_for_decision: bool = False,
    ) -> tuple[str, SecurityApproval]:
        """Resolve one tool.egress approval without blocking a first request.

        Returns ``(state, approval)`` with state ``allowed`` / ``denied`` /
        ``pending``. The first caller for a fingerprint creates the approval
        and returns ``pending`` immediately so the worker surface can surface
        ``approval_required`` and refund the researcher turn. A caller that
        re-encounters the same still-pending approval blocks for at most
        ``sandbox_egress_pending_wait_seconds`` (bounded by the approval
        deadline) so the retry attaches to the human decision in place.
        """
        configuration = Configuration.from_runnable_config(context.config)
        target = {"domain": host, "port": port}
        operation_key = self._network_approval_operation_key(
            request,
            host=host,
            port=port,
        )
        target_request = self.internal.signed(EgressTargetCheckRequest, run_id=request.run_id,
            fence_token=context.fence_token, capability=capability, target=target)
        target_state = await self.internal.post("/internal/sandbox/egress/target/check", target_request)
        if target_state.get("version", 0):
            operation_key = f"{operation_key}-v{target_state['version']}"
        fingerprint = SecurityApprovalStore.fingerprint("network", capability, target)
        current_request = self.internal.signed(
            ApprovalWaitRequest,
            run_id=request.run_id,
            fence_token=context.fence_token,
            after_version=0,
            timeout_seconds=0.1,
        )
        current = await self.internal.post(
            "/internal/sandbox/approvals/wait", current_request
        )
        approvals = current.get("approvals", [])
        if target_state.get("decision") in {"revoke", "block_run"}:
            approvals = [item for item in approvals if item.get("decision") != "allow_run"]
        version = int(current.get("version", 0))
        reusable = self._match_reusable_network_approval(
            approvals,
            fence_token=context.fence_token,
            fingerprint=fingerprint,
            operation_key=operation_key,
        )
        if reusable is not None:
            if consume:
                await self._consume_network_approval(request, context, reusable)
            return "allowed", reusable
        denied = next(
            (
                SecurityApproval.model_validate(item)
                for item in approvals
                if item.get("target_fingerprint") == fingerprint
                and item.get("fence_token") == context.fence_token
                and item.get("decision") == "deny"
                and item.get("status") in {"resolved", "expired"}
                and self._network_approval_operation_matches(
                    item.get("operation_id"),
                    operation_key,
                )
            ),
            None,
        )
        if denied is not None:
            await self._consume_network_approval(request, context, denied)
            return "denied", denied
        attached = next(
            (
                SecurityApproval.model_validate(item)
                for item in approvals
                if item.get("target_fingerprint") == fingerprint
                and item.get("fence_token") == context.fence_token
                and item.get("status") == "pending"
                and self._network_approval_operation_matches(
                    item.get("operation_id"),
                    operation_key,
                )
            ),
            None,
        )
        if attached is None:
            create = self.internal.signed(
                ApprovalCreateRequest,
                run_id=request.run_id,
                task_id=request.task_id,
                fence_token=context.fence_token,
                kind="network",
                capability=capability,
                target=target,
                operation_id=self._network_approval_operation_id(
                    request,
                    operation_key=operation_key,
                ),
                expires_at=expires_at,
                stage=request.stage,
                reason=trigger_reason,
            )
            created = SecurityApproval.model_validate(
                await self.internal.post("/internal/sandbox/approvals/request", create)
            )
            if created.status == "pending":
                if not wait_for_decision:
                    return "pending", created
                attached = created
            elif created.decision in {"allow_once", "allow_run"}:
                if consume:
                    await self._consume_network_approval(request, context, created)
                return "allowed", created
            else:
                return "denied", created
        approval = attached
        attach_deadline = expires_at if wait_for_decision else min(
            expires_at,
            time.time()
            + max(0.0, configuration.sandbox_egress_pending_wait_seconds),
        )
        while approval.status == "pending":
            remaining = attach_deadline - time.time()
            if remaining <= 0:
                break
            wait = self.internal.signed(
                ApprovalWaitRequest,
                run_id=request.run_id,
                fence_token=context.fence_token,
                after_version=version,
                timeout_seconds=min(25.0, remaining),
            )
            update = await self.internal.post("/internal/sandbox/approvals/wait", wait)
            version = int(update.get("version", version))
            match = next(
                (
                    item
                    for item in update.get("approvals", [])
                    if item.get("approval_id") == approval.approval_id
                ),
                None,
            )
            if match is not None:
                approval = SecurityApproval.model_validate(match)
        if approval.status == "pending":
            return "pending", approval
        if approval.decision in {"allow_once", "allow_run"}:
            if consume:
                await self._consume_network_approval(request, context, approval)
            return "allowed", approval
        return "denied", approval

    @staticmethod
    def _network_approval_operation_key(
        request: GatewayToolRequestV1,
        *,
        host: str,
        port: int,
    ) -> str:
        """Hash the semantic operation shared by exact tool-call retries."""
        encoded = json.dumps(
            {
                "task_id": request.task_id,
                "role": request.role,
                "stage": request.stage,
                "tool_name": request.tool_name,
                "arguments": request.arguments,
                "host": host.casefold(),
                "port": port,
            },
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode()
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _network_approval_operation_id(
        request: GatewayToolRequestV1,
        *,
        operation_key: str,
    ) -> str:
        """Keep retry lineage stable while each physical execution stays unique."""
        attempt = hashlib.sha256(request.logical_operation_id.encode()).hexdigest()
        return f"network:{operation_key}:{attempt}"

    @staticmethod
    def _network_approval_operation_matches(
        operation_id: Any,
        operation_key: str,
    ) -> bool:
        """Return whether an approval belongs to the exact retry lineage."""
        return str(operation_id or "").startswith(f"network:{operation_key}:")

    @classmethod
    def _match_reusable_network_approval(
        cls,
        raw_approvals: list[Any],
        *,
        fence_token: int,
        fingerprint: str,
        operation_key: str,
    ) -> SecurityApproval | None:
        """Match run-wide allows or one exact network-operation retry."""
        return next(
            (
                SecurityApproval.model_validate(item)
                for item in raw_approvals
                if item.get("target_fingerprint") == fingerprint
                and item.get("fence_token") == fence_token
                and (
                    item.get("decision") == "allow_run"
                    or (
                        item.get("decision") == "allow_once"
                        and item.get("status") == "resolved"
                        and cls._network_approval_operation_matches(
                            item.get("operation_id"),
                            operation_key,
                        )
                    )
                )
            ),
            None,
        )

    @staticmethod
    def _match_reusable_approval(
        raw_approvals: list[Any],
        *,
        fence_token: int,
        fingerprint: str,
        operation_id: str,
    ) -> SecurityApproval | None:
        """Find one reusable human decision for a capability fingerprint."""
        return next(
            (
                SecurityApproval.model_validate(item)
                for item in raw_approvals
                if item.get("target_fingerprint") == fingerprint
                and item.get("fence_token") == fence_token
                and (
                    item.get("decision") == "allow_run"
                    or (
                        item.get("decision") == "allow_once"
                        and item.get("status") == "resolved"
                        and item.get("operation_id") == operation_id
                    )
                )
            ),
            None,
        )

    async def _reusable_approval(
        self,
        *,
        run_id: str,
        fence_token: int,
        fingerprint: str,
        operation_id: str,
    ) -> SecurityApproval | None:
        """Query the durable approval index for one reusable decision."""
        current_request = self.internal.signed(
            ApprovalWaitRequest,
            run_id=run_id,
            fence_token=fence_token,
            after_version=0,
            timeout_seconds=0.1,
        )
        current = await self.internal.post(
            "/internal/sandbox/approvals/wait", current_request
        )
        return self._match_reusable_approval(
            current.get("approvals", []),
            fence_token=fence_token,
            fingerprint=fingerprint,
            operation_id=operation_id,
        )

    async def _runtime_egress_override(
        self,
        run_id: str,
        fence_token: int,
    ) -> str | None:
        """Read authoritative mode on every authorization, without positive caching."""
        request = self.internal.signed(EgressModeGetRequest, run_id=run_id,
                                       fence_token=fence_token)
        data = await self.internal.post("/internal/sandbox/egress/mode/get", request)
        override = data.get("override")
        return str(override["mode"]) if isinstance(override, dict) else None

    async def _egress_classifier(
        self,
        run_id: str,
        context: GatewayRunContext,
    ) -> EgressClassifier:
        """Lazily create and warm the run's egress classifier."""
        classifier = self.egress_classifiers.get(run_id)
        if classifier is not None:
            return classifier
        lock = self._egress_classifier_locks.setdefault(run_id, asyncio.Lock())
        async with lock:
            classifier = self.egress_classifiers.get(run_id)
            if classifier is not None:
                return classifier
            configuration = Configuration.from_runnable_config(context.config)
            classifier = EgressClassifier(
                EgressClassifierLimits.from_configuration(configuration),
                ledger=RemoteEgressLedger(
                    internal=self.internal,
                    run_id=run_id,
                    fence_token=context.fence_token,
                ),
            )
            await classifier.warm()
            self.egress_classifiers[run_id] = classifier
            return classifier

    async def _record_network_human_decision(
        self,
        run_id: str,
        context: GatewayRunContext,
        *,
        host: str,
        port: int,
        allowed: bool,
        tool: str = "",
    ) -> None:
        """Keep legacy callers from promoting operation approvals to model grants."""
        # The approval index owns human decisions. Never promote an operation
        # decision into the model cache, including allow_once and expired deny.
        return None

    def _egress_model_invoker(
        self,
        context: GatewayRunContext,
        *,
        run_id: str,
        task_id: str,
        stage: str,
    ) -> Any:
        """Build a classifier invoker on the Gateway's governed model path."""

        async def invoke(call: EgressModelCall) -> EgressModelReply:
            configuration = Configuration.from_runnable_config(context.config)
            model, _ = self._role_settings(configuration, "egress_classifier")
            request = GatewayModelRequestV2(
                run_id=run_id,
                task_id=task_id,
                role="egress_classifier",
                stage=stage,
                logical_operation_id=call.logical_operation_id,
                trace_metadata={"purpose": "egress_classification", "logical_call_id": call.logical_operation_id}
                if (context.frozen_config or context.config).get("metadata", {}).get("run_config_schema_version", 17) >= 17 else {},
                model=model,
                messages=call.messages,
                structured_schema=call.structured_schema,
                max_output_tokens=call.max_output_tokens,
                temperature=call.temperature,
            )
            outcome = await self.invoke_model_operation_v2(request, context)
            if outcome.status != "completed":
                return EgressModelReply(
                    status="failed", served_model=outcome.served_model
                )
            # Older V2 journal entries only contain the forced tool call.
            structured = outcome.structured
            if structured is None:
                structured = _wire_structured_args(outcome.message)
            if structured is not None:
                return EgressModelReply(
                    status="completed",
                    structured=structured,
                    served_model=outcome.served_model,
                )
            return EgressModelReply(
                status="completed",
                content=_wire_message_text(outcome.message),
                served_model=outcome.served_model,
            )

        return invoke

    _HYBRID_INTERNAL_TOOLS = frozenset(
        {"search_documents", "knowledge_facts", "knowledge_wiki"}
    )

    _HYBRID_SECRET_RE = re.compile(
        r"(?:-----BEGIN [A-Z ]*PRIVATE KEY-----|"
        r"\b(?:sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})\b|"
        r"\b(?:postgres(?:ql)?|mysql|redis)://[^\s/:@]+:[^\s/@]+@|"
        r"\bBearer\s+[A-Za-z0-9._~+/=-]{24,}|"
        r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b)"
    )

    _HYBRID_DOC_ROUTE_RE = re.compile(r"(?i)/documents/[A-Za-z0-9_-]{3,}")

    _HYBRID_CONFIDENTIAL_RE = re.compile(
        r"(?i)(?:\b(?:CONFIDENTIAL|INTERNAL\s+ONLY|DO\s+NOT\s+DISTRIBUTE)\b|"
        r"内部机密|公司机密|绝密|仅供内部)"
    )

    @classmethod
    def _inspect_hybrid_outbound_arguments(
        cls,
        tool_name: str,
        arguments: dict[str, Any],
        context: GatewayRunContext,
    ) -> tuple[str, str, dict[str, Any]]:
        """Guard outbound web/MCP arguments when enterprise documents are active."""
        if tool_name in cls._HYBRID_INTERNAL_TOOLS:
            return "allow", "internal_kb_tool", {}
        from market_scout.documents.contracts import selection_from_config

        selection = selection_from_config(context.config)
        metadata = context.config.get("metadata") or {}
        knowledge_scope = metadata.get("knowledge_scope")
        if not selection.documents_enabled and not knowledge_scope:
            return "allow", "not_hybrid", {}

        frozen_ids: set[str] = set()
        for val in (
            *selection.document_ids,
            *selection.knowledge_base_ids,
            *selection.collection_ids,
        ):
            if isinstance(val, str) and len(val) >= 6:
                frozen_ids.add(val)
        for source in selection.sources:
            for attr in ("id", "document_id", "knowledge_base_id", "collection_id"):
                val = getattr(source, attr, None)
                if isinstance(val, str) and len(val) >= 6:
                    frozen_ids.add(val)
        if isinstance(knowledge_scope, dict):
            for key in ("document_ids", "knowledge_base_ids", "collection_ids"):
                for val in knowledge_scope.get(key) or ():
                    if isinstance(val, str) and len(val) >= 6:
                        frozen_ids.add(val)

        strings: list[tuple[str, str]] = []
        stack: list[tuple[str, Any, int]] = [("", arguments, 0)]
        nodes = 0
        while stack and nodes < 256:
            path, value, depth = stack.pop()
            nodes += 1
            if isinstance(value, str):
                strings.append((path, value))
            elif depth < 8:
                if isinstance(value, dict):
                    for k, v in value.items():
                        stack.append((f"{path}.{k}" if path else str(k), v, depth + 1))
                elif isinstance(value, (list, tuple)):
                    for idx, item in enumerate(value):
                        stack.append((f"{path}[{idx}]", item, depth + 1))

        ask_reason: str | None = None
        ask_field = ""
        for field_path, text in strings:
            if cls._HYBRID_SECRET_RE.search(text):
                return (
                    "deny",
                    "hybrid_outbound_secret_blocked",
                    {"tool": tool_name, "field": field_path[:128], "reason": "secret_pattern"},
                )
            if ask_reason is None:
                if cls._HYBRID_DOC_ROUTE_RE.search(text) or any(
                    fid in text for fid in frozen_ids
                ):
                    ask_reason, ask_field = "hybrid_outbound_document_reference", field_path
                elif cls._HYBRID_CONFIDENTIAL_RE.search(text):
                    ask_reason, ask_field = "hybrid_outbound_confidential_marker", field_path
                elif len(text) > 1200:
                    ask_reason, ask_field = "hybrid_outbound_oversized_payload", field_path

        if ask_reason is not None:
            digest_val = hashlib.sha256(
                json.dumps(arguments, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()[:24]
            return (
                "ask",
                ask_reason,
                {
                    "tool": tool_name,
                    "field": ask_field[:128],
                    "reason": ask_reason,
                    "arguments_digest": digest_val,
                },
            )
        return "allow", "ok", {}

    @staticmethod
    def _egress_intent(context: GatewayRunContext) -> str:
        """Read the bounded user-message anchor supplied by the orchestrator."""
        configurable = context.config.get("configurable") or {}
        if not isinstance(configurable, dict):
            return ""
        return str(
            (context.config.get("metadata") or {}).get("sandbox_egress_intent")
            or configurable.get("sandbox_egress_intent")
            or configurable.get("research_brief")
            or ""
        )[:500]

    async def _egress_precheck(
        self,
        *,
        run_id: str,
        task_id: str,
        fence_token: int,
        stage: str,
        host: str,
        port: int,
        tool_name: str,
        capability: str,
        operation_id: str,
        profile: SandboxProfile,
        operation_key: str = "",
    ) -> EgressPrecheck:
        """Run the auto approval layer for one unknown network target.

        Tier 1 reuses durable human decisions, Tier 2 consults the run
        classification ledger, Tier 3 invokes the model classifier. Every
        failure direction lands on ``ask`` so the caller's human approval
        flow stays authoritative.
        """
        context = self.runs.get(run_id)
        if context is None or context.fence_token != fence_token:
            return EgressPrecheck(decision="deny", source="stale_fence")
        policy = profile.network
        if (policy.mode == "offline" or port not in policy.allow_ports
                or any(domain_matches(pattern, host) for pattern in policy.deny_domains)):
            request = self.internal.signed(EgressTargetCheckRequest, run_id=run_id,
                fence_token=fence_token, capability=capability, target={"domain": host, "port": port})
            await self.internal.post("/internal/sandbox/egress/target/check", request)
            return EgressPrecheck(decision="deny", source="policy")
        configuration = Configuration.from_runnable_config(context.config)

        async def authority_state():
            override = await self._runtime_egress_override(run_id, fence_token)
            mode = effective_egress_mode(policy_baseline_mode(policy),
                configuration.sandbox_egress_approval_mode or "profile", override)
            request = self.internal.signed(EgressTargetCheckRequest, run_id=run_id,
                fence_token=fence_token, capability=capability,
                target={"domain": host, "port": port})
            target = await self.internal.post("/internal/sandbox/egress/target/check", request)
            return mode, target

        def human_result(target):
            if target.get("decision") == "block_run":
                return EgressPrecheck(decision="deny", source="human_block")
            for item in target.get("approvals", []):
                if (item.get("operation_id") == operation_id or (operation_key and
                    self._network_approval_operation_matches(item.get("operation_id"),
                        f"{operation_key}-v{target['version']}" if target.get("version", 0) else operation_key))) and item.get("decision") == "deny":
                    return EgressPrecheck(decision="deny", source="operation_denied")
            if target.get("decision") == "allow_run":
                return EgressPrecheck(decision="allow", source="human")
            if target.get("decision") == "revoke":
                return EgressPrecheck(decision="ask", source="human_revoked")
            # Legacy exact allow_run grants are safe only when no newer override exists.
            if not target.get("decision") and any(
                item.get("decision") == "allow_run" and item.get("status") in {"resolved", "consumed"}
                for item in target.get("approvals", [])
            ):
                return EgressPrecheck(decision="allow", source="human")
            return None

        try:
            mode, target = await authority_state()
        except Exception:
            return EgressPrecheck(decision="deny", source="authority_unavailable")
        # The deny baseline still permits explicit administrator allowlist entries.
        trusted = any(domain_matches(pattern, host) for pattern in policy.allow_domains)
        if mode.mode == "deny" and not trusted:
            return EgressPrecheck(decision="deny", source="mode")
        human = human_result(target)
        if human is not None:
            return human if human.decision != "ask" or profile.approval_policy != "never" else EgressPrecheck(decision="deny", source=human.source)
        if trusted:
            return EgressPrecheck(decision="allow", source="policy")
        if mode.mode == "open":
            return EgressPrecheck(decision="allow", source="mode")
        from market_scout.sandbox.egress_context import egress_probe_only
        if egress_probe_only.get():
            return EgressPrecheck(decision="ask", source="shadow_probe")
        if mode.mode != "auto" or capability != "tool.egress" or tool_name not in {"fetch_url", "fetch_webpage", "web_research"}:
            return EgressPrecheck(decision="deny" if profile.approval_policy == "never" else "ask",
                                  source="mode" if mode.mode == "manual" else "capability_requires_human")
        from market_scout.sandbox.egress_classifier import assess_deterministic_egress

        deterministic = assess_deterministic_egress(
            host, port, capability=capability, tool_name=tool_name
        )
        if deterministic.decision == "deny":
            return EgressPrecheck(decision="deny", source=deterministic.reason)
        if deterministic.decision == "allow":
            return EgressPrecheck(decision="allow", source=deterministic.reason)
        try:
            classifier = await self._egress_classifier(run_id, context)
            result = await classifier.classify_target(host=host, port=port,
                tool_name=tool_name, capability=capability, intent=self._egress_intent(context),
                invoker=self._egress_model_invoker(context, run_id=run_id, task_id=task_id, stage=stage),
                allow_domains=policy.allow_domains, allow_ports=policy.allow_ports,
                allow_http_methods=policy.allow_http_methods)
            fresh_mode, fresh_target = await authority_state()
        except Exception:
            return EgressPrecheck(decision="deny" if profile.approval_policy == "never" else "ask", source="classifier_unavailable")
        human = human_result(fresh_target)
        if human is not None:
            return human if human.decision != "ask" or profile.approval_policy != "never" else EgressPrecheck(decision="deny", source=human.source)
        if fresh_mode.mode != mode.mode:
            return EgressPrecheck(decision="deny" if fresh_mode.mode == "deny" or profile.approval_policy == "never" else "ask", source="mode_changed")
        verdict = result.verdict
        if verdict == "ask" and profile.approval_policy == "never":
            verdict = "deny"
        return EgressPrecheck(decision=verdict, source=result.detail or "classifier")
