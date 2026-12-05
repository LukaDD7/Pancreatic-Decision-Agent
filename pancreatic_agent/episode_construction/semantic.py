"""Model-facing clinical vocabulary. Runtime identities never belong here."""

from __future__ import annotations

from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator


class SemanticModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


EventKind = Literal[
    "MANAGEMENT_INTENT",
    "ACTUAL_DECISION",
    "CONDITIONAL_PLAN",
    "REASSESSMENT",
    "EXECUTION",
    "REPEATED_STATEMENT",
    "CLINICAL_STATUS_CHANGE",
    "TREATMENT_RESPONSE_TOXICITY",
    "DIAGNOSTIC_EVIDENCE",
    "PATIENT_PREFERENCE",
    "CLINICAL_BARRIER",
    "UNKNOWN",
]
OpportunityType = Literal[
    "BEFORE_ACQUISITION",
    "AFTER_EVIDENCE_ARRIVAL",
    "MANAGEMENT_REASSESSMENT",
]
ChangeStatus = Literal["NEW", "CHANGED", "UNCHANGED", "UNKNOWN", "NOT_APPLICABLE"]
RelationType = Literal[
    "SAME_OPPORTUNITY",
    "SUPPORTS",
    "REFINES",
    "EVIDENCE_AVAILABLE_FOR",
    "EVIDENCE_USED_BY",
    "REASSESSMENT_OF",
    "MANAGEMENT_CHANGE",
    "DUPLICATE_OF",
    "CONTAINS",
    "OVERLAPS",
    "NO_LINK",
    "UNCERTAIN",
]


class Citation(SemanticModel):
    source_handle: str = Field(min_length=1)
    quote: str = Field(min_length=1, description="同一许可原文中逐字连续引文。")
    occurrence: int | None = Field(
        default=None, ge=1, description="重复引文的1起始位置序号。"
    )


class Trigger(SemanticModel):
    trigger_type: str = Field(default="UNKNOWN", min_length=1)
    description: str = ""
    signals: list[str] = Field(
        default_factory=list, description="有引文支持的临床概念，按加载规则词汇解释。"
    )
    citations: list[Citation] = Field(default_factory=list)


class DiscoveryStatement(SemanticModel):
    citations: list[Citation] = Field(min_length=1)
    event_kind: EventKind
    scope: Literal["YES", "NO", "UNCERTAIN"]
    reason: str = Field(min_length=1)
    clinical_phase: str = "UNKNOWN"
    decision_domain: str = "UNKNOWN"
    decision_question: str | None = None
    trigger: Trigger = Field(default_factory=Trigger)
    uncertainties: list[str] = Field(default_factory=list)
    evidence_assertion: Literal[
        "POSITIVE", "NEGATIVE", "INDETERMINATE", "NOT_MENTIONED", "UNKNOWN"
    ] = "UNKNOWN"


DiscoveryEventKindV12 = Literal[
    *("CLINICAL_STATUS" if value == "CLINICAL_STATUS_CHANGE" else value for value in get_args(EventKind))
]


class DiscoveryStatementV12(SemanticModel):
    statement: str = Field(min_length=1, description="简短、可独立核对的临床命题。")
    event_kind: DiscoveryEventKindV12
    scope: Literal["YES", "NO", "UNCERTAIN"]
    citations: list[Citation] = Field(min_length=1)
    reason: str = Field(default="", description="必要时简述判断理由。NO 必须说明依据。")
    uncertainties: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def scope_basis(self):
        if self.scope == "NO" and not self.reason.strip():
            raise ValueError("EP12-F02: scope NO requires a basis")
        return self


class ClinicalContext(SemanticModel):
    """Source-bound patient state or a milestone, not an engineering state store."""

    clinical_phase: str = "UNKNOWN"
    decision_domain: str = "UNKNOWN"
    decision_question: str | None = None
    trigger: Trigger


class RuleApplication(SemanticModel):
    rule_id: str | None = None
    applicability: Literal["APPLIES", "PARTIAL", "UNCERTAIN", "UNCLASSIFIED"] = "UNCLASSIFIED"
    reason: str = ""


class DomainProjection(SemanticModel):
    event_handle: str
    opportunity_type: str = "UNKNOWN"
    cp_origin: Literal["DOCUMENTED_MANAGEMENT", "RESEARCH_OPPORTUNITY", "UNRESOLVED"] = "UNRESOLVED"
    clinical_phase: str = "UNKNOWN"
    decision_domain: str = "UNKNOWN"
    decision_question: str | None = None
    rule_applications: list[RuleApplication] = Field(default_factory=list)
    preacquisition_basis_status: Literal["SUPPORTED", "UNRESOLVED", "NOT_APPLICABLE"] = "UNRESOLVED"
    citations: list[Citation] = Field(default_factory=list)
    reason: str = ""
    uncertainties: list[str] = Field(default_factory=list)


class DecisionOpportunityTest(SemanticModel):
    opportunity_existence: Literal["EXISTS", "ABSENT", "UNKNOWN", "REVIEW_REQUIRED"] = "UNKNOWN"
    trigger_status: Literal["SUPPORTED", "UNCERTAIN", "UNSUPPORTED", "UNKNOWN"] = "UNKNOWN"
    decision_variable: str | None = None
    action_space_status: Literal[
        "SINGLE_IDENTIFIED", "MULTIPLE_IDENTIFIED", "CONDITIONAL",
        "NOT_YET_ENUMERATED", "UNKNOWN", "NOT_APPLICABLE"
    ] = "UNKNOWN"
    reasonable_actions: list[str] = Field(default_factory=list,
        description="Agent proposed actions; never physician Q2 Acceptable Action Set.")
    distinctness: Literal["NEW", "SAME", "DUPLICATE", "CONTAINS", "OVERLAPS", "UNKNOWN"] = "UNKNOWN"
    explanation: str = ""


class CPAdjudication(SemanticModel):
    candidate_handle: str
    semantic_disposition: Literal[
        "KEEP_CP",
        "ATTACH_SUPPORT",
        "CONTEXT_ONLY",
        "DUPLICATE_OF",
        "OUT_OF_SCOPE",
        "UNRESOLVED",
    ]
    cp_origin: Literal["DOCUMENTED_MANAGEMENT", "RESEARCH_OPPORTUNITY", "UNRESOLVED"] = Field(
        default="UNRESOLVED", description="可选修订；省略时沿用候选已有来源分类。"
    )
    clinical_phase: str = Field(default="UNKNOWN", description="可选修订；省略沿用，明确UNKNOWN表示改为未定。")
    decision_domain: str = Field(default="UNKNOWN", description="可选修订；省略沿用，明确UNKNOWN表示改为未定。")
    problem_track: str | None = Field(
        default=None, description="可选的临床问题描述提示；不是Track身份，身份由Lifecycle明确提议。"
    )
    decision_question: str | None = Field(default=None, description="可选修订；省略沿用，明确null表示问题未定。")
    trigger: Trigger = Field(default_factory=Trigger, description="可选修订；省略沿用已提供触发，不要求重复抄写。")
    opportunity_test: DecisionOpportunityTest
    evidence_change_status: ChangeStatus = "UNKNOWN"
    management_change_status: ChangeStatus = "UNKNOWN"
    related_candidate_handle: str | None = None
    comparator_candidate_handle: str | None = None
    citations: list[Citation] = Field(default_factory=list)
    reason: str = Field(min_length=1)
    uncertainties: list[str] = Field(default_factory=list)



class TrackProposal(SemanticModel):
    track_handle: str = Field(description="Agent defined semantic problem identity within the proposed Episode.")
    description: str
    candidate_handles: list[str] = Field(default_factory=list)
    status: Literal["SUPPORTED", "UNRESOLVED"] = "UNRESOLVED"
    citations: list[Citation] = Field(default_factory=list)
    reason: str = ""


class LifecycleProposal(SemanticModel):
    candidate_handle: str = Field(description="作为边界/继续依据的临床候选句柄。")
    semantic_disposition: Literal[
        "START", "CONTINUE", "CLOSE", "CENSOR", "REOPEN", "UNKNOWN"
    ]
    previous_boundary_handle: str | None = None
    problem_tracks: list[TrackProposal] = Field(default_factory=list)
    candidate_relationships: list[str] = Field(
        default_factory=list, description="明确归入该尝试的机会句柄。"
    )
    boundary_basis: Literal[
        "GOAL_ACTIVATED",
        "GOAL_CONTINUES",
        "GOAL_TERMINATED",
        "OPERATION_COMPLETED",
        "EXPLORATION_COMPLETED",
        "OBSERVATION_END",
        "UNKNOWN",
    ]
    citations: list[Citation] = Field(default_factory=list)
    reason: str = Field(min_length=1)
    uncertainties: list[str] = Field(default_factory=list)


class RelationJudgment(SemanticModel):
    from_handle: str
    to_handle: str
    relation_type: RelationType
    semantic_status: Literal["SUPPORTED", "INVALID", "UNRESOLVED"]
    ordering_status: Literal["SUPPORTED", "CONTRADICTED", "UNKNOWN"] = "UNKNOWN"
    dependency_status: Literal["USED", "AVAILABLE_ONLY", "NONE", "UNKNOWN"] = "UNKNOWN"
    track_basis: Literal["SAME_TRACK", "CROSS_TRACK_DEPENDENCY", "DIFFERENT_TRACK", "UNKNOWN"] = "UNKNOWN"
    track_explanation: str = ""
    track_citations: list[Citation] = Field(default_factory=list)
    citations: list[Citation] = Field(default_factory=list)
    ordering_citations: list[Citation] = Field(default_factory=list)
    dependency_citations: list[Citation] = Field(default_factory=list)
    reason: str = Field(min_length=1)
    uncertainties: list[str] = Field(default_factory=list)


class ModelCandidate(SemanticModel):
    candidate_handle: str
    opportunity_type: str
    cp_origin: str
    clinical_phase: str
    decision_domain: str
    decision_question: str | None
    problem_track: str | None
    trigger: Trigger
    evidence_summary: list[Citation]
    semantic_disposition: str = "UNRESOLVED"
    opportunity_test: DecisionOpportunityTest | None = None
    adjudication_reason: str | None = None
    related_candidate_handle: str | None = None
    comparator_candidate_handle: str | None = None
    candidate_relationships: list[dict] = Field(default_factory=list)
    uncertainties: list[str] = Field(default_factory=list)
    rule_applications: list[RuleApplication] = Field(default_factory=list)


class SourceInventoryAssessment(SemanticModel):
    observation: str
    coverage_limits: list[str] = Field(default_factory=list)
    recommended_queries: list[str] = Field(default_factory=list)


class TemporalAssessment(SemanticModel):
    candidate_handle: str
    time_status: Literal["UNRESOLVED", "REVIEW_REQUIRED", "EVIDENCE_IDENTIFIED"] = "UNRESOLVED"
    citations: list[Citation] = Field(default_factory=list)
    reason: str


class MaterialProposal(SemanticModel):
    candidate_handle: str
    proposed_source_handles: list[str] = Field(default_factory=list)
    masking_questions: list[str] = Field(default_factory=list)
    reason: str
