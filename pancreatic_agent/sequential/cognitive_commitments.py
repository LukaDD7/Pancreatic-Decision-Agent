from __future__ import annotations

import re

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef, InputBinding
from pancreatic_agent.contracts.pdac_v21.memory_decision import (
    ConditionAssessment,
    PatientMemorySnapshot,
)

from .cognitive_operations import (
    ObjectRevision,
    artifact_ref,
    model_objects,
    read_revisions,
)
from .contracts import canonical_sha256, seal, verify_sealed
from .decision import DecisionValidationError
from .replay import object_ref

ORIGIN = 'commitment-origin-memory'
DEPENDENCY = 'commitment-cognitive-object'
MEDIATED_INTENT = 'commitment-origin-mediated-intent'
ASSESSOR = {'method': 'PDAC21-bound-condition-assessment-1', 'clinical_condition': 'INDEPENDENT_JUDGMENT_REQUIRED'}
ASSESSOR_REF = artifact_ref('CONDITION-ASSESSOR-V1', '1', ASSESSOR)


def binding(role, ref):
    return InputBinding(role=role, artifact_id=ref.artifact_id, revision_id=ref.revision_id, sha256=ref.sha256)


def binding_ref(item):
    return ArtifactRef(artifact_id=item.artifact_id, revision_id=item.revision_id, sha256=item.sha256,
                       hash_domain='CANONICAL_JSON_SHA256', media_type='application/json')


def bind_commitment(commitment, memory_ref, revisions, visible_ids, *, typed=False, mediated=False):
    if not re.fullmatch(r'CM-[1-9][0-9]{0,4}', commitment.commitment_id):
        raise DecisionValidationError('INVALID_COMMITMENT_ID')
    if typed and commitment.meaning is None:
        raise DecisionValidationError('COMMITMENT_MANAGEMENT_MEANING_REQUIRED')
    ids = (*commitment.depends_on_evidence_ids, *commitment.depends_on_uncertainty_ids, *commitment.depends_on_belief_ids)
    if not ids or len(set(ids)) != len(ids) or not set(ids) <= visible_ids:
        raise DecisionValidationError('COMMITMENT_REQUIRES_VISIBLE_DISTINCT_E_OR_U_DEPENDENCIES')
    for predicate in commitment.predicates:
        subject = predicate.subject
        if ((typed or predicate.operator in {'EXISTS', 'NOT_EXISTS'} or re.fullmatch(r'[EBU]-?[a-zA-Z0-9]{1,24}', subject))
                and subject not in ids):
            raise DecisionValidationError('CONDITION_SUBJECT_REQUIRES_EXPLICIT_COGNITIVE_DEPENDENCY')
    if typed and any(revisions[key].component != group for group, keys in (
            ('E', commitment.depends_on_evidence_ids), ('B', commitment.depends_on_belief_ids),
            ('U', commitment.depends_on_uncertainty_ids)) for key in keys):
        raise DecisionValidationError('COMMITMENT_DEPENDENCY_COMPONENT_MISMATCH')
    return (binding(ORIGIN, memory_ref), *((binding(MEDIATED_INTENT, memory_ref),) if typed and mediated else ()),
            *(binding(DEPENDENCY, revisions[key].ref()) for key in ids if key in revisions))


def _on_lineage(latest, pinned, read):
    cursor = latest
    seen = set()
    while cursor is not None and cursor.ref() != pinned:
        if cursor.ref() in seen or cursor.parent_ref is None or cursor.parent_ref.artifact_id != pinned.artifact_id:
            return False
        seen.add(cursor.ref())
        cursor = ObjectRevision.model_validate_json(read(cursor.parent_ref), strict=True)
    return cursor is not None


def inspect_commitment(commitment, memory, revisions, visible_ids, read):
    """Resolve the original dependencies privately and project only current-state links."""
    old_refs = [binding_ref(value) for value in commitment.input_bindings if value.role == ORIGIN]
    if len(old_refs) != 1:
        raise DecisionValidationError('COMMITMENT_ORIGIN_MEMORY_NOT_PINNED')
    origin = PatientMemorySnapshot.model_validate_json(read(old_refs[0]), strict=True)
    verify_sealed(origin)
    if (origin.patient_id != commitment.patient_id or origin.patient_id != memory.patient_id
            or origin.run_id != memory.run_id or origin.episode_id != memory.episode_id
            or origin.checkpoint_ref != commitment.checkpoint_ref):
        raise DecisionValidationError('COMMITMENT_ORIGIN_SCOPE_MISMATCH')
    pinned = {row.artifact_id: binding_ref(row) for row in commitment.input_bindings if row.role == DEPENDENCY}
    old, new = model_objects(origin), model_objects(memory)
    required = {**dict.fromkeys(commitment.depends_on_evidence_ids, 'E'),
                **dict.fromkeys(commitment.depends_on_belief_ids, 'B'),
                **dict.fromkeys(commitment.depends_on_uncertainty_ids, 'U')}
    if revisions:
        origin_revisions = read_revisions(origin, read)
        if set(pinned) != set(required) or any(
                identity not in origin_revisions or origin_revisions[identity].ref() != ref for identity, ref in pinned.items()):
            raise DecisionValidationError('COMMITMENT_DEPENDENCY_REVISION_NOT_PINNED')
    assessed = []
    for identity, component in required.items():
        original = old.get(identity)
        if original is None or original[0] != component:
            raise DecisionValidationError('COMMITMENT_ORIGIN_DEPENDENCY_NOT_FOUND')
        current = new.get(identity)
        current_revision = revisions.get(identity)
        if identity in pinned:
            version = ObjectRevision.model_validate_json(read(pinned[identity]), strict=True)
            if (version.component != component or version.object_id != identity
                    or version.value_sha256 != canonical_sha256(original[1].model_dump(mode='json'))):
                raise DecisionValidationError('COMMITMENT_ORIGIN_DEPENDENCY_HASH_MISMATCH')
            follows = current_revision is not None and _on_lineage(current_revision, pinned[identity], read)
            if current is None or not follows:
                raise DecisionValidationError('COMMITMENT_DEPENDENCY_LINEAGE_BROKEN')
        else:
            # Snapshot comparator does not attest equivalent identities across revisions.
            follows = current == original
        visible = identity in visible_ids and follows
        row = {'object_id': identity, 'component': component, 'visible': visible,
               'origin_revision_ref': pinned[identity].model_dump(mode='json') if identity in pinned else None,
               'current_revision_ref': current_revision.ref().model_dump(mode='json') if visible and current_revision else None,
               'evidence_acquisition': 'UNDETERMINED', 'question_resolution': 'UNDETERMINED'}
        if visible and component == 'U':
            prior_issue, issue = original[1], current[1]
            row['question_resolution'] = issue.status.value
            before_requirement = prior_issue.potentially_decisive_evidence or prior_issue.next_key_step
            after_requirement = issue.potentially_decisive_evidence or issue.next_key_step
            if current_revision and before_requirement and before_requirement == after_requirement:
                acquisition = current_revision.acquisition
                if acquisition in {'MISSING', 'PLANNED'} or acquisition in {'AVAILABLE', 'PARTIALLY_AVAILABLE'} and any(
                        ref in visible_ids and new[ref][1].availability_understanding in {'AVAILABLE_NOW', 'HISTORICAL'}
                        for ref in issue.support_evidence_ids):
                    row['evidence_acquisition'] = acquisition
        elif visible and component == 'E':
            row['evidence_acquisition'] = {'AVAILABLE_NOW': 'AVAILABLE', 'HISTORICAL': 'AVAILABLE',
                                           'PLANNED': 'PLANNED'}.get(current[1].availability_understanding, 'UNDETERMINED')
        assessed.append(row)
    return assessed


def project_commitment(commitment, assessed):
    if not assessed or any(not row['visible'] for row in assessed):
        return None
    # Historical prose and predicate arguments may have been generated from an augmented request.
    # Only current Memory references and enumerated statuses are transitive inputs.
    row = {'commitment_id': commitment.commitment_id, 'commitment_ref': object_ref(commitment).model_dump(mode='json'),
            'current_dependencies': [{key: row[key] for key in (
                'object_id', 'component', 'evidence_acquisition', 'question_resolution')} for row in assessed],
            'clinical_condition': 'UNDETERMINED'}
    origin = [binding_ref(ref) for ref in commitment.input_bindings if ref.role == ORIGIN]
    mediated = [binding_ref(ref) for ref in commitment.input_bindings if ref.role == MEDIATED_INTENT]
    if commitment.meaning and len(origin) == 1 and mediated == origin:
        row['management_logic'] = {
            **commitment.meaning.model_dump(mode='json'), 'combination': commitment.predicate_combination,
            'conditions': [{'operator': predicate.operator, 'current_object_id': predicate.subject}
                           for predicate in commitment.predicates],
        }
    return row


def make_assessment(commitment, memory, plan, assessed, producer, created_at):
    ref = object_ref(commitment)
    identity = 'CONDITION-ASSESSMENT-' + canonical_sha256([ref.sha256, memory.content_sha256, plan.content_sha256])[:24]
    evaluation = seal(ConditionAssessment(
        object_id=identity, revision_id='1', parent_revision_id=None, created_at=created_at,
        producer=producer, input_bindings=(binding('current-memory', object_ref(memory)), binding('current-plan', object_ref(plan))),
        patient_id=memory.patient_id, commitment_ref=ref, checkpoint_ref=memory.checkpoint_ref,
        status='UNDETERMINED', evidence_refs=(), assessor_ref=ASSESSOR_REF,
        basis='Current evidence availability and issue state are model observations. No independently decidable clinical condition was established.',
        data_origin=memory.data_origin))
    detail = {'assessment': evaluation.model_dump(mode='json'), 'dependencies': assessed,
              'acquisition_and_resolution_authority': 'MODEL_MEMORY'}
    for review in plan.commitment_reviews:
        if review.commitment_id == commitment.commitment_id:
            detail['agent_commitment_review'] = review.model_dump(mode='json')
    return evaluation, detail
