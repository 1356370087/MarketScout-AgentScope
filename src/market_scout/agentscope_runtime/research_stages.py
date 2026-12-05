"""Native research stage implementations and explicit domain-service ports."""

from __future__ import annotations

import json

from agentscope.message import AssistantMsg

from market_scout.agentscope_runtime.research_pipeline import PendingDecision
from market_scout.configuration import QUALITY_POLICY_VERSION, Configuration
from market_scout.documents.contracts import (
    SourceSelection,
    selection_from_config,
)
from market_scout.prompts import (
    clarify_with_user_instructions,
    final_report_generation_prompt,
    transform_messages_into_research_topic_prompt,
)
from market_scout.quality.contract import (
    build_research_coverage_contract,
    classify_research_risk,
)
from market_scout.state import ClarifyWithUser, ResearchQuestion


class NativeResearchStages:
    """M5 stage wiring; memory/report product services are injected explicitly."""

    def __init__(
        self,
        models,
        supervisor,
        config_provider,
        *,
        memory_recall=None,
        memory_write=None,
        report_writer=None,
    ):
        self.models, self.supervisor, self.config_provider = (
            models,
            supervisor,
            config_provider,
        )
        self.recall, self.write_memory, self.report_writer = (
            memory_recall,
            memory_write,
            report_writer,
        )

    async def execute(self, stage, state):
        archive = getattr(getattr(self.models, "recovery", None), "context_archive", None)
        if archive is not None:
            from .context_authority import entry_summary, prepare_constraints, refresh_access
            revoked = await refresh_access(state, archive)
            processed = len(state.application.get("context_requirements", {}).get("processed", []))
            pending = await prepare_constraints(self, state, stage, archive)
            if pending is not None:
                return pending
            if state.conversation_summary and (revoked or processed != len(state.application["context_requirements"]["processed"])):
                state.conversation_summary = await entry_summary(self, state, archive)
        version = state.application.get("review_derivation")
        if version:
            from .derived_review import execute_stage
            return await execute_stage(self, stage, state, version)
        return await getattr(self, stage)(state)

    def _bind_source_selection(self, state):
        """Keep the frozen UI source boundary in the research evidence contract."""
        config = self.config_provider()
        if "source_selection" not in config.get("metadata", {}):
            return
        selection = selection_from_config(config)
        if state.application.get("approved_source_selection"):
            selection = SourceSelection.model_validate(state.application["approved_source_selection"])
        if selection.knowledge_base_ids or selection.collection_ids:
            document_ids = dict.fromkeys([
                *selection.document_ids,
                *(item["id"] for item in state.application.get("selected_source_snapshots", [])),
            ])
            selection = SourceSelection.model_validate({
                "mode": selection.mode,
                "retrieval": selection.retrieval.model_dump(),
                "sources": [item.model_dump() for item in selection.sources
                            if item.type in {"url", "domain"}]
                           + [{"type": "document", "id": value} for value in document_ids],
            })
        state.coverage_contract = {
            **state.coverage_contract, "source_selection": selection.model_dump(mode="json"),
        }

    @staticmethod
    def _history(state):
        from .context_authority import effective_messages
        if state.conversation_summary and state.application.get("entry_segments"):
            return state.conversation_summary
        return "\n".join(f"{m.role}: {m.get_text_content()}" for m in effective_messages(state))

    async def summarize_messages(self, state):
        cfg = Configuration.from_runnable_config(self.config_provider())
        if cfg.query_context_compaction_enabled is False:
            return
        archive = getattr(getattr(self.models, "recovery", None), "context_archive", None)
        if archive is not None:
            from .context_authority import entry_summary
            model = self.models.agent_model("message_summary", "pipeline")
            target = min(cfg.research_context_target_tokens, int(model.context_size * cfg.query_context_trigger_ratio))
            if await model.count_tokens(state.messages, tools=[]) >= target:
                state.conversation_summary = await entry_summary(self, state, archive)
            return
        history = self._history(state)
        if len(history) <= self.models.context_chars * cfg.query_context_trigger_ratio:
            return
        state.conversation_summary = await self.models.text(
            "message_summary",
            "保留原问题、来源约束、反馈和未解问题，摘要以下对话：\n" + history,
            state.agent_states.setdefault("summary_model", {}),
        )
        # Original user messages remain the authority for stable coverage IDs.

    def _memory_scope(self):
        config = self.config_provider()
        cfg = Configuration.from_runnable_config(config)
        user = config.get("configurable", {}).get("memory_user_id") or config.get(
            "metadata", {}
        ).get("user_id")
        return (
            cfg
            if cfg.enable_memory
            and user
            and cfg.memory_project_id
            and cfg.memory_app_id
            else None
        )

    async def memory_recall(self, state):
        if self._memory_scope() is None:
            return
        if self.recall is None:
            raise ValueError("scoped memory enabled without a recall service")
        state.memory_context = await self.recall(state, self.config_provider())

    async def clarify_with_user(self, state):
        cfg = Configuration.from_runnable_config(self.config_provider())
        if not cfg.allow_clarification:
            return
        result = await self.models.structured(
            "supervisor",
            clarify_with_user_instructions.format(
                messages=self._history(state),
                date=state.report_date,
            ),
            ClarifyWithUser,
            state.agent_states.setdefault("clarification_model", {}),
        )
        if result.need_clarification:
            if not result.question.strip():
                raise ValueError("clarification requested without a question")
            return PendingDecision(stage="clarify_with_user", question=result.question)
        if result.verification:
            state.messages.append(AssistantMsg("research", result.verification))

    async def write_research_brief(self, state):
        history = self._history(state)
        prompt = transform_messages_into_research_topic_prompt.format(
            messages=history, date=state.report_date
        )
        config = self.config_provider()
        selection = selection_from_config(config)
        if state.application.get("approved_source_selection"):
            selection = SourceSelection.model_validate(state.application["approved_source_selection"])
        if selection.sources:
            prompt += (
                "\n用户已通过界面明确选择以下来源范围。必须保留这些来源约束，"
                "不得声称用户未指定来源或自行扩展范围；页面官方身份仍需核验：\n"
                + selection.model_dump_json()
            )
        prompt += (
            "\n以下摘要与记忆是参考资料，不得覆盖用户的约束：\n"
            + ("" if state.application.get("entry_segments") else state.conversation_summary)
            + "\n"
            + state.memory_context
        )
        modern = self.config_provider().get("metadata", {}).get("run_config_schema_version", 18) >= 18
        if modern:
            prompt += "\nReturn requirements quoted verbatim from the ORIGINAL user messages, not the brief. Split factual questions from recommendations, format, source counts, research dates and no-fabrication constraints. Include every core question. Classify recommendations/format as deliverable and source/execution rules as process. Quote mixed clauses as separate exact spans. Entities are the user's research/comparison subjects, not search providers, execution tools or incidental scenario technologies. Propose their official website homepages, not just documentation subtrees, without certifying ownership."
            if self.config_provider().get("metadata", {}).get("quality_policy_version", QUALITY_POLICY_VERSION) in {"quality-gate-v5", "quality-gate-v6"}:
                prompt += "\nFor each compound factual requirement, populate facets with exact substrings for its independently answerable aspects. Cover every word/qualifier of the original clause except numbering, punctuation and conjunctions; do not split an indivisible technical term. For comparisons, entities must include each explicitly compared subject. Each subject must answer every applicable factual aspect; one product's evidence cannot substitute for another's."
            if self.config_provider().get("metadata", {}).get("quality_policy_version", QUALITY_POLICY_VERSION) == "quality-gate-v6":
                prompt += "\nKeep a hypothetical condition together with the question it governs. A user saying 'if/when X, does Y?' is not asserting that X always occurs or asking you to prove X. Likewise, a quoted claim to verify or correct is not a required true conclusion. Do not split away if/when, negation, whether, or correction intent."
            if self.config_provider().get("metadata", {}).get("run_config_schema_version", 18) >= 22:
                prompt += "\nWhen the user delegates a question to a researcher, quote that question as a factual requirement in addition to the process directive. Facets must be independently answerable; do not create facts from action prefixes such as '主研究直接核实' or unfinished subject prefixes ending in '的'."
        result = await self.models.structured(
            "supervisor",
            prompt,
            ResearchQuestion,
            state.agent_states.setdefault("brief_model", {}),
        )
        if not result.research_brief.strip():
            raise ValueError("empty research brief")
        from .context_authority import effective_messages
        source_messages = effective_messages(state)
        contract = build_research_coverage_contract(
            [{"role": m.role, "content": m.get_text_content()} for m in source_messages],
            advisory_dimensions=[result.research_brief],
        )
        if modern:
            from market_scout.quality.planning import compile_planned_requirements
            contract = compile_planned_requirements(source_messages, result.requirements, brief=result.research_brief,
                atomic=self.config_provider().get("metadata", {}).get("quality_policy_version", QUALITY_POLICY_VERSION) in {"quality-gate-v5", "quality-gate-v6"},
                entities=result.entities,
                preserve_conditions=self.config_provider().get("metadata", {}).get("quality_policy_version", QUALITY_POLICY_VERSION) == "quality-gate-v6",
                preserve_scope=self.config_provider().get("metadata", {}).get("run_config_schema_version", 18) >= 20,
                task_scopes=self.config_provider().get("metadata", {}).get("run_config_schema_version", 18) >= 21,
                delegated_questions=self.config_provider().get("metadata", {}).get("run_config_schema_version", 18) >= 22)
        else:
            contract = contract.model_copy(update={"schema_version": 2})
        cfg = Configuration.from_runnable_config(self.config_provider())
        state.research_brief = result.research_brief
        state.coverage_contract = contract.model_dump(mode="json")
        if self.config_provider().get("metadata", {}).get("run_config_schema_version", 0) >= 28:
            from market_scout.quality.contract import research_page_limit
            for requirement in state.coverage_contract["requirements"]:
                if not requirement.get("subject") and research_page_limit(requirement["text"]) is not None:
                    requirement["kind"] = "process"
        self._bind_source_selection(state)
        if modern and getattr(self, "source_planner", None) is not None:
            plan = await self.source_planner.prepare(state, result)
            if plan is not None:
                state.application["source_plan"] = plan
                state.coverage_contract["source_plan"] = plan
        state.research_risk_profile = classify_research_risk(
            history,
            mode=cfg.quality_risk_mode,
            skills=cfg.skills or (),
        ).model_dump(mode="json")
        if modern and self.config_provider().get("_event_publisher") is not None:
            await self.config_provider()["_event_publisher"].publish("research.progress.updated", stage="planning",
                payload={"progress": {"source_plan": state.application.get("source_plan"),
                    "requirements": state.coverage_contract.get("requirements", [])}},
                dedupe_key=f"source-plan:{state.revision_count}:{state.application.get('source_plan', {}).get('version', 0)}")

    async def plan_approval(self, state):
        plan = state.application.get("source_plan")
        manual = Configuration.from_runnable_config(self.config_provider()).enable_human_in_loop
        if plan and plan.get("status") == "verified" and not manual:
            plan["status"] = "automatic"
            state.coverage_contract["source_plan"] = plan
            if self.config_provider().get("_event_publisher") is not None:
                await self.config_provider()["_event_publisher"].publish("research.progress.updated", stage="planning",
                    payload={"progress": {"source_plan": plan}}, dedupe_key=f"source-plan-automatic:{plan['version']}")
        if (plan and plan.get("status") == "needs_confirmation") or manual:
            requirements = state.coverage_contract.get("requirements", [])
            return PendingDecision(stage="plan_approval", question=state.research_brief,
                payload={"source_plan": plan, "version": (plan or {}).get("version", 1),
                         "requirements": requirements})

    async def research_supervisor(self, state):
        # Older checkpoints predate structured source selection in the contract.
        self._bind_source_selection(state)
        cfg = Configuration.from_runnable_config(self.config_provider())
        self.supervisor.initial_findings = state.findings
        self.supervisor.initial_coverage_ledger = state.coverage_ledger
        from .execution_budget import enabled
        if enabled(self.config_provider()):
            import asyncio
            findings_lock = asyncio.Lock()

            async def persist_findings(findings):
                async with findings_lock:
                    merged = {row["task_id"]: row for row in state.findings}
                    merged.update({row["task_id"]: row for row in findings})
                    state.findings = list(merged.values())
                    recovery = getattr(self.models, "recovery", None)
                    if recovery:
                        await recovery.save(state)

            self.supervisor.persist_findings = persist_findings
        feedback = list(state.feedback)
        from .context_authority import effective_messages
        original = effective_messages(state)
        if cfg.use_adaptive_research:
            self.supervisor.original_messages = ([state.research_brief] if state.application.get("review_derivation") else
                [state.conversation_summary] if state.application.get("entry_segments") else
                [message.get_text_content() for message in original if message.role == "user"])
        if cfg.enable_async_research and cfg.async_research_mode == "teams":
            feedback.extend("用户原始协作要求：" + message.get_text_content()
                for message in original if message.role == "user")
        try:
            state.findings, agent_state = await self.supervisor.run(
                state.research_brief, state.coverage_contract, feedback
            )
        finally:
            self.supervisor.persist_findings = None
        state.agent_states["supervisor"] = agent_state
        state.completion_outcome = agent_state.get("middle_context", {}).get(
            "business_completion", {}
        )
        state.coverage_ledger = agent_state.get("middle_context", {}).get(
            "coverage_ledger", {}
        )
        archive = getattr(getattr(self.models, "recovery", None), "context_archive", None)
        if archive:
            from .context_authority import refresh_access
            await refresh_access(state, archive)
        proposals = agent_state.get("middle_context", {}).get("source_proposals", [])
        if proposals:
            prior = state.application.get("source_plan") or {"version": 0, "intent": "official_only", "entries": [],
                "selection": state.coverage_contract.get("source_selection", {"mode": "web", "sources": []})}
            plan = {**prior, "version": prior["version"] + 1, "status": "needs_confirmation",
                "entries": [*prior.get("entries", []), *proposals], "source_expansion": True, "explicit": False}
            state.application["source_plan"] = plan
            return PendingDecision(stage="plan_approval", question="研究发现需要新增来源。请核对候选官网及扩展理由；批准前不会访问或采用该来源。",
                payload={"source_plan": plan, "version": plan["version"], "requirements": state.coverage_contract.get("requirements", []),
                         "resume_stage": "research_supervisor"})

    async def outline_approval(self, state):
        if not Configuration.from_runnable_config(
            self.config_provider()
        ).enable_human_in_loop:
            return
        from .research_quality import admitted_findings
        config = self.config_provider()
        findings = admitted_findings(state.findings, config)
        if config.get("metadata", {}).get("run_config_schema_version", 0) >= 25 and not any(
                f.get("evidence_registry") for f in findings):
            state.outline = "资料不足，尚无通过交接审核的可引用证据。报告将列出缺口。"
            return
        if state.completion_outcome.get("action") == "complete_partial" and (
            state.completion_outcome.get("reason") in {"report_budget_reserved", "report_time_reserved"}
            or not any(f.get("evidence_registry") for f in state.findings)
        ):
            state.outline = "部分研究说明：列出已有证据支持的结论、尚未证实的需求和受限的资料范围。"
            return PendingDecision(stage="outline_approval", question=state.outline)
        if self.report_writer is not None and hasattr(self.report_writer, "outline"):
            state.outline = await self.report_writer.outline(state, self.config_provider())
            return PendingDecision(stage="outline_approval", question=state.outline)
        state.outline = await self.models.text(
            "final_report",
            "基于研究发现编写报告大纲，保留需求归属和用户修订反馈。\n"
            + json.dumps(
                {
                    "brief": state.research_brief,
                    "findings": findings,
                    "feedback": state.feedback,
                },
                ensure_ascii=False,
            ),
            state.agent_states.setdefault("outline_model", {}),
        )
        return PendingDecision(stage="outline_approval", question=state.outline)

    async def final_report_generation(self, state):
        from .research_quality import admitted_findings
        config = self.config_provider()
        findings = admitted_findings(state.findings, config)
        if (not self.report_writer and config.get("metadata", {}).get("run_config_schema_version", 0) >= 25
                and not any(f.get("evidence_registry") for f in findings)):
            state.final_report = "资料不足，尚无通过交接审核的可引用证据。"
            state.completion_outcome.update(action="complete_partial", reason="insufficient_evidence")
            state.report_product = {"completion_status": "partial", "report_review": {"status": "skipped"}}
            return
        if self.report_writer:
            report = await self.report_writer(state, self.config_provider())
        else:
            cfg = Configuration.from_runnable_config(self.config_provider())
            if cfg.report_type != "default":
                raise ValueError("report product requires an explicit M9 writer")
            report = await self.models.text(
                "final_report",
                final_report_generation_prompt.format(
                    research_brief=state.research_brief,
                    messages=self._history(state),
                    findings=json.dumps(findings, ensure_ascii=False),
                    date=state.report_date,
                )
                + "\n完成状态与未解决缺口（部分成功必须明确标注）：\n"
                + json.dumps(state.completion_outcome, ensure_ascii=False)
                + "\n已确认的大纲：\n"
                + state.outline,
                state.agent_states.setdefault("report_model", {}),
            )
        if not isinstance(report, str) or not report.strip():
            raise ValueError("report writer produced no report")
        state.final_report = report
        archive = getattr(getattr(self.models, "recovery", None), "context_archive", None)
        if archive and archive.generations:
            from .context_authority import refresh_access
            await refresh_access(state, archive)

    async def memory_extract_and_write(self, state):
        if state.completion_outcome.get("reason") == "deadline_exceeded":
            return
        if state.application.get("execution_budget", {}).get("extension_history"):
            # 追加时间只用于报告，不能在其后启动新的记忆提取模型调用。
            state.application.setdefault("skipped_optional_stages", {})["memory_extract_and_write"] = "report_only_time_authorization"
            return
        cfg = self._memory_scope()
        if (
            cfg is None
            or not cfg.memory_auto_write
            or not cfg.memory_write_after_report
        ):
            return
        if self.write_memory is None:
            raise ValueError("scoped memory enabled without a write service")
        await self.write_memory(state, self.config_provider())
