"""Read-only pilot reconciliation; writes new audit files, never invokes a model.

The SQLite invocation ledger is authoritative. Replayed calls.jsonl entries do
not add supplier requests or tokens. Partial Discovery items remain partial;
this audit does not construct CPs or fill unexecuted stages.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3

from pancreatic_agent.episode_construction import FINALIZATION_SCHEMA, NORMALIZATION_SCHEMA
from pancreatic_agent.episode_construction.registry import STAGES
from pancreatic_agent.episode_construction.runtime import digest


def read(path):
    return json.loads(path.read_text())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path, value):
    path.write_text(json.dumps(value,ensure_ascii=False,indent=2)+"\n")


def request_schema_hash(request):
    """Recover the actual wire contract without editing older run configs."""
    for message in request['request']['messages']:
        try:
            value=json.loads(message.get('content') or '')
        except (ValueError,TypeError):
            continue
        if isinstance(value,dict) and isinstance(value.get('item_schema'),dict):
            return digest(value['item_schema'])
    return None


def ledger_time(value):
    if isinstance(value,(int,float)):
        return datetime.fromtimestamp(value,timezone.utc).isoformat()
    parsed=datetime.fromisoformat(value.replace('Z','+00:00'))
    return parsed.astimezone(timezone.utc).isoformat() if parsed.tzinfo else None


def audit(root, output, *, ledger_path=None):
    root,output=Path(root).resolve(),Path(output).resolve()
    output.mkdir(parents=True,exist_ok=False,mode=0o700)
    plan=read(root/'pilot_plan.json')
    planned={c['patient_alias']:c for c in plan['cases']}
    ledger_path=Path(ledger_path).resolve() if ledger_path else root/'runs.sqlite3'
    connection=sqlite3.connect(ledger_path.as_uri()+'?mode=ro',uri=True)
    connection.row_factory=sqlite3.Row
    ledger=[dict(r) for r in connection.execute(
        'SELECT m.*,r.patient_id FROM model_invocations m JOIN runs r USING(run_id) ORDER BY m.created_at')]
    connection.close()
    if ledger_path != root/'runs.sqlite3':
        experiment_runs = {
            read(path)["run_id"]
            for alias in planned for path in (root/alias/"run_lineage").glob("*.json")
        }
        ledger = [row for row in ledger if row["run_id"] in experiment_runs]
    manifest=[];problems=[];calls=[];cases=[]
    unexpected={r['patient_id'] for r in ledger}-set(planned)
    if unexpected:problems.append({'code':'UNPLANNED_PATIENT_IN_LEDGER','patients':sorted(unexpected)})
    for alias in planned:
        case=root/alias;destination=output/alias;destination.mkdir(mode=0o700)
        sources=read(case/'sources.json');ingress=read(case/'ingress_receipt.json')
        final_result=read(case/'result.json') if (case/'result.json').exists() else None
        tasks={p.stem:read(p) for p in (case/'tasks').glob('*.json')} if (case/'tasks').exists() else {}
        sessions=[]
        for path in sorted((case/'harness/sessions').glob('*.jsonl')):
            for line in path.read_text().splitlines():
                event=json.loads(line)
                if event.get('type')=='skill/load':sessions.append((str(path.relative_to(root)),event['payload']))
        receipts=[json.loads(line) for line in (case/'calls.jsonl').read_text().splitlines()] if (case/'calls.jsonl').exists() else []
        by_request={}
        for path in (case/'requests').glob('*.request.json'):
            value=read(path)
            if value['request_sha256'] in by_request:
                problems.append({'code':'DUPLICATE_REQUEST_ARTIFACT_HASH','file':str(path.relative_to(root))})
            by_request[value['request_sha256']]=(path,value)
        own=[r for r in ledger if r['patient_id']==alias];own_calls=[]
        for row in own:
            found=by_request.get(row['request_sha256'])
            if not found:
                problems.append({'code':'LEDGER_REQUEST_FILE_MISSING','invocation_id':row['invocation_id']});continue
            path,request=found;result_path=path.with_name(path.name.replace('.request.json','.result.json'))
            result=read(result_path) if result_path.exists() else None
            checks={'request_sha256':digest(request['request'])==row['request_sha256'],
                'prompt_sha256':digest([{k:v for k,v in m.items() if v is not None} for m in request['request']['messages']])==request['prompt_sha256'],
                'result_matches_ledger':result==json.loads(row['result_json']) if row['result_json'] else result is None,
                'status_matches':result is not None and result['status']==row['status'],
                'raw_content_sha256':result is not None and (hashlib.sha256(result['raw_content'].encode()).hexdigest() if result.get('raw_content') is not None else None)==result.get('raw_content_sha256')}
            if not all(checks.values()):problems.append({'code':'CALL_INTEGRITY_MISMATCH','invocation_id':row['invocation_id'],'checks':checks})
            config_path=case/'run_configs'/(request['config_hash']+'.json')
            config=read(config_path) if config_path.exists() else read(case/'run_config.json')
            skill_name=('episode-protocol-v12-' if config['schema'] in {NORMALIZATION_SCHEMA, FINALIZATION_SCHEMA} else 'episode-protocol-v11-')+request['stage']
            messages=request['request']['messages']
            injected=[m['content'] for m in messages if (m.get('content') or '').startswith('[skill: '+skill_name+']')]
            matching=[(p,s) for p,s in sessions if s.get('name')==skill_name and any(s.get('text')==x for x in injected)]
            catalog=any(('- '+skill_name+':') in (m.get('content') or '') for m in messages if m['role']=='system')
            wire_schema_hash=request_schema_hash(request)
            declared_schema_hash=config.get('stage_schemas',{}).get(request['stage'])
            if declared_schema_hash is not None and declared_schema_hash!=wire_schema_hash:
                problems.append({'code':'REQUEST_SCHEMA_CONFIG_MISMATCH','invocation_id':row['invocation_id']})
            if digest(config)!=request['config_hash']:
                problems.append({'code':'REQUEST_CONFIG_HASH_MISMATCH','invocation_id':row['invocation_id']})
            task=tasks.get(request['stage']+'-'+request['unit'])
            content=(result or {}).get('raw_content');parsed=None
            try:parsed=json.loads(content) if content else None
            except ValueError:pass
            visible_tools=(parsed or {}).get('tool_calls',[]) if isinstance(parsed,dict) else []
            replay_receipts=[r for r in receipts if r.get('invocation_id')==row['invocation_id'] and r.get('cache_hit')]
            dispatched=next((r for r in receipts if r.get('invocation_id')==row['invocation_id'] and not r.get('cache_hit')),None)
            item={'patient_alias':alias,'run_id':row['run_id'],'invocation_id':row['invocation_id'],
                'request_id':request['request']['request_id'],'request_sha256':row['request_sha256'],
                'prompt_sha256':request['prompt_sha256'],'raw_content_sha256':(result or {}).get('raw_content_sha256'),
                'stage':request['stage'],'unit':request['unit'],'status':row['status'],'http_attempts':row['http_attempt_count'],
                'created_at_ledger':row['created_at'],'updated_at_ledger':row['updated_at'],
                'created_at_utc':ledger_time(row['created_at']),
                'updated_at_utc':ledger_time(row['updated_at']),
                'gateway_latency_seconds':dispatched.get('latency_seconds') if dispatched else None,
                'latency_scope':'GATEWAY_DISPATCH_NOT_PROVIDER_COMPUTE_ONLY','free_replay_receipts':len(replay_receipts),
                'usage':json.loads(row['usage_json']) if row['usage_json'] else None,'provider_cost':'UNKNOWN',
                'provider':'SYNTHETIC_ADAPTER' if config.get('data_origin')=='SYNTHETIC' else 'boyu',
                'data_origin':config.get('data_origin','HISTORICAL_REAL_CLINICAL'),
                'model':request['request']['model'],'provider_request_id':(result or {}).get('provider_request_id'),
                'error_code':(result or {}).get('error_code'),'checks':checks,
                'skill':{'name':skill_name,'catalog_present_in_actual_request':catalog,
                    'loaded_and_injected_in_actual_request':bool(injected and matching),
                    'session_load_evidence':[p for p,_ in matching],
                    'injected_content_sha256':[hashlib.sha256(x.encode()).hexdigest() for x in injected],
                    'injected_body_sha256':[hashlib.sha256(x.split('\n\n',1)[1].encode()).hexdigest() for x in injected],
                    'skill_file_sha256_from_run_config':config['skills'][request['stage']],
                    'registry_sha256':config['registry'],'schema_version':config['schema'],
                    'schema_sha256':wire_schema_hash,
                    'schema_hash_evidence':'ACTUAL_REQUEST_ITEM_SCHEMA',
                    'config_schema_hash_present':declared_schema_hash is not None,
                    'completed_task_receipt':task['receipt'] if task else None,
                    'observable_use':'TOOL_CALL_PROPOSED' if visible_tools else 'OUTPUT_FORMAT_OBSERVED' if isinstance(parsed,dict) and isinstance(parsed.get('final'),dict) else 'INJECTION_ONLY_NO_COMPLETED_TASK',
                    'visible_tool_names':[t.get('name') for t in visible_tools],
                    'causal_skill_use_proven':False},
                'request_file':str(path.relative_to(root)),'result_file':str(result_path.relative_to(root))}
            calls.append(item);own_calls.append(item)
        total=sum((c['usage'] or {}).get('total_tokens') or 0 for c in own_calls)
        coverage=read(case/'source_coverage.json') if (case/'source_coverage.json').exists() else {
            'source_count':len(sources),'fully_presented_sources':0,'unread_or_incomplete_handles':
            ['S%04d'%i for i in range(1,len(sources)+1)],'meaning':'No completed Discovery task.'}
        discovery=[v for k,v in tasks.items() if k.startswith('discovery-')]
        items=[item for task in discovery for item in task['items']]
        invalid=[item for task in discovery for item in task.get('invalid',[])]
        stages=[]
        for stage in STAGES:
            completed=[k for k in tasks if k.startswith(stage+'-')]
            attempted=[c for c in own_calls if c['stage']==stage]
            skipped=[r for r in (final_result or {}).get('live_stage_receipts',[])
                if r['stage']==stage and r.get('skip_reason')]
            status='COMPLETED_TASKS_ONLY' if completed else 'SKIPPED_NO_OBJECTS' if skipped else 'INTERRUPTED' if attempted else 'NOT_RUN_EXTERNAL_PREDECESSOR_BLOCKED'
            if stage=='discovery' and len(completed)<planned[alias]['discovery_batches']:
                status='PARTIAL_BATCHES' if completed else status
            stages.append({'stage':stage,'status':status,'completed_task_units':completed,
                'supplier_requests':sum(c['http_attempts'] for c in attempted),
                'task_receipts':[tasks[k]['receipt'] for k in completed],
                'skip_receipts':skipped,
                'reason':'; '.join(r['skip_reason'] for r in skipped) if skipped else 'External invocation outcome unknown; no offline replacement.' if status!='COMPLETED_TASKS_ONLY' else None})
        uncertain=sum(c['status'] in {'IN_FLIGHT','EXTERNAL_OUTCOME_UNKNOWN'} for c in own_calls)
        completion='COMPLETED' if (case/'result.json').exists() and not uncertain else 'BLOCKED_EXTERNAL_OUTCOME_UNKNOWN' if uncertain else 'INCOMPLETE'
        report={'classification':'ENGINEERING','patient_alias':alias,'completion':completion,
            'time_exposure':'RETROSPECTIVE_FULL_COURSE_NOT_AS_OF','supplier_requests':sum(c['http_attempts'] for c in own_calls),
            'reported_tokens':total,'unknown_usage_invocations':sum(c['status']=='EXTERNAL_OUTCOME_UNKNOWN' for c in own_calls),
            'provider_cost':'UNKNOWN','sources':len(sources),'source_body_hashes_verified':all(hashlib.sha256(s['text'].encode()).hexdigest()==s['text_sha256'] for s in sources),
            'deidentification_receipt_sha256':sha(case/'ingress_receipt.json'),'redaction_idempotence':ingress['redaction_idempotence'],
            'changed_bodies':ingress['changed_bodies'],'discovery_bound_items_in_completed_batches':len(items),
            'original_rejected_discovery_rows':len(invalid),'completed_discovery_batches':len(discovery),
            'source_coverage':coverage,'coverage_scope':'COMPLETED_DISCOVERY_TASK_INPUTS_ONLY_NOT_UNKNOWN_REQUESTS_OR_ATTENTION',
            'stages':stages,'cp':'NOT_RUN' if not any(k.startswith('cp-adjudication-') for k in tasks) else 'SEE_TASKS',
            'episodes':'NOT_RUN' if not any(k.startswith('episode-lifecycle-') for k in tasks) else 'SEE_TASKS',
            'transitions':'NOT_RUN' if not any(k.startswith('transition-') for k in tasks) else 'SEE_TASKS',
            'strict_replay_release':False,'physician_tasks_created':0,'independent_clinical':'MISSING',
            'unknown_semantics':'Unexecuted stages are not zero clinical events and not missing patient data.'}
        write(destination/'case_audit.json',report)
        write(destination/'bound_discovery_items.partial.json',{'classification':'AGENT_PROVISIONAL','scope':'COMPLETED_BATCHES_ONLY_NOT_COMPLETE_DISCOVERY','items':items,'original_rejections_and_repairs':invalid})
        origin='合成运行' if own_calls and all(c['data_origin']=='SYNTHETIC' for c in own_calls) else '真实运行'
        text=f"# {alias} {origin}审计\n\n状态：{completion}。\n\n"
        text+=f"获准原始来源 {len(sources)} 份；供应商请求 {report['supplier_requests']} 次，已报告 tokens {total:,}，未知用量调用 {report['unknown_usage_invocations']} 次；费用 UNKNOWN。\n\n"
        text+=f"完成 Discovery 批次 {len(discovery)}，绑定模型表述 {len(items)}；完成批次呈现完整来源 {coverage['fully_presented_sources']}/{len(sources)}。未完成请求是否被模型处理仍未知。\n\n"
        text+='| 阶段 | 状态 | 实际供应商请求 |\n| --- | --- | --- |\n'+''.join(f"| {s['stage']} | {s['status']} | {s['supplier_requests']} |\n" for s in stages)
        text+='\n各阶段是否运行见上表；未生成对象数不表示患者没有机会。模型结果为 AGENT_PROVISIONAL；严格回放与医生释放均未授予。逐请求 Skill 注入、原始响应、来源 hash 和失败条目见 JSON 审计与原始文件。\n'
        (destination/'REPORT.md').write_text(text)
        cases.append({k:report[k] for k in ('patient_alias','completion','sources','supplier_requests','reported_tokens','unknown_usage_invocations','discovery_bound_items_in_completed_batches','completed_discovery_batches')})
        for path in sorted(case.rglob('*')):
            if not path.is_file():continue
            manifest.append({'file':str(path.relative_to(root)),'sha256':sha(path),'bytes':path.stat().st_size})
    case_cap=plan['ceilings']['per_case_reported_tokens']
    envelope=sum(case_cap if c['unknown_usage_invocations'] else c['reported_tokens'] for c in cases)
    completed=sum(c['completion']=='COMPLETED' for c in cases)
    summary={'classification':'ENGINEERING','created_at':datetime.now(timezone.utc).isoformat(),
        'real_model_calls':sum(c['data_origin']!='SYNTHETIC' for c in calls),
        'model_invocations':len(calls),'supplier_requests':sum(c['http_attempts'] for c in calls),
        'reported_tokens':sum((c['usage'] or {}).get('total_tokens') or 0 for c in calls),
        'status_counts':dict(Counter(c['status'] for c in calls)),
        'completed_cases':completed,'required_completed_cases':len(planned),
        'acceptance':'MET' if completed==len(planned) else 'NOT_MET_EXTERNAL_OUTCOMES_UNRESOLVED' if any(c['unknown_usage_invocations'] for c in cases) else 'NOT_MET_INCOMPLETE',
        'integrity_checks':'PASS' if not problems else 'FAIL','problems':problems,'cases':cases,
        'unknown_total_tokens_and_cost':'UNKNOWN_NOT_ZERO','conservative_global_token_envelope':envelope,
        'future_dispatch':'BLOCKED_ALL_PLANNED_PATIENTS_QUARANTINED' if all(c['unknown_usage_invocations'] for c in cases) else 'SEE_ORIGINAL_CAPS_AND_QUARANTINE_POLICY',
        'physician_tasks_created':0,'strict_replay_release':False}
    write(output/'summary.json',summary);write(output/'calls_audit.json',calls);write(output/'input_file_manifest.json',manifest)
    if problems:raise RuntimeError('PILOT_AUDIT_INTEGRITY_FAILURE')
    return summary


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pilot',required=True,type=Path);parser.add_argument('--output',required=True,type=Path)
    parser.add_argument('--ledger',type=Path,help='Original shared ledger for a v1.2 pilot artifact directory')
    args=parser.parse_args(argv)
    print(json.dumps(audit(args.pilot,args.output,ledger_path=args.ledger),ensure_ascii=False))


if __name__=='__main__':raise SystemExit(main())
