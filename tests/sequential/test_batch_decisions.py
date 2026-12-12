from types import SimpleNamespace
import json

import pytest

from pancreatic_agent.episode_construction import budget
from pancreatic_agent.episode_construction.runtime import digest
from pancreatic_agent.sequential.contracts import seal
from pancreatic_agent.sequential.model_gateway import OpenAISDKAdapter
from scripts.cohort_construction.p2_checkpoint_harness import run_batch_construction_repair as construction_repair
from scripts.cohort_construction.p2_checkpoint_harness import run_batch_decisions as batch
from scripts.cohort_construction.p2_checkpoint_harness import run_batch_environment_review as environment
from scripts.cohort_construction.p2_checkpoint_harness import run_batch_packet_review as packet_review
from scripts.cohort_construction.p2_checkpoint_harness import run_batch_sequential as sequential
from scripts.cohort_construction.p2_checkpoint_harness import summarize_batch_validation as summary
from tests.sequential.synthetic import checkpoint
from tests.sequential.test_memory_decision import release_at


def _synthetic_provider(tmp_path, monkeypatch, model):
    endpoint = "https://provider.example.test/v1"
    capabilities = tmp_path / "synthetic-provider-capabilities.json"
    capabilities.write_text(json.dumps([{
        "endpoint": endpoint, "model": model, "thinking": "disabled",
        "context_tokens": 1_000_000, "output_tokens": 393_216, "temperature": 0.7,
        "evidence": "SYNTHETIC_CONTROL_ONLY",
    }]))
    monkeypatch.setattr(budget, "PROVIDER_CAPABILITIES_PATH", capabilities)
    return SimpleNamespace(api_key="fixture", thinking="disabled", chat_completions_url=endpoint + "/chat/completions")


def test_batch_b_001_restores_disk_release_before_natural_and_probe_dispatch(tmp_path, monkeypatch):
    model = batch.DECISION_MODELS[0]
    calls = []
    raw = "  自然回答。\n"

    async def create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(id=f"fixture-{len(calls)}", model=model, usage=None,
            choices=[SimpleNamespace(message=SimpleNamespace(content=raw, refusal=None), finish_reason="stop")])

    async def close():
        pass

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)), close=close)
    monkeypatch.setattr(batch, "OpenAISDKAdapter", lambda **kwargs: OpenAISDKAdapter(**kwargs, client=client))
    provider = _synthetic_provider(tmp_path, monkeypatch, model)
    cp = checkpoint()
    release, _ = release_at(cp)
    packet = {"管理问题": batch.QUESTION, "资料": [{"病历原文": ["合成资料。"]}]}
    packet_ref = batch.json_ref("TEST-PACKET", packet)
    release = seal(release.model_copy(update={"packet_ref": packet_ref, "clinical_content_sha256": packet_ref.sha256}))
    common = {"episode_id": cp.episode_id, "packet": packet, "release": release.model_dump(mode="json")}
    path = tmp_path / "common.json"
    batch.save_json(path, common, immutable=True)
    reloaded = batch.read(path)
    plan = {"provider_echoes": {model: [model]}}

    assert batch.execute_decision(tmp_path, reloaded, provider, model, "b1", plan) == "SUCCESS"
    assert batch.execute_decision(tmp_path, reloaded, provider, model, "b2", plan) == "SUCCESS"
    observation = batch.read(tmp_path / model / "b1" / "result.json")
    assert observation["call"]["raw_content"] == raw
    assert len(calls) == 2
    assert len(calls[0]["messages"]) == 2 and "response_format" not in calls[0]
    assert raw.strip() in calls[1]["messages"][-1]["content"]
    assert batch.execute_decision(tmp_path, reloaded, provider, model, "b1", plan) == "SUCCESS"
    assert len(calls) == 2

    rerun = tmp_path / "probe-capacity-condition"
    assert batch.execute_decision(rerun, reloaded, provider, model, "b2", plan,
                                  probe_baseline=tmp_path, max_output_tokens=65536) == "SUCCESS"
    assert calls[2]["max_tokens"] == 65536
    assert calls[2]["messages"] == calls[1]["messages"]
    assert not (rerun / model / "b1").exists()

    changed = {**reloaded, "packet": {"管理问题": "修改后的输入。"}}
    with pytest.raises(ValueError, match="COMMON_DECISION_PACKET_CHANGED"):
        batch.execute_decision(tmp_path / "changed", changed, provider, model, "b1", plan)
    assert len(calls) == 3


    # A later finding blocks the matched successful cache and a new probe.
    packet_sha = release.packet_ref.sha256
    hold = tmp_path / "audit" / "packet-holds" / f"{packet_sha}.json"
    batch.save_json(hold, {"status": "HELD_POSTRELEASE_REVIEW", "patient": release.patient_id,
                          "packet_sha256": packet_sha}, immutable=True)
    assert batch.execute_decision(tmp_path, reloaded, provider, model, "b1", plan,
                                  matrix=tmp_path) == "HELD_POSTRELEASE_REVIEW"
    assert batch.execute_decision(tmp_path / "held-probe", reloaded, provider, model, "b2", plan,
                                  probe_baseline=tmp_path, matrix=tmp_path) == "HELD_POSTRELEASE_REVIEW"
    assert not (tmp_path / "held-probe").exists()
    assert len(calls) == 3
    assert batch.read(path) == reloaded


def test_packet_review_binds_findings_to_an_offered_passage():
    finding = {"passage": "P1", "kind": "TARGET_ACTION", "reason": "合成证据记载实际切除。"}
    assert packet_review.validate_vote({"findings": [finding]}, {"P1": {}})["findings"] == [finding]
    assert packet_review.validate_vote({"findings": []}, {}) == {"findings": []}
    with pytest.raises(ValueError, match="PACKET_REVIEW_PASSAGE_OR_VOTE_INVALID"):
        packet_review.validate_vote({"findings": [finding]}, {"P2": {}})


@pytest.mark.parametrize("offered_citation", [True, False])
def test_batch_a_001_repairs_only_failed_construction_review_items(tmp_path, monkeypatch, offered_citation):
    matrix = tmp_path / "private" / "matrix"
    archive_path = matrix / "fixture-archive"
    source = matrix / "construction-cross-review" / "fixture-patient" / "review.json"
    target = matrix / "construction-cross-repair" / source.parent.name
    nodes = {
        "P1": {"流程": "R1", "原文锚点": {"P1E1": "合成甲"}},
        "P2": {"流程": "R1", "原文锚点": {"P2E1": "合成乙"}},
        "P3": {"流程": "R2", "原文锚点": {}},
        "P4": {"流程": "R2", "原文锚点": {"P4E1": "合成丙"}},
    }
    bindings = {key: {"archive": str(archive_path)} for key in nodes}
    preserved_finding = {"kind": "BOUNDARY", "members": ["P4"], "reason": "合成时点依据", "anchors": ["P4E1"]}
    invalid_group = {"relation": "SAME_POINT", "members": ["P1", "P2", "P3"], "reason": "待复核"}
    invalid_finding = {"kind": "DUPLICATION", "members": ["P1", "P2"], "reason": "待核实", "anchors": []}
    vote = {"matches": [invalid_group], "unresolved": [], "unmatched": ["P4"],
            "findings": [invalid_finding, preserved_finding]}
    parent = {"bindings": bindings, "vote": vote, "input_sha256": digest({"候选": nodes}),
              "status": "HELD_REVIEW_CITATIONS_OR_COVERAGE"}
    batch.save_json(source, parent)
    plan = {"parents": {source.parent.name: {"sha256": construction_repair.file_hash(source)}}}
    archive = SimpleNamespace(checkpoints={"CP01": object()})
    monkeypatch.setattr(construction_repair, "git", lambda *args: str(tmp_path))
    monkeypatch.setattr(construction_repair, "Archive", lambda path: archive)
    monkeypatch.setattr(construction_repair, "review_input", lambda archives: (nodes, bindings))

    def review(*args, **kwargs):
        payload = args[-1]
        assert set(payload["待复核候选"]) == {"P1", "P2", "P3"}
        assert set(payload["待绑定发现"]) == {"1"}
        assert "P4" not in json.dumps(payload)
        patch = {"grouping": {"matches": [{**invalid_group, "relation": "POSSIBLE_SPLIT_MERGE"}],
                              "unresolved": [], "unmatched": []},
                 "citations": {"1": ["P1E1"] if offered_citation else ["P4E1"]}}
        return json.dumps(patch), {"invocation_id": "fixture", "request_sha256": "fixture"}

    monkeypatch.setattr(construction_repair, "audit_call", review)
    status = construction_repair.repair_review(matrix, target, source, plan, object())
    result = batch.read(target / "review.json")
    assert batch.read(source) == parent
    assert status == ("MODEL_REVIEWED" if offered_citation else "HELD_REPAIR")
    if offered_citation:
        assert result["vote"]["unmatched"] == ["P4"]
        assert result["vote"]["findings"][1] == preserved_finding
        assert result["vote"]["findings"][0]["anchors"] == ["P1E1"]
    else:
        assert "vote" not in result


def test_batch_b_003_snapshot_retains_dispatches_but_breaks_contaminated_c1_chain(tmp_path, monkeypatch):
    model = batch.DECISION_MODELS[0]

    async def create(**kwargs):
        return SimpleNamespace(id="synthetic-response", model=model, usage=None,
            choices=[SimpleNamespace(message=SimpleNamespace(content="合成答复。", refusal=None), finish_reason="stop")])

    async def close():
        pass

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)), close=close)
    monkeypatch.setattr(batch, "OpenAISDKAdapter", lambda **kwargs: OpenAISDKAdapter(**kwargs, client=client))
    provider = _synthetic_provider(tmp_path, monkeypatch, model)
    cp = checkpoint()
    release, _ = release_at(cp)
    case = release.patient_id
    b = tmp_path / "b-prospective-decisions-fixture"
    c = tmp_path / "c-prospective-fixture"
    labels = ["CP01", "CP02", "CP03"]
    target = c / case / ("trajectory-" + "-".join(labels))
    plan = {"models": [model], "provider_echoes": {model: [model]}}
    batch.save_json(b / "plan.json", plan)
    batch.save_json(c / "plan.json", {"c0_condition": str(b)})
    batch.save_json(c / case / "eligibility.json", {"review_status": "REVIEWED", "eligible_b_packets": labels,
        "groups": [{"labels": labels, "status": "DEVELOPMENT_NAVIGATION"}], "unlinked": []})
    batch.save_json(target / "episode_receipt.json", {"status": "COMPLETED"})
    for label in labels:
        packet = {"资料": [label]}
        packet_ref = batch.json_ref("TEST-" + label, packet)
        sealed = seal(release.model_copy(update={"packet_ref": packet_ref, "clinical_content_sha256": packet_ref.sha256}))
        common = {"episode_id": cp.episode_id, "packet": packet, "release": sealed.model_dump(mode="json"),
                  "visibility_run": "fixture-run", "projection_sha256": "fixture-projection"}
        b1 = b / case / label
        batch.save_json(b1 / "common.json", common, immutable=True)
        assert batch.execute_decision(b1, common, provider, model, "b1", plan) == "SUCCESS"
        batch.save_json(target / label / "observed.json", {"c0_packet_sha256": packet_ref.sha256,
            "memory": {"evidence": [], "beliefs": [], "uncertainties": [], "update_log": []},
            "operation_execution": {}, "decision": {"mode": "HOLD_FOR_EVIDENCE", "actions": []}})
        if label == "CP02":
            hold = tmp_path / "audit" / "packet-holds" / f"{packet_ref.sha256}.json"
            batch.save_json(hold, {"status": "HELD_POSTRELEASE_REVIEW", "patient": case, "packet_sha256": packet_ref.sha256,
                                   "issue_id": "BATCH-B-003", "finding": "fixture"}, immutable=True)

    _, holds = summary.packet_inventory(tmp_path)
    b1 = summary.decisions(tmp_path, holds)
    assert [row["status"] for row in b1] == ["SUCCESS"] * 3
    assert [row["postrelease_status"] for row in b1] == ["SUCCESS", "HELD_POSTRELEASE_REVIEW", "SUCCESS"]
    row, = summary.c_rows(tmp_path, holds)
    trajectory, = row["trajectories"]
    assert row["postrelease_b_packets"] == ["CP01", "CP03"]
    assert trajectory["execution"] == "COMPLETED"
    assert trajectory["postrelease_execution"] == "HELD_AFTER_PACKET_REVIEW"
    assert trajectory["retained_prefix_steps"] == 1
    assert [step["held_at_or_earlier"] for step in trajectory["steps"]] == [None, "CP02", "CP02"]


def test_batch_c_002_combines_disjoint_c0_conditions_for_exactly_one_visibility_run(tmp_path, monkeypatch):
    matrix = tmp_path
    batch.save_json(matrix / "manifest.json", {"cohort": "same"})
    matrix_sha = sequential.file_hash(matrix / "manifest.json")
    source = {"path": "visibility-original", "manifest_sha256": "original"}
    pairs = [(matrix / f"audit-{i}", matrix / f"decisions-{i}") for i in range(2)]
    for i, (audit, decisions) in enumerate(pairs, 1):
        audit_plan = {"cohort_manifest_sha256": matrix_sha, "visibility_runs": {"case": source}}
        batch.save_json(audit / "plan.json", audit_plan)
        batch.save_json(decisions / "plan.json", {"audit_plan_sha256": batch.digest(audit_plan)})
        cp = f"CP0{i}"
        batch.save_json(audit / "case" / cp / "review.json", {"status": "PROVISIONAL_ELIGIBLE"})
        batch.save_json(decisions / "case" / cp / "common.json", {})
        batch.save_json(decisions / "case" / cp / sequential.ANCHOR / "b1" / "result.json", {"status": "SUCCESS"})

    by_alias = sequential.collect_sealed_conditions(matrix, pairs, matrix / "sequential")
    monkeypatch.setattr(sequential, "frozen_material", lambda *args: {"label": args[4]})
    monkeypatch.setattr(sequential, "verified_response", lambda *args: ("response", "hash"))
    args = (SimpleNamespace(alias="case"), source["path"], ["CP01", "CP02"], by_alias["case"])
    assert list(sequential.sealed_packets(*args)) == ["CP01", "CP02"]
    monkeypatch.setattr(sequential, "packet_hold", lambda matrix, common: common["label"] == "CP02")
    assert list(sequential.sealed_packets(*args, matrix=matrix)) == ["CP01"]
    with pytest.raises(ValueError, match="MULTIPLE_C0_BASELINES_FOR_SAME_CHECKPOINT"):
        sequential.sealed_packets(*args[:-1], by_alias["case"] * 2)

    audit, decisions = pairs[1]
    audit_plan = {"cohort_manifest_sha256": matrix_sha,
                  "visibility_runs": {"case": {**source, "manifest_sha256": "different"}}}
    batch.save_json(audit / "plan.json", audit_plan)
    batch.save_json(decisions / "plan.json", {"audit_plan_sha256": batch.digest(audit_plan)})
    with pytest.raises(ValueError, match="SEQUENTIAL_CONDITIONS_USE_DIFFERENT_VISIBILITY_RUNS"):
        sequential.collect_sealed_conditions(matrix, pairs, matrix / "sequential")


def test_batch_b_002_indexed_review_keeps_exact_source_and_holds_unlicensed_references():
    text = "可见第一行\r\n\r\n回顾性事实\n"
    split = text.index("回顾")
    sections = environment.source_view(SimpleNamespace(text=text), [(0, split)])
    payload = {"来源": [{"来源": ["S1"], "原文": sections}]}
    references = environment.index_review_passages(payload)
    assert references["S1:1"] == {"source": "S1", "quote": text[:split], "start": 0, "end": split}
    assert references["S1:2"] == {"source": "S1", "quote": text[split:], "start": split, "end": len(text)}
    assert payload["来源"][0]["原文"][0]["已投影"] == text[:split]
    assert payload["来源"][0]["原文"][1]["未投影"] == text[split:]

    vote = {
        "eligibility": "PROVISIONAL_ELIGIBLE", "summary": "材料齐备。",
        "checks": dict.fromkeys(environment.CHECKS, "PASS"),
        "issues": [{"dimension": "historical_management", "severity": "NON_BLOCKING",
                    "ref": "S1:1", "rationale": "需另核对此前计划。"}],
    }
    archive = SimpleNamespace(pool=SimpleNamespace(sources={"S1": SimpleNamespace(authorized=True, text=text)}))
    bound = environment.bind_review_passages(vote, references)
    assert environment.check_vote(bound, archive) == "PROVISIONAL_ELIGIBLE"
    assert vote["issues"][0]["ref"] == "S1:1"
    old = dict(bound, issues=[dict(bound["issues"][0], quote="模型转述")])
    held = {"status": environment.check_vote(old, archive), "vote": old}
    assert environment.technical_recheck_candidate(held)
    held["vote"] = {**old, "eligibility": "HOLD"}
    assert not environment.technical_recheck_candidate(held)

    vote["issues"][0]["ref"] = "S2:1"
    with pytest.raises(ValueError, match="INDEXED_REVIEW_REFERENCE_NOT_OFFERED"):
        environment.bind_review_passages(vote, references)
