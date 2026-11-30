from __future__ import annotations

from dataclasses import dataclass

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef, VersionedObject
from pancreatic_agent.contracts.pdac_v21.environment import (
    CheckpointTransition,
    ReleasePackage,
    ReplayInput,
    VerificationStatus,
)
from pancreatic_agent.contracts.pdac_v21.memory_decision import (
    ConditionCommitment,
    DecisionPlan,
    PatientMemorySnapshot,
)

from .contracts import canonical_sha256, verify_sealed


class ReplayPermissionError(ValueError):
    pass


@dataclass(frozen=True)
class ReplayBundle:
    replay: ReplayInput
    release: ReleasePackage
    previous_memory: PatientMemorySnapshot | None
    previous_decision: DecisionPlan | None
    commitments: tuple[ConditionCommitment, ...]


def object_ref(value: VersionedObject, *, artifact_id: str | None = None) -> ArtifactRef:
    verify_sealed(value)
    return ArtifactRef(
        artifact_id=artifact_id or value.object_id,
        revision_id=value.revision_id,
        sha256=value.content_sha256,
        hash_domain="CANONICAL_JSON_SHA256",
        media_type="application/json",
    )


def _require_binding(actual: ArtifactRef, expected: ArtifactRef, code: str) -> None:
    if actual != expected:
        raise ReplayPermissionError(code)


def exact_replay_input_hash(
    release: ReleasePackage,
    packet_sha256: str,
    previous_memory_ref: ArtifactRef | None,
    previous_decision_ref: ArtifactRef | None,
    condition_commitment_refs: tuple[ArtifactRef, ...],
    cache_namespace: str,
) -> str:
    return canonical_sha256({
        "release": release.content_sha256,
        "packet": packet_sha256,
        "previous_memory": previous_memory_ref.model_dump(mode="json") if previous_memory_ref else None,
        "previous_decision": previous_decision_ref.model_dump(mode="json") if previous_decision_ref else None,
        "commitments": [item.model_dump(mode="json") for item in condition_commitment_refs],
        "cache_namespace": cache_namespace,
    })


def prepare_replay(
    replay: ReplayInput,
    release: ReleasePackage,
    *,
    packet_sha256: str,
    previous_memory: PatientMemorySnapshot | None = None,
    previous_decision: DecisionPlan | None = None,
    commitments: tuple[ConditionCommitment, ...] = (),
    transition: CheckpointTransition | None = None,
) -> ReplayBundle:
    verify_sealed(replay)
    verify_sealed(release)
    if replay.patient_id != release.patient_id:
        raise ReplayPermissionError("REPLAY_CROSS_PATIENT_INPUT")
    development_release = (release.purpose == "MODEL_DEVELOPMENT"
                           and release.packet_status in {"DRAFT", "REVIEW_REQUIRED", "RELEASED"})
    if release.purpose == "DOCTOR_REVIEW" or not (
            development_release or release.packet_status == "RELEASED"):
        raise ReplayPermissionError("MODEL_RELEASE_NOT_PERMITTED")
    _require_binding(replay.release_ref, object_ref(release), "REPLAY_RELEASE_BINDING_MISMATCH")
    _require_binding(replay.checkpoint_ref, release.checkpoint_ref, "REPLAY_CHECKPOINT_BINDING_MISMATCH")
    _require_binding(replay.task_ref, release.task_ref, "REPLAY_TASK_BINDING_MISMATCH")
    if release.packet_ref.sha256 != packet_sha256:
        raise ReplayPermissionError("REPLAY_PACKET_HASH_MISMATCH")
    expected_input = exact_replay_input_hash(
        release, packet_sha256, replay.previous_memory_ref, replay.previous_decision_ref,
        replay.condition_commitment_refs, replay.cache_namespace)
    if replay.exact_input_sha256 != expected_input:
        raise ReplayPermissionError("REPLAY_EXACT_INPUT_HASH_MISMATCH")
    if previous_memory is None:
        if any((previous_decision, commitments, transition, replay.previous_memory_ref,
                replay.previous_decision_ref, replay.condition_commitment_refs)):
            raise ReplayPermissionError("FIRST_CHECKPOINT_CANNOT_INHERIT_STATE")
        return ReplayBundle(replay, release, None, None, ())
    if previous_decision is None or transition is None:
        raise ReplayPermissionError("SEQUENTIAL_STATE_AND_TRANSITION_REQUIRED")
    for value in (previous_memory, previous_decision, transition, *commitments):
        verify_sealed(value)
    if previous_memory.patient_id != replay.patient_id or previous_decision.patient_id != replay.patient_id:
        raise ReplayPermissionError("REPLAY_CROSS_PATIENT_STATE")
    if transition.patient_id != replay.patient_id or transition.episode_id != previous_memory.episode_id:
        raise ReplayPermissionError("REPLAY_CROSS_PATIENT_OR_EPISODE_TRANSITION")
    if previous_memory.run_id != replay.run_id or previous_decision.run_id != replay.run_id:
        raise ReplayPermissionError("REPLAY_CROSS_RUN_STATE")
    _require_binding(replay.previous_memory_ref, object_ref(previous_memory), "PREVIOUS_MEMORY_BINDING_MISMATCH")
    _require_binding(replay.previous_decision_ref, object_ref(previous_decision), "PREVIOUS_DECISION_BINDING_MISMATCH")
    _require_binding(transition.from_checkpoint_ref, previous_memory.checkpoint_ref, "TRANSITION_FROM_MEMORY_MISMATCH")
    _require_binding(transition.to_checkpoint_ref, release.checkpoint_ref, "TRANSITION_TO_RELEASE_MISMATCH")
    if release.purpose == "MODEL_DEVELOPMENT":
        if transition.mechanical_receipt.status != "PASS":
            raise ReplayPermissionError("DEVELOPMENT_TRANSITION_NOT_MECHANICALLY_REPLAYABLE")
    elif (transition.independent_validity != VerificationStatus.VALID
          or transition.analysis_eligibility != "ELIGIBLE"):
        raise ReplayPermissionError("TRANSITION_NOT_INDEPENDENTLY_ELIGIBLE")
    if previous_decision.checkpoint_ref != previous_memory.checkpoint_ref:
        raise ReplayPermissionError("PREVIOUS_MEMORY_DECISION_CHECKPOINT_MISMATCH")
    if set(previous_decision.commitment_ids) != {item.commitment_id for item in commitments}:
        raise ReplayPermissionError("PREVIOUS_COMMITMENT_SET_MISMATCH")
    expected_commitments = tuple(object_ref(item) for item in commitments)
    if set(replay.condition_commitment_refs) != set(expected_commitments):
        raise ReplayPermissionError("REPLAY_COMMITMENT_BINDING_MISMATCH")
    inherited_refs = set(previous_decision.inherited_commitment_refs)
    for commitment in commitments:
        if commitment.patient_id != replay.patient_id:
            raise ReplayPermissionError("REPLAY_CROSS_PATIENT_COMMITMENT")
        if commitment.checkpoint_ref == previous_decision.checkpoint_ref:
            if commitment.output_sha256 != previous_decision.content_sha256:
                raise ReplayPermissionError("COMMITMENT_NOT_LOCKED_TO_PREVIOUS_PLAN")
        elif object_ref(commitment) not in inherited_refs:
            raise ReplayPermissionError("COMMITMENT_INHERITANCE_CHAIN_MISMATCH")
    return ReplayBundle(replay, release, previous_memory, previous_decision, commitments)
