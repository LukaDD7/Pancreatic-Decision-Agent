from __future__ import annotations

from dataclasses import dataclass

from pancreatic_agent.contracts.pdac_v21.experiments import (
    FeedbackClaim,
    FeedbackInputManifest,
)

from .contracts import canonical_sha256, verify_sealed
from .replay import object_ref


class FeedbackInputError(ValueError):
    pass


@dataclass(frozen=True)
class FeedbackEquivalence:
    common_content_sha256: str
    alignment_sha256: str
    transition_id: str


def validate_feedback_pair(first: FeedbackInputManifest, second: FeedbackInputManifest) -> FeedbackEquivalence:
    verify_sealed(first)
    verify_sealed(second)
    if first.condition != "F1" or second.condition != "F2":
        raise FeedbackInputError("REPRESENTATION_COMPARISON_REQUIRES_F1_AND_F2")
    if first.patient_id != second.patient_id or first.transition_ref != second.transition_ref:
        raise FeedbackInputError("FEEDBACK_CONDITIONS_NOT_FOR_SAME_TRANSITION")
    if first.common_content != second.common_content:
        raise FeedbackInputError("F1_F2_COMMON_CONTENT_NOT_IDENTICAL")
    if first.alignment_entries:
        raise FeedbackInputError("F1_CANNOT_CONTAIN_GLOBAL_ALIGNMENT")
    content_ids = [item.content_id for item in first.common_content]
    if len(content_ids) != len(set(content_ids)):
        raise FeedbackInputError("DUPLICATE_COMMON_CONTENT_ID")
    known = set(content_ids)
    for source_id, target_id in second.alignment_entries:
        if source_id not in known or target_id not in known:
            raise FeedbackInputError("F2_ALIGNMENT_REFERENCES_CONTENT_OUTSIDE_F1")
    if first.session_namespace == second.session_namespace:
        raise FeedbackInputError("FEEDBACK_CONDITIONS_REQUIRE_INDEPENDENT_SESSIONS")
    if first.preliminary_judgment_ref == second.preliminary_judgment_ref:
        raise FeedbackInputError("PRELIMINARY_JUDGMENT_CANNOT_BE_COPIED_ACROSS_CONDITIONS")
    return FeedbackEquivalence(
        common_content_sha256=canonical_sha256([
            item.model_dump(mode="json") for item in first.common_content
        ]),
        alignment_sha256=canonical_sha256(second.alignment_entries),
        transition_id=first.transition_ref.artifact_id,
    )


def feedback_dedup_key(claim: FeedbackClaim) -> str:
    verify_sealed(claim)
    return canonical_sha256({
        "patient_id": claim.patient_id,
        "episode_id": claim.episode_id,
        "subject_ref": claim.subject_ref.model_dump(mode="json"),
        "subject_object_id": claim.subject_object_id,
        "defect_type": claim.defect_type,
    })


def validate_feedback_claim(claim: FeedbackClaim) -> None:
    verify_sealed(claim)
    if claim.dedup_key != feedback_dedup_key(claim):
        raise FeedbackInputError("FEEDBACK_DEDUP_KEY_MISMATCH")
    if not claim.evidence_refs:
        raise FeedbackInputError("FEEDBACK_CLAIM_REQUIRES_EVIDENCE")


@dataclass(frozen=True)
class ClaimDedupGroup:
    condition: str
    dedup_key: str
    representative_ref: str
    original_claim_refs: tuple[str, ...]
    dictionary_review_required: bool


def deduplicate_claims(claims: tuple[FeedbackClaim, ...]) -> tuple[ClaimDedupGroup, ...]:
    groups: dict[tuple[str, str], list[FeedbackClaim]] = {}
    for claim in claims:
        validate_feedback_claim(claim)
        groups.setdefault((claim.condition, claim.dedup_key), []).append(claim)
    result = []
    for (condition, key), members in sorted(groups.items()):
        ordered = sorted(members, key=lambda item: (item.claim_id, item.revision_id, item.content_sha256))
        distinct_substance = {(item.field_path, item.claim, item.expected_local_change) for item in ordered}
        result.append(ClaimDedupGroup(
            condition=condition,
            dedup_key=key,
            representative_ref=object_ref(ordered[0]).sha256,
            original_claim_refs=tuple(object_ref(item).sha256 for item in ordered),
            dictionary_review_required=len(distinct_substance) > 1,
        ))
    return tuple(result)
