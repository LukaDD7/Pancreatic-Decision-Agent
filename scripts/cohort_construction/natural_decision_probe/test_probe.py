"""End-to-end checks for the new probe using fictional data and a recorded transport."""

from dataclasses import replace
from hashlib import sha256
import json
from types import SimpleNamespace

import httpx
import pytest

from pancreatic_agent.episode_construction.runtime import SourceRecord, digest
from scripts.cohort_construction.p2_checkpoint_harness.stages.privacy import ADDRESS_REPLACEMENT

from scripts.cohort_construction.natural_decision_probe import runner
from scripts.cohort_construction.natural_decision_probe.batch import make_scope, synthetic_inputs
from scripts.cohort_construction.natural_decision_probe.evidence import (
    Document, NeedsReview, checked_json, narrower_projection_resets,
)
from scripts.cohort_construction.natural_decision_probe.investigator import guarded_constraints, investigate
from scripts.cohort_construction.natural_decision_probe.reissue import _apply_source_patch, _translate_document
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


def test_nsd_cont_001_narrowing_keeps_history_but_bound_revocation_requires_environment_repair(tmp_path, transport):
    send, requests = transport
    snapshots, _ = controls()
    before, after = snapshots[:2]
    key = next(key for key in before.documents if key[0] == "sim-imaging")
    after = replace(after, documents={k: value for k, value in after.documents.items() if k != key})
    turns = runner.freeze_turns([before, after])
    binding = {"patient": "FICTIONAL", "delivery_sha256": None, "episode_sha256": "fixture"}
    scope = make_scope("SYNTHETIC_CONTROL", binding, turns)
    prompt = PROMPT

    assert any(change["event"] == "PROJECTION_NARROWED" for change in turns[1]["delta"])
    assert runner.run_trajectory(turns, scope, ROUTE, prompt, tmp_path / "projection", send)["status"] == "COMPLETE"
    assert requests[1]["messages"][:2] == requests[0]["messages"]
    assert requests[1]["messages"][2] == {"role": "assistant", "content": RAW}

    entry = {"source_handle": "sim-imaging", "reason": "OTHER_REASON"}
    states = {after.cp: {
        "checkpoint_id": after.receipt["checkpoint_id"], "unresolved": [entry], "unavailable": [],
    }}
    assert narrower_projection_resets([before, after], states) == {}
    entry["reason"] = "NARRATIVE_CLOCK_LATE_OR_OVERLAPPING"
    assert narrower_projection_resets([before, after], {after.cp: {
        **states[after.cp], "unresolved": [{**entry, "source_handle": "sim-sampling"}],
    }}) == {}
    unbound = {after.cp: {**states[after.cp], "checkpoint_id": before.receipt["checkpoint_id"]}}
    with pytest.raises(NeedsReview, match="NARROWER_PROJECTION_STATE_NOT_BOUND"):
        narrower_projection_resets([before, after], unbound)
    rulings = narrower_projection_resets([before, after], states)
    assert rulings[after.cp][0]["prior_projection_version"] == before.documents[key].version
    assert rulings[after.cp][0]["before_permission_sha256"] == before.receipt["permission_sha256"]
    assert rulings[after.cp][0]["after_permission_sha256"] == after.receipt["permission_sha256"]
    with pytest.raises(NeedsReview, match="REPAIR_VISIBILITY_FROM: CP01"):
        runner.freeze_turns([before, after], rulings=rulings)
    turns = runner.freeze_turns([before, after], rulings=rulings, archived=True)
    scope = make_scope("SYNTHETIC_CONTROL", binding, turns)
    with pytest.raises(NeedsReview, match="DECISION_REQUIRES_CONTINUOUS_HISTORY: CP02"):
        runner.run_trajectory(turns, scope, ROUTE, prompt, tmp_path / "revoked", send)
    assert [event["loss_basis"] for event in turns[1]["delta"]] == ["ACCESS_REVOKED", None]
    with pytest.raises(NeedsReview, match="INTERVENTION_QUOTE_NOT_IN_ALLOWED_HISTORY"):
        runner.intervention_text({
            "finding_id": "FIXTURE-REVOCATION", "cp": "CP02", "source": "资料 1", "quote": "静脉仍通畅",
        }, turns)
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


def test_existing_development_delivery_covers_decision_replay_and_investigation(tmp_path, transport):
    send, requests = transport
    turns, scope = synthetic_inputs()
    scope.update(origin="REAL_DEVELOPMENT_REPLAY", delivery_sha256="a" * 64)
    for basis in (None, "LOCAL_PI_REVIEW_ONLY"):
        with pytest.raises(NeedsReview, match="VERIFIED_DEVELOPMENT_DELIVERY_REQUIRED"):
            runner.run_trajectory(turns, {**scope, "authorization_basis": basis}, ROUTE,
                                  PROMPT, tmp_path / "blocked", send)
    assert requests == []

    scope["authorization_basis"] = runner.DEVELOPMENT_SCOPE
    original_path = tmp_path / "original"
    original = runner.run_trajectory(turns, scope, ROUTE, PROMPT, original_path, send)
    replay = runner.run_trajectory(
        turns, scope, ROUTE, PROMPT, tmp_path / "replay", send,
        parent_path=original_path / "trajectory.json", start_cp="CP03", branch="NO_OP",
    )
    investigator_route = {**ROUTE, "parameters": {**ROUTE["parameters"], "max_tokens": 8192}}
    review = investigate(original_path / "trajectory.json", turns, scope, ROUTE, PROMPT,
                         investigator_route, tmp_path / "investigation", "D0", send)
    assert {original["status"], replay["status"], review["status"]} == {"COMPLETE"}
    for result, route, purpose in (
        (original, ROUTE, "natural-sequential-decision"),
        (replay, ROUTE, "controlled-rerun"),
        (review, investigator_route, "posthoc-investigation"),
    ):
        assert result["release_sha256"] == digest({"scope": scope, "route": route, "purpose": purpose})
    assert len(requests) == 7


def test_reissue_translates_only_previously_licensed_intervals():
    tail = "模拟残留地址"
    separator = "未许可字段。"
    first = f"{ADDRESS_REPLACEMENT}{tail}。"
    later = "路径有待复核。"
    original = first + separator + later
    corrected = original.replace(tail, "")
    source = SourceRecord(patient_id="fictional", source_id="doc", source_version="1", text=original,
                          text_sha256=sha256(original.encode()).hexdigest())
    new = {**source.model_dump(mode="json"), "source_version": "2", "text": corrected,
           "text_sha256": sha256(corrected.encode()).hexdigest()}
    start = len(ADDRESS_REPLACEMENT)
    end = start + len(tail)
    change = {"corrected_source": new, "old_source_version": "1", "old_text_sha256": source.text_sha256,
              "removed_spans": [{"start": start, "end": end, "removed_sha256": sha256(tail.encode()).hexdigest()}]}
    sources = {"S1": source}
    revised, deletions = _apply_source_patch(sources, {"changes": [change]})
    second_start = len(first + separator)
    document = Document("evidence", "projection-1", (("S1", "doc", "1"),), "门诊记录", None,
                        ((0, len(first), first), (second_start, len(original), later)),
                        fields=((0, len(first), "原文"), (second_start, len(original), "原文")))
    projected, removed = _translate_document(document, sources, revised, deletions)
    assert projected.passages == ((0, len(first) - len(tail), f"{ADDRESS_REPLACEMENT}。"),
                                  (second_start - len(tail), len(corrected), later))
    assert projected.sources == (("S1", "doc", "2"),)
    assert projected.version != document.version and removed == len(tail)
    assert all(tail not in text and separator not in text for _, _, text in projected.passages)

    change["removed_spans"][0]["end"] += 1
    with pytest.raises(NeedsReview, match="REDACTION_RANGE_NOT_BOUND"):
        _apply_source_patch(sources, {"changes": [change]})


def test_transport_retry_reuses_verified_prefix_and_preserves_failed_attempt(tmp_path, transport):
    send, requests = transport
    turns, scope = synthetic_inputs()

    def interrupted(payload):
        response = send(payload)
        if len(requests) == 2:
            raise httpx.RemoteProtocolError("fixture connection closed")
        return response

    initial = tmp_path / "initial"
    failed = runner.run_trajectory(turns, scope, ROUTE, PROMPT, initial, interrupted)
    failed_response = initial / "CP02/response.json"
    before = failed_response.read_bytes()
    assert failed["status"] == "INCOMPLETE"
    attempted_payload = requests[-1]

    requests.clear()
    resumed = tmp_path / "resumed"
    complete = runner.run_trajectory(turns, scope, ROUTE, PROMPT, resumed, send,
                                     resume_path=initial / "trajectory.json")
    assert complete["status"] == "COMPLETE"
    assert len(requests) == 3 and requests[0] == attempted_payload
    assert digest(complete["checkpoints"][0]) == digest(failed["checkpoints"][0])
    assert not (resumed / "CP01").exists()
    assert failed_response.read_bytes() == before
    verified, _ = runner.read_original(resumed / "trajectory.json", turns, PROMPT)
    assert digest(verified) == digest(complete)

    failed_response.write_bytes(before + b"\n")
    with pytest.raises(NeedsReview, match="TRANSPORT_RETRY_LINEAGE_MISMATCH"):
        runner.read_original(resumed / "trajectory.json", turns, PROMPT)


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


def test_revised_contract_preserves_history_and_validates_action_fields(tmp_path, transport, monkeypatch):
    from scripts.cohort_construction.natural_decision_probe.decision_contract import (
        MODE_START, decision_schema, revised_prompt,
    )

    old = f"虚构任务。\n\n{MODE_START}\n旧契约"
    monkeypatch.setattr(runner, "read_prompt", lambda: old)
    prompt = revised_prompt(old)
    assert prompt.startswith("虚构任务。")
    assert "旧契约" not in prompt
    turns, scope = synthetic_inputs()
    send, requests = transport
    action = {"action_id": "A02", "action": "虚构增强影像", "reason": "虚构风险", "sources": []}
    value = json.loads(RAW)
    value["actions"] = [action, {**action, "action": "虚构胸部影像"}]

    def reply(payload):
        response = send(payload).json()
        response["choices"][0]["message"]["content"] = json.dumps(value, ensure_ascii=False)
        return httpx.Response(200, json=response)

    output = tmp_path / "v2"
    trajectory = runner.run_trajectory(turns, scope, ROUTE, prompt, output, reply, decision_contract="v2")
    assert trajectory["status"] == "COMPLETE"
    assert trajectory["checkpoints"][0]["decision"] == value
    assert not trajectory["contract_review_checkpoints"]
    assert requests[1]["messages"][-2]["content"] == trajectory["checkpoints"][0]["raw_output"]
    assert all(r["messages"][-1]["content"] == t["user"] for r, t in zip(requests, turns, strict=True))
    runner.read_original(output / "trajectory.json", turns, prompt)
    value["actions"][0] = {**action, "action_id": "OTHER", "action": "其他"}
    value["actions"][1]["action_id"] = "A15"
    _, issues = runner.decision_issues(json.dumps(value), {}, action_ids=True)
    assert issues == ["/actions/0/action", "/actions/1/action_id"]
    ids = decision_schema(action_ids=True)["properties"]["actions"]["items"]["properties"]["action_id"]["enum"]
    assert set(ids) == runner.ACTION_IDS and len(ids) == 15


def test_crossed_local_citation_repair_preserves_decision():
    from scripts.cohort_construction.natural_decision_probe.crossed_analysis import local_action_repairs

    original = {"mode": "ADVANCE", "actions": [{"action_id": "A04", "action": "虚构复评", "reason": "虚构",
                "sources": ["资料 1", "单一可回溯引文", "多份文书记载", "资料2：不一致", "资料 3"]}]}
    available = {"资料 1": ["单一可回溯引文", "多份文书记载"], "资料 2": ["多份文书记载"]}
    _, problems = runner.decision_issues(json.dumps(original), available, action_ids=True)
    repaired, audit = local_action_repairs(original, problems, available)
    assert original["actions"][0]["sources"][-1] == "资料 3"
    assert repaired["actions"][0]["sources"] == ["资料 1", "资料 1"]
    assert repaired["mode"] == original["mode"]
    assert repaired["actions"][0]["action"] == original["actions"][0]["action"]
    assert [a["status"] for a in audit] == [
        "UNIQUE_LICENSED_QUOTE", "AMBIGUOUS_QUOTE", "QUOTE_NOT_VERIFIED_AT_HANDLE", "HANDLE_UNLICENSED",
    ]


def test_nsd_visibility_001_masks_current_answer_and_replays_only_the_suffix(tmp_path, transport, monkeypatch):
    from pancreatic_agent.episode_construction.binding import SourceBinding
    from pancreatic_agent.episode_construction.evidence_visibility import (
        Checkpoint, CheckpointVisibility, VisibilityPool, clock_window,
    )
    from pancreatic_agent.episode_construction.visibility_live import (
        SYSTEM_PROMPT, VisibilitySourceTools, model_input,
    )
    from scripts.cohort_construction.natural_decision_probe.decision_contract import MODE_START, revised_prompt
    from scripts.cohort_construction.natural_decision_probe.evidence import Snapshot, _documents

    historical = "既往提出完善冠脉CTA后重评。"
    finding = "当日自诉无气促。"
    answer = "已确认根治手术并签字，手术定于01月08日。"
    later = "随后观察。"
    first, second = "2025-01-05 11:00:00", "2025-01-07 10:00:00"
    sources = [
        SourceRecord(
            patient_id="FICTIONAL", source_id=name, source_version="1",
            clinical_source_type="临床文书 · 合成", authorized=True, text=body,
            authorization_basis=runner.DEVELOPMENT_SCOPE,
            text_sha256=sha256(body.encode()).hexdigest(),
            clocks=[{"role": "CREATED", "parsed_value": at, "precision": "SECOND", "status": "OBSERVED"}],
        )
        for name, body, at in (
            ("earlier", historical, "2025-01-04 10:00:00"),
            ("current", "\n".join((finding, answer, later)), second),
        )
    ]
    binding = SourceBinding("FICTIONAL", sources)
    pool = VisibilityPool(binding, dict(zip(("S1", "S2"), binding.sources, strict=True)), {})
    anchor = pool.resolve({"source_handle": "S2", "quote": answer}).anchor
    cp1 = Checkpoint("CP01", "synthetic-01", first, clock_window(first), "术前需要补做什么评估？", None)
    cp2 = Checkpoint(
        "CP02", "synthetic-02", second, clock_window(second), "是否正式确认手术及日期？", None,
        trigger_records={"S2": pool.clocks["S2"]}, trigger_spans={"S2": [anchor]},
    )
    cp1_visibility, cp2_visibility = (CheckpointVisibility(cp, pool) for cp in (cp1, cp2))
    archive = SimpleNamespace(pool=pool, anchor_context={
        "CP02": [{"role": "trigger", "source_handle": "S2", "quote": answer}],
    })
    review = model_input(archive, cp2_visibility, VisibilitySourceTools(pool, None), lambda _: True)
    assert "相对于本次 decision_question" in SYSTEM_PROMPT
    assert review["decision_question"] == cp2.decision_question
    assert review["review_tasks"]["narrative_selection_sources"] == ["S2"]

    def excerpt(value):
        return {"quote": value, "reason": "合成测试原文"}

    def snapshot(visibility, release=(), withheld=()):
        cp = visibility.cp
        proposed = [{
            "operation": "SELECT_SOURCE", "source_handle": "S2", "reason": "按当前问题核对",
            "release": [excerpt(value) for value in release],
            "withhold": [excerpt(value) for value in withheld],
        }] if cp == cp2 else []
        state, memory = visibility.materialize(proposed, required_selection_handles=["S2"] if proposed else [])
        docs = _documents(memory, state, pool.sources)
        return Snapshot(
            cp.label, state["decision_boundary"], docs,
            {"checkpoint_id": cp.checkpoint_id, "run_id": "fixture", "permission_sha256": digest(memory)},
            visibility=state, decision_question=cp.decision_question,
        )

    def turns_for(*snapshots):
        return runner.freeze_turns(snapshots, questions={x.cp: x.decision_question for x in snapshots})

    before = turns_for(snapshot(cp1_visibility), snapshot(cp2_visibility, (finding, answer), (later,)))
    after = turns_for(snapshot(cp1_visibility), snapshot(cp2_visibility, (finding,), (answer, later)))
    scope = {"patient": "FICTIONAL", "delivery_sha256": None, "episode_sha256": "fixture"}
    old_prompt = f"虚构任务。\n\n{MODE_START}\n旧契约"
    monkeypatch.setattr(runner, "read_prompt", lambda: old_prompt)
    prompt = revised_prompt(old_prompt)
    send, requests = transport
    original = tmp_path / "original"
    runner.run_trajectory(before, make_scope("SYNTHETIC_CONTROL", scope, before), ROUTE, prompt, original, send,
                          decision_contract="v2")
    assert answer in requests[1]["messages"][-1]["content"]
    assert historical in requests[0]["messages"][-1]["content"]
    parent = original / "trajectory.json"
    prefix = {"trajectory": str(parent), "trajectory_sha256": checked_json(parent)[1], "before_checkpoint": "CP02"}
    replay = tmp_path / "replay"
    current_scope = make_scope("SYNTHETIC_CONTROL", scope, after)
    runner.run_trajectory(after, current_scope, ROUTE, prompt, replay, send, decision_contract="v2",
                          visibility_prefix=prefix)
    assert len(requests) == 3 and not (replay / "CP01").exists()
    payload = checked_json(replay / "CP02/request.json")[0]["payload"]
    assert payload == requests[2]
    assert payload["messages"][:2] == requests[0]["messages"]
    assert finding in payload["messages"][-1]["content"]
    assert answer not in repr(payload["messages"])
    runner.read_original(replay / "trajectory.json", after, prompt)

    third = "2026-10-03T10:00:01"
    cp3 = Checkpoint("CP03", "synthetic-03", third, clock_window(third), "需要复核哪些结果？", None)
    extended = turns_for(
        snapshot(cp1_visibility), snapshot(cp2_visibility, (finding,), (answer, later)),
        snapshot(CheckpointVisibility(cp3, pool)),
    )
    replay_path = replay / "trajectory.json"
    replay_prefix = {
        "trajectory": str(replay_path), "trajectory_sha256": checked_json(replay_path)[1],
        "before_checkpoint": "CP03",
    }
    extended_scope = make_scope("SYNTHETIC_CONTROL", scope, extended)
    appended = tmp_path / "appended"
    runner.run_trajectory(
        extended, extended_scope, ROUTE, prompt, appended, send,
        decision_contract="v2", visibility_prefix=replay_prefix,
    )
    result, _ = runner.read_original(appended / "trajectory.json", extended, prompt)
    assert len(requests) == 4 and not (appended / "CP01").exists() and not (appended / "CP02").exists()
    assert set(result["visibility_prefix"]["transport_receipts"]) == {"CP01", "CP02"}
    assert result["checkpoints"][:2] == checked_json(replay_path)[0]["checkpoints"]

    replaced_suffix = turns_for(snapshot(cp1_visibility), snapshot(CheckpointVisibility(cp3, pool)))
    replacement = tmp_path / "replaced-suffix"
    runner.run_trajectory(
        replaced_suffix, make_scope("SYNTHETIC_CONTROL", scope, replaced_suffix), ROUTE, prompt, replacement, send,
        decision_contract="v2", visibility_prefix={**prefix, "before_checkpoint": "CP03"},
    )
    assert len(requests) == 5 and not (replacement / "CP01").exists()
    assert requests[-1]["messages"][:-1] == [*requests[0]["messages"], {"role": "assistant", "content": RAW}]
    runner.read_original(replacement / "trajectory.json", replaced_suffix, prompt)

    changed_prefix = [{**after[0], "user": after[0]["user"].replace(historical, "较早的内容已变更。")}, after[1]]
    with pytest.raises(NeedsReview, match="VISIBILITY_REPLAY_PREFIX_CHANGED"):
        runner.run_trajectory(
            changed_prefix, make_scope("SYNTHETIC_CONTROL", scope, changed_prefix), ROUTE, prompt,
            tmp_path / "changed", send, decision_contract="v2", visibility_prefix=prefix,
        )
    request_path = original / "CP01/request.json"
    original_request = json.loads(request_path.read_bytes())
    original_request["payload"]["messages"][-1]["content"] += "篡改"
    request_path.write_text(json.dumps(original_request))
    with pytest.raises(NeedsReview, match="ORIGINAL_TRANSPORT_RECEIPT_MISMATCH"):
        runner.run_trajectory(after, current_scope, ROUTE, prompt, tmp_path / "tampered", send,
                              decision_contract="v2", visibility_prefix=prefix)
    with pytest.raises(NeedsReview, match="ORIGINAL_TRANSPORT_RECEIPT_MISMATCH"):
        runner.run_trajectory(
            extended, extended_scope, ROUTE, prompt, tmp_path / "tampered-nested", send,
            decision_contract="v2", visibility_prefix=replay_prefix,
        )
    assert len(requests) == 5


@pytest.mark.parametrize("requested,expected", [
    (("deepseek-v4-pro-0813",), ()),
    (("deepseek-v4-pro-0813", "kimi-k3.1-pro"), ("kimi-k3.1-pro",)),
])
def test_nsd_batch_001_freezes_selected_routes_despite_unrelated_preflight_failure(
    tmp_path, monkeypatch, requested, expected,
):
    from scripts.cohort_construction.natural_decision_probe import batch, crossed_replay
    from scripts.cohort_construction.natural_decision_probe.decision_contract import MODE_START

    deepseek = "deepseek-v4-pro-0813"
    preflight = tmp_path / "manifests/provider_transport_preflight.json"
    preflight.parent.mkdir()
    preflight.write_text(json.dumps([
        {"status": "FAILED", "request_payload": {"model": "kimi-k3.1-pro"}},
        {"status": "FAILED", "request_payload": {"model": "gpt-6.1-terra"}},
        {"status": "SUCCESS", "scope": "SYNTHETIC_NO_PATIENT_CONTENT", "provider": "boyu",
         "reported_model": deepseek, "endpoint": "https://fixture.invalid/completions",
         "request_payload": {**runner.PARAMETERS, "model": deepseek}},
    ]))
    monkeypatch.setattr(batch, "PROBE", tmp_path)
    monkeypatch.setattr(crossed_replay, "PROBE", tmp_path)
    monkeypatch.setattr(crossed_replay, "read_prompt", lambda: f"虚构。\n\n{MODE_START}\n旧契约")
    turns, scope = synthetic_inputs()
    monkeypatch.setattr(crossed_replay, "continuous_inputs", lambda *args, **kwargs: (turns, scope))
    episode = tmp_path / "episode.json"
    episode.write_text(json.dumps({"checkpoints": {row["cp"]: {"phase": "PREOPERATIVE"} for row in turns}}))
    index = tmp_path / "index.json"
    index.write_text(json.dumps({"cells": [{
        "harness": deepseek, "episode": str(episode), "construction": str(tmp_path / "construction"),
    }]}))
    out = tmp_path / "dispatch"
    _, jobs = crossed_replay.freeze_episodes(out, index, requested)
    job, = jobs
    assert job["route"]["parameters"] == {**runner.PARAMETERS, "model": deepseek}
    manifest = json.loads((out / "manifest.json").read_bytes())
    assert tuple(row["model"] for row in manifest["route_exclusions"]) == expected
    assert not (out / "runs").exists()


@pytest.mark.parametrize("restriction,expected", [
    ("unchanged", "CONTINUE"),
    ("whitespace_removed", "CONTINUE"),
    ("omitted", "CONTINUE"),
    ("partially_masked", "CONTINUE"),
    ("lost_clock", "CONTINUE"),
    ("whole_source", "REPAIR"),
    ("exact_mask", "CONTINUE"),
])
def test_verified_visibility_controls_natural_decision_transport(tmp_path, transport, restriction, expected):
    """NSD-CONT-001: a narrower projection alone cannot reset a dialogue."""
    send, requests = transport
    snapshots, _ = controls()
    before, after = snapshots[:2]
    key = next(key for key in before.documents if key[0] == "sim-imaging")
    original = before.documents[key]
    handle, source_id, source_version = original.sources[0]
    left, right, body = original.passages[0]
    visibility = {
        "checkpoint_id": after.receipt["checkpoint_id"],
        "unavailable": [],
        "unresolved": [],
        "memory_projection": {"withheld": []},
    }
    docs = after.documents.copy()
    if restriction == "whitespace_removed":
        # Select one unchanged subject plus a trailing space; the later
        # rendering loses the space but retains its original coordinates.
        extended = replace(original, passages=((left, right + 1, body + " "),))
        before = replace(before, documents={**before.documents, key: extended})
    elif restriction != "unchanged":
        docs.pop(key)
        if restriction == "whole_source":
            visibility["unavailable"].append(
                {"source_handle": handle, "reason": "SOURCE_NOT_AUTHORIZED"}
            )
        elif restriction in {"exact_mask", "partially_masked", "lost_clock"}:
            # A mask establishes a restriction on text, not on an acquisition clock.
            kept = left + 5
            if restriction != "lost_clock":
                docs[key] = replace(
                    original, passages=((left, kept, body[:5]),), fields=((left, kept, "原文"),),
                )
            visibility["unavailable"].append({
                "source_handle": handle, "reason": "SOURCE_CONTAINS_UNRELEASED_MATERIAL",
                "anchor": {"source_id": source_id, "source_version": source_version,
                           "start": left if restriction == "lost_clock" else kept,
                           "end": right - 2 if restriction == "partially_masked" else right},
            })
    after = replace(after, documents=docs, visibility=visibility)
    if expected == "REPAIR":
        with pytest.raises(NeedsReview, match="REPAIR_VISIBILITY_FROM: CP01"):
            runner.freeze_turns([before, after])
        assert requests == []
        return
    turns = runner.freeze_turns([before, after])
    scope = make_scope("SYNTHETIC_CONTROL", {
        "patient": "FICTIONAL", "episode_sha256": "bound-fixture", "delivery_sha256": None,
    }, turns)
    output = tmp_path / restriction

    result = runner.run_trajectory(turns, scope, ROUTE, PROMPT, output, send)
    assert result["status"] == "COMPLETE"
    assert len(requests) == 2
    assert requests[-1]["messages"][:2] == requests[0]["messages"]
    assert requests[-1]["messages"][2] == {"role": "assistant", "content": RAW}


def test_nsd_cont_001_restrictions_report_earliest_affected_release():
    first, second, third, _ = controls()[0]
    removed = {"sim-followup", "sim-imaging"}
    third = replace(third, visibility={
        "checkpoint_id": third.receipt["checkpoint_id"],
        "unavailable": [{"source_handle": handle, "reason": "SOURCE_NOT_AUTHORIZED"}
                        for handle in ("sim-followup", "sim-imaging")],
        "unresolved": [],
    }, documents={key: doc for key, doc in third.documents.items() if doc.evidence not in removed})
    with pytest.raises(NeedsReview, match=r"REPAIR_VISIBILITY_FROM: CP01 \(sim-imaging, CP03\)"):
        runner.freeze_turns([first, second, third])


def test_nsd_cont_002_null_and_parallel_predecessors_keep_one_history_on_provider_failure(tmp_path, transport, monkeypatch):
    from scripts.cohort_construction.natural_decision_probe.decision_contract import MODE_START, revised_prompt
    from scripts.cohort_construction.natural_decision_probe.evidence import dialogue_order

    saved_prompt = f"模拟。\n{MODE_START}\n旧契约"
    monkeypatch.setattr(runner, "read_prompt", lambda: saved_prompt)
    monkeypatch.setattr(runner, "sleep", lambda _: None)
    prompt = revised_prompt(saved_prompt)
    snapshots, rulings = controls()
    positions = [replace(s, decision_time={**s.decision_time, "precision": "DAY"},
                         receipt={**s.receipt, "predecessor_cp": predecessor})
                 for s, predecessor in zip(snapshots, (None, None, "CP01", "CP02"), strict=True)]
    turns = runner.freeze_turns(dialogue_order([positions[0], positions[2], positions[1], positions[3]]), rulings=rulings)
    scope = make_scope("SYNTHETIC_CONTROL", {"patient": "FICTIONAL", "append_only": True}, turns)
    send, good = transport
    failed = []

    def interrupted(payload):
        if len(payload["messages"]) == 4:
            failed.append(payload)
            return httpx.Response(503, json={"error": "synthetic capacity failure"})
        return send(payload)

    folder = tmp_path / "ordered"
    partial = runner.run_trajectory(turns, scope, ROUTE, prompt, folder, interrupted, decision_contract="v2")
    assert partial["status"] == "INCOMPLETE"
    assert len(good) == 1 and len(failed) == 4
    assert all(p == failed[0] for p in failed)
    assert failed[0]["messages"][:-2] == good[0]["messages"]
    assert failed[0]["messages"][-2] == {"role": "assistant", "content": RAW}
    assert partial["checkpoints"][-1]["transport_failure"]["http_status"] == 503
    assert set(partial["skipped_checkpoints"]) == {"CP03", "CP04"}
    assert not (folder / "CP03").exists()

    resumed = runner.run_trajectory(turns, scope, ROUTE, prompt, folder, send,
                                    decision_contract="v2", resume_existing=True)
    assert resumed["status"] == "COMPLETE"
    assert good[1] == failed[0]
    assert [len(p["messages"]) for p in good] == [2, 4, 6, 8]
    assert [t["episode_adjacent_from"] for t in turns] == [None, "CP01", "CP02", "CP03"]
