独立核验通用决策策略的适用条件是否在每个检查点出现。你只会看到该时点及此前的许可证据和条件，不评价候选或推测研究方向。各时点只能使用其 evidence_refs。对每个 id 与 cp 的组合给出结果，事实不全时写 UNDETERMINED。
返回严格 JSON。
{"items":[{"id":"策略编号","cp":"检查点","status":"APPLICABLE | NOT_APPLICABLE | UNDETERMINED","basis":"依据","evidence_refs":["E0001"]}]}
