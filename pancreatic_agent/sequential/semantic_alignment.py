from __future__ import annotations

import unicodedata
from collections import defaultdict
from dataclasses import dataclass, replace

from .contracts import canonical_sha256


@dataclass(frozen=True)
class ObjectAlignment:
    before_id: str | None
    after_id: str | None
    status: str
    basis: str


def normalized_label(value):
    return ' '.join(unicodedata.normalize('NFC', value or '').casefold().split())


def align_objects(before, after, *, identity, key, content, basis, exhaustive=False):
    def index(values):
        links = defaultdict(list)
        for value in values:
            links[key(value)].append(value)
        return links

    old, new = index(before), index(after)
    matches = []
    for match_key in sorted(old.keys() | new.keys(), key=repr):
        left, right = old.get(match_key, ()), new.get(match_key, ())
        if len(left) == len(right) == 1:
            equal = content(left[0]) == content(right[0])
            matches.append(ObjectAlignment(identity(left[0]), identity(right[0]), 'KEPT' if equal else 'MODIFIED', basis))
        else:
            ambiguous = len(left) > 1 or len(right) > 1
            for items, direction in ((left, 'BEFORE'), (right, 'AFTER')):
                for item in items:
                    status = 'AMBIGUOUS' if ambiguous else (
                        ('REMOVED' if direction == 'BEFORE' else 'ADDED') if exhaustive else 'UNMATCHED')
                    matches.append(ObjectAlignment(identity(item) if direction == 'BEFORE' else None,
                        identity(item) if direction == 'AFTER' else None, status, basis))
    return tuple(matches)


def memory_alignment(before, after, citation_versions=None):
    citations = citation_versions or {}

    def evidence_key(item):
        return (citations.get(item.permitted_citation_id, item.permitted_citation_id),
                normalized_label(item.reported_clinical_object))

    def evidence_content(item):
        return (item.exact_quote, item.assertion_state, item.availability_understanding)

    before_keys = {item.model_evidence_id: evidence_key(item) for item in before.evidence}
    after_keys = {item.model_evidence_id: evidence_key(item) for item in after.evidence}

    def content(item):
        # Resolve referential syntax against the state from the matching side.
        mapping = before_keys if id(item) in before_objects else after_keys
        body = item.model_dump(mode='json', exclude={'belief_id', 'uncertainty_id'})
        for field in ('support_evidence_ids', 'conflict_evidence_ids'):
            if field in body:
                body[field] = sorted(mapping.get(ref, ('UNRESOLVED', ref)) for ref in body[field])
        return body

    before_objects = {id(item) for item in (*before.beliefs, *before.uncertainties)}
    old_observations = {key[0] for key in before_keys.values()}
    recognized = set(citations.values())
    aligned_e = align_objects(before.evidence, after.evidence, identity=lambda x: x.model_evidence_id,
        key=evidence_key, content=evidence_content, basis='Source observation plus exact normalized model object label')
    aligned_e = tuple(replace(row, status='ADDED', basis='Distinct source observation newly represented in model memory')
        if row.status == 'UNMATCHED' and row.after_id is not None
        and after_keys[row.after_id][0] in recognized - old_observations else row for row in aligned_e)
    return {
        'E': aligned_e,
        'B': align_objects(before.beliefs, after.beliefs, identity=lambda x: x.belief_id,
            key=lambda x: (x.dimension, x.dictionary_version, getattr(x, 'belief_type', None),
                           normalized_label(getattr(x, 'clinical_scope', None))), content=content,
            basis='Belief dictionary, dimension, type and exact normalized scope'),
        'U': align_objects(before.uncertainties, after.uncertainties, identity=lambda x: x.uncertainty_id,
            key=lambda x: normalized_label(x.question), content=content, basis='Exact normalized question'),
    }


def action_alignment(before, after):
    def key(action):
        return (action.dictionary_version, action.action_code, normalized_label(action.target),
                action.semantic_mapping_status)

    left = {item.action_instance_id: item for item in before}
    right = {item.action_instance_id: item for item in after}
    before_objects = {id(item) for item in before}

    def content(item):
        actions = left if id(item) in before_objects else right
        return (sorted(item.parameters), normalized_label(item.purpose), normalized_label(item.timing),
                sorted(normalized_label(item) for item in item.prerequisites),
                sorted(key(actions[dep]) for dep in item.depends_on_action_ids),
                sorted(key(action) for action in actions.values()
                       if item.parallel_group and action.parallel_group == item.parallel_group))

    return align_objects(before, after, identity=lambda x: x.action_instance_id, key=key, content=content,
                         basis='Existing action code, catalog version and exact normalized target', exhaustive=True)


COMMITMENT_FIELDS = (
    'depends_on_evidence_ids', 'depends_on_uncertainty_ids', 'constrained_next_step',
    'original_expression', 'predicates', 'predicate_combination', 'on_satisfied', 'on_not_satisfied', 'on_undetermined',
    'depends_on_belief_ids', 'meaning',
)


def commitment_diff(before, after):
    def field_value(item, field):
        value = getattr(item, field)
        if field.startswith('depends_on_'):
            return frozenset(value)
        if field == 'predicates':
            return sorted(canonical_sha256(predicate.model_dump(mode='json', exclude={'predicate_id'}))
                          for predicate in value)
        if field == 'meaning':
            return value
        return normalized_label(value)

    return tuple(field for field in COMMITMENT_FIELDS if field_value(before, field) != field_value(after, field))
