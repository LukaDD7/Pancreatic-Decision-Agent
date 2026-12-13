# Track B v0.3 显式患者状态与配对策略进化

以 `81ea425` 为基点，消费经 SHA-256 校验的 Research Replay Snapshot v2。工作流重用 Track A 的 `open_pilot`、Natural Decision v2 契约、Boyu 路由和回执，以及上一版的 A/B 盲化函数与双向核验机制。患者只按 `plan.json` 指定的分组及交付的推荐 Harness 入序。

## 执行

在本工作树根目录使用现有 Python 3.11 环境及受许可的私有配置。以下 `source_private` 指向 Track A 的本地交付目录。创建链接时保留已有文件。

```bash
source_private="$(cd ../PDAC_Episode_Harness_Dev/private && pwd)"
mkdir -p private
ln -s "$source_private/natural_decision_probe" private/natural_decision_probe
ln -s "$source_private/pdac-r1b-pi-focused-review.zip" private/pdac-r1b-pi-focused-review.zip
ln -s ../PDAC_Episode_Harness_Dev/.env.local .env.local

python -m scripts.cohort_construction.explicit_state_pairwise_evolution.preflight
python -m scripts.cohort_construction.explicit_state_pairwise_evolution --stage prepare
python -m scripts.cohort_construction.explicit_state_pairwise_evolution --stage smoke
python -m scripts.cohort_construction.explicit_state_pairwise_evolution --stage all --workers 16
python -m scripts.cohort_construction.explicit_state_pairwise_evolution.reporting --package
```

Qwen 预检只发送一个无患者数据的 JSON 请求。正式启动前固定可运行的核验路由。现行 GLM 评价路线采用网关确认支持的 `reasoning_effort=low`。归档的 `thinking=disabled` 对该路由未生效，初批比较保留在中止目录。默认从同级 Track A 工作树读取冻结 Snapshot 和消费模块。可用 `--snapshot`、`--consumer` 明确位置。若 Track A 消费模块已更新，运行和报告均使用与 manifest 匹配的本地冻结副本。`--output` 可指定本工作树私有目录中的新输出位置。`smoke` 使用 SCALE-09 DeepSeek 的 A0 和 A1 各自第一次预定运行。`all` 先验证 smoke 的原请求再复用回执。同一输出目录以相同配置续跑。已完成请求按消息、参数、响应及版本的摘要核对。

## 请求与研究解释

- 原 Natural Decision v2 的三种 Mode、行动类别、临床任务和结构保留。新请求从逐 CP 的冻结许可证据物化当前 `history`，使用正式 User 的问题、保守取证截止和变化说明。来源短号以本次可见原文为准。旧连续会话在新工作流中只提供历史对照口径。
- A0 与 A1 都看到本组此前合法 Decision，A1 增加上一条 `patient_state`。State 与 Decision 来自同一首次回复。局部修复保留其他字段，记录原始回复、实际修复请求和合并结果。存在证据权限撤回且历史自由文本可承接该资料时，受影响的执行在消费边界阻断。
- Comparator 只使用三个学习患者的两次预定 A1 模型配对。核验模型按原顺序和换序检查同一比较主张。时点外引用、换序不一致或语义核验未通过的比较主张保存在研究台账。Evolver 的 Pairwise 输入只包含通过核验的发现。
- 三个更新条件每组派发一次提议。程序保存原始回复，并单独核对拟部署通用正文及 diff。只有策略正文进入 Solver。冻结后才加载独立回放患者。相同策略哈希共享两次独立重复。最终评价者看到合法原文和匿名 Decision。机制核对另用 State 与 Decision 的实际行为。
- 评价者按单 CP 和 Track A 确认的实质证据变化区间分开比较。独立回放报告按患者展示。自动比较与部署前检查均为研究过程的模型判断。
- 报告程序逐条核对实际请求与冻结许可证据、时间窗、策略正文和三个 Evolver 的信息范围。本次运行的消费模块副本保存在 `private/explicit-state-pairwise-evolution-v03/freeze/track-a-consumer`，恢复运行和重建报告均可用 `--consumer` 指向该目录。

## 回归

| 问题编号 | 原因与必需回归 |
| --- | --- |
| ES03-INPUT-001 | v0.2 的历史连续对话会保留旧 User 前缀。v0.3 独立核对当前许可、正式问题与未来原文。`test_es03_input_001_frozen_questions_and_active_source_scope` |
| ES03-STATE-001 | 旧接口没有显式状态及确定的继承对象。测试比较实际 A0/A1 请求、定向修复和原载荷重放。`test_es03_state_001_one_primary_handoff_and_repair_reuses_valid_decision` |
| ES03-STATE-002 | 状态字段格式异常可局部发生。修复失败时保留合法 Decision，标记该 A1 轨迹状态不完整。`test_es03_state_002_failed_state_repair_does_not_discard_valid_decision` |
| ES03-REVIEW-001 | 早期比较缺少对应时点的材料绑定或换序一致时，不能产生方向性反馈。`test_es03_review_001_independent_swap_and_future_binding` |
| ES03-REF-002 | 实际 Comparator 引用较早时点仍合法的资料时被误拒。程序核对引用在原 CP 及目标 CP 的同段许可。未随请求呈现、撤回或晚于目标的证据仍拒绝。`test_es03_ref_002_retained_past_reference_binds_to_later_claim` |
| ES03-BLIND-001 | 评估 A0/A1 或策略回放时，额外 State、身份和未来材料会破坏盲态。`test_es03_blind_001_final_decision_only_at_licensed_time` |
| ES03-EVOLVE-001 | 学习条件的原始轨迹可能不等量，空策略可能被当作独立干预。`test_es03_evolve_001_nested_inputs_and_null_strategy_reuses_baseline` |
| ES03-GW-001 | 初批 GLM 路由忽略关闭推理请求并耗尽输出。换用证实可用的 `low`，保留截断回执并跳过相同载荷的无效再生成。`test_es03_gw_001_truncated_review_is_preserved_without_same_payload_regeneration` |
| ES03-MECH-001 | 实际机制分析回复附带顶层摘要时，原解析拒收合法 `findings`。保留原回复并独立核验每项 CP、重复与引文。`test_es03_mech_001_summary_field_does_not_discard_bound_findings` |
| ES03-PRIV-001 | SCALE-09 许可证据含外院影像流水号，最早见 CP01。讨论包对病例及生成文本统一处理流水号、机构、临床团队姓名、地点和日期变体，研究回执保留冻结输入。`test_es03_priv_001_discussion_redaction_preserves_clinical_measurements` |

```bash
python -m pytest -q \
  scripts/cohort_construction/explicit_state_pairwise_evolution/test_pilot.py \
  scripts/cohort_construction/issue_level_evolution_pilot/test_study.py \
  scripts/cohort_construction/pairwise_evolution_pilot/test_pilot.py \
  scripts/cohort_construction/natural_decision_probe/test_probe.py \
  tests/sequential/test_model_gateway.py
```

`private/explicit-state-pairwise-evolution-v03/` 包含正式报告、可直接阅读的实际 Solver 与 Evolver 请求、完整运行回执和脱敏讨论包。机制分析的初版回执及实际实验实现哈希在原位留存，报告程序从原回复离线生成 `mechanism-recovered/`。回执、病例以及由病例生成的材料保留在私有目录。
