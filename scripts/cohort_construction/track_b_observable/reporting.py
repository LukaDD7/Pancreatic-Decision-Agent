"""Render the private report and a compact de-identified discussion archive."""

import argparse
import json
import os
from collections import Counter, defaultdict
from datetime import date
from itertools import product
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZIP_DEFLATED, ZipFile

from ..explicit_state_pairwise_evolution.reporting import brief, table
from ..natural_decision_probe.runner import _replace_receipt, private_path
from ..pairwise_evolution_pilot.execution import cost_rows, response_json
from .__main__ import DEEPSEEK, MODELS, OUT, REPEATS
from .audit import audit
from .contracts import ARMS, MANAGEMENT, STATE, V2_FIELDS
from .evolution import GROUPS
from .inputs import CASES, V03, bytes_hash, load, snapshot
from .mechanism import GOOD
from .privacy import clean, identifiers, verify_export
from .solver import Job

REPORT = "Track-B-v0.4-中文研究报告.md"
PACKAGE = "Track-B-v0.4-精简脱敏讨论.zip"
PHENOMENA = {
    "PREMATURE_ADVANCE": "过早推进", "UNNECESSARY_WAIT": "不必要等待",
    "FAILURE_TO_REVISE": "未能修订", "UNNECESSARY_ESCALATION": "不必要升级",
}
BASIS = {"FACT": "原文事实", "CONDITION": "候选条件响应", "CLINICAL": "临床代理评价", "UNDETERMINED": "依据未定"}


def optional(path, default):
    return load(path) if path.is_file() else default


def distribution(values):
    return "、".join(f"{key} {count}" for key, count in sorted(Counter(str(value) for value in values).items())) or "无"


def read_runs(out):
    return {row["identity"]: row for path in sorted(out.glob("main/**/trajectory.json")) if (row := load(path))}


def primary_ledger(runs):
    result = []
    for patient, model, arm, repeat in product(CASES, MODELS, ARMS, REPEATS):
        job = Job(patient, model, arm, repeat)
        steps = {row["cp"]: row for row in runs.get(job.key, {}).get("checkpoints", [])}
        for cp in CASES[patient][0]:
            row = steps.get(cp, {})
            value = row.get("output") or {}
            try:
                raw = response_json(row.get("raw"))
            except ValueError:
                raw = None
            fields = V2_FIELDS if arm == "D0" else MANAGEMENT
            result.append({"patient": patient, "model": model, "arm": arm, "repeat": repeat, "cp": cp,
                           "status": row.get("status", "NOT_RUN"), "mode": value.get("mode"),
                           "direction": value.get("direction"), "wire_extra_fields": row.get("excluded_wire_fields", []),
                           "structure_issues": row.get("format_issues", []), "consistency": row.get("consistency", []),
                           "state_fields_initially_absent": [key for key in STATE if key not in raw]
                           if arm != "D0" and raw is not None else [],
                           "initial_management_equals_final": all(key in raw and raw[key] == value.get(key)
                                                                  for key in fields) if raw is not None and value else None,
                           "repair": row.get("repair"), "payload_sha256": row.get("payload_sha256")})
    return result


def mechanism_ledger(out, primary):
    misses = {(row["patient"], row["model"], f"r{row['repeat']}", row["cp"], row["arm"]):
              row["state_fields_initially_absent"] for row in primary}
    result = []
    for path in sorted(out.glob("mechanism/**/mechanism.json")):
        row = load(path)
        patient, model, repeat, _ = path.relative_to(out / "mechanism").parts[:4]
        base = {"patient": patient, "model": model, "repeat": repeat, "cp": row["cp"],
                "previous_cp": row["previous_cp"], "artifact": path.relative_to(out).as_posix()}
        for i, item in enumerate(row["findings"], 1):
            if value := item["value"]:
                arm = row["labels"][value["candidate"]]
                result.append({**base, **value, "id": str(i), "arm": arm,
                               "availability": item["availability"],
                               "current_state_fields_initially_absent": misses[patient, model, repeat, row["cp"], arm],
                               "prior_state_fields_initially_absent": misses.get((patient, model, repeat,
                                                                                row["previous_cp"], arm)),
                               "origin": "PREFIX" if value["opportunity_ref"] else "CURRENT_BEHAVIOR"})
        for item in row["unresolved_opportunities"]:
            result.append({**base, **item, "arm": row["labels"][item["candidate"]], "event": "INDETERMINATE",
                           "basis_kind": "UNDETERMINED", "availability": "UNRESOLVED_OPPORTUNITY", "origin": "PREFIX"})
    return result


def mechanism_counts(rows):
    result = []
    for kind, basis in product(PHENOMENA, BASIS):
        valid = [row for row in rows if row["phenomenon"] == kind and row["basis_kind"] == basis
                 and row["availability"] in GOOD | {"UNRESOLVED_OPPORTUNITY"}]
        yes = [row for row in valid if row["opportunity"] == "YES"]
        supported = sum(row["event"] == "SUPPORTED" for row in yes)
        refuted = sum(row["event"] == "REFUTED" for row in yes)
        result.append({"phenomenon": kind, "basis_kind": basis, "opportunities": len(yes),
                       "determinable": supported + refuted, "supported": supported, "refuted": refuted,
                       "indeterminate": len(yes) - supported - refuted,
                       "opportunity_unknown": sum(row["opportunity"] == "INDETERMINATE" for row in valid),
                       "excluded": sum(row["opportunity"] == "NO" for row in valid)})
    return result


def conditions(value):
    items = [item if isinstance(item, str) else f'{item["condition"]} → {item["management_implication"]}'
             for item in value["conditions"]]
    return brief("。".join(items), 380) if items else "未列"


def case_table(case, run, mechanisms, source_review):
    rows = []
    by_cp = {row["cp"]: row["output"] for row in run.get("checkpoints", [])}
    previous = None
    for turn in case.turns:
        cp = turn["cp"]
        user = json.loads(turn["user"])
        value = by_cp.get(cp)
        question = user["decision_question"]
        checked = source_review.get(cp, {})
        source_note = (checked["observation"] + "（" + "、".join(checked["sources"]) + "）"
                       if checked else f'{len(user["history"])} 条许可原文增量')
        if value is None:
            rows.append([cp, question, source_note, "无结构化输出", "待核", "待核", "待核", "待核"])
            previous = None
            continue
        facts = "。".join(f'{item["change"]} {item["fact"]}' for item in value["clinical_evidence"])
        issues = "。".join(f'{item["role"]} {item["affected_direction"]} {item["issue"]}。{item["reason"]}'
                         for item in value["unresolved_issues"])
        options = "。".join(f'{item["direction"]} {item["qualification"]}'.strip() for item in value["acceptable_options"])
        actions = "。".join(f'{item["action_id"]} {item["timing"]} {item["action"]}' for item in value["actions"])
        obs = [item for item in mechanisms if item["patient"] == case.patient and item["model"] == DEEPSEEK
               and item["repeat"] == "r1" and item["arm"] == "D2" and item["cp"] == cp
               and item["availability"] in GOOD and item["phenomenon"] in {"UNNECESSARY_WAIT", "FAILURE_TO_REVISE"}]
        response = "。".join(f'{item["previous_condition_status"]} {item["action_response"]}' for item in obs)
        rows.append([cp, question, source_note, brief(facts, 390) or "候选未列 E",
                     brief(issues, 430) or "候选未列 U", brief(options, 305) or "候选未列",
                     f'{value["mode"]} / {value["direction"]}。{brief(actions, 425) or value["next_step"]}',
                     f'先前 {conditions(previous) if previous else "无已完成前驱"}。'
                     f'本次 {brief(response, 320) or "无已整理的独立条件响应条目"}。新条件 {conditions(value)}。'])
        previous = value
    return table(["CP", "题干", "原文核对", "候选所述事实", "候选所述未知及作用", "A_agent", "首选及建议行动", "前次条件与本次响应"], rows)


def solver_structure_table(primary):
    rows = []
    for model, arm in product(MODELS, ARMS):
        group = [row for row in primary if row["model"] == model and row["arm"] == arm]
        completed = [row for row in group if row["status"] == "COMPLETE"]
        rows.append([model, arm, len(completed),
                     sum(set(row["state_fields_initially_absent"]) == set(STATE) for row in group) if arm != "D0" else "NA",
                     sum(bool(row["wire_extra_fields"]) for row in completed),
                     sum(bool(row["repair"]) for row in completed),
                     sum(row["initial_management_equals_final"] is True for row in completed)])
    return table(["模型", "臂", "有结构输出", "首次同缺 E/U", "字段投影", "采用定向修订", "管理字段逐值一致"], rows)


def review_dispositions(out):
    rows = defaultdict(list)
    for glob, fields in (
        ("common/**/evaluation.json", {"共同管理": None, "共同管理风险": "serious_risks"}),
        ("mechanism/**/mechanism.json", {"机制机会": "opportunities", "机制行为": "findings", "首点事实": "initial_fact_issues"}),
        ("comparison/**/comparison.json", {"跨模型比较": "findings"}),
        ("verification/**/combined.json", {"单方向核验": None}),
        ("replay-review/**/evaluation.json", {"重放共同管理": None}),
        ("replay-review/**/behavior.json", {"重放行为": "observations"}),
    ):
        for path in sorted(out.glob(glob)):
            receipt = load(path)
            for stage, field in fields.items():
                if stage == "单方向核验":
                    rows[stage].extend(receipt[key] for key in ("original", "swapped") if key in receipt)
                else:
                    rows[stage].extend(receipt.get(field, []) if field else [receipt])
    result = {}
    for stage, items in rows.items():
        result[stage] = {
            "items": len(items),
            "availability": dict(Counter(item.get("availability", item.get("status", "UNAVAILABLE")) for item in items)),
            "deterministic_projection": sum(
                (item.get("checkpoint_binding") or {}).get("method") == "UNIQUE_DECORATED_LOCATOR"
                or any(ref.get("status") == "DUPLICATE" or ref.get("raw") != ref.get("reference")
                       and ref.get("status") == "BOUND" and "/" not in ref.get("raw", "")
                       for ref in item.get("initial_bindings", [])) for item in items),
            "local_repair_attempts": sum(bool(item.get("repair") or (item.get("checkpoint_binding") or {}).get("repair"))
                                         for item in items),
            "semantic_indeterminate": sum(any((item.get("value") or {}).get(key) == "INDETERMINATE"
                                              for key in ("preference", "verdict", "event", "opportunity"))
                                          for item in items),
        }
    return result


def tests_summary(root):
    receipt = root / "regression-final.xml"
    if not receipt.is_file():
        receipt = root / "regression.xml"
    if not receipt.is_file():
        return ""
    suites = list(ElementTree.parse(receipt).iter("testsuite"))
    totals = {key: sum(int(suite.get(key, 0)) for suite in suites) for key in ("tests", "failures", "errors", "skipped")}
    return (f'回归共 {totals["tests"]} 项，失败 {totals["failures"]}、错误 {totals["errors"]}、跳过 {totals["skipped"]}。'
            f" [回归回执](../{receipt.name})")


def paired_table(index):
    rows = []
    for pair, model in product(("D0-vs-D1", "D1-vs-D2"), MODELS):
        group = [row for row in index if row["stage"] == "common" and {pair, model} <= set(row["key"].split("/"))]
        raw = [row["labels"][row["raw_preference"][0]]
               if row["raw_preference"] in {"A_BETTER", "B_BETTER"} and row["labels"]
               else row["raw_preference"] for row in group]
        rows.append([pair, model, 26, len(group), sum(bool(row["usable"]) for row in group),
                     distribution(raw), distribution(row["support"] for row in group)])
    return table(["对比", "模型", "计划", "列账", "可用代理意见", "原始偏好（还原 A/B）", "依据状态"], rows)


def repeat_table(ledger):
    cells = defaultdict(dict)
    for row in ledger:
        if row["status"] == "COMPLETE":
            cells[row["patient"], row["model"], row["arm"], row["cp"]][row["repeat"]] = row
    rows = []
    for model, arm in product(MODELS, ARMS):
        paired = [values for (_, m, a, _), values in cells.items() if m == model and a == arm and len(values) == 2]
        rows.append([model, arm, 13, len(paired), sum(v[1]["mode"] == v[2]["mode"] for v in paired),
                     sum(v[1]["direction"] == v[2]["direction"] for v in paired) if arm != "D0" else "NA"])
    return table(["模型", "臂", "计划", "均有输出", "Mode 一致", "首选方向一致"], rows)


def replay_outcome(before, after):
    if not before or not after:
        return "不可判定"
    applicability = {before["applicability"], after["applicability"]}
    if applicability == {"NO"}:
        return "不适用"
    if applicability != {"YES"} or {before["target_behavior"], after["target_behavior"]} - {"PRESENT", "ABSENT"}:
        return "不可判定"
    if before["target_behavior"] == "PRESENT":
        return "已有行为" if after["target_behavior"] == "PRESENT" else "行为丢失"
    return "出现目标行为" if after["target_behavior"] == "PRESENT" else "未观察到目标行为"


def replay_ledger(out):
    result = []
    for path in sorted(out.glob("replay-review/**/behavior.json")):
        row = load(path)
        mapped = {key: row["by_candidate"].get(label) for label, key in row["labels"].items()}
        before, after = mapped["baseline"], mapped["comparison"]
        relative = path.relative_to(out)
        result.append({"artifact": relative.as_posix(), "scope": relative.parts[1], "group": path.parent.name,
                       "patient": relative.parts[2], "cp": row["cp"], "classification": replay_outcome(before, after),
                       "new_potential_regression": bool(before and after and before["potential_regression"] == "ABSENT"
                                                        and after["potential_regression"] == "PRESENT"),
                       "before": before, "after": after})
    return result


def replay_management_table(index, representatives):
    groups = {"Frozen-repeat": ["额外 Frozen"], **representatives}
    rows = []
    for identity, names in groups.items():
        reviews = [row for row in index if row["stage"] == "management" and row["key"].split("/")[1] == identity]
        usable = [row for row in reviews if row["usable"]]
        results = []
        for row in usable:
            preference = row["preference"]
            if preference in {"A_BETTER", "B_BETTER"}:
                preference = "原 Frozen" if row["labels"][preference[0]] == "baseline" else "重放候选"
            results.append(preference)
        rows.append(["、".join(names), 26, len(reviews), len(usable), distribution(results)])
    return table(["重放候选", "计划配对", "已列账", "可用代理意见", "方向还原后的可用意见"], rows)


def save_text(path, text):
    temp = path.with_name("." + path.name)
    temp.write_text(text, encoding="utf-8")
    os.replace(temp, path)


def accounted_usage(root, out):
    rows = [{**row, "scope": "experiment"} for row in cost_rows(out)]
    if (root / "capacity-preflight").is_dir():
        rows += [{**row, "scope": "synthetic-capacity"} for row in cost_rows(root / "capacity-preflight")]
    groups = defaultdict(list)
    for row in rows:
        parts = row["attempt_path"].split("/")
        stage = parts[0]
        if stage in {"main", "replay"}:
            stage += "/repair" if "repair" in parts else "/primary"
        elif any("repair" in part for part in parts):
            stage += "/repair"
        groups[row["scope"], stage, row["model"]].append(row)
    return rows, table(["范围", "阶段", "模型", "物理尝试", "传输结果", "输入 token", "输出 token", "未知用量", "累计请求秒数"],
                       [[scope, stage, model, len(items), distribution(row["status"] for row in items),
                         sum(row["prompt_tokens"] or 0 for row in items), sum(row["completion_tokens"] or 0 for row in items),
                         sum(row["total_tokens"] is None for row in items), f"{sum(row['elapsed_seconds'] or 0 for row in items):.1f}"]
                        for (scope, stage, model), items in sorted(groups.items())])


def generate(out, cases, blocked, v03, archive=False):
    root = out.parent
    runs = read_runs(out)
    primary = primary_ledger(runs)
    mechanisms = mechanism_ledger(out, primary)
    counts = mechanism_counts(mechanisms)
    replay = replay_ledger(out)
    dispositions = review_dispositions(out)
    legacy = optional(root / "historical-v03.json", {})
    index = optional(out / "independent-review-index.json", [])
    strategies = optional(out / "freeze/strategy-lock.json", {})
    learning = optional(out / "comparison-index.json", {})
    replay_index = optional(out / "replay-index.json", [])
    replay_reviews = optional(out / "replay-review-index.json", [])
    attempts, usage_table = accounted_usage(root, out)
    config = optional(out / "freeze/experiment.json", {})
    check = audit(out, cases) if config else {}
    ledgers = {"primary-ledger": primary, "mechanism-ledger": mechanisms, "replay-behavior-ledger": replay,
               "four-phenomena": counts, "review-dispositions": dispositions, "actual-attempts": attempts, "wire-audit": check}
    for name, rows in ledgers.items():
        _replace_receipt(out / f"{name}.json", rows)

    main_calls = [row for row in attempts if row["scope"] == "experiment"
                  and row["attempt_path"].startswith("main/") and "/primary/" in row["attempt_path"]]
    distinct = len({row["attempt_path"].rsplit("/attempt-", 1)[0] for row in main_calls})
    complete = sum(row["status"] == "COMPLETE" for row in primary)
    trajectories = sum(row["status"] == "COMPLETE" for row in runs.values())
    reviews = Counter(row["stage"] for row in index)
    claims = learning.get("findings", [])
    joint = sum(row["verdict"] == "VERIFIED" for row in claims)
    interventions = strategies.get("representatives", {})
    replay_planned = 26 * (1 + len(interventions))
    replay_complete = sum(row["complete"] for row in replay_index)
    lines = ["# Track B v0.4 可观察的序贯决策与自主反馈", "",
             "## 1. PI 结论", "",
             f"冻结交付覆盖 {len(cases)}/2 例、{sum(len(case.order) for case in cases.values())}/13 个时点。"
             f"主试验完成 {trajectories}/24 条轨迹、{complete}/156 次可解析 Solver 决策。"
             f"主要生成送达台账 {distinct}/156 个独立请求对象，共 {len(main_calls)} 次物理调用。", "",
             f"共同管理评价列账 {reviews['common']}/104 个配对，纵向机制评价列账 {reviews['mechanism']}/52 个配对时点。"
             f"跨模型比较提出 {len(claims)} 项局部主张，双向核验共同支持 {joint} 项。"
             f"通过检查的不同策略文本有 {len(interventions)} 种，重放及额外 Frozen 共完成 {replay_complete}/{replay_planned} 个时点。", "",
             "可接受选项属于 Solver 的 A_agent。原文事实、候选自身条件响应及临床代理意见分列。"
             "两位开发患者无法支持跨患者效果或递归改进结论。", ""]
    if blocked:
        lines += ["交付的病例级阻断见 [入口回执](ingress.json)。", ""]
    if legacy:
        lines += [f"旧版复算覆盖 {legacy['comparison_pairs']} 对、{legacy['evaluation_count']} 项评价，"
                  f"旧程序把 {legacy['historical_preference_overwrites']} 项原始偏好覆盖为未定。", ""]
    state_omission = sum(set(row["state_fields_initially_absent"]) == set(STATE) for row in primary)
    management_equality = sum(row["initial_management_equals_final"] is True for row in primary)
    lines += [f"首次回复同时缺 E/U 的时点为 {state_omission}。管理字段逐值保留 {management_equality}/{complete}。"
              "纵向台账记录前后两个时点的首次缺字段，以便复核附加承接和结构修订的影响。 [逐点台账](primary-ledger.json)", ""]
    notes = root / "PI-逐例复核.md"
    if notes.is_file():
        lines += [notes.read_text(encoding="utf-8").strip(), ""]
    lines += ["## 2. 两例逐点轨迹", "",
              "表内展示预定 DeepSeek D2 第一次重复。E、U 和可接受选项来自 Solver。"
              "实际临床实施与结果以冻结原文为依据。逐项核验回执另存于病例明细。", ""]
    sources = optional(root / "PI-逐点原文复核.json", {})
    for patient, case in cases.items():
        run = runs.get(Job(patient, DEEPSEEK, "D2", 1).key, {})
        order = " → ".join(case.order)
        path = f"casebooks/{patient}/decisions.json"
        _replace_receipt(out / path, {"order": list(case.order), "source_review": sources.get(patient, {}),
                                      "trajectories": [row for row in runs.values() if row["patient"] == patient],
                                      "mechanism": [row for row in mechanisms if row["patient"] == patient]})
        lines += [f"### {patient}", "", f"冻结时序 {order}。 [逐例机器明细]({path})", ""]
        lines += case_table(case, run, mechanisms, sources.get(patient, {}))
    lines += ["## 3. 共同管理、重复和四类现象", "",
              "D0 使用同一许可 User 重跑。D0–D1 比较整体表达契约，D1–D2 比较最近 E/U 的附加承接。"
              "共同管理评审只接收共同管理字段。条件按原语义保留，写作与文本结构可能暗示来源。", ""]
    lines += paired_table(index) + repeat_table(primary)
    lines += ["计数单位为候选 × 时点 × 临床问题。机会由独立评审形成，包含从当前行动识别的补充问题。"
              "可判定包含支持与反驳。NA 表示该分层没有肯定机会。", ""]
    fields = ("opportunities", "determinable", "supported", "refuted", "indeterminate", "opportunity_unknown", "excluded")
    lines += table(["现象", "依据层", "机会", "可判定", "支持", "反驳", "未定", "机会未定", "排除"],
                   [[PHENOMENA[row["phenomenon"]], BASIS[row["basis_kind"]],
                     *[row[k] if row["opportunities"] or k in {"opportunities", "opportunity_unknown", "excluded"} else "NA"
                       for k in fields]] for row in counts])
    arm_counts = []
    for arm in ("D1", "D2"):
        by_basis = mechanism_counts([row for row in mechanisms if row["arm"] == arm])
        for phenomenon in PHENOMENA:
            subset = [row for row in by_basis if row["phenomenon"] == phenomenon]
            arm_counts.append([arm, PHENOMENA[phenomenon],
                               *[sum(row[field] for row in subset) for field in fields]])
    lines += table(["臂", "现象", "机会", "可判定", "支持", "反驳", "未定", "机会未定", "排除"], arm_counts)
    linking = optional(out / "issue-linking-index.json", {})
    lines += table(["病例", "支持的逐点条目", "患者内首次发生问题组", "对应关系状态"],
                   [[p, row["supports"], row["group_count"] if row["status"] == "LINKED" else "NA", row["status"]]
                    for p, row in sorted(linking.items())])
    examples = {}
    for item in mechanisms:
        if item["availability"] in GOOD and item["event"] == "SUPPORTED":
            examples.setdefault((item["patient"], item["phenomenon"]), item)
    for item in examples.values():
        lines.append(f'- {item["patient"]} {item["cp"]} {item["arm"]} {item["repeat"]}。{PHENOMENA[item["phenomenon"]]}，'
                     f'{BASIS[item["basis_kind"]]}。{item["issue"]}。{brief(item["action_response"], 205)}。'
                     f'另一种解释为{brief(item["alternative"], 150)}。 [机制回执]({item["artifact"]})')
    if (notes := root / "PI-机制复核.md").is_file():
        lines += ["", notes.read_text(encoding="utf-8").strip()]
    lines += ["", "## 4. 旧版工程损失、投影与定向修订", ""]
    if legacy:
        same = legacy["same_strategy_pairwise"]
        lines += [f"旧版发现初始状态 {distribution(row['old'] for row in legacy['comparisons'])}。"
                  f"同一基线映射下，原始 Pairwise 分歧 {same['raw']}/{same['n']}，"
                  f"处理后 {same['processed']}/{same['n']}。", "",
                  f"反事实复算 {distribution(row['counterfactual'] for row in legacy['comparisons'])}。"
                  "合法定位的恢复与临床支持分别记录。 [旧版逐项复算](../historical-v03.json)", ""]
    initial = sum(row["status"] == "COMPLETE" and not row["wire_extra_fields"] and not row["repair"] for row in primary)
    projection = sum(row["status"] == "COMPLETE" and bool(row["wire_extra_fields"]) and not row["repair"] for row in primary)
    repaired = sum(row["status"] == "COMPLETE" and bool(row["repair"]) for row in primary)
    lines += [f"主试验初次结构有效 {initial}，程序字段投影后可用 {projection}，有定向修订回执且可用 {repaired}。"
              f"各状态 {distribution(row['status'] for row in primary)}。"
              f"保留 Mode 或选项集合冲突 {sum(bool(row['consistency']) for row in primary)} 个时点。 [逐点台账](primary-ledger.json)", "",
              f"比较主张初始处理 {distribution(row['initial_availability'] for row in claims)}。"
              f"双向核验后 {distribution(row['verdict'] for row in claims)}。 [双向核验索引](comparison-index.json)", "",
              ]
    lines += solver_structure_table(primary)
    if (engineering := root / "PI-工程核对.md").is_file():
        lines += [engineering.read_text(encoding="utf-8").strip(), ""]
    lines += ["逐项评审回执的计数单位随阶段变化。确定性投影和修订次数可与后续状态重叠。"
              "临床或条件未定按模型原判列账。 [处理台账](review-dispositions.json)", ""]
    lines += table(["阶段", "条目", "结构及定位状态", "确定性定位处理", "一次局部修订", "含语义未定"],
                   [[stage, row["items"], distribution(status for status, number in row["availability"].items()
                                                       for _ in range(number)),
                     row["deterministic_projection"], row["local_repair_attempts"], row["semantic_indeterminate"]]
                    for stage, row in dispositions.items()])
    lines += ["## 5. 自主反馈、策略与同例重放", ""]
    lines += table(["组", "提案处理", "实际策略哈希", "提案回执"],
                   [[group, strategies.get("groups", {}).get(group, {}).get("status", "尚无提案"),
                     strategies.get("groups", {}).get(group, {}).get("strategy_sha256") or "NA",
                     f"[提案及检查](strategies/{group}/strategy.json)" if (out / "strategies" / group / "strategy.json").is_file()
                     else "NA"] for group in GROUPS])
    replay_review_counts = Counter(row["stage"] for row in replay_reviews)
    accepted_groups = sum(len(names) for names in interventions.values())
    lines += [(f"重放完成 {replay_complete}/{replay_planned} 个时点。共同管理配对列账 "
               f"{replay_review_counts['management']}/{replay_planned}，"
               f"策略行为配对 {replay_review_counts['target']}/{26 * accepted_groups}，"
               f"同目标采样对照 {replay_review_counts['target-sampling']}/{26 * accepted_groups}。 "
               "[重放轨迹索引](replay-index.json) · [评审索引](replay-review-index.json)"), ""]
    lines += replay_management_table(replay_reviews, interventions)
    lines += table(["策略假设", "对比", "计划配对", "行为回执", "可观察行为", "新潜在退化"],
                   [[group, scope, 26,
                     sum(row["group"] == group and row["scope"] == scope for row in replay),
                     distribution(row["classification"] for row in replay if row["group"] == group and row["scope"] == scope),
                     sum(row["new_potential_regression"] for row in replay if row["group"] == group and row["scope"] == scope)]
                    for group, scope in product((group for names in interventions.values() for group in names),
                                                ("target", "target-sampling"))])
    if (chain := root / "PI-学习链复核.md").is_file():
        lines += [chain.read_text(encoding="utf-8").strip(), ""]
    if (questions := root / "PI-争议题.md").is_file():
        lines += [questions.read_text(encoding="utf-8").strip(), ""]
    lines += ["只有预封存适用条件满足、对应基线缺失的行为才列入可修复性观察。"
              "原始建议、重复波动、潜在退化和未定回执可逐点核对。 [重放行为明细](replay-behavior-ledger.json)", "",
              "## 6. 实际请求、输出、用量与复现", "",
              "[D0 实际 System](freeze/D0.system.txt) · [D1/D2 实际 System](freeze/D2.system.txt) · "
              "[D0 Schema](freeze/d0-schema.json) · [D1/D2 Schema](freeze/d1-d2-schema.json) · "
              "[模型配置](freeze/experiment.json) · [冻结清单](snapshot.json) · [实际请求核对](wire-audit.json)", "",
              "研究指令副本及原始回执在授权工作树的私有目录。"
              "讨论 ZIP 内含去标识化的实际 User、原始回复、通用契约、逐例轨迹及逐文件摘要。 "
              "[PI 指令](../PDAC_Track_B_v0.4_Codex.md)", "",
              "各角色请求和原始回复分别保存在 attempt 目录下的 request.json 和 response.json。"
              "主试验临床轨迹、引用许可、修订与核验的派生回执保存在同一私有目录。", ""]
    lines += usage_table
    if config:
        lines += table(["请求模型", "路由返回标识", "温度", "最大输出", "推理配置"],
                       [[name, route["reported_model"], route["parameters"]["temperature"], route["parameters"]["max_tokens"],
                         route["parameters"].get("reasoning_effort", route["parameters"].get("thinking", "默认"))]
                        for name, route in config["routes"].items()])
    lines += ["网关用量按回执累加。累计请求时长含并发。合成容量请求和正式病例试验独立列账。", "",
              tests_summary(root), "",
              "```bash", "python -m scripts.cohort_construction.track_b_observable --stage all --workers 12",
              "python -m scripts.cohort_construction.track_b_observable.legacy",
              "python -m pytest -q scripts/cohort_construction/track_b_observable/test_pilot.py "
              "scripts/cohort_construction/explicit_state_pairwise_evolution/test_pilot.py "
              "scripts/cohort_construction/issue_level_evolution_pilot/test_study.py "
              "scripts/cohort_construction/pairwise_evolution_pilot/test_pilot.py "
              "scripts/cohort_construction/natural_decision_probe/test_probe.py tests/sequential/test_model_gateway.py",
              "python -m scripts.cohort_construction.track_b_observable.reporting --package", "```", "",
              "[物理尝试逐项账本](actual-attempts.json) · [主试验逐点账本](primary-ledger.json) · "
              "[共同评价和机制索引](independent-review-index.json) · [纵向复核明细](mechanism-ledger.json)", ""]
    report = out / REPORT
    save_text(report, "\n".join(lines))
    if archive:
        package(out, cases, v03, lines, runs, primary, index, mechanisms, replay, counts, legacy)
    return report


def package(out, cases, v03, lines, runs, primary, index, mechanisms, replay, counts, legacy):
    values, facilities = identifiers(cases, v03)
    files = {}

    def emit(name, data, origin=None):
        text = clean(data, origin, values, facilities)
        if not isinstance(text, str):
            text = json.dumps(text, ensure_ascii=False, indent=2) + "\n"
        try:
            verify_export(text, values, facilities)
        except ValueError as exc:
            raise ValueError(f"DISCUSSION_REDACTION_CHECK:{name}") from exc
        files[name] = text.encode("utf-8")

    emit("01-中文研究报告.md", "\n".join(lines))
    emit("02-主试验与共同评价.json", {
        "solver": [{k: v for k, v in row.items() if k not in {"repair", "payload_sha256"}} for row in primary],
        "common": [row for row in index if row["stage"] == "common"], "four_phenomena": counts,
        "historical": {k: v for k, v in legacy.items() if k not in {"comparisons", "evaluations", "mapped_disagreements"}},
    })
    for patient, case in cases.items():
        origin = date.fromisoformat(json.loads(case.turns[0]["user"])["decision_time"]["original"][:10])
        run = runs.get(Job(patient, DEEPSEEK, "D2", 1).key, {})
        steps = {row["cp"]: row for row in run.get("checkpoints", []) if row["output"] is not None}
        by_cp = {cp: row["output"] for cp, row in steps.items()}
        available = [turn for turn in case.turns if turn["cp"] in by_cp]
        if available:
            # Select the shortest completed input regardless of the candidate's preference or quality.
            sample = min(available, key=lambda turn: len(turn["user"]))
            raw = steps[sample["cp"]]["raw"]
            try:
                raw = response_json(raw)
            except ValueError:
                pass
            emit(f"03-脱敏真实样例/{patient}-{sample['cp']}.json", {
                "case": patient, "checkpoint": sample["cp"], "arm": "D2", "repeat": 1,
                "frozen_order": list(case.order), "user_after_deidentification": json.loads(sample["user"]),
                "raw_reply_after_deidentification": raw,
                "solver_output_after_deidentification": by_cp[sample["cp"]],
                "scope": "一个实际时点。许可历史消息由私有回执回查。",
            }, origin)
        emit(f"04-轨迹与发现/{patient}.json", {
            "order": list(case.order), "D2_DeepSeek_r1": by_cp,
            "supported_mechanism": [row for row in mechanisms if row["patient"] == patient and row["availability"] in GOOD
                                    and row["event"] == "SUPPORTED"],
            "replay_observations": [row for row in replay if row["patient"] == patient],
        }, origin)
    for name in ("D0.system.txt", "D2.system.txt", "d0-schema.json", "d1-d2-schema.json"):
        path = out / "freeze" / name
        if path.is_file():
            files[f"05-实际通用契约/{name}"] = path.read_bytes()
    for group in GROUPS:
        folder = out / "strategies" / group
        path = folder / "strategy.json"
        if path.is_file():
            row = load(path)
            emit(f"06-策略核对/{group}.json",
                 {key: row.get(key) for key in ("status", "deployed", "strategy_sha256", "source_binding", "diff_sha256")})
            if row["deployed"]:
                emit(f"06-策略核对/{group}.diff", (folder / "proposal.diff").read_text(encoding="utf-8"))
    files["00-阅读入口.md"] = ("# Track B v0.4 讨论包\n\n"
                            "报告和逐点表为去标识化副本。样例保留资料短号、CP 和相对日期。"
                            "报告中的研究回执链接对应授权私有目录。包内包括病例示例、通用契约和复算明细。\n").encode()
    files["SHA256SUMS.txt"] = "".join(f"{bytes_hash(data)}  {name}\n" for name, data in sorted(files.items())).encode()
    zip_path = out / PACKAGE
    temporary = zip_path.with_name("." + PACKAGE)
    with ZipFile(temporary, "w", ZIP_DEFLATED) as archive:
        for name, data in sorted(files.items()):
            archive.writestr(name, data)
    with ZipFile(temporary) as archive:
        assert archive.testzip() is None
        assert all(archive.read(name) == data for name, data in files.items())
    os.replace(temporary, zip_path)
    _replace_receipt(out / "discussion-archive.json", {
        "sha256": bytes_hash(zip_path.read_bytes()), "file_count": len(files),
        "files": {name: bytes_hash(data) for name, data in sorted(files.items())},
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUT)
    parser.add_argument("--v03", type=Path, default=V03)
    parser.add_argument("--package", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    out = private_path(args.output)
    cases, blocked = snapshot(out)
    print(generate(out, cases, blocked, args.v03, args.package))


if __name__ == "__main__":
    main()
