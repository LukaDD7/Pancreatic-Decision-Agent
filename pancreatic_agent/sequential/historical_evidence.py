from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Literal

from pydantic import Field, ValidationError, model_validator

from pancreatic_agent.contracts.pdac_v21.common import ContractModel, ModelMessage, NonEmptyStr
from pancreatic_agent.contracts.pdac_v21.environment import PermittedCitation, SnapshotDisposition

from .cognitive_operations import HistoricalCitation, OperationError, SourcePermissions, source_handle, source_segments
from .contracts import ContractValidationError, canonical_json, canonical_sha256, parse_json_bytes
from .development import DevelopmentReplayError
from .episode_harness import EpisodeHarnessError
from .episode_runner import _compare
from .evidence_chronology import CHRONOLOGY_VERSION, CHRONOLOGY_WIRE, application_receipt, evidence_relations
from .memory_skills import HISTORY_TOOL_NAME, SKILL_POLICY, SKILL_TOOL, SKILL_TOOL_NAME, load_selected_skill
from .replay import object_ref

TOOL_NAME = HISTORY_TOOL_NAME
HISTORICAL_OPERATION_WIRE = 'PDAC21_COGNITIVE_OPERATIONS_HISTORY_V1'
HISTORICAL_S0 = 'PDAC21-belief-state-S0-history-v1'
MAX_TOOL_CALLS = 3
MAX_MATCHES = 6
MAX_EXCERPT_CHARACTERS = 400
HISTORICAL_PROMPT = '''You may call retrieve_historical_evidence to inspect permitted earlier source text. Search by a literal clinical term or quote, by source_identity with optional source_version and offsets, or both. The default scope is earlier checkpoints. Use checkpoint IDs from results to bound a later search. Prior Memory is selective. Initial recognition, first inclusion in Memory, first permission in a checkpoint packet, and the time of the clinical event are distinct. A search miss does not establish absence. The tool returns permission and source evidence for you to interpret. Use a returned HIST citation_id and a verbatim quote within its excerpt if you choose to cite that history in an operation. Tool results alone do not update Memory. Decide whether to search, what to search for, and what operations to propose. You may make up to three calls per checkpoint. Return the usual JSON operations when finished.'''


class SourceSelector(ContractModel):
    source_identity: str = Field(pattern=r'^S-[0-9a-f]{12}$')
    source_version: NonEmptyStr | None = Field(default=None, max_length=200)
    start: int | None = Field(default=None, ge=0, description='Start in the selected delivery version, inclusive.')
    end: int | None = Field(default=None, ge=1, description='End in the selected delivery version, exclusive.')

    @model_validator(mode='after')
    def bound_coordinates(self):
        if self.start is not None or self.end is not None:
            if self.source_version is None or self.start is None or self.end is None or self.start >= self.end:
                raise ValueError('Offsets require a version and an increasing start/end pair')
        return self


class CheckpointRange(ContractModel):
    start_checkpoint_id: NonEmptyStr = Field(max_length=200)
    end_checkpoint_id: NonEmptyStr = Field(max_length=200)


class HistoricalQuery(ContractModel):
    query: str | None = Field(default=None, max_length=240, description='Literal clinical term or verbatim source fragment.')
    source_ref: SourceSelector | None = Field(default=None, description='Source identity from the current catalog or a prior result.')
    checkpoint_range: CheckpointRange | None = Field(default=None, description='Inclusive range in this episode through the current checkpoint.')

    @model_validator(mode='after')
    def has_selector(self):
        if (self.query is not None and not self.query.strip()) or (self.query is None and self.source_ref is None):
            raise ValueError('A nonblank query or source identity is required')
        return self


HISTORICAL_TOOL = ({'type': 'function', 'function': {
    'name': TOOL_NAME,
    'description': 'Find literal source excerpts and their permission records in this episode under current source permissions.',
    'parameters': HistoricalQuery.model_json_schema(),
}},)
HISTORICAL_PROFILE = {'version': 'pdac21-historical-evidence-v1', 's0': HISTORICAL_S0,
    'tool_sha256': canonical_sha256(HISTORICAL_TOOL), 'max_calls_per_checkpoint': MAX_TOOL_CALLS,
    'max_matches_per_call': MAX_MATCHES, 'max_excerpt_characters': MAX_EXCERPT_CHARACTERS}


class ExplainedHistoricalQuery(HistoricalQuery):
    intended_use: Literal['CHECK_EARLIER_PERMISSION', 'COMPARE_CLINICAL_EVENT', 'CHECK_REPORT_LINEAGE', 'OTHER'] | None = None


CHRONOLOGY_TOOLS = ({**HISTORICAL_TOOL[0], 'function': {
    **HISTORICAL_TOOL[0]['function'], 'parameters': ExplainedHistoricalQuery.model_json_schema(),
}}, SKILL_TOOL)
CHRONOLOGY_TOOL_PROFILE = {**HISTORICAL_PROFILE, 'version': CHRONOLOGY_VERSION,
                           'skill_policy': SKILL_POLICY, 'max_skill_attempts_per_checkpoint': 1,
                           'tool_sha256': canonical_sha256(CHRONOLOGY_TOOLS)}


@dataclass(frozen=True)
class HistoricalResult:
    response: dict
    citations: dict[str, HistoricalCitation]


def _response(status, matches=(), *, permission_limited=False, incomplete=False, ambiguous=False, unordered=False):
    return HistoricalResult({'status': status, 'matches': list(matches), 'permission_limited': permission_limited,
        'incomplete': incomplete, 'ambiguous': ambiguous, 'checkpoint_order_unestablished': unordered,
        'coverage': 'Literal search of the selected checkpoint packages within current permission. A miss does not establish absence.'}, {})


def _clip(citation, start, end):
    return citation.model_copy(update={'start': start, 'end': end,
        'exact_quote': citation.exact_quote[start - citation.start:end - citation.start]})


class HistoricalEvidence:
    """Read only sealed development releases, with a second check against the current release."""

    def __init__(self, harness, current: SourcePermissions, episode_id: str):
        self.harness, self.current = harness, current
        release = current.release
        self.current_id = release.checkpoint_ref.artifact_id
        self.ledger = harness.evidence_ledger(release.patient_id)
        episode = next((item for item in harness.get_episodes(release.patient_id) if item.episode_id == episode_id), None)
        if episode is None:
            raise OperationError('HISTORY_EPISODE_SCOPE_MISMATCH')
        object_ref(episode)
        members = {ref.artifact_id: ref for ref in episode.member_checkpoint_refs}
        available = {cp.checkpoint_id: cp for cp in harness.get_checkpoints(episode_id)}
        if (release.purpose != 'MODEL_DEVELOPMENT' or release.checkpoint_ref != members.get(self.current_id)
                or self.current_id not in available or not self._valid_checkpoint(available[self.current_id], members, episode)
                or self.harness.development_release(self.current_id)[0] != release
                or not self._valid_snapshot(current)):
            raise OperationError('HISTORY_CURRENT_RELEASE_SCOPE_MISMATCH')
        self.checkpoints = {self.current_id: available[self.current_id]}
        self.incomplete = False
        self.unordered = False
        for cp_id in members.keys() - {self.current_id}:
            relation = self._relation(cp_id, self.current_id)
            if relation == 'AFTER':
                continue
            checkpoint = available.get(cp_id)
            if relation != 'BEFORE' or checkpoint is None or not self._valid_checkpoint(checkpoint, members, episode):
                self.incomplete = True
                self.unordered |= relation != 'BEFORE'
                continue
            self.checkpoints[cp_id] = checkpoint
        self._fragments = {}
        self._scopes = {self.current_id: self.current}

    @staticmethod
    def _valid_checkpoint(checkpoint, members, episode):
        return (checkpoint.patient_id == episode.patient_id and checkpoint.episode_id == episode.episode_id
                and object_ref(checkpoint) == members[checkpoint.checkpoint_id])

    @staticmethod
    def _valid_snapshot(scope):
        snapshot, release = scope.snapshot, scope.release
        return (snapshot.patient_id == release.patient_id and snapshot.checkpoint_ref == release.checkpoint_ref
                and snapshot.task_ref == release.task_ref and len(scope.policy) == len(snapshot.entries))

    def _relation(self, left, right):
        try:
            return _compare(self.harness.get_task(left)['task'], self.harness.get_task(right)['task'])
        except (DevelopmentReplayError, EpisodeHarnessError, KeyError, ValueError):
            return 'UNKNOWN_TIME'

    def _permission_scope(self, cp_id):
        if cp_id not in self._scopes:
            scope = SourcePermissions(self.harness.development_release(cp_id)[0],
                                      self.harness.get_snapshot(cp_id)['snapshot'], self.ledger)
            if (not self._valid_snapshot(scope) or scope.release.checkpoint_ref != object_ref(self.checkpoints[cp_id])
                    or scope.release.purpose != 'MODEL_DEVELOPMENT'):
                raise OperationError('HISTORY_PRIOR_RELEASE_SCOPE_MISMATCH')
            self._scopes[cp_id] = scope
        return self._scopes[cp_id]

    def prior_packet_scopes(self, parent_id):
        scopes, incomplete = {}, self.incomplete
        for cp_id in sorted(self.checkpoints.keys() - {self.current_id}):
            try:
                scopes[cp_id] = self._permission_scope(cp_id)
            except (EpisodeHarnessError, OperationError, KeyError, ContractValidationError):
                incomplete = True
        return tuple(scopes.values()), incomplete, scopes.get(parent_id)

    def _read_checkpoint(self, cp_id):
        if cp_id in self._fragments:
            return self._fragments[cp_id]
        scope = self._permission_scope(cp_id)
        allowed, limited, incomplete = [], False, False
        for original in scope.citations.values():
            entry = scope.policy.get(original.evidence_version_ref)
            version = scope.versions.get(original.evidence_version_ref)
            ref = entry.permitted_citation_ref if entry else None
            if (not entry or entry.disposition != SnapshotDisposition.INCLUDED or not ref or not version
                    or version.patient_id != scope.release.patient_id or version.source_anchor.source_id != original.source_id
                    or ref.artifact_id != original.citation_id or ref.sha256 != canonical_sha256(original.model_dump(mode='json'))
                    or original.end - original.start != len(original.exact_quote)):
                incomplete = True
                continue
            # Record coverage independently of the query so a denied string cannot confirm its own existence.
            segments = tuple(source_segments((original,)))
            limited |= sum(len(item.exact_quote) for item in segments) < len(original.exact_quote)
            for segment in segments:
                fragments = self.current.historical_fragments(segment)
                limited |= segment not in fragments
                allowed.extend((fragment, scope, ref) for fragment in fragments)
        self._fragments[cp_id] = allowed, limited, incomplete
        return self._fragments[cp_id]

    def _range(self, requested):
        if requested is None:
            return set(self.checkpoints) - {self.current_id}, self.incomplete
        left, right = requested.start_checkpoint_id, requested.end_checkpoint_id
        if left not in self.checkpoints or right not in self.checkpoints:
            return None, False
        if left == right:
            return {left}, False
        if self._relation(left, right) != 'BEFORE':
            return None, False
        selected = {left, right}
        incomplete = self.incomplete
        for other in self.checkpoints.keys() - selected:
            before, after = self._relation(left, other), self._relation(other, right)
            if before == after == 'BEFORE':
                selected.add(other)
            elif 'AFTER' not in {before, after}:
                incomplete = True
        return selected, incomplete

    def _times(self, segment: PermittedCitation):
        version = self.current.versions[segment.evidence_version_ref]
        anchor = version.source_anchor
        anchor_hash = canonical_sha256(anchor.model_dump(mode='json'))
        roles = {'EVENT', 'EXAM', 'SAMPLE', 'RECORDED', 'REPORT', 'VERIFIED'}
        # Detached or withheld clock metadata is not a separate permission channel.
        return [{'role': item.role.value, 'value': item.value, 'precision': item.precision.value, 'status': item.status.value}
                for item in version.times if item.role.value in roles and item.value and item.value in segment.exact_quote
                and item.source_anchor_ref and item.source_anchor_ref.artifact_id == anchor.anchor_id
                and item.source_anchor_ref.sha256 == anchor_hash]

    def retrieve(self, raw_arguments: str) -> HistoricalResult:
        try:
            raw = parse_json_bytes(raw_arguments.encode('utf-8'), max_bytes=8192)
            query = HistoricalQuery.model_validate(raw)
        except (ValueError, UnicodeError, ValidationError):
            return _response('INVALID_ARGUMENTS')
        selected, incomplete = self._range(query.checkpoint_range)
        if selected is None:
            return _response('PERMISSION_LIMITED', permission_limited=True)
        text_pattern = re.compile(re.escape(query.query), re.IGNORECASE) if query.query else None
        groups, permitted_fragments = {}, defaultdict(dict)
        limited = False
        for cp_id in sorted(selected):
            try:
                fragments, restricted, missing = self._read_checkpoint(cp_id)
            except (EpisodeHarnessError, OperationError, KeyError, ContractValidationError):
                incomplete = True
                continue
            limited |= restricted
            incomplete |= missing
            for fragment, origin, citation_ref in fragments:
                source_key = (fragment.source_id, fragment.source_version, fragment.permitted_text_sha256, fragment.evidence_version_ref)
                permitted_fragments[source_key].setdefault(cp_id, []).append((fragment, origin, citation_ref))
                segment = fragment
                ref = query.source_ref
                if ref:
                    if source_handle(segment.source_id) != ref.source_identity or (
                            ref.source_version is not None and segment.source_version != ref.source_version):
                        continue
                    if ref.start is not None:
                        start, end = max(segment.start, ref.start), min(segment.end, ref.end)
                        if start >= end:
                            continue
                        segment = _clip(segment, start, end)
                offsets = ((match.start(), match.end()) for match in text_pattern.finditer(segment.exact_quote)) if text_pattern else ((0, 0),)
                for start, end in offsets:
                    left = max(0, start - (MAX_EXCERPT_CHARACTERS - (end - start)) // 2)
                    excerpt = _clip(segment, segment.start + left, min(segment.end, segment.start + left + MAX_EXCERPT_CHARACTERS))
                    if not excerpt.exact_quote.strip():
                        continue
                    key = (*source_key, excerpt.start, excerpt.end, excerpt.exact_quote)
                    groups.setdefault(key, excerpt)
        permissions = {}
        for key, excerpt in groups.items():
            permission = {}
            for cp, spans in permitted_fragments[key[:4]].items():
                for fragment, scope, ref in spans:
                    if (fragment.start <= excerpt.start < excerpt.end <= fragment.end
                            and _clip(fragment, excerpt.start, excerpt.end).exact_quote == excerpt.exact_quote):
                        permission[cp] = (fragment, scope, ref)
                        break
            permissions[key] = permission
        matches, citations = [], {}
        ranked = sorted(groups, key=lambda key: (-len(permissions[key]), key[:3], key[4:6], key[3].sha256))
        for key in ranked[:MAX_MATCHES]:
            excerpt, permission = groups[key], permissions[key]
            earliest = [cp for cp in permission if not any(self._relation(other, cp) == 'BEFORE' for other in permission if other != cp)]
            anchor_cp = earliest[0] if len(earliest) == 1 else min(permission)
            fragment, origin, _ = permission[anchor_cp]
            excerpt = _clip(fragment, excerpt.start, excerpt.end)
            handle = 'HIST-' + canonical_sha256([self.current.release.checkpoint_ref.sha256, excerpt.model_dump(mode='json')])[:20]
            bound = HistoricalCitation(excerpt, origin)
            bound.span(self.current, excerpt.exact_quote, None)
            citations[handle] = bound
            times = self._times(fragment)
            matches.append({'citation_id': handle, 'source_identity': source_handle(excerpt.source_id),
                'source_version': excerpt.source_version, 'permitted_text_sha256': excerpt.permitted_text_sha256,
                'start': excerpt.start, 'end': excerpt.end, 'exact_quote': excerpt.exact_quote,
                'permission_records': [{'checkpoint_id': cp, 'snapshot_sha256': scope.snapshot.snapshot_sha256,
                    'release_sha256': scope.release.content_sha256, 'citation_ref': ref.model_dump(mode='json')}
                    for cp, (_, scope, ref) in sorted(permission.items())],
                'earliest_verified_permission_in_range': earliest[0] if len(earliest) == 1 else None,
                'record_times': times, 'record_time_status': 'SOURCE_REPORTED' if times else 'UNKNOWN',
                'event_time_status': 'SOURCE_REPORTED' if any(t['role'] in {'EVENT', 'EXAM', 'SAMPLE'} for t in times) else 'UNKNOWN'})
        incomplete |= len(ranked) > MAX_MATCHES
        status = 'MATCHED' if matches else 'INCOMPLETE' if incomplete else 'PERMISSION_LIMITED' if limited else 'NO_MATCH'
        result = _response(status, matches, permission_limited=limited, incomplete=incomplete,
                           ambiguous=len(ranked) > 1 or any(row['earliest_verified_permission_in_range'] is None for row in matches),
                           unordered=self.unordered and incomplete)
        return HistoricalResult(result.response, citations)


class HistoricalDialogue:
    """Bind tool responses and citation handles to the current Memory conversation."""

    def __init__(self, evidence: HistoricalEvidence, *, skills=None, focused=False):
        self.evidence = evidence
        self.skills = skills
        self.focused = focused
        self.final_only = False
        self.messages: list[ModelMessage] = []
        self.citations: dict[str, HistoricalCitation] = {}
        self.call_ids: set[str] = set()
        self.retrieval_count = 0
        self.selection_attempted = False
        self.loaded_skill_ref = None

    @property
    def tools(self):
        tools = HISTORICAL_TOOL if self.skills is None else CHRONOLOGY_TOOLS
        if not self.focused:
            return tools
        if self.final_only:
            return ()
        names = set()
        if len(self.evidence.checkpoints) > 1 and self.retrieval_count < MAX_TOOL_CALLS:
            names.add(TOOL_NAME)
        if self.skills and not self.selection_attempted:
            names.add(SKILL_TOOL_NAME)
        return tuple(tool for tool in tools if tool['function']['name'] in names)

    @property
    def output_contract(self):
        return HISTORICAL_OPERATION_WIRE if self.skills is None else CHRONOLOGY_WIRE

    @property
    def tool_choice(self):
        if self.focused:
            return 'auto' if self.tools else None
        can_select = self.skills is not None and not self.selection_attempted
        return 'auto' if self.retrieval_count < MAX_TOOL_CALLS or can_select else 'none'

    def bind(self, request):
        messages = (*request.messages[:2], *self.messages)
        request_id = request.request_id if messages == request.messages and request.tool_choice == self.tool_choice and request.tools == self.tools else (
            'REQ-' + canonical_sha256([request.request_id, [item.model_dump(mode='json') for item in messages], self.tool_choice])[:32])
        return request.model_copy(update={'messages': messages, 'request_id': request_id,
                                          'tools': self.tools, 'tool_choice': self.tool_choice})

    def authorize(self, request):
        if (request.output_contract != self.output_contract or request.tools != self.tools
                or request.tool_choice != self.tool_choice or request.messages[2:] != tuple(self.messages)):
            raise OperationError('HISTORY_TOOL_UNAUTHORIZED_REQUEST')

    def observe_terminal_failure(self, request, call):
        if (self.focused and request.tools and call.status == 'PARSE_ERROR'
                and call.error_code in {'PROVIDER_OUTPUT_NOT_STRICT_JSON', 'PROVIDER_OUTPUT_NOT_OBJECT'}):
            self.final_only = True

    def chronology_receipt(self, applied, assessments, application, previous, revisions, aliases, *, moves=()):
        parent_id = previous.checkpoint_ref.artifact_id if previous else None
        prior_scopes, incomplete, parent = self.evidence.prior_packet_scopes(parent_id)
        return {'version': CHRONOLOGY_VERSION, **({'binding_moves': list(moves)} if moves else {}),
                'relations': evidence_relations(
            applied, assessments, old_revisions=revisions, scope=self.evidence.current, ordered_prior_scopes=prior_scopes,
            prior_incomplete=incomplete, state_parent_scope=parent, has_state_parent=previous is not None,
            aliases=aliases, historical_aliases=self.citations),
            'skill_application': application_receipt(applied, application, self.loaded_skill_ref)}

    def _retrieve(self, arguments):
        if self.skills is None:
            result = self.evidence.retrieve(arguments)
            return result, {}
        try:
            query = ExplainedHistoricalQuery.model_validate(parse_json_bytes(arguments.encode('utf-8'), max_bytes=8192))
        except (ValueError, UnicodeError, ValidationError):
            return _response('INVALID_ARGUMENTS'), {'intended_use': None, 'skill_visible_to_model': self.loaded_skill_ref}
        result = self.evidence.retrieve(canonical_json(query.model_dump(mode='json', exclude={'intended_use'})))
        return result, {'intended_use': query.intended_use, 'skill_visible_to_model': self.loaded_skill_ref,
                        'tool_listed_in_loaded_skill': (any(skill.skill_id == self.loaded_skill_ref['skill_id']
                            and TOOL_NAME in skill.allowed_tools for skill in self.skills)
                            if self.loaded_skill_ref else None)}

    def receive(self, request, call):
        self.authorize(request)
        ids = {item.id for item in call.tool_calls}
        names = [item.function.name for item in call.tool_calls]
        retrievals, selections = names.count(TOOL_NAME), names.count(SKILL_TOOL_NAME)
        if (call.status != 'TOOL_CALLS' or self.tool_choice != 'auto' or not ids
                or len(ids) != len(call.tool_calls) or ids & self.call_ids
                or any(name not in {tool['function']['name'] for tool in request.tools} for name in names)
                or len(ids) != retrievals + selections or self.retrieval_count + retrievals > MAX_TOOL_CALLS
                or selections > (1 if self.skills is not None and not self.selection_attempted else 0)):
            raise OperationError('HISTORY_TOOL_CALL_NOT_ALLOWED')
        messages = [ModelMessage(role='assistant', content=call.raw_content, tool_calls=call.tool_calls)]
        rows, citations = [], {}
        selected = None
        for item in call.tool_calls:
            if item.function.name == TOOL_NAME:
                result, metadata = self._retrieve(item.function.arguments)
                response = result.response
                citations.update(result.citations)
            else:
                response, selected = load_selected_skill(item.function.arguments, self.skills)
                metadata = {'selected_skill': selected}
            rows.append({'tool_call': item.model_dump(mode='json'), 'response': response, **metadata})
            messages.append(ModelMessage(role='tool', tool_call_id=item.id, content=canonical_json(response)))
        self.messages.extend(messages)
        self.citations.update(citations)
        self.call_ids.update(ids)
        self.retrieval_count += retrievals
        if selections:
            self.selection_attempted = True
            self.loaded_skill_ref = selected
        return rows
