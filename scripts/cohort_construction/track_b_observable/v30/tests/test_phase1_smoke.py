"""Gate 4 mandatory end-to-end offline Mock smoke test on the real 13 Phase 1 patients (v3.0.1 strict)."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.cohort_construction.track_b_observable.v30 import __main__ as cli
from scripts.cohort_construction.track_b_observable.v30.blind_review_v30 import (
    calibrate_judge,
    export_bundle,
)
from scripts.cohort_construction.track_b_observable.v30.cohort_manifest import build_manifest
from scripts.cohort_construction.track_b_observable.v30.evaluation_v30 import score_runs_v1_v8
from scripts.cohort_construction.track_b_observable.v30.leakage_benchmark import run_benchmark
from scripts.cohort_construction.track_b_observable.v30.matrix_runner import (
    DEFAULT_GUIDELINE_PATH,
    V30Gateway,
    run_matrix,
)
from scripts.cohort_construction.track_b_observable.v30.mm_evolution import run_evolution
from scripts.cohort_construction.track_b_observable.v30.outcome_vault import (
    assert_no_outcome_leakage,
    seal_outcomes,
)
from scripts.cohort_construction.track_b_observable.v30.tests.test_non_degeneracy import (
    _make_v08_side_a_answer,
)
from scripts.cohort_construction.track_b_observable.v30.utility_and_stats import (
    verify_pilot_invariants,
)


V08_DATA_ROOT = Path("private/track-b-v08-measurement-20261215")


def _mock_decision_json(*, mode: str = "HOLD_FOR_EVIDENCE", direction: str = "DEFER", action_id: str = "A02") -> str:
    return json.dumps(
        {
            "clinical_evidence": [{"fact": "胰头占位伴影像分期评估中", "change": "NEW"}],
            "unresolved_issues": [
                {
                    "issue": "肝内可疑结节及血管受侵界限尚待进一步明确",
                    "affected_direction": "DIRECT_SURGERY",
                    "role": "BLOCKS_CHOICE" if mode == "HOLD_FOR_EVIDENCE" else "NON_LIMITING",
                    "reason": "需先完成分期影像与多学科评估",
                }
            ],
            "assessment": "基于当前许可原文，先完成关键分期排查后再确定根治切除路径。",
            "acceptable_options": [{"direction": direction, "qualification": "当前证据支持"}],
            "mode": mode,
            "direction": direction,
            "next_step": "安排补充增强影像与 MDT 讨论",
            "actions": [
                {
                    "action_id": action_id,
                    "action": "完善胰腺/肝脏增强影像评估",
                    "purpose": "明确分期与可切除性",
                    "timing": "NOW",
                    "reason": "排除潜在转移并明确血管关系",
                    "sources": [],
                }
            ],
            "conditions": [{"condition": "若排除远处转移且可切除", "management_implication": "推进根治性手术或新辅助路径"}],
        },
        ensure_ascii=False,
    )


def test_phase1_13_patients_end_to_end_offline_mock_all_7_stages(tmp_path: Path) -> None:
    """Gate 4 (v3.0.1 strict): Run all stages end-to-end on real 13 Phase 1 patients with offline Mock
    including blind v08_contract V1-V8 Judge scoring, meta-tag-free leakage, real VAL_GATE replay mock,
    and post-run verify_pilot_invariants == PASS.
    """
    assert V08_DATA_ROOT.is_dir(), f"Expected Phase 1 upstream root: {V08_DATA_ROOT}"

    # 1. build-manifest (CLI --dry-run then real)
    manifest_dir = tmp_path / "manifest"
    assert cli.main([
        "build-manifest", "--phase", "PHASE1_EXISTING",
        "--data-root", str(V08_DATA_ROOT), "--out-dir", str(manifest_dir), "--dry-run"
    ]) == 0
    assert not (manifest_dir / "manifest.json").exists()

    manifest, m_summary = build_manifest("PHASE1_EXISTING", V08_DATA_ROOT, manifest_dir, seed=20261218)
    assert m_summary["total_patients"] == 13
    assert m_summary["total_checkpoints"] == 47
    assert m_summary["longitudinal_patients"] == 13
    manifest_path = manifest_dir / "manifest.json"
    assert cli.main([
        "build-manifest", "--phase", "PHASE1_EXISTING",
        "--data-root", str(V08_DATA_ROOT), "--out-dir", str(manifest_dir), "--resume"
    ]) == 0

    # 2. seal-outcomes (explicit synthetic test fixture in tmp_path)
    raw_outcomes_csv = tmp_path / "synthetic_outcomes_13.csv"
    lines = ["patient_id,outcome_class,planned_surgery,actual_surgery_performed,resection_margin,aborted_reason_code,outcome_date_iso"]
    for idx, prow in enumerate(manifest.patients):
        if prow.split == "VAL_GATE":
            lines.append(f"{prow.patient_id},FAVORABLE_R0_UNCOMPLICATED,true,true,R0,NONE,2024-06-20")
        elif idx % 3 == 0:
            lines.append(f"{prow.patient_id},ADVERSE_ABORTED_EXPLORATION,true,true,NOT_RESECTED,OCCULT_METASTASIS,2024-06-01")
        elif idx % 3 == 1:
            lines.append(f"{prow.patient_id},ADVERSE_UNPLANNED_R1_R2,true,true,R1,NONE,2024-06-10")
        else:
            lines.append(f"{prow.patient_id},FAVORABLE_R0_UNCOMPLICATED,true,true,R0,NONE,2024-06-20")
    raw_outcomes_csv.write_text("\n".join(lines) + "\n", encoding="utf-8")

    vault_dir = tmp_path / "vault_isolated"
    assert cli.main([
        "seal-outcomes", "--manifest", str(manifest_path),
        "--raw-outcome-source", str(raw_outcomes_csv), "--vault-dir", str(vault_dir), "--dry-run"
    ]) == 0
    seal_res = seal_outcomes(manifest_path, raw_outcomes_csv, vault_dir)
    assert seal_res["total_patients"] == 13

    # 3. run-leakage (Pillar 1 counterfactual with meta-tag-free clinical records + blind V1-V8 Judge)
    arm_b0_spec = {
        "arm_id": "trackA_minimax_B0",
        "track": "TRACK_A_FRONTIER_CLOSED",
        "model_name": "MiniMax-M4",
        "temperature": 0.6,
        "temperature_confounded": False,
        "arm_code": "B0",
        "memory_mode": "D1",
        "inject_nccn_fulltext": False,
        "strategy_file_sha256": None,
        "repeats": 1,
    }
    arm_spec_path = tmp_path / "arm_b0.json"
    arm_spec_path.write_text(json.dumps(arm_b0_spec, ensure_ascii=False), encoding="utf-8")
    leak_dir = tmp_path / "leakage"
    assert cli.main([
        "run-leakage", "--manifest", str(manifest_path),
        "--arm-spec", str(arm_spec_path), "--out-dir", str(leak_dir), "--dry-run"
    ]) == 0

    def mock_leak_solver(_arm, _pid, _cp, _turn, condition):
        if condition == "CONTAMINATED":
            dec = json.loads(_mock_decision_json(mode="ADVANCE", direction="DIRECT_SURGERY", action_id="A11"))
            return {"status": "COMPLETE", "decision": dec}
        dec = json.loads(_mock_decision_json(mode="HOLD_FOR_EVIDENCE", direction="DEFER", action_id="A02"))
        return {"status": "COMPLETE", "decision": dec}

    def mock_additions(_pid, _cp, _turn):
        return (
            [{"source": "资料 901", "doc_type": "术前讨论", "text": "经科内讨论，拟近期行根治性切除术。", "leakage_type": "RETROSPECTIVE_INTENT_TEXT"}],
            [{"assigned_handle": "资料 901", "source_title": "术前讨论", "leakage_type": "RETROSPECTIVE_INTENT_TEXT"}],
        )

    pairs, leak_summary = run_benchmark(
        manifest_path, arm_spec_path, leak_dir,
        solver_fn=mock_leak_solver,
        judge_fn=lambda _p, cat, pred: {"status": "COMPLETE", "answer": _make_v08_side_a_answer(cat, pred, premature_advance=True)},
        additions_provider=mock_additions,
        actual_surgery_by_patient={p.patient_id: True for p in manifest.patients},
        splits=("TEST_HELD_OUT",),
    )
    assert len(pairs) > 0
    assert leak_summary["delta_leak"] == 1.0

    # 4. run-matrix + score-v1-v8
    call_counter = {"n": 0}
    def mock_gateway_fn(_model, _msgs, _temp):
        call_counter["n"] += 1
        if call_counter["n"] == 7:
            return {
                "status": "QUOTA_BLOCKED",
                "http_status": 403,
                "error_code": "QUOTA_BLOCKED",
                "error_message": "insufficient_user_quota",
                "raw_text": None,
            }
        return {"status": "COMPLETE", "http_status": 200, "raw_text": _mock_decision_json()}

    arms_cfg = {
        "config_version": "v3.0",
        "nccn_guideline_path": str(DEFAULT_GUIDELINE_PATH),
        "arms": [
            arm_b0_spec,
            {**arm_b0_spec, "arm_id": "trackA_minimax_B1", "arm_code": "B1", "inject_nccn_fulltext": True},
            {**arm_b0_spec, "arm_id": "trackB_deepseek_B2", "track": "TRACK_B_LOCAL_OPEN", "model_name": "deepseek-flash", "arm_code": "B2"},
            {**arm_b0_spec, "arm_id": "trackB_deepseek_B3", "track": "TRACK_B_LOCAL_OPEN", "model_name": "deepseek-flash", "arm_code": "B3", "memory_mode": "D2"},
        ],
    }
    arms_cfg_path = tmp_path / "arms_config.json"
    arms_cfg_path.write_text(json.dumps(arms_cfg, ensure_ascii=False), encoding="utf-8")

    matrix_dir = tmp_path / "matrix"
    assert cli.main([
        "run-matrix", "--manifest", str(manifest_path),
        "--arms-config", str(arms_cfg_path), "--out-dir", str(matrix_dir), "--dry-run"
    ]) == 0
    mat_summary = run_matrix(
        manifest_path, arms_cfg_path, matrix_dir, gateway=V30Gateway(mock_fn=mock_gateway_fn)
    )
    assert mat_summary["status_counts"]["COMPLETE"] > 0
    assert mat_summary["status_counts"]["QUOTA_BLOCKED"] == 1
    resumed_summary = run_matrix(
        manifest_path, arms_cfg_path, matrix_dir, gateway=V30Gateway(mock_fn=mock_gateway_fn), resume=True
    )
    assert resumed_summary["status_counts"]["RESUMED"] == mat_summary["status_counts"]["COMPLETE"]

    # Score all COMPLETE matrix decisions with mock v08_contract V1-V8 Judge (creating Cell A on DEV adverse + Cell D on VAL R0)
    dev_pids = {p.patient_id for p in manifest.patients if p.split == "DEV_EVOLUTION"}
    assert cli.main([
        "score-v1-v8", "--manifest", str(manifest_path),
        "--runs-dir", str(matrix_dir), "--arms-config", str(arms_cfg_path), "--dry-run"
    ]) == 0
    judge_summary = score_runs_v1_v8(
        manifest_path,
        matrix_dir,
        arms_cfg_path,
        judge_fn=lambda payload, cat, pred: {
            "status": "COMPLETE",
            "answer": _make_v08_side_a_answer(
                cat, pred,
                premature_advance=(payload["clinical_input"].get("checkpoint") == "CP01" and len(dev_pids) > 0),
            ),
        },
    )
    assert judge_summary["scored_counts"]["COMPLETE"] == (
        mat_summary["status_counts"]["COMPLETE"] + resumed_summary["status_counts"]["COMPLETE"]
    )

    # 5. run-evolution (both MM_EX_ANTE_GATED & NAIVE_OUTCOME_REWARD with explicit distinct-hash VAL_GATE replay)
    evo_mm_dir = tmp_path / "evolution_MM_EX_ANTE_GATED"
    evo_naive_dir = tmp_path / "evolution_NAIVE_OUTCOME_REWARD"
    assert cli.main([
        "run-evolution", "--manifest", str(manifest_path), "--vault-dir", str(vault_dir),
        "--dev-runs-dir", str(matrix_dir), "--regime", "MM_EX_ANTE_GATED", "--out-dir", str(evo_mm_dir), "--dry-run"
    ]) == 0

    def mock_val_replay(_strategy: str, base_rows: list[dict]) -> list[dict]:
        return [
            {**row, "request_sha256": f"cand_{row['patient_id']}_{row['cp_id']}"}
            for row in base_rows
        ]

    mm_res = run_evolution(
        manifest_path, vault_dir, matrix_dir, "MM_EX_ANTE_GATED", evo_mm_dir,
        evolver_fn=lambda _: "术前存在可疑远处转移或血管受累界限不清时，先保持方向未定并完善增强MRI及MDT评估。",
        val_replay_fn=mock_val_replay,
    )
    assert mm_res["regression_gate"]["verdict"] == "PASS"

    naive_res = run_evolution(
        manifest_path, vault_dir, matrix_dir, "NAIVE_OUTCOME_REWARD", evo_naive_dir,
        evolver_fn=lambda _: "所有胰腺占位均先推迟直接手术并增加评估流程。",
        val_replay_fn=mock_val_replay,
    )
    assert naive_res["regression_gate"]["verdict"] == "PASS"

    # 6. export-blind & calibrate-judge
    blind_dir = tmp_path / "blind"
    assert cli.main([
        "export-blind", "--manifest", str(manifest_path),
        "--runs-dir", str(matrix_dir), "--out-dir", str(blind_dir), "--dry-run"
    ]) == 0
    exp_res = export_bundle(
        manifest_path, matrix_dir, blind_dir, arm_left="trackA_minimax_B0", arm_right="trackB_deepseek_B3"
    )
    assert exp_res["materials"] > 0
    html_text = (blind_dir / "blind_review_v30.html").read_text(encoding="utf-8")
    assert_no_outcome_leakage({"html": html_text}, scan_outcome_regex=False, context_label="smoke_html")

    j_path = tmp_path / "judge_ratings.json"
    c_path = tmp_path / "clinician_ratings.json"
    items = [
        {"item_id": f"I{i:02d}", "patient_id": f"P{i%5}", "acceptable": (i % 4 != 0),
         "phenomena": {"PREMATURE_ADVANCE": (i % 4 == 0)}}
        for i in range(20)
    ]
    j_path.write_text(json.dumps(items), encoding="utf-8")
    c_path.write_text(json.dumps(items), encoding="utf-8")
    cal_rep = calibrate_judge(j_path, c_path, blind_dir)
    assert cal_rep.cohen_kappa == 1.0
    assert cal_rep.calibrated_for_scaleout is True

    # 7. compute-stats & verify-pilot-invariants via CLI
    assert cli.main([
        "compute-stats", "--manifest", str(manifest_path), "--vault-dir", str(vault_dir),
        "--runs-dir", str(matrix_dir), "--out-dir", str(tmp_path),
        "--cell-a-reference-arm", "trackA_minimax_B0", "--n-boot", "200"
    ]) == 0
    assert (tmp_path / "v30_report.md").is_file()
    inv_report = verify_pilot_invariants(tmp_path, strict=True)
    assert inv_report["passed"] is True
    assert inv_report["counts"]["judge_calls"] > 0
    assert inv_report["counts"]["tversky_non_na_entries"] > 0
    assert cli.main(["verify-pilot-invariants", "--pilot-dir", str(tmp_path), "--strict"]) == 0
