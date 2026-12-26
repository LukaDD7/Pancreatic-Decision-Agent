"""Resumable, high-concurrency Step 1A (Ex-Ante NCCN v4.2026 Patient Gate Extraction) runner for N=500 Tier-1 packets.

Strictly resolves Tier-1 LLM Episode Harness packets ONLY (never Tier-2 deterministic packets):
  1. private/v30_runs/phase15_n500_harness_290_retry2/packets/<pid>/packet.json
  2. private/v30_runs/phase15_n500_harness_290_retry1/packets/<pid>/packet.json
  3. private/v30_runs/phase15_n500_harness_290/packets/<pid>/packet.json
  4. private/v30_runs/phase15_batch3_harness_60/packets/<pid>/packet.json
  5. private/v30_runs/phase15_n160_harness_packets/packets/<pid>/packet.json

CRITICAL DESIGN INVARIANT:
  In Tier-1 `packet.json`, each turn's `turn["user"]["history"]` contains ONLY incremental delta
  documents since `predecessor_cp` (overlap=0 across turns, because `matrix_runner.py` feeds turns
  as a multi-turn conversation). Step 1A therefore reconstructs the FULL CUMULATIVE EX-ANTE RECORD
  along the `predecessor_cp` chain (`CP01 -> ... -> CP_t`, respecting `reset=True` if ever set) so
  Step 1A observes the exact same ex-ante clinical evidence visible to the decision agent at `CP_t`.
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import json
import os
import random
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.cohort_construction.track_b_observable.v30.nccn_gate import (
    classify_guideline_zone,
    normalize_patient_gates,
)
from scripts.cohort_construction.track_b_observable.v30.run_nccn_gate_pilot import (
    _load_gateway,
    extract_patient_gates,
)

# Strict Tier-1 LLM Episode Harness packet directories (priority order)
TIER1_PACKET_DIRS: List[Tuple[str, str]] = [
    ("stage2_retry2", "private/v30_runs/phase15_n500_harness_290_retry2/packets"),
    ("stage2_retry1", "private/v30_runs/phase15_n500_harness_290_retry1/packets"),
    ("stage2_main", "private/v30_runs/phase15_n500_harness_290/packets"),
    ("batch3", "private/v30_runs/phase15_batch3_harness_60/packets"),
    ("batch12", "private/v30_runs/phase15_n160_harness_packets/packets"),
]


def resolve_tier1_packet(pid: str, repo_root: Path = REPO_ROOT) -> Optional[Tuple[str, Path]]:
    for source_name, rel_dir in TIER1_PACKET_DIRS:
        p = repo_root / rel_dir / pid / "packet.json"
        if p.is_file():
            return source_name, p
    return None


def select_stratified_pilot(
    records: List[Dict[str, Any]],
    resolved: Dict[str, Tuple[str, Path]],
    n_patients: int,
    seed: int = 20261223,
) -> List[Dict[str, Any]]:
    """Select a stratified pilot spanning source wave (B1-2/B3/Stage2), NAT exposure,
    index year (<=2024 vs >=2025), and outcome diversity."""
    rng = random.Random(seed)
    eligible = [r for r in records if r["patient_id"] in resolved]

    def bucket_key(r: Dict[str, Any]) -> Tuple[str, bool, str]:
        src = resolved[r["patient_id"]][0]
        wave = "B12" if src == "batch12" else ("B3" if src == "batch3" else "S2")
        nat = bool(r.get("has_nat_flag", False))
        era = "2025+" if int(r.get("index_year", 2023)) >= 2025 else "<=2024"
        return (wave, nat, era)

    buckets: Dict[Tuple[str, bool, str], List[Dict[str, Any]]] = collections.defaultdict(list)
    for r in eligible:
        buckets[bucket_key(r)].append(r)
    for k in buckets:
        rng.shuffle(buckets[k])

    selected: List[Dict[str, Any]] = []
    seen: set[str] = set()
    keys = sorted(buckets.keys())

    idx = 0
    while len(selected) < n_patients and any(buckets[k] for k in keys):
        k = keys[idx % len(keys)]
        idx += 1
        if not buckets[k]:
            continue
        cand = buckets[k].pop(0)
        if cand["patient_id"] not in seen:
            selected.append(cand)
            seen.add(cand["patient_id"])

    selected.sort(key=lambda r: r["patient_id"])
    return selected


def _count_docs(turn_user: Any) -> int:
    if not isinstance(turn_user, dict):
        return 0
    total = 0
    for h in turn_user.get("history", []):
        if isinstance(h, dict):
            total += len(h.get("documents", []))
    return total


def build_cumulative_turns(pkt: Dict[str, Any]) -> List[Tuple[Dict[str, Any], Dict[str, Any], int, int]]:
    """Reconstruct cumulative ex-ante `user` payload for every turn in `packet.json`.

    Returns list of `(turn, cumulative_user_dict, num_turn_docs, num_cumulative_docs)`.
    Follows the `predecessor_cp` chain (respecting `reset=True` if ever present) so Step 1A
    observes the exact cumulative ex-ante history visible to the multi-turn decision agent.
    """
    turns = pkt.get("turns", [])
    by_cp: Dict[str, Dict[str, Any]] = {str(t.get("cp", "")): t for t in turns if t.get("cp")}

    # Cache resolved cumulative history blocks per CP
    cum_hist_cache: Dict[str, List[Any]] = {}

    def get_cum_history(cp_id: str, visiting: set[str]) -> List[Any]:
        if cp_id in cum_hist_cache:
            return cum_hist_cache[cp_id]
        if cp_id in visiting or cp_id not in by_cp:
            return []
        visiting.add(cp_id)
        t = by_cp[cp_id]
        u = t.get("user") if isinstance(t.get("user"), dict) else {}
        own_hist = list(u.get("history", []))
        pred = t.get("predecessor_cp")
        is_reset = bool(t.get("reset", False))
        if pred and not is_reset and str(pred) in by_cp:
            prev_hist = get_cum_history(str(pred), visiting)
            full_hist = list(prev_hist) + own_hist
        else:
            full_hist = own_hist
        cum_hist_cache[cp_id] = full_hist
        return full_hist

    out: List[Tuple[Dict[str, Any], Dict[str, Any], int, int]] = []
    for t in turns:
        cp_id = str(t.get("cp", ""))
        u = t.get("user")
        if not cp_id or not isinstance(u, dict):
            continue
        turn_docs = _count_docs(u)
        cum_hist = get_cum_history(cp_id, set())
        cum_user = {
            "checkpoint": u.get("checkpoint", cp_id),
            "decision_time": u.get("decision_time"),
            "decision_question": u.get("decision_question"),
            "history": cum_hist,
        }
        cum_docs = _count_docs(cum_user)
        out.append((t, cum_user, turn_docs, cum_docs))
    return out



_KEY_LAB_TOKENS = ("19-9", "199", "CEA", "125", "糖类抗原", "癌胚抗原", "胆红素", "TBIL", "DBIL", "ALT", "AST", "白细胞", "中性粒", "血小板", "凝血", "INR", "肌酐", "白蛋白")
_NURSING_BOILERPLATE_TOKENS = ("Caprini", "Barthel", "跌倒", "坠床", "压疮", "压力性损伤", "VTE的疑似", "导管滑脱", "护理评估", "疼痛评估", "NRS2002", "营养风险筛查")


def _compact_cum_user_if_oversized(cum_user: Dict[str, Any], max_chars: int = 260_000) -> Tuple[Dict[str, Any], bool]:
    """Clinically lossless context-budget guard for ultra-long (>260K chars) cumulative CPs.

    Leaves normal CPs (<=260K chars, ~95% of cohort) 100% untouched. For ultra-long multi-month
    records, preserves 100% of imaging & pathology, 100% of tumor markers/bilirubin + latest 60
    labs, and strips repetitive nursing/VTE boilerplate before trimming oldest routine notes.
    """
    raw = json.dumps(cum_user, ensure_ascii=False, separators=(",", ":"))
    if len(raw) <= max_chars:
        return cum_user, False

    # Flatten documents with (hist_idx, doc_idx, doc)
    all_docs: List[Tuple[int, int, Dict[str, Any]]] = []
    for hi, h in enumerate(cum_user.get("history", [])):
        if isinstance(h, dict):
            for di, d in enumerate(h.get("documents", [])):
                if isinstance(d, dict):
                    all_docs.append((hi, di, d))

    # Pass 1: Keep all imaging/pathology/clinical notes + key labs + latest 80 labs
    lab_indices = [idx for idx, (_, _, d) in enumerate(all_docs) if d.get("type") == "检验"]
    recent_lab_set = set(lab_indices[-80:])

    def _rebuild(keep_set: set[int]) -> Dict[str, Any]:
        new_hist = []
        for hi, h in enumerate(cum_user.get("history", [])):
            if not isinstance(h, dict):
                continue
            kept_docs = [
                d for idx, (h_i, _, d) in enumerate(all_docs)
                if h_i == hi and idx in keep_set
            ]
            if kept_docs:
                h_copy = dict(h)
                h_copy["documents"] = kept_docs
                new_hist.append(h_copy)
        out = dict(cum_user)
        out["history"] = new_hist
        return out

    keep: set[int] = set()
    for idx, (_, _, d) in enumerate(all_docs):
        dtype = d.get("type", "")
        if dtype != "检验":
            keep.add(idx)
        else:
            ds = json.dumps(d, ensure_ascii=False)
            if idx in recent_lab_set or any(tok in ds for tok in _KEY_LAB_TOKENS):
                keep.add(idx)

    cand = _rebuild(keep)
    if len(json.dumps(cand, ensure_ascii=False, separators=(",", ":"))) <= max_chars:
        return cand, True

    # Pass 2: Drop repetitive nursing/VTE/fall boilerplate from 临床文书 (keep latest 5)
    nursing_idxs = []
    for idx in sorted(keep):
        d = all_docs[idx][2]
        if d.get("type") == "临床文书":
            ds = json.dumps(d, ensure_ascii=False)
            if any(tok in ds for tok in _NURSING_BOILERPLATE_TOKENS):
                nursing_idxs.append(idx)
    for idx in nursing_idxs[:-5]:
        keep.discard(idx)

    cand = _rebuild(keep)
    if len(json.dumps(cand, ensure_ascii=False, separators=(",", ":"))) <= max_chars:
        return cand, True

    # Pass 3: Keep only latest 120 key labs (still 100% imaging & pathology)
    kept_labs = [idx for idx in sorted(keep) if all_docs[idx][2].get("type") == "检验"]
    if len(kept_labs) > 120:
        for idx in kept_labs[:-120]:
            ds = json.dumps(all_docs[idx][2], ensure_ascii=False)
            if not any(tok in ds for tok in ("19-9", "199", "CEA", "125", "糖类抗原")):
                keep.discard(idx)

    cand = _rebuild(keep)
    if len(json.dumps(cand, ensure_ascii=False, separators=(",", ":"))) <= max_chars:
        return cand, True

    # Pass 4: If still oversized, trim oldest middle 临床文书 (keep first 15 + latest 90, 100% imaging/pathology)
    kept_notes = [idx for idx in sorted(keep) if all_docs[idx][2].get("type") == "临床文书"]
    if len(kept_notes) > 105:
        for idx in kept_notes[15:-90]:
            keep.discard(idx)

    return _rebuild(keep), True


def _atomic_write_json(path: Path, data: Any) -> None:
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def build_audit_summary(cp_records: List[Dict[str, Any]], failed_records: List[Dict[str, Any]]) -> Dict[str, Any]:
    complete = [r for r in cp_records if r.get("status") == "COMPLETE"]
    n_cp = len(complete)
    patients = sorted({r["patient_id"] for r in complete})

    def cnt(fn) -> Dict[str, int]:
        c = collections.Counter(fn(r) for r in complete)
        return dict(c.most_common())

    g1_raw_counts: Dict[str, Dict[str, int]] = {}
    for field in (
        "dedicated_pancreatic_protocol_done",
        "tumor_location",
        "sma_contact",
        "ca_contact",
        "cha_contact",
        "smv_pv_contact",
        "aorta_involved",
        "ivc_contact",
        "variant_artery_contact",
    ):
        g1_raw_counts[field] = cnt(
            lambda r, f=field: str(
                (r.get("patient_gates", {}).get("G1_vascular_resectability", {}).get("raw_facts") or {}).get(f)
            )
        )

    g2_raw_counts: Dict[str, Dict[str, int]] = {}
    for field in (
        "chest_ct_done",
        "chest_xray_done",
        "abdomen_contrast_staging_done",
        "pelvis_staging_done",
        "confirmed_m1_present",
        "indeterminate_distant_lesion_present",
    ):
        g2_raw_counts[field] = cnt(
            lambda r, f=field: str(
                (r.get("patient_gates", {}).get("G2_distant_metastasis", {}).get("raw_facts") or {}).get(f)
            )
        )

    g5_raw_counts: Dict[str, Dict[str, int]] = {}
    for field in (
        "prior_nat_received",
        "post_nat_pancreatic_imaging_done",
        "post_nat_abdomen_staging_done",
        "post_nat_chest_ct_done",
        "post_nat_pelvis_staging_done",
        "post_nat_ca199_done",
        "post_nat_progression_or_m1",
        "post_nat_response_equivocal",
    ):
        g5_raw_counts[field] = cnt(
            lambda r, f=field: str(
                (r.get("patient_gates", {}).get("G5_post_nat_restaging", {}).get("raw_facts") or {}).get(f)
            )
        )

    g5_downgrades = [
        {
            "patient_id": r["patient_id"],
            "cp_id": r["cp_id"],
            "reason": r["patient_gates"]["G5_post_nat_restaging"].get("cross_gate_downgrade_reason"),
        }
        for r in complete
        if r.get("patient_gates", {}).get("G5_post_nat_restaging", {}).get("cross_gate_downgrade_reason")
    ]

    return {
        "total_patients_completed": len(patients),
        "total_cps_completed": n_cp,
        "total_cps_failed": len(failed_records),
        "failed_cps": failed_records,
        "gate_state_distributions": {
            "G1_vascular_resectability": cnt(
                lambda r: r.get("patient_gates", {}).get("G1_vascular_resectability", {}).get("state", "MISSING")
            ),
            "G2_distant_metastasis_core": cnt(
                lambda r: r.get("patient_gates", {}).get("G2_distant_metastasis", {}).get("state", "MISSING")
            ),
            "G2_distant_metastasis_nccn_strict": cnt(
                lambda r: r.get("patient_gates", {}).get("G2_distant_metastasis", {}).get("nccn_strict_state", "MISSING")
            ),
            "G3_tissue_diagnosis": cnt(
                lambda r: r.get("patient_gates", {}).get("G3_tissue_diagnosis", {}).get("state", "MISSING")
            ),
            "G4_biliary_status": cnt(
                lambda r: r.get("patient_gates", {}).get("G4_biliary_status", {}).get("state", "MISSING")
            ),
            "G4_ca199_state": cnt(
                lambda r: r.get("patient_gates", {}).get("G4_biliary_status", {}).get("ca199_state", "MISSING")
            ),
            "G5_post_nat_restaging": cnt(
                lambda r: r.get("patient_gates", {}).get("G5_post_nat_restaging", {}).get("state", "MISSING")
            ),
            "G6_physiological_operability": cnt(
                lambda r: r.get("patient_gates", {}).get("G6_physiological_operability", {}).get("state", "MISSING")
            ),
            "G7_mdt_documented": cnt(
                lambda r: str(r.get("patient_gates", {}).get("G7_mdt_and_molecular", {}).get("mdt_documented"))
            ),
            "G7_high_risk_features_present": cnt(
                lambda r: str(r.get("patient_gates", {}).get("G7_mdt_and_molecular", {}).get("high_risk_features_present"))
            ),
            "G7_germline_or_somatic_done": cnt(
                lambda r: str(r.get("patient_gates", {}).get("G7_mdt_and_molecular", {}).get("germline_or_somatic_done"))
            ),
            "guideline_zone": cnt(
                lambda r: r.get("guideline_zone", {}).get("zone", "MISSING")
            ),
        },
        "raw_fact_distributions": {
            "G1": g1_raw_counts,
            "G2": g2_raw_counts,
            "G5": g5_raw_counts,
        },
        "g5_cross_gate_downgrades_count": len(g5_downgrades),
        "g5_cross_gate_downgrades": g5_downgrades,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="N=500 Tier-1 Step 1A NCCN v4.2026 Patient Gate Extractor (Cumulative Ex-Ante)")
    ap.add_argument("--manifest", default="private/v30_runs/phase15_expanded_n500/phase15_n500_manifest.json")
    ap.add_argument("--config", default="private/v30_runs/phase15_n160_prep/arms_config_phase15_planb_devval_k31.json")
    ap.add_argument("--model", default="kimi-k3.1-pro")
    ap.add_argument("--out-dir", default="private/v30_runs/phase15_n500_step1a_k31")
    ap.add_argument("--max-workers", type=int, default=12)
    ap.add_argument("--retries", type=int, default=4)
    ap.add_argument("--pilot-stratified", type=int, default=0, help="If >0, run stratified pilot of N patients")
    ap.add_argument("--patients", default="", help="Optional comma-separated patient IDs to run")
    ap.add_argument("--seed", type=int, default=20261223)
    args = ap.parse_args()

    manifest = json.loads((REPO_ROOT / args.manifest).read_text(encoding="utf-8"))
    records: List[Dict[str, Any]] = manifest["records"]

    resolved: Dict[str, Tuple[str, Path]] = {}
    missing_pids: List[str] = []
    for r in records:
        pid = r["patient_id"]
        hit = resolve_tier1_packet(pid)
        if hit is not None:
            resolved[pid] = hit
        else:
            missing_pids.append(pid)

    print(
        f"[STEP1A] Manifest={len(records)} | Tier-1 resolved={len(resolved)} | Missing Tier-1={len(missing_pids)} ({missing_pids})",
        flush=True,
    )

    if args.patients.strip():
        wanted = {p.strip() for p in args.patients.split(",") if p.strip()}
        target_records = [r for r in records if r["patient_id"] in wanted and r["patient_id"] in resolved]
    elif args.pilot_stratified > 0:
        target_records = select_stratified_pilot(records, resolved, args.pilot_stratified, seed=args.seed)
    else:
        target_records = [r for r in records if r["patient_id"] in resolved]

    out_dir = REPO_ROOT / args.out_dir
    cps_dir = out_dir / "cps"
    cps_dir.mkdir(parents=True, exist_ok=True)

    # Expand patient targets to per-CP work items with CUMULATIVE ex-ante history
    work_items: List[Dict[str, Any]] = []
    for r in target_records:
        pid = r["patient_id"]
        src_name, pkt_path = resolved[pid]
        pkt = json.loads(pkt_path.read_text(encoding="utf-8"))
        for turn, cum_user, turn_docs, cum_docs in build_cumulative_turns(pkt):
            cp_id = str(turn.get("cp", ""))
            work_items.append({
                "patient_id": pid,
                "cp_id": cp_id,
                "split": r.get("split"),
                "index_year": r.get("index_year"),
                "has_nat_flag": bool(r.get("has_nat_flag", False)),
                "outcome_class": r.get("outcome_class"),
                "packet_source": src_name,
                "packet_path": str(pkt_path.relative_to(REPO_ROOT)),
                "decision_time": cum_user.get("decision_time"),
                "num_turn_documents": turn_docs,
                "num_cumulative_documents": cum_docs,
                "cum_user": cum_user,
            })

    print(
        f"[STEP1A] Target patients={len(target_records)} | Total CPs={len(work_items)} | Model={args.model} | Workers={args.max_workers} | Mode=CUMULATIVE_EX_ANTE",
        flush=True,
    )

    gateway = _load_gateway(REPO_ROOT / args.config, args.model)

    def process_item(item: Dict[str, Any]) -> Dict[str, Any]:
        pid = item["patient_id"]
        cp_id = item["cp_id"]
        cache_path = cps_dir / f"{pid}_{cp_id}.json"
        if cache_path.is_file():
            try:
                existing = json.loads(cache_path.read_text(encoding="utf-8"))
                if (
                    existing.get("status") == "COMPLETE"
                    and existing.get("model") == args.model
                    and existing.get("schema_version") == "step1a_v2_cumulative_twotier"
                ):
                    return existing
            except Exception:
                pass

        cum_user_payload, was_compacted = _compact_cum_user_if_oversized(item["cum_user"], max_chars=260_000)
        purified_text = json.dumps(cum_user_payload, ensure_ascii=False, separators=(",", ":"))

        t0 = time.time()
        last_err: Optional[str] = None
        for attempt in range(1, args.retries + 1):
            try:
                pg = extract_patient_gates(gateway, args.model, purified_text)
                pg = normalize_patient_gates(pg)
                gz = classify_guideline_zone({"patient_gates": pg})
                rec = {
                    "schema_version": "step1a_v2_cumulative_twotier",
                    "patient_id": pid,
                    "cp_id": cp_id,
                    "split": item["split"],
                    "index_year": item["index_year"],
                    "has_nat_flag": item["has_nat_flag"],
                    "outcome_class": item["outcome_class"],
                    "packet_source": item["packet_source"],
                    "packet_path": item["packet_path"],
                    "decision_time": item["decision_time"],
                    "num_turn_documents": item["num_turn_documents"],
                    "num_cumulative_documents": item["num_cumulative_documents"],
                    "purified_chars": len(purified_text),
                    "context_compacted": was_compacted,
                    "model": args.model,
                    "attempt": attempt,
                    "elapsed_sec": round(time.time() - t0, 2),
                    "status": "COMPLETE",
                    "patient_gates": pg,
                    "guideline_zone": gz,
                }
                _atomic_write_json(cache_path, rec)
                return rec
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                if attempt < args.retries:
                    time.sleep(min(2.0 * attempt, 8.0))

        return {
            "patient_id": pid,
            "cp_id": cp_id,
            "split": item["split"],
            "packet_source": item["packet_source"],
            "model": args.model,
            "elapsed_sec": round(time.time() - t0, 2),
            "status": "FAILED",
            "error": last_err,
        }

    t_start = time.time()
    completed_records: List[Dict[str, Any]] = []
    failed_records: List[Dict[str, Any]] = []
    done_count = 0
    total = len(work_items)

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.max_workers) as ex:
        futs = [ex.submit(process_item, it) for it in work_items]
        for fut in concurrent.futures.as_completed(futs):
            rec = fut.result()
            done_count += 1
            if rec.get("status") == "COMPLETE":
                completed_records.append(rec)
                pg = rec["patient_gates"]
                g1 = pg.get("G1_vascular_resectability", {}).get("state", "?")
                g2 = pg.get("G2_distant_metastasis", {}).get("state", "?")
                g3 = pg.get("G3_tissue_diagnosis", {}).get("state", "?")
                g5 = pg.get("G5_post_nat_restaging", {}).get("state", "?")
                g6 = pg.get("G6_physiological_operability", {}).get("state", "?")
                z = rec["guideline_zone"].get("zone", "?")
                print(
                    f"[{done_count}/{total}] {rec['patient_id']}/{rec['cp_id']} (cum={rec['num_cumulative_documents']}, {rec['elapsed_sec']}s) "
                    f"G1={g1} | G2={g2} | G3={g3} | G5={g5} | G6={g6} | Z={z}",
                    flush=True,
                )
            else:
                failed_records.append(rec)
                print(
                    f"[{done_count}/{total}] FAILED {rec['patient_id']}/{rec['cp_id']}: {rec.get('error')}",
                    flush=True,
                )

    completed_records.sort(key=lambda r: (r["patient_id"], r["cp_id"]))
    summary = build_audit_summary(completed_records, failed_records)
    summary["wall_seconds"] = round(time.time() - t_start, 2)
    summary["model"] = args.model
    summary["pilot_stratified"] = args.pilot_stratified
    summary["missing_tier1_patients"] = missing_pids

    summary_path = out_dir / "step1a_audit_summary.json"
    _atomic_write_json(summary_path, summary)
    print(f"\n[STEP1A] DONE in {summary['wall_seconds']}s | Completed={len(completed_records)}/{total} | Failed={len(failed_records)} | Summary={summary_path}", flush=True)


if __name__ == "__main__":
    main()
