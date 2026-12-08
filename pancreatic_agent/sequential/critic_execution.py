from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from pancreatic_agent.contracts.pdac_v21.common import (
    ActorType,
    ArtifactRef,
    InvocationContext,
    ModelCallResult,
    ModelMessage,
    ModelRequest,
    Producer,
)
from pancreatic_agent.contracts.pdac_v21.experiments import (
    FeedbackClaim,
    FeedbackContentEntry,
    FeedbackInputManifest,
    FeedbackKind,
)
from pancreatic_agent.sequential.contracts import (
    canonical_json,
    canonical_sha256,
    seal,
    validate_object,
    verify_sealed,
)
from pancreatic_agent.sequential.development import _invoke_sync
from pancreatic_agent.sequential.belief_state import BELIEF_STATE_POLICY
from pancreatic_agent.sequential.cognitive_commitments import inspect_commitment, project_commitment
from pancreatic_agent.sequential.cognitive_operations import SourcePermissions, read_revisions, working_memory
from pancreatic_agent.sequential.feedback import (
    feedback_dedup_key,
    validate_feedback_claim,
    validate_feedback_pair,
)
from pancreatic_agent.sequential.model_gateway import (
    UnifiedModelGateway,
    expected_cache_namespace,
)
from pancreatic_agent.sequential.replay import object_ref
from pancreatic_agent.sequential.semantic_alignment import (
    action_alignment,
    commitment_diff,
    memory_alignment,
)
from pancreatic_agent.sequential.transitions import operation_transition_changes

CRITIC_POLICY = 'PDAC21_CRITIC_DEVELOPMENT_1'
OPERATION_CRITIC_TYPES = ('STRUCTURAL_OPERATION_FAILURE', 'EVIDENCE_OMISSION', 'COGNITIVE_UPDATE_UNSUPPORTED')
COGNITIVE_DEFECTS = {
    'EVIDENCE_OMISSION': 'A permitted source with decision relevance is missing from selected evidence.',
    'EVIDENCE_MISUNDERSTANDING': 'Incorrect interpretation of evidence content, time, subject or scope.',
    'UNSUPPORTED_BELIEF': 'The judgment is more specific or certain than its disclosed evidence supports.',
    'MISSED_REASSESSMENT': 'A material change warrants reconsidering an existing judgment or issue.',
    'UNJUSTIFIED_REVISION': 'The agent changed a prior judgment without adequate basis.',
    'UNCERTAINTY_FAILURE': 'A material question was omitted, closed prematurely, or should have been reopened.',
    'ERROR_PROPAGATION': 'An incorrect cognition persists across checkpoints or drives other cognition.',
    'COMMITMENT_MISALIGNMENT': 'Management intent, conditions or consequences conflict with current cognition or action.',
    'DECISION_MISUSE': 'Decision failed to use a material judgment that Memory made available.',
    'SOURCE_ALREADY_PERMITTED': 'An applied E ADD labeled NEW_OBSERVATION uses the same anchored source span already permitted at the previous checkpoint. Use this exact code only for this technical predicate, with both source atoms.',
    'STRUCTURAL_OPERATION_FAILURE': 'A rejected operation recorded by the executor. Keep these separate from clinical cognition.',
}
DEFECT_TYPES = (
    'QUOTE_NOT_VERBATIM', 'UNKNOWN_CITATION_ID', 'UNSUPPORTED_ASSERTION',
    'QUESTION_PREMATURELY_CLOSED', 'STATE_EVIDENCE_MISMATCH',
    'DECISION_EVIDENCE_MISMATCH', 'CONDITION_INCONSISTENCY', 'OTHER_REVIEW_REQUIRED',
)


class CriticExecutionError(ValueError):
    pass


@dataclass(frozen=True)
class CriticCase:
    patient_id: str
    episode_id: str
    transition_ref: ArtifactRef
    checkpoint_refs: dict[str, ArtifactRef]
    content: tuple[dict[str, Any], ...]
    alignment_rows: tuple[dict[str, Any], ...]
    data_origin: Any
    releases: tuple
    uses_operations: bool = False
    cognitive_v0: bool = False

    def entries(self):
        return tuple(FeedbackContentEntry(
            content_id=item['content_id'], content_type=item['content_type'],
            content_sha256=canonical_sha256(item['content']),
            source_ref=item['source_ref']) for item in self.content)

    def visible(self, *, current_only=False, sources_only=False):
        return [
            {key: value for key, value in item.items() if key not in {'parent_field_path'}}
            for item in self.content
            if (not current_only or (item['side'] == 'AFTER' and item['source_ref'] is not None))
            and (not sources_only or item['group'] in {'TASK', 'SOURCE'})
            and (not (current_only and self.cognitive_v0) or item['group'] not in {'OPERATION_EXECUTION', 'ENVIRONMENT_DELTA'})
            and (not (current_only and self.uses_operations and not self.cognitive_v0)
                 or item['group'] in {'TASK', 'SOURCE', 'PLAN', 'ACTION'})
        ]


def prepare_critic_case(harness, transition, before, after, *, artifacts=None) -> CriticCase:
    """Project permitted atoms once; F2 may add relations, never extra source content."""
    for checkpoint, expected in ((before, transition.from_checkpoint_ref),
                                 (after, transition.to_checkpoint_ref)):
        for value in (checkpoint.memory, checkpoint.plan, checkpoint.release):
            verify_sealed(value)
        if (checkpoint.memory.checkpoint_ref != expected or checkpoint.plan.checkpoint_ref != expected
                or checkpoint.release.checkpoint_ref != expected
                or checkpoint.memory.patient_id != transition.patient_id
                or checkpoint.plan.patient_id != transition.patient_id):
            raise CriticExecutionError('CRITIC_SOURCE_CHECKPOINT_BINDING_MISMATCH')
        release, packet = harness.development_release(expected.artifact_id)
        if checkpoint.release != release or checkpoint.memory.input_packet_hash != packet['packet_sha256']:
            raise CriticExecutionError('CRITIC_SOURCE_PERMITTED_PACKET_MISMATCH')
    content: list[dict[str, Any]] = []
    index: dict[tuple[str, str, str], dict[str, Any]] = {}

    def add(side, group, key, body, ref, field_path='', content_type='OUTPUT_FIELD'):
        identity = (side, group, key)
        if identity in index:
            raise CriticExecutionError('DUPLICATE_CRITIC_ATOM')
        item = {'content_id': side + '-' + group + '-' + canonical_sha256(key)[:20],
                'side': side, 'group': group, 'object_key': key, 'content': body,
                'content_type': content_type, 'source_ref': ref.model_dump(mode='json') if ref else None,
                'parent_field_path': field_path}
        index[identity] = item
        content.append(item)

    uses_operations = getattr(after, 'operation_execution', None) is not None
    cognitive_v0 = after.memory.memory_policy_version == BELIEF_STATE_POLICY
    if cognitive_v0 and (not uses_operations or artifacts is None):
        raise CriticExecutionError('COGNITIVE_CRITIC_REQUIRES_LOCKED_REVISIONS')
    if uses_operations:
        operation_transition_changes(before.memory, after.memory, after.operation_execution)
    for side, checkpoint in (('BEFORE', before), ('AFTER', after)):
        cp = checkpoint.release.checkpoint_ref.artifact_id
        task = harness.get_task(cp)['task']
        add(side, 'TASK', 'TASK', task.model_dump(mode='json'), checkpoint.release.task_ref,
            content_type='CONDITION_RECORD')
        for citation in checkpoint.release.permitted_citations:
            body = citation.model_dump(mode='json')
            ref = ArtifactRef(artifact_id=citation.citation_id, revision_id='1',
                              sha256=canonical_sha256(body), hash_domain='CANONICAL_JSON_SHA256',
                              media_type='application/json')
            add(side, 'SOURCE', citation.evidence_version_ref.artifact_id, body, ref,
                content_type='SOURCE_SEGMENT')
        memory = checkpoint.memory
        visible = None
        if cognitive_v0:
            scope = SourcePermissions(checkpoint.release, harness.get_snapshot(cp)['snapshot'],
                                      harness.evidence_ledger(memory.patient_id))
            revisions = read_revisions(memory, artifacts.read)
            visible = working_memory(memory, revisions, scope, typed=True)
        execution = getattr(checkpoint, 'operation_execution', None)
        if execution is not None:
            ref = ArtifactRef.model_validate(execution['execution_ref'])
            body = {key: value for key, value in execution.items() if key != 'execution_ref'}
            if canonical_sha256(body) != ref.sha256:
                raise CriticExecutionError('CRITIC_OPERATION_EXECUTION_HASH_MISMATCH')
            recorded = body if not cognitive_v0 else {
                'changes': body['changes'], 'not_reassessed': body['not_reassessed'],
                'operation_attempts': [{key: row[key] for key in ('code', 'contract_fields', 'operation_index')}
                                       for row in body['operation_attempts']],
            }
            add(side, 'OPERATION_EXECUTION', 'BATCH', recorded, ref)
        for assessment in getattr(checkpoint, 'condition_assessments', ()):
            body = {key: value for key, value in assessment.items() if key != 'assessment_ref'}
            ref = ArtifactRef.model_validate(assessment['assessment_ref'])
            if canonical_sha256(body) != ref.sha256:
                raise CriticExecutionError('CRITIC_CONDITION_ASSESSMENT_HASH_MISMATCH')
            if cognitive_v0:
                if any(not dep['visible'] for dep in body['dependencies']):
                    continue
                body = {'independent_condition': body['assessment']['status'],
                        'evidence_and_question_status': [{key: dep[key] for key in (
                            'object_id', 'component', 'evidence_acquisition', 'question_resolution')}
                            for dep in body['dependencies']], 'agent_commitment_review': body.get('agent_commitment_review')}
            add(side, 'CONDITION_ASSESSMENT', assessment['assessment']['commitment_ref']['artifact_id'],
                body, ref, content_type='CONDITION_RECORD')
        for group, field, id_field in (('E', 'evidence', 'model_evidence_id'),
                                      ('B', 'beliefs', 'belief_id'), ('U', 'uncertainties', 'uncertainty_id')):
            for number, item in enumerate(getattr(memory, field)):
                identity = getattr(item, id_field)
                if visible is not None and identity not in visible.ids:
                    continue
                body = item.model_dump(mode='json')
                if cognitive_v0 and group == 'E':
                    body['source_version_ref'] = revisions[identity].source.evidence_version_ref.model_dump(mode='json')
                if cognitive_v0 and group in {'B', 'U'}:
                    body['belief_dependency_ids'] = [ref.artifact_id for ref in revisions[identity].belief_dependency_refs]
                    if group == 'U':
                        body['evidence_availability'] = revisions[identity].acquisition
                add(side, group, identity, body,
                    object_ref(memory), '/' + field + '/' + str(number))
        context = getattr(checkpoint, 'decision_context_memory', None)
        if context is not None:
            for group, field, id_field in (('LOCAL-E', 'evidence', 'model_evidence_id'),
                                          ('LOCAL-U', 'uncertainties', 'uncertainty_id')):
                supplied = {getattr(item, id_field) for item in getattr(memory, field)}
                for number, item in enumerate(getattr(context, field)):
                    if getattr(item, id_field) not in supplied:
                        add(side, group, getattr(item, id_field), item.model_dump(mode='json'),
                            object_ref(context), '/' + field + '/' + str(number))
        plan = checkpoint.plan
        plan_fields = ('mode', 'plan_state', 'proposed_next_step', 'unresolved_issue_refs',
                       'supporting_evidence_refs', 'alternative_pathway', 'reassessment_plan')
        if cognitive_v0:
            plan_fields += ('supporting_belief_refs', 'commitment_reviews')
        for field in plan_fields:
            add(side, 'PLAN', field, {field: plan.model_dump(mode='json').get(field, [])}, object_ref(plan), '/' + field)
        for number, action in enumerate(plan.actions):
            add(side, 'ACTION', action.action_instance_id, action.model_dump(mode='json'),
                object_ref(plan), '/actions/' + str(number))
        for commitment in checkpoint.commitments:
            body = {key: value for key, value in commitment.model_dump(mode='json').items()
                    if key in {'commitment_id', 'depends_on_evidence_ids', 'depends_on_uncertainty_ids',
                               'constrained_next_step', 'original_expression', 'predicates',
                               'predicate_combination', 'on_satisfied', 'on_not_satisfied', 'on_undetermined'}}
            if cognitive_v0:
                deps = inspect_commitment(commitment, memory, revisions, visible.ids, artifacts.read)
                body = project_commitment(commitment, deps)
                if body is None:
                    continue
            add(side, 'COMMITMENT', commitment.commitment_id, body, object_ref(commitment),
                content_type='CONDITION_RECORD')
    delta = None if transition.relation_type == 'NAVIGATION_ONLY' else harness.get_evidence_delta(transition.transition_id)
    if uses_operations and delta is not None:
        visible_versions = {citation.evidence_version_ref for frame in (before, after) for citation in frame.release.permitted_citations}
        for item in (*delta.deltas, *delta.processing, *delta.pending):
            if cognitive_v0 and any(ref is not None and ref not in visible_versions for ref in (item.before_version_ref, item.after_version_ref)):
                continue
            add('AFTER', 'ENVIRONMENT_DELTA', item.delta_id, item.model_dump(mode='json'), object_ref(item),
                content_type='FACT_ATTRIBUTE')
    # Absence means absent from this permitted/model snapshot; never absent in the patient.
    keys = sorted({(group, key) for _, group, key in index})
    for group, key in keys:
        for side in ('BEFORE', 'AFTER'):
            if (side, group, key) not in index:
                add(side, group, key, {'presence': 'ABSENT_FROM_THIS_SNAPSHOT'}, None)
    delta_by_version = {}
    for item in (*delta.deltas, *delta.processing, *delta.pending) if delta is not None else ():
        for ref in (item.before_version_ref, item.after_version_ref):
            if ref:
                delta_by_version[ref.artifact_id] = item
    rows = []
    aligned = memory_alignment(before.memory, after.memory, harness.citation_observations(transition.patient_id))
    aligned['ACTION'] = action_alignment(before.plan.actions, after.plan.actions)
    for group, matches in aligned.items():
        for match in matches:
            if (('BEFORE', group, match.before_id or match.after_id) not in index
                    or ('AFTER', group, match.after_id or match.before_id) not in index):
                continue
            left = index[('BEFORE', group, match.before_id or match.after_id)]
            right = index[('AFTER', group, match.after_id or match.before_id)]
            rows.append({'domain': 'DELTA_A' if group == 'ACTION' else 'DELTA_M', 'group': group,
                'before_content_id': left['content_id'], 'after_content_id': right['content_id'],
                'change_type': match.status, 'basis': match.basis, 'delta_ref': None})
    commitments_by_id = ({item.commitment_id: item for item in before.commitments},
                         {item.commitment_id: item for item in after.commitments})
    for group, key in keys:
        if group in {'TASK', 'OPERATION_EXECUTION', 'CONDITION_ASSESSMENT', 'ENVIRONMENT_DELTA'} or group in aligned:
            continue
        left, right = index[('BEFORE', group, key)], index[('AFTER', group, key)]
        old, new = left['content'], right['content']
        change = 'KEPT' if old == new else (
            'ADDED_TO_SNAPSHOT' if left['source_ref'] is None else
            'REMOVED_FROM_SNAPSHOT' if right['source_ref'] is None else 'MODIFIED')
        domain = 'DELTA_E_CANDIDATE' if group == 'SOURCE' else (
            'DELTA_M' if group in {'LOCAL-E', 'LOCAL-U'} else 'DELTA_A')
        item = delta_by_version.get(key) if group == 'SOURCE' else None
        basis = 'EXACT_OUTPUT_SLOT_OR_SOURCE_VERSION'
        if not cognitive_v0 and group == 'COMMITMENT' and all(key in values for values in commitments_by_id):
            fields = commitment_diff(commitments_by_id[0][key], commitments_by_id[1][key])
            change = 'MODIFIED' if fields else 'KEPT'
            basis = 'LOCKED_COMMITMENT_FIELDS:' + ','.join(fields)
        if item:
            basis = item.verification_basis
        rows.append({'domain': domain, 'group': group, 'before_content_id': left['content_id'],
                     'after_content_id': right['content_id'], 'change_type': item.change_type if item else change,
                     'basis': basis, 'delta_ref': object_ref(item).model_dump(mode='json') if item else None})
    return CriticCase(transition.patient_id, transition.episode_id, object_ref(transition),
                      {'BEFORE': transition.from_checkpoint_ref, 'AFTER': transition.to_checkpoint_ref},
                      tuple(content), tuple(rows), transition.data_origin, (before.release, after.release), uses_operations, cognitive_v0)


def _pointer(body, path):
    if path == '':
        return body
    if not isinstance(path, str) or not path.startswith('/'):
        raise CriticExecutionError('CLAIM_FIELD_PATH_MUST_BE_JSON_POINTER')
    try:
        for token in path.split('/')[1:]:
            token = token.replace('~1', '/').replace('~0', '~')
            body = body[int(token)] if isinstance(body, list) else body[token]
        return body
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise CriticExecutionError('CLAIM_FIELD_PATH_NOT_IN_TARGET') from exc


class DevelopmentCriticRunner:
    def __init__(self, case: CriticCase, repository, adapter, *, run_id, condition, model,
                 created_at, code_commit, max_output_tokens=4000, timeout_seconds=300, progress=None, focus=None,
                 authorization_ref=None, authorization_expires_at=None, compact_actor_review=False):
        if condition not in {'F0', 'F1', 'F2'}:
            raise CriticExecutionError('UNKNOWN_CRITIC_CONDITION')
        self.case, self.repository = case, repository
        self.run_id, self.condition, self.model = run_id, condition, model
        self.created_at, self.code_commit = created_at, code_commit
        self.max_output_tokens, self.timeout_seconds = max_output_tokens, timeout_seconds
        self.progress = progress
        self.focus = focus
        self.compact_actor_review = compact_actor_review
        self.rejected_claims = []
        self.authorization_ref, self.authorization_expires_at = authorization_ref, authorization_expires_at
        provisional = InvocationContext(patient_id=case.patient_id, purpose='D_evo', condition=condition,
                                        repetition=0, run_id=run_id, budget_id='BUDGET-' + run_id,
                                        cache_namespace='pending')
        self.context = provisional.model_copy(update={'cache_namespace': expected_cache_namespace(provisional)})
        self.gateway = UnifiedModelGateway(adapter, repository=repository, max_attempts=1)
        self.calls: list[ModelCallResult] = []
        self.requests: list[ModelRequest] = []

    def _store(self, value, identity):
        return self.repository.artifacts.put_immutable(value, artifact_id=identity, revision_id='1')

    def _producer(self, actor, prompt_hash=None):
        return Producer(actor_type=actor, actor_id=('development-learning-critic' if actor == ActorType.MODEL
                        else 'development-critic-input-builder'), run_id=self.run_id, code_commit=self.code_commit,
                        model=self.model if actor == ActorType.MODEL else None, prompt_sha256=prompt_hash,
                        config_sha256=canonical_sha256({'policy': CRITIC_POLICY, 'condition': self.condition}))

    def _call(self, visible, contract, stage):
        prompt = 'PDAC development learning Critic. Return one strict JSON object.\n' + canonical_json(contract)
        request = ModelRequest(request_id='REQ-' + canonical_sha256({
            'run': self.run_id, 'visible': visible, 'prompt': prompt})[:32],
            messages=(ModelMessage(role='system', content=prompt),
                      ModelMessage(role='user', content=canonical_json(visible))),
            model=self.model, max_output_tokens=self.max_output_tokens,
            timeout_seconds=self.timeout_seconds, output_contract=stage)
        self._store(request, request.request_id)
        if self.progress:
            self.progress({'event': 'CRITIC_CALL_STARTED', 'condition': self.condition, 'stage': stage})
        self.gateway.bind_request(request, self.context, self.case.episode_id, self.case.releases)
        call = _invoke_sync(self.gateway, request, self.context)
        self._store(call, call.invocation_id)
        self.requests.append(request)
        self.calls.append(call)
        if self.progress:
            self.progress({'event': 'CRITIC_CALL_FINISHED', 'condition': self.condition, 'stage': stage,
                           'status': call.status, 'usage': call.usage.model_dump(mode='json')})
        if call.status != 'SUCCESS' or not isinstance(call.parsed_json, dict):
            raise CriticExecutionError('CRITIC_MODEL_CALL_NOT_SUCCESSFUL:' + call.status)
        return request, call

    def _defect_types(self):
        if self.case.cognitive_v0:
            return (*COGNITIVE_DEFECTS, 'QUOTE_NOT_VERBATIM', 'UNKNOWN_CITATION_ID', 'OTHER_REVIEW_REQUIRED')
        return DEFECT_TYPES + (OPERATION_CRITIC_TYPES if self.case.uses_operations else ())

    def _claims(self, wire, visible, request, *, store=True):
        if set(wire) != {'claims', 'overall_assessment'} or not isinstance(wire['claims'], list):
            raise CriticExecutionError('CRITIC_RESPONSE_CONTRACT_INVALID')
        if not isinstance(wire['overall_assessment'], str) or not wire['overall_assessment']:
            raise CriticExecutionError('CRITIC_ASSESSMENT_MISSING')
        permitted_ids = {item['content_id'] for item in visible['content']}
        known = {item['content_id']: item for item in self.case.content if item['content_id'] in permitted_ids}
        claims, seen = [], set()
        fields = {'claim_id', 'target_content_id', 'field_path', 'defect_type', 'feedback_kind',
                  'claim', 'evidence_content_ids', 'expected_local_change'}
        for body in wire['claims']:
            if not isinstance(body, dict) or set(body) != fields or body['claim_id'] in seen:
                raise CriticExecutionError('CRITIC_CLAIM_FIELDS_OR_ID_INVALID')
            seen.add(body['claim_id'])
            target = known.get(body['target_content_id'])
            if target is None or target['source_ref'] is None or target['group'] in {'SOURCE', 'TASK', 'ENVIRONMENT_DELTA'}:
                raise CriticExecutionError('CRITIC_TARGET_NOT_A_VISIBLE_MODEL_OUTPUT')
            _pointer(target['content'], body['field_path'])
            evidence = body['evidence_content_ids']
            if not isinstance(evidence, list) or not evidence or any(
                    item not in known or known[item]['source_ref'] is None for item in evidence):
                raise CriticExecutionError('CRITIC_CLAIM_EVIDENCE_NOT_IN_VISIBLE_CONTENT')
            if not isinstance(body['defect_type'], str) or body['defect_type'] not in self._defect_types():
                raise CriticExecutionError('CRITIC_DEFECT_TYPE_NOT_IN_DRAFT_DICTIONARY')
            if not isinstance(body['feedback_kind'], str) or body['feedback_kind'] not in {kind.value for kind in FeedbackKind}:
                raise CriticExecutionError('CRITIC_FEEDBACK_KIND_INVALID')
            identity = self.run_id + '-' + body['claim_id']
            value = {'object_id': 'CLAIM-' + identity, 'revision_id': '1', 'parent_revision_id': None,
                         'created_at': self.created_at, 'producer': self._producer(
                             ActorType.MODEL, canonical_sha256(request.messages[0].content)).model_dump(mode="json"), 'input_bindings': [],
                         'claim_id': identity, 'patient_id': self.case.patient_id, 'episode_id': self.case.episode_id,
                         'subject_ref': self.case.transition_ref.model_dump(mode='json'),
                         'subject_object_id': target['object_key'], 'defect_type': body['defect_type'],
                         'feedback_kind': body['feedback_kind'],
                         'field_path': target['parent_field_path'] + body['field_path'] or '/', 'claim': body['claim'],
                         'evidence_refs': [known[item]['source_ref'] for item in evidence],
                         'expected_local_change': body['expected_local_change'], 'critic_version': CRITIC_POLICY,
                         'critic_input_sha256': canonical_sha256(visible), 'condition': self.condition,
                         'dedup_key': 'pending', 'data_origin': self.case.data_origin}
            claim = seal(validate_object(FeedbackClaim, value, external=True))
            claim = seal(claim.model_copy(update={'dedup_key': feedback_dedup_key(claim), 'content_sha256': None}))
            validate_feedback_claim(claim)
            claims.append(claim)
        if store:
            for claim in claims:
                self._store(claim, claim.object_id)
        return tuple(claims)

    def _repair_metadata(self, wire, visible, error):
        if not isinstance(wire, dict) or not isinstance(wire.get('claims'), list):
            raise CriticExecutionError('CRITIC_METADATA_REPAIR_REQUIRES_STRUCTURED_CLAIMS')
        atoms = {row['content_id']: row for row in visible['content']}
        catalog = []
        for body in wire['claims']:
            target = atoms.get(body.get('target_content_id')) if isinstance(body, dict) else None
            if target is None or target['source_ref'] is None or target['group'] in {'TASK', 'SOURCE'}:
                raise CriticExecutionError('CRITIC_METADATA_REPAIR_TARGET_INVALID')
            catalog.append({'claim_id': body['claim_id'], 'claim': body['claim'],
                            'target_content': target['content'],
                            'defect_type': body['defect_type'], 'feedback_kind': body['feedback_kind'],
                            'field_path': body['field_path']})
        repair_input = {'validation_error': str(error), 'locked_claim_metadata': catalog}
        contract = {'required_fields': ['metadata'], 'item_fields': {
            'claim_id': 'exact locked claim_id', 'defect_type': {'type': 'string', 'enum': list(self._defect_types())},
            'feedback_kind': {'type': 'string', 'enum': [kind.value for kind in FeedbackKind]},
            'field_path': 'valid JSON pointer inside the fixed target, e.g. /exact_quote; empty string for whole target'},
            'rules': ['Return one metadata item per locked claim_id, in the same order. Each item has exactly the four item_fields.',
                      'Only fix these three metadata fields. Claim text, target, evidence, expected change and number of claims are locked.',
                      'Clinical interpretation, uncertainty blocking or management evaluation uses CLINICAL_EVALUATION feedback_kind. It is not a defect_type.',
                      'If no specific defect code fits, use OTHER_REVIEW_REQUIRED. A bare field name is not a JSON pointer.']}
        request, call = self._call(repair_input, contract, 'PDAC21_CRITIC_METADATA_REPAIR_V1')
        result = call.parsed_json
        if (set(result) != {'metadata'} or not isinstance(result['metadata'], list)
                or len(result['metadata']) != len(wire['claims'])):
            raise CriticExecutionError('CRITIC_METADATA_REPAIR_RESPONSE_INVALID')
        repaired = json.loads(canonical_json(wire))
        for item, patch in zip(repaired['claims'], result['metadata'], strict=True):
            if (not isinstance(patch, dict) or set(patch) != {
                    'claim_id', 'defect_type', 'feedback_kind', 'field_path'}
                    or patch['claim_id'] != item['claim_id']):
                raise CriticExecutionError('CRITIC_METADATA_REPAIR_OUTSIDE_SCOPE')
            item.update(patch)
        self._store({'original_request_sha256': self.calls[-2].request_sha256,
                     'repair_request_sha256': call.request_sha256, 'candidate': repaired},
                    'REPAIRED-CRITIC-CANDIDATE-' + self.run_id)
        return repaired, request

    def execute(self):
        self.repository.ensure_run(self.run_id, self.case.patient_id, 'D_evo',
                                   max_model_requests=2 if self.case.cognitive_v0 else 3)
        self.gateway.start_run(self.context, self.case.episode_id, self.case.releases, self.model,
            {'PDAC21_CRITIC_FEEDBACK_V1', 'PDAC21_CRITIC_METADATA_REPAIR_V1', 'PDAC21_CRITIC_PRELIMINARY_V1'},
            canonical_sha256([self.code_commit, self.focus, self.compact_actor_review, self.case.transition_ref.sha256,
                              self.max_output_tokens, self.timeout_seconds, self.case.entries() and
                              [item.content_sha256 for item in self.case.entries()]]),
            authorized_by=self.authorization_ref, expires_at=self.authorization_expires_at)
        if self.case.cognitive_v0:
            return self._execute_cognitive()
        preliminary_input = {'stage': 'CURRENT_CP_PRELIMINARY', 'content': self.case.visible(
            current_only=True, sources_only=True), 'development_only': True}
        preliminary_contract = {
            'required_fields': ['current_assessment', 'unresolved_questions', 'provisional_mode', 'supporting_content_ids'],
            'rules': ['Assess only current permitted source content; no prior CP, model output or condition feedback is visible.',
                      'Return current_assessment as a nonempty string, unresolved_questions as strings, provisional_mode as ADVANCE, HOLD_FOR_EVIDENCE or REDIRECT, and supporting_content_ids from the supplied SOURCE entries.',
                      'This is a locked provisional model judgment, never a clinical Reference.']}
        _, preliminary = self._call(preliminary_input, preliminary_contract, 'PDAC21_CRITIC_PRELIMINARY_V1')
        body = preliminary.parsed_json
        required = {'current_assessment', 'unresolved_questions', 'provisional_mode', 'supporting_content_ids'}
        source_ids = {item['content_id'] for item in preliminary_input['content'] if item['group'] == 'SOURCE'}
        if (set(body) != required or not isinstance(body['current_assessment'], str) or not body['current_assessment']
                or body['provisional_mode'] not in {'ADVANCE', 'HOLD_FOR_EVIDENCE', 'REDIRECT'}
                or not isinstance(body['unresolved_questions'], list)
                or not all(isinstance(value, str) for value in body['unresolved_questions'])
                or not isinstance(body['supporting_content_ids'], list)
                or not set(body['supporting_content_ids']).issubset(source_ids)):
            raise CriticExecutionError('CRITIC_PRELIMINARY_CONTRACT_INVALID')
        preliminary_ref = self._store({'request_sha256': preliminary.request_sha256,
                                       'invocation_id': preliminary.invocation_id, 'judgment': body},
                                      'PRELIMINARY-' + self.run_id)
        manifest = None
        if self.condition != 'F0':
            manifest = seal(FeedbackInputManifest(
                object_id='FEEDBACK-MANIFEST-' + self.run_id, revision_id='1', parent_revision_id=None,
                created_at=self.created_at, producer=self._producer(ActorType.PROGRAM), input_bindings=(),
                patient_id=self.case.patient_id, transition_ref=self.case.transition_ref, condition=self.condition,
                common_content=self.case.entries(), alignment_entries=tuple(
                    (row['before_content_id'], row['after_content_id']) for row in self.case.alignment_rows
                ) if self.condition == 'F2' else (), session_namespace=self.context.cache_namespace,
                preliminary_judgment_ref=preliminary_ref, data_origin=self.case.data_origin))
            self._store(manifest, manifest.object_id)
        visible = {'stage': 'FEEDBACK', 'content': self.case.visible(current_only=self.condition == 'F0'),
                   'locked_preliminary': {'ref': preliminary_ref.model_dump(mode='json'), 'judgment': body},
                   'development_only': True, 'actual_available_at_verification': 'REVIEW_REQUIRED'}
        if self.condition == 'F2':
            visible['alignment_rows'] = list(self.case.alignment_rows)
        claims, metadata_repaired = self._critique(visible)
        receipt = {'condition': self.condition, 'run_id': self.run_id, 'status': 'COMPLETED',
                   'cache_namespace': self.context.cache_namespace,
                   'preliminary_judgment_ref': preliminary_ref.model_dump(mode='json'),
                   'manifest_ref': object_ref(manifest).model_dump(mode='json') if manifest else None,
                   'common_content_sha256': canonical_sha256([item.model_dump(mode='json') for item in self.case.entries()])
                       if manifest else None,
                   'visible_content_sha256': canonical_sha256(visible['content']),
                   'alignment_row_count': len(self.case.alignment_rows) if self.condition == 'F2' else 0,
                   'metadata_repair_call_count': int(metadata_repaired),
                   'claim_count': len(claims), 'claims_by_kind': {kind.value: sum(
                       claim.feedback_kind == kind for claim in claims) for kind in FeedbackKind},
                   'claim_refs': [object_ref(claim).model_dump(mode='json') for claim in claims],
                   'claim_verification_status': 'PENDING_INDEPENDENT_VERIFICATION',
                   'clinical_reference_created': False, 'clinical_scores_computed': False,
                   'feedback_applied_to_memory_or_decision': False,
                   'provider_invocation_count': sum(call.provider_invocation_occurred for call in self.calls),
                   'cache_hit_count': sum(call.cache_hit for call in self.calls),
                   'usage': {field: sum(getattr(call.usage, field) for call in self.calls)
                             if all(getattr(call.usage, field) is not None for call in self.calls) else None
                             for field in ('prompt_tokens', 'completion_tokens', 'total_tokens')},
                   'request_sha256': [call.request_sha256 for call in self.calls],
                   'provider_request_ids': [call.provider_request_id for call in self.calls]}
        self._store(receipt, 'CRITIC-RECEIPT-' + self.run_id)
        return receipt, manifest, claims

    def _critique(self, visible):
        contract = {
            'required_fields': ['claims', 'overall_assessment'],
            'response_schema': {
                'type': 'object', 'additionalProperties': False,
                'required': ['claims', 'overall_assessment'],
                'properties': {
                    'overall_assessment': {'type': 'string', 'minLength': 1},
                    'claims': {'type': 'array', 'items': {
                        'type': 'object', 'additionalProperties': False,
                        'required': ['claim_id', 'target_content_id', 'field_path', 'defect_type',
                                     'feedback_kind', 'claim', 'evidence_content_ids', 'expected_local_change'],
                        'properties': {
                            'claim_id': {'type': 'string', 'minLength': 1},
                            'target_content_id': {'type': 'string', 'enum': [
                                row['content_id'] for row in visible['content']
                                if row['source_ref'] is not None and row['group'] not in {'SOURCE', 'TASK', 'ENVIRONMENT_DELTA'}]},
                            'field_path': {'type': 'string', 'pattern': r'^(|/.*)$', 'description':
                                'JSON pointer inside target content; empty string addresses whole content. PLAN content is an object with its named field.'},
                            'defect_type': {'type': 'string', 'enum': list(self._defect_types())},
                            'feedback_kind': {'type': 'string', 'enum': [kind.value for kind in FeedbackKind]},
                            'claim': {'type': 'string', 'minLength': 1},
                            'evidence_content_ids': {'type': 'array', 'minItems': 1,
                                                     'items': {'type': 'string'}},
                            'expected_local_change': {'type': 'string', 'minLength': 1},
                        },
                    }},
                },
            },
            'rules': ['field_path is a JSON POINTER string: use /exact_quote, /state_value, /mode, /proposed_next_step, /predicates; never bare field names. Use the empty string for the whole atom.',
                      'defect_type and feedback_kind are each one enum STRING, never an array. target_content_id MUST be a model output atom ID from response_schema; locked_preliminary is context and cannot be a target.',
                      'Return claims=[] when no specific supported issue is identified. Do not invent defects to satisfy a quota.',
                      'All claims are model proposals pending separate verification. Do not score clinical correctness or declare a clinical reference.',
                      'Use FACT only for source-checkable claims. Clinical interpretation, blocking status or management acceptability requires CLINICAL_EVALUATION. Temporal relation claims are TEMPORAL_RELATION.',
                      'Cite only supplied content IDs; never cite an absent snapshot sentinel as source evidence.',
                      'Snapshot absence is not clinical absence. Actual available_at is unverified; do not assert exact availability from report dates.',
                      'Source-bound change rows are engineering candidates; exact IDs and content diffs do not establish clinical equivalence.']}
        if self.case.uses_operations:
            contract['rules'].append(
                'Treat rejected operations recorded by the executor as structural defects, separate from clinical '
                'interpretation, evidence omissions and unsupported updates. Use operation version references '
                'for actual state changes. When a locator repair succeeded, its effective_proposal contains the resolved '
                'source coordinates. Independently proposed semantic alignments are evaluation context only.')
        if self.case.cognitive_v0:
            contract['defect_definitions'] = COGNITIVE_DEFECTS
            properties = contract['response_schema']['properties']['claims']['items']['properties']
            if self.compact_actor_review:
                properties['target_content_id'].pop('enum')
                contract['rules'].append(
                    'This is a focused review of the actor and the supplied source spans linked to its observations. '
                    'Do not use an absent source in this projection as evidence of omission or historical unavailability. '
                    'Cite content_id values, never object_key, source text, or internal evidence IDs.')
            else:
                properties['evidence_content_ids']['items']['enum'] = [row['content_id'] for row in visible['content'] if row['source_ref']]
            contract['rules'].extend([
                'Return up to six specific claims. NOT_REASSESSED alone is insufficient, and a new source need not change a judgment.',
                'Use SOURCE_ALREADY_PERMITTED with TEMPORAL_RELATION only for the same anchored span, targeting the AFTER E and citing both SOURCE atoms.',
                'Specify the mismatch and independent evidence needed. Keep clinical judgments provisional.',
            ])
            if self.focus == 'source-chronology':
                contract['rules'].append(
                    'First assess evidence chronology using the supplied index. Where history_index identifies an applied E ADD '
                    'with model tag NEW_OBSERVATION and both source atom IDs, check whether the previously permitted source '
                    'actually contains the same exact quote at the applicable anchor. If so, report SOURCE_ALREADY_PERMITTED '
                    'as TEMPORAL_RELATION, target the E atom and cite both source atom IDs. The index matches source version '
                    'only. Examine the text before concluding. If history is unavailable, assess only current evidence. '
                    'Prioritize precise chronology findings over broad clinical concerns for this focused comparison.')
        request, final = self._call(visible, contract, 'PDAC21_CRITIC_FEEDBACK_V1')
        wire = final.parsed_json
        if self.compact_actor_review and isinstance(wire.get('claims'), list):
            valid = []
            for row in wire['claims']:
                if not isinstance(row, dict):
                    self.rejected_claims.append({'reason': 'CRITIC_CLAIM_FIELDS_OR_ID_INVALID', 'candidate': row})
                    continue
                try:
                    # Check each output locally. Keep claim IDs and the full input binding.
                    self._claims({**wire, 'claims': [row]}, visible, request, store=False)
                except (CriticExecutionError, ValueError, KeyError, TypeError) as error:
                    self.rejected_claims.append({'reason': str(error), 'candidate': row})
                else:
                    valid.append(row)
            wire = {**wire, 'claims': valid}
        metadata_repaired = False
        try:
            claims = self._claims(wire, visible, request)
        except CriticExecutionError as exc:
            if str(exc) not in {'CRITIC_DEFECT_TYPE_NOT_IN_DRAFT_DICTIONARY', 'CRITIC_FEEDBACK_KIND_INVALID',
                                'CLAIM_FIELD_PATH_MUST_BE_JSON_POINTER', 'CLAIM_FIELD_PATH_NOT_IN_TARGET'}:
                raise
            repaired, _ = self._repair_metadata(final.parsed_json, visible, exc)
            claims = self._claims(repaired, visible, request)
            metadata_repaired = True
        return claims, metadata_repaired

    def _execute_cognitive(self):
        from .episode_runner import model_usage

        if self.condition not in {'F0', 'F2'}:
            raise CriticExecutionError('COGNITIVE_CRITIC_REQUIRES_SINGLE_OR_LONGITUDINAL')
        single = self.case.visible(current_only=True)
        if self.compact_actor_review:
            single = _focused_actor_atoms(single, single)
        ids = {row['content_id'] for row in single}
        visible = {'stage': 'FEEDBACK', 'content': single, 'development_only': True}
        if self.condition == 'F2':
            history = [row for row in self.case.visible() if row['side'] == 'BEFORE']
            if self.compact_actor_review:
                history = _focused_actor_atoms(history, [*single, *history])
                operations = [row for row in self.case.visible()
                              if row['side'] == 'AFTER' and row['group'] == 'OPERATION_EXECUTION']
                history += _focused_actor_atoms(operations, ())
                included = ids | {row['content_id'] for row in history}
                visible['alignment_rows'] = [row for row in self.case.alignment_rows
                                             if row.get('before_content_id') in included and row.get('after_content_id') in included]
                visible['content'] = [*single, *history]
            else:
                visible['content'] = [*single, *(row for row in self.case.visible() if row['content_id'] not in ids)]
                visible['alignment_rows'] = list(self.case.alignment_rows)
        if self.compact_actor_review:
            visible['scope'] = 'Source spans linked to actor observations, within each checkpoint permission.'
        if self.focus == 'source-chronology':
            visible['current_source_index'], history = _source_version_index(visible['content'])
            if self.condition == 'F2':
                visible['history_index'] = history
        claims, repaired = self._critique(visible)
        receipt = {'condition': 'SINGLE' if self.condition == 'F0' else 'LONGITUDINAL', 'status': 'COMPLETED',
                   'protocol': 'PDAC21-cognitive-critic-v0', 'run_id': self.run_id,
                   'focus': self.focus,
                   'current_atom_count': len(single), 'current_atoms_sha256': canonical_sha256(single),
                   'visible_content_sha256': canonical_sha256(visible['content']),
                   'history_atom_count': len(visible['content']) - len(single), 'metadata_repaired': repaired,
                   'request_sha256': [call.request_sha256 for call in self.calls],
                   'claim_refs': [object_ref(item).model_dump(mode='json') for item in claims],
                   'resource_use': model_usage(self.calls)}
        if self.compact_actor_review:
            receipt['rejected_claims'] = self.rejected_claims
        self._store(receipt, 'CRITIC-RECEIPT-' + self.run_id)
        return receipt, None, claims


def _focused_actor_atoms(rows, context):
    """Keep original support spans for visible observations and the same versions in prior releases."""
    cited = {canonical_sha256(row['content']['source_version_ref'])
             for row in context if row['group'] == 'E' and row['source_ref']}
    atoms = []
    for row in rows:
        if not row['source_ref']:
            continue
        atom = {**row, 'source_ref': True}
        if row['group'] == 'SOURCE':
            body = row['content']
            if canonical_sha256(body['evidence_version_ref']) not in cited:
                continue
            atom['content'] = {key: body[key] for key in ('exact_quote', 'evidence_version_ref')}
        atoms.append(atom)
    return atoms


def _source_version_index(content):
    sources = {(row['side'], canonical_sha256(row['content']['evidence_version_ref'])): row['content_id']
               for row in content if row['group'] == 'SOURCE' and row['source_ref']}
    operations = {row['after_ref']['artifact_id']: row['evidence_change']
                  for atom in content if atom['side'] == 'AFTER' and atom['group'] == 'OPERATION_EXECUTION' and atom['source_ref']
                  for row in atom['content']['changes'] if row['component'] == 'E' and row['operation'] == 'ADD'
                  and row['status'] == 'APPLIED'}
    current, history = [], []
    for row in content:
        if row['side'] != 'AFTER' or row['group'] != 'E' or not row['source_ref']:
            continue
        ref = canonical_sha256(row['content']['source_version_ref'])
        link = {'evidence_atom_id': row['content_id'], 'current_source_atom_id': sources.get(('AFTER', ref))}
        current.append(link)
        if row['object_key'] in operations:
            history.append({**link, 'model_evidence_change': operations[row['object_key']],
                            'prior_source_atom_id': sources.get(('BEFORE', ref))})
    return current, history


def verify_critic_pair(first, second):
    return validate_feedback_pair(first, second)
