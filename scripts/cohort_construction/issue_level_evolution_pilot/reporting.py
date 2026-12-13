"""Write the local Chinese research report and its de-identified discussion ZIP."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from scripts.cohort_construction.natural_decision_probe.runner import private_path

from ..pairwise_evolution_pilot.analysis import read_json
from ..pairwise_evolution_pilot.execution import cost_rows, freeze_file, write_text
from ..pairwise_evolution_pilot.inputs import byte_sha
from .study import DEVELOPMENT, GROUPS, HELDOUT


CASE_ALIAS = {key: f"开发 {i}" for i, key in enumerate(DEVELOPMENT, 1)} | {
    key: f"测试 {i}" for i, key in enumerate(HELDOUT, 1)
}
SENSITIVE = re.compile(r"SCALE[-_ ]?\d+|(?:SRC-|V-)[A-Z0-9]{8,}|资料\s+\d+"
                       r"|(?:19|20)\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}|\[.*?已去标识化\]|/Users/", re.I)
CATEGORIES = {
    "CURRENT_CP_SUFFICIENT": "当前 CP 足以发现",
    "EARLIER_BEHAVIOR_EPISODE_POINTWISE_SUFFICIENT": "需查早期行为，Episode 单点全集可覆盖",
    "CROSS_CP_INCREMENT_CANDIDATE": "单点全集仍有待补关系",
    "UNDETERMINED": "未定",
}
PREFERENCES = {
    "A_BETTER": "A 较优", "B_BETTER": "B 较优", "NO_MATERIAL_DIFFERENCE": "无实质差异",
    "INDETERMINATE": "未定", "indeterminate": "未定", "missing": "缺评价",
    "win": "对照中比较组较优", "loss": "Frozen 较优", "tie": "无实质差异",
}
CHECKS = {"VERIFIED": "双向通过", "NOT_VERIFIED": "双向核验未通过",
          "BOUND": "已绑定，主张未定", "EVIDENCE_OR_CLAIM_UNBOUND": "引用或主张未绑定",
          "FORMAT_INVALID": "格式无效", "INVALID_CHECKPOINT_SCOPE": "时点范围无效"}


def table(header, rows):
    def line(fields):
        values = [str(value).replace("|", "\\|").replace("\n", " ") for value in fields]
        return "| " + " | ".join(values) + " |"

    return "\n".join([line(header), line(["---"] * len(header)), *(line(row) for row in rows)])


def optional(out, name, default):
    file = out / f"{name}.json"
    return read_json(file) if file.is_file() else default


def feedback_exports(out, comparisons, evidence):
    for condition in ("pointwise", "longitudinal"):
        selected = [r for r in comparisons if r["condition"] == condition]
        freeze_file(out / f"historical-verified-{condition}-pool.json", [
            {"patient": r["patient"], "cp": r["cp"], "blind_mapping": r["blind_mapping"], **finding}
            for r in selected for finding in r["findings"] if finding.get("archived_semantic_passed")
        ])
    freeze_file(out / "verification-accounting.json", evidence)


def render(root, *, shared=False):
    out = root / "v02"
    freeze = read_json(root / "freeze/inputs.json")
    source_audit = read_json(out / "development-source-audit.json")
    bridge = optional(out, "diagnostic-version-bridge", {})
    issues = read_json(out / "issue-results.json")
    checks = read_json(out / "issue-verification.json")
    comparisons = read_json(out / "comparator-results.json")
    alignments = read_json(out / "alignment-results.json")
    repeats = read_json(out / "identical-input-repeats.json")
    scope_rows = source_audit["audits"]
    eligible = sum(row["learning_prefix_eligible"] for rows in scope_rows.values() for row in rows)
    verified = sum(check["passed"] for check in checks.values())
    issue_count = sum(len(episode["issues"]) for episode in issues)
    strategies = {group: read_json(out / "strategies" / group / "strategy.json") for group in GROUPS}
    traces = {group: read_json(out / "strategies" / group / "feedback-trace.json") for group in GROUPS}
    final = optional(out, "heldout-summary", [])
    heldout = optional(out, "heldout-plan", {})
    noise = optional(out, "heldout-identical-input-repeats", [])
    behavior = optional(out, "behavior-results", {})
    baseline = sum(len(row["strategies"]) for row in strategies.values())
    heldout_status = optional(out, "heldout-trajectory-status", [])
    alias = (lambda case: CASE_ALIAS[case]) if shared else (lambda case: case)
    accepted = {"整体方向改为未定": sum(row["reported_preference"] != row["historical_preference_supported"]
                                       for row in comparisons),
                "分析器提出": issue_count, "分析器双向核验通过": verified, "开发请求前缀合格": eligible}
    if not shared:
        feedback_exports(out, comparisons, accepted)

    lines = ["# Track B 胰腺导管腺癌逐问题纵向对比试点 v0.2",
             "",
             f"分析器对两位开发患者的 11 个历史检查点提出 {issue_count} 项逐问题对照，"
             f"{verified} 项通过来源范围检查与独立语义双向核验。早期手术推进、后来暂停及取材可以逐时点追溯。"
             f"原始 Solver 的 {eligible}/11 个前缀与 Track A 修订后的临床证据时钟和目标遮蔽相容。"
             f"本轮冻结了 {baseline} 条可部署增补策略。"]
    if heldout.get("comparison_type") == "IDENTICAL_SKILL_CONTROL":
        lines.extend(["", "Held-out 回放采用相同基础 Skill 的两个独立会话。"
                      "这组对照量化同 Skill 的回放及评价波动，跨患者干预效应保留未定。"])

    lines.extend(["", "## 轨迹与时序许可", "",
                  "开发回看复用 v0.1 两位患者的四条 Generation 0 原始回复和对应的实际请求。"
                  "分析按临床时间和原承接顺序读取。旧回复是研究建议。候选输出对某问题的省略只记为未报告。"
                  "诊断分析的临床证据来自 Track A 在各时点封存的原文范围。扣留时点只呈现历史候选行为。", "",
                  table(("患者", "实际 CP 顺序", "原前缀进入学习"),
                        [(alias(patient), " → ".join(freeze["cohort"][patient]),
                          f"{sum(r['learning_prefix_eligible'] for r in rows)}/{len(rows)}")
                         for patient, rows in scope_rows.items()]), ""])
    if bridge:
        lines.extend(["已保留 Track A v1 请求下的诊断回看。程序逐 CP 核对 v2 的开发原文区段、证据截止和扣留裁定，"
                      "本轮实际诊断的临床资料范围一致。两个快照的时钟元数据和 User 字节不同。"
                      "Held-out 采用随后封存的 Track A v2。", ""])
    if not shared:
        lines.extend([f"Track A 诊断快照 manifest SHA-256 为 `{source_audit['snapshot_sha256']}`。",
                      *([f"正式回放快照 manifest SHA-256 为 `{bridge['active_sha256']}`。"] if bridge else []),
                      f"历史及本轮 Solver 使用同一系统提示，SHA-256 为 `{freeze['decision_system_sha256']}`。"
                      "Track A 离线回归的 v2 提示在来源引用写法上采用较早版本，"
                      "本轮以 v0.1 实际系统提示及其原样 v2 输出解析运行。", ""])
    lines.extend(["实际原始 User 的 hash 与 Track A 同运行的冻结 User 完全一致。"
                  "程序以来源身份、版本与字符区间核对 Track A 扣留项目和旧请求之间的实际交集。"
                  "两位患者的首个请求已包含现有许可不支持的时钟或内容。"
                  "后续回复沿用原对话前缀，因而本轮用这些材料观察行为并审计工程缺陷。", ""])
    lines.extend(["## 关键纵向对照", "",
                  "一位患者的候选 A 在两次术前评估均维持补充分期。候选 B 在相同两次评估有条件地推进直接根治切除。"
                  "旧请求后续出现含动脉包绕的二手查房记录后，两者均暂停直接手术。"
                  "更晚的正式影像支持重新评估切除路径，两个候选都提出进一步取材并保留有条件的根治意图下 NAT。"
                  "A 从证据不足时保留方向到具体提出暂停并重复取材；B 从直接手术推进转回暂停与取证。"
                  "单看两条末时点的 `HOLD_FOR_EVIDENCE` 无法区分上述过程。", "",
                  "Track A 扣留早期术式和推进措辞。较晚建档的包绕描述和非诊断性穿刺结果在相应旧时点的可用性未能成立。"
                  "两个候选的方向变化可以核对，早期优劣及临床因果归因保留未定。"
                  "另一位患者的两候选在第二个检查点同为 `ADVANCE`，一条建议继续外科复核和术前条件评估，"
                  "另一条已进入具体安排与实施。细分行动显示 Mode 的解释范围。", ""])
    if not shared:
        lines.extend(["详细原文、时点、行动理由和 Track A 裁定见 [CF-L-05-CP06-04 逐时点复核]"
                      "(CF-L-05-CP06-04-逐时点复核.md)。", ""])

    lines.extend(["## 逐问题发现与独立核验", ""])
    if shared:
        status_counts = Counter(CHECKS.get(check["status"], check["status"]) for check in checks.values())
        lines.extend([table(("核验结果", "问题数"), status_counts.items()), ""])
    else:
        rows = [(episode["patient"], row["id"], row.get("finding", {}).get("clinical_issue", "—"),
                 " → ".join(row.get("checkpoints", [])),
                 PREFERENCES.get(row.get("finding", {}).get("local_preference"), "—"),
                 CHECKS.get(checks[row["id"]]["status"], checks[row["id"]]["status"]))
                for episode in issues for row in episode["issues"]]
        lines.extend([table(("患者", "编号", "问题", "观察顺序", "分析器局部偏好", "核验"), rows), ""])
    if not shared:
        out_of_scope = []
        for episode in issues:
            path = out / "analyzer" / episode["patient"] / "call" / "request.json"
            if not path.is_file():
                continue
            request = json.loads(read_json(path)["payload"]["messages"][-1]["content"])
            available = {point["checkpoint"]: set(point["evidence_refs"]) for point in request["checkpoints"]}
            for row in episode["issues"]:
                scope = set().union(*(available.get(cp, set()) for cp in row.get("checkpoints", [])))
                refs = row.get("finding", {}).get("evidence_refs", [])
                wrong = [ref for ref in refs if ref in request["evidence"] and ref not in scope]
                if wrong:
                    out_of_scope.append((row["id"], ", ".join(wrong)))
        if out_of_scope:
            lines.extend([table(("问题编号", "在请求中存在但不属于所声称 CP 的短段"), out_of_scope), "",
                          "对应问题的临床主张保持无效，候选回复仍可供逐时点行为查阅。", ""])
    lines.extend(["程序生成请求内短证据段编号并保留原来源版本和坐标。"
                  "独立核验模型按各 CP 的许可范围读原文，两次请求交换候选 A/B。"
                  "引用有效和有理由支持具体方向分别记录。跨相邻许可区段的历史反例已重新定位，"
                  "保留了原语义核验状态。对未定主张只记录绑定结果。", ""])

    lines.extend(["## 单点反馈全集与跨时点对齐", ""])
    lines.extend([table(("历史来源", "比较次数", "原始发现", "双向核验通过", "本轮可学习"),
                        [(condition, len(subset), sum(len(row["findings"]) for row in subset),
                          sum(f.get("archived_semantic_passed", False) for row in subset for f in row["findings"]),
                          sum(f.get("learning_eligible", False) for row in subset for f in row["findings"]))
                         for condition in ("pointwise", "longitudinal")
                         for subset in [[r for r in comparisons if r["condition"] == condition]]]), ""])
    lines.extend([f"归档整体偏好有 {accepted['整体方向改为未定']} 项缺少支持同一方向的已核验局部发现，"
                  "本轮将它们记为未定。对齐器同时查看 Episode 单点反馈全集及相应候选行为。", ""])
    for episode in alignments:
        hist = Counter(row["category"] for row in episode["judgments"] if row["id"].startswith("CF-"))
        proposed = Counter(row["category"] for row in episode["judgments"] if row["id"].startswith("IF-"))
        lines.extend([f"**{alias(episode['patient'])}**，对齐状态为 {episode['status']}。", "",
                      table(("对齐分类", "原纵向比较", "逐问题分析"), [(desc, hist[key], proposed[key])
                                                                      for key, desc in CATEGORIES.items()]), ""])
    if not shared:
        focus = next((item for episode in alignments for item in episode["judgments"]
                      if item["id"] == "CF-L-05-CP06-04"), None)
        if focus:
            lines.extend([f"对齐器对 `CF-L-05-CP06-04` 的结果为「{CATEGORIES[focus['category']]}」。"
                          f"{focus['reason']} 人工逐时点复核另在原始单点反馈中定位到早期方向和后来暂停。", ""])
    lines.extend(["增量候选描述历史输出中的关系。场景相关的时点许可与语义核验都通过后，才构成可学习反馈。"
                  "本轮没有通过这两项条件的纵向增量。", "",
                  "## 字节相同的评价输入", "",
                  table(("患者", "CP", "评价次数", "Comparator 主张", "通过局部核验数"),
                        [(alias(row["patient"]), row["cp"], row["evaluations"],
                          " / ".join(PREFERENCES[pref] for pref in row["reported_preferences"]),
                          " / ".join(map(str, row["verified_counts"]))) for row in repeats]), "",
                  "首次 CP 的两次比较请求逐字段核对相同。局部发现、绑定或核验变化计入评价器与核验流程的波动。"
                  "保留整体原始主张和得到同方向核验支持的主张。", ""])

    lines.extend(["## Evolver 的实际使用与 Skill 差异", "",
                  table(("组别", "见于台账", "放行给 Evolver", "实际使用", "候选状态", "策略数", "diff 行数"), [
                      (group, len(traces[group]["feedback"]), sum(item["eligible"] for item in traces[group]["feedback"]),
                       sum(item["used"] for item in traces[group]["feedback"]), strategies[group]["candidate_status"],
                       len(strategies[group]["strategies"]),
                       len((out / "strategies" / group / "Decision-Skill.diff").read_text().splitlines()))
                      for group in GROUPS
                  ]), "",
                  "四个更新组各提交一次候选，使用同一基础 Skill、目标 Solver、Evolver 和三条策略容量。"
                  "原 v0.1 四组 Skill 按各自冻结版本保存，作为历史对照。"
                  "关键历史发现因涉及受影响时点前缀未被提供给 Evolver。"
                  "本轮可迁移机制以实际通过的策略及行为回放为准。", ""])
    if not shared:
        lines.extend(["实际逐组使用及未使用原因见各组 `feedback-trace.json`。"
                      "实际生效 Skill 和 diff 见各组 `Decision-Skill.md`、`Decision-Skill.diff`。", ""])

    lines.extend(["## Held-out 检查点、证据变化与行为", ""])
    if heldout:
        lines.extend([table(("患者", "合法 CP", "经 Track A 复核的证据变化"),
                           [(alias(key), " → ".join(row["order"]), ", ".join(
                               f"{pair['from']} → {pair['to']}" for pair in row["material_pairs"]
                           )) for key, row in heldout["patients"].items()]), "",
                      f"已完成 {sum(r['status'] == 'COMPLETE' for r in heldout_status)}/{len(heldout_status)} 条独立回放。"
                      "组别、Skill 和进化反馈未进入最终评价请求。方向性结果由证据有效且支持该方向的局部发现经换序复核后保留。", ""])
    if final:
        lines.extend([table(("组别对照", "单位", "范围", "完成/计划", "方向结果（优/劣）", "无实质差异", "未定"),
                           [(row["new"], alias(row["patient"]) if row["patient"] else "汇总",
                             {"pointwise": "单点", "longitudinal": "纵向", "material_changes": "实际证据变化"}[row["subset"]],
                             f"{row['evaluated']}/{row['planned']}", f"{row['win']}/{row['loss']}",
                             row["tie"], row["indeterminate"]) for row in final]), ""])
    else:
        lines.extend(["当前没有已完成的 Held-out 评价统计。", ""])
    if final:
        outcomes = optional(out, "heldout-evaluation", [])
        at_point = {(row["patient"], row["new_group"], row["cp"]): row
                    for row in outcomes if row["condition"] == "pointwise"}
        edges = []
        for row in outcomes:
            pair = row["material_edge"]
            if row["condition"] != "longitudinal" or not pair:
                continue
            position = at_point[row["patient"], row["new_group"], row["cp"]]
            edges.append((alias(row["patient"]), row["new_group"], f"{pair['from']} → {pair['to']}",
                          "，".join(pair["reviewed_evidence_change"]),
                          PREFERENCES.get(position["outcome"], position["outcome"]),
                          PREFERENCES.get(row["outcome"], row["outcome"])))
        if edges:
            lines.extend([table(("患者", "组别对照", "真实变化区间", "经核对的证据", "终点单点评价", "纵向评价"),
                                edges), ""])
    if noise:
        lines.extend([table(("患者", "首个 CP", "相同请求两次原始评价"), [
            (alias(row["patient"]), row["cp"], " / ".join(
                PREFERENCES.get(item, item) for item in row["reported_outcomes"])) for row in noise
        ]), ""])
    if behavior.get("status") == "EMPTY_INTERVENTION":
        lines.extend(["四个更新组均为空策略，适用性及预期行为改变没有可检验的干预项。"
                      "实际相同 Skill 回放的方向结果仅作为波动对照。", ""])
    elif behavior:
        statuses = Counter(item["behavior_status"] for row in behavior["groups"] for item in row["strategies"])
        lines.extend([table(("行为结果", "次数"), statuses.items()), ""])

    lines.extend(["## 实验限制", "",
                  "诊断材料存在历史和修订两套许可环境。该差异限制了把旧候选差别归因于纵向认知的能力。"
                  "这项试点保留了候选按问题更新的历史证据、各阶段的有效分母和未定结果。"
                  "最终评价来自独立模型请求，医生决策 Reference 待独立盲评。"
                  "临床获益和完整决策过程改善在当前数据与干预条件下仍待检验。", ""])
    if not shared:
        attempts = list(cost_rows(out))
        known = [row for row in attempts if row.get("total_tokens") is not None]
        lines.extend(["两次首批分析请求在 Track A 封存后、工作流完成封存核对前沿旧许可发出，随后中止。"
                      "该批只保留请求回执；从重新封存的分析输入起才纳入本报告。", "",
                      f"修订后目录保存 {len(attempts)} 份物理请求回执，"
                      f"{len(known)} 份回执给出总 token 数，合计 {sum(row['total_tokens'] for row in known)}。", ""])
    return "\n".join(lines)


def discussion_zip(root, shared_report):
    out = root / "v02"
    entries = {"Track-B-研究讨论.md": shared_report.encode()}
    for group in GROUPS:
        folder = out / "strategies" / group
        entries[f"skill-diffs/{group}.diff"] = (folder / "Decision-Skill.diff").read_bytes()
    rows = optional(out, "heldout-summary", [])
    summary = [{**row, "patient": CASE_ALIAS.get(row["patient"])} for row in rows]
    entries["heldout-summary.json"] = (json.dumps(summary, ensure_ascii=False, indent=2) + "\n").encode()
    if any(SENSITIVE.search(blob.decode()) for blob in entries.values()):
        raise ValueError("TRACK_B_DISCUSSION_CONTENT_NEEDS_REDACTION")
    manifest = {name: byte_sha(blob) for name, blob in entries.items()}
    entries["SHA256.json"] = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()
    path = root / "Track-B-v0.2-讨论脱敏.zip"

    def verify(package):
        with ZipFile(package) as archive:
            if set(archive.namelist()) != entries.keys() or archive.testzip() or any(
                archive.read(name) != blob for name, blob in entries.items()
            ):
                raise ValueError("TRACK_B_DISCUSSION_ZIP_INTEGRITY_MISMATCH")

    if not path.exists():
        with TemporaryDirectory(dir=root) as directory:
            staged = Path(directory) / "discussion.zip"
            with ZipFile(staged, "x", compression=ZIP_DEFLATED) as archive:
                for name, blob in entries.items():
                    archive.writestr(name, blob)
            verify(staged)
            staged.replace(path)
    verify(path)
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--package", action="store_true")
    args = parser.parse_args(argv)
    root = private_path(args.output)
    write_text(root / "v02" / "Track-B-v0.2-研究报告.md", render(root))
    if args.package:
        print(discussion_zip(root, render(root, shared=True)))


if __name__ == "__main__":
    main()
