#!/usr/bin/env python3
"""Build purified Tier-2 deterministic longitudinal Episodes (packet.json + base_requests) for the N=500 cohort.

- Preserves existing purified `base_requests` for the 210 retained B1+B2+B3 patients (when present).
- Builds 0-LLM deterministic clock-gated longitudinal packets (`deterministic_packet_builder.py`)
  from `/Volumes/CASIA-LUCA/PDAC/batches.zip` for all 290 newly added patients (and any retained
  patient missing a base_request directory), verifying `assert_no_outcome_leakage` on every packet.
- Generates `evolution_v2/runner.py`-compatible `base_requests/<patient_id>/<cp_id>/request.json`
  using the exact frozen `base_system_prompt` from the existing B1+B2+B3 cohort.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sys
import zipfile
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.cohort_construction.track_b_observable.v30.deterministic_packet_builder import (
    build_deterministic_packet,
)


def main() -> None:
    ap = argparse.ArgumentParser(description="Build N=500 purified longitudinal Episodes & base_requests (0 LLM).")
    ap.add_argument(
        "--manifest",
        default="private/v30_runs/phase15_expanded_n500/phase15_n500_manifest.json",
    )
    ap.add_argument(
        "--existing-base-requests",
        default="private/v30_runs/phase15_devval_expanded_b123/base_requests",
    )
    ap.add_argument(
        "--batches-zip",
        default="/Volumes/CASIA-LUCA/PDAC/batches.zip",
    )
    ap.add_argument(
        "--out-root",
        default="private/v30_runs/phase15_expanded_n500",
    )
    args = ap.parse_args()

    manifest_path = Path(args.manifest)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    records: List[Dict[str, Any]] = manifest["records"]

    existing_base_dir = Path(args.existing_base_requests)
    out_root = Path(args.out_root)
    packets_dir = out_root / "packets"
    base_req_dir = out_root / "base_requests"
    packets_dir.mkdir(parents=True, exist_ok=True)
    base_req_dir.mkdir(parents=True, exist_ok=True)

    # Load exact frozen base_system_prompt from existing B1+B2+B3 cohort
    ref_req_path = existing_base_dir / "P15-001" / "CP01" / "request.json"
    if not ref_req_path.is_file():
        raise FileNotFoundError(f"Reference request.json not found: {ref_req_path}")
    ref_req = json.loads(ref_req_path.read_text(encoding="utf-8"))
    frozen_sys_prompt = ref_req["messages"][0]["content"]
    print(f"Loaded frozen base_system_prompt ({len(frozen_sys_prompt)} chars) from {ref_req_path}", flush=True)

    # Index batches.zip patient_source_bundle.json paths by UID as fallback
    t0 = datetime.now(timezone.utc)
    reused_count = 0
    built_count = 0
    zero_cp_pids: List[str] = []
    single_cp_pids: List[str] = []
    split_cp_counts: Counter[str] = Counter()
    split_pt_counts: Counter[str] = Counter()
    per_patient_summary: List[Dict[str, Any]] = []

    with zipfile.ZipFile(args.batches_zip) as zf:
        uid_to_zip_bundle: Dict[str, str] = {}
        for name in zf.namelist():
            if name.endswith("/patient_source_bundle.json"):
                parts = name.split("/")
                if len(parts) >= 2:
                    uid_to_zip_bundle[parts[-2]] = name

        for rec in records:
            pid = rec["patient_id"]
            uid = rec["patient_uid"]
            split = rec["split"]
            target_pdir = base_req_dir / pid

            # 1. Reuse existing B1+B2+B3 base_requests when available
            existing_pdir = existing_base_dir / pid
            if rec.get("cohort_wave") == "EXISTING_B123" and existing_pdir.is_dir():
                existing_cps = sorted([d.name for d in existing_pdir.iterdir() if d.is_dir() and d.name.startswith("CP")])
                if existing_cps:
                    if not target_pdir.exists():
                        shutil.copytree(existing_pdir, target_pdir)
                    reused_count += 1
                    n_cps = len(existing_cps)
                    split_pt_counts[split] += 1
                    split_cp_counts[split] += n_cps
                    if n_cps == 1:
                        single_cp_pids.append(pid)
                    per_patient_summary.append({
                        "patient_id": pid,
                        "patient_uid": uid,
                        "split": split,
                        "source": "REUSED_EXISTING_B123",
                        "n_cps": n_cps,
                        "cp_ids": existing_cps,
                    })
                    continue

            # 2. Build fresh Tier-2 deterministic clock-gated packet from batches.zip (0 LLM)
            rel = str(rec.get("packet_relpath") or "").replace("\\", "/")
            zip_entry = rel if rel in zf.namelist() else uid_to_zip_bundle.get(uid)
            if not zip_entry:
                raise FileNotFoundError(f"Could not locate patient_source_bundle.json in batches.zip for {pid} ({uid})")

            bundle = json.loads(zf.read(zip_entry))
            sub_tag = "ENRICHED_NAT_CONVERSION" if rec.get("has_nat_flag") else "REPRESENTATIVE"
            pkt = build_deterministic_packet(
                bundle,
                patient_id=pid,
                index_year=rec.get("index_year"),
                subcohort_tags=[sub_tag],
            )

            # Save purified packet.json
            pkt_out = packets_dir / pid / "packet.json"
            pkt_out.parent.mkdir(parents=True, exist_ok=True)
            pkt_out.write_text(json.dumps(pkt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

            # Materialize base_requests/<pid>/<cp_id>/request.json
            cp_ids = pkt["cp_ids"]
            for turn in pkt["turns"]:
                cp_id = turn["cp"]
                user_text = json.dumps(turn["user"], ensure_ascii=False)
                messages = [
                    {"role": "system", "content": frozen_sys_prompt},
                    {"role": "user", "content": user_text},
                ]
                req_obj = {
                    "arm_id": "n500_base",
                    "arm_code": "B0",
                    "model_name": "base_template",
                    "temperature": 0.2,
                    "memory_mode": "D1",
                    "repeat": 1,
                    "messages": messages,
                    "request_sha256": sha256(json.dumps(messages, ensure_ascii=False).encode("utf-8")).hexdigest(),
                }
                cp_req_path = target_pdir / cp_id / "request.json"
                cp_req_path.parent.mkdir(parents=True, exist_ok=True)
                cp_req_path.write_text(json.dumps(req_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

            built_count += 1
            n_cps = len(cp_ids)
            split_pt_counts[split] += 1
            split_cp_counts[split] += n_cps
            if n_cps == 0:
                zero_cp_pids.append(pid)
            elif n_cps == 1:
                single_cp_pids.append(pid)
            per_patient_summary.append({
                "patient_id": pid,
                "patient_uid": uid,
                "split": split,
                "source": "BUILT_TIER2_DETERMINISTIC",
                "n_cps": n_cps,
                "cp_ids": cp_ids,
            })

    elapsed = (datetime.now(timezone.utc) - t0).total_seconds()
    total_cps = sum(split_cp_counts.values())
    summary = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "elapsed_seconds": round(elapsed, 2),
        "total_patients": len(per_patient_summary),
        "reused_existing_b123": reused_count,
        "built_new_tier2_deterministic": built_count,
        "total_checkpoints": total_cps,
        "mean_cps_per_patient": round(total_cps / len(per_patient_summary), 2) if per_patient_summary else 0.0,
        "zero_cp_patients": zero_cp_pids,
        "single_cp_patients_count": len(single_cp_pids),
        "by_split": {
            s: {
                "patients": split_pt_counts[s],
                "checkpoints": split_cp_counts[s],
                "mean_cps": round(split_cp_counts[s] / split_pt_counts[s], 2) if split_pt_counts[s] else 0.0,
            }
            for s in ("DEV_EVOLUTION", "VAL_GATE", "TEST_HELD_OUT", "TEST_TEMPORAL")
        },
        "patients": per_patient_summary,
    }
    summary_path = out_root / "n500_episodes_build_summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"=== N=500 EPISODES BUILT IN {elapsed:.1f}s (0 LLM) ===", flush=True)
    print(f"Total patients: {summary['total_patients']} (reused={reused_count}, built_new={built_count})", flush=True)
    print(f"Total CPs: {total_cps} (mean={summary['mean_cps_per_patient']} CPs/patient)", flush=True)
    print(f"Zero-CP patients: {len(zero_cp_pids)} {zero_cp_pids[:10]}", flush=True)
    print(f"Single-CP patients: {len(single_cp_pids)}", flush=True)
    for s in ("DEV_EVOLUTION", "VAL_GATE", "TEST_HELD_OUT", "TEST_TEMPORAL"):
        st = summary["by_split"][s]
        print(f"  {s:<15} patients={st['patients']:>3} | CPs={st['checkpoints']:>4} | mean={st['mean_cps']:.2f} CPs/pt", flush=True)
    print(f"Summary saved -> {summary_path}", flush=True)


if __name__ == "__main__":
    main()
