from __future__ import annotations

import math
import random
from dataclasses import dataclass
from typing import Literal

from .contracts import canonical_sha256
from .metrics import PatientEqualEstimate

BOOTSTRAP_REPLICATIONS = 2000
BOOTSTRAP_ALPHA = 0.05


class StatisticsError(ValueError):
    pass


@dataclass(frozen=True)
class PairedBootstrapResult:
    endpoint: Literal["G_clinical", "G_increment", "G_proxy"]
    estimate: float
    ci_low: float
    ci_high: float
    unit: Literal["PERCENTAGE_POINTS"]
    confidence_level: float
    two_sided_alpha: float
    replications: int
    seed: int
    patient_count: int
    after_manifest_sha256: str
    before_manifest_sha256: str
    interval_method: Literal["PATIENT_PAIRED_PERCENTILE_BOOTSTRAP"]


def paired_patient_bootstrap(
    after: PatientEqualEstimate,
    before: PatientEqualEstimate,
    *,
    endpoint: Literal["G_clinical", "G_increment", "G_proxy"],
    seed: int,
    replications: int = BOOTSTRAP_REPLICATIONS,
) -> PairedBootstrapResult:
    if replications != BOOTSTRAP_REPLICATIONS:
        raise StatisticsError("PROTOCOL_REQUIRES_EXACTLY_2000_BOOTSTRAP_REPLICATIONS")
    if after.status != "OK" or before.status != "OK" or after.value is None or before.value is None:
        raise StatisticsError("BOOTSTRAP_REQUIRES_NONEMPTY_PATIENT_ESTIMATES")
    if after.metric_id != before.metric_id:
        raise StatisticsError("PAIRED_BOOTSTRAP_METRIC_MISMATCH")
    after_values = dict(after.patient_means)
    before_values = dict(before.patient_means)
    if set(after_values) != set(before_values) or not after_values:
        raise StatisticsError("PAIRED_BOOTSTRAP_REQUIRES_IDENTICAL_PATIENT_SETS")
    if any(not math.isfinite(value) for value in (*after_values.values(), *before_values.values())):
        raise StatisticsError("NONFINITE_PATIENT_ESTIMATE")
    patients = sorted(after_values)
    paired_differences = [after_values[item] - before_values[item] for item in patients]
    estimate = sum(paired_differences) / len(patients)
    rng = random.Random(seed)
    draws = []
    for _ in range(replications):
        sampled = [rng.randrange(len(patients)) for _ in patients]
        draws.append(sum(paired_differences[index] for index in sampled) / len(patients))
    draws.sort()
    low = _linear_quantile(draws, BOOTSTRAP_ALPHA / 2)
    high = _linear_quantile(draws, 1 - BOOTSTRAP_ALPHA / 2)
    return PairedBootstrapResult(
        endpoint=endpoint,
        estimate=estimate * 100,
        ci_low=low * 100,
        ci_high=high * 100,
        unit="PERCENTAGE_POINTS",
        confidence_level=1 - BOOTSTRAP_ALPHA,
        two_sided_alpha=BOOTSTRAP_ALPHA,
        replications=replications,
        seed=seed,
        patient_count=len(patients),
        after_manifest_sha256=after.denominator_manifest_sha256,
        before_manifest_sha256=before.denominator_manifest_sha256,
        interval_method="PATIENT_PAIRED_PERCENTILE_BOOTSTRAP",
    )


def hierarchical_endpoint_status(
    clinical: PairedBootstrapResult,
    increment: PairedBootstrapResult,
) -> dict[str, str]:
    if clinical.endpoint != "G_clinical" or increment.endpoint != "G_increment":
        raise StatisticsError("HIERARCHICAL_GATE_ENDPOINT_ORDER_INVALID")
    clinical_excludes_zero = clinical.ci_low > 0 or clinical.ci_high < 0
    return {
        "G_clinical": "EVALUATE_CI",
        "G_increment": "EVALUATE_CI" if clinical_excludes_zero else "HIERARCHICAL_GATE_NOT_PASSED",
        "clinical_importance": "MCID_NOT_FROZEN",
    }


def _linear_quantile(sorted_values: list[float], probability: float) -> float:
    if not sorted_values:
        raise StatisticsError("EMPTY_BOOTSTRAP_DISTRIBUTION")
    position = (len(sorted_values) - 1) * probability
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return sorted_values[lower]
    fraction = position - lower
    return sorted_values[lower] * (1 - fraction) + sorted_values[upper] * fraction


@dataclass(frozen=True)
class GEEObservation:
    patient_id: str
    outcome: int
    system: str
    clinical_stage: str
    transition_type: str | None
    checkpoint_order: int
    repetition: int
    trajectory_id: str | None = None

    def __post_init__(self):
        if self.outcome not in {0, 1}:
            raise StatisticsError("GEE_BINOMIAL_OUTCOME_MUST_BE_ZERO_OR_ONE")
        if self.checkpoint_order < 0 or self.repetition < 0:
            raise StatisticsError("GEE_ORDER_AND_REPETITION_MUST_BE_NONNEGATIVE")
        if not self.patient_id or not self.system or not self.clinical_stage:
            raise StatisticsError("GEE_REQUIRED_COVARIATE_MISSING")


@dataclass(frozen=True)
class GEEAnalysisConfig:
    singleton_checkpoint_policy: Literal["EXCLUDE_SINGLETON_EXPLICIT", "ENCODE_AS_NO_TRANSITION"]
    repetition_policy: Literal["OBSERVATION_WITHIN_PATIENT_EXCHANGEABLE"]
    trajectory_policy: Literal["SINGLE_PREREGISTERED_TRAJECTORY", "FIXED_EFFECT"]
    reference_system: str
    reference_clinical_stage: str
    reference_transition_type: str


@dataclass(frozen=True)
class GEEResult:
    coefficients: tuple[tuple[str, float, float, float, float, float], ...]
    patient_count: int
    observation_count: int
    family: Literal["BINOMIAL_LOGIT"]
    correlation: Literal["EXCHANGEABLE_WITHIN_PATIENT"]
    standard_errors: Literal["ROBUST"]
    config_sha256: str
    warnings: tuple[str, ...]


def fit_supportive_gee(
    rows: tuple[GEEObservation, ...],
    config: GEEAnalysisConfig,
) -> GEEResult:
    import warnings

    import pandas as pd
    import statsmodels.api as sm

    if not rows:
        raise StatisticsError("GEE_INPUT_EMPTY")
    patients = {row.patient_id for row in rows}
    if len(patients) < 2:
        raise StatisticsError("GEE_REQUIRES_AT_LEAST_TWO_PATIENT_CLUSTERS")
    if len({row.system for row in rows}) < 2:
        raise StatisticsError("GEE_REQUIRES_AT_LEAST_TWO_SYSTEMS")
    if config.reference_system not in {row.system for row in rows}:
        raise StatisticsError("GEE_REFERENCE_SYSTEM_NOT_OBSERVED")
    if config.reference_clinical_stage not in {row.clinical_stage for row in rows}:
        raise StatisticsError("GEE_REFERENCE_STAGE_NOT_OBSERVED")
    if config.singleton_checkpoint_policy not in {"EXCLUDE_SINGLETON_EXPLICIT", "ENCODE_AS_NO_TRANSITION"}:
        raise StatisticsError("UNKNOWN_SINGLETON_CHECKPOINT_POLICY")
    if config.repetition_policy != "OBSERVATION_WITHIN_PATIENT_EXCHANGEABLE":
        raise StatisticsError("UNKNOWN_REPETITION_POLICY")
    if config.trajectory_policy not in {"SINGLE_PREREGISTERED_TRAJECTORY", "FIXED_EFFECT"}:
        raise StatisticsError("UNKNOWN_TRAJECTORY_POLICY")
    selected = list(rows)
    if config.singleton_checkpoint_policy == "EXCLUDE_SINGLETON_EXPLICIT":
        selected = [row for row in rows if row.transition_type is not None]
    if not selected:
        raise StatisticsError("GEE_EMPTY_AFTER_FROZEN_SINGLETON_POLICY")
    if config.trajectory_policy == "SINGLE_PREREGISTERED_TRAJECTORY":
        if len({row.trajectory_id for row in selected}) != 1 or selected[0].trajectory_id is None:
            raise StatisticsError("ONE_EXPLICIT_PREREGISTERED_TRAJECTORY_REQUIRED")
    elif any(row.trajectory_id is None for row in selected):
        raise StatisticsError("FIXED_EFFECT_REQUIRES_ALL_TRAJECTORY_IDS")
    data = {
        "outcome": [row.outcome for row in selected],
        "patient_id": [row.patient_id for row in selected],
        "system": [row.system for row in selected],
        "clinical_stage": [row.clinical_stage for row in selected],
        "transition_type": [row.transition_type or "NO_TRANSITION_SINGLETON" for row in selected],
        "checkpoint_order": [row.checkpoint_order for row in selected],
        "repetition": [row.repetition for row in selected],
        "trajectory_id": [row.trajectory_id or "NOT_APPLICABLE" for row in selected],
    }
    if config.reference_transition_type not in {row.transition_type or "NO_TRANSITION_SINGLETON" for row in selected}:
        raise StatisticsError("GEE_REFERENCE_TRANSITION_NOT_OBSERVED")
    categorical_levels = {
        "system": sorted({row.system for row in selected}, key=lambda value: (value != config.reference_system, value)),
        "clinical_stage": sorted({row.clinical_stage for row in selected}, key=lambda value: (value != config.reference_clinical_stage, value)),
        "transition_type": sorted({row.transition_type or "NO_TRANSITION_SINGLETON" for row in selected},
                                  key=lambda value: (value != config.reference_transition_type, value)),
    }
    formulas = {
        name: "C(" + name + ", levels=[" + ",".join(repr(level) for level in levels) + "])"
        for name, levels in categorical_levels.items()
    }
    terms = [formulas["system"], formulas["clinical_stage"], formulas["transition_type"], "checkpoint_order"]
    if config.trajectory_policy == "FIXED_EFFECT":
        terms.append("C(trajectory_id)")
    formula = "outcome ~ " + " + ".join(terms)
    config_hash = canonical_sha256({
        "formula": formula,
        "singleton_checkpoint_policy": config.singleton_checkpoint_policy,
        "repetition_policy": config.repetition_policy,
        "trajectory_policy": config.trajectory_policy,
        "reference_system": config.reference_system,
        "reference_clinical_stage": config.reference_clinical_stage,
        "reference_transition_type": config.reference_transition_type,
    })
    try:
        frame = pd.DataFrame(data)
        model = sm.GEE.from_formula(
            formula,
            groups=frame["patient_id"],
            data=frame,
            family=sm.families.Binomial(link=sm.families.links.Logit()),
            cov_struct=sm.cov_struct.Exchangeable(),
        )
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            fitted = model.fit()
    except (ValueError, KeyError, ZeroDivisionError) as exc:
        raise StatisticsError("GEE_FIT_FAILED:" + str(exc)) from exc
    confidence = fitted.conf_int(alpha=BOOTSTRAP_ALPHA)
    coefficients = []
    for index, name in enumerate(fitted.params.index):
        coefficients.append((
            str(name), float(fitted.params.iloc[index]), float(fitted.bse.iloc[index]),
            float(confidence.iloc[index, 0]), float(confidence.iloc[index, 1]), float(fitted.pvalues.iloc[index]),
        ))
    return GEEResult(
        coefficients=tuple(coefficients),
        patient_count=len({row.patient_id for row in selected}),
        observation_count=len(selected),
        family="BINOMIAL_LOGIT",
        correlation="EXCHANGEABLE_WITHIN_PATIENT",
        standard_errors="ROBUST",
        config_sha256=config_hash,
        warnings=tuple(str(item.message) for item in caught),
    )
