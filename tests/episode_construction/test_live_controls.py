"""Live boundary regressions with a fake Gateway adapter; zero network access."""
import json
import hashlib
import time
from dataclasses import replace
from pathlib import Path

import pytest

from pancreatic_agent.contracts.pdac_v21.common import InvocationContext, Usage
from pancreatic_agent.sequential.model_gateway import UnifiedModelGateway, StaticProviderAdapter, ProviderObservation, expected_cache_namespace
from pancreatic_agent.sequential.persistence import RunRepository, ArtifactRepository, ModelInvocationUnresolved, BindingMismatch
from pancreatic_agent.episode_construction.live import GatewayTransport, GatewayLedgerBudget, usage_totals, SourceTools, save_json
from pancreatic_agent.episode_construction.runtime import SourceRecord
from pancreatic_agent.episode_construction.binding import BindingError, SourceBinding


@pytest.mark.parametrize('failure',['missing','wrong_alias','missing_basis'])
def test_aud_private_pilot_selection_never_guesses_or_expands_scope(tmp_path,failure):
    """EP11-LIVE-020: public code carries no individual clinical rationale."""
    from scripts.cohort_construction.p2_checkpoint_harness.run_episode_live import selection_basis,ALIASES
    private=tmp_path/'selection.json'
    cases=[{'patient_alias':alias,'selection_basis':'Synthetic source coverage'} for alias in ALIASES]
    if failure=='wrong_alias':cases[0]['patient_alias']='SCALE-01'
    if failure=='missing_basis':cases[0]['selection_basis']=''
    if failure!='missing':private.write_text(json.dumps({'cases':cases}))
    with pytest.raises(ValueError):selection_basis(tmp_path,private)


def test_aud_private_selection_plan_resume_preserves_original_and_quarantine(tmp_path,monkeypatch):
    """EP11-LIVE-020: existing private plans resume byte-for-byte, with zero sends."""
    from types import SimpleNamespace
    from scripts.cohort_construction.p2_checkpoint_harness import run_episode_live as cli
    out=tmp_path/'pilot';private=tmp_path/'selection.json'
    cases=[{'patient_alias':alias,'selection_basis':'SYNTHETIC_PRIVATE_BASIS_'+alias} for alias in cli.ALIASES]
    private.write_text(json.dumps({'cases':cases}))
    def prepare(path,output,*,authorization_basis):
        alias=path.parent.name
        return alias,[SourceRecord(patient_id=alias,source_id='synthetic',source_version='v1',text='Synthetic source',authorized=True,authorization_basis='SYNTHETIC_TEST')],{'delivery_file_sha256':'a'*64}
    monkeypatch.setattr(cli,'prepare_sources',prepare)
    base=['--package',str(tmp_path/'synthetic_package'),'--output',str(out)]
    assert cli.main([*base,'--selection-file',str(private)])==0
    frozen=(out/'pilot_plan.json').read_bytes()
    monkeypatch.setattr(cli,'load_boyu_settings',lambda **kw:SimpleNamespace(api_key='SYNTHETIC',chat_completions_url='https://example.invalid/v1/chat/completions',thinking=None,model='synthetic'))
    repository=SimpleNamespace(close=lambda:None)
    monkeypatch.setattr(cli,'RunRepository',lambda *a:repository)
    monkeypatch.setattr(cli,'ArtifactRepository',lambda *a:None)
    monkeypatch.setattr(cli,'OpenAISDKAdapter',lambda **kw:None)
    monkeypatch.setattr(cli,'UnifiedModelGateway',lambda *a,**kw:None)
    monkeypatch.setattr(cli,'usage_totals',lambda *a,**kw:{'unknown_usage_invocations':1,'supplier_requests':7,'reported_tokens':77658})
    def forbidden(**kw):raise AssertionError('Quarantined case must never reach a model stage')
    monkeypatch.setattr(cli,'LiveCase',forbidden)
    assert cli.main([*base,'--execute','--resume'])==2
    assert (out/'pilot_plan.json').read_bytes()==frozen
    assert [row['selection_basis'] for row in json.loads(frozen)['cases']]==[row['selection_basis'] for row in cases]
    cases[0]['selection_basis']='Changed private basis'
    private.write_text(json.dumps({'cases':cases}))
    with pytest.raises(ValueError,match='IMMUTABLE_ARTIFACT_CHANGED:pilot_plan.json'):
        cli.main([*base,'--selection-file',str(private)])
    assert (out/'pilot_plan.json').read_bytes()==frozen


def stack(tmp_path, observations):
    repo=RunRepository(tmp_path/'calls.sqlite3',ArtifactRepository(tmp_path/'artifacts'))
    repo.ensure_run('r','SCALE-07','D_evo',max_model_requests=40)
    context=InvocationContext(patient_id='SCALE-07',purpose='D_evo',condition='EPISODE_CONSTRUCTION_RETROSPECTIVE',repetition=0,run_id='r',budget_id='b',cache_namespace='pending')
    context=context.model_copy(update={'cache_namespace':expected_cache_namespace(context)})
    scope=[dict(source_handle='src',patient_alias='SCALE-07',body_sha256='a'*64,source_version='v1',deidentification_receipt_sha256='b'*64,authorization_basis='SYNTHETIC_TEST')]
    adapter=StaticProviderAdapter(observations)
    gateway=UnifiedModelGateway(adapter,repository=repo,max_attempts=1)
    gateway.start_source_construction(context,scope,'test',['EPISODE11_DISCOVERY'],'cfg',authorized_by='synthetic-test',expires_at=time.time()+300)
    transport=GatewayTransport(gateway,context,scope,'cfg','test',tmp_path/'requests')
    transport.stage,transport.unit='discovery','1'
    return repo,gateway,transport,context,scope,adapter


def observation(text='{"final":{"items":[]}}'):
    return ProviderObservation(status='SUCCESS',raw_content=text,usage=Usage(status='REPORTED',prompt_tokens=20,completion_tokens=10,total_tokens=30))


@pytest.mark.parametrize('text,status',[("{\"final\":{\"items\":[]}}",'SUCCESS'),('invalid json','PARSE_ERROR')])
def test_aud_live_terminal_replay_keeps_original_receipt(tmp_path,text,status):
    repo,gateway,tr,ctx,scope,adapter=stack(tmp_path,[observation(text)])
    messages=[dict(role='user',content='clinical source')]
    first,_=tr.complete(messages)
    path=next((tmp_path/'requests').glob('*.result.json')); original=path.read_bytes()
    _,receipt=tr.complete(messages)
    assert receipt['cache_hit'] and usage_totals(repo)['supplier_requests']==1
    assert path.read_bytes()==original
    assert json.loads(original)['status']==status
    # A new transport/process uses the same original run authorization and result.
    resumed=GatewayTransport(gateway,ctx,scope,'cfg','test',tmp_path/'requests')
    resumed.stage,resumed.unit='discovery','1'
    assert resumed.complete(messages)[0]==first
    assert usage_totals(repo)['supplier_requests']==1
    repo.close()


def test_aud_live_unknown_outcome_never_redispatched(tmp_path):
    unknown=ProviderObservation(status='EXTERNAL_OUTCOME_UNKNOWN',outcome_unknown=True,error_code='timeout')
    repo,_,tr,_,_,_=stack(tmp_path,[unknown,observation()])
    for _ in range(2):
        with pytest.raises(ModelInvocationUnresolved):tr.complete([dict(role='user',content='original request')])
    assert usage_totals(repo)['supplier_requests']==1
    repo.close()


def test_aud_live_quarantine_follows_patient_across_config_revisions(tmp_path):
    """EP11-LIVE-014: a fresh run ID cannot bypass an uncertain patient."""
    from pancreatic_agent.episode_construction.live import PilotBudgetStop, budget_envelope
    unknown=ProviderObservation(status='EXTERNAL_OUTCOME_UNKNOWN',outcome_unknown=True,error_code='timeout')
    repo,gateway,tr,ctx,scope,_=stack(tmp_path,[unknown])
    with pytest.raises(ModelInvocationUnresolved):tr.complete([dict(role='user',content='sent')])
    repo.ensure_run('revised','SCALE-07','D_evo',max_model_requests=40)
    revised=GatewayTransport(gateway,ctx.model_copy(update={'run_id':'revised'}),scope,'cfg2','test',tmp_path/'revised')
    with pytest.raises(PilotBudgetStop,match='UNKNOWN_USAGE_REQUIRES_RECONCILIATION'):
        revised.check_budget([dict(role='user',content='different request')])
    envelope=budget_envelope(repo)
    assert envelope['accounted_token_envelope']==500_000
    assert envelope['quarantined_patients']==['SCALE-07']
    assert not envelope['usage_settled']
    assert usage_totals(repo)['supplier_requests']==1
    repo.close()


def test_aud_live_independent_patient_uses_original_caps_with_full_quarantine_reserve(tmp_path):
    """EP11-LIVE-014: reserve the entire case ceiling, never settle unknown use."""
    from pancreatic_agent.episode_construction import live
    unknown=ProviderObservation(status='EXTERNAL_OUTCOME_UNKNOWN',outcome_unknown=True,error_code='timeout')
    repo,gateway,tr,ctx,scope,_=stack(tmp_path,[unknown])
    with pytest.raises(ModelInvocationUnresolved):tr.complete([dict(role='user',content='sent')])
    repo.ensure_run('independent','SCALE-08','D_evo',max_model_requests=40)
    independent=GatewayTransport(gateway,ctx.model_copy(update={'run_id':'independent','patient_id':'SCALE-08'}),scope,'cfg','test',tmp_path/'independent')
    independent.check_budget([dict(role='user',content='small independent request')])
    assert (live.CASE_REQUEST_CAP,live.CASE_TOKEN_CAP,live.GLOBAL_REQUEST_CAP,live.GLOBAL_TOKEN_CAP)==(40,500_000,120,1_500_000)
    independent.limits=replace(independent.limits,global_token_cap=500_001)
    with pytest.raises(live.PilotBudgetStop,match='TOKEN_RESERVATION_CAP'):
        independent.check_budget([dict(role='user',content='small independent request')])
    assert usage_totals(repo)['unknown_usage_invocations']==1
    repo.close()


def test_aud_live_full_request_context_gate_precedes_dispatch(tmp_path,monkeypatch):
    from pancreatic_agent.episode_construction.live import PilotBudgetStop
    repo,_,tr,_,_,_=stack(tmp_path,[])
    monkeypatch.setattr(tr.meter,'measure',lambda messages:131_072)
    with pytest.raises(PilotBudgetStop,match='FULL_REQUEST_CONTEXT_CAP'):
        tr.check_budget([dict(role='user',content='synthetic')])
    assert usage_totals(repo)['supplier_requests']==0
    repo.close()


def test_aud_live_transport_failure_keeps_sanitized_type_chain(tmp_path):
    """EP11-LIVE-015: diagnostics do not copy credentials from exception text."""
    inner=OSError(54,'SECRET_SENTINEL original body')
    outer=TimeoutError('SECRET_SENTINEL request URL');outer.__cause__=inner
    repo,_,tr,_,_,_=stack(tmp_path,[outer])
    with pytest.raises(ModelInvocationUnresolved):tr.complete([dict(role='user',content='synthetic')])
    paths=list((tmp_path/'artifacts').glob('*-exception-1/1/*.json'))
    assert len(paths)==1
    raw=paths[0].read_text(); saved=json.loads(raw)
    assert [e['type'] for e in saved['exception_type_chain']]==['TimeoutError',type(inner).__name__]
    assert saved['exception_type_chain'][1]['errno']==54
    assert 'SECRET_SENTINEL' not in raw
    assert usage_totals(repo)['supplier_requests']==1
    repo.close()


def test_aud_live_source_scope_does_not_authorize_formal_release(tmp_path):
    repo,gateway,tr,ctx,scope,_=stack(tmp_path,[observation()])
    changed=[{**scope[0],'patient_alias':'SCALE-08'}]
    with pytest.raises(BindingMismatch):gateway.start_source_construction(ctx,changed,'test',['EPISODE11_DISCOVERY'],'cfg',resume=True)
    with pytest.raises(BindingMismatch):repo.check_release_scope(ctx,'formal-episode',[],'test',gateway.provider_profile)
    repo.close()


def test_aud_live_capped_budget_allows_free_replay(tmp_path):
    repo,_,tr,_,_,_=stack(tmp_path,[observation()])
    messages=[dict(role='user',content='source')]
    tr.complete(messages)
    # Simulate the 40th response persisted just before the process stopped.
    repo.connection.execute('UPDATE model_invocations SET http_attempt_count=40')
    budget=GatewayLedgerBudget(max_requests=40,max_total_tokens=500000,spent_requests=40,spent_tokens=500000)
    assert budget.exhausted() is None
    assert tr.complete(messages)[1]['cache_hit']
    from pancreatic_agent.episode_construction.live import PilotBudgetStop
    with pytest.raises(PilotBudgetStop):tr.complete([dict(role='user',content='new request')])
    assert usage_totals(repo)['supplier_requests']==40
    repo.close()


def test_source_paging_preserves_complete_body_and_stable_tool_result():
    text='原文'*20000
    src=SourceRecord(patient_id='SCALE-07',source_id='s',source_version='v',text=text,authorized=True,authorization_basis='SYNTHETIC')
    tools=SourceTools(SourceBinding('SCALE-07',[src]))
    pages=[x for batch in tools.batches(10000) for x in batch]
    assert ''.join(p['text'] for p in pages)==text
    assert tools.read('S0001',0,6000)==tools.read('S0001',0,6000)
    from scripts.cohort_construction.p2_checkpoint_harness.tools import ToolError
    with pytest.raises(ToolError): tools.read('S0001',0,6001)


def live_case(tmp_path, observations, *, resume=False, repository=None, gateway=None,
              source_text='Exact original sentence.', **settings):
    from pancreatic_agent.episode_construction.live import LiveCase
    if repository is None:
        repository=RunRepository(tmp_path/'pilot.sqlite3',ArtifactRepository(tmp_path/'artifacts'))
        gateway=UnifiedModelGateway(StaticProviderAdapter(observations),repository=repository,max_attempts=1)
    sources=[SourceRecord(patient_id='SCALE-07',source_id='s',source_version='v',
        text=source_text,text_sha256=hashlib.sha256(source_text.encode()).hexdigest(),
        authorized=True,authorization_basis='SYNTHETIC')]
    return LiveCase(alias='SCALE-07',sources=sources,ingress={'test':'synthetic'},root=tmp_path,
        out=tmp_path/'case',repository=repository,gateway=gateway,model='test',resume=resume,**settings)


def test_aud_live_structured_final_survives_local_repair(tmp_path):
    bad={'citations':[{'source_handle':'S0001','quote':'Missing sentence.'}],
         'event_kind':'REASSESSMENT','scope':'UNCERTAIN','reason':'synthetic uncertain review'}
    fixed={**bad,'citations':[{'source_handle':'S0001','quote':'Exact original sentence.'}]}
    case=live_case(tmp_path,[observation(json.dumps({'final':{'items':[bad]}})),
                             observation(json.dumps({'final':{'items':[fixed]}}))])
    result=case.task('discovery','001',{'sources':list(case.source_tools.batches())[0]})
    assert len(result)==1
    requests=[json.loads(p.read_text()) for p in (tmp_path/'case/requests').glob('*.request.json')]
    repair=next(r for r in requests if len(r['request']['messages'])>3)
    assistant=next(m for m in repair['request']['messages'] if m['role']=='assistant')
    assert json.loads(assistant['content'])['final']['items']==[bad]
    assert usage_totals(case.repository)['supplier_requests']==2
    assert case.stage_receipts[0]['loaded'] and case.stage_receipts[0]['request_after_load']
    case.harness.close();case.repository.close()


def test_aud_live_interrupted_tool_step_reuses_both_completed_requests(tmp_path):
    tool={'tool_calls':[{'name':'search_sources','arguments':{'query':'Exact'}}]}
    case=live_case(tmp_path,[observation(json.dumps(tool)),observation()])
    original=case.transport.complete
    def interrupt_after_persistence(*args,**kwargs):
        value=original(*args,**kwargs)
        if usage_totals(case.repository)['supplier_requests']==2:
            raise RuntimeError('SYNTHETIC_PROCESS_INTERRUPTION_AFTER_COMPLETED_RESPONSE')
        return value
    case.transport.complete=interrupt_after_persistence
    payload={'sources':list(case.source_tools.batches())[0]}
    with pytest.raises(RuntimeError,match='SYNTHETIC_PROCESS_INTERRUPTION'):
        case.task('discovery','001',payload)
    case.harness.close()
    resumed=live_case(tmp_path,[],resume=True,repository=case.repository,gateway=case.gateway)
    assert resumed.task('discovery','001',payload)==[]
    assert usage_totals(case.repository)['supplier_requests']==2
    assert len(list((tmp_path/'case/requests').glob('*.result.json')))==2
    resumed.harness.close();case.repository.close()


def test_aud_live_empty_discovery_completes_all_empty_consumers(tmp_path):
    inventory=observation(json.dumps({'final':{'items':[{'observation':'Synthetic inventory coverage.'}]}}))
    case=live_case(tmp_path,[inventory,observation()])
    result=case.run()
    assert len(result['live_stage_receipts'])==8
    assert usage_totals(case.repository)['supplier_requests']==2
    skipped=[r for r in result['live_stage_receipts'] if r.get('skip_reason')]
    assert len(skipped)==6 and all(not r['loaded'] for r in skipped)
    assert all(r['representation']=='ADAPTER_NORMALIZED_STAGE_ITEMS' for r in result['stage_item_journal'])
    case.repository.close()


@pytest.mark.parametrize('count',[0,2])
def test_revision_inventory_cardinality_never_reports_completion(tmp_path,count):
    """EP11-LIVE-016: an assessment container cannot be absent or duplicated."""
    case=live_case(tmp_path,[observation(json.dumps({'final':{'items':[
        {'observation':'Synthetic coverage.'} for _ in range(count)]}}))])
    with pytest.raises(RuntimeError,match='INVENTORY_ASSESSMENT_CARDINALITY'):
        case.run()
    assert not (tmp_path/'case/tasks/source-inventory-01.json').exists()
    assert (tmp_path/'case/tasks/source-inventory-01.partial.json').exists()
    assert usage_totals(case.repository)['supplier_requests']==1
    assert not (tmp_path/'case/result.json').exists()
    case.harness.close();case.repository.close()


def test_revision_cross_batch_evidence_and_temporal_blockers_reach_model(tmp_path,monkeypatch):
    """EP11-LIVE-017/018: exercise all eight adapters with scripted responses."""
    from pancreatic_agent.episode_construction import live
    def final(items):return observation(json.dumps({'final':{'items':items}}))
    events=[dict(citations=[dict(source_handle='S0001',quote=q)],event_kind='REASSESSMENT',
                 scope='UNCERTAIN',reason='Synthetic source event.')
            for q in ('Exact','original sentence.')]
    domain=[dict(event_handle='E000'+str(i),opportunity_type='MANAGEMENT_REASSESSMENT',
                 decision_question='Synthetic question '+str(i)) for i in (1,2)]
    # Force separate Domain and CP units so the comparison directory must carry
    # the other unit's original evidence, not just an opaque candidate handle.
    monkeypatch.setattr(live,'compact_chunks',lambda rows,max_chars=32000:([r] for r in rows))
    case=live_case(tmp_path,[final([{'observation':'Synthetic inventory.'}]),final(events),
        final([domain[0]]),final([domain[1]]),final([]),final([]),
        final([]),final([]),final([]),final([])])
    result=case.run()
    assert len(result['live_stage_receipts'])==10
    assert usage_totals(case.repository)['supplier_requests']==10
    tasks={}
    for p in (tmp_path/'case/requests').glob('*.request.json'):
        request=json.loads(p.read_text())
        body=next(json.loads(m['content']) for m in request['request']['messages']
            if m.get('content','').startswith('{"clinical_reference":'))
        tasks.setdefault(request['stage'],[]).append(body['input'])
        if request['stage']=='cp-adjudication':
            assert body['task_scope']=={
                'target_candidate_handles':[body['input']['candidates'][0]['candidate_handle']],
                'directory_role':'REFERENCE_ONLY_DO_NOT_ADJUDICATE',
                'instruction':'仅裁决target_candidate_handles；all_candidate_directory仅用于跨批次比较，不得为目录中的其他候选输出item。',
            }
    for payload in tasks['cp-adjudication']:
        assert len(payload['candidates'])==1 and len(payload['all_candidate_directory'])==2
        for candidate in payload['all_candidate_directory']:
            assert candidate['evidence_summary']
            for cite in candidate['evidence_summary']:
                assert cite['source_handle']=='S0001'
                assert cite['quote'] in case.source_tools.read('S0001')['text']
    for stage in ('temporal-eligibility','research-material-projection'):
        assert all('MISSING_VERIFIED_DECISION_BOUNDARY' in p['blocking_reasons']
            for p in tasks[stage][0]['strict_gate_preview'])
    assert all(not m['doctor_release'] for m in result['materials'])
    case.repository.close()


@pytest.mark.parametrize('repair', [False, True])
def test_revision_cp_field_presence_survives_full_live_adapter_and_repair(tmp_path,repair):
    """EP11-SEM-015: scripted eight-stage execution, not a real model pilot."""
    def final(items):return observation(json.dumps({'final':{'items':items}}))
    proposal={'candidate_handle':'C0001','semantic_disposition':'KEEP_CP',
        'opportunity_test':{'opportunity_existence':'EXISTS','trigger_status':'SUPPORTED',
            'action_space_status':'SINGLE_IDENTIFIED','reasonable_actions':['Resume']},
        'reason':'Synthetic independent reassessment.'}
    sequence=[final([{'observation':'Synthetic inventory.'}]),final([{
        'citations':[{'source_handle':'S0001','quote':'Exact original sentence.'}],
        'event_kind':'REASSESSMENT','scope':'YES','reason':'Synthetic event.'}]),final([{
        'event_handle':'E0001','opportunity_type':'MANAGEMENT_REASSESSMENT',
        'cp_origin':'DOCUMENTED_MANAGEMENT','clinical_phase':'POST_NAT',
        'decision_domain':'RESTAGING','decision_question':'Resume treatment?'}])]
    if repair:sequence.append(final([{**proposal,'reason':''}]))
    sequence.extend([final([proposal]),final([]),final([]),final([]),final([])])
    case=live_case(tmp_path,sequence)
    result=case.run();candidate=result['opportunities'][0]
    assert candidate['cp_origin']=='DOCUMENTED_MANAGEMENT'
    assert (candidate['clinical_phase'],candidate['decision_domain'],candidate['decision_question'])==('POST_NAT','RESTAGING','Resume treatment?')
    assert candidate['semantic_disposition']=='KEEP_CP'
    task=json.loads((tmp_path/'case/tasks/cp-adjudication-001.json').read_text())
    inherited=('cp_origin','trigger','clinical_phase','decision_domain','decision_question')
    assert all(k not in task['items'][0] and k not in candidate['adjudication'] for k in inherited)
    case.task_parent_handles=set()
    with pytest.raises(BindingError,match='CP_ADJUDICATION_CANDIDATE_OUTSIDE_CURRENT_REQUEST'):
        case.validate_item('cp-adjudication',task['items'][0])
    from pancreatic_agent.episode_construction.semantic import CPAdjudication
    assert not {'cp_origin','trigger'} & set(CPAdjudication.model_json_schema()['required'])
    assert len(result['live_stage_receipts'])==8
    assert usage_totals(case.repository)['supplier_requests']==8+int(repair)
    assert all(not m['doctor_release'] for m in result['materials'])
    case.repository.close()


def test_aud_live_search_and_directory_are_bounded(tmp_path):
    case=live_case(tmp_path,[])
    from scripts.cohort_construction.p2_checkpoint_harness.tools import ToolError
    with pytest.raises(ToolError):case.source_tools.search('x'*201)
    assert len(case.source_tools.list_sources()['sources'])==1
    assert case.source_tools.read('S0001')['clock_meaning'].startswith('UNVERIFIED')
    case.harness.close();case.repository.close()


def test_aud_live_revision_keeps_donor_separate_and_keeps_patient_budget(tmp_path):
    from pancreatic_agent.episode_construction import live
    case=live_case(tmp_path,[observation()])
    payload={'sources':list(case.source_tools.batches())[0]}
    assert case.task('discovery','001',payload)==[]
    case.harness.close()
    revised=live_case(tmp_path,[],resume=True,repository=case.repository,gateway=case.gateway,
        budget=replace(case.limits,case_token_cap=499_999))
    assert revised.run_id!=case.run_id
    with pytest.raises(ValueError,match='COMPLETED_TASK_WIRE_CONFIGURATION_CHANGED'):
        revised.task('discovery','001',payload)
    assert not revised.stage_receipts
    assert usage_totals(case.repository,patient_id='SCALE-07')['supplier_requests']==1
    case.repository.connection.execute('UPDATE model_invocations SET http_attempt_count=40')
    with pytest.raises(live.PilotBudgetStop,match='SUPPLIER_REQUEST_CAP'):
        revised.transport.check_budget([{'role':'user','content':'new'}])
    assert usage_totals(case.repository)['supplier_requests']==40
    revised.harness.close();case.repository.close()


def test_aud_live_relation_repair_cannot_change_endpoints(tmp_path):
    bad=dict(from_handle='C0001',to_handle='C0003',relation_type='SUPPORTS',semantic_status='SUPPORTED',
             citations=[dict(source_handle='S0001',quote='missing')],reason='synthetic')
    outside={**bad,'from_handle':'C0004','to_handle':'C0005',
             'citations':[dict(source_handle='S0001',quote='Exact original sentence.')]}
    case=live_case(tmp_path,[observation(json.dumps({'final':{'items':[bad]}})),
        observation(json.dumps({'final':{'items':[outside]}}))])
    assert case.task('transition','01',{'candidates':[]})==[]
    assert any('REPAIR_TARGET_OUTSIDE_REJECTED_ITEMS' in r['code'] for r in case.invalid)
    case.harness.close();case.repository.close()


def test_aud_live_domain_repair_keeps_legitimate_same_event_sibling(tmp_path):
    """EP11-SEM-008: questions sharing one event are not program duplicates."""
    valid=dict(event_handle='E0001',opportunity_type='MANAGEMENT_REASSESSMENT',
        decision_question='Hold treatment?',citations=[dict(source_handle='S0001',quote='Exact original sentence.')])
    bad={**valid,'decision_question':'Resume treatment?',
        'citations':[dict(source_handle='S0001',quote='missing')]}
    repaired={**bad,'citations':valid['citations']}
    case=live_case(tmp_path,[observation(json.dumps({'final':{'items':[valid,bad]}})),
        observation(json.dumps({'final':{'items':[repaired]}}))])
    case.result={'discovery':[{'candidate_handle':'E0001'}]}
    items=case.task('domain-projection','01',{'events':[]})
    assert [i['decision_question'] for i in items]==['Hold treatment?','Resume treatment?']
    assert len(case.invalid)==1
    case.harness.close();case.repository.close()


def test_revision_pilot_audit_accepts_legacy_config_and_detects_changed_wire(tmp_path):
    """EP11-LIVE-019: audit old wire schemas read-only; never invent a hash."""
    from pancreatic_agent.episode_construction.runtime import digest
    from scripts.cohort_construction.p2_checkpoint_harness.audit_episode_live import audit
    inventory=observation(json.dumps({'final':{'items':[{'observation':'Synthetic coverage.'}]}}))
    case=live_case(tmp_path,[inventory,observation()])
    case.run()
    sources=[s.model_dump(mode='json') for s in case.sources]
    case.repository.close()
    (tmp_path/'case').rename(tmp_path/'SCALE-07')
    (tmp_path/'pilot.sqlite3').rename(tmp_path/'runs.sqlite3')
    destination=tmp_path/'SCALE-07'
    save_json(destination/'sources.json',sources)
    save_json(destination/'ingress_receipt.json',{'redaction_idempotence':'PASS','changed_bodies':0})
    save_json(tmp_path/'pilot_plan.json',{'cases':[{'patient_alias':'SCALE-07','discovery_batches':1}],
        'ceilings':{'per_case_reported_tokens':500000}})
    for path in (destination/'requests').glob('*.request.json'):
        request=json.loads(path.read_text())
        config=json.loads((destination/'run_configs'/(request['config_hash']+'.json')).read_text())
        config.pop('stage_schemas')
        request['config_hash']=digest(config)
        save_json(destination/'run_configs'/(request['config_hash']+'.json'),config)
        save_json(path,request)
    ledger=tmp_path/'runs.sqlite3';original=ledger.read_bytes()
    summary=audit(tmp_path,tmp_path/'audit')
    assert summary['integrity_checks']=='PASS' and summary['supplier_requests']==2
    assert ledger.read_bytes()==original
    calls=json.loads((tmp_path/'audit/calls_audit.json').read_text())
    assert all(c['skill']['schema_sha256'] and not c['skill']['config_schema_hash_present'] for c in calls)
    assert all(c['skill']['loaded_and_injected_in_actual_request'] for c in calls)
    path=next((destination/'requests').glob('*.request.json'))
    changed=json.loads(path.read_text());changed['request']['messages'][0]['content']+=' CORRUPTED'
    save_json(path,changed)
    with pytest.raises(RuntimeError,match='PILOT_AUDIT_INTEGRITY_FAILURE'):
        audit(tmp_path,tmp_path/'audit-corrupted')
    failed=json.loads((tmp_path/'audit-corrupted/summary.json').read_text())
    assert failed['integrity_checks']=='FAIL' and ledger.read_bytes()==original
