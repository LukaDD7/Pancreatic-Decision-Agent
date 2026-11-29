from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, cast

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef
from pancreatic_agent.contracts.pdac_v21.experiments import (
    DatasetAssignment,
    EvaluatorRelease,
)

from .contracts import canonical_sha256, verify_sealed


class EvaluatorReleaseError(PermissionError):
    pass


ClinicalEvaluation = Literal["ACCEPTABLE", "UNACCEPTABLE", "UNDETERMINED"]


@dataclass(frozen=True)
class EvaluatorPrediction:
    output_id: str
    patient_id: str
    predicted: ClinicalEvaluation
    reference: ClinicalEvaluation | None

    def __post_init__(self):
        if not self.output_id or not self.patient_id:
            raise EvaluatorReleaseError("EVALUATOR_OUTPUT_AND_PATIENT_REQUIRED")


@dataclass(frozen=True)
class EvaluatorMetric:
    value: float | None
    numerator: int
    denominator: int
    undetermined_count: int
    reference_coverage: float | None
    unit: Literal["PROPORTION"]
    status: Literal["OK", "NOT_APPLICABLE_ZERO_DENOMINATOR"]


@dataclass(frozen=True)
class EvaluatorAssessment:
    agreement: EvaluatorMetric
    false_acceptance: EvaluatorMetric
    false_rejection: EvaluatorMetric
    patient_set_sha256: str
    output_count: int
    passed_thresholds: bool | None
    thresholds_ref: ArtifactRef | None

    @property
    def clinical_proxy_release(self) -> bool:
        return self.passed_thresholds is True


@dataclass(frozen=True)
class EvaluatorThresholds:
    minimum_agreement: float
    maximum_false_acceptance: float
    maximum_false_rejection: float
    minimum_reference_coverage: float

    def __post_init__(self):
        values = (self.minimum_agreement, self.maximum_false_acceptance,
                  self.maximum_false_rejection, self.minimum_reference_coverage)
        if any(not 0 <= value <= 1 for value in values):
            raise EvaluatorReleaseError("EVALUATOR_THRESHOLDS_MUST_BE_PROPORTIONS")


def patient_set_hash(patient_ids: tuple[str, ...]) -> str:
    if len(patient_ids) != len(set(patient_ids)):
        raise EvaluatorReleaseError("EVALUATOR_PATIENT_SET_DUPLICATED")
    return canonical_sha256(sorted(patient_ids))


def _metric(numerator: int, denominator: int, undetermined: int, coverage: float | None) -> EvaluatorMetric:
    return EvaluatorMetric(
        value=numerator / denominator if denominator else None,
        numerator=numerator,
        denominator=denominator,
        undetermined_count=undetermined,
        reference_coverage=coverage,
        unit="PROPORTION",
        status="OK" if denominator else "NOT_APPLICABLE_ZERO_DENOMINATOR",
    )


def assess_evaluator(
    rows: tuple[EvaluatorPrediction, ...],
    *,
    expected_patient_ids: tuple[str, ...],
    thresholds: EvaluatorThresholds | None,
    thresholds_ref: ArtifactRef | None,
) -> EvaluatorAssessment:
    if not expected_patient_ids:
        raise EvaluatorReleaseError("EVALUATOR_EXPECTED_PATIENT_SET_EMPTY")
    output_ids = [row.output_id for row in rows]
    if len(output_ids) != len(set(output_ids)):
        raise EvaluatorReleaseError("DUPLICATE_EVALUATOR_OUTPUT")
    if {row.patient_id for row in rows} != set(expected_patient_ids):
        raise EvaluatorReleaseError("EVALUATOR_PATIENT_SET_MISMATCH")
    if (thresholds is None) != (thresholds_ref is None):
        raise EvaluatorReleaseError("EVALUATOR_THRESHOLDS_AND_REF_MUST_BE_BOTH_PRESENT_OR_ABSENT")
    referenced = [row for row in rows if row.reference is not None]
    determinate = [row for row in referenced
                   if row.predicted != "UNDETERMINED" and row.reference != "UNDETERMINED"]
    covered = [row for row in rows if row.reference in {"ACCEPTABLE", "UNACCEPTABLE"}]
    coverage = len(covered) / len(rows) if rows else None
    undetermined = sum(row.predicted == "UNDETERMINED" or row.reference in {None, "UNDETERMINED"}
                       for row in rows)
    agreement_numerator = sum(row.predicted == row.reference for row in determinate)
    false_accept_rows = [row for row in referenced if row.reference == "UNACCEPTABLE"]
    false_reject_rows = [row for row in referenced if row.reference == "ACCEPTABLE"]
    false_acceptance = _metric(
        sum(row.predicted == "ACCEPTABLE" for row in false_accept_rows),
        len(false_accept_rows), undetermined, coverage)
    false_rejection = _metric(
        sum(row.predicted == "UNACCEPTABLE" for row in false_reject_rows),
        len(false_reject_rows), undetermined, coverage)
    assessment = EvaluatorAssessment(
        agreement=_metric(agreement_numerator, len(determinate), undetermined, coverage),
        false_acceptance=false_acceptance,
        false_rejection=false_rejection,
        patient_set_sha256=patient_set_hash(expected_patient_ids),
        output_count=len(rows),
        passed_thresholds=None,
        thresholds_ref=thresholds_ref,
    )
    if thresholds is None:
        return assessment
    agreement = assessment.agreement.value
    false_acceptance_value = assessment.false_acceptance.value
    false_rejection_value = assessment.false_rejection.value
    coverage_value = assessment.agreement.reference_coverage
    values = (agreement, false_acceptance_value, false_rejection_value, coverage_value)
    if any(value is None for value in values):
        passed = False
    else:
        agreement = cast(float, agreement)
        false_acceptance_value = cast(float, false_acceptance_value)
        false_rejection_value = cast(float, false_rejection_value)
        coverage_value = cast(float, coverage_value)
        passed = (
            agreement >= thresholds.minimum_agreement
            and false_acceptance_value <= thresholds.maximum_false_acceptance
            and false_rejection_value <= thresholds.maximum_false_rejection
            and coverage_value >= thresholds.minimum_reference_coverage
        )
    return EvaluatorAssessment(**{**assessment.__dict__, "passed_thresholds": passed})


class EvaluatorVerificationLedger:
    def __init__(self):
        self._attempts: dict[str, tuple[ArtifactRef, str]] = {}

    def record_once(self, patient_ids: tuple[str, ...], result_ref: ArtifactRef,
                    release_sha256: str) -> None:
        key = patient_set_hash(patient_ids)
        if key in self._attempts:
            raise EvaluatorReleaseError("INDEPENDENT_VERIFICATION_SET_ALREADY_USED")
        self._attempts[key] = (result_ref, release_sha256)

    def matches(self, patient_ids: tuple[str, ...], result_ref: ArtifactRef,
                release_sha256: str) -> bool:
        return self._attempts.get(patient_set_hash(patient_ids)) == (result_ref, release_sha256)


def split_hashes(
    assignments: tuple[DatasetAssignment, ...],
    calibration_patient_ids: tuple[str, ...],
    verification_patient_ids: tuple[str, ...],
) -> tuple[str, str]:
    if set(calibration_patient_ids) & set(verification_patient_ids):
        raise EvaluatorReleaseError("CALIBRATION_AND_VERIFICATION_PATIENTS_NOT_DISJOINT")
    for patient_id in calibration_patient_ids:
        assignment = next((item for item in assignments if item.patient_id == patient_id), None)
        if assignment is None or assignment.dataset != "D_cal" or assignment.calibration_role != "CALIBRATION":
            raise EvaluatorReleaseError("CALIBRATION_PATIENT_ROLE_MISMATCH")
    for patient_id in verification_patient_ids:
        assignment = next((item for item in assignments if item.patient_id == patient_id), None)
        if assignment is None or assignment.dataset != "D_cal" or assignment.calibration_role != "INDEPENDENT_VERIFICATION":
            raise EvaluatorReleaseError("VERIFICATION_PATIENT_ROLE_MISMATCH")
    return patient_set_hash(calibration_patient_ids), patient_set_hash(verification_patient_ids)


def validate_evaluator_release(
    release: EvaluatorRelease,
    *,
    assignments: tuple[DatasetAssignment, ...],
    calibration_patient_ids: tuple[str, ...],
    verification_patient_ids: tuple[str, ...],
    calibration_result_ref: ArtifactRef,
    verification_result: EvaluatorAssessment,
    thresholds: EvaluatorThresholds | None,
    ledger: EvaluatorVerificationLedger,
    record_verification: bool,
) -> None:
    verify_sealed(release)
    calibration_hash, verification_hash = split_hashes(
        assignments, calibration_patient_ids, verification_patient_ids)
    if (release.calibration_patient_set_sha256, release.verification_patient_set_sha256) != (
            calibration_hash, verification_hash):
        raise EvaluatorReleaseError("RELEASE_PATIENT_SET_HASH_MISMATCH")
    if release.calibration_result_ref != calibration_result_ref:
        raise EvaluatorReleaseError("CALIBRATION_RESULT_BINDING_MISMATCH")
    if verification_result.patient_set_sha256 != verification_hash:
        raise EvaluatorReleaseError("VERIFICATION_ASSESSMENT_PATIENT_SET_MISMATCH")
    if release.independent_verification_result_ref is None:
        raise EvaluatorReleaseError("INDEPENDENT_VERIFICATION_RESULT_REQUIRED")
    if release.independent_verification_result_ref.sha256 != assessment_content_hash(verification_result):
        raise EvaluatorReleaseError("VERIFICATION_RESULT_CONTENT_HASH_MISMATCH")
    if thresholds is None or release.preregistered_thresholds_ref is None:
        if release.clinical_proxy_release or release.status == "FROZEN":
            raise EvaluatorReleaseError("UNFROZEN_THRESHOLDS_CANNOT_RELEASE_CLINICAL_PROXY")
    else:
        if release.preregistered_thresholds_ref != verification_result.thresholds_ref:
            raise EvaluatorReleaseError("VERIFICATION_THRESHOLD_BINDING_MISMATCH")
        expected = verification_result.passed_thresholds is True
        if release.clinical_proxy_release != expected:
            raise EvaluatorReleaseError("CLINICAL_PROXY_RELEASE_DOES_NOT_MATCH_PREREGISTERED_THRESHOLDS")
        if expected and release.status != "FROZEN":
            raise EvaluatorReleaseError("PASSED_EVALUATOR_MUST_BE_FROZEN")
        if not expected and release.status != "VERIFICATION_FAILED":
            raise EvaluatorReleaseError("FAILED_INDEPENDENT_VERIFICATION_STATUS_REQUIRED")
    if record_verification:
        ledger.record_once(
            verification_patient_ids, release.independent_verification_result_ref,
            release.content_sha256)
    elif not ledger.matches(
            verification_patient_ids, release.independent_verification_result_ref,
            release.content_sha256):
        raise EvaluatorReleaseError("VERIFICATION_ATTEMPT_NOT_RECORDED_FOR_EXACT_RELEASE")


def assessment_content_hash(assessment: EvaluatorAssessment) -> str:
    return canonical_sha256({
        "agreement": assessment.agreement.__dict__,
        "false_acceptance": assessment.false_acceptance.__dict__,
        "false_rejection": assessment.false_rejection.__dict__,
        "patient_set_sha256": assessment.patient_set_sha256,
        "output_count": assessment.output_count,
        "passed_thresholds": assessment.passed_thresholds,
        "thresholds_ref": (assessment.thresholds_ref.model_dump(mode="json")
                           if assessment.thresholds_ref else None),
    })
