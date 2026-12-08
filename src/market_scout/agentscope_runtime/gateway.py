"""AgentScope 原生模型与 Sandbox Gateway V2 边界（T020）。"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
import uuid
from collections.abc import Callable
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from copy import copy, deepcopy
from dataclasses import dataclass, field

import httpx
import jsonschema
from agentscope.credential import CredentialBase
from agentscope.formatter import OpenAIChatFormatter
from agentscope.message import TextBlock, ToolCallBlock, UserMsg
from agentscope.model import (
    ChatModelBase,
    ChatResponse,
    ChatUsage,
    OpenAIChatModel,
    StructuredResponse,
)
from agentscope.tool import ToolChoice
from pydantic import BaseModel, SecretStr, ValidationError

from market_scout.models.errors import GATEWAY_TOKEN_LIMIT_MARKER
from market_scout.models.protocol_errors import parse_structured_json, schema_repair_feedback
from market_scout.sandbox.wire import GatewayModelOutcomeV2, GatewayModelRequestV2

_operation_scope = ContextVar("native_gateway_operation", default=None)
RECEIPT_LOOKUP_SECONDS = 60


@contextmanager
def gateway_operation_scope(key):
    """Keep physical request identities stable when a journaled stage replays."""
    token = _operation_scope.set([key, 0])
    try:
        yield
    finally:
        _operation_scope.reset(token)


class GatewayCallError(RuntimeError):
    def __init__(self, code, *, status_code=None, uncertain=False):
        super().__init__(code)
        self.code = code
        self.status_code, self.uncertain = status_code, uncertain


@dataclass(frozen=True)
class SandboxBinding:
    url: str
    run_id: str
    task_id: str
    role: str
    stage: str | Callable[[], str]
    token: SecretStr = field(repr=False)


@dataclass(frozen=True)
class SandboxServiceBinding:
    """API 进程使用派生服务密钥；不把根密钥传给模型或沙箱。"""

    url: str
    run_id: str
    task_id: str
    role: str
    stage: str | Callable[[], str]
    fence_token: int
    service_key: bytes = field(repr=False)


class SandboxChatModel(ChatModelBase):
    """V2 完整结果接入原生流协议；不假称 Gateway 提供 token 增量流。"""

    retry_owner = "gateway"

    class Parameters(BaseModel):
        max_tokens: int = 4096
        temperature: float | None = None

    def __init__(
        self,
        *,
        binding: SandboxBinding | SandboxServiceBinding,
        model: str,
        parameters=None,
        stream=True,
        client=None,
        context_size=32768,
        structured_attempts=1,
        request_timeout=255,
        trace_enabled=True,
    ):
        super().__init__(
            CredentialBase(),
            model,
            parameters or self.Parameters(),
            stream=stream,
            max_retries=0,
            context_size=context_size,
        )
        self._binding = binding
        self.client = client or httpx.AsyncClient(base_url=binding.url, timeout=request_timeout)
        self._owns_client = client is None
        self.formatter = OpenAIChatFormatter()
        self.structured_attempts = structured_attempts
        self.trace_enabled = trace_enabled

    async def _request(
        self, messages, tools=None, tool_choice=None, structured_schema=None, **kwargs
    ):
        operation_id = kwargs.pop("logical_operation_id", None)
        server_search = kwargs.pop("server_search", None)
        trace_metadata = kwargs.pop("trace_metadata", {})
        from market_scout.agentscope_runtime.runtime_limits import (
            call_context,
            current_deadline_at,
            consume_structured_attempt,
        )


        trace_metadata = {**call_context.get(), **trace_metadata} if self.trace_enabled else trace_metadata
        if self.trace_enabled and (execution_deadline := current_deadline_at()) is not None:
            supplied = trace_metadata.get("deadline_at")
            trace_metadata["deadline_at"] = min(execution_deadline, supplied) if supplied is not None else execution_deadline
        if structured_schema is not None:
            consume_structured_attempt()
        scope = _operation_scope.get()
        if scope is not None and self.trace_enabled:
            trace_metadata.setdefault("logical_call_id", scope[0])
        if operation_id is None and scope is not None:
            operation_id = uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"{self._binding.run_id}:{scope[0]}:{scope[1]}",
            ).hex
            scope[1] += 1
        operation_id = operation_id or uuid.uuid4().hex
        if set(kwargs) - {"max_tokens", "temperature"}:
            raise ValueError("unsupported sandbox model options")
        binding = self._binding
        if isinstance(tool_choice, ToolChoice):
            if tool_choice.tools:
                tools = [
                    t
                    for t in (tools or [])
                    if t["function"]["name"] in tool_choice.tools
                ]
            mode = tool_choice.mode
            tool_choice = (
                mode
                if mode in {"auto", "none", "required"}
                else {"type": "function", "function": {"name": mode}}
            )
        request = GatewayModelRequestV2(
            run_id=binding.run_id,
            task_id=binding.task_id,
            role=binding.role,
            stage=binding.stage() if callable(binding.stage) else binding.stage,
            logical_operation_id=operation_id,
            model=self.model,
            messages=await self.formatter.format(messages),
            tools=tools or [],
            tool_choice=tool_choice,
            structured_schema=structured_schema,
            max_output_tokens=kwargs.get("max_tokens", self.parameters.max_tokens),
            temperature=kwargs.get("temperature", self.parameters.temperature),
            server_search=server_search,
            trace_metadata=trace_metadata,
        )
        try:
            response = await self.client.post(
                "/v2/models/complete",
                json=request.model_dump(mode="json"),
                headers=self._headers(request),
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            outcome = await self._lookup_outcome(request) if exc.response.status_code >= 500 else None
            if outcome is None:
                raise GatewayCallError(
                    "sandbox_gateway_http_error",
                    status_code=exc.response.status_code,
                    uncertain=exc.response.status_code >= 500,
                ) from None
        except httpx.RequestError:
            outcome = await self._lookup_outcome(request)
            if outcome is None:
                raise GatewayCallError("sandbox_gateway_outcome_unknown", uncertain=True) from None
        else:
            outcome = GatewayModelOutcomeV2.model_validate(response.json())
        if (
            outcome.logical_operation_id != operation_id
            or outcome.requested_model != self.model
        ):
            raise GatewayCallError("sandbox_gateway_response_mismatch", uncertain=True)
        from market_scout.agentscope_runtime.web_progress import (
            record_shadow_model,
        )
        record_shadow_model(outcome)
        if outcome.status != "completed":
            if outcome.status == "failed" and outcome.error_code == "deadline_exceeded":
                from market_scout.budgets import DeadlineExceeded
                raise DeadlineExceeded("run deadline exceeded before gateway dispatch")
            if outcome.status == "failed" and outcome.error_code == GATEWAY_TOKEN_LIMIT_MARKER:
                raise GatewayCallError(GATEWAY_TOKEN_LIMIT_MARKER, status_code=400)
            if outcome.status == "failed" and (outcome.error_code or "").startswith("budget_exhausted:"):
                from market_scout.budgets import BudgetExhausted

                raise BudgetExhausted.from_wire(outcome.error_code)
            if outcome.status == "failed":
                code = outcome.error_code or "gateway_model_failed"
                status = {"invalid_request": 400, "authentication": 401,
                          "model_unavailable": 404, "budget_or_rate_limit": 429,
                          "gateway_budget_exceeded": 429,
                          "model_not_dispatched": 503, "server_search_failed": 422}.get(code)
                raise GatewayCallError(code, status_code=status, uncertain=False)
            raise GatewayCallError(outcome.error_code or "sandbox_gateway_operation_not_completed", uncertain=True)
        return outcome

    def _headers(self, request):
        from market_scout.agentscope_runtime.telemetry import current_traceparent

        binding = self._binding
        timestamp, nonce = time.time(), secrets.token_urlsafe(24)
        headers = {
            "X-Sandbox-Timestamp": str(timestamp),
            "X-Sandbox-Nonce": nonce,
            "traceparent": current_traceparent(request.run_id),
        }
        if isinstance(binding, SandboxServiceBinding):
            from market_scout.sandbox.crypto import sign_payload

            headers["X-Sandbox-Fence-Token"] = str(binding.fence_token)
            headers["X-Sandbox-Service-Signature"] = sign_payload(
                {
                    "request": request.model_dump(mode="json"),
                    "timestamp": timestamp,
                    "nonce": nonce,
                    "fence_token": binding.fence_token,
                },
                binding.service_key,
            )
        else:
            token = binding.token() if callable(binding.token) else binding.token
            headers["Authorization"] = f"Bearer {token.get_secret_value()}"
        return headers

    async def _lookup_outcome(self, request):
        deadline = time.monotonic() + RECEIPT_LOOKUP_SECONDS
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                response = await self.client.post(
                    "/v2/models/lookup", json=request.model_dump(mode="json"),
                    headers=self._headers(request), timeout=min(5, remaining),
                )
                response.raise_for_status()
                body = response.json()
                if body is not None:
                    return GatewayModelOutcomeV2.model_validate(body)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code < 500:
                    return None
            except httpx.RequestError:
                pass
            await asyncio.sleep(min(2, max(0, deadline - time.monotonic())))
        return None

    @staticmethod
    def _metadata(outcome):
        return {
            "logical_operation_id": outcome.logical_operation_id,
            "request_id": outcome.request_id,
            "provider_finish_reason": outcome.finish_reason,
            "requested_model": outcome.requested_model,
            "served_model": outcome.served_model,
            "provider": outcome.provider,
            "deployment_id": outcome.deployment_id,
            "response_cost_usd": outcome.response_cost_usd,
            "logical_retry_count": outcome.logical_retry_count,
            "latency_ms": outcome.latency_ms,
            "raw_usage": outcome.usage,
            "retry_owner": "gateway",
        }

    @staticmethod
    def _usage(outcome):
        raw = outcome.usage
        if raw.get("input_tokens") is None or raw.get("output_tokens") is None:
            return None
        return ChatUsage(
            input_tokens=raw["input_tokens"],
            output_tokens=raw["output_tokens"],
            time=(outcome.latency_ms or 0) / 1000,
            cache_input_tokens=raw.get("cached_input_tokens", 0),
            metadata={"raw_usage": raw},
        )

    async def _call_api(
        self, model_name, messages, tools=None, tool_choice=None, **kwargs
    ):
        outcome = await self._request(messages, tools, tool_choice, **kwargs)
        message = outcome.message
        if not message or message.get("role") != "assistant":
            raise GatewayCallError("sandbox_gateway_invalid_message", uncertain=True)
        content = message.get("content") or ""
        blocks = []
        if isinstance(content, str):
            if content:
                blocks.append(TextBlock(text=content))
        else:
            for part in content:
                if part.get("type") != "text":
                    raise GatewayCallError(
                        "unsupported_gateway_output_block", uncertain=True
                    )
                blocks.append(TextBlock(text=part["text"]))
        for call in message.get("tool_calls") or []:
            blocks.append(
                ToolCallBlock(
                    id=call["id"],
                    name=call["function"]["name"],
                    input=call["function"]["arguments"],
                )
            )
        result = ChatResponse(
            content=blocks,
            is_last=True,
            usage=self._usage(outcome),
            metadata=self._metadata(outcome),
        )
        if not self.stream:
            return result

        async def complete_stream():
            yield result

        return complete_stream()

    async def search_web(self, query, *, allowed_domains=(), blocked_domains=(), progress=None,
                         logical_operation_id=None, trace_metadata=None):
        """Use the same signed model operation and SQL receipt for server search."""
        from market_scout.sandbox.wire import ServerSearchRequest

        try:
            outcome = await self._request([UserMsg("user", query)],
                logical_operation_id=logical_operation_id, trace_metadata=trace_metadata or {},
                server_search=ServerSearchRequest(provider=self._binding.role.removesuffix("_search"),
                    query=query, allowed_domains=list(allowed_domains), blocked_domains=list(blocked_domains)))
        except asyncio.CancelledError:
            raise GatewayCallError("server_search_outcome_unknown", uncertain=True) from None
        if outcome.search_result is None:
            raise GatewayCallError("sandbox_gateway_search_result_missing", uncertain=True)
        return StructuredResponse(content=outcome.search_result, usage=self._usage(outcome), metadata=self._metadata(outcome))

    async def generate_structured_output(self, messages, structured_model, **kwargs):
        from market_scout.agentscope_runtime.runtime_limits import structured_attempt_budget

        schema = (
            structured_model.model_json_schema()
            if isinstance(structured_model, type)
            else structured_model
        )
        messages = list(messages)
        json_repair = False
        json_supported = True
        last_format_error = None
        attempts = max(1, self.structured_attempts)
        remaining = structured_attempt_budget.get()
        if remaining is not None:
            # A semantic repair may already have spent an attempt. Surface the
            # final response's validation error when the shared allowance ends.
            attempts = min(attempts, max(1, remaining[0]))
        for attempt in range(attempts):
            try:
                outcome = await self._request(messages, structured_schema=schema,
                    **{**kwargs, "tool_choice": "none" if json_repair else None})
            except GatewayCallError as exc:
                # Some compatible providers do not support JSON response mode.
                # A definite 400 may use the remaining original attempt budget;
                # transport/unknown outcomes must never trigger another dispatch.
                if json_repair and not exc.uncertain and exc.code == "invalid_request":
                    if attempt + 1 >= attempts:
                        raise last_format_error from exc
                    json_repair = json_supported = False
                    messages.append(UserMsg("user",
                        "JSON response mode is unavailable. Call __marketscout_structured_output "
                        "exactly once with all required properties and no duplicate keys."))
                    continue
                raise
            try:
                if outcome.finish_reason in {"length", "max_tokens"}:
                    raise GatewayCallError("structured_output_truncated")
                content = outcome.structured
                calls = (outcome.message or {}).get("tool_calls") or []
                if json_repair:
                    text = (outcome.message or {}).get("content")
                    if calls or not isinstance(text, str) or not text.strip():
                        raise GatewayCallError("structured_output_missing")
                    content = parse_structured_json(text)
                elif calls:
                    matches = [
                        c for c in calls
                        if c["function"]["name"] == "__marketscout_structured_output"
                    ]
                    if len(calls) != 1 or len(matches) != 1:
                        raise GatewayCallError("structured_output_missing")
                    content = parse_structured_json(matches[0]["function"]["arguments"])
                elif content is None:
                    text = (outcome.message or {}).get("content")
                    if not isinstance(text, str) or not text.strip():
                        raise GatewayCallError("structured_output_missing")
                    content = parse_structured_json(text)
                jsonschema.validate(content, schema)
                if isinstance(structured_model, type):
                    content = structured_model.model_validate(content).model_dump(mode="json")
                break
            except (json.JSONDecodeError, jsonschema.ValidationError, ValidationError, GatewayCallError) as exc:
                last_format_error = exc
                if attempt + 1 >= attempts:
                    raise
                # 格式修复发生在持久化逻辑调用内；每次物理请求仍经 Gateway
                # 领取独立操作 ID 并计账，不将缺失字段伪造成合法评分。
                json_repair = json_supported
                messages.append(UserMsg(
                    "user",
                    "The previous response did not satisfy the required schema. "
                    + ("Return one JSON object as response content and include " if json_repair else
                       "Call __marketscout_structured_output exactly once and include ")
                    +
                    "every required property with the declared types. Emit each property "
                    "only once, use concise field values, and close every object and array. Required: "
                    + json.dumps(schema.get("required", []))
                    + "\nValidation error: "
                    + (schema_repair_feedback(jsonschema.validators.validator_for(schema)(schema).iter_errors(content))
                       if isinstance(exc, jsonschema.ValidationError) else str(exc)[:1000])
                    + (
                        "\nThe output exceeded its token limit. Use concise field values "
                        "and avoid duplicate entries; preserve all required coverage "
                        "checks and evidence references."
                        if str(exc) == "structured_output_truncated" else ""
                    ),
                ))
        return StructuredResponse(
            content=content,
            usage=self._usage(outcome),
            metadata=self._metadata(outcome),
        )

    async def aclose(self):
        if self._owns_client:
            await self.client.aclose()


class GovernedModelMixin:
    """原生模型共用的单次结构化策略和流元数据传递。"""

    _call_metadata = ContextVar("openai_call_metadata", default=None)
    _call_streams = ContextVar("model_call_streams", default=None)
    _structured_usage = ContextVar("structured_model_usage", default=None)

    def _track_stream(self, result):
        observed = self._structured_usage.get()
        if observed is not None:
            if isinstance(result, ChatResponse):
                observed.update(response=result, complete=True)
            else:
                source = result

                async def measured_stream():
                    async with aclosing(source):
                        async for chunk in source:
                            if chunk.usage is not None:
                                observed["response"] = deepcopy(chunk)
                            yield chunk
                    observed["complete"] = True

                result = measured_stream()
        streams = self._call_streams.get()
        if streams is not None and not isinstance(result, ChatResponse):
            streams.append(result)
        return result

    async def _call_api(self, *args, **kwargs):
        return self._track_stream(await super()._call_api(*args, **kwargs))

    async def generate_structured_output(self, messages, structured_model, **kwargs):
        # 显式选择工具策略，禁止框架隐式尝试多种结构化策略形成额外物理调用。
        from market_scout.agentscope_runtime.runtime_limits import (
            consume_structured_attempt,
        )


        consume_structured_attempt()
        kwargs.setdefault("tool_choice", ToolChoice(mode="generate_structured_output"))
        metadata = {}
        token = self._call_metadata.set(metadata)
        streams = []
        stream_token = self._call_streams.set(streams)
        observed = {}
        usage_token = self._structured_usage.set(observed)
        try:
            result = await super().generate_structured_output(
                messages, structured_model, **kwargs
            )
            reason = str(metadata.get("provider_finish_reason") or "").lower()
            if reason not in {
                "stop",
                "end_turn",
                "stop_sequence",
                "tool_use",
                "tool_calls",
            }:
                raise GatewayCallError("structured_output_not_complete")
            # Pydantic does not enforce enum constraints added via schema extras.
            # Service/CLI calls must enforce the same contract as Gateway calls.
            schema = structured_model.model_json_schema() if isinstance(structured_model, type) else structured_model
            try:
                jsonschema.validate(result.content, schema)
            except jsonschema.ValidationError as exc:
                raise jsonschema.ValidationError(schema_repair_feedback(
                    jsonschema.validators.validator_for(schema)(schema).iter_errors(result.content))) from exc
            result.metadata.update(metadata)
            return result
        except Exception as error:
            # The SDK validates tool arguments after consuming a billable response.
            # Only a drained response is final usage; interrupted streams stay unknown.
            if observed.get("complete") and observed.get("response") is not None:
                error.billed_response = observed["response"]
            raise
        finally:
            self._call_metadata.reset(token)
            self._call_streams.reset(stream_token)
            self._structured_usage.reset(usage_token)
            for stream in reversed(streams):
                await stream.aclose()

    def _remember_metadata(self, metadata):
        current = self._call_metadata.get()
        if current is not None:
            current.update(metadata)

    async def __call__(self, *args, **kwargs):
        metadata = {}
        token = self._call_metadata.set(metadata)
        streams = []
        stream_token = self._call_streams.set(streams)
        try:
            result = await super().__call__(*args, **kwargs)
        finally:
            self._call_metadata.reset(token)
            self._call_streams.reset(stream_token)
        if isinstance(result, ChatResponse):
            return result

        async def stream():
            try:
                while True:
                    # 首包探测与消费/取消可能位于不同 Task。ContextVar token
                    # 不能跨 yield 留存，否则关闭时会在另一 Context 中 reset。
                    token = self._call_metadata.set(metadata)
                    try:
                        chunk = await anext(result)
                    except StopAsyncIteration:
                        break
                    finally:
                        self._call_metadata.reset(token)
                    chunk.metadata.update(metadata)
                    yield chunk
            finally:
                await result.aclose()
                for source in reversed(streams):
                    await source.aclose()

        return stream()


class GovernedOpenAIChatModel(GovernedModelMixin, OpenAIChatModel):
    """保留提供商停止原因；解析依旧委托框架，未复制模型循环。"""

    async def _call_api(
        self, model_name, messages, tools=None, tool_choice=None, **kwargs
    ):
        if "max_tokens" in kwargs:
            kwargs["max_completion_tokens"] = kwargs.pop("max_tokens")
        return await super()._call_api(
            model_name, messages, tools, tool_choice, **kwargs
        )

    def _parse_completion_response(self, start_datetime, response, audio_format="wav"):
        result = super()._parse_completion_response(
            start_datetime, response, audio_format
        )
        from market_scout.agentscope_runtime.model_accounting import cache_usage

        result.metadata["cache_usage"] = cache_usage(response.usage.model_dump(exclude_none=True) if response.usage else {})
        result.metadata.update(
            provider_finish_reason=response.choices[0].finish_reason,
            request_id=response.id,
            served_model=response.model,
        )
        self._remember_metadata(result.metadata)
        return result

    async def _parse_stream_response(self, start_datetime, response):
        metadata = {}

        async def observed():
            async for raw in response:
                metadata.update(request_id=raw.id, served_model=raw.model)
                if raw.usage is not None:
                    from market_scout.agentscope_runtime.model_accounting import (
                        cache_usage,
                    )


                    metadata["cache_usage"] = cache_usage(raw.usage.model_dump(exclude_none=True))
                for choice in raw.choices:
                    if choice.finish_reason is not None:
                        metadata["provider_finish_reason"] = choice.finish_reason
                current = self._call_metadata.get()
                if current is not None:
                    current.update(metadata)
                yield raw

        class ObservedStream:
            async def __aenter__(self):
                await response.__aenter__()
                self.iterator = observed()
                return self.iterator

            async def __aexit__(self, *exc):
                await self.iterator.aclose()
                return await response.__aexit__(*exc)

        async with aclosing(
            super()._parse_stream_response(start_datetime, ObservedStream())
        ) as parsed:
            async for chunk in parsed:
                chunk.metadata.update(metadata)
                yield chunk


class LiteLLMChatModel(GovernedOpenAIChatModel):
    """LiteLLM 逻辑模型使用通用 max_tokens，保留明确输出上限。"""

    retry_owner = "gateway"

    async def _call_api(
        self, model_name, messages, tools=None, tool_choice=None, **kwargs
    ):
        local = copy(self)
        limit = kwargs.pop(
            "max_tokens",
            kwargs.pop("max_completion_tokens", self.parameters.max_tokens),
        )
        local.parameters = self.parameters.model_copy(update={"max_tokens": None})
        if limit is not None:
            kwargs["max_tokens"] = limit
        return self._track_stream(
            await OpenAIChatModel._call_api(
                local, model_name, messages, tools, tool_choice, **kwargs
            )
        )
