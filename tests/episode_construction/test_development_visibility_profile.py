"""Synthetic coverage for the V6 archive's independent visibility execution."""

import json
from types import SimpleNamespace

from pancreatic_agent.episode_construction import visibility_live
from pancreatic_agent.episode_construction.binding import SourceBinding
from pancreatic_agent.episode_construction.live import save_json, source_manifest
from pancreatic_agent.episode_construction.runtime import digest
from pancreatic_agent.sequential.model_gateway import ProviderObservation

from test_development_live import FixtureAdapter
from test_evidence_visibility import PATIENT, clock, record


def visibility_archive(tmp_path, source):
    path = tmp_path / "archive"
    task = {"input": {"clinical_events": []}}
    artifacts = {
        "ingress_receipt": {
            "patient_alias": PATIENT,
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
            "input_sha256": digest(task), "final": {"items": [{"decision_window_end": "2020-01-02"}]},
        },
        "cp-construction-validation": {"verified": [{"item_index": 0}]},
    }
    for name, value in artifacts.items():
        save_json(path / f"{name}.json", value)
    return path


def execute_visibility(tmp_path, monkeypatch, source, *args):
    archive = visibility_archive(tmp_path, source)
    adapter = FixtureAdapter([ProviderObservation(status="SUCCESS", raw_content='{"final":{"assertions":[]}}')])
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


def test_ep12_profile_005_archive_limits_do_not_override_live_visibility(tmp_path, monkeypatch):
    source = record("lab", "检验 · 合成", "[检验结果值]\n18\n[合成附注]\n完整原文。",
                    clock("REPORTED", "2020-01-01 10:01:00"))
    status, out, request, payload = execute_visibility(tmp_path, monkeypatch, source)
    assert status == 0
    row = payload["sources"][0]
    assert row["body_delivery"] == "PAGED_ON_DEMAND"
    assert "text" not in row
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
