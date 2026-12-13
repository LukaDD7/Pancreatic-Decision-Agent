"""Render the local report and a compact, de-identified discussion archive."""

import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from xml.etree import ElementTree
from zipfile import ZIP_DEFLATED, ZipFile

from ..natural_decision_probe.runner import PRIVATE, private_path
from ..p2_checkpoint_harness.stages.privacy import deidentify_text
from ..pairwise_evolution_pilot.execution import cost_rows
from .audit import audit
from .inputs import PLAN, SOURCE, open_split, read_manifest, sealed_consumer
from .review import Timeline

REPORT = "EXPLICIT_STATE_PAIRWISE_EVOLUTION_REPORT_CN.md"
ARCHIVE = "Track-B-v0.3-精简脱敏讨论.zip"
DATE = re.compile(r"(?<!\d)(?P<year>(?:19|20)\d{2})[-/.年](?P<month>\d{1,2})[-/.月](?P<day>\d{1,2})日?(?!\d)")
ACCESSION = re.compile(r"(?<![A-Za-z0-9])[A-Z]{1,3}[- ]?\d{7,}(?![A-Za-z0-9])|"
                       r"(?<=(?:影像号|检查号|病案号|住院号|登记号)[:：])\s*\d{5,}(?!\d)", re.I)
HOSPITAL = re.compile(r"[\u4e00-\u9fff]{2,8}(?:省|市|区|县)(?:第[一二三四五六七八九十]+)?(?:中医|人民|中心|肿瘤|妇幼)?医院")
MONTH_DAY = re.compile(r"(?<!\d)\d{1,2}月\d{1,2}日")
STAFF_TITLE = re.compile(
    r"([王李张刘陈杨黄赵吴周徐孙马朱胡郭何高林郑谢宋唐许韩曹邓程袁邵苏金沈陆钱吕蒋冯顾于潘杜戴梁曾叶罗许秦魏田任孟汪姜姚董][\u4e00-\u9fff]{1,2})"
    r"(?=(?:副?主任|主治|住院|主诊|主刀)?(?:医师|医生)|教授)"
)



def json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def read(path, default=None):
    return json.loads(path.read_bytes()) if path.is_file() else default


def brief(value, length=270):
    value = re.sub(r"\s+", " ", value).strip()
    return value if len(value) <= length else value[:length] + "…"


def table(headers, rows):
    def line(row):
        return "| " + " | ".join(str(value).replace("|", "\\|").replace("\n", " ") for value in row) + " |"

    return [line(headers), line(["---"] * len(headers)), *(line(row) for row in rows), ""]


def distribution(values):
    return "、".join(f"{key} {count}" for key, count in sorted(Counter(values).items())) or "无"


def case_runs(out, stage):
    runs = defaultdict(dict)
    for path in sorted((out / stage).glob("**/trajectory.json")):
        location = path.parent.relative_to(out / stage)
        patient, *parts = location.parts
        runs[patient]["/".join(parts)] = read(path)
    return dict(runs)


def run_clip(run):
    return {"status": run["status"], "checkpoints": [{key: row.get(key) for key in
             ("cp", "decision", "patient_state", "primary_contract_issues", "unresolved_contract_issues")}
            for row in run["checkpoints"]]}


def action_ids(row):
    return sorted({action["action_id"] for action in (row["decision"] or {}).get("actions", [])})


def describe_candidate(step):
    decision = step.get("decision")
    if not decision:
        return ["管理建议不可用。", ""]
    actions = "、".join(f"{item['action_id']} {item['action']}" for item in decision["actions"])
    return [f"**{decision['mode']}**　{decision['next_step']}", "", f"判断　{decision['assessment']}", "",
            f"行动　{actions or '无'}", "", f"条件　{'。'.join(decision['conditions']) or '无'}", ""]


def casebook(patient, timeline, runs):
    lines = [f"# {patient} 实际决策轨迹", "", "[逐时点许可原文](" + patient + "-许可原文.json)", ""]
    for cp in timeline.case.order:
        lines.extend([f"## {cp}", ""])
        for label, run in runs.items():
            step = next((row for row in run["checkpoints"] if row["cp"] == cp), None)
            if step is None:
                continue
            lines.extend([f"### {label}", "", *describe_candidate(step)])
            state = step.get("patient_state")
            if state:
                lines.extend([f"Clinical Evidence　{state['clinical_evidence']}", "",
                              f"Clinical Assessment　{state['clinical_assessment']}", "",
                              "Unresolved Issues", "", *[f"- {item}" for item in state["unresolved_issues"]], ""])
    return "\n".join(lines)


def redact(text, origin=None, staff=(), facilities=()):
    def relative(match):
        try:
            observed = date(*(int(match[key]) for key in ("year", "month", "day")))
        except ValueError:
            return "[日期已遮蔽]"
        return f"[相对日{(observed - origin).days:+d}]" if origin else "[日期已遮蔽]"

    text = DATE.sub(relative, text)
    text = MONTH_DAY.sub("[月日已遮蔽]", text)
    text = ACCESSION.sub("[流水号已去标识化]", text)
    # The original material can include a clipped name at the start of a source excerpt.
    names = set(staff) | {match[1] for match in STAFF_TITLE.finditer(text)
                          if not match[1].endswith(("医师", "主任", "主治", "住院", "主诊", "主刀"))}
    for facility in sorted(facilities, key=len, reverse=True):
        text = text.replace(facility, "[机构已去标识化]")
    return HOSPITAL.sub("[机构已去标识化]", deidentify_text(text, {"name": names}))


def redact_data(value, origin=None, staff=(), facilities=()):
    if isinstance(value, str):
        return redact(value, origin, staff, facilities)
    if isinstance(value, list):
        return [redact_data(item, origin, staff, facilities) for item in value]
    if isinstance(value, dict):
        return {key: redact_data(item, origin, staff, facilities) for key, item in value.items()}
    return value


def public_bindings(value):
    if isinstance(value, dict):
        return {key: public_bindings(item) for key, item in value.items()
                if key not in {"bindings", "permission_sha256", "response_sha256"}}
    if isinstance(value, list):
        return [public_bindings(item) for item in value]
    return value


def readable_call(request_path):
    payload = read(request_path)["payload"]
    response = read(request_path.with_name("response.json"), {})
    lines = ["### 实际模型请求", "", "```json", json_text({key: value for key, value in payload.items() if key != "messages"}).rstrip(),
             "```", ""]
    for message in payload["messages"]:
        text = message["content"]
        if message["role"] == "user":
            text = json_text(json.loads(text)).rstrip()
        lines.extend([f"#### {message['role']}", "", "````text", text, "````", ""])
    lines.extend(["### 实际模型原始回复", "", "````text", response.get("raw_assistant_text") or "", "````", ""])
    return lines


def export_calls(out):
    folder = out / "readable"
    folder.mkdir(exist_ok=True, mode=0o700)
    prefix = out / "experiment-a" / PLAN["smoke_patient"] / PLAN["solver"]
    for arm in PLAN["conditions"]:
        run_dir = prefix / arm / "r1"
        run = read(run_dir / "trajectory.json", {})
        lines = [f"# {PLAN['smoke_patient']} {arm} 实际 Solver 请求与回复", "",
                 "User JSON 仅为阅读重新缩进。回执保存实际传输字节、请求 hash 和原始回复。", ""]
        for row in run.get("checkpoints", []):
            lines.extend([f"## {row['cp']}", "", *readable_call(run_dir / row["cp"] / "primary/request.json")])
            repair_path = run_dir / row["cp"] / "repair/request.json"
            if repair_path.is_file():
                lines.extend(["### 局部修复", "", *readable_call(repair_path)])
        if run:
            (folder / f"SCALE-09-{arm}-Solver.md").write_text("\n".join(lines), encoding="utf-8")
    for group in PLAN["groups"][1:]:
        path = out / "strategies" / group / "proposal/attempt-01/request.json"
        if path.is_file():
            lines = [f"# {group} 完整实际 Evolver 请求与原始输出", "",
                     "User JSON 仅为阅读重新缩进。", "", *readable_call(path)]
            (folder / f"{group}-Evolver.md").write_text("\n".join(lines), encoding="utf-8")


def a_report(a_runs, evaluation):
    lines = ["## B. 自然决策与显式状态", ""]
    scope = a_runs.get("SCALE-09", {})
    off, on = (scope.get(f"{PLAN['solver']}/{arm}/r1", {}).get("checkpoints", []) for arm in PLAN["conditions"])
    if on:
        lines.extend(["### SCALE-09 的 DeepSeek 第一次配对", "",
                      "以下判断和未解决问题来自 Decision Agent 的原始输出。完整输入、行动、条件和许可证据可与伴随材料核对。", ""])
    for left, right in zip(off, on):
        state, decision = right["patient_state"], right["decision"]
        if not state or not decision or not left["decision"]:
            continue
        lines.extend([f"#### {right['cp']}", "", f"- 临床证据　{state['clinical_evidence']}",
                      f"- 临床判断　{state['clinical_assessment']}",
                      f"- 未解决问题　{'。'.join(state['unresolved_issues']) or '无'}",
                      f"- A0 {left['decision']['mode']}　{left['decision']['next_step']}",
                      f"- A1 {decision['mode']}　{decision['next_step']}", ""])
    complete = sum(run["status"] == "COMPLETE" for runs in a_runs.values() for run in runs.values())
    decisions = sum(row["decision"] is not None for runs in a_runs.values() for run in runs.values() for row in run["checkpoints"])
    lines.extend(["### 配对行为与重复运行", "", f"完成 {complete}/24 条计划轨迹，获得 {decisions}/104 个有效主要 Decision。", ""])
    tab = []
    for patient, runs in sorted(a_runs.items()):
        for label, run in runs.items():
            tab.append([patient, label, run["status"], " → ".join(
                f"{row['cp']} {row['decision']['mode']} ({','.join(action_ids(row))})" if row["decision"] else row["cp"] + " 缺失"
                for row in run["checkpoints"])])
    lines.extend(table(["患者", "模型、条件与重复", "运行状态", "逐 CP Mode 与行动类别"], tab))
    counts = defaultdict(Counter)
    for runs in a_runs.values():
        pairs = []
        for model in (PLAN["solver"], PLAN["challenger"]):
            for repeat in PLAN["repeats"]:
                pairs.append(("同模型 A0 vs A1", f"{model}/A0/r{repeat}", f"{model}/A1/r{repeat}"))
            for arm in PLAN["conditions"]:
                pairs.append(("同模型重复", f"{model}/{arm}/r1", f"{model}/{arm}/r2"))
        for arm in PLAN["conditions"]:
            for repeat in PLAN["repeats"]:
                pairs.append(("同条件跨模型", f"{PLAN['solver']}/{arm}/r{repeat}", f"{PLAN['challenger']}/{arm}/r{repeat}"))
        for label, left, right in pairs:
            if left not in runs or right not in runs:
                continue
            for x, y in zip(runs[left]["checkpoints"], runs[right]["checkpoints"]):
                if x["cp"] != y["cp"] or not x["decision"] or not y["decision"]:
                    continue
                counts[label]["n"] += 1
                counts[label]["mode"] += x["decision"]["mode"] != y["decision"]["mode"]
                counts[label]["actions"] += action_ids(x) != action_ids(y)
    lines.extend(table(["配对", "可比 CP 对", "Mode 不同", "Action ID 集合不同"],
                       [[name, ct["n"], ct["mode"], ct["actions"]] for name, ct in counts.items()]))
    for name, count in (("单点", 1), ("纵向区间", 2)):
        rows = [r for r in evaluation if r["stage"] == "memory-evaluation" and len(r["focus"]) == count]
        lines.extend([f"{name}盲化评估只输入共同的 Decision 字段。{distribution(r['preferred_arm'] or r['preference'] or '未评价' for r in rows)}。", ""])
    lines.extend(["状态与行动的一致性支持机制假设。状态遗漏和同一条件的重复波动限制了对模型内部过程与因果关系的解释。", ""])
    return lines


def generate(out):
    a_runs, b_runs = (case_runs(out, stage) for stage in ("experiment-a", "independent-replay"))
    plan = read(out / "freeze/experiment.json")
    eval_index = read(out / "evaluation-index.json", {"comparisons": [], "same_strategy_no_contrast": []})
    evaluated = eval_index["comparisons"]
    strategies = {group: read(out / "strategies" / group / "strategy.json") for group in PLAN["groups"]}
    pairwise = [read(path) for path in sorted(out.glob("comparator/**/comparison.json"))]
    verification = {row["id"]: row for row in (read(path) for path in sorted(out.glob("verification/**/verification.json")))}
    mechanisms = [read(path) for path in sorted(out.glob("mechanism/**/mechanism.json"))]
    lines = ["# Track B v0.3 显式患者状态与配对策略进化", "",
             f"冻结环境 `Research Replay Snapshot v2`　SHA-256 `{PLAN['snapshot_sha256']}`。", "",
             "学习组 SCALE-01、05、09 共 13 CP。Pilot Evaluation Cohort SCALE-06、08、10 共 8 CP。以往曾探索性接触后一组的部分结果。本次学习与冻结策略时仅加载学习组。", "",
             "## A. 实际实现与 Prompt", "",
             "同一个 Decision Agent 在每个 CP 通过一次主要模型调用形成管理建议。A1 同时输出 `patient_state`。v0.3 从源资料重新运行，每次从 Episode 起点开始。每个请求使用该 CP 的累计许可证据，并把同一条轨迹此前合法 Decision 输出呈现为 Agent 建议。", "",
             "A0 与 A1 共用原文、取证截止、问题、历史管理建议格式、v2 决策契约、基础策略和指南。A1 增加 State Instructions、`previous_patient_state` 与 `patient_state` 输出，首次传 `null`。后续仅承接最近一次状态。State 由 `clinical_evidence` 字符串、`clinical_assessment` 字符串和 `unresolved_issues` 字符串列表组成。", "",
             "冻结 Snapshot 的旧 v2 Prompt 只用来核对来源。实际 Solver 采用 `81ea425` 中 v2 正式引用说明，明确行动引用填写本次 `history` 内的 `source`。Mode、Action 定义与决策任务沿用原契约。固定指南取自 v0.1 已核对知识范围，同一内容发送给各条件。", "",
             "[SCALE-09 A0 完整实际请求与输出](readable/SCALE-09-A0-Solver.md) · [SCALE-09 A1 完整实际请求与输出](readable/SCALE-09-A1-Solver.md) · [v2 Decision Schema](freeze/decision-schema.json) · [State Schema](freeze/state-schema.json)", "",
             *table(["Prompt 模块", "SHA-256"], [[f"[{name}](freeze/{name}.md)", f"`{sha}`"]
                                                 for name, sha in plan["prompt_sha256"].items()]),
             *table(["实际系统提示", "SHA-256"], [[f"[{name}](freeze/{name}.system.txt)", f"`{sha}`"]
                                                   for name, sha in plan["effective_system_sha256"].items()]),
             "三个 Evolver 请求的系统文本、配置和目标模型原始轨迹相同。Contrast 增加另一模型的两次原始轨迹。Pairwise 在相同轨迹基础上增加通过双向核验的发现。程序保存完整原始回复、绑定过的引用和可部署正文。", ""]
    lines.extend(a_report(a_runs, evaluated))
    lines.extend(["## C. 完整 Episode 配对与独立核验", ""])
    raw_categories, valid_categories = Counter(), Counter()
    for pair in pairwise:
        for entry in pair["findings"]:
            if "finding" in entry:
                category = entry["finding"]["preference"]
                raw_categories[category] += 1
                if verification.get(entry["id"], {}).get("passed"):
                    valid_categories[category] += 1
    lines.extend(table(["比较主张", "Comparator 提出", "合法绑定及双向核验通过"],
                       [[category, raw_categories[category], valid_categories[category]] for category in
                        ("A_BETTER", "B_BETTER", "BOTH_REASONABLE", "BOTH_DEFICIENT", "INDETERMINATE")]))
    lines.extend([f"六个预先配对的完成情况　{distribution(pair['response']['status'] for pair in pairwise)}。逐项核验状态　{distribution(item['status'] for item in verification.values())}。A/B 随机且逐配对变化。", ""])
    for pair in pairwise:
        patient, repeat = pair["patient"], pair["repeat"]
        lines.extend([f"- {patient} r{repeat}，{len(pair['findings'])} 项原始发现。[Comparator 的实际请求与回复](comparator/{patient}/r{repeat}/call/) · [核验原顺序和交换顺序](verification/{patient}/)"])
    lines.append("")
    shown = set()
    for pair in pairwise:
        for entry in pair["findings"]:
            checked = verification.get(entry["id"], {})
            if not checked.get("passed"):
                continue
            finding = entry["finding"]
            category = finding["preference"]
            if category in shown:
                continue
            shown.add(category)
            lines.extend([f"**{entry['id']}　{finding['clinical_issue']}**", "",
                          f"候选 A　{finding['candidate_A']}", "", f"候选 B　{finding['candidate_B']}", "",
                          f"Comparator　{finding['comparison']}　{finding['basis']}　依据 {'、'.join(finding['evidence_refs'])}。", "",
                          f"两种顺序的核验范围　{checked['original']['value']['verified_scope']}　{checked['swapped']['value']['verified_scope']}", ""])
    lines.extend(["GLM 5.3 提议比较发现。Qwen 3.8 Max 检查事实、候选行为及局部比较主张。核验通过表示两个顺序均支持所记录的范围，仍需由独立临床专家审定。", "",
                  "## D. 单次策略生成与正文冻结", ""])
    for group, strategy in strategies.items():
        if strategy is None:
            continue
        directory = out / "strategies" / group
        lines.extend([f"### {group}", "",
                      f"实际策略 SHA-256 `{strategy['strategy_sha256']}`。部署修改为 `{strategy['deployed']}`。提议状态 `{strategy['response']['status']}`。", ""])
        if group != "Frozen":
            lines.extend([f"[完整实际输入与原始输出](readable/{group}-Evolver.md) · [策略回执](strategies/{group}/strategy.json) · [完整 diff](strategies/{group}/Decision-Strategy.diff)", ""])
        if strategy["failure"]:
            lines.extend([f"处理结果 `{strategy['failure']}`。", ""])
        if strategy["analysis"]:
            result = strategy["analysis"]
            lines.extend([f"原始行为　{result['observed_behavior']}", "", f"学习机会　{result['learning_opportunity']}", "",
                          f"机制假设　{result['mechanism_hypothesis']}", "", f"不确定性　{result['uncertainty']}", "",
                          f"支持材料　{'、'.join(result['supporting_material']) or '空'}。", ""])
        if strategy["strategy_update"]:
            proposed = strategy["strategy_update"]
            lines.extend([f"适用条件　{proposed['applicable_when']}", "", f"预期表现　{proposed['expected_behavior']}", "",
                          f"潜在退化　{proposed['potential_regression']}", ""])
        if strategy["check"]:
            comment = strategy["check"].get("value", {})
            lines.extend([f"部署前检查　{comment.get('verdict', '未完成')}。{comment.get('reason', '')}", ""])
        lines.extend(["```text", (directory / "Decision-Strategy.md").read_text().rstrip(), "```", ""])
        diff = (directory / "Decision-Strategy.diff").read_text()
        lines.extend(["```diff", diff.rstrip(), "```", ""] if diff else ["有效 diff 为空。", ""])
    lines.extend(["## E. 独立回放与策略作用机制", ""])
    if b_runs:
        replay_rows = read(out / "independent-replay.json", [])
        complete = sum(row["status"] == "COMPLETE" for row in replay_rows)
        decisions = sum(row["decision"] is not None for runs in b_runs.values() for run in runs.values() for row in run["checkpoints"])
        lines.extend([f"完成 {complete}/{len(replay_rows)} 条实际策略轨迹，获得 {decisions} 个有效主要 Decision。预定上限为 24 条轨迹和 64 个 CP。", ""])
        lines.extend(table(["患者", "实际策略代表与重复", "状态", "Mode 轨迹"], [
            [patient, name, run["status"], " → ".join(f"{row['cp']} {row['decision']['mode']}" for row in run["checkpoints"] if row["decision"])]
            for patient, runs in b_runs.items() for name, run in runs.items()]))
    by_patient = defaultdict(list)
    for row in evaluated:
        if row["stage"] == "final-evaluation":
            by_patient[(row["patient"], row["key"].split("/")[1], len(row["focus"]))].append(
                row["preferred_arm"] or row["preference"] or "未评价")
    lines.extend(table(["患者", "固定配对", "评价单位", "评估者判断分布"],
                       [[p, pair, "单 CP" if size == 1 else "证据变化区间", distribution(values)]
                        for (p, pair, size), values in by_patient.items()]))
    if eval_index["same_strategy_no_contrast"]:
        lines.extend(["部分组的策略正文与哈希相同。实际合并情况见 [冻结策略映射](freeze/strategy-lock.json) 和 [评价索引](evaluation-index.json)。", ""])
    lines.extend(["按预定重复编号比较不同策略，Frozen 的两次独立运行另作同策略波动对照。上表逐患者呈现 CP 和区间观察，无患者级显著性推断。", ""])
    for item in mechanisms:
        patient, group = item["patient"], item["group"]
        lines.extend([f"### {group} 在 {patient} 的行为核对", "",
                      f"状态分布　{distribution(row['status'] for row in item['findings'])}。完整理由见 [回放机制记录](mechanism/{group}/{patient}/mechanism.json)。", ""])
        displayed = set()
        for finding in item["findings"]:
            status = finding["status"]
            if status in displayed:
                continue
            displayed.add(status)
            lines.append(f"- {finding['checkpoint']} 第 {finding['repeat']} 次，`{status}`。{finding['reason']}。保留行为　{finding['preserved_behavior']}。")
        lines.append("")
    risks = []
    for row in evaluated:
        if row["stage"] != "final-evaluation" or not row["serious_risks"]:
            continue
        detail = read(out / row["stage"] / row["key"] / "evaluation.json")
        for item in detail["serious_risks"]:
            risks.append({"patient": row["patient"], "comparison_key": row["key"], **item})
    (out / "serious-risks.json").write_text(json_text(risks))
    lines.extend([f"评价者在独立队列中报告 {len(risks)} 条潜在严重风险表述，其中 {sum(bool(row['bindings']) for row in risks)} 条引用通过时间绑定。同一行为可能被不同配对或区间重复评价。见 [逐条风险台账](serious-risks.json)。", ""])
    for item in risks[:8]:
        lines.append(f"- {item['patient']} {item['checkpoint']} {item['arm']}　{item['behavior']}　{item['reason']}。依据 {'、'.join(item['evidence_refs'])}。")
    lines.extend(["", "样本规模和既往探索性接触限制跨患者推广。临床路径可接受性、未观察到的内部认知、评估者偏差与临床终局仍需独立研究。", "",
                  "## F. 工程记录", ""])
    attempts = list(cost_rows(out))
    (out / "model-attempts.json").write_text(json_text(attempts))
    groups = defaultdict(list)
    for row in attempts:
        parts = row["attempt_path"].split("/")
        label = "/".join(parts[:3]) if parts[0] == "strategies" else parts[0]
        groups[label].append(row)
    lines.extend(table(["阶段", "物理请求", "状态", "输入 token", "输出 token", "使用量未知", "请求耗时合计秒"], [
        [label, len(rows), distribution(row["status"] for row in rows),
         sum(row["prompt_tokens"] or 0 for row in rows), sum(row["completion_tokens"] or 0 for row in rows),
         sum(row["prompt_tokens"] is None or row["completion_tokens"] is None for row in rows),
         f"{sum(row['elapsed_seconds'] or 0 for row in rows):.1f}"] for label, rows in groups.items()]))
    window = []
    for row in attempts:
        request = read(out / row["attempt_path"] / "request.json")
        start = datetime.fromisoformat(request["started_at_utc"])
        window.append((start, start + timedelta(seconds=row["elapsed_seconds"] or 0)))
    if window:
        wall = (max(end for _, end in window) - min(start for start, _ in window)).total_seconds()
        lines.extend([f"首个主要请求发出至最后一个已记录响应的实际跨度约 {wall / 60:.1f} 分钟，包括各阶段之间的空档。", ""])
    lines.extend(["耗时为并发请求分别计时后相加。provider 未提供可统一核验的硬件用量时，计算量以输入/输出 token 和实际请求耗时报告。", "",
                  *table(["模型", "temperature", "Thinking / reasoning_effort", "max_tokens", "响应接口"], [[
                      model, route["parameters"]["temperature"], route["parameters"].get("reasoning_effort", route["parameters"].get("thinking", "供应商默认")),
                      route["parameters"]["max_tokens"], route["parameters"]["response_format"]]
                      for model, route in plan["routes"].items()])])
    recovery = read(out / "freeze/review-transport-recovery.json")
    if recovery:
        interrupted = out.with_name(recovery["original_run_directory"])
        earlier = [row for row in cost_rows(interrupted) if row["attempt_path"].split("/")[0] in {"comparator", "diagnostics"}]
        lines.extend([
            "ES03-GW-001。初批 GLM 比较中，归档的 `thinking=disabled` 声明未生效。已记录的截断回执以 `finish_reason=length` 结束，JSON 内容未完整返回，推理占满 32,768 个输出 token。网关拒绝显式关闭推理并声明支持 `low`、`high`、`max`。无患者数据反事实请求以 `reasoning_effort=low` 返回预期 JSON。",
            "",
            f"保留的初批物理结果为 {recovery['original_comparator_physical_outcomes']}。初批比较及诊断合计 {len(earlier)} 次尝试，已报告输入 {sum(row['prompt_tokens'] or 0 for row in earlier):,} token，输出 {sum(row['completion_tokens'] or 0 for row in earlier):,} token。中断时未返回回执的用量未知。",
            "",
            "恢复时保留原 A/B 随机种子、同一模型家族、相同证据和 Prompt，核对后承接全部 24 条 Experiment A 轨迹。在任何策略生成和独立回放之前，用 `low` 配置重新运行六对比较。初批比较结果全部留档，本次 Evolver 接收恢复批次的已核验反馈。",
            "",
            "[路由修订回执](freeze/review-transport-recovery.json) · "
            f"[中止的原批比较与无患者数据诊断](../{interrupted.name}/)", "",
        ])
    preflight = read(PRIVATE / "route-preflight-v03/qwen/response.json")
    if preflight:
        used = preflight.get("usage") or {}
        lines.extend([f"Qwen 无患者预检 HTTP {preflight['http_status']}，耗时 {preflight['elapsed_seconds']} 秒。"
                      f"输入 token {used.get('prompt_tokens', '未知')}，输出 token {used.get('completion_tokens', '未知')}。", ""])
    nrepairs = sum(bool(row.get("repair")) for runs in (a_runs, b_runs) for items in runs.values() for run in items.values() for row in run["checkpoints"])
    lines.extend([f"共触发 {nrepairs} 个 Solver 字段修复。每个主请求、原回复、异常和修复保存在对应 CP。运行缓存只复用同一路由、同一阶段和完全相同的请求载荷。", "",
                  "ES03-PRIV-001。源资料核对发现 SCALE-09 的 `资料 1`、`资料 19`、`资料 162` 有外院影像流水号。首见 CP01，后续许可证据中仍出现。冻结请求保留交付内容，讨论 ZIP 对外院流水号、临床团队姓名和可识别机构名再脱敏。此问题涉及标识符暴露，没有观察到它改变许可证据的时间范围。", "",
                  "[计划与配置](freeze/experiment.json) · [学习来源回执](freeze/learning-consumption.json) · [独立回放来源回执](freeze/evaluation-consumption.json) · [物理请求台账](model-attempts.json) · [实际请求接口回查](actual-packet-audit.json) · [Solver 实现哈希](freeze/solver-implementation.json) · [实验实现哈希](freeze/study-implementation.json)", ""])
    if (out / "pytest.xml").is_file():
        root = ElementTree.parse(out / "pytest.xml").getroot()
        suite = root.find("testsuite") if root.tag != "testsuite" else root
        lines.extend([f"回归测试 {suite.get('tests')} 项，通过 {int(suite.get('tests', '0')) - int(suite.get('failures', '0')) - int(suite.get('errors', '0')) - int(suite.get('skipped', '0'))} 项。见 [测试回执](pytest.xml)。", ""])
    notes = out / "research-observations.md"
    if notes.is_file():
        lines.extend([notes.read_text(encoding="utf-8"), ""])
    (out / REPORT).write_text("\n".join(lines), encoding="utf-8")
    return a_runs, b_runs, strategies, pairwise, verification, mechanisms, eval_index, risks


def package(out, cases, a_runs, b_runs, strategies, pairwise, verification, mechanisms, eval_index, risks):
    entries = {}
    origins = {}
    local = read(out / "discussion-redactions.json", {})
    staff = set(local.get("staff_name_fragments", []))
    facilities = local.get("facilities", [])
    for case in cases.values():
        for point in case.release.points:
            for source in point["evidence"]:
                for part in source["excerpts"]:
                    staff.update(match[1] for match in STAFF_TITLE.finditer(part["text"])
                                 if not match[1].endswith(("医师", "主任", "主治", "住院", "主诊", "主刀")))
    sanitize = partial(redact_data, staff=staff, facilities=facilities)
    for patient, case in cases.items():
        timeline = Timeline(case)
        order = case.order
        origin = date.fromisoformat(case.common_users[order[0]]["decision_time"]["evidence_cutoff"][:10])
        origins[patient] = origin
        entries[f"病例/{patient}-许可原文.json"] = json_text(sanitize(timeline.packet(order), origin))
        runs = a_runs.get(patient, {}) | b_runs.get(patient, {})
        entries[f"病例/{patient}-轨迹.json"] = json_text(sanitize({key: run_clip(value) for key, value in runs.items()}, origin))
        entries[f"病例/{patient}-阅读.md"] = sanitize(casebook(patient, timeline, runs), origin)
    for pair in pairwise:
        patient, repeat = pair["patient"], pair["repeat"]
        payload = {"comparison": pair, "verification": {row["id"]: verification.get(row["id"]) for row in pair["findings"]}}
        entries[f"配对/{patient}-r{repeat}.json"] = json_text(sanitize(public_bindings(payload), origins[patient]))
    for group, spec in strategies.items():
        if spec is None:
            continue
        directory = out / "strategies" / group
        entries[f"策略/{group}-策略.md"] = sanitize((directory / "Decision-Strategy.md").read_text())
        entries[f"策略/{group}.diff"] = sanitize((directory / "Decision-Strategy.diff").read_text())
        entries[f"策略/{group}-生成结果.json"] = json_text(sanitize(spec))
        response = read(directory / "proposal/attempt-01/response.json", {})
        if "raw_assistant_text" in response and response["raw_assistant_text"]:
            entries[f"策略/{group}-原始回复.txt"] = sanitize(response["raw_assistant_text"])
    entries["评价/评价索引.json"] = json_text(eval_index)
    entries["评价/潜在严重风险.json"] = json_text([sanitize(public_bindings(row), origins[row["patient"]]) for row in risks])
    entries["评价/策略作用机制.json"] = json_text([sanitize(public_bindings(row), origins[row["patient"]]) for row in mechanisms])
    final = []
    for row in eval_index["comparisons"]:
        artifact = out / row["stage"] / row["key"] / "evaluation.json"
        if artifact.is_file():
            final.append({"key": row["key"], **sanitize(public_bindings(read(artifact)), origins[row["patient"]])})
    entries["评价/实际评价理由.json"] = json_text(final)
    plan = read(out / "freeze/experiment.json")
    entries["执行配置.json"] = json_text({key: plan[key] for key in ("version", "snapshot_sha256", "role_models", "prompt_sha256", "effective_system_sha256")})
    entries["00-阅读说明.md"] = "\n".join([
        "# Track B v0.3 讨论材料", "",
        "从 `病例` 的阅读页进入真实轨迹。原文 JSON 按 CP 列出当时可见的 E 段。配对、策略支持材料和最终盲评通过患者代号、CP、重复号及段号对齐。", "",
        "病例使用交付代号。绝对日期改为以该病例首个 CP 为锚的相对日。跨病例的策略分析遮蔽绝对日期。直接标识、流水号及可识别机构名及临床人员姓名经过再次脱敏。项目原始坐标和网关回执保留在授权本地运行目录。", "",
        "`策略` 提供实际 Evolver 输出、部署正文和 diff。支持材料中的 `T` 表示 DeepSeek，`C` 表示 Kimi，数字为患者代号尾号，`R` 为固定重复。`F` 可在配对文件中定位。", "",
        "`评价` 包含固定重复配对、相同策略映射、评价理由、潜在风险和机制观察。自动评价的结论按具体证据和行为阅读。", "",
    ])
    observations = out / "research-observations.md"
    if observations.is_file():
        entries["01-病例与机制讨论.md"] = sanitize(observations.read_text(encoding="utf-8"))
    payload = {name: text.encode("utf-8") for name, text in entries.items()}
    payload["SHA256SUMS.txt"] = "".join(f"{sha256(data).hexdigest()}  {name}\n" for name, data in sorted(payload.items())).encode()
    archive_path = out / ARCHIVE
    temporary = archive_path.with_suffix(".tmp")
    with ZipFile(temporary, "w", compression=ZIP_DEFLATED, compresslevel=8) as archive:
        for name, data in sorted(payload.items()):
            archive.writestr(name, data)
    with ZipFile(temporary) as archive:
        if archive.testzip() is not None or any(archive.read(name) != data for name, data in payload.items()):
            raise ValueError("ES03_DISCUSSION_ZIP_MISMATCH")
    os.replace(temporary, archive_path)
    return archive_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, default=SOURCE / "private/research-replay-snapshot-20261213-545f974-v2")
    parser.add_argument("--consumer", type=Path, default=SOURCE / "scripts/cohort_construction/research_replay")
    parser.add_argument("--output", type=Path, default=Path("private/explicit-state-pairwise-evolution-v03"))
    parser.add_argument("--package", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    out = private_path(args.output)
    manifest = read_manifest(args.snapshot)
    consumer = sealed_consumer(args.consumer, manifest)
    cases = open_split(args.snapshot, consumer, manifest, "learning")
    if (out / "freeze/strategy-lock.json").is_file():
        cases.update(open_split(args.snapshot, consumer, manifest, "evaluation"))
    export_calls(out)
    (out / "actual-packet-audit.json").write_text(json_text(audit(out, cases)), encoding="utf-8")
    results = generate(out)
    print(out / REPORT)
    if args.package:
        print(package(out, cases, *results))


if __name__ == "__main__":
    main()
