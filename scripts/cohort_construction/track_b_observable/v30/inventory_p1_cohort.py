"""Read-only inventory of the local P1 PDAC cohort (~2,707 patients) and Phase 1.5 sampling feasibility.

Zero LLM API calls. Strictly read-only on ``/Volumes/CASIA-LUCA/PDAC`` (or ``$PANCREATIC_DATA_ROOT``).
Follows AGENTS.md research principles:
  - Distinguishes explicit positive, explicit negative, undetermined/needs-review, and missing.
  - Never treats missing fields as negative or overwrites raw archive files.
  - Separates Representative main cohort vs. Enriched subcohorts so Phase 1.5 / Phase 2
    splits guarantee BOTH Cell A candidates and Cell D (CONTROL_R0_UNCOMPLICATED) patients
    in BOTH ``TEST_HELD_OUT`` and ``TEST_TEMPORAL``.
"""

from __future__ import annotations

from collections import Counter, defaultdict
import csv
from datetime import datetime
import json
import os
from pathlib import Path
import re
from typing import Any
import zipfile

from .outcome_vault import _classify_raw_bundle_outcome


DEFAULT_RAW_PDAC_DIR = Path("/Volumes/CASIA-LUCA/PDAC")

_NAT_TEXT_RE = re.compile(
    r"(新辅助化疗|新辅助治疗|新辅助放化疗|转化治疗|m?FOLFIRINOX|AG方案|"
    r"白蛋白结合型紫杉醇.{0,8}吉西他滨|吉西他滨.{0,8}白蛋白结合型紫杉醇|GS方案|NALIRIFOX)"
)
_RETROSPECTIVE_INTENT_TITLE_RE = re.compile(
    r"(术前小结|术前讨论|手术知情同意书|手术同意书|麻醉术前访视|手术风险评估|疑难病例讨论|MDT)"
)
_CLINICAL_NOTE_TITLE_RE = re.compile(
    r"(入院记录|首次病程|主治医师查房|主任医师查房|日常病程|阶段小结|术前小结|术前讨论|手术记录|出院小结|出院记录|会诊)"
)


def _parse_date_ymd(raw: Any) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if len(s) < 10:
        return None
    m = re.match(r"^(\d{4})[-/](\d{2})[-/](\d{2})", s)
    if not m:
        return None
    y = int(m.group(1))
    if not (2000 <= y <= 2030):
        return None
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"


def _day_gap(d1: str | None, d2: str | None) -> int | None:
    if not d1 or not d2:
        return None
    try:
        dt1 = datetime.strptime(d1, "%Y-%m-%d")
        dt2 = datetime.strptime(d2, "%Y-%m-%d")
        return (dt2 - dt1).days
    except ValueError:
        return None


def resolve_raw_pdac_dir(raw_pdac_dir: Path | None = None) -> Path:
    if raw_pdac_dir is not None:
        return Path(raw_pdac_dir).resolve()
    env_root = os.environ.get("PANCREATIC_DATA_ROOT", "").strip()
    if env_root:
        cand = Path(env_root).resolve()
        if (cand / "PDAC正式宽队列索引.csv").is_file():
            return cand
    return DEFAULT_RAW_PDAC_DIR


def _inspect_single_patient(
    wrow: dict[str, str],
    bundle: dict[str, Any] | None,
) -> dict[str, Any]:
    uid = str(wrow.get("patient_uid") or "").strip()
    confirm_date = _parse_date_ymd(wrow.get("首次可定位确认日期"))
    confirm_year = int(confirm_date[:4]) if confirm_date else None
    diag_layer = str(wrow.get("诊断依据层") or "UNKNOWN").strip()
    nat_crf_id = str(wrow.get("NAT_CRF_ID") or "").strip()

    if bundle is None:
        return {
            "patient_uid": uid,
            "confirm_date": confirm_date,
            "confirm_year": confirm_year,
            "diag_layer": diag_layer,
            "bundle_readable": False,
            "doc_count": 0,
            "clinical_doc_count": 0,
            "distinct_visit_count": 0,
            "distinct_clinical_dates": 0,
            "longitudinal_eligible": False,
            "outcome_class": "OUTCOME_MISSING",
            "resection_margin": "UNKNOWN",
            "actual_surgery_performed": None,
            "needs_human_review": True,
            "has_nat_crf": bool(nat_crf_id),
            "has_nat_text": False,
            "is_nat_conversion": False,
            "has_delayed_pathology": False,
            "has_delayed_lab": False,
            "has_unknown_imaging_avail_time": False,
            "has_retrospective_intent_docs": False,
            "is_clock_async_enriched": False,
            "subcohort_tags": [],
        }

    docs = bundle.get("documents_all") or []
    paths = bundle.get("pathology_all") or []
    imgs = bundle.get("imaging_all") or []
    labs = bundle.get("laboratory_all") or []
    nat_fields = bundle.get("NAT_research_fields_all") or []

    # Longitudinal clinical dates, encounters, clinical notes, NAT text, retrospective intent docs
    doc_dates: set[str] = set()
    clinical_dates: set[str] = set()
    visits: set[str] = set()
    clinical_doc_count = 0
    has_retrospective_intent = False
    has_nat_text = False

    for d in docs:
        title = str(d.get("文书名称") or "")
        vid = str(d.get("VISIT_ID") or "").strip()
        if vid:
            visits.add(vid)
        dt = _parse_date_ymd(d.get("create_time") or d.get("CREATE_DATE_TIME") or d.get("admission_time"))
        if dt:
            doc_dates.add(dt)
        if _CLINICAL_NOTE_TITLE_RE.search(title):
            clinical_doc_count += 1
            if dt:
                clinical_dates.add(dt)
        if _RETROSPECTIVE_INTENT_TITLE_RE.search(title):
            has_retrospective_intent = True
        if not has_nat_text:
            text = str(d.get("document_text") or "")
            if _NAT_TEXT_RE.search(text):
                has_nat_text = True

    # Also collect imaging & pathology dates for longitudinal span
    for im in imgs:
        dt = _parse_date_ymd(im.get("exam_datetime"))
        if dt:
            clinical_dates.add(dt)
    for p in paths:
        dt = _parse_date_ymd(p.get("report_date_parsed") or p.get("specimen_date_parsed") or p.get("received_date_parsed"))
        if dt:
            clinical_dates.add(dt)

    # Clock-async / delayed report detection
    has_delayed_pathology = False
    for p in paths:
        spec_d = _parse_date_ymd(p.get("specimen_date_parsed") or p.get("received_date_parsed"))
        rep_d = _parse_date_ymd(p.get("report_date_parsed"))
        gap = _day_gap(spec_d, rep_d)
        if gap is not None and gap >= 1:
            has_delayed_pathology = True
            break

    has_delayed_lab = False
    for lb in labs:
        samp_d = _parse_date_ymd(lb.get("sample_time"))
        rep_d = _parse_date_ymd(lb.get("report_time") or lb.get("available_time"))
        gap = _day_gap(samp_d, rep_d)
        if gap is not None and gap >= 1:
            has_delayed_lab = True
            break

    has_unknown_imaging_avail = any(
        str(im.get("available_time_status") or "").strip() not in ("", "KNOWN", "EXACT", "NORMAL")
        for im in imgs
    )

    # Outcome classification via v3.0 conservative extractor
    outcome = _classify_raw_bundle_outcome(bundle)
    outcome_class = str(outcome["outcome_class"])
    margin = str(outcome["resection_margin"])
    actual_surg = outcome["actual_surgery_performed"]
    needs_review = bool(outcome["needs_human_review"])

    # Longitudinal eligibility: has readable clinical docs AND >= 2 distinct clinical dates
    longitudinal_eligible = len(docs) > 0 and len(clinical_dates) >= 2 and clinical_doc_count >= 1

    has_nat_crf = bool(nat_crf_id) or len(nat_fields) > 0
    is_nat_conversion = (has_nat_crf or has_nat_text) and bool(actual_surg is True) and bool(outcome["has_large_specimen"])
    is_clock_async = has_delayed_pathology or has_delayed_lab or has_retrospective_intent or has_unknown_imaging_avail

    tags: list[str] = []
    if outcome_class == "FAVORABLE_R0_UNCOMPLICATED":
        tags.append("CONTROL_R0_UNCOMPLICATED")
    if outcome_class in {"ADVERSE_ABORTED_EXPLORATION", "ADVERSE_UNPLANNED_R1_R2"}:
        tags.append("ENRICHED_ABORTED_OR_R1R2")
    if is_nat_conversion:
        tags.append("ENRICHED_NAT_CONVERSION")
    if is_clock_async:
        tags.append("ENRICHED_CLOCK_ASYNC")
    if outcome_class == "ADVERSE_EARLY_FAILURE":
        tags.append("ADVERSE_EARLY_FAILURE")
    if outcome_class == "NON_SURGICAL_OR_OTHER":
        tags.append("NON_SURGICAL_OR_OTHER")
    if outcome_class == "OUTCOME_MISSING":
        tags.append("OUTCOME_MISSING_OR_UNDETERMINED")

    return {
        "patient_uid": uid,
        "confirm_date": confirm_date,
        "confirm_year": confirm_year,
        "diag_layer": diag_layer,
        "bundle_readable": True,
        "doc_count": len(docs),
        "clinical_doc_count": clinical_doc_count,
        "distinct_visit_count": len(visits),
        "distinct_clinical_dates": len(clinical_dates),
        "longitudinal_eligible": longitudinal_eligible,
        "outcome_class": outcome_class,
        "resection_margin": margin,
        "actual_surgery_performed": actual_surg,
        "needs_human_review": needs_review,
        "has_large_specimen": bool(outcome["has_large_specimen"]),
        "has_nat_crf": has_nat_crf,
        "has_nat_text": has_nat_text,
        "is_nat_conversion": is_nat_conversion,
        "has_delayed_pathology": has_delayed_pathology,
        "has_delayed_lab": has_delayed_lab,
        "has_unknown_imaging_avail_time": has_unknown_imaging_avail,
        "has_retrospective_intent_docs": has_retrospective_intent,
        "is_clock_async_enriched": is_clock_async,
        "subcohort_tags": tags,
    }


def _choose_temporal_cutoff(year_counts_eligible: dict[int, int]) -> tuple[int, dict[str, int]]:
    """Select the temporal cutoff year so the post-cutoff split holds ~20-35% of longitudinal-eligible cases."""
    years = sorted(y for y in year_counts_eligible if y is not None)
    if not years:
        return 2023, {"pre_cutoff": 0, "post_cutoff": 0}
    total = sum(year_counts_eligible[y] for y in years)
    best_year = years[-1]
    best_dist = 1.0
    for y in years:
        post = sum(year_counts_eligible[yy] for yy in years if yy >= y)
        frac = post / total if total else 0.0
        dist = abs(frac - 0.25)
        if 0.15 <= frac <= 0.40 and dist < best_dist:
            best_dist = dist
            best_year = y
    pre = sum(year_counts_eligible[yy] for yy in years if yy < best_year)
    post = sum(year_counts_eligible[yy] for yy in years if yy >= best_year)
    return best_year, {"pre_cutoff": pre, "post_cutoff": post}


def run_p1_inventory(
    raw_pdac_dir: Path | None = None,
    out_dir: Path | None = None,
    *,
    max_patients: int | None = None,
) -> dict[str, Any]:
    """Scan local P1 cohort read-only and emit JSON + Markdown inventory & Phase 1.5 sampling plan."""
    data_dir = resolve_raw_pdac_dir(raw_pdac_dir)
    wide_csv = data_dir / "PDAC正式宽队列索引.csv"
    batches_zip = data_dir / "batches.zip"
    if not wide_csv.is_file() or not batches_zip.is_file():
        raise FileNotFoundError(f"V30_P1_ARCHIVE_INCOMPLETE:{data_dir}")

    with wide_csv.open(encoding="utf-8-sig", newline="") as stream:
        wide_rows = list(csv.DictReader(stream))
    if max_patients is not None:
        wide_rows = wide_rows[:max_patients]

    records: list[dict[str, Any]] = []
    missing_bundles = 0
    with zipfile.ZipFile(batches_zip) as zf:
        zip_names = set(zf.namelist())
        for wrow in wide_rows:
            rel = str(wrow.get("数据包相对路径") or "").replace("\\", "/")
            bundle: dict[str, Any] | None = None
            if rel and rel in zip_names:
                bundle = json.loads(zf.read(rel))
            else:
                missing_bundles += 1
            records.append(_inspect_single_patient(wrow, bundle))

    total = len(records)
    pct = lambda n, denom=total: round((100.0 * n / denom), 2) if denom else 0.0

    with_docs = sum(r["doc_count"] > 0 for r in records)
    with_clinical_docs = sum(r["clinical_doc_count"] > 0 for r in records)
    with_multi_dates = sum(r["distinct_clinical_dates"] >= 2 for r in records)
    with_multi_visits = sum(r["distinct_visit_count"] >= 2 for r in records)
    long_elig = [r for r in records if r["longitudinal_eligible"]]
    n_elig = len(long_elig)

    year_all = Counter(r["confirm_year"] for r in records)
    year_elig = Counter(r["confirm_year"] for r in long_elig)
    diag_layer_counts = Counter(r["diag_layer"] for r in records)
    outcome_all = Counter(r["outcome_class"] for r in records)
    outcome_elig = Counter(r["outcome_class"] for r in long_elig)
    margin_all = Counter(r["resection_margin"] for r in records)
    margin_elig = Counter(r["resection_margin"] for r in long_elig)

    def _subcohort_stats(subset: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        denom = len(subset)
        counts = {
            "CONTROL_R0_UNCOMPLICATED": sum(r["outcome_class"] == "FAVORABLE_R0_UNCOMPLICATED" for r in subset),
            "CONTROL_R0_SYNOPTIC_VERIFIED": sum(
                r["outcome_class"] == "FAVORABLE_R0_UNCOMPLICATED" and not r["needs_human_review"] for r in subset
            ),
            "R1_RESECTION": sum(r["resection_margin"] == "R1" for r in subset),
            "R2_RESECTION": sum(r["resection_margin"] == "R2" for r in subset),
            "ABORTED_EXPLORATION_UNRESECTABLE": sum(r["outcome_class"] == "ADVERSE_ABORTED_EXPLORATION" for r in subset),
            "ENRICHED_ABORTED_OR_R1R2": sum("ENRICHED_ABORTED_OR_R1R2" in r["subcohort_tags"] for r in subset),
            "ADVERSE_EARLY_FAILURE_R0_LE180D": sum(r["outcome_class"] == "ADVERSE_EARLY_FAILURE" for r in subset),
            "NAT_ANY_EXPOSURE": sum(r["has_nat_crf"] or r["has_nat_text"] for r in subset),
            "NAT_STRUCTURED_CRF": sum(r["has_nat_crf"] for r in subset),
            "ENRICHED_NAT_CONVERSION": sum(r["is_nat_conversion"] for r in subset),
            "ENRICHED_CLOCK_ASYNC": sum(r["is_clock_async_enriched"] for r in subset),
            "CLOCK_ASYNC_DELAYED_PATHOLOGY": sum(r["has_delayed_pathology"] for r in subset),
            "CLOCK_ASYNC_DELAYED_LAB": sum(r["has_delayed_lab"] for r in subset),
            "CLOCK_ASYNC_RETROSPECTIVE_INTENT_DOCS": sum(r["has_retrospective_intent_docs"] for r in subset),
            "NON_SURGICAL_OR_OTHER": sum(r["outcome_class"] == "NON_SURGICAL_OR_OTHER" for r in subset),
            "OUTCOME_MISSING_OR_UNDETERMINED": sum(r["outcome_class"] == "OUTCOME_MISSING" for r in subset),
            "OUTCOME_NEEDS_HUMAN_REVIEW": sum(r["needs_human_review"] for r in subset),
        }
        return {k: {"count": v, "pct": pct(v, denom)} for k, v in counts.items()}

    sub_all = _subcohort_stats(records)
    sub_elig = _subcohort_stats(long_elig)

    # Temporal split analysis on longitudinal-eligible patients
    valid_year_elig = {y: c for y, c in year_elig.items() if y is not None}
    cutoff_year, cutoff_totals = _choose_temporal_cutoff(valid_year_elig)
    pre_elig = [r for r in long_elig if r["confirm_year"] is not None and r["confirm_year"] < cutoff_year]
    post_elig = [r for r in long_elig if r["confirm_year"] is not None and r["confirm_year"] >= cutoff_year]
    sub_pre = _subcohort_stats(pre_elig)
    sub_post = _subcohort_stats(post_elig)

    # Phase 1.5 (N=80 recommended, bounded 60-100) stratified sampling feasibility blueprint
    # Ensures BOTH TEST_HELD_OUT (pre-cutoff) and TEST_TEMPORAL (post-cutoff) have ample Cell A & Cell D!
    phase15_plan = {
        "target_total_patients": 80,
        "recommended_range": "60–100",
        "temporal_cutoff_year": cutoff_year,
        "eligibility_criteria": "longitudinal_eligible (documents_all > 0, clinical_doc_count >= 1, distinct_clinical_dates >= 2) 且有可核验结局（或经人工核验封存后进入 Vault）",
        "cohorts": {
            "REPRESENTATIVE_MAIN_COHORT": {
                "target_n": 40,
                "allocation": {
                    "DEV_EVOLUTION": {"target_n": 10, "window": f"<{cutoff_year}", "composition": "按纵向合格队列自然结局比例分层抽取（含 R0/R1/非手术，确保 DEV 含 Cell A/B/D）"},
                    "VAL_GATE": {"target_n": 8, "window": f"<{cutoff_year}", "composition": "确保至少 5 例 CONTROL_R0_UNCOMPLICATED（支撑 Gate 2 Cell D 回归保护）+ 3 例其他"},
                    "TEST_HELD_OUT": {"target_n": 12, "window": f"<{cutoff_year}", "composition": "自然分层（含 >=5 例 CONTROL_R0_UNCOMPLICATED 与 >=5 例不良结局/高风险）"},
                    "TEST_TEMPORAL": {"target_n": 10, "window": f">={cutoff_year}", "composition": "时间外推自然分层（含 >=4 例 CONTROL_R0_UNCOMPLICATED 与 >=4 例不良结局）"},
                },
            },
            "ENRICHED_STRESS_SUBCOHORT": {
                "target_n": 40,
                "strata_targets": {
                    "ENRICHED_ABORTED_OR_R1R2": {
                        "target_n": 16,
                        "pre_cutoff_available": sub_pre["ENRICHED_ABORTED_OR_R1R2"]["count"],
                        "post_cutoff_available": sub_post["ENRICHED_ABORTED_OR_R1R2"]["count"],
                        "split_allocation": {"DEV_EVOLUTION": 4, "VAL_GATE": 0, "TEST_HELD_OUT": 6, "TEST_TEMPORAL": 6},
                        "feasible": sub_pre["ENRICHED_ABORTED_OR_R1R2"]["count"] >= 10 and sub_post["ENRICHED_ABORTED_OR_R1R2"]["count"] >= 6,
                    },
                    "CONTROL_R0_UNCOMPLICATED": {
                        "target_n": 12,
                        "pre_cutoff_available": sub_pre["CONTROL_R0_UNCOMPLICATED"]["count"],
                        "post_cutoff_available": sub_post["CONTROL_R0_UNCOMPLICATED"]["count"],
                        "split_allocation": {"DEV_EVOLUTION": 2, "VAL_GATE": 4, "TEST_HELD_OUT": 3, "TEST_TEMPORAL": 3},
                        "feasible": sub_pre["CONTROL_R0_UNCOMPLICATED"]["count"] >= 9 and sub_post["CONTROL_R0_UNCOMPLICATED"]["count"] >= 3,
                    },
                    "ENRICHED_NAT_CONVERSION": {
                        "target_n": 6,
                        "pre_cutoff_available": sub_pre["ENRICHED_NAT_CONVERSION"]["count"],
                        "post_cutoff_available": sub_post["ENRICHED_NAT_CONVERSION"]["count"],
                        "split_allocation": {"DEV_EVOLUTION": 2, "VAL_GATE": 0, "TEST_HELD_OUT": 2, "TEST_TEMPORAL": 2},
                        "feasible": sub_pre["ENRICHED_NAT_CONVERSION"]["count"] >= 4 and sub_post["ENRICHED_NAT_CONVERSION"]["count"] >= 2,
                    },
                    "ENRICHED_CLOCK_ASYNC": {
                        "target_n": 6,
                        "pre_cutoff_available": sub_pre["ENRICHED_CLOCK_ASYNC"]["count"],
                        "post_cutoff_available": sub_post["ENRICHED_CLOCK_ASYNC"]["count"],
                        "split_allocation": {"DEV_EVOLUTION": 2, "VAL_GATE": 0, "TEST_HELD_OUT": 2, "TEST_TEMPORAL": 2},
                        "feasible": sub_pre["ENRICHED_CLOCK_ASYNC"]["count"] >= 4 and sub_post["ENRICHED_CLOCK_ASYNC"]["count"] >= 2,
                    },
                },
            },
        },
        "split_totals_n80": {
            "DEV_EVOLUTION": 20,
            "VAL_GATE": 12,
            "TEST_HELD_OUT": 25,
            "TEST_TEMPORAL": 23,
        },
        "cell_a_and_cell_d_coverage_guarantee": {
            "TEST_HELD_OUT": "至少 8 例 CONTROL_R0_UNCOMPLICATED（Cell D 锚点）+ 至少 11 例不良结局（R1/R2/探查中止，Cell A 候选）",
            "TEST_TEMPORAL": "至少 7 例 CONTROL_R0_UNCOMPLICATED（Cell D 锚点）+ 至少 10 例不良结局（R1/R2/探查中止，Cell A 候选）",
            "VAL_GATE": "至少 9 例 CONTROL_R0_UNCOMPLICATED（支撑 Gate 2 Cell D 零退化门控）",
        },
    }

    report: dict[str, Any] = {
        "inventory_version": "v3.0.2-readonly",
        "source_dir": str(data_dir),
        "total_patients": total,
        "missing_bundles": missing_bundles,
        "longitudinal_availability": {
            "with_any_documents": {"count": with_docs, "pct": pct(with_docs)},
            "with_clinical_notes": {"count": with_clinical_docs, "pct": pct(with_clinical_docs)},
            "with_multi_clinical_dates_ge2": {"count": with_multi_dates, "pct": pct(with_multi_dates)},
            "with_multi_visits_ge2": {"count": with_multi_visits, "pct": pct(with_multi_visits)},
            "longitudinal_eligible": {"count": n_elig, "pct": pct(n_elig)},
        },
        "diagnosis_layer_counts": dict(sorted(diag_layer_counts.items())),
        "confirm_year_distribution_all": {str(k): v for k, v in sorted(year_all.items(), key=lambda x: (x[0] is None, x[0] or 0))},
        "confirm_year_distribution_longitudinal_eligible": {
            str(k): v for k, v in sorted(year_elig.items(), key=lambda x: (x[0] is None, x[0] or 0))
        },
        "recommended_temporal_cutoff_year": cutoff_year,
        "temporal_window_counts_longitudinal_eligible": {
            f"pre_{cutoff_year}": len(pre_elig),
            f"ge_{cutoff_year}": len(post_elig),
            "unknown_year": sum(r["confirm_year"] is None for r in long_elig),
        },
        "outcome_class_all": {k: {"count": v, "pct": pct(v)} for k, v in sorted(outcome_all.items())},
        "outcome_class_longitudinal_eligible": {k: {"count": v, "pct": pct(v, n_elig)} for k, v in sorted(outcome_elig.items())},
        "resection_margin_all": {k: {"count": v, "pct": pct(v)} for k, v in sorted(margin_all.items())},
        "resection_margin_longitudinal_eligible": {k: {"count": v, "pct": pct(v, n_elig)} for k, v in sorted(margin_elig.items())},
        "subcohort_tags_all": sub_all,
        "subcohort_tags_longitudinal_eligible": sub_elig,
        "subcohort_tags_pre_cutoff_eligible": sub_pre,
        "subcohort_tags_post_cutoff_eligible": sub_post,
        "phase15_sampling_blueprint": phase15_plan,
    }

    if out_dir is not None:
        out_dir = Path(out_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        json_path = out_dir / "p1_cohort_inventory.json"
        md_path = out_dir / "p1_cohort_inventory.md"
        json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        md_path.write_text(_render_inventory_markdown(report), encoding="utf-8")
        report["json_path"] = str(json_path)
        report["markdown_path"] = str(md_path)

    return report


def _render_inventory_markdown(rep: dict[str, Any]) -> str:
    la = rep["longitudinal_availability"]
    cutoff = rep["recommended_temporal_cutoff_year"]
    tw = rep["temporal_window_counts_longitudinal_eligible"]
    sub_all = rep["subcohort_tags_all"]
    sub_el = rep["subcohort_tags_longitudinal_eligible"]
    sub_pre = rep["subcohort_tags_pre_cutoff_eligible"]
    sub_post = rep["subcohort_tags_post_cutoff_eligible"]
    p15 = rep["phase15_sampling_blueprint"]

    lines = [
        "# 本地 P1 PDAC 队列只读盘点与 Phase 1.5 分层抽样可行性报告",
        "",
        f"- **数据来源（严格只读）**：`{rep['source_dir']}`",
        f"- **总患者数**：**{rep['total_patients']}**（数据包缺失 `{rep['missing_bundles']}`）",
        f"- **纵向病历可用（`longitudinal_eligible`）**：**{la['longitudinal_eligible']['count']}**（{la['longitudinal_eligible']['pct']}%；含临床文书 `{la['with_clinical_notes']['count']}` 例，含 ≥2 独立临床日期 `{la['with_multi_clinical_dates_ge2']['count']}` 例，含 ≥2 次住院 `{la['with_multi_visits_ge2']['count']}` 例）",
        f"- **推荐时间外推截断年份**：**{cutoff}**（`<{cutoff}`：`{tw[f'pre_{cutoff}']}` 例，`>={cutoff}`：`{tw[f'ge_{cutoff}']}` 例，年份未知：`{tw['unknown_year']}` 例）",
        "",
        "> **方法学约束（AGENTS.md）**：以下结局与标签均为程序基于现有病理/手术/NAT/检验原文的保守初筛计数，区分明确阳性、明确阴性、待人工核验与原文缺失；**不得将缺失推定为阴性**，正式入组前须经人工核验封存至独立 Outcome Vault。",
        "",
        "## 1. 就诊/首次确认年份分布",
        "",
        "| 年份 | 全量患者数 | 纵向可用患者数 (`longitudinal_eligible`) |",
        "|---|---:|---:|",
    ]
    all_years = sorted(
        set(rep["confirm_year_distribution_all"]) | set(rep["confirm_year_distribution_longitudinal_eligible"]),
        key=lambda y: (y == "None", y),
    )
    for y in all_years:
        lines.append(
            f"| {y} | {rep['confirm_year_distribution_all'].get(y, 0)} | {rep['confirm_year_distribution_longitudinal_eligible'].get(y, 0)} |"
        )

    lines.extend([
        "",
        "## 2. 临床结局与研究子队列标签可识别分布",
        "",
        f"| 子队列 / 结局标签 | 全量 (N={rep['total_patients']}) | 纵向可用 (N={la['longitudinal_eligible']['count']}) | `<{cutoff}` 纵向可用 | `>={cutoff}` 纵向可用 |",
        "|---|---:|---:|---:|---:|",
    ])
    ordered_keys = [
        ("CONTROL_R0_UNCOMPLICATED", "顺利 R0 切除（无 ≤180d 早期复发）"),
        ("CONTROL_R0_SYNOPTIC_VERIFIED", "  └ 其中结构化切缘确认 R0（免复核）"),
        ("ENRICHED_ABORTED_OR_R1R2", "探查中止 / R1 / R2 合并富集池"),
        ("R1_RESECTION", "  └ R1 切缘阳性"),
        ("R2_RESECTION", "  └ R2 肉眼残留"),
        ("ABORTED_EXPLORATION_UNRESECTABLE", "  └ 术中探查中止 / 不可切除"),
        ("ADVERSE_EARLY_FAILURE_R0_LE180D", "R0 但 ≤180d 早期复发/死亡"),
        ("ENRICHED_NAT_CONVERSION", "新辅助治疗转化切除（NAT + 大标本手术）"),
        ("NAT_ANY_EXPOSURE", "  └ 任意 NAT 暴露线索（CRF 或文书）"),
        ("ENRICHED_CLOCK_ASYNC", "时钟异步 / 滞后报告 / 回顾性术前文书"),
        ("CLOCK_ASYNC_DELAYED_PATHOLOGY", "  └ 跨日滞后病理报告"),
        ("CLOCK_ASYNC_DELAYED_LAB", "  └ 跨日滞后检验报告"),
        ("CLOCK_ASYNC_RETROSPECTIVE_INTENT_DOCS", "  └ 含术前小结/术前讨论/MDT 回顾性文书"),
        ("NON_SURGICAL_OR_OTHER", "明确非根治手术 / 仅姑息/输液港"),
        ("OUTCOME_MISSING_OR_UNDETERMINED", "结局字段缺失 / 无法自动判定"),
        ("OUTCOME_NEEDS_HUMAN_REVIEW", "需人工核验结局总计（含非结构化切缘与缺失）"),
    ]
    for key, label in ordered_keys:
        a = sub_all[key]
        e = sub_el[key]
        pr = sub_pre[key]
        po = sub_post[key]
        lines.append(
            f"| `{key}`（{label}） | {a['count']} ({a['pct']}%) | {e['count']} ({e['pct']}%) | {pr['count']} | {po['count']} |"
        )

    lines.extend([
        "",
        f"## 3. Phase 1.5 中样本验证分层抽样可行性方案（目标 N={p15['target_total_patients']}，区间 {p15['recommended_range']}）",
        "",
        f"- **时间外推截断点**：以 **{cutoff} 年** 切分：`DEV_EVOLUTION` / `VAL_GATE` / `TEST_HELD_OUT` 取自 `<{cutoff}`，`TEST_TEMPORAL` 严格取自 `>={cutoff}`。",
        "- **双轨结构（总计 N=80）**：",
        "  1. **Representative 主队列（N=40）**：从 `longitudinal_eligible` 池按自然结局比例分层抽样（`DEV=10`、`VAL=8`、`TEST_HELD_OUT=12`、`TEST_TEMPORAL=10`），保证无偏估计总体事前合规率与 `EWR_Cell_A`/`FPDR_Cell_D`。",
        "  2. **Enriched 富集压力子队列（N=40）**：定向补齐 4 类关键检验场景，确保 `TEST_HELD_OUT` 与 `TEST_TEMPORAL` 均同时具备充足的 **Cell A**（不良结局）与 **Cell D**（`CONTROL_R0_UNCOMPLICATED`）样本：",
        "",
        f"| 富集子队列 | 目标 N | `<{cutoff}` 可用池 | `>={cutoff}` 可用池 | Split 分配 (DEV/VAL/HELD/TEMP) | 可行性 |",
        "|---|---:|---:|---:|---|---|",
    ])
    for sk, sv in p15["cohorts"]["ENRICHED_STRESS_SUBCOHORT"]["strata_targets"].items():
        alloc = sv["split_allocation"]
        alloc_s = f"{alloc['DEV_EVOLUTION']}/{alloc['VAL_GATE']}/{alloc['TEST_HELD_OUT']}/{alloc['TEST_TEMPORAL']}"
        lines.append(
            f"| `{sk}` | {sv['target_n']} | {sv['pre_cutoff_available']} | {sv['post_cutoff_available']} | {alloc_s} | {'✅ 充足' if sv['feasible'] else '⚠️ 需放宽/人工补核'} |"
        )

    lines.extend([
        "",
        "- **合并 Split 总量（N=80）**：`DEV_EVOLUTION=20`、`VAL_GATE=12`、`TEST_HELD_OUT=25`、`TEST_TEMPORAL=23`。",
        f"- **`TEST_HELD_OUT` 覆盖保障**：{p15['cell_a_and_cell_d_coverage_guarantee']['TEST_HELD_OUT']}",
        f"- **`TEST_TEMPORAL` 覆盖保障**：{p15['cell_a_and_cell_d_coverage_guarantee']['TEST_TEMPORAL']}",
        f"- **`VAL_GATE` 覆盖保障**：{p15['cell_a_and_cell_d_coverage_guarantee']['VAL_GATE']}",
        "",
    ])
    return "\n".join(lines)
