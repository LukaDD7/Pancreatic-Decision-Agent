from __future__ import annotations

import argparse
import json
import os
from dataclasses import replace
from pathlib import Path

from pancreatic_agent.contracts.pdac_v21.experiments import FeedbackClaim, VerificationRecord
from pancreatic_agent.sequential.belief_state import BELIEF_STATE_POLICY
from pancreatic_agent.sequential.cognitive_acceptance import ACCEPTANCE_POLICY, acceptance_observations, compare_acceptance
from pancreatic_agent.sequential.cognitive_commitments import binding_ref
from pancreatic_agent.sequential.cognitive_episode import CognitiveEpisodeRunner
from pancreatic_agent.sequential.cognitive_operations import artifact_ref
from pancreatic_agent.sequential.cognitive_verification import POLICY as FACT_POLICY, PROFILE
from pancreatic_agent.sequential.contracts import canonical_json, canonical_sha256
from pancreatic_agent.sequential.critic import require_supported_verification
from pancreatic_agent.sequential.episode_runner import model_usage
from pancreatic_agent.sequential.historical_evidence import HISTORICAL_PROFILE, HISTORICAL_S0
from pancreatic_agent.sequential.persistence import ArtifactRepository, PersistenceError, RunRepository
from pancreatic_agent.sequential.replay import object_ref
from pancreatic_agent.sequential.technical_feedback import Finding
from pancreatic_agent.sequential.technical_rsi import Budget, BudgetedAdapter, TechnicalStrategyLifecycle, generate_candidate, strategy_version
from scripts.cohort_construction.model_api import load_boyu_settings

from .run_cognitive_critic import load_episode
from .run_development_transition import _execution_provenance, _load, _safe_error, _write_private
from .run_longitudinal_development import episode_schedule, live_settings, load_case, new_adapter


def _verified_signal(comparison_path, comparison):
    if comparison['status'] != 'COMPLETED':
        raise ValueError('EVOLUTION_REQUIRES_COMPLETED_CRITIC_COMPARISON')
    verifier = artifact_ref(FACT_POLICY, '1', PROFILE)
    signals = []
    for arm in comparison['results']:
        archive = ArtifactRepository(comparison_path.parent / arm['arm'] / 'artifacts')
        for row in arm['findings']:
            if row['status'] != 'SUPPORTED' or row['claim']['defect_type'] != 'SOURCE_ALREADY_PERMITTED':
                continue
            claim = FeedbackClaim.model_validate_json(canonical_json(row['claim']), strict=True)
            record = VerificationRecord.model_validate_json(canonical_json(row['verification']), strict=True)
            require_supported_verification(claim, record, permitted_verifier_refs=(verifier,), require_blinded_verifier=True)
            for item in (claim, record):
                body = item.model_dump(mode='json')
                if json.loads(archive.read(artifact_ref(item.object_id, item.revision_id, body))) != body:
                    raise ValueError('LEARNING_ARCHIVE_BINDING_MISMATCH')
            proof = json.loads(archive.read(record.reference_ref))
            if (claim.condition != 'F2' or record.reason != 'PRIOR_EXACT_SOURCE_SPAN_PERMISSION'
                    or proof['subject'] != claim.subject_object_id or not proof['witness']['already_permitted']
                    or proof['witness']['evidence_change'] != 'NEW_OBSERVATION'):
                raise ValueError('LEARNING_SIGNAL_OUTSIDE_FIXED_TARGET')
            signals.append((claim, record, Finding(claim.defect_type, claim.subject_object_id, claim.field_path,
                       record.reason, longitudinal=True)))
    if not signals:
        raise ValueError('NO_INDEPENDENTLY_VERIFIED_LEARNING_SIGNAL')
    return tuple(signals)


def _runner(root, harness, episode_id, case_id, args, provider, adapter, provenance, *, purpose, condition, strategy='', version='S0'):
    root.mkdir(mode=0o700, exist_ok=False)
    repo = RunRepository(root / 'runs.sqlite3', ArtifactRepository(root / 'artifacts'))
    run_id = 'COGNITIVE-EVOLUTION-' + canonical_sha256(str(root.resolve()))[:20]
    historical = getattr(args, 'historical_retrieval', False)
    system_version = HISTORICAL_S0 + '-' + version if historical else 'PDAC21-belief-state-' + version
    settings = live_settings(provider, run_id, case_id, episode_id, args, provenance, condition=condition,
                             system_version=system_version)
    settings = replace(settings, memory_policy_version=BELIEF_STATE_POLICY)
    return CognitiveEpisodeRunner(harness, settings, repo, adapter, purpose=purpose, memory_strategy=strategy,
                                  historical_retrieval=historical)


def _acceptance_arm(root, harness, episode_id, case_id, args, provider, adapter, provenance, version, condition):
    runner = _runner(root, harness, episode_id, case_id, args, provider, adapter, provenance,
                     purpose='D_accept', condition=condition, strategy=version.content, version=version.ref.sha256[:20])
    try:
        episode = runner.execute_episode(checkpoint_limit=args.heldout_checkpoints)
        _write_private(root / 'episode_receipt.json', episode.receipt)
        rows = acceptance_observations(harness, episode, runner.artifacts)
        _write_private(root / 'observations.json', rows)
        result = {'status': 'COMPLETED', 'strategy_ref': version.ref.model_dump(mode='json'),
                  'prompt_sha256': runner.prompt_hash, 'episode_receipt': episode.receipt}
        return rows, result
    except Exception as exc:  # A failing arm stays rejected and its evidence remains in the archive.
        result = {'status': 'FAILED', 'error': _safe_error(exc, provider.api_key), 'resources': model_usage(runner._all_calls)}
        _write_private(root / 'failure.json', result)
        return {}, result
    finally:
        runner.repository.close()


def execute(args):
    comparison = _load(args.feedback)
    signals = _verified_signal(args.feedback, comparison)
    source_harness, _, frames, _, source_receipt = load_episode(args.migration, args.feedback_episode)
    source_id = source_receipt['patient_id']
    if (source_id == args.heldout_case or comparison['episode_run_id'] != source_receipt['run_id']
            or any(claim.patient_id != source_id for claim, _, _ in signals)):
        raise ValueError('EVOLUTION_SOURCE_AND_HELDOUT_PATIENT_SCOPE_MISMATCH')
    heldout, episode_id = load_case(args.migration, args.heldout_case)
    schedule = episode_schedule(heldout, args.heldout_case, episode_id).require_complete()
    if not 2 <= args.heldout_checkpoints <= len(schedule) or heldout.evidence_ledger(args.heldout_case).patient_id == source_id:
        raise ValueError('HELDOUT_SCHEDULE_MUST_BE_DISJOINT_AND_LONGITUDINAL')
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    provider = load_boyu_settings()
    provenance = _execution_provenance(args.migration, _load(args.migration))
    budget = Budget(opportunities=1, candidate_versions=1, provider_calls=2 + 2 * args.max_calls, token_reservation=4_000_000)
    adapter = BudgetedAdapter(new_adapter(provider), budget)
    policy = {**ACCEPTANCE_POLICY, 'heldout_schedule': [{'cp': cp, 'parent': parent} for cp, parent, _ in schedule[:args.heldout_checkpoints]],
              'heldout_packet_sha256': [heldout.development_release(cp)[0].packet_ref.sha256 for cp, _, _ in schedule[:args.heldout_checkpoints]],
              'learning_scope': 'S_long_TECHNICAL_D_evo', 'heldout_scope': 'D_accept_PRIVATE_EVALUATOR',
              'same_settings': {'model': provider.model, 'thinking': provider.thinking, 'delay': args.delay,
                                'timeout': args.timeout, 'max_output_tokens': args.max_output_tokens, 'max_calls': args.max_calls,
                                **({'historical_retrieval': HISTORICAL_PROFILE} if getattr(args, 'historical_retrieval', False) else {})},
              'provenance': provenance, 'feedback_comparison_sha256': canonical_sha256(comparison)}
    _write_private(args.output / 'fixed_acceptance.json', policy)
    modifier = _runner(args.output / 'modifier', source_harness, frames[0].memory.episode_id, source_id, args, provider,
                       adapter, provenance, purpose='D_evo', condition='S_long')
    try:
        modifier.repository.ensure_run(modifier.settings.run_id, source_id, 'D_evo', max_model_requests=2)
        parent = strategy_version(modifier, '', 'S0')
        patch, unit, candidate, usage = generate_candidate(modifier, parent, signals, 'S_long', budget, cognitive=True)
        details = json.loads(modifier.artifacts.read(binding_ref(unit.input_bindings[0])))
        _write_private(args.output / 'strategy_trace.json', {'S0': {'fragment': parent.content, 'memory_prompt': modifier.operation_prompt,
            'decision_prompt': modifier.decision_prompt, 'ref': parent.ref.model_dump(mode='json')},
            'origin': comparison['origin'], 'feedback': [{'claim_ref': object_ref(claim).model_dump(mode='json'),
            'verification_ref': object_ref(record).model_dump(mode='json')} for claim, record, _ in signals],
            'learning_unit': unit.model_dump(mode='json'), 'learning_details': details, 'patch': patch.model_dump(mode='json'),
            'candidate': {'fragment': candidate.content, 'ref': candidate.ref.model_dump(mode='json')}, 'modifier_resources': usage})
    except Exception as exc:
        _write_private(args.output / 'failure.json', {'error': _safe_error(exc, provider.api_key), 'resources': model_usage(modifier._all_calls)})
        raise
    finally:
        modifier.repository.close()
        _write_private(args.output / 'provider_accounting.json', {'budget': adapter.receipt(), 'calls': adapter.timeline})
    baseline, baseline_run = _acceptance_arm(args.output / 'heldout-s0', heldout, episode_id, args.heldout_case, args,
                                            provider, adapter, provenance, parent, 'COGNITIVE-ACCEPT-S0')
    tested, candidate_run = _acceptance_arm(args.output / 'heldout-candidate', heldout, episode_id, args.heldout_case, args,
                                           provider, adapter, provenance, candidate, 'COGNITIVE-ACCEPT-CANDIDATE')
    old, new, side_effects = compare_acceptance(baseline, tested)
    lifecycle = TechnicalStrategyLifecycle(parent)
    acceptance = lifecycle.decide(parent, candidate, {args.heldout_case: old}, {args.heldout_case: new})
    if acceptance['decision'] == 'ACCEPT':
        try:
            persisted_candidate = json.loads(modifier.artifacts.read(candidate.ref))['content']
        except (OSError, ValueError, KeyError, PersistenceError):
            persisted_candidate = None
        rollback = lifecycle.postflight(persisted_candidate)
    else:
        rollback = None
    active = lifecycle.current
    active_ref = active.ref.model_dump(mode='json')
    _write_private(args.output / 'active_strategy.json', {'ref': active_ref, 'fragment': active.content})
    receipt = {'status': rollback['decision'] if rollback else acceptance['decision'],
               'acceptance': acceptance, 'active_strategy': active_ref,
               'policy_sha256': canonical_sha256(policy), 'origin': comparison['origin'], 'parent': old, 'candidate': new,
               'side_effects': side_effects, 'heldout_s0': baseline_run, 'heldout_candidate': candidate_run,
               'lifecycle': lifecycle.history, 'budget': adapter.receipt(), 'clinical_acceptability': 'PENDING'}
    _write_private(args.output / 'provider_accounting.json', {'budget': adapter.receipt(), 'calls': adapter.timeline})
    _write_private(args.output / 'evolution_receipt.json', receipt)
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description='Run one bounded technical Evolution round with paired held-out acceptance.')
    parser.add_argument('--migration', type=Path, required=True)
    parser.add_argument('--feedback', type=Path, required=True)
    parser.add_argument('--feedback-episode', type=Path, required=True)
    parser.add_argument('--heldout-case', required=True)
    parser.add_argument('--heldout-checkpoints', type=int, default=3)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--max-calls', type=int, default=20)
    parser.add_argument('--max-output-tokens', type=int, default=16000)
    parser.add_argument('--delay', type=float, default=1)
    parser.add_argument('--timeout', type=float, default=300)
    parser.add_argument('--historical-retrieval', action='store_true', help='Use the same historical tool profile for parent and candidate.')
    args = parser.parse_args(argv)
    os.umask(0o077)
    print(execute(args)['status'])
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
