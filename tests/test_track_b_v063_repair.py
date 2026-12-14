import json
from pathlib import Path

from scripts.cohort_construction.natural_decision_probe import runner
from scripts.cohort_construction.pairwise_evolution_pilot.execution import Gateway
from scripts.cohort_construction.track_b_observable.contracts import BASE_STRATEGY
from scripts.cohort_construction.track_b_observable.inputs import text_hash
from scripts.cohort_construction.track_b_observable.solver import Job, trajectory
from scripts.cohort_construction.track_b_observable.test_pilot import ROUTE, TEST_MODEL, case, output, reply
from scripts.cohort_construction import track_b_v063_repair as repair
from scripts.cohort_construction.track_b_v063_repair import (
    action_diff,
    inspect_runtime_trajectory,
    repeat_consistency,
    resolve_strategy,
    system_parts,
)


def test_deployed_missing_strategy_is_execution_failure(tmp_path: Path):
    row = {
        "fold": "B",
        "group": "Contrast",
        "deployed": True,
        "proposal_namespace": "proposal-contract-v2",
        "strategy_sha256": "expected",
    }
    record = resolve_strategy(tmp_path, row, case=None)
    assert record["status"] == "EXECUTION_FAILED"
    assert "APPROVED_STRATEGY_FILE_MISSING" in record["failure_reason"]
    assert "APPROVED_STRATEGY_RECEIPT_MISSING" in record["failure_reason"]


def test_approved_namespace_sha_and_actual_system(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "PRIVATE", tmp_path)
    case_data = case()
    namespace = "approved-proposals"
    approved = tmp_path / "source/folds/B" / namespace / "strategies/Contrast"
    approved.mkdir(parents=True)
    old_location = tmp_path / "source/folds/B/strategies/Contrast"
    old_location.mkdir(parents=True)
    (old_location / "proposed-strategy.md").write_text(BASE_STRATEGY, encoding="utf-8")
    strategy = BASE_STRATEGY + "\nSynthetic proposal strategy.\n"
    path = approved / "proposed-strategy.md"
    path.write_text(strategy, encoding="utf-8")
    index = {"fold": "B", "group": "Contrast", "deployed": True,
             "proposal_namespace": namespace, "strategy_sha256": text_hash(strategy)}
    (approved / "strategy.json").write_text(json.dumps(
        {"deployed": True, "status": "ACCEPTED", "strategy_sha256": text_hash(strategy)}))
    resolved = resolve_strategy(tmp_path / "source", index, case_data)
    assert resolved["status"] == "RESOLVED"
    path.write_text(strategy + "Unexpected change.\n", encoding="utf-8")
    changed = resolve_strategy(tmp_path / "source", index, case_data)
    assert changed["status"] == "EXECUTION_FAILED"
    assert "PROPOSAL_INDEX_STRATEGY_SHA256_MISMATCH" in changed["failure_reason"]

    root = tmp_path / "repair"
    job = Job(case_data.patient, TEST_MODEL, "D2", 1, history_in_user=True, natural=True)
    requests = []

    def submit(_model, payload):
        requests.append(payload)
        return reply(output(), str(len(requests)))

    with Gateway({TEST_MODEL: ROUTE}, {}, sender=submit) as gateway:
        trajectory(case_data, job, root, gateway, resolved["strategy_text"])

    assert all(system_parts(request["messages"][0]["content"])[1] == strategy for request in requests)
    check = inspect_runtime_trajectory(root, case_data, job, resolved, ROUTE)
    assert check["status"] == "PASS"
    assert [row["predecessor_checkpoint"] for row in check["predecessor_checks"]] == [None, "CP01", "CP07"]

    request_path = root / job.key / "CP01/primary/request.json"
    changed_payload = json.loads(request_path.read_bytes())
    content = changed_payload["payload"]["messages"][0]["content"]
    changed_payload["payload"]["messages"][0]["content"] = content.replace(strategy, BASE_STRATEGY)
    request_path.write_text(json.dumps(changed_payload))
    rejected = inspect_runtime_trajectory(root, case_data, job, resolved, ROUTE)
    assert rejected["status"] == "EXECUTION_FAILED"
    assert "ACTUAL_SYSTEM_CONTENT_MISMATCH:CP01" in rejected["failure_reason"]


def _review(labels, preference, *, usable=True, availability="INITIAL_VALID"):
    return {"labels": labels, "preference": preference, "usable": usable, "availability": availability}


def test_repeat_consistency_maps_blinded_labels_before_comparison():
    rows = [
        {"fold": "B", "group": "Contrast", "patient": "TEST", "checkpoint": "CP01", "repeat": 1,
         "labels": {"A": "frozen", "B": "strategy"},
         "common": _review({"A": "frozen", "B": "strategy"}, "A_BETTER")},
        {"fold": "B", "group": "Contrast", "patient": "TEST", "checkpoint": "CP01", "repeat": 2,
         "labels": {"A": "strategy", "B": "frozen"},
         "common": _review({"A": "strategy", "B": "frozen"}, "B_BETTER", availability="ROLE_REPAIRED")},
        {"fold": "B", "group": "Contrast", "patient": "TEST", "checkpoint": "CP02", "repeat": 1,
         "labels": {"A": "frozen", "B": "strategy"},
         "common": _review({"A": "frozen", "B": "strategy"}, "A_BETTER", usable=False,
                           availability="REPAIR_UNRESOLVED")},
        {"fold": "B", "group": "Contrast", "patient": "TEST", "checkpoint": "CP02", "repeat": 2,
         "labels": {"A": "strategy", "B": "frozen"},
         "common": _review({"A": "strategy", "B": "frozen"}, "B_BETTER")},
    ]
    rows += [{**row, "checkpoint": "CP03", "common": {**row["common"], "preference": "A_BETTER"}}
             for row in rows[:2]]
    rows.append({**rows[0], "checkpoint": "CP04", "common": None, "common_error": "EXECUTION_FAILED"})
    result = repeat_consistency(rows)
    assert result["by_group"]["Contrast"]["two_valid_repeats"] == 2
    assert result["by_group"]["Contrast"]["same_mapped_judgment"] == 1
    assert result["by_group"]["Contrast"]["different_mapped_judgment"] == 1
    assert result["missing_review_count"] == 3
    assert [row["reason"] for row in result["missing_reviews"]] == [
        "REPAIR_UNRESOLVED", "EXECUTION_FAILED", "REVIEW_RECEIPT_MISSING"]


def test_action_diff_retains_multiple_actions_with_the_same_code():
    baseline = output()
    first = baseline["actions"][0]
    removed = {**first, "action": "Synthetic old exam"}
    baseline["actions"].append(removed)
    replacement = {**first, "action": "Synthetic new exam", "timing": "PARALLEL"}
    candidate = {**baseline, "actions": [first, replacement]}
    diff = action_diff(baseline, candidate)
    assert diff["actions_modified"] == [{"action_id": first["action_id"],
                                         "frozen": [removed], "strategy": [replacement]}]
    assert diff["frozen_actions"] == [first, removed]
    assert diff["strategy_actions"] == [first, replacement]


def test_paired_and_longitudinal_reviews_use_original_configuration(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "PRIVATE", tmp_path)
    case_data = case()
    fold, group = "B", "Contrast"
    monkeypatch.setattr(repair, "REPAIRED_FOLDS", (fold,))
    monkeypatch.setattr(repair, "REPAIRED_GROUPS", (group,))
    monkeypatch.setattr(repair, "FOLDS", {fold: {"held_out": (case_data.patient,)}})
    pairs = []

    class LocalGateway:
        def __init__(self, _routes, prompts):
            assert prompts == {"track-b-v05": "0.5", "track-b-v06": "0.6"}

        def __enter__(self):
            return self

        def __exit__(self, *_exceptions):
            return False

    def common(timeline, cp, current, labels, *_args):
        assert set(current) == {"frozen", "strategy"}
        assert all(item["mode"] for item in current.values())
        assert timeline.turn(cp)["cp"] == cp
        pairs.append((cp, current))
        return _review(labels, "A_BETTER")

    def longitudinal(timeline, cp, runs, labels, *_args, **kwargs):
        assert tuple(runs["frozen"]) == tuple(runs["strategy"]) == timeline.order
        assert kwargs["events"] == repair.DIRECT_EVENTS
        return {"status": "COMPLETE", "labels": labels}

    monkeypatch.setattr(repair, "Gateway", LocalGateway)
    monkeypatch.setattr(repair, "evaluation", common)
    monkeypatch.setattr(repair, "direct_at_point", longitudinal)
    source = tmp_path / "source"
    dest = tmp_path / "repair"
    jobs = {}
    for repeat in (1, 2):
        run = {"status": "COMPLETE", "strategy_sha256": text_hash(BASE_STRATEGY),
               "checkpoints": [{"cp": cp, "output": output()} for cp in case_data.order]}
        runner.save(repair.replay_path(source, fold, "Frozen", case_data.patient, repeat), run)
        runner.save(repair.replay_path(dest, fold, group, case_data.patient, repeat), run)
        job = Job(case_data.patient, repair.DEEPSEEK, "D2", repeat, stage=f"replay/{fold}/{group}")
        jobs[fold, group, case_data.patient, repeat] = {"job": job}
    results = repair.review_repaired(dest, source, {case_data.patient: case_data},
                                     {}, {}, "seed", jobs, 2)
    assert len(pairs) == len(results) == 6
    assert all(row["common_error"] is None and row["longitudinal_error"] is None for row in results)
