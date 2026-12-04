# PDAC Episode Construction v1.0：问题与验收边界

**[ENGINEERING]** 本清单区分研究定义、模型识别、程序实现和环境缺口。稳定问题编号用于本轮归因；函数报错中的 `DEEP-B/C/L/...` 是程序拒绝码，`DEEP-T01–T15` 是验收控制编号。二者不表示临床错误人数。

## 1. 仍需研究负责人确定的定义与来源

| 稳定编号 | 已观察事实与影响 | 状态及后续所需材料 |
| --- | --- | --- |
| DEEP-RES-001 | 本地已核对 NCCN v4.2026；适用 NAT 共识标题、版本、章节、原文未在本轮获确认 | **MISSING**；补充授权原文后形成新规则版本，不能声称当前临床依据完整 |
| DEEP-RES-002 | Episode 生命周期、Problem Track、四项机会测试是本研究操作定义，不是指南直接定义 | 实现已固定，独立临床认可 **MISSING**；本轮无正式资格 |
| DEEP-RES-003 | 暂停/恢复、切除意向终止、复发后重新激活和观察截尾须分别解释 | 程序支持其区别；具体临床判据及争议处置仍需研究方案认可 |
| DEEP-RES-004 | 同问题域不等于同一 Problem Track；轨道可跨阶段、域可在同一 Episode 内不同 | 当前采用 Agent 明确轨道 + 同域 Comparator，跨域依赖只保留辅助关系；临床粒度需独立评估 |
| DEEP-RES-005 | 旧 Mode A 在分配单位中一次暴露全部原文，A→B 锁不等于按 CP 时点释放 | 按时点表单、遮蔽政策、Acceptable Mode Set、FHIR/HTML正式释放方案 **MISSING**；新输出只是研究者预览 |
| DEEP-RES-006 | 资料中有报告/创建/检查时钟，未证明首次临床可用时间 | **MISSING**；未知时间阻断严格回放，不能由时间排序自动证明 |

上述问题不能仅靠调整 Prompt 或硬编码临床路径解决；候选数不能决定合理轨道或最终研究分母。

## 2. 模型识别与语义裁定的待验证事项

| 稳定编号 | 证据状态 | 归因与验收边界 |
| --- | --- | --- |
| DEEP-MOD-001 | 十例只导入旧 `record_function`；没有新协议 Discovery 响应 | **MISSING**；不能评价新分类召回率、准确率或阶段/触发识别能力 |
| DEEP-MOD-002 | 532 个候选尚无新四项机会测试；其中117是旧种子 | 全部保留 UNRESOLVED；合成 KEEP 只证明程序承接，不能作为真实病例临床结论 |
| DEEP-MOD-003 | 无新 Episode 边界或关系语义响应 | 0 个新 Episode/关系表示输入缺口，不表示患者没有连续管理尝试 |
| DEEP-MOD-004 | 历史 discovery/复核结果为旧版本 Agent 暂定；历史模型是否加载新 Skill 没有证据 | `NOT_ATTESTED_BY_OFFLINE_REPLAY`；本地 Skill loaded 回执不能追溯证明历史模型消费 |
| DEEP-MOD-005 | 构建接口可提供患者全部获准历史原文；录制响应是否受后续信息影响不能只靠引用列表证明 | 回顾性构建与临床按时点评价须分开；时间预览不为原响应颁发“未见未来信息”证明 |

本轮真实模型请求为 0。任何未来识别能力实验应另行授权，固定来源/接口/模型配置/预算并独立评价；本轮不创建该实验或医生任务。

## 3. 本轮发现并已用控制修正的程序契约

| 稳定编号 | 首次异常层 → 根因层 | 本轮最小修正 | 必需回归 |
| --- | --- | --- | --- |
| DEEP-ENG-001 | 获取前时间核验 → 时间证明依赖 | acquisition clock 也核验来源身份、许可和引用覆盖 | `test_acquisition_clock_proof_cannot_bypass_source_contract` |
| DEEP-ENG-002 | 真实时间可声称已核验 → 证明只含自由文本/来源 ID | 独立来源复核须提供 exact source/version anchors；错 hash/患者/版本/覆盖阻断 | `test_real_time_proof_checks_exact_source_version_anchor` 及 `test_real_verified_clock_requires_exact_proof_not_just_free_text` |
| DEEP-ENG-003 | 两端时间通过而关系使用未来引文 → 关系自身依赖未核验 | 逐条检查关系引文在目标界限前可用 | `test_relation_temporal_gate_checks_its_own_future_source` |
| DEEP-ENG-004 | 重复身份链越过失败中间节点 → 别名链只检查终点 | 中间节点机械失败或有环时不建立身份别名 | `test_duplicate_identity_cannot_cross_mechanically_blocked_intermediate` |
| DEEP-ENG-005 | 同域不同问题投影提前合并 → 身份键只反映组织维度 | 身份纳入问题、触发、来源和状态；整体/子动作保留 | `test_contextual_questions_in_same_domain_are_not_program_merged`、DEEP-T02 |
| DEEP-ENG-006 | 重复句柄/过期前身修订冲突 → 修订承接缺少局部约束 | 明确 target_handles 和当前前身；拒绝越界/重复/过期，保留日志 | `test_targeted_revision_rejects_duplicate_handles_and_stale_predecessor` 及 Discovery 修订控制 |
| DEEP-ENG-007 | 生命周期分支依赖数组顺序 → 状态机未显式处置同一前身多后继 | 分支保持 REVIEW_REQUIRED；不按排序决定临床顺序 | `test_branched_lifecycle_does_not_use_response_order` |
| DEEP-ENG-008 | 成员冲突可能先改变生命周期 → 校验晚于状态更新 | 成员冲突先检验后执行；输出显式 episode_membership | `test_conflicting_membership_cannot_close_new_attempt`、DEEP-T03 |
| DEEP-ENG-009 | 历史正文 hash 不一致 → 脱敏交付与上游原文字节域混用 | 显式保留双 hash 域，仍严格绑定交付正文；不重建上游字节 | `test_export_hash_domains_do_not_masquerade_as_original_bytes` |
| DEEP-ENG-010 | 汇总 dispositions 分母歧义 → 只统计117个旧种子却使用泛称 | 分列 legacy_seed / all_candidate 计数和 totals；报告明确532个候选行 | 十例 `offline_summary.json` 与逐例 counts 对照 |

这些是新离线实现的工程修正，不能作为模型能力改善或临床准确率提高的证据。原117 CP、71 Transition 未据此修复或重生成。

## 4. 历史输入及环境问题

| 稳定编号 | 事实 | 处理 |
| --- | --- | --- |
| DEEP-INPUT-001 | 3 条历史发现表述的坐标/精确引文绑定失败 | 保存 `import_issues.json` 的别名、旧事件标识、来源路径、条目 hash；原输入保留，未把失败条目计入成功绑定分母 |
| DEEP-INPUT-002 | 9,658 个交付来源版本中93个正文hash与上游声明值不同；248个 CP 外层锚点中47个属于上游hash域 | 交付正文坐标/引文均可核对；上游原始字节 **MISSING_NOT_RECONSTRUCTED**。不从该差异推断患者资料质量 |
| DEEP-ENV-001 | pytest 自动加载依赖及部分本地 `.pyc` / 依赖源码读取曾阻塞 | 关闭插件自动加载；测试进程绕过项目旧字节码，保持旧文件不变；扩大回归是否完成以最终回执为准，未完成不可记 PASS |

## 5. 必需的十五项合成控制

| 控制 | 所测情形与有效边界 |
| --- | --- |
| DEEP-T01 | 同一文书重复计划：精确输入副本可去重，不同原文出现保留来源 |
| DEEP-T02 | 组合计划及子动作：组成/重叠不当作严格重复 |
| DEEP-T03 | 一个 Episode 多问题域：成员可同属 Episode，域不自动合并 |
| DEEP-T04 | 新毒性无新影像：可经四项测试保留独立 CP |
| DEEP-T05 | 阴性/正常结果：有问题/里程碑时产生到达后候选，报告本身不自动成立 CP |
| DEEP-T06 | NAT 计划性复评：没有新增检查也可产生机会 |
| DEEP-T07 | 只有后续报告：BEFORE 保留未锚定并阻断严格回放 |
| DEEP-T08 | 既有临床疑点：可支持 BEFORE；后续结果不进入其时间材料 |
| DEEP-T09 | 治疗暂停后恢复：目标继续时 Episode 不关闭 |
| DEEP-T10 | 明确退出后重启：新激活形成有 predecessor 的新 Episode |
| DEEP-T11 | 手术计划不关闭；实施/探查完成的明确依据可关闭 |
| DEEP-T12 | 术后病理不能回填术前 CP |
| DEEP-T13 | 同一 GoalCourse 不同 Problem Track 不自动构成纵向 Transition |
| DEEP-T14 | 时间未知保留语义候选并阻断严格材料 |
| DEEP-T15 | 未定关系不删除两端节点 |

额外控制覆盖同轨道 Comparator、可用≠使用、无证据增量的复评关系、许可/患者/版本隔离、Skill 加载与版本错配、Schema 快照、确定性、覆盖拒绝及局部修订。实际测试数、退出码、环境版本、源码/Schema/Skill/规则 hash 见最终验收 JSON。

**[INDEPENDENT_CLINICAL] MISSING**：没有任何本轮对象或回执获得独立临床结论或正式研究资格。
