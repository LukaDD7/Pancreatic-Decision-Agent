from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef, InvocationContext
from pancreatic_agent.contracts.pdac_v21.environment import ReleasePackage
from pancreatic_agent.contracts.pdac_v21.experiments import (
    DatasetAssignment,
    ExposureEvent,
    ResearchRunManifest,
    RunReceipt,
)

from .contracts import canonical_sha256, verify_sealed
from .model_gateway import expected_cache_namespace
from .persistence import AccessContext, ArtifactRepository, RunRepository


class IsolationError(PermissionError):
    pass


ReaderRole = Literal[
    "MEMORY_DECISION",
    "LEARNING_CRITIC",
    "INDEPENDENT_VERIFIER",
    "EVALUATION_CRITIC",
    "RSI_MODIFIER",
    "ACCEPTANCE_SERVICE",
    "INDEPENDENT_EVALUATOR",
    "COORDINATOR",
]


@dataclass(frozen=True)
class ReaderGrant:
    reader_id: str
    role: ReaderRole
    patient_id: str
    context: InvocationContext
    permitted_refs: tuple[ArtifactRef, ...]
    run_directory: Path

    def __post_init__(self):
        if self.context.patient_id != self.patient_id or self.context.run_id == "":
            raise IsolationError("READER_CONTEXT_PATIENT_OR_RUN_MISMATCH")
        if expected_cache_namespace(self.context) != self.context.cache_namespace:
            raise IsolationError("READER_CACHE_NAMESPACE_MISMATCH")
        if len(set(self.permitted_refs)) != len(self.permitted_refs):
            raise IsolationError("DUPLICATE_READER_ARTIFACT_PERMISSION")


class PatientIsolation:
    def __init__(self, assignments=(), exposures=()):
        self.assignments: dict[str, DatasetAssignment] = {}
        self.exposures: list[ExposureEvent] = []
        for assignment in assignments:
            self.register_assignment(assignment)
        for exposure in exposures:
            self.record_exposure(exposure)

    def register_assignment(self, assignment: DatasetAssignment) -> None:
        verify_sealed(assignment)
        if assignment.dataset != "D_cal" and assignment.calibration_role is not None:
            raise IsolationError("CALIBRATION_ROLE_OUTSIDE_D_CAL")
        if assignment.dataset == "D_cal" and assignment.calibration_role is None:
            raise IsolationError("D_CAL_REQUIRES_PATIENT_LEVEL_ROLE")
        previous = self.assignments.get(assignment.patient_id)
        if previous is not None and previous != assignment:
            raise IsolationError("PATIENT_DATASET_REASSIGNMENT_FORBIDDEN")
        self.assignments[assignment.patient_id] = assignment

    def record_exposure(self, exposure: ExposureEvent) -> None:
        if exposure.patient_id not in self.assignments:
            raise IsolationError("EXPOSURE_PATIENT_NOT_ASSIGNED")
        development_types = {"FIXED_TEN", "HARNESS_REVISION", "STRATEGY_DEVELOPMENT",
                             "EVALUATOR_DEVELOPMENT", "REFERENCE_ACCESS"}
        if exposure.exposure_type in development_types and not exposure.independent_eligibility_invalidated:
            raise IsolationError("DEVELOPMENT_EXPOSURE_MUST_INVALIDATE_INDEPENDENT_ELIGIBILITY")
        if exposure.exposure_id in {item.exposure_id for item in self.exposures}:
            previous = next(item for item in self.exposures if item.exposure_id == exposure.exposure_id)
            if previous != exposure:
                raise IsolationError("EXPOSURE_ID_REUSED_WITH_DIFFERENT_CONTENT")
            return
        self.exposures.append(exposure)

    def assert_independent_eligibility(self, patient_id: str) -> None:
        if any(item.patient_id == patient_id and item.independent_eligibility_invalidated
               for item in self.exposures):
            raise IsolationError("PATIENT_INDEPENDENCE_INVALIDATED_BY_EXPOSURE")

    def authorize_grant(self, grant: ReaderGrant) -> None:
        assignment = self.assignments.get(grant.patient_id)
        if assignment is None or assignment.dataset != grant.context.purpose:
            raise IsolationError("PATIENT_PURPOSE_NOT_ASSIGNED")
        allowed = {
            "MEMORY_DECISION": {"D_evo", "D_cal", "D_accept", "D_transfer", "D_locked", "D_external"},
            "LEARNING_CRITIC": {"D_evo"},
            "INDEPENDENT_VERIFIER": {"D_evo", "D_cal", "D_accept"},
            "EVALUATION_CRITIC": {"D_cal", "D_transfer", "D_locked", "D_external"},
            "RSI_MODIFIER": {"D_evo"},
            "ACCEPTANCE_SERVICE": {"D_accept"},
            "INDEPENDENT_EVALUATOR": {"D_transfer", "D_locked", "D_external"},
            "COORDINATOR": {"D_evo", "D_cal", "D_accept", "D_transfer", "D_locked", "D_external"},
        }
        if grant.context.purpose not in allowed[grant.role]:
            raise IsolationError("READER_ROLE_DATASET_FORBIDDEN")
        if grant.role in {"INDEPENDENT_EVALUATOR", "EVALUATION_CRITIC"}:
            self.assert_independent_eligibility(grant.patient_id)
        if ".." in grant.run_directory.parts:
            raise IsolationError("RUN_DIRECTORY_TRAVERSAL_FORBIDDEN")

    def access_context(self, grant: ReaderGrant) -> AccessContext:
        self.authorize_grant(grant)
        return AccessContext(
            grant.patient_id,
            grant.context.purpose,
            frozenset(ref.artifact_id for ref in grant.permitted_refs),
            run_id=grant.context.run_id,
        )

    def read(self, grant: ReaderGrant, ref: ArtifactRef,
             artifacts: ArtifactRepository, ledger: RunRepository) -> bytes:
        self.authorize_grant(grant)
        if ref not in grant.permitted_refs:
            raise IsolationError("EXACT_ARTIFACT_REVISION_NOT_PERMITTED")
        return artifacts.read(ref, self.access_context(grant), ledger)

    def validate_derived_binding(self, patient_id: str, purpose: str,
                                 parent_patient_ids: tuple[str, ...],
                                 parent_purposes: tuple[str, ...]) -> None:
        assignment = self.assignments.get(patient_id)
        if assignment is None or assignment.dataset != purpose:
            raise IsolationError("DERIVED_OBJECT_PATIENT_PURPOSE_NOT_ASSIGNED")
        if any(item != patient_id for item in parent_patient_ids) or any(item != purpose for item in parent_purposes):
            raise IsolationError("DERIVED_OBJECT_MUST_INHERIT_PATIENT_AND_PURPOSE")


def validate_run_manifest(
    manifest: ResearchRunManifest,
    isolation: PatientIsolation,
    *,
    releases: tuple[ReleasePackage, ...] = (),
) -> None:
    verify_sealed(manifest)
    if len(set(manifest.patient_ids)) != len(manifest.patient_ids):
        raise IsolationError("DUPLICATE_PLANNED_PATIENT")
    patients = set(manifest.patient_ids)
    if not patients:
        raise IsolationError("PLANNED_PATIENT_DENOMINATOR_EMPTY")
    for patient_id in patients:
        assignment = isolation.assignments.get(patient_id)
        if assignment is None or assignment.dataset not in manifest.purposes:
            raise IsolationError("PLANNED_PATIENT_PURPOSE_NOT_ASSIGNED")
    rows = list(manifest.planned_matrix)
    if len(set(rows)) != len(rows):
        raise IsolationError("DUPLICATE_PLANNED_RUN_MATRIX_ROW")
    if {row[0] for row in rows} != patients:
        raise IsolationError("PLANNED_MATRIX_PATIENT_DENOMINATOR_MISMATCH")
    checkpoint_ids = {ref.artifact_id for ref in manifest.checkpoint_refs}
    if any(row[1] not in checkpoint_ids for row in rows):
        raise IsolationError("PLANNED_MATRIX_UNKNOWN_CHECKPOINT")
    repetitions: dict[tuple[str, str, str], set[int]] = {}
    for patient_id, checkpoint_id, condition, repetition in rows:
        repetitions.setdefault((patient_id, checkpoint_id, condition), set()).add(repetition)
    expected = set(range(manifest.independent_repetitions))
    if any(value != expected for value in repetitions.values()):
        raise IsolationError("PLANNED_INDEPENDENT_REPETITIONS_INCOMPLETE")
    by_release = {ref.artifact_id: ref for ref in manifest.release_refs}
    if len(by_release) != len(manifest.release_refs):
        raise IsolationError("DUPLICATE_PLANNED_RELEASE_ARTIFACT")
    for release in releases:
        verify_sealed(release)
        ref = by_release.get(release.object_id)
        if ref is None or ref.sha256 != release.content_sha256 or ref.revision_id != release.revision_id:
            raise IsolationError("PLANNED_RELEASE_BINDING_MISMATCH")
        if release.patient_id not in patients:
            raise IsolationError("PLANNED_RELEASE_PATIENT_OUTSIDE_DENOMINATOR")
        if release.patient_id not in isolation.assignments:
            raise IsolationError("PLANNED_RELEASE_UNASSIGNED_PATIENT")


def validate_run_receipt(
    receipt: RunReceipt,
    manifest: ResearchRunManifest,
    matrix_row: tuple[str, str, str, int],
    context: InvocationContext,
) -> None:
    verify_sealed(receipt)
    verify_sealed(manifest)
    if receipt.planned_run_id != manifest.run_id or matrix_row not in manifest.planned_matrix:
        raise IsolationError("RECEIPT_NOT_IN_PLANNED_RUN_DENOMINATOR")
    patient_id, _, condition, repetition = matrix_row
    if (context.patient_id, context.condition, context.repetition) != (patient_id, condition, repetition):
        raise IsolationError("RECEIPT_MATRIX_CONTEXT_MISMATCH")
    if receipt.cache_namespace != expected_cache_namespace(context):
        raise IsolationError("RECEIPT_CACHE_NAMESPACE_MISMATCH")
    if receipt.run_status == "NOT_RUN" and any((receipt.final_output_sha256, receipt.parsed_output_ref)):
        raise IsolationError("NOT_RUN_RECEIPT_CANNOT_CONTAIN_FINAL_OUTPUT")
    if receipt.run_status != "COMPLETED" and receipt.final_output_sha256 is not None:
        raise IsolationError("FAILED_RUN_CANNOT_CONTAIN_FINAL_OUTPUT")
    if receipt.run_status == "EXTERNAL_OUTCOME_UNKNOWN" and receipt.usage.status != "UNKNOWN":
        raise IsolationError("UNKNOWN_OUTCOME_USAGE_MUST_REMAIN_UNKNOWN")
    if receipt.no_model_replay and receipt.cache_hit:
        raise IsolationError("NO_MODEL_REPLAY_CANNOT_CLAIM_MODEL_CACHE_HIT")
    if receipt.run_status == "COMPLETED" and receipt.final_output_sha256 is None:
        raise IsolationError("COMPLETED_RUN_REQUIRES_FINAL_OUTPUT_HASH")


def isolated_run_directory(root: str | Path, context: InvocationContext) -> Path:
    digest = canonical_sha256({
        "patient": context.patient_id,
        "purpose": context.purpose,
        "condition": context.condition,
        "repetition": context.repetition,
        "run": context.run_id,
    })
    path = Path(root) / context.patient_id / context.purpose / context.condition / str(context.repetition) / digest
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path
