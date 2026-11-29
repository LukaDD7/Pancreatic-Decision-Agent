from __future__ import annotations

import pytest

from pancreatic_agent.contracts.pdac_v21.common import ActorType
from pancreatic_agent.contracts.pdac_v21.experiments import (
    FeedbackClaim,
    FeedbackContentEntry,
    FeedbackInputManifest,
    FeedbackKind,
    LocalRepairAttempt,
    VerificationRecord,
)
from pancreatic_agent.sequential.contracts import canonical_sha256, seal
from pancreatic_agent.sequential.critic import (
    CriticVerificationError,
    require_supported_verification,
    unique_verified_claims,
    validate_independent_verification,
)
from pancreatic_agent.sequential.feedback import (
    FeedbackInputError,
    deduplicate_claims,
    feedback_dedup_key,
    validate_feedback_pair,
)
from pancreatic_agent.sequential.repair import (
    IndependentRepairEvaluation,
    RepairError,
    apply_local_repair,
    evaluate_local_repair,
    patch_json_value,
)
from pancreatic_agent.sequential.replay import object_ref
from tests.sequential.helpers import artifact, make_object, producer
from tests.sequential.test_memory_decision import initial_state

VERIFIER = artifact("INDEPENDENT-VERIFIER")


def make_claim(*, condition="F0", path="/evidence/0/assertion_state", text="虚构事实主张",
               defect="WRONG-STATE", claim_id="CLAIM-1", kind="FACT", patient_id="P"):
    value = make_object(
        FeedbackClaim, claim_id,
        claim_id=claim_id, patient_id=patient_id, episode_id="EP-1", subject_ref=artifact("CP-1"),
        subject_object_id="ME-1", defect_type=defect, feedback_kind=FeedbackKind(kind), field_path=path,
        claim=text, evidence_refs=(artifact("CLAIM-EVIDENCE"),),
        expected_local_change="修正该字段", critic_version="CRITIC-V1",
        critic_input_sha256=canonical_sha256(text), condition=condition, dedup_key="TEMP",
        producer=producer(ActorType.MODEL, actor_id="learning-critic"))
    return seal(value.model_copy(update={"dedup_key": feedback_dedup_key(value), "content_sha256": None}))


def make_verification(claim, *, status="SUPPORTED", verifier_producer=None, verifier_type="INDEPENDENT_PROGRAM"):
    return make_object(
        VerificationRecord, "VERIFY-" + claim.claim_id + "-" + status,
        claim_ref=object_ref(claim), status=status, verifier_type=verifier_type,
        verifier_ref=VERIFIER, reference_ref=artifact("INDEPENDENT-REFERENCE"),
        reason="虚构独立核验依据", evidence_refs=(artifact("VERIFICATION-EVIDENCE"),),
        blinded_to_critic_rationale=True,
        producer=verifier_producer or producer(ActorType.PROGRAM, actor_id="independent-verifier"))


def manifest(condition, *, content=None, alignments=(), session="SESSION-F1", judgment="JUDGMENT-F1"):
    entries = content if content is not None else (
        FeedbackContentEntry(content_id="SOURCE-1", content_type="SOURCE_SEGMENT",
                             content_sha256=canonical_sha256("虚构共同原文"), source_ref=artifact("SOURCE-1")),
        FeedbackContentEntry(content_id="OUTPUT-1", content_type="OUTPUT_FIELD",
                             content_sha256=canonical_sha256("虚构输出"), source_ref=None),
    )
    return make_object(
        FeedbackInputManifest, "MANIFEST-" + condition,
        patient_id="P", transition_ref=artifact("TRANSITION-1"), condition=condition,
        common_content=entries, alignment_entries=alignments, session_namespace=session,
        preliminary_judgment_ref=artifact(judgment))


def test_f1_f2_common_content_exact_and_f2_only_adds_traceable_relations():
    first = manifest("F1")
    second = manifest("F2", alignments=(("SOURCE-1", "OUTPUT-1"),), session="SESSION-F2",
                      judgment="JUDGMENT-F2")
    equivalence = validate_feedback_pair(first, second)
    assert equivalence.common_content_sha256 != equivalence.alignment_sha256
    with pytest.raises(FeedbackInputError, match="ALIGNMENT_REFERENCES"):
        validate_feedback_pair(first, manifest(
            "F2", alignments=(("SOURCE-1", "EXTRA-REFERENCE"),), session="SESSION-F2",
            judgment="JUDGMENT-F2"))
    extra = (*first.common_content, FeedbackContentEntry(
        content_id="EXTRA", content_type="FACT_ATTRIBUTE", content_sha256=canonical_sha256("额外事实"),
        source_ref=None))
    with pytest.raises(FeedbackInputError, match="COMMON_CONTENT_NOT_IDENTICAL"):
        validate_feedback_pair(first, manifest(
            "F2", content=extra, session="SESSION-F2", judgment="JUDGMENT-F2"))
    with pytest.raises(FeedbackInputError, match="PRELIMINARY_JUDGMENT"):
        validate_feedback_pair(first, manifest("F2", session="SESSION-F2", judgment="JUDGMENT-F1"))


def test_critic_cannot_self_verify_and_clinical_claim_requires_clinical_verifier():
    claim = make_claim()
    record = make_verification(claim)
    validate_independent_verification(
        claim, record, permitted_verifier_refs=(VERIFIER,), require_blinded_verifier=True)
    self_record = make_verification(
        claim, verifier_producer=producer(ActorType.MODEL, actor_id="learning-critic"))
    with pytest.raises(CriticVerificationError, match="ACTOR_MUST_DIFFER"):
        validate_independent_verification(
            claim, self_record, permitted_verifier_refs=(VERIFIER,), require_blinded_verifier=True)
    clinical = make_claim(claim_id="CLAIM-CLINICAL", kind="CLINICAL_EVALUATION")
    clinical_record = make_verification(clinical)
    with pytest.raises(CriticVerificationError, match="CLINICAL_EVALUATION_REQUIRES"):
        validate_independent_verification(
            clinical, clinical_record, permitted_verifier_refs=(VERIFIER,), require_blinded_verifier=True)
    undetermined = make_verification(claim, status="UNDETERMINED")
    with pytest.raises(CriticVerificationError, match="ONLY_SUPPORTED"):
        require_supported_verification(
            claim, undetermined, permitted_verifier_refs=(VERIFIER,), require_blinded_verifier=True)


def test_dedup_preserves_originals_conditions_and_flags_dictionary_collision():
    first = make_claim(text="同一主张措辞一")
    duplicate = make_claim(text="同一主张措辞二", claim_id="CLAIM-2")
    other_condition = make_claim(condition="F1", claim_id="CLAIM-F1")
    groups = deduplicate_claims((first, duplicate, other_condition))
    assert len(groups) == 2
    f0 = next(item for item in groups if item.condition == "F0")
    assert len(f0.original_claim_refs) == 2 and f0.dictionary_review_required
    with pytest.raises(CriticVerificationError, match="DICTIONARY_REVIEW"):
        unique_verified_claims(
            ((first, make_verification(first)), (duplicate, make_verification(duplicate))),
            condition="F0", permitted_verifier_refs=(VERIFIER,), require_blinded_verifier=True)


def repair_setup(*, evaluation_status=True, preserved=True, claim=None, verification=None):
    _, release, _, _, memory, _ = initial_state()
    claim = claim or make_claim()
    verification = verification or make_verification(claim)
    path = "/evidence/0/assertion_state"
    patch = ((path, patch_json_value("NEGATIVE")),)
    applied = apply_local_repair(
        memory, release, claim, verification,
        allowed_field_paths=(path,), patch=patch,
        permitted_verifier_refs=(VERIFIER,), require_blinded_verifier=True,
        producer=producer(ActorType.PROGRAM, actor_id="repair-service"),
        created_at="2026-11-29T03:00:00Z")
    evaluation_ref = artifact("REPAIR-EVALUATION") if evaluation_status is not None else None
    attempt = make_object(
        LocalRepairAttempt, "REPAIR-ATTEMPT",
        patient_id="P", verification_ref=object_ref(verification), original_output_ref=object_ref(memory),
        allowed_field_paths=(path,), patch=patch,
        unchanged_content_sha256=applied.unchanged_content_sha256,
        fixed_input_ref=object_ref(release), rerun_config_ref=artifact("RERUN-CONFIG"),
        repaired_output_ref=object_ref(applied.repaired), independent_evaluation_ref=evaluation_ref,
        defect_corrected=evaluation_status, acceptable_plan_preserved=preserved,
        producer=producer(ActorType.PROGRAM, actor_id="repair-service"), created_at="2026-11-29T03:00:00Z")
    evaluation = IndependentRepairEvaluation(
        evaluation_ref=evaluation_ref, evaluator_actor_id="independent-plan-evaluator",
        evaluator_actor_type=ActorType.INDEPENDENT_HUMAN,
        defect_corrected=evaluation_status, acceptable_plan_preserved=preserved,
        plan_reference_ref=artifact("PLAN-REFERENCE")) if evaluation_status is not None else None
    return memory, release, claim, verification, applied, attempt, evaluation


def test_local_repair_preserves_original_fixed_input_and_requires_both_independent_success_conditions():
    memory, release, claim, verification, applied, attempt, evaluation = repair_setup()
    outcome = evaluate_local_repair(
        attempt, memory, release, claim, verification,
        permitted_verifier_refs=(VERIFIER,), require_blinded_verifier=True, evaluation=evaluation)
    assert outcome.status == "FULL_SUCCESS" and outcome.clinical_success_claim_permitted
    assert memory.evidence[0].assertion_state == "POSITIVE"
    assert applied.repaired.evidence[0].assertion_state == "NEGATIVE"
    assert applied.repaired.input_packet_hash == memory.input_packet_hash
    assert applied.repaired.parent_revision_id == memory.revision_id
    assert len(applied.repaired.update_log) == len(memory.update_log) + 1
    _, _, _, _, _, technical_attempt, _ = repair_setup(preserved=None)
    technical_evaluation = IndependentRepairEvaluation(
        evaluation_ref=artifact("REPAIR-EVALUATION"), evaluator_actor_id="independent-plan-evaluator",
        evaluator_actor_type=ActorType.INDEPENDENT_HUMAN, defect_corrected=True,
        acceptable_plan_preserved=None, plan_reference_ref=None)
    technical = evaluate_local_repair(
        technical_attempt, memory, release, claim, verification,
        permitted_verifier_refs=(VERIFIER,), require_blinded_verifier=True, evaluation=technical_evaluation)
    assert technical.status == "TECHNICAL_ONLY" and not technical.clinical_success_claim_permitted


def test_reg021_corrected_defect_with_disrupted_acceptable_plan_is_a_failure():
    memory, release, claim, verification, _, attempt, evaluation = repair_setup(preserved=False)
    outcome = evaluate_local_repair(
        attempt, memory, release, claim, verification,
        permitted_verifier_refs=(VERIFIER,), require_blinded_verifier=True, evaluation=evaluation)
    assert outcome.status == "CORRECT_PLAN_DISRUPTED"
    assert not outcome.clinical_success_claim_permitted


def test_local_repair_rejects_source_identity_and_outside_allowlist_changes():
    _, release, _, _, memory, _ = initial_state()
    claim = make_claim(path="/evidence/0/exact_quote")
    verification = make_verification(claim)
    with pytest.raises(RepairError, match="OUTSIDE_ALLOWLIST"):
        apply_local_repair(
            memory, release, claim, verification,
            allowed_field_paths=("/evidence/0/assertion_state",),
            patch=(("/evidence/0/exact_quote", patch_json_value("越权原文")),),
            permitted_verifier_refs=(VERIFIER,), require_blinded_verifier=True,
            producer=producer(ActorType.PROGRAM, actor_id="repair-service"),
            created_at="2026-11-29T03:00:00Z")
    with pytest.raises(RepairError, match="CITATION_NOT_EXACT"):
        apply_local_repair(
            memory, release, claim, verification,
            allowed_field_paths=("/evidence/0/exact_quote",),
            patch=(("/evidence/0/exact_quote", patch_json_value("越权原文")),),
            permitted_verifier_refs=(VERIFIER,), require_blinded_verifier=True,
            producer=producer(ActorType.PROGRAM, actor_id="repair-service"),
            created_at="2026-11-29T03:00:00Z")
    identity_claim = make_claim(path="/beliefs/0/belief_id")
    identity_verification = make_verification(identity_claim)
    with pytest.raises(RepairError, match="STABLE_OBJECT_IDENTITY"):
        apply_local_repair(
            memory, release, identity_claim, identity_verification,
            allowed_field_paths=("/beliefs/0/belief_id",),
            patch=(("/beliefs/0/belief_id", patch_json_value("B-NEW")),),
            permitted_verifier_refs=(VERIFIER,), require_blinded_verifier=True,
            producer=producer(ActorType.PROGRAM, actor_id="repair-service"),
            created_at="2026-11-29T03:00:00Z")
