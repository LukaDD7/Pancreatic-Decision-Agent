# Episode Harness 脱敏交付索引

数据快照截至 2026-12-14T16:48:30.381132+00:00 UTC（上海时间 2026-12-15 00:48）。本索引覆盖新增 TRACKA 30 例和既有 SCALE-01 至 SCALE-10，按患者脱敏编号与重建模型列出全部 120 个模型臂。

本轮只读现有产物，新增模型调用为 0。Track A 执行版本为 `601a74ee98c0`，基线版本为 `b30d0f39c5e5`。公开文件不含病历正文、患者 UID、身份映射、绝对路径、请求标识或结果产物哈希。

## 可读结果

| 队列 | 重建模型 | 消费者可读臂/模型臂 | 可读决策时点 |
|---|---|---:|---:|
| 新增 TRACKA 30 例 | kimi-k3.1-pro | 4/30 | 14 |
| 新增 TRACKA 30 例 | deepseek-v4-pro-0813 | 5/30 | 17 |
| 新增 TRACKA 30 例 | glm-5.3 | 0/30 | 0 |
| 既有 SCALE-01 至 SCALE-10 | kimi-k3.1-pro | 7/10 | 29 |
| 既有 SCALE-01 至 SCALE-10 | deepseek-v4-pro-0813 | 9/10 | 35 |
| 既有 SCALE-01 至 SCALE-10 | glm-5.3 | 6/10 | 18 |
| 合计 | 三模型 | 31/120 | 113 |

消费者实际回读覆盖 31 个模型臂、113 个决策时点和 31 个连续分段。其中 78 个时点具有指向较早可读时点的 Episode 显式前驱，82 个时点具有指向较早可读时点的回放上下文前驱。单点研究可消费患者为 14 名，纵向研究可消费患者为 14 名。按队列分别为 TRACKA 5 名和 SCALE 9 名单点患者；纵向分别为 TRACKA 5 名和 SCALE 9 名。

新增队列中至少一个模型臂可读的患者为 5/30 名，Kimi 和 DeepSeek 都有可读结果的为 4/30 名，三模型均有可读结果的为 0/30 名。GLM-5.3 当前消费者可读臂为 0。

## 身份重叠

新增 30 例与既有 SCALE-01 至 SCALE-10 的患者 UID 交集为 0，与此前用于 RSI 的六名患者 UID 交集也为 0。六例的脱敏编号为 SCALE-01, SCALE-05, SCALE-06, SCALE-08, SCALE-09, SCALE-10。重叠核对在授权私有审计中按稳定患者 UID 精确比对，公开文件不包含 UID 或身份映射。

## 消费规则

机器索引见 [episode-harness-delivery-index-20261215.json](episode-harness-delivery-index-20261215.json)。按 `patient_alias` 与 `reconstruction_model` 过滤。只把 `readable_decision_points` 大于 0 的模型臂作为技术回放输入。纵向研究按同一模型臂的可读 Episode 前驱关系组织，不跨模型拼接。

`valid_replay_context_predecessor_points` 只表示 `episode_adjacent_from` 对回放上下文的承接。它不代表病历中的临床团队决策关系或研究级 comparator。连续分段之间不拼接回放历史。`local_review_checkpoint_aliases` 是局部程序待审标记，不表示临床错误，也不是医生 Reference。单点及纵向计数仅描述可读交付，不代替研究方案资格判定、专家盲评或临床 Reference。

运行状态及局部待审信息逐行列出。未读取的时点数为 0。完成且含局部待审的模型臂仍保留消费者可读计数和待审 CP 标记。外部结果未知、运行中、未开始和失败分别显示。

## 逐例逐模型状态

| 队列 | 脱敏编号 | 重建模型 | 当前状态（源状态） | 可读时点 | 连续分段 | Episode 有效前驱 | 回放上下文前驱 | 局部问题 CP | 未完成原因或请求状态 |
|---|---|---|---|---:|---:|---:|---:|---|---|
| 新增 TRACKA 30 例 | TRACKA-001 | kimi-k3.1-pro | 完成，含局部待审 (COMPLETED_WITH_SELECTION_ISSUES) | 3 | 1 | 2 | 2 | CP01 | — |
| 新增 TRACKA 30 例 | TRACKA-001 | deepseek-v4-pro-0813 | 完成 (COMPLETED) | 3 | 1 | 2 | 2 | — | — |
| 新增 TRACKA 30 例 | TRACKA-001 | glm-5.3 | 隔离，既往请求结果未知 (QUARANTINED_PRIOR_UNKNOWN) | 0 | 0 | 0 | 0 | 未记录 | discovery/001: PROVIDER_ATTEMPT_DEADLINE_OUTCOME_UNKNOWN [OUTCOME_UNKNOWN, OUTCOME_UNKNOWN]；请求 EXTERNAL_OUTCOME_UNKNOWN |
| 新增 TRACKA 30 例 | TRACKA-002 | kimi-k3.1-pro | 隔离，既往请求结果未知 (QUARANTINED_PRIOR_UNKNOWN) | 0 | 0 | 0 | 0 | 未记录 | discovery/001: PROVIDER_ATTEMPT_DEADLINE_OUTCOME_UNKNOWN [OUTCOME_UNKNOWN]；请求 EXTERNAL_OUTCOME_UNKNOWN |
| 新增 TRACKA 30 例 | TRACKA-002 | deepseek-v4-pro-0813 | 隔离，既往请求结果未知 (QUARANTINED_PRIOR_UNKNOWN) | 0 | 0 | 0 | 0 | 未记录 | discovery/003: PROVIDER_ATTEMPT_DEADLINE_OUTCOME_UNKNOWN [OUTCOME_UNKNOWN, OUTCOME_UNKNOWN]；请求 EXTERNAL_OUTCOME_UNKNOWN |
| 新增 TRACKA 30 例 | TRACKA-002 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-003 | kimi-k3.1-pro | 隔离，既往请求结果未知 (QUARANTINED_PRIOR_UNKNOWN) | 0 | 0 | 0 | 0 | 未记录 | discovery/001: PROVIDER_ATTEMPT_DEADLINE_OUTCOME_UNKNOWN [OUTCOME_UNKNOWN]；请求 EXTERNAL_OUTCOME_UNKNOWN |
| 新增 TRACKA 30 例 | TRACKA-003 | deepseek-v4-pro-0813 | 隔离，既往请求结果未知 (QUARANTINED_PRIOR_UNKNOWN) | 0 | 0 | 0 | 0 | 未记录 | discovery/003: SUCCESS [OUTCOME_UNKNOWN, SUCCESS]; earlier attempt unknown and later retry success is recorded, isolation remains；请求 EXTERNAL_OUTCOME_UNKNOWN |
| 新增 TRACKA 30 例 | TRACKA-003 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-004 | kimi-k3.1-pro | 完成，含局部待审 (COMPLETED_WITH_SELECTION_ISSUES) | 4 | 1 | 3 | 3 | CP01 | — |
| 新增 TRACKA 30 例 | TRACKA-004 | deepseek-v4-pro-0813 | 完成 (COMPLETED) | 3 | 1 | 2 | 2 | — | — |
| 新增 TRACKA 30 例 | TRACKA-004 | glm-5.3 | 隔离，既往请求结果未知 (INCOMPLETE) | 0 | 0 | 0 | 0 | — | NO_CONSUMABLE_CHECKPOINTS; evidence-visibility/CP02: PROVIDER_ATTEMPT_DEADLINE_OUTCOME_UNKNOWN；请求 EXTERNAL_OUTCOME_UNKNOWN |
| 新增 TRACKA 30 例 | TRACKA-005 | kimi-k3.1-pro | 失败 (FAILED) | 0 | 0 | 0 | 0 | 未记录 | GATEWAY_TERMINAL_PROVIDER_ERROR:PROVIDER_HTTP_ERROR; discovery/001: PROVIDER_HTTP_ERROR [FAILED]; HTTP 400 |
| 新增 TRACKA 30 例 | TRACKA-005 | deepseek-v4-pro-0813 | 完成，含局部待审 (COMPLETED_WITH_SELECTION_ISSUES) | 4 | 1 | 3 | 3 | CP01 | — |
| 新增 TRACKA 30 例 | TRACKA-005 | glm-5.3 | 隔离，既往请求结果未知 (COMPLETED_WITH_SELECTION_ISSUES) | 0 | 0 | 0 | 0 | — | evidence-visibility/CP03: PROVIDER_ATTEMPT_DEADLINE_OUTCOME_UNKNOWN [OUTCOME_UNKNOWN]；请求 EXTERNAL_OUTCOME_UNKNOWN |
| 新增 TRACKA 30 例 | TRACKA-006 | kimi-k3.1-pro | 完成，含局部待审 (COMPLETED_WITH_SELECTION_ISSUES) | 4 | 1 | 3 | 3 | CP01, CP02, CP03 | — |
| 新增 TRACKA 30 例 | TRACKA-006 | deepseek-v4-pro-0813 | 完成 (COMPLETED) | 3 | 1 | 2 | 2 | — | — |
| 新增 TRACKA 30 例 | TRACKA-006 | glm-5.3 | 失败，结果未知 (FAILED) | 0 | 0 | 0 | 0 | 未记录 | EXTERNAL_OUTCOME_UNKNOWN_NO_REDISPATCH; discovery/004: PROVIDER_ATTEMPT_DEADLINE_OUTCOME_UNKNOWN [OUTCOME_UNKNOWN]；请求 EXTERNAL_OUTCOME_UNKNOWN |
| 新增 TRACKA 30 例 | TRACKA-007 | kimi-k3.1-pro | 完成，含局部待审 (COMPLETED_WITH_SELECTION_ISSUES) | 3 | 1 | 2 | 2 | CP01, CP02 | — |
| 新增 TRACKA 30 例 | TRACKA-007 | deepseek-v4-pro-0813 | 完成 (COMPLETED) | 4 | 1 | 3 | 3 | — | — |
| 新增 TRACKA 30 例 | TRACKA-007 | glm-5.3 | 隔离，既往请求结果未知 (COMPLETED) | 0 | 0 | 0 | 0 | — | EXTERNAL_OUTCOME_UNKNOWN; consumer readback receipt absent; latest ledger step evidence-visibility/CP02: SUCCESS [SUCCESS]；请求 EXTERNAL_OUTCOME_UNKNOWN |
| 新增 TRACKA 30 例 | TRACKA-008 | kimi-k3.1-pro | 失败 (FAILED) | 0 | 0 | 0 | 0 | 未记录 | GATEWAY_TERMINAL_PROVIDER_ERROR:PROVIDER_HTTP_ERROR; discovery/001: PROVIDER_HTTP_ERROR [FAILED]; HTTP 400 |
| 新增 TRACKA 30 例 | TRACKA-008 | deepseek-v4-pro-0813 | 失败 (FAILED) | 0 | 0 | 0 | 0 | 未记录 | 'NoneType' object is not iterable; cp-adjudication/construction-experiment: SUCCESS [SUCCESS] |
| 新增 TRACKA 30 例 | TRACKA-008 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-009 | kimi-k3.1-pro | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-009 | deepseek-v4-pro-0813 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-009 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-010 | kimi-k3.1-pro | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-010 | deepseek-v4-pro-0813 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-010 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-011 | kimi-k3.1-pro | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-011 | deepseek-v4-pro-0813 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-011 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-012 | kimi-k3.1-pro | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-012 | deepseek-v4-pro-0813 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-012 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-013 | kimi-k3.1-pro | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-013 | deepseek-v4-pro-0813 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-013 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-014 | kimi-k3.1-pro | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-014 | deepseek-v4-pro-0813 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-014 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-015 | kimi-k3.1-pro | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-015 | deepseek-v4-pro-0813 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-015 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-016 | kimi-k3.1-pro | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-016 | deepseek-v4-pro-0813 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-016 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-017 | kimi-k3.1-pro | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-017 | deepseek-v4-pro-0813 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-017 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-018 | kimi-k3.1-pro | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-018 | deepseek-v4-pro-0813 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-018 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-019 | kimi-k3.1-pro | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-019 | deepseek-v4-pro-0813 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-019 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-020 | kimi-k3.1-pro | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-020 | deepseek-v4-pro-0813 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-020 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-021 | kimi-k3.1-pro | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-021 | deepseek-v4-pro-0813 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-021 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-022 | kimi-k3.1-pro | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-022 | deepseek-v4-pro-0813 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-022 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-023 | kimi-k3.1-pro | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-023 | deepseek-v4-pro-0813 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-023 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-024 | kimi-k3.1-pro | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-024 | deepseek-v4-pro-0813 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-024 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-025 | kimi-k3.1-pro | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-025 | deepseek-v4-pro-0813 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-025 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-026 | kimi-k3.1-pro | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-026 | deepseek-v4-pro-0813 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-026 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-027 | kimi-k3.1-pro | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-027 | deepseek-v4-pro-0813 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-027 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-028 | kimi-k3.1-pro | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-028 | deepseek-v4-pro-0813 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-028 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-029 | kimi-k3.1-pro | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-029 | deepseek-v4-pro-0813 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-029 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-030 | kimi-k3.1-pro | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-030 | deepseek-v4-pro-0813 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 新增 TRACKA 30 例 | TRACKA-030 | glm-5.3 | 未开始 (PENDING) | 0 | 0 | 0 | 0 | 未记录 | NOT_STARTED_AT_SNAPSHOT；请求 NOT_STARTED |
| 既有 SCALE-01 至 SCALE-10 | SCALE-01 | kimi-k3.1-pro | 完成 (COMPLETED_CONSUMABLE) | 3 | 1 | 2 | 2 | — | — |
| 既有 SCALE-01 至 SCALE-10 | SCALE-01 | deepseek-v4-pro-0813 | 完成，含局部待审 (COMPLETED_CONSUMABLE) | 5 | 1 | 4 | 4 | CP04 | — |
| 既有 SCALE-01 至 SCALE-10 | SCALE-01 | glm-5.3 | 未完成，无可读时点 (INCOMPLETE) | 0 | 0 | 0 | 0 | CP01 | INVALID_TURN_ORDER |
| 既有 SCALE-01 至 SCALE-10 | SCALE-02 | kimi-k3.1-pro | 失败 (FAILED) | 0 | 0 | 0 | 0 | 未记录 | CONSTRUCTION_DISCOVERY_TECHNICAL_FAILURE:format_failed |
| 既有 SCALE-01 至 SCALE-10 | SCALE-02 | deepseek-v4-pro-0813 | 失败 (FAILED) | 0 | 0 | 0 | 0 | 未记录 | CONSTRUCTION_DISCOVERY_TECHNICAL_FAILURE:format_failed |
| 既有 SCALE-01 至 SCALE-10 | SCALE-02 | glm-5.3 | 未完成，无可读时点 (INCOMPLETE) | 0 | 0 | 0 | 0 | — | INVALID_TURN_ORDER |
| 既有 SCALE-01 至 SCALE-10 | SCALE-03 | kimi-k3.1-pro | 完成 (COMPLETED_CONSUMABLE) | 5 | 1 | 3 | 4 | — | — |
| 既有 SCALE-01 至 SCALE-10 | SCALE-03 | deepseek-v4-pro-0813 | 完成 (COMPLETED_CONSUMABLE) | 3 | 1 | 2 | 2 | — | — |
| 既有 SCALE-01 至 SCALE-10 | SCALE-03 | glm-5.3 | 未完成，无可读时点 (INCOMPLETE) | 0 | 0 | 0 | 0 | CP01 | INVALID_TURN_ORDER |
| 既有 SCALE-01 至 SCALE-10 | SCALE-04 | kimi-k3.1-pro | 失败 (FAILED) | 0 | 0 | 0 | 0 | 未记录 | GATEWAY_TERMINAL_PROVIDER_ERROR:PROVIDER_HTTP_ERROR |
| 既有 SCALE-01 至 SCALE-10 | SCALE-04 | deepseek-v4-pro-0813 | 完成，含局部待审 (COMPLETED_CONSUMABLE) | 4 | 1 | 3 | 3 | CP04 | — |
| 既有 SCALE-01 至 SCALE-10 | SCALE-04 | glm-5.3 | 未完成，保留可读前缀 (INCOMPLETE) | 2 | 1 | 1 | 1 | CP03 | CP03: VISIBILITY_REVIEW_INCOMPLETE |
| 既有 SCALE-01 至 SCALE-10 | SCALE-05 | kimi-k3.1-pro | 完成 (COMPLETED_CONSUMABLE) | 5 | 1 | 4 | 4 | — | — |
| 既有 SCALE-01 至 SCALE-10 | SCALE-05 | deepseek-v4-pro-0813 | 完成，含局部待审 (COMPLETED_CONSUMABLE) | 9 | 1 | 8 | 8 | CP09 | — |
| 既有 SCALE-01 至 SCALE-10 | SCALE-05 | glm-5.3 | 未完成，保留可读前缀 (INCOMPLETE) | 3 | 1 | 2 | 2 | CP04 | CP04: VISIBILITY_REVIEW_INCOMPLETE |
| 既有 SCALE-01 至 SCALE-10 | SCALE-06 | kimi-k3.1-pro | 完成 (COMPLETED_CONSUMABLE) | 3 | 1 | 2 | 2 | — | — |
| 既有 SCALE-01 至 SCALE-10 | SCALE-06 | deepseek-v4-pro-0813 | 完成，含局部待审 (COMPLETED_CONSUMABLE) | 3 | 1 | 2 | 2 | CP03 | — |
| 既有 SCALE-01 至 SCALE-10 | SCALE-06 | glm-5.3 | 未完成，保留可读前缀 (INCOMPLETE) | 2 | 1 | 1 | 1 | CP03 | CP03: VISIBILITY_REVIEW_INCOMPLETE |
| 既有 SCALE-01 至 SCALE-10 | SCALE-07 | kimi-k3.1-pro | 失败 (FAILED) | 0 | 0 | 0 | 0 | 未记录 | GATEWAY_TERMINAL_PROVIDER_ERROR:PROVIDER_HTTP_ERROR |
| 既有 SCALE-01 至 SCALE-10 | SCALE-07 | deepseek-v4-pro-0813 | 完成，含局部待审 (COMPLETED_CONSUMABLE) | 2 | 1 | 1 | 1 | CP01, CP02 | — |
| 既有 SCALE-01 至 SCALE-10 | SCALE-07 | glm-5.3 | 失败，结果未知 (FAILED) | 0 | 0 | 0 | 0 | 未记录 | EXTERNAL_OUTCOME_UNKNOWN_NO_REDISPATCH；请求 EXTERNAL_OUTCOME_UNKNOWN |
| 既有 SCALE-01 至 SCALE-10 | SCALE-08 | kimi-k3.1-pro | 完成 (COMPLETED_CONSUMABLE) | 4 | 1 | 0 | 3 | — | — |
| 既有 SCALE-01 至 SCALE-10 | SCALE-08 | deepseek-v4-pro-0813 | 完成 (COMPLETED_CONSUMABLE) | 2 | 1 | 1 | 1 | — | — |
| 既有 SCALE-01 至 SCALE-10 | SCALE-08 | glm-5.3 | 完成，含局部待审 (COMPLETED_CONSUMABLE) | 3 | 1 | 2 | 2 | CP01, CP02 | — |
| 既有 SCALE-01 至 SCALE-10 | SCALE-09 | kimi-k3.1-pro | 完成 (COMPLETED_CONSUMABLE) | 6 | 1 | 5 | 5 | — | — |
| 既有 SCALE-01 至 SCALE-10 | SCALE-09 | deepseek-v4-pro-0813 | 完成，含局部待审 (COMPLETED_CONSUMABLE) | 5 | 1 | 4 | 4 | CP04, CP05 | — |
| 既有 SCALE-01 至 SCALE-10 | SCALE-09 | glm-5.3 | 未完成，保留可读前缀 (INCOMPLETE) | 3 | 1 | 2 | 2 | CP01, CP02, CP03, CP04 | CP04: VISIBILITY_REVIEW_INCOMPLETE |
| 既有 SCALE-01 至 SCALE-10 | SCALE-10 | kimi-k3.1-pro | 完成 (COMPLETED_CONSUMABLE) | 3 | 1 | 2 | 2 | — | — |
| 既有 SCALE-01 至 SCALE-10 | SCALE-10 | deepseek-v4-pro-0813 | 完成，含局部待审 (COMPLETED_CONSUMABLE) | 2 | 1 | 1 | 1 | CP03 | — |
| 既有 SCALE-01 至 SCALE-10 | SCALE-10 | glm-5.3 | 未完成，保留可读前缀 (INCOMPLETE) | 5 | 1 | 4 | 4 | CP04, CP05, CP06 | CP06: VISIBILITY_REVIEW_INCOMPLETE |

状态、局部问题和原因来自运行与程序审计记录。局部问题为空数组表示未记录局部待审 CP；“未记录”表示该模型臂没有相应审计列表。
