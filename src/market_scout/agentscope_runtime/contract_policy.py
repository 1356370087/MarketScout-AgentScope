"""Frozen contract capability switches, read-only schema inventory, and baseline telemetry."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select, text

from market_scout.configuration import RUN_CONFIG_SCHEMA_VERSION

UNRESOLVED_OPERATION_STATES = frozenset({"started", "quarantined", "reserved", "unknown"})
LEGACY_READONLY_CUTOFF_VERSION = 30
TERMINAL_RUN_STATUSES = frozenset({"completed", "failed", "cancelled"})
PENDING_PUBLICATION_STATUSES = frozenset({"queued", "running"})

# Online native recovery explicitly accepts these frozen schema versions
# (note: v17-18 were intermediate pre-native contracts and are not accepted).
SUPPORTED_NATIVE_SCHEMA_VERSIONS: frozenset[int] = frozenset(
    {
        13,
        14,
        15,
        16,
        19,
        20,
        21,
        22,
        23,
        24,
        25,
        26,
        27,
        28,
        29,
        30,
        31,
        32,
        RUN_CONFIG_SCHEMA_VERSION,
    }
)


@dataclass(frozen=True, slots=True)
class ContractCapabilities:
    """Centralized capability switches derived from one frozen schema version."""

    schema_version: int
    resumable_native: bool
    legacy_readonly_candidate: bool
    modern_contract: bool
    preserve_scope: bool
    reference_only_handoff_repair: bool
    task_scopes: bool
    quality_scope_error_boundary: bool
    delegated_questions: bool
    traceable_source_floor: bool
    quality_enforced: bool
    main_handoff_repair: bool
    require_admitted_evidence_for_report: bool
    stable_compression_reference_date: bool
    page_limit_is_process: bool
    source_read_receipts: bool
    context_policy_manifest: bool
    located_segments: bool
    deterministic_first_tool_batch: bool

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def is_supported_native_schema_version(version: int) -> bool:
    """Return whether online native RunConfig.restore() accepts this schema version."""
    return version in SUPPORTED_NATIVE_SCHEMA_VERSIONS


def extract_schema_version(source: Any, *, default: int = 0) -> int:
    """Extract run_config_schema_version from RuntimeConfig, RunConfig, or snapshot."""
    if isinstance(source, int) and not isinstance(source, bool):
        return source
    if source is None:
        return default
    if hasattr(source, "compatibility_projection") and callable(
        source.compatibility_projection
    ):
        source = source.compatibility_projection()
    elif hasattr(source, "application") and isinstance(
        getattr(source, "application"), dict
    ):
        source = {"application": source.application}
    if not isinstance(source, dict):
        return default
    candidates = [
        source.get("metadata"),
        (source.get("contract") or {}).get("metadata")
        if isinstance(source.get("contract"), dict)
        else None,
        (
            (
                (source.get("application") or {}).get("configuration") or {}
            ).get("contract")
            or {}
        ).get("metadata")
        if isinstance(source.get("application"), dict)
        else None,
    ]
    for metadata in candidates:
        if isinstance(metadata, dict) and metadata.get("run_config_schema_version") is not None:
            try:
                return int(metadata["run_config_schema_version"])
            except (TypeError, ValueError):
                return default
    return default


def contract_capabilities(
    source: Any,
    *,
    default_version: int = 0,
    cutoff_version: int = LEGACY_READONLY_CUTOFF_VERSION,
) -> ContractCapabilities:
    """Resolve all contract-version capability switches from one authoritative source."""
    version = extract_schema_version(source, default=default_version)
    return ContractCapabilities(
        schema_version=version,
        resumable_native=is_supported_native_schema_version(version),
        legacy_readonly_candidate=version < cutoff_version,
        modern_contract=version >= 18,
        preserve_scope=version >= 20,
        reference_only_handoff_repair=version >= 20,
        task_scopes=version >= 21,
        quality_scope_error_boundary=version >= 21,
        delegated_questions=version >= 22,
        traceable_source_floor=version >= 22,
        quality_enforced=version >= 23,
        main_handoff_repair=version >= 25,
        require_admitted_evidence_for_report=version >= 25,
        stable_compression_reference_date=version >= 27,
        page_limit_is_process=version >= 28,
        source_read_receipts=version >= 30,
        context_policy_manifest=version >= 31,
        located_segments=version >= 32,
        deterministic_first_tool_batch=version >= 33,
    )


def validate_restore_overrides(
    schema_version: int,
    contract: dict[str, Any],
    overrides: dict[str, Any] | None,
) -> None:
    """Reject runtime overrides that would alter frozen contract semantics on resume."""
    if not overrides:
        return
    caps = contract_capabilities(schema_version)
    configurable = contract.get("configurable") or {}
    for key, value in overrides.items():
        if (
            not caps.context_policy_manifest
            and key == "context_compression_strategy"
            and value != "rolling_v1"
        ):
            raise ValueError(f"frozen configuration conflict: {key}")
        if (
            not caps.delegated_questions
            and key == "research_execution_strategy"
            and value != "delegated"
        ):
            raise ValueError(f"frozen configuration conflict: {key}")
        if (
            schema_version == 13
            and key in {"async_research_mode", "team_execution_mode"}
            and value
            != {"async_research_mode": "collaborator", "team_execution_mode": "direct"}[
                key
            ]
        ):
            raise ValueError(f"frozen configuration conflict: {key}")
        if key in configurable and value != configurable[key]:
            raise ValueError(f"frozen configuration conflict: {key}")


def _is_paid_or_external_operation(op: dict[str, Any]) -> bool:
    kind = str(op.get("kind") or "")
    if kind in {"gateway:model", "model_attempt"} or kind.startswith("model:"):
        return True
    reservation = op.get("reservation") or {}
    return bool(
        isinstance(reservation, dict)
        and (
            reservation.get("cost_micro_usd")
            or reservation.get("model_calls")
            or reservation.get("tool_calls")
        )
    )


def _pending_publications_for_run(run_id: str, runs_dir: Path | None) -> list[str]:
    if runs_dir is None:
        return []
    from market_scout.report.publication_store import PublicationJobStore

    try:
        jobs = PublicationJobStore(run_id, runs_dir=runs_dir).list()
    except (OSError, ValueError):
        return []
    return [
        job.publication_id
        for job in jobs
        if str(job.status) in PENDING_PUBLICATION_STATUSES
    ]


async def inventory_recovery_store(
    store: Any,
    *,
    runs_dir: Path | str | None = None,
    cutoff_version: int = LEGACY_READONLY_CUTOFF_VERSION,
) -> dict[str, Any]:
    """Read-only inventory of persisted runs grouped by run_config_schema_version.

    Never writes to the database or filesystem. Classifies each schema bucket
    into current_supported, readonly_archive_ready, drain_required, or
    unsupported_schema, and emits actionable drain guidance for legacy runs
    that still have active execution, pending approvals, unresolved paid
    operations, or pending publication jobs.
    """
    from market_scout.agentscope_runtime.recovery_store import provisional_gateway_cost
    from market_scout.api.retention import is_purging_snapshot

    resolved_runs_dir = Path(runs_dir) if runs_dir is not None else None
    async with store.engine.connect() as conn:
        run_rows = (
            (
                await conn.execute(
                    select(
                        store.runs.c.run_id,
                        store.runs.c.user_id,
                        store.runs.c.snapshot,
                    )
                )
            )
            .mappings()
            .all()
        )
        op_rows = (
            (
                await conn.execute(
                    select(
                        store.ops.c.run_id,
                        store.ops.c.key,
                        store.ops.c.kind,
                        store.ops.c.state,
                        store.ops.c.result,
                        store.ops.c.reservation,
                        store.ops.c.actual,
                    )
                )
            )
            .mappings()
            .all()
        )
        decision_rows = (
            (
                await conn.execute(
                    select(
                        store.decisions.c.run_id,
                        store.decisions.c.command_id,
                        store.decisions.c.action_id,
                        store.decisions.c.state,
                    ).where(store.decisions.c.state == "pending")
                )
            )
            .mappings()
            .all()
        )

    unresolved_ops_by_run: dict[str, list[dict[str, Any]]] = {}
    for op in op_rows:
        op_dict = dict(op)
        state = str(op_dict.get("state") or "")
        provisional = provisional_gateway_cost(op_dict)
        if (
            state in UNRESOLVED_OPERATION_STATES and _is_paid_or_external_operation(op_dict)
        ) or provisional is not None:
            unresolved_ops_by_run.setdefault(str(op_dict["run_id"]), []).append(
                {
                    "key": op_dict["key"],
                    "kind": op_dict["kind"],
                    "state": state,
                    "provisional_cost_micro_usd": provisional,
                }
            )

    pending_decisions_by_run: dict[str, list[str]] = {}
    for dec in decision_rows:
        pending_decisions_by_run.setdefault(str(dec["run_id"]), []).append(
            str(dec["action_id"])
        )

    buckets: dict[str, dict[str, Any]] = {}
    drain_items: list[dict[str, Any]] = []

    for row in run_rows:
        run_id = str(row["run_id"])
        snapshot = row["snapshot"] if isinstance(row["snapshot"], dict) else {}
        raw_version = extract_schema_version(snapshot, default=-1)
        version_key = str(raw_version) if raw_version >= 0 else "unknown"
        caps = (
            contract_capabilities(raw_version, cutoff_version=cutoff_version)
            if raw_version >= 0
            else None
        )
        bucket = buckets.setdefault(
            version_key,
            {
                "schema_version": raw_version if raw_version >= 0 else None,
                "supported_online": bool(caps and caps.resumable_native),
                "below_cutoff": raw_version < cutoff_version,
                "total_runs": 0,
                "terminal_runs": 0,
                "active_runs": 0,
                "waiting_approval_runs": 0,
                "unresolved_paid_runs": 0,
                "pending_publication_runs": 0,
                "purging_runs": 0,
                "disposition": "current_supported",
            },
        )
        bucket["total_runs"] += 1
        status = str(snapshot.get("status") or "unknown")
        is_terminal = status in TERMINAL_RUN_STATUSES
        is_purging = is_purging_snapshot(snapshot)
        has_waiting = (
            status == "waiting"
            or snapshot.get("pending") is not None
            or bool(snapshot.get("approvals"))
            or bool(pending_decisions_by_run.get(run_id))
        )
        is_active = (not is_terminal) and (not has_waiting)
        unresolved_ops = unresolved_ops_by_run.get(run_id, [])
        pending_pubs = _pending_publications_for_run(run_id, resolved_runs_dir)

        if is_terminal:
            bucket["terminal_runs"] += 1
        if is_active:
            bucket["active_runs"] += 1
        if has_waiting:
            bucket["waiting_approval_runs"] += 1
        if unresolved_ops:
            bucket["unresolved_paid_runs"] += 1
        if pending_pubs:
            bucket["pending_publication_runs"] += 1
        if is_purging:
            bucket["purging_runs"] += 1

        if raw_version < cutoff_version:
            actions: list[str] = []
            if is_active:
                actions.append("await_or_cancel_active_run")
            if has_waiting:
                actions.append("resolve_pending_approval")
            if unresolved_ops:
                actions.append("reconcile_unresolved_paid_operation")
            if pending_pubs:
                actions.append("wait_for_pending_publication")
            if actions:
                drain_items.append(
                    {
                        "run_id": run_id,
                        "user_id": str(row["user_id"]),
                        "schema_version": raw_version if raw_version >= 0 else None,
                        "status": status,
                        "unresolved_operations": unresolved_ops,
                        "pending_publications": pending_pubs,
                        "drain_actions": actions,
                    }
                )

    for bucket in buckets.values():
        has_blockers = any(
            bucket[field] > 0
            for field in (
                "active_runs",
                "waiting_approval_runs",
                "unresolved_paid_runs",
                "pending_publication_runs",
            )
        )
        if not bucket["supported_online"]:
            bucket["disposition"] = (
                "drain_required" if has_blockers else "unsupported_schema"
            )
        elif bucket["below_cutoff"]:
            bucket["disposition"] = (
                "drain_required" if has_blockers else "readonly_archive_ready"
            )
        else:
            bucket["disposition"] = "current_supported"

    ordered_versions = [
        buckets[key]
        for key in sorted(
            buckets,
            key=lambda k: (1, 0) if k == "unknown" else (0, int(k)),
        )
    ]
    return {
        "schema_version": 1,
        "read_only": True,
        "current_schema_version": RUN_CONFIG_SCHEMA_VERSION,
        "cutoff_version": cutoff_version,
        "supported_online_versions": sorted(SUPPORTED_NATIVE_SCHEMA_VERSIONS),
        "total_runs": len(run_rows),
        "safe_to_mark_legacy_readonly": len(drain_items) == 0,
        "versions": ordered_versions,
        "drain_guidance": sorted(
            drain_items, key=lambda item: (item["schema_version"] or -1, item["run_id"])
        ),
    }


async def inventory_contract_versions(
    database_url: str,
    *,
    schema: str | None = None,
    runs_dir: Path | str | None = None,
    cutoff_version: int = LEGACY_READONLY_CUTOFF_VERSION,
    engine_kwargs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Connect read-only to a RecoveryStore URL and produce a schema inventory report."""
    from market_scout.agentscope_runtime.recovery_store import RecoveryStore

    kwargs = dict(engine_kwargs or {})
    if schema and database_url.startswith("postgresql"):
        connect_args = dict(kwargs.get("connect_args") or {})
        server_settings = dict(connect_args.get("server_settings") or {})
        server_settings.setdefault("search_path", schema)
        connect_args["server_settings"] = server_settings
        kwargs["connect_args"] = connect_args
    store = RecoveryStore(database_url, engine_kwargs=kwargs or None)
    try:
        if schema and database_url.startswith("postgresql"):
            async with store.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        return await inventory_recovery_store(
            store, runs_dir=runs_dir, cutoff_version=cutoff_version
        )
    finally:
        await store.aclose()


def _percentile(values: list[float], ratio: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, math.ceil(len(ordered) * ratio) - 1))
    return round(ordered[index], 4)


def summarize_role_purpose_baseline(
    operations: list[dict[str, Any]],
    *,
    events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Aggregate model call counts, tokens, cost, and latency by (role, purpose)."""
    meta_by_key: dict[str, dict[str, Any]] = {}
    for event in events or []:
        payload = event.get("payload") if isinstance(event, dict) else None
        if isinstance(payload, dict) and payload.get("type") == "research.operation_started":
            op_key = str(payload.get("operation_key") or "")
            if op_key:
                meta_by_key[op_key] = payload

    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for op in operations:
        if not isinstance(op, dict):
            continue
        kind = str(op.get("kind") or "")
        if not (kind in {"gateway:model", "model_attempt"} or kind.startswith("model:")):
            continue
        meta = meta_by_key.get(str(op.get("key") or ""), {})
        role = str(op.get("role") or meta.get("agent_role") or "unknown")
        purpose = str(
            op.get("purpose")
            or meta.get("purpose")
            or (kind.split(":", 1)[1] if ":" in kind else kind)
            or "unspecified"
        )
        bucket = groups.setdefault(
            (role, purpose),
            {
                "role": role,
                "purpose": purpose,
                "calls": 0,
                "committed_calls": 0,
                "unknown_calls": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cost_micro_usd": 0,
                "missing_cost_calls": 0,
                "_latencies": [],
            },
        )
        bucket["calls"] += 1
        state = str(op.get("state") or "")
        if state == "committed":
            bucket["committed_calls"] += 1
        elif state in UNRESOLVED_OPERATION_STATES:
            bucket["unknown_calls"] += 1
        actual = op.get("actual") if isinstance(op.get("actual"), dict) else {}
        if isinstance(actual.get("input_tokens"), (int, float)):
            bucket["input_tokens"] += int(actual["input_tokens"])
        if isinstance(actual.get("output_tokens"), (int, float)):
            bucket["output_tokens"] += int(actual["output_tokens"])
        if isinstance(actual.get("cost_micro_usd"), (int, float)):
            bucket["cost_micro_usd"] += int(actual["cost_micro_usd"])
        elif state == "committed":
            bucket["missing_cost_calls"] += 1
        latency = (
            op.get("elapsed_seconds")
            if isinstance(op.get("elapsed_seconds"), (int, float))
            else actual.get("elapsed_seconds")
            if isinstance(actual.get("elapsed_seconds"), (int, float))
            else None
        )
        if latency is not None:
            bucket["_latencies"].append(float(latency))

    rows = []
    for key in sorted(groups):
        row = dict(groups[key])
        latencies = row.pop("_latencies")
        row["latency_samples"] = len(latencies)
        row["latency_p50_seconds"] = _percentile(latencies, 0.50)
        row["latency_p95_seconds"] = _percentile(latencies, 0.95)
        rows.append(row)
    return {
        "schema_version": 1,
        "total_calls": sum(r["calls"] for r in rows),
        "total_cost_micro_usd": sum(r["cost_micro_usd"] for r in rows),
        "by_role_purpose": rows,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="冻结契约能力查询与只读历史版本盘点工具"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    inv = sub.add_parser(
        "inventory",
        help="只读盘点数据库中各 run_config_schema_version 的运行状态与排空指引",
    )
    inv.add_argument("--database-url", required=True, help="恢复账本数据库连接串（SQLite 或 PostgreSQL）")
    inv.add_argument("--schema", default=None, help="PostgreSQL 恢复 schema（如 agentscope_runtime）")
    inv.add_argument("--runs-dir", type=Path, default=None, help="运行工件目录，用于只读核查待发布任务")
    inv.add_argument(
        "--cutoff-version",
        type=int,
        default=LEGACY_READONLY_CUTOFF_VERSION,
        help="归档为只读通道的历史版本分界（默认 30）",
    )
    cap = sub.add_parser("capabilities", help="输出指定冻结契约版本的能力开关矩阵")
    cap.add_argument(
        "--version",
        type=int,
        default=RUN_CONFIG_SCHEMA_VERSION,
        help="run_config_schema_version 版本号",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "capabilities":
        print(
            json.dumps(
                contract_capabilities(args.version).as_dict(),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    report = asyncio.run(
        inventory_contract_versions(
            args.database_url,
            schema=args.schema,
            runs_dir=args.runs_dir,
            cutoff_version=args.cutoff_version,
        )
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["safe_to_mark_legacy_readonly"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
