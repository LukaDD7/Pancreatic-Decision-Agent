# PDAC RSI 外部开发实验参考包

本目录对应另一组开发实验，作为本仓库下一轮实验设计的参考；上游运行代码与冻结结果保持原有定义。

- `EXPERIMENT_REPORT.md`：去标识报告、三组对照、容量失败与版本决定。
- `results_summary.json`：结构化聚合结果。
- `versions/`：S0和两个有效经验版本的通用内容。
- `code/pdac_rsi_code/`：时间限定证据、文件Memory、Actor loop、内容寻址版本、历史门控及回退机制。
- `code/clinical_judge/`：冻结条目独立评价、来源与结果校验。
- `code/v3_*.py`：提案、临床节点评价、Memory消融、匿名成对复核和完整重放。
- `source_manifest.json`：逐文件SHA256和公开投影范围。

运行时和独立评价代码保留原文件内容；v3_clinical_round.py公开投影移除了病例专属参考构建及批处理入口，保留通用探针与逐条评价函数。原始hash与导出hash分别登记。代码包含原环境的默认路径与原文件命名。研究API的配置、密钥、锁文件与真实数据未收入。本目录用于审阅机制及运行合成测试，真实回放需要原许可数据与自有API配置。请先阅读代码再主动配置任何网络调用。

## 无网络合成测试

在本目录的 `code/` 下运行：

```bash
python -m unittest pdac_rsi_code.tests.test_runtime clinical_judge.test_client
```

这些测试使用临时目录、合成证据和模拟供应商，不调用真实模型。实验驱动脚本是需要明确配置后才运行的独立入口。

## 版本解释

版本记录中的max_facts=18保留原版本身份；runtime revision7在执行时去除该限制，以6500-byte总记忆预算约束运行。代码和版本hash保留各自原貌。V3独立临床评价与历史Registry.gate分别存在，逐层解释见实验报告。

合成验证：上述命令共42项测试通过；Markdown链接和git diff --check通过。
