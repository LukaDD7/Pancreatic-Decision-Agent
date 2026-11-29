from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from importlib.resources import files
from typing import Literal

from pancreatic_agent.contracts.pdac_v21.experiments import MetricResult, MetricSpec

from .contracts import canonical_sha256, parse_json_bytes, validate_object


class MetricError(ValueError):
    pass


ObservationStatus = Literal[
    "POSITIVE", "NEGATIVE", "UNDETERMINED", "TECHNICAL_FAILURE",
    "UNREVIEWED", "NOT_APPLICABLE",
]
ReviewStatus = Literal["COMPLETED", "NOT_COMPLETED", "NO_CONSENSUS", "NOT_EXHAUSTIVE"]


@dataclass(frozen=True)
class MetricObservation:
    item_id: str
    patient_id: str
    status: ObservationStatus
    review_status: ReviewStatus = "COMPLETED"
    included: bool = True
    delivered: bool = True
    exclusion_reason: str | None = None

    def __post_init__(self):
        if not self.item_id or not self.patient_id:
            raise MetricError("METRIC_OBSERVATION_ID_REQUIRED")
        if self.included and self.exclusion_reason is not None:
            raise MetricError("INCLUDED_OBSERVATION_CANNOT_HAVE_EXCLUSION_REASON")
        if not self.included and self.exclusion_reason is None:
            raise MetricError("FROZEN_EXCLUSION_REASON_REQUIRED")


@dataclass(frozen=True)
class FrozenDenominator:
    metric_id: str
    rows: tuple[MetricObservation, ...]
    manifest_sha256: str

    @property
    def patient_ids(self) -> frozenset[str]:
        return frozenset(row.patient_id for row in self.rows)


def freeze_denominator(metric_id: str, rows: tuple[MetricObservation, ...]) -> FrozenDenominator:
    if not metric_id:
        raise MetricError("METRIC_ID_REQUIRED")
    identities = [row.item_id for row in rows]
    if len(set(identities)) != len(identities):
        raise MetricError("DUPLICATE_FROZEN_DENOMINATOR_ITEM")
    manifest = {
        "format": "pdac-v21-frozen-denominator-1.0",
        "metric_id": metric_id,
        "rows": [row.__dict__ for row in rows],
    }
    return FrozenDenominator(metric_id, rows, canonical_sha256(manifest))


def load_metric_specs() -> dict[str, MetricSpec]:
    resource = files("pancreatic_agent.contracts.pdac_v21").joinpath("resources", "metric_specs.json")
    document = parse_json_bytes(resource.read_bytes())
    if document.get("status") != "DRAFT_ENGINEERING":
        raise MetricError("METRIC_SPEC_PACK_STATUS_INVALID")
    if document.get("protocol_version") != "2.1":
        raise MetricError("METRIC_SPEC_PROTOCOL_MISMATCH")
    specs = [validate_object(MetricSpec, value, external=True) for value in document["specs"]]
    result = {item.metric_id: item for item in specs}
    if len(result) != len(specs):
        raise MetricError("DUPLICATE_METRIC_SPEC")
    return result


def metric_spec(metric_id: str) -> MetricSpec:
    try:
        return load_metric_specs()[metric_id]
    except KeyError as exc:
        raise MetricError("UNKNOWN_METRIC_SPEC") from exc


@dataclass(frozen=True)
class MatchedPair:
    pair_id: str
    patient_id: str
    reference_id: str | None
    candidate_id: str | None
    correct: bool | None


def precision_recall_f1(
    spec: MetricSpec,
    denominator: FrozenDenominator,
    matches: tuple[MatchedPair, ...],
    *,
    reference_exhaustive: bool,
    unmatched_candidates_reviewed: bool,
) -> dict[str, MetricResult]:
    _validate_denominator(spec, denominator)
    denominator_ids = {row.item_id for row in denominator.rows}
    match_ids = [item.pair_id for item in matches]
    if len(match_ids) != len(set(match_ids)):
        raise MetricError("DUPLICATE_MATCH_PAIR")
    reference_ids = [item.reference_id for item in matches if item.reference_id is not None]
    candidate_ids = [item.candidate_id for item in matches if item.candidate_id is not None]
    if len(reference_ids) != len(set(reference_ids)) or len(candidate_ids) != len(set(candidate_ids)):
        raise MetricError("MATCHING_MUST_BE_ONE_TO_ONE")
    if any(item.reference_id is None and item.candidate_id is None for item in matches):
        raise MetricError("EMPTY_MATCH_PAIR")
    if any(item.correct is None and item.reference_id is not None and item.candidate_id is not None
           for item in matches):
        raise MetricError("PAIRED_MATCH_CORRECTNESS_UNDETERMINED")
    matched_references = set(reference_ids)
    if any(item.reference_id is not None and item.reference_id not in denominator_ids for item in matches):
        raise MetricError("MATCH_REFERENCE_OUTSIDE_FROZEN_DENOMINATOR")
    if matched_references != denominator_ids:
        raise MetricError("MATCH_REFERENCE_DENOMINATOR_INCOMPLETE")
    reviewed_unmatched = {item.candidate_id for item in matches
                          if item.candidate_id is not None and item.reference_id is None}
    tp = sum(item.correct is True for item in matches)
    paired = [item for item in matches if item.reference_id is not None and item.candidate_id is not None]
    fp = sum(item.correct is False for item in paired) + len(reviewed_unmatched)
    fn = sum(item.reference_id is not None and item.candidate_id is None for item in matches)
    fn += sum(item.correct is False for item in paired)
    coverage = len(matched_references) / len(denominator_ids) if denominator_ids else None
    base = {
        "metric_version": spec.version,
        "unit": spec.unit,
        "undetermined_count": sum(item.correct is None for item in matches),
        "failure_count": sum(row.status == "TECHNICAL_FAILURE" for row in denominator.rows),
        "reference_coverage": coverage,
        "patient_count": len(denominator.patient_ids),
        "denominator_manifest_sha256": denominator.manifest_sha256,
        "exclusion_reasons": _exclusions(denominator.rows),
    }
    precision = MetricResult(
        metric_id=spec.metric_id + ".P", numerator=tp, denominator=tp + fp,
        value=_ratio(tp, tp + fp, spec.unit),
        status="OK" if tp + fp else "NOT_APPLICABLE_ZERO_DENOMINATOR", **base)
    if not reference_exhaustive or not unmatched_candidates_reviewed:
        recall = MetricResult(
            metric_id=spec.metric_id + ".R", numerator=tp, denominator=tp + fn,
            value=None, status="REFERENCE_NOT_EXHAUSTIVE", **base)
        f1 = MetricResult(
            metric_id=spec.metric_id + ".F1", numerator=2 * tp, denominator=2 * tp + fp + fn,
            value=None, status="REFERENCE_NOT_EXHAUSTIVE", **base)
    else:
        recall = MetricResult(
            metric_id=spec.metric_id + ".R", numerator=tp, denominator=tp + fn,
            value=_ratio(tp, tp + fn, spec.unit),
            status="OK" if tp + fn else "NOT_APPLICABLE_ZERO_DENOMINATOR", **base)
        f1_denominator = 2 * tp + fp + fn
        f1 = MetricResult(
            metric_id=spec.metric_id + ".F1", numerator=2 * tp, denominator=f1_denominator,
            value=_ratio(2 * tp, f1_denominator, spec.unit),
            status="OK" if f1_denominator else "NOT_APPLICABLE_ZERO_DENOMINATOR", **base)
    return {"P": precision, "R": recall, "F1": f1}


def compute_ratio(
    spec: MetricSpec,
    denominator: FrozenDenominator,
    *,
    undetermined_upper_bound: bool = False,
) -> MetricResult:
    _validate_denominator(spec, denominator)
    included = [row for row in denominator.rows if row.included]
    excluded = [row for row in denominator.rows if not row.included]
    if spec.metric_id in {"RESEARCH_CP_VALID", "VALID_TRANSITION", "DELTA_E_VALID",
                          "POLLUTION", "KEY_EVIDENCE_OMISSION", "CP_OMISSION_PATIENT",
                          "CITATION_SUPPORT"}:
        eligible = [row for row in included if row.review_status == "COMPLETED"
                    and row.status != "UNREVIEWED"]
        excluded.extend(row for row in included if row not in eligible)
    elif spec.metric_id in {"SOURCE_TIME_CORRECT", "DELTA_M_CORRECT", "COMMITMENT_ASSESSMENT_CORRECT",
                            "B_STATUS", "U_MATCH", "Q3_VALUE", "Q4_MAJOR"}:
        eligible = [row for row in included if row.review_status == "COMPLETED"
                    and row.status in {"POSITIVE", "NEGATIVE"}]
        excluded.extend(row for row in included if row not in eligible)
    elif spec.metric_id == "FVP":
        eligible = [row for row in included if row.status in {"POSITIVE", "NEGATIVE"}]
        excluded.extend(row for row in included if row not in eligible)
    else:
        eligible = included
    if spec.metric_id == "POLLUTION":
        without_delivery = [row for row in eligible if row.delivered]
        excluded.extend(row for row in eligible if not row.delivered)
        eligible = without_delivery
    denominator_count = len(eligible)
    undetermined = sum(row.status == "UNDETERMINED" for row in included)
    failures = sum(row.status == "TECHNICAL_FAILURE" for row in included)
    numerator = sum(row.status == "POSITIVE" for row in eligible)
    if undetermined_upper_bound:
        numerator += sum(row.status == "UNDETERMINED" for row in eligible)
    completed_references = sum(row.review_status == "COMPLETED" for row in included)
    coverage = completed_references / len(included) if included else None
    return MetricResult(
        metric_id=spec.metric_id,
        metric_version=spec.version,
        unit=spec.unit,
        value=_ratio(numerator, denominator_count, spec.unit),
        numerator=numerator,
        denominator=denominator_count,
        undetermined_count=undetermined,
        failure_count=failures,
        reference_coverage=coverage,
        patient_count=len(denominator.patient_ids),
        status="OK" if denominator_count else "NOT_APPLICABLE_ZERO_DENOMINATOR",
        denominator_manifest_sha256=denominator.manifest_sha256,
        exclusion_reasons=_exclusions(tuple(excluded)),
    )


ClinicalStatus = Literal["ACCEPTABLE", "UNACCEPTABLE", "UNDETERMINED", "NOT_EVALUATED"]


@dataclass(frozen=True)
class QOpportunity:
    patient_id: str
    checkpoint_id: str
    condition: str
    repetition: int
    technical_success: bool
    mode_status: ClinicalStatus
    action_status: ClinicalStatus
    in_common_evaluation_set: bool = True

    def __post_init__(self):
        if self.repetition < 0:
            raise MetricError("REPETITION_MUST_BE_NONNEGATIVE")
        if not self.technical_success and (self.mode_status, self.action_status) != ("NOT_EVALUATED", "NOT_EVALUATED"):
            raise MetricError("TECHNICAL_FAILURE_CANNOT_HAVE_CLINICAL_EVALUATION")
        if self.technical_success and "NOT_EVALUATED" in {self.mode_status, self.action_status}:
            raise MetricError("SUCCESSFUL_OUTPUT_REQUIRES_CLINICAL_EVALUATION")


@dataclass(frozen=True)
class PatientEqualEstimate:
    metric_id: str
    value: float | None
    unit: Literal["PROPORTION"]
    patient_count: int
    opportunity_count: int
    technical_failure_count: int
    undetermined_count: int
    all_failed_patient_count: int
    patient_means: tuple[tuple[str, float], ...]
    denominator_manifest_sha256: str
    status: Literal["OK", "NOT_APPLICABLE_ZERO_DENOMINATOR"]


def _clinical_component(status: ClinicalStatus, upper: bool) -> float:
    if status == "ACCEPTABLE":
        return 1.0
    if status == "UNDETERMINED" and upper:
        return 1.0
    return 0.0


def patient_equal_q(
    rows: tuple[QOpportunity, ...],
    *,
    metric_id: Literal["Q_usable", "Q_usable_upper", "Q_plan", "Q_plan_upper"],
    q_plan_all_failed_policy: Literal["ZERO", "EXCLUDE_WITH_BOUNDARY_ANALYSIS"] | None = None,
) -> PatientEqualEstimate:
    upper = metric_id.endswith("_upper")
    plan_only = metric_id.startswith("Q_plan")
    if plan_only and q_plan_all_failed_policy is None:
        raise MetricError("Q_PLAN_ALL_FAILED_POLICY_NOT_FROZEN")
    keys = [(row.patient_id, row.checkpoint_id, row.condition, row.repetition) for row in rows]
    if len(keys) != len(set(keys)):
        raise MetricError("DUPLICATE_PLANNED_Q_OPPORTUNITY")
    eligible = [row for row in rows if row.in_common_evaluation_set]
    if plan_only:
        eligible = [row for row in eligible if row.technical_success]
    by_patient: dict[str, list[float]] = {}
    for row in eligible:
        if plan_only:
            value = _clinical_component(row.mode_status, upper) * _clinical_component(row.action_status, upper)
        elif not row.technical_success:
            value = 0.0
        else:
            value = _clinical_component(row.mode_status, upper) * _clinical_component(row.action_status, upper)
        by_patient.setdefault(row.patient_id, []).append(value)
    all_patients = {row.patient_id for row in rows if row.in_common_evaluation_set}
    all_failed = all_patients - set(by_patient)
    if plan_only and q_plan_all_failed_policy == "ZERO":
        for patient_id in all_failed:
            by_patient[patient_id] = [0.0]
    patient_means = tuple(sorted((patient, sum(values) / len(values)) for patient, values in by_patient.items()))
    estimate: float | None = sum(item[1] for item in patient_means) / len(patient_means) if patient_means else None
    manifest = {
        "format": "pdac-v21-q-denominator-1.0",
        "metric_id": metric_id,
        "q_plan_all_failed_policy": q_plan_all_failed_policy,
        "rows": [row.__dict__ for row in rows],
    }
    return PatientEqualEstimate(
        metric_id=metric_id,
        value=estimate,
        unit="PROPORTION",
        patient_count=len(patient_means),
        opportunity_count=len(eligible),
        technical_failure_count=sum(not row.technical_success for row in rows),
        undetermined_count=sum(row.mode_status == "UNDETERMINED" or row.action_status == "UNDETERMINED"
                               for row in rows if row.technical_success),
        all_failed_patient_count=len(all_failed),
        patient_means=patient_means,
        denominator_manifest_sha256=canonical_sha256(manifest),
        status="OK" if patient_means else "NOT_APPLICABLE_ZERO_DENOMINATOR",
    )


def _validate_denominator(spec: MetricSpec, denominator: FrozenDenominator) -> None:
    if denominator.metric_id != spec.metric_id:
        raise MetricError("DENOMINATOR_METRIC_MISMATCH")


def _ratio(numerator: int, denominator: int, unit: str) -> float | None:
    if denominator == 0:
        return None
    value = numerator / denominator
    return value * 100 if unit == "PERCENT" else value


def _exclusions(rows: tuple[MetricObservation, ...]) -> tuple[tuple[str, int], ...]:
    reasons = Counter(row.exclusion_reason or _automatic_exclusion(row) for row in rows)
    return tuple(sorted(reasons.items()))


def _automatic_exclusion(row: MetricObservation) -> str:
    if row.status == "UNREVIEWED" or row.review_status != "COMPLETED":
        return "REFERENCE_NOT_COMPLETED"
    if row.status == "UNDETERMINED":
        return "CLINICALLY_UNDETERMINABLE"
    if row.status == "NOT_APPLICABLE":
        return "NOT_APPLICABLE"
    if not row.delivered:
        return "NOT_DELIVERED"
    return "FROZEN_DENOMINATOR_RULE"
