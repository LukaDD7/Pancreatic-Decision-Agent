# Episode Harness 实施策略冻结（2026-11-29）

状态：`FROZEN_IMPLEMENTATION_STRATEGY`
来源：用户在 2026-11-29 提供的最新实施策略，用户明确要求严格实施并停止采用 Codex 原开发方案。
适用范围：PDAC Episode Harness 的当前局部闭环及 T1～T7。
边界：这是工程实施策略冻结，不是临床、统计、动作字典、评价阈值或正式研究放行冻结。

## 1. 治理与优先级

- 本文件是当前实现的唯一现行开发策略。
- `docs/pdac-v2.1-development-handoff-20261129/开发方案.md` 及其 `任务清单.json` 标为 `NOT_ADOPTED`，仅保留为历史审计材料。
- 不再从研究规范逐条翻译出平行工程对象。先确定第二层、第三层实验需要消费什么，再实现最低充分交付。
- 保留 r61 EpisodeBuilder、Candidate Checkpoints、Comparator、材料投影及既有运行机制。采用 comparator-preserving refactoring，不重写一套 Transition Agent 或平行临床图。
- 独立审核是验证与研究资格手段，不是生成 Episode、CP、Transition 或候选 ΔE 的算法，也不是技术开发的普遍前置条件。
- 不以新增 Schema、状态字段或模块数量作为进展指标。优先复用现有对象及其 provenance；没有消费者的新字段不进入主执行链。

## 2. 下游最低充分交付

Harness 向下游提供六类能力：

1. `get_episodes(patient_id)`：患者候选 Episode。
2. `get_checkpoints(episode_id)`：Episode 内可回放决策机会。
3. `get_task(cp_id)`：当前 CP 的任务、信息边界及适用动作空间。
4. `get_snapshot(cp_id)`：当前合法可见证据与许可原文。
5. `get_transitions(episode_id)`：有明确关系依据的候选 CP 转换。
6. `get_evidence_delta(transition_id)`：转换两端的对象级证据变化。

核心交付是 Episode、CP、CP 当时可见资料 H、Decision Task、CP Transition 和 Evidence Delta。Memory、Decision、Critic 在该环境上运行；Harness 不预先生成正确患者认知或正确决策。

## 3. Episode

Episode 是从患者进入一次根治性切除路径评估开始，到该管理目标终止或观察结束为止，围绕这一目标展开的连续临床评估过程。

- Episode-level Goal 保持连续；CP-level Question 可以演化。
- 补充影像、病理、实验室检查、减黄、营养改善、术前准备及同一根治意图下 NAT 和再评估均不机械新建 Episode。
- 转科、出院再入院、时间间隔、术后关键词均不单独构成切分依据。
- 实际完成根治性切除或明确终止当前根治目标可作为回顾性关闭依据；随访截止但无终止依据标记右删失。
- 已终止后重新启动独立根治路径评估时才建立新 Episode。
- Episode 可含非 CP 上下文事件。
- 终止依据只用于回顾性环境组织与审核，不得提前进入 Episode 内模型输入。
- 保留 EpisodeBuilder 的关系组装机制。只有病例或针对性反例证明存在作用域错误时才修复，不按示例批量改写真实 Episode。

## 4. CP

CP 是一次模型独立患者认知和决策调用机会：`CP_i = (t_i, H_i, Q_i)`。

- `t_i` 是信息可见性边界，`H_i` 是该边界合法资料，`Q_i` 是当前管理任务。
- Actual Decision CP 与 Research Opportunity CP 使用统一算法接口，来源分别保存；来源与 `BEFORE_ACQUISITION / AFTER_EVIDENCE_ARRIVAL / MANAGEMENT_REASSESSMENT` 不强行绑定为一个互斥枚举。
- 第一次明确治疗路径判断、新证据后的实质再评价（无论方向是否改变）可保留 CP。
- 多份文书记载同一判断合并；仅复述既有结论不形成新 CP。
- 新检查无独立管理判断时默认作为上下文；有明确研究任务时可构建 Research CP。
- 新动作但无证据变化时，独立管理判断仍可形成单点 CP，但不自动产生证据驱动 Transition。
- 时间或边界无法确定时保留候选与问题记录，不用于严格回放。
- 历史决策锚点可定位 CP，但含历史医生答案的原文不得泄露到模型决策输入。

## 5. Transition

区分三种语义，但不建立三套平行图：

1. Temporal Order：时间先后。
2. Comparator Relation：旧 comparator 已判断的比较与证据承接关系。
3. Research Transition：从既有关系投影、供下游实验消费的候选转换。

候选转换检查：

- C1 身份连续：同一患者、同一 Episode。
- C2 时间确定：前一决策边界严格早于后一决策边界；同刻或未知不强制排序。
- C3 证据连续：能定位两端之间新增、修订、失效、保持及可用性变化。
- C4 任务可比：存在共同评价维度，不要求自然语言问题或 `management_question_id` 字符串完全相同。

采用 Episode-level Goal 连续、CP-level Question 演化、Transition-level Evaluation Domain 明确的工程解释。共同维度可包括诊断确定性、解剖学可切除性、肿瘤生物学风险、患者身体条件、胆道梗阻、未解决问题及根治路径管理；具体维度是否适用于 ΔM/ΔA 由任务定义与后续研究冻结决定，代码不自行推断临床等价。

Comparator 投影规则：

- `RETAIN_CP + FIRST_VISIBLE`：保留起始 CP，不强制生成入边。
- `RETAIN_CP + NEW_EVIDENCE_ROUND`：沿 comparator chain 投影转换候选。
- `CONTEXT_ONLY + NEW_EVIDENCE_ROUND`：保留中间证据上下文并承接到后续独立 CP。
- `SUPPORT_ONLY`：保留来源引用，不形成独立管理 CP。
- `REVIEW_REQUIRED`：保留候选与未定原因；若影响前序身份或证据依赖，不自动跨越。
- 有效取证前后 Research CP 可根据取证事件、结果身份和可用时间形成转换，不强迫旧管理 comparator 再作一次临床判断。
- 保存原 comparator、disposition、evolution、evidence_supports、原始及压缩后 comparator、context chain 和引文。

## 6. EvidenceSnapshot 与候选 ΔE

- 患者级 EvidenceLedger 保存稳定观察身份、临床对象关联、原文、来源、版本和时间；CP 边界投影 EvidenceSnapshot。
- ΔE 是两个快照的对象级 Diff，不是文本自由总结，也不生成 B 或 A 的临床答案。
- 新一次检查或检验为 `ADDED`；同次报告正式修订为 `REVISED`；明确撤销为 `INVALIDATED`；重复引用不新增；可用性变化为 `AVAILABILITY_CHANGED`；脱敏、解析和政策修正不冒充临床 ΔE。
- 不同时间的两次检验保留为两个观察，并用临床对象身份关联，不能互相覆盖。
- 已在完整 Ledger 但前 CP 不可见、后 CP 合法可见的证据必须形成真实可用性变化，不得因对象 ID 已存在而漏算。
- 快照还需证明哪些对象没有新的变化依据，以支持下游检验“应更新”和“应保持”。
- Harness 生成 ΔE；Memory 生成 ΔM；Decision 生成 ΔA；Critic 研究三者失配。

技术开发与研究资格解耦：

```text
if mechanically_replayable:
    build_snapshot()
    compute_candidate_delta()
    run_agent()
if formal_analysis_eligible:
    include_in_formal_metrics()
```

候选 ΔE 的计算不得要求 `analysis_eligibility == ELIGIBLE`。独立审核继续控制正式指标、临床参考和许可放行。

## 7. T1～T7 实施任务

- T1：固化旧 CP、disposition、comparator、evolution、evidence_supports、context chain，迁移不丢信息。
- T2：核实 Episode 与 comparator 作用域；只有实际反例证明跨 Episode、跨目标或全局证据消费错误时才修复。
- T3：从现有 comparator chain 投影独立 CP 之间的 Transition，补充 Research CP 证据到达关系，不重做临床判断。
- T4：完成患者级证据身份、资料边界、原文引用、Mask 与未知时间分态。
- T5：候选 ΔE 与正式研究资格解耦，覆盖新增、保持、修订、撤销、重复引用及可用性变化。
- T6：使用真实开发病例运行基础 LLM、前后 Memory 更新及 Critic 输入构造；不要求临床评价得分，不冒称正式实验。
- T7：输出 r61 前后差异审计，解释新增、删除、合并 CP/Transition 的原因，检查证据丢失、错误合并及未来信息泄露。

## 8. 验收

每例生成 Case Report，至少包含 Episode 数、可回放 CP 数、候选转换数、任务完整性、资料边界回放、关系原文支持、上下文证据承接、未来信息检查、对象级 ΔE、开发回放资格和正式研究资格。开发 `PASS` 不提升正式研究 `NOT_REVIEWED`。

至少覆盖以下真实失败模式或针对性回归：

- 同一 CT 多次复述不产生虚假新增。
- 多个 Context 节点完整承接区间证据。
- 新证据但 Action 不变可保留转换。
- Action 变化但无证据变化保留单点 CP，不伪造证据驱动 Transition。
- 不同 Episode 时间相近不自动连边。
- 同刻或顺序未知不强制排序。
- 报告完成早于实际可用时不提前释放。
- 既往与当前胆红素保留两次观察及关联。
- 术后病理不进入术前 CP。
- 脱敏或解析修正不产生临床 ΔE。
- 同一证据在不同管理问题中的使用不得被其他问题全局消费；只有反例成立才修改 comparator 作用域。

完整回执必须区分：代码实现、合成反例、r61 实际观察、真实模型开发回放、独立临床审核和正式研究资格。未执行真实模型或临床审核时如实保留，不以静态测试替代。
