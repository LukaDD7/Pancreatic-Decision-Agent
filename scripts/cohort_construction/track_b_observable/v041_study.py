"""Use the frozen v0.4 review roles without starting strategy generation."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from itertools import product
import subprocess

from ..natural_decision_probe.runner import ROOT, _replace_receipt
from ..pairwise_evolution_pilot.execution import freeze_file, write_text
from .__main__ import DEEPSEEK, KIMI, MODELS, REPEATS, implementation
from .contracts import ARMS, STATE, parse_output, project_output
from .evidence import Timeline
from .inputs import load, require
from .review import configured_review_system
from .solver import Job
from .study import independent_review, learning_comparisons, main_runs
from .v041_feedback import run_audit, run_new_audit
from .v041_ingress import BATCHES, inventory


def initial_receipts(out, cases, runs, arms):
    rows = []
    for patient, model, arm, repeat in product(cases, MODELS, arms, REPEATS):
        job = Job(patient, model, arm, repeat, history_in_user=True)
        case = cases[patient]
        outcome = runs.get((patient, model, arm, repeat), {})
        steps = {point["cp"]: point for point in outcome.get("checkpoints", [])}
        for position, cp in enumerate(case.order):
            artifact = out / job.key / cp / "decision.json"
            row = steps.get(cp) or (load(artifact) if artifact.is_file() else {})
            raw = row.get("raw")
            value, _ = parse_output(project_output(raw, arm)[0], arm)
            native = row.get("native_state", {})
            supplemental = row.get("supplemental_state", {})
            rows.append({"patient": patient, "model": model, "arm": arm, "repeat": repeat, "cp": cp,
                         "segment_first": position == case.segment_start(position), "status": row.get("status", "NOT_RUN"),
                         "transport_status": row.get("transport_status"), "management_available": bool(row.get("output")),
                         "native": list(native), "supplemental": list(supplemental),
                         "both_absent": arm != "D0" and isinstance(value, dict) and not set(STATE).intersection(value),
                         "native_lengths": {key: len(item) for key, item in native.items()},
                         "format_issues": row.get("format_issues", []), "consistency": row.get("consistency", []),
                         "projected_fields": row.get("excluded_wire_fields", []),
                         "repair_status": (row.get("repair") or {}).get("status"),
                         "repair_remaining": (row.get("repair") or {}).get("remaining", []),
                         "completion_id": row.get("completion_id"),
                         "decision": artifact.relative_to(out).as_posix() if artifact.is_file() else None})
    return rows


def baseline_checks(out, cases, runs, arms):
    primary = initial_receipts(out, cases, runs, arms)
    for row in primary:
        if "D1" not in arms or row["arm"] != "D1" or not row["segment_first"]:
            continue
        patient, model, repeat, cp = (row[k] for k in ("patient", "model", "repeat", "cp"))
        paths = [out / Job(patient, model, arm, repeat).key / cp / "primary/request.json" for arm in ("D1", "D2")]
        if all(path.is_file() for path in paths):
            require(load(paths[0])["payload"] == load(paths[1])["payload"], "V041_D1_D2_FIRST_POINT")
    identifiers = [row["completion_id"] for row in primary if row["completion_id"]]
    duplicates = {name: count for name, count in Counter(identifiers).items() if count > 1}
    require(not duplicates, "V041_PRIMARY_REUSE")
    nonfirst = {arm: [r for r in primary if r["arm"] == arm and not r["segment_first"]]
                for arm in arms if arm != "D0"}
    engineering = {arm: {"nonfirst": len(rows), "first_native_incomplete": sum(len(row["native"]) != 2 for row in rows),
                         "both_fields_absent": sum(row["both_absent"] for row in rows),
                         "unavailable_management": sum(not row["management_available"] for row in rows)}
                   for arm, rows in nonfirst.items()}
    _replace_receipt(out / "primary-index.json", primary)
    checks = {"trajectories": len(runs), "planned_trajectories": len(cases) * len(MODELS) * len(arms) * len(REPEATS),
              "primary": len(primary), "distinct_provider_completion_ids": len(identifiers),
              "engineering": engineering}
    _replace_receipt(out / "primary-checks.json", checks)
    return checks


def anchor_runs(out, cases, gateway):
    runs = main_runs(out, cases, gateway, history_in_user=True)
    checks = baseline_checks(out, cases, runs, ARMS)
    require(checks["trajectories"] == checks["planned_trajectories"], "ANCHOR_SOLVE_INCOMPLETE")
    return runs, checks


def record_lock(out, checks):
    engineering = checks["engineering"]
    git = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    path = out / "freeze/v041-deployment-lock.json"
    if path.is_file():
        git = load(path)["commit"]
    # A report-only commit can follow the lock. The execution paths must stay pinned.
    diff = subprocess.run(["git", "diff", "--quiet", git, "--", "pancreatic_agent/",
                           "scripts/cohort_construction/track_b_observable",
                           "scripts/cohort_construction/natural_decision_probe",
                           "scripts/cohort_construction/explicit_state_pairwise_evolution",
                           "scripts/cohort_construction/pairwise_evolution_pilot",
                           ":(exclude)scripts/cohort_construction/track_b_observable/v041_reporting.py",
                           ":(exclude)scripts/cohort_construction/track_b_observable/README.md"], cwd=ROOT, check=False)
    require(diff.returncode == 0, "V041_LOCKED_EXECUTION_CODE_CHANGED")
    stable = {arm: result["nonfirst"] == 44 and result["first_native_incomplete"] <= 2 for arm, result in engineering.items()}
    arms = ("D1", "D2") if all(stable.values()) else ("D2",) if stable["D2"] else ()
    lock = {"commit": git, "engineering": engineering, "expanded_arms": list(arms),
            "design": "Two fixed development models, two independently generated repeats, head-to-head only."}
    freeze_file(path, lock)
    return arms


def reviewed(out, timelines, runs, gateway, roles, seed, workers, arms, *, anchors=False):
    pairs = (("D0", "D1"), ("D1", "D2")) if anchors else (("D1", "D2"),) if len(arms) == 2 else ()
    for role in ("evaluator", "opportunity", "mechanism", "issue-linking", "comparator", "verifier"):
        write_text(out / "freeze" / f"{role}.system.txt", configured_review_system(role, gateway))
    d2 = {(patient, model, repeat): value
          for (patient, model, arm, repeat), value in runs.items() if arm == "D2"}

    def compare(share):
        if not any(timeline.case.segment_starts[1:] for timeline in timelines.values()):
            return learning_comparisons(out, timelines, d2, gateway, roles, seed, share)
        for name, timeline in timelines.items():
            starts = timeline.case.segment_starts or (0,)
            for number, (start, end) in enumerate(zip(starts, (*starts[1:], len(timeline.order)), strict=True), 1):
                segment = replace(timeline.case, turns=timeline.case.turns[start:end], segment_starts=())
                local = {key: {**row, "checkpoints": row["checkpoints"][start:end],
                               "status": "COMPLETE" if all(cp["output"] is not None
                                                          for cp in row["checkpoints"][start:end]) else "INCOMPLETE"}
                         for key, row in d2.items() if key[0] == name}
                folder = out / "cross-segments" / f"segment-{number}"
                for role in ("comparator", "verifier"):
                    write_text(folder / "freeze" / f"{role}.system.txt", configured_review_system(role, gateway))
                learning_comparisons(folder, {name: Timeline(segment)}, local, gateway, roles, seed, share)

    def assess(share):
        return independent_review(out, timelines, runs, gateway, roles, seed, share, pairs=pairs,
                                  mechanism_arms=tuple(arm for arm in arms if arm != "D0"),
                                  link_opportunities=True)

    if workers == 1:
        assess(1)
        compare(1)
    else:
        share = max(1, workers // 4)
        with ThreadPoolExecutor(max_workers=2) as pool:
            review = pool.submit(assess, workers - share)
            compare(share)
            review.result()


def expand(out, cases, gateway, roles, seed, args, arms, available, progress):
    planned = progress["batch_order"]
    candidates = [name for batch in BATCHES[:2] for name in planned[batch] if name in available]
    held_out = planned[BATCHES[2]]
    if held_out and all(name in available for name in held_out):
        candidates += held_out
    require(len(candidates) + len(cases) <= 10, "V041_PATIENT_CAP")
    if not arms:
        print("Expansion has no stable anchor arm. Qualified patients remain listed.", flush=True)
        return
    for patient in candidates:
        folder = out / "expansion" / patient
        cohort = {patient: available[patient]}
        from .v041 import solve_cases

        solve_cases(folder, cohort, gateway, args.workers, anchors=False, arms=arms)
        runs = main_runs(folder, cohort, gateway, history_in_user=True, arms=arms)
        checks = baseline_checks(folder, cohort, runs, arms)
        reviewed(folder, {patient: Timeline(cohort[patient])}, runs, gateway, roles, seed, args.workers, arms)
        print(f"Expansion {patient}: {checks['trajectories']}/{checks['planned_trajectories']} trajectories", flush=True)


def run_stage(stage, out, old, cases, gateway, roles, seed, args):
    roles = roles | {role: roles["mechanism"] for role in ("opportunity", "issue-linking")}
    system = next(iter(cases.values())).system
    if stage in {"inventory", "anchors", "expand"}:
        available, progress = inventory(out, args.track_a, args.track_a_verifier, system, gateway.routes)
        print(f"Track A consumption inventory: {Counter(row['status'] for row in progress['patients'].values())}",
              flush=True)
    if stage == "inventory":
        return
    runs, checks = anchor_runs(out, cases, gateway)
    timelines = {name: Timeline(case) for name, case in cases.items()}
    if stage in {"review", "anchors"}:
        implementation(out, "v041-review-segment-boundary", "study.py", "evidence.py", "review.py", "mechanism.py",
                       "v041_study.py", "v041_feedback.py", "review-prompts/comparator.md",
                       "review-prompts/evaluator.md", "review-prompts/opportunity.md",
                       "review-prompts/mechanism.md", "review-prompts/verifier.md",
                       "review-prompts/issue-linking.md")
        reviewed(out, timelines, runs, gateway, roles, seed, args.workers, ARMS, anchors=True)
    if stage in {"audit", "anchors"}:
        run_audit(out, old, timelines, gateway, roles, seed, args.workers)
        comparisons = {}
        for path in (out / "comparison").glob("*/r*/comparison.json"):
            row = load(path)
            comparisons[row["patient"], row["repeat"]] = row
        pairs = {(name, repeat): {key: runs[name, model, "D2", repeat]
                                   for key, model in (("target", DEEPSEEK), ("alternate", KIMI))}
                 for name, repeat in comparisons}
        run_new_audit(out, timelines, (comparisons, pairs), gateway, roles, seed, args.workers)
    if stage == "expand":
        require((out / "independent-review-index.json").is_file(), "V041_ANCHOR_REVIEW_BEFORE_EXPANSION")
        arms = record_lock(out, checks)
        expand(out, cases, gateway, roles, seed, args, arms, available, progress)
