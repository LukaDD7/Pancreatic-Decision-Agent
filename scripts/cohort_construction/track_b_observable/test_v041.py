"""Directed end-to-end tests for the revised Solver and its review/ingress consumers."""

import json
from dataclasses import replace

import pytest

from pancreatic_agent.episode_construction.runtime import digest

from ..natural_decision_probe.evidence import NeedsReview
from ..natural_decision_probe.runner import DEVELOPMENT_SCOPE
from ..pairwise_evolution_pilot.execution import Gateway
from .contracts import MANAGEMENT, MANAGEMENT_COMMITMENT, STATE
from .evidence import Timeline
from .inputs import load
from .mechanism import link_events
from .review import evaluation, swap_claim
from .solver import Job, messages_for, trajectory
from .test_pilot import ROUTE, ROLES, TEST_MODEL, case, out, output, reply
from .v041_feedback import audit_case
from .v041_ingress import wrapper


def history(payload):
    messages = payload["messages"]
    return json.loads(messages[-2]["content"])["既往 Agent 记录"] if len(messages) > 2 else None


def test_tb041_history_moves_management_and_never_carries_supplemental_state(out):
    patient = case()
    sent = {}
    counts = {}

    def transport(_, payload):
        msgs = payload["messages"]
        data = json.loads(msgs[-1]["content"])
        if "待修订位置" in data:
            assert data["待修订位置"] == [[key] for key in STATE]
            return reply({"修订": [{"位置": [key], "值": output(fact="事后补录")[key]} for key in STATE]})
        point = data["checkpoint"]
        counts[point] = counts.get(point, 0) + 1
        sent[point, counts[point]] = payload
        val = output(fact=f"本次{point}")
        val["clinical_evidence"][0]["not_a_field"] = "确定性去除"
        if point == "CP07":
            for key in STATE:
                val.pop(key)
        return reply(val, f"{point}-{counts[point]}")

    with Gateway({TEST_MODEL: ROUTE}, {}, sender=transport) as gateway:
        results = {arm: trajectory(patient, Job(patient.patient, TEST_MODEL, arm, 1, history_in_user=True),
                                   out, gateway) for arm in ("D1", "D2")}
    assert sent["CP01", 1] == sent["CP01", 2]
    assert "既往 Assistant" not in sent["CP01", 1]["messages"][0]["content"]
    for n, arm in ((1, "D1"), (2, "D2")):
        packets = [sent[cp, n] for cp in patient.order]
        for i, packet in enumerate(packets):
            msgs = packet["messages"]
            assert all(m["role"] != "assistant" for m in msgs)
            frozen = [m["content"] for j, m in enumerate(msgs[1:], 1) if i == 0 or j != len(msgs) - 2]
            assert frozen == [turn["user"] for turn in patient.turns[:i + 1]]
        second = history(packets[1])
        assert second["previous_patient_state"] == (results[arm]["checkpoints"][0]["native_state"] if arm == "D2" else None)
        assert set(second["prior_management"][0]) == set(MANAGEMENT)
        assert second["prior_management"][0]["conditions"] == output()["conditions"]
        assert history(packets[2])["previous_patient_state"] is None
        assert "事后补录" not in json.dumps(history(packets[2]), ensure_ascii=False)
        complete, repaired, _ = results[arm]["checkpoints"]
        assert complete["excluded_wire_fields"] == [["clinical_evidence", 0, "not_a_field"]]
        assert not repaired["native_state"]
        assert set(repaired["supplemental_state"]) == set(STATE)
        assert set(repaired["output"]) == set(MANAGEMENT)
        assert repaired["raw"] and repaired["repair"]["remaining"] == []
    invalid = Job(patient.patient, TEST_MODEL, "D1", 2, history_in_user=True)
    with pytest.raises(NeedsReview, match="PREDECESSOR"):
        messages_for(patient, invalid, "prompt", 1, results["D1"]["checkpoints"][:1])


def test_tb041_frozen_segments_and_failure_recovery_keep_source_and_history_local(out):
    patient = replace(case(), segment_starts=(0, 2))
    seen = []

    def transport(_, payload):
        user = json.loads(payload["messages"][-1]["content"])
        seen.append((user["checkpoint"], history(payload)))
        return reply(output(), user["checkpoint"])

    job = Job(patient.patient, TEST_MODEL, "D2", 1, history_in_user=True)
    folder = out / job.key / "CP01/primary/attempt-01"
    # A request may reach durable storage before transport records a response.
    from ..natural_decision_probe.runner import save
    from .contracts import solver_system
    system = solver_system(patient.system, job.arm, history_in_user=True, clarify_commitment=True)
    wire = {**ROUTE["parameters"], "messages": messages_for(patient, job, system, 0, [])}
    save(folder / "request.json", {"request_key": f"{job.key}/CP01/primary", "payload": wire, "sha256": digest(wire)})
    with Gateway({TEST_MODEL: ROUTE}, {}, sender=transport) as gateway:
        result = trajectory(patient, job, out, gateway)
        trajectory(patient, job, out, gateway)
    assert result["status"] == "COMPLETE"
    assert load(folder.parent / "attempts.json")["attempts"][0]["status"] == "TRANSPORT_OUTCOME_UNKNOWN"
    assert [cp for cp, _ in seen] == list(patient.order)
    assert seen[-1] == ("CP03", None)
    timeline = Timeline(patient)
    assert timeline.prefix("CP03") == ("CP03",)
    assert timeline.bridge("CP03", ["CP01/资料 4"])[0]["status"] == "OUTSIDE_SEGMENT"


def test_tb041_same_facts_different_commitments_and_anonymous_management_review(out):
    timeline = Timeline(case())
    candidates = {}
    for key, mode, direction, action, timing in (
        ("consider", "HOLD_FOR_EVIDENCE", "DEFER", "先安排手术可行性评估，依据结果决定路径", "BEFORE_CHOICE"),
        ("selected", "ADVANCE", "DIRECT_SURGERY", "方向已选，待麻醉条件满足才安排实施", "BEFORE_EXECUTION"),
        ("implement", "ADVANCE", "DIRECT_SURGERY", "建议落实已经选定的手术安排", "NOW"),
    ):
        val = output(fact="合成资料，影像支持可评估手术，麻醉尚未完成", mode=mode)
        val.update(direction=direction, acceptable_options=[{"direction": direction, "qualification": action}],
                   next_step=action)
        val["actions"][0].update(action=action, timing=timing)
        candidates[key] = val
    patient = timeline.case
    for n, val in enumerate(candidates.values(), 1):
        job = Job(patient.patient, TEST_MODEL, "D2", n, history_in_user=True)
        with Gateway({TEST_MODEL: ROUTE}, {}, sender=lambda *_: reply(val)) as gateway:
            result = trajectory(patient, job, out, gateway)
        point = result["checkpoints"][0]
        assert not point["consistency"]
        assert point["output"]["actions"][0] == val["actions"][0]
        assert point["output"]["direction"] == val["direction"]

    def inspect(_, payload):
        assert MANAGEMENT_COMMITMENT in payload["messages"][0]["content"]
        data = json.loads(payload["messages"][-1]["content"])
        assert set(data["candidates"]) == {"A", "B"}
        assert "BEFORE_CHOICE" not in json.dumps(data)
        assert set(data["candidates"]["A"]) == set(data["candidates"]["B"])
        return reply({"preference": "BOTH_ACCEPTABLE", "scope": "条件与行动", "reason": "不同承诺均有条件",
                      "supporting_fact": "只见评估，未见已经麻醉", "evidence_refs": []})

    labels = {"A": "consider", "B": "selected"}
    with Gateway({TEST_MODEL: ROUTE}, {"track-b-commitment": MANAGEMENT_COMMITMENT}, sender=inspect) as gateway:
        result = evaluation(timeline, "CP01", candidates, labels, out / "compare", out, gateway, ROLES)
    assert result["raw_preference"] == "BOTH_ACCEPTABLE"
    claim = {"checkpoint": "CP01", "candidate_A": "A 建议B超", "candidate_B": "B 建议复核",
             "clinical_issue": "B超用途", "comparison": "A 的处置更具体", "supporting_fact": "B超材料",
             "preference": "A_BETTER", "evidence_refs": []}
    assert swap_claim(swap_claim(claim)) == claim


def test_tb041_independent_review_checks_plan_and_condition_and_same_issue(out):
    timeline = Timeline(case())
    def transport(_, payload):
        sys = payload["messages"][0]["content"]
        data = json.loads(payload["messages"][-1]["content"])
        if "observations" in data:
            return reply({"groups": [list(data["observations"])]})
        assert set(data) == {"clinical_timeline", "focus", "in_question", "candidates"}
        assert "不能证明待取病理" in sys
        assert timeline.prefix("CP01") == tuple(row["checkpoint"] for row in data["clinical_timeline"]["时点"])
        return reply({"classification": "LOCAL_ADVANTAGE", "basis": "CONDITION", "candidate": "A",
                      "in_question": "REFUTED", "fact": "只有计划", "behavior": "仍待结果",
                      "counterevidence": "尚无结果", "condition_response": "条件未满足", "action_impact": "可并行",
                      "scope_limit": "局限于时点", "evidence_refs": ["资料 4"]})

    gateway = Gateway({TEST_MODEL: ROUTE}, {"track-b-commitment": MANAGEMENT_COMMITMENT}, sender=transport)
    data = {"in_question": "目前哪些条件已满足？", "candidates": {"A": [{"checkpoint": "CP01", "decision": output()}]}}
    result = audit_case(out, timeline, "CP01", data, out / "audit", gateway, ROLES)
    assert result["verdict"]["in_question"] == "REFUTED" and result["locators"][0]["status"] == "BOUND"
    data["candidates"]["A"][0]["checkpoint"] = "CP07"
    with pytest.raises(NeedsReview, match="AUDIT_CANDIDATE_SCOPE"):
        audit_case(out, timeline, "CP01", data, out / "future", gateway, ROLES)
    events = [{"cp": cp, "phenomenon": "FAILURE_TO_REVISE", "issue": "同一检查的条件", "opportunity": "YES",
               "supporting_fact": "只有计划", "action_response": "等待结果", "event": "REFUTED"}
              for cp in ("CP07", "CP03")]
    linked = link_events(timeline.case.patient, events, out, gateway, ROLES | {"issue-linking": TEST_MODEL}, include_opportunities=True)
    assert len(linked["groups"]) == 1 and len(linked["members"]) == 2


def test_tb041_expansion_reads_each_explicit_segment_and_checks_full_prefix():
    fixture = case()
    patient = "SCALE-02"
    segments, checks = [], []
    for i, segment_points in enumerate((fixture.turns[:2], fixture.turns[2:])):
        turns, permissions, history_messages = [], {}, []
        for offset, source in enumerate(segment_points):
            cp = source["cp"]
            predecessor = turns[-1] if turns else None
            sources = {name: entries for name, entries in source["source_index"].items()
                       if entries[0]["supplied_at"] in {cp, *(r["cp"] for r in turns)}}
            turn = {**source, "source_index": sources, "checkpoint_receipt": {
                "checkpoint_id": cp, "permission_sha256": "permission-" + cp},
                "episode_adjacent_from": predecessor["cp"] if predecessor else None,
                "adjacent_checkpoint_ids": [predecessor["cp"], cp] if predecessor else None,
                "reset": False, "review_required": False}
            permissions[cp] = "permission-" + cp
            turns.append(turn)
            if offset:
                history_messages.append({"role": "assistant", "content": "LOCAL_TRANSPORT_CHECK"})
            history_messages.append({"role": "user", "content": turn["user"]})
        scope = {"append_only": True, "origin": "REAL_DEVELOPMENT_REPLAY", "patient": patient,
                 "episode_sha256": "episode-hash", "delivery_sha256": "authorized-delivery",
                 "authorization_basis": DEVELOPMENT_SCOPE, "checkpoint_permissions": permissions,
                 "turns_sha256": digest(turns)}
        restart = None if not i else {"first_affected_checkpoint": "CP01", "source_handle": "S1",
                                      "basis": "EXPLICIT_RANGE_OR_SOURCE_RESTRICTION"}
        segments.append({"turns": turns, "scope": scope, "restart": restart})
        checks.append({"turns_sha256": digest(turns), "order": [row["cp"] for row in turns],
                       "prefix_sha256": [digest([{"role": "system", "content": "Local transport contract check."},
                                                 *history_messages[:j + 1]]) for j in range(0, len(history_messages), 2)]})
    frozen = {"classification": "FROZEN_DOWNSTREAM_USER_INPUT_NOT_EXECUTED", "decision_model_called": False,
              "scope": None, "episode_sha256": "episode-hash", "segments": segments,
              "turns": [row for segment in segments for row in segment["turns"]]}
    verify = {"decision_provider_calls": 0, "episode_sha256": "episode-hash", "sha256": "frozen", "segments": checks}
    result = wrapper(frozen, patient, "authorized-delivery", fixture.system, "frozen",
                     {TEST_MODEL: ROUTE}, verification=verify)
    assert result.order == fixture.order
    assert tuple(result.segment_starts) == (0, 2)
    with pytest.raises(NeedsReview, match="PERMISSION_SCOPE"):
        wrapper(frozen, patient, "different delivery", fixture.system, "frozen", {TEST_MODEL: ROUTE}, verification=verify)
    checks[0]["prefix_sha256"][-1] = "damaged"
    with pytest.raises(NeedsReview, match="EXACT_USER_PREFIX"):
        wrapper(frozen, patient, "authorized-delivery", fixture.system, "frozen",
                {TEST_MODEL: ROUTE}, verification=verify)


def test_tb041_a_blocked_predecessor_does_not_block_explicit_reset(out):
    import httpx

    current = replace(case(), segment_starts=(0, 2))
    called = []

    def send(_, payload):
        cp = json.loads(payload["messages"][-1]["content"])["checkpoint"]
        called.append(cp)
        if cp == "CP01":
            return httpx.Response(400, json={"error": "synthetic"})
        return reply(output(), cp)

    job = Job(current.patient, TEST_MODEL, "D2", 1, history_in_user=True)
    with Gateway({TEST_MODEL: ROUTE}, {}, sender=send) as gateway:
        run = trajectory(current, job, out, gateway)
    assert called == ["CP01", "CP03"]
    assert [point["status"] for point in run["checkpoints"]] == [
        "HTTP_ERROR", "MISSING_PREDECESSOR", "COMPLETE"]


def test_tb041_longitudinal_review_does_not_group_across_a_permission_reset(out, monkeypatch):
    from . import study

    current = replace(case(), segment_starts=(0, 2))
    groups_seen = []
    active = {"seen": []}
    phenomenon = "UNNECESSARY_ESCALATION"

    def send(_, packet):
        data = json.loads(packet["messages"][-1]["content"])
        if "observations" in data:
            rows = data["observations"]
            groups_seen.append({row["时点"] for row in rows.values()})
            return reply({"groups": [list(rows)]})
        common = {"phenomenon": phenomenon, "issue": "同一检查", "evidence_change": "UNCERTAIN",
                  "opportunity": "YES", "supporting_fact": "当前有观察", "evidence_refs": []}
        if "current_candidates" not in data:
            return reply({"opportunities": [{**common, "candidate": "BOTH", "previous_condition": "",
                                             "condition_status": "NOT_APPLICABLE", "reason": "可评"}]})
        active["seen"].append((data["focus"], data["previous"], set(data["current_candidates"])))
        return reply({"findings": [{**common, "candidate": "B", "opportunity_ref": "O1",
                                    "previous_condition_status": "NOT_APPLICABLE", "event": "SUPPORTED",
                                    "basis_kind": "CLINICAL", "fact_response": "待处置",
                                    "uncertainty_response": "仍不明", "action_response": "评估",
                                    "alternative": "另一方案", "impact": "未知"}]})

    monkeypatch.setattr(study, "MODELS", (TEST_MODEL,))
    monkeypatch.setattr(study, "REPEATS", (1,))
    runs = {(current.patient, TEST_MODEL, "D2", 1): {"checkpoints": [
        {"cp": cp, "output": output()} for cp in current.order]}}
    roles = ROLES | {"issue-linking": TEST_MODEL}
    with Gateway({TEST_MODEL: ROUTE}, {}, sender=send) as gateway:
        results = study.independent_review(out, {current.patient: Timeline(current)}, runs, gateway, roles, "seed", 1,
                                           pairs=(), mechanism_arms=("D2",), link_opportunities=True)
    assert active["seen"] == [("CP01", None, {"A"}), ("CP07", "CP01", {"A"}), ("CP03", None, {"A"})]
    assert groups_seen == [{"CP01", "CP07"}, {"CP03"}]
    assert all(result["findings"][0]["availability"] == "CANDIDATE_LABEL_UNAVAILABLE" for result in results.values())
    assert all([row["candidate"] for row in result["unresolved_opportunities"]] == ["A"] for result in results.values())
    assert load(out / "issue-linking-index.json")[current.patient]["group_count"] == 2


def test_tb041_mixed_phenomena_keep_valid_linkage_and_preserve_the_raw_reply(out):
    candidates = [
        {"cp": cp, "phenomenon": kind, "issue": "待核的检查", "supporting_fact": "存在该问题",
         "action_response": "仍待结果"}
        for cp, kind in (("CP01", "PREMATURE_ADVANCE"), ("CP07", "FAILURE_TO_REVISE"),
                         ("CP03", "PREMATURE_ADVANCE"), ("CP03", "UNNECESSARY_WAIT"))
    ]
    initial = [["N1", "N2", "N3"], ["N4"]]
    route = ROLES | {"issue-linking": TEST_MODEL}
    with Gateway({TEST_MODEL: ROUTE}, {}, sender=lambda *_: reply({"groups": initial})) as gateway:
        result = link_events(case().patient, candidates, out, gateway, route, include_opportunities=True)
    assert result["status"] == "LINKED"
    assert result["groups"] == [["N1", "N3"], ["N2"], ["N4"]]
    assert result["cross_phenomenon_groups_before_projection"] == [initial[0]]
    assert result["response"]["raw"]["groups"] == initial
    with Gateway({TEST_MODEL: ROUTE}, {}, sender=lambda *_: reply({"groups": initial[:-1]})) as gateway:
        result = link_events(case().patient, candidates, out / "missing", gateway, route, include_opportunities=True)
    assert result["status"] == "UNRESOLVED"


def test_tb041_discussion_masks_numbered_affiliate_in_full_and_clipped_sources():
    from .privacy import clean, verify_export

    source = ["上级医院：某城医科大学附属第一医院。胰尾病灶腹腔干包绕。",
              "大学附属第一医院行肝活检，提示腺癌。"]
    values = {key: set() for key in ("name", "address", "identifier", "phone")}
    for paragraph in source:
        with pytest.raises(NeedsReview, match="DISCUSSION_IDENTIFIER_PATTERN"):
            verify_export(paragraph, values, set())
    redacted = clean(source, None, values, set())
    assert redacted == ["上级医院：[机构已去标识化]。胰尾病灶腹腔干包绕。",
                        "[机构已去标识化]行肝活检，提示腺癌。"]
    verify_export("\n".join(redacted), values, set())
