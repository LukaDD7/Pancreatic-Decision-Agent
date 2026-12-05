# CP Normalization v1.2 集成与迁移报告

日期：2026-12-04。分类：ENGINEERING；仅合成、离线验证。实现分支：`pdac/episode-v12-normalization-codex`。独立 review 前不合并。

## 版本与权威来源

- 实际远端默认分支 / 基线：`pdac/sequential-decision-agent` / `2f089a504c0dea16bb78df95aeb72d433d6a35d4`。
- 先完成[只读架构映射](architecture-map.md)，再消费 Kimi 冻结提交 `d58fa64ae133ef8fa4b4a9c88375586913c52e88`（[draft PR #7](https://github.com/LukaDD7/Pancreatic-Decision-Agent/pull/7)）。16 个依赖文件原样保留。
- 协议 `PDAC_DECISION_EPISODE_PROTOCOL_v1.2`，runtime schema `1.2.0`；规范化包 `0.1.1`，规范目录沿用 `configs/pdac_cp_normalization/v0.1/`。
- DQ、PH、Scope、JSON Schema、示例与验证用例只有冻结包这一份权威。生产 adapter 复用包校验器和 Scope resolver；不复制临床分类器或词表。
- Scope Profile 状态仍为 `PROVISIONAL_REQUIRES_PI_CONFIRMATION`。此次技术集成不把它升级为冻结研究方案或临床 Reference。

## 最终行为与迁移

原八槽中的 `domain-projection` 执行 CP Normalization。模型输出临床语义和获准证据句柄；软件派生域、身份、来源/版本及研究 Scope。`POTENTIAL_DECISION_OPPORTUNITY` 不产生 KEEP_CP。Scope context 不阻止独立 CP 判断；Episode context 关联不升级独立 CP。

`ConstructionInput` 和现有 pilot CLI 默认仍为 v1.1。显式 `ConstructionInputV12` 或录制 JSON 的 v1.2 `protocol_version` 才启用新契约。输入/Registry 不匹配直接拒绝；旧 `clinical_context` / `legacy_seeds` 不猜测转换为新 DQ。历史 v1.1 schema、Skill、规则及输出保持原样，不覆盖或重写。

离线录制回放入口：

```sh
python -m scripts.cohort_construction.p2_checkpoint_harness.run_episode_protocol \
  --input synthetic-input.json --output synthetic-new-output
```

录制输入明确指定 v1.2 协议，`data_origin` 使用 `SYNTHETIC`，并符合 `ConstructionInputV12.schema.json`。输出目录必须不存在。此入口消费录制响应，不调用模型。Live v1.2 目前只允许 `data_origin=SYNTHETIC`；正式患者执行需另行 review。原患者 pilot CLI 未切换版本。

回滚使用原 v1.1 输入及默认入口，新旧输出分目录保留。已经生成的 v1.2 对象不能重新标记成 v1.1；需要重新构建时使用新目录并记录来源及协议。不更改现有 EXTERNAL_OUTCOME_UNKNOWN 隔离、患者预算、原运行身份或历史账本。

配对合成迁移使用同一来源正文、同一 Discovery、固定 CP 裁定（NAT 为 context，根治路径终止为 KEEP）和同一 Lifecycle 尝试依据，分别在基线 v1.1 与最终 v1.2 源码执行：

| 观察量 | v1.1 | v1.2 | 原因 |
| --- | --- | --- | --- |
| Discovery / 环境候选 / 独立 CP 成员 | 1 / 2 / 1 | 1 / 2 / 1 | 未把规范化或 context 关联提升为独立 CP |
| 每个子项 anchor 数 | 2、2 | 1、1 | 子项仅保留自己的精确证据，父整段不再扩张进每个子项 |
| 带完整父引文的子项 | 2 | 0 | 父事件仍在 Discovery 中保存 |
| Episode context / 未分配候选 | 0 / 1 | 1 / 0 | 显式 context 关联进入同一尝试，不影响独立 CP 分母 |
| Transition / 严格时间通过 | 0 / 0 | 0 / 0 | 没有转换要求，也没有用语义候选替代缺失的时间证明 |

配对结果收录在 `acceptance.json` 的 `synthetic_migration`；这是工程反例，不是患者人数变化或临床正确性评价。

### 拆分与证据

冻结包每个 split 子项仅提供 `primary_question_id` / `evidence_refs`。生产 adapter 的身份依据为患者、已绑定发现事件、DQ、排序后的精确来源 anchor；因此两个子项拥有不同身份，组件重排与证据引用重排不更换身份。Scope Profile、理由、候选角色及组件位置均不参与身份分配。真实语义分类或引文范围变化可以改变身份，不能伪称跨版本临床同一性。

这与包的参考实现包含组件位置的算法有意不同；该参考算法没有进入生产持久化路径。反例验证了组件重排稳定性。父事件整段证据只保留在 Discovery/溯源中；子项仅解析自己选定的获准引文，不自动复制父段落。

**冻结契约限制**：子项没有自己的 role、phase、pathway relevance 或 certainty；adapter 只能继承父分类，不重新判断。运行溯源明确记录 `PARENT_CLASSIFICATION_INHERITED_NOT_REJUDGED`，后续模型实际输入用 `classification_basis` 解释继承范围，并要求逐子项独立判断。此限制尤其影响不同子问题需要不同临床阶段/表述功能的情况；本次不私自扩展冻结 taxonomy/schema，也不宣称这些子分类已由模型独立完成。需要更细子项分类时应修订包契约。

### 生命周期、时间与材料

同一有记录的根治意图管理尝试可包含多个 DQ/domain。程序分别保存独立 CP 成员、context 关联、仅提议关联及未解决边界。研究 Scope 用途不参与独立 CP 或 Episode 准入。Lifecycle 仍核验前驱、逐字依据及跨尝试冲突，保留重复项 lineage 与未定关系。

Transition 默认禁用，skip 回执记录零请求；启用时仍是下游分析。Temporal / Material 直接获得候选与证据，不依赖 Transition 产物。来源可用时间未知、获取位置未知、采集前依据不足或边界未核实时，严格预览继续阻断；环境候选及其临床语义保存。研究者预览和医生释放继续分离，本实现不创建医生任务或授予研究资格。

## 新发现的执行缺陷与回归

| 稳定编号 | 观察 / 根因 / 最小修复 | 必需反例与对照 |
| --- | --- | --- |
| EP12-LIVE-001 | 一批两个 `bind_candidate_quote` 工具调用并发分配句柄并写同一临时文件，可得到 FileNotFoundError 或不稳定工具反馈，恢复请求无法复用。首次异常在工具反馈，根因在规范化工具的有状态写入。仅此槽设置 `parallel_reads=1`，未改共享 Harness | `test_live_split_quote_tool_interruption_resumes_without_new_requests`：两条独立引文、两个稳定子身份；中断后恢复，完成请求/响应字节不变，新增请求为零 |
| EP12-AUTH-001 | 既有来源构建授权只接受 EPISODE11 前缀，新槽 wire 会在模型调用前拒绝。只在同一门禁加入 EPISODE12 前缀 | `test_v12_authorization_keeps_source_identity_contract_and_release_gates` 四组拒绝对照：患者、来源/配置、契约及正式释放限制；实际七请求 wire 阳性对照 |
| EP12-AUDIT-001 | 审计器硬编码 v1.1 Skill 名称及“CP/Episode/Transition 未运行”，会误述 v1.2 实际注入和合成调用。改为按配置选择版本，依据逐阶段结果说明状态，合成调用单独计数 | `test_live_wire_contract_seven_requests_and_optional_transition` 对实际合成 ledger、请求、Skill session 做审计，七次调用均正确识别，真实模型调用为零 |
| EP12-PILOT-001 | v1.2.1 基线的 LiveCase 缺少阶段停止入口，调用 `run(stop_after="discovery")` 得到 `TypeError`。现有任务持久化支持在同一配置下继续，CLI 增加 `--stop-after` 并保存对应阶段的结果快照 | `test_live_wire_contract_seven_requests_and_optional_transition`。连续运行对照完成七次合成请求。分段运行在 Discovery 后检查账本中只有两次请求，重开账本后继续至 Lifecycle，核对运行 ID、Discovery 快照和完成任务原样保留 |

架构映射的 EP12-MAP-001…006 及其根因、修复、回归在 [architecture-map.md](architecture-map.md) 登记。工程修复不作为模型认知提升或临床准确率改善证据。

## 必需合成用例覆盖

新增集成测试统一位于 `tests/episode_construction/test_normalization_v12.py`；`test_frozen_examples_flow_through_normalization_and_scope` 按包示例逐项参数化，其余名称如下。冻结资产测试保留 23 项；包包含 12 个 examples、22 个 indexed validation cases。

| 要求 | 实际覆盖 |
| --- | --- |
| 基线解剖可切除性 → DQ03 | `test_frozen_examples_flow_through_normalization_and_scope[EX01_BASELINE_RESECTABILITY]` |
| 报告到达无评阅 → evidence，非自动独立 CP | EX02 参数化 + `test_episode_multi_domain_context_and_no_transition_or_track_dependency` |
| NAT 减量 → DQ07 context | EX03 参数化 + `test_scope_is_non_destructive_and_candidate_role_matters`；后者还证明 Scope context 可以经独立裁定成为 CP |
| NAT 毒性与明确退出 → 分开 DQ07 / DQ12 | `test_split_scoped_evidence_and_stable_identity_under_reordering` 的 EX06；实际工具中断/恢复对照 |
| 仅 post-NAT scan → DQ08，非 DQ09 | EX04 参数化；冻结资产 `test_dq08_restaging_is_not_dq09_even_when_related` |
| 明确 post-NAT exploration 决定 → DQ09 | EX05 参数化 + 多域 Episode / 实际 wire |
| 身体优化导致延期 → DQ10 | EX07 参数化；EX11 split 对照 DQ07 / DQ10 |
| 中止探查 → DQ13 | EX08 参数化，不自动关闭 Episode |
| 病理结局 → DQ14 | `test_pathology_outcome_dq14_and_no_automatic_cp` |
| copy-forward 不自动成为新独立 CP | EX09 参数化 + 多域 Episode 中仅 context 关联 |
| 一个 Episode 多 DQ，无 Track / Transition 仍保留成员 | `test_episode_multi_domain_context_and_no_transition_or_track_dependency` |
| 未知边界 / 时间保留，时间未知阻断严格预览 | `test_unknown_boundaries_and_availability_never_delete_candidates`；`test_preacquisition_guard_moves_to_cp_without_relaxing_temporal_gate` |
| 子身份稳定，证据各自限定 | split 参数化两组、`test_parent_specific_evidence_and_current_request_entitlement`、实际引文工具与重放测试 |
| OTHER / UNCLASSIFIABLE、非法字段、证据权限 | EX10 / EX12、冻结资产正负对照、`test_model_cannot_output_runtime_metadata` 四组及定向修复测试 |
| 有效兄弟不重生成，修复只作用于失败父项 | `test_live_normalization_repair_preserves_valid_siblings_and_batch_permissions`、`test_local_revision_identity_is_parent_not_mutable_classification` |
| 旧契约不可冒充新契约、隔离不创建替代运行 | `test_new_contract_snapshots_and_legacy_contract_separation`、`test_live_v12_quarantine_prevents_any_new_run_or_files` |

这些响应是预先设定的合成语义，不是临床分类性能测量。既有 Episode、来源、时间、授权、预算、重放及隔离测试继续运行；没有只用新测试替代旧覆盖。

## 回归结果及边界

锁定兼容环境：Python **3.11.15**、Pydantic **2.14.4**、pytest **9.2.0**；项目锁文件未变。从基线提交的源码快照与最终工作源码快照执行相同测试选择，绕过本机不可用的旧 bytecode。合成测试临时私有目录使用既有 0700 权限要求；未读取患者文件。

| 范围 | 基线 | v1.2 工作分支 |
| --- | --- | --- |
| `--scope all` | 1116 passed，1 failed，98 subtests passed | 1173 passed，**同一项 failed**，98 subtests passed |
| `--scope layer1` | 214 passed，41 subtests passed | 214 passed，41 subtests passed |
| Episode + 资产（`--scope new`） | 基线 Episode 覆盖随 all 执行 | 143 passed；新增部分为 34 项集成 + 23 项资产测试 |

全量回归未全绿。两侧同一失败：`scripts/cohort_construction/p2_auto_checkpoint/tests/test_diagnostic_decisions.py::DiagnosticDecisionTests::test_inferred_choice_not_fabricated_fhir_order`。原因是源码快照没有测试依赖的未跟踪公共 FHIR schema `private/p2_auto_checkpoint_v0.1_20261024/standards/fhir.schema.json`，报 FileNotFoundError；不属于本次新增回归。未复制患者私有目录或改写测试来消除它。不能据此声称正式 FHIR/临床发布已通过。

所有回归在 socket connect 阻断下运行，阻断尝试为零、真实模型请求为零、研究资格授予为零、医生任务为零。v1.1 的 26 份 schema、8 份 Skill 及规则字节与基线相同；冻结资产与 Kimi 提交相同。新模块、生成器与新测试的 Ruff F 检查通过；旧文件中已有的未用 import/局部变量不作为本次全库 lint 通过声明。

## 交付证据与隐私

- [acceptance.json](acceptance.json)：去除机器绝对路径及原始 traceback 后的测试、兼容、隔离和隐私摘要；原始 pytest 回执留在本地，不提交。
- [contracts.sha256.json](contracts.sha256.json)：规范包全部资产、新 schema、各阶段实际有效提示及 Skill 字节 hash；区分 frozen prompt、transport adapter prompt、最终注入 body。
- [changed-files.json](changed-files.json)：相对默认分支基线的精确清单，分开 Kimi 16 文件和 Codex 集成文件。

只提交源码、公开规范、合成测试和工程报告。未执行患者模型调用；未读取或重放原 EXTERNAL_OUTCOME_UNKNOWN pilot；未重置预算、创建替代患者 run、生成医生任务或改变去标识化入口。内部测试运行的请求/来源持久化位于临时目录，不随代码提交。提交前执行既有 staged / full-history 安全检查，并检查新增内容的机器路径及凭证模式。此检查不能替代独立 review。

本次不修改 P1 提取、纳入规则或患者输出，未执行 P1 重跑，也没有可报告的队列人数迁移。后续仍需：独立代码 review、研究 Scope Profile 的 PI 确认、拆分子分类的契约限制评估、修复测试环境的 FHIR fixture，以及另行授权和审定的真实资料验证。当前 draft PR 不授予正式研究或临床发布资格。
