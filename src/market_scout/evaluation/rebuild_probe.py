"""Exercise repeated segmentation with small completed tool groups, outside the primary A/B score."""

from dataclasses import asdict
from pathlib import Path
import json
import sqlite3
from statistics import mean

from .artifacts import write_json
from .budget import ExperimentBudget
from .context_ab import (
    ARMS,
    DEFAULT_CASES,
    ArmBudget,
    controls,
    read_json,
    route_identity,
    study_lock,
)
from .context_cases import ContextCase, load_context_cases
from .context_replay import replay
from .paired import fingerprint
from .runner import agent_fingerprint


class SmallGroupCase(ContextCase):
    @property
    def pressure(self):
        return True

    def rows_per_call(self, phase):
        return 6


def mechanism_counts(ledger):
    with sqlite3.connect(
        ledger.resolve().as_uri() + "?mode=ro", uri=True
    ) as connection:
        snapshots = connection.execute(
            "SELECT result FROM as_recovery_operations WHERE kind='context:compress' AND state='committed'"
        )
        frames = [
            json.loads(result)
            .get("agent_state", {})
            .get("middle_context", {})
            .get("segmented_context", {})
            for (result,) in snapshots
        ]
        segments = connection.execute(
            "SELECT count(*) FROM as_context_segments"
        ).fetchone()[0]
    return {
        "incremental_cycles": max((s.get("cycles", 0) for s in frames), default=0),
        "last_rebuild_cycle": max(
            (s.get("last_rebuild_cycle", 0) for s in frames), default=0
        ),
        "stored_segment_versions": segments,
    }


async def execute_probe(output):
    root = Path(output).resolve()
    formal = read_json(root / "formal-manifest.json")
    cases, dataset = load_context_cases(DEFAULT_CASES)
    selected = [
        SmallGroupCase(**asdict(c)) for c in cases if c.id in {"u-eur", "r-port"}
    ]
    if (
        fingerprint(dataset.model_dump(mode="json")) != formal["dataset"]
        or agent_fingerprint() != formal["agent"]
    ):
        raise ValueError("diagnostic_requires_frozen_dataset_and_agent")
    target = root / "rebuild-probe"
    target.mkdir(exist_ok=True)
    with study_lock(root):
        if await route_identity(formal["catalog"]) != formal["routes"]:
            raise ValueError("diagnostic_requires_frozen_routes")
        specification = {
            "primary_manifest": fingerprint(formal),
            "cases": [c.id for c in selected],
            "grouping": "six original worksheet rows per completed native tool call",
            "checkpoints": [1, 2, 4, 6],
            "window_target": 12000,
            "mechanism_witness": "at least four incremental cycles and a committed source-based rebuild",
            "exposure": "four diagnostic arms at most one USD each within the original 40 USD semantic allowance",
            "purpose": "mechanism coverage only; excluded from both primary metrics",
        }
        manifest = target / "manifest.json"
        if manifest.exists() and read_json(manifest) != specification:
            raise ValueError("rebuild_probe_conditions_changed")
        write_json(manifest, specification)
        shared = ExperimentBudget(root, round(formal["budget_usd"] * 1_000_000))
        rows = {}
        for index, case in enumerate(selected):
            anchors = []
            for arm in ARMS if index == 0 else reversed(ARMS):
                dest = target / case.id / arm
                runtime = root / "rt" / fingerprint(str(dest))[:12]
                path = dest / "result.json"
                budget = ArmBudget(shared, "semantic", "rebuild-probe-" + arm)
                if not path.exists():
                    if budget.remaining < 1_000_000:
                        raise ValueError("semantic_phase_budget_insufficient")
                    await replay(
                        case,
                        arm,
                        dest,
                        controls(case, arm),
                        formal["catalog"],
                        budget,
                        1_000_000,
                        runtime,
                    )
                row = read_json(path)
                pts = row["checkpoints"]
                key = f"{case.id}/{arm}"
                rows[key] = {
                    "status": row["status"],
                    "closed_f1": mean(x["closed"]["f1"] for x in pts) if pts else None,
                    "points": [[x["point"], x["closed"]["f1"]] for x in pts],
                    **mechanism_counts(runtime / "ledger.db"),
                }
                anchors.append(
                    [(x["point"], x["raw_tokens"], x["raw_hash"]) for x in pts]
                )
                print(key, rows[key], flush=True)
            if (
                len(anchors) == 2
                and anchors[0]
                and anchors[1]
                and anchors[0] != anchors[1]
            ):
                # Incomplete probes keep their original receipts and do not become a paired score.
                if all(rows[f"{case.id}/{a}"]["status"] == "scored" for a in ARMS):
                    raise ValueError("original_probe_input_mismatch")
        if await route_identity(formal["catalog"]) != formal["routes"]:
            raise ValueError("diagnostic_routes_changed")
        complete = all(row["status"] == "scored" for row in rows.values())
        rebuilt = all(
            rows[f"{case.id}/segmented_v2"]["last_rebuild_cycle"] >= 4
            for case in selected
        )
        write_json(
            target / "diagnostic.json",
            {
                "complete": complete,
                "rebuild_observed_in_both_cases": rebuilt,
                "cases": rows,
            },
        )
        return 0 if complete and rebuilt else 2
