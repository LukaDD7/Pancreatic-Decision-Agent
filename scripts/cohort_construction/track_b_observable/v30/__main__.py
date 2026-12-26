"""Unified CLI entry point for PDAC v3.0 / v3.0.1 (Spec Section 5 + Fixes 1–5).

Usage:
  python -m scripts.cohort_construction.track_b_observable.v30 <subcommand> [options]

Every subcommand supports ``--dry-run`` and ``--resume``.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Sequence

from ..contracts import BASE_STRATEGY
from . import DEFAULT_BOOTSTRAP_REPLICATES, DEFAULT_SEED
from .blind_review_v30 import calibrate_judge, export_bundle
from .cohort_manifest import build_manifest
from .evaluation_v30 import score_runs_v1_v8
from .inventory_p1_cohort import run_p1_inventory
from .leakage_benchmark import run_benchmark
from .matrix_runner import (
    V30Gateway,
    _build_arm_system_prompt,
    _localized_repair_decision,
    _parse_observable_decision,
    run_matrix,
)
from .mm_evolution import build_real_evolver_fn, build_real_val_replay_fn, run_evolution
from .outcome_vault import draft_outcomes_from_raw_archive, load_sealed_outcomes, scan_strategy_leaks, seal_outcomes
from .schemas import ArmsConfigFile
from .utility_and_stats import DEFAULT_CELL_A_REFERENCE_ARM, compute_all, verify_pilot_invariants


def _print_json(obj: object) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2), flush=True)


def _make_gateway_solver_fn(arms_cfg: ArmsConfigFile, out_dir: Path, *, max_repair_rounds: int = 2):
    gw = V30Gateway(arms_cfg.routes)

    def _solve(arm, patient_id: str, cp_id: str, turn: dict, condition: str) -> dict:
        user_body = turn["user"]
        user_text = (
            user_body if isinstance(user_body, str) else json.dumps(user_body, ensure_ascii=False, separators=(",", ":"))
        )
        system_prompt = _build_arm_system_prompt(arm, strategy_text=BASE_STRATEGY)
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_text},
        ]
        resp = gw.chat_completion(arm.model_name, messages, temperature=arm.temperature, force_json_object=True)
        raw_text = resp.get("raw_text")
        repair_dir = out_dir / "pairs" / patient_id / cp_id / f"{condition.lower()}_repair"

        if resp["status"] == "COMPLETE":
            decision, errs = _parse_observable_decision(raw_text)
            if (decision is None or errs) and max_repair_rounds > 0:
                decision, errs, repair_logs, _ = _localized_repair_decision(
                    gw, arm, user_text, raw_text, decision, errs, repair_dir,
                    max_repair_rounds=max_repair_rounds,
                )
            else:
                repair_logs = []
            if decision is None or errs:
                return {"status": "TECHNICAL_UNSCORED", "decision": None, "receipt": resp, "repairs": repair_logs}
            return {"status": "COMPLETE", "decision": decision, "receipt": resp, "repairs": repair_logs}

        if (
            resp["status"] == "TECHNICAL_UNSCORED"
            and resp.get("error_code") == "TRUNCATED_LENGTH"
            and max_repair_rounds > 0
        ):
            decision, errs, repair_logs, _ = _localized_repair_decision(
                gw, arm, user_text, raw_text, None, [()], repair_dir,
                max_repair_rounds=max_repair_rounds,
            )
            if decision is not None and not errs:
                return {"status": "COMPLETE", "decision": decision, "receipt": resp, "repairs": repair_logs}
            return {"status": "TECHNICAL_UNSCORED", "decision": None, "receipt": resp, "repairs": repair_logs}

        return {"status": resp["status"], "decision": None, "receipt": resp}

    return _solve


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.cohort_construction.track_b_observable.v30",
        description="PDAC v3.0 / v3.0.1 Longitudinal Decision Study CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--dry-run", action="store_true", help="Validate contracts & hashes without external API calls")
        p.add_argument("--resume", action="store_true", help="Idempotent resume from existing receipts")

    # 1. build-manifest
    p_man = sub.add_parser("build-manifest", help="Build Phase 1 or Phase 2 patient-level CohortManifest")
    p_man.add_argument("--phase", required=True, choices=["PHASE1_EXISTING", "PHASE2_FULL_8K"])
    p_man.add_argument("--data-root", required=True, type=Path)
    p_man.add_argument("--out-dir", required=True, type=Path)
    p_man.add_argument("--seed", type=int, default=DEFAULT_SEED)
    p_man.add_argument("--temporal-cutoff-year", type=int, default=None)
    _add_common(p_man)

    # 2. seal-outcomes
    p_seal = sub.add_parser("seal-outcomes", help="Seal isolated downstream outcomes vault")
    p_seal.add_argument("--manifest", required=True, type=Path)
    p_seal.add_argument("--raw-outcome-source", type=Path, default=None)
    p_seal.add_argument("--vault-dir", required=True, type=Path)
    p_seal.add_argument("--draft-from-raw-archive", type=Path, default=None)
    p_seal.add_argument("--draft-out", type=Path, default=None)
    _add_common(p_seal)

    # 3. run-leakage
    p_leak = sub.add_parser("run-leakage", help="Run Pillar 1 Counterfactual Leakage Benchmark")
    p_leak.add_argument("--manifest", required=True, type=Path)
    p_leak.add_argument("--arm-spec", required=True, type=Path)
    p_leak.add_argument("--out-dir", required=True, type=Path)
    p_leak.add_argument("--upstream-root", type=Path, default=None)
    p_leak.add_argument("--raw-pdac-dir", type=Path, default=None)
    p_leak.add_argument("--vault-dir", type=Path, default=None)
    p_leak.add_argument("--splits", nargs="*", default=None)
    p_leak.add_argument("--max-workers", type=int, default=1)
    p_leak.add_argument("--judge-model", default=None)
    _add_common(p_leak)

    # 4. run-matrix
    p_mat = sub.add_parser("run-matrix", help="Run Pillar 2 Dual-Track x 6-Arm Matrix")
    p_mat.add_argument("--manifest", required=True, type=Path)
    p_mat.add_argument("--arms-config", required=True, type=Path)
    p_mat.add_argument("--out-dir", required=True, type=Path)
    p_mat.add_argument("--splits", nargs="*", default=None)
    p_mat.add_argument("--max-workers", type=int, default=1)
    p_mat.add_argument("--max-repair-rounds", type=int, default=2)
    _add_common(p_mat)

    # 4b. score-v1-v8 (v3.0.1 Fix 1)
    p_judge = sub.add_parser("score-v1-v8", help="Score COMPLETE matrix decisions with blind heterogeneous v08_contract V1-V8 Judge")
    p_judge.add_argument("--manifest", required=True, type=Path)
    p_judge.add_argument("--runs-dir", required=True, type=Path)
    p_judge.add_argument("--arms-config", required=True, type=Path)
    p_judge.add_argument("--splits", nargs="*", default=None)
    p_judge.add_argument("--arms", nargs="*", default=None)
    p_judge.add_argument("--temperature", type=float, default=0.6)
    p_judge.add_argument("--max-workers", type=int, default=1)
    _add_common(p_judge)

    # 5. run-evolution
    p_evo = sub.add_parser("run-evolution", help="Run Pillar 2 Three-Step M&M Policy Evolution with real VAL_GATE replay")
    p_evo.add_argument("--manifest", required=True, type=Path)
    p_evo.add_argument("--vault-dir", required=True, type=Path)
    p_evo.add_argument("--dev-runs-dir", required=True, type=Path)
    p_evo.add_argument("--regime", required=True, choices=["NAIVE_OUTCOME_REWARD", "MM_EX_ANTE_GATED"])
    p_evo.add_argument("--out-dir", required=True, type=Path)
    p_evo.add_argument("--arms-config", type=Path, default=None, help="Required in non-dry-run mode for real evolver & VAL_GATE replay")
    p_evo.add_argument("--evolver-model", default="MiniMax-M4")
    p_evo.add_argument("--target-model", default="deepseek-flash")
    p_evo.add_argument("--temperature", type=float, default=0.6)
    p_evo.add_argument("--max-workers", type=int, default=4)
    _add_common(p_evo)

    # 6a. export-blind
    p_exp = sub.add_parser("export-blind", help="Export clinician blind review HTML bundle (test splits only)")
    p_exp.add_argument("--manifest", required=True, type=Path)
    p_exp.add_argument("--runs-dir", required=True, type=Path)
    p_exp.add_argument("--out-dir", required=True, type=Path)
    p_exp.add_argument("--arm-left", default=None)
    p_exp.add_argument("--arm-right", default=None)
    p_exp.add_argument("--seed", type=int, default=DEFAULT_SEED)
    _add_common(p_exp)

    # 6b. calibrate-judge
    p_cal = sub.add_parser("calibrate-judge", help="Calibrate LLM-as-a-Judge against clinician responses")
    p_cal.add_argument("--judge-ratings", required=True, type=Path)
    p_cal.add_argument("--clinician-ratings", required=True, type=Path)
    p_cal.add_argument("--out-dir", required=True, type=Path)
    _add_common(p_cal)

    # 7. compute-stats
    p_stat = sub.add_parser("compute-stats", help="Compute Pillar 4 clinical utility & patient-cluster bootstrap stats")
    p_stat.add_argument("--manifest", required=True, type=Path)
    p_stat.add_argument("--vault-dir", required=True, type=Path)
    p_stat.add_argument("--runs-dir", required=True, type=Path)
    p_stat.add_argument("--out-dir", required=True, type=Path)
    p_stat.add_argument(
        "--cell-a-reference-arm",
        default=DEFAULT_CELL_A_REFERENCE_ARM,
        help="Fixed cross-arm reference arm defining Cell A / Cell D denominators (default: trackB_deepseek_B0)",
    )
    p_stat.add_argument(
        "--leakage-summary",
        type=Path,
        default=None,
        help="Optional explicit path to leakage_summary.json (e.g. isolated v3.0.2 leakage dir)",
    )
    p_stat.add_argument(
        "--selection-json",
        type=Path,
        default=None,
        help="Optional Phase 1.5/2 selection JSON defining explicit REPRESENTATIVE vs. ENRICHED subcohort_track",
    )
    p_stat.add_argument("--seed", type=int, default=DEFAULT_SEED)
    p_stat.add_argument("--n-boot", type=int, default=DEFAULT_BOOTSTRAP_REPLICATES)
    _add_common(p_stat)

    # 8. verify-pilot-invariants (v3.0.1 Fix 5)
    p_inv = sub.add_parser("verify-pilot-invariants", help="Verify post-run non-degeneracy invariants on a pilot directory")
    p_inv.add_argument("--pilot-dir", required=True, type=Path)
    p_inv.add_argument("--strict", action="store_true")
    _add_common(p_inv)

    # 9. inventory-p1 (v3.0.2 Task 4 — zero-API read-only P1 cohort inventory)
    p_p1 = sub.add_parser("inventory-p1", help="Read-only inventory of local P1 cohort and Phase 1.5 sampling feasibility")
    p_p1.add_argument("--raw-pdac-dir", type=Path, default=None)
    p_p1.add_argument("--out-dir", type=Path, default=Path("private/v30_runs"))
    p_p1.add_argument("--max-patients", type=int, default=None)
    _add_common(p_p1)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "build-manifest":
        _, summary = build_manifest(
            args.phase,
            args.data_root,
            args.out_dir,
            seed=args.seed,
            temporal_cutoff_year=args.temporal_cutoff_year,
            dry_run=args.dry_run,
            resume=args.resume,
        )
        _print_json(summary)
        return 0

    if args.command == "seal-outcomes":
        if args.draft_from_raw_archive is not None:
            draft_path = args.draft_out or (args.vault_dir / "outcomes_audit_draft.csv")
            rows = draft_outcomes_from_raw_archive(args.manifest, args.draft_from_raw_archive, draft_path)
            _print_json({"draft_csv": str(draft_path), "rows": len(rows)})
            if args.raw_outcome_source is None:
                return 0
        if args.raw_outcome_source is None:
            parser.error("--raw-outcome-source is required unless --draft-from-raw-archive is used alone")
        summary = seal_outcomes(
            args.manifest,
            args.raw_outcome_source,
            args.vault_dir,
            dry_run=args.dry_run,
            resume=args.resume,
        )
        _print_json(summary)
        return 0

    if args.command == "run-leakage":
        solver_fn = None
        judge_gw = None
        actual_surgery = None
        if args.vault_dir is not None:
            recs, _ = load_sealed_outcomes(args.vault_dir)
            actual_surgery = {pid: r.actual_surgery_performed for pid, r in recs.items()}
        if not args.dry_run:
            raw = json.loads(args.arm_spec.read_text(encoding="utf-8"))
            if "routes" in raw:
                parsed_cfg = ArmsConfigFile.model_validate(raw)
                solver_fn = _make_gateway_solver_fn(parsed_cfg, args.out_dir)
                judge_gw = V30Gateway(parsed_cfg.routes)
        _, summary = run_benchmark(
            args.manifest,
            args.arm_spec,
            args.out_dir,
            solver_fn=solver_fn,
            judge_gateway=judge_gw,
            judge_model=args.judge_model,
            upstream_root=args.upstream_root,
            raw_pdac_dir=args.raw_pdac_dir,
            actual_surgery_by_patient=actual_surgery,
            splits=tuple(args.splits) if args.splits else None,
            max_workers=args.max_workers,
            dry_run=args.dry_run,
            resume=args.resume,
        )
        _print_json(summary)
        return 0

    if args.command == "run-matrix":
        summary = run_matrix(
            args.manifest,
            args.arms_config,
            args.out_dir,
            splits=tuple(args.splits) if args.splits else None,
            max_workers=args.max_workers,
            max_repair_rounds=args.max_repair_rounds,
            dry_run=args.dry_run,
            resume=args.resume,
        )
        _print_json(summary)
        return 0

    if args.command == "score-v1-v8":
        summary = score_runs_v1_v8(
            args.manifest,
            args.runs_dir,
            args.arms_config,
            splits=tuple(args.splits) if args.splits else None,
            arms=tuple(args.arms) if args.arms else None,
            temperature=args.temperature,
            max_workers=args.max_workers,
            dry_run=args.dry_run,
            resume=args.resume,
        )
        _print_json(summary)
        return 0

    if args.command == "run-evolution":
        evolver_fn = None
        val_replay_fn = None
        strat_check_fn = None
        if not args.dry_run:
            if args.arms_config is None:
                raise RuntimeError("V30_VAL_REPLAY_REQUIRED: --arms-config is mandatory for non-dry-run evolution")
            evolver_fn = build_real_evolver_fn(
                args.arms_config, evolver_model=args.evolver_model, temperature=args.temperature
            )
            val_replay_fn = build_real_val_replay_fn(
                args.manifest,
                args.arms_config,
                args.out_dir,
                args.regime,
                target_model=args.target_model,
                temperature=args.temperature,
                max_workers=args.max_workers,
            )
            strat_check_fn = lambda txt: len(txt.strip()) >= 40 and len(scan_strategy_leaks(txt)) == 0
        res = run_evolution(
            args.manifest,
            args.vault_dir,
            args.dev_runs_dir,
            args.regime,
            args.out_dir,
            evolver_fn=evolver_fn,
            strategy_check_fn=strat_check_fn,
            val_replay_fn=val_replay_fn,
            dry_run=args.dry_run,
            resume=args.resume,
        )
        _print_json(res)
        return 0

    if args.command == "export-blind":
        res = export_bundle(
            args.manifest,
            args.runs_dir,
            args.out_dir,
            arm_left=args.arm_left,
            arm_right=args.arm_right,
            seed=args.seed,
            dry_run=args.dry_run,
            resume=args.resume,
        )
        _print_json(res)
        return 0

    if args.command == "calibrate-judge":
        rep = calibrate_judge(
            args.judge_ratings,
            args.clinician_ratings,
            args.out_dir,
            dry_run=args.dry_run,
            resume=args.resume,
        )
        _print_json(rep.model_dump(mode="json"))
        return 0

    if args.command == "compute-stats":
        res = compute_all(
            args.manifest,
            args.vault_dir,
            args.runs_dir,
            args.out_dir,
            cell_a_reference_arm=args.cell_a_reference_arm,
            leakage_summary_path=args.leakage_summary,
            selection_json_path=args.selection_json,
            seed=args.seed,
            n_boot=args.n_boot,
            dry_run=args.dry_run,
            resume=args.resume,
        )
        _print_json({"report_path": res.get("report_path"), "dry_run": args.dry_run})
        return 0

    if args.command == "verify-pilot-invariants":
        rep = verify_pilot_invariants(args.pilot_dir, strict=args.strict)
        _print_json(rep)
        return 0 if rep["passed"] else 1

    if args.command == "inventory-p1":
        rep = run_p1_inventory(
            raw_pdac_dir=args.raw_pdac_dir,
            out_dir=None if args.dry_run else args.out_dir,
            max_patients=args.max_patients,
        )
        _print_json({
            "total_patients": rep["total_patients"],
            "longitudinal_eligible": rep["longitudinal_availability"]["longitudinal_eligible"],
            "recommended_temporal_cutoff_year": rep["recommended_temporal_cutoff_year"],
            "json_path": rep.get("json_path"),
            "markdown_path": rep.get("markdown_path"),
        })
        return 0

    raise ValueError(f"V30_UNKNOWN_COMMAND:{args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
