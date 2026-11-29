from __future__ import annotations

from pancreatic_agent.contracts.pdac_v21.environment import (
    EpisodeRecord,
    VerificationStatus,
)
from scripts.cohort_construction.p2_checkpoint_harness.stages.evidence_delta import (
    compile_evidence_delta,
)
from scripts.cohort_construction.p2_checkpoint_harness.stages.transitions import (
    propose_transitions,
    validate_transition,
)
from tests.sequential.helpers import artifact, make_object
from tests.sequential.synthetic import checkpoint, evidence, snapshot, task, transition


def episode():
    return make_object(
        EpisodeRecord, "EP-1", patient_id="P", episode_id="EP-1",
        management_goal="虚构持续管理目标", member_checkpoint_refs=(),
        boundary_proposal_status=VerificationStatus.PROPOSED,
        independent_validity=VerificationStatus.NOT_REVIEWED)


def candidate(relation="NAVIGATION_ONLY"):
    return {
        "candidate_id": "CANDIDATE-1", "from_checkpoint_id": "CP-1",
        "to_checkpoint_id": "CP-2", "relation_type": relation,
        "ordering_evidence": [artifact("ORDER").model_dump(mode="json")],
    }


def test_reg011_navigation_between_different_questions_is_not_a_research_transition():
    first_task = task(question="Q-ONE")
    second_task = task(task_id="TASK-2", question="Q-TWO")
    checkpoints = (checkpoint("CP-1", first_task), checkpoint("CP-2", second_task))
    tasks = {cp.task_ref.sha256: value
             for cp, value in zip(checkpoints, (first_task, second_task), strict=True)}
    result = propose_transitions([candidate()], checkpoints, [episode()],
                                 task_resolver=lambda ref: tasks[ref.sha256])[0]
    assert result.mechanical_receipt.status == "REVIEW_REQUIRED"
    assert {item.code for item in result.mechanical_receipt.issues} == {
        "NAVIGATION_ACROSS_DIFFERENT_MANAGEMENT_QUESTIONS", "NON_RESEARCH_RELATION_TYPE"}
    assert result.analysis_eligibility == "REVIEW_REQUIRED"


def test_reg002_reg012_structural_candidate_does_not_gain_independent_validity():
    task_obj = task()
    checkpoints = (
        checkpoint("CP-1", task_obj, valid=VerificationStatus.NOT_REVIEWED),
        checkpoint("CP-2", task_obj, valid=VerificationStatus.NOT_REVIEWED),
    )
    result = propose_transitions([candidate("EVIDENCE_DEPENDENCY")], checkpoints, [episode()],
                                 task_resolver=lambda _: task_obj)[0]
    assert result.mechanical_receipt.status == "PASS"
    assert result.independent_validity == VerificationStatus.NOT_REVIEWED
    assert result.comparability_assessment.status == VerificationStatus.NOT_REVIEWED
    assert result.analysis_eligibility == "REVIEW_REQUIRED"
    assert all(cp.independent_validity == VerificationStatus.NOT_REVIEWED for cp in checkpoints)


def test_reg013_empty_delta_does_not_delete_independently_reviewed_management_reassessment():
    old = evidence()
    before = snapshot("B", versions=[old])
    after = snapshot("A", cp=checkpoint("CP-2"), versions=[old])
    trans = transition(before, after)
    delta = compile_evidence_delta(trans, before, after, {"E-R": artifact("MATCH")}, [old], [old])
    assert delta.deltas == ()
    review = {"independent_review_ref": trans.independent_review_ref,
              "review_input_sha256": trans.comparability_assessment.review_input_sha256}
    validated = validate_transition(trans, [checkpoint("CP-1"), checkpoint("CP-2")],
                                    [before, after], review)
    assert validated.relation_type == "MANAGEMENT_REASSESSMENT"
    assert validated.analysis_eligibility == "ELIGIBLE"


def test_reg009_different_exam_content_without_revision_relation_is_pending_not_invalidated():
    old = evidence(version_id="CT-1", source_id="CT-SOURCE", text="CT测量甲")
    new = evidence(version_id="MRI-1", source_id="MRI-SOURCE", text="MRI测量乙",
                   available="2026-01-03T00:00:00Z")
    before = snapshot("B", versions=[old])
    after = snapshot("A", cp=checkpoint("CP-2"), versions=[new])
    trans = transition(before, after)
    result = compile_evidence_delta(trans, before, after, {"E-R": artifact("MATCH")}, [old], [new])
    assert result.deltas == ()
    assert result.receipt.status == "REVIEW_REQUIRED"
    assert result.receipt.issues[0].code == "DIFFERENT_CONTENT_WITHOUT_VERSION_RELATION"
    assert old.source_anchor.exact_quote == "CT测量甲"
    assert new.source_anchor.exact_quote == "MRI测量乙"


def test_reg014_missing_object_match_blocks_delta_scoring_without_deleting_versions():
    old = evidence()
    before = snapshot("B", versions=[old])
    after = snapshot("A", cp=checkpoint("CP-2"), versions=[old])
    trans = transition(before, after)
    result = compile_evidence_delta(trans, before, after, {}, [old], [old])
    assert result.receipt.issues[0].code == "OBJECT_MATCH_MISSING_OR_AMBIGUOUS"
    assert before.entries and after.entries
