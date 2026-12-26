"""Build reproducible CONSORT & Episode Harness Yield Ledger for Phase 1.5 N=500.

Audits all on-disk Tier-1 LLM Episode Harness artifacts across:
  - Batch 1-2 (`phase15_n160_harness_packets`)
  - Batch 3 (`phase15_batch3_harness_60`)
  - Stage 2 Pass 1 / Retry 1 / Retry 2 (`phase15_n500_harness_290*`)
  - N=500 Manifest (`phase15_n500_manifest.json`) & 4-subcohort split coverage

Outputs:
  private/v30_runs/phase15_expanded_n500/consort_ledger.json
"""

from __future__ import annotations

import collections
import datetime
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.cohort_construction.track_b_observable.v30.run_n500_step1a import (
    resolve_tier1_packet,
)


def _count_valid_packets(packets_dir: Path) -> List[str]:
    if not packets_dir.is_dir():
        return []
    pids = []
    for p in sorted(packets_dir.iterdir()):
        if p.is_dir() and (p / "packet.json").is_file():
            pids.append(p.name)
    return pids


def _load_json_if_exists(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _inspect_stage2_failure_detail(pid: str) -> Dict[str, Any]:
    """Extract verified failure root cause from Stage 2 / Retry logs & summary files."""
    candidates = [
        REPO_ROOT / "private/v30_runs/phase15_n500_harness_290_retry2/packets" / pid / "harness_summary.json",
        REPO_ROOT / "private/v30_runs/phase15_n500_harness_290_retry1/packets" / pid / "harness_summary.json",
        REPO_ROOT / "private/v30_runs/phase15_n500_harness_290/packets" / pid / "harness_summary.json",
        REPO_ROOT / "private/v30_runs/phase15_n500_harness_290_retry2/run_summary.json",
        REPO_ROOT / "private/v30_runs/phase15_n500_harness_290_retry1/run_summary.json",
        REPO_ROOT / "private/v30_runs/phase15_n500_harness_290/run_summary.json",
        REPO_ROOT / "private/v30_runs/phase15_n160_harness_packets/run_summary.json",
        REPO_ROOT / "private/v30_runs/phase15_batch3_harness_60/run_summary.json",
    ]
    for c in candidates:
        data = _load_json_if_exists(c)
        if not isinstance(data, dict):
            continue
        if c.name == "harness_summary.json":
            return {
                "source_file": str(c.relative_to(REPO_ROOT)),
                "status": data.get("status"),
                "error": data.get("error") or data.get("failure_reason"),
                "calls": data.get("llm_calls") or data.get("total_calls"),
                "tokens": data.get("total_tokens"),
                "elapsed_seconds": data.get("elapsed_seconds"),
            }
        # Search inside run_summary lists/dicts
        for key in ("failed", "failures", "errors", "patients", "results"):
            val = data.get(key)
            if isinstance(val, list):
                for item in val:
                    if isinstance(item, dict) and item.get("patient_id") == pid:
                        return {
                            "source_file": str(c.relative_to(REPO_ROOT)),
                            "status": item.get("status"),
                            "error": item.get("error") or item.get("failure_reason") or item.get("reason"),
                            "calls": item.get("llm_calls") or item.get("total_calls"),
                            "tokens": item.get("total_tokens"),
                            "elapsed_seconds": item.get("elapsed_seconds"),
                        }
            elif isinstance(val, dict) and pid in val:
                item = val[pid]
                if isinstance(item, dict):
                    return {
                        "source_file": str(c.relative_to(REPO_ROOT)),
                        "status": item.get("status"),
                        "error": item.get("error") or item.get("failure_reason") or item.get("reason"),
                    }
    return {"source_file": None, "status": "MISSING_TIER1_PACKET", "error": "No valid Tier-1 packet.json found"}


def main() -> None:
    manifest_path = REPO_ROOT / "private/v30_runs/phase15_expanded_n500/phase15_n500_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    records: List[Dict[str, Any]] = manifest["records"]

    # 1. Wave-level Tier-1 Episode Harness yields (audited directly from disk)
    b12_pids = _count_valid_packets(REPO_ROOT / "private/v30_runs/phase15_n160_harness_packets/packets")
    b3_pids = _count_valid_packets(REPO_ROOT / "private/v30_runs/phase15_batch3_harness_60/packets")
    s2_pass1_pids = _count_valid_packets(REPO_ROOT / "private/v30_runs/phase15_n500_harness_290/packets")
    s2_retry1_pids = _count_valid_packets(REPO_ROOT / "private/v30_runs/phase15_n500_harness_290_retry1/packets")
    s2_retry2_pids = _count_valid_packets(REPO_ROOT / "private/v30_runs/phase15_n500_harness_290_retry2/packets")
    s2_combined = sorted(set(s2_pass1_pids) | set(s2_retry1_pids) | set(s2_retry2_pids))

    # 2. Manifest-level resolution & 4-subcohort breakdown
    split_stats: Dict[str, Dict[str, Any]] = {}
    source_counts = collections.Counter()
    excluded_cases: List[Dict[str, Any]] = []
    total_cps = 0
    total_tier1 = 0

    for r in records:
        pid = r["patient_id"]
        sp = r["split"]
        yr = int(r.get("index_year", 0))
        st = split_stats.setdefault(
            sp,
            {
                "manifest_patients": 0,
                "tier1_ready_patients": 0,
                "excluded_patients": 0,
                "tier1_yield_rate": 0.0,
                "total_checkpoints": 0,
                "nat_exposed_tier1": 0,
                "min_index_year": 9999,
                "max_index_year": 0,
                "excluded_patient_ids": [],
            },
        )
        st["manifest_patients"] += 1
        if yr:
            st["min_index_year"] = min(st["min_index_year"], yr)
            st["max_index_year"] = max(st["max_index_year"], yr)

        hit = resolve_tier1_packet(pid)
        if hit is not None:
            src_name, pkt_path = hit
            pkt = json.loads(pkt_path.read_text(encoding="utf-8"))
            n_cps = len(pkt.get("turns", []))
            st["tier1_ready_patients"] += 1
            st["total_checkpoints"] += n_cps
            if r.get("has_nat_flag"):
                st["nat_exposed_tier1"] += 1
            source_counts[src_name] += 1
            total_cps += n_cps
            total_tier1 += 1
        else:
            st["excluded_patients"] += 1
            st["excluded_patient_ids"].append(pid)
            fail_detail = _inspect_stage2_failure_detail(pid)
            excluded_cases.append({
                "patient_id": pid,
                "split": sp,
                "cohort_wave": r.get("cohort_wave"),
                "index_year": yr,
                "doc_count": r.get("doc_count"),
                "ct_date_count": r.get("ct_date_count"),
                "has_nat_flag": bool(r.get("has_nat_flag", False)),
                "outcome_class": r.get("outcome_class"),
                "failure_audit": fail_detail,
            })

    for sp, st in split_stats.items():
        st["tier1_yield_rate"] = round(st["tier1_ready_patients"] / st["manifest_patients"], 4) if st["manifest_patients"] else 0.0
        st["mean_cps_per_patient"] = round(st["total_checkpoints"] / st["tier1_ready_patients"], 2) if st["tier1_ready_patients"] else 0.0

    ledger = {
        "schema_version": "consort_ledger_v1",
        "generated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "manifest_path": str(manifest_path.relative_to(REPO_ROOT)),
        "manifest_sha256": manifest.get("manifest_sha256"),
        "temporal_cutoff_year": manifest.get("temporal_cutoff_year"),
        "sampling_seed": manifest.get("sampling_seed"),
        "eligibility_funnel": manifest.get("eligibility_funnel"),
        "episode_harness_wave_yields": {
            "batch_1_2_n160": {
                "attempted": 160,
                "succeeded": len(b12_pids),
                "yield_rate": round(len(b12_pids) / 160, 4),
                "packet_dir": "private/v30_runs/phase15_n160_harness_packets/packets",
            },
            "batch_3_n60": {
                "attempted": 59,
                "pre_excluded_outliers": ["P15-170"],
                "succeeded": len(b3_pids),
                "yield_rate_of_attempted": round(len(b3_pids) / 59, 4),
                "packet_dir": "private/v30_runs/phase15_batch3_harness_60/packets",
            },
            "stage_2_n290": {
                "attempted": 290,
                "pass1_succeeded": len(s2_pass1_pids),
                "pass1_yield_rate": round(len(s2_pass1_pids) / 290, 4),
                "retry1_added": len(set(s2_retry1_pids) - set(s2_pass1_pids)),
                "retry2_added": len(set(s2_retry2_pids) - set(s2_pass1_pids) - set(s2_retry1_pids)),
                "combined_succeeded": len(s2_combined),
                "combined_yield_rate": round(len(s2_combined) / 290, 4),
            },
        },
        "n500_manifest_tier1_summary": {
            "manifest_total_patients": len(records),
            "tier1_ready_patients": total_tier1,
            "excluded_patients": len(excluded_cases),
            "overall_tier1_yield_rate": round(total_tier1 / len(records), 4) if records else 0.0,
            "total_tier1_checkpoints": total_cps,
            "mean_cps_per_patient": round(total_cps / total_tier1, 2) if total_tier1 else 0.0,
            "packet_source_breakdown": dict(source_counts),
        },
        "subcohort_breakdown": split_stats,
        "excluded_cases_audit": excluded_cases,
    }

    out_path = REPO_ROOT / "private/v30_runs/phase15_expanded_n500/consort_ledger.json"
    out_path.write_text(json.dumps(ledger, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[CONSORT] Wrote {out_path}")
    print(json.dumps(ledger["n500_manifest_tier1_summary"], ensure_ascii=False, indent=2))
    print(json.dumps(ledger["episode_harness_wave_yields"], ensure_ascii=False, indent=2))
    print("Excluded cases:", [c["patient_id"] for c in excluded_cases])


if __name__ == "__main__":
    main()
