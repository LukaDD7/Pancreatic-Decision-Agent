# Episode Harness v1.1：实现、真实运行与未完成项

**三例端到端真实模型验收未达成：0/3。** 已修订研究契约并实现八阶段 Gateway 适配；真实运行仅完成一次 Source Inventory 和一个 Discovery 批次。其余真实阶段没有完成，不能用合成响应或旧 projection 补齐。本报告为可公开的汇总工程报告；逐病例临床选例依据、原始来源、请求响应和完整私有报告只在本地审阅包中保存。

分类：程序、测试、预算及来源绑定为 **ENGINEERING**；模型提议为 **AGENT_PROVISIONAL**；医生独立 Reference 为 **INDEPENDENT_CLINICAL，尚缺**。没有创建医生任务、授予正式研究资格、修改历史冻结对象或放行严格历史回放。

## 1. 基线与提交范围

原用户工作树的未提交修改保持原样；本轮使用独立工作树和开发分支。没有 reset、清理或替换 private，也没有用远端旧代码覆盖 ZIP。

| 层次 | 基线 / 内容 |
| --- | --- |
| 远端基线 | `b53cec9808c0e278bc73e1920f7d3b79de63ca3f`；推送准备时 HTTPS fetch 成功并核实 |
| 已有本地继承提交 | `ca6f5e8606520604df69fa683254dcf200094842`；此前 Layer 1 边界、回放与局部修复，须随祖先链一并同步 |
| ZIP 导入提交 | `6953545faa8aa5745ac5e92ee5a37876db9d878c`；导入核验过的 v1.0 implementation_snapshot，保留 AGENTS.md 第12节及原有章节 |
| 本轮修订 | v1.1 Protocol、Schema、Registry、八个 Skills、Live Harness、调用审计及回归；实际提交 SHA 以 Git 历史和交付回执为准，不能把695视为最终v1.1提交 |

ZIP SHA256：`e63d08dbcf3f5293b1b0ef5cf5a1c4a82030ec5d7d3e8b156e3942c8d35dce42`。相对远端、继承提交和 ZIP 导入提交的分层完整 Diff 均保存在私有交付中。此次公开同步包括代码、协议、合成测试和汇总报告；个体临床材料及 provider 凭据不属于推送内容。

## 2. 已实现的研究定义和代码

Protocol 为 `v1.1`，Schema / Registry 为 `1.1.0` 未发布草稿；CP Skill 为 `1.1.2`，其他七个 Skills 为 `1.1.1`。草稿迭代用实际内容 hash 区分，不能只凭版本号推定模型使用了最终内容。

| 需求 | 当前实现 | 验证界限 |
| --- | --- | --- |
| CP 语义 | Opportunity Existence、Trigger、Decision Variable、Action Space、Distinctness 分离；取消至少两个行动、固定MULTIPLE及固定NEW准入；允许单一行动、未枚举、毒性、患者状态变化和计划再评估 | 合成反例通过；真实病例未运行至CP |
| 候选保留 | 未定或缺少时间仍保留；CONTAINS / OVERLAPS 不自动等于 DUPLICATE；程序提议行动不作为医生Q2 Reference | 工程控制，不是临床真值 |
| Discovery / Registry | Discovery不强制填写最终Episode、Track或问题；Registry是单一版本化语义参考，未命中不排除原文候选；NCCN v4.2026来源hash核验 | 一个真实Discovery批次有输出；NAT共识原文仍MISSING |
| Lifecycle | proposed与retained membership分开；未定不升级、OUT_OF_SCOPE不纳为成员；明确canonical duplicate及lineage；先检查成员冲突再变更Episode状态 | 多Episode、多Track、冲突及边界反例；真实未运行 |
| Transition | 读取实际membership；正式关系要求同Episode、已确认Track或有论证的跨问题依赖，以及语义和顺序依据；跨Episode仅辅助 | 合成控制；时间相邻或同management_goal不够 |
| Agent接口 | Model-facing只给原文、短句柄、临床语义与必要反馈；Runtime保存身份、hash、授权、状态与预算；Binding核验患者、来源版本及逐字引文 | 不确定引用不自动选取；原响应和失败条目保留 |
| 阶段承接 | CP可选修订省略时继承已有语义；显式未知/null与新值分开；跨批次目录携带引文及来源；Temporal收到具体阻断原因 | 两条八阶段脚本响应链及定向反例；不是实际模型八阶段完成 |
| 真模型接入 | 复用既有 `agent.py`、`harness.py`、`session.py`、`skills.py`、`UnifiedModelGateway`、`model_api`及现有provider配置 | 没有平行LLM client、第二套凭据或RecordedResponse冒充真调用 |
| 恢复、预算、Skill | 已完成请求原样免费重放；局部修复只处理失败条目；病例共享账本预算；未知结局跨run/config隔离；实际注入内容hash和加载后请求可审计 | 完成过真实局部引文修复及隔离恢复；未知请求仍未核销 |

逐阶段输入、输出、职责、工具、失败处理和消费者见[Protocol v1.1](PDAC_DECISION_EPISODE_PROTOCOL_v1.1.md)；稳定问题及必需反例见[回归登记](PDAC_EPISODE_V11_REGRESSION_REGISTER_20261204.md)。实现入口见[包README](../../pancreatic_agent/episode_construction/README.md)。

## 3. 实际运行与预算

三例从获准的脱敏原始来源重新准备：合计2,384份来源、468,501正文字符、21个计划Discovery批次。交付manifest及既有去标识化入口均核验；幂等处理没有改写正文。逐例选例依据保存在私有输入和冻结计划中，公开代码不嵌入个体临床描述。旧532行projection、117个CP和71条Transition没有作为新版Discovery输入。

计划先于模型派发保存：最低预计42次阶段/批次请求，允许分块、工具和修复后总上限120次；预计每例120k–450k报告tokens。固定上限为3例、总120请求、1,500,000报告tokens，每例共享40请求、500,000报告tokens。没有自动扩张。

实际使用现有Boyu provider及 `deepseek-v4.1-flash`，thinking关闭，SDK重试0，Gateway `max_attempts=1`。

| 项目 | 实际结果 |
| --- | --- |
| Gateway记录的派发尝试 | 7次；4 SUCCESS，3 EXTERNAL_OUTCOME_UNKNOWN；无IN_FLIGHT |
| 已报告tokens | 输入72,969，输出4,689，合计77,658 |
| 未知请求用量 / 全部费用 | UNKNOWN；未知用量不能按0计，未得到供应商实际费用 |
| Gateway逐请求延迟 | 约1.28–27.18秒，包含本地派发和持久化；不是纯模型计算时间 |
| 真正完成的任务 | 一次Inventory、一个Discovery批次及该批次两条引文的局部修复 |
| Discovery部分结果 | 15条绑定的事件/管理表述；不是15个CP；完成任务完整呈现68份来源 |
| 下游真实执行 | Domain、CP、Lifecycle、Transition、Temporal、Material均未运行至完成，不能报告临床对象数为0 |
| 三例端到端 | 0/3；每例各有一条外部结局未知请求，全部隔离 |

全部7条实际请求的catalog、注入内容hash、加载后请求及session均可核验。可观察证据包括结构化输出及成功来源目录工具调用；这不证明Skill的因果效果。早期实际任务的Skill版本/内容保持原样，不能用本地最终Skill版本覆盖；未运行阶段没有实际Skill使用声明。

完整病程用于回顾性轨迹构建，不能声称模型没有看到未来；每个CP的严格材料仍须另行通过时间门禁。

## 4. 为什么没有完成，以及哪些确实尚未实现

**首先是执行结果未知，不是已证实的供应商宕机或模型能力失败。** 三条请求缺少足以证明供应商是否执行、是否计费的关联回执。既有Gateway当时只保留通用错误码，丢失了异常cause，无法从过去记录进一步定位网络、连接或provider根因。本轮补充了不含密钥/正文的异常类型链记录，但它只改善未来诊断，不能恢复过去证据或证明原故障已修复。

只读日志查询未取得核销证据：旧认证示例查询返回401，依当前认证方式的两次有界Bearer日志查询均超时；模型目录GET返回200。目录可访问不证明聊天推理恢复，也不能证明原请求未执行。没有因此新增试探性模型调用。

用户要求重试后，真实入口执行了 `--execute --resume`，31.81秒后退出码2，三例均为 `QUARANTINED_EXTERNAL_OUTCOME_UNKNOWN`。前后7条调用账本行hash一致，新增模型请求0。隔离病例在全局预算中各预留原500k额度，保守envelope共1.5m；这不是已知实际消耗。不得改run/config、新建输出目录或使用旧projection绕过。

**其次，有明确的工程未完成项，不能全部归因于外部阻断：**

- 未实现供应商结算/日志证据的自动核销导入、审核和解除隔离流程。当前实现到持久化、恢复已完成请求、拒绝重发未知请求为止；缺少能够安全恢复这三例的完整操作闭环。
- 八阶段代码有合成执行证据，但Domain及后续阶段没有真实患者输出。真实模型格式、语义质量、下游承接和总预算是否足够均未完成验证。
- Research Material Projection当前只生成研究者审核队列；新Pipeline到最终医生FHIR包及HTML表单的集成尚未实现/冻结。既有Layer1 FHIR/HTML测试不证明新Pipeline已完成该接口。
- NAT共识原文仍缺失；仅使用已核实的NCCN v4.2026参考。该缺口本身不禁止当前试运行，但不能报告NAT共识已纳入。
- 独立临床Reference、关键时点证据及正式盲评表单仍待核实/冻结；它们不属于开发调用的逐请求人工审批条件，也不能据模型输出自动生成。

因此，“新版实现已同步”与“本轮目标已完成”必须区分。本轮三例真实端到端、临床质量审计及可比较的新旧CP/Transition差异仍未达成，不能以测试通过替代。

## 5. 回归及已知失败

离线回归禁用socket连接和插件自动加载，保存完整nodeid、逐项结果、环境及执行核心源码/Schema/Skill hash。合成响应不计真实模型调用。推送准备已完成三组回归，结果及执行核心文件hash同时保存在[公开工程回执](PDAC_EPISODE_V11_VALIDATION_20261204.json)。

| 范围 | 已完成结果 | 私有回执 |
| --- | --- | --- |
| Episode新旧控制 | 86通过，0失败 | `push_followup_1/tests_episode_push_1.json` |
| 全量相关测试 | 1,115通过，2失败；98子测试通过 | `push_followup_1/tests_full_push_1.json` |
| Layer1扩展回归 | 214通过，0失败；41子测试通过 | `push_followup_1/tests_layer1_push_1.json` |

全量两项失败为 `tests/sequential/test_cli.py::test_cli_precheck_and_durable_probe_are_offline_and_auditable` 和 `tests/sequential/test_contracts.py::test_generated_schemas_are_current_and_draft_202012`，均为冻结v2.1 Schema的 `STALE_GENERATED_CONTRACT`。验证环境Python3.11.15 / Pydantic2.13.4，而冻结生成物记录2.14.4。89份Schema差异仅为 `x-pydantic-version`，并影响pack hash；在内存中只替换该元数据后，两套各93份文件与冻结文件及b53 Git blobs逐字相同。这是定位反事实，不是实际兼容环境测试通过。未覆盖冻结文件，未隐藏失败。

旧环境的依赖缺失、文件读取等待和中断回执均保留；只有完成的执行才计入结果。旧FHIR测试资源来自已跟踪R4 Schema的原字节副本。P1代码、规则及来源核对未修改。全部工程回归不能证明临床准确率、医生Q2或真实三例完成。

## 6. 历史对照、交付与后续

历史对象只读封存，没有原位迁移。旧协议覆盖10例，新结果只有一个不完整Discovery批次，尚无可比较的新CP/Transition；不能计算迁移率、漏检率或准确率变化，也不能把15条表述与117个旧CP相减。

私有审阅包保存原始来源、请求/模型消息内容、prompt与response hash、run/model/provider、usage/latency/errors、session、调用账本备份、逐例中断报告、未完成阶段、Skill证据、历史hash及分层Diff。HTTP原始字节未保存的缺口如实记录；费用UNKNOWN。旧审阅包保持不变，公开整理后的Diff、回归和Git推送回执单独追加。

后续必须先取得三条未知请求的可关联核销证据并补齐核销/解除隔离流程，再按原预算判断可否继续；不能把换身份重发作为恢复。研究负责人仍需确定CP粒度、组合/子决策评价单位、Episode临床边界、跨问题依赖用途、NAT来源、时间证据及医生FHIR/HTML冻结接口。没有自动创建后续审核任务。
