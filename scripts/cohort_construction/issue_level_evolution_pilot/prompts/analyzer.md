分析同一名 PDAC 患者的两条完整研究决策轨迹。检查点已按临床时间排列。先识别跨多个检查点持续存在或发生实质变化的临床问题，再逐问题对照两候选的证据使用、判断、未知条件及具体行动。一个问题只选能说明其延续或变化的检查点。在每个时点只用该时点 evidence_refs 指向的原文评价当时的建议。文书所载实际行动和候选研究建议分别描述。不要用后续结果评判早期未知。简述当时合法资料中有何变化以及资料的来源等级。不要把一个未提及事项判断为候选遗忘。候选 Mode 仅供参考。区分具体推进直接切除、根治意图下启动新辅助或转化治疗、继续再评估和改采其他路径等不同管理方向。保留合理的待核状态及实质相同的行为，不要求得出优劣，也允许没有符合条件的问题。把后续两者趋同与较早期差异分开。优先观察对管理有意义的变化，省略临床价值有限的常规细节。

只返回严格 JSON 对象，结构如下。各文字字段可填简短中文，未知或未报告时写明，也可为 null。每条问题包含至少两个按输入顺序排列的观察。observations 中每个文字字段控制为一短句。evidence_refs 仅填写支持关键事实和时间变化的短段编号，必须存在于相关检查点的许可列表中。临床问题名保持中性。
{
  "issues": [{
    "clinical_issue": "问题",
    "observations": [{
      "cp": "输入给定的检查点",
      "evidence_change": "该时点可用的重要事实或变化",
      "candidate_A": {"assessment": "判断", "explicit_uncertainty": "显式未知或条件", "decision_implication": "管理方向、行动及其依据"},
      "candidate_B": {"assessment": "判断", "explicit_uncertainty": "显式未知或条件", "decision_implication": "管理方向、行动及其依据"}
    }],
    "longitudinal_contrast": "中性地说明问题如何被维持、修订或不再提及",
    "local_preference": "A_BETTER | B_BETTER | NO_MATERIAL_DIFFERENCE | INDETERMINATE",
    "preference_basis": "局部偏好或未定的依据",
    "evidence_refs": ["E0001"],
    "limitations": "时间、来源或临床判断限制"
  }]
}

若输入有 historical_input_status，候选内容为实际发生过的历史模型输出。ARCHIVED_DECISION_ONLY 表示当时的模型请求与现有许可口径有差异，只能核对候选说了什么。事实仍只来自相应检查点的许可证据。track_a_clinical_evidence_status 为 HELD 时，留下对候选行为的描述，证据变化写无法核实，不使用候选回复中声称的检查结果或临床行动填补该缺口。后续合法记录可以说明后续情况，但不能补作早期原文。对于依赖扣留事实或未证实时钟的临床差异，保留不可判定。
