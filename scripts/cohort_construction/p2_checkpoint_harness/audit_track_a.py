"""Verify frozen Episode Users offline and summarize prespecified Track A first runs."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import csv
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from pancreatic_agent.episode_construction.live import save_json
from pancreatic_agent.episode_construction.runtime import digest
from scripts.cohort_construction.natural_decision_probe import runner
from .run_batch_validation import file_hash, read
from .run_episode_live import GENERAL_QUESTION, freeze_general_user_inputs, visibility_output_path
from .summarize_batch_validation import gateway_call_receipts

STUB = "LOCAL_TRANSPORT_CHECK"
MISSING = {"IN_FLIGHT", "EXTERNAL_OUTCOME_UNKNOWN"}


def verify(archive, scratch, *, receipt_dir=None):
    """Reproduce the authoritative file and exercise the existing sequential reader per segment."""
    receipt_dir = receipt_dir or archive
    e2e = read(receipt_dir / "e2e-result.json")
    path = receipt_dir / "frozen-user-inputs.json"
    if e2e["frozen_user_inputs"] != str(path) or e2e["decision_model_called"]:
        raise ValueError("E2E_FROZEN_RECEIPT_NOT_DELIVERABLE")
    frozen = read(path)
    episode = Path(e2e["episode"])
    episode_hash = file_hash(episode)
    if (frozen["episode_sha256"] != episode_hash or frozen["episode"] != str(episode)
            or frozen["decision_model_called"] or e2e["frozen_user_turn_count"] != len(frozen["turns"])):
        raise ValueError("E2E_FROZEN_RECEIPT_MISMATCH")
    with TemporaryDirectory(dir=scratch) as temporary:
        local = Path(temporary)
        reproduced = local / path.name
        question = GENERAL_QUESTION if e2e.get("general_question_applied") else None
        freeze_general_user_inputs(episode, archive, reproduced, episode_hash, general_question=question)
        if file_hash(reproduced) != file_hash(path):
            raise ValueError("FROZEN_USER_REPRODUCTION_MISMATCH")
        groups = frozen.get("segments") or [{"turns": frozen["turns"], "scope": frozen["scope"]}]
        if (e2e["frozen_segment_count"] != len(groups) or
                [turn for group in groups for turn in group["turns"]] != frozen["turns"]):
            raise ValueError("FROZEN_USER_SEGMENT_INDEX_MISMATCH")
        route = {"provider": STUB, "reported_model": STUB, "parameters": {"model": STUB}}
        prompt = "Local transport contract check."
        receipts = []
        with patch.object(runner, "PRIVATE", local), patch.object(
            runner, "R1A_PROMPT_SHA256", runner.sha256(prompt.encode()).hexdigest(),
        ):
            for index, group in enumerate(groups, 1):
                turns, scope = group["turns"], group["scope"]
                if scope["patient"] != e2e["patient_alias"] or scope["episode_sha256"] != episode_hash:
                    raise ValueError("FROZEN_USER_SCOPE_IDENTITY_MISMATCH")
                prefix_hashes = []
                users = [turn["user"] for turn in turns]

                def send(payload):
                    position = len(prefix_hashes)
                    messages = payload["messages"]
                    if (
                        [item["role"] for item in messages] != ["system", "user"] + ["assistant", "user"] * position
                        or [msg["content"] for msg in messages if msg["role"] == "user"] != users[:position + 1]
                        or any(msg["content"] != STUB for msg in messages if msg["role"] == "assistant")
                    ):
                        raise ValueError("LOCAL_TRANSPORT_USER_PREFIX_MISMATCH")
                    prefix_hashes.append(digest(messages))
                    return httpx.Response(200, json={"model": STUB, "choices": [{
                        "finish_reason": "stop", "message": {"content": STUB},
                    }]})

                status = runner.run_trajectory(turns, scope, route, prompt, local / str(index), send)["status"]
                if status != "COMPLETE" or len(prefix_hashes) != len(turns):
                    raise ValueError("LOCAL_TRANSPORT_INCOMPLETE")
                receipts.append({"order": [turn["cp"] for turn in turns],
                                 "turns_sha256": scope["turns_sha256"], "prefix_sha256": prefix_hashes})
    return {"frozen": str(path), "sha256": file_hash(path), "episode_sha256": episode_hash,
            "segments": receipts, "decision_provider_calls": 0}



def refreeze(archive, output):
    """Re-export an existing Episode after the question-channel fix, using no provider."""
    e2e = read(archive / "e2e-result.json")
    original = archive / "frozen-user-inputs.json"
    if e2e["frozen_user_inputs"] != str(original) or e2e.get("general_question_applied"):
        raise ValueError("PRIOR_EPISODE_REFREEZE_NOT_APPLICABLE")
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    episode = Path(e2e["episode"])
    frozen = output / original.name
    turns, _ = freeze_general_user_inputs(
        episode, archive, frozen, file_hash(episode), general_question=GENERAL_QUESTION,
    )
    first = read(original)
    if len(turns) != len(first["turns"]) or len(turns) != e2e["frozen_user_turn_count"]:
        raise ValueError("REFREEZE_CHECKPOINT_COVERAGE_CHANGED")
    for before, after in zip(first["turns"], turns, strict=True):
        prior = json.loads(before["user"])
        updated = json.loads(after["user"])
        prior["decision_question"] = GENERAL_QUESTION
        if digest(prior) != digest(updated) or digest({**before, "user": after["user"]}) != digest(after):
            raise ValueError("REFREEZE_CHANGED_EVIDENCE_OR_ORDER")
    current = read(frozen)
    if [segment["restart"] for segment in current.get("segments", [])] != [
        segment["restart"] for segment in first.get("segments", [])
    ]:
        raise ValueError("REFREEZE_CHANGED_SEGMENT_BOUNDARIES")
    revision = {**e2e, "general_question_applied": True, "frozen_user_inputs": str(frozen),
                "original_frozen_sha256": file_hash(original), "refreeze_classification": "PROGRAM_REEXPORT"}
    save_json(output / "e2e-result.json", revision, immutable=True)
    check = verify(archive, output.parent, receipt_dir=output)
    save_json(output / "verify.json", check, immutable=True)
    return check

def resources(directory, *, area):
    """Use the durable ledger for provider sends and recorded usage, including failed requests."""
    if directory is None or not (db := directory / "runs.sqlite3").is_file():
        return {}, 0
    gateway = gateway_call_receipts(directory)
    stages = defaultdict(list)
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        for row in conn.execute(
            "SELECT invocation_id,status,http_attempt_count,usage_json,created_at,updated_at FROM model_invocations"
        ):
            key, status, attempts, usage, start, end = row
            call = gateway.get(key, {})
            stages[call.get("stage", f"unbound-{area}")].append((status, attempts, json.loads(usage or "{}"), start, end))
    result = {}
    for stage, calls in stages.items():
        requests = sum(row[1] for row in calls)
        result[stage] = {
            "logical": len(calls), "attempts": requests,
            "tokens": sum(usage.get("total_tokens") or 0 for _, _, usage, _, _ in calls),
            "calls_with_reported_tokens": sum(usage.get("total_tokens") is not None for _, _, usage, _, _ in calls),
            "reported_peak_input": max((usage.get("prompt_tokens") or 0 for _, _, usage, _, _ in calls), default=0),
            "seconds": round((datetime.fromisoformat(max(row[4] for row in calls)) -
                              datetime.fromisoformat(min(row[3] for row in calls))).total_seconds(), 3),
            "outcomes": dict(Counter(row[0] for row in calls)),
        }
    return result, sum(status in MISSING for rows in stages.values() for status, *_ in rows)


def issue_code(value):
    text = str(value)
    if match := re.match(r"^(DEEP-B[0-9]{2}|[A-Z][A-Z0-9_]{5,})(?=[:\s]|$)", text):
        return match[1]
    return "UNCLASSIFIED_VALIDATION_DETAIL"


def case_summary(stage, batch, alias, root):
    process = stage / "receipt.json"
    row = {"batch": batch, "patient": alias, "started": (stage / "process.log").is_file(),
           "process_exit": "", "status": "QUEUED", "readable": False, "full": False, "clean": False,
           "rerun": 0, "source_revision": 0, "stage_resources": {}, "decision_provider_calls": 0}
    if not process.is_file():
        if row["started"]:
            row["status"] = "RUNNING_OR_INTERRUPTED"
        return row, {}
    receipt = read(process)
    row.update(process_exit=receipt["exit_code"], seconds=receipt["elapsed_seconds"],
               commit=receipt["execution_commit"], status="NO_RUN_RECEIPT")
    if not receipt["run_dir"]:
        return row, {}
    archive = Path(receipt["run_dir"])
    details = {"construction_run": str(archive)}
    path = archive / "e2e-result.json"
    e2e = read(path) if path.is_file() else {}
    row["status"] = e2e.get("status", "NO_E2E_RECEIPT")
    row.update(model=e2e.get("model", ""), fresh_discovery=not (archive / "frozen-discovery.json").exists())
    if failure := e2e.get("freeze_error") or e2e.get("error"):
        row["failure_code"] = issue_code(failure.get("error") if isinstance(failure, dict) else failure)
    visibility = Path(e2e["visibility_run"]) if e2e.get("visibility_run") else None
    if visibility is None:
        runs = list(visibility_output_path(archive).glob(f"{alias}-*"))
        visibility = runs[0] if len(runs) == 1 else None
    config = read(archive / "pre-run-freeze.json") if (archive / "pre-run-freeze.json").is_file() else {}
    settings = config.get("visibility_execution", {}).get("provider_capacity") or {}
    row.update(temperature=config.get("temperature", ""), thinking=settings.get("thinking", ""))
    construction_metrics, unknown = resources(archive, area="construction")
    visibility_metrics, visibility_unknown = resources(visibility, area="visibility")
    row["stage_resources"] = {**construction_metrics, **visibility_metrics}
    row["unresolved_provider_calls"] = unknown + visibility_unknown
    row["requests"] = sum(item["attempts"] for item in row["stage_resources"].values())
    row["tokens"] = sum(item["tokens"] for item in row["stage_resources"].values())
    row["peak_input_tokens"] = max((item["reported_peak_input"] for item in row["stage_resources"].values()), default=0)

    episode = read(Path(e2e["episode"])) if e2e.get("episode") else {}
    checkpoints = episode.get("checkpoints", {})
    items_path = archive / "cp-construction-experiment.json"
    items = read(items_path)["final"]["items"] if items_path.is_file() else []
    row["candidates"] = len(items)
    row["candidate_dispositions"] = dict(Counter(
        record.get("reason") or record["status"] for record in checkpoints.values()
    ))
    row["consolidated"] = sum(bool(item.get("merged_into")) and
                              checkpoints.get(f"CP{index:02d}", {}).get("status") == "UNPASS"
                              for index, item in enumerate(items, 1))
    row["intraoperative"] = sum(item.get("phase") == "INTRAOPERATIVE" for item in items)
    row["intraoperative_separate"] = sum(record["status"] == "INDEPENDENT_STUDY_LAYER" for record in checkpoints.values())
    row["expected"] = e2e.get("expected_checkpoint_count", "")
    row["frozen"] = e2e.get("frozen_user_turn_count", 0)
    row["missing"] = dict(Counter(e2e.get("missing_checkpoints", {}).values()))
    row["segments"] = e2e.get("frozen_segment_count", 0)
    row["local_issue_cps"] = len(e2e.get("local_issue_checkpoints", []))
    row["construction_review_rounds"] = len(read(archive / "cp-construction-review-rounds.json")) if (
        archive / "cp-construction-review-rounds.json").is_file() else 0
    repairs = [read(p) for p in visibility.glob("research/*/automatic-repair.json")] if visibility else []
    row["visibility_repairs"] = dict(Counter(item["status"] for item in repairs))
    row["visibility_initial_validation_issues"] = dict(Counter(
        issue_code(issue.get("reason")) for item in repairs for issue in item["initial_validation"]
    ))
    row["remaining_validation_issues"] = dict(Counter(
        issue_code(issue.get("reason")) for item in repairs for issue in item["remaining_issues"]
    ))
    row["construction_review_cps"] = sum(record["status"] == "CONSTRUCTION_REVIEW_REQUIRED" for record in checkpoints.values())
    if e2e.get("frozen_user_inputs"):
        row["frozen_hash"] = file_hash(Path(e2e["frozen_user_inputs"]))
        verification = stage / "verify.json"
        try:
            index = read(verification) if verification.is_file() else verify(archive, root)
            if index["sha256"] != row["frozen_hash"] or index["episode_sha256"] != file_hash(Path(e2e["episode"])):
                raise ValueError("TRACK_A_VERIFICATION_INDEX_BINDING_MISMATCH")
            save_json(verification, index, immutable=True)
            details["verified"] = index
            row["readable"] = True
        except (ValueError, OSError, RuntimeError, TypeError, KeyError) as exc:
            details["verification_failure"] = str(exc)
    row["engineering_readback"] = row["readable"]
    holds = root / "question-release-hold.json"
    if row["readable"] and holds.is_file() and row["commit"] in read(holds)["affected_execution_commits"]:
        row["publication_hold"] = "QUESTION_OUTSIDE_VERIFIED_EVIDENCE"
        row["readable"] = False
    revision = root / "question-refreeze" / alias / "verify.json"
    if revision.is_file():
        check = read(revision)
        if not row.get("publication_hold") or check["sha256"] != file_hash(Path(check["frozen"])):
            raise ValueError("TRACK_A_REFREEZE_INDEX_BINDING_MISMATCH")
        row["rerun"] = 1
        details["program_refreeze"] = check
    row["full"] = bool(row["readable"] and row["fresh_discovery"] and row["expected"] and not row["missing"])
    row["clean"] = bool(row["full"] and not (
        row["local_issue_cps"] or row["construction_review_cps"] or row["unresolved_provider_calls"]
    ))
    details["e2e"] = e2e
    details["visibility_run"] = str(visibility) if visibility else None
    return row, details


def summarize(root, target, index):
    rows, details = [], {}
    for batch, aliases in read(root / "plan.json")["batches"].items():
        for alias in aliases:
            row, receipt = case_summary(root / batch / alias, batch, alias, root)
            rows.append(row)
            details[alias] = receipt
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with target.open("x", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fields, delimiter="\t", lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                             if isinstance(value, (dict, bool)) else value for key, value in row.items()})
    save_json(index, {"private": True, "cases": details}, immutable=True)
    return {key: sum(bool(row.get(key)) for row in rows) for key in (
        "started", "engineering_readback", "readable", "full", "clean", "rerun", "source_revision",
    )}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    checker = actions.add_parser("verify")
    checker.add_argument("archive", type=Path)
    revision = actions.add_parser("refreeze")
    revision.add_argument("archive", type=Path)
    revision.add_argument("output", type=Path)
    report = actions.add_parser("summarize")
    report.add_argument("root", type=Path)
    report.add_argument("--tsv", required=True, type=Path)
    report.add_argument("--index", required=True, type=Path)
    args = parser.parse_args(argv)
    os.umask(0o077)
    if args.action in {"verify", "refreeze"}:
        archive = args.archive.resolve()
        receipt = (verify(archive, archive.parent) if args.action == "verify"
                   else refreeze(archive, args.output.resolve()))
        print(json.dumps({"sha256": receipt["sha256"], "orders": [r["order"] for r in receipt["segments"]],
                          "decision_provider_calls": 0}))
    else:
        print(json.dumps(summarize(args.root.resolve(), args.tsv, args.index)))


if __name__ == "__main__":
    main()
