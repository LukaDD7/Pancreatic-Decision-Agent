# PDAC Decision Episode Construction Protocol v1.0

版本：1.0.0。状态：本次实现及离线验收的固定操作定义；独立临床研究批准 **MISSING**。

**[ENGINEERING]** 本协议实现临床规则驱动的候选发现与组织，不建立临床真值、不授予研究资格。真实病例中的模型识别、语义裁定和生命周期提议均为 **AGENT_PROVISIONAL**。**INDEPENDENT_CLINICAL** 意见须来自另行授权、按冻结研究方案开展的独立评价；本轮没有该类新意见。

## 1. 对象及职责

| 对象 | 操作定义 | 所属字段与边界 |
| --- | --- | --- |
| Patient Case | 一位脱敏患者的获准来源及来源覆盖情况 | patient_id/alias、来源版本、许可、覆盖；不是最终纳入资格 |
| GoalCourse | 持续的根治性切除路径管理目标 | management_goal、旧容器引用；可以包括多个管理尝试，不能由存在旧容器证明目标已被临床激活 |
| Episode | 有临床激活/结束依据的连续管理尝试 | boundary_status、Start/Continue/Close/Censor/Reopen 原文、前一尝试、显式成员；不由连通分量或首末 CP 时间定义 |
| Problem Track | 同一持续决策问题的语义轨道 | decision_domain、问题描述、语义归属依据；同一 GoalCourse 或同域不足以证明同轨道 |
| Clinical Evidence | 某份原文所述观察或证据状态 | 阳性/阴性/无法判断/未提及/程序未识别分别保存；采样、检查、报告、记录及临床可用时间分别保存 |
| Checkpoint / Decision Opportunity | 有触发、有待定决策变量、有合理行动空间且具有独立性的候选评价机会 | clinical_phase、decision_domain、decision_question、trigger_type、action_space_status、evidence_change_status、management_change_status、Problem Track 归属；KEEP 仍是 Agent 暂定 |
| Transition | 满足同一问题纵向比较定义的两个 CP 之间的关系候选 | 语义类型、顺序/依赖依据、Comparator、机械回执、Agent 状态、独立资格分层 |

clinical_phase 描述该机会所处临床背景，不是患者唯一阶段标签。Evidence 保存证据自身状态；CP 保存相对比较对象的 evidence_change_status。Episode 保存目标边界；不能把上述字段全部塞入 CP。Problem Track 可保持 UNKNOWN，不以一个通用问题文本拼成“已确认同轨道”。

## 2. 临床依据与研究定义的区分

唯一机器规则源为 `configs/pdac_decision_episode_rules.v1.json`。所有阶段读取同一份字节内容，版本/hash 进入程序回执。Skill 只规定认知操作及边界，不另维护临床规则表；Python 只解释 registry 条件，不另写临床触发词表。

**[ENGINEERING]** 已读取本地授权 NCCN Pancreatic Adenocarcinoma v4.2026（2026-09-11），来源 SHA256 为 `b1a6cdd172e62b569c5e6268a0a0db33d0f387fc86ca1a37e34897c5d97f8fb9`。注册表按 PANC-1/1A、2/2A、3、4/4A、5、A、C、D、E、F 标注主题位置。仅记录研究用语义概括，不复制指南正文。初始分期、可切除性、治疗方案、NAT 及其后复评、手术适应性与优化是候选问题域，不是患者必须经过的顺序，也不规定唯一正确动作。

适用 PDAC NAT 共识的标题、版本、原文和章节目前 **MISSING**。注册表明确记录缺口；不得把 NCCN、既有程序标签或未核实引用冒充该共识。共识补充或临床操作定义改变须发布新规则版本，不能改写本轮冻结输入或历史结果。

Episode 生命周期、Decision Opportunity Test、Problem Track 和资格闸门是本研究操作定义，不声称由 NCCN 定义。疾病进展、患者条件或某一影像所见本身不由程序自动翻译成“根治目标终止”。

## 3. 唯一新路径

Source Inventory → Discovery → Domain Projection → CP Adjudication → Episode Lifecycle Organization → Transition Construction → Temporal Eligibility → Research Material Projection。

入口：`scripts/cohort_construction/p2_checkpoint_harness/run_episode_protocol.py`。入口仅接受本地录制语义响应或历史产物预投影，不构造模型客户端，不导入旧入口的真实 Transport。旧 `run_case.py`、legacy/case/trajectory 与 Layer 2 `sequential/transitions.py` 行为保留。`implementation/current_reference` 只是当前参考源码，不是恢复的 r59/r60/r61 历史未提交源码。

## 4. Discovery

Discovery 逐项提议有精确引文的候选表述，区分 MANAGEMENT_INTENT、ACTUAL_DECISION、CONDITIONAL_PLAN、REASSESSMENT、EXECUTION、REPEATED_STATEMENT、CLINICAL_STATUS_CHANGE、TREATMENT_RESPONSE_TOXICITY、DIAGNOSTIC_EVIDENCE、PATIENT_PREFERENCE、CLINICAL_BARRIER，允许 UNKNOWN。

Discovery 不生成 Episode、最终 CP、Comparator，不合并临床事件，不计算完整证据状态。scope=NO/UNCERTAIN 及其理由与来源保留并可查询。Source handle 对应一个确切患者/文书/版本，引用必须是同一原文连续非空字符；重复引文须显式 occurrence，不默认第一处。程序给绑定后的候选分配身份。

## 5. Domain Projection 与机会类型

程序解释 registry 的阶段、语义信号、表述类型和有来源临床上下文条件，产生高召回候选。规则命中是 ENGINEERING 的候选投影，不证明临床机会成立。程序可保留未命中规则的管理候选，标明 DOMAIN/QUESTION/TRACK 待核。

- **DOCUMENTED_MANAGEMENT**：记录中有临床团队作出管理判断的表述。执行、条件计划或意向不自动升级为已发生决定。
- **RESEARCH_OPPORTUNITY**：研究者可评价的机会候选，不冒充临床团队已作出决定。
- **BEFORE_ACQUISITION**：需要既往原文、当时患者状态或明确里程碑触发。后来报告只能提示缺口，不能证明获取前存在独立机会。没有前置依据的条目保存为 UNANCHORED_OPPORTUNITY_CANDIDATE，并阻断严格回放。
- **AFTER_EVIDENCE_ARRIVAL**：报告是 Evidence Event。须有未决问题、决策里程碑或适当临床阶段依据才投影机会。正常或阴性证据不因结果阴性而排除；无决策问题的报告仅保留为证据。
- **MANAGEMENT_REASSESSMENT**：新毒性、患者条件、意愿、暂停/恢复或计划性再评估均可触发，不要求新影像。程序不凭 action string、相邻时间或 evidence_delta 判定独立性。

旧 CP 只作为显式的 LEGACY_SEED 保留。缺少新协议的语义信号、问题轨道或裁定时标 MISSING/UNRESOLVED；不把旧 VALID 直接迁为 KEEP_CP。

## 6. Decision Opportunity Test

Agent 分别回答：Trigger（为何此时产生）、Decision Variable（决定什么）、Action Space（至少两种合理选择或有条件选择）、Distinctness（与其他候选是什么关系）。KEEP_CP 必须给出非空问题、来源支持的触发、行动空间、独立机会依据及 DOCUMENTED_MANAGEMENT/RESEARCH_OPPORTUNITY 的明确区分。

裁定为 KEEP_CP、ATTACH_SUPPORT、CONTEXT_ONLY、DUPLICATE_OF、OUT_OF_SCOPE、UNRESOLVED。无新增证据不能自动否定独立机会。evidence_change_status 与 management_change_status 分别保存，均允许 UNKNOWN/UNCHANGED/NOT_APPLICABLE。

严格重复只有在 Agent 明确指定重复对象及依据、通过绑定约束后才能合并身份；程序只自动合并相同锚点、相同语义内容的精确输入副本。多次记录、整体/子动作、CONTAINS、OVERLAPS 不因文本或动作相似而合并。全部原文、旧身份及 migration lineage 保留。冲突或不能唯一承接的裁定保留为未定，不由最后一行静默覆盖。

Comparator 检索限定同一已确定 Problem Track 和相同 Decision Domain。程序返回该轨道中可能的既往候选与时间不确定性，Agent 说明比较理由；程序不默认全局最近，也不从 UNKNOWN 轨道建立相同问题。

## 7. Episode 生命周期

| 操作 | 必要语义依据 | 程序承接 |
| --- | --- | --- |
| Start | 首次可靠原文激活根治性切除目标 | 创建尝试，边界标 SOURCE_BOUND_PROVISIONAL |
| Continue | 目标未明确终止下的 NAT、暂缓、调整、复评或优化 | 继续原尝试；不由治疗暂停关闭 |
| Close | 手术实施/探查已结束、明确放弃目标或其他有原文的明确终止条件 | 关闭当前尝试，保存终止原文和理由 |
| Censor | 资料/随访截止，不能证明目标结束 | 观测截尾；不写成临床终止 |
| Reopen | 前尝试明确终止后，有新的明确激活依据 | 同 GoalCourse 新建 Episode，保存 predecessor |
| Unknown | 缺少边界证据、归属/顺序不明确或矛盾 | UNKNOWN/REVIEW_REQUIRED，不用首末 CP 补齐 |

生命周期提议显式关联前一边界和成员。程序检查端点、顺序、状态操作合法性及原文绑定，不替 Agent 判断原文临床意义。无提议时不创建假临床 Episode；保存未分配候选及旧 GoalCourse 容器引用。Censor 后恢复观察并不等于临床 Reopen。边界表述的时间未知不删除边界提议，但严格时间资格待核。

## 8. 关系及 Transition

保留 SAME_OPPORTUNITY、SUPPORTS、REFINES、EVIDENCE_AVAILABLE_FOR、EVIDENCE_USED_BY、REASSESSMENT_OF、MANAGEMENT_CHANGE、DUPLICATE_OF、CONTAINS、OVERLAPS、NO_LINK、UNCERTAIN。

研究纵向 Transition 候选限于两个 KEEP_CP、同一已知 Problem Track/Decision Domain、有明确顺序依据、Agent 支持的 REASSESSMENT_OF/MANAGEMENT_CHANGE。新检验不是必要条件。无关系不强连，未定关系不删除节点。证据可用不证明临床团队使用；跨轨道依赖可保存为关系，不提升为同问题纵向 Transition。

每条关系分别保存 mechanical_receipt、agent_semantic_status、research_definition_status、temporal_status、independent_research_eligibility。机械 PASS、语义支持、严格时间满足仍不自动获得正式资格；本入口始终 NOT_GRANTED，doctor_release=false。

## 9. 模型接口、绑定与原始响应

模型只看到 source_handle/candidate_handle、原文、临床阶段/问题域/问题、触发、证据概述、候选语义关系、不确定性及裁定。程序保存 patient/source/checkpoint/episode IDs、版本、hash、路径、时间元数据、授权、迁移及验证回执。

Binding 为每条来源和引用绑定患者、版本、正文 hash 及 Unicode codepoint 半开区间。不跨患者解析；不拼接原文；多义时返回问题。Mandatory stage Skills 由入口实际读取，在调用/录制承接前加载；每阶段回执记录 version/hash/loaded 状态、registry hash、输入/输出 hash。Schema/版本错配阻断承接。原始录制响应、逐对象拒绝理由和显式定向修订均保留；程序不修补缺失的临床语义。

本轮支持录制响应的重放承接和历史预投影，**没有启用真实模型运行**。合成响应验证接口与程序不变量，不验证临床识别能力或准确率。

## 10. 时间资格及材料消费者

检查、取材、报告、创建、记录及临床首次可用时间独立保存；未知不升级、日期不补成精确时刻。严格回放需要带时区、经明确来源可用性核验的界限及证据可用性依据。缺失时间保留语义候选并阻断严格回放。术后病理不回填术前 CP。

研究者审计文件可保存全量 lineage；时间安全材料预览只投影该时点已许可、版本已核实可用的原文，不能携带未来文书、被遮内容、全文附件链接、隐藏脚本数据或全量研究者资源。来源未成为 CP 仍可在其允许时点访问。预览不创建医生任务，不授予独立资格。

医生专用 FHIR 包/HTML 的正式适配器须绑定 checkpoint、资料版本、form_version、content_hash、release_policy 和结构化响应 schema；冻结 Acceptable Mode Set/动作空间由研究方案定义。当前输出提供消费者契约及禁止正式释放的回执，不把研究者 JSON 直接发医生。旧 Mode A 一次暴露分配范围全部原文；A→B 锁不是按 CP 时间释放。正式冻结表单与遮蔽授权仍 MISSING。

## 11. 版本、验收与未解决问题

所有新输出写入全新目录；存在目录即拒绝覆盖。历史 10 容器/117 CP/71 Transition 保留 hash 及逐对象迁移记录，不把候选数量变化称为准确率改善。

合成回归 DEEP-T01–T15 及绑定、资格、Skill、时间隔离、确定性、禁止联网、局部错误与定向修订对照见 `tests/episode_construction/`。新旧架构映射与问题分类见 `PDAC_DECISION_EPISODE_MIGRATION_v1.0.md`。NAT 共识、独立临床操作定义认可、真实来源首次可用时间、历史新协议语义裁定和正式表单是独立缺口，不能由本轮程序验收替代。
