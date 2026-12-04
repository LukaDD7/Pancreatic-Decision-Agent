# Episode v1.1 稳定问题与回归登记

分类：ENGINEERING。修复版本：Protocol v1.1 / Schema 1.1.0草稿 / CP Skill 1.1.2（其他Skills 1.1.1）。本表记录开发接口或执行缺陷；测试通过不等于临床准确率提高。原失败回执和早期源码 hash 位于私有 pilot 目录，未覆盖。测试位于 `tests/episode_construction/`，下表简写 P=`test_protocol.py`，L=`test_live_controls.py`。真实模型的外部结局未知保留为未解决，不被合成测试核销。

| 稳定编号 | 首次异常层 / 实际根因层 | 失败反例及影响 | 最小修复和必需回归（含对照） |
| --- | --- | --- | --- |
| EP11-SEM-001 | CP 校验 / Schema 语义准入 | 单一行动或未枚举行动被排除 | 删除行动数量与 distinctness 的临床 validator；P `test_revision_single_or_unenumerated_actions_keep_cp`（实际参数见该文件）及行动状态参数化控制 |
| EP11-SEM-002 | Discovery / 阶段职责 | 未填最终问题/阶段阻断事件保留 | 阶段/问题域/问题可选；P `test_revision_discovery_optional_hints_preserve_original_event`；保留 scope NO、UNCERTAIN 与绑定失败反例 |
| EP11-SEM-003 | Domain 投影 / 规则双真值 | 精确 signals 未命中被当作没有研究机会 | Registry 参考化；未知规则保留来源候选；P `test_revision_unknown_rule_preserves_each_distinct_source_question`；有规则/无规则同样能进入语义裁定 |
| EP11-SEM-004 | CP / 新证据与机会混淆 | NAT 毒性、计划性再评估、阴性报告无机会 | P `test_deep_t04_toxicity_without_imaging_can_keep_cp`、`test_deep_t05_negative_arrival_needs_question_or_milestone`、`test_deep_t06_planned_nat_reassessment_without_tests`；无问题的证据保留未定 |
| EP11-SEM-005 | CP / 获取时点反向推定 | 只有后来 MRI 报告却生成获取前机会 | P `test_deep_t07_report_cannot_invent_preacquisition_cp` 与 `test_deep_t08_prior_concern_anchors_before_and_excludes_result`；仅显式前置依据可解除该语义缺口 |
| EP11-SEM-006 | 去重 / 部分包含被当重复 | 组合计划及子决策之一丢失 | P `test_deep_t02_composite_and_component_remain_distinct`、`test_deep_t01_repeated_plan_sources_are_not_string_merged`；CONTAINS/OVERLAPS 不推定 DUPLICATE |
| EP11-SEM-007 | Lifecycle / 成员与状态更新顺序 | UNRESOLVED/OUT_OF_SCOPE 升级成员；冲突后 Episode 已关闭 | proposed/retained 分开、canonical duplicate lineage、先冲突后改状态；P `test_conflicting_membership_cannot_close_new_attempt`、`test_duplicate_identity_cannot_cross_mechanically_blocked_intermediate`、`test_revision_unresolved_and_out_of_scope_membership_remain_proposed` |
| EP11-SEM-008 | 投影/修复 / 身份过粗 | 同一事件的不同问题或同问题不同暂停/恢复依据被程序合并 | 条目完整身份、限定修复目标；P `test_contextual_questions_in_same_domain_are_not_program_merged`、`test_revision_same_question_different_original_contexts_reach_adjudication`；L `test_aud_live_domain_repair_keeps_legitimate_same_event_sibling` |
| EP11-SEM-009 | Track / 边界行身份重建 | 同一 Track 跨生命周期行产生不同身份；同 Episode 被当同 Track | Episode+Agent track_handle 持续身份，累积依据；P `test_revision_track_identity_survives_boundary_rows_and_preserves_disagreement`、`test_deep_t03_one_episode_multiple_domains` |
| EP11-SEM-010 | Transition / 未消费真实 membership | 时间邻近或同目标成为转换；跨 Episode 被放行 | 消费实际成员、Track、顺序和依赖引文；P `test_deep_t13_same_goal_different_tracks_no_transition`、`test_revision_cross_episode_relation_is_auxiliary_not_transition`、`test_available_evidence_is_not_used`；显式 DIFFERENT_TRACK 不被导航覆盖 |
| EP11-SEM-011 | 时间/材料 / 来源存在冒充可用 | 未知时间删除候选或术后病理回填 | P `test_deep_t14_unknown_time_keeps_semantics_blocks_strict`、`test_deep_t12_postop_pathology_never_backfills_preop`、`test_relation_temporal_gate_checks_its_own_future_source`、`test_acquisition_clock_proof_cannot_bypass_source_contract`、真实来源版本证明参数化控制 |
| EP11-SEM-012 | 关联引用 / 非局部拒绝 | related_candidate_handle 错误导致合法 CP 消失 | 仅隔离无效关系；P `test_revision_related_target_failure_is_local_to_relation`；合法来源/非法目标配对 |
| EP11-SEM-013 | Domain 合并 / 活动候选注释丢失 | 同一上下文仅合并 rule_ids，另一条规则适用解释及未定未进入 CP 输入 | 合并完整 rule_applications、uncertainties 与迁移来源；P `test_revision_merged_projection_retains_all_rule_explanations_and_unknowns`；相同副本与不同 PARTIAL 解释配对 |
| EP11-SEM-014 | Relation 消费者 / 协议枚举不一致 | REFINES 被误列包含支持并固定排除 | REFINES 使用相同 Episode、Track、顺序和引用门禁；P `test_revision_decision_refinement_uses_same_episode_track_requirements`；REASSESSMENT 对照及缺成员反事实，仍不授予正式资格 |
| EP11-SEM-015 | CP承接 / 可选字段presence丢失及重复填报 | Domain已有阶段/问题被CP默认UNKNOWN/null覆盖，且强制抄写cp_origin/trigger；Live正常化和修复又抹去字段省略信息 | 可选修订、显式字段更新、正常化/修复/序列化保留presence；P `test_revision_cp_omission_preserves_prior_semantics_and_explicit_changes`（省略/明确未定/新值三对照）；L `test_revision_cp_field_presence_survives_full_live_adapter_and_repair`（原输出/局部修复两条八阶段链）。原引文保留，新引文仍核验；真实患者未进入CP阶段 |
| EP11-LIVE-001 | Stage Skills / 本地读取被当模型使用 | 离线 loaded=true 却无实际模型上下文 | 实际请求注入 hash+catalog+加载后请求+可观察工具/格式证据；P `test_model_payload_runtime_fields_blocked_and_stage_skills_loaded`；L structured-final/empty 控制及私有实际请求审计 |
| EP11-LIVE-002 | Agent 修复 / 结构化 final 未入历史 | 修复请求只有空 assistant，重生成合法兄弟 | session 保存原 JSON final；L `test_aud_live_structured_final_survives_local_repair`；原失败引文与修复引文配对 |
| EP11-LIVE-003 | 中断恢复 / 缓存只识别 SUCCESS | 工具第二步恢复重发，或 PARSE_ERROR 再计费 | 终态响应原样免费回放、无随机 spill；L `test_aud_live_terminal_replay_keeps_original_receipt`（SUCCESS/PARSE_ERROR）、`test_aud_live_interrupted_tool_step_reuses_both_completed_requests`（2→2） |
| EP11-LIVE-004 | 权限 / 开发来源许可混用正式 release | 开发请求取得正式资格或跨患者绑定 | 独立来源构建授权及每请求精确 scope；L `test_aud_live_source_scope_does_not_authorize_formal_release`；P 来源患者/版本/重复引文/权限控制 |
| EP11-LIVE-005 | 空阶段 / skip 缺少 Task key | 空 Discovery 后 record() KeyError | 显式 skip receipt 无需伪 Task hash；L `test_aud_live_empty_discovery_completes_all_empty_consumers`；有对象仍必须调用模型 |
| EP11-LIVE-006 | 工具反馈 / 搜索无界 | 大量命中产生超上下文反馈 | 目录30条、检索12条、查询200字符、正文页6000字符；L `test_aud_live_search_and_directory_are_bounded`、`test_source_paging_preserves_complete_body_and_stable_tool_result` |
| EP11-LIVE-007 | 局部修复 / 关系目标可漂移 | 被拒关系修复成无关两端 | 限定原两端+类型；L `test_aud_live_relation_repair_cannot_change_endpoints`；Domain 合法同事件兄弟对照见 SEM-008 |
| EP11-LIVE-008 | 运行版本 / 覆盖配置或重置预算 | 换 config/run ID 绕过病例余额，旧 Skill 消费被误报新版 | 不可变 config+lineage、显式 donor+原 Skill、跨运行患者预算；L `test_aud_live_revision_reuses_explicit_donor_and_keeps_patient_budget` |
| EP11-LIVE-009 | provenance / 适配数组冒充原响应 | 无法逐项回溯真正 prompt/response | normalized representation+source_calls；私有 audit 校验所有7个原请求/结果与SQLite，不能把多 prompt 合成单 hash；原模型消息内容与HTTP字节区分 |
| EP11-LIVE-010 | 预算 / 已到上限阻止免费恢复 | 第40条已持久化却不能回放 final | GatewayLedgerBudget 只把新派发交给账本门禁；L `test_aud_live_capped_budget_allows_free_replay`；新请求仍阻断 |
| EP11-LIVE-011 | 未知结局 / 恢复盲目重发 | 超时请求可能已收费又发一次 | UNKNOWN/IN_FLIGHT 拒绝重派发；L `test_aud_live_unknown_outcome_never_redispatched`；真实三例未知调用各1次attempt |
| EP11-LIVE-012 | 完整上下文 / 只量 Task 漏算提示与工具 | 实际请求超过上下文或预留 | 完整 messages 测量及输出/headroom；L `test_aud_live_full_request_context_gate_precedes_dispatch`；有界批次不丢原文拼接 |
| EP11-LIVE-013 | Temporal/Material / 模型提议无消费者 | Stage 执行但判断未绑定到候选材料 | 绑定 proposal 与 reviewer queue，严格门禁不被模型覆盖；P `test_revision_temporal_and_material_proposals_reach_consumer_without_release`；实际患者未运行到此阶段，尚无真实验证 |
| EP11-LIVE-014 | 未知用量 / 独立病例续跑预算 | 不确定病例被改ID重发，或未知量按0计 | 隔离患者并预留原500k，独立病例仍受原总/病例上限；L `test_aud_live_quarantine_follows_patient_across_config_revisions`、`test_aud_live_independent_patient_uses_original_caps_with_full_quarantine_reserve` |
| EP11-LIVE-015 | 异常诊断 / Gateway 丢失 cause | 原三条未知调用仅有通用错误码，无法从历史回执区分DNS/TLS/连接/超时 | 新 Gateway 在异常边界保存类型链/errno，不保存可能含密钥的消息；L `test_aud_live_transport_failure_keeps_sanitized_type_chain`。不能恢复历史已丢诊断，不能据此声称原供应商问题已修复 |
| EP11-LIVE-016 | Inventory 容器 / 空列表被算完成 | 必需一份覆盖评估却返回0/2份，仍推进 Discovery | 保存原始响应及 partial，标记需修复；L `test_revision_inventory_cardinality_never_reports_completion`，合法1份+空 Discovery 为阳性对照 |
| EP11-LIVE-017 | CP 跨批次上下文 / C句柄无法定位证据 | 全局候选目录没有来源句柄和引文，无法按需原文核验另一批候选 | 目录携带真实 evidence_summary；L `test_revision_cross_batch_evidence_and_temporal_blockers_reach_model`；脚本响应穿过八阶段、CP分为两批，实际模型尚未进入该阶段 |
| EP11-LIVE-018 | Temporal 输入 / 缺阻断原因 | Skill要求审查程序原因却只提供数量 | 请求携带 blocking_reasons；同 LIVE-017 的八阶段脚本控制；不改变门禁权限 |
| EP11-LIVE-019 | 调用审计 / 旧配置与时间表示适配 | 初版 config 无stage_schemas；SQLite时间为ISO字符串，审计崩溃 | 从实际请求 item_schema 恢复且注明证据；保留账本时间；L `test_revision_pilot_audit_accepts_legacy_config_and_detects_changed_wire`；修改wire反事实触发完整性FAIL，审计不写账本 |
| EP11-LIVE-020 | 公开交付 / 逐病例选例依据硬编码 | 公开代码携带个体临床选例描述，公开整理又可能改写原冻结计划 | 选例依据来自私有输入；固定授权别名、顺序和预算；已有计划原字节恢复；L `test_aud_private_pilot_selection_never_guesses_or_expands_scope`（缺文件、错别名、缺依据三反例）及 `test_aud_private_selection_plan_resume_preserves_original_and_quarantine`（计划、真实入口隔离、变更拒绝；零模型派发） |

## 用户验收控制对应关系

1–2 单一行动/未枚举 → SEM-001；3 毒性/条件变化 → SEM-004；4 阴性证据 → SEM-004；5 BEFORE 未定 → SEM-005；6–7 组合/包含/重叠 → SEM-006；8 多 Track → SEM-009；9 多 Episode → SEM-007；10 未定成员 → SEM-007；11 跨 Episode → SEM-010；12 available/used → SEM-010；13 未知时间 → SEM-011；14 术后病理 → SEM-011；15 Skill 实际注入 → LIVE-001；16 中断不重发 → LIVE-003、008、011、014。

上述名称以测试收集清单为准；最终回执保存完整 nodeid、结果和执行代码 hash。早期合成失败（含错误的异常子类断言）保留为开发测试结果，不计作真实模型失败。真实运行尚无完整三例，因此不将未运行阶段的工程控制写成真实病例验证通过。
