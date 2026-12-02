from __future__ import annotations

import argparse
import os
from dataclasses import replace
from pathlib import Path

from pancreatic_agent.contracts.pdac_v21.common import DataOrigin
from pancreatic_agent.sequential.cognitive_audit import verify_operation_checkpoint
from pancreatic_agent.sequential.cognitive_verification import prior_permission_witnesses, verify_cognitive_claims
from pancreatic_agent.sequential.critic_execution import DevelopmentCriticRunner, prepare_critic_case
from pancreatic_agent.sequential.episode_runner import model_usage
from pancreatic_agent.sequential.persistence import ArtifactRepository, RunRepository, utc_now
from pancreatic_agent.sequential.replay import object_ref
from scripts.cohort_construction.model_api import load_boyu_settings

from .audit_cognitive_episode import episode_frames
from .run_development_transition import _execution_provenance, _load, _safe_error, _write_private
from .run_longitudinal_development import episode_schedule, load_case, new_adapter


def load_episode(migration, source):
    receipt = _load(source / 'episode_receipt.json')
    harness, episode_id = load_case(migration, receipt['patient_id'])
    schedule = episode_schedule(harness, receipt['patient_id'], episode_id).require_complete()
    frames = episode_frames(harness, source, receipt)
    if any(frame.replay.checkpoint_ref.artifact_id != row[0] for frame, row in zip(frames, schedule)):
        raise ValueError('COGNITIVE_EPISODE_SCHEDULE_MISMATCH')
    return harness, schedule, frames, ArtifactRepository(source / 'artifacts'), receipt


def controlled_permission_probe(harness, before, after, artifacts, output):
    """Copy one observed correct tag into a separate controlled error cassette."""
    witnesses = prior_permission_witnesses(harness, before, after, artifacts)
    target = next((item for item in witnesses.values() if item['already_permitted']
                   and item['evidence_change'] == 'HISTORICAL_OBSERVATION'), None)
    if not target:
        raise ValueError('CONTROLLED_PROBE_REQUIRES_AN_OBSERVED_CORRECT_HISTORICAL_ADD')
    original = after.operation_execution
    execution = {key: val for key, val in original.items() if key != 'execution_ref'}
    execution['changes'] = [{**row, 'evidence_change': 'NEW_OBSERVATION'} if row['index'] == target['operation_index'] else row
                            for row in original['changes']]
    ref = output.put_immutable(execution, artifact_id='CONTROLLED-PRIOR-PERMISSION-EXECUTION', revision_id='1')
    trace = {'origin': 'CONTROLLED', 'original_execution_ref': original['execution_ref'],
             'controlled_execution_ref': ref.model_dump(mode='json'), 'changed_index': target['operation_index'],
             'original_tag': 'HISTORICAL_OBSERVATION', 'injected_tag': 'NEW_OBSERVATION'}
    output.put_immutable(trace, artifact_id='CONTROLLED-PRIOR-PERMISSION-PROBE', revision_id='1')
    return replace(after, operation_execution={**execution, 'execution_ref': ref.model_dump(mode='json')}), trace


def run_pair(migration, source, output, index, *, controlled=False, max_output_tokens=4000, timeout=300, focus=None):
    harness, schedule, frames, archive, receipt = load_episode(migration, source)
    if not 2 <= index <= len(frames):
        raise ValueError('CRITIC_CHECKPOINT_REQUIRES_A_SEALED_PREDECESSOR')
    after = frames[index - 1]
    _, parent, edge = schedule[index - 1]
    before = next(frame for frame in frames if frame.replay.checkpoint_ref.artifact_id == parent)
    verify_operation_checkpoint(harness, before, after, archive, receipt['decision_access'], transition=edge)
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    provenance = _execution_provenance(migration, _load(migration))
    provider = load_boyu_settings()
    control = None
    if controlled:
        after, control = controlled_permission_probe(harness, before, after, archive, ArtifactRepository(output / 'probe'))
    case = prepare_critic_case(harness, edge, before, after, artifacts=archive)
    if controlled:
        case = replace(case, data_origin=DataOrigin.SYNTHETIC)
    results = []
    for condition in ('F0', 'F2'):
        root = output / condition
        root.mkdir(mode=0o700)
        repo = RunRepository(root / 'runs.sqlite3', ArtifactRepository(root / 'artifacts'))
        critic = DevelopmentCriticRunner(case, repo, new_adapter(provider), run_id=output.name + '-' + condition,
            condition=condition, model=provider.model, created_at=utc_now(), code_commit=provenance['execution']['git_head'],
            max_output_tokens=max_output_tokens, timeout_seconds=timeout, focus=focus)
        try:
            summary, _, claims = critic.execute()
            verified = verify_cognitive_claims(critic, case, claims, harness, before, after, archive)
            rows = [{'claim': claim.model_dump(mode='json'), 'claim_ref': object_ref(claim).model_dump(mode='json'),
                     'verification': record.model_dump(mode='json') if record else None,
                     'status': record.status if record else 'PENDING', 'method': method}
                    for claim, record, method in verified]
            results.append({'arm': condition, 'receipt': summary, 'findings': rows})
        except Exception as exc:  # Preserve the evaluated arm and any provider usage on failure.
            results.append({'arm': condition, 'failure': _safe_error(exc, provider.api_key),
                            'resource_use': model_usage(critic.calls)})
        finally:
            repo.close()
    current_hashes = {row['receipt']['current_atoms_sha256'] for row in results if 'receipt' in row}
    if len(current_hashes) > 1:
        raise ValueError('CRITIC_CURRENT_CONTENT_IMBALANCE')
    comparison = {'status': 'COMPLETED' if all('receipt' in row for row in results) else 'INCOMPLETE',
                  'origin': 'CONTROLLED' if controlled else 'NATURAL', 'controlled_probe': control,
                  'episode_run_id': receipt['run_id'], 'patient_id': case.patient_id, 'checkpoint_number': index,
                  'checkpoint_ref': after.memory.checkpoint_ref.model_dump(mode='json'),
                  'model': provider.model, 'thinking': provider.thinking, 'completion_limit_per_call': max_output_tokens,
                  'calls_allowed_per_arm': 2, 'focus': focus, 'provenance': provenance, 'results': results}
    _write_private(output / 'comparison.json', comparison)
    return comparison


def main(argv=None):
    parser = argparse.ArgumentParser(description='Run paired Single and Longitudinal Critic on a sealed Episode.')
    parser.add_argument('--migration', type=Path, required=True)
    parser.add_argument('--episode', type=Path, required=True)
    parser.add_argument('--checkpoint', type=int, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--controlled', action='store_true')
    parser.add_argument('--focus', choices=('source-chronology',))
    args = parser.parse_args(argv)
    os.umask(0o077)
    result = run_pair(args.migration, args.episode, args.output, args.checkpoint, controlled=args.controlled, focus=args.focus)
    print(result['status'], [(row['arm'], [item['status'] for item in row.get('findings', [])]) for row in result['results']])
    return 0 if result['status'] == 'COMPLETED' else 2


if __name__ == '__main__':
    raise SystemExit(main())
