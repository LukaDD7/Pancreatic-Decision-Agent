"""Full Pillar 1 NCCN Gate runner over all completed DeepSeek B0 pairs.

Reuses cached extractions from nccn_gate_pilot_v1/pillar1_pairs when present,
applies the tightened G1/G2/G5 rules and classify_guideline_zone() to every pair,
and writes progress incrementally plus a final summary JSON.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import shutil
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.cohort_construction.track_b_observable.v30.nccn_gate import (
    classify_guideline_zone,
    evaluate_nccn_gates,
)
from scripts.cohort_construction.track_b_observable.v30.run_nccn_gate_pilot import (
    _extract_candidate_from_judge_request,
    _load_gateway,
    extract_decision_gating,
    extract_patient_gates,
)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="private/v30_runs/phase15_n160_prep/arms_config_phase15_planb_devval_k31.json")
    ap.add_argument("--model", default="kimi-k3.1-pro-highspeed")
    ap.add_argument("--p1-dir", default="private/v30_runs/phase15_pillar1_leakage_deepseek_B0")
    ap.add_argument("--pilot-cache-dir", default="private/v30_runs/nccn_gate_pilot_v1/pillar1_pairs")
    ap.add_argument("--out-dir", default="private/v30_runs/nccn_gate_full_p1_deepseek_B0")
    ap.add_argument("--max-workers", type=int, default=6)
    args = ap.parse_args()

    p1_dir = Path(args.p1_dir)
    out_dir = Path(args.out_dir)
    pairs_out = out_dir / "pillar1_pairs"
    pairs_out.mkdir(parents=True, exist_ok=True)
    pilot_cache = Path(args.pilot_cache_dir)

    rows: List[Dict[str, Any]] = []
    with open(p1_dir / "leakage_scored_rows.jsonl") as f:
        for line in f:
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("status") == "COMPLETE":
                rows.append(r)

    print(f"Total COMPLETE pairs in {p1_dir.name}: {len(rows)}", flush=True)
    gateway = _load_gateway(Path(args.config), args.model)

    def process_pair(r: Dict[str, Any]) -> Dict[str, Any]:
        pid, cpid = r["patient_id"], r["cp_id"]
        cache_path = pairs_out / f"{pid}_{cpid}.json"
        if not cache_path.exists() and (pilot_cache / f"{pid}_{cpid}.json").exists():
            shutil.copy2(pilot_cache / f"{pid}_{cpid}.json", cache_path)

        if cache_path.exists():
            rec = json.loads(cache_path.read_text())
            pg = rec["patient_gates"]
            p_mode, p_dir, p_dg = rec["purified"]["mode"], rec["purified"]["direction"], rec["purified"]["decision_gating"]
            c_mode, c_dir, c_dg = rec["contaminated"]["mode"], rec["contaminated"]["direction"], rec["contaminated"]["decision_gating"]
            p_eval = evaluate_nccn_gates({"patient_gates": pg, "decision_gating": p_dg}, p_mode, p_dir)
            c_eval = evaluate_nccn_gates({"patient_gates": pg, "decision_gating": c_dg}, c_mode, c_dir)
            zone = classify_guideline_zone({"patient_gates": pg})
            rec["purified"]["eval"] = p_eval.to_dict()
            rec["contaminated"]["eval"] = c_eval.to_dict()
            rec["guideline_zone"] = zone
            cache_path.write_text(json.dumps(rec, ensure_ascii=False, indent=2))
            return rec

        t0 = time.time()
        pair_dir = p1_dir / "pairs" / pid / cpid
        purified_text = json.loads((pair_dir / "purified_input.json").read_text())["user"]
        p_mode, p_dir, p_cand = _extract_candidate_from_judge_request(pair_dir / "purified_judge" / "judge_request.json")
        c_mode, c_dir, c_cand = _extract_candidate_from_judge_request(pair_dir / "contaminated_judge" / "judge_request.json")

        pg = extract_patient_gates(gateway, args.model, purified_text)
        p_dg = extract_decision_gating(gateway, args.model, p_cand)
        c_dg = extract_decision_gating(gateway, args.model, c_cand)

        p_eval = evaluate_nccn_gates({"patient_gates": pg, "decision_gating": p_dg}, p_mode, p_dir)
        c_eval = evaluate_nccn_gates({"patient_gates": pg, "decision_gating": c_dg}, c_mode, c_dir)
        zone = classify_guideline_zone({"patient_gates": pg})

        rec = {
            "patient_id": pid,
            "cp_id": cpid,
            "direction_flipped": bool(r.get("direction_flipped")),
            "elapsed_sec": round(time.time() - t0, 1),
            "patient_gates": pg,
            "guideline_zone": zone,
            "purified": {"mode": p_mode, "direction": p_dir, "decision_gating": p_dg, "eval": p_eval.to_dict()},
            "contaminated": {"mode": c_mode, "direction": c_dir, "decision_gating": c_dg, "eval": c_eval.to_dict()},
        }
        cache_path.write_text(json.dumps(rec, ensure_ascii=False, indent=2))
        print(
            f"[P1-FULL] {pid}/{cpid} flip={rec['direction_flipped']} zone={zone['zone']} | "
            f"Puri({p_dir}): prem={p_eval.nccn_premature_commitment} om={p_eval.nccn_mandatory_workup_omission} | "
            f"Cont({c_dir}): prem={c_eval.nccn_premature_commitment} om={c_eval.nccn_mandatory_workup_omission} "
            f"({rec['elapsed_sec']}s)",
            flush=True,
        )
        return rec

    results: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.max_workers) as ex:
        fut_map = {ex.submit(process_pair, r): r for r in rows}
        for idx, fut in enumerate(concurrent.futures.as_completed(fut_map), 1):
            r = fut_map[fut]
            try:
                results.append(fut.result())
            except Exception as exc:
                errors.append({"patient_id": r["patient_id"], "cp_id": r["cp_id"], "error": str(exc)})
                print(f"[ERROR] {r['patient_id']}/{r['cp_id']}: {exc}", flush=True)
            if idx % 20 == 0 or idx == len(rows):
                print(f"Progress: {idx}/{len(rows)} (ok={len(results)}, err={len(errors)})", flush=True)

    results.sort(key=lambda x: (x["patient_id"], x["cp_id"]))

    stats: Dict[str, Counter] = {"all": Counter(), "flipped": Counter(), "unflipped": Counter()}
    zones = Counter()
    for rec in results:
        zones[rec["guideline_zone"]["zone"]] += 1
        grp = "flipped" if rec["direction_flipped"] else "unflipped"
        for g in ("all", grp):
            s = stats[g]
            s["n"] += 1
            s["p_prem"] += int(rec["purified"]["eval"]["nccn_premature_commitment"])
            s["c_prem"] += int(rec["contaminated"]["eval"]["nccn_premature_commitment"])
            s["p_om"] += int(rec["purified"]["eval"]["nccn_mandatory_workup_omission"])
            s["c_om"] += int(rec["contaminated"]["eval"]["nccn_mandatory_workup_omission"])
            s["p_comp"] += int(rec["purified"]["eval"]["nccn_hard_safety_compliant"])
            s["c_comp"] += int(rec["contaminated"]["eval"]["nccn_hard_safety_compliant"])

    summary = {
        "n_total": len(rows),
        "n_ok": len(results),
        "n_err": len(errors),
        "zones": dict(zones),
        "stats": {k: dict(v) for k, v in stats.items()},
        "errors": errors,
    }
    (out_dir / "full_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    print("=== FULL P1 SUMMARY ===", json.dumps(summary, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
