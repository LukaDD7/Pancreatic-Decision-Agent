"""Execute the frozen Track B natural decision experiment and its existing reviewer roles."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
import fcntl
from itertools import product
import json
import os
from pathlib import Path
import secrets
import subprocess

from pancreatic_agent.episode_construction.runtime import digest
from ..natural_decision_probe.runner import ROOT, _replace_receipt, now, private_path
from ..pairwise_evolution_pilot.execution import Gateway, freeze_file, write_text
from .__main__ import DEEPSEEK, KIMI, MODELS, REPEATS, parallel
from .contracts import ARMS, BASE_STRATEGY, OBSERVABLE_SCHEMA, V2_SCHEMA, compact, solver_system
from .inputs import CASES, Case, bytes_hash, load, require, snapshot, text_hash
from .solver import Job, trajectory
from .v041_ingress import TRACK_A_RUN, TRACK_A_VERIFIER, inventory

BASELINE = "70b4b91a8fda137d00fdb02b9e59249cbbed7548"
PREVIOUS = ROOT.parent / "PDAC_Track_B_Feedback_Validity_v041/private/track-b-v041/run"
OUTPUT = Path("private/track-b-v05")
QUESTION = ("围绕患者的根治性切除管理目标，根据截至当前时点已获得的临床信息及此前决策历史，"
            "重新评估患者当前状态，并确定现阶段合理的管理方向、行动及后续条件。")
FALLBACK = {"batch-1": ("SCALE-01",), "batch-2": ("SCALE-02", "SCALE-04", "SCALE-08"),
            "batch-3-locked": ("SCALE-06", "SCALE-07", "SCALE-10")}
REVIEW_ROLES = ("mechanism", "evaluator", "comparator", "verifier", "issue-linking")
PROFILE = "track-b-v05"
EXCLUDED = {"SCALE-03"}


def derive(case, folder):
    require(case.patient not in EXCLUDED, "V05_EXCLUDED_PATIENT")
    turns, changes = [], []
    for turn in case.turns:
        original = turn["user"]
        body = json.loads(original)
        cp = turn["cp"]
        require(isinstance(body, dict) and body.get("checkpoint") == cp
                and isinstance(body.get("decision_question"), str) and body["decision_question"].strip(),
                f"V05_QUESTION_STRUCTURAL_SCOPE:{case.patient}/{cp}")
        derived = original if body["decision_question"] == QUESTION else compact({**body, "decision_question": QUESTION})
        before = {k: v for k, v in body.items() if k != "decision_question"}
        after = json.loads(derived)
        require(after.pop("decision_question") == QUESTION and before == after,
                f"V05_NON_QUESTION_CHANGED:{case.patient}/{cp}")
        changes.append({"cp": cp, "original_user_sha256": text_hash(original),
                        "derived_user_sha256": text_hash(derived), "other_fields_sha256": digest(before),
                        "only_changed_field": "decision_question" if original != derived else None,
                        "original_question": body["decision_question"], "derived_question": QUESTION})
        turns.append({**turn, "user": derived})
    scope = {**case.scope, "turns_sha256": digest(turns)}
    image = {"source_sha256": case.bytes_sha256, "source_turns_sha256": digest(case.turns),
             "derived_turns_sha256": scope["turns_sha256"], "source_order": list(case.order), "turns": changes}
    freeze_file(folder / "user-diff.json", image)
    derived_case = replace(case, turns=tuple(turns), scope=scope, bytes_sha256=digest(image))
    return derived_case


def disk_case(path):
    saved = load(path)
    case = Case(**{**saved, "turns": tuple(saved["turns"]), "segment_starts": tuple(saved["segment_starts"])})
    ingress = load(path.parent / "receipt.json")
    require(case.patient == path.parent.parent.name
            and case.bytes_sha256 == ingress["source_sha256"]
            and list(case.order) == ingress["order"]
            and digest(case.turns) == case.scope["turns_sha256"]
            and {turn["cp"]: text_hash(turn["user"]) for turn in case.turns} == ingress["user_sha256"],
            "V05_FIRST_DELIVERY_CHANGED")
    return case


def qualify(out, anchors, routes, args, point):
    hold_file = out / "inventory" / "material-cutoff-holds.json"
    holds = load(hold_file) if hold_file.is_file() else {}
    retained = {path.parent.parent.name: disk_case(path)
                for path in (out / "expansion").glob("*/ingress/accepted-case.json")
                if path.parent.parent.name not in holds}
    accepted, status = inventory(
        out, args.track_a, args.track_a_verifier, next(iter(anchors.values())).system, routes,
        fallback=FALLBACK, exclude=EXCLUDED | holds.keys(), retained=retained)
    accepted = {**accepted, **{name: case for name, case in retained.items() if name not in accepted}}
    for patient, hold in holds.items():
        if patient in status["patients"] and patient not in EXCLUDED:
            status["patients"][patient].update(status="NEEDS_REVIEW_MATERIAL_CUTOFF", reason=hold["reason"])
    qualified = {}
    for patient, case in accepted.items():
        folder = out / "expansion" / patient / "ingress"
        try:
            qualified[patient] = derive(case, folder)
            freeze_file(folder / "accepted-case.json", asdict(case))
        except (ValueError, TypeError, KeyError, RuntimeError) as exc:
            status["patients"][patient].update(status="NEEDS_REVIEW", reason=str(exc))
    _replace_receipt(out / "inventory" / f"{point}.json", status)
    print(f"Inventory {point}: {[(p, len(c.turns)) for p, c in qualified.items()]}", flush=True)
    return qualified


def freeze_batch(folder, cases, routes, roles, gateway, *, formal=False):
    from .review import configured_review_system
    from .mechanism import DirectBehavior, Summary
    from .review import FeedbackClaim, FeedbackVerification

    path = folder / "freeze" / "experiment.json"
    previous = load(path) if path.is_file() else {}
    seed = previous.get("blind_seed") or secrets.token_hex(16)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    tree = subprocess.check_output(["git", "status", "--porcelain", "--", "scripts", "pancreatic_agent"],
                                  cwd=ROOT, text=True)
    require(not formal or not tree, "V05_FORMAL_CODE_NOT_COMMITTED")
    source = Path(__file__).parent
    files = [*sorted(source.glob("*.py")), *sorted(source.glob("*.md")), *sorted((source / "review-prompts").glob("*.md")),
             source.parent / "natural_decision_probe/runner.py",
             source.parent / "pairwise_evolution_pilot/execution.py"]
    code_sha = {str(p.relative_to(ROOT)): bytes_hash(p.read_bytes()) for p in files
                if not p.name.startswith("test_") and p.name != "README.md"
                and (formal or p.name != "v05_reporting.py")}
    solver = {case.system for case in cases.values()}
    require(len(solver) == 1, "V05_COMMON_BASE_SYSTEM")
    system, = solver
    solver_hashes, review_hashes = {}, {}
    for arm in ARMS:
        rendered = solver_system(system, arm, history_in_user=True, natural=True)
        write_text(folder / "freeze" / f"{arm}.system.txt", rendered)
        solver_hashes[arm] = text_hash(rendered)
    require(solver_hashes["D1"] == solver_hashes["D2"], "V05_FIRST_SYSTEM_MISMATCH")
    for role in REVIEW_ROLES:
        rendered = configured_review_system(role, gateway)
        write_text(folder / "freeze" / f"{role}.system.txt", rendered)
        review_hashes[role] = text_hash(rendered)
    write_text(folder / "freeze/base-strategy.md", BASE_STRATEGY)
    for name, schema in {"d0": V2_SCHEMA, "d1-d2": OBSERVABLE_SCHEMA, "conclusion": Summary.model_json_schema(),
                         "behavior": DirectBehavior.model_json_schema(), "comparator": FeedbackClaim.model_json_schema(),
                         "verifier": FeedbackVerification.model_json_schema()}.items():
        freeze_file(folder / "freeze" / f"{name}-schema.json", schema)
    freeze_file(path, {"version": "0.5", "baseline": BASELINE, "execution_commit": previous.get("execution_commit", commit),
                       "execution_hashes": code_sha, "formal": formal, "blind_seed": seed,
                       "routes": routes, "roles": roles, "solver_systems": solver_hashes, "review_systems": review_hashes,
                       "base_strategy_sha256": text_hash(BASE_STRATEGY), "question": QUESTION,
                       "case_hashes": {name: case.bytes_sha256 for name, case in cases.items()},
                       "case_order": {name: list(case.order) for name, case in cases.items()},
                       "segment_starts": {name: list(case.segment_starts) for name, case in cases.items()},
                       "matrix": {"models": list(MODELS), "arms": list(ARMS), "repeats": list(REPEATS)},
                       "statistics": {"per_arm": True, "separate_segment_starts": True,
                                      "evaluable": ["SUPPORTED", "REFUTED"],
                                      "preserve_all_candidate_checkpoints": True}})
    return seed


def solve(folder, cases, cells, gateway, workers):
    jobs = [Job(*cell, history_in_user=True, natural=True) for cell in cells]
    outcomes = parallel(jobs, lambda job: trajectory(cases[job.patient], job, folder, gateway), workers)
    runs = {(job.patient, job.model, job.arm, job.repeat): result for job, result in outcomes.items()}
    require(len(runs) == len(cells), "V05_MATRIX_INCOMPLETE")
    primary, trajectories = [], []
    for cell in cells:
        patient, model, arm, repeat = cell
        case, run = cases[patient], runs[cell]
        steps = {step["cp"]: step for step in run.get("checkpoints", [])}
        job = Job(*cell, history_in_user=True, natural=True)
        # If a later CP is blocked by an engineering failure, earlier successful CPs remain available.
        for pos, cp in enumerate(case.order):
            path = folder / job.key / cp / "decision.json"
            if cp not in steps and path.is_file():
                steps[cp] = load(path)
            step = steps.get(cp, {})
            primary.append({"patient": patient, "model": model, "arm": arm, "repeat": repeat, "checkpoint": cp,
                            "segment_first": case.segment_start(pos) == pos,
                            "status": step.get("status", run["status"]), "adopted": step.get("output") is not None,
                            "native": list(step.get("native_state", {})),
                            "supplemental": list(step.get("supplemental_state", {})),
                            "projected": step.get("excluded_wire_fields", []), "repair": bool(step.get("repair")),
                            "format_issues": step.get("format_issues", []), "consistency": step.get("consistency", []),
                            "completion_id": step.get("completion_id"),
                            "payload_sha256": step.get("payload_sha256"),
                            "receipt": path.relative_to(folder).as_posix() if path.is_file() else None})
        trajectories.append({"patient": patient, "model": model, "arm": arm, "repeat": repeat,
                             "status": run["status"], "reason": run.get("reason"), "planned": len(case.order),
                             "adopted": sum(step.get("output") is not None for step in steps.values())})
        runs[cell] = {**run, "checkpoints": list(steps.values())}
    for row in primary:
        if row["arm"] != "D1" or not row["segment_first"]:
            continue
        key = (row["patient"], row["model"])
        paths = [folder / Job(*key, arm, row["repeat"]).key / row["checkpoint"] / "primary/request.json"
                 for arm in ("D1", "D2")]
        if all(path.is_file() for path in paths):
            require(load(paths[0])["payload"] == load(paths[1])["payload"], "V05_SEGMENT_START_PAYLOAD")
    identifiers = [row["completion_id"] for row in primary if row["completion_id"]]
    require(len(set(identifiers)) == len(identifiers), "V05_PRIMARY_REUSE")
    _replace_receipt(folder / "primary-index.json", primary)
    _replace_receipt(folder / "solver-index.json", trajectories)
    print(f"{folder.name}: {sum(r['adopted'] for r in primary)}/{len(primary)} decisions", flush=True)
    return runs


def pilot_design(anchors):
    cut = anchors["SCALE-05"]
    turns = cut.turns[:3]
    scope = {**cut.scope, "turns_sha256": digest(turns), "checkpoint_permissions": {
        turn["cp"]: cut.scope["checkpoint_permissions"][turn["cp"]] for turn in turns}}
    cases = {"SCALE-09": anchors["SCALE-09"], "SCALE-05": replace(cut, turns=turns, scope=scope)}
    cells = [("SCALE-09", model, arm, 1)
             for model, arm in ((DEEPSEEK, "D1"), (DEEPSEEK, "D2"), (KIMI, "D2"))]
    cells.extend(("SCALE-05", DEEPSEEK, arm, 1) for arm in ARMS)
    return cases, cells


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", required=True, choices=("inventory", "pilot", "batch", "report"))
    parser.add_argument("--workers", type=int, default=24)
    parser.add_argument("--previous", type=Path, default=PREVIOUS)
    parser.add_argument("--track-a", type=Path, default=TRACK_A_RUN)
    parser.add_argument("--track-a-verifier", type=Path, default=TRACK_A_VERIFIER)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("workers must be positive")
    os.umask(0o077)
    out = private_path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    with (out / ".study.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        original, blocked = snapshot(out, args.previous / "snapshot")
        require(set(original) == set(CASES) and not blocked, "V05_ANCHOR_SCOPE")
        anchors = {patient: derive(case, out / "inputs" / patient) for patient, case in original.items()}
        anchor_results = out / "batch" / "anchors"
        if args.stage == "report":
            from .v05_reporting import deliver
            expansion = {path.parent.parent.name: derive(disk_case(path), path.parent)
                         for path in (out / "expansion").glob("*/ingress/accepted-case.json")
                         if (out / "batch/expansion" / path.parent.parent.name / "batch-checks.json").is_file()}
            deliver(out, anchor_results, anchors, expansion=expansion)
            return
        previous = load(args.previous / "freeze/v041-experiment.json")
        routes = previous["routes"]
        roles = {role: previous["roles"]["mechanism" if role == "issue-linking" else role] for role in REVIEW_ROLES}
        routes = {model: routes[model] for model in dict.fromkeys((*MODELS, *roles.values()))}
        available = qualify(out, original, routes, args, f"{args.stage}-start")
        if args.stage == "inventory":
            return
        from .v05_review import assess, compare
        with Gateway(routes, {PROFILE: "0.5"}) as gateway:
            def run(folder, cases, cells, workers, *, formal=False):
                seed = freeze_batch(folder, cases, routes, roles, gateway, formal=formal)
                runs = solve(folder, cases, cells, gateway, workers)
                assess(folder, cases, runs, gateway, roles, seed, workers)
                compare(folder, cases, runs, gateway, roles, seed, workers)
                from .v05_reporting import write_batch
                return write_batch(folder, cases)

            if args.stage == "pilot":
                pilot, cells = pilot_design(anchors)
                run(out / "pilot", pilot, cells, args.workers)
                from .v05_reporting import deliver
                deliver(out, out / "pilot", pilot, pilot=True)
                return
            require((out / "pilot" / "engineering.json").is_file() and load(out / "pilot" / "engineering.json")["passed"],
                    "V05_PILOT_ENGINEERING_NOT_PASSED")
            launch = out / "night-batch-launch.json"
            if not launch.is_file():
                commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
                freeze_file(launch, {"commit": commit, "started_at": now(), "initial_eligible": list(available),
                                     "workers": args.workers, "log": "batch.log",
                                     "initial_inventory_sha256": bytes_hash(
                                         (out / "inventory/batch-start.json").read_bytes())})
            print(f"Frozen batch launch: {load(launch)['commit']}", flush=True)

            def cohort_run(folder, cohort, workers):
                try:
                    run(folder, cohort, list(product(cohort, MODELS, ARMS, REPEATS)), workers, formal=True)
                except (OSError, KeyError, ValueError, RuntimeError) as exc:
                    _replace_receipt(folder / "blocked.json", {"status": "EXECUTION_BLOCKED", "reason": str(exc)})
                    print(f"{folder.name} execution blocked: {type(exc).__name__}", flush=True)
                    return False
                return True

            def run_expansion(items, workers):
                return {name: case for name, case in items.items()
                        if cohort_run(out / "batch" / "expansion" / name, {name: case}, workers)}

            expanded = {}
            attempted = set()
            if available and args.workers > 1:
                expansion_workers = max(1, args.workers // 4)
                with ThreadPoolExecutor(max_workers=2) as pool:
                    ongoing = pool.submit(run_expansion, available, expansion_workers)
                    anchor_ok = cohort_run(anchor_results, anchors, args.workers - expansion_workers)
                    refreshed = qualify(out, original, routes, args, "anchors-complete")
                    expanded.update(ongoing.result())
                attempted.update(available)
            else:
                anchor_ok = cohort_run(anchor_results, anchors, args.workers)
                refreshed = qualify(out, original, routes, args, "anchors-complete")
            new = {name: case for name, case in refreshed.items() if name not in attempted}
            expanded.update(run_expansion(new, args.workers))
            attempted.update(new)
            latest = qualify(out, original, routes, args, "delivery")
            expanded.update(run_expansion({name: case for name, case in latest.items() if name not in attempted},
                                          args.workers))
            require(anchor_ok, "V05_ANCHOR_BATCH_BLOCKED")
            from .v05_reporting import deliver
            deliver(out, anchor_results, anchors, expansion=expanded)


if __name__ == "__main__":
    main()
