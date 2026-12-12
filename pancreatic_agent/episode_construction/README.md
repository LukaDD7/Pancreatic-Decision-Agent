# PDAC Decision Episode Construction

当前开发路径是 Clinical Event Discovery → CP Construction V6 → Evidence Visibility Reconstruction → Runtime Episode Materialization。已完成的 V6 归档从证据可见性阶段接续。临床时点和释出的证据是 `DEVELOPMENT_PROVISIONAL`。独立临床审核、正式历史回放及医生 Reference 仍由研究方案处理。[验证协议](../../EPISODE_HARNESS_VALIDATION_PROTOCOL.md)

## 自主 E2E 正式开发入口

新单例通过同一入口从授权交付资料运行来源过滤、Discovery、Construction V6、其原有自动 Repair、Visibility、Episode 物化及冻结下游 User 输入。运行前入口在本地记录提交、代码树、交付包、过滤清单、Skill、Prompt 和配置摘要。每个 E2E 命令创建新目录，不读取旧模型阶段结果；运行结束后可另行开展只读开发核对。该入口不调用 Decision Model。

```bash
PYTHONPATH="$PWD" .venv/bin/python -m scripts.cohort_construction.p2_checkpoint_harness.run_episode_live \
  --patient SCALE-01 --model kimi-k3.1-pro \
  --output "$PWD/private/episode-harness-e2e" --e2e
```

输出根目录下，Construction 归档与同组并列的 Visibility 目录共同组成患者运行记录。Construction 目录保留 `source-filter.json`、`pre-run-freeze.json`、原始请求与回复及自动 Repair，Visibility 目录保留 `research/episode.json` 和模型产物，Construction 目录的 `frozen-user-inputs.json` 保存下游 User 输入。冻结的每条 User 使用统一 General Question。Visibility Agent 在同一会话收到具体校验反馈并修复。程序保留已经核验的来源选择及其释放和扣留区段，再核验修订引文。初始模型提交、修复回复和实际应用的断言均可查阅。

2026-12-12 的无临床内容 HTTP 预检显示，Boyu 对 `kimi-k3.1-pro` 的 `temperature=0.7` 返回 HTTP 400，明确要求只使用 0.6；显式 `temperature=0.6` 与省略该字段均返回 HTTP 200。正式 K3.1-Pro Harness 请求固定显式使用 0.6，`thinking=disabled` 与 `max_tokens=131072` 保持不变。DeepSeek 与 GLM 的 Harness 温度保持 0.7。温度按模型记录在能力表，并在该模型的所有 Harness 阶段及病例间固定。此前 `kimi-k2.6` 的运行保留为探索性结果，不属于正式 K3.1-Pro 实验。

VS Code 可将以下配置放入 `.vscode/launch.json` 后从 Run and Debug 启动。断点可设在 `run_development`、`LiveCase.run_semantic_construction`、`visibility_live.run_agent` 或 `episode_materialization.materialize_episode`。

```json
{
  "version": "0.2.0",
  "configurations": [
    {
      "name": "PDAC Episode Harness E2E",
      "type": "debugpy",
      "request": "launch",
      "module": "scripts.cohort_construction.p2_checkpoint_harness.run_episode_live",
      "args": [
        "--patient", "SCALE-01",
        "--model", "kimi-k3.1-pro",
        "--output", "${workspaceFolder}/private/episode-harness-e2e",
        "--e2e"
      ],
      "cwd": "${workspaceFolder}",
      "envFile": "${workspaceFolder}/.env.local",
      "console": "integratedTerminal"
    }
  ]
}
```

## Evidence Visibility v0.3 与 Episode 物化

`visibility_live` 读取已完成的 V6 归档，核对患者身份、来源清单、脱敏回执、引文绑定和归档版本。对每个 CP 的完整原始来源池计算 `AVAILABLE`、`UNAVAILABLE`、`UNRESOLVED`。Agent 围绕 CP 锚点、同期混合决策文书和晚报客观检查复核候选证据。程序按独立观察时间范围物化可排序 CP 的环境，每次运行写入新目录。[临床工作流程先验](../../docs/episode-v1.2/evidence-visibility-clinical-prior.md)

```bash
.venv/bin/python -m pancreatic_agent.episode_construction.visibility_live \
  --archive /absolute/path/to/completed-v6-case \
  --observation-scope /absolute/path/to/observation.json \
  --output private/evidence-visibility-v03 --execute
```

观察范围文件的格式如下。开始和结束使用原始精度区间，日期含当天。研究方在运行前定义范围。同一患者的多个范围可分别物化，观察界限本身没有患者记忆重置的含义。

```json
{"observation_id":"development-window","start":"2020-01-01","end":"2020-02-01"}
```

省略 `--execute` 可离线物化默认状态。省略 `--observation-scope` 时只计算 CP 可见性。用 `--checkpoint` 可选取一个或多个 CP。`--focus` 为一个 CP 指定临床复核问题。`--focus-quotes` 接受由 `source_handle`、`quote` 和可选 `occurrence` 组成的数组。程序先逐字绑定，并单独退回范围之外的返回项。运行记录区分 `AUTONOMOUS`、`FOCUS`、`FOCUS_QUOTES` 和 `DEFAULT_ONLY`。模型执行采用当前 Development Profile，交付授权来源目录和候选正文。若候选正文因容量改为分页，程序核对必读页实际交付范围，未覆盖时记录 `FAILED_DEFAULTS_RETAINED`。

| 产物 | 用途 |
| --- | --- |
| `run-manifest.json`、`run_config.json`、`run-summary.json` | 归档和实现绑定、生效配置、调用进度及用量。启用模型时写入 `run_config.json` |
| `research/source-inventory.json` | 来源版本、全部原始时钟、完全相同的正文与时钟分组 |
| `research/CPxx/default-state.json`、`default-memory.json` | 同一 CP 的默认时间代理和后台初始投影 |
| `research/CPxx/evidence-state.json` | 默认与有效状态、原始断言、结构归一化结果及回执、实测支持时差、未解决范围与原文溯源 |
| `memory/CPxx.json` | CP 本地开发材料。只包括标识、版本和逐字原文，适用时保留原始观察时间 |
| `research/CPxx/held-memory.json` | 未交付给 Memory 的诊断输出 |
| `research/episode.json` | 有效观察范围、候选与待核原因、可按时序读取的包及哈希、相邻可读环境的新增、修订和撤回 |
| `requests/`、`sessions/`、`calls.jsonl`、`runs.sqlite3` | 模型输入、原始输出、工具结果、供应商与授权回执 |

默认时间代理按原始精度比较，分别核对检查或采样、结果记录及同期临床用证的时间。既往已经形成的管理计划可以保留晚于 CP 的预定执行日期，未来结果继续待核。Agent 按病例证据判断晚发报告可恢复的范围，程序对符合时序和引文要求的断言记录 `AGENT_ADJUDICATED_EARLY_RESULT_PROXY`，按原始结果栏目投影逐字区段。同期混合文书的前置临床事实与当前目标答案须成对校验。程序按原文、类型和时钟合并相同副本，遮蔽同步作用到副本。

当完整的 `operation`、`supported_by` 和 `reason` 误放在 `evidence` 内，且外层没有这些字段时，Binding 将三项原值移动到外层，再执行逐字引文和时序校验。冲突或不完整的结构仅退回对应断言。`assertion` 保留模型提交的原始条目，`normalized_assertion` 与 `normalization` 记录修复结果和所移动的字段。`note` 和模型理由供审计使用，Memory 交付逐字原文。

Episode 索引用归档的 CP 时间精度和较早绑定的临床记录构成保守排序区间。时间未知、区间重叠、范围不可比及无证据等候选保留待核记录。只有可用的条目提供 Memory 材料的 Episode 入口。两点间的证据差分描述原文投影的机械变化，不能推定临床意义。当前发行包仍可能遗漏独一份晚写的历史、过程信息或同一决策内尚无法精确切开的信息。近时点转述、后补但未标注的事实、原交付缺少的旧检查及初读用证时间需要独立复核。

VSCode 在项目根目录启动模块 `pancreatic_agent.episode_construction.visibility_live`，使用上述命令参数。

| 断点 | 查看内容 |
| --- | --- |
| [Archive.checkpoint](visibility_live.py#L476) | CP 原始边界、时间精度、原文触发区间 |
| [default_temporal_policy](evidence_visibility.py#L183) | 原始时钟与默认判断 |
| [run_agent](visibility_live.py#L733)、[GatewayTransport.complete](live.py#L335) | 模型输入、原始返回及已读来源。Gateway 断点可用条件 `self.stage == "evidence-visibility"` |
| [normalize_visibility_assertion](binding.py#L23)、[apply_assertions](evidence_visibility.py#L781) | 结构修复、引文、时序、配对遮蔽及局部拒绝 |
| [materialize_memory](evidence_visibility.py#L978) | 实际选出的可见原文与版本 |
| [materialize_episode](episode_materialization.py#L94) | 扣留原因、可排序 CP 以及证据差分 |

回归位于 `tests/episode_construction/test_evidence_visibility.py`。EV-001 至 EV-006 覆盖晚报投影、时序、同源副本、检查对应判断、混合文书遮蔽和组包。EV-007 覆盖误嵌操作字段的修复、局部拒绝和原文投影。真实输出用于离线 Runtime 重放，原归档及回执留在本地私有目录。

## 历史开发入口与 VSCode

以下命令供旧版 Normalization、Lifecycle 和 Transition 实验复查。需要重新建立 V6 归档时，使用包含 V6 Construction 的本地开发环境，设置 `PDAC_CP_CONSTRUCTION_EXPERIMENT=1` 后运行 Discovery 与 CP Construction。现行 Visibility 以已完成的 V6 归档为输入。

在开发工作树根目录执行以下命令。本地 `.venv` 指向已验证的 Python 3.11 环境，`.env.local` 中的 `PDAC_EPISODE_PACKAGE` 指向已交付的脱敏病例包。可用 `--package` 指定另一份获准的交付包。主入口与证据可见性入口的 Development Profile 默认使用 Boyu 的 `deepseek-v4-pro-0813`，可用 `BOYU_MODEL`、`--model` 依次覆盖。模型、端点和 thinking 模式以能力表绑定。[能力表](../../config/episode_provider_capabilities.json)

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

Development 对病例和当前 SQLite 台账的累计请求数、tokens 记录用量并发出告警。原有 `--max-requests` 和 `--max-total-tokens` 现为 `--warn-case-requests` 和 `--warn-case-tokens` 的别名。默认单轮模型步骤不限，单次 HTTP 尝试限时 1,800 秒，每个逻辑请求最多 4 次尝试。根据实际组装后的消息估算输入，输出额度取已验证上限与上下文剩余空间中的较小值。供应商响应中没有明确金额和币种时，费用状态为 `UNKNOWN`。配置覆盖及回执说明见 [执行预算审计](../../docs/episode-v1.2/episode-execution-profiles-20261206.md)。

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
  --profile production \
  --package /absolute/path/authorized_deidentified_package \
  --output /absolute/path/new_private_pilot \
  --selection-file /absolute/path/private_selection.json

python -m scripts.cohort_construction.p2_checkpoint_harness.run_episode_live \
  --profile production \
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
