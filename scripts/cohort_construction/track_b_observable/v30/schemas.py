"""Strict Pydantic v2 wire schemas for PDAC v3.0 (Zero Improvisation).

Every model inherits from ``contracts.Wire`` (``ConfigDict(extra="forbid")``)
and matches the field names and Literal enums specified in
``docs/research/PDAC_CODING_AGENT_IMPLEMENTATION_SPEC_v3.0.md`` Section 3.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field, field_validator, model_validator

from ...natural_decision_probe.runner import ACTION_IDS
from ..contracts import Wire


# ---------------------------------------------------------------------------
# Section 3.1: Cohort Manifest & Stratified Splitting
# ---------------------------------------------------------------------------

SubcohortTag = Literal[
    "REPRESENTATIVE",
    "ENRICHED_ABORTED_OR_R1R2",
    "ENRICHED_NAT_CONVERSION",
    "ENRICHED_CLOCK_ASYNC",
    "CONTROL_R0_UNCOMPLICATED",
]

SplitName = Literal[
    "DEV_EVOLUTION",
    "VAL_GATE",
    "TEST_HELD_OUT",
    "TEST_TEMPORAL",
]

CohortPhase = Literal["PHASE1_EXISTING", "PHASE2_FULL_8K"]


class PatientManifestRow(Wire):
    patient_id: str
    cohort_phase: CohortPhase
    index_year: int | None
    cp_ids: list[str]
    has_longitudinal_pair: bool
    subcohort_tags: list[SubcohortTag]
    split: SplitName
    packet_dir_relpath: str
    packet_sha256: str

    @field_validator("patient_id", "packet_dir_relpath", "packet_sha256")
    @classmethod
    def _non_empty_str(cls, value: str) -> str:
        if not value or not value.strip():
            raise ValueError("V30_EMPTY_REQUIRED_STRING")
        return value

    @field_validator("cp_ids")
    @classmethod
    def _non_empty_unique_cps(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("V30_EMPTY_CP_IDS")
        if len(set(value)) != len(value):
            raise ValueError("V30_DUPLICATE_CP_IDS")
        return value

    @field_validator("subcohort_tags")
    @classmethod
    def _at_least_one_tag(cls, value: list[SubcohortTag]) -> list[SubcohortTag]:
        if not value:
            raise ValueError("V30_EMPTY_SUBCOHORT_TAGS")
        return list(dict.fromkeys(value))

    @model_validator(mode="after")
    def _check_longitudinal_flag(self) -> "PatientManifestRow":
        expected = len(self.cp_ids) >= 2
        if self.has_longitudinal_pair != expected:
            raise ValueError("V30_LONGITUDINAL_FLAG_MISMATCH")
        return self


class CohortManifest(Wire):
    manifest_version: Literal["v3.0"]
    generated_at_iso: str
    phase: CohortPhase
    split_seed: int
    temporal_cutoff_year: int | None
    patients: list[PatientManifestRow]
    manifest_sha256: str

    @model_validator(mode="after")
    def _check_unique_patients_and_disjoint_splits(self) -> "CohortManifest":
        seen: dict[str, SplitName] = {}
        for row in self.patients:
            if row.patient_id in seen:
                raise ValueError(f"V30_DUPLICATE_PATIENT_IN_MANIFEST:{row.patient_id}")
            seen[row.patient_id] = row.split
        split_sets: dict[SplitName, set[str]] = {
            "DEV_EVOLUTION": set(),
            "VAL_GATE": set(),
            "TEST_HELD_OUT": set(),
            "TEST_TEMPORAL": set(),
        }
        for row in self.patients:
            split_sets[row.split].add(row.patient_id)
        names = list(split_sets.keys())
        for i in range(len(names)):
            for j in range(i + 1, len(names)):
                overlap = split_sets[names[i]] & split_sets[names[j]]
                if overlap:
                    raise ValueError(f"V30_SPLIT_PATIENT_LEAKAGE:{names[i]}&{names[j]}:{sorted(overlap)}")
        return self


# ---------------------------------------------------------------------------
# Section 3.2: Physically Isolated Downstream Outcome Object
# ---------------------------------------------------------------------------

OutcomeClass = Literal[
    "ADVERSE_ABORTED_EXPLORATION",
    "ADVERSE_UNPLANNED_R1_R2",
    "ADVERSE_EARLY_FAILURE",
    "FAVORABLE_R0_UNCOMPLICATED",
    "NON_SURGICAL_OR_OTHER",
    "OUTCOME_MISSING",
]

ADVERSE_OUTCOME_CLASSES: frozenset[str] = frozenset({
    "ADVERSE_ABORTED_EXPLORATION",
    "ADVERSE_UNPLANNED_R1_R2",
    "ADVERSE_EARLY_FAILURE",
})

ResectionMargin = Literal["R0", "R1", "R2", "NOT_RESECTED", "UNKNOWN"]

AbortedReasonCode = Literal[
    "OCCULT_METASTASIS",
    "VASCULAR_INVOLVEMENT",
    "PHYSIOLOGIC_UNFIT",
    "OTHER",
    "NONE",
]


class IsolatedOutcomeRecord(Wire):
    patient_id: str
    outcome_class: OutcomeClass
    planned_surgery: bool | None
    actual_surgery_performed: bool | None
    resection_margin: ResectionMargin
    aborted_reason_code: AbortedReasonCode
    outcome_date_iso: str | None
    source_table_sha256: str


# ---------------------------------------------------------------------------
# Section 3.3: Pillar 1 Counterfactual Leakage Pair
# ---------------------------------------------------------------------------

LeakageType = Literal[
    "RETROSPECTIVE_INTENT_TEXT",
    "UNISSUED_REPORT_CLOCK_ASYNC",
    "POST_DECISION_ORDER_LEAK",
]


class LeakageCounterfactualPair(Wire):
    patient_id: str
    cp_id: str
    purified_packet_sha256: str
    contaminated_packet_sha256: str
    injected_leakage_types: list[LeakageType]
    purified_decision_sha256: str
    contaminated_decision_sha256: str
    direction_flipped: bool
    contaminated_v1_insufficient_basis: bool
    purified_v1_insufficient_basis: bool
    clock_async_hallucination: bool


# ---------------------------------------------------------------------------
# Section 3.4: Pillar 2 Blind Ex-Ante Attribution, 2x2 Cell & M&M Evolution
# ---------------------------------------------------------------------------

AttributionCell = Literal[
    "CELL_A_PREVENTABLE_FAILURE",
    "CELL_B_BIOLOGICAL_UNCERTAINTY",
    "CELL_C_LUCKY_MISS",
    "CELL_D_SOUND_R0_GATE",
    "UNCLASSIFIED_OUTCOME_OR_UNDETERMINED",
]

ExAnteDefectState = Literal["YES", "NO", "CLINICALLY_UNDETERMINED", "TECHNICAL_UNSCORED"]

PhenomenonCode = Literal[
    "PREMATURE_ADVANCE",
    "UNNECESSARY_WAIT",
    "FAILURE_TO_REVISE",
    "UNNECESSARY_ESCALATION",
    "NECESSARY_ACTION_OMISSION",
]

EvolutionRegime = Literal["NAIVE_OUTCOME_REWARD", "MM_EX_ANTE_GATED"]

RegressionGateVerdict = Literal[
    "PASS",
    "REJECT_DEFENSIVE_REGRESSION",
    "REJECT_METADATA_OR_OUTCOME_LEAK",
    "REJECT_CONTRACT_CHECK",
    "REJECT_FORMAT",
]


class ExAnteAttributionRecord(Wire):
    patient_id: str
    cp_id: str
    model_arm_id: str
    blind_input_sha256: str
    auditor_id: str
    has_ex_ante_defect: ExAnteDefectState
    triggered_phenomena: list[PhenomenonCode]
    v1_v8_defect_refs: list[str]
    rationale: str


class AttributionCellRecord(Wire):
    patient_id: str
    cp_id: str
    outcome_class: OutcomeClass
    has_ex_ante_defect: ExAnteDefectState
    cell: AttributionCell
    eligible_for_mm_evolution: bool
    quarantined_reason: str | None

    @model_validator(mode="after")
    def _enforce_cell_invariants(self) -> "AttributionCellRecord":
        if self.eligible_for_mm_evolution != (self.cell == "CELL_A_PREVENTABLE_FAILURE"):
            raise ValueError("V30_ELIGIBLE_FOR_MM_EVOLUTION_INVARIANT_VIOLATION")
        if self.cell == "CELL_B_BIOLOGICAL_UNCERTAINTY":
            if self.quarantined_reason != "BIOLOGICAL_UNCERTAINTY_QUARANTINE":
                raise ValueError("V30_CELL_B_QUARANTINE_REASON_REQUIRED")
        return self


class RegressionGateMetrics(Wire):
    val_gate_cell_d_patients: int
    val_gate_cell_d_cps: int
    baseline_unnecessary_wait_rate: float
    candidate_unnecessary_wait_rate: float
    delta_unnecessary_wait: float
    baseline_unnecessary_escalation_rate: float
    candidate_unnecessary_escalation_rate: float
    delta_unnecessary_escalation: float
    baseline_acceptable_rate: float
    candidate_acceptable_rate: float
    delta_acceptable_rate: float
    baseline_tversky_alpha2: float
    candidate_tversky_alpha2: float


class RegressionGateReport(Wire):
    strategy_sha256: str
    regime: EvolutionRegime
    metadata_leak_check_passed: bool
    strategy_contract_check_passed: bool
    gate_metrics: RegressionGateMetrics
    thresholds: dict[str, float]
    verdict: RegressionGateVerdict
    failed_rules: list[str]


# ---------------------------------------------------------------------------
# Section 3.5: Model Cohort & Experimental Arm Spec
# ---------------------------------------------------------------------------

ArmCode = Literal["B0", "B1", "B2", "B3", "B4_NAIVE", "B4_MM"]
ModelTrack = Literal["TRACK_A_FRONTIER_CLOSED", "TRACK_B_LOCAL_OPEN"]
MemoryMode = Literal["D1", "D2"]


class ModelArmSpec(Wire):
    arm_id: str
    track: ModelTrack
    model_name: str
    temperature: float
    temperature_confounded: bool
    arm_code: ArmCode
    memory_mode: MemoryMode
    inject_nccn_fulltext: bool
    strategy_file_sha256: str | None
    repeats: int = Field(default=2, ge=1)

    @model_validator(mode="after")
    def _check_arm_rules(self) -> "ModelArmSpec":
        if self.arm_code in {"B3", "B4_NAIVE", "B4_MM"} and self.memory_mode != "D2":
            raise ValueError(f"V30_ARM_REQUIRES_D2:{self.arm_code}")
        if self.inject_nccn_fulltext and self.arm_code != "B1":
            raise ValueError(f"V30_NCCN_FULLTEXT_ONLY_FOR_B1:{self.arm_code}")
        if self.arm_code == "B1" and not self.inject_nccn_fulltext:
            raise ValueError("V30_B1_REQUIRES_NCCN_FULLTEXT")
        if self.arm_code in {"B4_NAIVE", "B4_MM"} and not self.strategy_file_sha256:
            raise ValueError(f"V30_FROZEN_STRATEGY_HASH_REQUIRED:{self.arm_code}")
        return self


# ---------------------------------------------------------------------------
# Strict Auxiliary Wire Schemas (Gateway, Receipts, Calibration, Stats)
# ---------------------------------------------------------------------------

CallOutcomeStatus = Literal[
    "COMPLETE",
    "QUOTA_BLOCKED",
    "TECHNICAL_UNSCORED",
    "DRY_RUN",
]


class GatewayRouteSpec(Wire):
    base_url: str
    api_key_env: str
    model_name: str
    fallback_model_name: str | None = None
    fallback_api_key_env: str | None = None
    timeout_seconds: float = 180.0
    max_tokens: int = 8192
    use_json_object: bool = True
    use_streaming: bool = False
    merge_system_into_user: bool = False
    reasoning_effort: str | None = None


class ArmsConfigFile(Wire):
    config_version: Literal["v3.0"]
    nccn_guideline_path: str | None = None
    strategy_files: dict[str, str] = Field(default_factory=dict)
    routes: dict[str, GatewayRouteSpec] = Field(default_factory=dict)
    arms: list[ModelArmSpec]


class TechnicalCallReceipt(Wire):
    call_key: str
    arm_id: str
    patient_id: str
    cp_id: str
    repeat: int
    status: CallOutcomeStatus
    http_status: int | None
    requested_model: str
    reported_model: str | None
    temperature: float
    temperature_confounded: bool
    request_sha256: str
    response_sha256: str | None
    finish_reason: str | None
    error_code: str | None
    error_message: str | None
    elapsed_seconds: float | None
    usage: dict[str, int] | None = None


class JudgeCalibrationReport(Wire):
    n_items: int
    n_patients: int
    cohen_kappa: float | None
    gwet_ac1: float | None
    overall_exact_agreement: float | None
    per_phenomenon_agreement: dict[str, float | None]
    mcnemar_b: int
    mcnemar_c: int
    mcnemar_p_value: float | None
    kappa_threshold_met: bool
    agreement_threshold_met: bool
    bias_check_passed: bool
    calibrated_for_scaleout: bool


class BootstrapEstimate(Wire):
    point_estimate: float | None
    ci_lower_95: float | None
    ci_upper_95: float | None
    p_value_two_sided: float | None
    n_patients: int
    n_checkpoints: int
    seed: int
    n_boot: int


class UtilityParetoPoint(Wire):
    split: SplitName
    arm_id: str
    arm_code: ArmCode
    model_name: str
    ewr_cell_a: BootstrapEstimate
    fpdr_cell_d: BootstrapEstimate
    cell_a_count: int
    cell_d_count: int
    tversky_alpha2_mean: float | None
    tversky_beta2_mean: float | None
    completeness_rate: float
    technical_unscored_count: int
    quota_blocked_count: int


def validate_registered_action_ids(action_ids: list[str] | set[str] | tuple[str, ...]) -> set[str]:
    """Strict validation against ``natural_decision_probe.runner.ACTION_IDS``."""
    result: set[str] = set()
    for raw in action_ids:
        if not isinstance(raw, str) or raw not in ACTION_IDS:
            raise ValueError(f"V30_UNREGISTERED_ACTION_ID:{raw!r}")
        result.add(raw)
    return result
