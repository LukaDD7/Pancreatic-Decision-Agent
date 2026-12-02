from __future__ import annotations

from pancreatic_agent.contracts.pdac_v21.common import ActorType
from pancreatic_agent.contracts.pdac_v21.experiments import LocalRepairAttempt
from pancreatic_agent.sequential.contracts import seal
from pancreatic_agent.sequential.critic import require_supported_verification
from pancreatic_agent.sequential.decision import build_decision
from pancreatic_agent.sequential.repair import (
    IndependentRepairEvaluation,
    apply_local_repair,
    evaluate_local_repair,
    patch_json_value,
)
from pancreatic_agent.sequential.replay import object_ref


def execute_supported_quote_repair(runner, original, claim, verification, *, verifier_ref):
    """Repair one independently supported quote, lock other fields, and call Decision."""
    require_supported_verification(claim, verification, permitted_verifier_refs=(verifier_ref,),
                                   require_blinded_verifier=True)
    if (claim.patient_id != original.patient_id or original.patient_id != runner.settings.patient_id
            or claim.episode_id != original.episode_id or original.episode_id != runner.settings.episode_id):
        raise ValueError('LOCAL_REPAIR_PATIENT_OR_EPISODE_BINDING_MISMATCH')
    if claim.defect_type != 'QUOTE_NOT_VERBATIM' or not claim.field_path.endswith('/exact_quote'):
        raise ValueError('LOCAL_QUOTE_REPAIR_REQUIRES_VERIFIED_QUOTE_LEAF')
    release, packet, bundle = runner._replay(original.checkpoint_ref.artifact_id, None, None)
    if original.run_id != runner.settings.run_id:
        raise ValueError('LOCAL_REPAIR_RUN_BINDING_MISMATCH')
    parts = claim.field_path.split('/')
    if len(parts) != 4 or parts[1] != 'evidence' or not parts[2].isdigit():
        raise ValueError('LOCAL_QUOTE_REPAIR_REQUIRES_EVIDENCE_QUOTE_LEAF')
    position = int(parts[2])
    if position >= len(original.evidence):
        raise ValueError('LOCAL_REPAIR_EVIDENCE_POSITION_NOT_FOUND')
    if original.checkpoint_ref != release.checkpoint_ref or original.input_packet_hash != packet['packet_sha256']:
        raise ValueError('LOCAL_REPAIR_FIXED_SOURCE_BINDING_MISMATCH')
    permitted_subjects = {object_ref(item) for item in runner.harness.get_transitions(original.episode_id)
                          if item.to_checkpoint_ref == original.checkpoint_ref}
    if claim.subject_ref != original.checkpoint_ref and claim.subject_ref not in permitted_subjects:
        raise ValueError('LOCAL_REPAIR_FEEDBACK_SUBJECT_NOT_CURRENT_CP_OR_TRANSITION')
    evidence = original.evidence[position]
    if claim.subject_object_id != evidence.model_evidence_id:
        raise ValueError('LOCAL_REPAIR_CLAIM_OBJECT_MISMATCH')
    runner.repository.ensure_run(runner.settings.run_id, runner.settings.patient_id, 'D_evo',
                                 max_model_requests=runner.settings.max_model_requests)
    runner._authorize_run([original.checkpoint_ref.artifact_id])
    memory_request = runner._request('MEMORY', release.checkpoint_ref.artifact_id,
                                     bundle, packet, None, None)
    quote_request = runner._quote_repair_request(
        memory_request, {'evidence': [evidence.model_dump(mode='json')]}, claim.claim_id, 1)
    quote_call = runner._call(quote_request)
    corrected = runner._apply_quote_repair(
        {'evidence': [evidence.model_dump(mode='json')]}, quote_call.parsed_json,
        {item.citation_id: item.exact_quote for item in release.permitted_citations})
    patch = ((claim.field_path, patch_json_value(corrected['evidence'][0]['exact_quote'])),)
    repair_time = runner.clock()
    producer = runner._producer(ActorType.PROGRAM, 'verified-local-quote-repair')
    result = apply_local_repair(original, release, claim, verification,
        allowed_field_paths=(claim.field_path,), patch=patch, permitted_verifier_refs=(verifier_ref,),
        require_blinded_verifier=True, producer=producer, created_at=repair_time)
    runner._store(result.repaired, result.repaired.object_id, result.repaired.revision_id)
    request = runner._request('DECISION', release.checkpoint_ref.artifact_id,
                              bundle, packet, result.repaired, None)
    call = runner._call(request)
    decision = build_decision(bundle, result.repaired, call.parsed_json,
        raw_output_ref=runner._raw_output(call),
        producer=runner._producer(ActorType.MODEL, 'local-repair-downstream-decision'), created_at=runner.clock())
    if decision.completeness_receipt.status != 'PASS':
        raise ValueError('LOCAL_REPAIR_DOWNSTREAM_DECISION_INCOMPLETE')
    runner._store(decision.plan, decision.plan.object_id, decision.plan.revision_id)
    for item in decision.commitments:
        runner._store(item, item.object_id, item.revision_id)
    citation = next(item for item in release.permitted_citations
                    if item.citation_id == evidence.permitted_citation_id)
    repaired_evidence = result.repaired.evidence[position]
    corrected_predicate = (bool(repaired_evidence.exact_quote)
                           and repaired_evidence.exact_quote in citation.exact_quote)
    evaluation_ref = runner._store({
        'evaluation_actor': 'independent-literal-post-repair-check',
        'original_memory_ref': object_ref(original).model_dump(mode='json'),
        'repaired_memory_ref': object_ref(result.repaired).model_dump(mode='json'),
        'defect_corrected': corrected_predicate, 'unchanged_content_sha256': result.unchanged_content_sha256,
        'decision_schema_and_completeness': decision.completeness_receipt.model_dump(mode='json'),
        'acceptable_plan_preserved': None, 'clinical_reference_ref': None,
    }, 'LOCAL-REPAIR-TECHNICAL-EVALUATION-' + runner.settings.run_id)
    config_ref = runner._store({'input_packet_sha256': packet['packet_sha256'],
        'max_model_requests': runner.settings.max_model_requests,
        'model': runner.settings.model, 'clinical_evaluation_available': False},
        'LOCAL-REPAIR-CONFIG-' + runner.settings.run_id)
    attempt = seal(LocalRepairAttempt(
        object_id='LOCAL-REPAIR-' + runner.settings.run_id, revision_id='1', parent_revision_id=None,
        created_at=repair_time, producer=producer, input_bindings=(), patient_id=original.patient_id,
        verification_ref=object_ref(verification), original_output_ref=object_ref(original),
        allowed_field_paths=(claim.field_path,), patch=patch,
        unchanged_content_sha256=result.unchanged_content_sha256, fixed_input_ref=object_ref(release),
        rerun_config_ref=config_ref, repaired_output_ref=object_ref(result.repaired),
        independent_evaluation_ref=evaluation_ref, defect_corrected=corrected_predicate,
        acceptable_plan_preserved=None, data_origin=original.data_origin))
    outcome = evaluate_local_repair(attempt, original, release, claim, verification,
        permitted_verifier_refs=(verifier_ref,), require_blinded_verifier=True,
        evaluation=IndependentRepairEvaluation(evaluation_ref=evaluation_ref,
            evaluator_actor_id='independent-literal-post-repair-check', evaluator_actor_type=ActorType.PROGRAM,
            defect_corrected=corrected_predicate, acceptable_plan_preserved=None, plan_reference_ref=None))
    runner._store(attempt, attempt.object_id, attempt.revision_id)
    return {'status': outcome.status, 'defect_corrected': corrected_predicate,
            'clinical_success_claim_permitted': outcome.clinical_success_claim_permitted,
            'acceptable_plan_preserved': None, 'downstream_decision_completeness': 'PASS',
            'original_memory_ref': object_ref(original).model_dump(mode='json'),
            'repaired_memory_ref': object_ref(result.repaired).model_dump(mode='json'),
            'new_decision_ref': object_ref(decision.plan).model_dump(mode='json'),
            'repair_attempt_ref': object_ref(attempt).model_dump(mode='json'),
            'unchanged_content_sha256': result.unchanged_content_sha256,
            'actual_new_provider_calls': 2,
            'usage': {field: sum(getattr(item.usage, field) for item in (quote_call, call))
                      if all(getattr(item.usage, field) is not None for item in (quote_call, call)) else None
                      for field in ('prompt_tokens', 'completion_tokens', 'total_tokens')},
            'request_sha256': [item.request_sha256 for item in (quote_call, call)],
            'provider_request_ids': [item.provider_request_id for item in (quote_call, call)],
            'fixed_permitted_input_sha256': packet['packet_sha256']}
