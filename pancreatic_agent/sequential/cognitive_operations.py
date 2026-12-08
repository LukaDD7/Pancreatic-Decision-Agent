from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import Field, ValidationError

from pancreatic_agent.contracts.pdac_v21.common import (
    ArtifactRef,
    ContractModel,
    NonEmptyStr,
)
from pancreatic_agent.contracts.pdac_v21.environment import PermittedCitation, SnapshotDisposition
from pancreatic_agent.contracts.pdac_v21.memory_decision import (
    BeliefDimension,
    CognitiveBelief,
    MemoryUpdate,
)

from .belief_state import (
    BELIEF_STATE_DICTIONARY, BELIEF_STATE_POLICY, BELIEF_TYPES, FULL_BELIEF_FIELDS,
    FULL_UNCERTAINTY_FIELDS, TYPED_CONTEXT_FIELDS,
)
from .contracts import canonical_json, canonical_sha256, verify_sealed
from .memory import _COMPONENTS, MemoryUpdateError
from .replay import object_ref
from .semantic_alignment import normalized_label

OPERATION_POLICY = 'PDAC21-cognitive-operations-1'
BELIEF_DICTIONARY = 'pdac-v21-clinical-dictionary-draft-1.0'
STATE_ROLE = 'cognitive-object-revision-manifest'
MASK = re.compile(r'\[(?:[^\[\]\n]*已遮蔽|REDACTED|MASKED)\]', re.IGNORECASE)
HISTORICAL_DENIALS = {'FUTURE_INFORMATION', 'WITHHELD', 'EXPERIMENT_WITHHELD', 'WITHDRAWN',
                      'SOURCE_WITHDRAWN', 'REVOKED', 'SOURCE_REVOKED', 'PERMISSION_REVOKED'}
TEMP = re.compile(r'^new_[a-zA-Z0-9_]{1,32}$')
UAcquisition = Literal['AVAILABLE', 'PARTIALLY_AVAILABLE', 'MISSING', 'PLANNED', 'UNKNOWN']
EChange = Literal['NEW_OBSERVATION', 'HISTORICAL_OBSERVATION', 'SOURCE_REVISION', 'REINTERPRETATION']


class OperationError(MemoryUpdateError):
    def __init__(self, code: str, index: int | None = None, detail: str | dict | None = None):
        self.code, self.index, self.detail = code, index, detail
        super().__init__(code)


class CognitiveOperation(ContractModel):
    operation: Literal['ADD', 'REVISE', 'RETAIN', 'REASSESS', 'RESOLVE', 'REOPEN']
    component: Literal['E', 'B', 'U']
    target: NonEmptyStr
    expected_revision: NonEmptyStr | None = None
    changes: dict[str, Any] = Field(default_factory=dict)
    basis_evidence_ids: tuple[NonEmptyStr, ...] = ()
    reason: NonEmptyStr
    evidence_change: EChange | None = None
    possible_same_as: NonEmptyStr | None = None
    refines: NonEmptyStr | None = None


class CognitiveOperations(ContractModel):
    operations: tuple[CognitiveOperation, ...]


class BeliefStateOperation(CognitiveOperation):
    depends_on_belief_ids: tuple[NonEmptyStr, ...] | None = None


class BeliefStateOperations(ContractModel):
    operations: tuple[BeliefStateOperation, ...]


class SourceSpan(ContractModel):
    citation_id: NonEmptyStr
    source_id: NonEmptyStr
    source_version: NonEmptyStr
    permitted_text_sha256: NonEmptyStr
    evidence_version_ref: ArtifactRef
    start: int
    end: int
    exact_quote: NonEmptyStr
    historical_checkpoint_ref: ArtifactRef | None = Field(default=None, exclude_if=lambda ref: ref is None)


class ObjectRevision(ContractModel):
    object_id: NonEmptyStr
    revision_id: NonEmptyStr
    component: Literal['E', 'B', 'U']
    parent_ref: ArtifactRef | None
    value_sha256: NonEmptyStr
    origin_checkpoint_ref: ArtifactRef
    source: SourceSpan | None
    basis: tuple[SourceSpan, ...]
    evidence_revision_refs: tuple[ArtifactRef, ...]
    undeclared_dependency: bool
    acquisition: UAcquisition | None
    refines: ArtifactRef | None
    belief_dependency_refs: tuple[ArtifactRef, ...] = Field(default=(), exclude_if=lambda refs: not refs)

    def ref(self) -> ArtifactRef:
        return artifact_ref(self.object_id, self.revision_id, self.model_dump(mode='json'))


def artifact_ref(identity, revision, body):
    return ArtifactRef(artifact_id=identity, revision_id=revision, sha256=canonical_sha256(body),
                       hash_domain='CANONICAL_JSON_SHA256', media_type='application/json')


def read_revisions(memory, read):
    if memory is None:
        return {}
    verify_sealed(memory)
    refs = [item for item in memory.input_bindings if item.role == STATE_ROLE]
    if len(refs) != 1:
        raise OperationError('MEMORY_REVISION_MANIFEST_NOT_PINNED')
    binding = refs[0]
    ref = ArtifactRef(artifact_id=binding.artifact_id, revision_id=binding.revision_id, sha256=binding.sha256,
                      hash_domain='CANONICAL_JSON_SHA256', media_type='application/json')
    manifest = json.loads(read(ref))
    if (manifest['checkpoint_ref'] != memory.checkpoint_ref.model_dump(mode='json')
            or manifest['run_id'] != memory.run_id):
        raise OperationError('MEMORY_REVISION_MANIFEST_SCOPE_MISMATCH')
    revisions = {}
    for wire_ref in manifest['objects']:
        object_pointer = ArtifactRef.model_validate(wire_ref)
        item = ObjectRevision.model_validate_json(read(object_pointer), strict=True)
        if item.ref() != object_pointer or item.object_id in revisions:
            raise OperationError('MEMORY_REVISION_IDENTITY_MISMATCH')
        revisions[item.object_id] = item
    objects = model_objects(memory)
    if revisions.keys() != objects.keys():
        raise OperationError('MEMORY_REVISION_MANIFEST_OBJECT_SET_MISMATCH')
    for identity, (component, value) in objects.items():
        item = revisions[identity]
        if item.component != component or item.value_sha256 != canonical_sha256(value.model_dump(mode='json')):
            raise OperationError('MEMORY_OBJECT_REVISION_MISMATCH')
    return revisions


def source_handle(source_id):
    return 'S-' + canonical_sha256(source_id)[:12]


def model_objects(memory):
    return {getattr(value, id_field): (component, value) for component, (field, _, id_field) in _COMPONENTS.items()
            for value in getattr(memory, field)} if memory else {}


def source_segments(citations):
    for citation in citations:
        text = citation.exact_quote
        start = 0
        for mask in MASK.finditer(text):
            if text[start:mask.start()].strip():
                yield citation.model_copy(update={'start': citation.start + start, 'end': citation.start + mask.start(),
                                                 'exact_quote': text[start:mask.start()]})
            start = mask.end()
        if text[start:].strip():
            yield citation.model_copy(update={'start': citation.start + start, 'exact_quote': text[start:]})


class SourcePermissions:
    def __init__(self, release, snapshot, ledger):
        if object_ref(snapshot) != release.snapshot_ref or ledger.patient_id != release.patient_id:
            raise OperationError('SOURCE_PERMISSION_SCOPE_MISMATCH')
        self.release = release
        self.snapshot = snapshot
        self.citations = {item.citation_id: item for item in release.permitted_citations}
        self.by_source: dict[str, list[PermittedCitation]] = defaultdict(list)
        for item in release.permitted_citations:
            self.by_source[item.source_id].append(item)
        self.policy = {item.evidence_version_ref: item for item in snapshot.entries}
        self.versions = {object_ref(item): item for item in ledger.versions}

    def span(self, source: PermittedCitation, quote: str, occurrence: int | None) -> SourceSpan:
        original = self.citations.get(source.citation_id)
        if (original is None or not original.start <= source.start <= source.end <= original.end
                or source != original.model_copy(update={'start': source.start, 'end': source.end,
                    'exact_quote': original.exact_quote[source.start - original.start:source.end - original.start]})):
            raise OperationError('CITATION_OUTSIDE_CURRENT_H')
        return self.extract_span(source, quote, occurrence)

    @staticmethod
    def extract_span(source, quote, occurrence):
        if not isinstance(quote, str) or not quote.strip() or type(occurrence) not in (int, type(None)):
            raise OperationError('INVALID_EXACT_QUOTE_SELECTOR')
        matches = [x.start() for x in re.finditer('(?=' + re.escape(quote) + ')', source.exact_quote)]
        if not matches:
            raise OperationError('QUOTE_NOT_VERBATIM')
        if occurrence is None and len(matches) != 1:
            raise OperationError('QUOTE_OCCURRENCE_AMBIGUOUS', detail=f'{len(matches)} verbatim matches within the selected span.')
        if occurrence is not None and not 1 <= occurrence <= len(matches):
            raise OperationError('QUOTE_OCCURRENCE_OUT_OF_RANGE')
        start = matches[(occurrence or 1) - 1]
        end = start + len(quote)
        if any(mask.start() < end and start < mask.end() for mask in MASK.finditer(source.exact_quote)):
            raise OperationError('EXPERIMENT_MASK_IS_NOT_EVIDENCE')
        return SourceSpan(citation_id=source.citation_id, source_id=source.source_id,
                          source_version=source.source_version, permitted_text_sha256=source.permitted_text_sha256,
                          evidence_version_ref=source.evidence_version_ref,
                          start=source.start + start, end=source.start + end, exact_quote=quote)

    def historical_fragments(self, segment: PermittedCitation) -> tuple[PermittedCitation, ...]:
        """Intersect a bound, unmasked historical segment with today's permission."""
        policy = self.policy.get(segment.evidence_version_ref)
        version = self.versions.get(segment.evidence_version_ref)
        if (not policy or not version or version.patient_id != self.release.patient_id
                or version.source_anchor.source_id != segment.source_id
                or policy.reason_code in HISTORICAL_DENIALS
                or MASK.search(segment.exact_quote)):
            return ()
        candidates = self.by_source.get(segment.source_id, ())
        if policy.disposition == SnapshotDisposition.EXCLUDED and policy.reason_code == 'PERMITTED_HISTORICAL_SOURCE':
            # A competing current projection may carry a mask or a replacement version.
            return (segment,) if not candidates else ()
        if policy.disposition != SnapshotDisposition.INCLUDED:
            return ()
        fragments = []
        for current in source_segments(candidates):
            if (current.evidence_version_ref, current.source_version, current.permitted_text_sha256) != (
                    segment.evidence_version_ref, segment.source_version, segment.permitted_text_sha256):
                continue
            start, end = max(segment.start, current.start), min(segment.end, current.end)
            text = segment.exact_quote[start - segment.start:end - segment.start]
            if start < end and text.strip() and text == current.exact_quote[start - current.start:end - current.start]:
                fragments.append(segment.model_copy(update={'start': start, 'end': end, 'exact_quote': text}))
        return tuple({(item.start, item.end): item for item in fragments}.values())

    def status(self, span: SourceSpan) -> str:
        if span.historical_checkpoint_ref is not None:
            segment = PermittedCitation.model_validate(span.model_dump(exclude={'historical_checkpoint_ref'}))
            if segment in self.historical_fragments(segment):
                return 'CURRENTLY_PERMITTED' if self.by_source.get(span.source_id) else 'PERMITTED_HISTORY'
            return 'HISTORICAL_PERMISSION_UNESTABLISHED'
        policy = self.policy.get(span.evidence_version_ref)
        candidates = self.by_source.get(span.source_id, ())
        if policy and policy.reason_code in {'FUTURE_INFORMATION', 'WITHHELD', 'EXPERIMENT_WITHHELD'}:
            return 'EXPLICITLY_WITHHELD'
        for citation in candidates:
            if citation.evidence_version_ref != span.evidence_version_ref:
                continue
            if citation.permitted_text_sha256 == span.permitted_text_sha256:
                if (citation.start <= span.start <= span.end <= citation.end
                        and citation.exact_quote[span.start - citation.start:span.end - citation.start] == span.exact_quote):
                    return 'CURRENTLY_PERMITTED'
            elif citation.exact_quote.count(span.exact_quote) == 1:
                start = citation.exact_quote.index(span.exact_quote)
                end = start + len(span.exact_quote)
                if all(end <= mask.start() or mask.end() <= start for mask in MASK.finditer(citation.exact_quote)):
                    return 'CURRENTLY_PERMITTED'
        if not candidates and policy and policy.reason_code in {'OUTSIDE_TASK_SCOPE', 'PERMITTED_HISTORICAL_SOURCE'}:
            return 'PERMITTED_HISTORY'
        return 'SPAN_OUTSIDE_CURRENT_PERMISSION' if candidates else 'HISTORICAL_PERMISSION_UNESTABLISHED'

    def permits(self, span: SourceSpan) -> bool:
        return self.status(span) in {'CURRENTLY_PERMITTED', 'PERMITTED_HISTORY'}

    def same_anchored_span(self, prior: SourceSpan, proposed: SourceSpan) -> bool:
        if ((prior.source_id, prior.evidence_version_ref, prior.exact_quote)
                != (proposed.source_id, proposed.evidence_version_ref, proposed.exact_quote)):
            return False
        if prior.permitted_text_sha256 == proposed.permitted_text_sha256:
            return (prior.start, prior.end) == (proposed.start, proposed.end)
        # A CP-specific mask can move an unchanged literal within a projection.
        # Require a unique location in the full current permitted source.
        current = self.citations.get(proposed.citation_id)
        return (current is not None and self.permits(prior) and current.exact_quote.count(proposed.exact_quote) == 1
                and current.start + current.exact_quote.index(proposed.exact_quote) == proposed.start)


    def authorizes_revision(self, old: SourceSpan, new: SourceSpan) -> bool:
        before = self.versions.get(old.evidence_version_ref)
        after = self.versions.get(new.evidence_version_ref)
        if (not before or not after or old.source_id != new.source_id or before.evidence_id != after.evidence_id
                or old.evidence_version_ref == new.evidence_version_ref):
            return False
        left, right = before.source_anchor, after.source_anchor
        same_scope = old.exact_quote == new.exact_quote or (
            left.coordinate_unit == right.coordinate_unit == 'ORIGINAL_FIELD_PATH'
            and left.field_path == right.field_path)
        return same_scope and any(
            item.relation_type == 'SUPERSEDES' and item.target_version_ref == old.evidence_version_ref
            and item.status.value in {'VALID', 'SOURCE_SUPPORTED'} for item in after.relations)

    def historical_version_status(self, old: SourceSpan) -> str | None:
        visible = {item.evidence_version_ref for item in self.citations.values()}
        for ref in visible:
            version = self.versions.get(ref)
            if version:
                for relation in version.relations:
                    if (relation.target_version_ref == old.evidence_version_ref
                            and relation.status.value in {'VALID', 'SOURCE_SUPPORTED'}
                            and relation.relation_type in {'SUPERSEDES', 'INVALIDATES'}):
                        return 'SUPERSEDED' if relation.relation_type == 'SUPERSEDES' else 'INVALIDATED'
        return None


@dataclass(frozen=True)
class HistoricalCitation:
    citation: PermittedCitation
    origin: SourcePermissions

    def span(self, current: SourcePermissions, quote, occurrence):
        span = self.origin.span(self.citation, quote, occurrence).model_copy(
            update={'historical_checkpoint_ref': self.origin.release.checkpoint_ref})
        if not current.permits(span):
            raise OperationError('HISTORICAL_CITATION_OUTSIDE_CURRENT_PERMISSION')
        return span


@dataclass(frozen=True)
class WorkingMemory:
    body: dict[str, list[dict[str, Any]]]
    ids: frozenset[str]
    redactions: dict[str, str]
    refreshable_beliefs: dict[str, str]


WITHHELD_SCOPE_PROJECTION = 'WITHHELD_BELIEF_SCOPE_V1'
UNSCOPED_REFRESH_PROJECTION = 'UNSCOPED_BELIEF_REFRESH_V2'


def prior_memory_body(memory, revisions, view, *, typed, withheld_scope_projection=None):
    if memory is None:
        return None
    body = {key: list(values) for key, values in view.body.items()}
    objects = model_objects(memory)
    for identity, rev in view.refreshable_beliefs.items():
        value = objects[identity][1]
        if withheld_scope_projection == UNSCOPED_REFRESH_PROJECTION and value.clinical_scope is not None:
            # The actor has no permitted way to identify this judgment's clinical scope.
            continue
        row = {'belief_id': identity, 'revision': rev, 'dimension': value.dimension.value, 'visibility': 'WITHHELD'}
        if typed:
            row['belief_type'] = value.belief_type
            if withheld_scope_projection in {WITHHELD_SCOPE_PROJECTION, UNSCOPED_REFRESH_PROJECTION}:
                row['scope_status'] = 'UNSCOPED' if value.clinical_scope is None else 'WITHHELD'
        body['beliefs'].append(row)
    if typed:
        body['uncertainties'].extend({'uncertainty_id': identity, 'revision': revisions[identity].revision_id,
                                     'visibility': 'WITHHELD'}
                                    for identity in view.redactions if objects[identity][0] == 'U')
    return body


def _remove_withheld_dependents(eligible, revisions, redactions):
    # A derived object cannot carry text from an unavailable premise, including transitively.
    while True:
        withheld = {key for key in eligible if any(ref.artifact_id not in eligible for ref in
                    (*revisions[key].evidence_revision_refs, *revisions[key].belief_dependency_refs))}
        if not withheld:
            return
        for key in withheld:
            redactions[key] = 'REFERENCED_COGNITIVE_BASIS_WITHHELD'
        eligible.difference_update(withheld)


def working_memory(memory, revisions, scope, *, reassessments=None, typed=False) -> WorkingMemory:
    groups = {field: [] for field, _, _ in _COMPONENTS.values()}
    visible, redactions, refreshable = set(), {}, {}
    objects = model_objects(memory)
    if typed:
        for identity, (_, value) in objects.items():
            revision = revisions[identity]
            if revision.undeclared_dependency and revision.origin_checkpoint_ref != scope.release.checkpoint_ref:
                redactions[identity] = 'UNDECLARED_HISTORICAL_DEPENDENCY'
            reason = next((scope.status(span) for span in revision.basis if not scope.permits(span)), None)
            if reason:
                redactions[identity] = reason
        eligible = set(objects) - redactions.keys()
        _remove_withheld_dependents(eligible, revisions, redactions)
    for identity, (component, value) in objects.items():
        revision = revisions.get(identity)
        if revision is None or revision.value_sha256 != canonical_sha256(value.model_dump(mode='json')):
            raise OperationError('MEMORY_OBJECT_REVISION_MISMATCH')
        if revision.undeclared_dependency and revision.origin_checkpoint_ref != scope.release.checkpoint_ref:
            redactions[identity] = 'UNDECLARED_HISTORICAL_DEPENDENCY'
        for span in revision.basis:
            if not scope.permits(span):
                redactions[identity] = scope.status(span)
                break
        if set(getattr(value, 'support_evidence_ids', ()) + getattr(value, 'conflict_evidence_ids', ())) - visible:
            redactions.setdefault(identity, 'REFERENCED_EVIDENCE_WITHHELD')
        if identity in redactions:
            if component == 'B':
                refreshable[identity] = revision.revision_id
            continue
        body = value.model_dump(mode='json')
        body['revision'] = revision.revision_id
        if reassessments is not None:
            body['last_checkpoint_status'] = reassessments.get(identity)
        if revision.source:
            body.pop('permitted_citation_id')
            body['source'] = {
                'identity': source_handle(revision.source.source_id), 'version': revision.source.source_version,
                'citation_id': revision.source.citation_id, 'start': revision.source.start, 'end': revision.source.end,
                'permission': scope.status(revision.source),
                'historical_version_status': scope.historical_version_status(revision.source),
            }
        if component in {'B', 'U'}:
            stale = [ref.artifact_id for ref in revision.evidence_revision_refs
                     if ref.artifact_id in revisions and ref != revisions[ref.artifact_id].ref()]
            if stale:
                body['basis_evidence_has_new_revision'] = sorted(set(stale))
            if typed:
                body['belief_dependencies'] = [
                    {'belief_id': ref.artifact_id, 'basis_revision': ref.revision_id,
                     'current_revision': revisions[ref.artifact_id].revision_id,
                     'has_new_revision': revisions[ref.artifact_id].ref() != ref,
                     'checkpoint_assessment': (reassessments or {}).get(ref.artifact_id)}
                    for ref in revision.belief_dependency_refs]
        if component == 'U':
            body['evidence_availability'] = revision.acquisition
        groups[_COMPONENTS[component][0]].append(body)
        visible.add(identity)
    return WorkingMemory(groups, frozenset(visible), redactions, refreshable)


@dataclass(frozen=True)
class AppliedOperations:
    components: dict[str, tuple[Any, ...]]
    revisions: dict[str, ObjectRevision]
    changes: tuple[dict[str, Any], ...]
    update_log: tuple[MemoryUpdate, ...]
    binding_moves: tuple[dict[str, Any], ...] = ()


QUOTE_LAYOUT_POLICY = 'WHOLE_PASSAGE_SENTENCE_BREAK_V1'


def restore_quote_layout(passage, quote, occurrence):
    """Recover the exact whole passage when the only omitted characters are line breaks between sentences."""
    if occurrence is None and isinstance(quote, str) and quote.strip():
        flattened = re.sub(r'(?<=[。！？])\n+', '', passage.exact_quote)
        if flattened == quote:
            return passage.exact_quote
    return quote


def _payload(operation, old, *, aliases, historical_aliases, scope, typed, quote_layout_policy):
    component = operation.component
    changes = dict(operation.changes)
    if typed and component == 'B' and old is None:
        changes.setdefault('reason', operation.reason)
    value = old.model_dump(mode='json') if old else {}
    source = None
    acquisition = changes.pop('evidence_availability', None) if component == 'U' else None
    if component == 'U' and acquisition not in (None, 'AVAILABLE', 'PARTIALLY_AVAILABLE', 'MISSING', 'PLANNED', 'UNKNOWN'):
        raise OperationError('INVALID_EVIDENCE_AVAILABILITY')
    if component == 'E' and (not old or {'citation_id', 'exact_quote', 'occurrence'} & changes.keys()):
        alias = changes.pop('citation_id', None)
        quote, occurrence = changes.pop('exact_quote', None), changes.pop('occurrence', None)
        if isinstance(alias, str) and alias in aliases:
            passage = aliases[alias]
            if quote_layout_policy == QUOTE_LAYOUT_POLICY:
                quote = restore_quote_layout(passage, quote, occurrence)
            source = scope.span(passage, quote, occurrence)
        elif isinstance(alias, str) and alias in historical_aliases:
            source = historical_aliases[alias].span(scope, quote, occurrence)
        else:
            raise OperationError('CITATION_OUTSIDE_CURRENT_H')
        changes.update(permitted_citation_id=source.citation_id, exact_quote=source.exact_quote)
    id_field = _COMPONENTS[component][2]
    if id_field in changes or (component == 'B' and 'dictionary_version' in changes):
        raise OperationError('PROGRAM_OWNED_IDENTITY_OR_DICTIONARY')
    identity_fields = {'E': ('reported_clinical_object',), 'B': ('dimension',), 'U': ('question',)}[component]
    if typed and component == 'B':
        identity_fields += ('belief_type', 'clinical_scope')
    if old:
        for field in identity_fields:
            if field in changes and changes.pop(field) != value[field]:
                raise OperationError('IMMUTABLE_CLINICAL_OBJECT_FIELD', detail='changes.' + field)
    if component == 'E' and 'permitted_citation_id' in changes and source is None:
        raise OperationError('PROGRAM_OWNED_SOURCE_BINDING')
    if component == 'U' and old:
        if operation.operation in {'RESOLVE', 'REOPEN'}:
            destination = 'RESOLVED' if operation.operation == 'RESOLVE' else 'UNRESOLVED'
            if ('status' in changes and changes['status'] != destination) or (
                    (old.status.value == 'RESOLVED') != (operation.operation == 'REOPEN')):
                raise OperationError('INVALID_RESOLVE_OR_REOPEN_TRANSITION')
            changes['status'] = destination
        elif changes.get('status', old.status.value) != old.status.value and (
                'RESOLVED' in (changes['status'], old.status.value)):
            raise OperationError('USE_RESOLVE_OR_REOPEN')
    return {**value, **changes}, source, acquisition


def _parse(model, payload, code):
    try:
        return model.model_validate_json(canonical_json(payload), strict=True)
    except ValidationError as exc:
        fields = ','.join('.'.join(map(str, error['loc'])) + '=' + error['type']
                          for error in exc.errors(include_input=False)[:8])
        raise OperationError(code, detail=fields) from exc


def bind_operation_metadata(candidate, fields):
    """Move explicitly supplied operation metadata out of the object fields."""
    operations = candidate.get('operations') if isinstance(candidate, dict) else None
    if not isinstance(operations, (list, tuple)):
        return candidate, ()
    bound = list(operations)
    moves = []
    for index, row in enumerate(operations):
        if not isinstance(row, dict) or not isinstance(row.get('changes'), dict):
            continue
        component, action = row.get('component'), row.get('operation')
        permitted = []
        if component == 'E':
            permitted.append(('event_assessment', 'DUPLICATE_EVENT_ASSESSMENT_BINDING'))
            if action == 'ADD':
                permitted.append(('evidence_change', 'DUPLICATE_EVIDENCE_CHANGE_BINDING'))
        elif component in ('B', 'U') and action != 'RETAIN':
            permitted.append(('depends_on_belief_ids', 'DUPLICATE_BELIEF_DEPENDENCY_BINDING'))
        for field, duplicate in permitted:
            if field not in fields or field not in row['changes']:
                continue
            if field in row:
                raise OperationError(duplicate, index, field)
            changes = dict(bound[index]['changes'])
            value = changes.pop(field)
            bound[index] = {**bound[index], 'changes': changes, field: value}
            moves.append({'operation_index': index, 'from': 'changes.' + field, 'to': field, 'value': value})
    return ({**candidate, 'operations': bound} if moves else candidate), tuple(moves)


def _ordered_operations(operations):
    indexed = dict(enumerate(operations))
    evidence = [index for index, op in indexed.items() if op.component == 'E']
    beliefs = {op.target: index for index, op in indexed.items() if op.component == 'B'}
    ordered = dict.fromkeys(evidence)
    pending = set(beliefs.values())
    while pending:
        ready = [index for index in sorted(pending) if not any(
            beliefs.get(dep) in pending for dep in (indexed[index].depends_on_belief_ids or ()))]
        if not ready:
            raise OperationError('CYCLIC_BELIEF_DEPENDENCIES')
        ordered.update(dict.fromkeys(ready))
        pending.difference_update(ready)
    ordered.update(dict.fromkeys(index for index in indexed if index not in ordered))
    return ((index, indexed[index]) for index in ordered)


def _validate_belief_graph(revisions):
    parents = {key: {ref.artifact_id for ref in revision.belief_dependency_refs}
               for key, revision in revisions.items() if revision.component == 'B'}
    while parents:
        roots = {key for key, dependencies in parents.items() if not dependencies}
        if not roots:
            raise OperationError('CYCLIC_BELIEF_DEPENDENCIES')
        parents = {key: deps - roots for key, deps in parents.items() if key not in roots}


def apply_operations(previous, previous_revisions, candidate, *, scope, aliases, run_id,
                     policy=OPERATION_POLICY, historical_aliases=None, quote_layout_policy=None) -> AppliedOperations:
    """Validate the complete batch before the caller persists any accepted revisions."""
    typed = policy == BELIEF_STATE_POLICY
    if policy not in {OPERATION_POLICY, BELIEF_STATE_POLICY} or (previous and previous.memory_policy_version != policy):
        raise OperationError('OPERATION_POLICY_VERSION_MISMATCH')
    if quote_layout_policy not in {None, QUOTE_LAYOUT_POLICY}:
        raise OperationError('UNKNOWN_QUOTE_LAYOUT_POLICY')
    if historical_aliases and not typed:
        raise OperationError('HISTORICAL_CITATIONS_REQUIRE_TYPED_OPERATIONS')
    historical_aliases = historical_aliases or {}
    schema = BeliefStateOperations if typed else CognitiveOperations
    fields = ('evidence_change', 'depends_on_belief_ids') if typed else ('evidence_change',)
    bound, binding_moves = bind_operation_metadata(candidate, fields)
    operations = _parse(schema, bound, 'INVALID_OPERATION_CONTRACT').operations
    old = model_objects(previous)
    if previous is not None and (previous.run_id != run_id or previous.patient_id != scope.release.patient_id):
        raise OperationError('OPERATION_MEMORY_RUN_OR_PATIENT_MISMATCH')
    if old.keys() != previous_revisions.keys():
        raise OperationError('MISSING_PREVIOUS_OBJECT_REVISION')
    view = working_memory(previous, previous_revisions, scope, typed=typed)
    if len({item.target for item in operations}) != len(operations):
        raise OperationError('MULTIPLE_OPERATIONS_ON_ONE_TARGET')
    values, revisions = dict(old), dict(previous_revisions)
    created: dict[str, str] = {}
    exact_references: dict[str, str] = {}
    logs, rows = {}, {}

    def evidence_ids(ids, field):
        if not isinstance(ids, (tuple, list)) or any(not isinstance(item, str) for item in ids):
            raise OperationError('INVALID_OPERATION_EVIDENCE_REFERENCE')
        resolved = tuple(created.get(item, exact_references.get(item, item)) for item in ids)
        if any((identity not in view.ids and identity not in created.values())
               or identity not in revisions or revisions[identity].component != 'E'
               or not all(scope.permits(span) for span in revisions[identity].basis) for identity in resolved):
            raise OperationError('UNKNOWN_OR_WITHHELD_EVIDENCE_REFERENCE', detail=field)
        return tuple(dict.fromkeys(resolved))

    def belief_refs(ids):
        resolved = {key: created.get(key, key) for key in ids}
        eligible = view.ids.union(created.values(), logs)
        missing = [key for key, identity in resolved.items() if identity not in eligible
                   or identity not in revisions or revisions[identity].component != 'B']
        if missing:
            by_target = {row['target']: row for row in rows.values() if row['component'] == 'B'}
            problems = {}
            for key in missing:
                row = by_target.get(key)
                if row is None:
                    problems[key] = {'status': 'UNAVAILABLE_BELIEF'}
                    continue
                problems[key] = {'status': row['status'], 'reason': row['issue']}
                candidate = (row['before_ref'] or {}).get('artifact_id')
                if candidate in view.ids:
                    problems[key]['visible_prior_candidate'] = candidate
            raise OperationError('UNKNOWN_OR_WITHHELD_BELIEF_REFERENCE', detail=problems)
        return tuple(revisions[key].ref() for key in dict.fromkeys(resolved.values()))

    def basis_ids_for_log(basis):
        return tuple(dict.fromkeys(span.citation_id for span in basis if span.citation_id in scope.citations
                                   or (span.historical_checkpoint_ref is not None and scope.permits(span))))

    def record(index, op, before, after, status, basis=(), code=None):
        row = {'index': index, 'operation': op.operation, 'component': op.component, 'target': op.target,
               'status': status, 'before_ref': before.ref().model_dump(mode='json') if before else None,
               'after_ref': after.ref().model_dump(mode='json') if after else None,
               'basis_citation_ids': list(basis), 'issue': code, 'evidence_change': op.evidence_change,
               'update_id': None}
        if after and after.source and 'exact_quote' in op.changes and after.source.exact_quote != op.changes['exact_quote']:
            row['quote_layout_restored'] = True
        if status == 'APPLIED':
            update_id = 'OP-' + canonical_sha256([scope.release.checkpoint_ref.sha256, after.object_id, index])[:24]
            kind = 'ADDED' if before is None else 'KEPT' if before == after else 'MODIFIED'
            logs[after.object_id] = MemoryUpdate(update_id=update_id, component=op.component,
                previous_object_id=before.object_id if before else None, current_object_id=after.object_id,
                update_type=kind, basis_citation_ids=basis, reason=op.reason)
            row['update_id'] = update_id
        rows[index] = row

    order = _ordered_operations(operations) if typed else sorted(enumerate(operations), key=lambda pair: pair[1].component != 'E')
    for index, op in order:
        try:
            component, target, operation = op.component, op.target, op.operation
            _, model, id_field = _COMPONENTS[component]
            dependency_ids = op.depends_on_belief_ids if typed else None
            if dependency_ids is not None and (component == 'E' or operation == 'RETAIN'):
                raise OperationError('BELIEF_DEPENDENCIES_REQUIRE_B_OR_U_UPDATE')
            if typed and component == 'B':
                model = CognitiveBelief
            add = operation == 'ADD'
            if not op.reason.strip() or (component != 'U' and operation in {'RESOLVE', 'REOPEN'}):
                raise OperationError('INVALID_OPERATION_REASON_OR_COMPONENT')
            if component != 'E' and op.evidence_change is not None:
                raise OperationError('EVIDENCE_CHANGE_REQUIRES_E')
            if operation == 'RETAIN' and op.changes:
                raise OperationError('RETAIN_CANNOT_EDIT_OBJECT')
            if op.refines and (not add or component not in {'E', 'U'}):
                raise OperationError('REFINEMENT_REQUIRES_NEW_E_OR_U')
            if op.possible_same_as and not add:
                raise OperationError('MATCH_PROPOSAL_REQUIRES_ADD')
            for link in (op.refines, op.possible_same_as):
                if link and (link not in view.ids or previous_revisions[link].component != component):
                    raise OperationError('MATCH_OR_REFINEMENT_TARGET_NOT_VISIBLE')
            if add:
                if not typed and component == 'B' and previous is not None:
                    raise OperationError('LATER_B_MUST_USE_EXISTING_DIMENSION_SLOT')
                if not TEMP.fullmatch(target) or op.expected_revision is not None:
                    raise OperationError('ADD_REQUIRES_TEMPORARY_REFERENCE')
                identity = component + '-' + canonical_sha256([run_id, scope.release.checkpoint_ref.sha256, target])[:10]
                if identity in revisions:
                    raise OperationError('OBJECT_ID_COLLISION')
                before, previous_value = None, None
                if op.possible_same_as:
                    record(index, op, previous_revisions[op.possible_same_as], None, 'REVIEW_REQUIRED',
                           code='MODEL_PROPOSED_UNCERTAIN_IDENTITY_MATCH')
                    continue
            else:
                before = previous_revisions.get(target)
                if not before or before.component != component:
                    raise OperationError('OPERATION_TARGET_UNKNOWN')
                # The request pins the visible working snapshot and its revisions.
                # An explicitly supplied revision, or a withheld refresh, still needs an exact match.
                if (op.expected_revision is not None or target not in view.ids) and before.revision_id != op.expected_revision:
                    raise OperationError('STALE_OBJECT_REVISION')
                identity, previous_value = target, old[target][1]
                if target not in view.ids:
                    belief_fields = FULL_BELIEF_FIELDS
                    if typed and component == 'B':
                        belief_fields = FULL_BELIEF_FIELDS - {'reason'}
                        if previous_value.clinical_scope is not None:
                            belief_fields |= {'clinical_scope'}
                    refresh_b = component == 'B' and operation in {'REVISE', 'REASSESS'} and belief_fields <= op.changes.keys()
                    refresh_u = typed and component == 'U' and operation in {'REVISE', 'REASSESS', 'RESOLVE', 'REOPEN'} and FULL_UNCERTAINTY_FIELDS <= op.changes.keys()
                    if not (refresh_b or refresh_u):
                        raise OperationError('OPERATION_TARGET_OUTSIDE_WORKING_MEMORY')
                    if typed and refresh_b:
                        # Optional fields belong to the new assessment. Omission cannot recover prior text.
                        fresh_context = dict.fromkeys(TYPED_CONTEXT_FIELDS)
                        op = op.model_copy(update={'changes': {'reason': op.reason, **fresh_context, **op.changes}})
            payload, source, acquisition = _payload(op, previous_value, aliases=aliases,
                historical_aliases=historical_aliases, scope=scope, typed=typed, quote_layout_policy=quote_layout_policy)
            payload[id_field] = identity
            if component == 'B':
                payload['dictionary_version'] = BELIEF_STATE_DICTIONARY if typed else BELIEF_DICTIONARY
            basis_ids = evidence_ids(op.basis_evidence_ids, "basis_evidence_ids")
            for field in ('support_evidence_ids', 'conflict_evidence_ids'):
                if field in payload and (add or field in op.changes or operation not in {'RETAIN', 'REASSESS'}):
                    payload[field] = evidence_ids(payload[field], "changes." + field)
            value = _parse(model, payload, 'INVALID_' + component + '_CHANGES')
            if typed and component == 'B' and value.belief_type not in BELIEF_TYPES[value.dimension.value]:
                raise OperationError('BELIEF_TYPE_OUTSIDE_S0_DOMAIN')
            refs = tuple(dict.fromkeys((*basis_ids, *getattr(value, 'support_evidence_ids', ()),
                                        *getattr(value, 'conflict_evidence_ids', ()))))
            if any(key not in revisions or revisions[key].component != 'E' for key in refs):
                raise OperationError('UNKNOWN_OR_WITHHELD_EVIDENCE_REFERENCE')
            if component == 'E':
                if add and (source is None or op.evidence_change not in {'NEW_OBSERVATION', 'HISTORICAL_OBSERVATION', 'SOURCE_REVISION'}):
                    raise OperationError('ADD_E_REQUIRES_SOURCE_AND_OBSERVATION_KIND')
                if add and op.evidence_change == 'SOURCE_REVISION' and not op.refines:
                    raise OperationError('SOURCE_REVISION_REQUIRES_PRIOR_OBSERVATION')
                if before and source and source != before.source and (
                        op.evidence_change != 'SOURCE_REVISION' or not scope.authorizes_revision(before.source, source)):
                    record(index, op, before, None, 'REVIEW_REQUIRED', code='SOURCE_REVISION_IDENTITY_UNCONFIRMED')
                    continue
                if before and source is None and op.evidence_change in {'NEW_OBSERVATION', 'HISTORICAL_OBSERVATION', 'SOURCE_REVISION'}:
                    raise OperationError('NEW_OBSERVATION_OR_SOURCE_VERSION_REQUIRES_SOURCE')
            source = source or (before.source if before else None)
            match = None
            if typed and add and component == 'B':
                match = next((key for key, (group, item) in values.items() if group == 'B'
                              and item.belief_type == value.belief_type
                              and normalized_label(item.clinical_scope) == normalized_label(value.clinical_scope)), None)
            if add and component == 'U':
                match = next((key for key, (group, item) in values.items() if group == 'U'
                              and normalized_label(item.question) == normalized_label(value.question)), None)
            if add and component == 'E':
                match = next((key for key, (group, item) in values.items() if group == 'E'
                              and revisions[key].source.evidence_version_ref == source.evidence_version_ref
                              and item.exact_quote == value.exact_quote
                              and normalized_label(item.reported_clinical_object) == normalized_label(value.reported_clinical_object)
                              and (not typed or scope.same_anchored_span(revisions[key].source, source))), None)
                if match and (match in view.ids or match in created.values()):
                    existing = revisions[match]
                    old_source = existing.source
                    prior_value = values[match][1]
                    if (scope.same_anchored_span(old_source, source)
                            and prior_value.model_dump(exclude={'model_evidence_id', 'permitted_citation_id'})
                            == value.model_dump(exclude={'model_evidence_id', 'permitted_citation_id'})):
                        exact_references[target] = match
                        record(index, op, existing, existing, 'EXACT_EXISTING_REFERENCE',
                               code='SAME_SOURCE_VERSION_SPAN_AND_TYPED_CONTENT')
                        continue
            if match:
                record(index, op, revisions[match], None, 'REVIEW_REQUIRED', code='EXACT_PRIOR_OBJECT_CANDIDATE')
                continue
            if operation in {'RETAIN', 'REASSESS'} and not op.changes and dependency_ids is None:
                if source is None and not refs and not before.belief_dependency_refs:
                    raise OperationError('REASSESSMENT_REQUIRES_DECLARED_BASIS')
                record(index, op, before, before, 'APPLIED', basis_ids_for_log(_basis(revisions, refs, source)))
                continue
            belief_fields = FULL_BELIEF_FIELDS | TYPED_CONTEXT_FIELDS if typed else FULL_BELIEF_FIELDS
            full_belief = component == 'B' and belief_fields <= op.changes.keys()
            full_uncertainty = typed and component == 'U' and FULL_UNCERTAINTY_FIELDS <= op.changes.keys()
            carry_basis = before and not (full_belief or full_uncertainty or (component == 'E' and source != before.source))
            prior_beliefs = before.belief_dependency_refs if before else ()
            if before and target not in view.ids and dependency_ids is None and prior_beliefs:
                raise OperationError('WITHHELD_REFRESH_REQUIRES_EXPLICIT_BELIEF_BASIS')
            dependencies = belief_refs(dependency_ids) if dependency_ids is not None else prior_beliefs
            if before and target not in view.ids and not refs and not dependencies:
                raise OperationError('WITHHELD_BELIEF_REFRESH_REQUIRES_EVIDENCE')
            basis = _basis(revisions, refs, source)
            referenced = [revisions[ref.artifact_id] for ref in dependencies]
            if dependency_ids is not None:
                basis = tuple(dict.fromkeys((*basis, *(span for dep in referenced for span in dep.basis))))
            elif prior_beliefs:
                # Old pinned revisions already contributed their spans to before.basis.
                basis = tuple(dict.fromkeys((*basis, *before.basis)))
            undeclared = (not basis or any(revisions[key].undeclared_dependency for key in refs)
                          or any(dep.undeclared_dependency for dep in referenced)
                          or bool(carry_basis and before.undeclared_dependency))
            if carry_basis:
                basis = tuple(dict.fromkeys((*before.basis, *basis)))
            refines = previous_revisions[op.refines].ref() if op.refines else (before.refines if before else None)
            acquisition = (acquisition or (before.acquisition if before else 'UNKNOWN')) if component == 'U' else None
            used_revisions = tuple(dict.fromkeys((*((before.evidence_revision_refs) if carry_basis else ()),
                                                  *(revisions[key].ref() for key in refs))))
            version_fields = {
                'object_id': identity, 'component': component, 'parent_ref': before.ref() if before else None,
                'value_sha256': canonical_sha256(value.model_dump(mode='json')), 'origin_checkpoint_ref': scope.release.checkpoint_ref,
                'source': source, 'basis': basis, 'evidence_revision_refs': used_revisions, 'undeclared_dependency': undeclared,
                'acquisition': acquisition, 'refines': refines,
            }
            if typed and (dependencies or prior_beliefs):
                version_fields['belief_dependency_refs'] = dependencies
            same = before and all(getattr(before, key) == item for key, item in version_fields.items()
                                  if key not in {'origin_checkpoint_ref', 'parent_ref'})
            if same and operation == 'REVISE':
                raise OperationError('REVISE_REQUIRES_CHANGED_CONTENT_OR_BASIS')
            version = before if same else ObjectRevision(revision_id='REV-' + canonical_sha256({
                key: item.model_dump(mode='json') if isinstance(item, ArtifactRef) else
                [entry.model_dump(mode='json') for entry in item] if isinstance(item, tuple) else
                item.model_dump(mode='json') if isinstance(item, SourceSpan) else item
                for key, item in version_fields.items()})[:16], **version_fields)
            values[identity] = (component, value)
            revisions[identity] = version
            if add:
                created[target] = identity
            record(index, op, before, version, 'APPLIED', basis_ids_for_log(basis))
        except OperationError as exc:
            raise OperationError(exc.code, index, exc.detail) from exc

    if typed:
        _validate_belief_graph(revisions)
    else:
        beliefs = [value.dimension for component, value in values.values() if component == 'B']
        if len(beliefs) != len(BeliefDimension) or set(beliefs) != set(BeliefDimension):
            raise OperationError('ONE_BELIEF_PER_FROZEN_DIMENSION_REQUIRED')
    for identity, (component, _) in old.items():
        if identity not in logs:
            logs[identity] = MemoryUpdate(
                update_id='NOT-REASSESSED-' + canonical_sha256([scope.release.checkpoint_ref.sha256, identity])[:24],
                component=component, previous_object_id=identity, current_object_id=identity,
                update_type='NOT_REASSESSED', reason='No accepted operation reassessed this object.')
    return AppliedOperations(
        {component: tuple(value for group, value in values.values() if group == component) for component in _COMPONENTS},
        revisions, tuple(rows[index] for index in range(len(operations))), tuple(logs.values()), binding_moves)


def _basis(revisions, refs, source):
    return tuple(dict.fromkeys((*(span for key in refs for span in revisions[key].basis),
                                *((source,) if source else ()))))


def operation_repair_scope(proposal, error, previous_revisions=None):
    """Follow the affected premises in this proposal, including carried provenance."""
    if error.index is None:
        return None
    fields = {
        'UNKNOWN_OR_WITHHELD_EVIDENCE_REFERENCE': (error.detail,),
        'UNKNOWN_OR_WITHHELD_BELIEF_REFERENCE': ('depends_on_belief_ids',),
        'QUOTE_NOT_VERBATIM': ('changes.exact_quote',),
        'QUOTE_OCCURRENCE_OUT_OF_RANGE': ('changes.occurrence',),
    }.get(error.code)
    if not fields or not all(fields):
        return None
    operations = proposal['operations']
    if fields == ('depends_on_belief_ids',) and 'depends_on_belief_ids' in operations[error.index]['changes']:
        fields = ('changes.depends_on_belief_ids',)
    affected = {error.index}
    while True:
        targets = {operations[i]['target'] for i in affected}
        previous = len(affected)
        for i, op in enumerate(operations):
            changes = op.get('changes', {})
            refs = {op.get('possible_same_as'), op.get('refines')}
            premises = op.get('depends_on_belief_ids', changes.get('depends_on_belief_ids'))
            for values in (op.get('basis_evidence_ids'), premises,
                           changes.get('support_evidence_ids'), changes.get('conflict_evidence_ids')):
                if values is None:
                    continue
                if not isinstance(values, (list, tuple)) or not all(isinstance(v, str) for v in values):
                    return None  # Malformed dependencies cannot safely delimit a patch.
                refs.update(values)
            old = (previous_revisions or {}).get(op['target'])
            if old is not None:
                if premises is None:
                    refs.update(ref.artifact_id for ref in old.belief_dependency_refs)
                if not {'support_evidence_ids', 'conflict_evidence_ids'} <= changes.keys():
                    refs.update(ref.artifact_id for ref in old.evidence_revision_refs)
            if targets.intersection(refs):
                affected.add(i)
        if len(affected) == previous:
            break
    dependents = sorted(affected - {error.index})
    editable = {}
    for index in dependents:
        op = operations[index]
        names = {'reason', 'basis_evidence_ids'}
        if op['operation'] != 'RETAIN':
            if op['component'] == 'B':
                names.update(('changes.state_value', 'changes.status', 'changes.reason',
                              'changes.support_evidence_ids', 'changes.conflict_evidence_ids'))
            elif op['component'] == 'U':
                names.update(('changes.blocking', 'changes.status', 'changes.support_evidence_ids',
                              'changes.potentially_decisive_evidence', 'changes.next_key_step'))
        editable[str(index)] = sorted(names)
    return {'operation_index': error.index, 'fields': list(fields),
            'dependent_indices': dependents, 'dependent_editable_fields': editable}


def bind_operation_repair(proposal, response, scope):
    """Apply bounded changes to a private copy. The executor must validate the whole batch."""
    from copy import deepcopy
    index = scope['operation_index']
    if (not isinstance(response, dict) or not {'set', 'reconfirmed'} <= response.keys()
            or response.keys() - {'operation_index', 'set', 'reconfirmed', 'dependent_edits'}
            or type(response.get('operation_index', index)) is not int or response.get('operation_index', index) != index
            or not isinstance(response['set'], dict)
            or not isinstance(response['reconfirmed'], list)
            or any(type(i) is not int for i in response['reconfirmed'])
            or not isinstance(response.get('dependent_edits', []), list)):
        raise OperationError('FIELD_REPAIR_OUTSIDE_SCOPE', index)
    def scoped_fields(patch, allowed):
        result = {}
        for key, value in patch.items():
            if key not in allowed:
                matches = [field for field in allowed if field == 'changes.' + key]
                if len(matches) != 1:
                    raise OperationError('FIELD_REPAIR_OUTSIDE_SCOPE', index)
                key = matches[0]
            if key in result:
                raise OperationError('FIELD_REPAIR_OUTSIDE_SCOPE', index)
            result[key] = value
        return result

    target_fields = scoped_fields(response['set'], scope['fields'])
    if set(target_fields) != set(scope['fields']):
        raise OperationError('FIELD_REPAIR_OUTSIDE_SCOPE', index)
    accounted = list(response['reconfirmed'])
    edits = [(index, target_fields)]
    for change in response.get('dependent_edits', ()):
        if not isinstance(change, dict) or set(change) != {'operation_index', 'set'}:
            raise OperationError('FIELD_REPAIR_OUTSIDE_SCOPE', index)
        position, patch = change['operation_index'], change['set']
        allowed = scope['dependent_editable_fields'].get(str(position), ())
        if type(position) is not int or not isinstance(patch, dict) or not patch:
            raise OperationError('FIELD_REPAIR_OUTSIDE_SCOPE', index)
        accounted.append(position)
        edits.append((position, scoped_fields(patch, allowed)))
    if sorted(accounted) != scope['dependent_indices']:
        raise OperationError('FIELD_REPAIR_OUTSIDE_SCOPE', index)
    corrected = deepcopy(proposal)
    for position, patch in edits:
        operation = corrected['operations'][position]
        for field, value in patch.items():
            if field.startswith('changes.'):
                operation.setdefault('changes', {})[field.split('.', 1)[1]] = value
            else:
                operation[field] = value
    return corrected


def ambiguous_quote_choices(candidate, aliases, *, typed=False):
    """Catalog duplicates for a bounded locator-only retry using permitted text."""
    choices = []
    schema = BeliefStateOperations if typed else CognitiveOperations
    for index, operation in enumerate(_parse(schema, candidate, 'INVALID_OPERATION_CONTRACT').operations):
        if operation.component != 'E' or operation.changes.get('occurrence') is not None:
            continue
        alias, quote = operation.changes.get('citation_id'), operation.changes.get('exact_quote')
        if not isinstance(alias, str) or alias not in aliases or not isinstance(quote, str) or not quote.strip():
            continue
        text = aliases[alias].exact_quote
        starts = [match.start() for match in re.finditer('(?=' + re.escape(quote) + ')', text)]
        if len(starts) > 1:
            choices.append({'operation_index': index, 'citation_id': alias, 'exact_quote': quote,
                'clinical_object': operation.changes.get('reported_clinical_object'),
                'options': [{'occurrence': number, 'preceding': text[max(0, start - 80):start],
                             'following': text[start + len(quote): start + len(quote) + 80]}
                            for number, start in enumerate(starts, 1)]})
    return choices


def bind_quote_occurrences(candidate, response, choices):
    expected = {row['operation_index']: len(row['options']) for row in choices}
    if (not isinstance(response, dict) or set(response) != {'locators'} or not isinstance(response['locators'], list)
            or len(response['locators']) != len(expected)):
        raise OperationError('QUOTE_LOCATOR_RESPONSE_OUTSIDE_SCOPE')
    corrected = json.loads(canonical_json(candidate))
    for item in response['locators']:
        if (not isinstance(item, dict) or set(item) != {'operation_index', 'occurrence'}
                or type(item['operation_index']) is not int or type(item['occurrence']) is not int
                or not 1 <= item['occurrence'] <= expected.pop(item['operation_index'], 0)):
            raise OperationError('QUOTE_LOCATOR_RESPONSE_OUTSIDE_SCOPE')
        corrected['operations'][item['operation_index']]['changes']['occurrence'] = item['occurrence']
    return corrected
