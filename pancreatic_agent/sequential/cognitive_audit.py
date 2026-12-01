from __future__ import annotations

import json
from collections import Counter

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef

from .belief_state import BELIEF_STATE_POLICY
from .cognitive_commitments import bind_commitment, inspect_commitment, project_commitment
from .cognitive_episode import DECISION_WIRE_V2, OPERATION_WIRE_V1, OPERATION_WIRE_V2
from .cognitive_operations import (
    SourcePermissions,
    artifact_ref,
    ambiguous_quote_choices,
    apply_operations,
    bind_quote_occurrences,
    prior_memory_body,
    read_revisions,
    source_handle,
    source_segments,
    working_memory,
)
from .contracts import canonical_sha256, verify_sealed
from .decision import build_decision
from .replay import object_ref, prepare_replay
from .transitions import operation_transition_changes


class CognitiveAuditError(ValueError):
    pass


def _require(condition, code):
    if not condition:
        raise CognitiveAuditError(code)


def verify_operation_checkpoint(harness, before, after, artifacts, decision_access, *, transition=None):
    """Rebuild the operation transaction and check what actually went over the wire."""
    for value in (after.release, after.replay, after.memory, after.plan, *after.commitments):
        verify_sealed(value)
    previous = before.memory if before else None
    cp = after.memory.checkpoint_ref.artifact_id
    release, packet = harness.development_release(cp)
    _require(after.release == release and after.packet == packet and after.plan.memory_ref == object_ref(after.memory),
             'AUDIT_FIXED_RELEASE_OR_MEMORY_CHANGED')
    scope = SourcePermissions(release, harness.get_snapshot(cp)['snapshot'], harness.evidence_ledger(after.memory.patient_id))
    policy = after.memory.memory_policy_version
    typed = policy == BELIEF_STATE_POLICY
    old_revisions, revisions = (read_revisions(memory, artifacts.read) for memory in (previous, after.memory))
    projected = working_memory(after.memory, revisions, scope,
        reassessments={item.current_object_id: item.update_type for item in after.memory.update_log}, typed=typed)
    prior = working_memory(previous, old_revisions, scope,
        reassessments={item.current_object_id: item.update_type for item in previous.update_log} if previous else {}, typed=typed)
    previous_body = prior_memory_body(previous, old_revisions, prior, typed=typed)
    aliases = {f'SRC-{index:04d}': item for index, item in enumerate(source_segments(release.permitted_citations), 1)}
    sources = [{'citation_id': key, 'source_identity': source_handle(item.source_id), 'source_version': item.source_version,
                'start': item.start, 'end': item.end, 'exact_quote': item.exact_quote} for key, item in aliases.items()]
    expected_history = []
    for item in before.commitments if before else ():
        deps = inspect_commitment(item, after.memory, revisions, projected.ids, artifacts.read)
        row = project_commitment(item, deps)
        if row:
            expected_history.append(row)
    execution = after.operation_execution
    execution_ref = ArtifactRef.model_validate(execution['execution_ref'])
    _require(json.loads(artifacts.read(execution_ref)) == {key: val for key, val in execution.items() if key != 'execution_ref'},
             'AUDIT_OPERATION_EXECUTION_ARTIFACT_MISMATCH')
    proposal_ref = ArtifactRef.model_validate(execution['proposal_ref'])
    _require(json.loads(artifacts.read(proposal_ref)) == execution['proposal'] and after.memory.raw_output_ref == proposal_ref,
             'AUDIT_RAW_OPERATIONS_BINDING_MISMATCH')
    locator = execution.get('locator_repair')
    effective = locator['effective_proposal'] if locator else execution['proposal']
    rebuild = apply_operations(previous, old_revisions, effective, scope=scope, aliases=aliases,
                               run_id=after.memory.run_id, policy=policy)
    _require(rebuild.revisions == revisions and rebuild.update_log == after.memory.update_log
             and list(rebuild.changes) == execution['changes']
             and (after.memory.evidence, after.memory.beliefs, after.memory.uncertainties) == tuple(rebuild.components.values()),
             'AUDIT_EXECUTION_DIFFERS_FROM_SEALED_MEMORY')
    operation_transition_changes(previous, after.memory, execution)
    task_keys = {'management_goal', 'assessment_purpose', 'time_boundary', 'time_boundary_raw',
                 'time_boundary_status', 'time_boundary_precision', 'task_scope', 'task_next_key_step'}
    task = {key: packet['task'][key] for key in task_keys}
    memory_requests, decision_requests, locator_calls = [], [], {}
    _require(len(after.calls) == len(after.requests), 'AUDIT_PROVIDER_REQUEST_RECEIPTS_MISSING')
    for request, call in zip(after.requests, after.calls, strict=True):
        _require(call.request_id == request.request_id and call.request_sha256 == canonical_sha256(request.model_dump(mode='json'))
                 and not request.tools and not call.cache_hit and call.provider_invocation_occurred,
                 'AUDIT_ACTUAL_WIRE_OR_PROVIDER_BINDING_MISMATCH')
        visible = json.loads(request.messages[1].content)
        if request.output_contract == 'PDAC21_OPERATION_LOCATOR_REPAIR_V1':
            choices = ambiguous_quote_choices(memory_requests[-1].parsed_json, aliases, typed=typed)
            _require(choices and visible == {'ambiguous_quotes': choices}, 'AUDIT_LOCATOR_SCOPE_CHANGED')
            locator_calls[request.request_id] = call
            continue
        _require(visible.get('task') == task, 'AUDIT_UNEXPECTED_TASK_INPUT')
        if request.output_contract == (OPERATION_WIRE_V2 if typed else OPERATION_WIRE_V1):
            _require(visible == {'task': task, 'permitted_citations': sources, 'previous_memory': previous_body},
                     'AUDIT_MEMORY_REQUEST_HAS_UNAUTHORIZED_CONTENT')
            memory_requests.append(call)
        elif request.output_contract == (DECISION_WIRE_V2 if typed else 'PDAC21_DECISION_CANDIDATE_V1'):
            expected = {'task': task, 'action_space': packet['action_space'], 'current_memory': projected.body,
                        'condition_commitments': expected_history,
                        'occupied_commitment_ids': [item.commitment_id for item in before.commitments] if before else []}
            if typed and before:
                expected['occupied_commitment_ids'].extend(before.plan.retired_commitment_ids)
            if decision_access == 'AUGMENTED':
                expected['permitted_citations'] = sources
            _require(visible == expected, 'AUDIT_DECISION_REQUEST_HAS_UNAUTHORIZED_CONTENT')
            decision_requests.append(call)
        else:
            raise CognitiveAuditError('AUDIT_UNEXPECTED_MODEL_STAGE')
    _require(memory_requests and decision_requests and memory_requests[-1].parsed_json == execution['proposal']
             and memory_requests[-1].raw_content_sha256 == proposal_ref.sha256
             and decision_requests[-1].raw_content_sha256 == after.plan.raw_output_ref.sha256,
             'AUDIT_LOCKED_OUTPUT_DOES_NOT_MATCH_PROVIDER_RESPONSE')
    if typed and (before is None or transition is not None):
        replay = prepare_replay(after.replay, release, packet_sha256=packet['packet_sha256'], previous_memory=previous,
                                previous_decision=before.plan if before else None,
                                commitments=before.commitments if before else (), transition=transition)
        memory_artifact = artifact_ref(after.memory.object_id, after.memory.revision_id, after.memory.model_dump(mode='json'))
        _require(json.loads(artifacts.read(memory_artifact)) == after.memory.model_dump(mode='json'), 'AUDIT_MEMORY_ARTIFACT_MISMATCH')
        rebuilt = build_decision(replay, after.memory, decision_requests[-1].parsed_json, raw_output_ref=after.plan.raw_output_ref,
            producer=after.plan.producer, created_at=after.plan.created_at, visible_memory_ids=projected.ids,
            visible_commitment_ids=frozenset(row['commitment_id'] for row in expected_history),
            belief_revisions={key: revisions[key].ref() for key in projected.ids if revisions[key].component == 'B'},
            bind_commitment=lambda item: bind_commitment(item, memory_artifact, revisions, projected.ids,
                                                          typed=True, mediated=decision_access == 'MEDIATED'))
        _require(rebuilt.plan == after.plan and rebuilt.commitments == after.commitments, 'AUDIT_DECISION_EXECUTION_DIFFERS')
    if locator:
        locator_call = locator_calls[locator['request_id']]
        locator_ref = ArtifactRef.model_validate(locator['raw_locator_ref'])
        _require(locator_call.raw_content_sha256 == locator_ref.sha256
                 and json.loads(artifacts.read(locator_ref)) == locator_call.parsed_json
                 and bind_quote_occurrences(execution['proposal'], locator_call.parsed_json,
                     ambiguous_quote_choices(execution['proposal'], aliases, typed=typed)) == effective,
                 'AUDIT_LOCATOR_CHANGED_CLINICAL_OPERATION')
    for failure in execution['operation_attempts']:
        ref = ArtifactRef.model_validate(failure['ref'])
        _require(json.loads(artifacts.read(ref)) == {key: val for key, val in failure.items() if key != 'ref'}
                 and any(call.request_id == failure['request_id'] for call in (*memory_requests, *locator_calls.values())),
                 'AUDIT_OPERATION_REJECTION_MISSING')
    _require(len(after.condition_assessments) == len(after.commitments), 'AUDIT_COMMITMENT_ASSESSMENT_INCOMPLETE')
    commitments = {object_ref(item).sha256: item for item in after.commitments}
    for row in after.condition_assessments:
        assessment = row['assessment']
        item = commitments[assessment['commitment_ref']['sha256']]
        _require(row['dependencies'] == inspect_commitment(item, after.memory, revisions, projected.ids, artifacts.read)
                 and assessment['status'] == 'UNDETERMINED', 'AUDIT_COMMITMENT_ASSESSMENT_CHANGED')
    return {'checkpoint_id': cp, 'status': 'PASS', 'memory_requests': len(memory_requests),
            'decision_requests': len(decision_requests), 'locator_repair_requests': len(locator_calls), 'permission_withholding': dict(Counter(prior.redactions.values())),
            'operation_counts': dict(Counter(row['operation'] for row in execution['changes'] if row['status'] == 'APPLIED')),
            'pending_count': sum(row['status'] == 'REVIEW_REQUIRED' for row in execution['changes']),
            'exact_reference_count': sum(row['status'] == 'EXACT_EXISTING_REFERENCE' for row in execution['changes']),
            'not_reassessed_count': len(execution['not_reassessed']), 'commitment_count': len(after.commitments)}
