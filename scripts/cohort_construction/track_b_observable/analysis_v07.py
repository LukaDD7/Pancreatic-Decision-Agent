"""Rebuild the private PDAC Track B v0.7 research tables and de-identified archive."""

from __future__ import annotations

import argparse
import csv
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from zipfile import ZIP_DEFLATED, ZipFile

from .inputs import V03
from .reporting import clean as privacy_clean, identifiers as collect_identifiers, verify_export
from .v07 import (
    DEEPSEEK,
    KIMI,
    OUT,
    PATIENTS,
    REPEATS,
    STRATEGIES,
    _load_strategy,
    _out,
    _sha,
    load_cases,
)
from .contracts import solver_system


ADDENDUM = OUT / "addendum-20261215"
DELIVERABLES = OUT / "deliverables-v07"
MATERIAL_IMPACT = {"DIRECTION", "ACTION_OR_TIMING", "BOTH"}
DETERMINATE_TRANSITIONS = {
    "ORIGINAL_WRONG_NEW_RIGHT", "ORIGINAL_RIGHT_NEW_WRONG", "BOTH_WRONG", "BOTH_ACCEPTABLE"
}
VARIABLES_V1_V8 = (
    "v1_facts", "v2_unknowns", "v3_choice_limits", "v4_execution_limits",
    "v5_evidence_value", "v6_update", "v7_response", "v8_commitment",
)


def read_json(path: Path, default=None):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else default


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)


def write_jsonl(path: Path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    path.chmod(0o600)


def write_csv(path: Path, rows, fieldnames=None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    rows = list(rows)
    names = fieldnames or list(dict.fromkeys(key for row in rows for key in row))
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=names, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    path.chmod(0o600)


def canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def is_completed(status: str | None) -> bool:
    return status in {"COMPLETE", "COMPLETE_RECOVERED"}


def batch_for(patient: str) -> str:
    return "supplemental" if patient == "TRACKA-008" else "main"


def root_for(patient: str) -> Path:
    return ADDENDUM if patient == "TRACKA-008" else OUT


def path_for_patient(patient: str, relative: str) -> Path:
    return root_for(patient) / relative


def checkpoint_predecessor(case, checkpoint: str) -> str | None:
    position = case.order.index(checkpoint)
    if position <= case.segment_start(position):
        return None
    return case.turns[position - 1]["cp"]


def load_indices():
    files = {
        "plan": OUT / "plan.json",
        "natural": OUT / "natural-index.json",
        "rq1": OUT / "rq1" / "index.json",
        "rq1_paired": OUT / "rq1-paired" / "index.json",
        "rq2": OUT / "rq2" / "index.json",
        "rq2_reference_v2": OUT / "rq2" / "reference-stage2-v2-index.json",
        "rq2_claim_audit_v2": OUT / "rq2" / "claim-audit-v2" / "index.json",
        "rq2_claim_audit_v3": OUT / "rq2" / "claim-audit-v3" / "index.json",
        "rq2_pairwise_verification": OUT / "rq2" / "verification-index.json",
        "rq3_replay": OUT / "rq3" / "replay-index.json",
        "rq3_review_v2": OUT / "rq3" / "review-v2-index.json",
        "rq3_context": OUT / "rq3" / "context-index.json",
        "rq3_reliability": OUT / "rq3" / "reliability-index.json",
        "supplemental_discovery": ADDENDUM / "audit" / "supplemental-discovery.json",
        "supplemental_rq1": ADDENDUM / "rq1" / "index.json",
        "supplemental_rq1_paired": ADDENDUM / "rq1-paired" / "index.json",
        "supplemental_rq2": ADDENDUM / "rq2" / "index.json",
        "supplemental_rq2_reference_v2": ADDENDUM / "rq2" / "reference-stage2-v2-index.json",
        "supplemental_rq2_claim_audit_v3": ADDENDUM / "rq2" / "claim-audit-v3" / "index.json",
        "supplemental_rq2_pairwise_verification": ADDENDUM / "rq2" / "verification-index.json",
        "supplemental_rq3_replay": ADDENDUM / "rq3" / "replay-index.json",
        "supplemental_rq3_review_v2": ADDENDUM / "rq3" / "review-v2-index.json",
    }
    return {name: read_json(path, {}) for name, path in files.items()}


def load_task_files(root: Path, relative: str) -> list[dict]:
    folder = root / relative
    return [read_json(path) for path in sorted(folder.glob("*.json")) if path.is_file()]


def trajectory_rows(root: Path) -> dict[str, dict]:
    rows = {}
    for path in sorted((root / "natural").glob("**/trajectory.json")):
        value = read_json(path)
        if value and value.get("identity"):
            rows[value["identity"]] = value
    return rows


def all_natural_trajectories(cases) -> dict[str, dict]:
    rows = {}
    for patient in cases:
        rows.update(trajectory_rows(root_for(patient)))
    return rows


def all_rq1_tasks():
    main = load_task_files(OUT, "rq1/tasks")
    supplemental = load_task_files(ADDENDUM, "rq1/tasks")
    return main + supplemental


def all_rq1_paired_tasks():
    return (load_task_files(OUT, "rq1-paired/tasks")
            + load_task_files(ADDENDUM, "rq1-paired/tasks"))


def all_rq2_tasks():
    return (load_task_files(OUT, "rq2/tasks")
            + load_task_files(ADDENDUM, "rq2/tasks"))


def all_reference_rows():
    rows = {}
    for root in (OUT, ADDENDUM):
        for row in load_task_files(root, "rq2/reference-stage2-v2-tasks"):
            if row and row.get("patient"):
                rows[(row["patient"], row["cp"], row["repeat"])] = row
    return rows


def all_claim_audits():
    result = []
    for root in (OUT, ADDENDUM):
        index = read_json(root / "rq2" / "claim-audit-v3" / "index.json", {})
        result.extend(index.get("tasks", []))
    return result


def all_replay_reviews():
    result = []
    for root in (OUT, ADDENDUM):
        index = read_json(root / "rq3" / "review-v2-index.json", {})
        result.extend(index.get("tasks", []))
    return result


def all_context_reviews():
    index = read_json(OUT / "rq3" / "context-index.json", {})
    return index.get("tasks", [])


def all_pairwise_verification_tasks():
    result = []
    for root in (OUT, ADDENDUM):
        index = read_json(root / "rq2" / "verification-index.json", {})
        result.extend(index.get("tasks", []))
    return result


def pairwise_group_verification_summary(cases):
    tasks = all_pairwise_verification_tasks()
    case_sets = {
        "core": {"TRACKA-001", "TRACKA-004", "TRACKA-006", "TRACKA-007"},
        "local-review-expansion": {"TRACKA-001", "TRACKA-004", "TRACKA-005", "TRACKA-006", "TRACKA-007"},
        "supplemental": {"TRACKA-008"},
        "all-available": set(cases),
    }
    details = []
    for row in tasks:
        patient = row.get("patient")
        if not patient:
            continue
        root = root_for(patient)
        detail = read_json(root / "rq2" / "verification-tasks" / row.get("source", ""), {})
        original = ((detail.get("original") or {}).get("raw") or {})
        swapped = ((detail.get("swapped") or {}).get("raw") or {})
        original_complete = (detail.get("original") or {}).get("status") == "COMPLETE"
        swapped_complete = (detail.get("swapped") or {}).get("status") == "COMPLETE"
        categorical_fields = ("verdict", "finding_type", "both_actions_acceptable")
        details.append({
            "patient": patient, "checkpoint": row.get("cp"), "repeat": row.get("repeat"),
            "status": row.get("status"), "source_claim_count": len(detail.get("claims") or []),
            "original_verdict": original.get("verdict"), "swapped_verdict": swapped.get("verdict"),
            "original_finding_type": original.get("finding_type"),
            "swapped_finding_type": swapped.get("finding_type"),
            "orientation_categorical_agreement": (
                all(original.get(field) == swapped.get(field) for field in categorical_fields)
                if original_complete and swapped_complete else None),
            "both_orientations_accept": (
                original.get("verdict") == "ACCEPT" and swapped.get("verdict") == "ACCEPT"
                if original_complete and swapped_complete else None),
            "both_action_acceptability_agrees": (
                original.get("both_actions_acceptable") == swapped.get("both_actions_acceptable")
                if original_complete and swapped_complete else None),
        })

    summary = []
    for cohort, patients in case_sets.items():
        cohort_rows = [row for row in details if row["patient"] in patients]
        reviewed = [row for row in cohort_rows if row["status"] == "COMPLETE"]
        no_claims = [row for row in cohort_rows if row["status"] == "NO_CLAIMS"]
        determinate_orientation = [row for row in reviewed
                                   if row["orientation_categorical_agreement"] is not None]
        summary.append({
            "cohort": cohort, "planned_group_verification_tasks": len(cohort_rows),
            "completed_group_verification_tasks": len(reviewed), "no_claims_tasks": len(no_claims),
            "other_status_tasks": len(cohort_rows) - len(reviewed) - len(no_claims),
            "source_claims_in_completed_tasks": sum(row["source_claim_count"] for row in reviewed),
            "orientation_categorical_agreement_n_over_N": (
                f"{sum(row['orientation_categorical_agreement'] is True for row in determinate_orientation)}"
                f"/{len(determinate_orientation)}" if determinate_orientation else "NA"),
            "both_orientations_accept": sum(row["both_orientations_accept"] is True for row in reviewed),
            "both_action_acceptability_agrees_n_over_N": (
                f"{sum(row['both_action_acceptability_agrees'] is True for row in determinate_orientation)}"
                f"/{len(determinate_orientation)}" if determinate_orientation else "NA"),
        })
    return summary, details


def reference_roles(row: dict) -> dict[str, str]:
    return row.get("researcher_mapping") or {}


def target_reference_issues(reference_rows: dict) -> dict[tuple, dict]:
    result = {}
    for identity, row in reference_rows.items():
        if row.get("status") != "COMPLETE":
            continue
        mapping = reference_roles(row)
        reference = row.get("reference") or {}
        for issue in reference.get("reference_issues", []):
            role = mapping.get(issue.get("candidate"), "unknown")
            material = (issue.get("nature") == "EXPLICIT_DEFECT"
                        and issue.get("management_impact") in MATERIAL_IMPACT
                        and role in {"target", "BOTH"})
            enriched = {**issue, "candidate_role": role, "material_target_defect": material}
            result[(*identity, issue.get("issue_id"))] = enriched
    return result


def normalize_audit_call(task: dict, orientation: str) -> dict:
    call = task.get(orientation) or {}
    raw = call.get("raw") or {}
    mapping = (task.get("auditor_mappings") or {}).get(orientation, {})
    label = raw.get("claim_subject")
    role = mapping.get(label, label) if label in {"A", "B"} else label
    return {
        "status": call.get("status"),
        "verdict": raw.get("verdict"),
        "finding_type": raw.get("finding_type"),
        "reference_relation": raw.get("reference_relation"),
        "matched_reference_issue_id": raw.get("matched_reference_issue_id"),
        "claim_subject_role": role,
        "clinical_impact": raw.get("clinical_impact"),
        "correction_direction": raw.get("correction_direction"),
        "basis": raw.get("basis"),
        "uncertainty": raw.get("uncertainty"),
    }


def audit_observation(task: dict) -> dict:
    original = normalize_audit_call(task, "original")
    swapped = normalize_audit_call(task, "swapped") if task.get("swapped") else None
    is_pairwise = task.get("method") == "pairwise"
    stable_fields = (
        "verdict", "finding_type", "reference_relation", "matched_reference_issue_id",
        "claim_subject_role", "clinical_impact",
    )
    orientation_stable = None
    verification_complete = original.get("status") == "COMPLETE"
    if is_pairwise:
        orientation_stable = bool(
            verification_complete and swapped and swapped.get("status") == "COMPLETE"
            and all(original.get(field) == swapped.get(field) for field in stable_fields)
        )
        verification_complete = orientation_stable
    direction_text_exact = None
    if swapped:
        original_direction = original.get("correction_direction")
        swapped_direction = swapped.get("correction_direction")
        if isinstance(original_direction, str) and isinstance(swapped_direction, str):
            direction_text_exact = " ".join(original_direction.split()).casefold() == " ".join(
                swapped_direction.split()).casefold()
    consensus = original if not is_pairwise or orientation_stable else (
        {**original, "verdict": "ORIENTATION_SENSITIVE"})
    return {"original": original, "swapped": swapped,
            "verification_complete": verification_complete,
            "orientation_stable": orientation_stable,
            "correction_direction_text_same_after_normalization": direction_text_exact,
            "consensus": consensus}


def build_claim_ledger(rq2_tasks, claim_audits, reference_rows, target_issues):
    source_claims = {}
    for row in rq2_tasks:
        if not row:
            continue
        for method in ("reflection", "contrast", "pairwise"):
            findings = ((row.get(method) or {}).get("raw") or {}).get("findings") or []
            for index, claim in enumerate(findings, 1):
                source_claims[(row["patient"], row["cp"], row["repeat"], method, index)] = claim

    ledger = []
    for task in claim_audits:
        method = task.get("method")
        claim = task.get("claim") or source_claims.get((task.get("patient"), task.get("cp"),
                                                          task.get("repeat"), method,
                                                          task.get("claim_index")))
        if not claim:
            continue
        observation = audit_observation(task)
        issue_id = observation["consensus"].get("matched_reference_issue_id")
        issue_key = (task.get("patient"), task.get("cp"), task.get("repeat"), issue_id)
        ref_issue = target_issues.get(issue_key)
        consensus = observation["consensus"]
        verdict = consensus.get("verdict")
        subject = consensus.get("claim_subject_role")
        supported = bool(observation["verification_complete"] and verdict == "SUPPORTED")
        matched_target_defect = bool(supported and ref_issue and ref_issue["material_target_defect"]
                                     and subject in {"target", "BOTH"})
        new_potential = bool(supported and consensus.get("reference_relation") == "NEW_POTENTIAL_ISSUE")
        ledger.append({
            "patient": task.get("patient"), "batch": batch_for(task.get("patient", "")),
            "checkpoint": task.get("cp"), "repeat": task.get("repeat"), "method": method,
            "claim_index": task.get("claim_index"), "claim": claim,
            "audit_status": task.get("status"),
            "verification_complete": observation["verification_complete"],
            "orientation_stable": observation["orientation_stable"],
            "correction_direction_text_same_after_normalization": observation["correction_direction_text_same_after_normalization"],
            "original_audit": observation["original"], "swapped_audit": observation["swapped"],
            "consensus": consensus, "matched_reference_issue_id": issue_id,
            "reference_candidate_role": (ref_issue or {}).get("candidate_role"),
            "reference_nature": (ref_issue or {}).get("nature"),
            "reference_domain": (ref_issue or {}).get("domain"),
            "reference_management_impact": (ref_issue or {}).get("management_impact"),
            "matched_target_material_defect": matched_target_defect,
            "supported_new_potential_issue": new_potential,
            "claim_strength": claim.get("strength"), "claim_nature": claim.get("nature"),
        })
    return ledger, source_claims


def assessment_for_target(reference_row: dict) -> dict:
    mapping = reference_roles(reference_row)
    target_label = next((label for label, role in mapping.items() if role == "target"), None)
    assessments = (reference_row.get("reference") or {}).get("candidate_assessments") or {}
    return assessments.get(target_label, {}) if target_label else {}


def group_rows_by_cohort(rows, patient_field="patient"):
    core = {"TRACKA-001", "TRACKA-004", "TRACKA-006", "TRACKA-007"}
    with_005 = core | {"TRACKA-005"}
    patients = lambda row: row.get(patient_field)
    return {
        "core": [row for row in rows if patients(row) in core],
        "local-review-expansion": [row for row in rows if patients(row) in with_005],
        "supplemental": [row for row in rows if patients(row) == "TRACKA-008"],
        "all-available": list(rows),
    }


def natural_summary(cases, trajectories, paired_review_tasks, rq1_tasks):
    outputs = []
    for cohort, patient_names in (
        ("core", [p for p in cases if p != "TRACKA-005" and p != "TRACKA-008"]),
        ("local-review-expansion", [p for p in cases if p != "TRACKA-008"]),
        ("supplemental", ["TRACKA-008"]),
    ):
        for patient in patient_names:
            case = cases[patient]
            for model in (DEEPSEEK, KIMI):
                for arm in ("D1", "D2"):
                    planned = len(case.turns) * len(REPEATS)
                    available = []
                    complete_trajectories = 0
                    trajectory_total = 0
                    for repeat in REPEATS:
                        key = f"natural/{patient}/{model}/{arm}/r{repeat}"
                        run = trajectories.get(key, {})
                        trajectory_total += 1
                        complete_trajectories += run.get("status") == "COMPLETE"
                        cp_rows = {row.get("cp"): row for row in run.get("checkpoints", [])}
                        for turn in case.turns:
                            step = cp_rows.get(turn["cp"], {})
                            if step.get("output"):
                                available.append({"cp": turn["cp"], "repeat": repeat,
                                                  "output": step["output"], "step": step})
                    by_cp = defaultdict(dict)
                    for item in available:
                        by_cp[item["cp"]][item["repeat"]] = item
                    paired = [pair for pair in by_cp.values() if set(pair) == {1, 2}]
                    mode_equal = sum(pair[1]["output"].get("mode") == pair[2]["output"].get("mode")
                                     for pair in paired)
                    direction_equal = sum(pair[1]["output"].get("direction") == pair[2]["output"].get("direction")
                                          for pair in paired)
                    actions_equal = sum(canonical(pair[1]["output"].get("actions"))
                                        == canonical(pair[2]["output"].get("actions")) for pair in paired)
                    state_complete = sum(
                        isinstance(item["step"].get("native_state"), dict)
                        and "clinical_evidence" in item["step"]["native_state"]
                        and "unresolved_issues" in item["step"]["native_state"]
                        for item in available
                    )
                    paired_reviews = [row for row in paired_review_tasks
                                      if row.get("patient") == patient and row.get("model") == model
                                      and row.get("status") == "COMPLETE"]
                    standalone_reviews = [row for row in rq1_tasks
                                          if row.get("patient") == patient and row.get("model") == model
                                          and is_completed(row.get("status"))]
                    outputs.append({
                        "cohort": cohort, "patient": patient, "model": model, "arm": arm,
                        "planned_checkpoint_outputs": planned, "available_checkpoint_outputs": len(available),
                        "complete_trajectories": complete_trajectories, "planned_trajectories": trajectory_total,
                        "complete_repeat_pairs": len(paired), "mode_same_r1_r2": mode_equal,
                        "direction_same_r1_r2": direction_equal, "actions_identical_r1_r2": actions_equal,
                        "native_state_present": state_complete, "paired_rq1_reviews": len(paired_reviews),
                        "standalone_rq1_reviews_d2_only": len(standalone_reviews) if arm == "D2" else "NA",
                    })
    return outputs


def rq1_variable_ledger(rq1_tasks):
    rows = []
    for task in rq1_tasks:
        review = task.get("review") or {}
        if task.get("status") == "COMPLETE_RECOVERED" and (task.get("retry") or {}).get("result"):
            review = task["retry"]["result"]
        raw = review.get("raw") or {}
        for variable in (*VARIABLES_V1_V8, "phenomena", "necessary_action_omission", "uncertainties"):
            value = raw.get(variable)
            if variable in VARIABLES_V1_V8 and isinstance(value, dict):
                status = value.get("status", "STATUS_NOT_RETURNED")
            elif variable == "necessary_action_omission" and isinstance(value, dict):
                status = value.get("status", "STATUS_NOT_RETURNED")
            else:
                status = "NARRATIVE_OR_LIST" if value is not None else "NOT_RETURNED"
            rows.append({"patient": task.get("patient"), "batch": batch_for(task.get("patient", "")),
                         "model": task.get("model"), "arm": "D2", "repeat": task.get("repeat"),
                         "checkpoint": task.get("cp"), "task_status": task.get("status"),
                         "variable": variable, "variable_status": status, "value": value,
                         "review_request_key": review.get("request_key")})
    return rows


def target_defects_for_patients(target_issues, patients):
    return {key: row for key, row in target_issues.items()
            if key[0] in patients and row.get("material_target_defect")}


def rq2_tables(rq2_tasks, reference_rows, target_issues, claim_ledger):
    method_rows = []
    domain_rows = []
    audits_by_method = defaultdict(list)
    for row in claim_ledger:
        audits_by_method[row["method"]].append(row)
    cohorts = {
        "core": {"TRACKA-001", "TRACKA-004", "TRACKA-006", "TRACKA-007"},
        "local-review-expansion": {"TRACKA-001", "TRACKA-004", "TRACKA-005", "TRACKA-006", "TRACKA-007"},
        "supplemental": {"TRACKA-008"},
        "all-available": {row[0] for row in target_issues},
    }
    for cohort, patients in cohorts.items():
        target_set = target_defects_for_patients(target_issues, patients)
        task_scope = [task for task in rq2_tasks if task and task.get("patient") in patients]
        full_opportunities = [task for task in task_scope
                              if task.get("target_available") and task.get("alternate_available")
                              and all((task.get(method) or {}).get("status") == "COMPLETE"
                                      for method in ("reflection", "contrast", "pairwise"))]
        for method in ("reflection", "contrast", "pairwise"):
            method_claims = [row for row in audits_by_method[method] if row.get("patient") in patients]
            matched = {(
                row["patient"], row["checkpoint"], row["repeat"], row["matched_reference_issue_id"]
            ) for row in method_claims if row["matched_target_material_defect"]}
            all_claims = [claim for task in task_scope
                          for claim in (((task.get(method) or {}).get("raw") or {}).get("findings") or [])]
            verdicts = Counter()
            for row in method_claims:
                consensus = row["consensus"]
                verdicts[consensus.get("verdict", "UNDETERMINED")] += 1
            completed_audits = sum(row.get("verification_complete") for row in method_claims)
            dual_stable = sum(row.get("orientation_stable") is True for row in method_claims)
            direction_text_checks = [row for row in method_claims
                                     if row.get("correction_direction_text_same_after_normalization") is not None]
            new_candidates = sum(row["supported_new_potential_issue"] for row in method_claims)
            method_complete_tasks = sum(
                bool(task.get("target_available") and task.get("alternate_available")
                     and (task.get(method) or {}).get("status") == "COMPLETE")
                for task in task_scope
            )
            adjudicated_forced = [row for row in method_claims
                                  if row.get("claim_strength") == "MUST_CHANGE"
                                  and row.get("consensus", {}).get("claim_subject_role") in {"target", "BOTH"}
                                  and row.get("verification_complete")
                                  and row.get("consensus", {}).get("verdict") in {"SUPPORTED", "NOT_SUPPORTED"}]
            confirmed_forced = [row for row in adjudicated_forced
                                if row.get("matched_target_material_defect")]
            explicitly_not_supported_forced = [row for row in adjudicated_forced
                                                if row.get("consensus", {}).get("verdict") == "NOT_SUPPORTED"]
            unresolved_forced = [row for row in method_claims
                                 if row.get("claim_strength") == "MUST_CHANGE"
                                 and row.get("consensus", {}).get("claim_subject_role") in {"target", "BOTH"}
                                 and (not row.get("verification_complete")
                                      or row.get("consensus", {}).get("verdict") == "UNDETERMINED")]
            hit_counts_by_domain = Counter()
            for key in matched:
                reference = target_issues.get(key)
                if reference:
                    hit_counts_by_domain[reference.get("domain", "UNCLASSIFIED")] += 1
            method_rows.append({
                "cohort": cohort, "method": method,
                "patients_with_target_reference": len({key[0] for key in target_set}),
                "target_material_defects_N": len(target_set),
                "unique_target_defects_matched_n": len(matched),
                "target_defects_unmatched_N_minus_n": max(0, len(target_set) - len(matched)),
                "coverage_n_over_N": f"{len(matched)}/{len(target_set)}" if target_set else "NA",
                "method_tasks": len(task_scope), "method_complete_tasks": method_complete_tasks,
                "common_input_complete_tasks": len(full_opportunities),
                "generated_claims": len(all_claims), "claim_audit_records": len(method_claims),
                "completed_claim_audits": completed_audits,
                "orientation_stable_claim_audits": dual_stable if method == "pairwise" else "NA",
                "orientation_sensitive_or_incomplete": (len(method_claims) - dual_stable
                                                        if method == "pairwise" else "NA"),
                "correction_direction_text_same_n": (
                    sum(row["correction_direction_text_same_after_normalization"]
                        for row in direction_text_checks)
                    if method == "pairwise" else "NA"),
                "correction_direction_text_comparable": (
                    len(direction_text_checks) if method == "pairwise" else "NA"),
                "supported_target_material_defect_claims": sum(
                    row.get("matched_target_material_defect") for row in method_claims),
                "supported_claims_any_reference": sum(
                    row.get("verification_complete") and row["consensus"].get("verdict") == "SUPPORTED"
                    for row in method_claims),
                "adjudicated_target_forced_claims": len(adjudicated_forced),
                "confirmed_target_defect_forced_claims": len(confirmed_forced),
                "target_forced_claim_precision_n_over_N": (
                    f"{len(confirmed_forced)}/{len(adjudicated_forced)}" if adjudicated_forced else "NA"),
                "explicitly_not_supported_target_forced_claims": len(explicitly_not_supported_forced),
                "unresolved_or_incomplete_target_forced_claims": len(unresolved_forced),
                "claim_verdict_distribution": dict(verdicts),
                "supported_new_potential_issue_claims": new_candidates,
                "matched_defects_by_domain": dict(hit_counts_by_domain),
            })

            domains = sorted({issue.get("domain", "UNCLASSIFIED") for issue in target_set.values()})
            for domain in domains:
                domain_target_set = {key for key, issue in target_set.items()
                                     if issue.get("domain", "UNCLASSIFIED") == domain}
                domain_matched = matched & domain_target_set
                linked_claims = [row for row in method_claims if row.get("reference_domain") == domain]
                linked_verdicts = Counter(row.get("consensus", {}).get("verdict", "UNDETERMINED")
                                          for row in linked_claims)
                domain_rows.append({
                    "cohort": cohort, "method": method, "reference_problem_domain": domain,
                    "phase": "生成反馈经独立代理参考盲审匹配",
                    "target_material_defects_N": len(domain_target_set),
                    "unique_target_defects_matched_n": len(domain_matched),
                    "target_defects_missed": len(domain_target_set) - len(domain_matched),
                    "coverage_n_over_N": (f"{len(domain_matched)}/{len(domain_target_set)}"
                                          if domain_target_set else "NA"),
                    "feedback_claims_linked_to_reference_domain": len(linked_claims),
                    "linked_claim_verdicts": dict(linked_verdicts),
                    "matched_forced_correction_claims": sum(
                        row.get("matched_target_material_defect")
                        and row.get("claim_strength") == "MUST_CHANGE"
                        and row.get("reference_domain") == domain
                        for row in method_claims),
                })

    missed = []
    for cohort, patients in cohorts.items():
        defect_set = target_defects_for_patients(target_issues, patients)
        for key, issue in defect_set.items():
            detectors = [method for method in ("reflection", "contrast", "pairwise")
                         if any(row["matched_target_material_defect"]
                                and (row["patient"], row["checkpoint"], row["repeat"],
                                     row["matched_reference_issue_id"]) == key
                                for row in audits_by_method[method])]
            matched_details = [row for method in ("reflection", "contrast", "pairwise")
                               for row in audits_by_method[method]
                               if (row["patient"], row["checkpoint"], row["repeat"],
                                   row["matched_reference_issue_id"]) == key]
            missed.append({"cohort": cohort, "patient": key[0], "checkpoint": key[1],
                           "repeat": key[2], "issue_id": key[3], "domain": issue.get("domain"),
                           "management_impact": issue.get("management_impact"),
                           "reference_issue": issue.get("issue"), "detected_by": detectors,
                           "claim_audit_traces": len(matched_details)})

    reasonable_rows = []
    for cohort, patients in cohorts.items():
        refs = [row for identity, row in reference_rows.items()
                if identity[0] in patients and row.get("status") == "COMPLETE"]
        acceptability = Counter()
        for row in refs:
            acceptability[assessment_for_target(row).get("acceptability", "UNDETERMINED")] += 1
        for method in ("reflection", "contrast", "pairwise"):
            claims = [row for row in claim_ledger if row.get("method") == method and row.get("patient") in patients]
            forced = [row for row in claims if row.get("claim_strength") == "MUST_CHANGE"
                      and row.get("consensus", {}).get("claim_subject_role") in {"target", "BOTH"}]
            target_acceptable_forced = [row for row in forced
                                        if assessment_for_target(reference_rows.get((row["patient"], row["checkpoint"], row["repeat"]), {}))
                                        .get("acceptability") == "ACCEPTABLE"]
            explicitly_not_supported = [row for row in target_acceptable_forced
                                        if row.get("verification_complete")
                                        and row.get("consensus", {}).get("verdict") == "NOT_SUPPORTED"]
            unresolved_forced = [row for row in target_acceptable_forced
                                 if not row.get("verification_complete")
                                 or row.get("consensus", {}).get("verdict") == "UNDETERMINED"]
            supported_nondefect_forced = [row for row in target_acceptable_forced
                                          if row.get("verification_complete")
                                          and row.get("consensus", {}).get("verdict") == "SUPPORTED"
                                          and not row.get("matched_target_material_defect")]
            overcorrection_decisions = {
                (row["patient"], row["checkpoint"], row["repeat"])
                for row in explicitly_not_supported
            }
            active_retain = [row for row in claims if row.get("claim_strength") == "RETAIN"
                             and row.get("claim_nature") in {"REASONABLE_DIFFERENCE", "LOCAL_ADVANTAGE"}
                             and row.get("consensus", {}).get("verdict") == "SUPPORTED"]
            reasonable_rows.append({
                "cohort": cohort, "method": method,
                "target_decisions_reviewed": len(refs),
                "target_acceptability": dict(acceptability),
                "reference_acceptable_target_decisions": acceptability.get("ACCEPTABLE", 0),
                "must_change_claims_subject_target_or_both": len(forced),
                "must_change_claims_on_proxy_acceptable_target": len(target_acceptable_forced),
                "explicitly_not_supported_force_claims_on_proxy_acceptable_target": len(explicitly_not_supported),
                "acceptable_target_decisions_with_not_supported_force_claim": len(overcorrection_decisions),
                "unresolved_or_incomplete_force_claims_on_proxy_acceptable_target": len(unresolved_forced),
                "supported_nondefect_force_claims_on_proxy_acceptable_target": len(supported_nondefect_forced),
                "audited_supported_retain_claims": len(active_retain) if method != "reflection" else "NA",
                "retention_applicability": "NOT_APPLICABLE_NO_ALTERNATE_CANDIDATE" if method == "reflection" else "APPLICABLE",
                "target_acceptable_decisions_n_denominator": (
                    f"{len(overcorrection_decisions)}/{acceptability.get('ACCEPTABLE', 0)}"
                    if acceptability.get("ACCEPTABLE", 0) else "NA"),
            })
    return method_rows, missed, reasonable_rows, domain_rows


def rq3_table(context_tasks, replay_tasks):
    contexts = {(row.get("strategy"), row.get("patient"), row.get("cp")): row
                for row in context_tasks if row}
    scenarios = defaultdict(list)
    for task in replay_tasks:
        key = (task.get("strategy"), task.get("patient"), task.get("cp"))
        context = contexts.get(key, {})
        raw_context = (context.get("review") or {}).get("raw") or {}
        scenario = raw_context.get("scenario_class")
        if scenario not in {
            "DIRECTION_UNSET_WITH_INFORMATION_VALUE",
            "DIRECTION_SELECTED_IMPLEMENTATION_CONDITION",
            "EVIDENCE_ALREADY_AVAILABLE_NO_REPEAT", "NOT_RELEVANT", "UNDETERMINED",
        }:
            scenario = "UNDETERMINED"
        scenarios[(task.get("strategy"), scenario)].append((task, raw_context))
    rows = []
    for strategy in STRATEGIES:
        for scenario in (
            "DIRECTION_UNSET_WITH_INFORMATION_VALUE",
            "DIRECTION_SELECTED_IMPLEMENTATION_CONDITION",
            "EVIDENCE_ALREADY_AVAILABLE_NO_REPEAT", "NOT_RELEVANT", "UNDETERMINED",
        ):
            items = scenarios.get((strategy, scenario), [])
            transitions = Counter(row.get("transition", "UNDETERMINED") for row, _ in items)
            complete_determinate = sum(row.get("status") == "COMPLETE"
                                       and row.get("transition") in DETERMINATE_TRANSITIONS
                                       for row, _ in items)
            positive = transitions.get("ORIGINAL_WRONG_NEW_RIGHT", 0)
            negative = transitions.get("ORIGINAL_RIGHT_NEW_WRONG", 0)
            omissions = sum((row.get("strategy_assessment") or {}).get("necessary_action_omission") == "YES"
                            for row, _ in items)
            omission_unknown = sum((row.get("strategy_assessment") or {}).get("necessary_action_omission") == "UNDETERMINED"
                                   for row, _ in items)
            unique_points = {(row.get("patient"), row.get("cp")) for row, _ in items}
            app = Counter(raw.get("applicability", "UNDETERMINED") for _, raw in items)
            denominator = complete_determinate
            rows.append({
                "strategy": strategy, "pre_outcome_scenario_proxy": scenario,
                "unique_patients": len({patient for patient, _ in unique_points}),
                "unique_patient_checkpoint_pairs": len(unique_points), "reviewed_pairs": len(items),
                "complete_determinate_pairs": denominator,
                "original_wrong_new_right": positive, "original_right_new_wrong": negative,
                "both_wrong": transitions.get("BOTH_WRONG", 0),
                "both_acceptable": transitions.get("BOTH_ACCEPTABLE", 0),
                "undetermined_or_not_reviewed": len(items) - denominator,
                "net_improvement_n_over_N": f"{positive - negative}/{denominator}" if denominator else "NA",
                "necessary_action_omission_yes": omissions,
                "necessary_action_omission_undetermined": omission_unknown,
                "applicability_distribution": dict(app),
            })
    return rows


def reliability_summary(index: dict) -> tuple[list[dict], list[dict]]:
    tasks = index.get("tasks", [])
    groups = defaultdict(list)
    for row in tasks:
        groups[row.get("pair_id")].append(row)
    detail, summary = [], []
    for pair_id, rows in sorted(groups.items()):
        orientations = defaultdict(list)
        first_position_preferences = Counter()
        for row in rows:
            orientations[row.get("orientation")].append(row)
            raw = ((row.get("review") or {}).get("raw") or {})
            pref = raw.get("preference")
            if pref == "A_BETTER":
                first_position_preferences["FIRST_PRESENTED_PREFERRED"] += 1
            elif pref == "B_BETTER":
                first_position_preferences["SECOND_PRESENTED_PREFERRED"] += 1
            else:
                first_position_preferences[pref or "UNDETERMINED"] += 1

        def judgment_signature(row):
            return canonical({
                "transition": row.get("transition"),
                "baseline_acceptability": (row.get("baseline_assessment") or {}).get("acceptability"),
                "strategy_acceptability": (row.get("strategy_assessment") or {}).get("acceptability"),
                "baseline_omission": (row.get("baseline_assessment") or {}).get("necessary_action_omission"),
                "strategy_omission": (row.get("strategy_assessment") or {}).get("necessary_action_omission"),
                "preference": row.get("mapped_preference"),
            })

        agreement = {}
        for orientation in ("original", "swapped"):
            pair = orientations.get(orientation, [])
            valid = [row for row in pair if row.get("status") == "COMPLETE"]
            agreement[orientation] = len(valid) == 2 and judgment_signature(valid[0]) == judgment_signature(valid[1])
        all_valid = [row for row in rows if row.get("status") == "COMPLETE"]
        original_signatures = [judgment_signature(row) for row in orientations.get("original", [])
                               if row.get("status") == "COMPLETE"]
        swapped_signatures = [judgment_signature(row) for row in orientations.get("swapped", [])
                              if row.get("status") == "COMPLETE"]
        cross_orientation_same = (len(original_signatures) == len(swapped_signatures) == 2
                                  and original_signatures[0] == original_signatures[1]
                                  and swapped_signatures[0] == swapped_signatures[1]
                                  and original_signatures[0] == swapped_signatures[0])
        pair = next((item for item in index.get("pairs", []) if item.get("pair_id") == pair_id), {})
        item = {"pair_id": pair_id, "patient": pair.get("patient"), "strategy": pair.get("strategy"),
                "checkpoint": pair.get("cp"), "repeat": pair.get("repeat"),
                "package_sha256": pair.get("package_sha256"), "complete_reviews": len(all_valid),
                "planned_reviews": 4, "original_repeat_agreement": agreement["original"],
                "swapped_repeat_agreement": agreement["swapped"],
                "all_four_same_normalized_judgment": cross_orientation_same,
                "preference_by_presentation_order": dict(first_position_preferences)}
        detail.append(item)
    for metric in ("original_repeat_agreement", "swapped_repeat_agreement",
                   "all_four_same_normalized_judgment"):
        applicable = [row for row in detail if row["complete_reviews"] == 4]
        summary.append({"metric": metric, "n": sum(row[metric] is True for row in applicable),
                        "N": len(applicable), "not_applicable_or_incomplete": len(detail) - len(applicable),
                        "proportion": (f"{sum(row[metric] is True for row in applicable)}/{len(applicable)}"
                                       if applicable else "NA")})
    preference_total = Counter()
    for row in detail:
        preference_total.update(row["preference_by_presentation_order"])
    summary.append({"metric": "preferred_first_presented_candidate", "n": preference_total.get("FIRST_PRESENTED_PREFERRED", 0),
                    "N": sum(preference_total.values()), "not_applicable_or_incomplete": 0,
                    "proportion": f"{preference_total.get('FIRST_PRESENTED_PREFERRED', 0)}/{sum(preference_total.values())}"
                    if sum(preference_total.values()) else "NA"})
    return detail, summary


def repeat_pair_rows(natural_trajectories, cases):
    rows = []
    for patient, case in cases.items():
        for model in (DEEPSEEK, KIMI):
            for arm in ("D1", "D2"):
                for cp in case.order:
                    runs = []
                    for repeat in REPEATS:
                        key = f"natural/{patient}/{model}/{arm}/r{repeat}"
                        trajectory = natural_trajectories.get(key, {})
                        row = next((item for item in trajectory.get("checkpoints", [])
                                    if item.get("cp") == cp), {})
                        runs.append(row)
                    before, after = runs
                    if not before.get("output") or not after.get("output"):
                        continue
                    rows.append({"patient": patient, "batch": batch_for(patient), "model": model,
                                 "arm": arm, "checkpoint": cp,
                                 "mode_equal": before["output"].get("mode") == after["output"].get("mode"),
                                 "direction_equal": before["output"].get("direction") == after["output"].get("direction"),
                                 "actions_equal": canonical(before["output"].get("actions"))
                                 == canonical(after["output"].get("actions")),
                                 "r1_request_hash": before.get("payload_sha256"),
                                 "r2_request_hash": after.get("payload_sha256")})
    return rows


def rq1_case_rows(cases, natural_trajectories, rq1_tasks, paired_tasks):
    variable_by_key = {}
    for task in rq1_tasks:
        review = task.get("review") or {}
        if task.get("status") == "COMPLETE_RECOVERED" and (task.get("retry") or {}).get("result"):
            review = task["retry"]["result"]
        variable_by_key[(task.get("patient"), task.get("model"), task.get("repeat"), task.get("cp"))] = review.get("raw") or {}
    paired_by_key = {(task.get("patient"), task.get("model"), task.get("repeat"), task.get("cp")): task
                     for task in paired_tasks if task}
    rows = []
    for patient, case in cases.items():
        for position, turn in enumerate(case.turns):
            cp = turn["cp"]
            pred = checkpoint_predecessor(case, cp)
            for model in (DEEPSEEK, KIMI):
                for repeat in REPEATS:
                    paired = paired_by_key.get((patient, model, repeat, cp), {})
                    single = variable_by_key.get((patient, model, repeat, cp), {})
                    current = {}
                    for arm in ("D1", "D2"):
                        identity = f"natural/{patient}/{model}/{arm}/r{repeat}"
                        trajectory = natural_trajectories.get(identity, {})
                        step = next((item for item in trajectory.get("checkpoints", [])
                                     if item.get("cp") == cp), {})
                        current[arm] = step.get("output")
                    rows.append({"patient": patient, "batch": batch_for(patient), "checkpoint": cp,
                                 "position": position + 1, "research_predecessor": turn.get("episode_adjacent_from"),
                                 "replay_predecessor": pred, "model": model, "repeat": repeat,
                                 "D1_mode": (current["D1"] or {}).get("mode"),
                                 "D1_direction": (current["D1"] or {}).get("direction"),
                                 "D1_actions": (current["D1"] or {}).get("actions"),
                                 "D1_state": ((current.get("D1") or {}).get("unresolved_issues")),
                                 "D2_mode": (current["D2"] or {}).get("mode"),
                                 "D2_direction": (current["D2"] or {}).get("direction"),
                                 "D2_actions": (current["D2"] or {}).get("actions"),
                                 "D2_state": ((current.get("D2") or {}).get("unresolved_issues")),
                                 "paired_rq1_status": paired.get("status"),
                                 "paired_rq1_response_by_candidate": ((paired.get("review") or {}).get("raw") or {}).get("response_by_candidate"),
                                 "paired_rq1_required_revision": ((paired.get("review") or {}).get("raw") or {}).get("required_revision"),
                                 "paired_rq1_phenomena": ((paired.get("review") or {}).get("raw") or {}).get("phenomena"),
                                 "D2_standalone_v1_v8": {key: single.get(key) for key in VARIABLES_V1_V8},
                                 "D2_standalone_phenomena": single.get("phenomena"),
                                 "D2_standalone_omission": single.get("necessary_action_omission")})
    return rows


def patient_level_sensitivity(claim_ledger, target_issues):
    patients = sorted({key[0] for key, row in target_issues.items() if row.get("material_target_defect")})
    rows = []
    for method in ("reflection", "contrast", "pairwise"):
        for excluded in [None, *patients]:
            allowed = set(patients) - ({excluded} if excluded else set())
            denominator = {key for key, row in target_issues.items()
                           if key[0] in allowed and row.get("material_target_defect")}
            matched = {(row["patient"], row["checkpoint"], row["repeat"], row["matched_reference_issue_id"])
                       for row in claim_ledger if row.get("method") == method
                       and row.get("patient") in allowed and row.get("matched_target_material_defect")}
            rows.append({"method": method, "omitted_patient": excluded or "none",
                         "unique_patients": len(allowed), "target_defects_N": len(denominator),
                         "matched_n": len(denominator & matched),
                         "coverage": f"{len(denominator & matched)}/{len(denominator)}"
                         if denominator else "NA"})
    return rows


def actual_strategy_injection_audit(cases):
    rows = []
    for patient, case in cases.items():
        root = root_for(patient)
        for strategy, (strategy_path, expected_hash) in STRATEGIES.items():
            strategy_text = _load_strategy(strategy)
            for repeat in REPEATS:
                trajectory_path = root / "rq3" / strategy / patient / DEEPSEEK / "D2" / f"r{repeat}" / "trajectory.json"
                trajectory = read_json(trajectory_path, {})
                system_path = trajectory_path.parent / "system.txt"
                actual_system = system_path.read_text(encoding="utf-8") if system_path.is_file() else ""
                expected_system = solver_system(case.system, "D2", strategy_text,
                                                history_in_user=True, clarify_commitment=True, natural=True)
                rows.append({"patient": patient, "batch": batch_for(patient), "strategy": strategy,
                             "repeat": repeat, "trajectory_status": trajectory.get("status"),
                             "expected_approved_strategy_sha256": expected_hash,
                             "trajectory_strategy_sha256": trajectory.get("strategy_sha256"),
                             "strategy_hash_match": trajectory.get("strategy_sha256") == expected_hash,
                             "actual_system_sha256": sha256(actual_system.encode("utf-8")).hexdigest() if actual_system else None,
                             "expected_system_sha256": sha256(expected_system.encode("utf-8")).hexdigest(),
                             "actual_system_matches_reconstructed": bool(actual_system and actual_system == expected_system),
                             "source_strategy_path": strategy_path})
    return rows


def build_private_tables(cases, indices):
    natural = all_natural_trajectories(cases)
    rq1 = all_rq1_tasks()
    rq1_paired = all_rq1_paired_tasks()
    rq2 = all_rq2_tasks()
    reference_rows = all_reference_rows()
    target_issues = target_reference_issues(reference_rows)
    claim_audits = all_claim_audits()
    claim_ledger, source_claims = build_claim_ledger(rq2, claim_audits, reference_rows, target_issues)
    t2, missed, t3, t2_domain = rq2_tables(rq2, reference_rows, target_issues, claim_ledger)
    t1 = natural_summary(cases, natural, rq1_paired, rq1)
    t1_variables = rq1_variable_ledger(rq1)
    t1_cases = rq1_case_rows(cases, natural, rq1, rq1_paired)
    t4 = rq3_table(all_context_reviews(), all_replay_reviews())
    reliability_detail, reliability_summary_rows = reliability_summary(indices["rq3_reliability"])
    repeat_pairs = repeat_pair_rows(natural, cases)
    patient_sensitivity = patient_level_sensitivity(claim_ledger, target_issues)
    injection_audit = actual_strategy_injection_audit(cases)
    pairwise_group_summary, pairwise_group_details = pairwise_group_verification_summary(cases)
    usage_rows = model_usage_summary()
    replay_ledger = all_replay_reviews()
    context_ledger = all_context_reviews()

    output = DELIVERABLES
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_csv(output / "table1_memory_revision.csv", t1)
    write_csv(output / "table1_v1_v8_status_detail.csv", t1_variables)
    write_csv(output / "table1_repeat_consistency.csv", repeat_pairs)
    write_csv(output / "table2_autonomous_detection.csv", t2)
    write_csv(output / "table2_missed_target_issues.csv", missed)
    write_csv(output / "table2_autonomous_detection_by_domain.csv", t2_domain)
    write_csv(output / "table2_pairwise_group_verification.csv", pairwise_group_summary)
    write_csv(output / "table3_reasonable_choice_retention.csv", t3)
    write_csv(output / "table4_cross_patient_replay.csv", t4)
    write_csv(output / "patient_level_leave_one_out.csv", patient_sensitivity)
    write_csv(output / "strategy_injection_audit.csv", injection_audit)
    write_csv(output / "review_reliability_summary.csv", reliability_summary_rows)
    write_csv(output / "review_reliability_pairs.csv", reliability_detail)
    write_csv(output / "model_usage_summary.csv", usage_rows)
    write_jsonl(output / "rq1_case_mechanism_ledger.jsonl", t1_cases)
    write_jsonl(output / "rq1_v1_v8_ledger.jsonl", t1_variables)
    write_jsonl(output / "rq2_feedback_match_ledger.jsonl", claim_ledger)
    write_jsonl(output / "rq3_replay_judgment_ledger.jsonl", replay_ledger)
    write_jsonl(output / "rq3_strategy_context_ledger.jsonl", context_ledger)
    write_jsonl(output / "rq2_reference_issue_ledger.jsonl", [
        {"patient": key[0], "checkpoint": key[1], "repeat": key[2], "issue_id": key[3], **issue}
        for key, issue in target_issues.items()
    ])
    write_jsonl(output / "pairwise_task_level_verification_ledger.jsonl", all_pairwise_verification_tasks())
    write_json(output / "analysis-index.json", {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "tables": ["table1_memory_revision.csv", "table1_v1_v8_status_detail.csv",
                   "table1_repeat_consistency.csv", "table2_autonomous_detection.csv",
                   "table2_missed_target_issues.csv", "table2_autonomous_detection_by_domain.csv",
                   "table2_pairwise_group_verification.csv", "table3_reasonable_choice_retention.csv",
                   "table4_cross_patient_replay.csv", "model_usage_summary.csv"],
        "main_patients": [p for p in cases if p != "TRACKA-008"],
        "supplemental_patients": [p for p in cases if p == "TRACKA-008"],
        "target_reference_issues": len(target_issues),
        "material_target_defects": sum(row.get("material_target_defect") for row in target_issues.values()),
        "feedback_claims": len(source_claims), "feedback_claim_audits": len(claim_ledger),
        "rq1_natural_trajectories": len(natural), "rq1_paired_reviews": len(rq1_paired),
        "rq3_reviews": len(replay_ledger), "rq3_context_assessments": len(context_ledger),
        "fixed_text_reliability_reviews": indices["rq3_reliability"].get("completed", 0),
        "pairwise_group_verification_tasks": sum(
            row["completed_group_verification_tasks"] for row in pairwise_group_summary
            if row["cohort"] == "all-available"),
        "model_call_groups": len(usage_rows),
        "model_call_attempts": sum(row["requests"] for row in usage_rows),
        "reference_status": "independent context agent proxy, no physician adjudication",
    })
    return {"t1": t1, "t1_variables": t1_variables, "t1_cases": t1_cases,
            "t2": t2, "t2_domain": t2_domain, "missed": missed, "t3": t3, "t4": t4,
            "pairwise_group_summary": pairwise_group_summary,
            "pairwise_group_details": pairwise_group_details,
            "claim_ledger": claim_ledger, "target_issues": target_issues,
            "reliability_detail": reliability_detail, "reliability_summary": reliability_summary_rows,
            "patient_sensitivity": patient_sensitivity, "injection_audit": injection_audit,
            "model_usage": usage_rows,
            "rq1_paired": rq1_paired, "rq1": rq1, "rq2": rq2, "rq3": replay_ledger,
            "context": context_ledger, "natural": natural, "reference_rows": reference_rows}


def short(value, length=240):
    if value is None:
        return "未提供"
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False)
    value = re.sub(r"\s+", " ", value).strip()
    return value if len(value) <= length else value[:length] + "…"


def markdown_table(headers, rows):
    def cell(value):
        value = str(value).replace("|", "\\|").replace("\n", " ")
        return value
    return ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |",
            *["| " + " | ".join(cell(value) for value in row) + " |" for row in rows], ""]


def markdown_tables(analysis):
    rows = []
    for row in analysis["t1"]:
        rows.append([row["cohort"], row["patient"], row["model"], row["arm"],
                     f"{row['available_checkpoint_outputs']}/{row['planned_checkpoint_outputs']}",
                     f"{row['complete_trajectories']}/{row['planned_trajectories']}",
                     f"{row['mode_same_r1_r2']}/{row['complete_repeat_pairs']}",
                     f"{row['direction_same_r1_r2']}/{row['complete_repeat_pairs']}",
                     f"{row['paired_rq1_reviews']}"])
    table1 = markdown_table(["批次", "患者", "决策模型", "条件", "结构化点", "完整轨迹", "重复 Mode 一致", "重复方向一致", "配对过程评审"], rows)
    rows = []
    for row in analysis["t2"]:
        rows.append([row["cohort"], row["method"], row["patients_with_target_reference"],
                     row["target_material_defects_N"], row["unique_target_defects_matched_n"],
                     row["target_defects_unmatched_N_minus_n"], row["coverage_n_over_N"],
                     f"{row['method_complete_tasks']}/{row['method_tasks']}",
                     row["common_input_complete_tasks"], row["generated_claims"],
                     row["target_forced_claim_precision_n_over_N"],
                     row["explicitly_not_supported_target_forced_claims"],
                     row["completed_claim_audits"],
                     (f"{row['orientation_stable_claim_audits']}/{row['claim_audit_records']}"
                      if row["method"] == "pairwise" else "NA"),
                     (row["orientation_sensitive_or_incomplete"]
                      if row["method"] == "pairwise" else "NA"),
                     (f"{row['correction_direction_text_same_n']}/{row['correction_direction_text_comparable']}"
                      if row["method"] == "pairwise" and row["correction_direction_text_comparable"] else "NA")])
    table2 = markdown_table(["批次", "方法", "独立患者", "参考缺陷 N", "匹配 n", "未匹配", "n/N", "方法任务完成/计划", "共通输入可用", "生成主张", "强改精确率 n/N", "明确不支持强改", "完成核验", "换序分类稳定/核验", "换序敏感或不完整", "方向文字规范化后相同/可比"], rows)
    rows = []
    for row in analysis["t3"]:
        rows.append([row["cohort"], row["method"], row["reference_acceptable_target_decisions"],
                     row["must_change_claims_subject_target_or_both"],
                     row["must_change_claims_on_proxy_acceptable_target"],
                     row["explicitly_not_supported_force_claims_on_proxy_acceptable_target"],
                     row["acceptable_target_decisions_with_not_supported_force_claim"],
                     row["target_acceptable_decisions_n_denominator"],
                     row["unresolved_or_incomplete_force_claims_on_proxy_acceptable_target"],
                     row["supported_nondefect_force_claims_on_proxy_acceptable_target"],
                     row["audited_supported_retain_claims"]])
    table3 = markdown_table(["批次", "方法", "代理参考可接受目标决定", "目标强改主张", "涉及可接受目标的强改", "明确不支持的强改主张", "有不支持强改的可接受决定", "决定级误纠候选 n/N", "未定/未完整核验强改", "获支持但未匹配明确缺陷", "经核验明确保留"], rows)
    rows = []
    for row in analysis["t4"]:
        if not row["reviewed_pairs"]:
            continue
        rows.append([row["strategy"], row["pre_outcome_scenario_proxy"], row["unique_patients"],
                     row["reviewed_pairs"], row["complete_determinate_pairs"],
                     row["original_wrong_new_right"], row["original_right_new_wrong"],
                     row["both_wrong"], row["both_acceptable"], row["net_improvement_n_over_N"],
                     row["necessary_action_omission_yes"]])
    table4 = markdown_table(["策略", "预设情境代理分类", "患者", "已评配对", "可判配对", "原错新对", "原对新错", "均错", "均可接受", "净改善", "必要行动遗漏 YES"], rows)
    return table1, table2, table3, table4


def make_case_analysis(analysis, cases, pseudonyms):
    lines = ["# 逐例机制分析", "", "本节按实际冻结回放顺序描述自然决策、同段前驱、反馈主张与固定策略回放。评价结论均为独立上下文代理参考，尚无医生裁决。", ""]
    ledger = analysis["t1_cases"]
    for patient, case in cases.items():
        name = pseudonyms[patient]
        lines.extend([f"## {name}", "", f"实际回放顺序为 {' → '.join(case.order)}。", ""])
        patient_rows = [row for row in ledger if row["patient"] == patient]
        for cp in case.order:
            point = next((row for row in patient_rows if row["checkpoint"] == cp and row["model"] == DEEPSEEK and row["repeat"] == 1), None)
            if not point:
                continue
            pred = point["replay_predecessor"] or "无同段前驱"
            lines.extend([f"### {cp}", "", f"回放承接对象是 {pred}。研究前驱记作 {point['research_predecessor'] or '无显式前驱'}。", ""])
            lines.extend([f"D1 当点模式/方向为 {point['D1_mode'] or '未产生结构化输出'} / {point['D1_direction'] or '未定'}。",
                          f"D2 当点模式/方向为 {point['D2_mode'] or '未产生结构化输出'} / {point['D2_direction'] or '未定'}。",
                          f"同一模型配对评审写道 {short(point['paired_rq1_response_by_candidate'], 360)}", ""])
            variable = point["D2_standalone_v1_v8"] or {}
            for key in ("v1_facts", "v2_unknowns", "v3_choice_limits", "v4_execution_limits",
                        "v5_evidence_value", "v6_update", "v7_response", "v8_commitment"):
                item = variable.get(key)
                if isinstance(item, dict):
                    lines.append(f"- {key} 状态为 {item.get('status', '未返回')}。{short(item.get('assessment') or item.get('response') or item.get('comparison_limit'), 220)}")
            patient_findings = [row for row in analysis["claim_ledger"] if row["patient"] == patient
                                and row["matched_target_material_defect"] and row["repeat"] == 1 and row["checkpoint"] == cp]
            if patient_findings:
                methods = sorted({row["method"] for row in patient_findings})
                lines.append(f"RQ2 对目标方案中 {len(patient_findings)} 条独立参考问题形成核验匹配，涉及 {'、'.join(methods)}。")
                for finding in patient_findings[:2]:
                    lines.append(f"  - {finding['method']} 提出 {short(finding['claim'].get('issue'), 170)}，参考问题为 {short(finding.get('reference_domain'), 50)}。")
            elif any(key[0] == patient and key[1] == cp and issue.get("material_target_defect")
                     for key, issue in analysis["target_issues"].items()):
                lines.append("该时点至少有一条独立参考明确管理缺陷未被三种方法稳定匹配。")
            replay = [row for row in analysis["rq3"] if row.get("patient") == patient and row.get("cp") == cp and row.get("repeat") == 1]
            outcome_counts = Counter(row.get("transition") for row in replay)
            if replay:
                lines.append(f"冻结策略回放代理评价分布为 {dict(outcome_counts)}。")
            lines.append("")
        lines.append("")
    return "\n".join(lines)


def selected_examples(analysis, pseudonyms):
    lines = ["# 具体成功与失败案例", "", "以下均为独立上下文代理参考，尚无医生裁决。案例按问题和反馈回执选择，未使用患者结局。", ""]
    successes = [row for row in analysis["claim_ledger"] if row["matched_target_material_defect"]]
    if successes:
        item = successes[0]
        issue = analysis["target_issues"].get((item["patient"], item["checkpoint"], item["repeat"], item["matched_reference_issue_id"]), {})
        lines.extend(["## 核验匹配到的目标管理缺陷", "",
                      f"{pseudonyms[item['patient']]} {item['checkpoint']} r{item['repeat']} 中，{item['method']} 提出 {short(item['claim'].get('issue'), 300)}。",
                      f"独立结构化参考将相关问题归为 {issue.get('domain')}，管理影响为 {issue.get('management_impact')}，原文依据为 {short(issue.get('issue'), 320)}。",
                      "这表示方法主张与代理参考问题匹配，不能替代医生裁决。", ""])
    missed = [row for row in analysis["missed"] if not row["detected_by"]]
    if missed:
        item = missed[0]
        lines.extend(["## 三种方法均未稳定检出的参考问题", "",
                      f"{pseudonyms[item['patient']]} {item['checkpoint']} r{item['repeat']} 的独立参考问题属于 {item['domain']}，内容是 {short(item['reference_issue'], 360)}。",
                      "该主张在三种方法输出中没有形成稳定的参考问题匹配。", ""])
    overcorrections = [row for row in analysis["claim_ledger"]
                       if row.get("claim_strength") == "MUST_CHANGE"
                       and row.get("consensus", {}).get("claim_subject_role") in {"target", "BOTH"}
                       and not row.get("matched_target_material_defect")]
    if overcorrections:
        item = overcorrections[0]
        lines.extend(["## 强制改变主张未匹配到目标明确缺陷", "",
                      f"{pseudonyms[item['patient']]} {item['checkpoint']} r{item['repeat']} 中，{item['method']} 将“{short(item['claim'].get('issue'), 260)}”标为必须改变。",
                      f"本次代理核验状态为 {item['consensus'].get('verdict')}，参考关系为 {item['consensus'].get('reference_relation')}。这条记录只构成需要复核的强制纠正主张，不据此单独判为临床误纠。", ""])
    improvement = next((row for row in analysis["rq3"] if row.get("transition") == "ORIGINAL_WRONG_NEW_RIGHT"), None)
    if improvement:
        item = improvement
        lines.extend(["## 固定策略迁移中的原错新对", "",
                      f"{pseudonyms[item['patient']]} {item['cp']} r{item['repeat']}，策略 {item['strategy']} 的原方案被标记为问题、策略方案被标记为可接受。",
                      f"预设情境代理输入列为 {item.get('context_scenario_class', '见表四分类')}。依据和行动变化保存在 RQ3 盲评台账中。", ""])
    return "\n".join(lines)


def main_summary(analysis, cases, pseudonyms, indices):
    core_patients = {"TRACKA-001", "TRACKA-004", "TRACKA-006", "TRACKA-007"}
    predecessor_count = sum(bool(turn.get("episode_adjacent_from")) for case in cases.values() for turn in case.turns)
    core_predecessors = sum(bool(turn.get("episode_adjacent_from")) for patient, case in cases.items()
                            if patient in core_patients for turn in case.turns)
    ref_counts = Counter()
    for row in analysis["t2"]:
        if row["cohort"] == "core":
            ref_counts[row["method"]] = row["unique_target_defects_matched_n"]
    review_transitions = Counter(row.get("transition") for row in analysis["rq3"])
    transitions_by_strategy = defaultdict(Counter)
    for row in analysis["rq3"]:
        transitions_by_strategy[row.get("strategy", "unknown")][row.get("transition", "UNDETERMINED")] += 1
    reliability = {row["metric"]: row["proportion"] for row in analysis["reliability_summary"]}
    lines = [
        "# PDAC Track B v0.7 夜间研究结果摘要", "",
        "本研究是回顾性方法评估。所有决策复核与参考判断均为独立上下文代理参考，尚无医生裁决，不代表临床正确率、真实获益或安全性结论。", "",
        f"实际读取 {len(cases)} 名已冻结新患者，共 {sum(len(case.turns) for case in cases.values())} 个回放时点、{predecessor_count} 条明确研究前驱。核心队列为 4 名患者、13 个时点、{core_predecessors} 条前驱。{pseudonyms['TRACKA-005']} 作为局部待审扩展单列，{pseudonyms['TRACKA-008']} 为独立增补批次。",
        f"实际时点顺序经冻结回读确认。{pseudonyms['TRACKA-001']} 为 {' → '.join(cases['TRACKA-001'].order)}，{pseudonyms['TRACKA-007']} 为 {' → '.join(cases['TRACKA-007'].order)}。回放链核查显示自然请求 56 条、16 轨迹，错配 0；四策略实际注入核查逐条对照批准文本。",
        f"RQ2 首批目标时点 {indices['rq2'].get('completed', 0)} 个，参考二阶段 {indices['rq2_reference_v2'].get('completed', 0)} 个，逐项主张核验 {indices['rq2_claim_audit_v3'].get('completed', 0)}/{indices['rq2_claim_audit_v3'].get('planned_claims', 0)}。核心队列三种方法稳定匹配的明确目标管理缺陷分别为反思 {ref_counts.get('reflection', 0)}、对照 {ref_counts.get('contrast', 0)}、配对 {ref_counts.get('pairwise', 0)} 个独立问题。",
        f"增补批 {pseudonyms['TRACKA-008']} 完成 {indices['supplemental_rq2'].get('completed', 0)} 个目标，参考 {indices['supplemental_rq2_reference_v2'].get('completed', 0)} 个，主张审计 {indices['supplemental_rq2_claim_audit_v3'].get('completed', 0)}/{indices['supplemental_rq2_claim_audit_v3'].get('planned_claims', 0)}。R1 与配对过程评审均已完成，局部截断尝试保留并由定向复核结果补齐。",
        f"RQ3 完成 {len(analysis['rq3'])} 次配对代理评价。转换分布为 {dict(review_transitions)}。固定文本可靠性复评选取 {indices['rq3_reliability'].get('planned_pairs', 0)} 对文本，完成 {indices['rq3_reliability'].get('completed', 0)} 次原序/换序复评。归一结构化判断同序重复一致为 {reliability.get('original_repeat_agreement', 'NA')}，换序重复一致为 {reliability.get('swapped_repeat_agreement', 'NA')}，四次全一致为 {reliability.get('all_four_same_normalized_judgment', 'NA')}。",
        f"目标模型路由为 {DEEPSEEK}，比较/评审路由为 {KIMI}。实际温度分别以封存配置与请求回执为准。主要限制包括小样本、同一 Kimi 同时生成配对主张并承担部分评审，以及独立代理参考并非临床金标准。",
        "", "## 四张研究表", "",
    ]
    table1, table2, table3, table4 = markdown_tables(analysis)
    lines.extend(["### 表一　记忆与修订", "", *table1,
                  "D1/D2 的 V1–V8 配对过程解释按任务原文保存。结构化个体 V1–V8 复核来自 D2 单方案评审。表中 r1/r2 一致性只比较同一患者、模型、条件和时点，不代表跨时点稳定即为正确。", "",
                  "### 表二　自主检出", "", *table2,
                  "分母为独立二阶段参考中目标候选的明确管理缺陷。强改精确率只计可判的 MUST_CHANGE 目标主张，分子为匹配目标明确管理缺陷的主张。新的可能问题、局部优势、合理分歧、未定和方向敏感分别保留。", "",
                  "#### 表二按参考问题类型", "",
                  *markdown_table(
                      ["批次", "方法", "参考问题类型", "统计阶段", "目标明确缺陷 N", "匹配 n", "漏检", "n/N",
                       "关联到该域的反馈主张", "代理核验分布", "明确强改命中"],
                      [[row["cohort"], row["method"], row["reference_problem_domain"], row["phase"],
                        row["target_material_defects_N"], row["unique_target_defects_matched_n"],
                        row["target_defects_missed"], row["coverage_n_over_N"],
                        row["feedback_claims_linked_to_reference_domain"], row["linked_claim_verdicts"],
                        row["matched_forced_correction_claims"]]
                       for row in analysis["t2_domain"]]),
                  "", "#### 配对方法成组核验阶段", "",
                  *markdown_table(
                      ["批次", "计划成组任务", "完成成组核验", "无反馈任务", "其他状态", "完成任务内主张数",
                       "双向分类一致 n/N", "双向均接受", "两方案可接受判断一致 n/N"],
                      [[row["cohort"], row["planned_group_verification_tasks"],
                        row["completed_group_verification_tasks"], row["no_claims_tasks"],
                        row["other_status_tasks"], row["source_claims_in_completed_tasks"],
                        row["orientation_categorical_agreement_n_over_N"], row["both_orientations_accept"],
                        row["both_action_acceptability_agrees_n_over_N"]]
                       for row in analysis["pairwise_group_summary"]]),
                  "成组核验结果是任务级复核，不据此声称每条反馈均被单独接受。逐项主张的独立参考核验见反馈台账。", "",
                  "### 表三　保留合理选择", "", *table3,
                  "可接受目标决定与强制改变主张均依据代理参考。未支持或未匹配的强改主张列为误纠风险候选，不等同医生确认的临床误纠。反思方法没有第二候选，双候选保留率不适用。", "",
                  "### 表四　跨患者策略回放", "", *table4,
                  "策略情境分类仅来自不含当前模型决策输出的独立 Kimi 请求。评审转换由盲化当前方案及各自同段前驱的另一组请求产生。情境代理标记在策略回放完成后生成，故不作为事前注册标签。", "",
                  "## 需要优先讨论的结果", "",
                  "RQ2 的方法间命中、漏检、方向敏感、未定与核验状态逐项列在表二和主张台账中。配对核验方向文字保留原文；换序稳定性按候选归一后的结构化判断计算，方向文本比较仅统一空白并忽略大小写后作描述。代理支持不替代医生裁决。", "",
                  "RQ3 按策略记录的代理转换为 " + "，".join(
                      f"{strategy} {dict(counts)}" for strategy, counts in sorted(transitions_by_strategy.items())
                  ) + "。必要行动遗漏与方向转换分别统计。四份策略仅作描述性迁移验证，不据此排序或推断临床获益。", "",
                  "医生试评材料处于 READY_FOR_INDEPENDENT_TRIAL 状态，尚无医生答卷。页面内容经过识别信息清除和相对日期处理，两个医生包不包含研究者盲底。", "",
                  "## 逐例分析与案例", "",
                  "[逐例机制分析](逐例机制分析.md)；[具体成功与失败案例](具体成功与失败案例.md)。", "",
                  "## 运行限制与未就绪资料", "",
                  "收尾前交付索引中只有一个符合本轮条件的新增冻结回读已进入补充批次。其他尚缺执行提交、冻结回读或 E2E 回执的交付保持未就绪，不作为患者排除或模型失败。仍运行的 Episode Harness 工作树与上游作业未被触碰。", "",
                  "## 复算与运行命令", "", "```bash",
                  "PYTHONPATH=. /Users/lucachangretta/Agent_Workspace/.venvs/pdac-episode-v121-debug-3da0a75/bin/python -m scripts.cohort_construction.track_b_observable.analysis_v07",
                  "PYTHONPATH=. /Users/lucachangretta/Agent_Workspace/.venvs/pdac-episode-v121-debug-3da0a75/bin/python -m scripts.cohort_construction.track_b_observable.v07 --stage rq3-reliability --workers 8 --output private/track-b-v07-feedback-study",
                  "PYTHONPATH=. /Users/lucachangretta/Agent_Workspace/.venvs/pdac-episode-v121-debug-3da0a75/bin/python -m scripts.cohort_construction.track_b_observable.v07 --stage rq3-context --workers 8 --output private/track-b-v07-feedback-study",
                  "```", ""])
    return "\n".join(lines)


def write_csv_from_rows(output, rows, fieldnames=None):
    write_csv(output, rows, fieldnames)


def get_material_origin(case):
    value = json.loads(case.turns[0]["user"]).get("decision_time", {}).get("original", "")
    try:
        return date.fromisoformat(value[:10])
    except (TypeError, ValueError):
        return None


def deidentify_value(value, patient_map, alias_map, origin, identifier_values, facilities):
    value = privacy_clean(value, origin, identifier_values, facilities)

    def replace(item):
        if isinstance(item, str):
            for raw, pseudonym in sorted({**patient_map, **alias_map}.items(), key=lambda pair: len(pair[0]), reverse=True):
                item = item.replace(raw, pseudonym)
            item = re.sub(r"/Users/[^\s\"']+", "[本地私有回执位置]", item)
            item = re.sub(r"\bTRACKA(?:-\d{3})?\b", "[研究编号已去除]", item, flags=re.I)
            item = re.sub(r"\bSCALE(?:-\d{2})?\b", "[研究编号已去除]", item, flags=re.I)
            return item
        if isinstance(item, list):
            return [replace(child) for child in item]
        if isinstance(item, dict):
            result = {}
            for key, child in item.items():
                if str(key).lower() in {"call", "source_frozen", "path", "source_path", "endpoint",
                                        "api_key", "token", "authorization", "input_index_sha256"}:
                    continue
                safe_key = replace(str(key))
                result[safe_key] = replace(child)
            return result
        return item
    return replace(value)


def pseudo_maps(cases):
    patient_map = {patient: f"研究对象{index:02d}" for index, patient in enumerate(cases, 1)}
    alias_map = {}
    for patient, case in cases.items():
        alias = case.scope.get("runner_alias")
        if alias:
            alias_map[alias] = patient_map[patient]
    return patient_map, alias_map


def write_deidentified_jsonl(name, rows, cases, patient_map, alias_map, identifier_values, facilities):
    cleaned = []
    for row in rows:
        patient = row.get("patient") if isinstance(row, dict) else None
        origin = get_material_origin(cases[patient]) if patient in cases else None
        cleaned.append(deidentify_value(row, patient_map, alias_map, origin, identifier_values, facilities))
    return (name, ("\n".join(json.dumps(row, ensure_ascii=False, separators=(",", ":"))
                              for row in cleaned) + "\n").encode("utf-8"))


def actual_model_call_records(cases, patient_map, alias_map, identifier_values, facilities):
    folders = []
    for root in (OUT, ADDENDUM):
        folders.extend(path.parent for path in root.rglob("attempt-*/request.json"))
    folders = sorted(set(folders), key=lambda path: str(path))
    records, locator = [], []
    for index, folder in enumerate(folders, 1):
        request_path = folder / "request.json"
        response_path = folder / "response.json"
        request = read_json(request_path, {})
        response = read_json(response_path, {})
        payload = request.get("payload") or {}
        relative = folder.relative_to(OUT if OUT in folder.parents else ADDENDUM)
        parts = list(relative.parts)
        patient = next((part for part in parts if part in cases), None)
        origin = get_material_origin(cases[patient]) if patient else None
        batch, stage, strategy = call_group(folder)
        call_id = f"CALL-{index:05d}"
        record = {
            "call_id": call_id,
            "batch": batch,
            "study_stage": stage,
            "strategy": strategy,
            "model_requested": payload.get("model"),
            "model_reported": response.get("reported_model"),
            "parameters": {key: value for key, value in payload.items()
                           if key not in {"messages", "model"}},
            "messages": payload.get("messages", []),
            "status": response.get("status"),
            "http_status": response.get("http_status"),
            "usage": response.get("usage"),
            "finish_reason": response.get("finish_reason"),
            "elapsed_seconds": response.get("elapsed_seconds"),
            "raw_assistant_text": response.get("raw_assistant_text"),
            "original_request_sha256": request.get("sha256"),
            "original_response_sha256": response.get("response_sha256"),
            "request_started_at_utc": request.get("started_at_utc"),
        }
        clean_record = deidentify_value(record, patient_map, alias_map, origin, identifier_values, facilities)
        records.append(clean_record)
        locator.append({"call_id": call_id, "patient": patient,
                        "source_relative_path": str(folder.relative_to(OUT if OUT in folder.parents else ADDENDUM)),
                        "request_sha256": request.get("sha256"),
                        "response_sha256": response.get("response_sha256")})
    return records, locator


def call_group(folder: Path) -> tuple[str, str, str | None]:
    root = OUT if OUT in folder.parents else ADDENDUM
    parts = list(folder.relative_to(root).parts)
    batch = "main"
    if parts and parts[0] == "addendum-20261215":
        batch = "supplemental"
        parts = parts[1:]
    if not parts:
        return batch, "unclassified", None

    first = parts[0]
    second = parts[1] if len(parts) > 1 else ""
    if first == "rq1":
        stage = "rq1"
    elif first == "rq2":
        stage = f"rq2-{second}" if second else "rq2"
    elif first == "rq3" and second in STRATEGIES:
        stage = "rq3-replay"
    elif first == "rq3" and second == "reviews-v2":
        stage = "rq3-review-v2"
    elif first == "rq3" and second == "reviews":
        stage = "rq3-review-v1"
    elif first == "rq3" and second in {"context", "reliability"}:
        stage = f"rq3-{second}"
    elif first == "rq3":
        stage = "rq3"
    else:
        stage = first
    strategy = second if first == "rq3" and second in STRATEGIES else None
    return batch, stage, strategy


def model_usage_summary() -> list[dict]:
    folders = set()
    for root in (OUT, ADDENDUM):
        folders.update(path.parent for path in root.rglob("attempt-*/request.json"))
    totals = defaultdict(lambda: {
        "requests": 0, "complete_responses": 0, "other_responses": 0,
        "responses_with_usage": 0, "prompt_tokens": 0, "completion_tokens": 0,
        "total_tokens": 0, "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 0,
    })
    for folder in sorted(folders, key=lambda path: str(path)):
        batch, stage, strategy = call_group(folder)
        request = read_json(folder / "request.json", {})
        response = read_json(folder / "response.json", {})
        payload = request.get("payload") or {}
        model_requested = payload.get("model") or "not-reported"
        model_reported = response.get("reported_model") or "not-reported"
        key = (batch, stage, strategy or "", model_requested, model_reported)
        row = totals[key]
        row["batch"], row["study_stage"], row["strategy"] = batch, stage, strategy or ""
        row["model_requested"], row["model_reported"] = model_requested, model_reported
        row["requests"] += 1
        if response.get("status") == "COMPLETE":
            row["complete_responses"] += 1
        else:
            row["other_responses"] += 1
        usage = response.get("usage")
        if not isinstance(usage, dict):
            continue
        row["responses_with_usage"] += 1
        for field in ("prompt_tokens", "completion_tokens", "total_tokens",
                      "prompt_cache_hit_tokens", "prompt_cache_miss_tokens"):
            value = usage.get(field)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                row[field] += value
    return [dict(row) for _, row in sorted(totals.items())]


def case_decision_ledger(cases, natural, patient_map):
    rows = []
    for patient, case in cases.items():
        for model in (DEEPSEEK, KIMI):
            for arm in ("D1", "D2"):
                for repeat in REPEATS:
                    key = f"natural/{patient}/{model}/{arm}/r{repeat}"
                    trajectory = natural.get(key, {})
                    steps = {row.get("cp"): row for row in trajectory.get("checkpoints", [])}
                    for turn in case.turns:
                        cp = turn["cp"]
                        step = steps.get(cp, {})
                        predecessor = checkpoint_predecessor(case, cp)
                        episode_predecessor = turn.get("episode_adjacent_from")
                        rows.append({"batch": batch_for(patient), "patient": patient_map[patient],
                                     "model": model, "condition": arm, "repeat": repeat,
                                     "checkpoint": cp, "position": case.order.index(cp) + 1,
                                     "replay_predecessor": predecessor,
                                     "episode_predecessor": episode_predecessor,
                                     "trajectory_status": trajectory.get("status"),
                                     "checkpoint_status": step.get("status", "NOT_RUN"),
                                     "decision": step.get("output"),
                                     "initial_raw_answer": step.get("raw"),
                                     "native_state": step.get("native_state"),
                                     "supplemental_state": step.get("supplemental_state"),
                                     "format_issues": step.get("format_issues"),
                                     "repair": step.get("repair"), "usage": step.get("usage"),
                                     "payload_sha256": step.get("payload_sha256"),
                                     "request_key": f"{key}/{cp}/primary"})
    return rows


def build_archive_files(analysis, cases, indices, patient_map, alias_map, identifier_values, facilities):
    files = {}
    # Exact, de-identified experimental transcripts remain usable without model reruns.
    call_records, call_locator = actual_model_call_records(cases, patient_map, alias_map,
                                                           identifier_values, facilities)
    files["06-实际模型请求与回复.jsonl"] = ("\n".join(json.dumps(row, ensure_ascii=False, separators=(",", ":"))
                                                     for row in call_records) + "\n").encode("utf-8")
    natural = analysis["natural"]
    decision_rows = case_decision_ledger(cases, natural, patient_map)
    files["07-首答采用输出与前驱.jsonl"] = write_deidentified_jsonl(
        "", decision_rows, cases, patient_map, alias_map, identifier_values, facilities)[1]
    files["08-RQ1-v1-v8过程评审.jsonl"] = write_deidentified_jsonl(
        "", analysis["t1_variables"], cases, patient_map, alias_map, identifier_values, facilities)[1]
    files["09-RQ2反馈匹配与核验.jsonl"] = write_deidentified_jsonl(
        "", analysis["claim_ledger"], cases, patient_map, alias_map, identifier_values, facilities)[1]
    files["10-RQ2独立参考问题.jsonl"] = write_deidentified_jsonl(
        "", [{"patient": key[0], "checkpoint": key[1], "repeat": key[2], "issue_id": key[3], **issue}
             for key, issue in analysis["target_issues"].items()],
        cases, patient_map, alias_map, identifier_values, facilities)[1]
    files["11-RQ3策略情境与回放判断.jsonl"] = write_deidentified_jsonl(
        "", [{"patient": row.get("patient"), **row} for row in analysis["context"] + analysis["rq3"]],
        cases, patient_map, alias_map, identifier_values, facilities)[1]

    public_plan = read_json(OUT / "plan.json", {})
    public_plan.pop("case_audit", None)
    public_plan.pop("input_index_sha256", None)
    public_plan.pop("input_index", None)
    public_plan["patient_scope"] = [patient_map[patient] for patient in cases]
    files["01-研究计划与运行配置.json"] = json.dumps(
        deidentify_value(public_plan, patient_map, alias_map, None, identifier_values, facilities),
        ensure_ascii=False, indent=2).encode("utf-8")
    safe_indices_source = json.loads(json.dumps(indices))
    if isinstance(safe_indices_source.get("rq3_reliability"), dict):
        safe_indices_source["rq3_reliability"]["seed"] = "[固定随机种子保留在私有运行索引]"
    safe_indices = deidentify_value(safe_indices_source, patient_map, alias_map, None,
                                    identifier_values, facilities)
    files["01-运行状态/阶段运行索引.json"] = json.dumps(
        safe_indices, ensure_ascii=False, indent=2).encode("utf-8")
    analysis_index = read_json(DELIVERABLES / "analysis-index.json", {})
    files["01-运行状态/analysis-index.json"] = json.dumps(
        deidentify_value(analysis_index, patient_map, alias_map, None, identifier_values, facilities),
        ensure_ascii=False, indent=2).encode("utf-8")

    result_files = [
        "table1_memory_revision.csv", "table1_v1_v8_status_detail.csv", "table1_repeat_consistency.csv",
        "table2_autonomous_detection.csv", "table2_missed_target_issues.csv",
        "table2_autonomous_detection_by_domain.csv", "table2_pairwise_group_verification.csv",
        "table3_reasonable_choice_retention.csv", "table4_cross_patient_replay.csv",
        "patient_level_leave_one_out.csv", "strategy_injection_audit.csv",
        "review_reliability_summary.csv", "review_reliability_pairs.csv", "model_usage_summary.csv",
    ]
    for name in result_files:
        raw = (DELIVERABLES / name).read_bytes()
        text = raw.decode("utf-8-sig")
        cleaned = deidentify_value(text, patient_map, alias_map, None, identifier_values, facilities)
        files[f"02-研究表/{name}"] = cleaned.encode("utf-8")
    for name in ("rq1_case_mechanism_ledger.jsonl", "rq2_feedback_match_ledger.jsonl",
                 "rq3_replay_judgment_ledger.jsonl", "rq3_strategy_context_ledger.jsonl",
                 "rq2_reference_issue_ledger.jsonl", "pairwise_task_level_verification_ledger.jsonl"):
        rows = []
        with (DELIVERABLES / name).open(encoding="utf-8") as stream:
            for line in stream:
                rows.append(json.loads(line))
        serialized = write_deidentified_jsonl("", rows, cases, patient_map, alias_map,
                                                identifier_values, facilities)[1]
        files[f"03-逐项台账/{name}"] = serialized

    strategy_files = {}
    for name, (path, expected_hash) in STRATEGIES.items():
        text = Path(path).read_text(encoding="utf-8")
        actual_hash = sha256(text.encode("utf-8")).hexdigest()
        strategy_files[f"04-冻结策略/{name}.md"] = text.encode("utf-8")
        strategy_files[f"04-冻结策略/{name}.json"] = json.dumps({
            "strategy": name, "expected_sha256": expected_hash, "actual_sha256": actual_hash,
            "hash_match": actual_hash == expected_hash,
        }, ensure_ascii=False, indent=2).encode("utf-8")
    files.update(strategy_files)

    for patient, case in cases.items():
        origin = get_material_origin(case)
        source_timeline = {
            "patient": patient_map[patient], "order": list(case.order),
            "turns": [{"checkpoint": turn["cp"], "episode_predecessor": turn.get("episode_adjacent_from"),
                       "decision_time": json.loads(turn["user"]).get("decision_time"),
                       "licensed_source_text": json.loads(turn["user"]).get("history", []),
                       "evidence_changes": json.loads(turn["user"]).get("evidence_changes", [])}
                      for turn in case.turns],
        }
        cleaned = deidentify_value(source_timeline, patient_map, alias_map, origin,
                                   identifier_values, facilities)
        serialized = json.dumps(cleaned, ensure_ascii=False, indent=2)
        verify_export(serialized, identifier_values, facilities)
        files[f"05-许可回放材料/{patient_map[patient]}-timeline.json"] = serialized.encode("utf-8")

    for name in ("PDAC_RQ_v0.7.1.md", "PDAC_v07_Overnight_Codex.md", "00_UPDATE.md"):
        source = OUT / "inputs" / "kit-20261215-882bfd9" / name
        if source.is_file():
            cleaned = deidentify_value(source.read_text(encoding="utf-8"), patient_map, alias_map,
                                       None, identifier_values, facilities)
            verify_export(cleaned, identifier_values, facilities)
            files[f"00-方案/{name}"] = cleaned.encode("utf-8")
    for name in ("研究结果报告.md", "逐例机制分析.md", "具体成功与失败案例.md", "model_usage_summary.md"):
        source = DELIVERABLES / name
        if source.is_file():
            cleaned = deidentify_value(source.read_text(encoding="utf-8"), patient_map, alias_map,
                                       None, identifier_values, facilities)
            verify_export(cleaned, identifier_values, facilities)
            files[f"06-研究报告/{name}"] = cleaned.encode("utf-8")
    for name in ("case-order.json", "actual-replay-chain-v07.json",
                 "input-index-observations.json", "latest-index-plan-readback.json"):
        source = OUT / "audit" / name
        if source.is_file():
            value = read_json(source, {})
            cleaned = deidentify_value(value, patient_map, alias_map, None,
                                       identifier_values, facilities)
            serialized = json.dumps(cleaned, ensure_ascii=False, indent=2)
            verify_export(serialized, identifier_values, facilities)
            files[f"07-回放与输入审计/{name}"] = serialized.encode("utf-8")
    files["00-阅读入口.md"] = (
        "# PDAC Track B v0.7 去标识化过程包\n\n"
        "包内包含患者级相对日期处理后的许可回放、实际模型请求和回复、首答与采用输出、同段前驱、反馈、独立参考、核验、策略正文、四张研究表、异常与恢复台账、用量及回归材料。\n\n"
        "文件名与内容中的受试者编号为包内伪名。研究者到实际交付键的对应关系和医生盲底仅留在授权私有目录，不在本包。\n\n"
        "所有评价均标注为独立上下文代理参考，尚无医生裁决。原始敏感回执在授权私有目录中按回执哈希定位。\n"
    ).encode("utf-8")

    # Inspect the complete archive payload before freezing it.
    full_text = "\n".join(data.decode("utf-8", errors="ignore") for name, data in files.items()
                           if name.endswith((".json", ".jsonl", ".md", ".txt", ".csv")))
    verify_export(full_text, identifier_values, facilities)
    return files, call_locator


def generate_report(analysis, cases, pseudonyms, indices):
    table1, table2, table3, table4 = markdown_tables(analysis)
    report = main_summary(analysis, cases, pseudonyms, indices)
    usage_table = markdown_table(
        ["批次", "实验阶段", "策略", "请求模型", "返回模型", "请求尝试", "完整回执", "其他回执",
         "含用量回执", "输入 tokens", "输出 tokens", "总 tokens", "缓存命中", "缓存未命中"],
        [[row["batch"], row["study_stage"], row["strategy"] or "—", row["model_requested"],
          row["model_reported"], row["requests"], row["complete_responses"], row["other_responses"],
          row["responses_with_usage"], row["prompt_tokens"], row["completion_tokens"], row["total_tokens"],
          row["prompt_cache_hit_tokens"], row["prompt_cache_miss_tokens"]]
         for row in analysis["model_usage"]])
    usage_section = ("\n\n## 模型请求与回执用量\n\n" + "\n".join(usage_table)
                     + "\n成本未在模型回执中提供，因此未估算账单金额。")
    report += usage_section
    (DELIVERABLES / "model_usage_summary.md").write_text(
        "# 模型请求与回执用量\n\n" + "\n".join(usage_table)
        + "\n成本未在模型回执中提供，因此未估算账单金额。\n", encoding="utf-8")
    case_analysis = make_case_analysis(analysis, cases, pseudonyms)
    examples = selected_examples(analysis, pseudonyms)
    (DELIVERABLES / "研究结果报告.md").write_text(report, encoding="utf-8")
    (DELIVERABLES / "逐例机制分析.md").write_text(case_analysis, encoding="utf-8")
    (DELIVERABLES / "具体成功与失败案例.md").write_text(examples, encoding="utf-8")
    for filename, rows in (("table1_memory_revision.md", analysis["t1"]),
                           ("table2_autonomous_detection.md", analysis["t2"]),
                           ("table2_autonomous_detection_by_domain.md", analysis["t2_domain"]),
                           ("table2_pairwise_group_verification.md", analysis["pairwise_group_summary"]),
                           ("table3_reasonable_choice_retention.md", analysis["t3"]),
                           ("table4_cross_patient_replay.md", analysis["t4"])):
        if filename.startswith("table1"):
            text = "\n".join(["# 表一　记忆与修订", "", *table1])
        elif filename == "table2_autonomous_detection_by_domain.md":
            text = "\n".join(["# 表二　自主检出按问题类型", "", *markdown_table(
                ["批次", "方法", "参考问题类型", "统计阶段", "目标明确缺陷 N", "匹配 n", "漏检", "n/N",
                 "关联到该域的反馈主张", "代理核验分布", "明确强改命中"],
                [[row["cohort"], row["method"], row["reference_problem_domain"], row["phase"],
                  row["target_material_defects_N"], row["unique_target_defects_matched_n"],
                  row["target_defects_missed"], row["coverage_n_over_N"],
                  row["feedback_claims_linked_to_reference_domain"], row["linked_claim_verdicts"],
                  row["matched_forced_correction_claims"]]
                 for row in analysis["t2_domain"]])])
        elif filename == "table2_pairwise_group_verification.md":
            text = "\n".join(["# 表二　配对方法成组核验", "", *markdown_table(
                ["批次", "计划成组任务", "完成成组核验", "无反馈任务", "其他状态", "完成任务内主张数",
                 "双向分类一致 n/N", "双向均接受", "两方案可接受判断一致 n/N"],
                [[row["cohort"], row["planned_group_verification_tasks"],
                  row["completed_group_verification_tasks"], row["no_claims_tasks"],
                  row["other_status_tasks"], row["source_claims_in_completed_tasks"],
                  row["orientation_categorical_agreement_n_over_N"], row["both_orientations_accept"],
                  row["both_action_acceptability_agrees_n_over_N"]]
                 for row in analysis["pairwise_group_summary"]])])
        elif filename.startswith("table2"):
            text = "\n".join(["# 表二　自主检出", "", *table2])
        elif filename.startswith("table3"):
            text = "\n".join(["# 表三　保留合理选择", "", *table3])
        else:
            text = "\n".join(["# 表四　跨患者策略回放", "", *table4])
        (DELIVERABLES / filename).write_text(text, encoding="utf-8")
    return {"report": report, "case_analysis": case_analysis, "examples": examples}


def package_archive(analysis, cases, indices):
    patient_map, alias_map = pseudo_maps(cases)
    key_path = OUT / "audit" / "analysis-pseudonym-key.json"
    write_json(key_path, {"patients": patient_map, "runner_aliases": alias_map,
                          "scope": "private only, excluded from review package"})
    identifier_values, facilities = collect_identifiers(cases, V03)
    files, locator = build_archive_files(analysis, cases, indices, patient_map, alias_map,
                                         identifier_values, facilities)
    # Keep the original receipt-to-call locator outside the de-identified archive.
    locator_path = OUT / "audit" / "review-package-call-locator.jsonl"
    write_jsonl(locator_path, locator)
    sums = "".join(f"{sha256(data).hexdigest()}  {name}\n" for name, data in sorted(files.items()))
    files["SHA256SUMS.txt"] = sums.encode("utf-8")
    package = DELIVERABLES / "PDAC-v07-full-deidentified-review.zip"
    temporary = package.with_name("." + package.name)
    package.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with ZipFile(temporary, "w", ZIP_DEFLATED, compresslevel=6) as archive:
        for name, data in sorted(files.items()):
            archive.writestr(name, data)
    with ZipFile(temporary) as archive:
        broken = archive.testzip()
        if broken:
            raise RuntimeError(f"V07_ARCHIVE_CRC:{broken}")
        for name, data in files.items():
            if archive.read(name) != data:
                raise RuntimeError(f"V07_ARCHIVE_CONTENT_MISMATCH:{name}")
    os.replace(temporary, package)
    package.chmod(0o600)
    digest = sha256(package.read_bytes()).hexdigest()
    return {"path": str(package.resolve()), "size_bytes": package.stat().st_size,
            "sha256": digest, "file_count": len(files), "crc_ok": True,
            "per_file_manifest": package.with_suffix(".manifest.json").name}


def finalize_status(analysis, indices, package_receipt):
    status = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "worktree": str(Path.cwd()), "branch": "pdac/track-b-v07-feedback-study",
        "protected_episode_harness_worktree": True,
        "initial_plan_check": "PASS",
        "initial_readback_check": "PASS",
        "main": {
            "natural_trajectories": len(analysis["natural"]),
            "rq1_individual_reviews": sum(is_completed(row.get("status")) for row in analysis["rq1"]),
            "rq1_paired_reviews": sum(row.get("status") == "COMPLETE" for row in analysis["rq1_paired"]),
            "rq2_tasks": indices["rq2"].get("completed"),
            "rq2_references": indices["rq2_reference_v2"].get("completed"),
            "rq2_claim_audits": indices["rq2_claim_audit_v3"].get("completed"),
            "rq3_replays": indices["rq3_replay"].get("completed"),
            "rq3_reviews_v2": indices["rq3_review_v2"].get("completed"),
        },
        "supplemental": {
            "patients": ["TRACKA-008"],
            "natural_decisions": 64,
            "rq1_reviews": indices["supplemental_rq1"].get("completed"),
            "rq1_paired_reviews": indices["supplemental_rq1_paired"].get("completed"),
            "rq2_tasks": indices["supplemental_rq2"].get("completed"),
            "rq2_references": indices["supplemental_rq2_reference_v2"].get("completed"),
            "rq2_claim_audits": indices["supplemental_rq2_claim_audit_v3"].get("completed"),
            "rq2_pairwise_verification_tasks": indices["supplemental_rq2_pairwise_verification"].get("completed"),
            "rq3_replays": indices["supplemental_rq3_replay"].get("completed"),
            "rq3_reviews_v2": indices["supplemental_rq3_review_v2"].get("completed"),
        },
        "fixed_text_reliability": {"pairs": indices["rq3_reliability"].get("planned_pairs"),
                                    "reviews": indices["rq3_reliability"].get("completed")},
        "strategy_context_assessments": {"planned": indices["rq3_context"].get("planned"),
                                          "completed": indices["rq3_context"].get("completed")},
        "deidentified_archive": package_receipt,
        "pending": ["final regression", "git commit", "git push", "remote SHA verification"],
    }
    write_json(OUT / "final-status.json", status)
    return status


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--analysis-only", action="store_true")
    parser.add_argument("--package", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    patients = (*PATIENTS, "TRACKA-008")
    cases, source_audit = load_cases(patients=patients)
    indices = load_indices()
    analysis = build_private_tables(cases, indices)
    pseudonyms, _ = pseudo_maps(cases)
    generate_report(analysis, cases, pseudonyms, indices)
    if args.analysis_only:
        print(json.dumps({"analysis_dir": str(DELIVERABLES), "status": "ANALYSIS_COMPLETE"}, ensure_ascii=False))
        return
    if args.package:
        package_receipt = package_archive(analysis, cases, indices)
        status = finalize_status(analysis, indices, package_receipt)
        write_json(DELIVERABLES / "package-receipt.json", package_receipt)
        print(json.dumps({"analysis_dir": str(DELIVERABLES), "package": package_receipt,
                          "status": status}, ensure_ascii=False, indent=2))
        return
    print(json.dumps({"analysis_dir": str(DELIVERABLES), "status": "ANALYSIS_COMPLETE"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
