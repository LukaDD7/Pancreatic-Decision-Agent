from __future__ import annotations

import json
from typing import Literal

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef, CompletedStageResult, Producer, TaskContract
from pancreatic_agent.contracts.pdac_v21.environment import (
    CheckpointTransition,
    ReleasePackage,
    VerificationStatus,
)
from pancreatic_agent.contracts.pdac_v21.memory_decision import (
    CognitiveTransition,
    ConditionCommitment,
    DecisionPlan,
    DecisionTransition,
    PatientMemorySnapshot,
)

from .cognitive_operations import model_objects
from .contracts import canonical_sha256, seal, validate_stage_result, verify_sealed
from .persistence import AccessContext, AttemptKey, RunRepository
from .replay import formal_release_binding, object_ref, require_formal_transition_endpoints
from .semantic_alignment import action_alignment, commitment_diff, memory_alignment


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
    endpoint_releases: tuple[ReleasePackage, ReleasePackage] | None = None,
    endpoint_tasks: tuple[TaskContract, TaskContract] | None = None,
    citation_versions: dict[str, str] | None = None,
    operation_execution: dict | None = None,
) -> CognitiveTransition:
    for value in (transition, previous_memory, current_memory):
        verify_sealed(value)
    if require_independent_review:
        if (transition.analysis_eligibility != "ELIGIBLE" or transition.independent_validity != VerificationStatus.VALID
                or endpoint_releases is None):
            raise TransitionDerivationError("TRANSITION_INDEPENDENT_REVIEW_REQUIRED")
        require_formal_transition_endpoints(transition, endpoint_releases, endpoint_tasks)
        for release, memory in zip(endpoint_releases, (previous_memory, current_memory), strict=True):
            if formal_release_binding(release) not in memory.input_bindings:
                raise TransitionDerivationError("FORMAL_MEMORY_RELEASE_BINDING_REQUIRED")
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
    if operation_execution is None:
        alignment = memory_alignment(previous_memory, current_memory, citation_versions)
        updates = {(item.component, item.current_object_id): item.update_id for item in current_memory.update_log}
        changes = {component: tuple(updates[(component, row.after_id)] for row in rows
                                    if row.status in {"MODIFIED", "ADDED"} and (component, row.after_id) in updates)
                   for component, rows in alignment.items()}
        statuses = {row.status for rows in alignment.values() for row in rows}
        match_status = ("AMBIGUOUS" if "AMBIGUOUS" in statuses else "PARTIAL" if "UNMATCHED" in statuses
                        else "MATCHED")
    else:
        changes, pending = operation_transition_changes(previous_memory, current_memory, operation_execution)
        match_status = "PARTIAL" if pending else "MATCHED"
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
        perceived_evidence_changes=changes["E"],
        belief_changes=changes["B"],
        uncertainty_changes=changes["U"],
        match_status=match_status,
        data_origin=current_memory.data_origin,
    ))


def operation_transition_changes(before, after, execution):
    if (execution['input_memory_ref'] != (object_ref(before).model_dump(mode='json') if before else None)
            or execution['output_memory_ref'] != object_ref(after).model_dump(mode='json')):
        raise TransitionDerivationError('OPERATION_TRANSITION_MEMORY_BINDING_MISMATCH')
    prior, current = model_objects(before), model_objects(after)
    changes = {'E': [], 'B': [], 'U': []}
    rows = {row['update_id']: row for row in execution['changes'] if row['status'] == 'APPLIED'}
    reviewed = set()
    for update in after.update_log:
        key = update.current_object_id
        if key in reviewed or key not in current or current[key][0] != update.component:
            raise TransitionDerivationError('OPERATION_TRANSITION_LOG_TARGET_INVALID')
        reviewed.add(key)
        if update.update_type == 'NOT_REASSESSED':
            if current[key] != prior.get(key) or update.previous_object_id != key or update.update_id in rows:
                raise TransitionDerivationError('OPERATION_TRANSITION_UNTOUCHED_OBJECT_CHANGED')
            continue
        row = rows.pop(update.update_id, None)
        if row is None or row['after_ref']['artifact_id'] != key or row['component'] != update.component:
            raise TransitionDerivationError('OPERATION_TRANSITION_UPDATE_WITHOUT_EXECUTION')
        old_ref, new_ref = row['before_ref'], row['after_ref']
        expected = 'ADDED' if old_ref is None else 'KEPT' if old_ref == new_ref else 'MODIFIED'
        if (expected != update.update_type or (key in prior) != (old_ref is not None)
                or (old_ref and (old_ref['artifact_id'] != key or update.previous_object_id != key))
                or (expected == 'KEPT' and current[key] != prior[key])):
            raise TransitionDerivationError('OPERATION_TRANSITION_EXECUTION_DIFFERS_FROM_LOG')
        if expected != 'KEPT':
            changes[update.component].append(update.update_id)
    if rows or reviewed != current.keys() or prior.keys() - current.keys():
        raise TransitionDerivationError('OPERATION_TRANSITION_INCOMPLETE_EXECUTION')
    return ({key: tuple(ids) for key, ids in changes.items()},
            any(row['status'] == 'REVIEW_REQUIRED' for row in execution['changes']))


def derive_decision_transition(
    transition_ref: ArtifactRef,
    previous_plan: DecisionPlan,
    current_plan: DecisionPlan,
    *,
    rationale_change: str,
    producer: Producer,
    created_at: str,
    previous_commitments: tuple[ConditionCommitment, ...] = (),
    current_commitments: tuple[ConditionCommitment, ...] = (),
) -> DecisionTransition:
    verify_sealed(previous_plan)
    verify_sealed(current_plan)
    if not rationale_change:
        raise TransitionDerivationError("EXPLICIT_RATIONALE_CHANGE_REQUIRED")
    if (previous_plan.patient_id != current_plan.patient_id
            or previous_plan.run_id != current_plan.run_id):
        raise TransitionDerivationError("DECISION_TRANSITION_NOT_SAME_PATIENT_RUN")
    action_changes = tuple("ACTION-" + row.status + "-" + canonical_sha256(
        [row.before_id, row.after_id])[:24] for row in action_alignment(previous_plan.actions, current_plan.actions)
        if row.status != "KEPT")
    old_conditions = set(previous_plan.commitment_ids)
    new_conditions = set(current_plan.commitment_ids)
    condition_changes = [
        "CONDITION-" + ("ADDED" if item in new_conditions - old_conditions else "REMOVED") + "-" + item
        for item in sorted(old_conditions ^ new_conditions)
    ]
    condition_changes.extend('CONDITION-' + row.operation + '-' + row.commitment_id
                             for row in current_plan.commitment_reviews)
    if previous_commitments or current_commitments:
        old = {item.commitment_id: item for item in previous_commitments}
        new = {item.commitment_id: item for item in current_commitments}
        if set(old) != old_conditions or set(new) != new_conditions:
            raise TransitionDerivationError("DECISION_TRANSITION_COMMITMENT_SET_MISMATCH")
        for item in (*previous_commitments, *current_commitments):
            verify_sealed(item)
            if item.patient_id != current_plan.patient_id:
                raise TransitionDerivationError("DECISION_TRANSITION_COMMITMENT_PATIENT_MISMATCH")
        for item in sorted(old.keys() & new.keys()):
            fields = commitment_diff(old[item], new[item])
            if fields:
                condition_changes.append("CONDITION-MODIFIED-" + item + ":" + ",".join(fields))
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
        condition_change_ids=tuple(condition_changes),
        rationale_change=rationale_change,
        data_origin=current_plan.data_origin,
    ))


def evaluate_decision_update(
    transition: DecisionTransition,
    *,
    previous_reference_acceptable_modes: frozenset[str],
    current_reference_acceptable_modes: frozenset[str],
    repository: RunRepository | None = None,
    attempt: AttemptKey | None = None,
) -> Literal["SUCCESS", "FAILURE", "NOT_APPLICABLE"]:
    """Use the DecisionTransition actually committed by the licensed formal trajectory."""
    verify_sealed(transition)
    if repository is None or attempt is None:
        raise TransitionDerivationError("FORMAL_COMMITTED_RESULT_REQUIRED")
    _, scope = repository.current_run_authorization(attempt.run_id)
    if scope["purpose"] != "MODEL_FORMAL" or scope["context"]["patient_id"] != transition.patient_id:
        raise TransitionDerivationError("FORMAL_COMMITTED_RESULT_REQUIRED")
    committed = repository.committed_for_attempt(attempt)
    if committed is None:
        raise TransitionDerivationError("FORMAL_COMMITTED_RESULT_REQUIRED")
    body = json.loads(committed["result_json"])
    stage = validate_stage_result(body)
    if (canonical_sha256(body) != committed["result_sha256"] or not isinstance(stage, CompletedStageResult)
            or stage.output_ref.artifact_id != "CHECKPOINT-EXECUTION-" + attempt.run_id):
        raise TransitionDerivationError("FORMAL_COMMITTED_RESULT_REQUIRED")
    access = AccessContext(transition.patient_id, scope["context"]["purpose"],
                           frozenset({stage.output_ref.artifact_id}), attempt.run_id)
    record = json.loads(repository.artifacts.read(stage.output_ref, access, repository))
    if (record.get("decision_transition") != transition.model_dump(mode="json")
            or record["release"]["purpose"] != "MODEL_FORMAL"
            or scope["releases"].get(attempt.unit_id) != record["release"]["content_sha256"]
            or record["replay"]["previous_decision_ref"] != transition.previous_plan_ref.model_dump(mode="json")):
        raise TransitionDerivationError("DECISION_TRANSITION_COMMITTED_OUTPUT_MISMATCH")
    repository.current_run_authorization(attempt.run_id)
    previous_mode = transition.previous_mode.value
    if (previous_mode not in previous_reference_acceptable_modes
            or previous_mode in current_reference_acceptable_modes):
        return "NOT_APPLICABLE"
    return "SUCCESS" if transition.current_mode.value in current_reference_acceptable_modes else "FAILURE"
