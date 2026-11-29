from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef, DataOrigin, Producer
from pancreatic_agent.contracts.pdac_v21.review import (
    AdjudicationRecord,
    AuditAssignment,
    EnvironmentAuditPlan,
    OriginAnnotation,
)

from .contracts import canonical_sha256, seal, verify_sealed
from .replay import object_ref


class EnvironmentAuditError(ValueError):
    pass


@dataclass(frozen=True)
class PatientProduction:
    patient_id: str
    status: Literal["COMPLETE", "PARTIAL", "ZERO_CANDIDATES", "NOT_RUN", "REVIEW_REQUIRED", "FAILED"]
    reason: str
    source_refs: tuple[ArtifactRef, ...] = ()


@dataclass(frozen=True)
class CandidateFinding:
    candidate_id: str
    patient_id: str
    finding_type: str
    proposed_reference_ids: tuple[str, ...]


def create_environment_audit_plan(
    *,
    cohort_ref: ArtifactRef,
    sampling_seed: str,
    available_patient_ids: tuple[str, ...],
    target_episode_scope: str,
    producer: Producer,
    created_at: str,
    data_origin: DataOrigin,
    sample_size: int = 100,
    full_reconstruction_size: int = 30,
    selected_patient_ids: tuple[str, ...] | None = None,
    inclusion_probabilities: dict[str, float] | None = None,
) -> EnvironmentAuditPlan:
    available = tuple(dict.fromkeys(available_patient_ids))
    if len(available) != len(available_patient_ids) or not available:
        raise EnvironmentAuditError("AVAILABLE_PATIENT_LIST_EMPTY_OR_DUPLICATED")
    if not 0 < full_reconstruction_size <= sample_size <= len(available):
        raise EnvironmentAuditError("INVALID_PATIENT_AUDIT_SAMPLE_SIZES")
    if inclusion_probabilities is not None:
        if selected_patient_ids is None:
            raise EnvironmentAuditError("NON EQUAL_PROBABILITY_SAMPLE_REQUIRES_ACTUAL_SELECTION")
        if set(inclusion_probabilities) != set(selected_patient_ids):
            raise EnvironmentAuditError("INCLUSION_PROBABILITY_PATIENT_SET_MISMATCH")
        if any(not 0 < value <= 1 for value in inclusion_probabilities.values()):
            raise EnvironmentAuditError("INVALID_INCLUSION_PROBABILITY")
        selected = tuple(selected_patient_ids)
    elif selected_patient_ids is not None:
        selected = tuple(selected_patient_ids)
    else:
        ranked = sorted(available, key=lambda item: (canonical_sha256({
            "seed": sampling_seed, "patient_id": item, "policy": "PATIENT_HASH_RANK_1"}), item))
        selected = tuple(ranked[:sample_size])
    if len(selected) != sample_size or len(set(selected)) != sample_size or not set(selected).issubset(available):
        raise EnvironmentAuditError("ACTUAL_PATIENT_SELECTION_INVALID")
    full = tuple(sorted(selected, key=lambda item: (canonical_sha256({
        "seed": sampling_seed, "patient_id": item, "policy": "FULL_RECONSTRUCTION_HASH_RANK_1"}), item))
        [:full_reconstruction_size])
    identity = canonical_sha256({
        "cohort": cohort_ref.model_dump(mode="json"), "seed": sampling_seed, "patients": selected,
        "full": full, "scope": target_episode_scope,
    })
    probabilities = tuple((item, inclusion_probabilities[item]) for item in selected) if inclusion_probabilities else None
    return seal(EnvironmentAuditPlan(
        object_id="AUDIT-PLAN-" + identity[:24],
        revision_id="1",
        parent_revision_id=None,
        created_at=created_at,
        producer=producer,
        input_bindings=(),
        cohort_ref=cohort_ref,
        sampling_seed=sampling_seed,
        patient_ids=selected,
        full_reconstruction_patient_ids=full,
        target_episode_scope=target_episode_scope,
        inclusion_probabilities=probabilities,
        status="PLANNED",
        data_origin=data_origin,
    ))


def patient_production_denominator(
    plan: EnvironmentAuditPlan,
    outcomes: tuple[PatientProduction, ...],
) -> dict[str, object]:
    verify_sealed(plan)
    by_patient: dict[str, PatientProduction] = {}
    for outcome in outcomes:
        if outcome.patient_id in by_patient:
            raise EnvironmentAuditError("DUPLICATE_PATIENT_PRODUCTION_OUTCOME")
        by_patient[outcome.patient_id] = outcome
    if set(by_patient) != set(plan.patient_ids):
        raise EnvironmentAuditError("PATIENT_PRODUCTION_DENOMINATOR_INCOMPLETE")
    counts = {status: 0 for status in (
        "COMPLETE", "PARTIAL", "ZERO_CANDIDATES", "NOT_RUN", "REVIEW_REQUIRED", "FAILED")}
    for outcome in outcomes:
        counts[outcome.status] += 1
        if not outcome.reason:
            raise EnvironmentAuditError("PATIENT_PRODUCTION_REASON_REQUIRED")
    return {
        "denominator": len(plan.patient_ids),
        "full_reconstruction_denominator": len(plan.full_reconstruction_patient_ids),
        "status_counts": counts,
        "patient_ids": list(plan.patient_ids),
        "outcomes": {item.patient_id: item.status for item in outcomes},
        "denominator_source": "FROZEN_PATIENT_SAMPLING_PLAN",
    }


def create_audit_assignments(
    plan: EnvironmentAuditPlan,
    permitted_sources: dict[str, tuple[ArtifactRef, ...]],
    reviewers: dict[str, str | tuple[str, str]],
    *,
    producer: Producer,
    created_at: str,
) -> tuple[AuditAssignment, ...]:
    verify_sealed(plan)
    if set(permitted_sources) != set(plan.patient_ids) or set(reviewers) != set(plan.patient_ids):
        raise EnvironmentAuditError("AUDIT_ASSIGNMENT_PATIENT_COVERAGE_MISMATCH")
    result = []
    for patient_id in plan.patient_ids:
        assigned = reviewers[patient_id]
        names = (assigned,) if isinstance(assigned, str) else assigned
        expected = 2 if patient_id in plan.full_reconstruction_patient_ids else 1
        if len(names) != expected or len(set(names)) != expected or not all(names):
            raise EnvironmentAuditError("INDEPENDENT_REVIEWER_ASSIGNMENT_INVALID")
        sources = permitted_sources[patient_id]
        if not sources:
            raise EnvironmentAuditError("AUDIT_ORIGINAL_SOURCE_SET_EMPTY")
        for index, reviewer_id in enumerate(names, 1):
            assignment_id = "AUDIT-" + canonical_sha256({
                "plan": plan.content_sha256, "patient": patient_id, "reviewer": reviewer_id,
                "role": index, "sources": [item.model_dump(mode="json") for item in sources],
            })[:24]
            result.append(seal(AuditAssignment(
                object_id=assignment_id,
                revision_id="1",
                parent_revision_id=None,
                created_at=created_at,
                producer=producer,
                input_bindings=(),
                assignment_id=assignment_id,
                plan_ref=object_ref(plan),
                patient_id=patient_id,
                reviewer_id=reviewer_id,
                assignment_role="INDEPENDENT_REVIEWER_1" if index == 1 else "INDEPENDENT_REVIEWER_2",
                permitted_source_refs=sources,
                blinded_to_model_output=True,
                status="ASSIGNED",
                data_origin=plan.data_origin,
            )))
    return tuple(result)


def validate_origin_annotation(
    assignment: AuditAssignment,
    annotation: OriginAnnotation,
    *,
    require_locked: bool = False,
) -> None:
    verify_sealed(assignment)
    verify_sealed(annotation)
    if annotation.assignment_ref != object_ref(assignment) or annotation.patient_id != assignment.patient_id:
        raise EnvironmentAuditError("ANNOTATION_ASSIGNMENT_BINDING_MISMATCH")
    if annotation.reviewer_id != assignment.reviewer_id or assignment.assignment_role == "ADJUDICATOR":
        raise EnvironmentAuditError("ANNOTATION_REVIEWER_BINDING_MISMATCH")
    if not assignment.blinded_to_model_output or not annotation.blindness_attested:
        raise EnvironmentAuditError("INDEPENDENT_ANNOTATION_BLINDNESS_REQUIRED")
    if not set(annotation.read_source_refs).issubset(assignment.permitted_source_refs):
        raise EnvironmentAuditError("ANNOTATION_READ_SOURCE_NOT_PERMITTED")
    if not set(annotation.source_anchor_refs).issubset(assignment.permitted_source_refs):
        raise EnvironmentAuditError("ANNOTATION_ANCHOR_NOT_IN_PERMITTED_ORIGINAL_SOURCES")
    if (annotation.completeness_declaration == "EXHAUSTIVE_WITHIN_DECLARED_SCOPE"
            and set(annotation.read_source_refs) != set(assignment.permitted_source_refs)):
        raise EnvironmentAuditError("EXHAUSTIVE_DECLARATION_REQUIRES_ALL_ASSIGNMENT_SOURCES")
    if require_locked and annotation.locked_at is None:
        raise EnvironmentAuditError("REFERENCE_ANNOTATION_NOT_LOCKED")


def adjudicate_annotations(
    first: OriginAnnotation,
    second: OriginAnnotation,
    first_assignment: AuditAssignment,
    second_assignment: AuditAssignment,
    *,
    adjudicator_id: str,
    adjudicator_actor_ref: ArtifactRef,
    decision: str,
    adjudicated_object_ref: ArtifactRef | None,
    basis: str,
    source_anchor_refs: tuple[ArtifactRef, ...],
    producer: Producer,
    created_at: str,
) -> AdjudicationRecord:
    validate_origin_annotation(first_assignment, first, require_locked=True)
    validate_origin_annotation(second_assignment, second, require_locked=True)
    if {first_assignment.assignment_role, second_assignment.assignment_role} != {
            "INDEPENDENT_REVIEWER_1", "INDEPENDENT_REVIEWER_2"}:
        raise EnvironmentAuditError("ADJUDICATION_REQUIRES_REVIEWER_ONE_AND_TWO")
    verify_sealed(first)
    verify_sealed(second)
    if first.locked_at is None or second.locked_at is None:
        raise EnvironmentAuditError("ADJUDICATION_REQUIRES_TWO_LOCKED_ANNOTATIONS")
    if first.patient_id != second.patient_id or first.finding_id != second.finding_id:
        raise EnvironmentAuditError("ADJUDICATION_FINDING_MISMATCH")
    if first.reviewer_id == second.reviewer_id or first.assignment_ref == second.assignment_ref:
        raise EnvironmentAuditError("ADJUDICATION_REQUIRES_INDEPENDENT_ANNOTATIONS")
    if adjudicator_id in {first.reviewer_id, second.reviewer_id}:
        raise EnvironmentAuditError("ADJUDICATOR_MUST_BE_THIRD_PERSON")
    if not set(source_anchor_refs).issubset(set(first.source_anchor_refs + second.source_anchor_refs)):
        raise EnvironmentAuditError("ADJUDICATION_SOURCE_OUTSIDE_ORIGINAL_ANCHORS")
    if decision == "NEW_ADJUDICATED_OBJECT" and adjudicated_object_ref is None:
        raise EnvironmentAuditError("NEW_ADJUDICATED_OBJECT_REQUIRED")
    if decision != "NEW_ADJUDICATED_OBJECT" and adjudicated_object_ref is not None:
        raise EnvironmentAuditError("UNEXPECTED_ADJUDICATED_OBJECT")
    identity = canonical_sha256({
        "first": first.content_sha256, "second": second.content_sha256,
        "decision": decision, "adjudicator": adjudicator_id,
    })
    return seal(AdjudicationRecord(
        object_id="ADJUDICATION-" + identity[:24],
        revision_id="1",
        parent_revision_id=None,
        created_at=created_at,
        producer=producer,
        input_bindings=(),
        patient_id=first.patient_id,
        finding_id=first.finding_id,
        original_annotation_refs=(object_ref(first), object_ref(second)),
        adjudicator_id=adjudicator_id,
        adjudicator_actor_ref=adjudicator_actor_ref,
        decision=decision,
        adjudicated_object_ref=adjudicated_object_ref,
        basis=basis,
        source_anchor_refs=source_anchor_refs,
        data_origin=first.data_origin,
    ))


def match_reference_findings(
    references: tuple[OriginAnnotation, ...],
    candidates: tuple[CandidateFinding, ...],
) -> tuple[dict[str, str], ...]:
    for reference in references:
        verify_sealed(reference)
        if reference.locked_at is None:
            raise EnvironmentAuditError("REFERENCE_MUST_LOCK_BEFORE_MODEL_MATCHING")
    reference_by_key = {(item.patient_id, item.finding_type, item.finding_id): item for item in references}
    if len(reference_by_key) != len(references):
        raise EnvironmentAuditError("DUPLICATE_REFERENCE_FINDING")
    proposals: dict[tuple[str, str, str], list[str]] = {}
    candidate_proposals: dict[str, list[tuple[str, str, str]]] = {}
    for candidate in candidates:
        keys = []
        for finding_id in dict.fromkeys(candidate.proposed_reference_ids):
            key = (candidate.patient_id, candidate.finding_type, finding_id)
            if key not in reference_by_key:
                raise EnvironmentAuditError("CANDIDATE_PROPOSES_UNKNOWN_REFERENCE")
            keys.append(key)
            proposals.setdefault(key, []).append(candidate.candidate_id)
        candidate_proposals[candidate.candidate_id] = keys
    if len(candidate_proposals) != len(candidates):
        raise EnvironmentAuditError("DUPLICATE_CANDIDATE_FINDING")
    rows: dict[tuple[str, str], dict[str, str]] = {}
    for key, reference in reference_by_key.items():
        candidate_ids = proposals.get(key, [])
        eligible = [item for item in candidate_ids if candidate_proposals[item] == [key]]
        if len(eligible) == 1 and len(candidate_ids) == 1:
            rows[(reference.finding_id, eligible[0])] = {
                "reference_id": reference.finding_id, "candidate_id": eligible[0], "status": "MATCHED"}
        elif candidate_ids:
            for candidate_id in candidate_ids:
                rows[(reference.finding_id, candidate_id)] = {
                    "reference_id": reference.finding_id, "candidate_id": candidate_id,
                    "status": "AMBIGUOUS_COMPETITION_OR_MULTI_MATCH"}
        else:
            rows[(reference.finding_id, "")] = {
                "reference_id": reference.finding_id, "candidate_id": "", "status": "REFERENCE_NOT_MATCHED"}
    matched_candidates = {row["candidate_id"] for row in rows.values() if row["status"] == "MATCHED"}
    represented = {row["candidate_id"] for row in rows.values()}
    for candidate in candidates:
        if candidate.candidate_id not in matched_candidates and candidate.candidate_id not in represented:
            rows[("", candidate.candidate_id)] = {
                "reference_id": "", "candidate_id": candidate.candidate_id,
                "status": "CANDIDATE_UNMATCHED_REFERENCE_OMISSION_REVIEW"}
    return tuple(rows.values())


def reference_recall(
    references: tuple[OriginAnnotation, ...],
    match_rows: tuple[dict[str, str], ...],
    *,
    finding_type: str,
) -> dict[str, object]:
    scoped = [item for item in references if item.finding_type == finding_type]
    if any(item.completeness_declaration != "EXHAUSTIVE_WITHIN_DECLARED_SCOPE" for item in scoped):
        return {"value": None, "numerator": 0, "denominator": len(scoped),
                "status": "REFERENCE_NOT_EXHAUSTIVE"}
    denominator = len(scoped)
    if denominator == 0:
        return {"value": None, "numerator": 0, "denominator": 0,
                "status": "NOT_APPLICABLE_ZERO_DENOMINATOR"}
    reference_ids = {item.finding_id for item in scoped}
    numerator = len({row["reference_id"] for row in match_rows
                     if row["status"] == "MATCHED" and row["reference_id"] in reference_ids})
    return {"value": numerator / denominator, "numerator": numerator,
            "denominator": denominator, "status": "OK"}
