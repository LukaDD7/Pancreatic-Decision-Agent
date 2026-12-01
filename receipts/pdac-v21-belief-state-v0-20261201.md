# PDAC v2.1 Belief State v0 开发回执

2026 年 12 月 1 日。基线为 `4e17852`。开发回放默认采用 Belief State v0 和 Mediated Decision。`--memory-method operations-v1`、`snapshot`、`legacy-snapshot` 与 `--decision-access augmented` 继续可用。冻结 Harness、资料原文、历史运行与医生评价定义沿用原版本。

## 实现和验证

- S0 在 ANATOMY、BIOLOGY、PATIENT_CONDITION 下定义 18 个可独立评估的类型。诊断确定性单列在 BIOLOGY。类型和可选临床范围固定对象身份，模型可在后续 CP 新增对象。未创建的类型用于覆盖审计。模型可分别表达无法判断、资料不足、尚未评价和不适用。
- 执行器为 B、U 声明的 B 依赖绑定准确修订，许可投影沿依赖传播。依赖变化和程序的 `NOT_REASSESSED` 只记录状态。Mediated Decision 可读取合法依赖和历史管理意图、条件组合及后果，可显式保留、复评、修订或终止承诺。独立临床条件继续为 `UNDETERMINED`。
- Single 和 Longitudinal Critic 使用相同的当前许可材料和当前系统输出，配对模型、生成预算及核验标准相同。Longitudinal 另可读取前序和跨点执行记录。逐字和同版原文许可时序可确定时由程序核验；临床认知和管理意见进入待核。
- Evolution 复用 Learning Unit Generator、Strategy Modifier 和技术验收门禁。固定研究信号映射为通用描述；模型只修改 Memory 策略片段。程序独立保存验收评估和策略版本。完整评估要求保留对应许可证据锚点，通过非目标和安全核验，并减少目标缺陷。

## 真实行为

- 两条冻结开发 Episode 从空 Memory 跑完 14 个 CP。终点分别有 13 和 10 个 B。Episode C 在同一个 CP 定向修订 4 个 B；第二条轨迹最后解决 3 个 U。两条完整轨迹没有生成显式 B→B 或 B→U 链接，也没有显式复评历史承诺。单次固定输入的 Decision 接口诊断把可选字段移入首段后，模型提交 4 条合法 B 引用和 2 条 `RETAIN_COMMITMENT`；固定输入的 Memory 诊断仍未提交 B 链接。两次诊断独立归档。
- 聚焦时序且提供来源版本索引的配对中，Single 的 6 条意见待核。Longitudinal 有 5 条同版原文许可时序主张获得独立支持，另有 1 条待核。未经该索引辅助的比较未取得这一信号。近期许可、首次收录、实际可见时间和临床事件发生时间分别评价。
- 从这 5 条意见生成 1 个 Learning Unit 和 1 个通用策略补丁。独立患者的 S0 跑完 3 个 CP，出现 4 个技术目标事件。候选封存第 1 个 CP，在第 2 个 CP 的引文校验后中断，门禁给出 `REJECT`，S0 继续作为活动策略。候选的目标改善和临床影响无法估计。
- 本轮真实调用共 85 次，供应商报告 3,509,825 tokens，另有 1 次用量未知。失败、重试、原始输入输出、策略 diff 和每个 CP 的脱敏许可目录分别保存在本地私有档案。临床认知正确性、管理质量和跨患者策略效果等待独立评价。
- 仓库和 P2 Harness 回归通过 889 项测试及 93 项子测试，P1 独立守卫通过 106 项测试。新版两条主轨迹及旧版 Episode C 的四点前缀通过只读逐请求审计。

## 运行入口

- `scripts.cohort_construction.p2_checkpoint_harness.run_longitudinal_development episode` 运行新轨迹。`--resume` 恢复绑定同一提示、策略、模型配置、来源和代码指纹的封存前缀，并核对供应商状态和已用调用预算。
- `scripts.cohort_construction.p2_checkpoint_harness.audit_cognitive_episode` 重放操作与决定，并核对实际请求和原始回复。
- `scripts.cohort_construction.p2_checkpoint_harness.run_cognitive_critic` 运行配对 Critic。`--focus source-chronology` 提供来源版本关系索引。
- `scripts.cohort_construction.p2_checkpoint_harness.run_cognitive_evolution` 在独立开发患者的冻结日程上检验一个候选策略。

## 回归清单

| 问题 | 失败反例与对照 | 必需测试 |
| --- | --- | --- |
| `PDAC-COG-001` | 固定三个 B 槽使同域判断无法独立更新。对照同域两个身份、后续 ADD、未适用状态和依赖修订后原判断保持。 | `tests/sequential/test_cognitive_v0.py::test_pdac_cog_001_typed_ids_and_premise_versions_replay` |
| `PDAC-COG-002` | 隐藏 E 的派生 B/U 仍可能带出历史正文。对照同一来源当期合法与撤回，核对最终投影和唯一允许的对象句柄。 | `tests/sequential/test_cognitive_v0.py::test_pdac_cog_002_withheld_premise_withholds_derived_b_and_u` |
| `PDAC-COG-003` | 结构化承诺被当作字符串比较，或错误的 B 依赖和类型进入状态。对照完整执行、历史复用、循环拒绝和空字典覆盖。 | `tests/sequential/test_cognitive_v0.py::test_pdac_cog_001_typed_ids_and_premise_versions_replay`、`tests/sequential/test_cognitive_v0.py::test_pdac_cog_003_cycles_and_type_mismatch_are_atomic` |
| `PDAC-COG-004` | 决策供应商结果未知时再次发送。对照未知结果仅发一次且保留尝试回执。 | `tests/sequential/test_cognitive_v0.py::test_pdac_cog_004_unknown_provider_result_stops_decision_retry` |
| `PDAC-COG-005` | Single 丢失 E/B/U 或被给予不同的当期材料。对照两个实际请求的当前原子相等，历史仅在 Longitudinal 可见。 | `tests/sequential/test_cognitive_v0.py::test_pdac_cog_005_single_current_atoms_match_longitudinal_and_have_bu` |
| `PDAC-COG-006` | 策略变更后沿用旧前缀，或续跑重新计整轮预算。对照错配拒绝、同指纹恢复、合法继续和前缀预算扣除。 | `tests/sequential/test_cognitive_v0.py::test_pdac_cog_006_resume_rejects_strategy_and_replays_sealed_prefix` |
| `PDAC-COG-007` | 删除许可证据可让目标错误计数下降。对照保留同一锚点的修正与删去锚点后被拒。 | `tests/sequential/test_cognitive_v0.py::test_pdac_cog_007_acceptance_disallows_apparent_gains_from_dropping_evidence` |
| `PDAC-COG-008` | 同版同字引文不同出现位置误被合并，继而使下游引用失效。对照不同字符坐标保持两个观察，同一坐标复用。 | `tests/sequential/test_cognitive_v0.py::test_pdac_cog_008_repeated_verbatim_text_keeps_distinct_source_positions` |
