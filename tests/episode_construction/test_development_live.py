"""Short offline checks of the single-case development entry point."""

import asyncio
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
from pancreatic_agent.episode_construction import budget, live
from pancreatic_agent.episode_construction.budget import DEFAULT_DEVELOPMENT_MODEL, EpisodeExecutionProfile
from pancreatic_agent.episode_construction.runtime import digest
from pancreatic_agent.sequential.model_gateway import (
    ProviderObservation, StaticProviderAdapter, UnifiedModelGateway,
)
from pancreatic_agent.sequential.persistence import (
    ArtifactRepository, ModelInvocationUnresolved, RunRepository,
)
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


@pytest.mark.parametrize("model, temperature, context, output_limit", [
    ("deepseek-v4-pro-0813", 0.0, 1_000_000, 393_216),
    ("kimi-k3.1-pro", 0.6, 299_126, 131_072),
])
def test_ep12_gateway_001_sdk_attempts_recover_and_keep_one_loop(
    development_cli, monkeypatch, retry_delays, tmp_path, model, temperature, context, output_limit,
):
    """The previous path stopped on either SDK exception and used a new loop per turn."""
    _, delivery, output = development_cli
    endpoint = "https://provider.example.test/v1"
    capabilities = tmp_path / "synthetic-provider-capabilities.json"
    capabilities.write_text(json.dumps([{
        "endpoint": endpoint, "thinking": "disabled", "model": model,
        "context_tokens": context, "output_tokens": output_limit, "evidence": "SYNTHETIC_CONTROL_ONLY",
    }]))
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
        if model == "kimi-k3.1-pro" and bodies[-1]["temperature"] != 0.6:
            return httpx.Response(400, json={"error": {"message": "only 0.6 is allowed"}})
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
    assert cli.main(["--patient", ALIAS, "--package", str(delivery.parents[2]),
                     "--output", str(output), "--model", model,
                     "--stop-after", "episode-lifecycle"]) == 0
    assert len(clients) == 1
    assert len(set(loops)) == 1 and close_loops == [loops[0]]
    assert bodies[0] == bodies[1] == bodies[2] == bodies[3]
    assert len(bodies) == 8 and not answers
    experiment, = output.iterdir()
    config = json.loads((experiment / "run_config.json").read_text())
    assert config["execution_profile"] == "development"
    assert config["model"] == config["provider_capacity"]["model"] == model
    assert {body["model"] for body in bodies} == {config["model"]}
    assert {body["temperature"] for body in bodies} == {temperature}
    assert config.get("temperature", 0) == temperature
    assert config["budget"]["effective_request_tokens"] == context
    assert config["request_input_token_limit"] == context - 2_001
    assert config["budget"]["max_output_tokens"] == bodies[0]["max_tokens"] == output_limit
    assert config["timeout_seconds"] == 1_800
    assert config["wait_for_provider_after_send"] is True
    assert config["timeout_policy"] == "CONNECT_ONLY_NO_LOCAL_READ_OR_ATTEMPT_DEADLINE"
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
