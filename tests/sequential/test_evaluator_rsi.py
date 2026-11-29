from __future__ import annotations

import pytest

from pancreatic_agent.contracts.pdac_v21.common import ActorType
from pancreatic_agent.contracts.pdac_v21.experiments import (
    DatasetAssignment,
    EvaluatorRelease,
    LearningUnit,
    StrategyPatch,
)
from pancreatic_agent.sequential.contracts import seal
from pancreatic_agent.sequential.evaluator import (
    EvaluatorPrediction,
    EvaluatorReleaseError,
    EvaluatorThresholds,
    EvaluatorVerificationLedger,
    assess_evaluator,
    assessment_content_hash,
    patient_set_hash,
    validate_evaluator_release,
)
from pancreatic_agent.sequential.replay import object_ref
from pancreatic_agent.sequential.rsi import (
    AcceptanceEvaluation,
    LearningAuthorization,
    RSIError,
    RSITrajectoryPlan,
    StrategyLifecycle,
    build_acceptance_receipt,
    decide_acceptance,
    learning_authorization_hash,
    validate_learning_unit,
    validate_rsi_pair,
    validate_strategy_patch,
)
from tests.sequential.helpers import artifact, make_object, producer
from tests.sequential.test_feedback_repair import (
    VERIFIER,
    make_claim,
    make_verification,
)

THRESHOLD_REF = artifact("EVALUATOR-THRESHOLDS")
THRESHOLDS = EvaluatorThresholds(0.8, 0.1, 0.1, 1.0)
CALIBRATION = ("P-CAL-1",)
VERIFICATION = ("P-VER-1", "P-VER-2")


def assignment(patient_id, dataset, role=None):
    return make_object(DatasetAssignment, "ASSIGN-" + patient_id,
                       patient_id=patient_id, dataset=dataset, calibration_role=role,
                       assigned_by_ref=artifact("SPLIT"))


def assignments():
    return (assignment(CALIBRATION[0], "D_cal", "CALIBRATION"),
            *(assignment(item, "D_cal", "INDEPENDENT_VERIFICATION") for item in VERIFICATION))


def assessment(*, failing=False, with_thresholds=True):
    rows = (
        EvaluatorPrediction("OUT-1", VERIFICATION[0],
                            "UNACCEPTABLE" if failing else "ACCEPTABLE", "ACCEPTABLE"),
        EvaluatorPrediction("OUT-2", VERIFICATION[1],
                            "ACCEPTABLE" if failing else "UNACCEPTABLE", "UNACCEPTABLE"),
    )
    return assess_evaluator(
        rows, expected_patient_ids=VERIFICATION,
        thresholds=THRESHOLDS if with_thresholds else None,
        thresholds_ref=THRESHOLD_REF if with_thresholds else None)


def evaluator_release(*, failing=False, with_thresholds=True, prompt="PROMPT-1"):
    result = assessment(failing=failing, with_thresholds=with_thresholds)
    passed = result.passed_thresholds is True
    result_ref = artifact("VERIFICATION-RESULT-" + prompt,
                          sha256=assessment_content_hash(result))
    release = make_object(
        EvaluatorRelease, "EVALUATOR-" + prompt,
        evaluator_id="EVAL-1", rubric_ref=artifact("RUBRIC"), model="synthetic-evaluator",
        prompt_ref=artifact(prompt), tool_allowlist=(), action_mapping_ref=artifact("ACTION-MAP"),
        calibration_patient_set_sha256=patient_set_hash(CALIBRATION),
        verification_patient_set_sha256=patient_set_hash(VERIFICATION),
        preregistered_thresholds_ref=THRESHOLD_REF if with_thresholds else None,
        calibration_result_ref=artifact("CALIBRATION-RESULT"),
        independent_verification_result_ref=result_ref,
        status="FROZEN" if passed else "VERIFICATION_FAILED" if with_thresholds else "CALIBRATING",
        clinical_proxy_release=passed, allowed_scope="D_accept synthetic only")
    return release, result


def test_evaluator_metrics_and_single_use_exact_release_verification_ledger():
    release, result = evaluator_release()
    assert result.agreement.value == 1
    assert result.false_acceptance.value == result.false_rejection.value == 0
    assert result.passed_thresholds is True
    ledger = EvaluatorVerificationLedger()
    validate_evaluator_release(
        release, assignments=assignments(), calibration_patient_ids=CALIBRATION,
        verification_patient_ids=VERIFICATION, calibration_result_ref=artifact("CALIBRATION-RESULT"),
        verification_result=result, thresholds=THRESHOLDS, ledger=ledger, record_verification=True)
    validate_evaluator_release(
        release, assignments=assignments(), calibration_patient_ids=CALIBRATION,
        verification_patient_ids=VERIFICATION, calibration_result_ref=artifact("CALIBRATION-RESULT"),
        verification_result=result, thresholds=THRESHOLDS, ledger=ledger, record_verification=False)
    changed_release, changed_result = evaluator_release(prompt="PROMPT-2")
    with pytest.raises(EvaluatorReleaseError, match="ALREADY_USED"):
        validate_evaluator_release(
            changed_release, assignments=assignments(), calibration_patient_ids=CALIBRATION,
            verification_patient_ids=VERIFICATION, calibration_result_ref=artifact("CALIBRATION-RESULT"),
            verification_result=changed_result, thresholds=THRESHOLDS, ledger=ledger,
            record_verification=True)


def test_unfrozen_thresholds_or_failed_verification_cannot_release_clinical_proxy():
    release, result = evaluator_release(with_thresholds=False)
    assert not release.clinical_proxy_release and result.passed_thresholds is None
    validate_evaluator_release(
        release, assignments=assignments(), calibration_patient_ids=CALIBRATION,
        verification_patient_ids=VERIFICATION, calibration_result_ref=artifact("CALIBRATION-RESULT"),
        verification_result=result, thresholds=None, ledger=EvaluatorVerificationLedger(),
        record_verification=True)
    failed, failed_result = evaluator_release(failing=True)
    assert failed.status == "VERIFICATION_FAILED" and not failed.clinical_proxy_release
    assert failed_result.false_acceptance.value == failed_result.false_rejection.value == 1
    tampered = seal(failed.model_copy(update={"clinical_proxy_release": True, "content_sha256": None}))
    with pytest.raises(EvaluatorReleaseError, match="DOES_NOT_MATCH"):
        validate_evaluator_release(
            tampered, assignments=assignments(), calibration_patient_ids=CALIBRATION,
            verification_patient_ids=VERIFICATION, calibration_result_ref=artifact("CALIBRATION-RESULT"),
            verification_result=failed_result, thresholds=THRESHOLDS,
            ledger=EvaluatorVerificationLedger(), record_verification=True)


def learning_unit(condition="F0", *, patient_id="P-EVO", transferable="通用修复规则，不含病例事实"):
    claim = make_claim(condition=condition, claim_id="CLAIM-" + condition + "-" + patient_id,
                       patient_id=patient_id)
    record = make_verification(claim)
    unit = make_object(
        LearningUnit, "UNIT-" + condition + "-" + patient_id,
        learning_unit_id="LU-" + condition + "-" + patient_id, source_dataset="D_evo",
        supported_verification_refs=(object_ref(record),), problem_pattern="虚构通用问题模式",
        evidence_scope="获准独立核验范围", transferable_rule=transferable,
        patient_fact_refs=(object_ref(claim), object_ref(record)),
        producer=producer(ActorType.PROGRAM, actor_id="rsi-modifier"))
    authorization = LearningAuthorization(
        authorization_ref=artifact("LEARNING-APPROVAL"), approver_actor_id="independent-approver",
        approver_actor_type=ActorType.INDEPENDENT_HUMAN, patient_facts_excluded_attested=True)
    authorization = LearningAuthorization(
        authorization_ref=artifact("LEARNING-APPROVAL", sha256=learning_authorization_hash(unit, authorization)),
        approver_actor_id=authorization.approver_actor_id,
        approver_actor_type=authorization.approver_actor_type,
        patient_facts_excluded_attested=True)
    return unit, claim, record, authorization


def test_learning_unit_only_d_evo_supported_authorized_and_s_single_has_no_longitudinal_feedback():
    unit, claim, record, authorization = learning_unit()
    validate_learning_unit(
        unit, ((claim, record),), assignments=(assignment("P-EVO", "D_evo"),),
        consumer_condition="S_single", permitted_verifier_refs=(VERIFIER,),
        require_blinded_verifier=True, authorization=authorization)
    longitudinal, long_claim, long_record, long_auth = learning_unit(condition="F1")
    with pytest.raises(RSIError, match="S_SINGLE_CANNOT_READ_LONGITUDINAL"):
        validate_learning_unit(
            longitudinal, ((long_claim, long_record),),
            assignments=(assignment("P-EVO", "D_evo"),), consumer_condition="S_single",
            permitted_verifier_refs=(VERIFIER,), require_blinded_verifier=True,
            authorization=long_auth)
    with pytest.raises(RSIError, match="MUST_BE_D_EVO"):
        validate_learning_unit(
            unit, ((claim, record),), assignments=(assignment("P-EVO", "D_transfer"),),
            consumer_condition="S_long", permitted_verifier_refs=(VERIFIER,),
            require_blinded_verifier=True, authorization=authorization)
    leaked, leaked_claim, leaked_record, leaked_auth = learning_unit(transferable="患者P-EVO的答案")
    with pytest.raises(RSIError, match="IDENTIFIER_IN_TRANSFERABLE_RULE"):
        validate_learning_unit(
            leaked, ((leaked_claim, leaked_record),),
            assignments=(assignment("P-EVO", "D_evo"),), consumer_condition="S_long",
            permitted_verifier_refs=(VERIFIER,), require_blinded_verifier=True,
            authorization=leaked_auth)


PARENT = artifact("SYSTEM-S0")
DIFF = """--- a/prompts/system.txt
+++ b/prompts/system.txt
@@ -1 +1 @@
-old
+new
"""


def strategy_patch():
    unit, _, _, _ = learning_unit()
    return make_object(
        StrategyPatch, "PATCH-1", patch_id="PATCH-1", parent_system_ref=PARENT,
        target_component="PROMPT", allowed_paths=("prompts/system.txt",), actual_diff=DIFF,
        learning_unit_ids=(unit.learning_unit_id,), hypothesis="虚构改善假设", budget=10,
        regression_risks=("虚构非目标退化",), status="PROPOSED"), unit


def test_patch_allowlist_parent_and_append_only_accept_rollback_restore_exact_hash():
    patch, unit = strategy_patch()
    validate_strategy_patch(
        patch, current_system_ref=PARENT, learning_units=(unit,),
        approved_paths=("prompts/system.txt",), actual_changed_paths=("prompts/system.txt",))
    with pytest.raises(RSIError, match="PARENT_SYSTEM_MISMATCH"):
        validate_strategy_patch(
            patch, current_system_ref=artifact("OTHER-PARENT"), learning_units=(unit,),
            approved_paths=("prompts/system.txt",), actual_changed_paths=("prompts/system.txt",))
    forbidden = seal(patch.model_copy(update={
        "allowed_paths": ("references/locked.json",),
        "actual_diff": DIFF.replace("prompts/system.txt", "references/locked.json"),
        "content_sha256": None}))
    with pytest.raises(RSIError, match="ALLOWLIST_NOT_APPROVED"):
        validate_strategy_patch(
            forbidden, current_system_ref=PARENT, learning_units=(unit,),
            approved_paths=("prompts/system.txt",), actual_changed_paths=("references/locked.json",))
    lifecycle = StrategyLifecycle()
    lifecycle.register(patch)
    built = lifecycle.transition("PATCH-1", "BUILT", evidence_ref=artifact("BUILT"),
                                 producer=producer(), created_at="2026-11-29T01:00:00Z")
    gated = lifecycle.transition("PATCH-1", "HARD_GATE_PASSED", evidence_ref=artifact("HARD-GATE"),
                                 producer=producer(), created_at="2026-11-29T02:00:00Z")
    evaluated = lifecycle.transition("PATCH-1", "ACCEPTANCE_EVALUATED", evidence_ref=artifact("EVALUATED"),
                                     producer=producer(), created_at="2026-11-29T03:00:00Z")
    release, _ = evaluator_release()
    evaluation = AcceptanceEvaluation(
        True, True, True, (("non_target_drop", 0.0),), (("non_target_drop", 0.01),),
        artifact("DEGRADATION-BOUNDS"))
    receipt = build_acceptance_receipt(
        evaluated, evaluation, release, task_matrix_ref=artifact("TASK-MATRIX"),
        target_check_ref=artifact("TARGET"), non_target_check_ref=artifact("NON-TARGET"),
        safety_check_ref=artifact("SAFETY"), producer=producer(), created_at="2026-11-29T04:00:00Z")
    assert receipt.decision == "ACCEPT" and not receipt.returned_to_modifier
    accepted = lifecycle.transition(
        "PATCH-1", "ACCEPTED", evidence_ref=artifact("ACCEPTED"), acceptance_receipt=receipt,
        producer=producer(), created_at="2026-11-29T05:00:00Z")
    rolled_back = lifecycle.transition(
        "PATCH-1", "ROLLED_BACK", evidence_ref=artifact("ROLLBACK"), restored_system_ref=PARENT,
        producer=producer(), created_at="2026-11-29T06:00:00Z")
    assert accepted.status == "ACCEPTED" and rolled_back.status == "ROLLED_BACK"
    assert len(lifecycle.history) == 5
    assert built.parent_revision_id == patch.revision_id
    assert gated.parent_revision_id == built.revision_id


def test_acceptance_without_frozen_evaluator_is_technical_only_and_hard_failure_rejects():
    patch, _ = strategy_patch()
    evaluation = AcceptanceEvaluation(True, True, True)
    assert decide_acceptance(evaluation, None).decision == "TECHNICAL_ONLY"
    release, _ = evaluator_release()
    incomplete = AcceptanceEvaluation(True, True, True, (("drop", 0.0),), None, None)
    assert decide_acceptance(incomplete, release).decision == "TECHNICAL_ONLY"
    failed = AcceptanceEvaluation(True, False, True)
    assert decide_acceptance(failed, release).decision == "REJECT"
    nan_evaluation = AcceptanceEvaluation(
        True, True, True, (("drop", float("nan")),), (("drop", 0.1),), artifact("BOUNDS"))
    with pytest.raises(RSIError, match="FINITE"):
        decide_acceptance(nan_evaluation, release)
    assert patch.status == "PROPOSED"


def test_rsi_pair_has_common_s0_patients_opportunities_budget_and_independent_seeds():
    long = RSITrajectoryPlan("LONG-1", "S_long", PARENT, ("P-1", "P-2"), 4, 3, 1000, 11, ("LU-1",))
    single = RSITrajectoryPlan("SINGLE-1", "S_single", PARENT, ("P-2", "P-1"), 4, 3, 1000, 12, ("LU-0",))
    validate_rsi_pair(long, single)
    mismatched = RSITrajectoryPlan("SINGLE-2", "S_single", PARENT, ("P-1", "P-2"), 3, 3, 1000, 13, ())
    with pytest.raises(RSIError, match="COMMON_S0"):
        validate_rsi_pair(long, mismatched)
