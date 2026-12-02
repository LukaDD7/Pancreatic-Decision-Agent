from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from pancreatic_agent.contracts.pdac_v21.common import (
    ArtifactRef,
    InputBinding,
    Producer,
    ValidationIssue,
    ValidationReceipt,
)
from pancreatic_agent.contracts.pdac_v21.memory_decision import (
    ActionInstance,
    CommitmentReview,
    ConditionCommitment,
    DecisionPlan,
    PatientMemorySnapshot,
)

from .contracts import canonical_json, canonical_sha256, seal, validate_object, verify_sealed
from .replay import ReplayBundle, formal_release_binding, object_ref

COMMITMENT_CANDIDATE_FIELDS = (
    "commitment_id", "depends_on_evidence_ids", "depends_on_uncertainty_ids",
    "constrained_next_step", "original_expression", "predicates", "predicate_combination",
    "on_satisfied", "on_not_satisfied", "on_undetermined", "supersedes_commitment_ref",
    "revision_reason",
)


def commitment_candidate_schema(*, typed=False) -> dict[str, Any]:
    """Expose the same commitment fields/enums that build_decision validates."""
    schema = ConditionCommitment.model_json_schema()
    fields = (*COMMITMENT_CANDIDATE_FIELDS, 'depends_on_belief_ids', 'meaning') if typed else COMMITMENT_CANDIDATE_FIELDS
    return {
        "type": "object", "additionalProperties": False,
        "properties": {key: schema["properties"][key] for key in fields},
        "required": [key for key in schema["required"] if key in fields],
        "$defs": {key: value for key, value in schema.get("$defs", {}).items() if typed or key != 'CommitmentMeaning'},
    }


class DecisionValidationError(ValueError):
    pass


@dataclass(frozen=True)
class DecisionResult:
    plan: DecisionPlan
    commitments: tuple[ConditionCommitment, ...]
    completeness_receipt: ValidationReceipt


def _same_commitment(left: ConditionCommitment, right: ConditionCommitment) -> bool:
    fields = (
        "depends_on_evidence_ids", "depends_on_uncertainty_ids", "constrained_next_step",
        "original_expression", "predicates", "predicate_combination", "on_satisfied",
        "on_not_satisfied", "on_undetermined", 'depends_on_belief_ids', 'meaning',
    )
    return all(getattr(left, field) == getattr(right, field) for field in fields)


def plan_completeness_receipt(
    plan: DecisionPlan,
    commitments: tuple[ConditionCommitment, ...],
) -> ValidationReceipt:
    codes: list[str] = []
    if plan.mode == "HOLD_FOR_EVIDENCE":
        if not plan.unresolved_issue_refs:
            codes.append("HOLD_BLOCKING_UNCERTAINTY_NOT_IDENTIFIED")
        if not plan.actions:
            codes.append("HOLD_EVIDENCE_ACTION_NOT_IDENTIFIED")
        if not commitments:
            codes.append("HOLD_CONDITIONAL_FOLLOW_UP_NOT_IDENTIFIED")
    if plan.mode == "REDIRECT":
        if plan.alternative_pathway is None:
            codes.append("REDIRECT_ALTERNATIVE_PATHWAY_MISSING")
        if plan.reassessment_plan is None:
            codes.append("REDIRECT_REASSESSMENT_MISSING")
    issues = tuple(ValidationIssue(
        issue_id="PDAC21-PLAN-COMPLETENESS",
        code=code,
        object_ref=plan.object_id,
        field_path=None,
        source_refs=(),
        first_observed_stage="decision",
        blocks=("CLINICAL_PLAN_SUFFICIENCY",),
        retryable=False,
        allowed_repair_scope="MODEL_OUTPUT_ONLY",
    ) for code in codes)
    return ValidationReceipt(
        status="PASS" if not issues else "REVIEW_REQUIRED",
        issues=issues,
        input_sha256=plan.input_packet_hash,
        output_sha256=plan.content_sha256,
    )


def build_decision(
    replay: ReplayBundle,
    memory: PatientMemorySnapshot,
    candidate: dict[str, Any],
    *,
    raw_output_ref: ArtifactRef,
    producer: Producer,
    created_at: str,
    visible_memory_ids: frozenset[str] | None = None,
    visible_commitment_ids: frozenset[str] | None = None,
    bind_commitment: Callable[[ConditionCommitment], tuple[InputBinding, ...]] | None = None,
    belief_revisions: dict[str, ArtifactRef] | None = None,
) -> DecisionResult:
    previous = replay.previous_decision
    allowed_candidate_fields = {
        "mode", "plan_state", "actions", "proposed_next_step", "unresolved_issue_refs",
        "supporting_evidence_refs", "commitments", "alternative_pathway", "reassessment_plan",
    }
    typed = belief_revisions is not None
    if typed:
        allowed_candidate_fields.update({'supporting_belief_ids', 'commitment_reviews'})
    if not set(candidate).issubset(allowed_candidate_fields):
        raise DecisionValidationError("DECISION_CANDIDATE_CONTAINS_UNKNOWN_FIELD")
    verify_sealed(memory)
    release_bindings = []
    if replay.release.purpose == "MODEL_FORMAL":
        binding = formal_release_binding(replay.release)
        if binding not in memory.input_bindings:
            raise DecisionValidationError("FORMAL_MEMORY_RELEASE_BINDING_REQUIRED")
        release_bindings.append(binding.model_dump(mode="json"))
    if (memory.patient_id != replay.replay.patient_id or memory.run_id != replay.replay.run_id
            or memory.checkpoint_ref != replay.replay.checkpoint_ref
            or memory.input_packet_hash != replay.release.packet_ref.sha256):
        raise DecisionValidationError("DECISION_MEMORY_BINDING_MISMATCH")
    memory_ref = object_ref(memory)
    evidence_ids = {item.model_evidence_id for item in memory.evidence}
    uncertainty_ids = {item.uncertainty_id for item in memory.uncertainties}
    if visible_memory_ids is not None:
        evidence_ids.intersection_update(visible_memory_ids)
        uncertainty_ids.intersection_update(visible_memory_ids)
    if not isinstance(candidate.get("actions"), list):
        raise DecisionValidationError("DECISION_ACTIONS_MUST_BE_ARRAY")
    actions = tuple(validate_object(ActionInstance, value, external=True) for value in candidate["actions"])
    commitment_candidates = candidate.get("commitments", [])
    if not isinstance(commitment_candidates, list):
        raise DecisionValidationError("DECISION_COMMITMENTS_MUST_BE_ARRAY")
    old_by_id = {item.commitment_id: item for item in replay.commitments}
    if len(old_by_id) != len(replay.commitments):
        raise DecisionValidationError("DUPLICATE_PREVIOUS_COMMITMENT_ID")
    candidate_ids = [value.get("commitment_id") for value in commitment_candidates if isinstance(value, dict)]
    if (len(candidate_ids) != len(commitment_candidates) or any(not isinstance(key, str) for key in candidate_ids)
            or len(set(candidate_ids)) != len(candidate_ids)):
        raise DecisionValidationError("DUPLICATE_OR_MISSING_COMMITMENT_ID")
    retired = list(previous.retired_commitment_ids) if typed and previous else []
    reviews = _commitment_reviews(candidate, old_by_id, visible_commitment_ids, candidate_ids) if typed else ()
    if retired and any(key in retired for key in candidate_ids):
        raise DecisionValidationError('COMMITMENT_ID_PREVIOUSLY_RETIRED')
    plan_id = previous.object_id if previous else "DECISION-" + replay.replay.run_id
    plan_revision = "PLAN-" + canonical_sha256({
        "run": replay.replay.run_id,
        "checkpoint": replay.replay.checkpoint_ref.model_dump(mode="json"),
        "input": replay.replay.exact_input_sha256,
        "raw": raw_output_ref.model_dump(mode="json"),
    })[:24]
    active: dict[str, ConditionCommitment] = dict(old_by_id)
    for review in reviews:
        if review.operation == 'RETIRE_COMMITMENT':
            active.pop(review.commitment_id)
            retired.append(review.commitment_id)
    for body in commitment_candidates:
        allowed_fields = set(COMMITMENT_CANDIDATE_FIELDS)
        if typed:
            allowed_fields.update({'depends_on_belief_ids', 'meaning'})
        if not isinstance(body, dict) or not set(body).issubset(allowed_fields):
            raise DecisionValidationError("CONDITION_CANDIDATE_CONTAINS_RESERVED_OR_UNKNOWN_FIELD")
        commitment_id = body["commitment_id"]
        old = old_by_id.get(commitment_id)
        if old is not None and visible_commitment_ids is not None and commitment_id not in visible_commitment_ids:
            raise DecisionValidationError("COMMITMENT_REVISION_TARGET_NOT_VISIBLE")
        plan_hash_placeholder = "0" * 64
        body = dict(body)
        if isinstance(body.get("supersedes_commitment_ref"), ArtifactRef):
            body["supersedes_commitment_ref"] = body["supersedes_commitment_ref"].model_dump(mode="json")
        value = {
            "object_id": "COMMITMENT-" + commitment_id,
            "revision_id": "CMT-" + canonical_sha256({
                "plan_revision": plan_revision,
                "commitment": body,
                "previous": old.revision_id if old else None,
            })[:24],
            "parent_revision_id": old.revision_id if old else None,
            "created_at": created_at,
            "producer": producer.model_dump(mode="json"),
            "input_bindings": [],
            "checkpoint_ref": replay.replay.checkpoint_ref.model_dump(mode="json"),
            "patient_id": replay.replay.patient_id,
            "output_sha256": plan_hash_placeholder,
            "data_origin": replay.replay.data_origin,
            **body,
        }
        parsed = validate_object(ConditionCommitment, value, external=True)
        if old is not None:
            if (parsed.supersedes_commitment_ref is None and not parsed.revision_reason
                    and _same_commitment(parsed, old)):
                continue
            if parsed.supersedes_commitment_ref != object_ref(old) or not parsed.revision_reason:
                raise DecisionValidationError("CONDITION_REVISION_MUST_EXPLICITLY_SUPERSEDE_LOCKED_HASH")
            if _same_commitment(parsed, old):
                raise DecisionValidationError("CONDITION_REVISION_HAS_NO_SEMANTIC_CHANGE")
        elif parsed.supersedes_commitment_ref is not None:
            if typed:
                raise DecisionValidationError('COMMITMENT_REVISE_REQUIRES_STABLE_ID')
            superseded = next((item for item in replay.commitments
                               if object_ref(item) == parsed.supersedes_commitment_ref), None)
            if (superseded is None or not parsed.revision_reason
                    or (visible_commitment_ids is not None and superseded.commitment_id not in visible_commitment_ids)):
                raise DecisionValidationError("UNKNOWN_OR_UNJUSTIFIED_CONDITION_SUPERSESSION")
            active.pop(superseded.commitment_id, None)
        if bind_commitment is not None:
            parsed = parsed.model_copy(update={"input_bindings": bind_commitment(parsed)})
        active[commitment_id] = parsed
    commitment_ids = tuple(dict.fromkeys((*old_by_id, *active)))
    commitment_ids = tuple(item for item in commitment_ids if item in active)
    inherited_commitment_refs = tuple(
        object_ref(value) for value in active.values()
        if value.commitment_id in old_by_id and value == old_by_id[value.commitment_id]
    )
    plan_value = {
        "object_id": plan_id,
        "revision_id": plan_revision,
        "parent_revision_id": previous.revision_id if previous else None,
        "created_at": created_at,
        "producer": producer.model_dump(mode="json"),
        "input_bindings": release_bindings,
        "patient_id": replay.replay.patient_id,
        "run_id": replay.replay.run_id,
        "checkpoint_ref": replay.replay.checkpoint_ref.model_dump(mode="json"),
        "task_ref": replay.replay.task_ref.model_dump(mode="json"),
        "input_packet_hash": replay.release.packet_ref.sha256,
        "memory_ref": memory_ref.model_dump(mode="json"),
        "mode": candidate.get("mode"),
        "plan_state": candidate.get("plan_state"),
        "actions": [value.model_dump(mode="json") for value in actions],
        "proposed_next_step": candidate.get("proposed_next_step"),
        "unresolved_issue_refs": candidate.get("unresolved_issue_refs", []),
        "supporting_evidence_refs": candidate.get("supporting_evidence_refs", []),
        "commitment_ids": list(commitment_ids),
        "inherited_commitment_refs": [ref.model_dump(mode="json") for ref in inherited_commitment_refs],
        "alternative_pathway": candidate.get("alternative_pathway"),
        "reassessment_plan": candidate.get("reassessment_plan"),
        "raw_output_ref": raw_output_ref.model_dump(mode="json"),
        "data_origin": replay.replay.data_origin,
    }
    if typed:
        ids = candidate.get('supporting_belief_ids', [])
        if not isinstance(ids, list) or any(not isinstance(key, str) or key not in belief_revisions for key in ids):
            raise DecisionValidationError('PLAN_BELIEF_REFERENCE_UNKNOWN')
        plan_value.update(supporting_belief_refs=[belief_revisions[key].model_dump(mode='json') for key in dict.fromkeys(ids)],
                          commitment_reviews=[row.model_dump(mode='json') for row in reviews], retired_commitment_ids=retired)
    plan = seal(validate_object(DecisionPlan, plan_value, external=True))
    final_commitments = tuple(
        value if value.commitment_id in old_by_id and value == old_by_id[value.commitment_id]
        else seal(value.model_copy(update={"output_sha256": plan.content_sha256}))
        for value in active.values()
    )
    for action in actions:
        if not set(action.evidence_refs).issubset(evidence_ids):
            raise DecisionValidationError("ACTION_EVIDENCE_REFERENCE_UNKNOWN")
        if not set(action.uncertainty_refs).issubset(uncertainty_ids):
            raise DecisionValidationError("ACTION_UNCERTAINTY_REFERENCE_UNKNOWN")
    if not set(plan.unresolved_issue_refs).issubset(uncertainty_ids):
        raise DecisionValidationError("PLAN_UNCERTAINTY_REFERENCE_UNKNOWN")
    if not set(plan.supporting_evidence_refs).issubset(evidence_ids):
        raise DecisionValidationError("PLAN_EVIDENCE_REFERENCE_UNKNOWN")
    for commitment in final_commitments:
        verify_sealed(commitment)
        if bind_commitment is not None and object_ref(commitment) in inherited_commitment_refs:
            continue  # The operation path resolves inherited commitments against their pinned origin.
        if not set(commitment.depends_on_evidence_ids).issubset(evidence_ids):
            raise DecisionValidationError("COMMITMENT_EVIDENCE_REFERENCE_UNKNOWN")
        if not set(commitment.depends_on_uncertainty_ids).issubset(uncertainty_ids):
            raise DecisionValidationError("COMMITMENT_UNCERTAINTY_REFERENCE_UNKNOWN")
    if set(plan.commitment_ids) != {value.commitment_id for value in final_commitments}:
        raise DecisionValidationError("PLAN_COMMITMENT_SET_MISMATCH")
    usable_commitments = tuple(item for item in final_commitments if visible_commitment_ids is None
                               or item.commitment_id in visible_commitment_ids
                               or object_ref(item) not in inherited_commitment_refs)
    receipt = plan_completeness_receipt(plan, usable_commitments)
    return DecisionResult(plan, final_commitments, receipt)


def _commitment_reviews(candidate, old_by_id, visible_commitment_ids, candidate_ids):
    rows = candidate.get('commitment_reviews', [])
    if not isinstance(rows, list):
        raise DecisionValidationError('COMMITMENT_REVIEWS_MUST_BE_ARRAY')
    try:
        reviews = tuple(CommitmentReview.model_validate_json(canonical_json(row), strict=True) for row in rows)
    except ValidationError as exc:
        raise DecisionValidationError('INVALID_COMMITMENT_REVIEW_CONTRACT') from exc
    by_id = {row.commitment_id: row for row in reviews}
    if len(by_id) != len(reviews):
        raise DecisionValidationError('DUPLICATE_COMMITMENT_REVIEW')
    for row in reviews:
        key = row.commitment_id
        if key not in old_by_id or key not in (visible_commitment_ids or ()) or row.commitment_ref != object_ref(old_by_id[key]):
            raise DecisionValidationError('COMMITMENT_REVIEW_REQUIRES_VISIBLE_PINNED_VERSION')
        if (row.operation == 'REVISE_COMMITMENT') != (key in candidate_ids):
            raise DecisionValidationError('COMMITMENT_REVISION_REQUIRES_MATCHED_REVIEW_AND_REPLACEMENT')
    if (set(candidate_ids) & old_by_id.keys()) != {row.commitment_id for row in reviews if row.operation == 'REVISE_COMMITMENT'}:
        raise DecisionValidationError('COMMITMENT_REVISION_REQUIRES_EXPLICIT_REVIEW')
    return reviews
