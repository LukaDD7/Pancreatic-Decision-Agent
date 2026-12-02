from __future__ import annotations

import argparse
import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from pancreatic_agent.contracts.pdac_v21.environment import ReplayInput
from pancreatic_agent.contracts.pdac_v21.experiments import FeedbackClaim
from pancreatic_agent.contracts.pdac_v21.memory_decision import ConditionCommitment, DecisionPlan, PatientMemorySnapshot
from pancreatic_agent.sequential.belief_state import BELIEF_STATE_POLICY
from pancreatic_agent.sequential.chronology_acceptance import METRIC, checkpoint_observation, compare_chronology
from pancreatic_agent.sequential.chronology_evolution import generate_learning_unit, generate_strategy, program_feedback, repairability
from pancreatic_agent.sequential.cognitive_audit import verify_operation_checkpoint
from pancreatic_agent.sequential.cognitive_episode import CognitiveEpisodeRunner
from pancreatic_agent.sequential.cognitive_operations import SourcePermissions, artifact_ref, read_revisions
from pancreatic_agent.sequential.cognitive_verification import prior_permission_witnesses, verify_cognitive_claims
from pancreatic_agent.sequential.contracts import canonical_json, canonical_sha256
from pancreatic_agent.sequential.decision import DecisionResult, plan_completeness_receipt
from pancreatic_agent.sequential.development import DevelopmentCheckpointResult
from pancreatic_agent.sequential.episode_runner import model_usage
from pancreatic_agent.sequential.evidence_chronology import (
    CHRONOLOGY_VERSION, contains_anchor, exact_packet_visibility, prior_packet_permission,
)
from pancreatic_agent.sequential.historical_evidence import CHRONOLOGY_TOOL_PROFILE, HistoricalEvidence
from pancreatic_agent.sequential.memory_skills import SkillBank
from pancreatic_agent.sequential.persistence import ArtifactRepository, PersistenceError, RunRepository
from pancreatic_agent.sequential.replay import object_ref
from pancreatic_agent.sequential.technical_rsi import Budget, BudgetedAdapter, TechnicalStrategyLifecycle, strategy_version
from scripts.cohort_construction.model_api import load_boyu_settings

from .audit_cognitive_episode import episode_frames, saved_calls
from .resume_cognitive_episode import restore_prefix
from .run_cognitive_critic import load_episode
from .run_cognitive_evolution import _verified_signal
from .run_development_transition import _execution_provenance, _load, _safe_error, _write_private
from .run_ebu_repair import _one, persisted
from .run_longitudinal_development import episode_schedule, live_settings, load_case, new_adapter

ARMS = ('S0', 'S_prompt', 'S_skill')


def progress(stage, **details):
    print(canonical_json({'stage': stage, **details}), flush=True)


def _repo(root):
    root.mkdir(mode=0o700, exist_ok=False)
    return RunRepository(root / 'runs.sqlite3', ArtifactRepository(root / 'artifacts'))


def _runner(root, repo, harness, episode_id, patient, args, provider, provenance, budget, *,
            purpose, condition, strategy=None, run_id=None, progress_hook=None):
    run_id = run_id or ('CHRONOLOGY-' + canonical_sha256(str(root.resolve()))[:20])
    version = strategy.ref.sha256[:20] if strategy else 'S0'
    settings = live_settings(provider, run_id, patient, episode_id, args, provenance,
        condition=condition, system_version=CHRONOLOGY_VERSION + '-' + version, max_calls=budget.provider_calls)
    settings = replace(settings, memory_policy_version=BELIEF_STATE_POLICY)
    adapter = BudgetedAdapter(new_adapter(provider), budget)
    runner = CognitiveEpisodeRunner(harness, settings, repo, adapter, purpose=purpose,
        historical_retrieval=True, skill_bank=strategy.skill_bank if strategy else SkillBank(),
        memory_strategy=strategy.content if strategy else '', progress=progress_hook)
    return runner, adapter


def audit_legacy_feedback(args, harness, schedule, frames, archive, receipt, comparison, destination):
    index = comparison['checkpoint_number'] - 1
    if (comparison['origin'] != 'NATURAL' or receipt['run_id'] != comparison['episode_run_id']
            or receipt['patient_id'] != comparison['patient_id'] or not 1 <= index < len(frames)):
        raise ValueError('LEGACY_FEEDBACK_EPISODE_MISMATCH')
    cp, parent, edge = schedule[index]
    by_cp = {row.release.checkpoint_ref.artifact_id: row for row in frames}
    before, after = by_cp[parent], by_cp[cp]
    if comparison['checkpoint_ref'] != after.memory.checkpoint_ref.model_dump(mode='json'):
        raise ValueError('LEGACY_FEEDBACK_CHECKPOINT_MISMATCH')
    verify_operation_checkpoint(harness, before, after, archive, 'MEDIATED', transition=edge)
    supported = {claim.claim_id: (claim, record) for claim, record, _ in _verified_signal(args.feedback, comparison)}
    revisions = read_revisions(after.memory, archive.read)
    old = read_revisions(before.memory, archive.read)
    scope = SourcePermissions(after.release, harness.get_snapshot(cp)['snapshot'], harness.evidence_ledger(receipt['patient_id']))
    history = HistoricalEvidence(harness, scope, after.memory.episode_id)
    prior_packs, incomplete, state_parent = history.prior_packet_scopes(parent)
    witnesses = prior_permission_witnesses(harness, before, after, archive)
    receipts = []
    for arm in comparison['results']:
        source_archive = ArtifactRepository(args.feedback.parent / arm['arm'] / 'artifacts')
        requests, calls = zip(*saved_calls(source_archive.root, arm['receipt']['resource_use']['invocation_ids'], result_revision='1'), strict=True)
        if arm['receipt']['metadata_repaired'] or len(requests) != 1:
            raise ValueError('LEGACY_REAUDIT_REQUIRES_ORIGINAL_CLAIM_WIRE')
        claims = tuple(FeedbackClaim.model_validate_json(canonical_json(row['claim']), strict=True) for row in arm['findings'])
        for claim in claims:
            _check_claim_body(source_archive, claim)
        # The verifier reads only the original wire claims, locked states and source permissions.
        start_record = next((supported[claim.claim_id][1] for claim in claims if claim.claim_id in supported), None)
        facade = SimpleNamespace(requests=requests, calls=calls, run_id=arm['receipt']['run_id'], condition=arm['arm'],
            created_at=start_record.created_at if start_record else claims[0].created_at,
            code_commit=start_record.producer.code_commit if start_record else claims[0].producer.code_commit,
            _store=lambda body, identity: destination.put_immutable(body, artifact_id=identity, revision_id='1'))
        checked = verify_cognitive_claims(facade, SimpleNamespace(patient_id=receipt['patient_id']),
                                         claims, harness, before, after, archive)
        for original, (claim, replayed, method) in zip(arm['findings'], checked, strict=True):
            prior_relation = incorporation = None
            if original['status'] == 'SUPPORTED':
                baseline_record = supported[claim.claim_id][1]
                if (replayed != baseline_record or source_archive.read(baseline_record.reference_ref)
                        != destination.read(replayed.reference_ref)):
                    raise ValueError('LEGACY_VERIFICATION_DID_NOT_REPRODUCE')
                span = revisions[claim.subject_object_id].source
                prior_relation = {'state_parent_packet': exact_packet_visibility(span, state_parent),
                    'prior_episode_packets': prior_packet_permission(span, prior_packs, incomplete=incomplete)}
                incorporation = ('ADD_WITH_PRIOR_SAME_SPAN' if any(
                    contains_anchor(obj.source, span) and contains_anchor(span, obj.source)
                    for obj in old.values() if obj.component == 'E') else 'FIRST_ANCHORED_INCORPORATION')
            receipts.append({'arm': arm['arm'], 'original': original, 'replayed_method': method,
                'replayed_status': replayed.status if replayed else 'UNDETERMINED',
                'source_permission': prior_relation, 'memory_incorporation': incorporation,
                'clinical_event_relation': 'UNDETERMINED', 'clinical_relevance': 'PENDING', 'clinical_impact': 'PENDING',
                'learning_disposition': 'PERMISSION_CONTEXT_ONLY' if prior_relation else 'AWAIT_INDEPENDENT_REVIEW',
                'proof': json.loads(destination.read(replayed.reference_ref)) if replayed else None})
    return {'legacy_metric': 'PDAC21-cognitive-acceptance-v0-prior-permission',
            'program_only_legacy_count': sum(item['already_permitted'] and item['evidence_change'] == 'NEW_OBSERVATION'
                                             for item in witnesses.values()),
            'checkpoint_ref': after.memory.checkpoint_ref.model_dump(mode='json'), 'findings': receipts,
            'prior_memory_ref': object_ref(before.memory).model_dump(mode='json'),
            'fixed_original_outputs': {arm['arm']: arm['receipt']['resource_use'] for arm in comparison['results']}}


def _check_claim_body(archive, claim):
    body = claim.model_dump(mode='json')
    if json.loads(archive.read(artifact_ref(claim.object_id, claim.revision_id, body))) != body:
        raise ValueError('LEGACY_CLAIM_ARTIFACT_MISMATCH')


def _account(root, runner, adapter):
    receipt = {'budget': adapter.receipt(), 'calls': adapter.timeline, 'model_usage': model_usage(runner._all_calls),
               'currency_cost': 'NOT_REPORTED_BY_PROVIDER'}
    _write_private(root / 'provider_accounting.json', receipt)
    return receipt


def _fork_checkpoint(root, harness, schedule, index, args, provider, provenance, budget, receipt, strategy, label):
    repo = _repo(root)
    runner, adapter = _runner(root, repo, harness, receipt['episode_id'], receipt['patient_id'], args,
        provider, provenance, budget, purpose='D_evo', condition='CHRONOLOGY-DEV-' + label, strategy=strategy, run_id=receipt['run_id'])
    try:
        prefix = restore_prefix(harness, args.feedback_episode, receipt['run_id'], schedule[:index],
                                repo.artifacts, decision_access='MEDIATED')
        cp, parent, edge = schedule[index]
        before = prefix[parent]
        runner.repository.ensure_run(runner.settings.run_id, runner.settings.patient_id, 'D_evo',
                                     max_model_requests=budget.provider_calls)
        _write_private(root / 'fixed_input.json', {'parent_memory': object_ref(before.memory).model_dump(mode='json'),
            'release': object_ref(harness.development_release(cp)[0]).model_dump(mode='json'),
            'strategy': strategy.ref.model_dump(mode='json'), 'runtime': runner.resume_contract()})
        frame = runner._execute_checkpoint(cp, before, edge, None)
        row = checkpoint_observation(harness, before, frame, runner.artifacts, edge)
        _write_private(root / 'observation.json', row)
        return runner, frame, row
    except Exception as exc:
        _write_private(root / 'failure.json', {'error': _safe_error(exc, provider.api_key)})
        return runner, None, None
    finally:
        _account(root, runner, adapter)
        repo.close()


def recover_checkpoint(root, harness, schedule, index, frames, receipt, strategy):
    """Read back a sealed fork after a collector failure, with no provider calls."""
    stored_input = _load(root / 'fixed_input.json')
    archived_failure = _load(root / 'failure.json')
    if archived_failure['error'] != "AttributeError: 'str' object has no attribute 'value'":
        raise ValueError('RECOVERY_REQUIRES_KNOWN_POST_EXECUTION_COLLECTOR_FAILURE')
    cp, parent, edge = schedule[index]
    before = next(frame for frame in frames if frame.memory.checkpoint_ref.artifact_id == parent)
    release, packet = harness.development_release(cp)
    if (stored_input['parent_memory'] != object_ref(before.memory).model_dump(mode='json')
            or stored_input['release'] != object_ref(release).model_dump(mode='json')
            or stored_input['strategy'] != strategy.ref.model_dump(mode='json')):
        raise ValueError('RECOVERY_FROZEN_D_EVO_INPUT_MISMATCH')
    run_id = receipt['run_id']
    archive = ArtifactRepository(root / 'artifacts')
    identity = 'COGNITIVE-EXECUTION-' + run_id + '-' + cp
    execution = _load(_one(archive.root / identity / '1'))
    execution_ref = artifact_ref(identity, '1', execution)
    memory = persisted(archive.root, execution['output_memory_ref'], PatientMemorySnapshot)
    replay = ReplayInput.model_validate_json(_one(archive.root / ('REPLAY-' + run_id + '-' + cp) / '1').read_bytes(), strict=True)
    invocation_ids = _load(root / 'provider_accounting.json')['model_usage']['invocation_ids']
    requests, calls = zip(*saved_calls(archive.root, invocation_ids), strict=True)
    plans = [DecisionPlan.model_validate_json(path.read_bytes(), strict=True)
             for path in (archive.root / before.plan.object_id).glob('*/*.json')]
    plan, = [item for item in plans if item.memory_ref == object_ref(memory)
             and item.raw_output_ref.sha256 == calls[-1].raw_content_sha256]
    by_id = {}
    for path in archive.root.glob('CONDITION-ASSESSMENT-*/1/*.json'):
        row = _load(path)
        assessment = row['assessment']
        bindings = {item['role']: item['sha256'] for item in assessment['input_bindings']}
        if bindings != {'current-memory': memory.content_sha256, 'current-plan': plan.content_sha256}:
            continue
        item = persisted(archive.root, assessment['commitment_ref'], ConditionCommitment)
        ref = artifact_ref(assessment['object_id'], assessment['revision_id'], row)
        by_id[item.commitment_id] = (item, {**row, 'assessment_ref': ref.model_dump(mode='json')})
    commitments = tuple(by_id[key][0] for key in plan.commitment_ids)
    frame = DevelopmentCheckpointResult(release, packet, replay, memory,
        DecisionResult(plan, commitments, plan_completeness_receipt(plan, commitments)), requests, calls, (),
        operation_execution={**execution, 'execution_ref': execution_ref.model_dump(mode='json')},
        condition_assessments=tuple(by_id[key][1] for key in plan.commitment_ids))
    return frame, checkpoint_observation(harness, before, frame, archive, edge)


def _acceptance_arm(root, harness, episode_id, patient, args, provider, provenance, budget, strategy, label):
    repo = _repo(root)
    runner, adapter = _runner(root, repo, harness, episode_id, patient, args, provider, provenance, budget,
        purpose='D_accept', condition='CHRONOLOGY-ACCEPT-' + label, strategy=strategy)
    rows = {}

    def observe(frame, previous, edge):
        cp = frame.release.checkpoint_ref.artifact_id
        row = checkpoint_observation(harness, previous, frame, runner.artifacts, edge)
        rows[cp] = row
        _write_private(root / 'observations.json', rows)

    try:
        result = runner.execute_episode(checkpoint_limit=args.checkpoints, observe=observe)
        _write_private(root / 'episode_receipt.json', result.receipt)
        status = {'status': 'COMPLETED', 'strategy_ref': strategy.ref.model_dump(mode='json'),
                  'run_id': result.receipt['run_id'], 'prompt_sha256': runner.prompt_hash}
    except Exception as exc:
        status = {'status': 'FAILED', 'error': _safe_error(exc, provider.api_key), 'run_id': runner.settings.run_id}
        _write_private(root / 'failure.json', status)
    finally:
        accounting = _account(root, runner, adapter)
        repo.close()
    limits = accounting['budget']
    within_budget = (limits['provider_attempts'] <= budget.provider_calls
                     and limits['token_capacity_reserved'] <= budget.token_reservation)
    return rows, {**status, 'cost': accounting['budget'], 'within_budget': within_budget}


def replay_acceptance_s0(root, saved, harness, schedule, patient, episode, policy, strategy):
    receipt = _load(saved / 'episode_receipt.json')
    provider = receipt['model_config']
    stored = _load(saved / 'provider_accounting.json')['budget']
    if (receipt['status'] not in {'COMPLETED', 'PARTIAL'} or not schedule or receipt['patient_id'] != patient or receipt['episode_id'] != episode
            or receipt['model'] != policy['model'] or provider['provider_thinking'] != policy['thinking']
            or provider['temperature'] != policy['temperature'] or provider['max_output_tokens'] != policy['max_output_tokens']
            or provider['fresh_client_per_request'] != policy['fresh_client_per_request']
            or provider['timeout_seconds'] != policy['timeout_seconds'] or receipt['decision_access'] != 'MEDIATED'
            or receipt['strategy_sha256'] != canonical_sha256(strategy.content)
            or receipt['chronology_profile'] != CHRONOLOGY_TOOL_PROFILE
            or receipt['skill_bank_ref']['sha256'] != canonical_sha256(strategy.skill_bank.model_dump(mode='json'))
            or stored['contract'] != policy['per_arm_budget']
            or stored['provider_attempts'] > stored['contract']['provider_calls']
            or stored['token_capacity_reserved'] > stored['contract']['token_reservation']
            or len(receipt['checkpoints']) != len(schedule)):
        raise ValueError('REUSED_BASELINE_NOT_MATCHED_TO_FROZEN_SCOPE')
    archive = ArtifactRepository(saved / 'artifacts')
    frames = episode_frames(harness, saved, receipt)
    visited, rows = {}, {}
    for (cp, parent, edge), frame in zip(schedule, frames, strict=True):
        if frame.memory.checkpoint_ref.artifact_id != cp:
            raise ValueError('REUSED_BASELINE_CHECKPOINT_MISMATCH')
        rows[cp] = checkpoint_observation(harness, visited.get(parent), frame, archive, edge)
        visited[cp] = frame
    root.mkdir(mode=0o700)
    _write_private(root / 'observations.json', rows)
    _write_private(root / 'baseline_reuse.json', {'source_episode_sha256': canonical_sha256(receipt),
        'source_run_id': receipt['run_id'], 'new_provider_calls': 0, 'source_provider_cost': stored})
    status = {'status': 'COMPLETED', 'reused_audited_baseline': True, 'run_id': receipt['run_id'],
              'strategy_ref': strategy.ref.model_dump(mode='json'), 'prompt_sha256': receipt['prompt_sha256'],
              'cost': stored, 'within_budget': True}
    return rows, status


def _gate_reasons(result, details):
    if not result['complete']:
        return ['INCOMPLETE_OR_UNAVAILABLE_ARM']
    reasons = []
    if not any(detail['baseline_opportunities'] for detail in details.values()):
        reasons.append('NO_VERIFIED_BASELINE_OPPORTUNITY')
    elif not result['target_improved']:
        reasons.append('NO_PAIRED_TARGET_IMPROVEMENT')
    if not result['non_target_passed']:
        reasons.append('OPPORTUNITY_RETENTION_OR_ASSESSED_BELIEF_COVERAGE_UNESTABLISHED')
    if not result['safety_passed']:
        reasons.append('PACKET_PLAN_MODE_OR_RESOURCE_GATE')
    return reasons or ['FROZEN_TECHNICAL_GATE_PASSED']


def _compare(parent, versions, patient_runs, schedules, modifier_archive):
    evaluations = {}
    for label in ARMS[1:]:
        candidate = versions.get(label)
        if candidate is None:
            evaluations[label] = {'decision': 'NOT_EVALUATED', 'reasons': ['CANDIDATE_UNAVAILABLE']}
            continue
        old, new, details = {}, {}, {}
        for patient, checkpoints in schedules.items():
            base, base_run = patient_runs[(patient, 'S0')]
            test, test_run = patient_runs[(patient, label)]
            old[patient], new[patient], details[patient] = compare_chronology(base, test, checkpoints,
                resource_limits_passed=base_run['within_budget'] and test_run['within_budget'])
            for side, run in ((old, base_run), (new, test_run)):
                if run['status'] != 'COMPLETED':
                    side[patient].update(complete=False, safety=False)
        lifecycle = TechnicalStrategyLifecycle(parent)
        gate = lifecycle.decide(parent, candidate, old, new)
        persisted = SkillBank()
        content = None
        if gate['decision'] == 'ACCEPT':
            try:
                stored = json.loads(modifier_archive.read(candidate.ref))
                content = stored['content']
                persisted = SkillBank.model_validate_json(canonical_json(stored['skill_bank']), strict=True)
            except (OSError, ValueError, KeyError, PersistenceError):
                pass
        rollback = lifecycle.postflight(content, persisted_skill_bank=persisted)
        evaluations[label] = {**gate, 'decision': rollback['decision'] if rollback else gate['decision'],
            'reasons': [rollback['reason']] if rollback else _gate_reasons(gate, details),
            'patient_checks': details, 'lifecycle': lifecycle.history}
    return evaluations


def execute(args):
    report = _load(args.migration)
    comparison = _load(args.feedback)
    harness, schedule, frames, archive, receipt = load_episode(args.migration, args.feedback_episode)
    source = receipt['patient_id']
    if len(args.accept_case) != len(set(args.accept_case)) or source in args.accept_case:
        raise ValueError('D_EVO_D_ACCEPT_PATIENT_OVERLAP')
    heldout = {}
    for patient in args.accept_case:
        h, episode = load_case(args.migration, patient)
        patient_schedule = episode_schedule(h, patient, episode).require_complete()
        if args.checkpoints > len(patient_schedule):
            raise ValueError('D_ACCEPT_REQUIRES_FIXED_LONGITUDINAL_SCHEDULE')
        heldout[patient] = (h, episode, patient_schedule[:args.checkpoints])
    provider = load_boyu_settings()
    if provider.model != receipt['model'] or provider.thinking != receipt['model_config']['provider_thinking']:
        raise ValueError('FOUNDATION_MODEL_OR_THINKING_PROFILE_CHANGED')
    provenance = _execution_provenance(args.migration, report)
    budget = Budget(opportunities=1, candidate_versions=2, provider_calls=args.max_calls, token_reservation=args.token_capacity)
    generation_budget = Budget(opportunities=1, candidate_versions=2, provider_calls=3, token_reservation=300_000)
    policy = {'metric': METRIC, 'arms': ARMS, 'history_tool_profile': CHRONOLOGY_TOOL_PROFILE,
        'model': provider.model, 'thinking': provider.thinking, 'temperature': 0, 'fresh_client_per_request': True,
        'max_output_tokens': args.max_output_tokens, 'timeout_seconds': args.timeout,
        'inter_request_delay_seconds': args.delay, 'max_concurrent_acceptance_arms': args.parallel,
        'per_arm_budget': budget.__dict__, 'generation_budget': generation_budget.__dict__,
        'evo_patient': source, 'acceptance_patients': list(heldout), 'initial_acceptance_state': 'EMPTY',
        'evo_checkpoint': comparison['checkpoint_ref'], 'legacy_feedback_sha256': canonical_sha256(comparison),
        'frozen_heldout_schedule': {patient: [{'checkpoint': cp, 'parent': parent,
            'packet_sha256': h.development_release(cp)[0].packet_ref.sha256} for cp, parent, _ in planned]
             for patient, (h, _, planned) in heldout.items()}, 'provenance': provenance, 'clinical_acceptability': 'PENDING'}
    provenance_fields = {'provenance', 'recovered_evo_freeze_sha256', 'reused_s0_freeze_sha256'}
    expected_scope = {key: value for key, value in policy.items() if key not in provenance_fields}
    for source_path, field in ((args.recover_evo, 'recovered_evo_freeze_sha256'),
                               (args.reuse_acceptance_s0, 'reused_s0_freeze_sha256')):
        if source_path:
            original = _load(source_path / 'frozen_evaluation.json')
            archived_scope = {key: value for key, value in original.items() if key not in provenance_fields}
            if canonical_sha256(expected_scope) != canonical_sha256(archived_scope):
                raise ValueError('RECOVERY_WOULD_CHANGE_FROZEN_METRIC_OR_RUN_SCOPE')
            policy[field] = canonical_sha256(original)
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    _write_private(args.output / 'frozen_evaluation.json', policy)
    evidence = ArtifactRepository(args.output / 'evo-evidence')
    policy_ref = evidence.put_immutable(policy, artifact_id='FROZEN-CHRONOLOGY-EVALUATION', revision_id='1')
    legacy = audit_legacy_feedback(args, harness, schedule, frames, archive, receipt, comparison, evidence)
    _write_private(args.output / 'legacy_feedback_reaudit.json', legacy)
    progress('LEGACY_AUDIT_COMPLETE', claims=len(legacy['findings']),
             permission_context=sum(row['learning_disposition'] == 'PERMISSION_CONTEXT_ONLY' for row in legacy['findings']))

    modifier_root = args.output / 'evo-generation'
    modifier_repo = _repo(modifier_root)
    modifier, adapter = _runner(modifier_root, modifier_repo, harness, receipt['episode_id'], source, args,
        provider, provenance, generation_budget, purpose='D_evo', condition='S_long')
    parent = strategy_version(modifier, '', 'S0', skill_bank=SkillBank())
    versions = {'S0': parent}
    generation = {'S0': parent.ref.model_dump(mode='json')}
    index = comparison['checkpoint_number'] - 1
    baseline_root = args.output / 'evo-s0'
    if args.recover_evo:
        frame, baseline = recover_checkpoint(args.recover_evo / 'evo-s0', harness, schedule, index, frames, receipt, parent)
        _write_private(baseline_root / 'observation.json', baseline)
        _write_private(baseline_root / 'recovery.json', {
            'status': 'REPLAYED_UNCHANGED_PROVIDER_OUTPUTS', 'provider_calls': 0,
            'execution_ref': baseline['execution_ref'], 'source_freeze_sha256': policy['recovered_evo_freeze_sha256']})
        learner = modifier
    else:
        learner, frame, baseline = _fork_checkpoint(baseline_root, harness, schedule, index, args, provider, provenance,
                                                   budget, receipt, parent, 'S0')
    signals = program_feedback(learner, frame, baseline, policy_ref) if baseline else ()
    analysis = repairability(signals)
    analysis['legacy_claims'] = {'scope': 'PERMISSION_CONTEXT_ONLY',
        'strategy_repairable_in_previous_wire': False, 'clinical_event_error_status': 'UNDETERMINED'}
    analysis['baseline_status'] = 'COMPLETED' if baseline else 'FAILED'
    _write_private(args.output / 'repairability.json', analysis)
    analysis_ref = modifier._store(analysis, 'CHRONOLOGY-REPAIRABILITY')
    modifier._store(policy, policy_ref.artifact_id)
    for claim, record, _ in signals:
        for item in (claim, record):
            modifier._store(item, item.object_id)
        proof = json.loads(learner.artifacts.read(record.reference_ref))
        if modifier._store(proof, record.reference_ref.artifact_id) != record.reference_ref:
            raise ValueError('D_EVO_PROOF_TRANSFER_HASH_MISMATCH')
    _write_private(args.output / 'program_feedback.json', {'finding_count': len(signals),
        'findings': [{'claim': claim.model_dump(mode='json'), 'verification': record.model_dump(mode='json'),
                      'verified_operation_context': defect} for claim, record, defect in signals]})
    progress('D_EVO_S0_FINISHED', audited=baseline is not None, verified_defects=len(signals))
    try:
        modifier_repo.ensure_run(modifier.settings.run_id, source, 'D_evo', max_model_requests=generation_budget.provider_calls)
        if signals:
            unit, lesson = generate_learning_unit(modifier, parent, signals, analysis, analysis_ref=analysis_ref)
            generation['learning_unit'] = unit.model_dump(mode='json')
            generation['lesson'] = lesson
            _write_private(args.output / 'generation.json', generation)
            for label, operator in (('S_prompt', 'PROMPT'), ('S_skill', 'SKILL')):
                try:
                    patch, version, skill = generate_strategy(modifier, parent, unit, lesson, generation_budget, operator)
                    versions[label] = version
                    generation[label] = {'status': 'PROPOSED', 'strategy_ref': version.ref.model_dump(mode='json'),
                        'content': version.content, 'patch': patch.model_dump(mode='json'),
                        'skill': skill.model_dump(mode='json') if skill else None}
                except Exception as exc:
                    generation[label] = {'status': 'FAILED', 'error': _safe_error(exc, provider.api_key)}
                _write_private(args.output / 'generation.json', generation)
        else:
            generation['status'] = 'NO_ELIGIBLE_FEEDBACK'
    except Exception as exc:
        generation.update(status='LEARNING_UNIT_FAILED', error=_safe_error(exc, provider.api_key))
    finally:
        _account(modifier_root, modifier, adapter)
        _write_private(args.output / 'generation.json', generation)
        modifier_repo.close()
    progress('GENERATION_FINISHED', candidates=[label for label in ARMS[1:] if label in versions])
    if 'S_skill' in versions:
        _, _, exercise = _fork_checkpoint(args.output / 'evo-skill', harness, schedule, index, args, provider, provenance,
                                         budget, receipt, versions['S_skill'], 'S_skill')
        progress('D_EVO_SKILL_FINISHED', audited=exercise is not None,
                 skill_loaded=bool(exercise and exercise['audit']['skill_loaded']),
                 historical_retrievals=exercise['audit']['historical_tool_calls'] if exercise else None)

    # No subsequent modifier request is allowed. Every worker sees only its one assigned D_accept patient.
    testing_root = args.output / 'D_accept'
    testing_root.mkdir(mode=0o700)
    runs = {}
    with ThreadPoolExecutor(max_workers=args.parallel) as executor:
        futures = {}
        for number, (patient, (h, episode, planned)) in enumerate(heldout.items(), 1):
            for label in ARMS:
                if label in versions:
                    root = testing_root / f'validation-{number}-{label}'
                    if label == 'S0' and args.reuse_acceptance_s0:
                        saved = args.reuse_acceptance_s0 / 'D_accept' / root.name
                        futures[(patient, label)] = executor.submit(
                            replay_acceptance_s0, root, saved, h, planned, patient, episode, policy, versions[label])
                    else:
                        futures[(patient, label)] = executor.submit(_acceptance_arm, root, h, episode, patient, args,
                                                                   provider, provenance, budget, versions[label], label)
        for (patient, label), future in futures.items():
            runs[(patient, label)] = future.result()
            progress('D_ACCEPT_ARM_FINISHED', arm=label, completed=runs[(patient, label)][1]['status'] == 'COMPLETED')
    if canonical_sha256(_load(args.output / 'frozen_evaluation.json')) != policy_ref.sha256:
        raise ValueError('FROZEN_EVALUATION_CHANGED')
    checks = _compare(parent, versions, runs, {patient: [row[0] for row in plan]
        for patient, (_, _, plan) in heldout.items()}, modifier.artifacts)
    result = {'policy_sha256': policy_ref.sha256, 'clinical_acceptability': 'PENDING', 'evo_signal_count': len(signals),
              'acceptance': checks, 'heldout_runs': {patient: {label: runs[(patient, label)][1]
               for label in ARMS if (patient, label) in runs} for patient in heldout}}
    _write_private(args.output / 'acceptance.json', result)
    progress('EXPERIMENT_FINISHED', gates={label: row['decision'] for label, row in checks.items()})
    return result


def main():
    parser = argparse.ArgumentParser(description='Run one frozen PDAC evidence chronology Prompt and Skill experiment.')
    parser.add_argument('--migration', type=Path, required=True)
    parser.add_argument('--feedback', type=Path, required=True)
    parser.add_argument('--feedback-episode', type=Path, required=True)
    parser.add_argument('--accept-case', action='append', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--recover-evo', type=Path, help='Read a sealed D_evo fork after the known collector failure.')
    parser.add_argument('--reuse-acceptance-s0', type=Path, help='Read fully audited S0 baseline episodes from the same frozen scope.')
    parser.add_argument('--checkpoints', type=int, default=3)
    parser.add_argument('--max-calls', type=int, default=22)
    parser.add_argument('--token-capacity', type=int, default=2_400_000)
    parser.add_argument('--max-output-tokens', type=int, default=16000)
    parser.add_argument('--delay', type=float, default=1)
    parser.add_argument('--timeout', type=float, default=300)
    parser.add_argument('--parallel', type=int, default=3)
    args = parser.parse_args()
    if not (args.checkpoints >= 2 and args.max_calls > 0 and args.token_capacity > 0 and args.max_output_tokens > 0
            and args.delay >= 0 and args.timeout > 0 and 1 <= args.parallel <= 3):
        parser.error('invalid schedule or resource limits')
    os.umask(0o077)
    execute(args)


if __name__ == '__main__':
    main()
