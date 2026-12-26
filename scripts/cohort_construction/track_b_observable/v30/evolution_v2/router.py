"""Layer 1A: Ex-Ante Adaptive Zone Router & Universal 3-Axis Risk Decomposition.

Routes each clinical checkpoint (using ONLY purified ex-ante clinical state) into:
  - GUIDELINE_FLOOR mode: clear-cut guideline-determinate checkpoint (single proposal +
    lightweight safety verifier, conserving inference compute and preventing overthinking).
  - DEEP_DELIBERATION mode: beyond-guideline gray-zone checkpoint with clinical equipoise
    or multi-axis tension (selectively allocates 3-role anti-anchoring deliberation).

The routing output uses disease-agnostic 3-axis risk tags:
  1) LOCAL_TECHNICAL_FEASIBILITY
  2) SYSTEMIC_BIOLOGICAL_TRAJECTORY
  3) HOST_PHYSIOLOGICAL_RESERVE
plus LONGITUDINAL_TRANSITION when prior checkpoint context is present.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List

from scripts.cohort_construction.track_b_observable.v30.nccn_gate import (
    classify_guideline_zone,
)


@dataclass
class RoutingDecision:
    """Output of Layer 1A adaptive router for a single checkpoint."""

    execution_mode: str                  # "GUIDELINE_FLOOR" | "DEEP_DELIBERATION"
    broad_zone: str                      # "GUIDELINE_DETERMINATE" | "BEYOND_GUIDELINE_GRAY_ZONE"
    zone: str                            # "GUIDELINE_DETERMINATE_BLOCKED" | "_CLEAR" | "BEYOND_GUIDELINE_GRAY_ZONE"
    risk_axes: List[str] = field(default_factory=list)
    blocking_reasons: List[str] = field(default_factory=list)
    gray_zone_triggers: List[str] = field(default_factory=list)
    has_prior_checkpoint: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _map_pdac_gates_to_universal_axes(
    patient_gates: Dict[str, Any],
    gray_zone_triggers: List[str],
    has_prior_checkpoint: bool,
) -> List[str]:
    """Map domain-extracted gate states into universal 3-axis clinical risk tags."""
    axes: List[str] = []

    g1 = patient_gates.get("G1_vascular_resectability", {}).get("state", "")
    g2 = patient_gates.get("G2_distant_metastasis", {}).get("state", "")
    g4_biliary = patient_gates.get("G4_biliary_status", {}).get("state", "")
    g4_ca199 = patient_gates.get("G4_biliary_status", {}).get("ca199_state", "")
    g5 = patient_gates.get("G5_post_nat_restaging", {}).get("state", "")
    g6 = patient_gates.get("G6_physiological_operability", {}).get("state", "")
    high_risk = bool(patient_gates.get("G7_mdt_and_molecular", {}).get("high_risk_features_present", False))

    if g1 in ("MET_BORDERLINE", "MET_LOCALLY_ADVANCED", "EQUIVOCAL_VASCULAR", "UNMET_NO_DEDICATED_IMAGING"):
        axes.append("LOCAL_TECHNICAL_FEASIBILITY")

    if (
        g2 in ("MET_CONFIRMED_M1", "EQUIVOCAL_INDETERMINATE_LESION", "UNMET_INCOMPLETE_STAGING")
        or g5 != "NA_TREATMENT_NAIVE"
        or high_risk
        or g4_ca199 == "CONFOUNDED_BY_OBSTRUCTION"
    ):
        axes.append("SYSTEMIC_BIOLOGICAL_TRAJECTORY")

    if (
        g6 in ("UNMET_UNASSESSED_HIGH_RISK", "ACTIVE_ACUTE_CONTRAINDICATION", "MEDICALLY_INOPERABLE")
        or g4_biliary in ("CHOLANGITIS_OR_FEVER", "SEVERE_SYMPTOMATIC_JAUNDICE")
    ):
        axes.append("HOST_PHYSIOLOGICAL_RESERVE")

    if has_prior_checkpoint or any("POST_NAT" in t for t in gray_zone_triggers):
        axes.append("LONGITUDINAL_TRANSITION")

    return axes or ["ANY"]


def route_checkpoint(
    patient_gates: Dict[str, Any],
    has_prior_checkpoint: bool = False,
) -> RoutingDecision:
    """Deterministically route a checkpoint from its ex-ante extracted clinical state."""
    z = classify_guideline_zone({"patient_gates": patient_gates})
    broad_zone = z["broad_zone"]
    zone = z["zone"]
    blocking = list(z["blocking_reasons"])
    gray_triggers = list(z["gray_zone_triggers"])

    risk_axes = _map_pdac_gates_to_universal_axes(
        patient_gates=patient_gates,
        gray_zone_triggers=gray_triggers,
        has_prior_checkpoint=has_prior_checkpoint,
    )

    execution_mode = (
        "DEEP_DELIBERATION"
        if broad_zone == "BEYOND_GUIDELINE_GRAY_ZONE"
        else "GUIDELINE_FLOOR"
    )

    return RoutingDecision(
        execution_mode=execution_mode,
        broad_zone=broad_zone,
        zone=zone,
        risk_axes=risk_axes,
        blocking_reasons=blocking,
        gray_zone_triggers=gray_triggers,
        has_prior_checkpoint=has_prior_checkpoint,
    )
