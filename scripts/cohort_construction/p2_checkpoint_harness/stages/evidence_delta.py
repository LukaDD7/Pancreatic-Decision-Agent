from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from pancreatic_agent.contracts.pdac_v21.common import (
    ArtifactRef,
    ValidationIssue,
    ValidationReceipt,
)
from pancreatic_agent.contracts.pdac_v21.environment import (
    ChangeOrigin,
    CheckpointTransition,
    EvidenceDelta,
    EvidenceSnapshot,
    EvidenceVersion,
    VerificationStatus,
)
from pancreatic_agent.sequential.contracts import canonical_sha256, seal


@dataclass(frozen=True)
class DeltaResult:
    deltas: tuple[EvidenceDelta, ...]
    processing: tuple[EvidenceDelta, ...]
    pending: tuple[EvidenceDelta, ...]
    receipt: ValidationReceipt


def _version_ref(version: EvidenceVersion) -> ArtifactRef:
    return ArtifactRef(artifact_id=version.evidence_version_id, revision_id=version.revision_id,
        sha256=version.content_sha256, hash_domain="CANONICAL_JSON_SHA256", media_type="application/json")


def _anchor_ref(version: EvidenceVersion) -> ArtifactRef:
    anchor = version.source_anchor
    return ArtifactRef(artifact_id=anchor.anchor_id, revision_id=anchor.source_version,
        sha256=canonical_sha256(anchor.model_dump(mode="json")), hash_domain="CANONICAL_JSON_SHA256",
        media_type="application/json")


def _availability(snapshot: EvidenceSnapshot, version: EvidenceVersion) -> str:
    entry = next((entry for entry in snapshot.entries if entry.evidence_version_ref.artifact_id == version.evidence_version_id), None)
    return entry.disposition.value + ":" + entry.reason_code if entry else "ABSENT:NOT_IN_SNAPSHOT"


def _related(after: EvidenceVersion, before: EvidenceVersion, relation: str,
             statuses: tuple[VerificationStatus, ...]) -> bool:
    return any(item.relation_type == relation and item.target_version_ref.artifact_id == before.evidence_version_id
               and item.target_version_ref.sha256 == before.content_sha256 and item.status in statuses
               for item in after.relations)


def compile_evidence_delta(transition: CheckpointTransition, before_snapshot: EvidenceSnapshot,
                           after_snapshot: EvidenceSnapshot, object_matches: dict[str, ArtifactRef],
                           before_versions: Iterable[EvidenceVersion], after_versions: Iterable[EvidenceVersion], *,
                           origin_resolver: Callable[[str, EvidenceVersion | None, EvidenceVersion | None], ChangeOrigin]
                           | None = None) -> DeltaResult:
    if transition.analysis_eligibility != "ELIGIBLE":
        raise ValueError("TRANSITION_NOT_INDEPENDENTLY_ELIGIBLE")
    if transition.from_snapshot_hash != before_snapshot.snapshot_sha256 or transition.to_snapshot_hash != after_snapshot.snapshot_sha256:
        raise ValueError("STALE_TRANSITION_SNAPSHOT_HASH")
    before_map = {version.evidence_version_id: version for version in before_versions}
    after_map = {version.evidence_version_id: version for version in after_versions}
    before_by_evidence: dict[str, list[EvidenceVersion]] = {}
    after_by_evidence: dict[str, list[EvidenceVersion]] = {}
    for version in before_map.values():
        before_by_evidence.setdefault(version.evidence_id, []).append(version)
    for version in after_map.values():
        after_by_evidence.setdefault(version.evidence_id, []).append(version)
    resolver = origin_resolver or (lambda change, before, after: ChangeOrigin.CLINICAL_EVIDENCE
                                   if change in ("ADDED", "REVISED", "INVALIDATED") else ChangeOrigin.UNRESOLVED)
    clinical, processing, pending, issues = [], [], [], []
    for evidence_id in sorted(set(before_by_evidence) | set(after_by_evidence)):
        old_versions = before_by_evidence.get(evidence_id, [])
        new_versions = after_by_evidence.get(evidence_id, [])
        match = object_matches.get(evidence_id)
        if match is None:
            issues.append(("PDAC21-REG-014", "OBJECT_MATCH_MISSING_OR_AMBIGUOUS", evidence_id))
            continue
        if not old_versions:
            for after in new_versions:
                if any(_related(after, before, "SAME_OBSERVATION_COPY", (VerificationStatus.VALID, VerificationStatus.SOURCE_SUPPORTED))
                       for old_list in before_by_evidence.values() for before in old_list):
                    continue
                item = _delta(transition, evidence_id, None, after, "ADDED", before_snapshot, after_snapshot,
                              match, resolver("ADDED", None, after))
                _append(item, clinical, processing, pending)
            continue
        if not new_versions:
            issues.append(("PDAC21-VERSION-001", "MISSING_VERSION_IS_NOT_INVALIDATION", evidence_id))
            continue
        for after in new_versions:
            copy_of_old = any(_related(after, before, "SAME_OBSERVATION_COPY",
                (VerificationStatus.VALID, VerificationStatus.SOURCE_SUPPORTED)) for before in old_versions)
            if copy_of_old:
                continue
            before = next((old for old in old_versions if old.evidence_version_id == after.evidence_version_id), None)
            if before is None:
                related_old = next((old for old in old_versions if any(
                    relation.target_version_ref.artifact_id == old.evidence_version_id for relation in after.relations)), None)
                if related_old is None:
                    issues.append(("PDAC21-VERSION-002", "DIFFERENT_CONTENT_WITHOUT_VERSION_RELATION", evidence_id))
                    continue
                before = related_old
            if before.content_sha256 == after.content_sha256:
                if _availability(before_snapshot, before) != _availability(after_snapshot, after):
                    item = _delta(transition, evidence_id, before, after, "AVAILABILITY_CHANGED",
                                  before_snapshot, after_snapshot, match,
                                  resolver("AVAILABILITY_CHANGED", before, after))
                    _append(item, clinical, processing, pending)
                continue
            if _related(after, before, "SUPERSEDES", (VerificationStatus.VALID, VerificationStatus.SOURCE_SUPPORTED)):
                change = "REVISED"
            elif _related(after, before, "INVALIDATES", (VerificationStatus.VALID, VerificationStatus.SOURCE_SUPPORTED)):
                change = "INVALIDATED"
            elif _related(after, before, "SUPERSEDES", (VerificationStatus.PROPOSED,)) or _related(after, before, "INVALIDATES", (VerificationStatus.PROPOSED,)):
                change = "REVISED" if any(relation.relation_type == "SUPERSEDES" for relation in after.relations) else "INVALIDATED"
                item = _delta(transition, evidence_id, before, after, change, before_snapshot, after_snapshot,
                              match, ChangeOrigin.UNRESOLVED, VerificationStatus.REVIEW_REQUIRED)
                pending.append(item)
                continue
            else:
                issues.append(("PDAC21-VERSION-002", "DIFFERENT_CONTENT_WITHOUT_VERSION_RELATION", evidence_id))
                continue
            item = _delta(transition, evidence_id, before, after, change, before_snapshot, after_snapshot,
                          match, resolver(change, before, after))
            _append(item, clinical, processing, pending)
            if _availability(before_snapshot, before) != _availability(after_snapshot, after):
                availability = _delta(transition, evidence_id, before, after, "AVAILABILITY_CHANGED",
                    before_snapshot, after_snapshot, match, resolver("AVAILABILITY_CHANGED", before, after),
                    event_group_id=item.event_group_id)
                _append(availability, clinical, processing, pending)
    receipt = ValidationReceipt(status="PASS" if not issues and not pending else "REVIEW_REQUIRED",
        issues=tuple(ValidationIssue(issue_id=issue_id, code=code, object_ref=object_id,
            field_path=None, source_refs=(), first_observed_stage="evidence_delta",
            blocks=("FORMAL_DELTA_E_METRICS",), retryable=False,
            allowed_repair_scope="independent_object_or_version_review") for issue_id, code, object_id in issues),
        input_sha256=canonical_sha256({"transition": transition.content_sha256,
            "before": before_snapshot.snapshot_sha256, "after": after_snapshot.snapshot_sha256}),
        output_sha256=canonical_sha256([item.model_dump(mode="json") for item in clinical]))
    return DeltaResult(tuple(clinical), tuple(processing), tuple(pending), receipt)


def _append(item: EvidenceDelta, clinical: list, processing: list, pending: list) -> None:
    if item.change_origin == ChangeOrigin.CLINICAL_EVIDENCE:
        clinical.append(item)
    elif item.change_origin in (ChangeOrigin.PROCESSING_CORRECTION, ChangeOrigin.POLICY_REVISION):
        processing.append(item)
    else:
        pending.append(item)


def _delta(transition: CheckpointTransition, evidence_id: str, before: EvidenceVersion | None,
           after: EvidenceVersion | None, change_type: str, before_snapshot: EvidenceSnapshot,
           after_snapshot: EvidenceSnapshot, match: ArtifactRef, origin: ChangeOrigin,
           verification=VerificationStatus.SOURCE_SUPPORTED, event_group_id: str | None = None) -> EvidenceDelta:
    identity = {"transition": transition.content_sha256, "evidence": evidence_id,
                "before": before.evidence_version_id if before else None,
                "after": after.evidence_version_id if after else None, "change": change_type}
    group = event_group_id or "DGROUP-" + canonical_sha256({**identity, "change": "GROUP"})[:24]
    base = {"object_id": "DELTA-" + canonical_sha256(identity)[:24], "revision_id": "1",
            "parent_revision_id": None, "created_at": transition.created_at, "producer": transition.producer,
            "input_bindings": ()}
    refs = tuple(_anchor_ref(version) for version in (before, after) if version is not None)
    transition_ref = ArtifactRef(artifact_id=transition.transition_id, revision_id=transition.revision_id,
        sha256=transition.content_sha256, hash_domain="CANONICAL_JSON_SHA256", media_type="application/json")
    return seal(EvidenceDelta(**base, patient_id=transition.patient_id,
        delta_id=base["object_id"], event_group_id=group, transition_ref=transition_ref,
        evidence_id=evidence_id, before_version_ref=_version_ref(before) if before else None,
        after_version_ref=_version_ref(after) if after and change_type != "INVALIDATED" else None,
        change_type=change_type,
        availability_before=_availability(before_snapshot, before) if before else "ABSENT:NOT_IN_SNAPSHOT",
        availability_after=_availability(after_snapshot, after) if after else "INVALIDATED:EXPLICIT_VERSION_RELATION",
        source_anchor_refs=refs, object_match_ref=match, change_origin=origin,
        verification_status=verification,
        verification_basis="Program verification of exact object/version/source relation; independent reference remains separately identified.",
        data_origin=transition.data_origin))
