from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from pancreatic_agent.contracts.pdac_v21.common import ModelRequest, Usage
from pancreatic_agent.sequential.contracts import canonical_json
from pancreatic_agent.sequential.development import (
    DevelopmentReplayError,
    DevelopmentReplaySettings,
    DevelopmentTransitionRunner,
)
from pancreatic_agent.sequential.episode_harness import EpisodeHarness
from pancreatic_agent.sequential.model_gateway import ProviderObservation
from pancreatic_agent.sequential.persistence import ArtifactRepository, RunRepository
from pancreatic_agent.sequential.transitions import (
    TransitionDerivationError,
    derive_model_transition,
)
from scripts.cohort_construction.p2_checkpoint_harness.export_research_contract import (
    adapt_frozen_run,
)
from tests.sequential.test_memory_decision import decision_candidate
from tests.sequential.test_migration_export import POLICIES, two_checkpoint_case


def memory_candidate(citations: list[dict[str, Any]], *, later: bool) -> dict[str, Any]:
    retained = citations[0]
    evidence = [{
        "model_evidence_id": "ME-1",
        "permitted_citation_id": retained["citation_id"],
        "exact_quote": retained["exact_quote"],
        "reported_clinical_object": "虚构对象",
        "assertion_state": "POSITIVE",
        "availability_understanding": "AVAILABLE_NOW",
    }]
    if later:
        added = next(item for item in citations if item["citation_id"] != retained["citation_id"])
        evidence.append({
            "model_evidence_id": "ME-2",
            "permitted_citation_id": added["citation_id"],
            "exact_quote": added["exact_quote"],
            "reported_clinical_object": "虚构新证据",
            "assertion_state": "POSITIVE",
            "availability_understanding": "AVAILABLE_NOW",
        })
    beliefs = [{
        "belief_id": "B-" + dimension,
        "dimension": dimension,
        "dictionary_version": "DRAFT-1",
        "state_value": "NOT_ASSESSED",
        "status": "NOT_ASSESSED",
        "support_evidence_ids": ["ME-1"] if dimension == "ANATOMY" else [],
        "conflict_evidence_ids": [],
        "reason": None,
    } for dimension in ("ANATOMY", "BIOLOGY", "PATIENT_CONDITION")]
    uncertainties = [{
        "uncertainty_id": "U-1",
        "question": "虚构问题",
        "next_key_step": "虚构检查",
        "existence": "PRESENT",
        "status": "UNRESOLVED",
        "blocking": "YES",
        "support_evidence_ids": ["ME-1"],
        "potentially_decisive_evidence": "虚构结果",
    }]
    objects = [("E", item["model_evidence_id"]) for item in evidence]
    objects += [("B", item["belief_id"]) for item in beliefs]
    objects.append(("U", "U-1"))
    update_log = []
    for component, object_id in objects:
        is_added = not later or object_id == "ME-2"
        basis = [] if later and not is_added else [
            item["permitted_citation_id"] for item in evidence
            if item["model_evidence_id"] == object_id
        ]
        if component != "E" and is_added:
            basis = [retained["citation_id"]]
        update_log.append({
            "update_id": ("ADD-" if is_added else "KEEP-") + object_id,
            "component": component,
            "previous_object_id": None if is_added else object_id,
            "current_object_id": object_id,
            "update_type": "ADDED" if is_added else "KEPT",
            "basis_citation_ids": basis,
            "reason": "虚构模型明确输出",
        })
    return {
        "evidence": evidence,
        "beliefs": beliefs,
        "uncertainties": uncertainties,
        "update_log": update_log,
    }


class SyntheticTransitionProvider:
    offline_fixture = True

    def __init__(self, *, reported_usage: bool = False, invalid_initial_quote: bool = False,
                 mutate_quote_repair: bool = False, failed_quote_repairs: int = 0,
                 invalid_kept_for_modified: bool = False):
        self.requests: list[ModelRequest] = []
        self.reported_usage = reported_usage
        self.invalid_initial_quote = invalid_initial_quote
        self.invalid_quote_pending = invalid_initial_quote
        self.mutate_quote_repair = mutate_quote_repair
        self.failed_quote_repairs = failed_quote_repairs
        self.invalid_kept_for_modified = invalid_kept_for_modified

    async def send_once(self, request: ModelRequest) -> ProviderObservation:
        self.requests.append(request)
        visible = json.loads(request.messages[1].content)
        is_repair = request.output_contract == "PDAC21_MEMORY_QUOTE_REPAIR_V2"
        if is_repair:
            catalogs = {item["citation_id"]: item["lines"]
                        for item in visible["citation_line_catalog"]}
            body = {"quotes": [{
                "model_evidence_id": item["model_evidence_id"],
                "permitted_citation_id": item["permitted_citation_id"],
                "start_line": 1,
                "end_line": len(catalogs[item["permitted_citation_id"]]),
            } for item in visible["evidence_to_repair"]]}
            if self.failed_quote_repairs:
                body["quotes"][0]["end_line"] += 1
                self.failed_quote_repairs -= 1
            if self.mutate_quote_repair:
                body["quotes"][0]["reported_clinical_object"] = "REPAIR_MUTATION"
        elif request.output_contract == "PDAC21_MEMORY_CANDIDATE_V1":
            body = memory_candidate(
                visible["permitted_citations"], later=visible["previous_memory"] is not None)
            if self.invalid_quote_pending:
                body["evidence"][0]["exact_quote"] = "越权引文"
                self.invalid_quote_pending = False
            if self.invalid_kept_for_modified and visible["previous_memory"] is not None:
                body["evidence"][0]["reported_clinical_object"] = "虚构但已改变的对象"
        else:
            body = decision_candidate(
                "ADVANCE" if visible["previous_decision"] is not None else "HOLD_FOR_EVIDENCE")
            if visible["previous_decision"] is not None:
                body["commitments"] = []
        usage = Usage(
            status="REPORTED" if self.reported_usage else "UNKNOWN",
            prompt_tokens=10 if self.reported_usage else None,
            completion_tokens=20 if self.reported_usage else None,
            total_tokens=30 if self.reported_usage else None,
        )
        return ProviderObservation(
            status="SUCCESS", raw_content=canonical_json(body),
            provider_request_id="synthetic-request", usage=usage)


def settings() -> DevelopmentReplaySettings:
    return DevelopmentReplaySettings(
        run_id="RUN-DEV-SYNTH", patient_id="SYNTH-01", episode_id="EP-SYNTH-1",
        model="synthetic-model", system_version="SYS-DEV-1",
        memory_policy_version="MEMORY-DEV-1", code_commit="synthetic-worktree")


def repository(tmp_path: Path) -> RunRepository:
    return RunRepository(tmp_path / "runs.sqlite3", ArtifactRepository(tmp_path / "artifacts"))


def transition_id(harness: EpisodeHarness) -> str:
    return harness.get_transitions("EP-SYNTH-1")[0].transition_id


def test_targeted_quote_patch_preserves_unreturned_evidence_items():
    original = {
        "evidence": [
            {"model_evidence_id": "E1", "permitted_citation_id": "C1", "exact_quote": "bad"},
            {"model_evidence_id": "E2", "permitted_citation_id": "C2", "exact_quote": "unchanged"},
        ],
        "beliefs": [{"belief_id": "B1"}],
    }
    repaired = DevelopmentTransitionRunner._apply_quote_repair(original, {"quotes": [{
        "model_evidence_id": "E1", "permitted_citation_id": "C1", "start_line": 2, "end_line": 2,
    }]}, {"C1": "first\nfixed\nlast\n", "C2": "unchanged"})
    assert repaired["evidence"][0]["exact_quote"] == "fixed\n"
    assert repaired["evidence"][1] == original["evidence"][1]
    assert repaired["beliefs"] == original["beliefs"]
    assert original["evidence"][0]["exact_quote"] == "bad"


def test_complete_development_transition_preserves_memory_and_prepares_critic_without_review(tmp_path):
    harness = EpisodeHarness(adapt_frozen_run(two_checkpoint_case(), None, POLICIES))
    provider = SyntheticTransitionProvider()
    repo = repository(tmp_path)
    try:
        result = DevelopmentTransitionRunner(
            harness, settings(), repo, provider,
            clock=lambda: "2026-11-29T00:00:00Z").execute(transition_id(harness))
        assert len(provider.requests) == 4
        assert result.receipt["status"] == "COMPLETED"
        assert result.receipt["provider_invocation_count"] == 4
        assert result.receipt["usage"] == {
            "status": "UNKNOWN", "prompt_tokens": None,
            "completion_tokens": None, "total_tokens": None,
        }
        assert {item.update_type for item in result.before.memory.update_log} == {"ADDED"}
        assert {item.update_type for item in result.after.memory.update_log} == {"ADDED", "KEPT"}
        assert result.before.plan.mode == "HOLD_FOR_EVIDENCE"
        assert result.after.plan.mode == "ADVANCE"
        assert result.decision_transition.previous_mode == "HOLD_FOR_EVIDENCE"
        assert result.decision_transition.current_mode == "ADVANCE"
        assert result.cognitive_transition.perceived_evidence_changes
        with pytest.raises(TransitionDerivationError, match="INDEPENDENT_REVIEW_REQUIRED"):
            derive_model_transition(
                harness.get_transitions("EP-SYNTH-1")[0], result.before.memory, result.after.memory,
                producer=result.cognitive_transition.producer,
                created_at="2026-11-29T00:00:00Z")
        assert result.critic_input_preparation["common_content"]
        assert result.critic_input_preparation["f1_alignment_entries"] == []
        assert len(result.critic_input_preparation["f2_alignment_entries"]) >= 3
        assert all(
            left.startswith("BEFORE-") and right.startswith("AFTER-") and left != right
            for left, right in result.critic_input_preparation["f2_alignment_entries"]
        )
        assert result.critic_input_preparation["feedback_manifest_created"] is False
        assert result.critic_input_preparation["critic_model_called"] is False
        assert result.critic_input_preparation["clinical_evaluation_created"] is False
        assert result.receipt["independent_review_status"] == "NOT_REVIEWED"
        assert result.receipt["formal_analysis_eligibility"] == "REVIEW_REQUIRED"
        assert result.before.decision.completeness_receipt.status == "PASS"
        assert result.after.decision.completeness_receipt.status == "PASS"
        for request in provider.requests:
            visible = json.loads(request.messages[-1].content)
            assert visible["action_space"] == {"allowed_actions": ["SYNTHETIC_ASSESSMENT"]}
            assert visible["task"]["assessment_purpose"]
            if request.output_contract == "PDAC21_MEMORY_CANDIDATE_V1":
                contract = json.loads(request.messages[0].content.split("\n", 1)[1])
                update_properties = contract["memory_update_contract"]["properties"]
                assert {"component", "current_object_id", "update_type"} <= set(update_properties)
                assert not {"object_type", "object_id", "action"} & set(update_properties)
    finally:
        repo.close()


def test_invalid_quote_gets_one_audited_model_repair_without_changing_other_content(tmp_path):
    harness = EpisodeHarness(adapt_frozen_run(two_checkpoint_case(), None, POLICIES))
    provider = SyntheticTransitionProvider(invalid_initial_quote=True)
    repo = repository(tmp_path)
    try:
        result = DevelopmentTransitionRunner(
            harness, settings(), repo, provider,
            clock=lambda: "2026-11-29T00:00:00Z").execute(transition_id(harness))
        assert result.receipt["base_stage_call_count"] == 4
        assert result.receipt["local_quote_repair_call_count"] == 1
        assert result.receipt["logical_model_call_count"] == 5
        repair = next(request for request in provider.requests
                      if request.output_contract == "PDAC21_MEMORY_QUOTE_REPAIR_V2")
        repair_input = json.loads(repair.messages[-1].content)
        assert repair_input["local_validation_error"] == "EVIDENCE_QUOTE_DIFFERS_FROM_PERMITTED_CITATION"
        assert set(repair_input) == {
            "local_validation_error", "repair_attempt", "citation_line_catalog", "evidence_to_repair",
            "repair_task", "response_contract",
        }
        assert result.receipt["model_invocation_ids"] == [item.invocation_id for item in (
            *result.before.calls, *result.after.calls)]
        assert result.receipt["checkpoint_model_invocation_ids"]["before"] == [
            item.invocation_id for item in result.before.calls]
        reconstructed = json.loads(repo.artifacts.read(result.before.memory.raw_output_ref))
        assert reconstructed["evidence"][0]["exact_quote"] == (
            result.before.release.permitted_citations[0].exact_quote)
    finally:
        repo.close()


def test_invalid_quote_line_interval_is_rejected_after_one_bounded_repair(tmp_path):
    harness = EpisodeHarness(adapt_frozen_run(two_checkpoint_case(), None, POLICIES))
    provider = SyntheticTransitionProvider(invalid_initial_quote=True, failed_quote_repairs=1)
    repo = repository(tmp_path)
    try:
        with pytest.raises(DevelopmentReplayError, match="QUOTE_REPAIR_INVALID_LINE_INTERVAL"):
            DevelopmentTransitionRunner(
                harness, settings(), repo, provider,
                clock=lambda: "2026-11-29T00:00:00Z").execute(transition_id(harness))
        repairs = [request for request in provider.requests
                   if request.output_contract == "PDAC21_MEMORY_QUOTE_REPAIR_V2"]
        assert len(repairs) == 1
        receipt = repo.connection.execute(
            "SELECT COUNT(*) FROM artifact_index WHERE artifact_id LIKE 'DEVELOPMENT-RECEIPT-%'"
        ).fetchone()
        assert receipt[0] == 0
    finally:
        repo.close()


@pytest.mark.parametrize(("start_line", "end_line"), [(0, 1), (1, 3), (True, 1)])
def test_quote_repair_rejects_invalid_or_noninteger_line_intervals(start_line, end_line):
    original = {"evidence": [{
        "model_evidence_id": "E1", "permitted_citation_id": "C1", "exact_quote": "bad",
    }]}
    with pytest.raises(DevelopmentReplayError, match="QUOTE_REPAIR_INVALID_LINE_INTERVAL"):
        DevelopmentTransitionRunner._apply_quote_repair(original, {"quotes": [{
            "model_evidence_id": "E1", "permitted_citation_id": "C1",
            "start_line": start_line, "end_line": end_line,
        }]}, {"C1": "first\nsecond\n"})


def test_quote_repair_cannot_select_lines_from_another_citation():
    original = {"evidence": [{
        "model_evidence_id": "E1", "permitted_citation_id": "C1", "exact_quote": "bad",
    }]}
    with pytest.raises(DevelopmentReplayError, match="QUOTE_REPAIR_UNKNOWN_OR_DUPLICATE_BINDING"):
        DevelopmentTransitionRunner._apply_quote_repair(original, {"quotes": [{
            "model_evidence_id": "E1", "permitted_citation_id": "C2",
            "start_line": 1, "end_line": 1,
        }]}, {"C1": "first\n", "C2": "other\n"})


def test_quote_repair_cannot_add_clinical_or_memory_content(tmp_path):
    harness = EpisodeHarness(adapt_frozen_run(two_checkpoint_case(), None, POLICIES))
    provider = SyntheticTransitionProvider(invalid_initial_quote=True, mutate_quote_repair=True)
    repo = repository(tmp_path)
    try:
        with pytest.raises(DevelopmentReplayError, match="QUOTE_REPAIR_INVALID_ITEM_CONTRACT"):
            DevelopmentTransitionRunner(
                harness, settings(), repo, provider,
                clock=lambda: "2026-11-29T00:00:00Z").execute(transition_id(harness))
    finally:
        repo.close()


def test_program_corrects_only_deterministic_kept_modified_mismatch(tmp_path):
    harness = EpisodeHarness(adapt_frozen_run(two_checkpoint_case(), None, POLICIES))
    provider = SyntheticTransitionProvider(invalid_kept_for_modified=True)
    repo = repository(tmp_path)
    try:
        result = DevelopmentTransitionRunner(
            harness, settings(), repo, provider,
            clock=lambda: "2026-11-29T00:00:00Z").execute(transition_id(harness))
        assert result.receipt["local_programmatic_update_type_repair_count"] == 1
        assert result.receipt["local_programmatic_update_type_repairs"]["after"] == [{
            "component": "E", "previous_object_id": "ME-1", "current_object_id": "ME-1",
            "model_update_type": "KEPT", "program_update_type": "MODIFIED",
        }]
        update = next(item for item in result.after.memory.update_log
                      if item.component == "E" and item.current_object_id == "ME-1")
        assert update.update_type == "MODIFIED"
        evidence = next(item for item in result.after.memory.evidence
                        if item.model_evidence_id == "ME-1")
        assert evidence.reported_clinical_object == "虚构但已改变的对象"
        original_after = json.loads(provider.requests[2].messages[-1].content)
        assert original_after["previous_memory"] is not None
    finally:
        repo.close()


def test_reported_usage_is_summed_without_inventing_missing_values(tmp_path):
    harness = EpisodeHarness(adapt_frozen_run(two_checkpoint_case(), None, POLICIES))
    repo = repository(tmp_path)
    try:
        result = DevelopmentTransitionRunner(
            harness, settings(), repo, SyntheticTransitionProvider(reported_usage=True),
            clock=lambda: "2026-11-29T00:00:00Z").execute(transition_id(harness))
        assert result.receipt["usage"] == {
            "status": "REPORTED", "prompt_tokens": 40,
            "completion_tokens": 80, "total_tokens": 120,
        }
    finally:
        repo.close()


def test_failed_model_call_leaves_failed_ledger_and_no_completion_receipt(tmp_path):
    class FailedProvider:
        offline_fixture = True

        async def send_once(self, request: ModelRequest) -> ProviderObservation:
            return ProviderObservation(status="FAILED", error_code="SYNTHETIC_FAILURE")

    harness = EpisodeHarness(adapt_frozen_run(two_checkpoint_case(), None, POLICIES))
    repo = repository(tmp_path)
    try:
        with pytest.raises(DevelopmentReplayError, match="MODEL_CALL_NOT_SUCCESSFUL:FAILED"):
            DevelopmentTransitionRunner(
                harness, settings(), repo, FailedProvider(),
                clock=lambda: "2026-11-29T00:00:00Z").execute(transition_id(harness))
        invocation = repo.connection.execute(
            "SELECT status,http_attempt_count FROM model_invocations").fetchone()
        assert tuple(invocation) == ("FAILED", 1)
        receipt = repo.connection.execute(
            "SELECT COUNT(*) FROM artifact_index WHERE artifact_id LIKE 'DEVELOPMENT-RECEIPT-%'"
        ).fetchone()
        assert receipt[0] == 0
    finally:
        repo.close()


@pytest.mark.parametrize('change_clinical_object', [False, True])
def test_eh_t6_001_later_quote_repair_realigns_update_types_against_final_objects(
        tmp_path, change_clinical_object):
    class LaterQuoteProvider(SyntheticTransitionProvider):
        async def send_once(self, request):
            observed = await super().send_once(request)
            visible = json.loads(request.messages[-1].content)
            if (request.output_contract == 'PDAC21_MEMORY_CANDIDATE_V1'
                    and visible['previous_memory'] is not None):
                body = json.loads(observed.raw_content)
                body['evidence'][0]['exact_quote'] = '虚构但非原文的模型引文'
                if change_clinical_object:
                    body['evidence'][0]['reported_clinical_object'] = '虚构且实质改写的对象'
                return ProviderObservation(
                    status='SUCCESS', raw_content=canonical_json(body),
                    provider_request_id='synthetic-later-quote', usage=observed.usage)
            return observed

    harness = EpisodeHarness(adapt_frozen_run(two_checkpoint_case(), None, POLICIES))
    repo = repository(tmp_path)
    provider = LaterQuoteProvider()
    try:
        result = DevelopmentTransitionRunner(
            harness, settings(), repo, provider,
            clock=lambda: '2026-11-29T00:00:00Z').execute(transition_id(harness))
        expected_type = 'MODIFIED' if change_clinical_object else 'KEPT'
        assert len(provider.requests) == 5
        assert result.receipt['local_quote_repair_call_count'] == 1
        assert result.receipt['local_programmatic_update_type_repair_count'] == int(change_clinical_object)
        log = next(item for item in result.after.memory.update_log
                   if item.component == 'E' and item.current_object_id == 'ME-1')
        assert log.update_type == expected_type
        final = json.loads(repo.artifacts.read(result.after.memory.raw_output_ref))
        raw = json.loads(result.after.calls[0].raw_content)
        assert raw['evidence'][0]['exact_quote'] == '虚构但非原文的模型引文'
        assert final['evidence'][0]['exact_quote'] == result.before.memory.evidence[0].exact_quote
        assert final['evidence'][0]['reported_clinical_object'] == raw['evidence'][0]['reported_clinical_object']
        assert final['beliefs'] == raw['beliefs']
        assert final['uncertainties'] == raw['uncertainties']
        assert result.after.decision.completeness_receipt.status == 'PASS'
    finally:
        repo.close()
