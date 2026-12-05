"""One budget, two native strategies, and case-level promotion gates."""

from collections import defaultdict
from datetime import date
import hashlib
import json
import math
import os
from pathlib import Path
import random
from statistics import mean
from xml.etree import ElementTree

from .artifacts import load_trials, write_json
from .budget import ExperimentBudget
from .context_cases import load_context_cases
from .context_replay import score_answers, exposure_complete
from .paired import fingerprint
from .runner import agent_fingerprint, configuration, frozen_catalog
from .session import rubric_fingerprint


ARMS = ("rolling_v1", "segmented_v2")
PHASE_USD = {"pilot": 16, "semantic": 40, "long": 120, "short-team": 24}
DEFAULT_CASES = Path(__file__).with_name("benchmarks") / "context_ab.json"

AC_WITNESSES = {
    "AC-01": [
        "test_original_large_block_is_leased_idempotent_and_session_owned",
        "test_real_reply_stream_archives_whole_tool_output_before_sdk_truncation",
    ],
    "AC-02": [
        "test_closed_tool_arguments_offload_without_summary_and_open_call_survives",
        "test_separate_segments_and_fourth_cycle_rebuild_from_originals",
    ],
    "AC-03": [
        "test_closed_tool_arguments_offload_without_summary_and_open_call_survives",
        "test_inflight_call_over_window_records_replayable_gap",
    ],
    "AC-04": [
        "test_conflicting_user_constraints_park_then_resume_using_explicit_answer"
    ],
    "AC-05": ["test_bad_segment_claim_repaired_once_then_uses_source_excerpt"],
    "AC-06": [
        "test_separate_segments_and_fourth_cycle_rebuild_from_originals",
        "test_revocation_rebuilds_old_segment_from_readable_sources",
    ],
    "AC-07": [
        "test_committed_segment_projection_replays_without_a_second_provider_call",
        "test_original_large_block_is_leased_idempotent_and_session_owned",
        "test_superseded_worker_cannot_commit_model_receipt",
    ],
    "AC-08": [
        "test_v2_worker_process_kill_and_pg_handoff_recovery",
        "test_native_task_session_rejects_foreign_run_and_member",
        "test_revoked_evidence_excluded_from_segment_reference_and_unpublished_handoff",
        "test_real_document_grant_revocation_blocks_archive_and_retires_evidence",
    ],
    "AC-09": [
        "test_strategy_is_frozen_without_upgrading_a_v30_checkpoint",
        "test_owned_run_purge_removes_segment_original_and_file",
    ],
}


def attest(directory, files):
    if not files:
        raise ValueError("functional acceptance requires a JUnit result")
    cases = defaultdict(list)
    sources = {}
    for file in files:
        raw = file.read_bytes()
        sources[str(file.resolve())] = hashlib.sha256(raw).hexdigest()
        for test in ElementTree.fromstring(raw).iter("testcase"):
            name = test.attrib["name"].split("[", 1)[0]
            cases[name].append(
                not any(
                    test.find(tag) is not None
                    for tag in ("error", "failure", "skipped")
                )
            )
    checks = {
        ac: all(cases.get(w) and all(cases[w]) for w in witnesses)
        for ac, witnesses in AC_WITNESSES.items()
    }
    write_json(
        directory / "functional-gates.json",
        {
            "agent": agent_fingerprint(),
            "checks": checks,
            "junit_sha256": sources,
            "witnesses": AC_WITNESSES,
            "teams": "Native Worker subprocess, real PostgreSQL and scripted model; not the fixed A/B environment.",
        },
    )
    print(f"Functional gates {sum(checks.values())}/{len(checks)}")
    return 0 if all(checks.values()) else 2


def study_lock(directory):
    """OS release on process exit permits recovery without deleting another executor's claim."""
    handle = (directory / "context-ab.lock").open("a+b")
    if handle.tell() == 0:
        handle.write(b"\0")
        handle.flush()
    handle.seek(0)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except OSError:
        handle.close()
        raise ValueError("context experiment is already running") from None


class ArmBudget:
    def __init__(self, shared, phase, arm):
        self.shared, self.phase, self.arm = shared, phase, arm

    @property
    def remaining(self):
        total = sum(
            v["charged_micro_usd"]
            for k, v in self.shared.data["allocations"].items()
            if k.startswith(self.phase + "/")
        )
        return min(self.shared.remaining, PHASE_USD[self.phase] * 1_000_000 - total)

    def reserve(self, key, maximum):
        if maximum > self.remaining:
            raise ValueError("context_phase_budget_exhausted")
        return self.shared.reserve(f"{self.phase}/{self.arm}/{key}", maximum)

    def settle(self, key, bill):
        return self.shared.settle(f"{self.phase}/{self.arm}/{key}", bill)


def controls(case, strategy):
    return {
        "context_compression_strategy": strategy,
        "research_context_target_tokens": 12000 if case.pressure else 24000,
        **(
            {
                "model_context_window_overrides": {
                    "if-research-v2": 32768,
                    "if-supervisor-v2": 32768,
                }
            }
            if case.pressure
            else {}
        ),
        "research_model_max_tokens": 1536,
        "message_summary_model_max_tokens": 1024,
        "compression_model_max_tokens": 1024,
        "quality_evaluation_model_max_tokens": 1024,
        "final_report_model_max_tokens": 3072,
    }


def interval(deltas):
    if len(deltas) < 2:
        return None
    rng = random.Random(0)
    draws = sorted(mean(rng.choices(deltas, k=len(deltas))) for _ in range(2000))
    return [draws[50], draws[1950]]


def percentile95(values):
    return sorted(values)[math.ceil(len(values) * 0.95) - 1] if values else None


def read_json(path):
    return json.loads(path.read_text(encoding="utf8"))


def read_trial(directory):
    trials = load_trials(directory)
    return trials[0] if len(trials) == 1 else None


def calibrated_pilot(directory, cases):
    """Select a complete pilot revision; failed instruments and partial revisions remain on disk."""
    pilots = [c for c in cases if c.family == "pilot"]
    revisions = sorted(
        (directory / "pilot-revisions").glob("*/manifest.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for manifest in revisions:
        root = manifest.parent
        if cases[0].version != "1.0":
            previous = read_json(manifest)
            if (
                previous.get("rubric") != rubric_fingerprint()
                or previous.get("agent") != agent_fingerprint()
            ):
                continue
        results = []
        for case in pilots:
            for arm in ARMS:
                replay_file = root / "replay" / case.id / arm / "result.json"
                trial = read_trial(root / "research" / case.id / "0" / arm)
                if (
                    not replay_file.exists()
                    or trial is None
                    or trial.verdict not in {"pass", "fail"}
                ):
                    continue
                row = read_json(replay_file)
                if (
                    row["status"] == "scored"
                    and exposure_complete(case, arm, row)
                    and [p["point"] for p in row["checkpoints"]] == [1, 2, 4, 6]
                    and trial.usage.get("research", {}).get("cost_micro_usd")
                    is not None
                ):
                    results.append([case.id, arm, trial.verdict, trial.elapsed_seconds])
        if len(results) == 2 * len(pilots):
            return {
                "revision": root.name,
                "calibration_trials": results,
                "manifest_sha256": fingerprint(read_json(manifest)),
            }
    return None


async def route_identity(catalog):
    from market_scout.models.catalog import LiteLLMModelCatalogClient
    from market_scout.platform.runtime import getenv

    # Persist only public route/version fields, never the upstream URL or credentials.
    client = LiteLLMModelCatalogClient(
        base_url=getenv("LITELLM_BASE_URL"),
        api_key=getenv("LITELLM_MASTER_KEY") or getenv("LITELLM_SERVICE_KEY"),
    )
    try:
        await client.load()
        routes = {
            name: client.public_routes[name]
            for name in catalog
            if name in client.public_routes
        }
    finally:
        await client.aclose()
    if set(routes) != set(catalog):
        raise ValueError("context_experiment_route_identity_incomplete")
    return routes


def compare_results(cases, directory):
    output = {"semantic": {}, "long": {}, "short": {}, "case_pairs": [], "missing": []}
    f1, success, natural_f1, natural_success = [], [], [], []
    costs, times = defaultdict(list), defaultdict(list)
    checkpoints = defaultdict(list)
    has_resources = True
    for case in cases:
        if case.family == "pilot":
            continue
        if case.family == "short":
            output["short"][case.id] = {}
            for arm in ARMS:
                trial = read_trial(directory / "short" / case.id / "0" / arm)
                if trial:
                    output["short"][case.id][arm] = {
                        "verdict": trial.verdict,
                        "elapsed_seconds": trial.elapsed_seconds,
                        "cost_micro_usd": trial.usage.get("research", {}).get(
                            "cost_micro_usd"
                        ),
                    }
            continue
        scores = []
        anchors = []
        for arm in ARMS:
            path = directory / "semantic" / case.id / arm / "result.json"
            if path.exists():
                row = read_json(path)
                if not exposure_complete(case, arm, row):
                    output["missing"].append(
                        [case.id, arm, "planned_compression_path_not_exercised"]
                    )
                slot = path.with_name("slot.json")
                receipt = read_json(slot) if slot.exists() else {}
                if not receipt.get("settled") or not receipt.get("decided"):
                    output["missing"].append([case.id, arm, "semantic_accounting"])
                points = [c["point"] for c in row["checkpoints"]]
                if row["status"] == "scored" and points == (
                    [1, 2, 4, 6] if case.pressure else [1, 2]
                ):
                    scores.append(mean(c["closed"]["f1"] for c in row["checkpoints"]))
                    anchors.append(
                        [(c["raw_tokens"], c["raw_hash"]) for c in row["checkpoints"]]
                    )
                    for item in row["checkpoints"]:
                        checkpoints[
                            (
                                arm,
                                "pressure" if case.pressure else "production",
                                item["point"],
                            )
                        ].append(item)
        if len(scores) == 2:
            if anchors[0] != anchors[1]:
                raise ValueError("context_replay_originals_differ:" + case.id)
            delta = scores[1] - scores[0]
            f1.append(delta)
            if not case.pressure:
                natural_f1.append(delta)
            output["semantic"][case.id] = dict(zip(ARMS, scores))
        else:
            output["missing"].append([case.id, "semantic"])
        outcomes = []
        for repeat in range(2):
            pair = [
                read_trial(directory / "long" / case.id / str(repeat) / arm)
                for arm in ARMS
            ]
            if any(
                t is None
                or t.mode != "fixed"
                or not t.run_id
                or t.case_id != case.id
                or t.repeat != repeat
                or t.verdict not in {"pass", "fail"}
                for t in pair
            ):
                output["missing"].append([case.id, repeat, "long"])
                continue
            for arm in ARMS:
                slot = directory / "long" / case.id / str(repeat) / arm / "slot.json"
                receipt = read_json(slot) if slot.exists() else {}
                if not receipt.get("settled") or not receipt.get("decided"):
                    output["missing"].append([case.id, repeat, arm, "long_accounting"])
            for key in ("dataset", "agent", "environment", "rubric", "judge", "as_of"):
                if pair[0].fingerprints[key] != pair[1].fingerprints[key]:
                    raise ValueError("context_pair_fingerprint_mismatch:" + key)
            outcomes.append(
                float(pair[1].verdict == "pass") - float(pair[0].verdict == "pass")
            )
            output["case_pairs"].append(
                {
                    "case": case.id,
                    "repeat": repeat,
                    "baseline": pair[0].verdict,
                    "candidate": pair[1].verdict,
                    "required_gaps": {
                        arm: [
                            g.grader_id
                            for g in trial.grades
                            if g.required and g.verdict != "pass"
                        ]
                        for arm, trial in zip(ARMS, pair, strict=True)
                    },
                }
            )
            for arm, t in zip(ARMS, pair, strict=True):
                cost = t.usage.get("research", {}).get("cost_micro_usd")
                if cost is None or t.elapsed_seconds is None:
                    has_resources = False
                else:
                    costs[arm].append(cost)
                    times[arm].append(t.elapsed_seconds)
        if len(outcomes) == 2:
            success.append(mean(outcomes))
            if not case.pressure:
                natural_success.append(mean(outcomes))
    mean_cost = {a: mean(costs[a]) if costs[a] else None for a in ARMS}
    p95 = {a: percentile95(times[a]) for a in ARMS}
    output.update(
        paired_f1={
            arm: mean(v[arm] for v in output["semantic"].values()) if f1 else None
            for arm in ARMS
        },
        paired_success={
            arm: mean(p[label] == "pass" for p in output["case_pairs"])
            if output["case_pairs"]
            else None
            for arm, label in zip(ARMS, ("baseline", "candidate"), strict=True)
        },
        semantic_delta=mean(f1) if f1 else None,
        semantic_ci=interval(f1),
        success_delta=mean(success) if success else None,
        success_ci=interval(success),
        complete_task_pairs=len(success),
        mean_cost_micro_usd=mean_cost,
        p95_seconds=p95,
        production_f1_delta=mean(natural_f1) if natural_f1 else None,
        production_success_delta=mean(natural_success) if natural_success else None,
    )
    output["checkpoints"] = []
    for (arm, window, point), samples in sorted(checkpoints.items()):
        facts = [s["closed"] for s in samples]
        reported = sum(x["reported"] for x in facts)
        output["checkpoints"].append(
            {
                "strategy": arm,
                "window": window,
                "checkpoint": point,
                "cases": len(samples),
                "closed_f1": mean(x["f1"] for x in facts),
                "open_f1": mean(s["open"]["f1"] for s in samples),
                "unsupported_rate": sum(x["unsupported"] for x in facts) / reported
                if reported
                else None,
                "stale_rate": mean(x["stale_value"] for x in facts),
                "citation_accuracy": mean(x["citation_correct"] for x in facts),
                "mean_pages": mean(s["pages"] for s in samples),
            }
        )
    gates = directory / "functional-gates.json"
    evidence = read_json(gates) if gates.exists() else {}
    manifest = (
        read_json(directory / "formal-manifest.json")
        if (directory / "formal-manifest.json").exists()
        else {}
    )
    functional = (
        evidence.get("checks", {})
        if evidence.get("agent") == manifest.get("agent")
        else {}
    )
    output["functional_gates"] = functional
    if (
        output["missing"]
        or len(success) < 20
        or not has_resources
        or not all(i in functional for i in [f"AC-{i:02d}" for i in range(1, 10)])
    ):
        output["decision"] = "insufficient_evidence"
    else:
        improved = (
            mean(f1) >= 0.05
            and mean(success) >= 0.05
            and interval(f1)[0] > 0
            and interval(success)[0] > 0
            and mean(natural_f1) >= 0
            and mean(natural_success) >= 0
            and mean_cost[ARMS[1]] <= 1.3 * mean_cost[ARMS[0]]
            and p95[ARMS[1]] <= 1.3 * p95[ARMS[0]]
            and all(functional.get(f"AC-{i:02d}") is True for i in range(1, 10))
        )
        output["decision"] = (
            "eligible_for_verified_routes" if improved else "keep_rolling_v1"
        )
    if (directory / "spend.json").exists():
        spend = read_json(directory / "spend.json")
        entries = list(spend["allocations"].values())
        output["spend"] = {
            "cap_usd": spend["limit_micro_usd"] / 1e6,
            "settled_usd": sum(
                a["charged_micro_usd"] for a in entries if a["status"] == "settled"
            )
            / 1e6,
            "held_or_unresolved_usd": sum(
                a["charged_micro_usd"] for a in entries if a["status"] != "settled"
            )
            / 1e6,
        }
    write_json(directory / "comparison.json", output)
    if output["decision"] == "eligible_for_verified_routes":
        write_json(
            directory / "verified-routes.json",
            {
                "strategy": "segmented_v2",
                "role_aliases": manifest["role_aliases"],
                "policy": manifest["policy"],
                "routes": manifest["routes"],
                "route_fingerprint": manifest["route_fingerprint"],
                "study": fingerprint(manifest),
            },
        )

    def pct(value):
        return f"{value * 100:.2f}%" if value is not None else "未判定"

    def ci(bounds):
        return (
            "未判定"
            if bounds is None
            else f"[{100 * bounds[0]:.2f}, {100 * bounds[1]:.2f}]"
        )

    verdict_label = {
        "insufficient_evidence": "证据不足，保留旧策略",
        "keep_rolling_v1": "未达到切换条件，保留旧策略",
        "eligible_for_verified_routes": "已验证路由达到切换条件",
    }
    lines = [
        "# MarketScout 上下文压缩配对实验",
        "",
        f"**{verdict_label[output['decision']]}。**",
        f"已裁定长任务配对 {len(output['case_pairs'])}/48，语义回放任务 {len(f1)}/24。",
        "",
        "| 指标 | rolling_v1 | segmented_v2 | 差值（百分点） | 95% 配对区间（百分点） |",
        "| --- | ---: | ---: | ---: | --- |",
        *[
            f"| {label} | {pct(output[metric][ARMS[0]])} | {pct(output[metric][ARMS[1]])} | "
            f"{round(100 * output[delta], 2) if output[delta] is not None else '未判定'} | {ci(output[bounds])} |"
            for label, metric, delta, bounds in [
                ("无回读宏平均 F1", "paired_f1", "semantic_delta", "semantic_ci"),
                ("长任务成功率", "paired_success", "success_delta", "success_ci"),
            ]
        ],
        "",
        f"平均模型费用（微美元）{mean_cost}。任务耗时 P95（秒）{p95}。",
        f"生产窗口 F1 差值为 {pct(output['production_f1_delta'])}，任务成功率差值为 {pct(output['production_success_delta'])}。",
        "逐题失败原因、回读对照、未裁定结果、短任务结果与费用账本汇总见同目录 comparison.json。",
    ]
    (directory / "report.md").write_text("\n".join(lines) + "\n", encoding="utf8")
    return output


async def execute_context_ab(args):
    directory = args.output.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    saved_dataset = directory / "research-cases.json"
    report_version = (
        read_json(saved_dataset)["version"]
        if args.phase == "report" and saved_dataset.is_file()
        else None
    )
    cases, dataset = load_context_cases(
        args.dataset or DEFAULT_CASES, version=report_version
    )
    if args.phase == "attest":
        return attest(directory, args.junit)
    if args.phase == "report":
        decision = compare_results(cases, directory)["decision"]
        print(decision)
        return {
            "eligible_for_verified_routes": 0,
            "keep_rolling_v1": 1,
            "insufficient_evidence": 2,
        }[decision]
    if not 0 < args.budget_usd <= 200:
        raise ValueError("context_ab_budget_requires_0_to_200_usd")
    selected = set(args.case or [])
    if selected - {c.id for c in cases}:
        raise ValueError("unknown experiment case")
    if args.phase == "validate":
        from market_scout.web.models import EvidenceRecord

        for work in dataset.cases:
            for response in work.tools[0].responses:
                for record in response["output"]["evidence_registry"]:
                    EvidenceRecord.model_validate(record)
        sample = cases[0].facts(True)
        positive = dict(
            zip(
                (
                    "metric",
                    "value_with_unit",
                    "scope",
                    "undisclosed",
                    "effective_source",
                ),
                sample.values(),
            )
        )
        scores = {"positive": score_answers(positive, sample)["f1"]}
        for field in positive:
            scores["incorrect_" + field] = score_answers(
                {**positive, field: "invalid"}, sample
            )["f1"]
        assert scores["positive"] == 1 and all(
            v < 1 for k, v in scores.items() if k != "positive"
        )
        write_json(directory / "grader-controls.json", scores)
        print(
            "Validated 24 formal cases, four pilots, four short controls and the fact grader."
        )
        return 0
    lock = directory / "RUNNING"
    claim = study_lock(directory)
    try:
        lock.write_text(str(os.getpid()), encoding="ascii")
        phase = args.phase
        formal = phase in {"semantic", "long", "short"}
        pilot = calibrated_pilot(directory, cases) if formal else None
        if formal and pilot is None:
            print("正式对照等待四个小试任务的两组真实回放和研究结果。")
            return 2
        case_list = [
            c
            for c in cases
            if (
                c.family == "pilot"
                if not formal
                else c.family == "short"
                if phase == "short"
                else c.family not in {"pilot", "short"}
            )
            and (not selected or c.id in selected)
        ]
        if not case_list:
            raise ValueError("no cases in selected phase")
        manifest_path = directory / (
            "formal-manifest.json" if formal else "pilot-manifest.json"
        )
        previous = read_json(manifest_path) if manifest_path.exists() else {}
        as_of = previous.get("as_of") or date.today().isoformat()
        from market_scout.agentscope_runtime.context_policy import (
            role_aliases,
            policy_manifest,
        )

        baseline_config = configuration(case_list[0].workload(), "fixed")
        catalog = await frozen_catalog([baseline_config])
        routes = await route_identity(catalog)
        manifest = {
            "dataset": fingerprint(dataset.model_dump(mode="json")),
            "catalog": catalog,
            "agent": agent_fingerprint(),
            "routes": routes,
            "role_aliases": role_aliases(baseline_config),
            "policy": policy_manifest("segmented_v2"),
            "route_fingerprint": fingerprint(routes),
            "rubric": rubric_fingerprint(),
            "as_of": as_of,
            "budget_usd": args.budget_usd,
            "phase_caps": PHASE_USD,
            "arms": list(ARMS),
            "parallel_pairs": args.jobs,
            **({"calibrated_pilot": pilot} if formal else {}),
            "decisions": [
                "1B",
                "2B",
                "3B",
                "4A",
                "5A",
                "6A",
                "7:raw-token-equal",
                "8A",
                "9A",
                "10B",
            ],
        }
        if previous and previous != manifest and formal:
            raise ValueError("frozen_context_ab_conditions_changed")
        # Pilot instruments can be repaired before preregistration. Preserve every
        # revision and its charges in the same experiment-wide ledger.
        pilot_id = fingerprint(manifest)[:16]
        if not formal:
            write_json(
                directory / "pilot-revisions" / pilot_id / "manifest.json", manifest
            )
        write_json(manifest_path, manifest)
        dataset_path = directory / "research-cases.json"
        write_json(dataset_path, dataset.model_dump(mode="json"))
        shared = ExperimentBudget(directory, round(args.budget_usd * 1_000_000))
        from .context_jobs import run_pairs

        if formal:
            return await run_pairs(
                case_list,
                phase,
                directory,
                catalog,
                shared,
                as_of,
                args.jobs,
                routes=routes,
            )
        for pilot_phase in ("semantic", "long"):
            code = await run_pairs(
                case_list,
                pilot_phase,
                directory,
                catalog,
                shared,
                as_of,
                args.jobs,
                routes=routes,
                pilot_revision=pilot_id,
            )
            if code:
                return code
        return 0
    finally:
        lock.unlink(missing_ok=True)
        claim.close()
