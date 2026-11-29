from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Literal

from pancreatic_agent.contracts.pdac_v21.common import ActorType, ArtifactRef, Producer
from pancreatic_agent.contracts.pdac_v21.experiments import (
    AcceptanceReceipt,
    DatasetAssignment,
    EvaluatorRelease,
    FeedbackClaim,
    LearningUnit,
    StrategyPatch,
    VerificationRecord,
)

from .contracts import canonical_sha256, seal, verify_sealed
from .critic import require_supported_verification
from .replay import object_ref


class RSIError(PermissionError):
    pass


@dataclass(frozen=True)
class LearningAuthorization:
    authorization_ref: ArtifactRef
    approver_actor_id: str
    approver_actor_type: ActorType
    patient_facts_excluded_attested: bool


def learning_authorization_hash(unit: LearningUnit, authorization: LearningAuthorization) -> str:
    return canonical_sha256({
        "learning_unit_ref": object_ref(unit).model_dump(mode="json"),
        "approver_actor_id": authorization.approver_actor_id,
        "approver_actor_type": authorization.approver_actor_type.value,
        "patient_facts_excluded_attested": authorization.patient_facts_excluded_attested,
    })


def _contains_identifier(text: str, identifier: str) -> bool:
    if len(identifier) >= 4:
        return identifier in text
    return re.search(r"(?<![A-Za-z0-9])" + re.escape(identifier) + r"(?![A-Za-z0-9])", text) is not None


def validate_learning_unit(
    unit: LearningUnit,
    claims_and_records: tuple[tuple[FeedbackClaim, VerificationRecord], ...],
    *,
    assignments: tuple[DatasetAssignment, ...],
    consumer_condition: Literal["S_long", "S_single"],
    permitted_verifier_refs: tuple[ArtifactRef, ...],
    require_blinded_verifier: bool,
    authorization: LearningAuthorization,
) -> None:
    verify_sealed(unit)
    if not claims_and_records:
        raise RSIError("LEARNING_UNIT_REQUIRES_SUPPORTING_FEEDBACK")
    if authorization.approver_actor_type != ActorType.INDEPENDENT_HUMAN:
        raise RSIError("LEARNING_UNIT_REQUIRES_INDEPENDENT_HUMAN_AUTHORIZATION")
    if authorization.authorization_ref.sha256 != learning_authorization_hash(unit, authorization):
        raise RSIError("LEARNING_AUTHORIZATION_UNIT_HASH_MISMATCH")
    if not authorization.patient_facts_excluded_attested:
        raise RSIError("PATIENT_FACT_EXCLUSION_NOT_ATTESTED")
    if authorization.approver_actor_id == unit.producer.actor_id:
        raise RSIError("LEARNING_MODIFIER_CANNOT_AUTHORIZE_OWN_UNIT")
    if {record.object_id for _, record in claims_and_records} != {
            ref.artifact_id for ref in unit.supported_verification_refs}:
        raise RSIError("LEARNING_UNIT_VERIFICATION_SET_MISMATCH")
    generic_text = f"{unit.problem_pattern}\n{unit.evidence_scope}\n{unit.transferable_rule}"
    expected_private_refs: list[ArtifactRef] = []
    for claim, record in claims_and_records:
        require_supported_verification(
            claim, record,
            permitted_verifier_refs=permitted_verifier_refs,
            require_blinded_verifier=require_blinded_verifier,
        )
        assignment = next((item for item in assignments if item.patient_id == claim.patient_id), None)
        if assignment is not None:
            verify_sealed(assignment)
        if assignment is None or assignment.dataset != "D_evo":
            raise RSIError("LEARNING_SOURCE_MUST_BE_D_EVO")
        if consumer_condition == "S_single" and claim.condition != "F0":
            raise RSIError("S_SINGLE_CANNOT_READ_LONGITUDINAL_LEARNING_UNIT")
        if object_ref(record) not in unit.supported_verification_refs:
            raise RSIError("LEARNING_UNIT_VERIFICATION_REVISION_MISMATCH")
        private_identifiers = (
            claim.patient_id, claim.episode_id, claim.claim_id,
            claim.subject_ref.artifact_id, claim.subject_object_id,
        )
        if any(_contains_identifier(generic_text, item) for item in private_identifiers):
            raise RSIError("PATIENT_OR_CASE_IDENTIFIER_IN_TRANSFERABLE_RULE")
        expected_private_refs.extend((object_ref(claim), object_ref(record)))
    if set(unit.patient_fact_refs) != set(expected_private_refs):
        raise RSIError("PRIVATE_LEARNING_PROVENANCE_INCOMPLETE")


def _diff_paths(diff: str) -> set[str]:
    paths = set()
    for line in diff.splitlines():
        if line.startswith(("+++ ", "--- ")):
            value = line[4:].strip()
            if value == "/dev/null":
                continue
            if not value.startswith(("a/", "b/")):
                raise RSIError("STRATEGY_DIFF_PATH_NOT_UNIFIED_GIT_FORMAT")
            paths.add(value[2:])
    return paths


def validate_strategy_patch(
    patch: StrategyPatch,
    *,
    current_system_ref: ArtifactRef,
    learning_units: tuple[LearningUnit, ...],
    approved_paths: tuple[str, ...],
    actual_changed_paths: tuple[str, ...],
) -> None:
    verify_sealed(patch)
    if patch.parent_system_ref != current_system_ref:
        raise RSIError("STRATEGY_PATCH_PARENT_SYSTEM_MISMATCH")
    if not patch.learning_unit_ids or set(patch.learning_unit_ids) != {
            item.learning_unit_id for item in learning_units}:
        raise RSIError("STRATEGY_PATCH_LEARNING_UNIT_SET_MISMATCH")
    for unit in learning_units:
        verify_sealed(unit)
    if not patch.allowed_paths or not set(patch.allowed_paths).issubset(approved_paths):
        raise RSIError("STRATEGY_PATCH_ALLOWLIST_NOT_APPROVED")
    changed = set(actual_changed_paths)
    if changed != _diff_paths(patch.actual_diff) or changed != set(patch.allowed_paths):
        raise RSIError("STRATEGY_DIFF_CHANGED_PATHS_DO_NOT_MATCH_ALLOWLIST")
    if len(changed) != len(actual_changed_paths):
        raise RSIError("DUPLICATE_STRATEGY_CHANGED_PATH")


@dataclass(frozen=True)
class AcceptanceEvaluation:
    target_passed: bool
    non_target_passed: bool
    safety_passed: bool
    degradation_observations: tuple[tuple[str, float], ...] = ()
    degradation_limits: tuple[tuple[str, float], ...] | None = None
    degradation_bounds_ref: ArtifactRef | None = None


@dataclass(frozen=True)
class AcceptanceDecision:
    decision: Literal["ACCEPT", "REJECT", "TECHNICAL_ONLY"]
    reason: str


def decide_acceptance(
    evaluation: AcceptanceEvaluation,
    evaluator_release: EvaluatorRelease | None,
) -> AcceptanceDecision:
    if not (evaluation.target_passed and evaluation.non_target_passed and evaluation.safety_passed):
        return AcceptanceDecision("REJECT", "目标、非目标或安全硬门禁未通过")
    if evaluator_release is None or evaluation.degradation_limits is None:
        return AcceptanceDecision("TECHNICAL_ONLY", "冻结临床评价器或退化界值不存在，只允许技术验证")
    verify_sealed(evaluator_release)
    if evaluator_release.status != "FROZEN" or not evaluator_release.clinical_proxy_release:
        return AcceptanceDecision("TECHNICAL_ONLY", "评价器未冻结或独立核验未通过")
    if any(item is None for item in (evaluator_release.preregistered_thresholds_ref,
                                     evaluator_release.calibration_result_ref,
                                     evaluator_release.independent_verification_result_ref)):
        return AcceptanceDecision("TECHNICAL_ONLY", "评价器缺少校准、独立核验或门槛引用")
    if "D_accept" not in evaluator_release.allowed_scope:
        raise RSIError("EVALUATOR_RELEASE_SCOPE_DOES_NOT_INCLUDE_D_ACCEPT")
    if evaluation.degradation_bounds_ref is None:
        return AcceptanceDecision("TECHNICAL_ONLY", "退化界值结果没有冻结版本绑定")
    observed = dict(evaluation.degradation_observations)
    limits = dict(evaluation.degradation_limits)
    numeric_values = (*observed.values(), *limits.values())
    if any(not math.isfinite(value) for value in numeric_values) or any(value < 0 for value in limits.values()):
        raise RSIError("DEGRADATION_VALUES_MUST_BE_FINITE_AND_LIMITS_NONNEGATIVE")
    if len(observed) != len(evaluation.degradation_observations) or len(limits) != len(evaluation.degradation_limits):
        raise RSIError("DUPLICATE_DEGRADATION_METRIC")
    if set(observed) != set(limits):
        return AcceptanceDecision("REJECT", "退化指标与预登记界值集合不一致")
    if any(observed[name] > limits[name] for name in observed):
        return AcceptanceDecision("REJECT", "超过预登记非目标或安全退化界值")
    return AcceptanceDecision("ACCEPT", "固定验收门禁、冻结评价器和退化界值均通过")


def build_acceptance_receipt(
    patch: StrategyPatch,
    evaluation: AcceptanceEvaluation,
    evaluator_release: EvaluatorRelease | None,
    *,
    task_matrix_ref: ArtifactRef,
    target_check_ref: ArtifactRef,
    non_target_check_ref: ArtifactRef,
    safety_check_ref: ArtifactRef,
    producer: Producer,
    created_at: str,
) -> AcceptanceReceipt:
    verify_sealed(patch)
    decision = decide_acceptance(evaluation, evaluator_release)
    if decision.decision == "ACCEPT" and patch.status != "ACCEPTANCE_EVALUATED":
        raise RSIError("PATCH_NOT_IN_ACCEPTANCE_EVALUATED_STATE")
    value = AcceptanceReceipt(
        object_id="ACCEPTANCE-" + patch.patch_id,
        revision_id="REV-" + canonical_sha256((patch.content_sha256, decision.decision))[:24],
        parent_revision_id=None,
        created_at=created_at,
        producer=producer,
        input_bindings=(),
        patch_ref=object_ref(patch),
        evaluator_release_ref=object_ref(evaluator_release) if evaluator_release else None,
        acceptance_dataset="D_accept",
        task_matrix_ref=task_matrix_ref,
        target_check_ref=target_check_ref,
        non_target_check_ref=non_target_check_ref,
        safety_check_ref=safety_check_ref,
        decision=decision.decision,
        reason=decision.reason,
        returned_to_modifier=False,
        data_origin=patch.data_origin,
        content_sha256=None,
    )
    return seal(value)


_ALLOWED_TRANSITIONS = {
    "PROPOSED": {"BUILT", "FAILED", "REJECTED"},
    "BUILT": {"HARD_GATE_PASSED", "FAILED", "REJECTED"},
    "HARD_GATE_PASSED": {"ACCEPTANCE_EVALUATED", "FAILED", "REJECTED"},
    "ACCEPTANCE_EVALUATED": {"ACCEPTED", "REJECTED", "FAILED"},
    "ACCEPTED": {"ROLLED_BACK"},
    "REJECTED": set(),
    "FAILED": set(),
    "ROLLED_BACK": set(),
}


@dataclass(frozen=True)
class PatchTransitionRecord:
    previous_ref: ArtifactRef
    current_ref: ArtifactRef
    evidence_ref: ArtifactRef
    restored_system_ref: ArtifactRef | None


class StrategyLifecycle:
    def __init__(self):
        self._patches: dict[str, StrategyPatch] = {}
        self._history: list[PatchTransitionRecord] = []

    @property
    def history(self) -> tuple[PatchTransitionRecord, ...]:
        return tuple(self._history)

    def register(self, patch: StrategyPatch) -> None:
        verify_sealed(patch)
        if patch.status != "PROPOSED" or patch.patch_id in self._patches:
            raise RSIError("STRATEGY_PATCH_INITIAL_STATE_OR_ID_INVALID")
        self._patches[patch.patch_id] = patch

    def transition(
        self,
        patch_id: str,
        status: str,
        *,
        evidence_ref: ArtifactRef,
        acceptance_receipt: AcceptanceReceipt | None = None,
        restored_system_ref: ArtifactRef | None = None,
        producer: Producer,
        created_at: str,
    ) -> StrategyPatch:
        previous = self._patches[patch_id]
        if status not in _ALLOWED_TRANSITIONS[previous.status]:
            raise RSIError("STRATEGY_PATCH_APPEND_ONLY_TRANSITION_FORBIDDEN")
        if status == "ACCEPTED":
            if acceptance_receipt is None or acceptance_receipt.decision != "ACCEPT":
                raise RSIError("ACCEPTED_REQUIRES_FORMAL_ACCEPTANCE_RECEIPT")
            verify_sealed(acceptance_receipt)
            if acceptance_receipt.patch_ref != object_ref(previous):
                raise RSIError("ACCEPTANCE_PATCH_REVISION_MISMATCH")
        if status == "ROLLED_BACK":
            if restored_system_ref != previous.parent_system_ref:
                raise RSIError("ROLLBACK_MUST_RESTORE_EXACT_PARENT_HASH")
        elif restored_system_ref is not None:
            raise RSIError("RESTORED_SYSTEM_REF_ONLY_FOR_ROLLBACK")
        current = seal(previous.model_copy(update={
            "status": status,
            "revision_id": previous.revision_id + "-" + status,
            "parent_revision_id": previous.revision_id,
            "created_at": created_at,
            "producer": producer,
            "content_sha256": None,
        }))
        self._patches[patch_id] = current
        self._history.append(PatchTransitionRecord(
            object_ref(previous), object_ref(current), evidence_ref, restored_system_ref))
        return current


@dataclass(frozen=True)
class RSITrajectoryPlan:
    trajectory_id: str
    condition: Literal["S_long", "S_single"]
    base_system_ref: ArtifactRef
    patient_ids: tuple[str, ...]
    feedback_opportunities: int
    candidate_version_cap: int
    token_budget: int
    seed: int
    allowed_learning_unit_ids: tuple[str, ...]


def validate_rsi_pair(long: RSITrajectoryPlan, single: RSITrajectoryPlan) -> None:
    if long.condition != "S_long" or single.condition != "S_single":
        raise RSIError("RSI_PAIR_CONDITIONS_INVALID")
    if long.trajectory_id == single.trajectory_id or long.seed == single.seed:
        raise RSIError("RSI_TRAJECTORIES_REQUIRE_INDEPENDENT_INITIALIZATION")
    comparable_fields = (
        "base_system_ref", "feedback_opportunities", "candidate_version_cap", "token_budget",
    )
    if any(getattr(long, field) != getattr(single, field) for field in comparable_fields):
        raise RSIError("RSI_PAIR_COMMON_S0_OPPORTUNITY_OR_BUDGET_MISMATCH")
    if set(long.patient_ids) != set(single.patient_ids) or not long.patient_ids:
        raise RSIError("RSI_PAIR_PATIENT_SOURCE_MISMATCH")
    if long.feedback_opportunities < 0 or long.candidate_version_cap < 1 or long.token_budget < 0:
        raise RSIError("RSI_BUDGET_VALUES_INVALID")
