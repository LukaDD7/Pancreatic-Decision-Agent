"""Plan or run an authorized retrospective Episode pilot.

The sole provider path is the project's model_api settings and Unified Gateway.
"""
from __future__ import annotations
import argparse
import fcntl
import hashlib
import json
from pathlib import Path
import traceback
import re

from pancreatic_agent.episode_construction.budget import DEFAULT_EPISODE_BUDGET, EpisodeBudget
from pancreatic_agent.episode_construction.live import (
    PILOT_STOP_STAGES, EpisodePilotAuthorization, LiveCase, SourceTools, budget_envelope,
    prepare_sources, save_json, usage_totals,
)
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


def finalization_plan(path, ledger_root):
    if path is None:
        raise ValueError("EP12_PILOT_RUN_AUTHORIZATION_REQUIRED")
    ledger = ledger_root / "runs.sqlite3"
    if not ledger.is_file() or not (ledger_root / "pilot_plan.json").is_file():
        raise ValueError("EP12_ORIGINAL_PILOT_LEDGER_REQUIRED")
    document = json.loads(path.read_text())
    if Path(document["ledger_path"]).resolve() != ledger.resolve():
        raise ValueError("EP12_PILOT_LEDGER_MISMATCH")
    cases = document["cases"]
    aliases = [case["patient_alias"] for case in cases]
    digests = {case["patient_alias"]: case["delivery_file_sha256"] for case in cases}
    if (
        not 1 <= len(aliases) <= 3 or len(digests) != len(aliases)
        or any(not re.fullmatch(r"SCALE-(?:0[1-9]|10)", alias) for alias in aliases)
        or any(not re.fullmatch(r"[a-f0-9]{64}", value) for value in digests.values())
        or any(not case["selection_basis"].strip() for case in cases)
    ):
        raise ValueError("EP12_INVALID_AUTHORIZED_PILOT_CASES")
    authorization = EpisodePilotAuthorization(
        authorized_by=document["authorized_by"], expires_at=float(document["expires_at"]),
        ledger_path=ledger, delivery_sha256_by_alias=digests,
        budget_sha256=document.get("budget_sha256"),
    )
    return aliases, {case["patient_alias"]: case["selection_basis"] for case in cases}, authorization


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--package',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--selection-file',type=Path,
        help='Private JSON with cases: patient_alias and original-source selection_basis; required for a new plan')
    parser.add_argument('--execute',action='store_true')
    parser.add_argument('--resume',action='store_true')
    parser.add_argument('--stop-after', choices=PILOT_STOP_STAGES,
        help='Persist the specified stage result and pause before the next stage. Resume with the same authorization and budget.')
    parser.add_argument('--protocol',choices=['1.1','1.2'],default='1.1')
    parser.add_argument('--pilot-authorization-file',type=Path,
        help='Private v1.2 run authorization for selected delivery hashes and the existing pilot ledger')
    parser.add_argument('--budget-config',type=Path,
        help='Optional JSON EpisodeBudget fields, including verified provider route and model for expanded context')
    args=parser.parse_args(argv)
    ledger_root=args.output.resolve()
    budget=EpisodeBudget(**json.loads(args.budget_config.read_text())) if args.budget_config else DEFAULT_EPISODE_BUDGET
    authorization=None
    if args.protocol == '1.2':
        aliases,reasons,authorization=finalization_plan(args.pilot_authorization_file,ledger_root)
        authorization_sha=hashlib.sha256(args.pilot_authorization_file.read_bytes()).hexdigest()
        output=ledger_root/'episode-v12-finalization'/authorization_sha
    else:
        aliases=ALIASES
        output=ledger_root
    output.mkdir(parents=True,exist_ok=True)
    with (ledger_root/'pilot.lock').open('a+') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if not authorization:
            reasons=selection_basis(output,args.selection_file)
        prepared=[];plan=[]
        for alias in aliases:
            path=args.package/'annex'/alias/'aliased_sources.json'
            if authorization and hashlib.sha256(path.read_bytes()).hexdigest()!=authorization.delivery_sha256_by_alias[alias]:
                raise ValueError("EP12_PILOT_DELIVERY_HASH_MISMATCH")
            basis=authorization.authorized_by if authorization else 'PI_USER_20261204_EXPLICIT_DEIDENTIFIED_LIVE_PILOT'
            _,sources,ingress=prepare_sources(path,output/alias,authorization_basis=basis)
            tools=SourceTools(SourceBinding(alias,sources),limits=budget)
            batches=list(tools.batches())
            planned_requests=len(batches)+(6 if authorization else 7)
            plan.append({'patient_alias':alias,'selection_basis':reasons[alias],
                'sources':len(sources),'body_characters':sum(len(s.text) for s in sources),
                'discovery_batches':len(batches),'minimum_requests':planned_requests,
                'estimated_requests_including_candidate_chunks_and_repairs':[planned_requests,budget.case_request_cap],
                'estimated_reported_tokens_range':[120000,450000],
                'delivery_file_sha256':ingress['delivery_file_sha256'],
                'selection_evidence_file':'selection_source_excerpts.json'})
            prepared.append((alias,sources,ingress))
        document={'classification':'ENGINEERING','authorization':authorization.authorized_by if authorization else 'USER_EXPLICIT_20261204',
            'time_exposure':'RETROSPECTIVE_FULL_COURSE_NOT_AS_OF',
            'cases':plan,'ceilings':{'patients':len(aliases),'supplier_requests':budget.global_request_cap,'reported_tokens':budget.global_token_cap,
                'per_case_supplier_requests':budget.case_request_cap,'per_case_reported_tokens':budget.case_token_cap},
            'budget_policy':'One exclusive executor. Shared case budget and authoritative durable Gateway HTTP ledger. Reserve conservatively before dispatch; unknown usage/outcome stops further sends. No auto expansion.',
            'estimated_provider_cost':'UNKNOWN_NO_VERIFIED_PROVIDER_PRICE_OR_RETURNED_FEE',
            'nat_consensus_source':'MISSING','nccn':'4.2026 source hash verified on every registry load',
            'old_532_rows_and_117_cp_71_transitions_used_as_input':False,
            'physician_tasks_created':0,'formal_research_eligibility':'NOT_GRANTED','strict_replay_release':False}
        save_json(output/'pilot_plan.json',document,immutable=True)
        if not args.execute:
            print(json.dumps(document,ensure_ascii=False,indent=2));return 0
        settings=load_boyu_settings(repo=REPO_ROOT)
        repository=RunRepository(ledger_root/'runs.sqlite3',ArtifactRepository(ledger_root/'artifacts'))
        adapter=OpenAISDKAdapter(api_key=settings.api_key,
            base_url=settings.chat_completions_url.removesuffix('/chat/completions'),
            thinking=settings.thinking,fresh_client_per_request=True)
        gateway=UnifiedModelGateway(adapter,repository=repository,max_attempts=1)
        outcomes=[]
        completion_status = "COMPLETED"
        if args.stop_after:
            completion_status += "_THROUGH_" + args.stop_after.upper().replace("-", "_")
        try:
            for alias,sources,ingress in prepared:
                if usage_totals(repository,patient_id=alias)['unknown_usage_invocations']:
                    outcomes.append({'patient_alias':alias,'status':'QUARANTINED_EXTERNAL_OUTCOME_UNKNOWN',
                        'reason':'No redispatch for this patient. Its full original token ceiling is reserved globally.'})
                    print(alias,'QUARANTINED_EXTERNAL_OUTCOME_UNKNOWN',flush=True)
                    continue
                case=LiveCase(alias=alias,sources=sources,ingress=ingress,root=REPO_ROOT,
                    out=output/alias,repository=repository,gateway=gateway,model=settings.model,resume=args.resume,
                    protocol=args.protocol,budget=budget,pilot_authorization=authorization)
                try:
                    result=case.run(stop_after=args.stop_after)
                    outcomes.append({'patient_alias':alias,'status':completion_status,'counts':result['counts']})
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
        return 0 if len(outcomes)==len(aliases) and all(r['status']==completion_status for r in outcomes) else 2


if __name__=='__main__':raise SystemExit(main())
