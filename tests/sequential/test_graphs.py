from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from pancreatic_agent.sequential.graphs import probe_receipt


def invoke(database: Path, run_id="RUN-CROSS-PROCESS", value="synthetic", resume=None):
    code = "from pancreatic_agent.sequential.graphs import run_durable_probe; import json,sys; print(json.dumps(run_durable_probe(sys.argv[1],sys.argv[2],sys.argv[3],resume_record_id=sys.argv[4] if len(sys.argv)>4 else None)))"
    command = [sys.executable, "-c", code, str(database), run_id, value]
    if resume is not None:
        command.append(resume)
    return subprocess.run(command, check=True, text=True, capture_output=True).stdout


def test_tech004_sqlite_graph_resumes_in_new_process_without_duplicate_commit(tmp_path):
    database = tmp_path / "runtime.sqlite"
    started = json.loads(invoke(database))
    assert started["__interrupt__"][0]["value"]["assignment_id"] == started["assignment_id"]
    first = probe_receipt(database, "RUN-CROSS-PROCESS")
    resumed = json.loads(invoke(database, resume="SUBMISSION-SYNTHETIC-1"))
    assert resumed["deterministic_hash"] == first["deterministic_hash"]
    assert resumed["resume_record_id"] == "SUBMISSION-SYNTHETIC-1"
    assert probe_receipt(database, "RUN-CROSS-PROCESS")["commit_count"] == 1


def test_tech010_old_graph_or_changed_input_cannot_silently_resume(tmp_path):
    database = tmp_path / "runtime.sqlite"
    invoke(database)
    result = subprocess.run([sys.executable, "-c",
        "from pancreatic_agent.sequential.graphs import run_durable_probe; run_durable_probe('" + str(database) + "','RUN-CROSS-PROCESS','changed',resume_record_id='R')"],
        check=False, text=True, capture_output=True)
    assert result.returncode != 0
    assert "STALE_RUNTIME_RESUME_REJECTED" in result.stderr
    with pytest.raises(ValueError, match="RUN_NOT_FOUND"):
        probe_receipt(database, "UNKNOWN")
