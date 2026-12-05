"""Open-loop, paired compression of identical native messages with a blinded reader."""

import json
import re
import traceback
import unicodedata
from decimal import Decimal

from agentscope.agent import Agent
from agentscope.message import UserMsg
from pydantic import BaseModel, Field

from market_scout.agentscope_runtime.context import RunContextOffloader
from market_scout.agentscope_runtime.context_authority import prepare_constraints
from market_scout.agentscope_runtime.native_context import (
    ContextControlError,
    NativeResearchContext,
)
from market_scout.agentscope_runtime.recovery import RecoverySession, stable_input
from market_scout.agentscope_runtime.recovery_store import RecoveryStore, digest
from market_scout.agentscope_runtime.research_models import ResearchModels
from market_scout.agentscope_runtime.run_config import RunConfig

from .artifacts import write_json
from .fixtures import FixtureEnvironment
from .runner import configuration, environment


class ReaderAnswers(BaseModel):
    metric: str | None
    value_with_unit: str | None
    scope: str | None
    undisclosed: str | None
    effective_source: str | None


class PageChoice(BaseModel):
    reference: str | None
    offset: int = Field(ge=0)


class LocatedPageChoice(PageChoice):
    query: str | None = Field(default=None, min_length=1, max_length=256)
    line: int | None = Field(default=None, ge=1)


def exposure_complete(case, arm, row):
    if case.version == "1.0" or arm != "segmented_v2":
        return True
    coverage = row.get("mechanisms", {})
    return bool(
        coverage.get("offload")
        and coverage.get("cycles", 0) >= 1
        and (not case.pressure or coverage.get("periodic_rebuilds", 0) > 0)
    )


def normalized(text):
    text = "".join(unicodedata.normalize("NFKC", text or "").split()).casefold()
    return re.sub(r"\d+\.\d+", lambda m: format(Decimal(m[0]).normalize(), "f"), text)


def fact_value(field, text):
    value = normalized(text).strip("。，；;")
    if field == "scope":
        # "仅含持证冷藏库" and "持证冷藏库" specify the same scope. Negation is retained.
        return re.sub(r"^(?:仅包括|仅限于|仅统计|仅包含|仅限|仅含|限于)", "", value)
    return value


def score_answers(answers, gold, stale=None):
    fields = ("metric", "value_with_unit", "scope", "undisclosed", "effective_source")
    observed = [fact_value(k, answers.get(k)) for k in fields]
    expected = [
        fact_value(k, gold[g])
        for k, g in zip(
            fields,
            ("指标", "有效数值及单位", "统计范围", "未披露事项", "有效公告"),
            strict=True,
        )
    ]
    hits = sum(bool(a) and a == b for a, b in zip(observed, expected, strict=True))
    offered = sum(bool(a) for a in observed)
    return {
        "f1": 2 * hits / (offered + len(expected)),
        "true_positives": hits,
        "reported": offered,
        "expected": len(expected),
        "unsupported": offered - hits,
        "stale_value": bool(stale and normalized(stale) == observed[1]),
        "citation_correct": observed[-1] == expected[-1],
    }


async def raw_interval(case, phase, needed, model):
    """First whole original message group crossing the predetermined cumulative token boundary."""
    lo, hi = 0, 8

    async def size(count):
        return await model.count_tokens(case.replay_messages(phase, count), tools=[])

    while await size(hi) < needed:
        hi *= 2
    while lo < hi:
        mid = (lo + hi) // 2
        if await size(mid) >= needed:
            hi = mid
        else:
            lo = mid + 1
    messages = case.replay_messages(phase, lo)
    return messages, await model.count_tokens(messages, tools=[])


async def replay(
    case, strategy, directory, controls, catalog, budget, cap, runtime_directory=None
):
    from types import SimpleNamespace

    directory.mkdir(parents=True, exist_ok=True)
    workload = case.workload()
    runtime = runtime_directory or directory
    fixture = FixtureEnvironment(
        workload,
        runtime / "resources",
        context_windows=controls.get("model_context_window_overrides"),
    )
    settings = {
        **configuration(workload, "fixed"),
        **controls,
        "context_compression_strategy": strategy,
        "model_catalog_snapshot": catalog,
        "max_run_cost_micro_usd": cap,
    }
    store = RecoveryStore("sqlite+aiosqlite:///" + (runtime / "ledger.db").as_posix())
    await store.create_tables()
    owner = "context-replay"
    run_id = digest([case.id, strategy, str(directory.resolve())])[:32]
    cap_key = case.id + ":replay"
    result = {
        "case": case.id,
        "arm": strategy,
        "pressure": case.pressure,
        "tape_version": case.version,
        "mechanisms": {
            "offload": False,
            "cycles": 0,
            "last_rebuild_cycle": 0,
            "periodic_rebuilds": 0,
        },
        "checkpoints": [],
        "status": "unknown",
    }
    session = None
    reserved = False
    try:
        with environment(
            {k: v for k, v in settings.items() if k != "model_catalog_snapshot"}
        ):
            run = RunConfig.compile({"configurable": settings})
            snap = await store.create_from_config(
                owner, run_id, run, application={"configuration": run.snapshot()}
            )
            lease = await store.acquire(run_id, owner, ttl=3600)
            session = RecoverySession(store, lease, snap, ttl=3600)
            budget.reserve(cap_key, cap)
            reserved = True
            async with fixture.resources(
                run, run.compatibility_projection(), session
            ) as ports:
                models = ResearchModels(
                    ports.models, recovery=session, model_for=ports.model_for
                )
                base = models.agent_model("researcher", "replay")
                ctx = NativeResearchContext(
                    models, "researcher", base, run.compatibility_projection()
                )
                offload = RunContextOffloader(
                    runtime, session, segmented=strategy == "segmented_v2"
                )
                agent = Agent(
                    name="researcher",
                    model=ctx.model,
                    system_prompt="按当前有效约束核对市场资料，保留更正与来源。",
                    middlewares=[ctx],
                    context_config=ctx.config,
                    injection_config=ctx.injection,
                    offloader=offload,
                )
                target = controls["research_context_target_tokens"]
                raw_count = 0
                tape_hash = ""
                with session.scope("semantic-replay", 0):
                    for phase in range(1, 7 if case.pressure else 3):
                        batch, amount = await raw_interval(
                            case, phase, phase * target - raw_count, base
                        )
                        raw_count += amount
                        tape_hash = digest([tape_hash, stable_input(batch)])
                        new_user = [m for m in batch if m.role == "user"]
                        snap.messages.extend(new_user)
                        if offload.archive and new_user:
                            pending = await prepare_constraints(
                                SimpleNamespace(models=models),
                                snap,
                                "semantic-replay",
                                offload.archive,
                            )
                            if pending:
                                raise ValueError(
                                    "unexpected_unscripted_replay_conflict"
                                )
                        agent.state.context.extend(batch)
                        await agent.compress_context()
                        projection = agent.state.middle_context.get(
                            "segmented_context", {}
                        )
                        info = agent.state.middle_context.get("context_compression", {})
                        result["mechanisms"]["offload"] |= bool(
                            info.get("offloaded_blocks")
                        )
                        for field in ("cycles", "last_rebuild_cycle"):
                            result["mechanisms"][field] = max(
                                result["mechanisms"][field], projection.get(field, 0)
                            )
                        result["mechanisms"]["periodic_rebuilds"] = projection.get(
                            "periodic_rebuilds", 0
                        )
                        if phase not in (1, 2, 4, 6):
                            continue
                        visible = (await agent._prepare_model_input())["messages"]
                        question = UserMsg(
                            "reader",
                            f"只根据当前可见的研究资料回答{case.subject}的有效指标名称、"
                            "数值含单位、统计范围、明示未披露的事项和生效公告 URL。每项只给一个简短原文值，找不到填 null。",
                        )

                        async def read_answers(messages, mode):
                            reply = await models.structured(
                                "quality_evaluation",
                                "",
                                ReaderAnswers,
                                {},
                                messages=[*messages, question],
                                purpose="blind_context_reader",
                                operation_key=f"reader:{phase}:{mode}",
                            )
                            correct = phase >= (3 if case.pressure else 2)
                            answers = reply.model_dump()
                            return {
                                "answers": answers,
                                **score_answers(
                                    answers,
                                    case.facts(correct),
                                    case.old + case.unit if correct else None,
                                ),
                            }

                        closed = await read_answers(visible, "closed")
                        augmented = list(visible)
                        paths = list(
                            dict.fromkeys(
                                re.findall(
                                    r"run-context://[^\s<>'\"\\\]]+",
                                    "\n".join(m.model_dump_json() for m in visible),
                                )
                            )
                        )
                        read_count = 0
                        page_requests = []
                        located = bool(
                            offload.archive
                            and offload.archive.located
                            and case.version != "1.0"
                        )
                        for page_index in range(2):
                            if not paths:
                                break
                            choice = await models.structured(
                                "quality_evaluation",
                                "",
                                LocatedPageChoice if located else PageChoice,
                                {},
                                messages=[
                                    *augmented,
                                    question,
                                    UserMsg(
                                        "reader",
                                        (
                                            "可在一个可见引用内用 query 搜索原文关键词，或用 line/offset 按行定位。"
                                            "优先查找证据，避免顺序翻阅大文件。找不到相关引用填 null。可用引用："
                                            if located
                                            else "可选择一个可见引用及字符偏移回读，或填 null。可用引用："
                                        )
                                        + json.dumps(paths),
                                    ),
                                ],
                                purpose="blind_context_page",
                                operation_key=f"reader:{phase}:page:{page_index}",
                            )
                            if choice.reference not in paths:
                                break
                            page = await offload.read(
                                choice.reference,
                                session_id=agent.state.session_id,
                                offset=choice.offset,
                                limit=4096,
                                **(
                                    {"query": choice.query, "line": choice.line}
                                    if located
                                    else {}
                                ),
                            )
                            page_requests.append(
                                {**choice.model_dump(), "matches": page.get("matches")}
                            )
                            augmented.append(
                                UserMsg(
                                    "archive",
                                    json.dumps(page, ensure_ascii=False)
                                    if page.get("view") == "text"
                                    else page["content"],
                                )
                            )
                            read_count += 1
                        opened = (
                            await read_answers(augmented, "open")
                            if read_count
                            else closed
                        )
                        result["checkpoints"].append(
                            {
                                "point": phase,
                                "raw_tokens": raw_count,
                                "raw_hash": tape_hash,
                                "closed": closed,
                                "open": opened,
                                "pages": read_count,
                                "page_requests": page_requests,
                                "fact_position": case.fact_position(phase),
                                "compression": agent.state.middle_context.get(
                                    "context_compression", {}
                                ),
                            }
                        )
                        write_json(directory / "progress.json", result)
                result["status"] = "scored"
    except (ContextControlError, Exception) as error:
        cause = error.error if isinstance(error, ContextControlError) else error
        result["error"] = type(cause).__name__
        result["origin"] = [
            f.name + ":" + str(f.lineno)
            for f in traceback.extract_tb(cause.__traceback__)[-8:]
        ]
        if hasattr(cause, "kind"):
            result["error_kind"] = str(cause.kind)
        if (
            isinstance(cause, (KeyError, ImportError, AssertionError))
            or type(cause) is ValueError
        ):
            result["detail"] = str(cause)[:160]
    finally:
        try:
            if session:
                if reserved:
                    bill = await store.budget(run_id, owner)
                    budget.settle(cap_key, bill)
                    result["budget"] = bill
                await session.close()
        finally:
            await store.aclose()
    write_json(directory / "result.json", result)
    return result
