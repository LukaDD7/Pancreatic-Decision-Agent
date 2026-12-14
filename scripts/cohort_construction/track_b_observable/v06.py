"""Patient-isolated Track B v0.6 strategy learning and replay."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from hashlib import sha256
import fcntl
from itertools import product
import json
import os
from pathlib import Path
import subprocess
from typing import Literal

from pancreatic_agent.episode_construction.runtime import digest
from pydantic import ValidationError

from ..natural_decision_probe.runner import ROOT, _replace_receipt, now, private_path
from ..pairwise_evolution_pilot.execution import Gateway, freeze_file, write_text
from .__main__ import DEEPSEEK, KIMI, parallel
from .contracts import BASE_STRATEGY, ObservableDecision, solver_system
from .evidence import Timeline
from .evolution import GROUPS, freeze_strategy
from .inputs import Case, load, require, snapshot, text_hash
from .mechanism import GOOD, Summary, DirectBehavior, direct_at_point, link_events
from .review import evaluation, mapping, comparator, review_system, verify_orientation, shared_scope
from .solver import Job, trajectory
from .study import by_checkpoint, learning_comparisons
from .v05 import derive, disk_case

OUTPUT = Path("private/track-b-v06")
DEFAULT_PREVIOUS = ROOT.parent / "PDAC_Track_B_Decision_Review_v05/private/track-b-v05"
PATIENTS = ("SCALE-05", "SCALE-09", "SCALE-02", "SCALE-04", "SCALE-06", "SCALE-10")
FOLDS = {
    "A": {"held_out": ("SCALE-05", "SCALE-09"), "learning": ("SCALE-02", "SCALE-04", "SCALE-06", "SCALE-10")},
    "B": {"held_out": ("SCALE-02", "SCALE-06"), "learning": ("SCALE-05", "SCALE-09", "SCALE-04", "SCALE-10")},
    "C": {"held_out": ("SCALE-04", "SCALE-10"), "learning": ("SCALE-05", "SCALE-09", "SCALE-02", "SCALE-06")},
}
PHENOMENA = ("PREMATURE_ADVANCE", "UNNECESSARY_WAIT", "FAILURE_TO_REVISE", "UNNECESSARY_ESCALATION")
DIRECT_EVENTS = ("DEFECT_PRESENT", "DEFECT_ABSENT", "UNCERTAIN", "NOT_APPLICABLE")
ROLES = ("mechanism", "evaluator", "comparator", "verifier", "issue-linking", "strategy-check")
TRACK_A = ROOT.parent / "PDAC_Track_A_Automation/private/track-a-automation-20261213"


def bytes_hash(content):
    return sha256(content).hexdigest()


def execution_code_hashes():
    package = ROOT / "scripts/cohort_construction/track_b_observable"
    paths = [*package.glob("*.py"), *(package / "review-prompts").glob("v06-*.md"),
             ROOT / "scripts/cohort_construction/pairwise_evolution_pilot/execution.py"]
    return {str(path.relative_to(ROOT)): bytes_hash(path.read_bytes()) for path in sorted(paths)}


def record_status(out, *, completed=None, running=None, blocked=None, next_step=None):
    path = out / "STATUS.md"
    lines = ["# Track B v0.6 执行状态", "", f"更新时间 UTC {now()}", "",
             "## 已完成", *(f"- {item}" for item in completed or []), "",
             "## 运行中", *(f"- {item}" for item in running or []), "",
             "## 阻塞与待核", *(f"- {item}" for item in blocked or []), "",
             "## 下一步", f"- {next_step or '按已冻结计划继续。'}", ""]
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text("\n".join(lines), encoding="utf-8")


def current_track_a_readback(out, point):
    root = TRACK_A
    named = [
        "schedule-receipts/final-candidate-lock.json",
        "schedule-receipts/final-execution-settings-check.json",
        "schedule-closed.json",
        "question-release-hold.json",
        "wave-1-delivery.tsv",
        "wave-2-interim.tsv",
        "final-delivery-readback.json",
        "Track_A_本轮结果.md",
    ]
    files = {}
    for relative in named:
        path = root / relative
        if path.is_file():
            files[relative] = {"sha256": bytes_hash(path.read_bytes()), "bytes": path.stat().st_size}
    reliability_report = root.parent / "track-a-reliability-20261213/Track_A_本轮结果.md"
    if reliability_report.is_file():
        relative = "../track-a-reliability-20261213/Track_A_本轮结果.md"
        files[relative] = {"sha256": bytes_hash(reliability_report.read_bytes()),
                           "bytes": reliability_report.stat().st_size}
    delivery = load(root / "authorized-delivery/packaging/delivery_file_index.json")
    patient_names = sorted({Path(row["file"]).parts[1] for row in delivery.get("files", [])
                            if len(Path(row["file"]).parts) > 2 and
                            Path(row["file"]).parts[0] == "annex" and
                            Path(row["file"]).parts[1].startswith("SCALE-")})
    result = {"point": point, "checked_at_utc": now(), "source_root": str(root),
              "files": files, "authorized_delivery_index_sha256": bytes_hash(
                  (root / "authorized-delivery/packaging/delivery_file_index.json").read_bytes()),
              "authorized_delivery_index_keys": list(delivery), "candidate_patient_identifiers": patient_names,
              "new_candidate_identifiers_after_known_scope": [name for name in patient_names
                                                              if name not in {f"SCALE-{i:02d}" for i in range(1, 11)}]}
    freeze_file(out / "inventory" / f"track-a-{point}.json", result)
    return result


def load_cases(out, previous):
    originals, blocked = snapshot(out, previous / "snapshot")
    require(not blocked and set(originals) == {"SCALE-05", "SCALE-09"}, "V06_ANCHOR_SNAPSHOT")
    cases = {patient: derive(originals[patient], out / "inputs" / patient) for patient in PATIENTS[:2]}
    for patient in PATIENTS[2:]:
        case_path = previous / "expansion" / patient / "ingress/accepted-case.json"
        require(case_path.is_file(), f"V06_MISSING_V05_CASE:{patient}")
        accepted = disk_case(case_path)
        raw = case_path.read_bytes()
        freeze_file(out / "snapshot/expansion" / patient / "accepted-case.json", asdict(accepted))
        freeze_file(out / "snapshot/expansion" / patient / "receipt.json",
                    load(case_path.parent / "receipt.json"))
        require(bytes_hash(case_path.read_bytes()) == bytes_hash(raw), "V06_V05_CASE_CHANGED")
        cases[patient] = derive(accepted, out / "inputs" / patient)
    require(tuple(cases) == PATIENTS, "V06_PATIENT_ORDER")
    require(sum(len(case.order) for case in cases.values()) == 30, "V06_CHECKPOINT_TOTAL")
    require(cases["SCALE-02"].segment_starts == (0, 1), "V06_SCALE02_SEGMENTS")
    return cases


def read_track_a_inventory(out):
    status = current_track_a_readback(out, "start")
    known = {"SCALE-01", "SCALE-02", "SCALE-03", "SCALE-04", "SCALE-05", "SCALE-06",
             "SCALE-07", "SCALE-08", "SCALE-09", "SCALE-10"}
    latest = load(TRACK_A / "schedule-receipts/final-candidate-lock.json")
    delivered = set(status["candidate_patient_identifiers"]) & known
    require(latest.get("patients") == ["SCALE-06", "SCALE-07", "SCALE-10"], "V06_TRACK_A_LOCK_CHANGED")
    require(not status["new_candidate_identifiers_after_known_scope"], "V06_UNEXPECTED_TRACK_A_PATIENT")
    # The authorized delivery index is the complete current package. A locked run list is not a new patient list.
    frozen = load(TRACK_A / "schedule-receipts/final-execution-settings-check.json")
    require(len(frozen.get("checked", [])) == 7, "V06_TRACK_A_SETTINGS_READBACK")
    return {"readback": status, "known_delivery_aliases": sorted(delivered),
            "new_patients": [], "excluded_and_held": {
                "SCALE-01": "仅一条定向复验 CP，不构造前驱",
                "SCALE-03": "上游规定排除",
                "SCALE-07": "CP02→CP03 来源时间疑点仍在 v0.5 HOLD 中，未见权威解除",
                "SCALE-08": "无冻结决策交付",
            }}


def plan(out, cases, previous, inventory):
    baseline = load(previous / "batch/anchors/freeze/experiment.json")
    held_material = load(previous / "inventory/material-cutoff-holds.json")
    baseline_runs = {}
    for patient in PATIENTS:
        folder = previous / ("batch/anchors" if patient in {"SCALE-05", "SCALE-09"}
                             else f"batch/expansion/{patient}")
        for model, arm, repeat in product((DEEPSEEK, KIMI), ("D0", "D1", "D2"), (1, 2)):
            job = Job(patient, model, arm, repeat, stage="main", history_in_user=True, natural=True)
            path = folder / job.key / "trajectory.json"
            require(path.is_file(), f"V06_BASELINE_TRAJECTORY_MISSING:{job.key}")
            baseline_runs[job.key] = bytes_hash(path.read_bytes())
    routes = {model: baseline["routes"][model] for model in (DEEPSEEK, KIMI)}
    roles = {role: KIMI for role in ROLES if role != "evolver"}
    roles["evolver"] = DEEPSEEK
    hashes = execution_code_hashes()
    records = {patient: {"input_sha256": case.bytes_sha256, "user_sha256": {
        turn["cp"]: text_hash(turn["user"]) for turn in case.turns}, "order": list(case.order),
        "segment_starts": list(case.segment_starts), "checkpoints": len(case.order)}
        for patient, case in cases.items()}
    expected = {"baseline_adopted_decisions": 359, "baseline_first_replies": 360,
                "replay_trajectories": 48, "replay_decisions": 240,
                "held_out_patients_per_fold": 2, "proposals": 9,
                "baseline_common_reviews": 240, "baseline_longitudinal_reviews": 120,
                "fold_common_reviews": 180, "fold_longitudinal_reviews": 180,
                "folds": {key: value for key, value in FOLDS.items()}}
    execution_commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    value = {"version": "0.6", "frozen_at_utc": now(), "execution_base": baseline["execution_commit"],
             "execution_commit": execution_commit,
             "baseline_data_root": str(previous), "baseline_data_read_only": True,
             "baseline_experiment_sha256": bytes_hash((previous / "batch/anchors/freeze/experiment.json").read_bytes()),
             "baseline_trajectory_sha256": baseline_runs,
             "new_patients": inventory["new_patients"], "patients": records, "folds": expected["folds"],
             "excluded": inventory["excluded_and_held"], "models": {"solver": [DEEPSEEK],
                 "strategy_generator": DEEPSEEK, "evaluation_roles": roles},
             "source_scope_evidence": {
                 "track_a_start_readback": inventory["readback"],
                 "track_a_reliability_report_sha256": inventory["readback"]["files"].get(
                     "../track-a-reliability-20261213/Track_A_本轮结果.md", {}).get("sha256"),
                 "v05_scale07_material_cutoff_holds_sha256": bytes_hash(
                     (previous / "inventory/material-cutoff-holds.json").read_bytes()),
                 "v05_scale07_hold": held_material.get("SCALE-07")},
             "requested_routes": routes, "review_temperature": routes[KIMI]["parameters"].get("temperature"),
             "prompt_configuration": {"v0.5_natural_question_system_history_and_d0_d1_d2_locked": True,
                 "history_projection": "v0.5 native D2, actual same segment predecessors",
                 "new_longitudinal_enum": list(DIRECT_EVENTS),
                 "new_replay_arm_order": ["Frozen", "Reflection", "Contrast", "Pairwise"],
                 "repeats": [1, 2]},
             "code_hashes": hashes, "expected_counts": expected,
             "analysis_seed": baseline["blind_seed"],
             "old_unadopted_response": {"patient": "SCALE-09", "model": DEEPSEEK, "arm": "D2",
                 "repeat": 2, "checkpoint": "CP08", "status": "FORMAT_INVALID",
                 "policy": "保留原首答，不用后补覆盖"}}
    freeze_file(out / "plan.json", value)
    return value, routes, roles, baseline["blind_seed"]


def call_reviewer_pilot(out, cases, routes, roles, seed, workers):
    timelines = {patient: Timeline(cases[patient]) for patient in ("SCALE-05", "SCALE-09")}
    baseline_runs = load_baseline_runs(out, cases, Path(load(out / "plan.json")["baseline_data_root"]))
    pilot_root = out / "pilot"
    jobs = [("SCALE-05", "CP05", 2), ("SCALE-09", "CP05", 2)]
    with Gateway(routes, {"track-b-v05": "0.5", "track-b-v06": "0.6"}) as gateway:
        for patient, cp, repeat in jobs:
            timeline = timelines[patient]
            position = timeline.order.index(cp)
            cut = replace(timeline.case, turns=timeline.case.turns[:position + 1],
                          segment_starts=tuple(start for start in timeline.case.segment_starts if start <= position))
            scoped = Timeline(cut)
            d2 = {"target": baseline_runs[patient, DEEPSEEK, "D2", repeat],
                  "alternate": baseline_runs[patient, KIMI, "D2", repeat]}
            candidates = {key: by_checkpoint(value) for key, value in d2.items()}
            labels = mapping(seed, f"v06-pilot/common/{patient}/{cp}/r{repeat}", "target", "alternate")
            available = {label: model for label, model in labels.items() if cp in candidates[model]}
            require(set(available) == {"A", "B"}, f"V06_PILOT_CANDIDATES:{patient}:{cp}")
            joint = {model: candidates[model][cp] for model in available.values()}
            common = evaluation(scoped, cp, joint, available, pilot_root / "common" / patient / cp,
                                pilot_root, gateway, roles)
            longitudinal_arms = {"D1": baseline_runs[patient, DEEPSEEK, "D1", repeat],
                                 "D2": baseline_runs[patient, DEEPSEEK, "D2", repeat]}
            baseline_labels = mapping(seed, f"v06-pilot/longitudinal/{patient}/{cp}/r{repeat}", "D1", "D2")
            direct = direct_at_point(scoped, cp, {"D1": by_checkpoint(longitudinal_arms["D1"]),
                                                   "D2": by_checkpoint(longitudinal_arms["D2"])},
                                     baseline_labels, pilot_root / "longitudinal" / patient / cp,
                                     pilot_root, gateway, roles, summary_schema=V06Summary,
                                     behavior_schema=V06DirectBehavior, events=DIRECT_EVENTS,
                                     no_predecessor_event="NOT_APPLICABLE")
            comparison = comparator(scoped, candidates, repeat, pilot_root, gateway, roles, seed)
            verified_rows = []
            for item in comparison.get("findings", []):
                if item.get("availability") not in {"INITIAL_VALID", "ROLE_REPAIRED"}:
                    continue
                directions = [verify_orientation(scoped, candidates, comparison, item, lane, pilot_root,
                                                 gateway, roles) for lane in ("original", "swapped")]
                merged = shared_scope(item, *directions)
                verified_rows.append({"id": item["id"], "status": merged["status"],
                                      "claim": item["value"], "verification": merged})
            freeze_file(pilot_root / "checks" / f"{patient}-{cp}-r{repeat}.json", {
                "patient": patient, "checkpoint": cp, "repeat": repeat, "prefix_order": list(scoped.order),
                "common": common, "longitudinal": direct, "comparison": comparison,
                "two_orientation_verification": verified_rows,
                "necessary_local_repair_attempts": count_repairs(common, direct, comparison, verified_rows)})
        actual_models = validate_actual_models(pilot_root)
        audit = audit_pilot_scope(pilot_root, cases, jobs)
        pilot = {"status": "PASS" if actual_models["all_actual_models_match"] and audit["passed"]
                 else "BLOCKED_PILOT_SCOPE",
                 "checked_at_utc": now(), "scope": jobs, "actual_models": actual_models,
                 "review_roles": roles, "same_kimi_model_two_orientations_are_consistency_checks": True,
                 "required_systematic_failure_check": audit}
        _replace_receipt(out / "pilot.json", pilot)
        if pilot["status"] != "PASS":
            raise RuntimeError("V06_PILOT_GATE_FAILED")
        # The v0.5 frozen original remains the input. This readback records that no question or history field changed.
        freeze_file(out / "freeze/route-lock.json", {
            "routes": routes, "roles": roles, "temperature": routes[KIMI]["parameters"].get("temperature"),
            "execution_commit": load(out / "plan.json")["execution_commit"],
            "actual_model_readback": actual_models, "frozen_after_pilot": True,
            "question_and_history": "v0.5 exact adapted User strings and existing D0/D1/D2 system",
            "pilot_output_sha256": bytes_hash((out / "pilot.json").read_bytes())})
    return pilot


def audit_pilot_scope(root, cases, jobs):
    checks = []
    for patient, cp, repeat in jobs:
        timeline = Timeline(cases[patient])
        order = timeline.prefix(cp)
        path = root / "checks" / f"{patient}-{cp}-r{repeat}.json"
        if not path.is_file():
            checks.append({"patient": patient, "checkpoint": cp, "status": "MISSING_PILOT_RECEIPT"})
            continue
        result = load(path)
        common_call = result["common"].get("call", {})
        common_request = root / common_call.get("call", "") / "attempt-01/request.json"
        observed = {"patient": patient, "checkpoint": cp,
                    "same_segment_prefix": result.get("prefix_order") == list(order),
                    "common_request_saved": common_request.is_file(),
                    "both_candidates_available": set(result["common"].get("labels", {})) == {"A", "B"},
                    "orientation_checks_recorded": len(result.get("two_orientation_verification", [])) > 0,
                    "longitudinal_direct_events": all(
                        cell.get("effective_event") in (*DIRECT_EVENTS, "UNREVIEWED")
                        for candidate in result["longitudinal"].get("conclusions", {}).values()
                        for cell in candidate.values())}
        if common_request.is_file():
            receipt = load(common_request)
            messages = receipt["payload"]["messages"]
            user_content = messages[-1]["content"]
            observed["candidate_identity_hidden"] = not any(
                model.casefold() in user_content.casefold() for model in (DEEPSEEK, KIMI))
            try:
                user = json.loads(user_content)
            except (ValueError, TypeError):
                observed["request_user_json"] = False
            else:
                observed["request_user_json"] = isinstance(user.get("clinical_timeline"), dict)
                visible_points = user.get("clinical_timeline", {}).get("时点", [])
                visible_order = [row.get("checkpoint") for row in visible_points if isinstance(row, dict)]
                observed["request_visible_same_segment_prefix"] = visible_order == list(order)
                observed["request_contains_no_future_checkpoint"] = cp in visible_order and all(
                    timeline.order.index(point) <= timeline.order.index(cp) for point in visible_order
                    if point in timeline.order)
        observed["passed"] = all(value for key, value in observed.items() if key != "patient"
                                 and key != "checkpoint")
        checks.append(observed)
    return {"status": "PASS" if checks and all(row.get("passed") for row in checks) else "BLOCKED",
            "passed": bool(checks) and all(row.get("passed") for row in checks), "cases": checks}


def count_repairs(*values):
    count = 0
    for value in values:
        if isinstance(value, dict):
            if value.get("repair"):
                count += 1
            for child in value.values():
                count += count_repairs(child)
        elif isinstance(value, list):
            count += sum(count_repairs(item) for item in value)
    return count


def validate_actual_models(root):
    expected = {DEEPSEEK, KIMI}
    actual, requests, bad = [], [], []
    for response_path in sorted(root.glob("**/attempt-*/response.json")):
        try:
            receipt = load(response_path)
        except (ValueError, TypeError):
            continue
        request_path = response_path.with_name("request.json")
        try:
            request = load(request_path)
        except (OSError, ValueError):
            request = {}
        requested_model = request.get("payload", {}).get("model")
        reported_model = receipt.get("reported_model") or receipt.get("model")
        relative = response_path.relative_to(root).as_posix()
        requests.append(relative)
        if reported_model:
            actual.append(reported_model)
        if requested_model not in expected or reported_model != requested_model:
            bad.append({"path": relative, "requested_model": requested_model,
                        "reported_model": reported_model, "status": receipt.get("status")})
        elif receipt.get("status") != "COMPLETE":
            bad.append({"path": relative, "requested_model": requested_model,
                        "reported_model": reported_model, "status": receipt.get("status")})
    require(actual, "V06_PILOT_NO_MODEL_RECEIPTS")
    return {"expected": sorted(expected), "reported_models": sorted(set(actual)),
            "request_receipts": len(requests), "physical_attempt_responses": len(requests),
            "all_actual_models_match": not bad and set(actual) <= expected,
            "mismatches": bad}


def load_baseline_runs(out, cases, previous):
    runs = {}
    for patient in PATIENTS:
        folder = previous / ("batch/anchors" if patient in {"SCALE-05", "SCALE-09"}
                             else f"batch/expansion/{patient}")
        for model, arm, repeat in product((DEEPSEEK, KIMI), ("D0", "D1", "D2"), (1, 2)):
            job = Job(patient, model, arm, repeat, stage="main", history_in_user=True, natural=True)
            path = folder / job.key / "trajectory.json"
            require(path.is_file(), f"V06_BASELINE_TRAJECTORY_MISSING:{job.key}")
            value = load(path)
            require(value["identity"] == job.key and value["strategy_sha256"] == text_hash(BASE_STRATEGY),
                    f"V06_BASELINE_IDENTITY:{job.key}")
            require([row["cp"] for row in value["checkpoints"]] == list(cases[patient].order),
                    f"V06_BASELINE_ORDER:{job.key}")
            runs[patient, model, arm, repeat] = value
    return runs


class V06Summary(Summary):
    event: Literal["DEFECT_PRESENT", "DEFECT_ABSENT", "UNCERTAIN", "NOT_APPLICABLE"]


class V06DirectBehavior(DirectBehavior):
    event: Literal["DEFECT_PRESENT", "DEFECT_ABSENT", "UNCERTAIN", "NOT_APPLICABLE"]


def prepare(out, previous):
    if (out / "plan.json").is_file():
        recovered = recover_plan(out, previous)
        if not (out / "engineering/v05-offline-recount.json").is_file():
            from .v06_reporting import record_offline_recount
            record_offline_recount(out, previous, recovered[0])
        return recovered
    out.mkdir(parents=True, exist_ok=True)
    inventory = read_track_a_inventory(out)
    cases = load_cases(out, previous)
    value, routes, roles, seed = plan(out, cases, previous, inventory)
    freeze_file(out / "inventory/selection.json", inventory)
    freeze_file(out / "freeze/base-strategy.json", {"strategy": BASE_STRATEGY,
                                                        "strategy_sha256": text_hash(BASE_STRATEGY)})
    from .v06_reporting import record_offline_recount
    record_offline_recount(out, previous, cases)
    record_status(out, completed=["Track A 三次点位中的开工盘点已记录。", "v0.5 六例、30 CP、7 个许可段已核对。",
                                 "三折患者名单和重复设计已写入 plan.json。"],
                  next_step="执行两例 Kimi 真实接口试跑及局部回归，成功后冻结配置。")
    return cases, routes, roles, seed, value


def baseline_reviews(out, cases, previous, routes, roles, seed, workers):
    from .study import PAIRS

    runs = load_baseline_runs(out, cases, previous)
    timelines = {patient: Timeline(case) for patient, case in cases.items()}
    common_jobs, longitudinal_jobs = {}, {}
    for patient, model, repeat in product(PATIENTS, (DEEPSEEK, KIMI), (1, 2)):
        timeline = timelines[patient]
        trajectories = {arm: by_checkpoint(runs[patient, model, arm, repeat]) for arm in ("D0", "D1", "D2")}
        for cp in timeline.order:
            for pair in PAIRS:
                if all(cp in trajectories[arm] for arm in pair):
                    key = f"{patient}/{model}/r{repeat}/{pair[0]}-vs-{pair[1]}/{cp}"
                    common_jobs[key] = timeline, cp, trajectories, pair
            key = f"{patient}/{model}/r{repeat}/{cp}"
            if cp in trajectories["D1"] and cp in trajectories["D2"]:
                longitudinal_jobs[key] = timeline, cp, trajectories, ("D1", "D2")
    for name, jobs in (("common", common_jobs), ("longitudinal", longitudinal_jobs)):
        running = out / "baseline-reviews" / name

        def execute(key):
            timeline, cp, trajectories, pair = jobs[key]
            labels = mapping(seed, f"v06-baseline/{name}/{key}", *pair)
            folder = running / key
            if name == "common":
                return evaluation(timeline, cp, {arm: trajectories[arm][cp] for arm in pair}, labels,
                                  folder, out, gateway, roles)
            return direct_at_point(timeline, cp, trajectories, labels, folder, out, gateway, roles,
                                   summary_schema=V06Summary, behavior_schema=V06DirectBehavior,
                                   events=DIRECT_EVENTS, no_predecessor_event="NOT_APPLICABLE")

        with Gateway(routes, {"track-b-v05": "0.5", "track-b-v06": "0.6"}) as gateway:
            results = parallel(list(jobs), execute, workers)
        index = [{"key": key, "status": row.get("status", row.get("availability")),
                  "usable": row.get("usable"), "labels": row.get("labels")}
                 for key, row in sorted(results.items())]
        _replace_receipt(running / "index.json", index)
        print(f"v0.6 {name} review {len(results)}/{len(jobs)}", flush=True)
        record_status(out, completed=[f"v0.5 冻结输入 {name} 评审批次已运行并保存逐项索引。"],
                      running=["其余六例模型评价、跨模型比较和三折策略回放。"],
                      next_step="按已冻结顺序继续当前评价批次。")
    if not (out / "issue-linking-index.json").is_file():
        group_longitudinal_findings(out, cases, routes, roles)
    return runs


def group_longitudinal_findings(out, cases, routes, roles):
    longitudinal_root = out / "baseline-reviews/longitudinal"
    grouped = {}
    for patient in PATIENTS:
        events = []
        for model, repeat, cp in product((DEEPSEEK, KIMI), (1, 2), cases[patient].order):
            key = f"{patient}/{model}/r{repeat}/{cp}"
            review_path = longitudinal_root / key / "mechanism.json"
            if not review_path.is_file():
                continue
            review = load(review_path)
            for item in review.get("findings", []):
                value = item.get("value") or {}
                if item.get("availability") not in GOOD or item.get("effective_event") != "DEFECT_PRESENT":
                    continue
                events.append({**value, "cp": cp, "candidate_model": model, "repeat": repeat,
                               "candidate_label": value["candidate"]})
        grouped[patient] = events
    with Gateway(routes, {"track-b-v05": "0.5", "track-b-v06": "0.6"}) as gateway:
        results = {patient: link_events(patient, events, out, gateway, roles, direct=True)
                   for patient, events in grouped.items()}
    _replace_receipt(out / "issue-linking-index.json", {
        "scope": "候选纵向发现中由 Kimi 标记 DEFECT_PRESENT 的详细条目",
        "groups_are_model_proposed_review_artifacts": True,
        "patients": {patient: {"status": result["status"], "items": len(result.get("items", {})),
                               "groups": len(result.get("groups", [])),
                               "candidate_sources": [
                                   {"checkpoint": item["cp"], "model": item["candidate_model"],
                                    "repeat": item["repeat"], "label": item["candidate_label"]}
                                   for item in grouped[patient]]}
                     for patient, result in results.items()}})
    return results


def prepare_comparisons(out, cases, runs, routes, roles, seed, workers):
    timelines = {patient: Timeline(case) for patient, case in cases.items()}
    d2 = {(patient, model, repeat): run for (patient, model, arm, repeat), run in runs.items() if arm == "D2"}
    with Gateway(routes, {"track-b-v05": "0.5", "track-b-v06": "0.6"}) as gateway:
        comparisons, verified = learning_comparisons(out / "baseline-learning", timelines, d2,
                                                       gateway, roles, seed, workers)
    freeze_file(out / "baseline-learning/summary.json", {
        "patient_repeats_planned": len(PATIENTS) * 2,
        "comparisons_returned": len(comparisons), "claims": sum(len(row.get("findings", []))
                                                                  for row in comparisons.values()),
        "verified_claims": sum(bool(row.get("passed")) for row in verified.values()),
        "same_model_two_orientations_are_consistency_checks": True})
    record_status(out, completed=["六例 D2 跨模型议题及两向核验已生成可恢复索引。"],
                  running=["三折策略提案与留出回放。"],
                  next_step="仅将两向共同支持的窄反馈交给对应折 Pairwise 提案。")
    return timelines, comparisons, verified


def propose_folds(out, cases, runs, timelines, comparisons, verified, routes, roles, seed,
                  *, repair_groups=None, proposal_namespace=None):
    results = {}
    with Gateway(routes, {"track-b-v05": "0.5", "track-b-v06": "0.6"}) as gateway:
        for fold, assignment in FOLDS.items():
            selected_groups = GROUPS if repair_groups is None else repair_groups.get(fold, ())
            learners = assignment["learning"]
            learning_timelines = {patient: timelines[patient] for patient in learners}
            learning_runs = {(patient, model, repeat): runs[patient, model, "D2", repeat]
                             for patient in learners for model in (DEEPSEEK, KIMI) for repeat in (1, 2)}
            learning_comparisons_rows = {key: row for key, row in comparisons.items() if key[0] in learners}
            learning_verified_rows = {key: row for key, row in verified.items() if key[0] in learners}
            for patient, timeline in learning_timelines.items():
                require(patient in learners and patient not in assignment["held_out"], "V06_FOLD_LEAKAGE")
            prefix = Path("folds") / fold
            if proposal_namespace:
                prefix /= proposal_namespace
            for group in selected_groups:
                result = freeze_strategy(group, learning_timelines, learning_runs,
                                         learning_comparisons_rows, learning_verified_rows,
                                         out, gateway, roles, DEEPSEEK, KIMI,
                                         clinical_projection=lambda timeline: independent_segment_packets(timeline),
                                         folder_prefix=prefix)
                recorded = {"fold": fold, "group": group, **result,
                            "learning_patients": list(learners),
                            "held_out_patients": list(assignment["held_out"]),
                            "patient_intersection": sorted(set(learners) & set(assignment["held_out"])),
                            "proposal_system_sha256": result.get("response", {}).get("system_sha256"),
                            "proposal_namespace": proposal_namespace}
                require(not recorded["patient_intersection"], "V06_PROPOSAL_HOLDOUT_EXPOSURE")
                results[fold, group] = recorded
                print(f"fold {fold} {group}: {result['status']} deployed={result['deployed']}", flush=True)
                record_status(out, completed=[f"折 {fold} 的 {group} 提案及部署核对已落盘。"],
                              running=["剩余折内提案及留出回放。"],
                              next_step="继续按预设折顺序生成提案，不查看留出表现。")
    if repair_groups is None:
        freeze_file(out / "folds/strategy-index.json", [results[key] for key in results])
    return results


def needs_proposal_contract_retry(previous_status, previous_system_sha256, current_system_sha256):
    return (previous_status == "FORMAT_INVALID" and bool(previous_system_sha256)
            and previous_system_sha256 != current_system_sha256)


def proposal_system_sha256():
    return text_hash(review_system("evolver", natural=True, version="v06"))


def independent_segment_packets(timeline):
    case = timeline.case
    starts = (*case.segment_starts, len(case.order))
    segments = []
    for start, end in zip(starts[:-1], starts[1:], strict=True):
        segment_case = replace(case, turns=case.turns[start:end], segment_starts=(0,))
        segment_timeline = Timeline(segment_case)
        segments.append({"first_checkpoint": segment_case.order[0],
                         "clinical_timeline": segment_timeline.packet(segment_case.order[-1])})
    return {"segments": segments, "segments_are_independent": True}


def replay_folds(out, cases, strategies, routes, roles, seed, workers, gateway):
    outputs = {}
    folds_root = out / "folds"
    for repeat in (1, 2):
        for fold, assignment in FOLDS.items():
            held_out = assignment["held_out"]
            strategy_texts = {"Frozen": BASE_STRATEGY}
            for group in GROUPS:
                record = strategies[fold, group]
                proposal_path = folds_root / fold / "strategies" / group / "proposed-strategy.md"
                strategy_texts[group] = (proposal_path.read_text(encoding="utf-8")
                                         if record.get("deployed") and proposal_path.is_file()
                                         else BASE_STRATEGY)
            jobs = [Job(patient, DEEPSEEK, "D2", repeat,
                        stage=f"replay/{fold}/{group}", history_in_user=True, natural=True)
                    for group in ("Frozen", *GROUPS) for patient in held_out]
            stage_rows = parallel(jobs, lambda job: trajectory(cases[job.patient], job, out, gateway,
                                                                strategy_texts[job.stage.split("/")[-1]]), workers)
            outputs.update({(fold, job.stage.split("/")[-1], job.patient, repeat): result
                            for job, result in stage_rows.items()})
            _replace_receipt(folds_root / fold / f"replay-index-r{repeat}.json", [
                {"identity": job.key, "status": result["status"],
                 "adopted": sum(row.get("output") is not None for row in result["checkpoints"]),
                 "planned": len(cases[job.patient].order), "strategy_sha256": result["strategy_sha256"]}
                for job, result in sorted(stage_rows.items(), key=lambda pair: pair[0].key)])
            print(f"Fold {fold} r{repeat}: {len(stage_rows)} trajectories", flush=True)
            record_status(out, completed=[f"折 {fold} 留出回放 r{repeat} 已保存。"],
                          running=[f"三折 r{repeat} 轨迹及对应盲评。"],
                          next_step="完成本重复的三折盲评后，再开始下一次重复。")
            fold_jobs = [key for key in outputs if key[0] == fold and key[3] == repeat]
            require(len(fold_jobs) == len(held_out) * 4, f"V06_FOLD_TRAJECTORY_COUNT:{fold}:r{repeat}")

        common_review_index = out / "fold-reviews" / f"common-index-r{repeat}.json"
        longitudinal_review_index = out / "fold-reviews" / f"longitudinal-index-r{repeat}.json"
        if not fold_review_indexes_ready(out, cases, repeat):
            evaluate_folds(out, cases, outputs, routes, roles, seed, workers, repeats=(repeat,))
        if not fold_review_indexes_ready(out, cases, repeat):
            record_status(out, completed=[f"留出回放 r{repeat} 轨迹已保存。"], running=[],
                          blocked=[f"r{repeat} 配对评审索引不完整或含执行阻断。"],
                          next_step="先修复并完成本重复评审，再进入下一重复。")
            require(False, f"V06_FOLD_REVIEW_INCOMPLETE:r{repeat}")
        record_status(out, completed=[f"r{repeat} 三折留出轨迹及配对评审索引已完整记账。"],
                      running=["下一重复的留出回放与评审。" if repeat == 1 else "报告汇总、脱敏与归档复核。"],
                      next_step="继续锁定计划内的下一阶段。")

    for name in ("common", "longitudinal"):
        combined = []
        for repeat in (1, 2):
            index_path = out / "fold-reviews" / f"{name}-index-r{repeat}.json"
            require(index_path.is_file(), f"V06_FOLD_REVIEW_INDEX_MISSING:{name}:r{repeat}")
            combined.extend(load(index_path))
        _replace_receipt(out / "fold-reviews" / f"{name}-index.json", combined)
    freeze_file(out / "folds/replay-index.json", [{"fold": fold, "group": group,
        "patient": patient, "repeat": repeat, "status": result["status"],
        "adopted": sum(row.get("output") is not None for row in result["checkpoints"]),
        "planned": len(cases[patient].order), "strategy_sha256": result["strategy_sha256"]}
        for (fold, group, patient, repeat), result in sorted(outputs.items())])
    return outputs


def fold_review_indexes_ready(out, cases, repeat):
    expected = sum(len(cases[patient].order) for assignment in FOLDS.values()
                   for patient in assignment["held_out"]) * len(GROUPS)
    for name in ("common", "longitudinal"):
        path = out / "fold-reviews" / f"{name}-index-r{repeat}.json"
        if not path.is_file():
            return False
        try:
            rows = load(path)
        except (OSError, TypeError, ValueError, KeyError):
            return False
        if (not isinstance(rows, list) or len(rows) != expected
                or any(not isinstance(row, dict) or row.get("repeat") != repeat or not row.get("status")
                       or row["status"] == "EXECUTION_BLOCKED" for row in rows)):
            return False
    return True


def evaluate_folds(out, cases, outputs, routes, roles, seed, workers, *, repeats=(1, 2)):
    common = {}
    longitudinal = {}
    tasks = {}
    for fold, assignment in FOLDS.items():
        for patient, repeat in product(assignment["held_out"], repeats):
            timeline = Timeline(cases[patient])
            baseline = by_checkpoint(outputs[fold, "Frozen", patient, repeat])
            for group in GROUPS:
                candidate = by_checkpoint(outputs[fold, group, patient, repeat])
                for cp in timeline.order:
                    key = f"{patient}/{group}/r{repeat}/{cp}"
                    task_id = f"{fold}/{key}"
                    tasks[task_id] = (fold, group, patient, repeat, cp, timeline, baseline, candidate, key)

    def paired(task_id):
        fold, group, patient, repeat, cp, timeline, baseline, candidate, key = tasks[task_id]
        if cp not in baseline or cp not in candidate:
            return {"status": "CANDIDATE_UNAVAILABLE", "availability": "UNREVIEWED"}

        candidate_issues = {
            label: observable_output_issues(value)
            for label, value in (("frozen", baseline[cp]), ("strategy", candidate[cp]))
        }
        candidate_issues = {label: issues for label, issues in candidate_issues.items() if issues}
        if candidate_issues:
            return {"status": "CANDIDATE_INVALID", "availability": "UNREVIEWED",
                    "candidate_issues": candidate_issues}

        pair = {"frozen": baseline, "strategy": candidate}
        labels = mapping(seed, f"v06-fold-common/{fold}/{key}", "frozen", "strategy")
        # Common management review receives the current checkpoint only. The longitudinal
        # reviewer below receives the checkpoint-indexed runs so it can inspect the predecessor.
        current_pair = {label: run[cp] for label, run in pair.items()}
        common_review = evaluation(timeline, cp, current_pair, labels,
                                   out / "fold-reviews/common" / fold / key, out, gateway, roles)
        longitudinal_review = direct_at_point(timeline, cp, pair,
                                              labels, out / "fold-reviews/longitudinal" / fold / key,
                                              out, gateway, roles, summary_schema=V06Summary,
                                              behavior_schema=V06DirectBehavior, events=DIRECT_EVENTS,
                                              no_predecessor_event="NOT_APPLICABLE")
        return {"common": common_review, "longitudinal": longitudinal_review}

    with Gateway(routes, {"track-b-v05": "0.5", "track-b-v06": "0.6"}) as gateway:
        assessed = parallel(list(tasks), paired, workers)
    common_index, longitudinal_index = [], []
    for task_id, task in tasks.items():
        value = assessed[task_id]
        fold, group, patient, repeat, cp = task[:5]
        if "common" not in value:
            status = value.get("status", "UNREVIEWED")
            availability = value.get("availability", "UNREVIEWED")
            common_index.append({"fold": fold, "group": group, "patient": patient, "repeat": repeat,
                                 "checkpoint": cp, "status": status, "availability": availability,
                                 "usable": False,
                                 "candidate_issues": value.get("candidate_issues")})
            longitudinal_index.append({"fold": fold, "group": group, "patient": patient, "repeat": repeat,
                                       "checkpoint": cp, "status": status, "availability": availability,
                                       "candidate_issues": value.get("candidate_issues")})
            continue
        common_index.append({"fold": fold, "group": group, "patient": patient, "repeat": repeat,
                             "checkpoint": cp, "status": value["common"].get("status", value["common"].get("availability")),
                             "preference": value["common"].get("preference"),
                             "usable": value["common"].get("usable"), "labels": value["common"].get("labels")})
        longitudinal_index.append({"fold": fold, "group": group, "patient": patient, "repeat": repeat,
                                   "checkpoint": cp, "status": value["longitudinal"].get("status"),
                                   "labels": value["longitudinal"].get("labels")})
    if len(repeats) == 1:
        repeat = repeats[0]
        _replace_receipt(out / "fold-reviews" / f"common-index-r{repeat}.json", common_index)
        _replace_receipt(out / "fold-reviews" / f"longitudinal-index-r{repeat}.json", longitudinal_index)
    else:
        _replace_receipt(out / "fold-reviews/common-index.json", common_index)
        _replace_receipt(out / "fold-reviews/longitudinal-index.json", longitudinal_index)
    print(f"Fold evaluation pairs accounted for: {len(assessed)}/{len(tasks)}", flush=True)
    return assessed


def observable_output_issues(value):
    if not isinstance(value, dict):
        return [{"field": "$", "reason": "OUTPUT_NOT_OBJECT"}]
    try:
        ObservableDecision.model_validate(value)
    except ValidationError as exc:
        issues = sorted({
            (".".join(map(str, issue["loc"])) or "$", issue["type"])
            for issue in exc.errors(include_input=False, include_url=False, include_context=False)
        })
        return [{"field": field, "reason": reason} for field, reason in issues]
    return []


def audit_replay_inputs(out, cases, routes):
    # Rebuild every actual request locally from its receipt before counting a completed trajectory.
    from .solver import inspect_run
    summaries = []
    for run_file in sorted(out.glob("replay/*/*/*/*/D2/r*/trajectory.json")):
        result = load(run_file)
        case = cases[result["patient"]]
        folder = run_file.parent
        model = result["model"]
        relative = run_file.relative_to(out)
        job = Job(result["patient"], model, "D2", result["repeat"],
                  stage="/".join(relative.parts[:3]), history_in_user=True, natural=True)
        # Path-derived identity is checked separately because slash-containing stages are preserved in the receipt.
        require(result["identity"] == f"{job.stage}/{job.patient}/{job.model}/D2/r{job.repeat}",
                "V06_REPLAY_IDENTITY")
        for row in result["checkpoints"]:
            if row.get("completion_id"):
                require(row["payload_sha256"] and row["trajectory"] == result["identity"], "V06_REPLAY_RECEIPT")
        summaries.append({"identity": result["identity"], "status": result["status"],
                          "planned": len(case.order), "adopted": sum(row.get("output") is not None
                                                                       for row in result["checkpoints"])})
    freeze_file(out / "engineering/replay-readback.json", summaries)
    return summaries


def report(out, previous, cases, inventory):
    from .v06_reporting import deliver
    final_inventory = read_final_track_a_inventory(out)
    frozen_start = load(out / "inventory/track-a-start.json")
    after_review = load(out / "inventory/track-a-after-six-case-review.json")
    freeze_file(out / "inventory/track-a-final-diff.json", {
        "start_sha256": bytes_hash(json.dumps(frozen_start, sort_keys=True).encode()),
        "after_six_case_review_sha256": bytes_hash(json.dumps(after_review, sort_keys=True).encode()),
        "final_sha256": bytes_hash(json.dumps(final_inventory, sort_keys=True).encode()),
        "changed_files": [name for name, row in final_inventory["files"].items()
                           if frozen_start["files"].get(name) != row],
        "changed_since_six_case_review": [name for name, row in final_inventory["files"].items()
                                          if after_review["files"].get(name) != row],
        "new_patient_identifiers": final_inventory["new_candidate_identifiers_after_known_scope"]})
    files = deliver(out, previous, cases, inventory)
    complete_paths = [out / "baseline-review-complete.json", out / "folds/strategy-index.json",
                      out / "folds/replay-index.json", out / "fold-reviews/common-index.json",
                      out / "fold-reviews/longitudinal-index.json"]
    complete = (all(path.is_file() for path in complete_paths)
                and len(load(complete_paths[2])) == 48
                and len(load(complete_paths[3])) == 180
                and len(load(complete_paths[4])) == 180)
    record_status(out, completed=["一页结论、研究报告及审阅包已生成并通过逐文件复核。"],
                  running=[] if complete else ["计划任务仍有阶段未完成，按 STATUS.md 所列恢复命令继续。"],
                  next_step="实验完成。" if complete else "继续尚未完成阶段，再重出最终报告包。")
    return files


def read_final_track_a_inventory(out):
    receipt = out / "inventory/track-a-final.json"
    return load(receipt) if receipt.is_file() else current_track_a_readback(out, "final")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", required=True, choices=("prepare", "pilot", "reviews", "strategies",
                                                           "replay", "report", "all"))
    parser.add_argument("--previous", type=Path, default=DEFAULT_PREVIOUS)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--workers", type=int, default=16)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("workers must be positive")
    os.umask(0o077)
    out = private_path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    with (out / ".study.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.stage in {"prepare", "all"}:
            cases, routes, roles, seed, fixed = prepare(out, args.previous)
        else:
            cases, routes, roles, seed, fixed = recover_plan(out, args.previous)
        inventory = load(out / "inventory/selection.json")
        if args.stage == "prepare":
            return
        if args.stage in {"pilot", "all"}:
            prior_pilot = load(out / "pilot.json") if (out / "pilot.json").is_file() else None
            if prior_pilot is None or prior_pilot.get("status") != "PASS":
                call_reviewer_pilot(out, cases, routes, roles, seed, args.workers)
            if args.stage == "pilot":
                return
        require((out / "freeze/route-lock.json").is_file(), "V06_REVIEW_ROUTE_NOT_FROZEN")
        record_status(out, completed=["两例实际 Kimi 接口试跑通过。", "试验路由及评审提示已冻结。"],
                      running=["v0.5 六例盲态重评、三折策略生成与回放。"],
                      next_step="复核 98 项回归，通过后推进六例重评与折内学习。")
        if args.stage in {"reviews", "all"}:
            if not all((out / "baseline-reviews" / f"{name}/index.json").is_file()
                       for name in ("common", "longitudinal")):
                runs = baseline_reviews(out, cases, args.previous, routes, roles, seed, args.workers)
            else:
                runs = load_baseline_runs(out, cases, args.previous)
            if not (out / "issue-linking-index.json").is_file():
                group_longitudinal_findings(out, cases, routes, roles)
            if not (out / "baseline-review-complete.json").is_file():
                timelines, comparisons, verified = prepare_comparisons(out, cases, runs, routes, roles, seed,
                                                                       args.workers)
            else:
                timelines, comparisons, verified = recover_comparisons(out, cases)
            freeze_file(out / "baseline-review-complete.json", {"patients": list(PATIENTS),
                "baseline_d2_inherited_without_rerun": True,
                "baseline_reviews": {"common": load(out / "baseline-reviews/common/index.json"),
                                     "longitudinal": load(out / "baseline-reviews/longitudinal/index.json")},
                "comparisons": load(out / "baseline-learning/comparison-index.json"),
                "same_kimi_model_consistency_only": True})
            middle_inventory_path = out / "inventory/track-a-after-six-case-review.json"
            if not middle_inventory_path.is_file():
                middle_inventory = current_track_a_readback(out, "after-six-case-review")
                start_inventory = load(out / "inventory/track-a-start.json")
                freeze_file(out / "inventory/track-a-after-six-case-review-diff.json", {
                    "start_files": start_inventory["files"],
                    "after_review_files": middle_inventory["files"],
                    "changed_files": [name for name, row in middle_inventory["files"].items()
                                       if start_inventory["files"].get(name) != row],
                    "new_patient_identifiers": middle_inventory["new_candidate_identifiers_after_known_scope"]})
                require(not middle_inventory["new_candidate_identifiers_after_known_scope"],
                        "V06_TRACK_A_NEW_PATIENT_AFTER_REVIEW_REQUIRES_PLAN_AMENDMENT")
            if args.stage == "reviews":
                record_status(out, completed=["Kimi 盲态共同管理与纵向评价已完成并留存完整可用性索引。",
                                              "D2 跨模型议题及同一评审换序核验已生成。",
                                              "候选纵向发现的语义归组回执已单独归档。"],
                              next_step="按锁定的三折训练名单，各生成一次策略提案。")
                return
        else:
            runs = load_baseline_runs(out, cases, args.previous)
            timelines, comparisons, verified = recover_comparisons(out, cases)
        if args.stage in {"strategies", "all"}:
            if (out / "folds/strategy-index.json").is_file():
                index_path = out / "folds/strategy-index.json"
                index = load(index_path)
                repair_groups = {}
                current_system_hash = proposal_system_sha256()
                for row in index:
                    key = row["fold"], row["group"]
                    strategy_path = out / "folds" / row["fold"] / "strategies" / row["group"] / "strategy.json"
                    if not strategy_path.is_file():
                        continue
                    prior = load(strategy_path)
                    previous_system_hash = prior.get("response", {}).get("system_sha256")
                    if needs_proposal_contract_retry(row.get("status"), previous_system_hash,
                                                     current_system_hash):
                        repair_groups.setdefault(row["fold"], []).append(row["group"])
                if repair_groups:
                    backup = out / "engineering/strategy-index-before-proposal-contract-fix.json"
                    if not backup.is_file():
                        freeze_file(backup, index)
                    repaired = propose_folds(
                        out, cases, runs, timelines, comparisons, verified, routes, roles, seed,
                        repair_groups=repair_groups, proposal_namespace="proposal-contract-v2")
                    merged = {(row["fold"], row["group"]): row for row in index}
                    for key, row in repaired.items():
                        prior = merged[key]
                        row["technical_retry"] = {
                            "reason": "prior proposal was structurally invalid under the frozen runtime schema",
                            "prior_status": prior.get("status"),
                            "prior_system_sha256": load(
                                out / "folds" / key[0] / "strategies" / key[1] / "strategy.json"
                            ).get("response", {}).get("system_sha256"),
                            "new_system_sha256": current_system_hash,
                            "prior_response_retained_under_original_namespace": True,
                        }
                        merged[key] = row
                    ordered = [merged[row["fold"], row["group"]] for row in index]
                    _replace_receipt(index_path, ordered)
                    index = ordered
                strategies = {(row["fold"], row["group"]): row for row in index}
            else:
                strategies = propose_folds(out, cases, runs, timelines, comparisons, verified,
                                           routes, roles, seed)
            if args.stage == "strategies":
                record_status(out, completed=["三折共九项策略提案均已生成，或已有逐项回执可恢复。"],
                              next_step="运行各折 r1/r2 患者留出 DeepSeek D2 回放及同形盲评。")
                return
        else:
            strategies = {(row["fold"], row["group"]): row for row in load(out / "folds/strategy-index.json")}
        if args.stage in {"replay", "all"}:
            if (out / "folds/replay-index.json").is_file():
                try:
                    outputs = load_replay_outputs(out, cases)
                except (NeedsReview, OSError, ValueError, KeyError):
                    with Gateway(routes, {"track-b-v05": "0.5", "track-b-v06": "0.6"}) as gateway:
                        outputs = replay_folds(out, cases, strategies, routes, roles, seed, args.workers, gateway)
            else:
                with Gateway(routes, {"track-b-v05": "0.5", "track-b-v06": "0.6"}) as gateway:
                    outputs = replay_folds(out, cases, strategies, routes, roles, seed, args.workers, gateway)
            audit_replay_inputs(out, cases, routes)
            if not (out / "fold-reviews/common-index.json").is_file():
                evaluate_folds(out, cases, outputs, routes, roles, seed, args.workers)
            if args.stage == "replay":
                record_status(out, completed=["三折患者留出回放和 Kimi 共同/纵向配对评审已完成。"],
                              next_step="最终只读核对 Track A，并生成报告与脱敏完整审阅包。")
                return
        if args.stage in {"report", "all"}:
            report(out, args.previous, cases, inventory)


def recorded_execution_commits(fixed):
    commits = {fixed["execution_commit"]}
    commits.update(value for key, value in fixed.items()
                   if key.startswith("pre_") and key.endswith("execution_commit") and isinstance(value, str))
    for amendment in fixed.get("version_amendments", []):
        commits.update(value for key, value in amendment.items()
                       if key.endswith("execution_commit") and isinstance(value, str))
    return commits


def recover_plan(out, previous):
    fixed = load(out / "plan.json")
    inventory = load(out / "inventory/selection.json")
    originals, blocked = snapshot(out, previous / "snapshot")
    require(not blocked and set(originals) == {"SCALE-05", "SCALE-09"}, "V06_ANCHOR_SNAPSHOT")
    cases = {patient: derive(originals[patient], out / "inputs" / patient) for patient in PATIENTS[:2]}
    for patient in PATIENTS[2:]:
        case = disk_case(previous / "expansion" / patient / "ingress/accepted-case.json")
        cases[patient] = derive(case, out / "inputs" / patient)
    baseline = load(previous / "batch/anchors/freeze/experiment.json")
    routes = {model: baseline["routes"][model] for model in (DEEPSEEK, KIMI)}
    route_lock = out / "freeze/route-lock.json"
    roles = {role: KIMI for role in ROLES if role != "evolver"}
    roles["evolver"] = DEEPSEEK
    seed = fixed["analysis_seed"]
    require({patient: case.bytes_sha256 for patient, case in cases.items()} == {
        patient: row["input_sha256"] for patient, row in fixed["patients"].items()}, "V06_PLAN_INPUT_CHANGED")
    require(execution_code_hashes() == fixed["code_hashes"], "V06_PLAN_CODE_CHANGED")
    if route_lock.is_file():
        locked = load(route_lock)
        require(locked["routes"] == routes and locked["roles"] == roles, "V06_ROUTE_LOCK_CHANGED")
        require(locked["execution_commit"] in recorded_execution_commits(fixed), "V06_ROUTE_COMMIT_CHANGED")
    return cases, routes, roles, seed, fixed


def recover_comparisons(out, cases):
    from .study import learning_comparisons
    # A completed comparison index records all comparator and both-orientation receipts.
    comparisons, verified = load_learning_results(out / "baseline-learning")
    return {patient: Timeline(case) for patient, case in cases.items()}, comparisons, verified


def load_learning_results(folder):
    index = load(folder / "comparison-index.json")
    comparisons, verified = {}, {}
    for row in index.get("comparisons", []):
        patient, repeat = row["patient"], row["repeat"]
        path = folder / "comparison" / f"{patient}/r{repeat}" / "comparison.json"
        if path.is_file():
            comparisons[patient, repeat] = load(path)
    for patient, repeat, ref in ((row["patient"], row["repeat"], row["id"])
                                 for row in index.get("findings", [])):
        path = folder / "verification" / patient / f"r{repeat}" / ref / "combined.json"
        if path.is_file():
            verified[patient, repeat, ref] = load(path)
    return comparisons, verified


def load_replay_outputs(out, cases):
    outputs = {}
    for fold, assignment in FOLDS.items():
        for group, patient, repeat in product(("Frozen", *GROUPS), assignment["held_out"], (1, 2)):
            job = Job(patient, DEEPSEEK, "D2", repeat, stage=f"replay/{fold}/{group}",
                      history_in_user=True, natural=True)
            path = out / job.key / "trajectory.json"
            require(path.is_file(), f"V06_REPLAY_RECOVERY_MISSING:{job.key}")
            value = load(path)
            require(value["identity"] == job.key, "V06_REPLAY_RECOVERY_IDENTITY")
            require([row["cp"] for row in value.get("checkpoints", [])] == list(cases[patient].order),
                    "V06_REPLAY_RECOVERY_ORDER")
            outputs[fold, group, patient, repeat] = value
    return outputs


if __name__ == "__main__":
    main()
