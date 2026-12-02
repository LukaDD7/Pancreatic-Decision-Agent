from __future__ import annotations

from pancreatic_agent.contracts.pdac_v21.environment import (
    EpisodeRecord,
    VerificationStatus,
)
from scripts.cohort_construction.p2_checkpoint_harness.stages.evidence_delta import (
    compile_evidence_delta,
)
from scripts.cohort_construction.p2_checkpoint_harness.stages.transitions import (
    project_comparator_chain,
    propose_transitions,
    validate_transition,
)
from tests.sequential.helpers import artifact, make_object
from tests.sequential.synthetic import checkpoint, evidence, snapshot, task, transition
from tests.sequential.test_release import RAW, formal_endpoint


def episode():
    return make_object(
        EpisodeRecord, "EP-1", patient_id="P", episode_id="EP-1",
        management_goal="synthetic-goal", member_checkpoint_refs=(),
        boundary_proposal_status=VerificationStatus.PROPOSED,
        independent_validity=VerificationStatus.NOT_REVIEWED)


def candidate(relation="NAVIGATION_ONLY"):
    return {
        "candidate_id": "CANDIDATE-1", "from_checkpoint_id": "CP-1",
        "to_checkpoint_id": "CP-2", "relation_type": relation,
        "ordering_status": "SOURCE_SUPPORTED",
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
    assert {item.code for item in result.mechanical_receipt.issues} == {"NON_RESEARCH_RELATION_TYPE"}
    assert result.analysis_eligibility == "REVIEW_REQUIRED"


def test_different_cp_subquestions_can_share_episode_level_evaluation_domain():
    first_task = task(question="Q-DIAGNOSIS")
    second_task = task(task_id="TASK-2", question="Q-RESECTABILITY")
    checkpoints = (checkpoint("CP-1", first_task), checkpoint("CP-2", second_task))
    tasks = {cp.task_ref.sha256: value
             for cp, value in zip(checkpoints, (first_task, second_task), strict=True)}
    result = propose_transitions([candidate("MANAGEMENT_REASSESSMENT")], checkpoints, [episode()],
                                 task_resolver=lambda ref: tasks[ref.sha256])[0]
    assert result.mechanical_receipt.status == "PASS"
    assert result.management_question_id.startswith("MQ-PAIR-")
    assert result.independent_validity == VerificationStatus.NOT_REVIEWED


def test_transition_identity_includes_relation_type():
    task_obj = task()
    checkpoints = (checkpoint("CP-1", task_obj), checkpoint("CP-2", task_obj))
    first, second = propose_transitions(
        [candidate("EVIDENCE_DEPENDENCY"), candidate("MANAGEMENT_REASSESSMENT")],
        checkpoints, [episode()], task_resolver=lambda _: task_obj)
    assert first.transition_id != second.transition_id


def test_comparator_projection_compresses_context_and_preserves_all_evidence():
    first_task = task(question="Q-ONE")
    last_task = task(task_id="TASK-4", question="Q-FOUR")
    cps = (checkpoint("CP-1", first_task), checkpoint("CP-4", last_task))
    tasks = {cp.task_ref.sha256: value for cp, value in zip(cps, (first_task, last_task), strict=True)}
    adjudication = {"items": [
        {"checkpoint_id": "CP-1", "disposition": "RETAIN_CP", "evolution": "FIRST_VISIBLE"},
        {"checkpoint_id": "CP-2", "disposition": "CONTEXT_ONLY", "evolution": "NEW_EVIDENCE_ROUND",
         "comparator_checkpoint_id": "CP-1", "evidence_supports": [{"source_id": "S-2"}]},
        {"checkpoint_id": "CP-3", "disposition": "CONTEXT_ONLY", "evolution": "NEW_EVIDENCE_ROUND",
         "comparator_checkpoint_id": "CP-2", "evidence_supports": [{"source_id": "S-3"}]},
        {"checkpoint_id": "CP-4", "disposition": "RETAIN_CP", "evolution": "NEW_EVIDENCE_ROUND",
         "comparator_checkpoint_id": "CP-3", "evidence_supports": [{"source_id": "S-4"}]},
    ]}
    graph, provenance = project_comparator_chain(
        adjudication, {"CP-1", "CP-4"},
        evidence_ref_resolver=lambda citation: [artifact("ANCHOR-" + citation["source_id"])])
    assert len(graph) == 1
    assert graph[0]["from_checkpoint_id"] == "CP-1"
    assert graph[0]["intermediate_context_ids"] == ["CP-3", "CP-2"]
    assert len(graph[0]["dependency_evidence"]) == 3
    assert provenance[0]["evidence_supports"] == [
        {"source_id": "S-4"}, {"source_id": "S-3"}, {"source_id": "S-2"}]
    result = propose_transitions(graph, cps, [episode()], task_resolver=lambda ref: tasks[ref.sha256])[0]
    assert result.mechanical_receipt.status == "PASS"
    assert len(result.dependency_evidence) == 3


def test_intermediate_review_required_is_not_silently_crossed():
    adjudication = {"items": [
        {"checkpoint_id": "CP-1", "disposition": "RETAIN_CP", "evolution": "FIRST_VISIBLE"},
        {"checkpoint_id": "CP-2", "disposition": "REVIEW_REQUIRED", "evolution": "UNCERTAIN",
         "comparator_checkpoint_id": "CP-1"},
        {"checkpoint_id": "CP-3", "disposition": "CONTEXT_ONLY", "evolution": "NEW_EVIDENCE_ROUND",
         "comparator_checkpoint_id": "CP-2"},
        {"checkpoint_id": "CP-4", "disposition": "RETAIN_CP", "evolution": "NEW_EVIDENCE_ROUND",
         "comparator_checkpoint_id": "CP-3"},
    ]}
    graph, provenance = project_comparator_chain(adjudication, {"CP-1", "CP-2", "CP-4"})
    assert all(item["to_checkpoint_id"] != "CP-4" for item in graph)
    blocked = next(item for item in provenance if item["checkpoint_id"] == "CP-4")
    assert blocked["reason"] == "INTERMEDIATE_REVIEW_REQUIRED_NOT_CROSSED"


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
    old = evidence(text=RAW)
    source, first_task, before, first = formal_endpoint(1, "2026-01-02T00:01:00Z")
    target, last_task, after, last = formal_endpoint(2, "2026-01-03T01:00:00Z")
    trans = transition(before, after, source, target)
    delta = compile_evidence_delta(trans, before, after, {"E-R": artifact("MATCH")}, [old], [old])
    assert delta.deltas == ()
    review = {"independent_review_ref": trans.independent_review_ref,
              "review_input_sha256": trans.comparability_assessment.review_input_sha256}
    validated = validate_transition(trans, [source, target], [before, after], review,
                                    endpoint_releases=(first.release, last.release),
                                    endpoint_tasks=(first_task, last_task))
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
