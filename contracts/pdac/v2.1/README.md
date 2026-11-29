# PDAC v2.1 契约包

本目录是协议 v2.1 的交换契约。`pancreatic_agent/contracts/pdac_v21/` 中 Pydantic 2 模型是字段的唯一人工编辑来源；`schema_generator.py` 生成 Draft 2020-12 Schema、字段清单、对象依赖索引及 wheel 内镜像资源。不得手工修改生成文件。

## 校验边界

入口依次为：限制字节大小并拒绝无效 UTF-8、重复 JSON 键及 NaN/Infinity；标准 JSON Schema 与严格 Pydantic 校验；独立跨对象语义核验；真实研究审核和冻结门禁。结构 PASS 不等于来源、时间、Episode、转换、临床参考或统计分母有效。

所有版本化对象区分 `content_sha256`、字节 hash、原文 hash 与许可正文 hash。`content_sha256=null` 表示尚未封存。临床 `checkpoint_id` 与 LangGraph `runtime_checkpoint_id` 是不同对象。`StageResult` 的技术状态不使用 ADVANCE/HOLD_FOR_EVIDENCE/REDIRECT，也不允许失败单位继承上一单位 `output_ref`。

`TaskContract.time_boundary_status=REVIEW_REQUIRED` 用于保留旧资料的原始时间界限、精度和待核状态，此时 `time_boundary=null`。该状态只支持候选迁移；快照条目保持待核，不得通过补日期零点、虚构 timezone 或把报告/审核时间改名来形成正式可用性。精确界限仍使用带 timezone 的 ISO 时间。

## 冻结与数据性质

`freeze_registry.json` 只登记实际状态；当前临床及统计未冻项保持 `DRAFT`，未填任意阈值。`dictionaries/clinical_draft.json` 不提供缺失即阴性等默认临床值。合成对象必须标为 `SYNTHETIC`，真实专家意见只能来自真实分配与提交。旧 Schema 由旧解码器只读处理，跨版本须显式迁移并保存原件及回执。

## 消费者

- Harness 适配：证据、CP/Episode、转换、快照、Delta E 与许可包。
- 序贯运行：TaskContract、ReplayInput、Memory、DecisionPlan、条件承诺和运行回执。
- 医生端：当前 CP 的 FHIR/单文件 HTML、重复对象表单及版本化响应。
- 反馈与 RSI：独立核验、受限修复、固定评价器和修改验收。
- 统计：冻结分母、患者等权、零分母 NA 和患者配对 Bootstrap。

生成一致性检查：`.venv/bin/python -m pancreatic_agent.contracts.pdac_v21.schema_generator --check`。
