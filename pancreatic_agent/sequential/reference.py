from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, cast

from pancreatic_agent.contracts.pdac_v21.memory_decision import (
    ActionInstance,
    BeliefDimension,
    DecisionMode,
    DecisionPlan,
    UncertaintyStatus,
)
from pancreatic_agent.contracts.pdac_v21.review import (
    AcceptablePlanReference,
    AnswerValue,
    BeliefReference,
    ClinicalCRF,
    CommonEvaluationSet,
    ModeConsensus,
    Q4Majority,
    RequiredAction,
    UncertaintyReference,
)

from .contracts import seal, verify_sealed
from .replay import object_ref


class ReferenceFormationError(ValueError):
    pass


@dataclass(frozen=True)
class ReferenceFormation:
    status: Literal["FORMED", "NO_CONSENSUS", "INSUFFICIENT_CLINICAL_INFORMATION", "NOT_COMPLETED"]
    reference: ModeConsensus | Q4Majority | BeliefReference | UncertaintyReference | AcceptablePlanReference | None = None
    field_results: dict | None = None


@dataclass(frozen=True)
class PlanEvaluation:
    status: Literal["ACCEPTABLE", "UNACCEPTABLE", "UNDETERMINED"]
    matched_group_ids: tuple[str, ...]
    unmet_rules: tuple[str, ...]
    undetermined_rules: tuple[str, ...]


def _answer_map(response: ClinicalCRF) -> dict[str, AnswerValue]:
    result: dict[str, AnswerValue] = {}
    for link_id, answer in response.response.answers:
        if link_id in result:
            raise ReferenceFormationError("DUPLICATE_RESPONSE_LINK_ID")
        result[link_id] = answer
    return result


def _five_locked(responses: tuple[ClinicalCRF, ...], phase: str) -> None:
    if len(responses) != 5:
        raise ReferenceFormationError("FIVE_ACTUAL_RESPONSES_REQUIRED")
    reviewers = [item.reviewer_assignment_id for item in responses]
    if len(set(reviewers)) != 5:
        raise ReferenceFormationError("FIVE_DISTINCT_REVIEWER_ASSIGNMENTS_REQUIRED")
    bindings = {(item.patient_id if hasattr(item, "patient_id") else None,
                 item.checkpoint_revision, item.packet_ref, item.questionnaire_ref,
                 item.clinical_content_sha256, item.reference_version) for item in responses}
    if len(bindings) != 1:
        raise ReferenceFormationError("RESPONSE_CHECKPOINT_PACKET_OR_REFERENCE_MISMATCH")
    for response in responses:
        verify_sealed(response)
        if response.review_phase != phase or not response.locked:
            raise ReferenceFormationError("RESPONSE_PHASE_OR_LOCK_INVALID")
        if response.review_phase == "PHASE_2_ANONYMOUS_PLANS":
            if response.output_id is None or response.output_sha256 is None:
                raise ReferenceFormationError("ANONYMOUS_OUTPUT_BINDING_REQUIRED")
        elif response.output_id is not None or response.output_sha256 is not None:
            raise ReferenceFormationError("PHASE_ONE_CANNOT_CONTAIN_ANONYMOUS_OUTPUT")


def _response_refs(responses: tuple[ClinicalCRF, ...]):
    return tuple(object_ref(item) for item in responses)


def _category_votes(values: list[str | None], answer_statuses: list[str]) -> tuple[dict[str, int], str]:
    if any(status in {"NOT_FILLED", "NOT_APPLICABLE"} for status in answer_statuses):
        return {}, "NOT_COMPLETED"
    if any(value is None for value in values):
        return {}, "NOT_COMPLETED"
    counts = {value: values.count(value) for value in set(values) if value is not None}
    for value, count in counts.items():
        if count >= 4:
            return counts, value
    return counts, "NO_CONSENSUS"


def mode_consensus(responses: tuple[ClinicalCRF, ...], mode: DecisionMode) -> ReferenceFormation:
    _five_locked(responses, "PHASE_1_INDEPENDENT")
    answers = [_answer_map(item).get("Q2a." + mode.value) for item in responses]
    if any(answer is None for answer in answers):
        return ReferenceFormation("NOT_COMPLETED")
    answers = cast(list[AnswerValue], answers)
    statuses = [answer.answer_status.value for answer in answers]
    values = ["UNDETERMINED" if answer.answer_status.value == "UNDETERMINED"
              else answer.value if isinstance(answer.value, str) else None for answer in answers]
    counts, winner = _category_votes(values, statuses)
    if winner == "NOT_COMPLETED":
        return ReferenceFormation("NOT_COMPLETED")
    if winner == "NO_CONSENSUS":
        return ReferenceFormation("NO_CONSENSUS")
    if winner not in {"ACCEPTABLE", "UNACCEPTABLE", "UNDETERMINED"}:
        raise ReferenceFormationError("UNKNOWN_MODE_VOTE_VALUE")
    consensus = ModeConsensus(
        mode=mode,
        acceptable_votes=counts.get("ACCEPTABLE", 0),
        unacceptable_votes=counts.get("UNACCEPTABLE", 0),
        undetermined_votes=counts.get("UNDETERMINED", 0),
        status=winner,
    )
    return ReferenceFormation("FORMED", consensus)


def q4_majority(responses: tuple[ClinicalCRF, ...], output_id: str) -> ReferenceFormation:
    _five_locked(responses, "PHASE_2_ANONYMOUS_PLANS")
    if any(item.output_id != output_id for item in responses) or len({item.output_sha256 for item in responses}) != 1:
        raise ReferenceFormationError("Q4_RESPONSES_NOT_FOR_SAME_ANONYMOUS_OUTPUT")
    answers = [_answer_map(item).get("Q4." + output_id) for item in responses]
    if any(answer is None for answer in answers):
        return ReferenceFormation("NOT_COMPLETED")
    answers = cast(list[AnswerValue], answers)
    statuses = [answer.answer_status.value for answer in answers]
    values = ["UNCERTAIN" if answer.answer_status.value == "UNDETERMINED"
              else answer.value if isinstance(answer.value, str) else None for answer in answers]
    if any(status in {"NOT_FILLED", "NOT_APPLICABLE"} for status in statuses) or any(value is None for value in values):
        return ReferenceFormation("NOT_COMPLETED")
    major = values.count("MAJOR")
    uncertain = values.count("UNCERTAIN")
    non_major = sum(values.count(item) for item in ("NONE", "MINOR", "MODERATE"))
    unknown = set(values) - {"NONE", "MINOR", "MODERATE", "MAJOR", "UNCERTAIN", None}
    if unknown:
        raise ReferenceFormationError("UNKNOWN_Q4_VOTE_VALUE")
    status = "MAJOR" if major >= 4 else "NON_MAJOR" if non_major >= 4 else "UNDETERMINED"
    return ReferenceFormation("FORMED", Q4Majority(
        major_votes=major, non_major_votes=non_major,
        uncertain_votes=uncertain, status=status))


def _field_consensus(answers):
    def category(answer):
        if answer is None:
            return "NOT_FILLED"
        if answer.answer_status.value != "ANSWERED":
            return answer.answer_status.value
        if not isinstance(answer.value, str):
            raise ReferenceFormationError("CATEGORICAL_ANSWER_REQUIRED")
        return answer.value

    values = [category(answer) for answer in answers]
    counts = {value: values.count(value) for value in sorted(set(values))}
    winner = next((value for value, count in counts.items() if count >= 4 and value != "NOT_FILLED"), None)
    status = "FORMED"
    if winner in {"UNDETERMINED", "UNCERTAIN"}:
        status = "INSUFFICIENT_CLINICAL_INFORMATION"
    elif winner == "NOT_APPLICABLE":
        status = "NOT_APPLICABLE"
    elif winner is None:
        status = "NOT_COMPLETED" if "NOT_FILLED" in counts else "NO_CONSENSUS"
    return {"status": status, "category": winner, "votes": counts}


def categorical_consensus(responses, link_id, *, phase="PHASE_1_INDEPENDENT"):
    """Keep a separate tally of insufficient, inapplicable and unfilled answers."""
    _five_locked(responses, phase)
    if phase == "PHASE_2_ANONYMOUS_PLANS" and len({(r.output_id, r.output_sha256) for r in responses}) != 1:
        raise ReferenceFormationError("ANONYMOUS_OUTPUT_BINDING_MISMATCH")
    return _field_consensus([_answer_map(item).get(link_id) for item in responses])


def belief_consensus(
    responses: tuple[ClinicalCRF, ...],
    dimension: BeliefDimension,
) -> ReferenceFormation:
    tally = categorical_consensus(responses, "Q1c." + dimension.value)
    status = tally["status"]
    reference = BeliefReference(
        reference_belief_id="REF-B-" + dimension.value,
        dimension=dimension,
        consensus_value=tally["category"] if status == "FORMED" else None,
        status={"FORMED": "CONSENSUS", "NOT_APPLICABLE": "INSUFFICIENT_CLINICAL_INFORMATION"}.get(status, status),
        response_refs=_response_refs(responses),
    )
    return ReferenceFormation(reference.status if status != "FORMED" else "FORMED", reference, tally)

def _uncertainty_answers(response: ClinicalCRF, item_instance_id: str):
    matches = [item for item in response.response.repeated_groups
               if item.parent_link_id == "Q1d" and item.item_instance_id == item_instance_id]
    if len(matches) != 1:
        raise ReferenceFormationError("CONFIRMATION_UNCERTAINTY_INSTANCE_MISSING_OR_DUPLICATED")
    answers = dict(matches[0].answers)
    if len(answers) != len(matches[0].answers):
        raise ReferenceFormationError("DUPLICATE_UNCERTAINTY_ANSWER_LINK_ID")
    return answers


def uncertainty_consensus(
    responses: tuple[ClinicalCRF, ...],
    item_instance_id: str,
) -> ReferenceFormation:
    _five_locked(responses, "PHASE_1_CONFIRMATION")
    grouped = [_uncertainty_answers(item, item_instance_id) for item in responses]
    tallies = {field: _field_consensus([item.get(field) for item in grouped])
               for field in ("existence", "status", "blocking")}
    results = {field: row["category"] for field, row in tallies.items()}
    statuses = {row["status"] for row in tallies.values()}
    if "NOT_COMPLETED" in statuses:
        status = "NOT_COMPLETED"
    elif "NO_CONSENSUS" in statuses:
        status = "NO_CONSENSUS"
    elif "INSUFFICIENT_CLINICAL_INFORMATION" in statuses:
        status = "INSUFFICIENT_CLINICAL_INFORMATION"
    else:
        status = "FORMED"
    state = results["status"]
    reference = UncertaintyReference(
        reference_uncertainty_id="REF-U-" + item_instance_id,
        existence_status=results["existence"] or "NO_CONSENSUS",
        state_status=UncertaintyStatus(state) if state in {v.value for v in UncertaintyStatus} else "NO_CONSENSUS",
        blocking_status={"UNDETERMINED": "UNCERTAIN", None: "NO_CONSENSUS",
                         "NOT_APPLICABLE": "NO_CONSENSUS"}.get(results["blocking"], results["blocking"]),
        response_refs=_response_refs(responses),
    )
    return ReferenceFormation(status, reference, tallies)

def confirm_plan_groups(
    proposed: AcceptablePlanReference,
    responses: tuple[ClinicalCRF, ...],
) -> ReferenceFormation:
    verify_sealed(proposed)
    _five_locked(responses, "PHASE_1_CONFIRMATION")
    if any(item.checkpoint_revision != proposed.checkpoint_ref.revision_id for item in responses):
        raise ReferenceFormationError("PLAN_CONFIRMATION_CHECKPOINT_MISMATCH")
    response_refs = _response_refs(responses)
    if proposed.source_response_refs and set(proposed.source_response_refs) != set(response_refs):
        raise ReferenceFormationError("PLAN_CONFIRMATION_SOURCE_RESPONSE_MISMATCH")
    answers = [_answer_map(item) for item in responses]
    groups = []
    incomplete = False
    for group in proposed.groups:
        votes = [item.get("Q2b." + group.plan_group_id) for item in answers]
        if any(vote is None for vote in votes):
            return ReferenceFormation("NOT_COMPLETED")
        votes = cast(list[AnswerValue], votes)
        statuses = [vote.answer_status.value for vote in votes]
        values = ["UNDETERMINED" if vote.answer_status.value == "UNDETERMINED"
                  else vote.value if isinstance(vote.value, str) else None for vote in votes]
        if any(status in {"NOT_FILLED", "NOT_APPLICABLE"} for status in statuses) or any(value is None for value in values):
            incomplete = True
            groups.append(group)
            continue
        if set(values) - {"CONFIRMED", "REJECTED", "UNDETERMINED"}:
            raise ReferenceFormationError("UNKNOWN_PLAN_GROUP_CONFIRMATION_VOTE")
        confirmed = values.count("CONFIRMED")
        undetermined = values.count("UNDETERMINED")
        if confirmed >= 4:
            status = "CONFIRMED"
        elif undetermined >= 4:
            status = "UNDETERMINED"
        else:
            status = "NO_CONSENSUS"
        groups.append(group.model_copy(update={"confirmation_votes": confirmed, "status": status}))
    if incomplete:
        return ReferenceFormation("NOT_COMPLETED")
    reference_status: Literal["FORMED", "NO_CONSENSUS"] = (
        "FORMED" if any(item.status == "CONFIRMED" for item in groups) else "NO_CONSENSUS")
    reference = proposed.model_copy(update={
        "revision_id": proposed.revision_id + "-confirmed",
        "parent_revision_id": proposed.revision_id,
        "groups": tuple(groups),
        "reference_status": reference_status,
        "source_response_refs": response_refs,
        "content_sha256": None,
    })
    return ReferenceFormation(reference_status, seal(reference))


def validate_common_evaluation_set(
    common: CommonEvaluationSet,
    modes: tuple[ModeConsensus, ...],
    plan_references: tuple[AcceptablePlanReference, ...],
) -> None:
    verify_sealed(common)
    if not common.frozen_before_output:
        raise ReferenceFormationError("COMMON_SET_NOT_FROZEN_BEFORE_OUTPUT")
    if {item.mode for item in modes} != set(DecisionMode) or len(modes) != 3:
        raise ReferenceFormationError("COMMON_SET_REQUIRES_ALL_THREE_MODE_CONSENSUS")
    if any(item.status == "UNDETERMINED" for item in modes):
        raise ReferenceFormationError("COMMON_SET_MODE_UNDETERMINED")
    acceptable = {item.mode for item in modes if item.status == "ACCEPTABLE"}
    if not acceptable:
        raise ReferenceFormationError("COMMON_SET_ACCEPTABLE_MODE_EMPTY")
    formed = {item.mode for item in plan_references
              if item.mode in acceptable and item.reference_status == "FORMED" and item.locked_before_output_release
              and any(group.status == "CONFIRMED" for group in item.groups)}
    if formed != acceptable:
        raise ReferenceFormationError("COMMON_SET_COMPLETE_PLAN_REFERENCE_MISSING")


def _action_match(required: RequiredAction, action: ActionInstance) -> bool:
    return (action.semantic_mapping_status == "MAPPED"
            and action.action_code == required.action_code
            and action.target == required.target
            and action.parameters == required.parameters
            and (required.timing is None or action.timing == required.timing))


def _matching_actions(required: RequiredAction, actions: tuple[ActionInstance, ...]):
    return [item for item in actions if _action_match(required, item)]


def evaluate_plan(
    plan: DecisionPlan,
    reference: AcceptablePlanReference,
    *,
    resolved_uncertainty_ids: frozenset[str],
    prerequisite_status: dict[str, bool | None],
    timing_status: dict[str, bool | None],
) -> PlanEvaluation:
    verify_sealed(plan)
    verify_sealed(reference)
    if (reference.reference_status != "FORMED" or not reference.locked_before_output_release
            or reference.mode != plan.mode or reference.checkpoint_ref != plan.checkpoint_ref):
        raise ReferenceFormationError("PLAN_REFERENCE_NOT_APPLICABLE_OR_LOCKED")
    unmet: set[str] = set()
    undetermined: set[str] = set()
    global_unmet: set[str] = set()
    global_undetermined: set[str] = set()
    if any(item.semantic_mapping_status != "MAPPED" for item in plan.actions):
        global_undetermined.add("ACTION_SEMANTIC_MAPPING_UNDETERMINED")
    for group in reference.groups:
        for required in group.prohibited_actions:
            if _matching_actions(required, plan.actions):
                global_unmet.add(group.plan_group_id + ":PROHIBITED:" + required.action_code)
    matched_groups = []
    undetermined_groups = []
    for group in reference.groups:
        if group.status != "CONFIRMED":
            continue
        local_missing: set[str] = set()
        local_unknown: set[str] = set()
        for required in group.required_actions:
            matches = _matching_actions(required, plan.actions)
            if not matches:
                local_missing.add(group.plan_group_id + ":REQUIRED:" + required.action_code)
                continue
            by_id = {item.action_instance_id: item for item in plan.actions}
            for dependency in required.depends_on_action_codes:
                if not any(by_id[dep].action_code == dependency
                           for match in matches for dep in match.depends_on_action_ids):
                    local_missing.add(group.plan_group_id + ":DEPENDENCY:" + dependency)
        for uncertainty_id in group.required_uncertainty_ids:
            if uncertainty_id not in resolved_uncertainty_ids:
                local_missing.add(group.plan_group_id + ":UNRESOLVED:" + uncertainty_id)
        for prerequisite in group.prerequisites:
            value = prerequisite_status.get(prerequisite)
            if value is False:
                local_missing.add(group.plan_group_id + ":PREREQUISITE:" + prerequisite)
            elif value is not True:
                local_unknown.add(group.plan_group_id + ":PREREQUISITE:" + prerequisite)
        for constraint in group.timing_constraints:
            value = timing_status.get(constraint)
            if value is False:
                local_missing.add(group.plan_group_id + ":TIMING:" + constraint)
            elif value is not True:
                local_unknown.add(group.plan_group_id + ":TIMING:" + constraint)
        if not local_missing and not local_unknown:
            matched_groups.append(group.plan_group_id)
        elif not local_missing and local_unknown:
            undetermined_groups.append(group.plan_group_id)
        unmet.update(local_missing)
        undetermined.update(local_unknown)
    unmet.update(global_unmet)
    undetermined.update(global_undetermined)
    if global_unmet:
        return PlanEvaluation("UNACCEPTABLE", (), tuple(sorted(unmet)), tuple(sorted(undetermined)))
    if matched_groups and not global_undetermined:
        return PlanEvaluation("ACCEPTABLE", tuple(matched_groups), (), ())
    if global_undetermined or undetermined_groups:
        return PlanEvaluation("UNDETERMINED", (), tuple(sorted(unmet)), tuple(sorted(undetermined)))
    if unmet:
        return PlanEvaluation("UNACCEPTABLE", (), tuple(sorted(unmet)), ())
    return PlanEvaluation("UNACCEPTABLE", (), ("NO_CONFIRMED_COMPLETE_PLAN_GROUP",), ())
