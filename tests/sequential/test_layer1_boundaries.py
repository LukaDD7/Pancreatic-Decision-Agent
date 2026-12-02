"""Synthetic controls for scoped replay, partial scheduling and interval precision."""
import asyncio
import copy
import json
from dataclasses import replace

import pytest

from pancreatic_agent.contracts.pdac_v21.common import ActorType
from pancreatic_agent.contracts.pdac_v21.environment import TimePrecision, VerificationStatus
from pancreatic_agent.sequential.contracts import canonical_sha256
from pancreatic_agent.sequential.decision import DecisionValidationError, build_decision
from pancreatic_agent.sequential.development import DevelopmentReplayError
from pancreatic_agent.sequential.episode_harness import EpisodeHarness
from pancreatic_agent.sequential.episode_runner import EpisodeRunner, episode_schedule
from pancreatic_agent.sequential.memory import update_memory
from pancreatic_agent.sequential.model_gateway import StaticProviderAdapter, UnifiedModelGateway
from pancreatic_agent.sequential.persistence import BindingMismatch
from pancreatic_agent.sequential.replay import ReplayPermissionError
from scripts.cohort_construction.p2_checkpoint_harness.export_research_contract import adapt_frozen_run
from scripts.cohort_construction.p2_checkpoint_harness.release_adapter import ReleaseAdapterError, review_context_sha256
from scripts.cohort_construction.p2_checkpoint_harness.stages.evidence_ledger import assess_availability
from scripts.cohort_construction.p2_checkpoint_harness.stages.transitions import bind_transition_snapshots, validate_transition
from scripts.cohort_construction.p2_checkpoint_packet import build_source_manifest, compile_partition
from tests.sequential.helpers import producer, reseal
from tests.sequential.synthetic import evidence, transition
from tests.sequential.test_development import SyntheticTransitionProvider, repository, settings
from tests.sequential.test_memory_decision import RAW, decision_candidate, memory_candidate, replay_at
from tests.sequential.test_migration_export import POLICIES, two_checkpoint_case
from tests.sequential.test_model_gateway import authorize, context, new_gateway, request, success
from tests.sequential.test_release import RAW as SOURCE, bound_cp, compile_it, formal_endpoint, inputs, proposal, questionnaire, semantic_audit


def scheduled_case(clocks, comparators=None):
    run = two_checkpoint_case()
    cards = []
    for index, value in enumerate(clocks):
        packet = copy.deepcopy(run["checkpoint_materials"][min(index, 1)])
        cp = f"CP-SYNTH-{index + 1}"
        packet["checkpoint_id"] = cp
        packet["evaluation"]["clock"] = value if isinstance(value, dict) else {
            "value": f"2026-01-{value:02}", "precision": "date"}
        prior = (comparators or {}).get(index + 1)
        if prior:
            packet["global_adjudication"].update(checkpoint_id=cp, comparator_checkpoint_id=f"CP-SYNTH-{prior}")
        else:
            packet.pop("global_adjudication", None)
        del packet["content_sha256"]
        packet["content_sha256"] = canonical_sha256(packet)
        cards.append(packet)
    run["checkpoint_materials"] = cards
    manifest = run["material_manifest"]
    manifest["packets"] = [{key: c[key] for key in ("checkpoint_id", "content_sha256")} for c in cards]
    manifest["management_episodes"][0]["checkpoint_ids"] = [c["checkpoint_id"] for c in cards]
    del manifest["manifest_sha256"]
    manifest["manifest_sha256"] = canonical_sha256(manifest)
    return EpisodeHarness(adapt_frozen_run(run, None, POLICIES))


def schedule(harness):
    return episode_schedule(harness, settings().patient_id, settings().episode_id)


def test_i04_prefix_limit_resume_and_blocked_successor(tmp_path):
    h = scheduled_case([2, 3, 3, 4, 5])
    plan = schedule(h)
    assert [p for _, p, _ in plan.steps] == [None, "CP-SYNTH-1", "CP-SYNTH-1"]
    assert plan.status == "PARTIAL"
    assert all(edge.analysis_eligibility == "INELIGIBLE" and edge.relation_type == "NAVIGATION_ONLY"
               for _, _, edge in plan.steps[1:])
    assert [(b.checkpoint_id, b.reason) for b in plan.frontier] == [
        ("CP-SYNTH-4", "EPISODE_STATE_PARENT_AMBIGUOUS"), ("CP-SYNTH-5", "EPISODE_PREDECESSOR_BLOCKED")]
    repo = repository(tmp_path)
    try:
        provider = SyntheticTransitionProvider()
        runner = EpisodeRunner(h, settings(), repo, provider)
        first = runner.execute_episode(checkpoint_limit=1)
        assert first.receipt["status"] == "PARTIAL" and len(first.checkpoints) == 1
        resumed = EpisodeRunner(h, settings(), repo, provider).execute_episode(resume=first.checkpoints, checkpoint_limit=5)
        assert len(resumed.checkpoints) == 3 and resumed.receipt["status"] == "PARTIAL"
        assert resumed.receipt["resumed_checkpoint_count"] == 1
        assert not h.get_transitions(settings().episode_id)
        with pytest.raises(DevelopmentReplayError, match="INVALID_EPISODE_PREFIX_LENGTH"):
            runner.execute_episode(checkpoint_limit=6)
        with pytest.raises(DevelopmentReplayError, match="PATIENT_BINDING"):
            episode_schedule(h, "OTHER", settings().episode_id)
        grant, _ = repo.current_run_authorization(settings().run_id)
        repo.revoke_model_run(settings().run_id, grant)
        with pytest.raises(BindingMismatch, match="REVOKED"):
            runner.execute_episode(resume=first.checkpoints)
    finally:
        repo.close()


def test_i04_resolved_comparator_preserves_sibling_and_multiple_roots_are_blocked():
    # D and E have the same pair of immediate predecessors. Only D has a comparator.
    h = scheduled_case([2, 3, 3, 4, 4], {4: 2})
    p = schedule(h)
    assert (p.steps[-1][0], p.steps[-1][1]) == ("CP-SYNTH-4", "CP-SYNTH-2")
    assert p.steps[-1][2] in h.get_transitions(settings().episode_id)
    assert [b.checkpoint_id for b in p.frontier] == ["CP-SYNTH-5"]
    multiple = schedule(scheduled_case([2, 2, 3]))
    assert multiple.status == "BLOCKED" and not multiple.steps
    assert [b.reason for b in multiple.frontier].count("EPISODE_INITIAL_CLOCK_AMBIGUOUS") == 2
    invalid = schedule(scheduled_case([{"value": "2026-02-31", "precision": "date"}]))
    assert invalid.status == "BLOCKED" and invalid.frontier[0].reason == "EPISODE_CHECKPOINT_CLOCK_UNKNOWN"


def test_resume_requires_the_recorded_output_and_original_invocations(tmp_path):
    h = scheduled_case([2, 3])
    repo = repository(tmp_path)
    runner = EpisodeRunner(h, settings(), repo, SyntheticTransitionProvider())
    try:
        run = runner.execute_episode(checkpoint_limit=1)
        cp, frame = next(iter(run.checkpoints.items()))
        for changed in (replace(frame, memory=reseal(frame.memory, revision_id="other-revision")),
                        replace(frame, requests=frame.requests[-1:], calls=frame.calls[-1:])):
            with pytest.raises(DevelopmentReplayError, match="RESUME_STEP_BINDING_MISMATCH"):
                runner.execute_episode(checkpoint_limit=1, resume={cp: changed})
    finally:
        repo.close()


def test_i04_padded_minute_is_unordered_with_its_first_second():
    h = scheduled_case([{"value": "2026-01-02T10:00:00+08:00", "precision": precision}
                        for precision in ("second", "minute")])
    assert schedule(h).status == "BLOCKED"


@pytest.mark.parametrize("clocks,arguments,exit_code,expected,step_count", [
    ([2, 3, 3, 4], ["--preflight", "--checkpoint-limit", "2"], 0, "PARTIAL", 2),
    ([2, 2, 3], ["--preflight"], 2, "BLOCKED", 0),
    ([2, 3, 3, 4], ["--preflight", "--checkpoint-limit", "5"], 2, "INVALID_EPISODE_PREFIX_LENGTH", None),
    ([2, 3, 3, 4], ["--checkpoint-limit", "4", "--decision-counterfactual", "4"],
     2, "COUNTERFACTUAL_INDEX_OUTSIDE_REPLAY_PREFIX", None),
])
def test_i04_cli_preflights_only_executable_steps(tmp_path, monkeypatch, clocks, arguments, exit_code, expected, step_count):
    from scripts.cohort_construction.p2_checkpoint_harness import run_longitudinal_development as cli

    case = settings().patient_id
    harness = scheduled_case(clocks)
    monkeypatch.setattr(cli, "load_case", lambda *args: (harness, settings().episode_id))
    monkeypatch.setattr(cli, "_execution_provenance", lambda *args: {})
    monkeypatch.setattr(cli, "load_boyu_settings", lambda: pytest.fail("unexecutable work reached provider setup"))
    migration = tmp_path / "migration.json"
    migration.write_text("{}")
    output = tmp_path / "replay"
    assert cli.main(["episode", "--migration", str(migration), "--case", case,
                     "--output", str(output), *arguments]) == exit_code
    if step_count is None:
        failure = json.loads((output / case / "failure.json").read_text())
        assert expected in str(failure["error"])
    else:
        receipt = json.loads((output / case / "preflight.json").read_text())
        assert receipt["schedule_status"] == expected
        assert len(receipt["schedule"]) == step_count and receipt["frontier"]
    assert not (output / case / "runs.sqlite3").exists()


@pytest.mark.parametrize("source,precision,cutoff,cutoff_precision,expected", [
    ("12:00:00", "MINUTE", "12:00:00", "SECOND", "REVIEW_REQUIRED"),
    ("12:00:00", "MINUTE", "12:00:59", "SECOND", "REVIEW_REQUIRED"),
    ("12:00:00", "MINUTE", "12:01:00", "MINUTE", "INCLUDED"),
    ("12:01:00", "SECOND", "12:00:00", "MINUTE", "EXCLUDED"),
    ("12:00:00", "SECOND", "12:00:00", "MINUTE", "INCLUDED"),
    ("12:00:00.000000001", "SECOND", "12:00:00", "SECOND", "EXCLUDED"),
])
def test_formal_availability_respects_original_precision(source, precision, cutoff, cutoff_precision, expected):
    instant = lambda clock: "2026-03-01T" + clock + "Z"
    version = evidence(available=instant(source))
    version = reseal(version, times=(version.times[0].model_copy(update={"precision": TimePrecision(precision)}),))
    assert assess_availability(version, instant(cutoff), boundary_precision=cutoff_precision,
                               policy_version="synthetic", formal=True)[0].value == expected


def test_task_review_cutoff_change_and_doctor_independence():
    cp, task, snap, _ = inputs()
    pending = reseal(task, time_boundary=None, time_boundary_status="REVIEW_REQUIRED",
                     time_boundary_raw="2026-01-02", time_boundary_precision="DAY")
    pending_cp, pending_snap = bound_cp(pending, cp, snap)
    for purpose in ("MODEL_FORMAL", "DOCTOR_REVIEW"):
        with pytest.raises(ReleaseAdapterError, match="TASK_TIME_BOUNDARY_UNRESOLVED"):
            compile_it(checkpoint=pending_cp, task=pending, snapshot=pending_snap, purpose=purpose)
    compiled = compile_partition(build_source_manifest("M-SYNTHETIC", [
        {"source_id": "S-1", "source_version": "1", "text": SOURCE}]), proposal())
    old = semantic_audit(compiled)
    old["release_context_sha256"] = review_context_sha256(cp, task, snap, questionnaire(), "MODEL_FORMAL")
    changed = reseal(task, time_boundary="2026-01-03T00:00:00Z")
    changed_cp, changed_snap = bound_cp(changed, cp, snap)
    with pytest.raises(ReleaseAdapterError, match="REVIEW_CONTEXT_CHANGED"):
        compile_it(checkpoint=changed_cp, task=changed, snapshot=changed_snap, semantic_audit=old, purpose="MODEL_FORMAL")
    cp = reseal(cp, independent_validity=VerificationStatus.NOT_REVIEWED)
    cp, snap = bound_cp(task, cp, snap)
    assert compile_it(checkpoint=cp, snapshot=snap).release.purpose == "DOCTOR_REVIEW"
    with pytest.raises(ReleaseAdapterError, match="CHECKPOINT_INDEPENDENT_REVIEW_REQUIRED"):
        compile_it(checkpoint=cp, snapshot=snap, purpose="MODEL_FORMAL")
    with pytest.raises(ReleaseAdapterError, match="MEMBER_HASH"):
        compile_it(checkpoint=cp, snapshot=reseal(snap, snapshot_sha256="0" * 64))


def test_formal_longitudinal_replay_binds_both_tasks_releases_outputs_and_review():
    a, ta, sa, ra = formal_endpoint(1, "2026-01-02T00:01:00Z")
    b, tb, sb, rb = formal_endpoint(2, "2026-01-03T01:00:00Z")
    edge = transition(sa, sb, a, b)
    review = {"independent_review_ref": edge.independent_review_ref,
              "review_input_sha256": edge.comparability_assessment.review_input_sha256}
    assert validate_transition(edge, [a, b], [sa, sb], review).analysis_eligibility == "REVIEW_REQUIRED"
    for releases, tasks in [
            ((ra.release, rb.release), None), ((ra.release, rb.release), (tb, ta)),
            ((rb.release, ra.release), (ta, tb)),
            ((reseal(ra.release, purpose="MODEL_DEVELOPMENT"), rb.release), (ta, tb))]:
        assert validate_transition(edge, [a, b], [sa, sb], review, endpoint_releases=releases,
                                   endpoint_tasks=tasks).analysis_eligibility == "REVIEW_REQUIRED"
    first = replay_at(ra.release, ra.packet)
    dev = replay_at(reseal(ra.release, purpose="MODEL_DEVELOPMENT", input_bindings=()), ra.packet)
    context = dict(raw_output_ref=RAW, producer=producer(ActorType.MODEL), created_at="2026-01-04T00:00:00Z")
    def state(replay):
        memory = update_memory(replay, memory_candidate(), memory_policy_version="SYNTHETIC", system_version="S1",
                               episode_id="EP-1", **context)
        return memory, build_decision(replay, memory, decision_candidate(), **context)
    memory, decision = state(first)
    dev_memory, dev_decision = state(dev)
    assert dev_memory.input_packet_hash == memory.input_packet_hash
    with pytest.raises(DecisionValidationError, match="FORMAL_MEMORY_RELEASE_BINDING_REQUIRED"):
        build_decision(first, dev_memory, decision_candidate(), **context)
    args = dict(previous_memory=memory, previous_plan=decision.plan, commitments=decision.commitments,
                relation=edge, previous_release=ra.release, transition_tasks=(ta, tb))
    assert replay_at(rb.release, rb.packet, **args).previous_memory == memory
    for updates, reason in [
            ({"previous_release": None}, "PREVIOUS_RELEASE_REQUIRED"),
            ({"previous_memory": dev_memory, "previous_plan": dev_decision.plan,
              "commitments": dev_decision.commitments}, "PARENT_PACKET_MISMATCH"),
            ({"previous_plan": dev_decision.plan}, "PARENT_PACKET_MISMATCH"),
            ({"transition_tasks": (tb, ta)}, "TRANSITION_TASK_MISMATCH"),
            ({"relation": reseal(edge, from_snapshot_hash="0" * 64)}, "TRANSITION_SNAPSHOT_MISMATCH"),
            ({"relation": reseal(edge, to_snapshot_hash="0" * 64)}, "TRANSITION_SNAPSHOT_MISMATCH"),
            ({"relation": reseal(edge, management_question_id="other")}, "REVIEW_INPUT_CHANGED"),
            ({"relation": reseal(edge, relation_type="NAVIGATION_ONLY")}, "NOT_INDEPENDENTLY_ELIGIBLE"),
            ({"relation": reseal(edge, independent_review_ref=None)}, "NOT_INDEPENDENTLY_ELIGIBLE")]:
        with pytest.raises(ReplayPermissionError, match=reason):
            replay_at(rb.release, rb.packet, **{**args, **updates})
    rebound = bind_transition_snapshots(edge, sa, reseal(sb, snapshot_sha256="0" * 64))
    assert rebound.independent_review_ref is None and rebound.comparability_assessment.reviewer_ref is None
    tied, tied_task, tied_snap, tied_result = formal_endpoint(2, ta.time_boundary)
    with pytest.raises(ReplayPermissionError, match="ORDER_UNVERIFIED"):
        replay_at(tied_result.release, tied_result.packet, **{**args, "transition_tasks": (ta, tied_task),
                  "relation": transition(sa, tied_snap, a, tied)})


@pytest.mark.parametrize("invalid", ["expired", "revoked"])
def test_scoped_grant_for_cache_resume_and_read(tmp_path, monkeypatch, invalid):
    provider = StaticProviderAdapter([success()])
    gateway = new_gateway(tmp_path, provider)
    repo = gateway.repository
    ctx, req = context(), request()
    try:
        with pytest.raises(BindingMismatch, match="MISSING"):
            asyncio.run(gateway.invoke(req, ctx))
        release = authorize(gateway)
        result = asyncio.run(gateway.invoke(req, ctx))
        assert asyncio.run(gateway.invoke(req, ctx)).cache_hit
        reopened = UnifiedModelGateway(provider, repository=repo)
        assert asyncio.run(reopened.invoke(req, ctx)).cache_hit
        repo.verify_model_result(req, result, ctx)
        with pytest.raises(BindingMismatch, match="FINAL_REQUEST_NOT_BOUND"):
            asyncio.run(gateway.invoke(req.model_copy(update={"temperature": 0.4}), ctx))
        with pytest.raises(BindingMismatch, match="RELEASE_CHANGED"):
            gateway.bind_request(req, ctx, "EP-1", [reseal(release, revision_id="2")])
        with pytest.raises(BindingMismatch, match="CONFIGURATION"):
            gateway.start_run(ctx, "EP-1", [release], req.model, {req.output_contract}, "different", resume=True)
        grant, _ = repo.current_run_authorization(ctx.run_id)
        if invalid == "revoked":
            repo.revoke_model_run(ctx.run_id, grant)
        else:
            expires = repo.connection.execute("SELECT expires_at FROM run_authorizations").fetchone()[0]
            monkeypatch.setattr("pancreatic_agent.sequential.persistence.time.time", lambda: expires)
        for g in (gateway, reopened):
            with pytest.raises(BindingMismatch, match="MISSING_EXPIRED_OR_REVOKED"):
                asyncio.run(g.invoke(req, ctx))
        with pytest.raises(BindingMismatch, match="MISSING_EXPIRED_OR_REVOKED"):
            repo.verify_model_result(req, result, ctx)
        with pytest.raises(BindingMismatch, match="MISSING_EXPIRED_OR_REVOKED"):
            gateway.start_run(ctx, "EP-1", [release], req.model, {req.output_contract}, "test-config", resume=True)
        assert len(provider.calls) == 1
    finally:
        repo.close()
