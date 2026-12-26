#!/usr/bin/env python3
"""Build an expanded N=500 stratified PDAC longitudinal cohort with strict temporal purity.

Splits:
  - DEV_EVOLUTION (2021-2024): 120 patients (moderate NAT enrichment on new additions)
  - VAL_GATE (2021-2024): 100 patients (unbiased stratified random sampling)
  - TEST_HELD_OUT (2021-2024): 140 patients (unbiased stratified random sampling)
  - TEST_TEMPORAL (2025-2026): 140 patients (strict temporal cutoff >=2025, unbiased)

Methodology (STROBE / Nature Medicine compliant two-stage sampling):
  Stage 1 — Objective Eligibility Filtering (pre-specified, outcome-blind):
    - Histologically confirmed PDAC (`诊断依据层 == "病理明确PDAC"`)
    - Zero identity conflict (`身份状态 == "无所检索标识冲突"`)
    - Longitudinal multi-timepoint completeness (`CT检查日期数 >= 2`, `全来源CT正文数 >= 2`, `文书条数 >= 10`)
    - Strict temporal purity: any prior B1+B2+B3 DEV/VAL patients with index_year >= 2025 are
      quarantined (removed from DEV/VAL and NEVER placed in TEST_TEMPORAL) and replaced from
      the unseen 2021-2024 eligible pool.
  Stage 2 — Seed-Fixed Stratified Random Sampling (reproducible, seed=20261223).
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import random
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple


def _to_int(val: Any) -> int:
    try:
        return int(float(val))
    except Exception:
        return 0


def _has_nat_flag(row: Dict[str, str]) -> bool:
    if (row.get("NAT_CRF_ID") or "").strip():
        return True
    v = (row.get("NAT结局整理字段存在") or "").strip().lower()
    return v not in ("", "0", "false", "否", "none", "nan")


def _index_year(row: Dict[str, str]) -> int:
    s = (row.get("首次可定位确认日期") or "").strip()
    if len(s) >= 4 and s[:4].isdigit():
        return int(s[:4])
    return 0


def _stratified_sample(
    pool: List[Dict[str, str]],
    k: int,
    rng: random.Random,
    strata_fn,
    min_nat: int = 0,
) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    """Deterministic stratified random sample of size k; returns (selected, remaining)."""
    if k <= 0:
        return [], list(pool)
    if len(pool) < k:
        raise ValueError(f"Requested {k} samples but pool only has {len(pool)} eligible patients.")

    selected: List[Dict[str, str]] = []
    selected_uids: set[str] = set()

    if min_nat > 0:
        nat_pool = [r for r in pool if _has_nat_flag(r)]
        nat_pool.sort(key=lambda r: r["patient_uid"])
        rng.shuffle(nat_pool)
        nat_take = min(min_nat, len(nat_pool), k)
        for r in nat_pool[:nat_take]:
            selected.append(r)
            selected_uids.add(r["patient_uid"])

    rem_k = k - len(selected)
    rem_pool = [r for r in pool if r["patient_uid"] not in selected_uids]

    if rem_k > 0:
        buckets: Dict[Any, List[Dict[str, str]]] = defaultdict(list)
        for r in rem_pool:
            buckets[strata_fn(r)].append(r)
        for bkey in sorted(buckets.keys()):
            buckets[bkey].sort(key=lambda r: r["patient_uid"])
            rng.shuffle(buckets[bkey])

        total_rem = len(rem_pool)
        quotas: Dict[Any, int] = {}
        remainders: List[Tuple[float, Any]] = []
        assigned = 0
        for bkey in sorted(buckets.keys()):
            exact = rem_k * len(buckets[bkey]) / total_rem
            q = min(len(buckets[bkey]), int(exact))
            quotas[bkey] = q
            assigned += q
            remainders.append((exact - q, bkey))

        remainders.sort(key=lambda x: (-x[0], str(x[1])))
        for _, bkey in remainders:
            if assigned >= rem_k:
                break
            if quotas[bkey] < len(buckets[bkey]):
                quotas[bkey] += 1
                assigned += 1

        for bkey in sorted(buckets.keys()):
            for r in buckets[bkey][: quotas[bkey]]:
                selected.append(r)
                selected_uids.add(r["patient_uid"])

    remaining = [r for r in pool if r["patient_uid"] not in selected_uids]
    assert len(selected) == k
    return selected, remaining


def main() -> None:
    ap = argparse.ArgumentParser(description="Build expanded N=500 strict-temporal stratified PDAC cohort.")
    ap.add_argument("--wide-index", default="/Volumes/CASIA-LUCA/PDAC/PDAC正式宽队列索引.csv")
    ap.add_argument(
        "--existing-outcomes",
        default="private/v30_runs/phase15_devval_expanded_b123/phase15_b123_outcomes.json",
    )
    ap.add_argument("--out-dir", default="private/v30_runs/phase15_expanded_n500")
    ap.add_argument("--seed", type=int, default=20261223)
    ap.add_argument("--target-dev", type=int, default=120)
    ap.add_argument("--target-val", type=int, default=100)
    ap.add_argument("--target-test-heldout", type=int, default=140)
    ap.add_argument("--target-test-temporal", type=int, default=140)
    ap.add_argument("--dev-min-new-nat", type=int, default=20)
    args = ap.parse_args()

    rng = random.Random(args.seed)
    wide_path = Path(args.wide_index)
    existing_path = Path(args.existing_outcomes)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    with open(wide_path, encoding="utf-8-sig") as f:
        wide_rows = list(csv.DictReader(f))
    wide_by_uid = {r["patient_uid"]: r for r in wide_rows}

    # Load existing 218 records; enforce strict temporal cutoff (<2025 vs >=2025)
    existing_data = json.loads(existing_path.read_text(encoding="utf-8"))
    raw_existing_records: List[Dict[str, Any]] = list(existing_data.get("records", []))
    used_uids = {r["patient_uid"] for r in raw_existing_records if r.get("patient_uid")}

    existing_records: List[Dict[str, Any]] = []
    quarantined_existing_2025: List[Dict[str, Any]] = []
    for r in raw_existing_records:
        w = wide_by_uid.get(r.get("patient_uid", ""), {})
        yr = _index_year(w) if w else 0
        if r["split"] in ("DEV_EVOLUTION", "VAL_GATE", "TEST_HELD_OUT") and yr >= 2025:
            quarantined_existing_2025.append({
                "patient_id": r.get("patient_id"),
                "patient_uid": r.get("patient_uid"),
                "prior_split": r.get("split"),
                "index_year": yr,
                "reason": "STRICT_TEMPORAL_CUTOFF_QUARANTINE_EXPOSED_2025_PLUS",
            })
            continue
        existing_records.append(r)

    existing_split_counts = Counter(r["split"] for r in existing_records)

    max_num = 0
    for r in raw_existing_records:
        pid = str(r.get("patient_id", ""))
        if pid.startswith("P15-") and pid[4:].isdigit():
            max_num = max(max_num, int(pid[4:]))

    # Stage 1: Objective eligibility filtering (outcome-blind)
    unused = [r for r in wide_rows if r["patient_uid"] not in used_uids]
    path_ok = [
        r for r in unused
        if r.get("诊断依据层") == "病理明确PDAC" and r.get("身份状态") == "无所检索标识冲突"
    ]
    eligible = [
        r for r in path_ok
        if _to_int(r.get("CT检查日期数")) >= 2
        and _to_int(r.get("全来源CT正文数")) >= 2
        and _to_int(r.get("文书条数")) >= 10
    ]

    pool_2021_2024 = [r for r in eligible if 2021 <= _index_year(r) <= 2024]
    pool_2025_plus = [r for r in eligible if _index_year(r) >= 2025]

    need_dev = max(0, args.target_dev - existing_split_counts["DEV_EVOLUTION"])
    need_val = max(0, args.target_val - existing_split_counts["VAL_GATE"])
    need_test_ho = max(0, args.target_test_heldout - existing_split_counts["TEST_HELD_OUT"])
    need_test_temp = max(0, args.target_test_temporal - existing_split_counts["TEST_TEMPORAL"])

    strata_fn = lambda r: (_index_year(r), _has_nat_flag(r))

    # Stage 2: Seed-fixed stratified random sampling
    add_test_ho, rem_2124 = _stratified_sample(pool_2021_2024, need_test_ho, rng, strata_fn, min_nat=0)
    add_val, rem_2124 = _stratified_sample(rem_2124, need_val, rng, strata_fn, min_nat=0)
    add_dev, _ = _stratified_sample(rem_2124, need_dev, rng, strata_fn, min_nat=args.dev_min_new_nat)
    add_test_temp, _ = _stratified_sample(pool_2025_plus, need_test_temp, rng, strata_fn, min_nat=0)

    all_records: List[Dict[str, Any]] = []
    for r in existing_records:
        rec = dict(r)
        rec["cohort_wave"] = "EXISTING_B123"
        w = wide_by_uid.get(rec.get("patient_uid", ""), {})
        rec["index_year"] = _index_year(w) if w else None
        rec["has_nat_flag"] = _has_nat_flag(w) if w else None
        rec["ct_date_count"] = _to_int(w.get("CT检查日期数")) if w else None
        rec["doc_count"] = _to_int(w.get("文书条数")) if w else None
        all_records.append(rec)

    def _append_new(rows: List[Dict[str, str]], split: str) -> None:
        nonlocal max_num
        for r in rows:
            max_num += 1
            all_records.append({
                "patient_id": f"P15-{max_num:03d}",
                "patient_uid": r["patient_uid"],
                "source_patient_id": r["患者编号"],
                "split": split,
                "cohort_wave": "EXPANDED_N500_STAGE2",
                "subcohort_track": "ENRICHED_NAT_CONVERSION" if _has_nat_flag(r) else "REPRESENTATIVE_LONGITUDINAL",
                "index_year": _index_year(r),
                "has_nat_flag": _has_nat_flag(r),
                "ct_date_count": _to_int(r.get("CT检查日期数")),
                "ct_report_count": _to_int(r.get("全来源CT正文数")),
                "doc_count": _to_int(r.get("文书条数")),
                "batch_id": r.get("batch_id"),
                "packet_relpath": r.get("数据包相对路径"),
                "outcome_class": "OUTCOME_MISSING",
                "clinician_verified": False,
            })

    _append_new(add_dev, "DEV_EVOLUTION")
    _append_new(add_val, "VAL_GATE")
    _append_new(add_test_ho, "TEST_HELD_OUT")
    _append_new(add_test_temp, "TEST_TEMPORAL")

    # Strict anti-leakage & strict 100% temporal purity assertions
    by_split: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in all_records:
        by_split[r["split"]].append(r)

    split_names = ["DEV_EVOLUTION", "VAL_GATE", "TEST_HELD_OUT", "TEST_TEMPORAL"]
    uid_sets = {s: {r["patient_uid"] for r in by_split[s]} for s in split_names}
    quarantined_uids = {q["patient_uid"] for q in quarantined_existing_2025}
    for i in range(len(split_names)):
        assert not (uid_sets[split_names[i]] & quarantined_uids), f"Quarantined UID leaked into {split_names[i]}"
        for j in range(i + 1, len(split_names)):
            overlap = uid_sets[split_names[i]] & uid_sets[split_names[j]]
            assert not overlap, f"LEAKAGE between {split_names[i]} and {split_names[j]}: {overlap}"

    for s in ("DEV_EVOLUTION", "VAL_GATE", "TEST_HELD_OUT"):
        for r in by_split[s]:
            assert 2021 <= (r["index_year"] or 0) <= 2024, f"Temporal purity violation in {s}: {r}"
    for r in by_split["TEST_TEMPORAL"]:
        assert (r["index_year"] or 0) >= 2025, f"Temporal purity violation in TEST_TEMPORAL: {r}"

    split_summary = {}
    for s in split_names:
        recs = by_split[s]
        years = Counter(r.get("index_year") for r in recs)
        nat_n = sum(1 for r in recs if r.get("has_nat_flag"))
        ct3_n = sum(1 for r in recs if (r.get("ct_date_count") or 0) >= 3)
        split_summary[s] = {
            "total": len(recs),
            "existing_b123": sum(1 for r in recs if r["cohort_wave"] == "EXISTING_B123"),
            "new_added": sum(1 for r in recs if r["cohort_wave"] == "EXPANDED_N500_STAGE2"),
            "nat_count": nat_n,
            "nat_pct": round(100.0 * nat_n / len(recs), 1) if recs else 0.0,
            "ct_dates_ge3_count": ct3_n,
            "year_distribution": dict(sorted((str(k), v) for k, v in years.items())),
        }

    payload = {
        "schema_version": "v3.0.expanded_n500_strict_temporal",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "sampling_seed": args.seed,
        "temporal_cutoff_year": 2025,
        "quarantined_prior_2025_records": quarantined_existing_2025,
        "eligibility_funnel": {
            "wide_cohort_total": len(wide_rows),
            "existing_b123_preserved": len(existing_records),
            "existing_b123_quarantined_2025_plus": len(quarantined_existing_2025),
            "unused_pool": len(unused),
            "path_confirmed_no_conflict": len(path_ok),
            "eligible_longitudinal_pool": len(eligible),
            "eligible_2021_2024": len(pool_2021_2024),
            "eligible_2025_plus": len(pool_2025_plus),
        },
        "patient_count": len(all_records),
        "split_summary": split_summary,
        "records": all_records,
    }
    raw_bytes = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    payload["manifest_sha256"] = hashlib.sha256(raw_bytes).hexdigest()

    out_json = out_dir / "phase15_n500_manifest.json"
    out_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"=== STRICT-TEMPORAL EXPANDED N={len(all_records)} COHORT BUILT (seed={args.seed}) ===")
    print(f"Quarantined prior 2025+ DEV/VAL patients: {len(quarantined_existing_2025)}")
    for q in quarantined_existing_2025:
        print(f"  [QUARANTINED] {q['patient_id']} (prior={q['prior_split']}, year={q['index_year']})")
    print("Eligibility Funnel:", json.dumps(payload["eligibility_funnel"], ensure_ascii=False))
    print("\nSplit Distribution (100% Temporal Purity Verified):")
    for s in split_names:
        st = split_summary[s]
        print(
            f"  {s:<15} total={st['total']:>3} (old={st['existing_b123']:>2}, new={st['new_added']:>2}) | "
            f"NAT={st['nat_count']:>2} ({st['nat_pct']:>4.1f}%) | CT>=3={st['ct_dates_ge3_count']:>3} | "
            f"years={st['year_distribution']}"
        )
    print(f"\nSaved manifest -> {out_json}")
    print(f"SHA256: {payload['manifest_sha256']}")


if __name__ == "__main__":
    main()
