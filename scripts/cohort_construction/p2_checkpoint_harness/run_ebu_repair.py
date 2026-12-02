from __future__ import annotations

import argparse
from pathlib import Path

from pancreatic_agent.contracts.pdac_v21.common import ModelRequest
from pancreatic_agent.contracts.pdac_v21.environment import ReplayInput
from pancreatic_agent.contracts.pdac_v21.memory_decision import (
    ConditionCommitment,
    DecisionPlan,
    PatientMemorySnapshot,
)
from pancreatic_agent.sequential.contracts import canonical_json, verify_sealed
from pancreatic_agent.sequential.development import DevelopmentCheckpointResult
from pancreatic_agent.sequential.episode_runner import (
    EpisodeRunner,
    episode_schedule,
    model_usage,
)
from pancreatic_agent.sequential.local_repair import (
    RepairCase,
    controlled_probe,
    run_repair_arm,
)
from pancreatic_agent.sequential.persistence import ArtifactRepository, RunRepository
from pancreatic_agent.sequential.replay import object_ref, prepare_replay
from pancreatic_agent.sequential.technical_feedback import scan
from scripts.cohort_construction.model_api import load_boyu_settings

from .run_development_transition import (
    _execution_provenance,
    _load,
    _safe_error,
    _write_private,
)
from .run_longitudinal_development import live_settings, load_case, new_adapter


def persisted(artifacts, ref, model):
    directory = artifacts / ref['artifact_id'] / ref['revision_id']
    for path in directory.glob('*.json'):
        item = model.model_validate_json(path.read_bytes(), strict=True)
        verify_sealed(item)
        if object_ref(item).sha256 == ref['sha256']:
            return item
    raise ValueError('EPISODE_RECEIPT_ARTIFACT_NOT_FOUND')


def _one(directory):
    files = tuple(directory.glob('*.json'))
    if len(files) != 1:
        raise ValueError('UNIQUE_EPISODE_ARTIFACT_REQUIRED')
    return files[0]


def load_frame(harness, source, run_id, cp_id):
    artifacts = source / 'artifacts'
    row = _load(_one(artifacts / ('EPISODE-STEP-' + run_id + '-' + cp_id) / '1'))
    replay = ReplayInput.model_validate_json(_one(artifacts / ('REPLAY-' + run_id + '-' + cp_id) / '1').read_bytes(), strict=True)
    memory = persisted(artifacts, row['memory_ref'], PatientMemorySnapshot)
    plan = persisted(artifacts, row['decision_ref'], DecisionPlan)
    commitments = tuple(persisted(artifacts, item, ConditionCommitment) for item in row['commitment_refs'])
    release, packet = harness.development_release(cp_id)
    from pancreatic_agent.sequential.decision import (
        DecisionResult,
        plan_completeness_receipt,
    )

    return DevelopmentCheckpointResult(release, packet, replay, memory,
        DecisionResult(plan, commitments, plan_completeness_receipt(plan, commitments)), (), ())


def load_memory_request(source, cp_id):
    import json

    rows = []
    for path in (source / 'artifacts').glob('REQ-*/1/*.json'):
        body = _load(path)
        if body.get('output_contract') != 'PDAC21_MEMORY_CANDIDATE_V1':
            continue
        user = json.loads(body['messages'][1]['content'])
        prompt = body['messages'][0]['content']
        if user['checkpoint_ref']['artifact_id'] == cp_id and '\nRetry after ' not in prompt:
            rows.append(ModelRequest.model_validate_json(path.read_bytes(), strict=True))
    if len(rows) != 1:
        raise ValueError('ORIGINAL_MEMORY_MODEL_REQUEST_NOT_UNIQUE')
    return rows[0]


def main(argv=None):
    p = argparse.ArgumentParser(description='Replay the three E/B/U repair conditions on a locked r61 checkpoint.')
    p.add_argument('--migration', type=Path, required=True)
    p.add_argument('--source', type=Path, required=True, help='Patient directory from a preserved episode run')
    p.add_argument('--case', required=True)
    p.add_argument('--component', choices=('E', 'B', 'U'), required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--checkpoint-index', type=int, default=1)
    p.add_argument('--max-output-tokens', type=int, default=10000)
    p.add_argument('--max-calls', type=int, default=64)
    p.add_argument('--delay', type=float, default=2)
    p.add_argument('--timeout', type=float, default=180)
    args = p.parse_args(argv)
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    report = _load(args.migration)
    provenance = _execution_provenance(args.migration, report)
    provider = load_boyu_settings()
    harness, episode_id = load_case(args.migration, args.case)
    run_id = args.source.parent.name + '-' + args.case
    schedule = episode_schedule(harness, args.case, episode_id).require_complete()
    cp_id, prior_id, edge = schedule[args.checkpoint_index]
    frame = load_frame(harness, args.source, run_id, cp_id)
    prior = load_frame(harness, args.source, run_id, prior_id) if prior_id else None
    bundle = prepare_replay(frame.replay, frame.release, packet_sha256=frame.packet['packet_sha256'],
        previous_memory=prior.memory if prior else None, previous_decision=prior.plan if prior else None,
        commitments=prior.commitments if prior else (), transition=edge)
    base = load_memory_request(args.source, cp_id)
    if (base.model, base.max_output_tokens, base.timeout_seconds) != (provider.model, args.max_output_tokens, args.timeout):
        raise ValueError('REPAIR_MODEL_CONFIG_DIFFERS_FROM_ORIGINAL')
    section = {'E': '/evidence/', 'B': '/beliefs/', 'U': '/uncertainties/'}[args.component]
    finding = next((item for item in scan(frame.memory, frame.release, previous=prior.memory if prior else None)
                    if item.path.startswith(section) and not item.longitudinal), None)
    if finding:
        memory, origin = frame.memory, 'NATURAL_MODEL_OUTPUT'
    else:
        memory, finding = controlled_probe(frame.memory, frame.release, args.component)
        origin = 'CONTROLLED_INJECTION'
    case = RepairCase(args.component, memory, origin, finding, base, frame.release, frame.packet,
                      bundle, prior, frame.plan)
    _write_private(args.output / 'design.json', {'component': args.component, 'origin': origin,
        'original_memory_ref': object_ref(frame.memory).model_dump(mode='json'),
        'tested_memory_ref': object_ref(memory).model_dump(mode='json'), 'checkpoint': cp_id,
        'parent': prior_id, 'defect': finding.code, 'execution_provenance': provenance})
    results = []
    for arm in ('ORIGINAL_RESAMPLING', 'ORDINARY_REFLECTION', 'VERIFIED_LOCAL_REPAIR'):
        directory = args.output / arm
        directory.mkdir(mode=0o700)
        repo = RunRepository(directory / 'runs.sqlite3', ArtifactRepository(directory / 'artifacts'))
        settings = live_settings(provider, run_id, args.case, episode_id, args, provenance)
        runner = EpisodeRunner(harness, settings, repo, new_adapter(provider))
        try:
            result = run_repair_arm(runner, case, arm)
            result['status'] = 'COMPLETED'
        except Exception as exc:
            result = {'status': 'FAILED', 'arm': arm, 'origin': origin, 'target': finding.code,
                'error': _safe_error(exc, provider.api_key), 'resource_use': model_usage(runner._all_calls)}
        finally:
            repo.close()
        results.append(result)
        _write_private(directory / 'receipt.json', result)
        print(canonical_json({'component': args.component, 'arm': arm, 'status': result['status'],
             'calls': result['resource_use']['provider_calls'], 'corrected': result.get('defect_corrected')}), flush=True)
    _write_private(args.output / 'repair_receipt.json', {'component': args.component, 'results': results})
    return int(any(item['status'] == 'FAILED' for item in results))


if __name__ == '__main__':
    raise SystemExit(main())
