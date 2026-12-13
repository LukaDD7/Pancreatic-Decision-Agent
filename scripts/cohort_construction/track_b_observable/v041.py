"""Track B v0.4.1. Keep the historical study and live experimental outputs separate."""

import argparse
import fcntl
import os
import secrets
from itertools import product
from pathlib import Path

from ..natural_decision_probe.runner import ROOT, _replace_receipt, private_path
from ..pairwise_evolution_pilot.execution import Gateway, freeze_file, write_text
from .__main__ import DEEPSEEK, MODELS, REPEATS, implementation, parallel
from .contracts import (
    ARMS, MANAGEMENT, MANAGEMENT_COMMITMENT, OBSERVABLE_SCHEMA, STATE, V2_SCHEMA,
    parse_output, project_output, solver_system,
)
from .inputs import CASES, load, require, snapshot, text_hash
from .solver import Job, call, inspect_run, messages_for, trajectory, valid_fields
from .v041_ingress import TRACK_A_RUN, TRACK_A_VERIFIER

BASELINE = "4eacded774e96427e33b83ee38123f3efe5aaee0"
OLD = ROOT.parent / "PDAC_Track_B_Observable_Decisions_v04/private/track-b-v04/run"
OUTPUT = Path("private/track-b-v041/run")


def setup(out, old):
    cases, blocked = snapshot(out, old / "snapshot")
    require(tuple(cases) == tuple(CASES) and not blocked, "ANCHOR_SCOPE")
    previous = load(old / "freeze/experiment.json")
    config = out / "freeze/v041-experiment.json"
    seed = load(config)["blind_seed"] if config.is_file() else secrets.token_hex(16)
    system_hashes = {}
    for arm in ARMS:
        systems = {solver_system(case.system, arm, history_in_user=True, clarify_commitment=True)
                   for case in cases.values()}
        require(len(systems) == 1, "ANCHOR_SYSTEMS")
        system, = systems
        write_text(out / "freeze" / f"{arm}.system.txt", system)
        system_hashes[arm] = text_hash(system)
    require(system_hashes["D1"] == system_hashes["D2"], "FIRST_REQUEST_SYSTEMS")
    freeze_file(out / "freeze/d0-schema.json", V2_SCHEMA)
    freeze_file(out / "freeze/d1-d2-schema.json", OBSERVABLE_SCHEMA)
    freeze_file(config, {"version": "0.4.1", "baseline": BASELINE, "blind_seed": seed,
                         "routes": previous["routes"], "roles": previous["roles"],
                         "solver_system_sha256": system_hashes, "repeats": list(REPEATS)})
    return cases, previous["routes"], previous["roles"], seed


def initial_state(raw, arm):
    projected, removed = project_output(raw, arm)
    value, errors = parse_output(projected, arm)
    return value, valid_fields(value, errors, STATE), removed


def historical_d1(out, old, cases, gateway, workers):
    jobs = {}
    observations = []
    choices = []
    for patient, model, arm, repeat in product(cases, MODELS, ("D1", "D2"), REPEATS):
        case = cases[patient]
        job = Job(patient, model, arm, repeat)
        folder = old / job.key
        run = load(folder / "trajectory.json")
        rows = run["checkpoints"]
        system = solver_system(case.system, arm)
        inspect_run(case, job, folder, system, gateway.routes[model], rows)
        for position, row in enumerate(rows):
            value, native, projected = initial_state(row["raw"], arm)
            observations.append({
                "patient": patient, "model": model, "arm": arm, "repeat": repeat, "cp": row["cp"],
                "position": position, "both_absent": isinstance(value, dict) and not set(value) & set(STATE),
                "native_state_keys": list(native), "projected_fields": projected,
                "management_unchanged": bool(value and row["output"]) and all(
                    key in value and value[key] == row["output"][key] for key in MANAGEMENT),
                "repair": bool(row["repair"]), "old_receipt": f"{job.key}/{row['cp']}/decision.json",
            })
    freeze_file(out / "diagnosis/v04-initial-observations.json", observations)
    for patient, model, kind in product(cases, MODELS, ("missing", "complete")):
        candidates = [row for row in observations if row["patient"] == patient and row["model"] == model
                      and row["arm"] == "D1" and row["position"] > 0
                      and (row["both_absent"] if kind == "missing" else len(row["native_state_keys"]) == 2)]
        selected = min(candidates, key=lambda row: (row["position"], row["repeat"])) if candidates else None
        choices.append({"patient": patient, "model": model, "selection": kind, "historical": selected})
        if not selected:
            continue
        case = cases[patient]
        position, repeat = selected["position"], selected["repeat"]
        job = Job(patient, model, "D1", repeat)
        prior = load(old / job.key / "trajectory.json")["checkpoints"][:position]
        recorded = load(old / job.key / selected["cp"] / "primary/request.json")["payload"]["messages"]
        require(recorded == messages_for(case, job, solver_system(case.system, "D1"), position, prior),
                "DIAGNOSIS_ORIGINAL_WIRE")
        require(all(row["output"] and all(
            initial_state(row["raw"], "D1")[0].get(key) == row["output"][key] for key in MANAGEMENT
        ) for row in prior), "DIAGNOSIS_PRIOR_MANAGEMENT_CHANGED")
        moved = Job(patient, model, "D1", repeat, history_in_user=True)
        new = messages_for(case, moved, solver_system(case.system, "D1", history_in_user=True), position, prior)
        frozen = [turn["user"] for turn in case.turns[:position + 1]]
        require([m["content"] for m in recorded if m["role"] == "user"] == frozen
                and [m["content"] for m in new[1:-2] + new[-1:]] == frozen, "DIAGNOSIS_EVIDENCE_CHANGED")
        for view, messages in (("assistant", recorded), ("context", new)):
            jobs[patient, model, kind, view] = (selected, messages)
    freeze_file(out / "diagnosis/prespecified-pairs.json", choices)

    def run(job):
        patient, model, kind, view = job
        selected, messages = jobs[job]
        folder = out / "diagnosis" / patient / model / kind / view
        reply = call(folder, folder.relative_to(out).as_posix(), gateway, model, messages)
        raw = reply.get("raw_assistant_text")
        value, native, removed = initial_state(raw, "D1")
        return {"patient": patient, "model": model, "sample": kind, "view": view, "cp": selected["cp"],
                "repeat": selected["repeat"], "status": reply["status"],
                "native_state_keys": list(native), "absent_fields": [k for k in STATE if not value or k not in value],
                "empty_fields": [k for k in native if not native[k]], "projected_fields": removed,
                "receipt": folder.relative_to(out).as_posix()}

    results = parallel(jobs, run, workers)
    results = [{"job": list(job), **row} for job, row in sorted(results.items())]
    _replace_receipt(out / "diagnosis/counterfactual-index.json", results)
    print(f"Historical wire audit {len(observations)} CP. Diagnostic pairs {len(jobs) // 2}; attempts indexed {len(results)}", flush=True)
    for model in MODELS:
        for view in ("assistant", "context"):
            rows = [r for r in results if r.get("model") == model and r.get("view") == view]
            print(f"{model} {view}: full native {sum(len(r['native_state_keys']) == 2 for r in rows)}/{len(rows)}", flush=True)


def solve_cases(out, cases, gateway, workers, *, anchors, arms=ARMS):
    implementation(out, "v041-solver", "inputs.py", "solver.py", "contracts.py", "observable-decision.md")
    jobs = [Job(patient, model, arm, repeat, history_in_user=True)
            for patient, model, arm, repeat in product(cases, MODELS, arms, REPEATS)]

    def run(job):
        return trajectory(cases[job.patient], job, out, gateway)

    results = {}
    if anchors:
        for patient in CASES:
            job = Job(patient, DEEPSEEK, "D2", 1, history_in_user=True)
            result = parallel([job], run, 1)[job]
            results[job] = result
            require(result["status"] == "COMPLETE" and len(result["rechecked_payloads"]) == len(cases[patient].turns),
                    f"LEAD_TRAJECTORY:{patient}")
            print(f"Pilot checked {patient}: {len(result['rechecked_payloads'])} CP", flush=True)
    results |= parallel([job for job in jobs if job not in results], run, workers)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", choices=("diagnose", "solve", "review", "anchors", "audit", "inventory", "expand"))
    parser.add_argument("--old", type=Path, default=OLD)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--workers", type=int, default=18)
    parser.add_argument("--track-a", type=Path, default=TRACK_A_RUN)
    parser.add_argument("--track-a-verifier", type=Path, default=TRACK_A_VERIFIER)
    args = parser.parse_args()
    if not args.stage or args.workers < 1:
        parser.error("choose a stage and a positive worker count")
    os.umask(0o077)
    out = private_path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    with (out / ".study.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cases, routes, roles, seed = setup(out, args.old)
        with Gateway(routes, {"track-b-commitment": MANAGEMENT_COMMITMENT}) as gateway:
            if args.stage == "diagnose":
                historical_d1(out, args.old, cases, gateway, args.workers)
            elif args.stage in {"solve", "anchors"}:
                require((out / "diagnosis/counterfactual-index.json").is_file(), "DIAGNOSIS_BEFORE_MAIN")
                solve_cases(out, cases, gateway, args.workers, anchors=True)
            if args.stage in {"review", "anchors", "audit", "inventory", "expand"}:
                from .v041_study import run_stage
                run_stage(args.stage, out, args.old, cases, gateway, roles, seed, args)


if __name__ == "__main__":
    main()
