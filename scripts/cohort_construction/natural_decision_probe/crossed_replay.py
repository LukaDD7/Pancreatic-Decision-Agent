"""Re-run the sealed Batch 001 design under the PI's v2 decision contract."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from difflib import unified_diff
from hashlib import sha256
import json
from pathlib import Path
from zipfile import ZipFile

import httpx

from .decision_contract import decision_schema, revised_prompt
from .evidence import NeedsReview
from .runner import (PROBE, _check_turns, boyu_client, private_path, read_original,
                     read_prompt, run_trajectory, save)


BASELINE = PROBE / "exports/BATCH_001_CROSSED_A1_RESULTS_AND_INPUTS.zip"
BASELINE_SHA256 = "2dc07378e4388ca614bb9a9dc306ac5419a92bcc93d5e379aba0175e65840fc8"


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


def execute(output, prompt, jobs, workers, contract="v2"):
    def work(job):
        route = job["route"]

        def send(payload):
            with boyu_client(route, read_timeout=900, connection_retries=1) as client:
                client.timeout = httpx.Timeout(900, connect=30)
                return client.post(route["endpoint"], json=payload)

        folder = output / "runs" / job["key"]
        result = run_trajectory(job["turns"], job["scope"], route, prompt, folder, send, decision_contract=contract)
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
    save(output / "execution.json", {"results": results})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, default=BASELINE)
    parser.add_argument("--baseline-material", type=Path, default=PROBE,
                        help="Private directory containing the original Batch 001 run receipts")
    parser.add_argument("--contract", choices=("r1a", "v2"), default="v2")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=15)
    parser.add_argument("--execute", action="store_true", help="Dispatch actual model requests")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("workers must be positive")
    output = private_path(args.output)
    prompt, jobs = freeze(output, args.baseline, private_path(args.baseline_material), args.contract)
    print(f"Frozen {len(jobs)} trajectories and {sum(len(j['turns']) for j in jobs)} positions.", flush=True)
    if args.execute:
        execute(output, prompt, jobs, args.workers, args.contract)


if __name__ == "__main__":
    main()
