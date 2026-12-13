"""Run one retrospective Episode experiment with --patient, or replay a historical Pilot workflow."""
from __future__ import annotations
import argparse
import asyncio
from contextlib import ExitStack, closing
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from datetime import timedelta
from tempfile import mkdtemp
import traceback

from pancreatic_agent.episode_construction.budget import (
    DEFAULT_DEVELOPMENT_MODEL, DEFAULT_EPISODE_BUDGET, EpisodeBudget, EpisodeExecutionProfile,
    add_development_options, development_overrides, development_transport_options,
)
from pancreatic_agent.episode_construction.live import (
    DEVELOPMENT_SCOPE, DEVELOPMENT_STAGES, PILOT_STOP_STAGES,
    EpisodePilotAuthorization, LiveCase, SourceTools, budget_envelope,
    prepare_sources, save_json, usage_totals,
)
from pancreatic_agent.episode_construction.binding import SourceBinding
from pancreatic_agent.episode_construction.evidence_visibility import NEUTRAL_DECISION_QUESTION, clock_window
from pancreatic_agent.episode_construction.registry import REPO_ROOT
from pancreatic_agent.episode_construction.runtime import digest
from pancreatic_agent.sequential.model_gateway import OpenAISDKAdapter,UnifiedModelGateway
from pancreatic_agent.sequential.persistence import RunRepository,ArtifactRepository
from scripts.cohort_construction.model_api import load_boyu_settings, read_env_file

ALIASES=['SCALE-08','SCALE-07','SCALE-02']
GENERAL_QUESTION = NEUTRAL_DECISION_QUESTION


def observation_scope(sources, alias):
    dates = []
    for source in sources:
        for clock in source.clocks:
            value = clock.get("original_value_as_permitted") or clock.get("parsed_value")
            if window := clock_window(value):
                dates.extend((window.start.date(), window.end.date()))
    if not dates:
        return None
    return {
        "observation_id": f"{alias}-delivery-span",
        "start": (min(dates) - timedelta(days=1)).isoformat(),
        "end": (max(dates) + timedelta(days=1)).isoformat(),
    }


def freeze_general_user_inputs(episode_path, construction_path, output_path, episode_sha256, *, general_question=None):
    from pancreatic_agent.episode_construction.evidence_visibility import POLICY_VERSION
    from scripts.cohort_construction.natural_decision_probe.batch import continuous_inputs, make_scope
    from scripts.cohort_construction.natural_decision_probe.evidence import (
        dialogue_order, historical_restriction, load_episode,
    )
    from scripts.cohort_construction.natural_decision_probe.runner import _check_turns, freeze_turns

    episode_path = Path(episode_path)
    manifest_path = episode_path.parent.parent / "run-manifest.json"
    manifest = json.loads(manifest_path.read_bytes()) if manifest_path.is_file() else {}
    segments = []
    if manifest.get("policy_version") == POLICY_VERSION:
        episode, snapshots, binding = load_episode(
            episode_path, construction_path, expected=episode_sha256, verify_continuity=True,
        )
        groups = []
        current = []
        restart = None
        for snapshot in dialogue_order(snapshots):
            conflict = historical_restriction([*current, snapshot], explicit=True)
            if conflict:
                first, handle, _ = conflict
                groups.append((current, restart))
                restart = {"first_affected_checkpoint": current[first].cp, "source_handle": handle,
                           "basis": "EXPLICIT_RANGE_OR_SOURCE_RESTRICTION"}
                current = []
            current.append(snapshot)
        if current:
            groups.append((current, restart))
        exclusions = {
            cp: row["reason"] for cp, row in episode["checkpoints"].items()
            if row["status"] != "PROVISIONAL_READY"
        }
        binding = {
            **binding, "authorization_basis": DEVELOPMENT_SCOPE, "append_only": True,
            "checkpoint_exclusions": exclusions,
        }
        for group, restart in groups:
            questions = {item.cp: general_question or item.decision_question for item in group}
            scoped_turns = freeze_turns(group, questions=questions)
            scoped_permissions = make_scope("REAL_DEVELOPMENT_REPLAY", binding, scoped_turns)
            _check_turns(scoped_turns, scoped_permissions, sequential=True)
            segments.append({"turns": scoped_turns, "scope": scoped_permissions, "restart": restart})
        turns = [turn for segment in segments for turn in segment["turns"]]
        scope = segments[0]["scope"] if len(segments) == 1 else None
    else:
        turns, scope = continuous_inputs(
            episode_path, construction_path, expected=episode_sha256, general_question=GENERAL_QUESTION,
        )
        _check_turns(turns, scope, sequential=True)

    if not turns:
        raise ValueError("NO_CONSUMABLE_CHECKPOINTS")
    frozen = {
        "classification": "FROZEN_DOWNSTREAM_USER_INPUT_NOT_EXECUTED",
        "decision_model_called": False,
        "episode": str(episode_path),
        "episode_sha256": episode_sha256,
        "turns": turns,
        "scope": scope,
        **({"segments": segments} if len(segments) > 1 else {}),
    }
    save_json(output_path, frozen, immutable=True)
    if digest(json.loads(Path(output_path).read_bytes())) != digest(frozen):
        raise ValueError("FROZEN_USER_INPUTS_READBACK_MISMATCH")
    return turns, scope


def visibility_output_path(construction_archive):
    construction_archive = Path(construction_archive)
    return construction_archive.parent / f"{construction_archive.name}-visibility"


def write_pre_run_freeze(output, case, profile, model):
    from pancreatic_agent.episode_construction.live import CONSTRUCTION_SYSTEM_PROMPT
    from pancreatic_agent.episode_construction.visibility_live import SYSTEM_PROMPT

    commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True,
    ).strip()
    tree = subprocess.check_output(
        ["git", "ls-tree", "-r", "-z", "HEAD"], cwd=REPO_ROOT,
    )
    status = subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=no"],
        cwd=REPO_ROOT, text=True,
    )
    if status:
        raise ValueError("E2E_CODE_WORKTREE_NOT_FROZEN")
    run_config = json.loads((output / "run_configs" / f"{case.config_hash}.json").read_text())
    save_json(output / "pre-run-freeze.json", {
        "execution_commit": commit,
        "git_tree_sha256": hashlib.sha256(tree).hexdigest(),
        "patient_alias": case.alias,
        "model": model,
        "provider_profile": case.gateway.provider_profile,
        "temperature": profile.temperature,
        "delivery_file_sha256": case.ingress["delivery_file_sha256"],
        "source_filter_sha256": case.ingress["source_filter_sha256"],
        "run_config_sha256": digest(run_config),
        "skills": {
            name: {
                "skill_sha256": item["skill_sha256"],
                "prompt_sha256": item["prompt_sha256"],
            }
            for name, item in case.configured_skills.items()
        },
        "construction_system_prompt_sha256": digest(CONSTRUCTION_SYSTEM_PROMPT),
        "visibility_system_prompt_sha256": digest(SYSTEM_PROMPT),
        "visibility_execution": profile.run_config(),
        "decision_model_called": False,
    }, immutable=True)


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


def complete_e2e(output, alias, model, args):
    """Materialize a completed Construction run and freeze the actual Solver User."""
    from pancreatic_agent.episode_construction import visibility_live

    visibility_output = visibility_output_path(output)
    visibility_args = [
        "--archive", str(output), "--output", str(visibility_output),
        "--observation-scope", str(output / "observation-scope.json"),
        "--execute", "--model", model,
    ]
    for flag, value in (
        ("--context-window", args.context_window),
        ("--max-output-tokens", args.max_output_tokens),
        ("--timeout-seconds", args.timeout_seconds),
        ("--http-max-attempts", args.http_max_attempts),
        ("--max-steps-per-turn", args.max_steps_per_turn),
        ("--warn-case-requests", args.case_request_cap),
        ("--warn-case-tokens", args.case_token_cap),
        ("--budget-config", args.budget_config),
    ):
        if value is not None:
            visibility_args.extend((flag, str(value)))
    from pancreatic_agent.episode_construction.episode_materialization import INCOMPLETE_VISIBILITY_REVIEWS

    frozen_input_path = output / "frozen-user-inputs.json"
    episode_path = visibility_run = visibility_status = visibility_cli_failure = freeze_error = None
    expected, missing, local_issues, turns = [], {}, [], []
    candidate_count = segment_count = 0
    model_transport = None
    complete = False
    try:
        if any(p.exists() or p.is_symlink() for p in (visibility_output, frozen_input_path)):
            raise ValueError("E2E_OUTPUT_ALREADY_EXISTS")
        print(alias, "visibility started", flush=True)
        try:
            visibility_status = visibility_live.main(visibility_args)
        except SystemExit as exc:
            visibility_status = exc.code if type(exc.code) is int else 2
            visibility_cli_failure = {"error_type": "SystemExit", "exit_code": visibility_status}
            raise ValueError("VISIBILITY_CLI_DID_NOT_COMPLETE") from None
        visibility_run, = visibility_output.iterdir()
        episode_path = visibility_run / "research" / "episode.json"
        episode_raw = episode_path.read_bytes()
        episode = json.loads(episode_raw)
        manifest = json.loads((visibility_run / "run-manifest.json").read_bytes())
        summary = json.loads((visibility_run / "run-summary.json").read_bytes())["checkpoints"]
        rows = episode["checkpoints"]
        reviews = {cp: row["visibility_review"] for cp, row in rows.items() if row["visibility_review"] is not None}
        if (
            manifest["patient_alias"] != alias or manifest["model"] != model
            or manifest["review_mode"] != "AUTONOMOUS"
            or Path(manifest["archive"]).resolve() != output.resolve()
            or manifest["observation_scope"] != episode["observation_scope"]
            or episode["observation_scope"] != json.loads((output / "observation-scope.json").read_bytes())
            or not summary.keys() <= rows.keys()
            or {cp: row["agent"] for cp, row in summary.items()} != reviews
            or visibility_status != int(any(status in INCOMPLETE_VISIBILITY_REVIEWS for status in reviews.values()))
        ):
            raise ValueError("E2E_VISIBILITY_RECEIPT_MISMATCH")
        pre_run = output / "pre-run-freeze.json"
        if pre_run.is_file():
            frozen_execution = json.loads(pre_run.read_bytes())
            visibility_config = json.loads((visibility_run / "run_config.json").read_bytes())
            planned = frozen_execution["visibility_execution"]
            transport_keys = ("transport_mode", "timeout_seconds", "timeout_policy", "http_max_attempts")
            if (manifest["config_sha256"] != digest(visibility_config)
                    or any(visibility_config[key] != planned[key] for key in transport_keys)
                    or visibility_config["provider_profile"] != frozen_execution["provider_profile"]):
                raise ValueError("E2E_VISIBILITY_TRANSPORT_MISMATCH")
            model_transport = {key: visibility_config[key] for key in transport_keys}

        candidate_count = len(rows)
        expected = [
            cp for cp, row in rows.items()
            if row["construction_status"] == "verified" and row["ordering_interval"] is not None
            and row["status"] in {"PROVISIONAL_READY", "NOT_MATERIALIZED", "TECHNICAL_FAILURE",
                                  "DEPENDENCY_UNAVAILABLE", "HELD"}
        ]
        missing = {cp: rows[cp]["reason"] for cp in expected if cp not in episode["provisional_order"]}
        local_issues = [cp for cp, status in reviews.items() if status == "COMPLETED_WITH_SELECTION_ISSUES"]
        episode_sha = hashlib.sha256(episode_raw).hexdigest()
        # Construction can read the entire retrospective record. Its free-text
        # question is used for Visibility review, outside the released User.
        turns, scope = freeze_general_user_inputs(
            episode_path, output, frozen_input_path, episode_sha, general_question=GENERAL_QUESTION,
        )
        if set(episode["provisional_order"]) != {t["cp"] for t in turns} or not turns:
            raise ValueError("FROZEN_USER_CHECKPOINT_COVERAGE_MISMATCH")
        frozen = json.loads(frozen_input_path.read_bytes())
        segment_count = 1 if scope is not None else len(frozen["segments"])
        complete = True
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        freeze_error = {"error_type": type(exc).__name__, "error": str(exc)}
    status = "INCOMPLETE"
    if complete:
        status = "COMPLETED_WITH_SELECTION_ISSUES" if missing or local_issues else "COMPLETED"
    save_json(output / "e2e-result.json", {
        "status": status,
        "patient_alias": alias,
        "model": model,
        "construction_run": str(output),
        "visibility_run": str(visibility_run) if visibility_run else None,
        "visibility_exit_code": visibility_status,
        "visibility_cli_failure": visibility_cli_failure,
        "episode": str(episode_path) if episode_path and episode_path.is_file() else None,
        "frozen_user_inputs": str(frozen_input_path) if complete else None,
        "frozen_user_turn_count": len(turns) if complete else 0,
        "general_question_applied": complete,
        "frozen_segment_count": segment_count if complete else 0,
        "candidate_checkpoint_count": candidate_count,
        "expected_checkpoint_count": len(expected),
        "expected_checkpoints": expected,
        "missing_checkpoints": missing,
        "local_issue_checkpoints": local_issues,
        "freeze_error": freeze_error,
        **({"model_transport": model_transport} if model_transport is not None else {}),
        "decision_model_called": False,
    }, immutable=True)
    return complete


def run_development(args):
    options = development_overrides(args)
    transport_options = development_transport_options(options)
    settings = load_boyu_settings(repo=REPO_ROOT, default_model=DEFAULT_DEVELOPMENT_MODEL)
    model = args.model or settings.model
    with ExitStack() as stack:
        runner = stack.enter_context(asyncio.Runner())
        adapter = OpenAISDKAdapter(
            api_key=settings.api_key,
            base_url=settings.chat_completions_url.removesuffix("/chat/completions"),
            thinking=settings.thinking,
            **transport_options,
        )
        stack.callback(lambda: runner.run(adapter.aclose()))
        profile = EpisodeExecutionProfile.for_development(adapter, model, **options)
        output_root = args.output.expanduser().resolve()
        output_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        output = Path(mkdtemp(prefix=args.patient + "-", dir=output_root))
        print("Experiment", output, flush=True)
        delivery = args.package.expanduser().resolve() / "annex" / args.patient / "aliased_sources.json"
        alias, sources, ingress = prepare_sources(
            delivery, output, authorization_basis=DEVELOPMENT_SCOPE, expected_alias=args.patient,
        )
        repository = stack.enter_context(closing(
            RunRepository(output / "runs.sqlite3", ArtifactRepository(output / "artifacts"))
        ))
        gateway = UnifiedModelGateway(adapter, repository=repository, max_attempts=profile.http_max_attempts)
        case = None
        try:
            enable_transition = args.enable_transition or "transition" in (args.stop_after, args.rerun_from)
            case = LiveCase(
                alias=alias, sources=sources, ingress=ingress, root=REPO_ROOT, out=output,
                repository=repository, gateway=gateway, model=model, protocol="1.2",
                execution=profile, enable_transition_analysis=enable_transition,
                reuse_from=args.reuse_from, rerun_from=args.rerun_from, runner=runner,
            )
            stack.callback(case.harness.close)
            if args.e2e:
                scope = observation_scope(sources, alias)
                if scope is None:
                    raise ValueError("E2E_OBSERVATION_SCOPE_UNAVAILABLE_FROM_DELIVERED_CLOCKS")
                save_json(output / "observation-scope.json", scope, immutable=True)
                write_pre_run_freeze(output, case, profile, model)
            result = case.run(
                stop_after=args.stop_after,
                semantic_construction=args.semantic_construction or args.e2e,
                frozen_discovery_from=args.frozen_discovery_from,
            )
            if args.e2e:
                complete = complete_e2e(output, alias, model, args)
                receipt = json.loads((output / "e2e-result.json").read_bytes())
                print(alias, receipt["status"], flush=True)
                return 0 if complete else 2
            print(alias, "COMPLETED", result["completed_through"], flush=True)
            return 0
        except (Exception, KeyboardInterrupt) as exc:
            usage = case.usage(include_cost=True) if case else usage_totals(repository, include_cost=True)
            save_json(output / "failure.json", {
                "run_id": case.run_id if case else None, "error_type": type(exc).__name__,
                "error": str(exc), "traceback": traceback.format_exc(), "usage": usage,
            })
            if args.e2e and not (output / "e2e-result.json").exists():
                save_json(output / "e2e-result.json", {
                    "status": "FAILED", "patient_alias": alias, "model": model,
                    "error_type": type(exc).__name__, "error": str(exc),
                    "decision_model_called": False,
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
    parser.add_argument("--profile", choices=("development", "production"),
                        help="Development by default. Production runs the historical Pilot.")
    add_development_options(parser)
    parser.add_argument("--enable-transition", action="store_true", help="Include Transition analysis")
    parser.add_argument("--semantic-construction", action="store_true",
                        help="Build and review decision opportunities directly from Discovery")
    parser.add_argument("--e2e", action="store_true",
                        help="Run Discovery through frozen general-question User inputs autonomously")
    parser.add_argument("--reuse-from", type=Path, help="Read compatible completed stages from this development experiment")
    parser.add_argument("--frozen-discovery-from", type=Path,
                        help="Bind a completed Discovery archive as input to --semantic-construction")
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
    args = parser.parse_args(argv)
    if args.stop_after == "normalization":
        args.stop_after = "domain-projection"
    if args.rerun_from == "normalization":
        args.rerun_from = "domain-projection"
    pilot_options = args.resume or args.pilot_authorization_file or args.selection_file or args.protocol == "1.1"
    # Retain explicitly selected historical commands used before --profile.
    profile = args.profile or ("production" if not args.patient and (pilot_options or args.execute or args.protocol)
                               else "development")
    if profile == "development":
        if not args.patient:
            parser.error("--patient is required for Development")
        if args.resume or args.pilot_authorization_file or args.selection_file or args.protocol == "1.1":
            parser.error("Historical Pilot options cannot be combined with --patient")
        if args.frozen_discovery_from is not None and (
            not (args.semantic_construction or args.e2e) or args.reuse_from or args.rerun_from
            or args.stop_after not in {None, "discovery"}
        ):
            parser.error("--frozen-discovery-from requires --semantic-construction or --e2e with no other reuse")
        if args.e2e and (
            args.stop_after or args.reuse_from or args.rerun_from
            or args.resume or args.selection_file or args.pilot_authorization_file
        ):
            parser.error("--e2e requires a fresh run with no stage reuse or stop points")
        if args.package is None:
            package = os.environ.get("PDAC_EPISODE_PACKAGE") or read_env_file(
                REPO_ROOT / ".env.local"
            ).get("PDAC_EPISODE_PACKAGE")
            if not package:
                parser.error("--package or PDAC_EPISODE_PACKAGE is required")
            args.package = Path(package)
        return run_development(args)
    if args.patient:
        parser.error("Production uses the historical Pilot scope")
    if args.package is None:
        parser.error("--package is required for the historical Pilot")
    if args.stop_after is not None and args.stop_after not in PILOT_STOP_STAGES:
        parser.error("Unsupported historical Pilot stop stage")
    if args.enable_transition or args.semantic_construction or args.e2e or any(value is not None for value in (
        args.model, args.context_window, args.max_output_tokens, args.timeout_seconds,
        args.max_steps_per_turn, args.http_max_attempts, args.case_token_cap, args.case_request_cap,
        args.reuse_from, args.rerun_from, args.frozen_discovery_from,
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
            save_json(output/'pilot_usage.json',usage_totals(repository, include_cost=True));repository.close()
        return 0 if len(outcomes)==len(aliases) and all(r['status']==completion_status for r in outcomes) else 2


if __name__=='__main__':raise SystemExit(main())
