"""Observability, tracing, metrics, and long-term memory configuration."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator


class ObservabilityAndMemoryConfigurationMixin(BaseModel):
    """Tracing, Prometheus, Helicone, and long-term memory fields."""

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

    langfuse_enabled: bool = Field(
        default=False,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": False,
                "description": "Export content-free native AgentScope OTLP v4 traces and idempotent scores to Langfuse.",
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
        description=(
            "Legacy compatibility flag; the native runtime always flushes buffered OTLP spans "
            "and scores when a run context exits and on process shutdown."
        ),
    )

    langfuse_langchain_callback_enabled: bool = Field(
        default=False,
        description=(
            "Deprecated compatibility field retained for historical configs; the native "
            "AgentScope runtime exports via OTLP/HTTP v4 and never uses LangChain callbacks."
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

    trace_retention_days: float | None = Field(
        default=None,
        ge=0,
        description="Days to retain SQLite traces; null follows run_retention_days.",
    )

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
