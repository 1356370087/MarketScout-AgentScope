"""Trusted production resources for native Web runs and team executors.

Provider secrets belong to the API/Gateway vault. Team executors are trusted
control-plane workers; they must never execute sandbox-local shell/file tools.
"""

import asyncio
import os
import time
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path

import yaml
from pydantic import SecretStr

from market_scout.agentscope_runtime.gateway import SandboxBinding
from market_scout.agentscope_runtime.models import (
    ROLES,
    CredentialBinding,
    ModelFactory,
)
from market_scout.agentscope_runtime.production import RunResources
from market_scout.agentscope_runtime.sandbox_policy import (
    CapabilityTokenIssuer,
    RemoteTaskTokenClient,
)
from market_scout.configuration import Configuration
from market_scout.models.catalog import (
    LiteLLMModelCatalogClient,
    ModelCatalogEntry,
    freeze_catalog_snapshot,
    validate_model_catalog,
)
from market_scout.models.credentials import (
    LiteLLMKeyAdminClient,
    LiteLLMTeamAdminClient,
    RunKeyManager,
    RunKeySecretStore,
    RunKeySettings,
    resolve_role_team_role,
    team_alias_for_role,
    team_budget_policies_from_env,
)
from market_scout.sandbox.gateway_catalog import load_gateway_catalog_tools
from market_scout.sandbox.gateway_client import (
    SandboxGatewayControlClient,
    split_gateway_registration,
)
from market_scout.sandbox.gateway_tool import GatewayToolProxy
from market_scout.sandbox.schema import policy_digest, resolve_profile
from market_scout.tools.base import ToolExecutionZone


def _router_fallback_models():
    from market_scout.platform import runtime as platform_runtime

    if platform_runtime.enabled():
        from market_scout.platform.components import model_aliases
        document = (platform_runtime.snapshot() or {}).get("document", {})
        aliases = model_aliases(document)
        router = document.get("litellm", {})
    else:
        default_path = Path(__file__).resolve().parents[3] / "config" / "litellm.yaml"
        path = Path(os.getenv("LITELLM_CONFIG_PATH") or default_path)
        router = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
        aliases = {}
    settings = router.get("litellm_settings", {})
    return {
        aliases.get(target, target)
        for field in ("fallbacks", "context_window_fallbacks")
        for mapping in settings.get(field, [])
        for targets in mapping.values()
        for target in targets
    }


def allowed_models(config, *, frozen_chat_models=None):
    values = {
        getattr(config, field) or getattr(config, fallback)
        for field, fallback, _ in ROLES.values()
    }
    values.update(model for chain in config.model_fallbacks.values() for model in chain)
    values.add(config.report_review_model or config.quality_evaluation_model)
    values.update(_router_fallback_models() if frozen_chat_models is None else frozen_chat_models)
    for provider in config.resolved_search_providers:
        if provider.value in {"openai", "anthropic"}:
            try:
                values.add(config.search_model(provider.value))
            except ValueError:
                # An invalid provider is reported alongside other provider results.
                pass
    return sorted(value for value in values if value)


async def prepare_production_config(request, principal):
    """Freeze authoritative model limits/prices before NativeRuns creates its SQL row."""
    from security.rbac.dependencies import apply_principal_to_config

    config = apply_principal_to_config(
        {"configurable": dict(request.configurable)}, principal
    )
    config.setdefault("metadata", {})["deployment_surface"] = "http"
    cfg = Configuration.from_runnable_config(config)
    if cfg.model_backend != "litellm":
        raise ValueError("production Web resources require LiteLLM")
    if request.source_selection.documents_enabled:
        from fastapi import HTTPException

        from market_scout.documents.database import document_schema_available
        from market_scout.documents.repository import DocumentConflictError
        from market_scout.knowledge.run_scope import prepare_knowledge_sources
        from market_scout.knowledge.search_service import SearchScopeError

        if not document_schema_available():
            raise HTTPException(503, "document_research_unavailable")
        try:
            config.setdefault("metadata", {}).update(
                await prepare_knowledge_sources(principal.user_id, request.source_selection))
        except KeyError as exc:
            raise HTTPException(404, "document_not_found") from exc
        except (DocumentConflictError, SearchScopeError) as exc:
            raise HTTPException(409, str(exc)) from exc
    settings = RunKeySettings.from_env()
    # Freeze the proxy's default cap too, so pause/resume cannot reset its budget.
    config["configurable"]["max_run_cost_micro_usd"] = settings.resolve_budget(
        cfg.max_run_cost_micro_usd
    )
    client = LiteLLMModelCatalogClient(
        base_url=settings.base_url, api_key=settings.master_key
    )
    try:
        catalog = await client.load()
    finally:
        await client.aclose()
    names = allowed_models(cfg)
    validate_model_catalog(catalog, names, budget_enabled=True)
    if request.source_selection.documents_enabled:
        from market_scout.documents.settings import get_document_settings

        embedding_model = get_document_settings().embedding_model
        # Embeddings have zero output price, but their input price must be frozen
        # before the Gateway can reserve and settle against the research budget.
        validate_model_catalog(catalog, [embedding_model], budget_enabled=False)
        names = sorted({*names, embedding_model})
    config["configurable"]["model_catalog_snapshot"] = freeze_catalog_snapshot(
        catalog, names
    )
    import os
    release = os.environ.get("CONTEXT_VERIFIED_ROUTES_PATH")
    if release and not cfg.model_fallbacks and "context_compression_strategy" not in request.configurable:
        from .context_policy import matches_promotion, role_aliases
        if matches_promotion(release,role_aliases(cfg.model_dump()),client.public_routes):
            config["configurable"]["context_compression_strategy"] = "segmented_v2"
    return config


def production_resources(runs_dir, *, launcher_factory=None, worker_task_id=None, worker_member_id=None):
    """Own registration on the API only; child workers attach to its live vault."""

    @asynccontextmanager
    async def open_resources(run_config, config, recovery):
        cfg = Configuration.from_runnable_config(config)
        if cfg.model_backend != "litellm":
            raise ValueError("production Web resources require LiteLLM")
        catalog = {
            name: ModelCatalogEntry.model_validate(value)
            for name, value in run_config.get("model_catalog_snapshot").items()
        }
        # Retrieval runs use their own Run Key for embeddings inside Gateway.
        # Embeddings are not chat candidates and have no chat output-token cap.
        from market_scout.documents.contracts import selection_from_config
        embedding_model = None
        if selection_from_config(config).documents_enabled:
            from market_scout.documents.settings import get_document_settings
            embedding_model = get_document_settings().embedding_model
        # A worker or resumed run uses its admitted routes even after the proxy policy changes.
        names = allowed_models(cfg, frozen_chat_models=catalog.keys() - {embedding_model})
        validate_model_catalog(catalog, names, budget_enabled=True)
        if embedding_model:
            names = sorted({*names, embedding_model})
        run_id, fence = recovery.lease.run_id, recovery.lease.fence
        bundle, profile_id, profile = resolve_profile(cfg)
        tokens: dict[str, tuple[SecretStr, float]] = {}
        is_worker = worker_task_id is not None or worker_member_id is not None
        has_local_private = bool((os.getenv("SANDBOX_TASK_TOKEN_PRIVATE_KEY") or "").strip())
        use_remote_tokens = is_worker and not has_local_private and (
            bool((os.getenv("SANDBOX_WORKER_TOKEN_AUTH_KEY") or "").strip())
            or os.getenv("SANDBOX_REMOTE_TASK_TOKENS", "").strip().lower() in {"1", "true", "yes"}
            or not (cfg.sandbox_root_signing_key or "").strip()
        )
        remote_token_client: RemoteTaskTokenClient | None = None
        issuer: CapabilityTokenIssuer | None = None
        if use_remote_tokens:
            from market_scout.sandbox.crypto import SandboxDerivedKeys

            worker_keys = SandboxDerivedKeys.from_env(
                cfg.sandbox_root_signing_key or "", role="worker"
            )
            remote_token_client = RemoteTaskTokenClient(
                os.getenv("SANDBOX_API_INTERNAL_URL", "http://api:2024"),
                worker_auth_key=worker_keys.worker_token_auth,
            )
        else:
            issuer = CapabilityTokenIssuer.from_env(cfg.sandbox_root_signing_key or "")

        token_ttl_seconds = min(
            300.0 if use_remote_tokens else float(profile.resources.timeout_seconds + 60),
            float(profile.resources.timeout_seconds + 60),
        )

        async def ensure_token(task_id: str) -> SecretStr:
            if task_id not in tokens or tokens[task_id][1] <= time.time() + 30:
                if remote_token_client is not None:
                    token, expires_at = await remote_token_client.issue(
                        run_id=run_id,
                        task_id=task_id,
                        fence_token=fence,
                        member_id=worker_member_id,
                        ttl_seconds=token_ttl_seconds,
                    )
                    tokens[task_id] = (SecretStr(token), expires_at)
                else:
                    assert issuer is not None
                    token, claims = issuer.issue(
                        run_id=run_id,
                        task_id=task_id,
                        fence_token=fence,
                        profile_id=profile_id,
                        policy_digest=policy_digest(bundle),
                        ttl_seconds=token_ttl_seconds,
                    )
                    tokens[task_id] = (SecretStr(token), claims.expires_at)
            return tokens[task_id][0]

        def token_for(task_id: str) -> SecretStr:
            if task_id in tokens and tokens[task_id][1] > time.time() + 30:
                return tokens[task_id][0]
            if issuer is not None:
                token, claims = issuer.issue(
                    run_id=run_id,
                    task_id=task_id,
                    fence_token=fence,
                    profile_id=profile_id,
                    policy_digest=policy_digest(bundle),
                    ttl_seconds=token_ttl_seconds,
                )
                tokens[task_id] = (SecretStr(token), claims.expires_at)
                return tokens[task_id][0]
            if task_id in tokens:
                return tokens[task_id][0]
            raise RuntimeError("remote_task_token_not_initialized")

        async with AsyncExitStack() as stack:
            if remote_token_client is not None:
                stack.push_async_callback(remote_token_client.aclose)
                initial_task_id = worker_task_id or (
                    f"member:{worker_member_id}" if worker_member_id else None
                )
                if initial_task_id:
                    await ensure_token(initial_task_id)

                async def renew_worker_tokens():
                    while True:
                        await asyncio.sleep(max(10.0, token_ttl_seconds / 2.0))
                        for active_task_id in list(tokens):
                            await ensure_token(active_task_id)

                token_refresher = asyncio.create_task(renew_worker_tokens())

                async def stop_token_refresher():
                    token_refresher.cancel()
                    with suppress(asyncio.CancelledError):
                        await token_refresher

                stack.push_async_callback(stop_token_refresher)
            if worker_task_id is None and worker_member_id is None:
                settings = RunKeySettings.from_env()
                manager = RunKeyManager(
                    settings,
                    RunKeySecretStore(str(runs_dir), settings.encryption_key),
                    LiteLLMKeyAdminClient(settings),
                )
                stack.push_async_callback(manager.aclose)
                policies = team_budget_policies_from_env()
                user = config.get("configurable", {}).get("langgraph_auth_user") or {}
                role = resolve_role_team_role(
                    list(user.get("roles") or []),
                    user_id=recovery.lease.user_id,
                    policies=policies,
                )
                team_id = None
                if role:
                    team_admin = LiteLLMTeamAdminClient(settings)
                    try:
                        team_id = await team_admin.ensure_team(
                            team_alias_for_role(role), policies[role]
                        )
                    finally:
                        await team_admin.aclose()
                # Serialize key rotation with the leader fence: an old owner must
                # never replace/block the key acquired by its successor.
                async with recovery.store.transaction(recovery.lease) as (_, budget):
                    # Read under the same fence/row lock as key creation: a late
                    # receipt must not change the balance between read and mint.
                    limit = budget["limits"].get("cost_micro_usd")
                    remaining = (
                        None
                        if limit is None
                        else limit
                        - budget["used"].get("cost_micro_usd", 0)
                        - budget["reserved"].get("cost_micro_usd", 0)
                    )
                    if remaining is not None and remaining <= 0:
                        raise ValueError("run_cost_budget_exhausted")
                    lease = await manager.ensure(
                        run_id=run_id,
                        requested_budget_micro_usd=remaining,
                        allowed_models=names,
                        team_id=team_id,
                    )

                async def block_key():
                    from market_scout.agentscope_runtime.recovery_store import (
                        FenceLost,
                    )

                    try:
                        async with recovery.store.transaction(recovery.lease):
                            if not await manager.finalize(run_id):
                                raise RuntimeError("native_run_key_cleanup_pending")
                    except FenceLost:
                        # Only block our own secret after losing the fence; do not
                        # read/delete the successor's encrypted run-key file.
                        await manager.admin.block(lease.key)

                stack.push_async_callback(block_key)
                frozen, credentials = split_gateway_registration(config)
                credentials["LITELLM_RUN_KEY"] = lease.key
                control = SandboxGatewayControlClient(cfg)
                if hasattr(control, "aclose"):
                    stack.push_async_callback(control.aclose)
                # Register cleanup before sending: a timeout may follow successful registration.
                stack.push_async_callback(
                    control.unregister_run, run_id=run_id, fence_token=fence
                )
                await control.register_run(
                    run_id=run_id,
                    fence_token=fence,
                    frozen_config=frozen,
                    api_keys=credentials,
                )

                async def maintain_resources():
                    nonlocal lease
                    while True:
                        await asyncio.sleep(min(30, max(1, settings.ttl_seconds // 4)))
                        async with recovery.store.transaction(recovery.lease):
                            pass
                        # Renewal preserves the same key; do not block the SQL
                        # heartbeat while an external control plane is slow.
                        if lease.metadata.expires_at <= time.time() + max(
                            60, settings.ttl_seconds // 4
                        ):
                            lease = await manager.admin.renew(lease)
                        await control.register_run(
                            run_id=run_id,
                            fence_token=fence,
                            frozen_config=frozen,
                            api_keys=credentials,
                        )
                        async with recovery.store.transaction(recovery.lease):
                            pass
                        from market_scout.agentscope_runtime.spend_reconciliation import (
                            collect_spend,
                        )

                        try:
                            async with asyncio.timeout(10):
                                await collect_spend(recovery.store, recovery.lease)
                        except Exception as exc:  # noqa: BLE001 -- retry failed external reconciliation on the next cycle
                            import logging

                            logging.getLogger(__name__).warning(
                                "Native spend reconciliation pending: %s",
                                type(exc).__name__,
                            )

                maintenance = asyncio.create_task(maintain_resources())
                owner_task = asyncio.current_task()

                def maintenance_done(task):
                    if not task.cancelled() and task.exception() is not None:
                        owner_task.cancel()

                maintenance.add_done_callback(maintenance_done)

                async def stop_maintenance():
                    maintenance.remove_done_callback(maintenance_done)
                    maintenance.cancel()
                    with suppress(asyncio.CancelledError):
                        await maintenance

                stack.push_async_callback(stop_maintenance)
            bindings = {
                role: CredentialBinding(
                    "gateway-capability", "run", run_id, tuple(names), SecretStr("")
                )
                for role in ROLES
            }
            models = ModelFactory(
                run_config, scope="run", owner=run_id, bindings=bindings
            )
            stack.push_async_callback(models.aclose)

            def task_identity(task_id):
                if worker_member_id:
                    from market_scout.agentscope_runtime.teams_worker import (
                        member_task,
                    )
                    return member_task.get()
                return worker_task_id or (
                    "supervisor" if task_id == "pipeline" else task_id
                )

            def model_for(role, task_id):
                task_id = task_identity(task_id)
                from market_scout.agentscope_runtime.recovery_events import (
                    _STAGES,
                )
                return models.build_sandbox(
                    role,
                    SandboxBinding(
                        cfg.sandbox_gateway_url,
                        run_id,
                        task_id,
                        role,
                        lambda: _STAGES.get(recovery.stage.get().rsplit(":", 1)[0], "researching"),
                        lambda: token_for(task_id),
                    ),
                )

            async def tools_for(assignment, task_config=None):
                task_id = task_identity(getattr(assignment, "task_id", "supervisor"))
                await recovery.store.register_task(recovery.lease, task_id)
                scoped = {
                    **config,
                    "metadata": {
                        **config.get("metadata", {}),
                        "run_id": run_id,
                        "task_id": task_id,
                    },
                }
                tools = await load_gateway_catalog_tools(
                    "researcher",
                    scoped,
                    set(),
                    gateway_url=cfg.sandbox_gateway_url,
                    task_token=await ensure_token(task_id),
                )
                return tools

            async def dispatch(tool, input, context):
                if tool.execution_zone is not ToolExecutionZone.GATEWAY:
                    raise ValueError(
                        "trusted_team_worker_cannot_execute_sandbox_local_tools"
                    )
                task_id = task_identity(
                    context.config.get("metadata", {}).get("task_id", "supervisor")
                )
                from market_scout.tools.governance import ApprovalPendingError

                # Gateway's first response creates the human request; the same
                # operation then long-polls its decision. Keep the native tool
                # call pending instead of failing the Worker or asking the LLM
                # to spend another turn on an identical call.
                while True:
                    try:
                        return await GatewayToolProxy(
                            tool, cfg.sandbox_gateway_url, await ensure_token(task_id)
                        ).call(input, context)
                    except ApprovalPendingError:
                        await asyncio.sleep(0.25)

            dispatch.receipted_fetch = True
            launcher = (
                launcher_factory()
                if launcher_factory
                and cfg.use_durable_research_team
                and worker_task_id is None
                and worker_member_id is None
                else None
            )
            if launcher:
                stack.push_async_callback(launcher.aclose)
            yield RunResources(
                models=models,
                tools_for=tools_for,
                model_for=model_for,
                dispatcher=dispatch,
                gateway_accounting=True,
                team_launcher=launcher,
                local_zones=frozenset({ToolExecutionZone.HOST_CONTROL}),
            )

    return open_resources
