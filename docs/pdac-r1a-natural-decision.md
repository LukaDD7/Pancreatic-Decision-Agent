# PDAC Clean Core · R1a Natural Decision

R1a 从 `pdac/layer23-clean-core@992bca9` 实现 v2.1 的 B1/Z0 开发基线。一次 CP 执行对应一次独立的临床判断。回放采用 R0 已验证的两个冻结开发 Episode。

## 运行和接口

- `Environment.full_input(label)` 复用 R0 的来源绑定、许可区段和原文核验。程序交叉核对 Layer 1 已发布的原始决策时间和精度。首次许可的同一批来源按 Layer 1 证据身份排序后编号。程序用当前包及此前已发布的来源增删索引恢复编号，因此独立运行后续 CP 无须打开其他 CP 的许可原文包。当前输入仅列出在该 CP 可读的来源。 [R0 Environment](../pancreatic_agent/sequential_environment.py)
- 实际首轮请求有两条消息。`system` 是固定临床任务和三种 Mode 的定义。`user` 只有 `decision_time`（`original`、`precision`）和 `history`（来源短句柄、文书类型、已发布的检查时间及逐段许可原文）。程序在每个 CP 建立新的无状态 Chat Completions 请求，由同一份可编辑提示提供任务。 [System Prompt](../config/pdac-r1a-system.md)
- 模型返回 `mode`、`assessment`、`actions`（各含 `action`、`reason`、`sources`）、`next_step` 和 `conditions`。程序检查结构和 `sources` 在当前请求中的许可，保留自由文本的临床表达。局部问题按具体字段或数组项目反馈，程序只合并指定位置的订正值并保留有效引用。验证仍失败时，原始回复和订正草稿留在该 CP 的回执中。 [Natural Decision](../pancreatic_agent/natural_decision.py)
- 入口沿用项目 Boyu 凭据加载器。`run.json` 绑定 Episode、Prompt、代码和推理配置。每个 CP 保存实际消息、未改写的响应正文、供应商用量、HTTP 尝试及 `result.json`。运行目录使用 `0700`，回执文件使用 `0600`。 [运行入口](../scripts/run_pdac_r1a.py)

```bash
.venv/bin/python -m scripts.run_pdac_r1a "$R1A_SCALE03_RUN" "$R1A_SCALE06_RUN" \
  --output private/r1a-replay-01 --execute
```

两个位置参数指向已发布的 Layer 1 Visibility 运行目录。仅运行一个 CP 时传一个目录并加 `--checkpoint CP03`。VSCode 使用 **PDAC R1a · Natural Decision 单 CP**，为每次执行指定新的私有目录名。 [VSCode 调试配置](../.vscode/launch.json)

## 真实回放

本轮固定使用 Boyu `deepseek-v4-pro-0813`，`temperature=0`、`max_tokens=4096`、`thinking=disabled`，返回 JSON 对象。先用一条合成请求验证该设置。真实回放的原始回执和逐 CP 对照阅读记录保存在授权工作区的 `private/pdac-r1a-natural-decision-20261208`。

| Episode | CP | Mode | 许可来源 | 原文字符 | 输入 tokens | 输出 tokens |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| SCALE-03 | CP01 | `ADVANCE` | 15 | 10,997 | 17,839 | 549 |
| SCALE-03 | CP03 | `HOLD_FOR_EVIDENCE` | 19 | 16,776 | 22,752 | 797 |
| SCALE-03 | CP04 | `HOLD_FOR_EVIDENCE` | 21 | 18,745 | 26,120 | 680 |
| SCALE-06 | CP01 | `ADVANCE` | 102 | 9,970 | 28,804 | 657 |
| SCALE-06 | CP02 | `HOLD_FOR_EVIDENCE` | 240 | 18,331 | 56,503 | 798 |
| SCALE-06 | CP03 | `HOLD_FOR_EVIDENCE` | 240 | 18,275 | 57,316 | 768 |
| SCALE-06 | CP04 | `HOLD_FOR_EVIDENCE` | 241 | 18,322 | 57,435 | 535 |
| SCALE-06 | CP05 | `HOLD_FOR_EVIDENCE` | 245 | 23,209 | 62,140 | 1,039 |

8 个有效响应均报告 `deepseek-v4-pro-0813`，共 328,909 个输入 tokens 和 5,823 个输出 tokens，模型首答均通过结构和来源校验。SCALE-03 CP02 沿用 R0 的待核状态。SCALE-06 CP05 首次执行出现两次连接错误，未取得模型响应或用量。独立补跑的请求正文与两次原请求一致，原始失败回执单独保留。供应商对 7 个响应报告了 256 个缓存输入 tokens，每个 CP 的实际请求都包含该时点的完整许可病历。

## 开发观察

- 两个 Episode 都从推进变为补证，其中一次变化与既往分期和治疗史首次可读相伴，另一次与新可读的围术期风险证据相伴。模型把同一时点的影像、病程及检查结果联系起来，有时也从计划或表单文字推断了流程完成情况，值得回查原文。
- SCALE-06 CP02 到 CP03 只撤回 56 个原文字符，没有新增许可原文。两次模型输出都保留主要阻断问题，后一次减少了仍有许可依据的其他评估行动。末次 CP 仍为 `HOLD_FOR_EVIDENCE`，模型吸收了一项新可读的阴性检查结果，并引入更多需要解决的不确定项。
- 自然语言条件能表达继续推进、延期或转向的具体情形。部分输出加入多个可能影响决策的问题，何时需要全部解决、哪些可并行处理或随访，仍有待专家判断。接近术中语境的 CP 也提出了动作时机和固定临床任务适用性的复核问题。
- 单 CP 输入 17,839–62,140 tokens。SCALE-06 CP02 到 CP03 的片段数由 1,600 增至 1,653，输入增加 813 tokens。原文字符与实际序列化请求的用量需同时记录。

这些观察用于提出可核验的研究问题。独立临床复核尚未进行，逐 CP 的出处对照、动作和条件见私有 `review.md`。

## 验证

全库 676 项测试通过。R1A-001/002 核对同一冻结 Episode 的句柄、单 CP 材料及原始时间精度。R1A-003 用合成 HTTP 响应验证实际入口的 CP 隔离和局部订正。R1A-004/005 对照未解决引用的放行阻断和瞬时 HTTP 错误的同请求重试。 [环境和入口回归](../tests/episode_construction/test_sequential_environment.py) · [修复与重试回归](../tests/episode_construction/test_natural_decision.py)
