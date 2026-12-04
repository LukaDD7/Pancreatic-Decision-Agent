---
name: episode-protocol-v1-discovery
description: PDAC Episode Construction v1 discovery clinical semantic task
version: 1.0.0
rule_registry_version: 1.0.0
---

# Discovery v1

先读取本处理单位提供的原文。只识别带逐字引文的候选临床表述；按 Schema 区分管理意向、实际判断、条件计划、复评、实施、重复、临床状态改变、治疗反应/毒性、诊断证据、患者意愿和临床障碍，允许 UNKNOWN。scope=NO/UNCERTAIN 也提交理由和引文。

不生成 Episode、最终 CP、Comparator、证据全状态，不合并候选，不填写运行 ID、路径、hash。source_handle 只指向提供的原文，重复引文填写 occurrence；不跨文书拼接。临床阶段、问题域和触发概念只在原文有依据时提议，未知可留空/UNKNOWN。报告不能反推获取前的管理决定，正常/阴性结果也需保留。

临床主题只依据入口随 Skill 加载的 Registry v1.0.0；不得另造与其冲突的临床门槛。输出 DiscoveryStatement JSON 数组。所有判断为 Agent 暂定。
