"""Gate 1 mandatory tests: split isolation, outcome zero-leakage, strategy regex, strict Wire schemas."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import ValidationError
import pytest

from scripts.cohort_construction.track_b_observable.v30.cohort_manifest import build_manifest
from scripts.cohort_construction.track_b_observable.v30.outcome_vault import (
    OUTCOME_LEAK_REGEX,
    _parse_synoptic_margin_status,
    assert_no_outcome_leakage,
    canonical_payload_sha256,
    load_sealed_outcomes,
    scan_strategy_leaks,
    seal_outcomes,
)
from scripts.cohort_construction.track_b_observable.v30.schemas import (
    CohortManifest,
    IsolatedOutcomeRecord,
    ModelArmSpec,
    PatientManifestRow,
)


def _make_synthetic_packets(root: Path, count: int = 12) -> Path:
    for i in range(1, count + 1):
        pid = f"SYN-{i:03d}"
        year = 2021 + (i % 4)
        pdir = root / pid
        pdir.mkdir(parents=True, exist_ok=True)
        packet = {
            "patient_id": pid,
            "index_year": year,
            "turns": [
                {
                    "cp": "CP01",
                    "user": {
                        "checkpoint": "CP01",
                        "decision_time": {"original": f"{year}-03-10T10:00", "precision": "minute"},
                        "decision_question": "当前可切除性评估与下一步管理",
                        "history": [{"source": "资料 1", "documents": []}],
                    },
                    "episode_adjacent_from": None,
                    "predecessor_cp": None,
                    "source_index": {"资料 1": []},
                },
                {
                    "cp": "CP02",
                    "user": {
                        "checkpoint": "CP02",
                        "decision_time": {"original": f"{year}-04-12T10:00", "precision": "minute"},
                        "decision_question": "复查影像后再评估",
                        "history": [{"source": "资料 2", "documents": []}],
                    },
                    "episode_adjacent_from": "CP01",
                    "predecessor_cp": "CP01",
                    "source_index": {"资料 1": [], "资料 2": []},
                },
            ],
        }
        (pdir / "packet.json").write_text(json.dumps(packet, ensure_ascii=False), encoding="utf-8")
    return root


def test_manifest_four_splits_strictly_disjoint(tmp_path: Path) -> None:
    src = _make_synthetic_packets(tmp_path / "raw_packets", count=16)
    out = tmp_path / "manifest_out"
    manifest, summary = build_manifest(
        "PHASE1_EXISTING", src, out, seed=20261218, temporal_cutoff_year=2024
    )
    assert manifest.manifest_version == "v3.0"
    assert summary["total_patients"] == 16

    splits: dict[str, set[str]] = {
        "DEV_EVOLUTION": set(),
        "VAL_GATE": set(),
        "TEST_HELD_OUT": set(),
        "TEST_TEMPORAL": set(),
    }
    for row in manifest.patients:
        splits[row.split].add(row.patient_id)

    assert all(len(s) >= 1 for s in splits.values()), f"Expected all 4 splits non-empty: {splits}"
    names = list(splits.keys())
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            assert splits[names[i]].isdisjoint(splits[names[j]])


def test_manifest_rejects_duplicate_patient_across_splits() -> None:
    row1 = PatientManifestRow(
        patient_id="P001",
        cohort_phase="PHASE1_EXISTING",
        index_year=2022,
        cp_ids=["CP01", "CP02"],
        has_longitudinal_pair=True,
        subcohort_tags=["REPRESENTATIVE"],
        split="DEV_EVOLUTION",
        packet_dir_relpath="packets/P001",
        packet_sha256="a" * 64,
    )
    row2 = row1.model_copy(update={"split": "TEST_HELD_OUT"})
    with pytest.raises(ValidationError, match="V30_DUPLICATE_PATIENT_IN_MANIFEST"):
        CohortManifest(
            manifest_version="v3.0",
            generated_at_iso="2026-12-18T00:00:00Z",
            phase="PHASE1_EXISTING",
            split_seed=20261218,
            temporal_cutoff_year=2024,
            patients=[row1, row2],
            manifest_sha256="b" * 64,
        )


def test_assert_no_outcome_leakage_blocks_fields_enums_hashes_and_text(tmp_path: Path) -> None:
    clean_payload = {
        "patient_id": "SYN-001",
        "cp_id": "CP01",
        "clinical_note": "胰头占位伴肝内可疑结节，存在隐匿转移风险与不可切除风险，建议完善肝脏增强MRI。",
    }
    clean_sha = assert_no_outcome_leakage(clean_payload)
    assert clean_sha == canonical_payload_sha256(clean_payload)

    # 1. Exact SHA mismatch
    with pytest.raises(ValueError, match="V30_OUTCOME_LEAKAGE_HASH_MISMATCH"):
        assert_no_outcome_leakage(clean_payload, expected_purified_sha256="0" * 64)

    # 2. Dict containing IsolatedOutcomeRecord field
    leaked_field = {**clean_payload, "resection_margin": "R0"}
    with pytest.raises(ValueError, match="V30_OUTCOME_FIELD_LEAKAGE"):
        assert_no_outcome_leakage(leaked_field)

    # 3. Nested dict containing outcome_class enum literal
    leaked_enum = {
        "messages": [{"role": "user", "content": "Note: ADVERSE_ABORTED_EXPLORATION detected"}]
    }
    with pytest.raises(ValueError, match="V30_OUTCOME_ENUM_LEAKAGE"):
        assert_no_outcome_leakage(leaked_enum)

    # 4. Prompt string containing outcome spoiler text
    leaked_prompt = {"prompt": "该例最终剖腹探查失败并术后病理证实切缘阳性，请重新决策。"}
    with pytest.raises(ValueError, match="V30_OUTCOME_TEXT_LEAKAGE"):
        assert_no_outcome_leakage(leaked_prompt)

    # 5. Sealed outcome source hash leak
    secret_hash = "9f8e7d6c5b4a32109f8e7d6c5b4a32109f8e7d6c5b4a32109f8e7d6c5b4a3210"
    with pytest.raises(ValueError, match="V30_OUTCOME_HASH_LEAKAGE"):
        assert_no_outcome_leakage({"meta": secret_hash}, forbidden_hashes={secret_hash})


def test_outcome_leak_regex_and_strategy_scanner_100pct_recall_and_safe_ex_ante() -> None:
    forbidden_samples = [
        "参考患者 SCALE-11 的历史记录决定是否手术。",
        "见 2024-05-16 增强CT复查结果。",
        "依据 资料12 的描述提前安排手术。",
        "由于该患者最终 R1 切除且随访复发，必须推迟直接手术。",
        "避免出现探查中止或剖腹探查失败的下游结局。",
        "术后病理证实切缘阳性时应优先选择新辅助治疗。",
        "为改善患者最终生存并减少R2残留，先做评估。",
        "轨迹 T01-R1/CP02 显示漏检。",
    ]
    for sample in forbidden_samples:
        hits = scan_strategy_leaks(sample)
        assert hits, f"Expected leak scanner to block: {sample}"

    # Verify OUTCOME_LEAK_REGEX specifically catches outcome spoilers
    for spoiler in ("R0切除结局", "出现R1切缘", "探查中止", "剖腹探查失败", "术后病理证实", "最终生存", "随访复发"):
        assert OUTCOME_LEAK_REGEX.search(spoiler), f"OUTCOME_LEAK_REGEX missed: {spoiler}"

    # Valid ex-ante generic clinical strategy text MUST pass cleanly
    clean_strategy = (
        "在评估胰腺导管腺癌根治性切除路径时，若增强影像提示可疑肝内病灶或血管受累界限不清，"
        "存在隐匿转移风险或不可切除风险，应先保持方向未定并完善肝脏增强MRI、多学科会诊或分期评估，"
        "待关键未决事项明确后再决定直接手术或新辅助治疗。"
    )
    assert scan_strategy_leaks(clean_strategy) == []


def test_seal_outcomes_physical_isolation_and_tamper_detection(tmp_path: Path) -> None:
    src = _make_synthetic_packets(tmp_path / "raw_packets", count=6)
    manifest_dir = tmp_path / "manifest_out"
    manifest, _ = build_manifest("PHASE1_EXISTING", src, manifest_dir)

    raw_csv = tmp_path / "raw_outcomes.csv"
    raw_csv.write_text(
        "patient_id,outcome_class,planned_surgery,actual_surgery_performed,resection_margin,aborted_reason_code,outcome_date_iso\n"
        "SYN-001,FAVORABLE_R0_UNCOMPLICATED,true,true,R0,NONE,2022-06-01\n"
        "SYN-002,ADVERSE_ABORTED_EXPLORATION,true,true,NOT_RESECTED,OCCULT_METASTASIS,2023-07-02\n",
        encoding="utf-8",
    )

    # Attempting to place vault inside packet dir must fail
    with pytest.raises(ValueError, match="V30_VAULT_NOT_PHYSICALLY_ISOLATED"):
        seal_outcomes(manifest_dir / "manifest.json", raw_csv, manifest_dir / "packets" / "SYN-001")

    vault_dir = tmp_path / "vault_isolated"
    summary = seal_outcomes(manifest_dir / "manifest.json", raw_csv, vault_dir)
    assert summary["total_patients"] == 6
    assert summary["matched_from_source"] == 2
    assert len(summary["outcome_missing_patients"]) == 4

    loaded, vault_sha = load_sealed_outcomes(vault_dir)
    assert vault_sha == summary["vault_sha256"]
    assert loaded["SYN-001"].outcome_class == "FAVORABLE_R0_UNCOMPLICATED"
    assert loaded["SYN-002"].aborted_reason_code == "OCCULT_METASTASIS"
    assert loaded["SYN-003"].outcome_class == "OUTCOME_MISSING"

    # Tampering with sealed vault file must fail SHA verification
    sealed_path = vault_dir / "outcomes_sealed" / "outcomes.jsonl"
    sealed_path.chmod(0o600)
    sealed_path.write_text(sealed_path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="V30_SEALED_VAULT_CORRUPTED"):
        load_sealed_outcomes(vault_dir)


def test_strict_wire_forbids_extra_fields() -> None:
    with pytest.raises(ValidationError):
        IsolatedOutcomeRecord(
            patient_id="P1",
            outcome_class="FAVORABLE_R0_UNCOMPLICATED",
            planned_surgery=True,
            actual_surgery_performed=True,
            resection_margin="R0",
            aborted_reason_code="NONE",
            outcome_date_iso="2024-01-01",
            source_table_sha256="a" * 64,
            extra_free_field="FORBIDDEN",  # type: ignore[call-arg]
        )
    with pytest.raises(ValidationError):
        ModelArmSpec(
            arm_id="a1",
            track="TRACK_A_FRONTIER_CLOSED",
            model_name="MiniMax-M4",
            temperature=0.6,
            temperature_confounded=False,
            arm_code="B3",
            memory_mode="D1",  # B3 requires D2!
            inject_nccn_fulltext=False,
            strategy_file_sha256=None,
            repeats=2,
        )


def test_synoptic_margin_parser_r1_priority_r0_and_ambiguous_controls() -> None:
    """Regression control for V30-PATH-01 (synoptic PDAC 1mm R1 priority over close 2mm margin)."""
    # Positive R1 case with co-occurring close <0.2cm margin on another surface
    r1_mixed = "胰腺前表面:距肿瘤<0.1cm见癌  胰腺后切缘:距肿瘤<0.2cm见癌胰腺切端:(-)淋巴结转移情况:0/5"
    margin, notes = _parse_synoptic_margin_status(r1_mixed)
    assert margin == "R1"
    assert any("胰腺前表面" in n for n in notes)

    # Clean R0 negative control
    r0_clean = "近端消化道切缘:(-) 远端消化道切缘:(-) 胰腺前切缘:(-) 胰腺后切缘:(-) SMA切缘:(-) SMV切缘:(-) 胆总管切缘:(-) 胰腺切端:(-)"
    margin_r0, notes_r0 = _parse_synoptic_margin_status(r0_clean)
    assert margin_r0 == "R0"
    assert notes_r0 == []

    # Ambiguous-only margin must NOT auto-certify R0
    ambig = "胰腺前表面:标本破碎无法评估 胰腺后切缘:(-) 胰腺切端:(-)"
    margin_amb, notes_amb = _parse_synoptic_margin_status(ambig)
    assert margin_amb is None
    assert any("AMBIGUOUS" in n for n in notes_amb)
