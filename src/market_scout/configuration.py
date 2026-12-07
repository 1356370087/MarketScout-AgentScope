"""Configuration management for MarketScout (top-level compatibility facade).

Sub-configurations live in ``market_scout.config`` grouped by domain
(models, budgets/runtime, web/tools, quality/report, observability/memory,
sandbox, and frozen run contracts). All historical top-level exports are
preserved here unchanged.
"""

from __future__ import annotations

import json
import os
from typing import Any, Optional

from pydantic import field_validator, model_validator

from market_scout.config.budgets import BudgetAndRuntimeConfigurationMixin
from market_scout.config.contracts import (
    QUALITY_POLICY_VERSION,
    RUN_CONFIG_FROZEN_FIELDS,
    RUN_CONFIG_FROZEN_FIELDS_V1,
    RUN_CONFIG_FROZEN_FIELDS_V2,
    RUN_CONFIG_FROZEN_FIELDS_V3,
    RUN_CONFIG_FROZEN_FIELDS_V4,
    RUN_CONFIG_FROZEN_FIELDS_V5,
    RUN_CONFIG_FROZEN_FIELDS_V6,
    RUN_CONFIG_FROZEN_FIELDS_V7,
    RUN_CONFIG_FROZEN_FIELDS_V9,
    RUN_CONFIG_FROZEN_FIELDS_V10,
    RUN_CONFIG_FROZEN_FIELDS_V11,
    RUN_CONFIG_FROZEN_FIELDS_V12,
    RUN_CONFIG_FROZEN_FIELDS_V13,
    RUN_CONFIG_FROZEN_FIELDS_V14,
    RUN_CONFIG_FROZEN_FIELDS_V15,
    RUN_CONFIG_FROZEN_FIELDS_V16,
    RUN_CONFIG_FROZEN_FIELDS_V17,
    RUN_CONFIG_FROZEN_FIELDS_V21,
    RUN_CONFIG_FROZEN_FIELDS_V30,
    RUN_CONFIG_MIN_RESUMABLE_SCHEMA_VERSION,
    RUN_CONFIG_SCHEMA_VERSION,
    _MODEL_CIRCUIT_FROZEN_FIELDS,
    _MODEL_RECOVERY_FROZEN_FIELDS,
    _QUALITY_V4_FROZEN_FIELDS,
    _TOKEN_USAGE_V6_FROZEN_FIELDS,
    _V8_ONWARD_FROZEN_FIELDS,
    _V10_ONWARD_FROZEN_FIELDS,
    _V11_ONWARD_FROZEN_FIELDS,
    _V12_ONWARD_FROZEN_FIELDS,
    _V13_ONWARD_FROZEN_FIELDS,
    _V14_ONWARD_FROZEN_FIELDS,
    _V15_ONWARD_FROZEN_FIELDS,
    _V16_ONWARD_FROZEN_FIELDS,
    _V17_ONWARD_FROZEN_FIELDS,
    _resolve_quality_rigor,
    freeze_run_config,
    frozen_run_config_values,
    run_config_fingerprint,
)
from market_scout.config.models import (
    ModelConfigurationMixin,
    get_model_compatibility_kwargs,
)
from market_scout.config.observability import ObservabilityAndMemoryConfigurationMixin
from market_scout.config.quality import QualityConfigurationMixin
from market_scout.config.sandbox import SandboxConfigurationMixin
from market_scout.config.web import (
    BrowserMCPConfig,
    MCPConfig,
    SearchAPI,
    WebAndToolsConfigurationMixin,
)
from market_scout.config_types import RuntimeConfig
from market_scout.platform.runtime import environment as config_environment
from market_scout.quality.policy import (
    QualityEvaluationRigor,
    get_quality_rigor_policy,
    rigor_from_legacy_min_score,
)


class Configuration(
    SandboxConfigurationMixin,
    QualityConfigurationMixin,
    WebAndToolsConfigurationMixin,
    ObservabilityAndMemoryConfigurationMixin,
    ModelConfigurationMixin,
    BudgetAndRuntimeConfigurationMixin,
):
    """Main configuration class for the Deep Research agent."""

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
