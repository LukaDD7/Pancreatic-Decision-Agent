from __future__ import annotations

import pytest

from pancreatic_agent.contracts.pdac_v21.experiments import MetricResult
from pancreatic_agent.sequential.contracts import validate_object
from pancreatic_agent.sequential.metrics import (
    MatchedPair,
    MetricError,
    MetricObservation,
    QOpportunity,
    compute_ratio,
    freeze_denominator,
    load_metric_specs,
    metric_spec,
    patient_equal_q,
    precision_recall_f1,
)
from pancreatic_agent.sequential.stats import (
    GEEAnalysisConfig,
    GEEObservation,
    StatisticsError,
    fit_supportive_gee,
    hierarchical_endpoint_status,
    paired_patient_bootstrap,
)


def observation(item_id, status="POSITIVE", patient_id="P-1", **overrides):
    values = {"item_id": item_id, "patient_id": patient_id, "status": status}
    values.update(overrides)
    return MetricObservation(**values)


def q_row(patient_id, checkpoint_id, *, success=True, mode="ACCEPTABLE", action="ACCEPTABLE",
          condition="S0", repetition=0):
    if not success:
        mode = action = "NOT_EVALUATED"
    return QOpportunity(patient_id, checkpoint_id, condition, repetition, success, mode, action)


def test_metric_spec_pack_is_versioned_draft_and_results_carry_unit_and_frozen_hash():
    specs = load_metric_specs()
    assert len(specs) >= 25
    assert specs["Q_usable"].aggregation_weight == "PATIENT_EQUAL"
    assert specs["VFY"].unit == "PERCENT"
    denominator = freeze_denominator("PATIENT_PRODUCTION", (observation("P-1"),))
    result = compute_ratio(specs["PATIENT_PRODUCTION"], denominator)
    assert result.unit == "PROPORTION"
    assert result.denominator_manifest_sha256 == denominator.manifest_sha256
    validate_object(MetricResult, result.model_dump(mode="json"), external=True)
    with pytest.raises(MetricError, match="DENOMINATOR_METRIC_MISMATCH"):
        compute_ratio(specs["FVP"], denominator)


def test_reg026_failure_and_undetermined_keep_common_denominator_with_distinct_upper_bound():
    denominator = freeze_denominator("PATIENT_PRODUCTION", (
        observation("A"), observation("B", "TECHNICAL_FAILURE"), observation("C", "UNDETERMINED"),
    ))
    primary = compute_ratio(metric_spec("PATIENT_PRODUCTION"), denominator)
    upper = compute_ratio(metric_spec("PATIENT_PRODUCTION"), denominator, undetermined_upper_bound=True)
    assert (primary.value, primary.numerator, primary.denominator) == (1 / 3, 1, 3)
    assert (upper.value, upper.numerator, upper.denominator) == (2 / 3, 2, 3)
    assert primary.failure_count == primary.undetermined_count == 1
    empty = compute_ratio(metric_spec("PATIENT_PRODUCTION"), freeze_denominator("PATIENT_PRODUCTION", ()))
    assert empty.value is None and empty.status == "NOT_APPLICABLE_ZERO_DENOMINATOR"


def test_fvp_excludes_undetermined_but_reports_it_and_pollution_excludes_only_undelivered():
    fvp = compute_ratio(metric_spec("FVP"), freeze_denominator("FVP", (
        observation("S"), observation("R", "NEGATIVE"), observation("U", "UNDETERMINED"),
    )))
    assert (fvp.value, fvp.denominator, fvp.undetermined_count) == (0.5, 2, 1)
    pollution = compute_ratio(metric_spec("POLLUTION"), freeze_denominator("POLLUTION", (
        observation("D1"), observation("D2", "NEGATIVE"),
        observation("NOT-DELIVERED", "NEGATIVE", delivered=False),
    )))
    assert pollution.denominator == 2 and pollution.value == 0.5
    assert dict(pollution.exclusion_reasons)["NOT_DELIVERED"] == 1


def test_recall_and_f1_require_exhaustive_reference_and_reviewed_unmatched_candidates():
    denominator = freeze_denominator("ACTUAL_EVENT_PRF", (
        observation("R1"), observation("R2", "NEGATIVE"),
    ))
    matches = (
        MatchedPair("M1", "P-1", "R1", "C1", True),
        MatchedPair("M2", "P-1", "R2", "C2", False),
        MatchedPair("M3", "P-1", None, "C3", None),
    )
    complete = precision_recall_f1(
        metric_spec("ACTUAL_EVENT_PRF"), denominator, matches,
        reference_exhaustive=True, unmatched_candidates_reviewed=True)
    assert complete["P"].value == pytest.approx(1 / 3)
    assert complete["R"].value == pytest.approx(1 / 2)
    assert complete["F1"].value == pytest.approx(0.4)
    incomplete = precision_recall_f1(
        metric_spec("ACTUAL_EVENT_PRF"), denominator, matches,
        reference_exhaustive=False, unmatched_candidates_reviewed=True)
    assert incomplete["P"].value == pytest.approx(1 / 3)
    assert incomplete["R"].value is None and incomplete["R"].status == "REFERENCE_NOT_EXHAUSTIVE"
    assert incomplete["F1"].value is None


def test_patient_equal_q_prevents_ten_checkpoint_patient_domination():
    rows = tuple(q_row("P-MANY", "CP-" + str(index), action="UNACCEPTABLE") for index in range(10))
    rows += (q_row("P-ONE", "CP-ONLY"),)
    result = patient_equal_q(rows, metric_id="Q_usable")
    assert result.value == pytest.approx(0.5)
    assert dict(result.patient_means) == {"P-MANY": 0.0, "P-ONE": 1.0}
    assert result.opportunity_count == 11 and result.patient_count == 2


def test_q_usable_failure_zero_undetermined_upper_one_and_q_plan_does_not_call_failure_unacceptable():
    rows = (
        q_row("P-1", "CP-1", success=False),
        q_row("P-1", "CP-2", mode="UNDETERMINED"),
        q_row("P-2", "CP-1", success=False),
    )
    primary = patient_equal_q(rows, metric_id="Q_usable")
    upper = patient_equal_q(rows, metric_id="Q_usable_upper")
    assert primary.value == pytest.approx(0.0)
    assert upper.value == pytest.approx(0.25)
    with pytest.raises(MetricError, match="Q_PLAN_ALL_FAILED_POLICY_NOT_FROZEN"):
        patient_equal_q(rows, metric_id="Q_plan")
    excluded = patient_equal_q(
        rows, metric_id="Q_plan", q_plan_all_failed_policy="EXCLUDE_WITH_BOUNDARY_ANALYSIS")
    assert excluded.value == 0 and excluded.patient_count == 1 and excluded.all_failed_patient_count == 1
    as_zero = patient_equal_q(rows, metric_id="Q_plan_upper", q_plan_all_failed_policy="ZERO")
    assert as_zero.value == pytest.approx(0.5) and as_zero.patient_count == 2


def test_2000_patient_paired_bootstrap_is_seeded_reproducible_and_hierarchical():
    after = patient_equal_q(tuple(q_row("P-" + str(index), "CP") for index in range(8)), metric_id="Q_usable")
    before = patient_equal_q(tuple(
        q_row("P-" + str(index), "CP", action="UNACCEPTABLE" if index < 4 else "ACCEPTABLE")
        for index in range(8)), metric_id="Q_usable")
    first = paired_patient_bootstrap(after, before, endpoint="G_clinical", seed=73)
    second = paired_patient_bootstrap(after, before, endpoint="G_clinical", seed=73)
    assert first == second and first.replications == 2000
    assert first.estimate == 50 and first.unit == "PERCENTAGE_POINTS"
    increment = paired_patient_bootstrap(after, before, endpoint="G_increment", seed=74)
    gate = hierarchical_endpoint_status(first, increment)
    assert gate["clinical_importance"] == "MCID_NOT_FROZEN"
    with pytest.raises(StatisticsError, match="EXACTLY_2000"):
        paired_patient_bootstrap(after, before, endpoint="G_clinical", seed=73, replications=10)


def gee_rows(singleton=False):
    rows = []
    for patient in range(10):
        for system_index, system in enumerate(("S0", "S1")):
            for order in range(2):
                outcome = int((patient + system_index + order) % 3 != 0)
                rows.append(GEEObservation(
                    patient_id="P-" + str(patient), outcome=outcome, system=system,
                    clinical_stage="PREOP", transition_type=None if singleton else "FOLLOW_UP",
                    checkpoint_order=order, repetition=0, trajectory_id="TRAJ-1"))
    return tuple(rows)


def test_supportive_gee_uses_patient_cluster_exchangeable_binomial_and_robust_se():
    result = fit_supportive_gee(gee_rows(), GEEAnalysisConfig(
        singleton_checkpoint_policy="ENCODE_AS_NO_TRANSITION",
        repetition_policy="OBSERVATION_WITHIN_PATIENT_EXCHANGEABLE",
        trajectory_policy="SINGLE_PREREGISTERED_TRAJECTORY",
        reference_system="S0", reference_clinical_stage="PREOP", reference_transition_type="FOLLOW_UP"))
    assert result.patient_count == 10 and result.observation_count == 40
    assert result.family == "BINOMIAL_LOGIT" and result.standard_errors == "ROBUST"
    assert any("system" in row[0] for row in result.coefficients)
    singleton = fit_supportive_gee(gee_rows(singleton=True), GEEAnalysisConfig(
        singleton_checkpoint_policy="ENCODE_AS_NO_TRANSITION",
        repetition_policy="OBSERVATION_WITHIN_PATIENT_EXCHANGEABLE",
        trajectory_policy="SINGLE_PREREGISTERED_TRAJECTORY",
        reference_system="S0", reference_clinical_stage="PREOP",
        reference_transition_type="NO_TRANSITION_SINGLETON"))
    assert singleton.observation_count == 40


def test_gee_refuses_to_invent_unfrozen_encoding_or_cluster_on_checkpoint():
    config = GEEAnalysisConfig(
        singleton_checkpoint_policy="EXCLUDE_SINGLETON_EXPLICIT",
        repetition_policy="OBSERVATION_WITHIN_PATIENT_EXCHANGEABLE",
        trajectory_policy="SINGLE_PREREGISTERED_TRAJECTORY",
        reference_system="S0", reference_clinical_stage="PREOP", reference_transition_type="FOLLOW_UP")
    with pytest.raises(StatisticsError, match="GEE_EMPTY_AFTER"):
        fit_supportive_gee(gee_rows(singleton=True), config)
    rows = tuple(GEEObservation(
        patient_id=row.patient_id, outcome=row.outcome, system=row.system,
        clinical_stage=row.clinical_stage, transition_type=row.transition_type,
        checkpoint_order=row.checkpoint_order, repetition=row.repetition,
        trajectory_id=None) for row in gee_rows())
    with pytest.raises(StatisticsError, match="PREREGISTERED_TRAJECTORY"):
        fit_supportive_gee(rows, config)
