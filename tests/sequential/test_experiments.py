from __future__ import annotations

import pytest

from pancreatic_agent.contracts.pdac_v21.common import FreezeStatus, Usage
from pancreatic_agent.contracts.pdac_v21.experiments import ExperimentDefinition
from pancreatic_agent.sequential.experiments import (
    ExperimentConfigurationError,
    S0Orchestration,
    StageCost,
    account_experiment_budget,
    build_condition_decision_input,
    randomized_condition_order,
    validate_b1_b2,
    validate_feedback_definitions,
    validate_s0_orchestration,
    validate_z_definitions,
)
from pancreatic_agent.sequential.replay import object_ref
from tests.sequential.helpers import artifact, make_object
from tests.sequential.test_memory_decision import initial_state

BASE = artifact("SYSTEM-BASE")


def definition(condition, *, family=None, memory=(), tools=("SOURCE_READER",), guideline=False,
               requests=10, critic_affects=False):
    if family is None:
        family = ("A_Z0_Z3" if condition.startswith("Z") else "B_F0_F2" if condition.startswith("F")
                  else "A_B1_B2" if condition.startswith("B") else "S0_BASELINE")
    return make_object(
        ExperimentDefinition, "DEF-" + condition,
        experiment_id="EXP-" + condition, family=family, condition=condition,
        base_system_ref=BASE, enabled_memory_components=memory, guideline_access=guideline,
        allowed_tool_names=tools, measurement_isolated_from_decision=True,
        critic_affects_current_output=critic_affects, max_model_requests=requests,
        freeze_status=FreezeStatus.FROZEN)


def z_suite():
    return (definition("Z0"), definition("Z1", memory=("E",)),
            definition("Z2", memory=("E", "B")), definition("Z3", memory=("E", "B", "U")))


def test_z0_z3_share_inputs_tools_budget_and_z0_measurement_stays_outside_decision():
    definitions = z_suite()
    validate_z_definitions(definitions, z0_measurement_mode="ISOLATED_MEASUREMENT_STEP")
    _, release, _, _, _, _ = initial_state()
    bundle = build_condition_decision_input(
        definitions[0], release, enabled_memory_refs=(), measurement_refs=(artifact("MEASUREMENT"),),
        development_only=True, run_id="RUN-Z", repetition=0, z0_measurement_mode="ISOLATED_MEASUREMENT_STEP")
    assert bundle.isolated_measurement_output_sha256 is not None
    assert not hasattr(bundle.decision_input, "measurement_output_sha256")
    assert bundle.isolated_measurement_output_sha256 not in bundle.decision_input.__dict__.values()
    assert bundle.decision_input.enabled_memory_refs == ()
    z3 = build_condition_decision_input(
        definitions[3], release,
        enabled_memory_refs=(("E", artifact("E")), ("B", artifact("B")), ("U", artifact("U"))),
        measurement_refs=(), development_only=True, run_id="RUN-Z", repetition=0, z0_measurement_mode=None)
    assert {name for name, _ in z3.decision_input.enabled_memory_refs} == {"E", "B", "U"}
    assert z3.decision_input.allowed_tool_names == bundle.decision_input.allowed_tool_names
    with pytest.raises(ExperimentConfigurationError, match="MEASUREMENT_MODE_NOT_FROZEN"):
        build_condition_decision_input(
            definitions[0], release, enabled_memory_refs=(), measurement_refs=(artifact("MEASUREMENT"),),
            development_only=True, run_id="RUN-Z", repetition=0, z0_measurement_mode=None)
    wrong = definition("Z2", memory=("E",))
    with pytest.raises(ExperimentConfigurationError, match="ABLATION_MISMATCH"):
        validate_z_definitions((definitions[0], definitions[1], wrong, definitions[3]),
                               z0_measurement_mode=None)


def test_z_suite_rejects_extra_tool_or_release_permission():
    definitions = z_suite()
    extra = definition("Z3", memory=("E", "B", "U"), tools=("SOURCE_READER", "EXPERT_ANSWERS"))
    with pytest.raises(ExperimentConfigurationError, match="SHARE_SYSTEM_TOOLS_AND_BUDGET"):
        validate_z_definitions((definitions[0], definitions[1], definitions[2], extra),
                               z0_measurement_mode=None)
    _, release, _, _, _, _ = initial_state()
    from pancreatic_agent.sequential.contracts import seal
    doctor = seal(release.model_copy(update={"purpose": "DOCTOR_REVIEW", "content_sha256": None}))
    with pytest.raises(ExperimentConfigurationError, match="RELEASE_NOT_PERMITTED"):
        build_condition_decision_input(
            definitions[0], doctor, enabled_memory_refs=(), measurement_refs=(),
            run_id="RUN-Z", repetition=0, z0_measurement_mode=None)


def test_b1_b2_only_guideline_factor_and_s0_explicit_orchestration():
    b1 = definition("B1")
    b2 = definition("B2", tools=("SOURCE_READER", "GUIDELINE_RETRIEVAL"), guideline=True)
    validate_b1_b2(b1, b2)
    missing_base_tool = definition("B2", tools=("GUIDELINE_RETRIEVAL",), guideline=True)
    with pytest.raises(ExperimentConfigurationError, match="ONLY_ADDS"):
        validate_b1_b2(b1, missing_base_tool)
    s0 = definition("S0", memory=("E", "B", "U"))
    config = S0Orchestration(
        call_order=("MEMORY", "DECISION", "CRITIC"), z0_measurement_mode=None,
        budget_scope=("MEMORY", "DECISION", "CRITIC", "FORMAT_REPAIR", "MEASUREMENT"),
        configuration_freeze_ref=artifact("S0-FREEZE"))
    validate_s0_orchestration(s0, config)
    with pytest.raises(ExperimentConfigurationError, match="CALL_ORDER"):
        validate_s0_orchestration(s0, S0Orchestration(
            ("DECISION", "DECISION", "CRITIC"), None, config.budget_scope,
            artifact("S0-FREEZE")))


def usage(total):
    if total is None:
        return Usage(prompt_tokens=None, completion_tokens=None, total_tokens=None, status="UNKNOWN")
    return Usage(prompt_tokens=total - 1, completion_tokens=1, total_tokens=total, status="REPORTED")


def test_memory_measurement_format_repairs_and_unknown_usage_are_in_budget():
    z3 = definition("Z3", memory=("E", "B", "U"))
    costs = (StageCost("MEMORY", 2, usage(20)), StageCost("DECISION", 1, usage(10)),
             StageCost("FORMAT_REPAIR", 1, usage(5)))
    receipt = account_experiment_budget(z3, costs, maximum_total_tokens=40)
    assert receipt.request_count == 4 and receipt.total_tokens == 35
    assert receipt.status == "WITHIN_BUDGET"
    with pytest.raises(ExperimentConfigurationError, match="MEMORY_CONSTRUCTION_COST"):
        account_experiment_budget(z3, costs[1:], maximum_total_tokens=40)
    unknown = account_experiment_budget(
        z3, (StageCost("MEMORY", 1, usage(None)), StageCost("DECISION", 1, usage(5))),
        maximum_total_tokens=40)
    assert unknown.status == "TOKEN_USAGE_UNKNOWN" and unknown.total_tokens is None
    exceeded = account_experiment_budget(z3, costs, maximum_total_tokens=30)
    assert exceeded.status == "TOKEN_BUDGET_EXCEEDED"
    z0 = definition("Z0", requests=1)
    with pytest.raises(ExperimentConfigurationError, match="MEASUREMENT_COST"):
        account_experiment_budget(z0, (StageCost("DECISION", 1, usage(5)),),
                                  maximum_total_tokens=10, measurement_performed=True)


def test_condition_randomization_and_feedback_non_information_factors_are_controlled():
    conditions = ("F0", "F1", "F2")
    assert randomized_condition_order(conditions, seed=19) == randomized_condition_order(conditions, seed=19)
    assert set(randomized_condition_order(conditions, seed=19)) == set(conditions)
    definitions = tuple(definition(item) for item in conditions)
    validate_feedback_definitions(definitions)
    different = definition("F2", tools=("SOURCE_READER", "EXTRA_EVIDENCE"))
    with pytest.raises(ExperimentConfigurationError, match="NON_INFORMATION_FACTORS_DIFFER"):
        validate_feedback_definitions((definitions[0], definitions[1], different))
    assert object_ref(definitions[0]).sha256 == definitions[0].content_sha256
