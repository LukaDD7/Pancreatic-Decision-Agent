"""Dispatch one prespecified Track A batch through the existing single-case E2E CLI."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import fcntl
import os
from pathlib import Path
import subprocess
import sys
import time

from pancreatic_agent.episode_construction.budget import DEFAULT_DEVELOPMENT_MODEL
from pancreatic_agent.episode_construction.live import save_json
from scripts.cohort_construction.model_api import load_boyu_settings
from .audit_track_a import issue_code, verify
from .run_batch_validation import CONSTRUCTION, assert_frozen_code, file_hash, git, read


def run_case(code, root, package, case, batch):
    alias = case["alias"]
    stage = root / alias
    stage.mkdir(mode=0o700, exist_ok=True)
    with (stage / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        done = stage / "receipt.json"
        if done.is_file():
            return read(done)
        output = stage / "runs"
        log = stage / "process.log"
        if log.exists() or output.exists():
            raise ValueError(f"{alias}: INTERRUPTED_RUN_REQUIRES_LEDGER_RECONCILIATION")
        assert_frozen_code(code, batch)
        if not case.get("delivery_sha256"):
            raise ValueError("TRACK_A_SOURCE_PREFLIGHT_NOT_PREPARED")
        if file_hash(package / "annex" / alias / "aliased_sources.json") != case["delivery_sha256"]:
            raise ValueError(f"{alias}: DELIVERY_CHANGED_SINCE_PREFLIGHT")
        command = [
            sys.executable, "-m", CONSTRUCTION, "--e2e", "--patient", alias, "--package", str(package),
            "--model", batch["model"], "--output", str(output),
        ]
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        env.pop("PYTHONPATH", None)
        started = datetime.now(timezone.utc).isoformat()
        start = time.monotonic()
        with log.open("xb") as stream:
            result = subprocess.run(command, cwd=code, env=env, stdout=stream, stderr=subprocess.STDOUT)
        runs = sorted(path for path in output.glob(f"{alias}-*") if not path.name.endswith("-visibility"))
        receipt = {
            "patient_alias": alias, "execution_commit": batch["execution_commit"], "command": command,
            "started_at_utc": started, "elapsed_seconds": round(time.monotonic() - start, 3),
            "exit_code": result.returncode, "run_dir": str(runs[0]) if len(runs) == 1 else None,
        }
        save_json(done, receipt, immutable=True)
        return receipt


def case_delivery(alias, receipt, scratch):
    result = {"patient_alias": alias, "status": "FAILED", "exit_code": receipt["exit_code"],
              "elapsed_seconds": receipt["elapsed_seconds"], "run_dir": receipt["run_dir"]}
    if receipt["patient_alias"] != alias or type(receipt["exit_code"]) is not int:
        raise ValueError("TRACK_A_CASE_RECEIPT_MISMATCH")
    archive = Path(receipt["run_dir"]) if receipt["run_dir"] else None
    path = archive / "e2e-result.json" if archive else None
    e2e = read(path) if path and path.is_file() else {}
    result["e2e_status"] = e2e.get("status")
    if receipt["exit_code"] != 0:
        failure = (e2e.get("freeze_error") or {}).get("error") or e2e.get("error")
        return {**result, "reason": issue_code(failure) if failure else "CASE_PROCESS_FAILED"}
    if (e2e.get("patient_alias") != alias or e2e.get("construction_run") != str(archive)
            or e2e.get("status") not in {"COMPLETED", "COMPLETED_WITH_SELECTION_ISSUES"}
            or not e2e.get("frozen_user_turn_count")):
        return {**result, "reason": "CASE_E2E_RECEIPT_NOT_DELIVERABLE"}
    if not e2e.get("general_question_applied"):
        return {**result, "reason": "QUESTION_OUTSIDE_VERIFIED_EVIDENCE"}
    frozen = verify(archive, scratch)
    return {**result, "status": "DELIVERABLE", "frozen_user_inputs": frozen["frozen"],
            "frozen_sha256": frozen["sha256"], "checkpoints": e2e["frozen_user_turn_count"],
            "segments": len(frozen["segments"]), "missing_checkpoints": e2e["missing_checkpoints"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="Private root containing the frozen batch plan")
    parser.add_argument("--batch", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--patient", action="append",
                        help="Dispatch only the specified, prescheduled patients in this batch")
    parser.add_argument("--workers", type=int, choices=(1, 2), default=2)
    args = parser.parse_args(argv)
    os.umask(0o077)
    code = Path(__file__).resolve().parents[3]
    root = args.root.resolve()
    plan = read(root / "plan.json")
    preflight = read(root / "source-preflight.json")
    selected = plan["batches"][args.batch]
    if not selected or len({alias for aliases in plan["batches"].values() for alias in aliases}) != sum(
        len(aliases) for aliases in plan["batches"].values()
    ):
        raise ValueError("TRACK_A_PLAN_REQUIRES_DISTINCT_PATIENTS")
    if sum(map(len, plan["batches"].values())) > 10:
        raise ValueError("TRACK_A_PLAN_EXCEEDS_TEN_PATIENTS")
    if args.patient:
        if len(set(args.patient)) != len(args.patient) or not set(args.patient) <= set(selected):
            raise ValueError("PATIENT_SELECTION_OUTSIDE_TRACK_A_BATCH")
        selected = [patient for patient in selected if patient in args.patient]
    cases = {row["alias"]: row for row in preflight["cases"] if row["status"] == "PREPARED"}
    package = Path(preflight["package"])
    settings = load_boyu_settings(code, default_model=DEFAULT_DEVELOPMENT_MODEL)
    batch = {
        "execution_commit": git(code, "rev-parse", args.commit), "patient_aliases": selected,
        "model": DEFAULT_DEVELOPMENT_MODEL, "endpoint": settings.chat_completions_url, "thinking": settings.thinking,
        "plan_sha256": file_hash(root / "plan.json"), "source_preflight_sha256": file_hash(root / "source-preflight.json"),
    }
    assert_frozen_code(code, batch)
    output = root / args.batch
    receipt_name = f"batch-{'-'.join(selected)}.json" if args.patient else "batch.json"
    save_json(output / receipt_name, batch, immutable=True)
    results = {}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(run_case, code, output, package, cases.get(alias, {"alias": alias}), batch): alias
                   for alias in selected}
        for future in as_completed(futures):
            alias = futures[future]
            receipt = {}
            try:
                receipt = future.result()
                result = case_delivery(alias, receipt, output)
            except Exception as exc:
                result = {"patient_alias": alias, "status": "FAILED", "exit_code": receipt.get("exit_code"),
                          "elapsed_seconds": receipt.get("elapsed_seconds"), "run_dir": receipt.get("run_dir"),
                          "reason": issue_code(str(exc)) if isinstance(exc, ValueError) else (
                              "DELIVERY_CHECK_FAILED" if receipt else "CASE_DISPATCH_FAILED"
                          ),
                          "error_type": type(exc).__name__}
            results[alias] = result
            print(alias, result["exit_code"], result["elapsed_seconds"], result["status"],
                  result.get("reason", ""), flush=True)
    deliverable = [alias for alias in selected if results[alias]["status"] == "DELIVERABLE"]
    failed = [alias for alias in selected if results[alias]["status"] == "FAILED"]
    exit_code = 2 if failed else 0
    summary = output / f"{Path(receipt_name).stem}-result.json"
    save_json(summary, {"deliverable": deliverable, "failed": failed, "exit_code": exit_code,
                        "cases": [results[alias] for alias in selected]}, immutable=True)
    print("Track A", len(deliverable), "deliverable,", len(failed), "failed. See", summary, flush=True)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
