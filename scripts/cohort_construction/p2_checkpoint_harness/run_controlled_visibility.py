"""Replay a fixed V6 input with all four model routes under one Visibility revision."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path

from pancreatic_agent.episode_construction.live import save_json
from pancreatic_agent.episode_construction.visibility_live import Archive

from .run_batch_validation import ANCHOR, MODELS, assert_frozen_code, file_hash, read, visibility


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", type=Path, required=True)
    parser.add_argument("--execution", type=Path, required=True, help="Previously frozen compatibility group")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--historical-archive", type=Path, action="append", default=[])
    parser.add_argument("--anchor-alias", action="append", help="Run a subset of available prespecified anchor archives")
    parser.add_argument("--workers", type=int, default=3)
    args = parser.parse_args()
    matrix, execution, output = (x.resolve() for x in (args.matrix, args.execution, args.output))
    private = Path(__file__).resolve().parents[3] / "private"
    if not matrix.is_relative_to(private) or not output.is_relative_to(matrix) or output == matrix:
        parser.error("output must be a condition inside the private matrix")
    if not execution.is_relative_to(matrix):
        parser.error("execution must use a frozen manifest inside the matrix")
    manifest = read(matrix / "manifest.json")
    frozen = read(execution / "manifest.json")
    code = execution / "code"
    assert_frozen_code(code, frozen)
    if frozen["cases"] != manifest["cases"]:
        raise ValueError("CONTROLLED_COHORT_MISMATCH")
    cases = {c["alias"]: c for c in manifest["cases"] if c["preflight"] == "PREPARED"}
    aliases = args.anchor_alias or cases
    if set(aliases) - cases.keys() or (args.anchor_alias and args.historical_archive):
        parser.error("--anchor-alias must refer to prepared prespecified anchor cases")
    archives = {}
    if args.historical_archive:
        candidates = [p.resolve() for p in args.historical_archive]
        condition = "SUPPLEMENTAL_HISTORICAL_V6"
    else:
        candidates = []
        condition = "PRESPECIFIED_DEEPSEEK_V4_PRO_V6"
        for alias in dict.fromkeys(aliases):
            receipt = matrix / "a1" / alias / ANCHOR / "construction/receipt.json"
            if receipt.is_file() and (r := read(receipt))["exit_code"] == 0 and r["run_dir"]:
                candidates.append(Path(r["run_dir"]))
    for path in candidates:
        archive = Archive(path)
        if (archive.alias in archives or archive.alias not in cases
                or archive.ingress["delivery_file_sha256"] != cases[archive.alias]["delivery_sha256"]
                or (not args.historical_archive and archive.config["model"] != ANCHOR)):
            raise ValueError("CONTROLLED_ARCHIVE_NOT_BOUND_TO_FROZEN_INPUT")
        archives[archive.alias] = {"path": str(path), "hashes": archive.hashes, "construction_model": archive.config["model"],
                                   "candidate_statuses": archive.candidate_statuses}
    if not archives:
        print("WAITING_FOR_PREDECLARED_ANCHOR", flush=True)
        return
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    plan = {"condition": condition, "cohort_manifest_sha256": file_hash(matrix / "manifest.json"),
            "execution_commit": frozen["execution_commit"], "execution_manifest_sha256": file_hash(execution / "manifest.json"),
            "models": list(MODELS), "clinical_status": "DEVELOPMENT_PROVISIONAL"}
    save_json(output / "plan.json", plan, immutable=True)
    for alias, archive in archives.items():
        save_json(output / "inputs" / (alias + ".json"), archive, immutable=True)
        if cases[alias]["observation_scope"]:
            save_json(output / "observation" / (alias + ".json"), cases[alias]["observation_scope"], immutable=True)

    def work(pair):
        alias, model = pair
        try:
            receipt = visibility(output, code, cases[alias], model, Path(archives[alias]["path"]), "a2")
            result = {"exit_code": receipt["exit_code"], "run_dir": receipt["run_dir"]}
        except (OSError, ValueError, RuntimeError) as exc:
            result = {"status": type(exc).__name__, "detail": str(exc)}
        print(json.dumps({"alias": alias, "model": model, **result}), flush=True)

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(work, ((alias, model) for alias in archives for model in MODELS)))


if __name__ == "__main__":
    main()
