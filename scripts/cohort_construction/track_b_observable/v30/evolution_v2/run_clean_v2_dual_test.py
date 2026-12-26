#!/usr/bin/env python3
"""Clean v2.1 Dual Locked-Test Evaluation Orchestrator (TEST_HELD_OUT + TEST_TEMPORAL).

Evaluates the frozen 6+1 lineup under the unified `kimi-k3.1-pro` ruler
(Step-1A Extractor + RWB LLM Judge), running DS and MM4 tracks in parallel:

  Pre-registered Primary 6 Systems (VAL_GATE promoted winners + shared v0):
    1. DS_v0         (shared baseline; also serves as 0/3-promoted DS Multi-Obj SI)
    2. DS_SI_v1      (Static SI promoted v1)
    3. DS_RSI_v1     (Governed RSI promoted v1)
    4. MM4_v0        (shared baseline)
    5. MM4_SI_v1     (Static SI promoted v1)
    6. MM4_RSI_v2    (Governed RSI promoted v2)

  Explicitly Labeled Post-Hoc Gate-Sensitivity Arm (+1):
    7. DS_RSI_v2_SENS (Governed RSI v2 candidate; VAL Joint F1=72.73%, rejected on
                       re-eval baseline drift + composite threshold)

Usage:
  .venv/bin/python scripts/cohort_construction/track_b_observable/v30/evolution_v2/run_clean_v2_dual_test.py [all|ds|mm4|harvest|--dry-run]
"""

from __future__ import annotations

import concurrent.futures
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import List

REPO_ROOT = Path(__file__).resolve().parents[5]
PYTHON = str(REPO_ROOT / ".venv/bin/python")
RUNNER = "scripts/cohort_construction/track_b_observable/v30/evolution_v2/runner.py"
METRICS = "scripts/cohort_construction/track_b_observable/v30/evolution_v2/offensive_metrics.py"
MANIFEST = "private/v30_runs/phase15_expanded_n500/phase15_n500_manifest.json"
CFG = str(REPO_ROOT / "private/v30_runs/phase15_expanded_n500/arms_config_n500_same_backbone.json")
RUNS_DIR = REPO_ROOT / "private/v30_runs"

EXTRACTOR_MODEL = os.environ.get("CLEAN_V2_EXTRACTOR_MODEL", "kimi-k3.1-pro")
JUDGE_MODEL = os.environ.get("CLEAN_V2_JUDGE_MODEL", "kimi-k3.1-pro")
RUN_TAG = os.environ.get("CLEAN_V2_RUN_TAG", "kimiext")

DUAL_TEST_ROOT = RUNS_DIR / f"evolution_v2_clean_{RUN_TAG}_dual_test"
ORCH_LOG = RUNS_DIR / f"clean_v2_{RUN_TAG}_dual_test_orchestrator.log"
SPLITS = ("TEST_HELD_OUT", "TEST_TEMPORAL")

_LOG_LOCK = threading.Lock()
_HARVEST_LOCK = threading.Lock()


@dataclass(frozen=True)
class EvalSpec:
    label: str
    lane: str  # "ds" or "mm4"
    solver_model: str
    bank_version: int
    bank_rel_path: str  # empty string for v0 baseline
    role: str  # "primary" or "sensitivity"

    @property
    def bank_abs_path(self) -> str:
        return str(RUNS_DIR / self.bank_rel_path) if self.bank_rel_path else ""

    @property
    def out_root(self) -> Path:
        return DUAL_TEST_ROOT / self.label.lower()

    def split_dir(self, split: str) -> Path:
        return self.out_root / f"eval_{split}_deployable_v{self.bank_version}"


SPECS: List[EvalSpec] = [
    # --- DS lane (4 systems: 3 primary + 1 post-hoc sensitivity) ---
    EvalSpec(
        label="DS_v0",
        lane="ds",
        solver_model="deepseek-flash",
        bank_version=0,
        bank_rel_path="",
        role="primary",
    ),
    EvalSpec(
        label="DS_SI_v1",
        lane="ds",
        solver_model="deepseek-flash",
        bank_version=1,
        bank_rel_path=f"evolution_v2_clean_{RUN_TAG}_static_si_ds/banks/skill_bank_v1_promoted.json",
        role="primary",
    ),
    EvalSpec(
        label="DS_RSI_v1",
        lane="ds",
        solver_model="deepseek-flash",
        bank_version=1,
        bank_rel_path=f"evolution_v2_clean_{RUN_TAG}_governed_rsi_ds/banks/skill_bank_v1_promoted.json",
        role="primary",
    ),
    EvalSpec(
        label="DS_RSI_v2_SENS",
        lane="ds",
        solver_model="deepseek-flash",
        bank_version=2,
        bank_rel_path=f"evolution_v2_clean_{RUN_TAG}_governed_rsi_ds/banks/skill_bank_v2_rejected.json",
        role="sensitivity",
    ),
    # --- MM4 lane (3 systems: 3 primary) ---
    EvalSpec(
        label="MM4_v0",
        lane="mm4",
        solver_model="MiniMax-M4",
        bank_version=0,
        bank_rel_path="",
        role="primary",
    ),
    EvalSpec(
        label="MM4_SI_v1",
        lane="mm4",
        solver_model="MiniMax-M4",
        bank_version=1,
        bank_rel_path=f"evolution_v2_clean_{RUN_TAG}_static_si_mm4/banks/skill_bank_v1_promoted.json",
        role="primary",
    ),
    EvalSpec(
        label="MM4_RSI_v2",
        lane="mm4",
        solver_model="MiniMax-M4",
        bank_version=2,
        bank_rel_path=f"evolution_v2_clean_{RUN_TAG}_governed_rsi_mm4/banks/skill_bank_v2_promoted.json",
        role="primary",
    ),
]


def log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    with _LOG_LOCK:
        print(line, flush=True)
        ORCH_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(ORCH_LOG, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def _load_env_file(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def run_cmd(label: str, cmd: List[str], log_path: Path, retries: int = 3) -> int:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(1, retries + 1):
        log(f"[{label}] Starting (attempt {attempt}/{retries}): {' '.join(cmd[2:])}")
        with open(log_path, "a", encoding="utf-8") as lf:
            lf.write(f"\n=== [{datetime.now().isoformat()}] {label} attempt {attempt} ===\n")
            lf.flush()
            proc = subprocess.run(cmd, cwd=str(REPO_ROOT), stdout=lf, stderr=subprocess.STDOUT)
        if proc.returncode == 0:
            log(f"[{label}] COMPLETED cleanly (exit=0).")
            return 0
        if attempt < retries:
            log(f"[{label}] FAILED (exit={proc.returncode}); retrying in 20s...")
            time.sleep(20)
        else:
            log(f"[{label}] FAILED permanently (exit={proc.returncode}). Check {log_path}")
    return 1


def harvest_dual_test_metrics() -> None:
    """Harvest aligned defensive + offensive + RWB metrics separately per locked test split."""
    with _HARVEST_LOCK:
        for split in SPLITS:
            cmd = [
                PYTHON, METRICS,
                "--manifest", MANIFEST,
                "--llm-judge-rwb",
                "--judge-config", CFG,
                "--judge-model", JUDGE_MODEL,
                "--judge-cache", str(RUNS_DIR / f"rwb_llm_judge_cache_{RUN_TAG}.json"),
                "--judge-workers", "6",
            ]
            added = 0
            for spec in SPECS:
                sdir = spec.split_dir(split)
                if (sdir / "metrics.json").exists() and any(sdir.glob("*/CP*.json")):
                    cmd.extend(["--run", f"{spec.label}_{split}={sdir}"])
                    added += 1
            if added == 0:
                log(f"[HARVEST:{split}] No completed runs yet; skipping.")
                continue
            out_json = RUNS_DIR / f"clean_v2_{RUN_TAG}_dual_test_{split.lower()}_summary.json"
            cmd.extend(["--out-json", str(out_json)])
            run_cmd(
                f"HARVEST_{split}",
                cmd,
                RUNS_DIR / f"clean_v2_{RUN_TAG}_dual_test_harvest.log",
                retries=2,
            )


def run_lane(lane: str, max_workers: int = 4) -> None:
    lane_specs = [s for s in SPECS if s.lane == lane]
    for spec in lane_specs:
        for split in SPLITS:
            sdir = spec.split_dir(split)
            if (sdir / "metrics.json").exists():
                log(f"[{spec.label}:{split}] Already completed ({sdir / 'metrics.json'}); skipping.")
                continue
            cmd = [
                PYTHON, RUNNER, "eval",
                "--config", CFG,
                "--solver-model", spec.solver_model,
                "--extractor-model", EXTRACTOR_MODEL,
                "--split", split,
                "--profile", "deployable",
                "--out-root", str(spec.out_root),
                "--max-workers", str(max_workers),
            ]
            if spec.bank_abs_path:
                cmd.extend(["--bank-path", spec.bank_abs_path])
            log_path = RUNS_DIR / f"clean_v2_{RUN_TAG}_dual_test_{spec.label.lower()}_{split.lower()}.log"
            rc = run_cmd(f"{spec.label}:{split}", cmd, log_path, retries=3)
            if rc == 0:
                harvest_dual_test_metrics()


def verify_preflight() -> bool:
    ok = True
    for spec in SPECS:
        if spec.bank_abs_path:
            exists = Path(spec.bank_abs_path).exists()
            status = "OK" if exists else "MISSING"
            if not exists:
                ok = False
        else:
            status = "v0_EMPTY"
        print(f"  [{spec.lane.upper()} | {spec.role:11s}] {spec.label:16s} | model={spec.solver_model:14s} | bank={status}")
        if spec.bank_abs_path:
            print(f"      -> {spec.bank_abs_path}")
    return ok


def main() -> None:
    _load_env_file(REPO_ROOT / ".env.local")
    target = sys.argv[1] if len(sys.argv) > 1 else "all"

    if target == "--dry-run":
        print(f"Dual-test preflight (tag={RUN_TAG}, extractor={EXTRACTOR_MODEL}, judge={JUDGE_MODEL}):")
        ok = verify_preflight()
        sys.exit(0 if ok else 1)

    if not verify_preflight():
        log("[ERROR] Preflight failed: one or more frozen skill bank files are missing.")
        sys.exit(1)

    ds_workers = int(os.environ.get("CLEAN_V2_DS_WORKERS", "12"))
    mm4_workers = int(os.environ.get("CLEAN_V2_MM4_WORKERS", "8"))

    log(
        f"=== CLEAN V2.1 DUAL LOCKED-TEST ORCHESTRATOR STARTED "
        f"(target={target}, tag={RUN_TAG}, extractor={EXTRACTOR_MODEL}, judge={JUDGE_MODEL}, "
        f"ds_workers={ds_workers}, mm4_workers={mm4_workers}) ==="
    )
    if target == "harvest":
        harvest_dual_test_metrics()
    elif target == "ds":
        run_lane("ds", max_workers=ds_workers)
    elif target == "mm4":
        run_lane("mm4", max_workers=mm4_workers)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            f_ds = ex.submit(run_lane, "ds", ds_workers)
            f_mm4 = ex.submit(run_lane, "mm4", mm4_workers)
            f_ds.result()
            f_mm4.result()
    harvest_dual_test_metrics()
    log(f"=== CLEAN V2.1 DUAL LOCKED-TEST ORCHESTRATOR FINISHED (target={target}, tag={RUN_TAG}) ===")


if __name__ == "__main__":
    main()
