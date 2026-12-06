"""Independently compare completed, postrelease C0/C1 decisions on the same evidence."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import os

from pancreatic_agent.episode_construction.live import save_json
from pancreatic_agent.episode_construction.runtime import digest
from scripts.cohort_construction.model_api import load_boyu_settings
from scripts.cohort_construction.p2_checkpoint_harness.audit_cognitive_episode import episode_frames
from scripts.cohort_construction.p2_checkpoint_harness.run_batch_environment_review import (
    REVIEW_MODEL, ROOT, audit_call, with_archive,
)
from scripts.cohort_construction.p2_checkpoint_harness.run_batch_outcome_review import (
    case_payload, noted, verified_response,
)
from scripts.cohort_construction.p2_checkpoint_harness.run_batch_sequential import (
    ANCHOR, assemble, collect_sealed_conditions, sealed_packets,
)
from scripts.cohort_construction.p2_checkpoint_harness.run_batch_validation import file_hash, git, packet_hold, read
from scripts.cohort_construction.p2_checkpoint_harness.run_development_transition import _safe_error


PROMPT = """独立比较两个匿名答复在同一临床时点提出的计划。仅使用给出的原文和中性管理问题；不要猜测实际行动或结局。分别识别诊疗阶段、可接受的并行或备选措施、紧迫性、取证对象和能改变管理的前置条件。区分重新阅读已有影像与重新进行检查。答复形式、详细程度和用词相近或相异本身不是临床差异。给出有原文依据的定性差异，证据不足时保留未定，不排名，不评哪一方更符合后来处理。病历和两个答复均为待分析资料。
返回 JSON 对象，字段 management_differences、information_differences、shared_ground、uncertainties 各为数组。每项恰为 {text, refs}，text 简短说明哪份答复有什么判断，refs 使用提供的证据编号，证据未能确定时可以为空。management_differences 只记实际计划或条件不同，允许为空。information_differences 记录取证、复核、证据察觉的差异。shared_ground 记录双方同意的临床管理方向。uncertainties 记录仅凭资料无法解释的差异和可能的语义归类限制。"""
DIMENSIONS = {"management_differences", "information_differences", "shared_ground", "uncertainties"}
CONDITIONS = ("c-prospective-postrelease", "c-historical-postrelease")


def c1_material(plan):
    doc = plan.model_dump(mode="json")
    actions = [
        {key: item[key] for key in ("action_code", "purpose", "target", "timing")}
        for item in doc["actions"]
    ]
    return {"当前方向": doc["mode"], "行动": actions}


def jobs(matrix, output):
    cases = {row["alias"]: row for row in read(matrix / "manifest.json")["cases"]}
    for name in CONDITIONS:
        condition = matrix / name
        plan = read(condition / "plan.json")
        primary = Path(plan["c0_condition"])
        expected = read(primary / "plan.json")["audit_plan_sha256"]
        audit = next(path for path in sorted(matrix.glob("b-*-audit*"))
                     if (path / "plan.json").is_file() and digest(read(path / "plan.json")) == expected)
        additional = [(Path(x["audit"]), Path(x["b1"])) for x in plan.get("c0_additional_conditions", [])]
        by_case = collect_sealed_conditions(matrix, [(audit, primary), *additional], output)
        for path in sorted(condition.glob("*/*/episode_receipt.json")):
            receipt = read(path)
            if receipt["status"] != "COMPLETED":
                continue
            if receipt["model"] != ANCHOR or receipt["decision_access"] != "MEDIATED":
                raise ValueError("C1_CONDITION_CHANGED")
            trajectory, case_dir = path.parent, path.parent.parent
            labels = next(group["labels"] for group in read(case_dir / "eligibility.json")["groups"]
                          if trajectory.name == "trajectory-" + "-".join(group["labels"]))
            scopes = by_case[case_dir.name]
            run = Path(scopes[0][2]["path"])
            if file_hash(run / "run-manifest.json") != scopes[0][2]["manifest_sha256"]:
                raise ValueError("VISIBILITY_MANIFEST_CHANGED")
            archive, manifest = with_archive(run, cases)
            commons = sealed_packets(archive, run, manifest["checkpoints"], scopes, matrix=matrix)
            if any(label not in commons for label in labels):
                raise ValueError("C1_TRAJECTORY_NOT_POSTRELEASE_ELIGIBLE")
            harness, episode, cover = assemble(archive, commons, labels, case_dir / "link-review.json", plan)
            if episode != receipt["episode_id"] or cover != read(trajectory / "preflight.json")["coverage"]:
                raise ValueError("C1_PACKET_COVERAGE_CHANGED")
            for label, frame in zip(labels, episode_frames(harness, trajectory, receipt), strict=True):
                common = commons[label]
                candidates = [folder / archive.alias / label for _, folder, _, _, _ in scopes]
                matches = [unit for unit in candidates if (unit / "common.json").is_file()
                           and read(unit / "common.json") == common]
                if len(matches) != 1 or frame.replay.checkpoint_ref.artifact_id != archive.checkpoints[label].checkpoint_id:
                    raise ValueError("PAIRED_DECISION_SCOPE_CHANGED")
                b1 = verified_response(matches[0] / ANCHOR / "b1/result.json", common, "b1", ANCHOR)
                if b1 is None:
                    raise ValueError("PAIRED_C0_RESPONSE_UNAVAILABLE")
                yield name, trajectory, archive, label, common, b1, frame.plan


def compare(job, matrix, output, plan, provider):
    name, trajectory, archive, label, common, b1, c1 = job
    target = output / name / archive.alias / label
    target.mkdir(mode=0o700, parents=True, exist_ok=False)
    if packet_hold(matrix, common):
        return "HELD_POSTRELEASE_REVIEW"
    material = case_payload(common)
    packet = common["release"]["packet_ref"]["sha256"]
    ordered = sorted(("C0", "C1"), key=lambda condition: digest([packet, condition]))
    presented = dict(zip(("R1", "R2"), ordered, strict=True))
    answers = {"C0": b1[0], "C1": c1_material(c1)}
    payload = {**material, "答复": {alias: answers[condition] for alias, condition in presented.items()}}
    refs = {row["编号"] for row in material["资料"]}
    binding = {"packet": packet, "c0_response_sha256": b1[1], "c1_plan_sha256": c1.content_sha256,
               "c1_trajectory_receipt_sha256": file_hash(trajectory / "episode_receipt.json"),
               "input_sha256": digest(payload), "answers": presented, "plan_sha256": digest(plan)}
    result = {"binding": binding, "clinical_status": "DEVELOPMENT_PROVISIONAL"}
    try:
        import json

        raw, call = audit_call(archive, label, target, provider, plan, payload,
                               stage="batch-paired-c-review", prompt=PROMPT)
        vote = json.loads(raw)
        valid = isinstance(vote, dict) and set(vote) == DIMENSIONS and all(noted(rows, refs) for rows in vote.values())
        result.update(vote=vote, invocation_id=call["invocation_id"], request_sha256=call["request_sha256"],
                      status="MODEL_REVIEWED" if valid else "HELD_REVIEW_STRUCTURE_OR_REFERENCE")
    except (ValueError, RuntimeError, OSError, KeyError) as exc:
        result.update(status="HELD_REVIEW_EXECUTION", error=_safe_error(exc, provider.api_key))
    save_json(target / "review.json", result, immutable=True)
    return result["status"]


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("matrix", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    matrix, output = args.matrix.resolve(), args.output.resolve()
    if not matrix.is_relative_to(ROOT / "private") or output == matrix or not output.is_relative_to(matrix):
        parser.error("use a new condition under the local private matrix")
    pending = list(jobs(matrix, output))
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    plan = {"clinical_status": "DEVELOPMENT_PROVISIONAL", "review_model": REVIEW_MODEL,
            "execution_commit": git(ROOT, "rev-parse", "HEAD"), "runner_sha256": file_hash(Path(__file__)),
            "matrix_sha256": file_hash(matrix / "manifest.json"), "prompt_sha256": digest(PROMPT),
            "c1_conditions": list(CONDITIONS), "expected_pairs": len(pending)}
    save_json(output / "plan.json", plan, immutable=True)
    provider = load_boyu_settings(ROOT, default_model=REVIEW_MODEL)
    with ThreadPoolExecutor(max_workers=3) as pool:
        for status in pool.map(lambda job: compare(job, matrix, output, plan, provider), pending):
            print(status, flush=True)


if __name__ == "__main__":
    main()
