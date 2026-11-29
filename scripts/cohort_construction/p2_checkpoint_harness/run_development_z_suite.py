from __future__ import annotations

import argparse
import hashlib
import os
import sys
from pathlib import Path

from pancreatic_agent.contracts.pdac_v21.common import (
    ActorType,
    ArtifactRef,
    DataOrigin,
    FreezeStatus,
    Producer,
)
from pancreatic_agent.contracts.pdac_v21.experiments import ExperimentDefinition
from pancreatic_agent.sequential.ablation import (
    ABLATION_POLICY,
    AblationTransitionRunner,
)
from pancreatic_agent.sequential.contracts import canonical_json, canonical_sha256, seal
from pancreatic_agent.sequential.development import DevelopmentReplaySettings
from pancreatic_agent.sequential.experiments import (
    StageCost,
    account_experiment_budget,
    randomized_condition_order,
    validate_z_definitions,
)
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

COMPONENTS = {'Z0': (), 'Z1': ('E',), 'Z2': ('E', 'B'), 'Z3': ('E', 'B', 'U')}


def definitions(preflight, *, maximum_requests, created_at):
    provenance = preflight['execution_provenance']['execution']
    base_hash = canonical_sha256({'policy': ABLATION_POLICY, 'source_tree_sha256': provenance['source_tree_sha256']})
    base_ref = ArtifactRef(artifact_id='PDAC21-Z-DEVELOPMENT-BASE', revision_id=ABLATION_POLICY,
                           sha256=base_hash, hash_domain='CANONICAL_JSON_SHA256', media_type='application/json')
    producer = Producer(actor_type=ActorType.PROGRAM, actor_id='development-z-suite-definition',
                        run_id=None, code_commit=provenance['git_head'], model=None,
                        prompt_sha256=None, config_sha256=base_hash)
    return tuple(seal(ExperimentDefinition(
        object_id='DEF-' + condition + '-' + base_hash[:16], revision_id='1', parent_revision_id=None,
        created_at=created_at, producer=producer, input_bindings=(),
        experiment_id='PDAC21-Z-DEVELOPMENT', family='A_Z0_Z3', condition=condition,
        base_system_ref=base_ref, enabled_memory_components=components,
        guideline_access=False, allowed_tool_names=(), measurement_isolated_from_decision=True,
        critic_affects_current_output=False, max_model_requests=maximum_requests,
        freeze_status=FreezeStatus.DRAFT, data_origin=DataOrigin(preflight['data_origin']),
    )) for condition, components in COMPONENTS.items())


def cost_receipt(definition, result, maximum_tokens):
    costs = []
    for checkpoint in (result.before, result.after):
        for request, call in zip(checkpoint.requests, checkpoint.calls, strict=True):
            if 'QUOTE_REPAIR' in request.output_contract or 'BINDING_REPAIR' in request.output_contract:
                stage = 'FORMAT_REPAIR'
            elif request.output_contract == 'PDAC21_MEMORY_CANDIDATE_V1':
                stage = 'MEASUREMENT' if definition.condition == 'Z0' else 'MEMORY'
            else:
                stage = 'DECISION'
            costs.append(StageCost(stage, len(call.attempts) if call.provider_invocation_occurred else 0, call.usage))
    receipt = account_experiment_budget(
        definition, tuple(costs), maximum_total_tokens=maximum_tokens,
        measurement_performed=definition.condition == 'Z0')
    return receipt.__dict__


def run_suite(harness, episode, transition, preflight, output, *, provider, model,
              maximum_output_tokens=12000, timeout_seconds=300, delay_seconds=5,
              maximum_requests=8, maximum_total_tokens=250000, seed=29, run_prefix=None):
    os.umask(0o077)
    if output.exists():
        raise ValueError('OUTPUT_MUST_BE_NEW_DIRECTORY:' + str(output))
    output.mkdir(parents=True, mode=0o700)
    created_at = utc_now()
    suite = definitions(preflight, maximum_requests=maximum_requests, created_at=created_at)
    validate_z_definitions(suite, z0_measurement_mode='ISOLATED_MEASUREMENT_STEP')
    order = randomized_condition_order(tuple(COMPONENTS), seed=seed)
    definition_by_condition = {item.condition: item for item in suite}
    _write_private(output / 'preflight.json', preflight)
    _write_private(output / 'definitions.json', {'definitions': [item.model_dump(mode='json') for item in suite]})
    planned = {
        'format': 'pdac-z-development-planned-matrix-1.0', 'created_at': created_at,
        'case_id': preflight['case_id'], 'transition_ref': object_ref(transition).model_dump(mode='json'),
        'condition_order': list(order), 'seed': seed,
        'planned_rows': [{'patient_id': preflight['case_id'], 'checkpoint_id': cp,
                          'condition': condition, 'repetition': 0}
                         for condition in COMPONENTS for cp in (
                             transition.from_checkpoint_ref.artifact_id, transition.to_checkpoint_ref.artifact_id)],
        'development_only': True, 'formal_experiment_frozen': False,
        'max_model_requests_per_condition': maximum_requests,
        'max_total_tokens_per_condition': maximum_total_tokens,
        'max_output_tokens_per_request': maximum_output_tokens,
        'z0_measurement_mode': 'ISOLATED_MEASUREMENT_STEP',
        'existing_development_exposure_precludes_independent_test_use': True,
        'execution_provenance': preflight['execution_provenance'],
    }
    _write_private(output / 'planned_matrix.json', planned)
    results = []
    namespaces = set()
    prefix = run_prefix or 'DEV-Z-' + preflight['case_id'] + '-' + output.name
    for condition in order:
        definition = definition_by_condition[condition]
        directory = output / condition
        directory.mkdir(mode=0o700)
        repo = RunRepository(directory / 'runs.sqlite3', ArtifactRepository(directory / 'artifacts'))
        settings = DevelopmentReplaySettings(
            run_id=prefix + '-' + condition, patient_id=preflight['case_id'], episode_id=episode.episode_id,
            model=model, system_version=ABLATION_POLICY, memory_policy_version=ABLATION_POLICY,
            code_commit=preflight['execution_provenance']['execution']['git_head'],
            provider_thinking=getattr(provider, 'thinking', None), provider_fresh_client_per_request=True,
            max_output_tokens=maximum_output_tokens, timeout_seconds=timeout_seconds,
            inter_request_delay_seconds=delay_seconds, max_model_requests=maximum_requests,
            execution_provenance=preflight['execution_provenance'], condition=condition,
            enabled_memory_components=COMPONENTS[condition],
        )
        row = {'condition': condition, 'run_id': settings.run_id, 'status': 'NOT_RUN'}
        try:
            runner = AblationTransitionRunner(
                harness, settings, repo, provider, definition=definition,
                progress=lambda event: print(canonical_json(event), flush=True))
            if runner.context.cache_namespace in namespaces:
                raise ValueError('CROSS_CONDITION_CACHE_NAMESPACE_COLLISION')
            namespaces.add(runner.context.cache_namespace)
            runner._store(definition, definition.object_id)
            print(canonical_json({'event': 'CONDITION_STARTED', 'condition': condition, 'run_id': settings.run_id}), flush=True)
            result = runner.execute(transition.transition_id)
            budget = cost_receipt(definition, result, maximum_total_tokens)
            for checkpoint, expected_hash in ((result.before, preflight['before_packet_sha256']),
                                               (result.after, preflight['after_packet_sha256'])):
                if checkpoint.packet['packet_sha256'] != expected_hash:
                    raise ValueError('Z_CONDITION_PERMITTED_PACKET_MISMATCH')
            if budget['status'] != 'WITHIN_BUDGET':
                raise ValueError('Z_CONDITION_BUDGET_CHECK_FAILED:' + budget['status'])
            _write_private(directory / 'development_receipt.json', result.receipt)
            _write_private(directory / 'critic_input_preparation.json', result.critic_input_preparation)
            row.update(status='COMPLETED', cache_namespace=runner.context.cache_namespace,
                       budget=budget, usage=result.receipt['usage'],
                       provider_invocation_count=result.receipt['provider_invocation_count'],
                       cache_hit_count=result.receipt['cache_hit_count'],
                       decision_completeness_statuses=result.receipt['decision_completeness_statuses'],
                       input_audits=result.receipt['input_audits'])
        except Exception as exc:  # noqa: BLE001 - persist each isolated failure safely
            row.update(status='FAILED', error=_safe_error(exc, getattr(provider, 'api_key', None)))
            _write_private(directory / 'failure_receipt.json', row)
        finally:
            repo.close()
        results.append(row)
        _write_private(output / 'progress.json', {'results': results, 'planned_conditions': list(COMPONENTS)})
        print(canonical_json({'event': 'CONDITION_FINISHED', **{k: v for k, v in row.items()
              if k in {'condition', 'status', 'error', 'usage', 'provider_invocation_count', 'cache_hit_count'}}}), flush=True)
    completed = [row for row in results if row['status'] == 'COMPLETED']
    summary = {
        'format': 'pdac-z-development-suite-receipt-1.0',
        'status': 'COMPLETED' if len(completed) == 4 else 'INCOMPLETE',
        'case_id': preflight['case_id'], 'transition_id': transition.transition_id,
        'planned_cp_condition_count': 8, 'completed_cp_condition_count': 2 * len(completed),
        'condition_order': list(order), 'results': results,
        'independent_session_count': len(namespaces),
        'all_conditions_same_permitted_packets': len(completed) == 4,
        'human_review_wait_created': False, 'clinical_reference_created': False,
        'formal_analysis_eligibility': transition.analysis_eligibility,
        'temporal_availability_check': 'REVIEW_REQUIRED', 'development_only': True,
        'clinical_or_statistical_freeze_created': False,
        'execution_provenance': preflight['execution_provenance'],
    }
    _write_private(output / 'suite_receipt.json', summary)
    files = [{'path': str(path.relative_to(output)), 'byte_sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
              'bytes': path.stat().st_size} for path in sorted(output.rglob('*'))
             if path.is_file() and not path.name.endswith(('.sqlite3', '.sqlite3-wal', '.sqlite3-shm'))]
    _write_private(output / 'artifact_manifest.json', {'format': 'pdac-z-development-byte-manifest-1.0',
                                                     'artifacts': files, 'self_included': False})
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description='Run all four Z conditions on one real Harness transition.')
    parser.add_argument('--delivery-root', type=Path, required=True)
    parser.add_argument('--migration-report', type=Path, required=True)
    parser.add_argument('--case-id', required=True)
    parser.add_argument('--transition-id', required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--run-prefix')
    parser.add_argument('--model')
    parser.add_argument('--max-output-tokens', type=int, default=12000)
    parser.add_argument('--timeout-seconds', type=float, default=300)
    parser.add_argument('--inter-request-delay-seconds', type=float, default=5)
    parser.add_argument('--max-model-requests-per-condition', type=int, default=8)
    parser.add_argument('--max-total-tokens-per-condition', type=int, default=250000)
    parser.add_argument('--seed', type=int, default=29)
    parser.add_argument('--execute', action='store_true')
    args = parser.parse_args(argv)
    api_key = None
    try:
        harness, episode, transition, preflight = prepare_development_transition(
            args.delivery_root, args.migration_report, args.case_id, args.transition_id)
        if not args.execute:
            print(canonical_json({'status': preflight['status'], 'preflight': preflight,
                                  'conditions': COMPONENTS, 'model_called': False}))
            return 0 if preflight['status'] == 'PASS' else 2
        if preflight['status'] != 'PASS':
            raise ValueError('TRANSITION_NOT_DEVELOPMENT_REPLAYABLE')
        config = load_boyu_settings()
        api_key = config.api_key
        adapter = OpenAISDKAdapter(
            api_key=config.api_key, base_url=config.chat_completions_url.removesuffix('/chat/completions'),
            thinking=config.thinking, fresh_client_per_request=True)
        summary = run_suite(
            harness, episode, transition, preflight, args.output_dir, provider=adapter,
            model=args.model or config.model, maximum_output_tokens=args.max_output_tokens,
            timeout_seconds=args.timeout_seconds, delay_seconds=args.inter_request_delay_seconds,
            maximum_requests=args.max_model_requests_per_condition,
            maximum_total_tokens=args.max_total_tokens_per_condition, seed=args.seed,
            run_prefix=args.run_prefix)
        print(canonical_json({k: v for k, v in summary.items() if k not in {'results', 'execution_provenance'}}))
        return 0 if summary['status'] == 'COMPLETED' else 2
    except Exception as exc:  # noqa: BLE001 - persist each isolated failure safely
        print(canonical_json({'status': 'FAILED', 'error': _safe_error(exc, api_key)}), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
