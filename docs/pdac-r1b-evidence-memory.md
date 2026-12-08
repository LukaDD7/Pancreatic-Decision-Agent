# PDAC Clean Core · R1a.1 与 R1b 开发报告

本轮从 `0889ca1` 继续实现临床原文呈现、Evidence Memory 和三种回放条件。Boyu 实际调用在一个合成 Episode 的四个 CP 上完成了三条件复验。三种条件的 Mode 相同，E-Sequential 在 CP02–CP04 的 Decision 仍把已可读的既往病理和治疗史列作待获取。两个真实 Episode 的 8 个可运行 CP 已完成本地原文核对，本轮真实病例模型对照仍待授权。

## 实现与模型接口

| 阶段 | 代码职责 | 模型可见内容 |
| --- | --- | --- |
| R1a.1 | R0 核定许可和原文坐标后，Renderer 合并重叠或相邻的许可坐标，用同一文书式布局生成累计病史、原文增量和检索返回 | 独立一行的 `资料 12`、文书类型、观察时间及逐字原文。观察时间缺失时显示「未知」。坐标不连续时标明「原文区段不连续」 |
| R1b.1 | Evidence Agent 识别临床上有意义的原文。程序绑定逐字引文、定位坐标、去重、复核既有证据权限并保存前后快照 | 决策时间、已有 E、当前全部许可原文或 Evidence Delta。模型提交 `{"evidence":[{"source":"资料 12","quote":"…"}]}`。必要时用 `time` 照录标题中的观察时间以消歧 |
| R1b.2 | Decision 根据当前 CP 和分配条件判断。程序校验输出结构及其引用的来源短句柄，并保存原始回复、订正和工具回执 | Natural 获得许可病史原文，E 条件获得 `source`、观察时间和逐字引文。三条件共用三种 Mode，并返回 `mode`、`assessment`、`actions`、`next_step`、`conditions` |
| R1b.3–4 | 单入口构造三个条件，核验许可记录与回放范围是否一致，保存每次请求和使用量。根据实际失败修正提交格式、句柄呈现和订正输入 | `search_evidence(query)` 用短关键词字面检索，每个返回来源展示首个命中附近的许可原文。`read_source(source)` 读取该来源的全部当前许可原文 |

Renderer 仅消费 R0 已核验的字符范围。程序在同一来源版本内恢复连续原文，每段文字均可通过来源短句柄和原文坐标回查。Decision 的临床提示和 Mode 定义沿用冻结的 R1a 提示。三条件都增加同一段按需检索说明，使用同一份检索契约。 [R0 Environment](../pancreatic_agent/sequential_environment.py) · [Renderer](../pancreatic_agent/clinical_context.py) · [Decision Prompt](../config/pdac-r1a-system.md)

`Evidence` 记录来源、观察时间、逐字引文与内部锚点。程序补全可确定的观察时间，对同一文书内重复的逐字原文保留候选位置，多个文书身份仍有歧义时给出当前许可上下文。对失败引文给出重读或短关键词检索指引，已绑定条目可继续使用。上一 CP 的同 Episode 证据逐条按本 CP 坐标复核。许可已撤回的原文在请求生成前扣留，回执记录扣留条目。仍获许可的旧临床观察可以和后续观察同时保留。 [Evidence Prompt](../config/pdac-r1b-evidence.md) · [Evidence Memory](../pancreatic_agent/evidence_memory.py) · [原文工具](../pancreatic_agent/evidence_tools.py)

这些接口把临床判断和工具使用交给模型，把字符、权限、持久化和审计留给程序。 [Effective Context Engineering](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents) · [Writing Effective Tools for Agents](https://www.anthropic.com/engineering/writing-tools-for-agents) · [Building Effective Agents](https://www.anthropic.com/research/building-effective-agents) · [Harness Engineering](https://openai.com/index/harness-engineering/)

## R1a.1 逐字核对与模型配对

用冻结 R1a 的实际请求、Layer 1 区段及来源档案做了本地配对。下表的原文字符按同一来源版本的许可坐标去重。8 个 CP 的累计原文、Evidence Delta、来源、观察时间和 `read_source` 原文均逐字核对。SCALE-06 CP02 的 User Message 字符减少 77.9%，序列化该消息的 UTF-8 字节由 271,814 降至 107,552。CP02 → CP03 新增 0 个字符，撤回 56 个换行符。

| Episode | CP | 许可原文字符 | 旧 JSON User Message 字符 | 新文本 User Message 字符 |
| --- | --- | ---: | ---: | ---: |
| SCALE-03 | CP01 | 10,997 | 64,102 | 18,134 |
| SCALE-03 | CP03 | 16,776 | 75,287 | 24,638 |
| SCALE-03 | CP04 | 18,745 | 88,773 | 28,152 |
| SCALE-06 | CP01 | 9,970 | 104,514 | 23,260 |
| SCALE-06 | CP02 | 18,331 | 203,080 | 44,790 |
| SCALE-06 | CP03 | 18,275 | 207,367 | 45,317 |
| SCALE-06 | CP04 | 18,322 | 207,744 | 45,414 |
| SCALE-06 | CP05 | 23,209 | 220,996 | 51,420 |

在合成 CP01、CP02 上用冻结 R1a 提示和原来的无工具接口配对。四份回复均首答通过校验，各自返回 `HOLD_FOR_EVIDENCE`。CP01 的两份回复均把知情同意当作拟行流程，CP02 的两份回复均识别既往病理、新辅助治疗和未能排除肺转移的会诊。两种呈现对并行管理和复核动作的表述各有差异。输入 token 合计减少 37.0%，单次请求耗时和供应商缓存命中随请求变化。

| 合成 CP | 输入 tokens JSON → 文本 | 输出 tokens JSON → 文本 | 请求耗时 JSON → 文本（秒） |
| --- | ---: | ---: | ---: |
| CP01 | 4,672 → 2,986 | 602 → 556 | 16.9 → 16.4 |
| CP02 | 5,134 → 3,195 | 730 → 617 | 35.3 → 34.2 |

真实病例的上述字符比较是本地结果，实际 R1a.1 token 配对来自合成 CP。冻结的无工具 B1/Z0 结果在原目录保留。 [R1a 开发报告](pdac-r1a-natural-decision.md)

## R1b.3 先导机制比较

三条件使用同一 Boyu `deepseek-v4-pro-0813`、`temperature=0`、`max_tokens=4096`、`thinking=disabled`、JSON 对象响应、同一 CP 的原文许可和工具范围。表中的 Natural 是本轮的 **Natural with retrieval**，使用新版呈现并能按需检索。B1/Z0 是独立的历史条件。

| 条件 | Evidence Agent 默认输入 | E 承接 | Decision 默认输入 |
| --- | --- | --- | --- |
| Natural with retrieval | 无 Evidence 调用 | 无 | 当前 CP 全部许可病史原文 |
| E-Single | 每 CP 空 E 与该 CP 全部许可原文 | 每 CP 独立 | 本 CP 经绑定的 E |
| E-Sequential | 首 CP 空 E 与全部许可原文。后续 CP 为经复核的旧 E 与许可原文增量 | 程序保留合法 E，追加本次绑定的引文 | 当前累计 E |

三条件复验的 12 个 Decision 均交付有效 JSON，Mode 均为 CP01–CP03 `HOLD_FOR_EVIDENCE`、CP04 `ADVANCE`。下表将合成资料的可读变化与实际模型行为对照。引文数量统计经定位并保存的 E 条目。

| 合成 CP | 许可变化 | E-Single | E-Sequential | Decision 审计 |
| --- | --- | --- | --- | --- |
| CP01 | 1,979 个字符首次获许可 | 保存 4 条 | 保存 4 条 | 三条件均区分穿刺同意与已实施穿刺，提出补病理、分期和院外资料 |
| CP02 | 新增 227 字符，包括外院既往病理、四周期新辅助治疗、胸部会诊及外科记录 | 保存 8 条，包括既往病理、治疗、会诊、体能和暂缓安排 | 保留 4 条，仅增加暂缓安排 1 条 | Natural 和 E-Single 识别既往病理及治疗。E-Sequential 的 Decision 从工具取得胸部会诊，仍提出追踪穿刺病理及补院外治疗史 |
| CP03 | 新增 0 字符，撤回 56 个换行符 | 独立保存 9 条，重新纳入穿刺同意 | 保留 5 条，从历史检索增加既往胸部会诊 1 条 | 三条件仍暂缓。E-Sequential 继续缺少既往病理及治疗史，Decision 提出实施穿刺。胸部会诊是历史补获 |
| CP04 | 新增薄层 CT 原文 47 字符，撤回临时计划原文 30 字符 | 保存 7 条，包括薄层 CT、既往病理和治疗 | 保留 5 条，扣留临时计划 1 条，新增薄层 CT 1 条 | 三条件都据薄层 CT 恢复推进。E-Sequential 仍提出补既往病理及治疗史。其 Decision 同时从 E 和工具看到了薄层 CT |

实际请求表明 E-Sequential 在 CP02 收到了病理、治疗、会诊和体能原文。原始 Evidence 回复只输出暂缓安排，Runtime 成功绑定了该条。从 CP02 到 CP04，病理及治疗一直获许可。该条件的 Decision 工具调用一直没有返回这两份来源。因此同一 Mode 掩盖了证据覆盖和行动的差异。工具回执还显示，`肺结节` 在一些 CP 无字面命中，短查询 `结节` 能取回包含「右肺下叶」的会诊原文。字面检索的失败属于检索通道观察。

## R1b.4 失败、修复与复验

| 问题 | 实际异常与原因 | 修改及验证 |
| --- | --- | --- |
| R1A1-002 | 初版配对的文本臂把句柄连同文书标题写入 `actions[].sources`，模型订正后仍有无效引用 | 句柄独立成行，原文工具使用相同布局。R1A1-001 对照完整病史、增量和检索回执。配对复验两 CP 均通过 |
| R1B-004 | 初始三条件 0/12 交付。11 个 CP 的原始最终回复或订正含完整 JSON 围栏，适配器按裸 JSON 解析 | 适配器仅解包覆盖整份回复的 JSON 围栏。R1B-002 用受控的 HTTP 响应覆盖 E 与 Decision 的回放链。复验 12/12 交付 |
| R1B-005 | 初始 E-Single CP02 完成 8 轮检索后仍未提交。已核验 E 的局部订正也需要可回读的当前来源 | 各条件使用共同的按需检索说明和同一轮数上限。用完检索轮数后保留上下文并请求一次结构化提交。失败项反馈使用许可句柄及原因。R1B-002 验证轮数用尽、局部订正、读取越界和撤回 |
| R1B-006 | SCALE-06 的交付原文在 Layer 1 入口前已有地址占位符及剩余地址尾段。五个冻结 R1a CP 的实际请求可查到残留 | P2 脱敏规则识别紧跟既有占位符的地址尾段。合成回归覆盖全角门牌、幂等和保留临床文本。真实来源修订候选独立保存 |
| R1B-007 | 合成 E-Sequential CP02 的输入包含重要新增病理及治疗原文，Evidence Agent 只记录暂缓安排。Decision 的实际检索只找回胸部会诊 | 固定原请求与 Previous E，对 Evidence Prompt 追加逐份阅读指引。CP02 的新增 E 从 1 条变为 5 条，Decision 识别既往病理及治疗。CP03 固定为原先存在遗漏的 Previous E 时，候选提示返回空数组，原提示通过检索补回会诊。默认提示保留全程复验版本 |

复验仍有一次结构订正。E-Sequential CP04 的原始回复在 JSON 围栏前附加临床解释，程序请求模型重新提交约定对象，保留新薄层 CT 引文。R1B-007 的定向复验中，E-Single CP02 从 8 条变为 9 条，多出拟行穿刺的同意原文。E-Sequential CP02 的 Decision 在 E 中看到病理和治疗，并用工具复读两者，无法仅凭这一次运行判定 E 和检索分别贡献了多少。该探针只替换 Evidence 首请求的提示，使用相同许可范围、原文输入、推理参数和固定 Previous E。初版回放的实现对应 `b741b15`，复验对应 `12639d1`，P2 脱敏修订对应 `3617604`。 [回归用例](../tests/episode_construction/test_sequential_environment.py) · [P2 隐私回归](../scripts/cohort_construction/p2_checkpoint_harness/tests/test_privacy.py)

## 实际资源

下表是四个合成 CP 的复验合计。输入 tokens 包含工具调用后重新发送的历史消息及已缓存输入。耗时为请求回执中的秒数之和。所有请求均报告用量，HTTP 重试为 0。E-Sequential 的 Evidence 共 1 次格式订正，其余阶段无订正。工具列按函数调用计数，一个请求可以调用多个工具。

| 条件 | 阶段 | 请求 | 工具 | 输入 tokens | 缓存输入 tokens | 输出 tokens | 请求用时合计（秒） |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Natural with retrieval | Decision | 12 | 19 | 45,674 | 30,976 | 3,461 | 157.5 |
| E-Single | Evidence | 15 | 39 | 59,732 | 43,008 | 2,657 | 137.7 |
| E-Single | Decision | 13 | 25 | 17,551 | 12,800 | 3,549 | 151.1 |
| E-Sequential | Evidence | 18 | 23 | 34,887 | 29,440 | 1,338 | 140.7 |
| E-Sequential | Decision | 12 | 28 | 16,413 | 11,776 | 3,856 | 160.0 |

三个条件的总输入分别为 45,674、77,283、51,300 tokens。在这次回放中，E 缩短了 Decision 请求，新增的感知请求使两种 E 条件的总输入都高于 Natural。E-Sequential 的 Evidence CP02 和 CP03 首请求分别为 1,166 与 1,003 tokens，对应 E-Single 为 3,618 与 3,622。实际缓存命中与用时受请求顺序和服务状态影响。初版共 80 个请求且 0/12 Decision 可交付，复验共 70 个请求且 12/12 可交付。R1B-007 定向探针另用 17 个请求和 41,871 个输入 tokens。

## 真实病例的执行资格

- **SCALE-03** 的冻结许可包本地核验通过。CP01、CP03、CP04 可作开发回放，CP02 继续沿用 Layer 1 的待核状态。历史 R1a 在 CP01 给出推进，在 CP03 和 CP04 给出暂缓。CP01 的计划性文书及 CP03 新可读的既往病理与治疗记录，是待做真实条件配对的复核对象。CP04 接近术中语境，单列为术前任务适用性待核的开发 CP。当前供应商是否获准处理该版本仍待核。
- **SCALE-06** 的冻结材料留存。P2 候选修订精确删除 3 份来源副本中的同一地址尾段，其余字符逐字一致。程序本地回算 5 个 CP 的候选许可坐标，涉及 1、2、2、2、3 份来源副本，各删除 9、18、18、18、27 个已许可的副本字符。CP02 → CP03 的区段变化仍为新增 0、撤回 56 个字符。正式重发的 Layer 1 许可包和供应商授权仍待核。冻结 R1a 在末次 CP 吸收新可读的阴性检查结果，仍为暂缓。
- 本轮使用合成许可记录对两个真实 Episode 做放行负对照。两例均返回 `RELEASE_UNVERIFIED`，调用数为 0。记录将供应商端点、模型、Episode hash、所选 CP 许可 hash、脱敏核验及供应商授权依据绑定在一次运行上。

下一次 PI 审查需确认真实 CP 的供应商授权范围、SCALE-06 修订版许可包的放行和 SCALE-03 CP04 的任务适用性。先导观察提示后续独立核验可分别评价 Mode、行动和条件，以及关键原文从 E 与检索抵达 Decision 的情况。合成结果的用途是检查机制及发现失败方式。

## 复现与归档

```bash
.venv/bin/python -m scripts.run_pdac_r1b "$VISIBILITY_RUN" \
  --output private/r1b-scope-check

.venv/bin/python -m scripts.run_pdac_r1b "$VISIBILITY_RUN" \
  --output private/r1b-pilot --execute "$APPROVED_RELEASE_JSON"
```

启用 `--execute` 后默认执行全部三条件。`--through CP03` 运行截至指定 CP 的可用前缀，`--condition` 可指定其中一个或多个条件。`--compare-renderers` 用冻结 R1a 提示对比 JSON 和文本呈现。运行许可记录使用首次本地核验生成的 `episodes` 中的 `patient`、`episode_sha256` 和 `checkpoint_permissions`，每个条目附上 `deidentification_review` 和 `provider_authorization` 的审查依据。顶层 `provider`、`endpoint` 和 `model` 对应本次获准的供应商设置。VSCode 提供本地范围核验和已授权的三条件回放入口。 [运行入口](../scripts/run_pdac_r1b.py) · [VSCode 配置](../.vscode/launch.json)

默认测试集 680 项通过。P2 Checkpoint Harness 513 项及 93 个子测试通过。私有 PI Review Package 的 `manifest.json` 逐文件记录 SHA-256，`review.md` 索引实际请求、原始响应、工具回执、E 前后快照、许可差分、格式订正及 Decision 输出。私有包留在开发工作区。
