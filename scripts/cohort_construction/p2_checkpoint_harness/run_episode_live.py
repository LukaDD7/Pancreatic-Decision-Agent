"""Authorized three-patient Episode v1.1 pilot; plan first, then --execute.

The sole provider path is the project's model_api settings and Unified Gateway.
"""
from __future__ import annotations
import argparse
import fcntl
import hashlib
import json
from pathlib import Path
import traceback

from pancreatic_agent.episode_construction.live import (prepare_sources,SourceTools,LiveCase,save_json,usage_totals,budget_envelope,
    CASE_REQUEST_CAP,CASE_TOKEN_CAP,GLOBAL_REQUEST_CAP,GLOBAL_TOKEN_CAP)
from pancreatic_agent.episode_construction.binding import SourceBinding
from pancreatic_agent.episode_construction.registry import REPO_ROOT
from pancreatic_agent.sequential.model_gateway import OpenAISDKAdapter,UnifiedModelGateway
from pancreatic_agent.sequential.persistence import RunRepository,ArtifactRepository
from scripts.cohort_construction.model_api import load_boyu_settings

ALIASES=['SCALE-08','SCALE-07','SCALE-02']


def selection_basis(output: Path, selection_file: Path | None = None):
    """Keep individual clinical selection evidence in private runtime inputs.

    Existing plans retain their exact original basis on resume. A new plan
    requires an explicit private selection file; code never invents its basis.
    The authorized aliases and all budget ceilings remain fixed.
    """
    path=selection_file or output/'pilot_plan.json'
    if not path.is_file():
        raise ValueError('PRIVATE_SELECTION_FILE_REQUIRED_FOR_NEW_PILOT_PLAN')
    cases=json.loads(path.read_text()).get('cases')
    if not isinstance(cases,list) or len(cases)!=len(ALIASES):
        raise ValueError('SELECTION_MUST_MATCH_AUTHORIZED_THREE_CASES')
    if [row.get('patient_alias') if isinstance(row,dict) else None for row in cases]!=ALIASES:
        raise ValueError('SELECTION_MUST_MATCH_AUTHORIZED_THREE_CASES')
    reasons={row['patient_alias']:row.get('selection_basis') for row in cases}
    if any(not isinstance(reason,str) or not reason.strip() for reason in reasons.values()):
        raise ValueError('ORIGINAL_SOURCE_SELECTION_BASIS_REQUIRED')
    return reasons


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--package',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--selection-file',type=Path,
        help='Private JSON with cases: patient_alias and original-source selection_basis; required for a new plan')
    parser.add_argument('--execute',action='store_true')
    parser.add_argument('--resume',action='store_true')
    args=parser.parse_args(argv)
    output=args.output.resolve();output.mkdir(parents=True,exist_ok=True)
    with (output/'pilot.lock').open('a+') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        reasons=selection_basis(output,args.selection_file)
        prepared=[];plan=[]
        for alias in ALIASES:
            path=args.package/'annex'/alias/'aliased_sources.json'
            _,sources,ingress=prepare_sources(path,output/alias,authorization_basis='PI_USER_20261204_EXPLICIT_DEIDENTIFIED_LIVE_PILOT')
            tools=SourceTools(SourceBinding(alias,sources))
            batches=list(tools.batches())
            plan.append({'patient_alias':alias,'selection_basis':reasons[alias],
                'sources':len(sources),'body_characters':sum(len(s.text) for s in sources),
                'discovery_batches':len(batches),'minimum_requests':len(batches)+7,
                'estimated_requests_including_candidate_chunks_and_repairs':[len(batches)+7,40],
                'estimated_reported_tokens_range':[120000,450000],
                'delivery_file_sha256':ingress['delivery_file_sha256'],
                'selection_evidence_file':'selection_source_excerpts.json'})
            prepared.append((alias,sources,ingress))
        document={'classification':'ENGINEERING','authorization':'USER_EXPLICIT_20261204',
            'time_exposure':'RETROSPECTIVE_FULL_COURSE_NOT_AS_OF',
            'cases':plan,'ceilings':{'patients':3,'supplier_requests':GLOBAL_REQUEST_CAP,'reported_tokens':GLOBAL_TOKEN_CAP,
                'per_case_supplier_requests':CASE_REQUEST_CAP,'per_case_reported_tokens':CASE_TOKEN_CAP},
            'budget_policy':'One exclusive executor. Shared case budget and authoritative durable Gateway HTTP ledger. Reserve conservatively before dispatch; unknown usage/outcome stops further sends. No auto expansion.',
            'estimated_provider_cost':'UNKNOWN_NO_VERIFIED_PROVIDER_PRICE_OR_RETURNED_FEE',
            'nat_consensus_source':'MISSING','nccn':'4.2026 source hash verified on every registry load',
            'old_532_rows_and_117_cp_71_transitions_used_as_input':False,
            'physician_tasks_created':0,'formal_research_eligibility':'NOT_GRANTED','strict_replay_release':False}
        save_json(output/'pilot_plan.json',document,immutable=True)
        if not args.execute:
            print(json.dumps(document,ensure_ascii=False,indent=2));return 0
        settings=load_boyu_settings(repo=REPO_ROOT)
        repository=RunRepository(output/'runs.sqlite3',ArtifactRepository(output/'artifacts'))
        adapter=OpenAISDKAdapter(api_key=settings.api_key,
            base_url=settings.chat_completions_url.removesuffix('/chat/completions'),
            thinking=settings.thinking,fresh_client_per_request=True)
        gateway=UnifiedModelGateway(adapter,repository=repository,max_attempts=1)
        outcomes=[]
        try:
            for alias,sources,ingress in prepared:
                if usage_totals(repository,patient_id=alias)['unknown_usage_invocations']:
                    outcomes.append({'patient_alias':alias,'status':'QUARANTINED_EXTERNAL_OUTCOME_UNKNOWN',
                        'reason':'No redispatch for this patient. Its full original token ceiling is reserved globally.'})
                    print(alias,'QUARANTINED_EXTERNAL_OUTCOME_UNKNOWN',flush=True)
                    continue
                case=LiveCase(alias=alias,sources=sources,ingress=ingress,root=REPO_ROOT,
                    out=output/alias,repository=repository,gateway=gateway,model=settings.model,resume=args.resume)
                try:
                    result=case.run()
                    outcomes.append({'patient_alias':alias,'status':'COMPLETED','counts':result['counts']})
                except Exception as exc:
                    # Preserve exact local traceback privately; never put any
                    # credential object or source text into console exceptions.
                    failure={'patient_alias':alias,'status':'BLOCKED','error_type':type(exc).__name__,
                        'error':str(exc),'traceback':traceback.format_exc(),'usage':usage_totals(repository,case.run_id)}
                    save_json(output/alias/'failure.json',failure)
                    if case.result:
                        save_json(output/alias/'partial_result.json',{k:v for k,v in case.result.items() if k!='model_inputs'})
                    case.harness.close();outcomes.append({k:failure[k] for k in ('patient_alias','status','error_type','error')})
                    print(alias,'BLOCKED',type(exc).__name__,str(exc),flush=True)
                    if not usage_totals(repository,patient_id=alias)['unknown_usage_invocations']:
                        break
                finally:
                    save_json(output/'pilot_progress.json',{'cases':outcomes,'global_usage':usage_totals(repository),
                        'budget_envelope':budget_envelope(repository)})
        finally:
            save_json(output/'pilot_usage.json',usage_totals(repository));repository.close()
        return 0 if len(outcomes)==3 and all(r['status']=='COMPLETED' for r in outcomes) else 2


if __name__=='__main__':raise SystemExit(main())
