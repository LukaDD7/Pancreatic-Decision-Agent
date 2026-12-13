# Track B Issue-level Contrastive Evolution Pilot v0.2

基于 `pdac/pairwise-evolution-pilot-v01` 的 `8a445a0`。本包在研究分析层复用 Natural Decision 请求、v2 输出解析、Boyu 路由与回执、先前 Comparator 和 A/B 核验。两名开发患者的 Generation 0 从原始回执导入。

## 运行

在独立工作树的 `private/` 下保留 v0.1 使用的提示归档与历史路由只读链接，并沿用已设置的模型环境。以交付方提供的 Track A manifest 哈希核验正式目录。输入交叉核验必须在任何分析模型发送前通过。

```bash
source_private=/absolute/path/to/PDAC_Episode_Harness_Dev/private
historical=/absolute/path/to/PDAC_Pairwise_Evolution_Pilot_v01/private/pairwise-evolution-pilot-v01
snapshot=/absolute/path/to/sealed/track-a-snapshot
pilot=private/issue-level-evolution-pilot-v02
manifest_hash='<交付方提供的 SHA-256>'

python -m scripts.cohort_construction.issue_level_evolution_pilot \
  --source-private "$source_private" --v01 "$historical" \
  --track-a "$snapshot" --track-a-sha256 "$manifest_hash" \
  --output "$pilot" --stage all

python -m scripts.cohort_construction.issue_level_evolution_pilot.reporting \
  --output "$pilot" --package
```

`prepare` 仅检查原始轨迹和新版许可。然后可依次使用 `discover`、`evolve`、`replay`。各阶段保留原始回执并以相同请求恢复。诊断回看已使用早期封存时，可通过 `--diagnostic-track-a` 和 `--diagnostic-track-a-sha256` 指定其只读快照；程序与正式快照比对实际使用的开发区段、截止时间和扣留依据，再绑定正式 Held-out。`v02/` 保存新阶段结果。讨论 ZIP 在本地生成。

## 研究口径

- 开发患者的候选 CP 按实际请求序列组织。分析器用 Track A 逐 CP 原文及历史模型建议考察持续的临床问题。已扣留 CP 保留历史建议以供事后查对。分析器返回的短段号在单次请求内定位原文 Unicode 坐标。
- 原始 Solver 证据和 Track A 许可不一致的区段按来源身份和字符覆盖登记。版式扣留单列。时间、当次目标或 CP 前提受到影响时，相应的原始自然决策及以其为历史的后续自然决策进入诊断材料。
- 历史 Comparator 的 22 个实际请求和换序核验请求由程序重放组装并核对指纹。结果留有各阶段资格。新整体偏好必须有支持同一方向的局部语义复核。相同输入的重复评价单列。
- 对齐以该 Episode 的已核验单点反馈全集为比较对象。区分当前 CP 可见差异、合并早期单点反馈可获得的历史差异、全集中缺具体跨时点关系的候选。
- 进化组每组只有一次同容量提议，输入只含共同基础 Skill 和本组放行反馈。部署增补、有效 diff 和逐条反馈使用台账以策略锁绑定。
- Held-out 消费 Track A 原患者级划分的合法多 CP 序列。评估按盲化 A/B 配对，单列具有已复核证据变化的承接边。策略适用性使用候选输出前的临床资料判定。所有有效 diff 为空时，使用两个同 Skill 会话测量对照波动。

## 回归登记

| 编号 | 异常层与结果范围 | 本轮回归 |
| --- | --- | --- |
| PEP01-BIND-001 | v0.1 引用定位把相邻许可区段作为互不相交的搜索窗口，漏掉旧纵向比较的一条引用。 | `test_pep01_bind_001_citation_crosses_real_adjacent_fields_only`。实际旧回执在 `prepare` 中重新定位，覆盖区间缺口、重复命中和单一区段。 |
| ILP02-PREF-001 | 旧整体方向可能只受到任意绑定发现的支持。 | `test_ilp02_pref_001_bound_opposite_or_swapped_inconsistent_finding_cannot_support_overall`。含同向通过、反向发现和交换不一致。 |
| ILP02-REF-001 | 模型可能引用其他检查点才可用、已撤回或不存在的段号。 | `test_ilp02_ref_001_request_scope_future_and_retired_refs_are_rejected`。 |
| ILP02-TIME-001 | 原自然轨迹请求实际暴露 Track A 扣留的时钟和目标区段，后续自然轨迹承接了这些请求。 | `test_ilp02_time_001_checks_actual_source_and_character_exposure` 和 11 份同源 User 的哈希及实供坐标回查。 |
| ILP02-GATE-001 | 首批诊断分析在工作流比对新的 Track A 封存前发送。 | `test_ilp02_gate_001_checks_producer_seal_before_any_model_dispatch`。旧批保留为中止。本轮从新版许可下重新发起，不再使用旧批回执。 |
| ILP02-VERSION-001 | 正式快照更换时，保存原诊断请求并比对其临床资料和时序许可。 | `test_ilp02_version_001_ignores_projection_identity_but_preserves_evidence_cutoff`。 |
| ILP02-ALIGN-001 | 标签顺序和当前单点可能被误当作临床时间及该 Episode 全集。 | `test_ilp02_align_001_compares_episode_pool_and_real_order`。 |
| ILP02-CTRL-001 | 空增补对照可能被误计为策略干预。 | `test_ilp02_ctrl_001_empty_diff_runs_one_same_skill_control_instead_of_intervention`。 |

```bash
python -m pytest -q scripts/cohort_construction/issue_level_evolution_pilot/test_study.py \
  scripts/cohort_construction/pairwise_evolution_pilot/test_pilot.py \
  scripts/cohort_construction/natural_decision_probe/test_probe.py
```
