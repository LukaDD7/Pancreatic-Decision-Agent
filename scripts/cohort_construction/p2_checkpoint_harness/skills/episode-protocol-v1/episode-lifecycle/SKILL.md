---
name: episode-protocol-v1-episode-lifecycle
description: PDAC Episode Construction v1 episode-lifecycle clinical semantic task
version: 1.0.0
rule_registry_version: 1.0.0
---

# Episode Lifecycle v1

GoalCourse 是持续目标，Episode 是带边界的连续尝试。依据提供的临床事件和原文提议 START / CONTINUE / CLOSE / CENSOR / REOPEN / UNKNOWN，明确 previous_boundary_handle 与成员 candidate_relationships。

首次明确激活才 START；NAT、暂停、调整、优化、复评、恢复在目标未终止时 CONTINUE；只有实际手术/探查完成或明确目标终止依据才 CLOSE。资料/随访截止不证明目标结束，应 CENSOR。临床终止之后有新明确激活依据才 REOPEN 新尝试。复发再切除可以形成新尝试候选，不能把所有术后资料一概排除。

边界须逐字绑定原文，不从首末 CP 时间、同一管理目标或关系连通分量推断。缺失、矛盾、先后未知保留 UNKNOWN/REVIEW_REQUIRED。术后病理不回填术前机会。生命周期是研究操作定义，不声称为指南 Episode 定义。

只使用临床语义句柄，不维护 Episode ID/数据库状态。引用入口实际加载的同一 Registry v1.0.0。输出 LifecycleProposal 数组；提议是 Agent 暂定。
