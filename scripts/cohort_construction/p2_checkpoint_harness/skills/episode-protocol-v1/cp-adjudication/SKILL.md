---
name: episode-protocol-v1-cp-adjudication
description: PDAC Episode Construction v1 cp-adjudication clinical semantic task
version: 1.0.0
rule_registry_version: 1.0.0
---

# CP Adjudication v1

对每个 candidate_handle 完成 Trigger、Decision Variable、Action Space、Distinctness 四项测试，逐一解释并绑定原文。裁定 KEEP_CP / ATTACH_SUPPORT / CONTEXT_ONLY / DUPLICATE_OF / OUT_OF_SCOPE / UNRESOLVED。明确区分病历管理判断与研究机会；执行、条件意向不自动冒充已作出决定。

新证据、新管理变化、独立机会分别评价。毒性、患者条件/意愿或预定复评无需新增影像也可形成 CP。报告到达本身不是 CP；缺前置依据的 BEFORE 保留未锚定状态。合理行动空间保留多种选择和条件，不把指南推荐当唯一答案。

Problem Track 是持续临床问题的语义身份。Comparator 仅从同轨道候选中提出，未知则未定；不得默认全局最近。整体/子动作/重叠不是严格重复。重复或支持须指定既有候选及原文；合并不丢来源。不能完成四项测试时保留 UNRESOLVED，不能编造缺失字段。

仅使用所提供的 source_handle / candidate_handle。入口同一 Registry v1.0.0 是唯一规则来源；不维护另一临床规则表。输出 CPAdjudication 数组，不授予研究资格。
