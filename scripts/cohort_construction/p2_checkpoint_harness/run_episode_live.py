"""Run one retrospective Episode experiment with --patient, or replay a historical Pilot workflow."""
from __future__ import annotations
import argparse
import asyncio
from contextlib import ExitStack, closing
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
from tempfile import mkdtemp
import traceback

from pancreatic_agent.episode_construction.budget import DEFAULT_EPISODE_BUDGET, EpisodeBudget
from pancreatic_agent.episode_construction.live import (
    DEVELOPMENT_SCOPE, DEVELOPMENT_STAGES, PILOT_STOP_STAGES,
    EpisodePilotAuthorization, LiveCase, SourceTools, budget_envelope,
    prepare_sources, save_json, usage_totals,
)
from pancreatic_agent.episode_construction.binding import SourceBinding
from pancreatic_agent.episode_construction.registry import REPO_ROOT
from pancreatic_agent.sequential.model_gateway import OpenAISDKAdapter,UnifiedModelGateway
from pancreatic_agent.sequential.persistence import RunRepository,ArtifactRepository
from scripts.cohort_construction.model_api import load_boyu_settings, read_env_file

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


def run_development(args):
    budget_options = json.loads(args.budget_config.read_text()) if args.budget_config else {}
    for field, value in (
        ("case_request_cap", args.max_requests),
        ("case_token_cap", args.max_total_tokens),
        ("effective_request_tokens", args.context_window),
        ("max_output_tokens", args.max_output_tokens),
    ):
        if value is not None:
            budget_options[field] = value
    budget = EpisodeBudget.for_development(**budget_options)
    settings = load_boyu_settings(repo=REPO_ROOT)
    model = args.model or settings.model
    output_root = args.output.expanduser().resolve()
    output_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    output = Path(mkdtemp(prefix=args.patient + "-", dir=output_root))
    print("Experiment", output, flush=True)

    delivery = args.package.expanduser().resolve() / "annex" / args.patient / "aliased_sources.json"
    alias, sources, ingress = prepare_sources(
        delivery, output, authorization_basis=DEVELOPMENT_SCOPE, expected_alias=args.patient,
    )
    with ExitStack() as stack:
        runner = stack.enter_context(asyncio.Runner())
        repository = stack.enter_context(closing(
            RunRepository(output / "runs.sqlite3", ArtifactRepository(output / "artifacts"))
        ))
        adapter = OpenAISDKAdapter(
            api_key=settings.api_key,
            base_url=settings.chat_completions_url.removesuffix("/chat/completions"),
            thinking=settings.thinking,
        )
        stack.callback(lambda: runner.run(adapter.aclose()))
        gateway = UnifiedModelGateway(adapter, repository=repository, max_attempts=4)
        case = None
        try:
            enable_transition = args.enable_transition or "transition" in (args.stop_after, args.rerun_from)
            case = LiveCase(
                alias=alias, sources=sources, ingress=ingress, root=REPO_ROOT, out=output,
                repository=repository, gateway=gateway, model=model, protocol="1.2",
                development=True, budget=budget, enable_transition_analysis=enable_transition,
                reuse_from=args.reuse_from, rerun_from=args.rerun_from,
                timeout_seconds=args.timeout_seconds or 240.0,
                max_steps_per_turn=args.max_steps_per_turn, runner=runner,
            )
            stack.callback(case.harness.close)
            result = case.run(stop_after=args.stop_after)
            print(alias, "COMPLETED", result["completed_through"], flush=True)
            return 0
        except (Exception, KeyboardInterrupt) as exc:
            usage = case.usage() if case else usage_totals(repository)
            save_json(output / "failure.json", {
                "run_id": case.run_id if case else None, "error_type": type(exc).__name__,
                "error": str(exc), "traceback": traceback.format_exc(), "usage": usage,
            })
            if case and case.result:
                save_json(output / "partial_result.json", {
                    key: value for key, value in case.result.items() if key != "model_inputs"
                })
            print(alias, type(exc).__name__, "See", output / "failure.json", flush=True)
            return 130 if isinstance(exc, KeyboardInterrupt) else 2


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--patient", choices=[f"SCALE-{n:02d}" for n in range(1, 11)],
                        help="Patient alias for a new single-case development experiment")
    parser.add_argument("--package", type=Path,
                        help="Aliased delivery root (or PDAC_EPISODE_PACKAGE in the environment or .env.local)")
    parser.add_argument("--output", type=Path, required=True,
                        help="In development, a fresh experiment directory is created here")
    parser.add_argument("--model", help="Use this model on the configured Boyu route")
    parser.add_argument("--context-window", type=int, help="Context window of the selected model in tokens")
    parser.add_argument("--max-output-tokens", type=int, help="Maximum generated tokens per request")
    parser.add_argument("--timeout-seconds", type=float, help="HTTP timeout per attempt (default: 240)")
    parser.add_argument("--max-steps-per-turn", type=int,
                        help="Optional development tool-step cap per Agent turn (default: 12)")
    parser.add_argument("--max-total-tokens", type=int, help="Optional cumulative token cap for this experiment")
    parser.add_argument("--max-requests", type=int, help="Optional HTTP attempt cap for this experiment")
    parser.add_argument("--enable-transition", action="store_true", help="Include Transition analysis")
    parser.add_argument("--reuse-from", type=Path, help="Read compatible completed stages from this development experiment")
    stages = (*DEVELOPMENT_STAGES, "normalization")
    parser.add_argument("--rerun-from", choices=stages, help="Run this stage and all following stages afresh")
    parser.add_argument("--stop-after", choices=stages, help="Finish after this stage")
    parser.add_argument('--selection-file',type=Path,
        help='Private JSON with cases: patient_alias and original-source selection_basis; required for a new plan')
    parser.add_argument('--execute',action='store_true', help='Execute a historical Pilot plan')
    parser.add_argument('--resume',action='store_true', help='Resume the historical Pilot ledger')
    parser.add_argument('--protocol',choices=['1.1','1.2'],help='Historical Pilot protocol (default: 1.1)')
    parser.add_argument('--pilot-authorization-file',type=Path,
        help='Private v1.2 run authorization for selected delivery hashes and the existing pilot ledger')
    parser.add_argument('--budget-config',type=Path,
        help='Optional JSON EpisodeBudget overrides, including Discovery and candidate batch sizes')
    args = parser.parse_args(argv)
    if args.stop_after == "normalization":
        args.stop_after = "domain-projection"
    if args.rerun_from == "normalization":
        args.rerun_from = "domain-projection"
    if args.patient:
        if args.resume or args.pilot_authorization_file or args.selection_file or args.protocol == "1.1":
            parser.error("Historical Pilot options cannot be combined with --patient")
        if args.package is None:
            package = os.environ.get("PDAC_EPISODE_PACKAGE") or read_env_file(
                REPO_ROOT / ".env.local"
            ).get("PDAC_EPISODE_PACKAGE")
            if not package:
                parser.error("--package or PDAC_EPISODE_PACKAGE is required")
            args.package = Path(package)
        if args.timeout_seconds is not None and (
            not math.isfinite(args.timeout_seconds) or args.timeout_seconds <= 0
        ):
            parser.error("--timeout-seconds must be positive and finite")
        if args.max_steps_per_turn is not None and args.max_steps_per_turn < 1:
            parser.error("--max-steps-per-turn must be positive")
        return run_development(args)
    if args.package is None:
        parser.error("--package is required for the historical Pilot")
    if args.stop_after is not None and args.stop_after not in PILOT_STOP_STAGES:
        parser.error("Unsupported historical Pilot stop stage")
    if args.enable_transition or any(value is not None for value in (
        args.model, args.context_window, args.max_output_tokens, args.timeout_seconds,
        args.max_steps_per_turn, args.max_total_tokens, args.max_requests, args.reuse_from, args.rerun_from,
    )):
        parser.error("Development options require --patient")
    return run_pilot(args)


def run_pilot(args):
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
                    protocol=args.protocol or '1.1',budget=budget,pilot_authorization=authorization)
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
