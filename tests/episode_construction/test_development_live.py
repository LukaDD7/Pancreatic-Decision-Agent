"""Short offline checks of the single-case development entry point."""

import asyncio
import gzip
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import httpx
import openai
import pytest

from pancreatic_agent.contracts.pdac_v21.common import Usage
from pancreatic_agent.episode_construction import budget, live, visibility_live
from pancreatic_agent.episode_construction.budget import DEFAULT_DEVELOPMENT_MODEL, EpisodeExecutionProfile
from pancreatic_agent.episode_construction.runtime import digest
from pancreatic_agent.sequential.model_gateway import (
    ProviderObservation, StaticProviderAdapter, UnifiedModelGateway,
)
from pancreatic_agent.sequential.persistence import (
    ArtifactRepository, ModelInvocationUnresolved, RunRepository,
)
from scripts.cohort_construction.p2_checkpoint_harness.agent import REPLY_PROTOCOL, _read_reply
from scripts.cohort_construction.p2_checkpoint_harness import run_episode_live as cli
from test_normalization_v12 import adjudication, no_network, observation


ALIAS = "SCALE-01"
BODY = "Synthetic MDT reassessment. Defer resection."
QUOTE = "Defer resection."
DISCOVERY = {
    "statement": "The synthetic MDT deferred resection.",
    "event_kind": "ACTUAL_DECISION", "scope": "YES",
    "citations": [{"source_handle": "S0001", "quote": BODY}],
}
QUOTE_TOOL = ProviderObservation(status="SUCCESS", raw_content=json.dumps({
    "tool_calls": [{"name": "bind_candidate_quote", "arguments": {
        "candidate_handle": "E0001", "source_handle": "S0001", "quote": QUOTE,
    }}],
}))
NORMALIZATION = {"candidate_handle": "E0001", "units": [{
    "primary_question_id": "DQ10", "candidate_role": "POTENTIAL_DECISION_OPPORTUNITY",
    "pathway_relevance": "DIRECT_CURATIVE_RESECTION_PATHWAY",
    "evidence_refs": ["E0001-Q0002"],
}]}
LIFECYCLE = {
    "candidate_handle": "C0001", "semantic_disposition": "START",
    "boundary_basis": "GOAL_ACTIVATED", "candidate_relationships": ["C0001"],
    "citations": DISCOVERY["citations"], "reason": "Synthetic boundary",
}


class FixtureAdapter(StaticProviderAdapter):
    async def aclose(self):
        pass


@pytest.fixture
def retry_delays(monkeypatch):
    delays = []

    async def sleep(seconds):
        delays.append(seconds)

    def gateway(*args, **kwargs):
        return UnifiedModelGateway(*args, sleeper=sleep, **kwargs)

    monkeypatch.setattr(cli, "UnifiedModelGateway", gateway)
    return delays


@pytest.fixture
def development_cli(tmp_path, monkeypatch, retry_delays):
    package = tmp_path / "delivery"
    delivery = package / "annex" / ALIAS / "aliased_sources.json"
    delivery.parent.mkdir(parents=True)
    delivery.write_text(json.dumps({"patient_alias": ALIAS, "sources": [{
        "key": "synthetic-1", "version": "1", "text": BODY,
        "text_sha256": hashlib.sha256(BODY.encode()).hexdigest(),
        "type": "MDT", "channel": "ORIGINAL",
    }]}))
    manifest = package / "packaging" / "delivery_file_index.json"
    manifest.parent.mkdir()
    manifest.write_text(json.dumps({"files": [{
        "file": delivery.relative_to(package).as_posix(),
        "byte_size": delivery.stat().st_size,
        "sha256": hashlib.sha256(delivery.read_bytes()).hexdigest(),
    }]}))
    settings = SimpleNamespace(
        api_key="SYNTHETIC", chat_completions_url="https://example.invalid/v1/chat/completions",
        thinking=None, model=DEFAULT_DEVELOPMENT_MODEL,
    )
    monkeypatch.setattr(cli, "load_boyu_settings", lambda **kwargs: settings)
    output = tmp_path / "experiments"
    output.mkdir()

    def run(observations, *args, expected_status=0):
        adapter = FixtureAdapter(observations)
        monkeypatch.setattr(cli, "OpenAISDKAdapter", lambda **kwargs: adapter)
        before = set(output.iterdir())
        assert cli.main(["--patient", ALIAS, "--package", str(package), "--output", str(output), *args]) == expected_status
        created, = set(output.iterdir()) - before
        return created, adapter

    return run, delivery, output


def test_independent_development_ignores_historical_unknown(development_cli, tmp_path):
    run, delivery, output = development_cli
    _, sources, ingress = live.prepare_sources(delivery, tmp_path / "old-ingress", authorization_basis="TEST")
    ledger = output / "runs.sqlite3"
    repo = RunRepository(ledger, ArtifactRepository(tmp_path / "old-artifacts"))
    gateway = UnifiedModelGateway(StaticProviderAdapter([TimeoutError("synthetic timeout")]), repository=repo)
    old = live.LiveCase(alias=ALIAS, sources=sources, ingress=ingress, root=cli.REPO_ROOT,
                        out=tmp_path / "old-case", repository=repo, gateway=gateway,
                        model="synthetic-model", data_origin="SYNTHETIC")
    try:
        with pytest.raises(ModelInvocationUnresolved):
            old.run(stop_after="discovery")
        usage = json.loads(repo.connection.execute("SELECT usage_json FROM model_invocations").fetchone()[0])
        assert usage == {"status": "UNKNOWN", "prompt_tokens": None, "completion_tokens": None, "total_tokens": None}
    finally:
        old.harness.close()
        repo.close()
    historical_bytes = ledger.read_bytes()

    fresh, adapter = run([observation([DISCOVERY])], "--stop-after", "discovery")
    result = json.loads((fresh / "result.json").read_text())
    config = json.loads((fresh / "run_config.json").read_text())
    assert result["live_run_id"] != old.run_id
    assert result["completed_through"] == "discovery"
    assert len(adapter.calls) == result["real_model_requests"] == 1
    assert all(config["budget"][key] is None for key in live.CUMULATIVE_BUDGET_FIELDS)
    assert ledger.read_bytes() == historical_bytes

    failed, adapter = run([TimeoutError("first timeout"), TimeoutError("second timeout")], expected_status=2)
    call = json.loads((failed / "calls.jsonl").read_text())
    assert call["status"] == "EXTERNAL_OUTCOME_UNKNOWN"
    assert call["usage"]["total_tokens"] is None
    assert call["unknown_outcome_attempts"] == [1, 2]
    assert call["possible_duplicate_execution_or_billing"]
    assert len(adapter.calls) == 2


def test_ingress_filters_standalone_consent_by_metadata_and_keeps_clinical_note(tmp_path, development_cli):
    _, delivery, _ = development_cli
    document = json.loads(delivery.read_text())
    additions = [
        ("consent-summary", "临床文书 · 汇总：术前知情同意书", "签署手术同意。"),
        ("biospecimen-consent", "临床文书 · 样本库知情同意书", "同意样本入库。"),
        ("admin-consent", "行政文书 · 数据使用同意书", "同意数据用途。"),
        ("clinical-note", "临床文书 · 住院医师病程记录", "患者拒绝治疗并表示不同意手术。"),
        ("pathology", "病理 · 原始病理报告", "肿瘤组织病理结果。"),
    ]
    for key, document_type, text in additions:
        document["sources"].append({
            "key": key, "version": "1", "text": text,
            "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "type": document_type, "channel": "ORIGINAL",
        })
    title_only_text = "独立知情同意书内容。"
    document["sources"].append({
        "key": "consent-title-only", "version": "1", "text": title_only_text,
        "text_sha256": hashlib.sha256(title_only_text.encode()).hexdigest(),
        "clinical_source_type": "临床文书 · 汇总", "source_title": "开腹胰腺术前知情同意书",
        "channel": "ORIGINAL",
    })
    preference_text = "患者拒绝知情同意并暂缓手术。"
    document["sources"].append({
        "key": "preference-title", "version": "1", "text": preference_text,
        "text_sha256": hashlib.sha256(preference_text.encode()).hexdigest(),
        "clinical_source_type": "临床文书 · 病程记录", "source_title": "患者拒绝知情同意并暂缓手术",
        "channel": "ORIGINAL",
    })
    titled_form = "施行手术知情同意书\n拟行手术及麻醉方式。"
    document["sources"].append({
        "key": "procedure-form-heading", "version": "1", "text": titled_form,
        "text_sha256": hashlib.sha256(titled_form.encode()).hexdigest(),
        "clinical_source_type": "临床文书 · 胰十二指肠切除术", "channel": "ORIGINAL",
    })
    clinical_preference = "术前讨论\n患者拒绝手术，并表示尚未签署手术知情同意书。"
    document["sources"].append({
        "key": "clinical-preference-heading", "version": "1", "text": clinical_preference,
        "text_sha256": hashlib.sha256(clinical_preference.encode()).hexdigest(),
        "clinical_source_type": "临床文书 · 术前讨论", "channel": "ORIGINAL",
    })
    delivery.write_text(json.dumps(document, ensure_ascii=False))
    manifest_path = delivery.parents[2] / "packaging" / "delivery_file_index.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][0].update(
        byte_size=delivery.stat().st_size,
        sha256=hashlib.sha256(delivery.read_bytes()).hexdigest(),
    )
    manifest_path.write_text(json.dumps(manifest))

    output = tmp_path / "ingress"
    _, sources, receipt = live.prepare_sources(
        delivery, output, authorization_basis="TEST", expected_alias=ALIAS,
    )

    assert len(sources) == 5
    assert any("患者拒绝治疗并表示不同意手术。" in source.text for source in sources)
    assert any(source.source_id == '["preference-title","1"]' for source in sources)
    assert any(source.source_id == '["clinical-preference-heading","1"]' for source in sources)
    assert not any(source.source_id == '["procedure-form-heading","1"]' for source in sources)
    assert any("病理结果" in source.text for source in sources)
    assert receipt["delivery_source_count"] == 10
    assert receipt["research_input_source_count"] == 5
    filtered = json.loads((output / "source-filter.json").read_text())
    assert filtered["policy_version"] == "research-source-filter-v2"
    assert filtered["body_scanned"] == "FIRST_NONEMPTY_LINE_ONLY_FOR_EXPLICIT_TITLE"
    statuses = {row["clinical_source_type"]: row for row in filtered["sources"]}
    assert statuses["临床文书 · 汇总：术前知情同意书"]["reason"] == "INDEPENDENT_CONSENT_FORM"
    assert statuses["临床文书 · 样本库知情同意书"]["reason"] == "UNRELATED_BIOSPECIMEN_CONSENT"
    assert statuses["行政文书 · 数据使用同意书"]["reason"] == "INDEPENDENT_CONSENT_FORM"
    assert statuses["临床文书 · 住院医师病程记录"]["status"] == "RETAINED"
    assert statuses["临床文书 · 汇总"]["source_title"] == "开腹胰腺术前知情同意书"
    assert statuses["临床文书 · 汇总"]["reason"] == "INDEPENDENT_CONSENT_FORM"
    form = next(row for row in filtered["sources"] if row["source_ref"] == hashlib.sha256(
        live.canonical(["procedure-form-heading", "1"]).encode()
    ).hexdigest())
    assert form["status"] == "EXCLUDED"
    assert form["reason"] == "INDEPENDENT_CONSENT_FORM_EXPLICIT_DOCUMENT_HEADING"
    course_note = next(row for row in filtered["sources"] if row["source_ref"] == hashlib.sha256(
        live.canonical(["clinical-preference-heading", "1"]).encode()
    ).hexdigest())
    assert course_note["status"] == "RETAINED"


def test_ev015_construction_skill_question_examples():
    skill = (
        cli.REPO_ROOT
        / "scripts/cohort_construction/p2_checkpoint_harness/skills/episode-protocol-v1.2.1"
        / "cp-adjudication/SEMANTIC_RECONSTRUCTION.md"
    ).read_text(encoding="utf-8")
    assert "拟行 EUS + FNA 留在 observed_management" in skill
    assert "事实陈述必须有在截止前可取得的独立原文支撑" in skill
    assert "把 final.note 中识别出的独立管理机会落实到 final.items" in skill


def test_ep12_construction_013_generic_reply_protocol_preserves_stage_final_fields():
    assert "字段必须符合当前阶段的任务和 Schema" in REPLY_PROTOCOL
    assert "不要默认只填写 `note`" in REPLY_PROTOCOL
    final = {"final": {"items": [{"candidate": "CP01"}], "note": "已完成本阶段任务。"}}
    parsed, problem, shape = _read_reply(json.dumps(final), set())
    assert problem is None
    assert shape == "final"
    assert parsed["final"] == final["final"]


@pytest.mark.parametrize("named_sibling", [False, True])
def test_ep12_reply_001_unnamed_tool_cannot_corrupt_next_gateway_request(development_cli, named_sibling):
    run, _, _ = development_cli
    calls = [{"function": {"name": "", "arguments": "{}"}}]
    if named_sibling:
        calls.append({"name": "read_source", "arguments": {"source_handle": "S0001"}})
    malformed = ProviderObservation(status="SUCCESS", raw_content=json.dumps({"tool_calls": calls}))
    root, adapter = run([malformed, observation([DISCOVERY])], "--stop-after", "discovery")
    assert len(adapter.calls) == 2
    requests = [json.loads(p.read_text()) for p in (root / "requests").glob("*.request.json")]
    second = max(requests, key=lambda row: len(row["request"]["messages"]))
    messages = second["request"]["messages"]
    assert any("缺少有效工具名" in (m["content"] or "") for m in messages)
    assert sum(m["role"] == "tool" for m in messages) == int(named_sibling)
    assert all(call["function"]["name"] for m in messages for call in m.get("tool_calls", []))
    assert sum(row["status"] == "SUCCESS" for row in map(json.loads, (root / "calls.jsonl").read_text().splitlines())) == 2


def test_ep12_discovery_003_bare_tool_array_continues_discovery(development_cli):
    run, _, _ = development_cli
    raw = json.dumps([{"name": "read_source", "arguments": {"source_handle": "S0001"}}])
    tool_reply = ProviderObservation(status="SUCCESS", raw_content=raw)
    root, adapter = run([tool_reply, observation([DISCOVERY])], "--stop-after", "discovery")

    assert len(adapter.calls) == 2
    assert any(message.role == "tool" and BODY in message.content
               for message in adapter.calls[1].messages)
    assert json.loads((root / "result.json").read_text())["completed_through"] == "discovery"
    session, = (root / "harness/sessions").glob("discovery-*.jsonl")
    events = [json.loads(row) for row in session.read_text().splitlines()]
    assert any(event.get("payload", {}).get("shape") == "bare_tool_array" for event in events)
    results = [json.loads(file.read_text()) for file in (root / "requests").glob("*.result.json")]
    assert any(result["raw_content"] == raw and result["error_code"] == "PROVIDER_OUTPUT_NOT_OBJECT"
               for result in results)


@pytest.mark.parametrize("raw", [
    "[]",
    json.dumps([DISCOVERY]),
    '[{"final":{"items":[]}}]',
    '[{"tool_calls":[{"name":"unknown","arguments":{}}]}]',
    '[{"tool_calls":[{"name":"read_source","arguments":{}}]},{"text":"ambiguous"}]',
    '[{"name":"read_source","arguments":{}},{"name":"unknown","arguments":{}}]',
    '[{"name":"read_source","arguments":"{}"}]',
    '[{"name":"unknown","name":"read_source","arguments":{}}]',
])
def test_ep12_discovery_003_other_arrays_require_valid_final(development_cli, raw):
    run, _, _ = development_cli
    malformed = ProviderObservation(status="SUCCESS", raw_content=raw)
    root, adapter = run([malformed, malformed], "--stop-after", "discovery", expected_status=2)

    assert len(adapter.calls) == 2
    assert not any(message.role == "tool" for message in adapter.calls[1].messages)
    assert json.loads((root / "failure.json").read_text())["error"] == (
        "STAGE_NOT_COMPLETE:discovery:format_failed"
    )


def test_ess_reply_001_wrapped_construction_tool_reply_reaches_next_step(development_cli):
    run, _, _ = development_cli
    list_sources = {"tool_calls": [{"name": "list_sources", "arguments": {"limit": 1}}]}
    read_source = {"tool_calls": [{"name": "read_source", "arguments": {"source_handle": "S0001"}}]}
    finish = {"final": {"items": [], "no_cp_reason": "Synthetic source S0001 contains no independent management decision."}}
    raw = json.dumps([read_source])
    root, adapter = run(
        [
            observation([DISCOVERY]),
            ProviderObservation(status="SUCCESS", raw_content=json.dumps(list_sources)),
            ProviderObservation(status="SUCCESS", raw_content=raw),
            ProviderObservation(status="SUCCESS", raw_content=json.dumps(finish)),
        ],
        "--semantic-construction",
    )
    assert len(adapter.calls) == 4
    assert adapter.calls[2].messages[-1].role == "tool"
    assert adapter.calls[3].messages[-1].role == "tool"
    assert BODY in adapter.calls[3].messages[-1].content
    assert json.loads((root / "cp-construction-experiment.json").read_text())["final"] == finish["final"]
    session, = (root / "harness/sessions").glob("cp-construction-experiment*.jsonl")
    events = [json.loads(row) for row in session.read_text().splitlines()]
    assert any(event.get("payload", {}).get("shape") == "singleton_tool_envelope" for event in events)
    results = [json.loads(file.read_text()) for file in (root / "requests").glob("*.result.json")]
    assert any(result["raw_content"] == raw and result["error_code"] == "PROVIDER_OUTPUT_NOT_OBJECT"
               for result in results)


@pytest.mark.parametrize("model, temperature, context, output_limit, discovery_temperature", [
    ("deepseek-v4-pro-0813", 0.7, 1_000_000, 393_216, None),
    ("deepseek-v4-pro-0813", 0.7, 1_000_000, 393_216, 0.7),
    ("z-ai/glm-5.3", 0.7, 1_048_576, 131_072, None),
    ("kimi-k3.1-pro", 0.6, 351_897, 131_072, None),
    ("kimi-k3.1-pro", 0.6, 351_897, 131_072, 0.6),
    ("kimi-k2.6", 0.7, 170_000, 131_072, None),
])
def test_ep12_gateway_001_sdk_attempts_recover_and_keep_one_loop(
    development_cli, monkeypatch, retry_delays, tmp_path, model, temperature, context, output_limit,
    discovery_temperature,
):
    """The previous path stopped on either SDK exception and used a new loop per turn."""
    _, delivery, output = development_cli
    endpoint = "https://provider.example.test/v1"
    capabilities = tmp_path / "synthetic-provider-capabilities.json"
    verified_routes = json.loads(budget.PROVIDER_CAPABILITIES_PATH.read_text())
    route, = (row for row in verified_routes if row["model"] == model and row["thinking"] == "disabled")
    capabilities.write_text(json.dumps([{**route, "endpoint": endpoint}]))
    monkeypatch.setattr(budget, "PROVIDER_CAPABILITIES_PATH", capabilities)

    def settings(*, repo, default_model):
        return SimpleNamespace(
            api_key="SYNTHETIC", chat_completions_url=endpoint + "/chat/completions",
            thinking="disabled", model=default_model,
        )

    monkeypatch.setattr(cli, "load_boyu_settings", settings)
    real_sdk = openai.AsyncOpenAI
    clients, loops, close_loops, bodies = [], [], [], []
    answers = [
        observation([DISCOVERY]), QUOTE_TOOL, observation([NORMALIZATION]),
        observation([adjudication({"candidate_handle": "C0001"})]), observation([LIFECYCLE]),
    ]

    class Transport(httpx.MockTransport):
        async def aclose(self):
            close_loops.append(asyncio.get_running_loop())

    async def respond(request):
        loops.append(asyncio.get_running_loop())
        bodies.append(json.loads(request.content))
        if bodies[-1]["temperature"] != temperature:
            return httpx.Response(400, json={"error": {"message": "unexpected route temperature"}})
        if len(bodies) == 1:
            raise httpx.ConnectError("synthetic TLS failure")
        if len(bodies) == 2:
            raise httpx.ConnectTimeout("synthetic connect timeout")
        if len(bodies) == 3:
            raise httpx.ReadTimeout("synthetic missing reply")
        answer = answers.pop(0)
        common = {"id": f"completion-{len(bodies)}", "object": "chat.completion.chunk",
                  "created": 1, "model": "synthetic-model"}
        events = [
            {**common, "choices": [{"index": 0, "delta": {"role": "assistant", "content": answer.raw_content},
                                    "finish_reason": "stop"}]},
            {**common, "choices": [], "usage": {"prompt_tokens": 40, "completion_tokens": 5,
                                                "total_tokens": 45, "cost": "0.00017", "currency": "USD"}},
        ]
        body = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"x-request-id": f"http-{len(bodies)}",
                                            "content-type": "text/event-stream"}, text=body)

    def sdk(**kwargs):
        assert kwargs["max_retries"] == 0
        client = real_sdk(**kwargs, http_client=httpx.AsyncClient(transport=Transport(respond)))
        clients.append(client)
        return client

    monkeypatch.setattr(openai, "AsyncOpenAI", sdk)
    configuration = tmp_path / "discovery-budget.json"
    transport_config = {"transport_mode": "stream"}
    if discovery_temperature is not None:
        transport_config["discovery_temperature"] = discovery_temperature
    configuration.write_text(json.dumps(transport_config))
    assert cli.main(["--patient", ALIAS, "--package", str(delivery.parents[2]),
                     "--output", str(output), "--model", model,
                     "--stop-after", "episode-lifecycle", "--budget-config", str(configuration)]) == 0
    assert len(clients) == 1
    assert len(set(loops)) == 1 and close_loops == [loops[0]]
    assert bodies[0] == bodies[1] == bodies[2] == bodies[3]
    assert len(bodies) == 8 and not answers
    experiment, = output.iterdir()
    config = json.loads((experiment / "run_config.json").read_text())
    assert config["execution_profile"] == "development"
    assert config["model"] == config["provider_capacity"]["model"] == model
    assert {body["model"] for body in bodies} == {config["model"]}
    assert {body["temperature"] for body in bodies[:4]} == {
        temperature
    }
    assert {body["temperature"] for body in bodies[4:]} == {temperature}
    assert config["temperature"] == config["provider_capacity"]["temperature"] == temperature
    assert config["budget"]["effective_request_tokens"] == context
    assert config["request_input_token_limit"] == context - 2_001
    assert config["budget"]["max_output_tokens"] == bodies[0]["max_tokens"] == output_limit
    assert config["timeout_seconds"] == 1_800
    assert config["transport_mode"] == "stream"
    assert config["wait_for_provider_after_send"] is False
    assert config["timeout_policy"] == "SDK_AND_ATTEMPT_WALL_TIME"
    assert config["http_max_attempts"] == 4
    result = json.loads((experiment / "result.json").read_text())
    calls = [json.loads(line) for line in (experiment / "calls.jsonl").read_text().splitlines()]
    assert result["completed_through"] == "episode-lifecycle"
    assert result["real_model_requests"] == 8
    assert result["episode_membership"]
    assert {call["stage"] for call in calls} >= {"cp-adjudication", "episode-lifecycle"}
    first, *later = calls
    assert [a["reason_code"] for a in first["attempts"]] == [
        "PROVIDER_CONNECTION_FAILED_BEFORE_SEND", "PROVIDER_CONNECT_TIMEOUT_BEFORE_SEND",
        "PROVIDER_READ_TIMEOUT_OUTCOME_UNKNOWN", None,
    ]
    assert first["unknown_outcome_attempts"] == [3]
    assert first["possible_duplicate_execution_or_billing"]
    assert first["usage"]["total_tokens"] == 45
    assert first["provider_cost"]["amounts_by_currency"] == {"USD": "0.00017"}
    assert first["provider_cost"]["status"] == "PARTIAL"
    assert json.loads((experiment / "usage.json").read_text())["provider_cost"]["amounts_by_currency"] == {
        "USD": "0.00085",
    }
    assert all(not r["possible_duplicate_execution_or_billing"] for r in later)
    assert 2 <= retry_delays[0] <= 3 and 4 <= retry_delays[1] <= 5
    assert 8 <= retry_delays[2] <= 9
    receipts = sorted((experiment / "artifacts").glob(f"{first['invocation_id']}-attempt-*/*/*.json"))
    attempts = [json.loads(path.read_text()) for path in receipts]
    assert [a["possible_duplicate_execution_or_billing"] for a in attempts] == [False, False, False, True]
    assert attempts[0]["exception_type_chain"][-1]["type"] == "ConnectError"
    assert attempts[1]["exception_type_chain"][-1]["type"] == "ConnectTimeout"
    assert attempts[2]["exception_type_chain"][-1]["type"] == "ReadTimeout"
    assert attempts[2]["usage"]["total_tokens"] is None
    assert attempts[3]["http_request_id"] == "http-4" and attempts[3]["completion_id"] == "completion-4"


@pytest.mark.parametrize("mode", ["stream", "nonstream"])
def test_track_a_e2e_wire_transport_matches_frozen_profile(development_cli, monkeypatch, tmp_path, mode):
    from test_evidence_visibility import clock
    from scripts.cohort_construction.p2_checkpoint_harness.audit_track_a import verify

    _, delivery, output = development_cli
    package = delivery.parents[2]
    document = json.loads(delivery.read_bytes())
    document["sources"][0]["clocks"] = [clock("CREATED", "2020-01-01T09:00:00")]
    delivery.write_text(json.dumps(document))
    manifest = package / "packaging/delivery_file_index.json"
    manifest.write_text(json.dumps({"files": [{
        "file": delivery.relative_to(package).as_posix(), "byte_size": delivery.stat().st_size,
        "sha256": hashlib.sha256(delivery.read_bytes()).hexdigest(),
    }]}))
    config_path = tmp_path / "e2e-budget.json"
    config_path.write_text(json.dumps({"transport_mode": mode, "timeout_seconds": 7.5, "http_max_attempts": 1}))
    settings = cli.load_boyu_settings()
    monkeypatch.setattr(visibility_live, "load_boyu_settings", lambda *args, **kwargs: settings)
    monkeypatch.setattr(budget.ProviderCapacity, "for_route", classmethod(lambda cls, adapter, model: cls(
        adapter.base_url, settings.thinking, model, 100_000, 10_000, 0.7, "synthetic fixture",
    )))
    check_output = cli.subprocess.check_output
    monkeypatch.setattr(cli.subprocess, "check_output", lambda command, **kwargs:
                        "" if command[:2] == ["git", "status"] else check_output(command, **kwargs))

    candidate = {
        "clinical_phase": "PREOPERATIVE", "decision_question": "如何继续核对根治路径？",
        "decision_window_end": "2020-01-01T11:00:00", "time_basis": "同期合成文书记录。",
        "time_support": ["S0001"], "anchor_type": "PRECEDING_EVIDENCE", "boundary_status": "DISTINCT",
        "distinctness_reason": "合成的首次评估机会。", "uncertainties": [],
        "trigger_refs": [], "reconstruction_refs": [],
        "new_citations": [{"source_handle": "S0001", "quote": QUOTE, "role": "trigger"}],
    }
    answers = iter([observation([DISCOVERY]).raw_content, json.dumps({"final": {"items": [candidate]}}),
                    '{"final":{"assertions":[]}}'])
    posts = []

    def respond(request):
        payload = json.loads(request.content)
        posts.append((payload, request.extensions["timeout"]))
        content = next(answers)
        common = {"id": f"test-{len(posts)}", "created": 1, "model": settings.model}
        usage = {"prompt_tokens": 40, "completion_tokens": 10, "total_tokens": 50}
        headers = {"x-request-id": f"http-{len(posts)}"}
        if mode == "nonstream":
            return httpx.Response(200, headers=headers, json={
                **common, "object": "chat.completion", "usage": usage,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": content},
                             "finish_reason": "stop"}],
            })
        common["object"] = "chat.completion.chunk"
        frames = [
            {**common, "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": "stop"}]},
            {**common, "choices": [], "usage": usage},
        ]
        return httpx.Response(200, headers={**headers, "content-type": "text/event-stream"},
                              text="".join(f"data: {json.dumps(frame)}\n\n" for frame in frames) + "data: [DONE]\n\n")

    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: sdk(**kwargs, http_client=httpx.AsyncClient(
        transport=httpx.MockTransport(respond),
    )))
    status = cli.main(["--e2e", "--patient", ALIAS, "--package", str(package), "--output", str(output),
                       "--budget-config", str(config_path)])
    experiment, = (path for path in output.iterdir() if not path.name.endswith("-visibility"))
    receipt = json.loads((experiment / "e2e-result.json").read_bytes())
    assert status == 0, receipt
    actual = receipt["model_transport"]
    planned = json.loads((experiment / "pre-run-freeze.json").read_bytes())["visibility_execution"]
    assert actual == {key: planned[key] for key in actual}
    assert (actual["transport_mode"], actual["timeout_seconds"], actual["timeout_policy"]) == (
        mode, 7.5, "SDK_AND_ATTEMPT_WALL_TIME",
    )
    stages = []
    for path, stage in ((experiment, "discovery"), (experiment, "cp-adjudication"),
                        (Path(receipt["visibility_run"]), "evidence-visibility")):
        requests = [json.loads(p.read_bytes()) for p in (path / "requests").glob("*.request.json")]
        envelope, = [request for request in requests if request["stage"] == stage]
        assert envelope["request"]["timeout_seconds"] == 7.5
        assert envelope["provider_profile"] == json.loads((path / "run_config.json").read_bytes())["provider_profile"]
        stages.append(envelope)
    for (post, timeout), envelope in zip(posts, stages, strict=True):
        assert post.get("stream", False) == (mode == "stream")
        assert timeout == dict.fromkeys(("connect", "read", "write", "pool"), 7.5)
        assert digest(post["messages"]) == envelope["prompt_sha256"]
    assert verify(experiment, tmp_path)["decision_provider_calls"] == 0
    from scripts.cohort_construction.p2_checkpoint_harness.run_track_a import case_delivery

    delivery_result = case_delivery(ALIAS, {
        "patient_alias": ALIAS, "run_dir": str(experiment), "exit_code": status, "elapsed_seconds": 1,
    }, tmp_path)
    assert delivery_result["status"] == "DELIVERABLE"
    assert delivery_result["frozen_user_inputs"] == receipt["frozen_user_inputs"]


def test_track_a_batch_reports_delivery_and_collects_after_a_worker_failure(tmp_path, monkeypatch):
    from scripts.cohort_construction.p2_checkpoint_harness import run_track_a

    aliases = ["SCALE-01", "SCALE-02", "SCALE-03"]
    live.save_json(tmp_path / "plan.json", {"batches": {"selected": aliases}})
    live.save_json(tmp_path / "source-preflight.json", {
        "package": str(tmp_path), "cases": [{"alias": alias, "status": "PREPARED"} for alias in aliases],
    })
    monkeypatch.setattr(run_track_a, "git", lambda *args: "fixture-commit")
    monkeypatch.setattr(run_track_a, "assert_frozen_code", lambda *args: None)
    monkeypatch.setattr(run_track_a, "load_boyu_settings", lambda *args, **kwargs: SimpleNamespace(
        chat_completions_url="https://example.invalid/v1/chat/completions", thinking=None,
    ))

    def run_case(_code, batch_root, _package, case, _batch):
        alias = case["alias"]
        if alias == aliases[0]:
            raise RuntimeError("synthetic launch failure")
        failed = alias == aliases[1]
        archive = batch_root / alias / "archive"
        live.save_json(archive / "e2e-result.json", {
            "status": "INCOMPLETE" if failed else "COMPLETED",
            "construction_run": str(archive), "patient_alias": alias,
            "general_question_applied": not failed, "frozen_user_turn_count": int(not failed),
            "missing_checkpoints": {}, "freeze_error": {"error": "NO_CONSUMABLE_CHECKPOINTS"} if failed else None,
        })
        receipt = {"patient_alias": alias, "exit_code": 2 if failed else 0, "elapsed_seconds": 1,
                   "run_dir": str(archive)}
        live.save_json(archive.parent / "receipt.json", receipt)
        return receipt

    monkeypatch.setattr(run_track_a, "run_case", run_case)
    monkeypatch.setattr(run_track_a, "verify", lambda archive, scratch: {
        "frozen": str(archive / "frozen-user-inputs.json"), "sha256": "fixture-hash", "segments": [{}],
    })
    assert run_track_a.main(["--root", str(tmp_path), "--batch", "selected", "--commit", "fixture"]) == 2
    summary = json.loads((tmp_path / "selected/batch-result.json").read_bytes())
    assert summary["failed"] == aliases[:2] and summary["deliverable"] == aliases[2:]
    assert summary["exit_code"] == 2
    assert [row["exit_code"] for row in summary["cases"]] == [None, 2, 0]
    assert summary["cases"][1]["reason"] == "NO_CONSUMABLE_CHECKPOINTS"
    assert summary["cases"][2]["frozen_sha256"] == "fixture-hash"


@pytest.mark.parametrize("status, expected_attempts", [(400, 1), (429, 2)])
def test_ep12_gateway_001_http_status_controls_retries(development_cli, retry_delays, status, expected_attempts):
    run, _, _ = development_cli
    request = httpx.Request("POST", "https://synthetic.invalid/v1/chat/completions")
    error = openai.APIStatusError("synthetic error", response=httpx.Response(
        status, request=request, headers={"retry-after": "8"}), body=None)
    out, adapter = run([error, observation([DISCOVERY])], "--stop-after", "discovery",
                       expected_status=2 if status == 400 else 0)
    call = json.loads((out / "calls.jsonl").read_text())
    assert len(adapter.calls) == len(call["attempts"]) == expected_attempts
    assert all(a["status"] != "OUTCOME_UNKNOWN" for a in call["attempts"])
    assert call["attempts"][0]["http_status"] == status
    assert retry_delays == ([8] if status == 429 else [])


def test_development_explicit_model_and_step_cap_are_audited(development_cli):
    run, _, _ = development_cli
    experiment, adapter = run(
        [observation([DISCOVERY])], "--model", "z-ai/glm-5.3",
        "--max-steps-per-turn", "24", "--stop-after", "discovery",
    )
    call = json.loads((experiment / "calls.jsonl").read_text())
    config = json.loads((experiment / "run_config.json").read_text())
    assert len(adapter.calls) == 1
    assert call["provider"] == "boyu"
    assert call["model"] == config["model"] == "z-ai/glm-5.3"
    assert config["max_steps_per_turn"] == 24


@pytest.mark.parametrize("stage, requests", [
    ("source-preparation", 0), ("source-inventory", 1), ("discovery", 1),
    ("normalization", 3), ("cp-adjudication", 4), ("episode-lifecycle", 5),
    ("transition", 6), ("temporal-eligibility", 6), ("research-material-projection", 7),
])
def test_development_stop_stage(development_cli, stage, requests):
    run, _, _ = development_cli
    script = [
        observation([DISCOVERY]), QUOTE_TOOL, observation([NORMALIZATION]),
        observation([adjudication({"candidate_handle": "C0001"})]),
        observation([LIFECYCLE]), observation([]), observation([]),
    ]
    if stage == "source-inventory":
        script = [observation([{"observation": "Synthetic inventory"}])]
    experiment, adapter = run(script[:requests], "--stop-after", stage)
    result = json.loads((experiment / "result.json").read_text())
    assert result["completed_through"] == stage
    assert len(adapter.calls) == result["real_model_requests"] == requests
    if stage == "episode-lifecycle":
        assert len(result["episode_membership"]) == 1
        assert result["materials"][0]["temporal_status"] == "REVIEW_REQUIRED"


def test_development_reuse_and_rerun_use_only_compatible_outputs(development_cli, monkeypatch):
    run, _, _ = development_cli
    src, _ = run([observation([DISCOVERY]), QUOTE_TOOL, observation([NORMALIZATION])],
                 "--stop-after", "normalization")
    evidence = (src / "normalization_evidence.json").read_bytes()
    original = (src / "result.json").read_bytes()

    reused, adapter = run([], "--reuse-from", str(src), "--stop-after", "normalization")
    result = json.loads((reused / "result.json").read_text())
    assert result["reused_task_count"] == 2
    assert result["real_model_requests"] == len(adapter.calls) == 0
    assert result["live_run_id"] != json.loads(original)["live_run_id"]
    assert (reused / "normalization_evidence.json").read_bytes() == evidence
    calls = json.loads((reused / "responses.json").read_text())[-1]["source_calls"]
    assert all(Path(call["result_file"]).is_relative_to(src) for call in calls)
    assert result["opportunities"][0]["anchors"][0]["exact_quote"] == QUOTE

    forced, adapter = run([QUOTE_TOOL, observation([NORMALIZATION]),
                           observation([adjudication({"candidate_handle": "C0001"})]),
                           observation([LIFECYCLE])],
                          "--reuse-from", str(src), "--rerun-from", "normalization")
    result = json.loads((forced / "result.json").read_text())
    assert result["completed_through"] == "episode-lifecycle"
    assert result["reused_task_count"] == 1
    assert len(adapter.calls) == 4
    assert result["episode_membership"]
    assert (src / "result.json").read_bytes() == original

    load = live.StageSkills.load

    def changed_skill(self, stage):
        body, receipt = load(self, stage)
        if stage == "discovery":
            body += "\nSynthetic edited instruction."
            receipt.update(skill_sha256=digest(body), prompt_sha256=digest(body))
        return body, receipt

    monkeypatch.setattr(live.StageSkills, "load", changed_skill)
    revised, adapter = run([observation([DISCOVERY])], "--stop-after", "discovery", "--reuse-from", str(src))
    assert len(adapter.calls) == 1
    assert json.loads((revised / "result.json").read_text())["reused_task_count"] == 0
    assert any("Synthetic edited instruction." in (m.content or "") for m in adapter.calls[0].messages)


def test_ep12_discovery_001_frozen_discovery_survives_construction_budget_change(development_cli):
    run, _, _ = development_cli
    original, _ = run([observation([DISCOVERY])], "--stop-after", "discovery")
    recovered, _ = run([], "--reuse-from", str(original), "--stop-after", "discovery")
    result_file = recovered / "result.json"
    frozen_result = result_file.read_bytes()
    (recovered / "result.json.gz").write_bytes(gzip.compress(frozen_result))
    result_file.unlink()

    no_candidates = ProviderObservation(status="SUCCESS", raw_content=json.dumps({
        "final": {"items": [], "no_cp_reason": "Synthetic source S0001 contains no independent management decision."},
    }))
    experiment, adapter = run(
        [no_candidates], "--semantic-construction", "--frozen-discovery-from", str(recovered),
        "--max-output-tokens", "12000",
    )
    submitted, = adapter.calls
    assert submitted.max_output_tokens == 12000
    assert any(json.loads(message.content).get("task") == "discover"
               for message in submitted.messages
               if message.role == "user" and (message.content or "").startswith("{"))
    result = json.loads((experiment / "result.json").read_text())
    receipt = json.loads((experiment / "frozen-discovery.json").read_text())
    assert result["discovery"] == json.loads(frozen_result)["discovery"]
    assert result["real_model_requests"] == 1
    assert receipt["bound_event_count"] == receipt["original_request_count"] == 1
    assert receipt["run_id"] != receipt["consumer_run_id"]
    assert receipt["config_sha256"] != receipt["consumer_config_sha256"]
    response, = json.loads((experiment / "responses.json").read_text())
    call, = response["source_calls"]
    assert Path(call["result_file"]).is_relative_to(original)


@pytest.mark.parametrize("changed_input, expected", [
    ("delivery", "FROZEN_DISCOVERY_SOURCE_SCOPE_MISMATCH"),
    ("original_response", "FROZEN_DISCOVERY_CALL_INTEGRITY_MISMATCH"),
])
def test_ep12_discovery_001_changed_source_or_response_prevents_dispatch(development_cli, changed_input, expected):
    run, delivery, _ = development_cli
    archived, _ = run([observation([DISCOVERY])], "--stop-after", "discovery")
    if changed_input == "delivery":
        data = json.loads(delivery.read_bytes())
        source, = data["sources"]
        source["text"] += " An additional synthetic sentence."
        source["text_sha256"] = hashlib.sha256(source["text"].encode()).hexdigest()
        delivery.write_text(json.dumps(data))
        manifest = delivery.parents[2] / "packaging" / "delivery_file_index.json"
        index = json.loads(manifest.read_bytes())
        index["files"][0].update(byte_size=delivery.stat().st_size, sha256=hashlib.sha256(delivery.read_bytes()).hexdigest())
        manifest.write_text(json.dumps(index))
    else:
        response, = (archived / "requests").glob("*.result.json")
        data = json.loads(response.read_bytes())
        data["raw_content"] += " altered"
        response.write_text(json.dumps(data))

    result, adapter = run(
        [], "--semantic-construction", "--frozen-discovery-from", str(archived),
        expected_status=2,
    )
    assert not adapter.calls
    assert json.loads((result / "failure.json").read_text())["error"] == expected
    assert not (result / "frozen-discovery.json").exists()


@pytest.mark.parametrize("tampered_origin", [False, True])
def test_ep12_discovery_002_verifies_archived_cache_origin(development_cli, tmp_path, tampered_origin):
    run, _, _ = development_cli
    original, _ = run([observation([DISCOVERY])], "--stop-after", "discovery")
    replay = tmp_path / "recorded-cache-replay"
    shutil.copytree(original, replay)
    responses_path = replay / "responses.json"
    responses = json.loads(responses_path.read_bytes())
    response, = responses
    call, = response["source_calls"]
    origin_request = original / call["request_file"]
    origin_result = original / call["result_file"]
    result = json.loads(origin_result.read_bytes())
    for field in ("request_file", "result_file"):
        replay_file = replay / call[field]
        value = json.loads(replay_file.read_bytes())
        if field == "result_file":
            value.update(cache_hit=True, provider_invocation_occurred=False)
        call[field] += ".gz"
        (replay / call[field]).write_bytes(gzip.compress(json.dumps(value).encode()))
        replay_file.unlink()
    call["raw_response_sha256"] = call.pop("raw_content_sha256")
    responses_path.write_text(json.dumps(responses))
    journal = {
        "request_id": call["request_id"], "run_id": response["run_id"],
        "stage": "discovery", "unit": "001", "request_sha256": call["request_sha256"],
        "invocation_id": result["invocation_id"], "status": result["status"],
        "replayed_from": {
            "experiment": str(original), "run_id": response["run_id"], "request_file": str(origin_request),
            "request_sha256": call["request_sha256"], "invocation_id": result["invocation_id"],
            "status": result["status"],
        },
    }
    (replay / "calls.jsonl").write_text(json.dumps(journal) + "\n")
    if tampered_origin:
        result["raw_content"] += " altered"
        origin_result.write_text(json.dumps(result))

    no_candidates = ProviderObservation(status="SUCCESS", raw_content=json.dumps({
        "final": {"items": [], "no_cp_reason": "Synthetic source S0001 contains no independent new decision."},
    }))
    experiment, adapter = run(
        [] if tampered_origin else [no_candidates], "--semantic-construction", "--frozen-discovery-from", str(replay),
        expected_status=2 if tampered_origin else 0,
    )
    if tampered_origin:
        assert json.loads((experiment / "failure.json").read_text())["error"] == "FROZEN_DISCOVERY_CALL_INTEGRITY_MISMATCH"
        assert not adapter.calls
        return
    assert len(adapter.calls) == 1
    imported, = json.loads((experiment / "responses.json").read_text())
    verified, = imported["source_calls"]
    assert verified["verified_provider_origin"]["request_file"] == str(origin_request)
    assert verified["verified_provider_origin"]["invocation_id"] == result["invocation_id"]


@pytest.mark.parametrize("truncated_last", [False, True])
def test_ep12_discovery_002_rejects_truncation_as_the_final_reply(development_cli, truncated_last):
    run, _, _ = development_cli
    archive, _ = run([observation([DISCOVERY])], "--stop-after", "discovery")
    responses_path = archive / "responses.json"
    responses = json.loads(responses_path.read_bytes())
    discovery, = responses
    successful, = discovery["source_calls"]
    wire = json.loads((archive / successful["request_file"]).read_bytes())
    result = json.loads((archive / successful["result_file"]).read_bytes())
    request_id = successful["request_id"] + "-truncated"
    wire["request"]["request_id"] = request_id
    wire["request_sha256"] = digest(wire["request"])
    raw = '{"final":{"items":['
    result.update(request_id=request_id, request_sha256=wire["request_sha256"], raw_content=raw,
                  raw_content_sha256=hashlib.sha256(raw.encode()).hexdigest(),
                  status="FAILED", finish_reason="length", error_code="OUTPUT_TRUNCATED")
    attempt = {
        "request_id": request_id, "request_sha256": wire["request_sha256"], "prompt_sha256": wire["prompt_sha256"],
        "raw_content_sha256": result["raw_content_sha256"],
        "request_file": "requests/truncated.request.json", "result_file": "requests/truncated.result.json",
    }
    (archive / attempt["request_file"]).write_text(json.dumps(wire))
    (archive / attempt["result_file"]).write_text(json.dumps(result))
    discovery["source_calls"].append(attempt)
    responses_path.write_text(json.dumps(responses))
    task_path = archive / "tasks/discovery-001.json"
    task = json.loads(task_path.read_bytes())
    request_ids = task["receipt"]["request_ids"]
    request_ids.insert(len(request_ids) if truncated_last else 0, request_id)
    task_path.write_text(json.dumps(task))
    result_path = archive / "result.json"
    overall = json.loads(result_path.read_bytes())
    overall.pop("content_sha256")
    overall["live_stage_receipts"] = [task["receipt"]]
    overall["content_sha256"] = digest(overall)
    result_path.write_text(json.dumps(overall))

    no_candidates = ProviderObservation(status="SUCCESS", raw_content=json.dumps({
        "final": {"items": [], "no_cp_reason": "Synthetic source S0001 contains no independent new decision."},
    }))
    experiment, adapter = run(
        [] if truncated_last else [no_candidates], "--semantic-construction", "--frozen-discovery-from", str(archive),
        expected_status=2 if truncated_last else 0,
    )
    if truncated_last:
        assert json.loads((experiment / "failure.json").read_text())["error"] == "FROZEN_DISCOVERY_CALL_INTEGRITY_MISMATCH"
        assert not adapter.calls
        return
    assert len(adapter.calls) == 1
    receipt = json.loads((experiment / "frozen-discovery.json").read_text())
    assert receipt["bound_event_count"] == 1 and receipt["original_request_count"] == 2


def test_development_recovers_valid_task_without_completed_stage_response(development_cli, tmp_path):
    run, _, _ = development_cli
    src, _ = run([
        observation([DISCOVERY]), QUOTE_TOOL, observation([NORMALIZATION]),
        observation([adjudication({"candidate_handle": "C0001"})]),
    ], "--stop-after", "cp-adjudication")
    interrupted = tmp_path / "interrupted-source"
    shutil.copytree(src, interrupted)
    responses = json.loads((interrupted / "responses.json").read_text())
    (interrupted / "responses.json").write_text(json.dumps([
        row for row in responses if row["stage"] != "cp-adjudication"
    ]))
    (interrupted / "result.json").unlink()

    recovered, adapter = run([], "--reuse-from", str(interrupted),
        "--rerun-from", "cp-adjudication", "--stop-after", "cp-adjudication")
    result = json.loads((recovered / "result.json").read_text())
    assert result["reused_task_count"] == 3
    assert result["real_model_requests"] == len(adapter.calls) == 0
    task = json.loads((recovered / "tasks/cp-adjudication-001.json").read_text())
    assert task["receipt"]["observed_use"] == "REUSED_COMPLETED_TASK"
    assert task["receipt"]["reused_from"]["experiment"] == str(interrupted)
    response = next(row for row in json.loads((recovered / "responses.json").read_text())
        if row["stage"] == "cp-adjudication")
    assert all(Path(call["request_file"]).is_relative_to(interrupted) for call in response["source_calls"])
    assert all(Path(call["result_file"]).is_file() for call in response["source_calls"])

    ledger = [json.loads(line) for line in (interrupted / "calls.jsonl").read_text().splitlines()]
    ledger[-1]["status"] = "EXTERNAL_OUTCOME_UNKNOWN"
    (interrupted / "calls.jsonl").write_text("".join(json.dumps(row) + "\n" for row in ledger))
    request = json.loads((interrupted / response["source_calls"][0]["request_file"]).read_text())
    standalone = SimpleNamespace(reuse_from=interrupted, model="synthetic-model",
        gateway=SimpleNamespace(provider_profile=request["provider_profile"]))
    with pytest.raises(ValueError, match="unresolved"):
        live.LiveCase._standalone_task_calls(standalone, task["receipt"], "cp-adjudication", "001")


def test_development_recovery_does_not_redispatch_source_unknown(development_cli, tmp_path):
    run, _, _ = development_cli
    src, _ = run([observation([DISCOVERY])], "--stop-after", "discovery")
    interrupted = tmp_path / "unknown-source"
    shutil.copytree(src, interrupted)
    (interrupted / "tasks/discovery-001.json").unlink()
    (interrupted / "result.json").unlink()
    with (interrupted / "calls.jsonl").open("a") as stream:
        stream.write(json.dumps({"stage": "discovery", "unit": "001",
            "request_id": "EP12-synthetic-unknown", "invocation_id": "INV-synthetic-unknown",
            "status": "EXTERNAL_OUTCOME_UNKNOWN"}) + "\n")

    recovered, adapter = run([], "--reuse-from", str(interrupted),
        "--rerun-from", "discovery", "--stop-after", "discovery", expected_status=2)
    failure = json.loads((recovered / "failure.json").read_text())
    assert failure["error_type"] == "ModelInvocationUnresolved"
    assert failure["error"] == "SOURCE_TASK_EXTERNAL_OUTCOME_UNKNOWN_NO_REDISPATCH"
    assert len(adapter.calls) == 0
    assert failure["usage"]["supplier_requests"] == 0
    quarantine = json.loads((recovered / "recovery_quarantine.json").read_text())
    assert quarantine["invocations"][0]["invocation_id"] == "INV-synthetic-unknown"

    inherited, adapter = run([], "--reuse-from", str(recovered),
        "--rerun-from", "discovery", "--stop-after", "discovery", expected_status=2)
    inherited_failure = json.loads((inherited / "failure.json").read_text())
    assert inherited_failure["error"] == "SOURCE_TASK_EXTERNAL_OUTCOME_UNKNOWN_NO_REDISPATCH"
    assert len(adapter.calls) == 0
    inherited_quarantine = json.loads((inherited / "recovery_quarantine.json").read_text())
    assert inherited_quarantine["invocations"][0]["request_id"] == "EP12-synthetic-unknown"


def test_track_a_recovery_preserves_ledger_only_unknown_after_transport_change(development_cli, monkeypatch):
    run, _, _ = development_cli
    monkeypatch.setattr(FixtureAdapter, "streaming", True, raising=False)
    monkeypatch.setattr(FixtureAdapter, "stream_idle_timeout_seconds", None, raising=False)
    monkeypatch.setattr(FixtureAdapter, "wait_for_provider_after_send", True, raising=False)
    source, _ = run([observation([DISCOVERY])], "--stop-after", "discovery")
    (source / "tasks/discovery-001.json").unlink()
    (source / "result.json").unlink()
    (source / "calls.jsonl").unlink()
    with closing(sqlite3.connect(source / "runs.sqlite3")) as db:
        db.execute("UPDATE model_invocations SET status='EXTERNAL_OUTCOME_UNKNOWN'")
        invocation_id, = db.execute("SELECT invocation_id FROM model_invocations").fetchone()
        db.commit()
    historic = (source / "runs.sqlite3").read_bytes()

    monkeypatch.setattr(FixtureAdapter, "streaming", False)
    monkeypatch.setattr(FixtureAdapter, "wait_for_provider_after_send", False)
    recovered, adapter = run([], "--reuse-from", str(source),
        "--rerun-from", "discovery", "--stop-after", "discovery", expected_status=2)
    failure = json.loads((recovered / "failure.json").read_bytes())
    assert failure["error"] == "SOURCE_TASK_EXTERNAL_OUTCOME_UNKNOWN_NO_REDISPATCH"
    assert not adapter.calls and failure["usage"]["supplier_requests"] == 0
    quarantine = json.loads((recovered / "recovery_quarantine.json").read_bytes())
    assert [row["invocation_id"] for row in quarantine["invocations"]] == [invocation_id]
    assert (source / "runs.sqlite3").read_bytes() == historic


def test_development_reuse_separates_code_provenance_from_task_compatibility():
    previous = {
        "model": "synthetic-model",
        "provider_profile": "old-provider",
        "source_scope_sha256": "sources",
        "task_input_token_limit": 119072,
        "budget": {"max_output_tokens": 10000, "effective_request_tokens": 131072},
        "request_contract_sources": {"live.py": "old-code"},
        "skills": {"discovery": "old-skill"},
    }
    current = json.loads(json.dumps(previous))
    current["request_contract_sources"]["live.py"] = "new-code"
    assert live._development_reuse_config_compatible(previous, current)

    current.update(provider_profile="new-provider", http_max_attempts=3, timeout_seconds=120)
    assert not live._development_reuse_config_compatible(previous, current)
    assert live._development_reuse_config_compatible(
        previous, current, legacy_provider_profile="old-provider",
    )
    current["provider_profile"] = previous["provider_profile"]

    current["budget"]["max_output_tokens"] = 20000
    assert not live._development_reuse_config_compatible(previous, current)
    current["task_input_token_limit"] = 109072
    assert live._development_reuse_config_compatible(previous, current)
    current["budget"]["max_output_tokens"] = 9000
    assert not live._development_reuse_config_compatible(previous, current)

    current["budget"]["max_output_tokens"] = 20000
    current["model"] = "different-model"
    assert not live._development_reuse_config_compatible(previous, current)


def test_ep12_profile_001_cumulative_warning_does_not_limit_gateway_retries(development_cli):
    run, _, _ = development_cli
    retryable = ProviderObservation(status="PROVIDER_ERROR", error_code="SYNTHETIC_RATE_LIMIT", retryable=True)
    out, adapter = run([retryable, observation([DISCOVERY])], "--stop-after", "discovery",
                       "--max-requests", "1")
    call = json.loads((out / "calls.jsonl").read_text())
    assert len(adapter.calls) == len(call["attempts"]) == 2
    assert call["usage_warnings"] == [{"scope": "case", "metric": "supplier_requests",
                                       "threshold": 1, "observed": 2}]


def test_ep12_profile_001_exceeds_all_four_old_caps_and_completes(development_cli):
    run, _, _ = development_cli
    tool = ProviderObservation(status="SUCCESS", raw_content=json.dumps({
        "tool_calls": [{"name": "read_source", "arguments": {"source_handle": "S0001"}}],
    }))
    usage = Usage(
        status="REPORTED", prompt_tokens=12_000, completion_tokens=1_000, total_tokens=13_000)
    replies = [replace(tool, usage=usage)] * 121 + [replace(observation([DISCOVERY]), usage=usage)]
    out, adapter = run(replies, "--stop-after", "discovery")
    config = json.loads((out / "run_config.json").read_text())
    result = json.loads((out / "result.json").read_text())
    actual = json.loads((out / "usage.json").read_text())
    assert config["max_steps_per_turn"] is None
    assert all(config["budget"][field] is None for field in live.CUMULATIVE_BUDGET_FIELDS)
    with closing(sqlite3.connect(out / "runs.sqlite3")) as ledger:
        assert ledger.execute("SELECT max_model_requests FROM runs").fetchone() == (0,)
    assert len(adapter.calls) == actual["supplier_requests"] == 122
    assert actual["reported_tokens"] == 1_586_000
    assert result["completed_through"] == "discovery"
    assert {warning["threshold"] for warning in actual["usage_warnings"]} == {40, 120, 500_000, 1_500_000}


def test_ep12_profile_002_provider_bounds_and_output_reservation(development_cli, monkeypatch, tmp_path):
    run, _, _ = development_cli
    adapter = SimpleNamespace(base_url="https://apicz.boyuerichdata.com/v1", thinking="disabled")
    with pytest.raises(ValueError, match="EFFECTIVE_WINDOW_EXCEEDS_PROVIDER_CAPACITY"):
        EpisodeExecutionProfile.for_development(adapter, DEFAULT_DEVELOPMENT_MODEL, effective_request_tokens=1_000_001)
    with pytest.raises(ValueError, match="MAX_OUTPUT_EXCEEDS_PROVIDER_CAPACITY"):
        EpisodeExecutionProfile.for_development(adapter, DEFAULT_DEVELOPMENT_MODEL, max_output_tokens=393_217)
    with pytest.raises(ValueError, match="EPISODE_PROVIDER_ROUTE_NOT_VERIFIED"):
        EpisodeExecutionProfile.for_development(adapter, "unverified-alias")
    with pytest.raises(ValueError, match="EPISODE_PROVIDER_ROUTE_NOT_VERIFIED"):
        EpisodeExecutionProfile.for_development(
            SimpleNamespace(base_url="https://other.invalid/v1", thinking="disabled"), DEFAULT_DEVELOPMENT_MODEL)
    kimi = EpisodeExecutionProfile.for_development(adapter, "kimi-k3.1-pro", temperature=0.6,
                                                    discovery_temperature=0.6)
    assert kimi.temperature == kimi.provider_capacity.temperature == 0.6
    production_kimi = EpisodeExecutionProfile.for_production(
        adapter=adapter, model="kimi-k3.1-pro",
    )
    assert production_kimi.temperature == production_kimi.run_config()["temperature"] == 0.6
    with pytest.raises(ValueError, match="PROVIDER_ROUTE_REQUIRES_ADAPTER_AND_MODEL"):
        EpisodeExecutionProfile.for_production(adapter=adapter)
    with pytest.raises(ValueError, match="EPISODE_HARNESS_TEMPERATURE_MISMATCH_FOR_VERIFIED_MODEL"):
        EpisodeExecutionProfile.for_development(adapter, "kimi-k3.1-pro", temperature=0.7)
    with pytest.raises(ValueError, match="EPISODE_HARNESS_TEMPERATURE_MISMATCH_FOR_VERIFIED_MODEL"):
        EpisodeExecutionProfile.for_development(adapter, "kimi-k3.1-pro", discovery_temperature=0.7)

    # Simulate a full prompt, including the skill and the tool descriptions.
    overrides = tmp_path / "budget.json"
    overrides.write_text(json.dumps({
        "effective_request_tokens": 70_000, "max_output_tokens": 45_000,
        "timeout_seconds": 500, "http_max_attempts": 2, "global_token_cap": 100,
    }))
    monkeypatch.setattr(live.TokenMeter, "measure", lambda self, messages: 90_000)
    out, dispatched = run([observation([DISCOVERY])], "--budget-config", str(overrides), "--context-window", "100000",
                          "--max-output-tokens", "50000", "--timeout-seconds", "700",
                          "--stop-after", "discovery")
    config = json.loads((out / "run_config.json").read_text())
    request, = dispatched.calls
    assert config["budget"]["max_output_tokens"] == 50_000
    assert config["budget"]["global_token_cap"] is None
    assert config["usage_warning_thresholds"]["global_token_cap"] == 100
    assert config["http_max_attempts"] == 2
    assert request.max_output_tokens == 8_000
    assert config["task_input_token_limit"] == config["request_input_token_limit"] == 97_999
    assert request.timeout_seconds == config["timeout_seconds"] == 700
    artifact = json.loads(next((out / "requests").glob("*.request.json")).read_text())
    assert artifact["request"]["max_output_tokens"] + artifact["estimated_input_tokens"] == 98_000

    monkeypatch.setattr(live.TokenMeter, "measure", lambda self, messages: 98_000)
    out, dispatched = run([], "--context-window", "100000", "--stop-after", "discovery", expected_status=2)
    assert not dispatched.calls
    failure = json.loads((out / "failure.json").read_text())
    assert failure["error"] == "FULL_REQUEST_CONTEXT_CAP_REQUIRES_EXPLICIT_REBATCH"


def test_ep12_profile_002_truncated_final_is_never_accepted(development_cli):
    run, _, _ = development_cli
    truncated = replace(observation([DISCOVERY]), finish_reason="length")
    out, adapter = run([truncated], "--stop-after", "discovery", expected_status=2)
    assert len(adapter.calls) == 1
    assert not (out / "result.json").exists()
    assert json.loads((out / "calls.jsonl").read_text())["error"] == "OUTPUT_TRUNCATED"


@pytest.mark.parametrize("prior_input,changed_prefix", [
    (4_000, False),
    (None, False),
    (97_999, False),
    (4_000, True),
])
def test_ep12_profile_006_construction_keeps_measured_prefix_at_context_limit(
    development_cli, monkeypatch, prior_input, changed_prefix,
):
    run, _, _ = development_cli
    original_measure = live.TokenMeter.measure

    def estimated_full_request(meter, messages):
        if messages[-1]["role"] == "tool" and messages[0]["content"].startswith(live.CONSTRUCTION_SYSTEM_PROMPT):
            return 98_000
        return original_measure(meter, messages)

    monkeypatch.setattr(live.TokenMeter, "measure", estimated_full_request)
    if changed_prefix:
        prepare = live.GatewayTransport.wire_messages

        def change_system(messages, tools):
            wire = prepare(messages, tools)
            if wire[-1]["role"] == "tool":
                wire[0]["content"] += "\n独立测试中的不同请求。"
            return wire

        monkeypatch.setattr(live.GatewayTransport, "wire_messages", staticmethod(change_system))
    tool = ProviderObservation(
        status="SUCCESS",
        raw_content=json.dumps({"tool_calls": [{"name": "read_source", "arguments": {"source_handle": "S0001"}}]}),
        usage=Usage(status="REPORTED" if prior_input is not None else "UNKNOWN",
                    prompt_tokens=prior_input, completion_tokens=None, total_tokens=None),
    )
    final = ProviderObservation(status="SUCCESS", raw_content=json.dumps({
        "final": {"items": [], "no_cp_reason": "Synthetic S0001 has no further opportunity in scope."},
    }))
    succeeds = prior_input == 4_000 and not changed_prefix
    out, adapter = run([observation([DISCOVERY]), tool, final], "--semantic-construction",
                       "--context-window", "100000", "--max-output-tokens", "50000",
                       expected_status=0 if succeeds else 2)
    if not succeeds:
        assert len(adapter.calls) == 2
        assert json.loads((out / "failure.json").read_text())["error"] == (
            "FULL_REQUEST_CONTEXT_CAP_REQUIRES_EXPLICIT_REBATCH"
        )
        return

    _, prior, continued = adapter.calls
    assert continued.messages[:len(prior.messages)] == prior.messages
    records = [json.loads(p.read_text()) for p in (out / "requests").glob("*.request.json")]
    earlier, = [row for row in records if row["request"]["request_id"] == prior.request_id]
    adjusted, = [row for row in records if "context_calibration" in row]
    calibration = adjusted["context_calibration"]
    assert calibration["prior_request_sha256"] == earlier["request_sha256"]
    assert calibration["prior_provider_prompt_tokens"] == prior_input
    assert calibration["uncalibrated_input_tokens"] == 98_000
    assert adjusted["estimated_input_tokens"] == prior_input + calibration["estimated_suffix_tokens"]
    assert adjusted["estimated_input_tokens"] + continued.max_output_tokens <= 98_000
    assert (out / "cp-construction-experiment.json").is_file()


def test_ep12_profile_003_real_attempt_deadline_and_retry_limit(development_cli, monkeypatch):
    run, _, _ = development_cli

    async def slow_once(adapter, request):
        adapter.calls.append(request)
        if len(adapter.calls) == 1:
            await asyncio.sleep(1)
        return observation([DISCOVERY])

    monkeypatch.setattr(FixtureAdapter, "send_once", slow_once)
    out, adapter = run([], "--timeout-seconds", "0.02", "--http-max-attempts", "2",
                       "--stop-after", "discovery")
    assert len(adapter.calls) == 2
    assert json.loads((out / "run_config.json").read_text())["http_max_attempts"] == 2
    call = json.loads((out / "calls.jsonl").read_text())
    assert call["unknown_outcome_attempts"] == [1]
    assert call["possible_duplicate_execution_or_billing"]
    assert call["attempts"][0]["reason_code"] == "PROVIDER_ATTEMPT_DEADLINE_OUTCOME_UNKNOWN"


def test_ep12_profile_003_retry_after_above_wait_budget_defers_instead_of_retrying(development_cli, retry_delays):
    run, _, _ = development_cli
    request = httpx.Request("POST", "https://synthetic.invalid/v1/chat/completions")
    limited = openai.APIStatusError("synthetic rate limit", response=httpx.Response(
        429, request=request, headers={"retry-after": "120"}), body=None)
    out, adapter = run([limited], "--stop-after", "discovery", expected_status=2)
    assert len(adapter.calls) == 1 and not retry_delays
    recorded = json.loads(next((out / "artifacts").glob("*-attempt-1/*/*.json")).read_text())
    assert recorded["provider_retry_after_seconds"] == 120
    assert recorded["retry_delay_seconds"] is None
