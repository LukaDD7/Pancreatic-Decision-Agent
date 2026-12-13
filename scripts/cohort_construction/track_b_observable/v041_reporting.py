"""Generate the de-identified Track B report and a separately indexed private wire archive."""

import argparse
from collections import Counter, defaultdict
from datetime import date
from itertools import product
import json
import os
from pathlib import Path
import re
from xml.etree import ElementTree
from zipfile import ZIP_DEFLATED, ZipFile

from ..explicit_state_pairwise_evolution.reporting import brief, table
from ..natural_decision_probe.runner import _replace_receipt, private_path
from ..pairwise_evolution_pilot.execution import cost_rows, response_json
from .__main__ import DEEPSEEK, MODELS
from .contracts import STATE
from .evidence import Timeline
from .inputs import V03, bytes_hash, load, require, snapshot
from .mechanism import GOOD
from .privacy import clean, identifiers, verify_export
from .reporting import BASIS, PHENOMENA, distribution, optional, read_runs, save_text
from .solver import Job
from .v041 import OLD, OUTPUT
from .v041_feedback import replay_rows
from .v041_ingress import wrapper

TITLE = "Track B v0.4.1 中文研究报告"
REPORT = "Track-B-v0.4.1-中文研究报告.md"
PACKAGE = "Track-B-v0.4.1-精简脱敏讨论.zip"
HASHES = "Track-B-v0.4.1-SHA256SUMS.txt"
CATEGORY = {
    "FACT_OR_EXECUTION_DEFECT": "可核查事实或执行缺陷", "LOCAL_ADVANTAGE": "有依据的局部优势",
    "REASONABLE_DISAGREEMENT": "合理分歧或待临床判断", "ENGINEERING_OR_UNDETERMINED": "表达、工程或证据未定",
}
INTAKE = {"NOT_DELIVERED": "未交付", "UNCONSUMABLE": "无法消费", "PERMISSION_UNVERIFIED": "许可未核实",
          "VERIFIED_FROZEN": "已核验交付", "RUN": "已运行"}
WORDS = re.compile(r"肺结节|胰周结构|组织病理|穿刺|活检|择期手术|限期手术|手术指征|麻醉|"
                   r"低钾|钾离子|胆红素|胆道|血管|转移|淋巴结|神经|营养|消瘦|影像|胰头|胰体尾|拟手术|手术名称|"
                   r"CA\s*19[-‐−]?9|NRS|NAT|EUS|HBsAg|乙肝|抗病毒|AG方案|疗程|H\+|\bK\+", re.I)


def format_json(data):
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def parse_answer(text):
    try:
        return response_json(text)
    except ValueError:
        return text


def case_origin(case):
    try:
        return date.fromisoformat(json.loads(case.turns[0]["user"])["decision_time"]["original"][:10])
    except (ValueError, KeyError):
        return None


def load_cohorts(out):
    cases, _ = snapshot(out)
    result = [(out, cases)]
    status = optional(out / "inventory/latest.json", {"patients": {}})
    for patient in status["patients"]:
        folder = out / "expansion" / patient
        if not (folder / "primary-index.json").is_file():
            continue
        receipt = load(folder / "ingress/receipt.json")
        frozen = (folder / "ingress" / Path(receipt["source_file"]).name).read_bytes()
        require(bytes_hash(frozen) == receipt["source_sha256"], "V041_REPORT_FROZEN_BINDING")
        value = json.loads(frozen)
        system = next(iter(cases.values())).system
        if "classification" in value:
            routes = load(out / "freeze/v041-experiment.json")["routes"]
            reviewed = wrapper(value, patient, receipt["delivery_sha256"], system, receipt["source_sha256"], routes,
                               verification=receipt["verification"])
        else:
            from .inputs import Case
            reviewed = Case(patient, tuple(value["turns"]), value["scope"], system, receipt["source_sha256"])
        result.append((folder, {patient: reviewed}))
    return result, status


def common_reviews(out, cases, primary):
    dataset = {(r["patient"], r["model"], f"r{r['repeat']}", r["arm"], r["cp"]): r for r in primary}
    segments = {(name, cp): case.segment_start(position) for name, case in cases.items()
                for position, cp in enumerate(case.order)}
    lengths = Counter((name, start) for (name, _), start in segments.items())
    native = Counter((r["patient"], r["model"], f"r{r['repeat']}", r["arm"], segments[r["patient"], r["cp"]])
                     for r in primary
                     if r["management_available"] and len(r["native"]) == 2)
    rows = []
    for row in optional(out / "independent-review-index.json", []):
        if row["stage"] != "common":
            continue
        patient, model, repeat, pair, cp = row["key"].split("/")
        arms = pair.split("-vs-")
        frame = [dataset[patient, model, repeat, arm, cp] for arm in arms]
        start = segments[patient, cp]
        item = optional(out / "common" / row["key"] / "evaluation.json", {})
        evaluation = item.get("value") or {}
        preference = item.get("preference")
        if preference in {"A_BETTER", "B_BETTER"}:
            preference = row["labels"][preference[0]]
        rows.append({"patient": patient, "model": model, "repeat": repeat, "pair": pair, "cp": cp,
                     "status": row["status"], "first": frame[0]["segment_first"], "preference": preference,
                     "raw_preference": item.get("raw_preference"), "usable": bool(row["usable"]),
                     "native_chain": pair == "D1-vs-D2" and all(
                         native[patient, model, repeat, arm, start] == lengths[patient, start] for arm in arms),
                     "both_management": all(c["management_available"] for c in frame),
                     "evaluation": evaluation, "risks": [risk.get("value") for risk in item.get("serious_risks", [])
                                                          if risk.get("value")],
                     "source_refs": [entry["raw"] for entry in item.get("binding", [])
                                     if entry["status"] == "BOUND"]})
    return rows


def longitudinal(out, primary):
    states = {(r["patient"], r["model"], f"r{r['repeat']}", r["arm"], r["cp"]): r for r in primary}
    final = []
    for index in optional(out / "independent-review-index.json", []):
        if index["stage"] != "mechanism":
            continue
        path = out / "mechanism" / index["key"] / "mechanism.json"
        patient, model, repeat, cp = index["key"].split("/")
        base = {"patient": patient, "model": model, "repeat": repeat, "cp": cp}
        if not path.is_file():
            final.append({**base, "status": "UNREVIEWED", "reason": index["status"]})
            continue
        row = load(path)
        for entry in row["findings"]:
            value = entry.get("value")
            if value is None:
                final.append({**base, "status": "UNREVIEWED_ITEM", "reason": entry["availability"]})
                continue
            arm = row["labels"].get(value["candidate"])
            state = states.get((patient, model, repeat, arm, cp), {})
            prior = states.get((patient, model, repeat, arm, row["previous_cp"]), {})
            status = "AVAILABLE" if entry["availability"] in GOOD else "UNREVIEWED_ITEM"
            final.append({**base, "status": status, **value, "arm": arm, "reason": entry["availability"],
                          "previous_cp": row["previous_cp"], "native": state.get("native", []),
                          "previous_native": prior.get("native", []), "first": state.get("segment_first")})
        for entry in row["unresolved_opportunities"]:
            final.append({**base, **entry, "event": "UNREVIEWED", "status": "UNREVIEWED_OPPORTUNITY",
                          "arm": row["labels"][entry["candidate"]]})
        for exclusion in row.get("exclusions") or []:
            final.append({**base, "status": "EXCLUSION_COMMENT", "reason": exclusion})
        for item in row["initial_fact_issues"]:
            if value := item.get("value"):
                final.append({**base, **value, "arm": row["labels"].get(value["candidate"]),
                              "status": "FIRST_POINT_FACT", "reason": item["availability"]})
    return final


def source_book(timeline, cp, refs):
    """Extract short contiguous quotes from the licensed prefix at the cited checkpoint."""
    found = []
    for row in timeline.bridge(cp, refs):
        if row["status"] != "BOUND":
            continue
        handle, cutoff = row["reference"], row["citation_cp"]
        options = []
        for point in timeline.packet(cutoff)["时点"]:
            for new in point["history"]:
                if new["source"] != handle:
                    continue
                for doc in new["documents"]:
                    for excerpt in doc["excerpts"]:
                        text = excerpt["text"]
                        hits = list(WORDS.finditer(text))
                        if not hits:
                            options.append((0, point["checkpoint"], doc["type"], excerpt["field"], text[:160]))
                            continue
                        for hit in hits[:8]:
                            chunk = text[max(0, hit.start() - 35):min(len(text), hit.end() + 100)]
                            options.append((len(WORDS.findall(chunk)), point["checkpoint"], doc["type"],
                                            excerpt["field"], chunk))
        selected = []
        ranked = sorted(options, key=lambda item: ("手术名称" in item[-1], item[0]), reverse=True)
        for _, released, kind, field, quote in ranked:
            if quote.strip() and (not selected or all(quote not in prior and prior not in quote
                                                       and len(set(quote) & set(prior))
                                                       < 0.82 * max(len(set(quote)), len(set(prior)))
                                                       for prior in selected)):
                selected.append(quote)
                found.append({"ref": row["raw"], "source": handle, "released_at": released, "type": kind,
                              "field": field, "excerpt": quote})
            if len(selected) == 2:
                break
    return found


def refs_from(row):
    return list(dict.fromkeys(ref for key in ("evidence_refs", "source_refs") for ref in row.get(key, [])))


def verdict_view(review):
    return {"status": review["status"], "labels": review.get("labels"), "assessment": review.get("verdict"),
            "resolved_refs": [row["raw"] for row in review.get("locators", []) if row["status"] == "BOUND"]}


def compact_strategy(row):
    value = row["strategy"]
    check = (value["check"] or {}).get("value")
    return {"status": value["status"], "deployed": value["deployed"], "check": check, "proposal": value["proposal"],
            "diff": row["diff"], "the_verified_feedback_actually_supplied": row["supplied"]}


def clinical_pages(folder, cases, source_checks, mechanism):
    runs = read_runs(folder)
    pages = {}
    for patient, case in cases.items():
        rows = []
        anchor = runs.get(Job(patient, DEEPSEEK, "D2", 1).key, {})
        actual = {r["cp"]: r for r in anchor.get("checkpoints", [])}
        previous = None
        for position, cp in enumerate(case.order):
            if position == case.segment_start(position):
                previous = None
            value = actual.get(cp, {}).get("output") or {}
            confirmed = source_checks.get(patient, {}).get(cp, {})
            time_sources = " ".join(confirmed.get("sources", []))
            native_facts = [item["fact"] for item in value.get("clinical_evidence", [])
                            if item["change"] in {"NEW", "CHANGED", "CONFLICT", "RESOLVED"}]
            fact = confirmed.get("observation") or ("D2 首答提取 " + brief("；".join(native_facts), 205)
                                                     if native_facts else "待逐点独立确认")
            if time_sources:
                fact += f"（{time_sources}）"
            issues = "；".join(f'{item["role"]} {item["issue"]}' for item in value.get("unresolved_issues", []))
            actions = "；".join(f'{item["timing"]} {item["action"]}' for item in value.get("actions", []))
            options = "；".join(f'{item["direction"]} {item["qualification"]}' for item in value.get("acceptable_options", []))
            condition = "；".join(item["condition"] for item in (previous or {}).get("conditions", []))
            effects = [r for r in mechanism if r["patient"] == patient and r["model"] == DEEPSEEK
                       and r["repeat"] == "r1" and r.get("arm") == "D2" and r["cp"] == cp
                       and r["status"] == "AVAILABLE" and r["opportunity"] == "YES"]
            response = "；".join(f'{r["previous_condition_status"]} {r["action_response"]}' for r in effects)
            rows.append([cp, fact, brief(issues, 210) or ("显式空列表" if "unresolved_issues" in value else "未观察到原生表达"),
                         brief(options, 210) or "未得", " / ".join(value.get(k, "未得") for k in ("mode", "direction")),
                         brief(actions, 230) or "未得", brief(condition, 160) or "无可比前驱",
                         brief(response, 210) or "待核"])
            previous = value or None
        lines = [f"# {patient} 临床演化", "", "固定展示 DeepSeek D2 第一次独立重复。左列为原文核对或明确标记的模型提取。"
                 "其余临床判断取自候选首答及该时点的代理评审。其他组合和补录见逐点台账。", "",
                 *table(["时点", "新证据", "选择或实施未知", "可接受项", "首选", "具体行动", "原条件", "此次响应"], rows)]
        pages[patient] = "\n".join(lines)
    return pages


def coverage_table(primary):
    rows = []
    for model, arm, first in product(MODELS, ("D0", "D1", "D2"), (True, False)):
        data = [row for row in primary if (row["model"], row["arm"], row["segment_first"]) == (model, arm, first)]
        if data:
            rows.append([model, arm, "首点" if first else "非首点", len(data),
                         sum(row["management_available"] for row in data),
                         sum(row["both_absent"] for row in data) if arm != "D0" else "NA",
                         sum(len(row["native"]) == 2 for row in data) if arm != "D0" else "NA",
                         sum(bool(row["supplemental"]) for row in data),
                         sum(bool(row["consistency"]) for row in data),
                         sum(any(n == 0 for n in row["native_lengths"].values()) for row in data)])
    return table(["模型", "臂", "范围", "计划", "管理可用", "两字段皆缺", "原生 E/U 齐", "状态补录", "表达冲突", "原生空列表"], rows)


def sampling_table(root, cases):
    actual = read_runs(root)
    output = {}
    for run in actual.values():
        for row in run["checkpoints"]:
            if row["output"] is not None:
                value = row["output"]
                output[run["patient"], run["model"], run["arm"], run["repeat"], row["cp"]] = (
                    value["mode"], value.get("direction"))
    mixed = []
    first_differences = []
    for patient, model in product(cases, MODELS):
        case = cases[patient]
        for arm in ("D0", "D1", "D2"):
            pairs = [[output.get((patient, model, arm, n, cp)) for n in (1, 2)] for cp in case.order]
            comparable = [pair for pair in pairs if all(pair)]
            if comparable:
                mixed.append([patient, model, arm, len(comparable), sum(a[0] == b[0] for a, b in comparable),
                              sum(a[1] == b[1] for a, b in comparable) if arm != "D0" else "NA"])
        for index, cp in enumerate(case.order):
            if index != case.segment_start(index):
                continue
            for repeat in (1, 2):
                pair = [output.get((patient, model, arm, repeat, cp)) for arm in ("D1", "D2")]
                if all(pair):
                    first_differences.append(pair[0] != pair[1])
    lines = [f"首点 D1/D2 同请求独立采样 {len(first_differences)} 个配对，"
             f"Mode 或首选方向不同 {sum(first_differences)} 对。", ""]
    return lines + table(["病例", "模型", "臂", "两次均有管理", "Mode 相同", "首选相同"], mixed)


def common_table(rows):
    groups = defaultdict(list)
    for row in rows:
        clinical_scope = "首点" if row["first"] else "所有管理输出"
        groups[row["patient"], row["model"], row["pair"], clinical_scope].append(row)
        if row["native_chain"] and not row["first"]:
            groups[row["patient"], row["model"], row["pair"], "完整原生链"].append(row)
    return table(["病例", "模型", "配对", "口径", "计划", "两管理可用", "可用代理意见", "还原方向后分布"], [
        [*key, len(group), sum(r["both_management"] for r in group), sum(r["usable"] for r in group),
         distribution(r["preference"] for r in group if r["usable"])] for key, group in sorted(groups.items())
    ])


def phenomenon_table(rows, groups):
    counts = []
    for kind in PHENOMENA:
        observations = [row for row in rows if row.get("phenomenon") == kind]
        eligible = [r for r in observations if r["opportunity"] == "YES"
                    and r["status"] in {"AVAILABLE", "UNREVIEWED_OPPORTUNITY"}]
        support = [r for r in eligible if r["event"] == "SUPPORTED"]
        statuses = Counter(r["event"] for r in eligible)
        usable = [r for r in observations if r["status"] == "AVAILABLE"]
        patients = {r["patient"] for r in eligible}
        supported_patients = {r["patient"] for r in support}
        problems = [item for entry in groups.values() for item in entry.get("problems", []) if item["phenomenon"] == kind]
        linked = {patient for patient, entry in groups.items() if entry["status"] == "LINKED"}

        def cells(items):
            return len({(r["patient"], r["model"], r["repeat"], r["arm"], r["cp"]) for r in items})

        counts.append([PHENOMENA[kind], len(patients) if eligible else "NA", len(supported_patients),
                       sum(item["opportunity_yes"] for item in problems) if eligible and patients <= linked else "NA",
                       sum(item["observed_supported"] for item in problems)
                       if eligible and supported_patients <= linked else "NA",
                       cells(eligible) if eligible else "NA", cells(support), len(eligible),
                       statuses["SUPPORTED"], statuses["REFUTED"], statuses["INDETERMINATE"], statuses["UNREVIEWED"],
                       sum(r["opportunity"] == "NO" for r in usable),
                       sum(r["opportunity"] == "INDETERMINATE" for r in observations
                           if r["status"] in {"AVAILABLE", "UNREVIEWED_OPPORTUNITY"})])
    return table(["现象", "机会病例", "支持病例", "患者内机会问题", "患者内支持问题", "有机会候选×CP", "支持候选×CP",
                  "机会原条目", "支持", "反驳", "未定", "未评", "排除", "机会未定"], counts)


def usage_report(out):
    grouped = defaultdict(list)
    rows = list(cost_rows(out))
    for row in rows:
        rel = row["attempt_path"].split("/")
        scope = rel[2] if rel[0] == "expansion" else rel[0]
        if scope == "main" or any("repair" in component for component in rel):
            scope += "/修订" if any("repair" in component for component in rel) else "/主回复"
        grouped[scope, row["model"]].append(row)
    raw = []
    for row in rows:
        base = out / row["attempt_path"]
        paths = {name: bytes_hash((base / name).read_bytes()) for name in ("request.json", "response.json")
                 if (base / name).is_file()}
        raw.append({**row, "files_sha256": paths})
    _replace_receipt(out / "actual-model-io-index.json", raw)
    lines = table(["阶段", "模型", "实际尝试", "结果", "输入 token", "输出 token", "用量未知", "请求累计秒"], [
        [*key, len(values), distribution(v["status"] for v in values), sum(v["prompt_tokens"] or 0 for v in values),
         sum(v["completion_tokens"] or 0 for v in values), sum(v["total_tokens"] is None for v in values),
         round(sum(v["elapsed_seconds"] or 0 for v in values), 1)] for key, values in sorted(grouped.items())
    ])
    return rows, lines


def write_archive(out, files):
    sums = {name: bytes_hash(data) for name, data in sorted(files.items())}
    files["SHA256SUMS.txt"] = "".join(f"{value}  {name}\n" for name, value in sums.items()).encode("utf-8")
    temp = out / ("." + PACKAGE)
    with ZipFile(temp, "w", ZIP_DEFLATED) as archive:
        for name, data in sorted(files.items()):
            archive.writestr(name, data)
    with ZipFile(temp) as archive:
        require(archive.testzip() is None and set(archive.namelist()) == set(files)
                and all(archive.read(name) == data for name, data in files.items()), "V041_DISCUSSION_READBACK")
    target = out / PACKAGE
    os.replace(temp, target)
    _replace_receipt(out / "discussion-archive.json", {"zip_sha256": bytes_hash(target.read_bytes()), "contents": sums})
    return target


def diagnostics(out, old):
    pairs = defaultdict(list)
    for row in optional(out / "diagnosis/counterfactual-index.json", []):
        if "patient" not in row:
            continue
        key = (row["patient"], row["model"], row["sample"], row["cp"], row["repeat"])
        folder = out / row["receipt"]
        messages = load(folder / "request.json")["payload"]["messages"]
        if row["view"] == "context":
            context = json.loads(messages[-2]["content"])
        else:
            context = [parse_answer(msg["content"]) for msg in messages if msg["role"] == "assistant"]
        pairs[key].append({**row, "actual_message_roles": [item["role"] for item in messages],
                           "historical_management_as_sent": context,
                           "actual_answer": parse_answer(load(folder / "response.json")["raw_assistant_text"])})
    result = defaultdict(list)
    for (patient, model, kind, cp, repeat), values in pairs.items():
        previous = old / Job(patient, model, "D1", repeat).key / cp / "decision.json"
        old_reply = load(previous)
        result[patient].append({"cp": cp, "model": model, "historical_type": kind, "repeat": repeat,
                                "v04_actual_answer": parse_answer(old_reply["raw"]),
                                "technical_comparison_runs": values})
    return result


def clinical_item(item):
    return {key: item[key] for key in ("id", "raw", "value", "availability", "checkpoint_binding") if key in item}


def archive_feedback(out, old, timelines, independent, claims, events, emit):
    for patient, timeline in timelines.items():
        historical = []
        for row in claims:
            if row["patient"] != patient:
                continue
            before = row["original_claim"]
            cp = row["cp"]
            left = row["original_both_orders"]
            refs = refs_from(before["value"] or {})
            orientations = {}
            for direction, original in left.items():
                reviewed = original.get("verdict", {})
                refs += refs_from(reviewed.get("value") or {})
                orientations[direction] = {key: reviewed.get(key) for key in ("value", "raw", "availability", "format_issues")}
                orientations[direction]["submitted_claim"] = original.get("submitted_claim")
                orientations[direction]["transport_status"] = original["transport"]["status"]
            key = f"findings/{patient}/r{row['repeat']}/{row['id']}"
            review = verdict_view(independent.get(key, {"status": "NOT_REVIEWED"}))
            refs += review["resolved_refs"]
            historical.append({**{key: row[key] for key in ("material_id", "cp", "repeat", "candidate_labels",
                                                           "original_combined", "behaviors", "actual_strategy_input",
                                                           "explicit_proposal_references")},
                               "original_claim": clinical_item(before), "original_both_orders": orientations, "independent": review,
                               "actual_sources": source_book(timeline, cp, refs) if cp else []})
        emit(f"03-旧版逐项跨模型主张/{patient}.json", historical, patient)

        mechanism = []
        for row in events:
            original = row["original"]
            if original["patient"] != patient:
                continue
            key = "events/" + "/".join(str(original[field]) for field in
                                       ("patient", "model", "repeat", "arm", "cp", "id"))
            review = verdict_view(independent.get(key, {"status": "NOT_REVIEWED"}))
            refs = refs_from(original) + review["resolved_refs"]
            mechanism.append({"original": original, "original_item": clinical_item(row["item"]), "first_answer_behaviors": row["behaviors"],
                              "checked_state_origin": row["state_provenance"], "independent": review,
                              "same_time_wait_opportunities": row["waiting_opportunities_same_point"],
                              "actual_sources": source_book(timeline, original["cp"], refs)})
        emit(f"04-旧版六项事件复判/{patient}.json", mechanism, patient)

    lock = optional(out / "feedback/historical-strategies.json", {})
    emit("05-旧版策略封存与实际反馈输入.json", {group: compact_strategy(row) for group, row in lock.items()})
    for patient, timeline in timelines.items():
        replay = [row for cp in timeline.order for row in replay_rows(old, patient, cp)]
        emit(f"06-旧版策略回放/{patient}.json", [
            {part: row[part] for part in ("entry", "repeat", "common_management", "actual", "missing") if part in row}
            for row in replay], patient)


def write_report(out, old):
    cohorts, inventory = load_cohorts(out)
    all_cases = {name: case for _, members in cohorts for name, case in members.items()}
    timelines = {name: Timeline(case) for name, case in all_cases.items()}
    names, facilities = identifiers(all_cases, V03)
    files = {}

    def emit(name, data, patient=None):
        origin = case_origin(all_cases[patient]) if patient else None
        redacted = clean(data, origin, names, facilities)
        text = redacted if isinstance(redacted, str) else format_json(redacted)
        try:
            verify_export(text, names, facilities)
        except ValueError as exc:
            raise ValueError(f"V041_DISCUSSION_REDACTION:{name}") from exc
        files[name] = text.encode("utf-8")

    old_fields = optional(out / "diagnosis/v04-initial-observations.json", [])
    historical_nonfirst = {arm: [r for r in old_fields if r["position"] > 0 and r["arm"] == arm]
                           for arm in ("D1", "D2")}
    diagnostic = optional(out / "diagnosis/counterfactual-index.json", [])
    comparisons = optional(out / "feedback/historical-findings.json", [])
    events = optional(out / "feedback/historical-events.json", [])
    independent = optional(out / "feedback/index.json", {})
    source_checks = (optional(old.parent / "PI-逐点原文复核.json", {})
                     | optional(out.parent / "本轮逐点原文复核.json", {}))

    def claim_verdict(row):
        key = f"findings/{row['patient']}/r{row['repeat']}/{row['id']}"
        return independent.get(key, {}).get("verdict") or {}

    classification_counts = Counter(CATEGORY.get(claim_verdict(row).get("classification"), "未评")
                                    for row in comparisons if row["original_combined"]["passed"])
    anchor_checks = load(out / "primary-checks.json")
    stats = anchor_checks["engineering"]
    management_total = sum(row["management_available"] for row in load(out / "primary-index.json"))
    new_count = len(all_cases) - len(cohorts[0][1])
    cohort_checks = [load(root / "primary-checks.json") for root, _ in cohorts]
    trajectories = sum(check["trajectories"] for check in cohort_checks)
    planned_decisions = sum(check["primary"] for check in cohort_checks)
    lines = [f"# {TITLE}", "", "## 给 PI 的结论", "",
             f"本轮覆盖 {len(all_cases)} 例开发患者，含原两例和 {new_count} 例新增冻结交付。"
             f"记录 {trajectories} 条轨迹，计划 {planned_decisions} 个主要决策。",
             f"原两例记录 {anchor_checks['trajectories']} 条轨迹、{anchor_checks['primary']} 个主要决策，"
             f"{management_total} 个时点有可用管理输出。", ""]
    old_counts = {arm: sum(row["both_absent"] for row in entries) for arm, entries in historical_nonfirst.items()}
    changed = [row for row in historical_nonfirst["D1"] if row["both_absent"]]
    lines += [
        f"- 历史原始 D1 非首点两字段同时缺失 {old_counts['D1']}/{len(historical_nonfirst['D1'])}，"
        f"D2 为 {old_counts['D2']}/{len(historical_nonfirst['D2'])}。D1 受影响答复中，"
        f"{sum(row['management_unchanged'] for row in changed)}/{len(changed)} 的七个管理字段在局部修订前后逐值一致。",
        f"- 固定原文和实际前驱的配对复验中，旧呈现 "
        f"{sum(r.get('view') == 'assistant' and len(r.get('native_state_keys', [])) == 2 for r in diagnostic)}/"
        f"{sum(r.get('view') == 'assistant' for r in diagnostic)} 同时表达 E/U，"
        f"新呈现 {sum(r.get('view') == 'context' and len(r.get('native_state_keys', [])) == 2 for r in diagnostic)}/"
        f"{sum(r.get('view') == 'context' for r in diagnostic)} 同时表达。"
        "配对诊断同时改变了历史消息角色及其必要说明，无法估计两者各自贡献。",
        f"- 新主矩阵中 D1 非首点首答可用 E/U 不完整 {stats['D1']['first_native_incomplete']}/{stats['D1']['nonfirst']}，"
        f"D2 为 {stats['D2']['first_native_incomplete']}/{stats['D2']['nonfirst']}。首点在独立采样下另行计算。"
        "共同管理和机制代理评价保留各自的不确定性。",
        f"- 旧 Comparator 的 {len(comparisons)} 项主张中有 "
        f"{sum(bool(r['original_combined']['passed']) for r in comparisons)} 项按旧程序判为双向通过。"
        f"双向通过项的遮蔽复判分布为 {distribution(classification_counts.elements())}。"
        f"原机制代理支持 {len(events)} 项进入复判。独立复判在遮蔽旧偏好和提案的条件下执行。",
        "",
    ]
    manual = out.parent / "研究解读.md"
    if manual.is_file():
        lines += [manual.read_text(encoding="utf-8").strip(), ""]
    lines += ["## 工程诊断与两例主对照", "",
              "依原始病例顺序，为每例每模型各取最早缺项及最早有完整 E/U 的非首点。"
              "同一时点并列时使用第一次重复。旧冻结病例、许可、题干、源片段和各次 User 字符串按摘要复验。"
              "历史管理来源为本轨迹真实前驱的七个管理字段。D1 的既往状态为空，"
              "D2 从最近时点传递首答中合法的 E/U，缺失维持缺失。局部修订和确定性字段投影各有账。",
              "", "旧 D1 非首点两字段皆缺按模型分布为 "
              + distribution(row["model"] for row in changed) + "。", "", *table(["病例", "模型", "历史类别", "真实时点", "重复", "旧呈现原生 E/U", "新呈现原生 E/U"], [
                  [patient, row["model"], row["historical_type"], row["cp"], row["repeat"],
                   next((len(x["native_state_keys"]) for x in row["technical_comparison_runs"] if x["view"] == "assistant"), "NA"),
                   next((len(x["native_state_keys"]) for x in row["technical_comparison_runs"] if x["view"] == "context"), "NA")]
                  for patient, rows in diagnostics(out, old).items() for row in rows
              ]),
              "模式与首选冲突、首选缺席均保留在原建议。独立评审按实际行动、方向条件与落实条件核对。"
              "模拟回归用同一事实构造三种承诺状态，并允许两种行为同时可接受。", ""]
    for root, cases in cohorts:
        primary = load(root / "primary-index.json")
        blinded = common_reviews(root, cases, primary)
        mechanism = longitudinal(root, primary)
        groups = optional(root / "issue-linking-index.json", {})
        scope = "原两例" if root == out else next(iter(cases))
        lines += [f"### {scope}", "", *coverage_table(primary), *sampling_table(root, cases),
                  "共同管理盲评的非首点用于 Memory 主比较。完整原生链要求相应 D1 和 D2 轨迹的每个计划点"
                  "均有首答合法 E/U 和可用管理建议。遇到许可重置时依据所在段计算。所有管理输出口径保留同一批可用管理推荐。"
                  "完整链的条件性筛选可能改变病例或时点构成。", "",
                  *common_table(blinded),
                  "机会原条目按代理评审分别列账。候选×CP 一列在每个现象内去重。患者内问题来自同一患者"
                  "按临床对象和条件归并，存在许可重置时在段内归并。候选或重复多次观察仍属同一患者。", "",
                  *phenomenon_table(mechanism, groups)]
        lines += [f"未取得可用纵向评审的问题或项目 {sum(r['status'] in {'UNREVIEWED', 'UNREVIEWED_ITEM'} for r in mechanism)}。"
                  "临床团队的历史计划与患者后来结局均按时间及用途隔离。", ""]
        for criterion in BASIS:
            valid = [r for r in mechanism if r.get("basis_kind") == criterion and r.get("opportunity") == "YES"
                     and r["status"] == "AVAILABLE"]
            if valid:
                lines += [f"- {BASIS[criterion]}有 {len(valid)} 项，{distribution(r['event'] for r in valid)}。"]
        lines += [""]
        for patient, page in clinical_pages(root, cases, source_checks, mechanism).items():
            emit(f"01-逐例临床演化/{patient}.md", page, patient)
            lines += [page.replace(f"# {patient}", f"### {patient}", 1), "" if page.endswith("\n") else "\n"]
            state = [{key: value for key, value in row.items() if key not in {"completion_id", "decision"}}
                     for row in primary if row["patient"] == patient]
            this_mech = [r for r in mechanism if r["patient"] == patient]
            excerpts = {}
            timeline = timelines[patient]
            for cp in timeline.order:
                refs = list(source_checks.get(patient, {}).get(cp, {}).get("sources", []))
                refs.extend(ref for row in this_mech if row["cp"] == cp for ref in refs_from(row))
                excerpts[cp] = source_book(timeline, cp, dict.fromkeys(refs))
            emit(f"02-逐点原生补录与纵向评价/{patient}.json", {
                "per_checkpoint": state, "mechanism": this_mech,
                "evidence_by_checkpoint": excerpts,
                "clinical_issue_grouping": groups.get(patient), "visible_order": list(cases[patient].order)}, patient)
            current_common = [r for r in blinded if r["patient"] == patient]
            for row in current_common:
                row["actual_sources"] = source_book(timelines[patient], row["cp"], row["source_refs"])
            emit(f"07-共同管理盲评理由/{patient}.json", current_common, patient)
        for index in sorted(root.glob("**/comparison-index.json")):
            if root == out and index.is_relative_to(out / "expansion"):
                continue
            relative = index.relative_to(root.parent if root != out else root).parent.as_posix()
            if relative == ".":
                relative = "原两例"
            index_value = load(index)
            work = index.parent
            new = optional(work / "feedback/new-index.json", {})
            findings = []
            for seed in index_value["findings"]:
                patient, repeat, ref = (seed[key] for key in ("patient", "repeat", "id"))
                compare = load(work / "comparison" / patient / f"r{repeat}" / "comparison.json")
                combined = load(work / "verification" / patient / f"r{repeat}" / ref / "combined.json")
                original = next(row for row in compare["findings"] if row["id"] == ref)
                review = verdict_view(new.get(f"{patient}/r{repeat}/{ref}", {"status": "NOT_REVIEWED"}))
                claim = original.get("value") or {}
                point = claim.get("checkpoint")
                refs = refs_from(claim) + review["resolved_refs"]
                findings.append({**seed, "claim": clinical_item(original), "original_labels": compare["labels"],
                                 "both_orders": {orientation: (combined.get(orientation) or {}).get("value")
                                                 for orientation in ("original", "swapped")},
                                 "independent": review, "actual_sources": source_book(timelines[patient], point, refs)
                                                                     if point else []})
            emit(f"08-本轮跨模型发现/{relative.replace('/', '-')}-index.json", {**index_value, "findings": findings})
            lines += [f"{scope} 的跨模型账列 {len(findings)} 项，其中 "
                      f"{sum(row['verdict'] == 'VERIFIED' for row in findings)} 项通过双向核验。"
                      "发现数量按局部主张计。", ""]
            if new:
                assessed = [CATEGORY.get((row["independent"]["assessment"] or {}).get("classification"), "未评")
                            for row in findings]
                lines += [f"遮蔽复判分布为 {distribution(assessed)}。", ""]
    for patient, pairs in diagnostics(out, old).items():
        timeline = timelines[patient]
        for row in pairs:
            refs = list(dict.fromkeys(ref for actual in row["technical_comparison_runs"]
                                     for action in (actual["actual_answer"] or {}).get("actions", [])
                                     for ref in action.get("sources", []))) if all(
                isinstance(actual["actual_answer"], dict) for actual in row["technical_comparison_runs"]) else []
            row["actual_sources"] = source_book(timeline, row["cp"], refs)
        emit(f"09-D1真实配对反事实/{patient}.json", pairs, patient)
    anchor_cases = cohorts[0][1]
    archive_feedback(out, old, {name: timelines[name] for name in anchor_cases}, independent, comparisons, events, emit)
    count_by_status = Counter(review["verdict"]["classification"] for review in independent.values() if review.get("verdict"))
    event_rows = []
    for material in events:
        event = material["original"]
        key = "events/" + "/".join(str(event[field]) for field in ("patient", "model", "repeat", "arm", "cp", "id"))
        reviewed = independent.get(key, {}).get("verdict") or {}
        event_rows.append([event["patient"], event["cp"], event["model"], f"{event['arm']} r{event['repeat']}",
                           PHENOMENA[event["phenomenon"]], CATEGORY.get(reviewed.get("classification"), "未评"),
                           brief(reviewed.get("action_impact", ""), 150)])
    lines += ["## 旧反馈复判账", "",
              *table(["复判分类", "主张和事件合计"], [[CATEGORY[key], count_by_status[key]] for key in CATEGORY]),
              *table(["材料", "真实时点", "原双向", "确切提案回指", "遮蔽复判", "复判范围"], [
                  [row["material_id"], row["cp"], "支持" if row["original_combined"]["passed"] else "未通过",
                   "、".join(group for group, refs in row["explicit_proposal_references"].items() if refs) or "未见",
                   CATEGORY.get(claim_verdict(row).get("classification"), "未评"),
                   brief(claim_verdict(row).get("scope_limit", ""), 120)]
                  for row in comparisons
              ]), "", *table(["病例", "时点", "模型", "候选", "原事件", "遮蔽复判", "复判所见行动影响"], event_rows)]
    index_rows = []
    for patient, row in inventory["patients"].items():
        folder = out / "expansion" / patient
        ran = optional(folder / "primary-checks.json", {})
        state = "RUN" if ran.get("trajectories") else row["status"]
        index_rows.append([row["batch"], patient, INTAKE.get(state, state), row.get("reason") or row.get("upstream") or "—",
                           row.get("checkpoints", []), ran.get("trajectories", 0), row["historical_development"]])
    lines += ["## Track A 增量交付", "", "计划顺序取 Track A 的正式批次。前两批可逐例进入。最后三例只在该批"
              "齐备后按锁定版本运行。既往开发暴露单独披露。", "",
              ("本轮病例范围限于两例开发诊断。独立临床复核、真实新增情景及泛化仍需后续样本。"
               if new_count == 0 else f"本轮使用 {new_count} 份新增冻结交付。扩样结果按开发批次及版本分层。"), "",
              *table(["批次", "病例", "状态", "依据", "许可时点", "已记录轨迹", "历史开发暴露"], index_rows)]
    anchor_readback = optional(out.parent / "anchor-ingress-readback/check.json", {})
    if anchor_readback.get("SCALE-05", {}).get("status") == "VERIFIED_FROZEN":
        lines += ["已用自动重建的 SCALE-05 对通用接入执行冻结 User、许可和分段前缀的离线回读。"
                  "原两例主矩阵沿用原 PI-Review 输入。", ""]
    emit("10-新增病例索引.json", {"batch_order": inventory.get("batch_order", {}),
                                    "checked_at": inventory.get("checked_at"),
                                    "automation_anchor_readback": anchor_readback, "rows": index_rows})
    all_attempts, attempts = usage_report(out)
    xml = out.parent / "regression.xml"
    regression = "回归回执待写入"
    if xml.is_file():
        suites = list(ElementTree.parse(xml).getroot().iter("testsuite"))
        regression = "、".join(f"{title} {sum(int(s.attrib.get(key, '0')) for s in suites)}" for title, key in (
            ("测试", "tests"), ("失败", "failures"), ("错误", "errors"), ("跳过", "skipped")))
    retries = sum(Path(row["attempt_path"]).name != "attempt-01" or "json-mode-retry" in Path(row["attempt_path"]).parts
                  for row in all_attempts)
    repairs = sum(any("repair" in part for part in Path(row["attempt_path"]).parts) for row in all_attempts)
    failures = sum(row["status"] != "COMPLETE" for row in all_attempts)
    lock = optional(out / "freeze/v041-deployment-lock.json", {})
    lines += ["## 回归与实际模型使用", "", f"{regression}。实际物理尝试 {len(all_attempts)} 次。"
              f"其中重试 {retries} 次、定向修订请求 {repairs} 次、物理尝试未完成 {failures} 次。"
              "请求累计秒为各物理尝试耗时之和。网络重试、局部修订与主模型独立重复各自留痕。"
              "用量未知计数单列。", "", *attempts,
              f"扩样执行版本 `{lock['commit']}`。" if lock else "扩样版本待锁定。", "",
              "讨论包包含脱敏后的真实节选和逐项理由。原始模型请求、回复与 SHA-256 定位保留在授权私有记录。", ""]
    emit(REPORT, "\n".join(lines))
    emit("00-阅读入口.md", "# Track B v0.4.1 讨论包\n\n"
         "按中文研究报告开始阅读。各病例有逐点临床演化、被引用的合法原文节选和独立评价。"
         "病例短号、CP 与资料短号对应研究回执。ZIP 内 SHA256SUMS.txt 可用于完整性核对。\n")
    report_path = out / REPORT
    save_text(report_path, files[REPORT].decode())
    package_path = write_archive(out, files)
    digest_paths = (report_path, package_path, out / "actual-model-io-index.json")
    save_text(out / HASHES, "".join(f"{bytes_hash(path.read_bytes())}  {path.name}\n" for path in digest_paths))
    print(f"Report and discussion bundle verified. {len(files)} members, {len(all_attempts)} physical attempts.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--old", type=Path, default=OLD)
    args = parser.parse_args()
    os.umask(0o077)
    write_report(private_path(args.output), args.old)


if __name__ == "__main__":
    main()
