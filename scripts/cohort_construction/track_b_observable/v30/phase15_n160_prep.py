"""Phase 1.5 Incremental Scaling to N=160 (Batch 1 Locked 60 + Batch 2 Incremental +100, 0 LLM calls).

Strictly locks all 60 clinician-verified Batch 1 cases verbatim (Split, Track, Aliases P15-001..P15-060)
and samples +100 strictly disjoint clean cases (P15-061..P15-160) from the remaining P1 longitudinal pool:
  - Total N=160: REPRESENTATIVE N=100 (DEV=20, VAL=16, TEST_HELD_OUT=32, TEST_TEMPORAL=32)
                 + ENRICHED N=60     (DEV=12, VAL=8,  TEST_HELD_OUT=20, TEST_TEMPORAL=20)
  - Batch 2 deltas (+100):
      REPRESENTATIVE (+70): DEV +12, VAL +10, TEST_HELD_OUT +24, TEST_TEMPORAL +24
      ENRICHED (+30):       DEV +6,  VAL +4,  TEST_HELD_OUT +10, TEST_TEMPORAL +10
  - Enforces fixed outcome_vault.py rules, temporal cutoff = 2025 (<2025 vs >=2025),
    zero CLOCK_ASYNC_DELAYED_LAB cross-year filtering, zero overlap with Batch 1 or banned old UIDs,
    and target ``needs_human_review_auto_flagged = 0``.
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
from typing import Any
import zipfile

from . import DEFAULT_SEED
from .inventory_p1_cohort import _inspect_single_patient, resolve_raw_pdac_dir
from .phase15_prep import (
    TEMPORAL_CUTOFF_YEAR,
    _extract_clinical_verification_excerpts,
    _matches_enriched_stratum,
    scan_existing_episode_harness_packets,
)


BATCH2_SEED: int = DEFAULT_SEED + 160

# Incremental quotas for Batch 2 REPRESENTATIVE (+70 -> total 100 matching natural <2025 / >=2025 rates)
BATCH2_REP_DELTA_QUOTAS: dict[str, dict[str, int]] = {
    "DEV_EVOLUTION": {
        "FAVORABLE_R0_UNCOMPLICATED": 6,
        "ADVERSE_UNPLANNED_R1_R2": 5,
        "NON_SURGICAL_OR_OTHER": 1,
    },
    "VAL_GATE": {
        "FAVORABLE_R0_UNCOMPLICATED": 5,
        "ADVERSE_UNPLANNED_R1_R2": 4,
        "NON_SURGICAL_OR_OTHER": 1,
    },
    "TEST_HELD_OUT": {
        "FAVORABLE_R0_UNCOMPLICATED": 14,
        "ADVERSE_UNPLANNED_R1_R2": 10,
    },
    "TEST_TEMPORAL": {
        "FAVORABLE_R0_UNCOMPLICATED": 13,
        "ADVERSE_UNPLANNED_R1_R2": 6,
        "NON_SURGICAL_OR_OTHER": 5,
    },
}

# Incremental quotas for Batch 2 ENRICHED (+30 -> total 60; sweeps 100% of remaining clean Aborted & EarlyFail!)
BATCH2_ENR_DELTA_QUOTAS: dict[str, list[tuple[str, int]]] = {
    "DEV_EVOLUTION": [
        ("ADVERSE_EARLY_FAILURE_R0_LE180D", 2),
        ("R1_NAT_CONVERSION", 1),
        ("R1_NON_NAT", 1),
        ("CONTROL_R0_NAT_CONVERSION", 1),
        ("CONTROL_R0_NON_NAT", 1),
    ],
    "VAL_GATE": [
        ("CONTROL_R0_NAT_CONVERSION", 2),
        ("CONTROL_R0_NON_NAT", 2),
    ],
    "TEST_HELD_OUT": [
        ("ABORTED_EXPLORATION_UNRESECTABLE", 1),
        ("ADVERSE_EARLY_FAILURE_R0_LE180D", 6),
        ("R1_NAT_CONVERSION", 1),
        ("R1_NON_NAT", 1),
        ("CONTROL_R0_NAT_CONVERSION", 1),
    ],
    "TEST_TEMPORAL": [
        ("ABORTED_EXPLORATION_UNRESECTABLE", 1),
        ("ADVERSE_EARLY_FAILURE_R0_LE180D", 6),
        ("R1_NAT_CONVERSION", 1),
        ("R1_NON_NAT", 1),
        ("CONTROL_R0_NAT_CONVERSION", 1),
    ],
}


def _esc_md(text: Any) -> str:
    return str(text or "").replace("|", "\\|").replace("\n", " ").strip()


def _render_batch2_verification_md(
    batch2_rows: list[dict[str, Any]],
    full_payload: dict[str, Any],
) -> str:
    summ = full_payload["selection_summary"]
    b2_summ = full_payload["batch2_summary"]
    lines = [
        "# Phase 1.5（N=160 扩容）Batch 2 增量 100 例临床结局人工核验表",
        "",
        f"- **生成时间 (UTC)**：`{full_payload['generated_at_utc']}` | **总 Selection SHA-256**：`{full_payload['selection_sha256']}`",
        f"- **Batch 1 锁定基线**：`P15-001..P15-060`（60 例已人工核验并封存至只读 Outcome Vault，Split/Track 零改动）",
        f"- **Batch 2 增量抽样**：`P15-061..P15-160`（+100 例：Representative +70 / Enriched +30，固定种子 `{full_payload['batch2_seed']}`，与 Batch 1 及已踢出旧误标 UID 零重叠）",
        f"- **时间外推截断点**：`{full_payload['temporal_cutoff_year']}` 年（`DEV/VAL/TEST_HELD_OUT` 严格 `<2025`；`TEST_TEMPORAL` 严格 `>=2025`；未使用 `CLOCK_ASYNC_DELAYED_LAB` 跨年筛选）",
        f"- **自动标红待重点复核例数 (`needs_human_review_auto_flagged`)**：Batch 2 **`{b2_summ['needs_human_review_auto_flagged']}`** / 100（全量 N=160 **`{summ['needs_human_review_auto_flagged']}`** / 160）",
        f"- **VAL_GATE 总 R0 锚点**：**`{summ['val_gate_r0_anchors']}` 例**（Representative 9 + Enriched 8）",
        "",
        "## 一、N=160 总队列分布（Batch 1 60 例 + Batch 2 100 例）",
        "",
        "| Split | Representative (B1+B2) | Enriched (B1+B2) | 合计 | R0 | R1 | 探查中止 | R0≤180d早衰 | 非手术/其他 | 含NAT转化 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    b1_track = full_payload["batch1_split_by_track"]
    b2_track = b2_summ["split_by_track"]
    for sp in ("DEV_EVOLUTION", "VAL_GATE", "TEST_HELD_OUT", "TEST_TEMPORAL"):
        tr = summ["split_by_track"][sp]
        sg = summ["split_by_clinical_subgroup"][sp]
        lines.append(
            f"| `{sp}` | **{tr['REPRESENTATIVE']}** ({b1_track[sp]['REPRESENTATIVE']}+{b2_track[sp]['REPRESENTATIVE']}) | "
            f"**{tr['ENRICHED']}** ({b1_track[sp]['ENRICHED']}+{b2_track[sp]['ENRICHED']}) | **{tr['TOTAL']}** | "
            f"{sg.get('CONTROL_R0_UNCOMPLICATED',0)} | {sg.get('R1_RESECTION',0)} | "
            f"{sg.get('ABORTED_EXPLORATION_UNRESECTABLE',0)} | {sg.get('ADVERSE_EARLY_FAILURE_R0_LE180D',0)} | "
            f"{sg.get('NON_SURGICAL_OR_OTHER',0)} | {sg.get('ENRICHED_NAT_CONVERSION_OVERLAP',0)} |"
        )
    lines.extend([
        "",
        "## 二、Batch 2 增量 100 例逐例核验清单（`P15-061` – `P15-160`）",
        "",
        "> 提示：全量 100 例已通过修复后的 `outcome_vault.py` 严格规则（排除知情同意书 R2 模板、排除胰腺术后二次入院/非胰腺手术、排除术中转移假 R0、CAP ≤1mm 切缘判 R1）。如核验发现异常，请在配套 `.csv` 的 `clinician_verified_*` 列标注。",
        "",
        "| 别名 | Split / Track | 年份 | 抽样层 | 初筛结局 / 切缘 | 重点复核 | 核心手术/出院、病理与随访原文摘录 |",
        "|---|---|---:|---|---|---|---|",
    ])
    for r in batch2_rows:
        lbl = f"`{r['provisional_outcome_class']}` / `{r['provisional_margin']}`"
        if r.get("provisional_aborted_reason") not in (None, "NONE", ""):
            lbl += f" ({r['provisional_aborted_reason']})"
        parts = []
        if r.get("followup_summary"):
            parts.append(f"**随访**: {r['followup_summary']}")
        if r.get("synoptic_margin_notes"):
            parts.append(f"**切缘**: {r['synoptic_margin_notes']}")
        if r.get("op_excerpt"):
            parts.append(f"**{r.get('op_excerpt_title') or '手术/出院'}({r.get('op_excerpt_date') or ''})**: {r['op_excerpt'][:220]}")
        if r.get("pathology_excerpt"):
            parts.append(f"**病理**: {r['pathology_excerpt'][:220]}")
        flag = "⚠️ 是" if r.get("needs_human_review") else "否"
        lines.append(
            f"| `{r['phase15_alias']}` | `{r['split']}` / `{r['subcohort_track']}` | {r['confirm_year']} | "
            f"`{r['sampling_stratum']}` | {lbl} | {flag} | {_esc_md(' ; '.join(parts))} |"
        )
    lines.append("")
    return "\n".join(lines)


def build_phase15_n160_selection(
    *,
    batch1_selection_path: Path = Path("private/v30_runs/phase15_n60_prep/phase15_n60_selection.json"),
    raw_pdac_dir: Path | None = None,
    out_dir: Path = Path("private/v30_runs/phase15_n160_prep"),
    seed: int = BATCH2_SEED,
    harness_dev_root: Path | None = None,
) -> dict[str, Any]:
    """Lock Batch 1 (60 cases) verbatim and sample Batch 2 (+100 cases) for total N=160."""
    b1_payload = json.loads(Path(batch1_selection_path).resolve().read_text(encoding="utf-8"))
    b1_patients: list[dict[str, Any]] = [
        {**p, "cohort_batch": "BATCH_1_LOCKED_60"} for p in b1_payload["patients"]
    ]
    assert len(b1_patients) == 60
    temporal_cutoff = int(b1_payload.get("temporal_cutoff_year") or TEMPORAL_CUTOFF_YEAR)

    locked_uids = {p["patient_uid"] for p in b1_patients}
    banned_old_uids = {
        item["old_patient_uid"]
        for item in (b1_payload.get("clinician_audit_replacements") or [])
        if item.get("action") == "REPLACED"
    }
    used_uids: set[str] = set(locked_uids) | set(banned_old_uids)

    data_dir = resolve_raw_pdac_dir(raw_pdac_dir)
    wide_csv = data_dir / "PDAC正式宽队列索引.csv"
    batches_zip = data_dir / "batches.zip"
    if not wide_csv.is_file() or not batches_zip.is_file():
        raise FileNotFoundError(f"V30_P1_ARCHIVE_INCOMPLETE:{data_dir}")

    with wide_csv.open(encoding="utf-8-sig", newline="") as stream:
        wide_rows = list(csv.DictReader(stream))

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
            if rec["patient_uid"] in used_uids:
                continue
            if rec["needs_human_review"]:
                continue
            rec["clock_async_stable_2025"] = bool(
                rec["has_delayed_pathology"] or rec["has_retrospective_intent_docs"]
            )
            eligible_pool.append(rec)
            rel_by_uid[rec["patient_uid"]] = rel

    eligible_pool.sort(key=lambda r: r["patient_uid"])
    rng = random.Random(seed)
    batch2_raw_selected: list[dict[str, Any]] = []

    def _win_pool(split: str) -> list[dict[str, Any]]:
        if split == "TEST_TEMPORAL":
            return [r for r in eligible_pool if r["confirm_year"] >= temporal_cutoff and r["patient_uid"] not in used_uids]
        return [r for r in eligible_pool if r["confirm_year"] < temporal_cutoff and r["patient_uid"] not in used_uids]

    # 1. Sample ENRICHED (+30) first so rare clean Aborted/EarlyFail strata are secured without collision
    for split in ("DEV_EVOLUTION", "VAL_GATE", "TEST_HELD_OUT", "TEST_TEMPORAL"):
        for stratum, n_req in BATCH2_ENR_DELTA_QUOTAS[split]:
            cands = [r for r in _win_pool(split) if _matches_enriched_stratum(r, stratum)]
            if len(cands) < n_req:
                raise RuntimeError(f"V30_BATCH2_INSUFFICIENT_ENR:{split}:{stratum}:have={len(cands)}:need={n_req}")
            rng.shuffle(cands)
            for chosen in cands[:n_req]:
                used_uids.add(chosen["patient_uid"])
                batch2_raw_selected.append({
                    **chosen,
                    "split": split,
                    "subcohort_track": "ENRICHED",
                    "sampling_stratum": f"ENR_{stratum}",
                    "archive_relpath": rel_by_uid[chosen["patient_uid"]],
                })

    # 2. Sample REPRESENTATIVE (+70) proportionally across splits
    for split in ("DEV_EVOLUTION", "VAL_GATE", "TEST_HELD_OUT", "TEST_TEMPORAL"):
        for outcome_cls, n_req in BATCH2_REP_DELTA_QUOTAS[split].items():
            cands = [r for r in _win_pool(split) if r["outcome_class"] == outcome_cls]
            if len(cands) < n_req:
                raise RuntimeError(f"V30_BATCH2_INSUFFICIENT_REP:{split}:{outcome_cls}:have={len(cands)}:need={n_req}")
            rng.shuffle(cands)
            for chosen in cands[:n_req]:
                used_uids.add(chosen["patient_uid"])
                batch2_raw_selected.append({
                    **chosen,
                    "split": split,
                    "subcohort_track": "REPRESENTATIVE",
                    "sampling_stratum": f"REP_{outcome_cls}",
                    "archive_relpath": rel_by_uid[chosen["patient_uid"]],
                })

    assert len(batch2_raw_selected) == 100

    # Deterministic ordering within Batch 2: split -> track -> stratum -> uid
    split_rank = {"DEV_EVOLUTION": 0, "VAL_GATE": 1, "TEST_HELD_OUT": 2, "TEST_TEMPORAL": 3}
    track_rank = {"REPRESENTATIVE": 0, "ENRICHED": 1}
    batch2_raw_selected.sort(
        key=lambda r: (split_rank[r["split"]], track_rank[r["subcohort_track"]], r["sampling_stratum"], r["patient_uid"])
    )

    ready_harness = scan_existing_episode_harness_packets(harness_dev_root=harness_dev_root)
    batch2_patients: list[dict[str, Any]] = []
    with zipfile.ZipFile(batches_zip) as zf:
        for idx, rec in enumerate(batch2_raw_selected, start=61):
            alias = f"P15-{idx:03d}"
            bundle = json.loads(zf.read(rec["archive_relpath"]))
            excerpts = _extract_clinical_verification_excerpts(bundle)
            h_info = ready_harness.get(rec["patient_uid"])
            batch2_patients.append({
                "seq_no": idx,
                "phase15_alias": alias,
                "cohort_batch": "BATCH_2_INCREMENTAL_100",
                "patient_uid": rec["patient_uid"],
                "confirm_year": rec["confirm_year"],
                "confirm_date": rec["confirm_date"],
                "split": rec["split"],
                "subcohort_track": rec["subcohort_track"],
                "sampling_stratum": rec["sampling_stratum"],
                "subcohort_tags": [
                    t for t in rec["subcohort_tags"] if t != "ENRICHED_CLOCK_ASYNC"
                ] + (["ENRICHED_CLOCK_ASYNC"] if rec["clock_async_stable_2025"] else []),
                "doc_count": rec["doc_count"],
                "clinical_doc_count": rec["clinical_doc_count"],
                "distinct_visit_count": rec["distinct_visit_count"],
                "distinct_clinical_dates": rec["distinct_clinical_dates"],
                "is_nat_conversion": rec["is_nat_conversion"],
                "has_delayed_pathology": rec["has_delayed_pathology"],
                "has_retrospective_intent_docs": rec["has_retrospective_intent_docs"],
                "episode_harness_ready": h_info is not None,
                "episode_harness_alias": h_info["harness_alias"] if h_info else None,
                "episode_harness_frozen_files": h_info["ready_frozen_files"] if h_info else [],
                "archive_relpath": rec["archive_relpath"],
                **excerpts,
            })

    all_patients = b1_patients + batch2_patients
    # Hard invariant assertions
    assert len(all_patients) == 160
    assert len({p["patient_uid"] for p in all_patients}) == 160
    assert len({p["phase15_alias"] for p in all_patients}) == 160
    assert not ({p["patient_uid"] for p in batch2_patients} & locked_uids)
    assert not ({p["patient_uid"] for p in batch2_patients} & banned_old_uids)
    for p in all_patients:
        assert p["provisional_outcome_class"] != "OUTCOME_MISSING"
        if p["split"] == "TEST_TEMPORAL":
            assert p["confirm_year"] >= temporal_cutoff
        else:
            assert p["confirm_year"] < temporal_cutoff

    def _summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
        s_track = defaultdict(lambda: {"REPRESENTATIVE": 0, "ENRICHED": 0, "TOTAL": 0})
        s_out = defaultdict(lambda: defaultdict(int))
        s_sub = defaultdict(lambda: defaultdict(int))
        for r in rows:
            sp = r["split"]
            tr = r["subcohort_track"]
            s_track[sp][tr] += 1
            s_track[sp]["TOTAL"] += 1
            s_out[sp][r["provisional_outcome_class"]] += 1
            if r["provisional_outcome_class"] == "ADVERSE_ABORTED_EXPLORATION":
                s_sub[sp]["ABORTED_EXPLORATION_UNRESECTABLE"] += 1
            elif r["provisional_margin"] == "R2":
                s_sub[sp]["R2_RESECTION"] += 1
            elif r["provisional_outcome_class"] == "ADVERSE_EARLY_FAILURE":
                s_sub[sp]["ADVERSE_EARLY_FAILURE_R0_LE180D"] += 1
            elif r["provisional_margin"] == "R1":
                s_sub[sp]["R1_RESECTION"] += 1
            elif r["provisional_outcome_class"] == "FAVORABLE_R0_UNCOMPLICATED":
                s_sub[sp]["CONTROL_R0_UNCOMPLICATED"] += 1
            else:
                s_sub[sp]["NON_SURGICAL_OR_OTHER"] += 1
            if r["is_nat_conversion"]:
                s_sub[sp]["ENRICHED_NAT_CONVERSION_OVERLAP"] += 1
        return {
            "total_selected": len(rows),
            "representative_total": sum(r["subcohort_track"] == "REPRESENTATIVE" for r in rows),
            "enriched_total": sum(r["subcohort_track"] == "ENRICHED" for r in rows),
            "split_by_track": {k: dict(v) for k, v in s_track.items()},
            "split_by_outcome_class": {k: dict(v) for k, v in s_out.items()},
            "split_by_clinical_subgroup": {k: dict(v) for k, v in s_sub.items()},
            "val_gate_r0_anchors": sum(
                r["split"] == "VAL_GATE" and r["provisional_outcome_class"] == "FAVORABLE_R0_UNCOMPLICATED"
                for r in rows
            ),
            "needs_human_review_auto_flagged": sum(bool(r["needs_human_review"]) for r in rows),
        }

    full_summary = _summarize(all_patients)
    b1_summary = _summarize(b1_patients)
    b2_summary = _summarize(batch2_patients)

    # Verify exact requested N=160 split quotas
    assert full_summary["representative_total"] == 100
    assert full_summary["enriched_total"] == 60
    assert full_summary["split_by_track"]["DEV_EVOLUTION"] == {"REPRESENTATIVE": 20, "ENRICHED": 12, "TOTAL": 32}
    assert full_summary["split_by_track"]["VAL_GATE"] == {"REPRESENTATIVE": 16, "ENRICHED": 8, "TOTAL": 24}
    assert full_summary["split_by_track"]["TEST_HELD_OUT"] == {"REPRESENTATIVE": 32, "ENRICHED": 20, "TOTAL": 52}
    assert full_summary["split_by_track"]["TEST_TEMPORAL"] == {"REPRESENTATIVE": 32, "ENRICHED": 20, "TOTAL": 52}
    assert b2_summary["needs_human_review_auto_flagged"] == 0

    full_payload: dict[str, Any] = {
        "schema_version": "v3.0.2-phase15-n160-selection",
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "source_archive_dir": str(data_dir),
        "batch1_source_selection_file": str(Path(batch1_selection_path).resolve()),
        "batch1_source_selection_sha256": b1_payload.get("selection_sha256"),
        "batch2_seed": seed,
        "temporal_cutoff_year": temporal_cutoff,
        "clock_async_lab_delay_used_for_sampling": False,
        "batch1_split_by_track": b1_summary["split_by_track"],
        "batch2_summary": b2_summary,
        "selection_summary": full_summary,
        "patients": all_patients,
    }
    sel_text = json.dumps(full_payload, ensure_ascii=False, indent=2) + "\n"
    full_payload["selection_sha256"] = sha256(sel_text.encode("utf-8")).hexdigest()

    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    full_sel_path = out_dir / "phase15_n160_selection.json"
    b2_sel_path = out_dir / "batch2_100_selection.json"
    b2_csv_path = out_dir / "batch2_100_verification_sheet.csv"
    b2_md_path = out_dir / "batch2_100_verification_sheet.md"

    full_sel_path.write_text(json.dumps(full_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    b2_payload = {
        "schema_version": "v3.0.2-phase15-batch2-100-selection",
        "generated_at_utc": full_payload["generated_at_utc"],
        "parent_n160_selection_sha256": full_payload["selection_sha256"],
        "batch2_seed": seed,
        "temporal_cutoff_year": temporal_cutoff,
        "selection_summary": b2_summary,
        "patients": batch2_patients,
    }
    b2_sel_path.write_text(json.dumps(b2_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    csv_fields = [
        "seq_no", "phase15_alias", "cohort_batch", "patient_uid", "confirm_year", "confirm_date",
        "split", "subcohort_track", "sampling_stratum", "is_nat_conversion", "episode_harness_ready",
        "provisional_outcome_class", "provisional_margin", "provisional_aborted_reason",
        "planned_surgery", "actual_surgery_performed", "outcome_date_iso", "needs_human_review",
        "synoptic_margin_notes", "followup_summary", "op_document_types", "op_excerpt_title",
        "op_excerpt_date", "op_excerpt", "pathology_excerpt", "evidence_source_keys",
        "clinician_verified_outcome_class", "clinician_verified_margin",
        "clinician_verified_aborted_reason", "clinician_reviewer_id", "clinician_notes",
    ]
    with b2_csv_path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=csv_fields)
        writer.writeheader()
        for r in batch2_patients:
            writer.writerow({k: r.get(k, "") for k in csv_fields})
    os.chmod(b2_csv_path, 0o600)

    b2_md_path.write_text(_render_batch2_verification_md(batch2_patients, full_payload), encoding="utf-8")
    os.chmod(b2_md_path, 0o600)

    full_payload["output_paths"] = {
        "full_selection_json": str(full_sel_path),
        "batch2_selection_json": str(b2_sel_path),
        "batch2_verification_csv": str(b2_csv_path),
        "batch2_verification_md": str(b2_md_path),
    }
    return full_payload


if __name__ == "__main__":
    res = build_phase15_n160_selection()
    print(json.dumps({
        "selection_sha256": res["selection_sha256"],
        "selection_summary": res["selection_summary"],
        "batch2_summary": res["batch2_summary"],
        "output_paths": res["output_paths"],
    }, ensure_ascii=False, indent=2))
