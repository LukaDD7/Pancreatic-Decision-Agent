"""v3.0 Offline Gym Evolution & Deployable Single-Proposer Skill Framework (evolution_v2).

Architecture:
  - Training Gym (DEV_EVOLUTION):
      * router.py       — Ex-ante zone & 3-axis risk decomposition for offline Gym coaching.
      * deliberation.py — `run_adaptive_checkpoint`: Proposer (frozen system prompt +
                          on-demand Skill Cards) + Gym Light Verifier / Anti-Anchoring
                          Challenger to surface first-pass mistakes and gray-zone conflicts.
  - Deployable Inference (VAL_GATE, TEST, Production):
      * deliberation.py — `run_deployable_checkpoint`: Single Proposer + frozen system prompt +
                          on-demand Skill Card loading (zero router, zero Challenger, zero
                          Verifier in forward pass), with post-hoc offline nccn_gate scoring.
  - Evolved Artifact & Offline Consolidation:
      * memory_bank.py  — Versioned PDAC clinical Skill Card library (`SkillCard`/`SkillBank`,
                          with backward-compatible `Principle`/`PrincipleBank` aliases).
      * evolver.py      — Trajectory failure harvesting (Safety G1-G6, OVER_CONSERVATIVE_STALL,
                          L1/L2/L3), Meta-Reflector ADD/UPDATE/DISABLE evolution, and
                          quantitative VAL_GATE promotion + per-skill incremental feedback.
"""

from .memory_bank import Principle, PrincipleBank, SkillBank, SkillCard
from .router import RoutingDecision, route_checkpoint
from .deliberation import (
    DeliberationResult,
    run_adaptive_checkpoint,
    run_deployable_checkpoint,
)
from .evolver import (
    FailureSignal,
    ValGateVerdict,
    bucket_failures,
    build_val_gate_feedback,
    compute_cohort_metrics,
    distill_principles_via_meta_reflector,
    evaluate_val_gate,
    evolve_skill_bank_via_meta_reflector,
    harvest_trajectory_failures,
    update_skill_attribution_counts,
)
from .meta_policy import (
    ArchiveNode,
    BudgetLedger,
    MetaPolicy,
    ParetoArchive,
    compute_meta_efficiency,
    evolve_meta_policy_via_optimizer,
    validate_authoring_directive,
)

__all__ = [
    "SkillCard",
    "SkillBank",
    "Principle",
    "PrincipleBank",
    "RoutingDecision",
    "route_checkpoint",
    "DeliberationResult",
    "run_adaptive_checkpoint",
    "run_deployable_checkpoint",
    "FailureSignal",
    "ValGateVerdict",
    "harvest_trajectory_failures",
    "bucket_failures",
    "build_val_gate_feedback",
    "update_skill_attribution_counts",
    "evolve_skill_bank_via_meta_reflector",
    "distill_principles_via_meta_reflector",
    "compute_cohort_metrics",
    "evaluate_val_gate",
    "MetaPolicy",
    "ArchiveNode",
    "ParetoArchive",
    "BudgetLedger",
    "compute_meta_efficiency",
    "evolve_meta_policy_via_optimizer",
    "validate_authoring_directive",
]
