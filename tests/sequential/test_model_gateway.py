from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

from pancreatic_agent.sequential.contracts import seal
from tests.sequential.test_memory_decision import release_at

import httpx
import openai
import pytest

from pancreatic_agent.contracts.pdac_v21.common import (
    InvocationContext,
    ModelMessage,
    ModelRequest,
    Usage,
)
from pancreatic_agent.sequential.model_gateway import (
    LegacyTransportAdapter,
    OpenAISDKAdapter,
    ProviderObservation,
    StaticProviderAdapter,
    UnifiedModelGateway,
    expected_cache_namespace,
)
from pancreatic_agent.sequential.persistence import (
    EPISODE_DEVELOPMENT_BUDGET_ID,
    ArtifactRepository,
    BindingMismatch,
    ModelInvocationUnresolved,
    RunRepository,
)


def request(request_id="REQ-1"):
    return ModelRequest(request_id=request_id, messages=(ModelMessage(role="user", content="synthetic"),),
                        tools=(), model="synthetic-model", temperature=0, max_output_tokens=100,
                        timeout_seconds=1, wire_schema=None, output_contract="DecisionPlan@2.1.0",
                        response_mode="JSON_OBJECT")


def context(condition="Z0", repetition=0, patient="P", purpose="D_evo", run_id="RUN"):
    value = InvocationContext(patient_id=patient, purpose=purpose, condition=condition,
                              repetition=repetition, run_id=run_id, budget_id="B", cache_namespace="pending")
    return value.model_copy(update={"cache_namespace": expected_cache_namespace(value)})


def success(content='{"mode":"ADVANCE"}'):
    return ProviderObservation(status="SUCCESS", raw_content=content,
        usage=Usage(status="REPORTED", prompt_tokens=3, completion_tokens=2, total_tokens=5),
        provider_request_id="provider-1", http_status=200)


def authorize(gateway, ctx=None, req=None):
    ctx, req = ctx or context(), req or request()
    from tests.sequential.synthetic import checkpoint
    cp = seal(checkpoint().model_copy(update={"patient_id": ctx.patient_id, "content_sha256": None}))
    release, _ = release_at(cp)
    gateway.start_run(ctx, "EP-1", [release], req.model, {req.output_contract}, "test-config",
                      authorized_by="fixture-coordinator", expires_at=time.time() + 300)
    gateway.bind_request(req, ctx, "EP-1", [release])
    return release


def authorize_development(gateway, req):
    ctx = context(condition="EPISODE_CONSTRUCTION_RETROSPECTIVE").model_copy(
        update={"budget_id": EPISODE_DEVELOPMENT_BUDGET_ID})
    scope = [{"source_handle": "src", "patient_alias": ctx.patient_id,
              "body_sha256": "a" * 64, "source_version": "v1",
              "deidentification_receipt_sha256": "b" * 64,
              "authorization_basis": "SYNTHETIC_TEST"}]
    req = req.model_copy(update={"output_contract": "EPISODE11_DISCOVERY"})
    gateway.start_source_construction(ctx, scope, req.model, {req.output_contract}, "test-config",
                                      authorized_by="fixture-coordinator", expires_at=None)
    gateway.bind_source_request(req, ctx, scope, "test-config")
    return ctx, req


def new_gateway(root, adapter):
    repo = RunRepository(root / "ledger.sqlite", ArtifactRepository(root / "artifacts"))
    repo.create_run("RUN", "P", "D_evo", max_model_requests=4)
    return UnifiedModelGateway(adapter, repository=repo, max_attempts=1)


@pytest.mark.parametrize("adapter", [
    OpenAISDKAdapter(api_key="not-used", client=SimpleNamespace()),
    LegacyTransportAdapter(SimpleNamespace(max_attempts=1)),
], ids=["sdk", "legacy"])
def test_network_adapters_require_explicit_grant_even_for_synthetic_releases(tmp_path, adapter):
    gateway = new_gateway(tmp_path, adapter)
    release, _ = release_at()
    ctx, req = context(), request()
    try:
        with pytest.raises(BindingMismatch, match="EXPLICIT_RUN_AUTHORIZATION_REQUIRED"):
            gateway.start_run(ctx, "EP-1", [release], req.model, {req.output_contract}, "test-config")
        assert not gateway.repository.has_run_authorization(ctx.run_id)
    finally:
        gateway.repository.close()


def test_tech008_cache_is_bound_to_patient_condition_run_and_independent_repetition(tmp_path):
    async def scenario():
        provider = StaticProviderAdapter([success(), success(), success(), success()])
        gateway = new_gateway(tmp_path, provider)
        authorize(gateway)
        first = await gateway.invoke(request(), context())
        cached = await gateway.invoke(request(), context())
        assert first.provider_invocation_occurred and cached.cache_hit
        assert not cached.provider_invocation_occurred
        for ctx in (context(condition="Z1", run_id="R2"), context(repetition=1, run_id="R3"),
                    context(patient="OTHER", run_id="R4")):
            gateway.repository.create_run(ctx.run_id, ctx.patient_id, ctx.purpose, max_model_requests=1)
            authorize(gateway, ctx)
            assert not (await gateway.invoke(request(), ctx)).cache_hit
        gateway.repository.close()
        assert len(provider.calls) == 4
    asyncio.run(scenario())


def test_tech009_only_gateway_retries_and_http_attempts_match_ledger(tmp_path):
    async def scenario():
        repository = RunRepository(tmp_path / "ledger.sqlite", ArtifactRepository(tmp_path / "artifacts"))
        repository.create_run("RUN", "P", "D_evo", max_model_requests=2)
        provider = StaticProviderAdapter([
            ProviderObservation(status="PROVIDER_ERROR", error_code="RATE_LIMIT", retryable=True, http_status=429),
            success(),
        ])
        gateway = UnifiedModelGateway(provider, repository=repository, max_attempts=2,
                                      sleeper=lambda _: asyncio.sleep(0))
        authorize(gateway)
        result = await gateway.invoke(request(), context())
        assert result.status == "SUCCESS"
        assert len(provider.calls) == 2
        assert len(result.attempts) == 2
        row = repository.connection.execute("SELECT http_attempt_count,usage_json FROM model_invocations").fetchone()
        assert row[0] == 2 and '"total_tokens":5' in row[1]
        repository.close()
    asyncio.run(scenario())


def test_tech006_timeout_after_send_is_unknown_and_not_retried(tmp_path):
    async def scenario():
        repository = RunRepository(tmp_path / "ledger.sqlite", ArtifactRepository(tmp_path / "artifacts"))
        repository.create_run("RUN", "P", "D_evo", max_model_requests=3)
        provider = StaticProviderAdapter([openai.APITimeoutError(request=None)])
        gateway = UnifiedModelGateway(provider, repository=repository, max_attempts=3)
        authorize(gateway)
        result = await gateway.invoke(request(), context())
        assert result.status == "EXTERNAL_OUTCOME_UNKNOWN"
        assert result.usage.status == "UNKNOWN" and result.usage.total_tokens is None
        assert len(provider.calls) == 1 and len(result.attempts) == 1
        assert repository.connection.execute("SELECT http_attempt_count FROM model_invocations").fetchone()[0] == 1
        repository.close()
    asyncio.run(scenario())


def test_tech012_sdk_adapter_preserves_refusal_usage_and_tool_request_semantics(tmp_path):
    class Completions:
        async def create(self, **kwargs):
            self.kwargs = kwargs
            message = SimpleNamespace(content=None, refusal="synthetic refusal")
            return SimpleNamespace(id="provider-req", choices=[SimpleNamespace(message=message, finish_reason="stop")],
                usage=SimpleNamespace(prompt_tokens=1, completion_tokens=0, total_tokens=1))
    completions = Completions()
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    adapter = OpenAISDKAdapter(api_key="not-used", client=client, thinking="disabled")
    gateway = new_gateway(tmp_path / "configured", adapter)
    authorize(gateway)
    observation = asyncio.run(gateway.invoke(request(), context()))
    gateway.repository.close()
    assert observation.status == "REFUSED"
    assert observation.refusal == "synthetic refusal"
    assert observation.usage.total_tokens == 1
    assert completions.kwargs["response_format"] == {"type": "json_object"}
    assert completions.kwargs["extra_body"] == {"thinking": {"type": "disabled"}}
    without_thinking = OpenAISDKAdapter(api_key="not-used", client=client)
    gateway = new_gateway(tmp_path / "default", without_thinking)
    authorize(gateway)
    asyncio.run(gateway.invoke(request(), context()))
    gateway.repository.close()
    assert "thinking" not in completions.kwargs


def test_batch_natural_response_retains_text_through_licensed_gateway(tmp_path):
    raw = "  临床判断\n\n建议与依据。\n"

    class Completions:
        async def create(self, **kwargs):
            self.kwargs = kwargs
            return SimpleNamespace(id="provider-req", model="synthetic-model", usage=None,
                choices=[SimpleNamespace(message=SimpleNamespace(content=raw, refusal=None), finish_reason="stop")])

    completions = Completions()
    adapter = OpenAISDKAdapter(api_key="not-used", client=SimpleNamespace(chat=SimpleNamespace(completions=completions)))
    gateway = new_gateway(tmp_path, adapter)
    text_request = request().model_copy(update={"response_mode": "TEXT"})
    authorize(gateway, req=text_request)
    observed = asyncio.run(gateway.invoke(text_request, context()))
    assert observed.status == "SUCCESS" and observed.raw_content == raw
    assert observed.parsed_json is None and observed.response_mode == "TEXT"
    assert "response_format" not in completions.kwargs
    gateway.repository.verify_model_result(text_request, observed, context())
    assert asyncio.run(gateway.invoke(text_request, context())).cache_hit
    json_request = request("JSON-CONTROL")
    authorize(gateway, req=json_request)
    observed_json = asyncio.run(gateway.invoke(json_request, context()))
    assert observed_json.status == "PARSE_ERROR" and observed_json.raw_content == raw
    assert completions.kwargs["response_format"] == {"type": "json_object"}
    gateway.repository.close()


def test_sdk_adapter_can_isolate_and_close_each_provider_connection(monkeypatch, tmp_path):
    clients = []

    class Completions:
        async def create(self, **kwargs):
            message = SimpleNamespace(content='{"ok":true}', refusal=None)
            return SimpleNamespace(
                id="provider-req", choices=[SimpleNamespace(message=message, finish_reason="stop")],
                usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2))

    class Client:
        def __init__(self):
            self.chat = SimpleNamespace(completions=Completions())
            self.closed = False

        async def close(self):
            self.closed = True

    def factory(**kwargs):
        client = Client()
        clients.append(client)
        return client

    monkeypatch.setattr(openai, "AsyncOpenAI", factory)
    adapter = OpenAISDKAdapter(
        api_key="not-used", base_url="https://synthetic.invalid", thinking="disabled",
        fresh_client_per_request=True)
    gateway = new_gateway(tmp_path, adapter)
    for number in (1, 2):
        req = request(f"REQ-FRESH-{number}")
        authorize(gateway, req=req)
        asyncio.run(gateway.invoke(req, context()))
    gateway.repository.close()
    assert len(clients) == 2
    assert all(client.closed for client in clients)


class ChunkStream:
    def __init__(self, chunks, delays=()):
        self.chunks = chunks
        self.delays = delays
        self.index = 0
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.index == len(self.chunks):
            raise StopAsyncIteration
        if self.delays:
            await asyncio.sleep(self.delays[self.index])
        chunk = self.chunks[self.index]
        self.index += 1
        return chunk

    async def close(self):
        self.closed = True


def stream_chunk(content=None, *, finish=None, usage=None):
    choices = [] if usage is not None and finish is None else [SimpleNamespace(
        delta=SimpleNamespace(content=content, refusal=None, tool_calls=None),
        finish_reason=finish)]
    return SimpleNamespace(id="provider-stream", model="synthetic-model", usage=usage, choices=choices)


def streaming_gateway(root, chunks, delays=(), *, idle=0.02, wait_for_provider=False):
    stream = ChunkStream(chunks, delays)

    class Completions:
        async def create(self, **kwargs):
            self.kwargs = kwargs
            return stream

    completions = Completions()
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    adapter = OpenAISDKAdapter(api_key="not-used", client=client, streaming=True,
                               stream_idle_timeout_seconds=idle,
                               wait_for_provider_after_send=wait_for_provider)
    return new_gateway(root, adapter), completions, stream


def test_sdk_stream_preserves_json_usage_and_progress_beyond_idle_window(tmp_path):
    chunks = [stream_chunk('{"ok":'), stream_chunk("true}"), stream_chunk(finish="stop"),
              stream_chunk(usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2, total_tokens=5))]
    gateway, completions, stream = streaming_gateway(tmp_path, chunks, delays=(0.015, 0.015, 0.015, 0.015))
    authorize(gateway)
    result = asyncio.run(gateway.invoke(request(), context()))
    assert result.status == "SUCCESS" and result.parsed_json == {"ok": True}
    assert result.usage.total_tokens == 5 and result.finish_reason == "stop"
    assert completions.kwargs["stream"] is True
    assert completions.kwargs["stream_options"] == {"include_usage": True}
    assert stream.closed
    gateway.repository.close()


def test_sdk_stream_length_retains_partial_output_as_truncated(tmp_path):
    chunks = [stream_chunk('{"ok":'), stream_chunk(finish="length"),
              stream_chunk(usage=SimpleNamespace(prompt_tokens=3, completion_tokens=100, total_tokens=103))]
    gateway, _, stream = streaming_gateway(tmp_path, chunks)
    authorize(gateway)
    result = asyncio.run(gateway.invoke(request(), context()))
    assert result.status == "FAILED" and result.error_code == "OUTPUT_TRUNCATED"
    assert result.raw_content == '{"ok":' and result.finish_reason == "length"
    assert stream.closed
    gateway.repository.close()


def test_sdk_stream_error_preserves_available_provider_metadata(tmp_path):
    chunk = {
        "id": "fixture-completion", "object": "chat.completion.chunk", "created": 1, "model": "synthetic-model",
        "choices": [{"index": 0, "delta": {"content": '{"ok":true}'}, "finish_reason": None}],
    }
    error = {"error": {"code": "fixture-stream-error", "message": "fixture message"}}
    body = "".join(f"data: {json.dumps(frame)}\n\n" for frame in (chunk, error))

    async def call():
        def respond(_):
            return httpx.Response(200, headers={"x-request-id": "fixture-http", "content-type": "text/event-stream"},
                                  text=body)

        async with openai.AsyncOpenAI(api_key="local", base_url="https://example.invalid/v1", max_retries=0,
                                      http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond))) as client:
            adapter = OpenAISDKAdapter(api_key="local", client=client, streaming=True)
            gateway = new_gateway(tmp_path, adapter)
            try:
                ctx, req = authorize_development(gateway, request())
                return await gateway.invoke(req, ctx)
            finally:
                gateway.repository.close()

    result = asyncio.run(call())
    assert result.status == "PROVIDER_ERROR" and result.error_code == "PROVIDER_STREAM_ERROR"
    assert result.finish_reason is None and result.usage.total_tokens is None
    assert result.raw_content == '{"ok":true}' and result.parsed_json is None
    receipt, = (tmp_path / "artifacts").glob("INV-*-attempt-1/1/*.json")
    metadata = json.loads(receipt.read_bytes())
    assert (metadata["http_status"], metadata["http_request_id"], metadata["completion_id"],
            metadata["provider_error_code"]) == (200, "fixture-http", "fixture-completion", "fixture-stream-error")
    assert "fixture message" not in receipt.read_text()


def test_sdk_stream_ended_before_finish_stays_unknown(tmp_path):
    gateway, _, stream = streaming_gateway(tmp_path, [stream_chunk('{"ok":true}')])
    ctx, req = authorize_development(gateway, request())
    result = asyncio.run(gateway.invoke(req, ctx))
    assert result.status == "EXTERNAL_OUTCOME_UNKNOWN"
    assert result.error_code == "PROVIDER_STREAM_ENDED_WITHOUT_FINISH"
    assert result.parsed_json is None and result.usage.total_tokens is None
    assert [attempt.status for attempt in result.attempts] == ["OUTCOME_UNKNOWN"]
    assert stream.closed
    gateway.repository.close()


def test_sdk_stream_idle_timeout_is_unknown_and_single_attempt(tmp_path):
    gateway, _, stream = streaming_gateway(tmp_path, [stream_chunk('{"ok":true}')], delays=(0.05,), idle=0.005)
    ctx, req = authorize_development(gateway, request().model_copy(update={"timeout_seconds": 1}))
    result = asyncio.run(gateway.invoke(req, ctx))
    assert result.status == "EXTERNAL_OUTCOME_UNKNOWN"
    assert result.error_code == "PROVIDER_STREAM_IDLE_TIMEOUT_OUTCOME_UNKNOWN"
    assert len(result.attempts) == 1 and result.attempts[0].status == "OUTCOME_UNKNOWN"
    assert stream.closed
    gateway.repository.close()


def test_sdk_stream_overall_deadline_remains_distinct_from_idle_timeout(tmp_path):
    gateway, _, stream = streaming_gateway(tmp_path, [stream_chunk('{"ok":true}')], delays=(0.05,), idle=1)
    ctx, req = authorize_development(gateway, request().model_copy(update={"timeout_seconds": 0.005}))
    result = asyncio.run(gateway.invoke(req, ctx))
    assert result.status == "EXTERNAL_OUTCOME_UNKNOWN"
    assert result.error_code == "PROVIDER_ATTEMPT_DEADLINE_OUTCOME_UNKNOWN"
    assert stream.closed
    gateway.repository.close()


def test_sdk_stream_wait_policy_has_no_local_idle_or_overall_deadline(tmp_path):
    gateway, completions, stream = streaming_gateway(
        tmp_path, [stream_chunk('{"ok":true}'), stream_chunk(finish="stop")],
        delays=(0.05, 0.05), idle=None, wait_for_provider=True)
    ctx, req = authorize_development(gateway, request().model_copy(update={"timeout_seconds": 0.005}))
    result = asyncio.run(gateway.invoke(req, ctx))
    assert result.status == "SUCCESS" and result.parsed_json == {"ok": True}
    timeout = completions.kwargs["timeout"]
    assert timeout.connect == 0.005 and timeout.read is None
    assert stream.closed
    gateway.repository.close()


def test_sdk_nonstream_wait_policy_has_no_local_overall_deadline(tmp_path):
    class Completions:
        async def create(self, **kwargs):
            self.kwargs = kwargs
            await asyncio.sleep(0.05)
            message = SimpleNamespace(content='{"ok":true}', refusal=None)
            return SimpleNamespace(id="provider-req", model="synthetic-model",
                choices=[SimpleNamespace(message=message, finish_reason="stop")],
                usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2, total_tokens=5))

    completions = Completions()
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    adapter = OpenAISDKAdapter(api_key="not-used", client=client, wait_for_provider_after_send=True)
    gateway = new_gateway(tmp_path, adapter)
    ctx, req = authorize_development(gateway, request().model_copy(update={"timeout_seconds": 0.005}))
    result = asyncio.run(gateway.invoke(req, ctx))
    assert result.status == "SUCCESS" and result.parsed_json == {"ok": True}
    assert completions.kwargs["timeout"].read is None
    gateway.repository.close()


def test_tech012_legacy_and_sdk_adapters_share_gateway_output_contract(tmp_path):
    class Legacy:
        max_attempts = 1
        def complete(self, messages, **kwargs):
            return {"mode": "ADVANCE"}, {"usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}}
    async def scenario():
        gateway = new_gateway(tmp_path, LegacyTransportAdapter(Legacy()))
        authorize(gateway)
        result = await gateway.invoke(request(), context())
        assert result.status == "SUCCESS"
        assert result.parsed_json == {"mode": "ADVANCE"}
        assert result.usage.total_tokens == 3
    asyncio.run(scenario())


def test_aud004_gateway_rejects_cross_patient_cross_purpose_and_stale_cached_context(tmp_path):
    async def scenario():
        repository = RunRepository(tmp_path / "ledger.sqlite", ArtifactRepository(tmp_path / "artifacts"))
        repository.create_run("RUN", "P", "D_evo", max_model_requests=3)
        provider = StaticProviderAdapter([success()])
        gateway = UnifiedModelGateway(provider, repository=repository, max_attempts=1)
        authorize(gateway, req=request("CONTROL"))
        assert (await gateway.invoke(request("CONTROL"), context())).status == "SUCCESS"
        with pytest.raises(BindingMismatch, match="PATIENT_OR_PURPOSE"):
            await gateway.invoke(request("WRONG-PATIENT"), context(patient="OTHER"))
        with pytest.raises(BindingMismatch, match="PATIENT_OR_PURPOSE"):
            await gateway.invoke(request("WRONG-PURPOSE"), context(purpose="D_locked"))
        assert len(provider.calls) == 1
        repository.connection.execute("UPDATE runs SET patient_id='OTHER' WHERE run_id='RUN'")
        with pytest.raises(BindingMismatch, match="PATIENT_OR_PURPOSE"):
            await gateway.invoke(request("CONTROL"), context())
        assert len(provider.calls) == 1
        repository.close()
    asyncio.run(scenario())


def test_aud005_cancelled_invocation_is_unknown_and_cannot_be_resent_on_recovery(tmp_path):
    class InterruptedProvider:
        def __init__(self):
            self.calls = []

        async def send_once(self, value):
            self.calls.append(value)
            raise asyncio.CancelledError()

    async def scenario():
        repository = RunRepository(tmp_path / "ledger.sqlite", ArtifactRepository(tmp_path / "artifacts"))
        repository.create_run("RUN", "P", "D_evo", max_model_requests=3)
        provider = InterruptedProvider()
        authorize(UnifiedModelGateway(provider, repository=repository))
        with pytest.raises(asyncio.CancelledError):
            await UnifiedModelGateway(provider, repository=repository, max_attempts=1).invoke(request(), context())
        row = repository.connection.execute(
            "SELECT status,http_attempt_count FROM model_invocations").fetchone()
        assert tuple(row) == ("EXTERNAL_OUTCOME_UNKNOWN", 1)
        with pytest.raises(ModelInvocationUnresolved, match="EXTERNAL_OUTCOME_UNKNOWN"):
            await UnifiedModelGateway(provider, repository=repository, max_attempts=1).invoke(request(), context())
        assert len(provider.calls) == 1
        assert repository.connection.execute(
            "SELECT COUNT(*) FROM model_invocations").fetchone()[0] == 1
        repository.close()
    asyncio.run(scenario())


def test_aud005_terminal_failure_can_be_retried_without_blocking_a_new_invocation(tmp_path):
    async def scenario():
        repository = RunRepository(tmp_path / "ledger.sqlite", ArtifactRepository(tmp_path / "artifacts"))
        repository.create_run("RUN", "P", "D_evo", max_model_requests=3)
        provider = StaticProviderAdapter([RuntimeError("TERMINAL_SYNTHETIC_FAILURE"), success()])
        gateway = UnifiedModelGateway(provider, repository=repository, max_attempts=1)
        authorize(gateway)
        assert (await gateway.invoke(request(), context())).status == "FAILED"
        assert (await gateway.invoke(request(), context())).status == "SUCCESS"
        assert len(provider.calls) == 2
        assert repository.connection.execute(
            "SELECT COUNT(*) FROM model_invocations").fetchone()[0] == 2
        repository.close()
    asyncio.run(scenario())
