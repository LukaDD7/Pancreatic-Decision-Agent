from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from pancreatic_agent.contracts.pdac_v21.common import (
    ActorType,
    ArtifactRef,
    DataOrigin,
    FreezeStatus,
    InputBinding,
    NextStep,
    Producer,
    TaskContract,
)
from pancreatic_agent.contracts.pdac_v21.environment import (
    AcquisitionStatus,
    AssertionState,
    CheckpointRecord,
    CheckpointTransition,
    EpisodeRecord,
    EvidenceLedger,
    EvidenceSnapshot,
    EvidenceTime,
    EvidenceVersion,
    MigrationRecord,
    PermittedCitation,
    ProcessingStatus,
    SourceAnchor,
    SourceMatchStatus,
    TimePrecision,
    TimeRole,
    VerificationStatus,
    VersionRelation,
)
from pancreatic_agent.sequential.contracts import (
    ContractValidationError,
    canonical_json,
    canonical_sha256,
    parse_json_bytes,
    seal,
)
from scripts.cohort_construction.p2_checkpoint_harness.r61_case_audit import build_r61_case_audit
from scripts.cohort_construction.p2_checkpoint_harness.stages.candidate_materials import (
    FORMAT as CANDIDATE_FORMAT, PROJECTION_FORMAT_V2, verify_candidate_projection,
)
from scripts.cohort_construction.p2_checkpoint_harness.stages.evidence_delta import (
    DeltaResult,
    compile_evidence_delta,
)
from scripts.cohort_construction.p2_checkpoint_harness.stages.evidence_ledger import (
    EvidenceLedgerError,
    build_evidence_ledger,
    build_evidence_snapshot,
)
from scripts.cohort_construction.p2_checkpoint_harness.stages.ordering import compare
from scripts.cohort_construction.p2_checkpoint_harness.stages.transitions import (
    bind_transition_snapshots,
    project_comparator_chain,
    propose_transitions,
)

DELIVERY_FORMAT = "p2-candidate-checkpoint-material-0.6.1-set"
PACKET_FORMAT = "p2-candidate-checkpoint-material-0.6.1"
EXPORT_FORMAT = "pdac-v21-r61-contract-export-1.0.0"
MAX_INPUT_BYTES = 16 * 1024 * 1024
TIME_ROLES = {
    "exam_time": TimeRole.EXAM,
    "sample_time": TimeRole.SAMPLE,
    "specimen_time": TimeRole.SAMPLE,
    "body_record_time": TimeRole.RECORDED,
    "source_create_time": TimeRole.RECORDED,
    "encounter_admission_time": TimeRole.EVENT,
    "report_time": TimeRole.REPORT,
    "report_date": TimeRole.REPORT,
    "issued": TimeRole.REPORT,
    "verified_time": TimeRole.VERIFIED,
}
PRECISE_CLOCK = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)


class MigrationInputError(ValueError):
    pass


@dataclass(frozen=True)
class ContractExport:
    case_id: str
    tasks: tuple[TaskContract, ...]
    checkpoints: tuple[CheckpointRecord, ...]
    episodes: tuple[EpisodeRecord, ...]
    ledgers: tuple[EvidenceLedger, ...]
    snapshots: tuple[EvidenceSnapshot, ...]
    transitions: tuple[CheckpointTransition, ...]
    delta_results: dict[str, DeltaResult]
    citations_by_cp: dict[str, tuple[PermittedCitation, ...]]
    migrations: tuple[MigrationRecord, ...]
    issues: tuple[dict[str, Any], ...]
    source_coverage: dict[str, Any]
    raw_artifacts: dict[str, Any]


def _load(path: Path) -> Any:
    if not path.is_file():
        raise MigrationInputError("INPUT_NOT_ACCESSIBLE:" + str(path))
    return parse_json_bytes(path.read_bytes(), max_bytes=MAX_INPUT_BYTES)


def _byte_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _ref(artifact_id: str, revision_id: str, digest: str) -> ArtifactRef:
    return ArtifactRef(
        artifact_id=artifact_id,
        revision_id=revision_id,
        sha256=digest,
        hash_domain="CANONICAL_JSON_SHA256",
        media_type="application/json",
    )


def _model_ref(model: Any, artifact_id: str | None = None) -> ArtifactRef:
    return _ref(artifact_id or model.object_id, model.revision_id, model.content_sha256)


def _old_ref(old: dict[str, Any], artifact_id: str, revision: str) -> ArtifactRef:
    declared = old.get("content_sha256")
    digest = canonical_sha256({key: value for key, value in old.items() if key != "content_sha256"})
    if declared is not None and declared != digest:
        raise MigrationInputError("OLD_CONTENT_HASH_MISMATCH:" + artifact_id)
    return _ref(artifact_id, revision, digest)


def _issue(issue_id: str, code: str, object_ref: str | None, detail: str) -> dict[str, Any]:
    return {
        "issue_id": issue_id,
        "code": code,
        "object_ref": object_ref,
        "detail": detail,
        "status": "REVIEW_REQUIRED",
        "blocks": ["FORMAL_INPUT_RELEASE", "FORMAL_TRANSITION_INCLUSION", "CLINICAL_REFERENCE"],
    }


def _base(object_id: str, producer: Producer, created_at: str, old: InputBinding) -> dict[str, Any]:
    return {
        "object_id": object_id,
        "revision_id": "v2.1-r61-1",
        "parent_revision_id": None,
        "created_at": created_at,
        "producer": producer,
        "input_bindings": (old,),
        "content_sha256": None,
    }


def _task_clock(clock: Any) -> tuple[str | None, str, str, str]:
    if not isinstance(clock, dict) or not isinstance(clock.get("value"), str) or not clock["value"]:
        raise MigrationInputError("OLD_TASK_CLOCK_VALUE_REQUIRED")
    raw = clock["value"]
    old_precision = str(clock.get("precision", "unknown")).upper()
    old_precision = {"DATE": "DAY"}.get(old_precision, old_precision)
    precision = old_precision if old_precision in {"SECOND", "MINUTE", "DAY", "MONTH"} else "UNKNOWN"
    if precision in {"SECOND", "MINUTE"} and PRECISE_CLOCK.fullmatch(raw):
        return raw, raw, precision, "EXACT"
    return None, raw, precision, "REVIEW_REQUIRED"


def _source_version(source: dict[str, Any]) -> str:
    actual = hashlib.sha256(source["text"].encode("utf-8")).hexdigest()
    return "r61-delivery-" + actual[:16]


def _source_view_key(view: dict[str, Any]) -> str:
    return view["source_id"] + "@" + view["source_version"]


def _source_view(
    source: dict[str, Any],
    case_id: str,
    *,
    allow_documented_delivery_supplement: bool = False,
    verified_projection: bool = False,
) -> dict[str, Any]:
    text = source.get("text")
    declared = source.get("source_sha256")
    if not isinstance(source.get("source_id"), str) or not source["source_id"]:
        raise MigrationInputError("OLD_SOURCE_ID_REQUIRED:" + case_id)
    if not isinstance(text, str) or not isinstance(declared, str):
        raise MigrationInputError("OLD_SOURCE_TEXT_OR_HASH_REQUIRED:" + source["source_id"])
    actual = hashlib.sha256(text.encode("utf-8")).hexdigest()
    supplemented = actual != declared
    if verified_projection and source.get("projection_sha256") != actual:
        raise MigrationInputError("CANDIDATE_PROJECTION_HASH_MISMATCH")
    if supplemented and not (allow_documented_delivery_supplement or verified_projection):
        raise MigrationInputError("OLD_SOURCE_HASH_MISMATCH:" + source["source_id"])
    return {
        "source_id": source["source_id"],
        "source_version": _source_version(source),
        "text": text,
        "sha256": actual,
        "legacy_source_sha256": declared,
        "delivery_transform": ("VERIFIED_CP_MASK_PROJECTION" if verified_projection and supplemented
                               else "DELIVERY_CLINICIAN_NAME_LENGTH_PRESERVING_LITERAL_REPLACEMENT"
                               if supplemented else None),
        "coordinate_unit": "UNICODE_CODEPOINT",
    }


def _times(source: dict[str, Any], anchor_ref: ArtifactRef) -> tuple[EvidenceTime, ...]:
    clocks = source.get("clocks") or {}
    if not isinstance(clocks, dict):
        raise MigrationInputError("OLD_SOURCE_CLOCKS_MUST_BE_OBJECT:" + source["source_id"])
    result = []
    for name, role in TIME_ROLES.items():
        raw = clocks.get(name)
        if isinstance(raw, dict):
            raw = raw.get("value")
        if raw is None:
            continue
        if not isinstance(raw, str):
            raise MigrationInputError("OLD_SOURCE_CLOCK_VALUE_NOT_STRING:" + source["source_id"])
        result.append(EvidenceTime(
            role=role,
            value=raw,
            precision=TimePrecision.UNKNOWN,
            source_anchor_ref=anchor_ref,
            status=VerificationStatus.PROPOSED,
            basis="r61 field " + name + " preserved in its original role; no available_at inference.",
            supporting_anchor_refs=(anchor_ref,),
            conflicting_anchor_refs=(),
        ))
    return tuple(result)


def _evidence_version(
    source: dict[str, Any],
    *,
    case_id: str,
    data_origin: DataOrigin,
    producer: Producer,
    created_at: str,
    allow_documented_delivery_supplement: bool = False,
) -> EvidenceVersion:
    view = _source_view(
        source,
        case_id,
        allow_documented_delivery_supplement=allow_documented_delivery_supplement,
    )
    text = view["text"]
    evidence_id = "EV-R61-" + canonical_sha256({"patient": case_id, "source": view["source_id"]})[:24]
    version_id = "EVV-R61-" + canonical_sha256({
        "patient": case_id,
        "source": view["source_id"],
        "text_sha256": view["sha256"],
    })[:24]
    anchor = SourceAnchor(
        anchor_id="ANCHOR-" + version_id,
        source_id=view["source_id"],
        source_version=view["source_version"],
        source_sha256=view["sha256"],
        coordinate_unit="UNICODE_CODEPOINT",
        start=0,
        end=len(text),
        field_path=None,
        exact_quote=text,
    )
    anchor_ref = _ref(anchor.anchor_id, anchor.source_version, canonical_sha256(anchor.model_dump(mode="json")))
    source_binding = InputBinding(
        role="frozen_r61_delivery_source_text",
        artifact_id=view["source_id"],
        revision_id=view["source_version"],
        sha256=view["sha256"],
    )
    return seal(EvidenceVersion(
        **_base(version_id, producer, created_at, source_binding),
        patient_id=case_id,
        evidence_id=evidence_id,
        evidence_version_id=version_id,
        clinical_object_id="COBJ-R61-" + canonical_sha256({"patient": case_id, "source": view["source_id"]})[:24],
        source_anchor=anchor,
        times=_times(source, anchor_ref),
        assertion_state=AssertionState.INDETERMINATE,
        assertion_scope="Whole-document candidate migration; no single clinical assertion inferred.",
        acquisition_status=AcquisitionStatus.OBTAINED,
        processing_status=ProcessingStatus.RECOGNIZED,
        source_match_status=SourceMatchStatus.EXACT,
        source_level="PRIMARY_REPORT",
        relations=(),
        source_binding_status=VerificationStatus.PROPOSED,
        availability_status=VerificationStatus.REVIEW_REQUIRED,
        independent_evidence_review_ref=None,
        data_origin=data_origin,
    ))


def _permitted_citation(
    version: EvidenceVersion,
    delivery_view: dict[str, Any] | None = None,
) -> PermittedCitation:
    anchor = version.source_anchor
    text = delivery_view["text"] if delivery_view else anchor.exact_quote
    permitted_hash = delivery_view["sha256"] if delivery_view else anchor.source_sha256
    source_version = delivery_view["source_version"] if delivery_view else anchor.source_version
    version_ref = _ref(version.evidence_version_id, version.revision_id, version.content_sha256)
    projection = canonical_sha256({
        "evidence_version": version.evidence_version_id,
        "permitted_text_sha256": permitted_hash,
    })[:16]
    return PermittedCitation(
        citation_id="CIT-R61-" + version.evidence_version_id + "-" + projection,
        evidence_version_ref=version_ref,
        source_id=anchor.source_id,
        source_version=source_version,
        permitted_text_sha256=permitted_hash,
        start=0,
        end=len(text),
        exact_quote=text,
    )


def _anchor_ref(version: EvidenceVersion) -> ArtifactRef:
    anchor = version.source_anchor
    return _ref(anchor.anchor_id, anchor.source_version,
                canonical_sha256(anchor.model_dump(mode="json")))


def _identity_registry(versions: Iterable[EvidenceVersion]) -> dict[str, Any]:
    rows = [{
        "patient_id": version.patient_id,
        "evidence_id": version.evidence_id,
        "evidence_version_id": version.evidence_version_id,
        "clinical_object_id": version.clinical_object_id,
        "identity_status": "PROPOSED",
        "source_id": version.source_anchor.source_id,
        "source_version": version.source_anchor.source_version,
        "source_sha256": version.source_anchor.source_sha256,
    } for version in versions]
    unique = {row["evidence_version_id"]: row for row in rows}
    if len(unique) != len(rows):
        raise MigrationInputError("DUPLICATE_MIGRATED_EVIDENCE_VERSION")
    return {
        "format": "pdac-v21-r61-proposed-identity-registry-1.0.0",
        "independent_review_status": "NOT_REVIEWED",
        "entries": [unique[key] for key in sorted(unique)],
    }


def _delivery_adjudication(packets: Iterable[dict[str, Any]]) -> dict[str, Any]:
    items = {}
    for packet in packets:
        candidates = [packet.get("global_adjudication"), *(packet.get("supporting_adjudications") or [])]
        for item in candidates:
            if isinstance(item, dict) and item.get("checkpoint_id"):
                items[item["checkpoint_id"]] = item
    return {
        "format": "p2-checkpoint-adjudication-delivery-fallback-0.6.1",
        "items": list(items.values()),
        "coverage": "PARTIAL_DELIVERY_PACKETS_ONLY",
    }


def adapt_frozen_run(
    run_manifest: dict[str, Any],
    exact_sources: Iterable[dict[str, Any]] | None,
    policy_versions: dict[str, str],
) -> ContractExport:
    required_policies = {
        "allowed_source_policy_version",
        "visibility_policy_version",
        "migration_rule_version",
        "identity_registry_version",
    }
    if set(policy_versions) != required_policies or any(not value for value in policy_versions.values()):
        raise MigrationInputError("EXACT_POLICY_VERSION_SET_REQUIRED")
    manifest = run_manifest.get("material_manifest")
    packets = run_manifest.get("checkpoint_materials")
    case_id = run_manifest.get("case_id")
    if not isinstance(manifest, dict) or not isinstance(packets, list) or not isinstance(case_id, str):
        raise MigrationInputError("R61_DELIVERY_RUN_MANIFEST_REQUIRED")
    projection_formats = {CANDIDATE_FORMAT + "-set", PROJECTION_FORMAT_V2 + "-set"}
    if manifest.get("format") not in {DELIVERY_FORMAT, *projection_formats} or manifest.get("case_id") != case_id:
        raise MigrationInputError("UNSUPPORTED_OR_CROSS_CASE_DELIVERY_MANIFEST")
    if manifest.get("not_doctor_release") is not True:
        raise MigrationInputError("DELIVERY_DOCTOR_RELEASE_BOUNDARY_MISSING")
    declared_manifest_hash = manifest.get("manifest_sha256")
    actual_manifest_hash = canonical_sha256({key: value for key, value in manifest.items() if key != "manifest_sha256"})
    if declared_manifest_hash != actual_manifest_hash:
        raise MigrationInputError("OLD_MANIFEST_HASH_MISMATCH:" + case_id)
    origin = DataOrigin(run_manifest.get("data_origin"))
    documented_supplement = (
        run_manifest.get("delivery_clinician_name_supplement_verified") is True
        and manifest.get("direct_identifier_deidentification", {}).get("delivery_clinician_name_supplement")
        == "LENGTH_PRESERVING_LITERAL_REPLACEMENT"
    )
    created_at = run_manifest.get("created_at")
    if not isinstance(created_at, str):
        raise MigrationInputError("EXPORT_CREATED_AT_REQUIRED")
    producer = Producer(
        actor_type=ActorType.PROGRAM,
        actor_id="pdac-v21-r61-offline-export",
        run_id=run_manifest.get("export_run_id", "EXPORT-R61-" + case_id),
        code_commit=run_manifest.get("code_commit", "WORKTREE_UNCOMMITTED"),
        model=None,
        prompt_sha256=None,
        config_sha256=canonical_sha256(policy_versions),
    )
    current_projection = manifest["format"] in projection_formats
    exact_rows = {}
    external = {}
    external_versions: dict[str, EvidenceVersion] = {}
    for source in exact_sources if exact_sources is not None else run_manifest.get("exact_sources") or ():
        view = _source_view(source, case_id)
        if view["source_id"] in external:
            raise MigrationInputError("DUPLICATE_EXACT_SOURCE_ID:" + view["source_id"])
        exact_rows[view["source_id"]] = source
        external[view["source_id"]] = view
        external_versions[view["source_id"]] = _evidence_version(
            source, case_id=case_id, data_origin=origin, producer=producer, created_at=created_at)
    tasks: list[TaskContract] = []
    checkpoints: list[CheckpointRecord] = []
    ledgers: list[EvidenceLedger] = []
    snapshots: list[EvidenceSnapshot] = []
    migrations: list[MigrationRecord] = []
    issues: list[dict[str, Any]] = []
    graph: list[dict[str, Any]] = []
    raw_graph: list[dict[str, Any]] = []
    all_versions: dict[str, EvidenceVersion] = {
        version.evidence_version_id: version for version in external_versions.values()}
    all_source_views: dict[str, dict[str, Any]] = {
        _source_view_key(view): view for view in external.values()}
    delivery_views_by_cp: dict[str, dict[str, dict[str, Any]]] = {}
    citations_by_cp: dict[str, tuple[PermittedCitation, ...]] = {}
    versions_by_cp: dict[str, list[EvidenceVersion]] = {}
    packet_by_id = {packet["checkpoint_id"]: packet for packet in packets}
    old_refs: dict[str, ArtifactRef] = {}
    cp_by_id: dict[str, CheckpointRecord] = {}
    task_by_hash: dict[str, TaskContract] = {}
    snapshot_by_cp: dict[str, EvidenceSnapshot] = {}
    source_usage: Counter[str] = Counter()
    source_lineage: list[dict[str, Any]] = []
    supplemented_versions: set[str] = set()
    expected_ids = {item.get("checkpoint_id") for item in manifest.get("packets", [])}
    actual_ids = {item.get("checkpoint_id") for item in packets if isinstance(item, dict)}
    if expected_ids != actual_ids or len(actual_ids) != len(packets):
        raise MigrationInputError("DELIVERY_MANIFEST_PACKET_SET_MISMATCH:" + case_id)
    manifest_hashes = {item["checkpoint_id"]: item.get("content_sha256") for item in manifest["packets"]}
    if len(manifest_hashes) != len(manifest["packets"]):
        raise MigrationInputError("DUPLICATE_DELIVERY_MANIFEST_PACKET")
    for packet in packets:
        checkpoint_id = packet["checkpoint_id"]
        if not manifest_hashes[checkpoint_id] or manifest_hashes[checkpoint_id] != packet.get("content_sha256"):
            raise MigrationInputError("DELIVERY_MANIFEST_PACKET_HASH_MISMATCH")
        if packet.get("format") != manifest["format"].removesuffix("-set") or packet.get("case_id") != case_id:
            raise MigrationInputError("UNSUPPORTED_OR_CROSS_CASE_PACKET:" + checkpoint_id)
        if packet.get("not_doctor_release") is not True:
            raise MigrationInputError("PACKET_DOCTOR_RELEASE_BOUNDARY_MISSING:" + checkpoint_id)
        old_refs[checkpoint_id] = _old_ref(packet, checkpoint_id, packet["format"])
        if current_projection:
            try:
                repeats = verify_candidate_projection(packet, exact_rows)
                recorded = packet["masked_projection"]["repeated_span_candidates"]
                # v2 used set iteration when enumerating target sources.
                if packet["format"] == PROJECTION_FORMAT_V2:
                    repeats, recorded = sorted(repeats, key=canonical_sha256), sorted(recorded, key=canonical_sha256)
                if repeats != recorded:
                    raise ValueError("RESIDUAL_MASK_CANDIDATE_SET_MISMATCH")
            except (KeyError, TypeError, ValueError) as exc:
                raise MigrationInputError("CANDIDATE_SOURCE_PROJECTION_VERIFICATION_FAILED:" + checkpoint_id) from exc
    delivery_occurrences: dict[str, dict[str, tuple[dict[str, Any], dict[str, Any], bool]]] = {}
    for packet in packets:
        packet_supplement = documented_supplement and packet.get(
            "direct_identifier_deidentification", {}
        ).get("delivery_clinician_name_supplement") == "LENGTH_PRESERVING_LITERAL_REPLACEMENT"
        for source in packet.get("included_sources") or []:
            source_id = source.get("source_id")
            if source_id in external:
                continue
            view = _source_view(
                source, case_id, allow_documented_delivery_supplement=packet_supplement)
            delivery_occurrences.setdefault(source_id, {})[view["sha256"]] = (
                source, view, packet_supplement)
    fallback_versions_by_source: dict[str, list[EvidenceVersion]] = {}
    delivery_version_by_projection: dict[tuple[str, str], EvidenceVersion] = {}
    for source_id, occurrences in sorted(delivery_occurrences.items()):
        variants = []
        for source, view, packet_supplement in occurrences.values():
            version = _evidence_version(
                source, case_id=case_id, data_origin=origin, producer=producer,
                created_at=created_at, allow_documented_delivery_supplement=packet_supplement)
            variants.append(version)
            all_source_views[_source_view_key(view)] = view
        variants.sort(key=lambda item: item.evidence_version_id)
        primary = variants[0]
        primary_ref = _ref(primary.evidence_version_id, primary.revision_id, primary.content_sha256)
        related_variants = []
        for version in variants:
            if version.evidence_version_id != primary.evidence_version_id:
                relation = VersionRelation(
                    relation_type="SAME_OBSERVATION_COPY",
                    target_version_ref=primary_ref,
                    status=VerificationStatus.SOURCE_SUPPORTED,
                    source_anchor_refs=(_anchor_ref(version), _anchor_ref(primary)),
                    basis="Same source_id with distinct CP-specific delivery masks; deterministic processing-copy relation, not a clinical revision or independent original-source verification.",
                )
                version = seal(version.model_copy(update={
                    "relations": (*version.relations, relation), "content_sha256": None}))
            related_variants.append(version)
            delivery_version_by_projection[(source_id, version.source_anchor.source_sha256)] = version
            all_versions[version.evidence_version_id] = version
        fallback_versions_by_source[source_id] = related_variants
        issues.append(_issue(
            "PDAC21-MIG-006", "SOURCE_BUNDLE_DELIVERY_ONLY", source_id,
            "This source was not present under the same source_id in the verified original bundle; delivery text and processing-copy relations are preserved without claiming independent original-source coverage."))
    for packet in sorted(packets, key=lambda item: item["checkpoint_id"]):
        checkpoint_id = packet["checkpoint_id"]
        old_ref = old_refs[checkpoint_id]
        old_binding = InputBinding(
            role="frozen_r61_candidate_checkpoint",
            artifact_id=old_ref.artifact_id,
            revision_id=old_ref.revision_id,
            sha256=old_ref.sha256,
        )
        boundary, raw_boundary, precision, boundary_status = _task_clock(packet.get("evaluation", {}).get("clock"))
        question = packet.get("management_question")
        goal = packet.get("management_goal")
        if not isinstance(question, str) or not question or not isinstance(goal, str) or not goal:
            raise MigrationInputError("OLD_MANAGEMENT_QUESTION_OR_GOAL_REQUIRED:" + checkpoint_id)
        question_id = "MQ-R61-" + canonical_sha256({"patient": case_id, "question": question})[:24]
        task_id = "TASK-R61-" + checkpoint_id
        scope = packet.get("evaluation", {}).get("scope")
        scope_map = {
            "PRIMARY_TASK_PREOPERATIVE_OR_NAT_REASSESSMENT": "PRIMARY",
            "NON_PRIMARY_P2_POSTOPERATIVE_TRAJECTORY": "NON_PRIMARY",
        }
        task = seal(TaskContract(
            **_base(task_id, producer, created_at, old_binding),
            task_id=task_id,
            task_version="v2.1-r61-candidate-1",
            management_goal=goal,
            management_question_id=question_id,
            assessment_purpose=question,
            task_next_key_step=NextStep(
                status="UNDETERMINED",
                description=None,
                provider_ref=None,
                evidence_refs=(),
            ),
            time_boundary=boundary,
            time_boundary_status=boundary_status,
            time_boundary_raw=raw_boundary,
            time_boundary_precision=precision,
            guideline_id=None,
            guideline_version=None,
            guideline_sha256=None,
            allowed_source_policy_version=policy_versions["allowed_source_policy_version"],
            visibility_policy_version=policy_versions["visibility_policy_version"],
            task_scope=scope_map.get(scope, "UNDETERMINED"),
            freeze_status=FreezeStatus.DRAFT,
            data_origin=origin,
        ))
        task_ref = _model_ref(task, task_id)
        kind = packet.get("kind")
        if kind not in {"BEFORE_ACQUISITION", "AFTER_EVIDENCE_ARRIVAL", "MANAGEMENT_REASSESSMENT"}:
            raise MigrationInputError("OLD_CHECKPOINT_KIND_UNKNOWN:" + checkpoint_id)
        checkpoint = seal(CheckpointRecord(
            **_base(checkpoint_id, producer, created_at, old_binding),
            patient_id=case_id,
            checkpoint_id=checkpoint_id,
            checkpoint_revision="v2.1-r61-1",
            episode_id=packet["episode_id"],
            task_ref=task_ref,
            historical_event_status=VerificationStatus.PROPOSED,
            cp_origin="DOCUMENTED_MANAGEMENT" if kind == "MANAGEMENT_REASSESSMENT" else "RESEARCH_OPPORTUNITY",
            opportunity_type=kind,
            mechanical_status="REVIEW_REQUIRED",
            independent_validity=VerificationStatus.NOT_REVIEWED,
            packet_status="REVIEW_REQUIRED",
            evaluation_scope=task.task_scope,
            evaluation_scope_basis="r61 program scope retained as candidate metadata; not an independent inclusion decision.",
            management_event_refs=(),
            source_anchor_refs=(),
            candidate_graph_ref=None,
            evidence_snapshot_ref=None,
            packet_ref=None,
            migration_refs=(),
            data_origin=origin,
        ))
        tasks.append(task)
        checkpoints.append(checkpoint)
        cp_by_id[checkpoint_id] = checkpoint
        task_by_hash[task.content_sha256] = task
        migration = seal(MigrationRecord(
            **_base("MIG-R61-" + checkpoint_id, producer, created_at, old_binding),
            patient_id=case_id,
            old_object_ref=old_ref,
            new_object_ref=_model_ref(checkpoint, checkpoint_id),
            migration_type="LOCAL_REVIEW_REQUIRED",
            reason="Candidate identity and scope adapted; exact time availability, Episode and CP validity remain independently unreviewed.",
            old_new_counts=(1, 1),
            data_origin=origin,
        ))
        migrations.append(migration)
        issues.append(_issue(
            "PDAC21-MIG-001",
            "R61_PROXY_CLOCK_NOT_AVAILABLE_AT",
            checkpoint_id,
            "Old " + str(packet.get("evaluation", {}).get("time_basis")) + " retained only as raw candidate task boundary.",
        ))
        issues.append(_issue(
            "PDAC21-MIG-002",
            "R61_CANDIDATE_NOT_INDEPENDENTLY_REVIEWED",
            checkpoint_id,
            "Old review_status and primary_evaluation_eligible do not establish v2.1 independent validity.",
        ))
        sources = packet.get("included_sources")
        if not isinstance(sources, list):
            raise MigrationInputError("OLD_INCLUDED_SOURCES_REQUIRED:" + checkpoint_id)
        source_views = []
        versions = []
        delivery_views = {}
        packet_supplement = documented_supplement and packet.get(
            "direct_identifier_deidentification", {}
        ).get("delivery_clinician_name_supplement") == "LENGTH_PRESERVING_LITERAL_REPLACEMENT"
        for source in sources:
            view = _source_view(
                source,
                case_id,
                allow_documented_delivery_supplement=packet_supplement,
                verified_projection=current_projection,
            )
            supplied = external.get(view["source_id"])
            delivery_views[view["source_id"]] = view
            selected_view = supplied or view
            view_key = _source_view_key(selected_view)
            previous_view = all_source_views.get(view_key)
            if previous_view is not None and previous_view != selected_view:
                raise MigrationInputError("PATIENT_SOURCE_VERSION_CONFLICT:" + view_key)
            all_source_views[view_key] = selected_view
            source_views.append(selected_view)
            source_usage[view["source_id"]] += 1
            version = external_versions.get(view["source_id"])
            if version is None:
                version = delivery_version_by_projection.get((view["source_id"], view["sha256"]))
            if version is None:
                raise MigrationInputError("DELIVERY_VERSION_PROJECTION_MISSING:" + view_key)
            versions.append(version)
            lineage = {
                "patient_id": case_id,
                "checkpoint_id": checkpoint_id,
                "evidence_version_id": version.evidence_version_id,
                "source_id": view["source_id"],
                "legacy_declared_source_sha256": view["legacy_source_sha256"],
                "delivery_text_sha256": view["sha256"],
                "coordinate_hash_domain": "DELIVERY_TEXT_SHA256",
                "delivery_transform": view["delivery_transform"],
                "change_origin": "PROCESSING_CORRECTION" if view["delivery_transform"] else "UNCHANGED_DELIVERY_COPY",
            }
            source_lineage.append(lineage)
            if view["delivery_transform"] == "DELIVERY_CLINICIAN_NAME_LENGTH_PRESERVING_LITERAL_REPLACEMENT":
                supplemented_versions.add(version.evidence_version_id)
        source_views.sort(key=lambda item: item["source_id"])
        versions = [variant for version in versions
                    for variant in fallback_versions_by_source.get(
                        version.source_anchor.source_id, [version])]
        versions.sort(key=lambda item: item.evidence_version_id)
        versions_by_cp[checkpoint_id] = versions
        delivery_views_by_cp[checkpoint_id] = delivery_views
        for edge in packet.get("related_checkpoints", []):
            raw_graph.append({
                "owner_checkpoint_id": checkpoint_id,
                "owner_checkpoint_sha256": old_ref.sha256,
                **edge,
            })
            if edge.get("direction") not in {"incoming", "outgoing"}:
                issues.append(_issue(
                    "PDAC21-MIG-003", "OLD_RELATION_DIRECTION_UNRESOLVED",
                    checkpoint_id, str(edge.get("direction"))))
    episodes = []
    for old_episode in manifest.get("management_episodes", []):
        episode_id = old_episode.get("episode_id")
        old_episode_ref = _old_ref(old_episode, episode_id, manifest["format"])
        binding = InputBinding(
            role="frozen_r61_candidate_episode",
            artifact_id=episode_id,
            revision_id=manifest["format"],
            sha256=old_episode_ref.sha256,
        )
        members = tuple(_model_ref(cp_by_id[item], item) for item in old_episode.get("checkpoint_ids", []) if item in cp_by_id)
        if len(members) != len(old_episode.get("checkpoint_ids", [])):
            raise MigrationInputError("EPISODE_MEMBER_SET_NOT_CONSERVED:" + episode_id)
        episode = seal(EpisodeRecord(
            **_base(episode_id, producer, created_at, binding),
            patient_id=case_id,
            episode_id=episode_id,
            management_goal=old_episode["goal"],
            member_checkpoint_refs=members,
            start_evidence_refs=(),
            end_evidence_refs=(),
            restart_evidence_refs=(),
            boundary_proposal_status=VerificationStatus.PROPOSED,
            independent_validity=VerificationStatus.NOT_REVIEWED,
            data_origin=origin,
        ))
        episodes.append(episode)
        migrations.append(seal(MigrationRecord(
            **_base("MIG-R61-" + episode_id, producer, created_at, binding),
            patient_id=case_id,
            old_object_ref=old_episode_ref,
            new_object_ref=_model_ref(episode, episode_id),
            migration_type="LOCAL_REVIEW_REQUIRED",
            reason="Whole-case r61 goal container retained as a candidate Episode; no new clinical splitting rule inferred.",
            old_new_counts=(1, 1),
            data_origin=origin,
        )))
    registry = _identity_registry(all_versions.values())
    registry_hash = canonical_sha256(registry)
    registry_ref = _ref(
        "IDENTITY-R61-" + registry_hash[:24],
        policy_versions["identity_registry_version"], registry_hash)
    manifest_ref = _ref("MANIFEST-R61-" + case_id, manifest["format"], actual_manifest_hash)
    ordered_versions = sorted(all_versions.values(), key=lambda item: item.evidence_version_id)
    ledger = build_evidence_ledger(
        [all_source_views[key] for key in sorted(all_source_views)],
        ordered_versions,
        registry_ref,
        source_manifest_ref=manifest_ref,
        producer=producer,
    )
    ledgers.append(ledger)
    version_by_source = {}
    for version in ledger.versions:
        version_by_source.setdefault(version.source_anchor.source_id, version)
    ledger_version_by_id = {version.evidence_version_id: version for version in ledger.versions}
    for checkpoint in checkpoints:
        included_versions = [ledger_version_by_id[version.evidence_version_id]
                             for version in versions_by_cp[checkpoint.checkpoint_id]]
        delivery_views = delivery_views_by_cp[checkpoint.checkpoint_id]
        citations = {
            version.evidence_version_id: _permitted_citation(
                version, delivery_views.get(version.source_anchor.source_id))
            for version in included_versions
        }
        citations_by_cp[checkpoint.checkpoint_id] = tuple(
            citations[key] for key in sorted(citations))
        snapshot = build_evidence_snapshot(
            checkpoint,
            ledger,
            task_by_hash[checkpoint.task_ref.sha256],
            policy_versions["visibility_policy_version"],
            citations=citations,
            formal=False,
            producer=producer,
            included_version_ids={version.evidence_version_id for version in included_versions},
            frozen_projection_basis="R61_PACKET_MEMBERSHIP_NOT_AVAILABLE_AT_VERIFICATION",
        )
        snapshots.append(snapshot)
        snapshot_by_cp[checkpoint.checkpoint_id] = snapshot

    def evidence_refs(citation: dict[str, Any]) -> tuple[ArtifactRef, ...]:
        version = version_by_source.get(citation.get("source_id"))
        return (_anchor_ref(version),) if version else ()

    def ordering_refs(*checkpoint_ids: str) -> tuple[dict[str, Any], ...]:
        refs = []
        for checkpoint_id in checkpoint_ids:
            for source in packet_by_id[checkpoint_id].get("researcher_target_originals") or []:
                version = version_by_source.get(source.get("source_id"))
                if version:
                    refs.append(_anchor_ref(version).model_dump(mode="json"))
        return refs

    adjudication = run_manifest.get("checkpoint_adjudication") or _delivery_adjudication(packets)
    projected_graph, projected_provenance = project_comparator_chain(
        adjudication, cp_by_id, evidence_ref_resolver=evidence_refs)
    projection_provenance = list(projected_provenance)
    for candidate in projected_graph:
        source_id = candidate["from_checkpoint_id"]
        target_id = candidate["to_checkpoint_id"]
        candidate["ordering_evidence"] = ordering_refs(source_id, target_id)
        order = compare(packet_by_id[source_id]["evaluation"], packet_by_id[target_id]["evaluation"])
        if order["relation"] != "before":
            candidate["ordering_status"] = "REVIEW_REQUIRED"
        graph.append(candidate)
    projected_pairs = {(item["from_checkpoint_id"], item["to_checkpoint_id"]) for item in projected_graph}
    for edge in raw_graph:
        if edge.get("relation") != "evidence_arrival" or edge.get("direction") not in {"incoming", "outgoing"}:
            continue
        owner = edge["owner_checkpoint_id"]
        other = edge.get("checkpoint_id")
        source_id, target_id = ((other, owner) if edge["direction"] == "incoming" else (owner, other))
        if source_id not in cp_by_id or target_id not in cp_by_id or (source_id, target_id) in projected_pairs:
            continue
        before_ids = {version.evidence_version_id for version in versions_by_cp[source_id]}
        dependency_refs = [_anchor_ref(version).model_dump(mode="json")
                           for version in versions_by_cp[target_id]
                           if version.evidence_version_id not in before_ids]
        order = compare(packet_by_id[source_id]["evaluation"], packet_by_id[target_id]["evaluation"])
        candidate = {
            "from_checkpoint_id": source_id,
            "to_checkpoint_id": target_id,
            "relation_type": "EVIDENCE_DEPENDENCY",
            "relation_origin": "R61_DIAGNOSTIC_EVENT_PROJECTION",
            "ordering_status": "SOURCE_SUPPORTED" if order["relation"] == "before" else "REVIEW_REQUIRED",
            "ordering_evidence": ordering_refs(source_id, target_id),
            "dependency_evidence": dependency_refs,
            "intermediate_context_ids": [],
            "projection_status": "PROJECTED",
        }
        candidate["candidate_id"] = "CAND-R61-" + canonical_sha256(candidate)[:24]
        graph.append(candidate)
        projected_pairs.add((source_id, target_id))
        projection_provenance.append({
            "checkpoint_id": target_id,
            "candidate_id": candidate["candidate_id"],
            "projection_status": "PROJECTED",
            "relation_origin": candidate["relation_origin"],
            "raw_comparator_checkpoint_id": source_id,
            "projected_comparator_checkpoint_id": source_id,
            "intermediate_context_ids": [],
            "evidence_supports": [],
        })
    unique_graph = {(
        item["from_checkpoint_id"], item["to_checkpoint_id"], item["relation_type"]
    ): item for item in graph}
    missing_endpoints = [item for item in unique_graph.values() if item["from_checkpoint_id"] not in cp_by_id or item["to_checkpoint_id"] not in cp_by_id]
    for item in missing_endpoints:
        issues.append(_issue("PDAC21-MIG-004", "OLD_RELATION_ENDPOINT_NOT_DELIVERED", item["candidate_id"], "Candidate relation retained in raw graph only."))
    usable_graph = [item for item in unique_graph.values() if item not in missing_endpoints]
    proposed = propose_transitions(usable_graph, checkpoints, episodes, task_resolver=lambda ref: task_by_hash[ref.sha256])
    transitions = tuple(
        bind_transition_snapshots(item, snapshot_by_cp[item.from_checkpoint_ref.artifact_id], snapshot_by_cp[item.to_checkpoint_ref.artifact_id])
        for item in proposed
    )
    identity_entries = {entry["evidence_id"]: entry for entry in registry["entries"]}
    object_matches = {
        evidence_id: _ref("MATCH-R61-" + evidence_id, policy_versions["identity_registry_version"],
                          canonical_sha256(entry))
        for evidence_id, entry in identity_entries.items()
    }
    delta_results = {}
    for transition in transitions:
        before = snapshot_by_cp[transition.from_checkpoint_ref.artifact_id]
        after = snapshot_by_cp[transition.to_checkpoint_ref.artifact_id]
        delta_results[transition.transition_id] = compile_evidence_delta(
            transition, before, after, object_matches, ledger.versions, ledger.versions,
            before_boundary=task_by_hash[before.task_ref.sha256].time_boundary,
            after_boundary=task_by_hash[after.task_ref.sha256].time_boundary)
    if run_manifest.get("comparator_source_coverage") != "RAW_CASE_RESULT_VERIFIED":
        issues.append(_issue(
            "PDAC21-MIG-005", "COMPARATOR_SOURCE_COVERAGE_PARTIAL", case_id,
            "Raw case_result was not accessible; only adjudications embedded in delivery packets were available."))
    coverage = {
        "source_text_channel": "EXACT_SOURCE_BUNDLE_VERIFIED" if external else "R61_DELIVERY_EMBEDDED_TEXT_HASH_VERIFIED",
        "original_source_bundle_independently_re_read": bool(external),
        "unique_source_versions_in_case": len({version.evidence_version_id for version in all_versions.values()}),
        "source_occurrences_across_checkpoints": sum(source_usage.values()),
        "source_ids": sorted(source_usage),
        "available_time_verified_versions": 0,
        "unavailable_or_unverified_versions": len(all_versions),
        "documented_delivery_supplement_versions": len(supplemented_versions),
        "comparator_source_coverage": run_manifest.get("comparator_source_coverage", "DELIVERY_PACKET_FALLBACK_PARTIAL"),
        "delivery_only_source_ids": sorted(delivery_occurrences),
        "processing_copy_versions": sum(len(values) - 1 for values in fallback_versions_by_source.values()),
        "snapshot_boundary_basis": "R61_PACKET_MEMBERSHIP_NOT_AVAILABLE_AT_VERIFICATION",
        "note": "Embedded delivery text proves its own hash and coordinates, not independent re-reading of the original source bundle or formal time availability. Legacy source hashes and delivery-text hashes are separate coordinate domains. Development snapshots preserve frozen packet membership; they do not certify actual available_at.",
    }
    raw_artifacts = {
        "identity_registry.json": registry,
        "task_action_spaces.json": {
            "format": "pdac-v21-r61-task-action-spaces-1.0.0",
            "case_id": case_id,
            "entries": {checkpoint_id: packet.get("action_space") for checkpoint_id, packet in packet_by_id.items()},
        },
        "checkpoint_adjudication.json": adjudication,
        "development_snapshot_citations.json": {
            "format": "pdac-episode-harness-development-citations-1.0.0",
            "case_id": case_id,
            "clinical_source_versions_changed_by_mask": False,
            "entries": {checkpoint_id: [item.model_dump(mode="json") for item in values]
                        for checkpoint_id, values in citations_by_cp.items()},
        },
        "transition_provenance.json": {
            "format": "pdac-v21-comparator-transition-provenance-1.0.0",
            "case_id": case_id,
            "shared_evaluation_domains": ["curative_pathway_management"],
            "engineering_choice": "A common episode-level curative-pathway domain permits candidate comparison across evolving CP subquestions; it does not assert clinical equivalence or formal comparability.",
            "entries": projection_provenance,
            "transitions": [{
                "transition_id": transition.transition_id,
                "from_checkpoint_id": transition.from_checkpoint_ref.artifact_id,
                "to_checkpoint_id": transition.to_checkpoint_ref.artifact_id,
                "relation_type": transition.relation_type,
                "management_question_group_id": transition.management_question_id,
                "mechanical_status": transition.mechanical_receipt.status,
                "analysis_eligibility": transition.analysis_eligibility,
            } for transition in transitions],
        },
        "evidence_delta_receipts.json": {
            "format": "pdac-v21-candidate-evidence-delta-receipts-1.0.0",
            "case_id": case_id,
            "formal_analysis_eligibility_required_for_candidate_compute": False,
            "entries": [{
                "transition_id": transition_id,
                "clinical": [item.model_dump(mode="json") for item in result.deltas],
                "processing": [item.model_dump(mode="json") for item in result.processing],
                "pending": [item.model_dump(mode="json") for item in result.pending],
                "receipt": result.receipt.model_dump(mode="json"),
            } for transition_id, result in sorted(delta_results.items())],
        },
        "candidate_graph.json": {
            "format": "pdac-v21-r61-raw-candidate-graph-1.0.0",
            "case_id": case_id,
            "research_transition_inference": False,
            "edges": raw_graph,
        },
        "source_lineage.json": {
            "format": "pdac-v21-r61-source-lineage-1.0.0",
            "case_id": case_id,
            "clinical_delta_created": False,
            "entries": source_lineage,
        },
    }
    return ContractExport(
        case_id,
        tuple(tasks),
        tuple(checkpoints),
        tuple(episodes),
        tuple(ledgers),
        tuple(snapshots),
        transitions,
        delta_results,
        citations_by_cp,
        tuple(migrations),
        tuple(issues),
        coverage,
        raw_artifacts,
    )


def load_delivery_case(
    case_dir: Path,
    *,
    created_at: str,
    code_commit: str,
    data_origin: str,
    exact_sources: Iterable[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    manifest_path = case_dir / "manifest.json"
    manifest = _load(manifest_path)
    packets = [_load(path) for path in sorted(case_dir.glob("CP-*.json"))]
    privacy_path = case_dir.parent / "clinician-privacy-receipt.json"
    privacy = _load(privacy_path) if privacy_path.is_file() else None
    privacy_case = next((item for item in (privacy or {}).get("cases", []) if item.get("case_id") == manifest.get("case_id")), None)
    supplement_verified = bool(
        privacy_case
        and privacy.get("status") == "PASS"
        and privacy.get("method") == "DELIVERY_CLINICIAN_NAME_LENGTH_PRESERVING_LITERAL_REPLACEMENT"
        and privacy.get("span_offsets_preserved") is True
        and privacy.get("content_and_manifest_hashes_recomputed") is True
        and privacy_case.get("manifest_sha256") == manifest.get("manifest_sha256")
        and privacy_case.get("span_offsets_preserved_by_equal_length_replacement") is True
    )
    provenance = manifest.get("input_provenance", {})
    raw_case_path = Path(provenance["case_result"]) if provenance.get("case_result") else None
    raw_adjudication = None
    raw_case_receipt = None
    if raw_case_path is not None and raw_case_path.is_file():
        actual_raw_hash = _byte_sha256(raw_case_path)
        declared_raw_hash = provenance.get("case_result_sha256")
        if declared_raw_hash != actual_raw_hash:
            raise MigrationInputError("RAW_CASE_RESULT_HASH_MISMATCH:" + str(manifest.get("case_id")))
        raw_case = _load(raw_case_path)
        if raw_case.get("case_id") != manifest.get("case_id"):
            raise MigrationInputError("RAW_CASE_RESULT_CASE_MISMATCH:" + str(manifest.get("case_id")))
        raw_adjudication = raw_case.get("checkpoint_adjudication")
        if not isinstance(raw_adjudication, dict) or not isinstance(raw_adjudication.get("items"), list):
            raise MigrationInputError("RAW_CASE_ADJUDICATION_REQUIRED:" + str(manifest.get("case_id")))
        raw_case_receipt = {
            "path": str(raw_case_path),
            "byte_sha256": actual_raw_hash,
            "status": "VERIFIED",
        }
    source_bundle_receipt = None
    source_bundle_path = Path(provenance["source_bundle"]) if provenance.get("source_bundle") else None
    if exact_sources is None and source_bundle_path is not None and source_bundle_path.is_file():
        actual_bundle_hash = _byte_sha256(source_bundle_path)
        if provenance.get("source_bundle_sha256") != actual_bundle_hash:
            raise MigrationInputError("SOURCE_BUNDLE_HASH_MISMATCH:" + str(manifest.get("case_id")))
        from scripts.cohort_construction.p2_auto_checkpoint.fhir_io import import_sources
        exact_sources, _ = import_sources(_load(source_bundle_path))
        source_bundle_receipt = {
            "path": str(source_bundle_path),
            "byte_sha256": actual_bundle_hash,
            "status": "VERIFIED",
            "source_count": len(exact_sources),
        }
    run = {
        "case_id": manifest.get("case_id"),
        "material_manifest": manifest,
        "checkpoint_materials": packets,
        "checkpoint_adjudication": raw_adjudication,
        "exact_sources": exact_sources,
        "comparator_source_coverage": "RAW_CASE_RESULT_VERIFIED" if raw_adjudication else "DELIVERY_PACKET_FALLBACK_PARTIAL",
        "created_at": created_at,
        "code_commit": code_commit,
        "data_origin": data_origin,
        "delivery_clinician_name_supplement_verified": supplement_verified,
    }
    inputs = {
        "manifest": {"path": str(manifest_path), "byte_sha256": _byte_sha256(manifest_path)},
        "packets": [{"path": str(path), "byte_sha256": _byte_sha256(path)} for path in sorted(case_dir.glob("CP-*.json"))],
        "clinician_privacy_receipt": {
            "path": str(privacy_path) if privacy_path.is_file() else None,
            "byte_sha256": _byte_sha256(privacy_path) if privacy_path.is_file() else None,
            "delivery_supplement_verified": supplement_verified,
        },
        "input_provenance": provenance,
        "raw_case_result": raw_case_receipt or {
            "path": str(raw_case_path) if raw_case_path else None,
            "byte_sha256": None,
            "status": "NOT_ACCESSIBLE_PACKET_FALLBACK",
        },
        "source_bundle": source_bundle_receipt or {
            "path": str(source_bundle_path) if source_bundle_path else None,
            "byte_sha256": None,
            "status": "EXTERNALLY_SUPPLIED" if exact_sources is not None else "NOT_ACCESSIBLE_PACKET_FALLBACK",
        },
    }
    return run, inputs


def _write_json(path: Path, value: Any) -> None:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(canonical_json(value) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def export_to_new_directory(
    delivery_root: Path,
    output_dir: Path,
    *,
    case_ids: tuple[str, ...],
    policy_versions: dict[str, str],
    created_at: str,
    code_commit: str,
    data_origin: str,
) -> dict[str, Any]:
    if output_dir.exists():
        raise MigrationInputError("OUTPUT_MUST_BE_NEW_DIRECTORY:" + str(output_dir))
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=output_dir.name + ".tmp-", dir=output_dir.parent))
    try:
        os.chmod(temporary, 0o700)
        reports = []
        all_inputs = {}
        for case_id in case_ids:
            run, inputs = load_delivery_case(
                delivery_root / case_id,
                created_at=created_at,
                code_commit=code_commit,
                data_origin=data_origin,
            )
            result = adapt_frozen_run(run, run.get("exact_sources"), policy_versions)
            case_audit = build_r61_case_audit(run, result)
            all_inputs[case_id] = inputs
            case_dir = temporary / case_id
            groups = {
                "tasks": result.tasks,
                "checkpoints": result.checkpoints,
                "episodes": result.episodes,
                "ledgers": result.ledgers,
                "snapshots": result.snapshots,
                "transitions": result.transitions,
                "evidence_deltas": [
                    delta
                    for delta_result in result.delta_results.values()
                    for delta in (*delta_result.deltas, *delta_result.processing, *delta_result.pending)
                ],
                "migrations": result.migrations,
            }
            for group, models in groups.items():
                for model in models:
                    path = case_dir / group / (model.object_id + ".json")
                    serialized = (canonical_json(model.model_dump(mode="json")) + "\n").encode("utf-8")
                    if path.exists():
                        if path.read_bytes() != serialized:
                            raise MigrationInputError("DUPLICATE_OBJECT_ID_WITH_DIFFERENT_CONTENT:" + model.object_id)
                        continue
                    _write_json(path, model)
            for name, value in result.raw_artifacts.items():
                _write_json(case_dir / "researcher_only" / name, value)
            case_report = {
                "case_id": case_id,
                "status": "ADAPTED_REVIEW_REQUIRED",
                "old_checkpoint_count": len(run["checkpoint_materials"]),
                "new_checkpoint_count": len(result.checkpoints),
                "checkpoint_identity_conserved": [item["checkpoint_id"] for item in run["checkpoint_materials"]] == [item.checkpoint_id for item in result.checkpoints],
                "task_count": len(result.tasks),
                "episode_count": len(result.episodes),
                "ledger_binding_count": len(result.ledgers),
                "unique_ledger_count": len({item.content_sha256 for item in result.ledgers}),
                "snapshot_count": len(result.snapshots),
                "candidate_transition_count": len(result.transitions),
                "eligible_transition_count": sum(item.analysis_eligibility == "ELIGIBLE" for item in result.transitions),
                "migration_record_count": len(result.migrations),
                "issue_counts": dict(Counter(item["code"] for item in result.issues)),
                "source_coverage": result.source_coverage,
                "doctor_release": False,
                "clinical_reference_created": False,
                "replayable_checkpoint_count": case_audit["development_replay"]["replayable_checkpoint_count"],
                "mechanically_replayable_transition_count": case_audit["development_replay"]["mechanically_replayable_transition_count"],
                "development_replay_status": case_audit["development_replay"]["status"],
                "formal_research_status": case_audit["formal_research"]["status"],
                "candidate_delta_counts": {
                    key: case_audit["candidate_evidence_delta"][key]
                    for key in ("clinical_count", "processing_count", "pending_count")
                },
                "r61_checkpoint_identity_conserved": case_audit["r61_diff"]["checkpoints"]["identity_conserved"],
                "case_audit_file": "case_audit.json",
            }
            _write_json(case_dir / "case_audit.json", case_audit)
            _write_json(case_dir / "migration_report.json", case_report)
            reports.append(case_report)
        assembly_path = delivery_root / "assembly-receipt.json"
        assembly = _load(assembly_path) if assembly_path.is_file() else None
        if assembly is not None and assembly.get("doctor_release") is not False:
            raise MigrationInputError("ASSEMBLY_DOCTOR_RELEASE_BOUNDARY_MISSING")
        report = {
            "format": EXPORT_FORMAT,
            "status": "ADAPTED_REVIEW_REQUIRED",
            "created_at": created_at,
            "code_commit": code_commit,
            "data_origin": data_origin,
            "policy_versions": policy_versions,
            "input": {
                "delivery_root": str(delivery_root),
                "assembly_receipt_byte_sha256": _byte_sha256(assembly_path) if assembly_path.is_file() else None,
                "assembly_candidate_checkpoints": assembly.get("candidate_checkpoints") if assembly else None,
                "assembly_primary_evaluation_checkpoints": assembly.get("primary_evaluation_checkpoints") if assembly else None,
                "cases": all_inputs,
            },
            "totals": {
                "cases": len(reports),
                "old_checkpoints": sum(item["old_checkpoint_count"] for item in reports),
                "new_checkpoints": sum(item["new_checkpoint_count"] for item in reports),
                "candidate_transitions": sum(item["candidate_transition_count"] for item in reports),
                "eligible_transitions": sum(item["eligible_transition_count"] for item in reports),
                "replayable_checkpoints": sum(item["replayable_checkpoint_count"] for item in reports),
                "mechanically_replayable_transitions": sum(item["mechanically_replayable_transition_count"] for item in reports),
                "candidate_clinical_delta_entries": sum(item["candidate_delta_counts"]["clinical_count"] for item in reports),
                "candidate_processing_delta_entries": sum(item["candidate_delta_counts"]["processing_count"] for item in reports),
                "candidate_pending_delta_entries": sum(item["candidate_delta_counts"]["pending_count"] for item in reports),
                "doctor_release_count": 0,
                "clinical_reference_count": 0,
            },
            "cases": reports,
            "old_outputs_modified": False,
            "new_model_inference_performed": False,
            "formal_clinical_or_statistical_freeze_created": False,
            "remaining_external_dependencies": [
                "Independent verification of original source bundle and exact available_at for each evidence version.",
                "Independent Episode, Checkpoint, comparability and permitted-material review.",
                "Frozen clinical task definitions, action dictionaries and statistical policies.",
            ],
        }
        _write_json(temporary / "migration_report.json", report)
        artifacts = []
        for path in sorted(temporary.rglob("*.json")):
            if path.name == "artifact_manifest.json":
                continue
            artifacts.append({
                "path": str(path.relative_to(temporary)),
                "byte_sha256": _byte_sha256(path),
                "bytes": path.stat().st_size,
            })
        _write_json(temporary / "artifact_manifest.json", {
            "format": EXPORT_FORMAT + "-artifact-manifest",
            "hash_domain": "BYTE_SHA256",
            "self_included": False,
            "artifacts": artifacts,
        })
        temporary.rename(output_dir)
        return report
    except Exception:
        shutil.rmtree(temporary)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only r61 candidate delivery to PDAC v2.1 candidate contracts; never creates a doctor release.")
    parser.add_argument("--delivery-root", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--case-id", action="append", dest="case_ids")
    parser.add_argument("--policy-versions", type=Path)
    parser.add_argument("--created-at", default=datetime.now(UTC).isoformat())
    parser.add_argument("--code-commit", default="WORKTREE_UNCOMMITTED")
    parser.add_argument("--data-origin", choices=[item.value for item in DataOrigin], default=DataOrigin.REAL_CLINICAL.value)
    args = parser.parse_args(argv)
    try:
        policies = _load(args.policy_versions) if args.policy_versions else {
            "allowed_source_policy_version": "DRAFT-r61-candidate-source-1",
            "visibility_policy_version": "DRAFT-r61-no-proxy-available-1",
            "migration_rule_version": "r61-to-v2.1-candidate-1.0.0",
            "identity_registry_version": "r61-proposed-source-identity-1.0.0",
        }
        assembly = _load(args.delivery_root / "assembly-receipt.json")
        available = [item["case_id"] for item in assembly.get("cases", [])]
        selected = tuple(args.case_ids or available)
        if not selected or len(set(selected)) != len(selected) or not set(selected).issubset(available):
            raise MigrationInputError("CASE_SELECTION_NOT_IN_ASSEMBLY_RECEIPT")
        report = export_to_new_directory(
            args.delivery_root,
            args.output_dir,
            case_ids=selected,
            policy_versions=policies,
            created_at=args.created_at,
            code_commit=args.code_commit,
            data_origin=args.data_origin,
        )
    except (MigrationInputError, ContractValidationError, EvidenceLedgerError, OSError, KeyError, TypeError, ValueError) as exc:
        print(json.dumps({"status": "FAILED", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps({"status": report["status"], "output_dir": str(args.output_dir), "totals": report["totals"]}, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
