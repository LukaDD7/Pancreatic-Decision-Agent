from __future__ import annotations

import hashlib
from collections import Counter

from pancreatic_agent.contracts.pdac_v21.environment import (
    EvidenceLedger,
    EvidenceSnapshot,
)
from pancreatic_agent.sequential.contracts import canonical_json, verify_sealed
from pancreatic_agent.sequential.replay import object_ref

from .run_development_transition import _load, _write_private
from .stages.evidence_delta import AVAILABILITY_ORIGINS, classify_availability


def _json_index(directory, field):
    rows = [_load(path) for path in sorted(directory.glob('*.json'))]
    index = {item[field]: item for item in rows}
    if len(index) != len(rows):
        raise ValueError('FROZEN_AUDIT_DUPLICATE_IDENTITY')
    return index


def _read_packets(case_inputs):
    from pathlib import Path

    packets = {}
    for entry in case_inputs['packets']:
        path = Path(entry['path'])
        if hashlib.sha256(path.read_bytes()).hexdigest() != entry['byte_sha256']:
            raise ValueError('FROZEN_AUDIT_PACKET_HASH_MISMATCH')
        packet = _load(path)
        packets[packet['checkpoint_id']] = packet
    return packets


def audit_frozen_availability(migration_path, output):
    report = _load(migration_path)
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    totals = Counter({item: 0 for item in AVAILABILITY_ORIGINS})
    directions = Counter()
    exclusion = Counter()
    cases = {}
    transition_count = 0
    for case_id, inputs in sorted(report['input']['cases'].items()):
        case_dir = migration_path.parent / case_id
        packets = _read_packets(inputs)
        transitions = _json_index(case_dir / 'transitions', 'transition_id')
        transition_count += len(transitions)
        deltas = _json_index(case_dir / 'evidence_deltas', 'delta_id')
        ledgers = [EvidenceLedger.model_validate_json(path.read_bytes(), strict=True)
                   for path in (case_dir / 'ledgers').glob('*.json')]
        if len(ledgers) != 1 or ledgers[0].patient_id != case_id:
            raise ValueError('FROZEN_AUDIT_LEDGER_IDENTITY')
        verify_sealed(ledgers[0])
        versions = {item.evidence_version_id: item for item in ledgers[0].versions}
        tasks = _json_index(case_dir / 'tasks', 'task_id')
        snapshots = [EvidenceSnapshot.model_validate_json(path.read_bytes(), strict=True)
                     for path in (case_dir / 'snapshots').glob('*.json')]
        snapshot_by_cp = {item.checkpoint_ref.artifact_id: item for item in snapshots}
        memberships = {cp: {entry.evidence_version_ref.artifact_id: entry for entry in snapshot.entries}
                       for cp, snapshot in snapshot_by_cp.items()}
        visible = {}
        exclusions = {}
        for cp_id, packet in packets.items():
            visible[cp_id] = {item['source_id']: item['source_sha256'] for item in packet['included_sources']}
            exclusions[cp_id] = {item['source_id']: item.get('reason') for item in packet['excluded_sources']}
        lineage = _load(case_dir / 'researcher_only' / 'source_lineage.json')['entries']
        projections = {(item['checkpoint_id'], item['source_id']): item for item in lineage}
        rows = []
        classes = Counter({item: 0 for item in AVAILABILITY_ORIGINS})
        for item in deltas.values():
            if item['change_type'] != 'AVAILABILITY_CHANGED':
                continue
            edge = transitions[item['transition_ref']['artifact_id']]
            left, right = (edge[field]['artifact_id'] for field in ('from_checkpoint_ref', 'to_checkpoint_ref'))
            if (edge['from_snapshot_hash'] != snapshot_by_cp[left].snapshot_sha256
                    or edge['to_snapshot_hash'] != snapshot_by_cp[right].snapshot_sha256):
                raise ValueError('FROZEN_AUDIT_SNAPSHOT_BINDING')
            old = versions[item['before_version_ref']['artifact_id']]
            new = versions[item['after_version_ref']['artifact_id']]
            for cp, version, field in ((left, old, 'before'), (right, new, 'after')):
                ref = object_ref(version)
                membership = memberships[cp].get(version.evidence_version_id)
                if (item[field + '_version_ref'] != ref.model_dump(mode='json')
                        or membership is None or membership.evidence_version_ref != ref
                        or item['availability_' + field] != f'{membership.disposition.value}:{membership.reason_code}'):
                    raise ValueError('FROZEN_AUDIT_VERSION_OR_DISPOSITION_BINDING')
            old_left = item['availability_before'].startswith('INCLUDED:')
            new_right = item['availability_after'].startswith('INCLUDED:')
            source = new.source_anchor.source_id
            old_projection = projections.get((left, source))
            new_projection = projections.get((right, source))
            # A length-preserving redaction printed at both checkpoints is not
            # a processing change across the transition. Require different bytes
            # of the same declared source under an explicit transformation.
            processing = bool(old_projection and new_projection
                and old_projection['legacy_declared_source_sha256'] == new_projection['legacy_declared_source_sha256']
                and old_projection['delivery_text_sha256'] != new_projection['delivery_text_sha256']
                and (old_projection['delivery_transform'] or new_projection['delivery_transform']))
            old_reason, new_reason = exclusions[left].get(source), exclusions[right].get(source)
            scope_change = bool({old_reason, new_reason} & {'OUTSIDE_TASK_SCOPE', 'TASK_SCOPE_EXCLUDED'})
            category = classify_availability(item['availability_before'], item['availability_after'], new,
                before_boundary=tasks[snapshot_by_cp[left].task_ref.artifact_id]['time_boundary'],
                after_boundary=tasks[snapshot_by_cp[right].task_ref.artifact_id]['time_boundary'],
                documented_processing=processing, documented_scope_change=scope_change)
            direction = 'ENTERED_PACKET' if not old_left and new_right else (
                'LEFT_PACKET' if old_left and not new_right else 'DISPOSITION_OR_REASON_ONLY')
            classes[category] += 1
            directions[direction] += 1
            exclusion[new_reason or old_reason or 'NO_EXPLICIT_REASON'] += 1
            rows.append({'delta_id': item['delta_id'], 'legacy_delta_sha256': item['content_sha256'],
                'transition_id': edge['transition_id'], 'before_cp': left, 'after_cp': right,
                'source_version_ref': item['after_version_ref'], 'direction': direction, 'classification': category,
                'old_reason': old_reason, 'new_reason': new_reason,
                'before_snapshot_state': item['availability_before'], 'after_snapshot_state': item['availability_after'],
                'source_in_left_original_packet': source in visible[left], 'source_in_right_original_packet': source in visible[right],
                'verified_available_at': new.availability_status.value,
                'clinical_evidence_confirmed': category == 'NEWLY_VISIBLE_EVIDENCE'})
        totals.update(classes)
        cases[case_id] = dict(classes)
        _write_private(output / (case_id + '.json'), {'case_id': case_id, 'rows': rows, 'counts': dict(classes)})
    expected = report['totals']['candidate_clinical_delta_entries']
    summary = {'status': 'COMPLETE' if sum(totals.values()) == expected else 'DENOMINATOR_MISMATCH',
               'migration_sha256': hashlib.sha256(migration_path.read_bytes()).hexdigest(),
               'transition_count': transition_count, 'case_count': len(cases), 'expected': expected,
               'audited': sum(totals.values()), 'classes': dict(totals), 'directions': dict(directions),
               'explicit_exclusion_reasons': dict(exclusion), 'by_case': cases}
    _write_private(output / 'audit_receipt.json', summary)
    print(canonical_json({key: value for key, value in summary.items() if key != 'by_case'}), flush=True)
    return 0 if summary['status'] == 'COMPLETE' else 2
