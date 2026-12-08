from __future__ import annotations

import json
import re
from collections import Counter

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef

from .belief_state import BELIEF_STATE_POLICY
from .cognitive_commitments import bind_commitment, inspect_commitment, project_commitment
from .cognitive_episode import DECISION_WIRE_V2, OPERATION_WIRE_V1, OPERATION_WIRE_V2
from .cognitive_operations import (
    OperationError,
    SourcePermissions,
    UNSCOPED_REFRESH_PROJECTION,
    WITHHELD_SCOPE_PROJECTION,
    artifact_ref,
    ambiguous_quote_choices,
    apply_operations,
    bind_quote_occurrences,
    bind_operation_repair,
    operation_repair_scope,
    prior_memory_body,
    read_revisions,
    source_handle,
    source_segments,
    working_memory,
)
from .contracts import canonical_sha256, verify_sealed
from .decision import build_decision
from .evidence_chronology import separate_assessments
from .historical_evidence import CHRONOLOGY_TOOL_PROFILE, HISTORICAL_PROFILE, HistoricalDialogue, HistoricalEvidence
from .operation_repair_input import (
    FIELD_REPAIR_WIRE, PREMISE_ERRORS, PREMISE_REPAIR_PROMPT, PREMISE_REPAIR_WIRE, QUOTE_ERRORS,
    QUOTE_REPAIR_PROMPT, QUOTE_REPAIR_WIRE, REFERENCE_REPAIR_PROMPT, REFERENCE_REPAIR_WIRE, field_repair_input,
    quote_repair_input, reference_repair_input, retrieved_quotes,
)
from .memory_skills import SKILL_TOOL_NAME, SkillBank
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
    execution = after.operation_execution
    projection = execution.get('withheld_scope_projection')
    _require(projection is None or (typed and projection in {WITHHELD_SCOPE_PROJECTION, UNSCOPED_REFRESH_PROJECTION}),
             'AUDIT_UNKNOWN_WITHHELD_SCOPE_PROJECTION')
    previous_body = prior_memory_body(previous, old_revisions, prior, typed=typed, withheld_scope_projection=projection)
    aliases = {f'SRC-{index:04d}': item for index, item in enumerate(source_segments(release.permitted_citations), 1)}
    sources = [{'citation_id': key, 'source_identity': source_handle(item.source_id), 'source_version': item.source_version,
                'start': item.start, 'end': item.end, 'exact_quote': item.exact_quote} for key, item in aliases.items()]
    expected_history = []
    for item in before.commitments if before else ():
        deps = inspect_commitment(item, after.memory, revisions, projected.ids, artifacts.read)
        row = project_commitment(item, deps)
        if row:
            expected_history.append(row)
    quote_layout_policy = execution.get('quote_layout_policy')
    execution_ref = ArtifactRef.model_validate(execution['execution_ref'])
    _require(json.loads(artifacts.read(execution_ref)) == {key: val for key, val in execution.items() if key != 'execution_ref'},
             'AUDIT_OPERATION_EXECUTION_ARTIFACT_MISMATCH')
    proposal_ref = ArtifactRef.model_validate(execution['proposal_ref'])
    _require(json.loads(artifacts.read(proposal_ref)) == execution['proposal'] and after.memory.raw_output_ref == proposal_ref,
             'AUDIT_RAW_OPERATIONS_BINDING_MISMATCH')
    history_execution = execution.get('historical_retrieval')
    history = None
    history_refs = iter(())
    skills = None
    if history_execution is not None:
        profile = history_execution['profile']
        _require(typed and profile in (HISTORICAL_PROFILE, CHRONOLOGY_TOOL_PROFILE), 'AUDIT_HISTORY_PROFILE_MISMATCH')
        expected_fields = {'profile', 'call_refs'}
        focused = history_execution.get('focused_dialogue') is True
        if focused:
            expected_fields.add('focused_dialogue')
        if profile == CHRONOLOGY_TOOL_PROFILE:
            expected_fields.add('skill_bank_ref')
            ref = ArtifactRef.model_validate(history_execution['skill_bank_ref'])
            bank = SkillBank.model_validate_json(artifacts.read(ref), strict=True)
            _require(ref == artifact_ref('MEMORY-SKILL-BANK-' + ref.sha256[:24], '1', bank.model_dump(mode='json')),
                     'AUDIT_SKILL_BANK_REFERENCE_MISMATCH')
            skills = bank.discover('MEMORY', has_previous_memory=previous is not None)
        _require(set(history_execution) == expected_fields and ('evidence_chronology' in execution) == (skills is not None),
                 'AUDIT_HISTORY_PROFILE_MISMATCH')
        history = HistoricalDialogue(HistoricalEvidence(harness, scope, after.memory.episode_id),
                                     skills=skills, focused=focused)
        history_refs = iter(history_execution['call_refs'])
    memory_contract = history.output_contract if history else OPERATION_WIRE_V2 if typed else OPERATION_WIRE_V1

    def legacy_proposal(value):
        return separate_assessments(value)[0] if skills is not None else value

    def locator_aliases():
        return {**aliases, **{key: value.citation for key, value in history.citations.items()}} if history else aliases

    task_keys = {'management_goal', 'assessment_purpose', 'time_boundary', 'time_boundary_raw',
                 'time_boundary_status', 'time_boundary_precision', 'task_scope', 'task_next_key_step'}
    task = {key: packet['task'][key] for key in task_keys}
    memory_requests, decision_requests, locator_calls = [], [], {}
    field_calls = {}
    local_rejections = []
    rejections = {row['request_id']: row['code'] for row in execution['operation_attempts']}
    tentative = None
    permitted_context = None
    history_call_count = skill_call_count = 0
    _require(len(after.calls) == len(after.requests), 'AUDIT_PROVIDER_REQUEST_RECEIPTS_MISSING')
    for request, call in zip(after.requests, after.calls, strict=True):
        _require(call.request_id == request.request_id and call.request_sha256 == canonical_sha256(request.model_dump(mode='json'))
                 and not call.cache_hit and call.provider_invocation_occurred,
                 'AUDIT_ACTUAL_WIRE_OR_PROVIDER_BINDING_MISMATCH')
        _require(tuple(msg.role for msg in request.messages[:2]) == ('system', 'user')
                 and all(not msg.tool_call_id and not msg.name for msg in request.messages[:2]),
                 'AUDIT_UNEXPECTED_REQUEST_ENVELOPE')
        if history and request.output_contract == memory_contract:
            try:
                history.authorize(request)
            except OperationError as exc:
                raise CognitiveAuditError('AUDIT_HISTORY_REQUEST_OUTSIDE_WHITELIST') from exc
        else:
            _require(len(request.messages) == 2 and not request.tools and request.tool_choice is None
                     and not call.tool_calls and call.status != 'TOOL_CALLS', 'AUDIT_TOOL_OUTSIDE_MEMORY_WHITELIST')
        visible = json.loads(request.messages[1].content)
        if request.output_contract == 'PDAC21_OPERATION_LOCATOR_REPAIR_V1':
            choices = ambiguous_quote_choices(legacy_proposal(memory_requests[-1].parsed_json), locator_aliases(), typed=typed)
            _require(choices and visible == {'ambiguous_quotes': choices}, 'AUDIT_LOCATOR_SCOPE_CHANGED')
            locator_calls[request.request_id] = call
            try:
                tentative = bind_quote_occurrences(tentative, call.parsed_json, choices)
            except OperationError:
                pass  # Rejected responses are checked against their own immutable receipt below.
            continue
        if request.output_contract in {FIELD_REPAIR_WIRE, PREMISE_REPAIR_WIRE, REFERENCE_REPAIR_WIRE, QUOTE_REPAIR_WIRE}:
            try:
                apply_operations(previous, old_revisions, legacy_proposal(tentative), scope=scope, aliases=aliases,
                                 historical_aliases=history.citations if history else None, run_id=after.memory.run_id,
                                 policy=policy, quote_layout_policy=quote_layout_policy)
            except OperationError as error:
                repair_scope = operation_repair_scope(tentative, error, old_revisions)
                _require(repair_scope is not None, 'AUDIT_NONLOCAL_REPAIR')
                premise_repair = request.output_contract == PREMISE_REPAIR_WIRE
                if premise_repair:
                    _require(error.code in PREMISE_ERRORS
                             and request.messages[0].content == PREMISE_REPAIR_PROMPT, 'AUDIT_PREMISE_REPAIR_CONTRACT_CHANGED')
                feedback = ({'attempt': len(local_rejections), 'code': local_rejections[-1]}
                            if local_rejections else None)
                if request.output_contract == REFERENCE_REPAIR_WIRE:
                    _require(error.code in PREMISE_ERRORS and request.messages[0].content == REFERENCE_REPAIR_PROMPT,
                             'AUDIT_PREMISE_REPAIR_CONTRACT_CHANGED')
                    expected = reference_repair_input(tentative, repair_scope, error, permitted_context, feedback)
                elif request.output_contract == QUOTE_REPAIR_WIRE:
                    _require(history and history.focused and error.code in QUOTE_ERRORS
                             and request.messages[0].content == QUOTE_REPAIR_PROMPT, 'AUDIT_QUOTE_REPAIR_CONTRACT_CHANGED')
                    expected = quote_repair_input(tentative, repair_scope, error, permitted_context,
                                                  retrieved_quotes(history), feedback)
                else:
                    expected = field_repair_input(tentative, repair_scope, error, permitted_context,
                                                  retrieved_quotes(history), focused=bool(history and history.focused),
                                                  premise_repair=premise_repair)
                _require(visible == expected, 'AUDIT_FIELD_REPAIR_INPUT_CHANGED')
            else:
                raise CognitiveAuditError('AUDIT_UNNECESSARY_FIELD_REPAIR')
            field_calls[request.request_id] = call, repair_scope
            if request.request_id in rejections:
                local_rejections.append(rejections[request.request_id])
            try:
                tentative = bind_operation_repair(tentative, call.parsed_json, repair_scope)
            except OperationError:
                pass
            continue
        _require(visible.get('task') == task, 'AUDIT_UNEXPECTED_TASK_INPUT')
        if request.output_contract == memory_contract:
            local_rejections.clear()
            expected = {'task': task, 'permitted_citations': sources, 'previous_memory': previous_body}
            if skills is not None:
                expected['memory_skill_catalog'] = [skill.catalog_entry() for skill in skills]
            _require(visible == expected, 'AUDIT_MEMORY_REQUEST_HAS_UNAUTHORIZED_CONTENT')
            _require(not decision_requests, 'AUDIT_MEMORY_REQUEST_AFTER_DECISION')
            memory_requests.append(call)
            tentative = call.parsed_json
            permitted_context = visible
            if history:
                history.observe_terminal_failure(request, call)
            if history and call.status == 'TOOL_CALLS':
                try:
                    results = history.receive(request, call)
                except OperationError as exc:
                    _require(any(row['request_id'] == request.request_id and row['code'] == exc.code
                                 for row in execution['operation_attempts']), 'AUDIT_UNRECORDED_TOOL_REJECTION')
                    continue
                for index, result in enumerate(results, 1):
                    pointer = next(history_refs, None)
                    _require(pointer is not None, 'AUDIT_HISTORICAL_CALL_RECEIPT_MISSING')
                    ref = ArtifactRef.model_validate(pointer)
                    _require(ref.artifact_id == f'{call.invocation_id}-historical-tool-{index}', 'AUDIT_HISTORICAL_CALL_ID_MISMATCH')
                    recorded = json.loads(artifacts.read(ref))
                    when = recorded.pop('observed_at', None)
                    _require(isinstance(when, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})', when)
                             and recorded == {**result, 'checkpoint_ref': release.checkpoint_ref.model_dump(mode='json'),
                                 'request_id': request.request_id, 'invocation_id': call.invocation_id,
                                 'provider_usage': call.usage.model_dump(mode='json'), 'local_provider_calls': 0,
                                 'monetary_charge_status': 'NOT_REPORTED'}, 'AUDIT_HISTORICAL_CALL_RECEIPT_MISMATCH')
                    if result['tool_call']['function']['name'] == SKILL_TOOL_NAME:
                        skill_call_count += 1
                    else:
                        history_call_count += 1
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
    _require(next(history_refs, None) is None, 'AUDIT_UNMATCHED_HISTORICAL_CALL_RECEIPT')
    _require(memory_requests and decision_requests and memory_requests[-1].parsed_json == execution['proposal']
             and memory_requests[-1].raw_content_sha256 == proposal_ref.sha256
             and decision_requests[-1].raw_content_sha256 == after.plan.raw_output_ref.sha256,
             'AUDIT_LOCKED_OUTPUT_DOES_NOT_MATCH_PROVIDER_RESPONSE')
    field_repair = execution.get('field_repair', {})
    locator = execution.get('locator_repair') or field_repair.get('preceding_locator')
    effective = locator['effective_proposal'] if locator else execution['proposal']
    for patch in field_repair.get('patches', ()):
        call, authorized = field_calls[patch['request_id']]
        ref = ArtifactRef.model_validate(patch['response_ref'])
        _require(patch['scope'] == authorized and ref.sha256 == call.raw_content_sha256
                 and json.loads(artifacts.read(ref)) == call.parsed_json, 'AUDIT_FIELD_REPAIR_BINDING_CHANGED')
        effective = bind_operation_repair(effective, call.parsed_json, authorized)
    _require(effective == tentative and effective == field_repair.get('effective_proposal', effective),
             'AUDIT_REPAIR_CHAIN_MISMATCH')
    core, assessments, application, moves = (
        separate_assessments(effective) if skills is not None else (effective, {}, None, ()))
    rebuild = apply_operations(previous, old_revisions, core, scope=scope, aliases=aliases,
                               historical_aliases=history.citations if history else None, run_id=after.memory.run_id,
                               policy=policy, quote_layout_policy=quote_layout_policy)
    _require(list(rebuild.binding_moves) == execution.get('binding_moves', []), 'AUDIT_OPERATION_BINDING_CHANGED')
    _require(rebuild.revisions == revisions and rebuild.update_log == after.memory.update_log
             and list(rebuild.changes) == execution['changes']
             and (after.memory.evidence, after.memory.beliefs, after.memory.uncertainties) == tuple(rebuild.components.values()),
             'AUDIT_EXECUTION_DIFFERS_FROM_SEALED_MEMORY')
    if skills is not None:
        expected = history.chronology_receipt(rebuild, assessments, application, previous, old_revisions, aliases, moves=moves)
        _require(expected == execution['evidence_chronology'], 'AUDIT_EVIDENCE_CHRONOLOGY_CHANGED')
    operation_transition_changes(previous, after.memory, execution)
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
                     ambiguous_quote_choices(legacy_proposal(execution['proposal']), locator_aliases(), typed=typed)) == locator['effective_proposal'],
                 'AUDIT_LOCATOR_CHANGED_CLINICAL_OPERATION')
    for failure in execution['operation_attempts']:
        ref = ArtifactRef.model_validate(failure['ref'])
        _require(json.loads(artifacts.read(ref)) == {key: val for key, val in failure.items() if key != 'ref'}
                 and any(call.request_id == failure['request_id'] for call in (*memory_requests, *locator_calls.values(), *(pair[0] for pair in field_calls.values()))),
                 'AUDIT_OPERATION_REJECTION_MISSING')
    _require(len(after.condition_assessments) == len(after.commitments), 'AUDIT_COMMITMENT_ASSESSMENT_INCOMPLETE')
    commitments = {object_ref(item).sha256: item for item in after.commitments}
    for row in after.condition_assessments:
        assessment = row['assessment']
        item = commitments[assessment['commitment_ref']['sha256']]
        _require(row['dependencies'] == inspect_commitment(item, after.memory, revisions, projected.ids, artifacts.read)
                 and assessment['status'] == 'UNDETERMINED', 'AUDIT_COMMITMENT_ASSESSMENT_CHANGED')
    return {'checkpoint_id': cp, 'status': 'PASS', 'memory_requests': len(memory_requests),
            **({'historical_tool_calls': history_call_count} if history else {}),
            **({'skill_load_attempts': skill_call_count, 'skill_loaded': history.loaded_skill_ref is not None} if skills is not None else {}),
            'decision_requests': len(decision_requests), 'locator_repair_requests': len(locator_calls), 'permission_withholding': dict(Counter(prior.redactions.values())),
            'operation_counts': dict(Counter(row['operation'] for row in execution['changes'] if row['status'] == 'APPLIED')),
            'pending_count': sum(row['status'] == 'REVIEW_REQUIRED' for row in execution['changes']),
            'exact_reference_count': sum(row['status'] == 'EXACT_EXISTING_REFERENCE' for row in execution['changes']),
            'not_reassessed_count': len(execution['not_reassessed']), 'commitment_count': len(after.commitments)}
