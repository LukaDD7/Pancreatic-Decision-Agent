from __future__ import annotations

import pytest
from pydantic import ValidationError

from pancreatic_agent.contracts.pdac_v21.memory_decision import (
    BeliefDimension,
    DecisionMode,
)
from pancreatic_agent.contracts.pdac_v21.review import (
    AcceptablePlanGroup,
    AcceptablePlanReference,
    AnswerStatus,
    AnswerValue,
    ClinicalCRF,
    CommonEvaluationSet,
    QuestionnaireResponse,
    RepeatedItemInstance,
    RequiredAction,
)
from pancreatic_agent.sequential.reference import (
    ReferenceFormationError,
    belief_consensus,
    confirm_plan_groups,
    evaluate_plan,
    mode_consensus,
    q4_majority,
    uncertainty_consensus,
    validate_common_evaluation_set,
)
from pancreatic_agent.sequential.replay import object_ref
from tests.sequential.helpers import artifact, make_object
from tests.sequential.test_memory_decision import initial_state


def answer(value, status="ANSWERED"):
    return AnswerValue(answer_status=AnswerStatus(status), value=value, value_list=None,
                       reason="虚构不能判断" if status == "UNDETERMINED" else None)


def responses(phase="PHASE_1_INDEPENDENT", values=None, repeated=(), output_id=None):
    result = []
    for index in range(5):
        response = QuestionnaireResponse(
            response_id="RESPONSE-" + phase + "-" + str(index),
            questionnaire_ref=artifact("QUESTIONNAIRE"), status="completed",
            answers=tuple((key, answer(*values[index].get(key, (None, "NOT_FILLED"))))
                          for key in sorted(values[index])) if values else (),
            repeated_groups=tuple(repeated[index]) if repeated else (),
            authored="2026-11-29T01:00:00Z")
        result.append(make_object(
            ClinicalCRF, "CRF-" + phase + "-" + str(index),
            reviewer_assignment_id="REVIEWER-" + str(index), checkpoint_revision="rev-1",
            packet_ref=artifact("PACKET"), questionnaire_ref=artifact("QUESTIONNAIRE"),
            clinical_content_sha256="a" * 64, review_phase=phase,
            reference_version="REF-DRAFT-1", submitted_at="2026-11-29T01:00:00Z",
            response=response, output_id=output_id, output_sha256="b" * 64 if output_id else None,
            locked=True))
    return tuple(result)


def phase1_mode_responses():
    all_values = []
    for index in range(5):
        all_values.append({
            "Q2a.ADVANCE": ("ACCEPTABLE" if index < 4 else "UNACCEPTABLE",),
            "Q2a.HOLD_FOR_EVIDENCE": ("UNACCEPTABLE" if index < 4 else "ACCEPTABLE",),
            "Q2a.REDIRECT": ("UNACCEPTABLE" if index < 4 else "UNDETERMINED",),
            "Q1c.ANATOMY": ("RESECTABLE" if index < 4 else "BORDERLINE",),
        })
    return responses(values=all_values)


def confirmation_responses(group_votes=True):
    values = []
    repeated = []
    for index in range(5):
        item = {
            "existence": ("PRESENT" if index < 4 else "ABSENT",),
            "status": ("UNRESOLVED" if index < 4 else "RESOLVED",),
            "blocking": ("YES" if index < 4 else "NO",),
        }
        if group_votes:
            item.update({
                "Q2b.G1": ("CONFIRMED" if index < 4 else "REJECTED",),
                "Q2b.G2": ("CONFIRMED" if index < 3 else "REJECTED",),
            })
        values.append(item)
        repeated.append([RepeatedItemInstance(
            item_instance_id="U1", parent_link_id="Q1d",
            answers=tuple((key, answer(*item[key])) for key in ("existence", "status", "blocking")),
            children=())])
    return responses("PHASE_1_CONFIRMATION", values, repeated)


def proposed_plan_reference(plan):
    action1 = RequiredAction(action_code="IMAGING", target="虚构目标", parameters=(),
                             timing=None, depends_on_action_codes=())
    action2 = RequiredAction(action_code="REASSESS", target="虚构目标", parameters=(),
                             timing=None, depends_on_action_codes=("IMAGING",))
    groups = (
        AcceptablePlanGroup(plan_group_id="G1", required_actions=(action1, action2),
            required_uncertainty_ids=("REF-U-U1",), prerequisites=(), prohibited_actions=(),
            timing_constraints=(), confirmation_votes=0, status="PROPOSED"),
        AcceptablePlanGroup(plan_group_id="G2", required_actions=(action1,),
            required_uncertainty_ids=("REF-U-U1",), prerequisites=(), prohibited_actions=(),
            timing_constraints=(), confirmation_votes=0, status="PROPOSED"),
    )
    return make_object(
        AcceptablePlanReference, "PLAN-REFERENCE-1", patient_id="P",
        checkpoint_ref=plan.checkpoint_ref, mode=DecisionMode.HOLD_FOR_EVIDENCE,
        groups=groups, reference_status="NOT_COMPLETED", source_response_refs=(),
        locked_before_output_release=True)


def test_five_person_four_vote_mode_belief_uncertainty_and_q4_are_separate():
    phase1 = phase1_mode_responses()
    advance = mode_consensus(phase1, DecisionMode.ADVANCE)
    assert advance.status == "FORMED" and advance.reference.acceptable_votes == 4
    belief = belief_consensus(phase1, BeliefDimension.ANATOMY)
    assert belief.reference.consensus_value == "RESECTABLE"
    confirmation = confirmation_responses()
    uncertainty = uncertainty_consensus(confirmation, "U1")
    assert uncertainty.reference.existence_status == "PRESENT"
    assert uncertainty.reference.state_status == "UNRESOLVED"
    assert uncertainty.reference.blocking_status == "YES"
    q4_values = [{"Q4.OUT-1": ("MAJOR",)} for _ in range(3)]
    q4_values += [{"Q4.OUT-1": (None, "UNDETERMINED")} for _ in range(2)]
    q4 = q4_majority(responses("PHASE_2_ANONYMOUS_PLANS", q4_values, output_id="OUT-1"), "OUT-1")
    assert q4.reference.status == "UNDETERMINED"
    assert q4.reference.major_votes == 3 and q4.reference.non_major_votes == 0
    assert q4.reference.uncertain_votes == 2


def test_complete_group_votes_not_isolated_action_majorities_form_reference():
    _, _, _, _, _, decision = initial_state()
    proposed = proposed_plan_reference(decision.plan)
    outcome = confirm_plan_groups(proposed, confirmation_responses())
    reference = outcome.reference
    assert outcome.status == "FORMED"
    assert reference.groups[0].confirmation_votes == 4
    assert reference.groups[0].status == "CONFIRMED"
    assert reference.groups[1].confirmation_votes == 3
    assert reference.groups[1].status == "NO_CONSENSUS"
    assert len(reference.groups[0].required_actions) == 2


def test_plan_evaluation_honors_or_groups_and_prohibited_actions():
    _, _, _, _, _, decision = initial_state()
    reference = confirm_plan_groups(proposed_plan_reference(decision.plan), confirmation_responses()).reference
    acceptable = evaluate_plan(decision.plan, reference, resolved_uncertainty_ids=frozenset({"REF-U-U1"}),
                               prerequisite_status={}, timing_status={})
    assert acceptable.status == "ACCEPTABLE" and acceptable.matched_group_ids == ("G1",)
    both_confirmed = reference.model_copy(update={
        "groups": (reference.groups[0], reference.groups[1].model_copy(update={
            "status": "CONFIRMED", "confirmation_votes": 4})),
        "content_sha256": None,
    })
    from pancreatic_agent.sequential.contracts import seal
    both_confirmed = seal(both_confirmed)
    one_action = decision.plan.model_copy(update={
        "actions": decision.plan.actions[:1], "content_sha256": None})
    one_action = seal(one_action)
    alternative = evaluate_plan(one_action, both_confirmed, resolved_uncertainty_ids=frozenset({"REF-U-U1"}),
                                prerequisite_status={}, timing_status={})
    assert alternative.status == "ACCEPTABLE" and alternative.matched_group_ids == ("G2",)
    prohibited = both_confirmed.groups[1].model_copy(update={
        "prohibited_actions": (RequiredAction(action_code="IMAGING", target="虚构目标",
            parameters=(), timing=None, depends_on_action_codes=()),)})
    blocked_reference = seal(both_confirmed.model_copy(update={
        "groups": (both_confirmed.groups[0], prohibited), "content_sha256": None}))
    blocked = evaluate_plan(one_action, blocked_reference, resolved_uncertainty_ids=frozenset({"REF-U-U1"}),
                            prerequisite_status={}, timing_status={})
    assert blocked.status == "UNACCEPTABLE"


def test_common_set_requires_all_modes_and_complete_acceptable_plan_references():
    phase1 = phase1_mode_responses()
    modes = tuple(mode_consensus(phase1, mode).reference for mode in DecisionMode)
    _, _, _, _, _, decision = initial_state()
    reference = confirm_plan_groups(proposed_plan_reference(decision.plan), confirmation_responses()).reference
    common = make_object(
        CommonEvaluationSet, "COMMON-1", patient_id="P", checkpoint_refs=(decision.plan.checkpoint_ref,),
        planned_run_refs=(artifact("PLANNED-RUN"),), mode_consensus_refs=tuple(artifact("MODE-" + mode.value) for mode in DecisionMode),
        plan_reference_refs=(object_ref(reference),), frozen_before_output=True, exclusion_reasons=())
    acceptable_modes = tuple(item if item.mode != DecisionMode.ADVANCE else item.model_copy(update={"status": "UNACCEPTABLE"}) for item in modes)
    acceptable_modes = tuple(item if item.mode != DecisionMode.HOLD_FOR_EVIDENCE else item.model_copy(update={"status": "ACCEPTABLE"}) for item in acceptable_modes)
    validate_common_evaluation_set(common, acceptable_modes, (reference,))
    with pytest.raises(ReferenceFormationError, match="MODE_UNDETERMINED"):
        bad = list(acceptable_modes)
        bad[0] = bad[0].model_copy(update={"status": "UNDETERMINED"})
        validate_common_evaluation_set(common, tuple(bad), (reference,))


def test_unfilled_and_not_applicable_never_form_five_person_references():
    for status in ("NOT_FILLED", "NOT_APPLICABLE"):
        values = [{"Q2a.ADVANCE": ("ACCEPTABLE",)} for _ in range(5)]
        values[0] = {"Q2a.ADVANCE": (None, status)}
        assert mode_consensus(responses(values=values), DecisionMode.ADVANCE).status == "NOT_COMPLETED"

        q4_values = [{"Q4.OUT-1": ("MAJOR",)} for _ in range(5)]
        q4_values[0] = {"Q4.OUT-1": (None, status)}
        phase2 = responses("PHASE_2_ANONYMOUS_PLANS", q4_values, output_id="OUT-1")
        assert q4_majority(phase2, "OUT-1").status == "NOT_COMPLETED"

        _, _, _, _, _, decision = initial_state()
        group_values = [{"Q2b.G1": ("CONFIRMED",), "Q2b.G2": ("REJECTED",)} for _ in range(5)]
        group_values[0]["Q2b.G1"] = (None, status)
        confirmation = responses("PHASE_1_CONFIRMATION", group_values)
        assert confirm_plan_groups(proposed_plan_reference(decision.plan), confirmation).status == "NOT_COMPLETED"


def test_unlocked_but_resealed_response_cannot_form_reference():
    phase1 = list(phase1_mode_responses())
    from pancreatic_agent.sequential.contracts import seal
    phase1[0] = seal(phase1[0].model_copy(update={"locked": False, "content_sha256": None}))
    with pytest.raises(ReferenceFormationError, match="RESPONSE_PHASE_OR_LOCK_INVALID"):
        mode_consensus(tuple(phase1), DecisionMode.ADVANCE)


def test_answer_status_and_answer_value_are_contractually_consistent():
    for status in ("NOT_FILLED", "UNDETERMINED", "NOT_APPLICABLE"):
        with pytest.raises(ValidationError):
            AnswerValue(answer_status=AnswerStatus(status), value="ACCEPTABLE")
    with pytest.raises(ValidationError):
        AnswerValue(answer_status=AnswerStatus.ANSWERED)
