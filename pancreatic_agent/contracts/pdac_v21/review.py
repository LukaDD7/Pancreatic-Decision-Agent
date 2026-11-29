from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import Field, model_validator

from .common import ArtifactRef, ContractModel, DataOrigin, ISODateTime, NonEmptyStr, Sha256, VersionedObject
from .memory_decision import BeliefDimension, DecisionMode, UncertaintyStatus


class AnswerStatus(str, Enum):
    ANSWERED = "ANSWERED"
    NOT_FILLED = "NOT_FILLED"
    UNDETERMINED = "UNDETERMINED"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class AnswerValue(ContractModel):
    answer_status: AnswerStatus = Field(description="已回答、未填写、不能判断与不适用分别编码。")
    value: str | int | float | bool | None = Field(description="单个答案值；未填写、不能判断或不适用为null。")
    value_list: tuple[str, ...] | None = Field(default=None, description="多选或证据ID集合；非列表答案为null。")
    reason: NonEmptyStr | None = Field(default=None, description="未定、缺失或临床理由。")

    @model_validator(mode="after")
    def consistent_answer_status(self):
        if self.answer_status == AnswerStatus.ANSWERED:
            if self.value is None and self.value_list is None:
                raise ValueError("Answered item requires a value or value list")
        elif self.value is not None or self.value_list is not None:
            raise ValueError("Unfilled, undetermined or not-applicable item cannot carry an answer value")
        return self


class RepeatedItemInstance(ContractModel):
    item_instance_id: NonEmptyStr = Field(pattern=r"^[A-Za-z0-9\-.]{1,64}$", description="重复问题、U对象或完整动作组的稳定实例身份；对应FHIR item.id。")
    parent_link_id: NonEmptyStr = Field(description="所属重复group的linkId。")
    answers: tuple[tuple[NonEmptyStr, AnswerValue], ...] = Field(description="组内非重复子项linkId到答案的有序不可变映射。")
    children: tuple[RepeatedItemInstance, ...] = Field(default=(), description="嵌套重复group实例，保留每层FHIR item.id。")


class QuestionnaireItem(ContractModel):
    link_id: NonEmptyStr = Field(description="FHIR linkId兼容的稳定条目身份。")
    text: NonEmptyStr = Field(description="冻结的题目或分组文本。")
    item_type: Literal["group", "display", "choice", "string", "text", "boolean", "integer", "decimal", "date"] = Field(description="受控FHIR表单子集。")
    required: bool = Field(default=False, description="启用时是否必填。")
    repeats: bool = Field(default=False, description="choice多选或group对象式重复。")
    options: tuple[NonEmptyStr, ...] = Field(default=(), description="choice允许值。")
    enable_when_link_id: NonEmptyStr | None = Field(default=None, description="受控单一前置启用条件来源。")
    enable_when_value: NonEmptyStr | None = Field(default=None, description="启用所需答案；无条件为null。")
    children: tuple[QuestionnaireItem, ...] = Field(default=(), description="group子项；其他类型为空。")


class Questionnaire(VersionedObject):
    questionnaire_id: NonEmptyStr = Field(description="问卷稳定身份。")
    canonical: NonEmptyStr = Field(description="FHIR Questionnaire canonical URL。")
    version: NonEmptyStr = Field(description="问卷冻结版本。")
    title: NonEmptyStr = Field(description="医生端标题。")
    items: tuple[QuestionnaireItem, ...] = Field(description="Q1至Q5及受控重复group。")
    freeze_status: Literal["DRAFT", "FROZEN", "SUPERSEDED"] = Field(description="问卷临床内容冻结状态。")
    data_origin: DataOrigin = Field(description="合成工程表单或真实研究表单。")


class QuestionnaireResponse(ContractModel):
    response_id: NonEmptyStr = Field(description="响应稳定身份。")
    questionnaire_ref: ArtifactRef = Field(description="确切问卷版本和hash。")
    status: Literal["in-progress", "completed", "amended", "entered-in-error", "stopped"] = Field(description="FHIR响应状态。")
    answers: tuple[tuple[NonEmptyStr, AnswerValue], ...] = Field(description="非重复题目的有序答案映射。")
    repeated_groups: tuple[RepeatedItemInstance, ...] = Field(default=(), description="Q1d问题及Q2b完整动作组的稳定对象实例。")
    authored: ISODateTime = Field(description="实际提交时间。")


class ClinicalCRF(VersionedObject):
    reviewer_assignment_id: NonEmptyStr = Field(description="真实评审分配身份。")
    checkpoint_revision: NonEmptyStr = Field(description="当前临床CP修订。")
    packet_ref: ArtifactRef = Field(description="实际评审许可包。")
    questionnaire_ref: ArtifactRef = Field(description="实际问卷版本。")
    clinical_content_sha256: Sha256 = Field(description="实际评审临床内容hash。")
    review_phase: Literal["PHASE_1_INDEPENDENT", "PHASE_1_CONFIRMATION", "PHASE_2_ANONYMOUS_PLANS"] = Field(description="当前时点独立、归并确认或匿名计划评价阶段。")
    reference_version: NonEmptyStr = Field(description="参考形成规则版本。")
    submitted_at: ISODateTime = Field(description="实际提交时间。")
    response: QuestionnaireResponse = Field(description="原始回答及重复对象实例。")
    output_id: NonEmptyStr | None = Field(description="阶段二匿名计划ID；阶段一为null。")
    output_sha256: Sha256 | None = Field(description="阶段二匿名计划hash；阶段一为null。")
    locked: bool = Field(description="是否已锁定；锁定后不得以匿名计划反向修改Q1/Q2。")
    data_origin: DataOrigin = Field(description="真实审核或合成工程数据。")


class RequiredAction(ContractModel):
    action_code: NonEmptyStr = Field(description="冻结动作目录代码或受控扩展。")
    target: NonEmptyStr = Field(description="动作目标。")
    parameters: tuple[tuple[NonEmptyStr, str], ...] = Field(default=(), description="动作必要参数的有序映射。")
    timing: NonEmptyStr | None = Field(default=None, description="关键时间约束。")
    depends_on_action_codes: tuple[NonEmptyStr, ...] = Field(default=(), description="组内必要顺序约束。")


class AcceptablePlanGroup(ContractModel):
    plan_group_id: NonEmptyStr = Field(description="完整替代组合身份；组间OR，组内AND。")
    required_actions: tuple[RequiredAction, ...] = Field(description="必须共同满足的完整动作组合。")
    required_uncertainty_ids: tuple[NonEmptyStr, ...] = Field(default=(), description="必须解决的参考U对象。")
    prerequisites: tuple[NonEmptyStr, ...] = Field(default=(), description="组合前置条件。")
    prohibited_actions: tuple[RequiredAction, ...] = Field(default=(), description="禁止或明显过量动作。")
    timing_constraints: tuple[NonEmptyStr, ...] = Field(default=(), description="关键时序约束。")
    confirmation_votes: int = Field(ge=0, le=5, description="完整组合实际确认票数，不拼接孤立动作票。")
    status: Literal["PROPOSED", "CONFIRMED", "NO_CONSENSUS", "UNDETERMINED"] = Field(description="整组确认状态。")


class AcceptablePlanReference(VersionedObject):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    checkpoint_ref: ArtifactRef = Field(description="当前临床CP版本。")
    mode: DecisionMode = Field(description="该完整替代组集合对应Mode。")
    groups: tuple[AcceptablePlanGroup, ...] = Field(description="充分替代动作组，组间OR。")
    reference_status: Literal["FORMED", "NO_CONSENSUS", "INSUFFICIENT_CLINICAL_INFORMATION", "NOT_COMPLETED"] = Field(description="参考形成状态，与专家个人回答分离。")
    source_response_refs: tuple[ArtifactRef, ...] = Field(description="真实五人原始响应及确认轮记录。")
    locked_before_output_release: bool = Field(description="是否在匿名计划开放前锁定。")
    data_origin: DataOrigin = Field(description="参考数据性质。")


class ModeConsensus(ContractModel):
    mode: DecisionMode = Field(description="被评价的Mode。")
    acceptable_votes: int = Field(ge=0, le=5, description="明确可接受票数。")
    unacceptable_votes: int = Field(ge=0, le=5, description="明确不可接受票数。")
    undetermined_votes: int = Field(ge=0, le=5, description="不能判断票数。")
    status: Literal["ACCEPTABLE", "UNACCEPTABLE", "UNDETERMINED"] = Field(description="至少4/5同类别才形成明确参考。")


class CommonEvaluationSet(VersionedObject):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    checkpoint_refs: tuple[ArtifactRef, ...] = Field(description="查看系统输出前冻结的共同CP集合。")
    planned_run_refs: tuple[ArtifactRef, ...] = Field(description="全部预定运行矩阵，技术失败不删分母。")
    mode_consensus_refs: tuple[ArtifactRef, ...] = Field(description="逐CP三Mode共识记录。")
    plan_reference_refs: tuple[ArtifactRef, ...] = Field(description="每个可接受Mode的完整动作约束。")
    frozen_before_output: bool = Field(description="集合是否在输出开放前冻结。")
    exclusion_reasons: tuple[tuple[NonEmptyStr, NonEmptyStr], ...] = Field(default=(), description="非共同CP的具体预定原因，不按输出事后排除。")
    data_origin: DataOrigin = Field(description="集合数据性质。")


class EnvironmentAuditPlan(VersionedObject):
    cohort_ref: ArtifactRef = Field(description="来源队列版本。")
    sampling_seed: NonEmptyStr = Field(description="患者级抽样种子。")
    patient_ids: tuple[NonEmptyStr, ...] = Field(description="第一层审核患者清单，默认目标100。")
    full_reconstruction_patient_ids: tuple[NonEmptyStr, ...] = Field(description="完整双人原文重建患者，默认30且为前者子集。")
    target_episode_scope: NonEmptyStr = Field(description="目标Episode范围与审核边界。")
    inclusion_probabilities: tuple[tuple[NonEmptyStr, float], ...] | None = Field(default=None, description="非等概率抽样时的已知入样概率。")
    status: Literal["PLANNED", "IN_PROGRESS", "LOCKED"] = Field(description="审核计划状态。")
    data_origin: DataOrigin = Field(description="审核计划数据性质。")

    @model_validator(mode="after")
    def subset_and_unique(self):
        if len(set(self.patient_ids)) != len(self.patient_ids):
            raise ValueError("Duplicate audit patient")
        if not set(self.full_reconstruction_patient_ids).issubset(self.patient_ids):
            raise ValueError("Full reconstruction sample must be a subset")
        return self


class AuditAssignment(VersionedObject):
    assignment_id: NonEmptyStr = Field(description="独立审核任务身份。")
    plan_ref: ArtifactRef = Field(description="审核计划版本。")
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    reviewer_id: NonEmptyStr = Field(description="实际分配人员身份，不由程序虚构提交。")
    assignment_role: Literal["INDEPENDENT_REVIEWER_1", "INDEPENDENT_REVIEWER_2", "ADJUDICATOR"] = Field(description="双人重建或第三人裁定角色。")
    permitted_source_refs: tuple[ArtifactRef, ...] = Field(description="可读取的原始资料；首轮不含模型候选和理由。")
    blinded_to_model_output: bool = Field(description="是否在模型输出开放前独立重建。")
    status: Literal["ASSIGNED", "SUBMITTED", "LOCKED", "ADJUDICATED"] = Field(description="只有实际提交才计人工完成。")
    data_origin: DataOrigin = Field(description="任务数据性质。")


class OriginAnnotation(VersionedObject):
    assignment_ref: ArtifactRef = Field(description="任务、范围及hash绑定。")
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    reviewer_id: NonEmptyStr = Field(description="实际提交人员。")
    blindness_attested: bool = Field(description="提交者盲态声明。")
    read_source_refs: tuple[ArtifactRef, ...] = Field(description="实际阅读全文来源清单。")
    finding_id: NonEmptyStr = Field(description="独立发现稳定身份。")
    finding_type: Literal["DOCUMENTED_MANAGEMENT_EVENT", "RESEARCH_OPPORTUNITY", "EVIDENCE_OBJECT", "TRANSITION"] = Field(description="发现类型。")
    source_anchor_refs: tuple[ArtifactRef, ...] = Field(description="发现原文锚点。")
    object_match_proposal: NonEmptyStr | None = Field(description="对象匹配提案；未定为null。")
    unresolved_items: tuple[NonEmptyStr, ...] = Field(default=(), description="未决事项。")
    submitted_at: ISODateTime = Field(description="提交时间。")
    locked_at: ISODateTime | None = Field(description="锁定时间；未锁为null。")
    completeness_declaration: Literal["EXHAUSTIVE_WITHIN_DECLARED_SCOPE", "NOT_EXHAUSTIVE", "UNDETERMINED"] = Field(description="实际审核范围的穷尽声明，控制Recall报告。")
    data_origin: DataOrigin = Field(description="真实或合成标注。")


class AdjudicationRecord(VersionedObject):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    finding_id: NonEmptyStr = Field(description="争议发现身份。")
    original_annotation_refs: tuple[ArtifactRef, ...] = Field(min_length=2, max_length=2, description="两份原始独立意见，不覆盖原件。")
    adjudicator_id: NonEmptyStr = Field(description="实际第三人。")
    adjudicator_actor_ref: ArtifactRef = Field(description="第三人身份及分配记录。")
    decision: Literal["ACCEPT_FIRST", "ACCEPT_SECOND", "NEW_ADJUDICATED_OBJECT", "UNDETERMINED"] = Field(description="裁定结果。")
    adjudicated_object_ref: ArtifactRef | None = Field(description="新裁定对象；未形成或采用原件可为null。")
    basis: NonEmptyStr = Field(description="第三人依据原文作出的理由。")
    source_anchor_refs: tuple[ArtifactRef, ...] = Field(description="裁定原文依据。")
    data_origin: DataOrigin = Field(description="真实或合成裁定。")


class BeliefReference(ContractModel):
    reference_belief_id: NonEmptyStr = Field(description="独立参考B对象身份，不注入模型提示。")
    dimension: BeliefDimension = Field(description="B维度。")
    consensus_value: NonEmptyStr | None = Field(description="五人共识类别；未形成为null。")
    status: Literal["CONSENSUS", "NO_CONSENSUS", "INSUFFICIENT_CLINICAL_INFORMATION", "NOT_COMPLETED"] = Field(description="共识状态。")
    response_refs: tuple[ArtifactRef, ...] = Field(description="原始五人回答。")


class UncertaintyReference(ContractModel):
    reference_uncertainty_id: NonEmptyStr = Field(description="独立参考U对象身份。")
    existence_status: Literal["PRESENT", "ABSENT", "NO_CONSENSUS", "UNDETERMINED"] = Field(description="存在性单独统计。")
    state_status: UncertaintyStatus | Literal["NO_CONSENSUS"] = Field(description="状态单独统计。")
    blocking_status: Literal["YES", "NO", "UNCERTAIN", "NO_CONSENSUS"] = Field(description="阻断性单独统计。")
    response_refs: tuple[ArtifactRef, ...] = Field(description="原始五人回答及归并确认。")


class Q4Majority(ContractModel):
    major_votes: int = Field(ge=0, le=5, description="Major实际票数。")
    non_major_votes: int = Field(ge=0, le=5, description="NONE/MINOR/MODERATE实际票数。")
    uncertain_votes: int = Field(ge=0, le=5, description="Uncertain票数，不计非Major。")
    status: Literal["MAJOR", "NON_MAJOR", "UNDETERMINED"] = Field(description="至少4/5形成二元参考。")
