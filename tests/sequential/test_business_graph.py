from __future__ import annotations

import json
import sqlite3
import subprocess
import sys

import pytest

from pancreatic_agent.contracts.pdac_v21.common import CompletedStageResult
from pancreatic_agent.sequential.graphs import run_business_graph
from pancreatic_agent.sequential.persistence import ArtifactRepository, RunRepository
from tests.sequential.helpers import ZERO_HASH, artifact


def _runtime(path):
    connection = sqlite3.connect(path, check_same_thread=False)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=FULL")
    return connection


def _setup(tmp_path):
    artifacts = ArtifactRepository(tmp_path / "artifacts")
    repository = RunRepository(tmp_path / "business.sqlite", artifacts)
    repository.create_run("RUN", "P", "D_evo", max_model_requests=2)
    cp = artifact("CP-1")
    repository.create_review_assignment("ASSIGN-1", "RUN", cp, "a" * 64, "b" * 64, "c" * 64)
    return repository, artifacts, cp


def _result(artifacts):
    output = artifacts.put_immutable({"synthetic": "output"}, artifact_id="OUTPUT-1", revision_id="1")
    receipt = artifacts.put_immutable({"synthetic": "receipt"}, artifact_id="RECEIPT-1", revision_id="1")
    return CompletedStageResult(
        run_id="RUN", unit_id="CP-1", attempt_id="ATTEMPT-1", input_sha256=ZERO_HASH,
        partial_refs=(), status="COMPLETED", output_ref=output, receipt_ref=receipt)


def test_tech005_business_graph_recovers_commit_without_reexecution_and_requires_real_review(tmp_path):
    repository, artifacts, cp = _setup(tmp_path)
    calls = []

    def first_executor(lease):
        calls.append(lease.key.attempt_id)
        return _result(artifacts)

    def crash_after_commit():
        raise RuntimeError("SYNTHETIC_CRASH_AFTER_BUSINESS_COMMIT")

    runtime = _runtime(tmp_path / "runtime.sqlite")
    with pytest.raises(RuntimeError, match="CRASH_AFTER_BUSINESS"):
        run_business_graph(
            repository, runtime, run_id="RUN", unit_id="CP-1", attempt_id="ATTEMPT-1",
            input_sha256=ZERO_HASH, executor_id="WORKER", review_assignment_id="ASSIGN-1",
            executor=first_executor, after_commit=crash_after_commit)
    assert calls == ["ATTEMPT-1"]
    assert repository.connection.execute(
        "SELECT COUNT(*) FROM audit_events WHERE event_type='STAGE_COMMITTED'").fetchone()[0] == 1
    runtime.close()
    repository.close()

    artifacts = ArtifactRepository(tmp_path / "artifacts")
    repository = RunRepository(tmp_path / "business.sqlite", artifacts)

    def forbidden_executor(lease):
        raise AssertionError("COMMITTED_BUSINESS_EXECUTOR_RERAN")

    runtime = _runtime(tmp_path / "runtime.sqlite")
    recovered = run_business_graph(
        repository, runtime, run_id="RUN", unit_id="CP-1", attempt_id="ATTEMPT-1",
        input_sha256=ZERO_HASH, executor_id="WORKER", review_assignment_id="ASSIGN-1",
        executor=forbidden_executor)
    assert recovered["recovered_commit"] is True
    assert recovered["__interrupt__"][0]["value"]["assignment_id"] == "ASSIGN-1"
    assert calls == ["ATTEMPT-1"]
    payload = {
        "bindings": {
            "packet_sha256": "a" * 64,
            "questionnaire_sha256": "b" * 64,
            "clinical_content_sha256": "c" * 64,
            "checkpoint_ref": cp.model_dump(mode="json"),
        },
        "answers": {"synthetic": "submitted"},
    }
    repository.submit_review("ASSIGN-1", "SUBMISSION-1", payload, expected_revision=1)
    completed = run_business_graph(
        repository, runtime, run_id="RUN", unit_id="CP-1", attempt_id="ATTEMPT-1",
        input_sha256=ZERO_HASH, executor_id="WORKER", review_assignment_id="ASSIGN-1",
        executor=forbidden_executor, resume_submission_id="SUBMISSION-1")
    assert completed["review_submission_id"] == "SUBMISSION-1"
    assert repository.connection.execute(
        "SELECT COUNT(*) FROM audit_events WHERE event_type='STAGE_COMMITTED'").fetchone()[0] == 1
    runtime.close()
    repository.close()


def test_tech005_business_commit_recovers_across_three_processes_without_reexecution(tmp_path):
    repository, _, cp = _setup(tmp_path)
    repository.close()
    code = r'''
import json
import sqlite3
import sys
from pathlib import Path
from pancreatic_agent.contracts.pdac_v21.common import CompletedStageResult
from pancreatic_agent.sequential.graphs import run_business_graph
from pancreatic_agent.sequential.persistence import ArtifactRepository, RunRepository
from tests.sequential.helpers import ZERO_HASH

root = Path(sys.argv[1])
mode = sys.argv[2]
artifacts = ArtifactRepository(root / "artifacts")
repository = RunRepository(root / "business.sqlite", artifacts)
runtime = sqlite3.connect(root / "runtime.sqlite", check_same_thread=False)
runtime.execute("PRAGMA journal_mode=WAL")
runtime.execute("PRAGMA synchronous=FULL")

def forbidden_executor(lease):
    raise AssertionError("COMMITTED_BUSINESS_EXECUTOR_RERAN")

def first_executor(lease):
    output = artifacts.put_immutable({"synthetic": "output"}, artifact_id="OUTPUT-1", revision_id="1")
    receipt = artifacts.put_immutable({"synthetic": "receipt"}, artifact_id="RECEIPT-1", revision_id="1")
    return CompletedStageResult(
        run_id="RUN", unit_id="CP-1", attempt_id="ATTEMPT-1", input_sha256=ZERO_HASH,
        partial_refs=(), status="COMPLETED", output_ref=output, receipt_ref=receipt)

def crash_after_commit():
    raise RuntimeError("SYNTHETIC_CRASH_AFTER_BUSINESS_COMMIT")

try:
    result = run_business_graph(
        repository, runtime, run_id="RUN", unit_id="CP-1", attempt_id="ATTEMPT-1",
        input_sha256=ZERO_HASH, executor_id="WORKER", review_assignment_id="ASSIGN-1",
        executor=first_executor if mode == "first" else forbidden_executor,
        resume_submission_id="SUBMISSION-1" if mode == "resume" else None,
        after_commit=crash_after_commit if mode == "first" else None)
    print(json.dumps(result))
finally:
    runtime.close()
    repository.close()
'''
    first = subprocess.run([sys.executable, "-c", code, str(tmp_path), "first"],
                           check=False, text=True, capture_output=True)
    assert first.returncode != 0
    assert "CRASH_AFTER_BUSINESS" in first.stderr

    recovered_process = subprocess.run([sys.executable, "-c", code, str(tmp_path), "recover"],
                                       check=True, text=True, capture_output=True)
    recovered = json.loads(recovered_process.stdout)
    assert recovered["recovered_commit"] is True
    assert recovered["__interrupt__"][0]["value"]["assignment_id"] == "ASSIGN-1"

    repository = RunRepository(tmp_path / "business.sqlite", ArtifactRepository(tmp_path / "artifacts"))
    payload = {
        "bindings": {
            "packet_sha256": "a" * 64,
            "questionnaire_sha256": "b" * 64,
            "clinical_content_sha256": "c" * 64,
            "checkpoint_ref": cp.model_dump(mode="json"),
        },
        "answers": {"synthetic": "submitted"},
    }
    repository.submit_review("ASSIGN-1", "SUBMISSION-1", payload, expected_revision=1)
    repository.close()

    completed_process = subprocess.run([sys.executable, "-c", code, str(tmp_path), "resume"],
                                       check=True, text=True, capture_output=True)
    assert json.loads(completed_process.stdout)["review_submission_id"] == "SUBMISSION-1"
    repository = RunRepository(tmp_path / "business.sqlite", ArtifactRepository(tmp_path / "artifacts"))
    assert repository.connection.execute(
        "SELECT COUNT(*) FROM audit_events WHERE event_type='STAGE_COMMITTED'").fetchone()[0] == 1
    repository.close()


def test_aud003_business_resume_rejects_changed_input_before_completing(tmp_path):
    repository, artifacts, cp = _setup(tmp_path)
    runtime = _runtime(tmp_path / "runtime.sqlite")
    first = run_business_graph(
        repository, runtime, run_id="RUN", unit_id="CP-1", attempt_id="ATTEMPT-1",
        input_sha256=ZERO_HASH, executor_id="WORKER", review_assignment_id="ASSIGN-1",
        executor=lambda _: _result(artifacts))
    assert "__interrupt__" in first
    payload = {
        "bindings": {
            "packet_sha256": "a" * 64,
            "questionnaire_sha256": "b" * 64,
            "clinical_content_sha256": "c" * 64,
            "checkpoint_ref": cp.model_dump(mode="json"),
        },
        "answers": {"synthetic": "submitted"},
    }
    repository.submit_review("ASSIGN-1", "SUBMISSION-1", payload, expected_revision=1)

    def forbidden(_):
        raise AssertionError("executor must not rerun")

    with pytest.raises(ValueError, match="BUSINESS_RESUME_BINDING_MISMATCH:input_sha256"):
        run_business_graph(
            repository, runtime, run_id="RUN", unit_id="CP-1", attempt_id="ATTEMPT-1",
            input_sha256="f" * 64, executor_id="WORKER", review_assignment_id="ASSIGN-1",
            executor=forbidden, resume_submission_id="SUBMISSION-1")
    resumed = run_business_graph(
        repository, runtime, run_id="RUN", unit_id="CP-1", attempt_id="ATTEMPT-1",
        input_sha256=ZERO_HASH, executor_id="WORKER", review_assignment_id="ASSIGN-1",
        executor=forbidden, resume_submission_id="SUBMISSION-1")
    assert resumed["input_sha256"] == ZERO_HASH
    assert resumed["review_submission_id"] == "SUBMISSION-1"
    runtime.close()
    repository.close()
