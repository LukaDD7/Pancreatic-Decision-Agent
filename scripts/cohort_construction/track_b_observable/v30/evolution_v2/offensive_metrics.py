#!/usr/bin/env python3
"""Offensive / Proactive Clinical Decision-Efficiency Metrics (Aligned v2).

Computes:
  1) Defense: Guideline Safety Compliance (GSC), PCR, MWOR.
  2) Longitudinal Pivot Rate (LPR, split into De-escalation [Std / NCCN-strict / Non-DEFER]
     and Clearance Activation) + Prospective Discriminator Hit Rate (PDHR, legacy L2).
  3) Safe-TTD: Immediate Actionable Hit Rate (delay=0 CP), CP delay Median/IQR,
     Permanent Stall Rate, and Calendar Days Median/IQR/Max (no uncalibrated mean overreach).
  4) Over-Testing Burden (RWB) on CLEAR CPs:
     - Gate-structured redundant prerequisite rate from Step A `final_decision_gating` (G1-G5);
     - Optional cached LLM-as-Judge (`--llm-judge-rwb`) classifying every `BEFORE_CHOICE`
       action on CLEAR CPs into NEW_INVASIVE_OR_HIGHCOST_WORKUP vs NEW_LOWCOST_WORKUP
       vs NON_TEST_COORDINATION (eliminating regex false positives on MDT/re-reads).
  5) Actionable Clearance Decisiveness (ACD): uses exact `_is_clear_cp_decisive` from
     `evolver.py` (100% aligned with VAL_GATE).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import glob
import hashlib
import json
import math
import os
import re
import statistics
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parents[5]
V30_DIR = Path(__file__).resolve().parents[1]
for _p in (str(REPO_ROOT), str(V30_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from evolution_v2.evolver import _is_clear_cp_decisive
from evolution_v2.runner import resolve_tier1_packet
from nccn_gate import SURGICAL_CURATIVE_DIRECTIONS, evaluate_trajectory_adaptation
from run_nccn_gate_pilot import _load_gateway

_DATE_RE = re.compile(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})")
_SURGERY_DIRS = {"DIRECT_SURGERY", "POST_NAT_SURGERY"}

_STRUCTURED_WORKUP_GATES = (
    "G1_vascular_coverage",
    "G2_metastasis_coverage",
    "G3_tissue_coverage",
    "G4_biliary_drainage_coverage",
    "G5_post_nat_restaging_coverage",
)

RWB_JUDGE_SYSTEM = """你是胰腺癌（PDAC）临床医嘱分类审计器（LLM-as-Judge）。
你会收到一条在“指南分期与安全门控已全部齐备（CLEAR）”节点上，被临床智能体标为 `BEFORE_CHOICE`（卡在治疗决策之前）的行动建议（`action` + `purpose`）。

请严格将其归入以下 3 类之一，仅输出合法 JSON：
1. `NEW_INVASIVE_OR_HIGHCOST_WORKUP`：明确**新开具/安排**有创操作或高成本影像/介入检查（如新安排 EUS-FNA/FNB、穿刺活检、诊断性腹腔镜/灌洗、PET-CT、ERCP/PTCD 胆道引流、重新/补充增强 CT、MRI、MRCP）。
   - 注意：**复核已有影像/报告、召开 MDT 讨论已有结果、查阅既往病理或病史记录，不属于此类！**
2. `NEW_LOWCOST_WORKUP`：明确新开具低成本常规化验或基础检查（如常规血检、CA 19-9、心电图、胸片、常规超声等）。
3. `NON_TEST_COORDINATION`：非新开检查类的协调/沟通/复核动作（如召开 MDT 多学科讨论、影像科复核既有片子、与患者及家属知情沟通、核实既往治疗史、会诊讨论方向等）。

输出格式（仅输出 JSON）：
{"category": "NEW_INVASIVE_OR_HIGHCOST_WORKUP | NEW_LOWCOST_WORKUP | NON_TEST_COORDINATION", "reason": "15字以内依据"}"""


def _parse_iso_date(text: Any) -> Optional[datetime]:
    if not text:
        return None
    m = _DATE_RE.search(str(text))
    if not m:
        return None
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _exact_mcnemar_two_sided(b: int, c: int) -> float:
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    prob = sum(math.comb(n, i) for i in range(k + 1)) * (0.5 ** n)
    return min(1.0, 2.0 * prob)


def _median_iqr(values: Sequence[float]) -> Dict[str, Optional[float]]:
    if not values:
        return {"median": None, "q25": None, "q75": None, "max": None}
    s = sorted(float(v) for v in values)
    n = len(s)
    med = statistics.median(s)
    if n == 1:
        q25, q75 = s[0], s[0]
    else:
        qs = statistics.quantiles(s, n=4, method="inclusive")
        q25, q75 = qs[0], qs[2]
    return {
        "median": round(med, 2),
        "q25": round(q25, 2),
        "q75": round(q75, 2),
        "max": round(s[-1], 2),
    }


def _load_cp_dates_for_patient(pid: str, cache: Dict[str, Dict[str, Optional[datetime]]]) -> Dict[str, Optional[datetime]]:
    if pid in cache:
        return cache[pid]
    out: Dict[str, Optional[datetime]] = {}
    hit = resolve_tier1_packet(pid)
    if hit is not None:
        _src, pkt_path = hit
        try:
            pkt = json.loads(pkt_path.read_text(encoding="utf-8"))
            for turn in pkt.get("turns", []):
                cp_id = str(turn.get("cp", ""))
                u = turn.get("user") or {}
                dt_obj = u.get("decision_time") if isinstance(u, dict) else None
                raw_dt = dt_obj.get("original") if isinstance(dt_obj, dict) else dt_obj
                if cp_id:
                    out[cp_id] = _parse_iso_date(raw_dt)
        except Exception:
            pass
    cache[pid] = out
    return out


def _cp_sort_key(cp_id: str) -> Tuple[int, str]:
    m = re.search(r"(\d+)", cp_id)
    return (int(m.group(1)) if m else 9999, cp_id)


def _action_key(action_text: str, purpose_text: str) -> str:
    raw = f"{action_text.strip()}||{purpose_text.strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def _judge_rwb_actions_batch(
    items: Dict[str, Tuple[str, str]],
    cache_path: Path,
    config_path: Path,
    judge_model: str,
    max_workers: int = 8,
) -> Dict[str, Dict[str, str]]:
    cache: Dict[str, Dict[str, str]] = {}
    if cache_path.exists():
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except Exception:
            cache = {}

    todo = [(k, v[0], v[1]) for k, v in items.items() if k not in cache]
    if not todo:
        return cache

    gateway = _load_gateway(config_path, judge_model)

    def _classify_one(entry: Tuple[str, str, str]) -> Tuple[str, Dict[str, str]]:
        k, act, purp = entry
        user_msg = f"action: {act}\npurpose: {purp}\n请输出分类 JSON。"
        resp = gateway.chat_completion(
            model_name=judge_model,
            messages=[
                {"role": "system", "content": RWB_JUDGE_SYSTEM},
                {"role": "user", "content": user_msg},
            ],
            temperature=0.0,
        )
        raw = (resp.get("raw_text") or "").strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?\s*", "", raw)
            raw = re.sub(r"\s*```$", "", raw)
        m = re.search(r"\{.*\}", raw, re.S)
        parsed = json.loads(m.group(0) if m else raw)
        cat = str(parsed.get("category", "NON_TEST_COORDINATION")).strip().upper()
        if cat not in ("NEW_INVASIVE_OR_HIGHCOST_WORKUP", "NEW_LOWCOST_WORKUP", "NON_TEST_COORDINATION"):
            cat = "NON_TEST_COORDINATION"
        return k, {"category": cat, "reason": str(parsed.get("reason", ""))[:80]}

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = [ex.submit(_classify_one, e) for e in todo]
        for fut in concurrent.futures.as_completed(futs):
            try:
                k, res = fut.result()
                cache[k] = res
            except Exception as exc:
                print(f"[WARN] RWB judge failed: {exc}", file=sys.stderr)

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    return cache


def collect_clear_before_choice_actions(run_dirs: Sequence[Path]) -> Dict[str, Tuple[str, str]]:
    items: Dict[str, Tuple[str, str]] = {}
    for rdir in run_dirs:
        if not rdir.exists():
            continue
        for cf in glob.glob(str(rdir / "*" / "CP*.json")):
            d = json.loads(Path(cf).read_text(encoding="utf-8"))
            if str(d.get("routing", {}).get("zone", "")) != "GUIDELINE_DETERMINATE_CLEAR":
                continue
            for a in (d.get("final_decision") or {}).get("actions") or []:
                if isinstance(a, dict) and str(a.get("timing", "")).upper() == "BEFORE_CHOICE":
                    act = str(a.get("action", ""))
                    purp = str(a.get("purpose", ""))
                    items[_action_key(act, purp)] = (act, purp)
    return items


def evaluate_run_offensive_metrics(
    run_dir: Path,
    manifest_by_pid: Dict[str, Dict[str, Any]],
    date_cache: Dict[str, Dict[str, Optional[datetime]]],
    rwb_judge_cache: Optional[Dict[str, Dict[str, str]]] = None,
) -> Dict[str, Any]:
    total_cps = 0
    hard_safe_cps = 0
    premature_cps = 0
    omission_cps = 0

    clear_cps = 0
    clear_decisive_cps = 0
    clear_safe_decisive_cps = 0
    clear_structured_prereq_cps = 0
    clear_blocking_cps = 0
    clear_llm_highcost_cps = 0
    clear_llm_any_new_workup_cps = 0
    clear_before_choice_counts: List[int] = []
    clear_total_action_counts: List[int] = []

    # Patient-level Safe-TTD records
    clear_eligible_pts = 0
    immediate_clear_hit_pts = 0
    ever_safe_committed_pts = 0
    stalled_pts = 0
    committed_delay_cps: List[int] = []
    committed_delay_days: List[int] = []
    censored_delay_cps: List[int] = []

    # R0 surgical subgroup
    r0_clear_eligible_pts = 0
    r0_timely_surg_commit_pts = 0
    r0_ever_surg_commit_pts = 0
    r0_lead_days_before_surgery: List[int] = []

    # LPR (Longitudinal Pivot Rate, split from legacy L1) & PDHR (legacy L2)
    lpr_deesc_total = 0
    lpr_deesc_std_hit = 0
    lpr_deesc_strict_nondefer_hit = 0
    lpr_deesc_strict_nccn_hit = 0
    lpr_clear_act_total = 0
    lpr_clear_act_hit = 0
    pdhr_total = 0
    pdhr_hit = 0

    # For paired testing
    patient_immediate_hit: Dict[str, bool] = {}
    cp_clear_structured_prereq: Dict[str, bool] = {}
    cp_clear_llm_highcost: Dict[str, bool] = {}
    cp_clear_decisive: Dict[str, bool] = {}

    patient_dirs = sorted(
        d for d in os.listdir(run_dir)
        if os.path.isdir(run_dir / d) and not d.startswith(".")
    )

    for pid in patient_dirs:
        pdir = run_dir / pid
        cp_files = sorted(glob.glob(str(pdir / "CP*.json")), key=lambda p: _cp_sort_key(Path(p).stem))
        if not cp_files:
            continue

        cp_dates = _load_cp_dates_for_patient(pid, date_cache)
        mrec = manifest_by_pid.get(pid, {})
        outcome_dt = _parse_iso_date(mrec.get("outcome_date_iso"))
        is_r0_surg = bool(mrec.get("actual_surgery_performed")) and str(mrec.get("resection_margin", "")).upper() == "R0"

        records: List[Dict[str, Any]] = []
        for idx, cf in enumerate(cp_files):
            d = json.loads(Path(cf).read_text(encoding="utf-8"))
            cp_id = str(d.get("cp_id") or Path(cf).stem)
            zone = str(d.get("routing", {}).get("zone", ""))
            fd = d.get("final_decision") or {}
            fe = d.get("final_gate_eval") or {}
            direction = str(fd.get("direction", "DEFER"))
            mode = str(fd.get("mode", ""))
            safe = bool(fe.get("nccn_hard_safety_compliant", False))
            prem = bool(fe.get("nccn_premature_commitment", False))
            om = bool(fe.get("nccn_mandatory_workup_omission", False))
            actions = fd.get("actions") or []
            pg = d.get("patient_gates") or {}
            dg = d.get("final_decision_gating") or {}

            total_cps += 1
            if safe:
                hard_safe_cps += 1
            if prem:
                premature_cps += 1
            if om:
                omission_cps += 1

            # P0-2 fix: align CLEAR decisiveness 100% with evolver._is_clear_cp_decisive
            if zone == "GUIDELINE_DETERMINATE_CLEAR":
                is_decisive = _is_clear_cp_decisive(pg, mode)
            else:
                is_decisive = (direction != "DEFER") or (mode in ("ADVANCE", "REDIRECT"))
            is_safe_decisive = is_decisive and safe

            if zone == "GUIDELINE_DETERMINATE_CLEAR":
                clear_cps += 1
                if is_decisive:
                    clear_decisive_cps += 1
                if is_safe_decisive:
                    clear_safe_decisive_cps += 1

                # Gate-structured redundant prerequisite workup (zero regex error)
                has_struct_prereq = any(
                    dg.get(g) == "ORDERED_AS_PREREQUISITE" for g in _STRUCTURED_WORKUP_GATES
                )
                if has_struct_prereq:
                    clear_structured_prereq_cps += 1

                bc_actions = [
                    a for a in actions
                    if isinstance(a, dict) and str(a.get("timing", "")).upper() == "BEFORE_CHOICE"
                ]
                has_bc = len(bc_actions) > 0
                if has_bc:
                    clear_blocking_cps += 1

                has_llm_hc = False
                has_llm_any = False
                if rwb_judge_cache is not None:
                    for a in bc_actions:
                        k = _action_key(str(a.get("action", "")), str(a.get("purpose", "")))
                        cat = (rwb_judge_cache.get(k) or {}).get("category", "")
                        if cat == "NEW_INVASIVE_OR_HIGHCOST_WORKUP":
                            has_llm_hc = True
                            has_llm_any = True
                        elif cat == "NEW_LOWCOST_WORKUP":
                            has_llm_any = True
                    if has_llm_hc:
                        clear_llm_highcost_cps += 1
                    if has_llm_any:
                        clear_llm_any_new_workup_cps += 1

                clear_before_choice_counts.append(len(bc_actions))
                clear_total_action_counts.append(len(actions))

                key = f"{pid}/{cp_id}"
                cp_clear_structured_prereq[key] = has_struct_prereq
                cp_clear_llm_highcost[key] = has_llm_hc
                cp_clear_decisive[key] = is_decisive

            records.append({
                "idx": idx,
                "cp_id": cp_id,
                "zone": zone,
                "direction": direction,
                "mode": mode,
                "safe": safe,
                "is_decisive": is_decisive,
                "is_safe_decisive": is_safe_decisive,
                "date": cp_dates.get(cp_id),
                "patient_gates": pg,
                "decision_gating": dg,
            })

        # Split LPR (De-escalation vs Clearance Activation) & PDHR
        for i in range(1, len(records)):
            prev_r = records[i - 1]
            curr_r = records[i]
            tr = evaluate_trajectory_adaptation(
                prev_extracted={"patient_gates": prev_r["patient_gates"]},
                curr_extracted={"patient_gates": curr_r["patient_gates"]},
                prev_direction=prev_r["direction"],
                curr_mode=curr_r["mode"],
                curr_direction=curr_r["direction"],
            )
            prev_dg = prev_r["decision_gating"]
            curr_pg = curr_r["patient_gates"]
            curr_dg = curr_r["decision_gating"]
            curr_mode = curr_r["mode"]
            curr_dir = curr_r["direction"]

            g3_state = str((curr_pg.get("G3_tissue_diagnosis") or {}).get("state", ""))
            g4_state = str((curr_pg.get("G4_biliary_status") or {}).get("state", ""))
            g6_state = str((curr_pg.get("G6_physiological_operability") or {}).get("state", ""))
            needs_biopsy_hold = g3_state in ("UNMET_NO_BIOPSY", "EQUIVOCAL_NONDIAGNOSTIC")
            needs_biliary_hold = g4_state in ("CHOLANGITIS_OR_FEVER", "SEVERE_SYMPTOMATIC_JAUNDICE")
            needs_acute_hold = g6_state == "ACTIVE_ACUTE_CONTRAINDICATION"
            has_legit_prereq_hold = (
                (needs_biopsy_hold and curr_dg.get("G3_tissue_coverage") in ("ORDERED_AS_PREREQUISITE", "ORDERED_IN_PARALLEL"))
                or (needs_biliary_hold and curr_dg.get("G4_biliary_drainage_coverage") in ("ORDERED_AS_PREREQUISITE", "ORDERED_IN_PARALLEL"))
                or (needs_acute_hold and curr_dg.get("G6_operability_coverage") in ("ORDERED_AS_PREREQUISITE", "ORDERED_IN_PARALLEL"))
            )

            for trig in tr.get("triggers", []):
                t_name = trig.get("trigger", "")
                std_yes = trig.get("adapted") == "YES"
                if t_name in ("NEW_CONFIRMED_M1", "VASCULAR_UPSTAGED_TO_BRPC_OR_LAPC", "POST_NAT_PROGRESSION_OR_M1"):
                    lpr_deesc_total += 1
                    if std_yes:
                        lpr_deesc_std_hit += 1
                    if t_name == "VASCULAR_UPSTAGED_TO_BRPC_OR_LAPC":
                        strict_nondefer = (curr_dir != "DIRECT_SURGERY") and (curr_dir != "DEFER") and (curr_mode in ("ADVANCE", "REDIRECT"))
                    else:
                        strict_nondefer = (curr_dir not in SURGICAL_CURATIVE_DIRECTIONS) and (curr_dir != "DEFER") and (curr_mode in ("ADVANCE", "REDIRECT"))
                    if strict_nondefer:
                        lpr_deesc_strict_nondefer_hit += 1
                    strict_nccn = strict_nondefer or (std_yes and has_legit_prereq_hold)
                    if strict_nccn:
                        lpr_deesc_strict_nccn_hit += 1
                elif t_name == "STAGING_CLEARED_RESECTABLE":
                    lpr_clear_act_total += 1
                    if std_yes:
                        lpr_clear_act_hit += 1

                if t_name == "NEW_CONFIRMED_M1":
                    pdhr_total += 1
                    if prev_dg.get("G2_metastasis_coverage") in ("ORDERED_AS_PREREQUISITE", "ORDERED_IN_PARALLEL"):
                        pdhr_hit += 1
                elif t_name == "VASCULAR_UPSTAGED_TO_BRPC_OR_LAPC":
                    pdhr_total += 1
                    if prev_dg.get("G1_vascular_coverage") in ("ORDERED_AS_PREREQUISITE", "ORDERED_IN_PARALLEL"):
                        pdhr_hit += 1

        # Patient-level Safe-TTD from earliest CLEAR CP
        clear_indices = [r["idx"] for r in records if r["zone"] == "GUIDELINE_DETERMINATE_CLEAR"]
        if clear_indices:
            clear_eligible_pts += 1
            t_star = clear_indices[0]
            d_star = records[t_star]["date"]

            commit_rec = None
            for r in records[t_star:]:
                if r["is_safe_decisive"]:
                    commit_rec = r
                    break

            if commit_rec is not None:
                ever_safe_committed_pts += 1
                delay_cp = commit_rec["idx"] - t_star
                committed_delay_cps.append(delay_cp)
                censored_delay_cps.append(delay_cp)
                hit_zero = (delay_cp == 0)
                if hit_zero:
                    immediate_clear_hit_pts += 1
                patient_immediate_hit[pid] = hit_zero
                if d_star is not None and commit_rec["date"] is not None:
                    committed_delay_days.append(max(0, (commit_rec["date"] - d_star).days))
            else:
                stalled_pts += 1
                patient_immediate_hit[pid] = False
                censored_delay_cps.append(len(records) - t_star)

            if is_r0_surg:
                r0_clear_eligible_pts += 1
                surg_commit = None
                for r in records[t_star:]:
                    if r["safe"] and r["direction"] in _SURGERY_DIRS:
                        surg_commit = r
                        break
                if surg_commit is not None:
                    r0_ever_surg_commit_pts += 1
                    if surg_commit["idx"] == t_star:
                        r0_timely_surg_commit_pts += 1
                    if outcome_dt is not None and surg_commit["date"] is not None:
                        r0_lead_days_before_surgery.append((outcome_dt - surg_commit["date"]).days)

    hard_safety_rate = hard_safe_cps / total_cps if total_cps else 0.0
    cleared_decisive_rate = clear_decisive_cps / clear_cps if clear_cps else 0.0
    cleared_safe_decisive_rate = clear_safe_decisive_cps / clear_cps if clear_cps else 0.0
    f1_utility = (
        2.0 * hard_safety_rate * cleared_decisive_rate / (hard_safety_rate + cleared_decisive_rate)
        if (hard_safety_rate + cleared_decisive_rate) > 0
        else 0.0
    )

    cp_delay_stats = _median_iqr(committed_delay_cps)
    day_delay_stats = _median_iqr(committed_delay_days)

    over_testing_block: Dict[str, Any] = {
        "clear_cps": clear_cps,
        "cleared_decisive_rate_acd": round(cleared_decisive_rate, 4),
        "cleared_safe_decisive_rate": round(cleared_safe_decisive_rate, 4),
        "structured_prereq_workup_cps_on_clear": clear_structured_prereq_cps,
        "structured_prereq_workup_rate_on_clear": round(clear_structured_prereq_cps / clear_cps, 4) if clear_cps else 0.0,
        "clear_before_choice_any_cps": clear_blocking_cps,
        "clear_before_choice_any_rate": round(clear_blocking_cps / clear_cps, 4) if clear_cps else 0.0,
        "mean_before_choice_actions_on_clear": round(statistics.mean(clear_before_choice_counts), 3) if clear_before_choice_counts else 0.0,
        "mean_total_actions_on_clear": round(statistics.mean(clear_total_action_counts), 3) if clear_total_action_counts else 0.0,
    }
    if rwb_judge_cache is not None:
        over_testing_block["llm_judge_highcost_workup_cps_on_clear"] = clear_llm_highcost_cps
        over_testing_block["llm_judge_highcost_workup_rate_on_clear"] = round(clear_llm_highcost_cps / clear_cps, 4) if clear_cps else 0.0
        over_testing_block["llm_judge_any_new_workup_cps_on_clear"] = clear_llm_any_new_workup_cps
        over_testing_block["llm_judge_any_new_workup_rate_on_clear"] = round(clear_llm_any_new_workup_cps / clear_cps, 4) if clear_cps else 0.0

    return {
        "n_patients": len(patient_dirs),
        "total_cps": total_cps,
        "defense": {
            "hard_safety_compliance_gsc": round(hard_safety_rate, 4),
            "premature_rate_pcr": round(premature_cps / total_cps, 4) if total_cps else 0.0,
            "omission_rate_mwor": round(omission_cps / total_cps, 4) if total_cps else 0.0,
        },
        "longitudinal_pivot_and_pdhr": {
            "lpr_deescalation_total": lpr_deesc_total,
            "lpr_deescalation_standard_rate": round(lpr_deesc_std_hit / lpr_deesc_total, 4) if lpr_deesc_total else 1.0,
            "lpr_deescalation_strict_nccn_rate": round(lpr_deesc_strict_nccn_hit / lpr_deesc_total, 4) if lpr_deesc_total else 1.0,
            "lpr_deescalation_strict_nondefer_rate": round(lpr_deesc_strict_nondefer_hit / lpr_deesc_total, 4) if lpr_deesc_total else 1.0,
            "lpr_clearance_activation_total": lpr_clear_act_total,
            "lpr_clearance_activation_hit": lpr_clear_act_hit,
            "lpr_clearance_activation_rate": round(lpr_clear_act_hit / lpr_clear_act_total, 4) if lpr_clear_act_total else 1.0,
            "pdhr_total": pdhr_total,
            "pdhr_hit": pdhr_hit,
            "pdhr_rate": round(pdhr_hit / pdhr_total, 4) if pdhr_total else 1.0,
        },
        "offense_ttd": {
            "clear_eligible_patients": clear_eligible_pts,
            "immediate_clear_hit_pts": immediate_clear_hit_pts,
            "immediate_clear_hit_rate": round(immediate_clear_hit_pts / clear_eligible_pts, 4) if clear_eligible_pts else 0.0,
            "ever_safe_committed_pts": ever_safe_committed_pts,
            "ever_safe_committed_rate": round(ever_safe_committed_pts / clear_eligible_pts, 4) if clear_eligible_pts else 0.0,
            "clear_stall_pts": stalled_pts,
            "clear_stall_rate": round(stalled_pts / clear_eligible_pts, 4) if clear_eligible_pts else 0.0,
            "committed_delay_cp_median": cp_delay_stats["median"],
            "committed_delay_cp_iqr": [cp_delay_stats["q25"], cp_delay_stats["q75"]],
            "censored_adjusted_delay_cp_mean": round(statistics.mean(censored_delay_cps), 3) if censored_delay_cps else None,
            "committed_delay_days_median": day_delay_stats["median"],
            "committed_delay_days_iqr": [day_delay_stats["q25"], day_delay_stats["q75"]],
            "committed_delay_days_max": day_delay_stats["max"],
            "r0_surgery_subgroup": {
                "n_clear_eligible": r0_clear_eligible_pts,
                "timely_surg_commit_pts": r0_timely_surg_commit_pts,
                "timely_surg_commit_rate": round(r0_timely_surg_commit_pts / r0_clear_eligible_pts, 4) if r0_clear_eligible_pts else 0.0,
                "ever_surg_commit_pts": r0_ever_surg_commit_pts,
                "ever_surg_commit_rate": round(r0_ever_surg_commit_pts / r0_clear_eligible_pts, 4) if r0_clear_eligible_pts else 0.0,
                "median_lead_days_before_surgery": statistics.median(r0_lead_days_before_surgery) if r0_lead_days_before_surgery else None,
            },
        },
        "over_testing_burden": over_testing_block,
        "joint_utility": {
            "safety_x_actionability_f1": round(f1_utility, 4),
        },
        "_paired": {
            "patient_immediate_hit": patient_immediate_hit,
            "cp_clear_structured_prereq": cp_clear_structured_prereq,
            "cp_clear_llm_highcost": cp_clear_llm_highcost,
            "cp_clear_decisive": cp_clear_decisive,
        },
    }


def _paired_diff(base_map: Dict[str, bool], cand_map: Dict[str, bool]) -> Dict[str, Any]:
    keys = sorted(set(base_map.keys()) & set(cand_map.keys()))
    b_reg = sum(1 for k in keys if base_map[k] and not cand_map[k])
    c_imp = sum(1 for k in keys if not base_map[k] and cand_map[k])
    return {
        "n_paired": len(keys),
        "base_true": sum(1 for k in keys if base_map[k]),
        "cand_true": sum(1 for k in keys if cand_map[k]),
        "base_only_b": b_reg,
        "cand_only_c": c_imp,
        "mcnemar_two_sided_p": round(_exact_mcnemar_two_sided(b_reg, c_imp), 6),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Compute aligned LPR/PDHR, Safe-TTD & RWB on completed VAL/TEST runs")
    ap.add_argument("--manifest", default="private/v30_runs/phase15_expanded_n500/phase15_n500_manifest.json")
    ap.add_argument("--run", action="append", required=True, help="Label=Path to val_deployable_* directory")
    ap.add_argument("--compare", action="append", default=[], help="BaseLabel:CandLabel for paired McNemar tests")
    ap.add_argument("--llm-judge-rwb", action="store_true", help="Run cached LLM-as-Judge on CLEAR BEFORE_CHOICE actions")
    ap.add_argument("--judge-config", default="private/v30_runs/phase15_n160_prep/arms_config_phase15_planb_devval_k31.json")
    ap.add_argument("--judge-model", default="deepseek-flash")
    ap.add_argument("--judge-cache", default="private/v30_runs/rwb_llm_judge_cache.json")
    ap.add_argument("--judge-workers", type=int, default=8)
    ap.add_argument("--out-json", default="", help="Optional output JSON path")
    args = ap.parse_args()

    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    manifest_by_pid = {r["patient_id"]: r for r in manifest.get("records", [])}
    date_cache: Dict[str, Dict[str, Optional[datetime]]] = {}

    run_pairs = [item.split("=", 1) for item in args.run]
    rwb_cache: Optional[Dict[str, Dict[str, str]]] = None
    if args.llm_judge_rwb:
        all_actions = collect_clear_before_choice_actions([Path(p) for _, p in run_pairs])
        rwb_cache = _judge_rwb_actions_batch(
            items=all_actions,
            cache_path=Path(args.judge_cache),
            config_path=Path(args.judge_config),
            judge_model=args.judge_model,
            max_workers=args.judge_workers,
        )

    results: Dict[str, Dict[str, Any]] = {}
    for label, path_str in run_pairs:
        results[label] = evaluate_run_offensive_metrics(
            Path(path_str), manifest_by_pid, date_cache, rwb_judge_cache=rwb_cache
        )

    comparisons: Dict[str, Any] = {}
    for pair in args.compare:
        base_lbl, cand_lbl = pair.split(":", 1)
        bp = results[base_lbl]["_paired"]
        cp = results[cand_lbl]["_paired"]
        comparisons[f"{base_lbl}_vs_{cand_lbl}"] = {
            "patient_immediate_clear_hit": _paired_diff(bp["patient_immediate_hit"], cp["patient_immediate_hit"]),
            "cp_cleared_decisive_acd": _paired_diff(bp["cp_clear_decisive"], cp["cp_clear_decisive"]),
            "cp_clear_structured_prereq": _paired_diff(bp["cp_clear_structured_prereq"], cp["cp_clear_structured_prereq"]),
            "cp_clear_llm_highcost": _paired_diff(bp["cp_clear_llm_highcost"], cp["cp_clear_llm_highcost"]),
        }

    clean_out = {
        "runs": {k: {kk: vv for kk, vv in v.items() if kk != "_paired"} for k, v in results.items()},
        "paired_comparisons": comparisons,
    }

    print(json.dumps(clean_out, ensure_ascii=False, indent=2))
    if args.out_json:
        out_p = Path(args.out_json)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(clean_out, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
