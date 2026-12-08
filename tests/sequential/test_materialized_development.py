"""Counterexamples at the materialized replay and downstream consumption boundaries."""

import gzip
import json
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from pancreatic_agent.contracts.pdac_v21.common import Usage
from pancreatic_agent.episode_construction.live import save_json, source_manifest
from pancreatic_agent.episode_construction.runtime import digest
from pancreatic_agent.episode_construction.visibility_live import main as visibility_main
from pancreatic_agent.episode_construction.binding import SourceBinding
from pancreatic_agent.sequential.cognitive_operations import (
    QUOTE_LAYOUT_POLICY, OperationError, apply_operations, read_revisions,
)
from pancreatic_agent.sequential.contracts import canonical_json
from pancreatic_agent.sequential.evidence_chronology import CHRONOLOGY_WIRE
from pancreatic_agent.sequential.model_gateway import ProviderObservation
from pancreatic_agent.sequential.operation_repair_input import QUOTE_REPAIR_WIRE, REFERENCE_REPAIR_WIRE
from pancreatic_agent.sequential.persistence import RunRepository
from pancreatic_agent.sequential.replay import object_ref
from scripts.cohort_construction.p2_checkpoint_harness import run_materialized_replay as live
from scripts.cohort_construction.p2_checkpoint_harness.materialized_replay import load_materialized
from scripts.cohort_construction.p2_checkpoint_harness.run_materialized_rsi import load_trace
from scripts.cohort_construction.p2_checkpoint_harness.run_materialized_transfer import inspect_arm
from scripts.cohort_construction.p2_checkpoint_review_app.study_projection import (
    _frame_context, material_projection, materialized_license, review_timeline,
)
from tests.episode_construction.test_evidence_visibility import PATIENT, clock, record
from tests.sequential.test_cognitive_operations import observation, op
from tests.sequential.test_historical_evidence import _decision
from tests.sequential.test_memory_decision import decision_candidate


WITHDRAWN = "SYNTH-WITHDRAWN-TEXT"
KEPT = "SYNTH-STILL-PERMITTED"


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def delivery(tmp_path, request):
    original = getattr(request, "param", WITHDRAWN)
    sources = [record(f"lab{index}", "检验 · 合成项目", f"[检验结果值]\n{text}",
                      clock("SAMPLED", "2020-01-01 07:00:00"), clock("REPORTED", "2020-01-01 10:01:00"))
               for index, text in enumerate((original, KEPT), 1)]
    archive = tmp_path / "archive"
    binding = SourceBinding(PATIENT, sources)
    task = {"input": {"clinical_events": []}}
    items = [{"decision_window_end": f"2020-01-0{day}"} for day in (2, 3, 4)]
    artifacts = {
        "ingress_receipt": {"patient_alias": PATIENT, "delivery_file_sha256": "test",
            "redaction_idempotence": "PASS", "deidentification": {"resources_imported": len(sources)},
            "new_body_manifest": source_manifest(sources)},
        "sources": [row.model_dump(mode="json") for row in sources],
        "run_config": {},
        "handle_bindings": {binding.handle(row.source_id): f"S{index:04d}" for index, row in enumerate(sources, 1)},
        "cp-construction-input": {"input": task},
        "cp-construction-experiment": {"construction_version": "V6", "normalization_used": False, "ok": True,
            "input_sha256": digest(task), "final": {"items": items}},
        "cp-construction-validation": {"verified": [{"item_index": index} for index in range(len(items))],
            "review_required": [], "rejected": []},
    }
    for name, body in artifacts.items():
        save_json(archive / f"{name}.json", body)
    scope = tmp_path / "scope.json"
    save_json(scope, {"observation_id": "synthetic", "start": "2020-01-01", "end": "2020-01-05"})
    root = tmp_path / "delivery"
    assert visibility_main(["--archive", str(archive), "--output", str(root), "--observation-scope", str(scope)]) == 0
    return next(root.glob("*/memory/CP01.json")).parents[1]


def test_pdac_l23_024_compacted_source_preserves_sealed_materialization(delivery):
    baseline = load_materialized(delivery)
    source_path = Path(_read(delivery / "run-manifest.json")["archive"]) / "sources.json"
    original = source_path.read_bytes()
    compressed = source_path.with_suffix(".json.gz")
    compressed.write_bytes(gzip.compress(original))
    source_path.unlink()

    replay = load_materialized(delivery)
    assert replay.receipt == baseline.receipt
    assert replay.schedule == baseline.schedule
    assert review_timeline(replay) == review_timeline(baseline)
    assert not source_path.exists()

    compressed.write_bytes(gzip.compress(original + b" "))
    with pytest.raises(ValueError, match="VISIBILITY_ARCHIVE_BINDING_MISMATCH"):
        load_materialized(delivery)

    compressed.write_bytes(gzip.compress(original))
    source_path.write_bytes(original + b" ")
    with pytest.raises(ValueError, match="VISIBILITY_ARCHIVE_BINDING_MISMATCH"):
        load_materialized(delivery)


def test_pdac_l23_009_integrity_failure_disables_only_dependent_navigation(delivery):
    baseline = load_materialized(delivery)
    a, b, c = [baseline.labels[f"CP0{number}"] for number in (1, 2, 3)]
    assert [(cp, parent) for cp, parent, _ in baseline.schedule.steps] == [(a, None), (b, a), (c, b)]
    (delivery / "memory/CP02.json").write_text("{}")
    repaired = load_materialized(delivery)
    assert list(repaired.receipt["packets"]) == ["CP01", "CP03"]
    assert repaired.receipt["excluded"]["CP02"].startswith("PACKET_INTEGRITY_FAILED")
    assert [(cp, parent) for cp, parent, _ in repaired.schedule.steps] == [(a, None), (c, None)]
    assert [(row["checkpoint"], row["state_parent"], row["predecessors"])
            for row in review_timeline(repaired)["checkpoints"]] == [(a, None, []), (c, None, [a])]


class OfflineActor:
    offline_fixture = True

    def __init__(self):
        self.requests = []

    async def send_once(self, request):
        body = json.loads(request.messages[1].content)
        self.requests.append((request.output_contract, body))
        if request.output_contract == CHRONOLOGY_WIRE:
            if body["previous_memory"] is None:
                evidence = {row["exact_quote"].strip(): row for row in body["permitted_citations"]}
                output = {"operations": [observation(evidence[WITHDRAWN], "new_dropped"),
                    observation(evidence[KEPT], "new_retained"),
                    op("ADD", "B", "new_dependent_belief", {"dimension": "BIOLOGY", "belief_type": "DIAGNOSTIC_CERTAINTY",
                        "status": "INDETERMINATE", "state_value": WITHDRAWN, "support_evidence_ids": ["new_dropped"],
                        "reason": "Synthetic example."}),
                    op("ADD", "U", "new_dependent_issue", {"question": WITHDRAWN, "next_key_step": "synthetic step",
                        "existence": "PRESENT", "status": "UNRESOLVED", "blocking": "UNCERTAIN",
                        "support_evidence_ids": ["new_dropped"], "potentially_decisive_evidence": None})]}
            else:
                output = {"operations": []}
        elif "permitted_citations" in body:
            output = {"decision": _decision(), "local_evidence": [], "local_uncertainties": []}
            output["decision"]["supporting_evidence_refs"] = [body["permitted_citations"][0]["citation_id"]]
        else:
            output = _decision()
        return ProviderObservation(status="SUCCESS", raw_content=canonical_json(output),
            usage=Usage(status="REPORTED", prompt_tokens=10, completion_tokens=20, total_tokens=30))


class MistypedPremiseActor(OfflineActor):
    async def send_once(self, request):
        body = json.loads(request.messages[1].content)
        if request.output_contract == REFERENCE_REPAIR_WIRE:
            self.requests.append((request.output_contract, body))
            assert "permitted_context" not in body and "permitted_citations" not in body
            assert body["required_premise"] == "E"
            if "previous_repair_rejection" not in body:
                assert body["submitted_premises"] == {"new_dropped": "E", "new_dependent_belief": "B"}
                selected = ["new_dropped", "new_dependent_belief"]  # Reproduce the actor echo.
            else:
                assert body["previous_repair_rejection"] == {
                    "attempt": 1, "code": "UNKNOWN_OR_WITHHELD_EVIDENCE_REFERENCE"}
                selected = ["new_dropped"]
            return ProviderObservation(status="SUCCESS", raw_content=canonical_json({
                "set": {"changes.support_evidence_ids": selected}, "reconfirmed": []}),
                usage=Usage(status="REPORTED", prompt_tokens=10, completion_tokens=20, total_tokens=30))
        observation_result = await super().send_once(request)
        if request.output_contract == CHRONOLOGY_WIRE and body["previous_memory"] is None:
            proposal = json.loads(observation_result.raw_content)
            proposal["operations"][3]["changes"]["support_evidence_ids"].append("new_dependent_belief")
            return ProviderObservation(status="SUCCESS", raw_content=canonical_json(proposal), usage=observation_result.usage)
        return observation_result


class IncompleteQuoteRepairActor(OfflineActor):
    async def send_once(self, request):
        body = json.loads(request.messages[1].content)
        if request.output_contract == QUOTE_REPAIR_WIRE:
            self.requests.append((request.output_contract, body))
            dependents = [row['operation_index'] for row in body['dependents']]
            assert dependents == [2, 3]
            assert len(body['permitted_citations']) == 1
            feedback = body.get('previous_repair_rejection')
            if feedback is not None:
                assert feedback == {'attempt': 1, 'code': 'FIELD_REPAIR_OUTSIDE_SCOPE'}
            return ProviderObservation(status='SUCCESS', raw_content=canonical_json({
                'set': {'changes.exact_quote': WITHDRAWN}, 'reconfirmed': dependents if feedback else [],
            }), usage=Usage(status='REPORTED', prompt_tokens=10, completion_tokens=20, total_tokens=30))
        result = await super().send_once(request)
        if request.output_contract == CHRONOLOGY_WIRE and body['previous_memory'] is None:
            proposal = json.loads(result.raw_content)
            proposal['operations'][0]['changes']['exact_quote'] = 'SYNTH-NONVERBATIM'
            return ProviderObservation(status='SUCCESS', raw_content=canonical_json(proposal), usage=result.usage)
        return result



class MetadataActor(OfflineActor):
    def __init__(self, nested):
        super().__init__()
        self.nested = nested

    async def send_once(self, request):
        result = await super().send_once(request)
        if request.output_contract != CHRONOLOGY_WIRE or json.loads(request.messages[1].content)["previous_memory"]:
            return result
        proposal = json.loads(result.raw_content)
        evidence, _, _, uncertainty = proposal["operations"]
        evidence_container = evidence["changes"] if self.nested else evidence
        uncertainty_container = uncertainty["changes"] if self.nested else uncertainty
        evidence_container["event_assessment"] = {"relation": "UNKNOWN", "uncertainty": "EVENT_IDENTITY"}
        uncertainty_container["depends_on_belief_ids"] = ["new_dependent_belief"]
        return ProviderObservation(status="SUCCESS", raw_content=canonical_json(proposal), usage=result.usage)

def _model_fixture(tmp_path, monkeypatch, purpose, *, actor=None):
    split = tmp_path / "datasets.json"
    save_json(split, {"D_evo": [PATIENT] if purpose == "D_evo" else [],
                      "D_accept": [PATIENT] if purpose == "D_accept" else [], "D_locked": ["RESERVED"]})
    provider = actor or OfflineActor()
    monkeypatch.setattr(live, "private_destination", lambda path: path)
    model = SimpleNamespace(model="fixture", thinking=None, api_key="")
    monkeypatch.setattr(live, "provider_settings", lambda _: model)
    monkeypatch.setattr(live, "new_adapter", lambda _: provider)
    args = SimpleNamespace(model=model.model, limit=None, max_output_tokens=4096, max_calls=12, development_split=split)
    return args, provider


def _trace_args(visibility_run, source, checkpoints):
    return SimpleNamespace(visibility_run=visibility_run, replay=source, review=[], checkpoint=checkpoints, dispositions=None)


def test_pdac_l23_014_premise_repair_after_echo_dispatches_new_request_and_preserves_operations(
        delivery, tmp_path, monkeypatch):
    args, actor = _model_fixture(tmp_path, monkeypatch, "D_evo", actor=MistypedPremiseActor())
    args.limit = 1
    replay = load_materialized(delivery, code_commit=live.git(live.ROOT, "rev-parse", "HEAD"))
    output = tmp_path / "repair"
    live.run(replay, output, args)
    _, frames, _, _, audits = load_trace(_trace_args(delivery, output, []))
    first, = frames
    assert [contract for contract, _ in actor.requests].count(REFERENCE_REPAIR_WIRE) == 2
    repair_calls = [call for request, call in zip(first.requests, first.calls, strict=True)
                    if request.output_contract == REFERENCE_REPAIR_WIRE]
    assert len({call.invocation_id for call in repair_calls}) == 2
    assert all(call.provider_invocation_occurred and not call.cache_hit for call in repair_calls)
    execution = first.operation_execution
    corrected = execution["field_repair"]["effective_proposal"]["operations"]
    assert corrected[:3] == execution["proposal"]["operations"][:3]
    assert corrected[3]["changes"]["support_evidence_ids"] == ["new_dropped"]
    assert first.plan.memory_ref == object_ref(first.memory)
    assert len(audits) == 1 and audits[0]["status"] == "PASS"


def test_pdac_l23_020_quote_retry_reconfirms_dependents_without_replacing_proposal(delivery, tmp_path, monkeypatch):
    args, actor = _model_fixture(tmp_path, monkeypatch, 'D_evo', actor=IncompleteQuoteRepairActor())
    args.limit = 1
    replay = load_materialized(delivery, code_commit=live.git(live.ROOT, 'rev-parse', 'HEAD'))
    output = tmp_path / 'quote-retry'
    live.run(replay, output, args)
    _, (frame,), _, _, (audit,) = load_trace(_trace_args(delivery, output, []))
    contracts = [contract for contract, _ in actor.requests]
    assert contracts.count(CHRONOLOGY_WIRE) == 1
    assert contracts.count(QUOTE_REPAIR_WIRE) == 2
    execution = frame.operation_execution
    assert [row['code'] for row in execution['operation_attempts']] == ['QUOTE_NOT_VERBATIM', 'FIELD_REPAIR_OUTSIDE_SCOPE']
    original = execution['proposal']['operations']
    corrected = execution['field_repair']['effective_proposal']['operations']
    assert corrected[1:] == original[1:]
    assert corrected[0]['changes'] == {**original[0]['changes'], 'exact_quote': WITHDRAWN}
    assert frame.plan.memory_ref == object_ref(frame.memory)
    assert audit['status'] == 'PASS'



@pytest.mark.parametrize("nested", [False, True])
def test_pdac_l23_016_metadata_binding_preserves_raw_operations_and_sealed_replay(
        delivery, tmp_path, monkeypatch, nested):
    args, actor = _model_fixture(tmp_path, monkeypatch, "D_evo", actor=MetadataActor(nested))
    args.limit = 2
    replay = load_materialized(delivery, code_commit=live.git(live.ROOT, "rev-parse", "HEAD"))
    output = tmp_path / "metadata"
    live.run(replay, output, args)
    _, frames, archive, _, audits = load_trace(_trace_args(delivery, output, []))
    first, next_cp = frames
    execution = first.operation_execution
    operations = execution["proposal"]["operations"]
    assert nested == ("event_assessment" in operations[0]["changes"])
    assert nested == ("depends_on_belief_ids" in operations[3]["changes"])
    assert bool(execution.get("binding_moves")) == nested
    assert bool(execution["evidence_chronology"].get("binding_moves")) == nested
    assert not execution["operation_attempts"]
    assert [contract for contract, _ in actor.requests].count(CHRONOLOGY_WIRE) == 2
    revisions = read_revisions(first.memory, archive.read)
    uncertainty = revisions[first.memory.uncertainties[0].uncertainty_id]
    assert uncertainty.belief_dependency_refs == (revisions[first.memory.beliefs[0].belief_id].ref(),)
    assert next_cp.replay.previous_memory_ref == object_ref(first.memory)
    assert all(row["status"] == "PASS" for row in audits)


def test_pdac_l23_016_duplicate_metadata_is_ambiguous():
    from pancreatic_agent.sequential.cognitive_operations import bind_operation_metadata
    from pancreatic_agent.sequential.evidence_chronology import separate_assessments

    event = {"relation": "UNKNOWN", "uncertainty": "EVENT_IDENTITY"}
    observation = {"operation": "ADD", "component": "E", "changes": {"event_assessment": event},
                   "event_assessment": event}
    with pytest.raises(OperationError, match="DUPLICATE_EVENT_ASSESSMENT_BINDING"):
        separate_assessments({"operations": [observation]})
    belief = {"operation": "REASSESS", "component": "B", "changes": {"depends_on_belief_ids": []},
              "depends_on_belief_ids": ["new_other"]}
    with pytest.raises(OperationError, match="DUPLICATE_BELIEF_DEPENDENCY_BINDING"):
        bind_operation_metadata({"operations": [belief]}, ("depends_on_belief_ids",))

def _remove_passage(run, label):
    """Synthetic counterfactual: one previously permitted passage becomes absent from the packet."""
    mp = run / "memory" / f"{label}.json"
    sp = run / "research" / label / "evidence-state.json"
    ep = run / "research/episode.json"
    material, state, episode = map(_read, (mp, sp, ep))
    removed, = [row for row in material["evidence"] if any(WITHDRAWN in e["text"] for e in row["excerpts"])]
    material["evidence"].remove(removed)
    del state["memory_projection"]["provenance"][removed["version"]]
    digest_value = digest(material)
    state["memory_content_sha256"] = digest_value
    episode["checkpoints"][label]["memory_content_sha256"] = digest_value
    for path, value in zip((mp, sp, ep), (material, state, episode), strict=True):
        save_json(path, value)


def test_pdac_l23_010_withdrawal_survives_replay_and_doctor_projection(delivery, tmp_path, monkeypatch):
    _remove_passage(delivery, "CP02")
    checkpoints = ["CP01", "CP02"]
    replay = load_materialized(delivery, requested=checkpoints, code_commit=live.git(live.ROOT, "rev-parse", "HEAD"))
    args, actor = _model_fixture(tmp_path, monkeypatch, "D_evo")
    output = tmp_path / "run"
    receipt = live.run(replay, output, args)
    assert receipt["status"] == "COMPLETED"
    loaded, (first, second), artifacts, _, audits = load_trace(_trace_args(delivery, output, checkpoints))
    assert all(row["status"] == "PASS" for row in audits)
    assert object_ref(first.memory) == second.replay.previous_memory_ref
    assert len(first.memory.beliefs) == len(first.memory.uncertainties) == 1
    assert all(row.update_type == "NOT_REASSESSED" for row in second.memory.update_log)
    (_, memory), (_, decision) = actor.requests[-2:]
    assert WITHDRAWN not in canonical_json(memory) and WITHDRAWN not in canonical_json(decision)
    assert "permitted_citations" not in decision and KEPT in canonical_json(decision)
    cp = second.release.checkpoint_ref.artifact_id
    doctor = materialized_license(loaded, cp)
    visible, _, _ = _frame_context(loaded, second, artifacts)
    assert visible == {row.model_evidence_id for row in second.memory.evidence if row.exact_quote == KEPT}
    assert len(visible) == 1 and WITHDRAWN not in canonical_json(doctor)


def test_pdac_l23_022_material_audit_compares_selected_sources_with_current_excerpts(delivery):
    _remove_passage(delivery, "CP02")
    replay = load_materialized(delivery)
    before, after = (replay.labels[label] for label in ("CP01", "CP02"))
    license = materialized_license(replay, before)
    withdrawn = next(row for row in license["evidence"] if WITHDRAWN in row["text"])
    retained, = materialized_license(replay, after)["evidence"]
    withdrawn_source = "original-" + withdrawn["source"].removeprefix("文书 ")
    retained_source = "original-" + retained["source"].removeprefix("文书 ")

    result = material_projection(replay, "material", (
        (before, withdrawn_source), (after, withdrawn_source),
        (after, retained_source), (after, withdrawn["id"]),
    ))
    earlier, omitted, kept, earlier_excerpt = (row for row in result["targets"] if row["kind"] == "evidence")
    assert earlier["after_evidence"] == [withdrawn["id"]]
    assert omitted["evidence"] == [withdrawn_source] and omitted["after_evidence"] == []
    assert kept["evidence"] == [retained_source] and kept["after_evidence"] == [retained["id"]]
    assert set(earlier_excerpt["evidence"]) == {withdrawn["id"], withdrawn_source}
    assert earlier_excerpt["after_evidence"] == []


class CurrentQuestionActor(OfflineActor):
    async def send_once(self, request):
        result = await super().send_once(request)
        body = json.loads(request.messages[1].content)
        prior = body.get("previous_memory")
        current = body.get("current_memory")
        if prior:
            assert "Identify open questions that could change the current next key step" in request.messages[0].content
            assert prior["uncertainties"][0]["visibility"] == "WITHHELD"
            evidence, = prior["evidence"]
            output = {"operations": [op("ADD", "U", "new_current_issue", {
                "question": "当前许可的合成资料是否需要补充评估？",
                "next_key_step": "合成管理评估",
                "existence": "PRESENT",
                "status": "UNRESOLVED",
                "blocking": "YES",
                "evidence_availability": "MISSING",
                "support_evidence_ids": [evidence["model_evidence_id"]],
                "potentially_decisive_evidence": "合成补充评估",
            })]}
        elif current and current["uncertainties"][0]["blocking"] == "YES":
            evidence, = current["evidence"]
            issue, = current["uncertainties"]
            output = decision_candidate()
            output["unresolved_issue_refs"] = [issue["uncertainty_id"]]
            output["supporting_evidence_refs"] = [evidence["model_evidence_id"]]
            for action in output["actions"]:
                action["uncertainty_refs"] = [issue["uncertainty_id"]]
                if action["evidence_refs"]:
                    action["evidence_refs"] = [evidence["model_evidence_id"]]
            commitment, = output["commitments"]
            commitment.update(commitment_id="CM-1", depends_on_evidence_ids=output["supporting_evidence_refs"],
                depends_on_uncertainty_ids=output["unresolved_issue_refs"], meaning={
                    "intent": "REASSESS_MANAGEMENT", "if_satisfied": "ADVANCE_PLAN",
                    "if_not_satisfied": "REDIRECT_PLAN", "if_undetermined": "DEFER_AND_REASSESS",
                })
            commitment["predicates"][0]["subject"] = evidence["model_evidence_id"]
        else:
            return result
        assert WITHDRAWN not in canonical_json(body)
        return ProviderObservation(status="SUCCESS", raw_content=canonical_json(output), usage=result.usage)


def test_pdac_l23_021_current_question_handoff_after_prior_source_withdrawal(delivery, tmp_path, monkeypatch):
    _remove_passage(delivery, "CP02")
    checkpoints = ["CP01", "CP02"]
    replay = load_materialized(delivery, requested=checkpoints, code_commit=live.git(live.ROOT, "rev-parse", "HEAD"))
    args, actor = _model_fixture(tmp_path, monkeypatch, "D_evo", actor=CurrentQuestionActor())
    output = tmp_path / "run"
    receipt = live.run(replay, output, args)
    assert receipt["status"] == "COMPLETED"
    _, (first, second), _, _, _ = load_trace(_trace_args(delivery, output, checkpoints))
    original, = first.memory.uncertainties
    assert original in second.memory.uncertainties
    assert any(row.current_object_id == original.uncertainty_id and row.update_type == "NOT_REASSESSED"
               for row in second.memory.update_log)
    assert second.plan.mode == "HOLD_FOR_EVIDENCE"
    active_issue, = second.plan.unresolved_issue_refs
    assert active_issue != original.uncertainty_id
    _, decision = actor.requests[-1]
    assert [row["uncertainty_id"] for row in decision["current_memory"]["uncertainties"]] == [active_issue]
    assert set(decision) == {"task", "action_space", "current_memory", "condition_commitments",
                             "occupied_commitment_ids"}


class WithheldRefreshActor(OfflineActor):
    def __init__(self, scoped=False):
        super().__init__()
        self.scoped = scoped

    async def send_once(self, request):
        body = json.loads(request.messages[1].content)
        reply = await super().send_once(request)
        if request.output_contract != CHRONOLOGY_WIRE:
            return reply
        proposal = json.loads(reply.raw_content)
        memory = body["previous_memory"]
        if memory is None:
            changes = proposal["operations"][2]["changes"]
            changes.update(assessment_time=WITHDRAWN, treatment_context=WITHDRAWN)
            if self.scoped:
                changes["clinical_scope"] = WITHDRAWN
        else:
            assert WITHDRAWN not in canonical_json(body)
            evidence, = memory["evidence"]
            assert evidence["exact_quote"] == KEPT
            assessment = {
                "state_value": "新评估", "status": "INDETERMINATE",
                "support_evidence_ids": [evidence["model_evidence_id"]], "conflict_evidence_ids": [],
            }
            if self.scoped:
                assert not memory["beliefs"]
                result = op("ADD", "B", "new_scope", {
                    **assessment, "dimension": "BIOLOGY", "belief_type": "DIAGNOSTIC_CERTAINTY", "clinical_scope": KEPT,
                })
            else:
                previous, = memory["beliefs"]
                assert previous["visibility"] == "WITHHELD"
                assert previous["scope_status"] == "UNSCOPED"
                result = op("REASSESS", "B", previous["belief_id"], assessment)
                result["expected_revision"] = previous["revision"]
            result.update(depends_on_belief_ids=[], reason="依据当前许可记录。")
            proposal["operations"] = [result]
        return ProviderObservation(status="SUCCESS", raw_content=canonical_json(proposal), usage=reply.usage)


def test_pdac_l23_015_withheld_belief_refresh_uses_new_fields_and_basis(delivery, tmp_path, monkeypatch):
    _remove_passage(delivery, "CP02")
    checkpoints = ["CP01", "CP02"]
    replay = load_materialized(delivery, requested=checkpoints, code_commit=live.git(live.ROOT, "rev-parse", "HEAD"))
    args, _ = _model_fixture(tmp_path, monkeypatch, "D_evo", actor=WithheldRefreshActor())
    output = tmp_path / "refresh"
    assert live.run(replay, output, args)["status"] == "COMPLETED"
    _, (first, second), artifacts, _, audits = load_trace(_trace_args(delivery, output, checkpoints))
    assert all(row["status"] == "PASS" for row in audits)
    old, = first.memory.beliefs
    refreshed, = second.memory.beliefs
    assert old.belief_id == refreshed.belief_id
    assert old.assessment_time == old.treatment_context == WITHDRAWN
    assert refreshed.assessment_time is None and refreshed.treatment_context is None
    assert refreshed.reason == "依据当前许可记录。"
    decision = json.loads(second.requests[-1].messages[1].content)
    assert WITHDRAWN not in canonical_json(decision)
    assert decision["current_memory"]["beliefs"][0]["state_value"] == "新评估"

    previous = read_revisions(first.memory, artifacts.read)
    retained, = refreshed.support_evidence_ids
    withdrawn, = [key for key in previous if previous[key].component == "E" and key != retained]
    from pancreatic_agent.sequential.cognitive_operations import SourcePermissions

    scope = SourcePermissions(second.release, replay.harness.get_snapshot(replay.labels["CP02"])["snapshot"],
                              replay.harness.evidence_ledger(PATIENT))
    refresh, = second.operation_execution["proposal"]["operations"]
    for counterexample, code in (
        ({**refresh, "expected_revision": "stale"}, "STALE_OBJECT_REVISION"),
        ({**refresh, "changes": {**refresh["changes"], "support_evidence_ids": [withdrawn]}},
         "UNKNOWN_OR_WITHHELD_EVIDENCE_REFERENCE"),
        ({**refresh, "changes": {**refresh["changes"], "support_evidence_ids": []}},
         "WITHHELD_BELIEF_REFRESH_REQUIRES_EVIDENCE"),
    ):
        with pytest.raises(OperationError, match=code):
            apply_operations(first.memory, previous, {"operations": [counterexample]}, scope=scope,
                             aliases={}, run_id=first.memory.run_id, policy=first.memory.memory_policy_version)


def test_pdac_l23_018_unavailable_scope_stays_withheld_while_distinct_assessment_is_applied(
        delivery, tmp_path, monkeypatch):
    _remove_passage(delivery, "CP02")
    checkpoints = ["CP01", "CP02"]
    replay = load_materialized(delivery, requested=checkpoints, code_commit=live.git(live.ROOT, "rev-parse", "HEAD"))
    args, _ = _model_fixture(tmp_path, monkeypatch, "D_evo", actor=WithheldRefreshActor(scoped=True))
    output = tmp_path / "scoped"
    assert live.run(replay, output, args)["status"] == "COMPLETED"
    _, (first, second), artifacts, _, audits = load_trace(_trace_args(delivery, output, checkpoints))
    old, = first.memory.beliefs
    requested = json.loads(second.requests[0].messages[1].content)
    assert old.belief_id not in canonical_json(requested)
    assert all(row["status"] == "PASS" for row in audits)
    assert len(second.memory.beliefs) == 2
    assert old in second.memory.beliefs
    assert read_revisions(first.memory, artifacts.read)[old.belief_id] == read_revisions(
        second.memory, artifacts.read)[old.belief_id]
    decision = json.loads(second.requests[-1].messages[1].content)
    assert [b["clinical_scope"] for b in decision["current_memory"]["beliefs"]] == [KEPT]
    assert WITHDRAWN not in canonical_json(decision)


def test_pdac_l23_011_d_accept_trace_is_doctor_readable_and_closed_to_learning(delivery, tmp_path, monkeypatch):
    checkpoints = ["CP01"]
    replay = load_materialized(delivery, requested=checkpoints, code_commit=live.git(live.ROOT, "rev-parse", "HEAD"))
    args, _ = _model_fixture(tmp_path, monkeypatch, "D_accept")
    output = tmp_path / "run"
    receipt = live.run(replay, output, args, purpose="D_accept")
    trace_args = _trace_args(delivery, output, checkpoints)
    with pytest.raises(ValueError, match="TRACE_DATASET_PURPOSE_NOT_PERMITTED"):
        load_trace(trace_args, live_use=True)
    case, (frame,), archive, _, _ = load_trace(trace_args, purposes=("D_evo", "D_accept"))
    license = materialized_license(case, frame.release.checkpoint_ref.artifact_id)
    assert license["checkpoint_label"] == "CP01"
    assert license["clinical_status"] == "DEVELOPMENT_PROVISIONAL"
    with closing(RunRepository(output / "runs.sqlite3", archive, read_only=True)) as repo:
        assert repo.run_purpose(receipt["run_id"]) == "D_accept"
        with pytest.raises(ValueError, match="DEVELOPMENT_PATIENT_OUTSIDE_DATASET_PURPOSE"):
            live.development_assignment(args.development_split, PATIENT, "D_evo")
    save_json(args.development_split, {"D_evo": [PATIENT], "D_accept": [PATIENT]})
    with pytest.raises(ValueError, match="DEVELOPMENT_DATASETS_MUST_BE_PATIENT_DISJOINT"):
        live.development_assignment(args.development_split, PATIENT, "D_evo")


def test_pdac_l23_019_transfer_audits_partial_episode_with_json_frontier(delivery, tmp_path, monkeypatch):
    (delivery / "memory/CP02.json").write_text("{}")
    replay = load_materialized(delivery, code_commit=live.git(live.ROOT, "rev-parse", "HEAD"))
    args, _ = _model_fixture(tmp_path, monkeypatch, "D_accept")
    output = tmp_path / "transfer-arm"
    receipt = live.run(replay, output, args, purpose="D_accept")
    assert receipt["status"] == "PARTIAL" and receipt["frontier"]
    targets = [cp for cp, _, _ in replay.schedule.steps]
    skill = SimpleNamespace(skill_id="test-candidate")
    inspected, frames = inspect_arm(output, replay, receipt, targets, skill)
    assert inspected["scheduled_complete"] and list(frames) == targets
    assert all(row["audit"]["status"] == "PASS" for row in inspected["checkpoints"].values())
    with pytest.raises(ValueError, match="SEALED_TRANSFER_ARM_MISMATCH"):
        inspect_arm(output, replay, {**receipt, "frontier": []}, targets, skill)


def test_pdac_l23_012_full_history_reads_back_exact_packet_and_plan(delivery, tmp_path, monkeypatch):
    checkpoints = ["CP01", "CP02"]
    replay = load_materialized(delivery, requested=checkpoints, code_commit=live.git(live.ROOT, "rev-parse", "HEAD"))
    args, actor = _model_fixture(tmp_path, monkeypatch, "D_evo")
    output = tmp_path / "full-history"
    receipt = live.run(replay, output, args, condition="FULL_HISTORY")
    assert receipt["status"] == "COMPLETED"
    assert len(actor.requests) == 2
    assert all(set(body) == {"task", "action_space", "permitted_citations"} for _, body in actor.requests)
    trace = _trace_args(delivery, output, checkpoints)
    with pytest.raises(ValueError, match="OPERATION_MEMORY_TRACE_REQUIRED"):
        load_trace(trace)
    _, frames, _, _, _ = load_trace(trace, allow_baselines=True)
    assert all(not frame.replay.previous_memory_ref and frame.plan.supporting_evidence_refs for frame in frames)
    edited = _read(output / "episode_receipt.json")
    edited["checkpoints"][0]["decision_completeness"] = "FAIL"
    save_json(output / "episode_receipt.json", edited)
    with pytest.raises(ValueError, match="SEALED_EPISODE_RECEIPT_MISMATCH"):
        load_trace(trace, allow_baselines=True)


LAYOUT = "合成检验一。\n合成检验二。"


class LayoutActor(OfflineActor):
    async def send_once(self, request):
        body = json.loads(request.messages[1].content)
        if request.output_contract != CHRONOLOGY_WIRE or body["previous_memory"] is not None:
            return await super().send_once(request)
        source = next(row for row in body["permitted_citations"] if LAYOUT in row["exact_quote"])
        output = {"operations": [observation({**source, "exact_quote": source["exact_quote"].replace("。\n", "。")}, "new_layout")]}
        return ProviderObservation(status="SUCCESS", raw_content=canonical_json(output),
            usage=Usage(status="REPORTED", prompt_tokens=10, completion_tokens=20, total_tokens=30))


@pytest.mark.parametrize("delivery", [LAYOUT], indirect=True)
def test_pdac_l23_013_full_passage_line_breaks_restored_and_audited(delivery, tmp_path, monkeypatch):
    checkpoints = ["CP01", "CP02"]
    replay = load_materialized(delivery, requested=checkpoints, code_commit=live.git(live.ROOT, "rev-parse", "HEAD"))
    args, _ = _model_fixture(tmp_path, monkeypatch, "D_evo", actor=LayoutActor())
    output = tmp_path / "format-replay"
    assert live.run(replay, output, args)["status"] == "COMPLETED"
    _, (first, second), artifacts, _, audits = load_trace(_trace_args(delivery, output, checkpoints))
    assert all(row["status"] == "PASS" for row in audits)
    assert LAYOUT in first.memory.evidence[0].exact_quote
    assert second.memory.evidence == first.memory.evidence
    assert first.operation_execution["changes"][0]["quote_layout_restored"]
    assert LAYOUT in json.loads(first.requests[-1].messages[1].content)["current_memory"]["evidence"][0]["exact_quote"]
    assert all("FIELD_REPAIR" not in request.output_contract for request in first.requests)

    alias = first.operation_execution["proposal"]["operations"][0]["changes"]["citation_id"]
    source = next(row for row in replay.harness.development_release(replay.labels["CP01"])[0].permitted_citations
                  if LAYOUT in row.exact_quote)
    from pancreatic_agent.sequential.cognitive_operations import SourcePermissions, source_segments

    scope = SourcePermissions(first.release, replay.harness.get_snapshot(replay.labels["CP01"])["snapshot"],
                              replay.harness.evidence_ledger(PATIENT))
    passage = next(item for item in source_segments([source]) if LAYOUT in item.exact_quote)
    options = dict(scope=scope, aliases={alias: passage}, run_id=first.memory.run_id,
                   policy=first.memory.memory_policy_version)
    raw = first.operation_execution["proposal"]
    with pytest.raises(OperationError, match="QUOTE_NOT_VERBATIM"):
        apply_operations(None, {}, raw, **options)
    for edit in ({"exact_quote": "一。合成检验二。"}, {"occurrence": 1},
                 {"exact_quote": "合成检验一。另一句。"}):
        raw_op = raw["operations"][0]
        candidate = {"operations": [{**raw_op, "changes": {**raw_op["changes"], **edit}}]}
        with pytest.raises(OperationError, match="QUOTE_NOT_VERBATIM"):
            apply_operations(None, {}, candidate, quote_layout_policy=QUOTE_LAYOUT_POLICY, **options)
