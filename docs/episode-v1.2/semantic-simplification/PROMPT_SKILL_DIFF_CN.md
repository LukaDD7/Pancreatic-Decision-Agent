# Episode Prompt 与 Skill 的前后差异

以 `545f974` 为基准。最终语义提示和 Skill 冻结于 `a22103c`。替代路线重试采用 `a5e6fd0` 的单层数组工具回复适配，提示正文沿用同一版本。完整的前后文本和代码补丁位于交付包的 `prompt-comparison/`。Discovery Skill 以去掉文件头后的正文注入，Construction 注入整份专用说明。Visibility 的任务说明直接来自系统提示。

| 阶段 | 545f974 的实际注入 | 本分支的实际注入与删减 |
|---|---|---|
| Discovery | 通用 `LIVE_SYSTEM_PROMPT` 加 `episode-protocol-v1.2.1/discovery/SKILL.md`。Skill 多段重复解释覆盖完整性、不同时间的管理意图和取证。 | 继续使用原通用系统提示。Skill 用 Construction Evidence Pool 组织证据与历史行动，合并重复覆盖要求，保留关键阴性结果、待判断、患者意愿、取证和治疗变化。晚录回顾提供事件线索，信息可用性留给 Visibility。 |
| Construction | `_construction_agent()` 将通用提示和独立构建指令拼接，加载 V6 的 `cp-adjudication/SEMANTIC_RECONSTRUCTION.md`。Skill 分开规定多组触发、术前判断和例外。 | `CONSTRUCTION_SYSTEM_PROMPT` 明确患者特异的管理机会与三类时钟。V6 Skill 以管理问题、实质变化和合并损失三个问题统领，合并重复示例和候选完整性规则。签署、方案及已执行事实用于重建，题干只问管理问题。覆盖修订要求将 `final.note` 识别的独立机会落实到 `final.items` 或解释归并。保留既有字段、来源工具及术中独立层。 |
| Visibility | `visibility_live.SYSTEM_PROMPT` 说明晚报告恢复、重复时间解释、按来源或区段释放及定向修复。默认可释放早于截止的文书，额外审查集中于 Construction 引用及复核指定来源。 | `DECISION_SYSTEM_PROMPT` 直接说明保守研究信息状态、同次目标答案及独立既往行动。程序先确定可送入的文书及报告。模型对合格的文书组扣留、整体放行或选区段。限定混合文书只选必要临床事实。v1.2 给出同一次术前讨论中有条件的拟行术式实例。历史策略仍按原系统提示消费。 |

## 实际请求核验

核对 `requests/*.request.json` 中的系统消息及 Skill 消息文本。已保存的两例 DeepSeek 主 Construction 共 6 条请求均使用简化后的系统提示和 V6 Skill，病例 A 重复的 4 条请求沿用完全相同文本，病例 B 覆盖修订的 1 条请求含修订段。两个主运行复用了旧 Discovery。替代路线的首次真实运行发送了 14 条新版 Discovery 请求，12 批均有完整回执。定向重试的 5 条 Construction 和 5 条 Visibility 请求均验证了当前系统提示及相应 Skill 注入。Visibility 的 v1、v1.1、v1.2 按实际请求分别记录。完整请求含许可临床原文，单独保存在本地研究归档。

## Runtime 生效点

| 实现位置 | 行为变化 |
|---|---|
| [live.py](../../../pancreatic_agent/episode_construction/live.py#L1378) | 活动的 Construction Agent 绑定专用系统提示和 Skill。冻结 Discovery 用同一既有装载入口校验来源和响应。 |
| [construction_review.py](../../../pancreatic_agent/episode_construction/construction_review.py#L507) | 晚发报告用于回顾定位。仅限单目标且明确匹配的 `final` 单项修复回复由原适配器送入既有核验。无新增修复阶段。 |
| [evidence_visibility.py](../../../pancreatic_agent/episode_construction/evidence_visibility.py#L204) | 按事件时钟、形成时间及精度判定可用性。绑定的客观结果可在有证据的实际签发分钟或秒进入明确的复评点。晚发或时点不明确的结果默认扣留。 |
| [evidence_visibility.py](../../../pancreatic_agent/episode_construction/evidence_visibility.py#L574) | 按来源类型执行排除和仅限摘录规则。按已获许可的完整来源组约束选段，绑定原文坐标。 |
| [visibility_live.py](../../../pancreatic_agent/episode_construction/visibility_live.py#L398) | 按截止选入文书，修复默认放行范围与引文审查范围的差异。选择不合格的条目留待审计，其他可用证据继续物化。 |
| [visibility_live.py](../../../pancreatic_agent/episode_construction/visibility_live.py#L819) | 新策略的默认路径退出普通晚发报告恢复、增量断言和 Visibility 自动 Repair。保留原策略入口供历史和定向回放。 |
| [run_episode_live.py](../../../scripts/cohort_construction/p2_checkpoint_harness/run_episode_live.py#L55) | 冻结 User 保留通用中性问题，模型时间字段只给证据截止及精度。当前许可收窄时以当前完整许可集合起始新的对话，连续许可使用原追加格式。 |
| [episode_decision_evidence_v1.json](../../../config/episode_decision_evidence_v1.json) | 文书排除清单、混合文书摘录清单和同日查房类型由版本化配置决定。 |
| [agent.py](../../../scripts/cohort_construction/p2_checkpoint_harness/agent.py#L586) | 替代路线工具续答的单对象数组沿用已有工具数组适配。仅当内部每项都有已注册工具名和对象参数才转换，随后使用原工具执行和引用核验。 |

当 `RELATIVE_INTERVAL` 仅提供有据可核的上下界，研究投影采用较早界限。历史临床事件时间与该区间仍可在研究出处核对。模型任务契约继续容许不确定、继续取证和暂缓。
