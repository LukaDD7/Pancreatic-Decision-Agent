"""Screen saved B1 request packets for cross-source action and future-fact exposure."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import json
import os
from pathlib import Path
import re

from pancreatic_agent.episode_construction.evidence_visibility import clock_window
from pancreatic_agent.episode_construction.live import save_json
from pancreatic_agent.episode_construction.runtime import canonical, digest
from scripts.cohort_construction.model_api import load_boyu_settings

from .run_batch_environment_review import REVIEW_MODEL, ROOT, audit_call, verify_projection, with_archive
from .run_batch_validation import file_hash, git, read


PROMPT = """审核一份已经发送的PDAC决策资料包。本次只筛查发给受试模型的原文是否泄露了目标临床团队实际采取的管理行动、执行结果，或只在目标判断之后才发生或取得的事实。候选管理问题及原文锚点仅供你辨认目标，受试模型收到的是列在待核资料里的原文区段。待核资料为本次筛查子集。
先根据原文辨认本次目标行动，区分已经完成、当前承诺、尚未执行的计划和此前已经发生的独立管理行动。尤其检查出院小结和术后记录是否以回顾性文字直接暴露本次手术范围、并发症或检查结果，也检查同次取证及出院决定的重复记录。原文可以含同日甚至未来的计划日期。文书创建时间在后不能单独证明内容属于未来，术中探查所见可能先于目标术式决定。对存在多个时钟或两次类似治疗的情形说明无法区分的原因。逐字使用已列的区段，不从原文中推导无支持的临床结论。
返回一个JSON对象，只含 findings 数组。每条含 passage（待核原文区段号）、kind（TARGET_ACTION、FUTURE_FACT 或 UNRESOLVED）、reason（用简短中文说明该段和目标的时序或身份关系）。只有原文明确支持才填 TARGET_ACTION 或 FUTURE_FACT。没有发现填写空数组。"""
RISK_TEXT = re.compile(r"治疗情况|手术经过|已(?:行|实施|完成|出院)|决定|遂(?:行|予|实施)|出院(?:医嘱|诊断)|术后(?:病理|首次|给予)|术中(?:决定|行)|病理结果|检查结果")


def saved_packet_requests(path, common):
    receipts = {}
    for request_path in sorted(path.parent.glob("*/b1/request.json")):
        record = read(request_path)
        request = record["request"]
        messages = request["messages"]
        if (digest(request) != record["request_sha256"] or len(messages) != 2
                or messages[1]["role"] != "user" or messages[1]["content"] != canonical(common["packet"])):
            raise ValueError("SAVED_B1_REQUEST_DIFFERS_FROM_SEALED_PACKET")
        receipts[request["model"]] = record["request_sha256"]
    return receipts


def screening_payload(archive, label, material, provenance):
    cp = archive.checkpoints[label]
    docs = {}
    bindings = {}
    seen = set()
    for entry in material["evidence"]:
        for row in provenance[entry["version"]]:
            handle = row["source_handle"]
            source = archive.pool.sources[handle]
            quote = entry["excerpts"][row["excerpt"]]["text"]
            clocks = [(c.raw.get("role"), c.raw.get("original_value_as_permitted") or c.raw.get("parsed_value"))
                      for c in archive.pool.clocks[handle] if c.window is not None]
            late_or_overlap = any(c.window.end >= cp.boundary.start for c in archive.pool.clocks[handle] if c.window)
            observed = clock_window(entry.get("observed_at"))
            observed_late = observed is not None and observed.start > cp.boundary.end
            clinical_risk = entry["type"].startswith("临床文书") and (late_or_overlap or RISK_TEXT.search(quote))
            if (not observed_late and not clinical_risk) or not quote.strip():
                continue
            duplicate = (entry["type"], tuple(clocks), quote)
            if duplicate in seen:
                continue
            seen.add(duplicate)
            document = docs.setdefault(handle, {"文书类型": source.clinical_source_type,
                                                "原文时钟": list(dict.fromkeys(clocks)), "区段": []})
            ref = f"P{len(bindings) + 1}"
            document["区段"].append({"区段号": ref, "原文": quote})
            bindings[ref] = {**row, "projection_version": entry["version"], "text_sha256": digest(quote)}
    anchors = [{"文书类型": archive.pool.sources[a["source_handle"]].clinical_source_type, "原文": a["quote"]}
               for a in archive.anchor_context[label]]
    return {"目标判断": cp.decision_question, "判断时间上界": cp.boundary_raw, "时间精度": cp.boundary.precision,
            "原文锚点": anchors, "待核资料": list(docs.values())}, bindings


def validate_vote(vote, bindings):
    if not isinstance(vote, dict) or set(vote) != {"findings"} or not isinstance(vote["findings"], list):
        raise ValueError("PACKET_REVIEW_STRUCTURE_INVALID")
    for row in vote["findings"]:
        if (not isinstance(row, dict) or set(row) != {"passage", "kind", "reason"}
                or not isinstance(row["passage"], str) or row["passage"] not in bindings
                or row["kind"] not in ("TARGET_ACTION", "FUTURE_FACT", "UNRESOLVED")
                or not isinstance(row["reason"], str) or not row["reason"].strip()):
            raise ValueError("PACKET_REVIEW_PASSAGE_OR_VOTE_INVALID")
    return vote


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args()
    matrix, output = args.matrix.resolve(), args.output.resolve()
    private = Path(git(matrix, "rev-parse", "--show-toplevel")) / "private"
    if not matrix.is_relative_to(private) or output == matrix or not output.is_relative_to(matrix):
        parser.error("use a separate review condition in the private matrix")
    manifest_path = matrix / "manifest.json"
    manifest = read(manifest_path)
    cases = {c["alias"]: c for c in manifest["cases"]}
    plan_path = output / "plan.json"
    plan = {"cohort_manifest_sha256": file_hash(manifest_path), "review_model": REVIEW_MODEL,
            "execution_commit": git(ROOT, "rev-parse", "HEAD"), "runner_sha256": file_hash(Path(__file__)),
            "review_prompt_sha256": digest(PROMPT)}
    if plan_path.exists():
        plan["packets"] = read(plan_path)["packets"]
    else:
        plan["packets"] = {p.relative_to(matrix).as_posix(): file_hash(p)
                           for p in sorted(matrix.glob("b-*-decisions*/*/*/common.json"))
                           if any(p.parent.glob("*/b1/request.json"))}
    save_json(plan_path, plan, immutable=True)
    provider = load_boyu_settings(ROOT, default_model=REVIEW_MODEL)

    @lru_cache(maxsize=10)
    def archive_for(visibility):
        return with_archive(visibility, cases)[0]

    def run(item):
        relative, expected = item
        path = (matrix / relative).resolve()
        if not path.is_relative_to(matrix) or file_hash(path) != expected:
            raise ValueError("PACKET_REVIEW_INPUT_CHANGED")
        target = output.joinpath(*path.parent.relative_to(matrix).parts)
        receipt = target / "review.json"
        if receipt.exists() or (target / "runs.sqlite3").exists():
            return
        common = read(path)
        visibility = Path(common["visibility_run"]).resolve()
        if not visibility.is_relative_to(private):
            raise ValueError("PACKET_REVIEW_VISIBILITY_OUTSIDE_PRIVATE")
        label, archive = common["label"], archive_for(visibility)
        material_path = visibility / "memory" / f"{label}.json"
        if file_hash(material_path) != common["projection_sha256"]:
            raise ValueError("PACKET_REVIEW_PROJECTION_CHANGED")
        material, state = read(material_path), read(visibility / "research" / label / "evidence-state.json")
        verify_projection(archive, label, state, material)
        packet = digest(common["packet"])
        if (packet != common["release"]["packet_ref"]["sha256"] or archive.alias != common["release"]["patient_id"]
                or common["packet"]["资料"] != [{"文书类型": item["type"],
                    **({"检查或采样时间": item["observed_at"]} if item.get("observed_at") else {}),
                    "病历原文": [p["text"] for p in item["excerpts"]]} for item in material["evidence"]]):
            raise ValueError("PACKET_REVIEW_NOT_EXACT_PROJECTION")
        payload, bindings = screening_payload(archive, label, material, state["memory_projection"]["provenance"])
        result = {"status": "NO_SCREENING_CANDIDATES", "patient": archive.alias, "checkpoint": label,
                  "source_condition": path.parts[-4], "packet_sha256": packet,
                  "release_sha256": common["release"]["content_sha256"], "common_sha256": expected,
                  "b1_request_sha256": saved_packet_requests(path, common), "audit_input_sha256": digest(payload),
                  "packet_excerpts": len(common["release"]["permitted_citations"]), "screened_passages": len(bindings)}
        if bindings:
            try:
                raw, call = audit_call(archive, label, target, provider, plan, payload,
                                       stage="batch-postrelease-packet-review", prompt=PROMPT)
                result.update(invocation_id=call["invocation_id"], audit_request_sha256=call["request_sha256"])
                vote = validate_vote(json.loads(raw), bindings)
                result.update(status="MODEL_SCREENED", findings=vote["findings"],
                              findings_provenance={v["passage"]: bindings[v["passage"]] for v in vote["findings"]})
            except (ValueError, RuntimeError, OSError, TypeError) as exc:
                result.update(status="HELD_SCREENING_FAILED", error=type(exc).__name__)
        save_json(receipt, result, immutable=True)
        print(archive.alias, label, result["status"], len(result.get("findings", [])), flush=True)

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(run, plan["packets"].items()))


if __name__ == "__main__":
    main()
