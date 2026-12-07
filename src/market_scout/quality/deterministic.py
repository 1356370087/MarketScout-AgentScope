"""Deterministic quality checks, traceable source counting, and bounded payload projection."""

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


from market_scout.quality.protocol import (
    QualityInputBudgetExceeded,
)

logger = logging.getLogger(__name__)


_URL_RE = re.compile(r"https?://[^\s\]\[()<>\"'`（）；，。；【】]+", re.IGNORECASE)


_TOOL_EXECUTION_FAILED_RE = re.compile(
    r"\btool execution failed\b",
    re.IGNORECASE,
)


_PLAIN_TEXT_ERROR_FIELD_RE = re.compile(
    r"(?:^|[{\[,]\s*)[\"']?(?:error|error_type)[\"']?\s*:\s*"
    r"(?P<value>[^,}\]\r\n]+)",
    re.IGNORECASE | re.MULTILINE,
)


_QUALITY_EVIDENCE_FIELD_LIMITS = {
    "evidence_id": 160,
    "claim": 1_200,
    "supporting_excerpt": 2_400,
    "source_url": 1_000,
    "source_title": 500,
    "source_authority": 100,
    "locator": 300,
    "confidence": 100,
    "conflict_group": 160,
    "security_status": 40,
}


def _local_document_id(record: Mapping[str, Any]) -> str:
    """Extract a document identity from explicit metadata or its controlled URI."""
    value = record.get("document_id")
    if value:
        return str(value)
    for field_name in ("source_uri", "source_url", "url"):
        raw = str(record.get(field_name) or "").strip()
        if not raw:
            continue
        try:
            parsed = urlsplit(raw)
        except ValueError:
            continue
        if parsed.scheme or parsed.netloc:
            continue
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) >= 2 and parts[0] == "documents":
            return parts[1]
    return ""


def _evidence_source_identity(record: Mapping[str, Any]) -> str:
    """Return a stable source identity, collapsing chunks by their document.

    Provenance is label-driven: an explicit ``web`` label (or a legacy
    http(s)-sourced record with a document id) collapses per fetched page via
    its stable document id, while ``local_document`` labels and controlled
    ``/documents/`` URIs collapse per uploaded document. A document id alone
    no longer implies local provenance because web-pipeline records always
    carry one.
    """
    source_type = str(record.get("source_type") or "").casefold()
    document_id = _local_document_id(record)
    if source_type == "local_document":
        if document_id:
            return f"local:{document_id}"
    elif source_type == "web":
        if document_id:
            return f"web:{document_id}"
    elif not source_type and document_id:
        source_url = str(record.get("source_url") or "").strip()
        if source_url.startswith(("http://", "https://")):
            # Legacy web-pipeline record without an explicit label: keep the
            # historical per-page collapsing keyed by its document id.
            return f"web:{document_id}"
        if document_id:
            return f"local:{document_id}"
    for field_name in (
        "source_url",
        "source_uri",
        "final_url",
        "canonical_url",
        "url",
    ):
        value = str(record.get(field_name) or "").strip()
        if value:
            return value
    return ""


def count_traceable_sources(records: Iterable[Mapping[str, Any]]) -> int:
    """Count the same document/page identities at batch, handoff and completion."""
    return len({identity for record in records if (identity := _evidence_source_identity(record))})


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text_blocks: list[str] = []
        for block in content:
            if isinstance(block, str):
                text_blocks.append(block)
            elif isinstance(block, Mapping) and isinstance(block.get("text"), str):
                text_blocks.append(block["text"])
            elif isinstance(getattr(block, "text", None), str):
                text_blocks.append(block.text)
        if text_blocks:
            text = "".join(text_blocks)
        else:
            raise ValueError("Quality evaluator must return JSON text")
    else:
        raise ValueError("Quality evaluator must return JSON text")

    stripped = text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", stripped, re.DOTALL)
    return fenced.group(1).strip() if fenced else stripped


def _resolve_coverage_contract(
    coverage_contract: ResearchCoverageContract | dict[str, Any] | None,
) -> tuple[ResearchCoverageContract | None, str | None]:
    """Parse an optional contract without letting malformed state escape a gate."""
    if isinstance(coverage_contract, ResearchCoverageContract):
        return coverage_contract, None
    if not isinstance(coverage_contract, dict) or not coverage_contract:
        return None, None
    try:
        return ResearchCoverageContract.model_validate(coverage_contract), None
    except (TypeError, ValueError):
        logger.warning(
            "Ignoring malformed research coverage contract at quality boundary",
        )
        return None, "coverage_contract_invalid"


def _json_contains_error_signal(value: Any) -> bool:
    """Return whether structured tool output contains a meaningful error value."""
    def meaningful_error(item: Any) -> bool:
        if item is None or item is False or item == 0:
            return False
        if isinstance(item, str):
            return item.strip().lower() not in {
                "",
                "null",
                "none",
                "false",
                "0",
            }
        return True

    if isinstance(value, Mapping):
        for raw_key, item in value.items():
            key = str(raw_key).strip().lower()
            if key in {"error", "error_type"} and meaningful_error(item):
                return True
            if _json_contains_error_signal(item):
                return True
        return False
    if isinstance(value, list | tuple):
        return any(_json_contains_error_signal(item) for item in value)
    return False


def tool_result_content_has_error(content: Any) -> bool:
    """Detect actual tool failures without treating ``error: null`` as failure."""
    text = str(content or "").strip()
    if not text:
        return False
    try:
        parsed = json.loads(text)
    except (TypeError, json.JSONDecodeError):
        if _TOOL_EXECUTION_FAILED_RE.search(text):
            return True
        for match in _PLAIN_TEXT_ERROR_FIELD_RE.finditer(text):
            value = match.group("value").strip().strip("\"'").strip().lower()
            if value not in {"", "null", "none", "false", "0"}:
                return True
        return False
    return _json_contains_error_signal(parsed)


_PAYLOAD_IDENTITY_KEYS = {
    "admission_status",
    "decision",
    "evidence_id",
    "original_query_sha256",
    "requirement_id",
    "runtime_current_date",
    "schema_version",
    "source_url",
    "status",
}


def _bounded_quality_payload(
    payload: dict[str, Any],
    *,
    max_chars: int,
) -> dict[str, Any]:
    """Bound the complete JSON payload while preserving protocol identifiers."""
    bounded = json.loads(json.dumps(payload, ensure_ascii=False, default=str))
    bounded["input_truncated"] = False
    complete_fields = {"compressed_research", "coverage_contract", "owned_requirements", "task_scope", "task_scope_hash", "source_read_receipts",
                       "evidence_registry", "cumulative_evidence"}

    def encoded_length() -> int:
        return len(json.dumps(bounded, ensure_ascii=False, default=str))

    def string_slots(
        value: Any,
        *,
        parent_key: str = "",
    ) -> list[tuple[Any, Any, str]]:
        slots: list[tuple[Any, Any, str]] = []
        if isinstance(value, dict):
            for key, item in value.items():
                if key in complete_fields:
                    continue
                if (
                    isinstance(item, str)
                    and key not in _PAYLOAD_IDENTITY_KEYS
                    and len(item) > 8
                ):
                    slots.append((value, key, item))
                else:
                    slots.extend(string_slots(item, parent_key=str(key)))
        elif isinstance(value, list):
            for index, item in enumerate(value):
                if (
                    isinstance(item, str)
                    and parent_key not in {
                        "allowed_urls",
                        "owned_requirement_ids",
                        "shared_requirement_ids",
                        "exclusive_requirement_ids",
                        "procedural_requirement_ids",
                        "requirement_ids",
                        "evidence_ids",
                        "evidence_optional_requirement_ids",
                        "failures",
                        "batch_failures",
                        "hard_rejection_reasons",
                        "protocol_errors",
                        "source_urls",
                    }
                    and len(item) > 8
                ):
                    slots.append((value, index, item))
                else:
                    slots.extend(string_slots(item, parent_key=parent_key))
        return slots

    while encoded_length() > max_chars:
        # Evidence is already ordered with cited records first. Evict optional
        # whole records before touching any factual text or the complete handoff.
        removed = False
        for field, stats_field in (("evidence_registry", "evidence_registry_stats"),
                                   ("cumulative_evidence", "cumulative_evidence_stats")):
            records = bounded.get(field, [])
            stats = bounded.get(stats_field, {})
            pinned = max(1, stats.get("explicit_citation_included_count", 0))
            if len(records) > pinned:
                records.pop()
                stats.update(included_count=len(records), truncated=True)
                bounded["input_truncated"] = removed = True
                break
        if removed:
            continue
        slots = string_slots(bounded)
        if not slots:
            break
        container, key, value = max(slots, key=lambda item: len(item[2]))
        excess = encoded_length() - max_chars
        keep = max(8, len(value) - excess - 1)
        replacement = value[:keep] + "…"
        if len(replacement) >= len(value):
            replacement = value[:8]
        container[key] = replacement
        bounded["input_truncated"] = True

    if encoded_length() > max_chars:
        raise QualityInputBudgetExceeded("quality_payload_budget_too_small")
    return bounded


def _quality_activity_dedupe_key(
    research_topic: str,
    tool_results: list[dict[str, Any]],
    config: RuntimeConfig,
) -> str:
    """Build an idempotent key for replaying the same quality evaluation."""
    identity = {
        "evaluation_epoch": config.get("metadata", {}).get(
            "quality_evaluation_epoch"
        ),
        "task_id": config.get("metadata", {}).get("task_id"),
        "research_topic": research_topic,
        "tool_results": tool_results,
    }
    digest = hashlib.sha256(
        json.dumps(
            identity,
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    ).hexdigest()[:24]
    return f"activity:quality:tool-result:{digest}"


def _bounded_evidence_records(
    records: Any,
    *,
    max_chars: int,
    priority_text: str = "",
    requirements: Any = (),
    focus_text: str = "",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return strong, source-diverse evidence as a bounded JSON-native array.

    When a handoff is available, records whose claims or excerpts are actually
    cited by that handoff are placed first. This keeps the outer Judge from
    rejecting a grounded report merely because unrelated registry entries
    consumed the bounded projection.
    """
    if not isinstance(records, list):
        return [], {
            "accepted_count": 0,
            "unique_count": 0,
            "included_count": 0,
            "truncated": False,
        }

    projected_by_identity: dict[tuple[str, ...], dict[str, Any]] = {}
    accepted_count = 0
    for raw_record in records:
        if not isinstance(raw_record, Mapping):
            continue
        if not is_evidence_eligible(dict(raw_record)):
            continue
        accepted_count += 1
        projected: dict[str, Any] = {}
        for field_name, field_limit in _QUALITY_EVIDENCE_FIELD_LIMITS.items():
            value = raw_record.get(field_name)
            if value is None or value == "":
                continue
            if isinstance(value, bool | int | float):
                projected[field_name] = value
            else:
                projected[field_name] = (value if field_name == "locator" else str(value)) if field_name in {"claim", "supporting_excerpt", "locator"} else str(value)[:field_limit]
        normalized_claim = _normalize_evidence_match_text(
            projected.get("claim", "")
        )
        normalized_excerpt = _normalize_evidence_match_text(
            projected.get("supporting_excerpt", "")
        )
        if (
            normalized_claim
            and normalized_excerpt
            and normalized_claim in normalized_excerpt
        ):
            # The excerpt is the stronger audit field and already contains the
            # claim verbatim after normalization.  Keeping both wastes the
            # bounded Judge payload and can evict an explicitly cited record.
            projected.pop("claim", None)
        if not projected:
            continue
        evidence_id = projected.get("evidence_id")
        identity: tuple[str, ...]
        if evidence_id:
            identity = ("evidence_id", str(evidence_id))
        else:
            identity = (
                "content",
                str(projected.get("claim", "")),
                str(projected.get("supporting_excerpt", "")),
                str(projected.get("source_url", "")),
            )
        existing = projected_by_identity.get(identity)
        if existing is None or _evidence_quality_sort_key(
            projected
        ) < _evidence_quality_sort_key(existing):
            projected_by_identity[identity] = projected

    grouped_by_host_page: dict[
        str,
        dict[str, list[dict[str, Any]]],
    ] = {}
    for projected in projected_by_identity.values():
        grouped_by_host_page.setdefault(
            _evidence_source_host(projected),
            {},
        ).setdefault(
            _evidence_source_page(projected),
            [],
        ).append(projected)

    grouped_by_host: dict[str, list[dict[str, Any]]] = {}
    for host, page_groups in grouped_by_host_page.items():
        for page_records in page_groups.values():
            page_records.sort(key=_evidence_quality_sort_key)
        page_order = sorted(
            page_groups,
            key=lambda page: (
                _evidence_quality_sort_key(page_groups[page][0]),
                page,
            ),
        )
        host_records: list[dict[str, Any]] = []
        max_page_records = max(
            (len(page_records) for page_records in page_groups.values()),
            default=0,
        )
        for record_index in range(max_page_records):
            for page in page_order:
                page_records = page_groups[page]
                if record_index < len(page_records):
                    host_records.append(page_records[record_index])
        grouped_by_host[host] = host_records
    host_order = sorted(
        grouped_by_host,
        key=lambda host: (
            _evidence_quality_sort_key(grouped_by_host[host][0]),
            host,
        ),
    )

    # Interleave hosts before taking a second record from any one host. This
    # prevents an early, high-volume source from consuming the complete
    # evaluator budget while retaining quality order inside each host.
    candidate_order: list[dict[str, Any]] = []
    max_host_records = max(
        (len(host_records) for host_records in grouped_by_host.values()),
        default=0,
    )
    for record_index in range(max_host_records):
        for host in host_order:
            host_records = grouped_by_host[host]
            if record_index < len(host_records):
                candidate_order.append(host_records[record_index])

    normalized_priority_text = _normalize_evidence_match_text(priority_text)
    # Exact evidence IDs written into the compressed handoff are a stronger
    # signal than fuzzy claim/excerpt overlap.  Select them first and preserve
    # their first-citation order.  Otherwise a semantically similar, uncited
    # record can consume the bounded payload and make a valid citation look
    # absent to the outer Judge.
    explicit_citation_records = sorted(
        (
            record
            for record in projected_by_identity.values()
            if str(record.get("evidence_id", "")).strip()
            and str(record["evidence_id"]) in priority_text
        ),
        key=lambda record: (
            priority_text.find(str(record["evidence_id"])),
            *_evidence_quality_sort_key(record),
            str(record["evidence_id"]),
        ),
    )
    priority_records: list[dict[str, Any]] = []
    if normalized_priority_text:
        priority_records = sorted(
            (
                record
                for record in projected_by_identity.values()
                if _evidence_text_match_score(
                    record,
                    normalized_priority_text,
                )
                > 0
            ),
            key=lambda record: (
                -_evidence_text_match_score(
                    record,
                    normalized_priority_text,
                ),
                *_evidence_quality_sort_key(record),
                str(record.get("evidence_id", "")),
                str(record.get("source_url", "")),
            ),
        )

    # A high confidence background sentence must not evict the formula or
    # prerequisite that answers the owned question. Citation order stays fixed.
    if requirements:
        from market_scout.quality.planning import prioritize_evidence
        candidate_order = prioritize_evidence(candidate_order, requirements, guidance=focus_text)
        priority_records = []
    projected_records: list[dict[str, Any]] = []
    selected_identities: set[tuple[str, ...]] = set()
    used_chars = 2
    for projected in [
        *explicit_citation_records,
        *priority_records,
        *candidate_order,
    ]:
        identity = _projected_evidence_identity(projected)
        if identity in selected_identities:
            continue
        selected_identities.add(identity)
        encoded = json.dumps(projected, ensure_ascii=False, default=str)
        # json.dumps(list) separates records with ", ".
        separator_chars = 2 if projected_records else 0
        if used_chars + separator_chars + len(encoded) > max_chars:
            continue
        projected_records.append(projected)
        used_chars += separator_chars + len(encoded)

    unique_count = len(projected_by_identity)
    stats = {
        "accepted_count": accepted_count,
        "unique_count": unique_count,
        "included_count": len(projected_records),
        "truncated": len(projected_records) < unique_count,
    }
    if normalized_priority_text:
        priority_identities = {
            _projected_evidence_identity(record)
            for record in priority_records
        }
        included_identities = {
            _projected_evidence_identity(record)
            for record in projected_records
        }
        stats.update({
            "priority_matched_count": len(priority_identities),
            "priority_included_count": len(
                priority_identities & included_identities
            ),
        })
    if priority_text:
        explicit_citation_identities = {
            _projected_evidence_identity(record)
            for record in explicit_citation_records
        }
        included_identities = {
            _projected_evidence_identity(record)
            for record in projected_records
        }
        stats.update({
            "explicit_citation_count": len(
                explicit_citation_identities
            ),
            "explicit_citation_included_count": len(
                explicit_citation_identities & included_identities
            ),
        })
    return projected_records, stats


def _projected_evidence_identity(
    record: Mapping[str, Any],
) -> tuple[str, ...]:
    """Return the stable identity used by the bounded evidence projection."""
    evidence_id = str(record.get("evidence_id", "")).strip()
    if evidence_id:
        return ("evidence_id", evidence_id)
    return (
        "content",
        str(record.get("claim", "")),
        str(record.get("supporting_excerpt", "")),
        str(record.get("source_url", "")),
    )


def _normalize_evidence_match_text(value: Any) -> str:
    """Normalize prose for deterministic quote/claim overlap matching."""
    return " ".join(
        token
        for token in re.findall(r"\w+", str(value).casefold())
        if len(token) > 1
    )


def _evidence_text_match_score(
    record: Mapping[str, Any],
    normalized_priority_text: str,
) -> int:
    """Score whether a projected claim or excerpt is cited in a handoff."""
    best = 0
    for field_name in ("supporting_excerpt", "claim"):
        normalized = _normalize_evidence_match_text(record.get(field_name, ""))
        if not normalized:
            continue
        if len(normalized) >= 40 and normalized in normalized_priority_text:
            best = max(best, 10_000 + min(len(normalized), 2_000))
            continue
        tokens = normalized.split()
        for width in (12, 8, 5):
            if len(tokens) < width:
                continue
            matches = sum(
                1
                for index in range(len(tokens) - width + 1)
                if " ".join(tokens[index : index + width])
                in normalized_priority_text
            )
            if matches:
                best = max(best, width * 100 + min(matches, 99))
                break
    return best


_COMPRESSED_TRUNCATION_MARKER = "[…evaluator budget: content omitted…]"


_DELIVERABLE_SECTION_RE = re.compile(
    r"风险矩阵|检查清单|核对清单|执行摘要|对照表|对比表|比较表|交付|"
    r"上线前|发布前|go-?live|checklist|comparison\s+table|"
    r"risk\s+matrix|executive\s+summary",
    re.IGNORECASE,
)


_REGIONAL_COMPARISON_TABLE_HEADER_RE = re.compile(
    r"^\s*\|"
    r"(?=[^\n]*(?:\bdimension\b|\bregion\b|维度|地区))"
    r"(?=[^\n]*(?:\bchina\b|中国))"
    r"(?=[^\n]*(?:\beu\b|欧盟))"
    r"(?=[^\n]*(?:\bus\b|美国))"
    r"[^\n]*\|\s*$",
    re.IGNORECASE | re.MULTILINE,
)


_COMPRESSED_HEADING_LINE_RE = re.compile(
    r"^\s*(?:#{1,6}\s+\S|\*\*[^*]+\*\*|\d+\.\s+\S)"
)


_COMPRESSED_FINDINGS_START_RE = re.compile(
    r"^\s*(?:#{1,6}\s+|\*\*)?"
    r"(?:fully\s+comprehensive\s+findings|全面研究发现|完整研究发现)"
    r"(?:\*\*)?\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def _compressed_block_plan(full_text: str) -> list[tuple[str, bool]]:
    """Split into blank-line blocks flagged as deliverable-section content.

    A heading block that mentions a deliverable flips the flag for the whole
    section (heading, tables, lists) until the next heading block.
    """
    plan: list[tuple[str, bool]] = []
    deliverable_section = False
    for block in re.split(r"\n\s*\n", full_text):
        matched = bool(
            _DELIVERABLE_SECTION_RE.search(block)
            or _REGIONAL_COMPARISON_TABLE_HEADER_RE.search(block)
        )
        if _COMPRESSED_HEADING_LINE_RE.match(block):
            deliverable_section = matched
        plan.append((block, matched or deliverable_section))
    return plan


def _positional_head_tail(full_text: str, budget: int) -> str:
    """Fit ``full_text`` into ``budget`` chars keeping a head majority plus tail."""
    if budget >= len(full_text):
        return full_text
    marker = _COMPRESSED_TRUNCATION_MARKER
    if budget <= len(marker) + 4:
        return full_text[:budget]
    head_budget = max(0, (budget - len(marker) - 4) * 2 // 3)
    tail_budget = max(0, budget - len(marker) - 4 - head_budget)
    return "\n\n".join(
        (
            full_text[:head_budget],
            marker,
            full_text[len(full_text) - tail_budget:],
        )
    )


def _bound_compressed_research(full_text: str, budget: int) -> str:
    """Fit compressed research into ``budget`` chars, preserving deliverables.

    A plain prefix cut hides exactly the deliverable-format sections (risk
    matrix, checklist, coverage map) the judge must verify, which made judges
    truthfully report deliverables as absent. Keep deliverable-flagged
    sections unconditionally, fill the remaining budget with leading findings
    in document order, and mark each omission; structure-less payloads fall
    back to a positional head+tail cut. ``compressed_research_truncated``
    stays the authoritative protocol flag for the truncation itself.
    """
    if budget >= len(full_text):
        return full_text
    # Compression reports begin with a process trace that the Handoff Judge
    # does not need. Under pressure, start the projection at the explicit
    # findings section so factual tables are not displaced by query history.
    findings_start = _COMPRESSED_FINDINGS_START_RE.search(full_text)
    if findings_start is not None and findings_start.start() > 0:
        full_text = "\n\n".join(
            (
                _COMPRESSED_TRUNCATION_MARKER,
                full_text[findings_start.start():],
            )
        )
        if budget >= len(full_text):
            return full_text
    plan = _compressed_block_plan(full_text)
    if len(plan) <= 2:
        return _positional_head_tail(full_text, budget)

    def render(selected: list[tuple[int, str]]) -> str:
        parts: list[str] = []
        previous_index = -1
        for index, block in sorted(selected):
            if previous_index != -1 and index > previous_index + 1:
                parts.append(_COMPRESSED_TRUNCATION_MARKER)
            parts.append(block)
            previous_index = index
        if selected and max(index for index, _block in selected) < len(plan) - 1:
            parts.append(_COMPRESSED_TRUNCATION_MARKER)
        return "\n\n".join(parts)

    kept = [
        (index, block)
        for index, (block, must_keep) in enumerate(plan)
        if must_keep
    ]
    if not kept:
        return _positional_head_tail(full_text, budget)
    if len(render(kept)) > budget:
        # A very large checklist/table must not force a positional fallback
        # that drops either the factual body or the deliverable itself. Split
        # the scarce budget between the findings prefix and deliverable blocks.
        first_deliverable = min(index for index, _block in kept)
        findings_text = "\n\n".join(
            block
            for index, (block, must_keep) in enumerate(plan)
            if index < first_deliverable and not must_keep
        )
        deliverable_text = "\n\n".join(block for _index, block in kept)
        if not findings_text:
            return _positional_head_tail(deliverable_text, budget)
        available = max(
            0,
            budget - len(_COMPRESSED_TRUNCATION_MARKER) - 4,
        )
        findings_budget = available * 2 // 3
        deliverable_budget = available - findings_budget
        return "\n\n".join(
            (
                _positional_head_tail(findings_text, findings_budget),
                _COMPRESSED_TRUNCATION_MARKER,
                _positional_head_tail(deliverable_text, deliverable_budget),
            )
        )

    # Add only a contiguous document head.  Measuring the rendered candidate
    # includes every omission marker, so a late must-keep table cannot trigger
    # the positional fallback after it was successfully selected.
    fill_exhausted = False
    for index, (block, must_keep) in enumerate(plan):
        if must_keep or fill_exhausted:
            continue
        candidate = [*kept, (index, block)]
        if len(render(candidate)) > budget:
            fill_exhausted = True
            continue
        kept = candidate
    return render(kept)


def _evidence_optional_requirement_ids(
    coverage_contract: ResearchCoverageContract,
) -> tuple[str, ...]:
    """Return process/deliverable requirements that do not need external proof.

    Kind classification happens at contract compilation; the pattern fallback
    inside :func:`is_delegable_requirement` covers legacy payloads that were
    serialized before requirement kinds existed.
    """
    return tuple(
        requirement.requirement_id
        for requirement in coverage_contract.requirements
        if not is_delegable_requirement(requirement)
    )


def _owned_coverage_contract_projection(
    coverage_contract: ResearchCoverageContract,
    owned_requirement_ids: tuple[str, ...],
    *, preserve_scope: bool = False,
) -> dict[str, Any]:
    """Project only this handoff's atomic requirements for the Judge."""
    owned = set(owned_requirement_ids)
    return {
        **({"scope_context": original_requirement_context(coverage_contract)} if preserve_scope else {}),
        "schema_version": coverage_contract.schema_version,
        "original_query_sha256": coverage_contract.original_query_sha256,
        "source_selection": (
            coverage_contract.source_selection.model_dump(mode="json")
            if coverage_contract.source_selection is not None else None
        ),
        "requirements": [
            requirement.model_dump(mode="json")
            for requirement in coverage_contract.requirements
            if requirement.requirement_id in owned
        ],
        "dimensions": [
            {
                "dimension_id": dimension.dimension_id,
                "label": dimension.label,
                # The parent clause is the only place shared attributes
                # (e.g. company roster aspects) survive; without it the
                # Judge sees bare company names and any fact passes.
                "text": dimension.text,
                "requirement_ids": [
                    requirement_id
                    for requirement_id in dimension.requirement_ids
                    if requirement_id in owned
                ],
            }
            for dimension in coverage_contract.dimensions
            if any(
                requirement_id in owned
                for requirement_id in dimension.requirement_ids
            )
        ],
    }


def _evidence_source_host(record: Mapping[str, Any]) -> str:
    """Return a stable host bucket for evaluator evidence diversity."""
    if record.get("source_type") == "local_document" and record.get("document_id"):
        return f"local:{record['document_id']}"
    source_url = str(record.get("source_url", "")).strip()
    if source_url:
        try:
            parsed = urlsplit(source_url)
            hostname = parsed.hostname
        except ValueError:
            hostname = None
        if hostname:
            return hostname.lower().rstrip(".")
    return "<unknown-source>"


def _evidence_source_page(record: Mapping[str, Any]) -> str:
    """Return a query-free page bucket within one evidence source host."""
    if record.get("source_type") == "local_document":
        return str(record.get("chunk_id") or record.get("locator") or "<local-chunk>")
    source_url = str(record.get("source_url", "")).strip()
    if source_url:
        try:
            parsed = urlsplit(source_url)
        except ValueError:
            return "<unknown-page>"
        if parsed.hostname:
            return parsed.path.rstrip("/") or "/"
    return "<unknown-page>"


def _evidence_quality_sort_key(
    record: Mapping[str, Any],
) -> tuple[float, float, int, int, int]:
    """Sort stronger evidence first, preserving prior order for exact ties."""

    def numeric_score(value: Any) -> float:
        try:
            score = float(value)
        except (TypeError, ValueError):
            return 0.0
        return score if score == score else 0.0

    claim = str(record.get("claim", "")).strip()
    excerpt = str(record.get("supporting_excerpt", "")).strip()
    locator = str(record.get("locator", "")).strip()
    return (
        -numeric_score(record.get("source_authority")),
        -numeric_score(record.get("confidence")),
        -int(bool(claim)),
        -int(bool(excerpt)),
        -int(bool(locator)),
    )


def _bounded_tool_results(
    tool_results: list[dict[str, Any]],
    *,
    max_chars: int,
) -> list[dict[str, Any]]:
    """Keep current-batch tool evidence visible without unbounded evaluator input."""
    if not tool_results:
        return []
    per_result_limit = max(256, max_chars // len(tool_results))
    bounded: list[dict[str, Any]] = []
    used_chars = 2
    for result in tool_results:
        projected: dict[str, Any] = {
            "name": str(result.get("name", ""))[:160],
            "content": str(result.get("content", ""))[:per_result_limit],
            "error": bool(result.get("error", False)),
        }
        encoded = json.dumps(projected, ensure_ascii=False, default=str)
        separator_chars = 2 if bounded else 0
        if used_chars + separator_chars + len(encoded) > max_chars:
            available = max(0, max_chars - used_chars - separator_chars - 128)
            projected["content"] = projected["content"][:available]
            encoded = json.dumps(projected, ensure_ascii=False, default=str)
        if used_chars + separator_chars + len(encoded) > max_chars:
            continue
        bounded.append(projected)
        used_chars += separator_chars + len(encoded)
    return bounded


def _source_scoped_tool_result_summaries(
    tool_results: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Hide raw candidates when an exclusive source contract is active.

    Every admitted record from the current batch is already present in the
    source-scoped cumulative evidence registry.  Passing the raw web-pipeline
    JSON as well would reintroduce out-of-scope search candidates and make the
    evaluator treat their mere discovery as a contract violation.
    """
    return [
        {
            "name": str(result.get("name", ""))[:160],
            "content": (
                "Current-batch source content is projected in the "
                "source-scoped cumulative_evidence field; raw candidates "
                "were omitted by policy."
            ),
            "error": bool(result.get("error", False)),
        }
        for result in tool_results
    ]


def deterministic_tool_checks(
    tool_results: list[dict[str, Any]],
    *,
    min_sources: int,
    evidence_registry: list[dict[str, Any]] | None = None,
    coverage_contract: object = None,
) -> dict[str, Any]:
    """Apply cheap checks before trusting an LLM quality decision."""
    evidence = [item for item in tool_results if item.get("name") not in {"think_tool", "ResearchComplete"}]
    contents = [str(item.get("content", "")).strip() for item in evidence]
    combined = "\n".join(contents)
    error_count = sum(
        bool(item.get("error")) or tool_result_content_has_error(content)
        for item, content in zip(evidence, contents)
    )
    fetched_source_urls: set[str] = set()
    structured_evidence_count = 0
    for item in evidence:
        if item.get("name") not in {"web_research", "fetch_url", "search_documents"}:
            continue
        try:
            payload = json.loads(str(item.get("content", "")))
        except (TypeError, json.JSONDecodeError):
            continue
        successful_documents = {
            identity
            for document in payload.get("documents", [])
            if isinstance(document, Mapping)
            and (identity := _evidence_source_identity(document))
        }
        eligible_payload_records = [
            record
            for record in payload.get("evidence", [])
            if is_evidence_eligible(record)
        ]
        evidence_urls = {
            identity
            for record in eligible_payload_records
            if isinstance(record, Mapping)
            and (identity := _evidence_source_identity(record))
            and identity in successful_documents
        }
        fetched_source_urls.update(evidence_urls)
        structured_evidence_count += sum(
            isinstance(record, Mapping)
            and (identity := _evidence_source_identity(record)) in successful_documents
            for record in eligible_payload_records
        )
    cumulative_evidence = [
        record
        for record in (evidence_registry or [])
        if is_evidence_eligible(record)
    ]
    fetched_source_urls.update(
        identity
        for record in cumulative_evidence
        if (identity := _evidence_source_identity(record))
    )
    structured_evidence_count = max(
        structured_evidence_count,
        len(cumulative_evidence),
    )
    source_count = (
        len(fetched_source_urls)
        if any(item.get("name") in {"web_research", "fetch_url", "search_documents"} for item in evidence)
        else len(set(_URL_RE.findall(combined)).union(fetched_source_urls))
    )
    search_used = any(
        classify_tool_name(str(item.get("name", ""))) == "search"
        for item in evidence
    )
    batch_failures: list[str] = []
    if not evidence or not any(contents):
        batch_failures.append("no_nonempty_evidence")
    if evidence and error_count == len(evidence):
        batch_failures.append("all_tools_failed")
    # A failed supplementary fetch does not invalidate accepted evidence.
    # The Judge still checks whether that cumulative evidence covers the topic.
    failures = [] if cumulative_evidence else list(batch_failures)
    required_sources = required_source_count(min_sources, coverage_contract, leaf=True)
    retrieval_used = search_used or any(
        item.get("name") in {"web_research", "fetch_url", "search_documents"}
        for item in evidence
    )
    if retrieval_used and source_count < required_sources:
        failures.append("insufficient_traceable_sources")
    return {
        "passed": not failures,
        "failures": failures,
        "batch_failures": batch_failures,
        "evidence_result_count": len(evidence),
        "error_count": error_count,
        "source_count": source_count,
        "required_source_count": required_sources,
        "configured_min_sources": min_sources,
        "structured_evidence_count": structured_evidence_count,
    }


def _handoff_cited_urls(summary, evidence):
    """Distinguish a bare URL followed by a registered evidence ID from a literal link target."""
    registered = {row.get("evidence_id"): str(row.get("source_url", "")).rstrip("/") for row in evidence}
    urls = set()
    for match in _URL_RE.finditer(summary):
        url = match[0].rstrip(".,;:")
        base, separator, annotation = url.partition("：")
        explicit_target = summary[:match.start()].rstrip().endswith(("(", "<", "`"))
        if separator and not explicit_target:
            ref = re.fullmatch(r"(ev_[a-zA-Z0-9_-]+)(?:(?:原文|引用|摘录|证据|记录|“).*)?", annotation)
            if ref and registered.get(ref[1]) == base.rstrip("/"):
                url = base
        if url:
            urls.add(url)
    return urls


def deterministic_handoff_checks(
    handoff: dict[str, Any],
    *,
    min_sources: int,
    coverage_contract: object = None,
) -> dict[str, Any]:
    """Reject empty handoffs and handoffs without enough traceable sources."""
    compressed = str(handoff.get("compressed_research", "")).strip()
    raw_notes = "\n".join(str(note) for note in handoff.get("raw_notes", []))
    source_scope_enforced = contract_has_source_constraints(
        coverage_contract
    )
    effective_min_sources = required_source_count(min_sources, coverage_contract, leaf=True)
    if source_scope_enforced:
        accepted_evidence: list[Mapping[str, Any]] = [
            record
            for record in source_scoped_evidence_records(
                handoff.get("evidence_registry", []),
                coverage_contract,
            )
        ]
    else:
        accepted_evidence = [
            record
            for record in handoff.get("evidence_registry", [])
            if isinstance(record, Mapping)
            and is_evidence_eligible(dict(record))
        ]
    structured_text = "\n".join(
        f"{record.get('claim', '')}\n{record.get('supporting_excerpt', '')}"
        for record in accepted_evidence
    )
    traced_source_count = count_traceable_sources(accepted_evidence)
    source_count = traced_source_count
    failures: list[str] = []
    candidate_source_urls = _handoff_cited_urls(compressed, accepted_evidence)
    out_of_scope_source_count = 0
    if source_scope_enforced:
        out_of_scope_source_count = sum(
            classify_evidence_source(
                {"source_url": source_url},
                coverage_contract,
            ).source_scope_status
            is not SourceScopeStatus.IN_SCOPE
            for source_url in candidate_source_urls
        )
        if out_of_scope_source_count:
            failures.append("handoff_contains_out_of_scope_source_url")
    if len(compressed) < 200 and len(structured_text) < 200:
        failures.append("handoff_too_short")
    if source_count < effective_min_sources:
        failures.append("insufficient_traceable_sources")
    return {
        "passed": not failures,
        "failures": failures,
        "source_count": source_count,
        "required_source_count": effective_min_sources,
        "configured_min_sources": min_sources,
        "source_scope_enforced": source_scope_enforced,
        "out_of_scope_source_count": out_of_scope_source_count,
    }


def _deterministic_follow_up_tasks(
    hard_rejection_reasons: list[str],
    *,
    resolved_contract: ResearchCoverageContract | None,
) -> list[str]:
    """Translate hard rejection reasons into concrete remediation tasks."""
    texts = {
        requirement.requirement_id: coverage_requirement_display_text(
            resolved_contract,
            requirement,
        )
        for requirement in (
            resolved_contract.requirements if resolved_contract else ()
        )
    }

    def requirement_task(requirement_id: str, action: str) -> str | None:
        text = texts.get(requirement_id, "").strip()
        label = f"{requirement_id}: {text}" if text else requirement_id
        return f"{action} {label}"

    tasks: list[str] = []
    for reason in hard_rejection_reasons:
        if reason.startswith("required_coverage_missing:"):
            requirement_id = reason.split(":", 1)[1]
            task = requirement_task(
                requirement_id,
                "通过权威来源搜索补证需求（产出带来源链接的结构化证据）",
            )
        elif reason.startswith("unknown_requirement_coverage:"):
            requirement_id = reason.split(":", 1)[1]
            task = requirement_task(
                requirement_id,
                "由 Supervisor 携带正确需求 ID 重新评估该交接（不派发研究任务）",
            )
        elif reason == "owned_requirements_missing":
            task = "交接缺少 requirement_ids：由 Supervisor 重新提交交接时附带契约需求 ID（不派发研究任务）"
        elif reason == "deterministic_checks_failed":
            task = "用更多权威来源与可核验链接搜索补证，以满足确定性来源/引用检查"
        elif reason == "unsupported_claims":
            task = "搜索权威来源为无证据支撑的论断补充可引用证据（找不到则移除该论断）"
        elif reason.startswith("score_below_"):
            task = "搜索更权威的一手来源替换弱证据，提升论证充分性后重新提交交接"
        elif reason == "quality_evaluator_failed_closed":
            task = "由 Supervisor 在后续轮次重新触发质量评估（不派发研究任务）"
        else:
            task = None
        if task and task not in tasks:
            tasks.append(task)
    return tasks
