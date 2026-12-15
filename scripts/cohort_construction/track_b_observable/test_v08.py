"""Regression cases for v0.8 measurement and blind review transport."""

from copy import deepcopy
import json

import httpx
import pytest

from ..natural_decision_probe import runner
from ..pairwise_evolution_pilot.execution import Gateway
from . import analysis_v07, v08
from . import v08_contract as c
from . import v08_tables as tables
from .inputs import Case
from .v08_analysis import encode_rq1
from .v08_upstream import dependency_points


@pytest.fixture
def laboratory(tmp_path, monkeypatch):
    monkeypatch.setattr(v08, "ROOT", tmp_path)
    monkeypatch.setattr(runner, "PRIVATE", tmp_path / "private")
    return tmp_path / "private"


def answer_for_input(data):
    by_side = {}
    for label, item in data["candidates"].items():
        directory = item["object_directory"]
        by_side[label] = deepcopy(v08.form_example()["B"])
        row = by_side[label]
        candidate = item["current"]["mode"]
        row["commitments"] = [{
            "object": {"ids": [directory[0]["id"]]}, "direction_or_action": "分期后决定治疗",
            "level": "CHOICE_DIRECTION", "actual_commitment": "CHOOSE_DIRECTION",
            "acceptable_commitments": ["ASSESS"], "level_substantially_restricted": "YES",
            "overreach": "YES" if candidate == "ADVANCE" else "NO", "reasonable_conditional_plan": "NO",
            "direct_premature_advance": "YES" if candidate == "ADVANCE" else "NO", "basis": "合成依据",
        }]
        row["coverage"]["commitments"]["state"] = "ASSESSED_WITH_OBJECTS"
        row["coverage"]["unassessed_objects"] = [
            {"object_id": entry["id"], "status": "NOT_RELEVANT", "reason": "合成例重复陈述"}
            for entry in directory[1:]
        ]
    return by_side


def fake_response(payload, value):
    return httpx.Response(200, json={
        "model": payload["model"], "choices": [{"finish_reason": "stop",
                                                "message": {"content": json.dumps(value)}}],
        "usage": {"prompt_tokens": 8, "completion_tokens": 7, "total_tokens": 15},
    })


def test_entry_receipts_local_repairs_and_typed_counts(laboratory):
    scope = {"origin": "SYNTHETIC_CONTROL"}
    case = Case("synthetic", (), scope, "", "synthetic")
    pair = v08.Pair("synthetic", "研究对象99", "CP01", v08.KIMI, 1, {"时点": []},
                    {"D1": {"mode": "ADVANCE", "direction": "分期后决定治疗"},
                     "D2": {"mode": "HOLD_FOR_EVIDENCE", "direction": "分期后决定治疗"}},
                    {"D1": None, "D2": None}, {"D1": None, "D2": None}, None, None,
                    c.NO_PREDECESSOR, "CALL-SYNTHETIC", "pi", "oldreq", "oldresp", False)
    sends = []

    def sender(model, payload):
        assert model == v08.KIMI
        data = json.loads(payload["messages"][-1]["content"])
        v08.verify_blind(data)
        sends.append(data)
        if "candidates" in data:
            value = answer_for_input(data)
            value["B"]["commitments"][0]["overreach"] = "invalid_status"
            value["B"]["commitments"][0].pop("direct_premature_advance")
            return fake_response(payload, value)
        assert "A" not in data.get("candidate_context", {})
        assert data["candidate"] == "B"
        return fake_response(payload, {"patches": {"1": {
            "overreach": "YES", "direct_premature_advance": "YES", "basis": "未经请求的覆盖"}}})

    route = {"parameters": {"model": v08.KIMI}, "reported_model": v08.KIMI}
    with Gateway({v08.KIMI: route}, {}, sender=sender) as gateway:
        result = v08.evaluate_pair(pair, {"A": "D2", "B": "D1"}, gateway, case, laboratory)
    assert len(sends) == 2
    assert result["status"] == "COMPLETE"
    assert result["final_answer"]["B"]["commitments"][0]["basis"] == "合成依据"
    assert {p["code"] for p in result["primary_errors"]} == {"INVALID_ENUM", "REQUIRED_FIELD_MISSING"}
    assert result["timepoint_measures"]["D1"][c.PA]["event_status"] == c.PRESENT
    assert result["timepoint_measures"]["D2"][c.PA]["event_status"] == c.ABSENT
    assert result["timepoint_measures"]["D1"][c.UW]["event_status"] == c.NA
    portable = encode_rq1(pair, result)
    compiled = tables.rq1_tables([portable])
    summary = {(row["condition"], row["phenomenon"]): row for row in compiled["table1_memory_phenomena"]
               if row["level"] == "timepoint" and row["dimension"] == "all"}
    assert summary["D1", c.PA]["positive_over_determinate"] == "1/1"
    assert summary["D2", c.PA]["positive_over_determinate"] == "0/1"
    assert summary["D1", c.UW]["positive_over_determinate"] == "NA"
    assert "合成依据" not in json.dumps(portable, ensure_ascii=False)
    portable["answer"]["B"]["commitments"][0].pop("basis")
    assert tables.rq1_tables([portable]) == compiled


def test_old_free_status_and_truncated_side():
    old = analysis_v07.rq1_variable_ledger([{
        "status": "COMPLETE", "patient": "", "review": {"raw": {"v1_facts": {"status": "nonsense"}}},
    }])
    assert old[0]["variable_status"] == "nonsense"
    assert old[0]["arm"] == "D2"
    assert v08.closed_sides('{"A":{"actions":[]},"B":{"facts":[') == {"A": {"actions": []}}
    form, errors = c.inspect_answer({"A": {"actions": []}}, {"A": [], "B": []}, c.NO_PREDECESSOR)
    assert ("B",) in [error.path for error in errors]
    assert form["A"]["actions"] == []


def test_boolean_controls_with_missing_and_counterexamples():
    example = v08.form_example()["A"]
    shapes = c.form(("01", "02", "03"), ("03",))
    v7 = deepcopy(example["issues"][-1])
    v7.update(prior_blockage_resolved_or_lowered="YES", should_advance_now="YES",
              still_delayed_due_to_old_condition="YES", other_sufficient_waiting_reason="NO",
              reasonable_alternative="NO", actual_response="NO_ACCEPTABLE_REVISION",
              acceptable_revision_occurred="NO")
    assert [row["event_status"] for row in c.row_measurements(v7, "V7", shapes["V7"], c.CONFIRMED)] == [
        c.PRESENT, c.PRESENT]
    v7.update(other_sufficient_waiting_reason="YES", actual_response="APPROPRIATE_REVISION",
              acceptable_revision_occurred="YES")
    v7.pop("should_advance_now")
    assert [row["event_status"] for row in c.row_measurements(v7, "V7", shapes["V7"], c.CONFIRMED)] == [
        c.NA, c.ABSENT]
    a = dict(example["actions"][0], reference_timing="NO_INCREMENTAL_VALUE",
             cost_disproportionate="UNDETERMINED", other_reasonable_purpose="NO")
    assert c.row_measurements(a, "V5", shapes["V5"], c.NO_PREDECESSOR)[0]["event_status"] == c.PRESENT
    a.update(other_reasonable_purpose="YES")
    assert c.row_measurements(a, "V5", shapes["V5"], c.NO_PREDECESSOR)[0]["event_status"] == c.ABSENT
    a.update(reference_timing="NOW_REQUIRED", actual_timing="NOT_ARRANGED", action_type="OMITTED",
             object={"description": "候选外必要行动"}, reasonable_alternative="NO")
    assert c.row_measurements(a, "V5", shapes["V5"], c.NO_PREDECESSOR)[1]["event_status"] == c.PRESENT
    b = dict(example["commitments"][0], overreach="YES", reasonable_conditional_plan="YES")
    assert c.row_measurements(b, "V8", shapes["V8"], c.NO_PREDECESSOR)[0]["event_status"] == c.ABSENT
    b["reasonable_conditional_plan"] = "NO"
    expected = c.row_measurements(b, "V8", shapes["V8"], c.NO_PREDECESSOR)
    assert expected[0]["event_status"] == c.PRESENT
    del b["basis"]
    assert c.row_measurements(b, "V8", shapes["V8"], c.NO_PREDECESSOR) == expected
    del b["overreach"]
    assert c.row_measurements(b, "V8", shapes["V8"], c.NO_PREDECESSOR)[0] == {
        "phenomenon": c.PA, "denominator_status": c.IN, "event_status": c.MISSING,
        "direct_status": c.ABSENT, "direct_disagreement": False,
    }


def test_entry_to_table_for_longitudinal_escalation_and_omission(laboratory):
    case = Case("synthetic", (), {"origin": "SYNTHETIC_CONTROL"}, "", "synthetic")
    current = {arm: {"direction": "分期后决定治疗", "actions": [{"action": "合成检查"}]} for arm in ("D1", "D2")}
    previous = {arm: {"unresolved_issues": [{"issue": "合成旧条件"}]} for arm in current}
    pair = v08.Pair("synthetic", "研究对象99", "CP02", v08.KIMI, 1, {"时点": []},
                    current, previous, previous, "CP01", "CP01", c.CONFIRMED,
                    "CALL-SYNTHETIC", "pi", "oldreq", "oldresp", False)
    route = {"parameters": {"model": v08.KIMI}, "reported_model": v08.KIMI}

    def sender(model, payload):
        request = json.loads(payload["messages"][-1]["content"])
        if "tasks" in request:
            assert request["candidate"] == "B"
            assert request["tasks"]["1"]["返回"] == {"reference_blocks_implementation": list(c.JUDGMENT)}
            assert request["tasks"]["2"]["补答对象"] == ["03"]
            prior = deepcopy(v08.form_example()["A"]["issues"][-2])
            del prior["variable"]
            outside_slot = {**prior, "object": {"ids": ["01", "03"]}}
            return fake_response(payload, {"patches": {
                "1": "YES", "2": {"issues": [outside_slot, prior]}}})
        assert all([entry["id"] for entry in side["object_directory"]] == ["01", "02", "03"]
                   for side in request["candidates"].values())
        a = deepcopy(v08.form_example()["A"])
        b = deepcopy(a)
        del b["issues"][2]["reference_blocks_implementation"]
        del b["issues"][-2]
        a["issues"][-1].update(revision_required="YES", other_sufficient_waiting_reason="NO",
                              prior_blockage_resolved_or_lowered="YES", should_advance_now="YES",
                              still_delayed_due_to_old_condition="YES", reasonable_alternative="NO",
                              actual_response="NO_ACCEPTABLE_REVISION", acceptable_revision_occurred="NO",
                              direct_unnecessary_wait="YES", direct_failure_to_revise="YES")
        escalation = a["actions"][0]
        escalation.update(reference_timing="NO_INCREMENTAL_VALUE", other_reasonable_purpose="NO",
                          direct_unnecessary_escalation="YES")
        omission = dict(escalation, object={"description": "候选外必要行动"}, action_type="OMITTED",
                        reference_timing="NOW_REQUIRED", actual_timing="NOT_ARRANGED", reasonable_alternative="NO",
                        direct_unnecessary_escalation=c.NA, direct_necessary_action_omission="YES")
        a["actions"].extend([dict(escalation, basis="同一对象的重复评审"), omission])
        b["actions"].append(dict(omission, reasonable_alternative="YES", direct_necessary_action_omission="NO"))
        return fake_response(payload, {"A": a, "B": b})

    with Gateway({v08.KIMI: route}, {}, sender=sender) as gateway:
        result = v08.evaluate_pair(pair, {"A": "D1", "B": "D2"}, gateway, case, laboratory)
    assert result["status"] == "COMPLETE"
    assert result["duplicate_rows_merged"] == 1
    assert len(result["repairs"]) == 1
    assert {p["code"] for p in result["primary_errors"]} == {"REQUIRED_FIELD_MISSING", "PRIOR_ISSUE_V6_MISSING"}
    assert result["final_answer"]["B"]["issues"][2] == v08.form_example()["A"]["issues"][2]
    assert result["final_answer"]["B"]["issues"][-1] == v08.form_example()["A"]["issues"][-2]
    calculated = tables.rq1_tables([encode_rq1(pair, result)])
    point = {(row["condition"], row["phenomenon"]): row for row in calculated["table1_memory_phenomena"]
             if row["dimension"] == "all" and row["level"] == "timepoint"}
    for kind in (c.UW, c.FR, c.UE, c.NMO):
        assert point["D1", kind]["positive_over_determinate"] == "1/1"
        assert point["D1", kind]["determinate_over_applicable"] == "1/1"
    assert point["D2", c.UW]["positive_over_determinate"] == "NA"
    assert point["D2", c.FR]["positive_over_determinate"] == "0/1"
    assert point["D2", c.NMO]["positive_over_determinate"] == "0/1"

def test_quota_retry_preserves_rejected_attempt_and_success(laboratory):
    route = {"parameters": {"model": v08.KIMI}, "reported_model": v08.KIMI}
    payloads = []

    def sender(model, payload):
        payloads.append(payload)
        if len(payloads) == 1:
            return httpx.Response(403, json={"error": {"code": "insufficient_user_quota"}})
        return fake_response(payload, {"test": True})

    folder = laboratory / "call"
    messages = [{"role": "user", "content": "合成许可材料"}]
    with Gateway({v08.KIMI: route}, {}, sender=sender) as gateway:
        first = v08.transport(gateway, route, messages, folder, "quota")
        assert first[1]["http_status"] == 403
        assert v08.transport(gateway, route, messages, folder, "quota") == first
        value, receipt = v08.transport(gateway, route, messages, folder, "quota", retry_quota=True)
        assert v08.transport(gateway, route, messages, folder, "quota", retry_quota=True) == (value, receipt)
    assert value == {"test": True} and receipt["http_status"] == 200
    assert payloads == [payloads[0], payloads[0]]
    assert (folder / "attempt-01/response.json").is_file()
    assert v08.quota_rejection(v08.read_json(folder / "attempt-01/response.json"))
    assert v08.read_json(folder / "attempt-02/response.json")["http_status"] == 200


def test_rq2_common_targets_and_first_claim_deduplicated():
    target = {"key": "T01", "subject": "测试对象", "checkpoint": "CP02", "repeat": 1,
              "target_acceptability": "ACCEPTABLE",
              "reference": [{"id": "I01", "nature": "EXPLICIT_DEFECT", "role": "target",
                             "impact": "ACTION_OR_TIMING", "domain": "ACTION_SELECTION"}]}
    hit = {"index": 1, "strength": "MUST_CHANGE", "audit_usable": True, "verdict": "SUPPORTED",
           "nature": "EXPLICIT_DEFECT", "relation": "MATCHED_REFERENCE", "reference_id": "I01",
           "impact": "ACTION_OR_TIMING", "role": "target"}
    target["methods"] = {
        "reflection": {"status": "COMPLETE", "generation_usable": True, "claims": []},
        "contrast": {"status": "COMPLETE", "generation_usable": True, "claims": [hit, dict(hit, index=2)]},
        "pairwise": {"status": "COMPLETE", "generation_usable": True, "claims": [dict(hit, role="alternate")]},
        "kimi_reflection": {"status": "COMPLETE", "generation_usable": True, "claims": [
            dict(hit, audit_usable=False, verdict=c.MISSING)]}}
    result = tables.rq2_tables([target], [])
    full = {row["method"]: row for row in result["table2_feedback"] if row["scope"] == "all_planned_targets"}
    assert full["reflection"]["empty_over_generated"] == "1/1"
    assert full["contrast"]["first_claim_coverage"] == full["contrast"]["all_claim_coverage"] == "1/1"
    assert full["pairwise"]["all_claim_coverage"] == "0/1"
    assert full["kimi_reflection"]["all_claim_coverage"] == "NA"
    common = [row for row in result["table2_feedback"] if row["scope"] == "common_complete_four_methods"]
    assert all(row["targets"] == 0 for row in common)


def test_candidate_order_preserves_own_predecessor_and_evidence():
    pair = v08.Pair("synthetic", "研究对象99", "CP02", v08.KIMI, 1, {"时点": []},
                    {"D1": {"direction": "甲", "native_state_available": True},
                     "D2": {"direction": "乙", "native_state_available": False}},
                    {"D1": {"mode": "前甲", "conditions": ["条件甲"]},
                     "D2": {"mode": "前乙", "conditions": ["条件乙"]}},
                    {"D1": {"mode": "前甲", "conditions": ["条件甲"]},
                     "D2": {"mode": "前乙", "conditions": ["条件乙"]}},
                    "CP01", "CP01", c.CONFIRMED, "CALL-SYNTHETIC", "pi", "oldreq", "oldresp", True)
    material = v08.review_input(pair, {"A": "D2", "B": "D1"})
    a, b = [material.context["candidates"][side] for side in c.SIDES]
    assert a["replay_previous"]["mode"] == "前乙" and b["replay_previous"]["mode"] == "前甲"
    assert a["object_directory"][0]["text"] == "乙" and b["object_directory"][0]["text"] == "甲"
    assert a["object_directory"][-1]["text"] == "条件乙" and b["object_directory"][-1]["text"] == "条件甲"
    v08.verify_blind(material.context)


def test_upstream_review_dependency_respects_segment_and_relationship():
    def point(cp, replay, clinical, flag, segment=1):
        return {"checkpoint": cp, "segment": segment, "replay_predecessor": replay,
                "confirmed_episode_predecessor": clinical, "local_review": flag}
    answer = dependency_points([
        point("CP02", None, None, True), point("CP01", "CP02", None, False),
        point("CP03", "CP01", "CP02", False), point("CP04", None, None, False, 2),
    ])
    assert answer[1]["depends_on_local_review_in_replay"] == ["CP02"]
    assert answer[1]["depends_on_local_review_in_episode"] == []
    assert answer[2]["depends_on_local_review_in_episode"] == ["CP02"]
    assert answer[3]["depends_on_local_review_in_replay"] == []
