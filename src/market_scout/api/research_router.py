"""Browser-compatible commands for a host-bound native research application."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager

from fastapi import APIRouter, Depends, Header, HTTPException
from market_scout.api.admission import LimitedStreamingResponse

from market_scout.agentscope_runtime.recovery_store import (
    FenceLost,
    RecoveryConflict,
)
from market_scout.api.contracts import (
    HumanActionRequest,
    DraftReviewRequest,
    ResumeRunRequest,
    RunRequest,
)
from market_scout.api.streams import _sse, _sse_headers
from market_scout.configuration import Configuration
from market_scout.security.inputs import (
    validate_http_configurable,
    validate_http_metadata,
)
from security.rbac.database import session_scope
from security.rbac.dependencies import reauthorize_session, require_permissions
from security.rbac.schema_contract import uses_ruoyi
from security.rbac.permissions import (
    RESEARCH_RUN_CONTROL_OWN,
    RESEARCH_RUN_CREATE,
    RESEARCH_RUN_INTERACT_OWN,
    RESEARCH_RUN_READ_OWN,
)
from security.rbac.settings import get_settings


@contextmanager
def http_errors():
    """Keep ownership misses indistinguishable from absent run identifiers."""
    try:
        yield
    except KeyError:
        raise HTTPException(404, "Run not found") from None
    except (FenceLost, RecoveryConflict) as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


def build_research_router(service):
    """Install after the host binds configuration authorization and pipeline ports."""
    router = APIRouter()
    from market_scout.api.team_routes import build_team_router

    router.include_router(build_team_router(service))
    read = Depends(require_permissions(RESEARCH_RUN_READ_OWN.code))
    create = Depends(require_permissions(RESEARCH_RUN_CREATE.code))
    control = Depends(require_permissions(RESEARCH_RUN_CONTROL_OWN.code))
    interact = Depends(require_permissions(RESEARCH_RUN_INTERACT_OWN.code))
    idempotency = Header(default=None, alias="Idempotency-Key", max_length=256)
    event_cursor = Header(default=None, alias="Last-Event-ID")

    @router.post("/runs")
    async def create_run(
        request: RunRequest, principal=create, idempotency_key: str | None = idempotency
    ):
        with http_errors():
            run_id = await service.create(
                request, principal, idempotency_key=idempotency_key
            )
            return {"run_id": run_id, "events_url": f"/runs/{run_id}/events"}

    @router.get("/runs")
    async def list_runs(
        limit: int = 50,
        cursor: str | None = None,
        status: str | None = None,
        principal=read,
    ):
        with http_errors():
            if not 1 <= limit <= 100:
                raise ValueError("invalid_run_limit")
            try:
                return await service.list_runs(
                    principal.user_id, limit=limit, cursor=cursor, status=status
                )
            except ValueError as exc:
                if str(exc) == "invalid_cursor":
                    raise HTTPException(400, "invalid_cursor") from None
                raise

    @router.get("/runs/{run_id}")
    async def get_run(run_id: str, principal=read):
        with http_errors():
            return await service.snapshot(run_id, principal.user_id)

    @router.post("/runs/{run_id}/resume", status_code=202)
    async def resume_run(run_id: str, request: ResumeRunRequest, principal=control):
        with http_errors():
            validate_http_configurable(request.configurable)
            validate_http_metadata(request.metadata)
            await service.resume(run_id, principal.user_id, request.configurable, **({"principal": principal} if uses_ruoyi() else {}))
            return {"run_id": run_id, "status": "running"}

    @router.post("/runs/{run_id}/human-actions/{action_id}")
    async def human_action(
        run_id: str, action_id: str, request: HumanActionRequest, principal=interact
    ):
        with http_errors():
            return await service.decide(
                run_id,
                principal.user_id,
                action_id,
                request.action,
                request.message or "",
                **({"principal": principal} if uses_ruoyi() else {}),
                **({"source_selection": request.source_selection.model_dump(mode="json")} if request.source_selection else {}),
                **({"expected_version": request.expected_version} if request.expected_version is not None else {}),
                **({"extension_seconds": request.extension_seconds} if request.extension_seconds is not None else {}),
                **({"limits": request.limits} if request.limits is not None else {}),
            )

    @router.get("/runs/{run_id}/review-drafts")
    async def review_drafts(run_id: str, principal=read):
        with http_errors():
            state, _ = await service.store.load(run_id, principal.user_id)
            return {"items": [{"sha256": sha, "attempt": row["attempt"], "review": row.get("review"),
                               "scope": "review_draft", "delivered": False}
                              for sha, row in state.application.get("report_review_artifacts", {}).items()]}

    @router.get("/runs/{run_id}/review-drafts/{sha256}")
    async def review_draft(run_id: str, sha256: str, principal=read):
        from market_scout.agentscope_runtime.derived_review import read_draft
        with http_errors():
            state, _ = await service.store.load(run_id, principal.user_id)
            artifact = state.application.get("report_review_artifacts", {}).get(sha256)
            if artifact is None:
                raise KeyError("draft not found")
            markdown = read_draft(state, sha256)
            return {**artifact, "markdown": markdown, "scope": "review_draft"}

    review_control = Depends(require_permissions(RESEARCH_RUN_CREATE.code, RESEARCH_RUN_CONTROL_OWN.code,
                                                RESEARCH_RUN_READ_OWN.code))

    @router.post("/runs/{run_id}/draft-reviews/preview")
    async def preview_draft_review(run_id: str, request: DraftReviewRequest, principal=review_control):
        with http_errors():
            return await service.create_review(run_id, request, principal, None, preview=True)

    @router.post("/runs/{run_id}/draft-reviews", status_code=202)
    async def create_draft_review(run_id: str, request: DraftReviewRequest, principal=review_control,
                                  idempotency_key: str | None = idempotency):
        with http_errors():
            child = await service.create_review(run_id, request, principal, idempotency_key)
            return {"run_id": child, "parent_run_id": run_id}

    @router.get("/runs/{run_id}/review-versions")
    async def review_versions(run_id: str, principal=read):
        from sqlalchemy import select
        from market_scout.agentscope_runtime.execution_receipts import execution_receipts
        with http_errors():
            state, _ = await service.store.load(run_id, principal.user_id)
            table = service.store.runs
            async with service.store.engine.connect() as conn:
                product = table.c.snapshot["report_product"]
                children = (await conn.execute(select(table.c.run_id, table.c.snapshot["status"].as_string(),
                    product["completion_status"].as_string(), product["report_review"]["decision"].as_string(),
                    product["report_review"]["skipped"].as_boolean(), product["report_review"]["degraded"].as_boolean()).where(
                    table.c.user_id == principal.user_id,
                    table.c.snapshot["application"]["review_derivation"]["parent_run_id"].as_string() == run_id))).all()
            return {"parent": state.application.get("review_derivation"),
                    "can_create": principal.has(RESEARCH_RUN_CREATE.code) and principal.has(RESEARCH_RUN_CONTROL_OWN.code),
                    "children": [{"run_id": child, "status": status, "completion_status": completion,
                        "review_passed": completion == "success" and verdict == "pass" and not skipped and not degraded}
                        for child, status, completion, verdict, skipped, degraded in children],
                    "drafts": list(state.application.get("report_review_artifacts", {})),
                    "draft_attempts": {sha: r.get("attempt") for sha, r in state.application.get("report_review_artifacts", {}).items()},
                    "delivered_sha256": state.application.get("delivered_sha256"),
                    "evidence_sha256": state.application.get("review_evidence_sha256"),
                    "config_fingerprint": state.application.get("review_config_fingerprint"),
                    "requirements": [{"id": r["requirement_id"], "text": r["text"], "subject": r.get("subject")} for r in
                        state.coverage_contract.get("requirements", []) if r.get("kind", "factual") == "factual"],
                    "execution": await execution_receipts(service.store, run_id, principal.user_id)}

    @router.post("/runs/{run_id}/cancel")
    async def cancel_run(run_id: str, principal=control):
        with http_errors():
            return await service.cancel(run_id, principal.user_id)

    @router.delete("/runs/{run_id}")
    async def delete_run(run_id: str, force: bool = False, dry_run: bool = False, principal=control):
        with http_errors():
            return await service.retention.delete(run_id, principal, force=force, dry_run=dry_run)

    async def stream(
        run_id,
        principal,
        cursor,
        *,
        initial_events=None,
        initial_status: str | None = None,
    ):
        config = Configuration.from_runnable_config(None)
        loop = asyncio.get_running_loop()
        last_business_at = last_heartbeat_at = last_auth = loop.time()
        waiting_timeout = float(
            getattr(config, "sse_waiting_timeout_seconds", 0.0) or 0.0
        )
        shutdown_event = getattr(service, "sse_shutdown", None)
        first_tick = True

        def _should_stop() -> bool:
            return bool(
                service.closed
                or (shutdown_event is not None and shutdown_event.is_set())
            )

        while not _should_stop():
            now = loop.time()
            if (
                principal.session_id
                and now - last_auth >= get_settings().sse_reauth_interval
            ):
                async with session_scope() as db:
                    if await reauthorize_session(db, principal) is None:
                        return
                last_auth = now
            if first_tick and initial_events is not None and initial_status is not None:
                records, status = initial_events, initial_status
                first_tick = False
            else:
                first_tick = False
                # Incremental ledger read: scan only newly appended outbox rows while
                # reading authoritative run status so a terminal event is never missed.
                records, _latest, status, _ro = await service.events_since(
                    run_id, principal.user_id, after=cursor
                )
            for event in records:
                if event.sequence <= cursor:
                    continue
                yield _sse(event)
                now_ev = loop.time()
                cursor = event.sequence
                last_business_at = now_ev
                last_heartbeat_at = now_ev
            if status in {"completed", "failed", "cancelled"}:
                return
            if (
                waiting_timeout > 0
                and str(status).startswith("awaiting_")
                and loop.time() - last_business_at >= waiting_timeout
            ):
                return
            if loop.time() - last_heartbeat_at >= config.sse_heartbeat_seconds:
                yield ": keep-alive\n\n"
                last_heartbeat_at = loop.time()
            poll_seconds = config.sse_poll_interval_ms / 1000
            if shutdown_event is not None:
                try:
                    await asyncio.wait_for(shutdown_event.wait(), timeout=poll_seconds)
                    return
                except TimeoutError:
                    pass
            else:
                await asyncio.sleep(poll_seconds)

    @router.get("/runs/{run_id}/events")
    async def events(
        run_id: str,
        after: int = 0,
        last_event_id: str | None = event_cursor,
        principal=read,
    ):
        try:
            cursor = int(last_event_id) if last_event_id is not None else after
        except ValueError:
            raise HTTPException(400, "invalid_event_cursor") from None
        if cursor < 0:
            raise HTTPException(400, "invalid_event_cursor")
        # Enforce per-user + global SSE admission quotas BEFORE any DB/projection work.
        token = await service.admission._reserve_sse_connection(
            principal, Configuration.from_runnable_config(None)
        )
        try:
            with http_errors():
                records, latest_seq, status, read_only = await service.events_since(
                    run_id, principal.user_id, after=cursor
                )
            if cursor > latest_seq:
                raise HTTPException(409, "event_cursor_ahead")
        except BaseException:
            await service.admission.release_sse_connection(token)
            raise
        return LimitedStreamingResponse(
            (_sse(event) for event in records)
            if read_only
            else stream(
                run_id,
                principal,
                cursor,
                initial_events=records,
                initial_status=status,
            ),
            admission=service.admission,
            release_token=token,
            media_type="text/event-stream",
            headers=_sse_headers(),
        )

    @router.post("/runs/stream")
    async def create_stream(request: RunRequest, principal=create):
        token = await service.admission._reserve_sse_connection(
            principal, Configuration.from_runnable_config(None)
        )
        try:
            with http_errors():
                run_id = await service.create(request, principal)
        except BaseException:
            await service.admission.release_sse_connection(token)
            raise
        return LimitedStreamingResponse(
            stream(run_id, principal, 0),
            admission=service.admission,
            release_token=token,
            media_type="text/event-stream",
            headers=_sse_headers(),
        )

    from market_scout.api.publications import build_publication_router

    router.include_router(build_publication_router(service))

    return router
