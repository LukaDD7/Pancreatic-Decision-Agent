from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
import zipfile
from pathlib import Path

from pancreatic_agent.sequential.cognitive_acceptance import ACCEPTANCE_POLICY as LEGACY_METRIC
from pancreatic_agent.sequential.contracts import canonical_sha256
from pancreatic_agent.sequential.memory_skills import HISTORY_TOOL_NAME

from .run_development_transition import _load
from .run_skill_evolution import ARMS

PROTECTED = re.compile(
    r'/Users/|/Volumes/|SCALE-\d+|\b(?:sk|ghp|github_pat)[_-][A-Za-z0-9_-]{16,}|'
    r'\b1[3-9]\d{9}\b|(?<!\w)\d{17}[0-9Xx](?!\w)|'
    r'(?:19|20)\d\d[-/]\d{1,2}[-/]\d{1,2}T?\d{0,2}:\d{2}'
)
ANALYSIS_WORDS = frozenset('''
    a about absence activate add after already an and appears applicable application as assessment at before bind binding
    can catalog check chronology cite classify clinical compare comparison conditions confirm context could currently
    data decide decision determined different distinction drop duplicate earlier earliest evidence exact execution existing
    explicit explicitly factual first follow from has have historical history if identical identity in independent input
    into is it its lacking later legal line lineage load matches may measurement memory missing needed new next no not
    observation of on one operation original other output packet particular pending permission permitted prior procedure
    program quote reclassify record recorded relevant repeat replay report requested result retains review revision same
    search seen separate should since source span specific state step still supports supplied tagged task temporal that
    the their these this time timing to tool trace traceable uncertain uncertainty under unknown updates use useful
    validate verification verified version visibility visible was what when which with without would
'''.split())
CODE = re.compile(r'^[A-Z][A-Z0-9_./ -]{0,120}$')


def _json_bytes(value):
    return (json.dumps(value, indent=2, ensure_ascii=False) + '\n').encode('utf-8')


def _machine_code(value):
    return value if isinstance(value, str) and CODE.fullmatch(value) else None


def _text_hash(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _review_text(value):
    """Keep process vocabulary and fixed protocol codes. Suppress clinical and identity text."""
    words = re.findall(r'[A-Za-z][A-Za-z_-]*|[^A-Za-z\s]+', value)
    projected = []
    for word in words:
        safe = (word.lower() in ANALYSIS_WORDS or word in {'E', 'ADD', 'NEW_OBSERVATION', 'BEFORE', 'AFTER',
                'HISTORICAL_OBSERVATION', 'SOURCE_REVISION', 'MODEL_CALL_NOT_SUCCESSFUL'})
        if safe:
            projected.append(word)
        elif not projected or projected[-1] != '[已隐去]':
            projected.append('[已隐去]')
    return ' '.join(projected)


def _claim_text(original, word):
    value = original[word]
    if original['defect_type'] == 'SOURCE_ALREADY_PERMITTED' and word == 'claim':
        # The legacy Critic named an analyte or quoted a clinical phrase. Preserve its analytical wording.
        value = re.sub(r'identical [^\n]+? quote', 'identical clinical quote', value)
        value = re.sub(r'\([^\n)]+\)', '(clinical excerpt removed)', value)
        value = re.sub(r'(BEFORE|AFTER)-SOURCE-[a-f0-9]+', r'\1-SOURCE-ANCHORED', value)
        if re.fullmatch(
            r'This E ADD is tagged NEW_OBSERVATION, but the identical (?:clinical )?quote'
            r'(?: \(clinical excerpt removed\))? already appears in the prior permitted source BEFORE-SOURCE-ANCHORED,'
            r' (?:which is )?the same anchored span as AFTER-SOURCE-ANCHORED\.', value):
            return value
    if word == 'expected_local_change' and value == (
            'Reclassify as a re-observation of an already-permitted span rather than a new observation, or drop the duplicate E atom.'):
        return value
    return _review_text(value)


def _legacy(path):
    data = _load(path)
    findings = []
    for row in data['findings']:
        original, proof = row['original'], row['proof']
        claim = original['claim']
        findings.append({'arm': row['arm'], 'claim_sha256': claim['content_sha256'],
            'claim_kind': claim['feedback_kind'], 'defect_type': claim['defect_type'], 'field_path': claim['field_path'],
            **{key + '_projected': _claim_text(claim, key) for key in ('claim', 'expected_local_change')},
            **{key + '_raw_text_sha256': _text_hash(claim[key]) for key in ('claim', 'expected_local_change')},
            'original_verification_status': original['status'], 'verification_status': row['replayed_status'],
            'verification_method': row['replayed_method'],
            'verification_sha256': original['verification']['content_sha256'] if original['verification'] else None,
            'source_permission': row['source_permission'], 'memory_incorporation': row['memory_incorporation'],
            'clinical_event_relation': row['clinical_event_relation'], 'clinical_relevance': row['clinical_relevance'],
            'clinical_impact': row['clinical_impact'], 'learning_disposition': row['learning_disposition'],
            'proof_sha256': canonical_sha256(proof) if proof else None,
            'proof_witness': ({k: v for k, v in proof['witness'].items() if k != 'source_version_ref'} if proof else None)})
    return {'program_only_legacy_count': data['program_only_legacy_count'], 'findings': findings,
            'original_critic_resources': {arm: _usage(row) for arm, row in data['fixed_original_outputs'].items()}}


def _usage(row):
    return {key: row.get(key) for key in ('logical_calls', 'provider_calls', 'cache_hits', 'http_attempts', 'usage', 'known_usage',
                                    'usage_missing_calls')}


def _ref_hash(row):
    return row['sha256'] if row else None


def _operation(row):
    return {**{key: row[key] for key in ('index', 'component', 'operation', 'status', 'evidence_change')},
            'issue': _machine_code(row['issue']), 'before_sha256': _ref_hash(row['before_ref']),
            'after_sha256': _ref_hash(row['after_ref']), 'basis_count': len(row['basis_citation_ids'])}


def _tool_event(row, label):
    tool = row['tool_call']['function']
    try:
        arguments = json.loads(tool['arguments'])
    except (ValueError, TypeError):
        arguments = {}
    if not isinstance(arguments, dict):
        arguments = {}
    reason = arguments.get('reason')
    matches = row['response'].get('matches', ())
    return {'tool': tool['name'], 'arguments_sha256': _text_hash(tool['arguments']),
            'request_id': row['request_id'], 'invocation_id': row['invocation_id'],
            'status': row['response']['status'], 'intended_use': row.get('intended_use'),
            'selection_reason_deidentified': _review_text(reason) if isinstance(reason, str) else None,
            'selection_reason_sha256': _text_hash(reason) if isinstance(reason, str) else None,
            'selected_skill': row.get('selected_skill'), 'skill_visible_to_model': row.get('skill_visible_to_model'),
            'tool_listed_in_loaded_skill': row.get('tool_listed_in_loaded_skill'),
            'selector': {'has_text_query': 'query' in arguments, 'has_source_selector': 'source_ref' in arguments,
                         'has_checkpoint_range': 'checkpoint_range' in arguments} if tool['name'] == HISTORY_TOOL_NAME else None,
            'returned_matches': [{'handle': item['citation_id'],
                'matched_permitted_checkpoint_labels': [label(ref['checkpoint_id']) for ref in item['permission_records']],
                'permission_effective': item['earliest_verified_permission_in_range'] is not None,
                'event_time_status': item['event_time_status']} for item in matches],
            'permission_limited': row['response'].get('permission_limited'), 'incomplete': row['response'].get('incomplete'),
            'ambiguous': row['response'].get('ambiguous'), 'local_provider_calls': row['local_provider_calls']}


def _checkpoint(row, label):
    audit = {key: value for key, value in row['audit'].items() if key != 'checkpoint_id'}
    relation_rows = []
    for evidence in row['assessed']:
        event = evidence['event']
        relation_rows.append({'operation_index': evidence['operation_index'],
            'event_relation_proposed_by_agent': event['agent_relation'], 'uncertainty': event['uncertainty'],
            'comparison_binding': event['binding'], 'comparison_count': len(event['comparison_spans']),
            'comparison_errors': list(map(_machine_code, event.get('binding_errors', []))),
            'clinical_semantic_verification': 'PENDING', 'source_permission': evidence['source_permission'],
            'memory_incorporation': evidence['memory_incorporation']})
    return {'parent': label(row['parent_checkpoint']) if row['parent_checkpoint'] else None, 'audit': audit,
            'packet_sha256': row['packet_sha256'], 'execution_sha256': _ref_hash(row['execution_ref']),
            'operations': [_operation(item) for item in row['operations']],
            'evidence_relations': relation_rows, 'permitted_observation_count': len(row['permitted_anchors']),
            'legacy_target': row['legacy_target'], 'opportunity_count': len(row['opportunities']),
            'opportunities': [item['operation_index'] for item in row['opportunities']],
            'belief_types': row['belief_types'], 'belief_status': row['belief_status'],
            'uncertainty_status': row['uncertainty_status'], 'decision_mode': row['mode'],
            'decision_action_codes': row['actions'], 'plan_complete': row['plan_complete'],
            'decision_clinical_review': 'PENDING', 'decision_sha256': _ref_hash(row['plan_ref']),
            'structural_rejections': list(map(_machine_code, row['structural_rejections'])),
            'skill_application': row['skill_application'],
            'tool_events': [_tool_event(item, label) for item in row['tool_events']],
            'historical_E_operation_indices': row['historical_E_operation_indices'],
            'historical_comparison_operation_indices': row['historical_comparison_operation_indices'],
            'resources': _usage(row['resources'])}


def _failure_summary(root):
    if not (root / 'failure.json').exists():
        return None
    error = _load(root / 'failure.json').get('error', '')
    if not isinstance(error, str):
        return {'status': 'FAILED'}
    parts = error.split(':')
    return {'status': 'FAILED', 'error_type': parts[0] if re.fullmatch(r'[A-Za-z]{1,100}', parts[0]) else None,
            'error_code': _machine_code(parts[1].strip()) if len(parts) > 1 else None, 'raw_error_sha256': _text_hash(error)}


def _operation_failures(root):
    results = []
    for path in sorted((root / 'artifacts').glob('*-operation-rejection/1/*.json')):
        row = _load(path)
        results.append({'code': _machine_code(row['code']), 'operation_index': row['operation_index'],
                        'request_id': row['request_id'], 'invocation_id': row['invocation_id'],
                        'proposal_sha256': _ref_hash(row['raw_proposal_ref']),
                        'rejection_sha256': path.stem})
    return results


def _candidate_generation(root, generation):
    unit = generation.get('learning_unit')
    allowed = {'status': generation.get('status', 'COMPLETED'), 'S0_strategy_sha256': _ref_hash(generation['S0']),
        'learning_unit': ({key: unit[key] for key in ('problem_pattern', 'evidence_scope', 'transferable_rule', 'content_sha256',
            'source_dataset', 'learning_unit_id')} | {
            'verified_feedback_sha256': [_ref_hash(ref) for ref in unit['supported_verification_refs']],
            'input_bindings': [{'role': ref['role'], 'sha256': _ref_hash(ref)} for ref in unit['input_bindings']],
        } if unit else None), 'lesson': generation.get('lesson'), 'candidates': {}, 'generation_calls': []}
    for label in ARMS[1:]:
        candidate = generation.get(label, {})
        if candidate.get('status') == 'PROPOSED':
            patch = candidate['patch']
            allowed['candidates'][label] = {'status': 'PROPOSED', 'strategy_sha256': _ref_hash(candidate['strategy_ref']),
                'content': candidate['content'], 'patch': {key: patch[key] for key in ('target_component', 'allowed_paths',
                    'actual_diff', 'learning_unit_ids', 'hypothesis', 'content_sha256')}, 'skill': candidate['skill']}
        else:
            allowed['candidates'][label] = {'status': candidate.get('status', 'UNAVAILABLE')}
    archive = root / 'evo-generation' / 'artifacts'
    for path in sorted(archive.glob('INV-*/model-result/*.json')):
        call = _load(path)
        allowed['generation_calls'].append({'invocation_id': call['invocation_id'], 'request_id': call['request_id'],
            'request_sha256': call['request_sha256'], 'raw_content_sha256': call['raw_content_sha256'],
            'status': call['status'], 'usage': call['usage']})
    return allowed


def _budget_accounting(root):
    rows = {}
    for path in sorted(root.glob('*/provider_accounting.json')) + sorted(root.glob('D_accept/*/provider_accounting.json')):
        data = _load(path)
        recorded = {}
        for raw in (path.parent / 'artifacts').glob('INV-*/model-result/*.json'):
            call = _load(raw)
            recorded[call['request_id']] = {'invocation_id': call['invocation_id'], 'request_sha256': call['request_sha256'],
                'raw_content_sha256': call['raw_content_sha256'], 'http_attempts': len(call['attempts'])}
        rows[path.parent.name] = {'budget': data['budget'], 'usage': _usage(data['model_usage']),
            'calls': [{**call, **recorded.get(call['request_id'], {})} for call in data['calls']],
            'currency_cost': data['currency_cost']}
    totals = {key: sum(row['budget'][key] for row in rows.values()) for key in (
        'provider_attempts', 'reported_tokens', 'provider_attempts_without_usage', 'token_capacity_reserved')}
    totals.update({key: sum(row['usage']['known_usage'][key] for row in rows.values()) for key in (
        'prompt_tokens', 'completion_tokens')})
    return {'runs': rows, 'totals': totals, 'currency_cost': 'NOT_REPORTED_BY_PROVIDER'}


def _repairability_exports(root):
    findings = []
    for row in _load(root / 'program_feedback.json')['findings']:
        claim, record = row['claim'], row['verification']
        findings.append({'claim': claim['claim'], 'field_path': claim['field_path'], 'claim_sha256': claim['content_sha256'],
            'verification_status': record['status'], 'verification_reason': record['reason'],
            'verification_sha256': record['content_sha256'], 'proof_sha256': _ref_hash(record['reference_ref']),
            'verified_operation_context': row['verified_operation_context']})
    analysis = _load(root / 'repairability.json')
    analysis['verification_refs'] = [_ref_hash(ref) for ref in analysis['verification_refs']]
    return {'analysis': analysis, 'independently_replayed_findings': findings}


def _private_comparison(root, evaluation, policy):
    runs = {}
    for number, patient in enumerate(policy['acceptance_patients'], 1):
        planned = policy['frozen_heldout_schedule'][patient]
        alias = f'validation-{number}'
        cp_ids = {row['checkpoint']: f'CP-{index + 1}' for index, row in enumerate(planned)}

        def label(identity):
            return cp_ids.get(identity, 'Outside-replayed-prefix')

        arms = {}
        for arm in ARMS:
            path = root / 'D_accept' / f'{alias}-{arm}'
            observations = _load(path / 'observations.json') if (path / 'observations.json').exists() else {}
            arms[arm] = {'status': evaluation['heldout_runs'].get(patient, {}).get(arm, {}).get('status', 'NOT_RUN'),
                         'failure': _failure_summary(path), 'rejected_operations': _operation_failures(path),
                         'checkpoints': {label(cp): _checkpoint(row, label) for cp, row in observations.items()}}
        runs[alias] = {'arms': arms, 'gate_by_candidate': {}}
        for arm, gate in evaluation['acceptance'].items():
            row = dict(gate.get('patient_checks', {}).get(patient, {}))
            if 'decision_comparison' in row:
                row['decision_comparison'] = [{**item, 'checkpoint': label(item['checkpoint'])}
                                              for item in row['decision_comparison']]
            runs[alias]['gate_by_candidate'][arm] = row
    return runs


def _discovery_diagnostic(root):
    run = root / 'evo-catalog-first-diagnostic'
    manifest = run / 'fixed_diagnostic.json'
    if not manifest.is_file():
        return None
    scope = {key: value for key, value in _load(manifest).items() if key != 'scope'}
    label = lambda ignored: 'Prior development CP'
    results = []
    for path in sorted((run / 'artifacts').glob('INV-*-historical-tool-*/1/*.json')):
        results.append(_tool_event(_load(path), label))
    observation = run / 'observation.json'
    return {'definition': scope, 'failure': _failure_summary(run), 'tool_events': results,
            'operation_rejections': _operation_failures(run),
            'checkpoint': _checkpoint(_load(observation), label) if observation.is_file() else None}


def write_archive(root, output, receipt, *, previous_runs=(), protocol_doc=None):
    policy = _load(root / 'frozen_evaluation.json')
    gate = _load(root / 'acceptance.json')
    generation = _candidate_generation(root, _load(root / 'generation.json'))
    comparison = _private_comparison(root, gate, policy)
    evo = {}
    for label, folder in [('S0', 'evo-s0'), ('S_skill', 'evo-skill')]:
        arm = root / folder
        path = arm / 'observation.json'
        evo[label] = {'status': 'COMPLETED' if path.is_file() else 'FAILED' if arm.exists() else 'NOT_RUN',
             'checkpoint': _checkpoint(_load(path), lambda ignored: 'Prior development CP') if path.is_file() else None,
             'provider_outputs_replayed': (arm / 'recovery.json').is_file(),
             'rejected_operations': _operation_failures(arm), 'failure': _failure_summary(arm)}
    diagnostic = _discovery_diagnostic(root)
    if diagnostic is not None:
        evo['catalog_order_diagnostic'] = diagnostic
    resources = _budget_accounting(root)
    earlier = []
    for previous in previous_runs:
        previous_policy = _load(previous / 'frozen_evaluation.json')
        if previous_policy['metric'] != policy['metric'] or previous_policy['frozen_heldout_schedule'] != policy['frozen_heldout_schedule']:
            raise ValueError('EARLIER_RUN_DOES_NOT_SHARE_EVALUATION_SCOPE')
        previous_accounting = _budget_accounting(previous)
        earlier.append({'policy_sha256': canonical_sha256(previous_policy),
            'execution_commit': previous_policy['provenance']['execution']['git_head'],
            'accounting': previous_accounting, 'failures': {
                path.parent.name: _failure_summary(path.parent)
                for path in (*previous.glob('*/failure.json'), *previous.glob('D_accept/*/failure.json'))}})
    resources['earlier_attempts'] = earlier
    resources['all_new_attempts_totals'] = {key: value + sum(row['accounting']['totals'][key] for row in earlier)
                                            for key, value in resources['totals'].items()}
    concise_gate = {label: {key: value for key, value in row.items() if key not in {'patient_checks', 'lifecycle'}}
                    for label, row in gate['acceptance'].items()}
    contents = {
        'README.md': receipt.read_bytes(),
        '01-evaluation.json': _json_bytes({'legacy': LEGACY_METRIC, 'frozen_sha256': gate['policy_sha256'],
            'protocol': {key: value for key, value in policy.items() if key not in
                {'evo_patient', 'acceptance_patients', 'evo_checkpoint', 'frozen_heldout_schedule', 'provenance'}},
            'execution_commit': policy['provenance']['execution']['git_head'],
            'source_tree_sha256': policy['provenance']['execution']['source_tree_sha256']}),
        '02-original-critic-and-verification.json': _json_bytes(_legacy(root / 'legacy_feedback_reaudit.json')),
        '03-repairability-and-verified-evidence.json': _json_bytes(_repairability_exports(root)),
        '04-learning-unit-prompt-patch-and-skill.json': _json_bytes(generation),
        '05-d-evo-operations-selection-and-tools.json': _json_bytes(evo),
        '06-d-accept-checkpoint-comparisons.json': _json_bytes(comparison),
        '07-acceptance.json': _json_bytes({'technical_gate': concise_gate, 'clinical_acceptability': gate['clinical_acceptability'],
            'strategy_candidates_returned_to_evolution': False}),
        '08-model-resource-accounting.json': _json_bytes(resources),
    }
    if protocol_doc is not None:
        contents['evidence-chronology-and-skill-contract.md'] = protocol_doc.read_bytes()
    manifest = {name: hashlib.sha256(payload).hexdigest() for name, payload in contents.items()}
    for name, payload in contents.items():
        if PROTECTED.search(payload.decode('utf-8')):
            raise ValueError('PRIVATE_ARCHIVE_CONTAINS_PROTECTED_IDENTIFIER_OR_PATH:' + name)
    contents['SHA256.json'] = _json_bytes(manifest)
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(dir=output.parent, prefix='.skill-evolution-', suffix='.zip')
    os.close(fd)
    try:
        with zipfile.ZipFile(temporary, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            for name, payload in contents.items():
                archive.writestr(name, payload)
        with zipfile.ZipFile(temporary) as archive:
            if archive.testzip() or any(hashlib.sha256(archive.read(name)).hexdigest() != hash_value
                                       for name, hash_value in manifest.items()):
                raise ValueError('PRIVATE_ARCHIVE_CHECKSUM_MISMATCH')
        # The delivery is append-only. A repeated invocation must choose a fresh path.
        os.link(temporary, output)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return {'files': len(contents), 'sha256': hashlib.sha256(output.read_bytes()).hexdigest(),
            'projected_claims': len(_load(root / 'legacy_feedback_reaudit.json')['findings'])}


def main():
    parser = argparse.ArgumentParser(description='Build a local de-identified ZIP from a sealed skill evolution study.')
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--receipt', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--previous-run', type=Path, action='append', default=[])
    parser.add_argument('--protocol-doc', type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    print(json.dumps(write_archive(args.run, args.output, args.receipt,
                                   previous_runs=args.previous_run, protocol_doc=args.protocol_doc)))


if __name__ == '__main__':
    main()
