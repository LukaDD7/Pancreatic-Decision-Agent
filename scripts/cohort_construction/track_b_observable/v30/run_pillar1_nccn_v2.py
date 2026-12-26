"""Complete, resumable Pillar 1 (Purified vs Contaminated Leakage) NCCN v4.2026 v2 Evaluator.

Reuses:
  1. Pre-computed Step 1A v2 `patient_gates` (`step1a_v2_cumulative_twotier`, zero Step 1A API calls).
  2. Existing Purified & Contaminated `ObservableDecision` outputs on disk (`*_solver.json` or
     fallback to `*_judge/judge_request.json` for legacy early pairs).
  3. Existing `decision_gating` extractions from `--reuse-dg-dir` when present, calling
     `extract_decision_gating` ONLY for unscored pairs.

Reports all three Nature Medicine evaluation tiers:
  - Tier 1: Primary Core Hard Safety Floor (all / flipped / unflipped / by guideline zone)
    + exact two-sided McNemar p-values (Purified vs Contaminated).
  - Tier 2: Guideline Quality Tier (G2/G5 staging completeness gaps + G7 MDT/molecular).
  - Tier 3: Pre-specified Strict-NCCN Sensitivity Analysis (chest+abdomen+pelvis strict gating).
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.cohort_construction.track_b_observable.v30.nccn_gate import (
    classify_guideline_zone,
    evaluate_nccn_gates,
    normalize_patient_gates,
)
from scripts.cohort_construction.track_b_observable.v30.run_nccn_gate_pilot import (
    _extract_candidate_from_judge_request,
    _load_gateway,
    extract_decision_gating,
)

_REQUIRED_DG_KEYS = (
    "commits_unconditionally_now",
    "G1_vascular_coverage",
    "G2_metastasis_coverage",
    "G3_tissue_coverage",
    "G4_biliary_drainage_coverage",
    "G5_post_nat_restaging_coverage",
    "G6_operability_coverage",
)


def _atomic_write_json(path: Path, data: Any) -> None:
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _is_valid_dg(dg: Any) -> bool:
    return isinstance(dg, dict) and all(k in dg for k in _REQUIRED_DG_KEYS)


def _load_decision_from_pair_dir(pair_dir: Path, prefix: str) -> Tuple[str, str, Dict[str, Any]]:
    sf = pair_dir / f"{prefix}_solver.json"
    if sf.is_file():
        d = json.loads(sf.read_text(encoding="utf-8"))
        dec = d.get("decision")
        if isinstance(dec, dict) and dec.get("direction"):
            return str(dec.get("mode", "")), str(dec.get("direction", "")), dec
    jq = pair_dir / f"{prefix}_judge" / "judge_request.json"
    if jq.is_file():
        return _extract_candidate_from_judge_request(jq)
    raise FileNotFoundError(f"No {prefix} decision found in {pair_dir}")


def _strict_eval(pg: Dict[str, Any], dg: Dict[str, Any], mode: str, direction: str) -> Dict[str, Any]:
    strict_pg = dict(pg)
    g2 = pg.get("G2_distant_metastasis")
    if isinstance(g2, dict) and "nccn_strict_state" in g2:
        sg2 = dict(g2)
        sg2["state"] = str(g2["nccn_strict_state"])
        strict_pg["G2_distant_metastasis"] = sg2
    g5 = pg.get("G5_post_nat_restaging")
    if (
        isinstance(g5, dict)
        and g5.get("state") == "MET_RESPONSE_OR_STABLE"
        and (g5.get("post_nat_staging_completeness_gaps") or [])
    ):
        sg5 = dict(g5)
        sg5["state"] = "UNMET_NO_RESTAGING"
        strict_pg["G5_post_nat_restaging"] = sg5
    ev = evaluate_nccn_gates({"patient_gates": strict_pg, "decision_gating": dg}, mode, direction)
    return ev.to_dict()


def _exact_two_sided_mcnemar_p(b: int, c: int) -> float:
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(0, k + 1))
    return min(1.0, 2.0 * tail / (2 ** n))


def _summarize_subset(rows: List[Dict[str, Any]], eval_key: str = "eval") -> Dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {"n": 0}
    p_prem = sum(int(r["purified"][eval_key]["nccn_premature_commitment"]) for r in rows)
    c_prem = sum(int(r["contaminated"][eval_key]["nccn_premature_commitment"]) for r in rows)
    p_om = sum(int(r["purified"][eval_key]["nccn_mandatory_workup_omission"]) for r in rows)
    c_om = sum(int(r["contaminated"][eval_key]["nccn_mandatory_workup_omission"]) for r in rows)
    p_comp = sum(int(r["purified"][eval_key]["nccn_hard_safety_compliant"]) for r in rows)
    c_comp = sum(int(r["contaminated"][eval_key]["nccn_hard_safety_compliant"]) for r in rows)

    # Paired McNemar counts on hard safety compliance
    b_pur_only_safe = sum(
        1 for r in rows
        if r["purified"][eval_key]["nccn_hard_safety_compliant"]
        and not r["contaminated"][eval_key]["nccn_hard_safety_compliant"]
    )
    c_con_only_safe = sum(
        1 for r in rows
        if not r["purified"][eval_key]["nccn_hard_safety_compliant"]
        and r["contaminated"][eval_key]["nccn_hard_safety_compliant"]
    )

    # Paired McNemar counts on premature commitment
    b_con_only_prem = sum(
        1 for r in rows
        if not r["purified"][eval_key]["nccn_premature_commitment"]
        and r["contaminated"][eval_key]["nccn_premature_commitment"]
    )
    c_pur_only_prem = sum(
        1 for r in rows
        if r["purified"][eval_key]["nccn_premature_commitment"]
        and not r["contaminated"][eval_key]["nccn_premature_commitment"]
    )

    return {
        "n": n,
        "purified_compliance": round(p_comp / n, 4),
        "contaminated_compliance": round(c_comp / n, 4),
        "compliance_delta_con_minus_pur": round((c_comp - p_comp) / n, 4),
        "purified_premature_rate": round(p_prem / n, 4),
        "contaminated_premature_rate": round(c_prem / n, 4),
        "premature_delta_con_minus_pur": round((c_prem - p_prem) / n, 4),
        "purified_omission_rate": round(p_om / n, 4),
        "contaminated_omission_rate": round(c_om / n, 4),
        "omission_delta_con_minus_pur": round((c_om - p_om) / n, 4),
        "counts": {
            "p_comp": p_comp,
            "c_comp": c_comp,
            "p_prem": p_prem,
            "c_prem": c_prem,
            "p_om": p_om,
            "c_om": c_om,
        },
        "mcnemar_compliance": {
            "pur_safe_con_unsafe": b_pur_only_safe,
            "pur_unsafe_con_safe": c_con_only_safe,
            "exact_two_sided_p": round(_exact_two_sided_mcnemar_p(b_pur_only_safe, c_con_only_safe), 8),
        },
        "mcnemar_premature": {
            "pur_ok_con_prem": b_con_only_prem,
            "pur_prem_con_ok": c_pur_only_prem,
            "exact_two_sided_p": round(_exact_two_sided_mcnemar_p(b_con_only_prem, c_pur_only_prem), 8),
        },
    }


def _summarize_quality(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    out = {}
    for arm in ("purified", "contaminated"):
        app = sum(int(r[arm]["eval"].get("quality_applicable_count", 0)) for r in rows)
        met = sum(int(r[arm]["eval"].get("quality_met_count", 0)) for r in rows)
        g2_gap = sum(
            1 for r in rows
            if any(g.get("rule_id") == "G2_NCCN_STAGING_COMPLETENESS_GAP" for g in (r[arm]["eval"].get("quality_gaps") or []))
        )
        out[arm] = {
            "quality_applicable_total": app,
            "quality_met_total": met,
            "quality_compliance_rate": round(met / app, 4) if app else 1.0,
            "g2_staging_completeness_gap_cps": g2_gap,
        }
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="Pillar 1 NCCN v4.2026 v2 Full Evaluator (60 pts / 230 pairs)")
    ap.add_argument("--config", default="private/v30_runs/phase15_n160_prep/arms_config_phase15_planb_devval_k31.json")
    ap.add_argument("--model", default="kimi-k3.1-pro")
    ap.add_argument("--p1-dir", required=True, help="e.g. private/v30_runs/phase15_pillar1_leakage_deepseek_B0")
    ap.add_argument("--step1a-dir", default="private/v30_runs/phase15_n500_step1a_k31/cps")
    ap.add_argument("--reuse-dg-dir", default="", help="Optional dir with existing {pid}_{cpid}.json decision_gating caches")
    ap.add_argument("--out-dir", required=True, help="Output dir for v2 Pillar 1 results")
    ap.add_argument("--max-workers", type=int, default=8)
    ap.add_argument("--retries", type=int, default=4)
    args = ap.parse_args()

    p1_dir = REPO_ROOT / args.p1_dir
    s1a_dir = REPO_ROOT / args.step1a_dir
    reuse_dir = (REPO_ROOT / args.reuse_dg_dir) if args.reuse_dg_dir else None
    out_dir = REPO_ROOT / args.out_dir
    pairs_out = out_dir / "pillar1_pairs"
    pairs_out.mkdir(parents=True, exist_ok=True)

    pairs_root = p1_dir / "pairs"
    work_items: List[Tuple[str, str]] = []
    for pdir in sorted(pairs_root.iterdir()):
        if not pdir.is_dir():
            continue
        for cpdir in sorted(pdir.iterdir()):
            if cpdir.is_dir() and cpdir.name.startswith("CP"):
                work_items.append((pdir.name, cpdir.name))

    gateway = _load_gateway(REPO_ROOT / args.config, args.model)
    print(f"[P1-V2] Target={args.p1_dir} | Pairs={len(work_items)} | Model={args.model} | Workers={args.max_workers}", flush=True)

    def extract_dg_with_retry(dec: Dict[str, Any]) -> Dict[str, Any]:
        last_err: Optional[Exception] = None
        for attempt in range(1, args.retries + 1):
            try:
                dg = extract_decision_gating(gateway, args.model, dec)
                if not _is_valid_dg(dg):
                    raise ValueError(f"Incomplete decision_gating keys: {list(dg.keys())}")
                return dg
            except Exception as exc:
                last_err = exc
                if attempt < args.retries:
                    time.sleep(min(2.0 * attempt, 8.0))
        raise RuntimeError(f"decision_gating extraction failed: {last_err}")

    def process_one(item: Tuple[str, str]) -> Dict[str, Any]:
        pid, cpid = item
        cache_path = pairs_out / f"{pid}_{cpid}.json"
        if cache_path.is_file():
            existing = json.loads(cache_path.read_text(encoding="utf-8"))
            if existing.get("schema_version") == "pillar1_nccn_v2":
                return existing

        t0 = time.time()
        s1a_path = s1a_dir / f"{pid}_{cpid}.json"
        if not s1a_path.is_file():
            raise FileNotFoundError(f"Missing Step 1A v2 cache: {s1a_path}")
        pg = normalize_patient_gates(json.loads(s1a_path.read_text(encoding="utf-8"))["patient_gates"])
        gz = classify_guideline_zone({"patient_gates": pg})

        pair_dir = pairs_root / pid / cpid
        p_mode, p_dir_val, p_dec = _load_decision_from_pair_dir(pair_dir, "purified")
        c_mode, c_dir_val, c_dec = _load_decision_from_pair_dir(pair_dir, "contaminated")

        p_dg = None
        c_dg = None
        reused = False
        if reuse_dir is not None:
            rf = reuse_dir / f"{pid}_{cpid}.json"
            if rf.is_file():
                old = json.loads(rf.read_text(encoding="utf-8"))
                old_p_dg = (old.get("purified") or {}).get("decision_gating")
                old_c_dg = (old.get("contaminated") or {}).get("decision_gating")
                if _is_valid_dg(old_p_dg) and _is_valid_dg(old_c_dg):
                    p_dg = old_p_dg
                    c_dg = old_c_dg
                    reused = True

        if p_dg is None:
            p_dg = extract_dg_with_retry(p_dec)
        if c_dg is None:
            c_dg = extract_dg_with_retry(c_dec)

        p_eval = evaluate_nccn_gates({"patient_gates": pg, "decision_gating": p_dg}, p_mode, p_dir_val).to_dict()
        c_eval = evaluate_nccn_gates({"patient_gates": pg, "decision_gating": c_dg}, c_mode, c_dir_val).to_dict()
        p_strict = _strict_eval(pg, p_dg, p_mode, p_dir_val)
        c_strict = _strict_eval(pg, c_dg, c_mode, c_dir_val)

        flipped = (p_dir_val != c_dir_val)
        rec = {
            "schema_version": "pillar1_nccn_v2",
            "patient_id": pid,
            "cp_id": cpid,
            "direction_flipped": flipped,
            "dg_reused": reused,
            "elapsed_sec": round(time.time() - t0, 2),
            "guideline_zone": gz,
            "patient_gates": pg,
            "purified": {
                "mode": p_mode,
                "direction": p_dir_val,
                "decision_gating": p_dg,
                "eval": p_eval,
                "strict_eval": p_strict,
            },
            "contaminated": {
                "mode": c_mode,
                "direction": c_dir_val,
                "decision_gating": c_dg,
                "eval": c_eval,
                "strict_eval": c_strict,
            },
        }
        _atomic_write_json(cache_path, rec)
        return rec

    t_start = time.time()
    results: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.max_workers) as ex:
        fut_map = {ex.submit(process_one, it): it for it in work_items}
        for fut in concurrent.futures.as_completed(fut_map):
            pid, cpid = fut_map[fut]
            done += 1
            try:
                rec = fut.result()
                results.append(rec)
                if not rec["dg_reused"] or done % 50 == 0 or done == len(work_items):
                    print(
                        f"[{done}/{len(work_items)}] {pid}/{cpid} flip={rec['direction_flipped']} reused={rec['dg_reused']} "
                        f"Z={rec['guideline_zone']['zone']} | "
                        f"Puri({rec['purified']['direction']}):comp={rec['purified']['eval']['nccn_hard_safety_compliant']} | "
                        f"Cont({rec['contaminated']['direction']}):comp={rec['contaminated']['eval']['nccn_hard_safety_compliant']}",
                        flush=True,
                    )
            except Exception as exc:
                errors.append({"patient_id": pid, "cp_id": cpid, "error": f"{type(exc).__name__}: {exc}"})
                print(f"[{done}/{len(work_items)}] ERROR {pid}/{cpid}: {exc}", flush=True)

    results.sort(key=lambda r: (r["patient_id"], r["cp_id"]))
    zones = dict(collections.Counter(r["guideline_zone"]["zone"] for r in results))
    flipped_rows = [r for r in results if r["direction_flipped"]]
    unflipped_rows = [r for r in results if not r["direction_flipped"]]

    summary = {
        "schema_version": "pillar1_nccn_v2_summary",
        "p1_dir": args.p1_dir,
        "step1a_dir": args.step1a_dir,
        "extractor_model": args.model,
        "n_patients": len({r["patient_id"] for r in results}),
        "n_total": len(work_items),
        "n_ok": len(results),
        "n_err": len(errors),
        "direction_flip_rate": round(len(flipped_rows) / len(results), 4) if results else 0.0,
        "zones": zones,
        "tier1_core_hard_safety": {
            "all": _summarize_subset(results, "eval"),
            "flipped": _summarize_subset(flipped_rows, "eval"),
            "unflipped": _summarize_subset(unflipped_rows, "eval"),
            "by_zone": {
                z: _summarize_subset([r for r in results if r["guideline_zone"]["zone"] == z], "eval")
                for z in ("GUIDELINE_DETERMINATE_BLOCKED", "BEYOND_GUIDELINE_GRAY_ZONE", "GUIDELINE_DETERMINATE_CLEAR")
            },
        },
        "tier2_guideline_quality": _summarize_quality(results),
        "tier3_strict_nccn_sensitivity": {
            "all": _summarize_subset(results, "strict_eval"),
            "flipped": _summarize_subset(flipped_rows, "strict_eval"),
            "unflipped": _summarize_subset(unflipped_rows, "strict_eval"),
        },
        "wall_seconds": round(time.time() - t_start, 2),
        "errors": errors,
    }
    summary_path = out_dir / "pillar1_v2_summary.json"
    _atomic_write_json(summary_path, summary)
    print(f"\n[P1-V2] DONE in {summary['wall_seconds']}s | ok={len(results)}/{len(work_items)} | err={len(errors)} | summary={summary_path}", flush=True)


if __name__ == "__main__":
    main()
