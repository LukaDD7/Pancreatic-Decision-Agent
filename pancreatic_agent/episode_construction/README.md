# PDAC Decision Episode Construction

科研开发入口运行当前 v1.2.1 回顾性 Episode Harness。历史 Pilot 使用原来的 v1.1 或 v1.2 流程。v1.1 的研究定义、实施状态和反例见 [协议](../../docs/research/PDAC_DECISION_EPISODE_PROTOCOL_v1.1.md)、[实施报告](../../docs/research/PDAC_EPISODE_V11_IMPLEMENTATION_REVIEW_20261204.md)及[回归登记](../../docs/research/PDAC_EPISODE_V11_REGRESSION_REGISTER_20261204.md)。

临床判断为 **AGENT_PROVISIONAL**。程序校验与调用审计为 **ENGINEERING**。独立医生 Reference 为 **INDEPENDENT_CLINICAL**，本包不自动产生该 Reference、医生任务、正式资格或严格历史回放许可。

## 科研开发与 VSCode

在开发工作树根目录执行以下命令。本地 `.venv` 指向已验证的 Python 3.11 环境，`.env.local` 中的 `PDAC_EPISODE_PACKAGE` 指向已交付的脱敏病例包。可用 `--package` 指定另一份获准的交付包。模型默认从现有 Boyu 设置读取，可通过 `--model` 指定同一服务中的模型。

```bash
PYTHONPATH="$PWD" .venv/bin/python -m scripts.cohort_construction.p2_checkpoint_harness.run_episode_live \
  --patient SCALE-01 --output "$PWD/private/episode-harness-dev"
```

默认依次执行来源准备、Discovery、Normalization、CP Adjudication 和 Episode Lifecycle。每次启动都会打印新建的实验目录，并在其中保存来源和配置哈希、独立的 `runs.sqlite3`、`requests/`、`calls.jsonl` 和阶段结果。`requests/` 中可查看实际 messages 和原始模型输出。回顾性构建继续使用现有的患者范围校验和脱敏入口。严格时间资格记录在 `result.json` 的 `materials` 中。

```bash
# 保存 Normalization 结果后结束
PYTHONPATH="$PWD" .venv/bin/python -m scripts.cohort_construction.p2_checkpoint_harness.run_episode_live \
  --patient SCALE-01 --output "$PWD/private/episode-harness-dev" --stop-after normalization

# 复用已完成且兼容的 Discovery，从 Normalization 重新执行至 Lifecycle
PYTHONPATH="$PWD" .venv/bin/python -m scripts.cohort_construction.p2_checkpoint_harness.run_episode_live \
  --patient SCALE-01 --output "$PWD/private/episode-harness-dev" \
  --reuse-from "/path/to/previous/SCALE-01-experiment" --rerun-from normalization
```

修改 Skill、Prompt、Schema 或 Runtime 后，重跑第一条命令即可启动独立实验。提供 `--reuse-from` 时，程序检查开发实验的任务输入、Skill、Prompt、Schema、来源和配置，并记录复用任务及原始请求和响应的位置。不兼容的阶段会重新执行。用 `--stop-after source-preparation` 可只检查来源准备。Source Inventory、时间资格模型评估和材料提议可作为额外停止阶段。指定 `--enable-transition` 或 `--stop-after transition` 可运行 Transition。

累计上限默认留空。可用 `--max-requests`、`--max-total-tokens` 为本次实验设置限制。单次请求保留上下文窗口、输出和超时限制，可用 `--context-window`、`--max-output-tokens`、`--timeout-seconds` 调整；开发实验可用 `--max-steps-per-turn` 显式放宽单轮工具步数。网关对可重试的供应商错误最多再试一次。外部调用结果未知时，本次运行保留日志和已完成产物，未知用量记为 `null`。

在 VSCode 打开开发工作树，选择 **PDAC Episode · SCALE-01 到 Lifecycle** 或 **PDAC Episode · SCALE-01 到 CP（Boyu GLM-5.3）**。先在 `GatewayTransport.complete` 调用 `gateway.invoke` 的一行打断点，按 F5 后可展开 `wire_messages`。仅检查 Discovery 首个批次时，使用条件 `self.stage == "discovery" and self.unit == "001"`。[launch.json](../../.vscode/launch.json)

| 位置 | 在断点观察 |
| --- | --- |
| 1. `prepare_sources` 构造 `SourceRecord`，`live.py:143` | `originals[sid]`、`source`、`safe_metadata`、来源版本和时钟 |
| 2. `SourceBinding.__init__`，`binding.py:21`。 `SourceTools.read/batches`，`live.py:347/387` | 来源句柄映射、`self.public`、本次读取的 `start` / `end` |
| 3. `StageSkills.load`，`registry.py:73`。 `LiveCase.task` 注入 Skill，`live.py:793` | `stage`、实际 Skill 文件 `path`、`prompt`、`injected` |
| 4. `LiveCase.run` 的 Discovery 循环，`live.py:987`。 `LiveCase.task`，`live.py:795` | `batch`、`i`、`task_input` 中实际提供的文书区段 |
| 5. Gateway 发送前，`live.py:269`。 SDK 发送前，`model_gateway.py:366` | `wire_messages`、`request` 或 `kwargs["messages"]` |
| 6. `GatewayTransport.complete` 接到 Gateway 返回，`live.py:270` | `result.raw_content`、`result.parsed_json`、`result.usage` |
| 7. `SourceBinding.bind` 匹配引文，`binding.py:63` | `citation`、`source`、逐字匹配坐标 `positions` |
| 8. `LiveCase.task` 的 `domain-projection`，`live.py:795` | `payload["events"]`、`self.normalization_catalog`、`self.registry`、`task_input["clinical_reference"]`、`skill_body` |
| 9. `LiveCase.task` 调用 `schema.model_validate(row)`，`live.py:811` | Normalization 的 `items`、`row`，单步后查看 `model` 或 `invalid` |
| 10. CP Adjudication 和 Episode Lifecycle 的 `LiveCase.task` / `LiveCase.record`，`live.py:795/958` | `payload`、`items`、`self.result["opportunities"]`、`self.result["episode_membership"]` |

### 待研究问题

- E0047 的 DQ06 / DQ09 映射及 Normalization 的患者级纵向上下文。
- Discovery / Normalization 的 Prompt 与 Skill 质量、复合命题拆分、重复引文及局部错误隔离。
- CP 完整性及跨文书归组。Episode Lifecycle 的临床终止与重新激活语义。
- 时间代理 EH-TIME-001、严格历史回放资格及医生独立评审设计。

## 职责

| 组件 | 职责及消费者 |
| --- | --- |
| `semantic.py` | 八阶段 Model-facing 契约；允许单一/未枚举行动、临床未知和多规则解释 |
| `runtime.py` | 唯一 Runtime 身份、来源版本、hash、成员、关系、权限和执行回执 |
| `binding.py` | 来源/候选短句柄与患者、版本、逐字引文区间的唯一绑定 |
| `registry.py` | 版本化临床参考和 Skill 内容；规则未命中不构成临床排除 |
| `pipeline.py` | 承接语义提议、局部错误、proposed/retained membership、Track、关系及时间门禁 |
| `live.py` | 复用现有 Agent / Harness / Session / Skills 与 UnifiedModelGateway；共享病例预算、实际注入、精确请求恢复 |
| `history.py` | 历史适配与审计，不能替代从原始来源开展新版 Discovery |
| `schemas/` | 与当前模型一致的机器可读契约；运行配置另存实际 Schema hash |

历史 Pilot 的阶段为 Source Inventory → Discovery → Domain Projection → CP Adjudication → Episode Lifecycle → Transition → Temporal Eligibility → Research Material Projection。有对象阶段执行实际请求，无对象阶段保存具体跳过原因。

## 历史 Pilot 入口

在具备项目依赖的 Python 环境执行。先生成来源清单及预算计划，再对同一输出目录执行：

```bash
python -m scripts.cohort_construction.p2_checkpoint_harness.run_episode_live \
  --package /absolute/path/authorized_deidentified_package \
  --output /absolute/path/new_private_pilot \
  --selection-file /absolute/path/private_selection.json

python -m scripts.cohort_construction.p2_checkpoint_harness.run_episode_live \
  --package /absolute/path/authorized_deidentified_package \
  --output /absolute/path/new_private_pilot --execute
```

该入口限定本轮原定 SCALE-08 / SCALE-07 / SCALE-02、总120请求/1,500,000报告tokens、每例40请求/500,000报告tokens；不自动扩大范围。使用现有 `config/model_provider.json` 及 `model_api.load_boyu_settings`，凭据不写入结果。NCCN v4.2026来源加载时核验；NAT共识原文仍MISSING。

逐病例临床选例依据放在私有 `--selection-file`，格式为 `{"cases":[{"patient_alias":"…","selection_basis":"原始来源支持的选例依据"},…]}`，按上述三个已授权别名顺序提供。已有输出目录可沿用冻结 `pilot_plan.json` 中的原依据；不得为公开源码改写历史计划。新计划缺少私有选例依据时停止，不由程序编造临床理由。

`--resume` 保留来源与配置版本、已完成任务donor回执，免费重放精确已完成请求。未知外部结局的患者跨run/config隔离，并按冻结修订政策预留该例原有全部token上限；**不能用恢复、新run或新输出目录盲目重发未知请求**。本轮三例均已隔离，真实端到端验收0/3，须先核销原请求再决定后续处理。

每次调用保存模型实际可见请求、原模型消息内容、调用/提示/响应hash、模型与provider、tokens、Gateway延迟、错误/attempts和费用状态。没有HTTP原字节或供应商费用时如实记录缺口。Skill在catalog、本地读取、实际注入、加载后请求和可观察输出证据分别记录；不以注入证明因果性使用。

## 审计及离线回归

```bash
python -m scripts.cohort_construction.p2_checkpoint_harness.audit_episode_live \
  --pilot /absolute/path/existing_private_pilot \
  --output /absolute/path/new_audit_directory

python -m scripts.cohort_construction.p2_checkpoint_harness.check_episode_protocol \
  --scope all --report /absolute/path/new_regression_receipt.json

python -m scripts.cohort_construction.p2_checkpoint_harness.check_episode_protocol \
  --scope layer1 --report /absolute/path/new_layer1_receipt.json
```

审计只读SQLite，不派发模型；输出必须新建。回归禁用socket连接及插件自动加载，保存完整nodeid、结果、代码hash与环境版本。`--scope new` 只执行Episode控制。

离线 `run_episode_protocol` 仍可承接 RecordedResponse 或历史包用于开发审计。其本地Skill读取不证明模型消费，录制响应不得当真实模型结果。历史532条projection、117个CP、71条Transition未用于新版Discovery输入，也不被原位迁移。

严格时间门禁独立执行。模型可检索获准回顾性病程，不能声称没有看到未来；未知时间保留语义候选，但不释放严格材料。Research Material Projection只进入研究者审核队列，医生FHIR/HTML仍须按冻结方案另行授权与构建。
