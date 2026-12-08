from __future__ import annotations

import copy
import json
from dataclasses import asdict, dataclass
from typing import Any

from pancreatic_agent.contracts.pdac_v21.common import (
    ActorType,
    ModelMessage,
    ValidationReceipt,
)
from pancreatic_agent.contracts.pdac_v21.environment import (
    CheckpointTransition,
    ComparabilityAssessment,
    VerificationStatus,
)
from scripts.cohort_construction.p2_pathway_replay.core import clock_at_precision, relation_to_cutoff

from .contracts import ContractValidationError, canonical_json, canonical_sha256, seal
from .decision import DecisionValidationError, build_decision
from .development import (
    DevelopmentCheckpointResult,
    DevelopmentReplayError,
    DevelopmentTransitionRunner,
)
from .memory import MemoryUpdateError, update_memory
from .persistence import AccessContext
from .replay import object_ref
from .semantic_alignment import COMMITMENT_FIELDS, action_alignment, memory_alignment
from .transitions import derive_decision_transition, derive_model_transition


def _task_clock(task):
    value = task.time_boundary_raw or task.time_boundary
    precision = {'DAY': 'date', 'MINUTE': 'minute', 'SECOND': 'second'}.get(task.time_boundary_precision)
    if not value or not precision:
        return None
    # r61 stores the normalized minute with trailing :00. Retain the original
    # minute interval in the existing clock comparator.
    parsed = clock_at_precision(value, precision)
    return parsed if parsed['value'] else None


def _compare(left, right):
    """Historical retrieval uses the same interval order as episode scheduling."""
    return relation_to_cutoff(_task_clock(left), _task_clock(right))


@dataclass(frozen=True)
class ScheduleBlock:
    checkpoint_id: str
    reason: str
    predecessors: tuple[str, ...]


@dataclass(frozen=True)
class EpisodeSchedule:
    steps: tuple[tuple[str, str | None, CheckpointTransition | None], ...]
    frontier: tuple[ScheduleBlock, ...]

    @property
    def status(self):
        return 'COMPLETE' if not self.frontier else 'PARTIAL' if self.steps else 'BLOCKED'

    def executable_steps(self, checkpoint_limit=None):
        if checkpoint_limit is None:
            return self.steps
        if type(checkpoint_limit) is not int or not 1 <= checkpoint_limit <= len(self.steps) + len(self.frontier):
            raise DevelopmentReplayError('INVALID_EPISODE_PREFIX_LENGTH')
        return self.steps[:checkpoint_limit]

    def require_complete(self):
        if self.frontier:
            block = self.frontier[0]
            raise DevelopmentReplayError(block.reason + ':' + block.checkpoint_id)
        return self.steps


def navigation_edge(harness, left, right, task, *, basis):
    before = harness.get_snapshot(left.checkpoint_id)['snapshot']
    after = harness.get_snapshot(right.checkpoint_id)['snapshot']
    binding = canonical_sha256([left.content_sha256, right.content_sha256,
                                before.snapshot_sha256, after.snapshot_sha256])
    edge_id = 'EPISODE-NAV-' + binding[:24]
    return seal(CheckpointTransition(
        object_id=edge_id, revision_id='1', parent_revision_id=None,
        created_at=right.created_at, producer=right.producer, input_bindings=(),
        patient_id=right.patient_id, episode_id=right.episode_id, transition_id=edge_id,
        from_checkpoint_ref=object_ref(left), to_checkpoint_ref=object_ref(right),
        management_question_id=task.management_question_id, relation_type='NAVIGATION_ONLY',
        ordering_evidence=(), comparability_assessment=ComparabilityAssessment(
            status=VerificationStatus.NOT_REVIEWED, reviewer_ref=None, basis=basis,
            review_input_sha256=binding),
        mechanical_receipt=ValidationReceipt(status='PASS', issues=(), input_sha256=binding,
                                               output_sha256=None), independent_review_ref=None,
        independent_validity=VerificationStatus.NOT_REVIEWED, from_snapshot_hash=before.snapshot_sha256,
        to_snapshot_hash=after.snapshot_sha256, analysis_eligibility='INELIGIBLE',
        data_origin=right.data_origin))


def episode_schedule(harness, patient_id, episode_id):
    episode = next((item for item in harness.get_episodes(patient_id) if item.episode_id == episode_id), None)
    if episode is None:
        raise DevelopmentReplayError('EPISODE_PATIENT_BINDING_MISMATCH')
    checkpoints = {item.checkpoint_id: item for item in harness.get_checkpoints(episode_id)}
    expected = {ref.artifact_id for ref in episode.member_checkpoint_refs}
    if set(checkpoints) != expected or not checkpoints:
        raise DevelopmentReplayError('EPISODE_HAS_UNREPLAYABLE_OR_MISSING_CHECKPOINTS')
    tasks = {cp_id: harness.get_task(cp_id)['task'] for cp_id in checkpoints}
    for ref in episode.member_checkpoint_refs:
        cp = checkpoints[ref.artifact_id]
        if (cp.patient_id != patient_id or cp.episode_id != episode_id or object_ref(cp) != ref
                or cp.task_ref != object_ref(tasks[cp.checkpoint_id])):
            raise DevelopmentReplayError('EPISODE_CHECKPOINT_BINDING_MISMATCH')
    clocks = {cp: _task_clock(task) for cp, task in tasks.items()}
    unknown = tuple(cp for cp, value in clocks.items() if value is None)
    if unknown:
        # The unplaced node could precede the proposed initial state.
        return EpisodeSchedule((), tuple(ScheduleBlock(cp, 'EPISODE_CHECKPOINT_CLOCK_UNKNOWN'
            if cp in unknown else 'EPISODE_ORDER_UNESTABLISHED', ()) for cp in checkpoints))
    precedes = {cp: {other for other in checkpoints if other != cp
                     and relation_to_cutoff(clocks[other], clocks[cp]) == 'BEFORE'} for cp in checkpoints}
    edges = {}
    for edge in harness.get_transitions(episode_id):
        if edge.mechanical_receipt.status != 'PASS':
            continue
        left, right = edge.from_checkpoint_ref.artifact_id, edge.to_checkpoint_ref.artifact_id
        if (edge.patient_id != patient_id or edge.episode_id != episode_id or
                left not in checkpoints or right not in checkpoints or
                edge.from_checkpoint_ref != object_ref(checkpoints[left]) or
                edge.to_checkpoint_ref != object_ref(checkpoints[right]) or left not in precedes[right]):
            raise DevelopmentReplayError('EPISODE_EDGE_BINDING_MISMATCH')
        if (left, right) in edges:
            raise DevelopmentReplayError('EPISODE_DUPLICATE_COMPARATOR_EDGE')
        edges[left, right] = edge

    # Count of strict ancestors yields a topological order. Equal counts can
    # affect execution order only, since the state parent is selected below.
    roots = [cp for cp, parents in precedes.items() if not parents]
    if len(roots) != 1:
        return EpisodeSchedule((), tuple(ScheduleBlock(cp, 'EPISODE_INITIAL_CLOCK_AMBIGUOUS'
            if cp in roots else 'EPISODE_PREDECESSOR_BLOCKED', tuple(sorted(precedes[cp])))
            for cp in sorted(checkpoints)))
    rows = []
    blocked = {}
    for cp_id in sorted(checkpoints, key=lambda item: (len(precedes[item]), item)):
        parents = precedes[cp_id]
        frontier = {prior for prior in parents if not any(prior in precedes[item] for item in parents)}
        if len(frontier) > 1:
            comparator = {prior for prior in frontier if (prior, cp_id) in edges}
            if len(comparator) == 1:
                frontier = comparator
            else:
                blocked[cp_id] = ScheduleBlock(cp_id, 'EPISODE_STATE_PARENT_AMBIGUOUS', tuple(sorted(frontier)))
                continue
        prior = next(iter(frontier), None)
        if prior in blocked:
            blocked[cp_id] = ScheduleBlock(cp_id, 'EPISODE_PREDECESSOR_BLOCKED', (prior,))
            continue
        edge = edges.get((prior, cp_id))
        if prior is not None and edge is None:
            edge = navigation_edge(harness, checkpoints[prior], checkpoints[cp_id], tasks[cp_id],
                                   basis='Strict task clock intervals; navigation only.')
        rows.append((cp_id, prior, edge))
    return EpisodeSchedule(tuple(rows), tuple(blocked.values()))


def _dump_ref(ref):
    return ref.model_dump(mode="json") if ref is not None else None


def _resume_state_digest(frame, parent_id, edge):
    return canonical_sha256({
        'parent': parent_id, 'edge': _dump_ref(object_ref(edge)) if edge else None,
        'replay': _dump_ref(object_ref(frame.replay)), 'memory': _dump_ref(object_ref(frame.memory)),
        'decision': _dump_ref(object_ref(frame.plan)), 'completeness': frame.decision.completeness_receipt.model_dump(mode='json'),
        'commitments': [_dump_ref(object_ref(item)) for item in frame.commitments],
        'invocations': [(call.invocation_id, call.request_sha256) for call in frame.calls],
        'operation_execution': frame.operation_execution, 'condition_assessments': frame.condition_assessments,
        'update_type_repairs': frame.update_type_repairs,
        'decision_context': _dump_ref(object_ref(frame.decision_context_memory)) if frame.decision_context_memory else None,
    })


def model_usage(calls):
    fields = ('prompt_tokens', 'completion_tokens', 'total_tokens')
    usage = {field: sum(getattr(item.usage, field) for item in calls)
             if all(getattr(item.usage, field) is not None for item in calls) else None for field in fields}
    known_usage = {field: sum(getattr(item.usage, field) or 0 for item in calls) for field in fields}
    return {'logical_calls': len(calls), 'provider_calls': sum(item.provider_invocation_occurred for item in calls),
            'cache_hits': sum(item.cache_hit for item in calls), 'http_attempts': sum(len(item.attempts) for item in calls),
            'usage': usage, 'known_usage': known_usage, 'usage_missing_calls': sum(item.usage.total_tokens is None for item in calls),
            'errors': [item.error_code or item.status for item in calls if item.status not in {'SUCCESS', 'TOOL_CALLS'}],
            'invocation_ids': [item.invocation_id for item in calls]}


@dataclass(frozen=True)
class EpisodeRun:
    checkpoints: dict[str, DevelopmentCheckpointResult]
    schedule: tuple[tuple[str, str | None, CheckpointTransition | None], ...]
    receipt: dict[str, Any]


class EpisodeRunner(DevelopmentTransitionRunner):
    def __init__(self, *args, purpose='D_evo', memory_strategy='', progress=None, **kwargs):
        super().__init__(*args, purpose=purpose, **kwargs)
        self.progress = progress or (lambda row: None)
        self.memory_strategy = memory_strategy
        self.prompt_hash = canonical_sha256([self.prompt_hash, 'episode-replay-v1', memory_strategy])
        self._all_calls = []
        self._prior_result = None
        self._citation_observations = self.harness.citation_observations(self.settings.patient_id)

    def _record_call(self, call):
        self._all_calls.append(call)

    @staticmethod
    def _citation_aliases(release):
        return {f'SRC-{index:04d}': citation for index, citation in enumerate(release.permitted_citations, 1)}

    def _request(self, stage, cp_id, bundle, packet, memory, delta, *, memory_components=None):
        request = super()._request(stage, cp_id, bundle, packet, memory, delta,
                                   memory_components=memory_components)
        body = json.loads(request.messages[1].content)
        prior = self._prior_result
        if prior:
            prior_sources = {citation.citation_id: citation for citation in prior.release.permitted_citations}
            allowed = {item.citation_id: item for item in bundle.release.permitted_citations}
            current_sources = {}
            for item in allowed.values():
                current_sources.setdefault(item.evidence_version_ref, []).append(item)

            def still_visible(item):
                citation = allowed.get(item['permitted_citation_id'])
                if citation and item['exact_quote'] and item['exact_quote'] in citation.exact_quote:
                    return True
                previous_citation = prior_sources.get(item['permitted_citation_id'])
                return bool(previous_citation and item['exact_quote'] and any(
                    item['exact_quote'] in entry.exact_quote
                    for entry in current_sources.get(previous_citation.evidence_version_ref, ())))

            # Withdrawn source text remains in the private historical revision.
            # Do not expose summaries that could reproduce text being withdrawn.
            prior_sources_withdrawn = any(not any(item.exact_quote in current.exact_quote for current in
                                                 current_sources.get(item.evidence_version_ref, ()))
                                          for item in prior.release.permitted_citations)
            prior_unavailable = any(not still_visible(item.model_dump(mode='json')) for item in prior.memory.evidence)
            for field in ('previous_memory', 'current_memory'):
                visible = body.get(field)
                if visible is None:
                    continue
                denied = {item['model_evidence_id'] for item in visible['evidence'] if not still_visible(item)}
                if denied:
                    visible['evidence'] = [item for item in visible['evidence']
                                           if item['model_evidence_id'] not in denied]
                if (denied or prior_sources_withdrawn) and field == 'previous_memory':
                    # Preserve object identities for the required update links.
                    visible['beliefs'] = [{key: item[key] for key in ('belief_id', 'dimension')}
                                          for item in visible['beliefs']]
                    visible['uncertainties'] = [{'uncertainty_id': item['uncertainty_id']}
                                                for item in visible['uncertainties']]
                    visible['update_log'] = []
                if field == 'current_memory' and (denied or prior_sources_withdrawn):
                    untouched = {item['current_object_id'] for item in visible['update_log']
                                 if item['update_type'] == 'NOT_REASSESSED'}
                    for group, id_field in (('beliefs', 'belief_id'), ('uncertainties', 'uncertainty_id')):
                        visible[group] = [item for item in visible[group] if item[id_field] not in untouched
                                          and not denied.intersection(item['support_evidence_ids']
                                                                     + item.get('conflict_evidence_ids', []))]
                    for item in visible['update_log']:
                        item['reason'] = '[history omitted under current packet scope]'
            if stage == 'DECISION' and (prior_sources_withdrawn or prior_unavailable):
                body['previous_decision'] = {'mode': prior.plan.mode.value, 'previous_plan_ref':
                                             object_ref(prior.plan).model_dump(mode='json'),
                                             'scope_note': 'Earlier free text has been withheld.'}
                body['condition_commitments'] = [{'commitment_id': item.commitment_id,
                                                  'scope_note': 'Earlier condition text withheld; keep locked.'}
                                                 for item in bundle.commitments]
        contract_note = (
            '\nThis is a continuous episode replay. Prior model state is historical and may be projected '
            'for current packet scope. Use only current permitted citations for new observations. '
            'Earlier observations do not become new simply because another report quotes them.'
        )
        if stage == 'MEMORY':
            aliases = self._citation_aliases(bundle.release)
            by_id = {value.citation_id: key for key, value in aliases.items()}
            body['permitted_citations'] = [{
                'citation_id': key, 'exact_quote': citation.exact_quote,
            } for key, citation in aliases.items()]
            if body['previous_memory']:
                body['previous_memory']['update_log'] = []
                for item in body['previous_memory']['evidence']:
                    item['permitted_citation_id'] = by_id.get(item['permitted_citation_id'], '[prior citation]')
            contract_note += ('\nCopy each permitted citation ID from the numbered SRC catalog, including zeroes. '
                              'Copy exact_quote from that same entry. Prefer fewer task-relevant observations '
                              'with short exact excerpts. Do not cite a prior citation placeholder.')
            if self.memory_strategy:
                contract_note += '\nApproved technical memory strategy:\n' + self.memory_strategy
        messages = (ModelMessage(role='system', content=request.messages[0].content + contract_note),
                    ModelMessage(role='user', content=canonical_json(body)))
        return request.model_copy(update={'messages': messages, 'request_id': 'REQ-' + canonical_sha256(
            [request.request_id, [item.model_dump(mode='json') for item in messages]])[:32]})

    def _normalize_memory_candidate(self, candidate, bundle):
        if not isinstance(candidate, dict):
            return candidate, ()
        previous = bundle.previous_memory
        if previous is None:
            return super()._normalize_memory_candidate(candidate, bundle)
        sections = (('E', 'evidence', 'model_evidence_id'), ('B', 'beliefs', 'belief_id'),
                    ('U', 'uncertainties', 'uncertainty_id'))
        if not isinstance(candidate.get('update_log'), list) or any(
                not isinstance(candidate.get(field), list) for _, field, _ in sections):
            return super()._normalize_memory_candidate(candidate, bundle)
        patched = copy.deepcopy(candidate)
        permitted = {item.citation_id for item in bundle.release.permitted_citations}
        supplied = {(item.get('component'), item.get('current_object_id')): item
                    for item in candidate['update_log'] if isinstance(item, dict)}
        logs, changes = [], []
        for component, field, id_field in sections:
            old = {getattr(item, id_field): item.model_dump(mode='json') for item in getattr(previous, field)}
            current = patched[field]
            if any(not isinstance(item, dict) or not isinstance(item.get(id_field), str) for item in current):
                return super()._normalize_memory_candidate(candidate, bundle)
            current_ids = {item[id_field] for item in current}
            if len(current_ids) != len(current):
                return super()._normalize_memory_candidate(candidate, bundle)
            claimed = set()
            for item in current:
                current_id = item[id_field]
                source = supplied.get((component, current_id), {})
                previous_id = current_id if current_id in old else None
                if component == 'B' and previous_id is None:
                    matches = [key for key, value in old.items() if value['dimension'] == item.get('dimension')]
                    if len(matches) == 1 and matches[0] not in current_ids:
                        previous_id = matches[0]
                if previous_id in claimed:
                    previous_id = None
                if previous_id is not None:
                    claimed.add(previous_id)
                kind = ('ADDED' if previous_id is None else
                        'KEPT' if old[previous_id] == item else 'MODIFIED')
                basis = source.get('basis_citation_ids')
                basis = [value for value in basis if isinstance(value, str) and value in permitted] if isinstance(basis, list) else []
                row = {'update_id': 'BIND-' + canonical_sha256([component, current_id])[:24],
                       'component': component, 'previous_object_id': previous_id,
                       'current_object_id': current_id, 'update_type': kind, 'basis_citation_ids': basis,
                       'reason': source.get('reason') or 'Program bound existing model objects; no clinical match was inferred.'}
                if (source.get('previous_object_id'), source.get('update_type')) != (previous_id, kind):
                    changes.append({'component': component, 'current_object_id': current_id,
                        'model_previous_id': source.get('previous_object_id'), 'model_update_type': source.get('update_type'),
                        'previous_object_id': previous_id, 'program_update_type': kind})
                logs.append(row)
        # Bind the ledger to the actual returned objects. Keep the unmodified
        # model wire response as the source for recognizing raw binding defects.
        if logs != candidate['update_log'] and not changes:
            changes.append({'program_update_type': 'UPDATE_LOG_REBOUND_TO_LOCKED_OBJECTS'})
        patched['update_log'] = logs
        return patched, tuple(changes)

    def decode_memory(self, call, bundle):
        candidate = copy.deepcopy(call.parsed_json or {})
        aliases = self._citation_aliases(bundle.release)
        permitted = {item.citation_id: item for item in aliases.values()}
        for item in candidate.get('evidence', ()):
            key = item.get('permitted_citation_id')
            if key in aliases:
                item['permitted_citation_id'] = aliases[key].citation_id
            elif key not in permitted:
                quote = item.get('exact_quote')
                matching = [source for source in permitted.values() if quote and quote in source.exact_quote]
                if len(matching) == 1:
                    item['permitted_citation_id'] = matching[0].citation_id
        for item in candidate.get('update_log', ()):
            basis = item.get('basis_citation_ids', ())
            if isinstance(basis, list):
                item['basis_citation_ids'] = [aliases[key].citation_id if key in aliases else key for key in basis]
        return self._normalize_memory_candidate(candidate, bundle)

    def memory_from_call(self, cp_id, bundle, call):
        candidate, patches = self.decode_memory(call, bundle)
        source = self._store(candidate, 'MEMORY-CANDIDATE-' + cp_id, revision_id=call.invocation_id)
        memory = update_memory(bundle, candidate, raw_output_ref=source,
            memory_policy_version=self.settings.memory_policy_version, system_version=self.settings.system_version,
            episode_id=self.settings.episode_id, producer=self._producer(ActorType.MODEL, 'episode-memory'),
            created_at=self.clock(), enabled_components=self.settings.enabled_memory_components)
        return memory, patches

    def _execute_memory(self, cp_id, bundle, release, packet, delta, *, components=None):
        request = self._request('MEMORY', cp_id, bundle, packet, None, delta, memory_components=components)
        requests, calls = [], []
        for attempt in range(3):
            call = None
            try:
                requests.append(request)
                try:
                    call = self._call(request)
                finally:
                    if self._all_calls and self._all_calls[-1].request_id == request.request_id:
                        call = self._all_calls[-1]
                        calls.append(call)
                memory, patches = self.memory_from_call(cp_id, bundle, call)
                return memory, tuple(requests), tuple(calls), patches
            except (MemoryUpdateError, ContractValidationError, DevelopmentReplayError) as exc:
                if attempt == 2 or call and call.status == 'EXTERNAL_OUTCOME_UNKNOWN':
                    raise
                message = str(exc).split(':', 1)[0]
                self._store({'request_id': request.request_id, 'failure': str(exc)},
                            request.request_id + '-validation-failure')
                # Retry with the exact same patient packet and prior inputs.
                prompt = (request.messages[0].content + '\nRetry after ' + message +
                    '. Return valid JSON. Choose at most 8 task-relevant evidence items. '
                    'For each exact_quote, copy a short contiguous span from its own numbered source. '
                    'Use only existing E IDs for support. Do not include an item if uncertain of the citation.')
                request = request.model_copy(update={
                    'request_id': 'REQ-' + canonical_sha256([request.request_id, attempt, message])[:32],
                    'messages': (ModelMessage(role='system', content=prompt), request.messages[1])})
        raise AssertionError('UNREACHABLE_MEMORY_RETRY')

    def _decode_decision(self, call, bundle):
        candidate = call.parsed_json or {}
        prior = {item.commitment_id: item for item in bundle.commitments}
        values = candidate.get('commitments')
        if not prior or not isinstance(values, list):
            return candidate, self._raw_output(call)
        retained = []
        dropped = []
        for item in values:
            if not isinstance(item, dict) or item.get('commitment_id') not in prior:
                retained.append(item)
                continue
            locked = prior[item['commitment_id']]
            expected = object_ref(locked).model_dump(mode='json')
            old = locked.model_dump(mode='json')
            changed = any(item.get(field, old.get(field)) != old.get(field) for field in COMMITMENT_FIELDS)
            if changed and item.get('supersedes_commitment_ref') == expected and item.get('revision_reason'):
                retained.append(item)
            else:
                # An unbound rewrite cannot replace the inherited commitment.
                # Preserve the proposal in the provider receipt and lock the old version.
                dropped.append(item['commitment_id'])
        if not dropped:
            return candidate, self._raw_output(call)
        filtered = {**candidate, 'commitments': retained}
        self._store({'discarded_unbound_commitment_ids': dropped, 'invocation_id': call.invocation_id},
                    call.invocation_id + '-commitment-binding')
        return filtered, self._store(filtered, call.invocation_id + '-decision-candidate')

    def _build_episode_decision(self, bundle, memory, candidate, raw_ref):
        return build_decision(bundle, memory, candidate, raw_output_ref=raw_ref,
            producer=self._producer(ActorType.MODEL, 'episode-decision'), created_at=self.clock())

    def run_decision(self, cp_id, bundle, packet, memory, *, request=None):
        request = request or self._request('DECISION', cp_id, bundle, packet, memory, None)
        requests, calls = [], []
        for attempt in range(3):
            call = None
            try:
                requests.append(request)
                try:
                    call = self._call(request)
                finally:
                    if self._all_calls and self._all_calls[-1].request_id == request.request_id:
                        call = self._all_calls[-1]
                        calls.append(call)
                candidate, raw_ref = self._decode_decision(call, bundle)
                decision = self._build_episode_decision(bundle, memory, candidate, raw_ref)
                if decision.completeness_receipt.status != 'PASS':
                    raise DevelopmentReplayError('DECISION_INCOMPLETE:' + ','.join(
                        issue.code for issue in decision.completeness_receipt.issues))
                return decision, tuple(requests), tuple(calls)
            except (DecisionValidationError, ContractValidationError, DevelopmentReplayError) as exc:
                message = str(exc) if str(exc).startswith('DECISION_INCOMPLETE:') else str(exc).split(':', 1)[0]
                self._store({'request_id': request.request_id, 'failure': str(exc),
                             'invocation_id': call.invocation_id if call else None},
                            request.request_id + '-validation-failure')
                if attempt == 2 or call and call.status == 'EXTERNAL_OUTCOME_UNKNOWN':
                    raise
                prompt = request.messages[0].content + '\nYour prior response failed this structural requirement: ' + message
                if message == 'CONDITION_REVISION_MUST_EXPLICITLY_SUPERSEDE_LOCKED_HASH':
                    prompt += ('\nOmit unchanged inherited commitments. For a genuine revision use the exact supplied '
                               'ArtifactRef as an object, including the sha256, and give a nonempty revision_reason.')
                request = request.model_copy(update={
                    'request_id': 'REQ-' + canonical_sha256([request.request_id, message, attempt])[:32],
                    'messages': (ModelMessage(role='system', content=prompt), request.messages[1])})
        raise AssertionError('UNREACHABLE_DECISION_RETRY')

    def _execute_checkpoint(self, cp_id, previous, transition, delta):
        release, packet, bundle = self._replay(cp_id, previous, transition)
        memory, memory_requests, memory_calls, update_type_repairs = self._execute_memory(
            cp_id, bundle, release, packet, delta)
        decision, requests, calls = self.run_decision(cp_id, bundle, packet, memory)
        result = DevelopmentCheckpointResult(release, packet, bundle.replay, memory, decision,
            (*memory_requests, *requests), (*memory_calls, *calls), update_type_repairs)
        self._persist_checkpoint_inputs(result)
        return result

    def _run_metadata(self):
        return {}

    def _resume_model_matches(self, checkpoint):
        return checkpoint.memory.producer.model == self.settings.model

    def _episode_call_budget(self, resumed):
        return self.settings.max_model_requests

    def execute_episode(self, *, resume=None, resume_from=None, checkpoint_limit=None, observe=None, schedule_override=None) -> EpisodeRun:
        settings = self.settings
        plan = schedule_override or episode_schedule(self.harness, settings.patient_id, settings.episode_id)
        schedule = plan.executable_steps(checkpoint_limit)
        calls_at_start = len(self._all_calls)
        results = {}
        rows = []
        resumed = resume or {}
        if set(resumed) != {row[0] for row in schedule[:len(resumed)]}:
            raise DevelopmentReplayError('EPISODE_RESUME_MUST_BE_A_CONTIGUOUS_PREFIX')
        self.repository.ensure_run(settings.run_id, settings.patient_id, self.context.purpose,
                                   max_model_requests=self._episode_call_budget(resumed))
        if schedule:
            self._authorize_run([cp for cp, _, _ in plan.steps], resume=bool(resumed or resume_from))
        for cp_id, prior_id, edge in schedule:
            step_id = 'EPISODE-STEP-' + settings.run_id + '-' + cp_id
            prior = results.get(prior_id)
            self._prior_result = prior
            self.progress({'stage': 'CHECKPOINT_STARTED', 'checkpoint_id': cp_id, 'parent': prior_id})
            delta = None
            if edge is not None and edge.relation_type != 'NAVIGATION_ONLY':
                candidates = self.harness.get_evidence_delta(edge.transition_id)
                allowed = {item.evidence_version_ref for item in self.harness.get_snapshot(cp_id)['permitted_citations']}
                # Only expose source metadata when the source is in the current H.
                delta = [{ 'change_type': item.change_type, 'status': item.verification_basis,
                           'evidence_version_ref': item.after_version_ref.model_dump(mode='json')}
                         for item in (*candidates.deltas, *candidates.pending) if item.after_version_ref in allowed]
            try:
                if cp_id in resumed:
                    result = resumed[cp_id]
                    release, packet, bundle = self._replay(cp_id, prior, edge)
                    if (result.release != release or result.packet != packet
                            or result.replay.exact_input_sha256 != bundle.replay.exact_input_sha256
                            or result.memory.system_version != settings.system_version
                            or not self._resume_model_matches(result)
                            or result.memory.memory_policy_version != settings.memory_policy_version):
                        raise DevelopmentReplayError('EPISODE_RESUME_FIXED_BINDING_MISMATCH')
                    for request, call in zip(result.requests, result.calls, strict=True):
                        self.repository.verify_model_result(request, call, self.context)
                    if not result.calls:
                        raise DevelopmentReplayError("RESUME_MODEL_PROVENANCE_REQUIRED")
                    access = AccessContext(settings.patient_id, self.context.purpose, frozenset({step_id}), settings.run_id)
                    row = self.repository.read_registered_json_revision(access, step_id, '1')
                    if row.get('resume_state_sha256') != _resume_state_digest(result, prior_id, edge):
                        raise DevelopmentReplayError('RESUME_STEP_BINDING_MISMATCH')
                    self._persist_checkpoint_inputs(result)
                else:
                    result = self._execute_checkpoint(cp_id, prior, edge, delta)
            except Exception:
                self._store({'checkpoint_id': cp_id, 'completed_checkpoints': list(results),
                             'resources': model_usage(self._all_calls[calls_at_start:])}, 'EPISODE-INTERRUPTED-' + settings.run_id)
                raise
            self.repository.current_run_authorization(settings.run_id)
            results[cp_id] = result
            if cp_id in resumed:
                # Reuse the original comparison artifacts and their original creation times.
                rows.append(row)
                if observe is not None:
                    observe(result, prior, edge)
                self.progress({'stage': 'CHECKPOINT_COMPLETED', 'checkpoint_id': cp_id,
                               'completeness': row['decision_completeness']})
                continue
            row = {'checkpoint_id': cp_id, 'parent_checkpoint_id': prior_id,
                   'resume_state_sha256': _resume_state_digest(result, prior_id, edge),
                   'parent_replay_memory': _dump_ref(result.replay.previous_memory_ref),
                   'parent_replay_decision': _dump_ref(result.replay.previous_decision_ref),
                   'parent_replay_commitments': [_dump_ref(ref) for ref in result.replay.condition_commitment_refs],
                   'memory_ref': _dump_ref(object_ref(result.memory)), 'decision_ref': _dump_ref(object_ref(result.plan)),
                   'commitment_refs': [_dump_ref(object_ref(item)) for item in result.commitments],
                   'decision_completeness': result.decision.completeness_receipt.status,
                   'edge_ref': _dump_ref(object_ref(edge)) if edge else None,
                   'edge_relation': edge.relation_type if edge else None}
            if result.operation_execution is not None:
                row['operation_execution_ref'] = result.operation_execution['execution_ref']
            if result.condition_assessments:
                row['condition_assessment_refs'] = [item['assessment_ref'] for item in result.condition_assessments]
            if edge and prior:
                self._store(edge, edge.object_id, edge.revision_id)
                producer = self._producer(ActorType.PROGRAM, 'episode-state-comparison')
                cognitive = derive_model_transition(edge, prior.memory, result.memory, producer=producer,
                    created_at=self.clock(), require_independent_review=False,
                    citation_versions=self._citation_observations, operation_execution=result.operation_execution)
                decision = derive_decision_transition(object_ref(edge), prior.plan, result.plan,
                    rationale_change='Observed change in model output across two checkpoint requests.',
                    producer=producer, created_at=self.clock(), previous_commitments=prior.commitments,
                    current_commitments=result.commitments)
                row['semantic_alignment'] = {
                    **{group: [asdict(item) for item in rows] for group, rows in memory_alignment(
                        prior.memory, result.memory, self._citation_observations).items()},
                    'ACTION': [asdict(item) for item in action_alignment(prior.plan.actions, result.plan.actions)],
                    'COMMITMENT': list(decision.condition_change_ids),
                }
                row['cognitive_transition_ref'] = _dump_ref(self._store(cognitive, cognitive.object_id, cognitive.revision_id))
                row['decision_transition_ref'] = _dump_ref(self._store(decision, decision.object_id, decision.revision_id))
            rows.append(row)
            self.repository.register_artifact(settings.run_id, self._store(row, step_id), unique_revision=True)
            if observe is not None:
                observe(result, prior, edge)
            self.progress({'stage': 'CHECKPOINT_COMPLETED', 'checkpoint_id': cp_id,
                           'completeness': row['decision_completeness']})
        status = 'BLOCKED' if not schedule else 'PARTIAL' if plan.frontier or len(schedule) < len(plan.steps) else 'COMPLETED'
        receipt = {'status': status, 'schedule_status': plan.status,
                   'frontier': [asdict(block) for block in plan.frontier], 'patient_id': settings.patient_id, 'episode_id': settings.episode_id,
                   'run_id': settings.run_id, 'checkpoints': rows, 'evidence_time_status': 'DEVELOPMENT_PACKET',
                   'strategy_sha256': canonical_sha256(self.memory_strategy), 'formal_research_status': 'NOT_REVIEWED',
                   'resource_use': model_usage((*[call for frame in resumed.values() for call in frame.calls],
                                                *self._all_calls[calls_at_start:])),
                   'new_resource_use': model_usage(self._all_calls[calls_at_start:]), 'resumed_checkpoint_count': len(resumed),
                   'resume_from': resume_from, **self._run_metadata()}
        self._store(receipt, 'EPISODE-RECEIPT-' + settings.run_id)
        return EpisodeRun(results, schedule, receipt)
