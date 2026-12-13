"""Run the frozen Track B v0.3 experiment in its specified order."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
from hashlib import sha256
from itertools import product
import json
import os
from pathlib import Path
import secrets
import subprocess

from pancreatic_agent.episode_construction.runtime import digest
from ..natural_decision_probe.evidence import NeedsReview
from ..natural_decision_probe.runner import _replace_receipt, private_path
from ..pairwise_evolution_pilot.execution import Gateway, freeze_file
from .inputs import HERE, PLAN, SOURCE, freeze_plan, open_split, prompts_and_routes, read_manifest, sealed_consumer
from .solver import trajectory


def log(message):
    print(message, flush=True)


def collect(jobs, work, workers):
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return dict(zip(jobs, pool.map(work, jobs), strict=True))


def freeze_implementation(out, stage, filenames):
    artifact = out / "freeze" / f"{stage}-implementation.json"
    hashes = {str(path.relative_to(HERE.parent)): sha256(path.read_bytes()).hexdigest()
              for path in [*(HERE / name for name in filenames),
                           HERE.parent / "natural_decision_probe/runner.py",
                           HERE.parent / "pairwise_evolution_pilot/execution.py"]}
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=HERE, text=True).strip()
    expected = {"git_head_at_first_execution": head, "implementation_sha256": hashes}
    if artifact.is_file():
        expected["git_head_at_first_execution"] = json.loads(artifact.read_bytes())["git_head_at_first_execution"]
    freeze_file(artifact, expected)


def input_receipt(out, cases, split):
    freeze_file(out / "freeze" / f"{split}-consumption.json", {
        patient: {"run": case.release.run, "order": case.order, "material_edges": case.material_edges,
                  "permission_sha256": case.release.scope["checkpoint_permissions"],
                  "frozen_user_sha256": {turn["cp"]: sha256(turn["user"].encode()).hexdigest()
                                        for turn in case.release.turns},
                  "cumulative_user_sha256": {cp: digest(user) for cp, user in case.common_users.items()}}
        for patient, case in cases.items()
    })


def verify_solver_requests(path, case, result):
    preceding, state = [], None
    for row in result["checkpoints"]:
        cp = row["cp"]
        request = json.loads((path / cp / "primary/request.json").read_bytes())
        messages = request["payload"]["messages"]
        body = json.loads(messages[-1]["content"])
        expected = {**case.common_users[cp], "prior_decisions": preceding}
        if result["condition"] == "A1":
            expected["previous_patient_state"] = state
        if (messages[-1]["role"] != "user" or len(messages) != 2 or body != expected
                or digest(request["payload"]) != row["payload_sha256"]
                or request["request_key"] != row["request_key"]):
            raise NeedsReview(f"ES03_LIVE_SOLVER_REQUEST_MISMATCH:{result['run_key']}:{cp}")
        preceding.append({"checkpoint": cp, "agent_recommendation": row["decision"]})
        state = row["patient_state"]


def experiment_a(out, cases, gateway, prompts, workers, smoke=False):
    targets = (PLAN["smoke_patient"],) if smoke else tuple(cases)
    models = (PLAN["solver"],) if smoke else (PLAN["solver"], PLAN["challenger"])
    repeats = (1,) if smoke else PLAN["repeats"]
    jobs = list(product(targets, models, PLAN["conditions"], repeats))

    def run(job):
        patient, model, condition, repeat = job
        folder = out / "experiment-a" / patient / model / condition / f"r{repeat}"
        case = cases[patient]
        result = trajectory(case, model, condition, repeat, prompts["base-strategy"], gateway, prompts, folder,
                            stage="experiment-a")
        verify_solver_requests(folder, case, result)
        log(f"A {patient} {model} {condition} r{repeat}: {result['status']} {len(result['checkpoints'])}/{len(case.order)}")
        return result

    results = collect(jobs, run, workers)
    rows = [{"patient": job[0], "model": job[1], "condition": job[2], "repeat": job[3],
             "status": result["status"], "checkpoint_count": len(result["checkpoints"]),
             "decision_count": sum(row["decision"] is not None for row in result["checkpoints"]),
             "state_count": sum(row["patient_state"] is not None for row in result["checkpoints"])}
            for job, result in results.items()]
    _replace_receipt(out / ("smoke.json" if smoke else "experiment-a.json"), rows)
    if any(row["status"] != "COMPLETE" for row in rows):
        raise NeedsReview("ES03_EXPERIMENT_A_INCOMPLETE")
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, default=SOURCE / "private/research-replay-snapshot-20261213-545f974-v2")
    parser.add_argument("--consumer", type=Path, default=SOURCE / "scripts/cohort_construction/research_replay")
    parser.add_argument("--output", type=Path, default=Path("private/explicit-state-pairwise-evolution-v03"))
    parser.add_argument("--workers", type=int, default=10)
    parser.add_argument("--stage", choices=("prepare", "smoke", "a", "all"), default="all")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be positive")
    os.umask(0o077)
    out = private_path(args.output)
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (out / ".study.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        manifest = read_manifest(args.snapshot)
        consumer = sealed_consumer(args.consumer, manifest)
        prompts, routes, models = prompts_and_routes()
        plan = out / "freeze/experiment.json"
        seed = json.loads(plan.read_bytes())["seed"] if plan.is_file() else secrets.token_hex(16)
        freeze_plan(out, prompts, routes, models, seed)
        cases = open_split(args.snapshot, consumer, manifest, "learning")
        input_receipt(out, cases, "learning")
        log(f"Snapshot {PLAN['snapshot_sha256']} | learning {sum(len(case.order) for case in cases.values())} CP")
        if args.stage == "prepare":
            return
        freeze_implementation(out, "solver", ["inputs.py", "solver.py"])
        with Gateway(routes, {}) as gateway:
            experiment_a(out, cases, gateway, prompts, args.workers, smoke=True)
            if args.stage == "smoke":
                return
            results = experiment_a(out, cases, gateway, prompts, args.workers)
            if args.stage == "all":
                from .study import run_study

                def evaluation_cases():
                    heldout = open_split(args.snapshot, consumer, manifest, "evaluation")
                    input_receipt(out, heldout, "evaluation")
                    return heldout

                run_study(out, cases, results, evaluation_cases, gateway, prompts, models, seed, args.workers)


if __name__ == "__main__":
    main()
