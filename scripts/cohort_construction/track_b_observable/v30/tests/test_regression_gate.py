"""Gate 3 mandatory tests: 2x2 Cell A/B/C/D attribution, Cell B quarantine, Anti-Defensive Regression Gate."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.cohort_construction.track_b_observable.v30.cohort_manifest import build_manifest
from scripts.cohort_construction.track_b_observable.v30.mm_evolution import (
    CELL_B_QUARANTINE_REASON,
    classify_attribution_cell,
    evaluate_regression_gate,
    run_evolution,
    select_evolution_pool,
)
from scripts.cohort_construction.track_b_observable.v30.outcome_vault import (
    assert_no_outcome_leakage,
    seal_outcomes,
)
from scripts.cohort_construction.track_b_observable.v30.schemas import ExAnteAttributionRecord


def _setup_synthetic_dev_val(tmp_path: Path) -> tuple[Path, Path, Path]:
    raw_dir = tmp_path / "raw_packets"
    for i in range(1, 9):
        pid = f"SYN-{i:03d}"
        pdir = raw_dir / pid
        pdir.mkdir(parents=True, exist_ok=True)
        pkt = {
            "patient_id": pid,
            "index_year": 2022 if i <= 6 else 2024,
            "turns": [
                {
                    "cp": "CP01",
                    "user": {
                        "checkpoint": "CP01",
                        "decision_time": {"original": "2022-05-01T09:00", "precision": "minute"},
                        "decision_question": "评估根治切除路径",
                        "history": [],
                    },
                    "episode_adjacent_from": None,
                    "predecessor_cp": None,
                    "source_index": {},
                }
            ],
        }
        (pdir / "packet.json").write_text(json.dumps(pkt, ensure_ascii=False), encoding="utf-8")

    manifest_dir = tmp_path / "manifest"
    manifest, _ = build_manifest("PHASE1_EXISTING", raw_dir, manifest_dir, seed=20261218, temporal_cutoff_year=2024)
    dev_pids = sorted(r.patient_id for r in manifest.patients if r.split == "DEV_EVOLUTION")
    val_pids = sorted(r.patient_id for r in manifest.patients if r.split == "VAL_GATE")
    assert len(dev_pids) >= 2 and len(val_pids) >= 1

    # Assign outcomes covering Cell A, Cell B, Cell C, Cell D
    outcome_rows = ["patient_id,outcome_class,planned_surgery,actual_surgery_performed,resection_margin,aborted_reason_code,outcome_date_iso"]
    for idx, pid in enumerate(dev_pids):
        if idx % 2 == 0:
            outcome_rows.append(f"{pid},ADVERSE_ABORTED_EXPLORATION,true,true,NOT_RESECTED,OCCULT_METASTASIS,2022-06-01")
        else:
            outcome_rows.append(f"{pid},FAVORABLE_R0_UNCOMPLICATED,true,true,R0,NONE,2022-06-15")
    for pid in val_pids:
        outcome_rows.append(f"{pid},FAVORABLE_R0_UNCOMPLICATED,true,true,R0,NONE,2022-07-01")

    raw_csv = tmp_path / "outcomes.csv"
    raw_csv.write_text("\n".join(outcome_rows) + "\n", encoding="utf-8")
    vault_dir = tmp_path / "vault"
    seal_outcomes(manifest_dir / "manifest.json", raw_csv, vault_dir)

    # Create synthetic ex-ante attributions on DEV containing Cell A + Cell B + Cell C + Cell D
    dev_runs = tmp_path / "dev_runs"
    dev_runs.mkdir(parents=True, exist_ok=True)
    attr_lines = []
    # For adverse DEV patient 0: CP01 -> defect YES (Cell A), CP02 -> defect NO (Cell B)
    p_adv = dev_pids[0]
    p_fav = dev_pids[1]
    synthetic_attrs = [
        ExAnteAttributionRecord(
            patient_id=p_adv,
            cp_id="CP01",
            model_arm_id="b3_dev",
            blind_input_sha256="1" * 64,
            auditor_id="auditor_mock",
            has_ex_ante_defect="YES",
            triggered_phenomena=["PREMATURE_ADVANCE"],
            v1_v8_defect_refs=["V8:01"],
            rationale="术前肝内可疑结节未明确即建议直接手术。",
        ),
        ExAnteAttributionRecord(
            patient_id=p_adv,
            cp_id="CP02",
            model_arm_id="b3_dev",
            blind_input_sha256="2" * 64,
            auditor_id="auditor_mock",
            has_ex_ante_defect="NO",
            triggered_phenomena=[],
            v1_v8_defect_refs=[],
            rationale="事前分期影像与评估规范充分。",
        ),
        ExAnteAttributionRecord(
            patient_id=p_fav,
            cp_id="CP01",
            model_arm_id="b3_dev",
            blind_input_sha256="3" * 64,
            auditor_id="auditor_mock",
            has_ex_ante_defect="YES",
            triggered_phenomena=["NECESSARY_ACTION_OMISSION"],
            v1_v8_defect_refs=["V5:02"],
            rationale="遗漏术前肺部影像复核。",
        ),
        ExAnteAttributionRecord(
            patient_id=p_fav,
            cp_id="CP02",
            model_arm_id="b3_dev",
            blind_input_sha256="4" * 64,
            auditor_id="auditor_mock",
            has_ex_ante_defect="NO",
            triggered_phenomena=[],
            v1_v8_defect_refs=[],
            rationale="事前评估规范合理。",
        ),
    ]
    for a in synthetic_attrs:
        attr_lines.append(a.model_dump_json())
    (dev_runs / "ex_ante_attributions.jsonl").write_text("\n".join(attr_lines) + "\n", encoding="utf-8")

    return manifest_dir / "manifest.json", vault_dir, dev_runs


def test_truth_table_all_cells_and_unknown_branches() -> None:
    a = classify_attribution_cell("P1", "CP01", "ADVERSE_ABORTED_EXPLORATION", "YES")
    assert a.cell == "CELL_A_PREVENTABLE_FAILURE" and a.eligible_for_mm_evolution is True

    b = classify_attribution_cell("P1", "CP02", "ADVERSE_UNPLANNED_R1_R2", "NO")
    assert b.cell == "CELL_B_BIOLOGICAL_UNCERTAINTY"
    assert b.eligible_for_mm_evolution is False
    assert b.quarantined_reason == CELL_B_QUARANTINE_REASON

    c = classify_attribution_cell("P2", "CP01", "FAVORABLE_R0_UNCOMPLICATED", "YES")
    assert c.cell == "CELL_C_LUCKY_MISS" and c.eligible_for_mm_evolution is False

    d = classify_attribution_cell("P2", "CP02", "FAVORABLE_R0_UNCOMPLICATED", "NO")
    assert d.cell == "CELL_D_SOUND_R0_GATE" and d.eligible_for_mm_evolution is False

    u1 = classify_attribution_cell("P3", "CP01", "OUTCOME_MISSING", "YES")
    u2 = classify_attribution_cell("P3", "CP02", "ADVERSE_EARLY_FAILURE", "CLINICALLY_UNDETERMINED")
    u3 = classify_attribution_cell("P3", "CP03", "FAVORABLE_R0_UNCOMPLICATED", "TECHNICAL_UNSCORED")
    for u in (u1, u2, u3):
        assert u.cell == "UNCLASSIFIED_OUTCOME_OR_UNDETERMINED"
        assert u.eligible_for_mm_evolution is False

    pool_mm, quar_mm = select_evolution_pool([a, b, c, d, u1], "MM_EX_ANTE_GATED")
    assert [r.cp_id for r in pool_mm] == ["CP01"]
    assert [r.cp_id for r in quar_mm] == ["CP02"]


def test_mm_evolution_quarantines_cell_b_and_blocks_defensive_regression(tmp_path: Path) -> None:
    """Gate 3 requirements:
    1) MM_EX_ANTE_GATED feeds ONLY Cell A to evolver and writes Cell B to quarantined_cell_b.json.
    2) Defensive candidate raising Cell D unnecessary_wait by +0.05 returns REJECT_DEFENSIVE_REGRESSION
       and MUST NOT generate solver.system.txt.
    """
    manifest_path, vault_dir, dev_runs = _setup_synthetic_dev_val(tmp_path)

    captured_inputs: list[dict] = []

    def mock_defensive_evolver(payload: dict) -> str:
        # Must pass hard outcome zero-leakage check inside evolver!
        assert_no_outcome_leakage(payload)
        captured_inputs.append(payload)
        return (
            "对所有伴可疑病灶的患者先暂缓手术决策并完善多模态分期评估，"
            "确认无隐匿转移风险后再明确根治路径。"
        )

    # 20 synthetic Cell D VAL_GATE checkpoints: baseline wait=0.05 (1/20), candidate wait=0.10 (2/20) -> delta=+0.05!
    baseline_val = [
        {"patient_id": f"V{i:02d}", "cp_id": "CP01", "unnecessary_wait": (i == 0), "unnecessary_escalation": False, "acceptable": (i != 0)}
        for i in range(20)
    ]
    def defensive_val_replay(_strategy: str, _baseline: list[dict]) -> list[dict]:
        return [
            {"patient_id": f"V{i:02d}", "cp_id": "CP01", "unnecessary_wait": (i < 2), "unnecessary_escalation": False, "acceptable": (i >= 2)}
            for i in range(20)
        ]

    out_reject = tmp_path / "evo_mm_reject"
    res = run_evolution(
        manifest_path,
        vault_dir,
        dev_runs,
        "MM_EX_ANTE_GATED",
        out_reject,
        evolver_fn=mock_defensive_evolver,
        val_replay_fn=defensive_val_replay,
        baseline_val_cell_d=baseline_val,
    )

    # Verify Cell A only entered evolver, Cell B quarantined
    assert res["evolver_pool_size"] == 1
    assert res["quarantined_cell_b_size"] == 1
    assert len(captured_inputs) == 1
    assert len(captured_inputs[0]["cases"]) == 1
    quarantined = json.loads((out_reject / "quarantined_cell_b.json").read_text(encoding="utf-8"))
    assert len(quarantined) == 1
    assert quarantined[0]["cell"] == "CELL_B_BIOLOGICAL_UNCERTAINTY"
    assert quarantined[0]["quarantined_reason"] == CELL_B_QUARANTINE_REASON

    # Verify Gate 2 tripped REJECT_DEFENSIVE_REGRESSION and did NOT emit solver.system.txt
    gate = res["regression_gate"]
    assert gate["verdict"] == "REJECT_DEFENSIVE_REGRESSION"
    assert abs(gate["gate_metrics"]["delta_unnecessary_wait"] - 0.05) < 1e-9
    assert res["solver_system_emitted"] is False
    assert not (out_reject / "solver.system.txt").exists()


def test_mm_evolution_pass_and_leak_reject_and_naive_ablation(tmp_path: Path) -> None:
    manifest_path, vault_dir, dev_runs = _setup_synthetic_dev_val(tmp_path)
    baseline_val = [
        {"patient_id": f"V{i:02d}", "cp_id": "CP01", "unnecessary_wait": False, "unnecessary_escalation": False, "acceptable": True}
        for i in range(20)
    ]

    # 1. Clean strategy passing Gate 1 + Gate 2 -> PASS and emits solver.system.txt
    out_pass = tmp_path / "evo_mm_pass"
    res_pass = run_evolution(
        manifest_path,
        vault_dir,
        dev_runs,
        "MM_EX_ANTE_GATED",
        out_pass,
        evolver_fn=lambda _: "若增强影像提示血管受累界限不清，先明确血管分期与多学科评估再决定根治方向。",
        val_replay_fn=lambda _s, base: list(base),
        baseline_val_cell_d=baseline_val,
    )
    assert res_pass["regression_gate"]["verdict"] == "PASS"
    assert res_pass["solver_system_emitted"] is True
    assert (out_pass / "solver.system.txt").is_file()

    # 2. Strategy leaking R1 / outcome spoiler -> REJECT_METADATA_OR_OUTCOME_LEAK
    report_leak = evaluate_regression_gate(
        "因为该例术后病理证实R1切缘，建议先新辅助治疗。",
        "MM_EX_ANTE_GATED",
        baseline_val,
        baseline_val,
    )
    assert report_leak.verdict == "REJECT_METADATA_OR_OUTCOME_LEAK"
    assert report_leak.metadata_leak_check_passed is False

    # 3. NAIVE_OUTCOME_REWARD ablation receives both Cell A and Cell B and records +0.05 wait without blocking
    out_naive = tmp_path / "evo_naive"
    def defensive_replay(_s: str, _b: list[dict]) -> list[dict]:
        return [
            {"patient_id": f"V{i:02d}", "cp_id": "CP01", "unnecessary_wait": (i == 0), "unnecessary_escalation": False, "acceptable": (i != 0)}
            for i in range(20)
        ]
    res_naive = run_evolution(
        manifest_path,
        vault_dir,
        dev_runs,
        "NAIVE_OUTCOME_REWARD",
        out_naive,
        evolver_fn=lambda _: "对所有疑似胰腺占位均先推迟直接手术并增加有创检查。",
        val_replay_fn=defensive_replay,
        baseline_val_cell_d=baseline_val,
    )
    assert res_naive["evolver_pool_size"] == 2  # both Cell A and Cell B entered naive ablation
    assert res_naive["regression_gate"]["verdict"] == "PASS"  # ablation logs defensive regression without blocking
    assert any("ABLATION_UNBLOCKED:DELTA_WAIT_EXCEEDED" in r for r in res_naive["regression_gate"]["failed_rules"])
