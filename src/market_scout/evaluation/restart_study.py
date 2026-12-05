"""Recheck the whole prespecified restart stratum while preserving the original A/B study."""

import hashlib
from pathlib import Path
import shutil

from .artifacts import write_json
from .budget import ExperimentBudget
from .context_ab import (
    ARMS,
    DEFAULT_CASES,
    ArmBudget,
    compare_results,
    read_json,
    route_identity,
    study_lock,
)
from .context_cases import load_context_cases
from .context_jobs import run_pairs
from .contracts import EvalTrial, EvalDataset
from .graders import grade_codes
from .paired import fingerprint
from .restart_fixture import PROTOCOL
from .runner import agent_fingerprint
from .session import rubric_fingerprint


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def combined_report(primary, supplement, cases):
    """Use the second measurement for all restart arms, including original successes."""
    view = supplement / "combined"
    provenance = {}
    dataset = EvalDataset.model_validate(read_json(primary / "research-cases.json"))
    formal = read_json(primary / "formal-manifest.json")
    if fingerprint(dataset.model_dump(mode="json")) != formal["dataset"]:
        raise ValueError("frozen_case_definitions_changed")
    workloads = {c.id: c for c in dataset.cases}
    common_rubric = rubric_fingerprint()
    identical = {"long": 0, "short": 0}

    def collect(source, destination):
        if source.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
            provenance[str(destination.relative_to(view))] = {
                "source": str(source.relative_to(primary)),
                "sha256": file_hash(source),
            }

    for name in ("formal-manifest.json", "functional-gates.json", "spend.json"):
        collect(primary / name, view / name)
    for case in cases:
        if case.family == "pilot":
            continue
        for arm in ARMS:
            if case.family != "short":
                relative = Path("semantic") / case.id / arm
                for name in ("result.json", "slot.json"):
                    collect(primary / relative / name, view / relative / name)
            origin = supplement if case.family == "resume" else primary
            phase = "short" if case.family == "short" else "long"
            for repeat in range(1 if phase == "short" else 2):
                relative = Path(phase) / case.id / str(repeat) / arm
                collect(origin / relative / "slot.json", view / relative / "slot.json")
                for trial in (origin / relative / "trials").glob("*.json"):
                    scored_path = view / relative / "trials" / trial.name
                    collect(trial, scored_path)
                    scored = EvalTrial.model_validate(read_json(trial))
                    if (
                        scored.fingerprints["dataset"] != formal["dataset"]
                        or scored.fingerprints["agent"] != formal["agent"]
                    ):
                        raise ValueError("original_trial_code_or_dataset_mismatch")
                    case_definition = workloads[case.id]
                    if any(spec.kind != "code" for spec in case_definition.graders):
                        raise ValueError(
                            "offline_comparison_requires_deterministic_graders"
                        )
                    old_verdict, old_grades = (
                        scored.verdict,
                        [g.model_dump() for g in scored.grades],
                    )
                    original_rubric = scored.fingerprints["rubric"]
                    grade_codes(case_definition, scored)
                    if (
                        scored.verdict != old_verdict
                        or [g.model_dump() for g in scored.grades] != old_grades
                    ):
                        raise ValueError(
                            f"rescoring_changed_a_frozen_decision:{case.id}:{repeat}:{arm}"
                        )
                    # Regrade the actual captured output for both arms in one invocation. The legacy
                    # rubric fingerprint also hashes unrelated evaluation CLI and diagnostic modules.
                    scored.fingerprints.update(
                        rubric=common_rubric, original_rubric=original_rubric
                    )
                    write_json(scored_path, scored.model_dump(mode="json"))
                    provenance[str(scored_path.relative_to(view))].update(
                        rescored_sha256=file_hash(scored_path),
                        original_rubric=original_rubric,
                        common_rubric=common_rubric,
                        identical_grades=True,
                    )
                    identical[phase] += 1
    write_json(
        view / "scoring-verification.json",
        {
            "identical_grades_and_verdict": identical,
            "rubric": common_rubric,
            "source": "Unmodified official trial outputs, independently scored with the same frozen case graders",
        },
    )
    write_json(view / "provenance.json", provenance)
    result = compare_results(cases, view)
    write_json(
        supplement / "comparison-index.json",
        {
            "original": "../comparison.json",
            "corrected": "combined/comparison.json",
            "repeated_categories": ["resume"],
            "repeated_pairs": 8,
            "additional_independent_cases": 0,
            "protocol": PROTOCOL,
            "decision": result["decision"],
        },
    )
    return result


async def execute_retest(output, phase):
    root = Path(output).resolve()
    study = read_json(root / "formal-manifest.json")
    directory = root / "restart-process-v2"
    directory.mkdir(exist_ok=True)
    cases, dataset = load_context_cases(DEFAULT_CASES,version=read_json(root/"research-cases.json")["version"])
    cohort = [c for c in cases if c.family == "resume"]
    if (
        len(cohort) != 4
        or fingerprint(dataset.model_dump(mode="json")) != study["dataset"]
    ):
        raise ValueError("retest_dataset_does_not_match_original")
    with study_lock(root):
        if phase == "report" or (
            (directory / "comparison-index.json").is_file()
            and len(list((directory / "long").rglob("slot.json")))
            == len(cohort) * 2 * len(ARMS)
        ):
            if not (directory / "manifest.json").exists():
                raise ValueError("retest_has_not_started")
            return combined_report(root, directory, cases)
        if study["agent"] != agent_fingerprint():
            raise ValueError("retest_requires_original_agent_revision")
        source_dir = Path(__file__).parent
        if study["rubric"] != fingerprint(
            {f.name: file_hash(f) for f in source_dir.glob("context_*.py")}
        ):
            raise ValueError("retest_requires_original_scoring_and_case_code")
        if await route_identity(study["catalog"]) != study["routes"]:
            raise ValueError("retest_requires_original_model_deployments")
        protocol = {
            "original": fingerprint(study),
            "protocol": PROTOCOL,
            "fault": "first committed tool receipt containing the prespecified source",
            "scope": [c.id for c in cohort],
            "repeats": 2,
            "arms": list(ARMS),
            "injection_and_measurement_sha256": {
                name: file_hash(source_dir / name)
                for name in (
                    "local_runtime.py",
                    "restart_fixture.py",
                    "restart_study.py",
                )
            },
            "selection": "All eight original restart pairs, without filtering on verdict",
            "as_of": study["as_of"],
            "jobs": study["parallel_pairs"],
        }
        path = directory / "manifest.json"
        if path.exists() and read_json(path) != protocol:
            raise ValueError("retest_protocol_changed")
        write_json(path, protocol)
        write_json(directory / "research-cases.json", dataset.model_dump(mode="json"))
        shared = ExperimentBudget(root, round(study["budget_usd"] * 1_000_000))
        budget = ArmBudget(shared, "long", "restart-check")
        # Pre-authorize both strategies for every repeat under the existing long-task ceiling.
        cap = len(cohort) * 2 * len(ARMS) * 1_250_000
        key = PROTOCOL
        if f"long/restart-check/{key}" not in shared.data["allocations"]:
            budget.reserve(key, cap)
        scoped = ExperimentBudget(directory, cap)
        await run_pairs(
            cohort,
            "long",
            directory,
            study["catalog"],
            scoped,
            study["as_of"],
            study["parallel_pairs"],
            routes=study["routes"],
        )
        slots = list((directory / "long").rglob("slot.json"))
        if len(slots) == len(cohort) * 2 * len(ARMS):
            allocations = scoped.data["allocations"].values()
            paid = sum(
                r["charged_micro_usd"] for r in allocations if r["status"] == "settled"
            )
            held = sum(
                r["charged_micro_usd"] for r in allocations if r["status"] != "settled"
            )
            budget.settle(
                key,
                {
                    "used": {"cost_micro_usd": paid},
                    "reserved": {"cost_micro_usd": held},
                },
            )
        return combined_report(root, directory, cases)
