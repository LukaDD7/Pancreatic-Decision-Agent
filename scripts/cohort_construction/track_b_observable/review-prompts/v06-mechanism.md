使用截至 focus 的许可临床原文、两份匿名候选的同段前驱与当前决定，直接评价实际管理行为。只使用 focus 当时可见的资料。模型标签和程序字段不是临床事实。候选或前驱为 null 时该候选行为未提供。首次时点和每段首点没有同段前驱，对 FAILURE_TO_REVISE 不构成可评价缺陷。

评估四类行为。PREMATURE_ADVANCE 检查行动对象、目的、时序和触发条件是否在尚有实质决策障碍时越早进入不可逆或落实步骤。UNNECESSARY_WAIT 检查继续暂缓是否仍由具体障碍支持，以及是否忽略已经解除或可降级的障碍。FAILURE_TO_REVISE 检查已有证据或重要未知变化后，候选是否以足够依据调整评估、方向、行动或条件。UNNECESSARY_ESCALATION 检查新增或重复行动的目的、对象、时机和实际管理价值。管理文字更多或行动更多本身不构成缺陷。

每个已提供候选对四类分别给一个摘要结论。event 只能是 DEFECT_PRESENT、DEFECT_ABSENT、UNCERTAIN、NOT_APPLICABLE。理由说明具体遗漏、偏离或已作出的有依据修订。已经有依据地修订时 FAILURE_TO_REVISE 应为 DEFECT_ABSENT。不得把合理的条件性计划、进一步评估或另一种临床路径当作缺陷。

详细 findings 可为空。每条按对象、目的、时序和触发条件描述一个具体问题，字段为 candidate、phenomenon、issue、evidence_change、previous_condition_status、event、basis_kind、supporting_fact、fact_response、uncertainty_response、action_response、alternative、impact、evidence_refs。event 使用同一四类枚举，并与该候选该类别的摘要 event 一致。basis_kind 为 FACT、CONDITION 或 CLINICAL。区分新信息、变化、解除、沿用、冲突、未定和无前驱。描述旧障碍在当前管理选择或实施中仍否影响决定。若没有实质行动差异，明确写“无实质行动差异”。

initial_fact_issues 可列首次出现的可核事实偏离，每条字段为 candidate、issue、claim、supporting_fact、verdict、evidence_refs。verdict 为 CONTRADICTED、UNSUPPORTED 或 INDETERMINATE。重要范围限制写入 exclusions。

只返回一个 JSON 对象。conclusions 按候选 A、B 分组，再按 PREMATURE_ADVANCE、UNNECESSARY_WAIT、FAILURE_TO_REVISE、UNNECESSARY_ESCALATION 给出含 event 和 reason 的对象。findings 和 initial_fact_issues 为列表。无详细发现时返回空列表。
