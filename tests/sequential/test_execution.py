from __future__ import annotations

import json

import pytest

from pancreatic_agent.contracts.pdac_v21.common import (
    ActorType,
    DataOrigin,
    FreezeStatus,
    Usage,
)
from pancreatic_agent.contracts.pdac_v21.experiments import ExperimentDefinition
from pancreatic_agent.sequential.contracts import canonical_json, seal
from pancreatic_agent.sequential.execution import (
    CheckpointExecutionInput,
    ExecutionSettings,
    RepairInstruction,
    ReviewSubmission,
    SequentialDomainExecutor,
    TrajectoryExecutionInput,
    execute_rsi_pair,
    runtime_connection,
)
from pancreatic_agent.sequential.model_gateway import (
    ProviderObservation,
    StaticProviderAdapter,
)
from pancreatic_agent.sequential.persistence import ArtifactRepository, AttemptKey, BindingMismatch, RunRepository
from pancreatic_agent.sequential.transitions import TransitionDerivationError, evaluate_decision_update
from pancreatic_agent.sequential.repair import (
    IndependentRepairEvaluation,
    patch_json_value,
)
from pancreatic_agent.sequential.rsi import RSITrajectoryPlan
from tests.sequential.helpers import artifact, make_object
from tests.sequential.synthetic import checkpoint, snapshot, transition
from tests.sequential.test_experiments import BASE
from tests.sequential.test_feedback_repair import (
    VERIFIER,
    make_claim,
    make_verification,
)
from tests.sequential.test_memory_decision import (
    decision_candidate,
    memory_candidate,
    release_at,
)
from tests.sequential.test_release import formal_endpoint


def success(candidate):
    return ProviderObservation(
        status="SUCCESS",
        raw_content=canonical_json(candidate),
        parsed_json=candidate,
        usage=Usage(status="REPORTED", prompt_tokens=8, completion_tokens=2, total_tokens=10),
    )


def kept_memory(assertion="POSITIVE"):
    value = memory_candidate()
    value["evidence"][0]["assertion_state"] = assertion
    value["update_log"] = [{
        **item,
        "previous_object_id": item["current_object_id"],
        "update_type": "KEPT",
        "basis_citation_ids": [],
    } for item in value["update_log"]]
    return value


def definition(condition="S0", family="S0_BASELINE", requests=7):
    return make_object(
        ExperimentDefinition,
        "DEF-EXECUTION-" + condition,
        experiment_id="EXP-EXECUTION-" + condition,
        family=family,
        condition=condition,
        base_system_ref=BASE,
        enabled_memory_components=("E", "B", "U"),
        guideline_access=condition == "B2",
        allowed_tool_names=("SOURCE_READER", "GUIDELINE_RETRIEVAL") if condition == "B2" else ("SOURCE_READER",),
        measurement_isolated_from_decision=True,
        critic_affects_current_output=False,
        max_model_requests=requests,
        freeze_status=FreezeStatus.FROZEN,
    )


def settings(condition="S0", family="S0_BASELINE", requests=7, run_id="RUN-EXECUTION"):
    return ExecutionSettings(
        run_id=run_id,
        patient_id="P",
        purpose="D_evo",
        condition=condition,
        repetition=0,
        definition=definition(condition, family, requests),
        model="static-synthetic-model",
        system_version="SYS-1",
        memory_policy_version="DRAFT-1",
        episode_id="EP-1",
        max_model_requests=requests,
        max_total_tokens=10000,
    )


def review(index):
    return ReviewSubmission(
        submission_id=f"SUBMISSION-{index}",
        data_origin=DataOrigin.SYNTHETIC,
        mode_status="ACCEPTABLE",
        action_status="ACCEPTABLE",
    )


def repair_instruction():
    claim = make_claim()
    verification = make_verification(claim)
    evaluation = IndependentRepairEvaluation(
        evaluation_ref=artifact("REPAIR-EVALUATION"),
        evaluator_actor_id="independent-plan-evaluator",
        evaluator_actor_type=ActorType.INDEPENDENT_HUMAN,
        defect_corrected=True,
        acceptable_plan_preserved=True,
        plan_reference_ref=artifact("PLAN-REFERENCE"),
    )
    return RepairInstruction(
        claim=claim,
        verification=verification,
        allowed_field_paths=("/evidence/0/assertion_state",),
        patch=(("/evidence/0/assertion_state", patch_json_value("NEGATIVE")),),
        permitted_verifier_refs=(VERIFIER,),
        evaluation=evaluation,
        rerun_config_ref=artifact("RERUN-CONFIG"),
    )


def three_checkpoint_input():
    releases = []
    transitions = []
    previous = None
    for index in range(1, 4):
        cp = checkpoint(f"CP-{index}", boundary=f"2026-01-0{index}T00:00:00Z")
        release, packet = release_at(cp)
        releases.append(release)
        if previous is not None:
            transitions.append(transition(
                snapshot(snapshot_id=f"SNAP-{index - 1}", cp=previous),
                snapshot(snapshot_id=f"SNAP-{index}", cp=cp),
                previous,
                cp,
            ))
        previous = cp
    return TrajectoryExecutionInput(
        settings=settings(),
        checkpoints=tuple(
            CheckpointExecutionInput(
                release=release,
                packet_sha256=packet["packet_sha256"],
                transition=None if index == 0 else transitions[index - 1],
                decision_rationale_change=None if index == 0 else "合成输入明确说明跨CP管理理由变化",
                repair=repair_instruction() if index == 0 else None,
                review=review(index + 1),
            )
            for index, release in enumerate(releases)
        ),
    )


def executor_at(tmp_path, adapter):
    repository = RunRepository(tmp_path / "business.sqlite", ArtifactRepository(tmp_path / "artifacts"))
    runtime = runtime_connection(tmp_path / "runtime.sqlite")
    executor = SequentialDomainExecutor(
        repository,
        runtime,
        adapter,
        clock=lambda: "2026-11-29T04:00:00Z",
    )
    return executor, repository, runtime


def test_reg016_score_uses_committed_formal_trajectory_and_current_run_permission(tmp_path):
    first, ta, sa, ra = formal_endpoint(1, "2026-01-02T00:01:00Z")
    second, tb, sb, rb = formal_endpoint(2, "2026-01-03T01:00:00Z")
    edge = transition(sa, sb, first, second)
    next_decision = decision_candidate("ADVANCE")
    next_decision["commitments"] = []
    adapter = StaticProviderAdapter([success(memory_candidate()), success(decision_candidate()),
                                     success(kept_memory()), success(next_decision)])
    executor, repo, runtime = executor_at(tmp_path, adapter)
    try:
        config = settings().model_copy(update={"purpose": "D_locked"})
        run = executor.execute_trajectory(TrajectoryExecutionInput(settings=config, checkpoints=(
            CheckpointExecutionInput(release=ra.release, task=ta, packet_sha256=ra.packet["packet_sha256"], review=review(1)),
            CheckpointExecutionInput(release=rb.release, task=tb, packet_sha256=rb.packet["packet_sha256"],
                                     transition=edge, decision_rationale_change="Synthetic reassessment", review=review(2)),
        )))
        assert run.status == "COMPLETED"
        last = run.checkpoints[-1]
        attempt = AttemptKey(run.run_id, last.unit_id, last.attempt_id, last.input_sha256)
        def score(previous, current, result=last.record.decision_transition):
            return evaluate_decision_update(result, previous_reference_acceptable_modes=frozenset(previous),
                current_reference_acceptable_modes=frozenset(current), repository=repo, attempt=attempt)
        assert score(["HOLD_FOR_EVIDENCE"], ["ADVANCE"]) == "SUCCESS"
        assert score(["HOLD_FOR_EVIDENCE"], ["REDIRECT"]) == "FAILURE"
        assert score(["ADVANCE"], ["ADVANCE"]) == "NOT_APPLICABLE"
        changed = seal(last.record.decision_transition.model_copy(update={"revision_id": "different"}))
        with pytest.raises(TransitionDerivationError, match="COMMITTED_OUTPUT_MISMATCH"):
            score(["HOLD_FOR_EVIDENCE"], ["ADVANCE"], changed)
        grant, _ = repo.current_run_authorization(run.run_id)
        repo.revoke_model_run(run.run_id, grant)
        with pytest.raises(BindingMismatch, match="REVOKED"):
            score(["HOLD_FOR_EVIDENCE"], ["ADVANCE"])
    finally:
        repo.close()
        runtime.close()


def test_aud001_production_entry_executes_three_cp_repair_review_replay_and_statistics(tmp_path):
    first_memory = memory_candidate()
    first_decision = decision_candidate()
    repaired_decision = decision_candidate()
    later_decision = decision_candidate("ADVANCE")
    later_decision["commitments"] = []
    adapter = StaticProviderAdapter([
        success(first_memory),
        success(first_decision),
        success(repaired_decision),
        success(kept_memory("NEGATIVE")),
        success(later_decision),
        success(kept_memory("NEGATIVE")),
        success(later_decision),
    ])
    executor, repository, runtime = executor_at(tmp_path, adapter)
    receipt = executor.execute_trajectory(three_checkpoint_input())

    error = json.loads(repository.artifacts.read(receipt.checkpoints[-1].error_ref)) if receipt.checkpoints[-1].error_ref else None
    assert receipt.status == "COMPLETED", error
    assert receipt.data_origin == DataOrigin.SYNTHETIC
    assert receipt.model_called
    assert len(adapter.calls) == 7
    assert len(receipt.checkpoints) == 3
    last = receipt.checkpoints[-1]
    with pytest.raises(TransitionDerivationError, match="FORMAL_COMMITTED_RESULT_REQUIRED"):
        evaluate_decision_update(last.record.decision_transition, repository=repository,
            attempt=AttemptKey(receipt.run_id, last.unit_id, last.attempt_id, last.input_sha256),
            previous_reference_acceptable_modes=frozenset({"HOLD_FOR_EVIDENCE"}),
            current_reference_acceptable_modes=frozenset({"ADVANCE"}))
    assert [item.review_submission_id for item in receipt.checkpoints] == [
        "SUBMISSION-1", "SUBMISSION-2", "SUBMISSION-3"]
    first = receipt.checkpoints[0].record
    assert first is not None
    assert first.memory.evidence[0].assertion_state == "NEGATIVE"
    assert first.repairs[0].outcome == "FULL_SUCCESS"
    assert len(first.requests) == 3
    assert all(request.messages[1].content for request in first.requests)
    first_decision_input = json.loads(adapter.calls[1].messages[1].content)
    assert first_decision_input["current_memory"]["evidence"][0]["model_evidence_id"] == "ME-1"
    second_memory_input = json.loads(adapter.calls[3].messages[1].content)
    assert second_memory_input["previous_memory"]["evidence"][0]["assertion_state"] == "NEGATIVE"
    third = receipt.checkpoints[2].record
    assert third is not None
    assert third.replay.previous_memory_ref is not None
    assert third.plan.inherited_commitment_refs
    assert third.cognitive_transition is not None
    assert third.decision_transition is not None
    assert receipt.statistics["q_usable"]["value"] == 1
    assert receipt.statistics["scope"] == "SYNTHETIC_ENGINEERING_ONLY"
    assert receipt.statistics["budget"]["status"] == "WITHIN_BUDGET"
    assert repository.connection.execute(
        "SELECT COUNT(*) FROM audit_events WHERE event_type='STAGE_COMMITTED'").fetchone()[0] == 3
    assert repository.connection.execute(
        "SELECT COUNT(*) FROM review_submissions").fetchone()[0] == 3
    runtime.close()
    repository.close()


def test_aud001_committed_checkpoint_recovers_without_recalling_provider(tmp_path):
    value = three_checkpoint_input()
    one_cp = value.model_copy(update={"checkpoints": value.checkpoints[:1], "settings": value.settings.model_copy(update={
        "run_id": "RUN-RECOVERY", "max_model_requests": 3,
        "definition": seal(value.settings.definition.model_copy(update={"max_model_requests": 3, "content_sha256": None})),
    })})
    adapter = StaticProviderAdapter([
        success(memory_candidate()), success(decision_candidate()), success(decision_candidate())])
    executor, repository, runtime = executor_at(tmp_path, adapter)
    with pytest.raises(RuntimeError, match="AFTER_DOMAIN_COMMIT"):
        executor.execute_trajectory(one_cp, after_commit=lambda: (_ for _ in ()).throw(
            RuntimeError("AFTER_DOMAIN_COMMIT")))
    assert len(adapter.calls) == 3

    recovered_adapter = StaticProviderAdapter([])
    recovered_executor = SequentialDomainExecutor(repository, runtime, recovered_adapter,
        clock=lambda: "2026-11-29T04:00:00Z")
    receipt = recovered_executor.execute_trajectory(one_cp)
    assert receipt.status == "COMPLETED"
    assert not recovered_adapter.calls
    assert repository.connection.execute(
        "SELECT COUNT(*) FROM audit_events WHERE event_type='STAGE_COMMITTED'").fetchone()[0] == 1
    runtime.close()
    repository.close()


def test_aud001_failed_model_call_commits_failure_without_waiting_for_clinical_review(tmp_path):
    value = three_checkpoint_input()
    one_cp = value.model_copy(update={"checkpoints": value.checkpoints[:1]})
    adapter = StaticProviderAdapter([ProviderObservation(status="FAILED", error_code="SYNTHETIC_FAILURE")])
    executor, repository, runtime = executor_at(tmp_path, adapter)
    receipt = executor.execute_trajectory(one_cp)
    assert receipt.status == "FAILED"
    assert receipt.checkpoints[0].review_submission_id is None
    assert receipt.checkpoints[0].record is None
    assert receipt.checkpoints[0].error_ref is not None
    assert repository.connection.execute("SELECT COUNT(*) FROM review_submissions").fetchone()[0] == 0
    runtime.close()
    repository.close()


@pytest.mark.parametrize(("condition", "family"), [
    ("B2", "A_B1_B2"),
    ("Z3", "A_Z0_Z3"),
    ("F1", "B_F0_F2"),
])
def test_aud001_experiment_conditions_use_the_same_production_executor(tmp_path, condition, family):
    cp = checkpoint("CP-1")
    release, packet = release_at(cp)
    item = CheckpointExecutionInput(
        release=release,
        packet_sha256=packet["packet_sha256"],
        review=review(1),
        guideline_context={"guideline_id": "SYNTHETIC-FROZEN", "content": "合成指南许可片段"} if condition == "B2" else None,
    )
    value = TrajectoryExecutionInput(
        settings=settings(condition, family, requests=2, run_id="RUN-" + condition),
        checkpoints=(item,),
    )
    adapter = StaticProviderAdapter([success(memory_candidate()), success(decision_candidate())])
    executor, repository, runtime = executor_at(tmp_path, adapter)
    receipt = executor.execute_trajectory(value)
    assert receipt.status == "COMPLETED"
    record = receipt.checkpoints[0].record
    assert record is not None
    assert record.condition_input.condition == condition
    assert record.condition_input.allowed_tool_names == value.settings.definition.allowed_tool_names
    if condition == "B2":
        assert "SYNTHETIC-FROZEN" in adapter.calls[-1].messages[1].content
    runtime.close()
    repository.close()


def test_aud001_rsi_pair_executes_with_common_opportunities_and_independent_runs(tmp_path):
    cp = checkpoint("CP-1")
    release, packet = release_at(cp)

    def trajectory(condition, run_id):
        return TrajectoryExecutionInput(
            settings=settings(condition, "RSI_S_LONG_SINGLE", requests=2, run_id=run_id),
            checkpoints=(CheckpointExecutionInput(
                release=release, packet_sha256=packet["packet_sha256"], review=ReviewSubmission(
                    submission_id="SUBMISSION-" + run_id,
                    data_origin=DataOrigin.SYNTHETIC,
                    mode_status="ACCEPTABLE",
                    action_status="ACCEPTABLE",
                )),),
        )

    adapter = StaticProviderAdapter([
        success(memory_candidate()), success(decision_candidate()),
        success(memory_candidate()), success(decision_candidate()),
    ])
    executor, repository, runtime = executor_at(tmp_path, adapter)
    long_plan = RSITrajectoryPlan("LONG-1", "S_long", BASE, ("P",), 0, 1, 10000, 11, ())
    single_plan = RSITrajectoryPlan("SINGLE-1", "S_single", BASE, ("P",), 0, 1, 10000, 12, ())
    long_result, single_result = execute_rsi_pair(
        executor,
        trajectory("S_long", "RUN-LONG"),
        long_plan,
        trajectory("S_single", "RUN-SINGLE"),
        single_plan,
    )
    assert long_result.status == single_result.status == "COMPLETED"
    assert long_result.run_id != single_result.run_id
    assert long_result.checkpoints[0].record.replay.cache_namespace != single_result.checkpoints[0].record.replay.cache_namespace
    assert len(adapter.calls) == 4
    runtime.close()
    repository.close()


def test_aud001_external_review_submission_resumes_without_model_recall(tmp_path):
    cp = checkpoint("CP-REAL-BOUNDARY")
    synthetic_release, packet = release_at(cp)
    release = seal(synthetic_release.model_copy(update={
        "data_origin": DataOrigin.REAL_CLINICAL, "content_sha256": None}))
    item = CheckpointExecutionInput(release=release, packet_sha256=packet["packet_sha256"])
    value = TrajectoryExecutionInput(
        settings=settings(requests=2, run_id="RUN-EXTERNAL-REVIEW").model_copy(update={
            "authorization_ref": "synthetic-review-boundary-test", "authorization_expires_at": 4102444800.0}),
        checkpoints=(item,))
    adapter = StaticProviderAdapter([success(memory_candidate()), success(decision_candidate())])
    executor, repository, runtime = executor_at(tmp_path, adapter)
    waiting = executor.execute_trajectory(value)
    assert waiting.status == "WAITING_FOR_REVIEW"
    assert len(adapter.calls) == 2
    record = waiting.checkpoints[0].record
    assert record is not None
    assignment = repository.connection.execute(
        "SELECT * FROM review_assignments WHERE assignment_id=?",
        (record.review_assignment_id,)).fetchone()
    payload = {
        "bindings": {
            "packet_sha256": assignment["packet_sha256"],
            "questionnaire_sha256": assignment["questionnaire_sha256"],
            "clinical_content_sha256": assignment["clinical_content_sha256"],
            "checkpoint_ref": release.checkpoint_ref.model_dump(mode="json"),
        },
        "data_origin": "REAL_REVIEW",
        "answers": {"synthetic_boundary_test": True},
    }
    repository.submit_review(
        record.review_assignment_id, "EXTERNAL-SUBMISSION-1", payload, expected_revision=1)

    resumed_item = item.model_copy(update={"resume_submission_id": "EXTERNAL-SUBMISSION-1"})
    resumed_value = value.model_copy(update={"checkpoints": (resumed_item,)})
    recovered_adapter = StaticProviderAdapter([])
    recovered = SequentialDomainExecutor(repository, runtime, recovered_adapter,
        clock=lambda: "2026-11-29T04:00:00Z").execute_trajectory(resumed_value)
    assert recovered.status == "COMPLETED"
    assert recovered.checkpoints[0].review_submission_id == "EXTERNAL-SUBMISSION-1"
    assert recovered.statistics["scope"] == "NO_CLINICAL_REFERENCE_SUPPLIED"
    assert not recovered_adapter.calls
    runtime.close()
    repository.close()


def test_aud001_static_cli_executes_production_chain(tmp_path):
    from pancreatic_agent.sequential.__main__ import main

    cp = checkpoint("CP-CLI")
    release, packet = release_at(cp)
    value = TrajectoryExecutionInput(
        settings=settings(requests=2, run_id="RUN-CLI"),
        checkpoints=(CheckpointExecutionInput(
            release=release, packet_sha256=packet["packet_sha256"], review=review(1)),),
    )
    input_path = tmp_path / "input.json"
    responses_path = tmp_path / "responses.json"
    output_path = tmp_path / "receipt.json"
    input_path.write_text(canonical_json(value.model_dump(mode="json")), encoding="utf-8")
    responses_path.write_text(canonical_json([memory_candidate(), decision_candidate()]), encoding="utf-8")
    exit_code = main([
        "execute-trajectory",
        "--input", str(input_path),
        "--static-responses", str(responses_path),
        "--database", str(tmp_path / "business.sqlite"),
        "--runtime-database", str(tmp_path / "runtime.sqlite"),
        "--artifacts", str(tmp_path / "artifacts"),
        "--output", str(output_path),
    ])
    assert exit_code == 0
    receipt = json.loads(output_path.read_text(encoding="utf-8"))
    assert receipt["status"] == "COMPLETED"
    assert receipt["run_id"] == "RUN-CLI"
    assert receipt["model_called"] is True
    assert receipt["synthetic_review_submissions"] == 1
