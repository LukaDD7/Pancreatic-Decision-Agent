from __future__ import annotations

from dataclasses import dataclass

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef, InputBinding, TaskContract, VersionedObject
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
from scripts.cohort_construction.p2_checkpoint_harness.stages.transitions import RESEARCH_RELATIONS, transition_review_input
from scripts.cohort_construction.p2_pathway_replay.core import clock_at_precision, relation_to_cutoff

from .contracts import canonical_sha256, verify_sealed


QUALIFICATION_VERSION = "pdac-strict-release-1"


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


def episode_membership_binding(patient_id, episode_id, checkpoint_ref):
    """Membership asserted by the coordinator that resolves the sealed checkpoint."""
    return InputBinding(role="release_episode_membership", artifact_id=episode_id,
                        revision_id=checkpoint_ref.revision_id, sha256=canonical_sha256(
                            [patient_id, episode_id, checkpoint_ref.model_dump(mode="json")]))


def release_episode(release):
    bindings = [item for item in release.input_bindings if item.role == "release_episode_membership"]
    if len(bindings) != 1 or bindings[0] != episode_membership_binding(
            release.patient_id, bindings[0].artifact_id, release.checkpoint_ref):
        raise ReplayPermissionError("RELEASE_EPISODE_MEMBERSHIP_REQUIRED")
    return bindings[0].artifact_id


def release_review_digest(release, audit):
    """Bind the independent vote to the exact consumer projection, excluding its own seal."""
    body = release.model_dump(mode="json", exclude={"input_bindings", "content_sha256"})
    body["input_bindings"] = [binding.model_dump(mode="json") for binding in release.input_bindings
                              if binding.role != "reviewed_release_projection"]
    return canonical_sha256({"policy": QUALIFICATION_VERSION, "review": audit.model_dump(mode="json"),
                             "release": body})


def require_current_review(release, purpose):
    verify_sealed(release)
    votes = [binding for binding in release.input_bindings
             if binding.role == "independent_release_review_" + purpose.lower()
             and binding.revision_id == QUALIFICATION_VERSION]
    subjects = [binding for binding in release.input_bindings if binding.role == "reviewed_release_projection"]
    if (release.purpose != purpose or release.packet_status != "RELEASED" or len(votes) != 1
            or len(subjects) != 1 or subjects[0].revision_id != QUALIFICATION_VERSION
            or subjects[0].artifact_id != release.object_id or subjects[0].sha256 != release_review_digest(release, votes[0])):
        raise ReplayPermissionError("CURRENT_PURPOSE_BOUND_RELEASE_REVIEW_REQUIRED")


def formal_release_binding(release):
    require_current_review(release, "MODEL_FORMAL")
    return InputBinding(role="formal_model_release", artifact_id=release.object_id,
                        revision_id=release.revision_id, sha256=release.content_sha256)


def require_formal_transition_endpoints(
    transition: CheckpointTransition,
    releases: tuple[ReleasePackage, ReleasePackage],
    tasks: tuple[TaskContract, TaskContract] | None,
) -> None:
    """Check the same two licensed evidence sets and ordered Task versions for analysis and replay."""
    verify_sealed(transition)
    assessment = transition.comparability_assessment
    if (transition.independent_validity != VerificationStatus.VALID or transition.mechanical_receipt.status != "PASS"
            or transition.relation_type not in RESEARCH_RELATIONS or not transition.independent_review_ref
            or assessment.status != VerificationStatus.VALID or not assessment.reviewer_ref):
        raise ReplayPermissionError("TRANSITION_NOT_INDEPENDENTLY_ELIGIBLE")
    if tasks is None or len(tasks) != 2 or len(releases) != 2:
        raise ReplayPermissionError("FORMAL_TRANSITION_TASKS_REQUIRED")
    clocks = []
    endpoints = ((transition.from_checkpoint_ref, transition.from_snapshot_hash),
                 (transition.to_checkpoint_ref, transition.to_snapshot_hash))
    for (checkpoint, members), release, task in zip(endpoints, releases, tasks, strict=True):
        require_current_review(release, "MODEL_FORMAL")
        if (release.checkpoint_ref != checkpoint or release.patient_id != transition.patient_id
                or release_episode(release) != transition.episode_id):
            raise ReplayPermissionError("FORMAL_TRANSITION_ENDPOINT_MISMATCH")
        binding = InputBinding(role="qualified_snapshot_members", artifact_id=release.snapshot_ref.artifact_id,
                               revision_id=release.snapshot_ref.revision_id, sha256=members)
        if binding not in release.input_bindings:
            raise ReplayPermissionError("FORMAL_TRANSITION_SNAPSHOT_MISMATCH")
        if (object_ref(task) != release.task_ref or task.time_boundary_status != "EXACT"
                or task.time_boundary_precision not in ("MINUTE", "SECOND")):
            raise ReplayPermissionError("FORMAL_TRANSITION_TASK_MISMATCH")
        clocks.append(clock_at_precision(task.time_boundary, task.time_boundary_precision.lower()))
    if relation_to_cutoff(*clocks) != "BEFORE":
        raise ReplayPermissionError("FORMAL_TRANSITION_ORDER_UNVERIFIED")
    if assessment.review_input_sha256 != transition_review_input(
            transition, transition.from_snapshot_hash, transition.to_snapshot_hash):
        raise ReplayPermissionError("FORMAL_TRANSITION_REVIEW_INPUT_CHANGED")


def prepare_replay(
    replay: ReplayInput,
    release: ReleasePackage,
    *,
    packet_sha256: str,
    previous_memory: PatientMemorySnapshot | None = None,
    previous_decision: DecisionPlan | None = None,
    commitments: tuple[ConditionCommitment, ...] = (),
    transition: CheckpointTransition | None = None,
    previous_release: ReleasePackage | None = None,
    transition_tasks: tuple[TaskContract, TaskContract] | None = None,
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
    if not development_release:
        require_current_review(release, "MODEL_FORMAL")
    if previous_memory is None:
        if any((previous_decision, previous_release, commitments, transition, replay.previous_memory_ref,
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
    else:
        if transition.analysis_eligibility != "ELIGIBLE":
            raise ReplayPermissionError("TRANSITION_NOT_INDEPENDENTLY_ELIGIBLE")
        if previous_release is None:
            raise ReplayPermissionError("FORMAL_PREVIOUS_RELEASE_REQUIRED")
        previous_binding = formal_release_binding(previous_release)
        if (previous_release.patient_id != replay.patient_id or previous_release.checkpoint_ref != previous_memory.checkpoint_ref
                or previous_release.packet_ref.sha256 != previous_memory.input_packet_hash
                or previous_decision.memory_ref != object_ref(previous_memory)
                or previous_binding not in previous_memory.input_bindings
                or previous_binding not in previous_decision.input_bindings):
            raise ReplayPermissionError("FORMAL_PARENT_PACKET_MISMATCH")
        require_formal_transition_endpoints(transition, (previous_release, release), transition_tasks)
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
