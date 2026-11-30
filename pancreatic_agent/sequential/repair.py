from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from typing import Any, Literal

from pancreatic_agent.contracts.pdac_v21.common import ActorType, ArtifactRef, Producer
from pancreatic_agent.contracts.pdac_v21.environment import ReleasePackage
from pancreatic_agent.contracts.pdac_v21.experiments import (
    FeedbackClaim,
    LocalRepairAttempt,
    VerificationRecord,
)
from pancreatic_agent.contracts.pdac_v21.memory_decision import (
    MemoryUpdate,
    PatientMemorySnapshot,
)

from .contracts import (
    ContractValidationError,
    canonical_sha256,
    parse_json_bytes,
    seal,
    validate_object,
    verify_sealed,
)
from .critic import require_supported_verification
from .replay import object_ref


class RepairError(PermissionError):
    pass


_COMPONENTS = {"evidence": "E", "beliefs": "B", "uncertainties": "U"}
_ID_FIELDS = {"model_evidence_id", "belief_id", "uncertainty_id"}
_METADATA_FIELDS = {
    "schema_version", "protocol_version", "object_id", "revision_id", "parent_revision_id",
    "created_at", "producer", "input_bindings", "content_sha256", "raw_output_ref", "update_log",
}


@dataclass(frozen=True)
class RepairPatchResult:
    repaired: PatientMemorySnapshot
    unchanged_content_sha256: str


@dataclass(frozen=True)
class IndependentRepairEvaluation:
    evaluation_ref: ArtifactRef
    evaluator_actor_id: str
    evaluator_actor_type: ActorType
    defect_corrected: bool
    acceptable_plan_preserved: bool | None
    plan_reference_ref: ArtifactRef | None


@dataclass(frozen=True)
class RepairOutcome:
    status: Literal[
        "FULL_SUCCESS", "TECHNICAL_ONLY", "FAILED_DEFECT_NOT_CORRECTED",
        "CORRECT_PLAN_DISRUPTED", "TECHNICAL_FAILURE",
    ]
    clinical_success_claim_permitted: bool


def _pointer_tokens(path: str) -> tuple[str, str, str]:
    if not path.startswith("/"):
        raise RepairError("REPAIR_PATH_MUST_BE_JSON_POINTER")
    tokens = tuple(token.replace("~1", "/").replace("~0", "~") for token in path[1:].split("/"))
    if len(tokens) != 3 or tokens[0] not in _COMPONENTS or not tokens[1].isdigit():
        raise RepairError("REPAIR_ONLY_EBU_OBJECT_LEAF_FIELDS_ALLOWED")
    if tokens[2] in _ID_FIELDS:
        raise RepairError("REPAIR_CANNOT_CHANGE_STABLE_OBJECT_IDENTITY")
    return tokens


def _replace_existing(document: dict[str, Any], path: str, value: Any) -> None:
    root, index, field = _pointer_tokens(path)
    position = int(index)
    try:
        target = document[root][position]
    except (IndexError, KeyError, TypeError) as exc:
        raise RepairError("REPAIR_TARGET_OBJECT_DOES_NOT_EXIST") from exc
    if not isinstance(target, dict) or field not in target:
        raise RepairError("REPAIR_ONLY_REPLACE_EXISTING_FIELD")
    target[field] = value


def _unchanged_projection(memory: PatientMemorySnapshot, paths: tuple[str, ...]) -> dict[str, Any]:
    value = memory.model_dump(mode="json", exclude_none=False)
    projected = {key: copy.deepcopy(item) for key, item in value.items() if key not in _METADATA_FIELDS}
    for path in paths:
        root, index, field = _pointer_tokens(path)
        try:
            del projected[root][int(index)][field]
        except (IndexError, KeyError) as exc:
            raise RepairError("REPAIR_UNCHANGED_PROJECTION_TARGET_MISSING") from exc
    return projected


def unchanged_repair_hash(memory: PatientMemorySnapshot, paths: tuple[str, ...]) -> str:
    return canonical_sha256(_unchanged_projection(memory, paths))


def _validate_citations_and_references(memory: PatientMemorySnapshot, release: ReleasePackage,
                                       previous: PatientMemorySnapshot | None = None) -> None:
    citations = {item.citation_id: item.exact_quote for item in release.permitted_citations}
    evidence_ids = {item.model_evidence_id for item in memory.evidence}
    if len(evidence_ids) != len(memory.evidence):
        raise RepairError("REPAIRED_EVIDENCE_ID_NOT_UNIQUE")
    historical = set(previous.evidence) if previous else set()
    for evidence in memory.evidence:
        if evidence in historical:
            continue
        source = citations.get(evidence.permitted_citation_id)
        if source is None or not evidence.exact_quote or evidence.exact_quote not in source:
            raise RepairError("REPAIRED_CITATION_NOT_EXACT_PERMITTED_QUOTE")
    for item in (*memory.beliefs, *memory.uncertainties):
        if not set(item.support_evidence_ids).issubset(evidence_ids):
            raise RepairError("REPAIRED_EBU_SUPPORT_REFERENCE_UNKNOWN")
    for belief in memory.beliefs:
        if not set(belief.conflict_evidence_ids).issubset(evidence_ids):
            raise RepairError("REPAIRED_BELIEF_CONFLICT_REFERENCE_UNKNOWN")


def apply_local_repair(
    original: PatientMemorySnapshot,
    release: ReleasePackage,
    claim: FeedbackClaim,
    verification: VerificationRecord,
    *,
    allowed_field_paths: tuple[str, ...],
    patch: tuple[tuple[str, str], ...],
    permitted_verifier_refs: tuple[ArtifactRef, ...],
    require_blinded_verifier: bool,
    producer: Producer,
    created_at: str,
    previous: PatientMemorySnapshot | None = None,
) -> RepairPatchResult:
    verify_sealed(original)
    verify_sealed(release)
    if previous is not None and original.previous_memory_ref != object_ref(previous):
        raise RepairError("REPAIR_PREVIOUS_MEMORY_BINDING_MISMATCH")
    if producer.actor_type != ActorType.PROGRAM:
        raise RepairError("DETERMINISTIC_REPAIR_PRODUCER_MUST_BE_PROGRAM")
    require_supported_verification(
        claim, verification,
        permitted_verifier_refs=permitted_verifier_refs,
        require_blinded_verifier=require_blinded_verifier,
    )
    if original.patient_id != claim.patient_id or original.patient_id != release.patient_id:
        raise RepairError("REPAIR_PATIENT_MISMATCH")
    if original.checkpoint_ref != release.checkpoint_ref or original.input_packet_hash != release.packet_ref.sha256:
        raise RepairError("REPAIR_FIXED_INPUT_OR_CHECKPOINT_MISMATCH")
    if len(allowed_field_paths) != len(set(allowed_field_paths)) or not allowed_field_paths:
        raise RepairError("REPAIR_ALLOWLIST_EMPTY_OR_DUPLICATED")
    for path in allowed_field_paths:
        _pointer_tokens(path)
    paths = tuple(path for path, _ in patch)
    if not paths or len(paths) != len(set(paths)) or not set(paths).issubset(allowed_field_paths):
        raise RepairError("REPAIR_PATCH_OUTSIDE_ALLOWLIST_OR_DUPLICATED")
    if claim.field_path not in paths:
        raise RepairError("REPAIR_DOES_NOT_TARGET_VERIFIED_DEFECT")
    value = original.model_dump(mode="json", exclude_none=False)
    for path, serialized in patch:
        try:
            replacement = parse_json_bytes(serialized.encode("utf-8"))
        except (ContractValidationError, UnicodeEncodeError) as exc:
            raise RepairError("REPAIR_PATCH_VALUE_NOT_STRICT_JSON") from exc
        _replace_existing(value, path, replacement)
    revision_id = "REPAIR-" + canonical_sha256({
        "original": original.content_sha256,
        "release": release.content_sha256,
        "verification": verification.content_sha256,
        "patch": patch,
    })[:24]
    repair_logs = []
    for path, _ in patch:
        root, index, field = _pointer_tokens(path)
        original_object = value[root][int(index)]
        id_field = next(field_name for field_name in _ID_FIELDS if field_name in original_object)
        repair_logs.append(MemoryUpdate(
            update_id="REPAIR-LOG-" + canonical_sha256((path, revision_id))[:24],
            component=_COMPONENTS[root],
            previous_object_id=original_object[id_field],
            current_object_id=original_object[id_field],
            update_type="MODIFIED",
            basis_citation_ids=(),
            reason="独立核验 " + verification.object_id + " 支持局部修复字段 " + field,
        ).model_dump(mode="json"))
    repaired = seal(validate_object(PatientMemorySnapshot, {
        **value,
        "revision_id": revision_id,
        "parent_revision_id": original.revision_id,
        "created_at": created_at,
        "producer": producer.model_dump(mode="json"),
        "input_bindings": [],
        "content_sha256": None,
        "update_log": [*value["update_log"], *repair_logs],
    }, external=True))
    _validate_citations_and_references(repaired, release, previous)
    original_unchanged = _unchanged_projection(original, paths)
    repaired_unchanged = _unchanged_projection(repaired, paths)
    if original_unchanged != repaired_unchanged:
        raise RepairError("REPAIR_CHANGED_NON_TARGET_CLINICAL_CONTENT")
    return RepairPatchResult(repaired, canonical_sha256(original_unchanged))


def evaluate_local_repair(
    attempt: LocalRepairAttempt,
    original: PatientMemorySnapshot,
    release: ReleasePackage,
    claim: FeedbackClaim,
    verification: VerificationRecord,
    *,
    permitted_verifier_refs: tuple[ArtifactRef, ...],
    require_blinded_verifier: bool,
    evaluation: IndependentRepairEvaluation | None,
    previous: PatientMemorySnapshot | None = None,
) -> RepairOutcome:
    verify_sealed(attempt)
    if attempt.original_output_ref != object_ref(original) or attempt.fixed_input_ref != object_ref(release):
        raise RepairError("REPAIR_ORIGINAL_OR_FIXED_INPUT_BINDING_MISMATCH")
    if attempt.verification_ref != object_ref(verification):
        raise RepairError("REPAIR_VERIFICATION_BINDING_MISMATCH")
    expected = apply_local_repair(
        original, release, claim, verification,
        allowed_field_paths=attempt.allowed_field_paths,
        patch=attempt.patch,
        permitted_verifier_refs=permitted_verifier_refs,
        require_blinded_verifier=require_blinded_verifier,
        producer=attempt.producer,
        created_at=attempt.created_at, previous=previous,
    )
    if attempt.unchanged_content_sha256 != expected.unchanged_content_sha256:
        raise RepairError("REPAIR_UNCHANGED_CONTENT_HASH_MISMATCH")
    if attempt.repaired_output_ref is None:
        if (evaluation is not None or attempt.independent_evaluation_ref is not None
                or attempt.defect_corrected is not None or attempt.acceptable_plan_preserved is not None):
            raise RepairError("FAILED_REPAIR_CANNOT_CONTAIN_SUCCESS_EVALUATION")
        return RepairOutcome("TECHNICAL_FAILURE", False)
    if attempt.repaired_output_ref != object_ref(expected.repaired):
        raise RepairError("REPAIRED_OUTPUT_BINDING_OR_CONTENT_MISMATCH")
    if evaluation is None:
        if (attempt.independent_evaluation_ref is not None or attempt.defect_corrected is not None
                or attempt.acceptable_plan_preserved is not None):
            raise RepairError("UNEVALUATED_REPAIR_CANNOT_CLAIM_CLINICAL_SUCCESS")
        return RepairOutcome("TECHNICAL_ONLY", False)
    if evaluation.evaluator_actor_type not in {ActorType.PROGRAM, ActorType.INDEPENDENT_HUMAN}:
        raise RepairError("REPAIR_EVALUATOR_NOT_INDEPENDENT")
    if evaluation.evaluator_actor_id == claim.producer.actor_id:
        raise RepairError("LEARNING_CRITIC_CANNOT_EVALUATE_OWN_REPAIR")
    if evaluation.acceptable_plan_preserved is not None and evaluation.plan_reference_ref is None:
        raise RepairError("PLAN_PRESERVATION_REQUIRES_INDEPENDENT_CLINICAL_REFERENCE")
    if attempt.independent_evaluation_ref != evaluation.evaluation_ref:
        raise RepairError("REPAIR_INDEPENDENT_EVALUATION_BINDING_MISMATCH")
    if (attempt.defect_corrected != evaluation.defect_corrected
            or attempt.acceptable_plan_preserved != evaluation.acceptable_plan_preserved):
        raise RepairError("REPAIR_EVALUATION_FIELDS_MISMATCH")
    if not evaluation.defect_corrected:
        return RepairOutcome("FAILED_DEFECT_NOT_CORRECTED", False)
    if evaluation.acceptable_plan_preserved is False:
        return RepairOutcome("CORRECT_PLAN_DISRUPTED", False)
    if evaluation.acceptable_plan_preserved is None:
        return RepairOutcome("TECHNICAL_ONLY", False)
    return RepairOutcome("FULL_SUCCESS", True)


def patch_json_value(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise RepairError("REPAIR_PATCH_VALUE_NOT_JSON_SERIALIZABLE") from exc
