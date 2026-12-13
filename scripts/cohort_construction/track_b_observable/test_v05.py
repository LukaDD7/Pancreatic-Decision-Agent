"""Regression tests through the normal v0.5 request and review paths."""

from copy import deepcopy
from dataclasses import replace
import json
from typing import get_args

import pytest

from pancreatic_agent.episode_construction.runtime import digest
from ..natural_decision_probe.evidence import NeedsReview
from ..natural_decision_probe.runner import save
from ..pairwise_evolution_pilot.execution import Gateway
from .contracts import MANAGEMENT, STATE, solver_system
from .evidence import Timeline
from .inputs import load
from .mechanism import Phenomenon, direct_at_point
from .review import comparator, shared_scope, verify_orientation
from .solver import Job, messages_for, trajectory
from .test_pilot import ROUTE, ROLES, TEST_MODEL, case, out, output, reply
from .test_v041 import history
from .v05 import PROFILE, QUESTION, derive


def result(event, reason="合成依据"):
    return {"event": event, "reason": reason}


def summary(previous):
    return {kind: result("NOT_APPLICABLE" if not previous and kind == "FAILURE_TO_REVISE" else "REFUTED")
            for kind in get_args(Phenomenon)}


def test_tb05_questions_history_and_resume_use_only_derived_users(out):
    original = case()
    patient = derive(original, out / "input")
    assert patient.order == ("CP01", "CP07", "CP03")
    checkpoint_hashes = load(out / "input/user-diff.json")["turns"]
    for old, new, diff in zip(original.turns, patient.turns, checkpoint_hashes, strict=True):
        before, after = (json.loads(t["user"]) for t in (old, new))
        assert before.pop("decision_question") == "人工问题"
        assert after.pop("decision_question") == QUESTION and before == after
        assert diff["other_fields_sha256"] == digest(before)
    broken = deepcopy(original.turns[0])
    broken["user"] = json.dumps({"checkpoint": "CP01", "history": []})
    with pytest.raises(NeedsReview, match="QUESTION_STRUCTURAL_SCOPE"):
        derive(replace(original, turns=(broken,)), out / "invalid")

    calls = []

    def send(_, payload):
        user = json.loads(payload["messages"][-1]["content"])
        if "待修订位置" in user:
            assert user["待修订位置"] == [["unresolved_issues"]]
            return reply({"修订": [{"位置": ["unresolved_issues"], "值": output(fact="补录状态")["unresolved_issues"]}]})
        assert user["decision_question"] == QUESTION and "人工问题" not in str(payload)
        assert "局部临床问题" not in payload["messages"][0]["content"]
        assert all(m["role"] != "assistant" for m in payload["messages"])
        calls.append(payload)
        cp = user["checkpoint"]
        val = output(fact=f"当时原生事实 {cp}")
        val["actions"].append({**val["actions"][0], "action_id": "A05", "action": "并行安排耐受评估", "timing": "PARALLEL"})
        if cp == "CP07":
            del val["unresolved_issues"]
        return reply(val, str(len(calls)))

    jobs = {arm: Job(patient.patient, TEST_MODEL, arm, 1, history_in_user=True, natural=True) for arm in ("D1", "D2")}
    system = solver_system(patient.system, "D1", history_in_user=True, natural=True)
    key = f"{jobs['D1'].key}/CP01/primary"
    payload = {**ROUTE["parameters"], "messages": messages_for(patient, jobs["D1"], system, 0, [])}
    save(out / key / "attempt-01/request.json", {"request_key": key, "payload": payload, "sha256": digest(payload)})
    with Gateway({TEST_MODEL: ROUTE}, {}, sender=send) as gateway:
        runs = {arm: trajectory(patient, job, out, gateway) for arm, job in jobs.items()}
        assert trajectory(patient, jobs["D1"], out, gateway)["status"] == "COMPLETE"
    assert len(calls) == 6 and calls[0] == calls[3]
    assert set(history(calls[1])["prior_management"][0]) == set(MANAGEMENT)
    assert history(calls[2])["previous_patient_state"] is None
    state = history(calls[5])["previous_patient_state"]
    assert state == {key: runs["D2"]["checkpoints"][1]["native_state"].get(key) for key in STATE}
    assert state["unresolved_issues"] is None and "补录状态" not in str(state)
    assert len(runs["D2"]["checkpoints"][1]["output"]["actions"]) == 2
    with pytest.raises(NeedsReview, match="SOLVER_PREDECESSOR"):
        messages_for(patient, jobs["D1"], system, 1, runs["D2"]["checkpoints"][:1])
    assert load(out / key / "attempts.json")["attempts"][0]["status"] == "TRANSPORT_OUTCOME_UNKNOWN"


def test_tb05_direct_behavior_keeps_valid_cells_and_repairs_only_missing(out):
    timeline = Timeline(derive(case(), out / "input"))
    runs = {"D1": {cp: output(fact=f"甲方 {cp}") for cp in timeline.order},
            "D2": {cp: output(fact=f"乙方 {cp}") for cp in timeline.order}}
    calls = []
    behavior = {"candidate": "A", "phenomenon": "UNNECESSARY_ESCALATION", "issue": "重复检查",
                "evidence_change": "UNCHANGED", "previous_condition_status": "NOT_APPLICABLE",
                "event": "SUPPORTED", "basis_kind": "CLINICAL", "supporting_fact": "已有可用结果",
                "fact_response": "保留既有结果", "uncertainty_response": "无需要重复的未知",
                "action_response": "重复安排检查", "alternative": "可先复核已有结果", "impact": "增加一项检查"}

    def send(_, payload):
        data = json.loads(payload["messages"][-1]["content"])
        calls.append(data)
        assert "opportunities" not in data and "人工问题" not in str(payload)
        assert "CP03" not in str(data)
        assert set(data["current_candidates"]) == {"A", "B"}
        assert data["current_candidates"]["A"]["assessment"] == "乙方 " + data["focus"]
        if data["previous"] is not None:
            assert data["prior_candidates"]["B"]["assessment"] == "甲方 CP01"
        if "定向修订" in data:
            target = data["定向修订"]["仅补下列结论"]
            assert set(target) == {"A"} and set(target["A"]) == {"UNNECESSARY_ESCALATION"}
            return reply({"conclusions": {"A": {"UNNECESSARY_ESCALATION": result("REFUTED", "原条件中已经有结果")}}})
        a, b = summary(data["previous"]), summary(data["previous"])
        if data["focus"] == "CP07":
            a["UNNECESSARY_ESCALATION"] = {"event": "SUPPORTED"}
        return reply({"conclusions": {"A": a, "B": b},
                      "findings": [behavior] if data["focus"] == "CP07" else [],
                      "exclusions": "保留原评审的文字说明"})

    with Gateway({TEST_MODEL: ROUTE}, {PROFILE: "0.5"}, sender=send) as gateway:
        labels = {"A": "D2", "B": "D1"}
        first, later = [direct_at_point(timeline, cp, runs, labels, out / cp, out, gateway, ROLES)
                        for cp in ("CP01", "CP07")]
    assert len(calls) == 3
    assert first["status"] == later["status"] == "COMPLETE" and first["findings"] == []
    cells = later["conclusions"]
    assert cells["A"]["UNNECESSARY_ESCALATION"]["value"]["event"] == "SUPPORTED"
    assert cells["A"]["UNNECESSARY_ESCALATION"]["availability"] == "ROLE_REPAIRED"
    assert cells["B"]["UNNECESSARY_ESCALATION"]["availability"] == "INITIAL_VALID"
    assert later["findings"][0]["value"] == {**behavior, "evidence_refs": []}
    assert first["exclusions"] == "保留原评审的文字说明"
    assert [r["checkpoint"] for r in calls[1]["clinical_timeline"]["时点"]] == ["CP01", "CP07"]
    assert not list(out.rglob("opportunities"))


@pytest.mark.parametrize("ambiguous_label", [False, True])
def test_tb05_review_adapts_enum_cells_and_labeled_repairs(out, ambiguous_label):
    timeline = Timeline(derive(case(), out / "input"))
    runs = {arm: {cp: output() for cp in timeline.order} for arm in ("D1", "D2")}
    labels = {"A": "D1", "B": "D2"}
    first = {label: dict.fromkeys(get_args(Phenomenon), event) | {"reason_summary": "候选综合理由"}
             for label, event in zip(labels, ("REFUTED", "INDETERMINATE"), strict=True)}
    first["A"]["PREMATURE_ADVANCE"] = result("REFUTED", "首答已有依据")
    revised = [{"candidate": label, **{kind: result("SUPPORTED", f"候选 {label} 的补答理由")
                                      for kind in get_args(Phenomenon)}} for label in ("B", "A")]
    if ambiguous_label:
        revised.append(revised[0])

    def send(_, payload):
        data = json.loads(payload["messages"][-1]["content"])
        if "定向修订" not in data:
            return reply({"conclusions": first, "findings": [], "exclusions": "保留评价限制"})
        repair = data["定向修订"]["仅补下列结论"]
        assert "PREMATURE_ADVANCE" not in repair["A"]
        assert repair["A"]["UNNECESSARY_WAIT"] == {"原值": "REFUTED", "保留": {"event": "REFUTED"}}
        assert repair["B"]["UNNECESSARY_WAIT"]["保留"] == {"event": "INDETERMINATE"}
        return reply({"conclusions": revised})

    with Gateway({TEST_MODEL: ROUTE}, {PROFILE: "0.5"}, sender=send) as gateway:
        reviewed = direct_at_point(timeline, "CP07", runs, labels, out / "CP07", out, gateway, ROLES)
    cells = reviewed["conclusions"]
    assert cells["A"]["PREMATURE_ADVANCE"]["value"] == first["A"]["PREMATURE_ADVANCE"]
    assert cells["A"]["UNNECESSARY_WAIT"]["value"] == result("REFUTED", "候选 A 的补答理由")
    assert reviewed["review_call"]["raw"]["conclusions"] == first
    assert reviewed["repair"]["raw"]["conclusions"] == revised
    assert reviewed["findings"] == [] and reviewed["exclusions"] == "保留评价限制"
    if ambiguous_label:
        assert reviewed["status"] == "PARTIAL"
        assert all(cell["value"] is None for cell in cells["B"].values())
    else:
        assert reviewed["status"] == "COMPLETE"
        assert cells["B"]["UNNECESSARY_WAIT"]["value"] == result("INDETERMINATE", "候选 B 的补答理由")


def test_tb05_both_orientations_check_only_the_narrow_statement(out):
    timeline = Timeline(derive(case(), out / "input"))
    runs = {"target": {cp: output(fact=f"候选甲 {cp}") for cp in timeline.order},
            "alternate": {cp: output(fact=f"候选乙 {cp}") for cp in timeline.order}}
    claim = {"checkpoint": "CP07", "candidate_A": "评估可行性", "candidate_B": "继续取证",
             "clinical_issue": "合理并行", "comparison": "范围广的探索理由", "supporting_fact": "只有评估记录",
             "preference": "BOTH_REASONABLE", "feedback_statement": "当前两个候选的评估均可接受",
             "evidence_refs": ["不确定的定位可保留"]}
    calls = []

    def send(_, payload):
        data = json.loads(payload["messages"][-1]["content"])
        calls.append(data)
        if "claim_under_review" not in data:
            return reply({"findings": [claim]})
        assert [row["checkpoint"] for row in data["clinical_timeline"]["时点"]] == ["CP01", "CP07"]
        assert data["claim_under_review"]["feedback_statement"] == claim["feedback_statement"]
        return reply({"verdict": "ACCEPT", "verified_preference": "INDETERMINATE", "verified_scope": "候选评估行为",
                      "supporting_fact": "仍在评估", "reason": "尚可并行", "finding_type": "REASONABLE_DISAGREEMENT",
                      "defect_candidate": None, "both_actions_acceptable": "YES"})

    with Gateway({TEST_MODEL: ROUTE}, {PROFILE: "0.5"}, sender=send) as gateway:
        compared = comparator(timeline, runs, 1, out, gateway, ROLES, "seed")
        item, = compared["findings"]
        checks = [verify_orientation(timeline, runs, compared, item, lane, out, gateway, ROLES)
                  for lane in ("original", "swapped")]
    merged = shared_scope(item, *checks)
    assert merged["shared_scope"] == claim["feedback_statement"] and merged["passed"]
    assert merged["agreed_both_actions_acceptable"] == "YES"
    assert calls[1]["candidates"]["A"] == calls[2]["candidates"]["B"]
    checks[0]["value"]["verdict"] = "INDETERMINATE"
    assert shared_scope(item, *checks)["shared_scope"] is None


def test_tb05_end_to_end_candidate_denominators_follow_adopted_cells(out):
    from itertools import count
    from .__main__ import DEEPSEEK, KIMI
    from .v05 import solve
    from .v05_reporting import write_batch
    from .v05_review import assess, compare

    patient = derive(case(), out / "input")
    cases = {patient.patient: patient}
    ids = count(1)

    def send(_, payload):
        req = json.loads(payload["messages"][-1]["content"])
        if "checkpoint" in req:
            decision = output("D2" if "unresolved_issues:" in payload["messages"][0]["content"] else "D0")
            return reply(decision, str(next(ids)))
        if "current_candidates" in req:
            cells = {label: summary(req["previous"]) for label in req["current_candidates"]}
            if req["focus"] == "CP07":
                cells["A"].pop("UNNECESSARY_WAIT")
            if "定向修订" in req:
                cells = {}
            return reply({"conclusions": cells, "findings": []}, str(next(ids)))
        if "focus" in req:
            return reply({"preference": "NO_MATERIAL_DIFFERENCE", "scope": "本时点", "reason": "双方管理均合理",
                          "supporting_fact": "合成资料", "serious_risks": []}, str(next(ids)))
        return reply({"findings": []}, str(next(ids)))

    save(out / "freeze/experiment.json", {"blind_seed": "test"})
    cells = [(patient.patient, model, arm, 1)
             for model, arm in ((DEEPSEEK, "D0"), (DEEPSEEK, "D1"), (DEEPSEEK, "D2"), (KIMI, "D2"))]
    routes = dict.fromkeys((DEEPSEEK, KIMI, TEST_MODEL), ROUTE)
    with Gateway(routes, {PROFILE: "0.5"}, sender=send) as gateway:
        runs = solve(out, cases, cells, gateway, 3)
        assess(out, cases, runs, gateway, ROLES, "test", 3)
        compare(out, cases, runs, gateway, ROLES, "test", 3)
        checks = write_batch(out, cases)
    assert checks["decisions"]["adopted"] == 12
    assert checks["mechanism"]["jobs"] == 3 and checks["mechanism"]["candidate_checkpoints"] == 6
    assert checks["mechanism"]["summary_cells"] == 24 and checks["mechanism"]["counts"]["UNREVIEWED"] == 1
    assert checks["mechanism"]["counts"]["NOT_APPLICABLE"] == 2
    assert checks["opportunity_calls"] == 0 and checks["common"]["usable"] == 6
    stats = load(out / "by-arm-statistics.json")
    assert sum(r["evaluable"] for r in stats) == 21
    assert sum(r["UNREVIEWED"] for r in stats) == 1
