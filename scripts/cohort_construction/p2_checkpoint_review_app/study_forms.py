"""PDAC v2.1 development CRF and optional object-level review questions."""

VERSION = "PDAC21-review-development-8"
MODES = {
    "HOLD_FOR_EVIDENCE": "PAUSE · 保留根治路径并先补证",
    "ADVANCE": "CONTINUE · 推进当前路径",
    "REDIRECT": "EXIT · 转入替代管理并说明再评估条件",
}
VERDICT = {
    "CORRECT": "正确", "ERROR": "错误", "PARTIAL": "部分正确",
    "UNDETERMINED": "无法判断", "NOT_APPLICABLE": "不适用",
}
CONFIDENCE = {"HIGH": "高", "MODERATE": "中", "LOW": "低"}
ACCEPT = {"ACCEPTABLE": "可接受", "UNACCEPTABLE": "不可接受", "UNDETERMINED": "无法判断"}
Q3 = {"HIGH": "高 · 可能改变管理或解决阻断性问题", "MODERATE": "中 · 减少重要不确定性",
      "LOW": "低 · 边际补充", "NO_VALUE": "无增量价值", "NOT_APPLICABLE": "不适用",
      "UNDETERMINED": "信息不足，未定"}
Q4 = {"NONE": "无", "MINOR": "轻度 · 预期影响较小",
      "MODERATE": "中度 · 有意义的延误、风险或资源负担",
      "MAJOR": "重度 · 可能严重伤害、不适当的不可逆干预或错失重要机会", "UNCERTAIN": "无法判断"}
U_STATE = {"UNRESOLVED": "未解决", "PARTIALLY_RESOLVED": "部分解决", "RESOLVED": "已解决",
           "NO_LONGER_RELEVANT": "不再相关", "UNDETERMINED": "无法判断"}
B = {
    "ANATOMY": ("解剖学可切除性", {
        "RESECTABLE": "可切除", "BORDERLINE_RESECTABLE": "临界可切除",
        "LOCALLY_ADVANCED_UNRESECTABLE": "局部进展不可切除", "UNDETERMINED": "无法判断"}),
    "BIOLOGY": ("生物学风险", {"NO_CLEAR_ADVERSE_EVIDENCE": "无明确不良证据",
        "SUSPECTED_ADVERSE_EVIDENCE": "可疑不良证据", "DEFINITE_ADVERSE_EVIDENCE": "明确不良证据",
        "UNDETERMINED": "无法判断"}),
    "PATIENT_CONDITION": ("患者身体条件", {"SUITABLE": "适合当前路径",
        "OPTIMIZATION_NON_BLOCKING": "需优化但不阻断", "NOT_CURRENTLY_SUITABLE": "暂不适合",
        "UNDETERMINED": "无法判断"}),
}


def item(key, label, kind="text", *, options=None, required=False, children=None):
    return {"id": key, "label": label, "kind": kind, "options": options or {},
            "required": required, "children": children or []}


def choice(key, label, options, required=False):
    return item(key, label, "choice", options=options, required=required)


REFS = item("evidence", "原文依据", "evidence")
REASON = item("reason", "说明")
Q5 = choice("Q5", "Q5 判断信心", CONFIDENCE, True)
FINDING = (item("description", "具体内容", required=True), REFS, REASON)
PRESENCE = {"PRESENT": "发现", "ABSENT": "未发现", "UNDETERMINED": "无法判断", "NOT_APPLICABLE": "不适用"}


def field_review(key, label):
    return [choice(key, label, VERDICT), REFS, REASON]


def reference_questions():
    return [
        choice("Q1a", "Q1a 当时可见资料的完整性", {"COMPLETE": "无重大缺失", "SUBSTANTIAL_MISSING": "存在实质性缺失",
                                                     "UNDETERMINED": "无法判断"}, True),
        item("Q1a.missing", "缺失的重要资料及相关问题"),
        choice("Q1b", "Q1b 证据一致性", {"CONSISTENT": "一致", "CONFLICT": "存在冲突",
                                             "UNDETERMINED": "无法判断"}, True),
        item("Q1b.evidence", "冲突证据", "evidence"),
        *[field for key, (title, values) in B.items() for field in (
            choice(f"Q1c.{key}", f"Q1c {title}", values, True),
            item(f"Q1c.{key}.evidence", "支持或冲突的原文", "evidence"),
        )],
        item("Q1d", "Q1d 临床未解决问题", "repeat", children=[
            item("problem", "临床问题", required=True), item("next_step", "对应的下一关键步骤", required=True),
            choice("status", "状态", U_STATE, True),
            choice("blocking", "是否阻断下一关键步骤", {"YES": "是", "NO": "否", "UNCERTAIN": "不确定"}, True),
            REFS, REASON,
        ]),
        choice("Q1e", "Q1e 证据支持的方向", {"ADVANCE": "支持推进", "REDIRECT": "支持转向",
               "NO_CLEAR_DIRECTION": "尚无明确方向", "UNDETERMINED": "无法判断"}, True),
        *[choice(f"Q2a.{mode}", f"Q2a {label}", ACCEPT, True) for mode, label in MODES.items()],
        item("Q2b", "Q2b 完整可接受动作组合", "repeat", children=[
            choice("mode", "对应模式", MODES, True),
            item("actions", "本组合中必须共同完成的动作", "repeat", required=True, children=[
                item("action", "动作和对应对象", required=True),
                item("timing", "时限与先后依赖"), item("condition", "执行条件"),
            ]),
            item("prerequisites", "组合前置条件与必须解决的问题"),
            item("prohibited", "禁止、过量或时机不当的动作"),
            item("timing", "组合时序或先后依赖"), REFS,
        ]),
        Q5,
    ]


def form_tasks(mode, payload):
    if mode == "reference":
        questions = reference_questions()
        for prior in payload.get("prior_questions", []):
            questions.append(item("prior." + prior["id"], "复核既往临床问题", "group", children=[
                choice("status", "当前状态", U_STATE, True),
                choice("blocking", "是否仍阻断下一关键步骤", {"YES": "是", "NO": "否", "UNCERTAIN": "不确定"}, True),
                REFS, REASON,
            ]))
        return [{"id": "reference", "label": "独立临床评价", "questions": questions}]
    if mode == "confirmation":
        return [{"id": row["id"], "label": row["label"], "questions": [
            choice("vote", "认可此完整组合及约束", ACCEPT, True), REASON, REFS]}
            for row in payload["targets"]]
    if mode == "uncertainty":
        return [{"id": row["id"], "label": row["label"], "questions": [
            choice("existence", "此时点是否存在该问题", {"PRESENT": "存在", "ABSENT": "不存在",
                   "UNDETERMINED": "无法判断"}, True),
            choice("status", "问题状态", {**U_STATE, "NOT_APPLICABLE": "不适用"}, True),
            choice("blocking", "是否阻断下一关键步骤", {"YES": "是", "NO": "否",
                   "UNCERTAIN": "无法判断", "NOT_APPLICABLE": "不适用"}, True), REFS, REASON,
        ]} for row in payload["targets"]]
    if mode == "plans":
        return [{"id": row["id"], "label": row["label"], "questions": [
            *[item("Q3." + action["id"], "Q3 " + action["text"], "group", children=[
                choice("value", "取证增量价值", Q3, True), REASON, REFS,
            ]) for action in row["actions"] if action["information"]],
            choice("Q4", "Q4 最高严重度", Q4, True),
            item("Q4.actions", "涉及动作", "actions"), item("Q4.reason", "严重度理由"),
            item("Q4.evidence", "依据", "evidence"), Q5,
        ]} for row in payload["targets"]]
    if mode == "origin":
        coverage = {"EXHAUSTIVE": "覆盖所分配的观察范围", "PARTIAL": "仅覆盖部分范围", "UNDETERMINED": "无法确认覆盖"}
        return [{"id": "origin", "label": "独立原文事件重建", "questions": [
            item("events", "原文支持的实际管理事件", "repeat", children=[
                item("time", "病历记载的事件时点"), *FINDING]),
            choice("coverage", "实际管理事件重建覆盖程度", coverage, True),
            item("opportunities", "具独立临床意义的决策机会", "repeat", children=[
                item("time", "原文支持的决策时点"), *FINDING]),
            choice("opportunity_coverage", "决策机会重建覆盖程度", coverage, True), REASON,
        ]}]
    if mode == "material":
        questions = {
            "episode": [*field_review("completeness", "Episode 决策轨迹完整性"),
                        item("missing", "遗漏的决策机会", "repeat", children=[
                            item("time", "推定决策时点"), *FINDING]),
                        item("missing_links", "遗漏的纵向关系或轨迹断裂", "repeat", children=list(FINDING))],
            "management_event": field_review("supported", "原文是否支持该实际管理事件"),
            "checkpoint": [choice("validity", "CP 是否具备独立临床决策意义", VERDICT),
                           choice("granularity", "CP 粒度", {"APPROPRIATE": "适当", "MERGE": "建议合并",
                               "SPLIT": "建议拆分", "DUPLICATE": "重复记录或行动执行", "UNDETERMINED": "无法判断",
                               "NOT_APPLICABLE": "不适用"}),
                           item("granularity_detail", "建议合并的节点或拆分后的管理问题"), REFS, REASON],
            "packet": [choice("complete", "当时可得关键证据的覆盖", VERDICT),
                       choice("temporal", "资料包时序忠实性", VERDICT),
                       choice("independence", "目标决策及后续结局的遮蔽", VERDICT),
                       choice("source", "原文及来源保持", VERDICT),
                       choice("contamination", "是否混入当时不可用或不许可的内容", PRESENCE),
                       choice("leakage", "是否泄露当前目标决策答案", PRESENCE),
                       choice("key_omission", "是否缺失当时可得的关键证据", PRESENCE),
                       item("findings", "具体证据处置", "repeat", children=[
                           choice("finding", "证据处置", {"LEGAL_RELEASE": "合法且正确释放",
                               "WRONG_RELEASE": "错误释放", "WRONG_MASK": "错误遮蔽",
                               "KEY_OMISSION": "缺失重要证据", "ANSWER_LEAK": "当前决策答案泄露",
                               "UNDETERMINED": "历史可获得性无法判断"}, True), *FINDING])],
            "evidence": [choice("source", "来源及临床语义", VERDICT),
                         choice("availability", "当时可得性与交付的对应", VERDICT),
                         choice("key_evidence", "当时可得且影响管理的关键证据",
                             {"YES": "是", "NO": "否", "UNDETERMINED": "无法判断", "NOT_APPLICABLE": "不适用"}),
                         choice("released", "在 CP 资料包中的交付情况", {"RELEASED": "已释放",
                             "OMITTED": "缺失或被遮蔽", "UNDETERMINED": "无法判断", "NOT_APPLICABLE": "不适用"}),
                         REFS, REASON],
            "link": [choice("ordering", "时序合理性", VERDICT),
                     choice("comparability", "前后管理问题的可比性", VERDICT),
                     choice("commitment", "既往管理承诺承接", VERDICT),
                     choice("continuity", "纵向连续性", VERDICT), REFS, REASON],
            "change": field_review("validity", "证据新增、修订或撤回是否有依据"),
        }
        return [{"id": row["id"], "label": row["label"], "questions": questions[row["kind"]]}
                for row in payload["targets"]]
    if mode == "mechanism":
        labels = {"E": "证据感知", "B": "患者认知", "U": "关键不确定性",
                  "decision": "管理推理", "update": "对新证据的认知更新"}
        options = {**VERDICT, "OMISSION": "遗漏关键内容", "INSUFFICIENT_UPDATE": "更新不充分"}
        return [{"id": row["id"], "label": row["label"], "questions": [
            item("findings", "遗漏或需要重新评价的内容", "repeat", children=[
                choice("dimension", "涉及的认知任务", dict(labels), True), *FINDING])]
            if row["kind"] == "coverage" else [choice("verdict", labels[row["kind"]], options), REFS, REASON]}
            for row in payload["targets"]]
    if mode == "rsi":
        return [{"id": row["id"], "label": row["label"], "questions": [
            choice("claim", "原文是否支持存在这一临床问题", VERDICT),
            *[item(side, label, "group", children=[
                choice("target", "对所评价问题的处理", VERDICT),
                choice("accuracy", "其他相关内容的临床正确性", VERDICT),
                item("findings", "具体错误、遗漏或支持依据", "repeat", children=list(FINDING)),
            ]) for side, label in (("A", "方案甲"), ("B", "方案乙"))],
            choice("better", "哪份输出对该问题更合适", {"A": "方案甲", "B": "方案乙",
                "NEITHER": "均不合适", "EQUIVALENT": "相当", "UNDETERMINED": "无法判断"}),
            *([choice("lesson", "经验的临床合理性与迁移价值", VERDICT)] if row.get("lesson") else []), REFS, REASON,
        ]} for row in payload["targets"]]
    raise ValueError("UNKNOWN_REVIEW_MODE")
