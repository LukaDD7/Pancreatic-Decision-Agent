# PDAC Episode Harness v1.2.1 定向修复

实施基线为 PR #8 的 `a5f0f66fffbbd1e385f2e8b4de0b60d5b566e08c`。变更位于 `pdac/episode-v12-finalization`，人工审查工作树的 HEAD 仍指向基线。旧契约、规则资产和已封存结果继续按原版本读取。

## 已修复的接口

| 问题 | 原实现 | 改动与离线验证 |
| --- | --- | --- |
| EP12-F01 来源语义 | Ingress 将 `channel` 写成 `source_type`，临床类型没有进入 Discovery | 保留 `source_channel`，独立脱敏 `clinical_source_type` 及上游明确标题。Discovery、查询工具与下游来源投影共享元数据。两个同正文同版本的合成来源在实际 Gateway 请求中呈现不同类型，精确引文和字符坐标一致。 |
| EP12-F02 发现单位 | Prompt 的事件定义不足，模型需要输出后续阶段负责的字段 | 1.2.1 Discovery Skill 定义 12 类临床命题功能及 YES、NO、UNCERTAIN。首次临床状态包含在 `CLINICAL_STATUS`。否定和无法判断可由命题直接表达。旧枚举和断言仍可在历史记录中读取。 |
| EP12-F03 标准化与拆分 | Split 子项沿用父项的临床分类 | 一个或多个 `units` 使用同一结构，每项独立分配临床角色、路径相关性、DQ 与证据。程序派生 Domain 和子项身份。相同 DQ 的不同引文保持独立，同 DQ 同证据的身份冲突进入局部修复。 |
| EP12-F04 研究用途 | DQ 默认值可能盖过未定的临床判断 | 临床角色未定、路径关联未定或矛盾、词表外及无法分类的单元保留 `REVIEW_REQUIRED`。证据支持和复述可以保留为 Context。研究用途沿用 v0.1.1 Profile，输出记录版本、内容 SHA 和 1.2.1 投影版本。环境记录保留。 |
| EP12-F05 任务复用 | 完成任务可以在 Skill 变化后作为新配置的结果复用 | 复用核对输入、Schema、有效 Prompt、Skill、来源范围和实际请求配置。测试保持输入与 Schema 相同，只改 Skill，验证拒绝复用、原任务字节一致且额外 Gateway 请求为零。 |
| EP12-F06 Pilot 入口 | v1.2 入口仅接收合成数据 | `run_episode_live --protocol 1.2` 使用病例和交付文件级的运行授权、原 Pilot 账本及同一执行锁。新产物写入独立授权目录。用离线适配器验证授权缺失、空账本和既有账本检查路径。 |
| EP12-BUDGET-001 预算 | 131,072 与 100,000 分别限制不同环节 | 预算由 `EpisodeBudget` 提供，v1.2 以有效单请求窗口派生预检，Gateway 在新派发前估算完整会话。离线验证包含工具 Schema 的超限请求被拦截，扩大请求窗口仍受病例累计请求数约束。 |

来源身份仍由病例、来源 ID、版本和正文哈希决定。引用核验继续要求许可来源中的精确连续文本，重复引文仍需消歧。通过核验可以将引文定位到获授权原文。模型实际关注或使用证据的程度仍待验证。Temporal Eligibility、Mask、严格回放与医生释放沿用现有授权检查。

## 当前模型接口

首个 Discovery 请求的 `system` 消息包含角色、Harness 目录及序列化工具定义。后面有两条 `user` 消息，分别为注入的新版 Discovery Skill 和任务 JSON。任务 JSON 包含本批原文区段、来源句柄、可用临床类型和标题、未核实时间线索，以及 `item_schema`。Discovery 的 `clinical_reference` 为 `null`。事件类型的操作性定义在 Skill 中，Schema 负责结构、枚举与基础字段语义。后续工具请求承接同一 Session 的助手工具调用和工具返回。不同 Discovery 批次各自创建 Session。

模型可分别用 `list_sources` 浏览许可来源目录、`read_source` 按字符位置补读单份来源、`search_sources` 精确检索许可正文。每个分页沿用来源句柄，命题可以引用多个来源。历史记录只有歧义字段 `source_type` 时，模型投影保留临床类型未知。

- Discovery 模型契约为 `statement`、`event_kind`、`scope`、`citations`、`reason`、`uncertainties`。临床阶段、Domain、决策问题、触发和结构化 `evidence_assertion` 已从活动契约移除。
- Normalization 单元必填 `primary_question_id`、`candidate_role`、`pathway_relevance`、`evidence_refs`。临床阶段选填。简短理由在未定时说明根据，OTHER 要求可辨认的问题名称和定义。活动契约移除 `secondary_question_ids`、`rationale_codes`、`classification_certainty`、`unitization_recommendation` 和 `split_proposal`。
- `candidate_role` 表示模型对临床表述功能的分类。`research_scope.role` 表示程序依据 Profile 派生的研究用途。NAT 具体治疗管理可形成独立临床管理机会，DQ07 在当前研究用途为 Context。DQ10、DQ12 单独计算研究用途。是否保留独立 CP 由 CP Adjudication 判断。
- `action_space_status` 和 `reasonable_actions` 仍由共享 `DecisionOpportunityTest` 和历史回放读取。1.2.1 Skill 要求省略这两项，后续模型投影省去旧默认值，`KEEP_CP` 无动作数量或完整性条件。离线实际请求测试验证模型省略两项时仍可保留有独立依据的 CP。医生 Q2 由独立方案处理。

### 对照产物

- [合成 Gateway Discovery request](synthetic-gateway-discovery-request.json) 是通过既有 Harness、Session 和 Gateway 构造并交给离线合成适配器的实际 `ModelRequest`。其中两份正文和版本相同的来源有不同临床类型，缺失类型的来源保持空值。
- [Discovery 输出](synthetic-discovery-output.json) 是同一合成任务的脚本化模型响应。
- [DQ07 + DQ12](synthetic-dq07-dq12.json) 分别表达 NAT 减量决策和终止根治意图。[DQ07 + DQ10](synthetic-dq07-dq10.json) 分别表达 NAT 毒性观察和暂缓切除的决定。两组均展示独立引文、标准化响应及程序派生的研究用途。
- [SCALE-01 本地汇总](scale-01-source-mapping.json) 核对 688 个来源版本和 192 种临床类型。全部 688 条保留类型、通道、版本、正文及正文哈希。清单没有明确标题。7 个 Discovery 批次与 688 个按需读取和 830 条搜索命中的元数据投影一致。汇总仅含计数。

## 预算参数及消费者

| 配置 | 默认值与单位 | 实际消费者 |
| --- | --- | --- |
| `provider_max_context_tokens` | 未声明，tokens | 构造 `EpisodeBudget` 时核对声明的供应商上限，绑定 Gateway 路由 profile 和模型。 |
| `effective_request_tokens` | 131,072 tokens | `LiveCase` 设置 Harness 配置和任务预检，`GatewayTransport.check_budget()` 核对已组装消息。240,000 可显式启用。 |
| 历史任务预检 | 100,000 输入 tokens | 仅 v1.1 的默认有效窗口仍沿用。v1.2 预检使用有效窗口减去输出预留和余量。 |
| `max_output_tokens` | 10,000 tokens | Gateway 实际请求上限、任务与派发的输入预算、病例累计派发预留。 |
| `headroom_tokens` | 2,000 tokens | 有效窗口内的估算余量。 |
| `discovery_batch_characters` | 60,000 序列化字符 | `SourceTools.batches()` 的 Discovery 初始分批目标。 |
| `source_page_characters` | 18,000 正文字符 | Discovery 中的单来源分页。 |
| `source_read_characters` | 6,000 正文字符 | `read_source` 的默认读取长度、参数上限与分页校验。 |
| `candidate_batch_characters` | 32,000 序列化字符 | `compact_chunks()` 对 Normalization 和 CP Adjudication 分批。 |
| `max_inline_tool_tokens` | 12,000 tokens | Harness 工具注册配置。LiveCase 关闭自动 spill，工具正文由各自分页限制。 |
| `case_token_cap` / `case_request_cap` | 500,000 tokens / 40 个供应商 HTTP 尝试 | 原账本按病例累计，含已有运行。未知用量病例按原 500,000 tokens 上限预留并隔离。 |
| `global_token_cap` / `global_request_cap` | 1,500,000 tokens / 120 个供应商 HTTP 尝试 | 同一账本的全局累计派发核验。 |

`agent.compaction=None` 时，Harness 的窗口配置不触发文本压缩。Gateway 派发估算覆盖系统提示、Skill、任务 Schema、工具定义和会话消息。估算与供应商 Tokenizer 仍可能有差异。DeepSeek 直连模型文档列出 1,048,576 tokens，当前 Boyu 路由的相同容量尚未核实，默认继续使用 131,072。240,000 配合已核实的 `provider_max_context_tokens`、`provider_profile` 和 `provider_model` 使用，病例累计上限独立设置。[DeepSeek 官方模型文档](https://api-docs.deepseek.com/api/list-models/)

## 回归与 Pilot 条件

| 离线范围 | PR #8 基线 | 1.2.1 |
| --- | --- | --- |
| `check_episode_protocol --scope all` | 1,174 通过，98 个子测试通过 | 1,184 通过，98 个子测试通过 |
| `check_episode_protocol --scope layer1` | 214 通过，41 个子测试通过 | 214 通过，41 个子测试通过 |

两版都在临时快照使用官方 HL7 R4 Schema，文件 SHA-256 为 `2230406893b4cf002a4ee1e5e2bbeca22ac5d2d4931b3e9ef7b9594bbc376a01`。测试禁用外部网络，记录的真实模型请求和网络阻断尝试均为零。实施中修正了合成病例 ID、证据句柄排序假设及审计对 1.2.1 的 Skill 名称识别。最终两项回归无失败。[HL7 R4 Schema 下载页](https://hl7.org/fhir/R4/downloads.html)

**工程入口已通过离线验收。原 Pilot 账本当前没有默认预算下的派发空间。** 本地只读核对显示 3 个病例各有一项外部结果未知，隔离预留合计 1,500,000 tokens，已经占满默认全局预算。原病例须先对账。其他获授权病例需要账本有余额，或由新的运行授权明确指定全局预算，并继续保留原隔离。启动时用原 Pilot 目录作 `--output`，并提供 `--pilot-authorization-file`。授权文件记录签发主体 `authorized_by`、Unix 秒有效期 `expires_at`、原 `ledger_path`、获授权病例及各自 `delivery_file_sha256` 和本地 `selection_basis`。非默认预算需在授权中记录完整 `EpisodeBudget` 配置的 canonical SHA-256（`budget_sha256`）。默认只生成计划，实际派发需 `--execute`。对已隔离病例，替换运行 ID 或授权目录也不能绕过原账本。正式研究纳入与严格时点回放仍依赖现有独立门禁。

真实病例上的发现召回率、输出截断频率和 Boyu 接口性能尚待 Pilot 验证。类型和标题使用既有标识检测流程，其覆盖能力沿用原流程。Lifecycle 等后续大请求超出有效窗口时仍停在现有预算门禁，自动重分批未纳入本轮。
