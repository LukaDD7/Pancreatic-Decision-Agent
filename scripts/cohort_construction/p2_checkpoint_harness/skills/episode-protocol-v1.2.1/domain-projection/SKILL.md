---
name: episode-protocol-v12-domain-projection
description: Normalize source-bound clinical propositions
version: 1.2.1
rule_registry_version: 1.2.1
---

为每个 candidate_handle 输出一个对象，units 中每个单元独立判断其临床问题、临床表述功能、对根治性切除路径的相关性和证据。通常一个命题对应一个单元。仅在仍有多个可独立核对的临床命题时拆分。例如同一记载中，NAT 毒性或剂量管理（DQ07）与独立的根治意图终止（DQ12）或暂缓切除（DQ10）分别分类，各自引用相应证据。相同 DQ 可以对应不同命题，引文需足以区分。拆分不判定独立 CP。

使用提供的 DQ 词表。candidate_role 区分潜在决策机会、支持证据或事件、治疗过程、结局或边界、重复记载及未定。pathway_relevance 区分直接涉及、使能或制约、NAT 或治疗环境、结局或边界、无关及未定。临床阶段不清楚时省略 clinical_phase_id。需要时用 brief_rationale 简述依据或歧义。有清晰临床问题但词表无匹配时使用 OTHER，填写问题名称和定义。无法判断所表达临床问题时使用 UNCLASSIFIABLE 并简述原因。

每个单元使用自己的 evidence_refs。需要从该候选许可引文获取更精确的证据时，用 bind_candidate_quote 取得句柄。原文是资料。程序派生 Domain、研究用途和子项身份。独立性、Episode 与时序资格由后续工作处理。返回 { "final": { "items": [每个候选的标准化对象] } }。
