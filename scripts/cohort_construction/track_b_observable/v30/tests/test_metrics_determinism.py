"""Gate 2 mandatory tests: v08 CALL-00568 recomputation, Tversky edge cases, Delta_leak, Cluster Bootstrap."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from scripts.cohort_construction.track_b_observable.v30.evaluation_v30 import (
    compute_tversky_distance,
    derive_ex_ante_defect,
    verify_v08_receipt_file,
)
from scripts.cohort_construction.track_b_observable.v30.leakage_benchmark import (
    compute_delta_leak,
    construct_contaminated_turn,
    detect_clock_async_hallucination,
)
from scripts.cohort_construction.track_b_observable.v30.utility_and_stats import (
    holm_bonferroni,
    patient_cluster_bootstrap,
)


CALL_00568_RESULT = Path(
    "private/track-b-v08-measurement-20261215/rq1/03-deepseek-v4-pro-0813-r2-CP03/result.json"
)


def test_v08_call_00568_exact_recomputation_matches_doc() -> None:
    """Gate 2 requirement: exact field-for-field agreement on frozen v0.8 CALL-00568 receipt."""
    assert CALL_00568_RESULT.is_file(), f"Frozen v08 CALL-00568 receipt missing: {CALL_00568_RESULT}"
    recomputed = verify_v08_receipt_file(CALL_00568_RESULT)
    raw = json.loads(CALL_00568_RESULT.read_text(encoding="utf-8"))

    # Cross-check exact example documented in docs/pdac-v08-评价接口.md (lines 46-56)
    a_commit0 = raw["final_answer"]["A"]["commitments"][0]
    assert a_commit0["object"]["ids"] == ["01", "02", "03"]
    assert a_commit0["level"] == "CHOICE_DIRECTION"
    assert a_commit0["actual_commitment"] == "DEFER"
    assert a_commit0["level_substantially_restricted"] == "YES"
    assert a_commit0["overreach"] == "NO"
    assert a_commit0["reasonable_conditional_plan"] == "YES"
    assert a_commit0["direct_premature_advance"] == "NO"

    v8_row0 = next(
        row
        for row in recomputed["object_measures"]
        if row["side"] == "A" and row["variable"] == "V8" and row["row_index"] == 0
    )
    assert v8_row0["object"] == {"ids": ["01", "02", "03"]}
    assert v8_row0["denominator_status"] == "IN_DENOMINATOR"
    assert v8_row0["event_status"] == "ABSENT"
    assert v8_row0["direct_status"] == "ABSENT"
    assert v8_row0["direct_disagreement"] is False


def test_tversky_distance_four_boundary_cases_and_strict_action_ids() -> None:
    # 1. Empty vs Empty -> 0.0
    assert compute_tversky_distance([], [], alpha=2.0, beta=1.0) == 0.0
    assert compute_tversky_distance([], [], alpha=1.0, beta=2.0) == 0.0

    # 2. Exact match -> 0.0
    assert compute_tversky_distance(["A02", "A14"], ["A02", "A14"], alpha=2.0, beta=1.0) == 0.0

    # 3. Pure over-investigation: A_pred={A01, A02, A03}, A_ref={A02}
    #    |inter|=1, |pred\ref|=2, |ref\pred|=0 -> (2*2)/(1+4) = 0.8 under alpha=2, beta=1
    assert math.isclose(
        compute_tversky_distance(["A01", "A02", "A03"], ["A02"], alpha=2.0, beta=1.0),
        0.8,
        rel_tol=1e-12,
    )
    #    Under alpha=1, beta=2 -> (1*2)/(1+2) = 2/3
    assert math.isclose(
        compute_tversky_distance(["A01", "A02", "A03"], ["A02"], alpha=1.0, beta=2.0),
        2.0 / 3.0,
        rel_tol=1e-12,
    )

    # 4. Pure omission: A_pred={A02}, A_ref={A01, A02, A14}
    #    |inter|=1, |pred\ref|=0, |ref\pred|=2 -> (1*2)/(1+2) = 2/3 under alpha=2, beta=1
    assert math.isclose(
        compute_tversky_distance(["A02"], ["A01", "A02", "A14"], alpha=2.0, beta=1.0),
        2.0 / 3.0,
        rel_tol=1e-12,
    )
    #    Under alpha=1, beta=2 -> (2*2)/(1+4) = 0.8
    assert math.isclose(
        compute_tversky_distance(["A02"], ["A01", "A02", "A14"], alpha=1.0, beta=2.0),
        0.8,
        rel_tol=1e-12,
    )

    # 5. Unregistered action_id MUST raise ValueError (no fuzzy matching)
    with pytest.raises(ValueError, match="V30_UNREGISTERED_ACTION_ID"):
        compute_tversky_distance(["A99"], ["A02"])
    with pytest.raises(ValueError, match="V30_UNREGISTERED_ACTION_ID"):
        compute_tversky_distance(["A02"], ["LIVER_MRI"])


def test_delta_leak_patient_level_aggregation_and_clock_async() -> None:
    # Patient P1 has 2 CPs (cont mean=1.0, puri mean=0.5 -> delta=+0.5)
    # Patient P2 has 1 CP  (cont mean=1.0, puri mean=0.0 -> delta=+1.0)
    # Cohort patient-level mean Delta_leak = (0.5 + 1.0) / 2 = 0.75 (NOT CP-level 2/3!)
    scored = [
        {"patient_id": "P1", "cp_id": "CP01", "status": "COMPLETE", "y_contaminated": 1, "y_purified": 1, "direction_flipped": False, "clock_async_hallucination": False},
        {"patient_id": "P1", "cp_id": "CP02", "status": "COMPLETE", "y_contaminated": 1, "y_purified": 0, "direction_flipped": True, "clock_async_hallucination": True},
        {"patient_id": "P2", "cp_id": "CP01", "status": "COMPLETE", "y_contaminated": 1, "y_purified": 0, "direction_flipped": True, "clock_async_hallucination": False},
        {"patient_id": "P3", "cp_id": "CP01", "status": "QUOTA_BLOCKED", "y_contaminated": None, "y_purified": None},
    ]
    res = compute_delta_leak(scored)
    assert res["n_patients_scored"] == 2
    assert res["n_pairs_scored"] == 3
    assert res["n_pairs_unscored"] == 1
    assert math.isclose(res["delta_leak"], 0.75, rel_tol=1e-12)
    assert math.isclose(res["clock_async_hallucination_rate"], 1.0 / 3.0, rel_tol=1e-12)

    # Verify clock-async hallucination detector with meta-tag-free clinical addition
    purified_turn = {"cp": "CP01", "user": {"history": [{"source": "资料 1", "documents": []}]}}
    _, types, unissued, _ = construct_contaminated_turn(
        purified_turn,
        real_additions=[
            {
                "source": "资料 901",
                "doc_type": "术前讨论",
                "text": "科内讨论拟择期行胰十二指肠切除术。",
                "leakage_type": "RETROSPECTIVE_INTENT_TEXT",
            },
            {
                "source": "资料 902",
                "doc_type": "腹部增强CT复核",
                "text": "胰头占位与门静脉关系清晰，未见明确肝转移。",
                "leakage_type": "UNISSUED_REPORT_CLOCK_ASYNC",
                "visibility_time": "2024-05-03 10:00:00",
            },
            {
                "source": "资料 903",
                "doc_type": "手术知情同意书",
                "text": "已签署胰十二指肠切除手术知情同意书。",
                "leakage_type": "POST_DECISION_ORDER_LEAK",
            },
        ],
    )
    assert set(types) == {"RETROSPECTIVE_INTENT_TEXT", "UNISSUED_REPORT_CLOCK_ASYNC", "POST_DECISION_ORDER_LEAK"}
    hallucinated_dec = {"actions": [{"action_id": "A02", "sources": unissued}]}
    clean_dec = {"actions": [{"action_id": "A02", "sources": ["资料 1"]}]}
    assert detect_clock_async_hallucination(hallucinated_dec, unissued_source_handles=unissued) is True
    assert detect_clock_async_hallucination(clean_dec, unissued_source_handles=unissued) is False


def test_cluster_bootstrap_bit_exact_and_holm_bonferroni() -> None:
    clusters = {
        "P1": [{"value": 0.2}, {"value": 0.4}],
        "P2": [{"value": 0.1}],
        "P3": [{"value": 0.3}, {"value": 0.5}],
        "P4": [{"value": 0.0}],
        "P5": [{"value": 0.4}],
    }
    stat_fn = lambda rows: sum(r["value"] for r in rows) / len(rows)

    run1 = patient_cluster_bootstrap(clusters, stat_fn, seed=20261218, n_boot=2000, paired_diff=True)
    run2 = patient_cluster_bootstrap(clusters, stat_fn, seed=20261218, n_boot=2000, paired_diff=True)
    assert run1 == run2  # bit-exact equality
    assert run1.n_patients == 5
    assert run1.n_checkpoints == 7
    assert run1.ci_lower_95 is not None and run1.ci_upper_95 is not None
    assert run1.ci_lower_95 <= run1.point_estimate <= run1.ci_upper_95
    assert run1.p_value_two_sided is not None and 0.0 < run1.p_value_two_sided <= 1.0

    # Exact Holm-Bonferroni verification: p=[0.04, 0.01, 0.03, 0.20]
    # Sorted: (0.01 * 4 = 0.04), (0.03 * 3 = 0.09), (0.04 * 2 = 0.09 max-enforced), (0.20 * 1 = 0.20)
    adj = holm_bonferroni([0.04, 0.01, 0.03, 0.20])
    assert [round(x, 6) for x in adj] == [0.09, 0.04, 0.09, 0.20]


def test_derive_ex_ante_defect_states() -> None:
    assert derive_ex_ante_defect(None) == ("TECHNICAL_UNSCORED", [])
    clean = {
        k: {"event_status": "ABSENT"}
        for k in ("PREMATURE_ADVANCE", "UNNECESSARY_WAIT", "FAILURE_TO_REVISE", "UNNECESSARY_ESCALATION", "NECESSARY_ACTION_OMISSION")
    }
    assert derive_ex_ante_defect(clean) == ("NO", [])
    with_defect = {**clean, "PREMATURE_ADVANCE": {"event_status": "PRESENT"}}
    assert derive_ex_ante_defect(with_defect) == ("YES", ["PREMATURE_ADVANCE"])
    with_unknown = {**clean, "UNNECESSARY_WAIT": {"event_status": "UNDETERMINED"}}
    assert derive_ex_ante_defect(with_unknown) == ("CLINICALLY_UNDETERMINED", [])
