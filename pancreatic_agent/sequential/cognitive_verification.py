from __future__ import annotations

import json
from pathlib import Path

from pancreatic_agent.contracts.pdac_v21.common import ActorType, Producer
from pancreatic_agent.contracts.pdac_v21.experiments import VerificationRecord

from .cognitive_operations import SourcePermissions, read_revisions
from .contracts import canonical_sha256, seal
from .critic import validate_independent_verification
from .replay import object_ref

POLICY = 'PDAC21-cognitive-fact-verifier-v0'
LITERAL = {'QUOTE_NOT_VERBATIM', 'UNKNOWN_CITATION_ID'}
PROFILE = {'policy': POLICY, 'code_sha256': canonical_sha256(Path(__file__).read_text())}


def prior_permission_witnesses(harness, before, after, artifacts):
    """Find E additions whose exact source span was already in the prior allowed release."""
    scope = SourcePermissions(before.release, harness.get_snapshot(before.release.checkpoint_ref.artifact_id)['snapshot'],
                              harness.evidence_ledger(before.memory.patient_id))
    revisions = read_revisions(after.memory, artifacts.read)
    rows = {}
    for row in after.operation_execution['changes']:
        if row['component'] != 'E' or row['operation'] != 'ADD' or row['status'] != 'APPLIED':
            continue
        key = row['after_ref']['artifact_id']
        anchor = revisions[key].source
        rows[key] = {'operation_index': row['index'], 'evidence_change': row['evidence_change'],
                     'already_permitted': scope.status(anchor) == 'CURRENTLY_PERMITTED',
                     'source_version_ref': anchor.evidence_version_ref.model_dump(mode='json'),
                     'source_anchor_sha256': canonical_sha256(anchor.model_dump(mode='json'))}
    return rows


def verify_cognitive_claims(critic, case, claims, harness, before, after, episode_artifacts):
    """Verify typed assertions from the pinned inputs, without using the Critic's explanation."""
    request, call = critic.requests[0], critic.calls[0]
    visible = json.loads(request.messages[1].content)
    if call.status != 'SUCCESS' or call.request_sha256 != canonical_sha256(request.model_dump(mode='json')):
        raise ValueError('COGNITIVE_VERIFIER_REQUEST_BINDING_MISMATCH')
    raw = {critic.run_id + '-' + row['claim_id']: row for row in call.parsed_json['claims']}
    atoms = {item['content_id']: item for item in visible['content']}
    verifier = critic._store(PROFILE, POLICY)
    frames = {'BEFORE': before, 'AFTER': after}
    revisions = {side: read_revisions(frame.memory, episode_artifacts.read) for side, frame in frames.items()}
    witnesses = prior_permission_witnesses(harness, before, after, episode_artifacts) if critic.condition == 'F2' else {}
    results = []
    for claim in claims:
        if claim.critic_input_sha256 != canonical_sha256(visible):
            raise ValueError('COGNITIVE_VERIFIER_INPUT_MISMATCH')
        row = raw[claim.claim_id]
        target = atoms[row['target_content_id']]
        verified = None
        method = 'INDEPENDENT_CLINICAL_OR_SEMANTIC_REVIEW_REQUIRED'
        key, side = target['object_key'], target['side']
        proof = {'defect_type': claim.defect_type, 'source_side': side, 'subject': key}
        refs = [object_ref(frames[side].memory), object_ref(frames[side].release)]
        if (claim.feedback_kind.value == 'FACT' and claim.defect_type in LITERAL
                and target['group'] == 'E' and key in revisions[side]):
            revision = revisions[side][key]
            scope = SourcePermissions(frames[side].release, harness.get_snapshot(frames[side].release.checkpoint_ref.artifact_id)['snapshot'],
                                      harness.evidence_ledger(case.patient_id))
            source = harness.citation_catalog(case.patient_id).get(revision.source.citation_id)
            permitted = scope.permits(revision.source)
            quote = target['content']['exact_quote']
            proof.update(citation_in_catalog=source is not None, allowed_under_source_policy=permitted,
                         quote_matches_revision=quote == revision.source.exact_quote)
            if claim.defect_type == 'UNKNOWN_CITATION_ID':
                verified = source is None or not permitted
            elif source and permitted:
                verified = not quote or quote != revision.source.exact_quote or quote not in source.exact_quote
            method = 'EXACT_SOURCE_REFERENCE_AND_LITERAL'
            refs.append(revision.ref())
        if (claim.feedback_kind.value == 'TEMPORAL_RELATION' and claim.defect_type == 'SOURCE_ALREADY_PERMITTED'
                and target['group'] == 'E' and side == 'AFTER' and critic.condition == 'F2'):
            linked = [atoms[identity] for identity in row['evidence_content_ids']]
            witness = witnesses.get(key)
            if witness and all(any(item['side'] == name and item['group'] == 'SOURCE'
                                   and item['content']['evidence_version_ref'] == witness['source_version_ref']
                                   for item in linked) for name in frames):
                verified = witness['already_permitted'] and witness['evidence_change'] == 'NEW_OBSERVATION'
                method = 'PRIOR_EXACT_SOURCE_SPAN_PERMISSION'
                proof['witness'] = witness
                refs.extend((object_ref(before.release), revisions['AFTER'][key].ref()))
        if verified is None:
            results.append((claim, None, method))
            continue
        check = critic._store(proof, 'COGNITIVE-PROOF-' + claim.claim_id)
        result = seal(VerificationRecord(object_id='COGNITIVE-VERIFY-' + claim.claim_id, revision_id='1',
            parent_revision_id=None, created_at=critic.created_at, producer=Producer(actor_type=ActorType.PROGRAM,
                actor_id='independent-cognitive-fact-verifier', run_id=None, code_commit=critic.code_commit, model=None,
                prompt_sha256=None, config_sha256=verifier.sha256), input_bindings=(), claim_ref=object_ref(claim),
            status='SUPPORTED' if verified else 'REFUTED', verifier_type='INDEPENDENT_PROGRAM', verifier_ref=verifier,
            reference_ref=check, reason=method, evidence_refs=tuple(refs), blinded_to_critic_rationale=True,
            data_origin=claim.data_origin))
        validate_independent_verification(claim, result, permitted_verifier_refs=(verifier,), require_blinded_verifier=True)
        critic._store(result, result.object_id)
        results.append((claim, result, method))
    return tuple(results)
