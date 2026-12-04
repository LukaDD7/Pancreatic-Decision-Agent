"""Offline acceptance for the active Episode 1.2.1 agent interfaces."""

from copy import deepcopy
from dataclasses import asdict, replace
import hashlib
import json
import time
from pathlib import Path

import pytest

from pancreatic_agent.episode_construction import live
from pancreatic_agent.episode_construction.binding import SourceBinding
from pancreatic_agent.episode_construction.normalization import (
    ConstructionInputV12Finalization, FinalizationRegistry,
)
from pancreatic_agent.episode_construction.pipeline import run_construction
from pancreatic_agent.episode_construction.runtime import SourceRecord, canonical, digest
from pancreatic_agent.episode_construction.semantic import Citation, DiscoveryStatementV12
from pancreatic_agent.sequential.model_gateway import StaticProviderAdapter, UnifiedModelGateway
from pancreatic_agent.sequential.persistence import ArtifactRepository, RunRepository

from test_normalization_v12 import no_network, observation, recorded


ROOT = Path(__file__).resolve().parents[2]
QUOTE = "治疗后复评，暂缓切除。"
BODY = f"合成病例记录。{QUOTE}"
DISCOVERY = {"statement": "治疗后复评时，临床团队决定暂缓切除。",
             "event_kind": "ACTUAL_DECISION", "scope": "YES",
             "citations": [{"source_handle": "S0001", "quote": QUOTE}]}
SPLIT_CASES = {
    "DQ12": ("NAT 出现严重毒性后，治疗团队决定下一周期减量。", "MDT 明确终止根治意图。", "终止根治意图是独立管理决定。"),
    "DQ10": ("记录 NAT 后有明显毒性。", "MDT 决定暂缓切除，先处理毒性。", "暂缓切除是独立管理决定。"),
}


def delivery(tmp_path):
    rows = []
    for key, source_type, title in [
        ("a", "MDT会议纪要", None),
        ("b", "外科复评记录", "外科评估"),
        ("c", None, None),
        ("d", "患者姓名：林小测", "林小测 入院记录 13812345678"),
    ]:
        row = {"key": key, "version": "v1", "channel": "ORIGINAL", "text": BODY,
               "text_sha256": hashlib.sha256(BODY.encode()).hexdigest()}
        if source_type:
            row["type"] = source_type
        if title:
            row["title"] = title
        rows.append(row)
    path = tmp_path / "delivery/annex/SCALE-09/aliased_sources.json"
    path.parent.mkdir(parents=True)
    path.write_text(canonical({"patient_alias": "SCALE-09", "sources": rows}))
    raw = path.read_bytes()
    index = path.parents[2] / "packaging/delivery_file_index.json"
    index.parent.mkdir()
    index.write_text(canonical({"files": [
        {"file": "annex/SCALE-09/aliased_sources.json",
         "sha256": hashlib.sha256(raw).hexdigest(), "byte_size": len(raw)}
    ]}))
    return live.prepare_sources(path, tmp_path / "ingress", authorization_basis="SYNTHETIC")


def static_case(tmp_path, alias, sources, ingress, outcomes, **kwargs):
    repo = RunRepository(tmp_path / "runs.sqlite3", ArtifactRepository(tmp_path / "artifacts"))
    gateway = UnifiedModelGateway(StaticProviderAdapter(outcomes), repository=repo, max_attempts=1)
    args = dict(alias=alias, sources=sources, ingress=ingress, root=ROOT,
                out=tmp_path / "case", repository=repo, gateway=gateway, model="synthetic-offline",
                protocol="1.2", data_origin="SYNTHETIC")
    args.update(kwargs)
    return live.LiveCase(**args), args


def verify_metadata(tmp_path):
    alias, sources, ingress = delivery(tmp_path)
    case, _ = static_case(tmp_path, alias, sources, ingress, [observation([DISCOVERY])])
    try:
        batch = list(case.source_tools.batches())[0]
        result = case.task("discovery", "001", {"batch_number": 1, "total_batches": 1, "sources": batch})
        path, = (case.out / "requests").glob("*.request.json")
        request = json.loads(path.read_text())["request"]
        task = json.loads(request["messages"][-1]["content"])
        assert task["clinical_reference"] is None
        assert task["item_schema"] == DiscoveryStatementV12.model_json_schema()
        assert [row["clinical_source_type"] for row in task["input"]["sources"][:3]] == [
            "MDT会议纪要", "外科复评记录", None,
        ]
        assert task["input"]["sources"][1]["source_title"] == "外科评估"
        request_json = canonical(request)
        assert all(value not in request_json for value in ("林小测", "13812345678", "ORIGINAL", "Delivered clinical source"))
        assert [row["source_handle"] for row in batch] == ["S0001", "S0002", "S0003", "S0004"]
        directory = case.source_tools.list_sources()["sources"]
        matches = case.source_tools.search(QUOTE)["matches"]
        for entry, page, hit in zip(directory, batch, matches):
            handle = entry["source_handle"]
            read = case.source_tools.read(handle)
            keys = ("clinical_source_type", "source_title", "document_clock_hints", "clock_meaning")
            assert all([surface.get(key) for key in keys] == [entry.get(key) for key in keys]
                       for surface in (page, read, hit))
            assert read["text"] == BODY
            bound = case.binding.bind(Citation(source_handle=case.source_tools.public[handle], quote=QUOTE))
            assert (bound.start, bound.end) == (BODY.index(QUOTE), len(BODY))
            assert bound.source_version == "v1"
        source = sources[0]
        alternate = source.model_copy(update={"clinical_source_type": "另一种类型"})
        binding = SourceBinding(alias, [alternate])
        assert binding.handle(source.source_id) == case.binding.handle(source.source_id)
        assert result[0]["event_kind"] == "ACTUAL_DECISION"
        case.record("discovery", result)
        assert case.result["discovery"][0]["semantic"]["statement"] == DISCOVERY["statement"]
        return request
    finally:
        case.harness.close()
        case.repository.close()


def test_ep12_f01_ingress_metadata_in_actual_gateway_and_tools(tmp_path):
    verify_metadata(tmp_path)
    legacy = SourceRecord.model_validate({
        "patient_id": "OLD", "source_id": "legacy", "source_version": "v1",
        "source_type": "ORIGINAL", "text": "Synthetic frozen body",
    })
    assert legacy.source_type == "ORIGINAL"
    assert legacy.model_metadata("S0001")["clinical_source_type"] is None
    assert "source_title" not in legacy.model_metadata("S0001")


def split_example(question):
    treatment, decision, rationale = SPLIT_CASES[question]
    source = SourceRecord(
        patient_id="SYNTHETIC-SPLIT", source_id="s1", source_version="v1",
        text=f"{treatment}\n{decision}", clinical_source_type="MDT会议纪要",
        authorized=True, authorization_basis="SYNTHETIC",
    )
    binding = SourceBinding("SYNTHETIC-SPLIT", [source])
    discovery = {"statement": treatment + decision, "event_kind": "ACTUAL_DECISION", "scope": "YES",
                 "citations": [{"source_handle": binding.handle("s1"), "quote": quote}
                               for quote in (treatment, decision)]}
    inp = ConstructionInputV12Finalization(
        patient_alias="SYNTHETIC-SPLIT", data_origin="SYNTHETIC", sources=[source],
        responses=[recorded("discovery", [discovery])],
    )
    preliminary = run_construction(inp)
    event, = preliminary["discovery"]
    model_event, = preliminary["model_inputs"]["domain-projection"]["events"]
    ref_by_quote = {row["quote"]: row["evidence_ref"] for row in model_event["evidence"]}
    assert model_event["source_metadata"][0]["clinical_source_type"] == "MDT会议纪要"
    treatment_role = "POTENTIAL_DECISION_OPPORTUNITY" if question == "DQ12" else "SUPPORTING_EVIDENCE_OR_EVENT"
    expected = {"candidate_handle": "E0001", "units": [
        {"primary_question_id": "DQ07", "candidate_role": treatment_role,
         "pathway_relevance": "NAT_OR_TREATMENT_CONTEXT", "evidence_refs": [ref_by_quote[treatment]]},
        {"primary_question_id": question, "candidate_role": "POTENTIAL_DECISION_OPPORTUNITY",
         "pathway_relevance": "DIRECT_CURATIVE_RESECTION_PATHWAY", "evidence_refs": [ref_by_quote[decision]],
         "brief_rationale": rationale},
    ]}
    runtime = {**expected, "candidate_handle": event["candidate_handle"]}
    inp = inp.model_copy(update={"responses": [*inp.responses, recorded("domain-projection", [runtime])]})
    result = run_construction(inp)
    return expected, result


@pytest.mark.parametrize("question", ["DQ12", "DQ10"])
def test_ep12_f03_each_split_unit_keeps_independent_evidence_and_scope(question):
    expected, result = split_example(question)
    candidates = {item["normalization"]["primary_question_id"]: item for item in result["opportunities"]}
    assert candidates["DQ07"]["research_scope"]["role"] == "CONTEXT_ONLY"
    assert candidates[question]["research_scope"]["role"] == "PRIMARY_DECISION_CANDIDATE"
    for unit, quote in zip(expected["units"], SPLIT_CASES[question][:2]):
        child = candidates[unit["primary_question_id"]]
        assert child["normalization"]["candidate_role"] == unit["candidate_role"]
        assert child["anchors"][0]["exact_quote"] == quote
        assert child["semantic_disposition"] == "UNRESOLVED"
        assert child["clinical_phase"] == "UNKNOWN"


def test_ep12_f04_scope_guard_and_same_question_units():
    registry = FinalizationRegistry()
    expected, result = split_example("DQ10")
    treatments, decision = expected["units"]
    assert registry.scope({**treatments, "candidate_role": "UNCERTAIN"})["role"] == "REVIEW_REQUIRED"
    assert registry.scope({**decision, "pathway_relevance": "NAT_OR_TREATMENT_CONTEXT"})["role"] == "REVIEW_REQUIRED"
    assert registry.scope({**decision, "candidate_role": "REPEATED_DOCUMENTATION"})["role"] == "CONTEXT_ONLY"
    # Re-normalize both independent citations to the same DQ.
    from pancreatic_agent.episode_construction.normalization import normalize_candidates
    from pancreatic_agent.episode_construction.runtime import BoundStatement
    event = BoundStatement.model_validate(result["discovery"][0])
    body = "\n".join(SPLIT_CASES["DQ10"][:2])
    source = SourceRecord(patient_id="SYNTHETIC-SPLIT", source_id="s1", source_version="v1",
                          text=body, authorized=True, authorization_basis="SYNTHETIC")
    row = deepcopy(expected)
    row["candidate_handle"] = event.candidate_handle
    row["units"][0]["primary_question_id"] = "DQ10"
    candidates, _ = normalize_candidates(
        [event], [row], SourceBinding("SYNTHETIC-SPLIT", [source]), registry, [],
    )
    assert len({candidate.candidate_handle for candidate in candidates}) == 2


def test_ep12_f05_completed_task_rejects_changed_skill_same_input_and_schema(tmp_path, monkeypatch):
    alias, sources, ingress = delivery(tmp_path)
    original, args = static_case(tmp_path, alias, sources, ingress, [observation([DISCOVERY])])
    payload = {"sources": list(original.source_tools.batches())[0]}
    assert original.task("discovery", "001", payload)
    task_file = original.out / "tasks/discovery-001.json"
    original_task = task_file.read_bytes()
    original.harness.close()

    base_load = live.StageSkills.load

    def revised_load(self, stage):
        body, receipt = base_load(self, stage)
        if stage == "discovery":
            body += "\nSynthetic changed instruction."
            receipt["prompt_sha256"] = hashlib.sha256(body.encode()).hexdigest()
            receipt["skill_sha256"] = receipt["prompt_sha256"]
        return body, receipt

    monkeypatch.setattr(live.StageSkills, "load", revised_load)
    revised = live.LiveCase(**args, resume=True)
    try:
        assert revised.schemas["discovery"] is original.schemas["discovery"]
        with pytest.raises(ValueError, match="COMPLETED_TASK_SKILL_CHANGED"):
            revised.task("discovery", "001", payload)
        assert task_file.read_bytes() == original_task
        assert live.usage_totals(revised.repository)["supplier_requests"] == 1
    finally:
        revised.harness.close()
        revised.repository.close()


def test_ep12_f06_real_pilot_requires_run_authorization(tmp_path):
    alias, sources, ingress = delivery(tmp_path)
    original, args = static_case(tmp_path, alias, sources, ingress, [])
    original.harness.close()
    args["data_origin"] = "HISTORICAL_REAL_CLINICAL"
    args["out"] = tmp_path / "real"
    try:
        with pytest.raises(ValueError, match="PILOT_RUN_AUTHORIZATION_REQUIRED"):
            live.LiveCase(**args)
        assert not args["out"].exists()
        grant = live.EpisodePilotAuthorization(
            "SYNTHETIC", time.time() + 600, original.repository.database,
            {alias: ingress["delivery_file_sha256"]},
        )
        with pytest.raises(ValueError, match="PILOT_AUTHORIZATION_OR_INGRESS_MISMATCH"):
            live.LiveCase(**args, pilot_authorization=grant)
        original.repository.ensure_run("episode11-20261204-SCALE-01", "SCALE-01", "D_evo", max_model_requests=40)
        different_budget = replace(live.DEFAULT_EPISODE_BUDGET, global_token_cap=2_000_000)
        with pytest.raises(ValueError, match="PILOT_AUTHORIZATION_OR_INGRESS_MISMATCH"):
            live.LiveCase(**args, pilot_authorization=grant, budget=different_budget)
        authorized = live.LiveCase(
            **args, budget=different_budget,
            pilot_authorization=replace(grant, budget_sha256=digest(asdict(different_budget))),
        )
        authorized.harness.close()
        assert live.usage_totals(original.repository)["supplier_requests"] == 0
    finally:
        original.repository.close()
