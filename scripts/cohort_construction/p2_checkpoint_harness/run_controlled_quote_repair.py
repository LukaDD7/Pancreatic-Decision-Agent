from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
from types import SimpleNamespace

from pancreatic_agent.contracts.pdac_v21.common import ActorType
from pancreatic_agent.sequential.contracts import canonical_json, canonical_sha256, seal
from pancreatic_agent.sequential.critic_execution import (
    DevelopmentCriticRunner,
    prepare_critic_case,
)
from pancreatic_agent.sequential.development import (
    DevelopmentReplaySettings,
    DevelopmentTransitionRunner,
)
from pancreatic_agent.sequential.local_quote_repair import (
    execute_supported_quote_repair,
)
from pancreatic_agent.sequential.model_gateway import OpenAISDKAdapter
from pancreatic_agent.sequential.persistence import (
    ArtifactRepository,
    RunRepository,
    utc_now,
)
from pancreatic_agent.sequential.replay import object_ref
from pancreatic_agent.sequential.source_claim_verifier import (
    verify_literal_source_claim,
)
from scripts.cohort_construction.model_api import load_boyu_settings
from scripts.cohort_construction.p2_checkpoint_harness.run_development_critic_suite import (
    load_source_checkpoints,
)
from scripts.cohort_construction.p2_checkpoint_harness.run_development_transition import (
    _safe_error,
    _write_private,
    prepare_development_transition,
)
from scripts.cohort_construction.p2_checkpoint_harness.verify_development_critic_sources import (
    read_content_ref,
)


def execute(harness, episode, transition, checkpoints, preflight, source_root, output, *, provider, model, run_prefix):
    os.umask(0o077)
    if output.exists():
        raise ValueError('OUTPUT_MUST_BE_NEW_DIRECTORY')
    output.mkdir(parents=True, mode=0o700)
    _write_private(output / 'planned_controlled_test.json', {
        'controlled_injection': True, 'natural_model_defect': False,
        'allowed_injection': 'ONE_MODEL_EVIDENCE_EXACT_QUOTE_SUFFIX', 'patient_facts_changed': False,
        'claim_acceptance': 'REAL_CRITIC_FACT_QUOTE_CLAIM_SUPPORTED_BY_SEPARATE_SOURCE_CHECK',
        'repair_scope': 'THE_SAME_QUOTE_LEAF_ONLY', 'max_critic_calls': 3, 'max_repair_and_decision_calls': 2,
        'clinical_outcome': 'NOT_EVALUATED_WITHOUT_INDEPENDENT_REFERENCE',
        'execution_provenance': preflight['execution_provenance'],
    })
    repair_root = output / 'repair'
    repair_repo = RunRepository(repair_root / 'runs.sqlite3', ArtifactRepository(repair_root / 'artifacts'))
    critic_root = output / 'critic'
    critic_repo = RunRepository(critic_root / 'runs.sqlite3', ArtifactRepository(critic_root / 'artifacts'))
    settings = DevelopmentReplaySettings(run_id=run_prefix + '-REPAIR', patient_id=episode.patient_id,
        episode_id=episode.episode_id, model=model, system_version='PDAC21-CONTROLLED-QUOTE-REPAIR',
        memory_policy_version='PDAC21-CONTROLLED-QUOTE-REPAIR', max_model_requests=2,
        max_output_tokens=6000, code_commit=preflight['execution_provenance']['execution']['git_head'],
        execution_provenance=preflight['execution_provenance'])
    runner = DevelopmentTransitionRunner(harness, settings, repair_repo, provider)
    before, after = checkpoints
    original = after.memory
    injection_log = {'source_memory_ref': object_ref(original).model_dump(mode='json'),
                     'controlled_injection': True, 'natural_model_defect': False,
                     'path': '/evidence/0/exact_quote', 'original_quote_sha256': canonical_sha256(original.evidence[0].exact_quote),
                     'operation': 'append a non-source technical marker to the quotation field only'}
    injection_ref = runner._store(injection_log, 'CONTROLLED-INJECTION-' + run_prefix)
    evidence = list(original.evidence)
    evidence[0] = evidence[0].model_copy(update={'exact_quote': evidence[0].exact_quote + ' [CONTROLLED_QUOTE_DEFECT]'})
    injected = seal(original.model_copy(update={
        'object_id': 'CONTROLLED-MEMORY-' + run_prefix, 'revision_id': 'INJECTED-1',
        'parent_revision_id': original.revision_id, 'created_at': runner.clock(),
        'producer': runner._producer(ActorType.PROGRAM, 'controlled-technical-quote-injector'),
        'run_id': settings.run_id, 'previous_memory_ref': None, 'evidence': tuple(evidence),
        'raw_output_ref': injection_ref, 'content_sha256': None}))
    runner._store(injected, injected.object_id, injected.revision_id)
    altered = SimpleNamespace(memory=injected, plan=after.plan, commitments=after.commitments,
                              release=after.release, decision_context_memory=after.decision_context_memory)
    case = prepare_critic_case(harness, transition, before, altered)
    critic = DevelopmentCriticRunner(case, critic_repo, provider, run_id=run_prefix + '-CRITIC', condition='F0',
        model=model, created_at=utc_now(), code_commit=settings.code_commit)
    try:
        critic_receipt, _, claims = critic.execute()
        _write_private(output / 'critic_receipt.json', critic_receipt)
        request = next(item for item in critic.requests if item.output_contract == 'PDAC21_CRITIC_FEEDBACK_V1')
        call = next(item for item in critic.calls if item.request_id == request.request_id)
        checks, supported, pending = [], [], []

        def read_source(ref):
            if ref == object_ref(injected):
                return read_content_ref(repair_root / 'artifacts', ref)
            return read_content_ref(source_root / 'artifacts', ref)

        for claim in claims:
            result = verify_literal_source_claim(claim, request, call, source_reader=read_source,
                                                 code_commit=settings.code_commit, created_at=utc_now())
            if result.record:
                record = result.record
                runner._store(record, record.object_id, record.revision_id)
                checks.append({'claim_id': claim.claim_id, 'status': record.status})
                if (record.status == 'SUPPORTED' and claim.subject_object_id == evidence[0].model_evidence_id
                        and claim.field_path == '/evidence/0/exact_quote'):
                    supported.append((claim, record, result.verifier_ref))
            else:
                pending.append({'claim_ref': object_ref(claim).model_dump(mode='json'),
                                'status': 'PENDING_INDEPENDENT_VERIFICATION',
                                'reason': result.pending_reason})
        _write_private(output / 'pending_independent_verification.json', {'claims': pending,
            'clinical_reference_created': False, 'feedback_applied': False})
        if not supported:
            raise ValueError('REAL_CRITIC_DID_NOT_PRODUCE_A_SUPPORTED_INJECTED_QUOTE_CLAIM')
        claim, record, verifier_ref = supported[0]
        result = execute_supported_quote_repair(runner, injected, claim, record, verifier_ref=verifier_ref)
        receipt = {'format': 'pdac-controlled-quote-repair-live-receipt-1.0',
                   'status': 'COMPLETED', 'controlled_injection': True, 'natural_model_defect': False,
                   'patient_id': episode.patient_id, 'source_memory_ref': object_ref(original).model_dump(mode='json'),
                   'injected_memory_ref': object_ref(injected).model_dump(mode='json'),
                   'source_checks': checks, 'pending_independent_semantic_or_clinical_count': len(pending),
                   'repair': result,
                   'critic_provider_calls': len(critic.calls), 'repair_provider_calls': 2,
                   'clinical_scores_computed': False, 'acceptable_plan_preserved': None,
                   'resampling_or_reflection_controls_completed': False,
                   'execution_provenance': preflight['execution_provenance']}
        _write_private(output / 'controlled_repair_receipt.json', receipt)
        return receipt
    except Exception as exc:
        _write_private(output / 'failure_receipt.json', {'status': 'FAILED', 'controlled_injection': True,
            'natural_model_defect': False, 'error': _safe_error(exc, getattr(provider, 'api_key', None)),
            'clinical_scores_computed': False})
        raise
    finally:
        repair_repo.close()
        critic_repo.close()
        files = [{'path': str(path.relative_to(output)), 'byte_sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
                 for path in sorted(output.rglob('*')) if path.is_file()
                 and not path.name.endswith(('.sqlite3', '.sqlite3-wal', '.sqlite3-shm'))]
        _write_private(output / 'artifact_manifest.json', {'artifacts': files, 'self_included': False})


def main(argv=None):
    parser = argparse.ArgumentParser(description='Controlled technical quotation defect → real Critic → independent check → local repair → real Decision.')
    parser.add_argument('--delivery-root', type=Path, required=True)
    parser.add_argument('--migration-report', type=Path, required=True)
    parser.add_argument('--case-id', required=True)
    parser.add_argument('--transition-id', required=True)
    parser.add_argument('--source-replay-dir', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--run-prefix', required=True)
    args = parser.parse_args(argv)
    harness, episode, transition, preflight = prepare_development_transition(
        args.delivery_root, args.migration_report, args.case_id, args.transition_id)
    checkpoints, _ = load_source_checkpoints(harness, transition, args.source_replay_dir)
    settings = load_boyu_settings()
    provider = OpenAISDKAdapter(api_key=settings.api_key,
        base_url=settings.chat_completions_url.removesuffix('/chat/completions'),
        thinking=settings.thinking, fresh_client_per_request=True)
    result = execute(harness, episode, transition, checkpoints, preflight, args.source_replay_dir,
                     args.output_dir, provider=provider, model=settings.model, run_prefix=args.run_prefix)
    print(canonical_json({key: value for key, value in result.items()
                          if key not in {'source_checks', 'execution_provenance'}}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
