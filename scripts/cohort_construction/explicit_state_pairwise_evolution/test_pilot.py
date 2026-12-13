"""Exercise the primary transport, time bounds, repair and experimental separation."""

from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from ..natural_decision_probe import runner
from ..natural_decision_probe.evidence import NeedsReview
from .__main__ import verify_solver_requests
from .audit import audit_review_packet
from .evolution import evolve, learning_input
from .inputs import Case, PLAN, compact, materialize, read_manifest, solver_system
from .review import Evaluation, Timeline, blind, compare, evaluate, invoke, verify
from .solver import trajectory
from .study import mechanism_stage

PATIENT = "SCALE-01"
MODEL = PLAN["solver"]
ALTERNATE = PLAN["challenger"]


def reply(decision="建议核实影像", state="现有事实"):
    return {"mode": "HOLD_FOR_EVIDENCE", "assessment": decision, "next_step": decision,
            "actions": [{"action_id": "A04", "action": decision, "reason": "澄清影像", "sources": ["资料 1"]}],
            "conditions": [], "patient_state": {"clinical_evidence": state, "clinical_assessment": "待取证", "unresolved_issues": []}}


def source(text, source_number, since):
    label = f"资料 {source_number}"
    identity = [{"handle": str(source_number), "source_id": str(source_number), "source_version": "1"}]
    point = {"source": label, "type": "影像", "observed_at": None, "sources": identity,
             "evidence_id": str(source_number), "excerpts": [{"field": "原文", "text": text,
                                                              "start": 0, "end": len(text), "since": since}]}
    entry = {"evidence_id": str(source_number), "supplied_at": since, "sources": identity, "ranges": [[0, len(text)]]}
    doc = {"source": label, "documents": [{"type": "影像", "excerpts": [{"field": "原文", "text": text}]}]}
    return label, point, entry, doc


def release():
    order = ["CP01", "CP03"]
    turns, points, indexes, history = [], [], {}, []
    for index, cp in enumerate(order, 1):
        label, point, entry, doc = source(("前期许可证据", "仅后续可用的原文")[index - 1], index, cp)
        indexes[label] = [entry]
        history.append(point)
        time = {"evidence_cutoff": f"2000-01-0{index}", "precision": "date"}
        points.append({"cp": cp, "decision_time": time, "evidence_cutoff": time["evidence_cutoff"],
                       "cutoff_precision": time["precision"], "evidence": list(history)})
        turns.append({"cp": cp, "user": compact({"checkpoint": cp, "decision_question": "问题原文", "decision_time": time,
                                                "instructions": "旧的会话组织方式", "history": [doc]}),
                      "source_index": dict(indexes), "superseded_sources": []})
    return SimpleNamespace(patient=PATIENT, order=order, turns=turns, points=points,
                           scope={"origin": "SYNTHETIC_CONTROL", "checkpoint_permissions": {cp: cp for cp in order}})


@pytest.fixture
def case():
    sealed = release()
    common, active = materialize(sealed)
    return Case(sealed, common, active, [{"from": "CP01", "to": "CP03"}])


@pytest.fixture
def prompts():
    keys = ["decision-contract", "state", "history", "repair", "comparator", "verifier", "evolver",
            "evaluator", "strategy-check", "mechanism", "guidelines"]
    return {key: key.upper() for key in keys} | {"base-strategy": "基础通用策略\n"}


class MockGateway:
    def __init__(self, replies):
        self.routes = {MODEL: {"provider": "boyu", "reported_model": MODEL, "parameters": {"model": MODEL}}}
        self.replies = iter(replies)
        self.sent = []

    def send(self, route, payload):
        self.sent.append(payload)
        value = next(self.replies)
        if isinstance(value, httpx.Response):
            return value
        raw = value if isinstance(value, str) else compact(value)
        return httpx.Response(200, json={"model": route, "choices": [{"finish_reason": "stop", "message": {"content": raw}}]})


def test_es03_input_001_frozen_questions_and_active_source_scope(case, tmp_path):
    cp1, cp3 = case.common_users.values()
    assert cp1["decision_question"] == cp3["decision_question"] == "问题原文"
    assert "instructions" not in cp1
    assert "仅后续可用" not in compact(cp1)
    assert "前期许可证据" in compact(cp3) and "仅后续可用" in compact(cp3)
    invalid = release()
    invalid.points[1]["evidence"].pop(0)
    with pytest.raises(NeedsReview, match="REVOKED_TEXT"):
        materialize(invalid)
    invalid = release()
    invalid.points[0]["evidence"][0]["excerpts"][0]["end"] += 1
    with pytest.raises(NeedsReview, match="OUTSIDE_PERMISSION"):
        materialize(invalid)
    (tmp_path / "manifest.json").write_text("{}")
    with pytest.raises(NeedsReview, match="MANIFEST_MISMATCH"):
        read_manifest(tmp_path)


def test_es03_state_001_one_primary_handoff_and_repair_reuses_valid_decision(case, prompts, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "PRIVATE", tmp_path)
    first = reply(state="仍有管理意义的已知发现")
    first["patient_state"]["unresolved_issues"] = "invalid"
    correction = {"patient_state": {"unresolved_issues": ["继续核对证据"], "clinical_evidence": "不得改动的字段"},
                  "mode": "REDIRECT"}
    state_on = MockGateway([first, correction, reply(state="更新后状态")])
    typed = trajectory(case, MODEL, "A1", 1, prompts["base-strategy"], state_on, prompts, tmp_path / "a1", stage="test")
    verify_solver_requests(tmp_path / "a1", case, typed)
    assert typed["status"] == "COMPLETE" and len(state_on.sent) == 3
    fixed, final = typed["checkpoints"]
    assert fixed["decision"]["mode"] == "HOLD_FOR_EVIDENCE"
    assert fixed["patient_state"] == {**reply(state="仍有管理意义的已知发现")["patient_state"], "unresolved_issues": ["继续核对证据"]}
    assert fixed["repair"]["fields"] == {"decision_fields": [], "patient_state_fields": ["unresolved_issues"]}
    assert final["patient_state"]["clinical_evidence"] == "更新后状态"
    state_off = MockGateway([{key: val for key, val in reply().items() if key != "patient_state"}] * 2)
    baseline = trajectory(case, MODEL, "A0", 1, prompts["base-strategy"], state_off, prompts, tmp_path / "a0", stage="test")
    verify_solver_requests(tmp_path / "a0", case, baseline)
    for left, right in zip(state_off.sent, [state_on.sent[0], state_on.sent[-1]], strict=True):
        left_user, right_user = (json.loads(r["messages"][1]["content"]) for r in (left, right))
        right_user.pop("previous_patient_state")
        assert right_user == left_user
        assert "STATE" not in left["messages"][0]["content"]
    empty = MockGateway([])
    assert trajectory(case, MODEL, "A1", 1, prompts["base-strategy"], empty, prompts, tmp_path / "a1", stage="test") == typed
    assert empty.sent == []


def test_es03_state_002_failed_state_repair_does_not_discard_valid_decision(case, prompts, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "PRIVATE", tmp_path)
    missing = reply()
    missing.pop("patient_state")
    gateway = MockGateway([missing, {}, reply()])
    result = trajectory(case, MODEL, "A1", 1, prompts["base-strategy"], gateway, prompts, tmp_path / "state", stage="test")
    assert result["status"] == "STATE_INCOMPLETE" and result["checkpoints"][0]["decision"]["mode"] == missing["mode"]
    following = json.loads(gateway.sent[-1]["messages"][1]["content"])
    assert following["previous_patient_state"] is None and following["prior_decisions"][0]["agent_recommendation"]["mode"] == missing["mode"]


def runs_for(case):
    def one(model):
        return {"checkpoints": [{"cp": cp, "transport_status": "COMPLETE", "decision": {
            key: value for key, value in reply(f"建议核对 {model}").items() if key != "patient_state"
        }, "patient_state": reply(state="独立患者状态样例")["patient_state"],
            "raw_output": compact(reply(f"建议核对 {model}"))} for cp in case.order]}
    return {(case.patient, model, "A1", repeat): one(model) for model in (MODEL, ALTERNATE) for repeat in (1, 2)}


def test_es03_review_001_independent_swap_and_future_binding(case, prompts, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "PRIVATE", tmp_path)
    timeline = Timeline(case)
    first = dict(clinical_issue="这一问题", checkpoints=["CP01"], candidate_A="候选 A 复核", candidate_B="候选 B 直接安排",
                 comparison="A 给出了不同安排", preference="A_BETTER", basis="候选 A 使用 Child-Pugh A 作为依据",
                 evidence_refs=["CP01/E001"], limitations="需核对")
    future = {**first, "evidence_refs": ["CP01/E002"]}
    accept = {"verdict": "ACCEPT", "verified_scope": "临床范围", "reason": "依据"}
    gateway = MockGateway([{"findings": [first, future]},
                           {**accept, "verified_preference": "A_BETTER"}, {**accept, "verified_preference": "B_BETTER"},
                           {**accept, "verified_preference": "A_BETTER"}, {**accept, "verified_preference": "A_BETTER"}])
    learning = runs_for(case)
    runs = {"target": learning[case.patient, MODEL, "A1", 1], "alternate": learning[case.patient, ALTERNATE, "A1", 1]}
    models = {"comparator": MODEL, "verifier": MODEL}
    compared = compare(timeline, runs, "r1", tmp_path, gateway, prompts, models, "seed")
    bound, rejected = compared["findings"]
    assert rejected["status"] == "EVIDENCE_UNBOUND"
    assert verify(timeline, runs, compared, bound, tmp_path, gateway, prompts, models)["passed"]
    assert not verify(timeline, runs, compared, {**bound, "id": "control"}, tmp_path, gateway, prompts, models)["passed"]
    assert not verify(timeline, runs, compared, rejected, tmp_path, gateway, prompts, models)["passed"]
    original, swapped = [json.loads(r["messages"][-1]["content"]) for r in gateway.sent[1:3]]
    assert original["candidates"]["A"] == swapped["candidates"]["B"]
    assert swapped["scope_to_verify"]["candidate_A"] == "候选 A 直接安排"
    assert swapped["scope_to_verify"]["basis"] == "候选 B 使用 Child-Pugh A 作为依据"
    assert "仅后续可用" not in compact(original) and "仅后续可用" not in compact(swapped)
    assert len(gateway.sent) == 5


def test_es03_blind_001_final_decision_only_at_licensed_time(case, prompts, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "PRIVATE", tmp_path)
    timeline = Timeline(case)
    result = {"preference": "A_BETTER", "scope": "范围", "reason": "理由", "evidence_refs": ["CP03/E002"], "serious_risks": []}
    gateway = MockGateway([result])
    run = runs_for(case)[case.patient, MODEL, "A1", 1]
    row = evaluate(timeline, {"Reflection": run, "Frozen": run}, "fixed", ("CP01",), tmp_path, gateway,
                   prompts, {"evaluator": MODEL}, "seed", "final-evaluation")
    wire = gateway.sent[0]["messages"][-1]["content"]
    assert all(text not in wire for text in ("独立患者状态样例", "Reflection", "Frozen", MODEL, "仅后续可用"))
    user = json.loads(wire)
    audit_review_packet(timeline, "evaluator", user)
    with pytest.raises(NeedsReview, match="REVIEW_EVIDENCE_SCOPE"):
        audit_review_packet(timeline, "evaluator", {**user, "clinical_timeline": timeline.packet(case.order)})
    with pytest.raises(NeedsReview, match="REVIEW_CANDIDATE_SCOPE"):
        contaminated = deepcopy(user)
        contaminated["candidates"]["A"][0]["patient_state"] = reply()["patient_state"]
        audit_review_packet(timeline, "evaluator", contaminated)
    assert row["preference"] == "INDETERMINATE" and row["preferred_arm"] is None
    clinical = blind({"decision": "Contrast-enhanced CT or frozen section. Reflection组。"})
    assert "Contrast-enhanced CT or frozen section" in clinical and "Reflection组" not in clinical


def test_es03_evolve_001_nested_inputs_and_null_strategy_reuses_baseline(case, prompts, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "PRIVATE", tmp_path)
    timelines, runs = {case.patient: Timeline(case)}, runs_for(case)
    r, c, p = (learning_input(group, timelines, runs, [], {}, prompts)[0] for group in PLAN["groups"][1:])
    assert set(r["cases"][0]) | {"alternate_trajectories"} == set(c["cases"][0])
    assert p["cases"][0].pop("verified_pairwise_findings") == [] and p == c
    first = deepcopy(c)
    first["cases"][0].pop("alternate_trajectories")
    assert first == r
    no_update = {"analysis": {"observed_behavior": "行为", "learning_opportunity": "观察",
                              "mechanism_hypothesis": "未定", "supporting_material": ["T01-R1/CP01"], "uncertainty": "未定"},
                 "strategy_update": None, "decision_strategy": None}
    gateway = MockGateway([no_update])
    args = timelines, runs, [], {}, tmp_path, gateway, prompts, {"evolver": MODEL}
    baseline, reflection = (evolve(group, *args) for group in ("Frozen", "Reflection"))
    assert baseline["strategy_sha256"] == reflection["strategy_sha256"] and not reflection["deployed"]
    assert reflection["supporting_material"]["bound"] == ["T01-R1/CP01"]
    assert (tmp_path / "strategies/Reflection/Decision-Strategy.diff").read_bytes() == b""
    assert evolve("Reflection", *args) == reflection and len(gateway.sent) == 1
    assert solver_system(prompts, prompts["base-strategy"], "A1") == (tmp_path / "strategies/Reflection/solver.system.txt").read_text()


def test_es03_priv_001_discussion_redaction_preserves_clinical_measurements():
    from datetime import date
    from .reporting import redact

    source = "2000-01-04某某市中心医院，影像号：X123456789。肿块3.1cm，血小板112×10^9/L。张某甲主治医师查房。"
    exported = redact(source, date(2000, 1, 3))
    assert "相对日+1" in exported and "流水号已去标识化" in exported and "机构已去标识化" in exported
    assert "3.1cm" in exported and "112×10^9/L" in exported
    assert "X123456789" not in exported and "2000-01-04" not in exported
    assert "张某甲" not in exported and "主治医师查房" in exported
    date_variants = redact("1-04静脉血血红蛋白127 g/L。2000/01/04/04血气。2-3 cm。", date(2000, 1, 3))
    assert date_variants == "[月日已遮蔽]静脉血血红蛋白127 g/L。[相对日+1]血气。2-3 cm。"
    demographics = redact("籍贯：某某市 年龄65岁。某某市人，1999-12就诊。", date(2000, 1, 3), places={"某某市"})
    assert "某某市" not in demographics and "[相对月-1]就诊" in demographics and "65岁" in demographics


def test_es03_gw_001_truncated_review_is_preserved_without_same_payload_regeneration(tmp_path, prompts, monkeypatch):
    monkeypatch.setattr(runner, "PRIVATE", tmp_path)
    truncated = httpx.Response(200, json={"model": MODEL, "choices": [{"finish_reason": "length", "message": {"content": "{"}}]})
    gateway = MockGateway([truncated])
    folder = tmp_path / "review"
    for _ in range(2):
        result = invoke("evaluator", {}, folder, tmp_path, gateway, prompts, {"evaluator": MODEL}, Evaluation)
        assert result["status"] == "ASSISTANT_TURN_INCOMPLETE"
    assert len(gateway.sent) == 1
    assert json.loads((folder / "response.json").read_bytes())["raw_assistant_text"] == "{"


def test_es03_ref_002_retained_past_reference_binds_to_later_claim(case):
    timeline = Timeline(case)
    assert not timeline.bind(["CP01/E001"], ["CP03"])
    bound, = timeline.bind(["CP01/E001"], ["CP01", "CP03"], presented=case.order, cover=True)
    assert bound["applicable_checkpoints"] == ["CP01", "CP03"]
    assert not timeline.bind(["CP03/E001"], ["CP01"], presented=case.order, cover=True)
    assert not timeline.bind(["CP01/E002"], ["CP03"], presented=case.order, cover=True)
    timeline.checkpoints["CP03"]["available_evidence"].remove("E001")
    assert not timeline.bind(["CP01/E001"], ["CP03"], presented=case.order)


def test_es03_mech_001_summary_field_does_not_discard_bound_findings(case, prompts, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "PRIVATE", tmp_path)
    valid = {"checkpoint": "CP01", "repeat": 1, "status": "EXPECTED_OBSERVED", "reason": "核对结果",
             "preserved_behavior": "仍保留原建议", "evidence_refs": ["CP01/E001"]}
    future = {**valid, "evidence_refs": ["CP03/E002"]}
    unknown = {**valid, "checkpoint": "CP99"}
    gateway = MockGateway([{"findings": [valid, future, unknown], "overall_note": "原始研究摘要"}])
    runs = runs_for(case)
    replay = {(case.patient, key, repeat): runs[case.patient, MODEL, "A1", repeat]
              for key in ("base", "updated") for repeat in PLAN["repeats"]}
    mechanism_stage(tmp_path, {case.patient: Timeline(case)}, replay, {"Reflection": {"strategy_update": {}}},
                    {"Frozen": "base", "Reflection": "updated"}, {"base": "Frozen", "updated": "Reflection"},
                    gateway, prompts, {"mechanism": MODEL}, workers=1)
    folder = tmp_path / "mechanism" / "Reflection" / case.patient
    result = json.loads((folder / "mechanism.json").read_bytes())
    assert result["response"]["status"] == "COMPLETE"
    assert [row["status"] for row in result["findings"]] == ["EXPECTED_OBSERVED", "INDETERMINATE"]
    assert result["findings"][0]["bindings"][0]["reference"] == "CP01/E001"
    assert result["findings"][1]["bindings"] == []
    raw = json.loads((folder / "call/response.json").read_bytes())["raw_assistant_text"]
    assert json.loads(raw)["overall_note"] == "原始研究摘要" and len(gateway.sent) == 1
