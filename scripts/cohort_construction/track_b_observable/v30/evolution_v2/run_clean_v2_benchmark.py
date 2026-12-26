#!/usr/bin/env python3
"""Clean v2.1 same-backbone SI vs. Governed RSI benchmark orchestrator (N=500).

Guarantees:
  1. Uses the latest audited codebase (P0-1 extractor enum alignment, Static SI
     1st-order zombie/harmful diagnostic parity, P2-1 b_reg/c_imp prompt definitions).
  2. Strict same-backbone evolution (`solver`, `challenger`, `reflector`,
     `meta-optimizer` all use the same backbone model) paired with a single
     frozen independent Step-1A Extractor & RWB Judge (`kimi-k3.1-pro` by default,
     overrideable via `CLEAN_V2_EXTRACTOR_MODEL` / `CLEAN_V2_JUDGE_MODEL`).
  3. Builds ONE clean v0 baseline (DEV_GYM + VAL_DEPLOYABLE) per backbone and
     symlinks it into both `static_si` and `governed_rsi` directories so both arms
     start from bit-identical v0 trajectories with zero redundant compute.
  4. Runs 3 rounds of Static SI vs. Governed RSI per backbone (DeepSeek-Flash & MiniMax-M4)
     into isolated `evolution_v2_clean_<run_tag>_*` directories so rulers never mix.
  5. Never touches locked TEST_HELD_OUT / TEST_TEMPORAL automatically; runs aligned
     `offensive_metrics.py --llm-judge-rwb` upon completion.
"""

from __future__ import annotations

import concurrent.futures
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[5]
PYTHON = str(REPO_ROOT / ".venv/bin/python")
RUNNER = "scripts/cohort_construction/track_b_observable/v30/evolution_v2/runner.py"
METRICS = "scripts/cohort_construction/track_b_observable/v30/evolution_v2/offensive_metrics.py"
MANIFEST = "private/v30_runs/phase15_expanded_n500/phase15_n500_manifest.json"
RUNS_DIR = REPO_ROOT / "private/v30_runs"

EXTRACTOR_MODEL = os.environ.get("CLEAN_V2_EXTRACTOR_MODEL", "kimi-k3.1-pro")
JUDGE_MODEL = os.environ.get("CLEAN_V2_JUDGE_MODEL", "kimi-k3.1-pro")
SOLVER_TEMPERATURE = os.environ.get("CLEAN_V2_SOLVER_TEMPERATURE", "0.6")
VAL_TEMPERATURE = os.environ.get("CLEAN_V2_VAL_TEMPERATURE", SOLVER_TEMPERATURE)
REUSE_DEV_V0_TAG = os.environ.get("CLEAN_V2_REUSE_DEV_V0_TAG", "").strip()


def _derive_run_tag(model_name: str) -> str:
    low = model_name.lower()
    if "kimi" in low:
        return "kimiext"
    if "gpt" in low:
        return "gptext"
    return re.sub(r"[^a-z0-9]+", "", low)[:12] + "ext"


RUN_TAG = os.environ.get("CLEAN_V2_RUN_TAG", _derive_run_tag(EXTRACTOR_MODEL))
ORCH_LOG = RUNS_DIR / f"clean_v2_{RUN_TAG}_benchmark_orchestrator.log"


def log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    with open(ORCH_LOG, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def run_cmd(label: str, cmd: list[str], log_path: Path, retries: int = 2) -> int:
    for attempt in range(1, retries + 1):
        log(f"[{label}] Starting (attempt {attempt}/{retries}): {' '.join(cmd[2:])}")
        with open(log_path, "a", encoding="utf-8") as lf:
            lf.write(f"\n=== [{datetime.now().isoformat()}] {label} attempt {attempt} ===\n")
            lf.flush()
            proc = subprocess.run(cmd, cwd=str(REPO_ROOT), stdout=lf, stderr=subprocess.STDOUT)
        if proc.returncode == 0:
            log(f"[{label}] COMPLETED cleanly (exit=0).")
            return 0
        log(f"[{label}] FAILED (exit={proc.returncode}); retrying in 15s..." if attempt < retries else f"[{label}] FAILED permanently (exit={proc.returncode}).")
        if attempt < retries:
            time.sleep(15)
    return 1


def ensure_symlink(target: Path, link_path: Path) -> None:
    link_path.parent.mkdir(parents=True, exist_ok=True)
    if link_path.is_symlink() or link_path.exists():
        return
    os.symlink(target.resolve(), link_path)


CFG = str(REPO_ROOT / "private/v30_runs/phase15_expanded_n500/arms_config_n500_same_backbone.json")


def run_backbone_pipeline(tag: str, model: str, v0_workers: int = 4, evo_workers: int = 4) -> None:
    shared_v0_root = RUNS_DIR / f"evolution_v2_clean_{RUN_TAG}_shared_v0_{tag}"
    si_root = RUNS_DIR / f"evolution_v2_clean_{RUN_TAG}_static_si_{tag}"
    rsi_root = RUNS_DIR / f"evolution_v2_clean_{RUN_TAG}_governed_rsi_{tag}"

    dev_src = shared_v0_root / "eval_DEV_EVOLUTION_gym_v0"
    val_src = shared_v0_root / "eval_VAL_GATE_deployable_v0"

    # Optional: reuse identical v0 DEV_EVOLUTION gym trajectory from a prior clean tag
    reused_dev = False
    if REUSE_DEV_V0_TAG:
        prior_dev = RUNS_DIR / f"evolution_v2_clean_{REUSE_DEV_V0_TAG}_shared_v0_{tag}" / "eval_DEV_EVOLUTION_gym_v0"
        if (prior_dev / "metrics.json").exists():
            ensure_symlink(prior_dev, dev_src)
            reused_dev = True
            log(f"[{tag.upper()}] Reusing identical shared v0 DEV_GYM from {prior_dev} (zero drift, saves ~1,000 calls).")

    # Step 1: Build clean shared v0 (DEV_GYM + VAL_DEPLOYABLE at unified temperature)
    dev_cmd = [
        PYTHON, RUNNER, "eval",
        "--config", CFG,
        "--solver-model", model,
        "--extractor-model", EXTRACTOR_MODEL,
        "--split", "DEV_EVOLUTION",
        "--profile", "gym",
        "--solver-temperature", SOLVER_TEMPERATURE,
        "--out-root", str(shared_v0_root),
        "--max-workers", str(v0_workers),
    ]
    val_cmd = [
        PYTHON, RUNNER, "eval",
        "--config", CFG,
        "--solver-model", model,
        "--extractor-model", EXTRACTOR_MODEL,
        "--split", "VAL_GATE",
        "--profile", "deployable",
        "--solver-temperature", VAL_TEMPERATURE,
        "--out-root", str(shared_v0_root),
        "--max-workers", str(v0_workers),
    ]
    if reused_dev:
        rc_dev = 0
        rc_val = run_cmd(f"{tag.upper()}_shared_v0_VAL", val_cmd, RUNS_DIR / f"clean_v2_{RUN_TAG}_{tag}_shared_v0_val.log")
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            f_dev = ex.submit(run_cmd, f"{tag.upper()}_shared_v0_DEV", dev_cmd, RUNS_DIR / f"clean_v2_{RUN_TAG}_{tag}_shared_v0_dev.log")
            f_val = ex.submit(run_cmd, f"{tag.upper()}_shared_v0_VAL", val_cmd, RUNS_DIR / f"clean_v2_{RUN_TAG}_{tag}_shared_v0_val.log")
            rc_dev, rc_val = f_dev.result(), f_val.result()

    if rc_dev != 0 or rc_val != 0:
        log(f"[{tag.upper()}] Shared v0 failed (dev={rc_dev}, val={rc_val}); aborting {tag} evolution.")
        return

    # Symlink bit-identical v0 into both Static SI and Governed RSI roots
    for arm_root in (si_root, rsi_root):
        ensure_symlink(dev_src, arm_root / "dev_gym_v0")
        ensure_symlink(val_src, arm_root / "val_deployable_v0")
    log(f"[{tag.upper()}] Symlinked shared v0 into {si_root.name} and {rsi_root.name}.")

    # Step 2: Run Static SI vs Governed RSI (3 rounds each, same-backbone evolution + unified extractor)
    si_cmd = [
        PYTHON, RUNNER, "evolve",
        "--config", CFG,
        "--solver-model", model,
        "--extractor-model", EXTRACTOR_MODEL,
        "--reflector-model", model,
        "--rsi-mode", "static_si",
        "--max-rounds", "3",
        "--solver-temperature", SOLVER_TEMPERATURE,
        "--val-temperature", VAL_TEMPERATURE,
        "--out-root", str(si_root),
        "--max-workers", str(evo_workers),
    ]
    rsi_cmd = [
        PYTHON, RUNNER, "evolve",
        "--config", CFG,
        "--solver-model", model,
        "--extractor-model", EXTRACTOR_MODEL,
        "--reflector-model", model,
        "--meta-optimizer-model", model,
        "--rsi-mode", "governed_rsi",
        "--max-rounds", "3",
        "--solver-temperature", SOLVER_TEMPERATURE,
        "--val-temperature", VAL_TEMPERATURE,
        "--out-root", str(rsi_root),
        "--max-workers", str(evo_workers),
    ]
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        f_si = ex.submit(run_cmd, f"{tag.upper()}_Static_SI", si_cmd, RUNS_DIR / f"clean_v2_{RUN_TAG}_{tag}_static_si.log")
        f_rsi = ex.submit(run_cmd, f"{tag.upper()}_Governed_RSI", rsi_cmd, RUNS_DIR / f"clean_v2_{RUN_TAG}_{tag}_governed_rsi.log")
        f_si.result()
        f_rsi.result()


def run_gpt_rsi_pipeline(v0_workers: int = 2, evo_workers: int = 3) -> None:
    """All-GPT (GPT-6.2-sol) Governed RSI only (v0 + 3 rounds), isolated output root."""
    tag = "gpt62"
    model = "GPT-6.2-sol"
    shared_v0_root = RUNS_DIR / f"evolution_v2_clean_{RUN_TAG}_shared_v0_{tag}"
    rsi_root = RUNS_DIR / f"evolution_v2_clean_{RUN_TAG}_governed_rsi_{tag}"

    dev_cmd = [
        PYTHON, RUNNER, "eval",
        "--config", CFG,
        "--solver-model", model,
        "--extractor-model", EXTRACTOR_MODEL,
        "--split", "DEV_EVOLUTION",
        "--profile", "gym",
        "--out-root", str(shared_v0_root),
        "--max-workers", str(v0_workers),
    ]
    val_cmd = [
        PYTHON, RUNNER, "eval",
        "--config", CFG,
        "--solver-model", model,
        "--extractor-model", EXTRACTOR_MODEL,
        "--split", "VAL_GATE",
        "--profile", "deployable",
        "--out-root", str(shared_v0_root),
        "--max-workers", str(v0_workers),
    ]
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        f_dev = ex.submit(run_cmd, "GPT62_shared_v0_DEV", dev_cmd, RUNS_DIR / f"clean_v2_{RUN_TAG}_gpt62_shared_v0_dev.log")
        f_val = ex.submit(run_cmd, "GPT62_shared_v0_VAL", val_cmd, RUNS_DIR / f"clean_v2_{RUN_TAG}_gpt62_shared_v0_val.log")
        rc_dev, rc_val = f_dev.result(), f_val.result()

    if rc_dev != 0 or rc_val != 0:
        log(f"[GPT62] Shared v0 failed (dev={rc_dev}, val={rc_val}); aborting gpt62 evolution.")
        return

    ensure_symlink(shared_v0_root / "eval_DEV_EVOLUTION_gym_v0", rsi_root / "dev_gym_v0")
    ensure_symlink(shared_v0_root / "eval_VAL_GATE_deployable_v0", rsi_root / "val_deployable_v0")
    log(f"[GPT62] Symlinked shared v0 into {rsi_root.name}.")

    rsi_cmd = [
        PYTHON, RUNNER, "evolve",
        "--config", CFG,
        "--solver-model", model,
        "--extractor-model", EXTRACTOR_MODEL,
        "--reflector-model", model,
        "--meta-optimizer-model", model,
        "--rsi-mode", "governed_rsi",
        "--max-rounds", "3",
        "--out-root", str(rsi_root),
        "--max-workers", str(evo_workers),
    ]
    run_cmd("GPT62_Governed_RSI", rsi_cmd, RUNS_DIR / f"clean_v2_{RUN_TAG}_gpt62_governed_rsi.log")


def run_multi_obj_si_pipeline(tag: str, model: str, evo_workers: int = 3) -> None:
    """Arm 2 ablation: Multi-Objective SI (fixed M0 + ParetoArchive), waiting for and reusing shared v0."""
    shared_v0_root = RUNS_DIR / f"evolution_v2_clean_{RUN_TAG}_shared_v0_{tag}"
    mosi_root = RUNS_DIR / f"evolution_v2_clean_{RUN_TAG}_multi_obj_si_{tag}"
    dev_src = shared_v0_root / "eval_DEV_EVOLUTION_gym_v0"
    val_src = shared_v0_root / "eval_VAL_GATE_deployable_v0"
    dev_done = dev_src / "metrics.json"
    val_done = val_src / "metrics.json"

    if not (dev_done.exists() and val_done.exists()):
        log(f"[{tag.upper()}_MultiObj_SI] Waiting for shared v0 ({shared_v0_root.name}) to finish...")
        while not (dev_done.exists() and val_done.exists()):
            time.sleep(30)
        log(f"[{tag.upper()}_MultiObj_SI] Detected completed shared v0; proceeding.")

    ensure_symlink(dev_src, mosi_root / "dev_gym_v0")
    ensure_symlink(val_src, mosi_root / "val_deployable_v0")
    log(f"[{tag.upper()}_MultiObj_SI] Symlinked shared v0 into {mosi_root.name}.")

    mosi_cmd = [
        PYTHON, RUNNER, "evolve",
        "--config", CFG,
        "--solver-model", model,
        "--extractor-model", EXTRACTOR_MODEL,
        "--reflector-model", model,
        "--rsi-mode", "multi_obj_si",
        "--max-rounds", "3",
        "--out-root", str(mosi_root),
        "--max-workers", str(evo_workers),
    ]
    run_cmd(f"{tag.upper()}_MultiObj_SI", mosi_cmd, RUNS_DIR / f"clean_v2_{RUN_TAG}_{tag}_multi_obj_si.log")


def harvest_clean_metrics() -> None:
    cmd = [
        PYTHON, METRICS,
        "--manifest", MANIFEST,
        "--llm-judge-rwb",
        "--judge-config", CFG,
        "--judge-model", JUDGE_MODEL,
        "--judge-cache", str(RUNS_DIR / f"rwb_llm_judge_cache_{RUN_TAG}.json"),
        "--judge-workers", "6",
    ]
    candidates = [
        ("CLEAN_DS_v0", f"evolution_v2_clean_{RUN_TAG}_shared_v0_ds/eval_VAL_GATE_deployable_v0"),
        ("CLEAN_DS_SI_v1", f"evolution_v2_clean_{RUN_TAG}_static_si_ds/val_deployable_v1_candidate"),
        ("CLEAN_DS_SI_v2", f"evolution_v2_clean_{RUN_TAG}_static_si_ds/val_deployable_v2_candidate"),
        ("CLEAN_DS_SI_v3", f"evolution_v2_clean_{RUN_TAG}_static_si_ds/val_deployable_v3_candidate"),
        ("CLEAN_DS_MOSI_v1", f"evolution_v2_clean_{RUN_TAG}_multi_obj_si_ds/val_deployable_v1_candidate"),
        ("CLEAN_DS_MOSI_v2", f"evolution_v2_clean_{RUN_TAG}_multi_obj_si_ds/val_deployable_v2_candidate"),
        ("CLEAN_DS_MOSI_v3", f"evolution_v2_clean_{RUN_TAG}_multi_obj_si_ds/val_deployable_v3_candidate"),
        ("CLEAN_DS_RSI_v1", f"evolution_v2_clean_{RUN_TAG}_governed_rsi_ds/val_deployable_v1_candidate"),
        ("CLEAN_DS_RSI_v2", f"evolution_v2_clean_{RUN_TAG}_governed_rsi_ds/val_deployable_v2_candidate"),
        ("CLEAN_DS_RSI_v3", f"evolution_v2_clean_{RUN_TAG}_governed_rsi_ds/val_deployable_v3_candidate"),
        ("CLEAN_MM4_v0", f"evolution_v2_clean_{RUN_TAG}_shared_v0_mm4/eval_VAL_GATE_deployable_v0"),
        ("CLEAN_MM4_SI_v1", f"evolution_v2_clean_{RUN_TAG}_static_si_mm4/val_deployable_v1_candidate"),
        ("CLEAN_MM4_SI_v2", f"evolution_v2_clean_{RUN_TAG}_static_si_mm4/val_deployable_v2_candidate"),
        ("CLEAN_MM4_SI_v3", f"evolution_v2_clean_{RUN_TAG}_static_si_mm4/val_deployable_v3_candidate"),
        ("CLEAN_MM4_MOSI_v1", f"evolution_v2_clean_{RUN_TAG}_multi_obj_si_mm4/val_deployable_v1_candidate"),
        ("CLEAN_MM4_MOSI_v2", f"evolution_v2_clean_{RUN_TAG}_multi_obj_si_mm4/val_deployable_v2_candidate"),
        ("CLEAN_MM4_MOSI_v3", f"evolution_v2_clean_{RUN_TAG}_multi_obj_si_mm4/val_deployable_v3_candidate"),
        ("CLEAN_MM4_RSI_v1", f"evolution_v2_clean_{RUN_TAG}_governed_rsi_mm4/val_deployable_v1_candidate"),
        ("CLEAN_MM4_RSI_v2", f"evolution_v2_clean_{RUN_TAG}_governed_rsi_mm4/val_deployable_v2_candidate"),
        ("CLEAN_MM4_RSI_v3", f"evolution_v2_clean_{RUN_TAG}_governed_rsi_mm4/val_deployable_v3_candidate"),
        ("CLEAN_GPT62_v0", f"evolution_v2_clean_{RUN_TAG}_shared_v0_gpt62/eval_VAL_GATE_deployable_v0"),
        ("CLEAN_GPT62_RSI_v1", f"evolution_v2_clean_{RUN_TAG}_governed_rsi_gpt62/val_deployable_v1_candidate"),
        ("CLEAN_GPT62_RSI_v2", f"evolution_v2_clean_{RUN_TAG}_governed_rsi_gpt62/val_deployable_v2_candidate"),
        ("CLEAN_GPT62_RSI_v3", f"evolution_v2_clean_{RUN_TAG}_governed_rsi_gpt62/val_deployable_v3_candidate"),
    ]
    added = 0
    for name, rel in candidates:
        p = RUNS_DIR / rel
        if p.exists() and any(p.glob("**/*.json")):
            cmd.extend(["--run", f"{name}={p}"])
            added += 1
    if added == 0:
        log("[HARVEST] No completed clean runs found.")
        return
    out_json = RUNS_DIR / f"clean_v2_{RUN_TAG}_offensive_metrics_summary.json"
    cmd.extend(["--out-json", str(out_json)])
    run_cmd("HARVEST_CLEAN_V2_METRICS", cmd, RUNS_DIR / f"clean_v2_{RUN_TAG}_harvest.log", retries=1)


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


def main() -> None:
    _load_env_file(REPO_ROOT / ".env.local")
    only = sys.argv[1] if len(sys.argv) > 1 else "all"
    log(f"=== CLEAN V2.1 BENCHMARK ORCHESTRATOR STARTED (target={only}, tag={RUN_TAG}, extractor={EXTRACTOR_MODEL}, judge={JUDGE_MODEL}) ===")
    if only == "mm4":
        run_backbone_pipeline("mm4", "MiniMax-M4", 4, 4)
    elif only == "ds":
        run_backbone_pipeline("ds", "deepseek-flash", 4, 4)
    elif only == "gpt_rsi":
        run_gpt_rsi_pipeline(2, 3)
    elif only == "multi_obj_si_ds":
        run_multi_obj_si_pipeline("ds", "deepseek-flash", 4)
    elif only == "multi_obj_si":
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            f_ds = ex.submit(run_multi_obj_si_pipeline, "ds", "deepseek-flash", 3)
            f_mm4 = ex.submit(run_multi_obj_si_pipeline, "mm4", "MiniMax-M4", 3)
            f_ds.result()
            f_mm4.result()
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            f_ds = ex.submit(run_backbone_pipeline, "ds", "deepseek-flash", 4, 4)
            f_mm4 = ex.submit(run_backbone_pipeline, "mm4", "MiniMax-M4", 4, 4)
            f_ds.result()
            f_mm4.result()
    harvest_clean_metrics()
    log(f"=== CLEAN V2.1 BENCHMARK ORCHESTRATOR FINISHED (target={only}, tag={RUN_TAG}) ===")


if __name__ == "__main__":
    main()
