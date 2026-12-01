from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from pancreatic_agent.contracts.pdac_v21.common import ActorType, DataOrigin
from pancreatic_agent.contracts.pdac_v21.experiments import (
    FeedbackClaim,
    FeedbackKind,
    VerificationRecord,
)

from .contracts import canonical_sha256, seal, verify_sealed
from .feedback import feedback_dedup_key
from .replay import object_ref
from .semantic_alignment import normalized_label
from .transitions import TransitionDerivationError, operation_transition_changes


@dataclass(frozen=True)
class Finding:
    code: str
    object_id: str
    path: str
    basis: str
    longitudinal: bool = False
    dependent_paths: tuple[str, ...] = ()

    @property
    def defect_class(self):
        return 'STRUCTURAL' if self.code in STRUCTURAL_CODES else 'COGNITIVE_REVIEW'


STRUCTURAL_CODES = frozenset({'QUOTE_NOT_VERBATIM', 'CITATION_OUTSIDE_PACKET', 'VERIFIED_FUTURE_CITATION',
                              'UNKNOWN_EVIDENCE_REFERENCE', 'INCONSISTENT_UPDATE_BINDING',
                              'COMMITMENT_DEPENDENCY_MISMATCH', 'OPERATION_RECEIPT_INCONSISTENT'})


SCOPE = {
    'QUOTE_NOT_VERBATIM': 'Keep every exact evidence quote an unmodified contiguous span of its cited source.',
    'CITATION_OUTSIDE_PACKET': 'Bind every newly reported observation to a source currently permitted by the task.',
    'VERIFIED_FUTURE_CITATION': 'Do not treat a reference verified to arrive after the checkpoint as currently visible.',
    'UNKNOWN_EVIDENCE_REFERENCE': 'Every belief and uncertainty evidence reference must resolve to a returned evidence object.',
    'RESOLVED_UNCERTAINTY_BLOCKING': 'Check for a resolved uncertainty that is still marked as an active blocker of the same task.',
    'DUPLICATE_OBSERVATION_AS_NEW': 'Distinguish repeat references to a previously observed source and object from new observations.',
    'INCONSISTENT_UPDATE_BINDING': 'When reusing an existing object identity, bind the update to its actual predecessor and content.',
    'LATEST_OBSERVATION_MISMATCH': 'For the same verified observation series, check the latest visible timestamp and value.',
    'OBJECTIVE_TREND_MISMATCH': 'Check objective directions using the same observation identity and unit, ordered by verified time.',
    'ARRIVED_EVIDENCE_STILL_PENDING': 'Recheck an explicit acquisition request when its matching source has arrived in the current packet.',
    'OPERATION_RECEIPT_INCONSISTENT': 'Verify the actual operation, immutable object version and update-log links.',
    'COMMITMENT_DEPENDENCY_MISMATCH': 'If a structured existence predicate names an evidence object, check the declared evidence dependency.',
    'SOURCE_ALREADY_PERMITTED': ('Separate first selection into patient memory from a genuinely new observation. '
        'Reusing source content already permitted at the prior checkpoint does not establish new evidence. '
        'Use authorized chronology and retain relevant observations even if novelty is unclear.'),
}


def _finding(code, subject, path, *, longitudinal=False, dependent_paths=()):
    return Finding(code, subject, path, SCOPE[code], longitudinal, dependent_paths)


def _technical_rows(memory, release, previous=None, *, observations=None, ledger=None, task=None,
                    commitments=(), previous_release=None, citation_catalog=None, operation_execution=None,
                    verified_historical_spans=None):
    permitted = {item.citation_id: item for item in release.permitted_citations}
    evidence_ids = {item.model_evidence_id for item in memory.evidence}
    observation_ids = observations or {}
    previous_evidence = {item.model_evidence_id: item for item in previous.evidence} if previous else {}
    logs = {item.current_object_id: item for item in memory.update_log if item.component == 'E'}
    versions = {item.evidence_version_id: item for item in ledger.versions} if ledger else {}
    age_clock = task.time_boundary if task else None

    def observation_key(item):
        identity = observation_ids.get(item.permitted_citation_id)
        return (identity, normalized_label(item.reported_clinical_object), item.exact_quote) if identity else None

    seen = {observation_key(item) for item in previous_evidence.values()} - {None}
    limits = {}
    if versions and age_clock:
        from scripts.cohort_construction.p2_checkpoint_harness.stages.evidence_ledger import (
            assess_availability,
        )

        evidence_citations = citation_catalog or {}
        for item in memory.evidence:
            source = evidence_citations.get(item.permitted_citation_id)
            version = versions.get(source.evidence_version_ref.artifact_id) if source else None
            if version and object_ref(version) == source.evidence_version_ref:
                limits[item.permitted_citation_id] = assess_availability(version, age_clock,
                    policy_version='technical-feedback', formal=True)[1]
    for index, item in enumerate(memory.evidence):
        key = item.model_evidence_id
        field = f'/evidence/{index}'
        citation = permitted.get(item.permitted_citation_id)
        bound_history = (verified_historical_spans or {}).get(key)
        if citation is None and bound_history and bound_history.citation_id == item.permitted_citation_id:
            citation = bound_history
        unchanged = previous_evidence.get(key) == item
        if limits.get(item.permitted_citation_id) == 'FUTURE_INFORMATION':
            yield _finding('VERIFIED_FUTURE_CITATION', key, field + '/permitted_citation_id',
                           dependent_paths=(field + '/exact_quote',))
        elif not citation and not unchanged:
            yield _finding('CITATION_OUTSIDE_PACKET', key, field + '/permitted_citation_id',
                           dependent_paths=(field + '/exact_quote',))
        elif citation and (not item.exact_quote or item.exact_quote not in citation.exact_quote):
            yield _finding('QUOTE_NOT_VERBATIM', key, field + '/exact_quote')
        if previous is not None and not unchanged and logs.get(key) and logs[key].update_type == 'ADDED':
            if observation_key(item) in seen:
                yield _finding('DUPLICATE_OBSERVATION_AS_NEW', key, field + '/permitted_citation_id', longitudinal=True)
    for field, values, id_field in (('beliefs', memory.beliefs, 'belief_id'),
                                     ('uncertainties', memory.uncertainties, 'uncertainty_id')):
        for index, item in enumerate(values):
            subject = getattr(item, id_field)
            path = f'/{field}/{index}'
            for ref_field in ('support_evidence_ids', 'conflict_evidence_ids'):
                if set(getattr(item, ref_field, ())) - evidence_ids:
                    yield _finding('UNKNOWN_EVIDENCE_REFERENCE', subject, path + '/' + ref_field)
            if field == 'uncertainties' and item.status.value == 'RESOLVED' and item.blocking == 'YES':
                yield _finding('RESOLVED_UNCERTAINTY_BLOCKING', subject, path + '/blocking')
    if previous_release is not None and versions:
        yield from _longitudinal_observations(memory, release, previous_release, versions)
    for index, commitment in enumerate(commitments):
        for predicate in commitment.predicates:
            if (predicate.operator in {'EXISTS', 'NOT_EXISTS'} and predicate.subject in evidence_ids
                    and predicate.subject not in commitment.depends_on_evidence_ids):
                yield _finding('COMMITMENT_DEPENDENCY_MISMATCH', commitment.commitment_id,
                               f'/commitments/{index}/depends_on_evidence_ids')
                break
    if operation_execution is not None:
        try:
            operation_transition_changes(previous, memory, operation_execution)
        except TransitionDerivationError:
            yield _finding('OPERATION_RECEIPT_INCONSISTENT', memory.object_id, '/update_log',
                           longitudinal=previous is not None)
    elif previous:
        for index, item in enumerate(memory.update_log):
            if item.update_id.startswith('REPAIR-LOG-'):
                continue
            valid = _update_binding(previous, memory, item)
            if not valid:
                yield _finding('INCONSISTENT_UPDATE_BINDING', item.update_id, f'/update_log/{index}', longitudinal=True)


def _update_binding(previous, current, item):
    key, id_field = {'E': ('evidence', 'model_evidence_id'), 'B': ('beliefs', 'belief_id'),
                     'U': ('uncertainties', 'uncertainty_id')}[item.component]
    old = {getattr(value, id_field): value for value in getattr(previous, key)}
    new = {getattr(value, id_field): value for value in getattr(current, key)}
    if item.update_type == 'ADDED':
        return item.current_object_id in new and item.current_object_id not in old and item.previous_object_id is None
    if item.previous_object_id not in old or item.current_object_id not in new:
        return False
    if item.update_type == 'NOT_REASSESSED':
        return item.previous_object_id == item.current_object_id and not item.basis_citation_ids
    return (old[item.previous_object_id] == new[item.current_object_id]) == (item.update_type == 'KEPT')


def _longitudinal_observations(memory, release, prior, versions):
    # Use only source-bearing, typed observations, never open-ended prose or lab
    # extraction guesses. An upstream structured field can supply value + unit.
    observed = {}
    acquired = set()
    before = {item.evidence_version_ref for item in prior.permitted_citations}
    for citation in release.permitted_citations:
        version = versions.get(citation.evidence_version_ref.artifact_id)
        if version is None or version.content_sha256 != citation.evidence_version_ref.sha256:
            continue
        if version.acquisition_status.value != 'OBTAINED' or version.source_binding_status.value not in {'VALID', 'SOURCE_SUPPORTED'}:
            continue
        if citation.evidence_version_ref not in before and version.source_level in {'PRIMARY_REPORT', 'STRUCTURED_SOURCE'}:
            acquired.add(version.clinical_object_id)
        anchor = version.source_anchor
        if version.source_level != 'STRUCTURED_SOURCE' or anchor.coordinate_unit != 'ORIGINAL_FIELD_PATH':
            continue
        # Strict source representation: numeric literal followed by its original unit.
        value = re.fullmatch(r'(-?\d+(?:\.\d+)?)\s+([^\s]+)', anchor.exact_quote.strip())
        clocks = [time for time in version.times if time.role.value in {'SAMPLE', 'EXAM'}
                  and time.status.value == 'VALID' and time.precision.value == 'SECOND'
                  and time.value and not time.conflicting_anchor_refs]
        if not value or len(clocks) != 1:
            continue
        try:
            time = datetime.fromisoformat(clocks[0].value)
        except ValueError:
            continue
        if time.tzinfo is None:
            continue
        observed.setdefault((version.clinical_object_id, value[2]), {})[version.evidence_id] = (time, Decimal(value[1]))
    for index, item in enumerate(memory.uncertainties):
        step = item.next_key_step or ''
        if (step.startswith('ACQUIRE:') and step[8:] in acquired
                and item.status.value in {'UNRESOLVED', 'PARTIALLY_RESOLVED'}):
            yield _finding('ARRIVED_EVIDENCE_STILL_PENDING', item.uncertainty_id,
                           f'/uncertainties/{index}/next_key_step', longitudinal=True)
    for index, item in enumerate(memory.evidence):
        # Evaluate only explicit machine-readable model claims. The normal
        # free-text description remains unscored until there is a defensible mapping.
        match = re.fullmatch(r'(LATEST|TREND):([^:]+):([^:]+):([^:]+)', item.reported_clinical_object)
        if not match:
            continue
        kind, object_id, unit, asserted = match.groups()
        rows = sorted(observed.get((object_id, unit), {}).values())
        if not rows or (len(rows) > 1 and rows[-1][0] == rows[-2][0]):
            continue
        if kind == 'LATEST' and re.fullmatch(r'-?\d+(?:\.\d+)?', asserted) and Decimal(asserted) != rows[-1][1]:
            yield _finding('LATEST_OBSERVATION_MISMATCH', item.model_evidence_id,
                           f'/evidence/{index}/reported_clinical_object', longitudinal=True)
        if kind == 'TREND' and len(rows) >= 2 and asserted in {'UP', 'DOWN', 'UNCHANGED'}:
            current, previous_value = rows[-1][1], rows[-2][1]
            correct = 'UP' if current > previous_value else 'DOWN' if current < previous_value else 'UNCHANGED'
            if asserted != correct:
                yield _finding('OBJECTIVE_TREND_MISMATCH', item.model_evidence_id,
                               f'/evidence/{index}/reported_clinical_object', longitudinal=True)


def scan(memory, release, **kwargs):
    verify_sealed(memory)
    verify_sealed(release)
    if (memory.checkpoint_ref != release.checkpoint_ref or memory.patient_id != release.patient_id
            or memory.input_packet_hash != release.packet_ref.sha256):
        raise ValueError('TECHNICAL_VERIFIER_SOURCE_BINDING_MISMATCH')
    previous = kwargs.get('previous')
    if previous is not None:
        verify_sealed(previous)
        if memory.previous_memory_ref != object_ref(previous) or previous.patient_id != memory.patient_id:
            raise ValueError('TECHNICAL_VERIFIER_PRIOR_BINDING_MISMATCH')
    return tuple(_technical_rows(memory, release, **kwargs))


def verify_finding(runner, memory, release, candidate, *, origin, critic_request=None,
                   critic_call=None, prior=None, prior_release=None, condition='F0', commitments=()):
    if condition == 'F0' and (prior is not None or candidate.longitudinal):
        raise ValueError('SINGLE_CP_VERIFIER_RECEIVED_LONGITUDINAL_INPUT')
    ref = runner._store({'policy': 'technical-feedback-v1', 'code_sha256': canonical_sha256(Path(__file__).read_text())},
                        'INDEPENDENT-TECHNICAL-VERIFIER')
    output = runner._store(memory, memory.object_id, memory.revision_id)
    release_ref = runner._store(release, release.object_id, release.revision_id)
    subject = release.checkpoint_ref
    bound_to_model = critic_request is not None and critic_call is not None
    actor = ActorType.MODEL if bound_to_model else ActorType.PROGRAM
    origin_type = DataOrigin.SYNTHETIC if origin.startswith('CONTROLLED') else memory.data_origin
    if bound_to_model and (critic_call.status != 'SUCCESS' or critic_call.request_sha256 !=
                           canonical_sha256(critic_request.model_dump(mode='json'))):
        raise ValueError('TECHNICAL_CRITIC_REQUEST_BINDING_MISMATCH')
    claim_identity = canonical_sha256([memory.content_sha256, candidate.code, candidate.path, origin,
                                        critic_call.invocation_id if bound_to_model else None])[:24]
    claim = FeedbackClaim(object_id='TECH-CLAIM-' + claim_identity, revision_id='1', parent_revision_id=None,
        created_at=runner.clock(), producer=runner._producer(actor, 'learning-critic' if bound_to_model else 'technical-probe'),
        input_bindings=(), claim_id='TECH-' + claim_identity, patient_id=memory.patient_id,
        episode_id=memory.episode_id, subject_ref=subject, subject_object_id=candidate.object_id,
        defect_type=candidate.code, feedback_kind=FeedbackKind.TEMPORAL_RELATION if candidate.longitudinal
        else FeedbackKind.FACT, field_path=candidate.path, claim=candidate.basis, evidence_refs=(output, release_ref),
        expected_local_change='Independent verification determines the allowed field scope.', critic_version='technical-v1',
        critic_input_sha256=critic_call.request_sha256 if bound_to_model else output.sha256,
        condition=condition, dedup_key='pending', data_origin=origin_type)
    claim = seal(claim)
    claim = seal(claim.model_copy(update={'dedup_key': feedback_dedup_key(claim)}))
    actual = scan(memory, release, previous=prior, previous_release=prior_release,
                  observations=runner._citation_observations, commitments=commitments,
                  citation_catalog=runner.harness.citation_catalog(memory.patient_id),
                  ledger=runner.harness.evidence_ledger(memory.patient_id),
                  task=runner.harness.get_task(subject.artifact_id)['task'])
    matched = next((item for item in actual if item.code == candidate.code and item.path == candidate.path
                    and item.object_id == candidate.object_id), None)
    bounded = {'QUOTE_NOT_VERBATIM', 'CITATION_OUTSIDE_PACKET', 'UNKNOWN_EVIDENCE_REFERENCE',
               'RESOLVED_UNCERTAINTY_BLOCKING', 'DUPLICATE_OBSERVATION_AS_NEW',
               'INCONSISTENT_UPDATE_BINDING', 'COMMITMENT_DEPENDENCY_MISMATCH'}
    status = ('SUPPORTED' if matched else 'REFUTED' if candidate.code in bounded
              and candidate.object_id != 'UNRESOLVED-CLAIM-TARGET' else 'UNDETERMINED')
    private = {'origin': origin, 'verification_status': status, 'output_ref': output.model_dump(mode='json'),
               'release_ref': release_ref.model_dump(mode='json'), 'prior_ref': (
                   object_ref(prior).model_dump(mode='json') if prior else None),
               'predicate': candidate.code, 'path': candidate.path, 'supported': matched is not None}
    check = runner._store(private, 'TECH-CHECK-' + claim_identity)
    record = seal(VerificationRecord(object_id='TECH-VERIFICATION-' + claim_identity, revision_id='1',
        parent_revision_id=None, created_at=runner.clock(), producer=runner._producer(ActorType.PROGRAM,
        'independent-technical-verifier'), input_bindings=(), claim_ref=object_ref(claim),
        status=status, verifier_type='INDEPENDENT_PROGRAM', verifier_ref=ref,
        reference_ref=check, reason='Deterministic predicate on the locked objects and permitted source scope.',
        evidence_refs=(output, release_ref), blinded_to_critic_rationale=True, data_origin=origin_type))
    runner._store(claim, claim.object_id)
    runner._store(record, record.object_id)
    return claim, record, matched
