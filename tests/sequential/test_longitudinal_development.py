from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest

from pancreatic_agent.contracts.pdac_v21.environment import TimeRole
from pancreatic_agent.contracts.pdac_v21.memory_decision import UncertaintyStatus
from pancreatic_agent.sequential.contracts import canonical_sha256, seal
from pancreatic_agent.sequential.episode_harness import EpisodeHarness
from pancreatic_agent.sequential.episode_runner import EpisodeRunner
from pancreatic_agent.sequential.local_repair import controlled_probe
from pancreatic_agent.sequential.replay import object_ref, prepare_replay
from pancreatic_agent.sequential.semantic_alignment import (
    action_alignment,
    commitment_diff,
    memory_alignment,
)
from pancreatic_agent.sequential.technical_feedback import scan, verify_finding
from pancreatic_agent.sequential.technical_rsi import (
    TechnicalStrategyLifecycle,
    strategy_version,
)
from scripts.cohort_construction.p2_checkpoint_harness.export_research_contract import (
    adapt_frozen_run,
)
from scripts.cohort_construction.p2_checkpoint_harness.stages.evidence_delta import (
    classify_availability,
)
from tests.sequential.synthetic import evidence
from tests.sequential.test_development import (
    SyntheticTransitionProvider,
    repository,
    settings,
)
from tests.sequential.test_migration_export import POLICIES, two_checkpoint_case


def _three_checkpoints():
    run = two_checkpoint_case()
    third = copy.deepcopy(run['checkpoint_materials'][1])
    third['checkpoint_id'] = 'CP-SYNTH-3'
    third['evaluation']['clock']['value'] = '2026-01-04'
    third.pop('global_adjudication')
    third.pop('content_sha256')
    third['content_sha256'] = canonical_sha256(third)
    run['checkpoint_materials'].append(third)
    manifest = run['material_manifest']
    manifest['packets'].append({'checkpoint_id': 'CP-SYNTH-3', 'content_sha256': third['content_sha256']})
    manifest['management_episodes'][0]['checkpoint_ids'].append('CP-SYNTH-3')
    manifest.pop('manifest_sha256')
    manifest['manifest_sha256'] = canonical_sha256(manifest)
    return EpisodeHarness(adapt_frozen_run(run, None, POLICIES))


@pytest.fixture
def episode(tmp_path):
    repo = repository(tmp_path)
    adapter = SyntheticTransitionProvider(reported_usage=True)
    runner = EpisodeRunner(_three_checkpoints(), settings(), repo, adapter)
    yield runner, runner.execute_episode(), adapter
    repo.close()


def test_pdac_long_001_episode_carries_locked_states_without_an_invented_research_edge(episode):
    runner, result, provider = episode
    first, second, third = result.checkpoints.values()
    assert len(provider.requests) == 6
    assert len(result.receipt['checkpoints']) == 3
    assert first.replay.previous_memory_ref is None
    for before, after in ((first, second), (second, third)):
        assert after.replay.previous_memory_ref == object_ref(before.memory)
        assert after.memory.previous_memory_ref == object_ref(before.memory)
        assert after.replay.previous_decision_ref == object_ref(before.plan)
        assert after.replay.condition_commitment_refs == tuple(object_ref(item) for item in before.commitments)
        assert after.memory.uncertainties
    assert result.receipt['checkpoints'][2]['edge_relation'] == 'NAVIGATION_ONLY'
    assert len(runner.harness.get_transitions(runner.settings.episode_id)) == 1
    visible = json.loads(provider.requests[0].messages[1].content)
    assert len(visible['permitted_citations']) == 1
    assert '虚构复查胆红素' not in provider.requests[0].messages[1].content


def test_pdac_long_002_aligns_regenerated_ids_and_detects_commitment_leaf_changes(episode):
    runner, result, _ = episode
    first, second, _ = result.checkpoints.values()
    left, right = first.memory, second.memory
    changed_id = left.beliefs[0].model_copy(update={'belief_id': 'REGENERATED'})
    replaced = right.model_copy(update={'beliefs': (changed_id, *right.beliefs[1:])})
    rows = memory_alignment(left, replaced, runner._citation_observations)
    assert any(row.before_id == left.beliefs[0].belief_id and row.after_id == 'REGENERATED' and row.status == 'KEPT'
               for row in rows['B'])
    assert any(row.status == 'ADDED' for row in rows['E'])
    old_action = first.plan.actions[0]
    renamed_action = old_action.model_copy(update={'action_instance_id': 'REGENERATED-ACTION'})
    assert action_alignment((old_action,), (renamed_action,))[0].status == 'KEPT'
    commitment = first.commitments[0]
    predicate = commitment.predicates[0].model_copy(update={'subject': 'different structured object'})
    changed = commitment.model_copy(update={'predicates': (predicate,), 'on_satisfied': 'changed subsequent action',
                                             'depends_on_evidence_ids': ('E-OTHER',)})
    assert {'predicates', 'on_satisfied', 'depends_on_evidence_ids'} <= set(commitment_diff(commitment, changed))


@pytest.mark.parametrize('component, expected', (
    ('E', 'QUOTE_NOT_VERBATIM'), ('B', 'UNKNOWN_EVIDENCE_REFERENCE'), ('U', 'RESOLVED_UNCERTAINTY_BLOCKING'),
))
def test_pdac_long_003_independent_structural_feedback_refutes_the_healthy_counterfactual(episode, component, expected):
    runner, result, _ = episode
    first, second, _ = result.checkpoints.values()
    malformed, finding = controlled_probe(second.memory, second.release, component)
    assert finding.code == expected
    _, verification, matched = verify_finding(runner, malformed, second.release, finding,
        origin='CONTROLLED_INJECTION', condition='F2', prior=first.memory)
    assert verification.status == 'SUPPORTED'
    assert matched.path == finding.path
    _, opposite, matched = verify_finding(runner, second.memory, second.release, finding,
        origin='CONTROLLED_COUNTERFACTUAL', condition='F2', prior=first.memory)
    assert opposite.status == 'REFUTED'
    assert matched is None
    replay = prepare_replay(second.replay, second.release, packet_sha256=second.packet['packet_sha256'],
        previous_memory=first.memory, previous_decision=first.plan, commitments=first.commitments,
        transition=result.schedule[1][2])
    assert replay.replay.exact_input_sha256 == second.replay.exact_input_sha256


def test_pdac_long_004_projection_does_not_collapse_cause_into_clinical_evolution():
    version = evidence()
    excluded = 'EXCLUDED:FUTURE_INFORMATION'
    included = 'INCLUDED:PERMITTED_BY_test'
    assert classify_availability(excluded, included, version) == 'UNVERIFIED_TIME_CHANGE'
    assert classify_availability(excluded, included, version, documented_processing=True) == 'PROCESSING_CORRECTION'
    assert classify_availability('INCLUDED:PACKET', 'EXCLUDED:OUTSIDE_TASK_SCOPE', version) == 'TASK_SCOPE_CHANGE'
    assert classify_availability(excluded, 'EXCLUDED:WITHHELD', version) == 'EXCLUSION_REASON_CHANGE'
    assert classify_availability(excluded, included, version, before_boundary='2026-01-01T00:00:00Z',
                                 after_boundary='2026-01-03T00:00:00Z') == 'NEWLY_VISIBLE_EVIDENCE'


def test_pdac_long_005_structured_latest_trend_arrival_and_commitment_checks(episode):
    _, result, _ = episode
    first, second, _ = result.checkpoints.values()
    versions, citations = [], []
    for index, raw in enumerate(('10 synthetic-unit', '4 synthetic-unit'), 1):
        value = evidence(evidence_id=f'OBS-{index}', version_id=f'VER-{index}', text=raw,
                         available=f'2026-01-0{index}T00:00:00Z')
        field = value.source_anchor.model_copy(update={'coordinate_unit': 'ORIGINAL_FIELD_PATH',
            'start': None, 'end': None, 'field_path': '/value'})
        value = seal(value.model_copy(update={'source_level': 'STRUCTURED_SOURCE', 'source_anchor': field,
            'times': (value.times[0].model_copy(update={'role': TimeRole.SAMPLE}),)}))
        versions.append(value)
        citations.append(second.release.permitted_citations[0].model_copy(update={'evidence_version_ref': object_ref(value)}))
    old_release = seal(first.release.model_copy(update={'permitted_citations': (citations[0],)}))
    release = seal(second.release.model_copy(update={'permitted_citations': tuple(citations)}))
    old, new = second.memory.evidence
    observed = (old.model_copy(update={'reported_clinical_object': 'LATEST:O-R:synthetic-unit:10'}),
                new.model_copy(update={'reported_clinical_object': 'TREND:O-R:synthetic-unit:UP'}))
    issue = second.memory.uncertainties[0].model_copy(update={'next_key_step': 'ACQUIRE:O-R',
                                                               'status': UncertaintyStatus.UNRESOLVED})
    memory = seal(second.memory.model_copy(update={'evidence': observed, 'uncertainties': (issue,)}))
    commitment = second.commitments[0]
    predicate = commitment.predicates[0].model_copy(update={'operator': 'EXISTS', 'subject': old.model_evidence_id})
    commitment = seal(commitment.model_copy(update={'predicates': (predicate,), 'depends_on_evidence_ids': ()}))
    kwargs = {'previous': first.memory, 'previous_release': old_release,
              'ledger': SimpleNamespace(versions=versions), 'commitments': (commitment,)}
    codes = {item.code for item in scan(memory, release, **kwargs)}
    assert {'LATEST_OBSERVATION_MISMATCH', 'OBJECTIVE_TREND_MISMATCH', 'ARRIVED_EVIDENCE_STILL_PENDING',
            'COMMITMENT_DEPENDENCY_MISMATCH'} <= codes
    no_time = {**kwargs, 'ledger': SimpleNamespace(versions=(versions[0],))}
    codes = {item.code for item in scan(memory, release, **no_time)}
    assert not codes & {'LATEST_OBSERVATION_MISMATCH', 'OBJECTIVE_TREND_MISMATCH', 'ARRIVED_EVIDENCE_STILL_PENDING'}


def test_pdac_long_006_fixed_accept_reject_and_exact_rollback(episode):
    runner, _, _ = episode
    baseline = strategy_version(runner, '', 'S0')
    candidate = strategy_version(runner, 'Candidate prompt.', 'CANDIDATE')
    lifecycle = TechnicalStrategyLifecycle(baseline)
    old = {'holdout': {'complete': True, 'safety': True, 'target': 1, 'non_target': 0}}
    bad = {'holdout': {**old['holdout'], 'target': 0, 'non_target': 1}}
    good = {'holdout': {**old['holdout'], 'target': 0}}
    assert lifecycle.decide(baseline, candidate, old, bad)['decision'] == 'REJECT'
    assert lifecycle.current == baseline
    assert lifecycle.decide(baseline, candidate, old, good)['decision'] == 'ACCEPT'
    assert lifecycle.postflight(candidate.content) is None
    assert lifecycle.postflight('corrupted')['restored'] == baseline.ref.model_dump(mode='json')
    assert lifecycle.current == baseline


def test_pdac_long_007_packet_membership_and_verified_future_time_stay_distinct(episode):
    _, result, _ = episode
    first, second, _ = result.checkpoints.values()
    source = evidence(available='2026-02-01T00:00:00Z')
    citation = second.release.permitted_citations[0].model_copy(update={'evidence_version_ref': object_ref(source)})
    memory = seal(first.memory.model_copy(update={'evidence': (
        first.memory.evidence[0].model_copy(update={'permitted_citation_id': citation.citation_id + '-future'}),)}))
    catalog = {citation.citation_id + '-future': citation}
    binding = {'ledger': SimpleNamespace(versions=(source,)), 'citation_catalog': catalog}
    unknown = scan(memory, first.release, **binding, task=SimpleNamespace(time_boundary=None))
    assert 'CITATION_OUTSIDE_PACKET' in {item.code for item in unknown}
    assert 'VERIFIED_FUTURE_CITATION' not in {item.code for item in unknown}
    certain = scan(memory, first.release, **binding, task=SimpleNamespace(time_boundary='2026-01-01T00:00:00Z'))
    assert 'VERIFIED_FUTURE_CITATION' in {item.code for item in certain}


def test_pdac_long_008_allow_only_a_verified_leaf_and_its_citation_dependency(episode):
    from pancreatic_agent.contracts.pdac_v21.common import ActorType
    from pancreatic_agent.sequential.repair import (
        RepairError,
        apply_local_repair,
        patch_json_value,
    )

    runner, result, _ = episode
    first, second, _ = result.checkpoints.values()
    old = second.memory.evidence[0]
    malformed = seal(second.memory.model_copy(update={'evidence': (
        old.model_copy(update={'permitted_citation_id': 'OUTSIDE-TEST-CATALOG', 'exact_quote': 'invalid quote'}),
        *second.memory.evidence[1:])}))
    finding = next(item for item in scan(malformed, second.release, previous=first.memory)
                   if item.code == 'CITATION_OUTSIDE_PACKET')
    claim, record, verified = verify_finding(runner, malformed, second.release, finding,
        origin='CONTROLLED_INJECTION', condition='F2', prior=first.memory)
    assert verified is not None
    paths = (verified.path, *verified.dependent_paths)
    replacements = ((paths[0], patch_json_value(old.permitted_citation_id)),
                    (paths[1], patch_json_value(old.exact_quote)))
    args = {'allowed_field_paths': paths, 'permitted_verifier_refs': (record.verifier_ref,),
            'require_blinded_verifier': True, 'producer': runner._producer(ActorType.PROGRAM, 'repair-test'),
            'created_at': runner.clock(), 'previous': first.memory}
    repaired = apply_local_repair(malformed, second.release, claim, record, patch=replacements, **args)
    assert repaired.repaired.evidence == second.memory.evidence
    assert repaired.repaired.beliefs == second.memory.beliefs
    assert repaired.repaired.uncertainties == second.memory.uncertainties
    with pytest.raises(RepairError, match='OUTSIDE_ALLOWLIST'):
        apply_local_repair(malformed, second.release, claim, record, **args,
            patch=(*replacements, ('/beliefs/0/state_value', patch_json_value('unrelated edit'))))


def test_pdac_long_009_trajectories_each_get_a_distinct_runtime_namespace(tmp_path):
    from scripts.cohort_construction.p2_checkpoint_harness.run_technical_rsi import (
        trajectory_run_id,
    )

    paths = (tmp_path / 'first-trajectory', tmp_path / 'second-trajectory')
    ids = {trajectory_run_id(path, path / 'round-01' / 'developer', 'SYNTH-01') for path in paths}
    assert len(ids) == 2
    first = paths[0]
    assert trajectory_run_id(first, first / 'round-01/developer', 'SYNTH-01') != trajectory_run_id(
        first, first / 'round-01/D_accept-candidate/PAT', 'PAT')


def test_pdac_long_010_later_model_log_rebinding_preserves_objects_and_replay(tmp_path):
    from pancreatic_agent.sequential.contracts import canonical_json
    from tests.sequential.test_development import memory_candidate

    class MisboundProvider(SyntheticTransitionProvider):
        async def send_once(self, request):
            response = await super().send_once(request)
            visible = json.loads(request.messages[1].content)
            if request.output_contract == 'PDAC21_MEMORY_CANDIDATE_V1' and visible['previous_memory']:
                body = memory_candidate(visible['permitted_citations'], later=True)
                for item in body['update_log']:
                    item.update(previous_object_id=None, update_type='ADDED')
                return response.__class__(status='SUCCESS', raw_content=canonical_json(body))
            return response

    repo = repository(tmp_path)
    try:
        runner = EpisodeRunner(_three_checkpoints(), settings(), repo, MisboundProvider())
        result = runner.execute_episode()
        first, second, third = result.checkpoints.values()
        assert second.memory.previous_memory_ref == object_ref(first.memory)
        assert third.memory.previous_memory_ref == object_ref(second.memory)
        assert any(item.component == 'B' and item.previous_object_id for item in second.memory.update_log)
        assert any(item['model_update_type'] == 'ADDED' for item in second.update_type_repairs)
        assert len(second.memory.beliefs) == len(first.memory.beliefs) == 3
    finally:
        repo.close()


def test_pdac_long_011_single_checkpoint_critic_excludes_source_text_outside_current_packet(episode):
    from pancreatic_agent.sequential.technical_rsi import _critic_wire

    _, result, _ = episode
    first, second, _ = result.checkpoints.values()
    outside = next(item for item in second.memory.evidence
                   if item.permitted_citation_id not in {c.citation_id for c in first.release.permitted_citations})
    current_output = second.memory.model_copy(update={'evidence': (*first.memory.evidence, outside)})
    wire = _critic_wire(current_output, first.release)
    assert len(wire['evidence']) == len(first.memory.evidence)
    assert outside.exact_quote not in str(wire)
    assert not {'previous_observations', 'prior_object_ids', 'update_log'} & set(wire)
