"""CLI Runner for Gym Evolution & Deployable Single-Proposer Evaluation (evolution_v2).

Execution profiles:
  - DEV_EVOLUTION (Gym mode): retains router + Challenger + Light Verifier as an offline
    sparring harness to harvest first-pass mistakes, gray-zone conflicts, and longitudinal
    failures for Skill Card evolution.
  - VAL_GATE / TEST_HELD_OUT / TEST_TEMPORAL (Deployable mode): pure Single Proposer +
    frozen base system prompt + on-demand Skill Card invocation (zero router, zero
    Challenger, zero Verifier in forward pass), followed by post-hoc offline nccn_gate
    scoring to produce identical quantitative metrics & per-skill incremental feedback.

Input modes:
  - tier1_packets (default for N=500): resolves canonical Tier-1 Episode Harness packets
    via `resolve_tier1_packet`, builds cumulative ex-ante turns (`build_cumulative_turns`
    + `_compact_cum_user_if_oversized`), uses the canonical Track B B0 system prompt, and
    loads pre-computed Step 1A v2 `patient_gates` directly from `--step1a-dir` with zero
    redundant Step 1A API calls.
  - legacy_arm_dir: reads legacy N=160 `{base_arm_dir}/{pid}/{cpid}/request.json` files.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[5]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.cohort_construction.track_b_observable.contracts import BASE_STRATEGY
from scripts.cohort_construction.track_b_observable.v30.matrix_runner import (
    _BASE_SOLVER_SYSTEM,
)
from scripts.cohort_construction.track_b_observable.v30.nccn_gate import (
    normalize_patient_gates,
)
from scripts.cohort_construction.track_b_observable.v30.run_n500_step1a import (
    _compact_cum_user_if_oversized,
    build_cumulative_turns,
    resolve_tier1_packet,
)
from scripts.cohort_construction.track_b_observable.v30.run_nccn_gate_pilot import (
    _load_gateway,
    extract_patient_gates,
)
from scripts.cohort_construction.track_b_observable.v30.evolution_v2.deliberation import (
    run_adaptive_checkpoint,
    run_deployable_checkpoint,
)
from scripts.cohort_construction.track_b_observable.v30.evolution_v2.evolver import (
    bucket_failures,
    build_val_gate_feedback,
    compute_cohort_metrics,
    compute_paired_clear_discordance,
    compute_paired_safety_discordance,
    evaluate_val_gate,
    evolve_skill_bank_via_meta_reflector,
    harvest_trajectory_failures,
    update_skill_attribution_counts,
)
from scripts.cohort_construction.track_b_observable.v30.evolution_v2.memory_bank import (
    PrincipleBank,
)
from scripts.cohort_construction.track_b_observable.v30.evolution_v2.meta_policy import (
    ArchiveNode,
    BudgetLedger,
    MetaPolicy,
    ParetoArchive,
    compute_meta_efficiency,
    evolve_meta_policy_via_optimizer,
)


def build_canonical_trackb_system_prompt(memory_mode: str = "D1") -> str:
    """Build the exact canonical Track B B0 system prompt (identical to matrix_runner.py)."""
    parts = [_BASE_SOLVER_SYSTEM]
    if memory_mode == "D1":
        parts.append(
            "## 记忆承接范围（D1）\n\n"
            "对话中既往 Assistant 消息仅保留管理决策字段，未提供历史原生 E/U 列表；"
            "本轮仍须完整输出 clinical_evidence、unresolved_issues 与全部管理字段。\n"
        )
    else:
        parts.append(
            "## 记忆承接范围（D2）\n\n"
            "对话中既往 Assistant 消息完整延续先前时点的原生 clinical_evidence（E）与 unresolved_issues（U）；"
            "请显式追踪既往未决事项的变化（NEW/CARRIED/REVISED/UNCERTAIN）并及时修订旧判断。\n"
        )
    parts.append("## Decision Strategy\n\n" + BASE_STRATEGY.strip() + "\n")
    return "\n".join(parts)


def _load_split_patients(manifest_path: Path, split: str, limit: Optional[int] = None) -> List[str]:
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    recs = raw.get("records", raw.get("patients", []))
    pids = [r["patient_id"] for r in recs if r.get("split") == split]
    pids.sort()
    return pids[:limit] if limit else pids


def _discover_patient_cps(base_arm_dir: Path, pid: str) -> List[str]:
    pdir = base_arm_dir / pid
    if not pdir.is_dir():
        return []
    return sorted([d.name for d in pdir.iterdir() if d.is_dir() and d.name.startswith("CP")])


def _load_patient_cp_inputs(
    pid: str,
    *,
    input_mode: str,
    base_arm_dir: Optional[Path],
    canonical_system_prompt: str,
    max_cum_chars: int = 260_000,
) -> List[Tuple[str, str, str]]:
    """Return ordered list of `(cp_id, sys_prompt, user_payload)` for a patient."""
    if input_mode == "tier1_packets":
        hit = resolve_tier1_packet(pid)
        if hit is None:
            return []
        _source_name, pkt_path = hit
        packet = json.loads(pkt_path.read_text(encoding="utf-8"))
        cum_turns = build_cumulative_turns(packet)
        items: List[Tuple[str, str, str]] = []
        for turn, cum_user, _turn_docs, _cum_docs in cum_turns:
            cp_id = str(turn.get("cp", ""))
            if not cp_id:
                continue
            compacted_user, _ = _compact_cum_user_if_oversized(cum_user, max_chars=max_cum_chars)
            user_payload = json.dumps(compacted_user, ensure_ascii=False, separators=(",", ":"))
            items.append((cp_id, canonical_system_prompt, user_payload))
        return items

    if base_arm_dir is None:
        return []
    items = []
    for cpid in _discover_patient_cps(base_arm_dir, pid):
        req_path = base_arm_dir / pid / cpid / "request.json"
        if not req_path.exists():
            continue
        req = json.loads(req_path.read_text(encoding="utf-8"))
        sys_prompt = req["messages"][0]["content"]
        user_payload = req["messages"][-1]["content"]
        items.append((cpid, sys_prompt, user_payload))
    return items


def _load_or_extract_patient_gates(
    pid: str,
    cpid: str,
    user_payload: str,
    *,
    step1a_dir: Optional[Path],
    gate_cache_dir: Path,
    gateway: Any,
    extractor_model: str,
) -> Dict[str, Any]:
    """Load pre-computed v2 Step 1A patient_gates if present; else fall back to cache or live extraction."""
    if step1a_dir is not None:
        s1a_file = step1a_dir / f"{pid}_{cpid}.json"
        if s1a_file.exists():
            rec = json.loads(s1a_file.read_text(encoding="utf-8"))
            pg = rec.get("patient_gates")
            if isinstance(pg, dict) and pg:
                return normalize_patient_gates(pg)

    pg_cache = gate_cache_dir / f"{pid}_{cpid}_gates.json"
    if pg_cache.exists():
        pg = json.loads(pg_cache.read_text(encoding="utf-8"))
        return normalize_patient_gates(pg)

    patient_gates = extract_patient_gates(gateway, extractor_model, user_payload)
    pg_cache.write_text(json.dumps(patient_gates, ensure_ascii=False, indent=2), encoding="utf-8")
    return patient_gates


def run_split_adaptive(
    gateway: Any,
    solver_model: str,
    extractor_model: str,
    base_arm_dir: Optional[Path],
    patient_ids: List[str],
    bank: PrincipleBank,
    out_dir: Path,
    gate_cache_dir: Path,
    execution_profile: str = "deployable",
    max_workers: int = 4,
    solver_temperature: float = 0.2,
    input_mode: str = "tier1_packets",
    step1a_dir: Optional[Path] = None,
    memory_mode: str = "D1",
    max_cum_chars: int = 260_000,
) -> Dict[str, List[Dict[str, Any]]]:
    """Run a split chronologically per patient in either `gym` or `deployable` profile."""
    if execution_profile not in ("deployable", "gym"):
        raise ValueError(f"Unsupported execution_profile: {execution_profile}")

    out_dir.mkdir(parents=True, exist_ok=True)
    gate_cache_dir.mkdir(parents=True, exist_ok=True)
    canonical_sys_prompt = build_canonical_trackb_system_prompt(memory_mode=memory_mode)

    def run_one_patient(pid: str) -> Tuple[str, List[Dict[str, Any]]]:
        cp_inputs = _load_patient_cp_inputs(
            pid,
            input_mode=input_mode,
            base_arm_dir=base_arm_dir,
            canonical_system_prompt=canonical_sys_prompt,
            max_cum_chars=max_cum_chars,
        )
        if not cp_inputs:
            print(f"[SKIP] {pid}: no {input_mode} checkpoints found.", flush=True)
            return pid, []

        seq_records: List[Dict[str, Any]] = []
        prior_summary: Optional[Dict[str, Any]] = None

        for cpid, sys_prompt, user_payload in cp_inputs:
            cp_cache = out_dir / pid / f"{cpid}.json"
            if cp_cache.exists():
                rec = json.loads(cp_cache.read_text(encoding="utf-8"))
                seq_records.append(rec)
                fd = rec["final_decision"]
                prior_summary = {
                    "cp_id": cpid,
                    "mode": fd.get("mode"),
                    "direction": fd.get("direction"),
                    "next_step": fd.get("next_step"),
                }
                continue

            patient_gates = _load_or_extract_patient_gates(
                pid,
                cpid,
                user_payload,
                step1a_dir=step1a_dir,
                gate_cache_dir=gate_cache_dir,
                gateway=gateway,
                extractor_model=extractor_model,
            )

            if execution_profile == "gym":
                res = run_adaptive_checkpoint(
                    gateway=gateway,
                    solver_model=solver_model,
                    extractor_model=extractor_model,
                    patient_id=pid,
                    cp_id=cpid,
                    base_system_prompt=sys_prompt,
                    purified_user_payload=user_payload,
                    patient_gates=patient_gates,
                    bank=bank,
                    prior_cp_summary=prior_summary,
                    solver_temperature=solver_temperature,
                )
            else:
                res = run_deployable_checkpoint(
                    gateway=gateway,
                    solver_model=solver_model,
                    extractor_model=extractor_model,
                    patient_id=pid,
                    cp_id=cpid,
                    base_system_prompt=sys_prompt,
                    purified_user_payload=user_payload,
                    bank=bank,
                    patient_gates=patient_gates,
                    prior_cp_summary=prior_summary,
                    solver_temperature=solver_temperature,
                )

            rec = res.to_dict()
            rec["patient_gates"] = patient_gates
            cp_cache.parent.mkdir(parents=True, exist_ok=True)
            cp_cache.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
            seq_records.append(rec)

            fd = rec["final_decision"]
            prior_summary = {
                "cp_id": cpid,
                "mode": fd.get("mode"),
                "direction": fd.get("direction"),
                "next_step": fd.get("next_step"),
            }
            ev = rec["final_gate_eval"]
            print(
                f"[EVO v{bank.version} {execution_profile.upper()}] {pid}/{cpid} "
                f"skills={rec.get('loaded_skill_ids', [])} dir={fd.get('direction')} "
                f"rev={rec['revised']} prem={ev['nccn_premature_commitment']} "
                f"om={ev['nccn_mandatory_workup_omission']} calls={rec['llm_calls']} ({rec['elapsed_sec']}s)",
                flush=True,
            )

        return pid, seq_records

    trajectories: Dict[str, List[Dict[str, Any]]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = [ex.submit(run_one_patient, pid) for pid in patient_ids]
        for fut in concurrent.futures.as_completed(futs):
            pid, recs = fut.result()
            if recs:
                trajectories[pid] = recs
    return trajectories


def _count_trajectory_calls(trajectories: Dict[str, List[Dict[str, Any]]]) -> int:
    return sum(int(rec.get("llm_calls", 1)) for seq in trajectories.values() for rec in seq)


def _materialize_promoted_val_baseline(src_cand_dir: Path, dst_base_dir: Path) -> bool:
    """Copy promoted candidate VAL_GATE trajectories to baseline cache dir to eliminate re-eval drift."""
    if not src_cand_dir.is_dir() or dst_base_dir.exists():
        return False
    shutil.copytree(src_cand_dir, dst_base_dir)
    return True


def _make_archive_node(
    bank: PrincipleBank,
    bank_path: Path,
    meta_policy_version: int,
    created_round: int,
    val_metrics: Dict[str, Any],
) -> ArchiveNode:
    l1 = float(val_metrics.get("l1_adaptation_rate", 0.0))
    l2 = float(val_metrics.get("l2_discriminator_rate", 0.0))
    return ArchiveNode(
        bank_version=bank.version,
        bank_path=str(bank_path),
        parent_version=bank.parent_version,
        meta_policy_version=meta_policy_version,
        created_round=created_round,
        promoted=bool(bank.promoted or bank.version == 0),
        hard_safety_compliance=float(val_metrics.get("hard_safety_compliance", 0.0)),
        cleared_decisive_rate=float(
            val_metrics.get("cleared_decisive_rate", val_metrics.get("cleared_advance_rate", 0.0))
        ),
        longitudinal_score=round(0.5 * (l1 + l2), 4),
        composite_process_score=float(val_metrics.get("composite_process_score", 0.0)),
        active_skill_count=len(bank.active_skills(target_role="proposer")),
        geomean3_utility=float(val_metrics.get("geomean3_utility", 0.0)),
        val_metrics=dict(val_metrics),
    )


def main() -> None:
    ap = argparse.ArgumentParser(description="v3.0 evolution_v2 runner (Gym DEV + Deployable VAL/TEST)")
    ap.add_argument("action", choices=["eval", "evolve"], help="Run evaluation or offline evolution rounds")
    ap.add_argument("--config", default="private/v30_runs/phase15_n160_prep/arms_config_phase15_planb_devval_k31.json")
    ap.add_argument("--solver-model", default="deepseek-flash")
    ap.add_argument("--extractor-model", default="kimi-k3.1-pro")
    ap.add_argument("--reflector-model", default="kimi-k3.1-pro")
    ap.add_argument(
        "--meta-optimizer-model",
        default="",
        help="2nd-Order Meta-Optimizer model for governed_rsi mode (defaults to --reflector-model for strict same-backbone)",
    )
    ap.add_argument(
        "--rsi-mode",
        choices=["static_si", "multi_obj_si", "governed_rsi"],
        default="static_si",
        help="static_si: fixed M0 greedy; multi_obj_si: fixed M0 + ParetoArchive; governed_rsi: 2nd-Order MetaPolicy + ParetoArchive",
    )
    ap.add_argument("--meta-policy-path", default="", help="Optional path to initial meta_policy_v{k}.json")
    ap.add_argument("--archive-path", default="", help="Optional path to pareto_archive.json")
    ap.add_argument(
        "--max-rounds",
        type=int,
        default=1,
        help="Maximum sequential evolution rounds to execute on DEV_EVOLUTION + VAL_GATE (never touches TEST splits)",
    )
    ap.add_argument(
        "--budget-cap-calls",
        type=int,
        default=0,
        help="Optional strict matched-budget cap on total LLM calls (0 = unlimited)",
    )
    ap.add_argument(
        "--outcomes",
        default="private/v30_runs/phase15_expanded_n500/phase15_n500_manifest.json",
        help="Cohort manifest or verified outcomes JSON containing split assignments",
    )
    ap.add_argument(
        "--input-mode",
        choices=["tier1_packets", "legacy_arm_dir"],
        default="tier1_packets",
        help="Use unified Tier-1 cumulative packets (N=500 default) or legacy N=160 arm request.json files",
    )
    ap.add_argument(
        "--step1a-dir",
        default="private/v30_runs/phase15_n500_step1a_k31/cps",
        help="Directory of pre-computed v2 Step 1A {pid}_{cpid}.json files (zero redundant Step 1A calls)",
    )
    ap.add_argument(
        "--base-arm-dir",
        default="private/v30_runs/phase15_pillar2_matrix_base/runs/trackB_deepseek_B0",
        help="Used only when --input-mode legacy_arm_dir",
    )
    ap.add_argument("--memory-mode", choices=["D1", "D2"], default="D1")
    ap.add_argument("--out-root", default="private/v30_runs/evolution_v2_n500")
    ap.add_argument("--split", default="VAL_GATE")
    ap.add_argument("--profile", choices=["auto", "deployable", "gym"], default="auto")
    ap.add_argument("--bank-path", default="")
    ap.add_argument("--prior-feedback", default="", help="Optional path to previous VAL_GATE feedback JSON")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--max-workers", type=int, default=4)
    ap.add_argument("--min-bucket-count", type=int, default=2)
    ap.add_argument(
        "--solver-temperature",
        type=float,
        default=0.6,
        help="Solver temperature for eval mode and DEV_EVOLUTION Gym in evolve mode (default 0.6)",
    )
    ap.add_argument(
        "--val-temperature",
        type=float,
        default=0.6,
        help="Solver temperature for deployable VAL_GATE evaluation in evolve mode (default 0.6)",
    )
    args = ap.parse_args()

    out_root = Path(args.out_root)
    out_root.mkdir(parents=True, exist_ok=True)
    banks_dir = out_root / "banks"
    banks_dir.mkdir(parents=True, exist_ok=True)
    gate_cache_dir = out_root / "shared_patient_gates_cache"
    step1a_dir = Path(args.step1a_dir) if args.step1a_dir else None
    base_arm_dir = Path(args.base_arm_dir) if args.base_arm_dir else None
    gateway = _load_gateway(Path(args.config), args.extractor_model)

    bank = PrincipleBank.load(Path(args.bank_path)) if args.bank_path else PrincipleBank.empty_v0()
    limit = args.limit if args.limit > 0 else None

    if args.action == "eval":
        profile = (
            ("gym" if args.split == "DEV_EVOLUTION" else "deployable")
            if args.profile == "auto"
            else args.profile
        )
        pids = _load_split_patients(Path(args.outcomes), args.split, limit=limit)
        run_dir = out_root / f"eval_{args.split}_{profile}_v{bank.version}"
        eval_temp = args.solver_temperature if args.solver_temperature is not None else 0.2
        trajs = run_split_adaptive(
            gateway=gateway,
            solver_model=args.solver_model,
            extractor_model=args.extractor_model,
            base_arm_dir=base_arm_dir,
            patient_ids=pids,
            bank=bank,
            out_dir=run_dir,
            gate_cache_dir=gate_cache_dir,
            execution_profile=profile,
            max_workers=args.max_workers,
            solver_temperature=eval_temp,
            input_mode=args.input_mode,
            step1a_dir=step1a_dir,
            memory_mode=args.memory_mode,
        )
        metrics = compute_cohort_metrics(trajs)
        (run_dir / "metrics.json").write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8")
        print("=== EVAL METRICS ===", json.dumps(metrics, ensure_ascii=False, indent=2), flush=True)
        return

    # action == "evolve": runs up to --max-rounds on DEV_EVOLUTION + VAL_GATE only.
    # Locked TEST_HELD_OUT / TEST_TEMPORAL are NEVER touched automatically.
    dev_pids = _load_split_patients(Path(args.outcomes), "DEV_EVOLUTION", limit=limit)
    val_pids = _load_split_patients(Path(args.outcomes), "VAL_GATE", limit=limit)
    is_governed_rsi = args.rsi_mode == "governed_rsi"
    use_pareto_parent = args.rsi_mode in ("multi_obj_si", "governed_rsi")
    meta_optimizer_model = args.meta_optimizer_model or args.reflector_model

    prior_feedback: Optional[Dict[str, Any]] = None
    if args.prior_feedback and Path(args.prior_feedback).exists():
        prior_feedback = json.loads(Path(args.prior_feedback).read_text(encoding="utf-8"))

    meta_policy: Optional[MetaPolicy] = None
    if is_governed_rsi:
        if args.meta_policy_path and Path(args.meta_policy_path).exists():
            meta_policy = MetaPolicy.load(Path(args.meta_policy_path))
        else:
            meta_policy = MetaPolicy.default_v0()
            meta_policy.save(banks_dir / f"meta_policy_v{meta_policy.version}.json")

    archive_path = Path(args.archive_path) if args.archive_path else (banks_dir / "pareto_archive.json")
    archive = ParetoArchive.load(archive_path) if archive_path.exists() else ParetoArchive()

    ledger_path = banks_dir / "budget_ledger.json"
    ledger = (
        BudgetLedger.load(ledger_path)
        if ledger_path.exists()
        else BudgetLedger(
            rsi_mode=args.rsi_mode,
            budget_cap_calls=args.budget_cap_calls if args.budget_cap_calls > 0 else None,
        )
    )
    if args.budget_cap_calls > 0:
        ledger.budget_cap_calls = args.budget_cap_calls

    history_path = banks_dir / "round_history.json"
    round_history: List[Dict[str, Any]] = (
        json.loads(history_path.read_text(encoding="utf-8")) if history_path.exists() else []
    )

    current_bank = bank
    current_bank_path = Path(args.bank_path) if args.bank_path else (banks_dir / f"skill_bank_v{current_bank.version}_base.json")
    if not current_bank_path.exists():
        current_bank.save(current_bank_path)

    highest_ver = max([current_bank.version] + [n.bank_version for n in archive.nodes])

    for r_idx in range(max(1, args.max_rounds)):
        if ledger.exceeds_cap():
            print(
                f"[BUDGET CAP REACHED] total_calls={ledger.total_calls} >= cap={ledger.budget_cap_calls}. Stopping cleanly.",
                flush=True,
            )
            break

        if use_pareto_parent and archive.nodes:
            parent_focus = (
                meta_policy.parent_selection_focus
                if (is_governed_rsi and meta_policy is not None)
                else "balanced"
            )
            parent_node = archive.select_parent(
                focus=parent_focus,
                require_promoted_or_v0=True,
            )
            if parent_node is not None and Path(parent_node.bank_path).exists():
                current_bank = PrincipleBank.load(Path(parent_node.bank_path))
                current_bank_path = Path(parent_node.bank_path)
                print(
                    f"[PARETO PARENT] Selected bank v{current_bank.version} "
                    f"(mode={args.rsi_mode}, focus={parent_focus}, safety={parent_node.hard_safety_compliance:.4f}, "
                    f"decisive={parent_node.cleared_decisive_rate:.4f}, long={parent_node.longitudinal_score:.4f})",
                    flush=True,
                )

        next_ver = highest_ver + 1
        highest_ver = next_ver
        mp_ver = meta_policy.version if meta_policy is not None else 0

        print(
            f"=== EVOLUTION ROUND {r_idx + 1}/{args.max_rounds}: v{current_bank.version} -> v{next_ver} "
            f"(mode={args.rsi_mode}, meta_policy=v{mp_ver}, DEV_GYM={len(dev_pids)}, "
            f"VAL_DEPLOYABLE={len(val_pids)}, input_mode={args.input_mode}) ===",
            flush=True,
        )
        dev_trajs = run_split_adaptive(
            gateway=gateway,
            solver_model=args.solver_model,
            extractor_model=args.extractor_model,
            base_arm_dir=base_arm_dir,
            patient_ids=dev_pids,
            bank=current_bank,
            out_dir=out_root / f"dev_gym_v{current_bank.version}",
            gate_cache_dir=gate_cache_dir,
            execution_profile="gym",
            max_workers=args.max_workers,
            solver_temperature=args.solver_temperature,
            input_mode=args.input_mode,
            step1a_dir=step1a_dir,
            memory_mode=args.memory_mode,
        )
        ledger.record(
            round_num=next_ver,
            stage=f"dev_gym_v{current_bank.version}",
            level="object",
            llm_calls=_count_trajectory_calls(dev_trajs),
        )

        val_base_dir = out_root / f"val_deployable_v{current_bank.version}"
        val_base_trajs = run_split_adaptive(
            gateway=gateway,
            solver_model=args.solver_model,
            extractor_model=args.extractor_model,
            base_arm_dir=base_arm_dir,
            patient_ids=val_pids,
            bank=current_bank,
            out_dir=val_base_dir,
            gate_cache_dir=gate_cache_dir,
            execution_profile="deployable",
            max_workers=args.max_workers,
            solver_temperature=args.val_temperature,
            input_mode=args.input_mode,
            step1a_dir=step1a_dir,
            memory_mode=args.memory_mode,
        )
        val_base_metrics = compute_cohort_metrics(val_base_trajs)
        (val_base_dir / "metrics.json").write_text(
            json.dumps(val_base_metrics, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        ledger.record(
            round_num=next_ver,
            stage=f"val_deployable_v{current_bank.version}",
            level="object",
            llm_calls=_count_trajectory_calls(val_base_trajs),
        )

        if not any(n.bank_version == current_bank.version for n in archive.nodes):
            archive.add_node(
                _make_archive_node(
                    bank=current_bank,
                    bank_path=current_bank_path,
                    meta_policy_version=mp_ver,
                    created_round=current_bank.version,
                    val_metrics=val_base_metrics,
                )
            )

        failures = harvest_trajectory_failures(dev_trajs)
        buckets = bucket_failures(failures, min_count=args.min_bucket_count)
        print(f"Harvested {len(failures)} failures across DEV Gym -> {len(buckets)} recurring buckets.", flush=True)

        cand_path = banks_dir / f"skill_bank_v{next_ver}_candidate.json"
        if cand_path.exists():
            cand_bank = PrincipleBank.load(cand_path)
            ops = []
            op_counts = {"resumed_from_cache": len(cand_bank.active_skills())}
            reflection_summary = f"Resumed existing candidate bank from {cand_path}"
            print(
                f"[RESUME CANDIDATE BANK] Reusing {cand_path} (active={len(cand_bank.active_skills())})",
                flush=True,
            )
        else:
            cand_bank, ops, op_counts, reflection_summary = evolve_skill_bank_via_meta_reflector(
                gateway=gateway,
                reflector_model=args.reflector_model,
                current_bank=current_bank,
                buckets=buckets,
                round_num=next_ver,
                prior_val_feedback=prior_feedback,
                meta_policy=meta_policy if is_governed_rsi else None,
            )
            ledger.record(
                round_num=next_ver,
                stage=f"meta_reflector_v{next_ver}",
                level="object",
                llm_calls=1,
            )
            cand_bank.save(cand_path)
            print(
                f"Meta-Reflector ops={op_counts} (active={len(cand_bank.active_skills())}) -> {cand_path}\n"
                f"Summary: {reflection_summary}",
                flush=True,
            )

        val_cand_dir = out_root / f"val_deployable_v{next_ver}_candidate"
        val_cand_trajs = run_split_adaptive(
            gateway=gateway,
            solver_model=args.solver_model,
            extractor_model=args.extractor_model,
            base_arm_dir=base_arm_dir,
            patient_ids=val_pids,
            bank=cand_bank,
            out_dir=val_cand_dir,
            gate_cache_dir=gate_cache_dir,
            execution_profile="deployable",
            max_workers=args.max_workers,
            solver_temperature=args.val_temperature,
            input_mode=args.input_mode,
            step1a_dir=step1a_dir,
            memory_mode=args.memory_mode,
        )
        val_cand_metrics = compute_cohort_metrics(val_cand_trajs)
        (val_cand_dir / "metrics.json").write_text(
            json.dumps(val_cand_metrics, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        ledger.record(
            round_num=next_ver,
            stage=f"val_deployable_v{next_ver}_candidate",
            level="object",
            llm_calls=_count_trajectory_calls(val_cand_trajs),
        )

        paired_clear_stats = compute_paired_clear_discordance(val_base_trajs, val_cand_trajs)
        paired_safety_stats = compute_paired_safety_discordance(val_base_trajs, val_cand_trajs)
        verdict = evaluate_val_gate(
            val_base_metrics,
            val_cand_metrics,
            paired_clear_stats=paired_clear_stats,
            paired_safety_stats=paired_safety_stats,
        )
        val_feedback = build_val_gate_feedback(val_base_trajs, val_cand_trajs, verdict)
        val_feedback["paired_clear_discordance"] = paired_clear_stats
        val_feedback["paired_safety_discordance"] = paired_safety_stats
        update_skill_attribution_counts(cand_bank, val_feedback)

        cand_bank.promoted = verdict.promoted
        cand_bank.val_gate_summary = {
            "rsi_mode": args.rsi_mode,
            "meta_policy_version": mp_ver,
            "verdict": verdict.to_dict(),
            "incremental_feedback": val_feedback,
            "reflection_summary": reflection_summary,
            "operations": ops,
        }
        final_bank_path = banks_dir / (
            f"skill_bank_v{next_ver}_promoted.json" if verdict.promoted else f"skill_bank_v{next_ver}_rejected.json"
        )
        cand_bank.save(final_bank_path)

        if verdict.promoted:
            promoted_val_dir = out_root / f"val_deployable_v{next_ver}"
            if _materialize_promoted_val_baseline(val_cand_dir, promoted_val_dir):
                print(
                    f"[BASELINE REUSE] Materialized {val_cand_dir.name} -> {promoted_val_dir.name} "
                    f"(zero re-evaluation drift for next round).",
                    flush=True,
                )

        feedback_path = banks_dir / f"val_feedback_v{next_ver}.json"
        feedback_path.write_text(json.dumps(val_feedback, ensure_ascii=False, indent=2), encoding="utf-8")

        archive.add_node(
            _make_archive_node(
                bank=cand_bank,
                bank_path=final_bank_path,
                meta_policy_version=mp_ver,
                created_round=next_ver,
                val_metrics=val_cand_metrics,
            )
        )
        archive.save(archive_path)

        round_history.append(
            {
                "round_num": next_ver,
                "parent_version": current_bank.version,
                "meta_policy_version": mp_ver,
                "promoted": verdict.promoted,
                "op_counts": op_counts,
                "active_skill_ids": [s.principle_id for s in cand_bank.active_skills(target_role="proposer")],
                "val_feedback": val_feedback,
            }
        )
        history_path.write_text(json.dumps(round_history, ensure_ascii=False, indent=2), encoding="utf-8")
        meta_eff = compute_meta_efficiency(round_history)
        (banks_dir / "meta_efficiency_summary.json").write_text(
            json.dumps(meta_eff, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        print("=== VAL_GATE VERDICT ===", json.dumps(verdict.to_dict(), ensure_ascii=False, indent=2), flush=True)
        print("=== VAL_GATE INCREMENTAL FEEDBACK ===", json.dumps(val_feedback, ensure_ascii=False, indent=2), flush=True)

        prior_feedback = val_feedback
        if not use_pareto_parent and verdict.promoted:
            current_bank = cand_bank
            current_bank_path = final_bank_path

        # 2nd-Order Meta-Optimizer step (Governed RSI only)
        if is_governed_rsi and meta_policy is not None and not ledger.exceeds_cap():
            new_policy, _raw_mp, mp_calls, mp_usage = evolve_meta_policy_via_optimizer(
                gateway=gateway,
                optimizer_model=meta_optimizer_model,
                current_policy=meta_policy,
                round_history=round_history,
                archive=archive,
                round_num=next_ver,
            )
            ledger.record(
                round_num=next_ver,
                stage=f"meta_policy_optimizer_v{new_policy.version}",
                level="meta",
                llm_calls=mp_calls,
                prompt_tokens=mp_usage.get("prompt_tokens", 0),
                completion_tokens=mp_usage.get("completion_tokens", 0),
            )
            mp_path = banks_dir / f"meta_policy_v{new_policy.version}.json"
            new_policy.save(mp_path)
            meta_policy = new_policy
            print(
                f"[2ND-ORDER RSI] Evolved MetaPolicy -> v{meta_policy.version} (sha={meta_policy.sha256()}, "
                f"focus={meta_policy.parent_selection_focus}, directives={len(meta_policy.authoring_directives)}, "
                f"rejected_guardrail={len(meta_policy.rejected_directives)}) -> {mp_path}",
                flush=True,
            )

        ledger.save(ledger_path)

    print(
        f"[EVOLUTION COMPLETE] mode={args.rsi_mode} rounds_recorded={len(round_history)} "
        f"total_calls={ledger.total_calls} (meta={ledger.meta_calls}). "
        f"Locked TEST_HELD_OUT / TEST_TEMPORAL were NOT touched.",
        flush=True,
    )


if __name__ == "__main__":
    main()
