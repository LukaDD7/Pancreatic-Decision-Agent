from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from pancreatic_agent.contracts.pdac_v21.common import (
    ArtifactRef,
    ValidationIssue,
    ValidationReceipt,
)
from pancreatic_agent.contracts.pdac_v21.environment import (
    AcquisitionStatus,
    ChangeOrigin,
    CheckpointTransition,
    EvidenceDelta,
    EvidenceSnapshot,
    EvidenceVersion,
    SnapshotDisposition,
    TimePrecision,
    TimeRole,
    VerificationStatus,
)
from pancreatic_agent.sequential.contracts import canonical_sha256, seal

from .evidence_ledger import assess_availability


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


def _membership(snapshot: EvidenceSnapshot) -> dict[str, str]:
    return {entry.evidence_version_ref.artifact_id: f"{entry.disposition.value}:{entry.reason_code}"
            for entry in snapshot.entries}


def _availability(membership: dict[str, str], version: EvidenceVersion) -> str:
    return membership.get(version.evidence_version_id, "ABSENT:NOT_IN_SNAPSHOT")



AVAILABILITY_ORIGINS = {
    "NEWLY_VISIBLE_EVIDENCE": ChangeOrigin.CLINICAL_EVIDENCE,
    "EXCLUSION_REASON_CHANGE": ChangeOrigin.POLICY_REVISION,
    "TASK_SCOPE_CHANGE": ChangeOrigin.POLICY_REVISION,
    "PROCESSING_CORRECTION": ChangeOrigin.PROCESSING_CORRECTION,
    "UNVERIFIED_TIME_CHANGE": ChangeOrigin.UNRESOLVED,
}


def classify_availability(before: str, after: str, version: EvidenceVersion, *,
                          before_boundary: str | None = None, after_boundary: str | None = None,
                          documented_processing: bool = False, documented_scope_change: bool = False) -> str:
    """A delivered projection and actual time of availability are distinct observations."""
    old_state, old_reason = before.split(":", 1)
    new_state, new_reason = after.split(":", 1)
    if documented_processing:
        return "PROCESSING_CORRECTION"
    if documented_scope_change or {old_reason, new_reason} & {"OUTSIDE_TASK_SCOPE", "TASK_SCOPE_EXCLUDED"}:
        return "TASK_SCOPE_CHANGE"
    if old_state == new_state == "EXCLUDED":
        return "EXCLUSION_REASON_CHANGE"
    if (old_state == "EXCLUDED" and new_state == "INCLUDED"
            and version.acquisition_status == AcquisitionStatus.OBTAINED
            and any(clock.role == TimeRole.AVAILABLE and clock.precision == TimePrecision.SECOND
                    for clock in version.times)):
        old_visibility = assess_availability(version, before_boundary, policy_version="delta", formal=False)
        new_visibility = assess_availability(version, after_boundary, policy_version="delta", formal=False)
        if (old_reason == "FUTURE_INFORMATION" and old_visibility[1] == "FUTURE_INFORMATION"
                and new_visibility[0] == SnapshotDisposition.INCLUDED):
            return "NEWLY_VISIBLE_EVIDENCE"
    return "UNVERIFIED_TIME_CHANGE"

def _related(after: EvidenceVersion, before: EvidenceVersion, relation: str,
             statuses: tuple[VerificationStatus, ...]) -> bool:
    return any(item.relation_type == relation and item.target_version_ref.artifact_id == before.evidence_version_id
               and item.target_version_ref.sha256 == before.content_sha256 and item.status in statuses
               for item in after.relations)


def compile_evidence_delta(transition: CheckpointTransition, before_snapshot: EvidenceSnapshot,
                           after_snapshot: EvidenceSnapshot, object_matches: dict[str, ArtifactRef],
                           before_versions: Iterable[EvidenceVersion], after_versions: Iterable[EvidenceVersion], *,
                           origin_resolver: Callable[[str, EvidenceVersion | None, EvidenceVersion | None], ChangeOrigin]
                           | None = None, before_boundary: str | None = None,
                           after_boundary: str | None = None) -> DeltaResult:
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
                                   if change in ("ADDED", "REVISED", "INVALIDATED")
                                   else ChangeOrigin.UNRESOLVED)
    clinical, processing, pending, issues = [], [], [], []
    old_membership = _membership(before_snapshot)
    new_membership = _membership(after_snapshot)

    def availability_delta(evidence_id, before, after, match, event_group_id=None):
        old = _availability(old_membership, before)
        new = _availability(new_membership, after)
        if old == new:
            return
        specified = resolver("AVAILABILITY_CHANGED", before, after)
        category = classify_availability(
            old, new, after, before_boundary=before_boundary, after_boundary=after_boundary,
            documented_processing=specified == ChangeOrigin.PROCESSING_CORRECTION,
            documented_scope_change=specified == ChangeOrigin.POLICY_REVISION)
        origin = AVAILABILITY_ORIGINS[category]
        item = _delta(transition, evidence_id, before, after, "AVAILABILITY_CHANGED",
                      old_membership, new_membership, match, origin,
                      VerificationStatus.REVIEW_REQUIRED if origin == ChangeOrigin.UNRESOLVED
                      else VerificationStatus.SOURCE_SUPPORTED, event_group_id,
                      verification_basis=category)
        _append(item, clinical, processing, pending)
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
                item = _delta(transition, evidence_id, None, after, "ADDED", old_membership, new_membership,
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
                availability_delta(evidence_id, before, after, match)
                continue
            if _related(after, before, "SUPERSEDES", (VerificationStatus.VALID, VerificationStatus.SOURCE_SUPPORTED)):
                change = "REVISED"
            elif _related(after, before, "INVALIDATES", (VerificationStatus.VALID, VerificationStatus.SOURCE_SUPPORTED)):
                change = "INVALIDATED"
            elif _related(after, before, "SUPERSEDES", (VerificationStatus.PROPOSED,)) or _related(after, before, "INVALIDATES", (VerificationStatus.PROPOSED,)):
                change = "REVISED" if any(relation.relation_type == "SUPERSEDES" for relation in after.relations) else "INVALIDATED"
                item = _delta(transition, evidence_id, before, after, change, old_membership, new_membership,
                              match, ChangeOrigin.UNRESOLVED, VerificationStatus.REVIEW_REQUIRED)
                pending.append(item)
                continue
            else:
                issues.append(("PDAC21-VERSION-002", "DIFFERENT_CONTENT_WITHOUT_VERSION_RELATION", evidence_id))
                continue
            item = _delta(transition, evidence_id, before, after, change, old_membership, new_membership,
                          match, resolver(change, before, after))
            _append(item, clinical, processing, pending)
            availability_delta(evidence_id, before, after, match, item.event_group_id)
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
           after: EvidenceVersion | None, change_type: str, before_snapshot: dict[str, str],
           after_snapshot: dict[str, str], match: ArtifactRef, origin: ChangeOrigin,
           verification=VerificationStatus.SOURCE_SUPPORTED, event_group_id: str | None = None,
           verification_basis: str = "Exact object, version and source relation") -> EvidenceDelta:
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
        verification_basis=verification_basis,
        data_origin=transition.data_origin))
