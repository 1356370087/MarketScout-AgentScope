"""Transactional outbox and stable RocketMQ consumers using Claim-Check pointers."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from market_scout.tasks.team_protocol import TeamEvent
from market_scout.tasks.team_store import TeamStore

logger = logging.getLogger(__name__)

MAX_ENVELOPE_BYTES = 1024
MAX_V2_WIRE_BYTES = 4096
MAX_LEGACY_V1_BYTES = 65536
DEFAULT_MAX_DELIVERY_ATTEMPTS = 8
DEAD_LETTER_PREFIX = "dead_lettered:"

DeliveryState = Literal["pending", "published", "received", "applied", "dead_lettered"]


class TeamDeliveryEnvelopeV2(BaseModel):
    """Lightweight Claim-Check pointer (<1KB) sent across RocketMQ.

    The authoritative payload and recipient list always live in the committed
    PostgreSQL ``research_coordination_events`` record.
    """

    model_config = ConfigDict(extra="forbid")

    envelope_version: Literal[2] = 2
    run_id: str = Field(min_length=1, max_length=256)
    event_id: str = Field(min_length=1, max_length=256)
    fence_token: int = Field(default=0, ge=0)
    recipients: list[str] = Field(default_factory=list)


class TeamDeliveryDeadLettered(ValueError):
    """Raised when team coordination messages reached terminal dead-letter state."""

    def __init__(self, event_ids: list[str], errors: dict[str, str] | None = None):
        self.event_ids = list(event_ids)
        self.errors = dict(errors or {})
        detail = ", ".join(
            f"{eid}({self.errors.get(eid, 'dead_lettered')})" for eid in self.event_ids
        )
        super().__init__(f"team_messages_dead_lettered:{detail}")


def build_delivery_envelope(event: TeamEvent) -> bytes:
    """Serialize a Claim-Check v2 pointer guaranteed to stay under 1KB."""
    envelope = TeamDeliveryEnvelopeV2(
        run_id=event.run_id,
        event_id=event.event_id,
        fence_token=event.fence_token,
        recipients=list(event.recipients),
    )
    encoded = envelope.model_dump_json().encode("utf-8")
    if len(encoded) > MAX_ENVELOPE_BYTES:
        # Authoritative recipients are always resolved from PostgreSQL on receive().
        envelope = TeamDeliveryEnvelopeV2(
            run_id=event.run_id,
            event_id=event.event_id,
            fence_token=event.fence_token,
            recipients=[],
        )
        encoded = envelope.model_dump_json().encode("utf-8")
    return encoded


async def dead_lettered_events(pool, run_id: str) -> list[dict]:
    """Return all dead-lettered coordination outbox entries for a run."""
    async with pool.acquire() as db:
        rows = await db.fetch(
            """SELECT o.event_id, o.attempts, o.delivery_error
               FROM research_coordination_outbox o
               JOIN research_coordination_events e USING(event_id)
               WHERE e.run_id=$1 AND o.delivery_error LIKE $2
               ORDER BY e.sequence""",
            run_id,
            DEAD_LETTER_PREFIX + "%",
        )
    return [dict(row) for row in rows]


async def delivery_state(pool, run_id: str, event_id: str) -> DeliveryState:
    """Inspect the explicit delivery lifecycle state of a committed team event."""
    async with pool.acquire() as db:
        raw_event = await db.fetchval(
            "SELECT event FROM research_coordination_events WHERE run_id=$1 AND event_id=$2",
            run_id,
            event_id,
        )
        if raw_event is None:
            raise KeyError(f"team_event_not_found:{event_id}")
        event = TeamEvent.model_validate_json(raw_event)
        outbox = await db.fetchrow(
            "SELECT published_at, delivery_error FROM research_coordination_outbox WHERE event_id=$1",
            event_id,
        )
        receipts = await db.fetch(
            "SELECT recipient, applied FROM research_coordination_receipts WHERE event_id=$1",
            event_id,
        )
    if outbox is not None and str(outbox["delivery_error"] or "").startswith(
        DEAD_LETTER_PREFIX
    ):
        return "dead_lettered"
    expected = set(event.recipients)
    receipt_map = {row["recipient"]: bool(row["applied"]) for row in receipts}
    if expected and expected.issubset(receipt_map):
        if all(receipt_map[recipient] for recipient in expected):
            return "applied"
        return "received"
    if not expected and receipts:
        return "applied" if all(receipt_map.values()) else "received"
    if outbox is not None and outbox["published_at"] is not None:
        return "published"
    return "pending"


async def redrive_dead_lettered(pool, event_id: str) -> bool:
    """Reset a dead-lettered outbox entry so the relay loop retries delivery."""
    async with pool.acquire() as db:
        updated = await db.fetchval(
            """UPDATE research_coordination_outbox
               SET attempts=0, delivery_error=NULL, lease_token=NULL, lease_expires=NULL,
                   next_attempt=clock_timestamp()
               WHERE event_id=$1 AND delivery_error LIKE $2
               RETURNING event_id""",
            event_id,
            DEAD_LETTER_PREFIX + "%",
        )
    return updated is not None


class TeamDelivery:
    """Service-owned outbox relay and RocketMQ consumer for team coordination events."""

    def __init__(
        self,
        pool,
        settings,
        *,
        max_attempts: int = DEFAULT_MAX_DELIVERY_ATTEMPTS,
    ):
        self.store, self.settings = TeamStore(pool), settings
        self.max_attempts = max(1, int(max_attempts))
        self.producer = None
        self.consumers = []
        self.runner = None
        self.closed = False
        self._start_lock = asyncio.Lock()
        self.started = False

    def topic(self, control):
        return f"{self.settings.rocketmq_topic_prefix}_team_{'control' if control else 'events'}_v2"

    async def start(self):
        async with self._start_lock:
            if self.started and not self.closed:
                return
            self.closed = False
            from rocketmq.v5.client import ClientConfiguration, Credentials
            from rocketmq.v5.producer import Producer
            from market_scout.tasks.rocketmq_consumer import ManagedPushConsumer
            from rocketmq.v5.consumer.push.message_listener import (
                ConsumeResult,
                MessageListener,
            )
            from rocketmq.v5.model import FilterExpression

            cfg = self.settings
            client = ClientConfiguration(
                cfg.rocketmq_endpoint,
                Credentials(cfg.rocketmq_access_key, cfg.rocketmq_secret_key),
            )
            loop, host = asyncio.get_running_loop(), self

            class Listener(MessageListener):
                def consume(self, message):
                    future = asyncio.run_coroutine_threadsafe(
                        host.receive(bytes(message.body)), loop
                    )
                    try:
                        future.result(timeout=10)
                        return ConsumeResult.SUCCESS
                    except Exception:
                        logger.exception("Team message durable receipt failed")
                        return ConsumeResult.FAILURE

            topics = [self.topic(False), self.topic(True)]
            self.producer = Producer(client, topics=topics, tls_enable=cfg.rocketmq_tls)
            await asyncio.to_thread(self.producer.startup)
            try:
                for topic in topics:
                    consumer = ManagedPushConsumer(
                        client,
                        consumer_group=topic + "_delivery",
                        message_listener=Listener(),
                        subscription={topic: FilterExpression("*")},
                        tls_enable=cfg.rocketmq_tls,
                        consumption_thread_count=2,
                    )
                    self.consumers.append(consumer)
                    await asyncio.to_thread(consumer.startup)
                self.runner = asyncio.create_task(self.serve())
                self.started = True
            except BaseException:
                await self.aclose()
                raise

    async def receive(self, body: bytes):
        """Accept Claim-Check v2 pointers (and legacy v1 full events during transition)."""
        try:
            committed = await self._resolve_committed_event(body)
        except (ValidationError, ValueError, json.JSONDecodeError) as exc:
            async with self.store.pool.acquire() as db:
                await db.execute(
                    "INSERT INTO research_coordination_rejections(message_key,reason) VALUES($1,$2) ON CONFLICT DO NOTHING",
                    hashlib.sha256(body).hexdigest(),
                    type(exc).__name__,
                )
            logger.warning("Rejected invalid team message: %s", type(exc).__name__)
            return
        await self.store.receive(committed)

    async def _resolve_committed_event(self, body: bytes) -> TeamEvent:
        """Validate envelope against PostgreSQL committed coordination events."""
        raw = json.loads(body.decode("utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("invalid_team_message_envelope")
        if raw.get("envelope_version") == 2:
            if len(body) > MAX_V2_WIRE_BYTES:
                raise ValueError("claim_check_envelope_too_large")
            envelope = TeamDeliveryEnvelopeV2.model_validate(raw)
            async with self.store.pool.acquire() as db:
                original = await db.fetchval(
                    "SELECT event FROM research_coordination_events WHERE event_id=$1 AND run_id=$2",
                    envelope.event_id,
                    envelope.run_id,
                )
            if original is None:
                raise ValueError("message_not_committed_by_coordinator")
            committed = TeamEvent.model_validate_json(original)
            if envelope.fence_token != committed.fence_token:
                raise ValueError("envelope_fence_mismatch")
            if envelope.recipients and set(envelope.recipients) != set(
                committed.recipients
            ):
                raise ValueError("envelope_recipients_mismatch")
            return committed

        # Legacy v1 transition path: full serialized TeamEvent inside broker body.
        if len(body) > MAX_LEGACY_V1_BYTES:
            raise ValueError("message_too_large")
        event = TeamEvent.model_validate(raw)
        async with self.store.pool.acquire() as db:
            original = await db.fetchval(
                "SELECT event FROM research_coordination_events WHERE event_id=$1 AND run_id=$2",
                event.event_id,
                event.run_id,
            )
        if original is None or TeamEvent.model_validate_json(original) != event:
            raise ValueError("message_not_committed_by_coordinator")
        return TeamEvent.model_validate_json(original)

    async def publish(self, event: TeamEvent):
        """Publish a compact Claim-Check v2 pointer envelope to RocketMQ."""
        from rocketmq.v5.model import Message

        message = Message()
        message.topic = self.topic(event.is_control)
        message.body = build_delivery_envelope(event)
        message.keys = event.event_id
        await asyncio.to_thread(self.producer.send, message)

    async def once(self):
        token = uuid4().hex
        async with self.store.pool.acquire() as db:
            rows = await db.fetch(
                """UPDATE research_coordination_outbox o SET lease_token=$1,
                   lease_expires=clock_timestamp()+interval '30 seconds',attempts=attempts+1
                   WHERE event_id IN (SELECT event_id FROM research_coordination_outbox
                     WHERE published_at IS NULL
                       AND (delivery_error IS NULL OR delivery_error NOT LIKE $2)
                       AND next_attempt<=clock_timestamp()
                       AND (lease_expires IS NULL OR lease_expires<clock_timestamp())
                     ORDER BY next_attempt LIMIT 20 FOR UPDATE SKIP LOCKED)
                   RETURNING o.event_id,o.attempts""",
                token,
                DEAD_LETTER_PREFIX + "%",
            )
        for row in rows:
            try:
                async with self.store.pool.acquire() as db:
                    body = await db.fetchval(
                        "SELECT event FROM research_coordination_events WHERE event_id=$1",
                        row["event_id"],
                    )
                if body is None:
                    async with self.store.pool.acquire() as db:
                        await db.execute(
                            """UPDATE research_coordination_outbox
                               SET delivery_error=$3, lease_expires=NULL
                               WHERE event_id=$1 AND lease_token=$2""",
                            row["event_id"],
                            token,
                            DEAD_LETTER_PREFIX + "MissingEvent",
                        )
                    logger.error(
                        "Dead-lettered team outbox event %s: committed event missing",
                        row["event_id"],
                    )
                    continue
                await self.publish(TeamEvent.model_validate_json(body))
            except Exception as exc:
                dead_letter = int(row["attempts"]) >= self.max_attempts
                error_text = (
                    f"{DEAD_LETTER_PREFIX}{type(exc).__name__}"
                    if dead_letter
                    else type(exc).__name__
                )
                async with self.store.pool.acquire() as db:
                    await db.execute(
                        """UPDATE research_coordination_outbox SET delivery_error=$3,lease_expires=NULL,
                           next_attempt=clock_timestamp()+make_interval(secs=>$4)
                           WHERE event_id=$1 AND lease_token=$2""",
                        row["event_id"],
                        token,
                        error_text,
                        0 if dead_letter else min(60, 2 ** min(row["attempts"], 6)),
                    )
                if dead_letter:
                    logger.error(
                        "Dead-lettered team outbox event %s after %s attempts (%s)",
                        row["event_id"],
                        row["attempts"],
                        type(exc).__name__,
                    )
            else:
                async with self.store.pool.acquire() as db:
                    await db.execute(
                        """UPDATE research_coordination_outbox SET published_at=clock_timestamp(),delivery_error=NULL,
                           lease_expires=NULL WHERE event_id=$1 AND lease_token=$2""",
                        row["event_id"],
                        token,
                    )

    async def delivery_state(self, run_id: str, event_id: str) -> DeliveryState:
        return await delivery_state(self.store.pool, run_id, event_id)

    async def dead_lettered(self, run_id: str) -> list[dict]:
        return await dead_lettered_events(self.store.pool, run_id)

    async def redrive(self, event_id: str) -> bool:
        return await redrive_dead_lettered(self.store.pool, event_id)

    async def serve(self):
        while not self.closed:
            try:
                await self.once()
            except Exception:
                logger.exception("Team outbox relay retry")
            await asyncio.sleep(0.5)

    async def aclose(self):
        self.closed = True
        self.started = False
        if self.runner:
            self.runner.cancel()
            await asyncio.gather(self.runner, return_exceptions=True)
            self.runner = None
        for target in [*self.consumers, self.producer]:
            if target is not None:
                await asyncio.to_thread(target.shutdown)
        self.consumers.clear()
        self.producer = None
