import pytest

from .v07 import (
    anonymous_reference_request,
    claim_audit_request,
    reference_for_claim_audit,
    rq3_review_request,
    rq3_transition,
)
from .doctor_pilot_v07 import page_html, shift_and_redact


def test_claim_audit_swaps_only_anonymous_candidates_and_keeps_mapping_private():
    clinical = {"时点": [{"decision_time": "第2时点", "history": []}]}
    reference = {"stage1": {"unknowns": ["合成未知"]}, "stage2": {"behavior_findings": []}}
    claim = {"issue": "合成问题", "suggestion": "合成修正"}
    target = {"assessment": "合成目标方案"}
    alternate = {"assessment": "合成另一方案"}

    original, original_mapping = claim_audit_request(
        clinical, reference, claim, target, alternate, "original")
    swapped, swapped_mapping = claim_audit_request(
        clinical, reference, claim, target, alternate, "swapped")

    assert set(original) == {"clinical_timeline", "independent_reference", "feedback_claim", "anonymous_candidates"}
    assert {key: value for key, value in original.items() if key != "anonymous_candidates"} == {
        key: value for key, value in swapped.items() if key != "anonymous_candidates"}
    assert original["anonymous_candidates"] == {"A": target, "B": alternate}
    assert swapped["anonymous_candidates"] == {"A": alternate, "B": target}
    assert original_mapping == {"A": "target", "B": "alternate"}
    assert swapped_mapping == {"A": "alternate", "B": "target"}
    assert "patient" not in original and "method" not in original and "claim_index" not in original


def test_claim_audit_allows_a_missing_alternate_and_rejects_unknown_orientation():
    data, mapping = claim_audit_request({}, {}, {}, {"assessment": "目标"}, None, "original")

    assert data["anonymous_candidates"] == {"A": {"assessment": "目标"}, "B": None}
    assert mapping == {"A": "target", "B": "alternate"}
    with pytest.raises(ValueError, match="V07_UNKNOWN_CLAIM_ORIENTATION"):
        claim_audit_request({}, {}, {}, {}, None, "sideways")


def test_rq3_review_anonymizes_current_and_predecessor_pairs():
    current = {"baseline": {"assessment": "候选X"}, "strategy": {"assessment": "候选Y"}}
    previous = {"baseline": {"assessment": "前一X"}, "strategy": {"assessment": "前一Y"}}

    data, mapping = rq3_review_request(
        {"时点": []}, current, "CP01", previous, ["新证据"], "swapped")

    assert set(data) == {
        "clinical_timeline", "previous_checkpoint", "previous_candidates",
        "current_candidates", "evidence_changes",
    }
    assert data["current_candidates"] == {"A": current["strategy"], "B": current["baseline"]}
    assert data["previous_candidates"] == {"A": previous["strategy"], "B": previous["baseline"]}
    assert data["previous_checkpoint"] == "CP01"
    assert mapping == {"A": "strategy", "B": "baseline"}


def test_rq3_transition_restores_private_baseline_and_strategy_mapping():
    normalized = rq3_transition(
        {"raw": {"candidate_assessments": {
            "A": {"acceptability": "UNACCEPTABLE"},
            "B": {"acceptability": "ACCEPTABLE"},
        }, "preference": "B_BETTER"}},
        {"A": "baseline", "B": "strategy"},
    )

    assert normalized["transition"] == "ORIGINAL_WRONG_NEW_RIGHT"
    assert normalized["baseline_assessment"]["acceptability"] == "UNACCEPTABLE"
    assert normalized["strategy_assessment"]["acceptability"] == "ACCEPTABLE"
    assert normalized["mapped_preference"] == "strategy"


def test_rq2_reference_hides_target_roles_and_remaps_reference_items():
    first_reference = {"facts": ["合成事实"]}
    target = {"assessment": "目标"}
    alternate = {"assessment": "比较"}
    request, reference_mapping = anonymous_reference_request(
        {"时点": []}, first_reference, target, alternate, "swapped")
    structured = {
        "candidate_assessments": {"A": {"acceptability": "ACCEPTABLE"},
                                  "B": {"acceptability": "UNACCEPTABLE"}},
        "reference_issues": [{"issue_id": "I01", "candidate": "B", "nature": "EXPLICIT_DEFECT"}],
    }
    remapped = reference_for_claim_audit(
        structured, reference_mapping, {"A": "target", "B": "alternate"})

    assert set(request) == {"clinical_timeline", "first_reference", "candidate_decisions"}
    assert request["candidate_decisions"] == {"A": alternate, "B": target}
    assert reference_mapping == {"A": "alternate", "B": "target"}
    assert remapped["candidate_assessments"] == {
        "B": {"acceptability": "ACCEPTABLE"},
        "A": {"acceptability": "UNACCEPTABLE"},
    }
    assert remapped["reference_issues"][0]["candidate"] == "A"


def test_doctor_material_redacts_identifiers_and_embeds_one_anonimized_checkpoint():
    text, counts = shift_and_redact(
        "姓名：李某某，手机号13800138000，病案号：AB123456，2024-02-21。TRACKA-008。", 1)
    assert "李某某" not in text and "13800138000" not in text
    assert "AB123456" not in text and "TRACKA-008" not in text
    assert "2024-02-22" in text
    assert counts["labelled_patient_name"] == 1
    assert counts["mobile_phone"] == 1
    assert counts["labelled_identifier"] == 1
    material = {
        "material_id": "M01", "material_sha256": "synthetic-hash",
        "clinical": {"decision_question": "合成问题", "timepoint_label": "第1次记录",
                      "previous_timepoint_label": None, "source_prefix": []},
        "candidates": {
            "A": {"previous": None, "current": {"assessment": "合成方案A"}},
            "B": {"previous": None, "current": {"assessment": "合成方案B"}},
        },
    }
    page = page_html(material)
    assert "TRACKA-" not in page and "SCALE-" not in page
    assert 'const MATERIAL=' in page
    assert "researcher_mapping" not in page and '"patient"' not in page
    assert "保存初判并继续" in page and "exportData" in page
