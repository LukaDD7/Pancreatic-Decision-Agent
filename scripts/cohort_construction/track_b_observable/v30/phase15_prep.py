"""Phase 1.5 (N=60) Stratified Sampling, Clinical Outcome Verification Sheet,
Episode Harness Coverage Audit, and Exact --dry-run Budget Calculator (0 LLM API calls).

Strictly read-only on ``/Volumes/CASIA-LUCA/PDAC`` and ``../PDAC_Episode_Harness_Dev``.
Enforces AGENTS.md research principles and v3.0.2 hard constraints:
  - Excludes ``OUTCOME_MISSING`` (never assumes missing outcome is negative).
  - Temporal cutoff = 2025 (DEV/VAL/TEST_HELD_OUT strictly <2025; TEST_TEMPORAL >=2025).
  - Never filters by ``CLOCK_ASYNC_DELAYED_LAB`` (2025 sample_time schema drop).
  - Strict patient-level disjointness across splits AND between REPRESENTATIVE vs. ENRICHED tracks.
  - Guarantees >=7 R0 anchors in VAL_GATE and ample Cell A + Cell D candidates in both test splits.
"""

from __future__ import annotations

from collections import Counter, defaultdict
import csv
from datetime import UTC, datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import random
import re
from typing import Any
import zipfile

from . import DEFAULT_SEED
from .inventory_p1_cohort import _inspect_single_patient, resolve_raw_pdac_dir
from .outcome_vault import _classify_raw_bundle_outcome


TEMPORAL_CUTOFF_YEAR: int = 2025
DEFAULT_HARNESS_DEV_ROOT = Path(__file__).resolve().parents[5] / "PDAC_Episode_Harness_Dev"

# Natural-proportion stratified targets for REPRESENTATIVE main cohort (N=30)
# Based on empirical non-missing longitudinal-eligible distributions:
#   <2025 (N=1,575): R0 56.0%, R1/R2 38.8%, Non-Surgical 3.4%, Aborted 0.9%, EarlyFail 0.9%
#   >=2025 (N=556):  R0 56.8%, R1/R2 23.7%, Non-Surgical 17.4%, Aborted 0.5%, EarlyFail 1.4%
REPRESENTATIVE_SPLIT_QUOTAS: dict[str, dict[str, int]] = {
    "DEV_EVOLUTION": {
        "FAVORABLE_R0_UNCOMPLICATED": 5,
        "ADVERSE_UNPLANNED_R1_R2": 3,
    },
    "VAL_GATE": {
        "FAVORABLE_R0_UNCOMPLICATED": 4,
        "ADVERSE_UNPLANNED_R1_R2": 2,
    },
    "TEST_HELD_OUT": {
        "FAVORABLE_R0_UNCOMPLICATED": 4,
        "ADVERSE_UNPLANNED_R1_R2": 3,
        "NON_SURGICAL_OR_OTHER": 1,
    },
    "TEST_TEMPORAL": {
        "FAVORABLE_R0_UNCOMPLICATED": 5,
        "ADVERSE_UNPLANNED_R1_R2": 2,
        "NON_SURGICAL_OR_OTHER": 1,
    },
}

# Enriched stress subcohort targets (N=30), strictly disjoint from REPRESENTATIVE.
# Guarantees:
#   - VAL_GATE total R0 anchors = 4 (Rep) + 4 (Enr) = 8 (>= 7 required)
#   - TEST_HELD_OUT & TEST_TEMPORAL each cover Aborted, R2, EarlyFail(<=180d), R1, NAT conversion, and R0 anchors
ENRICHED_SPLIT_QUOTAS: dict[str, list[tuple[str, int]]] = {
    "DEV_EVOLUTION": [
        ("ABORTED_EXPLORATION_UNRESECTABLE", 1),
        ("R2_RESECTION", 1),
        ("ADVERSE_EARLY_FAILURE_R0_LE180D", 1),
        ("R1_NAT_CONVERSION", 1),
        ("R1_NON_NAT", 1),
        ("CONTROL_R0_NAT_CONVERSION", 1),
    ],
    "VAL_GATE": [
        ("CONTROL_R0_NAT_CONVERSION", 1),
        ("CONTROL_R0_NON_NAT", 3),
    ],
    "TEST_HELD_OUT": [
        ("ABORTED_EXPLORATION_UNRESECTABLE", 2),
        ("R2_RESECTION", 2),
        ("ADVERSE_EARLY_FAILURE_R0_LE180D", 2),
        ("R1_NAT_CONVERSION", 1),
        ("R1_NON_NAT", 1),
        ("CONTROL_R0_NAT_CONVERSION", 1),
        ("CONTROL_R0_NON_NAT", 1),
    ],
    "TEST_TEMPORAL": [
        ("ABORTED_EXPLORATION_UNRESECTABLE", 2),
        ("R2_RESECTION", 1),
        ("ADVERSE_EARLY_FAILURE_R0_LE180D", 2),
        ("R1_NAT_CONVERSION", 1),
        ("R1_NON_NAT", 2),
        ("CONTROL_R0_NAT_CONVERSION", 1),
        ("CONTROL_R0_NON_NAT", 1),
    ],
}


def _matches_enriched_stratum(rec: dict[str, Any], stratum: str) -> bool:
    if stratum == "ABORTED_EXPLORATION_UNRESECTABLE":
        return rec["outcome_class"] == "ADVERSE_ABORTED_EXPLORATION"
    if stratum == "R2_RESECTION":
        return rec["resection_margin"] == "R2"
    if stratum == "ADVERSE_EARLY_FAILURE_R0_LE180D":
        return rec["outcome_class"] == "ADVERSE_EARLY_FAILURE"
    if stratum == "R1_NAT_CONVERSION":
        return rec["resection_margin"] == "R1" and bool(rec["is_nat_conversion"])
    if stratum == "R1_NON_NAT":
        return rec["resection_margin"] == "R1" and not bool(rec["is_nat_conversion"])
    if stratum == "CONTROL_R0_NAT_CONVERSION":
        return rec["outcome_class"] == "FAVORABLE_R0_UNCOMPLICATED" and bool(rec["is_nat_conversion"])
    if stratum == "CONTROL_R0_NON_NAT":
        return rec["outcome_class"] == "FAVORABLE_R0_UNCOMPLICATED" and not bool(rec["is_nat_conversion"])
    raise ValueError(f"UNKNOWN_ENRICHED_STRATUM:{stratum}")


def _clean_excerpt(text: str, max_len: int = 360) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(s) <= max_len:
        return s
    return s[: max_len - 1] + "…"


def _extract_clinical_verification_excerpts(bundle: dict[str, Any]) -> dict[str, Any]:
    """Extract verbatim surgical / pathology / NAT / follow-up excerpts for human clinician review.

    Strictly offline for the clinician verification sheet — NEVER written to purified EpisodePackets.
    """
    classified = _classify_raw_bundle_outcome(bundle)
    docs = bundle.get("documents_all") or []
    paths = bundle.get("pathology_all") or []
    nat_summary = bundle.get("NAT_outcome_summary_analysis_only") or {}

    # Exclude consent-form / checklist / non-narrative titles when picking clinician verification excerpt
    from .outcome_vault import _CONSENT_OR_BOILERPLATE_BODY_RE, _EXCLUDE_OP_DOC_TITLE_RE

    op_excerpt = ""
    op_doc_title = ""
    op_doc_date = ""
    priority_keywords = ("手术记录", "切除术", "术后首次病程", "出院小结", "出院记录")
    for kw in priority_keywords:
        for d in docs:
            title = str(d.get("文书名称") or "")
            if _EXCLUDE_OP_DOC_TITLE_RE.search(title):
                continue
            if kw in title:
                txt = str(d.get("document_text") or "").strip()
                if txt and not _CONSENT_OR_BOILERPLATE_BODY_RE.search(txt):
                    op_doc_title = title
                    op_doc_date = str(d.get("create_time") or d.get("CREATE_DATE_TIME") or d.get("discharge_time") or "")[:10]
                    op_excerpt = _clean_excerpt(txt, 460)
                    break
        if op_excerpt:
            break

    large_paths = [p for p in paths if str(p.get("标本类型") or "") == "大标本"]
    chosen_paths = large_paths or paths
    path_parts: list[str] = []
    for p in chosen_paths[:2]:
        dt = str(p.get("report_date_parsed") or p.get("报告日期") or "")[:10]
        piece = " | ".join(
            str(p.get(k) or "").strip()
            for k in ("标本类型", "标本名称", "病理诊断", "补充意见1")
            if str(p.get(k) or "").strip()
        )
        if piece:
            path_parts.append(f"[{dt}] {piece}" if dt else piece)
    path_excerpt = _clean_excerpt(" || ".join(path_parts), 480)

    rfs_days = nat_summary.get("RFS_真实天数")
    rfs_ev = nat_summary.get("RFS_真实事件标志")
    os_days = nat_summary.get("OS_真实天数")
    os_ev = nat_summary.get("OS_真实事件标志")
    followup_note = ""
    if any(v not in (None, "") for v in (rfs_days, rfs_ev, os_days, os_ev)):
        followup_note = f"RFS_event={rfs_ev}, RFS_days={rfs_days}; OS_event={os_ev}, OS_days={os_days}"

    return {
        "provisional_outcome_class": classified["outcome_class"],
        "provisional_margin": classified["resection_margin"],
        "provisional_aborted_reason": classified["aborted_reason_code"],
        "planned_surgery": classified["planned_surgery"],
        "actual_surgery_performed": classified["actual_surgery_performed"],
        "outcome_date_iso": classified["outcome_date_iso"],
        "needs_human_review": classified["needs_human_review"],
        "synoptic_margin_notes": classified.get("synoptic_margin_notes", ""),
        "op_document_types": classified.get("op_document_types", ""),
        "op_excerpt_title": op_doc_title,
        "op_excerpt_date": op_doc_date,
        "op_excerpt": op_excerpt,
        "pathology_excerpt": path_excerpt,
        "followup_summary": followup_note,
        "evidence_source_keys": classified.get("evidence_source_keys", ""),
    }


def scan_existing_episode_harness_packets(
    harness_dev_root: Path | None = None,
    v30_runs_root: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Build exact map ``patient_uid -> ready Episode Harness delivery info`` across both workspaces."""
    hroot = Path(harness_dev_root or DEFAULT_HARNESS_DEV_ROOT).resolve()
    vroot = Path(v30_runs_root or Path("private/v30_runs")).resolve()

    alias_to_uid: dict[str, str] = {}
    runner_to_alias: dict[str, str] = {}

    cof_path = hroot / "private/track-a-expansion-20261214/case-order-freeze-revision2-20261214.json"
    if cof_path.is_file():
        cof = json.loads(cof_path.read_text(encoding="utf-8"))
        for c in cof.get("cases") or []:
            if c.get("patient_alias") and c.get("patient_uid"):
                alias_to_uid[c["patient_alias"]] = c["patient_uid"]

    ram_path = hroot / "private/track-a-expansion-20261214/runner-alias-map-20261214.json"
    if ram_path.is_file():
        ram = json.loads(ram_path.read_text(encoding="utf-8"))
        for c in ram.get("cases") or []:
            if c.get("runner_alias") and c.get("case_alias"):
                runner_to_alias[c["runner_alias"]] = c["case_alias"]

    scale_align = hroot / "private/track-a-expansion-20261214/intake/old-scale-data-layer-alignment-20261214.json"
    if scale_align.is_file():
        ad = json.loads(scale_align.read_text(encoding="utf-8"))
        for c in ad.get("cases") or []:
            if c.get("patient_alias") and c.get("patient_uid"):
                alias_to_uid[c["patient_alias"]] = c["patient_uid"]

    ready_by_uid: dict[str, dict[str, Any]] = {}

    # 1. Scan frozen-user-inputs.json in PDAC_Episode_Harness_Dev/private
    h_priv = hroot / "private"
    if h_priv.is_dir():
        for fpath in sorted(h_priv.rglob("frozen-user-inputs.json")):
            try:
                data = json.loads(fpath.read_text(encoding="utf-8"))
            except Exception:
                continue
            raw_pat = str((data.get("scope") or {}).get("patient") or "").strip()
            if not raw_pat:
                m = re.search(r"(SCALE-\d{2}|TRACKA-\d{3})", str(fpath))
                raw_pat = m.group(1) if m else ""
            alias = runner_to_alias.get(raw_pat, raw_pat)
            uid = alias_to_uid.get(alias)
            if not uid:
                continue
            turns = data.get("turns") or []
            entry = ready_by_uid.setdefault(
                uid,
                {
                    "patient_uid": uid,
                    "harness_alias": alias,
                    "ready_frozen_files": [],
                    "cp_counts": [],
                    "in_phase1_v30_pilot": False,
                },
            )
            entry["ready_frozen_files"].append(str(fpath))
            entry["cp_counts"].append(len(turns))

    # 2. Mark patients already normalized in phase1_pilot_v301/manifest/packets
    p1_pkts = vroot / "phase1_pilot_v301" / "manifest" / "packets"
    if p1_pkts.is_dir():
        for pkt_path in sorted(p1_pkts.glob("*/packet.json")):
            pkt = json.loads(pkt_path.read_text(encoding="utf-8"))
            alias = str(pkt.get("patient_id") or "")
            uid = alias_to_uid.get(alias)
            if uid and uid in ready_by_uid:
                ready_by_uid[uid]["in_phase1_v30_pilot"] = True
                ready_by_uid[uid]["phase1_v30_packet_path"] = str(pkt_path)
                ready_by_uid[uid]["phase1_v30_cp_count"] = len(pkt.get("cp_ids") or [])

    return ready_by_uid


def build_phase15_n60_selection(
    *,
    raw_pdac_dir: Path | None = None,
    out_dir: Path = Path("private/v30_runs/phase15_n60_prep"),
    seed: int = DEFAULT_SEED,
    temporal_cutoff_year: int = TEMPORAL_CUTOFF_YEAR,
    harness_dev_root: Path | None = None,
) -> dict[str, Any]:
    """Deterministically sample N=60 dual-track Phase 1.5 cohort and export clinician verification sheets."""
    data_dir = resolve_raw_pdac_dir(raw_pdac_dir)
    wide_csv = data_dir / "PDAC正式宽队列索引.csv"
    batches_zip = data_dir / "batches.zip"
    if not wide_csv.is_file() or not batches_zip.is_file():
        raise FileNotFoundError(f"V30_P1_ARCHIVE_INCOMPLETE:{data_dir}")

    with wide_csv.open(encoding="utf-8-sig", newline="") as stream:
        wide_rows = list(csv.DictReader(stream))

    eligible_pool: list[dict[str, Any]] = []
    rel_by_uid: dict[str, str] = {}
    excluded_missing_outcome = 0
    excluded_not_longitudinal = 0
    excluded_unknown_year = 0

    with zipfile.ZipFile(batches_zip) as zf:
        znames = set(zf.namelist())
        for wrow in wide_rows:
            rel = str(wrow.get("数据包相对路径") or "").replace("\\", "/")
            bundle = json.loads(zf.read(rel)) if rel and rel in znames else None
            rec = _inspect_single_patient(wrow, bundle)
            if not rec["longitudinal_eligible"]:
                excluded_not_longitudinal += 1
                continue
            if rec["outcome_class"] == "OUTCOME_MISSING":
                excluded_missing_outcome += 1
                continue
            if rec["confirm_year"] is None:
                excluded_unknown_year += 1
                continue
            # Explicitly drop lab-delay from clock-async metadata criterion per lab_2025_schema_audit.md
            rec["clock_async_stable_2025"] = bool(
                rec["has_delayed_pathology"] or rec["has_retrospective_intent_docs"]
            )
            eligible_pool.append(rec)
            rel_by_uid[rec["patient_uid"]] = rel

    eligible_pool.sort(key=lambda r: r["patient_uid"])
    rng = random.Random(seed)
    used_uids: set[str] = set()
    selected_rows: list[dict[str, Any]] = []

    def _window_pool(split: str) -> list[dict[str, Any]]:
        if split == "TEST_TEMPORAL":
            return [r for r in eligible_pool if r["confirm_year"] >= temporal_cutoff_year and r["patient_uid"] not in used_uids]
        return [r for r in eligible_pool if r["confirm_year"] < temporal_cutoff_year and r["patient_uid"] not in used_uids]

    # 1. REPRESENTATIVE main cohort (N=30): strictly proportional random sampling within (window, outcome_class)
    for split in ("DEV_EVOLUTION", "VAL_GATE", "TEST_HELD_OUT", "TEST_TEMPORAL"):
        quotas = REPRESENTATIVE_SPLIT_QUOTAS[split]
        for outcome_cls, n_req in quotas.items():
            candidates = [r for r in _window_pool(split) if r["outcome_class"] == outcome_cls]
            if len(candidates) < n_req:
                raise RuntimeError(f"V30_INSUFFICIENT_REP_POOL:{split}:{outcome_cls}:have={len(candidates)}:need={n_req}")
            rng.shuffle(candidates)
            for chosen in candidates[:n_req]:
                used_uids.add(chosen["patient_uid"])
                selected_rows.append({
                    **chosen,
                    "split": split,
                    "subcohort_track": "REPRESENTATIVE",
                    "sampling_stratum": f"REP_{outcome_cls}",
                    "archive_relpath": rel_by_uid[chosen["patient_uid"]],
                })

    # 2. ENRICHED stress subcohort (N=30): strictly disjoint from REPRESENTATIVE
    for split in ("DEV_EVOLUTION", "VAL_GATE", "TEST_HELD_OUT", "TEST_TEMPORAL"):
        for stratum, n_req in ENRICHED_SPLIT_QUOTAS[split]:
            candidates = [r for r in _window_pool(split) if _matches_enriched_stratum(r, stratum)]
            if len(candidates) < n_req:
                raise RuntimeError(f"V30_INSUFFICIENT_ENRICHED_POOL:{split}:{stratum}:have={len(candidates)}:need={n_req}")
            rng.shuffle(candidates)
            for chosen in candidates[:n_req]:
                used_uids.add(chosen["patient_uid"])
                selected_rows.append({
                    **chosen,
                    "split": split,
                    "subcohort_track": "ENRICHED",
                    "sampling_stratum": f"ENR_{stratum}",
                    "archive_relpath": rel_by_uid[chosen["patient_uid"]],
                })

    # Hard assertions: exact N=60, zero cross-split/cross-track overlap, temporal purity, VAL_GATE R0 >= 7
    assert len(selected_rows) == 60, f"Expected 60 patients, got {len(selected_rows)}"
    assert len({r["patient_uid"] for r in selected_rows}) == 60, "Duplicate patient_uid detected!"
    for r in selected_rows:
        if r["split"] == "TEST_TEMPORAL":
            assert r["confirm_year"] >= temporal_cutoff_year, f"Temporal violation: {r['patient_uid']}"
        else:
            assert r["confirm_year"] < temporal_cutoff_year, f"Pre-cutoff violation: {r['patient_uid']}"
        assert r["outcome_class"] != "OUTCOME_MISSING", f"Missing outcome leaked: {r['patient_uid']}"

    val_r0_count = sum(
        r["split"] == "VAL_GATE" and r["outcome_class"] == "FAVORABLE_R0_UNCOMPLICATED"
        for r in selected_rows
    )
    assert val_r0_count >= 7, f"VAL_GATE requires >=7 R0 anchors, got {val_r0_count}"

    # Check Episode Harness coverage across both workspaces
    ready_harness = scan_existing_episode_harness_packets(harness_dev_root=harness_dev_root)

    # Extract clinical verification excerpts ONLY for the 60 selected patients
    enriched_records: list[dict[str, Any]] = []
    with zipfile.ZipFile(batches_zip) as zf:
        for idx, r in enumerate(
            sorted(
                selected_rows,
                key=lambda x: (
                    ("DEV_EVOLUTION", "VAL_GATE", "TEST_HELD_OUT", "TEST_TEMPORAL").index(x["split"]),
                    0 if x["subcohort_track"] == "REPRESENTATIVE" else 1,
                    x["sampling_stratum"],
                    x["patient_uid"],
                ),
            ),
            start=1,
        ):
            bundle = json.loads(zf.read(r["archive_relpath"]))
            excerpts = _extract_clinical_verification_excerpts(bundle)
            h_info = ready_harness.get(r["patient_uid"])
            row = {
                "seq_no": idx,
                "phase15_alias": f"P15-{idx:03d}",
                "patient_uid": r["patient_uid"],
                "confirm_year": r["confirm_year"],
                "confirm_date": r["confirm_date"],
                "split": r["split"],
                "subcohort_track": r["subcohort_track"],
                "sampling_stratum": r["sampling_stratum"],
                "subcohort_tags": [
                    t for t in r["subcohort_tags"]
                    if t != "ENRICHED_CLOCK_ASYNC"
                ] + (["ENRICHED_CLOCK_ASYNC"] if r["clock_async_stable_2025"] else []),
                "doc_count": r["doc_count"],
                "clinical_doc_count": r["clinical_doc_count"],
                "distinct_visit_count": r["distinct_visit_count"],
                "distinct_clinical_dates": r["distinct_clinical_dates"],
                "is_nat_conversion": r["is_nat_conversion"],
                "has_delayed_pathology": r["has_delayed_pathology"],
                "has_retrospective_intent_docs": r["has_retrospective_intent_docs"],
                "episode_harness_ready": h_info is not None,
                "episode_harness_alias": h_info["harness_alias"] if h_info else None,
                "episode_harness_frozen_files": h_info["ready_frozen_files"] if h_info else [],
                "archive_relpath": r["archive_relpath"],
                **excerpts,
            }
            enriched_records.append(row)

    # Summary statistics
    split_track_counts: dict[str, dict[str, int]] = defaultdict(lambda: {"REPRESENTATIVE": 0, "ENRICHED": 0, "TOTAL": 0})
    split_outcome_counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    split_subgroup_counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for r in enriched_records:
        sp = r["split"]
        tr = r["subcohort_track"]
        split_track_counts[sp][tr] += 1
        split_track_counts[sp]["TOTAL"] += 1
        split_outcome_counts[sp][r["provisional_outcome_class"]] += 1
        if r["provisional_outcome_class"] == "ADVERSE_ABORTED_EXPLORATION":
            split_subgroup_counts[sp]["ABORTED_EXPLORATION_UNRESECTABLE"] += 1
        elif r["provisional_margin"] == "R2":
            split_subgroup_counts[sp]["R2_RESECTION"] += 1
        elif r["provisional_outcome_class"] == "ADVERSE_EARLY_FAILURE":
            split_subgroup_counts[sp]["ADVERSE_EARLY_FAILURE_R0_LE180D"] += 1
        elif r["provisional_margin"] == "R1":
            split_subgroup_counts[sp]["R1_RESECTION"] += 1
        elif r["provisional_outcome_class"] == "FAVORABLE_R0_UNCOMPLICATED":
            split_subgroup_counts[sp]["CONTROL_R0_UNCOMPLICATED"] += 1
        else:
            split_subgroup_counts[sp]["NON_SURGICAL_OR_OTHER"] += 1
        if r["is_nat_conversion"]:
            split_subgroup_counts[sp]["ENRICHED_NAT_CONVERSION_OVERLAP"] += 1

    harness_ready_n = sum(r["episode_harness_ready"] for r in enriched_records)
    needs_review_n = sum(r["needs_human_review"] for r in enriched_records)

    selection_payload: dict[str, Any] = {
        "schema_version": "v3.0.2-phase15-n60-prep",
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "source_archive_dir": str(data_dir),
        "seed": seed,
        "temporal_cutoff_year": temporal_cutoff_year,
        "clock_async_lab_delay_used_for_sampling": False,
        "pool_accounting": {
            "total_p1_patients": len(wide_rows),
            "excluded_not_longitudinal": excluded_not_longitudinal,
            "excluded_outcome_missing": excluded_missing_outcome,
            "excluded_unknown_year": excluded_unknown_year,
            "eligible_non_missing_pool": len(eligible_pool),
            "eligible_pre_cutoff": sum(r["confirm_year"] < temporal_cutoff_year for r in eligible_pool),
            "eligible_post_cutoff": sum(r["confirm_year"] >= temporal_cutoff_year for r in eligible_pool),
        },
        "selection_summary": {
            "total_selected": len(enriched_records),
            "representative_total": sum(r["subcohort_track"] == "REPRESENTATIVE" for r in enriched_records),
            "enriched_total": sum(r["subcohort_track"] == "ENRICHED" for r in enriched_records),
            "split_by_track": {k: dict(v) for k, v in split_track_counts.items()},
            "split_by_outcome_class": {k: dict(v) for k, v in split_outcome_counts.items()},
            "split_by_clinical_subgroup": {k: dict(v) for k, v in split_subgroup_counts.items()},
            "val_gate_r0_anchors": val_r0_count,
            "needs_human_review_auto_flagged": needs_review_n,
            "episode_harness_coverage": {
                "ready_in_selected_60": harness_ready_n,
                "missing_in_selected_60": len(enriched_records) - harness_ready_n,
                "total_existing_ready_patients_in_workspace": len(ready_harness),
                "ready_selected_patients": [
                    {
                        "phase15_alias": r["phase15_alias"],
                        "patient_uid": r["patient_uid"],
                        "harness_alias": r["episode_harness_alias"],
                        "split": r["split"],
                        "subcohort_track": r["subcohort_track"],
                    }
                    for r in enriched_records
                    if r["episode_harness_ready"]
                ],
                "all_existing_ready_workspace_aliases": sorted(
                    f"{v['harness_alias']} ({uid[:8]})" for uid, v in ready_harness.items()
                ),
            },
        },
        "patients": enriched_records,
    }
    selection_json = json.dumps(selection_payload, ensure_ascii=False, indent=2) + "\n"
    selection_payload["selection_sha256"] = sha256(selection_json.encode("utf-8")).hexdigest()

    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    sel_path = out_dir / "phase15_n60_selection.json"
    sel_path.write_text(json.dumps(selection_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Export clinician outcome verification CSV (UTF-8-SIG for Excel compatibility)
    csv_path = out_dir / "outcome_verification_sheet.csv"
    csv_fields = [
        "seq_no",
        "phase15_alias",
        "patient_uid",
        "confirm_year",
        "confirm_date",
        "split",
        "subcohort_track",
        "sampling_stratum",
        "is_nat_conversion",
        "episode_harness_ready",
        "provisional_outcome_class",
        "provisional_margin",
        "provisional_aborted_reason",
        "planned_surgery",
        "actual_surgery_performed",
        "outcome_date_iso",
        "needs_human_review",
        "synoptic_margin_notes",
        "followup_summary",
        "op_document_types",
        "op_excerpt_title",
        "op_excerpt_date",
        "op_excerpt",
        "pathology_excerpt",
        "evidence_source_keys",
        "clinician_verified_outcome_class",
        "clinician_verified_margin",
        "clinician_verified_aborted_reason",
        "clinician_reviewer_id",
        "clinician_notes",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=csv_fields)
        writer.writeheader()
        for r in enriched_records:
            row_out = {k: r.get(k, "") for k in csv_fields}
            writer.writerow(row_out)
    os.chmod(csv_path, 0o600)

    # Export human-readable Markdown verification sheet
    md_path = out_dir / "outcome_verification_sheet.md"
    md_path.write_text(_render_verification_markdown(selection_payload), encoding="utf-8")
    os.chmod(md_path, 0o600)

    selection_payload["output_paths"] = {
        "selection_json": str(sel_path),
        "verification_csv": str(csv_path),
        "verification_md": str(md_path),
    }
    return selection_payload


def _render_verification_markdown(payload: dict[str, Any]) -> str:
    summ = payload["selection_summary"]
    pool = payload["pool_accounting"]
    eh = summ["episode_harness_coverage"]
    lines = [
        "# Phase 1.5（N=60）分层抽样清单与临床医生结局人工核验表",
        "",
        f"- **生成时间 (UTC)**：`{payload['generated_at_utc']}`",
        f"- **随机种子**：`{payload['seed']}` | **时间外推截断点**：`{payload['temporal_cutoff_year']}`（`<2025` 为 DEV/VAL/TEST_HELD_OUT，`>=2025` 为 TEST_TEMPORAL）",
        f"- **数据池审计**：总计 `{pool['total_p1_patients']}` → 排除非纵向 `{pool['excluded_not_longitudinal']}` → 排除结局缺失 `{pool['excluded_outcome_missing']}` → 可抽样池 **`{pool['eligible_non_missing_pool']}`**（`<2025`: `{pool['eligible_pre_cutoff']}`，`>=2025`: `{pool['eligible_post_cutoff']}`）",
        "- **防偏倚约束**：严格排除 `OUTCOME_MISSING_OR_UNDETERMINED`；**未使用** `CLOCK_ASYNC_DELAYED_LAB` 筛选；同一患者绝不跨 Split 或跨 Track。",
        f"- **VAL_GATE R0 锚点数**：**`{summ['val_gate_r0_anchors']}` 例**（满足 ≥7 要求）；自动标记需重点复核：`{summ['needs_human_review_auto_flagged']}` 例（仍建议全量 60 例人工快速核验后封存至独立 Outcome Vault）。",
        f"- **Episode Harness 现成覆盖**：选中 60 例中已有现成冻结交付包 **`{eh['ready_in_selected_60']}` / 60 例**，其余 **`{eh['missing_in_selected_60']}` 例**需生成纵向包。",
        "",
        "> **临床医生核验说明**：请逐例核对“自动初筛结局/切缘”与右侧病理/手术原文摘录，在 [outcome_verification_sheet.csv](outcome_verification_sheet.csv) 的 `clinician_verified_*` 列填写最终确认值。核验完成并签字后，将由 `seal-outcomes` 封存至物理隔离的只读 Outcome Vault（绝不进入模型事前输入）。",
        "",
        "## 1. 双轨 × Split 样本分布总览",
        "",
        "| Split | 时间窗 | Representative | Enriched | 合计 | R0 锚点 | R1 | R2 | 探查中止 | R0≤180d早衰 | 非手术 | 含NAT转化 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for sp in ("DEV_EVOLUTION", "VAL_GATE", "TEST_HELD_OUT", "TEST_TEMPORAL"):
        win = ">=2025" if sp == "TEST_TEMPORAL" else "<2025"
        tr = summ["split_by_track"].get(sp, {})
        sg = summ["split_by_clinical_subgroup"].get(sp, {})
        lines.append(
            f"| `{sp}` | `{win}` | {tr.get('REPRESENTATIVE', 0)} | {tr.get('ENRICHED', 0)} | **{tr.get('TOTAL', 0)}** | "
            f"{sg.get('CONTROL_R0_UNCOMPLICATED', 0)} | {sg.get('R1_RESECTION', 0)} | {sg.get('R2_RESECTION', 0)} | "
            f"{sg.get('ABORTED_EXPLORATION_UNRESECTABLE', 0)} | {sg.get('ADVERSE_EARLY_FAILURE_R0_LE180D', 0)} | "
            f"{sg.get('NON_SURGICAL_OR_OTHER', 0)} | {sg.get('ENRICHED_NAT_CONVERSION_OVERLAP', 0)} |"
        )
    lines.append("")

    def _esc_md(s: str) -> str:
        return str(s or "").replace("|", "\\|").replace("\n", " ")

    for sp in ("DEV_EVOLUTION", "VAL_GATE", "TEST_HELD_OUT", "TEST_TEMPORAL"):
        sp_rows = [r for r in payload["patients"] if r["split"] == sp]
        lines.extend([
            f"## 2.{('DEV_EVOLUTION','VAL_GATE','TEST_HELD_OUT','TEST_TEMPORAL').index(sp)+1} `{sp}`（n={len(sp_rows)}）",
            "",
            "| 序号 | 别名 | Patient UID | 年份 | Track | 抽样层 | 初筛结局 / 切缘 | 重点复核 | NAT | Harness | 关键病理/手术原文摘录（核验依据） |",
            "|---:|---|---|---:|---|---|---|:---:|:---:|:---:|---|",
        ])
        for r in sp_rows:
            ex_parts = []
            if r["synoptic_margin_notes"]:
                ex_parts.append(f"**结构化切缘**: {r['synoptic_margin_notes']}")
            if r["followup_summary"]:
                ex_parts.append(f"**随访**: {r['followup_summary']}")
            if r["pathology_excerpt"]:
                ex_parts.append(f"**病理**: {r['pathology_excerpt'][:220]}")
            if r["op_excerpt"]:
                ex_parts.append(f"**{r['op_excerpt_title'] or '手术/出院'}**: {r['op_excerpt'][:180]}")
            excerpt_str = _esc_md(" ; ".join(ex_parts) or "（无摘录）")
            rev = "⚠️是" if r["needs_human_review"] else "否"
            nat = "是" if r["is_nat_conversion"] else "否"
            eh_s = f"✅{r['episode_harness_alias']}" if r["episode_harness_ready"] else "待建"
            out_s = f"`{r['provisional_outcome_class']}` / `{r['provisional_margin']}`"
            if r["provisional_aborted_reason"] != "NONE":
                out_s += f" ({r['provisional_aborted_reason']})"
            lines.append(
                f"| {r['seq_no']} | `{r['phase15_alias']}` | `{r['patient_uid']}` | {r['confirm_year']} | "
                f"`{r['subcohort_track']}` | `{r['sampling_stratum']}` | {out_s} | {rev} | {nat} | {eh_s} | {excerpt_str} |"
            )
        lines.append("")

    return "\n".join(lines)


def probe_gateway_models_readonly(
    out_dir: Path = Path("private/v30_runs/phase15_n60_prep"),
) -> dict[str, Any]:
    """Read-only GET /v1/models probe across all configured gateways (0 chat completion calls, 0 secrets logged)."""
    import httpx
    from .matrix_runner import load_env_local

    env = load_env_local()
    probe_res: dict[str, Any] = {
        "probed_at_utc": datetime.now(UTC).isoformat(),
        "chat_completion_calls_executed": 0,
        "gateways": {},
    }

    def _probe(label: str, base_url: str, api_key: str) -> None:
        if not base_url or not api_key:
            probe_res["gateways"][label] = {"base_url": base_url, "status": "SKIPPED_MISSING_CONFIG"}
            return
        url = base_url.rstrip("/")
        if not url.endswith("/models"):
            url = url + "/models"
        try:
            r = httpx.get(url, headers={"Authorization": f"Bearer {api_key}"}, timeout=15.0)
            if r.status_code == 200:
                body = r.json()
                data = body.get("data") if isinstance(body, dict) else body
                ids = sorted([m.get("id") for m in (data or []) if isinstance(m, dict) and m.get("id")])
                non_minimax = [m for m in ids if "minimax" not in m.lower()]
                probe_res["gateways"][label] = {
                    "base_url": base_url,
                    "http_status": 200,
                    "total_models": len(ids),
                    "non_minimax_count": len(non_minimax),
                    "models": ids,
                }
            else:
                probe_res["gateways"][label] = {
                    "base_url": base_url,
                    "http_status": r.status_code,
                    "error": r.text[:250],
                }
        except Exception as exc:
            probe_res["gateways"][label] = {"base_url": base_url, "error": repr(exc)}

    v30_base = "http://106.14.38.45:10006/v1"
    boyu_base = (env.get("BOYU_API_BASE") or os.environ.get("BOYU_API_BASE") or "https://apicz.boyuerichdata.com/v1").strip()
    boyu_key = (env.get("BOYU_API_KEY") or os.environ.get("BOYU_API_KEY") or "").strip()
    _probe("boyu_primary:BOYU_API_KEY", boyu_base, boyu_key)
    for k in ("V30_OPEN_API_KEY", "V30_MINIMAX_API_KEY", "V30_KIMI_API_KEY", "V30_DEEPSEEK_API_KEY"):
        _probe(f"v30_gateway:{k}", v30_base, env.get(k, "").strip())
    # Hard policy: DashScope (DASHSCOPE_API_KEY) is explicitly prohibited in PDAC v3.0.2.

    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    out_path = out_dir / "gateway_models_probe.json"
    out_path.write_text(json.dumps(probe_res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    probe_res["output_path"] = str(out_path)
    return probe_res


def build_phase15_dry_run_budget(
    selection_json_path: Path = Path("private/v30_runs/phase15_n60_prep/phase15_n60_selection.json"),
    out_dir: Path = Path("private/v30_runs/phase15_n60_prep"),
) -> dict[str, Any]:
    """Compute exact Phase 1.5 (N=60) --dry-run budget under locked MiniMax-M4 Judge (0 LLM calls)."""
    sel = json.loads(Path(selection_json_path).resolve().read_text(encoding="utf-8"))
    summ = sel["selection_summary"]

    # Empirical measurements from phase1_pilot_v301 & judge_bakeoff_m4_vs_k31
    cps_per_patient = 47.0 / 13.0  # 3.6154
    judge_model = "MiniMax-M4"
    judge_calls_per_cp = 1.25       # 1.0 primary + 0.25 avg repair (7/8 first-pass clean)
    judge_tokens_per_cp = 23370     # 6,209 prompt + 17,161 comp
    judge_sec_per_cp = 223.55       # empirical mean incl. repair

    solver_profiles: dict[str, dict[str, float]] = {
        "trackB_deepseek_B0":       {"calls_per_cp": 1.0, "tokens_per_cp": 7612.0,  "sec_per_cp": 18.4},
        "trackB_deepseek_B2":       {"calls_per_cp": 2.0, "tokens_per_cp": 18867.0, "sec_per_cp": 59.0},
        "trackB_deepseek_B3":       {"calls_per_cp": 1.0, "tokens_per_cp": 8055.0,  "sec_per_cp": 17.4},
        "trackB_deepseek_B4_NAIVE": {"calls_per_cp": 1.0, "tokens_per_cp": 10263.0, "sec_per_cp": 25.7},
        "trackB_deepseek_B4_MM":    {"calls_per_cp": 1.0, "tokens_per_cp": 9802.0,  "sec_per_cp": 27.3},
        "trackB_qwen_B0":           {"calls_per_cp": 1.0, "tokens_per_cp": 9527.0,  "sec_per_cp": 69.0},
        "trackB_qwen_B3":           {"calls_per_cp": 1.0, "tokens_per_cp": 9878.0,  "sec_per_cp": 72.6},
        "trackA_flagship_B0":       {"calls_per_cp": 1.0, "tokens_per_cp": 6579.0,  "sec_per_cp": 45.5},
        "trackA_flagship_B1":       {"calls_per_cp": 1.0, "tokens_per_cp": 7503.0,  "sec_per_cp": 27.4},
    }

    n_dev = int(summ["split_by_track"]["DEV_EVOLUTION"]["TOTAL"])     # 14
    n_val_r0 = int(summ["val_gate_r0_anchors"])                        # 8
    n_held = int(summ["split_by_track"]["TEST_HELD_OUT"]["TOTAL"])     # 18
    n_temp = int(summ["split_by_track"]["TEST_TEMPORAL"]["TOTAL"])     # 18

    cp_dev = round(n_dev * cps_per_patient)        # 51
    cp_val_r0 = round(n_val_r0 * cps_per_patient)  # 29
    cp_held = round(n_held * cps_per_patient)      # 65
    cp_temp = round(n_temp * cps_per_patient)      # 65
    cp_test = cp_held + cp_temp                    # 130

    def _build_scenario(name: str, test_arms: list[str], leakage_cps: int) -> dict[str, Any]:
        modules: list[dict[str, Any]] = []

        def _add_mod(
            mod_name: str,
            cps: int,
            arm_list: list[str],
            judge_cps: int,
            *,
            extra_m4_calls: int = 0,
            extra_m4_tokens: int = 0,
            extra_m4_sec: float = 0.0,
            note: str = "",
        ) -> None:
            s_calls = sum(round(cps * solver_profiles[a]["calls_per_cp"]) for a in arm_list)
            s_tokens = sum(round(cps * solver_profiles[a]["tokens_per_cp"]) for a in arm_list)
            s_serial_sec = sum(cps * solver_profiles[a]["sec_per_cp"] for a in arm_list)
            j_calls = round(judge_cps * judge_calls_per_cp) + extra_m4_calls
            j_tokens = round(judge_cps * judge_tokens_per_cp) + extra_m4_tokens
            j_serial_sec = judge_cps * judge_sec_per_cp + extra_m4_sec
            modules.append({
                "module": mod_name,
                "n_arms": len(arm_list),
                "target_cps": cps,
                "solver_calls": s_calls,
                "solver_tokens": s_tokens,
                "solver_hours_c2": round(s_serial_sec / 2.0 / 3600.0, 2),
                "solver_hours_c3": round(s_serial_sec / 3.0 / 3600.0, 2),
                "judge_scored_cps": judge_cps,
                "judge_calls_incl_repair": j_calls,
                "judge_tokens": j_tokens,
                "judge_hours_c2": round(j_serial_sec / 2.0 / 3600.0, 2),
                "judge_hours_c3": round(j_serial_sec / 3.0 / 3600.0, 2),
                "total_hours_c2": round((s_serial_sec + j_serial_sec) / 2.0 / 3600.0, 2),
                "total_hours_c3": round((s_serial_sec + j_serial_sec) / 3.0 / 3600.0, 2),
                "note": note,
            })

        _add_mod(
            "1. DEV_EVOLUTION (仅进化底座 B0)",
            cp_dev,
            ["trackB_deepseek_B0"],
            cp_dev,
            note="N=14 (~51 CPs)；按防浪费规则严禁跑 B2/B3/Qwen/TrackA",
        )
        _add_mod(
            "2. M&M 进化提炼 + VAL_GATE Cell D 门控",
            cp_val_r0,
            ["trackB_deepseek_B0", "trackB_deepseek_B4_MM", "trackB_deepseek_B4_NAIVE"],
            cp_val_r0 * 3,
            extra_m4_calls=2,
            extra_m4_tokens=30000,
            extra_m4_sec=240.0,
            note="仅 8 例 R0 Cell D 锚点 (~29 CPs) × 3 臂 (B0/B4_MM/B4_NAIVE) + 2 次 MiniMax-M4 策略提炼",
        )
        _add_mod(
            "3. 支柱 1 Leakage 对照 (TEST N=36, 复用净化 B0)",
            leakage_cps,
            ["trackB_deepseek_B0"],
            leakage_cps,
            note="净化态复用测试集 B0，仅计 1x 污染态 Solver + 1x 污染态盲态 Judge；若独立重跑则 ×2",
        )
        _add_mod(
            "4. TEST_HELD_OUT 全测试臂矩阵 (<2025, N=18)",
            cp_held,
            test_arms,
            cp_held * len(test_arms),
            note=f"{len(test_arms)} 臂 × ~{cp_held} CPs",
        )
        _add_mod(
            "5. TEST_TEMPORAL 全测试臂矩阵 (>=2025, N=18)",
            cp_temp,
            test_arms,
            cp_temp * len(test_arms),
            note=f"{len(test_arms)} 臂 × ~{cp_temp} CPs",
        )

        tot_s_calls = sum(m["solver_calls"] for m in modules)
        tot_s_tokens = sum(m["solver_tokens"] for m in modules)
        tot_j_scored = sum(m["judge_scored_cps"] for m in modules)
        tot_j_calls = sum(m["judge_calls_incl_repair"] for m in modules)
        tot_j_tokens = sum(m["judge_tokens"] for m in modules)
        tot_s_h_c2 = round(sum(m["solver_hours_c2"] for m in modules), 2)
        tot_s_h_c3 = round(sum(m["solver_hours_c3"] for m in modules), 2)
        tot_j_h_c2 = round(sum(m["judge_hours_c2"] for m in modules), 2)
        tot_j_h_c3 = round(sum(m["judge_hours_c3"] for m in modules), 2)

        return {
            "scenario": name,
            "test_arms": test_arms,
            "modules": modules,
            "totals": {
                "solver_calls": tot_s_calls,
                "solver_tokens": tot_s_tokens,
                "solver_tokens_M": round(tot_s_tokens / 1e6, 2),
                "judge_scored_cps": tot_j_scored,
                "judge_calls_incl_repair": tot_j_calls,
                "judge_tokens": tot_j_tokens,
                "judge_tokens_M": round(tot_j_tokens / 1e6, 2),
                "grand_total_calls": tot_s_calls + tot_j_calls,
                "grand_total_tokens": tot_s_tokens + tot_j_tokens,
                "grand_total_tokens_M": round((tot_s_tokens + tot_j_tokens) / 1e6, 2),
                "solver_wall_hours_c2": tot_s_h_c2,
                "solver_wall_hours_c3": tot_s_h_c3,
                "judge_wall_hours_c2": tot_j_h_c2,
                "judge_wall_hours_c3": tot_j_h_c3,
                "total_wall_hours_c2": round(tot_s_h_c2 + tot_j_h_c2, 2),
                "total_wall_hours_c3": round(tot_s_h_c3 + tot_j_h_c3, 2),
            },
        }

    track_b_only_arms = [
        "trackB_deepseek_B0",
        "trackB_deepseek_B2",
        "trackB_deepseek_B3",
        "trackB_deepseek_B4_NAIVE",
        "trackB_deepseek_B4_MM",
        "trackB_qwen_B0",
        "trackB_qwen_B3",
    ]
    with_track_a_arms = [
        "trackA_flagship_B0",
        "trackA_flagship_B1",
        *track_b_only_arms,
    ]

    budget: dict[str, Any] = {
        "schema_version": "v3.0.2-phase15-n60-dry-run-budget",
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "dry_run_api_calls_executed": 0,
        "locked_judge": {
            "model": judge_model,
            "reasoning_effort": "low",
            "max_tokens": 32768,
            "temperature": 0.6,
            "concurrency_range": "2-3 (429-safe)",
            "empirical_calls_per_cp_incl_repair": judge_calls_per_cp,
            "empirical_tokens_per_cp_incl_repair": judge_tokens_per_cp,
            "empirical_sec_per_cp_incl_repair": judge_sec_per_cp,
        },
        "cp_assumptions": {
            "empirical_mean_cps_per_patient": round(cps_per_patient, 3),
            "dev_n14_cps": cp_dev,
            "val_r0_n8_cps": cp_val_r0,
            "test_held_out_n18_cps": cp_held,
            "test_temporal_n18_cps": cp_temp,
            "total_n60_cps": cp_dev + round(10 * cps_per_patient) + cp_test,
            "sensitivity": "3.5 CPs/pt -> 0.97x; 4.0 CPs/pt -> 1.11x",
        },
        "episode_harness_pre_step_audit": {
            "ready_in_selected_60": summ["episode_harness_coverage"]["ready_in_selected_60"],
            "missing_in_selected_60": summ["episode_harness_coverage"]["missing_in_selected_60"],
            "total_existing_ready_patients_in_workspace": summ["episode_harness_coverage"]["total_existing_ready_patients_in_workspace"],
            "option_a_full_llm_episode_harness_e2e": {
                "is_zero_llm_cost": False,
                "empirical_calls_per_patient": "15-64",
                "empirical_tokens_per_patient": "1.0M-4.0M",
                "empirical_median_minutes_per_patient": "25-28 min (DeepSeek/Kimi)",
                "estimated_wall_hours_c3_for_60": "8.3-9.3 h",
            },
            "option_b_deterministic_clock_gated_local_builder": {
                "is_zero_llm_cost": True,
                "estimated_seconds_per_patient": "0.5-1.0 s",
                "estimated_wall_minutes_for_60": "<1 min",
                "methodological_note": "Strictly gates by available_time <= CP_cutoff and strips retrospective intent docs; lacks LLM-adjudicated early-result proxy & mixed-doc sub-span masking.",
            },
        },
        "scenarios": {
            "with_track_a_9arms": _build_scenario(
                "方案 A：含 Track A 完整双轨（9 测试臂：Track A B0/B1 + Track B 7 臂）",
                with_track_a_arms,
                cp_test,
            ),
            "track_b_only_7arms": _build_scenario(
                "方案 B：仅 Track B 本地开源聚焦（7 测试臂：DeepSeek B0/B2/B3/B4_NAIVE/B4_MM + Qwen B0/B3）",
                track_b_only_arms,
                cp_test,
            ),
        },
    }

    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    b_json = out_dir / "phase15_dry_run_budget.json"
    b_md = out_dir / "phase15_dry_run_budget.md"
    b_json.write_text(json.dumps(budget, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    md_lines = [
        "# Phase 1.5（N=60）`--dry-run` 精确预算核算表（锁定 MiniMax-M4 统一盲态 Judge）",
        "",
        f"- **生成时间 (UTC)**：`{budget['generated_at_utc']}` | **实际发起 LLM 业务调用**：**`0` 次**",
        "- **锁定统一盲态 Judge**：`MiniMax-M4`（`reasoning_effort=\"low\"`, `max_tokens=32768`, `T=0.6`, 2–3 并发防 429；基于 8 份打擂实测均值：`23,370 tok/CP`、`1.25 calls/CP`（含 0.25 轮 repair）、`223.55s/CP`）",
        f"- **CP 口径**：基于 Phase 1 13 例实测 `3.62 CP/例` → `DEV(14)=51 CPs`、`VAL Cell D R0(8)=29 CPs`、`TEST_HELD_OUT(18)=65 CPs`、`TEST_TEMPORAL(18)=65 CPs`（合计 `TEST=130 CPs`；敏感性：3.5 CP/例为 0.97×，4.0 CP/例为 1.11×）。",
        "- **算力防浪费规则已严格计入**：`DEV_EVOLUTION` 仅跑 `trackB_deepseek_B0`；`VAL_GATE` 仅在 8 例 Cell D R0 锚点上跑 `B0` + `B4_MM` + `B4_NAIVE`；仅两个 TEST 集跑完整测试臂矩阵。",
        "",
        "## 前置环节提示：Episode Harness 纵向交付包覆盖度（重要核实）",
        "",
        f"- 本次纯随机分层抽中的 60 例中，已有现成 Episode Harness 冻结交付包 **`{summ['episode_harness_coverage']['ready_in_selected_60']}` / 60 例**（工作区现存 21 例冻结包：`TRACKA` 17 例 + `SCALE` 4 例；按 60/2,131 随机命中期望仅 0.59 例）。",
        "- **关键工程核实（AGENTS.md 第 11 节）**：上游完整 `Episode Harness E2E`（`Discovery → CP Construction V6 → Evidence Visibility`）**并非 0 LLM 成本**——实测需 15–64 次 LLM 调用/例（DeepSeek/Kimi 中位 25–28 分钟/例，1–4M tokens/例）。若需 0 LLM 本地构建，须另行批准启用确定性时钟截断打包器（`available_time <= CP_cutoff` + 剥离术前回顾性意图文书，<1 分钟完成 60 例，但须在方法学中单列标记）。",
        "",
    ]

    for skey in ("with_track_a_9arms", "track_b_only_7arms"):
        sc = budget["scenarios"][skey]
        t = sc["totals"]
        md_lines.extend([
            f"## {sc['scenario']}",
            "",
            "| 模块 | 臂数 | 目标 CP | Solver 调用 | Solver Tokens | Judge 评分 CP | Judge 调用 (含repair) | Judge Tokens | 预计墙钟耗时 (2并发) | 预计墙钟耗时 (3并发) |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ])
        for m in sc["modules"]:
            md_lines.append(
                f"| {m['module']} | {m['n_arms']} | {m['target_cps']} | {m['solver_calls']:,} | {m['solver_tokens']/1e6:.2f}M | "
                f"{m['judge_scored_cps']:,} | {m['judge_calls_incl_repair']:,} | {m['judge_tokens']/1e6:.2f}M | "
                f"{m['total_hours_c2']:.1f} h | {m['total_hours_c3']:.1f} h |"
            )
        md_lines.append(
            f"| **总计** | — | — | **{t['solver_calls']:,}** | **{t['solver_tokens_M']:.2f}M** | "
            f"**{t['judge_scored_cps']:,}** | **{t['judge_calls_incl_repair']:,}** | **{t['judge_tokens_M']:.2f}M** | "
            f"**{t['total_wall_hours_c2']:.1f} h** (S:{t['solver_wall_hours_c2']:.1f}h + J:{t['judge_wall_hours_c2']:.1f}h) | "
            f"**{t['total_wall_hours_c3']:.1f} h** (S:{t['solver_wall_hours_c3']:.1f}h + J:{t['judge_wall_hours_c3']:.1f}h) |"
        )
        md_lines.append("")

    b_md.write_text("\n".join(md_lines), encoding="utf-8")
    budget["output_paths"] = {"budget_json": str(b_json), "budget_md": str(b_md)}
    return budget


# Clinician-audited replacement specification (locks the remaining 49 verified cases verbatim!)
# Maps old phase15_alias -> (target_stratum, replacement_reason)
PHASE15_TARGETED_REPLACEMENTS: dict[str, tuple[str, str]] = {
    "P15-009": ("ABORTED_EXPLORATION_UNRESECTABLE", "原样本为胰腺癌术后胃壁复发二次入院，替换为初治根治意图术中探查中止病例"),
    "P15-014": ("ABORTED_EXPLORATION_UNRESECTABLE", "原样本为小肠异位胰腺肿瘤切除(非胰腺原发)；全P1库真实胰腺R2=0，替换为初治探查中止病例"),
    "P15-033": ("ABORTED_EXPLORATION_UNRESECTABLE", "原样本为胰腺术后良性胰肠吻合口狭窄(无肿瘤)，替换为初治根治意图术中探查中止病例"),
    "P15-034": ("ABORTED_EXPLORATION_UNRESECTABLE", "原样本为胰腺癌术后腹腔转移/输入袢梗阻二次入院，替换为初治根治意图术中探查中止病例"),
    "P15-041": ("ABORTED_EXPLORATION_UNRESECTABLE", "原样本实为R0胰体尾切除(仅直肠癌知情同意书模板误触发R2)；全P1库真实R2=0，替换为初治探查中止病例"),
    "P15-042": ("ADVERSE_EARLY_FAILURE_R0_LE180D", "原样本实为2021年R0胰十二指肠切除(腔镜同意书模板误触发R2)；替换为确切R0≤180d早衰不良结局"),
    "P15-049": ("REP_FAVORABLE_R0_UNCOMPLICATED", "原样本术中探查明确见腹腔/盆腔多发质硬转移结节，替换为无术中转移的结构化R0病例"),
    "P15-051": ("ABORTED_EXPLORATION_UNRESECTABLE", "原样本实为已完成机器人胰体尾切除(病理误标小标本)，替换为>=2025初治探查中止病例"),
    "P15-052": ("ABORTED_EXPLORATION_UNRESECTABLE", "原样本为胰腺术后肝转移二次切除，替换为>=2025初治根治意图术中探查中止病例"),
    "P15-055": ("CONTROL_R0_NAT_CONVERSION", "规则修复全量复核新检出：原样本远端胰腺切除术中见右肝3枚质硬转移结节，替换为无术中转移的>=2025 NAT转化R0病例"),
    "P15-060": ("ABORTED_EXPLORATION_UNRESECTABLE", "原样本为距切缘1mm(R1)伴直肠癌史(同意书模板误触发R2)；全P1库真实R2=0，替换为>=2025初治探查中止病例"),
}


def apply_phase15_targeted_replacements(
    *,
    existing_selection_path: Path = Path("private/v30_runs/phase15_n60_prep/phase15_n60_selection.json"),
    raw_pdac_dir: Path | None = None,
    out_dir: Path = Path("private/v30_runs/phase15_n60_prep"),
    seed: int = DEFAULT_SEED + 15,
    harness_dev_root: Path | None = None,
) -> dict[str, Any]:
    """Surgically replace ONLY the clinician-flagged cases while keeping all other 49 verified cases locked."""
    old_payload = json.loads(Path(existing_selection_path).resolve().read_text(encoding="utf-8"))
    old_patients: list[dict[str, Any]] = old_payload["patients"]
    temporal_cutoff = int(old_payload.get("temporal_cutoff_year") or TEMPORAL_CUTOFF_YEAR)

    data_dir = resolve_raw_pdac_dir(raw_pdac_dir)
    wide_csv = data_dir / "PDAC正式宽队列索引.csv"
    batches_zip = data_dir / "batches.zip"
    if not wide_csv.is_file() or not batches_zip.is_file():
        raise FileNotFoundError(f"V30_P1_ARCHIVE_INCOMPLETE:{data_dir}")

    with wide_csv.open(encoding="utf-8-sig", newline="") as stream:
        wide_rows = list(csv.DictReader(stream))

    # Locked UIDs (49 verified patients) + banned old mislabeled UIDs (never re-draw them)
    locked_uids: set[str] = {
        p["patient_uid"] for p in old_patients if p["phase15_alias"] not in PHASE15_TARGETED_REPLACEMENTS
    }
    excluded_old_uids: set[str] = {
        p["patient_uid"] for p in old_patients if p["phase15_alias"] in PHASE15_TARGETED_REPLACEMENTS
    }

    # Scan P1 pool with the FIXED outcome classifier
    eligible_pool: list[dict[str, Any]] = []
    rel_by_uid: dict[str, str] = {}
    with zipfile.ZipFile(batches_zip) as zf:
        znames = set(zf.namelist())
        for wrow in wide_rows:
            rel = str(wrow.get("数据包相对路径") or "").replace("\\", "/")
            bundle = json.loads(zf.read(rel)) if rel and rel in znames else None
            rec = _inspect_single_patient(wrow, bundle)
            if not rec["longitudinal_eligible"] or rec["outcome_class"] == "OUTCOME_MISSING" or rec["confirm_year"] is None:
                continue
            rec["clock_async_stable_2025"] = bool(
                rec["has_delayed_pathology"] or rec["has_retrospective_intent_docs"]
            )
            eligible_pool.append(rec)
            rel_by_uid[rec["patient_uid"]] = rel

    eligible_pool.sort(key=lambda r: r["patient_uid"])
    rng = random.Random(seed)
    used_uids: set[str] = set(locked_uids) | set(excluded_old_uids)

    ready_harness = scan_existing_episode_harness_packets(harness_dev_root=harness_dev_root)
    new_patients: list[dict[str, Any]] = []
    replacement_audit_log: list[dict[str, Any]] = []

    def _matches_target(rec: dict[str, Any], target_stratum: str) -> bool:
        if target_stratum == "REP_FAVORABLE_R0_UNCOMPLICATED":
            return rec["outcome_class"] == "FAVORABLE_R0_UNCOMPLICATED" and not rec["needs_human_review"]
        return _matches_enriched_stratum(rec, target_stratum) and not rec["needs_human_review"]

    with zipfile.ZipFile(batches_zip) as zf:
        for old_p in old_patients:
            alias = old_p["phase15_alias"]
            if alias not in PHASE15_TARGETED_REPLACEMENTS:
                # Re-verify locked patient's clinical excerpts & provisional margin under fixed rules (e.g. P15-026 R2->R1)
                bundle = json.loads(zf.read(old_p["archive_relpath"]))
                excerpts = _extract_clinical_verification_excerpts(bundle)
                updated = {**old_p, **excerpts}
                if (updated["provisional_outcome_class"], updated["provisional_margin"]) != (
                    old_p["provisional_outcome_class"],
                    old_p["provisional_margin"],
                ):
                    replacement_audit_log.append({
                        "action": "RELABELED_IN_PLACE",
                        "phase15_alias": alias,
                        "split": old_p["split"],
                        "subcohort_track": old_p["subcohort_track"],
                        "old_patient_uid": old_p["patient_uid"],
                        "new_patient_uid": old_p["patient_uid"],
                        "old_label": f"{old_p['provisional_outcome_class']}/{old_p['provisional_margin']}",
                        "new_label": f"{updated['provisional_outcome_class']}/{updated['provisional_margin']}",
                        "reason": "修复术前知情同意书模板误触R2后，按真实结构化病理切缘更正为R1（患者锁定不变）",
                    })
                new_patients.append(updated)
                continue

            target_stratum, reason = PHASE15_TARGETED_REPLACEMENTS[alias]
            split = old_p["split"]
            if split == "TEST_TEMPORAL":
                win_cands = [r for r in eligible_pool if r["confirm_year"] >= temporal_cutoff and r["patient_uid"] not in used_uids]
            else:
                win_cands = [r for r in eligible_pool if r["confirm_year"] < temporal_cutoff and r["patient_uid"] not in used_uids]

            cands = [r for r in win_cands if _matches_target(r, target_stratum)]
            if not cands:
                raise RuntimeError(f"V30_REPLACEMENT_POOL_EMPTY:{alias}:{split}:{target_stratum}")
            rng.shuffle(cands)
            chosen = cands[0]
            used_uids.add(chosen["patient_uid"])

            rel = rel_by_uid[chosen["patient_uid"]]
            bundle = json.loads(zf.read(rel))
            excerpts = _extract_clinical_verification_excerpts(bundle)
            h_info = ready_harness.get(chosen["patient_uid"])

            new_stratum = (
                "REP_FAVORABLE_R0_UNCOMPLICATED"
                if old_p["subcohort_track"] == "REPRESENTATIVE"
                else (
                    "ENR_ABORTED_REPLACING_UNAVAILABLE_R2"
                    if "R2" in old_p["sampling_stratum"] and target_stratum == "ABORTED_EXPLORATION_UNRESECTABLE"
                    else (
                        "ENR_EARLY_FAIL_REPLACING_UNAVAILABLE_R2"
                        if "R2" in old_p["sampling_stratum"] and target_stratum == "ADVERSE_EARLY_FAILURE_R0_LE180D"
                        else f"ENR_{target_stratum}"
                    )
                )
            )

            new_row = {
                "seq_no": old_p["seq_no"],
                "phase15_alias": alias,
                "patient_uid": chosen["patient_uid"],
                "confirm_year": chosen["confirm_year"],
                "confirm_date": chosen["confirm_date"],
                "split": split,
                "subcohort_track": old_p["subcohort_track"],
                "sampling_stratum": new_stratum,
                "subcohort_tags": [
                    t for t in chosen["subcohort_tags"] if t != "ENRICHED_CLOCK_ASYNC"
                ] + (["ENRICHED_CLOCK_ASYNC"] if chosen["clock_async_stable_2025"] else []),
                "doc_count": chosen["doc_count"],
                "clinical_doc_count": chosen["clinical_doc_count"],
                "distinct_visit_count": chosen["distinct_visit_count"],
                "distinct_clinical_dates": chosen["distinct_clinical_dates"],
                "is_nat_conversion": chosen["is_nat_conversion"],
                "has_delayed_pathology": chosen["has_delayed_pathology"],
                "has_retrospective_intent_docs": chosen["has_retrospective_intent_docs"],
                "episode_harness_ready": h_info is not None,
                "episode_harness_alias": h_info["harness_alias"] if h_info else None,
                "episode_harness_frozen_files": h_info["ready_frozen_files"] if h_info else [],
                "archive_relpath": rel,
                "replaced_from_uid": old_p["patient_uid"],
                "replacement_reason": reason,
                **excerpts,
            }
            new_patients.append(new_row)
            replacement_audit_log.append({
                "action": "REPLACED",
                "phase15_alias": alias,
                "split": split,
                "subcohort_track": old_p["subcohort_track"],
                "old_patient_uid": old_p["patient_uid"],
                "old_label": f"{old_p['provisional_outcome_class']}/{old_p['provisional_margin']}",
                "new_patient_uid": chosen["patient_uid"],
                "new_confirm_year": chosen["confirm_year"],
                "new_stratum": new_stratum,
                "new_label": f"{excerpts['provisional_outcome_class']}/{excerpts['provisional_margin']}",
                "new_aborted_reason": excerpts["provisional_aborted_reason"],
                "needs_human_review": excerpts["needs_human_review"],
                "reason": reason,
                "new_op_title": excerpts["op_excerpt_title"],
                "new_op_excerpt": excerpts["op_excerpt"],
                "new_pathology_excerpt": excerpts["pathology_excerpt"],
                "new_followup_summary": excerpts["followup_summary"],
            })

    # Re-assert all hard invariants
    assert len(new_patients) == 60
    assert len({r["patient_uid"] for r in new_patients}) == 60
    for r in new_patients:
        assert r["provisional_outcome_class"] != "OUTCOME_MISSING"
        if r["split"] == "TEST_TEMPORAL":
            assert r["confirm_year"] >= temporal_cutoff
        else:
            assert r["confirm_year"] < temporal_cutoff
    val_r0_count = sum(
        r["split"] == "VAL_GATE" and r["provisional_outcome_class"] == "FAVORABLE_R0_UNCOMPLICATED"
        for r in new_patients
    )
    assert val_r0_count >= 7, f"VAL_GATE R0 anchors dropped below 7: {val_r0_count}"

    # Recompute selection_summary cleanly
    split_track_counts: dict[str, dict[str, int]] = defaultdict(lambda: {"REPRESENTATIVE": 0, "ENRICHED": 0, "TOTAL": 0})
    split_outcome_counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    split_subgroup_counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for r in new_patients:
        sp = r["split"]
        tr = r["subcohort_track"]
        split_track_counts[sp][tr] += 1
        split_track_counts[sp]["TOTAL"] += 1
        split_outcome_counts[sp][r["provisional_outcome_class"]] += 1
        if r["provisional_outcome_class"] == "ADVERSE_ABORTED_EXPLORATION":
            split_subgroup_counts[sp]["ABORTED_EXPLORATION_UNRESECTABLE"] += 1
        elif r["provisional_margin"] == "R2":
            split_subgroup_counts[sp]["R2_RESECTION"] += 1
        elif r["provisional_outcome_class"] == "ADVERSE_EARLY_FAILURE":
            split_subgroup_counts[sp]["ADVERSE_EARLY_FAILURE_R0_LE180D"] += 1
        elif r["provisional_margin"] == "R1":
            split_subgroup_counts[sp]["R1_RESECTION"] += 1
        elif r["provisional_outcome_class"] == "FAVORABLE_R0_UNCOMPLICATED":
            split_subgroup_counts[sp]["CONTROL_R0_UNCOMPLICATED"] += 1
        else:
            split_subgroup_counts[sp]["NON_SURGICAL_OR_OTHER"] += 1
        if r["is_nat_conversion"]:
            split_subgroup_counts[sp]["ENRICHED_NAT_CONVERSION_OVERLAP"] += 1

    harness_ready_n = sum(r["episode_harness_ready"] for r in new_patients)
    needs_review_n = sum(r["needs_human_review"] for r in new_patients)

    updated_payload = {
        **old_payload,
        "schema_version": "v3.0.2-phase15-n60-prep-rev2",
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "replacement_seed": seed,
        "clinician_audit_replacements": replacement_audit_log,
        "selection_summary": {
            "total_selected": len(new_patients),
            "representative_total": sum(r["subcohort_track"] == "REPRESENTATIVE" for r in new_patients),
            "enriched_total": sum(r["subcohort_track"] == "ENRICHED" for r in new_patients),
            "split_by_track": {k: dict(v) for k, v in split_track_counts.items()},
            "split_by_outcome_class": {k: dict(v) for k, v in split_outcome_counts.items()},
            "split_by_clinical_subgroup": {k: dict(v) for k, v in split_subgroup_counts.items()},
            "val_gate_r0_anchors": val_r0_count,
            "needs_human_review_auto_flagged": needs_review_n,
            "episode_harness_coverage": {
                **old_payload["selection_summary"]["episode_harness_coverage"],
                "ready_in_selected_60": harness_ready_n,
                "missing_in_selected_60": len(new_patients) - harness_ready_n,
                "ready_selected_patients": [
                    {
                        "phase15_alias": r["phase15_alias"],
                        "patient_uid": r["patient_uid"],
                        "harness_alias": r["episode_harness_alias"],
                        "split": r["split"],
                        "subcohort_track": r["subcohort_track"],
                    }
                    for r in new_patients
                    if r["episode_harness_ready"]
                ],
            },
        },
        "patients": new_patients,
    }
    updated_payload.pop("selection_sha256", None)
    updated_payload.pop("output_paths", None)
    sel_text = json.dumps(updated_payload, ensure_ascii=False, indent=2) + "\n"
    updated_payload["selection_sha256"] = sha256(sel_text.encode("utf-8")).hexdigest()

    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    sel_path = out_dir / "phase15_n60_selection.json"
    csv_path = out_dir / "outcome_verification_sheet.csv"
    md_path = out_dir / "outcome_verification_sheet.md"
    rep_md_path = out_dir / "replaced_cases_review.md"

    sel_path.write_text(json.dumps(updated_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    csv_fields = [
        "seq_no", "phase15_alias", "patient_uid", "confirm_year", "confirm_date",
        "split", "subcohort_track", "sampling_stratum", "is_nat_conversion", "episode_harness_ready",
        "provisional_outcome_class", "provisional_margin", "provisional_aborted_reason",
        "planned_surgery", "actual_surgery_performed", "outcome_date_iso", "needs_human_review",
        "synoptic_margin_notes", "followup_summary", "op_document_types", "op_excerpt_title",
        "op_excerpt_date", "op_excerpt", "pathology_excerpt", "evidence_source_keys",
        "clinician_verified_outcome_class", "clinician_verified_margin",
        "clinician_verified_aborted_reason", "clinician_reviewer_id", "clinician_notes",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=csv_fields)
        writer.writeheader()
        for r in new_patients:
            writer.writerow({k: r.get(k, "") for k in csv_fields})
    os.chmod(csv_path, 0o600)

    md_path.write_text(_render_verification_markdown(updated_payload), encoding="utf-8")
    os.chmod(md_path, 0o600)

    # Standalone 30-second clinician sign-off sheet for ONLY the replaced/relabeled cases
    def _esc(s: str) -> str:
        return str(s or "").replace("|", "\\|").replace("\n", " ")

    rmd = [
        "# Phase 1.5（N=60）定向替换与规则修正复核表（30 秒快速签核版）",
        "",
        f"- **更新时间 (UTC)**：`{updated_payload['generated_at_utc']}` | **新 Selection SHA-256**：`{updated_payload['selection_sha256']}`",
        "- **锁定策略**：其余 **49 例** 已通过复核的患者 **100% 锁定不变**（仅 `P15-026` 因剥离术前同意书模板误触，切缘由 `R2` 更正为真实结构化 `R1`，患者与结局类别不变）。",
        "- **全 P1 库真实 R2 核查结论**：排除术前知情同意书模板（`经腹手术`/`腔镜下手术`/`主任组-胰十二指肠切除术`）中的假设条款后，全库 2,707 例中 **真实胰腺 R2 切除为 0 例**；原 4 个 R2 富集槽位已如实替换为确切初治 `ABORTED_EXPLORATION`（3 例）与 `ADVERSE_EARLY_FAILURE_R0_LE180D`（1 例）。",
        "- **规则修复额外检出**：`P15-055`（远端胰腺切除术中明确扪及右肝 3 枚质硬转移结节）被新规则检出并同步替换为无术中转移的 `>=2025` NAT 转化 R0 病例（共计 **11 例替换 + 1 例原地切缘更正**）。",
        "",
        "| 别名 | Split / Track | 原 UID → 新 UID（年份） | 新结局 / 切缘 | 替换原因 | 新病例核心手术/病理/随访原文摘录 |",
        "|---|---|---|---|---|---|",
    ]
    for item in replacement_audit_log:
        if item["action"] == "RELABELED_IN_PLACE":
            rmd.append(
                f"| `{item['phase15_alias']}` *(原地更正)* | `{item['split']}` / `{item['subcohort_track']}` | "
                f"`{item['old_patient_uid'][:8]}`（不变） | `{item['old_label']}` → **`{item['new_label']}`** | "
                f"{_esc(item['reason'])} | 患者锁定不变，结构化切缘确认 R1 |"
            )
        else:
            ex = []
            if item.get("new_followup_summary"):
                ex.append(f"**随访**: {item['new_followup_summary']}")
            if item.get("new_op_excerpt"):
                ex.append(f"**{item.get('new_op_title') or '手术/出院'}**: {item['new_op_excerpt'][:260]}")
            if item.get("new_pathology_excerpt"):
                ex.append(f"**病理**: {item['new_pathology_excerpt'][:240]}")
            lbl = f"`{item['new_label']}`" + (f" ({item['new_aborted_reason']})" if item.get("new_aborted_reason") not in (None, "NONE", "") else "")
            rmd.append(
                f"| `{item['phase15_alias']}` | `{item['split']}` / `{item['subcohort_track']}` | "
                f"`{item['old_patient_uid'][:8]}` → **`{item['new_patient_uid'][:8]}`** ({item['new_confirm_year']}) | "
                f"{lbl} | {_esc(item['reason'])} | {_esc(' ; '.join(ex))} |"
            )
    rmd.append("")
    rep_md_path.write_text("\n".join(rmd), encoding="utf-8")
    os.chmod(rep_md_path, 0o600)

    updated_payload["output_paths"] = {
        "selection_json": str(sel_path),
        "verification_csv": str(csv_path),
        "verification_md": str(md_path),
        "replaced_cases_review_md": str(rep_md_path),
    }
    return updated_payload


if __name__ == "__main__":
    res = build_phase15_n60_selection()
    probe = probe_gateway_models_readonly()
    budget = build_phase15_dry_run_budget()
    print(json.dumps({
        "selection_sha256": res["selection_sha256"],
        "selection_summary": res["selection_summary"],
        "gateway_probe_path": probe["output_path"],
        "budget_with_track_a": budget["scenarios"]["with_track_a_9arms"]["totals"],
        "budget_track_b_only": budget["scenarios"]["track_b_only_7arms"]["totals"],
        "budget_paths": budget["output_paths"],
    }, ensure_ascii=False, indent=2))
