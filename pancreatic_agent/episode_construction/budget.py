"""Resolve the Episode runtime's provider capacity and execution policy once."""
from __future__ import annotations

import json
import math
from dataclasses import InitVar, asdict, dataclass, field, fields
from pathlib import Path


BASELINE_REQUEST_TOKENS = 131_072
LEGACY_STAGE_INPUT_TOKENS = 100_000
ORIGINAL_CASE_TOKEN_CAP = 500_000
DEFAULT_DEVELOPMENT_MODEL = "deepseek-v4-pro-0813"
DEFAULT_DEVELOPMENT_TRANSPORT_MODE = "nonstream"
PROVIDER_CAPABILITIES_PATH = Path(__file__).resolve().parents[2] / "config/episode_provider_capabilities.json"
CUMULATIVE_BUDGET_FIELDS = (
    "case_request_cap", "case_token_cap", "global_request_cap", "global_token_cap",
)


@dataclass(frozen=True)
class EpisodeBudget:
    """Request capacity is opt-in for the verified endpoint profile and model.

    Character targets control batching and page sizes. Token limits control
    dispatch and usage. Raising the request window never raises a usage limit.
    """

    provider_max_context_tokens: int | None = None
    provider_profile: str | None = None
    provider_model: str | None = None
    effective_request_tokens: int = BASELINE_REQUEST_TOKENS
    max_output_tokens: int = 10_000
    headroom_tokens: int = 2_000
    discovery_batch_characters: int = 60_000
    source_page_characters: int = 18_000
    source_read_characters: int = 6_000
    candidate_batch_characters: int = 32_000
    max_inline_tool_tokens: int = 12_000
    case_request_cap: int | None = 40
    case_token_cap: int | None = ORIGINAL_CASE_TOKEN_CAP
    global_request_cap: int | None = 120
    global_token_cap: int | None = 1_500_000
    development: InitVar[bool] = False

    def __post_init__(self, development):
        for field in fields(self):
            if field.name.startswith("provider_"):
                continue
            value = getattr(self, field.name)
            if development and field.name in CUMULATIVE_BUDGET_FIELDS and value is None:
                continue
            if type(value) is not int or value < 1:
                raise ValueError(f"EPISODE_BUDGET_REQUIRES_POSITIVE_INTEGER:{field.name}")
        input_tokens = (self.effective_request_tokens - self.headroom_tokens - 1
                        if development else self.request_input_tokens)
        if input_tokens <= 0:
            raise ValueError("EPISODE_BUDGET_REQUIRES_POSITIVE_INPUT_WINDOW")
        if not development and self.case_token_cap > ORIGINAL_CASE_TOKEN_CAP:
            # Prior unknown usage is reserved at this ceiling across revisions.
            raise ValueError("CASE_TOKEN_CAP_EXCEEDS_SHARED_LEDGER_CEILING")
        provider_limit = self.provider_max_context_tokens
        if provider_limit is None:
            if (not development and self.effective_request_tokens > BASELINE_REQUEST_TOKENS
                    or self.provider_profile or self.provider_model):
                raise ValueError("PROVIDER_CONTEXT_CAPACITY_REQUIRED")
        else:
            if type(provider_limit) is not int or provider_limit < 1:
                raise ValueError("PROVIDER_CONTEXT_CAPACITY_REQUIRES_POSITIVE_INTEGER")
            if not self.provider_profile or not self.provider_model:
                raise ValueError("PROVIDER_CONTEXT_CAPACITY_REQUIRES_PROFILE_AND_MODEL")
            if self.effective_request_tokens > provider_limit:
                raise ValueError("EFFECTIVE_WINDOW_EXCEEDS_PROVIDER_CAPACITY")

    @property
    def request_input_tokens(self):
        return self.effective_request_tokens - self.max_output_tokens - self.headroom_tokens

    def validate_provider(self, provider_profile: str, model: str):
        if self.provider_max_context_tokens is not None and (
            self.provider_profile != provider_profile or self.provider_model != model
        ):
            raise ValueError("PROVIDER_CONTEXT_CAPACITY_PROFILE_MISMATCH")

DEFAULT_EPISODE_BUDGET = EpisodeBudget()


def _route(adapter):
    adapter = getattr(adapter, "adapter", adapter)
    if getattr(adapter, "offline_fixture", False) is True:
        return "offline-fixture", None
    return str(getattr(adapter, "base_url", "")).rstrip("/"), getattr(adapter, "thinking", None)


@dataclass(frozen=True)
class ProviderCapacity:
    endpoint: str
    thinking: str | None
    model: str
    context_tokens: int
    output_tokens: int
    temperature: float
    evidence: str

    def __post_init__(self):
        if (type(self.context_tokens) is not int or type(self.output_tokens) is not int
                or not 0 < self.output_tokens <= self.context_tokens or not self.evidence
                or type(self.temperature) not in {int, float}
                or not math.isfinite(self.temperature) or not 0 <= self.temperature <= 2):
            raise ValueError("INVALID_PROVIDER_CAPACITY")

    @classmethod
    def for_route(cls, adapter, model):
        endpoint, thinking = _route(adapter)
        if endpoint == "offline-fixture":
            return cls(endpoint, thinking, model, 1_048_576, 393_216, 0.7, "SYNTHETIC_CONTROL_ONLY")
        rows = json.loads(PROVIDER_CAPABILITIES_PATH.read_text(encoding="utf-8"))
        for row in rows:
            if (row["endpoint"], row["thinking"], row["model"]) == (endpoint, thinking, model):
                return cls(**row)
        raise ValueError(f"EPISODE_PROVIDER_ROUTE_NOT_VERIFIED:{model}")


@dataclass(frozen=True)
class EpisodeExecutionProfile:
    name: str
    budget: EpisodeBudget
    timeout_seconds: float
    http_max_attempts: int
    max_steps_per_turn: int | None
    provider_capacity: ProviderCapacity | None = None
    usage_warning_thresholds: dict[str, int | None] = field(default_factory=dict)
    transport_mode: str | None = None
    max_turns_per_agent = 12
    max_tool_calls_per_step = 16

    def __post_init__(self):
        if self.name not in {"development", "production"}:
            raise ValueError("UNKNOWN_EPISODE_EXECUTION_PROFILE")
        if (type(self.timeout_seconds) not in {int, float}
                or not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0):
            raise ValueError("INVALID_MODEL_REQUEST_TIMEOUT")
        if type(self.http_max_attempts) is not int or self.http_max_attempts < 1:
            raise ValueError("INVALID_HTTP_ATTEMPT_CAP")
        if self.max_steps_per_turn is not None and (
            type(self.max_steps_per_turn) is not int or self.max_steps_per_turn < 1
        ):
            raise ValueError("INVALID_AGENT_STEP_CAP")
        if self.development:
            if any(getattr(self.budget, key) is not None for key in CUMULATIVE_BUDGET_FIELDS):
                raise ValueError("DEVELOPMENT_CUMULATIVE_CAPS_MUST_BE_UNSET")
            if self.provider_capacity is None:
                raise ValueError("PROVIDER_CONTEXT_CAPACITY_REQUIRED")
            if self.budget.effective_request_tokens > self.provider_capacity.context_tokens:
                raise ValueError("EFFECTIVE_WINDOW_EXCEEDS_PROVIDER_CAPACITY")
            if self.budget.max_output_tokens > self.provider_capacity.output_tokens:
                raise ValueError("MAX_OUTPUT_EXCEEDS_PROVIDER_CAPACITY")
        elif any(getattr(self.budget, key) is None for key in CUMULATIVE_BUDGET_FIELDS):
            raise ValueError("PRODUCTION_CUMULATIVE_CAPS_REQUIRED")

    @property
    def development(self):
        return self.name == "development"

    @classmethod
    def for_development(cls, adapter, model, **overrides):
        capacity = ProviderCapacity.for_route(adapter, model)
        # Old cumulative settings now supply alerts. They are never passed to a
        # gate, including when read from an existing --budget-config.
        warnings = {
            key: overrides.pop(key, getattr(DEFAULT_EPISODE_BUDGET, key))
            for key in CUMULATIVE_BUDGET_FIELDS
        }
        for key, value in warnings.items():
            if value is not None and (type(value) is not int or value < 1):
                raise ValueError(f"INVALID_USAGE_WARNING_THRESHOLD:{key}")
        timeout = overrides.pop("timeout_seconds", 1_800.0)
        attempts = overrides.pop("http_max_attempts", 4)
        steps = overrides.pop("max_steps_per_turn", None)
        requested_temperature = overrides.pop("temperature", None)
        legacy_discovery_temperature = overrides.pop("discovery_temperature", None)
        if any(value is not None and value != capacity.temperature for value in (
            requested_temperature, legacy_discovery_temperature,
        )):
            raise ValueError("EPISODE_HARNESS_TEMPERATURE_MISMATCH_FOR_VERIFIED_MODEL")
        effective = overrides.pop("effective_request_tokens", capacity.context_tokens)
        output = overrides.pop("max_output_tokens", capacity.output_tokens)
        budget = EpisodeBudget(
            **dict.fromkeys(CUMULATIVE_BUDGET_FIELDS),
            effective_request_tokens=effective, max_output_tokens=output,
            development=True, **overrides,
        )
        active_adapter = getattr(adapter, "adapter", adapter)
        mode = "stream" if getattr(active_adapter, "streaming", False) else "nonstream"
        return cls("development", budget, timeout, attempts, steps, capacity, warnings, mode)

    @classmethod
    def for_production(cls, budget=DEFAULT_EPISODE_BUDGET, *, http_max_attempts=1,
                       adapter=None, model=None):
        if (adapter is None) != (model is None):
            raise ValueError("PROVIDER_ROUTE_REQUIRES_ADAPTER_AND_MODEL")
        capacity = ProviderCapacity.for_route(adapter, model) if adapter is not None else None
        return cls("production", budget, 240.0, http_max_attempts, 12, capacity)

    @property
    def request_input_tokens(self):
        if self.development:
            # The exact assembled request determines the output reservation.
            # Keep one token for the smallest legal completion.
            return self.budget.effective_request_tokens - self.budget.headroom_tokens - 1
        return self.budget.request_input_tokens

    def output_tokens_for(self, estimated_input_tokens):
        if self.development:
            return min(self.budget.max_output_tokens, self.request_input_tokens + 1 - estimated_input_tokens)
        return self.budget.max_output_tokens

    @property
    def temperature(self):
        if self.provider_capacity is None:
            raise ValueError("PROVIDER_ROUTE_REQUIRED_FOR_TEMPERATURE")
        return self.provider_capacity.temperature

    def validate_gateway(self, gateway, model):
        self.budget.validate_provider(gateway.provider_profile, model)
        if self.http_max_attempts != gateway.max_attempts:
            raise ValueError("EPISODE_GATEWAY_RETRY_CONFIG_MISMATCH")
        if self.provider_capacity is None:
            raise ValueError("PROVIDER_ROUTE_REQUIRED_FOR_TEMPERATURE")
        expected = (self.provider_capacity.endpoint, self.provider_capacity.thinking, self.provider_capacity.model)
        if (*_route(gateway.adapter), model) != expected:
            raise ValueError("PROVIDER_CONTEXT_CAPACITY_PROFILE_MISMATCH")

    def run_config(self, *, task_input_token_limit=None, wait_for_provider_after_send=False):
        return {
            "execution_profile": self.name,
            "budget": asdict(self.budget),
            "task_input_token_limit": (self.request_input_tokens if task_input_token_limit is None
                                       else task_input_token_limit),
            "request_input_token_limit": self.request_input_tokens,
            "request_output_policy": ("REMAINING_CONTEXT_UP_TO_CONFIGURED_MAX" if self.development
                                      else "FIXED_OUTPUT_RESERVATION"),
            **({"temperature": self.temperature} if self.provider_capacity else {}),
            "provider_capacity": asdict(self.provider_capacity) if self.provider_capacity else None,
            "timeout_seconds": self.timeout_seconds,
            **({"transport_mode": self.transport_mode} if self.transport_mode is not None else {}),
            "timeout_policy": ("CONNECT_ONLY_NO_LOCAL_READ_OR_ATTEMPT_DEADLINE"
                               if wait_for_provider_after_send else
                               "SDK_AND_ATTEMPT_WALL_TIME" if self.development else "SDK"),
            "wait_for_provider_after_send": wait_for_provider_after_send,
            "http_max_attempts": self.http_max_attempts,
            "max_steps_per_turn": self.max_steps_per_turn,
            "max_turns_per_agent": self.max_turns_per_agent,
            "max_tool_calls_per_step": self.max_tool_calls_per_step,
            "agent_compaction": False,
            "inline_tool_spill": False,
            "usage_warning_thresholds": dict(self.usage_warning_thresholds),
        }


def add_development_options(parser):
    parser.add_argument("--model", help="Verified model alias on the configured Boyu endpoint")
    parser.add_argument("--context-window", type=int, help="Override the verified context window for this experiment")
    parser.add_argument("--max-output-tokens", type=int, help="Override the verified output limit for this experiment")
    parser.add_argument("--timeout-seconds", type=float, help="HTTP attempt deadline in seconds (default: 1800)")
    parser.add_argument("--http-max-attempts", type=int, help="Maximum HTTP attempts per request (default: 4)")
    parser.add_argument("--max-steps-per-turn", type=int, help="Optional Agent step cap for this experiment")
    parser.add_argument("--warn-case-requests", "--max-requests", dest="case_request_cap", type=int,
                        help="Report when this case reaches this many HTTP attempts")
    parser.add_argument("--warn-case-tokens", "--max-total-tokens", dest="case_token_cap", type=int,
                        help="Report when this case reaches this many provider-reported tokens")
    parser.add_argument("--budget-config", type=Path,
                        help="JSON execution overrides, including transport_mode (stream or nonstream)")


def development_overrides(args):
    values = json.loads(args.budget_config.read_text(encoding="utf-8")) if args.budget_config else {}
    values.update({
        field: value for field, value in (
            ("effective_request_tokens", args.context_window),
            ("max_output_tokens", args.max_output_tokens),
            ("timeout_seconds", args.timeout_seconds),
            ("http_max_attempts", args.http_max_attempts),
            ("max_steps_per_turn", args.max_steps_per_turn),
            ("case_request_cap", args.case_request_cap),
            ("case_token_cap", args.case_token_cap),
        ) if value is not None
    })
    return values


def development_transport_options(overrides):
    mode = overrides.pop("transport_mode", DEFAULT_DEVELOPMENT_TRANSPORT_MODE)
    if mode not in ("stream", "nonstream"):
        raise ValueError("INVALID_DEVELOPMENT_TRANSPORT_MODE")
    return {"streaming": mode == "stream", "stream_idle_timeout_seconds": None}
