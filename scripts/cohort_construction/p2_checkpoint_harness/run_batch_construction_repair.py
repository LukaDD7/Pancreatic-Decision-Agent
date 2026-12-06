"""Recheck failed Construction groupings and finding citations without replacing valid siblings."""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path

from pancreatic_agent.episode_construction.live import save_json
from pancreatic_agent.episode_construction.runtime import digest
from pancreatic_agent.episode_construction.visibility_live import Archive
from scripts.cohort_construction.model_api import load_boyu_settings

from .run_batch_construction_review import PROMPT, review_input, valid_review
from .run_batch_environment_review import REVIEW_MODEL, ROOT, audit_call
from .run_batch_validation import file_hash, git, read


GROUPS = ("matches", "unresolved", "unmatched")
REPAIR_PROMPT = PROMPT + """
本次只复核校验失败的内容。为「待复核候选」重新给出完整的局部分组。
依据原文判断同一流程的不同候选是重复表述、可能拆并或关系未定。
同一流程的两个候选不能放进同一 SAME_POINT。对「待绑定发现」的每条意见，
仅在所列候选的原文支持该意见时返回该意见的原文编号数组，否则返回 null 撤回。
返回 {"grouping":{"matches":[],"unresolved":[],"unmatched":[]},"citations":{"意见编号":null}}。
没有待复核候选时 grouping 使用三个空数组。只有待绑定发现使用 citations，
键必须覆盖所有给定意见编号。保留无法区分的临床关系。
"""


def repair_scope(vote, nodes):
    def members(section, row):
        return [row] if section == "unmatched" else row["members"]

    assignments = Counter(ref for section in GROUPS for row in vote[section] for ref in members(section, row))
    if assignments.keys() - nodes.keys():
        raise ValueError("ORIGINAL_GROUP_HAS_UNKNOWN_CANDIDATE")
    affected = {ref for ref in nodes if assignments[ref] != 1}
    for match in vote["matches"]:
        refs = match["members"]
        if match["relation"] == "SAME_POINT" and len({nodes[ref]["流程"] for ref in refs}) != len(refs):
            affected.update(refs)
    preserved, regroup = {}, set(affected)
    for section in GROUPS:
        preserved[section] = []
        for row in vote[section]:
            refs = members(section, row)
            if affected.intersection(refs):
                regroup.update(refs)
            else:
                preserved[section].append(row)
    pending = {str(i): row for i, row in enumerate(vote["findings"], 1)
               if not row["anchors"] or not set(row["anchors"]) <=
               {ref for member in row["members"] for ref in nodes[member]["原文锚点"]}}
    unaffected_findings = [row for i, row in enumerate(vote["findings"], 1) if str(i) not in pending]
    # This temporary assignment checks that all remaining structural errors are inside the repair scope.
    if not (regroup or pending) or not valid_review(
        {**preserved, "unmatched": preserved["unmatched"] + sorted(regroup), "findings": unaffected_findings}, nodes
    ):
        raise ValueError("ORIGINAL_REVIEW_OUTSIDE_SUPPORTED_REPAIR_SCOPE")
    return preserved, regroup, pending


def merge_repair(vote, nodes, scope, repair):
    preserved, regroup, pending = scope
    if (not isinstance(repair, dict) or set(repair) != {"grouping", "citations"}
            or not isinstance(repair["grouping"], dict) or set(repair["grouping"]) != set(GROUPS)
            or not isinstance(repair["citations"], dict) or repair["citations"].keys() != pending.keys()):
        raise ValueError("CONSTRUCTION_REPAIR_SCOPE_INVALID")
    grouping = repair["grouping"]
    if not valid_review({**grouping, "findings": []}, {ref: nodes[ref] for ref in regroup}):
        raise ValueError("CONSTRUCTION_REPAIR_PARTITION_INVALID")
    merged = {section: preserved[section] + grouping[section] for section in GROUPS}
    merged["findings"] = []
    for index, row in enumerate(vote["findings"], 1):
        ref = str(index)
        if ref not in pending:
            merged["findings"].append(row)
        elif (citations := repair["citations"][ref]) is not None:
            merged["findings"].append({**row, "anchors": citations})
    if not valid_review(merged, nodes):
        raise ValueError("CONSTRUCTION_REPAIR_RESULT_INVALID")
    return merged


def repair_review(matrix, target, source, plan, provider):
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (target / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        receipt = target / "review.json"
        if receipt.is_file():
            return read(receipt)["status"]
        if (target / "runs.sqlite3").exists():
            return "HELD_EXISTING_REVIEW_LEDGER"
        if file_hash(source) != plan["parents"][source.parent.name]["sha256"]:
            raise ValueError("ORIGINAL_CONSTRUCTION_REVIEW_CHANGED")
        original = read(source)
        bindings = original["bindings"]
        # The original order determines the request-local candidate and evidence numbers.
        paths = dict.fromkeys(Path(row["archive"]).resolve() for row in bindings.values())
        private = Path(git(matrix, "rev-parse", "--show-toplevel")) / "private"
        if not all(path.is_relative_to(private) for path in paths):
            raise ValueError("CONSTRUCTION_REPAIR_ARCHIVE_OUTSIDE_PRIVATE")
        archives = [Archive(path) for path in paths]
        reference = archives[0]
        nodes, rebound = review_input(archives)
        if rebound != bindings or digest({"候选": nodes}) != original["input_sha256"]:
            raise ValueError("CONSTRUCTION_REPAIR_INPUT_CHANGED")
        vote = original["vote"]
        outcome = {"clinical_status": "DEVELOPMENT_PROVISIONAL", "review_model": REVIEW_MODEL,
                   "bindings": bindings, "parent_review_sha256": file_hash(source), "status": "HELD_REPAIR"}
        try:
            scope = repair_scope(vote, nodes)
            _, regroup, pending = scope
            payload = {"待复核候选": {ref: node for ref, node in nodes.items() if ref in regroup},
                       "待绑定发现": {index: {"原意见": row, "涉及候选": {ref: nodes[ref] for ref in row["members"]}}
                                     for index, row in pending.items()}}
            outcome.update(input_sha256=digest(payload), regroup_count=len(regroup), citation_targets=len(pending))
            raw, call = audit_call(reference, next(iter(reference.checkpoints)), target, provider, plan, payload,
                                   stage="batch-construction-review-repair", prompt=REPAIR_PROMPT)
            outcome.update(invocation_id=call["invocation_id"], request_sha256=call["request_sha256"])
            repair = json.loads(raw)
            outcome["repair"] = repair
            outcome.update(vote=merge_repair(vote, nodes, scope, repair), status="MODEL_REVIEWED",
                           withdrawn_findings=sum(value is None for value in repair["citations"].values()))
        except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
            outcome["error_type"] = type(exc).__name__
        save_json(receipt, outcome, immutable=True)
        return outcome["status"]


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--parent", type=Path, action="append", required=True)
    parser.add_argument("--workers", type=int, default=3)
    args = parser.parse_args()
    matrix, output = args.matrix.resolve(), args.output.resolve()
    private = Path(git(matrix, "rev-parse", "--show-toplevel")) / "private"
    if not matrix.is_relative_to(private) or output == matrix or not output.is_relative_to(matrix):
        parser.error("Use an output condition inside the private matrix")
    cohort_sha = file_hash(matrix / "manifest.json")
    sources = {}
    for parent in map(Path.resolve, args.parent):
        if parent in (matrix, output) or not parent.is_relative_to(matrix):
            parser.error("Use separate parent conditions inside the private matrix")
        if read(parent / "plan.json")["cohort_sha256"] != cohort_sha:
            raise ValueError("CONSTRUCTION_REPAIR_COHORT_MISMATCH")
        for source in sorted(parent.glob("*/review.json")):
            if read(source)["status"] == "HELD_REVIEW_CITATIONS_OR_COVERAGE":
                if source.parent.name in sources:
                    raise ValueError("CONSTRUCTION_REPAIR_PARENT_AMBIGUOUS")
                sources[source.parent.name] = source
    plan = {"cohort_sha256": cohort_sha, "review_model": REVIEW_MODEL, "prompt_sha256": digest(REPAIR_PROMPT),
            "runner_sha256": file_hash(Path(__file__)), "execution_commit": git(ROOT, "rev-parse", "HEAD"),
            "parents": {alias: {"path": str(path), "sha256": file_hash(path)} for alias, path in sources.items()}}
    save_json(output / "plan.json", plan, immutable=True)
    provider = load_boyu_settings(ROOT, default_model=REVIEW_MODEL)

    def work(job):
        alias, path = job
        return repair_review(matrix, output / alias, path, plan, provider)

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        print(json.dumps(Counter(pool.map(work, sources.items()))), flush=True)


if __name__ == "__main__":
    main()
