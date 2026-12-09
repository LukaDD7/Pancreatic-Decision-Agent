# Natural Sequential Decision Probe

## 开发实验入口

`decide`、`investigate` 和 `replay` 沿用 Episode Harness 已核验的开发交付及项目配置中的模型路由。`decide` 从冻结批次台账定位候选 Episode，校验交付版本、脱敏回执、原文许可区间和逐 CP 时间顺序。调查与重放重新核对原轨迹和同一份资料。Boyu 的 API 密钥由项目现有配置读取。

Batch 001 的 `NOT_RUN` 是当时的历史状态。`NSD-AUTH-001` 的最终修订删除了 Probe 专用的 `--authorization` 参数、常设审批 JSON 和单独的供应商许可文件要求。真实开发运行中的 `release_sha256` 由程序按已核验的资料范围、运行用途和模型路由计算。PI 本地审阅包仍按其交付用途使用。批次中需要重发或复核原文的候选按已有台账处理。

回归用例 `test_existing_development_delivery_covers_decision_replay_and_investigation` 使用虚构资料和替代传输，通过同一份开发交付完成决策、重放和调查，并验证只供本地 PI 审阅的资料和未核验来源不会触发派发。

## Batch 001 真实病例续跑

本次试跑固定每位患者的 Episode，各决策模型承接相同的 CP 和证据版本。DeepSeek 使用 `deepseek-v4-pro-0813`，GLM 使用 `z-ai/glm-5.3`，Kimi 使用 `kimi-k3.1-pro`。Boyu 对 Kimi 禁用显式思考的请求要求温度 0.6。GLM 首轮触及 4,096 token 上限后在独立运行键下用 16,384 重试。首次响应和重试的关联保存在私有计划，原始批次清单继续保留冻结状态。

传输结果未知时，`run_trajectory` 的 `resume_path` 可从经核验的首个中断 CP 发起独立续跑。续跑沿用已完成的原始对话前缀，严格核对待重试请求的原文、参数和历史。`transport_resume` 保存先前轨迹、失败请求和失败回执的摘要。读取完成的续跑时，程序回查先前的成功回执及中断记录。

SCALE-06 的 `reissue_scale06` 按 `R1B-006` 已核对的删除区间生成新来源版本，逐个平移 Kimi Harness 的原许可区间。原字段中其余文字、候选 CP 的对应关系、时点和未释放的区段有父版本可查。脱敏交付、逐 CP 核验、派发输入及运行计划保存在 `private/natural_decision_probe/reissues/SCALE-06-r1b-address-tail-v1/`。模型只接收新版本中派发输入包含的许可证据。

## 三种 Episode Harness 交叉回放

`reissue_scale06(..., source_key=...)` 支持将同一项已核验的删除应用于同一患者、同一开发交付下其他已选定的 A1 Harness。程序逐一核对原始来源身份、版本和正文摘要，再在父回执许可范围内平移原文区间。

`narrower_projection_resets` 根据后续可见性回执核对实质原文的撤回。后续回执明确扣留该来源时，`freeze_turns` 按当前许可重开对话。未找到对应扣留依据的原文差异保留待核。核验台账中的 `context_reset_checkpoints` 标记分段回放位置。

三来源补跑的计划、核验台账、模型请求及响应保存在 `private/natural_decision_probe/`。研究者可按 `crossed-harness-a1/verification.json` 中的 `source_run_key`、计划摘要和轨迹路径复核各组合。涉及病例原文的回放材料和个案时间核验脚本随私有交付保存。

## Batch 001 决策契约配对复现

在仓库根目录使用既有 Python 环境、Boyu 配置和私有 Batch 001 材料。默认历史 ZIP 为 `private/natural_decision_probe/exports/BATCH_001_CROSSED_A1_RESULTS_AND_INPUTS.zip`。如已从该 ZIP 提取原始运行回执到新的私有目录，用 `--baseline-material` 指定该目录。历史系统提示从原有 PI 审阅包读取并校验固定摘要。

```bash
# R1a 旧契约。输出到独立目录，再现原请求设计
python -m scripts.cohort_construction.natural_decision_probe.crossed_replay \
  --contract r1a --output private/natural_decision_probe/reproduce-r1a --execute

# PI 修订契约
python -m scripts.cohort_construction.natural_decision_probe.crossed_replay \
  --contract v2 --output private/natural_decision_probe/reproduce-v2 --execute --workers 18

# 将 PI 包中的 scope-review.json 用作预先核对的研究适用性记录
python -m scripts.cohort_construction.natural_decision_probe.crossed_analysis \
  --output private/natural_decision_probe/reproduce-v2 \
  --scope private/natural_decision_probe/reproduce-v2/scope-review.json
```

省略 `--execute` 时只校验旧轨迹，并冻结派发输入、请求配置、系统提示和 Schema diff。复现固定的是请求设计。供应商再次生成的模型响应可能不同。R1a 原响应仍在历史 ZIP 内。旧 Schema 文件依据原始 Prompt 的字段要求整理，用于比较结构。真实请求一直使用原有供应商 JSON 输出设置。

新版保留原始回复进入同一 Episode 的后续历史。在分析视图中，程序仅对可以按当前许可证据唯一确定的引用做局部修复，完整记录引用原值、修复结果和不可核实项。原始请求、响应、轨迹和分析更正各有独立记录。跨模型分析在同一患者、Episode Harness、CP 和证据版本内配对。上下文重置点在行动变化表中标记，且有独立适用性记录。

`crossed_package` 可将已完成的私有运行及历史 ZIP 生成 PI 讨论包，并逐文件复验 SHA-256。病例资料、原始模型响应、适用性逐点记录和包含这些内容的分析一并保存在私有目录。
