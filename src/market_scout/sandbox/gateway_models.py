"""Sandbox Gateway DTOs, run context, remote budget/egress ledgers, and model execution."""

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

import sys

logger = logging.getLogger(__name__)


def _resolve_gateway_attr(name: str, default: Any) -> Any:
    """Allow monkeypatching compatibility attributes on ``market_scout.sandbox.gateway``."""
    mod = sys.modules.get("market_scout.sandbox.gateway")
    return getattr(mod, name, default) if mod is not None else default


GATEWAY_CREDENTIAL_MAX_TTL_SECONDS = 86_460.0
GATEWAY_CREDENTIAL_SWEEP_SECONDS = 5.0
#: Runtime egress-mode override read cache; narrowing applies within this lag.
_EGRESS_MODE_CACHE_TTL_SECONDS = 5.0


class GatewayRunRegistrationRequest(ServiceRequest):
    """Register one frozen run and its ephemeral OAP credentials."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    fence_token: int = Field(ge=1)
    frozen_config: dict[str, Any]
    api_keys: dict[str, str] = Field(default_factory=dict)
    expires_at: float = Field(gt=0)


class GatewayRunUnregisterRequest(ServiceRequest):
    """Erase one run's in-memory credentials after its ownership epoch ends."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    fence_token: int = Field(ge=1)


@dataclass(slots=True)
class GatewayRunContext:
    """In-memory run configuration and credentials; never serialized by Gateway."""

    config: dict[str, Any]
    fence_token: int
    expires_at: float
    api_keys: dict[str, str] = field(default_factory=dict)
    registered_at: float = field(default_factory=time.time)
    frozen_config: dict[str, Any] | None = None


def approval_deadline(
    context: GatewayRunContext,
    *,
    timeout_seconds: float,
) -> float:
    """Give each new approval its own window within current credentials."""
    return min(time.time() + timeout_seconds, context.expires_at)


def _wire_message_payload(message: dict[str, Any] | None) -> dict[str, Any] | None:
    """Unwrap the langchain ``{"type": ..., "data": {...}}`` envelope.

    Wire V1 outcomes serialize through ``message_to_dict`` (nested ``data``);
    Wire V2 builds flat OpenAI-style dicts. Both shapes must extract.
    """
    if not isinstance(message, dict):
        return None
    data = message.get("data")
    if isinstance(data, dict) and ("content" in data or "tool_calls" in data):
        return data
    return message


def _wire_message_text(message: dict[str, Any] | None) -> str | None:
    """Extract plain text from one serialized wire message."""
    payload = _wire_message_payload(message)
    if payload is None:
        return None
    content = payload.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            str(block.get("text", ""))
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        if parts:
            return "".join(parts)
    return None


def _wire_structured_args(message: dict[str, Any] | None) -> dict[str, Any] | None:
    """Extract forced structured-output arguments from one wire message."""
    payload = _wire_message_payload(message)
    if payload is None:
        return None
    calls = payload.get("tool_calls")
    if not isinstance(calls, list) or len(calls) != 1:
        return None
    call = calls[0] if isinstance(calls[0], dict) else {}
    function = call.get("function") or {}
    if function.get("name", call.get("name")) != STRUCTURED_OUTPUT_TOOL_NAME:
        return None
    args = function.get("arguments", call.get("args"))
    if isinstance(args, str):
        try:
            args = parse_structured_json(args)
        except ValueError:
            return None
    return args if isinstance(args, dict) else None


@dataclass(frozen=True)
class EgressPrecheck:
    """Auto-layer decision for one network target before human approval.

    ``ask`` hands the target back to the caller's existing approval flow;
    ``allow``/``deny`` are terminal and carry their decision provenance.
    """

    decision: str  # "allow" | "deny" | "ask"
    source: str = ""


class RemoteEgressLedger:
    """Classification ledger persisted through the API authority."""

    def __init__(
        self,
        *,
        internal: SandboxInternalClient,
        run_id: str,
        fence_token: int,
    ) -> None:
        """Bind the ledger transport to one run ownership epoch."""
        self.internal = internal
        self.run_id = run_id
        self.fence_token = fence_token
        self.health: dict[str, Any] = {}

    async def load(self) -> dict[str, EgressClassificationEntry]:
        """Load every persisted entry keyed by fingerprint."""
        request = self.internal.signed(
            EgressClassificationLoadRequest,
            run_id=self.run_id,
            fence_token=self.fence_token,
        )
        data = await self.internal.post(
            "/internal/sandbox/egress/classifications/load", request
        )
        self.health = data.get("health", {})
        entries = data.get("entries") or {}
        return {
            str(fingerprint): EgressClassificationEntry.from_payload(payload)
            for fingerprint, payload in entries.items()
            if isinstance(payload, dict)
        }

    async def record(self, entry: EgressClassificationEntry) -> None:
        """Persist one entry; transport failures surface to the caller."""
        request = self.internal.signed(
            EgressClassificationRecordRequest,
            run_id=self.run_id,
            fence_token=self.fence_token,
            entry=entry.to_payload(),
        )
        await self.internal.post(
            "/internal/sandbox/egress/classifications/record", request
        )

    async def load_state(self) -> dict[str, Any]:
        """Return counters loaded with the classifier ledger."""
        return self.health

    async def save_state(self, state: dict[str, Any]) -> None:
        """Persist counters before model dispatch."""
        request = self.internal.signed(EgressHealthRequest, run_id=self.run_id,
            fence_token=self.fence_token, state=state)
        await self.internal.post("/internal/sandbox/egress/health", request)


class RemoteBudgetGate:
    """Synchronous BudgetGate-compatible adapter backed by the API authority."""

    def __init__(
        self,
        *,
        internal: SandboxInternalClient,
        run_id: str,
        task_id: str,
        fence_token: int,
        stage: str,
        logical_operation_id: str,
        initial_attempt_count: int = 0,
        agent_role: str | None = None,
    ) -> None:
        """Bind one logical operation to the API budget authority."""
        self.internal = internal
        self.run_id = run_id
        self.task_id = task_id
        self.fence_token = fence_token
        self.stage = stage
        self.agent_role = agent_role
        self.logical_operation_id = logical_operation_id
        self._counter = max(0, initial_attempt_count)
        self._keys: dict[str, str] = {}
        self._pending_posts: list[tuple[str, ServiceRequest]] = []
        self.last_physical_attempt_id = ""
        self.deadline_at = None
        self.trace_metadata = {}

    def check_deadline(self, stage: str) -> None:
        """Delegate deadline enforcement to the API reserve endpoint."""
        del stage

    def _enqueue(self, path: str, request: ServiceRequest) -> None:
        self._pending_posts.append((path, request))

    async def flush_pending(self) -> None:
        """Await queued authority calls without blocking the Gateway event loop."""
        while self._pending_posts:
            path, request = self._pending_posts[0]
            result = await self.internal.post(path, request)
            if path.endswith("/budgets/reserve"):
                self.deadline_at = result.get("deadline_at")
            del self._pending_posts[0]

    def discard_pending(self) -> None:
        """A failed signed request cannot be sent again with its consumed nonce."""
        self._pending_posts.clear()

    def reserve_model_call(
        self,
        op_key: str,
        *,
        estimated_input_tokens: int,
        estimated_output_tokens: int,
        model_name: str,
        request_digest: str | None = None,
    ) -> None:
        """Reserve one deterministic physical model attempt before dispatch."""
        self._counter += 1
        physical_id = hashlib.sha256(
            f"{self.logical_operation_id}:{self._counter}".encode()
        ).hexdigest()
        self._keys[op_key] = physical_id
        self.last_physical_attempt_id = physical_id
        request = self.internal.signed(
            BudgetReserveRequest,
            run_id=self.run_id,
            task_id=self.task_id,
            fence_token=self.fence_token,
            stage=self.stage,
            logical_operation_id=self.logical_operation_id,
            physical_attempt_id=physical_id,
            model_name=model_name,
            estimated_input_tokens=max(1, estimated_input_tokens),
            estimated_output_tokens=max(1, estimated_output_tokens),
            request_digest=request_digest,
            agent_role=self.agent_role,
            trace_metadata=self.trace_metadata,
        )
        self._enqueue("/internal/sandbox/budgets/reserve", request)
        transition = self.internal.signed(
            OperationTransitionRequest,
            run_id=self.run_id,
            fence_token=self.fence_token,
            logical_operation_id=self.logical_operation_id,
            status="dispatched",
            outcome=None,
            error_type=None,
        )
        self._enqueue("/internal/sandbox/operations/transition", transition)

    def settle_model_call(
        self,
        op_key: str,
        *,
        input_tokens: int,
        output_tokens: int,
        model_name: str,
    ) -> None:
        """Settle one physical model attempt with provider usage."""
        physical_id = self._keys[op_key]
        request = self.internal.signed(
            BudgetSettleRequest,
            run_id=self.run_id,
            fence_token=self.fence_token,
            physical_attempt_id=physical_id,
            model_name=model_name,
            input_tokens=max(0, input_tokens),
            output_tokens=max(0, output_tokens),
        )
        self._enqueue("/internal/sandbox/budgets/settle", request)

    def fail_model_call(self, op_key: str, *, uncertain: bool) -> None:
        """Release or conservatively mark a failed physical attempt."""
        physical_id = self._keys.get(op_key)
        if not physical_id:
            return
        request = self.internal.signed(
            BudgetFailRequest,
            run_id=self.run_id,
            fence_token=self.fence_token,
            physical_attempt_id=physical_id,
            uncertain=uncertain,
        )
        self._enqueue("/internal/sandbox/budgets/fail", request)


class GatewayModelExecutionMixin:
    """Durable v2 model invocation, lookup, and accounting handlers for GatewayRuntime."""

    @staticmethod
    def _failure_usage(exc: BaseException) -> dict[str, int]:
        """Extract billed usage a provider exception still carries.

        Client-side truncation errors (for example OpenAI SDK
        ``LengthFinishReasonError``) hold the finished completion with its
        usage; recording it keeps failed-operation token costs visible in the
        run usage accounting instead of silently disappearing.
        """
        completion = getattr(exc, "completion", None)
        usage = getattr(completion, "usage", None)
        if usage is None:
            return {}
        try:
            input_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
            output_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
        except (TypeError, ValueError):
            return {}
        if input_tokens <= 0 and output_tokens <= 0:
            return {}
        return {"input_tokens": input_tokens, "output_tokens": output_tokens}

    @staticmethod
    def _role_settings(configuration: Configuration, role: str) -> tuple[str, int]:
        if role in {"openai_search", "anthropic_search"}:
            return configuration.search_model(role.removesuffix("_search")), configuration.research_model_max_tokens
        mapping = {
            "supervisor": (configuration.research_model, configuration.research_model_max_tokens),
            "researcher": (configuration.research_model, configuration.research_model_max_tokens),
            "summarization": (configuration.summarization_model, configuration.summarization_model_max_tokens),
            "knowledge_rerank": (configuration.knowledge_rerank_model or configuration.summarization_model, configuration.summarization_model_max_tokens),
            "knowledge_answer": (configuration.knowledge_answer_model or configuration.summarization_model, configuration.summarization_model_max_tokens),
            "message_summary": (configuration.message_summary_model, configuration.message_summary_model_max_tokens),
            "compression": (configuration.compression_model, configuration.compression_model_max_tokens),
            "final_report": (configuration.final_report_model, configuration.final_report_model_max_tokens),
            "report_review": (
                configuration.report_review_model or configuration.quality_evaluation_model,
                configuration.report_review_model_max_tokens,
            ),
            # Query spans use descriptive reviewer/revisor names while the
            # frozen configuration role is ``report_review``.  Keep both
            # aliases on the sandbox boundary so per-run Gateway execution
            # receives the same model and token budget as the API process.
            "report_reviewer": (
                configuration.report_review_model or configuration.quality_evaluation_model,
                configuration.report_review_model_max_tokens,
            ),
            "report_revisor": (
                configuration.final_report_model,
                configuration.final_report_model_max_tokens,
            ),
            "quality_evaluation": (
                configuration.quality_evaluation_model,
                configuration.quality_evaluation_model_max_tokens,
            ),
            "quality_evaluator": (
                configuration.quality_evaluation_model,
                configuration.quality_evaluation_model_max_tokens,
            ),
            "egress_classifier": (
                configuration.egress_classifier_model
                or configuration.quality_evaluation_model,
                configuration.quality_evaluation_model_max_tokens,
            ),
        }
        mapping.update({
            "web_rerank": (configuration.web_rerank_model or configuration.summarization_model, configuration.summarization_model_max_tokens),
            "web_evidence": (configuration.web_evidence_model or configuration.summarization_model, configuration.summarization_model_max_tokens),
        })
        if role not in mapping or not mapping[role][0]:
            raise ValueError(f"sandbox_gateway_unknown_model_role:{role}")
        return str(mapping[role][0]), int(mapping[role][1])

    async def invoke_model_operation_v2(
        self,
        request: GatewayModelRequestV2,
        context: GatewayRunContext,
    ) -> GatewayModelOutcomeV2:
        """Execute one Wire V2 operation with LiteLLM owning physical recovery."""
        key = (request.run_id, request.logical_operation_id)
        lock = self.operation_locks.setdefault(key, asyncio.Lock())
        async with lock:
            return await self._invoke_model_operation_v2_locked(request, context)

    async def _model_activity_v2(self, request, context, event_type, *, outcome=None):
        """Forward safe Wire V2 model activity through the signed API boundary."""
        payload = {"provider": "litellm", "model": request.model}
        payload.update(purpose=request.trace_metadata.get("purpose", request.role),
                       parent_tool_call_id=request.trace_metadata.get("parent_tool_call_id", ""))
        if outcome is not None:
            payload.update({key: outcome.usage.get(key, 0) for key in ("input_tokens", "output_tokens")})
            if outcome.error_code:
                payload["error_code"] = outcome.error_code
            payload["cache_status"] = "reported" if "cached_input_tokens" in outcome.usage else "not_reported"
            payload.update({key: outcome.usage[key] for key in ("cached_input_tokens", "cache_creation_input_tokens") if key in outcome.usage})
        try:
            event = self.internal.signed(
                TaskActivityPublishRequest, run_id=request.run_id, task_id=request.task_id,
                fence_token=context.fence_token, event_type=event_type,
                kind="model", phase="reasoning",
                status={"model.started": "running", "model.completed": "success", "model.failed": "error"}[event_type],
                title="模型调用", summary="", payload=payload,
                duration_ms=max(0, int(outcome.latency_ms)) if outcome is not None and outcome.latency_ms is not None else None,
                # These IDs identify pipeline/model spans, not Researchers.
                update_run_summary=(
                    request.task_id not in {"pipeline", "supervisor"}
                    and not request.task_id.startswith("report:")
                ),
                dedupe_key=f"gateway-v2:{request.logical_operation_id}:{event_type}",
            )
            await self.internal.post("/internal/sandbox/task-activity", event)
        except Exception as exc:
            logger.warning("Wire V2 activity unavailable: %s", type(exc).__name__)

    async def lookup_model_operation_v2(self, request, context):
        """Read the matching V2 receipt without reserving or dispatching again."""
        lookup = self.internal.signed(
            OperationGetRequest,
            run_id=request.run_id,
            fence_token=context.fence_token,
            logical_operation_id=request.logical_operation_id,
            request_digest=hashlib.sha256(request.model_dump_json().encode()).hexdigest(),
        )
        existing = await self.internal.post("/internal/sandbox/operations/get", lookup)
        operation = existing.get("operation") or {}
        outcome = operation.get("outcome")
        return GatewayModelOutcomeV2.model_validate(outcome) if outcome else None

    async def _close_undispatched_model(self, request, context):
        """Close a possible reservation only with proof the provider was not entered."""
        outcome = GatewayModelOutcomeV2(
            logical_operation_id=request.logical_operation_id,
            status="failed", requested_model=request.model, error_code="model_not_dispatched",
        )
        # The reservation reply may have been lost. Never repeat its signed POST
        # or transition a nonexistent operation. Keep any reservation held when
        # the authority is still unavailable.
        with suppress(httpx.HTTPError, ValueError, KeyError):
            lookup = self.internal.signed(OperationGetRequest,
                run_id=request.run_id, fence_token=context.fence_token,
                logical_operation_id=request.logical_operation_id,
                request_digest=hashlib.sha256(request.model_dump_json().encode()).hexdigest())
            record = await self.internal.post("/internal/sandbox/operations/get", lookup)
            if record.get("found"):
                await self.internal.post("/internal/sandbox/operations/transition",
                    self.internal.signed(OperationTransitionRequest,
                        run_id=request.run_id, fence_token=context.fence_token,
                        logical_operation_id=request.logical_operation_id,
                        status="failed", outcome=outcome.model_dump(mode="json"),
                        error_type=outcome.error_code))
        return outcome

    async def _invoke_model_operation_v2_locked(
        self,
        request: GatewayModelRequestV2,
        context: GatewayRunContext,
    ) -> GatewayModelOutcomeV2:
        # Credential readiness is an admission precondition, not a dispatched
        # model attempt.  Check it before touching the operation journal or
        # reserving budget so a transient registration race remains retryable
        # instead of poisoning the logical operation as uncertain.
        litellm_key = context.api_keys.get("LITELLM_RUN_KEY")
        if not litellm_key:
            raise RuntimeError("sandbox_gateway_run_key_unavailable")
        lookup = self.internal.signed(
            OperationGetRequest,
            run_id=request.run_id,
            fence_token=context.fence_token,
            logical_operation_id=request.logical_operation_id,
            request_digest=hashlib.sha256(request.model_dump_json().encode()).hexdigest(),
        )
        existing = await self.internal.post("/internal/sandbox/operations/get", lookup)
        prior_attempt_count = 0
        if existing.get("found"):
            operation = existing["operation"]
            prior_attempt_count = len(operation.get("physical_attempts") or [])
            raw_outcome = operation.get("outcome")
            if operation.get("status") in {"completed", "failed", "uncertain"} and raw_outcome:
                return GatewayModelOutcomeV2.model_validate(raw_outcome)
            if operation.get("status") == "dispatched":
                return GatewayModelOutcomeV2(
                    logical_operation_id=request.logical_operation_id,
                    status="uncertain",
                    requested_model=request.model,
                    error_code="model_operation_uncertain",
                )

        # Conservative reservation only; settlement uses the provider's measured usage.
        estimated_output = max(1, int(request.max_output_tokens or 1024))
        budget = RemoteBudgetGate(
            internal=self.internal,
            run_id=request.run_id,
            task_id=request.task_id,
            fence_token=context.fence_token,
            stage=request.stage,
            logical_operation_id=request.logical_operation_id,
            initial_attempt_count=prior_attempt_count,
        )
        operation_key = f"gateway-v2:{request.logical_operation_id}"
        budget.agent_role = request.role
        budget.trace_metadata = request.trace_metadata
        gateway = self.model_gateways.get(request.run_id)
        if gateway is None:
            from market_scout.agentscope_runtime.efficiency import enabled

            # The outer limiter owns the frozen logical-call deadline. An
            # independent 180s HTTP timeout must not cut off its 360s allowance
            # while LiteLLM is still completing a request or provider fallback.
            timeout = Configuration.from_runnable_config(context.config).model_call_timeout_seconds + 5 if enabled(context.config) else 180
            gateway = NativeGatewayProvider(api_key=litellm_key, request_timeout=timeout)
            self.model_gateways[request.run_id] = gateway
        tools = list(request.tools)
        tool_choice = request.tool_choice
        messages = request.messages
        if request.structured_schema is not None and tool_choice == "none":
            messages = [*messages, {"role": "system", "content":
                "Return only one complete JSON object matching this JSON Schema. "
                "Include every required property exactly once, use concise values, "
                "and do not include Markdown fences or tool calls. JSON Schema: "
                + json.dumps(request.structured_schema, ensure_ascii=False, separators=(",", ":"))}]
        elif request.structured_schema is not None:
            tools = [
                {
                    "type": "function",
                    "function": {
                        "name": STRUCTURED_OUTPUT_TOOL_NAME,
                        "description": "Return the response using the required schema.",
                        "parameters": request.structured_schema,
                        # LiteLLM aliases may span providers whose strict tool
                        # schema subsets differ.  The Worker validates the
                        # forced function result against its Pydantic model and
                        # performs bounded application-level repair.
                        "strict": False,
                    },
                }
            ]
            tool_choice = {
                "type": "function",
                "function": {"name": STRUCTURED_OUTPUT_TOOL_NAME},
            }
        estimated_input = max(1, len(json.dumps({
            "messages": messages, "tools": tools, "tool_choice": tool_choice,
        }, ensure_ascii=False).encode("utf-8")))
        dispatched = False
        try:
            # Reservation and dispatch journaling stay inside the try: any
            # escape path (Worker killed, transient internal 5xx, construction
            # failure) must release the reservation and leave a definite
            # operation state instead of a permanently "dispatched" journal.
            budget.reserve_model_call(
                operation_key,
                estimated_input_tokens=estimated_input,
                estimated_output_tokens=estimated_output,
                model_name=request.model,
                request_digest=hashlib.sha256(request.model_dump_json().encode()).hexdigest(),
            )
            await budget.flush_pending()
            await self._model_activity_v2(request, context, "model.started")
            from market_scout.agentscope_runtime.web_progress import (
                WebProgress,
                model_search_progress,
            )

            progress = WebProgress(context.config, task_id=request.task_id,
                tool_call_id=str(request.trace_metadata.get("tool_call_id") or request.logical_operation_id),
                operation_id=request.logical_operation_id, fence_token=context.fence_token)
            progress_token = model_search_progress.set(progress)
            try:
                from market_scout.agentscope_runtime.efficiency import enabled
                from market_scout.agentscope_runtime.runtime_limits import limited

                async def complete_model():
                    nonlocal dispatched
                    dispatched = True
                    return await gateway.complete(request.model_copy(update={
                        "messages": messages, "tools": tools, "tool_choice": tool_choice}))

                if enabled(context.config):
                    cfg = Configuration.from_runnable_config(context.config)
                    deadlines = [v for v in (budget.deadline_at, request.trace_metadata.get("deadline_at")) if isinstance(v, int | float)]
                    outcome = await limited(complete_model, cfg.model_call_timeout_seconds,
                                            deadline_at=min(deadlines) if deadlines else None)
                else:
                    outcome = await complete_model()
            finally:
                model_search_progress.reset(progress_token)
            budget.settle_model_call(
                operation_key,
                input_tokens=outcome.usage.get("input_tokens", 0),
                output_tokens=outcome.usage.get("output_tokens", 0),
                model_name=request.model,
            )
            await budget.flush_pending()
            if request.structured_schema is not None:
                outcome.structured = _wire_structured_args(outcome.message)
            transition = self.internal.signed(
                OperationTransitionRequest,
                run_id=request.run_id,
                fence_token=context.fence_token,
                logical_operation_id=request.logical_operation_id,
                status="completed",
                outcome=outcome.model_dump(mode="json"),
                error_type=None,
            )
            await self.internal.post("/internal/sandbox/operations/transition", transition)
            await self._model_activity_v2(request, context, "model.completed", outcome=outcome)
            return outcome
        except asyncio.CancelledError:
            # The Worker (and its budget authority) may vanish mid-dispatch; the
            # server could still have completed and billed the call, so the
            # attempt stays uncertain and the journal must not remain
            # "dispatched" for replays of the same logical operation.
            budget.discard_pending()
            if not dispatched:
                await self._close_undispatched_model(request, context)
                raise
            with suppress(Exception):
                budget.fail_model_call(operation_key, uncertain=True)
                await budget.flush_pending()
            with suppress(httpx.HTTPError, ValueError, KeyError):
                await self.internal.post(
                    "/internal/sandbox/operations/transition",
                    self.internal.signed(
                        OperationTransitionRequest,
                        run_id=request.run_id,
                        fence_token=context.fence_token,
                        logical_operation_id=request.logical_operation_id,
                        status="uncertain",
                        outcome=GatewayModelOutcomeV2(
                            logical_operation_id=request.logical_operation_id,
                            status="uncertain",
                            requested_model=request.model,
                            error_code="model_operation_cancelled",
                        ).model_dump(mode="json"),
                        error_type="model_operation_cancelled",
                    ),
                )
            raise
        except Exception as exc:
            budget.discard_pending()
            # Once dispatched, only an explicit provider rejection proves that
            # no billable response was produced. Transport/receipt failures do not.
            if not dispatched and isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {408, 429}:
                detail = exc.response.json().get("detail", "")
                if isinstance(detail, str) and (detail == "deadline_exceeded" or detail.startswith("budget_exhausted:")):
                    # The authority refused reservation. Retrying the queued
                    # signed request reuses its nonce; transitioning a missing
                    # receipt would turn a definite refusal into a fake unknown.
                    return GatewayModelOutcomeV2(logical_operation_id=request.logical_operation_id,
                        status="failed", requested_model=request.model, error_code=detail)
            definite_rejection = isinstance(exc, ModelGatewayError) and exc.code in {
                "invalid_request", "authentication", "model_unavailable",
                "budget_or_rate_limit", "gateway_budget_exceeded",
                "server_search_failed",
            }
            if not dispatched:
                outcome = await self._close_undispatched_model(request, context)
                await self._model_activity_v2(request, context, "model.failed", outcome=outcome)
                return outcome
            uncertain = not definite_rejection
            budget.fail_model_call(operation_key, uncertain=uncertain)
            with suppress(httpx.HTTPError, ValueError, KeyError):
                await budget.flush_pending()
            from market_scout.models.errors import GATEWAY_TOKEN_LIMIT_MARKER
            error_code = exc.code if isinstance(exc, ModelGatewayError) else "gateway_model_failed"
            if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
                error_code = "gateway_model_timeout"
            if getattr(exc, "provider_error_code", None) == GATEWAY_TOKEN_LIMIT_MARKER:
                error_code = GATEWAY_TOKEN_LIMIT_MARKER
            outcome = GatewayModelOutcomeV2(
                logical_operation_id=request.logical_operation_id,
                status="uncertain" if uncertain else "failed",
                requested_model=request.model,
                # 失败物理调用仍可能已被提供商计费（如截断错误的完成内容）；
                # 有账单则由 SQL 结算计入，缺失不伪造零。
                usage=self._failure_usage(exc),
                error_code=error_code,
            )
            transition = self.internal.signed(
                OperationTransitionRequest,
                run_id=request.run_id,
                fence_token=context.fence_token,
                logical_operation_id=request.logical_operation_id,
                status=outcome.status,
                outcome=outcome.model_dump(mode="json"),
                error_type=error_code,
            )
            with suppress(httpx.HTTPError, ValueError, KeyError):
                await self.internal.post("/internal/sandbox/operations/transition", transition)
            await self._model_activity_v2(request, context, "model.failed", outcome=outcome)
            return outcome
