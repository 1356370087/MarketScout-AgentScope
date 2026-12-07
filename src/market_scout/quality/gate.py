"""Runtime quality evaluation for researcher evidence and subagent handoffs (facade).

Cohesive sub-modules:
- ``protocol``: Pydantic assessment schemas, prompts, normalization, and protocol validators
- ``deterministic``: traceable source counting, deterministic checks, and payload bounding
- ``scoring``: policy evaluation, provenance, and tool/handoff admission orchestrators
"""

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
from market_scout.quality.scoring import (
    _attach_quality_provenance,
    _exclusive_requirement_ids,
    _quality_policy,
    _record_quality_scores,
    _worker_budget_telemetry,
    evaluate_subagent_handoff,
    evaluate_tool_results,
)

def get_trace_recorder(*args, **kwargs):
    from market_scout.observability.tracing import get_trace_recorder as get
    return get(*args, **kwargs)

async def publish_task_activity(*args, **kwargs):
    from market_scout.events.task_activity import publish_task_activity as legacy
    return await legacy(*args, **kwargs)

logger = logging.getLogger(__name__)

async def _evaluate_json(*args, **kwargs):
    raise NativeQualityRuntimeMissing("native_quality_evaluator_required")
