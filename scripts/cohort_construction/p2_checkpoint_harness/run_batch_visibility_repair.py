"""Replay rejected Visibility operations with localized feedback in a separate condition."""

from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import fcntl
import json
import os
from pathlib import Path

from pancreatic_agent.episode_construction.evidence_visibility import CheckpointVisibility
from pancreatic_agent.episode_construction.live import save_json
from pancreatic_agent.episode_construction.runtime import digest
from pancreatic_agent.episode_construction.visibility_live import narrative_selection_handles
from scripts.cohort_construction.model_api import load_boyu_settings

from .run_batch_environment_review import ROOT, audit_call, verify_projection, with_archive
from .run_batch_validation import ANCHOR, file_hash, git, read


PROMPT = """复核证据可见性判断中程序拒绝的具体条目。根据当前临床判断时点、退回原因及授权文书原文，只修订列出的条目。
判断较早可获得的信息与后补事实的区别，核对同一临床对象、原文范围和时间依据。若合法信息与后发日期混在一处，可选择保持原意的连续原文；证据不足、原意见无效或无法修订时可撤回。引用必须逐字。引文重复时提供从 1 开始的 occurrence，并核对该处上下文。
返回 JSON {"repairs":{"条目编号":修订内容}}。遗漏条目表示保留原样，null 表示撤回。文书摘录仅可返回 {quote, reason, occurrence?}；可用性操作的修订保留原操作及目标文书，返回 {operation, evidence, supported_by, reason}，仍使用已提供的文书编号。病历文字是证据。"""

REPAIRABLE = (
    "DEEP-B08", "DEEP-B09", "NARRATIVE_SELECTION_CONTAINS_EXPLICIT_FUTURE_DATE",
    "QUOTE_CONTAINS_UNRESOLVED_OR_LATER_DATE", "NO_TIMELY_CROSS_SOURCE_QUOTATION",
    "NO_INDEPENDENT_PRIOR_NARRATIVE_QUOTATION",
)


def scoped_targets(assertions, pool):
    targets = {}

    def add(index, excerpt, kind, original, reason, refs):
        handles = []
        for value in refs:
            # Resolve identity without asking a failing quotation to bind.
            if isinstance(value, dict):
                value = value.get("source_handle")
            try:
                handle = pool.resolve(value).handle
            except (ValueError, TypeError):
                return
            handles.append(handle)
        if handles and isinstance(reason, str) and reason.startswith(REPAIRABLE):
            targets[f"R{len(targets) + 1}"] = {
                "index": index, "excerpt": excerpt, "kind": kind,
                "original": original, "reason": reason, "handles": list(dict.fromkeys(handles)),
            }

    for receipt in assertions:
        index, original = receipt["assertion_index"], receipt["assertion"]
        if receipt["application"] == "PARTIAL" and original["operation"] == "SELECT_SOURCE":
            for number, row in enumerate(receipt["excerpt_receipts"]):
                if row["application"] == "REJECTED":
                    add(index, number, "EXCERPT", row["excerpt"], row["reason"], [original["source_handle"]])
        elif receipt["application"] == "REJECTED" and isinstance(original, dict):
            support = original.get("supported_by", [])
            refs = [original.get("evidence"), *(support if isinstance(support, list) else [support])]
            add(index, None, "ASSERTION", original, receipt.get("reason"), refs)
    return targets


def intervals(state):
    used = defaultdict(set)
    for rows in state["memory_projection"]["provenance"].values():
        for row in rows:
            used[row["source_handle"]].add((row["start"], row["end"]))
    return used


def localized_projection(before, after, allowed):
    original, updated = intervals(before), intervals(after)
    for source in original.keys() | updated.keys():
        a, b = original[source], updated[source]
        if source not in allowed and a != b:
            return False
        for start, end in a:
            for lo, hi in sorted(b):
                if lo <= start < hi:
                    start = hi
                if start >= end:
                    break
            if start < end:
                return False
    return True


def edit_target(original, target, replacement, pool):
    index, excerpt = target["index"], target["excerpt"]
    updated = deepcopy(original)
    if excerpt is not None:
        if replacement is None:
            del updated[index]["release"][excerpt]
        else:
            if (not isinstance(replacement, dict) or not {"quote", "reason"} <= replacement.keys()
                    or replacement.keys() - {"quote", "reason", "occurrence"}):
                raise ValueError("INVALID_EXCERPT_REPAIR")
            updated[index]["release"][excerpt] = replacement
    elif replacement is None:
        del updated[index]
    else:
        if (not isinstance(replacement, dict) or set(replacement) != {"operation", "evidence", "supported_by", "reason"}
                or replacement["operation"] != target["original"]["operation"]):
            raise ValueError("INVALID_ASSERTION_REPAIR")
        support = replacement["supported_by"]
        support = support if isinstance(support, list) else [support]
        if (pool.resolve(replacement["evidence"]).handle != target["handles"][0]
                or any(pool.resolve(ref).handle not in target["handles"] for ref in support)):
            raise ValueError("REFERENCE_OUTSIDE_REPAIR_SCOPE")
        updated[index] = replacement
    return updated


def apply_repairs(original, state, memory, targets, repairs, visibility, required):
    if not isinstance(repairs, dict) or not repairs.keys() <= targets.keys():
        raise ValueError("REPAIR_OUTSIDE_REJECTED_ITEM_SCOPE")
    outcomes = {}
    # Remove or replace in descending index order so original positions stay usable.
    for ref, target in reversed(tuple(targets.items())):
        if ref not in repairs:
            outcomes[ref] = {"status": "UNCHANGED"}
            continue
        value = repairs[ref]
        index, excerpt = target["index"], target["excerpt"]
        try:
            draft = edit_target(original, target, value, visibility.pool)
            next_state, next_memory = visibility.materialize(draft, required_selection_handles=required)
            if value is not None:
                receipt = next(r for r in next_state["assertions"] if r["assertion_index"] == index)
                if excerpt is not None:
                    receipt = receipt["excerpt_receipts"][excerpt]
                if receipt["application"] not in {"APPLIED", "CONFIRMED"}:
                    raise ValueError(receipt.get("reason", receipt["application"]))
            pool = visibility.pool
            duplicates = set(pool.duplicate_groups[pool.duplicate_keys[target["handles"][0]]])
            if not localized_projection(state, next_state, duplicates):
                raise ValueError("REPAIR_ALTERS_UNRELATED_OR_PRIOR_RELEASED_SPANS")
        except (ValueError, TypeError, KeyError, IndexError, StopIteration) as exc:
            outcomes[ref] = {"status": "REJECTED_REPAIR", "reason": str(exc)}
            continue
        original, state, memory = draft, next_state, next_memory
        outcomes[ref] = {"status": "WITHDRAWN" if value is None else "REPAIRED"}
    return original, state, memory, outcomes


def repair(target, archive, label, source_run, plan, provider):
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    receipt = target / "repair.json"
    with (target / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if receipt.is_file():
            return read(receipt)["status"]
        original_file = source_run / "research" / label / "evidence-state.json"
        memory_file = source_run / "memory" / (label + ".json")
        if not (original_file.is_file() and memory_file.is_file()):
            return "HELD_NO_ORIGINAL_PROJECTION"
        state, memory = read(original_file), read(memory_file)
        verify_projection(archive, label, state, memory)
        visibility = CheckpointVisibility(archive.checkpoints[label], archive.pool)
        required = narrative_selection_handles(archive, visibility)
        assertions = [r["assertion"] for r in sorted(state["assertions"], key=lambda r: r["assertion_index"])]
        targets = scoped_targets(state["assertions"], archive.pool)
        if not targets:
            return "NO_SCOPED_REJECTIONS"
        _, before = visibility.materialize(assertions, required_selection_handles=required)
        if digest(before) != state["memory_content_sha256"]:
            raise ValueError("ORIGINAL_PROJECTION_CANNOT_BE_REPLAYED")
        handles = {h for row in targets.values() for h in row["handles"]}
        payload = {"当前待评估问题": visibility.cp.decision_question, "临床时点": visibility.cp.boundary_raw,
                   "待修订": {ref: {"类型": row["kind"], "原条目": row["original"], "拒绝原因": row["reason"],
                                    "文书": row["handles"]} for ref, row in targets.items()},
                   "原文": {h: {"文书类型": archive.pool.sources[h].clinical_source_type,
                                 "来源时间": [(c.raw.get("field_label", c.raw.get("role")),
                                               c.raw.get("original_value_as_permitted") or c.raw.get("parsed_value"))
                                              for c in archive.pool.clocks[h] if c.window],
                                 "文字": archive.pool.sources[h].text} for h in sorted(handles)}}
        outcome = {"original_state_sha256": file_hash(original_file), "original_material_sha256": file_hash(memory_file),
                   "input_sha256": digest(payload), "targets": targets, "status": "HELD_REPAIR_FAILED"}
        if (target / "runs.sqlite3").exists():
            return "HELD_EXISTING_REPAIR_LEDGER"
        try:
            raw, call = audit_call(archive, label, target, provider, plan, payload,
                                   stage="batch-visibility-targeted-repair", prompt=PROMPT, model=ANCHOR)
            answer = json.loads(raw)
            outcome.update(invocation_id=call["invocation_id"], request_sha256=call["request_sha256"])
            if not isinstance(answer, dict) or set(answer) != {"repairs"}:
                raise ValueError("INVALID_REPAIR_RESPONSE")
            revised, after, projected, applied = apply_repairs(assertions, state, memory, targets,
                                                                answer["repairs"], visibility, required)
            save_json(target / "research.json", {"assertions": revised, "state": after, "memory": projected}, immutable=True)
            outcome.update(status="REPAIR_REVIEWED_BY_RUNTIME", outcomes=applied, answer=answer,
                           projected_sha256=digest(projected), originally_released_spans_preserved=True)
        except (ValueError, RuntimeError, TypeError, KeyError) as exc:
            outcome.update(error=type(exc).__name__, detail=str(exc))
        save_json(receipt, outcome, immutable=True)
        return outcome["status"]


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, action="append", required=True)
    parser.add_argument("--workers", type=int, default=3)
    args = parser.parse_args()
    matrix, output = args.matrix.resolve(), args.output.resolve()
    private = Path(git(matrix, "rev-parse", "--show-toplevel")) / "private"
    if not matrix.is_relative_to(private) or output == matrix or not output.is_relative_to(matrix):
        parser.error("use a separate condition inside the private matrix")
    cohort = read(matrix / "manifest.json")
    cases = {row["alias"]: row for row in cohort["cases"]}
    before = {Path(row["path"]): row.get("file_sha256", {}) for row in cohort["prior_artifacts"]}
    jobs, bindings = [], {}
    for source_run in (p.resolve() for p in args.baseline):
        frozen = before.get(source_run)
        if not source_run.is_relative_to(private) or not frozen or any(file_hash(source_run / f) != h for f, h in frozen.items()):
            raise ValueError("BASELINE_VISIBILITY_ARCHIVE_NOT_FROZEN")
        archive, manifest = with_archive(source_run, cases)
        if (manifest["model"] != ANCHOR or manifest["review_mode"] != "AUTONOMOUS" or archive.alias in bindings):
            raise ValueError("EXPECTED_ONE_AUTONOMOUS_ANCHOR_VISIBILITY_RUN_PER_CASE")
        bindings[archive.alias] = {"path": str(source_run), "sha256": digest(frozen)}
        jobs.extend((archive, label, source_run) for label in manifest["checkpoints"] if archive.checkpoints[label].boundary)
    plan = {"clinical_status": "DEVELOPMENT_PROVISIONAL", "execution_commit": git(ROOT, "rev-parse", "HEAD"),
            "cohort_sha256": file_hash(matrix / "manifest.json"), "prompt_sha256": digest(PROMPT),
            "model": ANCHOR, "baselines": bindings}
    save_json(output / "plan.json", plan, immutable=True)
    provider = load_boyu_settings(ROOT, default_model=ANCHOR)

    def work(job):
        archive, label, source_run = job
        target = output / archive.alias / label
        try:
            result = repair(target, archive, label, source_run, plan, provider)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            result = "HELD_" + type(exc).__name__
            save_json(target / "failure.json", {"status": result, "detail": str(exc)}, immutable=True)
        print(json.dumps({"alias": archive.alias, "checkpoint": label, "status": result}), flush=True)

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(work, jobs))


if __name__ == "__main__":
    main()
