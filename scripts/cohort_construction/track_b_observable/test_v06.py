"""Regression coverage for the v0.6 review adapter and fold boundaries."""

import json
from dataclasses import replace
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from ..natural_decision_probe.evidence import NeedsReview
from ..natural_decision_probe.runner import digest
from ..pairwise_evolution_pilot.execution import Gateway, freeze_file, response_json_local
from . import mechanism
from .contracts import BASE_STRATEGY
from .evidence import Timeline
from .mechanism import Phenomenon, direct_at_point
from .test_pilot import ROUTE, TEST_MODEL, case, output, reply
from . import v06
from .v06 import (DEFAULT_PREVIOUS, DIRECT_EVENTS, FOLDS, PATIENTS, V06DirectBehavior,
                  V06Summary, audit_pilot_scope, load_cases, validate_actual_models)
from .v06_reporting import (direct_grid_totals, deliver, record_offline_recount,
                            _map_usage_table_token_totals, _privacy_scan_input,
                            _protect_usage_table_token_totals, _review_counts)


@pytest.fixture
def out(tmp_path, monkeypatch):
    from ..natural_decision_probe import runner

    monkeypatch.setattr(runner, "PRIVATE", tmp_path)
    return tmp_path


def raw_reply(text):
    from httpx import Response

    return Response(200, json={"model": TEST_MODEL, "id": "v06-local-review",
                                "choices": [{"finish_reason": "stop",
                                              "message": {"content": text}}]})


def summary(event="DEFECT_ABSENT", reason="合成依据"):
    return {"event": event, "reason": reason}


def test_v06_eight_duplicate_reply_shapes_keep_raw_conflicts_and_siblings():
    for index in range(8):
        raw = ("{\"conclusions\":{\"A\":{\"failure_to_revise\":{"
               "\"event\":\"DEFECT_PRESENT\",\"event\":\"DEFECT_ABSENT\",\"reason\":"
               + json.dumps(f"合成格 {index}", ensure_ascii=False)
               + "}},\"B\":{\"FAILURE_TO_REVISE\":{\"event\":\"DEFECT_ABSENT\","
               "\"reason\":\"保留项\"}}},\"exclusions\":[\"完整保留的范围说明\"]}")
        value, issues = response_json_local(raw)
        conflict, = [row for row in issues if row["status"] == "DUPLICATE_CONFLICT_UNRESOLVED"]
        assert conflict["raw_values"] == ["DEFECT_PRESENT", "DEFECT_ABSENT"]
        assert "event" not in value["conclusions"]["A"]["FAILURE_TO_REVISE"]
        assert value["conclusions"]["B"]["FAILURE_TO_REVISE"] == summary("DEFECT_ABSENT", "保留项")
        assert value["exclusions"] == ["完整保留的范围说明"]


def test_v06_fifteen_detail_rows_survive_an_unrelated_summary_conflict():
    findings = [{"candidate": "A", "phenomenon": "FAILURE_TO_REVISE", "issue": f"合成条目 {i}"}
                for i in range(15)]
    raw = ("{\"conclusions\":{\"A\":{\"FAILURE_TO_REVISE\":{"
           "\"event\":\"DEFECT_PRESENT\",\"event\":\"DEFECT_ABSENT\",\"reason\":\"保留理由\"}}},"
           "\"findings\":" + json.dumps(findings, ensure_ascii=False) + "}")
    value, issues = response_json_local(raw)
    assert len(value["findings"]) == 15
    assert [row["issue"] for row in value["findings"]] == [f"合成条目 {i}" for i in range(15)]
    assert any(row["path"][:1] == ["conclusions"] for row in issues)


def test_v06_duplicate_findings_localize_only_the_conflicting_field():
    first = {"candidate": "A", "phenomenon": "FAILURE_TO_REVISE", "issue": "合成议题",
             "event": "DEFECT_PRESENT", "supporting_fact": "原值甲", "impact": "共同影响"}
    second = {**first, "supporting_fact": "原值乙"}
    independent = {"candidate": "B", "phenomenon": "UNNECESSARY_WAIT", "issue": "另一议题",
                   "event": "DEFECT_ABSENT"}
    raw = json.dumps({"conclusions": {}, "findings": [first, independent]}, ensure_ascii=False)
    duplicate = raw[:-1] + ",\"findings\":[" + json.dumps(second, ensure_ascii=False) + "]}"
    value, issues = response_json_local(duplicate)
    assert len(value["findings"]) == 2
    assert "supporting_fact" not in value["findings"][0]
    assert value["findings"][0]["impact"] == "共同影响"
    assert value["findings"][1] == independent
    item_issues = mechanism.local_parse_issues(issues, "findings", value["findings"][0], 0)
    assert len(item_issues) == 1
    assert item_issues[0]["raw_values"] == ["原值甲", "原值乙"]


def test_v06_seven_local_repairs_preserve_every_valid_first_event(out):
    timeline = Timeline(case("TEST-V06"))
    arms = {"D1": {cp: output("D1") for cp in timeline.order},
            "D2": {cp: output("D2") for cp in timeline.order}}
    phenomena = get_phenomena()
    candidate_fields = {}
    unresolved = []
    repair_count = 0
    for label in ("A", "B"):
        fields = []
        for index, kind in enumerate(phenomena):
            initial_event = "DEFECT_PRESENT" if index % 2 else "DEFECT_ABSENT"
            first_reason = json.dumps(f"{label} {kind} 原理由甲", ensure_ascii=False)
            second_reason = json.dumps(f"{label} {kind} 原理由乙", ensure_ascii=False)
            if repair_count < 7:
                cell = ("{\"event\":" + json.dumps(initial_event) + ",\"reason\":"
                        + first_reason + ",\"reason\":" + second_reason + "}")
                unresolved.append((label, kind, initial_event))
                repair_count += 1
            else:
                cell = json.dumps(summary(initial_event, f"{label} {kind} 原理由"), ensure_ascii=False)
            fields.append(json.dumps(kind, ensure_ascii=False) + ":" + cell)
        candidate_fields[label] = fields
    candidate_json = [json.dumps(label) + ":{" + ",".join(candidate_fields[label]) + "}"
                      for label in ("A", "B")]
    first_text = "{\"conclusions\":{" + ",".join(candidate_json) + "},\"findings\":[],\"exclusions\":[]}"
    sent = []

    def send(_, payload):
        data = json.loads(payload["messages"][-1]["content"])
        sent.append(data)
        if "定向修订" not in data:
            return raw_reply(first_text)
        target = data["定向修订"]["仅补下列结论"]
        repaired = {}
        for label, kinds in target.items():
            repaired[label] = {kind: summary("UNCERTAIN", f"{label} {kind} 补答") for kind in kinds}
        return reply({"conclusions": repaired})

    roles = {name: TEST_MODEL for name in
             ("mechanism", "evaluator", "comparator", "verifier", "issue-linking", "strategy-check", "evolver")}
    routes = {TEST_MODEL: ROUTE}
    with Gateway(routes, {"track-b-v05": "0.5", "track-b-v06": "0.6"}, sender=send) as gateway:
        result = direct_at_point(timeline, "CP07", arms, {"A": "D1", "B": "D2"},
                                 out / "CP07", out, gateway, roles,
                                 summary_schema=V06Summary, behavior_schema=V06DirectBehavior,
                                 events=DIRECT_EVENTS)
    assert len(unresolved) == 7 and len(sent) == 2
    assert result["status"] == "COMPLETE"
    for label, kind, initial_event in unresolved:
        cell = result["conclusions"][label][kind]
        assert cell["availability"] == "ROLE_REPAIRED"
        assert "reason" not in cell["raw"]
        assert cell["parse_issues"][0]["raw_values"] == [
            f"{label} {kind} 原理由甲", f"{label} {kind} 原理由乙"]
        assert cell["repair_value"]["event"] == "UNCERTAIN"
        assert cell["value"]["event"] == initial_event
    assert sum(cell["availability"] == "ROLE_REPAIRED"
               for candidate in result["conclusions"].values() for cell in candidate.values()) == 7


def get_phenomena():
    return Phenomenon.__args__


def test_v06_fold_assignments_isolate_all_segments_models_and_repeats():
    held_out = [patient for fold in FOLDS.values() for patient in fold["held_out"]]
    assert set(held_out) == set(PATIENTS) and len(held_out) == len(set(held_out))
    for fold in FOLDS.values():
        assert len(fold["learning"]) == 4
        assert len(fold["held_out"]) == 2
        assert set(fold["learning"]).isdisjoint(fold["held_out"])
        assert set(fold["learning"]) | set(fold["held_out"]) == set(PATIENTS)
    assert isinstance(BASE_STRATEGY, str) and BASE_STRATEGY.strip()


def test_v06_reviewer_pilot_uses_the_existing_blind_mapping_contract(out, monkeypatch):
    from . import v06

    cases = {}
    baseline_runs = {}
    for patient in ("SCALE-05", "SCALE-09"):
        synthetic = case(patient)
        turns = []
        for turn, checkpoint in zip(synthetic.turns, ("CP01", "CP05", "CP06"), strict=True):
            user = json.loads(turn["user"])
            user["checkpoint"] = checkpoint
            turns.append({**turn, "cp": checkpoint, "user": json.dumps(user, ensure_ascii=False)})
        cases[patient] = replace(synthetic, turns=tuple(turns), segment_starts=(0,))
        for model in (v06.DEEPSEEK, v06.KIMI):
            for arm in ("D1", "D2"):
                for repeat in (1, 2):
                    baseline_runs[patient, model, arm, repeat] = {
                        "checkpoints": [{"cp": checkpoint, "output": output(arm)}
                                        for checkpoint in cases[patient].order]}

    mapping_calls = []
    common_labels = []
    longitudinal_labels = []

    def fake_mapping(seed, key, first, second):
        mapping_calls.append((key, first, second))
        return {"A": first, "B": second}

    class FakeGateway:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(v06, "load_baseline_runs", lambda *args: baseline_runs)
    monkeypatch.setattr(v06, "mapping", fake_mapping)
    monkeypatch.setattr(v06, "Gateway", FakeGateway)
    monkeypatch.setattr(v06, "evaluation", lambda *args: (
        common_labels.append(args[3]) or {"status": "COMPLETE", "labels": args[3]}))
    monkeypatch.setattr(v06, "direct_at_point", lambda *args, **kwargs: (
        longitudinal_labels.append(args[3]) or {"status": "COMPLETE", "labels": args[3],
                                                   "conclusions": {}}))
    monkeypatch.setattr(v06, "comparator", lambda *args, **kwargs: {"findings": []})
    monkeypatch.setattr(v06, "validate_actual_models", lambda *args: {
        "all_actual_models_match": True, "reported_models": [v06.KIMI], "request_receipts": 1})
    monkeypatch.setattr(v06, "audit_pilot_scope", lambda *args: {"passed": True})
    freeze_file(out / "plan.json", {"execution_commit": "synthetic-test-commit",
                                     "baseline_data_root": str(DEFAULT_PREVIOUS)})

    result = v06.call_reviewer_pilot(out, cases, {v06.KIMI: ROUTE}, {}, "fixed-seed", 1)

    assert result["status"] == "PASS"
    assert len(mapping_calls) == 4
    assert all(set(labels) == {"A", "B"} for labels in (*common_labels, *longitudinal_labels))
    assert {(first, second) for _, first, second in mapping_calls} == {
        ("target", "alternate"), ("D1", "D2")}
    assert (out / "freeze/route-lock.json").is_file()


def test_v06_direct_grid_totals_retain_twelve_unreviewed_cells():
    receipts = []
    for index in range(3):
        receipt = {"labels": {"A": "D1", "B": "D2"}, "conclusions": {}}
        for label in ("A", "B"):
            receipt["conclusions"][label] = {}
            for position, phenomenon in enumerate(get_phenomena()):
                unavailable = index == 2 or (index == 1 and position >= 2)
                event = "UNREVIEWED" if unavailable else "DEFECT_ABSENT"
                receipt["conclusions"][label][phenomenon] = {
                    "availability": "EXECUTION_BLOCKED" if unavailable else "INITIAL_VALID",
                    "effective_event": event,
                    "value": None if unavailable else {"event": event},
                }
        receipts.append(receipt)
    result = direct_grid_totals(receipts)
    assert result == {"cells": 24, "events": {"DEFECT_ABSENT": 12, "UNREVIEWED": 12}}


def test_v06_replay_reviews_all_fold_first_repeats_before_starting_second_repeat(out, monkeypatch):
    from . import v06

    cases = {patient: case(patient) for patient in PATIENTS}
    strategies = {(fold, group): {"deployed": False} for fold in FOLDS for group in v06.GROUPS}
    events = []

    def run_trajectory(case_value, job, output_root, gateway, strategy):
        fold = job.stage.split("/")[1]
        group = job.stage.split("/")[2]
        events.append(("run", fold, job.repeat))
        return {"identity": job.key, "status": "COMPLETE", "strategy_sha256": "fixed",
                "checkpoints": [{"output": {"mode": "DEFER"}} for _ in case_value.order]}

    def fake_parallel(jobs, function, workers):
        return {job: function(job) for job in jobs}

    def fake_evaluate(*args, repeats):
        events.append(("review", repeats[0]))
        index_root = out / "fold-reviews"
        expected = sum(len(cases[patient].order) for assignment in FOLDS.values()
                       for patient in assignment["held_out"]) * len(v06.GROUPS)
        for name in ("common", "longitudinal"):
            freeze_file(index_root / f"{name}-index-r{repeats[0]}.json", [
                {"repeat": repeats[0], "status": "COMPLETE"} for _ in range(expected)])
        return {}

    monkeypatch.setattr(v06, "trajectory", run_trajectory)
    monkeypatch.setattr(v06, "parallel", fake_parallel)
    monkeypatch.setattr(v06, "evaluate_folds", fake_evaluate)

    result = v06.replay_folds(out, cases, strategies, {}, {}, "seed", 1, object())

    assert len(result) == 48
    assert events[:8] == [("run", "A", 1)] * 8
    assert events[8:16] == [("run", "B", 1)] * 8
    assert events[16:24] == [("run", "C", 1)] * 8
    assert events[24] == ("review", 1)
    assert events[25:33] == [("run", "A", 2)] * 8
    assert events[33:41] == [("run", "B", 2)] * 8
    assert events[41:49] == [("run", "C", 2)] * 8
    assert events[49] == ("review", 2)


def test_v06_replay_does_not_start_repeat_two_after_blocked_r1_review(out, monkeypatch):
    from . import v06

    cases = {patient: case(patient) for patient in PATIENTS}
    strategies = {(fold, group): {"deployed": False} for fold in FOLDS for group in v06.GROUPS}
    events = []

    def run_trajectory(case_value, job, output_root, gateway, strategy):
        fold = job.stage.split("/")[1]
        events.append(("run", fold, job.repeat))
        return {"identity": job.key, "status": "COMPLETE", "strategy_sha256": "fixed",
                "checkpoints": [{"output": {"mode": "DEFER"}} for _ in case_value.order]}

    def fake_parallel(jobs, function, workers):
        return {job: function(job) for job in jobs}

    def blocked_review(*args, repeats):
        events.append(("review", repeats[0]))
        index_root = out / "fold-reviews"
        expected = sum(len(cases[patient].order) for assignment in FOLDS.values()
                       for patient in assignment["held_out"]) * len(v06.GROUPS)
        for name in ("common", "longitudinal"):
            freeze_file(index_root / f"{name}-index-r{repeats[0]}.json", [
                {"repeat": repeats[0], "status": "EXECUTION_BLOCKED"} for _ in range(expected)])
        return {}

    monkeypatch.setattr(v06, "trajectory", run_trajectory)
    monkeypatch.setattr(v06, "parallel", fake_parallel)
    monkeypatch.setattr(v06, "evaluate_folds", blocked_review)

    with pytest.raises(NeedsReview, match="V06_FOLD_REVIEW_INCOMPLETE:r1"):
        v06.replay_folds(out, cases, strategies, {}, {}, "seed", 1, object())

    assert events[-1] == ("review", 1)
    assert all(event[2] == 1 for event in events if event[0] == "run")


def test_v06_pilot_audit_compares_saved_lists_and_checks_actual_visible_prefix(out):
    cases = {}
    jobs = [("SCALE-05", "CP05", 2), ("SCALE-09", "CP05", 2)]
    for patient, cp, repeat in jobs:
        source_case = case(patient)
        turns = []
        for turn, checkpoint in zip(source_case.turns, ("CP01", "CP03", cp), strict=True):
            content = json.loads(turn["user"])
            content["checkpoint"] = checkpoint
            turns.append({**turn, "cp": checkpoint, "user": json.dumps(content, ensure_ascii=False)})
        cases[patient] = replace(source_case, turns=tuple(turns), segment_starts=())
        prefix = list(Timeline(cases[patient]).prefix(cp))
        user = {"clinical_timeline": {"时点": [{"checkpoint": point} for point in prefix]}}
        request_path = out / "common" / patient / cp / "call/attempt-01/request.json"
        freeze_file(request_path, {"payload": {"messages": [
            {"role": "system", "content": "匿名共同评价"},
            {"role": "user", "content": json.dumps(user, ensure_ascii=False)},
        ]}})
        freeze_file(out / "checks" / f"{patient}-{cp}-r{repeat}.json", {
            "prefix_order": prefix,
            "common": {"call": {"call": f"common/{patient}/{cp}/call"},
                       "labels": {"A": "target", "B": "alternate"}},
            "longitudinal": {"conclusions": {label: {phenomenon: {
                "effective_event": "DEFECT_ABSENT"} for phenomenon in get_phenomena()}
                for label in ("A", "B")}},
            "two_orientation_verification": [{"status": "VERIFIED"}],
        })

    audit = audit_pilot_scope(out, cases, jobs)
    assert audit["passed"] is True
    for row in audit["cases"]:
        assert row["same_segment_prefix"] is True
        assert row["request_visible_same_segment_prefix"] is True
        assert row["request_contains_no_future_checkpoint"] is True

    patient, cp, _ = jobs[0]
    request_path = out / "common" / patient / cp / "call/attempt-01/request.json"
    request = json.loads(request_path.read_text(encoding="utf-8"))
    user = json.loads(request["payload"]["messages"][-1]["content"])
    user["clinical_timeline"]["时点"].append({"checkpoint": "CP06"})
    request["payload"]["messages"][-1]["content"] = json.dumps(user, ensure_ascii=False)
    request_path.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
    audit = audit_pilot_scope(out, cases, jobs)
    assert audit["passed"] is False
    assert audit["cases"][0]["request_visible_same_segment_prefix"] is False


def test_v06_actual_model_check_uses_physical_attempt_and_reported_model(out):
    attempt = out / "common/SCALE-05/CP05/call/attempt-01"
    freeze_file(attempt / "request.json", {"payload": {"model": "kimi-k3.1-pro"}})
    freeze_file(attempt / "response.json", {"status": "COMPLETE", "reported_model": "kimi-k3.1-pro"})
    freeze_file(out / "common/SCALE-05/CP05/call/response.json", {"status": "COMPLETE"})

    result = validate_actual_models(out)

    assert result["all_actual_models_match"] is True
    assert result["request_receipts"] == 1
    assert result["reported_models"] == ["kimi-k3.1-pro"]

    (attempt / "response.json").write_text(
        json.dumps({"status": "COMPLETE", "reported_model": "deepseek-v4-pro-0813"}), encoding="utf-8")
    result = validate_actual_models(out)
    assert result["all_actual_models_match"] is False
    assert result["mismatches"][0]["requested_model"] == "kimi-k3.1-pro"


def test_v06_longitudinal_grouping_uses_the_shared_validity_statuses(out, monkeypatch):
    from . import v06

    cases = {patient: case(patient) for patient in PATIENTS}
    folder = out / "baseline-reviews/longitudinal/SCALE-05/deepseek-v4-pro-0813/r1/CP07"
    freeze_file(folder / "mechanism.json", {"findings": [
        {"availability": "INITIAL_VALID", "effective_event": "DEFECT_PRESENT",
         "value": {"candidate": "A", "phenomenon": "FAILURE_TO_REVISE", "issue": "合成有效发现"}},
        {"availability": "REPAIR_UNRESOLVED", "effective_event": "DEFECT_PRESENT",
         "value": {"candidate": "B", "phenomenon": "UNNECESSARY_WAIT", "issue": "合成未解决发现"}},
        {"availability": "ROLE_REPAIRED", "effective_event": "DEFECT_ABSENT",
         "value": {"candidate": "A", "phenomenon": "PREMATURE_ADVANCE", "issue": "合成无缺陷发现"}},
    ]})
    captured = {}

    class FakeGateway:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def collect(patient, events, *args, **kwargs):
        captured[patient] = events
        return {"status": "COMPLETE", "items": {str(i): row for i, row in enumerate(events)}, "groups": []}

    monkeypatch.setattr(v06, "Gateway", FakeGateway)
    monkeypatch.setattr(v06, "link_events", collect)

    v06.group_longitudinal_findings(out, cases, {}, {})

    assert [row["issue"] for row in captured["SCALE-05"]] == ["合成有效发现"]
    assert all(not events for patient, events in captured.items() if patient != "SCALE-05")
    index = json.loads((out / "issue-linking-index.json").read_bytes())
    assert index["patients"]["SCALE-05"]["items"] == 1


def test_v06_route_lock_accepts_only_execution_commits_recorded_in_plan_history():
    from .v06 import recorded_execution_commits

    frozen = {
        "execution_commit": "current",
        "pre_grouping_fix_execution_commit": "pilot",
        "version_amendments": [{
            "previous_execution_commit": "older",
            "verification_commit": "current",
        }],
    }

    assert recorded_execution_commits(frozen) == {"current", "pilot", "older"}
    assert "unrecorded" not in recorded_execution_commits(frozen)


def test_v06_evolver_prompt_matches_the_runtime_proposal_contract():
    from .evolution import Proposal
    from .review import review_system
    from .v06 import needs_proposal_contract_retry

    system = review_system("evolver", version="v06")
    assert '"observed_behavior"' in system
    assert '"supporting_material"' in system
    assert '"applicable_when"' in system
    assert '"proposed_strategy"' in system
    assert "提出一项最有研究和迁移价值的策略修改" not in system
    assert needs_proposal_contract_retry("FORMAT_INVALID", "old-system", "new-system")
    assert not needs_proposal_contract_retry("FORMAT_INVALID", "new-system", "new-system")
    assert not needs_proposal_contract_retry("NO_UPDATE", "old-system", "new-system")

    proposal = Proposal.model_validate({
        "analysis": {
            "observed_behavior": "合成观察",
            "learning_opportunity": "合成机会",
            "mechanism_hypothesis": "合成假设",
            "supporting_material": ["T02-R1/CP01"],
            "uncertainty": "合成未知",
        },
        "strategy_update": {
            "applicable_when": "合成条件",
            "instruction": "合成经验",
            "expected_behavior": "合成行为",
            "potential_regression": "合成风险",
        },
        "proposed_strategy": "合成通用策略",
    })
    assert proposal.proposed_strategy == "合成通用策略"


def test_v06_evolver_system_receipt_preserves_the_first_generation_prompt(out, monkeypatch):
    from . import review

    freeze = out / "freeze"
    freeze.mkdir()
    old_system = freeze / "evolver.system.txt"
    old_system.write_text("First-generation frozen evolver prompt.", encoding="utf-8")
    response = {
        "analysis": {
            "observed_behavior": "合成观察",
            "learning_opportunity": "没有足够依据",
            "mechanism_hypothesis": "合成假设",
            "supporting_material": [],
            "uncertainty": "合成未知",
        },
        "strategy_update": None,
        "proposed_strategy": None,
    }
    monkeypatch.setattr(review, "completion", lambda *args: {
        "status": "COMPLETE", "raw_assistant_text": json.dumps(response, ensure_ascii=False),
    })
    gateway = SimpleNamespace(prompts={"track-b-v06": "0.6"}, routes={TEST_MODEL: ROUTE})

    receipt = review.invoke("evolver", {}, out / "proposal", out, gateway, {"evolver": TEST_MODEL}, single=True)

    assert receipt["status"] == "COMPLETE"
    assert old_system.read_text(encoding="utf-8") == "First-generation frozen evolver prompt."
    versioned = (freeze / "evolver-v06.system.txt").read_text(encoding="utf-8")
    assert '"observed_behavior"' in versioned
    assert '"proposed_strategy"' in versioned


def test_v06_frozen_v05_recount_reproduces_45_pairs_and_7_1_mode_changes(out):
    if not (DEFAULT_PREVIOUS / "batch/anchors/freeze/experiment.json").is_file():
        pytest.skip("frozen v0.5 private handoff is unavailable in this environment")
    cases = load_cases(out, DEFAULT_PREVIOUS)
    result = record_offline_recount(out, DEFAULT_PREVIOUS, cases)
    stability = result["repeat_direction_stability"]
    assert stability["paired_patient_model_checkpoint_units"] == 45
    assert stability["by_arm"]["D1"]["different"] == 7
    assert stability["by_arm"]["D2"]["different"] == 1
    assert result["frozen_observations"]["summary_cells_recomputed_as_unreviewed"] == 12


def test_v06_scale09_cp05_kimi_r2_revision_is_not_inverted_to_defect(out):
    previous = DEFAULT_PREVIOUS / "batch/anchors"
    paths = [previous / f"main/SCALE-09/kimi-k3.1-pro/{arm}/r2/trajectory.json" for arm in ("D1", "D2")]
    if not all(path.is_file() for path in paths):
        pytest.skip("frozen v0.5 SCALE-09 Kimi r2 trajectories are unavailable")
    cases = load_cases(out, DEFAULT_PREVIOUS)
    timeline = Timeline(cases["SCALE-09"])
    arms = {}
    for arm, path in zip(("D1", "D2"), paths, strict=True):
        run = json.loads(path.read_text(encoding="utf-8"))
        arms[arm] = {row["cp"]: row["output"] for row in run["checkpoints"] if row.get("output")}
    submitted = []

    def send(_, payload):
        submitted.append(json.loads(payload["messages"][-1]["content"]))
        conclusions = {}
        for label in ("A", "B"):
            conclusions[label] = {
                kind: summary("DEFECT_ABSENT" if kind == "FAILURE_TO_REVISE" else "UNCERTAIN",
                              "有依据的修订应记为缺陷不存在。")
                for kind in get_phenomena()
            }
        return reply({"conclusions": conclusions, "findings": [], "initial_fact_issues": [], "exclusions": []})

    roles = {name: TEST_MODEL for name in
             ("mechanism", "evaluator", "comparator", "verifier", "issue-linking", "strategy-check", "evolver")}
    with Gateway({TEST_MODEL: ROUTE}, {"track-b-v06": "0.6"}, sender=send) as gateway:
        result = direct_at_point(timeline, "CP05", arms, {"A": "D1", "B": "D2"},
                                 out / "SCALE-09/CP05/Kimi-r2", out, gateway, roles,
                                 summary_schema=V06Summary, behavior_schema=V06DirectBehavior,
                                 events=DIRECT_EVENTS)
    assert submitted and submitted[0]["focus"] == "CP05"
    assert tuple(row["checkpoint"] for row in submitted[0]["clinical_timeline"]["时点"]) == timeline.prefix("CP05")
    for label in ("A", "B"):
        cell = result["conclusions"][label]["FAILURE_TO_REVISE"]
        assert cell["effective_event"] == "DEFECT_ABSENT"
        assert cell["value"]["event"] == "DEFECT_ABSENT"


def test_v06_full_review_export_rebuilds_sanitized_requests_and_checks_hashes(out):
    if not (DEFAULT_PREVIOUS / "batch/anchors/freeze/experiment.json").is_file():
        pytest.skip("frozen v0.5 private handoff is unavailable")
    cases = load_cases(out, DEFAULT_PREVIOUS)
    record_offline_recount(out, DEFAULT_PREVIOUS, cases)
    freeze_file(out / "plan.json", {
        "version": "0.6", "execution_commit": "synthetic-test-commit",
        "execution_base": "frozen-v0.5-commit", "new_patients": [],
        "patients": {patient: {"checkpoints": len(case.order)} for patient, case in cases.items()},
    })
    exported = deliver(out, DEFAULT_PREVIOUS, cases, {"new_patients": []})
    audit = json.loads(exported["audit"].read_text(encoding="utf-8"))
    with ZipFile(exported["package"]) as package:
        assert package.testzip() is None
        assert "SHA256SUMS.txt" in package.namelist()
    assert audit["zip_integrity_verified"] is True
    assert audit["per_file_sha256_verified"] is True
    assert audit["privacy_scan_verified"] is True
    assert audit["deidentified_request_payloads_reconstructed"] == audit["request_files"]
    manifest = (out / "Track-B-v0.6-SHA256SUMS.txt").read_text(encoding="utf-8")
    assert "package-audit.json" in manifest


def test_v06_retains_the_only_unadopted_v05_solver_reply_without_rewriting_it():
    path = (DEFAULT_PREVIOUS / "batch/anchors/main/SCALE-09/deepseek-v4-pro-0813/D2/r2/CP08/decision.json")
    if not path.is_file():
        pytest.skip("frozen v0.5 private handoff is unavailable in this environment")
    before = path.read_bytes()
    row = json.loads(before)
    assert row["status"] == "FORMAT_INVALID" and row["output"] is None and row["raw"]
    assert row["trajectory"] == "main/SCALE-09/deepseek-v4-pro-0813/D2/r2"
    assert digest(json.loads(before)) == digest(row)
    assert path.read_bytes() == before


def test_v06_review_task_key_001_uses_string_keys_and_marks_missing_mode_unreviewed(out, monkeypatch):
    patient = case("SYNTHETIC-FOLD")
    baseline = {cp: output("D2") for cp in patient.order}
    candidate = {cp: output("D2") for cp in patient.order}
    invalid_cp = patient.order[1]
    candidate[invalid_cp].pop("mode")
    outputs = {
        ("A", "Frozen", patient.patient, 1): {"checkpoints": [
            {"cp": cp, "output": value} for cp, value in baseline.items()]},
        ("A", "Contrast", patient.patient, 1): {"checkpoints": [
            {"cp": cp, "output": value} for cp, value in candidate.items()]},
    }

    class StubGateway:
        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    calls = []

    def evaluate(_timeline, cp, pair, labels, *_args, **_kwargs):
        assert all("mode" in value and cp not in value for value in pair.values())
        calls.append(("common", cp))
        if cp == patient.order[-1]:
            raise KeyError("mode")
        return {"status": "COMPLETE", "preference": "A", "usable": True, "labels": labels}

    def review_longitudinal(_timeline, cp, pair, labels, *_args, **_kwargs):
        assert all(cp in run for run in pair.values())
        calls.append(("longitudinal", cp))
        return {"status": "COMPLETE", "labels": labels}

    monkeypatch.setattr(v06, "FOLDS", {"A": {"held_out": (patient.patient,)}})
    monkeypatch.setattr(v06, "GROUPS", ("Contrast",))
    monkeypatch.setattr(v06, "Gateway", StubGateway)
    monkeypatch.setattr(v06, "evaluation", evaluate)
    monkeypatch.setattr(v06, "direct_at_point", review_longitudinal)

    assessed = v06.evaluate_folds(out, {patient.patient: patient}, outputs, {TEST_MODEL: ROUTE},
                                  {"evaluator": TEST_MODEL, "mechanism": TEST_MODEL},
                                  "synthetic-seed", 2, repeats=(1,))

    assert assessed and all(isinstance(key, str) for key in assessed)
    assert len(calls) == 3
    common = json.loads((out / "fold-reviews/common-index-r1.json").read_text(encoding="utf-8"))
    longitudinal = json.loads((out / "fold-reviews/longitudinal-index-r1.json").read_text(encoding="utf-8"))
    invalid_common = next(row for row in common if row["checkpoint"] == invalid_cp)
    invalid_longitudinal = next(row for row in longitudinal if row["checkpoint"] == invalid_cp)
    assert invalid_common["status"] == invalid_longitudinal["status"] == "CANDIDATE_INVALID"
    assert invalid_common["availability"] == invalid_longitudinal["availability"] == "UNREVIEWED"
    assert invalid_common["candidate_issues"]["strategy"] == [
        {"field": "mode", "reason": "missing"},
    ]
    assert all(cp != invalid_cp for _, cp in calls)
    blocked_common = next(row for row in common if row["checkpoint"] == patient.order[-1])
    assert blocked_common["status"] == "EXECUTION_BLOCKED"
    assert blocked_common["availability"] == "UNREVIEWED"
    assert not v06.fold_review_indexes_ready(out, {patient.patient: patient}, 1)

    for index_path in (out / "fold-reviews/common-index-r1.json",
                       out / "fold-reviews/longitudinal-index-r1.json"):
        rows = json.loads(index_path.read_text(encoding="utf-8"))
        for row in rows:
            if row["checkpoint"] == patient.order[-1]:
                row["status"] = "CANDIDATE_INVALID"
        index_path.write_text(json.dumps(rows), encoding="utf-8")
    assert v06.fold_review_indexes_ready(out, {patient.patient: patient}, 1)


def test_v06_reporting_counts_complete_longitudinal_reviews_and_preserves_usage_totals(tmp_path):
    from .privacy import verify_export

    out = tmp_path / "study"
    index_rows = (
        ("baseline-reviews/common/index.json", [{"usable": True}, {"usable": False}]),
        ("baseline-reviews/longitudinal/index.json", [
            {"usable": None, "status": "COMPLETE"}, {"usable": None, "status": "COMPLETE"},
            {"usable": None, "status": "PARTIAL"},
            {"usable": None, "status": "TRANSPORT_OUTCOME_UNKNOWN"},
        ]),
        ("fold-reviews/common-index.json", [{"usable": True}]),
        ("fold-reviews/longitudinal-index.json", [
            {"usable": None, "status": "COMPLETE"}, {"usable": None, "status": "PARTIAL"},
        ]),
    )
    for relative, rows in index_rows:
        path = out / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rows), encoding="utf-8")

    counts = _review_counts(out)
    assert counts["baseline_longitudinal"] == {
        "planned": 4, "usable": 2, "unreviewed_or_unusable": 2,
        "status_counts": {"COMPLETE": 2, "PARTIAL": 1, "TRANSPORT_OUTCOME_UNKNOWN": 1},
    }
    assert counts["fold_longitudinal"] == {
        "planned": 2, "usable": 1, "unreviewed_or_unusable": 1,
        "status_counts": {"COMPLETE": 1, "PARTIAL": 1},
    }

    table = ("| 请求模型 | 物理请求 | 有响应 | 返回模型 | 总 Token | 耗时秒 | 成本 |\n"
             "| --- | --- | --- | --- | --- | --- | --- |\n"
             "| model-x | 76543210 | 439 | {'model-x': 439} | 12345678 | 12.5 | 未提供 |")
    protected, markers = _protect_usage_table_token_totals(table)
    cleaned = protected.replace("76543210", "[流水号已去标识化]")
    for marker, count in markers.items():
        cleaned = cleaned.replace(marker, count)

    assert "12345678" in cleaned
    assert "76543210" not in cleaned
    safe_for_scan = _privacy_scan_input(cleaned)
    assert "12345678" not in safe_for_scan
    verify_export(safe_for_scan, {"name": set(), "address": set(), "identifier": set(), "phone": set()}, set())
    assert _map_usage_table_token_totals("plain prompt\n", lambda value: value) == "plain prompt\n"
    assert "[SHA256]" in _privacy_scan_input("checksum " + "1" * 64)
    assert "[DATE]" in _privacy_scan_input("dated export name 20261214.md")


def test_v06_report_resume_reuses_the_frozen_final_track_a_inventory(out, monkeypatch):
    receipt = {"point": "final", "candidate_patient_identifiers": ["SCALE-01"]}
    freeze_file(out / "inventory/track-a-final.json", receipt)

    def unexpected_readback(*_args, **_kwargs):
        raise AssertionError("final source readback should be reused during report recovery")

    monkeypatch.setattr(v06, "current_track_a_readback", unexpected_readback)
    assert v06.read_final_track_a_inventory(out) == receipt

