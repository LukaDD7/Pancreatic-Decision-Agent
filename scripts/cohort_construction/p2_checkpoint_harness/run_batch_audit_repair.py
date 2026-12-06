"""Rebind failed environment-review citations in a separate, provisional condition."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import fcntl
import json
import os
from pathlib import Path

from pancreatic_agent.episode_construction.live import save_json
from pancreatic_agent.episode_construction.runtime import digest
from scripts.cohort_construction.model_api import load_boyu_settings

from .run_batch_environment_review import ROOT, REVIEW_MODEL, audit_call, check_vote, verify_projection, with_archive
from .run_batch_validation import file_hash, git, read


PROMPT = """复核上一份环境初审中未能绑定的证据引文。逐项阅读给定文书的原文、候选时点和原审核意见。
仅当一段原文字面支持原意见的临床对象、时间与含义时，才选该原文编号。可以保留无法绑定，不要把主题近似当成证据。
原审核意见涉及交付范围的推断时，如果给定的单段原文不足以核对，也应保留无法绑定。病历为证据。
返回 JSON { "citations": { "意见编号": "原文编号" } }。无法绑定的意见值为 null。
保留原意见的语义和严重性。只处理给定意见，不能改写引文。"""


def failed_references(vote, source_texts):
    return {str(index): issue for index, issue in enumerate(vote["issues"], 1)
            if not issue["quote"] or issue["quote"] not in source_texts.get(issue["source"], "")}


def apply_references(vote, failed, choices, allowed):
    if not isinstance(choices, dict) or not choices.keys() <= failed.keys():
        raise ValueError("REPAIR_OUTSIDE_FAILED_REFERENCE_SCOPE")
    repaired = deepcopy(vote)
    applied = []
    for index, choice in choices.items():
        if choice is None:
            continue
        if not isinstance(choice, str) or choice not in allowed[index]:
            raise ValueError("REPAIR_REFERENCE_NOT_OFFERED")
        handle, quote = allowed[index][choice]
        repaired["issues"][int(index) - 1].update(source=handle, quote=quote)
        applied.append(index)
    return repaired, sorted(applied, key=int)


def repair_one(target, archive, label, baseline_path, plan, provider):
    first = read(baseline_path)
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (target / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        receipt = target / "review.json"
        if receipt.is_file():
            return read(receipt)["status"]
        baseline = Path(first["visibility_run"])
        state_path = baseline / "research" / label / "evidence-state.json"
        material_path = baseline / "memory" / (label + ".json")
        if (first["status"] != "HELD_REVIEW_REFERENCE_UNVERIFIED" or archive.candidate_statuses[label] != "verified"
                or first["alias"] != archive.alias or first["checkpoint"] != label
                or first["audit_plan_sha256"] != plan["parent_audit_content_sha256"]
                or file_hash(state_path) != first["state_sha256"] or file_hash(material_path) != first["material_sha256"]
                or check_vote(first["vote"], archive) != first["status"]):
            raise ValueError("BASELINE_AUDIT_NOT_BOUND_TO_REPAIR_CONDITION")
        spans = verify_projection(archive, label, read(state_path), read(material_path))
        sources = {h: source.text for h, source in archive.pool.sources.items() if source.authorized}
        fail = failed_references(first["vote"], sources)
        allowed = {}
        issues = []
        for index, issue in fail.items():
            handle = issue["source"]
            if handle not in sources:
                allowed[index] = {}
                continue
            lines = {f"L{n}": (handle, line) for n, line in enumerate(sources[handle].splitlines(), 1) if line.strip()}
            allowed[index] = lines
            offered = []
            offset = 0
            for ref, (_, line) in lines.items():
                start = sources[handle].index(line, offset)
                offset = start + len(line)
                included = any(lo <= start and offset <= hi for lo, hi in spans.get(handle, ()))
                offered.append({"编号": ref, "原文": line, "整段已投影": included})
            issues.append({"意见编号": index, "原审核意见": issue, "文书类型": archive.pool.sources[handle].clinical_source_type,
                           "可引用原文": offered})
        payload = {"候选问题": archive.checkpoints[label].decision_question,
                   "时点": archive.checkpoints[label].boundary_raw, "待复核意见": issues}
        result = {**first, "audit_plan_sha256": digest(plan), "parent_review_sha256": file_hash(baseline_path),
                  "repair_input_sha256": digest(payload), "initial_status": first["status"]}
        try:
            if issues:
                raw, call = audit_call(archive, label, target, provider, plan, payload,
                                       stage="batch-environment-reference-repair", prompt=PROMPT)
                answer = json.loads(raw)
                if not isinstance(answer, dict) or set(answer) != {"citations"}:
                    raise ValueError("INVALID_REPAIR_RESPONSE")
                vote, applied = apply_references(first["vote"], fail, answer["citations"], allowed)
                result.update(vote=vote, repair_invocation_id=call["invocation_id"],
                              repair_request_sha256=call["request_sha256"], repaired_issues=applied)
                result["status"] = check_vote(vote, archive)
        except (ValueError, RuntimeError, KeyError) as exc:
            result.update(status="HELD_REFERENCE_REPAIR_EXECUTION", repair_error=type(exc).__name__)
        result["failed_issues"] = list(fail)
        result["unresolved_issues"] = sorted(fail.keys() - set(result.get("repaired_issues", ())), key=int)
        result["independent_review_status"] = result["status"]
        save_json(receipt, result, immutable=True)
        return result["status"]


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", type=Path, required=True)
    parser.add_argument("--audit", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    matrix, audit, output = (p.resolve() for p in (args.matrix, args.audit, args.output))
    private = Path(git(matrix, "rev-parse", "--show-toplevel")) / "private"
    if (not matrix.is_relative_to(private) or len({matrix, audit, output}) != 3 or not audit.is_relative_to(matrix)
            or not output.is_relative_to(matrix) or output.is_relative_to(audit) or audit.is_relative_to(output)):
        parser.error("audit and output must be distinct private conditions")
    baseline, old_plan = read(matrix / "manifest.json"), read(audit / "plan.json")
    if old_plan["cohort_manifest_sha256"] != file_hash(matrix / "manifest.json") or old_plan["review_model"] != REVIEW_MODEL:
        raise ValueError("AUDIT_CONDITION_OR_COHORT_CHANGED")
    plan = {**old_plan, "execution_commit": git(ROOT, "rev-parse", "HEAD"),
            "parent_audit_plan_sha256": file_hash(audit / "plan.json"), "parent_audit_content_sha256": digest(old_plan),
            "repair_prompt_sha256": digest(PROMPT), "repair_runner_sha256": file_hash(Path(__file__))}
    cases = {c["alias"]: c for c in baseline["cases"] if c["alias"] in baseline["layer2_aliases"]}
    candidates = []
    for alias, item in old_plan["visibility_runs"].items():
        run = Path(item["path"])
        if file_hash(run / "run-manifest.json") != item["manifest_sha256"]:
            raise ValueError("AUDIT_PROJECTION_CHANGED")
        archive, manifest = with_archive(run, cases)
        for label in manifest["checkpoints"]:
            previous = audit / alias / label / "review.json"
            if previous.is_file() and read(previous)["status"] == "HELD_REVIEW_REFERENCE_UNVERIFIED":
                candidates.append((archive, label, previous))
    plan["reference_repair_targets"] = {f"{a.alias}/{label}": file_hash(path) for a, label, path in candidates}
    save_json(output / "plan.json", plan, immutable=True)
    provider = load_boyu_settings(ROOT, default_model=REVIEW_MODEL)

    def work(job):
        archive, label, previous = job
        target = output / archive.alias / label
        try:
            if file_hash(previous) != plan["reference_repair_targets"][f"{archive.alias}/{label}"]:
                raise ValueError("ORIGINAL_AUDIT_CHANGED")
            status = repair_one(target, archive, label, previous, plan, provider)
        except (OSError, KeyError, ValueError, RuntimeError, TypeError) as exc:
            status = "HELD_" + type(exc).__name__
            save_json(target / "mechanical-failure.json", {"status": status}, immutable=True)
        print(json.dumps({"alias": archive.alias, "checkpoint": label, "status": status}), flush=True)

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(work, candidates))


if __name__ == "__main__":
    main()
