from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any

from pancreatic_agent.contracts.pdac_v21.common import (
    ArtifactRef,
    DataOrigin,
    Producer,
    ValidationIssue,
    ValidationReceipt,
)
from pancreatic_agent.contracts.pdac_v21.environment import (
    CheckpointRecord,
    EvidenceLedger,
    EvidenceObject,
    EvidenceSnapshot,
    EvidenceSnapshotEntry,
    EvidenceVersion,
    PermittedCitation,
    SnapshotDisposition,
    SourceAnchor,
    TimePrecision,
    TimeRole,
    VerificationStatus,
)
from pancreatic_agent.sequential.contracts import canonical_sha256, seal
from scripts.cohort_construction.p2_pathway_replay.core import clock_at_precision, relation_to_cutoff


class EvidenceLedgerError(ValueError):
    pass


def _source_map(exact_sources: Iterable[dict[str, Any]] | dict[str, dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    result = {}
    iterable = exact_sources.values() if isinstance(exact_sources, dict) else exact_sources
    for source in iterable:
        source_id = source["source_id"]
        source_version = source.get("source_version") or source.get("sha256", source.get("source_sha256"))
        key = (source_id, source_version)
        if key in result:
            raise EvidenceLedgerError("DUPLICATE_SOURCE_VERSION")
        if source.get("coordinate_unit", "UNICODE_CODEPOINT") == "UNICODE_CODEPOINT":
            text = source.get("text")
            if not isinstance(text, str):
                raise EvidenceLedgerError("SOURCE_TEXT_REQUIRED")
            import hashlib
            if hashlib.sha256(text.encode("utf-8")).hexdigest() != source.get("sha256", source.get("source_sha256")):
                raise EvidenceLedgerError("SOURCE_HASH_MISMATCH")
        result[key] = source
    return result


def verify_source_anchor(anchor: SourceAnchor, exact_sources: Iterable[dict[str, Any]]) -> None:
    sources = _source_map(exact_sources)
    source = sources.get((anchor.source_id, anchor.source_version))
    if source is None:
        raise EvidenceLedgerError("SOURCE_VERSION_NOT_ACCESSIBLE")
    if source.get("source_version") != anchor.source_version:
        raise EvidenceLedgerError("SOURCE_VERSION_MISMATCH")
    if source.get("sha256", source.get("source_sha256")) != anchor.source_sha256:
        raise EvidenceLedgerError("ANCHOR_COORDINATE_HASH_MISMATCH")
    if anchor.coordinate_unit == "UNICODE_CODEPOINT":
        text = source["text"]
        if text[anchor.start:anchor.end] != anchor.exact_quote:
            raise EvidenceLedgerError("ANCHOR_QUOTE_COORDINATE_MISMATCH")
    else:
        value = source.get("fields", {})
        for part in (anchor.field_path or "").strip("/").split("/"):
            if not part:
                raise EvidenceLedgerError("FIELD_PATH_REQUIRED")
            if isinstance(value, list):
                value = value[int(part)]
            elif isinstance(value, dict) and part in value:
                value = value[part]
            else:
                raise EvidenceLedgerError("ORIGINAL_FIELD_NOT_FOUND")
        if str(value) != anchor.exact_quote:
            raise EvidenceLedgerError("ORIGINAL_FIELD_VALUE_MISMATCH")


def _base(version: EvidenceVersion, object_id: str) -> dict[str, Any]:
    return {"schema_version": version.schema_version, "protocol_version": version.protocol_version,
            "object_id": object_id, "revision_id": version.revision_id,
            "parent_revision_id": version.parent_revision_id, "created_at": version.created_at,
            "producer": version.producer, "input_bindings": version.input_bindings,
            "content_sha256": None}


def build_evidence_ledger(exact_sources: list[dict[str, Any]],
                          source_bindings: Iterable[EvidenceVersion],
                          identity_registry: ArtifactRef, *,
                          source_manifest_ref: ArtifactRef,
                          producer: Producer) -> EvidenceLedger:
    sources = _source_map(exact_sources)
    objects: list[EvidenceObject] = []
    versions: list[EvidenceVersion] = []
    issues: list[ValidationIssue] = []
    seen_versions: set[str] = set()
    for original in source_bindings:
        if original.evidence_version_id in seen_versions:
            raise EvidenceLedgerError("DUPLICATE_EVIDENCE_VERSION_ID")
        seen_versions.add(original.evidence_version_id)
        try:
            verify_source_anchor(original.source_anchor, sources)
            status = VerificationStatus.SOURCE_SUPPORTED
        except EvidenceLedgerError as exc:
            status = VerificationStatus.REVIEW_REQUIRED
            issues.append(ValidationIssue(issue_id="PDAC21-SOURCE-001", code=str(exc),
                object_ref=original.evidence_version_id, field_path="/source_anchor",
                source_refs=(original.source_anchor.source_id,), first_observed_stage="evidence_ledger",
                blocks=("FORMAL_INPUT_RELEASE",), retryable=False,
                allowed_repair_scope="exact_source_and_coordinate_verification"))
        version = seal(original.model_copy(update={"source_binding_status": status, "content_sha256": None}))
        versions.append(version)
        obj_base = _base(version, "EVOBJ-" + canonical_sha256({"patient": version.patient_id, "evidence": version.evidence_id})[:24])
        objects.append(seal(EvidenceObject(**obj_base, patient_id=version.patient_id,
            evidence_id=version.evidence_id, clinical_object_id=version.clinical_object_id,
            encounter_id=None, test_id=None, identity_status=VerificationStatus.PROPOSED,
            data_origin=version.data_origin)))
    patient_ids = {version.patient_id for version in versions}
    if len(patient_ids) != 1:
        raise EvidenceLedgerError("LEDGER_REQUIRES_ONE_PATIENT")
    first = versions[0] if versions else None
    ledger_id = "LEDGER-" + canonical_sha256({"source_manifest": source_manifest_ref.model_dump(mode="json"),
                                             "versions": sorted(seen_versions)})[:24]
    base = {"object_id": ledger_id, "revision_id": "1", "parent_revision_id": None,
            "created_at": first.created_at if first else datetime.now().astimezone().isoformat(),
            "producer": producer, "input_bindings": ()}
    receipt = ValidationReceipt(status="PASS" if not issues else "REVIEW_REQUIRED", issues=tuple(issues),
                                input_sha256=canonical_sha256({"sources": exact_sources, "versions": sorted(seen_versions)}),
                                output_sha256=None)
    ledger = EvidenceLedger(**base, patient_id=patient_ids.pop(), objects=tuple(objects), versions=tuple(versions),
        source_manifest_ref=source_manifest_ref, identity_registry_ref=identity_registry,
        validation_receipt=receipt, data_origin=first.data_origin if first else DataOrigin.SYNTHETIC)
    sealed = seal(ledger)
    return seal(sealed.model_copy(update={"validation_receipt": receipt.model_copy(update={"output_sha256": sealed.content_sha256}),
                                          "content_sha256": None}))


def _parse_instant(value: str) -> datetime:
    return datetime.fromisoformat(value)


def assess_availability(version: EvidenceVersion, time_boundary: str | None, *,
                        policy_version: str, formal: bool, boundary_precision: str = "SECOND") -> tuple[SnapshotDisposition, str]:
    if time_boundary is None:
        return SnapshotDisposition.REVIEW_REQUIRED, "TASK_TIME_BOUNDARY_UNRESOLVED"
    available = [item for item in version.times if item.role == TimeRole.AVAILABLE]
    if len(available) != 1:
        return SnapshotDisposition.REVIEW_REQUIRED, "AVAILABLE_TIME_MISSING_OR_AMBIGUOUS"
    clock = available[0]
    if clock.value is None or clock.precision not in (TimePrecision.SECOND, TimePrecision.MINUTE):
        return SnapshotDisposition.REVIEW_REQUIRED, "AVAILABILITY_PRECISION_UNRESOLVED"
    if formal and not (clock.source_anchor_ref or clock.supporting_anchor_refs):
        return SnapshotDisposition.REVIEW_REQUIRED, "AVAILABLE_TIME_SOURCE_REQUIRED"
    if clock.conflicting_anchor_refs:
        return SnapshotDisposition.REVIEW_REQUIRED, "AVAILABILITY_ORDER_UNRESOLVED"
    required = VerificationStatus.VALID if formal else VerificationStatus.SOURCE_SUPPORTED
    if clock.status != required and not (not formal and clock.status == VerificationStatus.VALID):
        return SnapshotDisposition.REVIEW_REQUIRED, "AVAILABLE_TIME_NOT_INDEPENDENTLY_VERIFIED"
    if version.availability_status != required and not (not formal and version.availability_status == VerificationStatus.VALID):
        return SnapshotDisposition.REVIEW_REQUIRED, "EVIDENCE_AVAILABILITY_NOT_VERIFIED"
    if "T" not in clock.value:
        return SnapshotDisposition.REVIEW_REQUIRED, "AVAILABILITY_PRECISION_UNRESOLVED"
    try:
        available_at = _parse_instant(clock.value)
        boundary_at = _parse_instant(time_boundary)
        if available_at.tzinfo is None or boundary_at.tzinfo is None:
            return SnapshotDisposition.REVIEW_REQUIRED, "INVALID_AVAILABILITY_DATETIME"
    except (ValueError, TypeError):
        return SnapshotDisposition.REVIEW_REQUIRED, "INVALID_AVAILABILITY_DATETIME"
    source_time = clock_at_precision(clock.value, clock.precision.value.lower())
    cutoff = clock_at_precision(time_boundary, boundary_precision.lower())
    order = relation_to_cutoff(source_time, cutoff)
    if order == "AFTER":
        return SnapshotDisposition.EXCLUDED, "FUTURE_INFORMATION"
    if order not in {"BEFORE", "SAME_TIME_UNORDERED"}:
        # An exact instant at the beginning of a coarse cutoff is always in scope.
        if not (order == "SAME_MINUTE_UNORDERED" and clock.precision == TimePrecision.SECOND
                and source_time["value"] == cutoff["value"]):
            return SnapshotDisposition.REVIEW_REQUIRED, "AVAILABILITY_ORDER_UNRESOLVED"
    if version.source_binding_status not in (VerificationStatus.SOURCE_SUPPORTED, VerificationStatus.VALID):
        return SnapshotDisposition.REVIEW_REQUIRED, "SOURCE_BINDING_NOT_VERIFIED"
    return SnapshotDisposition.INCLUDED, "PERMITTED_BY_" + policy_version


def snapshot_members_sha256(checkpoint_id, revision, policy, entries):
    return canonical_sha256({"checkpoint": checkpoint_id, "checkpoint_revision": revision,
                             "policy": policy, "entries": [entry.model_dump(mode="json") for entry in entries]})


def build_evidence_snapshot(checkpoint: CheckpointRecord, ledger: EvidenceLedger,
                            task, visibility_policy_version: str, *,
                            citations: dict[str, PermittedCitation],
                            formal: bool, producer: Producer,
                            included_version_ids: Iterable[str] | None = None,
                            frozen_projection_basis: str | None = None) -> EvidenceSnapshot:
    if checkpoint.patient_id != ledger.patient_id or checkpoint.task_ref.sha256 != task.content_sha256:
        raise EvidenceLedgerError("CHECKPOINT_TASK_OR_PATIENT_BINDING_MISMATCH")
    if formal and (task.time_boundary_status != "EXACT" or task.time_boundary is None
                   or task.time_boundary_precision not in ("MINUTE", "SECOND")):
        raise EvidenceLedgerError("TASK_TIME_BOUNDARY_UNRESOLVED")
    if formal and included_version_ids is not None:
        raise EvidenceLedgerError("FROZEN_DEVELOPMENT_PROJECTION_CANNOT_FORMAL_RELEASE")
    frozen_versions = set(included_version_ids) if included_version_ids is not None else None
    if frozen_versions is not None and not frozen_projection_basis:
        raise EvidenceLedgerError("FROZEN_PROJECTION_BASIS_REQUIRED")
    entries = []
    for version in ledger.versions:
        if frozen_versions is None:
            disposition, reason = assess_availability(version, task.time_boundary,
                                                      policy_version=visibility_policy_version, formal=formal,
                                                      boundary_precision=task.time_boundary_precision)
        elif version.evidence_version_id in frozen_versions:
            if version.source_binding_status in (VerificationStatus.SOURCE_SUPPORTED, VerificationStatus.VALID):
                disposition, reason = SnapshotDisposition.INCLUDED, "FROZEN_DEVELOPMENT_VISIBILITY_PROJECTION"
            else:
                disposition, reason = SnapshotDisposition.REVIEW_REQUIRED, "SOURCE_BINDING_NOT_VERIFIED"
        else:
            disposition, reason = SnapshotDisposition.EXCLUDED, "NOT_IN_FROZEN_CP_VISIBILITY_PROJECTION"
        citation = citations.get(version.evidence_version_id)
        if disposition == SnapshotDisposition.INCLUDED and citation is None:
            disposition, reason = SnapshotDisposition.REVIEW_REQUIRED, "PERMITTED_CITATION_NOT_COMPILED"
        if disposition != SnapshotDisposition.INCLUDED:
            citation = None
        citation_valid = citation is None or citation.evidence_version_ref.sha256 == version.content_sha256
        if citation is not None and frozen_versions is None:
            citation_valid = citation_valid and citation.exact_quote in version.source_anchor.exact_quote
        elif citation is not None:
            import hashlib
            citation_valid = citation_valid and (
                citation.permitted_text_sha256 == hashlib.sha256(citation.exact_quote.encode("utf-8")).hexdigest()
                and citation.start == 0 and citation.end == len(citation.exact_quote))
        if not citation_valid:
            disposition, reason, citation = SnapshotDisposition.REVIEW_REQUIRED, "CITATION_NOT_WITHIN_PERMITTED_SOURCE", None
        version_ref = ArtifactRef(artifact_id=version.evidence_version_id, revision_id=version.revision_id,
            sha256=version.content_sha256, hash_domain="CANONICAL_JSON_SHA256", media_type="application/json")
        entries.append(EvidenceSnapshotEntry(evidence_version_ref=version_ref,
            disposition=disposition, reason_code=reason,
            permitted_citation_ref=ArtifactRef(artifact_id=citation.citation_id, revision_id="1",
                sha256=canonical_sha256(citation.model_dump(mode="json")), hash_domain="CANONICAL_JSON_SHA256",
                media_type="application/json") if citation else None,
            availability_basis=visibility_policy_version + ":" + reason
                               + (":" + frozen_projection_basis if frozen_projection_basis else "")))
    snapshot_hash = snapshot_members_sha256(checkpoint.checkpoint_id, checkpoint.checkpoint_revision,
                                           visibility_policy_version, entries)
    base = {"object_id": "SNAP-" + snapshot_hash[:24], "revision_id": checkpoint.checkpoint_revision,
            "parent_revision_id": None, "created_at": checkpoint.created_at, "producer": producer,
            "input_bindings": ()}
    checkpoint_ref = ArtifactRef(artifact_id=checkpoint.checkpoint_id, revision_id=checkpoint.checkpoint_revision,
        sha256=checkpoint.content_sha256, hash_domain="CANONICAL_JSON_SHA256", media_type="application/json")
    return seal(EvidenceSnapshot(**base, patient_id=checkpoint.patient_id, checkpoint_ref=checkpoint_ref,
        task_ref=checkpoint.task_ref, visibility_policy_version=visibility_policy_version,
        entries=tuple(entries), snapshot_sha256=snapshot_hash, data_origin=checkpoint.data_origin))
