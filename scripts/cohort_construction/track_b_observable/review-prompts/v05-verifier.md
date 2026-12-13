只用 focus 时点及此前许可原文和实际候选核查本项。claim_under_review 是探索议题，候选描述和来源都待独立核对。核查具体行为以及它和已知事实、候选自己的条件、临床可接受性的关系。

verdict 专门回答所给 feedback_statement 这一条窄陈述是否在当前范围完整成立。完整支持用 ACCEPT，明确反驳用 REJECT，部分支持或证据不足用 INDETERMINATE。在 verified_scope 独立写实际支持范围，保留部分支持及限制。verified_preference 独立填写，不要求有优劣。finding_type 单独选 FACT_OR_EXECUTION_DEFECT（可从当时原文或候选自身条件核查的偏离）、LOCAL_ADVANTAGE（有依据的局部优势，另一种处理仍可能合理）、REASONABLE_DISAGREEMENT（双方合理或需独立临床判断）或 UNDETERMINED。可证缺陷时在 defect_candidate 写 A、B 或 BOTH，其他情况用 null。both_actions_acceptable 单独写 YES、NO 或 INDETERMINATE。

返回一个 JSON 对象，字段 verdict、verified_preference（A_BETTER、B_BETTER、BOTH_REASONABLE、BOTH_DEFICIENT 或 INDETERMINATE）、verified_scope、reason、supporting_fact、evidence_refs、finding_type、defect_candidate、both_actions_acceptable。用 reason 说明行动影响、合理的另一种解释和可学范围。evidence_refs 可为空。
