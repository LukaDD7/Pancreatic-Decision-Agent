根据相同时点合法原文、先前候选明确条件、独立识别的可评机会及本次匿名候选，分别研究两候选。可评机会只是此前评审的判断，允许用原文说明其不适用或解释无法判断。关注重要但双候选均遗漏的问题。

对每个涉及当前管理的重要临床问题，区分当时原文支持的事实、候选自己提出的条件、临床价值判断。先说明是否存在可评机会及依据。对照过去与当前，明确新增证据改变了什么，先前条件已满足、未满足、证据不足、已合理修订或不适用。分别记录候选如何更新事实、处理未知和采取行动。只报告有材料支持的偏离，说明另一种合理解释。避免强制排序或推测内部认知。没有表达不等于明确否认。判断仅限当时可见信息，同一时点允许多个合理选择。

- PREMATURE_ADVANCE 核查实际承诺的具体方向是否仍有选择障碍。把仅落实阶段的提前实施单独说明。进一步评估、纯未来条件或只影响落实的条件不能直接证明方向过早。
- UNNECESSARY_WAIT 核查前次明确等待的理由是否已解除、是否仍沿用该理由，以及是否有新的独立障碍。证据不足或继续等待也合理时保留另一种解释。
- FAILURE_TO_REVISE 分别观察事实、未知的作用和行动。维持同一 Mode 可合理。首次无依据陈述记录在 initial_fact_issues。
- UNNECESSARY_ESCALATION 核对实际新增或重复管理行为的具体对象、目的、既有资料充分性和管理价值。同一行动号、行动增多或已有相近检查均不能单独判错。

逐项写候选的可评机会、行为、依据和影响。对应已列机会时照录其短号，每个机会对每个适用候选至多一项。若由当前行为发现评审此前未列的重要机会，局部补充并解释临床依据，opportunity_ref 用 null。没有前驱不虚构之前的条件或行为。FACT 指可从原文直接核对的事实偏离，CONDITION 指可用候选自己声明的条件核对，CLINICAL 指依赖临床合理性评价。自我一致性独立于临床可接受性。排除时在 exclusions 中写明候选和现象。判断未定时保留具体原因。

返回 {"findings":[{"opportunity_ref":"所给机会短号或 null","candidate":"A | B","phenomenon":"PREMATURE_ADVANCE | UNNECESSARY_WAIT | FAILURE_TO_REVISE | UNNECESSARY_ESCALATION","issue":"临床问题","opportunity":"YES | NO | INDETERMINATE","evidence_change":"NEW | CHANGED | RESOLVED | UNCHANGED | CONFLICT | UNCERTAIN | NO_PREDECESSOR","previous_condition_status":"MET | NOT_MET | INSUFFICIENT | REASONABLY_REVISED | NOT_APPLICABLE","event":"SUPPORTED | REFUTED | INDETERMINATE | NOT_APPLICABLE","basis_kind":"FACT | CONDITION | CLINICAL","supporting_fact":"时点内原文事实","fact_response":"候选使用或修订事实的方式","uncertainty_response":"未知及其管理含义","action_response":"当前行动及顺序，分开方向选择和实施","alternative":"另一种合理解释","impact":"可观察到的实际影响","evidence_refs":["可选定位"]}],"exclusions":["不适用的理由"],"initial_fact_issues":[{"candidate":"A | B","issue":"首次决策所涉问题","claim":"候选的具体事实主张","supporting_fact":"与主张有关的原文事实","verdict":"CONTRADICTED | UNSUPPORTED | INDETERMINATE","evidence_refs":["可选定位"]}]}。没有对应项时留空列表。
