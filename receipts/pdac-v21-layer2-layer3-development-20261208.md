# PDAC v2.1 Layer 2 与 Layer 3 开发报告

2026 年 12 月 8 日。基线为 `origin/pdac/episode-harness-dev@6d5f9ee`，开发分支为 `pdac/layer2-layer3-development`。实现按 v2.1 第 4 章管理模式、第 8 章 CRF 与盲评、第 10 章患者级数据划分和第 17 章时间表推进。真实运行采用 `DEVELOPMENT_PROVISIONAL` 资料。独立材料审定、正式专家参考和临床终点评价待开展。

## Layer 2 序贯回放

1. **复用与改动。** 复用 `pancreatic_agent/sequential` 的 Operation-based Memory、Mediated Decision、历史引文工具、条件承诺、版本化对象、封存和请求授权。新版入口增加 Visibility 物化适配。对实测中遇到的引文歧义、原文换行、局部操作回修、撤回后的 B/U 重评和基线回读，分别修复最接近根因的绑定或接口。医生侧沿用 FHIR 许可资料核验和 CRF 合同，增加离线签发、收件和质量审核。两份旧回执可用于核对演变。[11 月 30 日回执](pdac-v21-longitudinal-rsi-20261130.md) · [12 月 2 日回执](pdac-v21-rsi-first-skill-20261202.md)
2. **环境接入。** 程序核对 `run-manifest.json`、`research/episode.json`、每个 CP 的 `research/CPxx/evidence-state.json` 和 `memory/CPxx.json`，回查来源坐标、逐字区段、许可及附加审核回执。源文书压缩归档时，Layer 2 只读解压并按 manifest 核对原字节摘要。程序据此构建 CP 证据快照并签发开发许可。状态承接按有证据支持的严格次序建立。时间未知、排序重叠、交付待核或完整性失败时，程序登记原因并隔离依赖该条目的承接。满足单点许可的 CP 可独立回放。研究转换资格留在研究级接口。
3. **真实患者内承接。** 三名开发患者各至少完成两次 CP 的 Memory 与 Decision。最长轨迹完成六个可运行 CP、五次状态承接，另有两个待核候选，Episode 回执为 `PARTIAL`。该轨迹封存回读覆盖六个 CP，供应商报告 29 次调用、3,232,067 tokens，其中输入 3,194,714。另一条指定两 CP 轨迹全程完成，后点新增 3 个 E 和 2 个 B，4 个 U 保持未重评。撤回证据和依赖该证据的认知在后点许可投影中被扣留。模型可在新许可依据支持时重新评价，程序记录操作、依据和版本。无实质变化可保持原状态。
4. **Decision 输入与对照。** Mediated Decision 使用经当前许可复核的 E/B/U、可引用的证据摘要、已有条件承诺、CP 时间、管理任务和动作目录。当前开发题干沿用中性 B1 管理问题，因为 Construction 的题干可能含历史判断。仍需独立审核的 CP 专用盲态题干。模型可表达多个动作及执行条件，给出 PAUSE、CONTINUE 或 EXIT 中的一项主模式。`S0` 和 `MEDIATED` 当前共享无学习 Skill 的操作式实现。`SUMMARY` 用快照式患者认知，`FULL_HISTORY` 在各 CP 直接读取获准历史。真实对照在同一病例前两个 CP 核对了许可包和模型。指南检索可沿用已有研究接口，本轮对照未调用。

## 医生评价与 Peer Review

5. **准备和提交。** 研究协调员签发单文件 HTML。医生可以按时间和文书类型浏览、搜索、折叠并跳到引用，填写后导出草稿或最终 JSON。协调员台账按评价者编码、CP、原文许可内容、资料包、表单及签发内容摘要核验最终 JSON，锁定后才签发相应的下一阶段。台账约束同一患者的接触史并逐 CP 释放。独立盲评 HTML 仅含当前获准资料、题干和表单。第二阶段的匿名排序和内部映射由台账保管。HTML 的本地草稿适用于离线填写，正式锁定以收件台账为准。

| 评价入口 | 可采集的数据 |
| --- | --- |
| Episode Harness 材料质量 | 在许可观察范围内对照原始文书、候选 CP 时间轴和实际交付区段，评价决策有效性与粒度、遗漏、时序、来源、答案污染、纵向关联和证据变化。独立原文重建入口先锁定实际管理事件和决策机会，再由审核者匹配。 |
| 独立临床盲评 | 第一阶段收集 Q1、Q2、Q5，每位医生每 CP 一次。第二阶段分别收集匿名计划的逐动作 Q3、最高严重度 Q4 和 Q5。Q1d 支持继承并复核同一医生锁定的既往问题。 |
| 认知与纵向更新 | 在临床评价锁定后，将 E/B/U、管理计划、认知变更及许可依据关联展示。医生可标记临床事实、证据支持、关键不确定性、计划一致性、更新不足和遗漏。 |
| RSI 修复与进化 | 匿名并随机排列原输出与原位重试，或父策略与候选策略，按目标问题、其他内容、遗漏与潜在迁移价值评价。程序另存 Skill 加载、操作绑定与权限回执。 |

五人四票由后端按字段和完整动作组合独立计票，Q4 Major 另存二元投票，Q5 保留个体信心。Q1d 候选问题和 Q2b 整体动作组合有独立确认入口。动作字典和语义映射待方案冻结。

`study_analysis` 保留独立原始响应、版本、依据、评价对象及各类未评价状态。描述性结果区分证据、CP、资料包、关联及 Episode 分母。评价为无法判断、不适用或未填写时，保留原始分类。比率使用可判定评价，分母为零时输出未定。实际管理事件 Precision、Recall、F1 和机会遗漏率读取独立重建与显式匹配，只有范围覆盖且候选均完成匹配裁定时才计算相应 Recall。当前导出支持单份独立重建加独立匹配的开发流程，正式 100/30 样本的双人重建、分歧裁定及冻结统计规则仍待研究方执行。评价对象原始回答和成对一致性统计可为后续正式分析保留输入。

Chrome 从本地文件完成草稿恢复、文书定位、锁定收件、第二阶段签发和后续 CP 释放。合成演示回收七份锁定响应，三个浏览器阶段均记录零联网请求；私有真实许可证据另完成工程收件验证。工程响应在分析入口有独立标记。专家参考待采集。

## Layer 3 Verified RSI

6. **发现、核验和原位修复。** 实际 Memory 回复出现同一许可区段内引文多处匹配且未指明使用哪处。程序在冻结的原始回复、来源和前序状态上复现 `QUOTE_OCCURRENCE_AMBIGUOUS`，枚举合法位置。两处自然发生的缺陷经四次满足回归标准的原位重试完成定位，保留非目标临床陈述和操作，下游 Decision 均通过技术完整性核验。部分试跑产生了额外偏差，保留为未通过局部保留检查。一处成功重试选了另一处许可原文，临床语义等价待核。新独立模型对 18 条 Critic 语义主张复核，反驳 11 条、未定 7 条。这些语义主张留在复核台账。复盘发现分散的来源区段可能被连读，程序现显示区段关系并按目标字段约束核验。纵向学习另外绑定后点确实扣留既往证据及依赖认知的观察。
7. **经验、触发与应用。** 从通过核验及原位修复的错误生成 Learning Unit，再由模型生成可加载的 Memory Skill。生成请求使用不含病例事实的缺陷描述。受验模型可自行调用加载工具，Skill 正文随工具响应进入推理。程序检查应用回执能否指向实际执行的 E 操作。应用回执表示执行关联，目标改善由配对比较另行判断。
8. **跨患者验收。** 每轮使用两名验收患者，每名患者的父版本与候选使用同一 CP、同一许可包、`deepseek-v4-pro-0813`、输出上限 24,576 tokens 和请求上限 20 次。预先记录的规则要求双臂完成、执行可追溯、自主 Skill 应用绑定到操作、歧义减少且基线引文完整保留。验收患者经过开发期反复配对，归于 `D_accept`。`D_cal`、`D_transfer`、`D_locked` 留待方案所定阶段。两组均以 S0 作为拒绝后的活动版本，并在真实后继运行中核对封存的父版本绑定。

| 组别 | 轮次 | 自主加载且操作绑定的患者数 | 歧义减少／增加的 CP 数 | 保留的基线引文数 | 技术验收 |
| --- | --- | ---: | ---: | ---: | --- |
| S_single | 1 | 2／2 | 0／0 | 14／59 | 拒绝 |
| S_single | 2 | 2／2 | 0／0 | 7／21 | 拒绝 |
| S_long | 1 | 1／2 | 0／1 | 6／59 | 拒绝 |
| S_long | 2 | 2／2 | 0／1 | 4／18 | 拒绝 |

9. **未完成及原因。** 临床迁移收益、目标歧义率改善及接受版进入下一轮真实运行仍待证实。已有若干配对的父版本在目标 CP 内没有定位歧义，候选缺乏改善机会。另一些配对显示全文重新推理后候选改变了内容取舍，原文锚点保留不足。早期一条学习请求还因回放轨迹的实验条件与候选父策略不一致而被程序拦截，随后使用封存的纵向父版本重新回放并生成第二轮候选。新环境在长病例中仍有输入成本高、CP 专用题干待核、临床语义错误未形成可放行修复依据的问题。
10. **下一轮优先项。** 固定在验收前声明的多 CP 运行范围，核对每个机会的父版本缺陷和非目标保留，再由同一验收程序处理。将 Skill 介入点进一步对齐候选引文已选定但还未提交的环节，优先验证对证据取舍的影响。长病例把重复文书的逐字查阅下沉到可回溯检索，先用同一许可、同一 CP、同一任务和预算做配对。临床团队按 v2.1 独立完成题干、Q2b 字典及指标分母审定。

## 运行与复核

下列命令在独立 worktree 根目录执行。本地 `private/layer23/reproduce.env` 指向本轮已授权的私有物化包与审核回执。其他开发工作树可将环境变量指向各自的授权交付。真实运行读取患者级开发分组，授权供应商限项目已配置的 Boyu。运行记录保存请求、模型配置、执行源码摘要、许可版本和用量。

```bash
source private/layer23/reproduce.env
PDAC_L23_RUN=$(mktemp -d private/layer23/reproduction.XXXXXX)
PDAC_HARNESS=scripts.cohort_construction.p2_checkpoint_harness
PDAC_REVIEW=scripts.cohort_construction.p2_checkpoint_review_app

.venv/bin/python -m "$PDAC_HARNESS.run_materialized_replay" \
  --visibility-run "$PDAC_L23_REPLAY_SOURCE" --condition S0 \
  --max-output-tokens 32768 --output "$PDAC_L23_RUN/replay"

.venv/bin/python -m "$PDAC_HARNESS.run_materialized_rsi" \
  --visibility-run "$PDAC_L23_REPLAY_SOURCE" \
  --replay private/layer23/replay-02-long-v10 --audit-only --output "$PDAC_L23_RUN/audit"

.venv/bin/python -m "$PDAC_HARNESS.run_materialized_rsi" \
  --visibility-run "$PDAC_L23_SELECTED_SOURCE" --checkpoint CP01 --checkpoint CP03 \
  --review "$PDAC_L23_SELECTED_REVIEW_1" --review "$PDAC_L23_SELECTED_REVIEW_2" \
  --replay private/layer23/replay-long-round2-v1 --repair-locator --learn \
  --learning-condition S_long --max-output-tokens 24576 --output "$PDAC_L23_RUN/rsi"

.venv/bin/python -m "$PDAC_HARNESS.run_materialized_transfer" \
  --visibility-run "$PDAC_L23_ACCEPT_SOURCE_1" --visibility-run "$PDAC_L23_ACCEPT_SOURCE_2" \
  --candidate "$PDAC_L23_RUN/rsi/learning/candidate.json" \
  --limit 1 --max-output-tokens 24576 --max-calls 20 --output "$PDAC_L23_RUN/transfer"

.venv/bin/python -m "$PDAC_REVIEW.study_demo" "$PDAC_L23_RUN/doctor-demo"
open "$PDAC_L23_RUN/doctor-demo/reference-cp01.html"
```

`run_materialized_replay --active-from` 读取封存的验收选择。对照使用相同来源、CP 范围、模型和预算分别调用 `--condition FULL_HISTORY`、`SUMMARY` 和 `S0`。真实医生发放使用 `study_projection` 产生指定用途的许可投影，`study_review register-timeline` 绑定时间轴，`study_review issue` 按已核对的投影文件 SHA-256 签发，`study_review receive` 校验并锁定 JSON，`study_analysis` 导出答卷与结果。支持验证既有医生 FHIR Bundle 后生成第一阶段许可投影。同一医生每个 CP 的已分配问卷完成并锁定后，协调员再签发后续 CP。VSCode 配置覆盖 Memory 和 Decision、轨迹回读、原位重试与学习及医生合成演示。[调试配置](../.vscode/launch.json)

可在新目录生成并回收完整的 Chrome 合成示例。命令执行材料审核、独立事件重建、两阶段盲评、认知评价及 RSI 评价，最后签发下一 CP。

```bash
PDAC_STUDY_BROWSER_OUTPUT="$PDAC_L23_RUN/browser-demo" \
  .venv/bin/python -m pytest -q \
  scripts/cohort_construction/p2_checkpoint_review_app/tests/test_study.py::test_pdac_l23_006_four_review_modes_browser_roundtrip
```

## 回归与封存

### 问题与反例

| 编号 | 原错误及保护范围 |
| --- | --- |
| PDAC-L23-006–008、017 | 同一文件暴露、跨 CP 释放、拼接异人动作、FHIR 资料替换及接触史反例。对照覆盖分阶段锁定、完整组合投票、准确绑定和合法的独立 CP。 |
| PDAC-L23-009–012、019 | 单点资料损坏、证据撤回、跨人群读取、Full-history 输出及部分 Episode 封存回读。测试保留合法 CP，拦截被撤回依据及错误数据用途，并绑定实际完成的轨迹。 |
| PDAC-L23-013–016、018、020–021 | 引文版式、局部反馈、撤回后重评和证据评估元数据。实测失败的重复引文用 PDAC-OP-003 保留原文与多义对照。回归复查实际请求、未改动操作、已应用操作、依赖修订及后点可见状态。 |
| PDAC-L23-022 | 材料审核的证据抽样单位遗漏本 CP 实际交付区段。回归要求同时关联原文与当前交付区段。 |
| PDAC-L23-023 | 将无法判断的答卷计入可判定分母，导致只有未定判断的资料包显示为 0% 污染。回归对照保留未定分类，并验证明确未发现泄漏时可报告 0%。 |
| PDAC-L23-024 | 上游源文书压缩归档后，回放找不到原始文件。回归验证等字节归档的只读回放、修改后拒收及明文摘要校验。 |

回归覆盖项目测试、P2 Harness、医生应用和 FHIR 测试，共 1,297 项测试和 93 项子测试通过。封存回读复核了六 CP 轨迹、原位修复来源的两 CP 轨迹，以及第二轮纵向验收的四次运行。真实回执、请求和答卷保存在本地私有运行目录，合成浏览器示例可由测试重新生成。公开提交包含实现、调试配置、合成测试和聚合开发结果。[Layer 2/3 回归](../tests/sequential/test_materialized_development.py) · [浏览器与收件回归](../scripts/cohort_construction/p2_checkpoint_review_app/tests/test_study.py)
