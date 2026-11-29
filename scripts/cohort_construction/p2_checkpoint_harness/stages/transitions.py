from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef, ValidationReceipt
from pancreatic_agent.contracts.pdac_v21.environment import (
    CheckpointRecord,
    CheckpointTransition,
    ComparabilityAssessment,
    EpisodeRecord,
    EvidenceSnapshot,
    VerificationStatus,
)
from pancreatic_agent.sequential.contracts import canonical_sha256, seal

RESEARCH_RELATIONS = {"EVIDENCE_DEPENDENCY", "MANAGEMENT_REASSESSMENT"}


def _cp_ref(checkpoint: CheckpointRecord) -> ArtifactRef:
    return ArtifactRef(artifact_id=checkpoint.checkpoint_id, revision_id=checkpoint.checkpoint_revision,
        sha256=checkpoint.content_sha256, hash_domain="CANONICAL_JSON_SHA256", media_type="application/json")


def _receipt(value: Any, issues=()) -> ValidationReceipt:
    return ValidationReceipt(status="PASS" if not issues else "REVIEW_REQUIRED", issues=tuple(issues),
                             input_sha256=canonical_sha256(value), output_sha256=None)


def propose_transitions(candidate_graph: Iterable[dict[str, Any]],
                        checkpoints: Iterable[CheckpointRecord],
                        episode_proposals: Iterable[EpisodeRecord], *,
                        task_resolver: Callable[[ArtifactRef], Any]) -> tuple[CheckpointTransition, ...]:
    cp_map = {checkpoint.checkpoint_id: checkpoint for checkpoint in checkpoints}
    episodes = {episode.episode_id: episode for episode in episode_proposals}
    transitions = []
    for candidate in candidate_graph:
        source = cp_map[candidate["from_checkpoint_id"]]
        target = cp_map[candidate["to_checkpoint_id"]]
        episode = episodes[source.episode_id]
        relation_type = candidate["relation_type"]
        same = (source.patient_id == target.patient_id == episode.patient_id
                and source.episode_id == target.episode_id)
        source_task = task_resolver(source.task_ref)
        target_task = task_resolver(target.task_ref)
        same_question = source_task.management_question_id == target_task.management_question_id
        mechanically_valid = same and same_question and relation_type in RESEARCH_RELATIONS
        status = "PASS" if mechanically_valid else "REVIEW_REQUIRED"
        issues = []
        if not same:
            issues.append("CROSS_PATIENT_OR_EPISODE_RELATION")
        if not same_question:
            issues.append("NAVIGATION_ACROSS_DIFFERENT_MANAGEMENT_QUESTIONS")
        if relation_type not in RESEARCH_RELATIONS:
            issues.append("NON_RESEARCH_RELATION_TYPE")
        from pancreatic_agent.contracts.pdac_v21.common import ValidationIssue
        receipt = ValidationReceipt(status=status, issues=tuple(ValidationIssue(issue_id="PDAC21-TRANSITION-001",
            code=code, object_ref=candidate.get("candidate_id"), field_path=None, source_refs=(),
            first_observed_stage="transition_proposal", blocks=("FORMAL_TRANSITION_INCLUSION",),
            retryable=False, allowed_repair_scope="independent_transition_review") for code in issues),
            input_sha256=canonical_sha256(candidate), output_sha256=None)
        endpoints = {"from": _cp_ref(source).model_dump(mode="json"), "to": _cp_ref(target).model_dump(mode="json"),
                     "management_question_id": source_task.management_question_id}
        base = {"object_id": "TRANS-" + canonical_sha256(endpoints)[:24], "revision_id": "1",
                "parent_revision_id": None, "created_at": target.created_at, "producer": target.producer,
                "input_bindings": ()}
        comparability = ComparabilityAssessment(status=VerificationStatus.NOT_REVIEWED, reviewer_ref=None,
            basis="Candidate only; temporal adjacency and internal comparator are not independent comparability evidence.",
            review_input_sha256=canonical_sha256(endpoints))
        transitions.append(seal(CheckpointTransition(**base, patient_id=source.patient_id,
            episode_id=source.episode_id, transition_id=base["object_id"],
            from_checkpoint_ref=_cp_ref(source), to_checkpoint_ref=_cp_ref(target),
            management_question_id=source_task.management_question_id,
            relation_type=relation_type, ordering_evidence=tuple(candidate.get("ordering_evidence", ())),
            dependency_evidence=tuple(candidate.get("dependency_evidence", ())),
            comparability_assessment=comparability, mechanical_receipt=receipt,
            independent_review_ref=None, independent_validity=VerificationStatus.NOT_REVIEWED,
            from_snapshot_hash="0" * 64, to_snapshot_hash="0" * 64,
            analysis_eligibility="REVIEW_REQUIRED", data_origin=source.data_origin)))
    return tuple(transitions)


def bind_transition_snapshots(transition: CheckpointTransition, before: EvidenceSnapshot,
                              after: EvidenceSnapshot) -> CheckpointTransition:
    if transition.from_checkpoint_ref.sha256 != before.checkpoint_ref.sha256 or transition.to_checkpoint_ref.sha256 != after.checkpoint_ref.sha256:
        raise ValueError("TRANSITION_SNAPSHOT_ENDPOINT_MISMATCH")
    endpoints_review_hash = canonical_sha256({"from": transition.from_checkpoint_ref.model_dump(mode="json"),
        "to": transition.to_checkpoint_ref.model_dump(mode="json"),
        "management_question_id": transition.management_question_id,
        "from_snapshot_hash": before.snapshot_sha256, "to_snapshot_hash": after.snapshot_sha256})
    assessment = transition.comparability_assessment.model_copy(update={"review_input_sha256": endpoints_review_hash})
    return seal(transition.model_copy(update={"from_snapshot_hash": before.snapshot_sha256,
        "to_snapshot_hash": after.snapshot_sha256, "comparability_assessment": assessment,
        "analysis_eligibility": "REVIEW_REQUIRED", "content_sha256": None}))


def validate_transition(candidate: CheckpointTransition,
                        checkpoints: Iterable[CheckpointRecord],
                        snapshots: Iterable[EvidenceSnapshot],
                        review_records: dict[str, Any]) -> CheckpointTransition:
    cp_map = {cp.content_sha256: cp for cp in checkpoints}
    snapshot_map = {snapshot.snapshot_sha256: snapshot for snapshot in snapshots}
    source = cp_map.get(candidate.from_checkpoint_ref.sha256)
    target = cp_map.get(candidate.to_checkpoint_ref.sha256)
    before = snapshot_map.get(candidate.from_snapshot_hash)
    after = snapshot_map.get(candidate.to_snapshot_hash)
    valid = bool(source and target and before and after)
    valid = valid and candidate.mechanical_receipt.status == "PASS"
    valid = valid and candidate.relation_type in RESEARCH_RELATIONS
    valid = valid and candidate.independent_validity == VerificationStatus.VALID
    valid = valid and candidate.independent_review_ref is not None
    valid = valid and candidate.comparability_assessment.status == VerificationStatus.VALID
    valid = valid and candidate.comparability_assessment.reviewer_ref is not None
    valid = valid and review_records.get("independent_review_ref") == candidate.independent_review_ref
    valid = valid and review_records.get("review_input_sha256") == candidate.comparability_assessment.review_input_sha256
    if source and target:
        valid = valid and source.independent_validity == VerificationStatus.VALID and target.independent_validity == VerificationStatus.VALID
        valid = valid and source.packet_status == "RELEASED" and target.packet_status == "RELEASED"
        valid = valid and source.packet_ref is not None and target.packet_ref is not None
    if before and after:
        valid = valid and before.checkpoint_ref.sha256 == candidate.from_checkpoint_ref.sha256
        valid = valid and after.checkpoint_ref.sha256 == candidate.to_checkpoint_ref.sha256
    return seal(candidate.model_copy(update={"analysis_eligibility": "ELIGIBLE" if valid else "REVIEW_REQUIRED",
                                             "content_sha256": None}))
