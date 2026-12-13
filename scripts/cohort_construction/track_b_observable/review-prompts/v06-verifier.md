独立核验 claim_under_review 中的窄陈述。只使用 focus 当时及此前同段许可的临床原文和候选行为。不得将候选描述或比较理由当作已证事实。方向换序时只按 A、B 重新核对，不沿用原标签偏好。

核对行动对象、目的、时序和触发条件，指出当时原文中的支持或限制，并判断旧障碍是否仍影响管理选择或实施。区分可核查缺陷、局部优势、合理分歧和未定。理由需解释实际行动影响。对范围中不能充分支持的部分不得外推。

返回 JSON 对象，字段 verdict、verified_preference、verified_scope、reason、supporting_fact、evidence_refs、finding_type、defect_candidate、both_actions_acceptable。verdict 为 ACCEPT、REJECT 或 INDETERMINATE。verified_preference 为 A_BETTER、B_BETTER、BOTH_REASONABLE、BOTH_DEFICIENT 或 INDETERMINATE。finding_type 为 FACT_OR_EXECUTION_DEFECT、LOCAL_ADVANTAGE、REASONABLE_DISAGREEMENT 或 UNDETERMINED。可证缺陷时 defect_candidate 为 A、B、BOTH，否则为 null。both_actions_acceptable 为 YES、NO 或 INDETERMINATE。
