"""Gateway model receipts and research budgets share the recovery SQL transaction."""

import math
import time

from fastapi import APIRouter, HTTPException

from market_scout.agentscope_runtime.recovery_store import (
    FenceLost,
    RecoveryConflict,
    UnknownOperation,
    digest,
)
from market_scout.budgets import BudgetExhausted, DeadlineExceeded
from market_scout.sandbox.crypto import (
    NonceReplayCache,
    SandboxDerivedKeys,
    validate_timestamp,
    verify_payload,
)
from market_scout.sandbox.internal_api import (
    BudgetFailRequest,
    BudgetReserveRequest,
    BudgetSettleRequest,
    OperationGetRequest,
    OperationTransitionRequest,
    ResearchDataRequest,
    ToolBudgetReserveRequest,
    ToolBudgetSettleRequest,
    ToolOperationGetRequest,
)

# 这些工具的物理抓取进入 fetch_calls 维度；其余工具只计 tool_calls。
GATEWAY_FETCH_TOOLS = frozenset({"fetch_url", "fetch_webpage", "web_research"})
GATEWAY_SEARCH_TOOLS = frozenset({"web_search", "tavily_search", "openai_web_search", "anthropic_web_search", "web_research", "source_discovery"})
GATEWAY_WEB_TOOLS = GATEWAY_FETCH_TOOLS | GATEWAY_SEARCH_TOOLS


class SQLGatewayLedger:
    """One physical V2 attempt per logical operation; unknown effects stay charged.

    Intermediate settle/fail notifications deliberately do not change accounting.
    Only the terminal receipt atomically changes both usage and operation state.
    This closes the old settle-before-receipt crash window.
    """

    def __init__(self, recovery, catalog):
        self.recovery, self.catalog = recovery, catalog

    @staticmethod
    def key(operation_id):
        return "gateway:model:" + operation_id

    @staticmethod
    def tool_key(operation_id):
        return "gateway:tool:" + operation_id

    def cost(self, model, usage):
        entry = self.catalog.get(model)
        if entry is None:
            raise ValueError("gateway model has no frozen price")
        return math.ceil(
            (
                usage["input_tokens"] * entry["input_cost_per_token"]
                + usage["output_tokens"] * entry["output_cost_per_token"]
            )
            * 1_000_000
        )

    async def reserve(self, request):
        session = self.recovery
        if not request.request_digest:
            raise ValueError("native ledger requires a V2 request digest")
        usage = {
            "model_calls": 1,
            "input_tokens": request.estimated_input_tokens,
            "output_tokens": request.estimated_output_tokens,
        }
        budget = await session.store.budget(session.lease.run_id, session.lease.user_id)
        if "cost_micro_usd" in budget["limits"]:
            usage["cost_micro_usd"] = self.cost(request.model_name, usage)
        result = await session.store.begin_operation(
            session.lease,
            self.key(request.logical_operation_id),
            "gateway:model",
            request.request_digest,
            reserve=usage,
            observation={"task_id": request.task_id, "stage": request.stage,
                         "agent_role": request.agent_role, "model": request.model_name,
                         "purpose": request.trace_metadata.get("purpose"),
                         "logical_call_id": request.trace_metadata.get("logical_call_id"),
                         "parent_tool_call_id": request.trace_metadata.get("parent_tool_call_id")},
        )
        if budget.get("deadline") is not None:
            result["deadline_at"] = budget["deadline"]
        if getattr(self, "research_cache", None) is not None:
            progress = await self.research_cache.progress()
            deadline = progress.get("tasks", {}).get(request.task_id, {}).get("deadline_at")
            if deadline is not None:
                result["deadline_at"] = min(deadline, result.get("deadline_at", deadline))
        return result

    def tool_identity(self, request):
        identity = {
            "task_id": request.task_id,
            "stage": request.stage,
            "tool_name": request.tool_name,
        }
        if (
            request.tool_name == "fetch_url"
            and getattr(self.recovery, "contract_version", 0) >= 32
        ):
            if not request.request_digest:
                raise ValueError("gateway_fetch_request_digest_required")
            identity["request_digest"] = request.request_digest
        return identity

    async def reserve_tool(self, request):
        """Gateway 执行的工具在 SQL 权威记一次 tool_calls（含抓取维度）。

        幂等重放由请求方的工具元数据决定：非幂等工具在"已执行未结算"窗口
        重试会进入未知隔离，不自动重放外部副作用。
        """
        session = self.recovery
        team = getattr(self, "team", None)
        if team is not None:
            async with team.transport.store.pool.acquire() as db:
                task = await db.fetchrow(
                    """SELECT phase,status,execution_mode FROM research_team_tasks WHERE run_id=$1 AND task_id=$2
                       AND execution_mode IS NOT NULL""", session.lease.run_id, request.task_id,
                )
            if task and task["execution_mode"] == "plan_approval" and task["phase"] in {"planning", "awaiting_plan_review", "awaiting_human"}:
                raise PermissionError("team_plan_approval_required")
            if task and (task["status"] != "running" or task["phase"] != "executing"):
                raise PermissionError("team_task_not_executing")
        if not request.logical_operation_id:
            raise ValueError("gateway tool operation requires a logical id")
        reserve = {"tool_calls": 1}
        shadow = request.tool_name in GATEWAY_SEARCH_TOOLS and getattr(self, "config", {}).get("configurable", {}).get("web_pipeline_mode") == "shadow"
        if (request.tool_name or "") in GATEWAY_FETCH_TOOLS or shadow:
            reserve["fetch_calls"] = request.fetch_calls if request.fetch_calls is not None else 1
        result = await session.store.begin_operation(
            session.lease,
            self.tool_key(request.logical_operation_id),
            "gateway:tool",
            self.tool_identity(request),
            replay_safe=request.idempotent is not False and request.tool_name not in GATEWAY_WEB_TOOLS,
            reserve=reserve,
            partial_fetches=request.fetch_calls is not None,
            observation={"task_id": request.task_id, "stage": request.stage,
                         "agent_role": "researcher", "tool_name": request.tool_name},
        )
        if not result["replayed"] and "fetch_calls" in reserve and request.fetch_calls is not None:
            result["fetch_grant"] = result.get("reservation", reserve)["fetch_calls"]
        if (not result["replayed"] and request.tool_name in GATEWAY_WEB_TOOLS
                and session.snapshot.coverage_contract):
            # The host's live recovery snapshot is authoritative; never accept
            # a caller-supplied contract to widen the source boundary.
            result["coverage_contract"] = session.snapshot.coverage_contract
            preparation = session.snapshot.application.get("source_preparation", {})
            if preparation.get("active") and request.task_id == preparation.get("task_id"):
                result["coverage_contract"] = preparation["contract"]
        if getattr(self, "research_cache", None) is not None:
            progress = await self.research_cache.progress()
            from market_scout.configuration import QUALITY_POLICY_VERSION
            if getattr(self, "config", {}).get("metadata", {}).get("quality_policy_version", QUALITY_POLICY_VERSION) in {"quality-gate-v5", "quality-gate-v6"}:
                result["evidence_requirement_ids"] = list(progress.get("tasks", {}).get(request.task_id, {}).get("requirements", []))
            budget = await session.store.budget(session.lease.run_id, session.lease.user_id)
            deadlines = [v for v in (budget.get("deadline"), progress.get("tasks", {}).get(request.task_id, {}).get("deadline_at")) if v is not None]
            if deadlines:
                result["deadline_at"] = min(deadlines)
        return result

    async def lookup_tool(self, request):
        """Return only a matching committed receipt, preserving unknown effects."""
        row = await self.recovery.store.operation_record(
            self.recovery.lease, self.tool_key(request.logical_operation_id))
        if row is None:
            return {"found": False}
        # Match the existing reservation contract, including historical runs.
        expected = digest(self.tool_identity(request))
        if row["input_digest"] != expected:
            raise RecoveryConflict("gateway tool operation input changed")
        return {"found": True, "outcome": (row["result"] or {}).get("outcome")
                if row["state"] == "committed" else None}

    async def settle_tool(self, request):
        """结算一次 Gateway 工具调用；携带回执后重试可直接复用已提交结果。"""
        session = self.recovery
        key = self.tool_key(request.logical_operation_id)
        row = await session.store.operation_record(session.lease, key)
        if row is None:
            raise ValueError("gateway tool operation was not reserved")
        actual = dict(row["reservation"])
        if (
            request.fetch_calls is not None
            and "fetch_calls" in actual
            and request.fetch_calls >= 0
        ):
            # 实测物理抓取数覆盖保守预留；缺失时保持预留值，不当零。
            actual["fetch_calls"] = request.fetch_calls
        await session.store.commit_operation(
            session.lease,
            key,
            {"status": "tool_settled", "outcome": request.outcome, "web_diagnostics": request.diagnostics},
            actual=actual,
        )
        return {"status": "settled"}

    async def lookup(self, operation_id, request_digest):
        session = self.recovery
        row = await session.store.operation_record(
            session.lease, self.key(operation_id)
        )
        if row is None:
            return {"found": False}
        if row["input_digest"] != digest(request_digest):
            raise RecoveryConflict("gateway operation input changed")
        return {
            "found": True,
            "operation": row["result"]
            if row["state"] == "committed"
            else {"status": "dispatched", "outcome": None},
        }

    async def transition(self, request):
        session = self.recovery
        key = self.key(request.logical_operation_id)
        row = await session.store.operation_record(session.lease, key)
        if row is None:
            raise ValueError("gateway operation was not reserved")
        if request.status == "dispatched":
            return {"status": "dispatched"}
        result = {
            "status": request.status,
            "outcome": request.outcome,
            "error_type": request.error_type,
        }
        if row["state"] == "committed":
            # Store verifies that an idempotent retry has the same receipt.
            await session.store.commit_operation(session.lease, key, result)
            return result
        actual = dict(row["reservation"])
        if request.status in {"failed", "completed"}:
            outcome = request.outcome or {}
            usage = outcome.get("usage") or {}
            rejected = request.status == "failed" and outcome.get("error_code") in {
                "authentication", "permission_denied", "invalid_request",
            }
            if request.status == "failed" and outcome.get("error_code") == "model_not_dispatched":
                actual = {dimension: 0 for dimension in actual}
            elif rejected and not any(usage.get(k) is not None for k in ("input_tokens", "output_tokens")):
                # 明确未执行的拒绝可释放 token；请求尝试仍计一次。
                actual = {dimension: 0 for dimension in actual}
                actual["model_calls"] = 1
            else:
                # 部分或缺失用量保留该维度预留，不能以 `or 0` 抹掉未知。
                for dimension in ("input_tokens", "output_tokens"):
                    if usage.get(dimension) is not None:
                        actual[dimension] = usage[dimension]
                cost = outcome.get("response_cost_usd")
                if cost is not None:
                    actual["cost_micro_usd"] = math.ceil(cost * 1_000_000)
                elif outcome.get("requested_model") in self.catalog:
                    actual["cost_micro_usd"] = self.cost(outcome["requested_model"], actual)
        if request.status == "uncertain" and (request.outcome or {}).get("response_cost_usd") is not None:
            actual["cost_micro_usd"] = math.ceil(request.outcome["response_cost_usd"] * 1_000_000)
        await session.store.commit_operation(session.lease, key, result, actual=actual)
        return result


async def authorize_gateway_ledger(request, ledger, root_key, replay, *, key_purpose="gateway"):
    """Share signature, nonce and live lease checks with the compatibility host."""
    try:
        validate_timestamp(request.service_timestamp)
        keys = SandboxDerivedKeys.from_env(root_key or "", role="api")
        signing_key = (
            keys.worker_token_auth if key_purpose == "worker" else keys.service_auth
        )
        if not verify_payload(request.signed_payload(), request.service_signature, signing_key):
            raise ValueError("invalid service signature")
        replay.consume(
            f"native-{key_purpose}", request.service_nonce, expires_at=time.time() + 60
        )
    except ValueError:
        raise HTTPException(401, "sandbox_service_auth_invalid") from None
    lease = ledger.recovery.lease
    if lease.fence != request.fence_token:
        raise HTTPException(409, "stale_fence")
    try:
        async with ledger.recovery.store.transaction(lease):
            pass
    except FenceLost:
        raise HTTPException(409, "stale_fence") from None
    return ledger


async def issue_worker_task_token(request, ledger, root_key, replay):
    """Issue/renew a short-lived Ed25519 task token for an authenticated team worker."""
    await authorize_gateway_ledger(
        request, ledger, root_key, replay, key_purpose="worker"
    )
    if request.task_id == "supervisor":
        raise HTTPException(403, "worker_cannot_mint_supervisor_token")
    if request.member_id:
        from sqlalchemy import text

        try:
            async with ledger.recovery.store.transaction(ledger.recovery.lease) as (conn, _):
                member_row = (
                    await conn.execute(
                        text(
                            "SELECT 1 FROM research_team_members "
                            "WHERE run_id=:run AND member_id=:member"
                        ),
                        {"run": request.run_id, "member": request.member_id},
                    )
                ).first()
                if member_row is None:
                    raise HTTPException(403, "team_member_not_registered")
                task_row = (
                    await conn.execute(
                        text(
                            "SELECT owner FROM research_team_tasks "
                            "WHERE run_id=:run AND task_id=:task"
                        ),
                        {"run": request.run_id, "task": request.task_id},
                    )
                ).first()
                if task_row is not None and task_row[0] not in {None, request.member_id}:
                    raise HTTPException(403, "team_task_owner_mismatch")
        except FenceLost:
            raise HTTPException(409, "stale_fence") from None
    from market_scout.agentscope_runtime.sandbox_policy import CapabilityTokenIssuer
    from market_scout.configuration import Configuration
    from market_scout.sandbox.schema import policy_digest, resolve_profile

    cfg = Configuration.from_runnable_config(getattr(ledger, "config", None))
    bundle, profile_id, profile = resolve_profile(cfg)
    ttl = min(
        float(request.ttl_seconds or 300.0),
        600.0,
        float(profile.resources.timeout_seconds + 60),
    )
    issuer = CapabilityTokenIssuer.from_env(root_key or cfg.sandbox_root_signing_key or "")
    token, claims = issuer.issue(
        run_id=request.run_id,
        task_id=request.task_id,
        fence_token=request.fence_token,
        profile_id=profile_id,
        policy_digest=policy_digest(bundle),
        ttl_seconds=ttl,
    )
    return {
        "task_token": token,
        "expires_at": claims.expires_at,
        "jti": claims.jti,
        "profile_id": claims.profile_id,
        "policy_digest": claims.policy_digest,
    }


async def research_data_response(ledger, request):
    """Serve the same fenced cache contract from production and test routers."""
    cache = ledger.research_cache
    if request.action == "progress":
        return {"value": await cache.progress(request.value)}
    try:
        if request.action == "get":
            return {"value": await cache.get(request.key)}
        if request.action == "begin":
            return await cache.begin(request.key)
        if request.action == "commit":
            await cache.commit(request.key, request.value)
        else:
            await cache.abandon(request.key)
    except UnknownOperation:
        raise HTTPException(409, "research_cache_operation_unknown") from None
    return {"ok": True}


def build_gateway_ledger_router(resolve, root_key):
    """Resolve a host-owned live RecoverySession, never trust a caller's owner ID."""
    router = APIRouter(prefix="/internal/sandbox")
    replay = NonceReplayCache()

    async def authorize(request):
        ledger = await resolve(request.run_id)
        if ledger is None:
            raise HTTPException(404, "run_not_active")
        return await authorize_gateway_ledger(request, ledger, root_key, replay)

    @router.post("/research/data")
    async def research_data(request: ResearchDataRequest):
        return await research_data_response(await authorize(request), request)

    @router.post("/budgets/reserve")
    async def reserve(request: BudgetReserveRequest):
        try:
            return await (await authorize(request)).reserve(request)
        except DeadlineExceeded:
            raise HTTPException(408, "deadline_exceeded") from None
        except BudgetExhausted as exc:
            raise HTTPException(
                429, exc.to_wire()
            ) from None

    @router.post("/budgets/tool-reserve")
    async def tool_reserve(request: ToolBudgetReserveRequest):
        try:
            return await (await authorize(request)).reserve_tool(request)
        except DeadlineExceeded:
            raise HTTPException(408, "deadline_exceeded") from None
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        except BudgetExhausted as exc:
            raise HTTPException(
                429, exc.to_wire()
            ) from None
        except UnknownOperation:
            raise HTTPException(409, "tool_operation_unknown") from None

    @router.post("/operations/tool-get")
    async def get_tool(request: ToolOperationGetRequest):
        return await (await authorize(request)).lookup_tool(request)

    @router.post("/budgets/tool-settle")
    async def tool_settle(request: ToolBudgetSettleRequest):
        try:
            return await (await authorize(request)).settle_tool(request)
        except RecoveryConflict as exc:
            raise HTTPException(409, str(exc)) from None

    @router.post("/operations/get")
    async def get(request: OperationGetRequest):
        return await (await authorize(request)).lookup(
            request.logical_operation_id, request.request_digest
        )

    @router.post("/operations/transition")
    async def transition(request: OperationTransitionRequest):
        return await (await authorize(request)).transition(request)

    @router.post("/budgets/settle")
    async def settle(request: BudgetSettleRequest):
        await authorize(request)
        return {"status": "awaiting_receipt"}

    @router.post("/budgets/fail")
    async def fail(request: BudgetFailRequest):
        await authorize(request)
        return {"status": "awaiting_receipt"}

    from market_scout.sandbox.internal_api import TaskTokenIssueRequest

    @router.post("/tokens/issue")
    async def issue_token(request: TaskTokenIssueRequest):
        ledger = await resolve(request.run_id)
        if ledger is None:
            raise HTTPException(404, "run_not_active")
        return await issue_worker_task_token(request, ledger, root_key, replay)

    return router
