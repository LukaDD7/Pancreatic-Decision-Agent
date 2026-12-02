from __future__ import annotations

import json
from dataclasses import replace

import pytest

from pancreatic_agent.contracts.pdac_v21.common import Usage
from pancreatic_agent.sequential.cognitive_episode import CognitiveEpisodeRunner
from pancreatic_agent.sequential.cognitive_operations import (
    OPERATION_POLICY,
    OperationError,
    apply_operations,
)
from pancreatic_agent.sequential.contracts import canonical_json
from pancreatic_agent.sequential.model_gateway import ProviderObservation
from pancreatic_agent.sequential.replay import object_ref
from pancreatic_agent.sequential.transitions import operation_transition_changes
from tests.sequential.test_development import repository, settings
from tests.sequential.test_longitudinal_development import _three_checkpoints


def op(kind, group, target, changes=None, **extra):
    return {'operation': kind, 'component': group, 'target': target, 'changes': changes or {},
            'reason': 'synthetic reassessment', **extra}


def observation(source, target):
    return op('ADD', 'E', target, {
        'citation_id': source['citation_id'], 'exact_quote': source['exact_quote'],
        'reported_clinical_object': 'synthetic measurement', 'assertion_state': 'POSITIVE',
        'availability_understanding': 'AVAILABLE_NOW'}, evidence_change='NEW_OBSERVATION')


def first_ops(body):
    bound = ['new_measurement']
    return {'operations': [op('ADD', 'B', 'new_' + dimension, {
        'dimension': dimension, 'state_value': 'synthetic belief', 'status': 'INDETERMINATE',
        'support_evidence_ids': bound if dimension != 'BIOLOGY' else [], 'reason': 'synthetic reason',
        'conflict_evidence_ids': []}) for dimension in ('ANATOMY', 'BIOLOGY', 'PATIENT_CONDITION')]
        + [op('ADD', 'U', 'new_issue', {'question': 'synthetic follow-up question',
            'next_key_step': 'synthetic result', 'existence': 'PRESENT', 'status': 'UNRESOLVED', 'blocking': 'YES',
            'support_evidence_ids': bound, 'potentially_decisive_evidence': 'synthetic result',
            'evidence_availability': 'MISSING'}), observation(body['permitted_citations'][0], bound[0])]}


class Provider:
    offline_fixture = True

    def __init__(self):
        self.requests = []
        self.memory_number = 0

    async def send_once(self, request):
        self.requests.append(request)
        body = json.loads(request.messages[1].content)
        if request.output_contract == 'PDAC21_COGNITIVE_OPERATIONS_V1':
            self.memory_number += 1
            if body['previous_memory'] is None:
                output = first_ops(body)
            else:
                prior = body['previous_memory']
                issue, evidence = prior['uncertainties'][0], prior['evidence'][0]
                if self.memory_number == 2:
                    new_source = next(item for item in body['permitted_citations']
                                      if item['source_identity'] != evidence['source']['identity'])
                    output = {'operations': [op('RESOLVE', 'U', issue['uncertainty_id'], {
                        'blocking': 'NO', 'support_evidence_ids': ['new_result'], 'evidence_availability': 'AVAILABLE'},
                        expected_revision=issue['revision']), observation(new_source, 'new_result'), op(
                        'RETAIN', 'E', evidence['model_evidence_id'], expected_revision=evidence['revision'])]}
                else:
                    output = {'operations': [op('REOPEN', 'U', issue['uncertainty_id'], {'blocking': 'UNCERTAIN'},
                                                 expected_revision=issue['revision'])]}
        else:
            current = body['current_memory']
            issue = current['uncertainties'][0]['uncertainty_id']
            ev = current['evidence'][0]['model_evidence_id']
            commitments = []
            if not body['occupied_commitment_ids']:
                commitments = [{'commitment_id': 'CM-1', 'depends_on_evidence_ids': [ev],
                    'depends_on_uncertainty_ids': [issue], 'constrained_next_step': 'synthetic next step',
                    'original_expression': 'DO_NOT_CARRY_HISTORICAL_PRIVATE_PROSE', 'predicates': [{
                        'predicate_id': 'P1', 'operator': 'EXISTS', 'subject': issue,
                        'value': None, 'unit': None, 'value_type': None}], 'predicate_combination': 'ALL',
                    'on_satisfied': 'synthetic proceed', 'on_not_satisfied': 'synthetic defer',
                    'on_undetermined': 'synthetic review', 'supersedes_commitment_ref': None, 'revision_reason': None}]
            output = {'mode': 'ADVANCE', 'plan_state': 'NO_NEW_ACTION', 'actions': [], 'commitments': commitments,
                      'proposed_next_step': None, 'unresolved_issue_refs': [], 'supporting_evidence_refs': [ev],
                      'alternative_pathway': None, 'reassessment_plan': None}
        return ProviderObservation(status='SUCCESS', raw_content=canonical_json(output),
            provider_request_id='synthetic', usage=Usage(status='REPORTED', prompt_tokens=10,
                                                        completion_tokens=20, total_tokens=30))


@pytest.fixture
def episode(tmp_path):
    with_repo = repository(tmp_path)
    provider = Provider()
    runner = CognitiveEpisodeRunner(_three_checkpoints(), replace(settings(), memory_policy_version=OPERATION_POLICY, max_model_requests=16, decision_comparison=True),
                                    with_repo, provider)
    try:
        yield runner, runner.execute_episode(), provider
    finally:
        with_repo.close()


def test_pdac_op_001_end_to_end_references_operations_and_counterfactual(episode):
    runner, run, provider = episode
    first, second, third = run.checkpoints.values()
    assert [len(item.memory.evidence) for item in (first, second, third)] == [1, 2, 2]
    assert [item.memory.uncertainties[0].status.value for item in (first, second, third)] == [
        'UNRESOLVED', 'RESOLVED', 'UNRESOLVED']
    assert len({item.memory.uncertainties[0].uncertainty_id for item in (first, second, third)}) == 1
    assert object_ref(first.commitments[0]) == object_ref(second.commitments[0]) == object_ref(third.commitments[0])
    assert any(item.update_type == 'NOT_REASSESSED' for item in second.memory.update_log)
    for previous, current in ((None, first), (first, second), (second, third)):
        operation_transition_changes(previous.memory if previous else None, current.memory, current.operation_execution)
        assert all(item['assessment']['status'] == 'UNDETERMINED' for item in current.condition_assessments)
    second_u = next(dep for dep in second.condition_assessments[0]['dependencies'] if dep['component'] == 'U')
    assert second_u['question_resolution'] == 'RESOLVED'
    assert second_u['evidence_acquisition'] == 'AVAILABLE'
    assert second_u['origin_revision_ref'] != second_u['current_revision_ref']
    before = json.loads(second.requests[0].messages[1].content)
    assert 'candidate_evidence_delta' not in before
    assert sum('state_value' in row for row in before['previous_memory']['beliefs']) == 2
    assert sum(row.get('visibility') == 'WITHHELD' for row in before['previous_memory']['beliefs']) == 1
    assert 'DO_NOT_CARRY_HISTORICAL_PRIVATE_PROSE' not in ''.join(req.messages[1].content for req in provider.requests)
    primary = json.loads(third.requests[-1].messages[1].content)
    assert 'permitted_citations' not in primary
    comparison = runner.decision_counterfactual(second, third, run.schedule[-1][2])
    extra = json.loads(provider.requests[-1].messages[1].content)
    assert extra.pop('permitted_citations')
    assert extra == primary
    assert third.requests[-1].messages[0] == provider.requests[-1].messages[0]
    assert comparison['memory_ref'] == object_ref(third.memory).model_dump(mode='json')


def test_pdac_op_002_illegal_replacement_is_atomic(episode):
    runner, run, _ = episode
    first, second, _ = run.checkpoints.values()
    scope = runner._scope(second.release)
    revisions = runner._object_revisions(first.memory)
    aliases = runner._citation_aliases(second.release)
    issue, evidence = first.memory.uncertainties[0], first.memory.evidence[0]
    for group, identity, change in (
            ('E', evidence.model_evidence_id, {'reported_clinical_object': 'unrelated mass'}),
            ('U', issue.uncertainty_id, {'question': 'unrelated anemia question'})):
        candidate = {'operations': [op('RETAIN', 'B', first.memory.beliefs[0].belief_id,
                                      expected_revision=revisions[first.memory.beliefs[0].belief_id].revision_id),
                    op('REVISE', group, identity, change, expected_revision=revisions[identity].revision_id)]}
        with pytest.raises(OperationError, match='IMMUTABLE_CLINICAL_OBJECT_FIELD'):
            apply_operations(first.memory, revisions, candidate, scope=scope, aliases=aliases, run_id=first.memory.run_id)
        assert runner._object_revisions(first.memory) == revisions
    candidate = {'operations': [op('REASSESS', 'E', evidence.model_evidence_id, {'assertion_state': 'INDETERMINATE'},
                                   expected_revision='stale')]}
    with pytest.raises(OperationError, match='STALE_OBJECT_REVISION'):
        apply_operations(first.memory, revisions, candidate, scope=scope, aliases=aliases, run_id=first.memory.run_id)


def test_i06_visible_retain_derives_revision_but_withheld_refresh_requires_one(episode):
    runner, run, _ = episode
    first, second, _ = run.checkpoints.values()
    evidence_id = first.memory.evidence[0].model_evidence_id
    revisions = runner._object_revisions(first.memory)
    kwargs = dict(scope=runner._scope(second.release), aliases=runner._citation_aliases(second.release),
                  run_id=first.memory.run_id)
    def apply(action):
        return apply_operations(first.memory, revisions, {"operations": [action]}, **kwargs)
    derived = apply(op("RETAIN", "E", evidence_id))
    explicit = apply(op("RETAIN", "E", evidence_id, expected_revision=revisions[evidence_id].revision_id))
    assert derived == explicit
    previous = json.loads(second.requests[0].messages[1].content)["previous_memory"]
    withheld = next(b["belief_id"] for b in previous["beliefs"] if b.get("visibility") == "WITHHELD")
    with pytest.raises(OperationError, match="STALE_OBJECT_REVISION"):
        apply(op("REASSESS", "B", withheld))


def test_pdac_op_003_mask_gaps_and_ambiguous_locator_are_source_bound(episode):
    from pancreatic_agent.sequential.cognitive_operations import (
        ambiguous_quote_choices,
        bind_quote_occurrences,
        source_segments,
    )

    _, run, _ = episode
    first = next(iter(run.checkpoints.values()))
    old = first.release.permitted_citations[0]
    raw = 'synthetic same first | synthetic same second [目标管理判断已遮蔽] allowed suffix'
    source = old.model_copy(update={'start': 0, 'end': len(raw), 'exact_quote': raw})
    left, right = source_segments((source,))
    assert left.exact_quote + '[目标管理判断已遮蔽]' + right.exact_quote == raw
    assert right.start == raw.index(' allowed')
    original = {'operations': [observation({'citation_id': 'A', 'exact_quote': 'synthetic same'}, 'new_e')]}
    choices = ambiguous_quote_choices(original, {'A': left})
    assert len(choices[0]['options']) == 2
    patched = bind_quote_occurrences(original, {'locators': [{'operation_index': 0, 'occurrence': 2}]}, choices)
    from pancreatic_agent.sequential.cognitive_operations import SourcePermissions

    quote = SourcePermissions.extract_span(left, 'synthetic same', patched['operations'][0]['changes']['occurrence'])
    assert quote.start == raw.rindex('synthetic same')
    assert 'occurrence' not in original['operations'][0]['changes']
    with pytest.raises(OperationError, match='QUOTE_LOCATOR_RESPONSE_OUTSIDE_SCOPE'):
        bind_quote_occurrences(original, {'locators': [{'operation_index': 0, 'occurrence': 2, 'assertion_state': 'NEGATIVE'}]}, choices)
    with pytest.raises(OperationError, match='EXPERIMENT_MASK_IS_NOT_EVIDENCE'):
        SourcePermissions.extract_span(source, '遮蔽', None)


def test_pdac_op_004_permission_revocation_is_targeted_and_scope_only_omissions_can_inherit(episode):
    from pancreatic_agent.contracts.pdac_v21.environment import SnapshotDisposition
    from pancreatic_agent.sequential.cognitive_operations import (
        SourcePermissions,
        working_memory,
    )
    from pancreatic_agent.sequential.contracts import seal

    runner, run, _ = episode
    _, second, third = run.checkpoints.values()
    old = runner._object_revisions(second.memory)
    withdrawn, retained = second.memory.evidence
    source = old[withdrawn.model_evidence_id].source
    cp = third.memory.checkpoint_ref.artifact_id
    snapshot = runner.harness.get_snapshot(cp)['snapshot']
    ledger = runner.harness.evidence_ledger(third.memory.patient_id)

    def view(reason):
        entries = tuple(row.model_copy(update={'disposition': SnapshotDisposition.EXCLUDED,
                        'reason_code': reason, 'permitted_citation_ref': None})
                        if row.evidence_version_ref == source.evidence_version_ref else row for row in snapshot.entries)
        permission = seal(snapshot.model_copy(update={'entries': entries}))
        release = seal(third.release.model_copy(update={'snapshot_ref': object_ref(permission), 'permitted_citations': tuple(
            item for item in third.release.permitted_citations if item.evidence_version_ref != source.evidence_version_ref)}))
        return working_memory(second.memory, old, SourcePermissions(release, permission, ledger))

    blocked = view('WITHHELD')
    assert blocked.redactions[withdrawn.model_evidence_id] == 'EXPLICITLY_WITHHELD'
    assert blocked.redactions[second.memory.uncertainties[0].uncertainty_id] == 'EXPLICITLY_WITHHELD'
    assert retained.model_evidence_id in blocked.ids
    assert withdrawn.exact_quote not in canonical_json(blocked.body)
    allowed = view('OUTSIDE_TASK_SCOPE')
    assert withdrawn.model_evidence_id in allowed.ids
    assert second.memory.uncertainties[0].uncertainty_id in allowed.ids


def test_pdac_op_005_verified_repair_mints_only_the_target_revision(tmp_path):
    from pancreatic_agent.sequential.local_repair import execute_operation_local_repair
    from pancreatic_agent.sequential.repair import patch_json_value
    from pancreatic_agent.sequential.technical_feedback import scan, verify_finding

    class ConflictingProvider(Provider):
        async def send_once(self, request):
            result = await super().send_once(request)
            body = json.loads(result.raw_content)
            for operation in body.get('operations', ()):
                if operation['operation'] == 'RESOLVE':
                    operation['changes']['blocking'] = 'YES'
            return replace(result, raw_content=canonical_json(body))

    repo = repository(tmp_path)
    runner = CognitiveEpisodeRunner(_three_checkpoints(), replace(settings(), memory_policy_version=OPERATION_POLICY),
                                    repo, ConflictingProvider())
    try:
        run = runner.execute_episode(checkpoint_limit=2)
        first, second = run.checkpoints.values()
        finding = next(item for item in scan(second.memory, second.release) if item.code == 'RESOLVED_UNCERTAINTY_BLOCKING')
        claim, verification, _ = verify_finding(runner, second.memory, second.release, finding,
            origin='CONTROLLED_SYNTHETIC', prior=first.memory, condition='F2')
        repaired, execution = execute_operation_local_repair(runner, second, first, run.schedule[1][2],
            claim, verification, allowed_field_paths=(finding.path,), patch=((finding.path, patch_json_value('NO')),
            ), permitted_verifier_refs=(verification.verifier_ref,))
        operation_transition_changes(second.memory, repaired, execution)
        assert second.memory.uncertainties[0].blocking == 'YES'
        assert repaired.uncertainties[0].blocking == 'NO'
        assert repaired.parent_revision_id == second.memory.revision_id
        assert repaired.previous_memory_ref == object_ref(first.memory)
        assert repaired.uncertainties[0].uncertainty_id == second.memory.uncertainties[0].uncertainty_id
    finally:
        repo.close()


def test_pdac_op_006_same_literal_across_mask_projection_requires_a_unique_source_location(episode):
    runner, run, _ = episode
    first, second, _ = run.checkpoints.values()
    evidence = first.memory.evidence[0]
    prior = runner._object_revisions(first.memory)[evidence.model_evidence_id].source
    scope = runner._scope(second.release)
    current = next(item for item in second.release.permitted_citations if item.evidence_version_ref == prior.evidence_version_ref)
    selected = scope.span(current, prior.exact_quote, None)
    shifted = prior.model_copy(update={'start': prior.start + 12, 'end': prior.end + 12,
                                      'permitted_text_sha256': '1' * 64})
    assert scope.same_anchored_span(shifted, selected)
    assert not scope.same_anchored_span(shifted, selected.model_copy(update={'start': selected.start + 1}))
    assert not scope.same_anchored_span(shifted, selected.model_copy(update={'source_id': 'another-source'}))


def test_pdac_op_007_audit_checks_wire_instead_of_trusting_condition_label(episode):
    from pancreatic_agent.sequential.cognitive_audit import (
        CognitiveAuditError,
        verify_operation_checkpoint,
    )
    from pancreatic_agent.sequential.contracts import canonical_sha256

    runner, run, _ = episode
    first, second, _ = run.checkpoints.values()
    verify_operation_checkpoint(runner.harness, first, second, runner.artifacts, 'MEDIATED')
    decision = second.requests[-1]
    wire = json.loads(decision.messages[1].content)
    wire['permitted_citations'] = [{'exact_quote': 'synthetic unauthorized raw source'}]
    forged = decision.model_copy(update={'messages': (decision.messages[0], decision.messages[1].model_copy(
        update={'content': canonical_json(wire)}))})
    forged_call = second.calls[-1].model_copy(update={'request_sha256': canonical_sha256(forged.model_dump(mode='json'))})
    tampered = replace(second, requests=(*second.requests[:-1], forged), calls=(*second.calls[:-1], forged_call))
    with pytest.raises(CognitiveAuditError, match='AUDIT_DECISION_REQUEST_HAS_UNAUTHORIZED_CONTENT'):
        verify_operation_checkpoint(runner.harness, first, tampered, runner.artifacts, 'MEDIATED')
