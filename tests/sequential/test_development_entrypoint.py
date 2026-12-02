from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from pancreatic_agent.sequential.contracts import canonical_json, canonical_sha256
from pancreatic_agent.sequential.model_gateway import ProviderObservation
from scripts.cohort_construction.p2_checkpoint_harness import (
    run_development_transition as entrypoint,
)
from scripts.cohort_construction.p2_checkpoint_harness.export_research_contract import (
    adapt_frozen_run,
)
from tests.sequential.test_development import SyntheticTransitionProvider
from tests.sequential.test_migration_export import POLICIES, two_checkpoint_case


def cli_inputs(tmp_path, monkeypatch, *, data_origin='SYNTHETIC'):
    run = two_checkpoint_case()
    run['data_origin'] = data_origin
    run['code_commit'] = 'FROZEN-MIGRATION-CODE'
    exported = adapt_frozen_run(run, None, POLICIES)
    transition = exported.transitions[0]
    output_root = tmp_path / 'migration'
    report = output_root / 'migration_report.json'
    frozen = output_root / run['case_id'] / 'transitions' / (transition.transition_id + '.json')
    frozen.parent.mkdir(parents=True)
    frozen.write_text(canonical_json(transition.model_dump(mode='json')))
    report.write_text(canonical_json({
        'cases': [{'case_id': run['case_id'], 'development_replay_status': 'PASS'}],
        'created_at': run['created_at'], 'code_commit': run['code_commit'],
        'data_origin': run['data_origin'], 'policy_versions': POLICIES,
    }))
    provider = SyntheticTransitionProvider()
    monkeypatch.setattr(entrypoint, 'load_delivery_case', lambda *args, **kwargs: (run, {}))
    monkeypatch.setattr(entrypoint, 'load_boyu_settings', lambda: SimpleNamespace(
        api_key='synthetic-key', model='synthetic-model', thinking='disabled',
        chat_completions_url='https://synthetic.invalid/v1/chat/completions'))
    monkeypatch.setattr(entrypoint, 'OpenAISDKAdapter', lambda **kwargs: provider)
    args = [
        '--delivery-root', str(tmp_path / 'delivery'), '--migration-report', str(report),
        '--case-id', run['case_id'], '--transition-id', transition.transition_id,
        '--output-dir', str(tmp_path / 'replay'), '--inter-request-delay-seconds', '0',
    ]
    return args, provider, report


@pytest.mark.parametrize('approval,expected', [
    ([], 'EXPLICIT_RUN_AUTHORIZATION_REQUIRED'),
    (['--authorization-ref', 'synthetic-coordinator', '--authorization-expires-at', '1'],
     'INVALID_RUN_AUTHORIZATION'),
    (['--authorization-ref', 'synthetic-coordinator', '--authorization-expires-at', '4102444800'], 'COMPLETED'),
])
def test_single_transition_cli_carries_run_scope(tmp_path, monkeypatch, approval, expected):
    # Only the origin flag changes. All source text, responses and transport are test fixtures.
    args, provider, report = cli_inputs(tmp_path, monkeypatch, data_origin='REAL_CLINICAL')
    monkeypatch.setattr(entrypoint, '_execution_provenance', lambda *args: provenance(report))
    result = entrypoint.main([*args, *approval])
    output = tmp_path / 'replay'
    if expected == 'COMPLETED':
        assert result == 0 and len(provider.requests) == 4
        assert json.loads((output / 'run_summary.json').read_text())['status'] == expected
    else:
        assert result == 2 and not provider.requests
        assert expected in json.loads((output / 'failure_receipt.json').read_text())['error']


def provenance(report: Path, *, git_head='ACTUAL-EXECUTION-COMMIT'):
    return {
        'execution': {'git_head': git_head, 'working_tree_dirty': True,
                      'source_file_sha256': {'runtime.py': '1' * 64},
                      'source_tree_sha256': canonical_sha256({'runtime.py': '1' * 64})},
        'migration_input': {'code_commit': 'FROZEN-MIGRATION-CODE',
                            'report_byte_sha256': hashlib.sha256(report.read_bytes()).hexdigest()},
    }


def test_eh_t6_002_cli_binds_new_outputs_to_execution_code_and_retains_migration_origin(
        tmp_path, monkeypatch, capsys):
    args, provider, report = cli_inputs(tmp_path, monkeypatch)
    expected = provenance(report)
    monkeypatch.setattr(entrypoint, '_execution_provenance', lambda *args: expected)
    assert entrypoint.main(args) == 0
    capsys.readouterr()
    root = tmp_path / 'replay'
    receipt = json.loads((root / 'development_receipt.json').read_text())
    summary = json.loads((root / 'run_summary.json').read_text())
    preflight = json.loads((root / 'preflight.json').read_text())
    assert receipt['execution_provenance'] == summary['execution_provenance'] == expected
    assert preflight['execution_provenance'] == expected
    assert len(provider.requests) == 4
    after_request = json.loads(provider.requests[2].messages[-1].content)
    assert after_request['previous_memory']['producer']['code_commit'] == 'ACTUAL-EXECUTION-COMMIT'
    for name in ('before_memory_ref', 'after_memory_ref', 'before_decision_ref', 'after_decision_ref'):
        ref = receipt[name]
        paths = list((root / 'artifacts' / ref['artifact_id'] / ref['revision_id']).glob('*.json'))
        assert len(paths) == 1
        artifact = json.loads(paths[0].read_text())
        assert artifact['producer']['code_commit'] == 'ACTUAL-EXECUTION-COMMIT'
    release_paths = list((root / 'artifacts').glob('DEV-RELEASE-*/*/*.json'))
    assert release_paths
    assert all(json.loads(p.read_text())['producer']['code_commit'] == 'FROZEN-MIGRATION-CODE'
               for p in release_paths)


def test_eh_t6_002_preflight_records_provenance_without_provider_calls(tmp_path, monkeypatch, capsys):
    args, provider, report = cli_inputs(tmp_path, monkeypatch)
    expected = provenance(report, git_head=None)
    monkeypatch.setattr(entrypoint, '_execution_provenance', lambda *args: expected)
    monkeypatch.setattr(entrypoint, 'load_boyu_settings', lambda: (_ for _ in ()).throw(
        AssertionError('preflight must not read credentials')))
    assert entrypoint.main([*args, '--preflight-only']) == 0
    value = json.loads(capsys.readouterr().out)
    assert value['execution_provenance'] == expected
    assert not provider.requests
    assert not (tmp_path / 'replay').exists()


def test_eh_t6_002_source_manifest_changes_with_runtime_bytes_and_keeps_unknown_git_unknown(tmp_path):
    report_path = tmp_path / 'migration_report.json'
    report = {'code_commit': 'OLD-SOURCE-COMMIT'}
    report_path.write_text(canonical_json(report))
    source = tmp_path / 'pancreatic_agent' / 'sequential' / 'memory.py'
    source.parent.mkdir(parents=True)
    source.write_text('# initial runtime\n')
    first = entrypoint._execution_provenance(report_path, report, repository_root=tmp_path)
    source.write_text('# modified runtime\n')
    second = entrypoint._execution_provenance(report_path, report, repository_root=tmp_path)
    for value in (first, second):
        assert value['execution']['git_head'] is None
        assert value['execution']['working_tree_dirty'] is None
        assert value['migration_input']['code_commit'] == 'OLD-SOURCE-COMMIT'
        assert value['migration_input']['report_byte_sha256'] == hashlib.sha256(report_path.read_bytes()).hexdigest()
        assert value['execution']['source_tree_sha256'] == canonical_sha256(
            value['execution']['source_file_sha256'])
    assert first['execution']['source_tree_sha256'] != second['execution']['source_tree_sha256']


def test_eh_t6_002_failure_retains_execution_origin_and_no_completion_receipt(
        tmp_path, monkeypatch, capsys):
    args, _, report = cli_inputs(tmp_path, monkeypatch)
    expected = provenance(report)
    monkeypatch.setattr(entrypoint, '_execution_provenance', lambda *args: expected)

    class FailedProvider:
        offline_fixture = True

        async def send_once(self, request):
            return ProviderObservation(status='FAILED', error_code='SYNTHETIC_FAILURE')

    monkeypatch.setattr(entrypoint, 'OpenAISDKAdapter', lambda **kwargs: FailedProvider())
    assert entrypoint.main(args) == 2
    capsys.readouterr()
    failure = json.loads((tmp_path / 'replay' / 'failure_receipt.json').read_text())
    assert failure['execution_provenance'] == expected
    assert not (tmp_path / 'replay' / 'development_receipt.json').exists()
