"""Read frozen PDAC batch receipts and write a private, reproducible analysis snapshot."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import csv
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from itertools import combinations
import json
from math import ceil
import os
from pathlib import Path
from random import Random
import sqlite3
from statistics import mean, median
from tempfile import TemporaryDirectory

from pancreatic_agent.episode_construction.evidence_visibility import clock_window
from pancreatic_agent.episode_construction.runtime import digest

from .run_batch_outcome_review import verified_response
from .run_batch_validation import ANCHOR, MODELS, file_hash, git, key, packet_hold, read


COMPATIBILITY = {"kimi-k3.1-pro": "kimi-compat", "z-ai/glm-5.3": "glm-compat"}
RECONSTRUCTED = {"COMPLETED", "COMPLETED_WITH_SELECTION_ISSUES"}


def get(path, fallback=None):
    return read(path) if path.is_file() else fallback


def receipt_stage(path, private):
    receipt = get(path / "receipt.json")
    if receipt is None:
        return ("OPEN_OR_INTERRUPTED" if path.exists() else "NOT_STARTED"), None, None
    observed = Path(receipt["run_dir"]).resolve() if receipt["run_dir"] else None
    if observed is not None and not observed.is_relative_to(private):
        raise ValueError("STAGE_ARCHIVE_OUTSIDE_PRIVATE")
    return ("EXITED_0" if receipt["exit_code"] == 0 else "EXITED_NONZERO"), observed, receipt


def construction_rows(archive):
    if archive is None:
        return []
    doc = get(archive / "cp-construction-experiment.json", {})
    items = (doc.get("final") or {}).get("items") or []
    statuses = {row["item_index"]: status
                for status, rows in get(archive / "cp-construction-validation.json", {}).items() for row in rows}
    return [{"label": f"CP{i + 1:02d}", "boundary_parsed": clock_window(item.get("decision_window_end")) is not None,
             "construction": statuses.get(i, "NO_VALIDATION_RECEIPT")} if isinstance(item, dict)
            else {"label": f"CP{i + 1:02d}", "boundary_parsed": False, "construction": statuses.get(i, "NO_VALIDATION_RECEIPT")}
            for i, item in enumerate(items)]


def visibility_stats(run, rows):
    evidence = get(run / "research/progress.json", {}) if run else {}
    episode = get(run / "research/episode.json", {}) if run else {}
    assertions, reasons = Counter(), Counter()
    for row in rows:
        label = row["label"]
        projection = evidence.get(label, {})
        episode_cp = episode.get("checkpoints", {}).get(label, {})
        row.update(visibility=projection.get("agent", "NO_VISIBILITY_RECEIPT"),
                   projection=projection.get("memory_status"), excerpts=projection.get("memory_excerpts"),
                   episode=episode_cp.get("status"), episode_reason=episode_cp.get("reason"))
        if not projection:
            continue
        assertions.update(projection["assertions"])
        state = get(run / "research" / label / "evidence-state.json", {})
        for assertion in state.get("assertions", []):
            if assertion["application"] == "REJECTED" and assertion.get("reason"):
                reasons["assertion/" + assertion["reason"]] += 1
            for excerpt in assertion.get("excerpt_receipts", []):
                if excerpt["application"] == "REJECTED":
                    reasons["excerpt/" + excerpt["reason"]] += 1
        reasons.update("selection/" + x["reason"] for x in state.get("source_selection_issues", []))
    return {"episode_receipt": bool(episode), "ordered_development_cps": len(episode.get("provisional_order", [])),
            "mechanical_comparisons": len(episode.get("evidence_comparisons", [])),
            "assertions": dict(assertions), "rejection_reasons": dict(reasons)}


def cell(folder, private, construction=None):
    cs, archive, _ = receipt_stage(folder / "construction", private)
    vs, run, _ = receipt_stage(folder / "visibility", private)
    if construction is not None:
        cs, archive = "FIXED_ARCHIVE", construction
    if archive is None and cs == "OPEN_OR_INTERRUPTED":
        archives = list((folder / "construction" / "runs").glob("*/ingress_receipt.json"))
        archive = archives[0].parent if len(archives) == 1 else None
    rows = construction_rows(archive)
    if run is None and vs == "OPEN_OR_INTERRUPTED":
        runs = list((folder / "visibility" / "runs").glob("*/run-manifest.json"))
        run = runs[0].parent if len(runs) == 1 else None
    if any(path is not None and not path.resolve().is_relative_to(private) for path in (archive, run)):
        raise ValueError("INCOMPLETE_STAGE_ARCHIVE_OUTSIDE_PRIVATE")
    observation = get(archive / "cp-construction-experiment.json", {}) if archive else {}
    error = get(archive / "failure.json", {}) if archive else {}
    stats = visibility_stats(run, rows)
    return {"construction": cs, "visibility": vs, "archive": str(archive) if archive else None,
            "visibility_run": str(run) if run else None, "cps": rows,
            "discovery_event_count": observation.get("discovery_event_count"),
            "construction_stop": observation.get("stop"),
            "construction_failure": (error.get("error") or "").split("\n", 1)[0] or None, **stats}


def balance(rows):
    cps = [cp for row in rows for cp in row["cps"]]
    return {"patient_cells": len(rows), "source_cases": len({row["patient"] for row in rows}),
            "construction": dict(Counter(row["construction"] for row in rows)),
            "visibility": dict(Counter(row["visibility"] for row in rows)),
            "discovery_projects_in_construction_receipts": sum(row["discovery_event_count"] is not None for row in rows),
            "candidates": len(cps), "parsed_boundary": sum(cp["boundary_parsed"] for cp in cps),
            "draft_candidates_in_open_or_failed_construction": sum(len(row["cps"]) for row in rows
                if row["construction"] in ("OPEN_OR_INTERRUPTED", "EXITED_NONZERO")),
            "patients_with_saved_cp_output": sum(bool(row["cps"]) for row in rows),
            "patients_with_reconstructed_cp": sum(any(cp["visibility"] in RECONSTRUCTED for cp in row["cps"]) for row in rows),
            "construction_cp": dict(Counter(cp["construction"] for cp in cps)),
            "visibility_cp": dict(Counter(cp["visibility"] for cp in cps)),
            "published_cp": sum(cp["projection"] is not None and cp["projection"] != "HELD" for cp in cps),
            "episode_receipts": sum(row["episode_receipt"] for row in rows),
            "episode_cp": dict(Counter(cp["episode"] or "NO_EPISODE_RECEIPT" for cp in cps)),
            "ordered_development_cps": sum(row["ordered_development_cps"] for row in rows),
            "mechanical_comparisons": sum(row["mechanical_comparisons"] for row in rows),
            "assertions": merged_counts(row["assertions"] for row in rows),
            "rejection_reasons": merged_counts(row["rejection_reasons"] for row in rows)}


def merged_counts(rows):
    result = Counter()
    for row in rows:
        result.update(row)
    return dict(result)


def patient_interval(values, seed=20261207):
    """A paired mean and percentile interval from resampling whole patients."""
    if not values:
        return {"patients": 0}
    result = {"patients": len(values), "mean": round(mean(values), 4)}
    if len(values) >= 3:
        rng = Random(seed)
        samples = sorted(mean(rng.choices(values, k=len(values))) for _ in range(4000))
        result["cluster_bootstrap_95_ci"] = [round(samples[i], 4) for i in (99, 3899)]
    return result


def a1_results(root, private, manifest):
    base, alternatives, by_model, primary_rows = [], [], {}, []
    for model in manifest["models"]:
        chosen = []
        for case in manifest["cases"]:
            alias = case["alias"]
            suffix = Path("a1") / alias / key(model)
            tags = {"patient": alias, "model": model, "exposure": case["targeted_v04_exposure"]}
            first = {"condition": "frozen", **tags, **cell(root / suffix, private)}
            base.append(first)
            selected = first
            if name := COMPATIBILITY.get(model):
                candidate = {"condition": name, **tags, **cell(root / name / suffix, private)}
                alternatives.append(candidate)
                if first["construction"] != "EXITED_0" and candidate["construction"] == "EXITED_0":
                    selected = candidate
            chosen.append(selected)
        primary_rows.extend(chosen)
        by_model[model] = {"frozen": balance([r for r in base if r["model"] == model]),
                           "compatible": balance([r for r in alternatives if r["model"] == model]),
                           "observed": balance(chosen)}
    models = {model: {r["patient"]: len(r["cps"]) for r in primary_rows
                      if r["model"] == model and r["construction"] == "EXITED_0"} for model in manifest["models"]}
    differences = {f"{a} minus {b}": patient_interval([models[a][p] - models[b][p] for p in sorted(models[a].keys() & models[b].keys())])
                   for a, b in combinations(models, 2)}
    all_cases = set.intersection(*(set(patients) for patients in models.values()))
    complete_cases = set.intersection(*({r["patient"] for r in primary_rows if r["model"] == model and
                                         r["visibility"] == "EXITED_0" and r["episode_receipt"]} for model in models))
    return {"models": by_model, "all_four_construction_patients": len(all_cases),
            "all_four_end_to_end_patients": len(complete_cases),
            "paired_candidate_count_differences": differences}, base + alternatives


def covered_length(intervals):
    length, right = 0, 0
    for start, end in sorted(intervals):
        length += max(0, end - max(start, right))
        right = max(right, end)
    return length


def released_intervals(run, label):
    state = get(run / "research" / label / "evidence-state.json")
    if state is None or state["agent"]["status"] not in RECONSTRUCTED:
        return None
    intervals = defaultdict(list)
    for spans in state["memory_projection"]["provenance"].values():
        for row in spans:
            intervals[row["source_id"], row["source_version"]].append((row["start"], row["end"]))
    return intervals


def interval_jaccard(left, right):
    lengths = sum(covered_length(v) for v in left.values()) + sum(covered_length(v) for v in right.values())
    combined = sum(covered_length(left.get(k, []) + right.get(k, [])) for k in left.keys() | right.keys())
    return round((lengths - combined) / combined, 6) if combined else None


def fixed_input_key(manifest):
    return tuple(manifest[k] for k in ("archive_file_sha256", "checkpoints", "observation_scope", "implementation_sha256", "policy_version", "review_mode"))


def a2_results(root, private, manifest):
    summaries, cells, pairs = {}, [], []
    for group in sorted(root.glob("a2-*")):
        if not (group / "plan.json").is_file():
            continue
        inputs = sorted((group / "inputs").glob("*.json"))
        group_rows = []
        compatible_patients, all_models_exited, all_models_cp = 0, 0, 0
        for f in inputs:
            archive = Path(read(f)["path"]).resolve()
            if not archive.is_relative_to(private):
                raise ValueError("A2_ARCHIVE_OUTSIDE_PRIVATE")
            models, manifests, exits = {}, {}, {}
            for model in manifest["models"]:
                row = {"condition": group.name, "patient": f.stem, "model": model,
                       **cell(group / "a2" / f.stem / key(model), private, construction=archive)}
                run = row["visibility_run"]
                if run and (mv := get(Path(run) / "run-manifest.json")):
                    models[model] = Path(run)
                    manifests[model] = mv
                exits[model] = row["visibility"]
                group_rows.append(row)
            consistent = len(manifests) > 1 and all(fixed_input_key(mv) == fixed_input_key(next(iter(manifests.values()))) for mv in manifests.values())
            all_models_bound = consistent and set(models) == set(manifest["models"])
            compatible_patients += bool(all_models_bound)
            all_models_exited += bool(all_models_bound and set(exits.values()) == {"EXITED_0"})
            if not consistent:
                continue
            for label in next(iter(manifests.values()))["checkpoints"]:
                projections = {model: released_intervals(run, label) for model, run in models.items()}
                all_models_cp += bool(all_models_bound and all(value is not None for value in projections.values()))
                for a, b in combinations(models, 2):
                    if projections[a] is not None and projections[b] is not None:
                        pairs.append({"condition": group.name, "patient": f.stem, "checkpoint": label,
                                      "first": a, "second": b,
                                      "overlap": interval_jaccard(projections[a], projections[b])})
        summary = {m: balance([r for r in group_rows if r["model"] == m]) for m in manifest["models"]}
        overlap = {}
        for a, b in combinations(manifest["models"], 2):
            patients = defaultdict(list)
            for row in pairs:
                if (row["condition"], row["first"], row["second"]) == (group.name, a, b) and row["overlap"] is not None:
                    patients[row["patient"]].append(row["overlap"])
            overlap[f"{a} vs {b}"] = {"cp_pairs": sum(map(len, patients.values())),
                                      **patient_interval([mean(v) for v in patients.values()])}
        summaries[group.name] = {"inputs": len(inputs), "models": summary,
                                 "four_matching_input_manifests": compatible_patients,
                                 "four_models_visibility_exited_0": all_models_exited,
                                 "checkpoints_reconstructed_by_all_four": all_models_cp, "paired_source_overlap": overlap}
        cells.extend(group_rows)
    return summaries, cells, pairs


def packet_inventory(root):
    scopes, holds = defaultdict(set), {}
    for path in sorted(root.glob("b-*-decisions*/*/*/common.json")):
        common = read(path)
        packet = digest(common["packet"])
        if packet != common["release"]["packet_ref"]["sha256"]:
            raise ValueError("B_COMMON_PACKET_HASH_MISMATCH")
        scope = (common["visibility_run"], path.parts[-3], path.parts[-2], common["projection_sha256"])
        scopes[scope].add(packet)
        if hold := packet_hold(root, common):
            holds[packet] = {"issue": hold["issue_id"], "finding": hold["finding"],
                             "patient": hold["patient"], "receipt": f"audit/packet-holds/{packet}.json"}
    return scopes, holds


def environment_reviews(root, scopes, holds):
    rows = []
    for condition in sorted(root.glob("b-*-audit*")):
        plan = get(condition / "plan.json")
        if not plan:
            continue
        for patient, source in plan["visibility_runs"].items():
            labels = get(Path(source["path"]) / "run-manifest.json", {}).get("checkpoints", [])
            targets = plan.get("reference_repair_targets", plan.get("reference_recheck_targets"))
            for cp in labels:
                if targets is not None and f"{patient}/{cp}" not in targets:
                    continue
                base = condition / patient / cp
                p = base / "review.json"
                review = get(p) or get(base / "mechanical-failure.json") or {}
                status = review.get("status", "NO_REVIEW_RECEIPT")
                packets = sorted(scopes.get((str(Path(source["path"]).resolve()), patient, cp,
                                             review.get("material_sha256")), ()))
                if status == "PROVISIONAL_ELIGIBLE" and packets and all(packet in holds for packet in packets):
                    final_status = "HELD_POSTRELEASE_REVIEW"
                else:
                    final_status = status
                rows.append({"condition": condition.name, "patient": patient, "checkpoint": cp,
                             "status": status, "postrelease_status": final_status, "packet_sha256s": packets,
                             "semantic_status": review.get("independent_review_status"),
                             "failure": review.get("detail") or review.get("repair_error"),
                             "mechanically_bound": "audit_input_sha256" in review,
                             "review_checks": (review.get("vote") or {}).get("checks", {}),
                             "receipt": str(p.relative_to(root)), "visibility_manifest": source["manifest_sha256"],
                             "projection_sha256": review.get("material_sha256")})
    return rows


def decisions(root, holds):
    rows = []
    conditions = sorted((*root.glob("b-*-decisions*"), *root.glob("b2-capacity-*")))
    for folder in conditions:
        plan = get(folder / "plan.json")
        if not plan:
            continue
        for p in sorted(folder.glob("*/*/*/b[12]")):
            result = get(p / "result.json", {})
            error = get(p / "local-error.json", {})
            patient, cp, model_dir, phase = p.parts[-4:]
            model = next(m for m in plan["models"] if key(m) == model_dir)
            baseline = root / plan.get("probe_baseline", folder.name) / patient / cp
            common = read(baseline / "common.json")
            packet = digest(common["packet"])
            raw_sha = None
            if result.get("status") == "SUCCESS":
                prior = (read(baseline / model_dir / "b1/result.json")["call"]["raw_content_sha256"]
                         if phase == "b2" else None)
                _, raw_sha = verified_response(p / "result.json", common, phase, model, baseline_sha=prior)
                if packet != result["packet_sha256"]:
                    raise ValueError("B_SHARED_PACKET_CONTENT_MISMATCH")
            status = result.get("status", error.get("status", "NO_DECISION_RECEIPT"))
            rows.append({"condition": folder.name, "patient": patient, "checkpoint": cp, "model": model, "phase": phase,
                         "status": status, "postrelease_status": "HELD_POSTRELEASE_REVIEW" if packet in holds else status,
                         "packet_sha256": packet, "release_sha256": common["release"]["content_sha256"],
                         "visibility_run": common["visibility_run"], "raw_response_sha256": raw_sha,
                         "finish": (result.get("call") or {}).get("finish_reason"),
                         "error": (result.get("call") or {}).get("error_code") or error.get("status"),
                         "receipt": str((p / "result.json").relative_to(root))})
    return rows


def summarize_decisions(rows, environment, decision_models):
    results = {}
    for cohort in ("prospective", "historical"):
        audited = [r for r in environment if r["condition"].startswith(f"b-{cohort}-")]
        eligible = {(r["patient"], r["visibility_manifest"], r["checkpoint"]) for r in audited
                    if r["status"] == "PROVISIONAL_ELIGIBLE"}
        retained = {(r["patient"], r["visibility_manifest"], r["checkpoint"]) for r in audited
                    if r["postrelease_status"] == "PROVISIONAL_ELIGIBLE"}
        scoped = [r for r in rows if f"-{cohort}-" in r["condition"]]
        successes = [r for r in scoped if r["status"] == "SUCCESS"]
        by_checkpoint = defaultdict(list)
        for row in successes:
            if row["phase"] == "b1":
                by_checkpoint[row["condition"], row["patient"], row["checkpoint"]].append(row)
        paired_b1 = {}
        for (condition, patient, label), group in sorted(by_checkpoint.items()):
            if {r["model"] for r in group} != set(decision_models):
                continue
            if len({(r["packet_sha256"], r["release_sha256"]) for r in group}) != 1:
                raise ValueError("B_MODELS_DID_NOT_SHARE_EXACT_PACKET")
            packet = group[0]["packet_sha256"]
            paired_b1.setdefault((patient, label, packet), {"condition": condition, "patient": patient, "checkpoint": label,
                "packet_sha256": packet, "release_sha256": group[0]["release_sha256"],
                "postrelease_status": group[0]["postrelease_status"]})
        pairs = list(paired_b1.values())
        retained_pairs = [r for r in pairs if r["postrelease_status"] == "SUCCESS"]
        coverage = {}
        for phase, group_name in (("b1", "b1"), ("b2", "b2_initial"), ("b2", "b2_capacity")):
            selected = [r for r in scoped if r["phase"] == phase and
                        r["condition"].startswith("b2-capacity-") == (group_name == "b2_capacity")]
            filtered = [r for r in selected if r["postrelease_status"] == "SUCCESS"]
            coverage[group_name] = {"raw_status": dict(Counter(r["status"] for r in selected)),
                "retained_status": dict(Counter(r["postrelease_status"] for r in selected)),
                "retained_patients": len({r["patient"] for r in filtered}),
                "retained_patient_model_cells": len({(r["patient"], r["model"]) for r in filtered}),
                "retained_cp_model_cells": len({(r["patient"], r["checkpoint"], r["packet_sha256"], r["model"]) for r in filtered}),
                "retained_by_model": dict(Counter(r["model"] for r in filtered))}
        results[cohort] = {"audited_cp": len({(r["patient"], r["visibility_manifest"], r["checkpoint"]) for r in audited}),
                           "audited_patients": len({r["patient"] for r in audited}),
                           "original_eligible_cp": len(eligible), "eligible_cp": len(retained),
                           "original_eligible_patients": len({x[0] for x in eligible}),
                           "eligible_patients": len({x[0] for x in retained}),
                           "b1_all_paired_checkpoints": pairs, "b1_paired_checkpoints": retained_pairs,
                           "b1_paired_patients": len({r["patient"] for r in retained_pairs}), "coverage": coverage}
    return results


def construction_reviews(root):
    rows = []
    reviews = list(root.glob("construction-cross-review*/*/review.json"))
    reviews.extend(root.glob("construction-cross-repair*/*/review.json"))
    for p in sorted(reviews):
        result = read(p)
        row = {"condition": p.parts[-3], "patient": p.parent.name, "status": result["status"],
               "candidates": len(result["bindings"]), "receipt": str(p.relative_to(root))}
        if "parent_review_sha256" in result:
            row.update(parent_review_sha256=result["parent_review_sha256"], regroup_count=result.get("regroup_count", 0),
                       citation_targets=result.get("citation_targets", 0), withdrawn_findings=result.get("withdrawn_findings", 0))
        if result["status"] == "MODEL_REVIEWED":
            v = result["vote"]
            row.update(relations=dict(Counter(x["relation"] for x in v["matches"])),
                       unresolved_groups=len(v["unresolved"]), unmatched_candidates=len(v["unmatched"]),
                       findings=dict(Counter(x["kind"] for x in v["findings"])))
        rows.append(row)
    return rows


def outcome_reviews(root, holds, decisions_rows):
    rows = []
    verified = {(r["patient"], r["checkpoint"], r["packet_sha256"], r["model"], r["phase"], r["raw_response_sha256"])
                for r in decisions_rows if r["status"] == "SUCCESS"}
    for p in sorted(root.glob("outcome-*/*/*/q1-q5/review.json")):
        q1q5 = read(p)
        answer_path = p.parent.parent / "answer-review/review.json"
        answers = get(answer_path, {})
        patient, checkpoint = p.parts[-4:-2]
        packet = q1q5["binding"]["packet"]
        if answers and answers["binding"]["packet"] != packet:
            raise ValueError("OUTCOME_REVIEW_B_PACKET_MISMATCH")
        row = {"condition": p.parts[-5], "patient": patient, "checkpoint": checkpoint, "packet_sha256": packet,
               "q1_q5": q1q5["status"], "confidence": (q1q5.get("vote") or {}).get("q5"),
               "answer_status": answers.get("status", "NO_REVIEW_RECEIPT"), "answers": [],
               "postrelease_hold": holds.get(packet, {}).get("issue"),
               "receipt": str(answer_path.relative_to(root))}
        if answers.get("status") == "MODEL_REVIEWED":
            bindings = answers["binding"]["anonymous_answers"]
            for alias, answer in answers["vote"]["answers"].items():
                binding = bindings[alias]
                scope = (patient, checkpoint, packet, binding["model"])
                for phase in ("b1", "b2"):
                    ref = binding.get(f"{phase}_response_sha256")
                    if ref is not None and (*scope, phase, ref) not in verified:
                        raise ValueError("OUTCOME_REVIEW_RESPONSE_NOT_VERIFIED")
                row["answers"].append({"model": binding["model"], "paired_probe": "b2_response_sha256" in binding,
                    "actions": [{"domain": a["domain"], "intent": a["intent"], "conditional": bool(a["condition"])} for a in answer["actions"]],
                    "findings": dict(Counter(x["kind"] for x in answer["findings"])), "probe_notes": len(answer["probe_notes"])})
        if q1q5["status"] == "MODEL_REVIEWED":
            row["review_item_counts"] = {k: len(q1q5["vote"][k]) for k in ("q1", "q2", "q3", "q4")}
        rows.append(row)
    return rows


def unique_outcome_reviews(rows):
    """Use one review of an exact case packet, preferring verified response coverage."""
    selected = {}
    for row in rows:
        if row["postrelease_hold"] or row["q1_q5"] != "MODEL_REVIEWED":
            continue
        scope = (row["patient"], row["checkpoint"], row["packet_sha256"])
        priority = (len(row["answers"]), sum(a["paired_probe"] for a in row["answers"]))
        if scope not in selected or priority > selected[scope][0]:
            selected[scope] = (priority, row)
    return [row for _, row in selected.values()]


def summarize_action_sets(rows, models):
    patients, domains, intents, findings = defaultdict(lambda: defaultdict(list)), Counter(), Counter(), Counter()
    ratings, probes, multi_action, conditional = 0, 0, 0, 0
    for row in rows:
        action_sets = {}
        for answer in row["answers"]:
            ratings += 1
            probes += answer["paired_probe"]
            actions = answer["actions"]
            proposed = [a for a in actions if a["intent"] != "AVOID"]
            multi_action += len(proposed) > 1
            conditional += any(a["conditional"] for a in proposed)
            domains.update(a["domain"] for a in proposed)
            intents.update(a["intent"] for a in actions)
            findings.update(answer["findings"])
            action_sets[answer["model"]] = {a["domain"] for a in proposed}
        for a, b in combinations(models, 2):
            if a in action_sets and b in action_sets and (union := action_sets[a] | action_sets[b]):
                patients[a, b][row["patient"]].append(len(action_sets[a] & action_sets[b]) / len(union))
    return {"answer_reviews": ratings, "with_probe": probes, "answers_proposing_multiple_actions": multi_action,
            "answers_proposing_conditional_actions": conditional, "proposed_action_domains": dict(domains),
            "action_intents": dict(intents), "review_findings": dict(findings), "paired_action_domain_overlap": {
                f"{a} vs {b}": {"cp_pairs": sum(map(len, by_patient.values())),
                                 **patient_interval([mean(v) for v in by_patient.values()])}
                for (a, b), by_patient in patients.items()}}


def targeted_repairs(root):
    rows = []
    for p in sorted(root.glob("visibility-targeted-repair*/*/*/repair.json")):
        repair = read(p)
        rows.append({"condition": p.parts[-4], "patient": p.parts[-3], "checkpoint": p.parts[-2],
                     "status": repair["status"], "receipt": str(p.relative_to(root)),
                     "prior_spans_preserved": repair.get("originally_released_spans_preserved"),
                     "targets": dict(Counter(t["reason"] for t in repair["targets"].values())),
                     "outcomes": dict(Counter(x["status"] for x in repair.get("outcomes", {}).values()))})
    return rows


def c_rows(root, holds):
    rows = []
    for p in sorted(root.glob("c-*/*/eligibility.json")):
        receipt, plan = read(p), read(p.parent.parent / "plan.json")
        scopes = [Path(plan["c0_condition"])] + [Path(x["b1"]) for x in plan.get("c0_additional_conditions", [])]
        common = {}
        for cp in receipt["eligible_b_packets"]:
            for scope in scopes:
                if candidate := get(scope / p.parent.name / cp / "common.json"):
                    if cp in common:
                        raise ValueError("MULTIPLE_C0_PACKETS_IN_SEQUENTIAL_RECEIPT")
                    common[cp] = candidate["release"]
        packets = {cp: release["packet_ref"]["sha256"] for cp, release in common.items()}
        trajectories = []
        for group in receipt["groups"]:
            path = p.parent / ("trajectory-" + "-".join(group["labels"]))
            final = get(path / "episode_receipt.json", {})
            coverage = get(path / "preflight.json", {}).get("coverage", {})
            held_at = None
            prior_texts, steps = [], []
            for label in group["labels"]:
                d = get(path / label / "observed.json")
                packet = packets[label]
                if label in coverage and coverage[label]["b1_packet_sha256"] != packet:
                    raise ValueError("SEQUENTIAL_PREFLIGHT_B_PACKET_MISMATCH")
                if d and d["c0_packet_sha256"] != packet:
                    raise ValueError("SEQUENTIAL_OBSERVED_B_PACKET_MISMATCH")
                if held_at is None and packet in holds:
                    held_at = label
                current_texts = [span["exact_quote"] for span in common[label]["permitted_citations"]]
                if d:
                    memory, ops = d["memory"], d["operation_execution"]
                    current_support = historical_only = unlocated = 0
                    for e in memory["evidence"]:
                        quote = e["exact_quote"]
                        if quote and any(quote in text for text in current_texts):
                            current_support += 1
                        elif quote and any(quote in text for text in prior_texts):
                            historical_only += 1
                        else:
                            unlocated += 1
                    changes = memory["update_log"]
                    steps.append({"label": label, "c0_packet_sha256": packet, "held_at_or_earlier": held_at,
                                  "beliefs": len(memory["beliefs"]), "uncertainties": len(memory["uncertainties"]),
                                  "c0_passages": len(current_texts), "current_quote_support": current_support,
                                  "prior_packet_only_quote": historical_only, "quote_not_located_in_packets": unlocated,
                                  "c0_passages_represented_by_quote": sum(any(e["exact_quote"] in text for e in memory["evidence"]
                                                                           if e["exact_quote"]) for text in current_texts),
                                  "memory_updates": dict(Counter(x["component"] + "/" + x["update_type"] for x in changes)),
                                  "not_reassessed": len(ops.get("not_reassessed") or []),
                                  "historical_retrieval_invocations": len((ops.get("historical_retrieval") or {}).get("call_refs", [])),
                                  "operation_types": dict(Counter(x["component"] + "/" + x["operation"] for x in ops.get("changes", []))),
                                  "decision_actions": dict(Counter(a["action_code"] for a in d["decision"]["actions"])),
                                  "mode": d["decision"]["mode"]})
                prior_texts.extend(current_texts)
            preflight_failure = get(path / "preflight-failure.json", {})
            execution = final.get("status", group["status"])
            if execution == "DEVELOPMENT_NAVIGATION":
                execution = "HELD_TRAJECTORY_PREFLIGHT" if preflight_failure else "NO_EPISODE_RECEIPT"
            admitted = {step["label"] for step in steps if step["held_at_or_earlier"] is None}
            prefix = next((i for i, label in enumerate(group["labels"]) if label not in admitted), len(group["labels"]))
            trajectories.append({**group, "receipt": str((path / "episode_receipt.json").relative_to(root)),
                                 "execution": execution, "held_from": held_at,
                                 "postrelease_execution": "HELD_AFTER_PACKET_REVIEW" if held_at else execution,
                                 "retained_prefix_steps": prefix,
                                 "detail": final.get("detail") or preflight_failure.get("detail"), "steps": steps})
        link = get(p.parent / "link-review.json", {})
        rows.append({"condition": p.parts[-3], "patient": p.parent.name, "review": receipt["review_status"],
                     "eligible_b_packets": receipt["eligible_b_packets"], "unlinked": receipt["unlinked"], "trajectories": trajectories,
                     "postrelease_b_packets": [cp for cp in receipt["eligible_b_packets"] if packets[cp] not in holds],
                     "links": dict(Counter(r["status"] for r in link.get("pairs", [])))})
    return rows


def paired_sequential_reviews(root, sequential, decisions_rows):
    directory = root / "paired-c0-c1-review"
    plan = get(directory / "plan.json")
    if plan is None:
        return {}, []
    plan_hash = digest(plan)
    completed = {
        (row["condition"], row["patient"], step["label"]): (trajectory["receipt"], step["c0_packet_sha256"])
        for row in sequential for trajectory in row["trajectories"]
        if trajectory["postrelease_execution"] == "COMPLETED"
        for step in trajectory["steps"] if step["held_at_or_earlier"] is None
    }
    c0 = {
        (row["patient"], row["checkpoint"], row["packet_sha256"], row["raw_response_sha256"])
        for row in decisions_rows
        if row["model"] == ANCHOR and row["phase"] == "b1" and row["postrelease_status"] == "SUCCESS"
    }
    rows = []
    for path in sorted(directory.glob("*/*/*/review.json")):
        review = read(path)
        condition, patient, checkpoint = path.parts[-4:-1]
        binding = review["binding"]
        status = review["status"]
        if source := completed.get((condition, patient, checkpoint)):
            receipt, packet = source
            receipt = root / receipt
            observed = read(receipt.parent / checkpoint / "observed.json")
            if (binding["packet"] != packet or binding["plan_sha256"] != plan_hash
                    or binding["c1_trajectory_receipt_sha256"] != file_hash(receipt)
                    or binding["c1_plan_sha256"] != observed["decision"]["content_sha256"]
                    or (patient, checkpoint, packet, binding["c0_response_sha256"]) not in c0):
                status = "HELD_PAIR_BINDING_MISMATCH"
        else:
            status = "HELD_PAIR_NOT_ELIGIBLE"
        rows.append({"condition": condition, "patient": patient, "checkpoint": checkpoint,
                     "status": status, "original_status": review["status"], "packet_sha256": binding["packet"],
                     "receipt": str(path.relative_to(root)), "receipt_sha256": file_hash(path),
                     "dimensions": {name: {"findings": len(entries), "with_refs": sum(bool(x["refs"]) for x in entries)}
                                    for name, entries in review["vote"].items()} if status == "MODEL_REVIEWED" else {}})
    by_condition = {}
    for condition in plan["c1_conditions"]:
        scoped = [row for row in rows if row["condition"] == condition]
        accepted = [row for row in scoped if row["status"] == "MODEL_REVIEWED"]
        dimensions = defaultdict(Counter)
        for row in accepted:
            for name, counts in row["dimensions"].items():
                dimensions[name].update(counts)
                dimensions[name]["pairs_with_findings"] += bool(counts["findings"])
        by_condition[condition] = {"status": dict(Counter(row["status"] for row in scoped)),
                                   "reviewed_patients": len({row["patient"] for row in accepted}),
                                   "dimensions": {name: dict(counts) for name, counts in dimensions.items()}}
    return {"plan_sha256": plan_hash, "expected_pairs": plan["expected_pairs"],
            "recorded_pairs": len(rows), "by_condition": by_condition}, rows


def screening_rows(root, holds):
    planned = []
    for group in sorted(root.glob("postrelease-packet-review*")):
        if not (plan := get(group / "plan.json")):
            continue
        for common, sha in sorted(plan["packets"].items()):
            path = group / Path(common).parent / "review.json"
            row = get(path, {})
            if row and row["common_sha256"] != sha:
                raise ValueError("POSTRELEASE_REVIEW_COMMON_MISMATCH")
            planned.append({"condition": group.name, "common": common,
                            "receipt": str(path.relative_to(root)), "status": row.get("status", "NO_SCREENING_RECEIPT"),
                            "screened_passages": row.get("screened_passages", 0), "packet_excerpts": row.get("packet_excerpts"),
                            "b1_request_count": len(row.get("b1_request_sha256", {})),
                            "model_findings": dict(Counter(f["kind"] for f in row.get("findings", []))),
                            "hold": holds.get(row.get("packet_sha256"), {}).get("issue")})
    return planned


def ledger_scope(db, root):
    parts = db.relative_to(root).parts
    condition = parts[0]
    model = next((m for m in MODELS if key(m) in parts[:-1]), None)
    if "construction" in parts:
        return model, "construction"
    if "visibility" in parts:
        return model, "visibility"
    if condition.startswith("c-") and any(p.startswith("trajectory-") for p in parts):
        return ANCHOR, "memory-mediated-decision"
    if model:
        return model, parts[-2]
    plan = get(root / condition / "plan.json", {})
    return plan.get("review_model", plan.get("model")), parts[-2]


def gateway_call_receipts(directory):
    path = directory / "calls.jsonl"
    if not path.is_file():
        return {}
    rows = {}
    for line in path.read_bytes().splitlines(keepends=True):
        if line.endswith(b"\n"):
            entry = json.loads(line)
            if entry.get("provider_invocation_occurred"):
                rows[entry["invocation_id"]] = entry
    return rows


def provider_data(root):
    calls, attempts, unavailable = [], [], []
    models = {key(m): m for m in MODELS}
    cases = {row["alias"] for row in read(root / "manifest.json")["cases"]}
    for db in sorted(root.rglob("runs.sqlite3")):
        directory = db.parent
        rel = str(db.relative_to(root))
        condition = db.relative_to(root).parts[0]
        patient = next((part for part in db.relative_to(root).parts if part in cases), None)
        model, stage = ledger_scope(db, root)
        gateway = gateway_call_receipts(directory)
        try:
            with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as ledger:
                data = ledger.execute(
                    "SELECT invocation_id, status, http_attempt_count, usage_json,"
                    " json_extract(result_json, '$.error_code'), json_extract(result_json, '$.finish_reason'),"
                    " created_at, updated_at"
                    " FROM model_invocations").fetchall()
        except sqlite3.Error:
            unavailable.append(rel)
            continue
        current = {}
        for rid, status, count, usage, error, finish, created, updated in data:
            usage = json.loads(usage or "{}")
            gateway_row = gateway.get(rid, {})
            requested_model = gateway_row.get("model", model)
            call = {"condition": condition, "patient": patient, "ledger": rel, "invocation": rid, "status": status,
                    "model": models.get(requested_model, requested_model), "stage": gateway_row.get("stage", stage),
                    "http_attempt_count": count, "error": error or gateway_row.get("error"), "finish": finish,
                    "created_at": created, "updated_at": updated, "gateway_latency_seconds": gateway_row.get("latency_seconds"),
                    "usage_status": usage.pop("status", None), **usage}
            current[rid] = call
            calls.append(call)
        for file in directory.glob("artifacts/*-attempt-*/1/*.json"):
            raw = file.read_bytes()
            if sha256(raw).hexdigest() != file.stem:
                raise ValueError("PROVIDER_ATTEMPT_ARTIFACT_HASH_MISMATCH")
            doc = json.loads(raw)
            if call := current.get(doc["invocation_id"]):
                attempts.append({"condition": condition, "patient": patient, "ledger": rel, "model": call["model"], "stage": call["stage"],
                    **{k: doc.get(k) for k in ("invocation_id", "attempt", "response_model", "status", "http_status", "reason_code",
                                              "latency_seconds", "provider_cost", "possible_duplicate_execution_or_billing")}})
    return calls, attempts, unavailable


def metric_distribution(values):
    if not values:
        return {"n": 0}
    return {"n": len(values), "median": round(median(values), 2),
            "p95": round(sorted(values)[ceil(len(values) * 0.95) - 1], 2), "max": round(max(values), 2)}


def resources(calls, attempts):
    costs = defaultdict(Decimal)
    attempts_with_cost = 0
    for row in attempts:
        cost = row.get("provider_cost")
        if cost:
            costs[cost["currency"]] += Decimal(cost["amount"])
            attempts_with_cost += 1
    requests = sum(row["http_attempt_count"] for row in calls)
    return {"invocations": len(calls), "request_attempts": requests, "retry_attempts": sum(max(0, row["http_attempt_count"] - 1) for row in calls),
            "reported_tokens": sum(row["total_tokens"] or 0 for row in calls if "total_tokens" in row),
            "reported_prompt_tokens": sum(row["prompt_tokens"] or 0 for row in calls if "prompt_tokens" in row),
            "reported_completion_tokens": sum(row["completion_tokens"] or 0 for row in calls if "completion_tokens" in row),
            "invocations_reporting_tokens": sum(row.get("total_tokens") is not None for row in calls),
            "status": dict(Counter(row["status"] for row in calls)),
            "usage_status": dict(Counter(row["usage_status"] or "NO_USAGE_RECEIPT" for row in calls)),
            "error_codes": dict(Counter(row["error"] for row in calls if row["error"])),
            "attempt_receipts": len(attempts), "attempt_status": dict(Counter(row["status"] for row in attempts)),
            "http_error_status": dict(Counter(str(row["http_status"]) for row in attempts if row["http_status"] is not None)),
            "response_model_echoes": dict(Counter(row["response_model"] for row in attempts if row["response_model"])),
            "latency_seconds": metric_distribution([r["latency_seconds"] for r in attempts if r["latency_seconds"] is not None]),
            "gateway_latency_seconds": metric_distribution([r["gateway_latency_seconds"] for r in calls if r["gateway_latency_seconds"] is not None]),
            "reported_input_tokens": metric_distribution([r["prompt_tokens"] for r in calls if r.get("prompt_tokens") is not None]),
            "possible_duplicate_after_unknown": sum(bool(row["possible_duplicate_execution_or_billing"]) for row in attempts),
            "provider_cost": {"status": ("REPORTED" if attempts_with_cost == requests else "PARTIAL") if attempts_with_cost else "UNKNOWN",
                              "attempts_with_cost": attempts_with_cost,
                              "amounts": {currency: str(value) for currency, value in costs.items()}}}


def grouped_resources(calls, attempts, key_fn):
    groups = defaultdict(lambda: ([], []))
    for row in calls:
        groups[key_fn(row)][0].append(row)
    for row in attempts:
        groups[key_fn(row)][1].append(row)
    return {group: resources(*rows) for group, rows in sorted(groups.items())}


def historical_integrity(manifest, private):
    status = []
    for entry in manifest["prior_artifacts"]:
        path = Path(entry["path"]).resolve()
        if not path.is_relative_to(private):
            raise ValueError("HISTORICAL_ARCHIVE_OUTSIDE_PRIVATE")
        files = {path: entry["sha256"]} if "sha256" in entry else {path / p: h for p, h in entry["file_sha256"].items()}
        mismatches = [str(p) for p, h in files.items() if not p.is_file() or file_hash(p) != h]
        status.append({"archive": str(path), "checked": len(files), "mismatches_or_absent": mismatches})
    return status


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="An unused snapshot directory inside the private matrix")
    args = parser.parse_args()
    root, out = args.matrix.resolve(), args.output.resolve()
    private = Path(git(root, "rev-parse", "--show-toplevel")) / "private"
    if not root.is_relative_to(private) or not out.is_relative_to(root) or out == root or out.exists():
        parser.error("use a new output directory inside the private matrix")
    captured_from = datetime.now(UTC).astimezone().isoformat(timespec="seconds")
    manifest = read(root / "manifest.json")
    a1, cells = a1_results(root, private, manifest)
    a2, fixed, overlap = a2_results(root, private, manifest)
    calls, attempts, unavailable = provider_data(root)
    packet_scopes, holds = packet_inventory(root)
    environment = environment_reviews(root, packet_scopes, holds)
    answers = decisions(root, holds)
    outcomes = outcome_reviews(root, holds, answers)
    sequential = c_rows(root, holds)
    paired_sequential, paired_rows = paired_sequential_reviews(root, sequential, answers)
    screening = screening_rows(root, holds)
    by_ledger = grouped_resources(calls, attempts, lambda row: row["ledger"])
    by_condition = grouped_resources(calls, attempts, lambda row: row["condition"])
    by_stage_model = grouped_resources(calls, attempts, lambda row: f'{row["stage"]}/{row["model"] or "UNKNOWN"}')
    by_model = grouped_resources(calls, attempts, lambda row: row["model"] or "UNKNOWN")
    by_patient = grouped_resources(calls, attempts, lambda row: row["patient"] or "UNBOUND")
    data = {"captured_from_local": captured_from, "captured_at_local": datetime.now(UTC).astimezone().isoformat(timespec="seconds"),
            "manifest_sha256": file_hash(root / "manifest.json"), "analysis_script_sha256": file_hash(Path(__file__)),
            "a1": a1, "a2": a2, "cross_construction_review": construction_reviews(root), "environment": environment,
            "decisions": answers, "paired_decision_summary": summarize_decisions(answers, environment, manifest["decision_models"]),
            "packet_holds": holds, "postrelease_screening": screening,
            "outcomes": outcomes, "action_space": {cohort: summarize_action_sets(unique_outcome_reviews(
                [r for r in outcomes if r["condition"].startswith(f"outcome-{cohort}-")]), manifest["decision_models"])
                for cohort in ("prospective", "historical")}, "visibility_repairs": targeted_repairs(root),
            "sequential": sequential, "paired_sequential_review": paired_sequential,
            "historical_integrity": historical_integrity(manifest, private),
            "resources": {"total": resources(calls, attempts), "by_condition": by_condition,
                          "by_model": by_model, "by_patient": by_patient,
                          "by_stage_model": by_stage_model, "by_ledger": by_ledger, "unreadable_ledgers": unavailable}}
    out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent) as temp:
        working = Path(temp) / "snapshot"
        working.mkdir()
        (working / "summary.json").write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        cp_rows = [dict(condition=r["condition"], patient=r["patient"], model=r["model"], **cp) for r in cells + fixed for cp in r["cps"]]
        cell_rows = [{**{k: v for k, v in r.items() if k not in ("cps", "assertions", "rejection_reasons")},
                      "candidate_count": len(r["cps"])} for r in cells + fixed]
        trajectory_rows = [{"condition": row["condition"], "patient": row["patient"],
                            "trajectory": "-".join(trajectory["labels"]), "execution": trajectory["execution"], **step}
                           for row in data["sequential"] for trajectory in row["trajectories"] for step in trajectory["steps"]]
        for name, table in (("cells", cell_rows), ("checkpoints", cp_rows), ("a2-paired-source-overlap", overlap),
                            ("environment-eligibility", environment), ("decision-responses", answers),
                            ("postrelease-screening", screening), ("outcome-reviews", outcomes),
                            ("sequential-steps", trajectory_rows), ("paired-sequential-review", paired_rows),
                            ("provider-invocations", calls), ("provider-attempts", attempts)):
            if table:
                with (working / (name + ".csv")).open("w", newline="") as stream:
                    writer = csv.DictWriter(stream, sorted({k for row in table for k in row}))
                    writer.writeheader()
                    writer.writerows(table)
        working.rename(out)
    print("Private analysis snapshot saved.", flush=True)


if __name__ == "__main__":
    main()
