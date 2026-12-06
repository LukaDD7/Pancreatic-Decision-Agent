"""Regression controls for the provisional visibility and Memory handoff."""

import json
from dataclasses import replace
from hashlib import sha256

import pytest

from pancreatic_agent.episode_construction.binding import BindingError, SourceBinding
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
    save_json,
    source_manifest,
)
from pancreatic_agent.episode_construction.runtime import SourceRecord, digest
from pancreatic_agent.episode_construction.visibility_live import main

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


def test_ev001_late_report_scope_reaches_memory_without_audit_or_unverified_details():
    report = record(
        "report",
        "影像 · 测试",
        "[original_findings]\n动脉A相邻180°。\n未见肝内病灶。",
        clock("EXAMINED", "2020-01-01 10:00:00"),
        clock("REPORTED", "2020-01-02 16:05:00"),
    )
    note = record(
        "note",
        "临床文书 · 测试",
        "阅片提示动脉A相邻，取消手术。后来发现复发。",
        clock("DOCUMENTED_IN_BODY", "2020-01-02 08:10:00", "MINUTE"),
        clock("CREATED", "2020-01-03 09:11:00"),
    )
    use = quote("S2", "阅片提示动脉A相邻")
    pool = pool_of(report, note, refs={"E1": quote("S1", "动脉A相邻")})
    cp = checkpoint(
        "2020-01-02",
        trigger_records={"S2": pool.clocks["S2"][:1]},
        trigger_spans={"S2": [pool.resolve(use).anchor]},
    )
    scope = CheckpointVisibility(cp, pool)
    assert scope.defaults["S1"].status == UNRESOLVED
    assert scope.defaults["S2"].status == UNRESOLVED
    state, memory = scope.materialize(
        [
            assertion(
                "S1", AVAILABLE, use
            ),  # A cross-source witness only covers the quoted finding.
            assertion("E1", AVAILABLE, use, shared_finding="动脉A"),
            assertion("E1", AVAILABLE, quote("S2", "后来发现复发")),
            assertion("E999", AVAILABLE, use),
            assertion(
                quote("S1", "动脉A相邻180°"), AVAILABLE, use, shared_finding="动脉A"
            ),
        ]
    )
    assert [entry["application"] for entry in state["assertions"]] == [
        "REJECTED",
        "APPLIED",
        "REJECTED",
        "REJECTED",
        "REJECTED",
    ]
    support = state["assertions"][1]["matching_support"][0]
    assert support["clock_index"] == 0
    assert support["acquisition_to_use_seconds"] == [
        {"clock_index": 0, "min": 79799, "max": 79860}
    ]
    assert state["available"][0]["anchor"]["exact_quote"] == "动脉A相邻"
    assert state["available"][0]["memory_released"]
    assert state["decision_boundary"]["precision"] == "DAY"
    assert memory["evidence"][0]["excerpts"] == [
        {"field": "original_findings", "text": "动脉A相邻"}
    ]
    assert "取消手术" not in json.dumps(memory, ensure_ascii=False)
    assert (
        state["assertions"][-1]["reason"] == "WITNESS_DOES_NOT_IDENTIFY_SCOPED_FINDING"
    )
    later = CheckpointVisibility(checkpoint("2020-01-04", "CP02"), pool).materialize(
        []
    )[1]
    changes = evidence_changes(memory, later)
    assert changes["revised"] == [
        {
            "evidence": memory["evidence"][0]["evidence"],
            "prior_versions": [memory["evidence"][0]["version"]],
            "versions": [later["evidence"][0]["version"]],
        }
    ]

    scoped, _ = scope.materialize(
        [
            assertion(quote("S1", "动脉A相邻180°。\n未见肝内病灶。"), AVAILABLE, use),
            assertion("E1", AVAILABLE, use, shared_finding="动脉A"),
        ],
        allowed_target_refs={"E1"},
    )
    assert scoped["assertions"][0]["reason"] == "ASSERTION_OUTSIDE_SCOPED_REVIEW"
    assert scoped["assertions"][1]["application"] == "APPLIED"
    negative, _ = scope.materialize([assertion("E1", UNAVAILABLE, "S2")])
    assert (
        negative["assertions"][0]["reason"]
        == "UNAVAILABLE_OVERRIDE_REQUIRES_QUOTED_BASIS"
    )

    # Same calendar day, different CP: the next decision's use is not a witness here.
    earlier = CheckpointVisibility(checkpoint("2020-01-02", "CP00"), pool)
    pre, _ = earlier.materialize([assertion("E1", AVAILABLE, use)])
    assert pre["assertions"][0]["reason"] == "NO_TIMELY_CROSS_SOURCE_QUOTATION"
    assert pool.sources["S1"].availability.status == "UNKNOWN"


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
    assert state["unresolved"][0]["source_handle"] == "S3"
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


def test_ev004_matching_late_result_needs_same_exam_among_prior_alternatives():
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
        "[original_findings]\n动脉A相邻。",
        clock("EXAMINED", "2020-01-02 07:00:00"),
        clock("REPORTED", "2020-01-04 10:00:00"),
    )
    note = record(
        "note",
        "临床文书 · 合成",
        "阅片见动脉A相邻。\n2020-01-02所摄片见动脉A相邻。",
        clock("DOCUMENTED_IN_BODY", "2020-01-02 09:07:00", "MINUTE"),
        clock("CREATED", "2020-01-02 12:00:00"),
    )
    pool = pool_of(prior, delayed, note)
    scope = CheckpointVisibility(checkpoint("2020-01-03"), pool)
    target = quote("S2", "动脉A相邻")
    state, memory = scope.materialize(
        [
            assertion(
                target,
                AVAILABLE,
                quote("S3", "阅片见动脉A相邻"),
                shared_finding="动脉A",
            ),
            assertion(
                target,
                AVAILABLE,
                quote("S3", "2020-01-02所摄片见动脉A相邻"),
                shared_finding="动脉A",
            ),
        ]
    )
    assert state["assertions"][0]["reason"] == "COMPETING_EXAM_OR_RESULT"
    assert state["assertions"][0]["competing_source_handles"] == ["S1"]
    assert state["assertions"][1]["application"] == "APPLIED"
    assert any(
        e["excerpts"] == [{"field": "original_findings", "text": "动脉A相邻"}]
        for e in memory["evidence"]
    )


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
    assert held["assertions"][0]["reason"] == "CURRENT_NOTE_REQUIRES_PAIRED_ANSWER_MASK"
    assert held["assertions"][1]["application"] == "REJECTED"
    assert "家属希望继续行穿刺" not in json.dumps(held_memory, ensure_ascii=False)
    assert "取得穿刺结果" not in json.dumps(held_memory, ensure_ascii=False)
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
