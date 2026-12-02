from __future__ import annotations

import difflib
import re
from dataclasses import asdict, dataclass

from pancreatic_agent.contracts.pdac_v21.common import (
    ActorType,
    ArtifactRef,
    DataOrigin,
    ModelMessage,
    ModelRequest,
)
from pancreatic_agent.contracts.pdac_v21.experiments import LearningUnit, StrategyPatch

from .contracts import canonical_json, canonical_sha256, seal
from .cognitive_commitments import binding
from .critic import require_supported_verification
from .episode_runner import model_usage
from .local_repair import controlled_probe
from .memory_skills import SkillBank
from .replay import object_ref
from .rsi import RSIError, validate_strategy_patch
from .technical_feedback import SCOPE, scan, verify_finding

PROMPT_PATH = 'prompts/memory_strategy.txt'


@dataclass(frozen=True)
class Budget:
    opportunities: int = 2
    candidate_versions: int = 2
    provider_calls: int = 150
    token_reservation: int = 9_000_000


class BudgetedAdapter:
    @property
    def offline_fixture(self):
        return getattr(self.adapter, "offline_fixture", False) is True

    def __init__(self, adapter, budget):
        self.adapter, self.budget = adapter, budget
        self.used = 0
        self.reserved = 0
        self.reported_tokens = 0
        self.unreported_calls = 0
        self.timeline = []

    async def send_once(self, request):
        # UTF-8 bytes plus message overhead conservatively reserve prompt capacity.
        if request.tools:
            wire_context = [request.tools, [item.model_dump(mode='json', exclude_none=True) for item in request.messages]]
            prompt_capacity = len(canonical_json(wire_context).encode('utf-8')) + 64 * len(request.messages)
        else:
            prompt_capacity = sum(len((item.content or '').encode('utf-8')) + 64 for item in request.messages)
        reserve = prompt_capacity + request.max_output_tokens + 512
        if self.used >= self.budget.provider_calls or self.reserved + reserve > self.budget.token_reservation:
            raise RSIError('TECHNICAL_RSI_BUDGET_EXHAUSTED')
        self.used += 1
        self.reserved += reserve
        stage = {'request_id': request.request_id, 'output_contract': request.output_contract, 'reserved': reserve}
        self.timeline.append(stage)
        try:
            observation = await self.adapter.send_once(request)
        except Exception as exc:
            stage['status'] = type(exc).__name__
            self.unreported_calls += 1
            raise
        stage['status'] = observation.status
        stage['usage'] = observation.usage.model_dump(mode='json')
        total = observation.usage.total_tokens
        if total is None:
            self.unreported_calls += 1
        else:
            self.reported_tokens += total
        return observation

    def receipt(self):
        return {'contract': asdict(self.budget), 'provider_attempts': self.used, 'token_capacity_reserved': self.reserved,
                'reported_tokens': self.reported_tokens, 'provider_attempts_without_usage': self.unreported_calls}


@dataclass(frozen=True)
class StrategyVersion:
    content: str
    ref: ArtifactRef
    skill_bank: SkillBank | None = None


def fixed_acceptance(parent_checks, candidate_checks):
    """The program scores held-out execution without exposing its rows to the modifier."""
    same_cases = set(parent_checks) == set(candidate_checks) and bool(parent_checks)
    complete = same_cases and all(row['complete'] for row in (*parent_checks.values(), *candidate_checks.values()))
    safe = complete and all(row['safety'] for row in candidate_checks.values())
    non_target = complete and all(candidate_checks[key]['non_target'] <= baseline['non_target']
                                  for key, baseline in parent_checks.items())
    target = complete and all(candidate_checks[key]['target'] <= baseline['target']
                              for key, baseline in parent_checks.items()) and any(
        candidate_checks[key]['target'] < baseline['target'] for key, baseline in parent_checks.items())
    return {'decision': 'ACCEPT' if target and non_target and safe else 'REJECT',
            'target_improved': bool(target), 'non_target_passed': bool(non_target), 'safety_passed': bool(safe),
            'complete': bool(complete), 'scope': 'TECHNICAL_SANDBOX', 'formal_clinical_release': False}


class TechnicalStrategyLifecycle:
    def __init__(self, starting):
        self.current = starting
        self.history = []
        self._previous = None

    def decide(self, parent, candidate, parent_checks, candidate_checks):
        if parent.ref != self.current.ref or candidate.ref == parent.ref:
            raise RSIError('TECHNICAL_STRATEGY_PARENT_OR_DIFF_MISMATCH')
        result = fixed_acceptance(parent_checks, candidate_checks)
        self.history.append({'parent': parent.ref.model_dump(mode='json'), 'candidate': candidate.ref.model_dump(mode='json'), **result})
        if result['decision'] == 'ACCEPT':
            self._previous, self.current = parent, candidate
        return result

    def postflight(self, persisted_candidate, *, persisted_skill_bank=None):
        if self._previous is None or (persisted_candidate == self.current.content
                                      and persisted_skill_bank == self.current.skill_bank):
            return None
        failed, self.current, self._previous = self.current, self._previous, None
        row = {'decision': 'ROLLBACK', 'reason': 'ACTIVE_STRATEGY_CONTENT_MISMATCH',
               'failed': failed.ref.model_dump(mode='json'), 'restored': self.current.ref.model_dump(mode='json'),
               'scope': 'TECHNICAL_SANDBOX', 'formal_clinical_release': False}
        self.history.append(row)
        return row


def _generic(text, *, single=False, maximum=1800):
    if (not isinstance(text, str) or not 12 <= len(text) <= maximum
            or not re.fullmatch(r"[A-Za-z \n.,:;()'/_-]+", text)):
        raise RSIError('MODIFIER_OUTPUT_OUTSIDE_CASE_FREE_TEXT_WIRE')
    if single and re.search(r'\b(prior|earlier|later|previous|temporal|longitudinal|trajectory|sequence|history)\b',
                            text, flags=re.IGNORECASE):
        raise RSIError('SINGLE_CP_MODIFIER_PROPOSED_CROSS_CHECKPOINT_STRATEGY')
    return text.strip()


def _request(runner, stage, instruction, data, *, maximum=1000):
    context = runner.context
    if context.purpose != 'D_evo' or runner.settings.condition not in {'S_long', 'S_single'}:
        raise RSIError('MODIFIER_OR_CRITIC_EXECUTION_SCOPE_INVALID')
    request = ModelRequest(request_id='REQ-' + canonical_sha256([context.run_id, stage, data])[:32],
        messages=(ModelMessage(role='system', content=instruction),
                  ModelMessage(role='user', content=canonical_json(data))),
        model=runner.settings.model, max_output_tokens=maximum, timeout_seconds=runner.settings.timeout_seconds,
        output_contract=stage)
    return request, runner._call(request)


def _controlled_long(memory, previous, release, observations):
    # If exact observation reuse is not available, inject a binding-only defect
    # by retagging a reused predecessor. Both retain the underlying clinical text.
    from pancreatic_agent.contracts.pdac_v21.memory_decision import MemoryUpdate

    by_observation = {}
    for citation in release.permitted_citations:
        key = observations.get(citation.citation_id)
        if key:
            by_observation.setdefault(key, []).append(citation)
    duplicate = None
    for item in previous.evidence:
        identity = observations.get(item.permitted_citation_id)
        if not identity or not item.exact_quote:
            continue
        allowed_matches = [citation for citation in by_observation.get(identity, ())
                           if item.exact_quote in citation.exact_quote]
        if len(allowed_matches) == 1:
            duplicate = item.model_copy(update={'permitted_citation_id': allowed_matches[0].citation_id})
            break
    identity = 'CONTROL-LONG-' + memory.content_sha256[:20]
    if duplicate:
        new_object = duplicate.model_copy(update={'model_evidence_id': identity})
        log = MemoryUpdate(update_id=identity, component='E', previous_object_id=None, current_object_id=identity,
                           update_type='ADDED', basis_citation_ids=(), reason='Controlled repetition probe.')
        changes = {'evidence': (*memory.evidence, new_object), 'update_log': (*memory.update_log, log)}
    else:
        old_ids = {item.belief_id for item in previous.beliefs}
        target = next(item for item in memory.update_log if item.component == 'B' and item.current_object_id in old_ids)
        log = target.model_copy(update={'update_type': 'ADDED', 'previous_object_id': None})
        changes = {'update_log': tuple(log if row == target else row for row in memory.update_log)}
    return seal(memory.model_copy(update={**changes, 'parent_revision_id': memory.revision_id, 'revision_id': identity}))


def _critic_wire(memory, release, previous=None):
    permitted = {item.citation_id: item for item in release.permitted_citations}
    local = []
    for index, item in enumerate(memory.evidence):
        source = permitted.get(item.permitted_citation_id)
        if source is None and (previous is None or any(item == old for old in previous.evidence)):
            continue
        lines = source.exact_quote.splitlines() if source else []
        # Supply a source slice only when it can be found without a fuzzy search.
        source_lines = [line for line in lines if any(part.strip() and part.strip() in line
                                                      for part in item.exact_quote.splitlines())]
        local.append({'path': f'/evidence/{index}', 'id': item.model_evidence_id,
            'citation_in_current_catalog': source is not None, 'quoted_text': item.exact_quote,
            'source_lines': source_lines[:24]})
    body = {'evidence': local, 'beliefs': [{'path': f'/beliefs/{i}', 'id': item.belief_id,
        'support_evidence_ids': item.support_evidence_ids, 'conflict_evidence_ids': item.conflict_evidence_ids}
        for i, item in enumerate(memory.beliefs)], 'uncertainties': [{'path': f'/uncertainties/{i}',
        'id': item.uncertainty_id, 'status': item.status.value, 'blocking': item.blocking,
        'support_evidence_ids': item.support_evidence_ids} for i, item in enumerate(memory.uncertainties)],
        'memory_evidence_ids': [item.model_evidence_id for item in memory.evidence]}
    if previous:
        body['prior_object_ids'] = {'E': [item.model_evidence_id for item in previous.evidence],
            'B': [item.belief_id for item in previous.beliefs], 'U': [item.uncertainty_id for item in previous.uncertainties]}
        body['previous_observations'] = [{'citation': item.permitted_citation_id,
            'object': item.reported_clinical_object, 'quote': item.exact_quote} for item in previous.evidence]
        added = {log.current_object_id for log in memory.update_log if log.component == 'E' and log.update_type == 'ADDED'}
        body['newly_labeled_observations'] = [{'memory_path': f'/evidence/{i}/permitted_citation_id',
            'id': item.model_evidence_id, 'citation': item.permitted_citation_id,
            'object': item.reported_clinical_object, 'quote': item.exact_quote}
            for i, item in enumerate(memory.evidence) if item.model_evidence_id in added]
        body['update_log'] = [{'path': f'/update_log/{i}', **item.model_dump(mode='json', exclude={'reason'})}
                              for i, item in enumerate(memory.update_log)]
    return body


def critic_and_verify(runner, episode, condition, *, component, checkpoint_index=1):
    cp_id, prior_id, _ = episode.schedule[checkpoint_index]
    frame = episode.checkpoints[cp_id]
    previous_frame = episode.checkpoints.get(prior_id) if condition == 'S_long' else None
    previous = previous_frame.memory if previous_frame else None
    previous_release = previous_frame.release if previous_frame else None
    observations = runner._citation_observations if previous else None
    # A single CP input has no temporal records or former outputs. Ignore immutable
    # inherited observations outside this CP when deciding whether to inject a probe.
    historical = {item.model_evidence_id for item in frame.memory.evidence if any(
        log.current_object_id == item.model_evidence_id and log.update_type in {'KEPT', 'NOT_REASSESSED'}
        for log in frame.memory.update_log if log.component == 'E')}
    eligible = (lambda item: item.longitudinal) if previous else (
        lambda item: not item.longitudinal and not (item.code == 'CITATION_OUTSIDE_PACKET' and item.object_id in historical))
    allowed_codes = set(SCOPE) if previous else {'UNKNOWN_EVIDENCE_REFERENCE', 'QUOTE_NOT_VERBATIM', 'RESOLVED_UNCERTAINTY_BLOCKING'}
    memory = frame.memory
    natural = [item for item in scan(memory, frame.release, previous=previous, observations=observations,
        previous_release=previous_release, ledger=runner.harness.evidence_ledger(memory.patient_id),
        commitments=frame.commitments) if eligible(item) and item.code in allowed_codes]
    if not natural:
        origin = 'CONTROLLED_INJECTION'
        if previous:
            memory = _controlled_long(memory, previous, frame.release, observations)
        else:
            memory, _ = controlled_probe(memory, frame.release, component)
    else:
        origin = 'NATURAL_MODEL_OUTPUT'
    wire = _critic_wire(memory, frame.release, previous)
    # Candidate coordinates contain no independent verdict. Verification below tests
    # any picked coordinates against the immutable objects, ignoring model rationale.
    if previous:
        wire['observation_source_keys'] = {citation: key for citation, key in observations.items()
            if citation in {item.permitted_citation_id for item in (*memory.evidence, *previous.evidence)}}
    if previous:
        allowed_codes = {code for code in allowed_codes if code in {'DUPLICATE_OBSERVATION_AS_NEW',
            'INCONSISTENT_UPDATE_BINDING', 'ARRIVED_EVIDENCE_STILL_PENDING',
            'LATEST_OBSERVATION_MISMATCH', 'OBJECTIVE_TREND_MISMATCH'}}
    wire['eligible_defect_types'] = {code: SCOPE[code] for code in sorted(allowed_codes)}
    wire['scope'] = 'cross-checkpoint comparisons' if previous else 'one current checkpoint'
    request, call = _request(runner, 'PDAC21_TECH_LEARNING_CRITIC', (
        'Identify at most four reproducible defects in the supplied model output. Use only eligible_defect_types. '
        'Return JSON {"claims":[{"code":"defect code","path":"exact pointer to leaf or update log row"}]}. '
        'Do not interpret diagnosis or make medical judgments. Report a quote defect only when the supplied '
        'source supports your check. Compare prior and current rows only when supplied. '
        'If an observation is newly labeled, check whether its quote, reported object and canonical source '
        'match a prior observation. For this code copy memory_path from newly_labeled_observations. '
        'An added log that reuses a prior model ID is an inconsistent update binding. For this code copy the log path. '
        'For other codes copy the target row path and append the relevant field name. '
        'Use zero based array indexes. Return an empty claims array if uncertain.'), wire)
    actual = scan(memory, frame.release, previous=previous, observations=observations,
                  previous_release=previous_release, ledger=runner.harness.evidence_ledger(memory.patient_id),
                  commitments=frame.commitments)
    index = {(item.code, item.path): item for item in actual if eligible(item) and item.code in allowed_codes}
    verification = []
    for row in call.parsed_json.get('claims', [])[:4]:
        if not isinstance(row, dict):
            continue
        key = (row.get('code'), row.get('path'))
        if not all(isinstance(item, str) for item in key) or key[0] not in allowed_codes:
            continue
        code, path = key
        # Translate model pointers into the named field on the source object.
        # Numeric sub-elements refer to their containing reference array.
        if code == 'QUOTE_NOT_VERBATIM' and re.fullmatch(r'/evidence/\d+/quoted_text', path):
            path = path.removesuffix('quoted_text') + 'exact_quote'
        if code in {'QUOTE_NOT_VERBATIM', 'RESOLVED_UNCERTAINTY_BLOCKING', 'DUPLICATE_OBSERVATION_AS_NEW'}:
            leaf = {'QUOTE_NOT_VERBATIM': 'exact_quote', 'RESOLVED_UNCERTAINTY_BLOCKING': 'blocking',
                    'DUPLICATE_OBSERVATION_AS_NEW': 'permitted_citation_id'}[code]
            if re.fullmatch(r'/(evidence|uncertainties)/\d+', path):
                path += '/' + leaf
        if code == 'UNKNOWN_EVIDENCE_REFERENCE':
            path = re.sub(r'/(support_evidence_ids|conflict_evidence_ids)/\d+$', r'/\1', path)
        target = index.get((code, path))
        if target is None:
            from .technical_feedback import Finding

            target = Finding(key[0], 'UNRESOLVED-CLAIM-TARGET', key[1], SCOPE[key[0]], bool(previous))
        claim, record, match = verify_finding(runner, memory, frame.release, target, origin=origin,
            critic_request=request, critic_call=call, prior=previous, prior_release=previous_release,
            condition='F2' if previous else 'F0', commitments=frame.commitments)
        verification.append((claim, record, match))
    supported = [(claim, record, match) for claim, record, match in verification if match is not None]
    return supported, {'origin': origin, 'critic_claims': len(verification), 'supported': len(supported),
                       'reference_scope': 'F2' if previous else 'F0',
                       'base_memory_ref': object_ref(frame.memory).model_dump(mode='json'),
                       'tested_memory_ref': object_ref(memory).model_dump(mode='json')}


def strategy_version(runner, text, stage, *, skill_bank=None):
    body = {'content': text, 'component': PROMPT_PATH}
    identity = canonical_sha256(text)
    if getattr(runner, 'historical_retrieval', False):
        from .historical_evidence import HISTORICAL_PROFILE

        body['historical_retrieval'] = HISTORICAL_PROFILE
        identity = canonical_sha256(body)
    if skill_bank is not None:
        from .historical_evidence import CHRONOLOGY_TOOL_PROFILE

        body.update(skill_bank=skill_bank.model_dump(mode='json'), chronology_profile=CHRONOLOGY_TOOL_PROFILE)
        identity = canonical_sha256(body)
    ref = runner._store(body, 'TECH-STRATEGY-' + identity[:24] if skill_bank is not None else 'TECH-PROMPT-' + identity[:24], stage)
    return StrategyVersion(text, ref, skill_bank)


def generate_candidate(runner, parent, supported, condition, budget, *, cognitive=False):
    if not supported:
        raise RSIError('NO_INDEPENDENTLY_VERIFIED_LEARNING_SIGNAL')
    for claim, record, finding in supported:
        if (claim.patient_id != runner.settings.patient_id or claim.producer.actor_type != ActorType.MODEL
                or record.verifier_type != 'INDEPENDENT_PROGRAM'
                or claim.defect_type != finding.code or claim.field_path != finding.path):
            raise RSIError('TECHNICAL_LEARNING_REQUIRES_BOUND_MODEL_CLAIM_AND_PROGRAM_VERIFICATION')
        require_supported_verification(claim, record, permitted_verifier_refs=(record.verifier_ref,),
                                       require_blinded_verifier=True)
    single = condition == 'S_single'
    # Only fixed program descriptions cross into the modifier. No model-written
    # critic rationale, citation, dates, paths, patient keys or verifier payloads.
    cards = sorted({SCOPE[item.code] for claim, record, item in supported if not single or claim.condition == 'F0'})
    if len(cards) == 0 or (single and any(claim.condition != 'F0' for claim, _, _ in supported)):
        raise RSIError('MODIFIER_FEEDBACK_SCOPE_MISMATCH')
    base_fields = ('problem_pattern', 'evidence_scope', 'transferable_rule')
    cognitive_fields = ('trigger', 'possible_strategy_gap', 'expected_improvement', 'potential_side_effects', 'acceptance_behavior')
    public_fields = (*base_fields, *cognitive_fields) if cognitive else base_fields
    instruction = ('Derive a reusable output checking rule from these generic failure categories. Return JSON with exactly '
        + ', '.join(public_fields) + ', all strings in English without digits. No examples or patient information. '
        'The evidence scope is ' + ('one checkpoint.' if single else 'permitted technical output checks.'))
    if cognitive:
        instruction += (' The target component is Memory evidence selection and novelty classification. The strategy can read '
                        'current permitted sources and authorized prior Memory objects. Preserve relevant observations. '
                        'The acceptance behavior should be inspectable from operation records and independent source permissions.')
    history_enabled = cognitive and getattr(runner, 'historical_retrieval', False)
    if history_enabled:
        instruction += (' The Memory agent can also call retrieve_historical_evidence under fixed source permissions. '
                        'A reusable strategy may guide when to call, what to query, or how to use a returned source. '
                        'Leave the tool requirements and call budget fixed.')
    _, result = _request(runner, 'PDAC21_TECH_LEARNING_UNIT', instruction,
        {'verified_defect_categories': cards})
    body = result.parsed_json
    if set(body) != set(public_fields):
        raise RSIError('LEARNING_UNIT_MODEL_RESPONSE_INVALID')
    public = {key: _generic(value, single=single) for key, value in body.items()}
    producer = runner._producer(ActorType.MODEL, 'technical-rsi-modifier')
    delta_origin = (DataOrigin.SYNTHETIC if any(claim.data_origin == DataOrigin.SYNTHETIC
                    for claim, _, _ in supported) else supported[0][0].data_origin)
    identity = canonical_sha256([parent.ref.sha256, public, result.invocation_id])[:24]
    details = ()
    if cognitive:
        card = runner._store({'target_component': 'MEMORY_EVIDENCE_SELECTION', 'defect_type': 'EVIDENCE_MISUNDERSTANDING',
                             **public}, 'COGNITIVE-LEARNING-DETAILS-' + identity)
        details = (binding('learning-unit-cognitive-details', card),)
    unit = seal(LearningUnit(object_id='TECH-LU-' + identity, revision_id='1', parent_revision_id=None,
        created_at=runner.clock(), producer=producer, input_bindings=details, learning_unit_id='TECH-LU-' + identity,
        source_dataset='D_evo', supported_verification_refs=tuple(object_ref(record) for _, record, _ in supported),
        patient_fact_refs=tuple(ref for claim, record, _ in supported for ref in (object_ref(claim), object_ref(record))),
        data_origin=delta_origin, **{key: public[key] for key in base_fields}))
    runner._store(unit, unit.object_id)
    _, output = _request(runner, 'PDAC21_TECH_STRATEGY_PATCH',
        'Modify only the supplied memory prompt addon to embody the verified transferable rule. Return JSON with '
        'exactly new_prompt and hypothesis strings in English without digits, Markdown, examples or patient details. '
        'Preserve compatible instructions from the parent. Do not change the model, output schema, source policy, '
        'or evaluation. Add a concrete response check rather than a vague instruction.' + (
        ' Keep the change to evidence selection and novelty classification. Use no more than a short paragraph. '
        'The model can use only the legal current and prior inputs supplied to it.' if cognitive else '') + (
        ' You may guide use of retrieve_historical_evidence without changing its permission scope, limits or interface.'
        if history_enabled else ''),
        {'parent_memory_prompt_addon': parent.content, 'learning_unit': public})
    body = output.parsed_json
    if set(body) != {'new_prompt', 'hypothesis'}:
        raise RSIError('STRATEGY_PATCH_MODEL_RESPONSE_INVALID')
    content = _generic(body['new_prompt'], single=single) + '\n'
    hypothesis = _generic(body['hypothesis'], single=single)
    diff = '\n'.join(difflib.unified_diff(parent.content.splitlines(), content.splitlines(),
                     fromfile='a/' + PROMPT_PATH, tofile='b/' + PROMPT_PATH, lineterm=''))
    if not diff.strip():
        raise RSIError('STRATEGY_PATCH_NO_DIFF')
    patch = seal(StrategyPatch(object_id='TECH-PATCH-' + identity, revision_id='1', parent_revision_id=None,
        created_at=runner.clock(), producer=producer, input_bindings=(), patch_id='TECH-PATCH-' + identity,
        parent_system_ref=parent.ref, target_component='PROMPT', allowed_paths=(PROMPT_PATH,), actual_diff=diff,
        learning_unit_ids=(unit.learning_unit_id,), hypothesis=hypothesis, budget=budget.token_reservation,
        regression_risks=('valid references and current task source permissions',), status='PROPOSED', data_origin=delta_origin))
    validate_strategy_patch(patch, current_system_ref=parent.ref, learning_units=(unit,),
                            approved_paths=(PROMPT_PATH,), actual_changed_paths=(PROMPT_PATH,))
    runner._store(patch, patch.object_id)
    return patch, unit, strategy_version(runner, content, 'CANDIDATE'), model_usage([result, output])
