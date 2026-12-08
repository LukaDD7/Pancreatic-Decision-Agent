# PDAC Clean Core · R0 序贯证据环境

R0 从新版 Episode Harness 的已提交基准 `65ff4e5` 建立。运行范围是一个 `DEVELOPMENT_PROVISIONAL` Layer 1 Episode。开发回放以该次运行的许可范围为准。

## 实际输入与接口

- `Environment(run)` 读取 `research/episode.json` 的 `provisional_order` 和 CP 状态。它用 `evidence_comparisons` 的相邻 CP 对核对已发布顺序。待核 CP 保留状态与原因。运行入口按此顺序将上一实际回放成功的 CP 作为状态前驱。单独运行后续 CP 时由调用方指定实际前驱，程序核对该 CP 可运行且在已声明顺序中更早。
- 程序读取当前 CP 和状态前驱的 `memory/CPxx.json` 和 `research/CPxx/evidence-state.json`。它核对包 hash、原文许可区段、原文逐字内容，并根据 `run-manifest.json` 绑定归档的 `sources.json`、`handle_bindings.json` 和 `ingress_receipt.json`。支持核对解压后的原始 JSON 字节。复用 Layer 1 的来源身份绑定、规范摘要和区间减法。
- `model_input()` 返回 `checkpoint`、`added`、`revised`、`withdrawn`。首次返回全部许可原文。后续按实际前驱比较原文坐标，主动输入本次新许可的字符。同一来源部分撤回时，`prior_text_withdrawn` 标明该来源的历史原文需要重新读取。完整撤回只交付来源句柄。重新许可的范围相对于实际前驱重新计入，原文版本替换分别记录新旧范围。
- `search_evidence(query)` 在当前许可片段内按字面检索，最多返回 10 个来源，每个来源提供首个命中及其原文上下文。`read_source(source)` 返回该来源所有当前许可的原文片段。工具绑定到当前患者及 CP，参数只接收查询或短句柄。句柄按已发布的首次许可顺序分配，同批按 Layer 1 证据身份排序。同一冻结 Episode 可从当前包和此前发布的来源增删索引恢复该编号。坐标、归档标识、版本和摘要由程序维护。
- `full_input(label)` 返回当前 CP 原始决策时间及其发布精度，以及该 CP 的全部许可来源原文。它可独立执行，完整回放和单 CP 执行使用同一套句柄。详见 [R1a Natural Decision](pdac-r1a-natural-decision.md)。

## 区段对照

Layer 1 的 `evidence_comparisons` 仅记录证据及投影版本集合，单凭该字段无法恢复增量原文。真实 `SCALE-06` 的 CP02 → CP03 被列为两项修订。逐字符核对显示这一步新增 **0** 字符、撤回 **56** 字符，两项修订均只发出重新读取提示。

合成回归使用 Layer 1 的实际物化函数。区段扩大、缩小、整项撤回后再许可以及原文换版均按已发布坐标验证。仅重新分段会改变投影版本，许可字符增量为零。同一句从文书中的一个位置改为许可另一个位置时，投影版本可保持相同，R0 仍会记录此前区段撤回和当前区段新增。问题及回归编号见 [测试文件](../tests/episode_construction/test_sequential_environment.py)。

## 真实回放 · SCALE-03

来源为 `SCALE-03-p97dckmz` 的原始 Visibility 运行。CP02 保留 `HELD / CONSTRUCTION_CANDIDATE_UNRESOLVED`。字符数按同一来源版本的许可坐标去重，单位为 Unicode 字符。

| 当前 CP | 实际前驱 | 累计许可来源 | 累计许可字符 | 新增 / 修订 / 完整撤回来源 | 新许可字符 | 撤回字符 |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| CP01 | 首次 | 15 | 10,997 | 15 / 0 / 0 | 10,997 | 0 |
| CP03 | CP01 | 19 | 16,776 | 4 / 3 / 0 | 5,779 | 0 |
| CP04 | CP03 | 21 | 18,745 | 4 / 1 / 2 | 3,586 | 1,617 |

下表引用冻结 R0 回执中的来源编号。本版统一编号时，首次许可的同批来源按绑定身份排序。

| 工具对照 | CP01 | CP03 | CP04 |
| --- | --- | --- | --- |
| 历史来源「资料 1」 | 主动输入，可读 | 按需读取 | 按需读取 |
| 撤回来源「资料 18」 | 无许可 | 可读 | 无许可 |
| 未来来源「资料 20」 | 无许可 | 无许可 | 可读 |

独立逐字符对照比对了 `SCALE-03` 和 `SCALE-06` 的 8 个 CP，核对累计范围、增删字符、每个来源的 `read_source` 返回及实际准备交付的增量原文。全库 671 项测试通过。完整 `SCALE-03` 回执包含每个 CP 的 `environment_input`、检索原句及实际返回，留在 Git 忽略的私有目录。[逐 CP 私有回执](../private/r0-scale03-replay.json) · [核验摘要](../private/r0-verification.txt)

## 运行与调试

```bash
.venv/bin/python -m scripts.run_pdac_r0 /path/to/visibility/run
.venv/bin/python -m scripts.run_pdac_r0 /path/to/visibility/run \
  --read '资料 1' --search '胰腺' --output private/r0-replay.json
```

终端输出 CP 状态和数字摘要。指定 `--output` 时限定写入新文件，原文字段和工具探针结果写入权限为 `0600` 的回执。单 CP 检查用 `--checkpoint CP04 --state-predecessor CP03`。归档移动后用 `--archive` 指向摘要一致的归档副本。VSCode 选择 **PDAC R0 · 许可原文序贯回放**，在 `Environment.checkpoint` 或工具方法内检查本次输入与返回。

当前已验证的是 Layer 1 的开发许可与 R0 交付一致。临床可用时点、待核来源和正式历史回放资格仍由 Layer 1 及相应研究流程处理。缺少已绑定归档、许可区段或可核对的状态前驱时，R0 会报告受影响的回放。
