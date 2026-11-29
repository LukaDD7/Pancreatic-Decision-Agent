from __future__ import annotations

from pancreatic_agent.contracts.pdac_v21.common import ActorType, ArtifactRef
from pancreatic_agent.contracts.pdac_v21.experiments import (
    FeedbackClaim,
    VerificationRecord,
)

from .contracts import verify_sealed
from .feedback import validate_feedback_claim
from .replay import object_ref


class CriticVerificationError(PermissionError):
    pass


def validate_independent_verification(
    claim: FeedbackClaim,
    record: VerificationRecord,
    *,
    permitted_verifier_refs: tuple[ArtifactRef, ...],
    require_blinded_verifier: bool,
) -> None:
    validate_feedback_claim(claim)
    verify_sealed(record)
    if record.claim_ref != object_ref(claim):
        raise CriticVerificationError("VERIFICATION_CLAIM_REVISION_MISMATCH")
    if record.verifier_ref not in permitted_verifier_refs:
        raise CriticVerificationError("VERIFIER_NOT_INDEPENDENTLY_AUTHORIZED")
    if record.verifier_ref == object_ref(claim) or record.verifier_ref.artifact_id == claim.critic_version:
        raise CriticVerificationError("LEARNING_CRITIC_CANNOT_VERIFY_OWN_CLAIM")
    if record.producer.actor_id == claim.producer.actor_id:
        raise CriticVerificationError("VERIFICATION_ACTOR_MUST_DIFFER_FROM_CRITIC")
    if require_blinded_verifier and not record.blinded_to_critic_rationale:
        raise CriticVerificationError("REQUIRED_VERIFIER_BLINDNESS_NOT_ATTESTED")
    if record.verifier_type == "INDEPENDENT_PROGRAM" and record.producer.actor_type != ActorType.PROGRAM:
        raise CriticVerificationError("PROGRAM_VERIFIER_ACTOR_TYPE_MISMATCH")
    if record.verifier_type == "INDEPENDENT_HUMAN" and record.producer.actor_type != ActorType.INDEPENDENT_HUMAN:
        raise CriticVerificationError("HUMAN_VERIFIER_ACTOR_TYPE_MISMATCH")
    if claim.feedback_kind.value == "CLINICAL_EVALUATION" and record.verifier_type == "INDEPENDENT_PROGRAM":
        raise CriticVerificationError("CLINICAL_EVALUATION_REQUIRES_CLINICAL_REFERENCE_OR_INDEPENDENT_HUMAN")
    if not record.evidence_refs:
        raise CriticVerificationError("VERIFICATION_REQUIRES_INDEPENDENT_EVIDENCE")


def require_supported_verification(
    claim: FeedbackClaim,
    record: VerificationRecord,
    *,
    permitted_verifier_refs: tuple[ArtifactRef, ...],
    require_blinded_verifier: bool,
) -> None:
    validate_independent_verification(
        claim, record,
        permitted_verifier_refs=permitted_verifier_refs,
        require_blinded_verifier=require_blinded_verifier,
    )
    if record.status != "SUPPORTED":
        raise CriticVerificationError("ONLY_SUPPORTED_VERIFICATION_CAN_DRIVE_DETERMINISTIC_REPAIR_OR_LEARNING")


def unique_verified_claims(
    claims_and_records: tuple[tuple[FeedbackClaim, VerificationRecord], ...],
    *,
    condition: str,
    permitted_verifier_refs: tuple[ArtifactRef, ...],
    require_blinded_verifier: bool,
) -> tuple[FeedbackClaim, ...]:
    supported: dict[str, FeedbackClaim] = {}
    for claim, record in claims_and_records:
        validate_independent_verification(
            claim, record,
            permitted_verifier_refs=permitted_verifier_refs,
            require_blinded_verifier=require_blinded_verifier,
        )
        if claim.condition != condition or record.status != "SUPPORTED":
            continue
        previous = supported.get(claim.dedup_key)
        if previous is not None and previous != claim:
            raise CriticVerificationError("DEDUP_KEY_CONTAINS_DISTINCT_SUPPORTED_CLAIMS_REQUIRES_DICTIONARY_REVIEW")
        supported[claim.dedup_key] = claim
    return tuple(supported[key] for key in sorted(supported))
