"""Configuration management for the Open Deep Research system."""

from market_scout.platform.runtime import environment as config_environment

import hashlib
import json
import os
import uuid
from enum import Enum
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from market_scout.config_types import RuntimeConfig
from market_scout.quality.policy import (
    QualityEvaluationRigor,
    get_quality_rigor_policy,
    rigor_from_legacy_min_score,
)

# v21 pins report time authorization, delivery-driven closing and owned tool
# assessment. Existing v20 and older runs retain their original contracts.
RUN_CONFIG_SCHEMA_VERSION = 32
# Oldest frozen run contract still resumable. Older schemas changed the
# contract in ways that cannot be reconstructed from the persisted manifest.
RUN_CONFIG_MIN_RESUMABLE_SCHEMA_VERSION = 7
QUALITY_POLICY_VERSION = "quality-gate-v6"
RUN_CONFIG_FROZEN_FIELDS = (
    "model_backend",
    "litellm_policy_revision",
    "model_catalog_snapshot",
    "max_structured_output_retries",
    "model_transport_max_attempts",
    "model_circuit_breaker_enabled",
    "model_circuit_failure_threshold",
    "model_circuit_failure_window_seconds",
    "model_circuit_open_cooldown_seconds",
    "model_circuit_max_cooldown_seconds",
    "model_circuit_slow_ratio_threshold",
    "model_circuit_slow_min_samples",
    "model_first_packet_probe",
    "model_first_packet_timeout_seconds",
    "model_slow_first_packet_threshold_seconds",
    "context_recovery_max_attempts",
    "output_token_escalation_enabled",
    "output_continuation_max_attempts",
    "model_fallbacks",
    "model_context_window_overrides",
    "model_max_output_tokens_overrides",
    "unknown_model_context_window_tokens",
    "run_deadline_seconds",
    "max_run_model_calls",
    "max_run_tool_calls",
    "max_run_input_tokens",
    "max_run_output_tokens",
    "max_run_cost_micro_usd",
    "max_concurrent_tool_calls",
    "max_tool_batch_size",
    "gateway_tool_model_max_concurrency",
    "model_call_timeout_seconds",
    "tool_call_timeout_seconds",
    "research_tool_call_timeout_seconds",
    "hook_timeout_seconds",
    "max_concurrent_research_units",
    "search_api",
    "search_providers",
    "search_max_concurrency",
    "openai_search_model",
    "anthropic_search_model",
    "web_pipeline_shadow_sample_rate",
    "web_shadow_fetch_top_k",
    "web_shadow_timeout_seconds",
    "fetch_backend_order",
    "external_extract_backends",
    "browser_render_fallback_enabled",
    "browser_mcp_enabled",
    "fetch_top_k",
    "search_candidate_limit",
    "max_fetches_per_researcher",
    "max_fetches_per_run",
    "fetch_global_concurrency",
    "fetch_per_host_concurrency",
    "html_max_bytes",
    "pdf_max_bytes",
    "pdf_max_pages",
    "respect_robots_txt",
    "web_min_source_authority",
    "max_researcher_iterations",
    "max_react_tool_calls",
    "approval_pending_turn_allowance",
    "summarization_model",
    "summarization_model_max_tokens",
    "research_model",
    "supervisor_model",
    "research_model_max_tokens",
    "compression_model",
    "compression_model_max_tokens",
    "final_report_model",
    "final_report_model_max_tokens",
    "report_section_concurrency",
    "web_pipeline_mode",
    "web_rerank_model",
    "knowledge_rerank_model",
    "knowledge_answer_model",
    "web_evidence_model",
    "message_summary_model",
    "message_summary_model_max_tokens",
    "quality_evaluation_enabled",
    "quality_evaluation_model",
    "quality_evaluation_model_max_tokens",
    "quality_evaluation_temperature",
    "quality_evaluation_base_url",
    "quality_evaluation_fail_open",
    "quality_evaluation_rigor",
    "quality_evaluation_min_sources",
    "quality_evaluation_max_input_chars",
    "report_review_enabled",
    "report_review_model",
    "report_review_model_max_tokens",
    "report_review_temperature",
    "report_review_max_input_chars",
    "report_review_max_revisions",
    "report_review_fail_open",
    "quality_risk_mode",
    "quality_caveat_admission_enabled",
    "quality_gap_recovery_max_attempts",
    "egress_classifier_model",
    "egress_classifier_stages",
    "egress_classifier_timeout_seconds",
    "egress_classifier_max_calls_per_run",
    "egress_classifier_max_consecutive_failures",
    "sandbox_enabled",
    "enable_async_research",
    "async_research_mode",
    "team_execution_mode",
    "sandbox_profile_id",
    "sandbox_policy_digest",
    "sandbox_runtime_digest",
    "sandbox_egress_approval_mode",
    "sandbox_egress_pending_wait_seconds",
    "gateway_protocol_version",
    "task_timeout_seconds",
    "token_usage_accounting_enabled",
    "token_usage_estimation_enabled",
    "model_costs_per_million",
)
_MODEL_CIRCUIT_FROZEN_FIELDS = {
    "model_circuit_breaker_enabled",
    "model_circuit_failure_threshold",
    "model_circuit_failure_window_seconds",
    "model_circuit_open_cooldown_seconds",
    "model_circuit_max_cooldown_seconds",
    "model_circuit_slow_ratio_threshold",
    "model_circuit_slow_min_samples",
    "model_first_packet_probe",
    "model_first_packet_timeout_seconds",
    "model_slow_first_packet_threshold_seconds",
}
_TOKEN_USAGE_V6_FROZEN_FIELDS = {
    "token_usage_accounting_enabled",
    "token_usage_estimation_enabled",
    "model_costs_per_million",
}
# Fields frozen from schema v8 (LiteLLM backend contract) or v9 onward that a
# genuine v7 manifest never persisted; kept explicit so a v7 resume verifies
# exactly the contract it froze.
_V8_ONWARD_FROZEN_FIELDS = {
    "model_backend",
    "litellm_policy_revision",
    "model_catalog_snapshot",
    "supervisor_model",
    "quality_evaluation_temperature",
    "gateway_tool_model_max_concurrency",
}
# Fields frozen from schema v10 (egress auto-mode contract) onward that a
# genuine v7-v9 manifest never persisted.
_V10_ONWARD_FROZEN_FIELDS = {
    "egress_classifier_model",
    "egress_classifier_stages",
    "egress_classifier_timeout_seconds",
    "egress_classifier_max_calls_per_run",
    "egress_classifier_max_consecutive_failures",
    "sandbox_egress_approval_mode",
}
# Fields introduced by the final-report Reviewer/Revisor contract.  A v10
# manifest never persisted these values, so they must not participate in its
# resume fingerprint; resumed v10 runs receive the current field defaults.
_V11_ONWARD_FROZEN_FIELDS = {
    "report_review_enabled",
    "report_review_model",
    "report_review_model_max_tokens",
    "report_review_temperature",
    "report_review_max_input_chars",
    "report_review_max_revisions",
    "report_review_fail_open",
}
_V12_ONWARD_FROZEN_FIELDS = {
    "approval_pending_turn_allowance",
    "sandbox_egress_pending_wait_seconds",
}
_V13_ONWARD_FROZEN_FIELDS = {"report_section_concurrency"}
_V14_ONWARD_FROZEN_FIELDS = {"async_research_mode", "team_execution_mode"}
_V15_ONWARD_FROZEN_FIELDS = {"knowledge_rerank_model", "knowledge_answer_model"}
_V16_ONWARD_FROZEN_FIELDS = {
    "search_providers", "search_max_concurrency", "openai_search_model",
    "anthropic_search_model", "web_pipeline_shadow_sample_rate",
    "web_shadow_fetch_top_k", "web_shadow_timeout_seconds", "fetch_backend_order",
    "external_extract_backends", "browser_render_fallback_enabled", "browser_mcp_enabled", "fetch_top_k",
    "search_candidate_limit", "max_fetches_per_researcher", "max_fetches_per_run",
    "fetch_global_concurrency", "fetch_per_host_concurrency", "html_max_bytes",
    "pdf_max_bytes", "pdf_max_pages", "respect_robots_txt", "web_min_source_authority",
}
_V17_ONWARD_FROZEN_FIELDS = {
    "research_efficiency_mode", "max_supplement_rounds", "max_no_progress_rounds",
    "research_context_target_tokens", "handoff_context_target_tokens",
}
RUN_CONFIG_FROZEN_FIELDS_V16 = RUN_CONFIG_FROZEN_FIELDS
RUN_CONFIG_FROZEN_FIELDS_V17 = (*RUN_CONFIG_FROZEN_FIELDS, *sorted(_V17_ONWARD_FROZEN_FIELDS))
RUN_CONFIG_FROZEN_FIELDS = (*RUN_CONFIG_FROZEN_FIELDS_V17, "report_time_reserve_ratio")
RUN_CONFIG_FROZEN_FIELDS_V21 = RUN_CONFIG_FROZEN_FIELDS
RUN_CONFIG_FROZEN_FIELDS_V30 = (*RUN_CONFIG_FROZEN_FIELDS_V21, "research_execution_strategy", "skills")
RUN_CONFIG_FROZEN_FIELDS = (*RUN_CONFIG_FROZEN_FIELDS_V30, "context_compression_strategy")
RUN_CONFIG_FROZEN_FIELDS_V15 = tuple(
    name for name in RUN_CONFIG_FROZEN_FIELDS_V16 if name not in _V16_ONWARD_FROZEN_FIELDS
)
RUN_CONFIG_FROZEN_FIELDS_V14 = tuple(
    name for name in RUN_CONFIG_FROZEN_FIELDS_V15 if name not in _V15_ONWARD_FROZEN_FIELDS
)
RUN_CONFIG_FROZEN_FIELDS_V13 = tuple(
    name for name in RUN_CONFIG_FROZEN_FIELDS_V14 if name not in _V14_ONWARD_FROZEN_FIELDS
)
RUN_CONFIG_FROZEN_FIELDS_V12 = tuple(
    name for name in RUN_CONFIG_FROZEN_FIELDS_V13 if name not in _V13_ONWARD_FROZEN_FIELDS
)
RUN_CONFIG_FROZEN_FIELDS_V7 = tuple(
    field_name
    for field_name in RUN_CONFIG_FROZEN_FIELDS_V12
    if field_name
    not in _V8_ONWARD_FROZEN_FIELDS
    | _V10_ONWARD_FROZEN_FIELDS
    | _V11_ONWARD_FROZEN_FIELDS
    | _V12_ONWARD_FROZEN_FIELDS
)
RUN_CONFIG_FROZEN_FIELDS_V9 = tuple(
    field_name
    for field_name in RUN_CONFIG_FROZEN_FIELDS_V12
    if field_name
    not in _V10_ONWARD_FROZEN_FIELDS
    | _V11_ONWARD_FROZEN_FIELDS
    | _V12_ONWARD_FROZEN_FIELDS
)
RUN_CONFIG_FROZEN_FIELDS_V10 = tuple(
    field_name
    for field_name in RUN_CONFIG_FROZEN_FIELDS_V12
    if field_name not in _V11_ONWARD_FROZEN_FIELDS | _V12_ONWARD_FROZEN_FIELDS
)
RUN_CONFIG_FROZEN_FIELDS_V11 = tuple(
    field_name
    for field_name in RUN_CONFIG_FROZEN_FIELDS_V12
    if field_name not in _V12_ONWARD_FROZEN_FIELDS
)
RUN_CONFIG_FROZEN_FIELDS_V6 = tuple(
    field_name
    for field_name in RUN_CONFIG_FROZEN_FIELDS_V7
    if field_name
    not in {
        "sandbox_profile_id",
        "sandbox_enabled",
        "enable_async_research",
        "async_research_mode",
        "team_execution_mode",
        "sandbox_policy_digest",
        "sandbox_runtime_digest",
        "gateway_protocol_version",
    }
) + ("sandbox_network_mode", "sandbox_timeout_seconds")
RUN_CONFIG_FROZEN_FIELDS_V5 = tuple(
    field_name
    for field_name in RUN_CONFIG_FROZEN_FIELDS_V6
    if field_name not in _TOKEN_USAGE_V6_FROZEN_FIELDS
)
RUN_CONFIG_FROZEN_FIELDS_V4 = tuple(
    field_name
    for field_name in RUN_CONFIG_FROZEN_FIELDS_V5
    if field_name not in _MODEL_CIRCUIT_FROZEN_FIELDS
)
_QUALITY_V4_FROZEN_FIELDS = {
    "quality_risk_mode",
    "quality_caveat_admission_enabled",
    "quality_gap_recovery_max_attempts",
}
RUN_CONFIG_FROZEN_FIELDS_V3 = tuple(
    field_name
    for field_name in RUN_CONFIG_FROZEN_FIELDS_V4
    if field_name not in _QUALITY_V4_FROZEN_FIELDS
)
_MODEL_RECOVERY_FROZEN_FIELDS = {
    "output_token_escalation_enabled",
    "output_continuation_max_attempts",
    "model_fallbacks",
    "model_context_window_overrides",
    "model_max_output_tokens_overrides",
    "unknown_model_context_window_tokens",
} | _MODEL_CIRCUIT_FROZEN_FIELDS
RUN_CONFIG_FROZEN_FIELDS_V2 = tuple(
    field_name
    for field_name in RUN_CONFIG_FROZEN_FIELDS_V3
    if field_name not in _MODEL_RECOVERY_FROZEN_FIELDS
)
RUN_CONFIG_FROZEN_FIELDS_V1 = tuple(
    "quality_evaluation_min_score"
    if field_name == "quality_evaluation_rigor"
    else field_name
    for field_name in RUN_CONFIG_FROZEN_FIELDS_V2
)


class SearchAPI(Enum):
    """Enumeration of available search API providers."""
    
    ANTHROPIC = "anthropic"
    OPENAI = "openai"
    TAVILY = "tavily"
    BING = "bing"
    BRAVE = "brave"
    DEEPSEEK = "deepseek"
    NONE = "none"


def _resolve_quality_rigor(
    config: RuntimeConfig,
    *,
    prefer_configurable: bool = False,
) -> tuple[QualityEvaluationRigor, dict[str, Any] | None]:
    """Resolve the new rigor option and migrate the removed score option."""
    configurable = config.get("configurable", {})
    metadata = config.get("metadata", {})
    frozen = metadata.get("runtime_config_frozen") is True
    configured_rigor = configurable.get("quality_evaluation_rigor")
    configured_legacy = configurable.get("quality_evaluation_min_score")

    from market_scout.platform.runtime import enabled as platform_configuration_enabled
    if frozen or prefer_configurable or platform_configuration_enabled():
        explicit_rigor = configured_rigor
        legacy_score = configured_legacy
    else:
        explicit_rigor = config_environment.get(
            "QUALITY_EVALUATION_RIGOR", configured_rigor
        )
        legacy_score = config_environment.get(
            "QUALITY_EVALUATION_MIN_SCORE", configured_legacy
        )

    if explicit_rigor is not None and str(explicit_rigor).strip():
        rigor = (
            explicit_rigor
            if isinstance(explicit_rigor, QualityEvaluationRigor)
            else QualityEvaluationRigor(str(explicit_rigor).strip().lower())
        )
        warning = (
            {
                "code": "legacy_quality_min_score_ignored",
                "resolved_rigor": rigor.value,
            }
            if legacy_score is not None and str(legacy_score).strip()
            else None
        )
        return rigor, warning
    if legacy_score is not None and str(legacy_score).strip():
        rigor = rigor_from_legacy_min_score(legacy_score)
        return rigor, {
            "code": "legacy_quality_min_score_mapped",
            "resolved_rigor": rigor.value,
        }
    return QualityEvaluationRigor.BALANCED, None


def get_model_compatibility_kwargs(model_name: str) -> dict[str, Any]:
    """Compatibility shim for the shared model-resolution layer."""
    from market_scout.models.resolution import (
        resolve_compatibility_kwargs,
    )

    return resolve_compatibility_kwargs(model_name)

class MCPConfig(BaseModel):
    """Configuration for Model Context Protocol (MCP) servers."""
    
    url: Optional[str] = Field(
        default=None,
        optional=True,
    )
    """The URL of the MCP server"""
    tools: Optional[List[str]] = Field(
        default=None,
        optional=True,
    )
    """The tools to make available to the LLM"""
    auth_required: Optional[bool] = Field(
        default=False,
        optional=True,
    )
    """Whether the MCP server requires authentication"""
    tool_effects: Dict[str, Literal[
        "read_only",
        "sensitive_read",
        "external_write",
        "local_write",
        "destructive",
    ]] = Field(default_factory=dict)
    """Explicit side-effect classification for every exposed MCP tool."""


class BrowserMCPConfig(BaseModel):
    """Configuration for browser-level MCP exploration tools."""

    transport: Literal["stdio", "streamable_http", "sse", "websocket"] = Field(
        default="stdio",
        optional=True,
    )
    """MCP transport used by the browser server."""
    url: Optional[str] = Field(
        default=None,
        optional=True,
    )
    """Exact MCP endpoint URL for HTTP/SSE/WebSocket transports."""
    command: Optional[str] = Field(
        default="npx",
        optional=True,
    )
    """Executable used for stdio transport."""
    args: Optional[List[str]] = Field(
        default_factory=lambda: ["@playwright/mcp@latest"],
        optional=True,
    )
    """Command arguments used for stdio transport."""
    env: Optional[Dict[str, str]] = Field(
        default=None,
        optional=True,
    )
    """Optional environment variables for stdio transport."""
    tools: Optional[List[str]] = Field(
        default=None,
        optional=True,
    )
    """Required browser tool allowlist. None exposes no browser tools."""
    tool_effects: Dict[str, Literal[
        "read_only",
        "sensitive_read",
        "external_write",
        "local_write",
        "destructive",
    ]] = Field(default_factory=dict)
    """Explicit side-effect classification for every exposed browser tool."""

class Configuration(BaseModel):
    """Main configuration class for the Deep Research agent."""
    
    # General Configuration
    max_structured_output_retries: int = Field(
        default=3,
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 3,
                "min": 1,
                "max": 10,
                "description": "Maximum number of retries for structured output calls from models"
            }
        }
    )
    model_transport_max_attempts: int = Field(
        default=3,
        ge=1,
        le=10,
        description="Maximum attempts for retryable model transport failures.",
    )
    model_circuit_breaker_enabled: bool = Field(
        default=True,
        description="Enable process-local model circuits and first-packet probing.",
    )
    model_circuit_failure_threshold: int = Field(default=5, ge=1)
    model_circuit_failure_window_seconds: float = Field(default=300, gt=0)
    model_circuit_open_cooldown_seconds: float = Field(default=60, gt=0)
    model_circuit_max_cooldown_seconds: float = Field(default=600, gt=0)
    model_circuit_slow_ratio_threshold: float = Field(
        default=0.5,
        gt=0,
        le=1,
    )
    model_circuit_slow_min_samples: int = Field(default=4, ge=1)
    model_first_packet_probe: Literal["off", "shadow", "enforced"] = "shadow"
    model_first_packet_timeout_seconds: float = Field(default=15, gt=0)
    model_slow_first_packet_threshold_seconds: float = Field(default=8, gt=0)
    context_recovery_max_attempts: int = Field(
        default=3,
        ge=1,
        le=10,
        description="Maximum reactive context recovery attempts per model stage.",
    )
    output_token_escalation_enabled: bool = Field(
        default=True,
        description=(
            "Allow one bounded max-output-token escalation before continuation."
        ),
    )
    output_continuation_max_attempts: int = Field(
        default=3,
        ge=0,
        le=10,
        description="Maximum continuation requests after a truncated response.",
    )
    model_fallbacks: dict[str, list[str]] = Field(
        default_factory=dict,
        description=(
            "Optional frozen model fallback chains keyed by model role. "
            "An empty object disables fallback."
        ),
    )
    model_context_window_overrides: dict[str, int] = Field(
        default_factory=dict,
        description="Explicit context-window overrides keyed by model id.",
    )
    model_max_output_tokens_overrides: dict[str, int] = Field(
        default_factory=dict,
        description="Explicit maximum output-token overrides keyed by model id.",
    )
    unknown_model_context_window_tokens: int = Field(
        default=32_768,
        ge=4_096,
        description=(
            "Conservative context window used when a model has no known profile."
        ),
    )
    run_deadline_seconds: Optional[int] = Field(
        default=None,
        ge=1,
        description="Optional wall-clock deadline for one complete research run.",
    )
    research_efficiency_mode: Literal["baseline", "bounded"] = Field(default="bounded", description="新运行默认启用有界补证与运行内复用；baseline 仅用于对照验收。")
    max_supplement_rounds: int = Field(default=2, ge=0, le=10, description="每项需求在初次研究后最多补证的轮数，默认 2；达到上限后保留已准入结论和缺口。")
    max_no_progress_rounds: int = Field(default=2, ge=1, le=10, description="连续无新增证据或检查范围的轮数上限，默认 2；跨任务与恢复累计。")
    context_compression_strategy: Literal["rolling_v1", "segmented_v2"] = Field(
        default="rolling_v1", description="新研究的上下文策略，默认 rolling_v1。segmented_v2 使用原文归档和独立分段摘要，创建后冻结。"
    )
    research_context_target_tokens: int = Field(default=24_000, ge=1024, description="研究上下文目标 Token 数，默认 24000；提前触发原生压缩，保留任务约束和证据引用。")
    handoff_context_target_tokens: int = Field(default=8_000, ge=1024, description="交接压缩的输入目标 Token 数，默认 8000；完整证据仍独立保留。")
    max_run_model_calls: Optional[int] = Field(default=None, ge=1)
    max_run_tool_calls: Optional[int] = Field(default=None, ge=1)
    max_run_input_tokens: Optional[int] = Field(default=None, ge=1)
    max_run_output_tokens: Optional[int] = Field(default=None, ge=1)
    max_run_cost_micro_usd: Optional[int] = Field(default=None, ge=1)
    max_concurrent_tool_calls: int = Field(default=8, ge=1, le=128)
    max_tool_batch_size: int = Field(default=32, ge=1, le=512)
    gateway_tool_model_max_concurrency: int = Field(
        default=4,
        ge=1,
        le=64,
        description=(
            "Process-wide concurrency limit per model for Gateway tool-side "
            "summarization, reranking, and evidence extraction calls."
        ),
    )
    model_call_timeout_seconds: float = Field(default=180, gt=0)
    report_time_reserve_ratio: float = Field(default=0.3, gt=0, le=1,
        description="报告阶段预留时间占运行总时限的比例；默认 0.3，上限仍受模型调用时间上界约束。")
    tool_call_timeout_seconds: float = Field(default=120, gt=0)
    research_tool_call_timeout_seconds: float = Field(
        default=300,
        gt=0,
        description=(
            "Timeout for researcher tools that may include search, fetching, reranking, "
            "and evidence extraction."
        ),
    )
    hook_timeout_seconds: float = Field(default=120, gt=0)
    allow_clarification: bool = Field(
        default=True,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": True,
                "description": "Whether to allow the researcher to ask the user clarifying questions before starting research"
            }
        }
    )
    # Observability / Operations
    token_usage_accounting_enabled: bool = Field(
        default=True,
        description=(
            "Persist content-free token accounting records independently of the "
            "observability master switch."
        ),
    )
    token_usage_estimation_enabled: bool = Field(
        default=True,
        description=(
            "Estimate input/output tokens only when a successful provider response "
            "does not include usage metadata."
        ),
    )
    observability_enabled: bool = Field(
        default=True,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": True,
                "description": "Master switch for SQLite, Langfuse, and Prometheus observability.",
            }
        },
    )
    sqlite_observability_enabled: bool = Field(
        default=True,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": True,
                "description": "Keep the local SQLite trace store as a development/failover backend.",
            }
        },
    )
    trace_store_path: str = Field(
        default=".runs/traces.sqlite3",
        metadata={
            "x_oap_ui_config": {
                "type": "text",
                "default": ".runs/traces.sqlite3",
                "description": "SQLite path used for run/span/usage observability data.",
            }
        },
    )
    trace_payload_mode: Literal["none", "preview", "full"] = Field(
        default="preview",
        metadata={
            "x_oap_ui_config": {
                "type": "select",
                "default": "preview",
                "description": "How much prompt/output payload to persist in trace spans.",
                "options": [
                    {"label": "None", "value": "none"},
                    {"label": "Preview", "value": "preview"},
                    {"label": "Full", "value": "full"},
                ],
            }
        },
    )
    trace_preview_chars: int = Field(
        default=2000,
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 2000,
                "description": "Maximum characters stored for trace payload previews.",
            }
        },
    )
    trace_redaction_enabled: bool = Field(
        default=True,
        description="Redact common credentials and bearer tokens from trace payloads.",
    )
    model_costs_per_million: Dict[str, Dict[str, float]] = Field(
        default_factory=dict,
        description=(
            "Optional per-model USD rates per million tokens. Supported keys are "
            "input, output, cached_input, cache_creation_input, and reasoning."
        ),
    )
    langfuse_enabled: bool = Field(
        default=False,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": False,
                "description": "Mirror TraceRecorder runs/spans to Langfuse.",
            }
        },
    )
    langfuse_public_key: Optional[str] = Field(default=None)
    langfuse_secret_key: Optional[str] = Field(default=None)
    langfuse_base_url: str = Field(default="https://cloud.langfuse.com")
    langfuse_environment: str = Field(default="development")
    langfuse_release: Optional[str] = Field(default=None)
    langfuse_sample_rate: float = Field(default=1.0, ge=0.0, le=1.0)
    langfuse_flush_on_run_end: bool = Field(
        default=False,
        description="Synchronously flush Langfuse after every run (useful for short-lived jobs).",
    )
    langfuse_langchain_callback_enabled: bool = Field(
        default=False,
        description=(
            "Attach Langfuse's LangChain CallbackHandler to model calls as supplemental "
            "instrumentation. Disabled by default because TraceRecorder already records generations."
        ),
    )
    otel_enabled: bool = Field(
        default=False,
        description="Export content-free TraceRecorder spans through OTLP/HTTP.",
    )
    otel_service_name: str = Field(default="marketscout-api", min_length=1)
    otel_exporter_otlp_endpoint: Optional[str] = Field(default=None)
    prometheus_enabled: bool = Field(
        default=False,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": False,
                "description": "Publish low-cardinality aggregate metrics for Prometheus/Grafana.",
            }
        },
    )
    prometheus_metrics_path: str = Field(default="/metrics")
    prometheus_namespace: str = Field(default="open_deep_research")
    helicone_enabled: bool = Field(
        default=False,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": False,
                "description": "Enable optional Helicone headers/base URL enrichment for LLM calls.",
            }
        },
    )
    helicone_api_key: Optional[str] = Field(
        default=None,
        metadata={
            "x_oap_ui_config": {
                "type": "text",
                "default": "",
                "description": "Helicone API key used when helicone_enabled is true.",
            }
        },
    )
    helicone_base_url: Optional[str] = Field(
        default=None,
        metadata={
            "x_oap_ui_config": {
                "type": "text",
                "default": "",
                "description": "Optional Helicone provider gateway base URL.",
            }
        },
    )
    helicone_headers_enabled: bool = Field(
        default=True,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": True,
                "description": "Attach Helicone session/property headers to model configs.",
            }
        },
    )
    max_concurrent_research_units: int = Field(
        default=5,
        metadata={
            "x_oap_ui_config": {
                "type": "slider",
                "default": 5,
                "min": 1,
                "max": 20,
                "step": 1,
                "description": "Maximum number of research units to run concurrently. This will allow the researcher to use multiple sub-agents to conduct research. Note: with more concurrency, you may run into rate limits."
            }
        }
    )
    # Research Configuration
    search_api: SearchAPI = Field(
        default=SearchAPI.TAVILY,
        metadata={
            "x_oap_ui_config": {
                "type": "select",
                "default": "tavily",
                "description": "Search API to use for research. NOTE: Make sure your Researcher Model supports the selected search API.",
                "options": [
                    {"label": "Tavily", "value": SearchAPI.TAVILY.value},
                    {"label": "OpenAI Native Web Search", "value": SearchAPI.OPENAI.value},
                    {"label": "Anthropic Native Web Search", "value": SearchAPI.ANTHROPIC.value},
                    {"label": "Bing", "value": SearchAPI.BING.value},
                    {"label": "Brave", "value": SearchAPI.BRAVE.value},
                    {"label": "DeepSeek", "value": SearchAPI.DEEPSEEK.value},
                    {"label": "None", "value": SearchAPI.NONE.value}
                ]
            }
        }
    )
    search_providers: list[SearchAPI] | None = Field(
        default=None,
        description="并行搜索提供商；未填写沿用 search_api，空列表关闭提供商搜索。",
    )
    search_max_concurrency: int = Field(default=4, ge=1, le=16)
    openai_search_model: str | None = Field(
        default=None, description="OpenAI 搜索模型；为空时仅继承同提供商的研究模型。",
    )
    anthropic_search_model: str | None = Field(
        default=None, description="Anthropic 搜索模型；为空时仅继承同提供商的研究模型。",
    )

    @field_validator("search_providers", "fetch_backend_order", "external_extract_backends", mode="before")
    @classmethod
    def parse_web_lists(cls, value):
        """Accept JSON arrays from environment variables as well as API lists."""
        if isinstance(value, str):
            return json.loads(value) if value.strip() else None
        return value

    @field_validator("search_providers")
    @classmethod
    def validate_search_providers(cls, values):
        """Require explicit providers; an empty list disables discovery."""
        if values is None:
            return None
        if SearchAPI.NONE in values:
            raise ValueError("search_providers uses [] to disable search; 'none' is not a provider")
        return list(dict.fromkeys(values))

    @property
    def resolved_search_providers(self) -> list[SearchAPI]:
        """Resolve the explicit list, preserving the legacy single-provider setting."""
        if self.search_providers is not None:
            return list(self.search_providers)
        return [] if self.search_api is SearchAPI.NONE else [self.search_api]

    def search_model(self, provider: str) -> str:
        """Resolve an independently configured, provider-matching search model."""
        explicit = getattr(self, f"{provider}_search_model")
        if explicit:
            return explicit
        model = self.research_model
        if not model or not model.startswith(f"{provider}:"):
            raise ValueError(f"{provider}_search_model_required")
        return model

    max_researcher_iterations: int = Field(
        default=6,
        metadata={
            "x_oap_ui_config": {
                "type": "slider",
                "default": 6,
                "min": 1,
                "max": 10,
                "step": 1,
                "description": "Maximum number of research iterations for the Research Supervisor. This is the number of times the Research Supervisor will reflect on the research and ask follow-up questions."
            }
        }
    )
    max_react_tool_calls: int = Field(
        default=10,
        metadata={
            "x_oap_ui_config": {
                "type": "slider",
                "default": 10,
                "min": 1,
                "max": 30,
                "step": 1,
                "description": "Maximum number of tool calling iterations to make in a single researcher step."
            }
        }
    )
    # Human-in-the-loop collaboration
    enable_human_in_loop: bool = Field(
        default=False,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": False,
                "description": "Enable human approval and feedback checkpoints during research runs.",
            }
        },
    )
    hitl_require_plan_approval: bool = Field(
        default=True,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": True,
                "description": "Pause after drafting a research plan until the user approves, revises, or cancels.",
            }
        },
    )
    hitl_require_outline_approval: bool = Field(
        default=True,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": True,
                "description": "Pause before final report generation until the user approves, revises, or cancels the outline.",
            }
        },
    )
    hitl_max_plan_revisions: int = Field(
        default=3,
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 3,
                "min": 0,
                "max": 10,
                "description": "Maximum number of user-requested research plan revisions before failing the run.",
            }
        },
    )
    hitl_feedback_mode: Literal["safe_points", "task_queue"] = Field(
        default="safe_points",
        metadata={
            "x_oap_ui_config": {
                "type": "select",
                "default": "safe_points",
                "description": "How mid-run feedback is applied: at supervisor safe points or queued to running research tasks when possible.",
                "options": [
                    {"label": "Safe points", "value": "safe_points"},
                    {"label": "Task queue", "value": "task_queue"},
                ],
            }
        },
    )

    # Model Configuration
    model_backend: Literal["legacy", "litellm"] = Field(
        default="legacy",
        description=(
            "Frozen model access backend. Deployments set MODEL_BACKEND=litellm for "
            "new runs; legacy is retained only for recovery of existing manifests."
        ),
    )
    litellm_policy_revision: str = Field(
        default="v1",
        description="Immutable Git-managed LiteLLM routing policy revision.",
    )
    model_catalog_snapshot: Dict[str, Dict[str, Any]] = Field(
        default_factory=dict,
        description="Frozen /model/info capability and limit projection for this Run.",
    )
    summarization_model: str = Field(
        default="openai:gpt-4.1-mini",
        metadata={
            "x_oap_ui_config": {
                "type": "text",
                "default": "openai:gpt-4.1-mini",
                "description": "Model for summarizing research results from Tavily search results"
            }
        }
    )
    summarization_model_max_tokens: int = Field(
        default=8192,
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 8192,
                "description": "Maximum output tokens for summarization model"
            }
        }
    )
    max_content_length: int = Field(
        default=50000,
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 50000,
                "min": 1000,
                "max": 200000,
                "description": "Maximum character length for webpage content before summarization"
            }
        }
    )
    research_model: str = Field(
        default="openai:gpt-4.1",
        metadata={
            "x_oap_ui_config": {
                "type": "text",
                "default": "openai:gpt-4.1",
                "description": "Model for conducting research. NOTE: Make sure your Researcher Model supports the selected search API."
            }
        }
    )
    supervisor_model: Optional[str] = Field(
        default=None,
        description="LiteLLM supervisor model group; defaults to research_model.",
    )
    research_model_max_tokens: int = Field(
        default=10000,
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 10000,
                "description": "Maximum output tokens for research model"
            }
        }
    )
    compression_model: str = Field(
        default="openai:gpt-4.1",
        metadata={
            "x_oap_ui_config": {
                "type": "text",
                "default": "openai:gpt-4.1",
                "description": "Model for compressing research findings from sub-agents. NOTE: Make sure your Compression Model supports the selected search API."
            }
        }
    )
    compression_model_max_tokens: int = Field(
        default=8192,
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 8192,
                "description": "Maximum output tokens for compression model"
            }
        }
    )
    final_report_model: str = Field(
        default="openai:gpt-4.1",
        metadata={
            "x_oap_ui_config": {
                "type": "text",
                "default": "openai:gpt-4.1",
                "description": "Model for writing the final report from all research findings"
            }
        }
    )
    final_report_model_max_tokens: int = Field(
        default=10000,
        metadata={
            "x-oap-ui-config": {
                "type": "number",
                "default": 10000,
                "description": "Maximum output tokens for final report model"
            }
        }
    )
    final_report_stream_enabled: bool = Field(
        default=False,
        description=(
            "Stream free-text final-report writing through the gateway with "
            "first-packet and idle timeouts instead of one whole-call timeout. "
            "Execution detail only: it never enters the frozen Run contract."
        ),
    )
    # Report Output Configuration
    report_section_concurrency: int = Field(
        default=2, ge=1, le=6,
        description="Maximum concurrent section or framing calls per report.",
    )
    report_type: str = Field(
        default="default",
        metadata={
            "x_oap_ui_config": {
                "type": "select",
                "default": "default",
                "description": "Report product form / genre. Unknown values fall back to 'default'.",
                "options": [
                    {"label": "Default (comprehensive report)", "value": "default"},
                    {"label": "Executive Summary", "value": "executive_summary"},
                    {"label": "Decision Brief", "value": "decision_brief"},
                    {"label": "FAQ", "value": "faq"},
                    {"label": "Comparison Matrix (sectioned)", "value": "comparison_matrix"},
                    {"label": "Pros & Cons (sectioned)", "value": "pros_cons"},
                    {"label": "Literature Review (sectioned)", "value": "literature_review"},
                ],
            }
        },
    )
    output_format: Optional[str] = Field(
        default=None,
        metadata={
            "x_oap_ui_config": {
                "type": "select",
                "default": None,
                "description": "Output format for the report deliverable. When unset, inherits the report type's default. Unknown values fall back to that profile default.",
                "options": [
                    {"label": "Markdown", "value": "markdown"},
                    {"label": "Structured JSON", "value": "structured_json"},
                    {"label": "Slides", "value": "slides"},
                    {"label": "One-pager", "value": "one_pager"},
                    {"label": "PDF", "value": "pdf"},
                    {"label": "Word (DOCX)", "value": "docx"},
                    {"label": "PowerPoint (PPTX)", "value": "pptx"},
                ],
            }
        },
    )
    reference_style: Optional[str] = Field(
        default=None,
        metadata={
            "x_oap_ui_config": {
                "type": "select",
                "default": None,
                "description": "Citation/reference rendering style. When unset, inherits the report type's default.",
                "options": [
                    {"label": "Numbered ([1] Title: URL)", "value": "numbered"},
                    {"label": "BibTeX-like (@misc{...})", "value": "bibtex_like"},
                ],
            }
        },
    )
    # MCP server configuration
    mcp_config: Optional[MCPConfig] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "mcp",
                "description": "MCP server configuration"
            }
        }
    )
    mcp_prompt: Optional[str] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "text",
                "description": "Any additional instructions to pass along to the Agent regarding the MCP tools that are available to it."
            }
        }
    )
    browser_mcp_enabled: bool = Field(
        default=False,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": False,
                "description": "Enable optional browser-level exploration tools via Playwright MCP.",
            }
        },
    )
    """Whether to load browser-level MCP tools for researcher agents."""
    browser_mcp_config: Optional[BrowserMCPConfig] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "object",
                "description": "Playwright MCP connection configuration. Defaults to stdio npx @playwright/mcp@latest when enabled.",
            }
        },
    )
    """Connection details for the optional Playwright MCP browser tool server."""
    browser_mcp_prompt: Optional[str] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "text",
                "description": "Additional researcher instructions for using browser MCP tools.",
            }
        },
    )
    """Additional prompt guidance for browser MCP tool usage."""
    # Agent Skills: domain context packs for research/report orchestration.
    skills: Optional[List[str]] = Field(
        default=None,
        metadata={
            "x_oap_ui_config": {
                "type": "array",
                "default": None,
                "description": "Domain skill packs to enable (e.g. medical, legal, finance). Adds curated research/report context. Unknown keys are ignored.",
                "options": [
                    {"label": "Medical", "value": "medical"},
                    {"label": "Legal", "value": "legal"},
                    {"label": "Finance", "value": "finance"},
                ],
            }
        },
    )
    """Enabled domain skill keys (context-only builtins in v1)."""
    # Tool Governance Configuration
    # Per-role tool name whitelists. None = backward compatible (all assembled tools allowed).
    supervisor_tool_whitelist: Optional[List[str]] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "array",
                "default": None,
                "description": "If set, only these tool names may be used by the supervisor (main graph). None = all assembled tools allowed."
            }
        }
    )
    """Whitelist of tool names the supervisor is permitted to call. None disables the whitelist (all assembled tools allowed)."""
    researcher_tool_whitelist: Optional[List[str]] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "array",
                "default": None,
                "description": "If set, only these tool names may be used by researchers (subgraph). None = all assembled tools allowed."
            }
        }
    )
    """Whitelist of tool names a researcher is permitted to call. None disables the whitelist (all assembled tools allowed)."""
    # Per-role origin filters. Values: "system", "search", "mcp", "provider_native". None/empty = no origin blocked.
    supervisor_blocked_origins: Optional[List[str]] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "array",
                "default": None,
                "description": "Tool origins blocked for the supervisor. Values: system, search, mcp, provider_native. None = none blocked."
            }
        }
    )
    """Tool origins the supervisor is forbidden from using (system/search/mcp/provider_native). None = no origin blocked."""
    researcher_blocked_origins: Optional[List[str]] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "array",
                "default": None,
                "description": "Tool origins blocked for researchers. Values: system, search, mcp, provider_native. None = none blocked."
            }
        }
    )
    """Tool origins a researcher is forbidden from using (system/search/mcp/provider_native). None = no origin blocked."""
    # Tool execution retry (applied on the researcher path for network-bound tools).
    max_tool_retries: int = Field(
        default=3,
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 3,
                "min": 0,
                "max": 10,
                "description": "Max retries for retryable tool errors (network/timeout/429/503) using exponential backoff. 0 = no retry. Retry assumes tool idempotency."
            }
        }
    )
    """Maximum retry attempts for retryable tool errors (network/timeout/429/503). 0 disables retry."""
    tool_retry_base_delay: float = Field(
        default=1.0,
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 1.0,
                "min": 0,
                "max": 60,
                "description": "Base delay in seconds for exponential backoff between tool retries."
            }
        }
    )
    """Base delay (seconds) for exponential backoff between tool retries."""
    tool_retry_max_delay: float = Field(
        default=30.0,
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 30.0,
                "min": 1,
                "max": 300,
                "description": "Maximum delay cap in seconds for tool retry backoff."
            }
        }
    )
    """Maximum delay cap (seconds) for tool retry backoff."""
    # Optional per-tool parameter constraints, layered on top of JSON-Schema checks.
    # Shape: {tool_name: {param_name: {minItems, maxItems, minLength, maxLength, minimum, maximum}}}
    tool_param_constraints: Optional[Dict[str, Dict[str, Dict[str, Any]]]] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "object",
                "default": None,
                "description": "Per-tool parameter constraints layered on top of schema checks. Shape: {tool_name: {param: {minItems, maxItems, minLength, maxLength, minimum, maximum}}}. None = no extra constraints."
            }
        }
    )
    """Optional per-tool parameter bounds (e.g. queries maxItems, per-query maxLength) applied after JSON-Schema validation."""
    # User-role blacklists (deny). Applied on top of agent-scope whitelists.
    # Maps a user role (from JWT app_metadata) to blocked tool names / origins.
    role_tool_blacklist: Optional[Dict[str, List[str]]] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "object",
                "default": None,
                "description": "Map of user role -> blocked tool names. Applied on top of agent-scope whitelists. None = no role-based tool blocking."
            }
        }
    )
    """Map of user role (from JWT app_metadata) to blocked tool names. None = no role-based blocking."""
    role_blocked_origins: Optional[Dict[str, List[str]]] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "object",
                "default": None,
                "description": "Map of user role -> blocked tool origins. Applied on top of agent-scope origin filters. None = no role-based origin blocking."
            }
        }
    )
    """Map of user role (from JWT app_metadata) to blocked tool origins. None = no role-based blocking."""
    # Async SubAgent Configuration
    research_execution_strategy: Literal["adaptive", "delegated"] = Field(
        default="adaptive", description="研究策略：adaptive 由主 Agent 直接研究并按需委派；delegated 使用原有 Supervisor 委派流程。仅影响新运行。",
    )
    async_research_mode: Literal["collaborator", "teams"] = "collaborator"
    team_execution_mode: Literal["direct", "plan_approval"] = "direct"
    enable_async_research: bool = Field(
        default=False,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": False,
                "description": "Enable async SubAgent research with StartResearchTask/CheckResearchTask tools instead of synchronous ConductResearch."
            }
        }
    )
    runs_dir: str = Field(
        default=".runs",
        metadata={
            "x_oap_ui_config": {
                "type": "text",
                "default": ".runs",
                "description": "Directory for run event logs, task outputs, and checkpoints."
            }
        }
    )

    @property
    def use_adaptive_research(self) -> bool:
        return self.research_execution_strategy == "adaptive" and not (
            self.enable_async_research and self.async_research_mode == "teams"
        )

    @property
    def use_durable_research_team(self) -> bool:
        return self.enable_async_research and not self.use_adaptive_research
    inflight_run_memory_retention_seconds: float = Field(
        default=600,
        ge=0,
        description="Seconds to retain a terminal run in process memory.",
    )
    max_inflight_runs_in_memory: int = Field(
        default=100,
        ge=1,
        description="Maximum in-memory run records before terminal LRU eviction.",
    )
    inflight_event_buffer_size: int = Field(
        default=200,
        ge=1,
        description="Maximum recent runtime events retained per in-memory run.",
    )
    shutdown_drain_timeout_seconds: float = Field(
        default=30,
        ge=0,
        description="Total graceful-shutdown budget for interrupting live runs.",
    )
    run_recovery_sweep_on_startup: bool = Field(
        default=True,
        description="Mark non-terminal runs with expired leases interrupted at startup.",
    )
    runs_dir_max_bytes: int = Field(
        default=0,
        ge=0,
        description=(
            "Advisory maximum size of runs_dir in bytes; zero disables quota alerts."
        ),
    )
    retention_sweep_interval_seconds: float = Field(
        default=3600,
        ge=0,
        description="Seconds between durable run retention sweeps; zero disables them.",
    )
    run_retention_days: float = Field(
        default=30,
        ge=0,
        description="Days to retain terminal run directories; zero retains forever.",
    )
    trace_retention_days: float | None = Field(
        default=None,
        ge=0,
        description="Days to retain SQLite traces; null follows run_retention_days.",
    )
    api_run_create_per_minute: int = Field(
        default=10,
        ge=0,
        description="Per-principal run creation requests allowed per minute; zero disables.",
    )
    max_concurrent_runs_per_user: int = Field(
        default=3,
        ge=0,
        description="Process-local active run cap per principal; zero disables.",
    )
    max_concurrent_sse_connections: int = Field(
        default=50,
        ge=0,
        description="Process-local concurrent SSE connection cap; zero disables.",
    )
    max_concurrent_sse_connections_per_user: int = Field(
        default=10,
        ge=0,
        description="Process-local per-user concurrent SSE connection cap; zero disables.",
    )
    max_request_body_bytes: int = Field(
        default=2 * 1024 * 1024,
        ge=1024,
        description="Maximum HTTP request body size accepted by the API.",
    )
    task_timeout_seconds: int = Field(
        default=600,
        metadata={
            "x_oap_ui_config": {
                "type": "slider",
                "default": 600,
                "min": 60,
                "max": 3600,
                "step": 60,
                "description": "Maximum seconds a single SubAgent task can run before timeout."
            }
        }
    )
    max_in_flight_tasks: int = Field(
        default=10,
        metadata={
            "x_oap_ui_config": {
                "type": "slider",
                "default": 10,
                "min": 1,
                "max": 50,
                "step": 1,
                "description": "Maximum number of concurrently running async research tasks."
            }
        }
    )
    task_checkpoint_enabled: bool = Field(
        default=True,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": True,
                "description": "Enable checkpoint-based recovery for failed/cancelled async tasks."
            }
        }
    )
    event_log_enabled: bool = Field(
        default=True,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": True,
                "description": "Enable structured JSONL event logging per run."
            }
        }
    )
    public_event_summary_max_chars: int = Field(
        default=1200,
        ge=200,
        le=10_000,
        description="Maximum characters exposed in one public findings summary.",
    )
    public_event_source_limit: int = Field(
        default=10,
        ge=0,
        le=100,
        description="Maximum source references exposed by one public event.",
    )
    sse_heartbeat_seconds: float = Field(
        default=15,
        ge=1,
        le=120,
        description="Seconds between SSE keep-alive comments.",
    )
    sse_poll_interval_ms: int = Field(
        default=250,
        ge=25,
        le=5000,
        description="Polling interval used to tail public events across workers.",
    )
    sse_waiting_timeout_seconds: float = Field(
        default=1800,
        ge=0,
        le=86400,
        description="Close waiting-state SSE streams after this many seconds without a business event; zero disables.",
    )
    task_state_backend: Literal["file", "memory"] = Field(
        default="file",
        metadata={
            "x_oap_ui_config": {
                "type": "select",
                "default": "file",
                "description": "Legacy synchronous file state or test-only memory; async research uses PostgreSQL and RocketMQ.",
                "options": [
                    {"label": "Production (async: RocketMQ)", "value": "file"},
                    {"label": "Memory", "value": "memory"},
                ],
            }
        },
    )
    web_pipeline_mode: Literal["legacy", "shadow", "enforced"] = Field(
        default="enforced",
        metadata={
            "x_oap_ui_config": {
                "type": "select",
                "default": "enforced",
                "description": "Web evidence pipeline rollout mode.",
                "options": [
                    {"label": "Legacy", "value": "legacy"},
                    {"label": "Shadow", "value": "shadow"},
                    {"label": "Enforced", "value": "enforced"},
                ],
            }
        },
    )
    web_pipeline_shadow_sample_rate: float = Field(default=0.1, ge=0.0, le=1.0)
    web_shadow_fetch_top_k: int = Field(default=2, ge=1, le=8)
    web_shadow_timeout_seconds: float = Field(default=60.0, gt=0, le=300)
    fetch_backend_order: List[str] = Field(
        default_factory=lambda: ["local", "playwright", "tavily_extract", "firecrawl"]
    )
    external_extract_backends: List[str] = Field(
        default_factory=lambda: ["tavily_extract", "firecrawl"]
    )

    @field_validator("fetch_backend_order", "external_extract_backends")
    @classmethod
    def validate_fetch_backends(cls, values, info):
        """Normalize the historical Tavily alias at the configuration boundary."""
        allowed = {"tavily_extract", "firecrawl", "deepseek"}
        if info.field_name == "fetch_backend_order":
            allowed |= {"local", "playwright"}
        normalized = ["tavily_extract" if value == "tavily" else value for value in values]
        if any(value not in allowed for value in normalized):
            raise ValueError(f"unsupported {info.field_name}")
        return list(dict.fromkeys(normalized))
    fetch_top_k: int = Field(default=5, ge=3, le=8)
    web_min_source_authority: float = Field(
        default=0.65,
        ge=0.0,
        le=1.0,
        description=(
            "Minimum authority score required before a web candidate may be fetched "
            "and promoted to report evidence."
        ),
    )
    search_candidate_limit: int = Field(default=20, ge=1, le=100)
    max_fetches_per_researcher: int = Field(default=12, ge=1, le=100)
    max_fetches_per_run: int = Field(default=40, ge=1, le=500)
    fetch_budget_followup_reserve: int | None = Field(
        default=None,
        ge=0,
        le=500,
        description=(
            "Fetch attempts held back from first-wave tasks so later waves "
            "(supplementary evidence) still find budget. None auto-derives "
            "a five-worker baseline from max_fetches_per_researcher and "
            "max_fetches_per_run, scales it with max_concurrent_research_units, "
            "and caps it at half the run budget; 0 disables the headroom."
        ),
    )
    fetch_global_concurrency: int = Field(default=4, ge=1, le=32)
    fetch_per_host_concurrency: int = Field(default=2, ge=1, le=8)
    knowledge_rerank_model: str | None = Field(default=None, description="知识检索语义重排模型；研究运行未指定时使用摘要模型。")
    knowledge_answer_model: str | None = Field(default=None, description="独立知识问答模型。")
    web_rerank_model: str = Field(default="openai:gpt-4.1-mini")
    web_evidence_model: str = Field(default="openai:gpt-4.1-mini")
    html_max_bytes: int = Field(default=2 * 1024 * 1024, ge=1024)
    pdf_max_bytes: int = Field(default=20 * 1024 * 1024, ge=1024)
    pdf_max_pages: int = Field(default=100, ge=1, le=1000)
    respect_robots_txt: bool = Field(default=True)
    browser_render_fallback_enabled: bool = Field(default=True)
    max_persistent_teammates: int = Field(default=5, ge=1, le=50)
    mailbox_poll_interval_ms: int = Field(default=500, ge=50, le=10000)
    mailbox_lock_timeout_seconds: float = Field(default=5, gt=0, le=60)
    mailbox_claim_lease_seconds: float = Field(default=30, gt=0, le=3600)
    mailbox_max_delivery_attempts: int = Field(default=5, ge=1, le=100)
    mailbox_acked_retention_seconds: int = Field(default=86400, ge=0)
    mailbox_compaction_threshold: int = Field(default=1000, ge=10)
    leader_heartbeat_seconds: float = Field(default=5, gt=0, le=300)
    leader_lease_seconds: float = Field(default=15, gt=1, le=3600)
    # Main Graph Message Summarization
    enable_message_summarization: bool = Field(
        default=False,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": False,
                "description": "Summarize long main-graph message histories and keep only recent raw messages."
            }
        }
    )
    message_summary_trigger_tokens: int = Field(
        default=24000,
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 24000,
                "description": "Approximate message-token threshold that triggers conversation summarization."
            }
        }
    )
    message_summary_keep_last: int = Field(
        default=8,
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 8,
                "description": "Number of recent raw messages to keep after summarization."
            }
        }
    )
    message_summary_model: Optional[str] = Field(
        default=None,
        metadata={
            "x_oap_ui_config": {
                "type": "text",
                "default": "",
                "description": "Optional model for conversation summarization. Defaults to summarization_model."
            }
        }
    )
    message_summary_model_max_tokens: int = Field(
        default=1024,
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 1024,
                "description": "Maximum output tokens for conversation summaries."
            }
        }
    )
    # Runtime quality gates
    quality_evaluation_enabled: bool = Field(
        default=True,
        description="Evaluate researcher tool results and subagent handoffs at runtime.",
    )
    quality_evaluation_model: str = Field(
        default="openai:qwen3.7-plus",
        description=(
            "Quality-gate model identifier. LiteLLM deployments override this "
            "with a versioned model group."
        ),
    )
    quality_evaluation_model_max_tokens: int = Field(
        default=8192, ge=256,
        description="质量评估单次结构化输出的 Token 上限；默认 8192，为逐项覆盖、证据绑定及前置条件核验保留空间。",
    )
    quality_evaluation_temperature: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=2.0,
        description=(
            "Optional sampling temperature for the runtime quality evaluator. "
            "Unset keeps the provider default; low values such as 0.1 reduce "
            "evaluation randomness and stabilize gate verdicts."
        ),
    )
    quality_evaluation_base_url: Optional[str] = Field(
        default=None,
        description=(
            "Optional provider endpoint override. DashScope Qwen falls back to its "
            "public OpenAI-compatible endpoint when this is unset."
        ),
    )
    quality_evaluation_fail_open: bool = Field(
        default=False,
        description=(
            "Continue on evaluator transport or parsing failures; deterministic "
            "evidence admission checks still apply."
        ),
    )
    quality_evaluation_rigor: QualityEvaluationRigor = Field(
        default=QualityEvaluationRigor.BALANCED,
        description=(
            "Semantic approval rigor for runtime and offline quality Judges. "
            "Safety, execution compliance, and evidence integrity remain hard gates."
        ),
        metadata={
            "x_oap_ui_config": {
                "type": "select",
                "default": "balanced",
                "options": [
                    {"label": "极宽松", "value": "very_relaxed"},
                    {"label": "宽松", "value": "relaxed"},
                    {"label": "均衡", "value": "balanced"},
                    {"label": "严格", "value": "strict"},
                    {"label": "极严格", "value": "very_strict"},
                ],
                "description": "质量审批严格程度；默认使用均衡模式。",
            }
        },
    )
    quality_evaluation_min_sources: int = Field(default=2, ge=0, le=20)
    quality_evaluation_max_input_chars: int = Field(
        default=30000,
        ge=1000,
        description=(
            "Hard character limit for the complete serialized JSON payload sent "
            "to a runtime quality evaluator. Oversized semantic fields are "
            "truncated with an explicit input_truncated marker."
        ),
    )
    # Final report product-quality review.  This contract is deliberately
    # separate from the research-material quality gate above: the reviewer
    # sees only the canonical draft plus admitted evidence and can optionally
    # ask the report writer to repair the draft before publication.
    report_review_enabled: bool = Field(
        default=True,
        description="Review and, when needed, revise the final report draft before publication.",
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": False,
                "description": "启用最终报告成品 Reviewer → Revisor 闭环。",
            }
        },
    )
    report_review_model: Optional[str] = Field(
        default=None,
        description=(
            "Model spec (provider:model) for final report review. When unset, "
            "quality_evaluation_model is used."
        ),
        metadata={
            "x_oap_ui_config": {
                "type": "text",
                "default": "",
                "description": "最终报告 Reviewer 模型；留空时复用质量评估模型。",
            }
        },
    )
    report_review_model_max_tokens: int = Field(
        default=8192,
        ge=256,
        description="Maximum structured output tokens for one final report review.",
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 8192,
                "min": 256,
                "description": "最终报告 Reviewer 单次结构化输出 Token 上限。",
            }
        },
    )
    report_review_temperature: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=2.0,
        description="Optional sampling temperature for the final report reviewer.",
    )
    report_review_max_input_chars: int = Field(
        default=40000,
        ge=1000,
        description="Hard character limit for the report reviewer input projection.",
    )
    report_review_max_revisions: int = Field(
        default=1,
        ge=0,
        le=3,
        description="Maximum bounded Revisor passes after the initial report review.",
    )
    report_review_fail_open: bool = Field(
        default=False,
        description=(
            "Publish a clearly marked degraded draft when the report reviewer "
            "is unavailable; deterministic safety checks still fail closed."
        ),
    )
    quality_risk_mode: Literal["auto", "high", "standard"] = Field(
        default="auto",
        description=(
            "Classify caveat-admission risk automatically from versioned "
            "medical/legal/finance rules, or force high/standard behavior."
        ),
    )
    quality_caveat_admission_enabled: bool = Field(
        default=True,
        description=(
            "Allow coverage-complete, non-high-risk handoffs with only soft "
            "uncertainties to enter report synthesis."
        ),
    )
    quality_gap_recovery_max_attempts: int = Field(
        default=1,
        ge=0,
        le=3,
        description=(
            "Additional bounded Researcher turns reserved for explicit "
            "quality-assessment gaps after the normal tool-call limit."
        ),
    )
    egress_classifier_model: Optional[str] = Field(
        default=None,
        description=(
            "Model spec (provider:model) for the sandbox egress approval "
            "classifier. Falls back to quality_evaluation_model when unset."
        ),
    )
    egress_classifier_stages: Literal["both", "fast", "thinking"] = Field(
        default="both",
        description=(
            "Classifier pipeline shape: both stages, fast single-word filter "
            "only, or structured thinking stage only."
        ),
    )
    egress_classifier_timeout_seconds: float = Field(
        default=30.0,
        gt=0,
        le=120.0,
        description=(
            "Per-target wall-clock budget for classifier calls; expiry "
            "fails safe to manual approval."
        ),
    )
    egress_classifier_max_calls_per_run: int = Field(
        default=200,
        ge=0,
        le=10_000,
        description=(
            "Model-call budget for the egress classifier per run; exhaustion "
            "fails safe to manual approval."
        ),
    )
    egress_classifier_max_consecutive_failures: int = Field(
        default=5,
        ge=1,
        le=50,
        description=(
            "Consecutive classifier failures before auto mode degrades to "
            "manual approval for the rest of the run."
        ),
    )
    # File-backed Query session context
    query_session_persistence_enabled: bool = Field(
        default=True,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": True,
                "description": "Persist run-scoped Query state and authoritative context artifacts under runs_dir.",
            }
        },
    )
    query_context_compaction_enabled: Optional[bool] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": True,
                "description": "Compact Lead and Supervisor histories into a durable summary plus recent raw window.",
            }
        },
    )
    query_context_trigger_ratio: float = Field(
        default=0.75,
        ge=0.1,
        le=0.95,
    )
    query_context_recent_window_ratio: float = Field(
        default=0.25,
        ge=0.05,
        le=0.75,
    )
    query_context_summary_max_tokens: int = Field(default=8000, ge=128)
    query_journal_inline_content_max_chars: int = Field(default=32768, ge=1024)
    # Prompt-injection and external-content protection. These are administrator
    # settings on the HTTP surface and are rejected when supplied by a run.
    prompt_injection_protection_enabled: bool = Field(default=True)
    external_content_fail_closed: bool = Field(default=True)
    allow_http_stdio_mcp: bool = Field(default=False)
    require_sensitive_tool_approval: bool = Field(default=True)
    max_external_content_bytes: int = Field(default=1_000_000, ge=1024)
    max_mcp_description_chars: int = Field(default=2_000, ge=64)
    max_tool_description_chars: int = Field(default=2_000, ge=64)
    max_mcp_output_chars: int = Field(default=30_000, ge=256)
    allowed_mcp_servers: list[str] = Field(default_factory=list)
    allowed_model_endpoints: list[str] = Field(default_factory=list)
    # Sandbox Policy V7. These fields are administrator owned on HTTP surfaces.
    sandbox_enabled: bool = Field(
        default=False,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": False,
                "description": "Enable fail-closed sandbox execution for async Researcher tasks."
            }
        }
    )
    sandbox_policy_path: str = Field(
        default="config/sandbox-policy.toml",
        description="Administrator-owned SandboxPolicyBundle TOML path.",
    )
    sandbox_controller_socket: str = Field(
        default="/run/marketscout/sandbox-controller.sock",
        description="Unix socket exposed by the trusted sandbox controller.",
    )
    sandbox_gateway_url: str = Field(
        default="http://sandbox-gateway:8081",
        description="Internal data-plane URL for the sandbox gateway.",
    )
    sandbox_root_signing_key: Optional[str] = Field(
        default=None,
        description="Base64 root key used to derive sandbox capability keys.",
    )
    sandbox_profile_id: str = Field(
        default="research-gateway-only",
        description="Resolved administrator profile pinned into a V7 run.",
    )
    sandbox_policy_digest: str = Field(
        default="disabled",
        description="Canonical policy digest frozen for one run.",
    )
    sandbox_runtime_digest: str = Field(
        default="disabled",
        description="Immutable runtime/profile digest frozen for one run.",
    )
    gateway_protocol_version: int = Field(
        default=2,
        ge=1,
        description="Worker/Gateway wire protocol version.",
    )
    # Run-level egress approval mode; can only narrow below the TOML baseline
    # (NetworkPolicy.unknown_target). "profile" follows the baseline.
    sandbox_egress_approval_mode: Literal["profile", "manual", "auto", "open"] = Field(
        default="profile",
        description=(
            "Run egress approval mode within the administrator baseline: "
            "profile follows the TOML unknown_target; manual asks per unknown "
            "domain; auto engages the egress classifier; open admits unknown "
            "domains. Wider-than-baseline settings fail closed to the baseline."
        ),
    )
    # A tool call that re-encounters a still-pending egress approval blocks
    # for at most this long before returning approval_required again, so the
    # wait stays inside the worker-side tool-call timeout while the affected
    # researcher turn is refunded instead of burning the react budget.
    sandbox_egress_pending_wait_seconds: float = Field(
        default=240.0,
        gt=0,
        description=(
            "Maximum blocking window for a gateway egress call attaching to a "
            "pending human approval before it returns approval_required."
        ),
    )
    # Refunded approval-pending turns still consume physical turn numbers, so
    # the engine-level max_turns ceiling needs bounded headroom above the
    # effective (refunded) react limit.
    approval_pending_turn_allowance: int = Field(
        default=20,
        ge=0,
        description=(
            "Extra physical turns allowed above max_react_tool_calls to "
            "absorb approval-pending turns that are refunded from the "
            "effective react budget."
        ),
    )
    # Mem0 Long-Term Memory Configuration
    enable_memory: bool = Field(
        default=False,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": False,
                "description": "Enable mem0 long-term memory for user preferences, domain profile, and project memory across research sessions."
            }
        }
    )
    memory_provider: Literal["platform", "oss"] = Field(
        default="platform",
        metadata={
            "x_oap_ui_config": {
                "type": "select",
                "default": "platform",
                "description": "Mem0 backend: 'platform' uses AsyncMemoryClient (cloud), 'oss' uses open-source Memory.",
                "options": [
                    {"label": "Platform (Cloud)", "value": "platform"},
                    {"label": "OSS (Open Source)", "value": "oss"},
                ]
            }
        }
    )
    memory_app_id: Optional[str] = Field(
        default=None,
        metadata={
            "x_oap_ui_config": {
                "type": "text",
                "default": "",
                "description": "Mem0 app_id for multi-tenancy. Falls back to org_id or 'default'."
            }
        }
    )
    memory_agent_id: Optional[str] = Field(
        default=None,
        metadata={
            "x_oap_ui_config": {
                "type": "text",
                "default": "",
                "description": "Mem0 agent_id. Falls back to 'deep_researcher'."
            }
        }
    )
    memory_project_id: Optional[str] = Field(
        default=None,
        metadata={
            "x_oap_ui_config": {
                "type": "text",
                "default": "",
                "description": "Mem0 project ID for scoping memories. Override with MEM0_MEMORY_PROJECT_ID env var."
            }
        }
    )
    memory_top_k: int = Field(
        default=8,
        metadata={
            "x_oap_ui_config": {
                "type": "slider",
                "default": 8,
                "min": 1,
                "max": 50,
                "step": 1,
                "description": "Maximum number of memories to recall per query."
            }
        }
    )
    memory_min_confidence: float = Field(
        default=0.75,
        metadata={
            "x_oap_ui_config": {
                "type": "slider",
                "default": 0.75,
                "min": 0.0,
                "max": 1.0,
                "step": 0.05,
                "description": "Minimum confidence threshold for extracting memory candidates."
            }
        }
    )
    memory_auto_write: bool = Field(
        default=True,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": True,
                "description": "Whether to automatically extract and write memory candidates after report generation."
            }
        }
    )
    memory_write_after_report: bool = Field(
        default=True,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": True,
                "description": "If True, memory extraction happens after the final report. If False, memory is only recalled on entry."
            }
        }
    )
    memory_fail_open: bool = Field(
        default=True,
        description=(
            "Legacy compatibility switch. Post-report memory side effects are always "
            "non-terminal so a completed report cannot be turned into a failed run."
        ),
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": True,
                "description": "Compatibility setting; post-report memory failures never fail a completed run."
            }
        }
    )
    memory_advanced_enabled: bool = Field(
        default=False,
        description="Enable schema-v2 observations, explainable reranking, reflection, profiles, and forgetting.",
    )
    memory_decay_enabled: bool = Field(
        default=True,
        description="Deployment-level desired Mem0 Platform decay state; apply it explicitly with the maintenance CLI.",
    )
    memory_legacy_recall_enabled: bool = Field(
        default=False,
        description="Also recall immutable schema-v1 memories while schema-v2 is enabled.",
    )
    memory_run_end_maintenance_enabled: bool = Field(
        default=False,
        description="Schedule full reflection/profile/forgetting maintenance after a run; daily CLI maintenance is preferred.",
    )
    memory_mutation_lock_timeout_seconds: float = Field(
        default=5.0,
        ge=0.0,
        le=30.0,
        description="Maximum wait for a concurrent per-user memory writer before skipping advisory writes.",
    )
    memory_reflection_enabled: bool = Field(default=True)
    memory_profile_enabled: bool = Field(default=True)
    memory_soft_forgetting_enabled: bool = Field(default=True)
    memory_verified_insights_enabled: bool = Field(default=True)
    memory_search_threshold: float = Field(default=0.1, ge=0.0, le=1.0)
    memory_search_rerank: bool = Field(default=True)
    memory_importance_weight: float = Field(default=0.25, ge=0.0, le=1.0)
    memory_relevance_weight: float = Field(default=0.55, ge=0.0, le=1.0)
    memory_recency_weight: float = Field(default=0.20, ge=0.0, le=1.0)
    memory_reflection_observation_threshold: int = Field(default=5, ge=1)
    memory_reflection_importance_threshold: int = Field(default=25, ge=1)
    memory_reflection_max_age_hours: int = Field(default=24, ge=1)
    memory_maintenance_max_input_chars: int = Field(default=30000, ge=1000, le=200000)
    memory_profile_max_chars: int = Field(default=4000, ge=512, le=4000)
    memory_v2_app_suffix: str = Field(default=".v2", min_length=1, max_length=32)
    memory_half_life_days: dict[str, int] = Field(
        default_factory=lambda: {
            "user_research_preference": 180,
            "domain_profile": 180,
            "project_memory": 90,
            "verified_research_insight": 30,
            "reflection": 90,
        }
    )

    @field_validator("memory_half_life_days", mode="before")
    @classmethod
    def parse_memory_half_lives(cls, value: Any) -> dict[str, int]:
        """Accept a JSON object from environment-based configuration."""
        if isinstance(value, str):
            value = json.loads(value)
        if not isinstance(value, dict):
            raise ValueError("memory_half_life_days must be an object")
        parsed = {str(key): int(days) for key, days in value.items()}
        if any(days < 1 for days in parsed.values()):
            raise ValueError("memory half-lives must be at least one day")
        return parsed

    @field_validator(
        "model_fallbacks",
        "model_context_window_overrides",
        "model_max_output_tokens_overrides",
        mode="before",
    )
    @classmethod
    def parse_model_recovery_maps(cls, value: Any) -> dict[str, Any]:
        """Accept JSON objects for model recovery configuration."""
        if value is None or value == "":
            return {}
        if isinstance(value, str):
            value = json.loads(value)
        if not isinstance(value, dict):
            raise ValueError("model recovery configuration must be an object")
        return value

    @field_validator("model_fallbacks")
    @classmethod
    def validate_model_fallbacks(
        cls,
        value: dict[str, list[str]],
    ) -> dict[str, list[str]]:
        """Reject unknown roles and empty model identifiers."""
        allowed_roles = {
            "supervisor",
            "researcher",
            "summarization",
            "compression",
            "final_report",
            "report_review",
            "report_reviewer",
            "report_revisor",
            "message_summary",
            "quality_evaluation",
            "egress_classifier",
        }
        unknown = set(value) - allowed_roles
        if unknown:
            raise ValueError(
                "unknown model fallback roles: " + ",".join(sorted(unknown))
            )
        normalized: dict[str, list[str]] = {}
        for role, candidates in value.items():
            if not isinstance(candidates, list):
                raise ValueError(
                    f"model fallback chain for {role} must be an array"
                )
            normalized[role] = [
                str(candidate).strip()
                for candidate in candidates
                if str(candidate).strip()
            ]
        return normalized

    @field_validator(
        "model_context_window_overrides",
        "model_max_output_tokens_overrides",
    )
    @classmethod
    def validate_model_token_overrides(
        cls,
        value: dict[str, int],
    ) -> dict[str, int]:
        """Require positive model capability overrides."""
        normalized = {
            str(model): int(tokens) for model, tokens in value.items()
        }
        if any(tokens < 1 for tokens in normalized.values()):
            raise ValueError("model token overrides must be positive")
        return normalized

    @field_validator(
        "supervisor_tool_whitelist",
        "researcher_tool_whitelist",
        "supervisor_blocked_origins",
        "researcher_blocked_origins",
        mode="before",
    )
    @classmethod
    def parse_optional_tool_policy_list(cls, value: Any) -> list[str] | None:
        """Accept JSON arrays or comma-separated tool policy environment values."""
        if value is None or value == "":
            return None
        if isinstance(value, str):
            if value.lstrip().startswith("["):
                parsed = json.loads(value)
                if not isinstance(parsed, list):
                    raise ValueError("tool policy JSON must be an array")
                value = parsed
            else:
                value = value.split(",")
        if not isinstance(value, list | tuple | set):
            raise ValueError("tool policy must be a list or comma-separated string")
        return [str(item).strip() for item in value if str(item).strip()]

    @field_validator("mcp_config", "browser_mcp_config", mode="before")
    @classmethod
    def parse_mcp_config_json(cls, value: Any) -> Any:
        """Allow administrator-owned MCP configuration to come from JSON env vars."""
        if isinstance(value, str):
            parsed = json.loads(value)
            if not isinstance(parsed, dict):
                raise ValueError("MCP configuration JSON must be an object")
            return parsed
        return value

    @field_validator("allowed_mcp_servers", "allowed_model_endpoints", mode="before")
    @classmethod
    def parse_security_allowlists(cls, value: Any) -> list[str]:
        """Accept JSON arrays or comma-separated administrator allowlists."""
        if value is None or value == "":
            return []
        if isinstance(value, str):
            if value.lstrip().startswith("["):
                parsed = json.loads(value)
                if not isinstance(parsed, list):
                    raise ValueError("security allowlist JSON value must be an array")
                return [str(item).strip() for item in parsed if str(item).strip()]
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @field_validator("skills", mode="before")
    @classmethod
    def parse_skills(cls, value: Any) -> Optional[List[str]]:
        """Accept JSON arrays or comma-separated values for enabled skills."""
        if value is None or value == "":
            return None
        if isinstance(value, str):
            if value.lstrip().startswith("["):
                parsed = json.loads(value)
                if not isinstance(parsed, list):
                    raise ValueError("skills JSON value must be an array")
                return parsed
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @model_validator(mode="after")
    def validate_model_circuit_thresholds(self) -> "Configuration":
        """Ensure circuit cooldown and TTFT thresholds form valid ranges."""
        if self.supervisor_model is None:
            self.supervisor_model = self.research_model
        if (
            self.model_circuit_max_cooldown_seconds
            < self.model_circuit_open_cooldown_seconds
        ):
            raise ValueError(
                "model_circuit_max_cooldown_seconds must be greater than or "
                "equal to model_circuit_open_cooldown_seconds"
            )
        if (
            self.model_first_packet_timeout_seconds
            <= self.model_slow_first_packet_threshold_seconds
        ):
            raise ValueError(
                "model_first_packet_timeout_seconds must be greater than "
                "model_slow_first_packet_threshold_seconds"
            )
        return self

    @model_validator(mode="before")
    @classmethod
    def reject_legacy_sandbox_fields(cls, value: Any) -> Any:
        """Reject removed V6 sandbox fields instead of silently ignoring them."""
        if not isinstance(value, dict):
            return value
        legacy_fields = {
            "enable_docker_sandbox",
            "sandbox_provider",
            "sandbox_image",
            "sandbox_workspace_root",
            "sandbox_network_mode",
            "sandbox_allowed_domains",
            "sandbox_cleanup_policy",
            "sandbox_timeout_seconds",
            "sandbox_memory",
            "sandbox_cpus",
            "sandbox_pids_limit",
            "sandbox_read_only_rootfs",
            "sandbox_user",
        }
        found = sorted(legacy_fields.intersection(value))
        if found:
            raise ValueError(
                "legacy_sandbox_config_removed:"
                + ",".join(found)
                + ";see=docs/07-Docker沙箱隔离修复SPEC.md"
            )
        return value

    @model_validator(mode="after")
    def validate_leader_lease_timing(self) -> "Configuration":
        """Ensure a live leader renews well before its lease can expire."""
        if self.leader_heartbeat_seconds * 3 > self.leader_lease_seconds:
            raise ValueError(
                "leader_heartbeat_seconds must be no more than one third of "
                "leader_lease_seconds"
            )
        memory_weight_sum = (
            self.memory_relevance_weight
            + self.memory_importance_weight
            + self.memory_recency_weight
        )
        if abs(memory_weight_sum - 1.0) > 1e-9:
            raise ValueError("advanced memory retrieval weights must sum to 1.0")
        return self

    @model_validator(mode="after")
    def validate_sandbox_v7(self) -> "Configuration":
        """Fail closed when V7 sandbox execution lacks hard prerequisites."""
        if not self.sandbox_enabled:
            return self
        # Native synchronous and team researchers both use governed Gateway
        # ports. ProductionRunFactory verifies those ports and SQL accounting;
        # scheduling mode is independent of the sandbox security boundary.
        from market_scout.sandbox.crypto import decode_root_key
        from market_scout.sandbox.schema import load_policy_bundle

        scoped_present = any(
            (config_environment.get(name) or "").strip()
            for name in (
                "SANDBOX_GATEWAY_SERVICE_KEY",
                "SANDBOX_CONTROLLER_SERVICE_KEY",
                "SANDBOX_WORKER_TOKEN_AUTH_KEY",
                "SANDBOX_TASK_TOKEN_PRIVATE_KEY",
                "SANDBOX_TASK_TOKEN_PUBLIC_KEY",
            )
        )
        if self.sandbox_root_signing_key:
            decode_root_key(self.sandbox_root_signing_key)
        elif not scoped_present:
            raise ValueError("sandbox_unavailable:root_signing_key")
        load_policy_bundle(self.sandbox_policy_path)
        return self

    @classmethod
    def from_runnable_config(
        cls, config: Optional[RuntimeConfig] = None
    ) -> "Configuration":
        """Create a Configuration instance from a RuntimeConfig."""
        configurable = config.get("configurable", {}) if config else {}
        legacy_fields = {
            "enable_docker_sandbox",
            "sandbox_provider",
            "sandbox_image",
            "sandbox_workspace_root",
            "sandbox_network_mode",
            "sandbox_allowed_domains",
            "sandbox_cleanup_policy",
            "sandbox_timeout_seconds",
            "sandbox_memory",
            "sandbox_cpus",
            "sandbox_pids_limit",
            "sandbox_read_only_rootfs",
            "sandbox_user",
        }
        legacy = sorted(legacy_fields.intersection(configurable))
        legacy_env = sorted(
            field.upper() for field in legacy_fields if field.upper() in os.environ
        )
        if "SANDBOX_SECRET_ENV_KEYS" in os.environ:
            legacy_env.append("SANDBOX_SECRET_ENV_KEYS")
        if legacy or legacy_env:
            raise ValueError(
                "legacy_sandbox_config_removed:"
                + ",".join(legacy + legacy_env)
                + ";see=docs/07-Docker沙箱隔离修复SPEC.md"
            )
        metadata = config.get("metadata", {}) if config else {}
        frozen = metadata.get("runtime_config_frozen") is True
        field_names = list(cls.model_fields.keys())
        values: dict[str, Any] = {
            field_name: (
                configurable.get(field_name)
                if frozen
                and field_name in RUN_CONFIG_FROZEN_FIELDS
                and field_name in configurable
                else config_environment.get(
                    field_name.upper(), configurable.get(field_name)
                )
            )
            for field_name in field_names
        }
        from market_scout.platform import runtime as platform_runtime
        if platform_runtime.enabled():
            from market_scout.platform.catalog import managed_runtime_keys, is_secret, DERIVED_RUNTIME_FIELDS
            platform_snapshot = metadata.get("platform_snapshot") or platform_runtime.snapshot() or {}
            managed_values = platform_snapshot.get("document", {}).get("runtime", {})
            for field_name in managed_runtime_keys():
                # HTTP callers are checked by the platform resolver before reaching this
                # boundary. Frozen runs also retain fields outside the legacy field list.
                values[field_name] = configurable.get(field_name, managed_values.get(field_name))
            for field_name in DERIVED_RUNTIME_FIELDS:
                values[field_name] = configurable.get(field_name)
            if platform_snapshot.get("policy_path"):
                from pathlib import Path
                from market_scout.platform.components import config_directory
                policy_location = Path(platform_snapshot["policy_path"])
                values["sandbox_policy_path"] = str(policy_location if policy_location.is_absolute() else config_directory() / policy_location)
            for field_name in field_names:
                if is_secret(field_name):
                    values[field_name] = platform_runtime.getenv(field_name.upper())
        for field_name in ("search_providers", "openai_search_model", "anthropic_search_model"):
            # Blank optional example values mean unset, so per-run UI choices
            # remain usable. Explicit []/null still keep environment precedence.
            if not platform_runtime.enabled() and not (frozen and field_name in configurable) and config_environment.get(field_name.upper(), "").strip() == "":
                values[field_name] = configurable.get(field_name)
        if frozen and metadata.get("run_config_schema_version", RUN_CONFIG_SCHEMA_VERSION) < 15:
            # 旧运行没有授权知识模型角色，不从新部署环境补入额外模型。
            values.update(knowledge_rerank_model=None, knowledge_answer_model=None)
        if frozen and metadata.get("run_config_schema_version", RUN_CONFIG_SCHEMA_VERSION) < 16:
            # Older manifests never authorized parallel discovery or shadow I/O.
            values.update(
                search_providers=None, openai_search_model=None, anthropic_search_model=None,
                web_pipeline_shadow_sample_rate=0.0, browser_render_fallback_enabled=False,
                fetch_backend_order=["local"], external_extract_backends=[],
            )
        if frozen and metadata.get("run_config_schema_version", RUN_CONFIG_SCHEMA_VERSION) < 17:
            values.update(research_efficiency_mode="baseline", max_supplement_rounds=2,
                          max_no_progress_rounds=2, research_context_target_tokens=24_000,
                          handoff_context_target_tokens=8_000)
        rigor_config = config or {}
        if platform_runtime.enabled() and values.get("quality_evaluation_rigor") is not None:
            rigor_config = {**rigor_config, "configurable": {**configurable, "quality_evaluation_rigor": values["quality_evaluation_rigor"]}}
        rigor, _warning = _resolve_quality_rigor(rigor_config)
        if frozen and metadata.get("run_config_schema_version", RUN_CONFIG_SCHEMA_VERSION) < 18:
            values["report_time_reserve_ratio"] = 1.0
        if frozen and metadata.get("run_config_schema_version", RUN_CONFIG_SCHEMA_VERSION) < 22:
            values["research_execution_strategy"] = "delegated"
        if frozen and metadata.get("run_config_schema_version", RUN_CONFIG_SCHEMA_VERSION) < 31:
            values["context_compression_strategy"] = "rolling_v1"
        values["quality_evaluation_rigor"] = rigor
        # Explicit env-var overrides for fields with non-standard env names
        if not platform_runtime.enabled() and config_environment.get("MEM0_PROVIDER") and "memory_provider" not in (configurable or {}):
            values["memory_provider"] = os.environ["MEM0_PROVIDER"]
        if not platform_runtime.enabled() and config_environment.get("MEM0_MEMORY_PROJECT_ID") and "memory_project_id" not in (configurable or {}):
            values["memory_project_id"] = os.environ["MEM0_MEMORY_PROJECT_ID"]
        return cls(**{k: v for k, v in values.items() if v is not None})

    class Config:
        """Pydantic configuration."""
        
        arbitrary_types_allowed = True


def frozen_run_config_values(config: RuntimeConfig) -> dict[str, Any]:
    """Return the canonical, non-secret values covered by the run contract."""
    configurable = config.get("configurable", {})
    schema_version = int(
        config.get("metadata", {}).get(
            "run_config_schema_version", RUN_CONFIG_SCHEMA_VERSION
        )
    )
    frozen_fields = (
        RUN_CONFIG_FROZEN_FIELDS_V1
        if schema_version == 1
        else RUN_CONFIG_FROZEN_FIELDS_V2
        if schema_version == 2
        else RUN_CONFIG_FROZEN_FIELDS_V3
        if schema_version == 3
        else RUN_CONFIG_FROZEN_FIELDS_V4
        if schema_version == 4
        else RUN_CONFIG_FROZEN_FIELDS_V5
        if schema_version == 5
        else RUN_CONFIG_FROZEN_FIELDS_V6
        if schema_version == 6
        else RUN_CONFIG_FROZEN_FIELDS_V7
        if schema_version == 7
        else RUN_CONFIG_FROZEN_FIELDS_V9
        if schema_version in {8, 9}
        else RUN_CONFIG_FROZEN_FIELDS_V10
        if schema_version == 10
        else RUN_CONFIG_FROZEN_FIELDS_V11
        if schema_version == 11
        else RUN_CONFIG_FROZEN_FIELDS_V12
        if schema_version == 12
        else RUN_CONFIG_FROZEN_FIELDS_V13
        if schema_version == 13
        else RUN_CONFIG_FROZEN_FIELDS_V14
        if schema_version == 14
        else RUN_CONFIG_FROZEN_FIELDS_V15
        if schema_version == 15
        else RUN_CONFIG_FROZEN_FIELDS_V16
        if schema_version == 16
        else RUN_CONFIG_FROZEN_FIELDS_V17
        if schema_version == 17
        else RUN_CONFIG_FROZEN_FIELDS_V21
        if schema_version < 22
        else RUN_CONFIG_FROZEN_FIELDS_V30
        if schema_version < 31
        else RUN_CONFIG_FROZEN_FIELDS
    )
    return {
        field_name: configurable[field_name]
        for field_name in frozen_fields
        if field_name in configurable
    }


def run_config_fingerprint(config: RuntimeConfig) -> str:
    """Hash the frozen run contract without credential-bearing configuration."""
    payload = {
        "schema_version": int(
            config.get("metadata", {}).get(
                "run_config_schema_version", RUN_CONFIG_SCHEMA_VERSION
            )
        ),
        "policy_version": str(
            config.get("metadata", {}).get(
                "quality_policy_version", QUALITY_POLICY_VERSION
            )
        ),
        "config": frozen_run_config_values(config),
    }
    if payload["schema_version"] >= 19 and config.get("metadata", {}).get("platform_snapshot"):
        payload["platform_snapshot"] = config["metadata"]["platform_snapshot"]
    if payload["schema_version"] >= 22:
        payload["research_skill_snapshot"] = config.get("metadata", {}).get("research_skill_snapshot")
    if payload["schema_version"] >= 24:
        payload["observation_manifest"] = config.get("metadata", {}).get("observation_manifest")
    if payload["schema_version"] >= 31:
        payload["context_policy"] = config.get("metadata", {}).get("context_policy")
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def freeze_run_config(
    config: RuntimeConfig,
    *,
    prefer_configurable: bool = False,
) -> RuntimeConfig:
    """Resolve and pin model, policy, timeout, and budget values for one run."""
    frozen: RuntimeConfig = {
        **config,
        "configurable": dict(config.get("configurable", {})),
        "metadata": dict(config.get("metadata", {})),
    }
    metadata = frozen["metadata"]
    from market_scout.platform import runtime as platform_runtime
    if platform_runtime.enabled() and metadata.get("runtime_config_frozen") is not True and not metadata.get("platform_snapshot"):
        from copy import deepcopy
        current = platform_runtime.snapshot()
        if current is not None:
            metadata["platform_snapshot"] = deepcopy(current)
            metadata["platform_revision_id"] = current["revision_id"]
            metadata["profile_revision_id"] = current.get("profile_revision_id", current["revision_id"])
    if metadata.get("runtime_config_frozen") is True:
        schema_version = int(
            metadata.get("run_config_schema_version", 1)
        )
        if schema_version < RUN_CONFIG_MIN_RESUMABLE_SCHEMA_VERSION:
            raise ValueError(
                "run_schema_not_resumable:version_"
                f"{schema_version}_below_{RUN_CONFIG_MIN_RESUMABLE_SCHEMA_VERSION}"
            )
        # Each schema version is verified against the exact field set it froze;
        # fields introduced later adopt current defaults on resume.
        frozen_fields = (
            RUN_CONFIG_FROZEN_FIELDS_V7
            if schema_version == 7
            else RUN_CONFIG_FROZEN_FIELDS_V9
            if schema_version in {8, 9}
            else RUN_CONFIG_FROZEN_FIELDS_V10
            if schema_version == 10
            else RUN_CONFIG_FROZEN_FIELDS_V11
            if schema_version == 11
            else RUN_CONFIG_FROZEN_FIELDS_V12
            if schema_version == 12
            else RUN_CONFIG_FROZEN_FIELDS_V13
            if schema_version == 13
            else RUN_CONFIG_FROZEN_FIELDS_V14
            if schema_version == 14
            else RUN_CONFIG_FROZEN_FIELDS_V15
            if schema_version == 15
            else RUN_CONFIG_FROZEN_FIELDS_V16
            if schema_version == 16
            else RUN_CONFIG_FROZEN_FIELDS_V17
            if schema_version == 17
            else RUN_CONFIG_FROZEN_FIELDS_V21
            if schema_version < 22
            else RUN_CONFIG_FROZEN_FIELDS_V30
            if schema_version < 31
            else RUN_CONFIG_FROZEN_FIELDS
        )
        missing = [
            field_name
            for field_name in frozen_fields
            if field_name not in frozen["configurable"]
        ]
        if missing:
            raise ValueError(
                "frozen_run_config_incomplete:" + ",".join(sorted(missing))
            )
        expected = str(metadata.get("run_config_fingerprint") or "")
        actual = run_config_fingerprint(frozen)
        if expected and expected != actual:
            raise ValueError("run_config_fingerprint_mismatch")
        metadata["run_config_fingerprint"] = actual
        return frozen

    rigor, warning = _resolve_quality_rigor(
        frozen,
        prefer_configurable=prefer_configurable,
    )
    if prefer_configurable:
        configured_values = dict(frozen["configurable"])
        configured_values.pop("quality_evaluation_min_score", None)
        configured_values["quality_evaluation_rigor"] = rigor
        resolved_config = Configuration(**configured_values)
    else:
        resolved_config = Configuration.from_runnable_config(frozen)
    if resolved_config.sandbox_enabled:
        from market_scout.sandbox.schema import (
            load_policy_bundle,
            policy_digest,
            runtime_digest,
        )

        bundle = load_policy_bundle(resolved_config.sandbox_policy_path)
        auth_user = frozen["configurable"].get("langgraph_auth_user") or {}
        roles = set(auth_user.get("roles") or []) if isinstance(auth_user, dict) else set()
        profile_id, profile = bundle.select_profile(roles)
        resolved_config = resolved_config.model_copy(
            update={
                "sandbox_profile_id": profile_id,
                "sandbox_policy_digest": policy_digest(bundle),
                "sandbox_runtime_digest": runtime_digest(profile),
            }
        )
        metadata["sandbox_deployment_id"] = bundle.deployment_id
        metadata["sandbox_profile"] = profile.model_dump(mode="json")
    resolved = resolved_config.model_dump(mode="json")
    for field_name in RUN_CONFIG_FROZEN_FIELDS:
        frozen["configurable"][field_name] = resolved[field_name]
    frozen["configurable"].pop("quality_evaluation_min_score", None)
    if warning:
        warnings = list(metadata.get("quality_configuration_warnings", []))
        if warning not in warnings:
            warnings.append(warning)
        metadata["quality_configuration_warnings"] = warnings
    rigor_policy = get_quality_rigor_policy(rigor)
    metadata.update(
        {
            "runtime_config_frozen": True,
            "run_config_schema_version": RUN_CONFIG_SCHEMA_VERSION,
            "quality_policy_version": QUALITY_POLICY_VERSION,
            "quality_rigor_policy": rigor_policy.as_dict(),
            "quality_evaluation_epoch": str(
                metadata.get("quality_evaluation_epoch") or uuid.uuid4()
            ),
        }
    )
    from market_scout.skills.runtime import skill_snapshot
    metadata["research_skill_snapshot"] = skill_snapshot(resolved_config.skills)
    from market_scout.agentscope_runtime.context_policy import policy_manifest
    metadata["context_policy"] = policy_manifest(resolved_config.context_compression_strategy)
    metadata["run_config_fingerprint"] = run_config_fingerprint(frozen)
    return frozen
