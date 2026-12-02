from __future__ import annotations

import copy
import json
from dataclasses import replace
from hashlib import sha256

import pytest

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef, FunctionToolArguments, FunctionToolCall, ModelMessage, Usage
from pancreatic_agent.sequential.belief_state import BELIEF_STATE_POLICY
from pancreatic_agent.sequential.cognitive_audit import CognitiveAuditError, verify_operation_checkpoint
from pancreatic_agent.sequential.cognitive_episode import DECISION_WIRE_V2, CognitiveEpisodeRunner
from pancreatic_agent.sequential.cognitive_operations import OperationError, SourcePermissions, apply_operations, read_revisions, source_handle
from pancreatic_agent.sequential.contracts import canonical_json, canonical_sha256, seal
from pancreatic_agent.sequential.episode_harness import EpisodeHarness
from pancreatic_agent.sequential.historical_evidence import (
    HISTORICAL_OPERATION_WIRE, HISTORICAL_S0, HISTORICAL_TOOL, TOOL_NAME, HistoricalEvidence,
)
from pancreatic_agent.sequential.model_gateway import ProviderObservation
from pancreatic_agent.sequential.technical_feedback import scan
from pancreatic_agent.sequential.technical_rsi import Budget, BudgetedAdapter, strategy_version
from scripts.cohort_construction.p2_checkpoint_harness.export_research_contract import adapt_frozen_run
from scripts.cohort_construction.p2_checkpoint_harness.resume_cognitive_episode import restore_prefix
from scripts.cohort_construction.p2_checkpoint_harness.stages.evidence_ledger import snapshot_members_sha256
from scripts.cohort_construction.p2_checkpoint_harness.run_development_transition import _write_private
from tests.sequential.test_cognitive_operations import observation
from tests.sequential.test_development import repository, settings
from tests.sequential.test_migration_export import POLICIES, synthetic_case

PATIENT = 'SYNTH-01'
EPISODE = 'EP-SYNTH-1'
FIRST, CURRENT, FUTURE, OTHER = ('CP-SYNTH-' + value for value in ('1', '2', '3', '4'))
OLD_ONLY = '独立历史诊断记录'
SENSITIVE = '保密旧手术结局'
CARRIED = '影像许可线索'


def _source(name, text, **clocks):
    return {'source_id': name, 'text': text, 'source_sha256': sha256(text.encode()).hexdigest(), 'clocks': clocks}


def _case(*, denied='SOURCE_WITHDRAWN', remask=True):
    case = synthetic_case()
    first = case['checkpoint_materials'][0]
    masked = _source('MASK', '起始。' + SENSITIVE + '。后文。')
    readable = _source('KEEP', CARRIED + '。检查 2026-01-01。报告 2026-01-02。',
                       exam_time='2026-01-01', report_time='2026-01-02')
    archived = _source('ARCHIVE', OLD_ONLY + '，提供先前的记录。')
    withdrawn = _source('WITHDRAWN', '撤回来源的短语。')
    future = _source('FUTURE', '未来检查记录。')
    other = _source('OTHER', '另一Episode越界内容。')
    first['included_sources'] = [archived, readable, masked, withdrawn]
    for cp, day, sources in (
            (CURRENT, '2026-01-03', [readable, _source('MASK', '起始。[实验已遮蔽]。后文。') if remask else masked]),
            (FUTURE, '2026-01-04', [readable, future]), (OTHER, '2026-01-01', [other])):
        packet = copy.deepcopy(first)
        packet['checkpoint_id'] = cp
        packet['evaluation']['clock']['value'] = day
        packet['included_sources'] = sources
        if cp == OTHER:
            packet['episode_id'] = 'EP-OTHER'
        case['checkpoint_materials'].append(packet)
    manifest = case['material_manifest']
    manifest['management_episodes'][0]['checkpoint_ids'] = [FIRST, CURRENT, FUTURE]
    manifest['management_episodes'].append({'episode_id': 'EP-OTHER', 'goal': 'separate synthetic episode',
                                           'checkpoint_ids': [OTHER]})
    for packet in case['checkpoint_materials']:
        packet['content_sha256'] = canonical_sha256({key: val for key, val in packet.items() if key != 'content_sha256'})
    manifest['packets'] = [{key: packet[key] for key in ('checkpoint_id', 'content_sha256')}
                           for packet in case['checkpoint_materials']]
    manifest['manifest_sha256'] = canonical_sha256({key: val for key, val in manifest.items() if key != 'manifest_sha256'})
    exported = adapt_frozen_run(case, None, POLICIES)
    ids = {version.evidence_version_id: version.source_anchor.source_id for version in exported.ledgers[0].versions}
    snapshots = list(exported.snapshots)
    index = next(i for i, snap in enumerate(snapshots) if snap.checkpoint_ref.artifact_id == CURRENT)
    snapshot = snapshots[index]
    reasons = {'ARCHIVE': 'PERMITTED_HISTORICAL_SOURCE', 'WITHDRAWN': denied}
    entries = tuple(entry.model_copy(update={'reason_code': reasons[ids[entry.evidence_version_ref.artifact_id]]})
                    if ids[entry.evidence_version_ref.artifact_id] in reasons else entry for entry in snapshot.entries)
    digest = snapshot_members_sha256(snapshot.checkpoint_ref.artifact_id, snapshot.checkpoint_ref.revision_id,
                                     snapshot.visibility_policy_version, entries)
    snapshots[index] = seal(snapshot.model_copy(update={'entries': entries, 'snapshot_sha256': digest}))
    return EpisodeHarness(replace(exported, snapshots=tuple(snapshots)))


def _scope(harness, cp=CURRENT):
    return SourcePermissions(harness.development_release(cp)[0], harness.get_snapshot(cp)['snapshot'], harness.evidence_ledger(PATIENT))


def _tool(arguments, *, name=TOOL_NAME, id='call_history'):
    return FunctionToolCall(id=id, function=FunctionToolArguments(name=name, arguments=canonical_json(arguments)))


def _decision():
    return {'mode': 'ADVANCE', 'plan_state': 'NO_NEW_ACTION', 'actions': [], 'commitments': [], 'proposed_next_step': None,
            'unresolved_issue_refs': [], 'supporting_evidence_refs': [], 'alternative_pathway': None, 'reassessment_plan': None}


def test_pdac_hist_001_versioned_permissions_and_mask_are_checked_before_search():
    h = _case()
    history = HistoricalEvidence(h, _scope(h), EPISODE)
    matched = history.retrieve(canonical_json({'query': CARRIED})).response
    assert matched['status'] == 'MATCHED' and not matched['incomplete'] and matched['permission_limited']
    source, = matched['matches']
    permission, = source['permission_records']
    assert permission['checkpoint_id'] == FIRST == source['earliest_verified_permission_in_range']
    assert permission['release_sha256'] == h.development_release(FIRST)[0].content_sha256
    assert source['record_time_status'] == 'SOURCE_REPORTED'
    assert ('EXAM', '2026-01-01', 'PROPOSED') in [(row['role'], row['value'], row['status']) for row in source['record_times']]
    scope = {'start_checkpoint_id': FIRST, 'end_checkpoint_id': CURRENT}
    selected = {'source_identity': source['source_identity'], 'source_version': source['source_version'],
                'start': source['start'], 'end': source['end']}
    both, = history.retrieve(canonical_json({'source_ref': selected, 'checkpoint_range': scope})).response['matches']
    assert {row['checkpoint_id'] for row in both['permission_records']} == {FIRST, CURRENT}
    for needle in (SENSITIVE, '撤回来源', '未来检查', '另一Episode', '虚构没有此词'):
        result = history.retrieve(canonical_json({'query': needle})).response
        assert result == history.retrieve(canonical_json({'query': '虚构没有此词'})).response
        assert result['status'] == 'PERMISSION_LIMITED' and not result['matches']
    for cp in (FUTURE, OTHER, 'CP-OTHER-PATIENT'):
        denied = history.retrieve(canonical_json({'query': CARRIED,
            'checkpoint_range': {'start_checkpoint_id': cp, 'end_checkpoint_id': cp}})).response
        assert denied['status'] == 'PERMISSION_LIMITED' and not denied['matches']
    with pytest.raises(OperationError, match='HISTORY_CURRENT_RELEASE_SCOPE_MISMATCH'):
        HistoricalEvidence(h, _scope(h), 'EP-OTHER')
    assert not HistoricalEvidence(h, _scope(h, FIRST), EPISODE).retrieve(canonical_json({'query': CARRIED})).citations
    assert history.retrieve('{"query":"x","query":"y"}').response['status'] == 'INVALID_ARGUMENTS'
    assert history.retrieve('{"query":"x","patient_id":"other"}').response['status'] == 'INVALID_ARGUMENTS'
    matched_history = history.retrieve(canonical_json({'query': OLD_ONLY})).response['matches'][0]
    assert matched_history['event_time_status'] == matched_history['record_time_status'] == 'UNKNOWN'


def test_pdac_hist_002_incomplete_and_no_match_are_separate():
    h = _case(denied='PERMITTED_HISTORICAL_SOURCE', remask=False)
    assert HistoricalEvidence(h, _scope(h), EPISODE).retrieve('{"query":"absent"}').response['status'] == 'NO_MATCH'
    # A prior unavailable delivery gives a partial search receipt while current remains usable.
    del h._snapshots[FIRST]
    result = HistoricalEvidence(h, _scope(h), EPISODE).retrieve(canonical_json({'query': CARRIED})).response
    assert result['status'] == 'INCOMPLETE' and result['incomplete'] and not result['permission_limited']


class _Provider:
    offline_fixture = True

    def __init__(self, *, apply=False, bad_name=False, bad_handle=False):
        self.apply, self.bad_name, self.bad_handle = apply, bad_name, bad_handle
        self.requests = []
        self.asked = False

    async def send_once(self, request):
        self.requests.append(request)
        visible = json.loads(request.messages[1].content)
        if request.output_contract == HISTORICAL_OPERATION_WIRE:
            if visible['previous_memory'] is None:
                body = {'operations': []}
            elif not self.asked:
                self.asked = True
                call = _tool({'query': OLD_ONLY}, name='unrelated_tool' if self.bad_name else TOOL_NAME)
                return ProviderObservation(status='TOOL_CALLS', finish_reason='tool_calls', tool_calls=(call,))
            elif request.messages[-1].role == 'tool' and self.apply:
                row, = json.loads(request.messages[-1].content)['matches']
                e = observation(row, 'new_history')
                e['evidence_change'] = 'HISTORICAL_OBSERVATION'
                body = {'operations': [e]}
            elif self.bad_handle and len(self.requests) <= 4:
                body = {'operations': [observation({'citation_id': 'HIST-forged', 'exact_quote': OLD_ONLY}, 'new_forged')]}
            else:
                body = {'operations': []}
        else:
            assert request.output_contract == DECISION_WIRE_V2 and not request.tools and len(request.messages) == 2
            assert 'permitted_citations' not in visible
            body = _decision()
        return ProviderObservation(status='SUCCESS', raw_content=canonical_json(body),
            usage=Usage(status='REPORTED', prompt_tokens=5, completion_tokens=7, total_tokens=12))


@pytest.mark.parametrize('apply', [False, True])
def test_pdac_hist_003_end_to_end_citations_are_scoped_and_updates_remain_explicit(tmp_path, apply):
    h = _case()
    repo = repository(tmp_path)
    adapter = BudgetedAdapter(_Provider(apply=apply), Budget(provider_calls=5, token_reservation=150_000))
    runner = CognitiveEpisodeRunner(h, replace(settings(), system_version=HISTORICAL_S0,
        memory_policy_version=BELIEF_STATE_POLICY), repo, adapter, historical_retrieval=True)
    result = runner.execute_episode(checkpoint_limit=2)
    prior, current = result.checkpoints.values()
    assert not prior.memory.evidence and len(current.memory.evidence) == int(apply)
    replay = verify_operation_checkpoint(h, prior, current, runner.artifacts, 'MEDIATED', transition=result.schedule[1][2])
    assert replay['historical_tool_calls'] == 1
    assert current.requests[0].tools == HISTORICAL_TOOL and not current.requests[-1].tools
    assert current.calls[0].status == 'TOOL_CALLS' and current.calls[1].status == 'SUCCESS'
    assert adapter.receipt()['provider_attempts'] == 5
    assert all(row['reserved'] > 6000 for row in adapter.timeline)
    ref, = current.operation_execution['historical_retrieval']['call_refs']
    receipt = json.loads(runner.artifacts.read(ArtifactRef.model_validate(ref)))
    assert receipt['local_provider_calls'] == 0 and receipt['monetary_charge_status'] == 'NOT_REPORTED'
    assert receipt['response'] == json.loads(current.requests[1].messages[-1].content)
    if apply:
        rev, = read_revisions(current.memory, repo.artifacts.read).values()
        assert rev.source.historical_checkpoint_ref == prior.release.checkpoint_ref
        assert rev.source.exact_quote in receipt['response']['matches'][0]['exact_quote']
        assert current.memory.update_log[0].basis_citation_ids == (rev.source.citation_id,)
        with pytest.raises(OperationError, match='CITATION_OUTSIDE_CURRENT_H'):
            apply_operations(prior.memory, {}, current.operation_execution['proposal'], aliases={},
                             scope=_scope(h), policy=BELIEF_STATE_POLICY, run_id=current.memory.run_id)
        decision_body = json.loads(current.requests[-1].messages[1].content)
        assert len(decision_body['current_memory']['evidence']) == 1
        assert 'permission_records' not in current.requests[-1].messages[1].content
        assert not any(row.code == 'CITATION_OUTSIDE_PACKET' for row in scan(current.memory, current.release,
            previous=prior.memory, verified_historical_spans={rev.object_id: rev.source}))
    else:
        assert OLD_ONLY not in current.requests[-1].messages[1].content
        assert current.memory.evidence == prior.memory.evidence
        assert current.memory.beliefs == prior.memory.beliefs
        assert current.memory.uncertainties == prior.memory.uncertainties
    _write_private(tmp_path / 'episode_receipt.json', result.receipt)
    next_archive = repository(tmp_path / 'resume')
    restored = restore_prefix(h, tmp_path, runner.settings.run_id, result.schedule, next_archive.artifacts,
                              decision_access='MEDIATED', expected_contract=runner.resume_contract())
    assert restored[CURRENT].operation_execution == current.operation_execution
    assert json.loads(next_archive.artifacts.read(ArtifactRef.model_validate(ref))) == receipt
    next_archive.close()
    repo.close()


def _replace_request(frame, index, **update):
    requests, calls = list(frame.requests), list(frame.calls)
    requests[index] = requests[index].model_copy(update=update)
    calls[index] = calls[index].model_copy(update={'request_sha256': canonical_sha256(requests[index].model_dump(mode='json'))})
    return replace(frame, requests=tuple(requests), calls=tuple(calls))


def test_pdac_hist_004_audit_rejects_hidden_payload_and_extra_tools(tmp_path):
    h = _case()
    repo = repository(tmp_path)
    runner = CognitiveEpisodeRunner(h, replace(settings(), memory_policy_version=BELIEF_STATE_POLICY), repo,
                                    _Provider(), historical_retrieval=True)
    result = runner.execute_episode(checkpoint_limit=2)
    prior, current = result.checkpoints.values()
    extra = {'type': 'function', 'function': {'name': 'unsafe_history'}}
    with pytest.raises(CognitiveAuditError, match='AUDIT_HISTORY_REQUEST_OUTSIDE_WHITELIST'):
        verify_operation_checkpoint(h, prior, _replace_request(current, 0, tools=(*HISTORICAL_TOOL, extra)), runner.artifacts, 'MEDIATED')
    with pytest.raises(CognitiveAuditError, match='AUDIT_TOOL_OUTSIDE_MEMORY_WHITELIST'):
        verify_operation_checkpoint(h, prior, _replace_request(current, -1, tools=HISTORICAL_TOOL), runner.artifacts, 'MEDIATED')
    changed = (*current.requests[1].messages[:-1], ModelMessage(role='tool', tool_call_id='call_history', content=SENSITIVE))
    with pytest.raises(CognitiveAuditError, match='AUDIT_HISTORY_REQUEST_OUTSIDE_WHITELIST'):
        verify_operation_checkpoint(h, prior, _replace_request(current, 1, messages=changed), runner.artifacts, 'MEDIATED')
    repo.close()


def test_pdac_hist_005_provider_cannot_dispatch_unlisted_tools_or_forge_handles(tmp_path):
    h = _case()
    repo = repository(tmp_path)
    runner = CognitiveEpisodeRunner(h, replace(settings(), max_model_requests=12, memory_policy_version=BELIEF_STATE_POLICY), repo,
                                    _Provider(bad_name=True, bad_handle=True), historical_retrieval=True)
    result = runner.execute_episode(checkpoint_limit=2)
    prior, current = result.checkpoints.values()
    audit = verify_operation_checkpoint(h, prior, current, runner.artifacts, 'MEDIATED', transition=result.schedule[1][2])
    assert audit['historical_tool_calls'] == 0 and not current.memory.evidence
    assert [item['code'] for item in current.operation_execution['operation_attempts']] == [
        'HISTORY_TOOL_CALL_NOT_ALLOWED', 'CITATION_OUTSIDE_CURRENT_H']
    assert all(len(request.messages) == 2 for request in current.requests)
    repo.close()


def test_pdac_hist_006_tool_strategy_is_versioned_and_budget_is_condition_independent(tmp_path):
    h = _case()
    repo = repository(tmp_path)
    settings_base = replace(settings(), memory_policy_version=BELIEF_STATE_POLICY)
    legacy = CognitiveEpisodeRunner(h, settings_base, repo, _Provider())
    histories = [CognitiveEpisodeRunner(h, replace(settings_base, condition=condition), repo, _Provider(),
                historical_retrieval=True) for condition in ('S_long', 'S_single')]
    legacy_ref = strategy_version(legacy, '', 'S0').ref
    long_ref, single_ref = (strategy_version(runner, '', 'S0').ref for runner in histories)
    assert long_ref == single_ref != legacy_ref
    for runner in histories:
        assert runner._run_metadata()['historical_retrieval']['max_calls_per_checkpoint'] == 3
        assert runner.settings.max_model_requests == settings_base.max_model_requests
    repo.close()


def test_pdac_hist_007_unordered_checkpoint_is_not_searched(monkeypatch):
    h = _case(denied='PERMITTED_HISTORICAL_SOURCE', remask=False)
    get_task = h.get_task

    def incomplete_task(cp):
        data = get_task(cp)
        if cp == FIRST:
            task = data['task'].model_copy(update={'time_boundary_raw': None, 'time_boundary': None})
            return {**data, 'task': task}
        return data

    monkeypatch.setattr(h, 'get_task', incomplete_task)
    result = HistoricalEvidence(h, _scope(h), EPISODE).retrieve(canonical_json({'query': CARRIED})).response
    assert result['status'] == 'INCOMPLETE' and result['checkpoint_order_unestablished'] and not result['matches']
