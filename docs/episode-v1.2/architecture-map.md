# Episode Harness v1.2：接口与集成映射

分类：ENGINEERING。初始只读检查基线为 `2f089a504c0dea16bb78df95aeb72d433d6a35d4`，检查先于 schema 依赖集成。随后核验并消费 Kimi 冻结提交 `d58fa64ae133ef8fa4b4a9c88375586913c52e88`（[draft PR #7](https://github.com/LukaDD7/Pancreatic-Decision-Agent/pull/7)）。本文件同时列出基线事实与最终承接位置；不以旧实现定义研究目标。

## 实际执行链与职责

许可来源 → `SourceBinding` 逐字绑定 → Discovery 发现阶段 LLM 表述 → CP Normalization 模型判断 → 程序派生域、身份及研究 Scope → CP Adjudication 复核阶段 LLM 判断 → Episode Lifecycle 模型提议及程序核验 → 可选 Transition → 独立严格时间门禁 → 独立 Research Material Projection / 研究者审核队列。

仍使用 `registry.STAGES` 的八个槽。第三槽 `domain-projection` 执行 normalization；Scope 是确定性投影，不增加 Agent。v1.2 默认跳过 Transition 请求，并保存明确回执。Temporal 与 Material 各自从候选及来源证据构造输入。

| 主体 | 行为与对象 | 不授予的资格 |
| --- | --- | --- |
| Discovery LLM | 从本批许可原文发现事件/表述，给出引文、环境相关性及排除原因 | 研究纳入、独立 CP、Episode |
| Normalization LLM | 规范化临床问题、阶段、表述功能、单位组织及分类不确定性 | KEEP_CP、Action Space、Episode、Transition、时间资格 |
| 程序 | 验证许可引文，分配身份，查 Registry 父域，执行 Scope Profile | 临床正确性、严重性、语义真值 |
| CP Adjudication LLM | 独立评价机会存在性、触发、决策变量、Action Space、独立性；提议获取位置 | 医生 Reference、严格时间放行 |
| Lifecycle LLM / 程序 | 提议同一根治意图管理尝试的成员及边界 / 核验引用、前驱及冲突 | 不因关联把 context 升级成独立 CP |
| Temporal / Material | 定位时间与材料依据 / 独立执行严格门禁 | 未知时间不转为已知；研究者预览不等于医生释放 |

## 基线模型侧字段

以下类保留在 `semantic.py`；v1.1 字节冻结契约及默认版本继续可用。

| 模型对象 | 字段 |
| --- | --- |
| `Citation` | `source_handle`, `quote`, `occurrence` |
| `Trigger` | `trigger_type`, `description`, `signals`, `citations` |
| `DiscoveryStatement` | 必需 `citations`, `event_kind`, `scope`, `reason`；可选 `clinical_phase`, `decision_domain`, `decision_question`, `trigger`, `uncertainties`, `evidence_assertion` |
| `DomainProjection` | `event_handle`, `opportunity_type`, `cp_origin`, `clinical_phase`, `decision_domain`, `decision_question`, `rule_applications`, `preacquisition_basis_status`, `citations`, `reason`, `uncertainties` |
| `CPAdjudication` | `candidate_handle`, `semantic_disposition`, `opportunity_test`, `reason`；可选 `cp_origin`, `clinical_phase`, `decision_domain`, `decision_question`, `trigger`, `problem_track`, `evidence_change_status`, `management_change_status`, `related_candidate_handle`, `comparator_candidate_handle`, `citations`, `uncertainties` |
| `ModelCandidate` | `candidate_handle`, `opportunity_type`, `cp_origin`, `clinical_phase`, `decision_domain`, `decision_question`, `problem_track`, `trigger`, `evidence_summary`, `semantic_disposition`, `opportunity_test`, `adjudication_reason`, `related_candidate_handle`, `comparator_candidate_handle`, `candidate_relationships`, `uncertainties`, `rule_applications` |
| `LifecycleProposal` | `candidate_handle`, `semantic_disposition`, `previous_boundary_handle`, `problem_tracks`, `candidate_relationships`, `boundary_basis`, `citations`, `reason`, `uncertainties` |
| `TrackProposal` | `track_handle`, `description`, `candidate_handles`, `status`, `citations`, `reason` |
| `RelationJudgment` | `from_handle`, `to_handle`, `relation_type`, `semantic_status`, `ordering_status`, `dependency_status`, `track_basis`, `track_explanation`, `track_citations`, `citations`, `ordering_citations`, `dependency_citations`, `reason`, `uncertainties` |
| 其余阶段 | Inventory：`observation`, `coverage_limits`, `recommended_queries`；Temporal：`candidate_handle`, `time_status`, `citations`, `reason`；Material：`candidate_handle`, `proposed_source_handles`, `masking_questions`, `reason` |

基线 `DomainProjection` 仅要求 `event_handle`；其余多为未知或空默认。基线 `DiscoveryStatement.scope` 缺乏环境相关性与研究纳入的明确区分。模型可查看许可来源工具和未核实的文书时钟提示；文书日期不构成临床可用时间证明。

## DomainProjection → CP Normalization 精确映射

新契约的权威来源为 `configs/pdac_cp_normalization/v0.1/cp_normalization_output.schema.json`；目录名保留 `v0.1`，包版本为 **0.1.1**。枚举及 DQ01–DQ14 定义只从该包读取，不在运行代码复制分类表。

| 新字段 | 基线对应项 | v1.2 处理及消费者 |
| --- | --- | --- |
| `candidate_handle` | `event_handle` | 模型回传程序供应的发现父项句柄；程序分配内部子候选身份 |
| `candidate_role` | 无 | 规范化的临床表述功能分类；不同于 CP disposition 和研究 Scope role |
| `unitization_recommendation` | 同事件多个 DomainProjection | ONE / SPLIT / 支持 / 重复 / 未定；次要 DQ 本身不自动生成子项 |
| `clinical_phase_id` | `clinical_phase` 自由文本 | 使用包的 PH Registry；不是时间证明 |
| `primary_question_id` | `decision_question` 自由文本 | DQ Registry / OTHER / UNCLASSIFIABLE；不猜测迁移旧字符串 |
| `secondary_question_ids` | 无 | 保存次要问题，验证去重及主次不重复 |
| `pathway_relevance` | `scope` / `reason` 部分语义 | PDAC 根治路径关系；不是当前研究纳入或 Episode 归属 |
| `evidence_refs` | `citations` | 候选专属逐字引文目录；来源、版本及父引文字符区间由程序核验 |
| `rationale_codes` | `reason` / `rule_applications` 部分语义 | 使用包定义的代码；旧规则 ID 不冒充新代码 |
| `classification_certainty` | `uncertainties` 部分语义 | CLEAR / AMBIGUOUS / INSUFFICIENT_EVIDENCE；独立于时间资格 |
| `other_question_label`, `other_question_definition` | 无 | OTHER 条件必需信息，不能据此扩展 taxonomy |
| `uncertainty_code` | UNKNOWN / `uncertainties` 部分语义 | UNCLASSIFIABLE 条件必需信息；保留合法未知 |
| `brief_rationale` | `reason` | 包允许的简短解释 |
| `split_proposal.components` | 无明确子项契约 | 2–4 个不同标准 DQ，各有 `primary_question_id` 和 `evidence_refs`；问题集合及证据并集严格对应父项 |

没有无损一对一映射的字段：`opportunity_type`、`cp_origin`、`preacquisition_basis_status`。v1.2 不从 DQ/PH/role 推导它们；`CPAdjudicationV12` 独立承接这些判断。其 schema 删除可改写的自由文本 `clinical_phase` / `decision_domain`，保留 CP 自由文本问题说明及省略/明确未定/明确修订的差别。采集前 CP 仍需支持依据、精确引文、决策边界及获取边界；未知获取位置阻断严格预览。

| keep / hide / derive / merge / remove | 实现决定 |
| --- | --- |
| Keep | 既有语义职责、来源绑定、局部修复、预算、账本、隔离、严格时间门禁、v1.1 历史产物 |
| Hide | 模型不接收患者身份、内部路径、hash、存储身份、预算与持久化结构；Live 使用 S/E/C 及候选专属引文句柄 |
| Derive | `domain_id` 从问题 Registry 派生；内部身份、来源版本、包/配置/提示 hash、Scope 用途由程序分配 |
| Merge | 在原 Domain 槽执行 normalization；只有 Scope Profile 是研究用途的运行权威，Registry 中的默认研究角色不注入模型 |
| Remove | v1.2 的强制 Transition 请求及时间/材料输入对 Transition 字典的依赖；不删除历史实现或来源记录 |

## 已查明问题及运行位置

| 稳定编号 | 基线证据与根因层 | 最小修复及验证入口 |
| --- | --- | --- |
| EP12-MAP-001 | `project_opportunities` 在 `scope=NO` 跳过环境投影；旧字段/Skill 未区分研究 context。原始来源和发现事件本来已保留 | v1.2 Discovery Skill 明确环境 scope；`environment_exclusions` 保存原因及原始记录。`test_environment_exclusion_audited_raw_record_preserved` |
| EP12-MAP-002 | 无独立 Scope Profile 或 `candidate_role`；不能把 CP OUT_OF_SCOPE 当研究用途 | `NormalizationRegistry.scope` 复用冻结 resolver；`test_scope_is_non_destructive_and_candidate_role_matters` 固定 CP/Lifecycle 判断后改变 Scope，成员不变 |
| EP12-MAP-003 | 合成复现：`event.anchors + proposal.citations` 使两个子项均带父整段引文。分开两个 Discovery 父项的反事实不出现扩张 | `NormalizationEvidence` 与 `normalize_candidates` 分开父溯源和子证据。`test_split_scoped_evidence_and_stable_identity_under_reordering`、`test_parent_specific_evidence_and_current_request_entitlement` |
| EP12-MAP-004 | 合成复现：CONTEXT_ONLY + KEEP_CP 的 Lifecycle 提议仅保留后者为独立成员；前者仅 PROPOSED_ONLY。两项均 KEEP 的对照可保留两个成员 | 在既有 Episode 增加 `context_candidate_handles` / `episode_context_associations`，不改变独立 CP 门禁。`test_episode_multi_domain_context_and_no_transition_or_track_dependency` |
| EP12-MAP-005 | Live 默认遍历全部下游阶段，Transition 为强制请求；基线 Episode 本身没有 Transition 准入门槛 | v1.2 默认 optional skip；`test_live_wire_contract_seven_requests_and_optional_transition` |
| EP12-MAP-006 | Temporal / Material 输入曾指向 Transition 候选字典，属于接口耦合 | 分别从共同候选语义与证据构造；上项 wire 测试检查两个阶段实际请求 |

基线已经允许同 Episode 跨域、多个 Track、未知边界及无 Transition 的候选保留；本次保护这些行为，不宣称新发明。Lifecycle 仍需原文支持同一根治意图管理尝试；不要求共享 DQ、Domain、Problem Track、比较对象或 Transition。缺少临床边界依据保留 `unresolved_boundaries`。Transition 自己的比较资格只作用于研究转换分析。

## 文件承接及验证范围

- `normalization.py`：包校验器薄适配、v1.2 Runtime 派生类、候选级引文、身份及 Scope。
- `registry.py`：版本化 Skill 目录、规范化参考和实际提示；`semantic.py` / `runtime.py` 保留 v1.1 定义，通过最小派生承接 v1.2。
- `pipeline.py`：版本路由、父项定向修订、规范化适配、独立 CP、context 关联、可选 Transition、时间/材料输入与审计。
- `live.py`：实际 wire schema、短句柄回译、候选专属引文工具、局部修复、持久化回放及 synthetic-only 限制。
- `sequential/persistence.py`：既有来源构建契约前缀增加 `EPISODE12_`；其余患者、来源、模型、用途、版本及正式释放限制继续执行。
- `run_episode_protocol.py`、`audit_episode_live.py`、`check_episode_protocol.py`、v1.2 schema 生成器：离线入口、实际注入/调用审计、回归与新版本快照。

具体执行证据、全部必需用例映射、迁移/回滚、残余限制见 [MIGRATION.md](MIGRATION.md)。本次测试仅说明工程契约与反例行为；未执行患者重跑，未验证模型临床分类能力。
