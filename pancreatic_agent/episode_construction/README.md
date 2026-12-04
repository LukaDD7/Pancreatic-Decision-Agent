# PDAC Decision Episode Construction v1.1

本包提供回顾性 Episode 候选构建及真实模型适配。Protocol `v1.1`，Schema / Registry `1.1.0`（未发布草稿），CP Skill `1.1.2`，其余七阶段 Skill `1.1.1`。研究操作定义见[协议](../../docs/research/PDAC_DECISION_EPISODE_PROTOCOL_v1.1.md)，交付状态和真实运行限制见[实施报告](../../docs/research/PDAC_EPISODE_V11_IMPLEMENTATION_REVIEW_20261204.md)，必需反例见[回归登记](../../docs/research/PDAC_EPISODE_V11_REGRESSION_REGISTER_20261204.md)。v1.0 文档及导入提交只读保留。

临床判断为 **AGENT_PROVISIONAL**。程序校验与调用审计为 **ENGINEERING**。独立医生 Reference 为 **INDEPENDENT_CLINICAL**，本包不自动产生该 Reference、医生任务、正式资格或严格历史回放许可。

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

真实阶段为 Source Inventory → Discovery → Domain Projection → CP Adjudication → Episode Lifecycle → Transition → Temporal Eligibility → Research Material Projection。有对象阶段执行实际请求；无对象阶段保存具体跳过原因；前置调用中断不计作无对象。

## 真实入口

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
