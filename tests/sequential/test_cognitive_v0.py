from __future__ import annotations

import json
from dataclasses import replace

import pytest

from pancreatic_agent.contracts.pdac_v21.common import Usage
from pancreatic_agent.contracts.pdac_v21.environment import SnapshotDisposition
from pancreatic_agent.sequential.belief_state import BELIEF_STATE_POLICY
from pancreatic_agent.sequential.cognitive_acceptance import compare_acceptance
from pancreatic_agent.sequential.cognitive_audit import verify_operation_checkpoint
from pancreatic_agent.sequential.cognitive_episode import DECISION_WIRE_V2, OPERATION_WIRE_V2, CognitiveEpisodeRunner
from pancreatic_agent.sequential.cognitive_operations import OperationError, SourcePermissions, apply_operations, prior_memory_body, working_memory
from pancreatic_agent.sequential.contracts import canonical_json, seal
from pancreatic_agent.sequential.critic_execution import DevelopmentCriticRunner, prepare_critic_case
from pancreatic_agent.sequential.development import DevelopmentReplayError
from pancreatic_agent.sequential.model_gateway import ProviderObservation
from pancreatic_agent.sequential.replay import object_ref
from pancreatic_agent.sequential.technical_rsi import fixed_acceptance
from scripts.cohort_construction.p2_checkpoint_harness.resume_cognitive_episode import restore_prefix
from scripts.cohort_construction.p2_checkpoint_harness.run_development_transition import _write_private
from tests.sequential.test_cognitive_operations import observation, op
from tests.sequential.test_development import repository, settings
from tests.sequential.test_longitudinal_development import _three_checkpoints


def belief(kind, target, *, supports=(), depends=(), dimension='ANATOMY', status='DETERMINED'):
    return op('ADD', 'B', target, {'dimension': dimension, 'belief_type': kind, 'state_value': 'synthetic judgment',
                                  'status': status, 'support_evidence_ids': list(supports), 'conflict_evidence_ids': []},
              depends_on_belief_ids=list(depends))


def issue(status, evidence=()):
    return {'question': 'synthetic dependent uncertainty', 'next_key_step': None, 'existence': 'PRESENT', 'status': status,
            'blocking': 'UNCERTAIN', 'support_evidence_ids': list(evidence), 'potentially_decisive_evidence': None,
            'evidence_availability': 'UNKNOWN'}


class TypedProvider:
    def __init__(self, *, unknown_decision=False):
        self.requests = []
        self.unknown_decision = unknown_decision
        self.decisions = 0
        self.memories = 0

    async def send_once(self, request):
        self.requests.append(request)
        body = json.loads(request.messages[1].content)
        if request.output_contract == OPERATION_WIRE_V2:
            self.memories += 1
            prior = body['previous_memory']
            if prior is None:
                operations = [belief('ANATOMICAL_RESECTABILITY', 'new_derived', depends=('new_extent',)),
                    op('ADD', 'U', 'new_issue', issue('UNRESOLVED'), depends_on_belief_ids=['new_derived']),
                    belief('PRIMARY_TUMOR_EXTENT', 'new_extent', supports=('new_observation',)),
                    observation(body['permitted_citations'][0], 'new_observation')]
            elif self.memories == 2:
                extent = next(item for item in prior['beliefs'] if item.get('belief_type') == 'PRIMARY_TUMOR_EXTENT')
                operations = [op('REVISE', 'B', extent['belief_id'], {'state_value': 'synthetic revised judgment'},
                                 expected_revision=extent['revision']), belief('BIOCHEMICAL_RESPONSE', 'new_response',
                                 dimension='BIOLOGY', status='NOT_APPLICABLE')]
            else:
                operations = []
            output = {'operations': operations}
        elif request.output_contract == DECISION_WIRE_V2:
            self.decisions += 1
            if self.unknown_decision:
                return ProviderObservation(status='EXTERNAL_OUTCOME_UNKNOWN', outcome_unknown=True)
            current = body['current_memory']
            key = next(item['belief_id'] for item in current['beliefs'] if item['belief_type'] == 'ANATOMICAL_RESECTABILITY')
            commitments, reviews = [], []
            if self.decisions == 1:
                commitments.append({'commitment_id': 'CM-1', 'depends_on_belief_ids': [key],
                    'constrained_next_step': 'synthetic next step', 'original_expression': 'HISTORICAL_PRIVATE_PROSE',
                    'predicates': [{'predicate_id': 'P1', 'operator': 'CLINICAL_JUDGMENT', 'subject': key,
                                    'value': 'HISTORICAL_PRIVATE_PREDICATE', 'unit': None, 'value_type': 'CLINICAL_CATEGORY'}],
                    'predicate_combination': 'ALL', 'on_satisfied': 'advance', 'on_not_satisfied': 'defer',
                    'on_undetermined': 'review', 'supersedes_commitment_ref': None, 'revision_reason': None,
                    'meaning': {'intent': 'EVALUATE_RESECTABILITY', 'if_satisfied': 'ADVANCE_PLAN',
                                'if_not_satisfied': 'REDIRECT_PLAN', 'if_undetermined': 'DEFER_AND_REASSESS'}})
            if self.decisions == 2:
                prior = body['condition_commitments'][0]
                assert prior['management_logic']['intent'] == 'EVALUATE_RESECTABILITY'
                assert 'HISTORICAL_PRIVATE' not in canonical_json(prior)
                reviews.append({'commitment_id': 'CM-1', 'commitment_ref': prior['commitment_ref'],
                                'operation': 'RETIRE_COMMITMENT', 'agent_condition_status': 'NOT_SATISFIED',
                                'reason': 'synthetic changed objective'})
            output = {'mode': 'ADVANCE', 'plan_state': 'NO_NEW_ACTION', 'actions': [], 'commitments': commitments,
                      'commitment_reviews': reviews, 'supporting_belief_ids': [key], 'proposed_next_step': None,
                      'unresolved_issue_refs': [], 'supporting_evidence_refs': [],
                      'alternative_pathway': None, 'reassessment_plan': None}
        else:
            output = {'claims': [], 'overall_assessment': 'synthetic evaluation'}
        return ProviderObservation(status='SUCCESS', raw_content=canonical_json(output),
                                   usage=Usage(status='REPORTED', prompt_tokens=10, completion_tokens=20, total_tokens=30))


def setup_run(tmp_path, provider=None, **kwargs):
    repo = repository(tmp_path)
    return CognitiveEpisodeRunner(_three_checkpoints(), replace(settings(), memory_policy_version=BELIEF_STATE_POLICY,
                                  max_model_requests=20), repo, provider or TypedProvider(), **kwargs)


@pytest.fixture
def typed_episode(tmp_path):
    runner = setup_run(tmp_path)
    try:
        yield runner, runner.execute_episode(checkpoint_limit=2)
    finally:
        runner.repository.close()


def test_pdac_cog_001_typed_ids_and_premise_versions_replay(typed_episode):
    runner, run = typed_episode
    first, second = run.checkpoints.values()
    values = {item.belief_type: item for item in first.memory.beliefs}
    assert set(values) == {'PRIMARY_TUMOR_EXTENT', 'ANATOMICAL_RESECTABILITY'}
    assert all(item.reason == 'synthetic reassessment' for item in values.values())
    current = {item.belief_type: item for item in second.memory.beliefs}
    assert current['BIOCHEMICAL_RESPONSE'].status == 'NOT_APPLICABLE'
    assert current['PRIMARY_TUMOR_EXTENT'].belief_id == values['PRIMARY_TUMOR_EXTENT'].belief_id
    assert current['ANATOMICAL_RESECTABILITY'] == values['ANATOMICAL_RESECTABILITY']
    assert second.plan.supporting_belief_refs[0].artifact_id == current['ANATOMICAL_RESECTABILITY'].belief_id
    view, _ = runner._view(second.memory, runner._scope(second.release))
    derived = next(item for item in view.body['beliefs'] if item['belief_type'] == 'ANATOMICAL_RESECTABILITY')
    assert derived['belief_dependencies'][0]['has_new_revision']
    assert derived['last_checkpoint_status'] == 'NOT_REASSESSED'
    assert first.commitments[0].commitment_id in second.plan.retired_commitment_ids
    assert second.plan.commitment_reviews[0].agent_condition_status == 'NOT_SATISFIED'
    assert first.condition_assessments[0]['assessment']['status'] == 'UNDETERMINED'
    assert second.commitments == ()
    assert verify_operation_checkpoint(runner.harness, first, second, runner.artifacts, 'MEDIATED',
                                       transition=run.schedule[1][2])['status'] == 'PASS'


def test_pdac_cog_002_withheld_premise_withholds_derived_b_and_u(typed_episode):
    runner, run = typed_episode
    first, second = run.checkpoints.values()
    revisions = runner._object_revisions(first.memory)
    anchor = revisions[first.memory.evidence[0].model_evidence_id].source
    snapshot = runner.harness.get_snapshot(second.memory.checkpoint_ref.artifact_id)['snapshot']
    entries = tuple(row.model_copy(update={'disposition': SnapshotDisposition.EXCLUDED, 'reason_code': 'WITHHELD',
                                           'permitted_citation_ref': None})
                    if row.evidence_version_ref == anchor.evidence_version_ref else row for row in snapshot.entries)
    sealed = seal(snapshot.model_copy(update={'entries': entries}))
    citations = tuple(row for row in second.release.permitted_citations if row.evidence_version_ref != anchor.evidence_version_ref)
    release = seal(second.release.model_copy(update={'snapshot_ref': object_ref(sealed), 'permitted_citations': citations}))
    scope = SourcePermissions(release, sealed, runner.harness.evidence_ledger(first.memory.patient_id))
    view = working_memory(first.memory, revisions, scope, typed=True)
    assert view.ids == frozenset()
    handles = prior_memory_body(first.memory, revisions, view, typed=True)
    assert handles['beliefs'] and handles['uncertainties']
    assert all(row['visibility'] == 'WITHHELD' for row in (*handles['beliefs'], *handles['uncertainties']))
    assert 'synthetic dependent uncertainty' not in canonical_json(handles)
    assert 'synthetic judgment' not in canonical_json(handles)
    assert runner._view(first.memory, runner._scope(first.release))[0].ids == revisions.keys()


def test_pdac_cog_003_cycles_and_type_mismatch_are_atomic(typed_episode):
    runner, run = typed_episode
    first = next(iter(run.checkpoints.values()))
    release = first.release
    options = {'policy': BELIEF_STATE_POLICY, 'scope': runner._scope(release),
               'aliases': runner._citation_aliases(release), 'run_id': runner.settings.run_id}
    with pytest.raises(OperationError, match='CYCLIC_BELIEF_DEPENDENCIES'):
        apply_operations(None, {}, {'operations': [belief('ARTERIAL_INVOLVEMENT', 'new_one', depends=('new_two',)),
            belief('PRIMARY_TUMOR_EXTENT', 'new_two', depends=('new_one',))]}, **options)
    with pytest.raises(OperationError, match='BELIEF_TYPE_OUTSIDE_S0_DOMAIN'):
        apply_operations(None, {}, {'operations': [belief('BIOCHEMICAL_RESPONSE', 'new_wrong')]}, **options)
    assert apply_operations(None, {}, {'operations': []}, **options).components['B'] == ()


def test_pdac_cog_004_unknown_provider_result_stops_decision_retry(tmp_path):
    adapter = TypedProvider(unknown_decision=True)
    runner = setup_run(tmp_path, adapter)
    try:
        with pytest.raises(DevelopmentReplayError, match='EXTERNAL_OUTCOME_UNKNOWN'):
            runner.execute_episode(checkpoint_limit=1)
        assert [req.output_contract for req in adapter.requests] == [OPERATION_WIRE_V2, DECISION_WIRE_V2]
        assert [item.status for item in runner._all_calls] == ['SUCCESS', 'EXTERNAL_OUTCOME_UNKNOWN']
    finally:
        runner.repository.close()


def test_pdac_cog_005_single_current_atoms_match_longitudinal_and_have_bu(tmp_path, typed_episode):
    runner, run = typed_episode
    first, second = run.checkpoints.values()
    case = prepare_critic_case(runner.harness, run.schedule[1][2], first, second, artifacts=runner.artifacts)
    requests = []
    for condition in ('F0', 'F2'):
        with_repo = repository(tmp_path / condition)
        adapter = TypedProvider()
        critic = DevelopmentCriticRunner(case, with_repo, adapter, run_id='CRITIC-' + condition, condition=condition,
            model='synthetic', created_at=runner.clock(), code_commit=None, focus='source-chronology')
        try:
            critic.execute()
        finally:
            with_repo.close()
        requests.append(json.loads(adapter.requests[0].messages[1].content))
    single, long = requests
    assert {'TASK', 'SOURCE', 'E', 'B', 'U', 'PLAN'} <= {item['group'] for item in single['content']}
    assert all(item['side'] == 'AFTER' for item in single['content'])
    assert long['content'][:len(single['content'])] == single['content']
    assert long['current_source_index'] == single['current_source_index']
    assert 'history_index' not in single and 'history_index' in long


def test_pdac_cog_006_resume_rejects_strategy_and_replays_sealed_prefix(tmp_path):
    initial_root, next_root = tmp_path / 'initial', tmp_path / 'next'
    original = setup_run(initial_root)
    provider_after_prefix = TypedProvider()
    provider_after_prefix.memories = provider_after_prefix.decisions = 1
    resumed = setup_run(next_root, provider_after_prefix)
    try:
        run = original.execute_episode(checkpoint_limit=1)
        _write_private(initial_root / 'episode_receipt.json', run.receipt)
        kwargs = {'decision_access': 'MEDIATED'}
        with pytest.raises(ValueError, match='RESUME_PROMPT_PROVIDER_CODE_OR_STRATEGY_MISMATCH'):
            restore_prefix(original.harness, initial_root, original.settings.run_id, run.schedule, resumed.artifacts,
                           expected_contract={**resumed.resume_contract(), 'memory_strategy': 'different'}, **kwargs)
        prefix = restore_prefix(original.harness, initial_root, original.settings.run_id, run.schedule, resumed.artifacts,
                                expected_contract=resumed.resume_contract(), **kwargs)
        assert resumed._episode_call_budget(prefix) == 18
        replay = resumed.execute_episode(resume=prefix, checkpoint_limit=2)
        first, second = replay.checkpoints.values()
        assert second.memory.previous_memory_ref == object_ref(first.memory)
        assert replay.receipt['resource_use']['provider_calls'] == 4
        assert replay.receipt['new_resource_use']['provider_calls'] == 2
    finally:
        original.repository.close()
        resumed.repository.close()


def test_pdac_cog_007_acceptance_disallows_apparent_gains_from_dropping_evidence():
    anchor = {'evidence_version_ref': {'sha256': 'synthetic'}, 'source_id': 'synthetic', 'start': 1, 'end': 7,
              'exact_quote': 'source', 'permitted_text_sha256': 'synthetic-text'}
    row = {'packet_sha256': 'packet', 'target_anchors': [anchor], 'permitted_observation_anchors': [anchor],
           'belief_types': ['ANATOMICAL_RESECTABILITY'], 'bu_operations': 1, 'structural_rejections': 0,
           'mode': 'ADVANCE', 'actions': [], 'plan_complete': True, 'resources': {'provider_calls': 2}}
    old, new, change = compare_acceptance({'cp': row}, {'cp': {**row, 'target_anchors': []}})
    assert fixed_acceptance({'synthetic': old}, {'synthetic': new})['decision'] == 'ACCEPT'
    old, new, change = compare_acceptance({'cp': row}, {'cp': {**row, 'target_anchors': [], 'permitted_observation_anchors': []}})
    assert change['lost_target_observations'] == 1
    assert fixed_acceptance({'synthetic': old}, {'synthetic': new})['decision'] == 'REJECT'


def test_pdac_cog_008_repeated_verbatim_text_keeps_distinct_source_positions(typed_episode):
    runner, run = typed_episode
    first = next(iter(run.checkpoints.values()))
    actual = first.release.permitted_citations[0]
    text = 'repeat word; repeat word'
    source = actual.model_copy(update={'start': 0, 'end': len(text), 'exact_quote': text})
    release = seal(first.release.model_copy(update={'permitted_citations': (source,)}))
    scope = SourcePermissions(release, runner.harness.get_snapshot(first.memory.checkpoint_ref.artifact_id)['snapshot'],
                              runner.harness.evidence_ledger(first.memory.patient_id))
    bindings = {'scope': scope, 'aliases': {'A': source}, 'run_id': first.memory.run_id, 'policy': BELIEF_STATE_POLICY}
    left, right = (observation({'citation_id': 'A', 'exact_quote': 'repeat word'}, f'new_quote_{i}') for i in range(2))
    left['changes']['occurrence'] = 1
    right['changes']['occurrence'] = 2
    assert len(apply_operations(None, {}, {'operations': [left, right]}, **bindings).components['E']) == 2
    right['changes']['occurrence'] = 1
    duplicate = apply_operations(None, {}, {'operations': [left, right]}, **bindings)
    assert len(duplicate.components['E']) == 1
    assert duplicate.changes[1]['status'] == 'EXACT_EXISTING_REFERENCE'
