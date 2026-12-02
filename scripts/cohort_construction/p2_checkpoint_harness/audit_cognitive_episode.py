from __future__ import annotations

import argparse
import json
from dataclasses import replace
from pathlib import Path

from pancreatic_agent.contracts.pdac_v21.common import (
    ArtifactRef,
    ModelCallResult,
    ModelRequest,
)
from pancreatic_agent.contracts.pdac_v21.memory_decision import DecisionPlan
from pancreatic_agent.sequential.cognitive_audit import verify_operation_checkpoint
from pancreatic_agent.sequential.cognitive_operations import (
    SourcePermissions,
    read_revisions,
    source_handle,
    source_segments,
)
from pancreatic_agent.sequential.contracts import canonical_json, canonical_sha256
from pancreatic_agent.sequential.critic_execution import (
    DevelopmentCriticRunner,
    prepare_critic_case,
)
from pancreatic_agent.sequential.episode_runner import episode_schedule, model_usage
from pancreatic_agent.sequential.persistence import (
    ArtifactRepository,
    RunRepository,
    utc_now,
)
from pancreatic_agent.sequential.replay import object_ref
from pancreatic_agent.sequential.source_claim_verifier import (
    verify_literal_source_claim,
)
from pancreatic_agent.sequential.technical_feedback import scan
from scripts.cohort_construction.model_api import load_boyu_settings

from .run_development_transition import _load, _safe_error, _write_private
from .run_ebu_repair import _one, load_frame, persisted
from .run_longitudinal_development import load_case, new_adapter


def saved_calls(root, invocation_ids, *, result_revision="model-result"):
    for invocation in invocation_ids:
        call = ModelCallResult.model_validate_json(_one(root / invocation / result_revision).read_bytes(), strict=True)
        request = ModelRequest.model_validate_json(_one(root / call.request_id / '1').read_bytes(), strict=True)
        yield request, call


def _read_reference(artifacts, ref):
    return json.loads(artifacts.read(ArtifactRef.model_validate(ref)))


def episode_frames(harness, source, receipt, *, allow_trailing_calls=False):
    artifacts = ArtifactRepository(source / 'artifacts')
    calls = iter(saved_calls(artifacts.root, receipt['resource_use']['invocation_ids']))
    frames = []
    for row in receipt['checkpoints']:
        base = load_frame(harness, source, receipt['run_id'], row['checkpoint_id'])
        requests, results = [], []
        for request, call in calls:
            requests.append(request)
            results.append(call)
            if call.raw_content_sha256 == base.plan.raw_output_ref.sha256 and (
                    call.invocation_id + '-domain-raw' == base.plan.raw_output_ref.artifact_id):
                break
        else:
            raise ValueError('FINAL_DECISION_INVOCATION_NOT_FOUND')
        ref = row.get('operation_execution_ref')
        execution = {**_read_reference(artifacts, ref), 'execution_ref': ref} if ref else None
        assessments = tuple({**_read_reference(artifacts, item), 'assessment_ref': item}
                            for item in row.get('condition_assessment_refs', ()))
        frames.append(replace(base, requests=tuple(requests), calls=tuple(results), operation_execution=execution,
                              condition_assessments=assessments))
    if not allow_trailing_calls and next(calls, None) is not None:
        raise ValueError('UNEXPECTED_ADDITIONAL_EPISODE_INVOCATIONS')
    return tuple(frames)


def audit_decision_comparison(source, frames, comparison):
    current = next(frame for frame in frames if frame.replay.checkpoint_ref.artifact_id == comparison['checkpoint_id'])
    root = source / 'artifacts'
    memory_ref = object_ref(current.memory).model_dump(mode='json')
    opposite = persisted(root, comparison['counterfactual_plan_ref'], DecisionPlan)
    primary = current.requests[-1]
    if (comparison['memory_ref'] != memory_ref or opposite.memory_ref != current.plan.memory_ref
            or comparison['primary_plan_ref'] != object_ref(current.plan).model_dump(mode='json')
            or primary.request_id != comparison['primary_request_id']
            or current.calls[-1].invocation_id != comparison['primary_invocation_id']):
        raise ValueError('AUDIT_COMPARISON_FIXED_MEMORY_MISMATCH')
    raw = json.loads(primary.messages[1].content)
    primary_sources = raw.pop('permitted_citations', None)
    expected_h = [{'citation_id': f'SRC-{index:04d}', 'source_identity': source_handle(item.source_id),
        'source_version': item.source_version, 'start': item.start, 'end': item.end, 'exact_quote': item.exact_quote}
        for index, item in enumerate(source_segments(current.release.permitted_citations), 1)]
    left_augmented = comparison['primary_access'] == 'AUGMENTED'
    if (comparison['counterfactual_access'] != ('MEDIATED' if left_augmented else 'AUGMENTED')
            or primary_sources != (expected_h if left_augmented else None)):
        raise ValueError('AUDIT_COMPARISON_CONDITION_NOT_CROSSED')
    candidates = tuple(saved_calls(root, comparison['resource_use']['invocation_ids']))
    if not candidates or [req.request_id for req, _ in candidates] != comparison['counterfactual_request_ids']:
        raise ValueError('AUDIT_COMPARISON_RECEIPT_MISMATCH')
    for request, call in candidates:
        payload = json.loads(request.messages[1].content)
        if (payload.pop('permitted_citations', None) != (None if left_augmented else expected_h)
                or payload != raw or call.request_sha256 != canonical_sha256(request.model_dump(mode='json'))
                or not call.provider_invocation_occurred or call.cache_hit
                or request.model_dump(exclude={'messages', 'request_id'}) != primary.model_dump(exclude={'messages', 'request_id'})):
            raise ValueError('AUDIT_COMPARISON_CHANGED_NON_SOURCE_INPUT')
    primary_prompt = primary.messages[0].content.split('\nYour prior response failed')[0]
    if any(req.messages[0].content.split('\nYour prior response failed')[0] != primary_prompt for req, _ in candidates):
        raise ValueError('AUDIT_COMPARISON_PROMPT_CHANGED')
    if opposite.raw_output_ref.sha256 != candidates[-1][1].raw_content_sha256:
        raise ValueError('AUDIT_COMPARISON_RESPONSE_MISMATCH')
    return {'status': 'PASS', 'fixed_memory_ref': memory_ref, 'source_spans_available_to_augmented': len(expected_h)}


def audit_episode(migration, source, output, *, critic_checkpoint=None):
    receipt = _load(source / 'episode_receipt.json')
    provenance = _load(source / 'preflight.json')['execution_provenance']['execution']
    case_id = receipt['patient_id']
    harness, episode_id = load_case(migration, case_id)
    if receipt['episode_id'] != episode_id or receipt['memory_method'] != 'OPERATIONS':
        raise ValueError('AUDIT_REQUIRES_OPERATION_EPISODE')
    artifacts = ArtifactRepository(source / 'artifacts')
    frames = episode_frames(harness, source, receipt)
    schedule = episode_schedule(harness, case_id, episode_id).require_complete()
    by_cp = {frame.replay.checkpoint_ref.artifact_id: frame for frame in frames}
    rows = []
    for frame, (cp, parent, edge) in zip(frames, schedule):
        if frame.replay.checkpoint_ref.artifact_id != cp:
            raise ValueError('AUDIT_EPISODE_PREFIX_MISMATCH')
        prior = by_cp.get(parent)
        row = verify_operation_checkpoint(harness, prior, frame, artifacts, receipt['decision_access'], transition=edge)
        verified_history = None
        if frame.operation_execution.get('historical_retrieval'):
            scope = SourcePermissions(frame.release, harness.get_snapshot(cp)['snapshot'], harness.evidence_ledger(case_id))
            verified_history = {key: item.source for key, item in read_revisions(frame.memory, artifacts.read).items()
                                if item.source and item.source.historical_checkpoint_ref and scope.permits(item.source)}
        findings = scan(frame.memory, frame.release, previous=prior.memory if prior else None,
            previous_release=prior.release if prior else None, operation_execution=frame.operation_execution,
            observations=harness.citation_observations(case_id), ledger=harness.evidence_ledger(case_id),
            citation_catalog=harness.citation_catalog(case_id), task=harness.get_task(cp)['task'], commitments=frame.commitments,
            verified_historical_spans=verified_history)
        row['verifier_findings'] = [{**item.__dict__, 'defect_class': item.defect_class} for item in findings]
        rows.append(row)
    audit = {'status': 'PASS', 'checkpoints': rows, 'clinical_review_status': 'NOT_REVIEWED'}
    comparison = source / 'decision_comparison.json'
    if comparison.exists():
        audit['decision_factor_audit'] = audit_decision_comparison(source, frames, _load(comparison))
    _write_private(output / 'operation_audit.json', audit)
    if critic_checkpoint is not None:
        index = critic_checkpoint - 1
        if not 1 <= index < len(frames):
            raise ValueError('CRITIC_CHECKPOINT_REQUIRES_OBSERVED_PREDECESSOR')
        cp, parent, edge = schedule[index]
        before, after = by_cp[parent], by_cp[cp]
        case = prepare_critic_case(harness, edge, before, after, artifacts=artifacts)
        provider = load_boyu_settings()
        if receipt['model'] != provider.model or receipt['model_config']['provider_thinking'] != provider.thinking:
            raise ValueError('CRITIC_MODEL_CONFIGURATION_CHANGED')
        with_repo = RunRepository(output / 'critic.sqlite3', ArtifactRepository(output / 'critic_artifacts'))
        runner = DevelopmentCriticRunner(case, with_repo, new_adapter(provider), run_id=receipt['run_id'] + '-critic',
            condition='F2', model=provider.model, code_commit=provenance['git_head'], created_at=utc_now(),
            max_output_tokens=receipt['model_config']['max_output_tokens'], timeout_seconds=receipt['model_config']['timeout_seconds'])
        try:
            result, _, claims = runner.execute()
            if case.cognitive_v0:
                from pancreatic_agent.sequential.cognitive_verification import verify_cognitive_claims

                verified = verify_cognitive_claims(runner, case, claims, harness, before, after, artifacts)
                _write_private(output / 'critic_report.json', {'receipt': result, 'verifications': [
                    {'claim': claim.model_dump(mode='json'), 'status': record.status if record else 'PENDING',
                     'record': record.model_dump(mode='json') if record else None, 'method': method}
                    for claim, record, method in verified]})
                return audit
            feedback_index = next(index for index, req in enumerate(runner.requests)
                                  if req.output_contract == 'PDAC21_CRITIC_FEEDBACK_V1')
            locked = {object_ref(frame.memory): frame.memory.model_dump(mode='json') for frame in (before, after)}

            def read_source(ref):
                return locked[ref] if ref in locked else _read_reference(artifacts, ref.model_dump(mode='json'))

            verified = [verify_literal_source_claim(claim, runner.requests[feedback_index], runner.calls[feedback_index],
                         source_reader=read_source, code_commit=provenance['git_head'], created_at=utc_now()) for claim in claims]
            _write_private(output / 'critic_report.json', {'receipt': result,
                'verifications': [{'record': item.record.model_dump(mode='json') if item.record else None,
                                   'pending_reason': item.pending_reason} for item in verified],
                'claims': [item.model_dump(mode='json') for item in claims], 'resource_use': model_usage(runner.calls)})
        except Exception as exc:
            _write_private(output / 'critic_failure.json', {'error': _safe_error(exc, provider.api_key),
                                                          'resource_use': model_usage(runner.calls)})
            raise
        finally:
            with_repo.close()
    return audit


def main(argv=None):
    parser = argparse.ArgumentParser(description='Audit a sealed cognitive episode and optionally run an isolated development Critic.')
    parser.add_argument('--migration', type=Path, required=True)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--critic-checkpoint', type=int)
    args = parser.parse_args(argv)
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    try:
        result = audit_episode(args.migration, args.source, args.output, critic_checkpoint=args.critic_checkpoint)
    except Exception as exc:  # noqa: BLE001 - CLI preserves the private failure record.
        _write_private(args.output / 'audit_failure.json', {'error': _safe_error(exc, None)})
        print(canonical_json({'event': 'AUDIT_FAILED', 'error_type': type(exc).__name__}), flush=True)
        return 2
    print(canonical_json({'event': 'AUDIT_PASSED', 'checkpoints': len(result['checkpoints'])}), flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
