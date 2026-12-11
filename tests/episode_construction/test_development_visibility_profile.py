"""Synthetic coverage for the V6 archive's independent visibility execution."""

import json
from types import SimpleNamespace

import httpx
import pytest

from pancreatic_agent.episode_construction import visibility_live
from pancreatic_agent.episode_construction.binding import SourceBinding
from pancreatic_agent.episode_construction.construction_review import (
    SEMANTIC_CONSTRUCTION, V6_INCREMENTAL, check_candidates, evidence_index, validation_artifact,
)
from pancreatic_agent.episode_construction.live import DEVELOPMENT_SCOPE, save_json, source_manifest
from pancreatic_agent.episode_construction.runtime import digest
from pancreatic_agent.sequential.model_gateway import ProviderObservation
from scripts.cohort_construction.natural_decision_probe import runner
from scripts.cohort_construction.natural_decision_probe.batch import continuous_inputs
from scripts.cohort_construction.natural_decision_probe.evidence import NeedsReview

from test_development_live import FixtureAdapter
from test_evidence_visibility import PATIENT, clock, record


def visibility_archive(tmp_path, source, *, item_fields=None):
    path = tmp_path / "archive"
    task = {"input": {"clinical_events": []}}
    artifacts = {
        "ingress_receipt": {
            "patient_alias": PATIENT,
            "authorization_basis": DEVELOPMENT_SCOPE,
            "delivery_file_sha256": "synthetic",
            "redaction_idempotence": "PASS",
            "deidentification": {"resources_imported": 1},
            "new_body_manifest": source_manifest([source]),
        },
        "sources": [source.model_dump(mode="json")],
        "run_config": {"model": "synthetic", "timeout_seconds": 5,
                       "budget": {"effective_request_tokens": 100, "max_output_tokens": 50}},
        "handle_bindings": {SourceBinding(PATIENT, [source]).handle(source.source_id): "S0001"},
        "cp-construction-input": {"input": task},
        "cp-construction-experiment": {
            "construction_version": "V6", "normalization_used": False, "ok": True,
            "input_sha256": digest(task), "final": {"items": [{
                "decision_window_end": "2020-01-02",
                "decision_question": "是否需要补充评估？",
                "observed_management": "合成历史管理答案",
                **(item_fields or {}),
            }]},
        },
        "cp-construction-validation": {"verified": [{"item_index": 0}]},
    }
    for name, value in artifacts.items():
        save_json(path / f"{name}.json", value)
    return path


def test_ep12_v6_archive_rechecks_citations_and_keeps_only_primary_trajectory(tmp_path):
    source = record("lab", "检验 · 合成", "已经采样。", clock("SAMPLED", "2020-01-01T10:00:00"))
    path = visibility_archive(tmp_path, source)
    previous = visibility_live.Archive(path)
    evidence = {"evidence_ref": "E01", "source_handle": "S0001", "quote": source.text}
    events = [{"evidence": [evidence]}]
    task = {"input": {"clinical_events": events}}
    item = {
        "phase": "PREOPERATIVE", "decision_question": "是否需要补充评估？",
        "decision_window_end": "2020-01-02", "time_basis": "采样原文提供前置证据。",
        "time_support": ["S0001"], "anchor_type": "PRECEDING_EVIDENCE",
        "boundary_status": "DISTINCT", "distinctness_reason": "评估是否继续主动取证。",
        "uncertainties": [], "trigger_refs": ["E01"], "reconstruction_refs": [],
        "new_citations": [{"source_handle": "S0001", "role": "trigger", "quote": "无法定位。"}],
    }
    items = [item, {**item, "phase": "INTRAOPERATIVE"}, {**item, "phase": "POSTOPERATIVE"}]
    revision = {"skill_revision": V6_INCREMENTAL, "skill_sha256": digest("synthetic")}
    save_json(path / "cp-construction-input.json", {**revision, "input": task, "skill": "synthetic"})
    save_json(path / "cp-construction-experiment.json", {
        **revision, "construction_version": SEMANTIC_CONSTRUCTION, "normalization_used": False,
        "ok": True, "input_sha256": digest(task), "final": {"items": items},
    })
    checked = check_candidates(items, evidence_index(events),
                               visibility_live.VisibilitySourceTools(previous.pool, None), incremental_v6=True)
    save_json(path / "cp-construction-validation.json", validation_artifact(checked))

    archive = visibility_live.Archive(path)
    scope = visibility_live.ObservationScope.parse(
        {"observation_id": "test-window", "start": "2020-01-01", "end": "2020-01-03"}
    )
    rows, order = visibility_live.episode_candidates(
        scope, archive.checkpoints, archive.candidate_statuses, semantic=archive.semantic_candidates,
    )
    assert order == ["CP01"]
    assert rows["CP02"]["status"] == "INDEPENDENT_STUDY_LAYER"
    assert rows["CP03"]["reason"] == "POSTOPERATIVE_CONTEXT"
    quote, = archive.anchor_context["CP01"]
    assert quote["quote"] == source.text
    assert archive.checkpoints["CP01"].decision_question == item["decision_question"]


def execute_visibility(tmp_path, monkeypatch, source, *args, assertions=(), item_fields=None):
    archive = visibility_archive(tmp_path, source, item_fields=item_fields)
    reply = json.dumps({"final": {"assertions": list(assertions)}}, ensure_ascii=False)
    adapter = FixtureAdapter([ProviderObservation(status="SUCCESS", raw_content=reply)])
    settings = SimpleNamespace(api_key="SYNTHETIC", thinking=None, model="synthetic",
                               chat_completions_url="https://example.invalid/v1/chat/completions")
    monkeypatch.setattr(visibility_live, "OpenAISDKAdapter", lambda **kwargs: adapter)
    monkeypatch.setattr(visibility_live, "load_boyu_settings", lambda *args, **kwargs: settings)
    output = tmp_path / "visibility"
    status = visibility_live.main(["--archive", str(archive), "--output", str(output), "--execute", *args])
    out, = output.iterdir()
    request, = adapter.calls
    payload = next(json.loads(m.content) for m in request.messages if m.role == "user")
    return status, out, request, payload


@pytest.mark.parametrize(("role", "recorded_at", "mask", "requires_mask"), [
    ("DOCUMENTED_IN_BODY", "2020-01-02 09:02:00", False, True),
    ("CREATED", "2020-01-02 09:02:00", False, True),
    ("DOCUMENTED_IN_BODY", "2020-01-02 09:02:00", True, True),
    ("DOCUMENTED_IN_BODY", "2020-01-02 09:01:00", False, False),
])
def test_ev014_current_reconstruction_note_requires_answer_mask(
    tmp_path, monkeypatch, role, recorded_at, mask, requires_mask,
):
    known = "此前外院影像提示胰头占位。"
    answer = "本次安排胰腺增强检查。"
    source = record("mixed", "临床文书 · 合成", known + "\n" + answer, clock(role, recorded_at))
    choice = {
        "operation": "SELECT_SOURCE", "source_handle": "S0001", "reason": "按当前问题区分时序。",
        "release": [{"quote": known if mask else source.text, "reason": "记录所见。"}],
        "withhold": [{"quote": answer, "reason": "记录了本次检查安排。"}] if mask else [],
    }
    status, out, _, payload = execute_visibility(
        tmp_path, monkeypatch, source, assertions=[choice], item_fields={
            "decision_window_end": "2020-01-02T09:02:00",
            "new_citations": [{"source_handle": "S0001", "quote": known, "role": "reconstruction"}],
        },
    )
    assert status == 0
    assert payload["construction_anchors"][0]["role"] == "reconstruction"
    assert payload["review_tasks"]["current_note_sources"] == (["S0001"] if requires_mask else [])
    state = json.loads((out / "research/CP01/evidence-state.json").read_text())
    receipt, = state["assertions"]
    released = [
        source.text[span["start"]:span["end"]]
        for spans in state["memory_projection"]["provenance"].values() for span in spans
    ]
    if requires_mask and not mask:
        assert receipt["reason"] == "CURRENT_NOTE_REQUIRES_PAIRED_ANSWER_MASK"
        assert not released
    else:
        assert receipt["application"] == "APPLIED"
        assert known in "".join(released)
        assert (answer in "".join(released)) is not mask


def test_ep12_profile_005_archive_limits_do_not_override_live_visibility(tmp_path, monkeypatch):
    source = record("lab", "检验 · 合成", "[检验结果值]\n18\n[合成附注]\n完整原文。",
                    clock("REPORTED", "2020-01-01 10:01:00"))
    status, out, request, payload = execute_visibility(tmp_path, monkeypatch, source)
    assert status == 0
    assert payload["sources"] == []
    assert payload["source_coverage"] == "SCOPED_BODIES_WITH_DIRECTORY_TOOL"
    assert '"name":"read_source"' in request.messages[0].content
    assert "next_start" in request.messages[0].content
    config = json.loads((out / "run_config.json").read_text())
    manifest = json.loads((out / "run-manifest.json").read_text())
    assert manifest["config_sha256"] == digest(config)
    assert config["execution_profile"] == "development"
    assert config["budget"]["effective_request_tokens"] == 1_048_576
    assert config["budget"]["max_output_tokens"] == request.max_output_tokens == 393_216
    assert config["timeout_seconds"] == request.timeout_seconds == 1_800


def test_ep12_profile_005_skipped_pages_cannot_be_reported_as_complete(tmp_path, monkeypatch):
    source = record(
        "delayed-report", "影像 · 合成", "[original_findings]\n" + "合成。" * 4_000,
        clock("EXAMINED", "2020-01-01 10:01:00"),
        clock("REPORTED", "2020-01-03 10:01:00"),
    )
    status, out, _, payload = execute_visibility(tmp_path, monkeypatch, source, "--context-window", "12000")
    assert status == 1
    assert payload["review_tasks"]["delayed_objective_report_candidates"] == ["S0001"]
    row, = payload["sources"]
    assert row["body_delivery"] == "PAGED_FOR_CONTEXT"
    assert row["total_characters"] == len(source.text)
    assert "text" not in row
    summary = json.loads((out / "run-summary.json").read_text())
    assert summary["checkpoints"]["CP01"]["agent"] == "FAILED_DEFAULTS_RETAINED"
    assert not (out / "research/CP01/agent-assertions.json").exists()
    assert visibility_live.unread_required_sources(payload, [
        {"source_handle": "S0001", "start": 1, "end": len(source.text), "channel": "TOOL_READ"},
    ]) == ["S0001"]
    assert visibility_live.unread_required_sources(payload, [
        {"source_handle": "S0001", "start": 0, "end": 6_000, "channel": "TOOL_READ"},
        {"source_handle": "S0001", "start": 6_000, "end": len(source.text), "channel": "TOOL_READ"},
    ]) == []


def test_nsd_ingress_bound_question_reaches_decision_without_management_answer(tmp_path, monkeypatch):
    source = record("lab", "检验 · 合成", "[检验结果值]\n18",
                    clock("SAMPLED", "2020-01-01 10:00:00"),
                    clock("REPORTED", "2020-01-01 10:01:00"))
    scope = tmp_path / "observation.json"
    save_json(scope, {"observation_id": "fictional", "start": "2020-01-01", "end": "2020-01-04"})
    status, out, _, _ = execute_visibility(tmp_path, monkeypatch, source, "--observation-scope", str(scope))
    assert status == 0
    turns, scope = continuous_inputs(out / "research/episode.json", tmp_path / "archive")
    prompt = "已冻结的模拟决策提示"
    monkeypatch.setattr(runner, "PRIVATE", tmp_path)
    monkeypatch.setattr(runner, "R1A_PROMPT_SHA256", runner.sha256(prompt.encode()).hexdigest())
    route = {"provider": "fixture", "endpoint": "https://fixture.invalid/completions",
             "parameters": {"model": "fixture"}, "reported_model": "fixture"}
    requests = []

    def send(payload):
        requests.append(payload)
        return httpx.Response(200, json={"model": "fixture", "choices": [{
            "finish_reason": "stop", "message": {"content": "{}"},
        }]})

    result = runner.run_trajectory(turns, scope, route, prompt, tmp_path / "decision", send)
    assert result["status"] == "COMPLETE"
    request, = requests
    task = json.loads(request["messages"][-1]["content"])
    assert task["decision_question"] == "是否需要补充评估？"
    assert task["history"]
    assert "合成历史管理答案" not in json.dumps(request, ensure_ascii=False)


@pytest.fixture
def semantic_episode(tmp_path, monkeypatch):
    source = record("lab", "检验 · 合成", "[检验结果值]\n18",
                    clock("SAMPLED", "2020-01-01 10:00:00"),
                    clock("REPORTED", "2020-01-01 10:01:00"))
    archive = visibility_archive(tmp_path, source)
    task = {"input": {"clinical_events": [{"evidence": [{
        "source_handle": "S0001", "evidence_ref": "E01", "quote": "18",
    }]}]}}
    base = {
        "disposition": "PASS", "review_reason": "合成管理机会。", "phase": "PREOPERATIVE",
        "decision_question": "初次评估需要什么资料？", "time_basis": "合成事件的报告可回溯。",
        "time_support": ["S0001"], "trigger_refs": [], "reconstruction_refs": ["E01"],
        "anchor_type": "DOCUMENTED_EVENT", "boundary_status": "DISTINCT",
        "distinctness_reason": "不同的合成问题。", "uncertainties": [], "predecessor_cp": None,
        "relation_basis": "独立机会。", "observed_management": "合成历史管理答案",
    }
    items = [
        {**base, "decision_window_end": "2020-01-01T11:00:00"},
        {**base, "decision_window_end": "2020-01-01T09:00:00",
         "decision_question": "独立的判断需要什么资料？"},
        {**base, "decision_window_start": "2020-01-01T10:30:00", "anchor_type": "RELATIVE_INTERVAL",
         "decision_window_end": "2020-01-01T11:00:00", "predecessor_cp": "CP01",
         "relation_basis": "同一文书记载两次评估的先后。", "decision_question": "现有资料支持什么？"},
        {"disposition": "UNPASS", "review_reason": "缺少可重建的问题。"},
    ]
    save_json(archive / "cp-construction-input.json", {"input": task})
    save_json(archive / "cp-construction-experiment.json", {
        "construction_version": SEMANTIC_CONSTRUCTION, "normalization_used": False, "ok": True,
        "input_sha256": digest(task), "final": {"items": items},
    })
    save_json(archive / "cp-construction-validation.json", {
        "verified": [{**item, "item_index": i} for i, item in enumerate(items[:3])],
        "rejected": [{**items[3], "item_index": 3}],
    })
    observation = tmp_path / "observation.json"
    save_json(observation, {"observation_id": "fictional", "start": "2020-01-02", "end": "2020-01-04"})
    output = tmp_path / "visibility"
    reply = ProviderObservation(status="SUCCESS", raw_content='{"final":{"assertions":[]}}')
    adapter = FixtureAdapter([reply, reply, reply])
    settings = SimpleNamespace(api_key="SYNTHETIC", thinking=None, model="synthetic",
                               chat_completions_url="https://example.invalid/v1/chat/completions")
    monkeypatch.setattr(visibility_live, "OpenAISDKAdapter", lambda **kwargs: adapter)
    monkeypatch.setattr(visibility_live, "load_boyu_settings", lambda *args, **kwargs: settings)
    assert visibility_live.main([
        "--archive", str(archive), "--output", str(output), "--execute", "--observation-scope", str(observation),
    ]) == 0
    run, = output.iterdir()
    return run / "research/episode.json", archive, items


def test_nsd_semantic_entry_keeps_visibility_dependencies_and_dispatches_one_ordered_dialogue(
    semantic_episode, tmp_path, monkeypatch,
):
    episode, archive, items = semantic_episode
    turns, scope = continuous_inputs(episode, archive)
    assert [(t["cp"], t["episode_adjacent_from"]) for t in turns] == [
        ("CP02", None), ("CP01", "CP02"), ("CP03", "CP01"),
    ]
    assert [t["checkpoint_receipt"]["predecessor_cp"] for t in turns] == [None, None, "CP01"]
    assert not json.loads(turns[0]["user"])["history"]
    assert json.loads(turns[1]["user"])["history"]
    assert [t["cp"] for t in continuous_inputs(episode, archive, through_cp="CP03")[0]] == ["CP02", "CP01", "CP03"]

    prompt = "已冻结的模拟决策提示"
    monkeypatch.setattr(runner, "PRIVATE", tmp_path)
    monkeypatch.setattr(runner, "R1A_PROMPT_SHA256", runner.sha256(prompt.encode()).hexdigest())
    route = {"provider": "fixture", "endpoint": "https://fixture.invalid/completions",
             "parameters": {"model": "fixture"}, "reported_model": "fixture"}
    requests = []

    def send(payload):
        requests.append(payload)
        return httpx.Response(200, json={"model": "fixture", "choices": [{
            "finish_reason": "stop", "message": {"content": json.dumps({"fixture": len(requests)})},
        }]})

    output = tmp_path / "decision"
    result = runner.run_trajectory(turns, scope, route, prompt, output, send)
    assert result["status"] == "COMPLETE"
    assert len(requests) == 3
    assert [len(request["messages"]) for request in requests] == [2, 4, 6]
    assert requests[2]["messages"][:-2] == requests[1]["messages"]
    assert requests[2]["messages"][-2]["content"] == result["checkpoints"][1]["raw_output"]
    assert [json.loads(request["messages"][-1]["content"])["decision_question"] for request in requests] == [
        items[i]["decision_question"] for i in (1, 0, 2)
    ]
    assert "合成历史管理答案" not in json.dumps(requests, ensure_ascii=False)
    assert not any(turn["reset"] for turn in turns)
    runner.read_original(output / "trajectory.json", turns, prompt)


@pytest.mark.parametrize("receipt", ["episode", "visibility"])
def test_nsd_semantic_entry_checks_both_predecessor_receipts(semantic_episode, receipt):
    episode, archive, _ = semantic_episode
    contents = json.loads(episode.read_text())
    if receipt == "episode":
        contents["checkpoints"]["CP03"]["predecessor_cp"] = "CP02"
        contents["evidence_comparisons"][0]["earlier_checkpoint"] = "CP02"
        save_json(episode, contents)
    else:
        path = episode.parent / "CP03/evidence-state.json"
        state = json.loads(path.read_text())
        state["agent"]["predecessor_checkpoint_id"] = contents["checkpoints"]["CP02"]["checkpoint_id"]
        save_json(path, state)
    with pytest.raises(NeedsReview, match="PREDECESSOR_MISMATCH"):
        continuous_inputs(episode, archive)
