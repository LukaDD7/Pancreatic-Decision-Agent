from __future__ import annotations

import pytest

from pancreatic_agent.contracts.pdac_v21.common import DataOrigin
from pancreatic_agent.contracts.pdac_v21.review import OriginAnnotation
from pancreatic_agent.sequential.environment_audit import (
    CandidateFinding,
    EnvironmentAuditError,
    PatientProduction,
    adjudicate_annotations,
    create_audit_assignments,
    create_environment_audit_plan,
    match_reference_findings,
    patient_production_denominator,
    reference_recall,
    validate_origin_annotation,
)
from tests.sequential.helpers import artifact, make_object, producer


def plan(sample_size=100, full_size=30, **overrides):
    values = {
        "cohort_ref": artifact("COHORT"),
        "sampling_seed": "SYNTHETIC-SEED",
        "available_patient_ids": tuple("P-" + str(index) for index in range(105)),
        "target_episode_scope": "虚构研究机会范围",
        "producer": producer(),
        "created_at": "2026-11-29T00:00:00Z",
        "data_origin": DataOrigin.SYNTHETIC,
        "sample_size": sample_size,
        "full_reconstruction_size": full_size,
    }
    values.update(overrides)
    return create_environment_audit_plan(**values)


def annotation(assignment, finding_id="F-1", completeness="EXHAUSTIVE_WITHIN_DECLARED_SCOPE"):
    return make_object(
        OriginAnnotation, "ANNOTATION-" + assignment.reviewer_id + "-" + finding_id,
        assignment_ref=__import__("pancreatic_agent.sequential.replay", fromlist=["object_ref"]).object_ref(assignment),
        patient_id=assignment.patient_id, reviewer_id=assignment.reviewer_id,
        blindness_attested=True, read_source_refs=assignment.permitted_source_refs,
        finding_id=finding_id, finding_type="RESEARCH_OPPORTUNITY",
        source_anchor_refs=assignment.permitted_source_refs[:1], object_match_proposal=None,
        unresolved_items=(), submitted_at="2026-11-29T01:00:00Z",
        locked_at="2026-11-29T01:00:00Z", completeness_declaration=completeness)


def two_assignments(audit_plan):
    patient = audit_plan.full_reconstruction_patient_ids[0]
    selected = audit_plan.patient_ids
    sources = {item: (artifact("SOURCE-" + item),) for item in selected}
    reviewers = {}
    for item in selected:
        reviewers[item] = ("R1-" + item, "R2-" + item) if item in audit_plan.full_reconstruction_patient_ids else "R1-" + item
    assignments = create_audit_assignments(
        audit_plan, sources, reviewers, producer=producer(), created_at="2026-11-29T00:00:00Z")
    return tuple(item for item in assignments if item.patient_id == patient), assignments


def test_100_and_30_patient_denominator_retains_failures_and_subset():
    audit_plan = plan()
    assert len(audit_plan.patient_ids) == 100
    assert len(audit_plan.full_reconstruction_patient_ids) == 30
    assert set(audit_plan.full_reconstruction_patient_ids).issubset(audit_plan.patient_ids)
    outcomes = []
    for index, patient_id in enumerate(audit_plan.patient_ids):
        status = "FAILED" if index == 0 else "ZERO_CANDIDATES" if index == 1 else "COMPLETE"
        outcomes.append(PatientProduction(patient_id, status, "虚构状态依据"))
    result = patient_production_denominator(audit_plan, tuple(outcomes))
    assert result["denominator"] == 100
    assert result["status_counts"]["FAILED"] == 1
    assert result["status_counts"]["ZERO_CANDIDATES"] == 1
    with pytest.raises(EnvironmentAuditError, match="DENOMINATOR_INCOMPLETE"):
        patient_production_denominator(audit_plan, tuple(outcomes[:-1]))


def test_non_equal_probability_requires_actual_known_probabilities():
    with pytest.raises(EnvironmentAuditError, match="REQUIRES_ACTUAL_SELECTION"):
        plan(sample_size=3, full_size=2, inclusion_probabilities={"P-1": 0.5})
    selected = ("P-1", "P-2", "P-3")
    audit_plan = plan(sample_size=3, full_size=2, selected_patient_ids=selected,
                      inclusion_probabilities={"P-1": 0.2, "P-2": 0.4, "P-3": 0.8})
    assert audit_plan.patient_ids == selected
    assert dict(audit_plan.inclusion_probabilities)["P-3"] == 0.8


def test_blinded_double_reconstruction_third_person_adjudication_and_one_to_one_matching():
    audit_plan = plan(sample_size=3, full_size=2)
    pair, assignments = two_assignments(audit_plan)
    assert len(assignments) == 5
    first, second = (annotation(item) for item in pair)
    validate_origin_annotation(pair[0], first, require_locked=True)
    validate_origin_annotation(pair[1], second, require_locked=True)
    adjudicated = adjudicate_annotations(
        first, second, pair[0], pair[1], adjudicator_id="THIRD-REVIEWER",
        adjudicator_actor_ref=artifact("THIRD-ASSIGNMENT"), decision="ACCEPT_FIRST",
        adjudicated_object_ref=None, basis="虚构第三人依据原文裁定",
        source_anchor_refs=first.source_anchor_refs, producer=producer(),
        created_at="2026-11-29T02:00:00Z")
    assert adjudicated.original_annotation_refs[0].sha256 == first.content_sha256
    assert first.locked_at is not None and second.locked_at is not None
    rows = match_reference_findings((first,), (CandidateFinding("C-1", first.patient_id,
        "RESEARCH_OPPORTUNITY", ("F-1",)),))
    assert rows[0]["status"] == "MATCHED"
    assert reference_recall((first,), rows, finding_type="RESEARCH_OPPORTUNITY")["value"] == 1
    ambiguous = match_reference_findings((first,), (
        CandidateFinding("C-1", first.patient_id, "RESEARCH_OPPORTUNITY", ("F-1",)),
        CandidateFinding("C-2", first.patient_id, "RESEARCH_OPPORTUNITY", ("F-1",)),
    ))
    assert {item["status"] for item in ambiguous} == {"AMBIGUOUS_COMPETITION_OR_MULTI_MATCH"}


def test_unmatched_candidate_and_nonexhaustive_reference_are_not_silent_recall_success():
    audit_plan = plan(sample_size=3, full_size=2)
    pair, _ = two_assignments(audit_plan)
    reference = annotation(pair[0], completeness="NOT_EXHAUSTIVE")
    rows = match_reference_findings((reference,), (CandidateFinding(
        "C-UNMATCHED", reference.patient_id, "RESEARCH_OPPORTUNITY", ()),))
    assert any(item["status"] == "CANDIDATE_UNMATCHED_REFERENCE_OMISSION_REVIEW" for item in rows)
    result = reference_recall((reference,), rows, finding_type="RESEARCH_OPPORTUNITY")
    assert result["status"] == "REFERENCE_NOT_EXHAUSTIVE" and result["value"] is None
