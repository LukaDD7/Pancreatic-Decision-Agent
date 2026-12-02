from __future__ import annotations

import json
from dataclasses import replace

import pytest

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef, Usage
from pancreatic_agent.sequential.belief_state import BELIEF_STATE_POLICY
from pancreatic_agent.sequential.chronology_acceptance import METRIC, checkpoint_observation, compare_chronology
from pancreatic_agent.sequential.chronology_evolution import generate_learning_unit, generate_strategy, program_feedback, repairability
from pancreatic_agent.sequential.cognitive_audit import CognitiveAuditError, verify_operation_checkpoint
from pancreatic_agent.sequential.cognitive_episode import CognitiveEpisodeRunner
from pancreatic_agent.sequential.contracts import canonical_json
from pancreatic_agent.sequential.evidence_chronology import CHRONOLOGY_WIRE, exact_packet_visibility
from pancreatic_agent.sequential.historical_evidence import CHRONOLOGY_TOOLS
from pancreatic_agent.sequential.memory_skills import SKILL_TOOL_NAME, MemorySkill, SkillBank
from pancreatic_agent.sequential.model_gateway import ProviderObservation
from pancreatic_agent.sequential.technical_rsi import Budget, TechnicalStrategyLifecycle, strategy_version
from tests.sequential.test_cognitive_operations import observation, op
from tests.sequential.test_development import repository, settings
from tests.sequential.test_historical_evidence import CARRIED, CURRENT, FIRST, OLD_ONLY, _case, _decision, _scope, _tool


def _skill():
    ref = ArtifactRef(artifact_id='SYNTH-REF', revision_id='1', sha256='a' * 64,
                      hash_domain='CANONICAL_JSON_SHA256', media_type='application/json')
    return MemorySkill(skill_id='memory-compare', version=1, applicable_component='MEMORY',
        checkpoint_scope='PREVIOUS_MEMORY_AVAILABLE', trigger='When a comparison is relevant.',
        procedure=('Compare the excerpts to establish whether they refer to the same observation.',),
        allowed_tools=('retrieve_historical_evidence',),
        exit_and_uncertainty_conditions='Record uncertainty when the evidence is ambiguous.',
        expected_behavior='Keep evidence with a bound comparison when it is available.',
        learning_unit_ref=ref, verified_feedback_refs=(ref,), generation_ref=ref)


class ChronologyProvider:
    offline_fixture = True

    def __init__(self, behavior, *, select_version=1):
        self.behavior = behavior
        self.select_version = select_version
        self.requests = []

    async def send_once(self, request):
        self.requests.append(request)
        body = json.loads(request.messages[1].content)
        if request.output_contract != CHRONOLOGY_WIRE:
            assert not request.tools and 'memory_skill_catalog' not in body and len(request.messages) == 2
            result = _decision()
        elif body['previous_memory'] is None:
            assert body['memory_skill_catalog'] == []
            result = {'operations': []}
        else:
            if self.behavior == 'skill':
                if len(request.messages) == 2:
                    catalog, = body['memory_skill_catalog']
                    assert 'procedure' not in catalog
                    return self.tool(_tool({'skill_id': catalog['skill_id'], 'version': self.select_version,
                                            'reason': 'This task warrants source comparison.'}, name=SKILL_TOOL_NAME, id='select'))
                feedback = json.loads(request.messages[-1].content)
                if feedback['status'] == 'LOADED':
                    assert 'learning_unit_ref' not in feedback['skill']
                    return self.tool(_tool({'query': OLD_ONLY, 'intended_use': 'COMPARE_CLINICAL_EVENT'}))
            evidence = next(row for row in body['permitted_citations'] if CARRIED in row['exact_quote'])
            main = observation({**evidence, 'exact_quote': CARRIED}, 'new_current')
            result = {'operations': [] if self.behavior == 'drop' else [main]}
            if self.behavior == 'uncertain':
                main['event_assessment'] = {'relation': 'UNKNOWN', 'uncertainty': 'EVENT_IDENTITY'}
            if self.behavior == 'forged':
                main['event_assessment'] = {'relation': 'NEW_MEASUREMENT',
                    'comparison_excerpts': [{'citation_id': 'HIST-aaaa', 'exact_quote': OLD_ONLY}]}
            if self.behavior == 'skill' and feedback['status'] == 'MATCHED':
                match, = feedback['matches']
                append = observation({**match, 'exact_quote': OLD_ONLY}, 'new_history')
                append['evidence_change'] = 'HISTORICAL_OBSERVATION'
                main['event_assessment'] = {'relation': 'SAME_OBSERVATION',
                    'comparison_excerpts': [{'citation_id': match['citation_id'], 'exact_quote': OLD_ONLY}]}
                result['operations'].append(append)
                result['skill_application'] = {'skill_id': 'memory-compare', 'version': 1, 'targets': ['new_current', 'new_history']}
        if self.behavior == 'statuses' and request.output_contract == CHRONOLOGY_WIRE and result['operations']:
            result['operations'].extend([
                op('ADD', 'B', 'new_belief', {'dimension': 'BIOLOGY', 'belief_type': 'DIAGNOSTIC_CERTAINTY',
                   'state_value': 'synthetic assessment pending', 'status': 'INDETERMINATE',
                   'support_evidence_ids': ['new_current'], 'reason': 'Synthetic comparison pending.'}),
                op('ADD', 'U', 'new_question', {'question': 'Synthetic follow-up question',
                   'next_key_step': None, 'existence': 'PRESENT', 'status': 'UNRESOLVED', 'blocking': 'UNCERTAIN',
                   'support_evidence_ids': ['new_current'], 'potentially_decisive_evidence': None}),
            ])
        return ProviderObservation(status='SUCCESS', raw_content=canonical_json(result),
            usage=Usage(status='REPORTED', prompt_tokens=5, completion_tokens=7, total_tokens=12))

    @staticmethod
    def tool(call):
        return ProviderObservation(status='TOOL_CALLS', finish_reason='tool_calls', tool_calls=(call,))


def _run(root, behavior, *, bank=None, select_version=1):
    harness = _case()
    repo = repository(root)
    provider = ChronologyProvider(behavior, select_version=select_version)
    runner = CognitiveEpisodeRunner(harness, replace(settings(), memory_policy_version=BELIEF_STATE_POLICY,
        max_model_requests=12), repo, provider, historical_retrieval=True, skill_bank=bank or SkillBank())
    rows = {}
    episode = runner.execute_episode(checkpoint_limit=2, observe=lambda frame, previous, edge: rows.update({
        frame.release.checkpoint_ref.artifact_id: checkpoint_observation(harness, previous, frame, repo.artifacts, edge)}))
    repo.close()
    return runner, episode, rows, provider.requests


def test_pdac_skill_001_optional_selection_and_history_are_audited_through_operations(tmp_path):
    bank = SkillBank().with_skill(_skill())
    runner, ep, rows, requests = _run(tmp_path, 'skill', bank=bank)
    row = rows[CURRENT]
    assert row['audit']['skill_load_attempts'] == row['audit']['historical_tool_calls'] == 1
    assert row['skill_application']['status'] == 'MODEL_ATTRIBUTED'
    assert row['historical_E_operation_indices'] == [1]
    assert row['historical_comparison_operation_indices'] == [0]
    assert row['tool_events'][1]['tool_listed_in_loaded_skill'] is True
    assert row['tool_events'][1]['intended_use'] == 'COMPARE_CLINICAL_EVENT'
    assert row['opportunities'][0]['event']['clinical_semantic_verification'] == 'PENDING'
    assert len(row['opportunities']) == 2 and not rows[FIRST]['opportunities']
    assert all(req.tools == CHRONOLOGY_TOOLS for req in requests if req.output_contract == CHRONOLOGY_WIRE)

    prior, frame = ep.checkpoints.values()
    execution = {**frame.operation_execution, 'evidence_chronology': {'version': 'forged'}}
    false_ref = runner.artifacts.put_immutable({k: v for k, v in execution.items() if k != 'execution_ref'},
                                              artifact_id='FALSE-CHRONOLOGY', revision_id='1')
    execution['execution_ref'] = false_ref.model_dump(mode='json')
    with pytest.raises(CognitiveAuditError, match='AUDIT_EVIDENCE_CHRONOLOGY_CHANGED'):
        verify_operation_checkpoint(runner.harness, prior, replace(frame, operation_execution=execution),
                                    runner.artifacts, 'MEDIATED', transition=ep.schedule[1][2])


def test_pdac_skill_002_unknown_catalog_version_does_not_load_or_attribute(tmp_path):
    bank = SkillBank().with_skill(_skill())
    with pytest.raises(ValueError, match='SKILL_VERSION_MUST_ADVANCE'):
        bank.with_skill(_skill())
    assert bank.with_skill(_skill().model_copy(update={'version': 2})).skills[0].version == 2
    _, _, rows, _ = _run(tmp_path, 'skill', bank=bank, select_version=2)
    row = rows[CURRENT]
    assert row['audit']['skill_load_attempts'] == 1 and not row['audit']['skill_loaded']
    assert row['tool_events'][0]['response'] == {'status': 'NOT_AVAILABLE'}
    assert row['audit']['historical_tool_calls'] == 0
    assert row['skill_application']['status'] == 'NOT_REPORTED'


def test_pdac_skill_003_frozen_target_keeps_source_truth_independent_and_retains_observation(tmp_path):
    _, _, baseline, _ = _run(tmp_path / 'base', 'unreported')
    trial_runner, _, uncertain, _ = _run(tmp_path / 'uncertain', 'uncertain')
    _, _, forged, _ = _run(tmp_path / 'forged', 'forged')
    _, _, dropped, _ = _run(tmp_path / 'dropped', 'drop')
    point, = baseline[CURRENT]['opportunities']
    assert point['memory_incorporation'] == 'FIRST_ANCHORED_INCORPORATION'
    assert point['source_permission']['state_parent_packet'] == 'EXACT_SPAN_IN_PACKET'
    assert point['event']['agent_relation'] is None
    uncertain_point, = uncertain[CURRENT]['opportunities']
    assert uncertain_point['event']['agent_relation'] == 'UNKNOWN'
    assert uncertain[CURRENT]['legacy_target'] == baseline[CURRENT]['legacy_target'] == 1
    forged_point, = forged[CURRENT]['opportunities']
    assert forged_point['event']['binding'] == 'UNBOUND'
    from pancreatic_agent.sequential.cognitive_operations import SourceSpan

    span = SourceSpan.model_validate(point['anchor']).model_copy(update={'permitted_text_sha256': 'f' * 64})
    assert exact_packet_visibility(span, _scope(trial_runner.harness, FIRST)) == 'UNKNOWN_PROJECTION'

    first, second, detail = compare_chronology(baseline, uncertain, (FIRST, CURRENT), resource_limits_passed=True)
    assert (first['target'], second['target']) == (1, 0) and second['non_target'] == 0
    assert detail['baseline_opportunities'] == 1 and second['safety']
    _, second, detail = compare_chronology(baseline, dropped, (FIRST, CURRENT), resource_limits_passed=True)
    assert second['target'] == detail['lost_opportunity_anchors'] == 1 and second['non_target'] == 1
    _, second, _ = compare_chronology(baseline, uncertain, (FIRST, CURRENT), resource_limits_passed=False)
    assert not second['safety']


class ModifierProvider:
    offline_fixture = True

    def __init__(self):
        self.contexts = []

    async def send_once(self, request):
        body = json.loads(request.messages[1].content)
        if 'json' not in ' '.join(message.content for message in request.messages).lower():
            return ProviderObservation(status='PROVIDER_ERROR', error_code='PROVIDER_HTTP_ERROR', http_status=400)
        self.contexts.append(body)
        if 'LEARNING_UNIT' in request.output_contract:
            result = {'problem_pattern': 'An observation lacks a traceable event comparison.',
                      'evidence_scope': 'Audited operations and exact prior packet permissions.',
                      'transferable_rule': 'Bind a valid comparison or explicitly record uncertainty.',
                      'hypothesis': 'A task specific check may improve assessment coverage.'}
        elif 'PROMPT_PATCH' in request.output_contract:
            result = {'new_prompt': 'Keep observations and attach a comparison or explicit uncertainty.',
                      'hypothesis': 'The extra check may improve assessment coverage.'}
        else:
            procedure = _skill().loadable_content()
            skill_id = procedure.pop('skill_id')
            procedure.pop('version')
            result = {'operation': 'CREATE', 'skill_id': skill_id, 'skill': procedure,
                      'hypothesis': 'Optional selection may improve assessment coverage.'}
        return ProviderObservation(status='SUCCESS', raw_content=canonical_json(result))


def test_pdac_skill_004_one_verified_unit_feeds_two_typed_patches(tmp_path):
    learner, ep, rows, _ = _run(tmp_path / 'dev', 'unreported')
    repo = repository(tmp_path / 'modifier')
    stable_settings = replace(settings(), memory_policy_version=BELIEF_STATE_POLICY, condition='S_long')
    provider = ModifierProvider()
    runner = CognitiveEpisodeRunner(learner.harness, stable_settings, repo, provider,
                                     historical_retrieval=True, skill_bank=SkillBank())
    try:
        repo.ensure_run(runner.settings.run_id, runner.settings.patient_id, 'D_evo', max_model_requests=3)
        runner._authorize_run([CURRENT], extra_contracts={"PDAC21_CHRONOLOGY_LEARNING_UNIT_V1",
            "PDAC21_CHRONOLOGY_PROMPT_PATCH_V1", "PDAC21_CHRONOLOGY_SKILL_PATCH_V1"})
        fixed = learner._store(METRIC, 'SYNTH-FROZEN-DEFINITION')
        signals = program_feedback(learner, ep.checkpoints[CURRENT], rows[CURRENT], fixed)
        claim, record, _ = signals[0]
        assert claim.producer.actor_id != record.producer.actor_id
        proof = json.loads(learner.artifacts.read(record.reference_ref))
        assert runner._store(proof, record.reference_ref.artifact_id) == record.reference_ref
        analysis = repairability(signals)
        context = runner._store(analysis, 'SYNTH-REPAIRABILITY')
        parent = strategy_version(runner, '', 'S0', skill_bank=SkillBank())
        unit, lesson = generate_learning_unit(runner, parent, signals, analysis, analysis_ref=context)
        prompt, v_prompt, _ = generate_strategy(runner, parent, unit, lesson, Budget(), 'PROMPT')
        skill, v_skill, draft = generate_strategy(runner, parent, unit, lesson, Budget(), 'SKILL')
        assert prompt.learning_unit_ids == skill.learning_unit_ids == (unit.learning_unit_id,)
        assert prompt.parent_system_ref == skill.parent_system_ref == parent.ref
        assert v_prompt.skill_bank == parent.skill_bank and v_skill.content == parent.content == ''
        assert draft.verified_feedback_refs == unit.supported_verification_refs
        for payload in provider.contexts:
            assert OLD_ONLY not in canonical_json(payload) and CARRIED not in canonical_json(payload)
        assert provider.contexts[1]['learning_unit'] == provider.contexts[2]['learning_unit']
        passing, improving = {'complete': True, 'safety': True, 'target': 1, 'non_target': 0}, {
            'complete': True, 'safety': True, 'target': 0, 'non_target': 0}
        life = TechnicalStrategyLifecycle(parent)
        assert life.decide(parent, v_skill, {'P': passing}, {'P': improving})['decision'] == 'ACCEPT'
        assert life.postflight(v_skill.content, persisted_skill_bank=SkillBank())['decision'] == 'ROLLBACK'
        assert life.current == parent
    finally:
        repo.close()


def test_pdac_skill_005_checkpoint_collects_typed_beliefs_and_uncertainties(tmp_path):
    _, _, rows, _ = _run(tmp_path, 'statuses')
    assert rows[CURRENT]['belief_status'] == {'INDETERMINATE': 1}
    assert rows[CURRENT]['uncertainty_status'] == {'UNRESOLVED': 1}


def test_pdac_skill_006_recovers_sealed_provider_outputs_without_invocation(tmp_path):
    from types import SimpleNamespace

    from pancreatic_agent.sequential.episode_runner import model_usage
    from pancreatic_agent.sequential.replay import object_ref
    from scripts.cohort_construction.p2_checkpoint_harness.run_development_transition import _write_private
    from scripts.cohort_construction.p2_checkpoint_harness.run_skill_evolution import recover_checkpoint

    runner, ep, observations, requests = _run(tmp_path, 'statuses')
    prior, observed = ep.checkpoints.values()
    strategy = SimpleNamespace(ref=runner._store({'content': ''}, 'SYNTH-STRATEGY'))
    _write_private(tmp_path / 'failure.json', {'error': "AttributeError: 'str' object has no attribute 'value'"})
    _write_private(tmp_path / 'fixed_input.json', {'parent_memory': object_ref(prior.memory).model_dump(mode='json'),
        'release': object_ref(observed.release).model_dump(mode='json'),
        'strategy': strategy.ref.model_dump(mode='json')})
    _write_private(tmp_path / 'provider_accounting.json', {'model_usage': model_usage(observed.calls)})
    frame, evaluated = recover_checkpoint(tmp_path, runner.harness, ep.schedule, 1, (prior,), ep.receipt, strategy)
    assert evaluated == observations[CURRENT] and frame.calls == observed.calls
    assert len(requests) == 4
    strategy.ref = strategy.ref.model_copy(update={'sha256': 'f' * 64})
    with pytest.raises(ValueError, match='RECOVERY_FROZEN_D_EVO_INPUT_MISMATCH'):
        recover_checkpoint(tmp_path, runner.harness, ep.schedule, 1, (prior,), ep.receipt, strategy)


def test_pdac_skill_007_reuse_requires_same_baseline_and_provider_wire(tmp_path):
    from scripts.cohort_construction.p2_checkpoint_harness.run_development_transition import _write_private
    from scripts.cohort_construction.p2_checkpoint_harness.run_skill_evolution import replay_acceptance_s0

    root = tmp_path / 'source'
    runner, episode, observations, requests = _run(root, 'statuses')
    receipt = episode.receipt
    _write_private(root / 'episode_receipt.json', receipt)
    budget = Budget(provider_calls=12).__dict__
    _write_private(root / 'provider_accounting.json', {'budget': {
        'contract': budget, 'provider_attempts': len(requests), 'token_capacity_reserved': 120_000,
    }})
    provider = receipt['model_config']
    policy = {'per_arm_budget': budget, 'model': receipt['model'], 'thinking': provider['provider_thinking'],
              **{key: provider[key] for key in ('max_output_tokens', 'temperature', 'fresh_client_per_request',
                                               'timeout_seconds')}}
    parent = strategy_version(runner, '', 'S0', skill_bank=SkillBank())
    args = (root, runner.harness, episode.schedule, receipt['patient_id'], receipt['episode_id'])
    rows, status = replay_acceptance_s0(tmp_path / 'reused', *args, policy, parent)
    assert rows == observations and status['reused_audited_baseline'] and len(requests) == 4
    with pytest.raises(ValueError, match='REUSED_BASELINE_NOT_MATCHED_TO_FROZEN_SCOPE'):
        replay_acceptance_s0(tmp_path / 'rejected', *args, {**policy, 'temperature': 1}, parent)


def test_pdac_skill_008_private_projection_preserves_method_and_elides_clinical_text():
    from scripts.cohort_construction.p2_checkpoint_harness.export_skill_evolution import (
        PROTECTED, _claim_text, _usage,
    )

    claim = {'defect_type': 'SOURCE_ALREADY_PERMITTED', 'claim':
        'This E ADD is tagged NEW_OBSERVATION, but the identical sample quote (DO_NOT_EXPORT) already appears in '
        'the prior permitted source BEFORE-SOURCE-aaaa, the same anchored span as AFTER-SOURCE-aaaa.'}
    projected = _claim_text(claim, 'claim')
    assert 'prior permitted source' in projected and 'DO_NOT_EXPORT' not in projected and 'aaaa' not in projected
    assert not PROTECTED.search(projected)
    assert _usage({'logical_calls': 1, 'usage': {'total_tokens': 17}})['known_usage'] is None
