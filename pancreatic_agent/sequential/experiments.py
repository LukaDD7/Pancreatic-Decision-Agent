from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Literal

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef, Usage
from pancreatic_agent.contracts.pdac_v21.environment import ReleasePackage
from pancreatic_agent.contracts.pdac_v21.experiments import ExperimentDefinition

from .contracts import canonical_sha256, verify_sealed
from .replay import object_ref


class ExperimentConfigurationError(PermissionError):
    pass


EXPECTED_Z_MEMORY = {
    "Z0": frozenset(),
    "Z1": frozenset({"E"}),
    "Z2": frozenset({"E", "B"}),
    "Z3": frozenset({"E", "B", "U"}),
}


@dataclass(frozen=True)
class S0Orchestration:
    call_order: tuple[Literal["MEMORY", "DECISION", "CRITIC"], ...]
    z0_measurement_mode: Literal["FROZEN_MEASUREMENT_OUTPUT", "ISOLATED_MEASUREMENT_STEP"] | None
    budget_scope: tuple[Literal["MEMORY", "DECISION", "CRITIC", "FORMAT_REPAIR", "MEASUREMENT"], ...]
    configuration_freeze_ref: ArtifactRef


@dataclass(frozen=True)
class ConditionDecisionInput:
    condition: str
    patient_id: str
    release_ref: ArtifactRef
    permitted_source_refs: tuple[ArtifactRef, ...]
    enabled_memory_refs: tuple[tuple[str, ArtifactRef], ...]
    allowed_tool_names: tuple[str, ...]
    session_namespace: str


@dataclass(frozen=True)
class ConditionInputBundle:
    decision_input: ConditionDecisionInput
    isolated_measurement_output_sha256: str | None


def validate_s0_orchestration(definition: ExperimentDefinition, config: S0Orchestration) -> None:
    verify_sealed(definition)
    if definition.condition != "S0" or definition.family != "S0_BASELINE":
        raise ExperimentConfigurationError("S0_DEFINITION_FAMILY_MISMATCH")
    if set(config.call_order) != {"MEMORY", "DECISION", "CRITIC"} or len(config.call_order) != 3:
        raise ExperimentConfigurationError("S0_CALL_ORDER_MUST_BE_EXPLICIT_AND_UNIQUE")
    if definition.enabled_memory_components and config.call_order.index("MEMORY") > config.call_order.index("DECISION"):
        raise ExperimentConfigurationError("S0_MEMORY_MUST_PRECEDE_DECISION_WHEN_ENABLED")
    if set(config.budget_scope) != {"MEMORY", "DECISION", "CRITIC", "FORMAT_REPAIR", "MEASUREMENT"}:
        raise ExperimentConfigurationError("S0_BUDGET_SCOPE_INCOMPLETE")


def validate_z_definitions(
    definitions: tuple[ExperimentDefinition, ...],
    *,
    z0_measurement_mode: Literal["FROZEN_MEASUREMENT_OUTPUT", "ISOLATED_MEASUREMENT_STEP"] | None,
) -> None:
    if len(definitions) != 4 or {item.condition for item in definitions} != set(EXPECTED_Z_MEMORY):
        raise ExperimentConfigurationError("Z_SUITE_REQUIRES_Z0_Z1_Z2_Z3")
    for definition in definitions:
        verify_sealed(definition)
        if definition.family != "A_Z0_Z3":
            raise ExperimentConfigurationError("Z_CONDITION_FAMILY_MISMATCH")
        if set(definition.enabled_memory_components) != EXPECTED_Z_MEMORY[definition.condition]:
            raise ExperimentConfigurationError("Z_MEMORY_ABLATION_MISMATCH")
        if not definition.measurement_isolated_from_decision:
            raise ExperimentConfigurationError("Z_MEASUREMENT_MUST_BE_ISOLATED_FROM_DECISION")
    first = definitions[0]
    for other in definitions[1:]:
        if (other.base_system_ref, other.guideline_access, other.allowed_tool_names,
                other.max_model_requests) != (
                first.base_system_ref, first.guideline_access, first.allowed_tool_names,
                first.max_model_requests):
            raise ExperimentConfigurationError("Z_CONDITIONS_MUST_SHARE_SYSTEM_TOOLS_AND_BUDGET")


def build_condition_decision_input(
    definition: ExperimentDefinition,
    release: ReleasePackage,
    *,
    enabled_memory_refs: tuple[tuple[str, ArtifactRef], ...],
    measurement_refs: tuple[ArtifactRef, ...],
    run_id: str,
    repetition: int,
    z0_measurement_mode: Literal["FROZEN_MEASUREMENT_OUTPUT", "ISOLATED_MEASUREMENT_STEP"] | None,
    development_only: bool = False,
) -> ConditionInputBundle:
    verify_sealed(definition)
    verify_sealed(release)
    if definition.condition not in EXPECTED_Z_MEMORY:
        raise ExperimentConfigurationError("CONDITION_NOT_IN_Z_SUITE")
    permitted_development = (
        development_only and release.purpose == "MODEL_DEVELOPMENT"
        and release.packet_status in {"DRAFT", "REVIEW_REQUIRED", "RELEASED"})
    if release.purpose == "DOCTOR_REVIEW" or not (
            (release.purpose == "MODEL_FORMAL" and release.packet_status == "RELEASED") or permitted_development):
        raise ExperimentConfigurationError("CONDITION_RELEASE_NOT_PERMITTED")
    if not permitted_development:
        from .replay import require_current_review
        require_current_review(release, "MODEL_FORMAL")
    expected = EXPECTED_Z_MEMORY[definition.condition]
    if {name for name, _ in enabled_memory_refs} != expected or len(enabled_memory_refs) != len(expected):
        raise ExperimentConfigurationError("CONDITION_MEMORY_INPUT_SET_MISMATCH")
    if definition.condition == "Z0" and measurement_refs and z0_measurement_mode is None:
        raise ExperimentConfigurationError("Z0_MEASUREMENT_MODE_NOT_FROZEN")
    if definition.condition == "Z0" and measurement_refs and not definition.measurement_isolated_from_decision:
        raise ExperimentConfigurationError("Z0_MEASUREMENT_CANNOT_ENTER_DECISION")
    session = canonical_sha256({
        "run_id": run_id,
        "patient_id": release.patient_id,
        "condition": definition.condition,
        "repetition": repetition,
    })
    decision_input = ConditionDecisionInput(
        condition=definition.condition,
        patient_id=release.patient_id,
        release_ref=object_ref(release),
        permitted_source_refs=tuple(item.evidence_version_ref for item in release.permitted_citations),
        enabled_memory_refs=enabled_memory_refs,
        allowed_tool_names=definition.allowed_tool_names,
        session_namespace=session,
    )
    measurement_hash = canonical_sha256([
        item.model_dump(mode="json") for item in measurement_refs
    ]) if measurement_refs else None
    return ConditionInputBundle(decision_input, measurement_hash)


def randomized_condition_order(conditions: tuple[str, ...], *, seed: int) -> tuple[str, ...]:
    if len(conditions) != len(set(conditions)):
        raise ExperimentConfigurationError("DUPLICATE_CONDITION_IN_RANDOMIZATION")
    result = list(conditions)
    random.Random(seed).shuffle(result)
    return tuple(result)


def validate_b1_b2(first: ExperimentDefinition, second: ExperimentDefinition) -> None:
    verify_sealed(first)
    verify_sealed(second)
    if (first.condition, second.condition) != ("B1", "B2"):
        raise ExperimentConfigurationError("B_COMPARISON_REQUIRES_B1_THEN_B2")
    if first.family != "A_B1_B2" or second.family != "A_B1_B2":
        raise ExperimentConfigurationError("B_CONDITION_FAMILY_MISMATCH")
    if first.guideline_access or not second.guideline_access:
        raise ExperimentConfigurationError("B_GUIDELINE_ACCESS_MISMATCH")
    if set(second.allowed_tool_names) != set(first.allowed_tool_names) | {"GUIDELINE_RETRIEVAL"}:
        raise ExperimentConfigurationError("B2_ONLY_ADDS_FROZEN_GUIDELINE_RETRIEVAL")
    if "GUIDELINE_RETRIEVAL" in first.allowed_tool_names:
        raise ExperimentConfigurationError("B1_CANNOT_USE_GUIDELINE_RETRIEVAL")
    if (first.base_system_ref, first.enabled_memory_components, first.max_model_requests) != (
            second.base_system_ref, second.enabled_memory_components, second.max_model_requests):
        raise ExperimentConfigurationError("B1_B2_NON_GUIDELINE_FACTORS_DIFFER")


@dataclass(frozen=True)
class StageCost:
    stage: Literal["MEMORY", "DECISION", "CRITIC", "FORMAT_REPAIR", "MEASUREMENT"]
    model_requests: int
    usage: Usage

    def __post_init__(self):
        if self.model_requests < 0:
            raise ExperimentConfigurationError("NEGATIVE_STAGE_REQUEST_COUNT")


@dataclass(frozen=True)
class ExperimentBudgetReceipt:
    request_count: int
    total_tokens: int | None
    token_status: Literal["REPORTED", "UNKNOWN"]
    status: Literal["WITHIN_BUDGET", "REQUEST_BUDGET_EXCEEDED", "TOKEN_BUDGET_EXCEEDED", "TOKEN_USAGE_UNKNOWN"]
    costed_stages: tuple[str, ...]


def account_experiment_budget(
    definition: ExperimentDefinition,
    costs: tuple[StageCost, ...],
    *,
    maximum_total_tokens: int | None,
    measurement_performed: bool = False,
) -> ExperimentBudgetReceipt:
    verify_sealed(definition)
    if maximum_total_tokens is not None and maximum_total_tokens < 0:
        raise ExperimentConfigurationError("NEGATIVE_TOKEN_BUDGET")
    request_count = sum(item.model_requests for item in costs)
    token_known = bool(costs) and all(item.usage.status == "REPORTED" and item.usage.total_tokens is not None
                                      for item in costs)
    total_tokens = sum(item.usage.total_tokens for item in costs) if token_known else None
    stages = tuple(item.stage for item in costs)
    if "DECISION" not in stages:
        raise ExperimentConfigurationError("DECISION_COST_NOT_ACCOUNTED")
    if definition.enabled_memory_components and "MEMORY" not in stages:
        raise ExperimentConfigurationError("MEMORY_CONSTRUCTION_COST_NOT_ACCOUNTED")
    if measurement_performed and "MEASUREMENT" not in stages:
        raise ExperimentConfigurationError("ISOLATED_MEASUREMENT_COST_NOT_ACCOUNTED")
    status: Literal["WITHIN_BUDGET", "REQUEST_BUDGET_EXCEEDED", "TOKEN_BUDGET_EXCEEDED", "TOKEN_USAGE_UNKNOWN"]
    if request_count > definition.max_model_requests:
        status = "REQUEST_BUDGET_EXCEEDED"
    elif maximum_total_tokens is not None and not token_known:
        status = "TOKEN_USAGE_UNKNOWN"
    elif (maximum_total_tokens is not None and total_tokens is not None
          and total_tokens > maximum_total_tokens):
        status = "TOKEN_BUDGET_EXCEEDED"
    else:
        status = "WITHIN_BUDGET"
    return ExperimentBudgetReceipt(
        request_count=request_count,
        total_tokens=total_tokens,
        token_status="REPORTED" if token_known else "UNKNOWN",
        status=status,
        costed_stages=stages,
    )


def validate_feedback_definitions(definitions: tuple[ExperimentDefinition, ...]) -> None:
    if len(definitions) != 3 or {item.condition for item in definitions} != {"F0", "F1", "F2"}:
        raise ExperimentConfigurationError("FEEDBACK_SUITE_REQUIRES_F0_F1_F2")
    for item in definitions:
        verify_sealed(item)
        if item.family != "B_F0_F2" or item.critic_affects_current_output:
            raise ExperimentConfigurationError("FEEDBACK_CONDITION_CONFIG_INVALID")
    first = definitions[0]
    for other in definitions[1:]:
        if (other.base_system_ref, other.enabled_memory_components, other.guideline_access,
                other.allowed_tool_names, other.max_model_requests) != (
                first.base_system_ref, first.enabled_memory_components, first.guideline_access,
                first.allowed_tool_names, first.max_model_requests):
            raise ExperimentConfigurationError("FEEDBACK_CONDITIONS_NON_INFORMATION_FACTORS_DIFFER")
