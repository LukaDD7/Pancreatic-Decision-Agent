from __future__ import annotations

import json
from dataclasses import dataclass

from pancreatic_agent.contracts.pdac_v21.common import ActorType, ModelMessage
from pancreatic_agent.contracts.pdac_v21.experiments import LocalRepairAttempt
from pancreatic_agent.contracts.pdac_v21.memory_decision import PatientMemorySnapshot

from .contracts import canonical_json, canonical_sha256, seal
from .episode_runner import model_usage
from .repair import (
    IndependentRepairEvaluation,
    apply_local_repair,
    evaluate_local_repair,
    patch_json_value,
    unchanged_repair_hash,
)
from .replay import object_ref
from .semantic_alignment import action_alignment, normalized_label
from .technical_feedback import scan, verify_finding


@dataclass(frozen=True)
class RepairCase:
    component: str
    memory: PatientMemorySnapshot
    origin: str
    finding: object
    base_request: object
    release: object
    packet: dict
    bundle: object
    previous_result: object
    original_plan: object


def controlled_probe(memory, release, component):
    wire = memory.model_dump(mode='json')
    if component == 'E':
        permitted = {item.citation_id for item in release.permitted_citations}
        index = next(i for i, item in enumerate(wire['evidence']) if item['permitted_citation_id'] in permitted)
        wire['evidence'][index]['exact_quote'] += '\n[CONTROLLED_QUOTE_MUTATION]'
        code, path = 'QUOTE_NOT_VERBATIM', f'/evidence/{index}/exact_quote'
    elif component == 'B':
        index = next((i for i, item in enumerate(wire['beliefs']) if item['support_evidence_ids']), 0)
        wire['beliefs'][index]['support_evidence_ids'].append('CONTROLLED_UNKNOWN_EVIDENCE_REF')
        code, path = 'UNKNOWN_EVIDENCE_REFERENCE', f'/beliefs/{index}/support_evidence_ids'
    elif component == 'U':
        index = next((i for i, item in enumerate(wire['uncertainties']) if item['status'] == 'RESOLVED'), 0)
        wire['uncertainties'][index]['status'] = 'RESOLVED'
        wire['uncertainties'][index]['blocking'] = 'YES'
        code, path = 'RESOLVED_UNCERTAINTY_BLOCKING', f'/uncertainties/{index}/blocking'
    else:
        raise ValueError('UNKNOWN_REPAIR_COMPONENT')
    wire.update(revision_id='CONTROL-' + canonical_sha256([memory.content_sha256, code])[:24],
                parent_revision_id=memory.revision_id, content_sha256=None)
    mutated = seal(PatientMemorySnapshot.model_validate_json(canonical_json(wire), strict=True))
    finding = next(item for item in scan(mutated, release) if (item.code, item.path) == (code, path))
    return mutated, finding


def _at(memory, path):
    _, group, index, field = path.split('/')
    return getattr(getattr(memory, group)[int(index)], field)


def _scope_note(case, finding):
    locked = case.memory
    fields = {path: _at(locked, path) for path in (finding.path, *finding.dependent_paths)}
    _, group, index, _ = finding.path.split('/')
    target = getattr(locked, group)[int(index)]
    evidence_ids = [item.model_evidence_id for item in locked.evidence]
    result = {'allowed_fields': fields, 'target': target.model_dump(mode='json'),
              'defect': finding.basis, 'existing_evidence_ids': evidence_ids}
    if group == 'evidence':
        result['source_catalog'] = [{'id': item.citation_id, 'text': item.exact_quote}
            for item in case.release.permitted_citations
            if finding.dependent_paths or item.citation_id == target.permitted_citation_id]
    return result


def _memory_request(runner, base, arm, *, body=None, note=''):
    system = ModelMessage(role='system', content=(base.messages[0].content + note if body is None else note))
    user = base.messages[1] if body is None else ModelMessage(role='user', content=canonical_json(body))
    return base.model_copy(update={'request_id': 'REQ-' + canonical_sha256(
        [runner.settings.run_id, base.request_id, arm, system.content, user.content])[:32],
        'messages': (system, user), 'output_contract': 'PDAC21_MEMORY_' + arm})


def _equivalent_control_target(case, candidate):
    _, group, index, _ = case.finding.path.split('/')
    target = getattr(case.memory, group)[int(index)]
    opposite = getattr(candidate, group)
    def key(item):
        if group == 'beliefs':
            return item.dimension, item.dictionary_version
        if group == 'uncertainties':
            return normalized_label(item.question)
        return item.permitted_citation_id, normalized_label(item.reported_clinical_object)
    matches = [i for i, item in enumerate(opposite) if key(item) == key(target)]
    return f'/{group}/{matches[0]}/' + case.finding.path.rsplit('/', 1)[1] if len(matches) == 1 else None


def run_repair_arm(runner, case, arm):
    runner.repository.ensure_run(runner.settings.run_id, runner.settings.patient_id, 'D_evo',
                                 max_model_requests=runner.settings.max_model_requests)
    runner._prior_result = case.previous_result
    cp_id = case.release.checkpoint_ref.artifact_id
    checkpoints = ([case.previous_result.release.checkpoint_ref.artifact_id] if case.previous_result else []) + [cp_id]
    runner._authorize_run(checkpoints, extra_contracts={"PDAC21_MEMORY_" + arm})
    finding = case.finding
    previous = case.bundle.previous_memory
    before = scan(case.memory, case.release, previous=previous)
    if finding not in before:
        raise ValueError('REPAIR_PROBE_WAS_NOT_PRESENT_IN_FIXED_INPUT')
    paths = (finding.path, *finding.dependent_paths)
    patch_result = None
    patch = ()
    verification = claim = None
    if arm == 'VERIFIED_LOCAL_REPAIR':
        claim, verification, verified = verify_finding(runner, case.memory, case.release, finding,
            origin=case.origin, condition='F2' if previous else 'F0', prior=previous)
        if verified is None:
            raise ValueError('LOCAL_REPAIR_DEFECT_NOT_INDEPENDENTLY_VERIFIED')
        request = _memory_request(runner, case.base_request, arm, body=_scope_note(case, verified), note=(
            'You are fixing one independently verified field defect in a locked memory snapshot. '
            'Return a JSON object with only a replacements object keyed by exact allowed JSON paths. '
            'Keep all permissible references that do not cause the defect. Only write listed cells. '
            'For an exact quote return a short unaltered contiguous substring from its own permitted source. '
            'For a resolved question with an internally contradictory blocking flag, correct only the flag.'))
        call = runner._call(request)
        body = call.parsed_json
        if set(body) != {'replacements'} or not isinstance(body['replacements'], dict):
            raise ValueError('LOCAL_REPAIR_RESPONSE_INVALID')
        patch = tuple((path, patch_json_value(value)) for path, value in body['replacements'].items())
        repair_time = runner.clock()
        producer = runner._producer(ActorType.PROGRAM, 'verified-ebu-local-repair')
        patch_result = apply_local_repair(case.memory, case.release, claim, verification,
            allowed_field_paths=paths, patch=patch, permitted_verifier_refs=(verification.verifier_ref,),
            require_blinded_verifier=True, producer=producer, created_at=repair_time, previous=previous)
        memory = patch_result.repaired
        target = finding.path
    else:
        if arm == 'ORIGINAL_RESAMPLING':
            request = case.base_request  # Exact original model configuration and messages, fresh isolated store.
        elif arm == 'ORDINARY_REFLECTION':
            original = case.memory.model_dump(mode='json', include={'evidence', 'beliefs', 'uncertainties', 'update_log'})
            body = json.loads(case.base_request.messages[1].content)
            alias_by_id = {cite.citation_id: alias for alias, cite in runner._citation_aliases(case.release).items()}
            original['evidence'] = [item for item in original['evidence'] if item['permitted_citation_id'] in alias_by_id]
            for item in original['evidence']:
                item['permitted_citation_id'] = alias_by_id[item['permitted_citation_id']]
            original['update_log'] = []
            body['draft_for_review'] = original
            request = _memory_request(runner, case.base_request, arm, body=body, note=(
                case.base_request.messages[0].content + '\nReflect on the draft using only the supplied packet. '
                'Check source quotes, evidence IDs, contradictions and whether the assessment needs revision. '
                'Return a complete replacement memory following the original output contract.'))
        else:
            raise ValueError('UNKNOWN_REPAIR_EXPERIMENT_ARM')
        call = runner._call(request)
        memory, _ = runner.memory_from_call(cp_id, case.bundle, call)
        target = _equivalent_control_target(case, memory)
    runner._store(memory, memory.object_id, memory.revision_id)
    after = scan(memory, case.release, previous=previous)
    corrected = None if target is None else not any(item.code == finding.code and item.path == target for item in after)
    touched = tuple(path for path, _ in patch)
    unchanged = None
    if touched:
        unchanged = unchanged_repair_hash(case.memory, touched) == unchanged_repair_hash(memory, touched)
    else:
        original = case.memory.model_dump(mode='json', include={'evidence', 'beliefs', 'uncertainties'})
        emitted = memory.model_dump(mode='json', include={'evidence', 'beliefs', 'uncertainties'})
        intact = 0
        compared = 0
        for group, entries in original.items():
            id_field = {'evidence': 'model_evidence_id', 'beliefs': 'belief_id', 'uncertainties': 'uncertainty_id'}[group]
            current = {item[id_field]: item for item in emitted[group]}
            _, target_group, pos, _ = finding.path.split('/')
            for index, item in enumerate(entries):
                if group == target_group and index == int(pos):
                    continue
                compared += 1
                intact += current.get(item[id_field]) == item
        unchanged = intact == compared
    result = {'arm': arm, 'origin': case.origin, 'target': finding.code, 'defect_corrected': corrected,
              'target_status': 'MATCHED' if target else 'ABSENT_OR_AMBIGUOUS',
              'non_target_intact': unchanged, 'new_technical_findings': sorted({item.code for item in after} -
                                                                              {item.code for item in before}),
              'plan_acceptability': 'UNKNOWN', 'input_packet_sha256': case.release.packet_ref.sha256,
              'replay_input_sha256': case.bundle.replay.exact_input_sha256,
              'prior_memory_ref': case.bundle.replay.previous_memory_ref.model_dump(mode='json') if previous else None,
              'prior_decision_ref': case.bundle.replay.previous_decision_ref.model_dump(mode='json') if previous else None,
              'prior_commitment_refs': [object_ref(item).model_dump(mode='json') for item in case.bundle.commitments],
              'fixed_model': runner.settings.model, 'config_sha256': runner.config_hash,
              'runtime_model': request.model, 'temperature': request.temperature,
              'patched_paths': list(touched)}
    try:
        decision, _, _ = runner.run_decision(cp_id, case.bundle, case.packet, memory)
        runner._store(decision.plan, decision.plan.object_id, decision.plan.revision_id)
        for commitment in decision.commitments:
            runner._store(commitment, commitment.object_id, commitment.revision_id)
        result['decision_change'] = {'old_mode': case.original_plan.mode.value,
            'new_mode': decision.plan.mode.value, 'action_changes': [row.status for row in action_alignment(
                case.original_plan.actions, decision.plan.actions) if row.status != 'KEPT'],
            'completeness': decision.completeness_receipt.status}
    except Exception as exc:
        result['decision_failure'] = {'type': type(exc).__name__, 'code': str(exc).split(':', 1)[0]}
    if patch_result and claim and verification:
        evaluation_ref = runner._store(result, 'REPAIR-INDEPENDENT-EVAL-' + claim.claim_id)
        config_ref = runner._store({'config_sha256': runner.config_hash}, 'REPAIR-FIXED-CONFIG-' + claim.claim_id)
        attempt = seal(LocalRepairAttempt(object_id='REPAIR-' + claim.claim_id, revision_id='1',
            parent_revision_id=None, created_at=repair_time, producer=producer, input_bindings=(),
            patient_id=case.memory.patient_id, verification_ref=object_ref(verification),
            original_output_ref=object_ref(case.memory), allowed_field_paths=paths, patch=patch,
            unchanged_content_sha256=patch_result.unchanged_content_sha256, fixed_input_ref=object_ref(case.release),
            rerun_config_ref=config_ref, repaired_output_ref=object_ref(memory), independent_evaluation_ref=evaluation_ref,
            defect_corrected=bool(corrected), acceptable_plan_preserved=None, data_origin=claim.data_origin))
        outcome = evaluate_local_repair(attempt, case.memory, case.release, claim, verification,
            permitted_verifier_refs=(verification.verifier_ref,), require_blinded_verifier=True, previous=previous,
            evaluation=IndependentRepairEvaluation(evaluation_ref, 'fixed-ebu-technical-repair-evaluator',
                ActorType.PROGRAM, bool(corrected), None, None))
        runner._store(attempt, attempt.object_id)
        result['repair_status'] = outcome.status
    result['resource_use'] = model_usage(runner._all_calls)
    return result


def execute_operation_local_repair(runner, frame, previous_frame, edge, claim, verification, *,
                                   allowed_field_paths, patch, permitted_verifier_refs):
    """Apply a verified leaf patch as a new revision in a separate same-CP branch."""
    from .cognitive_operations import OPERATION_POLICY, apply_operations, model_objects
    from .repair import RepairError, _pointer_tokens

    original = frame.memory
    if original.memory_policy_version != OPERATION_POLICY or frame.operation_execution is None:
        raise RepairError('LOCAL_OPERATION_REPAIR_REQUIRES_LOCKED_OPERATION_OUTPUT')
    cp_id = frame.replay.checkpoint_ref.artifact_id
    release, packet, bundle = runner._replay(cp_id, previous_frame, edge)
    if (release != frame.release or packet != frame.packet or frame.plan.memory_ref != object_ref(original)
            or frame.replay.exact_input_sha256 != bundle.replay.exact_input_sha256
            or claim.episode_id != original.episode_id
            or claim.subject_ref not in {frame.replay.checkpoint_ref, object_ref(edge) if edge else None}):
        raise RepairError('LOCAL_OPERATION_REPAIR_FIXED_INPUT_MISMATCH')
    producer = runner._producer(ActorType.PROGRAM, 'verified-operation-local-repair')
    repair_time = runner.clock()
    trial = apply_local_repair(original, release, claim, verification, allowed_field_paths=allowed_field_paths,
        patch=patch, permitted_verifier_refs=permitted_verifier_refs, require_blinded_verifier=True,
        producer=producer, created_at=repair_time, previous=bundle.previous_memory)
    positions = {_pointer_tokens(path)[:2] for path, _ in patch}
    if len(positions) != 1:
        raise RepairError('LOCAL_OPERATION_REPAIR_REQUIRES_ONE_OBJECT')
    field, index = next(iter(positions))
    original_item = getattr(original, field)[int(index)]
    trial_item = getattr(trial.repaired, field)[int(index)]
    identity, (component, _) = next((key, value) for key, value in model_objects(original).items() if value[1] is original_item)
    if claim.subject_object_id != identity:
        raise RepairError('LOCAL_OPERATION_REPAIR_SUBJECT_MISMATCH')
    revisions = runner._object_revisions(original)
    changes = {leaf: trial_item.model_dump(mode='json')[leaf] for _, _, leaf in map(_pointer_tokens, (path for path, _ in patch))}
    operation = 'REVISE'
    if component == 'U' and original_item.status != trial_item.status:
        if trial_item.status.value == 'RESOLVED':
            operation = 'RESOLVE'
        elif original_item.status.value == 'RESOLVED':
            operation = 'REOPEN'
    proposal = {'operations': [{'operation': operation, 'component': component, 'target': identity,
        'expected_revision': revisions[identity].revision_id, 'changes': changes,
        'reason': 'Local patch independently verified by ' + verification.object_id}]}
    applied = apply_operations(original, revisions, proposal, scope=runner._scope(release), policy=original.memory_policy_version,
                               aliases=runner._citation_aliases(release), run_id=original.run_id)
    if applied.components[component][int(index)] != trial_item or any(
            applied.revisions[key] != ref for key, ref in revisions.items() if key != identity):
        raise RepairError('LOCAL_OPERATION_REPAIR_EXECUTION_EXCEEDS_VERIFIED_PATCH')
    raw = runner._store({'proposal': proposal, 'verification_ref': object_ref(verification).model_dump(mode='json'),
                         'claim_ref': object_ref(claim).model_dump(mode='json')}, 'VERIFIED-OPERATION-PATCH-' + claim.claim_id)
    repaired, execution = runner._persist_applied_memory(cp_id, bundle, applied, raw, proposal, repair_parent=original)
    if unchanged_repair_hash(repaired, tuple(path for path, _ in patch)) != trial.unchanged_content_sha256:
        raise RepairError('LOCAL_OPERATION_REPAIR_NON_TARGET_CHANGE')
    return repaired, execution
