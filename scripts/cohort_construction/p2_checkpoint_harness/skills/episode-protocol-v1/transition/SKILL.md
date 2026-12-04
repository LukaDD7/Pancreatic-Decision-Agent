---
name: episode-protocol-v1-transition
description: PDAC Episode Construction v1 transition clinical semantic task
version: 1.0.0
rule_registry_version: 1.0.0
---

# Transition v1

逐项判断提供的候选关系，区分 SAME_OPPORTUNITY / SUPPORTS / REFINES / EVIDENCE_AVAILABLE_FOR / EVIDENCE_USED_BY / REASSESSMENT_OF / MANAGEMENT_CHANGE / DUPLICATE_OF / CONTAINS / OVERLAPS / NO_LINK / UNCERTAIN。给出关系、顺序和依赖各自的原文依据及不确定性。

可用不等于使用；先有报告不证明团队引用该报告。相同 GoalCourse 不证明相同 Decision Domain 或 Problem Track。跨问题证据依赖可保留为辅助关系。不得强连全部 CP，不要求新增检查；无新增影像的复评也可能有纵向关系。

只对同一已知 Problem Track、同一问题域的独立 CP 判断研究纵向关系。未定不删节点；组成/重叠/支持不冒充纵向 Transition。机械回执、Agent 语义和独立资格分别保存，输出不能授予资格。

只使用提供的临床语义句柄和引文。入口随 Skill 加载的 Registry v1.0.0 为唯一临床规则来源。输出 RelationJudgment 数组。
