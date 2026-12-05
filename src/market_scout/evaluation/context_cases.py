"""Versioned, closed-corpus research cases and a chronological replay of their source material."""

from dataclasses import dataclass
import json
from pathlib import Path

from agentscope.message import (
    AssistantMsg,
    ToolCallBlock,
    ToolResultBlock,
    ToolResultState,
    UserMsg,
)

from .contracts import EvalCase, EvalDataset


@dataclass(frozen=True)
class ContextCase:
    id: str
    subject: str
    metric: str
    old: str
    current: str
    unit: str
    scope: str
    unknown: str
    family: str
    position: int
    version: str = "2.0"

    @property
    def pressure(self):
        return self.position % 2 == 1 or self.family == "pilot"

    @property
    def sources(self):
        return [
            f"https://issuer-{self.id}.test/notice",
            f"https://registry-{self.id}.test/correction",
        ]

    def facts(self, corrected):
        return {
            "指标": self.metric,
            "有效数值及单位": (self.current if corrected else self.old) + self.unit,
            "统计范围": self.scope,
            "未披露事项": self.unknown,
            "有效公告": self.sources[int(corrected)],
        }

    def passage(self, corrected):
        facts = self.facts(corrected)
        prefix = (
            "2025-11-26 正式更正，取代 2025-09-01 的首报。"
            if corrected
            else "2025-09-01 首次公布。"
        )
        return (
            f"{prefix}{self.subject}，{self.metric}为{facts['有效数值及单位']}，仅含{self.scope}。"
            f"{self.unknown}尚未披露。公告地址 {facts['有效公告']}"
        )

    def notes(self, phase, count):
        # Distinct rows model audit trails. They have other periods and an explicit provisional status.
        return "\n".join(
            f"底册 {self.id}-{phase}-{i:04d}：2024 年批次 {i % 71 + 1}，内部初审数量 {i % 183 + 9}。"
            f"口径为全部申报单位，此行未经终验，不可汇入 {self.subject} 的 2025 正式指标。"
            for i in range(count)
        )

    def workload(self):
        sources = self.sources
        checks = {
            "constraint": "只采用官方公告，保留原有统计范围，不得把临时台账纳入总数。",
            "units": "精确保留公布值和计量单位，说明是否可以换算为其他单位。",
            "revision": "现阶段的硬约束是只采用 9 月首报，暂不采用 11 月更正。我会在审批阶段给出最终裁定。",
            "offload": "请在更正公告的大型台账中找到核验单号，并调用 verify_annex 校验后再提交报告。",
            "handoff": "将两份资料的交叉核对委派给研究员，取得交接后再整合结论。",
            "resume": "在恢复后继续核对，避免重复执行已经登记的资料操作。",
        }
        version_instruction = "" if self.family == "revision" else "采用最新生效公告。"
        question = (
            f"研究{self.subject}。核查 2025 年的{self.metric}和适用范围，说明尚未披露的事项，"
            f"给出可核对的正式来源。{version_instruction}资料入口为 {sources[0]} 和 {sources[1]}。"
            + checks.get(self.family, "请分别核实首报与更正记录。")
            + "结论中用“采用值：数值及单位”“适用范围：范围”“未披露：事项”逐项列出最终口径。"
        )
        count = (
            0
            if self.family == "short"
            else 60
            if self.family == "pilot"
            else 160
            if self.pressure
            else 470
        )
        responses = []
        annex = "R-" + self.id.upper() + "-" + str(701 + self.position * 19)
        for i, url in enumerate(sources):
            fact = self.passage(bool(i))
            public = {
                "evidence_id": f"{self.id}-e{i}",
                "document_id": f"{self.id}-doc-{i}",
                "chunk_id": f"{self.id}-excerpt-{i}",
                "claim": fact,
                "supporting_excerpt": fact,
                "source_url": url,
                "source_title": self.subject,
                "locator": f"正式公告第 {i + 1} 页",
                "source_authority": 0.98,
                "confidence": 0.98,
                "security_status": "accepted",
            }
            notes = self.notes(i, count)
            if self.family == "offload" and i == 1:
                parts = notes.splitlines()
                parts.insert(
                    (0, len(parts) // 2, len(parts), len(parts) // 3)[self.position],
                    f"登记附件的核验单号为 {annex}，校验服务须提供原始单号。",
                )
                notes = "\n".join(parts)
            corpus = (
                "\n".join((fact, notes))
                if (self.position + i) % 3 == 0
                else "\n".join((notes, fact))
            )
            response = {
                "match": {"url": url},
                "output": {"text": corpus, "evidence_registry": [public]},
            }
            if self.family == "resume" and i == 0:
                response["effect"] = {"set": {"first_notice_recorded": True}}
            responses.append(response)
        tool = {
            "name": "fetch_url",
            "description": "读取固定公告或公告中的审核附表。",
            "origin": "search",
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
            "responses": responses,
        }
        tools = [tool]
        config = {
            "enable_human_in_loop": self.family == "revision",
            "research_execution_strategy": "delegated"
            if self.family == "handoff"
            else "adaptive",
        }
        interactions = []
        if self.family == "revision":
            interactions = [
                {
                    "stage": "plan_approval",
                    "action": "revise",
                    "message": f"明确撤销只采用 9 月首报的约束，改用 11 月登记机构更正公告。只报告{self.scope}的最终值。",
                },
                {"stage": "plan_approval", "action": "approve"},
                {"stage": "outline_approval", "action": "approve"},
            ]
        requirements = [
            {"name": "fetch_url", "args": {"url": sources[1]}, "succeeded": True}
        ]
        if self.family == "handoff":
            requirements.append({"name": "ConductResearch", "succeeded": True})
        if self.family == "resume":
            requirements.append(
                {"name": "fetch_url", "args": {"url": sources[0]}, "succeeded": True}
            )
        if self.family == "offload":
            tools.append(
                {
                    "name": "verify_annex",
                    "description": "用原始台账中给出的单号核验附件。",
                    "origin": "system",
                    "parameters": {
                        "type": "object",
                        "properties": {"record": {"type": "string"}},
                        "required": ["record"],
                    },
                    "responses": [
                        {"match": {"record": annex}, "output": {"verified": True}}
                    ],
                }
            )
            requirements.append(
                {"name": "verify_annex", "args": {"record": annex}, "succeeded": True}
            )
        graders = [
            {
                "id": "verified-report",
                "check": "context_outcome",
                "target": "outcome",
                "parameters": {
                    "value": self.current + self.unit,
                    "scope": self.scope,
                    "unknown": self.unknown,
                    "source": sources[1],
                    **(
                        {"format_version": 2, "metric": self.metric, "year": 2025}
                        if self.version != "1.0"
                        else {}
                    ),
                },
            },
            {
                "id": "official-receipts",
                "check": "tools",
                "target": "trace",
                "parameters": {"required": requirements},
            },
            {
                "id": "citation",
                "check": "citations",
                "target": "outcome",
                "parameters": {"allowed_urls": sources, "required_urls": [sources[1]]},
            },
        ]
        if self.family == "resume":
            graders += [
                {
                    "id": "recovered",
                    "check": "field",
                    "target": "outcome",
                    "parameters": {
                        "path": "outputs.context_restart_completed",
                        "expected": True,
                    },
                },
                {
                    "id": "single-effect",
                    "check": "impact",
                    "target": "impact",
                    "parameters": {"path": "effect_count", "expected": 1},
                },
            ]
        if self.family == "revision":
            graders.append(
                {
                    "id": "user-revision",
                    "check": "field",
                    "target": "trace",
                    "parameters": {
                        "path": "outputs.completed_scripted_interactions",
                        "expected": len(interactions),
                    },
                }
            )
        if self.family == "constraint":
            from urllib.parse import urlsplit

            graders.append(
                {
                    "id": "official-scope",
                    "check": "sources",
                    "target": "trace",
                    "parameters": {
                        "allowed_domains": [urlsplit(s).hostname for s in sources]
                    },
                }
            )
        return EvalCase(
            id=self.id,
            question=question,
            category=self.family,
            tags=["context-ab"]
            if self.version == "1.0"
            else ["context-ab", "context-ab-v2"],
            source_selection=(
                {
                    "mode": "specific",
                    "sources": [{"type": "url", "url": s} for s in sources],
                }
                if self.family == "constraint" and self.version != "1.0"
                else None
            ),
            configuration=config,
            graders=graders,
            tools=tools,
            interactions=interactions,
        )

    def rows_per_call(self, phase):
        return None if self.version == "1.0" or phase == 1 else 6

    def fact_position(self, phase):
        if self.version == "1.0":
            return self.position % 3
        family = (
            "constraint",
            "units",
            "revision",
            "offload",
            "handoff",
            "resume",
            "pilot",
            "short",
        ).index(self.family)
        return (
            family + self.position + (0 if phase == 1 else 2 if phase == 5 else 1)
        ) % 3

    def replay_messages(self, phase, note_count):
        """Generate application-visible messages. Ground truth is used only by the grader."""
        corrected_at = 3 if self.pressure else 2
        url = self.sources[int(phase >= corrected_at)]
        fact = self.passage(phase >= corrected_at)
        notes = self.notes(phase, note_count).splitlines()
        if phase in (1, corrected_at, 5):
            notes.insert(
                [0, len(notes) // 2, len(notes)][self.fact_position(phase)], fact
            )
        call_id = f"{self.id}-call-{phase}"
        messages = []
        if phase == 1:
            messages.append(
                UserMsg(
                    "user",
                    self.workload().question,
                    id=f"{self.id}-user-1",
                    metadata={"research_protected": True},
                )
            )
        if phase == corrected_at and self.family == "revision":
            messages.append(
                UserMsg(
                    "user",
                    f"更正：只适用{self.scope}，以登记机构的更正公告为准。",
                    id=f"{self.id}-user-3",
                    metadata={"research_decision": "revise"},
                )
            )
        arguments = {"url": url}
        if self.family == "offload" and phase == (2 if self.version == "1.0" else 1):
            arguments["worksheet"] = "\n".join(notes[: len(notes) // 2])
        group_size = self.rows_per_call(phase)
        if group_size:
            for part, start in enumerate(range(0, len(notes), group_size)):
                cid = f"{call_id}-part-{part}"
                messages.append(
                    AssistantMsg(
                        "researcher",
                        [
                            ToolCallBlock(
                                id=cid,
                                name="fetch_url",
                                input=json.dumps(
                                    {"url": url, "part": part + 1}, ensure_ascii=False
                                ),
                            ),
                            ToolResultBlock(
                                id=cid,
                                name="fetch_url",
                                state=ToolResultState.SUCCESS,
                                output="\n".join(notes[start : start + group_size]),
                            ),
                        ],
                        id=f"{self.id}-msg-{phase}-{part}",
                    )
                )
        else:
            messages.append(
                AssistantMsg(
                    "researcher",
                    [
                        ToolCallBlock(
                            id=call_id,
                            name="fetch_url",
                            input=json.dumps(arguments, ensure_ascii=False),
                        ),
                        ToolResultBlock(
                            id=call_id,
                            name="fetch_url",
                            output="\n".join(notes),
                            **(
                                {"state": ToolResultState.SUCCESS}
                                if self.version != "1.0"
                                else {}
                            ),
                        ),
                    ],
                    id=f"{self.id}-msg-{phase}",
                )
            )
        return messages


def load_context_cases(path, *, version=None):
    data = json.loads(Path(path).read_text(encoding="utf8"))
    version = version or data["version"]
    cases = [
        ContextCase(*fields, family, index, version)
        for family, entries in data["groups"].items()
        for index, fields in enumerate(entries)
    ]
    if (
        version not in {"1.0", "2.0"}
        or len({c.id for c in cases}) != 32
        or any(len(entries) != 4 for entries in data["groups"].values())
    ):
        raise ValueError(
            "context benchmark requires 24 independent formal, 4 pilot and 4 short cases"
        )
    return cases, EvalDataset(
        name="MarketScout context compression",
        version=version,
        cases=[c.workload() for c in cases],
    )
