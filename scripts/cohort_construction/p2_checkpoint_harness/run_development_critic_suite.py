from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef
from pancreatic_agent.contracts.pdac_v21.memory_decision import (
    ConditionCommitment,
    DecisionPlan,
    PatientMemorySnapshot,
)
from pancreatic_agent.sequential.contracts import (
    canonical_json,
    canonical_sha256,
    verify_sealed,
)
from pancreatic_agent.sequential.critic_execution import (
    DevelopmentCriticRunner,
    prepare_critic_case,
    verify_critic_pair,
)
from pancreatic_agent.sequential.experiments import randomized_condition_order
from pancreatic_agent.sequential.model_gateway import OpenAISDKAdapter
from pancreatic_agent.sequential.persistence import (
    ArtifactRepository,
    RunRepository,
    utc_now,
)
from pancreatic_agent.sequential.replay import object_ref
from scripts.cohort_construction.model_api import load_boyu_settings
from scripts.cohort_construction.p2_checkpoint_harness.run_development_transition import (
    _safe_error,
    _write_private,
    prepare_development_transition,
)


def read_sealed(root, ref, cls):
    """Domain hashes exclude their own hash field; storage hashes cover all saved bytes."""
    ref = ref if isinstance(ref, ArtifactRef) else ArtifactRef(**ref)
    directory = root / ref.artifact_id / ref.revision_id
    for path in directory.glob('*.json'):
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != path.stem:
            raise ValueError('SOURCE_ARTIFACT_STORAGE_HASH_MISMATCH')
        value = cls.model_validate_json(data, strict=True)
        verify_sealed(value)
        if object_ref(value) == ref:
            return value
    raise ValueError('SOURCE_SEALED_OBJECT_NOT_FOUND:' + ref.artifact_id)


def load_source_checkpoints(harness, transition, directory):
    receipt = json.loads((directory / 'development_receipt.json').read_text())
    if receipt['status'] != 'COMPLETED' or receipt['transition_ref'] != object_ref(transition).model_dump(mode='json'):
        raise ValueError('SOURCE_REPLAY_NOT_COMPLETED_OR_DIFFERENT_TRANSITION')
    root = directory / 'artifacts'
    result = []
    for side, cp_ref in (('before', transition.from_checkpoint_ref), ('after', transition.to_checkpoint_ref)):
        memory = read_sealed(root, receipt[side + '_memory_ref'], PatientMemorySnapshot)
        plan = read_sealed(root, receipt[side + '_decision_ref'], DecisionPlan)
        commitments = []
        for identity in plan.commitment_ids:
            matches = []
            for path in (root / ('COMMITMENT-' + identity)).glob('*/*.json'):
                data = path.read_bytes()
                if hashlib.sha256(data).hexdigest() != path.stem:
                    raise ValueError('SOURCE_COMMITMENT_STORAGE_HASH_MISMATCH')
                value = ConditionCommitment.model_validate_json(data, strict=True)
                verify_sealed(value)
                if (value.output_sha256 == plan.content_sha256
                        or object_ref(value) in plan.inherited_commitment_refs):
                    matches.append(value)
            if len(matches) != 1:
                raise ValueError('SOURCE_ACTIVE_COMMITMENT_NOT_UNIQUE')
            commitments.append(matches[0])
        context = None
        audit = next((row for row in receipt.get('input_audits', [])
                      if row['checkpoint_id'] == cp_ref.artifact_id), None)
        if audit:
            context = read_sealed(root, audit['decision_context_memory_ref'], PatientMemorySnapshot)
        release, packet = harness.development_release(cp_ref.artifact_id)
        if memory.input_packet_hash != packet['packet_sha256'] or plan.input_packet_hash != packet['packet_sha256']:
            raise ValueError('SOURCE_REPLAY_PACKET_HASH_MISMATCH')
        result.append(SimpleNamespace(memory=memory, plan=plan, commitments=tuple(commitments),
                                      release=release, decision_context_memory=context))
    return tuple(result), receipt


def run_critic_suite(case, output, *, provider, model, preflight, run_prefix,
                     maximum_output_tokens=4000, timeout_seconds=300, seed=29):
    os.umask(0o077)
    if output.exists():
        raise ValueError('OUTPUT_MUST_BE_NEW_DIRECTORY')
    output.mkdir(parents=True, mode=0o700)
    order = randomized_condition_order(('F0', 'F1', 'F2'), seed=seed)
    planned = {'format': 'pdac-development-critic-planned-matrix-1.0', 'patient_id': case.patient_id,
               'transition_ref': case.transition_ref.model_dump(mode='json'),
               'planned_conditions': ['F0', 'F1', 'F2'], 'condition_order': list(order), 'seed': seed,
               'max_model_requests_per_condition': 3, 'max_output_tokens': maximum_output_tokens,
               'development_only': True, 'clinical_or_statistical_freeze_created': False,
               'execution_provenance': preflight['execution_provenance']}
    _write_private(output / 'planned_matrix.json', planned)
    _write_private(output / 'preflight.json', preflight)
    _write_private(output / 'common_content.json', {'content': list(case.content)})
    _write_private(output / 'alignment_rows.json', {'rows': list(case.alignment_rows)})
    results, manifests, all_claims = [], {}, []
    runners = {}
    created_at = utc_now()
    for condition in order:
        directory = output / condition
        directory.mkdir(mode=0o700)
        repo = RunRepository(directory / 'runs.sqlite3', ArtifactRepository(directory / 'artifacts'))
        row = {'condition': condition, 'status': 'NOT_RUN'}
        try:
            runner = DevelopmentCriticRunner(
                case, repo, provider, run_id=run_prefix + '-' + condition, condition=condition,
                model=model, created_at=created_at,
                code_commit=preflight['execution_provenance']['execution']['git_head'],
                max_output_tokens=maximum_output_tokens, timeout_seconds=timeout_seconds,
                progress=lambda event: print(canonical_json(event), flush=True))
            runners[condition] = runner
            row, manifest, claims = runner.execute()
            if manifest:
                manifests[condition] = manifest
            all_claims.extend(claims)
            _write_private(directory / 'critic_receipt.json', row)
        except Exception as exc:  # noqa: BLE001 - retain each isolated condition failure
            row.update(status='FAILED', error=_safe_error(exc, getattr(provider, 'api_key', None)))
            _write_private(directory / 'failure_receipt.json', row)
        finally:
            repo.close()
        results.append(row)
        _write_private(output / 'progress.json', {'results': results})
    equivalence = None
    if set(manifests) == {'F1', 'F2'}:
        equivalence = verify_critic_pair(manifests['F1'], manifests['F2']).__dict__
        first = json.loads(next(request for request in runners['F1'].requests
            if request.output_contract == 'PDAC21_CRITIC_FEEDBACK_V1').messages[1].content)
        second = json.loads(next(request for request in runners['F2'].requests
            if request.output_contract == 'PDAC21_CRITIC_FEEDBACK_V1').messages[1].content)
        if first['content'] != second['content']:
            raise ValueError('F1_F2_ACTUAL_REQUEST_CONTENT_DIFFERS')
        if ('alignment_rows' in first or not second.get('alignment_rows')
                or runners['F1'].context.cache_namespace == runners['F2'].context.cache_namespace):
            raise ValueError('F1_F2_REPRESENTATION_OR_SESSION_VIOLATION')
    _write_private(output / 'pending_independent_verification.json', {
        'claims': [claim.model_dump(mode='json') for claim in all_claims],
        'verification_records_created': False, 'feedback_applied': False,
        'reason': 'Learning Critic cannot validate its own claims. Source/time claims require separate bounded verification; clinical judgments require independent clinical review. No such reference is invented.'})
    summary = {'format': 'pdac-development-critic-suite-receipt-1.0',
               'status': 'COMPLETED' if all(row['status'] == 'COMPLETED' for row in results) else 'INCOMPLETE',
               'patient_id': case.patient_id, 'transition_ref': case.transition_ref.model_dump(mode='json'),
               'planned_condition_count': 3, 'completed_condition_count': sum(row['status'] == 'COMPLETED' for row in results),
               'condition_order': list(order), 'results': results, 'f1_f2_equivalence': equivalence,
               'f2_alignment_row_count': len(case.alignment_rows),
               'alignment_domain_counts': {domain: sum(row['domain'] == domain for row in case.alignment_rows)
                                           for domain in ('DELTA_E_CANDIDATE', 'DELTA_M', 'DELTA_A')},
               'claim_count': len(all_claims), 'independent_verification_created': False,
               'clinical_reference_created': False, 'clinical_scores_computed': False,
               'local_repair_performed': False, 'learning_or_rsi_performed': False,
               'development_only': True, 'formal_analysis_eligibility': 'REVIEW_REQUIRED',
               'execution_provenance': preflight['execution_provenance']}
    _write_private(output / 'suite_receipt.json', summary)
    files = [{'path': str(path.relative_to(output)), 'byte_sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
              'bytes': path.stat().st_size} for path in sorted(output.rglob('*'))
             if path.is_file() and not path.name.endswith(('.sqlite3', '.sqlite3-wal', '.sqlite3-shm'))]
    _write_private(output / 'artifact_manifest.json', {'artifacts': files, 'self_included': False})
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description='Replay isolated F0/F1/F2 with real source-bound model outputs.')
    parser.add_argument('--delivery-root', type=Path, required=True)
    parser.add_argument('--migration-report', type=Path, required=True)
    parser.add_argument('--case-id', required=True)
    parser.add_argument('--transition-id', required=True)
    parser.add_argument('--source-replay-dir', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--run-prefix', required=True)
    parser.add_argument('--execute', action='store_true')
    args = parser.parse_args(argv)
    api_key = None
    try:
        harness, _, transition, preflight = prepare_development_transition(
            args.delivery_root, args.migration_report, args.case_id, args.transition_id)
        checkpoints, source = load_source_checkpoints(harness, transition, args.source_replay_dir)
        case = prepare_critic_case(harness, transition, *checkpoints)
        preflight['source_replay_receipt_sha256'] = canonical_sha256(source)
        if not args.execute:
            print(canonical_json({'status': 'PASS', 'model_called': False, 'content_entries': len(case.content),
                                  'alignment_rows': len(case.alignment_rows)}))
            return 0
        settings = load_boyu_settings()
        api_key = settings.api_key
        adapter = OpenAISDKAdapter(api_key=api_key,
            base_url=settings.chat_completions_url.removesuffix('/chat/completions'),
            thinking=settings.thinking, fresh_client_per_request=True)
        result = run_critic_suite(case, args.output_dir, provider=adapter, model=settings.model,
                                 preflight=preflight, run_prefix=args.run_prefix)
        print(canonical_json({key: value for key, value in result.items()
                              if key not in {'results', 'execution_provenance'}}))
        return 0 if result['status'] == 'COMPLETED' else 2
    except Exception as exc:  # noqa: BLE001 - retain each isolated condition failure
        print(canonical_json({'status': 'FAILED', 'error': _safe_error(exc, api_key)}), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
