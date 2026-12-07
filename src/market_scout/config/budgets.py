"""Budgets, deadlines, concurrency, research orchestration, HITL, context, and team runtime configuration."""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field


class BudgetAndRuntimeConfigurationMixin(BaseModel):
    """Budget ceilings, deadlines, research execution strategy, context, and coordination fields."""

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

    report_time_reserve_ratio: float = Field(default=0.3, gt=0, le=1,
        description="报告阶段预留时间占运行总时限的比例；默认 0.3，上限仍受模型调用时间上界约束。")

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

    model_costs_per_million: Dict[str, Dict[str, float]] = Field(
        default_factory=dict,
        description=(
            "Optional per-model USD rates per million tokens. Supported keys are "
            "input, output, cached_input, cache_creation_input, and reasoning."
        ),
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

    knowledge_rerank_model: str | None = Field(default=None, description="知识检索语义重排模型；研究运行未指定时使用摘要模型。")

    knowledge_answer_model: str | None = Field(default=None, description="独立知识问答模型。")

    max_persistent_teammates: int = Field(default=5, ge=1, le=50)

    mailbox_poll_interval_ms: int = Field(default=500, ge=50, le=10000)

    mailbox_lock_timeout_seconds: float = Field(default=5, gt=0, le=60)

    mailbox_claim_lease_seconds: float = Field(default=30, gt=0, le=3600)

    mailbox_max_delivery_attempts: int = Field(default=5, ge=1, le=100)

    mailbox_acked_retention_seconds: int = Field(default=86400, ge=0)

    mailbox_compaction_threshold: int = Field(default=1000, ge=10)

    leader_heartbeat_seconds: float = Field(default=5, gt=0, le=300)

    leader_lease_seconds: float = Field(default=15, gt=1, le=3600)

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

    approval_pending_turn_allowance: int = Field(
        default=20,
        ge=0,
        description=(
            "Extra physical turns allowed above max_react_tool_calls to "
            "absorb approval-pending turns that are refunded from the "
            "effective react budget."
        ),
    )
