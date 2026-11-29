from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import Field, model_validator

from .common import (
    ArtifactRef, ContractModel, DataOrigin, FreezeStatus, ISODateTime, NonEmptyStr,
    Sha256, ValidationReceipt, VersionedObject,
)


class VerificationStatus(str, Enum):
    PROPOSED = "PROPOSED"
    SOURCE_SUPPORTED = "SOURCE_SUPPORTED"
    MECHANICALLY_VALID = "MECHANICALLY_VALID"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    REJECTED = "REJECTED"
    NOT_REVIEWED = "NOT_REVIEWED"
    VALID = "VALID"
    INVALID = "INVALID"
    UNDETERMINED = "UNDETERMINED"


class TimePrecision(str, Enum):
    SECOND = "SECOND"
    MINUTE = "MINUTE"
    DAY = "DAY"
    MONTH = "MONTH"
    UNKNOWN = "UNKNOWN"


class TimeRole(str, Enum):
    EVENT = "EVENT"
    EXAM = "EXAM"
    SAMPLE = "SAMPLE"
    RECORDED = "RECORDED"
    REPORT = "REPORT"
    VERIFIED = "VERIFIED"
    AVAILABLE = "AVAILABLE"


class EvidenceTime(ContractModel):
    role: TimeRole = Field(description="时间原始角色，禁止把report或verified改名冒充available。")
    value: NonEmptyStr | None = Field(description="原始时间字符串；缺失为null。")
    precision: TimePrecision = Field(description="原始时间精度。")
    source_anchor_ref: ArtifactRef | None = Field(description="时间来源锚点；缺失为null。")
    status: VerificationStatus = Field(description="时间角色与取值的核验状态。")
    basis: NonEmptyStr = Field(description="时间角色判断依据及政策版本。")
    supporting_anchor_refs: tuple[ArtifactRef, ...] = Field(default=(), description="支持该可用性时间的来源锚点。")
    conflicting_anchor_refs: tuple[ArtifactRef, ...] = Field(default=(), description="冲突来源锚点；存在时不得自动认证。")


class SourceAnchor(ContractModel):
    anchor_id: NonEmptyStr = Field(description="锚点稳定身份。")
    source_id: NonEmptyStr = Field(description="来源文书身份。")
    source_version: NonEmptyStr = Field(description="来源正文版本。")
    source_sha256: Sha256 = Field(description="该坐标域对应正文hash。")
    coordinate_unit: Literal["UNICODE_CODEPOINT", "ORIGINAL_FIELD_PATH"] = Field(description="坐标单位或结构化字段路径域。")
    start: int | None = Field(ge=0, description="半开区间起点；结构化字段为null。")
    end: int | None = Field(ge=0, description="半开区间终点；结构化字段为null。")
    field_path: NonEmptyStr | None = Field(description="结构化原始字段路径；正文区间为null。")
    exact_quote: str = Field(description="对应正文原文或原始字段文本，不跨文书拼接。")

    @model_validator(mode="after")
    def valid_coordinates(self):
        text_range = self.start is not None or self.end is not None
        if self.coordinate_unit == "UNICODE_CODEPOINT":
            if not text_range or self.start is None or self.end is None or self.end < self.start or self.field_path is not None:
                raise ValueError("Invalid text coordinate domain")
            if self.exact_quote != "" and self.end - self.start != len(self.exact_quote):
                raise ValueError("Quote and coordinate length differ")
        elif text_range or self.field_path is None:
            raise ValueError("Invalid field coordinate domain")
        return self


class AssertionState(str, Enum):
    POSITIVE = "POSITIVE"
    NEGATIVE = "NEGATIVE"
    INDETERMINATE = "INDETERMINATE"
    NOT_MENTIONED = "NOT_MENTIONED"


class AcquisitionStatus(str, Enum):
    OBTAINED = "OBTAINED"
    PLANNED_NOT_OBTAINED = "PLANNED_NOT_OBTAINED"
    UNKNOWN = "UNKNOWN"


class ProcessingStatus(str, Enum):
    RECOGNIZED = "RECOGNIZED"
    RECOGNITION_REVIEW_REQUIRED = "RECOGNITION_REVIEW_REQUIRED"
    PROGRAM_NOT_RECOGNIZED = "PROGRAM_NOT_RECOGNIZED"


class SourceMatchStatus(str, Enum):
    EXACT = "EXACT"
    CANDIDATE = "CANDIDATE"
    AMBIGUOUS = "AMBIGUOUS"
    NOT_FOUND_IN_DELIVERY = "NOT_FOUND_IN_DELIVERY"
    INSUFFICIENT_CITATION = "INSUFFICIENT_CITATION"


class VersionRelation(ContractModel):
    relation_type: Literal["SUPERSEDES", "INVALIDATES", "SAME_OBSERVATION_COPY"] = Field(description="版本关系类别。")
    target_version_ref: ArtifactRef = Field(description="关系指向的既有证据版本。")
    status: VerificationStatus = Field(description="关系独立或程序核验状态。")
    source_anchor_refs: tuple[ArtifactRef, ...] = Field(description="建立关系所依据的明确原文。")
    basis: NonEmptyStr = Field(description="关系判断主体、范围与依据。")


class EvidenceObject(VersionedObject):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    evidence_id: NonEmptyStr = Field(description="一次具体证据观察或报告对象身份。")
    clinical_object_id: NonEmptyStr = Field(description="可跨检查关联的临床对象；关联不等于合并观察。")
    encounter_id: NonEmptyStr | None = Field(description="就诊身份；未知为null。")
    test_id: NonEmptyStr | None = Field(description="检查或检验身份；未知为null。")
    identity_status: VerificationStatus = Field(description="对象身份与跨观察关联核验状态。")
    data_origin: DataOrigin = Field(description="对象数据性质。")


class EvidenceVersion(VersionedObject):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    evidence_id: NonEmptyStr = Field(description="所属证据观察身份。")
    evidence_version_id: NonEmptyStr = Field(description="该观察具体内容版本身份。")
    clinical_object_id: NonEmptyStr = Field(description="临床对象关联身份。")
    source_anchor: SourceAnchor = Field(description="该版本原文或结构化字段的唯一坐标域。")
    times: tuple[EvidenceTime, ...] = Field(description="事件、检查、记录、报告、审核和可用时间分角色保存。")
    assertion_state: AssertionState = Field(description="声明审核范围内的事实状态。")
    assertion_scope: NonEmptyStr | None = Field(description="NOT_MENTIONED等判断的明确审核范围；其他状态可为null。")
    acquisition_status: AcquisitionStatus = Field(description="已取得、计划尚未取得或未知。")
    processing_status: ProcessingStatus = Field(description="程序识别状态，与临床阴性分离。")
    source_match_status: SourceMatchStatus = Field(description="引用原报告匹配状态。")
    source_level: Literal["PRIMARY_REPORT", "SECONDARY_STATEMENT", "STRUCTURED_SOURCE"] = Field(description="来源等级。")
    relations: tuple[VersionRelation, ...] = Field(default=(), description="有来源依据的版本修订、失效或同观察副本关系。")
    source_binding_status: VerificationStatus = Field(description="来源hash、坐标和引文绑定状态。")
    availability_status: VerificationStatus = Field(description="available时间的独立核验状态。")
    independent_evidence_review_ref: ArtifactRef | None = Field(description="独立证据审核；未审核为null。")
    data_origin: DataOrigin = Field(description="证据数据性质。")

    @model_validator(mode="after")
    def consistent_assertion(self):
        if self.assertion_state == AssertionState.NOT_MENTIONED and self.assertion_scope is None:
            raise ValueError("NOT_MENTIONED requires an explicit reviewed scope")
        if self.acquisition_status == AcquisitionStatus.PLANNED_NOT_OBTAINED and self.source_match_status == SourceMatchStatus.NOT_FOUND_IN_DELIVERY:
            raise ValueError("A planned test is not a missing original report")
        return self


class EvidenceLedger(VersionedObject):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    objects: tuple[EvidenceObject, ...] = Field(description="观察对象，与具体版本分开。")
    versions: tuple[EvidenceVersion, ...] = Field(description="不可变证据内容版本。")
    source_manifest_ref: ArtifactRef = Field(description="实际读取来源清单。")
    identity_registry_ref: ArtifactRef = Field(description="对象身份注册表版本。")
    validation_receipt: ValidationReceipt = Field(description="局部来源与结构问题回执。")
    data_origin: DataOrigin = Field(description="台账数据性质。")


class SnapshotDisposition(str, Enum):
    INCLUDED = "INCLUDED"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    EXCLUDED = "EXCLUDED"


class EvidenceSnapshotEntry(ContractModel):
    evidence_version_ref: ArtifactRef = Field(description="证据确切版本及hash。")
    disposition: SnapshotDisposition = Field(description="纳入、待核或排除，不把缺失写成阴性。")
    reason_code: NonEmptyStr = Field(description="该投影决定的机器可读理由。")
    permitted_citation_ref: ArtifactRef | None = Field(description="获准引文身份；未获准为null。")
    availability_basis: NonEmptyStr = Field(description="当前时点可用性判断的政策与证据依据。")


class EvidenceSnapshot(VersionedObject):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    checkpoint_ref: ArtifactRef = Field(description="绑定的临床Checkpoint修订。")
    task_ref: ArtifactRef = Field(description="绑定任务定义。")
    visibility_policy_version: NonEmptyStr = Field(description="实际可见性政策版本。")
    entries: tuple[EvidenceSnapshotEntry, ...] = Field(description="逐条投影结果，含待核和排除原因。")
    snapshot_sha256: Sha256 = Field(description="来源版本、条目与许可政策共同绑定的规范hash。")
    data_origin: DataOrigin = Field(description="快照数据性质。")


class EpisodeRecord(VersionedObject):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    episode_id: NonEmptyStr = Field(description="候选或已审定Episode稳定身份。")
    management_goal: NonEmptyStr = Field(description="持续管理目标。")
    member_checkpoint_refs: tuple[ArtifactRef, ...] = Field(description="成员CP及其确切版本。")
    start_evidence_refs: tuple[ArtifactRef, ...] = Field(default=(), description="目标开始证据。")
    end_evidence_refs: tuple[ArtifactRef, ...] = Field(default=(), description="目标终止证据。")
    restart_evidence_refs: tuple[ArtifactRef, ...] = Field(default=(), description="目标重启证据。")
    boundary_proposal_status: VerificationStatus = Field(description="程序或模型边界提案状态。")
    independent_validity: VerificationStatus = Field(description="独立Episode边界审核，不从结构核验提升。")
    data_origin: DataOrigin = Field(description="Episode数据性质。")


class CheckpointRecord(VersionedObject):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    checkpoint_id: NonEmptyStr = Field(description="临床决策机会稳定身份，不是runtime checkpoint。")
    checkpoint_revision: NonEmptyStr = Field(description="临床CP内容修订。")
    episode_id: NonEmptyStr = Field(description="所属候选或审定Episode。")
    task_ref: ArtifactRef = Field(description="管理任务定义。")
    historical_event_status: VerificationStatus = Field(description="历史管理事件原文支持状态。")
    cp_origin: Literal["DOCUMENTED_MANAGEMENT", "RESEARCH_OPPORTUNITY"] = Field(description="CP起源。")
    opportunity_type: Literal["BEFORE_ACQUISITION", "AFTER_EVIDENCE_ARRIVAL", "MANAGEMENT_REASSESSMENT"] | None = Field(description="研究机会类型；不适用为null。")
    mechanical_status: Literal["PASS", "FAIL", "REVIEW_REQUIRED"] = Field(description="程序核验结果。")
    independent_validity: VerificationStatus = Field(description="独立CP有效性审核。")
    packet_status: Literal["DRAFT", "REVIEW_REQUIRED", "RELEASED", "SUPERSEDED"] = Field(description="材料许可状态。")
    evaluation_scope: Literal["PRIMARY", "NON_PRIMARY", "UNDETERMINED"] = Field(description="主评价任务范围。")
    evaluation_scope_basis: NonEmptyStr = Field(description="范围判定依据及规则版本。")
    management_event_refs: tuple[ArtifactRef, ...] = Field(default=(), description="相关管理事件，不等于CP本身。")
    source_anchor_refs: tuple[ArtifactRef, ...] = Field(description="CP边界与问题原文锚点。")
    candidate_graph_ref: ArtifactRef | None = Field(description="旧候选图来源；无图为null。")
    evidence_snapshot_ref: ArtifactRef | None = Field(description="当前证据快照；未构建为null。")
    packet_ref: ArtifactRef | None = Field(description="当前许可包；未发行为null。")
    migration_refs: tuple[ArtifactRef, ...] = Field(default=(), description="拆分、合并和旧新身份迁移记录。")
    data_origin: DataOrigin = Field(description="CP数据性质。")


class ComparabilityAssessment(ContractModel):
    status: VerificationStatus = Field(description="同管理问题与转换可比性的独立核验。")
    reviewer_ref: ArtifactRef | None = Field(description="独立审核记录；未审核为null。")
    basis: NonEmptyStr = Field(description="任务、对象、时间与依赖可比性依据。")
    review_input_sha256: Sha256 = Field(description="审核时两端CP和快照输入hash；更新后放行失效。")


class CheckpointTransition(VersionedObject):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    episode_id: NonEmptyStr = Field(description="所属Episode身份。")
    transition_id: NonEmptyStr = Field(description="研究转换稳定身份。")
    from_checkpoint_ref: ArtifactRef = Field(description="前一临床CP确切版本。")
    to_checkpoint_ref: ArtifactRef = Field(description="后一临床CP确切版本。")
    management_question_id: NonEmptyStr = Field(description="同一管理问题身份。")
    relation_type: Literal["EVIDENCE_DEPENDENCY", "MANAGEMENT_REASSESSMENT", "NAVIGATION_ONLY", "IDENTITY_DUPLICATE", "EVIDENCE_CITATION"] = Field(description="研究边与导航、重复、引用边分开。")
    ordering_evidence: tuple[ArtifactRef, ...] = Field(description="先后关系原文依据。")
    dependency_evidence: tuple[ArtifactRef, ...] = Field(default=(), description="管理依赖依据。")
    comparability_assessment: ComparabilityAssessment = Field(description="独立转换可比性。")
    mechanical_receipt: ValidationReceipt = Field(description="程序结构、身份和时间核验。")
    independent_review_ref: ArtifactRef | None = Field(description="独立转换审核；未审核为null。")
    independent_validity: VerificationStatus = Field(description="独立有效性，不继承mechanical PASS。")
    from_snapshot_hash: Sha256 = Field(description="前端证据快照hash。")
    to_snapshot_hash: Sha256 = Field(description="后端证据快照hash。")
    analysis_eligibility: Literal["ELIGIBLE", "REVIEW_REQUIRED", "INELIGIBLE"] = Field(description="由审核、可比性及端点许可共同派生。")
    data_origin: DataOrigin = Field(description="转换数据性质。")


class ChangeOrigin(str, Enum):
    CLINICAL_EVIDENCE = "CLINICAL_EVIDENCE"
    PROCESSING_CORRECTION = "PROCESSING_CORRECTION"
    POLICY_REVISION = "POLICY_REVISION"
    UNRESOLVED = "UNRESOLVED"


class EvidenceDelta(VersionedObject):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    delta_id: NonEmptyStr = Field(description="变化条目稳定身份。")
    event_group_id: NonEmptyStr = Field(description="同一对象同次变化的共享事件组，供冻结计数规则使用。")
    transition_ref: ArtifactRef = Field(description="已审核转换确切版本。")
    evidence_id: NonEmptyStr = Field(description="发生变化的证据观察身份。")
    before_version_ref: ArtifactRef | None = Field(description="前端版本；新增为null。")
    after_version_ref: ArtifactRef | None = Field(description="后端版本；失效为null。")
    change_type: Literal["ADDED", "REVISED", "INVALIDATED", "AVAILABILITY_CHANGED"] = Field(description="临床证据变化类别。")
    availability_before: NonEmptyStr = Field(description="前端可用性结构化摘要。")
    availability_after: NonEmptyStr = Field(description="后端可用性结构化摘要。")
    source_anchor_refs: tuple[ArtifactRef, ...] = Field(description="两端原文锚点。")
    object_match_ref: ArtifactRef = Field(description="独立对象匹配记录，不用文本相似度替代。")
    change_origin: ChangeOrigin = Field(description="临床变化、处理修复、政策修订或未定。")
    verification_status: VerificationStatus = Field(description="变化核验主体与范围状态。")
    verification_basis: NonEmptyStr = Field(description="对象、来源、时间及变化类型核验依据。")
    data_origin: DataOrigin = Field(description="Delta数据性质。")


class PermittedCitation(ContractModel):
    citation_id: NonEmptyStr = Field(description="许可引文身份。")
    evidence_version_ref: ArtifactRef = Field(description="对应证据版本。")
    source_id: NonEmptyStr = Field(description="医生可见来源身份。")
    source_version: NonEmptyStr = Field(description="许可正文版本。")
    permitted_text_sha256: Sha256 = Field(description="实际许可正文hash，不是原文hash。")
    start: int = Field(ge=0, description="许可正文字符区间起点。")
    end: int = Field(ge=0, description="许可正文字符区间终点。")
    exact_quote: str = Field(description="许可范围内可回查的原文。")


class ReleasePackage(VersionedObject):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    checkpoint_ref: ArtifactRef = Field(description="当前唯一临床CP版本。")
    task_ref: ArtifactRef = Field(description="模型或医生任务契约。")
    snapshot_ref: ArtifactRef = Field(description="许可材料来源快照。")
    packet_ref: ArtifactRef = Field(description="经独立语义审核冻结的packet。")
    clinical_content_sha256: Sha256 = Field(description="当前许可临床内容hash。")
    permitted_citations: tuple[PermittedCitation, ...] = Field(description="仅含当前许可文本范围的引用目录。")
    questionnaire_ref: ArtifactRef | None = Field(description="医生表单版本；模型任务可为null。")
    purpose: Literal["MODEL_DEVELOPMENT", "MODEL_FORMAL", "DOCTOR_REVIEW"] = Field(description="许可包用途。")
    packet_status: Literal["DRAFT", "REVIEW_REQUIRED", "RELEASED", "SUPERSEDED"] = Field(description="正式包放行状态。")
    data_origin: DataOrigin = Field(description="包数据性质；合成开发不得升级为真实审核。")


class ReplayInput(VersionedObject):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    run_id: NonEmptyStr = Field(description="本次模型运行身份。")
    release_ref: ArtifactRef = Field(description="唯一许可资料包及hash。")
    checkpoint_ref: ArtifactRef = Field(description="当前临床CP版本。")
    task_ref: ArtifactRef = Field(description="当前任务版本。")
    previous_memory_ref: ArtifactRef | None = Field(description="同轨迹前一锁定记忆；首CP为null。")
    previous_decision_ref: ArtifactRef | None = Field(description="同轨迹前一锁定计划；首CP为null。")
    condition_commitment_refs: tuple[ArtifactRef, ...] = Field(default=(), description="先前锁定条件承诺。")
    exact_input_sha256: Sha256 = Field(description="实际送入模型的许可输入hash。")
    cache_namespace: NonEmptyStr = Field(description="条件、患者及独立重复隔离命名空间。")
    data_origin: DataOrigin = Field(description="回放输入数据性质。")


class MigrationRecord(VersionedObject):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    old_object_ref: ArtifactRef = Field(description="旧对象确切版本。")
    new_object_ref: ArtifactRef | None = Field(description="新对象；未成功迁移为null。")
    migration_type: Literal["ADAPTED", "SPLIT", "MERGED", "LOCAL_REVIEW_REQUIRED", "FAILED"] = Field(description="旧新身份关系。")
    reason: NonEmptyStr = Field(description="提取、来源、Episode、时间许可或展示等具体迁移原因。")
    old_new_counts: tuple[int, int] = Field(description="旧对象数和新对象数。")
    data_origin: DataOrigin = Field(description="迁移对象数据性质。")


class FreezeRegistryEntry(ContractModel):
    freeze_item_id: NonEmptyStr = Field(description="临床、统计或研究冻结项身份。")
    owner_role: NonEmptyStr = Field(description="责任角色，不虚构个人确认。")
    status: FreezeStatus = Field(description="草案、冻结或废止状态。")
    value_sha256: Sha256 | None = Field(description="已冻结规则或值集hash；未定为null。")
    effective_version: NonEmptyStr | None = Field(description="生效版本；未冻为null。")
    confirmation_ref: ArtifactRef | None = Field(description="真实确认记录；未确认为null。")
    unresolved_reason: NonEmptyStr | None = Field(description="未冻原因；已冻结为null。")
    formal_blocks: tuple[NonEmptyStr, ...] = Field(description="未冻结时阻断的正式放行。")
