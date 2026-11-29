from __future__ import annotations

import json

import pytest

from pancreatic_agent.sequential.contracts import canonical_json, seal
from pancreatic_agent.sequential.episode_harness import EpisodeHarness
from pancreatic_agent.sequential.experiments import (
    ExperimentConfigurationError,
    build_condition_decision_input,
)
from pancreatic_agent.sequential.model_gateway import ProviderObservation
from scripts.cohort_construction.p2_checkpoint_harness.export_research_contract import (
    adapt_frozen_run,
)
from scripts.cohort_construction.p2_checkpoint_harness.run_development_z_suite import (
    COMPONENTS,
    run_suite,
)
from tests.sequential.test_development import (
    SyntheticTransitionProvider,
    memory_candidate,
)
from tests.sequential.test_experiments import definition
from tests.sequential.test_memory_decision import decision_candidate, initial_state
from tests.sequential.test_migration_export import POLICIES, two_checkpoint_case


class ZProvider(SyntheticTransitionProvider):
    def __init__(self, *, fail_z1=False, inject_disabled_b=False, binding_fault=None, invalid_combination=False, commitment_binding_fault=False, binding_repair_fault=False, spurious_revision=False, memory_log_fault=False, memory_log_repair_fault=False):
        super().__init__(reported_usage=True)
        self.fail_z1 = fail_z1
        self.inject_disabled_b = inject_disabled_b
        self.binding_fault = binding_fault
        self.invalid_combination = invalid_combination
        self.commitment_binding_fault = commitment_binding_fault
        self.binding_repair_fault = binding_repair_fault
        self.spurious_revision = spurious_revision
        self.memory_log_fault = memory_log_fault
        self.memory_log_repair_fault = memory_log_repair_fault

    async def send_once(self, request):
        visible = json.loads(request.messages[1].content)
        if request.output_contract == 'PDAC21_MEMORY_LOG_BINDING_REPAIR_V1':
            self.requests.append(request)
            body = json.loads(canonical_json(visible['locked_candidate']))
            old = visible['previous_memory']
            for component, field, id_key in [('E', 'evidence', 'model_evidence_id'),
                                               ('B', 'beliefs', 'belief_id'), ('U', 'uncertainties', 'uncertainty_id')]:
                prior = {item[id_key]: item for item in old[field]} if old else {}
                current = {item[id_key]: item for item in body[field]}
                for log in body['update_log']:
                    if log['component'] != component:
                        continue
                    identity = log['current_object_id']
                    if identity in prior and identity in current:
                        log['previous_object_id'] = identity
                        log['update_type'] = 'KEPT' if current[identity] == prior[identity] else 'MODIFIED'
            output = {'update_log': body['update_log']}
            if self.memory_log_repair_fault:
                output['evidence'] = []
            return ProviderObservation(status='SUCCESS', raw_content=canonical_json(output),
                                       usage=(await self_usage()), provider_request_id='synthetic-log-repair')
        if request.output_contract == 'PDAC21_DECISION_COMMITMENT_BINDING_REPAIR_V1':
            self.requests.append(request)
            revisions = [{'commitment_id': item['commitment_id'],
                          'supersedes_commitment_ref': item['locked_ref'],
                          'revision_reason': ('虚构已提出变更的修订理由' if item['locked_ref'] else None)}
                         for item in visible['revisions_to_bind']]
            if self.binding_repair_fault:
                revisions[0]['constrained_next_step'] = '越权临床改写'
            return ProviderObservation(status='SUCCESS', raw_content=canonical_json({'revisions': revisions}),
                                       usage=(await self_usage()), provider_request_id='synthetic-binding-repair')
        if request.output_contract == 'PDAC21_MEMORY_CANDIDATE_V1':
            if self.fail_z1 and visible['enabled_memory_components'] == ['E']:
                self.requests.append(request)
                return ProviderObservation(status='FAILED', error_code='SYNTHETIC_Z1_FAILURE')
            observed = await super().send_once(request)
            body = json.loads(observed.raw_content)
            enabled = set(visible['enabled_memory_components'])
            for key, field in [('E', 'evidence'), ('B', 'beliefs'), ('U', 'uncertainties')]:
                if key not in enabled:
                    body[field] = []
            body['update_log'] = [item for item in body['update_log'] if item['component'] in enabled]
            if self.inject_disabled_b and enabled == {'E'}:
                body['beliefs'] = memory_candidate(visible['permitted_citations'], later=False)['beliefs']
            if self.memory_log_fault and visible['previous_memory'] is not None:
                for log in body['update_log']:
                    if log['previous_object_id'] is not None:
                        log['update_type'] = 'ADDED'
                        log['previous_object_id'] = None
            return ProviderObservation(status='SUCCESS', raw_content=canonical_json(body), usage=observed.usage,
                                       provider_request_id='synthetic-memory')
        if request.output_contract != 'PDAC21_Z_DECISION_WITH_SOURCE_BINDINGS_V1':
            return await super().send_once(request)
        self.requests.append(request)
        current = visible['current_memory'] or {}
        later = visible['previous_decision'] is not None
        plan = decision_candidate('ADVANCE' if later else 'HOLD_FOR_EVIDENCE')
        if later:
            plan['commitments'] = []
        if later and (self.commitment_binding_fault or self.spurious_revision):
            from pancreatic_agent.sequential.decision import COMMITMENT_CANDIDATE_FIELDS
            old = visible['condition_commitments'][0]
            revision = {key: old[key] for key in COMMITMENT_CANDIDATE_FIELDS}
            if self.commitment_binding_fault:
                revision['constrained_next_step'] += '（虚构模型提出的修订）'
            revision['supersedes_commitment_ref'] = None
            revision['revision_reason'] = None
            if self.spurious_revision:
                revision['supersedes_commitment_ref'] = visible['condition_commitment_refs'][0]
                revision['revision_reason'] = '虚构不必要的修订标记'
            plan['commitments'] = [revision]
        if self.invalid_combination:
            for item in plan['commitments']:
                item['predicate_combination'] = 'SINGLE'
        local_evidence = []
        local_uncertainties = []
        if not current.get('evidence'):
            citation = visible['permitted_citations'][0]
            local_evidence = [{
                'model_evidence_id': 'ME-1', 'permitted_citation_id': citation['citation_id'],
                'exact_quote': citation['exact_quote'], 'reported_clinical_object': '虚构对象',
                'assertion_state': 'POSITIVE', 'availability_understanding': 'AVAILABLE_NOW',
            }]
        if not current.get('uncertainties'):
            local_uncertainties = [{
                'uncertainty_id': 'U-1', 'question': '虚构仍需回答的问题', 'next_key_step': '虚构检查',
                'existence': 'PRESENT', 'status': 'UNRESOLVED', 'blocking': 'YES',
                'support_evidence_ids': ['ME-1'], 'potentially_decisive_evidence': '虚构结果',
            }]
        if self.binding_fault == 'UNKNOWN_EVIDENCE' and local_uncertainties:
            local_uncertainties[0]['support_evidence_ids'] = ['NOT-IN-PERMITTED-OBJECTS']
        if self.binding_fault == 'DUPLICATE_MEMORY_EVIDENCE' and current.get('evidence'):
            local_evidence = [current['evidence'][0]]
        if self.binding_fault == 'NONVERBATIM_QUOTE' and local_evidence:
            local_evidence[0]['exact_quote'] = '虚构但非原文的局部证据'
        return ProviderObservation(
            status='SUCCESS', raw_content=canonical_json({
                'decision': plan, 'local_evidence': local_evidence, 'local_uncertainties': local_uncertainties}),
            usage=(await self_usage()), provider_request_id='synthetic-decision')


async def self_usage():
    from pancreatic_agent.contracts.pdac_v21.common import Usage
    return Usage(status='REPORTED', prompt_tokens=10, completion_tokens=20, total_tokens=30)


def case():
    harness = EpisodeHarness(adapt_frozen_run(two_checkpoint_case(), None, POLICIES))
    episode = harness.get_episodes('SYNTH-01')[0]
    transition = harness.get_transitions(episode.episode_id)[0]
    _before, before_packet = harness.development_release(transition.from_checkpoint_ref.artifact_id)
    _after, after_packet = harness.development_release(transition.to_checkpoint_ref.artifact_id)
    preflight = {
        'case_id': 'SYNTH-01', 'data_origin': 'SYNTHETIC', 'status': 'PASS',
        'before_packet_sha256': before_packet['packet_sha256'],
        'after_packet_sha256': after_packet['packet_sha256'],
        'execution_provenance': {'execution': {'git_head': 'synthetic-code', 'source_tree_sha256': '1' * 64},
                                 'migration_input': {'code_commit': 'frozen-synthetic'}},
    }
    return harness, episode, transition, preflight


def test_eh_a_001_four_conditions_run_complete_harness_model_state_and_artifact_chain(tmp_path):
    provider = ZProvider()
    harness, episode, transition, preflight = case()
    result = run_suite(harness, episode, transition, preflight, tmp_path / 'suite',
                       provider=provider, model='synthetic-model', delay_seconds=0)
    assert result['status'] == 'COMPLETED'
    assert result['completed_cp_condition_count'] == result['planned_cp_condition_count'] == 8
    assert result['independent_session_count'] == 4
    assert len(provider.requests) == 16
    assert all(row['budget']['status'] == 'WITHIN_BUDGET' for row in result['results'])
    assert all(row['decision_completeness_statuses'] == ['PASS', 'PASS'] for row in result['results'])
    assert result['human_review_wait_created'] is False
    assert result['clinical_reference_created'] is False
    for request in provider.requests:
        visible = json.loads(request.messages[1].content)
        assert 'candidate_evidence_delta' not in visible
        if request.output_contract == 'PDAC21_Z_DECISION_WITH_SOURCE_BINDINGS_V1':
            enabled = set(COMPONENTS[visible['condition']])
            expected = {{'E': 'evidence', 'B': 'beliefs', 'U': 'uncertainties'}[key] for key in enabled}
            for field in ['current_memory', 'previous_memory']:
                assert set((visible[field] or {}).keys()) <= expected
            if visible['condition'] == 'Z0':
                assert visible['current_memory'] is visible['previous_memory'] is None
    for condition in COMPONENTS:
        directory = tmp_path / 'suite' / condition
        assert (directory / 'development_receipt.json').exists()
        receipt = json.loads((directory / 'development_receipt.json').read_text())
        assert receipt['condition'] == condition
        assert receipt['cache_hit_count'] == 0
        if condition == 'Z0':
            assert all(row['z0_measurement_after_locked_decision'] for row in receipt['input_audits'])
        import sqlite3
        con = sqlite3.connect(directory / 'runs.sqlite3')
        assert con.execute('SELECT COUNT(*) FROM review_assignments').fetchone()[0] == 0
        assert con.execute('SELECT COUNT(*) FROM model_invocations').fetchone()[0] == 4
        con.close()
    assert (tmp_path / 'suite' / 'artifact_manifest.json').exists()


def test_eh_a_001_failure_remains_in_planned_denominator_and_other_conditions_finish(tmp_path):
    result = run_suite(*case(), tmp_path / 'suite', provider=ZProvider(fail_z1=True),
                       model='synthetic-model', delay_seconds=0)
    assert result['status'] == 'INCOMPLETE'
    assert result['planned_cp_condition_count'] == 8
    assert result['completed_cp_condition_count'] == 6
    assert next(row for row in result['results'] if row['condition'] == 'Z1')['status'] == 'FAILED'
    assert not (tmp_path / 'suite' / 'Z1' / 'development_receipt.json').exists()
    assert (tmp_path / 'suite' / 'Z1' / 'failure_receipt.json').exists()


def test_eh_a_001_disabled_model_component_is_rejected_not_silently_removed(tmp_path):
    result = run_suite(*case(), tmp_path / 'suite', provider=ZProvider(inject_disabled_b=True),
                       model='synthetic-model', delay_seconds=0)
    row = next(row for row in result['results'] if row['condition'] == 'Z1')
    assert row['status'] == 'FAILED'
    assert 'MODEL_OUTPUT_CONTAINS_DISABLED_MEMORY_COMPONENT' in row['error']


def test_eh_a_002_development_draft_never_becomes_formal_or_doctor_release():
    _, release, _, _, _, _ = initial_state()
    draft = seal(release.model_copy(update={'packet_status': 'DRAFT', 'content_sha256': None}))
    kwargs = {'enabled_memory_refs': (), 'measurement_refs': (), 'run_id': 'RUN', 'repetition': 0,
              'z0_measurement_mode': 'ISOLATED_MEASUREMENT_STEP'}
    with pytest.raises(ExperimentConfigurationError, match='RELEASE_NOT_PERMITTED'):
        build_condition_decision_input(definition('Z0'), draft, **kwargs)
    assert build_condition_decision_input(definition('Z0'), draft, development_only=True,
                                         **kwargs).decision_input.condition == 'Z0'
    doctor = seal(draft.model_copy(update={'purpose': 'DOCTOR_REVIEW', 'content_sha256': None}))
    with pytest.raises(ExperimentConfigurationError, match='RELEASE_NOT_PERMITTED'):
        build_condition_decision_input(definition('Z0'), doctor, development_only=True, **kwargs)


@pytest.mark.parametrize(('fault', 'condition', 'error'), [
    ('UNKNOWN_EVIDENCE', 'Z0', 'LOCAL_DECISION_UNCERTAINTY_EVIDENCE_UNKNOWN'),
    ('DUPLICATE_MEMORY_EVIDENCE', 'Z1', 'LOCAL_DECISION_EVIDENCE_DUPLICATES_MEMORY_OR_ID'),
])
def test_eh_a_003_decision_binding_faults_fail_in_the_complete_suite(tmp_path, fault, condition, error):
    result = run_suite(*case(), tmp_path / 'suite', provider=ZProvider(binding_fault=fault),
                       model='synthetic-model', delay_seconds=0)
    row = next(row for row in result['results'] if row['condition'] == condition)
    assert row['status'] == 'FAILED'
    assert error in row['error']
    assert not (tmp_path / 'suite' / condition / 'development_receipt.json').exists()


def test_eh_a_003_decision_quote_repair_preserves_the_plan_and_original_model_output(tmp_path):
    provider = ZProvider(binding_fault='NONVERBATIM_QUOTE')
    result = run_suite(*case(), tmp_path / 'suite', provider=provider,
                       model='synthetic-model', delay_seconds=0)
    assert result['status'] == 'COMPLETED'
    row = next(row for row in result['results'] if row['condition'] == 'Z0')
    assert row['provider_invocation_count'] == 6
    receipt = json.loads((tmp_path / 'suite' / 'Z0' / 'development_receipt.json').read_text())
    assert receipt['local_quote_repair_call_count'] == 2
    paths = list((tmp_path / 'suite' / 'Z0' / 'artifacts').glob('Z-DECISION-CANDIDATE-*/*/*.json'))
    assert len(paths) == 2
    for path in paths:
        wire = json.loads(path.read_text())
        assert wire['local_evidence'][0]['exact_quote'] != '虚构但非原文的局部证据'
        assert wire['decision']['mode'] in {'ADVANCE', 'HOLD_FOR_EVIDENCE'}
    originals = list((tmp_path / 'suite' / 'Z0' / 'artifacts').glob('INV-*-domain-raw/*/*.bin'))
    assert any('虚构但非原文的局部证据' in path.read_text() for path in originals)


def test_eh_a_004_live_failure_contracts_are_explicit_in_every_serialized_request(tmp_path):
    provider = ZProvider()
    result = run_suite(*case(), tmp_path / 'suite', provider=provider,
                       model='synthetic-model', delay_seconds=0)
    assert result['status'] == 'COMPLETED'
    for request in provider.requests:
        visible = json.loads(request.messages[1].content)
        contract = json.loads(request.messages[0].content.split('\n', 1)[1])
        if request.output_contract == 'PDAC21_MEMORY_CANDIDATE_V1':
            disabled = set('EBU') - set(visible['enabled_memory_components'])
            expected_fields = {{'E': 'evidence', 'B': 'beliefs', 'U': 'uncertainties'}[key] for key in disabled}
            assert set(contract['disabled_fields_must_equal_empty_array']) == expected_fields
            if 'U' in disabled:
                assert contract['uncertainty_contract'] == {'type': 'array', 'maxItems': 0}
                assert any('uncertainties MUST equal []' in rule for rule in contract['rules'])
        else:
            schema = contract['commitment_candidate_contract']
            assert schema['properties']['predicate_combination']['enum'] == ['ALL', 'ANY']
            assert 'predicate_combination' in schema['required']
            assert 'patient_id' not in schema['properties']


def test_eh_a_004_live_single_predicate_enum_failure_is_still_rejected(tmp_path):
    result = run_suite(*case(), tmp_path / 'suite', provider=ZProvider(invalid_combination=True),
                       model='synthetic-model', delay_seconds=0)
    assert result['completed_cp_condition_count'] == 0
    assert all('predicate_combination' in row['error'] and 'SINGLE' in row['error']
               for row in result['results'])


def test_eh_a_005_later_decision_receives_exact_locked_commitment_refs(tmp_path):
    provider = ZProvider()
    result = run_suite(*case(), tmp_path / 'suite', provider=provider,
                       model='synthetic-model', delay_seconds=0)
    assert result['status'] == 'COMPLETED'
    from pancreatic_agent.contracts.pdac_v21.memory_decision import ConditionCommitment
    from pancreatic_agent.sequential.replay import object_ref
    for request in provider.requests:
        if request.output_contract != 'PDAC21_Z_DECISION_WITH_SOURCE_BINDINGS_V1':
            continue
        visible = json.loads(request.messages[1].content)
        prior = [ConditionCommitment.model_validate_json(canonical_json(value), strict=True)
                 for value in visible['condition_commitments']]
        assert visible['condition_commitment_refs'] == [object_ref(value).model_dump(mode='json')
                                                        for value in prior]
        assert 'including depends_on_evidence_ids' in request.messages[0].content


def test_eh_a_006_binding_feedback_call_changes_only_revision_metadata_and_revalidates(tmp_path):
    result = run_suite(*case(), tmp_path / 'suite', provider=ZProvider(commitment_binding_fault=True),
                       model='synthetic-model', delay_seconds=0)
    assert result['status'] == 'COMPLETED'
    assert all(row['provider_invocation_count'] == 5 for row in result['results'])
    for condition in COMPONENTS:
        root = tmp_path / 'suite' / condition
        receipt = json.loads((root / 'development_receipt.json').read_text())
        assert receipt['local_commitment_binding_repair_call_count'] == 1
        assert receipt['local_quote_repair_call_count'] == 0
        originals = []
        for path in (root / 'artifacts').glob('INV-*/*/*.json'):
            value = json.loads(path.read_text())
            candidate = value.get('parsed_json') or {}
            if candidate.get('decision', {}).get('commitments') and any(
                    '（虚构模型提出的修订）' in item['constrained_next_step']
                    for item in candidate['decision']['commitments']):
                originals.append(candidate)
        repaired = [json.loads(path.read_text()) for path in
                    (root / 'artifacts').glob('Z-DECISION-CANDIDATE-*/*/*.json')]
        assert len(originals) == len(repaired) == 1
        before, after = originals[0], repaired[0]
        for item in after['decision']['commitments']:
            item['supersedes_commitment_ref'] = None
            item['revision_reason'] = None
        assert before == after


def test_eh_a_006_binding_feedback_cannot_modify_clinical_fields(tmp_path):
    provider = ZProvider(commitment_binding_fault=True, binding_repair_fault=True)
    result = run_suite(*case(), tmp_path / 'suite', provider=provider,
                       model='synthetic-model', delay_seconds=0)
    assert result['completed_cp_condition_count'] == 0
    assert all('COMMITMENT_BINDING_REPAIR_OUTSIDE_SCOPE' in row['error'] for row in result['results'])
    assert len(provider.requests) == 19  # Z0 fails before its second isolated measurement.


def test_eh_a_006_identical_commitment_spurious_revision_requires_model_metadata_clearance(tmp_path):
    provider = ZProvider(spurious_revision=True)
    result = run_suite(*case(), tmp_path / 'suite', provider=provider,
                       model='synthetic-model', delay_seconds=0)
    assert result['status'] == 'COMPLETED'
    repairs = [request for request in provider.requests
               if request.output_contract == 'PDAC21_DECISION_COMMITMENT_BINDING_REPAIR_V1']
    assert len(repairs) == 4
    for request in repairs:
        visible = json.loads(request.messages[1].content)
        assert all(item['binding_operation'] == 'RETAIN_UNCHANGED' and item['locked_ref'] is None
                   for item in visible['revisions_to_bind'])


def test_eh_a_007_reused_id_added_log_gets_one_model_log_feedback_without_object_change(tmp_path):
    provider = ZProvider(memory_log_fault=True)
    result = run_suite(*case(), tmp_path / 'suite', provider=provider,
                       model='synthetic-model', delay_seconds=0)
    assert result['status'] == 'COMPLETED'
    assert all(row['provider_invocation_count'] == 5 for row in result['results'])
    for condition in COMPONENTS:
        receipt = json.loads((tmp_path / 'suite' / condition / 'development_receipt.json').read_text())
        assert receipt['local_memory_log_repair_call_count'] == 1
    for request in provider.requests:
        if request.output_contract == 'PDAC21_MEMORY_LOG_BINDING_REPAIR_V1':
            visible = json.loads(request.messages[1].content)
            assert visible['validation_error'] in {'CURRENT_OBJECT_MISSING_EXPLICIT_MATCH_LOG',
                                                  'INVALID_ADDED_MEMORY_BINDING'}
            assert set(visible['locked_candidate']) == {'evidence', 'beliefs', 'uncertainties', 'update_log'}


def test_eh_a_007_memory_log_feedback_cannot_replace_clinical_arrays(tmp_path):
    provider = ZProvider(memory_log_fault=True, memory_log_repair_fault=True)
    result = run_suite(*case(), tmp_path / 'suite', provider=provider,
                       model='synthetic-model', delay_seconds=0)
    assert result['completed_cp_condition_count'] == 0
    assert all('MEMORY_LOG_REPAIR_OUTSIDE_SCOPE' in row['error'] for row in result['results'])
