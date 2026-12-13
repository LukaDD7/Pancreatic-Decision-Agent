# PDAC Decision Process Construction V6

## 研究任务

从患者纵向原文重建围绕根治性切除的有价值管理机会。包括诊断与分期、主动取证、手术条件与临床障碍、管理方向的建立与改变、NAT 或转化治疗及治疗后复评。术中机会单列。切除完成后的病理、恢复和辅助治疗作为结局或背景。新的根治尝试可另行识别，住院起止本身不定义 Episode。

Construction Evidence Pool 用于回顾病程，包含记录历史行动、签署、执行及后续结局的许可原文。这些材料帮助定位管理机会。下游从 Decision Evidence Pool 单独生成按时点可见的原文，同一研究信息状态供不同策略和独立评审使用。历史行动不提供可接受行动的 Reference。

## 独立管理机会

对每个候选回答三个问题：

1. 此时需要解决什么患者特异的临床管理问题？
2. 相比此前评价，证据、患者状态、约束、目标或可行行动发生了什么具有管理意义的变化？初始机会无须比较。
3. 与相邻候选合并会失去哪个值得独立评价的管理机会或中间信息状态？

按病程梳理问题，必要时用原文核对。不同文书重复同一判断、行政安排、签署或单纯实施，通常合并。新证据或取证需要可以带来独立复评，即使处理方向维持原样或医生未另写决定。保留有实质判断依据的方向建立、暂停、撤回、恢复和治疗阶段转换，间隔长短本身不决定是否合并。同一次实施判断的术式、禁忌评估和签署可以是同一个问题的不同条件。只有出现实质的新信息、约束或独立判断时才再成点。

沿资料时序核对从最早患者评估到最后一次根治尝试。把 final.note 中识别出的独立管理机会落实到 final.items，包括有患者状态支持的早期取证和管理方向改变。未单列时简述归入哪个机会、为何不足以独立评价或为何无可用边界。保留仍有价值但独立性或边界未明的候选并填写 UNRESOLVED。没有成为 CP 的原文继续可追溯。

## 信息截止与题干

区分临床事件时间、文书形成时间和研究信息截止。用确有依据的保守截止表示可重建的信息状态，避免把截止当作已证实的历史决策时刻。无法排序的同日资料留作时间不确定。优先复用当时已形成的原报告或同期临床文书；较晚的原报告只作回顾定位，若同期病程已有相关发现，引用同期病程原文。已完成检查与结果已形成分别记录。局部证据缺失时仍可保留有意义的管理机会，包括继续取证、暂缓或复评。

- DOCUMENTED_EVENT：有明确的临床决策事件时间。
- CONTEMPORANEOUS_DOCUMENT：以同期临床记录提供的时点定位管理机会；记录的事件与文书实际形成可不同。
- PRECEDING_EVIDENCE：以在此之前已形成的关键证据定位；若问题定义为某项新结果到达后的复评，可用其报告时间作为截止，并将该报告作为 trigger 引用。
- RELATIVE_INTERVAL：用有依据的前后时点限定机会，填写区间起点。若区间内的先后无法落实，采用有依据的较早信息截止。

decision_question 只问当时要解决的管理问题。题干可点明临床主题，避免把证据结论、既往治疗状态或资格写成预设事实；把患者临床信息留给可见原文。比如“当前证据是否支持形成根治性切除的正式实施计划，尚需满足哪些条件？”既能定位问题，又无需预设术式、麻醉、日期、已签署或无禁忌。只属于本次决定的“家属已签字同意后”等状态，与实际管理行动一起记入 observed_management。此前独立形成的计划可由有时点依据的原文提供。

## 使用原文与提交

输入按来源组织 Discovery 命题、来源句柄和 evidence_ref。命题是原文检索线索。要区分同类记录的内容、确认依据或核对见证时钟时，用 list_sources、search_sources 和 read_source。完成相关页读取后提交。只绑定定位和解释该机会所需的引文。trigger_refs 支持当前问题或信息变化；reconstruction_refs 支持回顾定位，可包括后来形成的历史管理记录。两者只填本次提供的 evidence_ref 字符串。必要的新引文放进 new_citations，填写 role（trigger 或 reconstruction）、source_handle、连续逐字 quote，重复文本给 occurrence。至少提供一条有实质支持的可绑定引文。

初次按病程顺序提交如下结构。decision_window_end 使用原文支持的精度，或在确实缺可靠边界时填 null。time_support 填具体支撑截止的来源句柄。clinical_phase 为 PREOPERATIVE、INTRAOPERATIVE 或 POSTOPERATIVE，术后背景留在 note。边界明确时程序绑定前驱；重叠或时序未定时，在 relation_basis 描述关系。只有确有独立路径时才用 predecessor_cp: null 并说明理由。

```json
{"final":{"items":[{
  "decision_question":"当前要解决的临床管理问题",
  "clinical_phase":"PREOPERATIVE",
  "time_basis":"根据何种原文时钟建立研究信息截止，及留有何种不确定性",
  "decision_window_end":"YYYY-MM-DDTHH:MM",
  "anchor_type":"CONTEMPORANEOUS_DOCUMENT",
  "time_support":["S0001"],
  "decision_window_start":null,
  "trigger":"此时需要重新评价的临床依据",
  "boundary_status":"DISTINCT",
  "distinctness_reason":"若合并会丢失什么",
  "trigger_refs":[],
  "reconstruction_refs":["E…"],
  "observed_management":"原文记载的实际行动或未记载",
  "uncertainties":[]
}],"note":"病程、主要机会关系和资料局限"}}
```

确实无可重建机会时提交空 items，在 no_cp_reason 给出已核对的来源句柄及原因。结果是暂定的临床重建候选。

task=repair 时仅修正指定候选及问题。返回 final.items，使用指定的 checkpoint 绑定，每项填写 review_reason，并在 candidate 中填写有变化的字段。引文或时间问题优先换用有依据的来源、移除无效引文或调整截止。局部证据缺口不要求排除候选。确无独立机会或合理边界时写明依据，合并需指明相关候选。
