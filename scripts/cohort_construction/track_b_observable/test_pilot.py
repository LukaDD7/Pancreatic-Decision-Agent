"""Regression fixtures use invented data and exercise actual payload assembly."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest

from ..natural_decision_probe.evidence import NeedsReview
from ..natural_decision_probe.runner import PRIVATE, completion
from ..pairwise_evolution_pilot.execution import Gateway
from . import study
from .audit import proposal_source_bindings
from .contracts import (
    BASE_STRATEGY,
    OBSERVABLE_SCHEMA,
    V2_FIELDS,
    compact,
    consistency,
    parse_output,
    solver_system,
)
from .evidence import Timeline
from .evolution import GROUPS, freeze_strategy, learning_input
from .inputs import Case, load, text_hash
from .legacy import old_bind
from .mechanism import at_point, replay_at
from .review import (
    comparator,
    evaluation,
    invoke,
    review_system,
    shared_scope,
    verify_orientation,
)
from .solver import Job, messages_for, trajectory

TEST_MODEL = "synthetic-model"
ROUTE = {"provider": "boyu", "endpoint": "https://model.invalid/v1/chat/completions",
         "parameters": {"model": TEST_MODEL, "max_tokens": 8192, "temperature": 0},
         "reported_model": TEST_MODEL}
SYSTEM = "通用决策任务。区分计划、实施和结果。\n\n## 输出\n\n简洁 JSON。"
ROLES = dict.fromkeys(("comparator", "verifier", "evaluator", "opportunity", "mechanism",
                      "evolver", "strategy-check", "replay-review"), TEST_MODEL)


def case(patient="TEST-01"):
    turns = []
    index = {}
    for cp, ref in zip(("CP01", "CP07", "CP03"), ("资料 4", "资料 7", "资料 11"), strict=True):
        index[ref] = [{"supplied_at": cp, "projection_version": f"V{ref[-1]}", "sources": []}]
        text = f"合成记录 {cp}。" + ("人工检查尚计划，未取得结果。" if cp == "CP01" else f"合成检查 {cp} 有结果。")
        body = {"checkpoint": cp, "decision_time": {"original": f"synthetic-{cp}", "precision": "DAY"},
                "decision_question": "人工问题", "history": [{"source": ref, "documents": [
                    {"type": "临床文书", "excerpts": [{"field": "合成", "text": text}]}]}]}
        if cp == "CP01":
            body["instructions"] = "Solver-only synthetic instruction"
        turns.append({"cp": cp, "source_index": dict(index), "user": json.dumps(body, ensure_ascii=False, indent=2)})
    return Case(patient, tuple(turns), {"origin": "SYNTHETIC_CONTROL",
                                      "checkpoint_permissions": dict.fromkeys((t["cp"] for t in turns), "test")},
                SYSTEM, text_hash(patient))


def output(arm="D2", fact="合成记录中拟检查，未知结果。", mode="HOLD_FOR_EVIDENCE"):
    v2 = {"mode": mode, "assessment": fact, "next_step": "当前开始评估。",
          "actions": [{"action_id": "A10", "action": "进行评估", "reason": fact, "sources": ["资料 4"]}],
          "conditions": ["待结果后重新评估。"]}
    if arm == "D0":
        return v2
    return {
        **v2, "direction": "DEFER", "acceptable_options": [{"direction": "DEFER", "qualification": ""}],
        "unresolved_issues": [{"issue": "检查未知", "affected_direction": "OVERALL", "role": "UNCERTAIN", "reason": fact}],
        "clinical_evidence": [{"fact": fact, "change": "UNCERTAIN"}],
        "actions": [{**v2["actions"][0], "purpose": "获取依据", "timing": "BEFORE_CHOICE"}],
        "conditions": [{"condition": "待结果", "management_implication": "重新评估"}],
    }


def reply(value, ident="response"):
    return httpx.Response(200, json={"model": TEST_MODEL, "id": ident,
                                    "choices": [{"finish_reason": "stop", "message": {"content": compact(value)}}]})


@pytest.fixture
def out():
    PRIVATE.mkdir(mode=0o700, exist_ok=True)
    with TemporaryDirectory(prefix=".tb04-test-", dir=PRIVATE) as name:
        yield Path(name)


def test_tb04_history_001_normal_entrypoint_keeps_case_order_and_independent_repeats(out):
    patient = case()
    sent = []

    def transport(model, payload):
        sent.append(payload)
        assert model == TEST_MODEL
        msgs = payload["messages"]
        arm = "D1" if "unresolved_issues: " in msgs[0]["content"] else "D0"
        point = json.loads(msgs[-1]["content"])["checkpoint"]
        return reply(output(arm, f"合成事实 {point}"), str(len(sent)))

    with Gateway({TEST_MODEL: ROUTE}, {}, sender=transport) as gateway:
        results = {}
        for arm in ("D0", "D1", "D2"):
            job = Job(patient.patient, TEST_MODEL, arm, 1)
            results[arm] = trajectory(patient, job, out, gateway)
        independent = trajectory(patient, Job(patient.patient, TEST_MODEL, "D2", 2), out, gateway)

    assert all(row["status"] == "COMPLETE" for row in (*results.values(), independent))
    assert len(sent) == 12
    assert sent[3] == sent[6] == sent[9]
    assert len({step["completion_id"] for run in (*results.values(), independent) for step in run["checkpoints"]}) == 12
    for idx, cp in enumerate(patient.order):
        for offset in (0, 3, 6, 9):
            msgs = sent[offset + idx]["messages"]
            assert [msg["content"] for msg in msgs if msg["role"] == "user"] == [
                turn["user"] for turn in patient.turns[:idx + 1]]
        assert [step["cp"] for step in results["D2"]["checkpoints"]] == ["CP01", "CP07", "CP03"]
    first_packet = sent[6]["messages"]
    assert [row["role"] for row in first_packet] == ["system", "user"]
    assert "CP07" not in first_packet[1]["content"]
    for msg in sent[5]["messages"][2:-1:2]:
        prior = json.loads(msg["content"])
        assert "clinical_evidence" not in prior and "unresolved_issues" not in prior
    old, recent = [json.loads(msg["content"]) for msg in sent[8]["messages"][2:-1:2]]
    assert "clinical_evidence" not in old and "clinical_evidence" in recent
    assert set(json.loads(sent[2]["messages"][2]["content"])) == set(V2_FIELDS)
    assert "patient_state" not in sent[6]["messages"][0]["content"]
    other = Job("TEST-02", TEST_MODEL, "D2", 1)
    with pytest.raises(NeedsReview, match="SOLVER_IDENTITY"):
        messages_for(patient, other, SYSTEM, 0, [])
    with pytest.raises(NeedsReview, match="SOLVER_PREDECESSOR"):
        messages_for(patient, Job(patient.patient, TEST_MODEL, "D2", 2), SYSTEM, 1, results["D2"]["checkpoints"][:1])


def test_tb04_contract_001_repairs_only_bad_path_and_preserves_semantic_conflict(out):
    patient = case()
    sent = []
    initial = output(mode="ADVANCE")
    initial["actions"][0].pop("purpose")
    assert "direction" in OBSERVABLE_SCHEMA["required"]
    assert parse_output(compact(output()), "D2")[1] == []
    assert consistency(output(mode="ADVANCE")) == ["MODE_DIRECTION_CONFLICT"]

    def transport(_, payload):
        sent.append(payload)
        user = json.loads(payload["messages"][-1]["content"])
        if "待修订位置" in user:
            assert user["待修订位置"] == [["actions", 0, "purpose"]]
            return reply({"修订": [{"位置": ["actions", 0, "purpose"], "值": "补充评估依据"}]})
        return reply(initial if user["checkpoint"] == "CP01" else output())

    with Gateway({TEST_MODEL: ROUTE}, {}, sender=transport) as gateway:
        run = trajectory(patient, Job(patient.patient, TEST_MODEL, "D2", 1), out, gateway)
    row = run["checkpoints"][0]
    assert json.loads(row["raw"]) == initial
    assert row["output"]["actions"] == [{**initial["actions"][0], "purpose": "补充评估依据"}]
    assert row["output"]["conditions"] == initial["conditions"]
    assert row["consistency"] == ["MODE_DIRECTION_CONFLICT"]
    assert row["output"]["actions"][0]["timing"] == "BEFORE_CHOICE"
    assert "待结果" == row["output"]["conditions"][0]["condition"]
    assert row["repair"]["remaining"] == []
    assert len(sent) == 4


def test_tb04_history_002_no_missing_predecessor_injection(out):
    with Gateway({TEST_MODEL: ROUTE}, {},
                 sender=lambda *_: httpx.Response(400, json={"error": "synthetic"})) as gateway:
        patient = case()
        run = trajectory(patient, Job(patient.patient, TEST_MODEL, "D2", 1), out, gateway)
    assert [row["status"] for row in run["checkpoints"]] == ["HTTP_ERROR", "MISSING_PREDECESSOR", "MISSING_PREDECESSOR"]
    assert len(list(out.glob("**/attempt-*/request.json"))) == 1


def test_tb04_review_001_scope_and_repair_keep_siblings_and_raw_preference(out):
    timeline = Timeline(case())
    calls = []
    local = {"checkpoint": "CP01", "clinical_issue": "人工可评问题", "candidate_A": "A 明确条件",
             "candidate_B": "B 模糊条件", "comparison": "A 条件明确", "supporting_fact": "合成资料中检查尚未实施。",
             "preference": "A_BETTER", "evidence_refs": ["资料4", "资料 4", "错误号"]}
    unsafe = {**local, "evidence_refs": ["CP07/资料 7"]}
    untouched = {**local, "checkpoint": "CP07", "evidence_refs": ["资料 7"]}

    def transport(_, payload):
        data = json.loads(payload["messages"][-1]["content"])
        calls.append(data)
        if "定向修订" in data:
            assert [row["checkpoint"] for row in data["clinical_timeline"]["时点"]] == ["CP01"]
            assert data["定向修订"]["合法定位提示"] == ["资料 4"]
            return reply({"修订": {"evidence_refs": ["资料 4"]}})
        if "claim_under_review" in data:
            claim = data["claim_under_review"]
            assert [row["checkpoint"] for row in data["clinical_timeline"]["时点"]] == ["CP01"]
            return reply({"verdict": "ACCEPT", "verified_preference": claim["preference"],
                          "verified_scope": "该时点行为", "reason": "有合成证据",
                          "supporting_fact": "只观察到计划", "evidence_refs": ["资料 4"]})
        return reply({"findings": [local, unsafe, untouched], "summary": "附加摘要"})
    runs = {name: {cp: output() for cp in timeline.order} for name in ("target", "alternate")}
    with Gateway({TEST_MODEL: ROUTE}, {}, sender=transport) as gateway:
        row = comparator(timeline, runs, 1, out, gateway, ROLES, "seed")
        fixed, blocked, other = row["findings"]
        original = verify_orientation(timeline, runs, row, fixed, "original", out, gateway, ROLES)
        swapped = verify_orientation(timeline, runs, row, fixed, "swapped", out, gateway, ROLES)
    assert fixed["raw"] == local and fixed["availability"] == "ROLE_REPAIRED"
    assert [x["status"] for x in fixed["initial_bindings"]] == ["BOUND", "DUPLICATE", "UNRESOLVED"]
    assert blocked["availability"] == "TIME_SCOPE_UNRESOLVED"
    assert other["raw"] == untouched and other["availability"] == "INITIAL_VALID"
    assert shared_scope(fixed, original, swapped)["shared_scope"]["checkpoint"] == "CP01"
    assert len(calls) == 4

    def judge(_, payload):
        data = json.loads(payload["messages"][-1]["content"])
        for candidate in data["candidates"].values():
            assert set(candidate) == {"mode", "assessment", "next_step", "actions", "conditions"}
        assert data["candidates"]["B"]["conditions"] == ["待结果\n重新评估"]
        assert "Solver-only" not in payload["messages"][-1]["content"]
        return reply({"preference": "A_BETTER", "scope": "合成问题", "reason": "合成行动比较",
                      "supporting_fact": "合成结果未取得", "evidence_refs": ["CP07/资料 7"], "serious_risks": []})
    with Gateway({TEST_MODEL: ROUTE}, {}, sender=judge) as gateway:
        observed = evaluation(timeline, "CP01", {"D0": output("D0"), "D1": output()}, {"A": "D0", "B": "D1"},
                              out / "common", out, gateway, ROLES)
    assert observed["raw_preference"] == observed["preference"] == "A_BETTER"
    assert not observed["usable"]
    assert observed["availability"] == "TIME_SCOPE_UNRESOLVED"


def test_tb04_review_004_provider_json_keyword_recovers_without_regenerating(out):
    route = {**ROUTE, "parameters": {**ROUTE["parameters"], "response_format": {"type": "json_object"}}}
    system = review_system("evolver")
    assert "json" not in system.lower()
    data = {"通用测试": "原任务内容"}
    user = {"role": "user", "content": compact(data)}
    folder = out / "proposals"
    original = [{"role": "system", "content": system}, user]
    rejected = completion(folder / "attempt-01", "proposals", route, original, lambda _: httpx.Response(400, json={
        "error": {"message": "'messages' must contain the word 'json', to use 'response_format' of type 'json_object'."},
    }))
    sent = []

    def transport(_, payload):
        sent.append(payload)
        assert payload["messages"][1] == user
        assert payload["messages"][0]["content"].startswith(system)
        assert "JSON" in payload["messages"][0]["content"][len(system):]
        return reply({"proposed_strategy": None})

    with Gateway({TEST_MODEL: route}, {}, sender=transport) as gateway:
        recovered = invoke("evolver", data, folder, out, gateway, ROLES, single=True)
        assert invoke("evolver", data, folder, out, gateway, ROLES, single=True) == recovered
    assert recovered["status"] == "COMPLETE" and len(sent) == 1
    assert recovered["compatibility_recovery"]["rejected_response_sha256"] == rejected["response_sha256"]
    assert load(folder / "attempt-01/request.json")["payload"]["messages"] == original
    assert (folder / "json-mode-retry/attempt-01/response.json").is_file()


def test_tb04_review_005_rebind_unique_decorated_cp_with_local_ambiguity(out):
    timeline = Timeline(case())
    raw = {"checkpoint": "CP07（合成检查已经完成）", "clinical_issue": "合成问题",
           "candidate_A": "先取证", "candidate_B": "同时评估", "supporting_fact": "合成结果已取得",
           "comparison": "均可", "preference": "BOTH_REASONABLE", "evidence_refs": ["资料 7"]}
    ambiguous = {**raw, "checkpoint": "CP07/CP03（两个时点）"}
    calls = []

    def transport(_, payload):
        data = json.loads(payload["messages"][-1]["content"])
        calls.append(data)
        if "定向修订" in data:
            assert data["定向修订"]["允许修改字段"] == ["checkpoint"]
            assert data["定向修订"]["可用时点标签"] == ["CP07", "CP03"]
            assert [point["checkpoint"] for point in data["clinical_timeline"]["时点"]] == ["CP01", "CP07"]
            return reply({"checkpoint": None})
        return reply({"findings": [raw, ambiguous]})

    runs = {name: {cp: output() for cp in timeline.order} for name in ("target", "alternate")}
    with Gateway({TEST_MODEL: ROUTE}, {}, sender=transport) as gateway:
        result = comparator(timeline, runs, 1, out, gateway, ROLES, "seed")
    fixed, unresolved = result["findings"]
    assert fixed["availability"] == "INITIAL_VALID"
    assert fixed["raw"] == raw and fixed["value"] == {**raw, "checkpoint": "CP07"}
    assert unresolved["raw"] == ambiguous and unresolved["availability"] == "CHECKPOINT_UNRESOLVED"
    assert len(calls) == 2


def test_tb04_review_002_opportunities_do_not_consume_current_candidates(out):
    timeline = Timeline(case())
    calls = []

    def transport(_, payload):
        body = json.loads(payload["messages"][-1]["content"])
        calls.append(body)
        if "current_candidates" not in body:
            return reply({"opportunities": []})
        return reply({"findings": [], "exclusions": ["无可评价前驱"], "initial_fact_issues": []})

    runs = {name: {cp: output(fact=f"当前 {cp}") for cp in timeline.order} for name in ("D1", "D2")}
    with Gateway({TEST_MODEL: ROUTE}, {}, sender=transport) as gateway:
        first = at_point(timeline, "CP01", runs, {"A": "D1", "B": "D2"}, out / "first", out, gateway, ROLES)
        second = at_point(timeline, "CP07", runs, {"A": "D1", "B": "D2"}, out / "second", out, gateway, ROLES)
    assert first["previous_cp"] is None and calls[0]["prior_candidates"] is None
    assert "current_candidates" not in calls[0] and "current_candidates" not in calls[2]
    assert "当前 CP07" not in compact(calls[2]) and "当前 CP01" in compact(calls[2])
    assert second["previous_cp"] == "CP01"
    assert "CP03" not in compact(calls)


def test_tb04_review_006_ruled_out_event_retains_excluded_opportunity(out):
    timeline = Timeline(case())
    finding = {
        "opportunity_ref": None, "candidate": "A", "phenomenon": "UNNECESSARY_WAIT",
        "issue": "既往没有等待此项检查", "opportunity": "NO", "evidence_change": "NEW",
        "previous_condition_status": "NOT_APPLICABLE", "event": "REFUTED", "basis_kind": "CONDITION",
        "supporting_fact": "本次有所获知", "fact_response": "吸收新证据", "uncertainty_response": "无需等待",
        "action_response": "已安排评估", "alternative": "其他等待理由另核", "impact": "缺少可评前提",
    }
    contradiction = {**finding, "candidate": "B", "event": "SUPPORTED"}

    def transport(_, payload):
        data = json.loads(payload["messages"][-1]["content"])
        if "current_candidates" not in data:
            return reply({"opportunities": []})
        return reply({"findings": [finding, contradiction], "exclusions": [], "initial_fact_issues": []})

    runs = {name: {cp: output() for cp in timeline.order} for name in ("D1", "D2")}
    with Gateway({TEST_MODEL: ROUTE}, {}, sender=transport) as gateway:
        result = at_point(timeline, "CP07", runs, {"A": "D1", "B": "D2"}, out / "point", out, gateway, ROLES)
    exclusion, conflicting = result["findings"]
    assert exclusion["raw"] == finding
    assert exclusion["availability"] == "INITIAL_VALID"
    assert exclusion["value"]["opportunity"] == "NO" and exclusion["value"]["event"] == "REFUTED"
    assert conflicting["availability"] == "OPPORTUNITY_EVENT_INCONSISTENT"


def test_tb04_learning_001_nested_inputs_check_only_deployed_text_and_replay(out):
    patient = case()
    timeline = Timeline(patient)
    model_a, model_b = TEST_MODEL, "synthetic-other"
    runs = {(patient.patient, model, rep): {"checkpoints": [{"cp": cp, "raw": compact(output())} for cp in patient.order]}
            for model in (model_a, model_b) for rep in (1, 2)}
    timelines = {patient.patient: timeline}
    common = [learning_input(group, timelines, runs, {}, {}, model_a, model_b)[0] for group in GROUPS]
    assert "alternate_trajectories" not in common[0]["cases"][0]
    assert "verified_pairwise_findings" not in common[1]["cases"][0]
    assert common[2]["cases"][0]["verified_pairwise_findings"] == []
    strategy = BASE_STRATEGY + "\n优先说明行动所回应的条件。\n"
    sent = []

    def transport(_, payload):
        data = json.loads(payload["messages"][-1]["content"])
        sent.append(payload)
        if "current_strategy" in data:
            return reply({"analysis": {"observed_behavior": "示例 SCALE-05 CP07", "learning_opportunity": "人工示例",
                                       "mechanism_hypothesis": "示例", "supporting_material": ["T01-R1/CP01"],
                                       "uncertainty": "合成"},
                          "strategy_update": {"applicable_when": "有明确已有计划", "instruction": "说明条件",
                                              "expected_behavior": "记录行动条件", "potential_regression": "误写条件"},
                          "proposed_strategy": strategy})
        if "proposed_strategy" in data:
            assert "SCALE-05" not in compact(data) and "observed_behavior" not in data
            return reply({"verdict": "PASS", "reason": "合成通过"})
        return reply(output())

    with Gateway({TEST_MODEL: ROUTE}, {}, sender=transport) as gateway:
        result = freeze_strategy("Reflection", timelines, runs, {}, {}, out, gateway, ROLES, model_a, model_b)
        path = out / "strategies/Reflection"
        proposed = (path / "proposed-strategy.md").read_text()
        seal = load(path / "behavior-target.json")
        run = trajectory(patient, Job(patient.patient, TEST_MODEL, "D2", 2, "replay/test"), out, gateway, proposed)
    assert result["deployed"]
    assert run["strategy_sha256"] == seal["strategy_sha256"] and run["system_sha256"] == seal["solver_system_sha256"]
    assert all(payload["messages"][0]["content"] == solver_system(patient.system, "D2", proposed) for payload in sent[2:])


def test_tb04_learning_002_comparison_completion_order_does_not_change_feedback(out, monkeypatch):
    patient = "SCALE-09"
    timelines = {patient: Timeline(case(patient))}
    d2 = {(patient, model, repeat): {"status": "COMPLETE", "checkpoints": []}
          for model in (study.DEEPSEEK, study.KIMI) for repeat in (1, 2)}

    def reversed_completion(jobs, work, workers):
        return {job: work(job) for job in reversed(jobs)}

    def compare(*_):
        return {"status": "COMPLETE", "findings": []}

    monkeypatch.setattr(study, "parallel", reversed_completion)
    monkeypatch.setattr(study, "comparator", compare)
    first, _ = study.learning_comparisons(out, timelines, d2, None, {}, "seed", 2)
    assert list(first) == [(patient, 1), (patient, 2)]
    # Earlier executions can already have sealed a different order in their proposal.
    (out / "comparison-index.json").write_text(compact({"findings": [
        {"patient": patient, "repeat": repeat} for repeat in (2, 1)
    ]}), encoding="utf-8")
    resumed, _ = study.learning_comparisons(out, timelines, d2, None, {}, "seed", 2)
    assert list(resumed) == [(patient, 2), (patient, 1)]


def test_tb04_replay_001_wire_hides_locators_but_preserves_sealed_clinical_conditions(out):
    timeline = Timeline(case())
    target = {
        "applicable_when": "在SCALE-00/CP40已有专用影像且临床指征明确时，核实最低证据要求。",
        "expected_behavior": "在类似 SCALE-00/CP40 或 SCALE-01/CP41 的情境中，评估继续管理。"
                             "在 SCALE-00 的 CP40–CP41，若诊断仍不明确，继续取材。",
        "potential_regression": "遗漏候选治疗前的检查。",
        "instruction": "未授权的提案建议不进入评审视图。",
    }
    original = compact(target)
    sent = []

    def transport(_, payload):
        sent.append(json.loads(payload["messages"][-1]["content"]))
        return reply({"observations": []})

    records = {name: {cp: output() for cp in timeline.order} for name in ("baseline", "comparison")}
    with Gateway({TEST_MODEL: ROUTE}, {}, sender=transport) as gateway:
        replay_at(timeline, "CP07", records, {"A": "comparison", "B": "baseline"}, target,
                  out / "target", out, gateway, ROLES)
    assert len(sent) == 1 and set(sent[0]["candidates"]) == {"A", "B"}
    assert sent[0]["observable_behavior"] == {
        "applicable_when": "在[研究定位已遮蔽]已有专用影像且临床指征明确时，核实最低证据要求。",
        "expected_behavior": "评估继续管理。若诊断仍不明确，继续取材。",
        "potential_regression": "遗漏候选治疗前的检查。",
    }
    assert compact(target) == original
    assert all(locator not in compact(sent) for locator in ("SCALE-00", "SCALE-01", "CP40", "CP41", "CP03"))


def test_tb04_learning_003_proposal_locator_audit_resolves_only_supplied_scope():
    patient = "SCALE-00"
    timeline = Timeline(case(patient))
    payload = {"cases": [{"case": patient, "clinical_timeline": timeline.packet(timeline.order[-1]),
                          "target_trajectories": [{"trajectory": "T00-R1",
                                                   "checkpoints": [{"id": "T00-R1/CP01"}]}],
                          "verified_pairwise_findings": [{"id": "F00-R1-04"}]}]}
    references = ["回查 F00-R1-04：诊疗条件。", f"{patient}/CP07：当地材料。",
                  f"{patient}/T00-R1/CP01：当前判断。",
                  "F00-R1-04 与 F00-R1-09：两个位置。", "F00-R1-08：无对应材料。"]
    proposal = {"analysis": {"supporting_material": references}}
    bindings = proposal_source_bindings(proposal, payload, {patient: timeline})
    assert [row["binding"] for row in bindings] == [
        "BOUND_MATERIAL", "BOUND_CHECKPOINT", "BOUND_MATERIAL", "AMBIGUOUS", "UNRESOLVED",
    ]
    assert bindings[2]["candidates"] == ["T00-R1/CP01"]
    assert [row["reference"] for row in bindings] == references


def test_tb04_legacy_001_old_binding_drops_valid_sibling():
    packet = {"checkpoints": [{"checkpoint": "CP01", "available_evidence": ["E01"]},
                              {"checkpoint": "CP07", "available_evidence": ["E01", "E02"]}],
              "evidence": {"E01": {"excerpts": [["body", "早期"]]}, "E02": {"excerpts": [["body", "后期"]]}}}
    old, rows = old_bind(["CP01/E01", "CP01/E01", "CP07/E02"], packet, ["CP01"])
    assert not old
    assert [row["status"] for row in rows] == ["BOUND", "DUPLICATE", "TIME_OR_SCOPE_MISMATCH"]


def test_tb04_contract_002_raw_extra_e_citations_do_not_block_predecessor(out):
    patient = case()
    value = output()
    value["clinical_evidence"][0]["sources"] = ["资料 4"]
    sent = []

    def transport(_, payload):
        sent.append(payload)
        return reply(value)
    with Gateway({TEST_MODEL: ROUTE}, {}, sender=transport) as gateway:
        run = trajectory(patient, Job(patient.patient, TEST_MODEL, "D2", 1), out, gateway)
    assert len(sent) == 3
    assert run["status"] == "COMPLETE"
    assert all(row["excluded_wire_fields"] == [["clinical_evidence", 0, "sources"]] for row in run["checkpoints"])
    assert json.loads(run["checkpoints"][0]["raw"]) == value
    prior = json.loads(sent[1]["messages"][-2]["content"])
    assert prior["clinical_evidence"] == [{"fact": value["clinical_evidence"][0]["fact"], "change": "UNCERTAIN"}]


def test_tb04_review_003_swap_preserves_clinical_letter_terms():
    from .review import swap_labels

    assert swap_labels("候选 A 用 B 超和 Child-Pugh A 级，候选 B 复核 B 型肝炎。") == (
        "候选 B 用 B 超和 Child-Pugh A 级，候选 A 复核 B 型肝炎。"
    )


def test_tb04_privacy_001_discussion_projection_keeps_clinical_values():
    from datetime import date

    from .privacy import clean, verify_export

    values = {"name": {"赵小试"}, "address": set(), "identifier": set(), "phone": set()}
    raw = "赵小试，示例市人。2025-03-10 示范市人民医院 影像号：AB12345678。肿块26×22mm。"
    result = clean(raw, date(2025, 3, 8), values, {"示范市人民医院"})
    verify_export(result, values, {"示范市人民医院"})
    assert "赵小试" not in result and "AB12345678" not in result and "示例市人" not in result
    assert "[相对日+2]" in result and "26×22mm" in result


def test_tb04_privacy_002_prior_masking_keeps_partial_signatures_detectable():
    from datetime import date

    from .privacy import clean, identifiers, verify_export

    synthetic = case()
    body = json.loads(synthetic.turns[0]["user"])
    text = ("转出记录，演示市，家住样例小区。\n辅助检查（2025-03-10，样大二院演示分院）"
            "提示肿块26×22mm。\n [姓名已去标识化]/赵小试\n诊疗计划：复核既有检查。")
    body["history"][0]["documents"][0]["excerpts"][0]["text"] = text
    synthetic.turns[0]["user"] = compact(body)
    values, facilities = identifiers({"TEST-01": synthetic}, Path("/nonexistent"))
    excerpt = clean(text, date(2025, 3, 8), values, facilities)
    verify_export(excerpt, values, facilities)
    assert all(value not in excerpt for value in ("赵小试", "演示市", "样大二院演示分院", "2025-03-10"))
    assert clean("赵小试", None, values, facilities) == "[姓名已去标识化]"
    assert "26×22mm" in excerpt and "[相对日+2]" in excerpt
