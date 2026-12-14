from types import SimpleNamespace
from zipfile import ZipFile

from . import analysis_v07
from .analysis_v07 import (
    audit_observation,
    make_case_analysis,
    pairwise_group_verification_summary,
    rq2_tables,
)
from .v07 import DEEPSEEK


def test_pairwise_text_variation_does_not_override_matching_structured_judgment():
    task = {
        "method": "pairwise",
        "original": {
            "status": "COMPLETE",
            "raw": {
                "verdict": "SUPPORTED",
                "finding_type": "EXPLICIT_DEFECT",
                "reference_relation": "MATCHED_REFERENCE",
                "matched_reference_issue_id": "I01",
                "claim_subject": "A",
                "clinical_impact": "ACTION_OR_TIMING",
                "correction_direction": "改变候选A中的行动安排",
            },
        },
        "swapped": {
            "status": "COMPLETE",
            "raw": {
                "verdict": "SUPPORTED",
                "finding_type": "EXPLICIT_DEFECT",
                "reference_relation": "MATCHED_REFERENCE",
                "matched_reference_issue_id": "I01",
                "claim_subject": "B",
                "clinical_impact": "ACTION_OR_TIMING",
                "correction_direction": "在方案B中调整当前行动",
            },
        },
        "auditor_mappings": {
            "original": {"A": "target", "B": "alternate"},
            "swapped": {"A": "alternate", "B": "target"},
        },
    }

    observation = audit_observation(task)

    assert observation["orientation_stable"] is True
    assert observation["verification_complete"] is True
    assert observation["correction_direction_text_same_after_normalization"] is False
    assert observation["original"]["claim_subject_role"] == "target"
    assert observation["swapped"]["claim_subject_role"] == "target"
    assert observation["consensus"]["verdict"] == "SUPPORTED"


def test_single_method_supported_claim_counts_only_when_reference_issue_matched():
    task = {
        "patient": "TRACKA-001",
        "cp": "CP01",
        "repeat": 1,
        "target_available": True,
        "alternate_available": True,
        "reflection": {"status": "COMPLETE", "raw": {"findings": [{}]}},
        "contrast": {"status": "COMPLETE", "raw": {"findings": []}},
        "pairwise": {"status": "COMPLETE", "raw": {"findings": []}},
    }
    claim = {
        "patient": "TRACKA-001",
        "checkpoint": "CP01",
        "repeat": 1,
        "method": "reflection",
        "verification_complete": True,
        "orientation_stable": None,
        "correction_direction_text_same_after_normalization": None,
        "matched_target_material_defect": False,
        "supported_new_potential_issue": False,
        "consensus": {"verdict": "SUPPORTED"},
        "claim_strength": "MUST_CHANGE",
        "claim_nature": "EXPLICIT_DEFECT",
    }

    methods, _, _, _ = rq2_tables([task], {}, {}, [claim])
    reflection = next(row for row in methods if row["cohort"] == "core" and row["method"] == "reflection")

    assert reflection["supported_claims_any_reference"] == 1
    assert reflection["supported_target_material_defect_claims"] == 0
    assert reflection["orientation_stable_claim_audits"] == "NA"


def test_case_analysis_checks_reference_issues_by_composite_key():
    case = SimpleNamespace(order=["CP02"], turns=[])
    point = {
        "patient": "TRACKA-001",
        "checkpoint": "CP02",
        "model": DEEPSEEK,
        "repeat": 1,
        "replay_predecessor": None,
        "research_predecessor": None,
        "D1_mode": None,
        "D1_direction": None,
        "D2_mode": None,
        "D2_direction": None,
        "paired_rq1_response_by_candidate": "未返回",
        "D2_standalone_v1_v8": {},
    }
    analysis = {
        "t1_cases": [point],
        "claim_ledger": [],
        "target_issues": {
            ("TRACKA-001", "CP02", 1, "I01"): {"material_target_defect": True},
        },
        "rq3": [],
    }

    result = make_case_analysis(analysis, {"TRACKA-001": case}, {"TRACKA-001": "研究对象01"})

    assert "该时点至少有一条独立参考明确管理缺陷未被三种方法稳定匹配。" in result


def test_pairwise_group_verification_keeps_no_claims_separate_from_completed_tasks():
    summary, details = pairwise_group_verification_summary({"TRACKA-001": object()})

    main = next(row for row in summary if row["cohort"] == "local-review-expansion")
    assert main["planned_group_verification_tasks"] == 34
    assert main["completed_group_verification_tasks"] == 28
    assert main["no_claims_tasks"] == 6
    assert main["other_status_tasks"] == 0
    assert main["source_claims_in_completed_tasks"] > 0
    assert sum(row["planned_group_verification_tasks"] for row in summary
               if row["cohort"] == "local-review-expansion") == 34


def test_package_receipt_points_to_embedded_checksum_manifest(tmp_path, monkeypatch):
    output = tmp_path / "deliverables"
    monkeypatch.setattr(analysis_v07, "DELIVERABLES", output)
    monkeypatch.setattr(
        analysis_v07,
        "build_archive_files",
        lambda *_args: ({"example.txt": b"example"}, []),
    )

    receipt = analysis_v07.package_archive({}, {}, {})

    assert receipt["per_file_manifest"] == "SHA256SUMS.txt"
    with ZipFile(receipt["path"]) as archive:
        assert "SHA256SUMS.txt" in archive.namelist()
        assert "example.txt" in archive.namelist()
