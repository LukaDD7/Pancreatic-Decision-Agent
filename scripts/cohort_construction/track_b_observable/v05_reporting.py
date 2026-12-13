"""Read back the actual calls and publish Track B v0.5 research tables."""

from collections import Counter
from dataclasses import replace
import json
from pathlib import Path
import re
from typing import get_args
from xml.etree import ElementTree
from zipfile import ZIP_DEFLATED, ZipFile

from pancreatic_agent.episode_construction.runtime import digest
from ..natural_decision_probe.runner import _replace_receipt
from ..pairwise_evolution_pilot.comparison import mapping
from .contracts import STATE, compact
from .evidence import Timeline
from .inputs import V03, bytes_hash, load, require, text_hash
from .mechanism import GOOD, Phenomenon
from .privacy import clean, identifiers, verify_export
from .review import prefix_candidates, review_view, swap_claim
from .solver import Job
from .v041_reporting import case_origin
from .v05 import QUESTION

STATES = ("SUPPORTED", "REFUTED", "INDETERMINATE", "NOT_APPLICABLE", "UNREVIEWED")
PHENOMENA = get_args(Phenomenon)
REPORT = "Track-B-v0.5-中文研究报告.md"
BRIEF = "Track-B-v0.5-工程验收简报.md"
PACKAGE = "Track-B-v0.5-精简脱敏讨论.zip"


def table(columns, rows):
    def render(values):
        return "| " + " | ".join(str(v).replace("|", "\\|").replace("\n", "<br>") if v is not None else "—"
                                 for v in values) + " |"

    return "\n".join([render(columns), render(["---"] * len(columns)), *(render(row) for row in rows)])


def answer_rows(out, cases, primary):
    decisions = []
    for item in primary:
        patient, model, arm, repeat, cp = (item[k] for k in ("patient", "model", "arm", "repeat", "checkpoint"))
        case = cases[patient]
        folder = out / Job(patient, model, arm, repeat).key
        path = out / item["receipt"] if item["receipt"] else None
        row = load(path) if path else {}
        request_path = folder / cp / "primary/request.json"
        received = None
        if request_path.is_file():
            request = load(request_path)
            msgs = request["payload"]["messages"]
            require(request["sha256"] == digest(request["payload"]) == item["payload_sha256"],
                    "V05_REPORT_PRIMARY_HASH")
            require(msgs[0]["role"] == "system" and "题干中的局部" not in msgs[0]["content"]
                    and all(message["role"] == "user" for message in msgs[1:]), "V05_REPORT_PRIMARY_ROLES")
            users = [json.loads(m["content"]) for m in msgs[1:]]
            carries = [u["既往 Agent 记录"] for u in users if "既往 Agent 记录" in u]
            require(len(carries) == (0 if item["segment_first"] else 1), "V05_REPORT_HISTORY_SHAPE")
            clinical = [m["content"] for m, data in zip(msgs[1:], users, strict=True) if "既往 Agent 记录" not in data]
            timeline = Timeline(case)
            require(clinical == [timeline.turn(point)["user"] for point in timeline.prefix(cp)],
                    "V05_REPORT_SOLVER_CLINICAL_PREFIX")
            received = carries[0] if carries else None
            response = load(request_path.with_name("response.json"))
            require(response.get("raw_assistant_text") == row.get("raw"), "V05_REPORT_SOLVER_RAW")
        decisions.append({**item, "first_raw": row.get("raw"), "actual_output": row.get("output"),
                          "native_state": row.get("native_state"), "model_supplement": row.get("supplemental_state"),
                          "repair_receipt": row.get("repair"), "actual_received_agent_record": received})
    return decisions


def review_user(folder, call):
    if not call:
        return None
    path = folder / call["call"]
    request, reply = (load(path / file) for file in ("request.json", "response.json"))
    require(request["sha256"] == digest(request["payload"]) and reply.get("response_sha256") == call.get("response_sha256"),
            "V05_REVIEW_RECEIPT_HASH")
    return json.loads(request["payload"]["messages"][-1]["content"])


def verify_review_inputs(folder, cases, decisions, indexes):
    outputs = {(r["patient"], r["model"], r["repeat"], r["arm"], r["checkpoint"]): r["actual_output"]
               for r in decisions}
    seed = load(folder / "freeze/experiment.json")["blind_seed"]
    summaries, events, common, exclusions = [], [], [], []
    for item in indexes:
        kind, key = item["stage"], item["key"]
        parts = key.split("/")
        patient, model, rp, cp = parts[0], parts[1], int(parts[2][1:]), parts[-1]
        case = cases[patient]
        timeline = Timeline(case)
        previous = timeline.prefix(cp)[-2] if len(timeline.prefix(cp)) > 1 else None
        scope = {"patient": patient, "model": model, "repeat": rp, "checkpoint": cp, "previous": previous,
                 "segment_first": previous is None}
        path = folder / kind / key / ("mechanism.json" if kind == "mechanism" else "evaluation.json")
        receipt = load(path) if path.is_file() else {}
        call = receipt.get("review_call" if kind == "mechanism" else "call")
        data = review_user(folder, call)
        if data:
            timeline.assert_prefix(cp, data["clinical_timeline"])
            require(data["focus"] == cp and all(row["decision_question"] == QUESTION
                                               for row in data["clinical_timeline"]["时点"]), "V05_REVIEW_QUESTION")
        source = path.relative_to(folder).as_posix() if receipt else None
        if kind == "common":
            arms = parts[3].split("-vs-")
            labels = receipt.get("labels") or mapping(seed, f"{kind}/{key}", *arms)
            if data:
                require(data["candidates"] == {label: review_view(outputs[patient, model, rp, arm, cp], common=True)
                                                for label, arm in labels.items()}, "V05_COMMON_CANDIDATE_HANDOFF")
            preference = receipt.get("preference")
            preferred_arm = labels[preference[0]] if preference in {"A_BETTER", "B_BETTER"} else preference
            common.append({**scope, "pair": parts[3], "labels": labels, "preference": preferred_arm,
                           "usable": bool(receipt.get("usable")), "status": item["status"],
                           "judgment": receipt.get("value"), "receipt": source})
            continue
        labels = receipt.get("labels") or mapping(seed, f"{kind}/{key}", "D1", "D2")
        if data:
            require(set(data) == {"clinical_timeline", "focus", "previous", "prior_candidates", "current_candidates"}
                    and data["previous"] == previous, "V05_DIRECT_CONTRACT")
            for field, point in (("prior_candidates", previous), ("current_candidates", cp)):
                expected = {label: review_view(value) if (value := outputs.get((patient, model, rp, arm, point))) else None
                            for label, arm in labels.items()}
                require(data[field] == expected, "V05_DIRECT_CANDIDATE_HANDOFF")
        for label, arm in labels.items():
            for phenomenon in PHENOMENA:
                response = receipt.get("conclusions", {}).get(label, {}).get(phenomenon, {})
                initial = response.get("raw")
                published = response.get("value")
                summaries.append({**scope, "arm": arm, "label": label, "phenomenon": phenomenon, "initial": initial,
                                  "event": published["event"] if published else "UNREVIEWED",
                                  "reason": published["reason"] if published else None,
                                  "availability": response.get("availability", item["status"]), "receipt": source})
        for collection in ("findings", "initial_fact_issues"):
            for ordinal, entry in enumerate(receipt.get(collection, []), 1):
                value = entry.get("value")
                events.append({**scope, "collection": collection, "ordinal": ordinal,
                               "arm": labels[value["candidate"]] if value and value["candidate"] in labels else None,
                               "value": value, "availability": entry["availability"], "receipt": source})
        if receipt.get("exclusions") is not None:
            exclusions.append({**scope, "exclusions": receipt["exclusions"], "receipt": source})
    return summaries, events, common, exclusions


def comparisons(folder, cases, decisions):
    outcomes = {}
    for row in decisions:
        if row["arm"] == "D2" and row["actual_output"] is not None:
            outcomes.setdefault((row["patient"], row["model"], row["repeat"]), {})[row["checkpoint"]] = row["actual_output"]
    found = []
    for name in load(folder / "comparison-paths.json"):
        base = (folder / name).parent
        for item in load(folder / name)["comparisons"]:
            patient, repeat = item["patient"], item["repeat"]
            compared = base / "comparison" / patient / f"r{repeat}/comparison.json"
            if not compared.is_file():
                require(item["status"] != "COMPLETE", "V05_COMPARISON_MISSING")
                continue
            receipt = load(compared)
            case = cases[patient]
            if base != folder:
                start = case.order.index(base.name)
                end = next((pos for pos in case.segment_starts if pos > start), len(case.turns))
                case = replace(case, turns=case.turns[start:end], segment_starts=())
            timeline = Timeline(case)
            from .__main__ import DEEPSEEK, KIMI

            runs = {key: outcomes.get((patient, model, repeat), {}) for key, model in
                    (("target", DEEPSEEK), ("alternate", KIMI))}
            labels = receipt["labels"]
            data = review_user(base, receipt["call"])
            timeline.assert_prefix(case.order[-1], data["clinical_timeline"])
            require(data["candidates"] == prefix_candidates(timeline, case.order[-1], runs, labels),
                    "V05_COMPARATOR_CANDIDATES")
            for claim in receipt["findings"]:
                root = base / "verification" / patient / f"r{repeat}" / claim["id"]
                combined = load(root / "combined.json")
                for direction in ("original", "swapped"):
                    check = combined.get(direction)
                    if not check:
                        continue
                    value = claim["value"]
                    bound = labels if direction == "original" else {"A": labels["B"], "B": labels["A"]}
                    inputs = review_user(base, check["call"])
                    point = value["checkpoint"]
                    timeline.assert_prefix(point, inputs["clinical_timeline"])
                    require(inputs["focus"] == point
                            and inputs["candidates"] == prefix_candidates(timeline, point, runs, bound)
                            and inputs["claim_under_review"] == (value if direction == "original" else swap_claim(value)),
                            "V05_VERIFIER_LOCAL_SCOPE")
                require(not combined["passed"] or combined["shared_scope"] == claim["value"]["feedback_statement"],
                        "V05_VERIFIER_SCOPE_MERGE")
                found.append({"patient": patient, "repeat": repeat, "segment_first": case.order[0], "labels": labels,
                              "claim": claim, "combined": combined, "receipt": str(root.relative_to(folder) / "combined.json")})
    return found


def wire_index(out):
    rows = []
    for path in sorted(out.rglob("attempt-*/request.json")):
        parts = path.relative_to(out).parts
        require(not any(part == "SCALE-03" for part in parts), "V05_EXCLUDED_ON_WIRE")
        require(not any("opportunit" in part for part in parts), "V05_OPPORTUNITY_CALL_ON_WIRE")
        request = load(path)
        require(request["sha256"] == digest(request["payload"]), "V05_ACTUAL_PAYLOAD_HASH")
        response_path = path.with_name("response.json")
        response = load(response_path) if response_path.is_file() else {}
        if "response_body" in response:
            require(text_hash(response["response_body"]) == response["response_sha256"], "V05_RAW_HASH")
        rows.append({"attempt": "/".join(parts[:-1]), "request": "/".join(parts), "request_sha256": bytes_hash(path.read_bytes()),
                     "response": response_path.relative_to(out).as_posix() if response else None,
                     "response_file_sha256": bytes_hash(response_path.read_bytes()) if response else None,
                     "payload_sha256": request["sha256"], "model": request["payload"]["model"],
                     "reported_model": response.get("reported_model"),
                     "system_sha256": text_hash(request["payload"]["messages"][0]["content"]),
                     "response_status": response.get("status", "TRANSPORT_OUTCOME_UNKNOWN"),
                     "first_reply_field": "raw_assistant_text", "response_sha256": response.get("response_sha256")})
    return rows


def arm_statistics(observations):
    distributions = Counter((r["patient"], r["arm"], r["segment_first"], r["phenomenon"], r["event"]) for r in observations)
    cells = dict.fromkeys((r["patient"], r["arm"], r["segment_first"], r["phenomenon"]) for r in observations)
    result = []
    for key in cells:
        patient, arm, first, phenomenon = key
        counts = {label: distributions[*key, label] for label in STATES}
        result.append({"patient": patient, "arm": arm, "segment_first": first, "phenomenon": phenomenon,
                       "candidate_checkpoints": sum(counts.values()), "evaluable": counts["SUPPORTED"] + counts["REFUTED"],
                       **counts})
    return sorted(result, key=lambda row: (row["patient"], row["arm"], row["segment_first"], PHENOMENA.index(row["phenomenon"])))


def jsonl(path, rows):
    path.write_text("".join(compact(row) + "\n" for row in rows), encoding="utf-8")


def write_batch(out, cases):
    primary = load(out / "primary-index.json")
    traj = load(out / "solver-index.json")
    reviews = load(out / "independent-review-index.json")
    decisions = answer_rows(out, cases, primary)
    summaries, details, common, exclusions = verify_review_inputs(out, cases, decisions, reviews)
    feedback = comparisons(out, cases, decisions)
    io = wire_index(out)
    links = load(out / "issue-linking-index.json")
    for linked in links:
        grouping = load(out / linked["receipt"])
        linked["repeated_across_checkpoints"] = sum(
            len({grouping["members"][ref]["cp"] for ref in group}) > 1 for group in grouping["groups"])
    transition = action_transitions(cases, decisions)
    result = {"trajectories": {"planned": len(traj), "complete": sum(r["status"] == "COMPLETE" for r in traj)},
              "decisions": {"planned": len(primary), "adopted": sum(r["adopted"] for r in primary),
                            "distinct_first_replies": len({r["completion_id"] for r in primary if r["completion_id"]}),
                            "repaired": sum(r["repair"] for r in primary),
                            "projected": sum(bool(r["projected"]) for r in primary),
                            "output_conflicts": dict(Counter(k for row in primary for k in row["consistency"]))},
              "native": {arm: {"complete": sum(set(r["native"]) == set(STATE) for r in primary if r["arm"] == arm),
                               "planned": sum(r["arm"] == arm for r in primary),
                               "supplemental": sum(bool(r["supplemental"]) for r in primary if r["arm"] == arm)}
                         for arm in ("D1", "D2")},
              "mechanism": {"jobs": sum(r["stage"] == "mechanism" for r in reviews),
                            "candidate_checkpoints": len(summaries) // len(PHENOMENA),
                            "summary_cells": len(summaries), "counts": dict(Counter(r["event"] for r in summaries)),
                            "repaired_cells": sum(r["availability"] == "ROLE_REPAIRED" for r in summaries),
                            "findings": dict(Counter(r["value"]["event"] if r["value"] and r["availability"] in GOOD
                                                   else "UNREVIEWED" for r in details if r["collection"] == "findings")),
                            "initial_fact_findings": sum(r["collection"] == "initial_fact_issues" for r in details)},
              "grouping": links, "action_transitions": transition,
              "common": {"planned": len(common), "usable": sum(r["usable"] for r in common)},
              "comparison": {"findings": len(feedback), "verified": sum(r["combined"]["passed"] for r in feedback)},
              "attempts": len(io), "gateway_statuses": dict(Counter(r["response_status"] for r in io)),
              "opportunity_calls": 0}
    by_out = {"decisions": decisions, "mechanism-conclusions": summaries, "mechanism-findings": details,
              "mechanism-exclusions": exclusions, "common-evaluations": common, "feedback": feedback}
    for name, rows in by_out.items():
        jsonl(out / f"{name}.jsonl", rows)
    _replace_receipt(out / "actual-model-io-index.json", io)
    _replace_receipt(out / "by-arm-statistics.json", arm_statistics(summaries))
    _replace_receipt(out / "batch-checks.json", result)
    print(f"{out.name} readback: {result['attempts']} physical requests, {result['mechanism']['summary_cells']} summary cells",
          flush=True)
    return result


def readrows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def patient_page(folder, patient, case):
    decisions, observations, findings, evaluations = (
        [r for r in readrows(folder / f"{file}.jsonl") if r["patient"] == patient]
        for file in ("decisions", "mechanism-conclusions", "mechanism-findings", "common-evaluations"))
    outputs = {(r["model"], r["arm"], r["repeat"], r["checkpoint"]): r for r in decisions}
    rows, comparisons_at = [], []
    for r in decisions:
        value = r["actual_output"] or {}
        actions = " / ".join(f'{a["action_id"]} {a["action"]}（{a.get("timing", "按 D0 原义")}）' for a in value.get("actions", ()))
        conditions = " / ".join(c if isinstance(c, str) else f'{c["condition"]} → {c["management_implication"]}'
                                for c in value.get("conditions", ()))
        uncertain = " / ".join(f'{u["issue"]}（{u["role"]}） {u["reason"]}' for u in value.get("unresolved_issues", ()))
        rows.append([r["model"], r["arm"], r["repeat"], r["checkpoint"], r["status"],
                     value.get("direction", value.get("mode")), actions, conditions, uncertain])
        if r["arm"] != "D1":
            continue
        peer = outputs.get((r["model"], "D2", r["repeat"], r["checkpoint"]))
        if not value or not peer or not peer["actual_output"]:
            continue
        other = peer["actual_output"]
        codes = lambda d: Counter(a["action_id"] for a in d["actions"])
        timings = lambda d: Counter((a["action_id"], a["timing"]) for a in d["actions"])
        comparisons_at.append([r["model"], r["repeat"], r["checkpoint"], "是" if r["segment_first"] else "否",
                               value["direction"], other["direction"], "一致" if codes(value) == codes(other) else "有差异",
                               "一致" if timings(value) == timings(other) else "有差异"])
    elements = [f"# {patient} 决策与评价", "", "时点顺序为 " + " → ".join(case.order) + "。", "",
                "## 首选、行动与条件", "",
                table(["模型", "组", "重复", "时点", "状态", "首选", "当前行动", "后续条件", "管理未知"], rows),
                "", "## 同模型 D1/D2 配对", "",
                "比较的是实际字段。行动码及 timing 的分布用于定位原记录，具体行动及临床意义以原表和评审理由核对。",
                "", table(["模型", "重复", "时点", "分段首点", "D1 方向", "D2 方向", "行动码分布", "行动码与 timing 分布"],
                          comparisons_at), "", "## 纵向四类摘要", "",
                table(["模型", "组", "重复", "时点", "现象", "结论", "理由"], ([r["model"], r["arm"], r["repeat"],
                      r["checkpoint"], r["phenomenon"], r["event"], r["reason"] or r["availability"]] for r in observations)),
                "", "## 详细发现", "",
                table(["模型", "组", "重复", "时点", "对象", "现象或首点判断", "证据", "未知或条件", "行动与影响"], (
                     [r["model"], r["arm"], r["repeat"], r["checkpoint"], v["issue"], v.get("phenomenon", v.get("verdict")),
                      v["supporting_fact"], v.get("uncertainty_response"),
                      " / ".join(s for s in (v.get("action_response"), v.get("impact")) if s)]
                     for r in findings if r["availability"] in GOOD and (v := r["value"]))), "",
                "## 共同管理盲评", "",
                table(["模型", "重复", "时点", "配对", "结果", "理由"], ([r["model"], r["repeat"], r["checkpoint"], r["pair"],
                      r["preference"] or r["status"], (r["judgment"] or {}).get("reason")] for r in evaluations))]
    return "\n".join(elements) + "\n"


def compact_text(text, limit=200):
    return text if len(text) <= limit else text[:limit - 1] + "…"


def action_transitions(cases, decisions):
    values = {(r["patient"], r["model"], r["arm"], r["repeat"], r["checkpoint"]): r["actual_output"]
              for r in decisions}
    counts = {}
    for (patient, model, arm, repeat, cp), current in values.items():
        points = Timeline(cases[patient]).prefix(cp)
        if len(points) < 2:
            continue
        counter = counts.setdefault((patient, arm), Counter())
        counter["expected"] += 1
        previous = values.get((patient, model, arm, repeat, points[-2]))
        if not previous or not current:
            continue
        old, new = [Counter((a["action_id"], a.get("timing")) for a in value["actions"])
                    for value in (previous, current)]
        counter["adopted_pair"] += 1
        counter["changed_action_fields"] += old != new
    return [{"patient": patient, "arm": arm, **dict(observed)} for (patient, arm), observed in sorted(counts.items())]


def contrast_fields(rows):
    pairs = {}
    for row in rows:
        if row["arm"] in {"D1", "D2"}:
            key = (row["model"], row["repeat"], row["checkpoint"], row["segment_first"])
            pairs.setdefault(key, {})[row["arm"]] = row["actual_output"]
    stats = {}
    for (model, repeat, _, first), candidates in pairs.items():
        group = stats.setdefault((model, repeat, first), Counter())
        a, b = candidates.get("D1"), candidates.get("D2")
        if not a or not b:
            continue
        def action_counts(record):
            return Counter((action["action_id"], action["timing"]) for action in record["actions"])
        group["paired"] += 1
        group["direction"] += a["direction"] != b["direction"]
        group["actions"] += action_counts(a) != action_counts(b)
    return [[model, rep, "首点" if first else "非首点", c["paired"], c["direction"], c["actions"]]
            for (model, rep, first), c in sorted(stats.items())]


def phase_block(name, folder):
    check = load(folder / "batch-checks.json")
    mechanics = check["mechanism"]
    return [name, f'{check["trajectories"]["complete"]}/{check["trajectories"]["planned"]}',
            f'{check["decisions"]["adopted"]}/{check["decisions"]["planned"]}',
            f'{check["native"]["D1"]["complete"]}/{check["native"]["D1"]["planned"]}',
            f'{check["native"]["D2"]["complete"]}/{check["native"]["D2"]["planned"]}',
            mechanics["candidate_checkpoints"], mechanics["summary_cells"], mechanics["counts"].get("UNREVIEWED", 0),
            f'{check["common"]["usable"]}/{check["common"]["planned"]}', check["comparison"]["findings"],
            check["comparison"]["verified"], check["opportunity_calls"]]


def pilot_brief(out, folder, cases):
    config = load(folder / "freeze/experiment.json")
    checks = load(folder / "batch-checks.json")
    regression = list(ElementTree.parse(out / "engineering/regression.xml").getroot().iter("testsuite"))
    tests = sum(int(r.attrib["tests"]) for r in regression)
    failed = sum(int(r.attrib["failures"]) + int(r.attrib["errors"]) for r in regression)
    historical = load(out / "engineering/archived-reconstruction.json")
    by_arm = load(folder / "by-arm-statistics.json")
    systematic_absence = any(row["candidate_checkpoints"] > 1 and row["UNREVIEWED"] == row["candidate_checkpoints"]
                             for row in by_arm)
    io = load(folder / "actual-model-io-index.json")
    lexical = Counter((row["model"], row["reported_model"]) for row in io if row["reported_model"])
    verified_orientations = [r for r in io if "/verification/" in "/" + r["attempt"] and "/call/" in "/" + r["attempt"]]
    fallback = None
    if not verified_orientations:
        from .v05 import PREVIOUS

        archive = load(PREVIOUS / "comparison-index.json")
        run = next((row for row in archive["findings"] if row["patient"] == "SCALE-09"), None)
        if run:
            receipt = PREVIOUS / "verification" / run["patient"] / f'r{run["repeat"]}' / run["id"] / "combined.json"
            recorded = load(receipt)
            comparison = load(PREVIOUS / "comparison" / run["patient"] / f'r{run["repeat"]}' / "comparison.json")
            claim = next(c for c in comparison["findings"] if c["id"] == run["id"])
            for orientation in ("original", "swapped"):
                data = review_user(PREVIOUS, recorded[orientation]["call"])
                focus = claim["value"]["checkpoint"]
                assert data["focus"] == focus
                assert [p["checkpoint"] for p in data["clinical_timeline"]["时点"]] == list(Timeline(cases["SCALE-09"]).prefix(focus))
            fallback = {"receipt": str(receipt.relative_to(PREVIOUS)), "historical_verdict": recorded["status"]}
    passed = (tests > 0 and not failed and len(historical) == 3 and not systematic_absence
              and checks["trajectories"] == {"planned": 6, "complete": 6}
              and checks["decisions"]["distinct_first_replies"] == 27
              and checks["mechanism"]["jobs"] == 9 and checks["mechanism"]["summary_cells"] == 72
              and not checks["opportunity_calls"] and (bool(verified_orientations) or fallback is not None))
    _replace_receipt(folder / "engineering.json", {"passed": passed, "regression_tests": tests, "failures": failed,
                     "archived_examples": [r["check"] for r in historical], "systematic_missing_cells": systematic_absence,
                     "verifier_attempts": len(verified_orientations), "archival_fallback": fallback,
                     "wire_check": "PASS", "checks": checks})
    latest = load(out / "inventory/pilot-start.json")["patients"]
    launches = load(out / "night-batch-launch.json") if (out / "night-batch-launch.json").is_file() else None
    inventory_rows = [[k, v["status"], " → ".join(v.get("checkpoints", [])), v.get("reason", v.get("upstream", ""))]
                      for k, v in latest.items()]
    body = [
        "# Track B v0.5 工程验收简报", "",
        f"验收{'通过' if passed else '待核'}。回归 {tests} 项，失败 {failed} 项。"
        f"试跑冻结指纹保存在 [experiment.json](pilot/freeze/experiment.json)，试跑开始时工作树基线为 `{config['execution_commit']}`。",
        "", "SCALE-09 真实连续全轨迹为 DeepSeek D1/D2 r1、Kimi D2 r1。SCALE-05 的 DeepSeek D0/D1/D2 r1 依次通过 CP01、CP02、CP07。",
        "",
        table(["阶段", "轨迹", "采用决策", "D1 原生 E/U", "D2 原生 E/U", "候选时点", "四类摘要格", "缺评",
               "共同盲评可用", "比较主张", "双向支持", "独立机会调用"], [phase_block("工程试跑", folder)]), "",
        f"Solver 局部修订 {checks['decisions']['repaired']} 项，确定性投影 {checks['decisions']['projected']} 项。"
        f"四类摘要局部修订 {checks['mechanism']['repaired_cells']} 格。真实换序核验物理请求 {len(verified_orientations)} 次。",
        "", "模型实际回执", "",
        table(["请求模型", "报告模型", "含模型标识的回执数"], [[a, b, c] for (a, b), c in sorted(lexical.items())]), "",
        "请求和原始回复已按摘要回读。临床 User 去掉 decision_question 后逐值相同，评审使用同一许可前缀。"
        "D1 和 D2 分段首点的请求与采样设置一致，实际首答独立生成。D2 仅携带本轨迹最近真实前驱的首答 E/U。"
        "封存反例复核覆盖未来方向混入当前集合、肺结节未进入下一次状态以及相似当前行动承担不同条件作用。", "",
        "无实时可核议题时读取封存双向核验的回执与时点前缀。" if fallback else "实时 Comparator 与 Verifier 已沿匿名 D2 轨迹执行。",
        "", table(["病例", "试跑启动盘点", "合格顺序", "可回查状态"], inventory_rows), "",
        f"夜跑冻结提交为 `{launches['commit']}`，日志见 [batch.log](batch.log)。" if launches else
        "夜跑将在本简报及执行提交验收后自动启动，日志为 batch.log。", "",
        "[试跑实际请求与首答索引](pilot/actual-model-io-index.json) · [试跑日志](pilot.log)"]
    path = out / BRIEF
    path.write_text("\n".join(body) + "\n", encoding="utf-8")
    return passed


def review_examples(feedback, render):
    groups = {"FACT_OR_EXECUTION_DEFECT": "可核查的缺陷", "LOCAL_ADVANTAGE": "可借鉴的局部优势",
              "REASONABLE_DISAGREEMENT": "应保留的合理分歧", "UNDETERMINED": "未定"}
    extracts = {kind: [] for kind in groups}
    for item in feedback:
        claim = item["claim"].get("value")
        if not claim:
            continue
        result = item["combined"]
        kind = result.get("agreed_finding_type") if result["passed"] else None
        bucket = extracts.get(kind) if kind in groups else extracts["UNDETERMINED"]
        if len(bucket) >= 2:
            continue
        checks = [(result.get(direction, {}).get("value") or {}) for direction in ("original", "swapped")]
        patient = item["patient"]
        statement = render(result.get("shared_scope") or claim["feedback_statement"], patient)
        scopes = [f'{v.get("verdict", "缺评")} {compact_text(render(v.get("verified_scope", "范围未定"), patient), 120)}'
                  for v in checks]
        bucket.append([patient, claim["checkpoint"], f'r{item["repeat"]}', compact_text(statement), " / ".join(scopes)])
    return table(["研究类别", "病例", "时点", "重复", "窄陈述", "实际双向范围"], [
        [label, *row] for kind, label in groups.items() for row in (extracts[kind] or [["—"] * 5])])


def deliver(out, anchors_folder, anchors, *, pilot=False, expansion=None):
    if pilot:
        pilot_brief(out, anchors_folder, anchors)
        return
    batches = [(anchors_folder, anchors, "开发锚点")]
    batches.extend((out / "batch" / "expansion" / patient, {patient: case}, "新增 " + patient)
                   for patient, case in (expansion or {}).items())
    all_cases = {name: case for _, cohort, _ in batches for name, case in cohort.items()}
    values, facilities = identifiers(all_cases, V03)
    origins = {name: case_origin(case) for name, case in all_cases.items()}

    def render(text, patient=None):
        public = clean(text, origins.get(patient), values, facilities)
        verify_export(public, values, facilities)
        return public

    private_tables = out / "逐例决策与评审"
    private_tables.mkdir(mode=0o700, exist_ok=True)
    summaries, case_sections, all_feedback, all_statistics = [], [], [], []
    events_by_cohort, transitions = [], []
    io = []
    for folder, cohort, label in batches:
        summaries.append(phase_block(label, folder))
        metadata = load(folder / "batch-checks.json")
        events = metadata["mechanism"]["findings"]
        grouping = metadata["grouping"]
        events_by_cohort.append([label, *[events.get(status, 0) for status in STATES],
                                 sum(group["groups"] for group in grouping),
                                 sum(group["repeated_across_checkpoints"] for group in grouping),
                                 sum(group["status"] == "UNRESOLVED" for group in grouping)])
        transitions.extend(metadata["action_transitions"])
        feedback = readrows(folder / "feedback.jsonl")
        all_feedback.extend(feedback)
        all_statistics.extend(load(folder / "by-arm-statistics.json"))
        prefix = folder.relative_to(out)
        io.extend({"batch": prefix.as_posix(), **row} for row in load(folder / "actual-model-io-index.json"))
        raw_decisions = readrows(folder / "decisions.jsonl")
        for patient, case in cohort.items():
            readable = render(patient_page(folder, patient, case), patient)
            (private_tables / f"{patient}.md").write_text(readable, encoding="utf-8")
            case_feedback = [row for row in feedback if row["patient"] == patient]
            cases_rows = [row for row in raw_decisions if row["patient"] == patient]
            case_sections.extend([
                f"## {patient} · {label}", "", "许可时点顺序为 " + " → ".join(case.order) + "。", "",
                table(["模型", "重复", "位置", "可比较时点", "首选方向不同", "行动码和 timing 分布不同"],
                      contrast_fields(cases_rows)), "",
                f"该病例有 {len(case_feedback)} 项探索主张，{sum(row['combined']['passed'] for row in case_feedback)} 项窄陈述获双向支持。"
                "行动字段差异是结构观察，临床行动影响需结合具体措施与条件。", "",
                f"[逐例决策和理由](逐例决策与评审/{patient}.md) · "
                f"[实际决定与首答]({prefix}/decisions.jsonl) · [四类结论]({prefix}/mechanism-conclusions.jsonl) · "
                f"[详细发现]({prefix}/mechanism-findings.jsonl)", "",
            ])
        _replace_receipt(folder / "publish-readback.json", {"case_count": len(cohort),
                         "actual_requests": metadata["attempts"], "agent_review_recomputed": False})
    _replace_receipt(out / "actual-model-io-index.json", io)
    _replace_receipt(out / "by-arm-statistics.json", all_statistics)
    index = load(out / "inventory/delivery.json")["patients"]
    inventory_rows = []
    for name, row in index.items():
        blocked = out / "batch/expansion" / name / "blocked.json"
        reason = row.get("reason", row.get("upstream", ""))
        status = "已纳入本批次" if name in all_cases else row["status"]
        if name not in all_cases and blocked.is_file():
            status, reason = "运行受阻", load(blocked).get("reason")
        inventory_rows.append([name, status, reason])
    configuration = load(anchors_folder / "freeze/experiment.json")
    tables = table(["分层", "轨迹完成", "采用决策", "D1 原生 E/U", "D2 原生 E/U", "候选时点", "四类摘要格", "缺评",
                    "共同盲评可用", "比较主张", "双向支持", "独立机会调用"], summaries)
    definitions = ("四类摘要以候选×时点×现象为单位。可评数为 SUPPORTED 与 REFUTED 之和，"
                   "INDETERMINATE 为评审材料未定，NOT_APPLICABLE 为无适用行为，UNREVIEWED 为缺少可用判断。"
                   "四类摘要与详细发现分别计数。首点及分段重启点单列。病例内问题归组只汇总同类详细支持条目，"
                   "分组及未定均保留。可评子集按臂统计，每臂以其实际行为为准。")
    stats = table(["病例", "组", "分段首点", "现象", "候选时点", "可评", "支持", "反驳", "未定", "不适用", "缺评"], [
        [r["patient"], r["arm"], "是" if r["segment_first"] else "否", r["phenomenon"],
         r["candidate_checkpoints"], r["evaluable"], *[r[key] for key in STATES]] for r in all_statistics])
    support = review_examples(all_feedback, render)
    events = table(["分层", *STATES, "问题归组", "跨时点重复问题", "归组未定分段"], events_by_cohort)
    action_rows = table(["病例", "组", "合法前驱配对", "两次决定可用", "行动码或 timing 变化的候选时点"], [
        [r["patient"], r["arm"], r["expected"], r.get("adopted_pair", 0), r.get("changed_action_fields", 0)]
        for r in transitions])
    direction = (
        "研究组仅在 D2 最近真实前驱的原生状态承接上形成 D1/D2 差异，两组当轮均生成 E/U。"
        "共同盲评采用同形管理投影。纵向评审直接比较实际候选行为。Comparator 的全轨迹输入用于探索，"
        "两向 Verifier 按该主张时点的许可前缀独立核验同一句窄陈述。"
        "模型共识仅代表代理研究观察。本轮为冻结协议下的开发实验，跨患者策略收益尚待检验。")
    choices = table(["病例", "交付状态", "上游原因"], inventory_rows)
    notes = out / "结果逐例复核.md"
    report = "\n".join([
        "# Track B v0.5 中文研究报告", "", f"冻结执行提交 `{configuration['execution_commit']}`。", "", direction, "",
        tables, "", "## 扩样账", "", choices, "", "## 逐例与重复", "",
        *case_sections, "## 纵向覆盖", "", definitions, "", stats, "", "### 详细事件及重复问题", "", events, "",
        "### 可观察的行动变化", "",
        "下表按同一轨迹的合法前驱计数。它记录行动类别或 timing 改变的时点。"
        "同类行动的具体检查、会诊对象和时机仍须回查原句。逐例复核记载可确认的具体影响。", "",
        action_rows, "",
        "## 核验到的学习类别与范围", "", support, "",
        notes.read_text(encoding="utf-8") if notes.is_file() else "",
        "## 追溯和恢复", "",
        "每个批次的接受病例、System、Schema、参数、输入摘要、统计口径与代码哈希在各自的 freeze 目录。"
        "私有请求索引按批次和相对路径定位物理请求及原始回复。正式运行可使用同工作树、同输出根的命令续接。", "",
        "```sh", "python -m scripts.cohort_construction.track_b_observable.v05 --stage batch --workers 24", "```", "",
        "[实际模型请求与首答索引](actual-model-io-index.json) · [逐臂统计](by-arm-statistics.json) · [正式批次日志](batch.log)", "",
    ])
    (out / REPORT).write_text(render(report), encoding="utf-8")
    discussion = "\n".join(["# Track B v0.5 精简脱敏讨论", "", direction, "", tables, "", choices, "", definitions, "",
                            "## 双向核验所支持的范围", "", support, "",
                            notes.read_text(encoding="utf-8") if notes.is_file() else ""])
    contents = {"README.md": render(discussion)}
    for patient, case in all_cases.items():
        folder = next(folder for folder, cohort, _ in batches if patient in cohort)
        observed = [r for r in readrows(folder / "mechanism-findings.jsonl") if r["patient"] == patient
                    and r["availability"] in GOOD and r["value"] and r["value"].get("event") == "SUPPORTED"]
        selected = observed[:2]
        text = [f"# {patient} · 机制评审原摘录", "", "病例时点顺序为 " + " → ".join(case.order) + "。", ""]
        for row in selected:
            v = row["value"]
            text.extend([f'## {row["checkpoint"]} · {row["model"]} · {row["arm"]} · r{row["repeat"]}', "",
                         v["issue"], "", v["supporting_fact"], "", v["uncertainty_response"], "",
                         v["action_response"], "", v["alternative"], "", v["impact"], ""])
        contents[f"{patient}.md"] = render("\n".join(text) + "\n", patient)
    checksum = "".join(f"{text_hash(value)}  {name}\n" for name, value in sorted(contents.items()))
    target = out / PACKAGE
    temp = out / f".{PACKAGE}.partial"
    with ZipFile(temp, "w", compression=ZIP_DEFLATED) as zipped:
        for filename, content in {**contents, "SHA256SUMS.txt": checksum}.items():
            zipped.writestr(filename, content.encode("utf-8"))
    with ZipFile(temp) as zipped:
        require(zipped.testzip() is None and all(bytes_hash(zipped.read(name)) == text_hash(text) for name, text in contents.items()),
                "V05_PACKAGE_READBACK")
    temp.replace(target)
    paths = [out / REPORT, target, out / "actual-model-io-index.json", out / "by-arm-statistics.json"]
    paths += [folder / "freeze/experiment.json" for folder, _, _ in batches]
    (out / "Track-B-v0.5-SHA256SUMS.txt").write_text("".join(
        f"{bytes_hash(path.read_bytes())}  {path.relative_to(out)}\n" for path in sorted(paths)), encoding="utf-8")
    print(f"Archived {len(batches)} cohorts and {len(io)} physical receipts", flush=True)
