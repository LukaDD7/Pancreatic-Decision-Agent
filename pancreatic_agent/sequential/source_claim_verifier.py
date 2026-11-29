from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from pancreatic_agent.contracts.pdac_v21.common import ActorType, ArtifactRef, Producer
from pancreatic_agent.contracts.pdac_v21.experiments import (
    FeedbackClaim,
    VerificationRecord,
)
from pancreatic_agent.sequential.contracts import canonical_sha256, seal
from pancreatic_agent.sequential.critic import validate_independent_verification
from pancreatic_agent.sequential.feedback import validate_feedback_claim
from pancreatic_agent.sequential.replay import object_ref

POLICY = 'PDAC21_LITERAL_SOURCE_CLAIM_VERIFIER_1'


@dataclass(frozen=True)
class LiteralVerification:
    record: VerificationRecord | None
    pending_reason: str | None
    verifier_ref: ArtifactRef


def verify_literal_source_claim(claim: FeedbackClaim, request, call, *, source_reader, code_commit, created_at):
    """Verify only a typed literal predicate, without reading the Critic's rationale."""
    validate_feedback_claim(claim)
    source_hash = canonical_sha256({'policy': POLICY, 'source': Path(__file__).read_text()})
    verifier = ArtifactRef(artifact_id=POLICY, revision_id='1', sha256=source_hash,
                           hash_domain='CANONICAL_JSON_SHA256', media_type='application/json')
    if claim.feedback_kind.value != 'FACT' or claim.defect_type not in {
            'QUOTE_NOT_VERBATIM', 'UNKNOWN_CITATION_ID'}:
        return LiteralVerification(None, 'REQUIRES_INDEPENDENT_CLINICAL_OR_SEMANTIC_VERIFICATION', verifier)
    visible = json.loads(request.messages[1].content)
    if claim.critic_input_sha256 != canonical_sha256(visible) or call.status != 'SUCCESS':
        raise ValueError('SOURCE_VERIFIER_CRITIC_INPUT_BINDING_MISMATCH')
    if call.request_sha256 != canonical_sha256(request.model_dump(mode='json')):
        raise ValueError('SOURCE_VERIFIER_REQUEST_HASH_MISMATCH')
    raw = next((body for body in call.parsed_json['claims']
                if claim.claim_id.endswith('-' + body['claim_id'])), None)
    if raw is None:
        raise ValueError('SOURCE_VERIFIER_RAW_CLAIM_NOT_FOUND')
    atoms = {row['content_id']: row for row in visible['content']}
    target = atoms.get(raw['target_content_id'])
    if target is None or target['group'] not in {'E', 'LOCAL-E'} or target['object_key'] != claim.subject_object_id:
        return LiteralVerification(None, 'TYPED_LITERAL_CLAIM_TARGET_IS_NOT_MODEL_EVIDENCE', verifier)
    body = target['content']
    parent = source_reader(ArtifactRef(**target['source_ref']))
    if body not in parent.get('evidence', []):
        raise ValueError('SOURCE_VERIFIER_TARGET_DIFFERS_FROM_LOCKED_MEMORY')
    citations = {row['content']['citation_id']: row for row in atoms.values()
                 if row['side'] == target['side'] and row['group'] == 'SOURCE' and row['source_ref']}
    citation = citations.get(body['permitted_citation_id'])
    if claim.defect_type == 'QUOTE_NOT_VERBATIM' and citation is None:
        return LiteralVerification(None, 'MISSING_CITATION_CANNOT_ESTABLISH_QUOTE_MISMATCH', verifier)
    if citation and source_reader(ArtifactRef(**citation['source_ref'])) != citation['content']:
        raise ValueError('SOURCE_VERIFIER_CITATION_DIFFERS_FROM_SAVED_SOURCE')
    if claim.defect_type == 'UNKNOWN_CITATION_ID':
        supported = citation is None
    else:
        assert citation is not None
        supported = not body['exact_quote'] or body['exact_quote'] not in citation['content']['exact_quote']
    evidence_refs = [ArtifactRef(**target['source_ref'])]
    if citation:
        evidence_refs.append(ArtifactRef(**citation['source_ref']))
    else:
        evidence_refs.extend(ArtifactRef(**row['source_ref']) for row in citations.values())
    record = seal(VerificationRecord(
        object_id='LITERAL-VERIFICATION-' + claim.claim_id, revision_id='1', parent_revision_id=None,
        created_at=created_at, producer=Producer(actor_type=ActorType.PROGRAM,
            actor_id='independent-literal-source-verifier', run_id=None, code_commit=code_commit,
            model=None, prompt_sha256=None, config_sha256=source_hash), input_bindings=(),
        claim_ref=object_ref(claim), status='SUPPORTED' if supported else 'REFUTED',
        verifier_type='INDEPENDENT_PROGRAM', verifier_ref=verifier,
        reference_ref=evidence_refs[-1],
        reason=('Exact membership/contiguous-substring predicate for the typed defect code. '
                'Only the same-side permitted citation catalog and locked model evidence were checked; '
                'no clinical interpretation or actual available_at certification is made.'),
        evidence_refs=tuple(evidence_refs), blinded_to_critic_rationale=True, data_origin=claim.data_origin))
    validate_independent_verification(claim, record, permitted_verifier_refs=(verifier,),
                                      require_blinded_verifier=True)
    return LiteralVerification(record, None, verifier)
