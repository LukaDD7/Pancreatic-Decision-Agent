"""Run Track B v0.4. Real calls require the verified private handoff and existing Boyu route."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import fcntl
from itertools import product
import os
from pathlib import Path
import secrets
import subprocess

from ..natural_decision_probe.evidence import NeedsReview
from ..natural_decision_probe.runner import ROOT, _replace_receipt, private_path
from ..pairwise_evolution_pilot.execution import Gateway, freeze_file, write_text
from .contracts import ARMS, BASE_STRATEGY, GUIDELINES, OBSERVABLE_SCHEMA, V2_SCHEMA, solver_system
from .inputs import CASES, TRACK_B_BASE, V03, bytes_hash, load, snapshot, text_hash, require
from .solver import Job, messages_for, trajectory

DEEPSEEK = "deepseek-v4-pro-0813"
KIMI = "kimi-k3.1-pro"
GLM = "z-ai/glm-5.3"
QWEN = "qwen3.8-max"
MODELS = (DEEPSEEK, KIMI)
REPEATS = (1, 2)
HERE = Path(__file__).resolve().parent
OUT = Path("private/track-b-v04/run")


def configuration(out, cases, v03, verifier):
    previous = load(v03 / "freeze/experiment.json")
    routes = previous["routes"]
    for model in MODELS:
        routes[model]["parameters"]["max_tokens"] = 8192
    roles = previous["role_models"] | {"verifier": verifier}
    require(all(route["parameters"]["model"] == model and route["reported_model"] for model, route in routes.items()),
            "FROZEN_ROUTE_IDENTITY")
    require(roles == {"comparator": GLM, "verifier": verifier, "evolver": DEEPSEEK,
                      "evaluator": GLM, "strategy-check": GLM, "mechanism": GLM}, "ROLE_ROUTE")
    exp = out / "freeze/experiment.json"
    seed = load(exp)["blind_seed"] if exp.is_file() else secrets.token_hex(16)
    systems = {}
    if cases:
        system = next(iter(cases.values())).system
        for arm in ARMS:
            assembled = solver_system(system, arm)
            write_text(out / f"freeze/{arm}.system.txt", assembled)
            systems[arm] = text_hash(assembled)
        require(systems["D1"] == systems["D2"], "STATE_FIRST_REQUEST_CONTRACT")
        write_text(out / "freeze/frozen-v2.system.txt", system)
        for case in cases.values():
            left, right = (messages_for(case, Job(case.patient, DEEPSEEK, arm, 1),
                                        solver_system(system, arm), 0, []) for arm in ("D1", "D2"))
            require(left == right, "STATE_FIRST_REQUEST_BYTES")
    write_text(out / "freeze/base-strategy.md", BASE_STRATEGY)
    write_text(out / "freeze/guidelines.md", GUIDELINES)
    freeze_file(out / "freeze/d0-schema.json", V2_SCHEMA)
    freeze_file(out / "freeze/d1-d2-schema.json", OBSERVABLE_SCHEMA)
    freeze_file(exp, {"version": "0.4", "baseline": TRACK_B_BASE, "blind_seed": seed, "routes": routes,
                      "roles": roles, "solver_system_sha256": systems, "repeats": list(REPEATS),
                      "v03_config_sha256": bytes_hash((v03 / "freeze/experiment.json").read_bytes()),
                      "solver_limit_change": {"before": 4096, "after": 8192}, "planned_trajectories": 24,
                      "planned_primary_solver": 156})
    return routes, roles, seed


def implementation(out, stage, *files):
    paths = [*(HERE / file for file in files), HERE.parent / "natural_decision_probe/runner.py",
             HERE.parent / "pairwise_evolution_pilot/execution.py"]
    seal = out / "freeze" / f"{stage}-implementation.json"
    commit = (load(seal)["git_head_at_first_execution"] if seal.is_file()
              else subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip())
    freeze_file(seal, {"git_head_at_first_execution": commit,
                       "implementation_sha256": {path.relative_to(ROOT).as_posix(): bytes_hash(path.read_bytes())
                                                 for path in paths}})


def parallel(jobs, work, workers):
    outcomes = {}
    if not jobs:
        return outcomes
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(work, job): job for job in jobs}
        for future in as_completed(futures):
            job = futures[future]
            try:
                outcomes[job] = future.result()
            except (NeedsReview, OSError, ValueError, KeyError) as exc:
                key = job.key if isinstance(job, Job) else str(job)
                reason = str(exc) if isinstance(exc, NeedsReview) else type(exc).__name__
                print(f"{key} BLOCKED {reason}", flush=True)
                outcomes[job] = {"status": "EXECUTION_BLOCKED", "reason": reason}
    return outcomes


def solve(out, cases, gateway, workers, pilot_only=False):
    implementation(out, "solver-adapter", "inputs.py", "solver.py", "contracts.py", "observable-decision.md")
    run = lambda job: trajectory(cases[job.patient], job, out, gateway)
    pilots = {}
    for patient in CASES:
        if patient not in cases:
            continue
        job = Job(patient, DEEPSEEK, "D2", 1)
        pilots.update(parallel([job], run, 1))
        result = pilots[job]
        _replace_receipt(out / "pilot-checks.json", {job.key: {
            "status": value["status"], "rechecked_payloads": value.get("rechecked_payloads"),
            "structured_outputs": sum(row["output"] is not None for row in value.get("checkpoints", [])),
        } for job, value in pilots.items()})
        print(f"Pilot {patient}: {result['status']}", flush=True)
    if pilot_only:
        return pilots
    remaining = [Job(*cell) for cell in product(cases, MODELS, ARMS, REPEATS)
                 if Job(*cell) not in pilots]
    return pilots | parallel(remaining, run, workers)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", choices=("prepare", "pilot", "solve", "review", "all"), default="prepare")
    parser.add_argument("--source", type=Path)
    parser.add_argument("--v03", type=Path, default=V03)
    parser.add_argument("--output", type=Path, default=OUT)
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--verifier", choices=(QWEN, GLM), default=QWEN)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be positive")
    os.umask(0o077)
    out = private_path(args.output)
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (out / ".study.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cases, blocked = snapshot(out, args.source)
        _replace_receipt(out / "ingress.json", {"accepted": list(cases), "blocked": blocked,
                                                "checkpoints": sum(len(case.turns) for case in cases.values())})
        print(f"PI handoff {len(cases)}/2 cases, {sum(len(case.turns) for case in cases.values())}/13 CP", flush=True)
        if not cases:
            return
        routes, roles, seed = configuration(out, cases, args.v03, args.verifier)
        if args.stage == "prepare":
            return
        with Gateway(routes, {}) as gateway:
            if args.stage in {"pilot", "solve", "all"}:
                results = solve(out, cases, gateway, args.workers, args.stage == "pilot")
                freeze_summary(out, results)
            if args.stage in {"review", "all"}:
                from .study import study
                study(out, cases, gateway, roles, seed, args.workers)


def freeze_summary(out, results):
    _replace_receipt(out / "solver-index.json", [
        {"identity": job.key, "status": row["status"], "reason": row.get("reason"),
         "planned": len(CASES[job.patient][0]),
         "completed": sum(step["output"] is not None for step in row.get("checkpoints", []))}
        for job, row in sorted(results.items(), key=lambda item: item[0].key)
    ])


if __name__ == "__main__":
    main()
