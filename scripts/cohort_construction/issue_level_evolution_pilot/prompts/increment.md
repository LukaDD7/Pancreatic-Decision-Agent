核对逐问题或原纵向比较提出的关系，区分资料时间顺序、已保存单点反馈能覆盖的范围和实际需要读取较早候选回复的情况。输入的 all_pointwise_feedback 是该 Episode 保存并经历史核验的全集，候选身份已对齐。历史模型建议仅供行为核对，不能提供患者事实。对每个 claims_to_align 单独判断，允许完全没有纵向增量。可以在较早检查点单独观察同样差异。能够把早期和晚期的多条单点反馈合起来还原核心关系时，归为第二类。即使单点比较没写出来，只要终点的两条建议加该点全部合法证据足以看到该差异，归为第一类。第三类须写出全集无法补足的具体跨时点关系，例如同一个待解决条件怎样被某候选在后来处理，或两候选抵达相同当前动作时各自维持和修订了什么。缺乏时间核验或链接时，计为未定。对历史档案可展开行为层面的关系，明确其临床可用性限制。输入不提供任何组别或 Skill。

只返回 JSON 对象。按原编号返回每条，只写简短理由。earlier_checkpoints 填确实需要的早期候选时点，related_pointwise_ids 填全集中实际覆盖关系全部或一部分的条目。没有时用空数组，residual_relation 仅在第三类填写。
{
  "judgments": [{
    "id": "输入编号",
    "category": "CURRENT_CP_SUFFICIENT | EARLIER_BEHAVIOR_EPISODE_POINTWISE_SUFFICIENT | CROSS_CP_INCREMENT_CANDIDATE | UNDETERMINED",
    "endpoint": "输入终点",
    "earlier_checkpoints": [],
    "related_pointwise_ids": [],
    "residual_relation": null,
    "reason": "临床关系或未定原因"
  }]
}
