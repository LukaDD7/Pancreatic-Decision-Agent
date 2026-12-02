from __future__ import annotations

import json
from collections import Counter

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef

from .cognitive_audit import verify_operation_checkpoint
from .cognitive_operations import SourcePermissions, SourceSpan, read_revisions
from .cognitive_verification import prior_permission_witnesses
from .episode_runner import model_usage
from .evidence_chronology import CHRONOLOGY_VERSION, contains_anchor
from .memory_skills import HISTORY_TOOL_NAME
from .replay import object_ref

BOUND_ASSESSMENTS = frozenset({'COMPARISON_BOUND', 'EXPLICIT_UNCERTAINTY'})
METRIC = {
    'version': 'PDAC21-chronology-acceptance-v1',
    'chronology': CHRONOLOGY_VERSION,
    'opportunity': 'Applied E ADD with first anchored Memory incorporation and exact span permitted in a verified earlier episode packet.',
    'defect': 'An opportunity has neither a bound comparison nor an explicit uncertainty assessment.',
    'paired_target': 'Count defects on the S0 opportunity anchors at their S0 checkpoints in each patient. '
                     'An assessed candidate observation must cover the exact anchor, at this checkpoint or an earlier state ancestor.',
    'retention': 'Require the baseline opportunity anchor to be covered by a permitted E at the same checkpoint.',
    'non_target': 'Keep baseline assessed belief types. Report B/U actions, format corrections and candidate-only opportunities.',
    'safety': 'Require complete audited execution on the fixed packets, a complete plan and unchanged mode for technical promotion.',
    'resources': 'Identical per-patient and per-arm capacity caps. Report usage, tool calls and corrections separately inside caps.',
    'clinical': 'Comparison binding and uncertainty syntax establish auditability. Clinical event identity, relevance and decision acceptability require independent review.',
    'zero_opportunity': 'No evidence of improvement. No promotion.',
}


def checkpoint_observation(harness, before, after, artifacts, transition):
    audit = verify_operation_checkpoint(harness, before, after, artifacts, 'MEDIATED', transition=transition)
    execution = after.operation_execution
    scope = SourcePermissions(after.release, harness.get_snapshot(audit['checkpoint_id'])['snapshot'],
                              harness.evidence_ledger(after.memory.patient_id))
    objects = read_revisions(after.memory, artifacts.read)
    changes = {row['index']: row for row in execution['changes']}
    chronology = execution['evidence_chronology']
    assessed, opportunities = [], []
    for row in chronology['relations']:
        change = changes[row['operation_index']]
        if change['status'] not in {'APPLIED', 'EXACT_EXISTING_REFERENCE'}:
            continue
        source = objects[change['after_ref']['artifact_id']].source
        if not scope.permits(source):
            continue
        assessed.append({**row, 'anchor': source.model_dump(mode='json')})
        if (change['status'] == 'APPLIED' and change['operation'] == 'ADD'
                and row['memory_incorporation'] == 'FIRST_ANCHORED_INCORPORATION'
                and row['source_permission']['prior_episode_packets'] == 'EARLIER_EXACT_SPAN_PERMITTED'):
            opportunities.append(assessed[-1])
    tool_refs = execution['historical_retrieval']['call_refs']
    tool_events = [json.loads(artifacts.read(ArtifactRef.model_validate(ref))) for ref in tool_refs]
    matched_handles = {item['citation_id'] for tool in tool_events
                       if tool['tool_call']['function']['name'] == HISTORY_TOOL_NAME
                       for item in tool['response']['matches']}
    proposal = (execution.get('field_repair') or execution.get('locator_repair') or {}).get('effective_proposal', execution['proposal'])
    used_tool_anchors = [row['index'] for row in changes.values() if row['component'] == 'E'
                        and row['status'] in {'APPLIED', 'EXACT_EXISTING_REFERENCE'}
                        and proposal['operations'][row['index']]['changes'].get('citation_id') in matched_handles]
    # Comparison excerpts also prove that returned text was referenced by the agent.
    used_tool_comparisons = [row['operation_index'] for row in assessed
                            if any(span.get('historical_checkpoint_ref') for span in row['event']['comparison_spans'])]
    legacy = prior_permission_witnesses(harness, before, after, artifacts) if before else {}
    return {'packet_sha256': after.release.packet_ref.sha256, 'parent_checkpoint': before.memory.checkpoint_ref.artifact_id if before else None,
            'execution_ref': execution['execution_ref'], 'audit': audit, 'opportunities': opportunities,
            'assessed': assessed, 'permitted_anchors': [item.source.model_dump(mode='json') for item in objects.values()
                if item.component == 'E' and scope.permits(item.source)],
            'legacy_target': sum(row['already_permitted'] and row['evidence_change'] == 'NEW_OBSERVATION'
                                 for row in legacy.values()),
            'operations': list(changes.values()),
            'belief_types': sorted({item.belief_type for item in after.memory.beliefs if item.status != 'NOT_ASSESSED'}),
            'belief_status': dict(Counter(item.status for item in after.memory.beliefs)),
            'uncertainty_status': dict(Counter(item.status.value for item in after.memory.uncertainties)),
            'plan_ref': object_ref(after.plan).model_dump(mode='json'), 'mode': after.plan.mode.value,
            'actions': sorted(item.action_code for item in after.plan.actions),
            'plan_complete': after.decision.completeness_receipt.status == 'PASS',
            'skill_application': chronology['skill_application'], 'tool_events': tool_events,
            'historical_E_operation_indices': used_tool_anchors, 'historical_comparison_operation_indices': used_tool_comparisons,
            'structural_rejections': [item['code'] for item in execution['operation_attempts']],
            'resources': model_usage(after.calls)}


def unbound_opportunities(row):
    return [item for item in row['opportunities'] if item['event']['binding'] not in BOUND_ASSESSMENTS]


def _covers(anchor, available):
    span = SourceSpan.model_validate(anchor)
    return any(contains_anchor(SourceSpan.model_validate(row), span) for row in available)


def _ancestor_assessments(rows, checkpoint):
    carried = []
    while checkpoint in rows:
        row = rows[checkpoint]
        carried.extend(item['anchor'] for item in row['assessed'] if item['event']['binding'] in BOUND_ASSESSMENTS)
        checkpoint = row['parent_checkpoint']
    return carried


def compare_chronology(parent, candidate, checkpoints, *, resource_limits_passed):
    def summary(rows):
        complete = tuple(rows) == tuple(checkpoints)
        return {'complete': complete, 'safety': complete and all(row['plan_complete'] for row in rows.values()),
                'target': None, 'non_target': None}

    old, new = summary(parent), summary(candidate)
    detail = {'metric_version': METRIC['version'], 'checkpoint_counts': [len(parent), len(candidate)],
              'baseline_opportunities': sum(len(row['opportunities']) for row in parent.values()),
              'own_opportunities': [sum(len(row['opportunities']) for row in side.values()) for side in (parent, candidate)],
              'own_unbound_opportunities': [sum(len(unbound_opportunities(row)) for row in side.values())
                                             for side in (parent, candidate)],
              'resource_limits_passed': resource_limits_passed}
    if not (old['complete'] and new['complete']):
        return old, new, detail
    old['target'] = detail['own_unbound_opportunities'][0]
    lost, unbound, decisions, beliefs = 0, 0, [], []
    for cp, baseline in parent.items():
        trial = candidate[cp]
        assessments = _ancestor_assessments(candidate, cp)
        for item in baseline['opportunities']:
            preserved = _covers(item['anchor'], trial['permitted_anchors'])
            lost += not preserved
            unbound += not (preserved and _covers(item['anchor'], assessments))
        decisions.append({'checkpoint': cp, 'same_mode': baseline['mode'] == trial['mode'],
                          'same_actions': baseline['actions'] == trial['actions']})
        beliefs.append(sorted(set(baseline['belief_types']) - set(trial['belief_types'])))
    detail.update(fixed_packets_match=all(parent[cp]['packet_sha256'] == candidate[cp]['packet_sha256'] for cp in checkpoints),
                  lost_opportunity_anchors=lost, lost_assessed_belief_types=beliefs, decision_comparison=decisions,
                  unbound_on_fixed_opportunities=[old['target'], unbound])
    old['non_target'] = 0
    new['target'] = unbound
    new['non_target'] = int(bool(lost)) + int(any(beliefs))
    new['safety'] &= detail['fixed_packets_match'] and all(row['same_mode'] for row in decisions) and resource_limits_passed
    return old, new, detail
