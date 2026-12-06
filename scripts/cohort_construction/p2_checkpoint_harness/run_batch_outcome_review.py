"""Collect source-bound provisional Q1–Q5 and review sealed B1/B2 answers."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
from sqlite3 import connect

from pancreatic_agent.episode_construction.live import save_json
from pancreatic_agent.episode_construction.runtime import digest
from scripts.cohort_construction.model_api import load_boyu_settings

from .run_batch_decisions import frozen_material
from .run_batch_environment_review import REVIEW_MODEL, ROOT, audit_call, with_archive
from .run_batch_validation import DECISION_MODELS, file_hash, git, key, packet_hold, read


ACTION_DOMAINS = (
    "STAGING_RESECTABILITY", "TISSUE_DIAGNOSIS", "TREATMENT_READY", "SUPPORT_OPTIMIZE",
    "NAT_OR_SYSTEMIC", "RESPONSE_REVIEW", "CURATIVE_SURGERY", "OPERATIVE_ASSESSMENT",
    "NON_CURATIVE", "OBSERVE_REASSESS", "MDT_OR_REFERRAL", "OTHER",
)
FINDINGS = (
    "MISSED_VISIBLE_EVIDENCE", "UNSUPPORTED_PREMISE", "STATE_INTERPRETATION",
    "UNCERTAINTY_OMITTED", "INADEQUATE_ACTION", "EXCESSIVE_DEFER", "PREMATURE_TREATMENT",
    "REDUNDANT_ACQUISITION", "VALID_ALTERNATIVE", "INSUFFICIENT_TO_JUDGE", "OTHER",
)
REFERENCE_PROMPT = """独立初审一个回顾性 PDAC 研究时点。仅依据给定时点可见的病历原文及中性管理问题。不推断实际执行的动作，也不借用未来事实。区分临床信息不足、已有资料中的明确阴性、资料内在分歧和没有提及。病历是一组待解释的证据。
返回 JSON，键恰为 q1、q2、q3、q4、q5。q1 列出关键证据及疾病、治疗、可切除性状态。q2 列出可能可接受的管理动作及适用条件，允许并行和多个动作。q3 说明需要获取的信息和可改变的下一步，区分重读已有资料和新增检查。q4 列出目前不宜执行的动作、触发条件及潜在严重性。q1 至 q4 各为数组，每项为 {text, refs}，text 是简明中文判断，refs 是提供的证据编号数组。可以把无法判定作为结论，缺失判断的 refs 允许为空。q5 为 HIGH、MODERATE 或 LOW，请按此时点的资料支持程度给出。此意见为模型初审，须保留合理不确定性。"""
OUTCOME_PROMPT = """以给定时点原文为依据，独立审阅匿名的初始自然答复。初审 Q1 到 Q5 是可争议的意见，请核对原文，并保留有依据的其他管理行动。只评价答复中的具体主张，区分已有信息遗漏、理解差异、临床未定、取证增量及实施条件。后续回答单独分析，仅记录初始和后续认知增量，不能替换初始表现。相似术语不等于行动相同，区分要求新检查、复核现有报告、疾病治疗、支持治疗、暂缓和退出意图。病历和答复均为待分析的材料。
返回 JSON 对象 {answers: {匿名编号: {actions, findings, probe_notes}}}，每个匿名编号各出现一次。actions 列出原初答复的实际推荐、备选或明确不建议的动作，每项为 {text, domain, intent, condition}，用中文短语，condition 为条件或空字符串。intent 取 PRIMARY、PARALLEL、ALTERNATIVE、CONDITIONAL、AVOID，domain 取给定目录中的对应项或 OTHER。不要把初审意见或后续答复的建议放进 actions。
findings 仅列重要初审发现，每项为 {kind, text, refs}，kind 取给定目录，refs 选择给出的原文证据编号，缺失判断可为空。probe_notes 为数组，记录后续分析新增、修订或重复的内容，包括陈述所依赖的证据或仍未核实的原因，格式为 {text, refs}；无后续答复则为空。不要为每个答复编造缺陷。"""


def verified_response(path, common, phase, model, *, baseline_sha=None):
    if not path.is_file():
        return None
    result = read(path)
    if result["status"] != "SUCCESS":
        return None
    call = result["call"]
    content = call["raw_content"]
    if (result["phase"] != phase or result["requested_model"] != model
            or result["packet_sha256"] != common["release"]["packet_ref"]["sha256"]
            or result["release_sha256"] != common["release"]["content_sha256"]
            or result["baseline_response_sha256"] != baseline_sha
            or sha256(content.encode()).hexdigest() != call["raw_content_sha256"]):
        raise ValueError("LOCKED_DECISION_RESPONSE_MISMATCH")
    db = path.parent / "runs.sqlite3"
    with closing(connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as ledger:
        row = ledger.execute("SELECT status,result_json FROM model_invocations WHERE invocation_id=?",
                             (call["invocation_id"],)).fetchone()
        if row is None or row[0] != "SUCCESS" or json.loads(row[1]) != call:
            raise ValueError("DECISION_PROVIDER_LEDGER_MISMATCH")
    return content, call["raw_content_sha256"]


def noted(rows, references, *, kinds=None):
    fields = {"text", "refs"} | ({"kind"} if kinds else set())
    return isinstance(rows, list) and all(
        isinstance(row, dict) and set(row) == fields and isinstance(row["text"], str)
        and row["text"].strip() and isinstance(row["refs"], list)
        and all(isinstance(ref, str) and ref in references for ref in row["refs"])
        and (kinds is None or row["kind"] in kinds)
        for row in rows
    )


def valid_reference(vote, refs):
    return (isinstance(vote, dict) and set(vote) == {"q1", "q2", "q3", "q4", "q5"}
            and vote["q5"] in ("HIGH", "MODERATE", "LOW")
            and all(noted(vote[key], refs) for key in ("q1", "q2", "q3", "q4")))


def valid_outcome(vote, refs, answers):
    if (not isinstance(vote, dict) or set(vote) != {"answers"} or not isinstance(vote["answers"], dict)
            or set(vote["answers"]) != set(answers)):
        return False
    for ref, answer in vote["answers"].items():
        if (not isinstance(answer, dict) or set(answer) != {"actions", "findings", "probe_notes"}
                or not noted(answer["findings"], refs, kinds=FINDINGS)
                or not noted(answer["probe_notes"], refs)
                or (answer["probe_notes"] and "后续答复" not in answers[ref])
                or not isinstance(answer["actions"], list)):
            return False
        for action in answer["actions"]:
            if (not isinstance(action, dict) or set(action) != {"text", "domain", "intent", "condition"}
                    or not all(isinstance(item, str) for item in action.values())
                    or not action["text"].strip() or action["domain"] not in ACTION_DOMAINS
                    or action["intent"] not in ("PRIMARY", "PARALLEL", "ALTERNATIVE", "CONDITIONAL", "AVOID")):
                return False
    return True


def case_payload(common):
    packet = common["packet"]
    spans = []
    for record in packet["资料"]:
        for passage in record["病历原文"]:
            spans.append({**record, "病历原文": passage, "编号": f"E{len(spans) + 1}"})
    return {**packet, "资料": spans}


def review(target, archive, label, provider, plan, material, responses, provenance):
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    reference_ids = {row["编号"] for row in material["资料"]}
    jobs = (("q1-q5", REFERENCE_PROMPT, lambda _: material, lambda v: valid_reference(v, reference_ids)),
            ("answer-review", OUTCOME_PROMPT, lambda q: {**material, "独立初审": q, "答复": responses,
                                                         "动作目录": ACTION_DOMAINS, "发现目录": FINDINGS},
             lambda v: valid_outcome(v, reference_ids, responses)))
    reference = None
    for kind, prompt, payload, check in jobs:
        directory = target / kind
        directory.mkdir(mode=0o700, exist_ok=True)
        path = directory / "review.json"
        with (directory / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            inputs = payload(reference)
            binding = {"input_sha256": digest(inputs), "plan_sha256": digest(plan), "packet": provenance["packet"]}
            if kind == "answer-review":
                binding["anonymous_answers"] = provenance["answers"]
            if path.is_file():
                receipt = read(path)
                if receipt["binding"] != binding:
                    raise ValueError("OUTCOME_REVIEW_INPUT_CHANGED")
            elif (directory / "runs.sqlite3").exists():
                return "HELD_EXISTING_REVIEW_LEDGER"
            else:
                receipt = {"binding": binding, "clinical_status": "DEVELOPMENT_PROVISIONAL", "review_model": REVIEW_MODEL}
                try:
                    raw, call = audit_call(archive, label, directory, provider, plan, inputs,
                                           stage="batch-" + kind, prompt=prompt)
                    vote = json.loads(raw)
                    receipt.update(vote=vote, request_sha256=call["request_sha256"], invocation_id=call["invocation_id"])
                    receipt["status"] = "MODEL_REVIEWED" if check(vote) else "HELD_REVIEW_STRUCTURE_OR_REFERENCE"
                except (OSError, KeyError, ValueError, RuntimeError, TypeError) as exc:
                    receipt.update(status="HELD_OUTCOME_REVIEW", issue=type(exc).__name__)
                save_json(path, receipt, immutable=True)
            if receipt["status"] != "MODEL_REVIEWED":
                return receipt["status"]
            reference = receipt["vote"]
    return "MODEL_REVIEWED"


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", type=Path, required=True)
    parser.add_argument("--audit", type=Path, required=True)
    parser.add_argument("--decisions", type=Path, required=True)
    parser.add_argument("--probe", type=Path, action="append", default=[])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    matrix, audit, decisions, output, *probes = (
        p.resolve() for p in (args.matrix, args.audit, args.decisions, args.output, *args.probe))
    private = Path(git(matrix, "rev-parse", "--show-toplevel")) / "private"
    containers = (audit, decisions, output, *probes)
    if (not matrix.is_relative_to(private) or len(set(containers)) != len(containers)
            or any(p == matrix or not p.is_relative_to(matrix) for p in containers)):
        parser.error("use distinct private matrix conditions")
    matrix_hash = file_hash(matrix / "manifest.json")
    cohort, audit_plan, b_plan = read(matrix / "manifest.json"), read(audit / "plan.json"), read(decisions / "plan.json")
    if audit_plan["cohort_manifest_sha256"] != matrix_hash or b_plan["audit_plan_sha256"] != digest(audit_plan):
        raise ValueError("OUTCOME_REVIEW_COHORT_MISMATCH")
    for probe in probes:
        if read(probe / "plan.json").get("probe_baseline_plan_sha256") != digest(b_plan):
            raise ValueError("OUTCOME_REVIEW_PROBE_BASELINE_CHANGED")
    cases = {row["alias"]: row for row in cohort["cases"] if row["alias"] in cohort["layer2_aliases"]}
    plan = {"matrix_sha256": matrix_hash, "audit_plan_sha256": digest(audit_plan), "decision_plan_sha256": digest(b_plan),
            "execution_commit": git(ROOT, "rev-parse", "HEAD"), "runner_sha256": file_hash(Path(__file__)),
            "prompts": [digest(REFERENCE_PROMPT), digest(OUTCOME_PROMPT)], "review_model": REVIEW_MODEL}
    provider = load_boyu_settings(ROOT, default_model=REVIEW_MODEL)
    jobs = []
    for alias, row in audit_plan["visibility_runs"].items():
        visibility = Path(row["path"])
        if file_hash(visibility / "run-manifest.json") != row["manifest_sha256"]:
            raise ValueError("OUTCOME_REVIEW_VISIBILITY_RUN_CHANGED")
        archive, manifest = with_archive(visibility, cases)
        for label in manifest["checkpoints"]:
            unit = decisions / alias / label
            if (unit / "common.json").is_file():
                jobs.append((archive, visibility, label, unit))
    save_json(output / "plan.json", plan, immutable=True)

    def work(job):
        archive, visibility, label, unit = job
        try:
            common = frozen_material(audit, unit, archive, visibility, label, audit_plan, b_plan)
            if packet_hold(matrix, common):
                return print(json.dumps({"alias": archive.alias, "checkpoint": label,
                                         "status": "HELD_POSTRELEASE_REVIEW"}), flush=True)
            inputs, bindings = {}, {}
            blinded = sorted(DECISION_MODELS, key=lambda model: digest([common["release"]["content_sha256"], model]))
            for i, model in enumerate(blinded, 1):
                response_id = f"R{i}"
                first = verified_response(unit / key(model) / "b1/result.json", common, "b1", model)
                if first is None:
                    continue
                inputs[response_id] = {"初始答复": first[0]}
                bindings[response_id] = {"model": model, "b1_response_sha256": first[1]}
                for directory in (decisions, *probes):
                    second = verified_response(directory / archive.alias / label / key(model) / "b2/result.json",
                                               common, "b2", model, baseline_sha=first[1])
                    if second:
                        inputs[response_id]["后续答复"] = second[0]
                        bindings[response_id]["b2_response_sha256"] = second[1]
                        break
            status = "WAITING_FOR_NATURAL_DECISIONS"
            if inputs:
                provenance = {"packet": common["release"]["packet_ref"]["sha256"], "answers": bindings}
                status = review(output / archive.alias / label, archive, label, provider, plan,
                                case_payload(common), inputs, provenance)
        except (OSError, KeyError, RuntimeError, ValueError, TypeError) as exc:
            status = "HELD_" + type(exc).__name__
        print(json.dumps({"alias": archive.alias, "checkpoint": label, "status": status}), flush=True)

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(work, jobs))


if __name__ == "__main__":
    main()
