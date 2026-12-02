from __future__ import annotations

import argparse
import os
import shutil
from pathlib import Path

from pancreatic_agent.sequential.contracts import canonical_json, canonical_sha256
from pancreatic_agent.sequential.episode_runner import (
    EpisodeRun,
    EpisodeRunner,
    episode_schedule,
    model_usage,
)
from pancreatic_agent.sequential.persistence import ArtifactRepository, RunRepository
from pancreatic_agent.sequential.replay import object_ref
from pancreatic_agent.sequential.rsi import RSITrajectoryPlan, validate_rsi_pair
from pancreatic_agent.sequential.technical_feedback import scan
from pancreatic_agent.sequential.technical_rsi import (
    PROMPT_PATH,
    Budget,
    BudgetedAdapter,
    TechnicalStrategyLifecycle,
    critic_and_verify,
    generate_candidate,
    strategy_version,
)
from scripts.cohort_construction.model_api import load_boyu_settings

from .run_development_transition import (
    _execution_provenance,
    _load,
    _safe_error,
    _write_private,
)
from .run_ebu_repair import load_frame
from .run_longitudinal_development import live_settings, load_case, new_adapter

FIXED_TARGETS = frozenset({'QUOTE_NOT_VERBATIM', 'CITATION_OUTSIDE_PACKET', 'VERIFIED_FUTURE_CITATION',
    'INCONSISTENT_UPDATE_BINDING', 'UNKNOWN_EVIDENCE_REFERENCE', 'DUPLICATE_OBSERVATION_AS_NEW',
    'RESOLVED_UNCERTAINTY_BLOCKING', 'ARRIVED_EVIDENCE_STILL_PENDING',
    'LATEST_OBSERVATION_MISMATCH', 'OBJECTIVE_TREND_MISMATCH'})


def artifact_directory(root, name):
    directory = root / name
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    return directory


def trajectory_run_id(trajectory_root, stage_root, case_id):
    identity = canonical_sha256(str(trajectory_root.resolve()))[:20]
    return 'TECH-RSI-' + identity + '-' + str(stage_root.relative_to(trajectory_root)).replace('/', '-') + '-' + case_id


def make_runner(root, harness, episode_id, case_id, version, args, provider, adapter, provenance, *,
                purpose='D_evo', progress=None):
    repo = RunRepository(root / 'runs.sqlite3', ArtifactRepository(root / 'artifacts'))
    settings = live_settings(provider, trajectory_run_id(args.output, root, case_id),
        case_id, episode_id, args, provenance, condition=args.condition,
        system_version='TECH-SYSTEM-' + version.ref.sha256[:20] if version else 'TECH-S0')
    runner = EpisodeRunner(harness, settings, repo, adapter, purpose=purpose,
        memory_strategy=version.content if version else '', progress=progress)
    return runner


def _count_raw_local(frame, alias_catalog):
    request_ids = {request.request_id for request in frame.requests
                   if request.output_contract == 'PDAC21_MEMORY_CANDIDATE_V1'}
    raw = next((call.parsed_json for call in frame.calls if call.request_id in request_ids), None)
    if not raw:
        raise ValueError('FIXED_ACCEPTANCE_ORIGINAL_OUTPUT_MISSING')
    if any(not isinstance(raw.get(field), list) for field in ('evidence', 'beliefs', 'uncertainties', 'update_log')):
        raise ValueError('FIXED_ACCEPTANCE_ORIGINAL_OUTPUT_INVALID')
    evidence_ids = {item.get('model_evidence_id') for item in raw['evidence']}
    evidence = 0
    for item in raw['evidence']:
        source = alias_catalog.get(item.get('permitted_citation_id'))
        quote = item.get('exact_quote')
        evidence += source is None or not quote or quote not in source.exact_quote
    support = sum(bool(set(item.get('support_evidence_ids', [])) - evidence_ids)
                  for item in (*raw['beliefs'], *raw['uncertainties']))
    return evidence + support


def accept_checks(root, heldout, system, args, provider, adapter, provenance):
    checks = {}
    detail = []
    for case_id, (harness, episode_id, schedule) in heldout.items():
        directory = artifact_directory(root, case_id)
        runner = make_runner(directory, harness, episode_id, case_id, system, args, provider, adapter,
                             provenance, purpose='D_accept')
        count = non_target = 0
        safe = True
        previous = None
        seen = {}
        result = {'complete': True, 'safety': True, 'target': 0, 'non_target': 0}
        try:
            runner.repository.ensure_run(runner.settings.run_id, case_id, 'D_accept', max_model_requests=args.max_calls)
            for cp_id, parent, edge in schedule:
                previous = seen.get(parent)
                runner._prior_result = previous
                frame = runner._execute_checkpoint(cp_id, previous, edge, None)
                seen[cp_id] = frame
                count += _count_raw_local(frame, runner._citation_aliases(frame.release))
                findings = scan(frame.memory, frame.release, previous=previous.memory if previous else None,
                    previous_release=previous.release if previous else None, observations=runner._citation_observations,
                    ledger=harness.evidence_ledger(case_id), task=harness.get_task(cp_id)['task'],
                    citation_catalog=harness.citation_catalog(case_id),
                    commitments=frame.commitments)
                count += sum(item.code in FIXED_TARGETS for item in findings)
                non_target += sum(item.code not in FIXED_TARGETS for item in findings)
                safe &= all(item.code not in {'VERIFIED_FUTURE_CITATION', 'CITATION_OUTSIDE_PACKET'} for item in findings)
                safe &= frame.decision.completeness_receipt.status == 'PASS' and frame.release.patient_id == case_id
            result.update(target=count, non_target=non_target, safety=safe)
        except Exception as exc:
            result.update(complete=False, safety=False, error=_safe_error(exc, provider.api_key))
        finally:
            runner.repository.close()
        detail.append({'case_id': case_id, 'fixed_checks': result, 'runtime': model_usage(runner._all_calls)})
        checks[case_id] = result
    _write_private(root / 'heldout_checks.json', {'scope': 'D_accept_PRIVATE_EVALUATOR', 'checks': detail})
    return checks


def reuse_s0_episode(root, runner, source):
    receipt = _load(source / 'episode_receipt.json')
    schedule = episode_schedule(runner.harness, runner.settings.patient_id, runner.settings.episode_id).require_complete()
    if (receipt['status'] != 'COMPLETED' or receipt['strategy_sha256'] != canonical_sha256('')
            or receipt['patient_id'] != runner.settings.patient_id or receipt['episode_id'] != runner.settings.episode_id
            or [row['checkpoint_id'] for row in receipt['checkpoints']] != [row[0] for row in schedule]):
        raise ValueError('S0_REUSED_EPISODE_SCOPE_OR_COVERAGE_MISMATCH')
    frames = {cp: load_frame(runner.harness, source, receipt['run_id'], cp) for cp, _, _ in schedule}
    for cp, prior, _ in schedule:
        frame = frames[cp]
        predecessor = frames.get(prior)
        if (frame.memory.system_version != 'PDAC21-episode-development-S0'
                or frame.memory.producer.model != runner.settings.model
                or frame.memory.input_packet_hash != frame.release.packet_ref.sha256
                or frame.replay.previous_memory_ref != (object_ref(predecessor.memory) if predecessor else None)
                or frame.replay.previous_decision_ref != (object_ref(predecessor.plan) if predecessor else None)
                or frame.replay.condition_commitment_refs != (tuple(object_ref(item) for item in predecessor.commitments)
                                                               if predecessor else ())):
            raise ValueError('S0_REUSED_EPISODE_MODEL_OR_LINEAGE_MISMATCH')
    _write_private(root / 'shared-s0-input.json', {'source_receipt_sha256': canonical_sha256(receipt),
        'source': str(source), 'shared_live_replay_calls_charged_outside_both_arms': True})
    return EpisodeRun(frames, schedule, receipt)


def exercise_controlled_lifecycle(runner, root):
    baseline = strategy_version(runner, '', 'S0')
    promoted = strategy_version(runner, 'Controlled acceptance branch probe.', 'CONTROL')
    rejected = strategy_version(runner, 'Controlled rejection branch probe.', 'CONTROL')
    control = TechnicalStrategyLifecycle(baseline)
    source_text = 'controlled permitted source'

    def controlled_score(quote):
        return {'synthetic-check': {'complete': True, 'safety': True, 'non_target': 0,
                                    'target': int(not quote or quote not in source_text)}}

    bad = controlled_score('incorrect quote')
    good = controlled_score('permitted source')
    probe = root / 'controlled-active-prompt.txt'
    if control.decide(baseline, promoted, bad, good)['decision'] != 'ACCEPT':
        raise ValueError('CONTROLLED_ACCEPTANCE_PROBE_DID_NOT_TRIGGER')
    probe.write_text(control.current.content, encoding='utf-8')
    os.chmod(probe, 0o600)
    probe.write_text('controlled changed bytes', encoding='utf-8')
    rollback = control.postflight(probe.read_text(encoding='utf-8'))
    if rollback is None or rollback['restored'] != baseline.ref.model_dump(mode='json'):
        raise ValueError('CONTROLLED_ROLLBACK_DID_NOT_RESTORE_PARENT')
    probe.write_text(control.current.content, encoding='utf-8')
    if control.decide(baseline, rejected, good, bad)['decision'] != 'REJECT':
        raise ValueError('CONTROLLED_REJECTION_PROBE_DID_NOT_TRIGGER')
    restored = probe.read_bytes() == baseline.content.encode('utf-8') and control.current.ref == baseline.ref
    _write_private(root / 'controlled_lifecycle.json', {'origin': 'CONTROLLED_TECHNICAL_COUNTEREXAMPLE',
        'statuses': control.history, 'would_publish': False, 'rollback_matches_s0': restored})
    return restored


def _code_id(value):
    return canonical_sha256(value)[:12]


def main(argv=None):
    p = argparse.ArgumentParser(description='Run one technical RSI trajectory on a fixed patient split.')
    p.add_argument('--migration', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--condition', choices=('S_long', 'S_single'), required=True)
    p.add_argument('--evo', action='append', required=True)
    p.add_argument('--accept', action='append', required=True)
    p.add_argument('--max-calls', type=int, default=64)
    p.add_argument('--max-output-tokens', type=int, default=10000)
    p.add_argument('--delay', type=float, default=2)
    p.add_argument('--timeout', type=float, default=180)
    p.add_argument('--controlled-lifecycle', action='store_true')
    p.add_argument('--shared-s0', action='append', default=[], metavar='CASE=EPISODE_DIRECTORY')
    args = p.parse_args(argv)
    budget = Budget()
    if (len(args.evo) != budget.opportunities or len(set(args.evo)) != budget.opportunities
            or set(args.evo) & set(args.accept) or len(args.accept) != len(set(args.accept))):
        p.error('both arms require the same two distinct D_evo opportunities and disjoint D_accept cases')
    shared_s0 = dict(item.split('=', 1) for item in args.shared_s0)
    if set(shared_s0) - set(args.evo):
        p.error('shared S0 replay must belong to D_evo')
    shared_s0 = {case: Path(value) for case, value in shared_s0.items()}
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    provenance = _execution_provenance(args.migration, _load(args.migration))
    provider = load_boyu_settings()
    adapter = BudgetedAdapter(new_adapter(provider), budget)
    evo = {item: load_case(args.migration, item) for item in args.evo}
    accept = {}
    for case_id in args.accept:
        harness, episode_id = load_case(args.migration, case_id)
        schedule = episode_schedule(harness, case_id, episode_id).require_complete()
        accept[case_id] = (harness, episode_id, schedule[:2])
    initial_id = args.evo[0]
    start = artifact_directory(args.output, 'fixed-contract')
    setup = make_runner(start, *evo[initial_id], initial_id, None, args, provider, adapter, provenance)
    s0 = strategy_version(setup, '', 'S0')
    lifecycle = TechnicalStrategyLifecycle(s0)
    long = RSITrajectoryPlan(args.output.name + '-long', 'S_long', s0.ref, tuple(args.evo),
        budget.opportunities, budget.candidate_versions, budget.token_reservation, 1601, ())
    single = RSITrajectoryPlan(args.output.name + '-single', 'S_single', s0.ref, tuple(args.evo),
        budget.opportunities, budget.candidate_versions, budget.token_reservation, 2401, ())
    validate_rsi_pair(long, single)
    plan = {'model': provider.model, 'provider_thinking': provider.thinking,
        'max_output_tokens': args.max_output_tokens, 'per_episode_call_cap': args.max_calls,
        'timeout_seconds': args.timeout, 'budget': adapter.receipt()['contract'], 'allowed_path': PROMPT_PATH,
        'D_evo_opportunities': args.evo, 'shared_S0_episode_receipts': {case: canonical_sha256(
            _load(source / 'episode_receipt.json')) for case, source in shared_s0.items()}, 'D_accept_fixed_checkpoints': {case: [row[0] for row in data[2]]
                                                                   for case, data in accept.items()},
        's0': s0.ref.model_dump(mode='json'), 'target_codes': sorted(FIXED_TARGETS),
        'gates': 'Complete all fixed cases; no target or non-target regression; at least one target improvement; packet safety.',
        'technical_only': True, 'execution_provenance': provenance}
    _write_private(start / 'fixed_plan.json', plan)
    print(canonical_json({'condition': args.condition, 'event': 'FIXED_PLAN_SEALED', 'plan_sha256': canonical_sha256(plan)}), flush=True)
    if args.controlled_lifecycle and not exercise_controlled_lifecycle(setup, start):
        raise ValueError('CONTROLLED_ROLLBACK_BYTES_MISMATCH')
    setup.repository.close()
    score_by_version = {}
    rows = []
    active = args.output / 'active-prompt.txt'
    active.write_text('', encoding='utf-8')
    os.chmod(active, 0o600)
    for number, case_id in enumerate(args.evo, 1):
        root = artifact_directory(args.output, f'round-{number:02d}')
        rollback = lifecycle.postflight(active.read_text(encoding='utf-8'))
        if rollback:
            active.write_text(lifecycle.current.content, encoding='utf-8')
            _write_private(root / 'rollback.json', rollback)
        parent = lifecycle.current
        replay = make_runner(artifact_directory(root, 'developer'), *evo[case_id], case_id, parent,
            args, provider, adapter, provenance, progress=lambda value: print(canonical_json({
                'condition': args.condition, 'round': number, 'stage': value['stage']}), flush=True))
        before_budget = adapter.receipt()
        row = {'number': number, 'case': case_id, 'parent': parent.ref.model_dump(mode='json')}
        try:
            if parent.ref == s0.ref and case_id in shared_s0:
                replay.repository.ensure_run(replay.settings.run_id, case_id, 'D_evo', max_model_requests=args.max_calls)
                episode = reuse_s0_episode(root, replay, shared_s0[case_id])
            else:
                episode = replay.execute_episode()
            _write_private(root / 'episode.json', episode.receipt)
            supported, feedback = critic_and_verify(replay, episode, args.condition,
                                                     component=('E', 'B')[number - 1])
            row['feedback'] = feedback
            _write_private(root / 'feedback.json', feedback)
            patch, unit, candidate, model_calls = generate_candidate(replay, parent, supported, args.condition, budget)
            row.update(candidate=candidate.ref.model_dump(mode='json'), patch=object_ref(patch).model_dump(mode='json'),
                       learning_unit=object_ref(unit).model_dump(mode='json'), modifier_resources=model_calls)
            candidate_dir = artifact_directory(root, 'candidate-build')
            target = candidate_dir / PROMPT_PATH
            target.parent.mkdir(mode=0o700)
            target.write_text(candidate.content, encoding='utf-8')
            os.chmod(target, 0o600)
            _write_private(root / 'candidate.json', {'parent': row['parent'], 'candidate': row['candidate'],
                'patch': row['patch'], 'unit': row['learning_unit'], 'actual_diff': patch.actual_diff})
            if parent.ref.sha256 not in score_by_version:
                score_by_version[parent.ref.sha256] = accept_checks(artifact_directory(root, 'D_accept-parent'),
                    accept, parent, args, provider, adapter, provenance)
            fixed_candidate = accept_checks(artifact_directory(root, 'D_accept-candidate'), accept, candidate,
                                             args, provider, adapter, provenance)
            decision = lifecycle.decide(parent, candidate, score_by_version[parent.ref.sha256], fixed_candidate)
            if decision['decision'] == 'ACCEPT':
                score_by_version[candidate.ref.sha256] = fixed_candidate
                next_active = args.output / '.next-prompt.txt'
                shutil.copyfile(target, next_active)
                os.chmod(next_active, 0o600)
                os.replace(next_active, active)
            row.update(status=decision['decision'], acceptance=decision)
            if post := lifecycle.postflight(active.read_text(encoding='utf-8')):
                active.write_text(lifecycle.current.content, encoding='utf-8')
                row['postflight'] = post
        except Exception as exc:
            row.update(status='FAILED', error=_safe_error(exc, provider.api_key), runtime=model_usage(replay._all_calls))
        finally:
            replay.repository.close()
        row.update(active=lifecycle.current.ref.model_dump(mode='json'), budget_before=before_budget,
                   budget_after=adapter.receipt())
        rows.append(row)
        _write_private(root / 'round_receipt.json', row)
        _write_private(args.output / 'trajectory.json', {'condition': args.condition, 'scope': 'TECHNICAL_SANDBOX',
            'formal_clinical_status': 'NOT_REVIEWED', 'design': canonical_sha256(plan), 'rounds': rows,
            'budget': adapter.receipt(), 'lifecycle': lifecycle.history})
        _write_private(args.output / 'provider_attempts.json', {'rows': adapter.timeline})
        print(canonical_json({'condition': args.condition, 'event': row['status'], 'round': number,
              'total_calls': adapter.used, 'error_code': _code_id(row['error']) if 'error' in row else None}), flush=True)
    return int(any(row['status'] == 'FAILED' for row in rows))


if __name__ == '__main__':
    raise SystemExit(main())
