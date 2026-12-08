"""Trusted team containers use the existing authenticated Controller boundary."""

from market_scout.platform.runtime import environment as config_environment

import asyncio
import hashlib
import json
import os
import secrets
import time
from dataclasses import asdict
from pathlib import Path

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from market_scout.sandbox.crypto import sign_payload
from market_scout.sandbox.schema import RuntimePolicy, SandboxProfile


def _resolve_team_profile(runtime) -> SandboxProfile:
    """Resolve the active sandbox profile or safe hardened defaults."""
    bundle = getattr(runtime, "bundle", None)
    profiles = getattr(bundle, "profiles", None)
    default_name = getattr(bundle, "default_profile", None)
    if isinstance(profiles, dict) and default_name in profiles:
        return profiles[default_name]
    return SandboxProfile(runtime=RuntimePolicy())


def _parse_non_root_user(raw: str) -> tuple[int, int]:
    """Require an explicit numeric non-root uid:gid specification."""
    value = raw.strip()
    if ":" not in value:
        raise ValueError("team_worker_user_must_be_uid_gid")
    uid_str, gid_str = value.split(":", 1)
    try:
        uid = int(uid_str)
        gid = int(gid_str)
    except ValueError as exc:
        raise ValueError("team_worker_user_must_be_numeric") from exc
    if uid <= 0 or gid <= 0:
        raise ValueError("team_worker_user_must_be_non_root")
    return uid, gid


def _team_container_hardening(runtime) -> dict:
    """Build mandatory container hardening options for any swappable team image."""
    profile = _resolve_team_profile(runtime)
    raw_user = (config_environment.get("AS_TEAM_WORKER_USER") or "").strip()
    if raw_user:
        uid, gid = _parse_non_root_user(raw_user)
    else:
        uid, gid = profile.runtime.uid, profile.runtime.gid
        if uid <= 0 or gid <= 0:
            raise ValueError("team_worker_user_must_be_non_root")
    security_opt = ["no-new-privileges:true"]
    seccomp_profile = (
        (config_environment.get("AS_TEAM_WORKER_SECCOMP_PROFILE") or "").strip()
        or profile.runtime.seccomp_profile
    )
    if seccomp_profile:
        security_opt.append(f"seccomp={seccomp_profile}")
    tmpfs_opts = (
        f"rw,noexec,nosuid,nodev,size={profile.resources.tmp_bytes},uid={uid},gid={gid}"
    )
    return {
        "user": f"{uid}:{gid}",
        "read_only": bool(profile.runtime.read_only_rootfs),
        "tmpfs": {"/tmp": tmpfs_opts},
        "mem_limit": profile.resources.memory_bytes,
        "memswap_limit": profile.resources.memory_bytes,
        "nano_cpus": int(profile.resources.cpu_cores * 1_000_000_000),
        "pids_limit": profile.resources.pids,
        "cap_drop": ["ALL"],
        "security_opt": security_opt,
    }


class TeamRequest(BaseModel):
    """Only task identity crosses the API boundary; deployment owns execution."""

    model_config = ConfigDict(extra="forbid")
    deployment_id: str
    lease: dict
    task_id: str
    stop: bool = False
    allow_start: bool = True
    traceparent: str | None = Field(default=None, max_length=128)
    service_timestamp: float
    service_nonce: str = Field(min_length=16, max_length=256)
    service_signature: str

    def signed_payload(self):
        return self.model_dump(mode="json", exclude={"service_signature"})


def install_team_routes(app, runtime):
    """Keep Docker access and administrator-selected credentials in Controller."""
    from docker.errors import NotFound

    lock = asyncio.Lock()

    def execute(request):
        runtime._authorize_service(request, operation="native-team")
        lease = request.lease
        name = (
            "marketscout-team-"
            + hashlib.sha256(
                f"{request.deployment_id}:{lease['run_id']}:{lease['fence']}:{request.task_id}".encode()
            ).hexdigest()[:24]
        )
        ownership_labels = {
            "marketscout.role": "native-team",
            "marketscout.deployment": request.deployment_id,
            "marketscout.run_id": lease["run_id"],
            "marketscout.task_id": request.task_id,
            "marketscout.fence_token": str(lease["fence"]),
        }
        if config_environment.get("AS_TEAM_PROJECT"):
            ownership_labels["marketscout.project"] = os.environ["AS_TEAM_PROJECT"]
        try:
            container = runtime.client.containers.get(name)
        except NotFound:
            container = None
        if container is not None:
            if any(container.labels.get(k) != v for k, v in ownership_labels.items()):
                raise ValueError("team_container_ownership_mismatch")
            if request.stop:
                container.remove(force=True)
                return {"status": "stopped"}
            if container.status == "running":
                return {"status": "running"}
            if not request.allow_start:
                # Keep the exhausted attempt available for operational diagnosis.
                raise ValueError("team_container_restart_limit")
            container.remove()
        if request.stop:
            return {"status": "stopped"}
        if not request.allow_start:
            raise ValueError("team_container_restart_limit")
        from docker.types import Mount
        from dotenv import dotenv_values

        image = os.environ["AS_TEAM_WORKER_IMAGE"]
        env_file = Path(os.environ["AS_TEAM_WORKER_ENV_FILE"])
        if not env_file.is_file():
            raise ValueError("team_worker_environment_missing")
        environment = dict(dotenv_values(env_file))
        from market_scout.agentscope_runtime.telemetry import is_valid_traceparent

        execution_payload = {
            "lease": lease,
            **(
                {"member_id": request.task_id.removeprefix("member:")}
                if request.task_id.startswith("member:")
                else {"task_id": request.task_id}
            ),
        }
        if is_valid_traceparent(request.traceparent):
            execution_payload["traceparent"] = request.traceparent.strip().lower()
        environment["AS_TEAM_EXECUTION"] = json.dumps(execution_payload)
        mounts = [
            Mount(**item)
            for item in json.loads(config_environment.get("AS_TEAM_CONTROLLER_MOUNTS", "[]"))
        ]
        hardening = _team_container_hardening(runtime)
        profile = _resolve_team_profile(runtime)
        run_labels = {
            **ownership_labels,
            "marketscout.deadline_at": str(
                time.time() + float(profile.resources.timeout_seconds)
            ),
        }
        runtime.client.containers.run(
            image,
            ["python", "-m", "market_scout.agentscope_runtime.team_executor"],
            name=name,
            detach=True,
            # 由本控制器在重启/关闭时删除，避免与 Docker 自动删除竞态；
            # 退出后的日志也得以保留到下一次健康检查。
            auto_remove=False,
            healthcheck={"test": ["NONE"]},
            labels=run_labels,
            environment=environment,
            network=config_environment.get("AS_TEAM_WORKER_NETWORK"),
            mounts=mounts,
            **hardening,
        )
        return {"status": "started"}

    @app.post("/v1/team/ensure")
    async def ensure_team(request: TeamRequest):
        try:
            async with lock:
                operation = asyncio.create_task(asyncio.to_thread(execute, request))
                try:
                    return await asyncio.shield(operation)
                except asyncio.CancelledError:
                    # Docker's synchronous create keeps running after cancellation.
                    # Retain the lock until it ends so a subsequent stop can see it.
                    await asyncio.gather(operation, return_exceptions=True)
                    raise
        except (ValueError, KeyError) as exc:
            raise HTTPException(422, str(exc)) from exc


class ControllerTeamLauncher:
    """API-side launcher, with no Docker socket or executable dependency."""

    def __init__(self, client, *, max_restarts=3):
        self.client = client
        self.tasks = {}
        self.max_restarts = max_restarts

    async def _request(self, lease, task_id, *, stop=False, allow_start=True):
        from market_scout.agentscope_runtime.telemetry import current_traceparent

        request = TeamRequest(
            deployment_id=self.client.bundle.deployment_id,
            lease=asdict(lease),
            task_id=task_id,
            stop=stop,
            allow_start=allow_start,
            traceparent=None if stop else current_traceparent(lease.run_id),
            service_timestamp=time.time(),
            service_nonce=secrets.token_urlsafe(24),
            service_signature="pending",
        )
        controller_key = (
            getattr(self.client.keys, "controller_service_auth", b"")
            or self.client.keys.service_auth
        )
        request.service_signature = sign_payload(
            request.signed_payload(), controller_key
        )
        return await self.client._post("/v1/team/ensure", request)

    async def ensure_started(self, lease, task_id, *, not_before=0):
        if time.time() < not_before:
            return
        key = (lease, task_id)
        attempts = self.tasks.setdefault(key, 0)
        result = await self._request(
            lease, task_id, allow_start=attempts < self.max_restarts + 1
        )
        if result["status"] == "started":
            self.tasks[key] += 1

    async def aclose(self):
        results = await asyncio.gather(
            *(
                self._request(lease, task_id, stop=True)
                for lease, task_id in self.tasks
            ),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
