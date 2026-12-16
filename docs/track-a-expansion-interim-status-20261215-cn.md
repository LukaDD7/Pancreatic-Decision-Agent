# Track A 三模型扩样中间状态

> 本页保留 2026-12-15 15:28 UTC 的历史快照。队列此后已停止并完成终态核对，本文中的进行中数量、完成率和错误统计已由 [最终完成状态报告](track-a-expansion-final-status-20261216-cn.md) 取代。请以最终报告和 [脱敏运行索引](track-a-expansion-run-index-20261216-cn.json) 为准。

本报告是一次运行快照，索引更新时间为 2026-12-15 15:28 UTC。派发器仍在处理冻结队列，下面的数据尚未达到最终统计。报告只含聚合运行指标，不含病例正文、引文或请求原文。

## 运行进度

冻结队列包含 30 例、90 个模型臂。当前续跑的运行版本为 `f7c159737a7ef72f97628853e24cc45578abcc04`，远端基线为 `b30d0f39c5e51956ef0731cd9d463ef86541bc65`。续跑配置为非流式请求，每个 HTTP attempt 截止 1,800 秒，最多 3 次 attempt，每轮 Construction 上限 32 步。初始 720 秒运行和所有旧回执都保留。

快照显示 49 个模型臂已派发。20 个 E2E 完成，2 个未完成，24 个终止失败，3 个仍在运行。按 46 个已终止模型臂计算，E2E 完成率为 43.5%。按所有已派发模型臂计算为 40.8%。当前通过本地读回核验的完整三模型配对病例有 1 例。

| 模型 | 已派发 | 已终止 | E2E 完成 | 完成且有局部选材问题 | 未完成 | 失败 | 运行中 |
|---|---:|---:|---:|---:|---:|---:|---:|
| `kimi-k3.1-pro` | 17 | 16 | 7 | 6 | 0 | 9 | 1 |
| `deepseek-v4-pro-0813` | 16 | 15 | 9 | 5 | 0 | 6 | 1 |
| `z-ai/glm-5.3` | 16 | 15 | 4 | 4 | 2 | 9 | 1 |

20 个已完成模型臂中，15 个带有局部选材问题标记。按模型臂中的冻结 Checkpoint 计，28/72 个标记为需局部复核，约 39%。这个标记定位到具体 Checkpoint，不能解释为临床判断错误。

## 耗时表现

E2E 会依次完成来源装配、Discovery、Construction 候选审查和冻结、各 Checkpoint 的可见性核验，以及最终读回。病例需要多个模型请求和状态交接。当前派发器每个模型使用一个 worker，模型请求在单个病例臂内串行，三个模型可分别推进三个病例。

冻结的 30 例 bundle 共含 34,831 条来源正文，合计 6,848,975 个字符。单例范围从 111 条到 3,453 条来源。一个 1,703 条来源的病例被拆成 18 个 Discovery 批次，输入规模远大于一次普通的简短模型请求。

实际链路从 `resume.py` 派发器进入 `run_episode_live.py`，由 `LiveCase.run` 驱动 `Agent`。`Agent` 组装 `ModelRequest`，`UnifiedModelGateway` 负责账本和重试，`OpenAISDKAdapter` 调用供应商。Construction 完成后，E2E 再调用 `visibility_live.main`，按 CP 做可见性核验，最后冻结输入并读回。一次 API 请求不执行这些阶段和状态交接。

当前运行版本 `calls.jsonl` 中成功 HTTP 调用的观察值如下。

| 模型 | 成功调用数 | 单次时延中位数 | P90 | 最长成功调用 |
|---|---:|---:|---:|---:|
| `kimi-k3.1-pro` | 267 | 19 秒 | 132 秒 | 451 秒 |
| `deepseek-v4-pro-0813` | 517 | 3 秒 | 67 秒 | 1,366 秒 |
| `z-ai/glm-5.3` | 307 | 115 秒 | 607 秒 | 2,119 秒 |

单个请求之外，调用数量和上下文重发也会累积。一个已完成的 DeepSeek 模型臂使用 64 次 HTTP attempt，完成 6 个 Discovery 批次并冻结 3 个 Checkpoint。一个已审计的 GLM Construction 执行重复发送约 51.7 万至 55.7 万消息字符，每次约 18.3 万至 20.1 万输入 token。另一个 GLM 可见性请求耗时约 1,063 秒，供应商报告 97,504 个 completion token，保存的可见 JSON 输出为 88 个字符。

GLM 请求配置发送了 `thinking=disabled`。现有适配器没有保存 live response 的 `reasoning_content` 或独立 reasoning token 数。因此日志能证明 GLM 报告了长时延和高生成 token 数，不能确定这些 token 是否来自隐藏思考，也不能确认供应商内部如何执行该设置。

## 失败归因

24 个终止失败臂中，15 个失败在 `PROVIDER_CONNECTION_FAILED_BEFORE_SEND`。其中 4 个病例的三个模型都在 Discovery task 001 的三次 attempt 中发生相同连接失败，另有 3 个 GLM 臂发生相同问题。请求没有送到模型，不能归为模型推理错误。跨模型同时出现的模式指向共享连接或服务路由问题。

其余失败包括 3 个发送后结果未知、3 个 HTTP 400、2 个 Kimi 请求历史含空 assistant 消息而触发 `ModelRequest` 校验错误，以及 1 个 GLM Discovery 格式校验失败。另有 2 个 GLM 臂以 `NO_CONSUMABLE_CHECKPOINTS` 结束，E2E 未冻结可用 CP。不同阶段的错误原因各异，不能用一次简短 API 请求成功来推断整个 E2E 稳定。

两个 Kimi 空内容错误发生在 `Agent._repair_context` 把空 assistant 回复写回会话后，下一条 `ModelRequest` 因 `content=""` 被 Pydantic 拒绝。本地另有窄修复 `7567a66`，会写入程序反馈并跳过没有正文和工具调用的回复；本次活动运行 `f7c1597` 尚未包含该改动。早期 TRACKA-008 DeepSeek 还暴露了 `visibility_retry_unresolved=None` 的 NoneType 迭代错误，`f7c1597` 已修复该可选列表默认值。该病例随后有独立 Construction 修复运行并通过 E2E 读回。

重试记录也显示一个待对齐点。执行代码会保留发送后结果未知的 attempt，但某些情况下会在同一逻辑调用中自动再发送一次。后续成功时，索引仍将有未知 attempt 的调用视为未决，避免把旧 attempt 误记成已核实。旧运行中的未知请求仍隔离。当前 `through30` 派发器会继续提交 `PENDING` 或明确标记 `RETRY_REQUESTED` 的臂，已终止失败的模型臂不会自动重发。

## RSI 消费位置

在运行机器的项目根目录，完整实时产物位于以下路径。

- `private/track-a-expansion-20261214/recovery-720s-20261214/run-index.json` 保存模型臂状态、请求完成状态、候选和冻结 Checkpoint 数、局部问题及产物路径。
- `private/track-a-expansion-20261214/recovery-720s-20261214/run-ledger.jsonl` 追加每次派发、进展、结果、版本和重试事件。
- `private/track-a-expansion-20261214/recovery-720s-20261214/runs/<TRACKA编号>/<模型目录>/attempt-<编号>/` 保存实际运行目录。
- 每个模型臂先检查 `e2e-result.json`、`failure.json`、`calls.jsonl`、`process.log`、`cp-construction-validation.json`、`frozen-user-inputs.json` 和 `runs.sqlite3`。
- `private/track-a-expansion-20261214/recovery-720s-20261214/INTERIM_PERFORMANCE_AND_E2E_20261215.md` 是本机的详细中间报告。

索引里每个模型臂都记录 `execution_commit`。根索引的初始版本字段仍指向早期恢复版本。消费单个结果时应以该模型臂的运行回执和 `execution_commit` 为准。主队列目标模型为 Kimi、DeepSeek 和 GLM-5.3。GLM-5.3-Flash 是单独诊断臂，不计入主队列。

当前没有使用相同冻结输入做纯直连与完整 E2E 的配对对照。执行层的简化和终止失败臂的重试仍需先完成项目要求的 Harness 接口审计，防止丢失来源映射、状态承接和失败归因。
