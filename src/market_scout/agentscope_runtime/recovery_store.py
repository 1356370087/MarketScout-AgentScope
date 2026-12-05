"""Transactional M6 run checkpoints, operation receipts, decisions and outbox.

PostgreSQL uses the runtime schema; demo mode uses a separate SQLite database.
The run row owns the business lease. Native MessageBus session locks continue
to own session scheduling, not business result commits.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy import (
    JSON,
    Column,
    Float,
    Integer,
    MetaData,
    String,
    Table,
    and_,
    delete,
    insert,
    literal_column,
    select,
    text,
    update,
)
from sqlalchemy.ext.asyncio import create_async_engine

from market_scout.agentscope_runtime.research_pipeline import ResearchSnapshot
from market_scout.budgets import (
    BudgetDimension,
    BudgetExhausted,
    DeadlineExceeded,
)


class FenceLost(RuntimeError):
    """An expired executor must not mutate the run."""


class UnknownOperation(RuntimeError):
    """An external effect needs reconciliation, never automatic repetition."""


class RecoveryConflict(ValueError):
    """An idempotency key or revision was reused with different content."""


@dataclass(frozen=True)
class RunLease:
    run_id: str
    user_id: str
    owner: str
    fence: int


def digest(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


def provisional_gateway_cost(op):
    """Return a conservative hold that an uncertain receipt cannot confirm as spend."""
    receipt = op["result"] or {}
    outcome = receipt.get("outcome") or {}
    if (op["kind"] == "gateway:model" and op["state"] == "committed" and not receipt.get("usage_correction")
            and (receipt.get("status") == "uncertain" or outcome.get("status") == "uncertain")
            and outcome.get("response_cost_usd") is None):
        return (op["actual"] or {}).get("cost_micro_usd")
    return None


def _no_credentials(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key.lower() in {
                "api_key",
                "apikey",
                "apikeys",
                "access_token",
                "refresh_token",
                "authorization",
                "secret_key",
            }:
                if isinstance(item, str) and item.startswith(("credential:", "os.environ/")):
                    continue
                raise ValueError(
                    "checkpoint contains a credential field; use a reference"
                )
            _no_credentials(item)
    elif isinstance(value, list):
        for item in value:
            _no_credentials(item)


class RecoveryStore:
    """Every business write checks the same run fence inside its transaction."""

    def __init__(self, url, *, engine_kwargs=None):
        self.engine = create_async_engine(url, **(engine_kwargs or {}))
        self.commit_guard = None
        self.meta = MetaData()
        self.runs = Table(
            "as_recovery_runs",
            self.meta,
            Column("run_id", String, primary_key=True),
            Column("user_id", String, nullable=False),
            Column("version", Integer, nullable=False),
            Column("engine", String, nullable=False),
            Column("revision", Integer, nullable=False),
            Column("snapshot", JSON, nullable=False),
            Column("owner", String),
            Column("fence", Integer, nullable=False),
            Column("expires", Float, nullable=False),
            Column("limits", JSON, nullable=False),
            Column("used", JSON, nullable=False),
            Column("reserved", JSON, nullable=False),
            Column("deadline", Float),
            Column("task_ids", JSON, nullable=False),
        )
        self.ops = Table(
            "as_recovery_operations",
            self.meta,
            Column("run_id", String, primary_key=True),
            Column("key", String, primary_key=True),
            Column("input_digest", String, nullable=False),
            Column("kind", String, nullable=False),
            Column("state", String, nullable=False),
            Column("replay_safe", Integer, nullable=False),
            Column("fence", Integer, nullable=False),
            Column("result", JSON),
            Column("reservation", JSON, nullable=False),
            Column("actual", JSON),
        )
        self.outbox = Table(
            "as_recovery_outbox",
            self.meta,
            Column("run_id", String, primary_key=True),
            Column("event_id", String, primary_key=True),
            Column("sequence", Integer, nullable=False),
            Column("payload", JSON, nullable=False),
        )
        self.decisions = Table(
            "as_recovery_decisions",
            self.meta,
            Column("run_id", String, primary_key=True),
            Column("command_id", String, primary_key=True),
            Column("action_id", String, nullable=False),
            Column("payload", JSON, nullable=False),
            Column("state", String, nullable=False),
        )
        self.cursors = Table(
            "as_recovery_cursors",
            self.meta,
            Column("run_id", String, primary_key=True),
            Column("consumer", String, primary_key=True),
            Column("sequence", Integer, nullable=False),
        )
        from .context_archive import archive_tables
        self.context_blocks, self.context_segments = archive_tables(self.meta)

    async def create_tables(self):
        async with self.engine.begin() as conn:
            if conn.dialect.name == "postgresql":
                from .row_identity import prepare_runtime_row_ids
                # The ledger's public receipts and queries use its business keys.
                # PostgreSQL supplies the physical row ID independently on insert.
                await conn.run_sync(prepare_runtime_row_ids, self.meta.tables, self.meta.create_all)
            else:
                await conn.run_sync(self.meta.create_all)

    async def research_progress(self, lease, patch=None):
        """Share research facts under the same run fence as operation receipts."""
        from market_scout.agentscope_runtime.efficiency import (
            merge_progress,
            progress_summary,
        )

        key = "research:progress"
        async with self.transaction(lease) as (conn, run):
            row = (await conn.execute(select(self.ops.c.result).where(
                self.ops.c.run_id == lease.run_id, self.ops.c.key == key))).first()
            state = dict(row[0] or {}) if row else {}
            if patch is None:
                return state
            state = merge_progress(state, patch)
            _no_credentials(state)
            if row:
                await conn.execute(update(self.ops).where(self.ops.c.run_id == lease.run_id,
                    self.ops.c.key == key).values(result=state, fence=lease.fence))
            else:
                await conn.execute(insert(self.ops).values(run_id=lease.run_id, key=key,
                    input_digest=digest({"key": key}), kind="research_progress", state="committed",
                    replay_safe=1, fence=lease.fence, result=state, reservation={}, actual={}))
            await self._event(conn, run, "research.progress", {
                "progress": progress_summary(state, run["snapshot"].get("coverage_contract", {})),
            })
            return state

    async def research_progress_view(self, run_id, user_id):
        """Read terminal or active progress through the normal owner boundary."""
        await self.load(run_id, user_id)
        async with self.engine.connect() as conn:
            value = await conn.scalar(select(self.ops.c.result).where(
                self.ops.c.run_id == run_id, self.ops.c.key == "research:progress"))
        return value or {}

    async def aclose(self):
        await self.engine.dispose()

    async def _now(self, conn):
        sql = (
            "SELECT EXTRACT(EPOCH FROM clock_timestamp())"
            if conn.dialect.name == "postgresql"
            else "SELECT (julianday('now') - 2440587.5) * 86400.0"
        )
        return float(await conn.scalar(text(sql)))

    @staticmethod
    def _clock(conn):
        return literal_column(
            "EXTRACT(EPOCH FROM clock_timestamp())"
            if conn.dialect.name == "postgresql"
            else "(julianday('now') - 2440587.5) * 86400.0"
        )

    async def create_run(
        self, user_id, snapshot: ResearchSnapshot, *, limits=None, deadline=None
    ):
        body = snapshot.model_dump(mode="json")
        _no_credentials(body)
        known = {dimension.value for dimension in BudgetDimension}
        if set(limits or {}) - known or any(v < 0 for v in (limits or {}).values()):
            raise ValueError("invalid six-dimensional budget limits")
        async with self.engine.begin() as conn:
            await conn.execute(
                insert(self.runs).values(
                    run_id=snapshot.run_id,
                    user_id=user_id,
                    version=1,
                    engine="agentscope",
                    revision=0,
                    snapshot=body,
                    owner=None,
                    fence=0,
                    expires=0,
                    limits=limits or {},
                    used={},
                    reserved={},
                    deadline=deadline,
                    task_ids=[],
                )
            )

    async def create_from_config(self, user_id, run_id, run_config, *, messages=(), application=None):
        """Reuse project budget configuration while keeping one SQL authority."""
        import time

        from market_scout.budgets import budget_policy_from_config
        from market_scout.configuration import Configuration

        cfg = Configuration(
            **{name: run_config.get(name) for name in Configuration.model_fields}
        )
        policy = budget_policy_from_config(cfg)
        limits = {
            item.value: policy.limit_for(item)
            for item in BudgetDimension
            if policy and policy.limit_for(item) is not None
        }
        if cfg.max_run_cost_micro_usd is not None:
            # Native SQL accounting also supplies the remaining LiteLLM Run Key budget.
            limits["cost_micro_usd"] = cfg.max_run_cost_micro_usd
        state = ResearchSnapshot(
            run_id=run_id,
            config_fingerprint=run_config.compatibility_projection()["metadata"][
                "run_config_fingerprint"
            ],
            messages=list(messages),
            application=application or {},
        )
        await self.create_run(
            user_id,
            state,
            limits=limits,
            deadline=time.time() + cfg.run_deadline_seconds
            if cfg.run_deadline_seconds
            else None,
        )
        return state

    async def load(self, run_id, user_id):
        async with self.engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        select(self.runs).where(
                            self.runs.c.run_id == run_id, self.runs.c.user_id == user_id
                        )
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            raise KeyError("run not found")
        if row["version"] != 1 or row["engine"] != "agentscope":
            raise ValueError("unsupported checkpoint version or engine")
        body = row["snapshot"]
        if set(body) - set(ResearchSnapshot.model_fields):
            raise ValueError("checkpoint has unknown version fields")
        return ResearchSnapshot.model_validate(body), row["revision"]

    async def acquire(self, run_id, user_id, *, owner=None, ttl=30):
        if ttl <= 0:
            raise ValueError("lease TTL must be positive")
        owner = owner or uuid4().hex
        async with self.engine.begin() as conn:
            now = self._clock(conn)
            row = (
                await conn.execute(
                    update(self.runs)
                    .where(
                        self.runs.c.run_id == run_id,
                        self.runs.c.user_id == user_id,
                        self.runs.c.expires <= now,
                    )
                    .values(owner=owner, fence=self.runs.c.fence + 1, expires=now + ttl)
                    .returning(self.runs.c.fence)
                )
            ).first()
        if row is None:
            raise FenceLost("run already owned or not visible")
        return RunLease(run_id, user_id, owner, row[0])

    def _identity(self, lease):
        return and_(
            self.runs.c.run_id == lease.run_id,
            self.runs.c.user_id == lease.user_id,
            self.runs.c.owner == lease.owner,
            self.runs.c.fence == lease.fence,
            self.runs.c.version == 1,
            self.runs.c.engine == "agentscope",
        )

    @asynccontextmanager
    async def transaction(self, lease):
        async with self.engine.begin() as conn:
            now = self._clock(conn)
            row = (
                (
                    await conn.execute(
                        update(self.runs)
                        .where(self._identity(lease), self.runs.c.expires > now)
                        .values(revision=self.runs.c.revision + 1)
                        .returning(*self.runs.c)
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise FenceLost("expired or superseded run fence")
            if self.commit_guard is not None:
                await self.commit_guard(conn)
            yield conn, dict(row)

    async def renew(self, lease, ttl=30):
        async with self.transaction(lease) as (conn, _row):
            await conn.execute(
                update(self.runs)
                .where(self._identity(lease))
                .values(expires=await self._now(conn) + ttl)
            )

    async def release(self, lease):
        async with self.engine.begin() as conn:
            await conn.execute(
                update(self.runs)
                .where(self._identity(lease))
                .values(expires=0, owner=None)
            )

    async def _event(self, conn, row, kind, payload, event_id=None):
        event_id = event_id or uuid4().hex
        await conn.execute(
            insert(self.outbox).values(
                run_id=row["run_id"],
                event_id=event_id,
                sequence=row["revision"],
                payload={"event_id": event_id, "type": kind, "timestamp": await self._now(conn), **payload},
            )
        )

    async def save(
        self, lease, snapshot, *, expected_revision=None, command_id=None, limits=None
    ):
        body = snapshot.model_dump(mode="json")
        _no_credentials(body)
        if snapshot.run_id != lease.run_id:
            raise RecoveryConflict("checkpoint run mismatch")
        async with self.transaction(lease) as (conn, row):
            if body["config_fingerprint"] != row["snapshot"]["config_fingerprint"]:
                raise RecoveryConflict("frozen configuration changed")
            version = body.get("application", {}).get("configuration", {}).get("contract", {}).get("metadata", {}).get("run_config_schema_version", 18)
            if (version >= 21 and body.get("revision_count") == row["snapshot"].get("revision_count")
                    and "research_supervisor" in {body.get("inflight"), row["snapshot"].get("inflight")}):
                # A stage exception must not overwrite already collected handoffs
                # with the older stage-entry snapshot.
                merged = {item["task_id"]: item for item in row["snapshot"].get("findings", [])}
                merged.update({item["task_id"]: item for item in body.get("findings", [])})
                body["findings"] = snapshot.findings = list(merged.values())
            if (
                expected_revision is not None
                and row["revision"] != expected_revision + 1
            ):
                raise RecoveryConflict("checkpoint revision changed")
            from .execution_budget import APPROVAL_STAGE, validate_extension

            old_control = row["snapshot"].get("application", {}).get("execution_budget", {})
            control = body.setdefault("application", {}).setdefault("execution_budget", {}) if (
                old_control or body.get("application", {}).get("execution_budget")
                or (body.get("pending") or {}).get("stage") == APPROVAL_STAGE
            ) else None
            if control is not None and old_control.get("research_closing_reason"):
                control["research_closing_reason"] = old_control["research_closing_reason"]
            pending = body.get("pending")
            if pending and pending["stage"] == APPROVAL_STAGE:
                if (row["snapshot"].get("pending") or {}).get("id") != pending["id"]:
                    unknown = await conn.scalar(select(self.ops.c.key).where(
                        self.ops.c.run_id == lease.run_id, self.ops.c.state != "committed",
                        self.ops.c.kind.in_(["gateway:model", "gateway:tool", "tool"]) | self.ops.c.kind.like("model:%"),
                    ).limit(1))
                    if unknown:
                        raise UnknownOperation(unknown)
                    remaining = max(0, (row["deadline"] or await self._now(conn)) - await self._now(conn))
                    pending["payload"]["remaining_seconds"] = remaining
                    control["pause"] = {"action_id": pending["id"], "remaining_seconds": remaining,
                                        "paused_at": await self._now(conn)}
                else:
                    control["pause"] = old_control["pause"]
            old_pending = row["snapshot"].get("pending") or {}
            if command_id and old_pending.get("stage") == APPROVAL_STAGE:
                command = (await conn.execute(select(self.decisions).where(
                    self.decisions.c.run_id == lease.run_id, self.decisions.c.command_id == command_id,
                    self.decisions.c.state == "pending",
                ))).mappings().one()
                decision_payload = command["payload"]
                granted = validate_extension(old_pending, decision_payload["action"],
                    decision_payload.get("expected_version"), decision_payload.get("extension_seconds"))
                pause = old_control["pause"]
                if command["action_id"] != pause["action_id"]:
                    raise RecoveryConflict("report time decision targets another pause")
                now = await self._now(conn)
                if decision_payload["action"] != "cancel":
                    await conn.execute(update(self.runs).where(self._identity(lease)).values(
                        deadline=now + pause["remaining_seconds"] + granted))
                control = body.setdefault("application", {}).setdefault("execution_budget", {})
                control.pop("pause", None)
                control["extension_history"] = [*old_control.get("extension_history", []), {
                    "action_id": command["action_id"], "action": decision_payload["action"],
                    "extension_seconds": granted, "resolved_at": now,
                    "checkpoint": old_pending["payload"]["checkpoint"],
                }]
                control["authorized_checkpoints"] = [*old_control.get("authorized_checkpoints", []),
                    *([old_pending["payload"]["checkpoint"]] if decision_payload["action"] == "approve" else [])]
                control["extension_denied"] = decision_payload["action"] == "deny"
            # Clock changes, decision receipt and checkpoint commit atomically.
            if control is not None:
                snapshot.application["execution_budget"] = control
                if snapshot.pending and pending:
                    snapshot.pending.payload = pending["payload"]
            await conn.execute(
                update(self.runs).where(self._identity(lease)).values(snapshot=body)
            )
            configuration = body.get("application", {}).get("configuration", {}).get("contract", {}).get("configurable", {})
            if snapshot.status == "failed" and self.engine.dialect.name == "postgresql" and configuration.get("async_research_mode") == "teams":
                # A failed Lead cannot leave tasks or approvals apparently active.
                params = {"run": lease.run_id}
                await conn.execute(text("""UPDATE research_team_tasks SET status='failed',phase=NULL,version=version+1
                    WHERE run_id=:run AND status IN ('pending','running','waiting_for_confirmation')"""), params)
                await conn.execute(text("UPDATE research_team_plans SET status='superseded' WHERE run_id=:run AND status='pending'"), params)
                await conn.execute(text("UPDATE research_team_proposals SET status='cancelled' WHERE run_id=:run AND status='pending'"), params)
                await conn.execute(text("UPDATE research_team_members SET status='failed',execution_token=NULL,lease_expires=NULL WHERE run_id=:run AND status<>'closed'"), params)
                await conn.execute(text("UPDATE research_teams SET status='failed' WHERE run_id=:run"), params)
            if limits is not None:
                for dimension, maximum in limits.items():
                    BudgetDimension(dimension)
                    if not isinstance(maximum, int) or maximum < row["used"].get(
                        dimension, 0
                    ) + row["reserved"].get(dimension, 0):
                        raise ValueError(
                            "approved limit cannot be below committed and reserved usage"
                        )
                await conn.execute(
                    update(self.runs)
                    .where(self._identity(lease))
                    .values(limits={**row["limits"], **limits})
                )
            decision = None
            if command_id:
                updated = await conn.execute(
                    update(self.decisions)
                    .where(
                        self.decisions.c.run_id == lease.run_id,
                        self.decisions.c.command_id == command_id,
                        self.decisions.c.state == "pending",
                    )
                    .values(state="applied")
                )
                if updated.rowcount != 1:
                    raise RecoveryConflict("decision already applied or missing")
                record = (
                    (
                        await conn.execute(
                            select(self.decisions).where(
                                self.decisions.c.run_id == lease.run_id,
                                self.decisions.c.command_id == command_id,
                            )
                        )
                    )
                    .mappings()
                    .one()
                )
                old_approval = (
                    row["snapshot"].get("approvals", {}).get(record["action_id"], {})
                )
                decision = {
                    "action_id": record["action_id"],
                    "action": record["payload"]["action"],
                    "kind": old_approval.get("kind")
                    or (row["snapshot"].get("pending") or {}).get("stage"),
                }
            await self._event(
                conn,
                row,
                "research.state",
                {
                    "status": snapshot.status,
                    "stage": snapshot.inflight,
                    "completed": snapshot.completed,
                    "command_id": command_id,
                    "pending": snapshot.pending.model_dump(mode="json")
                    if snapshot.pending
                    else None,
                    "result_status": snapshot.completion_outcome.get("action"),
                    "error_code": snapshot.error,
                    "approvals": snapshot.approvals,
                    "decision": decision,
                },
            )
        return row["revision"]

    async def begin_operation(
        self, lease, key, kind, payload, *, replay_safe=False, reserve=None, observation=None,
        partial_fetches=False,
    ):
        from market_scout.platform import runtime as platform_runtime
        metered = platform_runtime.enabled() and kind in {"model_attempt", "gateway:model"}
        state = None
        if platform_runtime.enabled():
            state, _ = await self.load(lease.run_id, lease.user_id)
            if state.application.get("identity", {}).get("session_id"):
                from market_scout.agentscope_runtime.production import authorize_run_owner
                from security.rbac.permissions import RESEARCH_RUN_CONTROL_OWN, RESEARCH_RUN_CREATE
                principal = await authorize_run_owner(lease.user_id, state.application)
                if principal is None or not principal.has(RESEARCH_RUN_CREATE.code) or (
                        state.application.get("review_derivation") and not principal.has(RESEARCH_RUN_CONTROL_OWN.code)):
                    raise PermissionError("run_owner_no_longer_authorized")
        quota_record = None
        if metered:
            from market_scout.platform import quota
            from market_scout.platform.integration import check_credentials
            snapshot = state.application.get("configuration", {}).get("contract", {}).get("metadata", {}).get("platform_snapshot")
            if snapshot:
                await check_credentials(snapshot, lease.user_id)
            if "cost_micro_usd" not in (reserve or {}):
                raise ValueError("managed_model_call_requires_cost_reservation")
            from uuid import uuid4
            monthly_key = self._monthly_key(lease.run_id, key)
            trace = {"token": uuid4().hex, "phase": "before_dispatch", "run_id": lease.run_id,
                     "operation_key": key, "fence": lease.fence,
                     **{k: v for k, v in (observation or {}).items() if k in {"stage", "task_id", "agent_role"}}}
        try:
            if metered:
                quota_record = await quota.reserve(platform_runtime.billing_owner() or lease.user_id, monthly_key,
                    reserve["cost_micro_usd"], kind, detail=trace)
            result = await self._begin_operation(lease, key, kind, payload, replay_safe=replay_safe,
                reserve=reserve, observation=observation, partial_fetches=partial_fetches,
                allow_create=not metered or quota_record["created_reservation"])
            if metered and not result["replayed"]:
                await quota.grant_dispatch(monthly_key, trace)
        except BaseException:
            if metered:
                # A grant must win this compare-and-update before any upstream call.
                await quota.release(monthly_key, before_dispatch_token=trace["token"])
            raise
        if metered and result.get("replayed"):
            await self._sync_monthly(lease, key)
        return result

    @staticmethod
    def _monthly_key(run_id, key):
        return f"run:{run_id}:{digest(key)}"

    async def _sync_monthly(self, lease, key):
        from market_scout.platform import runtime as platform_runtime
        if not platform_runtime.enabled():
            return
        async with self.engine.connect() as conn:
            op = (await conn.execute(select(self.ops).where(self.ops.c.run_id == lease.run_id,
                self.ops.c.key == key))).mappings().one_or_none()
        if not op or op["kind"] not in {"model_attempt", "gateway:model"}:
            return
        from market_scout.platform import quota
        identity = self._monthly_key(lease.run_id, key)
        receipt = op["result"] or {}
        outcome = receipt.get("outcome") or {}
        provisional = provisional_gateway_cost(op)
        unbilled_gateway = (op["kind"] == "gateway:model" and outcome.get("response_cost_usd") is None
            and (receipt.get("status") == "uncertain" or outcome.get("status") == "uncertain"))
        uncertain = (unbilled_gateway or receipt.get("uncertain") or receipt.get("cost_status") == "unknown"
                     or outcome.get("cost_status") == "unknown" or outcome.get("usage_status") == "unknown")
        if receipt.get("usage_correction"):
            await quota.correct(identity, (op["actual"] or {}).get("cost_micro_usd", 0))
        elif op["state"] == "committed" and not uncertain:
            await quota.settle(identity, (op["actual"] or {}).get("cost_micro_usd", 0))
        else:
            if provisional is not None and not outcome.get("usage"):
                await quota.mark_unknown(identity, provisional_settlement=provisional)
            else:
                await quota.mark_unknown(identity)

    async def _begin_operation(
        self, lease, key, kind, payload, *, replay_safe=False, reserve=None, observation=None,
        partial_fetches=False, allow_create=True,
    ):
        fingerprint = digest(payload)
        unknown = False
        async with self.transaction(lease) as (conn, row):
            op = (
                (
                    await conn.execute(
                        select(self.ops).where(
                            self.ops.c.run_id == lease.run_id, self.ops.c.key == key
                        )
                    )
                )
                .mappings()
                .first()
            )
            if op:
                reserve = dict(op["reservation"])
                if op["kind"] == kind and op["state"] == "committed" and op["input_digest"] != fingerprint:
                    # Old receipts hashed wall-clock completion order. Accept only
                    # an exact match to that original digest after arranging siblings
                    # from its recorded AgentState. Never ignore a changed business input.
                    from .tool_order import ordered_request
                    frame=(op["result"] or {}).get("agent_state") if isinstance(op["result"],dict) else None
                    if frame:
                        ordered=ordered_request(kind,payload,frame.get("context",[]))
                        if ordered is not payload:
                            fingerprint=digest(ordered)
                if op["input_digest"] != fingerprint or op["kind"] != kind:
                    raise RecoveryConflict("operation key reused with different input")
                if op["state"] == "committed":
                    return {"replayed": True, "result": op["result"]}
                if (row["snapshot"].get("pending") or {}).get("stage") == "report_time_extension_approval":
                    raise RecoveryConflict("report_execution_paused_for_time_approval")
                if (
                    row["deadline"] is not None
                    and await self._now(conn) >= row["deadline"]
                ):
                    raise DeadlineExceeded(
                        "run deadline exceeded before operation retry"
                    )
                if op["state"] == "quarantined" or not op["replay_safe"]:
                    if not allow_create and op["state"] == "started" and op["fence"] == lease.fence:
                        # Duplicate grant requests cannot invalidate the active writer.
                        raise UnknownOperation(key)
                    await conn.execute(
                        update(self.ops)
                        .where(self.ops.c.run_id == lease.run_id, self.ops.c.key == key)
                        .values(state="quarantined")
                    )
                    unknown = True
                elif op["fence"] == lease.fence:
                    raise RecoveryConflict("operation already executing in this epoch")
                else:
                    await conn.execute(
                        update(self.ops)
                        .where(self.ops.c.run_id == lease.run_id, self.ops.c.key == key)
                        .values(fence=lease.fence)
                    )
            else:
                if (row["snapshot"].get("pending") or {}).get("stage") == "report_time_extension_approval":
                    raise RecoveryConflict("report_execution_paused_for_time_approval")
                if (
                    row["deadline"] is not None
                    and await self._now(conn) >= row["deadline"]
                ):
                    raise DeadlineExceeded("run deadline exceeded")
                if not allow_create:
                    raise UnknownOperation("existing monthly reservation has no confirmed operation receipt")
                reserve = dict(reserve or {})
                reserved = dict(row["reserved"])
                for dimension, amount in reserve.items():
                    BudgetDimension(dimension)
                    if amount < 0:
                        raise ValueError("negative reservation")
                    maximum = row["limits"].get(dimension)
                    if partial_fetches and dimension == "fetch_calls" and maximum is not None:
                        amount = min(amount, max(0, maximum-row["used"].get(dimension, 0)-reserved.get(dimension, 0)))
                        reserve[dimension] = amount
                    if (
                        maximum is not None
                        and row["used"].get(dimension, 0)
                        + reserved.get(dimension, 0)
                        + amount
                        > maximum
                    ):
                        raise BudgetExhausted(BudgetDimension(dimension),
                            available=max(0, maximum - row["used"].get(dimension, 0) - reserved.get(dimension, 0)), required=amount)
                    reserved[dimension] = reserved.get(dimension, 0) + amount
                await conn.execute(
                    update(self.runs)
                    .where(self._identity(lease))
                    .values(reserved=reserved)
                )
                await conn.execute(
                    insert(self.ops).values(
                        run_id=lease.run_id,
                        key=key,
                        kind=kind,
                        input_digest=fingerprint,
                        state="started",
                        replay_safe=int(replay_safe),
                        fence=lease.fence,
                        result=None,
                        reservation=reserve,
                        actual=None,
                    )
                )
                if observation is not None:
                    # Only content-free dimensions are accepted, never request bodies.
                    dimensions = {k: observation[k] for k in
                                  ("task_id", "agent_role", "stage", "model", "provider", "tool_name",
                                   "purpose", "logical_call_id", "parent_tool_call_id")
                                  if observation.get(k) is not None}
                    await self._event(conn, row, "research.operation_started",
                                      {"operation_key": key, "kind": kind, **dimensions})
                    if row["snapshot"].get("application", {}).get("evaluation_capture") and observation.get("evaluation_request"):
                        from market_scout.evaluation.trace import project_request
                        await self._event(conn, row, "evaluation.tool_requested", {
                            "operation_key": key, **dimensions,
                            **project_request(observation["evaluation_request"]),
                        })
        if unknown:
            raise UnknownOperation(key)
        return {"replayed": False, **({"reservation": reserve} if partial_fetches else {})}

    async def commit_operation(self, lease, key, result, *, actual=None):
        _no_credentials(result)
        async with self.transaction(lease) as (conn, row):
            await self._commit_operation(conn, row, lease, key, result, actual=actual)
        await self._sync_monthly(lease, key)

    async def _commit_operation(self, conn, row, lease, key, result, *, actual=None):
        """Commit within the caller's fenced transaction, including reconciliation."""
        op = (
            (
                await conn.execute(
                    select(self.ops).where(
                        self.ops.c.run_id == lease.run_id, self.ops.c.key == key
                    )
                )
            )
            .mappings()
            .one()
        )
        if op["state"] == "committed":
            original = {k: v for k, v in op["result"].items() if k != "usage_correction"}
            incoming = {k: v for k, v in result.items() if k != "usage_correction"}
            if digest(original) != digest(incoming):
                raise RecoveryConflict("conflicting operation receipt")
            return
        if op["state"] != "started" or op["fence"] != lease.fence:
            raise FenceLost(
                "operation belongs to another epoch or needs reconciliation"
            )
        used, reserved = dict(row["used"]), dict(row["reserved"])
        previous = op["actual"] or {}
        if (op["result"] or {}).get("usage_correction"):
            result = {**result, "usage_correction": op["result"]["usage_correction"]}
            actual = previous
        actual = dict(op["reservation"] if actual is None else actual)
        for dimension, amount in actual.items():
            BudgetDimension(dimension)
            if amount < 0:
                raise ValueError("negative settlement")
            # Keep actual accounting even if a provider violated its declared cap.
            used[dimension] = used.get(dimension, 0) + amount - previous.get(dimension, 0)
        for dimension, amount in op["reservation"].items():
            reserved[dimension] = reserved.get(dimension, 0) - amount
        await conn.execute(
            update(self.runs)
            .where(self._identity(lease))
            .values(used=used, reserved=reserved)
        )
        await conn.execute(
            update(self.ops)
            .where(self.ops.c.run_id == lease.run_id, self.ops.c.key == key)
            .values(state="committed", result=result, actual=actual)
        )
        await self._event(
            conn,
            row,
            "research.operation_committed",
            {"operation_key": key, "kind": op["kind"], "usage": actual},
            event_id=digest([lease.run_id, key]),
        )

    async def reconcile_model_usage(self, lease, key, *, receipt_id, input_tokens,
                                    output_tokens, cost_micro_usd=None):
        """Replace estimated usage with verified provider facts, once per receipt.

        The trusted caller must verify the provider receipt belongs to this attempt.
        Keep the execution result immutable so operation replay remains valid.
        """
        facts = {"input_tokens": input_tokens, "output_tokens": output_tokens}
        if cost_micro_usd is not None:
            facts["cost_micro_usd"] = cost_micro_usd
        if not receipt_id or any(type(n) is not int or n < 0 for n in facts.values()):
            raise ValueError("provider receipt requires nonnegative integer usage")
        async with self.transaction(lease) as (conn, row):
            op = (await conn.execute(select(self.ops).where(
                self.ops.c.run_id == lease.run_id, self.ops.c.key == key
            ))).mappings().one()
            unknown = op["state"] != "committed"
            if op["kind"] not in {"model_attempt", "gateway:model"} or (unknown and (
                    op["kind"] != "gateway:model" or cost_micro_usd is None or
                    (op["state"] == "started" and op["fence"] == lease.fence))):
                raise RecoveryConflict("model operation unavailable for financial reconciliation")
            result = dict(op["result"] or {})
            correction = {"receipt_id": receipt_id, "usage": facts}
            if result.get("usage_correction"):
                if result["usage_correction"] != correction:
                    raise RecoveryConflict("conflicting provider usage receipt")
                return
            if result.get("usage_status") != "estimated" and result.get("cost_status") == "reported":
                raise RecoveryConflict("model usage already reported")
            if result.get("usage_status") == "reported" and result["observed_usage"] != {
                "input_tokens": input_tokens, "output_tokens": output_tokens,
            }:
                raise RecoveryConflict("provider receipt conflicts with reported tokens")
            if op["kind"] == "gateway:model":
                reported = (result.get("outcome") or {}).get("usage") or {}
                if any(reported.get(k) is not None and reported[k] != facts[k]
                       for k in ("input_tokens", "output_tokens")):
                    raise RecoveryConflict("provider receipt conflicts with reported tokens")
            previous = op["actual"] or {}
            actual = {"model_calls": 1, **previous, **facts}
            pricing = result.get("pricing_micro_usd")
            if cost_micro_usd is None and pricing is not None:
                import math
                actual["cost_micro_usd"] = math.ceil(input_tokens * pricing[0] + output_tokens * pricing[1])
            used = dict(row["used"])
            for dimension, amount in actual.items():
                used[dimension] = used.get(dimension, 0) + amount - previous.get(dimension, 0)
            result["usage_correction"] = correction
            reserved = dict(row["reserved"])
            if unknown:
                for dimension, amount in op["reservation"].items():
                    reserved[dimension] -= amount
            await conn.execute(update(self.runs).where(self._identity(lease)).values(used=used, reserved=reserved))
            await conn.execute(update(self.ops).where(
                self.ops.c.run_id == lease.run_id, self.ops.c.key == key
            ).values(result=result, actual=actual, **({"state": "quarantined", "reservation": {}} if unknown else {})))
            await self._event(conn, row, "research.usage_reconciled",
                              {"operation_key": key, "usage": actual},
                              event_id=digest([lease.run_id, key, "usage_correction"]))
        await self._sync_monthly(lease, key)

    async def resolve_operation(self, lease, key, *, result=None, not_executed=False):
        """Apply externally verified resolution and settlement in one transaction."""
        if not_executed and result is not None:
            raise ValueError("resolution cannot both report a result and deny execution")
        if not not_executed:
            if not isinstance(result, dict):
                raise ValueError("verified operation result required")
            _no_credentials(result)
        async with self.transaction(lease) as (conn, row):
            op = (await conn.execute(select(self.ops).where(
                self.ops.c.run_id == lease.run_id, self.ops.c.key == key
            ))).mappings().one()
            if op["state"] == "committed":
                if not_executed:
                    raise RecoveryConflict("cannot deny a committed operation")
                await self._commit_operation(conn, row, lease, key, result)
                return
            if not_executed:
                if (op["result"] or {}).get("usage_correction"):
                    raise RecoveryConflict("trusted bill proves dispatch")
                reserved = dict(row["reserved"])
                for dimension, amount in op["reservation"].items():
                    reserved[dimension] -= amount
                await conn.execute(update(self.runs).where(self._identity(lease)).values(reserved=reserved))
                await conn.execute(delete(self.ops).where(
                    self.ops.c.run_id == lease.run_id, self.ops.c.key == key
                ))
            else:
                await conn.execute(update(self.ops).where(
                    self.ops.c.run_id == lease.run_id, self.ops.c.key == key
                ).values(state="started", fence=lease.fence))
                await self._commit_operation(conn, row, lease, key, result)
            await self._event(conn, row, "research.operation_resolved",
                              {"operation_key": key, "not_executed": not_executed})
        from market_scout.platform import runtime as platform_runtime
        if platform_runtime.enabled() and op["kind"] in {"model_attempt", "gateway:model"}:
            if not_executed:
                from market_scout.platform import quota
                await quota.release(self._monthly_key(lease.run_id, key))
            else:
                await self._sync_monthly(lease, key)

    async def events(self, run_id, user_id, *, after=0):
        await self.load(run_id, user_id)
        async with self.engine.connect() as conn:
            return [
                dict(row)
                for row in (
                    await conn.execute(
                        select(self.outbox)
                        .where(
                            self.outbox.c.run_id == run_id,
                            self.outbox.c.sequence > after,
                        )
                        .order_by(self.outbox.c.sequence, self.outbox.c.event_id)
                    )
                ).mappings()
            ]

    async def events_after_cursor(self, run_id, user_id, *, min_sequence=0):
        """Load run snapshot and only outbox rows at/after min_sequence in one borrow."""
        async with self.engine.connect() as conn:
            run_row = (
                (
                    await conn.execute(
                        select(self.runs.c.snapshot, self.runs.c.revision).where(
                            self.runs.c.run_id == run_id,
                            self.runs.c.user_id == user_id,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if run_row is None:
                raise KeyError("run not found")
            state = ResearchSnapshot.model_validate(run_row["snapshot"])
            outbox_rows = [
                dict(row)
                for row in (
                    await conn.execute(
                        select(self.outbox)
                        .where(
                            self.outbox.c.run_id == run_id,
                            self.outbox.c.sequence >= min_sequence,
                        )
                        .order_by(self.outbox.c.sequence, self.outbox.c.event_id)
                    )
                ).mappings()
            ]
        return state, int(run_row["revision"]), outbox_rows

    async def list_run_summaries(
        self,
        user_id: str,
        *,
        limit: int = 50,
        cursor: tuple[float, str] | None = None,
        status: str | None = None,
    ) -> list[dict]:
        """SQL keyset-paginated run summary query on (created_at DESC, run_id DESC)."""
        from sqlalchemy import func, or_

        created_expr = func.coalesce(
            self.runs.c.snapshot["application"]["created_at"].as_float(), 0.0
        )
        filters = [self.runs.c.user_id == user_id]
        if status is not None:
            raw_status = self.runs.c.snapshot["status"].as_string()
            pending_stage = self.runs.c.snapshot["pending"]["stage"].as_string()
            waiting_stage_map = {
                "awaiting_clarification": "clarify_with_user",
                "awaiting_plan_approval": "plan_approval",
                "awaiting_outline_approval": "outline_approval",
                "awaiting_report_time_extension_approval": "report_time_extension_approval",
            }
            if status == "pending":
                filters.append(raw_status == "ready")
            elif status in waiting_stage_map:
                filters.append(raw_status == "waiting")
                filters.append(pending_stage == waiting_stage_map[status])
            elif status == "awaiting_budget_approval":
                filters.append(raw_status == "waiting")
                filters.append(pending_stage.is_(None))
            else:
                filters.append(raw_status == status)
        if cursor is not None:
            cursor_ts, cursor_id = cursor
            filters.append(
                or_(
                    created_expr < cursor_ts,
                    and_(created_expr == cursor_ts, self.runs.c.run_id < cursor_id),
                )
            )
        stmt = (
            select(self.runs.c.run_id, self.runs.c.revision, self.runs.c.snapshot)
            .where(*filters)
            .order_by(created_expr.desc(), self.runs.c.run_id.desc())
            .limit(max(1, int(limit)) + 1)
        )
        async with self.engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return [dict(row) for row in rows]

    async def project(self, lease, consumer, apply):
        """Apply projections and advance the cursor in the same database transaction.

        ``apply(conn, event)`` may only write transactional projections on conn.
        External delivery uses the stable event_id and receiver deduplication.
        """
        async with self.transaction(lease) as (conn, _row):
            cursor = await conn.scalar(
                select(self.cursors.c.sequence).where(
                    self.cursors.c.run_id == lease.run_id,
                    self.cursors.c.consumer == consumer,
                )
            )
            events = (
                (
                    await conn.execute(
                        select(self.outbox)
                        .where(
                            self.outbox.c.run_id == lease.run_id,
                            self.outbox.c.sequence > (cursor or 0),
                        )
                        .order_by(self.outbox.c.sequence)
                    )
                )
                .mappings()
                .all()
            )
            for event in events:
                await apply(conn, dict(event))
            if events:
                if cursor is None:
                    await conn.execute(
                        insert(self.cursors).values(
                            run_id=lease.run_id,
                            consumer=consumer,
                            sequence=events[-1]["sequence"],
                        )
                    )
                else:
                    await conn.execute(
                        update(self.cursors)
                        .where(
                            self.cursors.c.run_id == lease.run_id,
                            self.cursors.c.consumer == consumer,
                        )
                        .values(sequence=events[-1]["sequence"])
                    )
            return len(events)

    async def submit_decision(self, run_id, user_id, command_id, action_id, payload):
        """Durably queue an exact action; no wakeup happens before this commits."""
        async with self.engine.begin() as conn:
            row = (
                (
                    await conn.execute(
                        update(self.runs)
                        .where(
                            self.runs.c.run_id == run_id, self.runs.c.user_id == user_id
                        )
                        .values(revision=self.runs.c.revision + 1)
                        .returning(*self.runs.c)
                    )
                )
                .mappings()
                .first()
            )
            if not row:
                raise KeyError("run not found")
            previous = (
                (
                    await conn.execute(
                        select(self.decisions).where(
                            self.decisions.c.run_id == run_id,
                            self.decisions.c.command_id == command_id,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if previous:
                if previous["action_id"] != action_id or previous["payload"] != payload:
                    raise RecoveryConflict(
                        "decision command reused with different content"
                    )
                return previous["state"]
            same_action = (
                (
                    await conn.execute(
                        select(self.decisions).where(
                            self.decisions.c.run_id == run_id,
                            self.decisions.c.action_id == action_id,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if same_action and payload.get("action") != "feedback":
                if same_action["payload"] != payload:
                    raise RecoveryConflict("approval already has a different decision")
                return same_action["state"]
            pending = row["snapshot"].get("pending")
            approvals = row["snapshot"].get("approvals", {})
            identity = row["snapshot"].get("application", {}).get("identity", {})
            if identity.get("kind") == "intelligence":
                if payload.get("source_selection") is not None or (
                    payload.get("action") == "approve" and approvals.get(action_id, {}).get("kind") == "egress"
                ):
                    raise RecoveryConflict("automation_source_changes_require_plan_authorization")
                if payload.get("limits") is not None:
                    from market_scout.intelligence.authorization import check_budget_override
                    await check_budget_override(identity, payload["limits"])
            from .execution_budget import APPROVAL_STAGE, can_decline_report_budget, validate_extension
            time_decision = (pending or {}).get("stage") == APPROVAL_STAGE
            feedback = payload.get("action") == "feedback"
            if feedback:
                if (
                    payload.get("task_id") not in row["task_ids"]
                    or action_id != "feedback:" + payload["task_id"]
                ):
                    raise RecoveryConflict("feedback targets a foreign task")
            elif action_id != (pending or {}).get("id") and action_id not in approvals:
                raise RecoveryConflict("stale or foreign approval")
            budget_approval = approvals.get(action_id, {})
            report_budget = can_decline_report_budget(budget_approval, row["snapshot"].get("completed", []))
            if budget_approval.get("kind") == "budget" and payload.get("action") == "approve":
                dimension = budget_approval["payload"]["dimension"]
                limits = payload.get("limits") or {}
                if budget_approval["payload"].get("budget_scope") == "account_month":
                    if limits:
                        raise ValueError("monthly quota recheck does not change run limits")
                    from market_scout.platform import quota
                    month = await quota.runway(user_id)
                    required = budget_approval["payload"].get("required") or 1
                    if month["available"] is not None and month["available"] < required:
                        raise RecoveryConflict("monthly_quota_still_insufficient")
                elif set(limits) != {dimension}:
                    raise ValueError("budget approval requires an explicit limit for the requested dimension")
                derived_cap = row["snapshot"].get("application", {}).get("review_derivation", {}).get("max_cost_micro_usd")
                if dimension == "cost_micro_usd" and limits and derived_cap and limits[dimension] > derived_cap:
                    raise ValueError("derived_review_cost_authorization_exceeded")
                minimum = max(row["limits"].get(dimension, 0),
                              row["used"].get(dimension, 0) + row["reserved"].get(dimension, 0))
                if limits and (type(limits[dimension]) is not int or limits[dimension] <= minimum):
                    raise ValueError("approved limit must exceed the current limit and committed/reserved usage")
            elif "limits" in payload:
                raise ValueError("limits require a budget approval")
            if time_decision:
                validate_extension(pending, payload.get("action"), payload.get("expected_version"),
                                   payload.get("extension_seconds"))
            elif "extension_seconds" in payload:
                raise ValueError("extension_seconds requires report time approval")
            if "expected_version" in payload and payload["expected_version"] != (pending or {}).get("payload", {}).get("version"):
                raise RecoveryConflict("source_plan_version_changed")
            if "source_selection" in payload and row["snapshot"].get("application", {}).get("review_derivation"):
                raise RecoveryConflict("review_supplement_scope_is_frozen")
            if "source_selection" in payload and (pending or {}).get("stage") != "plan_approval":
                raise RecoveryConflict("source_selection_requires_plan_approval")
            if "source_selection" in payload:
                from market_scout.documents.contracts import SourceSelection, SourceMode
                selection = SourceSelection.model_validate(payload["source_selection"])
                if selection.mode is not SourceMode.SPECIFIC or not selection.sources or any(s.type not in {"url", "domain"} for s in selection.sources):
                    raise ValueError("source_plan_correction_requires_explicit_web_sources")
            if (pending or {}).get("stage") == "plan_approval" and payload.get("action") == "approve":
                plan = (pending or {}).get("payload", {}).get("source_plan")
                if plan and not plan.get("explicit") and "source_selection" not in payload and (
                    not plan.get("entries") or any(not e.get("website") for e in plan["entries"])
                ):
                    raise RecoveryConflict("official_source_confirmation_required")
            if payload.get("action") not in {
                "approve",
                "revise",
                "cancel",
                "answer",
                "feedback",
            } and not ((time_decision or report_budget) and payload.get("action") == "deny"):
                raise ValueError("invalid decision action")
            _no_credentials(payload)
            await conn.execute(
                insert(self.decisions).values(
                    run_id=run_id,
                    command_id=command_id,
                    action_id=action_id,
                    payload=payload,
                    state="pending",
                )
            )
            await self._event(
                conn,
                row,
                "research.decision_queued",
                {"command_id": command_id, "action_id": action_id},
            )
        return "pending"

    async def pending_decisions(self, lease):
        async with self.transaction(lease) as (conn, _row):
            return [
                dict(item)
                for item in (
                    await conn.execute(
                        select(self.decisions).where(
                            self.decisions.c.run_id == lease.run_id,
                            self.decisions.c.state == "pending",
                        )
                    )
                ).mappings()
            ]

    async def budget(self, run_id, user_id):
        async with self.engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        select(
                            self.runs.c.limits,
                            self.runs.c.used,
                            self.runs.c.reserved,
                            self.runs.c.deadline,
                        ).where(self.runs.c.run_id == run_id, self.runs.c.user_id == user_id)
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            raise KeyError("run not found")
        return dict(row)

    async def close_research(self, lease, reason):
        """Latch a budget stop without changing the frozen configuration."""
        async with self.transaction(lease) as (conn, row):
            body = dict(row["snapshot"])
            application = dict(body.get("application", {}))
            control = dict(application.get("execution_budget", {}))
            if control.get("research_closing_reason"):
                return control["research_closing_reason"]
            control["research_closing_reason"] = reason
            control["closing_started_at"] = await self._now(conn)
            application["execution_budget"] = control
            body["application"] = application
            await conn.execute(update(self.runs).where(self._identity(lease)).values(snapshot=body))
            await self._event(conn, row, "research.budget_closing", {"reason": reason})
            return reason

    async def assert_call_outcomes(self, lease, *, ignore_key=None):
        async with self.transaction(lease) as (conn, _row):
            unresolved = await conn.scalar(select(self.ops.c.key).where(
                self.ops.c.run_id == lease.run_id, self.ops.c.state != "committed",
                self.ops.c.kind.in_(["gateway:model", "gateway:tool", "tool"]) | self.ops.c.kind.like("model:%"),
                self.ops.c.key != ignore_key if ignore_key is not None else True,
            ).limit(1))
            if unresolved:
                raise UnknownOperation(unresolved)

    async def execution_timing(self, run_id, user_id, cfg, *, include_samples=True):
        """Read only receipt metadata, not large model/agent payloads."""
        from .execution_budget import role_model

        async with self.engine.connect() as conn:
            budget = (await conn.execute(select(
                self.runs.c.limits, self.runs.c.used, self.runs.c.reserved, self.runs.c.deadline,
                self.runs.c.snapshot["application"]["execution_budget"].label("control"),
            ).where(self.runs.c.run_id == run_id, self.runs.c.user_id == user_id))).mappings().one()
            now = await self._now(conn)
            control = budget["control"] or {}
            if not include_samples and control.get("research_closing_reason"):
                return {"budget": {k: budget[k] for k in ("limits", "used", "reserved", "deadline")},
                        "remaining_seconds": max(0, budget["deadline"] - now) if budget["deadline"] is not None else None,
                        "samples": [], "closing_reason": control["research_closing_reason"], "inflight_seconds": 0}
            rows = (await conn.execute(select(
                self.ops.c.key, self.ops.c.kind, self.ops.c.state,
                self.ops.c.result["codec"].as_string().label("codec"),
            ).where(self.ops.c.run_id == run_id,
                    (self.ops.c.kind.in_(["model:final_report", "model:report_revisor", "model:report_review"])
                     | (self.ops.c.state != "committed")) if include_samples else self.ops.c.state != "committed",
                    self.ops.c.kind.like("model:%") | self.ops.c.kind.in_(["gateway:model", "gateway:tool", "tool"]),
                    ))).mappings().all()
            events = (await conn.execute(select(self.outbox.c.payload).where(
                self.outbox.c.run_id == run_id,
                self.outbox.c.payload["operation_key"].as_string().in_([r["key"] for r in rows]),
                self.outbox.c.payload["type"].as_string().in_(["research.operation_started", "research.operation_committed"]),
            ).order_by(self.outbox.c.sequence))).scalars().all()
        starts = {e["operation_key"]: e for e in events if e["type"] == "research.operation_started"}
        ends = {e["operation_key"]: e["timestamp"] for e in events if e["type"] == "research.operation_committed"}
        samples, inflight = [], 0.0
        for row in rows:
            start = starts.get(row["key"], {}).get("timestamp")
            end = ends.get(row["key"])
            if start is None:
                continue
            role = row["kind"].removeprefix("model:")
            if row["state"] == "committed" and end is not None and row["codec"] == "agentscope-response-v1":
                samples.append({"role": role, "model": role_model(cfg, role),
                                "seconds": max(0, end - start), "finished_at": end})
            elif row["state"] != "committed":
                timeout = max(cfg.tool_call_timeout_seconds, cfg.research_tool_call_timeout_seconds) if "tool" in row["kind"] else cfg.model_call_timeout_seconds
                inflight = max(inflight, max(0, timeout - (now - start)))
        control = budget["control"] or {}
        return {"budget": {k: budget[k] for k in ("limits", "used", "reserved", "deadline")},
                "remaining_seconds": max(0, budget["deadline"] - now) if budget["deadline"] is not None else None,
                "samples": sorted(samples, key=lambda s: s["finished_at"]),
                "closing_reason": control.get("research_closing_reason"), "inflight_seconds": inflight}

    async def previous_fetch_call(self, lease, prefix, arguments, scope):
        """Find a successful same-stage read from a previous executor under the current fence."""
        async with self.transaction(lease) as (conn, _):
            rows = await conn.execute(
                select(self.ops.c.key, self.ops.c.fence, self.ops.c.result)
                .where(
                    self.ops.c.run_id == lease.run_id,
                    self.ops.c.kind == "tool",
                    self.ops.c.state == "committed",
                    self.ops.c.fence <= lease.fence,
                    self.ops.c.key.startswith(prefix, autoescape=True),
                    self.ops.c.input_digest
                    == digest({"name": "fetch_url", "arguments": arguments}),
                )
                .order_by(self.ops.c.fence, self.ops.c.key)
            )
            for key, fence, result in rows:
                metadata = (result or {}).get("tool_metadata") or {}
                if (
                    (fence < lease.fence or metadata.get("receipt_replayed"))
                    and result
                    and result.get("has_result")
                    and not result.get("error")
                    and metadata.get("receipt_scope") == scope
                ):
                    return metadata.get("source_receipt_call_id") or key[len(prefix) :]
        return None

    async def quarantine_operation(self, lease, key):
        async with self.transaction(lease) as (conn, _):
            await conn.execute(
                update(self.ops)
                .where(
                    self.ops.c.run_id == lease.run_id,
                    self.ops.c.key == key,
                    self.ops.c.fence == lease.fence,
                    self.ops.c.state == "started",
                )
                .values(state="quarantined")
            )
        raise UnknownOperation(key)

    async def operation_record(self, lease, key):
        """Read a receipt for reconstruction; all subsequent mutations recheck fence."""
        async with self.engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        select(self.ops).where(
                            self.ops.c.run_id == lease.run_id, self.ops.c.key == key
                        )
                    )
                )
                .mappings()
                .first()
            )
            return dict(row) if row else None

    async def deliver_public(self, lease, publisher, *, consumer="public-events"):
        """Deliver committed outbox events to the existing deduplicating JSONL log."""
        from market_scout.agentscope_runtime.recovery_events import public_events

        async with self.engine.connect() as conn:
            cursor = await conn.scalar(
                select(self.cursors.c.sequence).where(
                    self.cursors.c.run_id == lease.run_id,
                    self.cursors.c.consumer == consumer,
                )
            )
        events = await self.events(lease.run_id, lease.user_id, after=cursor or 0)
        for event in events:
            for index, mapped in enumerate(public_events(event)):
                kind, stage, payload = mapped
                await publisher.publish(
                    kind,
                    stage=stage,
                    payload=payload,
                    dedupe_key="agentscope:" + event["event_id"] + ":" + str(index),
                )
            async with self.transaction(lease) as (conn, _row):
                present = await conn.scalar(
                    select(self.cursors.c.sequence).where(
                        self.cursors.c.run_id == lease.run_id,
                        self.cursors.c.consumer == consumer,
                    )
                )
                if present is None:
                    await conn.execute(
                        insert(self.cursors).values(
                            run_id=lease.run_id,
                            consumer=consumer,
                            sequence=event["sequence"],
                        )
                    )
                elif present < event["sequence"]:
                    await conn.execute(
                        update(self.cursors)
                        .where(
                            self.cursors.c.run_id == lease.run_id,
                            self.cursors.c.consumer == consumer,
                        )
                        .values(sequence=event["sequence"])
                    )
        return len(events)

    async def active_run_leases(self, *, now: float | None = None) -> list[dict]:
        """Return authoritative live non-terminal SQL run leases for safe reconciliation."""
        import time as _time

        current = _time.time() if now is None else float(now)
        async with self.engine.connect() as conn:
            rows = (
                (
                    await conn.execute(
                        select(
                            self.runs.c.run_id,
                            self.runs.c.fence,
                            self.runs.c.owner,
                            self.runs.c.expires,
                            self.runs.c.task_ids,
                            self.runs.c.snapshot,
                        ).where(
                            self.runs.c.owner.is_not(None),
                            self.runs.c.expires > current,
                        )
                    )
                )
                .mappings()
                .all()
            )
        leases: list[dict] = []
        for row in rows:
            snap = row["snapshot"] or {}
            status = snap.get("status") if isinstance(snap, dict) else None
            if status in {"completed", "failed", "cancelled", "purging"}:
                continue
            leases.append(
                {
                    "run_id": str(row["run_id"]),
                    "fence_token": int(row["fence"]),
                    "owner": str(row["owner"]),
                    "task_ids": [str(tid) for tid in (row["task_ids"] or [])],
                }
            )
        return leases

    async def register_task(self, lease, task_id):
        """Record run membership for feedback authorization, not a team scheduler."""
        async with self.transaction(lease) as (conn, row):
            if task_id not in row["task_ids"]:
                await conn.execute(
                    update(self.runs)
                    .where(self._identity(lease))
                    .values(task_ids=[*row["task_ids"], task_id])
                )

    async def request_cancel(self, run_id, user_id, command_id):
        """Persist user cancellation and revoke the active writer in one update."""
        async with self.engine.begin() as conn:
            row = (
                (
                    await conn.execute(
                        update(self.runs)
                        .where(
                            self.runs.c.run_id == run_id, self.runs.c.user_id == user_id
                        )
                        .values(revision=self.runs.c.revision + 1)
                        .returning(*self.runs.c)
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise KeyError("run not found")
            existing = await conn.scalar(
                select(self.decisions.c.action_id).where(
                    self.decisions.c.run_id == run_id,
                    self.decisions.c.command_id == command_id,
                )
            )
            if existing:
                if existing != "run-cancel":
                    raise RecoveryConflict(
                        "cancel command ID was used for another action"
                    )
                return
            state = ResearchSnapshot.model_validate(row["snapshot"])
            if state.status in {"completed", "failed"}:
                raise RecoveryConflict("run already terminal")
            state.status, state.pending, state.inflight = "cancelled", None, None
            state.approvals.clear()
            state.error = "user_cancelled"
            configuration = state.application.get("configuration", {}).get("contract", {}).get("configurable", {})
            if self.engine.dialect.name == "postgresql" and configuration.get("async_research_mode") == "teams":
                # Same transaction as fence revocation: cancelled runs cannot leave a live board.
                await conn.execute(text("""UPDATE research_team_tasks SET status='cancelled',phase=NULL,version=version+1
                    WHERE run_id=:run AND status IN ('pending','running','waiting_for_confirmation')"""), {"run": run_id})
                await conn.execute(text("UPDATE research_team_plans SET status='superseded' WHERE run_id=:run AND status='pending'"), {"run": run_id})
                await conn.execute(text("UPDATE research_team_proposals SET status='cancelled' WHERE run_id=:run AND status='pending'"), {"run": run_id})
                await conn.execute(text("UPDATE research_team_members SET status='stopping',execution_token=NULL,lease_expires=NULL WHERE run_id=:run AND member_id<>'lead' AND status<>'closed'"), {"run": run_id})
                await conn.execute(text("UPDATE research_teams SET status='cancelled' WHERE run_id=:run"), {"run": run_id})
            await conn.execute(
                update(self.runs)
                .where(self.runs.c.run_id == run_id)
                .values(
                    snapshot=state.model_dump(mode="json"),
                    fence=row["fence"] + 1,
                    owner=None,
                    expires=0,
                )
            )
            await conn.execute(
                insert(self.decisions).values(
                    run_id=run_id,
                    command_id=command_id,
                    action_id="run-cancel",
                    payload={"action": "cancel"},
                    state="applied",
                )
            )
            await self._event(
                conn, row, "research.cancelled", {"command_id": command_id}
            )
