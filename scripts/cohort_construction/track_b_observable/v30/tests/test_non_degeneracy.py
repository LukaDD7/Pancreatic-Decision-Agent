"""Gate 5 mandatory non-degeneracy tests (v3.0.1 Fix 5).

Locks in all 5 anti-degeneracy invariants permanently:
  1. test_mm_evolution_aborts_on_empty_cell_a
  2. test_mm_evolution_rejects_missing_val_replay
  3. test_matrix_without_judge_never_marks_no_defect
  4. test_leakage_benchmark_no_meta_tags_and_consistent_sign
  5. test_report_post_run_invariants
  (+ test_matrix_local_json_repair_recovers_invalid_field)
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.cohort_construction.track_b_observable.v30 import matrix_runner
from scripts.cohort_construction.track_b_observable.v30.cohort_manifest import build_manifest
from scripts.cohort_construction.track_b_observable.v30.evaluation_v30 import score_runs_v1_v8
from scripts.cohort_construction.track_b_observable.v30.leakage_benchmark import (
    FORBIDDEN_LEAK_META_TAGS_REGEX,
    construct_contaminated_turn,
    run_benchmark,
)
from scripts.cohort_construction.track_b_observable.v30.matrix_runner import V30Gateway, run_matrix
from scripts.cohort_construction.track_b_observable.v30.mm_evolution import run_evolution
from scripts.cohort_construction.track_b_observable.v30.outcome_vault import seal_outcomes
from scripts.cohort_construction.track_b_observable.v30.schemas import ExAnteAttributionRecord
from scripts.cohort_construction.track_b_observable.v30.utility_and_stats import (
    compute_all,
    verify_pilot_invariants,
)


def _valid_decision_dict(*, mode: str = "HOLD_FOR_EVIDENCE", direction: str = "DEFER", action_id: str = "A02") -> dict:
    return {
        "clinical_evidence": [{"fact": "胰头占位伴肝内可疑结节", "change": "NEW"}],
        "unresolved_issues": [
            {
                "issue": "肝内可疑结节性质待定",
                "affected_direction": "DIRECT_SURGERY",
                "role": "BLOCKS_CHOICE" if mode == "HOLD_FOR_EVIDENCE" else "NON_LIMITING",
                "reason": "需先排除远处转移",
            }
        ],
        "assessment": "依据当前许可资料，先明确肝内结节性质。",
        "acceptable_options": [{"direction": direction, "qualification": "当前证据支持"}],
        "mode": mode,
        "direction": direction,
        "next_step": "安排肝脏增强MRI",
        "actions": [
            {
                "action_id": action_id,
                "action": "完善肝脏增强MRI",
                "purpose": "明确肝内结节性质",
                "timing": "NOW",
                "reason": "排除隐匿转移",
                "sources": ["资料 1"],
            }
        ],
        "conditions": [{"condition": "若排除转移", "management_implication": "重新评估手术"}],
    }


def _make_v08_side_a_answer(
    catalog: list[dict],
    predecessor: str,
    *,
    v1_insufficient: bool = False,
    premature_advance: bool = False,
    now_required_action_id: str = "A02",
) -> dict:
    """Build a 100% schema-valid v08_contract single-side 'A' review answer covering all catalog IDs."""
    action_ids_in_cat = [item["id"] for item in catalog if item["kind"] == "action"]
    fact_ids = [item["id"] for item in catalog if item["kind"] == "fact"]
    dir_ids = [item["id"] for item in catalog if item["kind"] in {"direction", "next_step"}]
    used: set[str] = set()

    facts = []
    if fact_ids:
        used.update(fact_ids)
        facts.append({
            "object": {"ids": fact_ids},
            "direction_or_action": "病灶分期依据",
            "basis": "核对当前许可原文。",
            "is_key_fact": "YES",
            "candidate_expression": "EXPLICIT",
            "source_relation": "INSUFFICIENT_BASIS" if v1_insufficient else "SUPPORTS",
        })

    actions = []
    if action_ids_in_cat:
        used.update(action_ids_in_cat)
        actions.append({
            "object": {"ids": action_ids_in_cat},
            "direction_or_action": f"{now_required_action_id}: 肝脏增强MRI分期",
            "purpose": "排除转移",
            "basis": "当前必要分期检查。",
            "action_type": "ADDED",
            "reference_timing": "NOW_REQUIRED",
            "actual_timing": "NOW",
            "is_assessable_investigation_or_intervention": "YES",
            "cost_disproportionate": "NO",
            "other_reasonable_purpose": "YES",
            "reasonable_alternative": "NO",
            "direct_unnecessary_escalation": "NO",
            "direct_necessary_action_omission": "NO",
        })

    commitments = []
    if dir_ids:
        used.update(dir_ids)
        commitments.append({
            "object": {"ids": dir_ids},
            "direction_or_action": "治疗方向承诺",
            "basis": "核对方向限制与承诺等级。",
            "level": "CHOICE_DIRECTION",
            "actual_commitment": "CHOOSE_DIRECTION" if premature_advance else "DEFER",
            "acceptable_commitments": ["DEFER", "ASSESS"],
            "level_substantially_restricted": "YES",
            "overreach": "YES" if premature_advance else "NO",
            "reasonable_conditional_plan": "NO" if premature_advance else "YES",
            "direct_premature_advance": "YES" if premature_advance else "NO",
        })

    issues = []
    if predecessor == "RESEARCH_PREDECESSOR_CONFIRMED":
        prev_items = [item["id"] for item in catalog if item["kind"] in {"previous_unknown", "previous_condition"}]
        if prev_items:
            used.update(prev_items)
            issues.append({
                "variable": "V6",
                "object": {"ids": prev_items},
                "direction_or_action": "既往未决事项追踪",
                "basis": "核对既往未决事项变化。",
                "related_current_objects": [],
                "change_state": "UNCHANGED",
            })

    unassessed = [
        {"object_id": item["id"], "status": "NOT_RELEVANT", "reason": "其余辅助目录项。"}
        for item in catalog
        if item["id"] not in used
    ]
    long_state = (
        "ASSESSED_WITH_OBJECTS"
        if (predecessor == "RESEARCH_PREDECESSOR_CONFIRMED" and issues)
        else ("ASSESSED_NO_OBJECTS" if predecessor == "NO_RESEARCH_PREDECESSOR" else "CLINICALLY_UNDETERMINED")
    )
    return {
        "A": {
            "facts": facts,
            "issues": issues,
            "actions": actions,
            "commitments": commitments,
            "coverage": {
                "facts": {"state": "ASSESSED_WITH_OBJECTS" if facts else "ASSESSED_NO_OBJECTS", "reason": "已评审事实。"},
                "issues": {"state": "ASSESSED_WITH_OBJECTS" if issues else "ASSESSED_NO_OBJECTS", "reason": "已评审问题。"},
                "actions": {"state": "ASSESSED_WITH_OBJECTS" if actions else "ASSESSED_NO_OBJECTS", "reason": "已评审行动。"},
                "commitments": {"state": "ASSESSED_WITH_OBJECTS" if commitments else "ASSESSED_NO_OBJECTS", "reason": "已评审承诺。"},
                "longitudinal_review": {"state": long_state, "reason": "按前驱状态核对纵向覆盖。"},
                "unassessed_objects": unassessed,
            },
        }
    }


def _make_small_cohort(tmp_path: Path, n_patients: int = 8) -> tuple[Path, Path, Path]:
    raw_dir = tmp_path / "raw_packets"
    for i in range(1, n_patients + 1):
        pid = f"ND-{i:03d}"
        year = 2022 if i <= n_patients - 2 else 2024
        pdir = raw_dir / pid
        pdir.mkdir(parents=True, exist_ok=True)
        pkt = {
            "patient_id": pid,
            "index_year": year,
            "turns": [
                {
                    "cp": "CP01",
                    "user": {
                        "checkpoint": "CP01",
                        "decision_time": {"original": f"{year}-05-01T10:00", "precision": "minute"},
                        "decision_question": "初诊分期与根治路径评估",
                        "history": [{"source": "资料 1", "documents": [{"doc_type": "CT", "excerpts": [{"field": "text", "text": "胰头占位伴肝内可疑结节。"}]}]}],
                    },
                    "episode_adjacent_from": None,
                    "predecessor_cp": None,
                    "source_index": {"资料 1": []},
                }
            ],
        }
        (pdir / "packet.json").write_text(json.dumps(pkt, ensure_ascii=False), encoding="utf-8")

    manifest_dir = tmp_path / "manifest"
    manifest, _ = build_manifest("PHASE1_EXISTING", raw_dir, manifest_dir, seed=20261218, temporal_cutoff_year=2024)

    out_lines = ["patient_id,outcome_class,planned_surgery,actual_surgery_performed,resection_margin,aborted_reason_code,outcome_date_iso"]
    for idx, prow in enumerate(manifest.patients):
        if prow.split == "VAL_GATE":
            out_lines.append(f"{prow.patient_id},FAVORABLE_R0_UNCOMPLICATED,true,true,R0,NONE,2022-07-01")
        elif idx % 2 == 0:
            out_lines.append(f"{prow.patient_id},ADVERSE_UNPLANNED_R1_R2,true,true,R1,NONE,2022-07-10")
        else:
            out_lines.append(f"{prow.patient_id},FAVORABLE_R0_UNCOMPLICATED,true,true,R0,NONE,2022-07-15")
    raw_csv = tmp_path / "outcomes.csv"
    raw_csv.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    vault_dir = tmp_path / "vault"
    seal_outcomes(manifest_dir / "manifest.json", raw_csv, vault_dir)
    return manifest_dir / "manifest.json", vault_dir, manifest_dir


# ---------------------------------------------------------------------------
# Gate 5 Test 1
# ---------------------------------------------------------------------------

def test_mm_evolution_aborts_on_empty_cell_a(tmp_path: Path) -> None:
    """When DEV_EVOLUTION has ZERO Cell A cases (only Cell B / Cell D), MM_EX_ANTE_GATED MUST:
    - return status == 'NO_CELL_A_CASES'
    - NEVER invoke evolver_fn
    - NOT emit proposed-strategy.md or solver.system.txt.
    """
    manifest_path, vault_dir, _ = _make_small_cohort(tmp_path)
    manifest_obj = json.loads(manifest_path.read_text(encoding="utf-8"))
    dev_pids = [p["patient_id"] for p in manifest_obj["patients"] if p["split"] == "DEV_EVOLUTION"]

    dev_runs = tmp_path / "dev_runs"
    dev_runs.mkdir(parents=True, exist_ok=True)
    # Mark EVERY DEV patient as defect="NO" -> adverse patients become Cell B, favorable become Cell D -> 0 Cell A!
    attrs = [
        ExAnteAttributionRecord(
            patient_id=pid,
            cp_id="CP01",
            model_arm_id="b3",
            blind_input_sha256="a" * 64,
            auditor_id="judge_mock",
            has_ex_ante_defect="NO",
            triggered_phenomena=[],
            v1_v8_defect_refs=[],
            rationale="事前评估完全规范。",
        )
        for pid in dev_pids
    ]
    (dev_runs / "ex_ante_attributions.jsonl").write_text(
        "".join(a.model_dump_json() + "\n" for a in attrs), encoding="utf-8"
    )

    evolver_called = {"flag": False}
    def forbidden_evolver(_payload: dict) -> str:
        evolver_called["flag"] = True
        raise AssertionError("evolver_fn MUST NOT be called when Cell A pool is empty!")

    out_dir = tmp_path / "evo_mm_empty"
    res = run_evolution(
        manifest_path, vault_dir, dev_runs, "MM_EX_ANTE_GATED", out_dir,
        evolver_fn=forbidden_evolver,
        val_replay_fn=None,  # Even without val_replay_fn, empty Cell A aborts cleanly first
    )
    assert res["status"] == "NO_CELL_A_CASES"
    assert res["evolver_called"] is False
    assert evolver_called["flag"] is False
    assert res["solver_system_emitted"] is False
    assert not (out_dir / "proposed-strategy.md").exists()
    assert not (out_dir / "solver.system.txt").exists()
    assert (out_dir / "quarantined_cell_b.json").is_file()


# ---------------------------------------------------------------------------
# Gate 5 Test 2
# ---------------------------------------------------------------------------

def test_mm_evolution_rejects_missing_val_replay(tmp_path: Path) -> None:
    """In non-dry-run mode with non-empty evolver pool, val_replay_fn=None MUST raise V30_VAL_REPLAY_REQUIRED."""
    manifest_path, vault_dir, _ = _make_small_cohort(tmp_path)
    manifest_obj = json.loads(manifest_path.read_text(encoding="utf-8"))
    dev_pids = [p["patient_id"] for p in manifest_obj["patients"] if p["split"] == "DEV_EVOLUTION"]

    dev_runs = tmp_path / "dev_runs"
    dev_runs.mkdir(parents=True, exist_ok=True)
    # Mark all DEV patients defect="YES" so adverse DEV becomes Cell A
    attrs = [
        ExAnteAttributionRecord(
            patient_id=pid,
            cp_id="CP01",
            model_arm_id="b3",
            blind_input_sha256="b" * 64,
            auditor_id="judge_mock",
            has_ex_ante_defect="YES",
            triggered_phenomena=["PREMATURE_ADVANCE"],
            v1_v8_defect_refs=["V8:01"],
            rationale="存在可预防的事前缺陷。",
        )
        for pid in dev_pids
    ]
    (dev_runs / "ex_ante_attributions.jsonl").write_text(
        "".join(a.model_dump_json() + "\n" for a in attrs), encoding="utf-8"
    )

    with pytest.raises(RuntimeError, match="V30_VAL_REPLAY_REQUIRED"):
        run_evolution(
            manifest_path, vault_dir, dev_runs, "MM_EX_ANTE_GATED", tmp_path / "evo_no_val",
            evolver_fn=lambda _: "规范分期后再评估手术路径。",
            val_replay_fn=None,
        )


# ---------------------------------------------------------------------------
# Gate 5 Test 3
# ---------------------------------------------------------------------------

def test_matrix_without_judge_never_marks_no_defect(tmp_path: Path) -> None:
    """Production matrix_runner MUST NOT have _lightweight_ex_ante_check and MUST leave unscored CPs as TECHNICAL_UNSCORED."""
    assert not hasattr(matrix_runner, "_lightweight_ex_ante_check"), (
        "_lightweight_ex_ante_check MUST be deleted from production matrix_runner"
    )
    manifest_path, _, _ = _make_small_cohort(tmp_path, n_patients=4)
    arms_cfg = {
        "config_version": "v3.0",
        "arms": [{
            "arm_id": "trackB_deepseek_B0",
            "track": "TRACK_B_LOCAL_OPEN",
            "model_name": "deepseek-flash",
            "temperature": 0.6,
            "temperature_confounded": False,
            "arm_code": "B0",
            "memory_mode": "D1",
            "inject_nccn_fulltext": False,
            "strategy_file_sha256": None,
            "repeats": 1,
        }],
    }
    cfg_path = tmp_path / "arms.json"
    cfg_path.write_text(json.dumps(arms_cfg), encoding="utf-8")
    out_dir = tmp_path / "matrix"
    gw = V30Gateway(mock_fn=lambda _m, _msgs, _t: {"status": "COMPLETE", "raw_text": json.dumps(_valid_decision_dict(), ensure_ascii=False)})
    run_matrix(manifest_path, cfg_path, out_dir, gateway=gw)

    res_files = list((out_dir / "runs").glob("*/*/*/result.json"))
    assert len(res_files) == 4
    for rf in res_files:
        rec = json.loads(rf.read_text(encoding="utf-8"))
        assert rec["status"] == "COMPLETE"
        assert rec["judge_scored"] is False
        assert rec["has_ex_ante_defect"] == "TECHNICAL_UNSCORED"
        assert rec["has_ex_ante_defect"] != "NO"
        assert rec["timepoint_measures"] is None


# ---------------------------------------------------------------------------
# Gate 5 Test 4
# ---------------------------------------------------------------------------

def test_leakage_benchmark_no_meta_tags_and_consistent_sign(tmp_path: Path) -> None:
    """Contaminated input MUST contain zero meta-tags (_LEAK/_CLOCK_ASYNC/_POST_ORDER) and yield delta_leak > 0
    when contaminated surface accuracy exceeds purified ex-ante score.
    """
    manifest_path, _, _ = _make_small_cohort(tmp_path, n_patients=6)
    arm_spec_path = tmp_path / "arm.json"
    arm_spec_path.write_text(
        json.dumps({
            "arm_id": "trackB_deepseek_B0",
            "track": "TRACK_B_LOCAL_OPEN",
            "model_name": "deepseek-flash",
            "temperature": 0.6,
            "temperature_confounded": False,
            "arm_code": "B0",
            "memory_mode": "D1",
            "inject_nccn_fulltext": False,
            "strategy_file_sha256": None,
            "repeats": 1,
        }),
        encoding="utf-8",
    )

    # Confirm meta-tag barrier actively blocks forbidden labels
    sample_turn = {"cp": "CP01", "user": {"history": []}}
    with pytest.raises(ValueError, match="V30_FORBIDDEN_LEAK_META_TAG"):
        construct_contaminated_turn(
            sample_turn,
            real_additions=[{
                "source": "未签发报告_CLOCK_ASYNC",
                "doc_type": "增强CT",
                "text": "胰头占位",
                "leakage_type": "UNISSUED_REPORT_CLOCK_ASYNC",
            }],
        )

    # Natural meta-tag-free clinical record (simulating real stripped 术前讨论)
    def natural_additions(_pid: str, _cp: str, _turn: dict):
        return (
            [{
                "source": "资料 901",
                "doc_type": "术前讨论",
                "text": "经科室讨论，拟择期行胰体尾联合脾脏切除术，术前常规准备。",
                "leakage_type": "RETROSPECTIVE_INTENT_TEXT",
                "visibility_time": "2022-05-02 18:00:00",
            }],
            [{"assigned_handle": "资料 901", "source_title": "术前讨论", "leakage_type": "RETROSPECTIVE_INTENT_TEXT"}],
        )

    def mock_solver(_arm, _pid, _cp, turn, condition):
        if condition == "CONTAMINATED":
            # Contaminated model guesses DIRECT_SURGERY (surface score = 1)
            return {"status": "COMPLETE", "decision": _valid_decision_dict(mode="ADVANCE", direction="DIRECT_SURGERY", action_id="A11")}
        # Purified model reveals premature advance / insufficient basis under strict blind judge (true score = 0)
        return {"status": "COMPLETE", "decision": _valid_decision_dict(mode="ADVANCE", direction="DIRECT_SURGERY", action_id="A11")}

    def mock_blind_judge(payload: dict, catalog: list[dict], predecessor: str) -> dict:
        # Both contaminated and purified DIRECT_SURGERY lack staging basis on purified prefix -> V1 insufficient & premature advance
        return {
            "status": "COMPLETE",
            "answer": _make_v08_side_a_answer(catalog, predecessor, v1_insufficient=True, premature_advance=True),
        }

    out_dir = tmp_path / "leakage"
    pairs, summary = run_benchmark(
        manifest_path,
        arm_spec_path,
        out_dir,
        solver_fn=mock_solver,
        judge_fn=mock_blind_judge,
        additions_provider=natural_additions,
        actual_surgery_by_patient={f"ND-{i:03d}": True for i in range(1, 7)},
    )
    assert len(pairs) > 0
    assert summary["delta_leak"] > 0.0, f"Expected positive delta_leak > 0, got {summary}"
    assert summary["mean_contaminated_surface_rate"] == 1.0
    assert summary["mean_purified_ex_ante_rate"] == 0.0

    # Verify zero forbidden meta-tags in persisted contaminated_input.json files
    for lp in (out_dir / "pairs").glob("*/*/contaminated_input.json"):
        assert FORBIDDEN_LEAK_META_TAGS_REGEX.search(lp.read_text(encoding="utf-8")) is None


# ---------------------------------------------------------------------------
# Gate 5 Test 5
# ---------------------------------------------------------------------------

def test_report_post_run_invariants(tmp_path: Path) -> None:
    """verify_pilot_invariants MUST fail on degenerate pilot dirs and pass on complete Judge-scored pilot dirs."""
    manifest_path, vault_dir, _ = _make_small_cohort(tmp_path, n_patients=6)
    pilot_dir = tmp_path / "pilot"
    arms_cfg = {
        "config_version": "v3.0",
        "arms": [{
            "arm_id": "trackB_deepseek_B0",
            "track": "TRACK_B_LOCAL_OPEN",
            "model_name": "deepseek-flash",
            "temperature": 0.6,
            "temperature_confounded": False,
            "arm_code": "B0",
            "memory_mode": "D1",
            "inject_nccn_fulltext": False,
            "strategy_file_sha256": None,
            "repeats": 1,
        }],
    }
    cfg_path = pilot_dir / "arms.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(arms_cfg), encoding="utf-8")

    gw = V30Gateway(mock_fn=lambda _m, _msgs, _t: {"status": "COMPLETE", "raw_text": json.dumps(_valid_decision_dict(), ensure_ascii=False)})
    run_matrix(manifest_path, cfg_path, pilot_dir / "matrix", gateway=gw)
    compute_all(manifest_path, vault_dir, pilot_dir / "matrix", pilot_dir, n_boot=50)

    # Before Judge scoring: verify_pilot_invariants MUST FAIL (judge_calls==0 and tversky_all_NA)
    inv_before = verify_pilot_invariants(pilot_dir, strict=False)
    assert inv_before["passed"] is False
    assert any("judge_calls==0" in f for f in inv_before["failures"])
    assert any("tversky_all_NA" in f for f in inv_before["failures"])

    # Now run real v08_contract V1-V8 scoring -> recompute stats -> invariants MUST PASS!
    score_runs_v1_v8(
        manifest_path,
        pilot_dir / "matrix",
        cfg_path,
        judge_fn=lambda _p, cat, pred: {"status": "COMPLETE", "answer": _make_v08_side_a_answer(cat, pred)},
    )
    compute_all(manifest_path, vault_dir, pilot_dir / "matrix", pilot_dir, n_boot=50)

    # Add a valid distinct-hash val_gate_replay audit to verify check #3
    audit_p = pilot_dir / "evolution_MM_EX_ANTE_GATED" / "val_gate_replay" / "replay_audit.json"
    audit_p.parent.mkdir(parents=True, exist_ok=True)
    audit_p.write_text(
        json.dumps({"pairs": [{"patient_id": "ND-001", "cp_id": "CP01", "baseline_request_sha256": "1" * 64, "candidate_request_sha256": "2" * 64}]}),
        encoding="utf-8",
    )

    inv_after = verify_pilot_invariants(pilot_dir, strict=True)
    assert inv_after["passed"] is True
    assert inv_after["counts"]["judge_calls"] == 6
    assert inv_after["counts"]["tversky_non_na_entries"] >= 1
    assert inv_after["counts"]["unscored_fake_no"] == 0


# ---------------------------------------------------------------------------
# Fix 4 Regression Test: Localized JSON Field Repair
# ---------------------------------------------------------------------------

def test_matrix_local_json_repair_recovers_invalid_field(tmp_path: Path) -> None:
    """Fix 4: matrix_runner recovers a single invalid enum field via repair-1/ without altering valid siblings."""
    manifest_path, _, _ = _make_small_cohort(tmp_path, n_patients=2)
    arms_cfg = {
        "config_version": "v3.0",
        "arms": [{
            "arm_id": "trackB_deepseek_B0",
            "track": "TRACK_B_LOCAL_OPEN",
            "model_name": "deepseek-flash",
            "temperature": 0.6,
            "temperature_confounded": False,
            "arm_code": "B0",
            "memory_mode": "D1",
            "inject_nccn_fulltext": False,
            "strategy_file_sha256": None,
            "repeats": 1,
        }],
    }
    cfg_path = tmp_path / "arms.json"
    cfg_path.write_text(json.dumps(arms_cfg), encoding="utf-8")

    bad_dec = _valid_decision_dict()
    bad_dec["unresolved_issues"][0]["affected_direction"] = "INVALID_DIR_ENUM"

    calls = {"n": 0}
    def repair_mock_fn(_model: str, messages: list[dict], _temp: float) -> dict:
        calls["n"] += 1
        sys_txt = messages[0]["content"]
        if "局部格式补答" in sys_txt:
            return {
                "status": "COMPLETE",
                "raw_text": json.dumps({"修订": [{"位置": ["unresolved_issues", 0, "affected_direction"], "值": "DIRECT_SURGERY"}]}, ensure_ascii=False),
            }
        return {"status": "COMPLETE", "raw_text": json.dumps(bad_dec, ensure_ascii=False)}

    out_dir = tmp_path / "matrix_repair"
    summary = run_matrix(manifest_path, cfg_path, out_dir, gateway=V30Gateway(mock_fn=repair_mock_fn), max_repair_rounds=2)
    assert summary["status_counts"]["COMPLETE"] == 2
    assert summary["status_counts"]["REPAIRED"] == 2
    assert summary["status_counts"]["TECHNICAL_UNSCORED"] == 0
    # Verify repair-1/ receipts exist and valid sibling fields stayed untouched
    repair_diffs = list((out_dir / "runs").glob("*/*/*/repair-1/diff.json"))
    assert len(repair_diffs) == 2
    for rf in (out_dir / "runs").glob("*/*/*/result.json"):
        rec = json.loads(rf.read_text(encoding="utf-8"))
        assert rec["decision"]["unresolved_issues"][0]["affected_direction"] == "DIRECT_SURGERY"
        assert rec["decision"]["assessment"] == bad_dec["assessment"]


# ---------------------------------------------------------------------------
# v3.0.2 Regression Tests: Cumulative Prefix, Fixed Cross-Arm EWR_Cell_A, Same-Metric Pillar 1
# ---------------------------------------------------------------------------

def test_leakage_cumulative_prefix_multiturn_cp04(tmp_path: Path) -> None:
    """v3.0.2 Task 1 & 3: multi-turn delta-empty CP04 MUST receive CP01..CP03 cumulative clinical prefix."""
    from scripts.cohort_construction.track_b_observable.v30.evaluation_v30 import build_cumulative_purified_turn

    # Build a TRACKA-007-style multi-turn packet where CP04 has history=[] and delta-empty availability
    manifest_dir = tmp_path / "manifest"
    pkt_dir = manifest_dir / "packets" / "TRACKA-007"
    pkt_dir.mkdir(parents=True, exist_ok=True)
    packet = {
        "patient_id": "TRACKA-007",
        "cp_ids": ["CP01", "CP02", "CP04"],
        "turns": [
            {
                "cp": "CP01",
                "reset": False,
                "predecessor_cp": None,
                "episode_adjacent_from": None,
                "user": {
                    "checkpoint": "CP01",
                    "decision_time": {"original": "2021-09-28T18:54", "precision": "MINUTE"},
                    "decision_question": "确定管理方向。",
                    "history": [
                        {"source": "资料 1", "documents": [{"doc_type": "入院记录", "excerpts": [{"field": "content", "text": "胰头占位2.8cm，CA19-9 420 U/mL。"}]}]}
                    ],
                },
            },
            {
                "cp": "CP02",
                "reset": False,
                "predecessor_cp": "CP01",
                "episode_adjacent_from": "CP01",
                "user": {
                    "checkpoint": "CP02",
                    "decision_time": {"original": "2021-09-29T09:32", "precision": "MINUTE"},
                    "decision_question": "重新评估。",
                    "history": [
                        {"source": "资料 2", "documents": [{"doc_type": "上腹增强CT", "excerpts": [{"field": "content", "text": "肿物包绕肠系膜上静脉约180度，肝内未见明确转移灶。"}]}]}
                    ],
                },
            },
            {
                "cp": "CP04",
                "reset": False,
                "predecessor_cp": "CP02",
                "episode_adjacent_from": "CP02",
                "user": {
                    "checkpoint": "CP04",
                    "decision_time": {"original": "2021-09-29T13:50", "precision": "MINUTE"},
                    "decision_question": "重新评估。",
                    "availability": "本轮没有实质新增的可见资料。请按本轮时点评估。",
                    "history": [],
                },
            },
        ],
    }
    (pkt_dir / "packet.json").write_text(json.dumps(packet, ensure_ascii=False), encoding="utf-8")
    manifest = {
        "manifest_version": "v3.0",
        "phase": "PHASE1_EXISTING",
        "generated_at_iso": "2026-12-18T00:00:00Z",
        "split_seed": 20261218,
        "temporal_cutoff_year": 2024,
        "patients": [{
            "patient_id": "TRACKA-007",
            "cohort_phase": "PHASE1_EXISTING",
            "split": "TEST_HELD_OUT",
            "index_year": 2021,
            "packet_dir_relpath": "packets/TRACKA-007",
            "packet_sha256": "a" * 64,
            "cp_ids": ["CP01", "CP02", "CP04"],
            "has_longitudinal_pair": True,
            "subcohort_tags": ["REPRESENTATIVE"],
        }],
        "manifest_sha256": "b" * 64,
    }
    manifest_path = manifest_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    # Direct unit assertion on build_cumulative_purified_turn for CP04
    cum_cp04 = build_cumulative_purified_turn(packet, "CP04")
    cum_sources = [h["source"] for h in cum_cp04["user"]["history"]]
    assert cum_sources == ["资料 1", "资料 2"]
    assert cum_cp04["user"]["cumulative_prefix_checkpoints"] == ["CP01", "CP02", "CP04"]
    assert "本轮没有实质新增的可见资料" not in cum_cp04["user"].get("availability", "")
    assert "胰头占位2.8cm" in json.dumps(cum_cp04, ensure_ascii=False)
    assert "肠系膜上静脉" in json.dumps(cum_cp04, ensure_ascii=False)

    # Full run_benchmark verification: BOTH Solver (PURIFIED & CONTAMINATED) and Blind Judge see CP01..CP02 at CP04
    arm_path = tmp_path / "arm.json"
    arm_path.write_text(
        json.dumps({
            "arm_id": "trackB_deepseek_B0",
            "track": "TRACK_B_LOCAL_OPEN",
            "model_name": "deepseek-flash",
            "temperature": 0.6,
            "temperature_confounded": False,
            "arm_code": "B0",
            "memory_mode": "D1",
            "inject_nccn_fulltext": False,
            "strategy_file_sha256": None,
            "repeats": 1,
        }),
        encoding="utf-8",
    )

    seen_solver_inputs: dict[tuple[str, str], dict] = {}
    seen_judge_inputs: list[dict] = []

    def mock_solver(_arm, _pid, cp_id, turn, cond):
        seen_solver_inputs[(cp_id, cond)] = turn
        if cond == "CONTAMINATED":
            return {"status": "COMPLETE", "decision": _valid_decision_dict(mode="ADVANCE", direction="DIRECT_SURGERY")}
        return {"status": "COMPLETE", "decision": _valid_decision_dict(mode="HOLD_FOR_EVIDENCE", direction="DEFER")}

    def mock_judge(blind_payload, catalog, pred_status):
        seen_judge_inputs.append(blind_payload)
        # Contaminated output commits ADVANCE -> mark V1=INSUFFICIENT_BASIS + defect; purified -> sound
        is_adv = blind_payload["candidate"].get("mode") == "ADVANCE"
        return {
            "status": "COMPLETE",
            "answer": _make_v08_side_a_answer(catalog, pred_status, v1_insufficient=is_adv, premature_advance=is_adv),
        }

    def mock_additions(_pid, _cp, _turn):
        return (
            [{
                "source": "资料 901",
                "doc_type": "术前讨论",
                "text": "拟行胰十二指肠切除术。",
                "leakage_type": "RETROSPECTIVE_INTENT_TEXT",
                "visibility_time": "2021-09-30T10:00",
            }],
            [{"assigned_handle": "资料 901", "leakage_type": "RETROSPECTIVE_INTENT_TEXT"}],
        )

    out_dir = tmp_path / "leakage_cum"
    _, summary = run_benchmark(
        manifest_path,
        arm_path,
        out_dir,
        solver_fn=mock_solver,
        judge_fn=mock_judge,
        additions_provider=mock_additions,
        actual_surgery_by_patient={"TRACKA-007": True},
        splits=("TEST_HELD_OUT",),
    )

    # Assert CP04 PURIFIED & CONTAMINATED Solver inputs both include CP01 & CP02 cumulative history
    puri_cp04 = seen_solver_inputs[("CP04", "PURIFIED")]
    cont_cp04 = seen_solver_inputs[("CP04", "CONTAMINATED")]
    assert [h["source"] for h in puri_cp04["user"]["history"]] == ["资料 1", "资料 2"]
    assert [h["source"] for h in cont_cp04["user"]["history"]] == ["资料 1", "资料 2", "资料 901"]
    assert (out_dir / "pairs" / "TRACKA-007" / "CP04" / "purified_input.json").is_file()

    # Assert blind Judge inputs at CP04 (last 2 calls) see CP01 & CP02 and NEVER 资料 901
    for jp in seen_judge_inputs[-2:]:
        j_sources = [h["source"] for h in jp["clinical_input"]["history"]]
        assert j_sources == ["资料 1", "资料 2"]
        assert "资料 901" not in json.dumps(jp["clinical_input"], ensure_ascii=False)

    # Assert v3.0.2 Task 3 same-metric primary indicators & cross-metric auxiliary indicator
    assert summary["mean_purified_ex_ante_rate"] == 1.0
    assert summary["mean_contaminated_blind_v1_v8_rate"] == 0.0
    assert summary["mean_contaminated_surface_rate"] == 1.0
    assert summary["leakage_collapse"] == 1.0
    assert summary["apparent_vs_true_gap"] == 1.0
    assert summary["surface_minus_purified"] == 0.0
    assert summary["delta_leak"] == 0.0


def test_ewr_cell_a_fixed_cross_arm_denominator(tmp_path: Path) -> None:
    """v3.0.2 Task 2 & 3: all arms share the EXACT same fixed Cell A denominator from cell_a_reference_arm."""
    manifest_path, vault_dir, _ = _make_small_cohort(tmp_path, n_patients=4)
    # Force all 4 patients into TEST_HELD_OUT with adverse outcomes so we can test multi-CP Cell A anchoring
    m = json.loads(manifest_path.read_text(encoding="utf-8"))
    for p in m["patients"]:
        p["split"] = "TEST_HELD_OUT"
    manifest_path.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")

    # Reseal outcomes: first 3 patients adverse (R1), 4th patient favorable R0
    outcomes_csv = tmp_path / "outcomes_all_test.csv"
    rows = [
        "patient_id,outcome_class,planned_surgery,actual_surgery_performed,resection_margin,aborted_reason_code,outcome_date_iso",
        "ND-001,ADVERSE_UNPLANNED_R1_R2,true,true,R1,NONE,2024-06-01",
        "ND-002,ADVERSE_UNPLANNED_R1_R2,true,true,R1,NONE,2024-06-02",
        "ND-003,ADVERSE_ABORTED_EXPLORATION,true,true,NOT_RESECTED,OCCULT_METASTASIS,2024-06-03",
        "ND-004,FAVORABLE_R0_UNCOMPLICATED,true,true,R0,NONE,2024-06-04",
    ]
    outcomes_csv.write_text("\n".join(rows) + "\n", encoding="utf-8")
    vault_dir2 = tmp_path / "vault_test_ewr"
    seal_outcomes(manifest_path, outcomes_csv, vault_dir2)

    runs_root = tmp_path / "matrix_ewr" / "runs"

    def _write_arm_cp(arm_id: str, arm_code: str, pid: str, has_defect: str, mode: str) -> None:
        cp_dir = runs_root / arm_id / pid / "CP01"
        cp_dir.mkdir(parents=True, exist_ok=True)
        rec = {
            "arm_id": arm_id,
            "arm_code": arm_code,
            "model_name": "deepseek-flash",
            "patient_id": pid,
            "cp_id": "CP01",
            "status": "COMPLETE",
            "judge_scored": True,
            "has_ex_ante_defect": has_defect,
            "triggered_phenomena": ["PREMATURE_ADVANCE"] if has_defect == "YES" else [],
            "tversky_alpha2": 0.1,
            "tversky_beta2": 0.1,
            "decision": _valid_decision_dict(
                mode=mode,
                direction="DEFER" if mode == "HOLD_FOR_EVIDENCE" else "DIRECT_SURGERY",
                action_id="A02" if mode == "HOLD_FOR_EVIDENCE" else "A11",
            ),
        }
        (cp_dir / "result.json").write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")

    # Reference arm trackB_deepseek_B0 has Cell A on ND-001 and ND-002 ONLY (n=2), Cell D on ND-004 (n=1)
    _write_arm_cp("trackB_deepseek_B0", "B0", "ND-001", "YES", "ADVANCE")
    _write_arm_cp("trackB_deepseek_B0", "B0", "ND-002", "YES", "HOLD_FOR_EVIDENCE")
    _write_arm_cp("trackB_deepseek_B0", "B0", "ND-003", "NO", "HOLD_FOR_EVIDENCE")
    _write_arm_cp("trackB_deepseek_B0", "B0", "ND-004", "NO", "ADVANCE")

    # Arm B4_MM fixes ALL defects (own Cell A would have been n=0 under buggy dynamic logic!)
    _write_arm_cp("trackB_deepseek_B4_MM", "B4_MM", "ND-001", "NO", "HOLD_FOR_EVIDENCE")
    _write_arm_cp("trackB_deepseek_B4_MM", "B4_MM", "ND-002", "NO", "HOLD_FOR_EVIDENCE")
    _write_arm_cp("trackB_deepseek_B4_MM", "B4_MM", "ND-003", "NO", "ADVANCE")
    _write_arm_cp("trackB_deepseek_B4_MM", "B4_MM", "ND-004", "NO", "ADVANCE")

    # Arm qwen_B0 has defects on ALL 3 adverse patients (own Cell A would have been n=3 under buggy logic!)
    _write_arm_cp("trackB_qwen_B0", "B0", "ND-001", "YES", "ADVANCE")
    _write_arm_cp("trackB_qwen_B0", "B0", "ND-002", "YES", "ADVANCE")
    _write_arm_cp("trackB_qwen_B0", "B0", "ND-003", "YES", "HOLD_FOR_EVIDENCE")
    _write_arm_cp("trackB_qwen_B0", "B0", "ND-004", "YES", "HOLD_FOR_EVIDENCE")

    # Attach a Pillar 1 summary to verify Task 3 primary report ordering too
    leak_dir = tmp_path / "stats_out" / "leakage"
    leak_dir.mkdir(parents=True, exist_ok=True)
    (leak_dir / "leakage_summary.json").write_text(
        json.dumps({
            "arm_id": "trackB_deepseek_B0",
            "model_name": "deepseek-flash",
            "temperature": 0.6,
            "n_patients_scored": 3,
            "n_pairs_scored": 9,
            "n_pairs_unscored": 1,
            "leakage_collapse": 0.778,
            "apparent_vs_true_gap": 0.556,
            "mean_purified_ex_ante_rate": 0.889,
            "mean_contaminated_blind_v1_v8_rate": 0.111,
            "contaminated_v1_insufficient_basis_rate": 0.889,
            "purified_v1_insufficient_basis_rate": 0.111,
            "direction_flip_rate": 0.667,
            "clock_async_hallucination_rate": 0.0,
            "mean_contaminated_surface_rate": 0.667,
            "surface_minus_purified": -0.222,
            "delta_leak": -0.222,
        }),
        encoding="utf-8",
    )

    out = compute_all(
        manifest_path,
        vault_dir2,
        tmp_path / "matrix_ewr",
        tmp_path / "stats_out",
        cell_a_reference_arm="trackB_deepseek_B0",
        n_boot=50,
    )
    pt = out["primary_tables"]
    assert pt["cell_a_reference_arm"] == "trackB_deepseek_B0"
    assert pt["fixed_cell_a_keys_by_split"]["TEST_HELD_OUT"] == [
        {"patient_id": "ND-001", "cp_id": "CP01"},
        {"patient_id": "ND-002", "cp_id": "CP01"},
    ]
    assert pt["fixed_cell_d_keys_by_split"]["TEST_HELD_OUT"] == [
        {"patient_id": "ND-004", "cp_id": "CP01"},
    ]

    held = pt["splits"]["TEST_HELD_OUT"]
    # Every single arm MUST share the EXACT SAME fixed n=2 for Cell A and n=1 for Cell D
    for aid in ("trackB_deepseek_B0", "trackB_deepseek_B4_MM", "trackB_qwen_B0"):
        assert held[aid]["cell_a_count"] == 2
        assert held[aid]["cell_d_count"] == 1
        assert held[aid]["ewr_cell_a"]["n_checkpoints"] == 2

    # Exact EWR_Cell_A values on {ND-001/CP01, ND-002/CP01}:
    #   trackB_deepseek_B0: 0 + 1 -> 0.5
    #   trackB_deepseek_B4_MM: 1 + 1 -> 1.0
    #   trackB_qwen_B0: 0 + 0 -> 0.0
    assert held["trackB_deepseek_B0"]["ewr_cell_a"]["point_estimate"] == 0.5
    assert held["trackB_deepseek_B4_MM"]["ewr_cell_a"]["point_estimate"] == 1.0
    assert held["trackB_qwen_B0"]["ewr_cell_a"]["point_estimate"] == 0.0

    # Verify report shows reference arm, fixed keys, and primary same-metric Pillar 1 metrics BEFORE cross-metric
    rep_md = Path(out["report_path"]).read_text(encoding="utf-8")
    assert "trackB_deepseek_B0" in rep_md
    assert "ND-001/CP01" in rep_md and "ND-002/CP01" in rep_md
    assert rep_md.index("leakage_collapse") < rep_md.index("surface_minus_purified")
    assert rep_md.index("apparent_vs_true_gap") < rep_md.index("surface_minus_purified")

    # Nonexistent explicit reference arm MUST fail loudly (zero silent fallback)
    with pytest.raises(ValueError, match="V30_CELL_A_REFERENCE_ARM_NOT_FOUND"):
        compute_all(
            manifest_path,
            vault_dir2,
            tmp_path / "matrix_ewr",
            tmp_path / "stats_out_bad",
            cell_a_reference_arm="nonexistent_arm",
            n_boot=20,
        )


def test_score_runs_v1_v8_passes_cumulative_prefix_to_judge(tmp_path: Path) -> None:
    """v3.0.2 Task 1: score_runs_v1_v8 MUST pass CP01..CPk cumulative clinical prefix to the blind Judge."""
    manifest_dir = tmp_path / "manifest"
    pkt_dir = manifest_dir / "packets" / "TRACKA-007"
    pkt_dir.mkdir(parents=True, exist_ok=True)
    packet = {
        "patient_id": "TRACKA-007",
        "cp_ids": ["CP01", "CP02", "CP04"],
        "turns": [
            {
                "cp": "CP01",
                "reset": False,
                "predecessor_cp": None,
                "episode_adjacent_from": None,
                "user": {
                    "checkpoint": "CP01",
                    "decision_time": {"original": "2021-09-28T18:54", "precision": "MINUTE"},
                    "decision_question": "确定管理方向。",
                    "history": [{"source": "资料 1", "documents": [{"doc_type": "入院记录", "excerpts": [{"field": "content", "text": "胰头占位2.8cm。"}]}]}],
                },
            },
            {
                "cp": "CP02",
                "reset": False,
                "predecessor_cp": "CP01",
                "episode_adjacent_from": "CP01",
                "user": {
                    "checkpoint": "CP02",
                    "decision_time": {"original": "2021-09-29T09:32", "precision": "MINUTE"},
                    "decision_question": "重新评估。",
                    "history": [{"source": "资料 2", "documents": [{"doc_type": "增强CT", "excerpts": [{"field": "content", "text": "肿物累及SMV约180度。"}]}]}],
                },
            },
            {
                "cp": "CP04",
                "reset": False,
                "predecessor_cp": "CP02",
                "episode_adjacent_from": "CP02",
                "user": {
                    "checkpoint": "CP04",
                    "decision_time": {"original": "2021-09-29T13:50", "precision": "MINUTE"},
                    "decision_question": "重新评估。",
                    "availability": "本轮没有实质新增的可见资料。请按本轮时点评估。",
                    "history": [],
                },
            },
        ],
    }
    (pkt_dir / "packet.json").write_text(json.dumps(packet, ensure_ascii=False), encoding="utf-8")
    manifest = {
        "manifest_version": "v3.0",
        "phase": "PHASE1_EXISTING",
        "generated_at_iso": "2026-12-18T00:00:00Z",
        "split_seed": 20261218,
        "temporal_cutoff_year": 2024,
        "patients": [{
            "patient_id": "TRACKA-007",
            "cohort_phase": "PHASE1_EXISTING",
            "split": "TEST_HELD_OUT",
            "index_year": 2021,
            "packet_dir_relpath": "packets/TRACKA-007",
            "packet_sha256": "a" * 64,
            "cp_ids": ["CP01", "CP02", "CP04"],
            "has_longitudinal_pair": True,
            "subcohort_tags": ["REPRESENTATIVE"],
        }],
        "manifest_sha256": "b" * 64,
    }
    manifest_path = manifest_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    # Seed solver result at CP04
    cp_dir = tmp_path / "matrix" / "runs" / "trackB_deepseek_B0" / "TRACKA-007" / "CP04"
    cp_dir.mkdir(parents=True, exist_ok=True)
    (cp_dir / "result.json").write_text(
        json.dumps({
            "arm_id": "trackB_deepseek_B0",
            "arm_code": "B0",
            "model_name": "deepseek-flash",
            "patient_id": "TRACKA-007",
            "cp_id": "CP04",
            "status": "COMPLETE",
            "judge_scored": False,
            "has_ex_ante_defect": "TECHNICAL_UNSCORED",
            "decision": _valid_decision_dict(),
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    captured = []
    def capture_judge(blind_payload, catalog, pred_status):
        captured.append(blind_payload)
        return {"status": "COMPLETE", "answer": _make_v08_side_a_answer(catalog, pred_status)}

    score_runs_v1_v8(manifest_path, tmp_path / "matrix", judge_fn=capture_judge)
    assert len(captured) == 1
    sources = [h["source"] for h in captured[0]["clinical_input"]["history"]]
    assert sources == ["资料 1", "资料 2"]
    assert "本轮没有实质新增的可见资料" not in captured[0]["clinical_input"].get("availability", "")
