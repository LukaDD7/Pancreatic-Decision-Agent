"""Synthetic coverage for the V6 archive's independent visibility execution."""

import json
from pathlib import Path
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
from scripts.cohort_construction.p2_checkpoint_harness.run_episode_live import (
    GENERAL_QUESTION, freeze_general_user_inputs, visibility_output_path,
)

from test_development_live import FixtureAdapter
from test_evidence_visibility import PATIENT, clock, record


def visibility_archive(tmp_path, source, *, item_fields=None, task=None):
    path = tmp_path / "archive"
    task = task or {"input": {"clinical_events": []}}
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


@pytest.mark.parametrize("document_type", ["术前小结", "病程记录"])
def test_ess_leak_003_archived_projection_obeys_decision_source_boundary(tmp_path, monkeypatch, document_type):
    from pancreatic_agent.episode_construction import evidence_visibility

    source = record("note", f"临床文书 · {document_type}", "合成临床原文。", clock("CREATED", "2020-01-01T10:00:00"))
    observation = tmp_path / "observation.json"
    save_json(observation, {"observation_id": "synthetic", "start": "2020-01-01", "end": "2020-01-03"})
    with monkeypatch.context() as archived:
        archived.setattr(evidence_visibility, "POLICY_VERSION", "decision-evidence-v1.2")
        archived.setattr(visibility_live, "POLICY_VERSION", "decision-evidence-v1.2")
        archived.setattr(evidence_visibility, "decision_excluded_handles", lambda _: set())
        status, run, *_ = execute_visibility(tmp_path, archived, source, "--observation-scope", str(observation))
    assert status == 0
    archive, episode = tmp_path / "archive", run / "research/episode.json"
    assert source.text in (run / "memory/CP01.json").read_text()

    if document_type == "术前小结":
        with pytest.raises(NeedsReview, match="DECISION_DOCUMENT_TYPE_EXCLUDED"):
            continuous_inputs(episode, archive)
    else:
        turns, _ = continuous_inputs(episode, archive)
        assert source.text in turns[0]["user"]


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


def test_ep12_profile_008_archive_uses_hash_bound_discovery_evidence_sidecar(tmp_path):
    source = record("note", "临床文书 · 合成", "原始合成证据。", clock("DOCUMENTED_IN_BODY", "2020-01-01T10:00:00"))
    path = visibility_archive(tmp_path, source, item_fields={"trigger_refs": ["E01"]})
    event = {"evidence": [{
        "evidence_ref": "E01", "source_handle": "S0001", "quote": source.text, "occurrence": 1,
    }]}
    task = {"input": {"clinical_events": [{"evidence": [{
        "evidence_ref": "E01", "source_handle": "S0001", "occurrence": 1,
    }]}]}}
    validation_hash = digest([event])
    save_json(path / "cp-construction-input.json", {
        "input": task, "validation_events": [event],
        "validation_events_sha256": validation_hash, "discovery_sha256": validation_hash,
    })
    save_json(path / "cp-construction-experiment.json", {
        "construction_version": "V6", "normalization_used": False, "ok": True,
        "input_sha256": digest(task), "final": {"items": [{
            "decision_window_end": "2020-01-02", "decision_question": "是否需要补充评估？",
            "observed_management": "合成历史管理答案", "trigger_refs": ["E01"],
        }]},
    })

    archive = visibility_live.Archive(path)
    assert archive.anchor_context["CP01"][0]["quote"] == source.text


def test_ep12_profile_008_archive_rejects_tampered_discovery_evidence_sidecar(tmp_path):
    source = record("note", "临床文书 · 合成", "原始合成证据。", clock("DOCUMENTED_IN_BODY", "2020-01-01T10:00:00"))
    path = visibility_archive(tmp_path, source)
    event = {"evidence": [{
        "evidence_ref": "E01", "source_handle": "S0001", "quote": source.text, "occurrence": 1,
    }]}
    task = {"input": {"clinical_events": []}}
    save_json(path / "cp-construction-input.json", {
        "input": task, "validation_events": [event],
        "validation_events_sha256": digest([event]), "discovery_sha256": "mismatched",
    })
    save_json(path / "cp-construction-experiment.json", {
        "construction_version": "V6", "normalization_used": False, "ok": True,
        "input_sha256": digest(task), "final": {"items": [{
            "decision_window_end": "2020-01-02", "decision_question": "是否需要补充评估？",
            "observed_management": "合成历史管理答案",
        }]},
    })

    with pytest.raises(ValueError, match="ARCHIVE_CONSTRUCTION_VALIDATION_EVIDENCE_HASH_MISMATCH"):
        visibility_live.Archive(path)


def execute_visibility(
    tmp_path, monkeypatch, source, *args, assertions=(), item_fields=None, responses=None,
    task=None,
):
    archive = visibility_archive(tmp_path, source, item_fields=item_fields, task=task)
    reply = json.dumps({"final": {"assertions": list(assertions)}}, ensure_ascii=False)
    adapter = FixtureAdapter(responses or [ProviderObservation(status="SUCCESS", raw_content=reply)])
    settings = SimpleNamespace(api_key="SYNTHETIC", thinking=None, model="synthetic",
                               chat_completions_url="https://example.invalid/v1/chat/completions")
    monkeypatch.setattr(visibility_live, "OpenAISDKAdapter", lambda **kwargs: adapter)
    monkeypatch.setattr(visibility_live, "load_boyu_settings", lambda *args, **kwargs: settings)
    output = tmp_path / "visibility"
    status = visibility_live.main(["--archive", str(archive), "--output", str(output), "--execute", *args])
    out, = output.iterdir()
    request = adapter.calls[0]
    payload = next(json.loads(m.content) for m in request.messages if m.role == "user")
    return status, out, request, payload, adapter


def test_ev016_ambiguous_selection_quote_is_repaired_with_exact_occurrence(
    tmp_path, monkeypatch,
):
    source = record(
        "repeated-note", "临床文书 · 合成",
        "重复片段。\n临床管理计划已决定。\n重复片段。",
        clock("DOCUMENTED_IN_BODY", "2020-01-02T10:00:00"),
    )
    task = {"input": {"clinical_events": [{"evidence": [{
        "evidence_ref": "E01", "source_handle": "S0001", "quote": source.text,
    }]}]}}
    initial = {
        "final": {"assertions": [{
            "operation": "SELECT_SOURCE", "source_handle": "S0001",
            "release": [{"quote": "重复片段。", "reason": "保留合成客观证据。"}],
            "withhold": [{"quote": "临床管理计划已决定。", "reason": "遮蔽当前管理答案。"}],
            "reason": "按当前问题分别保留证据并遮蔽管理答案。",
        }]},
    }
    repaired = {
        "final": {"assertions": [{
            "operation": "SELECT_SOURCE", "source_handle": "S0001",
            "release": [{"quote": "重复片段。", "occurrence": 1,
                         "reason": "保留第一次出现的合成客观证据。"}],
            "withhold": [{"quote": "临床管理计划已决定。", "reason": "遮蔽当前管理答案。"}],
            "reason": "仅补充重复引文定位。",
        }]},
    }

    status, run, _, _, adapter = execute_visibility(
        tmp_path, monkeypatch, source, responses=[
            ProviderObservation(status="SUCCESS", raw_content=json.dumps(initial, ensure_ascii=False)),
            ProviderObservation(status="SUCCESS", raw_content=json.dumps(repaired, ensure_ascii=False)),
        ],
        item_fields={"trigger_refs": ["E01"]}, task=task,
    )

    assert status == 0
    assert len(adapter.calls) == 2
    repair = json.loads((run / "research/CP01/automatic-repair.json").read_text())
    assert repair["status"] == "REPAIRED"
    assert any(
        row.get("reason") == "DEEP-B09: quote ambiguous; occurrence required"
        and row.get("excerpt", {}).get("quote") == "重复片段。"
        for row in repair["initial_validation"]
    )
    assert "occurrence" in repair["feedback"]
    assertions = json.loads((run / "research/CP01/agent-assertions-02.json").read_text())
    release, = assertions["assertions"][0]["release"]
    assert release["occurrence"] == 1
    assert release["quote"] == "重复片段。"
    memory = json.loads((run / "memory/CP01.json").read_text())
    memory_text = json.dumps(memory, ensure_ascii=False)
    assert "重复片段。" in memory_text
    assert "临床管理计划已决定。" not in memory_text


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
    repaired_choice = {
        **choice,
        "release": [{"quote": known, "reason": "记录了此前影像所见。"}],
        "withhold": [{"quote": answer, "reason": "记录了本次检查安排。"}],
    }
    responses = [ProviderObservation(status="SUCCESS", raw_content=json.dumps(
        {"final": {"assertions": [choice]}}, ensure_ascii=False,
    ))]
    if requires_mask and not mask:
        responses.append(ProviderObservation(status="SUCCESS", raw_content=json.dumps(
            {"final": {"assertions": [repaired_choice]}}, ensure_ascii=False,
        )))
    status, out, _, payload, _ = execute_visibility(
        tmp_path, monkeypatch, source, assertions=[choice], item_fields={
            "decision_window_end": "2020-01-02T09:02:00",
            "new_citations": [{"source_handle": "S0001", "quote": known, "role": "reconstruction"}],
        },
        responses=responses,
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
        repair = json.loads((out / "research/CP01/automatic-repair.json").read_text())
        assert repair["status"] == "REPAIRED"
        assert receipt["application"] == "APPLIED"
        assert known in "".join(released)
        assert answer not in "".join(released)
    else:
        assert receipt["application"] == "APPLIED"
        assert known in "".join(released)
        assert (answer in "".join(released)) is not mask


def test_ep12_profile_005_archive_limits_do_not_override_live_visibility(tmp_path, monkeypatch):
    source = record("lab", "检验 · 合成", "[检验结果值]\n18\n[合成附注]\n完整原文。",
                    clock("REPORTED", "2020-01-01 10:01:00"))
    status, out, request, payload, _ = execute_visibility(tmp_path, monkeypatch, source)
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
    assert config["temperature"] == request.temperature == 0.7


def test_ep12_profile_005_delayed_candidate_pages_are_read_on_demand(tmp_path, monkeypatch):
    source = record(
        "delayed-report", "影像 · 合成", "[original_findings]\n" + "合成。" * 4_000,
        clock("EXAMINED", "2020-01-01 10:01:00"),
        clock("REPORTED", "2020-01-03 10:01:00"),
    )
    responses = [
        ProviderObservation(status="SUCCESS", raw_content='{"final":{"assertions":[]}}'),
        ProviderObservation(status="SUCCESS", raw_content='{"final":{"assertions":[]}}'),
    ]
    status, out, _, payload, adapter = execute_visibility(
        tmp_path, monkeypatch, source, "--context-window", "12000", responses=responses,
    )
    assert status == 0
    assert payload["review_tasks"]["delayed_objective_report_candidates"] == ["S0001"]
    row, = payload["sources"]
    assert row["body_delivery"] == "PAGED_FOR_CONTEXT"
    assert row["total_characters"] == len(source.text)
    assert "text" not in row
    summary = json.loads((out / "run-summary.json").read_text())
    assert summary["checkpoints"]["CP01"]["agent"] == "COMPLETED"
    assert not (out / "research/CP01/automatic-repair.json").exists()
    assert len(adapter.calls) == 1
    assert visibility_live.unread_required_sources(payload, [
        {"source_handle": "S0001", "start": 1, "end": len(source.text), "channel": "TOOL_READ"},
    ]) == ["S0001"]
    assert visibility_live.unread_required_sources(payload, [
        {"source_handle": "S0001", "start": 0, "end": 6_000, "channel": "TOOL_READ"},
        {"source_handle": "S0001", "start": 6_000, "end": len(source.text), "channel": "TOOL_READ"},
    ]) == []


def test_ev017_later_heading_repair_keeps_earlier_evidence_and_masks_current_consent(
    tmp_path, monkeypatch,
):
    heading = "2020-01-02 10:04 后续病程"
    known = "2020-01-02 08:00 影像提示胰头局部占位。"
    signed = "手术知情同意书：已签署"
    scheduled = "团队决定次日手术。"
    source = record(
        "late-note", "临床文书 · 病程记录", "\n".join([heading, known, signed, scheduled]),
        clock("DOCUMENTED_IN_BODY", "2020-01-02T09:02:00"),
    )
    selection = {
        "operation": "SELECT_SOURCE",
        "source_handle": "S0001",
        "reason": "按当前问题区分原文的时间和作用。",
        "release": [{"quote": "\n".join([heading, known, signed]), "reason": "术前小结。"}],
        "withhold": [{"quote": scheduled, "reason": "当前实施决定。"}],
    }
    repaired = {
        **selection,
        "release": [{"quote": known, "reason": "此前已取得的检查所见。"}],
        "withhold": [*selection["withhold"], {"quote": signed, "reason": "回答本次同意问题。"}],
    }
    responses = [
        ProviderObservation(status="SUCCESS", raw_content=json.dumps({
            "final": {"assertions": [candidate]},
        }, ensure_ascii=False))
        for candidate in (selection, repaired)
    ]
    status, out, _, _, adapter = execute_visibility(
        tmp_path, monkeypatch, source, responses=responses, item_fields={
            "decision_window_end": "2020-01-02T09:02:00",
            "decision_question": "应如何取得本次知情同意并决定是否实施手术？",
            "new_citations": [{"source_handle": "S0001", "quote": known, "role": "reconstruction"}],
        },
    )

    assert status == 0
    assert len(adapter.calls) == 2
    for request in adapter.calls:
        system = next(message.content for message in request.messages if message.role == "system")
        assert visibility_live.SYSTEM_PROMPT in system
    repair = json.loads((out / "research/CP01/automatic-repair.json").read_text())
    assert repair["status"] == "REPAIRED"
    assert any(row["reason"] == "NARRATIVE_SELECTION_CONTAINS_EXPLICIT_FUTURE_DATE"
               for row in repair["initial_validation"])
    memory = (out / "memory/CP01.json").read_text()
    assert known in memory
    assert all(text not in memory for text in (heading, signed, scheduled))


@pytest.mark.parametrize(("edit", "rejection"), [
    ("quote_only", None),
    ("drop_mask", "NARRATIVE_RELEASE_OVERLAPS_WITHHELD_RANGE"),
    ("mask_accepted_release", "REPAIR_MASK_OVERLAPS_ACCEPTED_RELEASE"),
])
def test_ev018_repair_preserves_bound_clauses_in_episode_and_frozen_input(
    tmp_path, monkeypatch, edit, rejection,
):
    known = "外院影像显示胰头占位。"
    signed = "手术知情同意书：已签署。"
    earlier = "昨晨检验报告提示胆红素下降。"
    scheduled = "团队决定次日手术。"
    boundary = "2020-01-02T09:02:00"
    source = record(
        "round", "临床文书 · 查房记录", "\n".join([known, signed, earlier, scheduled]),
        clock("DOCUMENTED_IN_BODY", boundary),
    )
    initial = {
        "operation": "SELECT_SOURCE",
        "source_handle": "S0001",
        "reason": "分开客观所见与当前管理答案。",
        "release": [
            {"quote": known, "reason": "当时已有影像资料。"},
            {"quote": "昨晨的检验报告显示胆红素下降。", "reason": "当时已有检查报告。"},
        ],
        "withhold": [
            {"quote": signed, "reason": "记录本次同意已经取得。"},
            {"quote": scheduled, "reason": "记录本次实施决定。"},
        ],
    }
    revised = {
        **initial,
        "release": [{"quote": earlier, "reason": "核对逐字引文。"}],
        "withhold": list(initial["withhold"]),
    }
    if edit == "drop_mask":
        revised["withhold"].pop(0)
        revised["release"].append({"quote": known + "\n" + signed, "reason": "准备信息。"})
    elif edit == "mask_accepted_release":
        revised["withhold"].append({"quote": known, "reason": "尝试改写已经核验的区段。"})
    responses = [
        ProviderObservation(status="SUCCESS", raw_content=json.dumps({
            "final": {"assertions": [candidate]},
        }, ensure_ascii=False))
        for candidate in (initial, revised)
    ]
    scope_path = tmp_path / "scope.json"
    save_json(scope_path, {"observation_id": "synthetic", "start": "2020-01-01", "end": "2020-01-03"})
    status, out, _, _, adapter = execute_visibility(
        tmp_path, monkeypatch, source, "--observation-scope", str(scope_path), responses=responses,
        item_fields={
            "decision_window_end": boundary,
            "decision_question": "应如何取得本次同意并评估本次实施方案？",
            "new_citations": [{"source_handle": "S0001", "quote": known, "role": "reconstruction"}],
        },
    )

    assert status == 0
    assert len(adapter.calls) == 2
    research = out / "research"
    repair = json.loads((research / "CP01/automatic-repair.json").read_text())
    assert any("DEEP-B08" in row["reason"] for row in repair["initial_validation"])
    assert repair["status"] == ("ISSUES_REMAIN" if rejection else "REPAIRED")
    if rejection:
        assert any(row["reason"] == rejection for row in repair["remaining_issues"])
    model_reply = json.loads((research / "CP01/agent-assertions-02.json").read_text())
    assert model_reply["assertions"] == [revised]
    memory = (out / "memory/CP01.json").read_text()
    assert known in memory and earlier in memory
    assert signed not in memory and scheduled not in memory
    episode = research / "episode.json"
    turns, scope = freeze_general_user_inputs(
        episode, tmp_path / "archive", tmp_path / "frozen-user-inputs.json",
        __import__("hashlib").sha256(episode.read_bytes()).hexdigest(),
    )
    runner._check_turns(turns, scope, sequential=True)
    user = turns[0]["user"]
    assert known in user and earlier in user
    assert signed not in user and scheduled not in user


def test_visibility_local_validation_feedback_repairs_with_same_agent_session(tmp_path, monkeypatch):
    source = record("lab", "检验 · 合成", "[检验结果值]\n18",
                    clock("SAMPLED", "2020-01-01 10:00:00"),
                    clock("REPORTED", "2020-01-01 10:01:00"))
    invalid = {
        "operation": "AVAILABLE", "evidence": "E9999", "supported_by": ["E9998"],
        "reason": "合成的局部校验反例。",
    }
    answers = [
        ProviderObservation(status="SUCCESS", raw_content=json.dumps(
            {"final": {"assertions": [invalid]}}, ensure_ascii=False,
        )),
        ProviderObservation(status="SUCCESS", raw_content=json.dumps(
            {"final": {"assertions": []}}, ensure_ascii=False,
        )),
    ]
    adapter = FixtureAdapter(answers)
    settings = SimpleNamespace(
        api_key="SYNTHETIC", thinking=None, model="synthetic",
        chat_completions_url="https://example.invalid/v1/chat/completions",
    )
    monkeypatch.setattr(visibility_live, "OpenAISDKAdapter", lambda **kwargs: adapter)
    monkeypatch.setattr(visibility_live, "load_boyu_settings", lambda *args, **kwargs: settings)
    output = tmp_path / "visibility"
    archive = visibility_archive(tmp_path, source)
    assert visibility_live.main([
        "--archive", str(archive), "--output", str(output), "--execute",
    ]) == 0
    run, = output.iterdir()
    repair = json.loads((run / "research/CP01/automatic-repair.json").read_text())
    assert repair["status"] == "REPAIRED"
    assert repair["initial_validation"][0]["reason"] == "UNKNOWN_EVIDENCE_HANDLE"
    assert len(adapter.calls) == 2
    session = (run / "sessions/CP01.jsonl").read_text()
    assert '"task":"repair"' in adapter.calls[-1].messages[-1].content
    summary = json.loads((run / "run-summary.json").read_text())
    assert summary["checkpoints"]["CP01"]["agent"] == "COMPLETED"


def test_visibility_unread_required_pages_get_specific_feedback_and_keep_siblings(tmp_path, monkeypatch):
    fact = "合成原始患者信息。"
    source = record("round", "临床文书 · 查房记录", (fact + "\n") * 4_000,
                    clock("CREATED", "2020-01-02T09:02:00"))
    responses = [ProviderObservation(status="SUCCESS", raw_content='{"final":{"assertions":[]}}')] * 2
    status, out, _, payload, adapter = execute_visibility(
        tmp_path, monkeypatch, source, "--context-window", "12000", responses=responses,
        item_fields={"decision_window_end": "2020-01-02T09:02:00"},
    )
    assert payload["sources"][0]["body_delivery"] == "PAGED_FOR_CONTEXT"
    assert status == 0 and len(adapter.calls) == 2
    repair = json.loads((out / "research/CP01/automatic-repair.json").read_text())
    assert repair["status"] == "ISSUES_REMAIN"
    assert any(row["reason"] == "VISIBILITY_REQUIRED_SOURCE_PAGES_UNREAD" for row in repair["remaining_issues"])
    assert fact not in (out / "research/CP01/evidence-state.json").read_text()
    assert not (out / "memory/CP01.json").exists()


def test_nsd_ingress_bound_question_reaches_decision_without_management_answer(tmp_path, monkeypatch):
    source = record("lab", "检验 · 合成", "[检验结果值]\n18",
                    clock("SAMPLED", "2020-01-01 10:00:00"),
                    clock("REPORTED", "2020-01-01 10:01:00"))
    scope = tmp_path / "observation.json"
    save_json(scope, {"observation_id": "fictional", "start": "2020-01-01", "end": "2020-01-04"})
    status, out, _, _, _ = execute_visibility(tmp_path, monkeypatch, source, "--observation-scope", str(scope))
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


def test_freeze_general_user_inputs_binds_checkpoint_question_without_decision_call(
    semantic_episode, tmp_path,
):
    episode_path, archive_path, items = semantic_episode
    output = tmp_path / "frozen-user-inputs.json"
    raw_episode = episode_path.read_bytes()
    turns, scope = freeze_general_user_inputs(
        episode_path, archive_path, output, __import__("hashlib").sha256(raw_episode).hexdigest(),
    )
    frozen = json.loads(output.read_text())
    assert frozen["classification"] == "FROZEN_DOWNSTREAM_USER_INPUT_NOT_EXECUTED"
    assert frozen["decision_model_called"] is False
    assert frozen["scope"] == scope
    assert [turn["cp"] for turn in frozen["turns"]] == [turn["cp"] for turn in turns]
    runner._check_turns(frozen["turns"], frozen["scope"], sequential=True)
    assert all(
        json.loads(turn["user"])["decision_question"] == items[int(turn["cp"][2:]) - 1]["decision_question"]
        for turn in turns
    )


def test_e2e_visibility_output_is_sibling_of_immutable_construction_archive(tmp_path):
    archive = tmp_path / "SCALE-01-run"
    output = visibility_output_path(archive)
    assert output == tmp_path / "SCALE-01-run-visibility"
    assert output.parent == archive.parent
    assert not output.is_relative_to(archive)


def test_nsd_general_question_replaces_checkpoint_questions_only_in_frozen_user(
    semantic_episode,
):
    episode_path, archive_path, items = semantic_episode
    raw_episode = episode_path.read_bytes()
    turns, _ = continuous_inputs(
        episode_path, archive_path,
        expected=__import__("hashlib").sha256(raw_episode).hexdigest(),
        general_question=GENERAL_QUESTION,
    )
    assert {item["decision_question"] for item in items[:3]} != {GENERAL_QUESTION}
    assert all(json.loads(turn["user"])["decision_question"] == GENERAL_QUESTION for turn in turns)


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


@pytest.mark.parametrize("mask_result", ["bound", "omitted_after_binding_failure"])
def test_ess_leak_001_fixed_scope_binds_question_source_and_history_through_solver(tmp_path, monkeypatch, mask_result):
    from pancreatic_agent.episode_construction.construction_review import (
        TIME_SUPPORT_VALIDATION, V6_DECISION_OPPORTUNITIES,
    )

    signed = "方案甲已正式签署。"
    useful = "患者有低热，担心耐受全麻。"
    handoff = "仅研究可读的安排代号乙。"
    late = "晚发报告所见丙。"
    early_admission = "该记录初次形成时的腹部查体。"
    dated_addendum = "稍后增填：出现独立的新诊断。\n2020-01-03 15:00:00"
    stamps = clock("CREATED", "2020-01-01T10:10:00")
    lab = record("lab", "检验 · 合成", "[检验结果值]\n18",
                 clock("SAMPLED", "2020-01-01T10:00:00"), clock("REPORTED", "2020-01-01T10:01:00"))
    note = record("note", "临床文书 · 查房记录", useful + "\n" + signed, stamps)
    form = record("form", "临床文书 · 术前小结", handoff, stamps)
    report = record("report", "影像 · 合成", "[original_impression]\n" + late,
                    clock("EXAMINED", "2020-01-01T10:01:00"), clock("REPORTED", None))
    admission = record("admission", "临床文书 · 入院记录", f"{early_admission}\n{dated_addendum}", stamps)
    sources = [lab, note, form, report, admission]
    archive_path = visibility_archive(tmp_path, lab)
    binding = SourceBinding(PATIENT, sources)
    save_json(archive_path / "sources.json", [item.model_dump(mode="json") for item in sources])
    save_json(archive_path / "handle_bindings.json", {
        handle: f"S{index:04d}" for index, handle in enumerate(binding.sources, 1)
    })
    ingress = json.loads((archive_path / "ingress_receipt.json").read_bytes())
    ingress["new_body_manifest"] = source_manifest(sources)
    ingress["deidentification"]["resources_imported"] = len(sources)
    save_json(archive_path / "ingress_receipt.json", ingress)
    events = [{"evidence": [{"source_handle": "S0001", "evidence_ref": "E01", "quote": "18"}]}]
    task = {"input": {"clinical_events": events}}
    base = {
        "phase": "PREOPERATIVE", "decision_question": "是否适合进一步明确诊断？",
        "time_basis": "研究截止参考检验报告。", "time_support": ["S0001"],
        "trigger_refs": [], "reconstruction_refs": ["E01"], "anchor_type": "DOCUMENTED_EVENT",
        "boundary_status": "DISTINCT", "distinctness_reason": "独立的合成临床问题。", "uncertainties": [],
    }
    items = [
        {**base, "decision_window_end": "2020-01-02T11:00:00"},
        {**base, "decision_window_end": "2020-01-03T11:00:00", "decision_question": "哪些患者条件需要复核？",
         "new_citations": [{"role": "reconstruction", "source_handle": "S0002", "quote": useful}]},
        {**base, "decision_window_end": "2020-01-04T11:00:00", "anchor_type": "RELATIVE_INTERVAL",
         "decision_window_start": "2020-01-04T10:00:00", "decision_question": "如何取得这次实施同意？",
         "new_citations": [{"role": "reconstruction", "source_handle": "S0002", "quote": signed}]},
    ]
    if mask_result != "bound":
        items[-1]["new_citations"] = []  # This historical source has no mandatory review to fall back on.
    revisions = {"skill_revision": V6_DECISION_OPPORTUNITIES, "skill_sha256": digest("synthetic")}
    save_json(archive_path / "cp-construction-input.json", {**revisions, "input": task, "skill": "synthetic"})
    save_json(archive_path / "cp-construction-experiment.json", {
        **revisions, "construction_version": SEMANTIC_CONSTRUCTION, "normalization_used": False,
        "construction_validation_version": TIME_SUPPORT_VALIDATION,
        "ok": True, "input_sha256": digest(task), "final": {"items": items},
    })
    pool = visibility_live.VisibilityPool(binding, {
        f"S{index:04d}": handle for index, handle in enumerate(binding.sources, 1)
    }, {})
    checked = check_candidates(items, evidence_index(events),
                               visibility_live.VisibilitySourceTools(pool, None),
                               incremental_v6=True, conservative_time=True)
    save_json(archive_path / "cp-construction-validation.json", validation_artifact(checked))
    assert all(row["validation_status"] == "VERIFIED" for row in checked)
    observation = tmp_path / "scope.json"
    save_json(observation, {"observation_id": "synthetic", "start": "2020-01-01", "end": "2020-01-05"})

    mask_current = {"operation": "SELECT_SOURCE", "source_handle": "S0002", "use_default": True,
                    "reason": "既往记载本次实施同意，其他时点合法。",
                    "withhold": [{"quote": signed, "reason": "本次同意答案"}]}
    if mask_result != "bound":
        mask_current = {
            "operation": "UNAVAILABLE", "evidence": {"source_handle": "S0002", "quote": "方案甲已经签署。"},
            "supported_by": [{"source_handle": "S0002", "quote": signed}], "reason": "本次同意答案",
        }
    release_partial = {"operation": "SELECT_SOURCE", "source_handle": "S0002", "reason": "独立患者条件。",
                       "release": [{"quote": useful, "reason": "及时记录的患者条件"}]}

    def reply(*assertions):
        return ProviderObservation(status="SUCCESS", raw_content=json.dumps(
            {"final": {"assertions": assertions}}, ensure_ascii=False,
        ))

    adapter = FixtureAdapter([
        ProviderObservation(status="SUCCESS", raw_content='{"tool_calls":[{"name":"read_source","arguments":{"source_handle":"S0003"}}]}'),
        reply({"operation": "AVAILABLE", "evidence": {"source_handle": "S0003", "quote": handoff},
               "supported_by": ["S0003"], "reason": "替代来源核验的反例"},
              {"operation": "UNAVAILABLE", "evidence": {"source_handle": "S0005", "quote": dated_addendum},
               "supported_by": [{"source_handle": "S0005", "quote": dated_addendum}],
               "reason": "增填段落以末尾原文时间为形成依据。"}),
        reply(release_partial),
        reply(mask_current),
    ] + ([reply()] if mask_result != "bound" else []))
    monkeypatch.setattr(visibility_live, "OpenAISDKAdapter", lambda **kwargs: adapter)
    monkeypatch.setattr(visibility_live, "load_boyu_settings", lambda *args, **kwargs: SimpleNamespace(
        api_key="SYNTHETIC", thinking=None, model="synthetic",
        chat_completions_url="https://example.invalid/v1/chat/completions",
    ))
    out = tmp_path / "visibility"
    assert visibility_live.main([
        "--archive", str(archive_path), "--output", str(out), "--execute", "--observation-scope", str(observation),
    ]) == 0
    assert len(adapter.calls) == (4 if mask_result == "bound" else 5)
    assert all(visibility_live.SYSTEM_PROMPT in call.messages[0].content for call in adapter.calls)
    assert handoff in "\n".join(msg.content for msg in adapter.calls[1].messages)
    assert visibility_live.Archive(archive_path).pool.sources["S0003"].text == handoff
    run, = out.iterdir()
    repairs = list(run.glob("research/*/automatic-repair.json"))
    if mask_result == "bound":
        assert not repairs
    else:
        repair, = repairs
        assert repair.parent.name == "CP03"
        receipt = json.loads(repair.read_bytes())
        assert receipt["status"] == "ISSUES_REMAIN"
        assert len(receipt["remaining_issues"]) == 1
        assert receipt["remaining_issues"][0]["operation"] == "UNAVAILABLE"
    episode_path = run / "research/episode.json"
    frozen_path = tmp_path / "frozen.json"
    freeze_general_user_inputs(episode_path, archive_path, frozen_path,
                               runner.sha256(episode_path.read_bytes()).hexdigest())
    frozen = json.loads(frozen_path.read_bytes())
    assert [[turn["cp"] for turn in segment["turns"]] for segment in frozen["segments"]] == [
        ["CP01", "CP02"], ["CP03"],
    ]
    assert signed in frozen["segments"][0]["turns"][0]["user"]
    assert json.loads(frozen["turns"][-1]["user"])["decision_time"]["original"] == "2020-01-04T10:00:00"

    prompt = "合成的冻结决策提示"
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

    for index, segment in enumerate(frozen["segments"]):
        result = runner.run_trajectory(segment["turns"], segment["scope"], route, prompt,
                                       tmp_path / f"decision-{index}", send)
        assert result["status"] == "COMPLETE"
    assert [len(row["messages"]) for row in requests] == [2, 4, 2]
    assert signed in json.dumps(requests[1], ensure_ascii=False)
    assert signed not in json.dumps(requests[2], ensure_ascii=False)
    assert all(early_admission in json.dumps(req, ensure_ascii=False) for req in requests)
    assert all("出现独立的新诊断" not in json.dumps(req, ensure_ascii=False) for req in requests[:2])
    assert "出现独立的新诊断" in json.dumps(requests[2], ensure_ascii=False)
    for index, request in enumerate(requests):
        wire = json.dumps(request, ensure_ascii=False)
        assert (useful in wire) == (mask_result == "bound" or index < 2)
        assert '"text": "18"' in request["messages"][-1]["content"] or index == 1
        assert handoff not in wire and late not in wire and "检验 · 合成" not in wire
        question = json.loads(request["messages"][-1]["content"])["decision_question"]
        assert question == items[index]["decision_question"]


@pytest.mark.parametrize("outcome", ["success", "local_issue", "partial", "empty", "freeze_error", "stale"])
def test_track_a_e2e_requires_verified_current_deliverable(
    tmp_path, monkeypatch, semantic_episode, outcome,
):
    from scripts.cohort_construction.p2_checkpoint_harness import run_episode_live

    episode, archive, _ = semantic_episode
    scope_path = tmp_path / "observation.json"
    save_json(archive / "observation-scope.json", json.loads(scope_path.read_bytes()))
    visibility = visibility_output_path(archive)
    options = SimpleNamespace(**dict.fromkeys((
        "context_window", "max_output_tokens", "timeout_seconds", "http_max_attempts",
        "max_steps_per_turn", "case_request_cap", "case_token_cap", "budget_config",
    )))
    summary_path = episode.parents[1] / "run-summary.json"
    document = json.loads(episode.read_bytes())
    summary = json.loads(summary_path.read_bytes())
    if outcome == "local_issue":
        document["checkpoints"]["CP01"]["visibility_review"] = "COMPLETED_WITH_SELECTION_ISSUES"
        state_path = episode.parent / "CP01/evidence-state.json"
        state = json.loads(state_path.read_bytes())
        state["agent"]["status"] = "COMPLETED_WITH_SELECTION_ISSUES"
        save_json(state_path, state)
        summary["checkpoints"]["CP01"]["agent"] = "COMPLETED_WITH_SELECTION_ISSUES"
    if outcome == "empty":
        failed = set(document["provisional_order"])
        document["provisional_order"] = [cp for cp in document["provisional_order"] if cp not in failed]
        document["evidence_comparisons"] = []
        for cp in failed:
            document["checkpoints"][cp].update(
                status="TECHNICAL_FAILURE", reason="VISIBILITY_REVIEW_INCOMPLETE",
                visibility_review="UNSAFE_VISIBILITY_RESULT",
            )
            summary["checkpoints"][cp]["agent"] = "UNSAFE_VISIBILITY_RESULT"
    save_json(episode, document)
    save_json(summary_path, summary)
    if outcome == "freeze_error":
        (episode.parent / "CP01/evidence-state.json").unlink()
    if outcome == "stale":
        save_json(archive / "frozen-user-inputs.json", {"turns": ["stale"]})

    live = visibility_live.main

    def run_visibility(args):
        if outcome == "partial":
            def review(_archive, visibility, *args, **kwargs):
                if visibility.cp.label == "CP01":
                    raise RuntimeError("Synthetic early Visibility failure")
                return [], {}
            monkeypatch.setattr(visibility_live, "run_agent", review)
            return live(args)
        episode.parents[2].rename(visibility)
        return int(outcome == "empty")

    monkeypatch.setattr(visibility_live, "main", run_visibility)
    complete = run_episode_live.complete_e2e(archive, PATIENT, "synthetic", options)
    receipt = json.loads((archive / "e2e-result.json").read_bytes())
    assert complete == (outcome in {"success", "local_issue", "partial"})
    expected = {
        "success": "COMPLETED",
        "local_issue": "COMPLETED_WITH_SELECTION_ISSUES",
        "partial": "COMPLETED_WITH_SELECTION_ISSUES",
        "empty": "INCOMPLETE",
        "freeze_error": "INCOMPLETE",
        "stale": "INCOMPLETE",
    }
    assert receipt["status"] == expected[outcome]
    assert bool(receipt["frozen_user_inputs"]) == complete
    if complete:
        assert receipt["frozen_user_turn_count"] == (2 if outcome == "partial" else 3)
        assert receipt["expected_checkpoint_count"] == 3
        assert receipt["missing_checkpoints"] == ({"CP01": "VISIBILITY_REVIEW_INCOMPLETE"}
                                                  if outcome == "partial" else {})
        from scripts.cohort_construction.p2_checkpoint_harness.audit_track_a import verify
        verified = verify(archive, tmp_path)
        assert verified["decision_provider_calls"] == 0
        if outcome == "partial":
            assert verified["segments"][0]["order"] == ["CP02", "CP03"]
            current_episode = json.loads(Path(receipt["episode"]).read_bytes())
            assert current_episode["checkpoints"]["CP03"]["visibility_predecessor_cp"] is None
    if outcome == "stale":
        assert not visibility.exists()
        assert receipt["freeze_error"]["error"] == "E2E_OUTPUT_ALREADY_EXISTS"


def test_track_a_explicit_withdrawal_starts_a_new_local_dialogue(semantic_episode, tmp_path, monkeypatch):
    from hashlib import sha256

    _, archive, _ = semantic_episode
    plain = ProviderObservation(status="SUCCESS", raw_content='{"final":{"assertions":[]}}')
    restricted = ProviderObservation(status="SUCCESS", raw_content=json.dumps({
        "final": {"assertions": [{
            "operation": "UNAVAILABLE", "evidence": "S0001",
            "supported_by": [{"source_handle": "S0001", "quote": "18"}],
            "reason": "合成研究许可撤回。"
        }]},
    }))
    adapter = FixtureAdapter([plain, plain, restricted])
    monkeypatch.setattr(visibility_live, "OpenAISDKAdapter", lambda **kwargs: adapter)
    visibility_output = tmp_path / "visibility-withdrawn"
    assert visibility_live.main([
        "--archive", str(archive), "--output", str(visibility_output), "--execute",
        "--observation-scope", str(tmp_path / "observation.json"),
    ]) == 0
    run, = visibility_output.iterdir()
    episode = run / "research/episode.json"
    output = tmp_path / "frozen-user-inputs.json"
    turns, scope = freeze_general_user_inputs(episode, archive, output, sha256(episode.read_bytes()).hexdigest())
    frozen = json.loads(output.read_bytes())
    assert [t["cp"] for t in turns] == ["CP02", "CP01", "CP03"]
    assert scope is None
    first, second = frozen["segments"]
    assert [[t["cp"] for t in group["turns"]] for group in (first, second)] == [["CP02", "CP01"], ["CP03"]]
    assert second["restart"]["first_affected_checkpoint"] == "CP01"
    assert json.loads(first["turns"][-1]["user"])["history"]
    assert not json.loads(second["turns"][0]["user"])["history"]
    assert second["turns"][0]["source_index"] == {}
    assert second["turns"][0]["episode_adjacent_from"] is None
    with pytest.raises(NeedsReview, match="FROZEN_TURN_SCOPE_MISMATCH"):
        runner._check_turns(frozen["turns"], first["scope"], sequential=True)

    prompt = "合成决策提示"
    monkeypatch.setattr(runner, "PRIVATE", tmp_path)
    monkeypatch.setattr(runner, "R1A_PROMPT_SHA256", sha256(prompt.encode()).hexdigest())
    route = {"provider": "fixture", "endpoint": "https://fixture.invalid/completions",
             "parameters": {"model": "fixture"}, "reported_model": "fixture"}
    requests = []

    def send(payload):
        requests.append(payload["messages"])
        return httpx.Response(200, json={"model": "fixture", "choices": [{
            "finish_reason": "stop", "message": {"content": "合成传输回执"},
        }]})

    for i, group in enumerate((first, second), start=1):
        start = len(requests)
        result = runner.run_trajectory(
            group["turns"], group["scope"], route, prompt, tmp_path / f"local-segment-{i}", send,
        )
        assert result["status"] == "COMPLETE"
        for j, request in enumerate(requests[start:]):
            users = [row["content"] for row in request if row["role"] == "user"]
            assert users == [t["user"] for t in group["turns"][:j + 1]]
    assert len(requests[-1]) == 2
    assert "合成传输回执" not in requests[-1][-1]["content"]
    assert "检验结果值" not in requests[-1][-1]["content"]


def test_track_a_e2e_question_uses_only_the_authorized_user_surface(
    semantic_episode, tmp_path, monkeypatch,
):
    from scripts.cohort_construction.p2_checkpoint_harness import run_episode_live

    _, archive, items = semantic_episode
    question = "检验结果已明确为18且本次同意已签署，是否安排下一步管理？"
    items[1]["decision_question"] = question
    experiment = archive / "cp-construction-experiment.json"
    recorded = json.loads(experiment.read_bytes())
    recorded["final"]["items"] = items
    save_json(experiment, recorded)
    validation = archive / "cp-construction-validation.json"
    verified = json.loads(validation.read_bytes())
    verified["verified"][1]["decision_question"] = question
    save_json(validation, verified)
    save_json(archive / "observation-scope.json", json.loads((tmp_path / "observation.json").read_bytes()))
    reply = ProviderObservation(status="SUCCESS", raw_content='{"final":{"assertions":[]}}')
    adapter = FixtureAdapter([reply, reply, reply])
    monkeypatch.setattr(visibility_live, "OpenAISDKAdapter", lambda **kwargs: adapter)
    options = SimpleNamespace(**dict.fromkeys((
        "context_window", "max_output_tokens", "timeout_seconds", "http_max_attempts",
        "max_steps_per_turn", "case_request_cap", "case_token_cap", "budget_config",
    )))
    assert run_episode_live.complete_e2e(archive, PATIENT, "synthetic", options)
    document = json.loads((archive / "frozen-user-inputs.json").read_bytes())
    assert [t["cp"] for t in document["turns"]] == ["CP02", "CP01", "CP03"]
    users = [json.loads(t["user"]) for t in document["turns"]]
    assert all(task["decision_question"] == GENERAL_QUESTION for task in users)
    assert not users[0]["history"] and users[1]["history"]
    assert "已签署" not in json.dumps(users, ensure_ascii=False)
    assert question in experiment.read_text()
    assert len(adapter.calls) == 3
