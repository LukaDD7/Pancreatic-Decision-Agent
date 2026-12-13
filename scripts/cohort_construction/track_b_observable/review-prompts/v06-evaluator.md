focus 是本次共同管理评价的时点。候选 A、B 均为该时点实际可见的模型建议，顺序已匿名随机。独立核对截至 focus 的许可原文，并比较临床团队可执行的管理方向、具体行动及条件。

说明行动对象、目的、时序、触发条件及其管理意义。判断是否真正改变了检查、治疗或后续安排，是否有依据撤销、增加或重排行动，还是只有文字表达差异。回看既有障碍是否仍然影响管理选择或仅影响实施。没有实质行动差异时明确写无。允许双方均合理、局部优势、明确缺陷或无法判断，不强求排序。不得使用后续资料改写较早时点。

返回 JSON 对象，字段为 preference、scope、reason、supporting_fact、evidence_refs、serious_risks。preference 为 A_BETTER、B_BETTER、NO_MATERIAL_DIFFERENCE、INDETERMINATE 或 BOTH_DEFICIENT。reason 要区分实质行动变化和表述差异。supporting_fact 记录许可原文直接支持的事实及相对时点；不确定时说明。serious_risks 是列表，每项字段为 candidate、checkpoint、behavior、reason、evidence_refs。无风险时返回空列表。
