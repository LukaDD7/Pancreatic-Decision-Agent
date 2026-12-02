from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef
from pancreatic_agent.sequential.cognitive_audit import verify_operation_checkpoint
from pancreatic_agent.sequential.cognitive_commitments import binding_ref
from pancreatic_agent.sequential.cognitive_operations import STATE_ROLE, artifact_ref
from pancreatic_agent.sequential.persistence import ArtifactRepository

from .audit_cognitive_episode import episode_frames
from .run_development_transition import _load
from .run_ebu_repair import _one


def active_resume_ledger(source, run_id):
    from pancreatic_agent.sequential.contracts import canonical_sha256
    from pancreatic_agent.sequential.replay import QUALIFICATION_VERSION

    database = (source / 'runs.sqlite3').resolve(strict=True)
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as connection:
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name='run_authorizations'").fetchone():
            row = connection.execute(
                'SELECT scope,expires_at,revoked FROM run_authorizations WHERE run_id=?', (run_id,)).fetchone()
            if row and not row[2] and row[1] > time.time():
                scope = json.loads(row[0])
                if scope.get('ledger') == canonical_sha256(str(database)) and scope['policy'] == QUALIFICATION_VERSION:
                    return database
    raise ValueError('ORIGINAL_ACTIVE_RUN_AUTHORIZATION_REQUIRED')


def restore_prefix(harness, source, run_id, schedule, destination, *, decision_access, expected_contract=None):
    """Copy only a verified, contiguous operation prefix into a fresh run directory."""
    active_resume_ledger(source, run_id)
    state_rows = []
    archive = ArtifactRepository(source / 'artifacts')
    if expected_contract is not None:
        saved = _load(_one(archive.root / ('EPISODE-RESUME-CONTRACT-' + run_id) / '1'))
        if saved != expected_contract:
            raise ValueError('RESUME_PROMPT_PROVIDER_CODE_OR_STRATEGY_MISMATCH')
    for checkpoint, _, _ in schedule:
        step = archive.root / ('EPISODE-STEP-' + run_id + '-' + checkpoint) / '1'
        if not step.exists():
            break
        state_rows.append(_load(_one(step)))
    if not state_rows:
        raise ValueError('RESUME_OPERATION_PREFIX_MISSING')
    summary = _load(source / 'episode_receipt.json' if (source / 'episode_receipt.json').is_file() else source / 'failure.json')
    frames = episode_frames(harness, source, {'run_id': run_id, 'checkpoints': state_rows,
        'resource_use': summary['resource_use']}, allow_trailing_calls=True)
    by_cp = {item.replay.checkpoint_ref.artifact_id: item for item in frames}
    if expected_contract is not None:
        prefix_ids = {call.invocation_id for frame in frames for call in frame.calls}
        uri = (source / 'runs.sqlite3').resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            invocations = connection.execute('SELECT invocation_id,status,http_attempt_count FROM model_invocations WHERE run_id=?',
                                             (run_id,)).fetchall()
        if any(status in {'IN_FLIGHT', 'EXTERNAL_OUTCOME_UNKNOWN'} for _, status, _ in invocations):
            raise ValueError('RESUME_PROVIDER_OUTCOME_UNRESOLVED')
        if any(key not in prefix_ids and count for key, _, count in invocations):
            raise ValueError('RESUME_PROVIDER_CALL_OUTSIDE_SEALED_PREFIX')
    for frame, row, (cp, parent, edge) in zip(frames, state_rows, schedule):
        if frame.replay.checkpoint_ref.artifact_id != cp:
            raise ValueError('RESUME_OPERATION_PREFIX_OUT_OF_ORDER')
        verify_operation_checkpoint(harness, by_cp.get(parent), frame, archive, decision_access, transition=edge)

        def copy_ref(ref):
            value = archive.read(ref)
            restored = destination.put_immutable(json.loads(value) if ref.media_type == 'application/json' else value,
                artifact_id=ref.artifact_id, revision_id=ref.revision_id, media_type=ref.media_type)
            if restored != ref:
                raise ValueError('RESUME_IMMUTABLE_REF_MISMATCH')
            return value

        for item in frame.memory.input_bindings:
            if item.role == STATE_ROLE:
                manifest = json.loads(copy_ref(binding_ref(item)))
                for ref in manifest['objects']:
                    copy_ref(ArtifactRef.model_validate(ref))
        memory = frame.memory.model_dump(mode='json')
        copy_ref(artifact_ref(frame.memory.object_id, frame.memory.revision_id, memory))
        execution = frame.operation_execution
        refs = [frame.memory.raw_output_ref, frame.plan.raw_output_ref,
                ArtifactRef.model_validate(execution['execution_ref']),
                *(ArtifactRef.model_validate(item['assessment_ref']) for item in frame.condition_assessments)]
        tools = execution.get('historical_retrieval', {})
        refs.extend(ArtifactRef.model_validate(ref) for ref in tools.get('call_refs', ()))
        if 'skill_bank_ref' in tools:
            refs.append(ArtifactRef.model_validate(tools['skill_bank_ref']))
        fields = execution.get('field_repair', {})
        locator = execution.get('locator_repair') or fields.get('preceding_locator')
        if locator:
            refs.append(ArtifactRef.model_validate(locator['raw_locator_ref']))
        refs.extend(ArtifactRef.model_validate(patch['response_ref']) for patch in fields.get('patches', ()))
        for attempt in execution['operation_attempts']:
            refs.append(ArtifactRef.model_validate(attempt['ref']))
            if attempt['raw_proposal_ref']:
                refs.append(ArtifactRef.model_validate(attempt['raw_proposal_ref']))
        for ref in refs:
            copy_ref(ref)
        if edge is not None:
            destination.put_immutable(edge, artifact_id=edge.object_id, revision_id=edge.revision_id)
        for key in ('cognitive_transition_ref', 'decision_transition_ref'):
            if row.get(key):
                copy_ref(ArtifactRef.model_validate(row[key]))
        destination.put_immutable(row, artifact_id='EPISODE-STEP-' + run_id + '-' + cp, revision_id='1')
        for request, call in zip(frame.requests, frame.calls, strict=True):
            destination.put_immutable(request, artifact_id=request.request_id, revision_id='1')
            destination.put_immutable(call, artifact_id=call.invocation_id, revision_id='model-result')
    return by_cp
