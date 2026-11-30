from __future__ import annotations

import json

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef
from pancreatic_agent.sequential.cognitive_audit import verify_operation_checkpoint
from pancreatic_agent.sequential.cognitive_commitments import binding_ref
from pancreatic_agent.sequential.cognitive_operations import STATE_ROLE
from pancreatic_agent.sequential.persistence import ArtifactRepository

from .audit_cognitive_episode import episode_frames
from .run_development_transition import _load
from .run_ebu_repair import _one


def restore_prefix(harness, source, run_id, schedule, destination, *, decision_access):
    """Copy only a verified, contiguous operation prefix into a fresh run directory."""
    state_rows = []
    archive = ArtifactRepository(source / 'artifacts')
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
    for frame, (cp, parent, _) in zip(frames, schedule):
        if frame.replay.checkpoint_ref.artifact_id != cp:
            raise ValueError('RESUME_OPERATION_PREFIX_OUT_OF_ORDER')
        verify_operation_checkpoint(harness, by_cp.get(parent), frame, archive, decision_access)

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
        execution = frame.operation_execution
        refs = [frame.memory.raw_output_ref, frame.plan.raw_output_ref,
                ArtifactRef.model_validate(execution['execution_ref']),
                *(ArtifactRef.model_validate(item['assessment_ref']) for item in frame.condition_assessments)]
        if execution.get('locator_repair'):
            refs.append(ArtifactRef.model_validate(execution['locator_repair']['raw_locator_ref']))
        for attempt in execution['operation_attempts']:
            refs.append(ArtifactRef.model_validate(attempt['ref']))
            if attempt['raw_proposal_ref']:
                refs.append(ArtifactRef.model_validate(attempt['raw_proposal_ref']))
        for ref in refs:
            copy_ref(ref)
        for request, call in zip(frame.requests, frame.calls, strict=True):
            destination.put_immutable(request, artifact_id=request.request_id, revision_id='1')
            destination.put_immutable(call, artifact_id=call.invocation_id, revision_id='model-result')
    return by_cp
