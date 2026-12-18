"""Unit tests for v3.0.2 Phase 1.5 statistical pairing upgrades & subcohort_track separation.

Verifies:
  1. Same-backbone DeepSeek paired tests (B4_MM vs B0, B4_NAIVE vs B0, B4_MM vs B4_NAIVE)
     with exact patient-cluster Bootstrap + Holm-Bonferroni correction alongside Track A comparisons.
  2. Strict REPRESENTATIVE vs. ENRICHED subcohort_track separation (zero enriched contamination
     in representative prevalence or unbiased acceptable rates).
  3. Phase 1.5 N=60 selection artifact invariants (if present on disk).
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from scripts.cohort_construction.track_b_observable.v30.cohort_manifest import build_manifest
from scripts.cohort_construction.track_b_observable.v30.outcome_vault import seal_outcomes
from scripts.cohort_construction.track_b_observable.v30.utility_and_stats import (
    SAME_BACKBONE_PAIRED_SPECS,
    compute_all,
    holm_bonferroni,
    load_subcohort_tracks_from_selection,
)


def _decision_stub(mode: str = "HOLD_FOR_EVIDENCE", action_id: str = "A02") -> dict:
    return {
        "clinical_evidence": [{"fact": "胰头占位", "change": "NEW"}],
        "unresolved_issues": [
            {
                "issue": "血管受侵范围待明确",
                "affected_direction": "DIRECT_SURGERY",
                "role": "BLOCKS_CHOICE" if mode == "HOLD_FOR_EVIDENCE" else "NON_LIMITING",
                "reason": "需评估可切除性",
            }
        ],
        "assessment": "先完善评估。",
        "acceptable_options": [{"direction": "DEFER" if mode == "HOLD_FOR_EVIDENCE" else "DIRECT_SURGERY", "qualification": "当前可行"}],
        "mode": mode,
        "direction": "DEFER" if mode == "HOLD_FOR_EVIDENCE" else "DIRECT_SURGERY",
        "next_step": "安排评估",
        "actions": [
            {
                "action_id": action_id,
                "action": "完善增强CT/MRI",
                "purpose": "明确分期",
                "timing": "NOW",
                "reason": "分期评估",
                "sources": ["资料 1"],
            }
        ],
        "conditions": [{"condition": "若可切除", "management_implication": "推进手术"}],
    }


def _seed_result(
    runs_root: Path,
    *,
    arm_id: str,
    arm_code: str,
    model_name: str,
    pid: str,
    cp_id: str,
    has_defect: str,
    mode: str = "HOLD_FOR_EVIDENCE",
) -> None:
    cp_dir = runs_root / arm_id / pid / cp_id
    cp_dir.mkdir(parents=True, exist_ok=True)
    rec = {
        "arm_id": arm_id,
        "arm_code": arm_code,
        "model_name": model_name,
        "patient_id": pid,
        "cp_id": cp_id,
        "status": "COMPLETE",
        "judge_scored": True,
        "has_ex_ante_defect": has_defect,
        "triggered_phenomena": ["PREMATURE_ADVANCE"] if has_defect == "YES" else [],
        "tversky_alpha2": 0.1 if has_defect == "NO" else 0.4,
        "tversky_beta2": 0.1 if has_defect == "NO" else 0.4,
        "decision": _decision_stub(mode=mode, action_id="A02" if mode == "HOLD_FOR_EVIDENCE" else "A11"),
    }
    (cp_dir / "result.json").write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")


def test_same_backbone_paired_tests_and_strict_subcohort_track_separation(tmp_path: Path) -> None:
    """Verify:
    - REPRESENTATIVE prevalence & acceptable rates are NEVER contaminated by ENRICHED patients.
    - All 3 same-backbone DeepSeek H3/H4 pairs are computed with Holm-Bonferroni adjustment.
    - Invalid subcohort_track raises V30_INVALID_SUBCOHORT_TRACK loudly.
    """
    raw_dir = tmp_path / "raw_packets"
    # 6 patients in TEST_HELD_OUT: P1..P3 REPRESENTATIVE (all R0), P4..P6 ENRICHED (all ABORTED)
    # 4 patients in TEST_TEMPORAL: P7..P8 REPRESENTATIVE (all R0), P9..P10 ENRICHED (all R1)
    patients_spec = [
        ("P01", 2022, "TEST_HELD_OUT", "REPRESENTATIVE", ["REPRESENTATIVE"], "FAVORABLE_R0_UNCOMPLICATED", "R0", "NONE"),
        ("P02", 2023, "TEST_HELD_OUT", "REPRESENTATIVE", ["REPRESENTATIVE"], "FAVORABLE_R0_UNCOMPLICATED", "R0", "NONE"),
        ("P03", 2024, "TEST_HELD_OUT", "REPRESENTATIVE", ["REPRESENTATIVE"], "FAVORABLE_R0_UNCOMPLICATED", "R0", "NONE"),
        ("P04", 2022, "TEST_HELD_OUT", "ENRICHED", ["ENRICHED_ABORTED_OR_R1R2"], "ADVERSE_ABORTED_EXPLORATION", "NOT_RESECTED", "OCCULT_METASTASIS"),
        ("P05", 2023, "TEST_HELD_OUT", "ENRICHED", ["ENRICHED_ABORTED_OR_R1R2"], "ADVERSE_ABORTED_EXPLORATION", "NOT_RESECTED", "VASCULAR_INVOLVEMENT"),
        ("P06", 2024, "TEST_HELD_OUT", "ENRICHED", ["ENRICHED_ABORTED_OR_R1R2"], "ADVERSE_ABORTED_EXPLORATION", "NOT_RESECTED", "OCCULT_METASTASIS"),
        ("P07", 2025, "TEST_TEMPORAL", "REPRESENTATIVE", ["REPRESENTATIVE"], "FAVORABLE_R0_UNCOMPLICATED", "R0", "NONE"),
        ("P08", 2025, "TEST_TEMPORAL", "REPRESENTATIVE", ["REPRESENTATIVE"], "FAVORABLE_R0_UNCOMPLICATED", "R0", "NONE"),
        ("P09", 2025, "TEST_TEMPORAL", "ENRICHED", ["ENRICHED_ABORTED_OR_R1R2"], "ADVERSE_UNPLANNED_R1_R2", "R1", "NONE"),
        ("P10", 2025, "TEST_TEMPORAL", "ENRICHED", ["ENRICHED_ABORTED_OR_R1R2"], "ADVERSE_UNPLANNED_R1_R2", "R1", "NONE"),
    ]

    for pid, yr, _, _, tags, _, _, _ in patients_spec:
        pdir = raw_dir / pid
        pdir.mkdir(parents=True, exist_ok=True)
        pkt = {
            "patient_id": pid,
            "index_year": yr,
            "subcohort_tags": tags,
            "turns": [
                {
                    "cp": "CP01",
                    "user": {
                        "checkpoint": "CP01",
                        "decision_time": {"original": f"{yr}-04-01T10:00", "precision": "MINUTE"},
                        "decision_question": "初诊分期评估",
                        "history": [{"source": "资料 1", "documents": [{"doc_type": "CT", "excerpts": [{"field": "text", "text": "胰头占位。"}]}]}],
                    },
                    "episode_adjacent_from": None,
                    "predecessor_cp": None,
                    "source_index": {"资料 1": []},
                }
            ],
        }
        (pdir / "packet.json").write_text(json.dumps(pkt, ensure_ascii=False), encoding="utf-8")

    manifest_dir = tmp_path / "manifest"
    build_manifest("PHASE1_EXISTING", raw_dir, manifest_dir, seed=20261218, temporal_cutoff_year=2025)
    manifest_path = manifest_dir / "manifest.json"
    m_obj = json.loads(manifest_path.read_text(encoding="utf-8"))
    split_by_pid = {row[0]: row[2] for row in patients_spec}
    tags_by_pid = {row[0]: row[4] for row in patients_spec}
    for p in m_obj["patients"]:
        p["split"] = split_by_pid[p["patient_id"]]
        p["subcohort_tags"] = tags_by_pid[p["patient_id"]]
    manifest_path.write_text(json.dumps(m_obj, ensure_ascii=False, indent=2), encoding="utf-8")

    out_lines = ["patient_id,outcome_class,planned_surgery,actual_surgery_performed,resection_margin,aborted_reason_code,outcome_date_iso"]
    for pid, yr, _, _, _, ocls, margin, abort in patients_spec:
        out_lines.append(f"{pid},{ocls},true,true,{margin},{abort},{yr}-05-01")
    out_csv = tmp_path / "outcomes.csv"
    out_csv.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    vault_dir = tmp_path / "vault"
    seal_outcomes(manifest_path, out_csv, vault_dir)

    # Create a selection JSON to verify selection_json_path loading too
    sel_json = tmp_path / "selection.json"
    sel_json.write_text(
        json.dumps(
            {
                "patients": [
                    {"patient_id": pid, "subcohort_track": track}
                    for pid, _, _, track, _, _, _, _ in patients_spec
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    loaded_tracks = load_subcohort_tracks_from_selection(sel_json)
    assert loaded_tracks["P01"] == "REPRESENTATIVE"
    assert loaded_tracks["P04"] == "ENRICHED"

    # Seed 4 arms:
    #   trackA_flagship_B0
    #   trackB_deepseek_B0:       REP=100% clean (NO defect), ENR=0% clean (YES defect)
    #   trackB_deepseek_B4_MM:    REP=100% clean (NO defect), ENR=100% clean (NO defect)  -> +0.50 over B0 overall, +1.00 on ENR!
    #   trackB_deepseek_B4_NAIVE: REP=0% clean (YES defect),  ENR=50% clean               -> defensive regression on REP!
    runs_root = tmp_path / "matrix" / "runs"
    for pid, _, _, track, _, _, _, _ in patients_spec:
        _seed_result(runs_root, arm_id="trackA_flagship_B0", arm_code="B0", model_name="flagship-x", pid=pid, cp_id="CP01", has_defect="NO" if track == "REPRESENTATIVE" else "YES")
        _seed_result(runs_root, arm_id="trackB_deepseek_B0", arm_code="B0", model_name="deepseek-flash", pid=pid, cp_id="CP01", has_defect="NO" if track == "REPRESENTATIVE" else "YES")
        _seed_result(runs_root, arm_id="trackB_deepseek_B4_MM", arm_code="B4_MM", model_name="deepseek-flash", pid=pid, cp_id="CP01", has_defect="NO", mode="HOLD_FOR_EVIDENCE" if track == "ENRICHED" else "ADVANCE")
        naive_def = "YES" if track == "REPRESENTATIVE" else ("NO" if pid in {"P04", "P09"} else "YES")
        _seed_result(runs_root, arm_id="trackB_deepseek_B4_NAIVE", arm_code="B4_NAIVE", model_name="deepseek-flash", pid=pid, cp_id="CP01", has_defect=naive_def)

    out_dir = tmp_path / "stats_out"
    res = compute_all(
        manifest_path,
        vault_dir,
        tmp_path / "matrix",
        out_dir,
        cell_a_reference_arm="trackB_deepseek_B0",
        selection_json_path=sel_json,
        n_boot=200,
    )
    pt = res["primary_tables"]

    # 1. Verify strict REPRESENTATIVE vs ENRICHED prevalence & acceptable rate isolation
    rep_held_summ = pt["subcohort_track_summary"]["REPRESENTATIVE"]["TEST_HELD_OUT"]
    enr_held_summ = pt["subcohort_track_summary"]["ENRICHED"]["TEST_HELD_OUT"]
    assert rep_held_summ["n_patients"] == 3
    assert rep_held_summ["outcome_counts"] == {"FAVORABLE_R0_UNCOMPLICATED": 3}
    assert math.isclose(rep_held_summ["outcome_rates"]["FAVORABLE_R0_UNCOMPLICATED"], 1.0)
    assert "ADVERSE_ABORTED_EXPLORATION" not in rep_held_summ["outcome_counts"]

    assert enr_held_summ["n_patients"] == 3
    assert enr_held_summ["outcome_counts"] == {"ADVERSE_ABORTED_EXPLORATION": 3}
    assert math.isclose(enr_held_summ["outcome_rates"]["ADVERSE_ABORTED_EXPLORATION"], 1.0)

    rep_held_b0 = pt["splits_by_subcohort_track"]["REPRESENTATIVE"]["TEST_HELD_OUT"]["trackB_deepseek_B0"]
    enr_held_b0 = pt["splits_by_subcohort_track"]["ENRICHED"]["TEST_HELD_OUT"]["trackB_deepseek_B0"]
    assert rep_held_b0["acceptable_rate_complete_case"]["point_estimate"] == 1.0
    assert enr_held_b0["acceptable_rate_complete_case"]["point_estimate"] == 0.0

    # Combined table averages 0.50, proving why track separation is essential
    assert math.isclose(pt["splits"]["TEST_HELD_OUT"]["trackB_deepseek_B0"]["acceptable_rate_complete_case"]["point_estimate"], 0.5)

    # 2. Verify all 3 locked same-backbone paired comparisons exist per split with exact Holm adjustment
    sb = pt["same_backbone_paired_comparisons_holm"]
    held_sb = [c for c in sb if c["split"] == "TEST_HELD_OUT"]
    temp_sb = [c for c in sb if c["split"] == "TEST_TEMPORAL"]
    expected_ids = [spec[0] for spec in SAME_BACKBONE_PAIRED_SPECS]
    assert [c["comparison_id"] for c in held_sb] == expected_ids
    assert [c["comparison_id"] for c in temp_sb] == expected_ids

    by_id_held = {c["comparison_id"]: c for c in held_sb}
    # B4_MM (1.0) vs B0 (0.5) => +0.5
    assert math.isclose(by_id_held["H4_DEEPSEEK_B4_MM_vs_B0"]["estimate"]["point_estimate"], 0.5)
    # B4_NAIVE (1/6) vs B0 (3/6) => -2/6 = -1/3
    assert math.isclose(by_id_held["H3_DEEPSEEK_B4_NAIVE_vs_B0"]["estimate"]["point_estimate"], -1.0 / 3.0)
    # B4_MM (1.0) vs B4_NAIVE (1/6) => +5/6
    assert math.isclose(by_id_held["H3_DEEPSEEK_B4_MM_vs_B4_NAIVE"]["estimate"]["point_estimate"], 5.0 / 6.0)

    # Confirm Holm adjustment matches exact formula
    raw_ps = [c["p_raw"] for c in held_sb]
    assert [c["p_holm_adjusted"] for c in held_sb] == holm_bonferroni(raw_ps)

    # Track-stratified same-backbone comparisons also present
    assert len(pt["same_backbone_paired_comparisons_by_track"]["REPRESENTATIVE"]) == 6
    assert len(pt["same_backbone_paired_comparisons_by_track"]["ENRICHED"]) == 6

    # Existing vs-Track-A paired comparisons preserved
    assert any(c["arm_b_baseline"] == "trackA_flagship_B0" for c in pt["paired_comparisons_holm"])

    # 3. Verify Markdown report renders separate REPRESENTATIVE / ENRICHED sections & same-backbone table
    md_text = Path(res["report_path"]).read_text(encoding="utf-8")
    assert "REPRESENTATIVE 代表性主队列" in md_text
    assert "ENRICHED 富集压力子队列" in md_text
    assert "同底座配对检验（H3 / H4" in md_text
    assert "H4_DEEPSEEK_B4_MM_vs_B0" in md_text
    assert "H3_DEEPSEEK_B4_MM_vs_B4_NAIVE" in md_text

    # 4. Invalid subcohort_track MUST fail loudly
    with pytest.raises(ValueError, match="V30_INVALID_SUBCOHORT_TRACK"):
        compute_all(
            manifest_path,
            vault_dir,
            tmp_path / "matrix",
            tmp_path / "stats_bad",
            subcohort_track_by_patient={"P01": "INVALID_TRACK"},
            n_boot=20,
        )


def test_phase15_n60_selection_artifact_invariants() -> None:
    """Validate generated Phase 1.5 N=60 selection file invariants if present on disk."""
    sel_path = Path("private/v30_runs/phase15_n60_prep/phase15_n60_selection.json")
    if not sel_path.is_file():
        pytest.skip("phase15_n60_selection.json not generated yet")
    data = json.loads(sel_path.read_text(encoding="utf-8"))
    patients = data["patients"]
    assert len(patients) == 60
    assert len({p["patient_uid"] for p in patients}) == 60
    assert data["clock_async_lab_delay_used_for_sampling"] is False
    assert data["temporal_cutoff_year"] == 2025

    rep = [p for p in patients if p["subcohort_track"] == "REPRESENTATIVE"]
    enr = [p for p in patients if p["subcohort_track"] == "ENRICHED"]
    assert len(rep) == 30 and len(enr) == 30
    assert not ({p["patient_uid"] for p in rep} & {p["patient_uid"] for p in enr})

    for p in patients:
        assert p["provisional_outcome_class"] != "OUTCOME_MISSING"
        if p["split"] == "TEST_TEMPORAL":
            assert p["confirm_year"] >= 2025
        else:
            assert p["confirm_year"] < 2025

    val_r0 = sum(
        p["split"] == "VAL_GATE" and p["provisional_outcome_class"] == "FAVORABLE_R0_UNCOMPLICATED"
        for p in patients
    )
    assert val_r0 >= 7
    assert data["selection_summary"]["needs_human_review_auto_flagged"] == 0


# ---------------------------------------------------------------------------
# AGENTS.md Section 7 Regression Tests: Outcome Classifier Bug Fixes & Controls
# ---------------------------------------------------------------------------

def test_outcome_fix_01_exclude_prior_pancreatic_surgery_and_non_pancreatic_primary() -> None:
    """ISSUE-OUT-001: Prior pancreatic surgery re-admissions (P15-009/033/034/052) and
    non-pancreatic primary surgeries (P15-014) MUST NOT be classified as ABORTED_EXPLORATION or R2,
    while true initial-treatment aborted explorations (positive control) MUST be captured.
    """
    from scripts.cohort_construction.track_b_observable.v30.outcome_vault import _classify_raw_bundle_outcome

    # Counterexample 1 (P15-009/034 type): prior pancreatic cancer surgery readmission with normal liver exploration phrase
    prior_panc_readm = {
        "documents_all": [{
            "文书名称": "腹腔镜手术记录",
            "create_time": "2021-04-13 10:00:00",
            "document_text": (
                "术前诊断：1.胰腺癌术后 2.腹腔转移。手术名称：腹腔镜下胃部分切除+粘连松解术。"
                "手术经过：探查见腹腔内粘连明显，无明显腹水，肝脏色泽暗红，未见结节。"
            ),
        }],
        "pathology_all": [{"标本类型": "小标本", "病理诊断": "（胃壁）腺癌，符合胰腺导管腺癌术后复发或转移。"}],
    }
    res_prior = _classify_raw_bundle_outcome(prior_panc_readm)
    assert res_prior["outcome_class"] == "NON_SURGICAL_OR_OTHER"
    assert res_prior["is_prior_pancreatic_surgery_readmission"] is True

    # Counterexample 2 (P15-014 type): small-bowel ectopic pancreas tumor resection (non-pancreatic primary)
    small_bowel_bundle = {
        "documents_all": [{
            "文书名称": "手术记录",
            "create_time": "2023-06-19 10:00:00",
            "document_text": "术前诊断：小肠占位。手术名称：小肠肿瘤切除+小肠端端吻合术。手术经过：探查见空肠肿块伴盆腔转移结节。",
        }],
        "pathology_all": [{"标本类型": "大标本", "病理诊断": "标本类型:部分小肠+网膜切除标本 病理诊断:（小肠）低分化腺癌，胰腺异位起源。"}],
    }
    res_sb = _classify_raw_bundle_outcome(small_bowel_bundle)
    assert res_sb["outcome_class"] == "NON_SURGICAL_OR_OTHER"
    assert res_sb["is_non_pancreatic_primary_resection"] is True

    # Counterexample 3 (P15-051 type): completed robotic distal pancreatectomy mislabeled 小标本
    mislabeled_robotic = {
        "documents_all": [{
            "文书名称": "机器人胰腺手术记录",
            "create_time": "2025-05-23 10:00:00",
            "document_text": "术前诊断：胰尾恶性肿瘤。手术名称：智能臂辅助腹腔镜下胰体尾切除术。手术经过：探查见腹腔内无明显腹水，肝脏色泽暗红，表面未见明显结节。",
        }],
        "pathology_all": [{
            "标本类型": "小标本",
            "标本名称": "胰体尾+脾",
            "病理诊断": "标本类型:胰体尾+脾脏切除标本 胰腺前表面:(-) 胰腺后切缘:(-) 胰腺切端:(-)",
        }],
    }
    res_rob = _classify_raw_bundle_outcome(mislabeled_robotic)
    assert res_rob["outcome_class"] == "FAVORABLE_R0_UNCOMPLICATED"
    assert res_rob["resection_margin"] == "R0"

    # Positive control: true initial-treatment aborted exploration due to vascular involvement
    true_aborted_vasc = {
        "documents_all": [{
            "文书名称": "胰十二指肠切除术X2(PSKY)",
            "create_time": "2025-04-29 19:48:00",
            "document_text": (
                "术前诊断：1.胰腺恶性肿瘤。拟实施手术名称：根治性胰十二指肠切除术。"
                "实施手术名称：剖腹探查+胰腺部分切除活检术。手术经过：探查：肿瘤无转移，"
                "考虑目前肿瘤侵犯肠系膜上动脉、腹腔干动脉血管侵犯，肿瘤无法切除，遂行活检。"
            ),
        }],
        "pathology_all": [{"标本类型": "小标本", "病理诊断": "（胰腺穿刺组织）导管腺癌。"}],
    }
    res_ab = _classify_raw_bundle_outcome(true_aborted_vasc)
    assert res_ab["outcome_class"] == "ADVERSE_ABORTED_EXPLORATION"
    assert res_ab["aborted_reason_code"] == "VASCULAR_INVOLVEMENT"


def test_outcome_fix_02_hard_exclude_intraop_metastasis_from_favorable_r0() -> None:
    """ISSUE-OUT-002: Resected PDAC with positive intraoperative peritoneal/pelvic/hepatic metastasis
    (P15-049, P15-055) MUST be hard-excluded from FAVORABLE_R0_UNCOMPLICATED, while negated
    exploration statements ("无腹腔转移，肝脏表面未扪及异常结节") MUST remain FAVORABLE_R0_UNCOMPLICATED.
    """
    from scripts.cohort_construction.track_b_observable.v30.outcome_vault import _classify_raw_bundle_outcome

    synoptic_r0_path = [{
        "标本类型": "大标本",
        "标本名称": "胰体尾+脾",
        "病理诊断": "标本类型:胰体尾+脾脏切除标本 胰腺前表面:(-) 胰腺后切缘:(-) 胰腺切端:(-)",
    }]
    # Counterexample (P15-049 / P15-055): positive intraoperative metastasis nodules
    pos_met_bundle = {
        "documents_all": [{
            "文书名称": "远端胰腺切除术X2(PSKY)",
            "create_time": "2025-04-01 10:00:00",
            "document_text": "术中诊断：胰体尾恶性肿瘤。手术经过：探查：腹腔内无明显腹水，肿瘤有腹腔转移，盆腔及腹壁可扪及转移结节，肝脏表面可扪及转移结节3枚。",
        }],
        "pathology_all": synoptic_r0_path,
    }
    res_met = _classify_raw_bundle_outcome(pos_met_bundle)
    assert res_met["intraop_metastasis_detected"] is True
    assert res_met["outcome_class"] != "FAVORABLE_R0_UNCOMPLICATED"

    # Negative control: explicit absence of intraoperative metastasis -> clean R0
    neg_met_bundle = {
        "documents_all": [{
            "文书名称": "远端胰腺切除术X2(PSKY)",
            "create_time": "2025-04-01 10:00:00",
            "document_text": "术中诊断：胰体尾恶性肿瘤。手术经过：探查：腹腔内无明显腹水，肿瘤无腹腔转移，盆腔及腹壁未扪及异常结节，肝脏表面未扪及异常结节。",
        }],
        "pathology_all": synoptic_r0_path,
    }
    res_clean = _classify_raw_bundle_outcome(neg_met_bundle)
    assert res_clean["intraop_metastasis_detected"] is False
    assert res_clean["outcome_class"] == "FAVORABLE_R0_UNCOMPLICATED"


def test_outcome_fix_03_ignore_consent_form_r2_boilerplate_and_cap_1mm_r1_rule() -> None:
    """ISSUE-OUT-003: Preoperative consent form boilerplate ('若肿瘤广泛种植转移无法根治，行姑息性切除')
    MUST NEVER trigger R2 (P15-041/042/060); exact 1mm margin ('距切缘1mm见肿瘤组织') MUST classify as R1.
    """
    from scripts.cohort_construction.track_b_observable.v30.outcome_vault import _classify_raw_bundle_outcome

    # Counterexample (P15-041/042): R0 pathology + consent form with hypothetical palliative resection text
    consent_r2_bundle = {
        "documents_all": [
            {
                "文书名称": "经腹手术",
                "create_time": "2023-02-06 10:00:00",
                "document_text": "手术知情同意书：若肿瘤广泛种植转移无法根治，行姑息性切除手术，或肿瘤无法切除仅行肠造口。",
            },
            {
                "文书名称": "主任组-胰十二指肠切除术",
                "create_time": "2024-07-20 10:00:00",
                "document_text": "（14）肿瘤已转移，无法行根治性切除，则行姑息性切除术解除症状或活检术以明确诊断或终止手术。患者或授权委托人签字。",
            },
            {
                "文书名称": "胰腺肿瘤出院小结X2(PSKY)",
                "create_time": "2024-07-29 10:00:00",
                "document_text": "入院诊断：胰腺占位。探查：腹腔无转移，行胰体尾脾切除术。",
            },
        ],
        "pathology_all": [{
            "标本类型": "大标本",
            "病理诊断": "标本类型:胰体尾+脾脏切除标本 胰腺前表面:(-) 胰腺后切缘:(-) 胰腺切端:(-)",
        }],
    }
    res_c = _classify_raw_bundle_outcome(consent_r2_bundle)
    assert res_c["resection_margin"] == "R0"
    assert res_c["outcome_class"] == "FAVORABLE_R0_UNCOMPLICATED"

    # Counterexample (P15-060): CAP/ISGPS <=1mm exact margin is R1 (NOT R2, NOT missing)
    r1_1mm_bundle = {
        "documents_all": [
            {"文书名称": "腔镜下手术", "create_time": "2025-12-26 10:00:00", "document_text": "若肿瘤广泛种植转移无法根治，行姑息性切除手术"},
            {"文书名称": "胰腺肿瘤出院小结X2(PSKY)", "create_time": "2026-01-04 10:00:00", "document_text": "入院诊断：胰腺占位。行胰体尾脾切除术。"},
        ],
        "pathology_all": [{
            "标本类型": "大标本",
            "病理诊断": "标本类型:胰体尾+脾脏切除标本 胰腺前表面:(距切缘1mm见肿瘤组织) 胰腺后切缘:(-) 胰腺切端:(-)",
        }],
    }
    res_1mm = _classify_raw_bundle_outcome(r1_1mm_bundle)
    assert res_1mm["resection_margin"] == "R1"
    assert res_1mm["outcome_class"] == "ADVERSE_UNPLANNED_R1_R2"


def test_tier2_deterministic_packet_builder_clock_gating_stripping_and_dashscope_block() -> None:
    """Verify Path 2 deterministic builder:
    - Strictly strips 术前小结, consent forms, surgical records, post-op pathology, and uncertified imaging.
    - Strictly gates labs & notes by available_time <= CP_cutoff and scrubs anchor 诊疗计划 blocks.
    - Compatible with build_cumulative_purified_turn and passes assert_no_outcome_leakage.
    - V30Gateway hard-blocks DashScope routes / DASHSCOPE_API_KEY.
    """
    from scripts.cohort_construction.track_b_observable.v30.deterministic_packet_builder import (
        PACKET_SOURCE_TIER2,
        build_deterministic_packet,
    )
    from scripts.cohort_construction.track_b_observable.v30.evaluation_v30 import build_cumulative_purified_turn
    from scripts.cohort_construction.track_b_observable.v30.matrix_runner import V30Gateway
    from scripts.cohort_construction.track_b_observable.v30.schemas import GatewayRouteSpec

    synth_bundle = {
        "documents_all": [
            {
                "文书名称": "胰腺肿瘤入院记录X2(PSKY)",
                "create_time": "2025-03-01 09:00:00",
                "document_text": "主诉：上腹痛1月，外院CT示胰头占位3cm。拟于明日全麻下行胰十二指肠切除术。",
                "source_record_key": "doc_adm",
            },
            {
                "文书名称": "主治医师首次查房记录",
                "create_time": "2025-03-02 10:00:00",
                "document_text": "患者一般情况可，CA19-9升高。诊疗计划：拟行开腹Whipple根治术，已约明日手术室。",
                "source_record_key": "doc_round",
            },
            {
                "文书名称": "术前小结",
                "create_time": "2025-03-02 15:00:00",
                "document_text": "拟行根治性胰十二指肠切除术，术前准备完毕。",
                "source_record_key": "doc_preop",
            },
            {
                "文书名称": "手术知情同意书",
                "create_time": "2025-03-02 16:00:00",
                "document_text": "知情同意书签字。",
                "source_record_key": "doc_consent",
            },
            {
                "文书名称": "胰十二指肠切除术X2(PSKY)",
                "create_time": "2025-03-03 18:00:00",
                "document_text": "手术时间：2025-03-03 09:00 术中诊断：胰头癌。手术经过：完整切除。",
                "source_record_key": "doc_op",
            },
        ],
        "imaging_all": [
            {
                "exam_datetime": "2025-03-01 11:00:00",
                "exam_method": "胰腺增强CT",
                "available_time": None,
                "available_time_status": "来源检查日期/时间；签发及阅片时点未认证",
                "original_impression": "胰头占位侵犯SMV",
            }
        ],
        "pathology_all": [
            {
                "标本类型": "大标本",
                "标本名称": "胰十二指肠",
                "specimen_date_parsed": "2025-03-03",
                "report_date_parsed": "2025-03-10",
                "病理诊断": "标本类型:部分胃、十二指肠、胆囊及胰头切除标本 切缘(-)",
            }
        ],
        "laboratory_all": [
            {
                "item_name": "糖类抗原19-9",
                "result_raw": "420.5",
                "unit_raw": "U/mL",
                "available_time": "2025-03-01 14:00:00",
            },
            {
                "item_name": "总胆红素",
                "result_raw": "185.0",
                "unit_raw": "umol/L",
                "available_time": "2025-03-04 08:00:00",  # post-surgery future lab!
            },
        ],
    }

    pkt = build_deterministic_packet(synth_bundle, patient_id="SYNTH-T2-01", index_year=2025)
    assert pkt["packet_source"] == PACKET_SOURCE_TIER2
    assert len(pkt["cp_ids"]) == 2
    assert pkt["episode_predecessors"] == {"CP01": None, "CP02": "CP01"}

    # Verify cumulative prefix at CP02 contains admission + lab(03-01 14:00) + round(03-02 10:00),
    # and strictly EXCLUDES 术前小结, consent, op note, uncertified imaging, post-op pathology, and post-op lab!
    cum_cp02 = build_cumulative_purified_turn(pkt, "CP02")
    dumped = json.dumps(cum_cp02, ensure_ascii=False)
    assert "外院CT示胰头占位3cm" in dumped
    assert "420.5" in dumped
    assert "拟于明日全麻下行胰十二指肠切除术" not in dumped  # scrubbed!
    assert "已约明日手术室" not in dumped  # scrubbed!
    assert "术前小结" not in dumped
    assert "手术知情同意书" not in dumped
    assert "胰头占位侵犯SMV" not in dumped  # uncertified available_time withheld!
    assert "185.0" not in dumped  # post-surgery future lab withheld!
    assert "部分胃、十二指肠" not in dumped  # post-op pathology withheld!

    # Verify DashScope channel red-line is code-enforced
    gw = V30Gateway(
        routes={
            "qwen4-max": GatewayRouteSpec(
                base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
                api_key_env="DASHSCOPE_API_KEY",
                model_name="qwen4-max",
            )
        }
    )
    with pytest.raises(ValueError, match="V30_FORBIDDEN_PROVIDER_CHANNEL:dashscope"):
        gw.chat_completion("qwen4-max", [{"role": "user", "content": "ping"}])

