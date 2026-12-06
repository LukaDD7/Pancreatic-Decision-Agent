"""Review completed V6 archives against one another using bound clinical anchors."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path

from pancreatic_agent.episode_construction.live import save_json
from pancreatic_agent.episode_construction.runtime import digest
from pancreatic_agent.episode_construction.visibility_live import Archive
from scripts.cohort_construction.model_api import load_boyu_settings

from .run_batch_environment_review import REVIEW_MODEL, ROOT, audit_call
from .run_batch_validation import MODELS, assert_frozen_code, file_hash, git, key, read


PROMPT = """交叉审核多个独立流程从同一患者原始病历提议的管理判断机会。现有列表是待审候选；给出的锚点是可回查的病历原文。依据临床管理问题、事件身份、原文锚点和时序找对应关系。决策时点日级重叠、术式相同、同次住院或相似措辞均不足以确定匹配。区分新管理机会、先前决定的重述、准备执行、术中判断和已采取行动。对时间依据不足的时点保留未定。仅从本次送入的候选和原文得出结论。
返回 JSON，键为 matches、unresolved、unmatched、findings。matches 每项 {members, relation, reason}，members 用候选编号，各候选仅出现一次，至少涉及两个独立流程。relation 为 SAME_POINT（每个流程至多一项）或 POSSIBLE_SPLIT_MERGE。unresolved 每项 {members, reason}，保留可能对应但证据不足的候选，不要求跨流程。unmatched 是没有形成对应的候选编号数组；单边发现不等于临床漏检。三部分覆盖所有候选，每个候选恰出现一次。findings 为 {members, kind, anchors, reason} 数组，kind 为 BOUNDARY、DUPLICATION、OVER_SPLIT、OVER_MERGE、QUESTION_SCOPE、OBSERVED_MANAGEMENT 或 OTHER。anchors 为所列候选提供的原文编号，至少一项。发现没有原文支持时列入未定或说明需要核实。"""

FINDINGS = {"BOUNDARY", "DUPLICATION", "OVER_SPLIT", "OVER_MERGE", "QUESTION_SCOPE", "OBSERVED_MANAGEMENT", "OTHER"}


def review_input(archives):
    nodes, bindings = {}, {}
    for i, archive in enumerate(archives, 1):
        final = archive.read("cp-construction-experiment")["final"]["items"]
        for cp, item in zip(archive.checkpoints.values(), final, strict=True):
            item = item if isinstance(item, dict) else {}
            ref = f"P{len(nodes) + 1}"
            anchors = {f"{ref}E{n}": anchor for n, anchor in enumerate(archive.anchor_context[cp.label], 1)}
            nodes[ref] = {"流程": f"R{i}", "管理问题": cp.decision_question, "模型描述的诊疗情境": item.get("clinical_phase"),
                          "时点": cp.boundary_raw, "时间精度": cp.boundary.precision if cp.boundary else None,
                          "时点理由": cp.time_basis, "模型提议的已记载管理判断": item.get("observed_management"),
                          "原文锚点": {k: {"引文": a["quote"], "类型": archive.pool.sources[a["source_handle"]].clinical_source_type}
                                       for k, a in anchors.items()}}
            bindings[ref] = {"archive": str(archive.path), "archive_hashes": archive.hashes,
                             "model": archive.config["model"], "label": cp.label, "anchors": anchors}
    return nodes, bindings


def valid_review(vote, nodes):
    def members(row):
        refs = row["members"]
        return isinstance(refs, list) and refs and len(set(refs)) == len(refs) and set(refs) <= nodes.keys()

    try:
        if set(vote) != {"matches", "unresolved", "unmatched", "findings"} or not all(isinstance(v, list) for v in vote.values()):
            return False
        represented = list(vote["unmatched"])
        for row in vote["matches"]:
            if not members(row) or not row["reason"].strip():
                return False
            runs = {nodes[ref]["流程"] for ref in row["members"]}
            relation = row["relation"]
            if len(runs) < 2 or relation not in {"SAME_POINT", "POSSIBLE_SPLIT_MERGE"}:
                return False
            if relation == "SAME_POINT" and len(runs) != len(row["members"]):
                return False
            represented.extend(row["members"])
        for row in vote["unresolved"]:
            if not members(row) or not row["reason"].strip():
                return False
            represented.extend(row["members"])
        if len(represented) != len(nodes) or set(represented) != nodes.keys():
            return False
        for row in vote["findings"]:
            if not members(row) or row["kind"] not in FINDINGS or not row["reason"].strip():
                return False
            eligible = {k for ref in row["members"] for k in nodes[ref]["原文锚点"]}
            if not isinstance(row["anchors"], list) or not row["anchors"] or not set(row["anchors"]) <= eligible:
                return False
        return True
    except (KeyError, AttributeError, TypeError):
        return False


def review(output, archives, provider, plan):
    reference = archives[0]
    target = output / reference.alias
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (target / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = target / "review.json"
        if path.is_file():
            return read(path)["status"]
        if (target / "runs.sqlite3").exists():
            return "HELD_EXISTING_REVIEW_LEDGER"
        nodes, bindings = review_input(archives)
        payload = {"候选": nodes}
        outcome = {"clinical_status": "DEVELOPMENT_PROVISIONAL", "review_model": REVIEW_MODEL,
                   "bindings": bindings, "input_sha256": digest(payload), "status": "HELD_REVIEW"}
        try:
            raw, call = audit_call(reference, next(iter(reference.checkpoints)), target, provider, plan, payload,
                                   stage="batch-construction-comparison", prompt=PROMPT)
            vote = json.loads(raw)
            outcome.update(vote=vote, invocation_id=call["invocation_id"], request_sha256=call["request_sha256"])
            outcome["status"] = "MODEL_REVIEWED" if valid_review(vote, nodes) else "HELD_REVIEW_CITATIONS_OR_COVERAGE"
        except (OSError, ValueError, RuntimeError, TypeError) as exc:
            outcome["issue"] = type(exc).__name__
        save_json(path, outcome, immutable=True)
        return outcome["status"]


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--alias", action="append", help="Limit a new review condition to specified frozen cases")
    args = parser.parse_args()
    matrix, output = args.matrix.resolve(), args.output.resolve()
    private = Path(git(matrix, "rev-parse", "--show-toplevel")) / "private"
    if not matrix.is_relative_to(private) or output == matrix or not output.is_relative_to(matrix):
        parser.error("use a separate condition inside the private matrix")
    cohort = read(matrix / "manifest.json")
    conditions = {m: [matrix] for m in MODELS}
    for model, name in (("kimi-k3.1-pro", "kimi-compat"), ("z-ai/glm-5.3", "glm-compat")):
        path = matrix / name
        manifest = read(path / "manifest.json")
        assert_frozen_code(path / "code", manifest)
        if manifest["cases"] != cohort["cases"]:
            raise ValueError("COMPATIBILITY_COHORT_MISMATCH")
        conditions[model].append(path)
    assert_frozen_code(matrix / "code", cohort)
    jobs, selected = [], {}
    for case in cohort["cases"]:
        alias = case["alias"]
        if args.alias and alias not in args.alias:
            continue
        archives = []
        for model, attempts in conditions.items():
            for attempt in attempts:
                receipt = attempt / "a1" / alias / key(model) / "construction/receipt.json"
                if not receipt.is_file() or (row := read(receipt))["exit_code"] != 0 or not row["run_dir"]:
                    continue
                archive = Archive(Path(row["run_dir"]))
                if (archive.alias != alias or archive.config["model"] != model
                        or archive.ingress["delivery_file_sha256"] != case["delivery_sha256"]):
                    raise ValueError("CONSTRUCTION_REVIEW_ARCHIVE_MISMATCH")
                if archive.checkpoints:
                    archives.append(archive)
                break
        if len(archives) >= 2:
            jobs.append(archives)
            selected[alias] = [{"archive": str(a.path), "hashes": a.hashes, "model": a.config["model"]} for a in archives]
    plan = {"execution_commit": git(ROOT, "rev-parse", "HEAD"), "cohort_sha256": file_hash(matrix / "manifest.json"),
            "review_model": REVIEW_MODEL, "prompt_sha256": digest(PROMPT), "archives": selected}
    save_json(output / "plan.json", plan, immutable=True)
    provider = load_boyu_settings(ROOT, default_model=REVIEW_MODEL)

    def work(archives):
        result = review(output, archives, provider, plan)
        print(json.dumps({"alias": archives[0].alias, "models": len(archives), "status": result}), flush=True)

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(work, jobs))


if __name__ == "__main__":
    main()
