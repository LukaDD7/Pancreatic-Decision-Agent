from __future__ import annotations

import copy
import json

from pancreatic_agent.contracts.pdac_v21.common import (
    ActorType,
    ModelMessage,
    ModelRequest,
)
from pancreatic_agent.contracts.pdac_v21.experiments import ExperimentDefinition
from pancreatic_agent.contracts.pdac_v21.memory_decision import (
    ActionInstance,
    ConditionPredicate,
    ModelEvidence,
    ModelUncertainty,
    PatientMemorySnapshot,
)

from .contracts import canonical_json, canonical_sha256, seal, validate_object
from .decision import (
    DecisionValidationError,
    build_decision,
    commitment_candidate_schema,
)
from .development import (
    DevelopmentCheckpointResult,
    DevelopmentReplayError,
    DevelopmentTransitionRunner,
)
from .experiments import EXPECTED_Z_MEMORY, build_condition_decision_input
from .memory import MemoryUpdateError, _validate_evidence
from .replay import object_ref

ABLATION_POLICY = 'PDAC21_Z_DEVELOPMENT_1'
COMPONENT_FIELDS = {'E': 'evidence', 'B': 'beliefs', 'U': 'uncertainties'}
DECISION_FIELDS = [
    'mode', 'plan_state', 'actions', 'proposed_next_step', 'unresolved_issue_refs',
    'supporting_evidence_refs', 'commitments', 'alternative_pathway', 'reassessment_plan',
]
DECISION_RULES = [
    'Use only the supplied current permitted history and enabled structured memory. Missing information is not a negative finding.',
    'Return exactly decision, local_evidence and local_uncertainties. These local arrays are your own OUTPUT bindings, never an input Memory Agent representation.',
    'Reference current_memory evidence/uncertainty IDs when supplied. For additional facts or questions needed by your plan, declare local_evidence/local_uncertainties with unique IDs.',
    'Every local evidence quote must be a nonempty contiguous verbatim substring of the specified permitted citation. Never paraphrase or join disjoint text.',
    'Do not duplicate a current_memory object in the local arrays or reuse its ID. A local uncertainty must reference evidence IDs in current_memory or local_evidence.',
    'Use one primary mode: ADVANCE, HOLD_FOR_EVIDENCE or REDIRECT. ACTIONS_PROPOSED requires nonempty acyclic actions; NO_NEW_ACTION requires no actions.',
    'HOLD_FOR_EVIDENCE must name a blocking uncertainty, an evidence-acquisition action, and an explicit conditional follow-up commitment. Lack of a supplied U memory never prohibits HOLD: declare the question in local_uncertainties.',
    'REDIRECT requires alternative_pathway and reassessment_plan. Otherwise set these two fields to null.',
    'predicate_combination must be ALL or ANY. For one predicate use ALL. Do not emit SINGLE.',
    'Retain unchanged previous commitments by omitting them. Revising a previous commitment requires its exact supersedes_commitment_ref and a concrete revision_reason.',
    'Every change to an existing commitment, including depends_on_evidence_ids or depends_on_uncertainty_ids, is a revision. Copy its exact ref from condition_commitment_refs into supersedes_commitment_ref and supply revision_reason. Omit unchanged commitments; never silently rebind their dependencies to newer objects.',
    'Previous_decision and condition_commitments are this condition\'s own locked outputs, not a clinical reference or another condition\'s answer.',
    'Action dictionaries are development drafts. Use an explicitly unmapped OTHER action when no supplied category fits; do not claim a frozen clinical mapping.',
]


def memory_view(memory: PatientMemorySnapshot | None, components: tuple[str, ...]):
    if memory is None or not components:
        return None
    return {COMPONENT_FIELDS[key]: [item.model_dump(mode='json') for item in
            getattr(memory, COMPONENT_FIELDS[key])] for key in components}


class AblationTransitionRunner(DevelopmentTransitionRunner):
    def __init__(self, *args, definition: ExperimentDefinition, progress=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.progress = progress
        self.definition = definition
        expected = EXPECTED_Z_MEMORY.get(self.settings.condition)
        if (expected is None or set(self.settings.enabled_memory_components) != expected
                or definition.condition != self.settings.condition
                or definition.max_model_requests != self.settings.max_model_requests):
            raise DevelopmentReplayError('Z_EXECUTION_DEFINITION_MISMATCH')
        self.prompt_hash = canonical_sha256({
            'base_prompt_binding': self.prompt_hash, 'policy': ABLATION_POLICY,
            'decision_rules': DECISION_RULES, 'definition': definition.model_dump(mode='json'),
        })

    def _model_contracts(self):
        return super()._model_contracts() | {'PDAC21_Z_DECISION_WITH_SOURCE_BINDINGS_V1',
                                            'PDAC21_DECISION_COMMITMENT_BINDING_REPAIR_V1'}

    def _call(self, request):
        event = {'condition': self.settings.condition, 'run_id': self.settings.run_id,
                 'request_id': request.request_id, 'output_contract': request.output_contract}
        if self.progress:
            self.progress({'event': 'MODEL_CALL_STARTED', **event})
        try:
            call = super()._call(request)
        except Exception:
            if self.progress:
                self.progress({'event': 'MODEL_CALL_FAILED', **event})
            raise
        if self.progress:
            self.progress({'event': 'MODEL_CALL_FINISHED', **event,
                           'provider_request_id': call.provider_request_id,
                           'usage': call.usage.model_dump(mode='json')})
        return call

    def _request(self, stage, cp_id, bundle, packet, memory, delta, *, memory_components=None):
        if stage == 'MEMORY':
            request = super()._request(
                stage, cp_id, bundle, packet, memory, None, memory_components=memory_components)
            visible = json.loads(request.messages[1].content)
            visible.pop('candidate_evidence_delta', None)
            # Harness DeltaE is a comparison target, not a supplied answer for evidence perception.
            return request.model_copy(update={
                'messages': (request.messages[0], ModelMessage(role='user', content=canonical_json(visible))),
            })
        components = self.settings.enabled_memory_components
        enabled_refs = tuple((key, object_ref(memory)) for key in components) if memory else ()
        condition = build_condition_decision_input(
            self.definition, bundle.release, enabled_memory_refs=enabled_refs,
            measurement_refs=(), run_id=self.settings.run_id,
            repetition=self.settings.repetition, z0_measurement_mode='ISOLATED_MEASUREMENT_STEP',
            development_only=True).decision_input
        visible = {
            'task': packet['task'], 'action_space': packet['action_space'],
            'permitted_citations': [item.model_dump(mode='json') for item in bundle.release.permitted_citations],
            'checkpoint_ref': bundle.release.checkpoint_ref.model_dump(mode='json'),
            'release_ref': object_ref(bundle.release).model_dump(mode='json'),
            'exact_replay_input_sha256': bundle.replay.exact_input_sha256,
            'condition': condition.condition,
            'enabled_memory_components': list(components),
            'current_memory': memory_view(memory, components),
            'previous_memory': memory_view(bundle.previous_memory, components),
            'previous_decision': (bundle.previous_decision.model_dump(mode='json')
                                  if bundle.previous_decision else None),
            'condition_commitments': [item.model_dump(mode='json') for item in bundle.commitments],
            'condition_commitment_refs': [object_ref(item).model_dump(mode='json') for item in bundle.commitments],
        }
        contract = {
            'policy': ABLATION_POLICY, 'required_top_level_fields': ['decision', 'local_evidence', 'local_uncertainties'],
            'decision_fields': DECISION_FIELDS, 'action_contract': ActionInstance.model_json_schema(),
            'condition_predicate_contract': ConditionPredicate.model_json_schema(),
            'local_evidence_contract': ModelEvidence.model_json_schema(),
            'local_uncertainty_contract': ModelUncertainty.model_json_schema(),
            'commitment_candidate_contract': commitment_candidate_schema(),
            'rules': DECISION_RULES,
        }
        prompt = 'PDAC development decision. Return one strict JSON object.\n' + canonical_json(contract)
        return ModelRequest(
            request_id='REQ-' + canonical_sha256({
                'run': self.settings.run_id, 'stage': stage, 'visible': visible, 'prompt': prompt})[:32],
            messages=(ModelMessage(role='system', content=prompt),
                      ModelMessage(role='user', content=canonical_json(visible))),
            model=self.settings.model, max_output_tokens=self.settings.max_output_tokens,
            timeout_seconds=self.settings.timeout_seconds,
            output_contract='PDAC21_Z_DECISION_WITH_SOURCE_BINDINGS_V1',
        )

    def _decision_context(self, bundle, memory, previous, wire, raw_ref):
        if (not isinstance(wire, dict) or set(wire) != {'decision', 'local_evidence', 'local_uncertainties'}
                or not isinstance(wire['decision'], dict)
                or not isinstance(wire['local_evidence'], list)
                or not isinstance(wire['local_uncertainties'], list)):
            raise DevelopmentReplayError('Z_DECISION_WIRE_CONTRACT_INVALID')
        evidence = {item.model_evidence_id: item for item in memory.evidence} if memory else {}
        uncertainties = {item.uncertainty_id: item for item in memory.uncertainties} if memory else {}
        supplied_evidence_ids, supplied_uncertainty_ids = set(evidence), set(uncertainties)
        old_context = previous.decision_context_memory if previous else None
        if old_context is not None:
            for item in old_context.evidence:
                evidence.setdefault(item.model_evidence_id, item)
            for item in old_context.uncertainties:
                uncertainties.setdefault(item.uncertainty_id, item)
        citations = {item.citation_id: item for item in bundle.release.permitted_citations}
        local_evidence_ids = set()
        for value in wire['local_evidence']:
            item = validate_object(ModelEvidence, value, external=True)
            if item.model_evidence_id in supplied_evidence_ids | local_evidence_ids:
                raise DevelopmentReplayError('LOCAL_DECISION_EVIDENCE_DUPLICATES_MEMORY_OR_ID')
            _validate_evidence(item, citations)
            evidence[item.model_evidence_id] = item
            local_evidence_ids.add(item.model_evidence_id)
        local_uncertainty_ids = set()
        for value in wire['local_uncertainties']:
            item = validate_object(ModelUncertainty, value, external=True)
            if item.uncertainty_id in supplied_uncertainty_ids | local_uncertainty_ids:
                raise DevelopmentReplayError('LOCAL_DECISION_UNCERTAINTY_DUPLICATES_MEMORY_OR_ID')
            if not set(item.support_evidence_ids).issubset(evidence):
                raise DevelopmentReplayError('LOCAL_DECISION_UNCERTAINTY_EVIDENCE_UNKNOWN')
            uncertainties[item.uncertainty_id] = item
            local_uncertainty_ids.add(item.uncertainty_id)
        return seal(PatientMemorySnapshot(
            object_id='DECISION-CONTEXT-' + self.settings.run_id,
            revision_id='CTX-' + canonical_sha256({
                'cp': bundle.replay.checkpoint_ref.model_dump(mode='json'),
                'raw': raw_ref.model_dump(mode='json')})[:24],
            parent_revision_id=old_context.revision_id if old_context else None,
            created_at=self.clock(), producer=self._producer(ActorType.MODEL, 'decision-output-bindings'),
            input_bindings=(), patient_id=self.settings.patient_id, episode_id=self.settings.episode_id,
            checkpoint_ref=bundle.replay.checkpoint_ref, run_id=self.settings.run_id,
            system_version=self.settings.system_version, input_packet_hash=bundle.release.packet_ref.sha256,
            previous_memory_ref=object_ref(old_context) if old_context else None,
            memory_policy_version=ABLATION_POLICY + '-DECISION-OUTPUT-ONLY',
            evidence=tuple(evidence.values()), beliefs=memory.beliefs if memory else (),
            uncertainties=tuple(uncertainties.values()), update_log=(), raw_output_ref=raw_ref,
            data_origin=bundle.release.data_origin,
        ))

    def _repair_commitment_bindings(self, request, wire, bundle):
        old = {item.commitment_id: item for item in bundle.commitments}
        required = []
        semantic_fields = {
            'depends_on_evidence_ids', 'depends_on_uncertainty_ids', 'constrained_next_step',
            'original_expression', 'predicates', 'predicate_combination', 'on_satisfied',
            'on_not_satisfied', 'on_undetermined',
        }
        for item in wire['decision'].get('commitments', []):
            previous = old.get(item['commitment_id'])
            if previous is None:
                continue
            prior = previous.model_dump(mode='json')
            changed = any(item.get(key, []) != prior[key] for key in semantic_fields)
            binding_invalid = (item.get('supersedes_commitment_ref') != object_ref(previous).model_dump(mode='json')
                               or not item.get('revision_reason')) if changed else (
                                   item.get('supersedes_commitment_ref') is not None
                                   or item.get('revision_reason') is not None)
            if binding_invalid:
                required.append({'commitment_id': item['commitment_id'],
                                 'locked_ref': object_ref(previous).model_dump(mode='json') if changed else None,
                                 'binding_operation': 'DECLARE_REVISION' if changed else 'RETAIN_UNCHANGED',
                                 'previous': {key: prior[key] for key in semantic_fields},
                                 'proposed': {key: item.get(key) for key in semantic_fields}})
        if not required:
            raise DevelopmentReplayError('COMMITMENT_BINDING_REPAIR_HAS_NO_INVALID_REVISION')
        prompt = (
            'Technical commitment revision binding repair. Return only one JSON object with revisions. '
            'For DECLARE_REVISION copy locked_ref as supersedes_commitment_ref, and explain the '
            'already-proposed dependency/condition change in a nonempty revision_reason. '
            'For RETAIN_UNCHANGED both supersedes_commitment_ref and revision_reason MUST be null: '
            'the same semantic content cannot be declared a revision. '
            'These are model-proposed revisions, not independently approved clinical changes. '
            'No evidence, plan, predicate, dependency ID or other clinical field can be modified.')
        visible = {'validation_error': 'CONDITION_REVISION_BINDING_INVALID',
                   'revisions_to_bind': required,
                   'response_contract': {'revisions': [{'commitment_id': 'string',
                       'supersedes_commitment_ref': 'exact supplied locked_ref', 'revision_reason': 'string'}]}}
        repair_request = request.model_copy(update={
            'request_id': 'REQ-' + canonical_sha256({'parent': request.request_id, 'repair': visible})[:32],
            'messages': (ModelMessage(role='system', content=prompt),
                         ModelMessage(role='user', content=canonical_json(visible))),
            'output_contract': 'PDAC21_DECISION_COMMITMENT_BINDING_REPAIR_V1',
            'max_output_tokens': min(2000, self.settings.max_output_tokens),
        })
        call = self._call(repair_request)
        response = call.parsed_json
        if not isinstance(response, dict) or set(response) != {'revisions'} or not isinstance(response['revisions'], list):
            raise DevelopmentReplayError('COMMITMENT_BINDING_REPAIR_RESPONSE_INVALID')
        expected = {item['commitment_id']: item['locked_ref'] for item in required}
        patches = {}
        for item in response['revisions']:
            if (not isinstance(item, dict) or set(item) != {
                    'commitment_id', 'supersedes_commitment_ref', 'revision_reason'}
                    or item['commitment_id'] not in expected or item['commitment_id'] in patches
                    or item['supersedes_commitment_ref'] != expected[item['commitment_id']]
                    or (expected[item['commitment_id']] is None and item['revision_reason'] is not None)
                    or (expected[item['commitment_id']] is not None and (
                        not isinstance(item['revision_reason'], str) or not item['revision_reason'].strip()))):
                raise DevelopmentReplayError('COMMITMENT_BINDING_REPAIR_OUTSIDE_SCOPE')
            patches[item['commitment_id']] = item
        if set(patches) != set(expected):
            raise DevelopmentReplayError('COMMITMENT_BINDING_REPAIR_MISSING_REVISION')
        repaired = copy.deepcopy(wire)
        for item in repaired['decision']['commitments']:
            if item['commitment_id'] in patches:
                item.update(patches[item['commitment_id']])
        return repaired, repair_request, call

    def _call_decision_wire(self, request, bundle):
        return [request], [self._call(request)]

    def _execute_decision(self, cp_id, bundle, packet, memory, previous):
        request = self._request('DECISION', cp_id, bundle, packet, memory, None)
        requests, calls = self._call_decision_wire(request, bundle)
        request, call = requests[-1], calls[-1]
        wire = call.parsed_json
        raw_ref = self._raw_output(call)
        effective = self._project_decision_bindings(wire, bundle)
        if effective != wire:
            wire = effective
            raw_ref = self._store(wire, 'Z-DECISION-CANDIDATE-' + cp_id,
                                  revision_id='BOUND-' + call.invocation_id)
        try:
            context = self._decision_context(bundle, memory, previous, wire, raw_ref)
        except MemoryUpdateError as exc:
            if str(exc) != 'EVIDENCE_QUOTE_DIFFERS_FROM_PERMITTED_CITATION':
                raise
            original = {'evidence': wire['local_evidence']}
            repair_request = self._quote_repair_request(request, original, call.invocation_id, 1)
            repair_call = self._call(repair_request)
            requests.append(repair_request)
            calls.append(repair_call)
            repaired = self._apply_quote_repair(
                original, repair_call.parsed_json,
                {item.citation_id: item.exact_quote for item in bundle.release.permitted_citations})
            wire = copy.deepcopy(wire)
            wire['local_evidence'] = repaired['evidence']
            raw_ref = self._store(wire, 'Z-DECISION-CANDIDATE-' + cp_id,
                                  revision_id='RECONSTRUCTED-' + repair_call.invocation_id)
            context = self._decision_context(bundle, memory, previous, wire, raw_ref)
        try:
            decision = build_decision(
                bundle, context, wire['decision'], raw_output_ref=raw_ref,
                producer=self._producer(ActorType.MODEL, 'ablation-decision-builder'), created_at=self.clock())
        except DecisionValidationError as exc:
            if str(exc) not in {'CONDITION_REVISION_MUST_EXPLICITLY_SUPERSEDE_LOCKED_HASH',
                                'CONDITION_REVISION_HAS_NO_SEMANTIC_CHANGE'}:
                raise
            wire, repair_request, repair_call = self._repair_commitment_bindings(request, wire, bundle)
            requests.append(repair_request)
            calls.append(repair_call)
            raw_ref = self._store(wire, 'Z-DECISION-CANDIDATE-' + cp_id,
                                  revision_id='RECONSTRUCTED-' + repair_call.invocation_id)
            context = self._decision_context(bundle, memory, previous, wire, raw_ref)
            decision = build_decision(
                bundle, context, wire['decision'], raw_output_ref=raw_ref,
                producer=self._producer(ActorType.MODEL, 'ablation-decision-builder'), created_at=self.clock())
        if decision.completeness_receipt.status != 'PASS':
            raise DevelopmentReplayError('Z_DECISION_INCOMPLETE:' + ','.join(
                item.code for item in decision.completeness_receipt.issues))
        return decision, context, tuple(requests), tuple(calls)

    def _project_decision_bindings(self, wire, bundle):
        return wire

    def _execute_checkpoint(self, cp_id, previous, transition, delta):
        release, packet, bundle = self._replay(cp_id, previous, transition)
        if self.settings.condition == 'Z0':
            decision, context, decision_requests, decision_calls = self._execute_decision(
                cp_id, bundle, packet, None, previous)
            # The decision is already locked before the isolated measurement can exist.
            self._store(decision.plan, decision.plan.object_id, decision.plan.revision_id)
            memory, memory_requests, memory_calls, patches = self._execute_memory(
                cp_id, bundle, release, packet, None, components=('E', 'B', 'U'))
            requests, calls = (*decision_requests, *memory_requests), (*decision_calls, *memory_calls)
        else:
            memory, memory_requests, memory_calls, patches = self._execute_memory(
                cp_id, bundle, release, packet, None)
            decision, context, decision_requests, decision_calls = self._execute_decision(
                cp_id, bundle, packet, memory, previous)
            requests, calls = (*memory_requests, *decision_requests), (*memory_calls, *decision_calls)
        result = DevelopmentCheckpointResult(
            release, packet, bundle.replay, memory, decision, requests, calls, patches, context)
        self._persist_checkpoint_inputs(result)
        return result

    def _receipt_metadata(self, before, after):
        audits = []
        for result in (before, after):
            request = next(item for item in result.requests
                           if item.output_contract == 'PDAC21_Z_DECISION_WITH_SOURCE_BINDINGS_V1')
            visible = json.loads(request.messages[1].content)
            allowed = {COMPONENT_FIELDS[key] for key in self.settings.enabled_memory_components}
            for name in ('current_memory', 'previous_memory'):
                if visible[name] is not None and set(visible[name]) != allowed:
                    raise DevelopmentReplayError('Z_DISABLED_COMPONENT_ENTERED_DECISION')
            if 'candidate_evidence_delta' in visible:
                raise DevelopmentReplayError('Z_REFERENCE_DELTA_ENTERED_DECISION')
            audits.append({
                'checkpoint_id': result.replay.checkpoint_ref.artifact_id,
                'decision_visible_input_sha256': canonical_sha256(visible),
                'current_memory_fields': sorted((visible['current_memory'] or {}).keys()),
                'previous_memory_fields': sorted((visible['previous_memory'] or {}).keys()),
                'decision_context_memory_ref': object_ref(result.decision_context_memory).model_dump(mode='json'),
                'z0_measurement_after_locked_decision': (
                    result.requests[0].output_contract == 'PDAC21_Z_DECISION_WITH_SOURCE_BINDINGS_V1'
                    if self.settings.condition == 'Z0' else None),
                'reference_delta_supplied_to_model': False,
            })
        return {
            'condition': self.settings.condition, 'policy_version': ABLATION_POLICY,
            'enabled_memory_components': list(self.settings.enabled_memory_components),
            'z0_measurement_mode': ('ISOLATED_MEASUREMENT_STEP'
                                    if self.settings.condition == 'Z0' else None),
            'cognitive_measurement_scope': ('ISOLATED_PROBE_NOT_DECISION_INTERNAL_STATE'
                                           if self.settings.condition == 'Z0'
                                           else 'ENABLED_MEMORY_COMPONENTS_ONLY'),
            'input_audits': audits, 'definition_ref': object_ref(self.definition).model_dump(mode='json'),
            'human_review_wait_created': False,
        }
