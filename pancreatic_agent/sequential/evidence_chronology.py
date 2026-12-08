from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from pancreatic_agent.contracts.pdac_v21.common import ContractModel

from .cognitive_operations import (
    BeliefStateOperation,
    OperationError,
    SourceSpan,
    _parse,
    bind_operation_metadata,
    source_segments,
)
from .contracts import canonical_sha256

CHRONOLOGY_VERSION = 'PDAC21-evidence-chronology-v1'
CHRONOLOGY_WIRE = 'PDAC21_COGNITIVE_OPERATIONS_CHRONOLOGY_V1'
CHRONOLOGY_PROMPT = '''Evidence chronology assessment is separate from the existing E operation label. For an E operation, put event_assessment beside changes, then state whether the observation is a NEW_MEASUREMENT, the SAME_OBSERVATION relative to another report or observation, a REPORT_REVISION, or UNKNOWN. Use precise verbatim comparison excerpts from any legally supplied SRC or returned HIST handle. For a determinate comparison include the contrasting source span or spans. For UNKNOWN, name what remains uncertain with the uncertainty field. The program separately records which source spans were permitted earlier and whether an observation entered Memory. Earlier permission, first incorporation and a different report date do not establish clinical event identity or timing. For an E ADD from an earlier-permitted source, report a source-bound comparison or explicit uncertainty if the relation cannot be established. Continue to preserve relevant observations when their clinical relation is unclear. The evidence_change label still governs legacy operation handling.'''  # The same instruction is used by every arm.
SKILL_DISCOVERY_PROMPT = '''The memory_skill_catalog lists candidate skill identities, versions and triggers. If a trigger fits this task, you can load that specific version with load_memory_skill and state the selection reason. A catalog listing alone supplies no procedure. You can continue without a skill. A loaded skill guides this Memory dialogue subject to the existing evidence permissions, operation contract and tool limits. When you request historical evidence, intended_use records your reason category. Decide whether retrieval is useful. You may report skill_application with the loaded skill ID, version and affected operation targets. Use an empty targets array when the skill informed a decision to propose no changes.'''


class ComparisonExcerpt(ContractModel):
    citation_id: str = Field(pattern=r'^(SRC-[0-9]+|HIST-[a-f0-9]+)$')
    exact_quote: str = Field(min_length=1, max_length=400)
    occurrence: int | None = Field(default=None, ge=1)


class EventAssessment(ContractModel):
    relation: Literal['NEW_MEASUREMENT', 'SAME_OBSERVATION', 'REPORT_REVISION', 'UNKNOWN']
    comparison_excerpts: tuple[ComparisonExcerpt, ...] = Field(default=(), max_length=2)
    uncertainty: Literal['EVENT_IDENTITY', 'EVENT_TIME', 'REPORT_LINEAGE', 'COMPARISON_SOURCE', 'CONFLICTING_EVIDENCE'] | None = None


class ChronologyOperation(BeliefStateOperation):
    event_assessment: EventAssessment | None = None

    @model_validator(mode='after')
    def requires_evidence_operation(self):
        if self.event_assessment is not None and self.component != 'E':
            raise ValueError('EVENT_ASSESSMENT_REQUIRES_E')
        return self


class SkillApplication(ContractModel):
    skill_id: str = Field(pattern=r'^memory-[a-z][a-z-]{2,47}$')
    version: int = Field(ge=1)
    targets: tuple[str, ...] = Field(max_length=100)


class ChronologyOperations(ContractModel):
    operations: tuple[ChronologyOperation, ...]
    skill_application: SkillApplication | None = None


def separate_assessments(proposal):
    bound, moves = bind_operation_metadata(proposal, ('event_assessment',))
    checked = _parse(ChronologyOperations, bound, 'INVALID_CHRONOLOGY_OPERATION_CONTRACT')
    core = {'operations': [{key: value for key, value in row.items() if key != 'event_assessment'}
                          for row in bound['operations']]}
    assessments = {index: row.event_assessment for index, row in enumerate(checked.operations) if row.event_assessment}
    return core, assessments, checked.skill_application, moves


def application_receipt(applied, application, loaded):
    if application is None:
        return {'status': 'NOT_REPORTED', 'loaded_skill': loaded, 'operation_indices': []}
    by_target = {row['target']: row for row in applied.changes}
    targets = application.targets
    if (loaded is None or (application.skill_id, application.version) != (loaded['skill_id'], loaded['version'])
            or len(targets) != len(set(targets)) or not set(targets) <= by_target.keys()):
        return {'status': 'UNBOUND', 'loaded_skill': loaded, 'operation_indices': []}
    return {'status': 'MODEL_ATTRIBUTED' if targets else 'MODEL_ATTRIBUTED_NO_OPERATIONS',
            'loaded_skill': loaded, 'operation_indices': [by_target[target]['index'] for target in targets]}



def contains_anchor(container, span):
    """Require the same immutable projection and occurrence, including repeated literal text."""
    return (container.source_id == span.source_id and container.source_version == span.source_version
            and container.evidence_version_ref == span.evidence_version_ref
            and container.permitted_text_sha256 == span.permitted_text_sha256
            and container.start <= span.start < span.end <= container.end
            and container.exact_quote[span.start - container.start:span.end - container.start] == span.exact_quote)


def exact_packet_visibility(span, scope):
    if scope is None:
        return 'NO_STATE_PARENT'
    entry = scope.policy.get(span.evidence_version_ref)
    if not entry or entry.disposition.value != 'INCLUDED':
        return 'NOT_IN_PACKET'
    citations = [row for row in scope.by_source.get(span.source_id, ())
                 if row.evidence_version_ref == span.evidence_version_ref]
    ref = entry.permitted_citation_ref
    version = scope.versions.get(span.evidence_version_ref)
    if (not ref or not version or version.patient_id != scope.release.patient_id
            or not any(row.citation_id == ref.artifact_id and canonical_sha256(row.model_dump(mode='json')) == ref.sha256
                       for row in citations)):
        return 'UNKNOWN_PROJECTION'
    sources = tuple(source_segments(citations))
    if any(contains_anchor(item, span) for item in sources):
        return 'EXACT_SPAN_IN_PACKET'
    if not sources or any(item.permitted_text_sha256 != span.permitted_text_sha256 for item in sources):
        return 'UNKNOWN_PROJECTION'
    return 'SPAN_NOT_IN_PACKET'


def prior_packet_permission(span, scopes, *, incomplete: bool):
    checks = tuple(exact_packet_visibility(span, scope) for scope in scopes)
    if 'EXACT_SPAN_IN_PACKET' in checks:
        return 'EARLIER_EXACT_SPAN_PERMITTED'
    if incomplete or 'UNKNOWN_PROJECTION' in checks:
        return 'UNKNOWN'
    if not checks:
        return 'NO_EARLIER_CHECKPOINT'
    if 'SPAN_NOT_IN_PACKET' in checks:
        return 'VERSION_SEEN_SPAN_NOT_IN_EARLIER_PACKETS'
    return 'VERSION_NOT_IN_EARLIER_PACKETS'


def bind_event_assessment(assessment, source, scope, aliases, historical_aliases):
    if assessment is None:
        return {'agent_relation': None, 'uncertainty': None, 'binding': 'NOT_REPORTED', 'comparison_spans': []}
    bound, errors = [], []
    for evidence in assessment.comparison_excerpts:
        handle, quote, occurrence = evidence.citation_id, evidence.exact_quote, evidence.occurrence
        try:
            if handle in aliases:
                span = scope.span(aliases[handle], quote, occurrence)
            elif handle in historical_aliases:
                span = historical_aliases[handle].span(scope, quote, occurrence)
            else:
                raise OperationError('COMPARISON_CITATION_OUTSIDE_DIALOGUE')
            if source is None or contains_anchor(source, span) or contains_anchor(span, source):
                raise OperationError('COMPARISON_DOES_NOT_DISTINGUISH_SOURCE_SPANS')
            bound.append(span)
        except OperationError as exc:
            errors.append(exc.code)
    if errors or (assessment.relation == 'UNKNOWN') != bool(assessment.uncertainty):
        status = 'UNBOUND'
    elif assessment.relation == 'UNKNOWN':
        status = 'EXPLICIT_UNCERTAINTY'
    else:
        status = 'COMPARISON_BOUND' if bound else 'UNBOUND'
    return {'agent_relation': assessment.relation, 'uncertainty': assessment.uncertainty,
            'binding': status, 'comparison_spans': [item.model_dump(mode='json') for item in bound],
            'binding_errors': errors, 'clinical_semantic_verification': 'PENDING'}


def evidence_relations(applied, assessments, *, old_revisions, scope, ordered_prior_scopes, prior_incomplete,
                       state_parent_scope, has_state_parent, aliases, historical_aliases):
    prior_evidence = tuple(row.source for row in old_revisions.values() if row.component == 'E')
    rows = []
    for change in applied.changes:
        if change['component'] != 'E':
            continue
        current = applied.revisions[change['after_ref']['artifact_id']] if change['after_ref'] else None
        source: SourceSpan | None = current.source if current else None
        parent_exact = 'UNKNOWN'
        if source and (state_parent_scope is not None or not has_state_parent):
            parent_exact = exact_packet_visibility(source, state_parent_scope)
        prior_status = prior_packet_permission(source, ordered_prior_scopes, incomplete=prior_incomplete) if source else 'UNKNOWN'
        before = old_revisions.get(change['before_ref']['artifact_id']) if change['before_ref'] else None
        if not current:
            incorporation = 'PENDING_OPERATION'
        elif change['status'] == 'EXACT_EXISTING_REFERENCE':
            incorporation = 'EXISTING_REFERENCE' if before else 'SAME_BATCH_REFERENCE'
        elif change['operation'] == 'ADD':
            incorporation = ('ADD_WITH_PRIOR_SAME_SPAN' if any(contains_anchor(old, source) and contains_anchor(source, old)
                             for old in prior_evidence) else 'FIRST_ANCHORED_INCORPORATION')
        else:
            incorporation = 'UPDATE_OR_REASSESS_EXISTING'
        predecessor = before or (old_revisions.get(current.refines.artifact_id) if current and current.refines else None)
        lineage = ('VERIFIED_SUPERSEDES' if source and predecessor and scope.authorizes_revision(predecessor.source, source)
                   else 'NO_VERIFIED_REVISION_RELATION')
        rows.append({'operation_index': change['index'], 'legacy_evidence_change': change['evidence_change'],
                     'event': bind_event_assessment(assessments.get(change['index']), source, scope, aliases, historical_aliases),
                     'source_permission': {'prior_episode_packets': prior_status, 'state_parent_packet': parent_exact,
                         'source_lineage': lineage, 'anchor_sha256': canonical_sha256(source.model_dump(mode='json')) if source else None},
                     'memory_incorporation': incorporation})
    return rows
