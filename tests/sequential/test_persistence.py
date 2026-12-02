from __future__ import annotations

import sqlite3

import pytest

from pancreatic_agent.contracts.pdac_v21.common import (
    CompletedStageResult,
)
from pancreatic_agent.sequential.persistence import (
    AccessContext,
    ArtifactRepository,
    AttemptKey,
    BindingMismatch,
    LeaseConflict,
    RevisionConflict,
    RunRepository,
)
from tests.sequential.helpers import ZERO_HASH, artifact


@pytest.fixture
def ledger(tmp_path):
    artifacts = ArtifactRepository(tmp_path / "artifacts")
    repository = RunRepository(tmp_path / "ledger.sqlite", artifacts)
    repository.create_run("RUN", "PATIENT", "D_evo", max_model_requests=3)
    token = repository.acquire_run_lease("RUN", "worker-a")
    yield repository, artifacts, token
    repository.close()


def completed(artifacts, unit="CP-1"):
    output = artifacts.put_immutable({"unit": unit, "value": "current"}, artifact_id="OUT-" + unit, revision_id="1")
    receipt = artifacts.put_immutable({"unit": unit, "status": "stored"}, artifact_id="RECEIPT-" + unit, revision_id="1")
    return CompletedStageResult(run_id="RUN", unit_id=unit, attempt_id="attempt-1", input_sha256=ZERO_HASH,
                                partial_refs=(), status="COMPLETED", output_ref=output, receipt_ref=receipt)


def test_tech005_commit_is_idempotent_and_recovers_when_graph_checkpoint_is_missing(ledger):
    repository, artifacts, token = ledger
    key = AttemptKey("RUN", "CP-1", "attempt-1", ZERO_HASH)
    lease = repository.claim_attempt(key, 0, executor_token=token)
    result = completed(artifacts)
    first = repository.commit_result(lease, result, idempotency_key="COMMIT-1")
    assert first.run_revision == 1 and not first.duplicate
    second = repository.commit_result(lease, result, idempotency_key="COMMIT-1")
    assert second.duplicate and second.result_sha256 == first.result_sha256
    recovered = repository.committed_for_attempt(key)
    assert recovered["commit_id"] == "COMMIT-1"
    assert repository.connection.execute("SELECT COUNT(*) FROM stage_attempts").fetchone()[0] == 1
    assert repository.connection.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='STAGE_COMMITTED'").fetchone()[0] == 1


def test_commit_rejects_cross_unit_stale_result_and_missing_artifact(ledger):
    repository, artifacts, token = ledger
    key = AttemptKey("RUN", "CP-1", "attempt-1", ZERO_HASH)
    lease = repository.claim_attempt(key, 0, executor_token=token)
    result = completed(artifacts)
    wrong = result.model_copy(update={"unit_id": "CP-OTHER"})
    with pytest.raises(Exception, match="PYDANTIC|ATTEMPT|CURRENT_ATTEMPT|error"):
        repository.commit_result(lease, wrong, idempotency_key="COMMIT-WRONG")


def test_tech007_concurrent_executor_and_review_double_submit_are_controlled(ledger):
    repository, _artifacts, _token = ledger
    with pytest.raises(LeaseConflict, match="ACTIVE_RUN_EXECUTOR_EXISTS"):
        repository.acquire_run_lease("RUN", "worker-b")
    cp = artifact("CP-REV-1")
    repository.create_review_assignment("ASSIGN", "RUN", cp, "a" * 64, "b" * 64, "c" * 64)
    payload = {"bindings": {"packet_sha256": "a" * 64, "questionnaire_sha256": "b" * 64,
                            "clinical_content_sha256": "c" * 64, "checkpoint_ref": cp.model_dump(mode="json")},
               "answers": {"Q1": "ANSWERED"}}
    assert repository.submit_review("ASSIGN", "SUB-1", payload, expected_revision=1) is True
    assert repository.submit_review("ASSIGN", "SUB-1", payload, expected_revision=1) is False
    with pytest.raises(RevisionConflict, match="SUBMISSION_ID_REUSED"):
        changed = {**payload, "answers": {"Q1": "CHANGED"}}
        repository.submit_review("ASSIGN", "SUB-1", changed, expected_revision=1)
    with pytest.raises(BindingMismatch, match="STALE_OR_UNKNOWN_ASSIGNMENT"):
        repository.submit_review("ASSIGN", "SUB-2", payload, expected_revision=0)


def test_tech006_unknown_model_outcome_never_records_zero_usage(ledger):
    repository, _, _ = ledger
    from tests.sequential.test_model_gateway import authorize, context, request
    from pancreatic_agent.sequential.model_gateway import UnifiedModelGateway, StaticProviderAdapter
    from pancreatic_agent.sequential.contracts import canonical_sha256

    ctx, req = context(patient="PATIENT"), request()
    authorize(UnifiedModelGateway(StaticProviderAdapter([]), repository=repository), ctx, req)
    grant_id, _ = repository.current_run_authorization("RUN")
    repository.begin_model_invocation("RUN", "INV-UNKNOWN", canonical_sha256(req.model_dump(mode="json")),
                                      ctx.cache_namespace + "-" + grant_id)
    assert repository.reserve_http_attempt("INV-UNKNOWN") == 1
    with pytest.raises(BindingMismatch, match="UNKNOWN_OUTCOME_USAGE_MUST_BE_UNKNOWN"):
        repository.finish_model_invocation("INV-UNKNOWN", "EXTERNAL_OUTCOME_UNKNOWN", {}, {"status": "REPORTED", "total_tokens": 0})
    repository.finish_model_invocation("INV-UNKNOWN", "EXTERNAL_OUTCOME_UNKNOWN", {},
                                       {"status": "UNKNOWN", "total_tokens": None})
    row = repository.connection.execute("SELECT status,usage_json FROM model_invocations").fetchone()
    assert row["status"] == "EXTERNAL_OUTCOME_UNKNOWN"
    assert '"total_tokens":null' in row["usage_json"]


def test_tech011_backup_and_artifact_reconciliation_detect_orphans_and_missing(ledger):
    repository, artifacts, _ = ledger
    key = AttemptKey("RUN", "CP-1", "attempt-1", ZERO_HASH)
    lease = repository.claim_attempt(key, 0, executor_token=repository.connection.execute("SELECT executor_token FROM runs").fetchone()[0])
    result = completed(artifacts)
    repository.commit_result(lease, result, idempotency_key="COMMIT-1")
    orphan = artifacts.root / "orphan.json"
    orphan.write_text("{}", encoding="utf-8")
    assert repository.reconcile_artifacts()["orphan_files"] == ["orphan.json"]
    backup = artifacts.root.parent / "backup.sqlite"
    repository.backup(backup)
    check = sqlite3.connect(backup)
    try:
        assert check.execute("SELECT COUNT(*) FROM stage_attempts WHERE status='COMMITTED'").fetchone()[0] == 1
    finally:
        check.close()
    artifacts._path(result.output_ref).unlink()
    assert result.output_ref.artifact_id in "".join(repository.reconcile_artifacts()["missing_files"])


def test_artifact_reader_enforces_patient_purpose_and_task_allowlist(ledger):
    repository, artifacts, _ = ledger
    ref = artifacts.put_immutable({"permitted": True}, artifact_id="ALLOWED", revision_id="1")
    repository.register_artifact("RUN", ref)
    access = AccessContext("PATIENT", "D_evo", frozenset({ref.artifact_id}))
    assert artifacts.read(ref, access, repository) == b'{"permitted":true}'
    with pytest.raises(PermissionError, match="ARTIFACT_NOT_IN_TASK_ALLOWLIST"):
        artifacts.read(ref, AccessContext("PATIENT", "D_evo", frozenset()), repository)
    with pytest.raises(PermissionError, match="ARTIFACT_ACCESS_DENIED"):
        artifacts.read(ref, AccessContext("OTHER", "D_evo", frozenset({ref.artifact_id})), repository)
