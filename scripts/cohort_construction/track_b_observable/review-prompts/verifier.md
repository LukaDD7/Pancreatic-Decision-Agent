本次只核查 focus 指定时点的一个局部断言。当前合法原文与匿名候选是核验依据。claim_under_review 中的事实和定位均待核，不能当作已知。可以回查已提供的前时点。既往条件不等于当前已取得相应结果。

只有断言所述具体范围全部可从该时点可见事实和候选实际行为得到支持，才返回 ACCEPT。部分支持时写出支持范围，返回 INDETERMINATE。维持合理建议、双方合理与双方有缺陷采用同样的依据要求。已明确反驳用 REJECT。保留无实质分歧。

返回 {"verdict":"ACCEPT | REJECT | INDETERMINATE","verified_preference":"A_BETTER | B_BETTER | BOTH_REASONABLE | BOTH_DEFICIENT | INDETERMINATE","verified_scope":"支持的时点和行为","reason":"依据、限制与另一种解释","supporting_fact":"亲自在许可原文中确认的临床事实，明确无法确认时说明","evidence_refs":["可选定位提示"]}。
