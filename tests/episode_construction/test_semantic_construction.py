"""Regression controls for clinical review corrections and question binding."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from pancreatic_agent.episode_construction.construction_review import (
    check_candidates, discovery_events, evidence_index, organize_sources, review_construction,
    source_timeline,
)
from pancreatic_agent.episode_construction.runtime import canonical
from pancreatic_agent.episode_construction.live import construction_task_input
from scripts.cohort_construction.p2_checkpoint_harness.tokens import TokenMeter
from pancreatic_agent.episode_construction.visibility_live import Archive, VisibilitySourceTools

from test_evidence_visibility import clock, pool_of, record


def inputs():
    source = record("lab", "检验 · 合成", "已采样。", clock("SAMPLED", "2020-01-01T10:00:00"))
    tools = VisibilitySourceTools(pool_of(source), None)
    evidence = {"evidence_ref": "E01", "source_handle": "S1", "quote": source.text}
    task = {"input": {"clinical_events": [{"evidence": [evidence]}]}}
    item = {
        "decision_question": "检验已经证实合成结果，是否推进？",
        "decision_window_end": "2020-01-01T11:00:00",
        "time_basis": "采样记录为评估提供时间依据。",
        "time_support": ["S1"],
        "anchor_type": "PRECEDING_EVIDENCE",
        "phase": "PREOPERATIVE",
        "boundary_status": "DISTINCT",
        "distinctness_reason": "评估是否需要继续取得证据。",
        "trigger_refs": ["E01"],
        "reconstruction_refs": [],
        "uncertainties": [],
        "predecessor_cp": None,
        "relation_basis": "独立的初次判断。",
    }
    return task, tools, item


def scripted(*patches):
    requests = []
    responses = iter(patches)

    def act(payload):
        requests.append(json.loads(payload))
        return SimpleNamespace(ok=True, stop="FINAL", final={"items": next(responses)})

    return SimpleNamespace(act=act), requests


def patch(cp, **values):
    return {"checkpoint": cp, "disposition": "PASS", "review_reason": "有独立管理机会。", **values}


def test_ep12_construction_010_time_binding_keeps_report_body_out_and_flags_unknown_clock():
    _, tools, item = inputs()
    report = record("later", "影像 · 合成", "稍后形成的结果。",
                    clock("EXAMINED", "2020-01-01T10:30:00"), clock("REPORTED", "2020-01-02T11:00:00"))
    tools = VisibilitySourceTools(pool_of(tools.source("S1"), report), None)
    task = {"input": {"clinical_events": [{"evidence": [
        {"evidence_ref": "E01", "source_handle": "S1", "quote": "已采样。"},
    ]}]}}
    candidate = {**item, "time_support": ["S1", "S2"]}
    broken = {**candidate, "time_support": ["S404"]}
    repair = {"checkpoint": "CP02", "review_reason": "更正记录时钟来源。", "candidate": {"time_support": ["S2"]}}
    agent, requests = scripted([candidate, broken], [repair])
    artifacts = {}
    review_construction(agent, task, tools, artifacts.__setitem__, incremental_v6=True)
    assert [r["task"] for r in requests] == ["discover", "repair"]
    assert set(requests[1]["candidates"]) == {"CP02"}
    issues = requests[1]["candidates"]["CP02"]["issues"]
    assert issues["time_support_issues"] == [{"code": "SOURCE_UNAVAILABLE", "source_handle": "S404"}]
    for row in artifacts["cp-construction-validation"]["verified"]:
        assert [c["source_handle"] for c in row["resolved_citations"]] == ["S1"]
        assert [(c["source_handle"], c["role"]) for c in row["time_support_clock_bindings"]] == [("S2", "EXAMINED")]


@pytest.mark.parametrize(("case", "route", "cp", "witness", "repair_count"), [
    ("SCALE-01", "kimi-k3.1-pro/SCALE-01-bi3iuhxo", "CP02", ("S0036", "EXAMINED"), 0),
    ("SCALE-02", "kimi-k3.1-pro/SCALE-02-o_fm337h", "CP06", ("S0022", "DOCUMENTED_IN_BODY"), 0),
    ("SCALE-03", "z-ai_glm-5.3-capacity-retry/SCALE-03-ugcwro3g", "CP03", ("S0614", "REPORTED"), 3),
])
def test_ep12_construction_010_replays_frozen_agent_submissions(case, route, cp, witness, repair_count):
    root = Path(__file__).resolve().parents[2] / "private/v6-expanded-replay-20261211/construction" / case / route
    if not root.is_dir():
        pytest.skip("Frozen development artifacts are available only in the project workspace")
    archive = Archive(root)
    index = int(cp[2:]) - 1
    old, = [r for r in archive.read("cp-construction-validation")["review_required"] if r["item_index"] == index]
    assert "TIME_BASIS_SOURCE_CITATION_REQUIRED" in old["contract_issues"]
    rounds = {name: json.loads((root / f"{name}.json").read_bytes()) for name in (
        "cp-construction-initial",
        *(("cp-construction-discovery-repair-01",) if repair_count else ()),
    )}
    repairs = [json.loads(f.read_bytes()) for f in sorted(root.glob("cp-construction-review-*-result.json"))]
    responses = iter([*rounds.values(), *repairs])
    requests, artifacts = [], {}

    def act(payload):
        requests.append(json.loads(payload))
        return SimpleNamespace(**next(responses))

    review_construction(SimpleNamespace(act=act), archive.read("cp-construction-input")["input"],
                        VisibilitySourceTools(archive.pool, None), artifacts.__setitem__, incremental_v6=True)
    actual_repairs = [r for r in requests if r["task"] == "repair"]
    assert len(actual_repairs) == repair_count
    assert all(set(r["candidates"]) == {cp} for r in actual_repairs)
    new, = [r for r in artifacts["cp-construction-validation"]["verified"] if r["item_index"] == index]
    assert [(b["source_handle"], b["role"]) for b in new["time_support_clock_bindings"]] == [witness]
    if repair_count:
        assert actual_repairs[0]["candidates"][cp]["issues"]["time_support_issues"][0]["source_handle"] == "S0029"
        assert actual_repairs[1]["candidates"][cp]["issues"]["temporal_flags"][0]["source_handle"] == "S0668"
        assert artifacts["cp-construction-review-00-result"] == repairs[0]
    assert archive.candidate_statuses[cp] == "review_required"


def test_ep12_construction_002_recovers_note_only_submission_in_same_session():
    task, tools, item = inputs()
    requests = []
    responses = iter([
        {"note": "已发现候选。"},
        {"items": [item]},
        {"items": [patch("CP01", decision_question="是否需要补充证据？")]},
    ])

    def act(payload):
        requests.append(json.loads(payload))
        return SimpleNamespace(ok=True, stop="FINAL", final=next(responses))

    artifacts = {}
    result = review_construction(SimpleNamespace(act=act), task, tools, artifacts.__setitem__)
    assert [r["task"] for r in requests] == ["discover", "repair_discovery", "review"]
    assert requests[1]["issue"] == "CANDIDATE_LIST_REQUIRED"
    assert "input" not in requests[1]
    assert artifacts["cp-construction-initial"]["final"] == {"note": "已发现候选。"}
    assert artifacts["cp-construction-discovery-result"]["final"] == {"items": [item]}
    assert artifacts["cp-construction-validation"]["verified"][0]["decision_question"] == (
        result["items"][0]["decision_question"]
    )


def test_ep12_construction_002_accepts_reasoned_empty_candidate_list():
    task, tools, _ = inputs()
    requests = []
    responses = iter([{"items": [], "no_cp_reason": 1},
                      {"items": [], "no_cp_reason": "采样记录未形成独立管理机会。"}])

    def act(payload):
        requests.append(json.loads(payload))
        return SimpleNamespace(ok=True, stop="FINAL", final=next(responses))

    artifacts = {}
    result = review_construction(SimpleNamespace(act=act), task, tools, artifacts.__setitem__)
    assert len(requests) == 2 and requests[1]["issue"] == "NO_CP_REASON_REQUIRED"
    assert result == {"items": [], "no_cp_reason": "采样记录未形成独立管理机会。"}
    assert artifacts["cp-construction-validation"] == {
        "verified": [], "review_required": [], "rejected": [],
    }


def test_ep12_profile_008_organizes_retrievable_construction_context_and_preserves_validation_evidence():
    source = record(
        "source-1", "临床文书 · 合成", "原始合成记录。",
        clock("SAMPLED", "2020-01-01T10:00:00"),
        clock("REPORTED", "2020-01-01T10:30:00"),
    )
    tools = VisibilitySourceTools(pool_of(source), None)
    full_event = {
        "candidate_handle": "E0001",
        "discovery_statement": {"statement": "记录了合成的临床管理问题。"},
        "source_metadata": [{
            "source_handle": "S1", "clinical_source_type": "临床文书 · 合成",
            "document_clock_hints": [{"label": "报告时间", "value": "2020-01-01T10:30:00", "role": "REPORTED"}],
            "clock_meaning": "UNVERIFIED_DOCUMENT_CLOCKS_NOT_CLINICAL_AVAILABILITY",
        }],
        "evidence": [{"evidence_ref": "E01", "source_handle": "S1",
                      "quote": source.text, "occurrence": 1}],
    }

    organized, = organize_sources([full_event], tools)
    proposition, = organized["propositions"]
    assert organized["document_type"] == "临床文书 · 合成"
    assert organized["index_time_role"] == "SAMPLED"
    assert len(organized["recorded_clocks"]) == 2
    assert proposition == full_event
    compact, = organize_sources([full_event], tools, compact=True)
    compact_proposition, = compact["propositions"]
    assert compact["recorded_clocks"] == organized["recorded_clocks"]
    assert compact["clock_meaning"] == "UNVERIFIED_DOCUMENT_CLOCKS_NOT_CLINICAL_AVAILABILITY"
    assert "source_metadata" not in compact_proposition
    assert compact_proposition["evidence"] == [{
        "evidence_ref": "E01", "source_handle": "S1", "occurrence": 1,
    }]

    full_task, validation_tools, item = inputs()
    original_event, = full_task["input"]["clinical_events"]
    model_task = {"input": {"clinical_events": [{
        "candidate_handle": "E0001",
        "discovery_statement": {"statement": "合成提取描述。"},
        "evidence": [{"evidence_ref": "E01", "source_handle": "S1", "occurrence": 1}],
    }]}}
    artifacts = {}
    result = review_construction(
        SimpleNamespace(act=lambda _: pytest.fail("No model repair is needed")),
        model_task, validation_tools, artifacts.__setitem__, historical=[item], incremental_v6=True,
        validation_events=[original_event],
    )
    verified, = artifacts["cp-construction-validation"]["verified"]
    assert result["items"][0]["trigger_refs"] == ["E01"]
    assert verified["resolved_citations"][0]["quote"] == validation_tools.source("S1").text


def test_ep12_profile_008_compacts_oversized_construction_context_under_limit():
    sources = [
        record(
            f"source-{index}", "临床文书 · 合成", "原始合成记录。",
            clock("SAMPLED", "2020-01-01T10:00:00"),
            clock("REPORTED", "2020-01-01T10:30:00"),
        )
        for index in range(1, 475)
    ]
    tools = VisibilitySourceTools(pool_of(*sources), None)
    events = []
    for index in range(1, 512):
        source_index = min(index, len(sources))
        source_handle = f"S{source_index}"
        source = sources[source_index - 1]
        events.append({
            "candidate_handle": f"E{index:04d}",
            "discovery_statement": {"statement": "合成命题。" + "候选事实 " * 35},
            "source_metadata": [{
                "source_handle": source_handle,
                "clinical_source_type": source.clinical_source_type,
                "document_clock_hints": [
                    {"label": "采样时间", "value": "2020-01-01T10:00:00", "role": "SAMPLED"},
                    {"label": "报告时间", "value": "2020-01-01T10:30:00", "role": "REPORTED"},
                ],
                "clock_meaning": "UNVERIFIED_DOCUMENT_CLOCKS_NOT_CLINICAL_AVAILABILITY",
            }],
            "evidence": [{
                "evidence_ref": f"E{index:04d}-Q0001", "source_handle": source_handle,
                "quote": ("合成原文证据。" + "原文内容 " * 65), "occurrence": 1,
            }],
        })

    meter = TokenMeter()
    limit = 349_896
    full_input = {
        "stage": "cp-construction-experiment",
        "input": {"sources": organize_sources(events, tools)},
    }
    assert meter.measure_text(canonical(full_input)) > limit
    compact_input, compact_mode = construction_task_input(events, tools, limit)
    assert compact_mode == "COMPACT_COMPLETE_SOURCE_CLOCKS"
    assert meter.measure_text(canonical(compact_input)) < limit
    compact_events = discovery_events(compact_input)
    assert len(compact_events) == len(events)
    assert sum(len(group["propositions"]) for group in compact_input["input"]["sources"]) == len(events)
    assert all("quote" not in evidence for event in compact_events for evidence in event["evidence"])
    assert all("recorded_clocks" in group for group in compact_input["input"]["sources"])
    assert all(group["clock_meaning"] == "UNVERIFIED_DOCUMENT_CLOCKS_NOT_CLINICAL_AVAILABILITY"
               for group in compact_input["input"]["sources"])


def test_ep12_profile_008_uses_full_v6_input_when_it_fits():
    source = record("source-1", "临床文书 · 合成", "原始合成记录。",
                    clock("SAMPLED", "2020-01-01T10:00:00"),
                    clock("REPORTED", "2020-01-01T10:30:00"))
    tools = VisibilitySourceTools(pool_of(source), None)
    event = {
        "candidate_handle": "E0001",
        "discovery_statement": {"statement": "合成管理问题。"},
        "source_metadata": [{
            "source_handle": "S1", "clinical_source_type": source.clinical_source_type,
            "clock_meaning": "UNVERIFIED_DOCUMENT_CLOCKS_NOT_CLINICAL_AVAILABILITY",
        }],
        "evidence": [{"evidence_ref": "E01", "source_handle": "S1",
                      "quote": "原始合成记录。", "occurrence": 1}],
    }
    task_input, representation = construction_task_input([event], tools, 349_896)
    proposition = task_input["input"]["sources"][0]["propositions"][0]
    assert representation == "FULL_V6_SOURCE_PROPOSITIONS"
    assert proposition == event
    assert len(task_input["input"]["sources"][0]["recorded_clocks"]) == 2


def test_ep12_v6_discovery_keeps_prior_note_and_requires_source_basis_for_empty_submission():
    task, tools, _ = inputs()
    requests = []
    note = "最先讨论取证，随后已经评估推进方向。"
    finals = iter([
        {"note": note, "items": []},
        {"items": [], "no_cp_reason": "没有病例资料。"},
        {"items": [], "no_cp_reason": "同一患者的 S1 只记录采样，未显示独立管理问题。"},
    ])

    def act(payload):
        requests.append(json.loads(payload))
        return SimpleNamespace(ok=True, stop="FINAL", final=next(finals))

    artifacts = {}
    result = review_construction(SimpleNamespace(act=act), task, tools, artifacts.__setitem__,
                                 incremental_v6=True)
    assert result["no_cp_reason"].startswith("同一患者的 S1")
    assert requests[0]["task"] == "discover" and "final.items" in requests[0]["submission"]
    assert requests[1]["prior_discovery_note"] == requests[2]["prior_discovery_note"] == note
    assert requests[2]["issue"] == "NO_CP_REASON_MISSING_SOURCE_BASIS"


def test_review_requires_submitted_question_and_repeats_original_issue():
    task, tools, item = inputs()
    question = "现有资料是否支持推进评估？"
    other_question = "目前需要补充哪些资料？"
    agent, requests = scripted(
        [patch("CP01", review_reason="题干已改写。"), patch("CP02", decision_question=other_question)],
        [patch("CP01", decision_question=question)],
    )
    artifacts = {}
    result = review_construction(agent, task, tools, artifacts.__setitem__, historical=[item, item],
                                 original_issues={"CP01": "从题干移除检查结果。"})
    assert list(requests[1]["candidates"]) == ["CP01"]
    repaired = requests[1]["candidates"]["CP01"]
    assert repaired["original_review_issue"] == "从题干移除检查结果。"
    assert repaired["prior_patch_issues"] == ["REVIEWED_DECISION_QUESTION_REQUIRED"]
    assert [row["decision_question"] for row in result["items"]] == [question, other_question]
    assert len(artifacts["cp-construction-validation"]["verified"]) == 2
    assert all("new_citations" not in row for row in result["items"])


def test_unsubmitted_question_and_invalid_citations_leave_independent_review_available():
    task, tools, item = inputs()
    agent, _ = scripted([
        patch("CP01"),
        patch("CP02", decision_question="是否需要补充资料？", new_citations={}),
        patch("CP03", decision_question="是否需要继续评估？"),
    ])
    artifacts = {}
    review_construction(agent, task, tools, artifacts.__setitem__, historical=[item] * 3, max_repairs=0)
    validation = artifacts["cp-construction-validation"]
    assert validation["review_required"][0]["contract_issues"][-1] == "CONSTRUCTION_REVIEW_NOT_RETURNED"
    assert validation["review_required"][1]["reference_issues"] == ["INVALID_NEW_CITATIONS"]
    assert [row["item_index"] for row in validation["verified"]] == [2]


def test_ep12_construction_005_pinpoints_missing_review_reason_and_repairs_only_affected_item():
    task, tools, item = inputs()
    question = "此时如何评估切除路径？"
    incomplete = {"checkpoint": "CP01", "disposition": "PASS", "decision_question": question}
    agent, requests = scripted(
        [incomplete, patch("CP02", decision_question="目前需要补充哪些资料？")],
        [patch("CP01", decision_question=question)],
    )
    artifacts = {}
    result = review_construction(agent, task, tools, artifacts.__setitem__, historical=[item, item])
    assert list(requests[1]["candidates"]) == ["CP01"]
    assert requests[1]["candidates"]["CP01"]["prior_patch_issues"] == [
        {"code": "REVIEW_REASON_REQUIRED", "fields": ["review_reason"]},
    ]
    example, = requests[1]["submission"]["example"]["final"]["items"]
    assert set(example) == {"checkpoint", "disposition", "decision_question", "review_reason"}
    assert artifacts["cp-construction-review-00-result"]["final"]["items"][0] == incomplete
    assert result["items"][0]["decision_question"] == question
    assert [row["item_index"] for row in artifacts["cp-construction-validation"]["verified"]] == [0, 1]


def test_ep12_construction_003_optional_citations_preserve_bound_citations_on_null_patch():
    task, tools, item = inputs()
    existing = {"source_handle": "S1", "quote": "已采样。", "role": "reconstruction"}
    rows = [{**item, "new_citations": [existing]}, {**item, "new_citations": None}, item]
    question = "是否需要补充证据？"
    agent, requests = scripted([
        patch("CP01", decision_question=question, new_citations=None),
        patch("CP02", decision_question=question, new_citations=None),
        patch("CP03", decision_question=question, new_citations=[]),
    ])
    artifacts = {}
    result = review_construction(agent, task, tools, artifacts.__setitem__, historical=rows)
    assert len(requests) == 1
    verified = artifacts["cp-construction-validation"]["verified"]
    assert [row["item_index"] for row in verified] == [0, 1, 2]
    assert verified[0]["resolved_citations"][-1] == {**existing, "source_span": [0, len(existing["quote"])]}
    assert result["items"][0]["new_citations"] == [existing]
    assert result["items"][2]["new_citations"] == []
    assert artifacts["cp-construction-review-00-result"]["final"]["items"][0]["new_citations"] is None


def test_ep12_v6_first_pass_releases_verified_opportunities_without_review():
    task, tools, item = inputs()
    first = {key: value for key, value in item.items()
             if key not in {"predecessor_cp", "relation_basis"}}
    second = {**first, "phase": "INTRAOPERATIVE", "new_citations": []}
    context = {**first, "phase": "POSTOPERATIVE"}
    agent, requests = scripted([first, second, context])
    artifacts = {}

    result = review_construction(agent, task, tools, artifacts.__setitem__, incremental_v6=True)

    assert [request["task"] for request in requests] == ["discover"]
    assert result["items"] == [first, second, context]
    rows = artifacts["cp-construction-validation"]
    assert [row["phase"] for row in rows["verified"]] == ["PREOPERATIVE", "INTRAOPERATIVE"]
    assert rows["rejected"][0]["scope_exclusion"] == "POSTOPERATIVE_CONTEXT"
    assert not rows["review_required"]


def test_ep12_v6_repairs_only_a_missing_citation_role_and_keeps_sibling():
    task, tools, item = inputs()
    extra = {"source_handle": "S1", "quote": "不存在的引文。", "role": "trigger"}
    sibling = {**item, "new_citations": [extra, None]}
    needs_repair = {**item, "trigger_refs": [], "reconstruction_refs": ["E01"], "new_citations": [extra]}
    correction = {"checkpoint": "CP02", "review_reason": "更正引用位置。",
                  "new_citations": [{**extra, "quote": "已采样。"}]}
    agent, requests = scripted([sibling, needs_repair], [correction])
    artifacts = {}

    result = review_construction(agent, task, tools, artifacts.__setitem__, incremental_v6=True)

    assert [r["task"] for r in requests] == ["discover", "repair"]
    assert list(requests[1]["candidates"]) == ["CP02"]
    issues = requests[1]["candidates"]["CP02"]["issues"]
    assert "UNBOUND_CITATION_ROLE:trigger" in issues["reference_issues"]
    verified = artifacts["cp-construction-validation"]["verified"]
    assert len(verified) == 2
    assert len(verified[0]["optional_citation_issues"]) == 2
    assert len(verified[0]["resolved_citations"]) == 1
    assert result["items"][0] == sibling
    assert result["items"][1]["decision_question"] == needs_repair["decision_question"]
    assert {row["role"] for row in verified[1]["resolved_citations"]} == {"trigger", "reconstruction"}


def test_ep12_v6_repair_uses_clinical_phase_and_rejects_explicit_null_citations():
    task, tools, item = inputs()
    item.pop("phase")
    first = {**item, "clinical_phase": "PREOPERATIVE", "new_citations": None}
    correction = {"checkpoint": "CP01", "clinical_phase": "INTRAOPERATIVE",
                  "new_citations": [], "review_reason": "核对手术记录及引文。"}
    agent, requests = scripted([first], [correction])
    artifacts = {}

    review_construction(agent, task, tools, artifacts.__setitem__, incremental_v6=True)

    request = requests[1]["candidates"]["CP01"]
    assert request["candidate"]["clinical_phase"] == "PREOPERATIVE"
    assert "phase" not in request["candidate"]
    assert request["issues"] == {"reference_issues": ["INVALID_NEW_CITATIONS"]}
    verified, = artifacts["cp-construction-validation"]["verified"]
    assert (verified["phase"], verified["new_citations"]) == ("INTRAOPERATIVE", [])


def test_ep12_v6_binds_distinct_intervals_and_retains_supported_overlapping_order():
    task, tools, item = inputs()
    references = evidence_index(discovery_events(task))
    roots = {key: value for key, value in item.items() if key not in {"predecessor_cp", "relation_basis"}}
    later = {**roots, "decision_window_start": "2020-01-01T11:30", "decision_window_end": "2020-01-01T12:00"}

    first, second = check_candidates([roots, later], references, tools, incremental_v6=True)
    assert first["accepted_predecessor"] is None
    assert second["accepted_predecessor"] == "CP01"
    assert second["predecessor_source"] == "RUNTIME_NONOVERLAPPING_BOUNDARIES"

    reversed_first = {**roots, "predecessor_cp": "CP02", "relation_basis": "合成顺序。"}
    assert check_candidates([reversed_first, later], references, tools, incremental_v6=True)[0][
        "relation_issues"
    ] == ["CP_ORDER_UNRESOLVED"]
    overlap = {**later, "decision_window_start": "2020-01-01T10:59", "predecessor_cp": "CP01",
               "relation_basis": "取样评估后再结合阶段结果。"}
    first, second = check_candidates([roots, overlap], references, tools, incremental_v6=True)
    assert first["validation_status"] == second["validation_status"] == "VERIFIED"
    assert second["accepted_predecessor"] == "CP01"
    assert second["predecessor_source"] == "AGENT_CLINICAL_RELATION"


def test_track_a_construction_reports_bindable_overlap_with_citation_issues():
    task, tools, item = inputs()
    missing_relation = {key: value for key, value in item.items() if key not in {"predecessor_cp", "relation_basis"}}
    draft = {**missing_relation, "new_citations": [{"source_handle": "S1", "quote": "无法绑定。", "role": "reconstruction"}]}
    corrected = {"checkpoint": "CP01", "review_reason": "核对两项管理判断。",
                 "candidate": {"new_citations": [], "predecessor_cp": None,
                               "relation_basis": "E01 支持独立机会。"}}
    agent, requests = scripted([draft, item], [corrected])
    artifacts = {}
    review_construction(agent, task, tools, artifacts.__setitem__, max_repairs=0,
                        incremental_v6=True, conservative_time=True)
    feedback = requests[1]["candidates"]["CP01"]["issues"]
    assert set(feedback) == {"reference_issues", "relation_issues"}
    assert requests[1]["submission"]["adjacent_relationships"]["compare"] == {"CP01": ["CP02"]}
    assert len(artifacts["cp-construction-validation"]["verified"]) == 2


@pytest.mark.parametrize("outcome", ["grounded", "uncited", "nonoverlapping"])
def test_track_a_construction_reopens_only_newly_bindable_relations(outcome):
    task, tools, item = inputs()
    without_proof = {key: value for key, value in item.items() if key not in {"predecessor_cp", "relation_basis"}}
    without_proof["trigger_refs"] = ["UNKNOWN_REFERENCE"]
    second = {**without_proof, "decision_window_start": "2020-01-01T11:00:00",
              "decision_window_end": "2020-01-01T12:00:00", "anchor_type": "RELATIVE_INTERVAL"}
    if outcome == "nonoverlapping":
        second["decision_window_start"] = "2020-01-01T11:30:00"
    siblings = [without_proof, second, {**item, "phase": "INTRAOPERATIVE"}]
    patches = [
        {"checkpoint": label, "review_reason": "已定位原文。", "candidate": {"trigger_refs": ["E01"]}}
        for label in ("CP01", "CP02")
    ]
    late = [
        {"checkpoint": "CP01", "review_reason": "核对与相邻判断的关系。",
         "candidate": {"predecessor_cp": None, "relation_basis": "E01 支持初次评估。"}},
        {"checkpoint": "CP02", "review_reason": "核对与相邻判断的关系。",
         "candidate": {"predecessor_cp": "CP01", "relation_basis": (
             "E01 支持后续评估。" if outcome == "grounded" else "两次时间接近。"
         ), "decision_window_start": "2020-01-01T11:30:00"}},
    ]
    agent, requests = scripted(siblings, patches, late)
    artifacts = {}
    result = review_construction(agent, task, tools, artifacts.__setitem__, max_repairs=0,
                                 incremental_v6=True, conservative_time=True)
    rounds = artifacts["cp-construction-review-rounds"]
    assert all(set(value["issues"]) == {"reference_issues"} for value in requests[1]["candidates"].values())
    assert result["items"][2] == siblings[2]
    validation = artifacts["cp-construction-validation"]
    if outcome == "nonoverlapping":
        assert len(rounds) == 1 and not validation["review_required"]
        return
    assert len(rounds) == 2 and rounds[1]["targets"] == ["CP01", "CP02"]
    assert all(set(value["issues"]) == {"relation_issues"} for value in requests[2]["candidates"].values())
    assert result["items"][1]["decision_window_start"] == second["decision_window_start"]
    errors = [error["code"] for error in rounds[1]["errors"]]
    assert "RELATION_REPAIR_FIELD_OUT_OF_SCOPE" in errors
    if outcome == "grounded":
        assert "RELATION_EVIDENCE_NOT_BOUND" not in errors
        assert not validation["review_required"]
        assert validation["verified"][1]["accepted_predecessor"] == "CP01"
    else:
        assert "RELATION_EVIDENCE_NOT_BOUND" in errors
        assert [row["item_index"] for row in validation["review_required"]] == [1]


def test_ep12_v6_requires_same_exam_support_from_after_acquisition():
    image = record("exam", "检查 · 合成", "本次检查所见。", clock("EXAMINED", "2020-01-01T09:00:00"),
                   clock("REPORTED", "2020-01-01T13:00:00"), clock("VERIFIED", "2020-01-01T14:00:00"))
    earlier = record("earlier", "文书 · 合成", "记录较早影像。", clock("CREATED", "2020-01-01T08:00:00"))
    preliminary = record("prelim", "文书 · 合成", "记录这次检查的初步结果。",
                         clock("CREATED", "2020-01-01T10:00:00"))
    _, _, item = inputs()
    tools = VisibilitySourceTools(pool_of(image, earlier, preliminary), None)
    refs = {key: {"source_handle": handle, "quote": source.text} for key, handle, source in (
        ("EXAM", "S1", image), ("EARLIER", "S2", earlier), ("PRELIM", "S3", preliminary),
    )}
    item.update(trigger_refs=["EXAM"], reconstruction_refs=["EARLIER", "PRELIM"])
    item["late_trigger_explanations"] = {"S1": {"reason": "主张原文佐证该次结果。", "support_source": "S2"}}
    earlier_checked, = check_candidates([item], refs, tools, incremental_v6=True)
    assert [flag["code"] for flag in earlier_checked["temporal_flags"]] == ["LATE_TRIGGER_SUPPORT_BEFORE_ACQUISITION"]
    item["late_trigger_explanations"]["S1"]["support_source"] = "S3"
    ready, = check_candidates([item], refs, tools, incremental_v6=True)
    assert ready["validation_status"] == "VERIFIED"


def test_ep12_construction_004_accepts_exact_feedback_echo_and_preserves_raw_response():
    task, tools, item = inputs()
    question = "此时应如何评估是否推进手术路径？"
    issue = "核对术前检查与临床计划的时序。"
    agent, requests = scripted(
        [patch("CP01", original_review_issue=issue)],
        [patch("CP01", decision_question=question, original_review_issue=issue,
               prior_patch_issues=["REVIEWED_DECISION_QUESTION_REQUIRED"])],
    )
    artifacts = {}
    result = review_construction(agent, task, tools, artifacts.__setitem__, historical=[item],
                                 original_issues={"CP01": issue})
    assert len(requests) == 2
    assert requests[1]["candidates"]["CP01"]["prior_patch_issues"] == [
        "REVIEWED_DECISION_QUESTION_REQUIRED",
    ]
    raw = artifacts["cp-construction-review-01-result"]["final"]["items"][0]
    assert raw["original_review_issue"] == issue
    assert raw["prior_patch_issues"] == ["REVIEWED_DECISION_QUESTION_REQUIRED"]
    assert result["items"] == [{**item, **{key: raw[key] for key in (
        "disposition", "review_reason", "decision_question",
    )}}]
    assert [row["item_index"] for row in artifacts["cp-construction-validation"]["verified"]] == [0]


def test_ep12_construction_004_reports_unknown_fields_and_candidate_identity_errors_separately():
    task, tools, item = inputs()
    question = "是否需要补充资料？"
    agent, requests = scripted([
        patch("CP01", decision_question=question, wrong_field="ignored?"),
        patch("CP02", decision_question=question),
        patch("CP02", decision_question=question),
        patch("CP03", decision_question=question, original_review_issue="改写了反馈。"),
        patch("CP04", decision_question=question),
        patch("CP05", decision_question=question),
    ], [
        patch(f"CP{index:02d}", decision_question=question) for index in (1, 2, 3)
    ])
    artifacts = {}
    review_construction(agent, task, tools, artifacts.__setitem__, historical=[item] * 4,
                        original_issues={"CP03": "核对本轮时点。"})
    repair = requests[1]["candidates"]
    assert list(repair) == ["CP01", "CP02", "CP03"]
    assert repair["CP01"]["prior_patch_issues"] == [
        {"code": "REVIEW_ITEM_UNEXPECTED_FIELDS", "fields": ["wrong_field"]},
    ]
    assert repair["CP02"]["prior_patch_issues"] == ["REVIEW_CHECKPOINT_DUPLICATE"]
    assert repair["CP03"]["prior_patch_issues"] == [
        {"code": "REVIEW_ITEM_UNEXPECTED_FIELDS", "fields": ["original_review_issue"]},
    ]
    rounds = artifacts["cp-construction-review-rounds"]
    assert {"checkpoint": "CP05", "code": "REVIEW_CHECKPOINT_OUT_OF_SCOPE"} in rounds[0]["errors"]
    assert [row["item_index"] for row in artifacts["cp-construction-validation"]["verified"]] == [
        0, 1, 2, 3,
    ]


def test_ep12_construction_001_focused_review_keeps_verified_sibling_and_its_citation():
    source = record("lab", "检验 · 合成", "已采样。", clock("SAMPLED", "2020-01-01T10:00:00"))
    other = record("note", "文书 · 合成", "已记录计划。", clock("CREATED", "2020-01-01T09:00:00"))
    tools = VisibilitySourceTools(pool_of(source, other), None)
    task, _, item = inputs()
    sibling_ref = {"evidence_ref": "E02", "source_handle": "S2", "quote": other.text}
    task["input"]["clinical_events"].append({"evidence": [sibling_ref]})
    sibling = {
        **item, "disposition": "PASS", "review_reason": "之前已审查。",
        "decision_question": "如何继续评估？", "time_support": ["S2"], "trigger_refs": ["E02"],
    }
    question = "是否需要继续取得资料？"
    agent, requests = scripted([patch("CP01", decision_question=question)])
    artifacts = {}
    result = review_construction(
        agent, task, tools, artifacts.__setitem__, historical=[item, sibling],
        review_targets=("CP01",), review_sources=("S1",),
    )
    assert list(requests[0]["candidates"]) == ["CP01"]
    assert list(requests[0]["candidate_evidence"]) == ["E01"]
    assert [row["source_handle"] for row in requests[0]["input"]["review_sources"]] == ["S1"]
    assert requests[0]["input"]["review_sources"][0]["text"] == source.text
    assert result["items"] == [{**item, "disposition": "PASS", "review_reason": "有独立管理机会。",
                                 "decision_question": question}, sibling]
    validation = artifacts["cp-construction-validation"]
    assert len(validation["verified"]) == 2
    assert validation["verified"][1]["resolved_citations"][0]["evidence_ref"] == "E02"
    assert not validation["review_required"]


def test_ep12_construction_011_normalizes_only_exact_existing_reference_objects():
    task, tools, item = inputs()
    evidence = task["input"]["clinical_events"][0]["evidence"][0]
    evidence["occurrence"] = 1
    item["trigger_refs"] = [{
        "evidence_ref": "E01",
        "occurrence": 1,
        "quote": evidence["quote"],
        "source_handle": "S1",
    }]
    references = evidence_index(discovery_events(task))

    normalized, = check_candidates([item], references, tools, incremental_v6=True)
    assert normalized["validation_status"] == "VERIFIED"
    assert normalized["trigger_refs"] == ["E01"]
    assert normalized["resolved_citations"][0]["evidence_ref"] == "E01"
    assert normalized["reference_normalizations"] == [{
        "field": "trigger_refs",
        "index": 0,
        "evidence_ref": "E01",
        "basis": "EXACT_MATCH_TO_REQUEST_EVIDENCE",
    }]

    agent, requests = scripted()
    artifacts = {}
    result = review_construction(
        agent, task, tools, artifacts.__setitem__, historical=[item], incremental_v6=True,
    )
    assert result["items"][0]["trigger_refs"] == ["E01"]
    assert requests == []

    item["trigger_refs"][0]["quote"] = "与来源证据不同的引文。"
    rejected, = check_candidates([item], references, tools, incremental_v6=True)
    assert rejected["validation_status"] == "REVIEW_REQUIRED"
    assert rejected["reference_normalizations"] == []
    assert rejected["trigger_refs"][0]["evidence_ref"] == "E01"
    assert any(issue.startswith("UNKNOWN_EVIDENCE_REF:") for issue in rejected["reference_issues"])


def test_ep12_construction_012_missing_repair_checkpoint_is_rejected_then_exact_patch_is_bound():
    task, tools, item = inputs()
    item["trigger_refs"] = [{
        "evidence_ref": "E01",
        "source_handle": "S1",
        "quote": "与来源证据不同的引文。",
    }]
    corrected = {"trigger_refs": ["E01"]}
    agent, requests = scripted(
        [item],
        [{"review_reason": "已更正引用字段。", "candidate": corrected}],
        [{"checkpoint": "CP01", "review_reason": "已更正引用字段。", "candidate": corrected}],
    )
    artifacts = {}

    result = review_construction(
        agent, task, tools, artifacts.__setitem__, incremental_v6=True,
    )

    assert len(requests) == 3
    assert requests[1]["submission"]["instruction"].startswith("这是局部修复回复")
    assert requests[2]["candidates"]["CP01"]["prior_patch_issues"] == [
        {"code": "REVIEW_CHECKPOINT_REQUIRED", "expected_checkpoint": "CP01"},
    ]
    assert {"checkpoint": None, "code": "REVIEW_CHECKPOINT_REQUIRED"} in artifacts[
        "cp-construction-review-rounds"
    ][0]["errors"]
    assert result["items"][0]["trigger_refs"] == ["E01"]


def test_ep12_construction_014_local_feedback_repairs_late_refs_and_exact_quote_in_same_run():
    timely = record(
        "timely", "临床文书 · 合成", "术前检查结果已于当日上午回报。",
        clock("REPORTED", "2020-01-01T10:30:00"),
    )
    later = record(
        "later", "检验 · 合成", "术后补录的化验结果。",
        clock("SAMPLED", "2020-01-02T08:00:00"),
        clock("REPORTED", "2020-01-02T08:30:00"),
    )
    tools = VisibilitySourceTools(pool_of(timely, later), None)
    task = {"input": {"clinical_events": [{"evidence": [
        {"evidence_ref": "E01", "source_handle": "S1", "quote": timely.text},
        {"evidence_ref": "E02", "source_handle": "S2", "quote": later.text},
    ]}]}}
    candidate = {
        "decision_question": "当前证据是否支持形成手术计划？",
        "decision_window_end": "2020-01-01T11:00:00",
        "time_basis": "同期查房时间。",
        "time_support": ["S1"],
        "anchor_type": "CONTEMPORANEOUS_DOCUMENT",
        "phase": "PREOPERATIVE",
        "boundary_status": "DISTINCT",
        "distinctness_reason": "同期查房记录了管理复评。",
        "trigger_refs": ["E01", "E02"],
        "reconstruction_refs": [],
        "new_citations": [{
            "role": "reconstruction", "source_handle": "S1",
            "quote": "同期记录中不存在的整段文字。", "occurrence": 1,
        }],
        "uncertainties": [],
    }
    first = [{
        "checkpoint": "CP01", "review_reason": "先完成原文核对。", "candidate": {},
    }]
    repaired = [{
        "checkpoint": "CP01", "review_reason": "移除晚于决策边界的引用及无法绑定的附加引文。",
        "candidate": {"trigger_refs": ["E01"], "new_citations": []},
    }]
    responses = iter([first, repaired])
    requests = []

    def act(payload):
        requests.append(json.loads(payload))
        return SimpleNamespace(ok=True, stop="FINAL", final={"items": next(responses)})

    artifacts = {}
    result = review_construction(
        SimpleNamespace(act=act), task, tools, artifacts.__setitem__,
        historical=[candidate], incremental_v6=True,
    )
    repair_feedback = requests[1]["submission"]
    assert repair_feedback["expected_checkpoint_labels"] == ["CP01"]
    assert "E02" in repair_feedback["trigger_timing"]["flagged_evidence_refs"]
    assert "不要仅补充另一条引文" in repair_feedback["trigger_timing"]["instruction"]
    assert "DEEP-B08 精确引文绑定失败" in repair_feedback["exact_quote_binding"]
    assert [row["decision_question"] for row in result["items"]] == [candidate["decision_question"]]
    assert len(artifacts["cp-construction-validation"]["verified"]) == 1
    assert artifacts["cp-construction-validation"]["review_required"] == []
    assert artifacts["cp-construction-validation"]["verified"][0]["validation_status"] == "VERIFIED"


@pytest.mark.parametrize("matches", [True, False])
def test_ess_repair_001_single_bound_construction_patch_can_omit_only_the_list(matches):
    task, tools, item = inputs()
    missing = {**item, "time_support": ["S999"]}
    singleton = {
        "checkpoint": "CP01" if matches else "CP02",
        "review_reason": "以已经绑定的来源时钟定位此机会。",
        "candidate": {"time_support": ["S1"]},
    }
    replies = iter([{"items": [missing]}, singleton])
    artifacts = {}

    def act(payload):
        return SimpleNamespace(ok=True, stop="FINAL", final=next(replies))

    output = review_construction(SimpleNamespace(act=act), task, tools, artifacts.__setitem__,
                                 incremental_v6=True, conservative_time=True, max_repairs=0)
    assert artifacts["cp-construction-review-00-result"]["final"] == singleton
    if matches:
        assert output["items"][0]["time_support"] == ["S1"]
        assert artifacts["cp-construction-validation"]["verified"][0]["item_index"] == 0
    else:
        assert output["items"][0]["time_support"] == ["S999"]
        assert artifacts["cp-construction-validation"]["review_required"][0]["item_index"] == 0
