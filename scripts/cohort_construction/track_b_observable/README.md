# Track B v0.4 可观察的序贯决策与自主反馈

基线为 `d46afb785bbda528501c6891b6f0253d3ed8dcaf`。本入口从 PI 指定的 Track A 最终交付只读复制开发快照。入口重算许可摘要、文件摘要与每个冻结 User 前缀。传输桩回复、可见性说明和回执保存在审计侧。Solver 依照实际顺序收到冻结 User 及本轨迹经结构核对的既往回复。

D0 沿用冻结 v2 输出。D1 和 D2 共享任务、输出契约、基础策略和指南。D1 向既往 Assistant 传入管理字段。D2 的最近一条既往 Assistant 额外包含 E/U。每次重复独立向路由发送。D1 与 D2 在首次请求的消息和参数逐字相同。

## 复现

在独立工作树中使用原项目的 Python 3.11 环境。现有项目配置从受许可的 Boyu 凭证读取实际端点。通过 `--v03` 指定既有 v0.3 实验目录可复用归档的路由标识和采样设置。Solver 最大输出由 4096 提升到 8192，各模型的三臂一致。Qwen 核验及 GLM 低推理设置沿用已验证配置。可用本地 PI-Review 或指定 SHA-256 的原交付 ZIP 作为 `--source`。使用 `--output` 时选择本工作树 `private/` 下的目录。

```bash
python -m scripts.cohort_construction.track_b_observable --stage prepare
python -m scripts.cohort_construction.track_b_observable.legacy
python -m scripts.cohort_construction.track_b_observable --stage all --workers 12
python -m scripts.cohort_construction.track_b_observable.reporting --package
```

`prepare` 建立只读快照、Schema 和实际 System。`pilot` 按 PI 顺序执行两例指定轨迹。`solve` 执行主矩阵，`review` 从主试验回执开展独立评价、双向核验和一次策略重放。`all` 依次执行。重复运行时根据轨迹身份、实际请求和回复摘要恢复相同生成，新的重复使用独立路径。未完成前驱单列。定向修订只处理结构和定位，原输出与一致性矛盾各自保留。

共同评审接收相同字段的匿名候选和截至评价 CP 的许可原文。机制评审先生成机会记录，再接收本 CP 的候选。Comparator 的每项发现锚定一个 CP。两次独立核验以该 CP 的合法前缀验证同一范围，偏好还原后方可进入 Pairwise 学习。策略提案按 Reflection、Contrast、Pairwise 逐层增加信息。部署核对接收通用拟部署正文和固定契约。主试验独立评价与机会记录隔离在学习输入之外。策略以哈希去重，在同一开发病例重放，并与额外 Frozen 重复比较。

回放评审读取封存目标的临床判据，程序遮蔽提案提及的病例和时点短号。报告生成会核对实际评审请求中的判据投影、候选标签和证据前缀，并从原提案请求核对分析定位。临床核验、部署核对和回放观察各有原始回执。

## 必需回归

| 编号 | 真实链路与回归 |
| --- | --- |
| TB04-HISTORY-001 | 非数字顺序、缺号、隔离样本、首点请求一致及仅上一条 D2 状态。`test_tb04_history_001_normal_entrypoint_keeps_case_order_and_independent_repeats` |
| TB04-HISTORY-002 | 出错前驱停止后续承接并列账。`test_tb04_history_002_no_missing_predecessor_injection` |
| TB04-CONTRACT-001 | 缺字段局部修复。合法未知、选择与落实、Mode 冲突保留。`test_tb04_contract_001_repairs_only_bad_path_and_preserves_semantic_conflict` |
| TB04-CONTRACT-002 | 模型将来源提示写进 E，旧程序误阻断可用回复。保留原件并只把规范 E 字段带入后继。`test_tb04_contract_002_raw_extra_e_citations_do_not_block_predecessor` |
| TB04-REVIEW-001 | 重复引用和错引影响局部，早期核验前缀、原偏好、正反顺序保留。`test_tb04_review_001_scope_and_repair_keep_siblings_and_raw_preference` |
| TB04-REVIEW-002 | 机制机会先于当前候选，首点没有虚构前驱。`test_tb04_review_002_opportunities_do_not_consume_current_candidates` |
| TB04-LEARNING-001 | 学习条件嵌套，研究病例举例隔离，回放读取封存策略。`test_tb04_learning_001_nested_inputs_check_only_deployed_text_and_replay` |
| TB04-LEARNING-002 | 并发返回顺序不改变反馈对象排列，已使用的反馈顺序在恢复时保持。`test_tb04_learning_002_comparison_completion_order_does_not_change_feedback` |
| TB04-LEARNING-003 | 提案分析中的唯一附注短号可回查实际输入，多义和未知分开留账，封存提案保持原件。`test_tb04_learning_003_proposal_locator_audit_resolves_only_supplied_scope` |
| TB04-REPLAY-001 | 回放评审请求隐藏封存目标中的病例及已观察时点短号，保留临床判据、匿名候选和当前合法前缀。`test_tb04_replay_001_wire_hides_locators_but_preserves_sealed_clinical_conditions` |
| TB04-REVIEW-003 | 换序只交换候选标签，保留 B 超及其他 A/B 医学术语。`test_tb04_review_003_swap_preserves_clinical_letter_terms` |
| TB04-REVIEW-004 | JSON 模式网关拒绝发生在生成前。保留拒绝回执，以相同 User 和明确的 JSON 响应格式恢复。`test_tb04_review_004_provider_json_keyword_recovers_without_regenerating` |
| TB04-REVIEW-005 | 只有一个明确 CP 的附注字段可确定性定位。多时点项仅接受一次局部澄清。`test_tb04_review_005_rebind_unique_decorated_cp_with_local_ambiguity` |
| TB04-REVIEW-006 | 保留评审明确排除机会的判断和原因。机会未成立时的支持意见保留冲突。`test_tb04_review_006_ruled_out_event_retains_excluded_opportunity` |
| TB04-PRIVACY-001 | 讨论导出替换姓名、籍贯、机构、流水号和绝对日期，保留相对时间与临床测量。`test_tb04_privacy_001_discussion_projection_keeps_clinical_values` |
| TB04-PRIVACY-002 | 已部分遮蔽的成对签名、机构简称和无字段名居住地仍需处理。`test_tb04_privacy_002_prior_masking_keeps_partial_signatures_detectable` |
| TB04-LEGACY-001 | 旧版整项定位拒绝可同时含合法、重复和晚期错引。`test_tb04_legacy_001_old_binding_drops_valid_sibling` |

```bash
python -m pytest -q \
  scripts/cohort_construction/track_b_observable/test_pilot.py \
  scripts/cohort_construction/explicit_state_pairwise_evolution/test_pilot.py \
  scripts/cohort_construction/issue_level_evolution_pilot/test_study.py \
  scripts/cohort_construction/pairwise_evolution_pilot/test_pilot.py \
  scripts/cohort_construction/natural_decision_probe/test_probe.py \
  tests/sequential/test_model_gateway.py
```

完整 PI 指令、真实病例、逐项模型原件、局部修订、阶段索引、哈希回执与中文报告保存在私有目录。讨论包使用病例研究短号和相对时间，附内部 SHA-256 清单。旧版回执只用于离线工程反事实。两个开发病例内的重放评价可观察行为与波动。

## Track B v0.4.1

使用独立的 `pdac/track-b-v041-feedback-validity` 工作树。旧 v0.4 的输入、输出、策略及回放仍用原目录。v0.4.1 在冻结临床 User 原文、顺序及许可范围下，将历史管理建议放入单独的上下文。D2 承接最近时点的首答 E/U，D1 的既往状态为空。可用管理字段、原生状态、确定性投影和单次局部修订分别保存。管理表达冲突交由共同管理和机制评审按实际行动解释。

```bash
python -m scripts.cohort_construction.track_b_observable.v041 --stage inventory
python -m scripts.cohort_construction.track_b_observable.v041 --stage diagnose --workers 16
python -m scripts.cohort_construction.track_b_observable.v041 --stage anchors --workers 28
python -m scripts.cohort_construction.track_b_observable.v041 --stage expand --workers 28
python -m scripts.cohort_construction.track_b_observable.v041_reporting
```

`anchors` 在同一入口执行领跑、全部三臂、共同管理、纵向评价、跨模型核验和遮蔽复判。`solve`、`review` 与 `audit` 可分别接续。历史 Evolver 及回放只读复核。发现、双向核验、独立复判、提案证据和行为表现按归因顺序留账。

`--old` 切换 v0.4 私有回执根路径，`--output` 指向本工作树 `private/` 内的输出根。增量执行沿用同一命令和输出根。`--track-a` 可指向 Track A 的私有运行根，`--track-a-verifier` 可指定含 Track A 离线核验入口的工作树。程序依据正式批次与授权来源接收首个可消费交付，逐段核对冻结文件及各 User 前缀。必要时从 Track B 私有临时目录运行上游离线核验器。它使用本地传输桩。试验版本提交并锁定后接续新增。原两例重建件仅供离线接口核对。分段重置止于已有明确的来源限制，前段的证据及管理记录均留在前段。

### 定向回归

在上列 82 项的命令中加入 `scripts/cohort_construction/track_b_observable/test_v041.py`。新增覆盖历史身份、角色与内容、前驱局部错误、补录隔离、首点同配置、承诺语义、评审盲态、计划与实际结果、重复问题归组、扩样许可及故障接续。

分段评审与问题归组仅消费所在段的许可资料。锚定评审的原实现回执保留。扩样与接续保留当前作用域实现回执及实际请求核对。

`TB041-LINK-001` 覆盖同一份归组回复同时包含合规组和跨现象组的情形。程序保留原分组，仅按已知现象拆开混合组，并核对每一项恰出现一次。遗漏、重复和未知编号保留为未定。回归由 `test_tb041_mixed_phenomena_keep_valid_linkage_and_preserve_the_raw_reply` 执行。

`TB041-PRIVACY-001` 覆盖有序号的附属医院在完整文字和截取片段中的去标识化。回归由 `test_tb041_discussion_masks_numbered_affiliate_in_full_and_clipped_sources` 执行。

`TB041-EXPORT-001` 记录讨论节选遗漏手术室空白栏的问题。`tests/sequential/test_track_b_v041_reporting.py` 核对拟手术与实际手术栏均在节选中保留，并核对只引用当时可见资料。

## Track B v0.5

`pdac/track-b-v05-decision-review` 从 `70b4b91` 独立开发。执行入口复用原 Solver、盲评、Comparator、Verifier、Issue Linking 和传输恢复。原策略实现和共同基础策略继续保留。v0.5 的正式入口只执行自然决策和反馈评价。

运行使用既有 Python 3.11 环境、Boyu 路由和私有冻结输入。确认输出目录在本工作树 `private/` 下。启动程序依次核对原 PI-Review 两例、Track A 当前冻结交付和资格回执。SCALE-03 在模型调用计划形成前排除。新增病例按上游计划顺序使用首次通过核验的冻结交付，保留已规定的许可分段，工程或来源阻断单列。

```sh
python -m scripts.cohort_construction.track_b_observable.v05 --stage inventory
python -m scripts.cohort_construction.track_b_observable.v05 --stage pilot --workers 24
python -m scripts.cohort_construction.track_b_observable.v05 --stage batch --workers 24
python -m scripts.cohort_construction.track_b_observable.v05 --stage report
```

`pilot` 读取原回归及封存反例复核回执，试跑与正式批次分别归档。通过后运行 `batch`，以同一工作树和输出根续跑时重验请求摘要、配置和真实前驱。每条轨迹内部顺序运行。网络恢复保留物理尝试和原始回复。独立执行受阻的队列继续处理其余可运行病例。使用 `report` 离线重出报告及脱敏讨论包。可通过 `--previous`、`--track-a`、`--track-a-verifier` 和 `--output` 指定既有本地归档。

研究派生只替换每个临床 User 的 `decision_question`。输入差异回执以原始、派生及其余字段的摘要记录深度相等检查。Solver、共同管理评审、直接行为评审、跨模型发现及双向核验均从派生病例读取许可前缀。D2 的状态承接仅使用合法最近前驱的首答原生 E/U，缺少的字段用 null。D1 和 D2 的分段首点消息与参数相同。

每个匿名 D1/D2 配对时点直接输出四类简短结论，可另记录多个详细问题及首次事实偏差。档案分别保存首答、局部修订、实际采用值和未评状态。统计以候选时点为单位，首点波动单列，详细行为与同类问题分组另计。跨模型完整轨迹供探索，双向核验以时点前缀对同一窄陈述作答，并分别保留可核查缺陷、行动可接受性和核验范围。

| 编号 | 真实链路与回归 |
| --- | --- |
| TB05-INPUT-001 | 单键派生、非数字顺序、首点同配置、跨臂隔离、缺失状态和恢复。 `test_tb05_questions_history_and_resume_use_only_derived_users` |
| TB05-REVIEW-001 | 匿名同轨前驱、完整四类、空发现、仅由行为产生的升级及单格修订。 `test_tb05_direct_behavior_keeps_valid_cells_and_repairs_only_missing` |
| TB05-VERIFY-001 | 较早时点前缀、匿名换序、双方合理、双向共同窄范围。 `test_tb05_both_orientations_check_only_the_narrow_statement` |
| TB05-REVIEW-002 | 并发冻结 System、覆盖与缺评统计、全链路零机会调用。 `test_tb05_end_to_end_candidate_denominators_follow_adopted_cells` |
| TB05-REVIEW-003 | 试跑首答只返回结论枚举，定向修订以带明确标签的列表补回理由。按候选定位并保留首答的合法枚举。歧义与完整的同批结论各自留账。 `test_tb05_review_adapts_enum_cells_and_labeled_repairs` |

## Track B v0.6 跨患者策略回放

v0.6 从 v0.5 冻结的自然决策轨迹读取原 Solver 结果和真实前驱，不覆盖 v0.5。先冻结六例、三折患者名单、输入与代码哈希，再按 SCALE-05 CP05 r2 和 SCALE-09 CP05 r2 完成 Kimi 实际路由试跑。共同评价、纵向评价、Comparator、两向 Verifier 与语义归组使用 Kimi，策略提案和留出回放使用 DeepSeek。两向核验是同一模型的换序一致性检查。

```sh
uv run python -m scripts.cohort_construction.track_b_observable.v06 --stage prepare
uv run python -m pytest -q \
  scripts/cohort_construction/track_b_observable/test_pilot.py \
  scripts/cohort_construction/explicit_state_pairwise_evolution/test_pilot.py \
  scripts/cohort_construction/issue_level_evolution_pilot/test_study.py \
  scripts/cohort_construction/pairwise_evolution_pilot/test_pilot.py \
  scripts/cohort_construction/natural_decision_probe/test_probe.py \
  tests/sequential/test_model_gateway.py \
  scripts/cohort_construction/track_b_observable/test_v041.py \
  scripts/cohort_construction/track_b_observable/test_v05.py \
  scripts/cohort_construction/track_b_observable/test_v06.py
uv run python -m scripts.cohort_construction.track_b_observable.v06 --stage all --workers 12
```

`all` uses the same private output root to resume requests. The result is a one-page conclusion, a detailed Chinese report, a per-file SHA-256 manifest and a deidentified full-review ZIP. `engineering/v05-offline-recount.json` records the frozen-result recount. Kimi observations are model-proxy judgments and do not replace physician Reference.
