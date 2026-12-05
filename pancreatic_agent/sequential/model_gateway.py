from __future__ import annotations

import asyncio
import hashlib
import secrets
import time
from contextvars import ContextVar
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

import openai

from pancreatic_agent.contracts.pdac_v21.common import (
    FunctionToolCall,
    HTTPAttempt,
    InvocationContext,
    ModelCallResult,
    ModelRequest,
    Usage,
)

from .contracts import canonical_json, canonical_sha256, parse_json_bytes
from .persistence import BindingMismatch, RunRepository


@dataclass(frozen=True)
class ProviderObservation:
    status: str
    raw_content: str | None = None
    parsed_json: dict[str, Any] | None = None
    refusal: str | None = None
    finish_reason: str | None = None
    provider_request_id: str | None = None
    usage: Usage = field(default_factory=lambda: Usage(
        status="UNKNOWN", prompt_tokens=None, completion_tokens=None, total_tokens=None))
    error_code: str | None = None
    http_status: int | None = None
    retryable: bool = False
    outcome_unknown: bool = False
    tool_calls: tuple[FunctionToolCall, ...] = ()


class ProviderAdapter(Protocol):
    async def send_once(self, request: ModelRequest) -> ProviderObservation: ...


class ModelGateway(Protocol):
    async def invoke(self, request: ModelRequest, context: InvocationContext) -> ModelCallResult: ...


def expected_cache_namespace(context: InvocationContext) -> str:
    value = {"protocol": "2.1", "patient_id": context.patient_id, "purpose": context.purpose,
             "condition": context.condition, "repetition": context.repetition, "run_id": context.run_id}
    return "pdac-v21-" + canonical_sha256(value)


def _request_payload(request: ModelRequest) -> dict[str, Any]:
    return request.model_dump(mode="json")


def _parse_provider_json(content: str | None) -> tuple[dict[str, Any] | None, str | None]:
    if content is None:
        return None, "PROVIDER_CONTENT_MISSING"
    try:
        value = parse_json_bytes(content.encode("utf-8"))
    except (ValueError, UnicodeError):
        return None, "PROVIDER_OUTPUT_NOT_STRICT_JSON"
    if not isinstance(value, dict):
        return None, "PROVIDER_OUTPUT_NOT_OBJECT"
    return value, None


# Only the gateway can dispatch the request reserved against the current run.
_dispatch = ContextVar("pdac_dispatch", default=None)


def _require_dispatch(adapter, request):
    ticket = _dispatch.get()
    if ticket is None or ticket[0] is not adapter or ticket[1] != canonical_sha256(_request_payload(request)):
        raise BindingMismatch("LICENSED_GATEWAY_DISPATCH_REQUIRED")
    ticket[2]()


class UnifiedModelGateway:
    def __init__(self, adapter: ProviderAdapter, *, repository: RunRepository | None = None,
                 max_attempts: int = 2, sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep):
        if max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        self.adapter = adapter
        self.repository = repository
        self.max_attempts = max_attempts
        self.sleeper = sleeper
        self._memory_cache: dict[tuple[str, str], ModelCallResult] = {}

    @property
    def provider_profile(self):
        adapter = getattr(self.adapter, "adapter", self.adapter)
        return canonical_sha256({"adapter": type(adapter).__module__ + "." + type(adapter).__qualname__,
                                 "endpoint": str(getattr(adapter, "base_url", None) or
                                                 getattr(getattr(adapter, "client", None), "base_url", "")),
                                 "thinking": getattr(adapter, "thinking", None),
                                 "fresh_client": getattr(adapter, "fresh_client_per_request", None)})

    def start_run(self, context, episode_id, releases, model, contracts, config_hash, *, resume=False,
                  authorized_by=None, expires_at=None, comparison_context=None):
        """Only offline synthetic fixtures can run without an explicit coordinator grant."""
        if self.repository is None:
            raise BindingMismatch("MODEL_AUTHORIZATION_LEDGER_REQUIRED")
        releases, contracts = tuple(releases), tuple(contracts)
        if not self.repository.has_run_authorization(context.run_id):
            if resume:
                raise BindingMismatch("ORIGINAL_RUN_AUTHORIZATION_REQUIRED_FOR_RESUME")
            if (authorized_by is None and getattr(self.adapter, "offline_fixture", False) is True
                    and releases and all(r.data_origin == "SYNTHETIC" for r in releases)):
                authorized_by, expires_at = "synthetic-fixture-coordinator", time.time() + 86400
            if not authorized_by or expires_at is None:
                raise BindingMismatch("EXPLICIT_RUN_AUTHORIZATION_REQUIRED")
            self.repository.grant_model_run(context, episode_id=episode_id, releases=releases, model=model,
                output_contracts=contracts, expires_at=expires_at, authorized_by=authorized_by,
                provider_profile=self.provider_profile, config_hash=config_hash, comparison_context=comparison_context)
        _, scope = self.repository.check_release_scope(context, episode_id, releases, model, self.provider_profile)
        if scope["config_hash"] != config_hash or not set(contracts) <= set(scope["contracts"]):
            raise BindingMismatch("RUN_CONFIGURATION_OR_CONTRACT_CHANGED")

    def bind_request(self, request, context, episode_id, releases):
        self.repository.bind_model_request(request, context, episode_id, releases, self.provider_profile)

    def start_source_construction(self, context, sources, model, contracts, config_hash, *,
                                  resume=False, authorized_by=None, expires_at=None):
        if self.repository is None:
            raise BindingMismatch("MODEL_AUTHORIZATION_LEDGER_REQUIRED")
        sources, contracts = tuple(sources), tuple(contracts)
        if not self.repository.has_run_authorization(context.run_id):
            if resume:
                raise BindingMismatch("ORIGINAL_RUN_AUTHORIZATION_REQUIRED_FOR_RESUME")
            self.repository.grant_source_construction_run(context, sources=sources,
                model=model, output_contracts=contracts, config_hash=config_hash,
                authorized_by=authorized_by, expires_at=expires_at,
                provider_profile=self.provider_profile)
        _, scope = self.repository.check_source_construction_scope(
            context, sources, model, self.provider_profile, config_hash)
        if not set(contracts) <= set(scope["contracts"]):
            raise BindingMismatch("RUN_CONFIGURATION_OR_CONTRACT_CHANGED")

    def bind_source_request(self, request, context, sources, config_hash):
        self.repository.bind_source_construction_request(request, context, sources,
                                                        self.provider_profile, config_hash)

    async def invoke(self, request: ModelRequest, context: InvocationContext, *,
                     attempt_limit: int | None = None) -> ModelCallResult:
        max_attempts = self.max_attempts if attempt_limit is None else min(attempt_limit, self.max_attempts)
        if max_attempts < 1:
            raise ValueError("attempt_limit must be positive")
        if context.cache_namespace != expected_cache_namespace(context):
            raise ValueError("CACHE_NAMESPACE_BINDING_MISMATCH")
        if self.repository is None:
            raise BindingMismatch("MODEL_AUTHORIZATION_LEDGER_REQUIRED")
        self.repository.authorize_model_invocation(context.run_id, context.patient_id, context.purpose)
        grant, scope = self.repository.current_run_authorization(context.run_id)
        if (context.model_dump(mode="json") not in (scope["context"], scope.get("comparison")) or scope["provider_profile"] != self.provider_profile
                or scope["model"] != request.model or request.output_contract not in scope["contracts"]):
            raise BindingMismatch("RUN_AUTHORIZATION_SCOPE_MISMATCH")
        namespace = context.cache_namespace + "-" + grant
        request_json = canonical_json(_request_payload(request))
        request_hash = hashlib.sha256(request_json.encode("utf-8")).hexdigest()
        def validate():
            self.repository.validate_request_use(context.run_id, request_hash, namespace)
        validate()
        cache_key = (namespace, request_hash)
        cached = self._memory_cache.get(cache_key)
        if cached is None and self.repository is not None:
            persisted = self.repository.successful_model_result(context.run_id, request_hash, namespace)
            if persisted is not None:
                persisted["cache_hit"] = True
                persisted["provider_invocation_occurred"] = False
                cached = ModelCallResult.model_validate_json(canonical_json(persisted), strict=True)
        if cached is not None:
            validate()
            cached = cached.model_copy(update={"cache_hit": True, "provider_invocation_occurred": False})
            self._memory_cache[cache_key] = cached
            return cached
        invocation_id = "INV-" + secrets.token_hex(16)
        if self.repository is not None:
            reservation = self.repository.begin_model_invocation(
                context.run_id, invocation_id, request_hash, namespace)
            if reservation == "SUCCESS":
                persisted = self.repository.successful_model_result(
                    context.run_id, request_hash, namespace)
                if persisted is None:
                    raise RuntimeError("MODEL_INVOCATION_SUCCESS_RECONCILIATION_FAILED")
                persisted["cache_hit"] = True
                persisted["provider_invocation_occurred"] = False
                cached = ModelCallResult.model_validate_json(canonical_json(persisted), strict=True)
                validate()
                self._memory_cache[cache_key] = cached
                return cached
        attempts: list[HTTPAttempt] = []
        final: ModelCallResult | None = None
        for attempt_number in range(1, max_attempts + 1):
            if self.repository is not None:
                reserved = self.repository.reserve_http_attempt(invocation_id)
                if reserved != attempt_number:
                    raise RuntimeError("HTTP_ATTEMPT_LEDGER_SEQUENCE_MISMATCH")
            try:
                active_adapter = getattr(self.adapter, "adapter", self.adapter)
                ticket = _dispatch.set((active_adapter, request_hash, validate))
                try:
                    observation = await self.adapter.send_once(request)
                finally:
                    _dispatch.reset(ticket)
            except BindingMismatch:
                raise
            except asyncio.CancelledError:
                observation = ProviderObservation(
                    status="EXTERNAL_OUTCOME_UNKNOWN",
                    error_code="PROVIDER_OUTCOME_UNKNOWN_AFTER_SEND",
                    outcome_unknown=True)
                attempts.append(HTTPAttempt(
                    attempt=attempt_number, status="OUTCOME_UNKNOWN",
                    reason_code=observation.error_code, http_status=None))
                final = self._result(
                    request.request_id, invocation_id, request_hash,
                    "EXTERNAL_OUTCOME_UNKNOWN", observation, attempts)
                if self.repository is not None:
                    self.repository.finish_model_invocation(
                        invocation_id, final.status, final.model_dump(mode="json"),
                        final.usage.model_dump(mode="json"))
                raise
            except Exception as exc:  # noqa: BLE001
                # Preserve diagnostic *types* at the first failed boundary.
                # Exception messages/URLs may contain credentials or source
                # bodies, so they are deliberately not copied into artifacts.
                if self.repository is not None:
                    chain=[]; seen=set(); cause=exc
                    while cause is not None and id(cause) not in seen and len(chain)<12:
                        seen.add(id(cause))
                        chain.append({"module":type(cause).__module__,"type":type(cause).__name__,
                            "errno":getattr(cause,"errno",None) if isinstance(getattr(cause,"errno",None),int) else None})
                        cause=cause.__cause__ or cause.__context__
                    self.repository.artifacts.put_immutable({
                        "invocation_id":invocation_id,"request_sha256":request_hash,
                        "attempt":attempt_number,"exception_type_chain":chain,
                        "diagnostic_scope":"TYPE_CHAIN_ONLY_NO_MESSAGES_OR_REQUEST_VALUES",
                    },artifact_id=invocation_id+"-exception-"+str(attempt_number),revision_id="1")
                observation = self._classify_exception(exc)
            if observation.outcome_unknown:
                attempts.append(HTTPAttempt(attempt=attempt_number, status="OUTCOME_UNKNOWN",
                                            reason_code=observation.error_code or "EXTERNAL_OUTCOME_UNKNOWN",
                                            http_status=observation.http_status))
                final = self._result(request.request_id, invocation_id, request_hash,
                                     "EXTERNAL_OUTCOME_UNKNOWN", observation, attempts)
                break
            if observation.status in {"SUCCESS", "TOOL_CALLS"} and (observation.tool_calls or observation.finish_reason == "tool_calls"):
                permitted = bool(observation.tool_calls and request.tools and request.tool_choice != "none")
                observation = ProviderObservation(**{**observation.__dict__, "parsed_json": None,
                    "status": "TOOL_CALLS" if permitted else "FAILED",
                    "error_code": None if permitted else "UNEXPECTED_PROVIDER_TOOL_CALLS"})
                attempts.append(HTTPAttempt(attempt=attempt_number, status="SUCCESS",
                                            reason_code=observation.error_code, http_status=observation.http_status))
                final = self._result(request.request_id, invocation_id, request_hash,
                                     observation.status, observation, attempts)
                break
            if observation.status == "SUCCESS":
                parsed, parse_error = _parse_provider_json(observation.raw_content)
                observation = ProviderObservation(**{**observation.__dict__, "parsed_json": parsed,
                    "status": "SUCCESS" if parse_error is None else "PARSE_ERROR",
                    "error_code": parse_error})
                attempts.append(HTTPAttempt(attempt=attempt_number, status="SUCCESS",
                                            reason_code=parse_error, http_status=observation.http_status))
                final = self._result(request.request_id, invocation_id, request_hash,
                                     observation.status, observation, attempts)
                break
            attempts.append(HTTPAttempt(attempt=attempt_number, status="FAILED",
                                        reason_code=observation.error_code or observation.status,
                                        http_status=observation.http_status))
            final = self._result(request.request_id, invocation_id, request_hash,
                                 observation.status, observation, attempts)
            if not observation.retryable or attempt_number >= max_attempts:
                break
            await self.sleeper(min(0.1 * (2 ** (attempt_number - 1)), 2.0))
        assert final is not None
        if self.repository is not None and final.status != "EXTERNAL_OUTCOME_UNKNOWN":
            self.repository.artifacts.put_immutable({
                "request_id": request.request_id, "invocation_id": invocation_id,
                "raw_content": final.raw_content, "raw_content_sha256": final.raw_content_sha256,
                "provider_request_id": final.provider_request_id,
                **({"tool_calls": [tool.model_dump(mode="json") for tool in final.tool_calls]} if final.tool_calls else {}),
            }, artifact_id=invocation_id + "-raw", revision_id="1")
        if self.repository is not None:
            self.repository.finish_model_invocation(invocation_id, final.status,
                                                    final.model_dump(mode="json"), final.usage.model_dump(mode="json"))
        validate()
        if final.status == "SUCCESS":
            self._memory_cache[cache_key] = final
        return final

    @staticmethod
    def _result(request_id: str, invocation_id: str, request_hash: str,
                status: str, observation: ProviderObservation, attempts: list[HTTPAttempt]) -> ModelCallResult:
        raw = observation.raw_content
        return ModelCallResult(request_id=request_id, invocation_id=invocation_id,
            request_sha256=request_hash, status=status, raw_content=raw,
            raw_content_sha256=hashlib.sha256(raw.encode("utf-8")).hexdigest() if raw is not None else None,
            parsed_json=observation.parsed_json, tool_calls=observation.tool_calls, refusal=observation.refusal,
            finish_reason=observation.finish_reason, provider_request_id=observation.provider_request_id,
            usage=observation.usage, attempts=tuple(attempts), error_code=observation.error_code)

    @staticmethod
    def _classify_exception(exc: Exception) -> ProviderObservation:
        if isinstance(exc, (openai.APITimeoutError, openai.APIConnectionError)):
            return ProviderObservation(status="EXTERNAL_OUTCOME_UNKNOWN", error_code="PROVIDER_OUTCOME_UNKNOWN_AFTER_SEND",
                                       outcome_unknown=True)
        if isinstance(exc, openai.RateLimitError):
            return ProviderObservation(status="PROVIDER_ERROR", error_code="RATE_LIMIT", retryable=True,
                                       http_status=getattr(exc, "status_code", None))
        if isinstance(exc, openai.APIStatusError):
            status = getattr(exc, "status_code", None)
            return ProviderObservation(status="PROVIDER_ERROR", error_code="PROVIDER_HTTP_ERROR",
                                       retryable=bool(status and status >= 500), http_status=status)
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
            return ProviderObservation(status="EXTERNAL_OUTCOME_UNKNOWN", error_code="PROVIDER_OUTCOME_UNKNOWN_AFTER_SEND",
                                       outcome_unknown=True)
        return ProviderObservation(status="FAILED", error_code=type(exc).__name__)


class OpenAISDKAdapter:
    def __init__(self, *, api_key: str, base_url: str | None = None, client: Any = None,
                 thinking: str | None = None, fresh_client_per_request: bool = False):
        if fresh_client_per_request and client is not None:
            raise ValueError("FRESH_CLIENT_PER_REQUEST_CANNOT_USE_INJECTED_CLIENT")
        self.api_key = api_key
        self.base_url = base_url
        self.fresh_client_per_request = fresh_client_per_request
        self.client = client or (None if fresh_client_per_request else openai.AsyncOpenAI(
            api_key=api_key, base_url=base_url, max_retries=0))
        self.thinking = thinking

    async def send_once(self, request: ModelRequest) -> ProviderObservation:
        _require_dispatch(self, request)
        kwargs: dict[str, Any] = {
            "model": request.model,
            "messages": [message.model_dump(mode="json", exclude_none=True) for message in request.messages],
            "temperature": request.temperature,
            "max_tokens": request.max_output_tokens,
            "timeout": request.timeout_seconds,
        }
        if request.tools:
            kwargs["tools"] = list(request.tools)
            if request.tool_choice is not None:
                kwargs["tool_choice"] = request.tool_choice
        if self.thinking:
            kwargs["extra_body"] = {"thinking": {"type": self.thinking}}
        if request.response_mode == "JSON_SCHEMA":
            if request.wire_schema is None:
                raise ValueError("JSON_SCHEMA response mode requires a wire schema")
            kwargs["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "pdac_v21_output", "schema": request.wire_schema, "strict": True}}
        else:
            kwargs["response_format"] = {"type": "json_object"}
        client = openai.AsyncOpenAI(
            api_key=self.api_key, base_url=self.base_url, max_retries=0
        ) if self.fresh_client_per_request else self.client
        assert client is not None
        try:
            response = await client.chat.completions.create(**kwargs)
        finally:
            if self.fresh_client_per_request:
                await client.close()
        choice = response.choices[0] if response.choices else None
        message = choice.message if choice is not None else None
        content = message.content if message is not None else None
        refusal = message.refusal if message is not None else None
        finish = choice.finish_reason if choice is not None else None
        usage = response.usage
        measured = Usage(status="REPORTED" if usage is not None else "UNKNOWN",
                         prompt_tokens=getattr(usage, "prompt_tokens", None),
                         completion_tokens=getattr(usage, "completion_tokens", None),
                         total_tokens=getattr(usage, "total_tokens", None))
        if refusal:
            return ProviderObservation(status="REFUSED", refusal=refusal, finish_reason=finish,
                                       provider_request_id=getattr(response, "id", None), usage=measured)
        if finish == "length":
            return ProviderObservation(status="FAILED", raw_content=content, finish_reason=finish,
                                       provider_request_id=getattr(response, "id", None), usage=measured,
                                       error_code="OUTPUT_TRUNCATED")
        tool_calls = tuple(FunctionToolCall.model_validate(tool.model_dump(include={"id", "type", "function"}))
                           for tool in (getattr(message, "tool_calls", None) or ()))
        return ProviderObservation(status="TOOL_CALLS" if tool_calls else "SUCCESS", raw_content=content,
                                   finish_reason=finish, provider_request_id=getattr(response, "id", None),
                                   usage=measured, tool_calls=tool_calls)


class LegacyTransportAdapter:
    def __init__(self, transport: Any):
        if getattr(transport, "max_attempts", 1) != 1:
            raise ValueError("Legacy transport retries must be disabled before UnifiedModelGateway use")
        self.transport = transport

    async def send_once(self, request: ModelRequest) -> ProviderObservation:
        _require_dispatch(self, request)
        # The old HTTP transport owns a separate cache and rewrites the wire configuration.
        # Licensed network runs use the request-preserving SDK adapter.
        from scripts.cohort_construction.p2_checkpoint_harness.transport import Transport
        if isinstance(self.transport, Transport):
            raise BindingMismatch("CACHED_LEGACY_TRANSPORT_NOT_LICENSED")
        messages = [message.model_dump(mode="json", exclude_none=True) for message in request.messages]
        try:
            result, receipt = await asyncio.to_thread(self.transport.complete, messages,
                tools=list(request.tools) or None, task=request.request_id, purpose="PDAC_V21")
        except Exception as exc:
            from scripts.cohort_construction.p2_checkpoint_harness.transport import (
                TransportFailed,
            )
            if isinstance(exc, TransportFailed):
                attempts = exc.receipt.get("attempts", [])
                unknown = bool(attempts) and all(item.get("reason_code") == "TRANSPORT_ERROR" for item in attempts)
                last = attempts[-1] if attempts else {}
                return ProviderObservation(status="EXTERNAL_OUTCOME_UNKNOWN" if unknown else "PROVIDER_ERROR",
                    error_code="PROVIDER_OUTCOME_UNKNOWN_AFTER_SEND" if unknown else "PROVIDER_HTTP_ERROR",
                    http_status=last.get("http_status"), retryable=not unknown and bool(last.get("http_status", 0) >= 500),
                    outcome_unknown=unknown)
            raise
        raw = result if isinstance(result, str) else canonical_json(result)
        parsed = result if isinstance(result, dict) else None
        raw_usage = receipt.get("usage")
        usage = Usage(status="REPORTED" if raw_usage else "UNKNOWN",
                      prompt_tokens=(raw_usage or {}).get("prompt_tokens"),
                      completion_tokens=(raw_usage or {}).get("completion_tokens"),
                      total_tokens=(raw_usage or {}).get("total_tokens"))
        status = "SUCCESS" if parsed is not None else "PARSE_ERROR"
        return ProviderObservation(status=status, raw_content=raw, parsed_json=parsed,
                                   provider_request_id=receipt.get("provider_request_id"), usage=usage,
                                   error_code=None if parsed is not None else "PROVIDER_OUTPUT_NOT_OBJECT")


class StaticProviderAdapter:
    offline_fixture = True

    def __init__(self, observations: list[ProviderObservation | Exception]):
        self.observations = list(observations)
        self.calls: list[ModelRequest] = []

    async def send_once(self, request: ModelRequest) -> ProviderObservation:
        self.calls.append(request)
        if not self.observations:
            raise RuntimeError("STATIC_PROVIDER_EXHAUSTED")
        value = self.observations.pop(0)
        if isinstance(value, Exception):
            raise value
        return value
