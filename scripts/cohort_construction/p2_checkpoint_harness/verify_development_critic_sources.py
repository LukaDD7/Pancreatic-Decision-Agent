from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

from pancreatic_agent.contracts.pdac_v21.common import ModelCallResult, ModelRequest
from pancreatic_agent.contracts.pdac_v21.experiments import FeedbackClaim
from pancreatic_agent.sequential.contracts import canonical_sha256
from pancreatic_agent.sequential.persistence import ArtifactRepository, utc_now
from pancreatic_agent.sequential.source_claim_verifier import (
    verify_literal_source_claim,
)
from scripts.cohort_construction.p2_checkpoint_harness.run_development_transition import (
    _execution_provenance,
    _write_private,
)


def read_content_ref(root, ref):
    for path in (root / ref.artifact_id / ref.revision_id).glob('*.json'):
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != path.stem:
            raise ValueError('VERIFICATION_SOURCE_STORAGE_HASH_MISMATCH')
        body = json.loads(data)
        hashed = dict(body)
        if 'content_sha256' in hashed:
            hashed['content_sha256'] = None
        if canonical_sha256(hashed) == ref.sha256:
            return body
    raise ValueError('VERIFICATION_SOURCE_REF_NOT_FOUND')


def execute(critic_directory, source_directory, output, *, code_commit=None, provenance=None):
    os.umask(0o077)
    if output.exists():
        raise ValueError('OUTPUT_MUST_BE_NEW_DIRECTORY')
    summary = json.loads((critic_directory / 'suite_receipt.json').read_text())
    if summary['status'] != 'COMPLETED':
        raise ValueError('CRITIC_SUITE_NOT_COMPLETED')
    output.mkdir(parents=True, mode=0o700)
    artifacts = ArtifactRepository(output / 'artifacts')
    pending = json.loads((critic_directory / 'pending_independent_verification.json').read_text())
    records, unresolved = [], []
    for condition in ('F0', 'F1', 'F2'):
        root = critic_directory / condition / 'artifacts'
        requests = [ModelRequest.model_validate_json(path.read_bytes(), strict=True)
                    for path in root.glob('REQ-*/*/*.json')]
        request = next(item for item in requests if item.output_contract == 'PDAC21_CRITIC_FEEDBACK_V1')
        calls = []
        for path in root.glob('INV-*/*/*.json'):
            body = json.loads(path.read_bytes())
            if 'parsed_json' in body and 'status' in body:
                calls.append(ModelCallResult.model_validate_json(path.read_bytes(), strict=True))
        call = next(item for item in calls if item.request_id == request.request_id)
        for item in pending['claims']:
            if item['condition'] != condition:
                continue
            claim = FeedbackClaim.model_validate_json(json.dumps(item), strict=True)
            result = verify_literal_source_claim(claim, request, call,
                source_reader=lambda ref: read_content_ref(source_directory / 'artifacts', ref),
                code_commit=code_commit, created_at=utc_now())
            if result.record is None:
                unresolved.append({'claim_ref': {'artifact_id': claim.object_id,
                                                 'sha256': claim.content_sha256},
                                   'reason': result.pending_reason})
            else:
                record = result.record
                artifacts.put_immutable(record, artifact_id=record.object_id, revision_id=record.revision_id)
                records.append(record.model_dump(mode='json'))
    receipt = {'format': 'pdac-development-independent-literal-source-verification-1.0',
               'status': 'COMPLETED', 'critic_suite_receipt_sha256': canonical_sha256(summary),
               'claim_count': len(pending['claims']), 'literal_verified_count': len(records),
               'supported_count': sum(item['status'] == 'SUPPORTED' for item in records),
               'refuted_count': sum(item['status'] == 'REFUTED' for item in records),
               'pending_independent_semantic_or_clinical_count': len(unresolved),
               'records': records, 'pending': unresolved,
               'clinical_reference_created': False, 'local_repair_performed': False,
               'learning_or_rsi_performed': False, 'development_only': True,
               'execution_provenance': provenance}
    _write_private(output / 'verification_receipt.json', receipt)
    files = [{'path': str(path.relative_to(output)), 'byte_sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
             for path in sorted(output.rglob('*')) if path.is_file()]
    _write_private(output / 'artifact_manifest.json', {'artifacts': files, 'self_included': False})
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description='Independently verify only typed literal Critic source claims.')
    parser.add_argument('--critic-dir', type=Path, required=True)
    parser.add_argument('--source-replay-dir', type=Path, required=True)
    parser.add_argument('--migration-report', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args(argv)
    report = json.loads(args.migration_report.read_text())
    provenance = _execution_provenance(args.migration_report, report)
    result = execute(args.critic_dir, args.source_replay_dir, args.output_dir,
                     code_commit=provenance['execution']['git_head'], provenance=provenance)
    print(json.dumps({key: value for key, value in result.items()
                      if key not in {'records', 'pending', 'execution_provenance'}}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
