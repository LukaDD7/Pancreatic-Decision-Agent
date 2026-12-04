# PDAC Decision Episode Construction v1.0

**[ENGINEERING]** 本包提供唯一新增的离线研究构建路径。版本为 `PDAC_DECISION_EPISODE_PROTOCOL_v1.0` / Schema、Registry、Skill `1.0.0`。它承接本地录制响应或脱敏历史资料，输出可审计的候选、生命周期、关系和时间材料预览。本轮不启用真实模型、不创建医生任务、不授予研究资格。

临床操作定义见 [协议](../../docs/research/PDAC_DECISION_EPISODE_PROTOCOL_v1.0.md)，新旧责任映射见 [迁移说明](../../docs/research/PDAC_DECISION_EPISODE_MIGRATION_v1.0.md)，缺口与验收边界见 [问题清单](../../docs/research/PDAC_DECISION_EPISODE_ISSUES_v1.0.md)。

## 入口

从仓库根目录使用已存在的 Python 环境；无需安装依赖或联网。

```bash
.venv/bin/python -m scripts.cohort_construction.p2_checkpoint_harness.run_episode_protocol \
  --input /absolute/path/construction_input.json \
  --output /absolute/path/brand_new_output
```

历史预投影模式：

```bash
.venv/bin/python -m scripts.cohort_construction.p2_checkpoint_harness.run_episode_protocol \
  --history-package /absolute/path/PDAC_v2.1_Layer1_逐对象资料包_20261203 \
  --output /absolute/path/brand_new_history_projection
```

`--output` 必须不存在；历史模式拒绝把输出放入输入资料包内。`--registry` / `--skills-root` 可显式选择本地版本，但版本不一致或 mandatory Skill 缺失会阻断。入口没有模型 SDK、HTTP transport 或自动重试模型请求。

## 数据及职责边界

| 组件 | 输入与输出 | 权威范围 |
| --- | --- | --- |
| `semantic.py` | DiscoveryStatement、ClinicalContext、CPAdjudication、LifecycleProposal、RelationJudgment、ModelCandidate | 临床语义提议；未知允许保留 |
| `runtime.py` | SourceRecord、BoundAnchor、VerifiedTime、Opportunity、RecordedResponse、ConstructionInput、Receipt | 内部身份、来源版本、许可、时间、迁移、回执 |
| `binding.py` | source/candidate handles ↔ 内部对象；逐字引用 ↔ 原文字符区间 | 确定性唯一解析，不认定临床意义 |
| `registry.py` | 唯一 JSON 规则源；通用条件解释器；实际读取四个 Skill | 规则版本和来源字节验证；没有另一个 Python 临床词表 |
| `pipeline.py` | 全部八个阶段及逐对象错误承接 | 组织、校验、状态更新；语义来自录制响应 |
| `history.py` | 旧审计包 → 显式字段适配、旧候选种子、迁移和双 hash 域 | 只读导入，不能当作新临床识别 |
| `schemas/*.json` | Pydantic 导出的八份 JSON Schema | 与代码一致性由回归测试约束 |

模型接口只暴露任务所需的临床语义和不透明句柄。`patient_id`、`checkpoint_id`、路径、hash、来源版本台账、授权和运行状态由程序保存；`assert_model_surface()` 递归拒绝工程字段进入生成的模型输入。

Clinical Evidence 保存阳性/阴性/无法判断/未提及/未知的提议，CP 分别保存证据变化、管理变化及机会独立性。Problem Track 的名称由 Agent 指定，程序分配 ID；名字一致仍只是暂定语义身份，不是独立临床真值。

## 本地录制响应

`ConstructionInput.schema.json` 是唯一入口格式。患者别名仅允许 `SCALE-XX` 或 `SYNTHETIC-*`；源文书必须绑定同一患者。示例构造方式见 `tests/episode_construction/test_protocol.py` 的 `source()`、`statement()`、`keep()`、`lifecycle()`、`relation()`。

录制响应按阶段提交 JSON 数组：

| `RecordedResponse.stage` | 每行 Schema |
| --- | --- |
| `discovery` | `DiscoveryStatement` |
| `cp-adjudication` | `CPAdjudication` |
| `episode-lifecycle` | `LifecycleProposal` |
| `transition` | `RelationJudgment` |

每份响应保留完整 `response_text`、来源类别、model、run_id、声称的 prompt hash。未知元数据用 `MISSING`。程序保存原始 UTF-8 文本 hash、解析结果和拒绝原因；不把解析后的对象冒充原始响应。

定向修订必须声明 `replaces_response_sha256` 与 `target_handles`，只能替换指定条目。过期前身、重复句柄、越界修订或未声明冲突均保留错误记录；不会采取最后一行覆盖。Discovery 的修订也不能删除无关表述。精确输入副本只合并身份及计次，原始响应不删。

四个 Skill 均由 `run_construction()` 实际读取。回执包括 Skill version/hash/loaded、Registry version/hash、精确构造 prompt 的 UTF-8 hash、模型输入 hash 和承接输出 hash。`loaded=true` 只证明本地入口加载；历史模型是否消费这份 Skill 为 `NOT_ATTESTED_BY_OFFLINE_REPLAY`。没有真实模型请求时不得作相反声明。

## 产物与消费者

单例输出 `construction.json`；普通录制模式另存 `model_inputs.json`。历史模式不另复制全量模型输入，保留输入来源指针。

`construction.json` 包含来源目录、全部发现表述、证据、GoalCourse、机会候选、Problem Track、Episode、显式 membership、未分配候选、未定边界、关系、材料预览、响应日志、阶段回执和问题。机械失败不会删除候选；未定关系不会删除节点。

历史汇总文件包括 `offline_summary.json`、`migration_lineage.json`、`import_issues.json`、`source_hash_domains.json`、`input_manifest.json` 和中文报告。`legacy_seed_new_dispositions` 以旧 CP 种子为分母；`all_candidate_dispositions` 以全部新候选为分母。规则命中数、保留数和候选变化均不表示准确率。

所有 `materials` 都是研究者时间预览，始终 `doctor_release=false`。正式 FHIR/HTML 及旧 Layer 2 `EpisodeHarness` 释放对象不在此处自动产生；研究资格、冻结表单、遮蔽策略和独立审定缺口不能由类型转换补齐。

构建阶段可以读取该患者全部已获准的回顾性来源，用于发现和边界重建；这不证明录制 Agent 在评价某个早期时点时没有接触未来信息。严格材料预览单独检查来源版本、已核验的可用时间和 CP 界限。未知可用性会阻断预览并输出空内容。不得把 `model_inputs.json` 作为医生按时点评价资料。

## 离线验收

```bash
.venv/bin/python -m scripts.cohort_construction.p2_checkpoint_harness.check_episode_protocol \
  --scope new --report /absolute/path/new_synthetic_receipt.json
```

`--scope harness` 额外执行既有 Harness 测试；`--scope all` 再加入 Layer 1 边界和研究 Transition 回归。报告文件必须全新。检查器关闭 pytest 插件自动加载，并拒绝 socket connect/create_connection/connect_ex；不连接模型。项目源码直接编译，避免读取或修补旧 `.pyc`；本机 LangGraph 缓存绕行仅作用于测试进程，不改变生产实现。若本地依赖读取阻塞，应记录环境未完成，不能声称测试通过。

测试的语义输入是脚本构造的控制条件。通过只证明所测程序契约，不证明 Agent 识别能力、临床正确性、召回率或最终研究资格。NAT 共识原文、真实来源首次可用时间及新协议病例语义裁定仍见问题清单中的 `MISSING`。
