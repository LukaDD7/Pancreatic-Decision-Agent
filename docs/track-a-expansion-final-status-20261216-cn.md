# Track A 三模型扩样最终完成状态

运行索引快照截至 2026-12-15 17:31 UTC。本机于 2026-12-16 复核时没有发现 `resume.py through30` 或 `run_episode_live` 进程。冻结队列共 30 例、90 个模型臂，当前无运行中或待派发模型臂。

## 完成情况

85 个模型臂进入本轮派发，另有 5 个既有发送后结果未知请求继续隔离。34 个模型臂完成 E2E，48 个失败，3 个未完成。E2E 完成率为已派发模型臂的 40.0%，或全部冻结模型臂的 37.8%。通过本地读回和配对资格核验的结果有 27 个模型臂，分布于 16 例，占已派发模型臂的 31.8%。TRACKA-009 和 TRACKA-021 是已核验的三模型完整配对病例。

| 模型 | E2E 完成 | 可用于配对分析 | 失败 | 未完成 | 既有未知请求隔离 |
|---|---:|---:|---:|---:|---:|
| `kimi-k3.1-pro` | 12 | 11 | 16 | 0 | 2 |
| `deepseek-v4-pro-0813` | 15 | 13 | 13 | 0 | 2 |
| `z-ai/glm-5.3` | 7 | 3 | 19 | 3 | 1 |

34 个 E2E 完成臂中，24 个带有局部 Checkpoint 选材问题标记。该标记是局部待审信息，是否进入配对分析以索引中的 `analysis_ready` 为准。不能把 34 个 E2E 完成臂全部当作可直接分析的结果。

至少有一个通过资格核验模型臂的病例为 TRACKA-001、004、005、006、007、008、009、010、011、012、013、020、021、022、023 和 024。

## 失败与 HTTP 回执

48 个失败模型臂按最终失败类别统计如下。

| 最终失败类别 | 模型臂数 | 观察到的情况 |
|---|---:|---|
| 发送前连接失败 | 15 | 请求未送达供应商，涉及三个模型 |
| 发送后结果未知 | 5 | DeepSeek 3 臂，GLM-5.3 2 臂 |
| 供应商 HTTP 错误 | 24 | 对应多次请求级错误回执 |
| 空 assistant 消息校验失败 | 2 | Kimi 会话历史中的空消息导致本地请求校验失败 |
| 本地上下文预算停止 | 1 | Kimi 请求在本地预算检查停止 |
| Discovery 格式失败 | 1 | GLM-5.3 输出未通过 Discovery 格式校验 |

另有 3 个 GLM-5.3 模型臂因没有可消费 Checkpoint 而未完成。这些是 E2E 未完成状态，未计入 48 个终止失败臂。

调用回执记录了 22 次 HTTP 403，其中 Kimi 5 次、DeepSeek 7 次、GLM-5.3 10 次；另记录 4 次 HTTP 400，均来自 Kimi。403 在队列后段反复出现，额度或账户策略限制是可能解释。保存的回执没有供应商响应正文或明确 quota 错误码，因此不能确认额度耗尽，也不能将 22 次错误等同于 22 个失败模型臂。部分 403 出现在最终完成的模型臂内。

## 版本与复核

冻结实验基线为 `b30d0f39c5e51956ef0731cd9d463ef86541bc65`。最新派发版本为 `f7c159737a7ef72f97628853e24cc45578abcc04`。本轮模型臂并非全部由同一执行版本产生，索引记录的 85 个执行版本分别为 `f7c1597` 71 臂、`601a74e` 11 臂和 `3f3432a` 3 臂。复核或跨模型比较时须按每个模型臂的 `execution_commit` 配对。

## 索引与本机结果包

公开仓库中的 [脱敏运行索引](track-a-expansion-run-index-20261216-cn.json) 包含每例每模型的终态、请求完成状态、执行版本、候选与冻结 Checkpoint 数、分段数、局部待审标记、分析资格和本地结果包位置。索引只含聚合审计字段与病例别名，不含病例正文、证据引文或供应商请求内容。

本机项目根目录下，完整运行索引和派发账本位于 `private/track-a-expansion-20261214/recovery-720s-20261214/run-index.json` 与 `private/track-a-expansion-20261214/recovery-720s-20261214/run-ledger.jsonl`。逐模型臂产物位于同一目录的 `runs/<TRACKA编号>/<模型目录>/attempt-<编号>/`。读取单个臂时可先查 `e2e-result.json`、`failure.json`、`calls.jsonl`、`process.log`、`cp-construction-validation.json`、`frozen-user-inputs.json` 和 `runs.sqlite3`。

通过配对资格和本地读回核验的 27 个模型臂已按冻结队列顺序分成三个本机 ZIP。ZIP 含临床原文和运行材料，只保存在本机，没有推送到公开仓库。

| 冻结队列区间 | 本机 ZIP 文件 | 可用模型臂 | ZIP 大小 |
|---|---|---:|---:|
| TRACKA-001 至 TRACKA-010 | `TRACKA-001-010-usable-results.zip` | 16 | 171,897,726 字节 |
| TRACKA-011 至 TRACKA-020 | `TRACKA-011-020-usable-results.zip` | 5 | 52,277,454 字节 |
| TRACKA-021 至 TRACKA-030 | `TRACKA-021-030-usable-results.zip` | 6 | 46,751,276 字节 |

本机项目根目录下的 ZIP 与清单位于 `private/track-a-expansion-20261214/recovery-720s-20261214/packages/usable-results-case-batches-20261216/`。`package-index.json` 提供各包的 SHA-256、大小和成员数，每个区间另有对应 `manifest.json`。读取时先查看脱敏索引中的 `analysis_ready`、`status`、`local_issue_checkpoints` 和 `execution_commit`，再按 `local_package` 找到模型臂所在 ZIP，并用本机 package index 核验哈希。
