"""Execute independent pairs in isolated processes. Only the parent may reserve the shared budget."""

import asyncio
from concurrent.futures import ProcessPoolExecutor
import json
import multiprocessing
from pathlib import Path

from .artifacts import load_trials, write_json
from .budget import ExperimentBudget
from .context_replay import replay, exposure_complete
from .paired import fingerprint
from .runner import run_dataset


def recover_slot(destination, phase, case=None, arm=None):
    """Recover the gap after final evidence and billing, before the parent received the result."""
    path = destination / "spend.json"
    if not path.exists():
        return None
    allocations = list(
        json.loads(path.read_text(encoding="utf8"))["allocations"].values()
    )
    if not allocations or any(a["status"] != "settled" for a in allocations):
        return None
    if phase == "semantic":
        final = destination / "result.json"
        if not final.exists():
            return None
        row = json.loads(final.read_text(encoding="utf8"))
        if case is None:
            from types import SimpleNamespace

            case = SimpleNamespace(
                version=row.get("tape_version", "1.0"),
                pressure=row.get("pressure", False),
            )
        decided = row["status"] == "scored" and exposure_complete(
            case, arm or row.get("arm"), row
        )
    else:
        trials = load_trials(destination)
        if len(trials) != 1:
            return None
        decided = trials[0].verdict in {"pass", "fail"}
    receipt = {
        "decided": decided,
        "settled": True,
        "charged_micro_usd": sum(a["charged_micro_usd"] for a in allocations),
    }
    write_json(destination / "slot.json", receipt)
    return receipt


def run_slot(job):
    # Each child has its own SDK clients, SQL receipts, environment and Run Keys.
    async def execute():
        from .context_ab import route_identity

        dest, runtime = Path(job["dest"]), Path(job["runtime"])
        dest.mkdir(parents=True, exist_ok=True)
        ledger = ExperimentBudget(dest, job["cap"])
        case = job["case"]
        if await route_identity(job["catalog"]) != job["routes"]:
            receipt = {
                "decided": False,
                "settled": True,
                "charged_micro_usd": 0,
                "error": "routes_changed_before_run",
            }
            write_json(dest / "slot.json", receipt)
            return receipt
        if job["phase"] == "semantic":
            row = await replay(
                case,
                job["arm"],
                dest,
                job["controls"],
                job["catalog"],
                ledger,
                job["cap"],
                runtime,
            )
            decided = row["status"] == "scored" and exposure_complete(
                case, job["arm"], row
            )
        else:
            rows = await run_dataset(
                Path(job["dataset"]),
                dest,
                case_ids=[case.id],
                context_controls=job["controls"],
                budget_ledger=ledger,
                first_repeat=job["repeat"],
                as_of=job["as_of"],
                budget_usd=job["cap"] / 1e6,
                isolated_runtime_directory=runtime,
            )
            decided = len(rows) == 1 and rows[0].verdict in {"pass", "fail"}
        allocations = list(ledger.data["allocations"].values())
        receipt = {
            "decided": decided,
            "settled": bool(allocations)
            and all(a["status"] == "settled" for a in allocations),
            "charged_micro_usd": sum(a["charged_micro_usd"] for a in allocations),
        }
        if await route_identity(job["catalog"]) != job["routes"]:
            receipt.update(decided=False, error="routes_changed_during_run")
        write_json(dest / "slot.json", receipt)
        return receipt

    return asyncio.run(execute())


async def run_pairs(
    cases, phase, root, catalog, shared, as_of, jobs, *, routes, pilot_revision=None
):
    from .context_ab import ARMS, ArmBudget, controls

    gate = asyncio.Semaphore(jobs)
    loop = asyncio.get_running_loop()
    blocked = []
    with ProcessPoolExecutor(
        max_workers=jobs, mp_context=multiprocessing.get_context("spawn")
    ) as executor:

        async def pair(case, repeat):
            async with gate:
                arms = ARMS if (case.position + repeat) % 2 == 0 else ARMS[::-1]
                for arm in arms:
                    base = (
                        root / phase
                        if not pilot_revision
                        else root
                        / "pilot-revisions"
                        / pilot_revision
                        / ("replay" if phase == "semantic" else "research")
                    )
                    area = base / case.id
                    dest = (
                        area / arm if phase == "semantic" else area / str(repeat) / arm
                    )
                    cap = (
                        (750000 if pilot_revision else 833333)
                        if phase == "semantic"
                        else 1250000
                    )
                    if phase == "semantic" and case.version != "1.0":
                        # Each arm needs headroom for an entire in-flight request at the
                        # last checkpoint. The overall phase budget still caps actual spend.
                        cap = 2_000_000 if case.pressure else 1_000_000
                    stage = (
                        "pilot"
                        if pilot_revision
                        else "short-team"
                        if phase == "short"
                        else phase
                    )
                    namespace = f"{pilot_revision}/{arm}" if pilot_revision else arm
                    parent = ArmBudget(shared, stage, namespace)
                    key = f"{case.id}:{repeat}:{phase}:slot"
                    entry = f"{stage}/{namespace}/{key}"
                    saved = dest / "slot.json"
                    if not saved.exists() and entry in shared.data["allocations"]:
                        if recover_slot(dest, phase, case, arm) is None:
                            # A lost worker may have made a paid call. Retain its reservation.
                            blocked.append(entry)
                            continue
                    if saved.exists():
                        if entry not in shared.data["allocations"]:
                            raise ValueError(
                                "slot result has no matching experiment reservation"
                            )
                        value = json.loads(saved.read_text(encoding="utf8"))
                    else:
                        if parent.remaining < cap:
                            blocked.append(entry)
                            continue
                        parent.reserve(key, cap)
                        config = controls(case, arm)
                        job = {
                            "case": case,
                            "arm": arm,
                            "phase": phase,
                            "repeat": repeat,
                            "dest": str(dest),
                            "cap": cap,
                            "runtime": str(root / "rt" / fingerprint(str(dest))[:12]),
                            "controls": config,
                            "catalog": catalog,
                            "routes": routes,
                            "dataset": str(root / "research-cases.json"),
                            "as_of": as_of,
                        }
                        try:
                            value = await loop.run_in_executor(executor, run_slot, job)
                        except Exception as exc:
                            write_json(
                                dest / "slot-error.json",
                                {"exception": type(exc).__name__},
                            )
                            blocked.append(entry)
                            continue
                    if value["settled"]:
                        parent.settle(
                            key,
                            {
                                "used": {"cost_micro_usd": value["charged_micro_usd"]},
                                "reserved": {},
                            },
                        )
                    if not value["decided"] or not value["settled"]:
                        blocked.append(entry)
                    print(
                        f"{phase} {case.id} {repeat} {arm} decided={value['decided']}",
                        flush=True,
                    )

        await asyncio.gather(
            *(
                pair(case, repeat)
                for case in cases
                for repeat in range(2 if phase == "long" and not pilot_revision else 1)
            )
        )
    return 2 if blocked else 0
