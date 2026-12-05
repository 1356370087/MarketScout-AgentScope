"""Map mutable AgentScope messages to immutable, replayable source blocks."""

from __future__ import annotations

from contextvars import ContextVar
import json
from uuid import uuid4

from agentscope.message import AssistantMsg, Msg, ToolResultBlock

from .context_archive import document_dependencies, occurred_at
from .recovery_store import digest


# Nested synchronous researchers inherit their dispatching assistant message.
parent_reply = ContextVar("context_parent_reply", default=None)
active_capture = ContextVar("active_context_capture", default=None)


async def record_dispatch(recovery, task_id):
    bound = active_capture.get()
    if bound:
        capture, agent = bound
        origin = {"turn": capture.turn, "parent": agent.state.reply_id}

        async def record():
            return origin

        await recovery.operation(
            "context:dispatch",
            origin,
            record,
            key="context:dispatch:" + task_id,
            replay_safe=True,
        )


class ContextCapture:
    def __init__(self, archive, session, turn, parent):
        self.archive, self.session, self.turn, self.parent = (
            archive,
            session,
            turn,
            parent,
        )
        self.pending_results = {}
        self.input_parent = parent

    @staticmethod
    def location(message, block):
        return f"{message.id}:{block.type}:{block.id}"

    async def save(self, state, message, blocks, *, documents=()):
        """Only the durable block receipt advances the working source map."""
        registry = state.middle_context.setdefault("context_sources", {})
        ordinals = state.middle_context.setdefault("context_ordinals", {})
        next_ordinal = ordinals.get(message.id, 0)
        entries, locations = [], []
        for block in blocks:
            location = self.location(message, block)
            # SDK clock hints and private reasoning are not original conversation data.
            if location in registry or block.type in {"thinking", "hint"}:
                continue
            tool_id = block.id if block.type in {"tool_call", "tool_result"} else None
            key = digest(
                [self.session, message.id, block.type, tool_id or next_ordinal]
            )
            next_ordinal += 1
            body = block.model_dump(mode="json")
            body["_message"] = {
                "name": message.name,
                "created_at": message.created_at,
                "metadata": message.metadata,
            }
            if block.type == "tool_call" and isinstance(block.input, str):
                from .recovery_store import _no_credentials

                try:
                    parsed = json.loads(block.input)
                except TypeError, ValueError:
                    parsed = None
                _no_credentials(parsed)
            deps = set(documents) | set(
                document_dependencies(body, self.archive.generations)
            )
            entries.append(
                {
                    "block_key": key,
                    "message_id": message.id,
                    "parent_message_id": self.input_parent
                    if message.role == "assistant"
                    else self.parent,
                    "role": message.role,
                    "kind": block.type,
                    "tool_call_id": tool_id,
                    "occurred_at": occurred_at(block.created_at),
                    "content": body,
                    "documents": sorted(deps),
                }
            )
            locations.append(location)
        rows = await self.archive.append(self.session, self.turn, entries)
        for location, row in zip(locations, rows, strict=True):
            registry[location] = row["block_key"]
        ordinals[message.id] = next_ordinal

    async def sync(self, state):
        for message in state.context:
            # New assistant text can depend on any document used in preceding tools.
            deps = (
                state.middle_context.get("context_read_documents", [])
                if message.role == "assistant" or message.name == "quality_gate"
                else ()
            )
            await self.save(state, message, message.content, documents=deps)

    async def governed_result(self, agent, call_id, name, outcome, status):
        """The domain tool boundary has the full result before both preview layers."""
        from .recovery_store import _no_credentials

        value = outcome.result.output if outcome.result else outcome.message.content
        if hasattr(value, "model_dump"):
            value = value.model_dump(mode="json")
        _no_credentials(value)
        text = (
            value
            if isinstance(value, str)
            else json.dumps(value, ensure_ascii=False, default=str)
        )
        block = ToolResultBlock(id=call_id, name=name, output=text, state=status)
        msg = AssistantMsg(agent.name, [], id=agent.state.reply_id)
        await self.sync(agent.state)
        deps = document_dependencies(value, self.archive.generations)
        if not deps and any(
            word in name.lower() for word in ("document", "knowledge", "wiki")
        ):
            deps = sorted(self.archive.generations)
        if name in {
            "ReadResearchEvidence",
            "ReadContextArtifact",
            "TaskGet",
            "ConductResearch",
        }:
            inherited = agent.state.middle_context.get("context_read_documents", ())
            deps = sorted(set(deps).union(inherited))
        await self.save(agent.state, msg, [block], documents=deps)
        seen = set(agent.state.middle_context.get("context_read_documents", ()))
        agent.state.middle_context["context_read_documents"] = sorted(seen.union(deps))
        if self.archive.located and name != "ReadContextArtifact" and (
                outcome.message.content.endswith(" chars]") and "\n[truncated " in outcome.message.content
                or len(text) >= agent.context_config.tool_result_limit and
                await agent.model.count_tokens([msg.model_copy(update={"content":[block]})],tools=[]) > agent.context_config.tool_result_limit):
            from .context_excerpts import assignment_text, ranked_preview
            key = agent.state.middle_context["context_sources"][self.location(msg,block)]
            preview = ranked_preview(block.model_dump(mode="json"),assignment_text(agent.state))
            preview.update(reference=f"run-context://{self.archive.run_id}/block/{key}",name=name)
            return json.dumps(preview,ensure_ascii=False)
        return None

    async def tool_event(self, state, event):
        kind = str(getattr(event, "type", "")).lower()
        if not kind.startswith("tool_result"):
            return
        call_id = event.tool_call_id
        if kind == "tool_result_start":
            self.pending_results[call_id] = AssistantMsg("tool", [], id=event.reply_id)
        message = self.pending_results.get(call_id)
        if not message:
            return
        message.append_event(event)
        if kind == "tool_result_end":
            block = message.content[0]
            # This stream contains the complete output even when the SDK saves a preview.
            deps = document_dependencies(
                block.model_dump(mode="json"), self.archive.generations
            )
            if (
                self.archive.generations
                and not deps
                and "document" in block.name.lower()
            ):
                deps = sorted(self.archive.generations)
            await self.save(state, message, [block], documents=deps)
            seen = set(state.middle_context.get("context_read_documents", ()))
            state.middle_context["context_read_documents"] = sorted(seen.union(deps))
            del self.pending_results[call_id]

    @classmethod
    async def bind(cls, agent, recovery, inputs):
        archive = getattr(agent.offloader, "archive", None)
        if archive is None or recovery is None:
            raise ValueError("segmented_v2 requires a leased context archive")
        key = recovery.key("context:reply-identity")
        original = (
            [inputs]
            if isinstance(inputs, Msg)
            else inputs
            if isinstance(inputs, list)
            else []
        )
        last_user = next(
            (m.id for m in reversed(recovery.snapshot.messages) if m.role == "user"),
            None,
        )

        async def allocate():
            origin = {}
            if parent_reply.get() is None:
                dispatch = await recovery.store.operation_record(
                    recovery.lease, "context:dispatch:" + recovery.task_id.get()
                )
                if dispatch and dispatch["state"] == "committed":
                    origin = dispatch["result"]
            return {
                "session": agent.state.session_id,
                "reply": uuid4().hex,
                "inputs": [m.id for m in original],
                "turn": origin.get("turn") or last_user or uuid4().hex,
                "parent": parent_reply.get() or origin.get("parent") or last_user,
            }

        identity = await recovery.operation(
            "context:reply-identity",
            {"inputs": original},
            allocate,
            key=key,
            replay_safe=True,
        )
        agent.state.session_id = identity["session"]
        capture = cls(
            archive, identity["session"], identity["turn"], identity["parent"]
        )
        bound = []
        for msg, stored_id in zip(original, identity["inputs"], strict=True):
            item = msg.model_copy(update={"id": stored_id}, deep=True)
            await capture.save(agent.state, item, item.content)
            bound.append(item)
        actual = (
            bound[0]
            if isinstance(inputs, Msg)
            else bound
            if isinstance(inputs, list)
            else inputs
        )
        if bound:
            capture.input_parent = bound[-1].id
        return capture, actual, identity["reply"]
