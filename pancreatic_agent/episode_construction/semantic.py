"""Model-facing clinical vocabulary. Runtime identities never belong here."""

from __future__ import annotations

from typing import Literal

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


class ClinicalContext(SemanticModel):
    """Source-bound patient state or a milestone, not an engineering state store."""

    clinical_phase: str = "UNKNOWN"
    decision_domain: str = "UNKNOWN"
    decision_question: str | None = None
    trigger: Trigger


class DecisionOpportunityTest(SemanticModel):
    trigger_status: Literal["SUPPORTED", "UNCERTAIN", "UNSUPPORTED"]
    decision_variable: str | None
    action_space_status: Literal[
        "MULTIPLE_REASONABLE", "CONDITIONAL", "UNKNOWN", "NOT_APPLICABLE"
    ]
    reasonable_actions: list[str] = Field(default_factory=list)
    distinctness: Literal[
        "NEW_OPPORTUNITY",
        "SAME_OPPORTUNITY",
        "STRICT_DUPLICATE",
        "CONTAINS",
        "OVERLAPS",
        "UNKNOWN",
    ]
    explanation: str = Field(min_length=1)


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
    cp_origin: Literal["DOCUMENTED_MANAGEMENT", "RESEARCH_OPPORTUNITY", "UNRESOLVED"]
    clinical_phase: str = "UNKNOWN"
    decision_domain: str = "UNKNOWN"
    problem_track: str | None = Field(
        default=None, description="持续临床问题的语义身份；无依据时null。"
    )
    decision_question: str | None = None
    trigger: Trigger
    opportunity_test: DecisionOpportunityTest
    evidence_change_status: ChangeStatus = "UNKNOWN"
    management_change_status: ChangeStatus = "UNKNOWN"
    related_candidate_handle: str | None = None
    comparator_candidate_handle: str | None = None
    citations: list[Citation] = Field(default_factory=list)
    reason: str = Field(min_length=1)
    uncertainties: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def disposition_contract(self):
        if self.semantic_disposition == "KEEP_CP":
            test = self.opportunity_test
            if (
                self.cp_origin == "UNRESOLVED"
                or not self.decision_question
                or not test.decision_variable
                or not self.trigger.citations
                or test.trigger_status != "SUPPORTED"
                or test.action_space_status
                not in {"MULTIPLE_REASONABLE", "CONDITIONAL"}
                or len(set(test.reasonable_actions)) < 2
                or test.distinctness != "NEW_OPPORTUNITY"
            ):
                raise ValueError(
                    "DEEP-C01: KEEP_CP requires all four opportunity tests"
                )
        if self.semantic_disposition in {"ATTACH_SUPPORT", "DUPLICATE_OF"} and (
            not self.related_candidate_handle or not self.citations
        ):
            raise ValueError("DEEP-C02: explicit target and source basis required")
        if (
            self.semantic_disposition == "DUPLICATE_OF"
            and self.opportunity_test.distinctness != "STRICT_DUPLICATE"
        ):
            raise ValueError("DEEP-C03: contains/overlaps are not strict duplicates")
        return self


class LifecycleProposal(SemanticModel):
    candidate_handle: str = Field(description="作为边界/继续依据的临床候选句柄。")
    semantic_disposition: Literal[
        "START", "CONTINUE", "CLOSE", "CENSOR", "REOPEN", "UNKNOWN"
    ]
    previous_boundary_handle: str | None = None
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
    candidate_relationships: list[dict] = Field(default_factory=list)
    uncertainties: list[str] = Field(default_factory=list)
