"""Short offline checks of the single-case development entry point."""

import hashlib
import json
from pathlib import Path
import shutil
from types import SimpleNamespace

import pytest

from pancreatic_agent.episode_construction import live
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


@pytest.fixture
def development_cli(tmp_path, monkeypatch):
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
        thinking=None, model="synthetic-model",
    )
    monkeypatch.setattr(cli, "load_boyu_settings", lambda **kwargs: settings)
    output = tmp_path / "experiments"
    output.mkdir()

    def run(observations, *args, expected_status=0):
        adapter = StaticProviderAdapter(observations)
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

    failed, adapter = run([TimeoutError("synthetic timeout")], expected_status=2)
    call = json.loads((failed / "calls.jsonl").read_text())
    assert call["status"] == "EXTERNAL_OUTCOME_UNKNOWN"
    assert call["usage"]["total_tokens"] is None
    assert len(adapter.calls) == 1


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
        "source_scope_sha256": "sources",
        "task_input_token_limit": 119072,
        "budget": {"max_output_tokens": 10000, "effective_request_tokens": 131072},
        "request_contract_sources": {"live.py": "old-code"},
        "skills": {"discovery": "old-skill"},
    }
    current = json.loads(json.dumps(previous))
    current["request_contract_sources"]["live.py"] = "new-code"
    assert live._development_reuse_config_compatible(previous, current)

    current["budget"]["max_output_tokens"] = 20000
    assert not live._development_reuse_config_compatible(previous, current)
    current["task_input_token_limit"] = 109072
    assert live._development_reuse_config_compatible(previous, current)
    current["budget"]["max_output_tokens"] = 9000
    assert not live._development_reuse_config_compatible(previous, current)

    current["budget"]["max_output_tokens"] = 20000
    current["model"] = "different-model"
    assert not live._development_reuse_config_compatible(previous, current)


def test_development_request_limit_bounds_gateway_retries(development_cli):
    run, _, _ = development_cli
    retryable = ProviderObservation(status="PROVIDER_ERROR", error_code="SYNTHETIC_RATE_LIMIT", retryable=True)
    for configured_limit in (1, 2):
        out, adapter = run([retryable, observation([DISCOVERY])], "--stop-after", "discovery",
                           "--max-requests", str(configured_limit),
                           expected_status=2 if configured_limit == 1 else 0)
        call = json.loads((out / "calls.jsonl").read_text())
        assert len(adapter.calls) == len(call["attempts"]) == configured_limit
