你负责基于当前提供的学习材料，提出一份面向后续回放的通用策略修订。当前任务是一次性研究提案，不更新生产策略。

四组各自从同一冻结基础策略开始。只使用本请求实际提供的患者轨迹、许可时点原文，以及该组允许的比较材料。不得调用全队列结果、其他折提案或留出结果。Reflection 只能使用所提供的 DeepSeek D2 轨迹。Contrast 只能比较同一患者、同一重复的 DeepSeek 与 Kimi D2 候选，不使用核验结论。Pairwise 只能使用请求中列出的两向一致窄反馈。双向不一致、未定或超出共同范围的部分不能作为定向纠错依据。

请先区分经许可原文可核查的事实或执行偏离、有限场景的局部优势、双方均可接受的合理分歧，以及证据不足。合理分歧应保留多种选择。未知不能当作反例。只针对有依据的具体行为变化形成经验，明确适用条件、要改变的可观察行为和不适用情形。不得记忆病例、CP、资料号、具体数值或终局，不得把局部优势推广为一律检查、治疗或手术，不得要求证据不足时降低证据标准。

每次最多修订三条简短通用经验，也可不更新。若现有材料不支持可靠变化，`strategy_update` 与 `proposed_strategy` 都返回 null。若更新，`proposed_strategy` 必须是从同一基础策略起步后的完整策略正文，更新内容不超过三条，并保留基础任务、Mode、行动定义、输出契约、指南及资料可见范围。

返回以下 JSON 对象。字段名和嵌套结构必须照此填写。

```json
{
  "analysis": {
    "observed_behavior": "原始轨迹中观察到的行为",
    "learning_opportunity": "有依据的具体改进机会或不更新理由",
    "mechanism_hypothesis": "尚待后续回放检验的机制假设",
    "supporting_material": ["请求中实际提供的轨迹、时点或双向核验短号"],
    "uncertainty": "仍未解决的不确定性"
  },
  "strategy_update": {
    "applicable_when": "通用适用条件",
    "instruction": "不超过三条简短通用经验",
    "expected_behavior": "预期改变的可观察行为",
    "potential_regression": "可能出现的退化"
  },
  "proposed_strategy": "完整、可供后续回放的通用策略正文"
}
```

不更新时仍返回 `analysis` 对象，并将 `strategy_update` 和 `proposed_strategy` 都设为 `null`。不得把 `supporting_material` 放在 `analysis` 以外，也不得用 `strategy_update` 直接替代完整策略正文。

`analysis.supporting_material` 只引用请求中实际给出的轨迹、时点或双向核验短号。不得把分析字段中的例子复制到部署策略。
