"""Repair the two Track B v0.6 replay/reporting contracts in a new output root.

The v0.6 private output is an immutable source run. This module reads the
proposal namespace recorded in the frozen strategy index, verifies the
approved strategy bytes before dispatch, and reruns only B/C Contrast and
Pairwise against the source Frozen trajectories.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from datetime import UTC, date, datetime
import fcntl
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import shutil
from typing import Any

from pancreatic_agent.episode_construction.runtime import digest
from pancreatic_agent.sequential.contracts import parse_json_bytes

from .natural_decision_probe.runner import _checked_attempt, _replace_receipt, now, private_path
from .pairwise_evolution_pilot.comparison import mapping
from .pairwise_evolution_pilot.execution import Gateway
from .track_b_observable.contracts import BASE_STRATEGY, GUIDELINES, solver_system
from .track_b_observable.evidence import Timeline
from .track_b_observable.inputs import load, require, text_hash
from .track_b_observable.mechanism import direct_at_point
from .track_b_observable.review import evaluation
from .track_b_observable.solver import Job, inspect_run, messages_for, trajectory
from .track_b_observable.v06 import (
    DEEPSEEK,
    DIRECT_EVENTS,
    FOLDS,
    KIMI,
    V06DirectBehavior,
    V06Summary,
    observable_output_issues,
    recover_plan,
)


REPAIR_VERSION = "track-b-v0.6.3-repair"
REPAIRED_FOLDS = ("B", "C")
REPAIRED_GROUPS = ("Contrast", "Pairwise")
REVIEW_PROMPTS = {"track-b-v05": "0.5", "track-b-v06": "0.6"}
PREF_VALUES = {"A_BETTER", "B_BETTER", "NO_MATERIAL_DIFFERENCE", "BOTH_DEFICIENT", "INDETERMINATE"}
VALID_REVIEWS = {"INITIAL_VALID", "ROLE_REPAIRED", "COMPLETE"}
FOLD_KEY = ("fold", "group", "patient", "checkpoint")
STRATEGY_HEADER = "\n## Decision Strategy\n\n"
GUIDELINE_SUFFIX = "\n## Guideline Context\n\n" + GUIDELINES
FINDING_NAMES = {
    "PREMATURE_ADVANCE": "过早推进",
    "UNNECESSARY_WAIT": "不必要等待",
    "UNNECESSARY_ESCALATION": "不必要升级检查或行动",
    "FAILURE_TO_REVISE": "未能依据新证据修订",
}


def bytes_hash(data: bytes) -> str:
    return sha256(data).hexdigest()


def copy_readonly_inputs(source: Path, output: Path) -> None:
    """Copy only the immutable plan inputs needed by the independent run."""

    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    for relative in ("plan.json", "inventory/selection.json", "freeze/route-lock.json"):
        destination = output / relative
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if destination.exists():
            require(destination.read_bytes() == (source / relative).read_bytes(), "REPAIR_PLAN_INPUT_CHANGED")
        else:
            shutil.copy2(source / relative, destination)
    if not (output / "snapshot").exists():
        shutil.copytree(source / "snapshot", output / "snapshot")


def file_manifest(root: Path) -> tuple[list[str], int]:
    rows, total_bytes = [], 0
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(root).as_posix()
        with path.open("rb") as stream:
            rows.append(f"{file_digest(stream, 'sha256').hexdigest()}  {relative}\n")
        total_bytes += path.stat().st_size
    return rows, total_bytes


def write_artifact_manifest(root: Path) -> dict[str, Any]:
    target = root / "Track-B-v0.6.3-SHA256SUMS.txt"
    rows, total_bytes = [], 0
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink() or path == target:
            continue
        with path.open("rb") as stream:
            checksum = file_digest(stream, "sha256").hexdigest()
        relative = path.relative_to(root).as_posix()
        rows.append(f"{checksum}  {relative}\n")
        total_bytes += path.stat().st_size
    content = "".join(rows).encode("utf-8")
    target.write_bytes(content)
    return {"manifest": target.name, "sha256": bytes_hash(content),
            "file_count": len(rows), "total_bytes": total_bytes}


def preserve_source_readback(source: Path, output: Path) -> dict[str, Any]:
    """Record a full source-tree digest before any repaired request is sent."""

    rows, total_bytes = file_manifest(source)
    manifest_path = output / "source-v0.6-files.sha256"
    manifest_path.write_text("".join(rows), encoding="utf-8")
    package = source / "Track-B-v0.6-full-review.zip"
    readback = {
        "repair_version": REPAIR_VERSION,
        "source_root": str(source),
        "source_file_count": len(rows),
        "source_total_bytes": total_bytes,
        "source_tree_manifest": manifest_path.name,
        "archived_package": package.name,
        "archived_package_sha256": bytes_hash(package.read_bytes()),
        "strategy_index_sha256": bytes_hash((source / "folds/strategy-index.json").read_bytes()),
        "source_status_sha256": bytes_hash((source / "STATUS.md").read_bytes()),
        "captured_at_utc": now(),
    }
    _replace_receipt(output / "source-v0.6-readback.json", readback)
    return readback


def verify_source_unchanged(source: Path, output: Path, before: dict[str, Any]) -> dict[str, Any]:
    rows, total_bytes = file_manifest(source)
    current_manifest = output / "source-v0.6-files-after.sha256"
    current_manifest.write_text("".join(rows), encoding="utf-8")
    with (source / before["archived_package"]).open("rb") as stream:
        package_hash = file_digest(stream, "sha256").hexdigest()
    result = {
        "source_file_count_before": before["source_file_count"],
        "source_file_count_after": len(rows),
        "source_total_bytes_before": before["source_total_bytes"],
        "source_total_bytes_after": total_bytes,
        "archived_package_sha256": package_hash,
        "source_tree_unchanged": (
            len(rows) == before["source_file_count"]
            and total_bytes == before["source_total_bytes"]
            and bytes_hash((output / "source-v0.6-files.sha256").read_bytes())
            == bytes_hash(current_manifest.read_bytes())
            and package_hash == before["archived_package_sha256"]
        ),
        "checked_at_utc": now(),
    }
    _replace_receipt(output / "source-v0.6-readback-after.json", result)
    require(result["source_tree_unchanged"], "SOURCE_V06_CHANGED_DURING_REPAIR")
    return result


def _strategy_folder(source: Path, row: dict[str, Any]) -> Path:
    namespace = row.get("proposal_namespace")
    folder = source / "folds" / row["fold"]
    if namespace is not None:
        if not isinstance(namespace, str) or not namespace or Path(namespace).name != namespace or namespace in {".", ".."}:
            raise ValueError("PROPOSAL_NAMESPACE_INVALID")
        folder /= namespace
    return folder / "strategies" / row["group"]


def resolve_strategy(source: Path, row: dict[str, Any], case) -> dict[str, Any]:
    """Resolve a proposal by its recorded namespace and fail closed on drift."""

    record: dict[str, Any] = {
        "fold": row["fold"],
        "group": row["group"],
        "deployed": bool(row.get("deployed")),
        "proposal_namespace": row.get("proposal_namespace"),
        "expected_strategy_sha256": row.get("strategy_sha256"),
        "status": "NOT_DEPLOYED",
        "failure_reason": None,
    }

    if not row.get("deployed"):
        record.update({"status": "NOT_DEPLOYED", "strategy_sha256": text_hash(BASE_STRATEGY),
                       "strategy_text": BASE_STRATEGY})
        return record

    try:
        folder = _strategy_folder(source, row)
    except ValueError:
        record.update(status="EXECUTION_FAILED", failure_reason=["PROPOSAL_NAMESPACE_INVALID"])
        return record
    strategy_path = folder / "proposed-strategy.md"
    receipt_path = folder / "strategy.json"
    record.update(strategy_path=str(strategy_path), strategy_json_path=str(receipt_path))
    failures = []
    if not strategy_path.is_file():
        failures.append("APPROVED_STRATEGY_FILE_MISSING")
    if not receipt_path.is_file():
        failures.append("APPROVED_STRATEGY_RECEIPT_MISSING")
    if failures:
        record.update(status="EXECUTION_FAILED", failure_reason=failures)
        return record

    try:
        strategy_bytes = strategy_path.read_bytes()
        receipt = load(receipt_path)
        strategy = strategy_bytes.decode("utf-8")
    except (OSError, ValueError) as exc:
        record.update(status="EXECUTION_FAILED", failure_reason=[f"APPROVED_STRATEGY_UNREADABLE:{type(exc).__name__}"])
        return record
    actual_hash = bytes_hash(strategy_bytes)
    if actual_hash != row.get("strategy_sha256"):
        failures.append("PROPOSAL_INDEX_STRATEGY_SHA256_MISMATCH")
    if not isinstance(receipt, dict) or receipt.get("strategy_sha256") != actual_hash:
        failures.append("STRATEGY_RECEIPT_SHA256_MISMATCH")
    if not isinstance(receipt, dict) or receipt.get("deployed") is not True or receipt.get("status") != "ACCEPTED":
        failures.append("STRATEGY_RECEIPT_NOT_APPROVED")
    if failures:
        record.update(status="EXECUTION_FAILED", failure_reason=failures,
                      actual_strategy_sha256=actual_hash)
        return record

    system = _strategy_system(case, strategy)
    clinical_prefix, system_strategy = system_parts(system)
    frozen_prefix, _ = system_parts(_strategy_system(case, BASE_STRATEGY))
    if clinical_prefix is None or clinical_prefix != frozen_prefix:
        failures.append("CLINICAL_PREFIX_MISMATCH")
    if system_strategy != strategy or system.count(strategy) != 1:
        failures.append("APPROVED_STRATEGY_MISSING_FROM_SYSTEM_SLOT")
    stored_system = folder / "solver.system.txt"
    record.update({
        "status": "RESOLVED" if not failures else "EXECUTION_FAILED",
        "failure_reason": failures or None,
        "strategy_sha256": actual_hash,
        "strategy_text": strategy,
        "runtime_system_sha256": text_hash(system),
        "runtime_clinical_prefix_sha256": text_hash(clinical_prefix) if clinical_prefix is not None else None,
        "frozen_clinical_prefix_sha256": text_hash(frozen_prefix) if frozen_prefix is not None else None,
        "strategy_occurrences_in_runtime_system": system.count(strategy),
        "runtime_system_contains_strategy": system_strategy == strategy,
        "stored_proposal_solver_system_sha256": bytes_hash(stored_system.read_bytes()) if stored_system.is_file() else None,
    })
    return record


def require_resolved_strategies(output: Path, records: dict[tuple[str, str], dict[str, Any]]) -> None:
    failures = [{"fold": fold, "group": group, "status": "EXECUTION_FAILED",
                 "reason": row.get("failure_reason") or row["status"]}
                for (fold, group), row in records.items() if row["status"] != "RESOLVED"]
    if failures:
        _replace_receipt(output / "repair-run.json", {
            "repair_version": REPAIR_VERSION, "status": "EXECUTION_FAILED",
            "stage": "strategy_resolution", "failures": failures, "recorded_at_utc": now()})
        require(False, "STRATEGY_RESOLUTION_FAILED")


def strategy_resolutions(source: Path, index: list[dict[str, Any]], cases: dict[str, Any], output: Path) -> dict[tuple[str, str], dict[str, Any]]:
    records = {}
    for fold in REPAIRED_FOLDS:
        for group in REPAIRED_GROUPS:
            rows = [row for row in index if (row["fold"], row["group"]) == (fold, group)]
            if len(rows) != 1:
                records[fold, group] = {"fold": fold, "group": group, "status": "EXECUTION_FAILED",
                                        "failure_reason": ["PROPOSAL_INDEX_ENTRY_MISSING_OR_AMBIGUOUS"]}
                continue
            row = rows[0]
            if row.get("held_out_patients") != list(FOLDS[fold]["held_out"]) or row.get("patient_intersection"):
                records[fold, group] = {"fold": fold, "group": group, "status": "EXECUTION_FAILED",
                                        "failure_reason": ["PROPOSAL_FOLD_SCOPE_MISMATCH"]}
                continue
            records[fold, group] = resolve_strategy(source, row, cases[FOLDS[fold]["held_out"][0]])
    _replace_receipt(output / "strategy-resolution.json", [records[key] for key in sorted(records)])
    return records


def short_case(case, length: int = 2):
    turns = tuple(case.turns[:length])
    scope = {**case.scope,
             "turns_sha256": digest(turns),
             "checkpoint_permissions": {turn["cp"]: case.scope["checkpoint_permissions"][turn["cp"]]
                                         for turn in turns}}
    starts = tuple(start for start in case.segment_starts if start < length)
    return replace(case, turns=turns, scope=scope, segment_starts=starts)


def _strategy_system(case, strategy_text: str) -> str:
    return solver_system(case.system, "D2", strategy_text, history_in_user=True,
                         clarify_commitment=True, natural=True)


def system_parts(system: str) -> tuple[str | None, str | None]:
    prefix, header, rest = system.partition(STRATEGY_HEADER)
    if not header or not rest.endswith(GUIDELINE_SUFFIX):
        return None, None
    return prefix, rest.removesuffix(GUIDELINE_SUFFIX)


def inspect_runtime_trajectory(output: Path, case, job: Job, strategy: dict[str, Any],
                               locked_route: dict[str, Any]) -> dict[str, Any]:
    trajectory_path = output / job.key / "trajectory.json"
    if not trajectory_path.is_file():
        return {"status": "EXECUTION_FAILED", "failure_reason": "TRAJECTORY_RECEIPT_MISSING", "identity": job.key}
    run = load(trajectory_path)
    run_metadata_path = output / job.key / "run.json"
    if not run_metadata_path.is_file():
        return {"status": "EXECUTION_FAILED", "failure_reason": "RUN_METADATA_MISSING", "identity": job.key}
    run_metadata = load(run_metadata_path)
    system = _strategy_system(case, strategy["strategy_text"])
    frozen_prefix, _ = system_parts(_strategy_system(case, BASE_STRATEGY))
    failures = []
    if run_metadata.get("route") != locked_route:
        failures.append("TRAJECTORY_ROUTE_LOCK_MISMATCH")
    if run_metadata.get("case_sha256") != case.bytes_sha256 or run.get("identity") != job.key:
        failures.append("TRAJECTORY_CASE_OR_IDENTITY_MISMATCH")
    if run.get("strategy_sha256") != strategy.get("strategy_sha256"):
        failures.append("TRAJECTORY_STRATEGY_SHA256_MISMATCH")
    if run.get("system_sha256") != text_hash(system):
        failures.append("TRAJECTORY_SYSTEM_SHA256_MISMATCH")
    if run.get("status") != "COMPLETE":
        failures.append("TRAJECTORY_INCOMPLETE")
    predecessor_checks = []
    response_times = []
    rows = run.get("checkpoints", [])
    if [row["cp"] for row in rows] != list(case.order):
        return {"identity": job.key, "status": "EXECUTION_FAILED",
                "failure_reason": ["TRAJECTORY_CHECKPOINT_ORDER_MISMATCH"]}
    try:
        inspect_run(case, job, trajectory_path.parent, system, locked_route, rows)
    except (OSError, ValueError, KeyError) as exc:
        failures.append(f"TRAJECTORY_SEND_READBACK_FAILED:{type(exc).__name__}")
    for position, row in enumerate(rows):
        cp = row["cp"]
        request_path = output / job.key / cp / "primary/request.json"
        if not request_path.is_file():
            failures.append(f"REQUEST_RECEIPT_MISSING:{cp}")
            continue
        request = load(request_path)
        response = load(request_path.parent / "response.json")
        response_times.append((request_path.parent / "response.json").stat().st_mtime)
        expected_messages = messages_for(case, job, system, position, rows[:position])
        payload_messages = request["payload"]["messages"]
        matches = payload_messages == expected_messages
        actual_system = payload_messages[0]["content"]
        clinical_prefix, sent_strategy = system_parts(actual_system)
        expected_payload_sha = digest({**locked_route["parameters"], "messages": expected_messages})
        sent_strategy_sha = text_hash(sent_strategy) if sent_strategy is not None else None
        clinical_prefix_matches = clinical_prefix is not None and clinical_prefix == frozen_prefix
        predecessor_position = position - 1 if position > case.segment_start(position) else None
        predecessor_checks.append({
            "checkpoint": cp,
            "segment_start": position == case.segment_start(position),
            "request_matches_rebuilt_prefix": matches,
            "request_payload_sha256": request.get("sha256"),
            "expected_payload_sha256": expected_payload_sha,
            "sent_system_sha256": text_hash(actual_system),
            "sent_strategy_sha256": sent_strategy_sha,
            "clinical_prefix_matches_frozen": clinical_prefix_matches,
            "reported_model": response.get("reported_model"),
            "requested_at_utc": request["started_at_utc"],
            "predecessor_checkpoint": rows[predecessor_position]["cp"] if predecessor_position is not None else None,
            "predecessor_output_sha256": digest(rows[predecessor_position]["output"])
            if predecessor_position is not None else None,
        })
        if not matches:
            failures.append(f"ACTUAL_PREDECESSOR_PREFIX_MISMATCH:{cp}")
        if actual_system != system or not clinical_prefix_matches or sent_strategy_sha != strategy["strategy_sha256"]:
            failures.append(f"ACTUAL_SYSTEM_CONTENT_MISMATCH:{cp}")
        if not row.get("completion_id") or not row.get("output") or request["sha256"] != expected_payload_sha:
            failures.append(f"ACTUAL_PRIMARY_RECEIPT_MISMATCH:{cp}")
        repair_path = output / job.key / cp / "repair/request.json"
        if repair_path.is_file():
            repair = load(repair_path)
            repair_messages = repair["payload"]["messages"]
            if repair_messages[:len(expected_messages)] != expected_messages:
                failures.append(f"ACTUAL_SOLVER_REPAIR_PREFIX_MISMATCH:{cp}")
            try:
                _checked_attempt(repair_path.parent, f"{job.key}/{cp}/repair", locked_route, repair_messages)
            except (OSError, ValueError, KeyError) as exc:
                failures.append(f"SOLVER_REPAIR_READBACK_FAILED:{cp}:{type(exc).__name__}")
            response_times.append((repair_path.parent / "response.json").stat().st_mtime)
    return {
        "identity": job.key,
        "status": "PASS" if not failures and run.get("status") == "COMPLETE" else "EXECUTION_FAILED",
        "failure_reason": failures or None,
        "trajectory_sha256": bytes_hash(trajectory_path.read_bytes()),
        "strategy_sha256": strategy.get("strategy_sha256"),
        "runtime_system_sha256": text_hash(system),
        "runtime_system_contains_strategy": bool(predecessor_checks) and all(
            check["sent_strategy_sha256"] == strategy["strategy_sha256"] for check in predecessor_checks),
        "started_at_utc": predecessor_checks[0]["requested_at_utc"] if predecessor_checks else None,
        "last_response_saved_at_utc": datetime.fromtimestamp(max(response_times), UTC).isoformat()
        if response_times else None,
        "predecessor_checks": predecessor_checks,
    }


def preflight(output: Path, cases: dict[str, Any], routes: dict[str, Any], strategy_records: dict[tuple[str, str], dict[str, Any]]) -> dict[str, Any]:
    """Run one two-checkpoint real DeepSeek trajectory for each repaired fold."""

    selected = {fold: ("Contrast", FOLDS[fold]["held_out"][0]) for fold in REPAIRED_FOLDS}
    records = []
    for fold, (group, patient) in selected.items():
        strategy = strategy_records[fold, group]
        record: dict[str, Any] = {"fold": fold, "group": group, "patient": patient,
                                  "strategy_resolution_status": strategy["status"],
                                  "strategy_sha256": strategy.get("strategy_sha256"),
                                  "status": "BLOCKED", "failure_reason": None}
        if strategy["status"] != "RESOLVED":
            record["failure_reason"] = strategy.get("failure_reason") or "STRATEGY_RESOLUTION_FAILED"
            records.append(record)
            continue
        case = short_case(cases[patient])
        job = Job(patient, DEEPSEEK, "D2", 1, stage=f"preflight/{fold}/{group}",
                  history_in_user=True, natural=True)
        with Gateway(routes, {"track-b-v06": "0.6"}) as gateway:
            run = trajectory(case, job, output, gateway, strategy["strategy_text"])
        inspected = inspect_runtime_trajectory(output, case, job, strategy, routes[DEEPSEEK])
        record.update({"status": "PASS" if inspected["status"] == "PASS" else "BLOCKED",
                       "failure_reason": inspected.get("failure_reason"),
                       "trajectory": inspected,
                       "clinical_prefix_sha256": strategy.get("runtime_clinical_prefix_sha256"),
                       "strategy_in_runtime_system": inspected.get("runtime_system_contains_strategy"),
                       "planned_checkpoints": list(case.order),
                       "adopted_checkpoints": sum(row.get("output") is not None for row in run.get("checkpoints", []))})
        records.append(record)
    _replace_receipt(output / "preflight-B-C.json", records)
    require(all(row["status"] == "PASS" for row in records), "PREFLIGHT_B_C_FAILED")
    return {row["fold"]: row for row in records}


def frozen_reference(source: Path, fold: str, patient: str, repeat: int) -> dict[str, Any]:
    path = replay_path(source, fold, "Frozen", patient, repeat)
    require(path.is_file(), f"FROZEN_REFERENCE_MISSING:{fold}/{patient}/r{repeat}")
    run = load(path)
    require(run["status"] == "COMPLETE", f"FROZEN_REFERENCE_INCOMPLETE:{fold}/{patient}/r{repeat}")
    require(run["strategy_sha256"] == text_hash(BASE_STRATEGY),
            f"FROZEN_REFERENCE_STRATEGY_CHANGED:{fold}/{patient}/r{repeat}")
    return run


def replay_path(root: Path, fold: str, group: str, patient: str, repeat: int) -> Path:
    return root / "replay" / fold / group / patient / DEEPSEEK / "D2" / f"r{repeat}" / "trajectory.json"


def rerun_repaired_trajectories(output: Path, source: Path, cases: dict[str, Any], routes: dict[str, Any],
                                strategy_records: dict[tuple[str, str], dict[str, Any]], workers: int) -> dict[tuple[str, str, str, int], dict[str, Any]]:
    jobs = []
    for fold in REPAIRED_FOLDS:
        for group in REPAIRED_GROUPS:
            strategy = strategy_records[fold, group]
            require(strategy["status"] == "RESOLVED", f"STRATEGY_NOT_RESOLVED:{fold}/{group}")
            for patient in FOLDS[fold]["held_out"]:
                for repeat in (1, 2):
                    jobs.append((fold, group, patient, repeat, strategy))
    for fold in REPAIRED_FOLDS:
        for patient in FOLDS[fold]["held_out"]:
            for repeat in (1, 2):
                frozen_reference(source, fold, patient, repeat)

    def run_one(cell):
        fold, group, patient, repeat, strategy = cell
        job = Job(patient, DEEPSEEK, "D2", repeat, stage=f"replay/{fold}/{group}",
                  history_in_user=True, natural=True)
        with Gateway(routes, {"track-b-v06": "0.6"}) as gateway:
            result = trajectory(cases[patient], job, output, gateway, strategy["strategy_text"])
        inspected = inspect_runtime_trajectory(output, cases[patient], job, strategy, routes[DEEPSEEK])
        return {"fold": fold, "group": group, "patient": patient, "repeat": repeat,
                "job": job, "run": result, "runtime_inspection": inspected}

    # One Gateway per trajectory keeps provider clients isolated and retains the original route.
    results = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(run_one, cell): cell for cell in jobs}
        for future in as_completed(futures):
            cell = futures[future]
            try:
                result = future.result()
            except Exception as exc:  # retain a structured execution failure for one trajectory
                fold, group, patient, repeat, strategy = cell
                result = {"fold": fold, "group": group, "patient": patient, "repeat": repeat,
                          "job": Job(patient, DEEPSEEK, "D2", repeat, stage=f"replay/{fold}/{group}",
                                     history_in_user=True, natural=True),
                          "run": {"status": "EXECUTION_FAILED", "reason": f"{type(exc).__name__}:{exc}"},
                          "runtime_inspection": {"status": "EXECUTION_FAILED",
                                                  "failure_reason": f"{type(exc).__name__}:{exc}"}}
            results[cell[:4]] = result
    _replace_receipt(output / "trajectory-repair-index.json", [
        {"fold": fold, "group": group, "patient": patient, "repeat": repeat,
         "status": result["run"].get("status"),
         "adopted": sum(row.get("output") is not None for row in result["run"].get("checkpoints", [])),
         "planned": len(cases[patient].order),
         "strategy_sha256": strategy_records[fold, group].get("strategy_sha256"),
         "runtime_inspection": result["runtime_inspection"]}
        for (fold, group, patient, repeat), result in sorted(results.items())
    ])
    require(len(results) == 16, "REPAIRED_TRAJECTORY_COUNT")
    return results


def read_completed_replay(output: Path, cases: dict[str, Any], routes: dict[str, Any],
                          records: dict[tuple[str, str], dict[str, Any]]) -> tuple[dict, dict]:
    path = output / "preflight-B-C.json"
    preflight_rows = {}
    for saved in load(path):
        fold, group, patient = (saved[key] for key in ("fold", "group", "patient"))
        case = short_case(cases[patient])
        job = Job(patient, DEEPSEEK, "D2", 1, stage=f"preflight/{fold}/{group}",
                  history_in_user=True, natural=True)
        inspected = inspect_runtime_trajectory(output, case, job, records[fold, group], routes[DEEPSEEK])
        preflight_rows[fold] = {**saved, "status": inspected["status"],
                                "failure_reason": inspected.get("failure_reason"), "trajectory": inspected}
    require(set(preflight_rows) == set(REPAIRED_FOLDS), "PREFLIGHT_FOLDS_MISMATCH")
    _replace_receipt(path, list(preflight_rows.values()))
    require(all(item["status"] == "PASS" for item in preflight_rows.values()), "PREFLIGHT_READBACK_FAILED")
    # Adoption timestamps can be regenerated when the program resumes from the wire receipts.
    preflight_ended = max(item["trajectory"]["last_response_saved_at_utc"] for item in preflight_rows.values())

    trajectories = {}
    index = []
    for fold in REPAIRED_FOLDS:
        for group in REPAIRED_GROUPS:
            for patient in FOLDS[fold]["held_out"]:
                case = cases[patient]
                for repeat in (1, 2):
                    job = Job(patient, DEEPSEEK, "D2", repeat, stage=f"replay/{fold}/{group}",
                              history_in_user=True, natural=True)
                    inspected = inspect_runtime_trajectory(output, case, job, records[fold, group], routes[DEEPSEEK])
                    run_path = output / job.key / "trajectory.json"
                    run = load(run_path) if run_path.is_file() else {}
                    if inspected["status"] == "PASS" and inspected["started_at_utc"] <= preflight_ended:
                        inspected.update(status="EXECUTION_FAILED", failure_reason=["REPLAY_BEFORE_PREFLIGHT_FINISHED"])
                    trajectories[fold, group, patient, repeat] = {"job": job, "run": run, "runtime_inspection": inspected}
                    index.append({"fold": fold, "group": group, "patient": patient, "repeat": repeat,
                                  "status": run.get("status"), "adopted": len(by_checkpoint(run)),
                                  "planned": len(case.order), "strategy_sha256": inspected.get("strategy_sha256"),
                                  "runtime_inspection": inspected})
    _replace_receipt(output / "trajectory-repair-index.json", index)
    require(set(output.glob("replay/*/*/*/*/D2/r*/trajectory.json")) == {
        output / item["job"].key / "trajectory.json" for item in trajectories.values()}, "REPLAY_SCOPE_MISMATCH")
    require(all(row["runtime_inspection"]["status"] == "PASS" for row in index), "REPLAY_READBACK_FAILED")
    return preflight_rows, trajectories


def by_checkpoint(run: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["cp"]: row["output"] for row in run.get("checkpoints", [])
            if row.get("output") is not None}


def review_repaired(output: Path, source: Path, cases: dict[str, Any], routes: dict[str, Any],
                    roles: dict[str, str], seed: str, trajectory_results: dict[tuple[str, str, str, int], dict[str, Any]],
                    workers: int, *, review_output: Path | None = None) -> list[dict[str, Any]]:
    review_output = review_output or output
    tasks = []
    for fold in REPAIRED_FOLDS:
        for group in REPAIRED_GROUPS:
            for patient in FOLDS[fold]["held_out"]:
                for repeat in (1, 2):
                    strategy_job = trajectory_results[fold, group, patient, repeat]["job"]
                    strategy_run = load(output / strategy_job.key / "trajectory.json")
                    frozen_run = frozen_reference(source, fold, patient, repeat)
                    for cp in cases[patient].order:
                        tasks.append((fold, group, patient, repeat, cp, frozen_run, strategy_run))

    def review_one(task):
        fold, group, patient, repeat, cp, frozen_run, strategy_run = task
        timeline = Timeline(cases[patient])
        key = f"{patient}/{group}/r{repeat}/{cp}"
        labels = mapping(seed, f"v06-fold-common/{fold}/{key}", "frozen", "strategy")
        candidates = {"frozen": by_checkpoint(frozen_run), "strategy": by_checkpoint(strategy_run)}
        current_pair = {arm: run.get(cp) for arm, run in candidates.items()}
        candidate_issues = {arm: issues for arm, decision in current_pair.items()
                            if (issues := observable_output_issues(decision))}
        if candidate_issues:
            return {"fold": fold, "group": group, "patient": patient, "repeat": repeat,
                    "checkpoint": cp, "labels": labels, "candidate_issues": candidate_issues,
                    "common": None, "common_error": "CANDIDATE_INVALID_OR_MISSING",
                    "longitudinal": None, "longitudinal_error": "CANDIDATE_INVALID_OR_MISSING"}
        folder_common = review_output / "fold-reviews/common" / fold / key
        folder_long = review_output / "fold-reviews/longitudinal" / fold / key
        common_result = None
        common_error = None
        longitudinal_result = None
        longitudinal_error = None
        try:
            with Gateway(routes, REVIEW_PROMPTS) as gateway:
                common_result = evaluation(timeline, cp, current_pair, labels, folder_common, review_output, gateway, roles)
        except Exception as exc:
            common_error = f"{type(exc).__name__}:{exc}"
        try:
            with Gateway(routes, REVIEW_PROMPTS) as gateway:
                longitudinal_result = direct_at_point(
                    timeline, cp, candidates, labels, folder_long, review_output, gateway, roles,
                    summary_schema=V06Summary, behavior_schema=V06DirectBehavior,
                    events=DIRECT_EVENTS,
                    no_predecessor_event="NOT_APPLICABLE")
        except Exception as exc:
            longitudinal_error = f"{type(exc).__name__}:{exc}"
        return {
            "fold": fold, "group": group, "patient": patient, "repeat": repeat, "checkpoint": cp,
            "labels": labels,
            "common": common_result,
            "common_error": common_error,
            "longitudinal": longitudinal_result,
            "longitudinal_error": longitudinal_error,
        }

    results = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(review_one, task) for task in tasks]
        for future in as_completed(futures):
            results.append(future.result())
    results.sort(key=lambda row: (row["fold"], row["group"], row["patient"], row["repeat"], row["checkpoint"]))
    _replace_receipt(review_output / "review-repair-results.json", results)
    _replace_receipt(review_output / "fold-reviews/common-index.json", [review_index_row(row, "common") for row in results])
    _replace_receipt(review_output / "fold-reviews/longitudinal-index.json", [review_index_row(row, "longitudinal") for row in results])
    return results


def review_index_row(row: dict[str, Any], name: str) -> dict[str, Any]:
    result = row[name]
    error = row[f"{name}_error"]
    if result is None:
        return {"fold": row["fold"], "group": row["group"], "patient": row["patient"],
                "repeat": row["repeat"], "checkpoint": row["checkpoint"], "labels": row["labels"],
                "status": "EXECUTION_FAILED", "availability": "UNREVIEWED", "error": error}
    return {"fold": row["fold"], "group": row["group"], "patient": row["patient"],
            "repeat": row["repeat"], "checkpoint": row["checkpoint"], "labels": row["labels"],
            "status": result.get("status") or result.get("availability"), "availability": result.get("availability"),
            "usable": result.get("usable"), "preference": result.get("preference"),
            "error": error}


def audit_review_receipts(review_output: Path, source: Path, routes: dict[str, Any],
                          reviews: list[dict[str, Any]], seed: str) -> dict[str, Any]:
    names = {"common": ("evaluator", "evaluation"), "longitudinal": ("mechanism", "mechanism")}
    for row in reviews:
        fold, group, patient, cp = (row[key] for key in FOLD_KEY)
        key = f"{patient}/{group}/r{row['repeat']}/{cp}"
        labels = mapping(seed, f"v06-fold-common/{fold}/{key}", "frozen", "strategy")
        require(row["labels"] == labels, "REVIEW_BLIND_MAPPING_CHANGED")
        for name, (_, receipt_name) in names.items():
            if row[name] is None:
                continue
            receipt = review_output / f"fold-reviews/{name}/{fold}/{key}/{receipt_name}.json"
            require(load(receipt) == row[name] and row[name]["labels"] == labels, "REVIEW_RECEIPT_MISMATCH")
            call = row[name].get("call") if name == "common" else row[name].get("review_call")
            if call:
                require(call["call"] == f"fold-reviews/{name}/{fold}/{key}/call", "REVIEW_CALL_IDENTITY_MISMATCH")

    route = routes[KIMI]
    systems = {name: (source / "freeze" / f"{role}.system.txt").read_text(encoding="utf-8")
               for name, (role, _) in names.items()}
    plan_path = review_output / "review-route-recovery-plan.json"
    plan = load(plan_path) if plan_path.is_file() else None
    planned = {row["path"]: row for row in plan["request_plan"]} if plan else {}
    counts = Counter()
    rows = []
    for path in sorted((review_output / "fold-reviews").rglob("request.json")):
        if path.parent.name.startswith("attempt-"):
            continue
        folder = path.parent
        relative = folder.relative_to(review_output).as_posix()
        kind = relative.split("/")[1]
        request = load(path)
        messages = request["payload"]["messages"]
        receipt = _checked_attempt(folder, relative, route, messages)
        require(messages[0] == {"role": "system", "content": systems[kind]}, "REVIEW_SENT_SYSTEM_CHANGED")
        planned_request = planned.get(relative)
        reused = planned_request is not None and planned_request["kind"] == "receipt_reuse"
        if planned_request:
            require(request["sha256"] == planned_request["expected_request_sha256"], "REVIEW_REVISED_PAYLOAD_MISMATCH")
            if reused:
                original_folder = (Path(plan["source_root"]) / plan.get("source_review_directory", "fold-reviews")
                                   / Path(relative).relative_to("fold-reviews"))
                require(path.read_bytes() == (original_folder / "request.json").read_bytes()
                        and (folder / "response.json").read_bytes() == (original_folder / "response.json").read_bytes(),
                        "REVIEW_REUSED_RESPONSE_CHANGED")
        counts["reused" if reused else "sent"] += 1
        rows.append({"path": relative, "request_sha256": request["sha256"],
                     "response_sha256": receipt.get("response_sha256"),
                     "reported_model": receipt.get("reported_model"), "status": receipt["status"], "reused": reused})
    require(planned.keys() <= {row["path"] for row in rows}, "REVIEW_ROUTE_RECOVERY_INCOMPLETE")
    return {"requested_model": KIMI, "route_parameters": route["parameters"], "prompt_configuration": REVIEW_PROMPTS,
            "system_sha256": {name: text_hash(system) for name, system in systems.items()},
            "source_review_directory": plan.get("source_review_directory", "fold-reviews") if plan else None,
            "reused_request_count": counts["reused"], "sent_request_count": counts["sent"], "requests": rows}


def action_diff(frozen: dict[str, Any] | None, strategy: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(frozen, dict) or not isinstance(strategy, dict):
        return {"available": False, "reason": "CANDIDATE_OUTPUT_MISSING"}
    left = frozen["actions"]
    right = strategy["actions"]

    def action_content(action):
        return tuple(action.get(field) for field in ("action_id", "action", "timing", "purpose"))

    # Keep multiplicity. A code can refer to several different examinations or actions.
    unmatched_right = list(right)
    removed = []
    for action in left:
        match = next((i for i, other in enumerate(unmatched_right)
                      if action_content(action) == action_content(other)), None)
        if match is None:
            removed.append(action)
        else:
            unmatched_right.pop(match)
    left_ids = Counter(action["action_id"] for action in removed)
    right_ids = Counter(action["action_id"] for action in unmatched_right)
    shared = sorted(left_ids.keys() & right_ids.keys())
    added = [action for action in unmatched_right if action["action_id"] not in shared]
    modified = [{"action_id": key,
                 "frozen": [action for action in removed if action["action_id"] == key],
                 "strategy": [action for action in unmatched_right if action["action_id"] == key]}
                for key in shared]
    return {
        "available": True,
        "mode_changed": frozen.get("mode") != strategy.get("mode"),
        "direction_changed": frozen.get("direction") != strategy.get("direction"),
        "next_step_changed": frozen.get("next_step") != strategy.get("next_step"),
        "actions_added": added,
        "actions_removed": [action for action in removed if action["action_id"] not in shared],
        "actions_modified": modified,
        "action_sequence_changed": [action_content(item) for item in left] != [action_content(item) for item in right],
        "conditions_changed": frozen.get("conditions") != strategy.get("conditions"),
        "frozen_mode": frozen.get("mode"), "strategy_mode": strategy.get("mode"),
        "frozen_direction": frozen.get("direction"), "strategy_direction": strategy.get("direction"),
        "frozen_next_step": frozen.get("next_step"), "strategy_next_step": strategy.get("next_step"),
        "frozen_conditions": frozen.get("conditions"), "strategy_conditions": strategy.get("conditions"),
        "frozen_actions": left, "strategy_actions": right,
    }


def action_text(action: dict[str, Any]) -> str:
    action_id = action.get("action_id", "OTHER")
    timing = action.get("timing", "时序未注明")
    description = action.get("action", "行动内容缺失")
    purpose = action.get("purpose")
    suffix = f"（目的为{purpose}）" if purpose else ""
    return f"{action_id}（{timing}）{description}{suffix}"


def markdown_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", "<br>")


def action_change_text(change: dict[str, Any], field: str) -> str:
    if not change.get("available"):
        return "行动输出缺失"
    if field == "actions_added":
        items = [action_text(action) for action in change["actions_added"]]
        return markdown_cell("<br>".join(items) if items else "无新增")
    if field == "actions_removed":
        items = [action_text(action) for action in change["actions_removed"]]
        return markdown_cell("<br>".join(items) if items else "无删除")
    items = []
    for item in change["actions_modified"]:
        left = "、".join(action_text(action) for action in item["frozen"])
        right = "、".join(action_text(action) for action in item["strategy"])
        items.append(f"Frozen 为 {left}<br>策略臂为 {right}")
    return markdown_cell("<br>".join(items) if items else "无同类行动文本变化")


def condition_change_text(change: dict[str, Any]) -> str:
    if not change.get("available"):
        return "候选条件缺失"
    if not change["conditions_changed"]:
        return "无"

    def render(items):
        if not items:
            return "无"
        return "<br>".join(
            f"{item['condition']}（管理影响为{item['management_implication']}）"
            if isinstance(item, dict) else str(item) for item in items
        )

    return markdown_cell(f"Frozen：{render(change['frozen_conditions'])}<br>"
                         f"策略臂：{render(change['strategy_conditions'])}")


def mapped_judgment(row: dict[str, Any] | None, labels: dict[str, str] | None = None) -> tuple[str | None, str | None]:
    """Map blinded A/B to Frozen/Strategy before repeat comparison."""

    if not row:
        return None, "REVIEW_RECEIPT_MISSING"
    availability = row.get("availability") or row.get("status")
    if row.get("status") in {"EXECUTION_FAILED", "EXECUTION_BLOCKED"}:
        return None, row["status"]
    if availability not in VALID_REVIEWS or row.get("usable") is not True:
        reason = availability if availability and availability not in VALID_REVIEWS else "REVIEW_UNUSABLE"
        return None, reason
    preference = row.get("preference")
    receipt_labels = row.get("labels")
    if receipt_labels is not None and labels is not None and receipt_labels != labels:
        return None, "A_B_LABEL_MAPPING_MISMATCH"
    labels = receipt_labels if receipt_labels is not None else labels
    if labels not in ({"A": "frozen", "B": "strategy"}, {"A": "strategy", "B": "frozen"}):
        return None, "A_B_LABEL_MAPPING_MISSING_OR_INVALID"
    if not isinstance(preference, str) or preference not in PREF_VALUES:
        return None, "PREFERENCE_MISSING_OR_INVALID"
    if preference in {"A_BETTER", "B_BETTER"}:
        return ("Frozen" if labels[preference[0]] == "frozen" else "Strategy"), None
    return preference, None


def missing_detail(item: dict[str, Any]) -> dict[str, Any]:
    repair = item.get("repair") or {}
    response = repair.get("response") or {}
    raw = response.get("raw")
    fields = raw.get("修订") if isinstance(raw, dict) else None
    feedback = repair.get("feedback") or {}
    return {"initial_format_issues": item.get("initial_format_issues", []),
            "initial_locator_issues": feedback.get("定位问题", []),
            "repair_transport": response.get("transport_status"),
            "repair_applied": repair.get("applied"),
            "repair_field_types": {key: type(value).__name__ for key, value in fields.items()}
            if isinstance(fields, dict) else {},
            "repair_call": response.get("call")}


def repeat_consistency(results: list[dict[str, Any]],
                       expected: set[tuple] | None = None) -> dict[str, Any]:
    grouped = {}
    missing = []
    for row in results:
        key = tuple(row[field] for field in FOLD_KEY)
        repeat = row["repeat"]
        pairs = grouped.setdefault(key, {})
        require(repeat in (1, 2) and repeat not in pairs, "REPEAT_REVIEW_IDENTITY_INVALID_OR_DUPLICATED")
        common = row.get("common") or {}
        value, reason = mapped_judgment(common, row.get("labels"))
        pairs[repeat] = {"mapped_judgment": value, "missing_reason": row.get("common_error") or reason,
                         "missing_detail": missing_detail(common) if value is None else None,
                         "raw_preference": common.get("raw_preference", common.get("preference")),
                         "adopted_preference": common.get("preference"),
                         "labels": common.get("labels") or row.get("labels")}
    if expected is not None:
        require(grouped.keys() <= expected, "UNEXPECTED_REPEAT_REVIEW_IDENTITY")
        for key in expected:
            grouped.setdefault(key, {})
    tally = defaultdict(Counter)
    by_fold = defaultdict(Counter)
    rows = []
    for key, pairs in sorted(grouped.items()):
        identity = dict(zip(FOLD_KEY, key, strict=True))
        for repeat in (1, 2):
            item = pairs.setdefault(repeat, {"mapped_judgment": None, "missing_reason": "REVIEW_RECEIPT_MISSING"})
            if item["mapped_judgment"] is None:
                missing.append({**identity, "repeat": repeat, "reason": item["missing_reason"],
                                "detail": item.get("missing_detail")})
        left, right = pairs[1], pairs[2]
        two_valid = left["mapped_judgment"] is not None and right["mapped_judgment"] is not None
        same = left["mapped_judgment"] == right["mapped_judgment"] if two_valid else None
        for counts in (tally[key[1]], by_fold[f"{key[0]}/{key[1]}"]):
            counts["planned_repeat_pairs"] += 1
            counts["two_valid_repeats"] += int(two_valid)
            counts["same_mapped_judgment"] += int(same is True)
            counts["different_mapped_judgment"] += int(same is False)
            counts["pairs_with_missing_review"] += int(not two_valid)
        rows.append({**identity, "repeat_1": left, "repeat_2": right, "same_mapped_judgment": same})
    return {"by_group": {group: dict(values) for group, values in sorted(tally.items())},
            "by_fold_and_group": {group: dict(values) for group, values in sorted(by_fold.items())},
            "repeat_rows": rows,
            "valid_repeat_rows": [row for row in rows if row["same_mapped_judgment"] is not None],
            "missing_reviews": missing,
            "missing_review_count": len(missing),
            "comparison_rule": "按每次评审的 labels 还原 Frozen 和策略臂，再比较两次可用判断。含缺评的时点单列。"}


def sealed_reference(source: Path, expected: set[tuple]) -> dict[str, Any]:
    """Use archived pairs whose two actual System strategy hashes are the same."""
    archived = load(source / "fold-reviews/common-index.json")
    same_strategy = []
    arm_hashes = {}
    for row in archived:
        fold, group, patient, _ = (row[field] for field in FOLD_KEY)
        repeat = row["repeat"]
        key = fold, group, patient, repeat
        if key not in arm_hashes:
            frozen = frozen_reference(source, fold, patient, repeat)
            candidate = load(replay_path(source, fold, group, patient, repeat))
            require(candidate["status"] == "COMPLETE" and candidate["system_sha256"] == frozen["system_sha256"]
                    and candidate["strategy_sha256"] == frozen["strategy_sha256"],
                    "SEALED_REFERENCE_NOT_SAME_STRATEGY")
            arm_hashes[key] = frozen["strategy_sha256"]
        same_strategy.append({**row, "common": row})
    matched = [row for row in same_strategy if tuple(row[field] for field in FOLD_KEY) in expected]
    untouched = [row for row in same_strategy if tuple(row[field] for field in FOLD_KEY) not in expected]
    return {"actual_shared_strategy_sha256": text_hash(BASE_STRATEGY),
            "index": "fold-reviews/common-index.json",
            "index_sha256": bytes_hash((source / "fold-reviews/common-index.json").read_bytes()),
            "matched_affected_cells": repeat_consistency(matched, expected),
            "retained_A_and_Reflection": repeat_consistency(untouched)}


def jointly_valid_reference(repaired: dict[str, Any], archived: dict[str, Any]) -> dict[str, Any]:
    by_key = [{tuple(row[field] for field in FOLD_KEY): row for row in summary["valid_repeat_rows"]}
              for summary in (repaired, archived)]
    current, reference = by_key
    keys = sorted(current.keys() & reference.keys())
    return {"pair_count": len(keys),
            "repaired_same_judgment_count": sum(current[key]["same_mapped_judgment"] for key in keys),
            "sealed_same_judgment_count": sum(reference[key]["same_mapped_judgment"] for key in keys),
            "cells": [dict(zip(FOLD_KEY, key, strict=True)) for key in keys]}


def longitudinal_review(result: dict[str, Any], error: str | None) -> dict[str, Any]:
    unresolved = []
    labels = result.get("labels") or {}
    conclusions = {}
    for label, cells in result.get("conclusions", {}).items():
        arm = labels[label]
        conclusions[arm] = cells
        for phenomenon, item in cells.items():
            if item.get("effective_event") == "UNREVIEWED":
                unresolved.append({"section": "conclusions", "arm": arm, "phenomenon": phenomenon,
                                   "reason": item.get("consistency_status") or item["availability"],
                                   "detail": missing_detail(item)})
    for section in ("findings", "initial_fact_issues"):
        for number, item in enumerate(result.get(section, []), 1):
            if (item["availability"] in VALID_REVIEWS and item.get("effective_event") != "UNREVIEWED"
                    or item["availability"] in {"NO_LEGAL_PREDECESSOR", "OUTSIDE_INITIAL_POINT"}):
                continue
            value = item.get("value") or item.get("raw")
            owner = labels.get(value.get("candidate")) if isinstance(value, dict) else None
            unresolved.append({"section": section, "item": number, "arm": owner,
                               "reason": item.get("consistency_status") or item["availability"],
                               "detail": missing_detail(item)})
    return {"status": result.get("status"), "previous_checkpoint": result.get("previous_cp"),
            "labels": labels, "error": error, "conclusions_by_arm": conclusions,
            "findings": result.get("findings", []), "unavailable_items": unresolved}


def build_decision_ledger(output: Path, source: Path, cases: dict[str, Any], strategy_records: dict[tuple[str, str], dict[str, Any]],
                          trajectory_results: dict[tuple[str, str, str, int], dict[str, Any]], review_results: list[dict[str, Any]]) -> dict[str, Any]:
    reviews = {(row["fold"], row["group"], row["patient"], row["repeat"], row["checkpoint"]): row
               for row in review_results}
    rows = []
    notes_path = output / "strategy-applicability.json"
    notes = load(notes_path) if notes_path.is_file() else {}
    for key, result in sorted(trajectory_results.items()):
        fold, group, patient, repeat = key
        strategy = strategy_records[fold, group]
        frozen = frozen_reference(source, fold, patient, repeat)
        candidate = result["run"]
        checks = {item["checkpoint"]: item for item in result["runtime_inspection"]["predecessor_checks"]}
        frozen_by_cp = by_checkpoint(frozen)
        strategy_by_cp = by_checkpoint(candidate)
        case = cases[patient]
        first = json.loads(case.turns[0]["user"])["decision_time"]["original"]
        for turn in case.turns:
            cp = turn["cp"]
            review = reviews.get((fold, group, patient, repeat, cp), {})
            common = review.get("common") or {}
            longitudinal = review.get("longitudinal") or {}
            mapped, missing_reason = mapped_judgment(common, review.get("labels"))
            actual = checks[cp]
            applicability = notes.get(f"{fold}/{group}/{patient}/{cp}")
            if applicability:
                require(all(ref["status"] == "BOUND" for ref in Timeline(case).bridge(cp, applicability["sources"])),
                        "STRATEGY_APPLICABILITY_OUTSIDE_CLINICAL_PREFIX")
            time = json.loads(turn["user"])["decision_time"]
            day = (date.fromisoformat(time["original"][:10]) - date.fromisoformat(first[:10])).days
            rows.append({
                "fold": fold, "group": group, "patient": patient, "repeat": repeat,
                "checkpoint": cp, "applicable_timepoint": cp, "relative_day_from_first_checkpoint": day,
                "decision_time_precision": time["precision"],
                "clinical_applicability": applicability,
                "strategy_namespace": strategy.get("proposal_namespace"),
                "strategy_sha256": actual["sent_strategy_sha256"],
                "frozen_strategy_sha256": frozen["strategy_sha256"],
                "strategy_resolution_status": strategy.get("status"),
                "runtime_system_sha256": actual["sent_system_sha256"],
                "runtime_system_contains_strategy": actual["sent_strategy_sha256"] == strategy.get("strategy_sha256"),
                "actual_predecessor": actual["predecessor_checkpoint"],
                "actual_predecessor_output_sha256": actual["predecessor_output_sha256"],
                "solver_request_sha256": actual["request_payload_sha256"],
                "frozen_trajectory_sha256": bytes_hash(replay_path(source, fold, "Frozen", patient, repeat).read_bytes()),
                "strategy_trajectory_sha256": result["runtime_inspection"]["trajectory_sha256"],
                "action_change": action_diff(frozen_by_cp.get(cp), strategy_by_cp.get(cp)),
                "common_review": {"availability": common.get("availability"), "usable": common.get("usable"),
                                  "labels": common.get("labels"), "raw_preference": common.get("raw_preference"),
                                  "adopted_preference": common.get("preference"),
                                  "mapped_judgment": mapped,
                                  "reason": (common.get("value") or {}).get("reason"),
                                  "missing_reason": review.get("common_error") or missing_reason,
                                  "missing_detail": missing_detail(common) if missing_reason else None,
                                  "receipt": (common.get("call") or {}).get("call")},
                "longitudinal_review": longitudinal_review(longitudinal, review.get("longitudinal_error")),
            })
    require(not notes or set(notes) == {f"{r['fold']}/{r['group']}/{r['patient']}/{r['checkpoint']}" for r in rows},
            "APPLICABILITY_NOTES_SCOPE")
    rows.sort(key=lambda row: (*[row[field] for field in FOLD_KEY], row["repeat"]))
    _replace_receipt(output / "decision-change-ledger.json", rows)
    return {"rows": rows, "row_count": len(rows)}


def render_report(output: Path, strategy_records: dict[tuple[str, str], dict[str, Any]], preflight_results: dict[str, Any],
                  ledger: dict[str, Any], consistency: dict[str, Any], summary: dict[str, Any]) -> None:
    lines = ["# Track B v0.6.3 修复补跑报告", "", f"生成时间 UTC {summary['completed_at_utc']}", "",
             f"B、C 折四份获批提案已完成 {summary['trajectory_count']} 条回放轨迹及 {summary['decision_count']} 个主决策。"
             f"Kimi 配对判定可用 {summary['common_usable_count']}/{summary['common_review_count']}，"
             f"纵向摘要可用 {summary['longitudinal_complete_count']}/{summary['longitudinal_review_count']}，"
             f"另有 {summary['longitudinal_unavailable_items']} 条纵向条目未通过核验。", "",
             "A 折、全部 Reflection 和同批 Frozen 沿用封存运行。原 ZIP 和逐文件回执已校验。"
             f"原 ZIP SHA-256 为 `{summary['source_package_sha256']}`。", "",
             "封存 v0.6 报告中的 B/C Contrast 与 Pairwise 策略效果数字对应当时实际发送的基础策略。"
             "本次部署结果及同策略参照见下表。", "",
             "## 回放与盲评核验", "",
             "- 回放按 `proposal_namespace` 找到获批策略，核对原文件和实发 System 策略段的 SHA-256。"
             "索引标记 `deployed=true` 时，文件缺失或哈希不符会登记 `EXECUTION_FAILED`，执行在发送前中止。",
             "- 配对评审读取同一时点的两份候选。纵向评审同时读取该段实际前驱。"
             "初次补跑的评审入口曾把整条轨迹传给配对评审，触发 `KeyError: mode`，随后改为传入该时点候选。",
             f"- Kimi 路由、温度和实际首答 System 与封存配置一致。定位校验沿用原配置。"
             f"本轮配置校正复用 {summary['review_reused_request_count']} 条相同请求的回执，"
             f"实发 {summary['review_sent_request_count']} 条定向补答。校正前的请求、回答和索引保存在 "
             "`review-before-route-alignment/`，没有被当成本次结果。",
             "- 统计按每次评审的盲签映射还原 Frozen 与策略臂。两次判定均可用的组合进入一致性分母。"
             "封存参照的两臂使用同一基础策略，臂名仅用于保持盲签映射和比较方向。", "",
             "## 策略解析和实发检查", "",
             "| 折 | 提案 | namespace | 实际策略 SHA-256 |",
             "| --- | --- | --- | --- |"]
    for key in sorted(strategy_records):
        row = strategy_records[key]
        lines.append(f"| {row['fold']} | {row['group']} | `{row['proposal_namespace']}` | `{row['strategy_sha256']}` |")
    lines += ["", "| 折 | 实发检查策略 | 患者 | 发送时点及实际前驱 | 结果 |", "| --- | --- | --- | --- | --- |"]
    for fold, row in sorted(preflight_results.items()):
        checks = ", ".join(f"{check['checkpoint']}（前驱 {check['predecessor_checkpoint'] or '无'}）"
                           for check in row["trajectory"]["predecessor_checks"])
        lines.append(f"| {fold} | {row['group']} | {row['patient']} | {checks} | {row['status']} |")
    lines += ["", "## 重复一致性", "",
              "| 数据 | 范围 | 计划组合 | 两次均可用 | 同判定 | 异判定 | 含缺评 |",
              "| --- | --- | --- | --- | --- | --- | --- |"]
    match = consistency["sealed_same_strategy_reference"]["matched_affected_cells"]
    kept = consistency["sealed_same_strategy_reference"]["retained_A_and_Reflection"]
    for label, source in (("部署后", consistency["by_fold_and_group"]),
                          ("封存同策略，同一批时点", match["by_fold_and_group"]),
                          ("封存保留", {"A 折及全部 Reflection": {
                              key: sum(row[key] for row in kept["by_group"].values())
                              for key in next(iter(kept["by_group"].values()))}})):
        for name, counts in source.items():
            lines.append(f"| {label} | {name} | {counts['planned_repeat_pairs']} | {counts['two_valid_repeats']} | "
                         f"{counts['same_mapped_judgment']} | {counts['different_mapped_judgment']} | "
                         f"{counts['pairs_with_missing_review']} |")
    for name, stats in (("部署后合计", consistency["by_group"]), ("对应封存参照合计", match["by_group"])):
        counts = Counter()
        for row in stats.values():
            counts.update(row)
        lines.append(f"| {name} | B/C Contrast 与 Pairwise | {counts['planned_repeat_pairs']} | "
                     f"{counts['two_valid_repeats']} | {counts['same_mapped_judgment']} | "
                     f"{counts['different_mapped_judgment']} | {counts['pairs_with_missing_review']} |")
    joint = consistency["jointly_valid_reference"]
    lines += ["", f"只看两份数据都具有两次可用判断的 {joint['pair_count']} 个时点组合，"
              f"部署后 {joint['repaired_same_judgment_count']} 个同判，封存同策略 {joint['sealed_same_judgment_count']} 个同判。", "",
              "Kimi 的判定是对两份候选的开发性评价。相同时点跨组共用 Frozen，重复时点也来自同一患者。"
              "原同策略比较也会产生方向性偏好，可以作为运行和评审波动的参照。", "",
              "### 双重复均给出方向性偏好的时点", "",
              "| 折 | 提案 | 患者 | CP | 两次偏好 |", "| --- | --- | --- | --- | --- |"]
    for row in consistency["valid_repeat_rows"]:
        judgment = row["repeat_1"]["mapped_judgment"]
        if row["same_mapped_judgment"] and judgment in {"Frozen", "Strategy"}:
            preferred = "策略臂" if judgment == "Strategy" else "Frozen"
            lines.append(f"| {row['fold']} | {row['group']} | {row['patient']} | {row['checkpoint']} | {preferred} |")
    lines += ["", "### 配对缺评", ""]
    if consistency["missing_reviews"]:
        lines += ["| 折 | 提案 | 患者 | CP | 重复 | 原因 |", "| --- | --- | --- | --- | --- | --- |"]
        for row in consistency["missing_reviews"]:
            lines.append(f"| {row['fold']} | {row['group']} | {row['patient']} | {row['checkpoint']} | "
                         f"r{row['repeat']} | {markdown_cell(missing_text(row['reason'], row['detail']))} |")
    else:
        lines.append("无缺评。")
    lines += ["", "## 纵向摘要", "",
              "| 评价类别 | Frozen 缺陷存在 / 无缺陷 / 不确定 / 不适用 | 策略臂 缺陷存在 / 无缺陷 / 不确定 / 不适用 |",
              "| --- | --- | --- |"]
    events = ("DEFECT_PRESENT", "DEFECT_ABSENT", "UNCERTAIN", "NOT_APPLICABLE")
    for phenomenon, arms in summary["longitudinal_event_counts"].items():
        frozen = " / ".join(str(arms.get("frozen", {}).get(event, 0)) for event in events)
        candidate = " / ".join(str(arms.get("strategy", {}).get(event, 0)) for event in events)
        lines.append(f"| {FINDING_NAMES.get(phenomenon, phenomenon)} | {frozen} | {candidate} |")
    lines += ["", f"每一类别计划有 {summary['decision_count']} 次配对时点评价。首点及分段首点的未能修订判定记为不适用。"
              "未获采用的详细条目和原始补答仍可在对应时点回查。"]
    lines += ["", "## 逐时点行动变化", "",
              "每处时点列出同批 Frozen 与策略臂的两次输出。时点用 CP 和距本患者首个 CP 的相对日表示。"
              "提案适用判断来自开发侧对相应时点原文的回读。行动比较保留对象、时序和目的，表述差异由 Kimi 另行评价。"
              "完整行动顺序、实施条件、评审理由及逐项来源见 `decision-change-ledger.json`。",
              ""]
    for row in ledger["rows"]:
        change = row["action_change"]
        common = row["common_review"]
        long = row["longitudinal_review"]
        if row["repeat"] == 1:
            lines += [f"### {row['fold']} / {row['group']} / {row['patient']} / {row['checkpoint']}（相对日 +{row['relative_day_from_first_checkpoint']}）", "",
                      f"两次实发策略 SHA-256 均为 `{row['strategy_sha256']}`。同段前驱 {row['actual_predecessor'] or '无'}。", ""]
            note = row["clinical_applicability"]
            if note:
                refs = "、".join(note["sources"])
                lines += [f"适用性为{note['status']}。{note['basis']}（{refs}）。", ""]
            lines += ["| 重复 | Mode / 方向，Frozen → 策略臂 | 下一步，Frozen → 策略臂 | 新增行动 | 删除行动 | 同类行动的内容或时序变化 | 条件变化 | Kimi 判定或缺评原因 |",
                      "| --- | --- | --- | --- | --- | --- | --- | --- |"]
        mode = (f"{change['frozen_mode']} / {change['frozen_direction']} → "
                f"{change['strategy_mode']} / {change['strategy_direction']}")
        judgment = common["mapped_judgment"] or missing_text(common["missing_reason"], common["missing_detail"])
        if long["unavailable_items"] or long["error"]:
            reasons = [missing_text(item["reason"], item["detail"]) for item in long["unavailable_items"]]
            if long["error"]:
                reasons.insert(0, long["error"])
            judgment += "<br>纵向未采用 " + "、".join(reasons)
        next_step = markdown_cell(f"{change['frozen_next_step']}<br>→ {change['strategy_next_step']}")
        lines.append(f"| r{row['repeat']} | {mode} | {next_step} | {action_change_text(change, 'actions_added')} | "
                     f"{action_change_text(change, 'actions_removed')} | {action_change_text(change, 'actions_modified')} | "
                     f"{condition_change_text(change)} | {markdown_cell(judgment)} |")
        if row["repeat"] == 2:
            lines.append("")
    lines.extend(["", "## 回执", "", "- `decision-change-ledger.json` 逐时点行动、评审及适用判断。",
                  "- `repeat-consistency-repaired.json` 双重复判定、缺评及封存同策略参照。",
                  "- `review-route-audit.json` 原 Kimi 配置、请求、返回模型和复用凭据。",
                  "- `preflight-B-C.json` 与 `trajectory-repair-index.json` 实发策略、前缀及前驱核验。",
                  "- `source-v0.6-readback-after.json` 原封存目录逐文件读回。",
                  "- 正式采用的 Kimi 回执位于 `review-route-aligned/`。",
                  "- `Track-B-v0.6.3-SHA256SUMS.txt` 列出本补跑目录全部文件的 SHA-256。"])
    if "research_readback_sha256" in summary:
        lines.append("- [重点时点回读](research-readback.md) 复核双重复偏好及其原文依据。")
    if "verification" in summary:
        verification = summary["verification"]
        lines.append(f"- `full-regression-final.log` 既有与新增回归 {verification['passed']}/{verification['collected']} 项通过。")
        lines.append("- `verification-receipt.json` 记录完整命令、测试结果和隐私扫描回执。")
    (output / "Track-B-v0.6.3-修复补跑报告.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def missing_text(reason: str, detail: dict[str, Any] | None) -> str:
    if not detail:
        return reason
    initial = [".".join(map(str, issue["field"])) for issue in detail["initial_format_issues"]]
    fields = detail["repair_field_types"]
    if fields.get("supporting_fact") == "list":
        return f"{reason}（补答的 supporting_fact 仍为列表）"
    if initial:
        return f"{reason}（{'、'.join(initial)} 校验失败，补答未获采用）"
    return reason


def run(source: Path, previous: Path, output: Path, workers: int, *, report_only: bool = False) -> None:
    require(not (output.is_relative_to(source) or source.is_relative_to(output)), "REPAIR_OUTPUT_MUST_BE_INDEPENDENT")
    if output.exists() and not (output / "source-v0.6-readback.json").is_file() and any(
            path.name != ".study.lock" for path in output.iterdir()):
        raise RuntimeError(f"OUTPUT_EXISTS_WITHOUT_SOURCE_RECEIPT:{output}")
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    copy_readonly_inputs(source, output)
    source_before = load(output / "source-v0.6-readback.json") if (output / "source-v0.6-readback.json").is_file() else preserve_source_readback(source, output)
    cases, routes, roles, seed, _ = recover_plan(output, previous)
    index = load(source / "folds/strategy-index.json")
    records = strategy_resolutions(source, index, cases, output)
    require_resolved_strategies(output, records)
    review_output = output / "review-route-aligned"
    if not report_only:
        if not (output / "preflight-B-C.json").is_file() or any(
                row["status"] != "PASS" for row in load(output / "preflight-B-C.json")):
            preflight(output, cases, routes, records)
        if not (output / "trajectory-repair-index.json").is_file() or any(
                row["runtime_inspection"]["status"] != "PASS" for row in load(output / "trajectory-repair-index.json")):
            rerun_repaired_trajectories(output, source, cases, routes, records, workers)
    preflight_results, trajectory_results = read_completed_replay(output, cases, routes, records)
    review_path = review_output / "review-repair-results.json"
    if report_only or review_path.is_file():
        # The locally aggregated index contains full nested review receipts and can exceed the per-message limit.
        raw = review_path.read_bytes()
        review_results = parse_json_bytes(raw, max_bytes=32 * 1024 * 1024)
    else:
        review_results = review_repaired(output, source, cases, routes, roles, seed, trajectory_results, workers,
                                         review_output=review_output)
    expected_reviews = {(fold, group, patient, cp, repeat)
                        for fold, group, patient, repeat in trajectory_results for cp in cases[patient].order}
    observed = {(*[row[field] for field in FOLD_KEY], row["repeat"]) for row in review_results}
    require(len(observed) == len(review_results) and observed <= expected_reviews, "REVIEW_INDEX_SCOPE_MISMATCH")
    review_audit = audit_review_receipts(review_output, source, routes, review_results, seed)
    ledger = build_decision_ledger(output, source, cases, records, trajectory_results, review_results)
    expected = {tuple(row[field] for field in FOLD_KEY) for row in ledger["rows"]}
    consistency = repeat_consistency(review_results, expected)
    consistency["sealed_same_strategy_reference"] = sealed_reference(source, expected)
    consistency["jointly_valid_reference"] = jointly_valid_reference(
        consistency, consistency["sealed_same_strategy_reference"]["matched_affected_cells"])
    _replace_receipt(output / "repeat-consistency-repaired.json", consistency)
    _replace_receipt(output / "review-route-audit.json", review_audit)
    verify_source_unchanged(source, output, source_before)
    longitudinal_event_counts = defaultdict(lambda: defaultdict(Counter))
    for row in ledger["rows"]:
        for arm, conclusions in row["longitudinal_review"]["conclusions_by_arm"].items():
            for phenomenon, cell in conclusions.items():
                longitudinal_event_counts[phenomenon][arm][cell["effective_event"]] += 1
    summary = {
        "repair_version": REPAIR_VERSION,
        "status": "COMPLETE",
        "source_package_sha256": source_before["archived_package_sha256"],
        "source_tree_unchanged": True,
        "repaired_folds": list(REPAIRED_FOLDS),
        "repaired_groups": list(REPAIRED_GROUPS),
        "preflight_count": len(preflight_results),
        "trajectory_count": len(trajectory_results),
        "decision_count": ledger["row_count"],
        "common_review_count": ledger["row_count"],
        "common_usable_count": ledger["row_count"] - consistency["missing_review_count"],
        "longitudinal_review_count": ledger["row_count"],
        "longitudinal_complete_count": sum(row["longitudinal_review"]["status"] == "COMPLETE" for row in ledger["rows"]),
        "longitudinal_unavailable_items": sum(len(row["longitudinal_review"]["unavailable_items"]) for row in ledger["rows"]),
        "longitudinal_event_counts": {phenomenon: longitudinal_event_counts[phenomenon]
                                      for phenomenon in sorted(longitudinal_event_counts)},
        "review_reused_request_count": review_audit["reused_request_count"],
        "review_sent_request_count": review_audit["sent_request_count"],
        "review_results": review_path.relative_to(output).as_posix(),
        "review_misaligned_results_preserved": "review-before-route-alignment/review-repair-results.json",
        "repeat_counts": consistency["by_group"],
        "analysis_code_sha256": bytes_hash(Path(__file__).read_bytes()),
        "v06_execution_commit": load(output / "freeze/route-lock.json")["execution_commit"],
        "strategy_sha256": {f"{fold}/{group}": row.get("strategy_sha256") for (fold, group), row in records.items()},
        "completed_at_utc": now(),
    }
    notes = output / "research-readback.md"
    if notes.is_file():
        summary["research_readback_sha256"] = bytes_hash(notes.read_bytes())
    verification_path = output / "verification-receipt.json"
    if verification_path.is_file():
        summary["verification"] = load(verification_path)["full_suite"]
        summary["verification_receipt_sha256"] = bytes_hash(verification_path.read_bytes())
    render_report(output, records, preflight_results, ledger, consistency, summary)
    summary["report_sha256"] = bytes_hash((output / "Track-B-v0.6.3-修复补跑报告.md").read_bytes())
    summary["decision_ledger_sha256"] = bytes_hash((output / "decision-change-ledger.json").read_bytes())
    summary["repeat_consistency_sha256"] = bytes_hash((output / "repeat-consistency-repaired.json").read_bytes())
    summary["review_route_audit_sha256"] = bytes_hash((output / "review-route-audit.json").read_bytes())
    _replace_receipt(output / "repair-run.json", summary)
    write_artifact_manifest(output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("private/track-b-v06"))
    parser.add_argument("--previous", type=Path, help="Optional override for the frozen v0.5 input in plan.json")
    parser.add_argument("--output", type=Path, default=Path("private/track-b-v06-repair-v0.6.3"))
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--report-only", action="store_true", help="Rebuild delivery from saved requests and reviews")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("workers must be positive")
    os.umask(0o077)
    source = args.source.resolve()
    output = private_path(args.output)
    previous = args.previous or Path(load(source / "plan.json")["baseline_data_root"])
    if output.is_relative_to(source) or source.is_relative_to(output):
        parser.error("output must be separate from the sealed source")
    if args.report_only and not output.is_dir():
        parser.error("report-only requires an existing repair directory")
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (output / ".study.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run(source, previous.resolve(), output, args.workers, report_only=args.report_only)


if __name__ == "__main__":
    main()
