# PDAC Decision Episode Construction Protocol v1.1

协议标识：`PDAC_DECISION_EPISODE_PROTOCOL_v1.1`。Schema：`1.1.0`（本轮未发布草稿，以内容 hash 区分迭代）。Rule Registry：`1.1.0`。CP Skill：`1.1.2`，其余七阶段 Skill：`1.1.1`。本修订保留 v1.0 文档、源码导入提交及历史产物；不重新解释冻结运行。

本文件是 **ENGINEERING 的开发操作契约**。模型对临床事件、机会、归属及关系的判断为 **AGENT_PROVISIONAL**。医生按冻结方案独立填写的 Q2 可接受动作集合等才可能构成 **INDEPENDENT_CLINICAL Reference**；本轮没有生成该 Reference，没有授予研究资格、医生任务或严格历史回放许可。实现状态及真实运行的未完成部分见本轮[实施与验收报告](PDAC_EPISODE_V11_IMPLEMENTATION_REVIEW_20261204.md)。

## 1. 研究范围与对象

研究关注 PDAC 患者根治性切除路径中的推进、暂缓、补证据及不推进判断。实际手术、最终可切除或 P1 自动 PASS 均不是本路径的先决条件。原文未提及、临床阴性、无法判断、程序未识别、来源未找到及已计划未取得分别保留。提取或绑定错误不能归为患者资料质量差。

保留 Patient Case → GoalCourse → Episode → Problem Track → CP → Transition。该顺序表达对象的研究语义，不要求每位患者经历唯一阶段序列，不新建无消费者的图层。

| 对象 | 本协议定义 | 下游消费者 |
| --- | --- | --- |
| Patient Case | 同一脱敏别名下获准、可回溯的来源及交付覆盖 | 来源绑定、病例级预算和审计 |
| GoalCourse | 根治性切除路径这一管理目标的组织容器 | 同患者不同管理尝试的关联；容器存在不证明目标已临床激活 |
| Episode | 有原文边界依据的连续管理尝试，允许多次尝试和未定边界 | 成员组织、问题轨道与关系核验 |
| Problem Track | Agent 明确提议的持续管理问题身份 | Episode 内的同问题比较或有依据的跨问题依赖 |
| CP 候选 | 需要临床判断的独立机会候选，含合法未知状态 | 独立评价材料的研究者审核队列 |
| Relation / Transition | 证据、判断、支持、包含、重复等关系；满足本研究转换条件者单独标记 | 纵向审计、后续独立资格审定 |

开发导航、Episode membership、研究 comparator/transition 语义不同。时间邻近、同一目标、同一问题域或相同文字不自动证明临床事件相同、同轨道或存在状态承接。

## 2. CP 的五个独立判断

| 维度 | 模型字段 | 含义及合法未定 |
| --- | --- | --- |
| Opportunity Existence | `opportunity_test.opportunity_existence` | EXISTS / ABSENT / UNKNOWN / REVIEW_REQUIRED；是否存在独立判断机会 |
| Trigger | `trigger`、`trigger_status` | 为什么该时点需要判断；允许不确定或无支持，不由关键词自动裁决 |
| Decision Variable | `opportunity_test.decision_variable` | 临床团队当前真正需要决定什么；可为空并待核 |
| Action Space | `action_space_status`、`reasonable_actions` | Agent 当前识别的行动及条件、枚举不全和未知；不是医生 Q2 |
| Distinctness | `opportunity_test.distinctness` | NEW / SAME / DUPLICATE / CONTAINS / OVERLAPS / UNKNOWN；与其他候选的语义关系 |

行动空间状态为 `SINGLE_IDENTIFIED`、`MULTIPLE_IDENTIFIED`、`CONDITIONAL`、`NOT_YET_ENUMERATED`、`UNKNOWN`、`NOT_APPLICABLE`。不设置 `reasonable_actions >= 2`，不强制 MULTIPLE/CONDITIONAL 或 NEW。只识别一个合理行动、尚未枚举、条件性行动均可由 Agent 提议保留为 CP。CONTAINS、OVERLAPS、SAME 与 DUPLICATE 分别保存；组合管理问题及子决策可以同时具有评价价值。

新证据不是 CP 必要条件。NAT 毒性、身体条件、患者意愿、计划性复评、暂停后恢复，以及无新影像的临床管理判断均可产生机会。正常/阴性证据不因结果阴性被排除。BEFORE_ACQUISITION 需要前置原文、患者状态或里程碑依据；后来的报告不能反向证明获取前存在机会。依据不足保留 `UNANCHORED_OPPORTUNITY_CANDIDATE`，不补造触发或时间。

`semantic_disposition` 为 KEEP_CP / ATTACH_SUPPORT / CONTEXT_ONLY / DUPLICATE_OF / OUT_OF_SCOPE / UNRESOLVED。模型必须解释提议；程序核验结构、引用及依赖一致性，不由 Pydantic 结合行动数量判断临床意义。未知问题、阶段或行动不会删除原始候选。结构或来源失败保存原响应、失败条目及局部修订轨迹，不获得下游执行资格。

CP 不要求重填已有的来源分类、阶段、问题域、问题或触发；这些字段仅作为可选修订。省略表示沿用现有候选，明确 UNKNOWN、UNRESOLVED 或允许的 null 表示 Agent 提议改为未定，明确的新值表示修订。Binding、局部修复、持久化及序列化均保留字段是否出现的信息，不能用默认值清空上阶段语义。新引文继续逐字绑定；已有合法来源无需为形式重复引用。

## 3. Discovery 与规则参考

Discovery 从获准原始正文提议临床事件和管理表述，给出逐字连续引文及不确定性。类型包括实际决策、管理意图、条件计划、执行、复评、重复表述、证据、毒性、身体状态、意愿及临床障碍；允许 UNKNOWN。scope=NO/UNCERTAIN 及原因仍保存。

Discovery 不承担最终 Episode/Track/Comparator/CP 独立性/Transition。`clinical_phase`、`decision_domain`、`decision_question` 仅为可选语义提示；默认 UNKNOWN/空合法。患者阶段不由单一术后关键词确定。

唯一活动规则参考为 `configs/pdac_decision_episode_rules.v1.1.json`。NCCN Pancreatic Adenocarcinoma v4.2026（2026-09-11）本地授权原文 hash：`b1a6cdd172e62b569c5e6268a0a0db33d0f387fc86ca1a37e34897c5d97f8fb9`，加载时核验。NAT 共识标题、版本和原文继续 **MISSING**；不能声称已纳入。

Registry 是版本化临床知识及研究定义参考。signals/reference_conditions 为 Agent 解释提示，不运行精确命中准入过滤器。Agent 可提议适用、部分适用、多规则、不确定或无法归类。未命中或引用未知规则不否定有原文的候选。Python 不维护第二套临床关键词。规则来源和版本、原文绑定、执行权限由程序负责，规则适用的临床语义由 Agent 提出。

同一上下文的重复投影可共用候选身份，但须完整合并每份规则适用解释、语义未定及迁移来源，并传给 CP 阶段；不能只保留多个规则 ID 而丢掉第二份解释。

## 4. 八阶段执行契约

真实入口：`python -m scripts.cohort_construction.p2_checkpoint_harness.run_episode_live`。`run_episode_protocol` 保留为离线承接/历史工具，不是本轮真实运行替代品。

| 阶段 | 输入与 Agent 职责 | 输出 | 工具、失败处理与消费者 |
| --- | --- | --- | --- |
| Source Inventory | 交付数量/正文覆盖/未经核实的来源类别；提出覆盖问题和检索建议 | `SourceInventoryAssessment` | 分页目录、读原文、检索；不是来源可用性审定；消费于研究者覆盖审计 |
| Discovery | 当前批次原始正文页；提议事件及精确原文 | `DiscoveryStatement` | 每批实际模型调用，引用失败局部修复；绑定后事件送 Domain Projection |
| Domain Projection | 事件摘要/引文及 Registry；提议具体问题、机会类型和规则适用 | `DomainProjection` | 原文按需检索；规则未定保留；不同问题或不同上下文不以字符串合并；送 CP Adjudication |
| CP Adjudication | 候选摘要/引文、全病例候选目录、Registry | `CPAdjudication` | 分开回答五个维度；原文按需查；局部目标修复；送 Lifecycle、关系和材料审计 |
| Episode Lifecycle | 候选与临床事件摘要、原文边界 | `LifecycleProposal`、`TrackProposal` | 显式边界和成员提议；冲突先核验；未知保存；送 Episode/Track 状态和 Transition |
| Transition | 候选、实际 Episode associations、Track 提议、比较候选导航 | `RelationJudgment` | 按需原文；保留未知/不支持关系，核验两端及依赖；送纵向研究者审核 |
| Temporal Eligibility | 候选摘要/引文、未核实的文书时钟和严格门禁预览 | `TemporalAssessment` | 模型只能提议时间问题及依据；程序核验独立来源时间，不以模型文字授予时间资格 |
| Research Material Projection | 同上及来源工具；提议所需来源、遮蔽和缺口 | `MaterialProposal` | 绑定来源/候选；送 `RESEARCHER_MATERIAL_REVIEW_QUEUE_NOT_DOCTOR_RELEASE`，不是医生释放 |

后续阶段只接收任务所需摘要/引文及合法检索工具；Discovery 当前页不是全患者全文。目录中存在来源、来源进入请求、模型注意到来源、临床团队使用证据是不同层级，不相互替代。

每个有对象的阶段由现有 Agent/Harness 实际请求模型；无对象跳过必须给出具体原因。外部异常中断后下游标为 NOT_RUN，不伪装为空对象跳过。21 个原始文书批次不是21个 CP。

Source Inventory 必须返回一份覆盖评估，0份或多份属于可修复的结构错误，保存 partial 后不计阶段完成；该容器约束与临床事件数量无关。CP 的跨批次目录携带每个候选的来源句柄与原文引文，允许定位其他批次的证据。Temporal 阶段接收程序的具体阻断原因，其解释不改变门禁权限。

## 5. Model-facing / Runtime / Binding

| 边界 | 内容与职责 |
| --- | --- |
| Model-facing | 临床问题、原文和来源/候选的短句柄、必要关系/不确定性；模型不填写文件路径、hash、数据库 ID、授权或预算对象 |
| Runtime | 患者/来源/版本/内部身份、正文 hash、运行/config/Schema/Skill/Registry 版本、授权、调用账、预算、持久化、覆盖和修订回执 |
| Binding | 唯一来源及逐字引文解析，绑定患者、版本、hash 和 Unicode codepoint 半开区间；重复引文要求 occurrence，模糊时不自动选取 |

复用 `semantic.py` / `runtime.py` / `binding.py` 和现有 Harness 边界，不建立第二个模型客户端、第二份凭据或独立数据库真值。`live.py` 仅适配既有 Agent、工具和 Gateway。

原模型消息内容与原请求独立只读保存。`RecordedResponse(origin=LIVE_MODEL, representation=ADAPTER_NORMALIZED_STAGE_ITEMS)` 是适配后条目，`source_calls` 指向实际请求/结果及各自 hash；不能把标准化数组称为完整原响应。供应商 HTTP 原始字节未保存时不得声称保存过。

局部修复只针对拒绝条目；已绑定合法同级结果不重生成。关系修复不得更换两端/关系类型；Domain 修复保留同事件其他问题。未知关联目标仅阻断相应关系，不抹去合法 CP。

## 6. Lifecycle、成员与 Track

Agent 可提议 START / CONTINUE / CLOSE / CENSOR / REOPEN / UNKNOWN。程序保存提议操作、边界原文及 OPEN/CLOSED/CENSORED 等执行状态；不以首末 CP 时间构造临床起止。

`proposed_associations` 与 `member_candidate_handles` 分开。UNRESOLVED 可保存 proposed association；OUT_OF_SCOPE 不成为保留成员。只有来源绑定通过且 Agent 提议 KEEP_CP 的候选可被接纳为暂定成员。DUPLICATE_OF 必须沿完整 lineage 解析至明确 canonical KEEP_CP，循环、缺失、被阻断链条不放行。

程序先检查跨尝试成员冲突，再修改 Episode 状态。Episode 成员相同不等于 Track 相同。Track 身份在同一 Episode 内由 Agent 的 `track_handle` 明确提议，跨边界行累积其成员与依据；描述字符串相同不替代语义同一性。未知 Track 不强行连接。缺少研究转换不证明 Episode 已终止。

## 7. 关系及 Transition

Evidence Relation（如 AVAILABLE/USED）、Decision Relation（如 REASSESSMENT/CHANGE/REFINES）及 SUPPORT/CONTAINS/OVERLAPS/DUPLICATE 分别保存。Evidence available 不等于 evidence used。

研究转换候选至少要求两端为来源可评价的 KEEP_CP、同一实际 Episode、同一 Agent 明确支持的 Track，或有独立引文/论证的跨问题依赖，以及关系语义和顺序依据。相同 management_goal、日期邻近或问题字符串相同均不充分。显式 DIFFERENT_TRACK/未知依据不被程序的导航建议覆盖。这里的“支持”仍是 Agent 暂定，不能称医生确认。

跨 Episode 关系可保留为辅助轨迹；不成为同 Episode Transition。语义不确定或机械条件不满足的原关系、理由及回执保留。`CANDIDATE_SUPPORTED` 不等于正式研究资格；独立资格仍为 NOT_GRANTED。

## 8. 回顾性重建与严格时点评价

本轮模型用于回顾性病程重建，可按许可检索完整病程，不能声称模型未看未来信息。每个 CP 的严格评价材料另行核验临床首次可用时间、决策界限及获取界限；文书记录/检查/报告时间不能自动当作临床可用时间。交付时钟均为 UNVERIFIED。

未知时间保留语义候选并阻断严格回放。术后病理不能回填术前 CP。未知证据使用、同日日期、来源存在或模型时间解释不能绕过时间门禁。提取/导出差异只标具体对象和版本，不用患者级冲突否决值。

医生包/HTML 的未来消费者仍遵循 `docs/Checkpoint-Episode-术语-事件接口与HTML盲评应用-20261028.md`：只携带分配许可原文，不含隐藏被遮内容或未来资料；响应绑定 Checkpoint、资料包版本、表单版本和内容 hash。Q2 不受模型 reasonable_actions 限制。当前未实现或释放正式医生包，本接口只是研究者审核队列。

## 9. 真实调用、Skill 证据与恢复

现有 `model_api.load_boyu_settings` 解析当前项目配置，`UnifiedModelGateway` 负责唯一派发/授权/持久化，`OpenAISDKAdapter` 不启用 SDK 重试；每病例共享 Harness Budget 和 TokenMeter，SQLite 跨 run/config 修订累计实际 HTTP attempts。真实 run 的许可来源于用户本轮开发授权，不构成 Layer 2 release。

每阶段记录 catalog 是否存在、实际注入内容/正文 hash、加载后实际请求、Schema/Registry/Skill 版本、输出符合格式/工具使用等可观察证据；不证明因果性 Skill 使用。本地读取 Skill 记为 content read，`loaded=false`。中断任务的请求/session 可证明注入，不能据此声称阶段完成。

上限：3例，供应商请求120次，报告 tokens 1,500,000；每例40次/500,000。发送前保守预留上下文与输出，任一上限触发即停止。供应商未返回费用或用量记 UNKNOWN，不以0填充。缓存回放与供应商派发延迟分别记录。

EXTERNAL_OUTCOME_UNKNOWN/IN_FLIGHT 不重发，同患者跨配置修订也不绕过。已完成请求按精确请求和原授权免费重放，已完成 Task 仅在输入/Schema/不可变来源相同且显式 donor 回执下复用；保留原 Skill 版本，不声称使用了新版 Skill。配置及代码契约变化生成新的运行身份，病例预算仍跨身份累计。

本轮 `pilot_plan_amendment_1.json` 将未知病例隔离，并在全局 envelope 中预留该例原有全部500,000 tokens；只允许其他原定独立病例在各自原上限内继续。它不核销未知用量，不扩大预算或授权重发。三例均未知时预留达到总上限，停止新增派发。恢复必须先获取可唯一关联的供应商/网络证据，不以“日志未见”断言请求未发送。

## 10. 验证与剩余研究定义

稳定问题及必需反例见[回归登记](PDAC_EPISODE_V11_REGRESSION_REGISTER_20261204.md)。工程测试验证契约和边界；真实模型结果验证实际执行链；临床正确性必须另由独立方案评价。候选数变化不表示准确率变化。

仍需研究负责人确定：CP 粒度与组合/子决策评价单位、Episode 激活/关闭的临床裁定标准、跨问题依赖的统计用途、完整行动集合的医生表单、NAT 共识来源、时点独立核验流程及遮蔽许可。本轮不以实现默认值冻结这些研究问题。
