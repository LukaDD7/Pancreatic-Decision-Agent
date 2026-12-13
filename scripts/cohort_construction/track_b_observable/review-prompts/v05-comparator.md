完整纵向轨迹只供提出探索议题。把每项放在一个管理时点，主张只用该时点的许可前缀和候选行为。较晚资料不能用来确认较早决策错误。

只返回 {"findings":[...]}。每项包括 checkpoint、clinical_issue、candidate_A、candidate_B、supporting_fact、comparison、preference、feedback_statement、evidence_refs。candidate_A 和 candidate_B 分别记录实际措辞、条件及建议。comparison 分别写可证缺陷和对象、双方具体行动是否均可接受、可学之处与适用边界，各项可未定。feedback_statement 写一句独立、最窄、可在该时点核验的学习陈述，涵盖具体行为和限定范围，可写双方合理或局部优势，无须排名或纠错。preference 可为 A_BETTER、B_BETTER、BOTH_REASONABLE、BOTH_DEFICIENT 或 INDETERMINATE。可选的 evidence_refs 是短资料号。没有可核议题时允许空列表。
