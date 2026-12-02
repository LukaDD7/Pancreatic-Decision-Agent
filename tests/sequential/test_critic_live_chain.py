from __future__ import annotations

import json
import sqlite3

import pytest

from pancreatic_agent.contracts.pdac_v21.common import Usage
from pancreatic_agent.sequential.contracts import canonical_json
from pancreatic_agent.sequential.critic_execution import prepare_critic_case
from pancreatic_agent.sequential.development import (
    DevelopmentReplaySettings,
    DevelopmentTransitionRunner,
)
from pancreatic_agent.sequential.model_gateway import ProviderObservation
from pancreatic_agent.sequential.persistence import ArtifactRepository, RunRepository
from scripts.cohort_construction.p2_checkpoint_harness.run_development_critic_suite import (
    load_source_checkpoints,
    run_critic_suite,
)
from tests.sequential.test_ablation_live_chain import case
from tests.sequential.test_development import SyntheticTransitionProvider


class CriticProvider:
    offline_fixture = True

    def __init__(self, *, fault=None, no_claims=False, literal_quote_claim=False):
        self.requests = []
        self.fault, self.no_claims = fault, no_claims
        self.literal_quote_claim = literal_quote_claim

    async def send_once(self, request):
        self.requests.append(request)
        visible = json.loads(request.messages[1].content)
        if request.output_contract == 'PDAC21_CRITIC_METADATA_REPAIR_V1':
            body = {'metadata': [{
                'claim_id': row['claim_id'], 'defect_type': 'UNSUPPORTED_ASSERTION',
                'feedback_kind': 'CLINICAL_EVALUATION', 'field_path': '/assertion_state'}
                for row in visible['locked_claim_metadata']]}
            if self.fault == 'METADATA_REPAIR_OUTSIDE_SCOPE':
                body['metadata'][0]['claim'] = '越权临床改写'
        elif request.output_contract == 'PDAC21_CRITIC_PRELIMINARY_V1':
            source = next(row for row in visible['content'] if row['group'] == 'SOURCE')
            body = {'current_assessment': '虚构临时判断', 'unresolved_questions': ['虚构待核问题'],
                    'provisional_mode': 'HOLD_FOR_EVIDENCE', 'supporting_content_ids': [source['content_id']]}
        else:
            target = next(row for row in visible['content'] if row['side'] == 'AFTER' and row['group'] == 'E')
            source = next(row for row in visible['content'] if row['side'] == 'AFTER' and row['group'] == 'SOURCE')
            target_id = 'BEFORE-UNPERMITTED' if self.fault == 'UNKNOWN_TARGET' else target['content_id']
            evidence_id = 'FUTURE-NOT-PERMITTED' if self.fault == 'UNKNOWN_SOURCE' else source['content_id']
            body = {'overall_assessment': '虚构待独立核验意见', 'claims': [] if self.no_claims else [{
                'claim_id': 'ONE', 'target_content_id': target_id, 'field_path': '/assertion_state',
                'defect_type': 'UNSUPPORTED_ASSERTION', 'feedback_kind': 'CLINICAL_EVALUATION',
                'claim': '虚构解释，不能自证', 'evidence_content_ids': [evidence_id],
                'expected_local_change': '待独立审核后判断是否修改'}]}
            if self.fault in {'METADATA', 'METADATA_REPAIR_OUTSIDE_SCOPE'}:
                body['claims'][0].update(defect_type='CLINICAL_EVALUATION', field_path='assertion_state')
            if self.literal_quote_claim and body['claims']:
                body['claims'][0].update(defect_type='QUOTE_NOT_VERBATIM', feedback_kind='FACT', field_path='/exact_quote')
        return ProviderObservation(status='SUCCESS', raw_content=canonical_json(body),
                                   provider_request_id='synthetic-critic-' + str(len(self.requests)),
                                   usage=Usage(status='REPORTED', prompt_tokens=10, completion_tokens=20, total_tokens=30))


def source(tmp_path):
    harness, episode, transition, preflight = case()
    directory = tmp_path / 'source'
    repo = RunRepository(directory / 'runs.sqlite3', ArtifactRepository(directory / 'artifacts'))
    runner = DevelopmentTransitionRunner(harness, DevelopmentReplaySettings(
        run_id='CRITIC-SOURCE', patient_id='SYNTH-01', episode_id=episode.episode_id,
        model='synthetic', system_version='SYNTH', memory_policy_version='SYNTH', code_commit='SYNTH'),
        repo, SyntheticTransitionProvider(reported_usage=True))
    result = runner.execute(transition.transition_id)
    (directory / 'development_receipt.json').write_text(canonical_json(result.receipt))
    repo.close()
    checkpoints, _ = load_source_checkpoints(harness, transition, directory)
    return prepare_critic_case(harness, transition, *checkpoints), preflight


def test_eh_b_001_full_source_to_independent_preliminary_and_three_critic_conditions(tmp_path):
    prepared, preflight = source(tmp_path)
    provider = CriticProvider()
    output = tmp_path / 'critic'
    result = run_critic_suite(prepared, output, provider=provider, model='synthetic',
                              preflight=preflight, run_prefix='CRITIC-TEST')
    assert result['status'] == 'COMPLETED'
    assert result['completed_condition_count'] == result['planned_condition_count'] == 3
    assert result['claim_count'] == 3
    assert not result['local_repair_performed'] and not result['independent_verification_created']
    assert len(provider.requests) == 6
    final = []
    prelim = []
    for request in provider.requests:
        visible = json.loads(request.messages[1].content)
        if request.output_contract == 'PDAC21_CRITIC_PRELIMINARY_V1':
            assert all(row['side'] == 'AFTER' and row['group'] in {'TASK', 'SOURCE'}
                       for row in visible['content'])
            assert 'alignment_rows' not in visible and 'locked_preliminary' not in visible
            prelim.append(request.request_id)
        else:
            final.append(visible)
    f0 = next(row for row in final if all(item['side'] == 'AFTER' for item in row['content']))
    f2 = next(row for row in final if 'alignment_rows' in row)
    f1 = next(row for row in final if row is not f0 and row is not f2)
    assert f1['content'] == f2['content']
    assert f1['locked_preliminary']['ref'] != f2['locked_preliminary']['ref']
    assert len(set(prelim)) == 3
    assert all(row['before_content_id'].startswith('BEFORE-')
               and row['after_content_id'].startswith('AFTER-') for row in f2['alignment_rows'])
    for condition in ('F0', 'F1', 'F2'):
        con = sqlite3.connect(output / condition / 'runs.sqlite3')
        assert con.execute('SELECT COUNT(*) FROM model_invocations').fetchone()[0] == 2
        assert con.execute('SELECT COUNT(*) FROM review_assignments').fetchone()[0] == 0
        con.close()
    pending = json.loads((output / 'pending_independent_verification.json').read_text())
    assert len(pending['claims']) == 3 and pending['verification_records_created'] is False


@pytest.mark.parametrize('fault', ['UNKNOWN_TARGET', 'UNKNOWN_SOURCE'])
def test_eh_b_001_critic_cannot_bind_claims_to_unseen_outputs_or_sources(tmp_path, fault):
    prepared, preflight = source(tmp_path)
    result = run_critic_suite(prepared, tmp_path / 'critic', provider=CriticProvider(fault=fault),
                              model='synthetic', preflight=preflight, run_prefix='CRITIC-FAIL')
    assert result['status'] == 'INCOMPLETE' and result['completed_condition_count'] == 0
    assert result['claim_count'] == 0


def test_eh_b_001_zero_claims_is_valid_and_does_not_fabricate_repair_or_learning(tmp_path):
    prepared, preflight = source(tmp_path)
    result = run_critic_suite(prepared, tmp_path / 'critic', provider=CriticProvider(no_claims=True),
                              model='synthetic', preflight=preflight, run_prefix='CRITIC-ZERO')
    assert result['status'] == 'COMPLETED' and result['claim_count'] == 0
    assert not result['learning_or_rsi_performed']


def test_eh_b_002_real_failure_wire_schema_and_current_only_scope_are_explicit(tmp_path):
    prepared, preflight = source(tmp_path)
    provider = CriticProvider(no_claims=True)
    result = run_critic_suite(prepared, tmp_path / 'critic', provider=provider, model='synthetic',
                              preflight=preflight, run_prefix='CRITIC-SCHEMA')
    assert result['status'] == 'COMPLETED'
    for request in provider.requests:
        if request.output_contract != 'PDAC21_CRITIC_FEEDBACK_V1':
            continue
        visible = json.loads(request.messages[1].content)
        contract = json.loads(request.messages[0].content.split('\n', 1)[1])
        properties = contract['response_schema']['properties']['claims']['items']['properties']
        assert properties['defect_type']['type'] == properties['feedback_kind']['type'] == 'string'
        assert visible['locked_preliminary']['ref']['artifact_id'] not in properties['target_content_id']['enum']
        for atom in visible['content']:
            if atom['group'] == 'PLAN' and atom['source_ref']:
                assert isinstance(atom['content'], dict) and atom['object_key'] in atom['content']
    assert all(item['source_ref'] is not None for item in prepared.visible(current_only=True))


def test_eh_b_003_literal_verifier_reads_locked_sources_and_refutes_false_quote_claims(tmp_path):
    from scripts.cohort_construction.p2_checkpoint_harness.verify_development_critic_sources import (
        execute,
    )
    prepared, preflight = source(tmp_path)
    result = run_critic_suite(prepared, tmp_path / 'critic', provider=CriticProvider(literal_quote_claim=True),
                              model='synthetic', preflight=preflight, run_prefix='CRITIC-LITERAL')
    assert result['status'] == 'COMPLETED'
    verified = execute(tmp_path / 'critic', tmp_path / 'source', tmp_path / 'verification')
    assert verified['literal_verified_count'] == verified['refuted_count'] == 3
    assert verified['supported_count'] == 0
    assert verified['pending_independent_semantic_or_clinical_count'] == 0
    assert not verified['local_repair_performed']
    assert all(record['blinded_to_critic_rationale'] for record in verified['records'])


def test_eh_b_003_clinical_claims_remain_pending_without_program_clinical_verdict(tmp_path):
    from scripts.cohort_construction.p2_checkpoint_harness.verify_development_critic_sources import (
        execute,
    )
    prepared, preflight = source(tmp_path)
    run_critic_suite(prepared, tmp_path / 'critic', provider=CriticProvider(), model='synthetic',
                      preflight=preflight, run_prefix='CRITIC-CLINICAL')
    verified = execute(tmp_path / 'critic', tmp_path / 'source', tmp_path / 'verification')
    assert verified['literal_verified_count'] == verified['supported_count'] == 0
    assert verified['pending_independent_semantic_or_clinical_count'] == 3
    assert not verified['learning_or_rsi_performed']


def test_eh_b_004_metadata_feedback_preserves_claim_and_target_content(tmp_path):
    prepared, preflight = source(tmp_path)
    provider = CriticProvider(fault='METADATA')
    result = run_critic_suite(prepared, tmp_path / 'critic', provider=provider, model='synthetic',
                              preflight=preflight, run_prefix='CRITIC-METADATA')
    assert result['status'] == 'COMPLETED' and len(provider.requests) == 9
    assert all(row['metadata_repair_call_count'] == 1 for row in result['results'])
    for condition in ('F0', 'F1', 'F2'):
        paths = list((tmp_path / 'critic' / condition / 'artifacts').glob('REPAIRED-CRITIC-CANDIDATE-*/*/*.json'))
        assert len(paths) == 1
        wire = json.loads(paths[0].read_text())['candidate']
        assert wire['claims'][0]['claim'] == '虚构解释，不能自证'
        assert wire['claims'][0]['expected_local_change'] == '待独立审核后判断是否修改'


def test_eh_b_004_metadata_feedback_cannot_rewrite_claim_text(tmp_path):
    prepared, preflight = source(tmp_path)
    result = run_critic_suite(prepared, tmp_path / 'critic',
                              provider=CriticProvider(fault='METADATA_REPAIR_OUTSIDE_SCOPE'),
                              model='synthetic', preflight=preflight, run_prefix='CRITIC-METADATA-FAIL')
    assert result['completed_condition_count'] == 0
    assert all('CRITIC_METADATA_REPAIR_OUTSIDE_SCOPE' in row['error'] for row in result['results'])
