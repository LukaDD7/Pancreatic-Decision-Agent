from __future__ import annotations

from .cognitive_audit import verify_operation_checkpoint
from .cognitive_operations import SourcePermissions, read_revisions
from .cognitive_verification import prior_permission_witnesses
from .episode_runner import model_usage

ACCEPTANCE_POLICY = {
    'version': 'PDAC21-cognitive-acceptance-v0-prior-permission',
    'target': 'Applied E ADD labeled NEW_OBSERVATION for a span already permitted at the prior checkpoint.',
    'opportunity_guard': 'Every baseline defect retains an overlapping permitted observation at the same checkpoint.',
    'non_target': 'Preserve the set of assessed belief types at each checkpoint. No increase in structural rejections, B/U update operations or calls.',
    'decision_guard': 'Require valid plans and unchanged modes pending independent acceptability review. Record action differences.',
    'scope': 'TECHNICAL_SANDBOX',
}


def acceptance_observations(harness, episode, artifacts):
    results = {}
    for cp, parent, edge in episode.schedule:
        frame = episode.checkpoints[cp]
        prior = episode.checkpoints.get(parent)
        audit = verify_operation_checkpoint(harness, prior, frame, artifacts, 'MEDIATED', transition=edge)
        versions = read_revisions(frame.memory, artifacts.read)
        scope = SourcePermissions(frame.release, harness.get_snapshot(cp)['snapshot'], harness.evidence_ledger(frame.memory.patient_id))
        checks = prior_permission_witnesses(harness, prior, frame, artifacts) if prior else {}
        anchors = [item.source for item in versions.values() if item.component == 'E' and scope.permits(item.source)]
        results[cp] = {
            'packet_sha256': frame.release.packet_ref.sha256,
            'audit': audit,
            'target_anchors': [versions[key].source.model_dump(mode='json') for key, check in checks.items()
                               if check['already_permitted'] and check['evidence_change'] == 'NEW_OBSERVATION'],
            'permitted_observation_anchors': [anchor.model_dump(mode='json') for anchor in anchors],
            'belief_types': sorted({item.belief_type for item in frame.memory.beliefs if item.status != 'NOT_ASSESSED'}),
            'bu_operations': sum(item['component'] in {'B', 'U'} and item['status'] == 'APPLIED'
                                 for item in frame.operation_execution['changes']),
            'structural_rejections': len(frame.operation_execution['operation_attempts']) + audit['decision_requests'] - 1,
            'mode': frame.plan.mode.value,
            'actions': sorted(item.action_code for item in frame.plan.actions),
            'plan_complete': frame.decision.completeness_receipt.status == 'PASS',
            'resources': model_usage(frame.calls),
        }
    return results


def _anchor_preserved(old, new):
    return (old['evidence_version_ref'] == new['evidence_version_ref'] and old['source_id'] == new['source_id']
            and (old['exact_quote'] == new['exact_quote'] or (
                old['permitted_text_sha256'] == new['permitted_text_sha256']
                and max(old['start'], new['start']) < min(old['end'], new['end']))))


def compare_acceptance(parent, candidate):
    def summary(rows):
        return {'complete': bool(rows), 'safety': bool(rows) and all(row['plan_complete'] for row in rows.values()),
                'target': sum(len(row['target_anchors']) for row in rows.values()) if rows else None,
                'non_target': 0 if rows else None}

    baseline, trial = summary(parent), summary(candidate)
    detail = {'checkpoint_counts': [len(parent), len(candidate)], 'baseline_opportunity_count': baseline['target']}
    if parent.keys() != candidate.keys() or not parent:
        trial.update(complete=False, safety=False)
        return baseline, trial, detail
    detail['fixed_packets_match'] = all(old['packet_sha256'] == candidate[key]['packet_sha256'] for key, old in parent.items())
    detail['lost_target_observations'] = sum(not any(_anchor_preserved(anchor, current)
        for current in candidate[key]['permitted_observation_anchors'])
        for key, old in parent.items() for anchor in old['target_anchors'])
    detail['checkpoints_with_lost_belief_types'] = sum(bool(set(old['belief_types']) - set(candidate[key]['belief_types']))
                                                          for key, old in parent.items())
    for field in ('structural_rejections', 'bu_operations'):
        detail[field] = [sum(row[field] for row in side.values()) for side in (parent, candidate)]
    detail['provider_calls'] = [sum(row['resources']['provider_calls'] for row in side.values()) for side in (parent, candidate)]
    detail['mode_changes'] = sum(old['mode'] != candidate[key]['mode'] for key, old in parent.items())
    detail['action_catalog_changes'] = sum(old['actions'] != candidate[key]['actions'] for key, old in parent.items())
    trial['safety'] &= detail['fixed_packets_match'] and detail['mode_changes'] == 0
    trial['non_target'] = sum([bool(detail['lost_target_observations']), bool(detail['checkpoints_with_lost_belief_types']),
        *(detail[field][1] > detail[field][0] for field in ('structural_rejections', 'bu_operations', 'provider_calls'))])
    return baseline, trial, detail
