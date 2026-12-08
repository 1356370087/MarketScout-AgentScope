"""Application startup checks, maintenance tasks and graceful shutdown."""

from __future__ import annotations

from market_scout.platform.runtime import getenv as config_getenv

import asyncio
import contextlib
import hashlib
import logging
import os
import struct
import time
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import FastAPI

from market_scout.configuration import Configuration
from market_scout.documents.database import close_document_pool, initialize_document_schema
from market_scout.documents.embeddings import close_embedding_clients
from market_scout.documents.settings import get_document_settings
from market_scout.models.credentials import RunKeySettings
from market_scout.models.key_reconciler import run_key_reconciler_loop
from security.rbac import shutdown_rbac, startup_checks
from security.rbac.app_extension import StartupError, assert_schema_current
from security.rbac.schema_contract import BUSINESS_SCHEMA_HEAD

logger = logging.getLogger(__name__)

# Keep the API admission check aligned with the latest business migration. The
# migration is deployed before the API, so serving against an older schema is
# unsafe for the task metadata and team lifecycle contracts.
CURRENT_BUSINESS_SCHEMA_REVISION = BUSINESS_SCHEMA_HEAD


def control_plane_advisory_lock_key(deployment_id: str) -> int:
    """Derive a deterministic signed 64-bit PostgreSQL advisory lock key."""
    digest = hashlib.sha256(
        f"marketscout:control-plane:{deployment_id}".encode("utf-8")
    ).digest()
    return int(struct.unpack(">q", digest[:8])[0])


class ControlPlaneLeaderLock:
    """Dedicated PostgreSQL session-level Advisory Lock protecting single-instance API control.

    Holding this lock for the full lifespan prevents a second API instance or rolling
    restart overlap from reconciling away live team containers owned by the active host.
    If the underlying session drops or loses the lock, ``on_lock_lost`` fires immediately
    to stop admission and begin graceful shutdown.
    """

    def __init__(
        self,
        dsn: str | None,
        *,
        deployment_id: str,
        on_lock_lost: Callable[[], None],
        keepalive_interval_seconds: float = 10.0,
        connector: Callable[..., Awaitable[Any]] | None = None,
    ) -> None:
        self.dsn = dsn or ""
        self.deployment_id = deployment_id
        self.lock_key = control_plane_advisory_lock_key(deployment_id)
        self.on_lock_lost = on_lock_lost
        self.keepalive_interval_seconds = max(0.05, float(keepalive_interval_seconds))
        self._connector = connector
        self._conn: Any = None
        self._watchdog: asyncio.Task | None = None
        self.acquired = False
        self.lost = False

    def _is_postgresql(self) -> bool:
        return self.dsn.startswith(("postgresql://", "postgresql+asyncpg://", "postgres://"))

    async def acquire(self) -> bool:
        """Open a dedicated DB connection and acquire session-level pg_try_advisory_lock."""
        if not self._is_postgresql():
            self.acquired = True
            return True
        pg_dsn = self.dsn.replace("postgresql+asyncpg://", "postgresql://", 1)
        if self._connector is not None:
            conn = await self._connector(pg_dsn)
        else:
            import asyncpg

            conn = await asyncpg.connect(pg_dsn, command_timeout=10)
        try:
            granted = await conn.fetchval(
                "SELECT pg_try_advisory_lock($1)", self.lock_key
            )
            if not granted:
                await conn.close()
                raise RuntimeError(
                    f"control_plane_advisory_lock_held:{self.deployment_id}"
                )
            self._conn = conn
            self.acquired = True
            self.lost = False
            self._watchdog = asyncio.create_task(
                self._watch(), name="control-plane-advisory-lock"
            )
            return True
        except BaseException:
            if self._conn is None:
                with contextlib.suppress(Exception):
                    await conn.close()
            raise

    async def _still_held(self) -> bool:
        conn = self._conn
        if conn is None:
            return False
        is_closed = getattr(conn, "is_closed", None)
        if callable(is_closed) and is_closed():
            return False
        held = await conn.fetchval(
            """SELECT EXISTS(
                   SELECT 1 FROM pg_locks
                   WHERE locktype='advisory'
                     AND pid=pg_backend_pid()
                     AND granted
                     AND ((classid::bigint << 32) | (objid::bigint & 4294967295)) = $1
               )""",
            self.lock_key,
        )
        return bool(held)

    async def _watch(self) -> None:
        while self._conn is not None and not self.lost:
            await asyncio.sleep(self.keepalive_interval_seconds)
            try:
                if not await self._still_held():
                    self._trigger_lost("advisory_lock_not_present_in_pg_locks")
                    return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._trigger_lost(type(exc).__name__)
                return

    def _trigger_lost(self, reason: str) -> None:
        if self.lost:
            return
        self.lost = True
        self.acquired = False
        logger.critical(
            "Control-plane advisory lock lost for deployment %s (%s); initiating graceful shutdown",
            self.deployment_id,
            reason,
        )
        with contextlib.suppress(Exception):
            self.on_lock_lost()

    async def aclose(self) -> None:
        task = self._watchdog
        self._watchdog = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        conn = self._conn
        self._conn = None
        self.acquired = False
        if conn is not None:
            with contextlib.suppress(Exception):
                await conn.fetchval("SELECT pg_advisory_unlock($1)", self.lock_key)
            with contextlib.suppress(Exception):
                await conn.close()


class ApplicationLifecycle:
    """Own maintenance tasks and coordinate the host's runtime services."""

    def __init__(
        self,
        *,
        get_native_service: Callable[[], Any],
        set_native_service: Callable[[Any], None],
        native_key_cleanup: Callable[..., Awaitable[bool]],
        admission: Callable[[], Any] = lambda: None,
    ) -> None:
        self.get_native_service = get_native_service
        self.set_native_service = set_native_service
        self.native_key_cleanup = native_key_cleanup
        self.admission = admission
        self.shutting_down = asyncio.Event()
        self.sse_shutdown = asyncio.Event()
        self.retention_task: asyncio.Task | None = None
        self.key_reconciler_task: asyncio.Task | None = None
        self.intelligence_task: asyncio.Task | None = None
        self.leader_lock: ControlPlaneLeaderLock | None = None

    def _on_leader_lock_lost(self) -> None:
        """Stop accepting work and close SSE streams immediately if advisory lock drops."""
        self.shutting_down.set()
        self.sse_shutdown.set()

    @contextlib.asynccontextmanager
    async def lifespan(self, app: FastAPI):
        from market_scout.platform import runtime as platform_runtime
        if not platform_runtime.enabled():
            async with self.runtime_lifespan(app):
                yield
            return
        # A configured database and valid signing keys are bootstrap prerequisites.
        # Models, SMTP and Workers are initialized only after a release is active.
        await startup_checks()
        await assert_schema_current(CURRENT_BUSINESS_SCHEMA_REVISION)
        from market_scout.platform.store import get_store, PlatformError
        await get_store().state()

        async def manage_runtime():
            context = None
            try:
                while True:
                    try:
                        snapshot = await platform_runtime.refresh()
                        if context is None:
                            secrets = await platform_runtime.credential_values(snapshot, None)
                            with platform_runtime.scope(snapshot, None, secrets):
                                candidate = self.runtime_lifespan(app)
                                await candidate.__aenter__()
                            context = candidate
                            app.state.platform_runtime_error = None
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        app.state.platform_runtime_error = getattr(exc, "detail", None) or type(exc).__name__
                    await asyncio.sleep(3)
            finally:
                if context is not None:
                    await context.__aexit__(None, None, None)

        manager = asyncio.create_task(manage_runtime(), name="platform-runtime")
        try:
            yield
        finally:
            manager.cancel()
            await asyncio.gather(manager, return_exceptions=True)
            await shutdown_rbac()
            platform_runtime.reset()

    @contextlib.asynccontextmanager
    async def runtime_lifespan(self, app: FastAPI):
        """Run startup recovery and gracefully interrupt live work on shutdown."""
        self.shutting_down.clear()
        self.sse_shutdown.clear()
        try:
            await startup_checks()
            from market_scout.agentscope_runtime.native_host import (
                native_engine_enabled,
            )

            if native_engine_enabled():
                from market_scout.agentscope_runtime.native_host import (
                    build_native_research_service,
                    mount_native_research,
                )

                native_service = await build_native_research_service(
                    runs_dir=Configuration.from_runnable_config(None).runs_dir,
                    database_url=config_getenv("AS_RECOVERY_DATABASE_URL") or None,
                    admission=self.admission(),
                )
                native_service.sse_shutdown = self.sse_shutdown
                self.set_native_service(native_service)
                from market_scout.platform.runtime import enabled as platform_enabled
                if platform_enabled():
                    from market_scout.platform.history import import_native_usage
                    app.state.platform_history_import = await import_native_usage(native_service.store)
                mount_native_research(app, native_service)
                logger.info(
                    "RESEARCH_ENGINE=native: research run routes served by the native "
                    "runtime; legacy runs are read-only history"
                )
            document_schema_error: str | None = None
            if get_document_settings().enabled:
                try:
                    from market_scout.platform.runtime import enabled as platform_enabled
                    await assert_schema_current(CURRENT_BUSINESS_SCHEMA_REVISION)
                except StartupError as exc:
                    if not str(exc).startswith("schema_revision_mismatch:"):
                        raise
                    document_schema_error = await initialize_document_schema(str(exc))
                else:
                    document_schema_error = await initialize_document_schema()
            else:
                try:
                    from market_scout.platform.runtime import enabled as platform_enabled
                    await assert_schema_current(CURRENT_BUSINESS_SCHEMA_REVISION)
                except StartupError as exc:
                    expected_old_revision = (
                        "schema_revision_mismatch:got=0012_facts:"
                        "expected=0018_knowledge_execution"
                    )
                    if str(exc) != expected_old_revision:
                        raise
            if document_schema_error:
                logger.error(
                    "Document research disabled by startup schema probe: %s",
                    document_schema_error,
                )
            configurable = Configuration.from_runnable_config(None)
            native_service = self.get_native_service()
            leader_dsn = (
                config_getenv("AS_RECOVERY_DATABASE_URL")
                or config_getenv("AS_DATABASE_URL")
                or ""
            )
            deployment_id = "default"
            sandbox_bundle = None
            if configurable.sandbox_enabled:
                from market_scout.sandbox.schema import load_policy_bundle

                sandbox_bundle = load_policy_bundle(configurable.sandbox_policy_path)
                deployment_id = sandbox_bundle.deployment_id
            if leader_dsn:
                lock = ControlPlaneLeaderLock(
                    leader_dsn,
                    deployment_id=deployment_id,
                    on_lock_lost=self._on_leader_lock_lost,
                )
                await lock.acquire()
                self.leader_lock = lock
            if configurable.sandbox_enabled:
                from market_scout.sandbox.controller import (
                    ControllerActiveTask,
                    ControllerActiveTeamLease,
                )
                from market_scout.sandbox.controller_client import (
                    SandboxControllerClient,
                )
                from market_scout.sandbox.doctor import diagnose

                startup_grace = min(
                    120.0,
                    max(0.0, float(config_getenv("SANDBOX_STARTUP_GRACE_SECONDS", "30"))),
                )
                startup_deadline = time.monotonic() + startup_grace
                while True:
                    sandbox_report = await asyncio.to_thread(diagnose)
                    if sandbox_report.get("ready"):
                        break
                    if time.monotonic() >= startup_deadline:
                        raise RuntimeError(
                            "sandbox_unavailable:"
                            + ",".join(
                                str(item)
                                for item in sandbox_report.get("failures", [])
                            )
                        )
                    await asyncio.sleep(1)
                # Compute authoritative live SQL leases BEFORE reconciling containers;
                # with the PostgreSQL advisory lock held, only genuinely orphaned or
                # timed-out worker/native-team containers for this deployment are stopped.
                active_tasks: list[ControllerActiveTask] = []
                active_team_leases: list[ControllerActiveTeamLease] = []
                if native_service is not None and hasattr(native_service.store, "active_run_leases"):
                    live_leases = await native_service.store.active_run_leases()
                    for item in live_leases:
                        active_team_leases.append(
                            ControllerActiveTeamLease(
                                run_id=item["run_id"],
                                fence_token=item["fence_token"],
                            )
                        )
                        for tid in item.get("task_ids", ()):
                            active_tasks.append(
                                ControllerActiveTask(
                                    run_id=item["run_id"],
                                    task_id=tid,
                                    fence_token=item["fence_token"],
                                )
                            )
                await SandboxControllerClient(configurable, sandbox_bundle).reconcile_tasks(
                    active_tasks,
                    active_team_leases=active_team_leases,
                    reconcile_native_team=True,
                )
            if (
                configurable.enable_async_research
                and native_service is not None
                and getattr(native_service, "runtime", None) is not None
                and getattr(getattr(native_service.runtime, "settings", None), "rocketmq_endpoint", "")
            ):
                try:
                    await native_service.runtime.team_host()
                except Exception as exc:  # noqa: BLE001 - fail closed only when teams mode is default
                    if configurable.async_research_mode == "teams":
                        raise
                    logger.warning("Eager team delivery startup skipped: %s", exc)
            if configurable.run_recovery_sweep_on_startup:
                try:
                    native_service = self.get_native_service()
                    await native_service.recover_interrupted()
                except Exception as exc:  # noqa: BLE001 - recovery is fail-open
                    logger.warning("run recovery sweep failed: %s", exc)
            if configurable.retention_sweep_interval_seconds > 0:
                native_service = self.get_native_service()
                self.retention_task = asyncio.create_task(
                    native_service.retention.loop(configurable)
                )
            from market_scout.intelligence.coordinator import Coordinator
            self.intelligence_task = asyncio.create_task(Coordinator(self.get_native_service()).loop())
            if configurable.model_backend == "litellm":
                key_settings = RunKeySettings.from_env()
                self.key_reconciler_task = asyncio.create_task(
                    run_key_reconciler_loop(
                        key_settings,
                        native_cleanup=self.native_key_cleanup,
                        runs_dir=configurable.runs_dir,
                        interval_seconds=float(
                            config_getenv("LITELLM_RUN_KEY_RECONCILE_INTERVAL_SECONDS", "300")
                        ),
                    )
                )
            yield
        finally:
            self.shutting_down.set()
            try:
                self.sse_shutdown.set()
                if self.intelligence_task is not None:
                    self.intelligence_task.cancel()
                    await asyncio.gather(self.intelligence_task, return_exceptions=True)
                    self.intelligence_task = None
                if self.retention_task is not None:
                    self.retention_task.cancel()
                    await asyncio.gather(self.retention_task, return_exceptions=True)
                    self.retention_task = None
                if self.key_reconciler_task is not None:
                    self.key_reconciler_task.cancel()
                    await asyncio.gather(
                        self.key_reconciler_task,
                        return_exceptions=True,
                    )
                    self.key_reconciler_task = None
                native_service = self.get_native_service()
                if native_service is not None:
                    await native_service.native_aclose()
                    self.set_native_service(None)
                from market_scout.agentscope_runtime.telemetry import (
                    shutdown as shutdown_telemetry,
                )

                with contextlib.suppress(Exception):
                    await asyncio.to_thread(shutdown_telemetry)
                if self.leader_lock is not None:
                    await self.leader_lock.aclose()
                    self.leader_lock = None
            finally:
                await close_document_pool()
                await close_embedding_clients()
                await shutdown_rbac()
