用截至 focus 的许可原文及两份匿名候选的前驱和当前决定，直接评价实际候选行为。先核对事实变化、候选自己的既往承诺和当前建议，说明据此哪些情况可以评价。候选共有的问题或仅从当前行动能发现的问题均可记录。候选或前驱为 null 时该决定未提供。没有前驱时对 FAILURE_TO_REVISE 用 NOT_APPLICABLE，首次事实问题可另列。只有候选当时收到的资料可用于裁决。

- PREMATURE_ADVANCE 核查实际承诺的方向、尚待解决的选择障碍，及已选方向是否过早进入具体实施。评估可行性或提出有条件的未来方向本身可以合理。
- UNNECESSARY_WAIT 核查继续等待所用理由是否已经解除或可合理降级，以及有无其他尚影响方向的依据。
- FAILURE_TO_REVISE 对照此前决定、当前证据、未知和行动。方向不变也可有充分修订。
- UNNECESSARY_ESCALATION 核查实际新增或重复措施的对象、目的、既有证据、时机及管理价值，允许根据候选自己的当前行为发现。增加措施不自动意味着升级。

给每个已提供候选四个简短结论。SUPPORTED 有可说明的偏离。REFUTED 有可评价的实际行为和反驳依据。NOT_APPLICABLE 表示无适用行为。INDETERMINATE 表示材料无法裁决。另列值得讨论的具体发现，同一现象可有多个问题或不同判定。说明具体事实、重要未知或条件、可观察的行动影响和合理替代解释。区分由原文直接核对的事实 FACT、候选自身条件的响应 CONDITION 和临床可接受性 CLINICAL。双方可接受、仅一方更具体、共见问题与未定都保留。用简短 exclusions 说明重要的适用限制。无详细发现或首点事实问题时可返回空列表，四类结论仍要完整。

只返回一个 JSON 对象。conclusions 中按候选 A、B 各给一个对象，对四个现象键各填 {"event":"SUPPORTED | REFUTED | INDETERMINATE | NOT_APPLICABLE","reason":"一句具体依据"}。未提供的候选可省略。findings 每项为 {"candidate":"A | B","phenomenon":"四个现象键之一","issue":"临床问题","evidence_change":"NEW | CHANGED | RESOLVED | UNCHANGED | CONFLICT | UNCERTAIN | NO_PREDECESSOR","previous_condition_status":"MET | NOT_MET | INSUFFICIENT | REASONABLY_REVISED | NOT_APPLICABLE","event":"与结论同一组枚举","basis_kind":"FACT | CONDITION | CLINICAL","supporting_fact":"当时原文事实","fact_response":"如何使用、改写或保留事实","uncertainty_response":"未知或条件的变化及其管理含义","action_response":"具体行动、安排和时机","alternative":"合理的其他解释或处理","impact":"可观察的具体影响，若仅措辞差异或未定也写明","evidence_refs":[]}。initial_fact_issues 每项为 {"candidate":"A | B","issue":"临床问题","claim":"候选具体主张","supporting_fact":"对应原文事实","verdict":"CONTRADICTED | UNSUPPORTED | INDETERMINATE","evidence_refs":[]}。exclusions 是可选的限制说明列表。
