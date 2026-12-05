"""Fenced, session-owned original blocks. A working projection can always be discarded."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    Integer,
    String,
    Table,
    UniqueConstraint,
    func,
    insert,
    select,
)

from .recovery_store import RecoveryConflict, _no_credentials, digest


def archive_tables(metadata):
    blocks = Table(
        "as_context_blocks",
        metadata,
        Column("run_id", String, primary_key=True),
        Column("session_id", String, primary_key=True),
        Column("block_key", String, primary_key=True),
        Column("sequence_no", Integer, nullable=False),
        Column("turn_id", String, nullable=False),
        Column("message_id", String, nullable=False),
        Column("parent_message_id", String),
        Column("role", String, nullable=False),
        Column("kind", String, nullable=False),
        Column("tool_call_id", String),
        Column("occurred_at", DateTime(timezone=True), nullable=False),
        Column("content_digest", String, nullable=False),
        Column("content", JSON),
        Column("blob", String),
        Column("documents", JSON, nullable=False),
        UniqueConstraint("run_id", "session_id", "sequence_no"),
    )
    segments = Table(
        "as_context_segments",
        metadata,
        Column("run_id", String, primary_key=True),
        Column("session_id", String, primary_key=True),
        Column("segment_id", String, primary_key=True),
        Column("source_keys", JSON, nullable=False),
        Column("summary", JSON, nullable=False),
        Column("documents", JSON, nullable=False),
    )
    return blocks, segments


def document_dependencies(value, manifest_ids):
    """Resolve references only against documents belonging to the frozen run."""
    text = json.dumps(value, ensure_ascii=False)
    return sorted(identifier for identifier in manifest_ids if identifier in text)


def _immutable_blob(root: Path, body: bytes, checksum: str):
    root.mkdir(parents=True, exist_ok=True)
    path = root / (checksum + ".json")
    if path.is_file():
        return
    stream = NamedTemporaryFile(dir=root, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class ContextArchive:
    """The recovery lease serializes sequence allocation with all other run writes."""

    def __init__(self, runs_dir, recovery):
        self.recovery = recovery
        contract = recovery.snapshot.application.get("configuration", {}).get("contract", {})
        self.located = contract.get("metadata", {}).get("run_config_schema_version", 32) >= 32
        self.directory = Path(runs_dir) / recovery.lease.run_id / "context" / "original"
        if os.name == "nt":
            absolute = str(self.directory.resolve())
            if not absolute.startswith("\\\\?\\"):
                extended = (
                    "\\\\?\\UNC\\" + absolute[2:]
                    if absolute.startswith("\\\\")
                    else "\\\\?\\" + absolute
                )
                self.directory = Path(extended)
        self.run_id = recovery.lease.run_id
        self.blocks = recovery.store.context_blocks
        self.segments = recovery.store.context_segments
        manifest = recovery.snapshot.application.get("knowledge_manifest") or {}
        self.generations = {
            str(d["document_id"]): str(d["generation_id"])
            for d in manifest.get("documents", [])
        }

    def scope(self, table, session):
        return (table.c.run_id == self.run_id) & (table.c.session_id == session)

    async def revoked(self):
        if not self.generations:
            return set()
        from market_scout.knowledge.authz import readable_context_documents

        allowed = await readable_context_documents(
            self.recovery.lease.user_id, self.generations
        )
        return set(self.generations) - allowed

    async def append(self, session, turn, entries):
        """Append a batch before projection. Replayed blocks retain their original sequence and time."""
        if not entries:
            return []
        table = self.blocks
        keys = [block["block_key"] for block in entries]
        async with self.recovery.store.transaction(self.recovery.lease) as (conn, _):
            scope = self.scope(table, session)
            stored = {
                row["block_key"]: row
                for row in (
                    await conn.execute(
                        select(table).where(scope, table.c.block_key.in_(keys))
                    )
                ).mappings()
            }
            seq = (
                await conn.scalar(select(func.max(table.c.sequence_no)).where(scope))
                or 0
            )
            result = []
            for entry in entries:
                body = entry["content"]
                _no_credentials(body)
                key = entry["block_key"]
                from .recovery import stable_input

                checksum = digest(stable_input(body))
                if key in stored:
                    if stored[key]["content_digest"] != checksum:
                        raise RecoveryConflict(
                            "original context block changed on replay"
                        )
                    result.append(dict(stored[key]))
                    continue
                raw = json.dumps(
                    body, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ).encode()
                blob = None
                if len(raw) > 8192:
                    blob = hashlib.sha256(raw).hexdigest()
                    _immutable_blob(self.directory, raw, blob)
                seq += 1
                row = {
                    **entry,
                    "run_id": self.run_id,
                    "session_id": session,
                    "turn_id": turn,
                    "sequence_no": seq,
                    "content_digest": checksum,
                    "blob": blob,
                    "content": None if blob else body,
                }
                await conn.execute(insert(table).values(**row))
                stored[key] = row
                result.append(dict(row))
            return result

    def content(self, row):
        if not row["blob"]:
            return row["content"]
        raw = (self.directory / (row["blob"] + ".json")).read_bytes()
        if hashlib.sha256(raw).hexdigest() != row["blob"]:
            raise ValueError("context artifact checksum mismatch")
        return json.loads(raw)

    async def rows(self, session, *, keys=None, message_id=None):
        statement = select(self.blocks).where(self.scope(self.blocks, session))
        if keys is not None:
            if not keys:
                return []
            statement = statement.where(self.blocks.c.block_key.in_(keys))
        if message_id is not None:
            statement = statement.where(self.blocks.c.message_id == message_id)
        async with self.recovery.store.transaction(self.recovery.lease) as (conn, _):
            return [
                dict(row)
                for row in (
                    await conn.execute(statement.order_by(self.blocks.c.sequence_no))
                ).mappings()
            ]

    async def save_segment(self, session, identifier, sources, summary, documents):
        table = self.segments
        async with self.recovery.store.transaction(self.recovery.lease) as (conn, _):
            old = (
                (
                    await conn.execute(
                        select(table).where(
                            self.scope(table, session), table.c.segment_id == identifier
                        )
                    )
                )
                .mappings()
                .first()
            )
            if old:
                if old["source_keys"] != sources or old["summary"] != summary:
                    raise RecoveryConflict(
                        "context segment differs from committed revision"
                    )
                return
            await conn.execute(
                insert(table).values(
                    run_id=self.run_id,
                    session_id=session,
                    segment_id=identifier,
                    source_keys=sources,
                    summary=summary,
                    documents=sorted(documents),
                )
            )

    async def segment(self, session, identifier):
        table = self.segments
        async with self.recovery.store.transaction(self.recovery.lease) as (conn, _):
            row = (
                (
                    await conn.execute(
                        select(table).where(
                            self.scope(table, session), table.c.segment_id == identifier
                        )
                    )
                )
                .mappings()
                .first()
            )
        if not row:
            raise KeyError("context segment not found in this session")
        return dict(row)

    async def read(self, session, kind, identifier):
        revoked = await self.revoked()
        if kind == "index" and identifier == "segments":
            store = self.recovery.store
            op, event = store.ops, store.outbox
            # Only a committed compression publishes a segment. Orphans left by
            # a crash while writing an immutable artifact are not discoverable.
            statement = (
                select(op.c.result)
                .join(
                    event,
                    (op.c.run_id == event.c.run_id)
                    & (op.c.key == event.c.payload["operation_key"].as_string()),
                )
                .where(
                    op.c.run_id == self.run_id,
                    op.c.kind == "context:compress",
                    op.c.state == "committed",
                    op.c.result["agent_state"]["session_id"].as_string() == session,
                    event.c.payload["type"].as_string()
                    == "research.operation_committed",
                )
                .order_by(event.c.sequence.desc())
                .limit(1)
            )
            async with store.transaction(self.recovery.lease) as (conn, _):
                frame = (await conn.scalar(statement) or {}).get("agent_state", {})
            identifiers = (
                frame.get("middle_context", {})
                .get("segmented_context", {})
                .get("segments", [])
            )
            result = []
            for item in identifiers:
                row = await self.segment(session, item)
                if not revoked.intersection(row["documents"]):
                    result.append(
                        {
                            "reference": f"run-context://{self.run_id}/segment/{item}",
                            "source_count": len(row["source_keys"]),
                        }
                    )
            return result
        if kind == "segment":
            segment = await self.segment(session, identifier)
            if revoked.intersection(segment["documents"]):
                raise PermissionError("document access revoked")
            return {
                "source_keys": segment["source_keys"],
                "summary": segment["summary"],
            }
        if kind == "message":
            rows = await self.rows(session, message_id=identifier)
        elif kind == "block":
            rows = await self.rows(session, keys=[identifier])
        else:
            raise ValueError("unknown context reference")
        if not rows:
            raise KeyError("context not found in this session")
        if any(revoked.intersection(row["documents"]) for row in rows):
            raise PermissionError("document access revoked")
        return [
            {
                "sequence_no": row["sequence_no"],
                "message_id": row["message_id"],
                "tool_call_id": row["tool_call_id"],
                "role": row["role"],
                "block": self.content(row),
            }
            for row in rows
        ]


def occurred_at(value):
    if not value:
        return datetime.now(timezone.utc)
    parsed = datetime.fromisoformat(value)
    return parsed.astimezone(timezone.utc)
