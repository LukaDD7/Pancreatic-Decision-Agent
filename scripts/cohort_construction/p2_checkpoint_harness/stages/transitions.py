from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef, TaskContract, ValidationReceipt
from pancreatic_agent.contracts.pdac_v21.environment import (
    CheckpointRecord,
    CheckpointTransition,
    ComparabilityAssessment,
    EpisodeRecord,
    EvidenceSnapshot,
    ReleasePackage,
    VerificationStatus,
)
from pancreatic_agent.sequential.contracts import canonical_sha256, seal, verify_sealed

RESEARCH_RELATIONS = {"EVIDENCE_DEPENDENCY", "MANAGEMENT_REASSESSMENT"}
DEFAULT_SHARED_EVALUATION_DOMAINS = ("curative_pathway_management",)


def _cp_ref(checkpoint: CheckpointRecord) -> ArtifactRef:
    return ArtifactRef(artifact_id=checkpoint.checkpoint_id, revision_id=checkpoint.checkpoint_revision,
        sha256=checkpoint.content_sha256, hash_domain="CANONICAL_JSON_SHA256", media_type="application/json")


def _receipt(value: Any, issues=()) -> ValidationReceipt:
    return ValidationReceipt(status="PASS" if not issues else "REVIEW_REQUIRED", issues=tuple(issues),
                             input_sha256=canonical_sha256(value), output_sha256=None)


def project_comparator_chain(
    adjudication: dict[str, Any],
    delivered_checkpoint_ids: Iterable[str], *,
    evidence_ref_resolver: Callable[[dict[str, Any]], Iterable[ArtifactRef]] | None = None,
) -> tuple[tuple[dict[str, Any], ...], tuple[dict[str, Any], ...]]:
    items = {item["checkpoint_id"]: item for item in adjudication.get("items", [])}
    delivered = set(delivered_checkpoint_ids)
    resolve = evidence_ref_resolver or (lambda citation: ())
    candidates = []
    provenance = []
    for checkpoint_id in sorted(delivered):
        item = items.get(checkpoint_id)
        if not item:
            continue
        disposition = item.get("disposition")
        evolution = item.get("evolution")
        if not ((disposition == "RETAIN_CP" and evolution == "NEW_EVIDENCE_ROUND")
                or disposition == "REVIEW_REQUIRED"):
            continue
        raw_comparator = item.get("comparator_checkpoint_id")
        comparator = raw_comparator
        context_ids = []
        citations = list(item.get("evidence_supports") or [])
        blocked = None
        seen = set()
        while comparator in items and comparator not in seen:
            seen.add(comparator)
            comparator_item = items[comparator]
            comparator_disposition = comparator_item.get("disposition")
            if comparator_disposition == "CONTEXT_ONLY":
                context_ids.append(comparator)
                citations.extend(comparator_item.get("evidence_supports") or [])
                comparator = comparator_item.get("comparator_checkpoint_id")
                continue
            if comparator_disposition == "REVIEW_REQUIRED" and comparator != raw_comparator:
                blocked = "INTERMEDIATE_REVIEW_REQUIRED_NOT_CROSSED"
            break
        base_provenance = {
            "checkpoint_id": checkpoint_id,
            "disposition": disposition,
            "evolution": evolution,
            "raw_comparator_checkpoint_id": raw_comparator,
            "projected_comparator_checkpoint_id": comparator,
            "intermediate_context_ids": context_ids,
            "evidence_supports": citations,
            "relation_origin": "EXISTING_COMPARATOR",
        }
        if blocked or comparator not in delivered or comparator == checkpoint_id:
            provenance.append({**base_provenance, "projection_status": "REVIEW_REQUIRED",
                               "reason": blocked or "PROJECTED_ENDPOINT_NOT_DELIVERED"})
            continue
        dependency_refs = [ref.model_dump(mode="json") for citation in citations for ref in resolve(citation)]
        candidate = {
            "from_checkpoint_id": comparator,
            "to_checkpoint_id": checkpoint_id,
            "relation_type": "MANAGEMENT_REASSESSMENT",
            "relation_origin": "EXISTING_COMPARATOR",
            "ordering_status": "REVIEW_REQUIRED" if disposition == "REVIEW_REQUIRED" else "SOURCE_SUPPORTED",
            "ordering_evidence": (),
            "dependency_evidence": dependency_refs,
            "intermediate_context_ids": context_ids,
            "projection_status": "REVIEW_REQUIRED" if disposition == "REVIEW_REQUIRED" else "PROJECTED",
        }
        candidate["candidate_id"] = "CAND-COMP-" + canonical_sha256(candidate)[:24]
        candidates.append(candidate)
        provenance.append({**base_provenance, "projection_status": candidate["projection_status"],
                           "candidate_id": candidate["candidate_id"]})
    return tuple(candidates), tuple(provenance)


def _strictly_ordered(candidate: dict[str, Any], source_task: Any, target_task: Any) -> bool:
    declared = candidate.get("ordering_status")
    if declared:
        return declared == "SOURCE_SUPPORTED"
    if not source_task.time_boundary or not target_task.time_boundary:
        return False
    try:
        return datetime.fromisoformat(source_task.time_boundary) < datetime.fromisoformat(target_task.time_boundary)
    except (TypeError, ValueError):
        return False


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
        same_goal = (source_task.management_goal == target_task.management_goal
                     == episode.management_goal)
        ordered = _strictly_ordered(candidate, source_task, target_task)
        shared_domains = tuple(candidate.get("shared_evaluation_domains")
                               or (DEFAULT_SHARED_EVALUATION_DOMAINS if same_goal else ()))
        issues = []
        if not same:
            issues.append("CROSS_PATIENT_OR_EPISODE_RELATION")
        if not same_goal or not shared_domains:
            issues.append("NO_SHARED_EPISODE_GOAL_OR_EVALUATION_DOMAIN")
        if not ordered:
            issues.append("STRICT_TRANSITION_ORDER_UNRESOLVED")
        if relation_type not in RESEARCH_RELATIONS:
            issues.append("NON_RESEARCH_RELATION_TYPE")
        if candidate.get("projection_status") == "REVIEW_REQUIRED":
            issues.append("COMPARATOR_PROJECTION_REVIEW_REQUIRED")
        status = "PASS" if not issues else "REVIEW_REQUIRED"
        from pancreatic_agent.contracts.pdac_v21.common import ValidationIssue
        receipt = ValidationReceipt(status=status, issues=tuple(ValidationIssue(issue_id="PDAC21-TRANSITION-001",
            code=code, object_ref=candidate.get("candidate_id"), field_path=None, source_refs=(),
            first_observed_stage="transition_proposal", blocks=("FORMAL_TRANSITION_INCLUSION",),
            retryable=False, allowed_repair_scope="independent_transition_review") for code in issues),
            input_sha256=canonical_sha256(candidate), output_sha256=None)
        question_ids = sorted({source_task.management_question_id, target_task.management_question_id})
        question_group = (question_ids[0] if len(question_ids) == 1 else
                          "MQ-PAIR-" + canonical_sha256(question_ids)[:24])
        endpoints = {"from": _cp_ref(source).model_dump(mode="json"), "to": _cp_ref(target).model_dump(mode="json"),
                     "relation_type": relation_type,
                     "management_question_group_id": question_group,
                     "shared_evaluation_domains": shared_domains}
        base = {"object_id": "TRANS-" + canonical_sha256(endpoints)[:24], "revision_id": "1",
                "parent_revision_id": None, "created_at": target.created_at, "producer": target.producer,
                "input_bindings": ()}
        comparability = ComparabilityAssessment(status=VerificationStatus.NOT_REVIEWED, reviewer_ref=None,
            basis="Candidate shared evaluation domains: " + ",".join(shared_domains)
                  + "; episode-goal continuity is not independent clinical comparability review.",
            review_input_sha256=canonical_sha256(endpoints))
        transitions.append(seal(CheckpointTransition(**base, patient_id=source.patient_id,
            episode_id=source.episode_id, transition_id=base["object_id"],
            from_checkpoint_ref=_cp_ref(source), to_checkpoint_ref=_cp_ref(target),
            management_question_id=question_group,
            relation_type=relation_type, ordering_evidence=tuple(candidate.get("ordering_evidence", ())),
            dependency_evidence=tuple(candidate.get("dependency_evidence", ())),
            comparability_assessment=comparability, mechanical_receipt=receipt,
            independent_review_ref=None, independent_validity=VerificationStatus.NOT_REVIEWED,
            from_snapshot_hash="0" * 64, to_snapshot_hash="0" * 64,
            analysis_eligibility="REVIEW_REQUIRED", data_origin=source.data_origin)))
    return tuple(transitions)


def transition_review_input(transition, before_hash, after_hash):
    return canonical_sha256({"from": transition.from_checkpoint_ref.model_dump(mode="json"),
        "to": transition.to_checkpoint_ref.model_dump(mode="json"),
        "management_question_id": transition.management_question_id,
        "from_snapshot_hash": before_hash, "to_snapshot_hash": after_hash})


def bind_transition_snapshots(transition: CheckpointTransition, before: EvidenceSnapshot,
                              after: EvidenceSnapshot) -> CheckpointTransition:
    if transition.from_checkpoint_ref.sha256 != before.checkpoint_ref.sha256 or transition.to_checkpoint_ref.sha256 != after.checkpoint_ref.sha256:
        raise ValueError("TRANSITION_SNAPSHOT_ENDPOINT_MISMATCH")
    endpoints_review_hash = transition_review_input(transition, before.snapshot_sha256, after.snapshot_sha256)
    changes = {}
    assessment = transition.comparability_assessment
    if endpoints_review_hash != assessment.review_input_sha256:
        assessment = assessment.model_copy(update={"status": VerificationStatus.NOT_REVIEWED, "reviewer_ref": None,
            "review_input_sha256": endpoints_review_hash})
        changes = {"independent_validity": VerificationStatus.NOT_REVIEWED, "independent_review_ref": None}
    return seal(transition.model_copy(update={"from_snapshot_hash": before.snapshot_sha256,
        "to_snapshot_hash": after.snapshot_sha256, "comparability_assessment": assessment,
        "analysis_eligibility": "REVIEW_REQUIRED", "content_sha256": None, **changes}))


def validate_transition(candidate: CheckpointTransition,
                        checkpoints: Iterable[CheckpointRecord],
                        snapshots: Iterable[EvidenceSnapshot],
                        review_records: dict[str, Any], *,
                        endpoint_releases: tuple[ReleasePackage, ReleasePackage] | None = None,
                        endpoint_tasks: tuple[TaskContract, TaskContract] | None = None) -> CheckpointTransition:
    from pancreatic_agent.sequential.replay import ReplayPermissionError, object_ref, require_formal_transition_endpoints

    verify_sealed(candidate)
    assessment = candidate.comparability_assessment
    valid = (endpoint_releases is not None
             and review_records.get("independent_review_ref") == candidate.independent_review_ref
             and review_records.get("review_input_sha256") == assessment.review_input_sha256)
    if valid:
        try:
            require_formal_transition_endpoints(candidate, endpoint_releases, endpoint_tasks)
        except ReplayPermissionError:
            valid = False
        else:
            cp_map = {cp.content_sha256: cp for cp in checkpoints}
            snapshot_map = {snap.content_sha256: snap for snap in snapshots}
            for release in endpoint_releases:
                cp = cp_map.get(release.checkpoint_ref.sha256)
                snap = snapshot_map.get(release.snapshot_ref.sha256)
                if cp is None or snap is None:
                    valid = False
                    break
                verify_sealed(cp)
                if (_cp_ref(cp) != release.checkpoint_ref or object_ref(snap) != release.snapshot_ref
                        or cp.independent_validity != VerificationStatus.VALID or cp.packet_status != "RELEASED"
                        or cp.packet_ref is None):
                    valid = False
                    break
    return seal(candidate.model_copy(update={"analysis_eligibility": "ELIGIBLE" if valid else "REVIEW_REQUIRED",
                                             "content_sha256": None}))
