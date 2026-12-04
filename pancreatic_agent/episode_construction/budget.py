"""Budget settings for Episode Construction's existing Harness and Gateway."""
from dataclasses import dataclass, fields


BASELINE_REQUEST_TOKENS = 131_072
LEGACY_STAGE_INPUT_TOKENS = 100_000
ORIGINAL_CASE_TOKEN_CAP = 500_000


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
    case_request_cap: int = 40
    case_token_cap: int = ORIGINAL_CASE_TOKEN_CAP
    global_request_cap: int = 120
    global_token_cap: int = 1_500_000

    def __post_init__(self):
        for field in fields(self):
            if field.name.startswith("provider_"):
                continue
            value = getattr(self, field.name)
            if type(value) is not int or value < 1:
                raise ValueError(f"EPISODE_BUDGET_REQUIRES_POSITIVE_INTEGER:{field.name}")
        if self.request_input_tokens <= 0:
            raise ValueError("EPISODE_BUDGET_REQUIRES_POSITIVE_INPUT_WINDOW")
        if self.case_token_cap > ORIGINAL_CASE_TOKEN_CAP:
            # Prior unknown usage is reserved at this ceiling across revisions.
            raise ValueError("CASE_TOKEN_CAP_EXCEEDS_SHARED_LEDGER_CEILING")
        provider_limit = self.provider_max_context_tokens
        if provider_limit is None:
            if self.effective_request_tokens > BASELINE_REQUEST_TOKENS or self.provider_profile or self.provider_model:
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
