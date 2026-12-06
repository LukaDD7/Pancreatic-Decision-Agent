from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from pancreatic_agent.sequential.contracts import seal
from tests.sequential.test_memory_decision import release_at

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
