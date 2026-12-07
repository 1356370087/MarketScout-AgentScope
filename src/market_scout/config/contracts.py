"""Frozen run-contract schema versions, field sets, fingerprinting, and freezing."""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from market_scout.config_types import RuntimeConfig
from market_scout.platform.runtime import environment as config_environment
from market_scout.quality.policy import (
    QualityEvaluationRigor,
    get_quality_rigor_policy,
    rigor_from_legacy_min_score,
)

# v21 pins report time authorization, delivery-driven closing and owned tool
# assessment. v33 enables deterministic-first tool-batch gating while preserving
# semantic Judges for conflicts, handoff admission, and final report review.
# Existing v32 and older runs retain their original frozen contracts.
RUN_CONFIG_SCHEMA_VERSION = 33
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
    from market_scout.configuration import Configuration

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
