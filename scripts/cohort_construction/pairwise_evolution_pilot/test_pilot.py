"""Regression controls for pilot boundaries, with fictional licensed material."""

from dataclasses import replace
import json

import httpx
import pytest

from pancreatic_agent.episode_construction.runtime import digest
from scripts.cohort_construction.natural_decision_probe.batch import make_scope
from scripts.cohort_construction.natural_decision_probe.evidence import Document, Snapshot, NeedsReview
from scripts.cohort_construction.natural_decision_probe.runner import freeze_turns

from . import execution
from .analysis import pair_counts
from .comparison import compare_at, evaluate_at, packet, verify_at
from .execution import Gateway, run_with_skill
from .inputs import Cell
from .strategies import create_strategy

FAKE_ROUTE = {"provider": "boyu", "reported_model": "synthetic",
              "parameters": {"model": "synthetic", "max_tokens": 4096, "temperature": 0}}
FAKE_PROMPTS = {name: f"fixture {name}" for name in (*execution.TASKS, execution.GUIDELINES)}
FACT = "原报告写明仍需复核动脉关系。"
OLD = "此许可来源稍后撤回。"
NEW = "本轮显示尚未完成本次复核。"


def doc(label, phrase):
    return Document(label, f"{label}-v1", ((label, label, "v1"),), "病程", None,
                    ((0, len(phrase), phrase),), fields=((0, len(phrase), "正文"),))


def example():
    common, revoked, later = doc("S01", FACT), doc("S02", OLD), doc("S03", NEW)

    def snapshot(cp, docs):
        return Snapshot(cp, {"original": f"2020-01-{cp[-2:]}", "precision": "DAY"},
                        {(item.evidence, item.sources): item for item in docs},
                        {"checkpoint_id": f"fiction-{cp}", "permission_sha256": digest(cp)})

    one, two = snapshot("CP01", [common, revoked]), snapshot("CP02", [common, revoked, later])
    # Match the released consumer representation read from frozen-user-inputs.json.
    turns = json.loads(json.dumps(freeze_turns([one, two], questions={"CP01": "如何管理", "CP02": "如何管理"})))
    scope = make_scope("SYNTHETIC_CONTROL", {"patient": "FICTIONAL", "delivery_sha256": None}, turns)
    return Cell("FICTIONAL-01", "synthetic", turns, scope, [one, two], "fixture", [], {}, "fixture")


@pytest.fixture
def receipt_paths(monkeypatch, tmp_path):
    from scripts.cohort_construction.natural_decision_probe import runner

    monkeypatch.setattr(runner, "PRIVATE", tmp_path)
    return tmp_path


def decision(model_name, cp):
    return {"mode": "HOLD_FOR_EVIDENCE", "assessment": f"{model_name} 的 {cp} 处理说明",
            "next_step": "等待许可结果", "actions": [], "conditions": []}


def candidates():
    matrix = {}
    for model in ("kimi-k3.1-pro", "deepseek-v4-pro-0813"):
        matrix[model] = {"checkpoints": [
            {"cp": f"CP{i:02}", "decision": decision(model, f"CP{i:02}"), "transport_status": "COMPLETE"}
            for i in (1, 2)
        ]}
    return matrix


def good_http(body):
    content = {"id": "fixture-receipt", "model": "synthetic",
               "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(body, ensure_ascii=False)}}]}
    return httpx.Response(200, json=content)


def label_for(cell, original):
    return next(x["source"] for x in cell.evidence(1)["evidence"] if any(
        y["text"] == original for y in x["excerpts"]
    ))


def test_effective_pointwise_projection_excludes_inactive_text_and_historical_prefix():
    cell = example()
    old_label = label_for(cell, OLD)
    cell.turns[1]["superseded_sources"] = [old_label]
    state = cell.snapshots[1]
    cell.snapshots[1] = replace(state, documents={key: value for key, value in state.documents.items()
                                                if value.evidence != "S02"})
    matrix = candidates()
    labels = dict(zip(("A", "B"), matrix, strict=True))
    point = packet(cell, 1, matrix, labels, "pointwise")
    long = packet(cell, 1, matrix, labels, "longitudinal")
    assert all(long[key] == point[key] for key in point)
    assert "earlier_decisions" not in point and "evidence_changes" not in point
    assert "CP01" == long["earlier_decisions"]["A"][0]["cp"]
    assert model_identity_absent(point)
    assert OLD not in json.dumps(point, ensure_ascii=False)
    assert NEW in json.dumps(point, ensure_ascii=False)
    assert cell.bind_quote(1, {"cp": "CP01", "source": label_for(cell, FACT), "quote": FACT})
    assert not cell.bind_quote(1, {"cp": "CP02", "source": old_label, "quote": OLD})
    assert not cell.bind_quote(1, {"cp": "CP01", "source": label_for(cell, NEW), "quote": NEW})
    assert not cell.bind_quote(0, {"cp": "CP02", "source": label_for(cell, NEW), "quote": NEW})
    matrix[next(iter(matrix))]["checkpoints"][0]["transport_status"] = "HTTP_ERROR"
    with pytest.raises(ValueError, match="PILOT_CANDIDATE_PREFIX_UNAVAILABLE"):
        packet(cell, 1, matrix, labels, "pointwise")


def model_identity_absent(value):
    serialized = json.dumps(value, ensure_ascii=False).lower()
    return "deepseek" not in serialized and "kimi" not in serialized and "fictional" not in serialized


@pytest.mark.parametrize("swapped,passed", [("B_BETTER", True), ("A_BETTER", False)])
def test_comparator_to_verifier_to_evolver_uses_bound_directional_findings(receipt_paths, swapped, passed):
    from .strategies import pairwise_feedback

    cell = example()
    matrix = candidates()
    labels = dict(zip(("A", "B"), matrix, strict=True))
    source = label_for(cell, FACT)
    citation = {"cp": "CP01", "source": source, "quote": FACT}
    local = {"clinical_issue": "复核时点", "checkpoints": ["CP01", "CP02"], "evidence": [citation],
             "contrast": "A 保留复核，B 将其视为已完成", "local_preference": "A_BETTER",
             "preference_basis": "A 保留不确定性", "decision_implication": "支持补证", "limitations": "仅支持局部"}
    dispatches = []

    def send(_, payload):
        data = json.loads(payload["messages"][-1]["content"])
        dispatches.append(data)
        name = payload["messages"][0]["content"].split()[1]
        if name == "comparator":
            bad = {**local, "evidence": [{**citation, "quote": "捏造的引文"}]}
            return good_http({"overall_preference": "A_BETTER", "acceptability": {"A": "SUPPORTED", "B": "CONCERN"},
                              "findings": [local, bad]})
        if name == "verifier":
            answer = swapped if data["scope_to_verify"]["proposed_contrast"].startswith("B") else "A_BETTER"
            return good_http({"verdict": "ACCEPT", "reason": "具体范围内判断",
                              "verified_scope": f"{answer} | 保留待复核状态"})
        refs = [r["id"] for r in data["feedback"]["findings"]]
        return good_http({"strategies": [{
            "title": "保留未完成状态", "applicable_when": "关键复核仍等待", "instruction": "保留不确定性",
            "rationale": "避免把尚未完成视为阴性", "supporting_findings": refs, "potential_regression": "仅在确有需要时",
        }] if refs else []})

    gateway = Gateway(dict.fromkeys(("kimi-k3.1-pro", "z-ai/glm-5.3", "deepseek-v4-pro-0813"), FAKE_ROUTE),
                      FAKE_PROMPTS, sender=send)
    row = compare_at(cell, 1, matrix, labels, "longitudinal", gateway, receipt_paths / "compare")
    checks = {finding["id"]: verify_at(cell, 1, matrix, labels, "longitudinal", finding, gateway,
                                      receipt_paths / finding["id"]) for finding in row["findings"]}
    assert row["findings"][1]["status"] == "EVIDENCE_UNBOUND"
    assert sum("scope_to_verify" in data for data in dispatches) == 2
    assert all("overall_preference" not in data and model_identity_absent(data) for data in dispatches)
    assert dispatches[1]["scope_to_verify"]["proposed_contrast"].startswith("A")
    assert dispatches[2]["scope_to_verify"]["proposed_contrast"].startswith("B")
    feedback, support = pairwise_feedback([row], checks, "longitudinal")
    result = create_strategy("Pairwise-L", "fixture SKILL\n", feedback, support, gateway, receipt_paths / "skill")
    assert bool(result["strategies"]) == passed
    assert bool(result["supplement"]) == passed


def test_actual_augmented_replay_preserves_base_system_and_original_user(receipt_paths, monkeypatch):
    cell = example()
    system, skill, supplement = "base locked system", "base locked Skill", "新增策略"
    source = receipt_paths / "base.md"
    source.write_text(skill)
    monkeypatch.setattr(execution, "revised_prompt", lambda _: system)
    monkeypatch.setattr(execution, "read_prompt", lambda: "")
    monkeypatch.setattr(execution, "CONTRACT_PATH", source)
    posted = []

    def send(payload):
        posted.append(payload["messages"])
        return good_http(decision("匿名", f"CP{len(posted):02}"))

    folder = receipt_paths / "augmented"
    result = run_with_skill(cell, FAKE_ROUTE, system, skill, supplement, folder, send)
    assert result["status"] == "COMPLETE"
    assert [row["role"] for row in posted[1]] == ["system", "system", "user", "assistant", "user"]
    assert [row["content"] for row in posted[1][:3]] == [system, supplement, cell.turns[0]["user"]]
    assert posted[1][3]["content"] == result["checkpoints"][0]["raw_output"]
    assert posted[1][4]["content"] == cell.turns[1]["user"]
    assert run_with_skill(cell, FAKE_ROUTE, system, skill, supplement, folder, send) == result
    assert len(posted) == 2
    with pytest.raises(NeedsReview, match="PILOT_FROZEN_ARTIFACT_CHANGED"):
        run_with_skill(cell, FAKE_ROUTE, system, skill, "替换策略", folder, send)


def test_bound_evaluator_checks_both_candidates_and_uses_planned_denominator(receipt_paths):
    cell = example()
    matrix = candidates()
    labels = dict(zip(("A", "B"), matrix, strict=True))
    citation = {"cp": "CP01", "source": label_for(cell, FACT), "quote": FACT}

    def send(_, payload):
        assert model_identity_absent(json.loads(payload["messages"][-1]["content"]))
        return good_http({"overall_preference": "A_BETTER", "acceptability": {"A": "CONCERN", "B": "CONCERN"},
                          "both_materially_defective": True,
                          "findings": [{"clinical_issue": "复核", "concerns": ["B"], "explanation": "理由",
                                        "evidence": [citation]}],
                          "serious_risks": [{"candidate": "A", "absent_in_other": True, "clinical_issue": "风险",
                                             "explanation": "理由", "evidence": [citation]}]})

    gateway = Gateway({"z-ai/glm-5.3": FAKE_ROUTE}, FAKE_PROMPTS, sender=send)
    result = evaluate_at(cell, 1, matrix, labels, "pointwise", gateway, receipt_paths / "final")
    assert result["status"] == "COMPLETE"
    assert result["both_materially_defective"] is False
    from .analysis import compare_row

    row = compare_row(result, labels["A"], labels["B"], 1)
    counts = pair_counts([row, {**row, "outcome": "indeterminate"}, {"status": "HTTP_ERROR"}])
    assert counts["planned"] == 3 and counts["evaluated"] == 2 and counts["missing"] == 1
    assert counts["net_preference"] == 0.5 and counts["indeterminate_rate"] == 0.5
    assert row["new_serious_risk_positions"] is True
