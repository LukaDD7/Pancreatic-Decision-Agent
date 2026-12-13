"""Regression controls for the provisional visibility and Memory handoff."""

import json
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace

import pytest

from pancreatic_agent.episode_construction import visibility_live
from pancreatic_agent.episode_construction.binding import BindingError, SourceBinding
from pancreatic_agent.episode_construction.budget import EpisodeBudget
from pancreatic_agent.episode_construction.episode_materialization import (
    ObservationScope,
    evidence_changes,
    materialize_episode,
)
from pancreatic_agent.episode_construction.evidence_visibility import (
    AVAILABLE,
    UNAVAILABLE,
    UNRESOLVED,
    Checkpoint,
    CheckpointVisibility,
    VisibilityPool,
    clock_window,
)
from pancreatic_agent.episode_construction.live import (
    DEVELOPMENT_SCOPE,
    GatewayTransport,
    save_json,
    source_manifest,
)
from pancreatic_agent.episode_construction.runtime import SourceRecord, digest
from pancreatic_agent.episode_construction.visibility_live import main
from scripts.cohort_construction.p2_checkpoint_harness.run_batch_visibility_repair import (
    apply_repairs,
    scoped_targets,
)

PATIENT = "SYNTHETIC-VISIBILITY"


def clock(role, value, precision="SECOND"):
    return {
        "field_label": role.lower(),
        "role": role,
        "original_value_as_permitted": value,
        "parsed_value": value,
        "precision": precision,
        "status": "OBSERVED" if value else "NOT_DELIVERED",
    }


def record(source_id, kind, text, *clocks, **changes):
    data = {
        "patient_id": PATIENT,
        "source_id": source_id,
        "source_version": "1",
        "text": text,
        "text_sha256": sha256(text.encode()).hexdigest(),
        "clinical_source_type": kind,
        "authorized": True,
        "authorization_basis": DEVELOPMENT_SCOPE,
        "clocks": list(clocks),
    }
    return SourceRecord(**(data | changes))


def pool_of(*sources, refs=None):
    binding = SourceBinding(PATIENT, sources)
    handles = {
        f"S{index}": handle for index, handle in enumerate(binding.sources, start=1)
    }
    return VisibilityPool(binding, handles, refs or {})


def checkpoint(boundary, label="CP01", **changes):
    return Checkpoint(
        label,
        f"visibility-{label}",
        boundary,
        clock_window(boundary),
        None,
        None,
        **changes,
    )


def quote(handle, value):
    return {"source_handle": handle, "quote": value}


def assertion(target, op, *support, shared_finding=None):
    row = {
        "evidence": target,
        "operation": op,
        "supported_by": list(support),
        "reason": "synthetic example",
    }
    if shared_finding is not None:
        row["shared_finding"] = shared_finding
    return row


def test_batch_visibility_feedback_repairs_only_rejected_excerpts():
    note = record(
        "note", "临床文书 · 测试", "无新症状。既往见结节。2020-03-01发现新症状。",
        clock("CREATED", "2020-01-01 10:00:00"),
    )
    pool = pool_of(note)
    visibility = CheckpointVisibility(checkpoint("2020-01-03"), pool)
    original = [{"operation": "SELECT_SOURCE", "source_handle": "S1", "reason": "reviewed note",
                 "release": [{"quote": "无新症状。", "reason": "prior fact"},
                             {"quote": "既往发现结节。", "reason": "prior finding"},
                             {"quote": "2020-03-01发现新症状。", "reason": "later fact"}]}]
    required = ["S1"]
    state, memory = visibility.materialize(original, required_selection_handles=required)
    targets = scoped_targets(state["assertions"], pool)
    assert list(targets) == ["R1", "R2"]
    with pytest.raises(ValueError, match="REPAIR_OUTSIDE_REJECTED_ITEM_SCOPE"):
        apply_repairs(original, state, memory, targets, {"S1": None}, visibility, required)

    repaired, _, projected, receipts = apply_repairs(
        original, state, memory, targets,
        {"R1": {"quote": "既往见结节。", "reason": "bound original"}, "R2": None}, visibility, required,
    )
    assert repaired[0]["release"][0] == original[0]["release"][0]
    assert {r["status"] for r in receipts.values()} == {"REPAIRED", "WITHDRAWN"}
    assert "既往见结节" in json.dumps(projected, ensure_ascii=False)
    assert "2020-03-01" not in json.dumps(projected, ensure_ascii=False)


def test_ev001_late_report_scope_reaches_memory_without_audit_or_unverified_details():
    report = record(
        "report",
        "影像 · 测试",
        "[original_findings]\n动脉A相邻180°。\n未见肝内病灶。",
        clock("EXAMINED", "2020-01-01 10:00:00"),
        clock("REPORTED", "2020-01-02 16:05:00"),
    )
    known = "阅片提示动脉A相邻"
    note = record(
        "note", "临床文书 · 查房记录", known + "，取消手术。后来发现复发。",
        clock("DOCUMENTED_IN_BODY", "2020-01-02 08:10:00", "MINUTE"),
        clock("CREATED", "2020-01-02 08:11:00"),
    )
    use = quote("S2", known)
    pool = pool_of(report, note, refs={"E1": quote("S1", "动脉A相邻")})
    cp = checkpoint("2020-01-02T09:00:00")
    scope = CheckpointVisibility(cp, pool)
    selection = {"operation": "SELECT_SOURCE", "source_handle": "S2", "reason": "分开阅片和本次管理",
                 "release": [{"quote": known, "reason": "先有阅片"}],
                 "withhold": [{"quote": "取消手术。后来发现复发。", "reason": "决定及后续"}]}
    state, memory = scope.materialize([
        assertion("S1", AVAILABLE, use),
        assertion("E1", AVAILABLE, use, shared_finding="动脉A相邻"),
        assertion("E1", AVAILABLE, quote("S2", "后来发现复发")),
        assertion("E999", AVAILABLE, use),
        assertion(quote("S1", "动脉A相邻181°"), AVAILABLE, use),
        selection,
    ], required_selection_handles=["S2"])
    assert [entry["application"] for entry in state["assertions"]] == [
        "REJECTED", "SUPPORTED_BY_VISIBLE_WITNESS", "UNRESOLVED", "REJECTED", "REJECTED", "APPLIED",
    ]
    support = state["assertions"][1]["timely_support"][0]
    assert support["clock_index"] == 0
    assert support["acquisition_to_use_seconds"] == [{"clock_index": 0, "min": 79799, "max": 79860}]
    assert [entry["excerpts"] for entry in memory["evidence"]] == [[{"field": "原文", "text": known}]]
    assert state["assertions"][4]["reason"] == "DEEP-B08: exact quote missing"
    assert pool.sources["S1"].availability.status == "UNKNOWN"

    scoped, _ = scope.materialize(
        [assertion("E999", AVAILABLE, use), assertion("E1", AVAILABLE, use)],
        allowed_target_refs={"E1"},
    )
    assert scoped["assertions"][0]["reason"] == "ASSERTION_OUTSIDE_SCOPED_REVIEW"
    assert scoped["assertions"][1]["application"] == "SUPPORTED_BY_VISIBLE_WITNESS"
    negative, _ = scope.materialize([assertion("E1", UNAVAILABLE, "S2")])
    assert negative["assertions"][0]["reason"] == "UNAVAILABLE_OVERRIDE_REQUIRES_QUOTED_BASIS"


def test_ev002_early_original_results_future_acquisition_and_unknown_boundary():
    lab_text = "[检验项目名称]\n合成检查\n[检验结果值]\n98\n[检验结果单位]\nU/L\n[检验单号]\nTEST-1299"
    early = record(
        "early",
        "检验 · 合成检查",
        lab_text,
        clock("SAMPLED", "2020-01-01 07:00:00"),
        clock("REPORTED", "2020-01-01 10:01:00"),
        clock("VERIFIED", "2020-01-02 14:00:00"),
        *[clock("ADMITTED", None) for _ in range(5)],
    )
    late = record(
        "late",
        "检验 · 合成检查",
        lab_text.replace("98", "99"),
        clock("SAMPLED", "2020-01-02 09:22:00"),
        clock("REPORTED", "2020-01-02 11:38:00"),
    )
    note = record(
        "note",
        "临床文书 · 测试",
        "检验回顾为98 U/L。实际管理：取消手术。",
        clock("CREATED", "2020-01-03 09:11:00"),
    )
    pool = pool_of(early, late, note)
    assert len(pool.inventory()["sources"]["S1"]["clocks"]) == 8
    vis = CheckpointVisibility(checkpoint("2020-01-02T09:03:00"), pool)
    state, memory = vis.materialize(
        [
            assertion("S1", AVAILABLE, quote("S3", "检验回顾为98 U/L")),
            assertion(
                quote("S2", "[检验结果值]\n99"),
                AVAILABLE,
                quote("S1", "[检验结果值]\n98"),
            ),
        ]
    )
    assert state["assertions"][0]["application"] == "CONFIRMED"
    assert state["assertions"][1]["reason"] == "ACQUISITION_AFTER_CP"
    assert state["unavailable"][0]["source_handle"] == "S2"
    assert state["unavailable"][1]["source_handle"] == "S3"
    assert len(memory["evidence"]) == 1
    assert {row["text"] for row in memory["evidence"][0]["excerpts"]} == {
        "98",
        "U/L",
        "合成检查",
    }
    assert state["memory_content_sha256"] == digest(memory)

    no_boundary = CheckpointVisibility(checkpoint(None), pool)
    state, memory = no_boundary.materialize(
        [assertion(quote("S1", "98"), AVAILABLE, "S3")]
    )
    assert len(state["unresolved"]) == 3
    assert state["assertions"][0]["reason"] == "CP_BOUNDARY_UNKNOWN"
    assert memory["evidence"] == []


def test_ev003_disagreement_masks_only_the_intersecting_content_of_identical_copies():
    body = "[original_findings]\n先前检查所见A。\n[original_impression]\n复核印象B。"
    clocks = (
        clock("EXAMINED", "2020-01-01 07:00:00"),
        clock("REPORTED", "2020-01-01 10:01:00"),
    )
    pool = pool_of(
        record("copy1", "影像 · 测试", body, *clocks),
        record("copy2", "影像 · 测试", body, *clocks),
    )
    current = CheckpointVisibility(checkpoint("2020-01-02"), pool)
    default, memory = current.materialize([])
    assert len(default["available"]) == 2
    assert sorted(
        len(rows) for rows in default["memory_projection"]["provenance"].values()
    ) == [4]
    assert len(memory["evidence"]) == 1

    state, masked = current.materialize(
        [
            assertion(
                quote("S1", "先前检查所见A"),
                UNAVAILABLE,
                quote("S1", "先前检查所见A。"),
            ),
            assertion(quote("S2", "检查所见A。"), AVAILABLE, "S1"),
        ]
    )
    assert [row["application"] for row in state["assertions"]] == [
        "CONFLICT",
        "CONFLICT",
    ]
    assert {row["source_handle"] for row in state["unresolved"]} == {"S1", "S2"}
    assert [row["text"] for row in masked["evidence"][0]["excerpts"]] == ["复核印象B。"]
    assert (
        current.materialize([])[1] == memory
    )  # No writeback into the pool or another CP.


def test_coarse_time_and_witness_do_not_promote_same_day_reports():
    at_minute = clock_window("2020-05-04 09:03:00", "MINUTE")
    assert clock_window("2020-05-04 09:03:40").relative_to(at_minute) == "OVERLAP"
    assert clock_window("2020-05-04 09:04:00").relative_to(at_minute) == "AFTER"
    assert clock_window("2020-05-04 09:03:00+08:00").relative_to(at_minute) == "UNKNOWN"
    assert clock_window("2020-05-04").relative_to(at_minute) == "OVERLAP"
    assert clock_window("2020-05-05", "SECOND") is None

    lab = record(
        "lab",
        "检验 · 测试",
        "[检验结果值]\n29",
        clock("SAMPLED", "2020-05-04 10:00:00"),
        clock("REPORTED", "2020-05-04 11:00:00"),
    )
    note = record(
        "note",
        "临床文书 · 测试",
        "决策记录。",
        clock("DOCUMENTED_IN_BODY", "2020-05-04 08:00:00", "MINUTE"),
    )
    pool = pool_of(lab, note)
    without_hint = checkpoint("2020-05-05")
    with_hint = replace(without_hint, trigger_records={"S2": pool.clocks["S2"]})
    assert CheckpointVisibility(without_hint, pool).defaults["S1"].status == AVAILABLE
    guarded = CheckpointVisibility(with_hint, pool).defaults["S1"]
    assert (guarded.status, guarded.reason) == (
        UNRESOLVED,
        "REPORT_OR_ACQUISITION_AFTER_EARLIER_TRIGGER_NOTE",
    )


def test_binding_rejects_cross_patient_and_ambiguous_citations():
    with pytest.raises(BindingError, match="cross-patient"):
        pool_of(record("other", "检验 · 测试", "result", patient_id="OTHER"))
    pool = pool_of(record("one", "临床文书 · 测试", "first. first."))
    with pytest.raises(BindingError, match="ambiguous"):
        pool.resolve(quote("S1", "first"))
    assert pool.resolve({**quote("S1", "first"), "occurrence": 2}).anchor.start == 7


def test_ev004_late_result_respects_acquisition_time_and_agent_exam_judgment():
    prior = record(
        "prior",
        "影像 · 合成",
        "[original_findings]\n动脉A相邻。",
        clock("EXAMINED", "2020-01-01 07:00:00"),
        clock("REPORTED", "2020-01-01 10:00:00"),
    )
    delayed = record(
        "delayed",
        "影像 · 合成",
        "[original_findings]\n动脉A相邻180°。",
        clock("EXAMINED", "2020-01-02 07:00:00"),
        clock("REPORTED", "2020-01-04 10:00:00"),
    )
    note = record(
        "note",
        "临床文书 · 合成",
        "2020-01-02阅片提示动脉A贴近病灶。",
        clock("DOCUMENTED_IN_BODY", "2020-01-02 09:07:00", "MINUTE"),
        clock("CREATED", "2020-01-02 12:00:00"),
    )
    pool = pool_of(prior, delayed, note)
    scope = CheckpointVisibility(checkpoint("2020-01-03"), pool)
    target = quote("S2", "动脉A相邻180°。")
    state, memory = scope.materialize(
        [
            assertion(
                target,
                AVAILABLE,
                quote("S1", "动脉A相邻"),
            ),
            assertion(
                target,
                AVAILABLE,
                quote("S3", "2020-01-02阅片提示动脉A贴近病灶。"),
            ),
        ]
    )
    assert state["assertions"][0]["reason"] == "NO_TIMELY_CROSS_SOURCE_QUOTATION"
    assert state["assertions"][1]["application"] == "SUPPORTED_BY_VISIBLE_WITNESS"
    assert state["assertions"][1]["basis"] == "EARLIER_ORIGINAL_WITNESS"
    assert state["assertions"][1]["released_witnesses"][0]["source_handle"] == "S3"
    assert "贴近病灶" in json.dumps(memory, ensure_ascii=False)
    assert "180°" not in json.dumps(memory, ensure_ascii=False)


def test_ev005_mixed_note_projects_prior_management_and_a_paired_current_clause():
    past = record(
        "past",
        "临床文书 · 合成",
        "既往停药，暂缓静脉麻醉下穿刺。\n既往完成化疗一程，患者自诉耐受。\n"
        "2020年01月04日取得穿刺结果。",
        clock("DOCUMENTED_IN_BODY", "2020-01-01 11:00:00", "MINUTE"),
        clock("CREATED", "2020-01-01 11:03:15"),
    )
    mixed_text = "家属希望继续行穿刺，故拟全麻下行穿刺。"
    mixed = record(
        "mixed",
        "临床文书 · 合成",
        mixed_text + "\n术后出现发热。",
        clock("DOCUMENTED_IN_BODY", "2020-01-02 09:02:00", "MINUTE"),
        clock("CREATED", "2020-01-02 09:02:30"),
    )
    same = mixed.model_copy(update={"source_id": "mixed-copy"})
    pool = pool_of(past, mixed, same, refs={"E1": quote("S2", mixed_text)})
    cp = checkpoint(
        "2020-01-02 09:03",
        trigger_records={"S2": pool.clocks["S2"][:1]},
        trigger_spans={"S2": [pool.resolve("E1").anchor]},
    )
    scope = CheckpointVisibility(cp, pool)
    positive = assertion(quote("S2", "家属希望继续行穿刺"), AVAILABLE, "E1")
    negative = assertion(quote("S2", "故拟全麻下行穿刺。"), UNAVAILABLE, "E1")
    future_suffix = assertion(
        quote("S1", "取得穿刺结果"),
        AVAILABLE,
        quote("S1", "2020年01月04日取得穿刺结果。"),
    )
    held, held_memory = scope.materialize([positive, future_suffix])

    assert held["assertions"][0]["reason"] == (
        "CURRENT_NOTE_REQUIRES_PAIRED_ANSWER_MASK"
    )
    assert held["assertions"][1]["application"] == "REJECTED"

    assert "家属希望继续行穿刺" not in json.dumps(
        held_memory, ensure_ascii=False
    )
    assert "2020年01月04日取得穿刺结果。" not in json.dumps(
        held_memory, ensure_ascii=False
    )
    state, memory = scope.materialize([positive, negative])
    excerpts = [x["text"] for e in memory["evidence"] for x in e["excerpts"]]
    assert (
        state["assertions"][0]["paired_answer_mask"]["anchor"]["exact_quote"]
        == "故拟全麻下行穿刺。"
    )
    assert excerpts == [
        "既往停药，暂缓静脉麻醉下穿刺。",
        "既往完成化疗一程，患者自诉耐受。",
        "家属希望继续行穿刺",
    ]
    assert memory["status"] == "PROVISIONAL_MATERIAL"
    later = CheckpointVisibility(checkpoint("2020-01-03", "CP02"), pool).materialize(
        []
    )[1]
    assert mixed_text in json.dumps(later, ensure_ascii=False)
    assert later["evidence"][1]["evidence"] == memory["evidence"][1]["evidence"]


def test_ev009_failed_narrative_review_keeps_default_evidence_out_of_episode(tmp_path, monkeypatch):
    objective = record("image", "影像 · 测试", "[original_findings]\n已见病灶。",
                       clock("EXAMINED", "2020-01-01 08:30:00"),
                       clock("REPORTED", "2020-01-01 10:00:00"))
    narrative = record("note", "临床文书 · 测试", "既往讨论需补做影像。",
                       clock("CREATED", "2020-01-01 12:00:00"))
    checkpoints = {"CP01": checkpoint("2020-01-02"), "CP02": checkpoint("2020-01-04", "CP02")}
    archive = SimpleNamespace(pool=pool_of(objective, narrative), checkpoints=checkpoints,
                              candidate_statuses=dict.fromkeys(checkpoints, "verified"))
    scope = ObservationScope.parse({"observation_id": "test", "start": "2020-01-01", "end": "2020-01-08"})

    def run_agent(archive, state, *args, **kwargs):
        if state.cp.checkpoint_id == checkpoints["CP01"].checkpoint_id:
            raise RuntimeError("synthetic incomplete review")
        return [], {}

    monkeypatch.setattr(visibility_live, "run_agent", run_agent)
    monkeypatch.setattr(visibility_live, "narrative_selection_handles", lambda *_: ["S2"])
    result = visibility_live.run_case(archive, checkpoints, tmp_path, transport=object(), observation_scope=scope)
    episode = json.loads((tmp_path / "research/episode.json").read_text())
    assert result["CP01"]["agent"] == "FAILED_REVIEW_CANDIDATES_HELD"
    assert result["CP01"]["memory_evidence_records"] > 0
    assert episode["checkpoints"]["CP01"]["reason"] == "VISIBILITY_REVIEW_INCOMPLETE"
    assert "memory_path" not in episode["checkpoints"]["CP01"]
    assert episode["provisional_order"] == ["CP02"]


def test_ev010_fixed_predecessor_is_in_agent_and_materialization_scope(tmp_path, monkeypatch):
    prior = record("late", "临床文书 · 合成", "较早探查见结节。2020-01-05 术后发生感染。",
                   clock("CREATED", "2020-01-02 10:00:00"))
    unrelated = record("other", "临床文书 · 合成", "另外一份文书。",
                       clock("CREATED", "2020-01-05 13:00:00"))
    pool = pool_of(prior, unrelated)
    checkpoints = {label: checkpoint(date, label) for label, date in (
        ("CP01", "2020-01-02"), ("CP02", "2020-01-03"),
    )}
    archive = SimpleNamespace(pool=pool, checkpoints=checkpoints,
                              candidate_statuses=dict.fromkeys(checkpoints, "verified"),
                              anchor_context={"CP02": []})

    def selection(handle, text):
        return {"operation": "SELECT_SOURCE", "source_handle": handle, "reason": "已发生事实",
                "release": [{"quote": text, "reason": "前置活动"}], "withhold": []}

    accepted = {**selection("S1", "较早探查见结节。"),
                "withhold": [{"quote": "2020-01-05 术后发生感染。", "reason": "后续临床事实"}]}
    previous, _ = CheckpointVisibility(checkpoints["CP01"], pool).materialize(
        [accepted], required_selection_handles=["S1"],
    )

    def run_agent(archive, state, transport, out, limits, focus, options, prior_review, **kwargs):
        tools = visibility_live.VisibilitySourceTools(pool, None)
        payload = visibility_live.model_input(archive, state, tools, lambda _: True,
                                              prior_review=prior_review)
        assert payload["review_tasks"]["supplemental_narrative_sources"] == ["S1"]
        assert payload["sources"][0]["text"] == prior.text
        return [], {}

    monkeypatch.setattr(visibility_live, "run_agent", run_agent)
    scope = ObservationScope.parse({"observation_id": "test", "start": "2020-01-01", "end": "2020-01-04"})
    visibility_live.run_case(archive, ["CP02"], tmp_path, transport=object(), observation_scope=scope,
                             predecessor_state=previous)
    state = json.loads((tmp_path / "research/CP02/evidence-state.json").read_text())
    memory = json.loads((tmp_path / "memory/CP02.json").read_text())
    assert state["agent"]["predecessor_checkpoint_id"] == previous["checkpoint_id"]
    assert state["assertions"] == []
    assert [entry["excerpts"] for entry in memory["evidence"]] == [[{"field": "原文", "text": "较早探查见结节。"}]]


@pytest.mark.parametrize("control", [
    "bound_report", "ordinary_cp", "unbound_report", "no_trigger", "date_only",
    "late_acquisition", "report_after_boundary",
])
def test_ev011_boundary_report_selection_requires_a_bound_report_trigger(tmp_path, monkeypatch, control):
    from scripts.cohort_construction.natural_decision_probe.evidence import _documents

    instant = "2021-11-29 19:39:33"
    original = "胰头病灶与门静脉相邻。"
    report = record(
        "report", "影像 · MR", "[original_findings]\n" + original + "\n其余结果不确定。",
        clock("EXAMINED", "2021-11-29 19:40:00" if control == "late_acquisition" else "2021-11-29 10:00:00"),
        clock("REPORTED", "2021-11-29 19:39:34" if control == "report_after_boundary" else instant),
    )
    other = record(
        "other", "影像 · MR", "[original_findings]\n肝内囊性灶。",
        clock("EXAMINED", "2021-11-29 15:00:00"),
        clock("REPORTED", instant),
    )
    pool = pool_of(report, other)
    anchor = pool.resolve(quote("S1", original)).anchor
    cp = checkpoint(
        "2021-11-29" if control == "date_only" else instant,
        anchor_type="DOCUMENTED_EVENT" if control == "ordinary_cp" else "PRECEDING_EVIDENCE",
        boundary_status="DISTINCT",
        time_support=() if control == "unbound_report" else ("S1", "S2"),
        trigger_spans={} if control == "no_trigger" else {"S1": [anchor]},
    )
    archive = SimpleNamespace(
        pool=pool, checkpoints={"CP01": cp}, candidate_statuses={"CP01": "verified"},
        anchor_context={"CP01": [{"role": "trigger", "source_handle": "S1", "quote": original}]},
    )
    expected = control == "bound_report"

    def run_agent(archive, visibility, *_, **kwargs):
        tools = visibility_live.VisibilitySourceTools(pool, None)
        payload = visibility_live.model_input(archive, visibility, tools, lambda _: True)
        assert payload["review_tasks"].get("report_anchor_selection_sources", []) == (["S1"] if expected else [])
        assert payload["sources"][0]["text"] == report.text
        return [
            {"operation": "SELECT_SOURCE", "source_handle": handle, "reason": "病例时间审查",
             "release": [{"quote": text, "reason": "已形成的检查发现"}], "withhold": []}
            for handle, text in (("S1", original), ("S2", "肝内囊性灶。"))
        ], {}

    monkeypatch.setattr(visibility_live, "run_agent", run_agent)
    visibility_live.run_case(archive, ["CP01"], tmp_path, transport=object())
    state = json.loads((tmp_path / "research/CP01/evidence-state.json").read_text())
    accepted, refused = sorted(state["assertions"], key=lambda row: row["assertion"]["source_handle"])
    assert refused["reason"] == "SOURCE_OUTSIDE_SELECTION_SCOPE"
    if expected:
        assert accepted["basis"] == "AGENT_ADJUDICATED_BOUNDARY_REPORT_SELECTION"
        memory = json.loads((tmp_path / "memory/CP01.json").read_text())
        document, = _documents(memory, state, pool.sources).values()
        assert document.sources == (("S1", report.source_id, report.source_version),)
        assert [text for _, _, text in document.passages] == [original]
    else:
        assert accepted["reason"] == "SOURCE_OUTSIDE_SELECTION_SCOPE"
        assert not state["memory_projection"]["provenance"]


@pytest.mark.parametrize("shape", ["assertions", "assertions_and_note", "only_note", "wrong_note_type"])
def test_ev013_visibility_final_preserves_review_and_source_guards(tmp_path, shape):
    quote_text = "术前影像所见。"
    note = record("note", "临床文书 · 合成", quote_text + "手术知情同意书：已签署。",
                  clock("DOCUMENTED_IN_BODY", "2020-01-02 09:00:00"))
    pool = pool_of(note, refs={"E1": quote("S1", note.text)})
    cp = checkpoint("2020-01-02 09:00")
    archive = SimpleNamespace(
        pool=pool, checkpoints={"CP01": cp}, candidate_statuses={"CP01": "verified"},
        anchor_context={"CP01": [{"role": "trigger", "source_handle": "S1", "quote": note.text}]},
    )
    final = {"assertions": [{
        "operation": "SELECT_SOURCE", "source_handle": "S1", "reason": "按时序复核",
        "release": [{"quote": quote_text, "reason": "术前证据"}],
        "withhold": [{"quote": "手术知情同意书：已签署。", "reason": "同期管理答案"}],
    }]}
    if shape == "assertions_and_note":
        final["note"] = "审查完成"
    elif shape == "only_note":
        final = {"note": "审查未完成"}
    elif shape == "wrong_note_type":
        final["note"] = {"operation": "AVAILABLE"}

    class Transport:
        execution = SimpleNamespace(
            max_tool_calls_per_step=16, max_steps_per_turn=2, max_turns_per_agent=2,
            request_input_tokens=100_000,
        )
        meter = SimpleNamespace(measure=lambda *_: 1, record_usage=lambda *_: None)
        wire_messages = staticmethod(GatewayTransport.wire_messages)
        calls = 0

        def complete(self, messages, **_):
            self.calls += 1
            return json.dumps({"final": final}, ensure_ascii=False), {}

    transport = Transport()
    limits = EpisodeBudget(development=True, case_request_cap=None, case_token_cap=None)
    visibility_live.run_case(archive, ["CP01"], tmp_path, transport=transport, limits=limits)
    state = json.loads((tmp_path / "research/CP01/evidence-state.json").read_text())
    memory_path = tmp_path / "memory/CP01.json"
    if shape in {"assertions", "assertions_and_note"}:
        assert transport.calls == 1
        assert state["agent"]["status"] == "COMPLETED"
        assert state["agent"].get("final_explanatory_note_present", False) == (shape == "assertions_and_note")
        memory = json.loads(memory_path.read_text())
        assert [item["excerpts"] for item in memory["evidence"]] == [[{"field": "原文", "text": quote_text}]]
    else:
        assert transport.calls == 2
        assert state["agent"]["status"] == "UNSAFE_VISIBILITY_RESULT"
        assert not memory_path.exists()


def test_ev006_episode_holds_unknown_overlapping_and_empty_candidates():
    scope = ObservationScope.parse(
        {"observation_id": "test", "start": "2020-01-01", "end": "2020-01-07"}
    )
    checkpoints = {
        label: checkpoint(boundary, label)
        for label, boundary in (
            ("CP01", "2020-01-07"),
            ("CP02", None),
            ("CP03", "2020-01-03"),
            ("CP04", "2020-01-03 17:00"),
            ("CP05", "2020-01-04"),
            ("CP06", "2020-01-01"),
            ("CP07", "2020-01-08"),
        )
    }

    def memory(label, **versions):
        return {
            "checkpoint_id": checkpoints[label].checkpoint_id,
            "evidence": [
                {"evidence": key, "version": ver} for key, ver in versions.items()
            ],
        }

    initial, later = (
        memory("CP06", kept="v1", dropped="v1"),
        memory("CP01", kept="v2", added="v1"),
    )
    ep = materialize_episode(
        scope,
        checkpoints,
        dict.fromkeys(checkpoints, "verified"),
        {"CP01": later, "CP05": memory("CP05"), "CP06": initial},
        {},
    )
    assert ep["provisional_order"] == ["CP06", "CP01"]
    rows = ep["checkpoints"]
    assert rows["CP02"]["reason"] == "CP_BOUNDARY_UNKNOWN"
    assert rows["CP03"]["overlapping_or_incomparable"] == ["CP04"]
    assert rows["CP04"]["reason"] == "CP_ORDER_UNRESOLVED"
    assert rows["CP05"]["reason"] == "NO_VISIBLE_EVIDENCE"
    assert rows["CP07"]["status"] == "OUTSIDE_OBSERVATION"
    assert all(
        "memory_path" not in rows[key] for key in ["CP02", "CP03", "CP04", "CP05"]
    )
    assert ep["evidence_comparisons"] == [
        {
            "earlier_checkpoint": "CP06",
            "later_checkpoint": "CP01",
            "added": [{"evidence": "added", "versions": ["v1"]}],
            "revised": [
                {"evidence": "kept", "prior_versions": ["v1"], "versions": ["v2"]}
            ],
            "withdrawn": [{"evidence": "dropped", "prior_versions": ["v1"]}],
        }
    ]


def test_archived_entrypoint_projects_non_construction_source(tmp_path):
    source = record(
        "lab",
        "检验 · 例项",
        "[检验结果值]\n18\n[检验单号]\nINTERNAL123",
        clock("SAMPLED", "2020-01-01 07:00:00"),
        clock("REPORTED", "2020-01-01 10:01:00"),
    )
    sources = [source]
    archive = tmp_path / "archive"
    task = {"input": {"clinical_events": []}}
    artifacts = {
        "ingress_receipt": {
            "patient_alias": PATIENT,
            "delivery_file_sha256": "test",
            "redaction_idempotence": "PASS",
            "deidentification": {"resources_imported": 1},
            "new_body_manifest": source_manifest(sources),
        },
        "sources": [source.model_dump(mode="json")],
        "run_config": {},
        "handle_bindings": {SourceBinding(PATIENT, sources).handle("lab"): "S0001"},
        "cp-construction-input": {"input": task},
        "cp-construction-experiment": {
            "construction_version": "V6",
            "normalization_used": False,
            "ok": True,
            "input_sha256": digest(task),
            "final": {"items": [{"decision_window_end": "2020-01-02"}, {}]},
        },
        "cp-construction-validation": {
            "verified": [{"item_index": 0}, {"item_index": 1}],
            "review_required": [],
            "rejected": [],
        },
    }
    for name, value in artifacts.items():
        save_json(archive / f"{name}.json", value)
    snapshot = {p.name: p.read_bytes() for p in archive.iterdir()}
    output = tmp_path / "dev"
    observation = tmp_path / "scope.json"
    save_json(
        observation,
        {"observation_id": "cohort", "start": "2020-01-01", "end": "2020-01-02"},
    )
    assert (
        main(
            [
                "--archive",
                str(archive),
                "--output",
                str(output),
                "--observation-scope",
                str(observation),
            ]
        )
        == 0
    )
    published = next(output.glob("*/memory/CP01.json"))
    result = published.read_text()
    assert '"text": "18"' in result
    assert "INTERNAL123" not in result
    assert snapshot == {p.name: p.read_bytes() for p in archive.iterdir()}
    run = published.parents[1]
    episode = json.loads((run / "research/episode.json").read_text())
    assert episode["provisional_order"] == ["CP01"]
    assert episode["checkpoints"]["CP01"]["memory_content_sha256"] == digest(
        json.loads(result)
    )
    assert not (run / "memory/CP02.json").exists()
    assert (run / "research/CP02/held-memory.json").is_file()


def test_future_scheduled_plan_is_retained_but_future_outcome_is_withheld():
    """A future scheduled action is historical information; a future outcome is not."""

    plan = "计划于2020-01-05行手术。"
    separator = "既往病史及体格检查未见其他特殊异常。" * 5
    future_outcome = "患者于2020-01-20术后病理提示切缘阳性。"

    note = record(
        "future-plan",
        "临床文书 · 合成",
        "\n".join([plan, separator, future_outcome]),
        clock("DOCUMENTED_IN_BODY", "2020-01-02 08:00:00", "MINUTE"),
        clock("CREATED", "2020-01-02 08:05:00"),
    )

    pool = pool_of(note)
    scope = CheckpointVisibility(checkpoint("2020-01-03"), pool)

    state, memory = scope.materialize([])

    excerpts = [
        excerpt["text"]
        for entry in memory["evidence"]
        for excerpt in entry["excerpts"]
    ]

    assert plan in excerpts
    assert future_outcome not in excerpts

    # The withheld audit must still retain the future outcome.
    withheld_text = [
        note.text[row["start"]:row["end"]]
        for row in state["memory_projection"]["withheld"]
        if "start" in row and "end" in row
    ]
    assert future_outcome in withheld_text


def test_same_source_prior_fact_can_use_construction_trigger_for_paired_answer():
    """The Agent need only quote the prior fact; Construction supplies the CP context."""

    mixed_text = "影像提示门静脉受侵，故暂缓手术，拟行穿刺活检。"
    prior_fact = "影像提示门静脉受侵"
    current_decision = "故暂缓手术，拟行穿刺活检。"

    note = record(
        "mixed",
        "临床文书 · 合成",
        mixed_text,
        clock("DOCUMENTED_IN_BODY", "2020-01-02 09:02:00", "MINUTE"),
        clock("CREATED", "2020-01-02 09:02:30"),
    )

    pool = pool_of(note)

    trigger = pool.resolve(quote("S1", mixed_text)).anchor

    cp = checkpoint(
        "2020-01-02 09:03",
        trigger_records={"S1": pool.clocks["S1"][:1]},
        trigger_spans={"S1": [trigger]},
    )

    scope = CheckpointVisibility(cp, pool)

    # The Agent only cites the exact prior fact, not the entire trigger passage.
    positive = assertion(
        quote("S1", prior_fact),
        AVAILABLE,
        quote("S1", prior_fact),
    )

    # The current management decision must be explicitly masked.
    negative = assertion(
        quote("S1", current_decision),
        UNAVAILABLE,
        quote("S1", current_decision),
    )

    state, memory = scope.materialize([positive, negative])

    positive_receipt = state["assertions"][0]

    assert positive_receipt["application"] == "APPLIED"

    assert (
        positive_receipt["support"][0]["anchor"]["exact_quote"]
        == prior_fact
    )

    assert (
        positive_receipt["paired_answer_mask"]["anchor"]["exact_quote"]
        == current_decision
    )

    excerpts = [
        excerpt["text"]
        for entry in memory["evidence"]
        for excerpt in entry["excerpts"]
    ]

    assert excerpts == [prior_fact]
    assert current_decision not in json.dumps(memory, ensure_ascii=False)


def test_delayed_report_candidates_require_pre_cp_acquisition_and_post_cp_report():
    """Only exams acquired before CP but reported after CP enter the candidate set."""

    delayed = record(
        "delayed",
        "影像 · 测试",
        "[original_findings]\n动脉A相邻。",
        clock("EXAMINED", "2020-01-01 07:00:00"),
        clock("REPORTED", "2020-01-03 10:00:00"),
    )

    acquired_after = record(
        "acquired-after",
        "影像 · 测试",
        "[original_findings]\n动脉B相邻。",
        clock("EXAMINED", "2020-01-03 07:00:00"),
        clock("REPORTED", "2020-01-04 10:00:00"),
    )

    reported_before = record(
        "reported-before",
        "影像 · 测试",
        "[original_findings]\n动脉C相邻。",
        clock("EXAMINED", "2020-01-01 07:00:00"),
        clock("REPORTED", "2020-01-01 10:00:00"),
    )

    pool = pool_of(delayed, acquired_after, reported_before)

    scope = CheckpointVisibility(
        checkpoint("2020-01-02"),
        pool,
    )

    assert scope.defaults["S1"].status == UNRESOLVED
    assert scope.defaults["S2"].status == "UNAVAILABLE"
    assert scope.defaults["S3"].status == AVAILABLE

    assert scope.delayed_report_candidates() == ["S1"]


def test_ev_future_plan_marker_does_not_release_adjacent_future_outcome():
    from pancreatic_agent.episode_construction import evidence_visibility

    cp = checkpoint("2020-01-02")

    text = (
        "计划于2020年01月05日行手术。"
        "患者于2020年01月20日术后病理提示切缘阳性。"
    )

    assert not evidence_visibility.projection_safe(text, cp)


def test_ess_time_003_dotted_dates_bound_default_narrative_excerpts():
    earlier = "2020.01.02 08:00 记录了入院时查体。"
    later = "2020.01.02 15:00 确认了新的体征。"
    plan = "拟于2020.01.03 09:00复查。"
    pool = pool_of(record(
        "note", "临床文书 · 合成", "\n".join((earlier, later, plan)),
        clock("CREATED", "2020-01-02 09:01:00"),
    ))
    initial, _ = CheckpointVisibility(checkpoint("2020-01-02T11:00"), pool).materialize_memory({})
    assert [x["text"] for x in initial["evidence"][0]["excerpts"]] == [earlier, plan]

    following, _ = CheckpointVisibility(checkpoint("2020-01-02T16:00"), pool).materialize_memory({})
    assert [x["text"] for x in following["evidence"][0]["excerpts"]] == [earlier, later, plan]


def test_ev007_binding_repairs_nested_assertion_and_preserves_exact_projection():
    body = "[original_findings]\n合成部位邻近动脉。\n[original_impression]\n性质待定。"
    witness = "阅片后记录了合成部位和可能的相邻结构。"
    pool = pool_of(
        record(
            "late-report", "影像 · 合成", body,
            clock("EXAMINED", "2020-01-01 10:00:00"),
            clock("REPORTED", "2020-01-04 10:00:00"),
        ),
        record(
            "prior-use", "临床文书 · 合成", witness,
            clock("CREATED", "2020-01-01 11:00:00"),
        ),
    )
    scope = CheckpointVisibility(checkpoint("2020-01-03"), pool)
    canonical = {
        **assertion(quote("S1", "合成部位邻近动脉。"), AVAILABLE, quote("S2", witness)),
        "note": "仅供审计的说明。",
    }
    action = {
        key: canonical[key] for key in ("operation", "supported_by", "reason")
    }
    nested = {
        "evidence": {**canonical["evidence"], **action},
        "note": canonical["note"],
    }
    original = json.loads(json.dumps(nested))
    state, memory = scope.materialize([nested])
    [receipt] = state["assertions"]
    assert receipt["assertion"] == nested == original
    assert receipt["normalized_assertion"] == canonical
    assert receipt["normalization"] == {
        "issue_id": "EV-007",
        "status": "REPAIRED",
        "from": "evidence",
        "moved_fields": ["operation", "reason", "supported_by"],
    }
    assert receipt["application"] == "SUPPORTED_BY_VISIBLE_WITNESS"
    assert memory == scope.materialize([canonical])[1]
    assert [entry["excerpts"] for entry in memory["evidence"]] == [[{"field": "原文", "text": witness}]]


def test_ev007_conflicting_and_incomplete_nesting_only_rejects_affected_assertions():
    body = "已记录的合成事实。"
    scope = CheckpointVisibility(
        checkpoint("2020-01-03"),
        pool_of(record(
            "note", "临床文书 · 合成", body, clock("CREATED", "2020-01-01 12:00:00")
        )),
    )
    citation = quote("S1", body)
    action = {"operation": AVAILABLE, "supported_by": [citation], "reason": "合成对照"}
    conflict = {"evidence": {**citation, **action}, "operation": UNAVAILABLE}
    missing = {"evidence": {**citation, "operation": AVAILABLE, "reason": "没有支持字段"}}
    empty = {"evidence": {**citation, **action, "supported_by": []}}
    altered = {"evidence": {**citation, **action, "quote": "不存在的原文。"}}
    valid = assertion(citation, UNAVAILABLE, citation)

    state, memory = scope.materialize([conflict, missing, empty, altered, valid])
    assert [(row["application"], row.get("reason")) for row in state["assertions"]] == [
        ("REJECTED", "AMBIGUOUS_NESTED_ASSERTION_FIELDS"),
        ("REJECTED", "AMBIGUOUS_NESTED_ASSERTION_FIELDS"),
        ("REJECTED", "INCOMPLETE_NESTED_ASSERTION_FIELDS"),
        ("REJECTED", "DEEP-B08: exact quote missing"),
        ("APPLIED", None),
    ]
    assert all("normalization" not in row for row in state["assertions"][:3])
    assert (
        state["assertions"][3]["normalized_assertion"]["evidence"]["quote"]
        == altered["evidence"]["quote"]
    )
    assert memory == scope.materialize([valid])[1]


def test_ev008_recovers_report_when_only_reason_is_nested():
    raw = "[original_findings]\n合成部位邻近动脉。\n[original_impression]\n性质待定。"
    witness = "较早记录记载已阅片，发现合成部位邻近动脉。"
    pool = pool_of(
        record("report", "影像 · 合成", raw, clock("EXAMINED", "2020-01-01 09:00:00"),
               clock("REPORTED", "2020-01-04 10:00:00")),
        record("witness", "临床文书 · 合成", witness, clock("CREATED", "2020-01-01 11:00:00")),
    )
    scope = CheckpointVisibility(checkpoint("2020-01-03"), pool)
    regular = assertion(quote("S1", "合成部位邻近动脉。"), AVAILABLE, quote("S2", witness))
    mixed = {**regular, "evidence": {**regular["evidence"], "reason": regular["reason"]}}
    del mixed["reason"]
    conflict = {**mixed, "reason": "第二份解释"}
    state, memory = scope.materialize([mixed, conflict])
    moved, rejected = state["assertions"]
    assert moved["assertion"] == mixed and moved["normalized_assertion"] == regular
    assert moved["normalization"]["issue_id"] == "EV-008" and moved["application"] == "SUPPORTED_BY_VISIBLE_WITNESS"
    assert rejected["reason"] == "AMBIGUOUS_NESTED_ASSERTION_FIELDS"
    assert memory == scope.materialize([regular])[1]
    assert [entry["excerpts"] for entry in memory["evidence"]] == [[{"field": "原文", "text": witness}]]


def test_ess_time_001_conservative_clocks_and_the_bound_report_trigger():
    examined = clock("EXAMINED", "2020-01-02T09:00:00")
    issued = clock("REPORTED", "2020-01-02T10:00:00", "MINUTE")
    sources = pool_of(
        record("trigger", "影像 · 合成", "[original_impression]\n关键发现甲", examined, issued),
        record("other", "影像 · 合成", "[original_impression]\n同分钟另一个结果", examined, issued),
        record("late", "影像 · 合成", "[original_impression]\n晚报告结果",
               examined, clock("REPORTED", "2020-01-02T11:00:00")),
        record("unissued", "影像 · 合成", "[original_impression]\n报告时钟未知的结果", examined),
        record("backdated", "临床文书 · 病程", "较早正文所述病史。",
               clock("DOCUMENTED_IN_BODY", "2020-01-01T09:00:00"),
               clock("CREATED", "2020-01-02T11:15:00")),
        record("same-day", "临床文书 · 病程", "形成日内的先后未知。",
               clock("CREATED", "2020-01-02", "DAY")),
    )
    trigger = sources.resolve(quote("S1", "关键发现甲")).anchor
    cp = checkpoint("2020-01-02T10:00", anchor_type="PRECEDING_EVIDENCE",
                    boundary_status="DISTINCT", time_support=("S1",), trigger_spans={"S1": [trigger]})
    visibility = CheckpointVisibility(cp, sources)
    state, memory = visibility.materialize([
        assertion(quote("S3", "晚报告结果"), AVAILABLE, quote("S2", "同分钟另一个结果")),
        {"operation": "SELECT_SOURCE", "source_handle": "S1", "reason": "与当前复评直接绑定",
         "release": [{"quote": "关键发现甲", "reason": "报告形成时可用"}]},
    ], required_selection_handles=visibility.report_anchor_selection_handles())
    assert visibility.report_anchor_selection_handles() == ["S1"]
    assert set(visibility.delayed_report_candidates()) == {"S1", "S2", "S3", "S4"}
    assert state["assertions"][0]["application"] == "UNRESOLVED"
    assert visibility.defaults["S1"].status == visibility.defaults["S2"].status == UNRESOLVED
    assert visibility.defaults["S4"].status == UNRESOLVED
    assert visibility.defaults["S3"].reason == "REPORT_AFTER_CP_FINDING_AVAILABILITY_UNKNOWN"
    assert visibility.defaults["S5"].reason == "NARRATIVE_FORMED_AFTER_CP"
    assert visibility.defaults["S6"].status == UNRESOLVED
    assert [entry["excerpts"] for entry in memory["evidence"]] == [[{"field": "原文", "text": "关键发现甲"}]]

    _, current = CheckpointVisibility(checkpoint("2020-01-03"), sources).materialize([])
    assert "较早正文所述病史。" in json.dumps(current, ensure_ascii=False)
    assert "报告时钟未知的结果" not in json.dumps(current, ensure_ascii=False)


@pytest.mark.parametrize("kind", ["主治医师查房记录", "转出记录", "术前讨论", "术前小结"])
def test_ess_leak_002_masks_current_plan_and_filters_only_two_document_types(kind):
    fact = "患者已表达顾虑。"
    answer = "若家属同意，拟行方案甲。"
    historical = "既往检查提示合成发现。"
    pool = pool_of(
        record("mixed", f"临床文书 · {kind}", fact + "\n" + answer, clock("CREATED", "2020-01-02T09:57:00")),
        record("note", "临床文书 · 综合", historical, clock("CREATED", "2020-01-01T14:00:00")),
    )
    scope = CheckpointVisibility(checkpoint("2020-01-02T10:00"), pool)
    mask = {"operation": "SELECT_SOURCE", "source_handle": "S1", "use_default": True,
            "withhold": [{"quote": answer, "reason": "本次目标答复"}], "reason": "分开事实和判断"}
    state, memory = scope.materialize([mask], required_selection_handles=["S1"] if not scope.excluded_documents else [])
    wire = json.dumps(memory, ensure_ascii=False)
    assert (fact in wire) == (kind in {"主治医师查房记录", "转出记录"})
    assert historical in wire and answer not in wire
    assert state["assertions"][0]["application"] == ("UNRESOLVED" if scope.excluded_documents else "APPLIED")


@pytest.mark.parametrize(("scenario", "support_type", "acquired", "earlier_has_finding"), [
    ("T1", "临床文书 · 查房记录", "2020-01-01T09:00:00", True),
    ("T2", "临床文书 · 病程记录", "2020-01-01T09:00:00", False),
    ("T3", "临床文书 · 病程记录", "2020-01-04T09:00:00", False),
    ("T4", "影像 · MRI", "2020-01-01T09:00:00", True),
    ("T5", "临床文书 · 病程记录", "2020-01-01T09:00:00", True),
    ("T6", "临床文书 · 病程记录", "2020-01-01T09:00:00", True),
    ("T7", "临床文书 · 术前小结", "2020-01-01T09:00:00", True),
])
def test_track_a_late_result_preserves_only_earlier_available_original(
    scenario, support_type, acquired, earlier_has_finding,
):
    original = "肿块邻近动脉。"
    later_only = "动脉接触范围160°，另见肝病灶。"
    earlier = original if earlier_has_finding else "已完成增强检查，报告待回。"
    if support_type.startswith("影像"):
        body = "[original_findings]\n" + earlier
        clocks = (clock("EXAMINED", acquired), clock("REPORTED", "2020-01-01T12:00:00"))
    else:
        body = earlier
        clocks = (clock("CREATED", "2020-01-01T12:00:00"),)
    report_text = "[original_impression]\n" + original + later_only
    pool = pool_of(
        record("prior", support_type, body, *clocks),
        record("formal", "影像 · CT", report_text, clock("EXAMINED", acquired),
               clock("REPORTED", "2020-01-04T10:00:00")),
    )
    cp = CheckpointVisibility(checkpoint("2020-01-02T10:00:00"), pool)
    assertions = [
        assertion(quote("S2", original if scenario != "T5" else later_only),
                  AVAILABLE, quote("S1", earlier), shared_finding=original),
    ] if earlier_has_finding else []
    state, memory = cp.materialize(assertions)
    wire = json.dumps(memory, ensure_ascii=False)
    assert cp.delayed_report_candidates() == ([] if scenario == "T3" else ["S2"])
    assert later_only not in wire and pool.evidence_ids["S2"] not in wire
    assert (original in wire) == (earlier_has_finding and scenario != "T7")
    if scenario == "T7":
        assert state["assertions"][0]["application"] == "UNRESOLVED"
    elif assertions:
        assert state["assertions"][0]["released_witnesses"][0]["source_handle"] == "S1"
    if scenario == "T6":
        _, later = CheckpointVisibility(checkpoint("2020-01-05T10:00:00", "CP02"), pool).materialize(
            [], previous_state=state,
        )
        assert {entry["evidence"] for entry in later["evidence"]} == set(pool.evidence_ids.values())
        assert later_only in json.dumps(later, ensure_ascii=False)


def test_track_a_bound_late_entry_releases_only_prior_clause_and_keeps_it_in_history():
    examined = "查房先核对了既往上腹部症状。"
    fact = "复核既有影像见血管受累。"
    decision = "本次决定改行观察。"
    other = "次日复核有额外发现。"
    note = record("note", "临床文书 · 查房记录", examined + fact + decision + other,
                  clock("DOCUMENTED_IN_BODY", "2020-01-02T09:00:00", "MINUTE"),
                  clock("CREATED", "2020-01-03T12:00:00"))
    pool = pool_of(note)
    bound = pool.resolve(quote("S1", fact + decision)).anchor
    cp = checkpoint("2020-01-02T09:00", anchor_type="CONTEMPORANEOUS_DOCUMENT",
                    time_support=("S1",), trigger_spans={"S1": [bound]})
    choice = {"operation": "SELECT_SOURCE", "source_handle": "S1", "reason": "临床用证先于决定",
              "release": [{"quote": examined, "reason": "查房先核实的症状"},
                          {"quote": fact, "reason": "前置阅片"},
                          {"quote": other, "reason": "故意加入后续发现"}],
              "withhold": [{"quote": decision, "reason": "当前答案"}]}
    scoped = CheckpointVisibility(cp, pool)
    state, memory = scoped.materialize([choice], required_selection_handles=["S1"])
    text = json.dumps(memory, ensure_ascii=False)
    assert examined in text and fact in text and decision not in text and other not in text
    assert state["assertions"][0]["application"] == "PARTIAL"
    assert not state["unavailable"][0:1] or all(not row.get("memory_ranges") for row in state["unavailable"])
    _, ordinary = CheckpointVisibility(checkpoint("2020-01-02T09:00"), pool).materialize(
        [choice], required_selection_handles=["S1"],
    )
    assert not ordinary["evidence"]
    _, later = CheckpointVisibility(checkpoint("2020-01-02T10:00", "CP02"), pool).materialize([], previous_state=state)
    assert later["evidence"] == memory["evidence"]


@pytest.mark.parametrize("unbound", [True, False])
def test_track_a_repair_cannot_use_another_mask_as_proof(tmp_path, monkeypatch, unbound):
    timestamp = clock("CREATED", "2020-01-01 10:00:00")
    protected = record("a", "临床文书 · 合成", "第一处目标答案。第二处目标答案。已确认既往记录。", timestamp)
    corroborating = record("b", "临床文书 · 合成", "另一份需遮蔽的答案。原始依据。", timestamp)
    independent = record("c", "临床文书 · 合成", "独立且已经许可的患者资料。", timestamp)
    cp = checkpoint("2020-01-03")
    monkeypatch.setattr(visibility_live, "narrative_selection_handles", lambda *_: [])
    archive = SimpleNamespace(pool=pool_of(protected, corroborating, independent),
                              checkpoints={"CP01": cp}, candidate_statuses={"CP01": "verified"})
    scope = ObservationScope.parse({"observation_id": "test", "start": "2020-01-01", "end": "2020-01-08"})
    basis = quote("S2", "原始依据。")
    missing = quote("UNKNOWN" if unbound else "S1", "第一处目标答案。")
    second = quote("S2" if unbound else "S1", "另一份需遮蔽的答案。" if unbound else "第二处目标答案。")
    independent_pass = assertion(quote("S3", independent.text), AVAILABLE, basis)
    first = [assertion(missing, UNAVAILABLE, basis), assertion(second, UNAVAILABLE), independent_pass]
    if not unbound:
        first[0]["supported_by"] = []
    patch = [
        assertion(second, UNAVAILABLE, basis),
        assertion("S3", UNAVAILABLE, basis),
    ]
    replies = iter([first, patch])
    monkeypatch.setattr(visibility_live, "run_agent", lambda *args, **kwargs: (next(replies), {}))
    result = visibility_live.run_case(archive, ["CP01"], tmp_path, transport=object(), observation_scope=scope)
    repair = json.loads((tmp_path / "research/CP01/automatic-repair.json").read_text())
    assert repair["status"] == "ISSUES_REMAIN"
    assert any(row["operation"] == UNAVAILABLE for row in repair["remaining_issues"])
    state = json.loads((tmp_path / "research/CP01/evidence-state.json").read_text())
    assert independent_pass in [row["assertion"] for row in state["assertions"]]
    assert patch[1] not in [row["assertion"] for row in state["assertions"]]
    episode = json.loads((tmp_path / "research/episode.json").read_text())
    if unbound:
        assert result["CP01"]["agent"] == "UNSAFE_VISIBILITY_RESULT"
        assert episode["provisional_order"] == []
        assert not (tmp_path / "memory/CP01.json").exists()
    else:
        assert result["CP01"]["agent"] == "COMPLETED_WITH_SELECTION_ISSUES"
        assert episode["provisional_order"] == ["CP01"]
        memory = (tmp_path / "memory/CP01.json").read_text()
        assert independent.text in memory
        assert "第一处目标答案。" not in memory and "第二处目标答案。" not in memory
        assert "已确认既往记录。" in memory


def test_track_a_repair_keeps_bound_siblings_after_page_read(tmp_path, monkeypatch):
    source = record("note", "临床文书 · 合成", "继续原治疗。目标管理答案。",
                    clock("CREATED", "2020-01-01 10:00:00"))
    cp = checkpoint("2020-01-03")
    monkeypatch.setattr(visibility_live, "narrative_selection_handles", lambda *_: [])
    archive = SimpleNamespace(pool=pool_of(source), checkpoints={"CP01": cp},
                              candidate_statuses={"CP01": "verified"})
    mask = assertion(quote("S1", "目标管理答案。"), UNAVAILABLE, quote("S1", "继续原治疗。"))
    calls = []

    def agent(*args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise visibility_live.VisibilityLocalValidationError(
                [{"operation": "READ_SOURCE", "source_handle": "S1",
                  "reason": "VISIBILITY_REQUIRED_SOURCE_PAGES_UNREAD"}], [mask], {},
            )
        return [], {}

    monkeypatch.setattr(visibility_live, "run_agent", agent)
    visibility_live.run_case(archive, ["CP01"], tmp_path, transport=object())
    assert len(calls) == 2
    memory = (tmp_path / "memory/CP01.json").read_text()
    assert "继续原治疗。" in memory and "目标管理答案。" not in memory


@pytest.mark.parametrize(("start", "end", "relation", "eligible"), [
    (None, "2020-01-01 11:00:00", "BEFORE", True),
    ("2020-01-01 11:00:00", "2020-01-03 11:00:00", "OVERLAP", True),
    (None, "unknown", "UNKNOWN", False),
    (None, "2020-01-03 11:00:00", "OVERLAP", True),
])
def test_track_a_semantic_delivery_span_describes_relation_without_a_new_gate(start, end, relation, eligible):
    from pancreatic_agent.episode_construction.episode_materialization import episode_candidates

    cp = checkpoint(end, window_start=start, anchor_type="RELATIVE_INTERVAL")
    scope = ObservationScope.parse({"observation_id": "delivery-span", "start": "2020-01-02", "end": "2020-01-04"})
    rows, order = episode_candidates(
        scope, {"CP01": cp}, {"CP01": "verified"}, semantic={"CP01": {"predecessor_cp": None}},
    )
    row = rows["CP01"]
    assert row["observation_relation"] == relation
    assert order == (["CP01"] if eligible else [])
    if not eligible:
        assert row["reason"] == "CP_BOUNDARY_UNKNOWN"


def test_track_a_low_cellularity_is_an_original_finding_with_a_report_clock():
    finding = "标本细胞量少，未能明确诊断。"
    pathology = record(
        "sample", "病理 · 细胞学", f"[病理诊断]\n{finding}",
        clock("SAMPLED", "2020-01-01 09:00:00"), clock("REPORTED", "2020-01-02 09:00:00"),
    )
    pool = pool_of(pathology)
    early = CheckpointVisibility(checkpoint("2020-01-01T12:00:00"), pool).materialize([])[1]
    final = CheckpointVisibility(checkpoint("2020-01-02T12:00:00"), pool).materialize([])[1]
    assert not early["evidence"]
    assert final["evidence"][0]["excerpts"] == [{"field": "病理诊断", "text": finding}]
