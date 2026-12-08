from __future__ import annotations

import difflib
import json

from pancreatic_agent.contracts.pdac_v21.common import ActorType
from pancreatic_agent.contracts.pdac_v21.experiments import FeedbackClaim, FeedbackKind, LearningUnit, StrategyPatch, VerificationRecord

from .chronology_acceptance import METRIC, unbound_opportunities
from .cognitive_commitments import binding
from .contracts import canonical_json, canonical_sha256, seal
from .critic import require_supported_verification
from .feedback import feedback_dedup_key
from .memory_skills import HISTORY_TOOL_NAME, MemorySkill, SkillProcedure
from .replay import object_ref
from .rsi import RSIError, validate_strategy_patch
from .technical_rsi import PROMPT_PATH, _generic, _request, strategy_version

TARGET = 'UNBOUND_EVENT_ASSESSMENT'
SKILL_PATH = 'skills/memory_bank.json'
VERIFIER_PROFILE = {'version': 'PDAC21-chronology-replay-verifier-v1', 'metric_version': METRIC['version'],
                    'basis': 'Independently replayed provider request, exact source permissions and operation execution.'}


def program_feedback(runner, frame, observation, policy_ref):
    """Register program-only findings from the independently reconstructed execution."""
    if runner.context.purpose != 'D_evo' or observation['audit']['status'] != 'PASS':
        raise RSIError('PROGRAM_FEEDBACK_REQUIRES_AUDITED_D_EVO_EXECUTION')
    execution = object_ref(frame.memory)
    verifier_ref = runner._store(VERIFIER_PROFILE, VERIFIER_PROFILE['version'])
    proofs = []
    for row in unbound_opportunities(observation):
        index = row['operation_index']
        defect = {'operation_index': index, 'evidence_change_label': row['legacy_evidence_change'],
                  'prior_source_permission': row['source_permission']['prior_episode_packets'],
                  'memory_incorporation': row['memory_incorporation'], 'agent_event_relation': row['event']['agent_relation'],
                  'comparison_binding': row['event']['binding'], 'comparison_errors': row['event'].get('binding_errors', []),
                  'historical_retrieval_count': observation['audit']['historical_tool_calls']}
        proof = runner._store({'defect': defect, 'opportunity': row, 'execution_ref': observation['execution_ref'],
                               'memory_ref': execution.model_dump(mode='json'), 'definition_ref': policy_ref.model_dump(mode='json'),
                               'packet_sha256': observation['packet_sha256'], 'audit': observation['audit']},
                              'CHRONOLOGY-PROOF-' + canonical_sha256([execution.sha256, index])[:24])
        identity = 'CHRONOLOGY-CLAIM-' + canonical_sha256([execution.sha256, index])[:24]
        claim = seal(FeedbackClaim(object_id=identity, revision_id='1', parent_revision_id=None, created_at=runner.clock(),
            producer=runner._producer(ActorType.PROGRAM, 'chronology-frozen-target-reader'), claim_id=identity,
            patient_id=frame.memory.patient_id, episode_id=frame.memory.episode_id, subject_ref=frame.memory.checkpoint_ref,
            subject_object_id=frame.operation_execution['changes'][index]['after_ref']['artifact_id'],
            defect_type=TARGET, feedback_kind=FeedbackKind.FACT, field_path=f'/operations/{index}/event_assessment',
            claim='An earlier-permitted, first-incorporated anchored observation lacks a traceable event assessment.',
            evidence_refs=(proof,), expected_local_change='Keep the observation and bind a comparison or express specific uncertainty.',
            critic_version=METRIC['version'], critic_input_sha256=canonical_sha256(observation), condition='F2',
            dedup_key='0' * 64, data_origin=frame.memory.data_origin))
        claim = seal(claim.model_copy(update={'dedup_key': feedback_dedup_key(claim)}))
        record = seal(VerificationRecord(object_id='VERIFIED-' + identity, revision_id='1', parent_revision_id=None,
            created_at=runner.clock(), producer=runner._producer(ActorType.PROGRAM, 'independent-operation-replay-audit'),
            input_bindings=(binding('frozen-evaluation', policy_ref),), claim_ref=object_ref(claim), status='SUPPORTED',
            verifier_type='INDEPENDENT_PROGRAM', verifier_ref=verifier_ref, reference_ref=proof,
            reason='REPLAYED_OPERATION_AND_EXACT_PRIOR_PACKET_PERMISSION_WITHOUT_TRACEABLE_EVENT_ASSESSMENT',
            evidence_refs=(proof, execution), blinded_to_critic_rationale=True, data_origin=claim.data_origin))
        require_supported_verification(claim, record, permitted_verifier_refs=(verifier_ref,), require_blinded_verifier=True)
        runner._store(claim, claim.object_id)
        runner._store(record, record.object_id)
        proofs.append((claim, record, defect))
    return tuple(proofs)


def repairability(signals):
    return {
        'target': TARGET,
        'information_available': 'PERMITTED_ANCHORED_TEXT_AND_PERMISSION_WITNESS' if signals else 'NO_VERIFIED_DEFECT',
        'legal_tools': [HISTORY_TOOL_NAME],
        'strategy_can_repair': bool(signals),
        'current_wire_capability': 'SOURCE_BOUND_COMPARISON_OR_EXPLICIT_UNCERTAINTY',
        'previous_wire_capability': 'STRUCTURAL_INTERFACE_GAP',
        'clinical_event_identity': 'INDEPENDENT_SEMANTIC_REVIEW_PENDING',
        'clinical_relevance': 'PENDING', 'clinical_downstream_impact': 'PENDING',
        'verified_downstream_impact': 'NO_REPLAYABLE_COMPARISON_OR_UNCERTAINTY_IN_OPERATION_RECORD' if signals else None,
        'learnability': 'TESTABLE_TECHNICAL_STRATEGY_HYPOTHESIS' if signals else 'NO_VERIFIED_TRAINING_SIGNAL',
        'verification_refs': [object_ref(record).model_dump(mode='json') for _, record, _ in signals],
    }


def generate_learning_unit(runner, parent, signals, analysis, *, analysis_ref):
    if not signals or not analysis['strategy_can_repair'] or runner.context.purpose != 'D_evo':
        raise RSIError('NO_REPAIRABLE_D_EVO_SIGNAL')
    verifier_ref = runner._store(VERIFIER_PROFILE, VERIFIER_PROFILE['version'])
    details = []
    for claim, record, defect in signals:
        if claim.patient_id != runner.settings.patient_id or claim.defect_type != TARGET:
            raise RSIError('LEARNING_SCOPE_OR_TARGET_MISMATCH')
        require_supported_verification(claim, record, permitted_verifier_refs=(verifier_ref,), require_blinded_verifier=True)
        proof = json.loads(runner.artifacts.read(record.reference_ref))
        if proof['defect'] != defect or proof['audit']['status'] != 'PASS':
            raise RSIError('LEARNING_REPLAY_PROOF_MISMATCH')
        details.append({key: value for key, value in defect.items() if key != 'operation_index'})
    instruction = (
        'Derive a reusable Memory strategy hypothesis from independently replayed operations. These are technical '
        'observations only. Clinical timing, clinical relevance and downstream decision quality are pending. Earlier exact '
        'source permission establishes source visibility. It does not establish clinical event identity or age. '
        'A valid comparison can use legally supplied or retrieved verbatim spans, and explicit uncertainty is allowed. '
        'Historical retrieval is optional. Preserve relevant observations. Return a JSON object with exactly problem_pattern, evidence_scope, '
        'transferable_rule and hypothesis as concise English strings without digits, Markdown, identifiers or clinical examples. '
        'Describe hypotheses as hypotheses. Use only the frozen operation contract.'
    )
    data = {'verified_operation_contexts': details, 'repairability': {
        key: val for key, val in analysis.items() if key != 'verification_refs'}, 'current_prompt_addon': parent.content}
    _, call = _request(runner, 'PDAC21_CHRONOLOGY_LEARNING_UNIT_V1', instruction, data)
    keys = ('problem_pattern', 'evidence_scope', 'transferable_rule', 'hypothesis')
    if set(call.parsed_json) != set(keys):
        raise RSIError('CHRONOLOGY_LEARNING_UNIT_RESPONSE_INVALID')
    lesson = {key: _generic(call.parsed_json[key], maximum=650) for key in keys}
    generation = runner._store(call, call.invocation_id, 'model-result')
    identity = 'CHRONOLOGY-LU-' + canonical_sha256([parent.ref.sha256, generation.sha256])[:24]
    unit = seal(LearningUnit(object_id=identity, revision_id='1', parent_revision_id=None, created_at=runner.clock(),
        producer=runner._producer(ActorType.MODEL, 'chronology-learning-unit-generator'),
        input_bindings=(binding('repairability', analysis_ref), binding('generation', generation)),
        learning_unit_id=identity, source_dataset='D_evo',
        supported_verification_refs=tuple(object_ref(record) for _, record, _ in signals),
        patient_fact_refs=tuple(object_ref(item) for claim, record, _ in signals for item in (claim, record)),
        data_origin=signals[0][0].data_origin, **{key: lesson[key] for key in keys[:3]}))
    runner._store(unit, unit.object_id)
    return unit, lesson


def generate_strategy(runner, parent, unit, lesson, budget, operator, *, task_instruction=None, maximum=1400):
    """Both operator requests read the same general lesson and parent."""
    if runner.context.purpose != 'D_evo' or operator not in {'PROMPT', 'SKILL'}:
        raise RSIError('STRATEGY_OPERATOR_OUTSIDE_D_EVO')
    args = {'learning_unit': lesson, 'parent_memory_prompt_addon': parent.content,
            'parent_skill_catalog': [skill.catalog_entry() for skill in parent.skill_bank.skills],
            'existing_tool': HISTORY_TOOL_NAME, 'event_relations': ['NEW_MEASUREMENT', 'SAME_OBSERVATION', 'REPORT_REVISION', 'UNKNOWN']}
    instruction = (
        (task_instruction or 'Propose a small change addressing the verified auditability failure. Optional historical retrieval is '
         'already permitted within the episode. Decide when the procedure applies, including when evidence is insufficient.') + ' '
        'Preserve relevant evidence and the fixed output contract. Do not change the model, permissions, code or evaluation. '
        'Use English text without digits, Markdown, identifiers or clinical examples in prose fields. Return strict JSON. '
    )
    content, bank, skill = parent.content, parent.skill_bank, None
    if operator == 'PROMPT':
        _, output = _request(runner, 'PDAC21_CHRONOLOGY_PROMPT_PATCH_V1', instruction +
            'Return exactly new_prompt and hypothesis. Keep the Memory prompt addon to a short paragraph.', args)
        body = output.parsed_json
        if set(body) != {'new_prompt', 'hypothesis'}:
            raise RSIError('CHRONOLOGY_PROMPT_PATCH_RESPONSE_INVALID')
        content = _generic(body['new_prompt'], maximum=750) + '\n'
        path, before, after = PROMPT_PATH, parent.content, content
    else:
        args['skill_procedure_schema'] = SkillProcedure.model_json_schema()
        args['parent_skill_versions'] = [skill.loadable_content() for skill in bank.skills]
        _, output = _request(runner, 'PDAC21_CHRONOLOGY_SKILL_PATCH_V1', instruction +
            'Return exactly operation, skill_id, skill, and hypothesis. operation is CREATE for a new skill_id or REVISE '
            'for an active skill_id. A new ID is memory- followed by lowercase letters and hyphens. skill conforms to '
            'skill_procedure_schema. The procedure is loaded on demand. Use allowed_tools only for tools the procedure '
            'might use. Selection and retrieval remain optional.', args, maximum=maximum)
        body = output.parsed_json
        if set(body) != {'operation', 'skill_id', 'skill', 'hypothesis'}:
            raise RSIError('CHRONOLOGY_SKILL_PATCH_RESPONSE_INVALID')
        previous = next((item for item in bank.skills if item.skill_id == body['skill_id']), None)
        if body['operation'] != ('REVISE' if previous else 'CREATE'):
            raise RSIError('SKILL_OPERATOR_AND_ACTIVE_VERSION_MISMATCH')
        draft = SkillProcedure.model_validate_json(canonical_json(body['skill']), strict=True)
        for value in (draft.trigger, *draft.procedure, draft.exit_and_uncertainty_conditions, draft.expected_behavior):
            _generic(value, maximum=500)
        if previous and draft == SkillProcedure.model_validate(previous.model_dump(include=set(SkillProcedure.model_fields))):
            raise RSIError('SKILL_REVISION_HAS_NO_PROCEDURE_CHANGE')
        generation = runner._store(output, output.invocation_id, 'model-result')
        skill = MemorySkill(**draft.model_dump(), skill_id=body['skill_id'], version=previous.version + 1 if previous else 1,
                            learning_unit_ref=object_ref(unit), verified_feedback_refs=unit.supported_verification_refs,
                            generation_ref=generation)
        bank = bank.with_skill(skill)
        runner._store(skill, 'MEMORY-SKILL-' + skill.skill_id, revision_id=str(skill.version))
        path = SKILL_PATH
        before, after = (json.dumps(item.model_dump(mode='json'), indent=2, ensure_ascii=False, sort_keys=True) for item in (parent.skill_bank, bank))
    diff = '\n'.join(difflib.unified_diff(before.splitlines(), after.splitlines(), fromfile='a/' + path,
                                         tofile='b/' + path, lineterm=''))
    if not diff:
        raise RSIError('CHRONOLOGY_CANDIDATE_HAS_NO_DIFF')
    hypothesis = _generic(body['hypothesis'], maximum=500)
    identity = 'CHRONOLOGY-PATCH-' + canonical_sha256([parent.ref.sha256, operator, output.invocation_id])[:24]
    generation = runner._store(output, output.invocation_id, 'model-result')
    patch = seal(StrategyPatch(object_id=identity, revision_id='1', parent_revision_id=None, created_at=runner.clock(),
        producer=runner._producer(ActorType.MODEL, 'chronology-strategy-modifier'),
        input_bindings=(binding('generation', generation),), patch_id=identity, parent_system_ref=parent.ref,
        target_component=operator, allowed_paths=(path,), actual_diff=diff, learning_unit_ids=(unit.learning_unit_id,),
        hypothesis=hypothesis, budget=budget.token_reservation,
        regression_risks=('preserve relevant observations and permitted references',), status='PROPOSED', data_origin=unit.data_origin))
    validate_strategy_patch(patch, current_system_ref=parent.ref, learning_units=(unit,),
                            approved_paths=(path,), actual_changed_paths=(path,))
    runner._store(patch, patch.object_id)
    return patch, strategy_version(runner, content, operator, skill_bank=bank), skill
