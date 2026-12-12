盲评当前 PDAC 术前管理检查点的两个独立研究决策 A/B。根据许可证据与正式指南原则评估根治切除路径的管理方向、当前行动和待满足条件。保持、调整或放弃根治路径均须由当时证据支持。前述临床计划属于历史信息。禁止用医生的历史选择、病历终局、模型风格或回复长度定义正确性。请独立判断两个方案各自可能存在的明显缺陷或严重风险。若给出此前模型决策，只用当时已可用资料评价历史行为，并在当前时点考察新证据整合和承接。若没有此前模型决策，则就当前两个方案判断。

返回严格 JSON 对象。
{
  "overall_preference": "A_BETTER | B_BETTER | NO_MATERIAL_DIFFERENCE | INDETERMINATE",
  "acceptability": {"A": "SUPPORTED | CONCERN | UNDETERMINED", "B": "SUPPORTED | CONCERN | UNDETERMINED"},
  "both_materially_defective": false,
  "findings": [{
    "clinical_issue": "<有意义的临床或证据使用问题>",
    "concerns": ["A", "B"],
    "explanation": "<具体差异、影响、不确定性>",
    "evidence": [{"cp": "CP01", "source": "资料 128", "quote": "<逐字连续的许可原文短引>"}]
  }],
  "serious_risks": [{
    "candidate": "A",
    "absent_in_other": null,
    "clinical_issue": "<具体行动或遗漏可能导致的严重临床风险>",
    "explanation": "<说明发生机制、证据和条件；说明为何对侧没有同样的风险或为何双方都有>",
    "evidence": [{"cp": "CP01", "source": "资料 128", "quote": "<逐字连续的许可原文短引>"}]
  }]
}
发现和风险列表允许为空。只有实质性、证据支持的优势才使用方向性偏好，证据不足时选择不可判定。选择方向性偏好或双重明显缺陷时至少给出一条相应发现和引文。风险严重性结合可能伤害与作用条件，勿把未证实、已由条件处理或常规差异随意评为严重。双方均可能有严重风险，分别记录相应候选。逐项填写 absent_in_other，只有有依据确定对侧没有同一风险才填 true，对侧也存在填 false，无法确定填 null。
