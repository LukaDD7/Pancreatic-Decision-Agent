from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import Field, model_validator

from .common import ArtifactRef, ContractModel, DataOrigin, NonEmptyStr, Sha256, VersionedObject


class ModelEvidence(ContractModel):
    model_evidence_id: NonEmptyStr = Field(description="模型自己的观察身份，不注入独立参考ID。")
    permitted_citation_id: NonEmptyStr = Field(description="许可引文目录内身份。")
    exact_quote: str = Field(description="模型实际引用的许可原文。")
    reported_clinical_object: NonEmptyStr = Field(description="模型对原文所指对象的描述。")
    assertion_state: Literal["POSITIVE", "NEGATIVE", "INDETERMINATE", "NOT_MENTIONED"] = Field(description="模型报告的事实状态。")
    availability_understanding: Literal["AVAILABLE_NOW", "PLANNED", "HISTORICAL", "UNKNOWN"] = Field(description="模型对当前可用性的理解，不是独立时间认证。")


class BeliefDimension(str, Enum):
    ANATOMY = "ANATOMY"
    BIOLOGY = "BIOLOGY"
    PATIENT_CONDITION = "PATIENT_CONDITION"


class ModelBelief(ContractModel):
    belief_id: NonEmptyStr = Field(description="模型自己的B对象身份。")
    dimension: BeliefDimension = Field(description="解剖、生物学或患者条件维度。")
    dictionary_version: NonEmptyStr = Field(description="DRAFT或冻结字典版本。")
    state_value: NonEmptyStr = Field(description="具体维度状态值，不使用跨维度无意义统一枚举。")
    status: Literal["DETERMINED", "INDETERMINATE", "INSUFFICIENT_INFORMATION", "NOT_ASSESSED"] = Field(description="明确判断、无法判断、资料不足与未评估分开。")
    support_evidence_ids: tuple[NonEmptyStr, ...] = Field(default=(), description="支持证据的模型观察ID。")
    conflict_evidence_ids: tuple[NonEmptyStr, ...] = Field(default=(), description="冲突证据的模型观察ID。")
    reason: NonEmptyStr | None = Field(description="无法判断或资料不足原因；明确判断可为null。")


class CognitiveBelief(ModelBelief):
    """A judgment about one clinical question, scoped only where necessary."""

    belief_type: NonEmptyStr
    clinical_scope: NonEmptyStr | None = None
    assessment_time: NonEmptyStr | None = None
    treatment_context: NonEmptyStr | None = None
    status: Literal['DETERMINED', 'INDETERMINATE', 'INSUFFICIENT_INFORMATION', 'NOT_ASSESSED', 'NOT_APPLICABLE']
    reason: NonEmptyStr | None = Field(description='模型对该认知判断及其限度的依据。')


class UncertaintyStatus(str, Enum):
    UNRESOLVED = "UNRESOLVED"
    PARTIALLY_RESOLVED = "PARTIALLY_RESOLVED"
    RESOLVED = "RESOLVED"
    NO_LONGER_RELEVANT = "NO_LONGER_RELEVANT"
    UNDETERMINED = "UNDETERMINED"


class ModelUncertainty(ContractModel):
    uncertainty_id: NonEmptyStr = Field(description="模型自己的U对象身份。")
    question: NonEmptyStr = Field(description="待解决问题描述。")
    next_key_step: NonEmptyStr | None = Field(description="模型认为可改变判断的下一步；未定为null。")
    existence: Literal["PRESENT", "ABSENT", "UNDETERMINED"] = Field(description="问题存在性。")
    status: UncertaintyStatus = Field(description="五类问题状态。")
    blocking: Literal["YES", "NO", "UNCERTAIN"] = Field(description="对当前管理方向的阻断性。")
    support_evidence_ids: tuple[NonEmptyStr, ...] = Field(default=(), description="支持证据的模型观察ID。")
    potentially_decisive_evidence: NonEmptyStr | None = Field(description="可能改变判断的证据；未定为null。")


class MemoryUpdate(ContractModel):
    update_id: NonEmptyStr = Field(description="更新日志条目身份。")
    component: Literal["E", "B", "U"] = Field(description="更新发生的记忆组件。")
    previous_object_id: NonEmptyStr | None = Field(description="旧模型对象；新增为null。")
    current_object_id: NonEmptyStr | None = Field(description="新模型对象；删除请求不用于自动解决U。")
    update_type: Literal["KEPT", "MODIFIED", "ADDED", "NOT_REASSESSED"] = Field(description="保持、修改、新增或未再次评估。")
    basis_citation_ids: tuple[NonEmptyStr, ...] = Field(default=(), description="本次实际许可输入引文。")
    reason: NonEmptyStr = Field(description="程序对齐和模型更新的具体依据。")


class PatientMemorySnapshot(VersionedObject):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    episode_id: NonEmptyStr = Field(description="Episode身份。")
    checkpoint_ref: ArtifactRef = Field(description="当前临床CP版本。")
    run_id: NonEmptyStr = Field(description="模型轨迹运行身份。")
    system_version: NonEmptyStr = Field(description="产生记忆的系统版本。")
    input_packet_hash: Sha256 = Field(description="当前许可输入hash。")
    previous_memory_ref: ArtifactRef | None = Field(description="前一锁定模型记忆；首CP为null。")
    memory_policy_version: NonEmptyStr = Field(description="E/B/U更新和对象匹配政策版本。")
    evidence: tuple[ModelEvidence, ...] = Field(description="E：模型观察，不进入独立事实台账。")
    beliefs: tuple[CognitiveBelief | ModelBelief, ...] = Field(description="B：模型患者状态表征。")
    uncertainties: tuple[ModelUncertainty, ...] = Field(description="U：模型问题表征。")
    update_log: tuple[MemoryUpdate, ...] = Field(description="保留、修改、新增及未再评估日志。")
    raw_output_ref: ArtifactRef = Field(description="原始模型输出封存件。")
    data_origin: DataOrigin = Field(description="记忆数据性质。")


class ConditionPredicate(ContractModel):
    predicate_id: NonEmptyStr = Field(description="条件内谓词实例身份。")
    operator: Literal["EXISTS", "NOT_EXISTS", "EQUALS", "NOT_EQUALS", "THRESHOLD", "CLINICAL_JUDGMENT"] = Field(description="可显式核验的结构化谓词类型。")
    subject: NonEmptyStr = Field(description="谓词作用的证据、问题或状态对象。")
    value: NonEmptyStr | None = Field(description="比较值或临床判断描述；存在性谓词为null。")
    unit: NonEmptyStr | None = Field(description="阈值单位；无为null。")
    value_type: Literal["STRING", "NUMBER", "BOOLEAN", "CLINICAL_CATEGORY"] | None = Field(description="值类型；无值为null。")


class CommitmentMeaning(ContractModel):
    """Portable management logic with no patient values or historical free text."""

    intent: Literal['CLARIFY_DIAGNOSIS', 'CLARIFY_DISEASE_EXTENT', 'EVALUATE_RESECTABILITY',
                    'REASSESS_TREATMENT_RESPONSE', 'OPTIMIZE_PATIENT_CONDITION', 'REASSESS_MANAGEMENT']
    if_satisfied: Literal['ADVANCE_PLAN', 'CONTINUE_CURRENT_PLAN', 'DEFER_AND_REASSESS', 'REDIRECT_PLAN']
    if_not_satisfied: Literal['ADVANCE_PLAN', 'CONTINUE_CURRENT_PLAN', 'DEFER_AND_REASSESS', 'REDIRECT_PLAN']
    if_undetermined: Literal['ADVANCE_PLAN', 'CONTINUE_CURRENT_PLAN', 'DEFER_AND_REASSESS', 'REDIRECT_PLAN']


class CommitmentReview(ContractModel):
    commitment_id: NonEmptyStr
    commitment_ref: ArtifactRef
    operation: Literal['RETAIN_COMMITMENT', 'REASSESS_COMMITMENT', 'REVISE_COMMITMENT', 'RETIRE_COMMITMENT']
    agent_condition_status: Literal['SATISFIED', 'NOT_SATISFIED', 'UNDETERMINED']
    reason: NonEmptyStr


class ConditionCommitment(VersionedObject):
    commitment_id: NonEmptyStr = Field(description="锁定条件承诺身份。")
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    checkpoint_ref: ArtifactRef = Field(description="承诺产生的临床CP版本。")
    output_sha256: Sha256 = Field(description="产生承诺的完整DecisionPlan输出hash。")
    depends_on_evidence_ids: tuple[NonEmptyStr, ...] = Field(default=(), description="依赖的模型证据对象。")
    depends_on_uncertainty_ids: tuple[NonEmptyStr, ...] = Field(default=(), description="依赖的模型问题对象。")
    constrained_next_step: NonEmptyStr = Field(description="条件约束的下一步骤。")
    original_expression: NonEmptyStr = Field(description="模型原始条件表述。")
    predicates: tuple[ConditionPredicate, ...] = Field(min_length=1, description="显式结构化条件，不用文本相似度决定满足。")
    predicate_combination: Literal["ALL", "ANY"] = Field(description="谓词组合关系。")
    on_satisfied: NonEmptyStr = Field(description="满足时保持、调整或转向的后果。")
    on_not_satisfied: NonEmptyStr = Field(description="不满足时的后果。")
    on_undetermined: NonEmptyStr = Field(description="无法判断时的后果。")
    supersedes_commitment_ref: ArtifactRef | None = Field(description="有依据修订的旧承诺；首版为null。")
    revision_reason: NonEmptyStr | None = Field(description="修订理由；未修订为null。")
    depends_on_belief_ids: tuple[NonEmptyStr, ...] = Field(default=(), exclude_if=lambda ids: not ids)
    meaning: CommitmentMeaning | None = Field(default=None, exclude_if=lambda value: value is None)
    data_origin: DataOrigin = Field(description="承诺数据性质。")


class ActionInstance(ContractModel):
    action_instance_id: NonEmptyStr = Field(description="本计划内动作实例身份；相同code可有多个实例。")
    action_code: NonEmptyStr = Field(description="动作目录类别或受控OTHER扩展。")
    dictionary_version: NonEmptyStr = Field(description="动作目录版本。")
    target: NonEmptyStr = Field(description="动作目标对象。")
    parameters: tuple[tuple[NonEmptyStr, str], ...] = Field(default=(), description="与冻结动作语义映射核对的动作参数有序映射。")
    purpose: NonEmptyStr = Field(description="该实例的目的。")
    evidence_refs: tuple[NonEmptyStr, ...] = Field(default=(), description="支持的模型证据ID。")
    uncertainty_refs: tuple[NonEmptyStr, ...] = Field(default=(), description="相关模型U对象ID。")
    timing: NonEmptyStr = Field(description="可读取的时限表达。")
    depends_on_action_ids: tuple[NonEmptyStr, ...] = Field(default=(), description="依赖动作实例ID，不是动作类别。")
    prerequisites: tuple[NonEmptyStr, ...] = Field(default=(), description="前置条件。")
    parallel_group: NonEmptyStr | None = Field(description="可并行动作组；无组为null。")
    semantic_mapping_status: Literal["MAPPED", "OTHER_UNMAPPED", "UNDETERMINED"] = Field(description="扩展动作的语义映射状态。")


class DecisionMode(str, Enum):
    ADVANCE = "ADVANCE"
    HOLD_FOR_EVIDENCE = "HOLD_FOR_EVIDENCE"
    REDIRECT = "REDIRECT"


class DecisionPlan(VersionedObject):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    run_id: NonEmptyStr = Field(description="模型轨迹运行身份。")
    checkpoint_ref: ArtifactRef = Field(description="当前临床CP版本。")
    task_ref: ArtifactRef = Field(description="当前任务定义。")
    input_packet_hash: Sha256 = Field(description="当前许可输入hash。")
    memory_ref: ArtifactRef = Field(description="当前E/B/U模型记忆。")
    mode: DecisionMode = Field(description="唯一临床管理模式；技术失败不产生第四种Mode。")
    plan_state: Literal["ACTIONS_PROPOSED", "NO_NEW_ACTION"] = Field(description="是否有新动作；充分性另由临床参考判断。")
    actions: tuple[ActionInstance, ...] = Field(description="完整多动作计划及实例依赖。")
    proposed_next_step: NonEmptyStr | None = Field(description="模型建议下一步；无新增动作为null，与TaskContract字段分离。")
    unresolved_issue_refs: tuple[NonEmptyStr, ...] = Field(default=(), description="模型U对象ID。")
    supporting_evidence_refs: tuple[NonEmptyStr, ...] = Field(default=(), description="模型E对象ID。")
    commitment_ids: tuple[NonEmptyStr, ...] = Field(default=(), description="本计划锁定或承接的条件承诺ID；新承诺反向绑定本计划完整hash，避免循环内容hash。")
    inherited_commitment_refs: tuple[ArtifactRef, ...] = Field(default=(), description="本计划显式承接的既往承诺完整对象引用；当前新承诺不列入，避免与反向计划hash形成循环。")
    supporting_belief_refs: tuple[ArtifactRef, ...] = Field(default=(), exclude_if=lambda refs: not refs)
    commitment_reviews: tuple[CommitmentReview, ...] = Field(default=(), exclude_if=lambda rows: not rows)
    retired_commitment_ids: tuple[NonEmptyStr, ...] = Field(default=(), exclude_if=lambda ids: not ids)
    alternative_pathway: NonEmptyStr | None = Field(description="REDIRECT替代方向；不适用为null。")
    reassessment_plan: NonEmptyStr | None = Field(description="再评估安排；不适用为null。")
    raw_output_ref: ArtifactRef = Field(description="原始模型输出封存件。")
    data_origin: DataOrigin = Field(description="计划数据性质。")

    @model_validator(mode="after")
    def valid_action_graph(self):
        ids = [action.action_instance_id for action in self.actions]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate action instance IDs")
        known = set(ids)
        if any(dep not in known for action in self.actions for dep in action.depends_on_action_ids):
            raise ValueError("Unknown action dependency")
        visiting: set[str] = set()
        visited: set[str] = set()
        by_id = {action.action_instance_id: action for action in self.actions}
        def visit(action_id: str):
            if action_id in visiting:
                raise ValueError("Action dependency cycle")
            if action_id in visited:
                return
            visiting.add(action_id)
            for dep in by_id[action_id].depends_on_action_ids:
                visit(dep)
            visiting.remove(action_id)
            visited.add(action_id)
        for action_id in ids:
            visit(action_id)
        if self.plan_state == "NO_NEW_ACTION" and self.actions:
            raise ValueError("NO_NEW_ACTION cannot contain actions")
        if self.plan_state == "ACTIONS_PROPOSED" and not self.actions:
            raise ValueError("ACTIONS_PROPOSED requires actions")
        return self


class CognitiveTransition(VersionedObject):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    transition_ref: ArtifactRef = Field(description="独立审核允许的研究转换。")
    previous_memory_ref: ArtifactRef = Field(description="同一轨迹前记忆hash绑定。")
    current_memory_ref: ArtifactRef = Field(description="同一轨迹当前记忆hash绑定。")
    perceived_evidence_changes: tuple[NonEmptyStr, ...] = Field(description="模型感知变化声明；正确性由独立scorer评价。")
    belief_changes: tuple[NonEmptyStr, ...] = Field(description="模型B前后状态及对象匹配记录ID。")
    uncertainty_changes: tuple[NonEmptyStr, ...] = Field(description="模型U新增、保持、解决、重开等记录ID。")
    match_status: Literal["MATCHED", "AMBIGUOUS", "UNMATCHED", "PARTIAL"] = Field(description="跨CP对象匹配状态；多义不强行计分。")
    data_origin: DataOrigin = Field(description="认知转移数据性质。")


class ConditionAssessment(VersionedObject):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    commitment_ref: ArtifactRef = Field(description="被核验的锁定承诺，不覆盖原件。")
    checkpoint_ref: ArtifactRef = Field(description="进行评估的当前临床CP。")
    status: Literal["SATISFIED", "NOT_SATISFIED", "UNDETERMINED"] = Field(description="条件满足、不满足或无法判断。")
    evidence_refs: tuple[ArtifactRef, ...] = Field(description="当前许可证据依据。")
    assessor_ref: ArtifactRef = Field(description="实际程序、模型或独立核验主体记录。")
    basis: NonEmptyStr = Field(description="逐谓词判断及核验范围。")
    data_origin: DataOrigin = Field(description="条件评估数据性质。")


class DecisionTransition(VersionedObject):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    transition_ref: ArtifactRef = Field(description="研究转换版本。")
    previous_plan_ref: ArtifactRef = Field(description="前一锁定DecisionPlan及hash。")
    current_plan_ref: ArtifactRef = Field(description="当前DecisionPlan及hash。")
    previous_mode: DecisionMode = Field(description="前一模型Mode。")
    current_mode: DecisionMode = Field(description="当前模型Mode。")
    action_change_ids: tuple[NonEmptyStr, ...] = Field(description="动作实例变化记录。")
    condition_change_ids: tuple[NonEmptyStr, ...] = Field(description="条件承诺新增、保持或修订记录。")
    rationale_change: NonEmptyStr = Field(description="模型建议理由变化描述。")
    data_origin: DataOrigin = Field(description="决策转移数据性质。")
