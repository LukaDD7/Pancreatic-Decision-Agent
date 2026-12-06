# Episode Harness 模型调用与预算审计

审计基线为 `86a32b9`，正文记录 `f64df0e` 的预算整改。追踪范围包括单病例构建、V6 CP Construction、证据可见性、VS Code 启动入口、历史 Pilot 及其授权续跑。独立的旧版 P2 Harness 和 Layer 2 实验使用各自的入口及授权。[当前 Development 默认模型](../../pancreatic_agent/episode_construction/README.md#历史开发入口与-vscode)

## 配置到实际 API 请求

命令行读取所选 Profile。Development 的模型优先级从高到低为 `--model`、`BOYU_MODEL`、Episode 默认的 `deepseek-v4.1-flash`。Boyu 环境配置中进程环境覆盖 `.env.local`，后者覆盖本地凭据文件。通用 `config/model_provider.json` 仍为 Production 及其他 Boyu 调用方提供模型默认值。Development 根据端点、模型别名和 thinking 模式读取能力表，再应用预算 JSON 和显式命令行覆盖。程序在创建模型授权和 Agent 前解析这份配置。Production 命令使用 `--profile production`。原有明确指定 Pilot 工作的入口仍受该 Profile 约束。 [Provider 能力表](../../config/episode_provider_capabilities.json)

```text
命令行 / Boyu 设置 / Provider 能力表 / 预算 JSON
  → EpisodeExecutionProfile
  → run_config.json + 同一配置 hash 绑定的运行授权
  → LiveCase / visibility_live → Agent → 实际 Session 消息与工具反馈
  → GatewayTransport → 完整消息估算 + 单次输出额度 + ModelRequest
  → UnifiedModelGateway → 请求授权 / 缓存核验 / SQLite HTTP 尝试预留
  → OpenAISDKAdapter → AsyncOpenAI chat.completions.create → Boyu
  → HTTP 尝试与原始响应回执 → Agent 解析及局部修复 → 阶段核验与材料
```

程序在批准的输出目录保存 `run_config.json`，其中有生效窗口、输出策略、步骤和 HTTP 参数、累计上限及告警阈值。请求文件记录实际发给 SDK 的 `ModelRequest.max_output_tokens` 和 `timeout_seconds`，`calls.jsonl` 记录状态、耗时、缓存命中和用量。每次 HTTP 尝试另存耗时、状态、错误类型链、等待时间、供应商标识、供应商用量及有币种的已报告费用。超时后重试可能产生额外费用。该尝试保持未知状态，成功的后续尝试有独立回执。费用汇总按币种合并已报告金额。Boyu 在本次合成控制中未提供金额，费用状态为 `UNKNOWN`。 [Gateway 与回执](../../pancreatic_agent/sequential/model_gateway.py)

## 原有限制和实际生效位置

| 限制 | 原值与生效位置 | Development | Production |
| --- | --- | --- | --- |
| `effective_request_tokens` | `EpisodeBudget` 默认 131,072。CLI 或预算文件可覆盖。证据可见性同路由时从旧归档复制窗口。 | 从选定路由能力表解析。Flash 为 1,048,576。 | 默认 131,072。既有 Pilot 的窗口覆盖及上下文证明规则继续生效。 |
| `provider_max_context_tokens` 等路由校验 | `EpisodeBudget.validate_provider` 仅核对显式声明的模型和 Gateway profile。旧 Development 可没有经核验的声明。 | 绑定端点、模型和 thinking。超过登记窗口或输出额度的覆盖在发请求前报错。新路由须登记验证证据。 | 采用原 Pilot 校验。Provider 继续执行自身硬限。 |
| `max_output_tokens` | `GatewayTransport.complete` 写入 `ModelRequest`，SDK 发送 `max_tokens`。Development 默认 80,000，部分 VS Code 入口写死 40,000。Pilot 默认 10,000。 | Flash 的可配置最大输出为 393,216。组装完成后按实际请求的估算余量收窄单次输出。 | 固定预留并发送 10,000 作为默认最大输出。 |
| `headroom_tokens` | `EpisodeBudget` 以 2,000 tokens 留出估算误差。旧 Development 还给所有输入固定预留最大输出。 | 默认估算余量 2,000。输入只需为最小合法输出保留 1 token，实际输出由完整消息的余量决定。 | 默认估算余量 2,000，加固定 10,000 输出预留。 |
| `task_input_token_limit` | `LiveCase.task` 和 V6 实验预检任务 JSON。旧 Development 默认 49,072 tokens。Pilot v1.2 为 119,072，v1.1 另收紧至 100,000。 | Flash 默认 1,046,575 个估算输入 tokens。证据可见性预检计入实际系统提示、回复协议和工具声明。 | 保留 v1.1 及 v1.2 原任务预检。 |
| 完整请求检查 | `GatewayTransport.check_budget` 在派发前计算整个消息面，包括 Skill、工具声明、会话、工具结果及修复反馈。 | 使用 Profile 的输入上限并记录实际发送的输出额度。单请求超过估算容量会明确报错。 | 继续执行完整请求检查。已授权且已完成的精确请求可以重放。 |
| `case_request_cap` | Pilot 默认 40。Gateway 派发检查，SQLite `reserve_http_attempt` 在每次尝试前核验。旧 Development 的 CLI 或预算文件可重新激活阻断。 | 硬限为 `null`。40 次为默认告警。SQLite 的 0 哨兵只对授权的 Development 来源构建有效。 | 每例默认 40 次 HTTP 尝试。 |
| `case_token_cap` | Pilot 默认 500,000。Gateway 根据已报告用量和下次请求的保守预留核验。旧 Development 可用 CLI 或预算文件重新激活阻断。 | 硬限为 `null`。500,000 个已报告 tokens 为默认告警。 | 每例默认 500,000。未知结局隔离对应病例。 |
| `global_request_cap` | Pilot 默认 120。Gateway 统计共享 SQLite 所有病例。旧 Development 取两个请求限额中的较小值并写入本次运行。 | 硬限为 `null`。当前 SQLite 台账 120 次为默认告警。单一开发目录通常只有一个病例。 | 台账默认 120 次。生产单次调用的重试额度也受剩余次数约束。 |
| `global_token_cap` | Pilot 默认 1,500,000。Gateway 统计所有病例，未知病例至少预留原始 500,000。旧 Development 可从预算文件恢复阻断。 | 硬限为 `null`。当前台账 1,500,000 个已报告 tokens 为默认告警。 | 台账默认 1,500,000。继续计入未知病例预留。 |
| `max_steps_per_turn` | `Agent.act` 的循环上限。通用 Agent 默认 12，通用 Harness 默认 100。旧 Development 程序默认不限，帮助写 12，GLM 调试配置传 24。 | 默认不限。只有显式调试或实验覆盖才启用步数上限。 | 12。 |
| `max_turns` | 层级为一个 Agent 的 `act` 调用数。当前阶段任务创建独立 Agent。常规任务最多一次定向条目修复，V6 实验最多额外执行一次提交修复和一次引用修复，证据可见性最多追加一次提交格式修复。 | 通用 12 的上限记录在配置里。一个 `act` 内可执行多轮工具交互。 | 12。 |
| 工具、结构修复及授权 | `ToolRegistry` 每批最多 16 个调用，超量整批退回。Agent 对无效回复最多发一次格式修复。来源句柄、患者范围和请求授权核验可阻断不合法操作。 | 允许请求后续工具批次。保留有限格式修复、逐字引文核验、患者范围与授权。 | 同样核验，生产允许的阶段和台账继续由授权限定。 |
| 执行阶段范围 | `--stop-after` 指定在完成哪一阶段后退出，`--rerun-from` 指定重新执行的起点。`--enable-transition` 打开可选分析。`PDAC_CP_CONSTRUCTION_EXPERIMENT=1` 在 Discovery 后走独立 V6 CP Construction，生成实验归档后返回。 | 主入口默认执行至 Episode Lifecycle。明确选定 V6 或其他阶段时按所选研究任务执行。 | 保留经授权的历史 Pilot 阶段及跳过原因。 |
| `timeout_seconds` | CLI 默认 240 秒，部分 VS Code 配置为 300 秒。证据可见性从旧运行配置取值。SDK 对网络操作应用超时。 | 默认 1,800 秒。SDK 超时和外层物理尝试的墙钟期限同时生效。 | SDK 默认 240 秒。 |
| `http_max_attempts` 与重试 | Development 固定 4 次，SDK 内建重试为 0。旧逻辑忽略大于 60 秒的 `Retry-After`。Pilot 和授权续跑各 1 次。 | 默认 4 次，包含首次。408、临时 429、5xx 和可恢复连接失败可重试。明确鉴权、参数、容量或额度错误终止。已发送但结果未知的请求最多额外尝试一次。若服务器要求等待超过 60 秒，本次请求终止并保存该等待值。 | Pilot 和授权续跑各 1 次。未知外部结果保留原始隔离与恢复条件。 |
| Provider 响应与路由 | SDK 会将拒答和 `finish_reason=length` 转成失败。Provider 也可拒绝超窗、限速、无权模型或无效请求。 | Gateway 不会接收被截断的最终提交，即使它可解析为 JSON。保留响应终止原因和适用的错误代码。 | 同样拒绝截断的最终提交。 |
| Discovery 和候选批次 | `SourceTools.batches` 以 18,000 字符分页，约 60,000 字符成批。候选按约 32,000 字符成批。长行保留，超窗交给请求检查。 | 保留完整区段、分批和覆盖回执。字符值控制分批大小。 | 沿用既有分批规则。 |
| 来源工具响应 | `read_source` 每页默认最多 6,000 字符，通过 `next_start` 继续。目录每页最多 30，精确搜索每页最多 12 个来源并返回每个匹配来源的首处摘录。 | 页长作为单次工具保护。程序和提示明确后续页及必要覆盖。 | 沿用来源工具和权限。 |
| Evidence Visibility 输入 | 旧 `model_input` 内联检验条目的结果摘录。容量不足时移除非锚点正文，曾允许 Agent 未读取就提交。 | 能容纳时内联许可正文。显式引用复核允许其他正文按需查阅。容量触发的必读页须实际完整交付，缺页则返回失败状态。 | 此入口属于开发。生产材料按独立临床授权及时间门禁处理。 |
| Compaction、spill、恢复循环 | 旧 `run_case` 载入历史配置、合并授权限额。其 `Transport` 默认 8,000 输出、900 秒读取、3 次 HTTP 尝试，v0.4 配置输出 16,000，600 请求和 12,000,000 tokens。该旧 Pipeline 会按 60,000 tokens 内联来源，使用 spill、compaction（0.8/0.16 触发/保留比例，4,096 摘要上限）和最多 2 次阶段传输恢复。 | 当前两个入口使用 `GatewayTransport`，显式关闭 compaction 及工具结果 spill。 | 历史 `run_case` 和其固定授权按原入口执行。 |
| 独立实验入口 | `run_cognitive_critic`、`run_development_z_suite`、`run_technical_rsi`、`run_skill_evolution` 等会在各自实验策略限制请求、输出、超时和迭代。旧 `p2_auto_checkpoint*` 另有按字符裁剪和并发设置。 | Episode 调用链不读取这些配置。 | 各实验及正式回放由自身的授权和协议控制。 |

原账本和旧结果按既有哈希保留。历史 Normalization 续跑仍核验原始授权与已完成任务，新的执行配置记录在续跑回执中。运行级 Quarantine、脱敏、来源绑定、正式时间资格和医生盲评继续由相应程序核验。 [主入口](../../scripts/cohort_construction/p2_checkpoint_harness/run_episode_live.py) · [模型运行时](../../pancreatic_agent/episode_construction/live.py) · [证据可见性入口](../../pancreatic_agent/episode_construction/visibility_live.py)

## Provider 证据和保留限制

| Boyu 认证模型别名 | 配置窗口 | 配置最大输出 | 核验依据 |
| --- | ---: | ---: | --- |
| `deepseek-v4.1-flash` | 1,048,576 | 393,216 | Boyu 接受 1,044,034 个输入 tokens。超过 1,048,576 的对照返回 HTTP 400 和输入范围。短输出请求证实接受 `max_tokens=393216`。上游公布该生成硬限。 |
| `deepseek-v4-pro` | 1,048,576 | 393,216 | 上游模型容量加 Boyu 短输出参数对照。 |
| `z-ai/glm-5.3` | 1,048,576 | 131,072 | GLM 发布的模型容量加 Boyu 短输出参数对照。 |
| `kimi-k3` | 1,048,576 | 131,072 | Moonshot 发布的组合窗口和建议输出默认值加 Boyu 短输出参数对照。Kimi 的组合窗口仍约束输入与输出。 |

同一 Boyu 凭据请求 `deepseek-v4.1-pro` 得到 403，已验证可用的 Pro 别名为 `deepseek-v4-pro`。Flash 接受了短回复探针的 `max_tokens=393217`，因此以 DeepSeek 公布的输出硬限为 Profile 上限，探针仅证实该参数请求的接受情况。其他别名的合成请求也验证参数接受，未用它们生成最大长度的回复或填满整个窗口。Provider 仍可实施账号配额、速率、请求体和路由时限。框架的 `TokenMeter` 是依据历史样本的估算，Provider 用量为权威。病历超过单请求容量、目录超过容量和必读页未交付均有明确失败结果，旧内容与失败记录保留供回放和重组。 [DeepSeek 模型元数据](https://api-docs.deepseek.com/api/list-models/) · [Z.ai 模型说明](https://docs.z.ai/guides/llm/glm-5.3) · [GLM-5.3 数值规格](https://docs.modelstudio.console.alibabacloud.com/en/model-studio/glm-5-3-by-zhipu) · [Moonshot API 上限](https://www.kimi.ai/help/kimi-api/api-troubleshooting)

## 验证

回归清单登记为 `EP12-PROFILE-001` 至 `005`。合成端到端对照完成一个有 121 次工具交互的 Discovery，并在第 122 次请求提交结果。台账记录 1,586,000 个合成 tokens，四条旧累计阈值均发出告警。另有 Production 四项阻断及历史续跑、完整消息容量、超时和重试、费用回执与证据分页对照。Boyu 实际调用只使用合成材料，无患者文书。 [回归清单](../../scripts/cohort_construction/p2_checkpoint_harness/regression_issue_map.json) · [测试和 Provider 回执](../../receipts/episode-execution-profiles-20261206.json)

## 后续默认模型切换

Development 主入口与证据可见性入口默认使用 `deepseek-v4-pro-0813`。能力表为这个 Boyu 别名登记 1,000,000 tokens 的有效窗口和 393,216 tokens 的最大输出。模型容量按部署路由绑定。Boyu 返回的输入上限与同名快照公开的窗口相符。输出额度仍由完整消息的估算余量决定。[同名快照规格](https://www.alibabacloud.com/help/en/model-studio/deepseek-v4-pro#deepseek-v4-pro-0813)

| Boyu 合成对照 | 返回 | 请求 SHA-256 |
| --- | --- | --- |
| 短回复，`max_tokens=393216` | HTTP 200，供应商报告输入 23、输出 5 tokens | `ceb03eee16f4a9805489e5145bfb68285f2784edfbff773363593ef8460e8126` |
| 接近输入上限，`max_tokens=50000` | HTTP 200，供应商报告输入 995,023、输出 5 tokens | `b73bd9bff1024383e48194c97f7d4072e2d855427f939448c44778ae18dd889c` |
| 超出输入上限 | HTTP 400，`invalid_parameter_error`，供应商报告上限 1,000,000 | `91d0798f27fa3f3bd84e9752aef724ba0714e7957a318cffe8c0f75fc53a7c06` |

省略 `--model` 的合成 Discovery 已完成。生效配置哈希为 `38c7b0083f9b3a54d1de7bc3085ce94c2aad967d1af50aaff2f023f5a907dbfb`，两次成功请求均使用 `deepseek-v4-pro-0813`，供应商合计报告 6,482 tokens，费用状态为 `UNKNOWN`。

隔离检出的全量离线回归通过 1,234 项测试及 98 项子测试，报告 SHA-256 为 `33a83d9f68ad8ff8a521a12179f0d6a2744e4af77a4e4195cc8d391680436d5c`。
