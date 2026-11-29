# PDAC v2.1 独立审计修复回执

修复范围为 `output/pdac-v21-independent-audit-20261129/审计报告.md` 的 AUD-001～005。实现位于 `pdac/sequential-decision-agent` 分支，代码提交为 `608f3b31aa9650814a7c2b94874e9e88b88ca652`；已按用户要求推送，未修改主工作树。

## 前后差异

| 问题 | 修复前 | 修复后 | 必需回归 |
|---|---|---|---|
| AUD-001 生产执行缺环 | 通用业务图依赖外部 executor，CLI 只有离线校验，没有组装 Memory/Decision 模型请求并提交实际领域结果的入口。 | `pancreatic_agent/sequential/execution.py` 提供 `SequentialDomainExecutor`；`execute-trajectory` 接通准确请求、原始输出封存、Memory/Decision、受限反馈修复、StageResult 提交、真实 submission 等待/恢复、跨 CP Replay、统计、B/Z/F 和 RSI 配对轨迹。恢复读取不可变产物，不重复调用模型。 | `tests/sequential/test_execution.py` 9 项测试；三 CP、7 次静态调用、提交后崩溃、技术失败、外部评审恢复、B2/Z3/F1、RSI 和静态 CLI。 |
| AUD-002 承诺继承断裂 | 未改写承诺继续引用最初计划 hash，Replay 却要求绑定紧邻上一计划，第三 CP 无法承接。 | `DecisionPlan.inherited_commitment_refs` 显式记录历史继承；新承诺与继承承诺分别验证，原承诺 hash 不改写。伪造继承、跨患者引用和真正修订均走不同分支。 | `test_memory_decision.py::test_aud002_unchanged_commitments_form_an_explicit_inheritance_chain_across_four_cps`；`test_aud002_revised_forged_and_cross_patient_commitments_are_distinguished`。 |
| AUD-003 恢复绑定不完整 | resume 未完整核对调用方输入，变更 input hash 后仍可能完成旧运行；非完成 StageResult 也可能等待临床评审。 | 恢复前核对 run/unit/attempt/input、executor、review、runtime graph 和 Schema；任何不匹配失败关闭。只有 COMPLETED 结果进入临床评审等待。 | `test_business_graph.py::test_aud003_business_resume_rejects_changed_input_before_completing`；合法同输入恢复及 `test_execution.py::test_aud001_failed_model_call_commits_failure_without_waiting_for_clinical_review`。 |
| AUD-004 模型上下文错绑 | 缓存或发送前未强制确认 run 属于当前患者、用途和 cache namespace。 | `RunRepository.authorize_model_invocation` 在缓存读取、预留和发送前核对归属；跨患者、跨用途和陈旧缓存上下文均拒绝，不增加供应商调用数。 | `test_model_gateway.py::test_aud004_gateway_rejects_cross_patient_cross_purpose_and_stale_cached_context`。 |
| AUD-005 未决调用重发 | 重入仅处理 SUCCESS；IN_FLIGHT/UNKNOWN 未事务化阻断，取消后可能生成新 invocation 并重发。 | 事务化预留调用；IN_FLIGHT/EXTERNAL_OUTCOME_UNKNOWN 重入阻断，取消封存 UNKNOWN。仅确定失败允许显式新调用。 | `test_model_gateway.py` 的 AUD-005 两项反例、缓存并发测试，以及 `test_execution.py::test_aud001_committed_checkpoint_recovers_without_recalling_provider`。 |

## 验证与边界

- 项目完整 pytest：284 passed，其中序贯模块 124 passed。
- Checkpoint Harness：509 passed、93 subtests passed；Packet/FHIR/review/review_app：185 passed、400 subtests passed。
- Ruff、序贯模块 mypy、Pydantic 生成 Schema 一致性、离线 precheck、仓库安全和 `git diff --check` 均通过。
- 端到端证据使用静态合成模型候选，证明生产代码路径、持久化和恢复语义；不是 `deepseek-v4.1-flash` 的真实模型验证，也不是临床验证。
- 默认模型已按用户指定改为 `deepseek-v4.1-flash`，本轮该模型真实调用为 0 次。历史 `kimi-k3` 开发冒烟回执保持原样。
- UNKNOWN 只证明程序不会主动重发，不证明供应商未接收或未计费，仍须按 request hash 对账。
- 未自动迁移旧运行，未接受或生成 LearningUnit/StrategyPatch，未执行真实五人 Reference、100/30 人审核、临床/统计冻结、正式实验或 D_transfer/D_locked。

工程选择见 `engineering_choices.json` 的 PDAC21-ENG-021～026；完整命令与外部依赖见 `validation_receipt.json` 和 `task_execution_matrix.json`。
