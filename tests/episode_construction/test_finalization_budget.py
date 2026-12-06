"""EP12-BUDGET-001: full request sizing is independent of the patient ledger."""
from dataclasses import replace
import json

import pytest

from pancreatic_agent.episode_construction import live
from scripts.cohort_construction.p2_checkpoint_harness.tools import ToolError

from test_live_controls import live_case, observation, stack


def test_budget_window_requires_verified_route_and_model():
    from pancreatic_agent.episode_construction.budget import EpisodeBudget

    with pytest.raises(ValueError, match="PROVIDER_CONTEXT_CAPACITY_REQUIRED"):
        EpisodeBudget(effective_request_tokens=240_000)
    with pytest.raises(ValueError, match="EFFECTIVE_WINDOW_EXCEEDS_PROVIDER_CAPACITY"):
        EpisodeBudget(
            provider_max_context_tokens=200_000, provider_profile="proxy", provider_model="test",
            effective_request_tokens=240_000,
        )
    budget = EpisodeBudget(
        provider_max_context_tokens=1_000_000, provider_profile="proxy", provider_model="test",
        effective_request_tokens=240_000,
    )
    for profile, model in [("different-proxy", "test"), ("proxy", "different-model")]:
        with pytest.raises(ValueError, match="PROVIDER_CONTEXT_CAPACITY_PROFILE_MISMATCH"):
            budget.validate_provider(profile, model)
    assert budget.request_input_tokens == 228_000
    assert budget.case_token_cap == 500_000
    assert budget.case_request_cap == 40


def test_budget_checks_complete_message_surface_and_keeps_case_budgets(tmp_path):
    from pancreatic_agent.episode_construction.budget import DEFAULT_EPISODE_BUDGET

    repository, gateway, baseline, context, scope, _ = stack(tmp_path, [observation()])
    try:
        messages = [{"role": "system", "content": "Synthetic system and Skill"},
                    {"role": "user", "content": "原" * 135_000}]
        with pytest.raises(live.PilotBudgetStop, match="FULL_REQUEST_CONTEXT_CAP"):
            baseline.complete(messages)
        limits = replace(
            DEFAULT_EPISODE_BUDGET, provider_max_context_tokens=1_000_000,
            provider_profile=gateway.provider_profile, provider_model="test",
            effective_request_tokens=240_000, case_request_cap=1,
        )
        transport = live.GatewayTransport(
            gateway, context, scope, "cfg", "test", tmp_path / "expanded", limits=limits,
        )
        transport.stage, transport.unit = "discovery", "1"
        tools = [{"name": "read_source", "description": "工" * 95_000}]
        with pytest.raises(live.PilotBudgetStop, match="FULL_REQUEST_CONTEXT_CAP"):
            transport.complete(messages, tools=tools)
        assert live.usage_totals(repository)["supplier_requests"] == 0
        transport.complete(messages, tools=[{"name": "read_source", "description": "Read synthetic text"}])
        assert live.usage_totals(repository)["supplier_requests"] == 1
        receipt = next(
            row for file in (tmp_path / "expanded").glob("*.request.json")
            if "Read synthetic text" in (row := json.loads(file.read_text()))["request"]["messages"][0]["content"]
        )
        assert receipt["request"]["max_output_tokens"] == limits.max_output_tokens
        with pytest.raises(live.PilotBudgetStop, match="SUPPLIER_REQUEST_CAP"):
            transport.complete([{"role": "user", "content": "Different synthetic request"}])
    finally:
        repository.close()


def test_live_discovery_uses_configured_window_for_preflight_and_dispatch(tmp_path, monkeypatch):
    from pancreatic_agent.episode_construction.budget import DEFAULT_EPISODE_BUDGET

    text = "Synthetic discovery budget probe."
    limits = DEFAULT_EPISODE_BUDGET
    # Exercise both guards without saving a large synthetic Session. The full
    # Gateway test above uses the real estimator and a genuinely long request.
    monkeypatch.setattr(live.TokenMeter, "measure_text", lambda _meter, value: 135_000 if text in value else 0)
    monkeypatch.setattr(live.TokenMeter, "measure", lambda _meter, messages: 135_000)
    baseline = live_case(
        tmp_path, [observation()], protocol="1.2", data_origin="SYNTHETIC", budget=limits,
        source_text=text,
    )
    try:
        payload = {"batch_number": 1, "total_batches": 1, "sources": next(baseline.source_tools.batches())}
        assert payload["sources"][0]["text"] == text
        with pytest.raises(live.PilotBudgetStop, match="STAGE_CONTEXT_CAP"):
            baseline.task("discovery", "001", payload)
        assert live.usage_totals(baseline.repository)["supplier_requests"] == 0
    finally:
        baseline.harness.close()

    expanded = live_case(
        tmp_path, [], protocol="1.2", data_origin="SYNTHETIC", resume=True,
        repository=baseline.repository, gateway=baseline.gateway, source_text=text,
        budget=replace(
            limits, effective_request_tokens=240_000, provider_max_context_tokens=1_000_000,
            provider_profile=baseline.gateway.provider_profile, provider_model="test",
        ),
    )
    try:
        assert expanded.task("discovery", "001", payload) == []
        assert live.usage_totals(expanded.repository)["supplier_requests"] == 1
        sent = expanded.gateway.adapter.calls[0]
        assert any(text in message.content for message in sent.messages if message.content)
        assert expanded.transport.limits.effective_request_tokens == 240_000
    finally:
        expanded.harness.close()
        expanded.repository.close()


def test_configured_source_sizes_use_characters_and_preserve_exact_pages():
    from pancreatic_agent.episode_construction.budget import EpisodeBudget
    from pancreatic_agent.episode_construction.binding import SourceBinding
    from pancreatic_agent.episode_construction.runtime import SourceRecord

    source = SourceRecord(
        patient_id="fixture", source_id="s", source_version="1", text="原文abcXYZ",
        authorized=True, authorization_basis="SYNTHETIC",
    )
    limits = EpisodeBudget(source_page_characters=4, source_read_characters=3)
    tools = live.SourceTools(SourceBinding("fixture", [source]), limits=limits)
    pages = [page for batch in tools.batches() for page in batch]
    assert [(p["source_handle"], p["start"], p["end"]) for p in pages] == [
        ("S0001", 0, 4), ("S0001", 4, 8),
    ]
    assert "".join(p["text"] for p in pages) == source.text
    assert tools.read("S0001")["text"] == source.text[:3]
    with pytest.raises(ToolError, match="INVALID_SOURCE_PAGE"):
        tools.read("S0001", length=4)


@pytest.mark.parametrize("field,limit,reason", [
    ("case_request_cap", 1, "SUPPLIER_REQUEST_CAP"),
    ("global_request_cap", 1, "SUPPLIER_REQUEST_CAP"),
    ("case_token_cap", 10_050, "TOKEN_RESERVATION_CAP"),
    ("global_token_cap", 10_050, "TOKEN_RESERVATION_CAP"),
])
def test_ep12_profile_004_production_caps_still_gate_dispatch(tmp_path, field, limit, reason):
    repository, gateway, _, context, scope, adapter = stack(tmp_path, [observation(), observation()])
    try:
        budget = replace(live.DEFAULT_EPISODE_BUDGET, **{field: limit})
        transport = live.GatewayTransport(
            gateway, context, scope, "cfg", "test", tmp_path / "production", limits=budget,
        )
        transport.stage, transport.unit = "discovery", "1"
        transport.complete([{"role": "user", "content": "same width 1"}])
        with pytest.raises(live.PilotBudgetStop, match=reason):
            transport.complete([{"role": "user", "content": "same width 2"}])
        assert len(adapter.calls) == 1
        profile = transport.execution.run_config()
        assert profile["execution_profile"] == "production"
        assert profile["budget"][field] == limit
        assert profile["timeout_seconds"] == adapter.calls[0].timeout_seconds == 240
        assert profile["max_steps_per_turn"] == 12
    finally:
        repository.close()
