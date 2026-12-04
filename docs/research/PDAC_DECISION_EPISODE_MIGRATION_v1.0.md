# PDAC Episode Construction v1.0：架构映射与迁移血缘

**[ENGINEERING]** 基线为工作树 `pdac/sequential-decision-agent` 的既有源码，开始时 HEAD 为 `ca6f5e8`。本轮仅新增包、入口、规则、Skill、Schema、测试和文档；未提交、未推送。既有 `AGENTS.md`、`.agents/`、Layer 2 entry 文档/脚本/测试等工作区改动不归入本轮实现。

审计基线是只读逐对象资料包：10 个旧容器、117 个 CP、71 个 Transition。资料包内 `implementation/current_reference` 是当前参考实现，不能据此声明恢复 r59/r60/r61 当时未提交源码。历史原始请求/输出及历史语义结论保留其原有来源等级。

## 1. 唯一新增执行路径

| 新阶段 | 实现 | 替代或保留的旧职责 |
| --- | --- | --- |
| Source Inventory | `runtime.SourceRecord`、`binding.SourceBinding` | 承接原文、版本和许可；旧 inventory/ledger 可作为历史输入，不能把报告时间自动当可用时间 |
| Discovery | `pipeline.bind_discovery()` + Discovery Skill | 旧 `stages/discovery.py` 的事件输出可显式适配；不让发现阶段创建 Episode/最终 CP/Comparator |
| Domain Projection | `pipeline.project_opportunities()` + RuleRegistry | 收敛旧 `candidate_checkpoints.py`、`management_trajectory.py`、`candidate_cp_organization.py` 中机会投影职责；旧逻辑保留供回归 |
| CP Adjudication | `pipeline.adjudicate()` + CP Skill | 四项机会测试承接语义裁定；不继承旧“新增证据是必要条件”或全局最近比较对象 |
| Episode Lifecycle Organization | `pipeline.organize_lifecycle()` + Episode Skill | 替代把单患者容器或 `same_management_process` 连通分量视为完整 Episode 的推论；旧 `episodes.py` / `case_organization.py` 不改 |
| Transition Construction | `pipeline.construct_relations()` + Transition Skill | 分离辅助关系与同问题纵向关系；旧 `stages/transitions.py` / `sequential/transitions.py` 保持历史行为 |
| Temporal Eligibility | `pipeline.temporal_material()` / `relation_temporal_status()` | 独立核验原文版本、许可、可用时间、获取前界限及关系自身引文；不以记录时钟代理 |
| Research Material Projection | `materials` 的研究者预览及 consumer_contract | 不直接写入医生 HTML/FHIR，不绕过既有 release_adapter 或正式 EpisodeHarness 资格检查 |

新入口是 `scripts/cohort_construction/p2_checkpoint_harness/run_episode_protocol.py`。不调用旧 `run_case.py._execute()`，不初始化真实 transport。旧 legacy/case/trajectory 路径及冻结产物不变。新路径的运行产物与旧 Harness/Layer 2 正式契约之间没有隐式转换。

## 2. 表征和实现职责

| 决策 | 保留/隐藏/派生/收敛 | 归属及理由 |
| --- | --- | --- |
| 原文、临床问题、触发、行动空间、不确定性 | 保留 | Model-facing Schema；Agent 必须理解这些临床语义 |
| source_handle / candidate_handle | 保留不透明句柄 | 支持语义指代；Agent 不生成内部 runtime ID |
| patient/source/checkpoint/episode ID、版本、hash、路径、许可 | 对模型隐藏 | Runtime Schema 保存，Binding 校验并解析 |
| 精确引文位置与重复出现次序 | 程序派生位置，Agent 明确引文/occurrence | 多义不默认第一处；Unicode codepoint 半开区间 |
| CP 来源类别、变化状态及独立性 | 分别保留 | 三种问题不由一个 evidence_delta 代理 |
| Problem Track | Agent 提议语义身份，程序派生 ID | 同域不自动同轨道；UNKNOWN 不建立比较对象 |
| Episode membership、开发导航、研究 Transition | 保留语义区别，不另建冗余权威图 | 新 membership 显式输出；辅助关系不授予纵向统计资格 |
| 临床规则和候选触发词汇 | 收敛到一个 Registry | Skill 加载同一版本；Python 只有通用谓词解释器 |
| 状态更新、身份合并、定向修订 | 下沉程序 | 精确副本可去重；临床同一性仍需语义裁定；全部来源和前身保留 |
| 独立资格与医生释放 | 保留既有研究隔离，当前关闭 | 类型/机械 PASS/Agent 支持均不足以授予资格 |

没有新增多 Agent 运行层、数据库服务或平行状态真值。四个 mandatory Skills 是四项语义工作契约；本轮只从本地响应承接。

## 3. 从原文到对象的实际血缘

1. 来源文件字节 → `SourceRecord` 中交付正文 hash、版本和授权；`input_manifest.json` 保存读取文件的前后字节 hash。
2. Discovery 原始录制文本 → `raw_response_journal` 的完整 `response_text`、字节 hash、origin/model/run/prompt 声明及解析状态。
3. 解析 Schema → Binding 对患者、版本、精确引文和出现次序的校验；局部失败进入 issues，原始响应保留。
4. 已绑定表述 + 有来源的目标上下文 + Registry → 投影候选，保留规则 ID、锚点、未定及未锚定状态。相同问题域并非机会合并依据。
5. CP 原始裁定 → 四项测试 → 程序更新语义字段、分配轨道身份、校验 Comparator。没有录制响应时为 `MISSING` / `UNRESOLVED`。
6. Episode / relation 原始裁定 → 生命周期/引用/关系契约 → 显式成员和独立三层状态。失败关系保留，节点不丢。
7. 核验过的来源可用时间 + CP 界限 → 时间预览。未知或未来证据阻断相应预览；不回填术前对象。

`replaces_response_sha256` / `target_handles` 构成修订血缘。程序不产生新的临床 reason 来填补缺失语义；拒绝条目保留 raw、code 和阶段。Skill 加载回执的 prompt hash 是精确构造 prompt 的 UTF-8 SHA256；输入/解析输出 hash 是规范 JSON hash，两个域明确区分。

历史导入响应的 `origin=HISTORICAL_IMPORT`，`run_id=OFFLINE-FIELD-ADAPTER-v1`。它是本轮显式字段适配的序列化日志，不能称为历史模型原始响应。历史模型的原始响应仍在旧资料包内；其文件 hash/路径和旧审计条目指针构成复核入口。

## 4. 逐对象迁移约定

| 旧对象 | 本轮操作 | 新对象可证明的内容 |
| --- | --- | --- |
| 10 个 `PDAC_CURATIVE_RESECTION_PATH` 容器 | `RETAIN_AS_GOAL_COURSE_REFERENCE` | 持续目标的历史索引；临床激活/结束边界仍待核 |
| 117 个旧 CP | `PRESERVE_LEGACY_CANDIDATE`，每个保留旧 ID、条目 hash、原状态、reason 指针及外层锚点 | 新协议待裁定种子；旧暂定 VALID 不自动变成 KEEP_CP |
| 71 个旧 Transition | `PRESERVE_NOT_REBUILT`，保留旧关系及两端 CP 引用 | 历史关系引用；无新同轨道语义、顺序和资格证明 |
| scope=NO / UNCERTAIN 表述 | 继续保留在 discovery 与原始来源 | 没成为 CP 不等于资料不存在或失去可查询性 |
| 3 条历史 Discovery 引文坐标问题 | 保存原条目指针/hash和导入 issue | 这些条目未成功进入已绑定表述；不能当作新的模型错误或患者资料不可用 |

`migration_lineage.json` 逐一映射旧 CP 到新 candidate/checkpoint ID。各病例 `legacy_transition_migration` 逐一保留旧关系引用；未生成虚假的新 relation ID。历史 `historical_status` 属于 **AGENT_PROVISIONAL**，与新对象 `independent_clinical=MISSING` 分开。

### 脱敏交付的两个 hash 域

资料包 README 声明对身份字符串作等 Unicode 长度脱敏。本轮以交付正文的 UTF-8 hash 绑定引文，同时保留历史上游声明 hash。9,658 个交付来源版本中有 93 个 hash 不同；不能把脱敏后的内容冒充已核验的上游原始字节。

旧 CP 的 248 个外层锚点均能按交付正文坐标/逐字引文绑定；其中 47 个锚点携带上游 hash，适配器先核对其属于声明的 hash 域，再绑定交付正文。原始锚点仍只读保留。上游原始字节核验状态是 `MISSING_NOT_RECONSTRUCTED`；这不是解除普通 SourceRecord hash 校验的例外。

## 5. 十例离线结果及解释

最终新目录为 `private/pdac_decision_episode_v1_offline_20261204_03`；报告和 JSON 记录实际回执。使用同一脱敏输入读取 32 个文件，前后字节 hash 核验单独保留。

已导入 1,164 条来源绑定表述，scope YES 598、NO 490、UNCERTAIN 76；415 个来源绑定管理候选及 117 个旧 CP 种子构成 532 个候选行。候选行可能描述相同机会，尚未通过新协议语义去重或 KEEP 裁定，不能作为独立临床机会数量。

本轮没有新协议语义模型响应；适配器只映射旧 `record_function`，不从动作名/关键词补造阶段、触发或轨道，因此特定临床规则命中为 0，全部候选 UNRESOLVED，新临床 Episode/关系/严格时间通过数为 0。这些数字表示相应输入/裁定 **MISSING**，不表示病例不存在这些临床机会，也不构成准确率比较。

## 6. 版本与恢复方式

所有源码和输出 hash 见最终验收清单。相同源字节、规则字节、Skill 字节、录制响应及时间输入应得到相同身份与内容 hash；合成回归验证这一契约，不宣称随机模型输出可逐字复现。

回到旧开发/回归路径只需继续使用原入口及原冻结目录；无需回写或反向迁移本轮产物。未来规则、Schema、临床定义或许可条件改变时发布新版本并写入全新输出目录。不能编辑本轮结果来假装它们已经依照新规则运行。
