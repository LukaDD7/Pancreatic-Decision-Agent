#!/usr/bin/env python3
"""Overnight Autonomous Orchestrator for PDAC N=500 Evolution & Dual-Test Evaluation.

Runs safely without disturbing in-flight evolution processes:
  1. Immediately runs DS v0 and MM4 v0 baselines on BOTH locked test sets
     (TEST_HELD_OUT -> TEST_TEMPORAL) with automatic retry/resume on transient errors.
  2. Watches the 3 in-flight evolution logs (DS Static SI, DS Governed RSI, MM4 Static SI)
     using strict delta-count of `[EVOLUTION COMPLETE]` lines (zero false positives).
  3. If MM4 Static SI Round 1 finishes without a promoted bank (v1 rejected), automatically
     launches MM4 Round 2 using `val_feedback_v1.json`.
  4. As soon as each evolution track finishes with a VAL_GATE-promoted frozen skill bank
     (bank_version > 0, promoted=True, highest composite_process_score), automatically
     evaluates that frozen bank on TEST_HELD_OUT and TEST_TEMPORAL.
  5. Generates consolidated offensive + defensive harvest summary JSON.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[5]
PYTHON = str(REPO_ROOT / ".venv/bin/python")
RUNNER = str(REPO_ROOT / "scripts/cohort_construction/track_b_observable/v30/evolution_v2/runner.py")
OFFENSIVE = str(REPO_ROOT / "scripts/cohort_construction/track_b_observable/v30/evolution_v2/offensive_metrics.py")
CFG = str(REPO_ROOT / "private/v30_runs/phase15_expanded_n500/arms_config_n500_same_backbone.json")
MANIFEST = str(REPO_ROOT / "private/v30_runs/phase15_expanded_n500/phase15_n500_manifest.json")
RUNS_DIR = REPO_ROOT / "private/v30_runs"

_LOG_LOCK = threading.Lock()


def log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _LOG_LOCK:
        print(f"[{ts}] {msg}", flush=True)


def _count_complete_markers(log_path: Path) -> int:
    if not log_path.exists():
        return 0
    try:
        text = log_path.read_text(encoding="utf-8", errors="ignore")
        return text.count("[EVOLUTION COMPLETE]")
    except Exception:
        return 0


def _run_with_retry(cmd: List[str], tag: str, log_file: Path, max_attempts: int = 3) -> bool:
    for attempt in range(1, max_attempts + 1):
        log(f"[{tag}] Starting (attempt {attempt}/{max_attempts}): {' '.join(cmd[-10:])}")
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with log_file.open("a", encoding="utf-8") as lf:
            lf.write(f"\n=== [{datetime.now().isoformat()}] {tag} attempt {attempt} ===\n")
            lf.flush()
            proc = subprocess.run(cmd, cwd=str(REPO_ROOT), stdout=lf, stderr=subprocess.STDOUT)
        if proc.returncode == 0:
            log(f"[{tag}] COMPLETED cleanly (exit=0).")
            return True
        log(f"[{tag}] Exited with code={proc.returncode} on attempt {attempt}. Sleeping 30s before retry...")
        time.sleep(30)
    log(f"[{tag}] FAILED after {max_attempts} attempts. Check {log_file}")
    return False


def _select_frozen_promoted_bank(out_root: Path) -> Optional[Dict[str, Any]]:
    archive_path = out_root / "banks/pareto_archive.json"
    if not archive_path.exists():
        return None
    try:
        arch = json.loads(archive_path.read_text(encoding="utf-8"))
        nodes = arch.get("nodes", [])
        promoted = [
            n for n in nodes
            if bool(n.get("promoted")) and int(n.get("bank_version", 0)) > 0 and n.get("bank_path")
        ]
        if not promoted:
            return None
        best = max(
            promoted,
            key=lambda n: (
                float(n.get("composite_process_score", 0.0)),
                float(n.get("hard_safety_compliance", 0.0)),
                int(n.get("bank_version", 0)),
            ),
        )
        return best
    except Exception as exc:
        log(f"[WARN] Failed reading {archive_path}: {exc}")
        return None


def _eval_dual_test(
    tag: str,
    solver_model: str,
    out_root: Path,
    bank_path: str = "",
    max_workers: int = 3,
) -> Dict[str, bool]:
    res: Dict[str, bool] = {}
    for split in ("TEST_HELD_OUT", "TEST_TEMPORAL"):
        cmd = [
            PYTHON, RUNNER, "eval",
            "--config", CFG,
            "--solver-model", solver_model,
            "--extractor-model", solver_model,
            "--split", split,
            "--out-root", str(out_root),
            "--max-workers", str(max_workers),
        ]
        if bank_path:
            cmd.extend(["--bank-path", bank_path])
        lf = RUNS_DIR / f"overnight_{tag}_{split}.log"
        res[split] = _run_with_retry(cmd, f"{tag}:{split}", lf, max_attempts=3)
    return res


def _run_harvest_summary() -> None:
    """Scan all completed VAL_GATE / TEST_HELD_OUT / TEST_TEMPORAL deployable runs and summarize."""
    summary: Dict[str, Any] = {"generated_at": datetime.now().isoformat(), "metrics_files": {}, "offensive_runs": {}}
    candidates = [
        ("DS_v0_VAL", RUNS_DIR / "evolution_v2_n500_static_si_ds/val_deployable_v0"),
        ("DS_SI_v1_VAL", RUNS_DIR / "evolution_v2_n500_static_si_ds/val_deployable_v1_candidate"),
        ("DS_SI_v2_VAL", RUNS_DIR / "evolution_v2_n500_static_si_ds/val_deployable_v2_candidate"),
        ("DS_SI_v3_VAL", RUNS_DIR / "evolution_v2_n500_static_si_ds/val_deployable_v3_candidate"),
        ("DS_RSI_v1_VAL", RUNS_DIR / "evolution_v2_n500_governed_rsi_ds/val_deployable_v1_candidate"),
        ("DS_RSI_v2_VAL", RUNS_DIR / "evolution_v2_n500_governed_rsi_ds/val_deployable_v2_candidate"),
        ("DS_RSI_v3_VAL", RUNS_DIR / "evolution_v2_n500_governed_rsi_ds/val_deployable_v3_candidate"),
        ("MM4_v0_VAL", RUNS_DIR / "evolution_v2_n500_static_si_mm4/val_deployable_v0"),
        ("MM4_SI_v1_VAL", RUNS_DIR / "evolution_v2_n500_static_si_mm4/val_deployable_v1_candidate"),
        ("MM4_SI_v2_VAL", RUNS_DIR / "evolution_v2_n500_static_si_mm4/val_deployable_v2_candidate"),
        ("DS_v0_TEST_HELD_OUT", RUNS_DIR / "evolution_v2_n500_test_baselines/ds_v0/eval_TEST_HELD_OUT_deployable_v0"),
        ("DS_v0_TEST_TEMPORAL", RUNS_DIR / "evolution_v2_n500_test_baselines/ds_v0/eval_TEST_TEMPORAL_deployable_v0"),
        ("MM4_v0_TEST_HELD_OUT", RUNS_DIR / "evolution_v2_n500_test_baselines/mm4_v0/eval_TEST_HELD_OUT_deployable_v0"),
        ("MM4_v0_TEST_TEMPORAL", RUNS_DIR / "evolution_v2_n500_test_baselines/mm4_v0/eval_TEST_TEMPORAL_deployable_v0"),
    ]
    # Also dynamically include any frozen-winner eval_TEST_* directories
    for track_lbl, track_dir in [
        ("DS_SI", RUNS_DIR / "evolution_v2_n500_static_si_ds"),
        ("DS_RSI", RUNS_DIR / "evolution_v2_n500_governed_rsi_ds"),
        ("MM4_SI", RUNS_DIR / "evolution_v2_n500_static_si_mm4"),
    ]:
        if track_dir.exists():
            for sub in sorted(track_dir.glob("eval_TEST_*_deployable_v*")):
                if sub.is_dir():
                    candidates.append((f"{track_lbl}_{sub.name}", sub))

    run_args: List[str] = []
    for lbl, p in candidates:
        if not p.is_dir():
            continue
        mfile = p / "metrics.json"
        if mfile.exists():
            try:
                summary["metrics_files"][lbl] = json.loads(mfile.read_text(encoding="utf-8"))
            except Exception:
                pass
        if any(p.glob("*/CP*.json")):
            run_args.extend(["--run", f"{lbl}={p}"])

    if run_args:
        out_off = RUNS_DIR / "overnight_offensive_metrics_all.json"
        cmd = [PYTHON, OFFENSIVE, "--manifest", MANIFEST, *run_args, "--out-json", str(out_off)]
        proc = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True)
        if proc.returncode == 0 and out_off.exists():
            summary["offensive_metrics_path"] = str(out_off)
            log(f"[HARVEST] Updated offensive metrics across {len(run_args)//2} runs -> {out_off}")
        else:
            log(f"[HARVEST] offensive_metrics.py warning: rc={proc.returncode} err={proc.stderr[:200]}")

    out_sum = RUNS_DIR / "overnight_harvest_summary.json"
    out_sum.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"[HARVEST] Summary written -> {out_sum}")


def _watch_and_eval_track(
    track_name: str,
    solver_model: str,
    out_root: Path,
    evo_log: Path,
    initial_complete_count: int,
    allow_auto_round2_if_rejected: bool = False,
) -> None:
    log(f"[WATCH:{track_name}] Monitoring {evo_log.name} (baseline complete markers={initial_complete_count})")
    while True:
        cur = _count_complete_markers(evo_log)
        if cur > initial_complete_count:
            log(f"[WATCH:{track_name}] Detected evolution completion ({cur} > {initial_complete_count})!")
            break
        time.sleep(60)

    best = _select_frozen_promoted_bank(out_root)
    if best is None and allow_auto_round2_if_rejected:
        fb1 = out_root / "banks/val_feedback_v1.json"
        if fb1.exists():
            log(f"[WATCH:{track_name}] Round 1 had no promoted bank; auto-launching Round 2 with {fb1.name}!")
            cmd_r2 = [
                PYTHON, RUNNER, "evolve",
                "--config", CFG,
                "--solver-model", solver_model,
                "--extractor-model", solver_model,
                "--reflector-model", solver_model,
                "--rsi-mode", "static_si",
                "--max-rounds", "1",
                "--out-root", str(out_root),
                "--prior-feedback", str(fb1),
            ]
            _run_with_retry(cmd_r2, f"{track_name}_auto_r2", evo_log, max_attempts=2)
            best = _select_frozen_promoted_bank(out_root)

    _run_harvest_summary()

    if best is None:
        log(f"[WATCH:{track_name}] No VAL_GATE-promoted bank (v>0) found in pareto_archive.json; skipping locked TEST eval to preserve scientific hygiene.")
        return

    bver = best["bank_version"]
    bpath = str(best["bank_path"])
    log(f"[WATCH:{track_name}] Frozen winner selected: v{bver} (composite={best.get('composite_process_score')}) -> {bpath}")
    _eval_dual_test(
        tag=f"{track_name}_v{bver}",
        solver_model=solver_model,
        out_root=out_root,
        bank_path=bpath,
        max_workers=3,
    )
    _run_harvest_summary()


def main() -> None:
    log("=== OVERNIGHT AUTONOMOUS ORCHESTRATOR STARTED ===")

    tracks: List[Tuple[str, str, Path, Path, int, bool]] = [
        (
            "DS_Static_SI",
            "deepseek-flash",
            RUNS_DIR / "evolution_v2_n500_static_si_ds",
            RUNS_DIR / "evolution_v2_n500_static_si_ds_samebackbone.log",
            _count_complete_markers(RUNS_DIR / "evolution_v2_n500_static_si_ds_samebackbone.log"),
            False,
        ),
        (
            "DS_Governed_RSI",
            "deepseek-flash",
            RUNS_DIR / "evolution_v2_n500_governed_rsi_ds",
            RUNS_DIR / "evolution_v2_n500_governed_rsi_ds_samebackbone.log",
            _count_complete_markers(RUNS_DIR / "evolution_v2_n500_governed_rsi_ds_samebackbone.log"),
            False,
        ),
        (
            "MM4_Static_SI",
            "MiniMax-M4",
            RUNS_DIR / "evolution_v2_n500_static_si_mm4",
            RUNS_DIR / "evolution_v2_n500_static_si_mm4_samebackbone.log",
            _count_complete_markers(RUNS_DIR / "evolution_v2_n500_static_si_mm4_samebackbone.log"),
            True,
        ),
    ]

    threads: List[threading.Thread] = []

    # 1. Immediate dual-test baselines for DS v0 and MM4 v0 (gentle concurrency=2 while evo runs)
    t_ds_v0 = threading.Thread(
        target=_eval_dual_test,
        kwargs={
            "tag": "DS_v0_baseline",
            "solver_model": "deepseek-flash",
            "out_root": RUNS_DIR / "evolution_v2_n500_test_baselines/ds_v0",
            "bank_path": "",
            "max_workers": 2,
        },
        name="DS_v0_dual_test",
    )
    t_mm4_v0 = threading.Thread(
        target=_eval_dual_test,
        kwargs={
            "tag": "MM4_v0_baseline",
            "solver_model": "MiniMax-M4",
            "out_root": RUNS_DIR / "evolution_v2_n500_test_baselines/mm4_v0",
            "bank_path": "",
            "max_workers": 2,
        },
        name="MM4_v0_dual_test",
    )
    threads.extend([t_ds_v0, t_mm4_v0])

    # 2. Watchers for the 3 in-flight evolution tracks -> auto frozen-winner dual-test eval
    for name, model, out_root, evo_log, init_cnt, allow_r2 in tracks:
        t = threading.Thread(
            target=_watch_and_eval_track,
            args=(name, model, out_root, evo_log, init_cnt, allow_r2),
            name=f"Watch_{name}",
        )
        threads.append(t)

    for t in threads:
        t.start()

    for t in threads:
        t.join()

    _run_harvest_summary()
    log("=== OVERNIGHT AUTONOMOUS ORCHESTRATOR ALL DONE ===")


if __name__ == "__main__":
    main()
