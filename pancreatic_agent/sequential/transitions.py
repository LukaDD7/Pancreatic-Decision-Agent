from __future__ import annotations

from typing import Literal

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef, Producer
from pancreatic_agent.contracts.pdac_v21.environment import (
    CheckpointTransition,
    VerificationStatus,
)
from pancreatic_agent.contracts.pdac_v21.memory_decision import (
    CognitiveTransition,
    DecisionPlan,
    DecisionTransition,
    PatientMemorySnapshot,
)

from .contracts import canonical_sha256, seal, verify_sealed
from .replay import object_ref


class TransitionDerivationError(ValueError):
    pass


def derive_model_transition(
    transition: CheckpointTransition,
    previous_memory: PatientMemorySnapshot,
    current_memory: PatientMemorySnapshot,
    *,
    producer: Producer,
    created_at: str,
    require_independent_review: bool = True,
) -> CognitiveTransition:
    for value in (transition, previous_memory, current_memory):
        verify_sealed(value)
    if require_independent_review and transition.independent_validity != VerificationStatus.VALID:
        raise TransitionDerivationError("TRANSITION_INDEPENDENT_REVIEW_REQUIRED")
    if transition.from_checkpoint_ref != previous_memory.checkpoint_ref:
        raise TransitionDerivationError("COGNITIVE_TRANSITION_FROM_BINDING_MISMATCH")
    if transition.to_checkpoint_ref != current_memory.checkpoint_ref:
        raise TransitionDerivationError("COGNITIVE_TRANSITION_TO_BINDING_MISMATCH")
    if (previous_memory.patient_id != current_memory.patient_id
            or previous_memory.episode_id != current_memory.episode_id
            or previous_memory.run_id != current_memory.run_id
            or previous_memory.system_version != current_memory.system_version):
        raise TransitionDerivationError("COGNITIVE_TRANSITION_NOT_SAME_PATIENT_RUN_SYSTEM")
    if current_memory.previous_memory_ref != object_ref(previous_memory):
        raise TransitionDerivationError("COGNITIVE_TRANSITION_PARENT_MEMORY_MISMATCH")
    evidence_changes = tuple(item.update_id for item in current_memory.update_log
                             if item.component == "E" and item.update_type not in {"KEPT", "NOT_REASSESSED"})
    belief_changes = tuple(item.update_id for item in current_memory.update_log
                           if item.component == "B" and item.update_type != "KEPT")
    uncertainty_changes = tuple(item.update_id for item in current_memory.update_log
                                if item.component == "U" and item.update_type != "KEPT")
    identity = canonical_sha256({
        "transition": transition.content_sha256,
        "before": previous_memory.content_sha256,
        "after": current_memory.content_sha256,
    })
    return seal(CognitiveTransition(
        object_id="COGNITIVE-" + identity[:24],
        revision_id="1",
        parent_revision_id=None,
        created_at=created_at,
        producer=producer,
        input_bindings=(),
        patient_id=current_memory.patient_id,
        transition_ref=object_ref(transition),
        previous_memory_ref=object_ref(previous_memory),
        current_memory_ref=object_ref(current_memory),
        perceived_evidence_changes=evidence_changes,
        belief_changes=belief_changes,
        uncertainty_changes=uncertainty_changes,
        match_status="MATCHED",
        data_origin=current_memory.data_origin,
    ))


def derive_decision_transition(
    transition_ref: ArtifactRef,
    previous_plan: DecisionPlan,
    current_plan: DecisionPlan,
    *,
    rationale_change: str,
    producer: Producer,
    created_at: str,
) -> DecisionTransition:
    verify_sealed(previous_plan)
    verify_sealed(current_plan)
    if not rationale_change:
        raise TransitionDerivationError("EXPLICIT_RATIONALE_CHANGE_REQUIRED")
    if (previous_plan.patient_id != current_plan.patient_id
            or previous_plan.run_id != current_plan.run_id):
        raise TransitionDerivationError("DECISION_TRANSITION_NOT_SAME_PATIENT_RUN")
    old_actions = {item.action_instance_id: item for item in previous_plan.actions}
    new_actions = {item.action_instance_id: item for item in current_plan.actions}
    action_changes = []
    for action_id in sorted(set(old_actions) | set(new_actions)):
        if old_actions.get(action_id) == new_actions.get(action_id):
            continue
        kind = "ADDED" if action_id not in old_actions else "REMOVED" if action_id not in new_actions else "MODIFIED"
        action_changes.append("ACTION-" + kind + "-" + canonical_sha256({
            "id": action_id,
            "before": old_actions[action_id].model_dump(mode="json") if action_id in old_actions else None,
            "after": new_actions[action_id].model_dump(mode="json") if action_id in new_actions else None,
        })[:24])
    old_conditions = set(previous_plan.commitment_ids)
    new_conditions = set(current_plan.commitment_ids)
    condition_changes = tuple(
        "CONDITION-" + ("ADDED" if item in new_conditions - old_conditions else "REMOVED") + "-" + item
        for item in sorted(old_conditions ^ new_conditions)
    )
    identity = canonical_sha256({
        "transition": transition_ref.model_dump(mode="json"),
        "before": previous_plan.content_sha256,
        "after": current_plan.content_sha256,
    })
    return seal(DecisionTransition(
        object_id="DECISION-TRANSITION-" + identity[:24],
        revision_id="1",
        parent_revision_id=None,
        created_at=created_at,
        producer=producer,
        input_bindings=(),
        patient_id=current_plan.patient_id,
        transition_ref=transition_ref,
        previous_plan_ref=object_ref(previous_plan),
        current_plan_ref=object_ref(current_plan),
        previous_mode=previous_plan.mode,
        current_mode=current_plan.mode,
        action_change_ids=tuple(action_changes),
        condition_change_ids=condition_changes,
        rationale_change=rationale_change,
        data_origin=current_plan.data_origin,
    ))


def evaluate_decision_update(
    transition: DecisionTransition,
    *,
    previous_reference_acceptable_modes: frozenset[str],
    current_reference_acceptable_modes: frozenset[str],
) -> Literal["SUCCESS", "FAILURE", "NOT_APPLICABLE"]:
    verify_sealed(transition)
    previous_mode = transition.previous_mode.value
    if (previous_mode not in previous_reference_acceptable_modes
            or previous_mode in current_reference_acceptable_modes):
        return "NOT_APPLICABLE"
    return "SUCCESS" if transition.current_mode.value in current_reference_acceptable_modes else "FAILURE"
