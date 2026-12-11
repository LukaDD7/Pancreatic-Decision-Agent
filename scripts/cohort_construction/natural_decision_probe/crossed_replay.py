"""Replay sealed Batch 001 or verified Episode artifacts in a crossed batch."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from difflib import unified_diff
import fcntl
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from uuid import uuid4
from zipfile import ZipFile

import httpx

from .batch import continuous_inputs, verified_routes
from .decision_contract import decision_schema, revised_prompt
from .evidence import NeedsReview, checked_json
from .runner import (PARAMETERS, PROBE, ROOT, _check_turns, _visibility_prefix, boyu_client, private_path,
                     read_original, read_prompt, run_trajectory, save)


BASELINE = PROBE / "exports/BATCH_001_CROSSED_A1_RESULTS_AND_INPUTS.zip"
BASELINE_SHA256 = "2dc07378e4388ca614bb9a9dc306ac5419a92bcc93d5e379aba0175e65840fc8"
EPISODE_DEPLOYMENTS = ("deepseek-v4-pro-0813", "kimi-k3.1-pro", "z-ai/glm-5.3")
ARCHIVED_ROUTE_PARAMETERS = {
    "kimi-k3.1-pro": {"temperature": 0.6},
    "z-ai/glm-5.3": {"max_tokens": 32768},
}


def bytes_sha(blob):
    return sha256(blob).hexdigest()


def baseline_jobs(path, material=PROBE):
    archive_hash = bytes_sha(path.read_bytes())
    if archive_hash != BASELINE_SHA256:
        raise NeedsReview("CROSSED_BASELINE_ARCHIVE_MISMATCH")
    old_prompt = read_prompt()
    with ZipFile(path) as archive:
        index = json.loads(archive.read("PACKAGE_MANIFEST.json"))
        verification_bytes = archive.read("crossed-harness-a1/verification.json")
        if (archive.read("prompts/decision.system.txt") != old_prompt.encode()
                or bytes_sha(verification_bytes) != index["verification_sha256"]):
            raise NeedsReview("CROSSED_BASELINE_INDEX_MISMATCH")
        verification = json.loads(verification_bytes)
        jobs = []
        for cell in verification["cells"]:
            name = f'{cell["patient"]}/{cell["harness"]}'
            frozen = json.loads(archive.read(index["source_harness_by_patient"][name]))
            scope, turns = frozen["scope"], frozen["turns"]
            _check_turns(turns, scope)
            if (scope != cell["scope"] or [t["cp"] for t in turns] != cell["checkpoint_order"]
                    or [t["cp"] for t in turns if t["reset"]] != cell["context_reset_checkpoints"]):
                raise NeedsReview("CROSSED_FROZEN_CELL_MISMATCH")
            for unit in cell["units"]:
                old, digest = read_original(material / unit["trajectory"], turns, old_prompt)
                if (digest != unit["trajectory_sha256"] or old["scope"] != scope
                        or old["route"]["parameters"]["model"] != unit["model"]
                        or bytes_sha(archive.read(unit["trajectory"])) != digest):
                    raise NeedsReview("CROSSED_BASELINE_TRAJECTORY_MISMATCH")
                model = unit["model"].rsplit("/", 1)[-1]
                jobs.append({"key": f'{name}/{model}', "patient": cell["patient"], "harness": cell["harness"],
                             "source_run_key": cell["source_run_key"], "baseline_path": unit["trajectory"],
                             "baseline_sha256": digest, "route": old["route"], "scope": scope, "turns": turns})
    if len(jobs) != 27 or len({j["key"] for j in jobs}) != 27 or sum(len(j["turns"]) for j in jobs) != 111:
        raise NeedsReview("CROSSED_MATRIX_COUNT_MISMATCH")
    return old_prompt, jobs


def write_text(path, value):
    with private_path(path).open("x", encoding="utf-8") as handle:
        handle.write(value)


def freeze(output, baseline, material=PROBE, contract="v2"):
    old, jobs = baseline_jobs(baseline, material)
    prompt = revised_prompt(old)
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name, before, after in (
        ("decision.system.txt", old, prompt),
        ("schema.json", *(json.dumps(decision_schema(action_ids=v2), indent=2) + "\n" for v2 in (False, True))),
    ):
        write_text(output / f"old-{name}", before)
        write_text(output / f"new-{name}", after)
        write_text(output / f"{name}.diff", "".join(unified_diff(
            before.splitlines(keepends=True), after.splitlines(keepends=True),
            fromfile=f"old-{name}", tofile=f"new-{name}",
        )))
    cells = {}
    for job in jobs:
        key = f'{job["patient"]}/{job["harness"]}'
        if key not in cells:
            save(output / "inputs" / key / "dispatch.json", {"turns": job["turns"], "scope": job["scope"]})
            cells[key] = [t["cp"] for t in job["turns"]]
    active_prompt = prompt if contract == "v2" else old
    active_schema = "new-schema.json" if contract == "v2" else "old-schema.json"
    save(output / "manifest.json", {
        "contract": contract, "baseline_zip_sha256": BASELINE_SHA256, "old_prompt_sha256": bytes_sha(old.encode()),
        "prompt_sha256": bytes_sha(active_prompt.encode()), "schema_sha256": bytes_sha((output / active_schema).read_bytes()),
        "environment_cp_count": sum(map(len, cells.values())), "output_positions": 111, "checkpoints": cells,
        "jobs": [{k: v for k, v in job.items() if k != "turns"} for job in jobs],
    })
    return active_prompt, jobs


def episode_routes(models):
    routes, exclusions = {}, []
    for model in models:
        try:
            if model in ARCHIVED_ROUTE_PARAMETERS:
                archived, _ = checked_json(PROBE / "crossed-contract-v2/manifest.json")
                parameters = {**PARAMETERS, "model": model, **ARCHIVED_ROUTE_PARAMETERS[model]}
                candidates = [
                    route for job in archived["jobs"]
                    if (route := job.get("route")) and route.get("parameters") == parameters
                    and route.get("reported_model") == model.rsplit("/", 1)[-1]
                    and route.get("provider") == "boyu"
                    and route.get("endpoint")
                ]
                if (archived["contract"] != "v2" or not candidates
                        or any(route != candidates[0] for route in candidates)):
                    raise NeedsReview(f"ARCHIVED_EPISODE_ROUTE_MISMATCH: {model}")
                routes[model] = candidates[0]
            else:
                verified, _ = verified_routes((model,))
                routes[model] = verified[model]
        except (NeedsReview, OSError, TypeError, ValueError, KeyError) as exc:
            reason = str(exc) if isinstance(exc, NeedsReview) else type(exc).__name__
            exclusions.append({"model": model, "reason": reason})
    return routes, exclusions


def freeze_episodes(output, index_path, models, resume=False):
    index, index_hash = checked_json(private_path(index_path))
    routes, route_exclusions = episode_routes(models)
    prompt = revised_prompt(read_prompt())
    schema = json.dumps(decision_schema(action_ids=True), indent=2) + "\n"
    cells, jobs, exclusions, seen = {}, [], [], set()
    for entry in index["cells"]:
        try:
            harness = entry["harness"].replace("/", "_")
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", harness):
                raise NeedsReview("INVALID_EPISODE_HARNESS_LABEL")
            episode = private_path(entry["episode"])
            construction = private_path(entry["construction"])
            published, episode_hash = checked_json(episode)
            split_runs = entry.get("split_runs")
            if split_runs is not None:
                split_runs = {
                    cp: {**paths, "run": private_path(paths["run"])}
                    for cp, paths in split_runs.items()
                }
            turns, scope = continuous_inputs(
                episode, construction, expected=episode_hash, split_runs=split_runs,
            )
            _check_turns(turns, scope)
            patient = scope["patient"]
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", patient):
                raise NeedsReview("INVALID_EPISODE_PATIENT_LABEL")
        except (NeedsReview, OSError, TypeError, ValueError, KeyError) as exc:
            exclusions.append({"cell": entry, "reason": str(exc) if isinstance(exc, NeedsReview) else type(exc).__name__})
            continue
        key = f"{patient}/{harness}"
        if key in seen:
            raise NeedsReview("DUPLICATE_EPISODE_CELL")
        seen.add(key)
        cells[key] = {"scope": scope, "turns": turns}
        for model, route in routes.items():
            job_key = f'{key}/{model.rsplit("/", 1)[-1]}'
            prefix = entry.get("visibility_prefixes", {}).get(model)
            if prefix is not None:
                try:
                    _visibility_prefix(prefix, turns, scope, route, prompt)
                except (NeedsReview, OSError, TypeError, ValueError, KeyError) as exc:
                    exclusions.append({"key": job_key, "reason": str(exc) if isinstance(exc, NeedsReview)
                                       else type(exc).__name__})
                    continue
            jobs.append({"key": job_key, "patient": patient, "harness": harness,
                         "episode": str(episode), "construction": str(construction), "route": route,
                         "scope": scope, "turns": turns,
                         "phases": {turn["cp"]: published["checkpoints"][turn["cp"]]["phase"] for turn in turns},
                         **({"visibility_prefix": prefix} if prefix is not None else {})})
    manifest = {
        "contract": "v2", "episode_index_sha256": index_hash,
        "prompt_sha256": bytes_sha(prompt.encode()), "schema_sha256": bytes_sha(schema.encode()),
        "code_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "implementation_sha256": {
            name: bytes_sha((Path(__file__).with_name(name)).read_bytes())
            for name in ("crossed_replay.py", "batch.py", "evidence.py", "runner.py", "decision_contract.py")
        },
        "environment_cp_count": sum(len(cell["turns"]) for cell in cells.values()),
        "output_positions": sum(len(job["turns"]) for job in jobs),
        "checkpoints": {key: [turn["cp"] for turn in cell["turns"]] for key, cell in cells.items()},
        "exclusions": exclusions,
        "route_exclusions": route_exclusions,
        "jobs": [{key: value for key, value in job.items() if key != "turns"} for job in jobs],
    }
    if resume:
        frozen, _ = checked_json(output / "manifest.json")
        if frozen != manifest or any((output / filename).read_text() != content for filename, content in (
            ("decision.system.txt", prompt), ("schema.json", schema),
        )):
            raise NeedsReview("CROSSED_EPISODE_PLAN_CHANGED")
        for key, cell in cells.items():
            stored, _ = checked_json(output / "inputs" / key / "dispatch.json")
            _check_turns(stored["turns"], stored["scope"])
            if stored["scope"] != cell["scope"]:
                raise NeedsReview("CROSSED_EPISODE_DISPATCH_MISMATCH")
    else:
        output.mkdir(mode=0o700, parents=True, exist_ok=False)
        write_text(output / "decision.system.txt", prompt)
        write_text(output / "schema.json", schema)
        for key, cell in cells.items():
            save(output / "inputs" / key / "dispatch.json", cell)
        save(output / "manifest.json", manifest)
    return prompt, jobs


def execute(output, prompt, jobs, workers, contract="v2", *, resume=False):
    def work(job):
        route = job["route"]

        def send(payload):
            with boyu_client(route, read_timeout=900, connection_retries=1) as client:
                client.timeout = httpx.Timeout(900, connect=30)
                return client.post(route["endpoint"], json=payload)

        folder = output / "runs" / job["key"]
        result = run_trajectory(job["turns"], job["scope"], route, prompt, folder, send,
                                decision_contract=contract, resume_existing=resume,
                                visibility_prefix=job.get("visibility_prefix"))
        if result["status"] == "COMPLETE":
            read_original(folder / "trajectory.json", job["turns"], prompt)
        return {"key": job["key"], "status": result["status"], "checkpoints": len(result["checkpoints"]),
                "last_transport": result["checkpoints"][-1]["transport_status"]}

    jobs = sorted(jobs, key=lambda j: (j["route"]["reported_model"] != "glm-5.3", -len(j["turns"])))
    results = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        tasks = {pool.submit(work, j): j for j in jobs}
        for future in as_completed(tasks):
            try:
                row = future.result()
            except Exception as exc:
                row = {"key": tasks[future]["key"], "status": "EXECUTION_ERROR",
                       "error_type": type(exc).__name__, "reason": str(exc)}
            results.append(row)
            print(json.dumps(row, ensure_ascii=False), flush=True)
    ledger = "execution.json" if not resume else f"execution-resume-{uuid4().hex}.json"
    save(output / ledger, {"results": results})
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, default=BASELINE)
    parser.add_argument("--baseline-material", type=Path, default=PROBE,
                        help="Private directory containing the original Batch 001 run receipts")
    parser.add_argument("--contract", choices=("r1a", "v2"), default="v2")
    parser.add_argument("--episodes", type=Path, help="Private JSON index of released Episode/Construction pairs")
    parser.add_argument("--decision-model", choices=EPISODE_DEPLOYMENTS, action="append")
    parser.add_argument("--resume", action="store_true", help="Continue an existing --episodes batch")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=15)
    parser.add_argument("--execute", action="store_true", help="Dispatch actual model requests")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("workers must be positive")
    output = private_path(args.output)
    if args.episodes:
        if args.contract != "v2":
            parser.error("--episodes uses Contract V2")
        models = tuple(dict.fromkeys(args.decision_model or EPISODE_DEPLOYMENTS))
        prompt, jobs = freeze_episodes(output, args.episodes, models, args.resume)
        print(f"Frozen {len(jobs)} trajectories and {sum(len(j['turns']) for j in jobs)} positions.", flush=True)
        if not jobs:
            return 2
        if args.execute:
            with (output / ".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                results = execute(output, prompt, jobs, args.workers, resume=args.resume)
            return 0 if all(row["status"] == "COMPLETE" for row in results) else 2
        return 0
    if args.resume or args.decision_model:
        parser.error("--resume and --decision-model require --episodes")
    prompt, jobs = freeze(output, args.baseline, private_path(args.baseline_material), args.contract)
    print(f"Frozen {len(jobs)} trajectories and {sum(len(j['turns']) for j in jobs)} positions.", flush=True)
    if args.execute:
        execute(output, prompt, jobs, args.workers, args.contract)


if __name__ == "__main__":
    raise SystemExit(main())
