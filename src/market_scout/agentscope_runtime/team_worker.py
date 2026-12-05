"""Durable native Researcher workers, team controls and immutable result artifacts."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import os
import time
from pathlib import Path
from uuid import uuid4

from agentscope.middleware import MiddlewareBase
from agentscope.state import AgentState
from pydantic import BaseModel
from sqlalchemy import text

from market_scout.agentscope_runtime.recovery import RecoverySession
from market_scout.agentscope_runtime.recovery_store import FenceLost
from market_scout.agentscope_runtime.research_agents import (
    ResearchAssignment,
    ResearchHandoff,
)
from market_scout.agentscope_runtime.research_models import ResearchModels
from market_scout.agentscope_runtime.research_quality import NativeResearchQuality
from market_scout.agentscope_runtime.team import native_task
from market_scout.configuration import Configuration
from market_scout.tasks.state import TaskSnapshot
from market_scout.tasks.team_protocol import MemberIdentity
from market_scout.tasks.team_store import TeamWakeupListener, notify_team_channel

logger = logging.getLogger(__name__)
from market_scout.tools.base import (
    ToolEffect,
    ToolExecutionZone,
    ToolOrigin,
    ToolResult,
    build_tool,
)


class WorkerBusy(RuntimeError):
    """Another live executor owns this task."""


class TaskStopped(RuntimeError):
    """A persisted control command stopped the task."""


class TaskBudgetStopped(TaskStopped):
    """Known budget admission refusal, without a fabricated research result."""


class _Say(BaseModel):
    to: str = "lead"
    content: str


class _Inputs(MiddlewareBase):
    def __init__(self, worker):
        self.worker = worker

    async def on_reasoning(self, agent, input_kwargs, next_handler):
        await self.worker.consume_inputs()
        async for event in next_handler(**input_kwargs):
            yield event


class LeaderInbox(MiddlewareBase):
    """Persist consumed TeamSay input before exposing it to the next model call."""

    def __init__(self, workers):
        self.workers = workers

    async def on_reasoning(self, agent, input_kwargs, next_handler):
        await self.workers.consume_leader_inputs()
        async for event in next_handler(**input_kwargs):
            yield event


class _HandoffGate:
    def __init__(self, quality, config_provider):
        self.quality, self.config_provider = quality, config_provider

    async def handoff(self, outcome, contract):
        cfg = Configuration.from_runnable_config(self.config_provider())
        if cfg.quality_evaluation_enabled:
            return await self.quality.handoff(outcome, contract)
        from market_scout.quality.gate import (
            HandoffAssessment,
            deterministic_handoff_checks,
        )

        checks = deterministic_handoff_checks(
            outcome.model_dump(mode="json"),
            min_sources=cfg.quality_evaluation_min_sources,
            coverage_contract=contract,
        )
        return HandoffAssessment(
            accepted=checks["passed"],
            relevance=3,
            source_quality=3,
            evidence_coverage=3,
            groundedness=3,
            deterministic_checks=checks,
            reason="Deterministic admission; semantic quality evaluation disabled",
            caveats=["semantic_quality_disabled"],
        )


class TeamWorkers:
    """Supervisor dispatch port; the same execute method runs in separate processes.

    Subprocess hosts rebuild authorized runtime resources and call ``execute``
    with an already-created task id. Credentials never travel in a task message.
    """

    def __init__(
        self,
        team,
        recovery,
        researcher,
        quality,
        artifact_dir,
        *,
        ttl=30,
        failpoint=None,
        external=False,
        launcher=None,
    ):
        self.team, self.recovery = team, recovery
        self.researcher, self.quality = researcher, quality
        self.artifact_dir = Path(artifact_dir)
        if (getattr(self.researcher, "offloader", None) is None and getattr(self.researcher, "config_provider", None)
                and Configuration.from_runnable_config(
                self.researcher.config_provider()).context_compression_strategy == "segmented_v2"):
            from .context import RunContextOffloader
            self.researcher.offloader = RunContextOffloader(self.artifact_dir, recovery, segmented=True)
        self.ttl, self.failpoint = ttl, failpoint
        self._assign_lock = asyncio.Lock()
        self._active = set()
        self._service = None
        self.closed = False
        self.external = external
        self.launcher = launcher
        if hasattr(self.team, "transport"):
            self.team.transport.budget_verifier = self.budget_reason

    async def hit(self, point):
        if self.failpoint:
            await self.failpoint(point)

    async def stop(self, task_id):
        await self.team.command("stop:" + task_id, "task_stop", {"task_id": task_id})

    async def budget_reason(self):
        from .execution_budget import enabled
        from .efficiency import research_budget_reason

        config = self.researcher.config_provider()
        return await research_budget_reason(self, config) if enabled(config) else None

    async def close_pending_for_budget(self, reason):
        if not await self.team.members():
            return {"cancelled_task_ids": [], "reason": reason}
        return await self.team.command("budget-close-pending", "research_budget_close", {"reason": reason})

    async def collect_completed(self, *, exclude=()):
        rows = await self.team.service.tasks(self.team.lease.run_id)
        return [await self.artifact(row["task_id"]) for row in rows
                if row["status"] == "completed" and row["task_id"] not in exclude]

    async def consume_leader_inputs(self):
        for event in await self.team.pending("lead"):

            async def apply(db, item):
                if item.type in {"message", "send_message"}:
                    from market_scout.tasks.team_messages import message_text
                    message = message_text(item)
                    from .execution_budget import enabled
                    body = item.payload.get("message", {})
                    if (enabled(self.researcher.config_provider()) and isinstance(body, dict)
                            and body.get("type") == "plan_approval_request"):
                        from .teams_planning import plan_source_checks
                        raw = await db.fetchval("SELECT snapshot FROM research_team_tasks WHERE run_id=$1 AND task_id=$2",
                                                self.team.lease.run_id, body["task_id"])
                        contract = json.loads(raw)["coverage_contract"]
                        checks = plan_source_checks(body["plan"], contract, self.researcher.config_provider())
                        message += "\n运行时来源范围核对：" + json.dumps(checks, ensure_ascii=False)
                        message += "。allowed 中的 URL 已符合授权范围，不得误判为越界；可用性与来源范围是两回事。denied 必须修订后才能批准。"
                    await db.execute(
                        """UPDATE research_team_members SET session=jsonb_set(session,'{_native_inbox}',
                           coalesce(session->'_native_inbox','[]'::jsonb) || $2::jsonb)
                           WHERE run_id=$1 AND member_id='lead'""",
                        self.team.lease.run_id,
                        json.dumps(
                            [
                                f"SendMessage {item.sender}: {message}; request_id={item.payload.get('request_id', item.event_id)}; version={item.payload.get('version', '')}"
                            ]
                        ),
                    )

            await self.team.apply_input("lead", event.event_id, apply)
        async with self.team.transport.store.pool.acquire() as db:
            inbox = await db.fetchval(
                "SELECT session->'_native_inbox' FROM research_team_members WHERE run_id=$1 AND member_id='lead'",
                self.team.lease.run_id,
            )
        self.recovery.snapshot.feedback_by_task["supervisor"] = (
            json.loads(inbox) if inbox else []
        )

    async def prepare(self, assignment, contract, feedback=()):
        """Idempotently persist the assignment before scheduling its executor."""
        from .context_capture import record_dispatch
        await record_dispatch(self.recovery, assignment.task_id)
        async with self._assign_lock:
            rows = await self.team.service.tasks(self.team.lease.run_id)
            existing = next(
                (row for row in rows if row["task_id"] == assignment.task_id), None
            )
            if existing:
                if (
                    existing["research_topic"] != assignment.research_topic
                    or existing["requirement_ids"] != assignment.requirement_ids
                    or existing["coverage_contract"] != contract
                ):
                    raise ValueError("task id reused with another assignment")
            else:
                cfg = Configuration.from_runnable_config(
                    self.researcher.config_provider()
                )
                snapshot = TaskSnapshot(
                    task_id=assignment.task_id,
                    run_id=self.team.lease.run_id,
                    user_id=self.team.lease.user_id,
                    research_topic=assignment.research_topic,
                    requirement_ids=assignment.requirement_ids,
                    coverage_contract=contract,
                    pending_update_instructions=list(feedback),
                )
                await self.team.command(
                    "task:" + assignment.task_id,
                    "task_create",
                    {
                        "snapshot": snapshot.model_dump(mode="json"),
                        "max_tasks": max(
                            1,
                            cfg.max_researcher_iterations
                            * cfg.max_concurrent_research_units,
                        ),
                        "single_task": contract.get("single_research_task", False),
                    },
                )
                existing = next(
                    row
                    for row in await self.team.service.tasks(self.team.lease.run_id)
                    if row["task_id"] == assignment.task_id
                )
            if not existing["owner"]:
                async with self.team.transport.store.pool.acquire() as db:
                    member = await db.fetchval(
                        """SELECT m.member_id FROM research_team_members m WHERE run_id=$1
                           AND member_id<>'lead' AND status<>'closed' AND NOT EXISTS (
                               SELECT 1 FROM research_team_tasks t WHERE t.run_id=m.run_id
                               AND t.owner=m.member_id AND t.status IN ('pending','running','waiting_for_confirmation'))
                           ORDER BY member_id LIMIT 1""",
                        self.team.lease.run_id,
                    )
                if member is None:
                    cfg = Configuration.from_runnable_config(
                        self.researcher.config_provider()
                    )
                    member = await self.team.add_member(
                        "member:" + assignment.task_id,
                        "worker-" + assignment.task_id,
                        "research",
                        max_members=cfg.max_concurrent_research_units,
                    )
                await self.team.command(
                    "claim:" + assignment.task_id,
                    "task_claim",
                    {"task_id": assignment.task_id, "owner": member},
                )
            await self.recovery.store.register_task(self.team.lease, assignment.task_id)

    async def dispatch(self, assignment, contract, feedback=()):
        if self.closed:
            raise RuntimeError("team workers are closed")
        await self.prepare(assignment, contract, feedback)
        if self.external:
            async with TeamWakeupListener(
                self.team.transport.store.pool, self.team.lease.run_id
            ) as waiter:
                while not self.closed:
                    waiter.reset()
                    async with self.team.transport.store.pool.acquire() as db:
                        await self.team.transport.guard_read(db)
                    rows = await self.team.service.tasks(self.team.lease.run_id)
                    row = next(row for row in rows if row["task_id"] == assignment.task_id)
                    if row["status"] == "completed":
                        return await self.artifact(assignment.task_id)
                    if row.get("budget_stop_reason"):
                        raise TaskBudgetStopped(row["budget_stop_reason"])
                    if row["status"] in {"cancelled", "failed", "timed_out"}:
                        raise TaskStopped(row["status"])
                    if row.get("_worker_error"):
                        raise RuntimeError(row["_worker_error"])
                    if self.launcher is not None:
                        await self.launcher.ensure_started(
                            self.team.lease, assignment.task_id,
                            not_before=(row.get("_native_worker") or {}).get("expires", 0),
                        )
                    await waiter.wait(5.0)
            raise RuntimeError("team workers are closed")
        return await self.execute(assignment.task_id)

    async def serve(self):
        """Run an independently hosted consumer; SQL receipts survive lost wakeups."""

        async def attempt(task_id):
            try:
                await self.execute(task_id)
            except WorkerBusy, TaskStopped:
                return

        cfg = Configuration.from_runnable_config(self.researcher.config_provider())
        self._service = asyncio.current_task()
        try:
            async with TeamWakeupListener(
                self.team.transport.store.pool, self.team.lease.run_id
            ) as waiter:
                while not self.closed:
                    waiter.reset()
                    rows = await self.team.service.tasks(self.team.lease.run_id)
                    ready = [
                        row
                        for row in rows
                        if row["owner"]
                        and row["status"] in {"pending", "running"}
                        and not row.get("_worker_error")
                    ]
                    if ready:
                        await asyncio.gather(
                            *(
                                attempt(row["task_id"])
                                for row in ready[: cfg.max_concurrent_research_units]
                            )
                        )
                    await waiter.wait(5.0)
        finally:
            self._service = None

    async def execute(self, task_id):
        if self.closed:
            raise RuntimeError("team workers are closed")
        current = asyncio.current_task()
        self._active.add(current)
        try:
            return await _Worker(self, task_id).run()
        finally:
            self._active.discard(current)

    async def aclose(self):
        self.closed = True
        pending = list(self._active)
        if self._service is not None and self._service is not asyncio.current_task():
            pending.append(self._service)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if self.launcher is not None:
            await self.launcher.aclose()

    async def artifact(self, task_id):
        rows = await self.team.service.tasks(self.team.lease.run_id)
        row = next(row for row in rows if row["task_id"] == task_id)
        if row["status"] != "completed" or row["result"] is None:
            raise ValueError("task result is not committed")
        result = ResearchHandoff.model_validate(row["result"])
        result.assessment["handoff"] = row["handoff_assessment"]
        async with self.team.transport.store.pool.acquire() as db:
            await self.team.transport.guard_read(db)
        session_id = self.team.identity("task", task_id)
        native = await self.team.storage.get_session(
            self.team.lease.user_id, "", session_id
        )
        if native is not None:
            native.state = AgentState.model_validate(result.agent_state)
            native.state.tasks_context.tasks = [native_task(row)]
            await self.team.storage.update_session_state(
                self.team.lease.user_id, native.agent_id, session_id, native.state
            )
        data = result.model_dump_json().encode()
        checksum = hashlib.sha256(data).hexdigest()
        folder = (
            self.artifact_dir
            / self.team.identity("artifacts")
            / self.team.identity("task", task_id)
        )
        path = folder / (checksum + ".json")
        if row.get("result_artifact_sha256"):
            if (
                checksum != row["result_artifact_sha256"]
                or not path.exists()
                or hashlib.sha256(path.read_bytes()).hexdigest() != checksum
            ):
                raise ValueError("research artifact integrity failure")
            return result
        folder.mkdir(parents=True, exist_ok=True)
        temporary = folder / (uuid4().hex + ".tmp")
        try:
            with temporary.open("wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        await self.hit("artifact_written")
        async with self.team.transport.store.pool.acquire() as db, db.transaction():
            await self.team.transport.guard(db)
            await db.execute(
                """UPDATE research_team_tasks SET snapshot=snapshot || $3::jsonb
                   WHERE run_id=$1 AND task_id=$2 AND status='completed'""",
                self.team.lease.run_id,
                task_id,
                json.dumps(
                    {
                        "result_artifact_path": str(path),
                        "result_artifact_sha256": checksum,
                    }
                ),
            )
        return result


class _Worker:
    def __init__(self, host, task_id):
        self.host, self.task_id = host, task_id
        self.team = copy.copy(host.team)
        self.team.transport = copy.copy(host.team.transport)
        self.token = uuid4().hex
        self.parent_guard = host.team.transport.guard
        self.parent_guard_read = getattr(
            host.team.transport, "guard_read", host.team.transport.guard
        )
        self.team.transport.guard = self.guard
        self.team.transport.guard_read = self.guard_read
        self.team.service = type(host.team.service)(self.team.transport)
        self.member_id = None
        self.session = None
        self.current = None
        self.failure = None

    async def claim(self):
        async with self.team.transport.store.pool.acquire() as db, db.transaction():
            await self.parent_guard(db)
            schema = await db.fetchval("SELECT current_schema()")
            self.task_table = '"' + schema.replace('"', '""') + '".research_team_tasks'
            row = await db.fetchrow(
                """UPDATE research_team_tasks SET status='running', version=version+1,
                   snapshot=(snapshot - '_worker_error') || jsonb_build_object('_native_worker',
                     jsonb_build_object('token',$3::text,'epoch',$4::bigint,
                       'expires',extract(epoch from clock_timestamp())+$5::double precision))
                   WHERE run_id=$1 AND task_id=$2 AND owner IS NOT NULL
                     AND status IN ('pending','running') AND (
                       snapshot->'_native_worker' IS NULL
                       OR (snapshot->'_native_worker'->>'epoch')::bigint<>$4
                       OR (snapshot->'_native_worker'->>'expires')::double precision<=extract(epoch from clock_timestamp()))
                   RETURNING *""",
                self.team.lease.run_id,
                self.task_id,
                self.token,
                self.team.lease.fence,
                self.host.ttl,
            )
            if row is None:
                state = await db.fetchval(
                    "SELECT status FROM research_team_tasks WHERE run_id=$1 AND task_id=$2",
                    self.team.lease.run_id,
                    self.task_id,
                )
                if state == "completed":
                    return None
                if state in {"cancelled", "failed", "timed_out"}:
                    raise TaskStopped(state)
                raise WorkerBusy(self.task_id)
            # A member can restart without changing the Lead's run fence. The
            # atomic task lease above fences the previous Worker, so only its
            # replay-safe unfinished receipts may cross this attempt boundary.
            operation_table = self.team.transport.run_table.replace(
                '"as_recovery_runs"', '"as_recovery_operations"'
            )
            await db.execute(
                f"""UPDATE {operation_table} SET fence=0
                    WHERE run_id=$1 AND starts_with(key,$2) AND state='started'
                      AND replay_safe=1 AND fence=$3""",
                self.team.lease.run_id,
                f"team-worker:0:{self.task_id}:",
                self.team.lease.fence,
            )
            self.member_id = row["owner"]
            from market_scout.tasks.team_service import task_snapshot
            blockers = await db.fetch(
                "SELECT blocker_id FROM research_team_dependencies WHERE run_id=$1 AND task_id=$2 ORDER BY blocker_id",
                self.team.lease.run_id, self.task_id,
            )
            return {**task_snapshot(row), "execution_mode": row["execution_mode"], "phase": row["phase"],
                    "blockedBy": [item["blocker_id"] for item in blockers]}

    async def guard_read(self, db):
        """Lock-free worker fence check for read-only polling and inbox reads."""
        await self.parent_guard_read(db)
        current = await db.fetchval(
            """SELECT task_id FROM research_team_tasks WHERE run_id=$1 AND task_id=$2
               AND owner=$3 AND status IN ('running','completed')
               AND snapshot->'_native_worker'->>'token'=$4
               AND (snapshot->'_native_worker'->>'expires')::double precision>extract(epoch from clock_timestamp())""",
            self.team.lease.run_id,
            self.task_id,
            self.member_id,
            self.token,
        )
        if current is None:
            raise FenceLost("worker execution token expired, cancelled or superseded")

    async def guard(self, db):
        await self.parent_guard(db)
        current = await db.fetchval(
            """SELECT task_id FROM research_team_tasks WHERE run_id=$1 AND task_id=$2
               AND owner=$3 AND status IN ('running','completed')
               AND snapshot->'_native_worker'->>'token'=$4
               AND (snapshot->'_native_worker'->>'expires')::double precision>extract(epoch from clock_timestamp())""",
            self.team.lease.run_id,
            self.task_id,
            self.member_id,
            self.token,
        )
        if current is None:
            raise FenceLost("worker execution token expired, cancelled or superseded")

    async def journal_guard(self, conn):
        current = await conn.scalar(
            text(
                f"""SELECT task_id FROM {self.task_table} WHERE run_id=:run AND task_id=:task
                AND owner=:member AND status='running'
                AND snapshot->'_native_worker'->>'token'=:token
                AND (snapshot->'_native_worker'->>'expires')::double precision>extract(epoch from clock_timestamp())
                AND (CAST(:member_token AS text) IS NULL OR EXISTS (
                    SELECT 1 FROM {self.task_table.replace('research_team_tasks', 'research_team_members')} m
                    WHERE m.run_id=:run AND m.member_id=:member AND m.execution_token=:member_token
                      AND m.lease_expires>clock_timestamp() AND m.status NOT IN ('closed','failed') FOR SHARE))
                FOR SHARE"""
            ),
            {
                "run": self.team.lease.run_id,
                "task": self.task_id,
                "member": self.member_id,
                "token": self.token,
                "member_token": getattr(self.host, "member_token", None),
            },
        )
        if current is None:
            raise FenceLost("worker cannot commit a model or tool receipt")

    async def consume_inputs(self):
        async with self.team.transport.store.pool.acquire() as db:
            await self.guard_read(db)
        for event in await self.team.pending(self.member_id):

            body = event.payload.get("message")
            if event.type == "send_message" and isinstance(body, dict) and body.get("type") == "shutdown_request":
                async with self.team.transport.store.pool.acquire() as db:
                    current = await db.fetchval(
                        "SELECT session->>'shutdown_request' FROM research_team_members WHERE run_id=$1 AND member_id=$2",
                        self.team.lease.run_id, self.member_id,
                    )
                if current == event.event_id:
                    await self.team.send_message(
                        MemberIdentity(run_id=self.team.lease.run_id, member_id=self.member_id, name=self.member_id),
                        "shutdown-busy:" + event.event_id, "lead",
                        {"type": "shutdown_response", "request_id": event.event_id, "approve": False,
                         "reason": "当前研究任务尚未结束；请等待完成，或先使用 TaskStop 取消该任务后再关闭成员。"},
                    )

                async def acknowledge_shutdown(db, item):
                    # The response transaction owns the lifecycle decision.
                    pass

                await self.team.apply_input(self.member_id, event.event_id, acknowledge_shutdown)
                continue

            stop = event.type == "cancel_request" or (
                event.type == "task_stop" and event.payload.get("task_id") == self.task_id
            )

            async def apply(db, item):
                if stop:
                    await db.execute(
                        "UPDATE research_team_tasks SET status='cancelled',version=version+1 WHERE run_id=$1 AND task_id=$2 AND status='running'",
                        self.team.lease.run_id,
                        self.task_id,
                    )
                elif item.type in {"message", "send_message"}:
                    from market_scout.tasks.team_messages import message_text
                    await db.execute(
                        """UPDATE research_team_tasks SET snapshot=jsonb_set(snapshot,'{_team_feedback}',
                           coalesce(snapshot->'_team_feedback','[]'::jsonb) || $3::jsonb)
                           WHERE run_id=$1 AND task_id=$2""",
                        self.team.lease.run_id,
                        self.task_id,
                        json.dumps([message_text(item)]),
                    )

            await self.team.apply_input(self.member_id, event.event_id, apply)
            if stop:
                raise TaskStopped(event.type)
        async with self.team.transport.store.pool.acquire() as db:
            feedback = await db.fetchval(
                "SELECT snapshot->'_team_feedback' FROM research_team_tasks WHERE run_id=$1 AND task_id=$2",
                self.team.lease.run_id,
                self.task_id,
            )
        self.session.snapshot.feedback_by_task[self.task_id] = (
            json.loads(feedback) if feedback else []
        )

    def say_tool(self):
        identity = MemberIdentity(
            run_id=self.team.lease.run_id, member_id=self.member_id, name=self.member_id
        )

        async def say(input, context, progress):
            receipt = await self.team.say(
                identity,
                "say:" + self.task_id + ":" + context.tool_call_id,
                input.to,
                input.content,
            )
            return ToolResult(output=receipt)

        return build_tool(
            name="TeamSay",
            input_schema=_Say,
            description="Send durable research findings or questions to lead or a teammate.",
            call=say,
            origin=ToolOrigin.SYSTEM,
            effect=ToolEffect.COORDINATION_WRITE,
            execution_zone=ToolExecutionZone.HOST_CONTROL,
            concurrency_safe=True,
        )

    async def watch(self):
        try:
            renew_interval = max(0.1, min(self.host.ttl / 3, 5.0))
            next_renew = time.monotonic() + renew_interval
            async with TeamWakeupListener(
                self.team.transport.store.pool, self.team.lease.run_id
            ) as waiter:
                while True:
                    waiter.reset()
                    row = next(
                        row
                        for row in await self.team.service.tasks(self.team.lease.run_id)
                        if row["task_id"] == self.task_id
                    )
                    if row["status"] == "completed":
                        return
                    if row["status"] == "cancelled":
                        raise TaskStopped("cancelled")
                    await self.consume_inputs()
                    now = time.monotonic()
                    if now >= next_renew:
                        async with (
                            self.team.transport.store.pool.acquire() as db,
                            db.transaction(),
                        ):
                            await self.guard(db)
                            await db.execute(
                                """UPDATE research_team_tasks SET snapshot=jsonb_set(snapshot,'{_native_worker,expires}',
                                   to_jsonb(extract(epoch from clock_timestamp())+$3::double precision))
                                   WHERE run_id=$1 AND task_id=$2""",
                                self.team.lease.run_id,
                                self.task_id,
                                self.host.ttl,
                            )
                        next_renew = time.monotonic() + renew_interval
                    sleep_for = max(0.05, next_renew - time.monotonic())
                    await waiter.wait(sleep_for)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - stop the executor on lost authority
            self.failure = exc
            self.current.cancel()

    async def stop_for_budget(self, reason):
        watcher = getattr(self, "_watcher", None)
        if watcher:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        member = MemberIdentity(
            run_id=self.team.lease.run_id,
            member_id=self.member_id,
            name=self.member_id,
            role="researcher",
        )
        await self.team.command(
            "budget-stop:" + self.task_id,
            "task_budget_stop",
            {"task_id": self.task_id, "budget_reason": reason},
            member=member,
        )
        raise TaskBudgetStopped(reason)

    async def run(self):
        snapshot = await self.claim()
        if snapshot is None:
            return await self.host.artifact(self.task_id)
        self.current = asyncio.current_task()
        store = copy.copy(self.host.recovery.store)
        store.commit_guard = self.journal_guard
        self.session = RecoverySession(
            store,
            self.team.lease,
            self.host.recovery.snapshot.model_copy(deep=True),
            failpoint=self.host.failpoint,
            model_accounting=self.host.recovery.model_accounting,
        )
        parent_cache = getattr(self.host.recovery, "research_cache", None)
        if parent_cache is not None:
            from market_scout.agentscope_runtime.efficiency import ResearchCache

            self.session.research_cache = ResearchCache(self.session, parent_cache.directory.parent.parent)
            self.session.research_cache.locks = parent_cache.locks
        researcher = copy.copy(self.host.researcher)
        if getattr(researcher.offloader, "archive", None) is not None:
            from .context import RunContextOffloader
            researcher.offloader = RunContextOffloader(researcher.offloader.directory.parents[2], self.session, segmented=True)
            self.session.context_archive = researcher.offloader.archive
        original = researcher.models
        researcher.models = ResearchModels(
            original.factory,
            model_for=original.model_for,
            context_chars=original.context_chars,
            recovery=self.session,
        )
        quality = NativeResearchQuality(researcher.models, researcher.config_provider)
        researcher.quality = quality
        await self.team.task_session(self.task_id, self.member_id)
        member_context = await self.team.member_context(self.member_id)
        snapshot["member_context"] = member_context
        watcher = asyncio.create_task(self.watch())
        self._watcher = watcher
        active_exc: BaseException | None = None
        try:
            with self.session.scope("team-worker", 0), self.session.task(self.task_id):
                await self.consume_inputs()
                assignment = ResearchAssignment(
                    task_id=self.task_id,
                    research_topic=snapshot["research_topic"],
                    requirement_ids=snapshot["requirement_ids"],
                )
                if snapshot.get("_native_handoff"):
                    outcome = ResearchHandoff.model_validate(
                        snapshot["_native_handoff"]
                    )
                else:
                    execution_feedback = list(snapshot.get("pending_update_instructions", []))
                    execution_feedback.insert(0, "团队成员职责与目标（仍须遵守本任务的需求和来源契约）：" +
                                              json.dumps(member_context, ensure_ascii=False))
                    if snapshot.get("blockedBy"):
                        execution_feedback.append("本任务前置已完成并允许交付，质量评审状态以交接回执为准。使用 TaskGet 读取以下任务的研究工件并汇总，"
                                                  "仅在工件不能覆盖本任务时补充研究：" + json.dumps(snapshot["blockedBy"]))
                    reason = await self.host.budget_reason()
                    if reason:
                        await self.stop_for_budget(reason)
                    if snapshot.get("execution_mode") == "plan_approval":
                        from market_scout.agentscope_runtime.teams_planning import wait_for_plan
                        approved_plan = await wait_for_plan(self, researcher, snapshot)
                        execution_feedback.append("按 Lead 已批准的当前计划执行；超出计划范围须先向 Lead 提出修改：" +
                                                  json.dumps(approved_plan, ensure_ascii=False))
                    coordination = [self.say_tool()]
                    from market_scout.agentscope_runtime.teams_tools import member_tools
                    coordination = member_tools(self)
                    outcome = await researcher.run(
                        assignment,
                        snapshot["coverage_contract"],
                        execution_feedback,
                        coordination_tools=coordination,
                        worker_middlewares=[_Inputs(self)],
                    )
                    async with (
                        self.team.transport.store.pool.acquire() as db,
                        db.transaction(),
                    ):
                        await self.guard(db)
                        await db.execute(
                            "UPDATE research_team_tasks SET snapshot=snapshot || $3::jsonb WHERE run_id=$1 AND task_id=$2",
                            self.team.lease.run_id,
                            self.task_id,
                            json.dumps(
                                {"_native_handoff": outcome.model_dump(mode="json")}
                            ),
                        )
                    await self.host.hit("handoff_prepared")
                if snapshot.get("execution_mode"):
                    async with self.team.transport.store.pool.acquire() as db, db.transaction():
                        await self.guard(db)
                        await db.execute("UPDATE research_team_tasks SET phase='assessing',version=version+1 WHERE run_id=$1 AND task_id=$2",
                            self.team.lease.run_id, self.task_id)
                await self.team.admit_handoff(
                    "handoff:" + self.task_id,
                    self.member_id,
                    outcome,
                    snapshot["coverage_contract"],
                    _HandoffGate(quality, researcher.config_provider),
                )
                await self.host.hit("handoff_committed")
                # Stop control polling after terminal commit, then project the session.
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
                return await self.host.artifact(self.task_id)
        except asyncio.CancelledError as exc:
            active_exc = self.failure or exc
            if self.failure:
                raise self.failure
            raise
        except TaskBudgetStopped as exc:
            active_exc = exc
            raise
        except Exception as exc:
            active_exc = exc
            try:
                async with self.team.transport.store.pool.acquire() as db, db.transaction():
                    await self.parent_guard(db)
                    await db.execute(
                        """UPDATE research_team_tasks SET snapshot=snapshot || $3::jsonb
                           WHERE run_id=$1 AND task_id=$2 AND status='running'
                           AND snapshot->'_native_worker'->>'token'=$4""",
                        self.team.lease.run_id,
                        self.task_id,
                        json.dumps({"_worker_error": type(exc).__name__}),
                        self.token,
                    )
                    await notify_team_channel(db, self.team.lease.run_id, f"error:{self.task_id}")
            except FenceLost:
                logger.warning(
                    "Lost fence while recording worker error for task %s; preserving original %s",
                    self.task_id,
                    type(exc).__name__,
                )
            raise
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            # Do not release the leader's M6 run lease; expire only this attempt.
            # Never let a FenceLost during cleanup swallow an active business exception.
            try:
                async with self.team.transport.store.pool.acquire() as db, db.transaction():
                    await self.parent_guard(db)
                    await db.execute(
                        """UPDATE research_team_tasks SET snapshot=jsonb_set(snapshot,'{_native_worker,expires}','0')
                           WHERE run_id=$1 AND task_id=$2 AND snapshot->'_native_worker'->>'token'=$3""",
                        self.team.lease.run_id,
                        self.task_id,
                        self.token,
                    )
            except FenceLost:
                if active_exc is None:
                    raise
                logger.warning(
                    "Lost fence while expiring worker attempt for task %s; preserving original %s",
                    self.task_id,
                    type(active_exc).__name__,
                )
