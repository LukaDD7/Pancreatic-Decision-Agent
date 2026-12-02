from __future__ import annotations

import argparse
from dataclasses import asdict, replace
from pathlib import Path

from pancreatic_agent.sequential.belief_state import BELIEF_STATE_POLICY
from pancreatic_agent.sequential.cognitive_episode import CognitiveEpisodeRunner
from pancreatic_agent.sequential.cognitive_operations import OPERATION_POLICY
from pancreatic_agent.sequential.contracts import canonical_json
from pancreatic_agent.sequential.development import DevelopmentReplaySettings
from pancreatic_agent.sequential.episode_harness import EpisodeHarness
from pancreatic_agent.sequential.historical_evidence import HISTORICAL_PROFILE, HISTORICAL_S0
from pancreatic_agent.sequential.episode_runner import (
    EpisodeRunner,
    episode_schedule,
    model_usage,
)
from pancreatic_agent.sequential.model_gateway import OpenAISDKAdapter
from pancreatic_agent.sequential.persistence import ArtifactRepository, RunRepository
from scripts.cohort_construction.model_api import load_boyu_settings

from .export_research_contract import adapt_frozen_run, load_delivery_case
from .run_development_transition import (
    _execution_provenance,
    _load,
    _safe_error,
    _write_private,
)


def load_case(migration_path, case_id, delivery_root=None):
    report = _load(migration_path)
    inputs = report['input']['cases'][case_id]
    case_dir = (delivery_root / case_id) if delivery_root else Path(inputs['manifest']['path']).parent
    run, _ = load_delivery_case(case_dir, created_at=report['created_at'],
                                code_commit=report['code_commit'], data_origin=report['data_origin'])
    exported = adapt_frozen_run(run, run.get('exact_sources'), report['policy_versions'])
    harness = EpisodeHarness(exported)
    episodes = harness.get_episodes(case_id)
    if len(episodes) != 1:
        raise ValueError('CASE_REQUIRES_EXPLICIT_EPISODE_SELECTION')
    for edge in harness.get_transitions(episodes[0].episode_id):
        frozen = _load(migration_path.parent / case_id / 'transitions' / (edge.transition_id + '.json'))
        if edge.model_dump(mode='json') != frozen:
            raise ValueError('EPISODE_TRANSITION_DIFFERS_FROM_FROZEN_R61')
    return harness, episodes[0].episode_id


def new_adapter(provider):
    return OpenAISDKAdapter(api_key=provider.api_key,
        base_url=provider.chat_completions_url.removesuffix('/chat/completions'),
        thinking=provider.thinking, fresh_client_per_request=True)


def live_settings(provider, run_id, case_id, episode_id, args, provenance, *, condition='EPISODE',
                  system_version='PDAC21-episode-development-S0', max_calls=None):
    return DevelopmentReplaySettings(run_id=run_id, patient_id=case_id, episode_id=episode_id,
        model=provider.model, system_version=system_version, memory_policy_version='PDAC21-continuous-memory-1',
        code_commit=provenance['execution']['git_head'], provider_thinking=provider.thinking,
        provider_fresh_client_per_request=True, max_output_tokens=args.max_output_tokens,
        inter_request_delay_seconds=args.delay, timeout_seconds=args.timeout,
        max_model_requests=max_calls or args.max_calls, execution_provenance=provenance, condition=condition,
        authorization_ref=getattr(args, 'authorization_ref', None),
        decision_comparison=getattr(args, 'decision_counterfactual', None) is not None,
        authorization_expires_at=getattr(args, 'authorization_expires_at', None))


def main(argv=None):
    parser = argparse.ArgumentParser(description='Execute the r61 development longitudinal harness.')
    parser.add_argument('mode', choices=('episode', 'audit'))
    parser.add_argument('--migration', type=Path, required=True)
    parser.add_argument('--delivery-root', type=Path)
    parser.add_argument('--case', action='append', default=[])
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--max-calls', type=int, default=64)
    parser.add_argument('--max-output-tokens', type=int, default=10000)
    parser.add_argument('--delay', type=float, default=1)
    parser.add_argument('--timeout', type=float, default=180)
    parser.add_argument('--authorization-ref', help='Approved clinical development run authorization reference')
    parser.add_argument('--authorization-expires-at', type=float, help='Approval expiry as Unix time')
    parser.add_argument('--preflight', action='store_true')
    parser.add_argument('--resume', type=Path, help='Patient directory of an interrupted episode replay')
    parser.add_argument('--memory-method', choices=('operations', 'operations-history', 'operations-v1', 'snapshot', 'legacy-snapshot'))
    parser.add_argument('--decision-access', choices=('mediated', 'augmented'), default='mediated')
    parser.add_argument('--checkpoint-limit', type=int, help='Replay this many checkpoints from the original first CP')
    parser.add_argument('--decision-counterfactual', type=int, help='Repeat Decision at this 1-based CP with the other source-access condition')
    args = parser.parse_args(argv)
    report = _load(args.migration)
    if args.mode == 'audit':
        from .availability_audit import audit_frozen_availability
        return audit_frozen_availability(args.migration, args.output)
    if args.resume and len(args.case) != 1:
        parser.error('--resume requires exactly one case')
    if not args.case:
        parser.error('episode requires at least one --case')
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    provenance = _execution_provenance(args.migration, report)
    provider = None
    failed = False
    for case_id in args.case:
        root = args.output / case_id
        root.mkdir(mode=0o700)
        runner = None
        repo = None
        try:
            harness, episode_id = load_case(args.migration, case_id, args.delivery_root)
            plan = episode_schedule(harness, case_id, episode_id)
            schedule = plan.executable_steps(args.checkpoint_limit)
            source_manifest = {}
            if args.resume:
                manifest = args.resume / 'episode_receipt.json'
                source_manifest = _load(manifest if manifest.exists() else args.resume / 'preflight.json')
            saved_policy = source_manifest.get('cognitive_memory_policy')
            saved_method = ({BELIEF_STATE_POLICY: 'operations', OPERATION_POLICY: 'operations-v1'}
                            .get(saved_policy, 'legacy-snapshot' if args.resume else 'operations'))
            method = args.memory_method or ('operations-history' if source_manifest.get('historical_retrieval') else saved_method)
            historical = method == 'operations-history'
            if args.resume and method == 'snapshot':
                raise ValueError('RESUME_REQUIRES_OPERATIONS_OR_LEGACY_SNAPSHOT')
            if args.decision_counterfactual is not None and method == 'legacy-snapshot':
                raise ValueError('COUNTERFACTUAL_REQUIRES_OPERATIONS_OR_SNAPSHOT')
            policy = {'operations': BELIEF_STATE_POLICY, 'operations-history': BELIEF_STATE_POLICY, 'operations-v1': OPERATION_POLICY}.get(method)
            run_id = source_manifest.get('run_id') or (
                (args.resume.parent.name if args.resume else args.output.name) + '-' + case_id)
            preflight = {'case_id': case_id, 'episode_id': episode_id, 'run_id': run_id, 'cognitive_memory_policy': policy,
                **({'historical_retrieval': HISTORICAL_PROFILE} if historical else {}), 'schedule': [
                {'cp': cp, 'parent': prior, 'edge': edge.relation_type if edge else None}
                for cp, prior, edge in schedule], 'execution_provenance': provenance,
                'checkpoint_limit': args.checkpoint_limit, 'schedule_status': plan.status,
                'frontier': [asdict(block) for block in plan.frontier]}
            _write_private(root / 'preflight.json', preflight)
            if not schedule:
                failed = True
                print(canonical_json({'case': case_id, 'event': 'PREFLIGHT_BLOCKED', 'checkpoints': 0}), flush=True)
                continue
            if args.decision_counterfactual is not None and not 1 <= args.decision_counterfactual <= len(schedule):
                raise ValueError('COUNTERFACTUAL_INDEX_OUTSIDE_REPLAY_PREFIX')
            print(canonical_json({'case': case_id, 'event': 'PREFLIGHT_PASSED', 'checkpoints': len(schedule)}), flush=True)
            if args.preflight:
                continue
            if provider is None:
                provider = load_boyu_settings()
            ledger = root / 'runs.sqlite3'
            if args.resume:
                from .resume_cognitive_episode import active_resume_ledger
                # Share the original live authorization and budget across continuation directories.
                ledger.symlink_to(active_resume_ledger(args.resume, run_id))
            repo = RunRepository(ledger, ArtifactRepository(root / 'artifacts'))
            if args.resume:
                repo.current_run_authorization(run_id)
            access = args.decision_access.upper()
            settings = live_settings(provider, run_id, case_id, episode_id, args, provenance)

            def progress(value, label=case_id):
                print(canonical_json({'case': label, **value}), flush=True)

            if method == 'legacy-snapshot':
                runner = EpisodeRunner(harness, settings, repo, new_adapter(provider), progress=progress)
            else:
                memory_method = 'OPERATIONS' if policy else 'SNAPSHOT'
                settings = replace(settings, condition=memory_method + '-' + access,
                                   memory_policy_version=policy or settings.memory_policy_version,
                                   system_version=HISTORICAL_S0 if historical else 'PDAC21-belief-state-S0' if method == 'operations' else settings.system_version)
                runner = CognitiveEpisodeRunner(harness, settings, repo, new_adapter(provider),
                    memory_method=memory_method, decision_access=access, progress=progress, historical_retrieval=historical)
            resume = {}
            if args.resume and policy:
                from .resume_cognitive_episode import restore_prefix

                resume = restore_prefix(harness, args.resume, run_id, schedule, repo.artifacts, decision_access=access,
                                        expected_contract=runner.resume_contract() if runner.typed else None)
            elif args.resume:
                from .run_ebu_repair import load_frame
                for cp_id, _, _ in schedule:
                    name = 'EPISODE-STEP-' + run_id + '-' + cp_id
                    if not (args.resume / 'artifacts' / name).exists():
                        break
                    resume[cp_id] = load_frame(harness, args.resume, run_id, cp_id)
            result = runner.execute_episode(resume=resume, resume_from=str(args.resume) if args.resume else None,
                                            checkpoint_limit=args.checkpoint_limit)
            _write_private(root / 'episode_receipt.json', result.receipt)
            if args.decision_counterfactual is not None:
                cp, parent, edge = result.schedule[args.decision_counterfactual - 1]
                compared = runner.decision_counterfactual(result.checkpoints.get(parent), result.checkpoints[cp], edge)
                _write_private(root / 'decision_comparison.json', compared)

            failed |= result.receipt['status'] == 'BLOCKED'
            print(canonical_json({'case': case_id, 'event': 'EPISODE_' + result.receipt['status'],
                                  'resource_use': result.receipt['resource_use']}), flush=True)
        except Exception as exc:  # Boundary retains provider/contract errors privately, including incomplete replay.
            failed = True
            error = _safe_error(exc, provider.api_key if provider else None)
            _write_private(root / 'failure.json', {'case': case_id, 'error': error,
                'resource_use': model_usage(runner._all_calls) if runner else None})
            print(canonical_json({'case': case_id, 'event': 'FAILED', 'error_type': type(exc).__name__}), flush=True)
        finally:
            if repo is not None:
                repo.close()
    return 2 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
