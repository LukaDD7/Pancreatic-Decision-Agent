from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef, InputBinding, Producer
from pancreatic_agent.contracts.pdac_v21.environment import (
    CheckpointRecord,
    EvidenceSnapshot,
    EvidenceVersion,
    PermittedCitation,
    ReleasePackage,
    SnapshotDisposition,
    VerificationStatus,
)
from pancreatic_agent.sequential.contracts import canonical_sha256, seal, verify_sealed
from pancreatic_agent.sequential.replay import (
    QUALIFICATION_VERSION, episode_membership_binding, object_ref, release_episode,
    release_review_digest, require_current_review,
)
from .stages.evidence_ledger import assess_availability, snapshot_members_sha256
from scripts.cohort_construction.p2_checkpoint_packet import (
    build_source_manifest,
    compile_partition,
    freeze_checkpoint_packet,
    text_sha256,
)
from scripts.cohort_construction.p2_checkpoint_packet.compiler import ContractError


class ReleaseAdapterError(ValueError):
    pass


@dataclass(frozen=True)
class ReleaseResult:
    release: ReleasePackage
    packet: dict[str, Any]


def _ref(object_id: str, revision_id: str, digest: str, media_type: str = "application/json") -> ArtifactRef:
    return ArtifactRef(
        artifact_id=object_id,
        revision_id=revision_id,
        sha256=digest,
        hash_domain="CANONICAL_JSON_SHA256",
        media_type=media_type,
    )


def _citation_map(citations: Iterable[PermittedCitation]) -> dict[str, PermittedCitation]:
    result: dict[str, PermittedCitation] = {}
    for citation in citations:
        if citation.citation_id in result:
            raise ReleaseAdapterError("DUPLICATE_PERMITTED_CITATION_ID")
        result[citation.citation_id] = citation
    return result


def review_context_sha256(checkpoint, task, snapshot, questionnaire, purpose):
    """Computed when assigning the semantic review and checked when consuming it."""
    return canonical_sha256({
        "protocol": QUALIFICATION_VERSION, "purpose": purpose, "patient": checkpoint.patient_id,
        "episode": checkpoint.episode_id, "checkpoint": checkpoint.content_sha256,
        "task": task.content_sha256, "snapshot": snapshot.content_sha256,
        "questionnaire": questionnaire["sha256"],
    })


def _check_snapshot_bindings(
    checkpoint: CheckpointRecord,
    task: Any,
    snapshot: EvidenceSnapshot,
    purpose: str,
) -> None:
    for value in (checkpoint, task, snapshot):
        verify_sealed(value)
    if purpose not in ("MODEL_FORMAL", "DOCTOR_REVIEW"):
        raise ReleaseAdapterError("INVALID_STRICT_RELEASE_PURPOSE")
    if task.time_boundary_status != "EXACT" or task.time_boundary is None or task.time_boundary_precision not in ("MINUTE", "SECOND"):
        raise ReleaseAdapterError("TASK_TIME_BOUNDARY_UNRESOLVED")
    if checkpoint.patient_id != snapshot.patient_id:
        raise ReleaseAdapterError("RELEASE_CROSS_PATIENT_BINDING")
    if checkpoint.task_ref != object_ref(task) or snapshot.task_ref != checkpoint.task_ref:
        raise ReleaseAdapterError("RELEASE_TASK_BINDING_MISMATCH")
    if snapshot.checkpoint_ref.artifact_id != checkpoint.checkpoint_id:
        raise ReleaseAdapterError("RELEASE_CHECKPOINT_BINDING_MISMATCH")
    if snapshot.checkpoint_ref.revision_id != checkpoint.checkpoint_revision:
        raise ReleaseAdapterError("RELEASE_CHECKPOINT_REVISION_MISMATCH")
    if snapshot.checkpoint_ref.sha256 != checkpoint.content_sha256:
        raise ReleaseAdapterError("RELEASE_CHECKPOINT_HASH_MISMATCH")
    if snapshot.visibility_policy_version != task.visibility_policy_version:
        raise ReleaseAdapterError("RELEASE_VISIBILITY_POLICY_MISMATCH")
    if (checkpoint.mechanical_status != "PASS" or
        checkpoint.independent_validity in (VerificationStatus.INVALID, VerificationStatus.REJECTED) or
        (purpose == "MODEL_FORMAL" and checkpoint.independent_validity != VerificationStatus.VALID)):
        raise ReleaseAdapterError("CHECKPOINT_INDEPENDENT_REVIEW_REQUIRED")
    if any(entry.disposition == SnapshotDisposition.REVIEW_REQUIRED for entry in snapshot.entries):
        raise ReleaseAdapterError("SNAPSHOT_AVAILABILITY_REVIEW_REQUIRED")


def _check_target(proposal: dict[str, Any], checkpoint: CheckpointRecord, task: Any) -> None:
    target = proposal.get("target")
    expected = {
        "checkpoint_id": checkpoint.checkpoint_id,
        "decision_task_id": task.task_id,
        "visibility_policy_version": task.visibility_policy_version,
    }
    if target != expected:
        raise ReleaseAdapterError("SPLIT_PROPOSAL_TARGET_MISMATCH")


def _permitted_catalog(
    snapshot: EvidenceSnapshot,
    citations: dict[str, PermittedCitation],
    materials: list[dict[str, Any]],
) -> tuple[PermittedCitation, ...]:
    by_source = {(item["source_id"], item["source_version"]): item for item in materials}
    if len(by_source) != len(materials):
        raise ReleaseAdapterError("DUPLICATE_DOCTOR_SOURCE_VERSION")
    catalog: list[PermittedCitation] = []
    used: set[str] = set()
    for entry in snapshot.entries:
        if entry.disposition != SnapshotDisposition.INCLUDED:
            continue
        ref = entry.permitted_citation_ref
        if ref is None:
            raise ReleaseAdapterError("INCLUDED_EVIDENCE_WITHOUT_PERMITTED_CITATION")
        citation = citations.get(ref.artifact_id)
        if citation is None or canonical_sha256(citation.model_dump(mode="json")) != ref.sha256:
            raise ReleaseAdapterError("PERMITTED_CITATION_BINDING_MISMATCH")
        if citation.evidence_version_ref != entry.evidence_version_ref:
            raise ReleaseAdapterError("CITATION_EVIDENCE_VERSION_MISMATCH")
        material = by_source.get((citation.source_id, citation.source_version))
        if material is None:
            raise ReleaseAdapterError("CITATION_SOURCE_NOT_IN_DOCTOR_PACKET")
        text = material["text"]
        if citation.permitted_text_sha256 != material["sha256"] or text_sha256(text) != citation.permitted_text_sha256:
            raise ReleaseAdapterError("CITATION_PERMITTED_TEXT_HASH_MISMATCH")
        if not 0 <= citation.start < citation.end <= len(text):
            raise ReleaseAdapterError("CITATION_VISIBLE_COORDINATES_INVALID")
        if text[citation.start:citation.end] != citation.exact_quote:
            raise ReleaseAdapterError("CITATION_VISIBLE_COORDINATES_MISMATCH")
        catalog.append(citation)
        used.add(citation.citation_id)
    if used != set(citations):
        raise ReleaseAdapterError("CITATION_CATALOG_CONTAINS_NON-SNAPSHOT_CONTENT")
    return tuple(catalog)


def compile_release(
    checkpoint: CheckpointRecord,
    task: Any,
    snapshot: EvidenceSnapshot,
    exact_sources: list[dict[str, Any]],
    split_proposal: dict[str, Any],
    semantic_audit: dict[str, Any],
    questionnaire: dict[str, Any],
    citations: Iterable[PermittedCitation],
    *,
    packet_id: str,
    packet_version: str,
    producer: Producer,
    purpose: str = "DOCTOR_REVIEW",
    evidence_versions: Iterable[EvidenceVersion] = (),
) -> ReleaseResult:
    """Compile a target-specific packet without inferring time or semantic permission."""
    _check_snapshot_bindings(checkpoint, task, snapshot, purpose)
    _check_target(split_proposal, checkpoint, task)
    citation_map = _citation_map(citations)
    included_sources = set()
    for entry in snapshot.entries:
        if entry.disposition != SnapshotDisposition.INCLUDED:
            continue
        ref = entry.permitted_citation_ref
        if ref is not None and ref.artifact_id in citation_map:
            citation = citation_map[ref.artifact_id]
            included_sources.add((citation.source_id, citation.source_version))
    delivered_sources = {(source["source_id"], source["source_version"]) for source in exact_sources}
    if included_sources != delivered_sources:
        raise ReleaseAdapterError("EXACT_SOURCE_SET_DIFFERS_FROM_PERMITTED_SNAPSHOT")
    try:
        manifest = build_source_manifest(split_proposal["manifest_id"], exact_sources)
        compiled = compile_partition(manifest, split_proposal)
        packet = freeze_checkpoint_packet(
            compiled,
            semantic_audit,
            questionnaire,
            packet_id=packet_id,
            packet_version=packet_version,
        )
    except (ContractError, KeyError, TypeError) as exc:
        raise ReleaseAdapterError("EXISTING_PACKET_COMPILER_REJECTED_RELEASE") from exc
    catalog = _permitted_catalog(snapshot, citation_map, packet["materials"])
    if snapshot.snapshot_sha256 != snapshot_members_sha256(checkpoint.checkpoint_id, checkpoint.checkpoint_revision,
                                                           snapshot.visibility_policy_version, snapshot.entries):
        raise ReleaseAdapterError("SNAPSHOT_MEMBER_HASH_MISMATCH")
    context_hash = review_context_sha256(checkpoint, task, snapshot, questionnaire, purpose)
    if semantic_audit.get("release_context_sha256") != context_hash:
        raise ReleaseAdapterError("REVIEW_CONTEXT_CHANGED_OR_MISSING")
    versions = {}
    for version in evidence_versions:
        if version.evidence_version_id in versions:
            raise ReleaseAdapterError("DUPLICATE_RELEASE_EVIDENCE_VERSION")
        versions[version.evidence_version_id] = version
    sources = {(source["source_id"], source["source_version"]): source for source in exact_sources}
    if not catalog:
        raise ReleaseAdapterError("EMPTY_PERMITTED_PROJECTION")
    for citation in catalog:
        ref = citation.evidence_version_ref
        version = versions.get(ref.artifact_id)
        if version is None:
            raise ReleaseAdapterError("RELEASE_EVIDENCE_VERSION_REQUIRED")
        verify_sealed(version)
        anchor = version.source_anchor
        source = sources[citation.source_id, citation.source_version]
        if (version.patient_id != checkpoint.patient_id or ref.revision_id != version.revision_id
                or ref.sha256 != version.content_sha256 or anchor.source_id != citation.source_id
                or anchor.source_version != citation.source_version or anchor.source_sha256 != text_sha256(source["text"])):
            raise ReleaseAdapterError("RELEASE_SOURCE_VERSION_MISMATCH")
        disposition, reason = assess_availability(version, task.time_boundary,
            policy_version=task.visibility_policy_version, formal=True, boundary_precision=task.time_boundary_precision)
        if disposition != SnapshotDisposition.INCLUDED:
            raise ReleaseAdapterError("RELEASE_EVIDENCE_TIME_UNVERIFIED:" + reason)
    packet_ref = _ref(packet_id, packet_version, packet["packet_sha256"])
    release_id = "RELEASE-" + canonical_sha256({
        "checkpoint": checkpoint.content_sha256,
        "snapshot": snapshot.snapshot_sha256,
        "packet": packet["packet_sha256"],
        "purpose": purpose,
    })[:24]
    release = ReleasePackage(
        object_id=release_id,
        revision_id=packet_version,
        parent_revision_id=None,
        created_at=checkpoint.created_at,
        producer=producer,
        input_bindings=(InputBinding(role="independent_release_review_" + purpose.lower(), artifact_id=semantic_audit["assessment_id"],
                                     revision_id=QUALIFICATION_VERSION, sha256=canonical_sha256(semantic_audit)),
                        InputBinding(role="qualified_snapshot_members", artifact_id=snapshot.object_id,
                                     revision_id=snapshot.revision_id, sha256=snapshot.snapshot_sha256),
                        episode_membership_binding(checkpoint.patient_id, checkpoint.episode_id, snapshot.checkpoint_ref)),
        patient_id=checkpoint.patient_id,
        checkpoint_ref=snapshot.checkpoint_ref,
        task_ref=checkpoint.task_ref,
        snapshot_ref=_ref(snapshot.object_id, snapshot.revision_id, snapshot.content_sha256),
        packet_ref=packet_ref,
        clinical_content_sha256=packet["clinical_content_sha256"],
        permitted_citations=catalog,
        questionnaire_ref=_ref(
            questionnaire["canonical"],
            questionnaire["version"],
            questionnaire["sha256"],
        ),
        purpose=purpose,
        packet_status="RELEASED",
        data_origin=checkpoint.data_origin,
    )
    vote = release.input_bindings[0]
    subject = InputBinding(role="reviewed_release_projection", artifact_id=release.object_id,
                           revision_id=QUALIFICATION_VERSION, sha256=release_review_digest(release, vote))
    return ReleaseResult(seal(release.model_copy(update={"input_bindings": (*release.input_bindings, subject)})), packet)


def doctor_bundle(result: ReleaseResult, *, episode_id: str | None = None) -> dict[str, Any]:
    from scripts.cohort_construction.p2_checkpoint_fhir import doctor_bundle_from_packet

    if result.release.purpose != "DOCTOR_REVIEW" or result.release.packet_status != "RELEASED":
        raise ReleaseAdapterError("DOCTOR_RELEASE_NOT_PERMITTED")
    if result.release.questionnaire_ref is None:
        raise ReleaseAdapterError("DOCTOR_QUESTIONNAIRE_REQUIRED")
    require_current_review(result.release, "DOCTOR_REVIEW")
    from scripts.cohort_construction.p2_checkpoint_packet.compiler import _verify_packet
    _verify_packet(result.packet)
    if (result.packet["packet_sha256"] != result.release.packet_ref.sha256
            or result.packet["clinical_content_sha256"] != result.release.clinical_content_sha256
            or result.packet["questionnaire"]["sha256"] != result.release.questionnaire_ref.sha256):
        raise ReleaseAdapterError("DOCTOR_PROJECTION_BINDING_MISMATCH")
    bound_episode = release_episode(result.release)
    if episode_id is not None and episode_id != bound_episode:
        raise ReleaseAdapterError("DOCTOR_EPISODE_MEMBERSHIP_MISMATCH")
    return doctor_bundle_from_packet(result.packet, episode_id=bound_episode)


def reviewer_html(result: ReleaseResult, *, assignment_id: str, episode_id: str | None = None) -> str:
    from scripts.cohort_construction.p2_checkpoint_review_app.build import (
        build_reviewer_html,
    )

    bundle = doctor_bundle(result, episode_id=episode_id)
    return build_reviewer_html(
        bundle,
        assignment_id=assignment_id,
        expected_packet_sha256=result.packet["packet_sha256"],
    )
