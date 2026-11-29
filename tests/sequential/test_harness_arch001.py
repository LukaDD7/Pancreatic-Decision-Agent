from __future__ import annotations

import tempfile
from pathlib import Path

from scripts.cohort_construction.p2_checkpoint_harness.harness import (
    Harness,
    HarnessConfig,
)
from scripts.cohort_construction.p2_checkpoint_harness.pipeline import CaseRunner
from scripts.cohort_construction.p2_checkpoint_harness.tests.test_pipeline import (
    StubTransport,
    _finish,
    _proposal,
    _sources,
    _units,
)
from scripts.cohort_construction.p2_checkpoint_harness.transport import TransportFailed


def failure():
    return TransportFailed({"status": "FAILED", "attempts": [{"attempt": 1, "reason_code": "TRANSPORT_ERROR"}]})


def runner(directory, answers):
    harness = Harness(case_id="SYNTH", run_dir=directory / "run", cache_dir=directory / "cache",
                      transport=StubTransport(answers), config=HarnessConfig(context_window=1_000_000))
    harness.config.max_transport_recovery_attempts = 0
    return harness, CaseRunner(harness=harness, sources=_sources(), units=_units(), case_id="SYNTH")


def test_tech003_success_then_failure_never_inherits_previous_final():
    with tempfile.TemporaryDirectory() as tmp:
        harness, case = runner(Path(tmp), [_finish("UNIT-A"), failure(), _finish("UNIT-C")])
        try:
            case.run_discovery()
            assert case.discovery["DU-A"]["final"]["note"] == "done"
            assert case.discovery["DU-B"]["stop"] == "request_failed"
            assert case.discovery["DU-B"]["final"] == {}
            assert case.discovery["DU-B"]["failure"]["reason_codes"] == ["TRANSPORT_ERROR"]
        finally:
            harness.close()


def test_tech003_partial_proposals_survive_later_failure_without_final():
    with tempfile.TemporaryDirectory() as tmp:
        answers = [_finish("UNIT-A"),
                   _proposal("PARTIAL-B", "讨论后拟行胰十二指肠切除术。", source_id="S-B"),
                   failure(), _finish("UNIT-C")]
        harness, case = runner(Path(tmp), answers)
        try:
            case.run_discovery()
            failed = case.discovery["DU-B"]
            assert failed["summary"]["proposals"] == 1
            assert failed["final"] == {}
            assert len(case.events) == 1
        finally:
            harness.close()


def test_tech003_failure_then_recovery_uses_only_current_result():
    with tempfile.TemporaryDirectory() as tmp:
        harness, case = runner(Path(tmp), [failure(), _finish("RECOVERED-A"), _finish("UNIT-B"), _finish("UNIT-C")])
        harness.config.max_transport_recovery_attempts = 1
        try:
            case.run_discovery()
            assert case.discovery["DU-A"]["stop"] == "answered"
            assert case.discovery["DU-A"]["final"]["note"] == "done"
            assert case.discovery["DU-A"]["recovery"]["recovered"] is True
        finally:
            harness.close()
