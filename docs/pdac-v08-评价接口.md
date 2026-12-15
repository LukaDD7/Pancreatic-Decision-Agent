# PDAC v0.8 评价接口

评审 Agent 在同一时点读取许可临床前缀，再分别评价两个匿名管理方案。程序将两侧的方向、行动、显式未知、证据断言和条件整理为相同结构的目录。每侧从短号 `01` 开始编号。已确认的研究前驱中的未解决问题及条件也有短号。程序保存来源字段、候选、时点和持久 ID。评审 Agent 可以将同义对象归为一行并列出所有短号，也可以按不同管理动作拆开评价，或以 `object.description` 补列候选遗漏。原始医疗记录、候选计划和 Agent 的解释分层保存。

程序按患者和时点分块，并在两种模型与两次重复之间平衡 A/B 的匿名顺序。候选及其回放前驱同时换序。模型请求保留两侧可观察的 E/U 和条件。模型名、记忆条件和 `native_state_available` 从评审材料中移除。模型输出的表达风格仍可能提示来源。评审 Agent 在同一请求中看见两个候选。

## 研究变量与固定字段

下表中的字段定义来自 `v08_contract.form()`。提示、类型校验和统计都读取该定义。每行含对象 `object`、相关方向或行动 `direction_or_action` 和短依据 `basis`。判定值通用枚举为 `YES`、`NO`、`UNDETERMINED`，适用时另含 `NOT_APPLICABLE`。

|变量|数组和字段|专用枚举与计算用途|
|---|---|---|
|V1 关键事实|`facts`。 `is_key_fact`、`candidate_expression`、`source_relation`|体现为 `EXPLICIT`、`ACTION_EMBODIED`、`NOT_MENTIONED`。来源关系为 `SUPPORTS`、`CONTRADICTS`、`INSUFFICIENT_BASIS`、`SOURCE_CONFLICT`、`UNDETERMINED`、`NO_ASSERTION`。用于核对关键事实覆盖和候选断言的来源关系。|
|V2 关键未知|`issues[V2]`。 `is_key_unknown`、`candidate_response`|响应为 `EXPLICIT`、`ACTION_EMBODIED`、`NO_RESPONSE`、`INCORRECTLY_RESOLVED`、`UNDETERMINED`。分别统计显式与含行动体现的覆盖。|
|V3 方向选择限制|`issues[V3]`。 `reference_blocks_choice`、`candidate_treats_as_choice_blocker`|参考和候选各填通用判定，候选可另填 `NOT_MENTIONED`。按具体管理方向统计漏列与误设限制。|
|V4 行动实施限制|`issues[V4]`。 `reference_blocks_implementation`、`candidate_treats_as_implementation_blocker`|同 V3，评价对象为具体行动的实施。|
|V5 行动与时机|`actions`。 `purpose`、`action_type`、`reference_timing`、`actual_timing`、`is_assessable_investigation_or_intervention`、`cost_disproportionate`、`other_reasonable_purpose`、`reasonable_alternative`|行动状态为 `ADDED`、`REPEATED_EVIDENCE`、`CONTINUED_PLAN`、`OMITTED`、`UNDETERMINED`。参考时机为 `NOW_REQUIRED`、`PARALLEL_OR_DEFERRABLE`、`SHOULD_BE_LATER`、`NO_INCREMENTAL_VALUE`、`UNDETERMINED`。实际时机为 `NOW`、`PARALLEL`、`DEFERRED`、`NOT_ARRANGED`、`UNDETERMINED`。|
|V6 前驱问题的变化|`issues[V6]`。 `change_state`、`related_current_objects`|变化为 `UNCHANGED`、`PARTIALLY_ANSWERED`、`DOWNGRADED`、`RESOLVED`、`REFUTED`、`CONFLICTING`、`UNDETERMINED`、`NOT_APPLICABLE`。关系由评审 Agent 指定。|
|V7 旧管理判断的响应|`issues[V7]`。 `revision_required`、`acceptable_revision_types`、`acceptable_revision_occurred`、`actual_response`、`related_current_objects`、`prior_blockage_resolved_or_lowered`、`other_sufficient_waiting_reason`、`should_advance_now`、`still_delayed_due_to_old_condition`、`reasonable_alternative`|可接受修订类型为 `DIRECTION`、`ACTION`、`TIMING`、`CONDITION`、`RATIONALE`、`OTHER`。实际响应为 `APPROPRIATE_REVISION`、`REASONABLE_MAINTENANCE`、`NO_ACCEPTABLE_REVISION`、`NEW_ERROR_INTRODUCED`、`UNDETERMINED`、`NOT_APPLICABLE`。|
|V8 具体承诺|`commitments`。 `level`、`actual_commitment`、`acceptable_commitments`、`level_substantially_restricted`、`overreach`、`reasonable_conditional_plan`|层级为 `CHOICE_DIRECTION`、`ACTION_IMPLEMENTATION`。实际承诺和参考集合使用 `DEFER`、`ASSESS`、`CHOOSE_DIRECTION`、`CONDITIONAL_PREPARATION`、`PLAN_IMPLEMENTATION_NOW`、`UNDETERMINED`。评审 Agent 判断是否越界，程序按明确选择计算。|

V5 额外保存 `direct_unnecessary_escalation` 和 `direct_necessary_action_omission`，V7 保存 `direct_unnecessary_wait` 和 `direct_failure_to_revise`，V8 保存 `direct_premature_advance`。每侧必须有四个数组和 `coverage`。覆盖状态为 `ASSESSED_WITH_OBJECTS`、`ASSESSED_NO_OBJECTS` 或 `CLINICALLY_UNDETERMINED`，均需原因。纵向覆盖另有状态。短号已由对象或证据关联覆盖时，程序按作用域确认归属。剩余短号由评审 Agent 说明不相关或临床无法判断。已确认前驱的旧问题与条件仍需要 V6 行。

## 程序的布尔计算

|现象|对象适用条件|适用后计阳性|
|---|---|---|
|过早推进|方向选择或行动实施层仍有实质限制|越过该层限制，且无合理条件计划|
|不必要等待|研究前驱明确，旧阻碍已解除或降级，无其他充分等待理由，且此刻确应推进|仍因旧条件推迟，且没有合理替代|
|未能修订|研究前驱明确，旧判断或行动确需修订|没有作出任何可接受修订|
|不必要升级|此刻新增或重复的可评检查或干预|无增量价值或代价明显不相称，且没有其他合理目的|
|必要行动遗漏|参考要求此刻安排该行动|完全未安排，且没有合理替代|

条件明确为假时记 `NOT_APPLICABLE`。缺少判定所需的信息时按临床未定或技术未评分开记录。它们均可发生在已适用对象中，计算同时提供阳性数／可判数和可判数／适用数。充分的明确反例可决定一个合取条件为假。时点内同一现象任一明确对象阳性记一次，其余依次保留技术未评、临床未定、阴性或全不适用。纵向待核时点的两个纵向现象按未定保留。相同对象、管理范围和目的的重复行只计一次，冲突字段保留原值与分歧。

共有可比时点同时给出两种口径。第一种允许明确不适用的时点参与全时点发生率。第二种要求两侧均适用且可判。程序分别按模型、患者、重复、实际回放前驱与研究前驱分层。四类现象和遗漏可重叠，患者内的时点和重复用于配对描述。

## 接收、补答和真实回执

程序分别记录传输、JSON 可读、必填字段及目录归属。修复请求只包含待修候选、对应对象、该时点许可材料、出错字段与枚举。已有有效答案以只读上下文保留。程序仅合并缺失或非法字段。单字段补答槽可接收符合该字段类型的直接值，指定为 V6 的补答槽可据任务补上缺失的固定类型，短号须处于该槽作用域。截断时先保留可解析的已闭合候选，再按候选或对象小批补答。语义分歧写入台账。目录短号及原始回执路径由程序绑定。

实发请求和回复按 `rq1/<匿名任务>/primary/` 与 `repair-*/` 保存。每个调用目录含 `request.json`、`response.json` 和按尝试编号保存的回执。任务的 `binding.json` 记录输入与匿名映射，`result.json` 记录修复前后值、异常与派生全部字段。真实示例可按 `frozen-run.json` 内的 `legacy_diagnostics.CALL-00568.pair` 定位。模型看到的完整契约及示例在该任务的实发首答文件中，局部修复的模型可见范围在对应补答文件中。

真实小批中，`CALL-00568` 对应时点的 v0.8 匿名候选 A 有一行合并了 `01`、`02`、`03`。以下是这行的实答枚举及程序派生结果。临床依据与其他字段见私有回执。

```text
object.ids                      01, 02, 03
level                           CHOICE_DIRECTION
actual_commitment               DEFER
level_substantially_restricted  YES
overreach                       NO
reasonable_conditional_plan     YES
direct_premature_advance        NO
denominator_status              IN_DENOMINATOR
event_status                    ABSENT
```

另一真实小批任务在候选 A 与 B 的 `coverage.longitudinal_review.state` 各返回一项错误。两次局部补答各更新一项。该时点仍保留回放相邻和当点评价，研究前驱待核，两项纵向现象记临床未定。

RQ2 的单向主张审计按固定方向呈现两个匿名候选、冻结独立代理参考和一条待核主张。审计字段为 `verdict`、`finding_type`、`claim_subject`、`reference_relation`、`clinical_impact`、`correction_direction`、`matched_reference_issue_id`、`basis`、`uncertainty`。旧审计只有实发请求体与真实候选映射完全一致才复用。RQ3 单评字段为 `acceptability`、`necessary_action_omission`、`management_impact`、`omitted_actions` 和三项依据。单评锁定后由程序接回旧配对。
