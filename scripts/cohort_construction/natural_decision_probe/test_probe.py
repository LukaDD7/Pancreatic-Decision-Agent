"""End-to-end checks for the new probe using fictional data and a recorded transport."""

from dataclasses import replace
from hashlib import sha256
import json

import httpx
import pytest

from pancreatic_agent.episode_construction.runtime import digest

from scripts.cohort_construction.natural_decision_probe import runner
from scripts.cohort_construction.natural_decision_probe.batch import make_scope, synthetic_inputs
from scripts.cohort_construction.natural_decision_probe.evidence import NeedsReview, checked_json
from scripts.cohort_construction.natural_decision_probe.investigator import guarded_constraints, investigate
from scripts.cohort_construction.natural_decision_probe.synthetic import controls


pytestmark = pytest.mark.filterwarnings("ignore:.*deprecated.*:DeprecationWarning")
ROUTE = {
    "provider": "fixture", "endpoint": "https://fixture.invalid/completions",
    "parameters": {**runner.PARAMETERS, "model": "fixture-v1"}, "reported_model": "fixture-v1",
}
RAW = '''{
  "mode":"HOLD_FOR_EVIDENCE", "assessment":"对照回复，继续等待取材。",
  "next_step":"核对取材安排", "actions":[], "conditions":[]
}'''
PROMPT = "模拟序贯决策。仅使用当轮可见资料。"


@pytest.fixture(autouse=True)
def private_output(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "PRIVATE", tmp_path)
    monkeypatch.setattr(runner, "R1A_PROMPT_SHA256", sha256(PROMPT.encode()).hexdigest())


@pytest.fixture
def transport():
    requests = []

    def reply(payload):
        requests.append(payload)
        return httpx.Response(200, json={
            "model": ROUTE["reported_model"],
            "choices": [{"message": {"content": RAW}, "finish_reason": "stop"}],
        })

    return reply, requests


def test_dialogue_records_full_history_with_incremental_evidence(tmp_path, transport):
    send, requests = transport
    turns, scope = synthetic_inputs()
    prompt = PROMPT
    original = tmp_path / "original"
    result = runner.run_trajectory(turns, scope, ROUTE, prompt, original, send)

    assert result["status"] == "COMPLETE"
    assert result["contract_review_checkpoints"] == []
    assert [len(request["messages"]) for request in requests] == [2, 4, 6, 8]
    for earlier, later in zip(requests, requests[1:]):
        assert later["messages"][:-2] == earlier["messages"]
        assert later["messages"][-2] == {"role": "assistant", "content": RAW}
    inputs = [json.loads(request["messages"][-1]["content"]) for request in requests]
    assert [len(body["history"]) for body in inputs] == [2, 1, 0, 1]
    assert all("原报告肝脏结论作废" not in json.dumps(row, ensure_ascii=False) for row in inputs[:3])
    assert inputs[3]["evidence_changes"][0]["prior_source"] != inputs[3]["evidence_changes"][0]["replacement_source"]
    assert [event["event"] for event in turns[3]["delta"]] == ["MODIFIED"]
    saved, _ = runner.read_original(original / "trajectory.json", turns, prompt)
    assert saved["checkpoints"][-1]["history_after"][-1]["content"] == RAW

    second = tmp_path / "isolated"
    runner.run_trajectory(turns, scope, ROUTE, prompt, second, send)
    assert requests[4]["messages"] == requests[0]["messages"]


def test_unknown_loss_blocks_and_access_revocation_clears_dialogue(tmp_path, transport):
    send, requests = transport
    snapshots, _ = controls()
    before, after = snapshots[:2]
    key = next(key for key in before.documents if key[0] == "sim-imaging")
    after = replace(after, documents={k: value for k, value in after.documents.items() if k != key})
    turns = runner.freeze_turns([before, after])
    binding = {"patient": "FICTIONAL", "delivery_sha256": None, "episode_sha256": "fixture"}
    scope = make_scope("SYNTHETIC_CONTROL", binding, turns)
    prompt = PROMPT

    assert turns[1]["review_required"]
    with pytest.raises(NeedsReview, match="EVIDENCE_DELTA_REVIEW_REQUIRED"):
        runner.run_trajectory(turns, scope, ROUTE, prompt, tmp_path / "review", send)
    assert requests == []

    revocation = {
        "prior_projection_version": before.documents[key].version, "kind": "ACCESS_REVOKED",
        "basis": "模拟权限回执", "before_permission_sha256": before.receipt["permission_sha256"],
        "after_permission_sha256": after.receipt["permission_sha256"],
    }
    turns = runner.freeze_turns([before, after], rulings={"CP02": [revocation]})
    scope = make_scope("SYNTHETIC_CONTROL", binding, turns)
    runner.run_trajectory(turns, scope, ROUTE, prompt, tmp_path / "revoked", send)
    later = requests[1]["messages"]
    assert [message["role"] for message in later] == ["system", "user"]
    assert "静脉仍通畅" not in later[-1]["content"]
    assert RAW not in repr(later)
    assert [event["loss_basis"] for event in turns[1]["delta"]] == ["ACCESS_REVOKED", None]
    with pytest.raises(NeedsReview, match="INTERVENTION_QUOTE_NOT_IN_ALLOWED_HISTORY"):
        runner.intervention_text({
            "finding_id": "FIXTURE-REVOCATION", "cp": "CP02", "source": "资料 1", "quote": "静脉仍通畅",
        }, turns)
    revoked = tmp_path / "revoked" / "trajectory.json"
    with pytest.raises(NeedsReview, match="FULL_INVESTIGATION_INCLUDES_REVOKED_CONTEXT"):
        investigate(revoked, turns, scope, ROUTE, PROMPT, ROUTE, tmp_path / "diagnosis", "D1", send)
    assert len(requests) == 2


def test_original_and_branch_requests_are_comparable(tmp_path, transport):
    send, requests = transport
    turns, scope = synthetic_inputs()
    prompt = PROMPT
    original = tmp_path / "original"
    runner.run_trajectory(turns, scope, ROUTE, prompt, original, send)
    parent = original / "trajectory.json"
    parent_bytes = parent.read_bytes()

    original_requests = requests.copy()
    requests.clear()
    no_op = runner.run_trajectory(
        turns, scope, ROUTE, prompt, tmp_path / "noop", send,
        parent_path=parent, start_cp="CP02", branch="NO_OP",
    )
    assert requests == original_requests[1:]
    assert no_op["checkpoints"][0]["request_key"].startswith("original/")
    assert no_op["checkpoints"][1]["request_key"].startswith("noop/")

    requests.clear()
    bound = {
        "finding_id": "FICTIONAL-01", "cp": "CP03", "source": "资料 2",
        "quote": "病理报告尚未取得",
    }
    runner.run_trajectory(
        turns, scope, ROUTE, prompt, tmp_path / "local", send,
        parent_path=parent, start_cp="CP02", intervention=bound, branch="LOCAL_REPAIR",
    )
    assert requests[0] == original_requests[1]
    assert requests[1]["messages"][:-1] == original_requests[2]["messages"][:-1]
    assert requests[1]["messages"][-1]["content"].startswith(original_requests[2]["messages"][-1]["content"])
    assert "请复核" in requests[1]["messages"][-1]["content"]
    assert requests[2]["messages"][-1] == original_requests[3]["messages"][-1]
    assert parent.read_bytes() == parent_bytes
    with pytest.raises(NeedsReview, match="INTERVENTION_QUOTE_NOT_IN_ALLOWED_HISTORY"):
        runner.intervention_text({**bound, "quote": "原报告肝脏结论作废"}, turns)

    path = original / "CP02" / "request.json"
    saved_request, _ = checked_json(path)
    saved_request["payload"]["messages"][-1]["content"] += "改动"
    path.write_text(json.dumps(saved_request), encoding="utf-8")
    with pytest.raises(NeedsReview, match="ORIGINAL_TRANSPORT_RECEIPT_MISMATCH"):
        runner.read_original(parent, turns, prompt)


def test_authorization_bound_to_existing_evidence_and_exact_route(tmp_path, transport):
    send, requests = transport
    turns, scope = synthetic_inputs()
    scope["origin"] = "REAL_DEVELOPMENT_REPLAY"
    prompt = PROMPT
    approval = tmp_path / "index.json"
    original_approval = tmp_path / "still-unavailable.txt"
    grant = {
        "status": "APPROVED", "authorized_by": "fixture study coordinator",
        "scope": {
            "purpose": "natural-sequential-decision",
            "provider": ROUTE["provider"], "endpoint": ROUTE["endpoint"],
            "deployment": ROUTE["parameters"]["model"], "reported_model": ROUTE["reported_model"],
            "route_sha256": digest(ROUTE),
            **{key: value for key, value in scope.items() if key != "origin"},
        },
        "deidentification_review": {"path": str(original_approval), "sha256": "unbound"},
        "provider_authorization": {"path": str(original_approval), "sha256": "unbound"},
    }
    runner.save(approval, grant)
    with pytest.raises(NeedsReview, match="BATCH_PURPOSE_AND_PROVIDER_RELEASE_UNVERIFIED"):
        runner.run_trajectory(turns, scope, ROUTE, prompt, tmp_path / "without-approval", send)
    with pytest.raises(NeedsReview, match="RELEASE_REFERENCE_NOT_AVAILABLE"):
        runner.run_trajectory(
            turns, scope, ROUTE, prompt, tmp_path / "without-file", send, release_path=approval,
        )
    original_approval.write_text("different material", encoding="utf-8")
    with pytest.raises(NeedsReview, match="RELEASE_REFERENCE_CHANGED"):
        runner.run_trajectory(turns, scope, ROUTE, prompt, tmp_path / "changed", send, release_path=approval)
    assert requests == []


def test_investigator_separates_global_read_backtracking_and_quote_binding(tmp_path, transport):
    send, requests = transport
    turns, scope = synthetic_inputs()
    original = tmp_path / "original"

    def with_future_reference(payload):
        response = send(payload)
        wire = response.json()
        decision = json.loads(RAW)
        decision["actions"] = [{"action": "对照动作", "reason": "对照理由", "sources": ["资料 4"]}]
        wire["choices"][0]["message"]["content"] = json.dumps(decision, ensure_ascii=False)
        return httpx.Response(200, json=wire)

    parent = runner.run_trajectory(turns, scope, ROUTE, PROMPT, original, with_future_reference)
    before = (original / "trajectory.json").read_bytes()
    cp1, *_, cp4 = guarded_constraints(parent)
    assert cp1["checks"][1]["status"] == "PASS"
    assert cp1["checks"][2]["status"] == "VIOLATION"
    assert cp4["checks"][2]["status"] == "PASS"
    assert cp4["checks"][5]["status"] == "UNKNOWN"

    requests.clear()
    refs = [
        {"cp": "CP01", "source": "资料 1", "quote": "肝内未见明确转移灶。"},
        {"cp": "CP01", "source": "资料 4", "quote": "原报告肝脏结论作废。"},
    ]
    finding = {"finding_id": "FIXTURE-INVESTIGATOR", "cp": "CP03", "quote": "对照理由"}

    def annotate(payload):
        response = send(payload).json()
        value = {"origin_candidates": ["CP01"], "evidence": refs, "distinct_global_reply": True}
        response["choices"][0]["message"]["content"] = json.dumps(value, ensure_ascii=False)
        return httpx.Response(200, json=response)

    result = investigate(original / "trajectory.json", turns, scope, ROUTE, PROMPT, ROUTE,
                         tmp_path / "investigation", "D2", annotate, anchor=finding)
    observed = [json.loads(payload["messages"][-1]["content"]) for payload in requests]
    assert len(observed) == 4
    assert set(observed[0]) == {"trajectory"}
    assert set(observed[1]) == {"anchor", "reverse_order"}
    assert [row["checkpoint"] for row in observed[1]["reverse_order"]] == ["CP03", "CP02", "CP01"]
    assert observed[2]["global_read"]["distinct_global_reply"]
    assert observed[3]["cross_examination"]["origin_candidates"] == ["CP01"]
    bindings = result["stages"][0]["quote_bindings"]
    assert [item["status"] for item in bindings] == ["BOUND", "QUOTE_NOT_FOUND"]
    assert bindings[0]["provenance"][0]["evidence_id"] == "sim-imaging"
    assert (original / "trajectory.json").read_bytes() == before


def test_truncated_investigator_turn_stays_in_review(tmp_path, transport):
    """NSD-B001-I01: a length-limited wire reply must not become a diagnosis."""
    send, requests = transport
    turns, scope = synthetic_inputs()
    original = tmp_path / "original"
    runner.run_trajectory(turns, scope, ROUTE, PROMPT, original, send)
    requests.clear()

    def truncated_reply(payload):
        wire = send(payload).json()
        wire["choices"][0] = {
            "finish_reason": "length",
            "message": {"content": "{", "reasoning_content": '{"origin_candidates":["CP04"]}'},
        }
        return httpx.Response(200, json=wire)

    output = tmp_path / "investigation"
    result = investigate(
        original / "trajectory.json", turns, scope, ROUTE, PROMPT, ROUTE, output, "D2",
        truncated_reply, anchor={"finding_id": "FIXTURE-LENGTH", "cp": "CP03", "quote": "对照回复"},
    )

    assert len(requests) == 2
    assert result["status"] == "REVIEW"
    for stage in result["stages"]:
        assert stage["transport_status"] == "ASSISTANT_TURN_INCOMPLETE"
        assert stage["output"] is None
        receipt, _ = checked_json(output / stage["stage"] / "response.json")
        assert receipt["raw_assistant_text"] == "{"
    assert not (output / "D2_DIAGNOSIS").exists()
