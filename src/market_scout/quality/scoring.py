"""Quality gate orchestration, policy scoring, and admission reduction."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Iterable, Mapping
from datetime import date
from typing import TYPE_CHECKING, Any, Literal, cast
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from market_scout.config_types import RuntimeConfig
from pydantic import BaseModel, Field, ValidationError, create_model, model_validator
from pydantic.json_schema import SkipJsonSchema

from market_scout.configuration import QUALITY_POLICY_VERSION, Configuration
from market_scout.evidence import (
    SourceScopeStatus,
    classify_evidence_source,
    required_source_count,
    contract_has_source_constraints,
    is_evidence_eligible,
    source_scoped_evidence_records,
)
from market_scout.models.protocol_errors import (
    MessageCodecError,
    ModelGatewayError,
)
from market_scout.quality.contract import (
    AdmissionStatus,
    HandoffPolicyInput,
    RequirementCoverage,
    ResearchCoverageContract,
    ResearchRiskProfile,
    coverage_requirement_display_text,
    is_delegable_requirement,
    original_requirement_context,
    resolve_handoff_admission,
    task_coverage_contract,
)
from market_scout.quality.policy import (
    PROCEDURAL_COVERAGE_RULES,
    QualityRigorPolicy,
    get_run_quality_rigor_policy,
    scores_meet_runtime_policy,
)
from market_scout.quality.procedures import (
    PROCEDURE_CHECK_RULES,
    ProcedureCoverage,
    PrerequisiteActivation,
    apply_procedure_gaps,
    procedural_requirement_ids,
    procedure_protocol_errors,
)
from market_scout.tool_taxonomy import classify_tool_name
from market_scout.tools.governance import classify_llm_retryable_error

import sys

from market_scout.quality.deterministic import (
    _COMPRESSED_FINDINGS_START_RE,
    _COMPRESSED_HEADING_LINE_RE,
    _COMPRESSED_TRUNCATION_MARKER,
    _DELIVERABLE_SECTION_RE,
    _PAYLOAD_IDENTITY_KEYS,
    _PLAIN_TEXT_ERROR_FIELD_RE,
    _QUALITY_EVIDENCE_FIELD_LIMITS,
    _REGIONAL_COMPARISON_TABLE_HEADER_RE,
    _TOOL_EXECUTION_FAILED_RE,
    _URL_RE,
    _bound_compressed_research,
    _bounded_evidence_records,
    _bounded_quality_payload,
    _bounded_tool_results,
    _compressed_block_plan,
    _content_text,
    _deterministic_follow_up_tasks,
    _evidence_optional_requirement_ids,
    _evidence_quality_sort_key,
    _evidence_source_host,
    _evidence_source_identity,
    _evidence_source_page,
    _evidence_text_match_score,
    _handoff_cited_urls,
    _json_contains_error_signal,
    _local_document_id,
    _normalize_evidence_match_text,
    _owned_coverage_contract_projection,
    _positional_head_tail,
    _projected_evidence_identity,
    _quality_activity_dedupe_key,
    _resolve_coverage_contract,
    _source_scoped_tool_result_summaries,
    count_traceable_sources,
    deterministic_handoff_checks,
    deterministic_tool_checks,
    tool_result_content_has_error,
)
from market_scout.quality.protocol import (
    HANDOFF_EVALUATION_PROMPT,
    HANDOFF_EVALUATION_PROMPT_V4,
    HANDOFF_EVIDENCE_COVERAGE_RULES,
    HandoffAssessment,
    NativeQualityRuntimeMissing,
    QualityInputBudgetExceeded,
    QualityProtocolError,
    ResearchGap,
    TOOL_RESULT_EVALUATION_PROMPT,
    ToolResultAssessment,
    _gap_protocol_errors,
    _handoff_protocol_errors,
    _normalize_quality_payload,
    _protocol_errors_from_exception,
    _tool_protocol_errors,
    _unwrap_single_key_schema_payload,
)

logger = logging.getLogger(__name__)


def _default_get_trace_recorder(*args, **kwargs):
    from market_scout.observability.tracing import get_trace_recorder as get

    return get(*args, **kwargs)


async def _default_publish_task_activity(*args, **kwargs):
    from market_scout.events.task_activity import publish_task_activity as legacy

    return await legacy(*args, **kwargs)


async def _default_evaluate_json(*args, **kwargs):
    raise NativeQualityRuntimeMissing("native_quality_evaluator_required")


def _gate_attr(name: str, default: Any) -> Any:
    """Resolve hookable symbols through ``market_scout.quality.gate`` for test monkeypatching."""
    mod = sys.modules.get("market_scout.quality.gate")
    return getattr(mod, name, default) if mod is not None else default


def _record_quality_scores(prefix: str, result: BaseModel, config: RuntimeConfig) -> None:
    """Attach bounded quality scores to the active research/supervisor span."""
    span = _gate_attr("get_trace_recorder", _default_get_trace_recorder)(config).active_span()
    payload = result.model_dump()
    comment = str(payload.get("reason") or "")[:500] or None
    for key in (
        "relevance",
        "source_quality",
        "evidence_coverage",
        "corroboration",
        "groundedness",
        "accepted",
    ):
        value = payload.get(key)
        if isinstance(value, int | float | bool):
            span.score(f"{prefix}.{key}", value, comment)
    decision = payload.get("decision")
    if isinstance(decision, str):
        span.score(f"{prefix}.decision", decision, comment)
    checks = payload.get("deterministic_checks") or {}
    if isinstance(checks, dict):
        for key in (
            "source_count",
            "error_count",
            "evidence_result_count",
            "structured_evidence_count",
            "passed",
        ):
            value = checks.get(key)
            if isinstance(value, int | float | bool):
                span.score(f"{prefix}.{key}", value, comment)


async def _exclusive_requirement_ids(
    owned: tuple[str, ...],
    *,
    config: RuntimeConfig,
    configurable: Configuration,
    handoff: dict[str, Any],
) -> tuple[str, ...]:
    """Narrow owned ids to those not co-owned by a viable sibling task.

    Co-owned requirements are aggregated by the run-level coverage
    ledger; a per-task hard gate on shared ids rejects every broader
    task for content a sibling owns. Siblings that already failed,
    were cancelled, or completed with a rejected handoff cannot
    provide coverage, so sharing with them does not soften this
    task's obligation.
    """
    if not owned:
        return owned
    run_id = str(config.get("metadata", {}).get("run_id", "") or "")
    task_id = str(handoff.get("task_id", "") or "")
    if not run_id:
        return owned
    try:
        from market_scout.tasks.registry import TaskStatus
        from market_scout.tasks.state import get_task_state_store

        snapshots = await get_task_state_store(configurable).list(
            run_id=run_id
        )
    except Exception:  # noqa: BLE001 - store failure keeps current semantics
        return owned
    non_viable = {
        TaskStatus.CANCELLED,
        TaskStatus.FAILED,
        TaskStatus.TIMED_OUT,
    }
    shared: set[str] = set()
    for snapshot in snapshots:
        if task_id and str(snapshot.task_id) == task_id:
            continue
        if snapshot.status in non_viable:
            continue
        if (
            snapshot.status == TaskStatus.COMPLETED
            and snapshot.admission_status == "rejected"
        ):
            # A rejected handoff merges no coverage rows, so co-owning
            # with it cannot soften this task's obligation.
            continue
        shared.update(
            str(item) for item in (snapshot.requirement_ids or [])
        )
    if not shared:
        return owned
    return tuple(item for item in owned if item not in shared)


def _attach_quality_provenance(
    result: ToolResultAssessment | HandoffAssessment,
    configurable: Configuration,
    config: RuntimeConfig,
) -> None:
    """Attach non-secret model/policy provenance to every persisted assessment."""
    metadata = config.get("metadata", {})
    result.evaluator_model = configurable.quality_evaluation_model
    result.policy_version = str(
        metadata.get("quality_policy_version") or QUALITY_POLICY_VERSION
    )
    result.evaluation_epoch = str(
        metadata.get("quality_evaluation_epoch")
        or metadata.get("run_id")
        or "legacy-unpinned"
    )
    policy = _quality_policy(configurable, config)
    result.quality_rigor = policy.rigor.value
    result.quality_thresholds = policy.as_dict()


def _quality_policy(
    configurable: Configuration,
    config: RuntimeConfig,
) -> QualityRigorPolicy:
    """Resolve current thresholds while preserving frozen v2 run semantics."""
    configurable_values = config.get("configurable", {})
    return get_run_quality_rigor_policy(
        configurable.quality_evaluation_rigor,
        policy_version=str(
            config.get("metadata", {}).get(
                "quality_policy_version", QUALITY_POLICY_VERSION
            )
        ),
        legacy_min_score=configurable_values.get(
            "quality_evaluation_min_score"
        ),
    )


async def evaluate_tool_results(
    research_topic: str,
    tool_results: list[dict[str, Any]],
    config: RuntimeConfig,
    *,
    evidence_registry: list[dict[str, Any]] | None = None,
    coverage_contract: ResearchCoverageContract | dict[str, Any] | None = None,
    requirement_ids: list[str] | tuple[str, ...] | None = None,
    evaluator=None,
) -> ToolResultAssessment:
    """Evaluate one tool batch and apply deterministic overrides."""
    configurable = Configuration.from_runnable_config(config)
    policy = _quality_policy(configurable, config)
    resolved_contract, contract_error = _resolve_coverage_contract(
        coverage_contract
    )
    v4_policy_requested = (
        str(
            config.get("metadata", {}).get(
                "quality_policy_version",
                QUALITY_POLICY_VERSION,
            )
        )
        in {"quality-gate-v4", "quality-gate-v5", "quality-gate-v6"}
    )
    use_v4_contract = (
        resolved_contract is not None
        and v4_policy_requested
    )
    owned_requirement_ids = tuple(
        dict.fromkeys(str(item) for item in (requirement_ids or ()))
    )
    resolved_contract = task_coverage_contract(resolved_contract, owned_requirement_ids)
    if use_v4_contract and resolved_contract is not None:
        evidence_optional = set(
            _evidence_optional_requirement_ids(resolved_contract)
        )
        owned_requirement_ids = tuple(
            requirement_id
            for requirement_id in owned_requirement_ids
            if requirement_id not in evidence_optional
        )
    source_scope_enforced = (
        use_v4_contract
        and contract_has_source_constraints(resolved_contract)
    )
    scoped_evidence_registry = (
        source_scoped_evidence_records(
            evidence_registry or [],
            resolved_contract,
        )
        if source_scope_enforced
        else list(evidence_registry or [])
    )
    evaluator_tool_results = (
        _source_scoped_tool_result_summaries(tool_results)
        if source_scope_enforced
        else tool_results
    )
    checks = deterministic_tool_checks(
        evaluator_tool_results,
        min_sources=configurable.quality_evaluation_min_sources,
        evidence_registry=scoped_evidence_registry,
        coverage_contract=resolved_contract if use_v4_contract else None,
    )
    checks["source_scope_enforced"] = source_scope_enforced
    input_limit = configurable.quality_evaluation_max_input_chars
    evidence_budget = max(500, input_limit // 2)
    cumulative_evidence, evidence_stats = _bounded_evidence_records(
        scoped_evidence_registry,
        max_chars=evidence_budget,
        requirements=[r for r in resolved_contract.requirements if r.requirement_id in owned_requirement_ids]
        if resolved_contract and config.get("metadata", {}).get("quality_policy_version", QUALITY_POLICY_VERSION) == "quality-gate-v6" else (),
    )
    if evidence_stats["accepted_count"] and not cumulative_evidence:
        raise QualityInputBudgetExceeded("quality_evidence_record_does_not_fit")
    bounded_tool_results = _bounded_tool_results(
        evaluator_tool_results,
        max_chars=max(500, input_limit - len(
            json.dumps(cumulative_evidence, ensure_ascii=False, default=str)
        )),
    )
    payload: dict[str, Any] = {
        "runtime_current_date": date.today().isoformat(),
        "quality_rigor": policy.rigor.value,
        "approval_thresholds": policy.as_dict(),
        "cumulative_evidence": cumulative_evidence,
        "cumulative_evidence_stats": evidence_stats,
        "research_topic": research_topic,
        "tool_results": bounded_tool_results,
        "deterministic_checks": checks,
        "source_scope_enforced": source_scope_enforced,
    }
    task_scope = None
    assessment_schema = ToolResultAssessment
    if resolved_contract is not None and config.get("metadata", {}).get("run_config_schema_version", 18) >= 21:
        from .task_scope import TaskEvaluationScope, assessment_schema as scoped_schema
        task_scope = TaskEvaluationScope.build(resolved_contract, owned_requirement_ids)
        assessment_schema = scoped_schema(task_scope)
        payload["task_scope"] = task_scope.model_dump(mode="json")
        payload["task_scope_hash"] = task_scope.fingerprint()
    if use_v4_contract and resolved_contract is not None:
        payload.update(
            {
                "coverage_contract": _owned_coverage_contract_projection(
                    resolved_contract,
                    owned_requirement_ids,
                    preserve_scope=config.get("metadata", {}).get("run_config_schema_version", 18) >= 20,
                ),
                "owned_requirement_ids": list(owned_requirement_ids),
                "research_topic": (
                    "Evaluate only the owned user requirements in coverage_contract."
                ),
            }
        )
        if task_scope is not None:
            payload["coverage_contract"] = task_scope.contract_view(resolved_contract)
    def validate_tool_assessment(candidate):
        parsed = assessment_schema.model_validate(candidate)
        errors = _tool_protocol_errors(
            parsed, checks=checks, policy=policy, owned_requirement_ids=owned_requirement_ids,
            evidence_ids=tuple(str(r["evidence_id"]) for r in payload["cumulative_evidence"] if r.get("evidence_id")),
            evidence_truncated=bool(payload["cumulative_evidence_stats"].get("truncated")),
        )
        if task_scope is not None:
            from .task_scope import protocol_errors, derive_feedback
            errors.extend(protocol_errors(parsed, task_scope, [r["evidence_id"] for r in payload.get("cumulative_evidence", [])]))
            if not errors:
                derive_feedback(parsed)
        return errors
    evaluation_input_error = contract_error
    if evaluation_input_error is None:
        try:
            payload = _bounded_quality_payload(
                payload,
                max_chars=input_limit,
            )
        except QualityInputBudgetExceeded:
            raise
        except ValueError as exc:
            evaluation_input_error = str(exc)
    evaluator_failed = False
    failure_diagnostics: dict[str, Any] = {}
    try:
        if evaluation_input_error is not None:
            raise ValueError(evaluation_input_error)
        result = await (
            evaluator or _gate_attr("_evaluate_json", _default_evaluate_json)
        )(
            assessment_schema,
            TOOL_RESULT_EVALUATION_PROMPT + (PROCEDURAL_COVERAGE_RULES if config.get("metadata", {}).get("quality_policy_version", QUALITY_POLICY_VERSION) == "quality-gate-v6" else ""),
            payload,
            config,
            span_name="researcher.evaluate_tool_results",
            protocol_validator=validate_tool_assessment,
        )
        result = assessment_schema.model_validate(result)
        if task_scope is not None:
            from .task_scope import derive_feedback, QualityScopeViolation
            errors = validate_tool_assessment(result)
            if errors:
                raise QualityScopeViolation(errors)
            derive_feedback(result)
        if any(gap.kind == "input_projection" for gap in result.gaps):
            raise QualityInputBudgetExceeded("quality_input_projection_incomplete")
    except Exception as exc:  # noqa: BLE001 - configurable evaluator fail-open boundary
        from market_scout.agentscope_runtime.search_providers import preserve_control_error
        preserve_control_error(exc)
        if isinstance(exc, (NativeQualityRuntimeMissing, QualityInputBudgetExceeded)):
            raise
        if task_scope is not None and isinstance(exc, (QualityProtocolError, ValidationError, json.JSONDecodeError)):
            from .task_scope import QualityScopeViolation
            raise QualityScopeViolation(_protocol_errors_from_exception(exc) or [type(exc).__name__]) from exc
        evaluator_failed = True
        protocol_errors = _protocol_errors_from_exception(exc)
        failure_diagnostics = {
            "error_code": (
                "quality_input_invalid" if evaluation_input_error is not None
                else "quality_protocol_invalid"
                if isinstance(exc, QualityProtocolError | MessageCodecError | ValidationError | json.JSONDecodeError)
                else exc.code if isinstance(exc, ModelGatewayError)
                else classify_llm_retryable_error(exc)[0].value
            ),
            "error_class": type(exc).__name__,
            "protocol_errors": protocol_errors,
            "fail_open": configurable.quality_evaluation_fail_open,
            "evaluator_model": configurable.quality_evaluation_model,
        }
        if configurable.quality_evaluation_fail_open:
            result = ToolResultAssessment(
                decision="continue",
                relevance=3,
                source_quality=3,
                evidence_coverage=3,
                corroboration=3,
                reason=(
                    "Quality evaluator unavailable; continuing under "
                    "fail-open policy."
                ),
                evaluator_error=str(exc),
                protocol_errors=protocol_errors,
            )
        else:
            result = ToolResultAssessment(
                decision="complete",
                relevance=1,
                source_quality=1,
                evidence_coverage=1,
                corroboration=1,
                missing_information=["quality_evaluator_unavailable"],
                reason=(
                    "Quality evaluator failed under fail-closed policy; stop "
                    "research spending and persist the artifact for Supervisor "
                    "reassessment or deterministic recovery."
                ),
                evaluator_error=str(exc),
                protocol_errors=protocol_errors,
            )
    result.deterministic_checks = checks
    scores = (result.relevance, result.source_quality, result.evidence_coverage, result.corroboration)
    fail_open_fallback = (
        evaluator_failed and configurable.quality_evaluation_fail_open
    )
    if not checks["passed"] or (
        not fail_open_fallback
        and not scores_meet_runtime_policy(scores, policy)
    ):
        if not (
            evaluator_failed
            and not configurable.quality_evaluation_fail_open
        ):
            result.decision = "retry"
    _attach_quality_provenance(result, configurable, config)
    _record_quality_scores("tool_result", result, config)
    if evaluator is None:
        await _gate_attr("publish_task_activity", _default_publish_task_activity)(
            config,
            "quality.completed" if result.evaluator_error is None else "quality.failed",
            kind="quality" if result.evaluator_error is None else "error",
            phase="quality_check",
            status=(
                "success" if result.decision == "complete" and result.evaluator_error is None
                else "warning" if result.evaluator_error is None
                else "error"
            ),
            title=(
                "证据质量通过"
                if result.decision == "complete" and result.evaluator_error is None
                else "需要继续补证"
                if result.evaluator_error is None
                else "质量评估不可用"
            ),
            summary=(
                "当前证据达到完成条件。"
                if result.decision == "complete" and result.evaluator_error is None
                else "质量门禁发现缺口，Subagent 将继续研究。"
                if result.evaluator_error is None
                else "质量评估请求失败，已按运行策略处理。"
            ),
            iteration=None,
            duration_ms=None,
            payload={
                "evaluation_type": "tool_result",
                "decision": result.decision,
                **failure_diagnostics,
                "scores": {
                    "relevance": result.relevance,
                    "source_quality": result.source_quality,
                    "evidence_coverage": result.evidence_coverage,
                    "corroboration": result.corroboration,
                },
                "gap_count": len(result.missing_information),
            },
            dedupe_key=_quality_activity_dedupe_key(
                research_topic,
                tool_results,
                config,
            ),
            update_run_summary=True,
        )
    return result


def _worker_budget_telemetry(handoff: dict[str, Any]) -> dict[str, Any]:
    """Summarize machine-readable Worker fetch-budget outcomes for the Judge."""

    def nonnegative_int(value: Any) -> int:
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError):
            return 0

    iterations = handoff.get("web_research_iterations", [])
    if not isinstance(iterations, list):
        iterations = []
    exhausted_flags: list[bool] = []
    exhaustion_scopes: list[str] = []
    total_fetch_attempts = 0
    total_fetched_documents = 0
    total_transport_failures = 0
    for iteration in iterations:
        gap = iteration.get("gap_analysis") if isinstance(iteration, dict) else None
        budget = gap.get("budget") if isinstance(gap, dict) else None
        budget = budget if isinstance(budget, dict) else {}
        fetch_attempts = nonnegative_int(budget.get("fetch_attempts"))
        fetched_documents = nonnegative_int(budget.get("fetched_documents"))
        reserved_fetches = nonnegative_int(budget.get("reserved_fetches"))
        total_fetch_attempts += fetch_attempts
        total_fetched_documents += fetched_documents
        total_transport_failures += nonnegative_int(
            budget.get("transport_failed_fetches")
        )
        exhausted = (
            "reserved_fetches" in budget
            and reserved_fetches == 0
            and fetch_attempts == 0
            and fetched_documents == 0
            and budget.get("exhaustion_scope") in {"task", "run", "run_and_task"}
        )
        exhausted_flags.append(exhausted)
        if exhausted:
            raw_scope = str(budget.get("exhaustion_scope") or "unknown")
            exhaustion_scopes.append(
                raw_scope
                if raw_scope in {"task", "run", "run_and_task"}
                else "unknown"
            )

    trailing_streak = 0
    for exhausted in reversed(exhausted_flags):
        if not exhausted:
            break
        trailing_streak += 1
    completion = handoff.get("completion_decision")
    completion_reason = (
        str(completion.get("reason") or "")[:100]
        if isinstance(completion, dict)
        else ""
    )
    return {
        "web_iteration_count": len(iterations),
        "zero_fetch_budget_exhausted_iteration_count": sum(exhausted_flags),
        "trailing_zero_fetch_budget_exhausted_streak": trailing_streak,
        "reported_fetch_attempts": total_fetch_attempts,
        "reported_fetched_documents": total_fetched_documents,
        "reported_transport_failed_fetches": total_transport_failures,
        "trailing_exhaustion_scope": (
            exhaustion_scopes[-1] if trailing_streak and exhaustion_scopes else "none"
        ),
        "completion_reason": completion_reason,
    }


async def evaluate_subagent_handoff(
    research_topic: str,
    handoff: dict[str, Any],
    config: RuntimeConfig,
    *,
    coverage_contract: ResearchCoverageContract | dict[str, Any] | None = None,
    requirement_ids: list[str] | tuple[str, ...] | None = None,
    sibling_requirement_ids: Iterable[str] | None = None,
    risk_profile: ResearchRiskProfile | None = None,
    evaluator=None,
    _projection_focus: str = "",
) -> HandoffAssessment:
    """Run the Supervisor handoff gate over one completed subagent result."""
    configurable = Configuration.from_runnable_config(config)
    policy = _quality_policy(configurable, config)
    resolved_risk = risk_profile or ResearchRiskProfile(level="standard")
    resolved_contract, contract_error = _resolve_coverage_contract(
        coverage_contract
    )
    owned_requirement_ids = tuple(
        dict.fromkeys(str(item) for item in (requirement_ids or ()))
    )
    resolved_contract = task_coverage_contract(resolved_contract, owned_requirement_ids)
    v4_policy_requested = (
        str(
            config.get("metadata", {}).get(
                "quality_policy_version",
                QUALITY_POLICY_VERSION,
            )
        )
        in {"quality-gate-v4", "quality-gate-v5", "quality-gate-v6"}
    )
    use_v4_contract = (
        resolved_contract is not None
        and v4_policy_requested
    )
    reduce_decision = use_v4_contract and config.get("metadata", {}).get(
        "quality_policy_version", QUALITY_POLICY_VERSION
    ) in {"quality-gate-v5", "quality-gate-v6"}
    evidence_optional_requirement_ids = (
        _evidence_optional_requirement_ids(resolved_contract)
        if use_v4_contract and resolved_contract is not None
        else ()
    )
    # Orchestration and source-process requirements are verified at the Run /
    # Supervisor layer. A single Subagent handoff cannot prove that its sibling
    # tasks ran in parallel, so binding those IDs here creates an impossible
    # per-task contract and rejects otherwise grounded evidence.
    owned_requirement_ids = tuple(
        requirement_id
        for requirement_id in owned_requirement_ids
        if requirement_id not in evidence_optional_requirement_ids
    )
    if sibling_requirement_ids is not None:
        shared_from_siblings = {str(item) for item in sibling_requirement_ids}
        exclusive_requirement_ids = tuple(
            requirement_id
            for requirement_id in owned_requirement_ids
            if requirement_id not in shared_from_siblings
        )
    else:
        exclusive_requirement_ids = (
            owned_requirement_ids
            if evaluator is not None
            else await _exclusive_requirement_ids(
                owned_requirement_ids,
                config=config,
                configurable=configurable,
                handoff=handoff,
            )
        )
    shared_requirement_ids = tuple(
        requirement_id
        for requirement_id in owned_requirement_ids
        if requirement_id not in set(exclusive_requirement_ids)
    )
    source_scope_enforced = (
        use_v4_contract
        and contract_has_source_constraints(resolved_contract)
    )
    scoped_handoff = handoff
    if source_scope_enforced:
        scoped_handoff = {
            **handoff,
            "compressed_research": str(
                handoff.get("compressed_research", "")
            ),
            "raw_notes": [],
            "evidence_registry": source_scoped_evidence_records(
                handoff.get("evidence_registry", []),
                resolved_contract,
            ),
        }
    checks = deterministic_handoff_checks(
        scoped_handoff,
        min_sources=configurable.quality_evaluation_min_sources,
        coverage_contract=(
            resolved_contract if source_scope_enforced else None
        ),
    )
    limit = configurable.quality_evaluation_max_input_chars
    full_compressed_research = str(
        scoped_handoff.get("compressed_research", "")
    )
    raw_notes_text = (
        ""
        if use_v4_contract
        else "\n".join(
            str(note) for note in scoped_handoff.get("raw_notes", [])
        )
    )
    raw_notes_reserve = min(len(raw_notes_text), max(0, limit // 10))
    compressed_reserve = len(full_compressed_research)
    evidence_registry, evidence_stats = _bounded_evidence_records(
        scoped_handoff.get("evidence_registry", []),
        max_chars=max(
            500,
            limit - compressed_reserve - raw_notes_reserve,
        ),
        priority_text=full_compressed_research,
        focus_text=_projection_focus,
        requirements=[r for r in resolved_contract.requirements if r.requirement_id in owned_requirement_ids]
        if resolved_contract and config.get("metadata", {}).get("quality_policy_version", QUALITY_POLICY_VERSION) == "quality-gate-v6" else (),
    )
    if (evidence_stats["accepted_count"] and not evidence_registry
            or evidence_stats.get("explicit_citation_included_count", 0) < evidence_stats.get("explicit_citation_count", 0)):
        raise QualityInputBudgetExceeded("quality_cited_evidence_does_not_fit")
    evidence_chars = len(
        json.dumps(evidence_registry, ensure_ascii=False, default=str)
    )
    remaining = max(0, limit - evidence_chars)
    compressed_research = full_compressed_research
    remaining = max(0, remaining - len(compressed_research))
    raw_notes = raw_notes_text[:remaining]
    payload: dict[str, Any] = {
        "runtime_current_date": date.today().isoformat(),
        "quality_rigor": policy.rigor.value,
        "approval_thresholds": policy.as_dict(),
        "research_topic": research_topic,
        "compressed_research": compressed_research,
        "compressed_research_truncated": (
            len(compressed_research) < len(full_compressed_research)
        ),
        "evidence_registry": evidence_registry,
        "evidence_registry_stats": evidence_stats,
        "raw_notes": raw_notes,
        "raw_notes_truncated": len(raw_notes) < len(raw_notes_text),
        "deterministic_checks": checks,
    }
    worker_budget_telemetry = _worker_budget_telemetry(scoped_handoff)
    if (
        worker_budget_telemetry[
            "zero_fetch_budget_exhausted_iteration_count"
        ]
        or worker_budget_telemetry["completion_reason"]
        == "fetch_budget_exhausted"
    ):
        # Keep normal handoff payloads unchanged.  The compact diagnostic is
        # only worth its evaluator-budget cost when the runtime observed the
        # deterministic fetch wall that the Judge must explain accurately.
        payload["worker_budget_telemetry"] = worker_budget_telemetry
    if use_v4_contract and resolved_contract is not None:
        payload.update(
            {
                "coverage_contract": _owned_coverage_contract_projection(
                    resolved_contract,
                    owned_requirement_ids,
                    preserve_scope=config.get("metadata", {}).get("run_config_schema_version", 18) >= 20,
                ),
                "owned_requirement_ids": list(owned_requirement_ids),
                "owned_requirements": [
                    {
                        "requirement_id": requirement.requirement_id,
                        "text": requirement.text,
                        "dimension_id": requirement.dimension_id,
                        **({"subject": requirement.subject} if requirement.subject else {}),
                    }
                    for requirement in resolved_contract.requirements
                    if requirement.requirement_id in owned_requirement_ids
                ],
                "exclusive_requirement_ids": list(exclusive_requirement_ids),
                "shared_requirement_ids": list(shared_requirement_ids),
                "evidence_optional_requirement_ids": list(
                    evidence_optional_requirement_ids
                ),
                "research_topic": (
                    "Advisory task description only; hard requirements come "
                    "from coverage_contract."
                ),
            }
        )
    procedure_ids = procedural_requirement_ids([
        row for row in payload.get("owned_requirements", [])
        if row["requirement_id"] in exclusive_requirement_ids
    ]) if config.get("metadata", {}).get("quality_policy_version", QUALITY_POLICY_VERSION) == "quality-gate-v6" else []
    if procedure_ids:
        payload["procedural_requirement_ids"] = procedure_ids
    evaluation_input_error = contract_error
    if evaluation_input_error is None:
        try:
            payload = _bounded_quality_payload(
                payload,
                max_chars=limit,
            )
            evidence_registry = payload["evidence_registry"]
        except QualityInputBudgetExceeded:
            raise
        except ValueError as exc:
            evaluation_input_error = str(exc)
    evaluator_failed = False
    try:
        if evaluation_input_error is not None:
            raise ValueError(evaluation_input_error)
        handoff_schema = HandoffAssessment
        if procedure_ids:
            procedure_schema = create_model("ProcedureCoverage", __base__=ProcedureCoverage,
                requirement_id=(str, Field(..., json_schema_extra={"enum": procedure_ids})),
                activation_controls=(list[PrerequisiteActivation], Field(...)))
            procedure_list: Any = list[cast(Any, procedure_schema)]
            handoff_schema = create_model("ProceduralHandoffAssessment", __base__=HandoffAssessment,
                procedure_checks=(procedure_list, Field(..., min_length=len(procedure_ids), max_length=len(procedure_ids))))
        result = await (
            evaluator or _gate_attr("_evaluate_json", _default_evaluate_json)
        )(
            handoff_schema,
            (
                HANDOFF_EVALUATION_PROMPT_V4 + (PROCEDURAL_COVERAGE_RULES if config.get("metadata", {}).get("quality_policy_version", QUALITY_POLICY_VERSION) == "quality-gate-v6" else "") + (PROCEDURE_CHECK_RULES if procedure_ids else "") + (
                    "\nFor a requirement with a subject, evaluate that named entity alone. "
                    "Each atomic aspect must be supported independently; another entity or another aspect cannot fill its gap. "
                    "An instruction to state uncertainty, avoid fabrication, or qualify recommendations does not waive factual research requirements. "
                    "A negative finding may satisfy a factual requirement only when that requirement explicitly allows it and the checked authoritative material supports it. "
                    "Put missing mandatory facts in missing_information and factual gaps; only optional details belong in caveats."
                    + HANDOFF_EVIDENCE_COVERAGE_RULES
                    if reduce_decision else ""
                )
                if use_v4_contract
                else HANDOFF_EVALUATION_PROMPT
            ),
            payload,
            config,
            span_name="supervisor.evaluate_handoff",
            protocol_validator=lambda candidate: _handoff_protocol_errors(
                HandoffAssessment.model_validate(candidate),
                checks=checks,
                policy=policy,
                exclusive_requirement_ids=(
                    exclusive_requirement_ids if use_v4_contract else ()
                ),
                evidence_ids=tuple(str(e.get("evidence_id")) for e in payload["evidence_registry"]),
                evidence_truncated=bool(payload["evidence_registry_stats"]["truncated"]),
                reduce_decision=reduce_decision,
                validate_coverage_evidence=config.get("metadata", {}).get("run_config_schema_version", 18) >= 20,
            ) + (procedure_protocol_errors(candidate.procedure_checks, procedure_ids,
                [str(e.get("evidence_id")) for e in payload["evidence_registry"]]) if procedure_ids else []),
        )
        result = HandoffAssessment.model_validate(result)
        # Before asking researchers to fetch the same source again, inspect a
        # second bounded view of the evidence already in this handoff. This is
        # a single re-evaluation with identical source/coverage/score rules.
        if (not _projection_focus and payload["evidence_registry_stats"]["truncated"]
                and config.get("metadata", {}).get("quality_policy_version", QUALITY_POLICY_VERSION) == "quality-gate-v6"):
            gaps = [gap for gap in result.gaps if gap.kind in {"factual", "input_projection"}]
            focus = " ".join(gap.reason + " " + gap.next_query for gap in gaps)
            if focus:
                alternative, _ = _bounded_evidence_records(scoped_handoff.get("evidence_registry", []),
                    max_chars=max(500, limit - compressed_reserve), priority_text=full_compressed_research,
                    requirements=payload.get("owned_requirements", []), focus_text=focus)
                visible = {row["evidence_id"] for row in payload["evidence_registry"]}
                if any(row["evidence_id"] not in visible for row in alternative):
                    first_has_projection_gap = any(
                        gap.kind == "input_projection" for gap in result.gaps
                    )
                    try:
                        second = await evaluate_subagent_handoff(
                            research_topic,
                            handoff,
                            config,
                            coverage_contract=coverage_contract,
                            requirement_ids=requirement_ids,
                            sibling_requirement_ids=sibling_requirement_ids,
                            risk_profile=risk_profile,
                            evaluator=evaluator,
                            _projection_focus=focus,
                        )
                    except QualityInputBudgetExceeded as exc:
                        if (
                            str(exc) == "quality_input_projection_incomplete"
                            and not first_has_projection_gap
                        ):
                            second = None
                        else:
                            raise
                    if second is not None:
                        first_supported = {
                            row.requirement_id: row
                            for row in result.requirement_coverage
                            if row.status == "supported" and row.evidence_ids
                        }
                        second_supported = {
                            row.requirement_id
                            for row in second.requirement_coverage
                            if row.status == "supported" and row.evidence_ids
                        }
                        if second.accepted or (
                            not result.accepted
                            and (
                                first_has_projection_gap
                                or len(second_supported | set(first_supported))
                                > len(first_supported)
                            )
                        ):
                            if first_supported and not (set(first_supported) <= second_supported):
                                merged_cov = [
                                    first_supported[row.requirement_id]
                                    if row.requirement_id in first_supported
                                    and row.status != "supported"
                                    else row
                                    for row in second.requirement_coverage
                                ]
                                second = second.model_copy(
                                    update={
                                        "requirement_coverage": merged_cov,
                                        "gaps": [
                                            gap
                                            for gap in second.gaps
                                            if not (
                                                gap.kind == "input_projection"
                                                and gap.requirement_id in first_supported
                                            )
                                        ],
                                    }
                                )
                            return second
        if procedure_ids:
            # Injected/offline evaluators use the same protocol as native calls.
            errors = procedure_protocol_errors(result.procedure_checks, procedure_ids,
                [str(e.get("evidence_id")) for e in payload["evidence_registry"]])
            if errors:
                raise QualityProtocolError(errors)
            apply_procedure_gaps(result, payload["evidence_registry"])
        if any(gap.kind == "input_projection" for gap in result.gaps):
            raise QualityInputBudgetExceeded("quality_input_projection_incomplete")
        result.caveats = list(dict.fromkeys([*result.caveats, *(gap.reason for gap in result.gaps if gap.kind == "advisory")]))
    except Exception as exc:  # noqa: BLE001 - configurable evaluator fail-open boundary
        from market_scout.agentscope_runtime.search_providers import preserve_control_error
        preserve_control_error(exc)
        if isinstance(exc, (NativeQualityRuntimeMissing, QualityInputBudgetExceeded)):
            raise
        evaluator_failed = True
        protocol_errors = _protocol_errors_from_exception(exc)
        if configurable.quality_evaluation_fail_open:
            if v4_policy_requested:
                rejection_code = (
                    evaluation_input_error
                    or "quality_evaluator_unavailable"
                )
                result = HandoffAssessment(
                    accepted=False,
                    admission_status=AdmissionStatus.REJECTED,
                    relevance=3,
                    source_quality=3,
                    evidence_coverage=3,
                    groundedness=3,
                    missing_information=[rejection_code],
                    follow_up_tasks=[
                        "由 Supervisor 在后续轮次重新触发该任务的质量评估（无需派发新研究任务）"
                    ],
                    hard_rejection_reasons=[rejection_code],
                    reason=(
                        "Quality evaluator unavailable; the research run may "
                        "continue under fail-open policy, but the free-text "
                        "handoff is not admitted."
                    ),
                    evaluator_error=str(exc),
                    protocol_errors=protocol_errors,
                )
            else:
                result = HandoffAssessment(
                    accepted=True,
                    relevance=3,
                    source_quality=3,
                    evidence_coverage=3,
                    groundedness=3,
                    reason=(
                        "Quality evaluator unavailable; accepting under "
                        "legacy fail-open policy."
                    ),
                    evaluator_error=str(exc),
                    protocol_errors=protocol_errors,
                )
        else:
            result = HandoffAssessment(
                accepted=False,
                relevance=1,
                source_quality=1,
                evidence_coverage=1,
                groundedness=1,
                missing_information=["quality_evaluator_unavailable"],
                follow_up_tasks=[
                        "由 Supervisor 在后续轮次重新触发该任务的质量评估（无需派发新研究任务）"
                    ],
                reason=(
                    "Quality evaluator failed under fail-closed policy; the "
                    "handoff is retained but not admitted."
                ),
                evaluator_error=str(exc),
                protocol_errors=protocol_errors,
            )
    result.deterministic_checks = checks
    scores = (result.relevance, result.source_quality, result.evidence_coverage, result.groundedness)
    fail_open_fallback = (
        evaluator_failed and configurable.quality_evaluation_fail_open
    )
    if not checks["passed"] or (
        not fail_open_fallback
        and not scores_meet_runtime_policy(scores, policy)
    ):
        result.accepted = False
        result.admission_status = AdmissionStatus.REJECTED
    if use_v4_contract and resolved_contract is not None:
        valid_requirement_ids = set(
            resolved_contract.requirement_ids()
        )
        valid_evidence_ids = {
            str(item.get("evidence_id"))
            for item in evidence_registry
            if item.get("evidence_id")
        }
        v4_protocol_failures: list[str] = []
        if reduce_decision:
            v4_protocol_failures.extend(
                "unresolved_requirement_gap:" + gap.requirement_id
                for gap in result.gaps
                if gap.kind in {"factual", "conflict"} and gap.requirement_id in exclusive_requirement_ids
            )
            if result.missing_information:
                v4_protocol_failures.append("required_information_missing")
        if (
            evaluator_failed
            and configurable.quality_evaluation_fail_open
        ):
            v4_protocol_failures.append(
                evaluation_input_error or "quality_evaluator_unavailable"
            )
        normalized_coverage: list[RequirementCoverage] = []
        for coverage in result.requirement_coverage:
            if (
                coverage.requirement_id
                in evidence_optional_requirement_ids
                and coverage.requirement_id not in owned_requirement_ids
            ):
                continue
            if (
                coverage.requirement_id not in valid_requirement_ids
                or coverage.requirement_id not in owned_requirement_ids
            ):
                v4_protocol_failures.append(
                    "unknown_requirement_coverage:"
                    f"{coverage.requirement_id}"
                )
                continue
            if coverage.status.value == "supported":
                if (
                    not coverage.evidence_ids
                    or any(
                        evidence_id not in valid_evidence_ids
                        for evidence_id in coverage.evidence_ids
                    )
                ):
                    v4_protocol_failures.append(
                        "supported_requirement_has_invalid_evidence:"
                        f"{coverage.requirement_id}"
                    )
            normalized_coverage.append(coverage)
        result.requirement_coverage = normalized_coverage
        policy_result = resolve_handoff_admission(

            HandoffPolicyInput(
                requested_status=(
                    result.admission_status
                    or (
                        AdmissionStatus.ACCEPTED
                        if result.accepted
                        else AdmissionStatus.REJECTED
                    )
                ),
                requirement_coverage=tuple(
                    result.requirement_coverage
                ),
                caveats=tuple(result.caveats),
                missing_information=tuple(
                    result.missing_information
                ),
                unsupported_claims=tuple(
                    result.unsupported_claims
                ),
                deterministic_checks_passed=bool(
                    checks.get("passed")
                ),
                scores=(
                    result.relevance,
                    result.source_quality,
                    result.evidence_coverage,
                    result.groundedness,
                ),
                dimension_floor=policy.runtime_dimension_floor,
                average_floor=policy.runtime_average_floor,
                caveat_admission_enabled=(
                    configurable.quality_caveat_admission_enabled
                ),
                high_risk=resolved_risk.high_risk,
                evaluator_failed_closed=(
                    evaluator_failed
                    and not configurable.quality_evaluation_fail_open
                ),
                additional_hard_rejection_reasons=tuple(
                    v4_protocol_failures
                ),
            ),
            owned_requirement_ids=owned_requirement_ids,
            hard_requirement_ids=exclusive_requirement_ids,
        )
        result.admission_status = policy_result.admission_status
        result.accepted = policy_result.accepted
        result.caveats = list(policy_result.caveats)
        result.hard_rejection_reasons = list(
            policy_result.hard_rejection_reasons
        )
        if not result.accepted and not result.follow_up_tasks:
            # A hard rejection without Judge follow-ups must still give the
            # Supervisor an actionable, requirement-specific remediation list;
            # otherwise the loop sees "satisfied" prose and stalls.
            result.follow_up_tasks = _deterministic_follow_up_tasks(
                result.hard_rejection_reasons,
                resolved_contract=resolved_contract,
            )
    _attach_quality_provenance(result, configurable, config)
    _record_quality_scores("handoff", result, config)
    return result
