"""Interrupt one disposable fixed-environment worker after its specified tool receipt commits."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

from sqlalchemy import select

from .artifacts import write_json
from .contracts import EvalCase
from .fixtures import FixtureEnvironment


INTERRUPTED = 86
PROTOCOL = "fixed-worker-exit-after-tool-commit.v2"


def worker_interpreter():
    # Match multiprocessing's Windows virtualenv launch: keep the environment,
    # but own the interpreter process itself so cancellation cannot orphan it.
    base = getattr(sys, "_base_executable", None)
    if (
        os.name == "nt"
        and base
        and os.path.normcase(base) != os.path.normcase(sys.executable)
    ):
        return base, {**os.environ, "__PYVENV_LAUNCHER__": sys.executable}
    return sys.executable, None


def check_witness(witness, *, token, source, exit_code):
    """A Windows virtualenv launcher and its Python interpreter have different PIDs."""
    if (
        witness.get("protocol") != PROTOCOL
        or witness.get("launch_token") != token
        or not isinstance(witness.get("worker_pid"), int)
        or witness["worker_pid"] == os.getpid()
        or witness.get("source") != source
        or exit_code not in (0, INTERRUPTED)
        or (exit_code == INTERRUPTED) != ("operation_key" in witness)
    ):
        raise ValueError("invalid_fixed_restart_witness")


def contains_source(receipt, source):
    output = (receipt or {}).get("output")
    return isinstance(output, dict) and any(
        isinstance(record, dict) and record.get("source_url") == source
        for record in (output.get("evidence_registry") or [])
    )


async def _worker(payload):
    from .local_runtime import run_native_question

    case = EvalCase.model_validate(payload["case"])
    source = payload["source"]
    directory = Path(payload["runs_dir"])
    marker = directory / "restart-witness.json"
    fixture = FixtureEnvironment(
        case, payload["fixture_directory"], context_windows=payload["windows"]
    )

    @asynccontextmanager
    async def resources(run_config, config, recovery):
        commit = recovery.store.commit_operation

        async def commit_then_interrupt(lease, key, result, *, actual=None):
            await commit(lease, key, result, actual=actual)
            if ":tool:" in key and contains_source(result, source):
                write_json(
                    marker,
                    {
                        "protocol": PROTOCOL,
                        "launch_token": payload["launch_token"],
                        "run_id": lease.run_id,
                        "fence": lease.fence,
                        "worker_pid": os.getpid(),
                        "operation_key": key,
                        "source": source,
                    },
                )
                # This process exists only for this test. The OS closes its live SQL
                # connections, just as on a real crash; the parent waits out the lease.
                os._exit(INTERRUPTED)

        recovery.store.commit_operation = commit_then_interrupt
        try:
            async with fixture.resources(run_config, config, recovery) as ports:
                yield ports
        finally:
            recovery.store.commit_operation = commit

    run_id, output = await run_native_question(
        payload["messages"],
        payload["config"],
        runs_dir=directory,
        timeout=payload["timeout"],
        resource_provider=resources,
        source_selection=case.source_selection,
        trusted_configuration=payload["trusted_configuration"],
    )
    write_json(
        marker,
        {
            "protocol": PROTOCOL,
            "launch_token": payload["launch_token"],
            "run_id": run_id,
            "worker_pid": os.getpid(),
            "source": source,
            "finished_before_fault": output["runtime_status"],
        },
    )


async def run_until_receipt(
    fixture, runs_dir, source, messages, config, trusted_configuration, timeout
):
    if not isinstance(fixture, FixtureEnvironment):
        raise ValueError("process restart requires the fixed tool environment")
    if not any(
        item.get("match", {}).get("url") == source
        for tool in fixture.case.tools
        for item in tool.responses
    ):
        raise ValueError("restart source is outside the fixed corpus")
    directory = Path(runs_dir).resolve()
    marker = directory / "restart-witness.json"
    if marker.exists():
        raise ValueError("restart trial already has an execution witness")
    payload = {
        "launch_token": uuid4().hex,
        "case": fixture.case.model_dump(mode="json"),
        "fixture_directory": str(fixture.directory.resolve()),
        "windows": fixture.context_windows,
        "runs_dir": str(directory),
        "source": source,
        "messages": messages,
        "config": config,
        "trusted_configuration": trusted_configuration,
        "timeout": timeout,
    }
    interpreter, child_env = worker_interpreter()
    process = await asyncio.create_subprocess_exec(
        interpreter,
        "-m",
        "market_scout.evaluation.restart_fixture",
        "--fixed-worker",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        env=child_env,
    )
    try:
        await asyncio.wait_for(
            process.communicate(json.dumps(payload, ensure_ascii=False).encode("utf8")),
            timeout,
        )
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode not in (0, INTERRUPTED) or not marker.is_file():
        raise RuntimeError("fixed_restart_worker_without_durable_witness")
    witness = json.loads(marker.read_text(encoding="utf8"))
    check_witness(
        witness,
        token=payload["launch_token"],
        source=source,
        exit_code=process.returncode,
    )
    witness["launcher_pid"] = process.pid
    return witness


async def verify_takeover(store, owner, witness):
    """Read the committed source and clock from the same run; only claim after lease expiry."""
    run_id = witness["run_id"]
    async with store.engine.connect() as conn:
        row = (
            await conn.execute(
                select(
                    store.runs.c.user_id, store.runs.c.fence, store.runs.c.expires
                ).where(store.runs.c.run_id == run_id)
            )
        ).one()
        receipt = (
            await conn.execute(
                select(store.ops.c.state, store.ops.c.result).where(
                    store.ops.c.run_id == run_id,
                    store.ops.c.key == witness["operation_key"],
                    store.ops.c.kind == "tool",
                )
            )
        ).one()
        if (
            row.user_id != owner
            or row.fence != witness["fence"]
            or receipt.state != "committed"
            or not contains_source(receipt.result, witness["source"])
        ):
            raise ValueError("restart_receipt_or_owner_mismatch")
        wait = max(0.0, (row.expires or 0) - await store._now(conn))
    if wait:
        await asyncio.sleep(wait + 0.1)
    return wait


if __name__ == "__main__":
    if sys.argv[1:] != ["--fixed-worker"]:
        raise SystemExit("Use the context A/B evaluation entry point.")
    asyncio.run(_worker(json.loads(sys.stdin.buffer.read())))
