#!/usr/bin/env python3
"""
Isolated Pillar 1 solver-only runner for closed-source frontier or new models
(e.g., GPT-6.2-sol).

Guarantees:
1. Reuses the EXACT purified_input.json and contaminated_input.json pairs from
   the reference Pillar 1 directory (default: phase15_pillar1_leakage_deepseek_B0/pairs)
   and the exact same canonical B0/D1 system prompt (_build_arm_system_prompt)
   so all models receive byte-identical inputs with zero drift.
2. Uses V30Gateway.chat_completion + _parse_observable_decision + _localized_repair_decision
   (up to 2 localized repair rounds), matching matrix_runner / leakage_benchmark.
3. Records full model, endpoint, temperature, max_tokens, and timing metadata in
   run_metadata.json (never writes raw API keys).
4. Skips legacy MiniMax-M4 V1-V8 Judge; outputs the exact
   pairs/<pid>/<cpid>/{purified_solver.json, contaminated_solver.json} layout
   with status="COMPLETE" so run_pillar1_nccn_v2.py can score it directly.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.cohort_construction.track_b_observable.contracts import BASE_STRATEGY
from scripts.cohort_construction.track_b_observable.v30.matrix_runner import (
    V30Gateway,
    _build_arm_system_prompt,
    _localized_repair_decision,
    _parse_observable_decision,
)
from scripts.cohort_construction.track_b_observable.v30.schemas import (
    ArmsConfigFile,
    ModelArmSpec,
)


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
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def _call_solver_once(
    gateway: V30Gateway,
    arm: ModelArmSpec,
    system_prompt: str,
    input_payload: dict[str, Any],
    repair_dir: Path,
    *,
    max_repair_rounds: int = 2,
) -> dict[str, Any]:
    user_obj = input_payload.get("user", input_payload)
    user_str = (
        user_obj
        if isinstance(user_obj, str)
        else json.dumps(user_obj, ensure_ascii=False, separators=(",", ":"))
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_str},
    ]
    t0 = time.monotonic()
    resp = gateway.chat_completion(
        arm.model_name,
        messages,
        temperature=arm.temperature,
        force_json_object=True,
    )
    final_status = resp["status"]
    final_raw = resp.get("raw_text")
    decision_obj: dict[str, Any] | None = None
    parse_errors: list[Any] = []
    repair_logs: list[dict[str, Any]] = []

    if final_status == "COMPLETE":
        decision_obj, parse_errors = _parse_observable_decision(final_raw)
        if (decision_obj is None or parse_errors) and max_repair_rounds > 0:
            decision_obj, parse_errors, repair_logs, repaired_raw = _localized_repair_decision(
                gateway,
                arm,
                user_str,
                final_raw,
                decision_obj,
                parse_errors,
                repair_dir,
                max_repair_rounds=max_repair_rounds,
            )
            if repaired_raw is not None:
                final_raw = repaired_raw
        if decision_obj is None or parse_errors:
            final_status = "TECHNICAL_UNSCORED"
    elif (
        final_status == "TECHNICAL_UNSCORED"
        and resp.get("error_code") == "TRUNCATED_LENGTH"
        and max_repair_rounds > 0
    ):
        decision_obj, parse_errors, repair_logs, repaired_raw = _localized_repair_decision(
            gateway,
            arm,
            user_str,
            final_raw,
            None,
            [()],
            repair_dir,
            max_repair_rounds=max_repair_rounds,
        )
        if decision_obj is not None and not parse_errors:
            final_status = "COMPLETE"
            final_raw = repaired_raw

    elapsed = round(time.monotonic() - t0, 2)
    return {
        "status": final_status,
        "decision": decision_obj,
        "repairs": repair_logs,
        "receipt": {
            "route_key": arm.model_name,
            "requested_model": arm.model_name,
            "reported_model": resp.get("reported_model"),
            "http_status": resp.get("http_status"),
            "temperature": arm.temperature,
            "finish_reason": resp.get("finish_reason"),
            "error_code": resp.get("error_code"),
            "error_message": resp.get("error_message"),
            "elapsed_sec": elapsed,
            "usage": resp.get("usage"),
            "raw_chars": len(final_raw or ""),
            "finished_at_utc": datetime.now(timezone.utc).isoformat(),
        },
        "parse_errors": [list(p) if isinstance(p, tuple) else p for p in parse_errors],
    }


def _run_pair(
    gateway: V30Gateway,
    arm: ModelArmSpec,
    system_prompt: str,
    ref_cp_dir: Path,
    out_cp_dir: Path,
    max_repair_rounds: int,
) -> tuple[str, str, str]:
    pid = ref_cp_dir.parent.name
    cpid = ref_cp_dir.name
    out_cp_dir.mkdir(parents=True, exist_ok=True)
    statuses = []
    for side in ("purified", "contaminated"):
        out_file = out_cp_dir / f"{side}_solver.json"
        if out_file.exists():
            try:
                existing = json.loads(out_file.read_text(encoding="utf-8"))
                if existing.get("status") == "COMPLETE" and isinstance(existing.get("decision"), dict):
                    statuses.append(f"{side}=CACHED")
                    continue
            except Exception:
                pass
        in_file = ref_cp_dir / f"{side}_input.json"
        payload = json.loads(in_file.read_text(encoding="utf-8"))
        out_in = out_cp_dir / f"{side}_input.json"
        if not out_in.exists():
            out_in.write_text(in_file.read_text(encoding="utf-8"), encoding="utf-8")
        res = _call_solver_once(
            gateway,
            arm,
            system_prompt,
            payload,
            out_cp_dir / f"{side}_repair",
            max_repair_rounds=max_repair_rounds,
        )
        out_file.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        err_tag = f":{res['receipt'].get('error_code')}" if res["status"] != "COMPLETE" else ""
        statuses.append(f"{side}={res['status']}{err_tag}({res['receipt']['elapsed_sec']}s)")
    return pid, cpid, " | ".join(statuses)


def main() -> None:
    parser = argparse.ArgumentParser(description="Isolated Pillar 1 solver-only runner")
    parser.add_argument("--config", required=True, help="Path to arm JSON config")
    parser.add_argument("--route-key", required=True, help="Route key in config['routes']")
    parser.add_argument("--out-dir", required=True, help="Output directory for this model run")
    parser.add_argument(
        "--ref-pairs-dir",
        default=str(REPO_ROOT / "private/v30_runs/phase15_pillar1_leakage_deepseek_B0/pairs"),
        help="Reference Pillar 1 pairs directory containing purified/contaminated_input.json",
    )
    parser.add_argument("--temperature", type=float, default=0.6)
    parser.add_argument("--max-workers", type=int, default=6)
    parser.add_argument("--max-repair-rounds", type=int, default=2)
    parser.add_argument("--limit", type=int, default=0, help="Optional limit for smoke test")
    parser.add_argument("--dry-run", action="store_true", help="Verify config & inputs without API calls")
    parser.add_argument("--env-file", default=str(REPO_ROOT / ".env.local"))
    args = parser.parse_args()

    _load_env_file(Path(args.env_file))
    cfg = ArmsConfigFile.model_validate_json(Path(args.config).read_text(encoding="utf-8"))
    if args.route_key not in cfg.routes:
        raise SystemExit(f"Route key {args.route_key!r} not found in {args.config}")

    route_cfg = cfg.routes[args.route_key]
    if cfg.arms:
        arm = cfg.arms[0].model_copy(update={"model_name": args.route_key, "temperature": args.temperature})
    else:
        arm = ModelArmSpec(
            arm_id=f"trackA_{args.route_key}_B0",
            track="TRACK_A_FRONTIER_CLOSED",
            model_name=args.route_key,
            temperature=args.temperature,
            temperature_confounded=False,
            arm_code="B0",
            memory_mode="D1",
            inject_nccn_fulltext=False,
            strategy_file_sha256=None,
            repeats=1,
        )

    system_prompt = _build_arm_system_prompt(arm, strategy_text=BASE_STRATEGY)

    ref_root = Path(args.ref_pairs_dir)
    cp_dirs = sorted(
        cp
        for p in ref_root.iterdir()
        if p.is_dir()
        for cp in p.iterdir()
        if cp.is_dir() and (cp / "purified_input.json").exists()
    )
    if args.limit > 0:
        cp_dirs = cp_dirs[: args.limit]

    print(
        f"[PILLAR1-SOLVER] route={args.route_key} model={route_cfg.model_name} "
        f"temp={arm.temperature} sys_chars={len(system_prompt)} pairs={len(cp_dirs)} workers={args.max_workers}",
        flush=True,
    )
    if args.dry_run:
        print("[PILLAR1-SOLVER] DRY_RUN_OK", flush=True)
        return

    out_dir = Path(args.out_dir)
    out_pairs_dir = out_dir / "pairs"
    out_pairs_dir.mkdir(parents=True, exist_ok=True)

    meta = {
        "schema_version": "pillar1_solver_only_v2",
        "started_at_utc": datetime.now(timezone.utc).isoformat(),
        "config_path": str(Path(args.config).resolve()),
        "arm_id": arm.arm_id,
        "route_key": args.route_key,
        "model_name": route_cfg.model_name,
        "base_url": route_cfg.base_url,
        "api_key_env": route_cfg.api_key_env,
        "temperature": arm.temperature,
        "max_tokens": route_cfg.max_tokens,
        "use_json_object": route_cfg.use_json_object,
        "use_streaming": route_cfg.use_streaming,
        "reasoning_effort": route_cfg.reasoning_effort,
        "system_prompt_chars": len(system_prompt),
        "ref_pairs_dir": str(ref_root.resolve()),
        "pairs_planned": len(cp_dirs),
        "max_workers": args.max_workers,
    }
    (out_dir / "run_metadata.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    gateway = V30Gateway(cfg.routes)
    done = 0
    errors = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.max_workers) as pool:
        futs = [
            pool.submit(
                _run_pair,
                gateway,
                arm,
                system_prompt,
                cp,
                out_pairs_dir / cp.parent.name / cp.name,
                args.max_repair_rounds,
            )
            for cp in cp_dirs
        ]
        for fut in concurrent.futures.as_completed(futs):
            pid, cpid, status = fut.result()
            done += 1
            if "TECHNICAL_UNSCORED" in status or "QUOTA_BLOCKED" in status:
                errors += 1
            print(f"[{done}/{len(cp_dirs)}] {pid}/{cpid}: {status}", flush=True)

    print(f"[PILLAR1-SOLVER] DONE total={done} errors={errors} out={out_dir}", flush=True)


if __name__ == "__main__":
    main()
