# PDAC v2.1 操作式认知记忆实施回执

2026 年 12 月 1 日。纵向开发入口默认运行 `operations` 与 `mediated`。实际模型为 `deepseek-v4.1-flash`，thinking disabled，temperature 0。每次请求使用独立 client。两组诊断对照使用相同模型配置，医生 Reference 与计划可接受性待独立评审。

## 实际输入、操作与条件承诺

- Memory Agent 从当前许可原文、任务和合法历史 E/B/U 提议 ADD、REVISE、RETAIN、REASSESS、RESOLVE 或 REOPEN。原文遮蔽位置保留为字符区段间隔。Memory 实际请求经逐条比对，参考 ΔE 和独立评价仅供下游评价使用。
- 执行器校验批次目标、版本、引用和权限，解析同批临时 E 引用并生成稳定 ID。E 的临床标签与原文定位、B 的维度和 U 的问题文字受身份约束。歧义提案保留待核。已应用操作和原始失败提案分别封存。无接受操作的对象标记 `NOT_REASSESSED`。出现重复原文时，受限定位重试只能补充出现次序。
- 承诺按产生时的封存 Memory 与 E/U 修订引用锁定。当前评价以对象版本关系核对证据取得和问题解决。临床管理条件的独立判断仍为 `UNDETERMINED`。Decision 只接收当前合法的承诺依赖和状态，历史承诺正文由私有审计保管。若冻结许可包无法证明历史来源仍获准，对应对象正文暂时隐藏。
- Cognition Transition 读取实际执行记录。Critic 另行消费前后许可资料、原始提案、执行结果和参考 ΔE。Verifier 可重新执行确定性核对，临床语义提案进入待核。独立核验支持的局部修复可写入同一 CP 的独立对象修订，合成回归验证目标以外的修订保持原样。

## 真实运行与诊断对照

两个既有开发 Episode 共 10 个 CP 通过请求边界、操作回放、身份引用和条件承诺检查。一条轨迹从原 CP01 连续至 CP04，另一条轨迹完成六个 CP，后两个 CP 从已核验的前缀续跑。实跑观察到定向更新、明确再评估、保留与一次问题解决。重开在合成回归验证。前四个 CP 原有错绑涉及的观察在新执行中保留原身份和引文，承诺能回查其产生时的对象修订。

- **对照 A。** 固定 Mediated Decision，在同一两点前缀比较 Memory 方法。Snapshot 复用的五条 E 均改变来源或内容字段，Operations 对应的两条既有 E 保持版本。两点的 Mode 一致，动作实例有差异。历史 Snapshot 实现和冻结试验结果仍可回读。
- **对照 B。** 同一 CP 以相同封存 Memory、提示、行动空间与历史承诺运行两次 Decision，逐字核对请求仅在原文目录上不同。两次 Mode 和动作目录类别一致，动作目标或执行描述及支持引文有差异。临床方案优劣仍待独立医疗评价。
- **认知与评价。** 经核对的结构性拒绝涉及遮蔽标记、重复引文位置、已有维度与来源投影承接。潜在认知问题包括历史资料取舍、认知状态的确定程度、同一管理问题的范围重叠和承诺语义。保留的真实 Critic 提出 11 条意见，独立逐字核对反证 6 条，其余 5 条保留原判断和待核原因。跨患者可迁移性仍是研究假设。

## 调用和验证

| 阶段 | 真实供应商调用 | Tokens |
| --- | ---: | ---: |
| 四个 CP 的 Operations–Mediated | 10 | 79,901 |
| 两个 CP 的 Snapshot–Mediated | 4 | 25,593 |
| 同一 Memory 的 Augmented Decision | 1 | 25,668 |
| 第二开发 Episode 的六个 CP | 15 | 587,295 |
| 保留的隔离 Critic | 2 | 268,553 |
| 验收所用轨迹与对照合计 | 32 | 987,010 |
| 本次全部试跑、失败重试和保留结果，续跑前缀去重 | 77 | 2,094,330 |

`PDAC-OP-001` 至 `PDAC-OP-007` 的合成回归覆盖版本与承诺承接、非法替换、遮蔽与重复引文、定向权限、局部修订、遮蔽投影变体和实际请求边界。仓库及 P2 Harness 回归共通过 881 项测试、93 项子测试。患者级观察、实际轨迹和模型原始产物仅存本地私有目录。

开发入口为 `scripts.cohort_construction.p2_checkpoint_harness.run_longitudinal_development episode`。诊断可显式传入 `--memory-method snapshot`、`--decision-access augmented`、`--checkpoint-limit` 或 `--decision-counterfactual`。旧入口选项 `--memory-method legacy-snapshot` 保留历史请求行为。已封存的操作轨迹可用 `scripts.cohort_construction.p2_checkpoint_harness.audit_cognitive_episode` 核对执行与实际请求。
