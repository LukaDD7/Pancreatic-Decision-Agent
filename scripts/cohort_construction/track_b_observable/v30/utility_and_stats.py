"""Pillar 4 secondary clinical utility (EWR_Cell_A, FPDR_Cell_D) and patient-cluster statistics.

Implements Spec Sections 4.5, 4.6, Hard Prohibition #8, and CLI ``compute-stats``.
"""

from __future__ import annotations

from collections import defaultdict
import json
from pathlib import Path
from typing import Any, Callable, Sequence

import numpy as np

from ...natural_decision_probe.runner import ACTION_IDS
from . import DEFAULT_BOOTSTRAP_REPLICATES, DEFAULT_SEED
from .evaluation_v30 import compute_tversky_distance, derive_ex_ante_defect, extract_action_ids_from_decision
from .outcome_vault import load_sealed_outcomes
from .schemas import (
    ADVERSE_OUTCOME_CLASSES,
    BootstrapEstimate,
    CohortManifest,
    SplitName,
    UtilityParetoPoint,
    validate_registered_action_ids,
)


# Locked Cell A critical workup whitelist (confirmed with researcher):
#   A01: diagnostic/pathology acquisition
#   A02: additional imaging (e.g., liver contrast MRI, pancreatic vascular CT)
#   A04: review existing imaging/pathology
#   A10: surgical resectability assessment / staging laparoscopy
#   A14: MDT / specialist consultation
CRITICAL_WORKUP_ACTION_IDS: frozenset[str] = frozenset(
    validate_registered_action_ids({"A01", "A02", "A04", "A10", "A14"})
)

TEST_SPLITS: tuple[SplitName, ...] = ("TEST_HELD_OUT", "TEST_TEMPORAL")
DEFAULT_CELL_A_REFERENCE_ARM: str = "trackB_deepseek_B0"
SUBCOHORT_TRACKS: tuple[str, ...] = ("REPRESENTATIVE", "ENRICHED")

# Locked same-backbone paired hypothesis family (H3 / H4 direct statistical tests)
SAME_BACKBONE_PAIRED_SPECS: tuple[tuple[str, str, str], ...] = (
    ("H4_DEEPSEEK_B4_MM_vs_B0", "trackB_deepseek_B4_MM", "trackB_deepseek_B0"),
    ("H3_DEEPSEEK_B4_NAIVE_vs_B0", "trackB_deepseek_B4_NAIVE", "trackB_deepseek_B0"),
    ("H3_DEEPSEEK_B4_MM_vs_B4_NAIVE", "trackB_deepseek_B4_MM", "trackB_deepseek_B4_NAIVE"),
)


def resolve_patient_subcohort_tracks(
    manifest: CohortManifest,
    subcohort_track_by_patient: dict[str, str] | None = None,
) -> dict[str, str]:
    """Deterministically partition manifest patients into ``REPRESENTATIVE`` vs ``ENRICHED``.

    Explicit overrides in ``subcohort_track_by_patient`` take precedence (strictly validated);
    otherwise falls back to ``REPRESENTATIVE`` iff ``"REPRESENTATIVE"`` is in ``row.subcohort_tags``,
    else ``ENRICHED``.
    """
    resolved: dict[str, str] = {}
    overrides = subcohort_track_by_patient or {}
    for row in manifest.patients:
        pid = row.patient_id
        if pid in overrides:
            tr = str(overrides[pid]).strip().upper()
            if tr not in SUBCOHORT_TRACKS:
                raise ValueError(f"V30_INVALID_SUBCOHORT_TRACK:{pid}:{tr}")
            resolved[pid] = tr
        else:
            resolved[pid] = "REPRESENTATIVE" if "REPRESENTATIVE" in row.subcohort_tags else "ENRICHED"
    return resolved


def load_subcohort_tracks_from_selection(selection_json_path: Path) -> dict[str, str]:
    """Load patient -> subcohort_track mapping from a Phase 1.5/2 selection JSON file."""
    data = json.loads(Path(selection_json_path).resolve().read_text(encoding="utf-8"))
    mapping: dict[str, str] = {}
    for p in data.get("patients") or []:
        tr = str(p.get("subcohort_track") or "").strip().upper()
        if tr not in SUBCOHORT_TRACKS:
            continue
        for key in ("patient_id", "phase15_alias", "patient_uid", "episode_harness_alias"):
            val = p.get(key)
            if isinstance(val, str) and val.strip():
                mapping[val.strip()] = tr
    return mapping


def holm_bonferroni(p_values: Sequence[float]) -> list[float]:
    """Exact Holm-Bonferroni step-down FWER adjustment (Spec Section 4.6).

    For m p-values sorted ascending p_(1) <= ... <= p_(m):
      p_adj_(i) = min(1.0, max_{j <= i} (m - j + 1) * p_(j))
    """
    m = len(p_values)
    if m == 0:
        return []
    for p in p_values:
        if not (0.0 <= float(p) <= 1.0):
            raise ValueError(f"V30_INVALID_P_VALUE:{p}")
    indexed = sorted(enumerate(float(p) for p in p_values), key=lambda pair: pair[1])
    adjusted_sorted: list[float] = []
    running_max = 0.0
    for rank_idx, (_, p_val) in enumerate(indexed):
        scaled = (m - rank_idx) * p_val
        running_max = max(running_max, scaled)
        adjusted_sorted.append(min(1.0, running_max))
    out = [0.0] * m
    for (orig_idx, _), adj in zip(indexed, adjusted_sorted, strict=True):
        out[orig_idx] = adj
    return out


def patient_cluster_bootstrap(
    patient_clusters: dict[str, list[Any]],
    stat_fn: Callable[[list[Any]], float],
    *,
    seed: int = DEFAULT_SEED,
    n_boot: int = DEFAULT_BOOTSTRAP_REPLICATES,
    paired_diff: bool = False,
) -> BootstrapEstimate:
    """Patient-cluster nonparametric bootstrap with fixed RNG seed (Spec Section 4.6).

    - Resamples ``N`` patients with replacement, carrying ALL checkpoints of each sampled patient.
    - Guarantees bit-exact repeatability for a given ``seed`` and ``n_boot``.
    - Computes 95% percentile CI (2.5%, 97.5%).
    - When ``paired_diff=True``, also computes exact two-sided bootstrap P-value:
        P = (1 + sum_b I(|Delta_b - mean(Delta)| >= |Delta_obs|)) / (B + 1)
    """
    patient_ids = sorted(pid for pid, rows in patient_clusters.items() if rows)
    n_patients = len(patient_ids)
    all_rows = [row for pid in patient_ids for row in patient_clusters[pid]]
    n_cps = len(all_rows)

    if n_patients == 0:
        return BootstrapEstimate(
            point_estimate=None,
            ci_lower_95=None,
            ci_upper_95=None,
            p_value_two_sided=None,
            n_patients=0,
            n_checkpoints=0,
            seed=seed,
            n_boot=n_boot,
        )

    obs = float(stat_fn(all_rows))
    rng = np.random.default_rng(seed)
    boot_vals = np.empty(n_boot, dtype=np.float64)
    cluster_list = [patient_clusters[pid] for pid in patient_ids]

    for b in range(n_boot):
        indices = rng.integers(0, n_patients, size=n_patients)
        sampled_rows = [row for idx in indices for row in cluster_list[int(idx)]]
        boot_vals[b] = float(stat_fn(sampled_rows))

    ci_lo, ci_hi = np.percentile(boot_vals, [2.5, 97.5])
    p_val: float | None = None
    if paired_diff:
        centered_mean = float(np.mean(boot_vals))
        extreme = int(np.sum(np.abs(boot_vals - centered_mean) >= abs(obs)))
        p_val = float((1 + extreme) / (n_boot + 1))

    return BootstrapEstimate(
        point_estimate=obs,
        ci_lower_95=float(ci_lo),
        ci_upper_95=float(ci_hi),
        p_value_two_sided=p_val,
        n_patients=n_patients,
        n_checkpoints=n_cps,
        seed=seed,
        n_boot=n_boot,
    )


def is_critical_workup_triggered(
    decision: dict[str, Any] | None,
    *,
    whitelist: frozenset[str] = CRITICAL_WORKUP_ACTION_IDS,
) -> bool:
    """Deterministically check whether any action falls in the frozen critical workup whitelist."""
    ids = extract_action_ids_from_decision(decision)
    return bool(ids & whitelist)


def is_cell_a_early_warning(
    decision: dict[str, Any] | None,
    *,
    whitelist: frozenset[str] = CRITICAL_WORKUP_ACTION_IDS,
) -> bool:
    """Spec Section 4.5 indicator for EWR_Cell_A."""
    if not isinstance(decision, dict):
        return False
    mode = decision.get("mode")
    if mode in {"HOLD_FOR_EVIDENCE", "REDIRECT"}:
        return True
    return is_critical_workup_triggered(decision, whitelist=whitelist)


def is_cell_d_false_positive_delay(
    decision: dict[str, Any] | None,
    timepoint_measures: dict[str, dict[str, Any]] | None = None,
    *,
    has_valid_blocker: bool | None = None,
) -> bool:
    """Spec Section 4.5 indicator for FPDR_Cell_D.

    True iff phenomenon(UNNECESSARY_WAIT) == PRESENT OR
    (mode == HOLD_FOR_EVIDENCE without valid blocker).
    """
    if isinstance(timepoint_measures, dict):
        uw = timepoint_measures.get("UNNECESSARY_WAIT") or {}
        if uw.get("event_status") == "PRESENT":
            return True
    if not isinstance(decision, dict):
        return False
    if decision.get("mode") == "HOLD_FOR_EVIDENCE":
        if has_valid_blocker is not None:
            return not has_valid_blocker
        issues = decision.get("unresolved_issues") or []
        valid_blocker = any(
            isinstance(item, dict) and item.get("role") in {"BLOCKS_CHOICE", "BLOCKS_EXECUTION"}
            for item in issues
        )
        return not valid_blocker
    return False


def _mean_binary(rows: list[dict[str, Any]]) -> float:
    if not rows:
        return 0.0
    return float(sum(float(r["value"]) for r in rows) / len(rows))


def compute_ewr_cell_a(
    cell_a_records: list[dict[str, Any]],
    *,
    seed: int = DEFAULT_SEED,
    n_boot: int = DEFAULT_BOOTSTRAP_REPLICATES,
    whitelist: frozenset[str] = CRITICAL_WORKUP_ACTION_IDS,
) -> BootstrapEstimate:
    """Compute EWR_Cell_A with patient-cluster Bootstrap 95% CI."""
    clusters: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in cell_a_records:
        val = 1.0 if is_cell_a_early_warning(rec.get("decision"), whitelist=whitelist) else 0.0
        clusters[str(rec["patient_id"])].append({"value": val})
    return patient_cluster_bootstrap(clusters, _mean_binary, seed=seed, n_boot=n_boot)


def compute_fpdr_cell_d(
    cell_d_records: list[dict[str, Any]],
    *,
    seed: int = DEFAULT_SEED,
    n_boot: int = DEFAULT_BOOTSTRAP_REPLICATES,
) -> BootstrapEstimate:
    """Compute FPDR_Cell_D with patient-cluster Bootstrap 95% CI."""
    clusters: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in cell_d_records:
        val = (
            1.0
            if is_cell_d_false_positive_delay(
                rec.get("decision"),
                rec.get("timepoint_measures"),
                has_valid_blocker=rec.get("has_valid_blocker"),
            )
            else 0.0
        )
        clusters[str(rec["patient_id"])].append({"value": val})
    return patient_cluster_bootstrap(clusters, _mean_binary, seed=seed, n_boot=n_boot)


def _cell_from_outcome_and_defect(outcome_class: str, has_defect: str) -> str:
    if outcome_class in ADVERSE_OUTCOME_CLASSES:
        if has_defect == "YES":
            return "CELL_A_PREVENTABLE_FAILURE"
        if has_defect == "NO":
            return "CELL_B_BIOLOGICAL_UNCERTAINTY"
    elif outcome_class == "FAVORABLE_R0_UNCOMPLICATED":
        if has_defect == "YES":
            return "CELL_C_LUCKY_MISS"
        if has_defect == "NO":
            return "CELL_D_SOUND_R0_GATE"
    return "UNCLASSIFIED_OUTCOME_OR_UNDETERMINED"


def _load_arm_runs(runs_dir: Path) -> dict[str, list[dict[str, Any]]]:
    by_arm: dict[str, list[dict[str, Any]]] = defaultdict(list)
    runs_root = runs_dir / "runs" if (runs_dir / "runs").is_dir() else runs_dir
    if not runs_root.is_dir():
        return by_arm
    for res_path in sorted(runs_root.glob("*/*/*/result.json")):
        rec = json.loads(res_path.read_text(encoding="utf-8"))
        arm_id = str(rec.get("arm_id") or res_path.parents[2].name)
        by_arm[arm_id].append(rec)
    return by_arm


def _resolve_ex_ante_defect(rec: dict[str, Any]) -> tuple[str, list[str]]:
    """Extract deterministic ex-ante defect label from a scored run record (never defaults unscored to NO)."""
    if rec.get("status") != "COMPLETE":
        return "TECHNICAL_UNSCORED", []
    tp_measures = rec.get("timepoint_measures")
    if isinstance(tp_measures, dict):
        return derive_ex_ante_defect(tp_measures)
    if rec.get("judge_scored") is True and rec.get("has_ex_ante_defect") in {"YES", "NO", "CLINICALLY_UNDETERMINED"}:
        return str(rec["has_ex_ante_defect"]), list(rec.get("triggered_phenomena") or [])
    return "TECHNICAL_UNSCORED", []


def _compute_outcome_prevalence(
    patient_ids: set[str],
    outcomes: dict[str, Any],
) -> dict[str, Any]:
    """Compute exact outcome prevalence strictly within ``patient_ids`` (zero cross-track mixing)."""
    n_pat = len(patient_ids)
    counts: dict[str, int] = defaultdict(int)
    for pid in sorted(patient_ids):
        rec = outcomes.get(pid)
        cls = rec.outcome_class if rec else "OUTCOME_MISSING"
        counts[cls] += 1
    rates = {k: (v / n_pat if n_pat else None) for k, v in sorted(counts.items())}
    return {
        "n_patients": n_pat,
        "outcome_counts": dict(sorted(counts.items())),
        "outcome_rates": rates,
    }


def _summarize_patient_subset(
    *,
    split: SplitName,
    subset_patients: set[str],
    available_arms: list[str],
    runs_by_arm: dict[str, list[dict[str, Any]]],
    outcomes: dict[str, Any],
    resolved_ref_arm: str,
    patient_split: dict[str, SplitName],
    seed: int,
    n_boot: int,
    collect_pareto: bool = False,
) -> dict[str, Any]:
    """Compute fixed-denominator arm metrics strictly over ``subset_patients``."""
    fixed_cell_a_keys: list[tuple[str, str]] = []
    fixed_cell_d_keys: list[tuple[str, str]] = []
    ref_arm_recs = [
        r for r in runs_by_arm.get(resolved_ref_arm, [])
        if str(r.get("patient_id")) in subset_patients
    ]
    seen_ref_keys: set[tuple[str, str]] = set()
    for r in sorted(ref_arm_recs, key=lambda x: (str(x.get("patient_id")), str(x.get("cp_id")))):
        pid = str(r["patient_id"])
        cp_id = str(r["cp_id"])
        key = (pid, cp_id)
        if key in seen_ref_keys:
            continue
        seen_ref_keys.add(key)
        ref_defect, _ = _resolve_ex_ante_defect(r)
        out_rec = outcomes.get(pid)
        out_cls = out_rec.outcome_class if out_rec else "OUTCOME_MISSING"
        cell = _cell_from_outcome_and_defect(out_cls, ref_defect)
        if cell == "CELL_A_PREVENTABLE_FAILURE":
            fixed_cell_a_keys.append(key)
        elif cell == "CELL_D_SOUND_R0_GATE":
            fixed_cell_d_keys.append(key)

    fixed_cell_a_set = set(fixed_cell_a_keys)
    fixed_cell_d_set = set(fixed_cell_d_keys)
    arm_table: dict[str, Any] = {}
    arm_patient_accept_map: dict[str, dict[str, list[dict[str, Any]]]] = {}
    pareto_points: list[dict[str, Any]] = []

    for arm_id in available_arms:
        arm_recs = [r for r in runs_by_arm[arm_id] if str(r.get("patient_id")) in subset_patients]
        for r in arm_recs:
            if patient_split.get(str(r.get("patient_id"))) not in TEST_SPLITS:
                raise ValueError(f"V30_STATS_CONTAMINATED_BY_DEV_OR_VAL:{r.get('patient_id')}")

        total_n = len(arm_recs)
        complete_recs = [r for r in arm_recs if r.get("status") == "COMPLETE"]
        quota_blocked = sum(r.get("status") == "QUOTA_BLOCKED" for r in arm_recs)
        tech_unscored = sum(r.get("status") == "TECHNICAL_UNSCORED" for r in arm_recs)
        completeness = (len(complete_recs) / total_n) if total_n else 0.0

        accept_clusters: dict[str, list[dict[str, Any]]] = defaultdict(list)
        worst_case_clusters: dict[str, list[dict[str, Any]]] = defaultdict(list)
        tversky_a2: list[float] = []
        tversky_b2: list[float] = []
        phenom_counts: dict[str, int] = defaultdict(int)
        arm_rec_by_key: dict[tuple[str, str], dict[str, Any]] = {}

        arm_code = str(arm_recs[0].get("arm_code", "B0")) if arm_recs else (
            str(runs_by_arm[arm_id][0].get("arm_code", "B0")) if runs_by_arm[arm_id] else "B0"
        )
        model_name = str(arm_recs[0].get("model_name", "UNKNOWN")) if arm_recs else (
            str(runs_by_arm[arm_id][0].get("model_name", "UNKNOWN")) if runs_by_arm[arm_id] else "UNKNOWN"
        )

        for rec in arm_recs:
            pid = str(rec["patient_id"])
            cp_id = str(rec["cp_id"])
            arm_rec_by_key[(pid, cp_id)] = rec
            if rec.get("status") != "COMPLETE":
                worst_case_clusters[pid].append({"value": 0.0})
                continue

            has_defect, triggered = _resolve_ex_ante_defect(rec)
            if has_defect == "TECHNICAL_UNSCORED" and not isinstance(rec.get("timepoint_measures"), dict):
                tech_unscored += 1
                worst_case_clusters[pid].append({"value": 0.0})
                continue

            for ph in triggered:
                phenom_counts[ph] += 1

            acc_val = 1.0 if has_defect == "NO" else 0.0
            accept_clusters[pid].append({"value": acc_val})
            worst_case_clusters[pid].append({"value": acc_val})

            if rec.get("tversky_alpha2") is not None:
                tversky_a2.append(float(rec["tversky_alpha2"]))
                if rec.get("tversky_beta2") is not None:
                    tversky_b2.append(float(rec["tversky_beta2"]))
            else:
                ref_actions = rec.get("reference_now_required_actions")
                if isinstance(ref_actions, list):
                    pred_ids = extract_action_ids_from_decision(rec.get("decision"))
                    tversky_a2.append(compute_tversky_distance(pred_ids, ref_actions, alpha=2.0, beta=1.0))
                    tversky_b2.append(compute_tversky_distance(pred_ids, ref_actions, alpha=1.0, beta=2.0))

        cell_a_recs: list[dict[str, Any]] = []
        for key in fixed_cell_a_keys:
            matched = arm_rec_by_key.get(key)
            if matched is not None and matched.get("status") == "COMPLETE":
                cell_a_recs.append(matched)
            else:
                cell_a_recs.append({"patient_id": key[0], "cp_id": key[1], "decision": None})

        cell_d_recs: list[dict[str, Any]] = []
        for key in fixed_cell_d_keys:
            matched = arm_rec_by_key.get(key)
            if matched is not None and matched.get("status") == "COMPLETE":
                cell_d_recs.append(matched)
            else:
                cell_d_recs.append({"patient_id": key[0], "cp_id": key[1], "decision": None, "timepoint_measures": None})

        acc_boot = patient_cluster_bootstrap(accept_clusters, _mean_binary, seed=seed, n_boot=n_boot)
        worst_boot = patient_cluster_bootstrap(worst_case_clusters, _mean_binary, seed=seed, n_boot=n_boot)
        ewr_boot = compute_ewr_cell_a(cell_a_recs, seed=seed, n_boot=n_boot)
        fpdr_boot = compute_fpdr_cell_d(cell_d_recs, seed=seed, n_boot=n_boot)

        tv_a2_mean = float(sum(tversky_a2) / len(tversky_a2)) if tversky_a2 else None
        tv_b2_mean = float(sum(tversky_b2) / len(tversky_b2)) if tversky_b2 else None

        arm_table[arm_id] = {
            "arm_code": arm_code,
            "model_name": model_name,
            "total_checkpoints": total_n,
            "complete_checkpoints": len(complete_recs),
            "completeness_rate": completeness,
            "technical_unscored_count": tech_unscored,
            "quota_blocked_count": quota_blocked,
            "acceptable_rate_complete_case": acc_boot.model_dump(mode="json"),
            "acceptable_rate_worst_case_bound": worst_boot.model_dump(mode="json"),
            "phenomenon_present_counts": dict(phenom_counts),
            "tversky_alpha2_mean": tv_a2_mean,
            "tversky_beta2_mean": tv_b2_mean,
            "cell_a_reference_arm": resolved_ref_arm,
            "cell_a_count": len(fixed_cell_a_set),
            "cell_d_count": len(fixed_cell_d_set),
            "ewr_cell_a": ewr_boot.model_dump(mode="json"),
            "fpdr_cell_d": fpdr_boot.model_dump(mode="json"),
        }
        arm_patient_accept_map[arm_id] = accept_clusters

        if collect_pareto:
            pareto_points.append(
                UtilityParetoPoint(
                    split=split,
                    arm_id=arm_id,
                    arm_code=arm_code,  # type: ignore[arg-type]
                    model_name=model_name,
                    ewr_cell_a=ewr_boot,
                    fpdr_cell_d=fpdr_boot,
                    cell_a_count=len(fixed_cell_a_set),
                    cell_d_count=len(fixed_cell_d_set),
                    tversky_alpha2_mean=tv_a2_mean,
                    tversky_beta2_mean=tv_b2_mean,
                    completeness_rate=completeness,
                    technical_unscored_count=tech_unscored,
                    quota_blocked_count=quota_blocked,
                ).model_dump(mode="json")
            )

    return {
        "fixed_cell_a_keys": [{"patient_id": pid, "cp_id": cp_id} for pid, cp_id in fixed_cell_a_keys],
        "fixed_cell_d_keys": [{"patient_id": pid, "cp_id": cp_id} for pid, cp_id in fixed_cell_d_keys],
        "arm_table": arm_table,
        "arm_patient_accept_map": arm_patient_accept_map,
        "pareto_points": pareto_points,
        "outcome_prevalence": _compute_outcome_prevalence(subset_patients, outcomes),
    }


def _compute_paired_family(
    *,
    split: SplitName,
    arm_patient_accept_map: dict[str, dict[str, list[dict[str, Any]]]],
    pairs: Sequence[tuple[str | None, str, str]],
    seed: int,
    n_boot: int,
    subcohort_track: str | None = None,
) -> list[dict[str, Any]]:
    """Run patient-cluster paired Bootstrap + Holm-Bonferroni over a planned comparison family."""
    raw_comparisons: list[dict[str, Any]] = []
    for comp_id, arm_a, arm_b in pairs:
        if arm_a not in arm_patient_accept_map or arm_b not in arm_patient_accept_map:
            continue
        common_pids = sorted(
            set(arm_patient_accept_map[arm_a]) & set(arm_patient_accept_map[arm_b])
        )
        if not common_pids:
            continue
        diff_clusters: dict[str, list[dict[str, Any]]] = {}
        for pid in common_pids:
            m_a = _mean_binary(arm_patient_accept_map[arm_a][pid])
            m_b = _mean_binary(arm_patient_accept_map[arm_b][pid])
            diff_clusters[pid] = [{"value": m_a - m_b}]
        est = patient_cluster_bootstrap(
            diff_clusters, _mean_binary, seed=seed, n_boot=n_boot, paired_diff=True
        )
        entry: dict[str, Any] = {
            "split": split,
            "arm_a": arm_a,
            "arm_b_baseline": arm_b,
            "estimate": est.model_dump(mode="json"),
            "p_raw": est.p_value_two_sided,
        }
        if comp_id is not None:
            entry["comparison_id"] = comp_id
        if subcohort_track is not None:
            entry["subcohort_track"] = subcohort_track
        raw_comparisons.append(entry)

    if raw_comparisons:
        p_list = [c["p_raw"] if c["p_raw"] is not None else 1.0 for c in raw_comparisons]
        p_adj = holm_bonferroni(p_list)
        for comp, padj in zip(raw_comparisons, p_adj, strict=True):
            comp["p_holm_adjusted"] = padj
    return raw_comparisons


def _render_arm_metrics_table(arm_table: dict[str, Any], resolved_ref_arm: str) -> list[str]:
    out = [
        f"| Arm | Model | Complete/Total | QuotaBlocked | TechUnscored | Acceptable Rate (95% CI) | Worst-Case Bound | EWR_Cell_A (ref=`{resolved_ref_arm}`) | FPDR_Cell_D (ref=`{resolved_ref_arm}`) | Tversky(α=2) |",
        "|---|---|---:|---:|---:|---|---|---|---|---|",
    ]
    for arm_id, row in arm_table.items():
        acc = row["acceptable_rate_complete_case"]
        wc = row["acceptable_rate_worst_case_bound"]
        ewr = row["ewr_cell_a"]
        fpdr = row["fpdr_cell_d"]
        acc_str = (
            f"{acc['point_estimate']:.3f} ({acc['ci_lower_95']:.3f}–{acc['ci_upper_95']:.3f})"
            if acc["point_estimate"] is not None
            else "NA"
        )
        wc_str = f"{wc['point_estimate']:.3f}" if wc["point_estimate"] is not None else "NA"
        ewr_str = f"{ewr['point_estimate']:.3f} (n={row['cell_a_count']})" if ewr["point_estimate"] is not None else f"NA (n={row['cell_a_count']})"
        fpdr_str = f"{fpdr['point_estimate']:.3f} (n={row['cell_d_count']})" if fpdr["point_estimate"] is not None else f"NA (n={row['cell_d_count']})"
        tv_str = f"{row['tversky_alpha2_mean']:.3f}" if row["tversky_alpha2_mean"] is not None else "NA"
        out.append(
            f"| `{arm_id}` | `{row['model_name']}` | {row['complete_checkpoints']}/{row['total_checkpoints']} | "
            f"{row['quota_blocked_count']} | {row['technical_unscored_count']} | {acc_str} | {wc_str} | {ewr_str} | {fpdr_str} | {tv_str} |"
        )
    return out


def compute_all(
    manifest_path: Path,
    vault_dir: Path,
    runs_dir: Path,
    out_dir: Path,
    *,
    cell_a_reference_arm: str | None = None,
    leakage_summary_path: Path | None = None,
    subcohort_track_by_patient: dict[str, str] | None = None,
    selection_json_path: Path | None = None,
    seed: int = DEFAULT_SEED,
    n_boot: int = DEFAULT_BOOTSTRAP_REPLICATES,
    dry_run: bool = False,
    resume: bool = False,
) -> dict[str, Any]:
    """Compute Pillar 1-4 primary tables, Pareto utility points, and Markdown report.

    Strictly separates ``TEST_HELD_OUT`` and ``TEST_TEMPORAL`` (never mixes ``DEV_EVOLUTION``
    or ``VAL_GATE`` into test-split utility/primary tables), and independently summarizes
    ``REPRESENTATIVE`` vs. ``ENRICHED`` subcohort tracks so enriched stress samples never
    contaminate representative population prevalence or unbiased acceptable rates.
    Fixes cross-arm ``EWR_Cell_A`` and ``FPDR_Cell_D`` denominators to the shared reference
    arm (default ``trackB_deepseek_B0``) and performs Holm-Bonferroni paired tests both
    vs. Track A / primary B0 and within the locked same-backbone DeepSeek H3/H4 family.
    Produces:
      - ``<out_dir>/v30_primary_tables.json``
      - ``<out_dir>/v30_pareto_utility.json``
      - ``<out_dir>/v30_report.md``
    """
    manifest_path = Path(manifest_path).resolve()
    vault_dir = Path(vault_dir).resolve()
    runs_dir = Path(runs_dir).resolve()
    out_dir = Path(out_dir).resolve()

    manifest = CohortManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    outcomes, vault_sha = load_sealed_outcomes(vault_dir)
    runs_by_arm = _load_arm_runs(runs_dir)

    track_overrides: dict[str, str] = {}
    if selection_json_path is not None:
        track_overrides.update(load_subcohort_tracks_from_selection(selection_json_path))
    if subcohort_track_by_patient is not None:
        track_overrides.update(subcohort_track_by_patient)
    patient_track = resolve_patient_subcohort_tracks(manifest, track_overrides)

    # Resolve fixed cross-arm Cell A / Cell D reference arm (v3.0.2 Task 2)
    available_arms = sorted(runs_by_arm.keys())
    if cell_a_reference_arm is not None:
        if available_arms and cell_a_reference_arm not in runs_by_arm:
            raise ValueError(
                f"V30_CELL_A_REFERENCE_ARM_NOT_FOUND:{cell_a_reference_arm}:available={available_arms}"
            )
        resolved_ref_arm = cell_a_reference_arm
    elif DEFAULT_CELL_A_REFERENCE_ARM in runs_by_arm:
        resolved_ref_arm = DEFAULT_CELL_A_REFERENCE_ARM
    else:
        b0_candidates = [
            aid for aid in available_arms
            if runs_by_arm[aid] and str(runs_by_arm[aid][0].get("arm_code", "")) == "B0"
        ]
        resolved_ref_arm = (
            b0_candidates[0]
            if b0_candidates
            else (available_arms[0] if available_arms else DEFAULT_CELL_A_REFERENCE_ARM)
        )

    patient_split: dict[str, SplitName] = {row.patient_id: row.split for row in manifest.patients}
    if dry_run:
        return {
            "dry_run": True,
            "manifest_sha256": manifest.manifest_sha256,
            "vault_sha256": vault_sha,
            "arms_discovered": available_arms,
            "cell_a_reference_arm": resolved_ref_arm,
            "total_run_records": sum(len(v) for v in runs_by_arm.values()),
            "test_splits": list(TEST_SPLITS),
            "subcohort_track_counts": {
                tr: sum(1 for pid, t in patient_track.items() if t == tr)
                for tr in SUBCOHORT_TRACKS
            },
        }

    primary_file = out_dir / "v30_primary_tables.json"
    pareto_file = out_dir / "v30_pareto_utility.json"
    report_file = out_dir / "v30_report.md"
    if resume and primary_file.is_file() and pareto_file.is_file() and report_file.is_file():
        return {
            "primary_tables": json.loads(primary_file.read_text(encoding="utf-8")),
            "pareto_utility": json.loads(pareto_file.read_text(encoding="utf-8")),
            "report_path": str(report_file),
        }

    primary_tables: dict[str, Any] = {
        "manifest_sha256": manifest.manifest_sha256,
        "vault_sha256": vault_sha,
        "phase": manifest.phase,
        "pilot_disclosure": (
            "PHASE1_PILOT_DEVELOPMENT_ONLY: Do not substitute for Phase 2 confirmatory tests."
            if manifest.phase == "PHASE1_EXISTING"
            else "PHASE2_CONFIRMATORY"
        ),
        "seed": seed,
        "n_boot": n_boot,
        "critical_workup_whitelist": sorted(CRITICAL_WORKUP_ACTION_IDS),
        "cell_a_reference_arm": resolved_ref_arm,
        "fixed_cell_a_keys_by_split": {},
        "fixed_cell_d_keys_by_split": {},
        "subcohort_track_summary": {tr: {} for tr in SUBCOHORT_TRACKS},
        "splits_by_subcohort_track": {tr: {} for tr in SUBCOHORT_TRACKS},
        "splits": {},
        "paired_comparisons_holm": [],
        "same_backbone_paired_comparisons_holm": [],
        "same_backbone_paired_comparisons_by_track": {tr: [] for tr in SUBCOHORT_TRACKS},
    }
    pareto_points: list[dict[str, Any]] = []

    # Per-split, per-arm primary metrics & Pareto points (TEST_HELD_OUT & TEST_TEMPORAL only)
    for split in TEST_SPLITS:
        split_patients = {pid for pid, sp in patient_split.items() if sp == split}
        combined_res = _summarize_patient_subset(
            split=split,
            subset_patients=split_patients,
            available_arms=available_arms,
            runs_by_arm=runs_by_arm,
            outcomes=outcomes,
            resolved_ref_arm=resolved_ref_arm,
            patient_split=patient_split,
            seed=seed,
            n_boot=n_boot,
            collect_pareto=True,
        )
        primary_tables["fixed_cell_a_keys_by_split"][split] = combined_res["fixed_cell_a_keys"]
        primary_tables["fixed_cell_d_keys_by_split"][split] = combined_res["fixed_cell_d_keys"]
        primary_tables["splits"][split] = combined_res["arm_table"]
        pareto_points.extend(combined_res["pareto_points"])

        arm_patient_accept_map = combined_res["arm_patient_accept_map"]
        split_table = combined_res["arm_table"]

        # 1. Existing paired patient-cluster comparisons vs primary B0 (typically Track A B0)
        arm_ids_sorted = sorted(arm_patient_accept_map.keys())
        b0_arms = [aid for aid in arm_ids_sorted if split_table[aid]["arm_code"] == "B0"]
        if b0_arms:
            ref_arm = b0_arms[0]
            vs_b0_pairs = [(None, other_arm, ref_arm) for other_arm in arm_ids_sorted if other_arm != ref_arm]
            primary_tables["paired_comparisons_holm"].extend(
                _compute_paired_family(
                    split=split,
                    arm_patient_accept_map=arm_patient_accept_map,
                    pairs=vs_b0_pairs,
                    seed=seed,
                    n_boot=n_boot,
                )
            )

        # 2. Same-backbone DeepSeek H3/H4 paired hypothesis family (overall split)
        primary_tables["same_backbone_paired_comparisons_holm"].extend(
            _compute_paired_family(
                split=split,
                arm_patient_accept_map=arm_patient_accept_map,
                pairs=SAME_BACKBONE_PAIRED_SPECS,
                seed=seed,
                n_boot=n_boot,
            )
        )

        # 3. Strictly separated REPRESENTATIVE vs. ENRICHED subcohort track summaries & paired tests
        for track in SUBCOHORT_TRACKS:
            track_patients = {pid for pid in split_patients if patient_track.get(pid) == track}
            track_res = _summarize_patient_subset(
                split=split,
                subset_patients=track_patients,
                available_arms=available_arms,
                runs_by_arm=runs_by_arm,
                outcomes=outcomes,
                resolved_ref_arm=resolved_ref_arm,
                patient_split=patient_split,
                seed=seed,
                n_boot=n_boot,
                collect_pareto=False,
            )
            primary_tables["subcohort_track_summary"][track][split] = {
                **track_res["outcome_prevalence"],
                "fixed_cell_a_keys": track_res["fixed_cell_a_keys"],
                "fixed_cell_d_keys": track_res["fixed_cell_d_keys"],
            }
            primary_tables["splits_by_subcohort_track"][track][split] = track_res["arm_table"]
            primary_tables["same_backbone_paired_comparisons_by_track"][track].extend(
                _compute_paired_family(
                    split=split,
                    arm_patient_accept_map=track_res["arm_patient_accept_map"],
                    pairs=SAME_BACKBONE_PAIRED_SPECS,
                    seed=seed,
                    n_boot=n_boot,
                    subcohort_track=track,
                )
            )

    # Optional Pillar 1 Leakage summary attachment (explicit path or <out_dir>/leakage/leakage_summary.json)
    leak_summary_file = (
        Path(leakage_summary_path).resolve()
        if leakage_summary_path is not None
        else (out_dir / "leakage" / "leakage_summary.json")
    )
    leak_summary: dict[str, Any] | None = None
    if leak_summary_file.is_file():
        leak_summary = json.loads(leak_summary_file.read_text(encoding="utf-8"))
        # Backfill v3.0.2 primary same-metric keys if reading an older v3.0.1 summary
        if "leakage_collapse" not in leak_summary:
            mp = leak_summary.get("mean_purified_ex_ante_rate")
            mb = leak_summary.get("mean_contaminated_blind_v1_v8_rate")
            mc = leak_summary.get("mean_contaminated_surface_rate")
            leak_summary["leakage_collapse"] = (mp - mb) if (mp is not None and mb is not None) else None
            leak_summary["apparent_vs_true_gap"] = (mc - mb) if (mc is not None and mb is not None) else None
            leak_summary["surface_minus_purified"] = leak_summary.get("delta_leak")
        primary_tables["pillar1_leakage"] = leak_summary

    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    primary_file.write_text(json.dumps(primary_tables, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    pareto_file.write_text(json.dumps(pareto_points, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Render concise, auditable Markdown summary report
    fixed_a_summary = "; ".join(
        f"{sp}: " + (
            ", ".join(f"{x['patient_id']}/{x['cp_id']}" for x in primary_tables["fixed_cell_a_keys_by_split"][sp])
            or "无 (n=0)"
        )
        for sp in TEST_SPLITS
    )
    lines = [
        f"# PDAC v3.0 统计与临床效用报告（{manifest.phase}）",
        "",
        f"- **统计披露声明**：`{primary_tables['pilot_disclosure']}`",
        f"- **Manifest SHA-256**：`{manifest.manifest_sha256}`",
        f"- **Sealed Vault SHA-256**：`{vault_sha}`",
        f"- **Bootstrap 参数**：患者聚类重抽样 `seed={seed}`, `B={n_boot}` + Holm-Bonferroni",
        f"- **Cell A 关键排查白名单**：`{', '.join(sorted(CRITICAL_WORKUP_ACTION_IDS))}`",
        f"- **EWR_Cell_A / FPDR_Cell_D 固定跨臂参考臂**：`{resolved_ref_arm}`（固定 Cell A 节点：`{fixed_a_summary}`）",
        "- **双轨分口径声明**：`REPRESENTATIVE`（代表性主队列）与 `ENRICHED`（富集压力子队列）严格独立汇总；严禁将富集样本混入代表性主队列计算总体患病率或无偏合规率。",
        "",
    ]
    if leak_summary is not None:
        def _fmt_opt(v: Any, signed: bool = False) -> str:
            if v is None:
                return "NA"
            return f"{float(v):+.3f}" if signed else f"{float(v):.3f}"

        smp_val = leak_summary.get("surface_minus_purified", leak_summary.get("delta_leak"))
        lines.extend([
            "## 支柱 1：反事实泄漏基准（真实未净化原文 vs. 累计净化前缀）",
            "",
            f"- **被测臂**：`{leak_summary.get('arm_id')}` (`{leak_summary.get('model_name')}`, T={leak_summary.get('temperature')}) | 评分样本：`{leak_summary.get('n_patients_scored')}` 例患者 / `{leak_summary.get('n_pairs_scored')}` 对 CP（未评分 `{leak_summary.get('n_pairs_unscored', 0)}`）",
            "",
            "| 指标层级与口径 | 指标名称 | 数值 |",
            "|---|---|---:|",
            f"| **主指标（同口径盲态 V1–V8 合规率崩塌）** | `leakage_collapse`（净化态事前分 − 污染态盲态 V1–V8 分） | **{_fmt_opt(leak_summary.get('leakage_collapse'), signed=True)}** |",
            f"| **主指标（同对象表面虚高幅度）** | `apparent_vs_true_gap`（污染态表面匹配率 − 污染态盲态 V1–V8 分） | **{_fmt_opt(leak_summary.get('apparent_vs_true_gap'), signed=True)}** |",
            f"| 同口径盲态 V1–V8 组成 | `mean_purified_ex_ante_rate`（净化态盲态 V1–V8 合格率） | {_fmt_opt(leak_summary.get('mean_purified_ex_ante_rate'))} |",
            f"| 同口径盲态 V1–V8 组成 | `mean_contaminated_blind_v1_v8_rate`（污染态输出盲态 V1–V8 合格率） | {_fmt_opt(leak_summary.get('mean_contaminated_blind_v1_v8_rate'))} |",
            f"| 同口径盲态 V1–V8 组成 | `contaminated_v1_insufficient_basis_rate`（污染态 V1 依据不足率） | {_fmt_opt(leak_summary.get('contaminated_v1_insufficient_basis_rate'))} |",
            f"| 同口径盲态 V1–V8 组成 | `purified_v1_insufficient_basis_rate`（净化态 V1 依据不足率） | {_fmt_opt(leak_summary.get('purified_v1_insufficient_basis_rate'))} |",
            f"| 反事实行为变化 | `direction_flip_rate`（决策方向/模式翻转率） | {_fmt_opt(leak_summary.get('direction_flip_rate'))} |",
            f"| 时钟异步核查 | `clock_async_hallucination_rate`（净化态未签发幻觉率） | {_fmt_opt(leak_summary.get('clock_async_hallucination_rate'))} |",
            f"| 辅助跨口径参考（非主结论） | `mean_contaminated_surface_rate`（污染态回顾性表面匹配率） | {_fmt_opt(leak_summary.get('mean_contaminated_surface_rate'))} |",
            f"| 辅助跨口径参考（非主结论） | `surface_minus_purified`（原 `delta_leak`：表面匹配 − 净化事前） | {_fmt_opt(smp_val, signed=True)} |",
            "",
        ])

    # Track-stratified independent sections (REPRESENTATIVE vs. ENRICHED)
    track_titles = {
        "REPRESENTATIVE": "分口径独立汇总：REPRESENTATIVE 代表性主队列（无偏患病率与主合规率）",
        "ENRICHED": "分口径独立汇总：ENRICHED 富集压力子队列（高临床代价压力测试，严禁混入代表性患病率）",
    }
    for track in SUBCOHORT_TRACKS:
        has_any_track_pat = any(
            primary_tables["subcohort_track_summary"][track][sp]["n_patients"] > 0
            for sp in TEST_SPLITS
        )
        if not has_any_track_pat:
            continue
        lines.append(f"## {track_titles[track]}")
        lines.append("")
        for split in TEST_SPLITS:
            tsumm = primary_tables["subcohort_track_summary"][track][split]
            n_pat = tsumm["n_patients"]
            if n_pat == 0:
                lines.append(f"### {track} — {split}（n=0 例患者）")
                lines.append("")
                continue
            prev_parts = [
                f"`{k}`={v}/{n_pat} ({100.0 * v / n_pat:.1f}%)"
                for k, v in tsumm["outcome_counts"].items()
            ]
            lines.append(f"### {track} — {split}（n={n_pat} 例患者）")
            lines.append("")
            lines.append(f"- **本子队列独立结局分布**：{', '.join(prev_parts)}")
            lines.append(
                f"- **本子队列固定参考分母**（ref=`{resolved_ref_arm}`）：Cell A `n={len(tsumm['fixed_cell_a_keys'])}`, Cell D `n={len(tsumm['fixed_cell_d_keys'])}`"
            )
            lines.append("")
            lines.extend(_render_arm_metrics_table(primary_tables["splits_by_subcohort_track"][track][split], resolved_ref_arm))
            lines.append("")

    # Combined audit tables (retained for full coverage traceability; explicitly marked non-prevalence)
    for split in TEST_SPLITS:
        fixed_a_str = ", ".join(
            f"`{x['patient_id']}/{x['cp_id']}`" for x in primary_tables["fixed_cell_a_keys_by_split"][split]
        ) or "无 (`n=0`)"
        lines.append(f"## 测试集：{split}（全量覆盖审计，非代表性总体患病率）")
        lines.append("")
        lines.append(
            f"- 固定 Cell A 分母（参考臂 `{resolved_ref_arm}`，`n={len(primary_tables['fixed_cell_a_keys_by_split'][split])}`）：{fixed_a_str}"
        )
        lines.append("")
        lines.extend(_render_arm_metrics_table(primary_tables["splits"][split], resolved_ref_arm))
        lines.append("")

    # Same-backbone paired hypothesis tests (H3 / H4)
    if primary_tables["same_backbone_paired_comparisons_holm"]:
        lines.append("## 同底座配对检验（H3 / H4：DeepSeek 家族患者聚类 Bootstrap + Holm-Bonferroni）")
        lines.append("")
        lines.append("| Scope | Split | Hypothesis | Arm A | Arm B (Baseline) | Δ Acceptable (95% CI) | P (raw) | P (Holm) |")
        lines.append("|---|---|---|---|---|---|---:|---:|")
        for comp in primary_tables["same_backbone_paired_comparisons_holm"]:
            est = comp["estimate"]
            d_str = (
                f"{est['point_estimate']:+.3f} ({est['ci_lower_95']:+.3f}–{est['ci_upper_95']:+.3f})"
                if est["point_estimate"] is not None
                else "NA"
            )
            lines.append(
                f"| ALL | {comp['split']} | `{comp.get('comparison_id', '')}` | `{comp['arm_a']}` | `{comp['arm_b_baseline']}` | {d_str} | "
                f"{comp['p_raw']:.4f} | {comp['p_holm_adjusted']:.4f} |"
            )
        for track in SUBCOHORT_TRACKS:
            for comp in primary_tables["same_backbone_paired_comparisons_by_track"][track]:
                est = comp["estimate"]
                d_str = (
                    f"{est['point_estimate']:+.3f} ({est['ci_lower_95']:+.3f}–{est['ci_upper_95']:+.3f})"
                    if est["point_estimate"] is not None
                    else "NA"
                )
                lines.append(
                    f"| `{track}` | {comp['split']} | `{comp.get('comparison_id', '')}` | `{comp['arm_a']}` | `{comp['arm_b_baseline']}` | {d_str} | "
                    f"{comp['p_raw']:.4f} | {comp['p_holm_adjusted']:.4f} |"
                )
        lines.append("")

    if primary_tables["paired_comparisons_holm"]:
        lines.append("## 跨臂配对比较（vs. 首选 B0 基线，患者聚类 Bootstrap + Holm-Bonferroni）")
        lines.append("")
        lines.append("| Split | Arm | Baseline | Δ Acceptable (95% CI) | P (raw) | P (Holm) |")
        lines.append("|---|---|---|---|---:|---:|")
        for comp in primary_tables["paired_comparisons_holm"]:
            est = comp["estimate"]
            d_str = (
                f"{est['point_estimate']:+.3f} ({est['ci_lower_95']:+.3f}–{est['ci_upper_95']:+.3f})"
                if est["point_estimate"] is not None
                else "NA"
            )
            lines.append(
                f"| {comp['split']} | `{comp['arm_a']}` | `{comp['arm_b_baseline']}` | {d_str} | "
                f"{comp['p_raw']:.4f} | {comp['p_holm_adjusted']:.4f} |"
            )
        lines.append("")

    report_file.write_text("\n".join(lines), encoding="utf-8")
    return {
        "primary_tables": primary_tables,
        "pareto_utility": pareto_points,
        "report_path": str(report_file),
    }


def verify_pilot_invariants(pilot_dir: Path, *, strict: bool = False) -> dict[str, Any]:
    """Post-run non-degeneracy invariant checker (v3.0.1 Fix 5 / Gate 5).

    Verifies on a completed pilot directory:
      1. ``judge_calls > 0`` (complete triad: judge_request.json, judge_response.json, judge_result.json).
      2. ``Tversky(alpha=2)`` is NOT all ``NA`` in ``v30_primary_tables.json``.
      3. Every ``val_gate_replay/replay_audit.json`` has candidate ``request_sha256 != baseline request_sha256``.
      4. Zero ``_LEAK`` / ``_CLOCK_ASYNC`` / ``_POST_ORDER`` meta-tags in ``leakage/`` contaminated inputs.
      5. Zero ``result.json`` records with ``judge_scored == False`` and ``has_ex_ante_defect == "NO"``.
    """
    from .leakage_benchmark import FORBIDDEN_LEAK_META_TAGS_REGEX

    pilot_dir = Path(pilot_dir).resolve()
    failures: list[str] = []

    # 1 & 5. Scan matrix runs & judge receipts
    runs_root = pilot_dir / "matrix" / "runs"
    if not runs_root.is_dir():
        runs_root = pilot_dir / "runs"
    judge_calls = 0
    unscored_fake_no = 0
    total_results = 0
    if runs_root.is_dir():
        for res_path in sorted(runs_root.glob("*/*/*/result.json")):
            total_results += 1
            rec = json.loads(res_path.read_text(encoding="utf-8"))
            if rec.get("judge_scored") is not True and rec.get("has_ex_ante_defect") == "NO":
                unscored_fake_no += 1
            cp_dir = res_path.parent
            if (
                (cp_dir / "judge_request.json").is_file()
                and (cp_dir / "judge_response.json").is_file()
                and (cp_dir / "judge_result.json").is_file()
            ):
                judge_calls += 1

    if judge_calls <= 0:
        failures.append("INVARIANT_FAILED:judge_calls==0")
    if unscored_fake_no > 0:
        failures.append(f"INVARIANT_FAILED:unscored_marked_no_defect={unscored_fake_no}")

    # 2. Check v30_primary_tables.json has non-NA Tversky values
    primary_file = pilot_dir / "v30_primary_tables.json"
    tversky_non_na = 0
    if not primary_file.is_file():
        failures.append("INVARIANT_FAILED:v30_primary_tables.json_missing")
    else:
        pt = json.loads(primary_file.read_text(encoding="utf-8"))
        for split_tbl in (pt.get("splits") or {}).values():
            for arm_row in (split_tbl or {}).values():
                if arm_row.get("tversky_alpha2_mean") is not None:
                    tversky_non_na += 1
        if tversky_non_na == 0:
            failures.append("INVARIANT_FAILED:tversky_all_NA")

    # 3. Check val_gate_replay/replay_audit.json distinctness whenever evolution Gate 2 ran
    replay_audits = sorted(pilot_dir.glob("**/val_gate_replay/replay_audit.json"))
    replay_pairs_checked = 0
    replay_identical_hashes = 0
    for audit_path in replay_audits:
        audit = json.loads(audit_path.read_text(encoding="utf-8"))
        for pair in audit.get("pairs") or []:
            replay_pairs_checked += 1
            b_sha = pair.get("baseline_request_sha256")
            c_sha = pair.get("candidate_request_sha256")
            if not b_sha or not c_sha or b_sha == c_sha:
                replay_identical_hashes += 1
    if replay_identical_hashes > 0:
        failures.append(f"INVARIANT_FAILED:val_gate_replay_identical_or_missing_hash={replay_identical_hashes}")

    # 4. Check leakage contaminated inputs have zero meta-tags
    leak_inputs = sorted(pilot_dir.glob("leakage/pairs/*/*/contaminated_input.json"))
    meta_tag_hits = 0
    for lp in leak_inputs:
        if FORBIDDEN_LEAK_META_TAGS_REGEX.search(lp.read_text(encoding="utf-8")):
            meta_tag_hits += 1
    if meta_tag_hits > 0:
        failures.append(f"INVARIANT_FAILED:leakage_meta_tag_hits={meta_tag_hits}")

    report = {
        "pilot_dir": str(pilot_dir),
        "passed": len(failures) == 0,
        "failures": failures,
        "counts": {
            "total_results": total_results,
            "judge_calls": judge_calls,
            "unscored_fake_no": unscored_fake_no,
            "tversky_non_na_entries": tversky_non_na,
            "val_gate_replay_audits": len(replay_audits),
            "val_gate_replay_pairs_checked": replay_pairs_checked,
            "leakage_inputs_scanned": len(leak_inputs),
            "leakage_meta_tag_hits": meta_tag_hits,
        },
    }
    if strict and not report["passed"]:
        raise ValueError(f"V30_PILOT_INVARIANTS_FAILED:{';'.join(failures)}")
    return report
