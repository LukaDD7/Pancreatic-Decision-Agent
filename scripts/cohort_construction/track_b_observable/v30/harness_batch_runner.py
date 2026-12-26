"""v3.0.2 Single-Model (MiniMax-M4) LLM Episode Harness Batch Runner with Step-Up Concurrency & Resume.

Strictly isolated under ``scripts/cohort_construction/track_b_observable/v30/`` (zero modification
to historical Episode Harness or v0.8 files).

Key guarantees:
  - Single Episode Harness model locked to ``MiniMax-M4`` on ``http://106.14.38.45:10006/v1``
    using ``V30_MINIMAX_API_KEY`` with ``reasoning_effort="low"``, ``temperature=0.6``.
  - Both the probe and worker accept only the locked gateway and model.
  - Invokes the frozen Track-A Dec 15 LLM Episode Harness
    (``code-empty-assistant-repair-20261215``, commit ``7567a66``):
    Source Filter -> Discovery -> Construction V6 (+ auto-repair) -> Evidence Visibility (+ auto-repair)
    -> Episode Materialization -> ``freeze_general_user_inputs`` -> v3.0 purified ``packet.json``.
  - Per-patient subprocess isolation, per-patient ``--resume``, step-up concurrency (3 -> 6 -> 8 -> 10)
    with automatic rate-limit/timeout step-down backoff, and zero outcome leakage verification.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, closing
import csv
from datetime import UTC, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
from statistics import median
import subprocess
import sys
import time
import traceback
from typing import Any
from uuid import uuid4
import zipfile


REPO_ROOT = Path(__file__).resolve().parents[4]
DEFAULT_HARNESS_FROZEN_CODE = (
    REPO_ROOT.parent
    / "PDAC_Episode_Harness_Dev"
    / "private"
    / "track-a-expansion-20261214"
    / "code-empty-assistant-repair-20261215"
)
DEFAULT_RAW_PDAC_DIR = Path("/Volumes/CASIA-LUCA/PDAC")
DEFAULT_MINIMAX_BASE_URL = "http://106.14.38.45:10006/v1"
LEGACY_MINIMAX_BASE_URL = DEFAULT_MINIMAX_BASE_URL
DEFAULT_BOYU_BASE_URL = "https://apicz.boyuerichdata.com/v1"
DEFAULT_MINIMAX_BASE_URL = DEFAULT_BOYU_BASE_URL
ALLOWED_MINIMAX_BASE_URLS = frozenset({DEFAULT_BOYU_BASE_URL, LEGACY_MINIMAX_BASE_URL})
DEFAULT_MINIMAX_MODEL = "MiniMax-M4"
DEFAULT_MINIMAX_API_KEY_ENV = "BOYU_API_KEY"
DEFAULT_MINIMAX_BACKUP_KEY_ENV: str | None = None
DEFAULT_REASONING_EFFORT = "low"
DEFAULT_TEMPERATURE = 0.6
DEFAULT_CONTEXT_TOKENS = 500_000
DEFAULT_MAX_OUTPUT_TOKENS = 32_768
DEFAULT_TIMEOUT_SECONDS = 360.0
DEFAULT_TRANSPORT_MODE = "stream"
DEFAULT_STREAM_IDLE_TIMEOUT_SECONDS = 120.0
DEFAULT_MAX_IN_WORKER_RETRY_AFTER_SECONDS = 60.0
DEFAULT_HTTP_MAX_ATTEMPTS = 3
DEFAULT_MAX_STEPS_PER_TURN = 48
DELIVERY_CLOCK_SCHEMA_VERSION = "v3_imaging_supp_and_lab_report"
IMAGING_REPORT_TIME_CSV_ENV = "PDAC_IMAGING_REPORT_TIME_CSV"
DEFAULT_IMAGING_REPORT_TIME_CSV_NAME = "报告时间补充表.csv"
REQUIRED_IMAGING_REPORT_TIME_COLUMNS = frozenset({
    "patient_uid",
    "index_report_uid",
    "报告日期",
    "报告时间",
    "审核日期",
    "审核时间",
})

GENERAL_QUESTION = (
    "围绕患者的根治性切除管理目标，根据截至当前时点已获得的临床信息及此前决策历史，"
    "重新评估患者当前状态，并确定现阶段合理的管理方向、行动及后续条件。"
)

FORBIDDEN_OUTCOME_FIELD_NAMES = frozenset({
    "IsolatedOutcomeRecord",
    "outcome_class",
    "planned_surgery",
    "actual_surgery_performed",
    "resection_margin",
    "aborted_reason_code",
    "outcome_date_iso",
    "source_table_sha256",
    "outcomes_sealed",
    "vault.sha256",
    "NAT_outcome_summary_analysis_only",
    "followup_analysis_only",
    "subcohort_tags",
    "subcohort_track",
    "sampling_stratum",
    "provisional_margin",
})

FORBIDDEN_OUTCOME_ENUM_LITERALS = frozenset({
    "ADVERSE_ABORTED_EXPLORATION",
    "ADVERSE_UNPLANNED_R1_R2",
    "ADVERSE_EARLY_FAILURE",
    "FAVORABLE_R0_UNCOMPLICATED",
    "NON_SURGICAL_OR_OTHER",
    "OUTCOME_MISSING",
    "OCCULT_METASTASIS",
    "VASCULAR_INVOLVEMENT",
    "PHYSIOLOGIC_UNFIT",
    "ENRICHED_ABORTED_OR_R1R2",
    "ENRICHED_NAT_CONVERSION",
    "CONTROL_R0_UNCOMPLICATED",
})


def _locked_gateway(base_url: str, model: str) -> str:
    endpoint = base_url.rstrip("/")
    if endpoint not in ALLOWED_MINIMAX_BASE_URLS:
        raise ValueError("V30_FORBIDDEN_PROVIDER_CHANNEL:locked_gateway_required")
    if model != DEFAULT_MINIMAX_MODEL:
        raise ValueError("V30_FORBIDDEN_HARNESS_MODEL:MiniMax-M4_required")
    return endpoint


def _load_env_local(repo_root: Path = REPO_ROOT) -> dict[str, str]:
    env_file = repo_root / ".env.local"
    loaded: dict[str, str] = {}
    if not env_file.is_file():
        return loaded
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and "$" not in v and "`" not in v:
            loaded[k] = v
    return loaded


def _resolve_minimax_key(api_key_env: str = DEFAULT_MINIMAX_API_KEY_ENV) -> str:
    if api_key_env.strip().upper() == "DASHSCOPE_API_KEY":
        raise ValueError("V30_FORBIDDEN_PROVIDER_CHANNEL:dashscope")
    val = _load_env_local().get(api_key_env, "").strip()
    if not val:
        val = os.environ.get(api_key_env, "").strip()
    if not val:
        raise RuntimeError(f"V30_MISSING_API_KEY:{api_key_env}")
    return val


def _assert_no_outcome_fields_in_packet(payload: Any, context_label: str) -> None:
    def _walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                ks = str(k)
                if ks in FORBIDDEN_OUTCOME_FIELD_NAMES:
                    raise ValueError(f"V30_OUTCOME_FIELD_LEAKAGE:{context_label}:{path}.{ks}")
                for lit in FORBIDDEN_OUTCOME_ENUM_LITERALS:
                    if lit in ks:
                        raise ValueError(f"V30_OUTCOME_ENUM_KEY_LEAKAGE:{context_label}:{path}.{ks}")
                _walk(v, f"{path}.{ks}")
        elif isinstance(node, (list, tuple)):
            for i, item in enumerate(node):
                _walk(item, f"{path}[{i}]")
        elif isinstance(node, str):
            for fn in FORBIDDEN_OUTCOME_FIELD_NAMES:
                if fn in node:
                    raise ValueError(f"V30_OUTCOME_FIELD_STRING_LEAKAGE:{context_label}:{path}:{fn}")
            for lit in FORBIDDEN_OUTCOME_ENUM_LITERALS:
                if lit in node:
                    raise ValueError(f"V30_OUTCOME_ENUM_LEAKAGE:{context_label}:{path}:{lit}")

    _walk(payload, "$")


_DOC_HEADER_TIME_RE = re.compile(
    r"^(\d{4}[-/]\d{1,2}[-/]\d{1,2}[T\s]+\d{1,2}:\d{2}(?::\d{2})?)(?:[\s\u3000]|$)"
)
_DOC_RECORD_TIME_RE = re.compile(
    r"记录时间[：:]\s*(\d{4}[-/]\d{1,2}[-/]\d{1,2}[T\s]+\d{1,2}:\d{2}(?::\d{2})?)"
)


def _extract_document_body_record_time(text: str) -> str | None:
    """Extract explicit leading header or '记录时间' timestamp from a clinical note body."""
    non_empty = [line.strip() for line in text.splitlines() if line.strip()][:4]
    if not non_empty:
        return None
    m_head = _DOC_HEADER_TIME_RE.match(non_empty[0])
    if m_head:
        return m_head.group(1)
    for line in non_empty:
        m_rec = _DOC_RECORD_TIME_RE.search(line)
        if m_rec:
            return m_rec.group(1)
    return None


def _clock_precision(raw: str | None) -> tuple[str | None, str | None]:
    """Parse timestamp to ISO string and canonical UPPERCASE precision expected by frozen evidence_visibility."""
    if raw is None:
        return None, None
    s = str(raw).strip()
    if not s:
        return None, None
    m_sec = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})[T\s]+(\d{1,2}):(\d{2}):(\d{2})", s)
    if m_sec:
        y, mo, d, h, mi, se = (int(x) for x in m_sec.groups())
        return f"{y:04d}-{mo:02d}-{d:02d} {h:02d}:{mi:02d}:{se:02d}", "SECOND"
    m_min = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})[T\s]+(\d{1,2}):(\d{2})", s)
    if m_min:
        y, mo, d, h, mi = (int(x) for x in m_min.groups())
        return f"{y:04d}-{mo:02d}-{d:02d} {h:02d}:{mi:02d}:00", "MINUTE"
    m_day = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})", s)
    if m_day:
        y, mo, d = (int(x) for x in m_day.groups())
        return f"{y:04d}-{mo:02d}-{d:02d}", "DAY"
    return None, None


def _make_clock(
    field_label: str,
    raw_value: Any,
    *,
    role: str,
    mapping_status: str | None = None,
    source_field: str | None = None,
) -> dict[str, Any]:
    raw_str = str(raw_value).strip() if raw_value not in (None, "") else None
    parsed, prec = _clock_precision(raw_str)
    return {
        "field_label": field_label,
        "parsed_value": parsed,
        "original_value_as_permitted": parsed or raw_str,
        "role": role,
        "raw_value": raw_str,
        "precision": prec,
        "status": "OBSERVED" if parsed else "NOT_DELIVERED",
        "mapping_status": mapping_status,
        "source_field": source_field,
    }


def _combine_supp_date_time(date_raw: Any, time_raw: Any) -> str | None:
    d = str(date_raw or "").strip()
    t = str(time_raw or "").strip()
    if not d:
        return None
    combined = d if (" " in d or "T" in d or not t) else f"{d} {t}"
    parsed, _ = _clock_precision(combined)
    return parsed


def resolve_imaging_report_time_csv(
    explicit_path: Path | None = None,
    *,
    raw_pdac_dir: Path = DEFAULT_RAW_PDAC_DIR,
    repo_root: Path = REPO_ROOT,
) -> Path:
    """Resolve mandatory 报告时间补充表.csv or fail fast before starting Episode Harness."""
    candidates: list[tuple[str, Path]] = []
    if explicit_path is not None:
        p = Path(explicit_path).expanduser().resolve()
        if p.is_file():
            return p
        raise FileNotFoundError(
            f"V30_MISSING_IMAGING_REPORT_TIME_SUPPLEMENT: 指定的影像报告时间补充表不存在: {p}。"
            f"请通过 --imaging-report-time-csv 或环境变量 {IMAGING_REPORT_TIME_CSV_ENV} 指定有效的 "
            f"{DEFAULT_IMAGING_REPORT_TIME_CSV_NAME}，否则拒绝启动 Episode Harness。"
        )
    env_val = _load_env_local(repo_root).get(IMAGING_REPORT_TIME_CSV_ENV, "").strip() or os.environ.get(
        IMAGING_REPORT_TIME_CSV_ENV, ""
    ).strip()
    if env_val:
        candidates.append((f"env:{IMAGING_REPORT_TIME_CSV_ENV}", Path(env_val).expanduser().resolve()))
    candidates.append((
        "repo:private/supplements",
        (repo_root / "private" / "supplements" / DEFAULT_IMAGING_REPORT_TIME_CSV_NAME).resolve(),
    ))
    candidates.append((
        "raw_pdac_dir",
        (Path(raw_pdac_dir).expanduser() / DEFAULT_IMAGING_REPORT_TIME_CSV_NAME).resolve(),
    ))
    for _, cand in candidates:
        if cand.is_file():
            return cand
    searched = ", ".join(f"{label}={path}" for label, path in candidates)
    raise FileNotFoundError(
        f"V30_MISSING_IMAGING_REPORT_TIME_SUPPLEMENT: 未找到必需的影像报告时间补充表 "
        f"({DEFAULT_IMAGING_REPORT_TIME_CSV_NAME})，已拒绝启动 Episode Harness（防止跨平台迁移时静默丢失影像报告时间戳）。"
        f"已检查路径: [{searched}]。请通过 --imaging-report-time-csv <path>、环境变量 "
        f"{IMAGING_REPORT_TIME_CSV_ENV}=<path>，或将文件放置于 private/supplements/{DEFAULT_IMAGING_REPORT_TIME_CSV_NAME} 后重试。"
    )


def load_imaging_report_time_supplement(
    csv_path: Path,
    *,
    patient_uid: str | None = None,
) -> dict[str, Any]:
    """Validate and load 报告时间补充表.csv into lookup indices (optionally filtered to one patient_uid)."""
    csv_path = Path(csv_path).expanduser().resolve()
    if not csv_path.is_file():
        raise FileNotFoundError(
            f"V30_MISSING_IMAGING_REPORT_TIME_SUPPLEMENT: 文件不存在: {csv_path}"
        )
    raw_bytes = csv_path.read_bytes()
    if not raw_bytes.strip():
        raise ValueError(
            f"V30_EMPTY_IMAGING_REPORT_TIME_SUPPLEMENT: 影像报告时间补充表为空: {csv_path}"
        )
    file_sha = hashlib.sha256(raw_bytes).hexdigest()
    by_uid_report: dict[tuple[str, str], dict[str, Any]] = {}
    by_uid_exam: dict[tuple[str, str, str], dict[str, Any]] = {}
    total_rows = 0
    reported_rows = 0
    verified_rows = 0
    target_uid = str(patient_uid).strip() if patient_uid else None
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        cols = set(reader.fieldnames or ())
        missing_cols = sorted(REQUIRED_IMAGING_REPORT_TIME_COLUMNS - cols)
        if missing_cols:
            raise ValueError(
                f"V30_INVALID_IMAGING_REPORT_TIME_SUPPLEMENT: 缺少必需列 {missing_cols} (file={csv_path})"
            )
        for row in reader:
            total_rows += 1
            rep = _combine_supp_date_time(row.get("报告日期"), row.get("报告时间"))
            ver = _combine_supp_date_time(row.get("审核日期"), row.get("审核时间"))
            if rep:
                reported_rows += 1
            if ver:
                verified_rows += 1
            p_uid = str(row.get("patient_uid") or "").strip()
            if target_uid and p_uid != target_uid:
                continue
            r_uid = str(row.get("index_report_uid") or "").strip()
            exam_no = str(row.get("原影像或检查编号") or "").strip()
            exam_dt_raw = str(row.get("原检查日期时间") or "").strip()
            exam_dt_norm, _ = _clock_precision(exam_dt_raw)
            entry = {
                "reported": rep,
                "verified": ver,
                "match_status": str(row.get("匹配状态") or "").strip(),
            }
            if p_uid and r_uid:
                by_uid_report[(p_uid, r_uid)] = entry
            if p_uid and exam_no and (exam_dt_norm or exam_dt_raw):
                by_uid_exam[(p_uid, exam_no, exam_dt_norm or exam_dt_raw)] = entry
    if total_rows == 0 or reported_rows == 0:
        raise ValueError(
            f"V30_EMPTY_IMAGING_REPORT_TIME_SUPPLEMENT: 影像报告时间补充表无有效报告时间记录 "
            f"(rows={total_rows}, reported_rows={reported_rows}, file={csv_path})"
        )
    return {
        "path": str(csv_path),
        "sha256": file_sha,
        "total_rows": total_rows,
        "reported_rows": reported_rows,
        "verified_rows": verified_rows,
        "by_uid_report": by_uid_report,
        "by_uid_exam": by_uid_exam,
    }


def project_raw_bundle_to_delivery(
    bundle: dict[str, Any],
    bundle_sha256: str,
    runner_alias: str,
    delivery_root: Path,
    *,
    patient_uid: str | None = None,
    imaging_report_time_supplement: dict[str, Any] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Convert raw CASIA-PDAC patient_source_bundle.json into Track-A schema-aliased delivery package."""
    sources: list[dict[str, Any]] = []
    seen_identities: set[tuple[str, str]] = set()
    counts = Counter()

    def _add_source(
        raw_key: str,
        text: str,
        kind: str,
        title: str,
        clocks: list[dict[str, Any]],
    ) -> None:
        if not isinstance(text, str) or not text.strip():
            return
        text_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        version = f"sha256:{text_sha}"
        key = raw_key
        suffix = 0
        while (key, version) in seen_identities:
            suffix += 1
            key = f"{raw_key}#{suffix}"
        seen_identities.add((key, version))
        sources.append({
            "key": key,
            "version": version,
            "text": text,
            "text_sha256": text_sha,
            "type": kind,
            "channel": "ORIGINAL",
            "clinical_source_type": kind,
            "source_title": title or kind,
            "clocks": clocks,
        })
        counts[kind] += 1

    # 1. Clinical documents
    for idx, d in enumerate(bundle.get("documents_all") or []):
        text = str(d.get("document_text") or "")
        if not text.strip():
            continue
        title = str(d.get("文书名称") or "临床文书").strip()
        base_key = str(d.get("source_record_key") or d.get("row_hash") or f"doc-{idx:04d}")[:24]
        body_time = _extract_document_body_record_time(text)
        clocks = [
            _make_clock(
                "body_record_time",
                body_time,
                role="DOCUMENTED_IN_BODY",
                mapping_status="EXTRACTED_FROM_HEADER" if body_time else "NOT_PRESENT_IN_HEADER",
            ),
            _make_clock(
                "source_create_time",
                d.get("create_time") or d.get("CREATE_DATE_TIME"),
                role="CREATED",
                source_field="create_time",
            ),
            _make_clock(
                "encounter_admission_time",
                d.get("admission_time") or d.get("ADMISSION_DATE_TIME"),
                role="ADMITTED",
                source_field="admission_time",
            ),
        ]
        _add_source(base_key, text, "document", title, clocks)

    # 2. Imaging reports (joined with 报告时间补充表.csv when supplied)
    supp_by_uid_report = (imaging_report_time_supplement or {}).get("by_uid_report") or {}
    supp_by_uid_exam = (imaging_report_time_supplement or {}).get("by_uid_exam") or {}
    bundle_uid = str(
        patient_uid
        or bundle.get("patient_uid")
        or (bundle.get("patient_summary") or {}).get("patient_uid")
        or ""
    ).strip()
    imaging_supp_stats = {
        "total_imaging": 0,
        "matched_rows": 0,
        "reported_populated": 0,
        "verified_populated": 0,
        "missing_report_time": 0,
    }
    for idx, im in enumerate(bundle.get("imaging_all") or []):
        findings = str(im.get("original_findings") or "").strip()
        impr = str(im.get("original_impression") or "").strip()
        if not findings and not impr:
            continue
        imaging_supp_stats["total_imaging"] += 1
        text = f"[original_findings]\n{findings}\n[original_impression]\n{impr}"
        title = str(im.get("exam_method") or "影像报告").strip()
        rep_uid = str(im.get("index_report_uid") or "").strip()
        base_key = (rep_uid or f"img-{idx:04d}")[:24]
        exam_raw = im.get("exam_datetime")
        rep_raw = im.get("report_datetime") or im.get("available_time")
        avail_status = str(im.get("available_time_status") or "")
        if "未认证" in avail_status or "UNKNOWN" in avail_status.upper():
            rep_raw = None
        rep_mapping = "MAPPED_FROM_NAMED_EXPORT_FIELD" if rep_raw else "NOT_MAPPED_NO_NAMED_FIELD_IN_PROVIDED_ROW"
        rep_source_field = "report_datetime" if rep_raw else None
        ver_raw = None
        ver_mapping = "NOT_MAPPED_NO_NAMED_FIELD_IN_PROVIDED_ROW"
        ver_source_field = None

        p_uid = str(im.get("patient_uid") or bundle_uid).strip()
        supp_hit = supp_by_uid_report.get((p_uid, rep_uid)) if (p_uid and rep_uid) else None
        if supp_hit is None and p_uid:
            exam_no = str(im.get("exam_no_raw") or im.get("原影像或检查编号") or "").strip()
            exam_dt_norm, _ = _clock_precision(str(exam_raw or "").strip())
            if exam_no and (exam_dt_norm or exam_raw):
                supp_hit = supp_by_uid_exam.get((p_uid, exam_no, exam_dt_norm or str(exam_raw).strip()))
        if supp_hit is not None:
            imaging_supp_stats["matched_rows"] += 1
            if supp_hit.get("reported"):
                rep_raw = supp_hit["reported"]
                rep_mapping = "MAPPED_FROM_IMAGING_REPORT_TIME_SUPPLEMENT"
                rep_source_field = "报告时间补充表.报告日期+报告时间"
            if supp_hit.get("verified"):
                ver_raw = supp_hit["verified"]
                ver_mapping = "MAPPED_FROM_IMAGING_REPORT_TIME_SUPPLEMENT"
                ver_source_field = "报告时间补充表.审核日期+审核时间"
        if rep_raw:
            imaging_supp_stats["reported_populated"] += 1
        else:
            imaging_supp_stats["missing_report_time"] += 1
        if ver_raw:
            imaging_supp_stats["verified_populated"] += 1
        clocks = [
            _make_clock(
                "exam_time",
                exam_raw,
                role="EXAMINED",
                mapping_status="MAPPED_FROM_NAMED_EXPORT_FIELD" if exam_raw else "NOT_MAPPED_NO_NAMED_FIELD_IN_PROVIDED_ROW",
                source_field="exam_datetime" if exam_raw else None,
            ),
            _make_clock(
                "report_time",
                rep_raw,
                role="REPORTED",
                mapping_status=rep_mapping,
                source_field=rep_source_field,
            ),
            _make_clock("report_date", None, role="REPORTED", mapping_status="NOT_MAPPED_NO_NAMED_FIELD_IN_PROVIDED_ROW"),
            _make_clock("issued", None, role="REPORTED", mapping_status="NOT_MAPPED_NO_NAMED_FIELD_IN_PROVIDED_ROW"),
            _make_clock(
                "verified_time",
                ver_raw,
                role="VERIFIED",
                mapping_status=ver_mapping,
                source_field=ver_source_field,
            ),
        ]
        _add_source(base_key, text, "imaging", title, clocks)

    # 3. Laboratory rows (prefer laboratory_original_L1_all, fallback to laboratory_all)
    labs = bundle.get("laboratory_original_L1_all") or bundle.get("laboratory_all") or []
    for idx, lb in enumerate(labs):
        iname = str(lb.get("检验项目名称") or lb.get("item_name") or "").strip()
        rval = str(lb.get("检验结果值") if lb.get("检验结果值") not in (None, "") else (lb.get("result_raw") or "")).strip()
        if not iname and not rval:
            continue
        unit = str(lb.get("检验结果单位") or lb.get("unit_raw") or "").strip()
        flag = str(lb.get("结果正常标志") or lb.get("source_abnormal_flag") or "").strip()
        sample_t = lb.get("送检时间") or lb.get("sample_time") or lb.get("event_time")
        report_t = lb.get("报告时间") or lb.get("report_time") or lb.get("available_time")
        ref = str(lb.get("检验参考值") or lb.get("reference_raw") or "").strip()
        order_no = str(lb.get("检验单号") or "").strip()
        specimen = str(lb.get("标本") or "").strip()
        text = (
            f"[检验项目名称]\n{iname}\n"
            f"[检验结果值]\n{rval}\n"
            f"[检验结果单位]\n{unit}\n"
            f"[结果正常标志]\n{flag}\n"
            f"[送检时间]\n{sample_t or ''}\n"
            f"[报告时间]\n{report_t or ''}\n"
            f"[检验参考值]\n{ref}\n"
            f"[检验单号]\n{order_no}\n"
            f"[标本]\n{specimen}"
        )
        raw_id = str(lb.get("row_hash") or lb.get("source_record_key") or lb.get("event_id") or f"lab-{idx:05d}")
        base_key = hashlib.sha256(f"lab:{idx}:{raw_id}".encode("utf-8")).hexdigest()[:24]
        clocks = [
            _make_clock("sample_time", sample_t, role="SAMPLED", source_field="送检时间"),
            _make_clock("report_time", report_t, role="REPORTED", source_field="报告时间"),
        ]
        _add_source(base_key, text, "lab", iname or "检验项目", clocks)

    # 4. Pathology reports (prefer pathology_source_rows_all, fallback to pathology_all)
    paths = bundle.get("pathology_source_rows_all") or bundle.get("pathology_all") or []
    for idx, p in enumerate(paths):
        parts = [
            ("病理号", p.get("病理号")),
            ("标本类型", p.get("标本类型")),
            ("标本名称", p.get("标本名称")),
            ("临床诊断", p.get("临床诊断")),
            ("收到日期", p.get("收到日期") or p.get("received_date_parsed")),
            ("取材日期", p.get("取材日期") or p.get("specimen_date_parsed")),
            ("报告日期", p.get("报告日期") or p.get("report_date_parsed")),
            ("肉眼所见", p.get("肉眼所见")),
            ("镜下所见", p.get("镜下所见")),
            ("病理诊断", p.get("病理诊断")),
        ]
        if p.get("补充意见1"):
            parts.append(("补充意见1", p.get("补充意见1")))
        if p.get("补充意见2"):
            parts.append(("补充意见2", p.get("补充意见2")))
        text = "\n".join(f"[{k}]\n{str(v or '').strip()}" for k, v in parts)
        if not any(str(v or "").strip() for _, v in parts):
            continue
        raw_id = str(p.get("source_record_key") or p.get("pathology_record_uid") or f"path-{idx:04d}")
        base_key = hashlib.sha256(f"path:{idx}:{raw_id}".encode("utf-8")).hexdigest()[:24]
        rep_t = p.get("report_date_parsed") or p.get("报告日期")
        spec_t = p.get("specimen_date_parsed") or p.get("取材日期") or p.get("received_date_parsed") or p.get("收到日期")
        clocks = [
            _make_clock("specimen_time", spec_t, role="SAMPLED", source_field="取材日期"),
            _make_clock("report_time", rep_t, role="REPORTED", source_field="报告日期"),
        ]
        _add_source(base_key, text, "pathology", "原始病理报告", clocks)

    delivery_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    annex_path = delivery_root / "annex" / runner_alias / "aliased_sources.json"
    annex_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    delivery_obj = {
        "classification": "PRIVATE_V302_MINIMAX_M4_EPISODE_HARNESS_DELIVERY",
        "patient_alias": runner_alias,
        "source_package_version": "casia-pdac-v302-minimax-m4",
        "source_bundle_sha256": bundle_sha256,
        "sources": sources,
    }
    raw_bytes = (json.dumps(delivery_obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    annex_path.write_bytes(raw_bytes)
    annex_sha = hashlib.sha256(raw_bytes).hexdigest()

    pkg_dir = delivery_root / "packaging"
    pkg_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    rel_file = f"annex/{runner_alias}/aliased_sources.json"
    index_obj = {
        "schema_version": 1,
        "package_classification": "PRIVATE_V302_MINIMAX_M4_SOURCE_DELIVERY",
        "authorized_aliases": [runner_alias],
        "files": [
            {
                "file": rel_file,
                "sha256": annex_sha,
                "byte_size": len(raw_bytes),
            }
        ],
    }
    (pkg_dir / "delivery_file_index.json").write_text(
        json.dumps(index_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return annex_path, {
        "runner_alias": runner_alias,
        "delivery_clock_schema_version": DELIVERY_CLOCK_SCHEMA_VERSION,
        "delivery_file_sha256": annex_sha,
        "delivery_bytes": len(raw_bytes),
        "source_counts": dict(counts),
        "total_sources": len(sources),
        "imaging_report_time_supplement_path": (imaging_report_time_supplement or {}).get("path"),
        "imaging_report_time_supplement_sha256": (imaging_report_time_supplement or {}).get("sha256"),
        "imaging_supplement_stats": imaging_supp_stats,
    }


def _collect_call_metrics(run_dirs: list[Path]) -> dict[str, Any]:
    total_calls = 0
    provider_calls = 0
    cache_hits = 0
    prompt_tokens = 0
    cached_prompt_tokens = 0
    completion_tokens = 0
    reasoning_tokens = 0
    total_tokens = 0
    http_429 = 0
    http_503 = 0
    http_5xx = 0
    timeouts = 0
    errors: list[str] = []
    by_stage = Counter()
    http_attempts = 0
    usage_reported_attempts = 0
    retry_not_before = 0.0
    for d in run_dirs:
        cj = d / "calls.jsonl"
        for line in cj.read_text(encoding="utf-8").splitlines() if cj.is_file() else ():
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            total_calls += 1
            by_stage[str(row.get("stage") or "unknown")] += 1
            if row.get("provider_invocation_occurred"):
                provider_calls += 1
            if row.get("cache_hit"):
                cache_hits += 1
            if row.get("error"):
                errors.append(str(row["error"]))
        for attempt_file in (d / "artifacts").glob("*-attempt-*/1/*.json"):
            attempt = json.loads(attempt_file.read_text(encoding="utf-8"))
            http_attempts += 1
            usage = attempt.get("usage") or {}
            if usage.get("status") == "REPORTED":
                usage_reported_attempts += 1
                prompt_tokens += int(usage.get("prompt_tokens") or 0)
                completion_tokens += int(usage.get("completion_tokens") or 0)
                total_tokens += int(usage.get("total_tokens") or 0)
            if isinstance(attempt.get("prompt_cached_tokens"), int):
                cached_prompt_tokens += attempt["prompt_cached_tokens"]
            if isinstance(attempt.get("completion_reasoning_tokens"), int):
                reasoning_tokens += attempt["completion_reasoning_tokens"]
            status = attempt.get("http_status")
            reason = attempt.get("reason_code") or ""
            if status == 429:
                http_429 += 1
            elif status == 503:
                http_503 += 1
            elif isinstance(status, int) and 500 <= status < 600:
                http_5xx += 1
            if "TIMEOUT" in reason or "DEADLINE" in reason:
                timeouts += 1
            retry_after = attempt.get("provider_retry_after_seconds")
            if status in {429, 503} and retry_after is not None:
                retry_not_before = max(retry_not_before, attempt_file.stat().st_mtime + retry_after)
    return {
        "logical_calls": total_calls,
        "provider_calls": provider_calls,
        "cache_hits": cache_hits,
        "prompt_tokens": prompt_tokens,
        "cached_prompt_tokens": cached_prompt_tokens,
        "prompt_cache_hit_rate": round(cached_prompt_tokens / prompt_tokens, 4) if prompt_tokens else 0.0,
        "completion_tokens": completion_tokens,
        "reasoning_tokens": reasoning_tokens,
        "total_tokens": total_tokens,
        "http_429_count": http_429,
        "http_503_count": http_503,
        "http_5xx_count": http_5xx,
        "timeout_count": timeouts,
        "provider_attempt_records": http_attempts,
        "reported_usage_attempts": usage_reported_attempts,
        "gateway_retry_not_before_epoch": retry_not_before,
        "error_codes": dict(Counter(errors)),
        "calls_by_stage": dict(by_stage),
    }


def _resolve_minimax_keys(
    api_key_env: str = DEFAULT_MINIMAX_API_KEY_ENV,
    backup_key_env: str | None = DEFAULT_MINIMAX_BACKUP_KEY_ENV,
) -> list[tuple[str, str]]:
    """Resolve primary + optional backup MiniMax API keys as ``[(env_name, key_val), ...]``."""
    out: list[tuple[str, str]] = []
    primary = _resolve_minimax_key(api_key_env)
    out.append((api_key_env, primary))
    if backup_key_env:
        if backup_key_env.strip().upper() == "DASHSCOPE_API_KEY":
            raise ValueError("V30_FORBIDDEN_PROVIDER_CHANNEL:dashscope")
        bval = _load_env_local().get(backup_key_env, "").strip() or os.environ.get(backup_key_env, "").strip()
        if bval and bval != primary:
            out.append((backup_key_env, bval))
    return out


def _parse_tool_args_json(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {"raw_arguments": raw}
        except Exception:
            return {"raw_arguments": raw}
    return {}


class _StrayToolCallsStreamProxy:
    """Adapt MiniMax streaming delta.tool_calls to JSON-in-content when no tools were sent."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self.response = getattr(stream, "response", None)
        self._request_id = getattr(stream, "_request_id", None)

    async def close(self) -> None:
        close = getattr(self._stream, "close", None)
        if close is not None:
            await close()

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        from types import SimpleNamespace

        saw_nonws_content = False
        pending_ws_chunks: list[Any] = []
        tool_parts: dict[int, dict[str, list[str]]] = {}
        last_meta: dict[str, Any] = {"id": None, "model": None, "_request_id": self._request_id}

        def _adapted_stop_chunk(usage: Any, *, include_tool_json: bool) -> Any:
            content_out: str | None = None
            if include_tool_json and tool_parts:
                adapted = [
                    {"name": "".join(p["name"]), "arguments": _parse_tool_args_json("".join(p["arguments"]))}
                    for _, p in sorted(tool_parts.items())
                ]
                content_out = json.dumps({"tool_calls": adapted}, ensure_ascii=False)
            return SimpleNamespace(
                id=last_meta["id"],
                model=last_meta["model"],
                _request_id=last_meta["_request_id"],
                usage=usage,
                choices=[
                    SimpleNamespace(
                        index=0,
                        finish_reason="stop",
                        delta=SimpleNamespace(
                            content=content_out,
                            refusal=None,
                            tool_calls=None,
                        ),
                    )
                ],
            )

        async for chunk in self._stream:
            last_meta["id"] = last_meta["id"] or getattr(chunk, "id", None)
            last_meta["model"] = last_meta["model"] or getattr(chunk, "model", None)
            last_meta["_request_id"] = last_meta["_request_id"] or getattr(chunk, "_request_id", None)
            choices = getattr(chunk, "choices", None) or ()
            if not choices:
                yield chunk
                continue
            choice = choices[0]
            delta = getattr(choice, "delta", None)
            content = getattr(delta, "content", None) if delta is not None else None
            tcs = getattr(delta, "tool_calls", None) if delta is not None else None
            finish_reason = getattr(choice, "finish_reason", None)
            if tcs:
                pending_ws_chunks.clear()
                for tc in tcs:
                    idx = getattr(tc, "index", 0) or 0
                    part = tool_parts.setdefault(idx, {"name": [], "arguments": []})
                    fn = getattr(tc, "function", None)
                    if fn is not None:
                        if getattr(fn, "name", None):
                            part["name"].append(fn.name)
                        if getattr(fn, "arguments", None):
                            part["arguments"].append(fn.arguments)
                if finish_reason == "tool_calls":
                    out_chunk = _adapted_stop_chunk(
                        getattr(chunk, "usage", None), include_tool_json=not saw_nonws_content
                    )
                    tool_parts.clear()
                    yield out_chunk
                continue
            if tool_parts and finish_reason in {"tool_calls", "stop"}:
                out_chunk = _adapted_stop_chunk(
                    getattr(chunk, "usage", None), include_tool_json=not saw_nonws_content
                )
                tool_parts.clear()
                yield out_chunk
                continue
            if not saw_nonws_content and content is not None and not str(content).strip() and finish_reason is None:
                pending_ws_chunks.append(chunk)
                continue
            if content and str(content).strip():
                saw_nonws_content = True
                if pending_ws_chunks:
                    for ws_chunk in pending_ws_chunks:
                        yield ws_chunk
                    pending_ws_chunks.clear()
            if finish_reason == "tool_calls":
                for ws_chunk in pending_ws_chunks:
                    yield ws_chunk
                pending_ws_chunks.clear()
                yield SimpleNamespace(
                    id=last_meta["id"],
                    model=last_meta["model"],
                    _request_id=last_meta["_request_id"],
                    usage=getattr(chunk, "usage", None),
                    choices=[
                        SimpleNamespace(
                            index=0,
                            finish_reason="stop",
                            delta=SimpleNamespace(content=content, refusal=None, tool_calls=None),
                        )
                    ],
                )
                continue
            if pending_ws_chunks and finish_reason is not None:
                for ws_chunk in pending_ws_chunks:
                    yield ws_chunk
                pending_ws_chunks.clear()
            yield chunk
        if tool_parts and not saw_nonws_content:
            yield _adapted_stop_chunk(None, include_tool_json=True)
        elif pending_ws_chunks:
            for ws_chunk in pending_ws_chunks:
                yield ws_chunk


def _make_reasoning_effort_client(
    api_key: str,
    base_url: str,
    reasoning_effort: str,
    *,
    backup_api_keys: tuple[str, ...] = (),
    transport_retry_attempts: int = 4,
    transport_retry_backoff_seconds: float = 2.0,
):
    """Inject reasoning_effort, retry transient connection resets, rotate backup keys, and adapt tool_calls."""
    import openai

    all_keys = tuple(dict.fromkeys([api_key, *(k for k in backup_api_keys if k)]))
    clients = [
        openai.AsyncOpenAI(
            api_key=key,
            base_url=base_url,
            max_retries=0,
            http_client=openai.DefaultAsyncHttpxClient(trust_env=False, follow_redirects=False),
        )
        for key in all_keys
    ]
    state = {"active_idx": 0}
    failover_statuses = {401, 403, 429, 502, 503, 504}

    class _CompletionsProxy:
        async def create(self, **kwargs):
            _locked_gateway(base_url, kwargs.get("model"))
            extra = dict(kwargs.get("extra_body") or {})
            extra.setdefault("reasoning_effort", reasoning_effort)
            kwargs["extra_body"] = extra
            sent_tools = bool(kwargs.get("tools"))
            is_stream = bool(kwargs.get("stream"))

            conn_retries = 0
            status_failovers = 0
            resp = None
            while True:
                idx = state["active_idx"]
                try:
                    resp = await clients[idx].chat.completions.create(**kwargs)
                    break
                except Exception as exc:
                    if isinstance(exc, openai.APIConnectionError) and conn_retries < transport_retry_attempts:
                        conn_retries += 1
                        if len(clients) > 1:
                            state["active_idx"] = (idx + 1) % len(clients)
                        delay = min(8.0, transport_retry_backoff_seconds * (2 ** (conn_retries - 1)))
                        if delay > 0:
                            await asyncio.sleep(delay)
                        continue
                    status_code = getattr(exc, "status_code", None)
                    is_status_failover = isinstance(exc, openai.RateLimitError) or (
                        isinstance(exc, openai.APIStatusError) and status_code in failover_statuses
                    )
                    if is_status_failover and len(clients) > 1 and status_failovers + 1 < len(clients):
                        status_failovers += 1
                        state["active_idx"] = (idx + 1) % len(clients)
                        continue
                    raise

            if is_stream:
                return _StrayToolCallsStreamProxy(resp) if not sent_tools else resp

            if not sent_tools and hasattr(resp, "choices") and resp.choices:
                choice = resp.choices[0]
                msg = getattr(choice, "message", None)
                tcs = getattr(msg, "tool_calls", None) if msg is not None else None
                if tcs and not (getattr(msg, "content", None) or "").strip():
                    adapted_calls = []
                    for tc in tcs:
                        fn = getattr(tc, "function", None)
                        fname = getattr(fn, "name", "") if fn is not None else ""
                        fargs = _parse_tool_args_json(getattr(fn, "arguments", "") if fn is not None else "")
                        adapted_calls.append({"name": fname, "arguments": fargs})
                    msg.content = json.dumps({"tool_calls": adapted_calls}, ensure_ascii=False)
                    msg.tool_calls = None
                    if getattr(choice, "finish_reason", None) == "tool_calls":
                        choice.finish_reason = "stop"
            return resp

    class _ChatProxy:
        completions = _CompletionsProxy()

    class _ClientProxy:
        chat = _ChatProxy()
        base_url = clients[0].base_url

        async def close(self):
            for c in clients:
                await c.close()

    return _ClientProxy()


class _V30RetryableStreamAdapter:
    """Wrap OpenAISDKAdapter so SSE stream errors retry and empty request IDs normalize to None."""

    def __init__(self, adapter: Any, observation_cls: Any) -> None:
        self.adapter = adapter
        self._observation_cls = observation_cls

    async def aclose(self) -> None:
        await self.adapter.aclose()

    async def send_once(self, request: Any) -> Any:
        obs = await self.adapter.send_once(request)
        updates: dict[str, Any] = {}
        if (
            (obs.status == "PROVIDER_ERROR" and obs.error_code == "PROVIDER_STREAM_ERROR")
            or (obs.status == "FAILED" and obs.error_code == "PROVIDER_RESPONSE_INVALID" and obs.raw_content is None)
        ) and not obs.retryable:
            updates["retryable"] = True
        elif obs.status == "FAILED" and obs.error_code == "JSONDecodeError" and not obs.retryable:
            updates["status"] = "PROVIDER_ERROR"
            updates["error_code"] = "PROVIDER_STREAM_JSON_DECODE_ERROR"
            updates["retryable"] = True
            updates["outcome_unknown"] = False
        for field in ("provider_request_id", "http_request_id", "completion_id"):
            val = getattr(obs, field, None)
            if isinstance(val, str) and not val.strip():
                updates[field] = None
        if updates:
            return self._observation_cls(**{**obs.__dict__, **updates})
        return obs


def _build_v30_gateway_class(
    base_gateway_cls: Any,
    observation_cls: Any,
    canonical_sha256_fn: Any,
    *,
    max_retry_after_seconds: float = DEFAULT_MAX_IN_WORKER_RETRY_AFTER_SECONDS,
):
    """Wrap UnifiedModelGateway for cross-gateway/nonstream->stream replay and fast 503 failover."""

    class _V30MiniMaxGateway(base_gateway_cls):
        @property
        def episode_recovery_provider_profiles(self):
            base_profiles = getattr(super(), "episode_recovery_provider_profiles", None)
            profiles = set(base_profiles) if base_profiles is not None else {self.provider_profile}
            adapter = getattr(self.adapter, "adapter", self.adapter)
            endpoint = str(
                getattr(adapter, "base_url", None)
                or getattr(getattr(adapter, "client", None), "base_url", "")
            )
            thinking = getattr(adapter, "thinking", None)
            adapter_name = type(adapter).__module__ + "." + type(adapter).__qualname__
            endpoints = set()
            if endpoint:
                endpoints.add(endpoint)
                endpoints.add(endpoint.rstrip("/"))
                endpoints.add(endpoint.rstrip("/") + "/")
            for allowed in ALLOWED_MINIMAX_BASE_URLS:
                clean = allowed.rstrip("/")
                endpoints.add(clean)
                endpoints.add(clean + "/")
            idle_timeouts = {DEFAULT_STREAM_IDLE_TIMEOUT_SECONDS}
            if getattr(adapter, "stream_idle_timeout_seconds", None) is not None:
                idle_timeouts.add(adapter.stream_idle_timeout_seconds)
            for ep in endpoints:
                for fresh_client in (False, True):
                    nonstream_profile = {
                        "adapter": adapter_name,
                        "endpoint": ep,
                        "thinking": thinking,
                        "fresh_client": fresh_client,
                    }
                    profiles.add(canonical_sha256_fn(nonstream_profile))
                    for idle_t in idle_timeouts:
                        stream_profile = {
                            **nonstream_profile,
                            "streaming": True,
                            "stream_idle_timeout_seconds": idle_t,
                        }
                        profiles.add(canonical_sha256_fn(stream_profile))
            return profiles

        @classmethod
        def _classify_development_exception(cls, exc, chain):
            obs = super()._classify_development_exception(exc, chain)
            if (
                obs.error_code == "JSONDecodeError"
                or any(isinstance(c, json.JSONDecodeError) for c in chain)
            ):
                return observation_cls(
                    **{
                        **obs.__dict__,
                        "status": "PROVIDER_ERROR",
                        "error_code": "PROVIDER_STREAM_JSON_DECODE_ERROR",
                        "retryable": True,
                        "outcome_unknown": False,
                    }
                )
            if (
                obs.status == "EXTERNAL_OUTCOME_UNKNOWN"
                and obs.http_status is None
                and any(isinstance(c, ConnectionResetError) for c in chain)
            ):
                return observation_cls(
                    **{
                        **obs.__dict__,
                        "status": "PROVIDER_ERROR",
                        "error_code": "PROVIDER_CONNECTION_RESET_BEFORE_HEADERS",
                        "retryable": True,
                        "outcome_unknown": False,
                    }
                )
            if obs.retryable and (obs.retry_after_seconds or 0.0) > max_retry_after_seconds:
                return observation_cls(**{**obs.__dict__, "retryable": False})
            return obs

    return _V30MiniMaxGateway


def _discover_recoverable_stage_dirs(
    patient_work_dir: Path,
    stage_subdir: str,
    model: str,
    allowed_profiles: set[str],
    *,
    clear_stale_guards: bool = False,
) -> tuple[list[Path], list[Path]]:
    """Find replayable requests and guard unresolved requests from prior compatible ledgers."""
    import sqlite3

    recoverable: list[Path] = []
    guarded: list[Path] = []
    # RequestRecovery takes the first response for a matching request. Start
    # with the latest compatible attempt so its subsequent requests can replay.
    for att_dir in sorted(patient_work_dir.glob("attempt-*"), reverse=True):
        stage_dir = att_dir / stage_subdir
        cfg_path = stage_dir / "run_config.json"
        db_path = stage_dir / "runs.sqlite3"
        if not cfg_path.is_file() or not db_path.is_file():
            continue
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        if cfg.get("model") != model or cfg.get("provider_profile") not in allowed_profiles:
            continue
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as con:
            rows = con.execute(
                "SELECT status, json_extract(result_json, '$.error_code') FROM model_invocations"
            ).fetchall()
        has_in_flight = any(st == "IN_FLIGHT" for st, _ in rows)
        if clear_stale_guards and has_in_flight:
            continue
        if any(st in {"SUCCESS", "PARSE_ERROR"} or ec == "OUTPUT_TRUNCATED" for st, ec in rows):
            recoverable.append(stage_dir)
        if not clear_stale_guards and any(
            st in {"IN_FLIGHT", "EXTERNAL_OUTCOME_UNKNOWN"} or (st == "FAILED" and ec == "ReadError")
            for st, ec in rows
        ):
            guarded.append(stage_dir)
    return recoverable, guarded


def _collect_retryable_unknown_invocations(stage_dirs: list[Path]) -> tuple[str, ...]:
    """Collect EXTERNAL_OUTCOME_UNKNOWN invocation_ids whose logical request key has no usable reply."""
    import gzip
    import sqlite3

    def _logical_key_map(stage_dir: Path) -> tuple[bool, dict[str, tuple[str, str, str]]]:
        req_dir = stage_dir / "requests"
        if not req_dir.is_dir():
            return False, {}
        mapping: dict[str, tuple[str, str, str]] = {}
        for req_file in sorted(req_dir.glob("*.request.json*")):
            raw = gzip.decompress(req_file.read_bytes()) if req_file.suffix == ".gz" else req_file.read_bytes()
            artifact = json.loads(raw)
            req_sha = str(artifact.get("request_sha256") or "")
            req_obj = artifact.get("request")
            if not req_sha or not isinstance(req_obj, dict):
                continue
            body = {k: v for k, v in req_obj.items() if k not in {"request_id", "timeout_seconds"}}
            body_sha = hashlib.sha256(
                json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            mapping[req_sha] = (str(artifact.get("stage") or ""), str(artifact.get("unit") or ""), body_sha)
        return True, mapping

    resolved_keys: set[Any] = set()
    unknown_rows: list[tuple[str, Any]] = []
    for stage_dir in stage_dirs:
        db_path = stage_dir / "runs.sqlite3"
        if not db_path.is_file():
            continue
        has_req_dir, sha_to_key = _logical_key_map(stage_dir)
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as con:
            cols = {r[1] for r in con.execute("PRAGMA table_info(model_invocations)").fetchall()}
            if "invocation_id" not in cols or "request_sha256" not in cols:
                continue
            rows = con.execute(
                "SELECT invocation_id, request_sha256, status, json_extract(result_json, '$.error_code') "
                "FROM model_invocations"
            ).fetchall()
        for inv_id, req_sha, st, ec in rows:
            req_sha_str = str(req_sha or "")
            if has_req_dir:
                logical_key: Any = sha_to_key.get(req_sha_str)
                if logical_key is None:
                    continue
                stage_name = logical_key[0]
            else:
                logical_key = req_sha_str
                stage_name = ""
            is_truncated_replayable = (
                st == "FAILED"
                and ec == "OUTPUT_TRUNCATED"
                and (not has_req_dir or stage_name in {"discovery", "evidence-visibility"})
            )
            if st in {"SUCCESS", "PARSE_ERROR"} or is_truncated_replayable:
                if logical_key:
                    resolved_keys.add(logical_key)
            elif st == "EXTERNAL_OUTCOME_UNKNOWN" and inv_id:
                unknown_rows.append((str(inv_id), logical_key))
    return tuple(dict.fromkeys(inv_id for inv_id, key in unknown_rows if key not in resolved_keys))


def _load_complete_packet(out_dir: Path, patient_row: dict[str, Any]) -> dict[str, Any] | None:
    pid = patient_row["phase15_alias"]
    packet_path = out_dir / "packets" / pid / "packet.json"
    receipt_path = out_dir / "runs" / pid / "harness_run_receipt.json"
    if not packet_path.is_file() or not receipt_path.is_file():
        return None
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    if receipt.get("status") != "COMPLETE":
        return None
    packet_bytes = packet_path.read_bytes()
    if (receipt.get("delivery_info") or {}).get("delivery_clock_schema_version") != DELIVERY_CLOCK_SCHEMA_VERSION:
        return None
    binding = {
        "patient_id": pid,
        "patient_uid": patient_row["patient_uid"],
        "split": patient_row.get("split"),
        "subcohort_track": patient_row.get("subcohort_track"),
        "confirm_year": patient_row.get("confirm_year"),
        "model": DEFAULT_MINIMAX_MODEL,
        "zero_outcome_leakage_verified": True,
        "packet_sha256": hashlib.sha256(packet_bytes).hexdigest(),
    }
    if any(receipt.get(field) != expected for field, expected in binding.items()) or (
        str(receipt.get("base_url") or "").rstrip("/") not in ALLOWED_MINIMAX_BASE_URLS
    ):
        raise ValueError(f"V30_PACKET_RESUME_BINDING_MISMATCH:{pid}")
    packet = json.loads(packet_bytes)
    if (
        packet.get("patient_id") != pid
        or packet.get("packet_source") != "LLM_EPISODE_HARNESS_MINIMAX_M4"
        or packet.get("harness_model") != DEFAULT_MINIMAX_MODEL
        or str(packet.get("harness_base_url") or "").rstrip("/") not in ALLOWED_MINIMAX_BASE_URLS
        or packet.get("delivery_clock_schema_version") != DELIVERY_CLOCK_SCHEMA_VERSION
        or not packet.get("turns")
        or packet.get("cp_ids") != [turn.get("cp") for turn in packet["turns"]]
        or packet.get("cp_ids") != receipt.get("cp_ids")
        or receipt.get("incomplete_visibility_cps")
    ):
        raise ValueError(f"V30_PACKET_RESUME_PROVENANCE_MISMATCH:{pid}")
    _assert_no_outcome_fields_in_packet(packet, context_label=f"resume_packet:{pid}")
    return {**receipt, "resumed_from_cache": True}


def run_single_patient_worker(
    *,
    patient_row: dict[str, Any],
    raw_pdac_dir: Path,
    out_dir: Path,
    harness_code_root: Path,
    imaging_report_time_csv: Path | None = None,
    base_url: str = DEFAULT_MINIMAX_BASE_URL,
    model: str = DEFAULT_MINIMAX_MODEL,
    api_key_env: str = DEFAULT_MINIMAX_API_KEY_ENV,
    backup_key_env: str | None = DEFAULT_MINIMAX_BACKUP_KEY_ENV,
    reasoning_effort: str = DEFAULT_REASONING_EFFORT,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    transport_mode: str = DEFAULT_TRANSPORT_MODE,
    stream_idle_timeout_seconds: float = DEFAULT_STREAM_IDLE_TIMEOUT_SECONDS,
    http_max_attempts: int = DEFAULT_HTTP_MAX_ATTEMPTS,
    max_steps_per_turn: int = DEFAULT_MAX_STEPS_PER_TURN,
    context_tokens: int = DEFAULT_CONTEXT_TOKENS,
    resume: bool = True,
    clear_stale_guards: bool = False,
) -> dict[str, Any]:
    """Run full LLM Episode Harness (Discovery -> Construction V6 -> Visibility -> Frozen Packet) for 1 patient."""
    os.environ.pop("DASHSCOPE_API_KEY", None)
    clean_base_url = _locked_gateway(base_url, model)

    pid = str(patient_row["phase15_alias"])
    uid = str(patient_row["patient_uid"])
    # Mandatory startup guard: fail fast before any LLM call if 报告时间补充表.csv is missing or invalid.
    supp_csv_path = resolve_imaging_report_time_csv(imaging_report_time_csv, raw_pdac_dir=raw_pdac_dir)
    imaging_supp = load_imaging_report_time_supplement(supp_csv_path, patient_uid=uid)

    resolved_keys = _resolve_minimax_keys(api_key_env, backup_key_env)
    api_key = resolved_keys[0][1]
    archive_relpath = str(patient_row["archive_relpath"])
    runner_alias = "SCALE-01"  # Isolated per-patient delivery dir; satisfies runtime.py ^(SCALE-\d{2}|SYNTHETIC-...)$

    out_dir = out_dir.resolve()
    packet_path = out_dir / "packets" / pid / "packet.json"
    patient_work_dir = out_dir / "runs" / pid
    receipt_path = patient_work_dir / "harness_run_receipt.json"

    if resume and (existing := _load_complete_packet(out_dir, patient_row)) is not None:
        return existing

    t0 = time.monotonic()
    # Prepend frozen Dec 15 Track-A Episode Harness code to sys.path BEFORE importing pancreatic_agent
    harness_code_root = harness_code_root.resolve()
    if str(harness_code_root) not in sys.path:
        sys.path.insert(0, str(harness_code_root))

    from pancreatic_agent.contracts.pdac_v21.common import InvocationContext
    from pancreatic_agent.episode_construction.budget import (
        CUMULATIVE_BUDGET_FIELDS,
        DEFAULT_EPISODE_BUDGET,
        EpisodeBudget,
        EpisodeExecutionProfile,
        ProviderCapacity,
    )
    from pancreatic_agent.episode_construction.episode_materialization import (
        INCOMPLETE_VISIBILITY_REVIEWS,
        ObservationScope,
    )
    from pancreatic_agent.episode_construction.evidence_visibility import clock_window
    from pancreatic_agent.episode_construction.live import (
        DEVELOPMENT_SCOPE,
        GatewayTransport,
        LiveCase,
        prepare_sources,
        save_json,
        usage_totals,
    )
    from pancreatic_agent.episode_construction.runtime import digest
    from pancreatic_agent.episode_construction import visibility_live
    from pancreatic_agent.sequential.contracts import canonical_sha256
    from pancreatic_agent.sequential.model_gateway import (
        OpenAISDKAdapter,
        ProviderObservation,
        UnifiedModelGateway,
        expected_cache_namespace,
    )
    from pancreatic_agent.sequential.persistence import (
        EPISODE_DEVELOPMENT_BUDGET_ID,
        ArtifactRepository,
        RunRepository,
    )
    from scripts.cohort_construction.natural_decision_probe.batch import continuous_inputs
    from scripts.cohort_construction.natural_decision_probe.runner import _check_turns

    # Keep prior attempts immutable. Each patient retry has a separate ledger.
    attempt_ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:6]
    attempt_dir = patient_work_dir / f"attempt-{attempt_ts}"
    delivery_dir = attempt_dir / "delivery"
    construction_dir = attempt_dir / "construction"
    visibility_dir = attempt_dir / "visibility"
    attempt_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    # Read raw patient bundle from batches.zip
    batches_zip = raw_pdac_dir / "batches.zip"
    with zipfile.ZipFile(batches_zip) as zf:
        raw_bundle_bytes = zf.read(archive_relpath)
    bundle_sha = hashlib.sha256(raw_bundle_bytes).hexdigest()
    bundle = json.loads(raw_bundle_bytes.decode("utf-8"))

    annex_path, delivery_info = project_raw_bundle_to_delivery(
        bundle,
        bundle_sha,
        runner_alias,
        delivery_dir,
        patient_uid=uid,
        imaging_report_time_supplement=imaging_supp,
    )

    capacity = ProviderCapacity(
        endpoint=clean_base_url,
        thinking=None,
        model=model,
        context_tokens=context_tokens,
        output_tokens=DEFAULT_MAX_OUTPUT_TOKENS,
        temperature=DEFAULT_TEMPERATURE,
        evidence=f"v3.0.2 verified MiniMax-M4 gateway ({clean_base_url}) reasoning_effort={reasoning_effort}",
    )
    ep_budget = EpisodeBudget(
        **dict.fromkeys(CUMULATIVE_BUDGET_FIELDS),
        effective_request_tokens=context_tokens,
        max_output_tokens=DEFAULT_MAX_OUTPUT_TOKENS,
        development=True,
    )
    warnings = {
        key: getattr(DEFAULT_EPISODE_BUDGET, key) for key in CUMULATIVE_BUDGET_FIELDS
    }
    use_streaming = transport_mode == "stream"
    if transport_mode not in {"stream", "nonstream"}:
        raise ValueError(f"V30_INVALID_TRANSPORT_MODE:{transport_mode}")
    profile = EpisodeExecutionProfile(
        "development",
        ep_budget,
        timeout_seconds,
        http_max_attempts,
        max_steps_per_turn,
        capacity,
        warnings,
        transport_mode,
    )
    v30_gateway_cls = _build_v30_gateway_class(
        UnifiedModelGateway,
        ProviderObservation,
        canonical_sha256,
    )

    try:
        with ExitStack() as stack:
            runner = stack.enter_context(asyncio.Runner())
            client_proxy = _make_reasoning_effort_client(
                api_key,
                clean_base_url,
                reasoning_effort,
                backup_api_keys=tuple(k for _, k in resolved_keys[1:]),
            )
            raw_adapter = OpenAISDKAdapter(
                api_key=api_key,
                base_url=clean_base_url,
                client=client_proxy,
                thinking=None,
                streaming=use_streaming,
                stream_idle_timeout_seconds=(stream_idle_timeout_seconds if use_streaming else None),
                wait_for_provider_after_send=False,
            )
            adapter = _V30RetryableStreamAdapter(raw_adapter, ProviderObservation)
            stack.callback(lambda: runner.run(adapter.aclose()))

            construction_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            alias, sources, ingress = prepare_sources(
                annex_path,
                construction_dir,
                authorization_basis=DEVELOPMENT_SCOPE,
                expected_alias=runner_alias,
            )
            repository = stack.enter_context(
                closing(
                    RunRepository(
                        construction_dir / "runs.sqlite3",
                        ArtifactRepository(construction_dir / "artifacts"),
                    )
                )
            )
            gateway = v30_gateway_cls(
                adapter,
                repository=repository,
                max_attempts=profile.http_max_attempts,
            )
            allowed_profiles = set(getattr(gateway, "episode_recovery_provider_profiles", (gateway.provider_profile,)))
            prior_construction_dirs, guard_construction_dirs = _discover_recoverable_stage_dirs(
                patient_work_dir,
                "construction",
                model,
                allowed_profiles,
                clear_stale_guards=clear_stale_guards,
            )
            construction_retry_unresolved = (
                _collect_retryable_unknown_invocations(prior_construction_dirs)
                if (resume and clear_stale_guards)
                else ()
            )
            if prior_construction_dirs:
                print(
                    f"[RECOVERY] {pid} construction replaying completed calls from {len(prior_construction_dirs)} prior ledger(s)"
                    + (f" (retrying {len(construction_retry_unresolved)} unknown)" if construction_retry_unresolved else ""),
                    flush=True,
                )

            case = LiveCase(
                alias=alias,
                sources=sources,
                ingress=ingress,
                root=harness_code_root,
                out=construction_dir,
                repository=repository,
                gateway=gateway,
                model=model,
                protocol="1.2",
                execution=profile,
                enable_transition_analysis=False,
                runner=runner,
                recover_from=prior_construction_dirs if resume else (),
                guard_recovery_from=guard_construction_dirs,
                retry_unresolved=construction_retry_unresolved,
            )
            stack.callback(case.harness.close)

            # Derive observation scope from delivered clocks
            dates = []
            for source in sources:
                for clock in source.clocks:
                    val = clock.get("original_value_as_permitted") or clock.get("parsed_value")
                    w = clock_window(val)
                    if w:
                        dates.extend((w.start.date(), w.end.date()))
            if not dates:
                raise ValueError("E2E_OBSERVATION_SCOPE_UNAVAILABLE_FROM_DELIVERED_CLOCKS")
            obs_scope_dict = {
                "observation_id": f"{alias}-delivery-span",
                "start": (min(dates) - timedelta(days=1)).isoformat(),
                "end": (max(dates) + timedelta(days=1)).isoformat(),
            }
            save_json(construction_dir / "observation-scope.json", obs_scope_dict, immutable=True)

            # Stage 1 & 2: Discovery -> Construction V6 (+ auto-repair)
            construction_result = case.run(semantic_construction=True)

            # Stage 3 & 4: Evidence Visibility (+ bounded cross-CP monotonicity repair) -> Freeze inputs
            archive = visibility_live.Archive(construction_dir)
            obs_scope = ObservationScope.parse(obs_scope_dict)
            selected_cps = list(archive.checkpoints)
            if not selected_cps:
                raise RuntimeError("V30_HARNESS_NO_CHECKPOINTS_DISCOVERED")

            repair_re = re.compile(r"^REPAIR_VISIBILITY_FROM:\s*(CP\d+)\s*\((S\d+),\s*(CP\d+)\)$")
            max_monotonicity_repairs = 2
            repair_feedback_history: list[str] = []
            visibility_dirs: list[Path] = []
            active_visibility_dir = visibility_dir

            for vis_round in range(max_monotonicity_repairs + 1):
                cur_vis_dir = visibility_dir if vis_round == 0 else (attempt_dir / f"visibility_repair_{vis_round}")
                cur_vis_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                visibility_dirs.append(cur_vis_dir)
                active_visibility_dir = cur_vis_dir
                cur_review_feedback = "\n\n".join(repair_feedback_history) if repair_feedback_history else None

                vis_repo = stack.enter_context(
                    closing(
                        RunRepository(
                            cur_vis_dir / "runs.sqlite3",
                            ArtifactRepository(cur_vis_dir / "artifacts"),
                        )
                    )
                )
                vis_gateway = v30_gateway_cls(
                    adapter,
                    repository=vis_repo,
                    max_attempts=profile.http_max_attempts,
                )
                vis_run_id = f"{EPISODE_DEVELOPMENT_BUDGET_ID}-visibility-{archive.alias}-{uuid4().hex}"
                vis_manifest = {
                    "policy_version": visibility_live.POLICY_VERSION,
                    "clinical_status": visibility_live.CLINICAL_STATUS,
                    "patient_alias": archive.alias,
                    "archive": str(archive.path),
                    "archive_file_sha256": archive.hashes,
                    "checkpoints": selected_cps,
                    "review_mode": "AUTONOMOUS",
                    "observation_scope": obs_scope.declaration(),
                    "formal_historical_replay": False,
                    "independent_clinical_review": False,
                    "normalization_used": False,
                    "episode_relations_inferred": False,
                    "implementation_sha256": {
                        f.name: hashlib.sha256(f.read_bytes()).hexdigest()
                        for f in (
                            Path(visibility_live.__file__),
                            Path(visibility_live.__file__).with_name("binding.py"),
                            Path(visibility_live.__file__).with_name("evidence_visibility.py"),
                            Path(visibility_live.__file__).with_name("episode_materialization.py"),
                        )
                    },
                }
                if cur_review_feedback:
                    vis_manifest["review_feedback_sha256"] = digest(cur_review_feedback)
                vis_config = {
                    **profile.run_config(wait_for_provider_after_send=False),
                    "model": model,
                    "provider_profile": vis_gateway.provider_profile,
                    "prompt_sha256": digest(visibility_live.SYSTEM_PROMPT),
                    "visibility_input_sha256": digest(vis_manifest),
                    "run_id": vis_run_id,
                }
                vis_config_hash = digest(vis_config)
                save_json(cur_vis_dir / "run_config.json", vis_config, immutable=True)
                vis_manifest.update(
                    provider="v30_minimax_gateway",
                    model=model,
                    run_id=vis_run_id,
                    config_sha256=vis_config_hash,
                )
                vis_repo.ensure_run(vis_run_id, archive.alias, "D_evo", max_model_requests=0)
                vis_ctx = InvocationContext(
                    patient_id=archive.alias,
                    purpose="D_evo",
                    condition="EPISODE_CONSTRUCTION_RETROSPECTIVE",
                    repetition=vis_round,
                    run_id=vis_run_id,
                    budget_id=EPISODE_DEVELOPMENT_BUDGET_ID,
                    cache_namespace="pending",
                )
                vis_ctx = vis_ctx.model_copy(update={"cache_namespace": expected_cache_namespace(vis_ctx)})
                vis_scope = [
                    {
                        "source_handle": internal,
                        "patient_alias": archive.alias,
                        "body_sha256": source.text_sha256,
                        "source_version": source.source_version,
                        "deidentification_receipt_sha256": digest(archive.ingress),
                        "authorization_basis": source.authorization_basis,
                    }
                    for internal, source in archive.pool.binding.sources.items()
                ]
                vis_gateway.start_source_construction(
                    vis_ctx,
                    vis_scope,
                    model,
                    [visibility_live.CONTRACT],
                    vis_config_hash,
                    authorized_by=DEVELOPMENT_SCOPE,
                    expires_at=None,
                )
                if vis_round == 0:
                    vis_allowed_profiles = set(
                        getattr(vis_gateway, "episode_recovery_provider_profiles", (vis_gateway.provider_profile,))
                    )
                    prior_visibility_dirs, guard_visibility_dirs = _discover_recoverable_stage_dirs(
                        patient_work_dir,
                        "visibility",
                        model,
                        vis_allowed_profiles,
                        clear_stale_guards=clear_stale_guards,
                    )
                    vis_retry_unresolved = (
                        _collect_retryable_unknown_invocations(prior_visibility_dirs)
                        if (resume and clear_stale_guards)
                        else ()
                    )
                    if prior_visibility_dirs:
                        print(
                            f"[RECOVERY] {pid} visibility replaying completed calls from {len(prior_visibility_dirs)} prior ledger(s)"
                            + (f" (retrying {len(vis_retry_unresolved)} unknown)" if vis_retry_unresolved else ""),
                            flush=True,
                        )
                else:
                    prior_visibility_dirs, guard_visibility_dirs, vis_retry_unresolved = [], [], ()
                vis_transport = GatewayTransport(
                    vis_gateway,
                    vis_ctx,
                    vis_scope,
                    vis_config_hash,
                    model,
                    cur_vis_dir / "requests",
                    contract_prefix="EPISODE12",
                    request_prefix="EV02",
                    execution=profile,
                    runner=runner,
                    recover_from=prior_visibility_dirs if (resume and vis_round == 0) else (),
                    guard_recovery_from=guard_visibility_dirs,
                    retry_invocations=vis_retry_unresolved,
                )
                vis_transport.stage = visibility_live.STAGE
                save_json(cur_vis_dir / "run-manifest.json", vis_manifest, immutable=True)

                vis_summary = visibility_live.run_case(
                    archive,
                    selected_cps,
                    cur_vis_dir,
                    transport=vis_transport,
                    limits=profile.budget,
                    observation_scope=obs_scope,
                    **({"review_feedback": cur_review_feedback} if cur_review_feedback else {}),
                )
                save_json(
                    cur_vis_dir / "run-summary.json",
                    {
                        "checkpoints": vis_summary,
                        "usage": usage_totals(vis_repo, include_cost=True),
                        "usage_warnings": list(vis_transport.usage_warnings.values()),
                    },
                    immutable=True,
                )

                incomplete_cps = [
                    cp for cp, row in vis_summary.items() if row["agent"] in INCOMPLETE_VISIBILITY_REVIEWS
                ]
                if incomplete_cps:
                    raise RuntimeError(f"V30_HARNESS_INCOMPLETE_VISIBILITY:{','.join(incomplete_cps)}")
                episode_path = cur_vis_dir / "research" / "episode.json"
                if not episode_path.is_file():
                    raise RuntimeError("V30_HARNESS_EPISODE_JSON_MISSING")
                episode_sha = hashlib.sha256(episode_path.read_bytes()).hexdigest()

                try:
                    turns, scope = continuous_inputs(
                        episode_path,
                        construction_dir,
                        expected=episode_sha,
                        general_question=GENERAL_QUESTION,
                    )
                    _check_turns(turns, scope, sequential=True)
                    if not turns:
                        raise RuntimeError("V30_HARNESS_ZERO_FROZEN_TURNS")
                    break
                except ValueError as vis_exc:
                    m_rep = repair_re.match(str(vis_exc).strip())
                    if not m_rep or vis_round >= max_monotonicity_repairs:
                        raise
                    first_cp, conflict_handle, detected_cp = m_rep.groups()
                    def _extract_withhold_quotes(cp_name: str) -> list[str]:
                        found: list[str] = []
                        st_path = cur_vis_dir / "research" / cp_name / "evidence-state.json"
                        if not st_path.is_file():
                            return found
                        st_obj = json.loads(st_path.read_text(encoding="utf-8"))
                        for a in st_obj.get("assertions") or []:
                            ass = a.get("assertion") or {}
                            if ass.get("source_handle") == conflict_handle:
                                for w in ass.get("withhold") or []:
                                    q = str(w.get("quote") or "")
                                    if q and q not in found:
                                        found.append(q)
                        for u in st_obj.get("unavailable") or []:
                            if u.get("source_handle") == conflict_handle and isinstance(u.get("anchor"), dict):
                                q = str(u["anchor"].get("exact_quote") or u["anchor"].get("quote") or "")
                                if q and q not in found:
                                    found.append(q)
                        return found

                    det_quotes = _extract_withhold_quotes(detected_cp)
                    first_quotes = _extract_withhold_quotes(first_cp)
                    det_text = "；".join(json.dumps(q, ensure_ascii=False) for q in det_quotes[:6]) if det_quotes else "（无显式 withhold）"
                    first_text = "；".join(json.dumps(q, ensure_ascii=False) for q in first_quotes[:6]) if first_quotes else "（无显式 withhold）"
                    fb = (
                        f"跨时点单调性精确对齐要求（第 {vis_round + 1} 轮）：上一轮审阅中，来源 {conflict_handle} 在 {first_cp} 与 {detected_cp} "
                        f"之间出现可见性回缩冲突。\n"
                        f"- {first_cp} 当前对 {conflict_handle} 的 withhold 列表：{first_text}\n"
                        f"- {detected_cp} 当前对 {conflict_handle} 的 withhold 列表：{det_text}\n"
                        f"请严格保证跨时点单调性（后序时点绝不可比前序时点多扣留哪怕 1 个字符，包括前缀符号如 [√]、标点或换行）：\n"
                        f"1) 若 {detected_cp} 的 withhold 确属决策前不应泄露的诊疗/手术/护理计划，请在 {first_cp} 与 {detected_cp} 使用完全一字不差（verbatim identical）的同一个 quote 字符串进行扣留，禁止拆分或省略前缀字符；\n"
                        f"2) 若该区段不泄露管理答案，则在两个时点均不扣留。"
                    )
                    repair_feedback_history.append(fb)
                    print(
                        f"[VISIBILITY_MONOTONICITY_REPAIR] {pid} round={vis_round + 1}/{max_monotonicity_repairs} "
                        f"conflict={first_cp} ({conflict_handle}, {detected_cp}) det_quotes={len(det_quotes)}",
                        flush=True,
                    )
            visibility_dir = active_visibility_dir

            frozen_path = construction_dir / "frozen-user-inputs.json"
            save_json(
                frozen_path,
                {
                    "classification": "FROZEN_DOWNSTREAM_USER_INPUT_NOT_EXECUTED",
                    "decision_model_called": False,
                    "general_question": GENERAL_QUESTION,
                    "episode": str(episode_path),
                    "episode_sha256": episode_sha,
                    "turns": turns,
                    "scope": scope,
                },
                immutable=True,
            )
            frozen_sha = hashlib.sha256(frozen_path.read_bytes()).hexdigest()
            episode_obj = json.loads(episode_path.read_text(encoding="utf-8"))

        # Stage 5: Materialize v3.0 purified packet.json & verify ZERO outcome leakage
        cp_ids = [t["cp"] for t in turns]
        packet = {
            "packet_version": "v3.0",
            "packet_source": "LLM_EPISODE_HARNESS_MINIMAX_M4",
            "harness_model": model,
            "harness_base_url": clean_base_url,
            "harness_reasoning_effort": reasoning_effort,
            "harness_code_commit": "7567a66",
            "harness_runner_alias": runner_alias,
            "patient_id": pid,
            "index_year": patient_row.get("confirm_year"),
            "cp_ids": cp_ids,
            "turns": [
                {
                    "cp": t["cp"],
                    "user": json.loads(t["user"]) if isinstance(t["user"], str) else t["user"],
                    "episode_adjacent_from": t.get("episode_adjacent_from"),
                    "predecessor_cp": (t.get("checkpoint_receipt") or {}).get("predecessor_cp"),
                    "source_index": t.get("source_index", {}),
                    "reset": bool(t.get("reset", False)),
                }
                for t in turns
            ],
            "episode_predecessors": {
                cp: (episode_obj.get("checkpoints", {}).get(cp) or {}).get("predecessor_cp")
                for cp in cp_ids
            },
            "source_frozen_sha256": frozen_sha,
            "source_episode_sha256": episode_sha,
            "source_bundle_sha256": bundle_sha,
            "delivery_file_sha256": delivery_info["delivery_file_sha256"],
            "delivery_clock_schema_version": DELIVERY_CLOCK_SCHEMA_VERSION,
        }
        _assert_no_outcome_fields_in_packet(packet, context_label=f"harness_packet:{pid}")

        packet_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        packet_bytes = (json.dumps(packet, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        packet_path.write_bytes(packet_bytes)
        packet_sha = hashlib.sha256(packet_bytes).hexdigest()

        all_vis_dirs = visibility_dirs if visibility_dirs else [visibility_dir]
        metrics = _collect_call_metrics([construction_dir, *all_vis_dirs])
        elapsed = round(time.monotonic() - t0, 2)
        receipt = {
            "status": "COMPLETE",
            "patient_id": pid,
            "patient_uid": uid,
            "split": patient_row.get("split"),
            "subcohort_track": patient_row.get("subcohort_track"),
            "confirm_year": patient_row.get("confirm_year"),
            "model": model,
            "base_url": clean_base_url,
            "reasoning_effort": reasoning_effort,
            "harness_code_commit": "7567a66",
            "completed_at_utc": datetime.now(UTC).isoformat(),
            "elapsed_seconds": elapsed,
            "cp_count": len(cp_ids),
            "cp_ids": cp_ids,
            "incomplete_visibility_cps": incomplete_cps,
            "visibility_repair_rounds": max(0, len(all_vis_dirs) - 1),
            "zero_outcome_leakage_verified": True,
            "packet_path": str(packet_path),
            "packet_sha256": packet_sha,
            "source_frozen_sha256": frozen_sha,
            "source_episode_sha256": episode_sha,
            "construction_dir": str(construction_dir),
            "visibility_dir": str(visibility_dir),
            "delivery_info": delivery_info,
            "construction_completed_through": construction_result.get("completed_through"),
            "metrics": metrics,
            "resumed_from_cache": False,
        }
        receipt_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        receipt_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return receipt

    except Exception as exc:
        elapsed = round(time.monotonic() - t0, 2)
        all_vis_dirs = locals().get("visibility_dirs") or [visibility_dir]
        metrics = _collect_call_metrics([construction_dir, *all_vis_dirs])
        failure = {
            "status": "FAILED",
            "patient_id": pid,
            "patient_uid": uid,
            "split": patient_row.get("split"),
            "subcohort_track": patient_row.get("subcohort_track"),
            "model": model,
            "base_url": clean_base_url,
            "failed_at_utc": datetime.now(UTC).isoformat(),
            "elapsed_seconds": elapsed,
            "error_type": type(exc).__name__,
            "error": str(exc),
            "traceback": traceback.format_exc(),
            "attempt_dir": str(attempt_dir),
            "metrics": metrics,
            "resumed_from_cache": False,
        }
        fail_path = attempt_dir / "worker_failure.json"
        fail_path.write_text(json.dumps(failure, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        # Only overwrite receipt if not previously COMPLETE
        if not receipt_path.is_file() or json.loads(receipt_path.read_text(encoding="utf-8")).get("status") != "COMPLETE":
            receipt_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            receipt_path.write_text(json.dumps(failure, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return failure


def _spawn_patient_subprocess(
    *,
    selection_path: Path,
    patient_id: str,
    raw_pdac_dir: Path,
    out_dir: Path,
    harness_code_root: Path,
    imaging_report_time_csv: Path | None = None,
    base_url: str,
    model: str,
    api_key_env: str,
    backup_key_env: str | None,
    reasoning_effort: str,
    timeout_seconds: float,
    transport_mode: str = DEFAULT_TRANSPORT_MODE,
    stream_idle_timeout_seconds: float = DEFAULT_STREAM_IDLE_TIMEOUT_SECONDS,
    http_max_attempts: int,
    max_steps_per_turn: int,
    context_tokens: int = DEFAULT_CONTEXT_TOKENS,
    resume: bool,
    clear_stale_guards: bool = False,
) -> dict[str, Any]:
    env = dict(os.environ)
    env.pop("DASHSCOPE_API_KEY", None)
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--worker-patient",
        patient_id,
        "--selection",
        str(selection_path),
        "--raw-pdac-dir",
        str(raw_pdac_dir),
        "--out-dir",
        str(out_dir),
        "--harness-code-root",
        str(harness_code_root),
        "--base-url",
        base_url,
        "--model",
        model,
        "--api-key-env",
        api_key_env,
        "--reasoning-effort",
        reasoning_effort,
        "--timeout-seconds",
        str(timeout_seconds),
        "--transport-mode",
        transport_mode,
        "--stream-idle-timeout-seconds",
        str(stream_idle_timeout_seconds),
        "--http-max-attempts",
        str(http_max_attempts),
        "--max-steps-per-turn",
        str(max_steps_per_turn),
        "--context-tokens",
        str(context_tokens),
    ]
    if imaging_report_time_csv is not None:
        cmd.extend(["--imaging-report-time-csv", str(imaging_report_time_csv)])
    if backup_key_env:
        cmd.extend(["--backup-key-env", backup_key_env])
    if resume:
        cmd.append("--resume")
    if clear_stale_guards:
        cmd.append("--clear-stale-guards")
    log_dir = out_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    log_file = log_dir / f"{patient_id}.log"
    receipt_path = out_dir / "runs" / patient_id / "harness_run_receipt.json"
    previous_mtime = receipt_path.stat().st_mtime_ns if receipt_path.is_file() else None
    t0 = time.monotonic()
    with log_file.open("a", encoding="utf-8") as lf:
        lf.write(f"\n[WORKER START] {datetime.now(UTC).isoformat()}\n")
        lf.flush()
        proc = subprocess.run(cmd, env=env, stdout=lf, stderr=subprocess.STDOUT, text=True)
    if receipt_path.is_file() and (proc.returncode == 0 or receipt_path.stat().st_mtime_ns != previous_mtime):
        rec = json.loads(receipt_path.read_text(encoding="utf-8"))
        rec["subprocess_exit_code"] = proc.returncode
        return rec
    return {
        "status": "FAILED",
        "patient_id": patient_id,
        "subprocess_exit_code": proc.returncode,
        "elapsed_seconds": round(time.monotonic() - t0, 2),
        "error_type": "SubprocessNoReceipt",
        "error": f"Worker exited with code {proc.returncode}; see {log_file}",
        "metrics": {"http_429_count": 0, "http_503_count": 0, "timeout_count": 0},
    }


def _write_progress(out_dir: Path, all_pids: list[str], receipts: dict[str, dict[str, Any]], wave_history: list[dict[str, Any]]) -> dict[str, Any]:
    completed = [r for r in receipts.values() if r.get("status") == "COMPLETE"]
    failed = [r for r in receipts.values() if r.get("status") != "COMPLETE"]
    fresh_completed = [r for r in completed if not r.get("resumed_from_cache")]
    total_prompt = sum((r.get("metrics") or {}).get("prompt_tokens", 0) for r in completed)
    total_cached_prompt = sum((r.get("metrics") or {}).get("cached_prompt_tokens", 0) for r in completed)
    total_comp = sum((r.get("metrics") or {}).get("completion_tokens", 0) for r in completed)
    total_reasoning = sum((r.get("metrics") or {}).get("reasoning_tokens", 0) for r in completed)
    total_tok = sum((r.get("metrics") or {}).get("total_tokens", 0) for r in completed)
    total_calls = sum((r.get("metrics") or {}).get("provider_calls", 0) for r in completed)
    total_cps = sum(int(r.get("cp_count") or 0) for r in completed)
    total_429 = sum((r.get("metrics") or {}).get("http_429_count", 0) for r in receipts.values())
    total_503 = sum((r.get("metrics") or {}).get("http_503_count", 0) for r in receipts.values())
    total_timeouts = sum((r.get("metrics") or {}).get("timeout_count", 0) for r in receipts.values())
    elapseds = [float(r.get("elapsed_seconds") or 0.0) for r in completed]
    median_s = median(elapseds) if elapseds else 0.0
    mean_s = round(sum(elapseds) / len(elapseds), 2) if elapseds else 0.0
    summary = {
        "updated_at_utc": datetime.now(UTC).isoformat(),
        "total_target": len(all_pids),
        "completed_count": len(completed),
        "fresh_completed_count": len(fresh_completed),
        "failed_count": len(failed),
        "pending_count": len(all_pids) - len(receipts),
        "failed_patients": [r.get("patient_id") for r in failed],
        "total_cps": total_cps,
        "mean_cps_per_patient": round(total_cps / len(completed), 2) if completed else 0.0,
        "total_provider_calls": total_calls,
        "mean_provider_calls_per_patient": round(total_calls / len(completed), 2) if completed else 0.0,
        "total_prompt_tokens": total_prompt,
        "total_cached_prompt_tokens": total_cached_prompt,
        "overall_prompt_cache_hit_rate": round(total_cached_prompt / total_prompt, 4) if total_prompt else 0.0,
        "total_completion_tokens": total_comp,
        "total_reasoning_tokens": total_reasoning,
        "total_tokens": total_tok,
        "mean_tokens_per_patient": round(total_tok / len(completed), 1) if completed else 0.0,
        "median_elapsed_seconds": round(median_s, 2),
        "mean_elapsed_seconds": mean_s,
        "provider_attempt_records": sum((r.get("metrics") or {}).get("provider_attempt_records", 0) for r in receipts.values() if not r.get("resumed_from_cache")),
        "reported_usage_attempts": sum((r.get("metrics") or {}).get("reported_usage_attempts", 0) for r in receipts.values() if not r.get("resumed_from_cache")),
        "total_http_429": total_429,
        "total_http_503": total_503,
        "total_timeouts": total_timeouts,
        "wave_history": wave_history,
        "patients": {pid: receipts[pid] for pid in all_pids if pid in receipts},
    }
    (out_dir / "harness_batch_progress.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return summary


def run_stepped_batch(
    *,
    selection_path: Path,
    raw_pdac_dir: Path,
    out_dir: Path,
    harness_code_root: Path,
    imaging_report_time_csv: Path | None = None,
    schedule: list[int],
    patient_ids: list[str] | None = None,
    limit: int | None = None,
    base_url: str = DEFAULT_MINIMAX_BASE_URL,
    model: str = DEFAULT_MINIMAX_MODEL,
    api_key_env: str = DEFAULT_MINIMAX_API_KEY_ENV,
    backup_key_env: str | None = DEFAULT_MINIMAX_BACKUP_KEY_ENV,
    reasoning_effort: str = DEFAULT_REASONING_EFFORT,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    transport_mode: str = DEFAULT_TRANSPORT_MODE,
    stream_idle_timeout_seconds: float = DEFAULT_STREAM_IDLE_TIMEOUT_SECONDS,
    http_max_attempts: int = DEFAULT_HTTP_MAX_ATTEMPTS,
    max_steps_per_turn: int = DEFAULT_MAX_STEPS_PER_TURN,
    context_tokens: int = DEFAULT_CONTEXT_TOKENS,
    resume: bool = True,
    clear_stale_guards: bool = False,
    retry_failed_once: bool = True,
) -> dict[str, Any]:
    from concurrent.futures import FIRST_COMPLETED, wait as cf_wait

    os.environ.pop("DASHSCOPE_API_KEY", None)
    base_url = _locked_gateway(base_url, model)
    # Mandatory startup guard: validate 报告时间补充表.csv before launching any workers or LLM calls.
    supp_csv_path = resolve_imaging_report_time_csv(imaging_report_time_csv, raw_pdac_dir=raw_pdac_dir)
    supp_meta = load_imaging_report_time_supplement(supp_csv_path, patient_uid="__startup_check__")
    print(
        f"[IMAGING_SUPP] verified path={supp_meta['path']} rows={supp_meta['total_rows']} "
        f"reported={supp_meta['reported_rows']} verified={supp_meta['verified_rows']} "
        f"sha256={supp_meta['sha256'][:12]}",
        flush=True,
    )
    resolved_keys = _resolve_minimax_keys(api_key_env, backup_key_env)
    key_env_names = [name for name, _ in resolved_keys]

    sel = json.loads(selection_path.read_text(encoding="utf-8"))
    rows = list(sel.get("patients") or [])
    if patient_ids:
        wanted = set(patient_ids)
        rows = [r for r in rows if r["phase15_alias"] in wanted]
        if {r["phase15_alias"] for r in rows} != wanted:
            raise ValueError("V30_REQUESTED_PATIENT_MISSING_FROM_SELECTION")
    if limit is not None:
        rows = rows[:limit]
    all_pids = [r["phase15_alias"] for r in rows]
    if not all_pids or len(all_pids) != len(set(all_pids)):
        raise ValueError("V30_INVALID_HARNESS_PATIENT_SELECTION")

    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    receipts: dict[str, dict[str, Any]] = {}
    pending: list[str] = []
    for row in rows:
        pid = row["phase15_alias"]
        rec = _load_complete_packet(out_dir, row) if resume else None
        if rec is None:
            pending.append(pid)
        else:
            receipts[pid] = rec

    wave_history: list[dict[str, Any]] = []
    tier_idx = 0
    max_tier_idx = len(schedule) - 1
    window_no = 0
    dispatch_counter = 0
    batch_t0 = time.monotonic()
    dispatch_not_before = 0.0

    print(
        f"[HARNESS_BATCH] target={len(all_pids)} cached={len(receipts)} pending={len(pending)} "
        f"model={model} base_url={base_url} schedule={schedule} key_pool={key_env_names}",
        flush=True,
    )
    _write_progress(out_dir, all_pids, receipts, wave_history)

    def _pick_key_pair(idx: int) -> tuple[str, str | None]:
        if len(key_env_names) >= 2:
            p_env = key_env_names[idx % len(key_env_names)]
            b_env = key_env_names[(idx + 1) % len(key_env_names)]
            return p_env, b_env
        return key_env_names[0], None

    max_pool_workers = max(schedule)
    in_flight: dict[Any, str] = {}
    window_results: list[dict[str, Any]] = []
    window_t0 = time.monotonic()

    with ThreadPoolExecutor(max_workers=max_pool_workers) as pool:
        while pending or in_flight:
            target_conc = schedule[tier_idx]
            if not in_flight and (remaining := dispatch_not_before - time.time()) > 0:
                time.sleep(min(30.0, remaining))
                continue
            while pending and len(in_flight) < target_conc and not window_results:
                if not in_flight:
                    window_t0 = time.monotonic()
                pid = pending.pop(0)
                p_env, b_env = _pick_key_pair(dispatch_counter)
                dispatch_counter += 1
                fut = pool.submit(
                    _spawn_patient_subprocess,
                    selection_path=selection_path,
                    patient_id=pid,
                    raw_pdac_dir=raw_pdac_dir,
                    out_dir=out_dir,
                    harness_code_root=harness_code_root,
                    imaging_report_time_csv=supp_csv_path,
                    base_url=base_url,
                    model=model,
                    api_key_env=p_env,
                    backup_key_env=b_env,
                    reasoning_effort=reasoning_effort,
                    timeout_seconds=timeout_seconds,
                    transport_mode=transport_mode,
                    stream_idle_timeout_seconds=stream_idle_timeout_seconds,
                    http_max_attempts=http_max_attempts,
                    max_steps_per_turn=max_steps_per_turn,
                    context_tokens=context_tokens,
                    resume=resume,
                    clear_stale_guards=clear_stale_guards,
                )
                in_flight[fut] = pid
                print(
                    f"[DISPATCH] {pid} key={p_env} (backup={b_env}) active={len(in_flight)}/{target_conc} remaining={len(pending)}",
                    flush=True,
                )

            if not in_flight:
                break
            done_futs, _ = cf_wait(in_flight.keys(), return_when=FIRST_COMPLETED)
            for fut in done_futs:
                pid = in_flight.pop(fut)
                rec = fut.result()
                receipts[pid] = rec
                window_results.append(rec)
                m = rec.get("metrics") or {}
                dispatch_not_before = max(dispatch_not_before, m.get("gateway_retry_not_before_epoch", 0.0))
                print(
                    f"  -> {pid} status={rec.get('status')} cps={rec.get('cp_count')} "
                    f"calls={m.get('provider_calls')} tok={m.get('total_tokens')} "
                    f"elapsed={rec.get('elapsed_seconds')}s "
                    f"429={m.get('http_429_count',0)} 503={m.get('http_503_count',0)} "
                    f"to={m.get('timeout_count',0)} "
                    f"done={sum(1 for r in receipts.values() if r.get('status')=='COMPLETE')}/{len(all_pids)}"
                    + (f" err={rec.get('error_type')}:{str(rec.get('error'))[:120]}" if rec.get("status") != "COMPLETE" else ""),
                    flush=True,
                )
                _write_progress(out_dir, all_pids, receipts, wave_history)

            # Complete the current wave before admitting patients to the next tier.
            if len(window_results) >= target_conc or (not pending and not in_flight):
                window_no += 1
                w_elapsed = round(time.monotonic() - window_t0, 2)
                w_429 = sum((r.get("metrics") or {}).get("http_429_count", 0) for r in window_results)
                w_503 = sum((r.get("metrics") or {}).get("http_503_count", 0) for r in window_results)
                w_to = sum((r.get("metrics") or {}).get("timeout_count", 0) for r in window_results)
                w_fail = sum(1 for r in window_results if r.get("status") != "COMPLETE")
                w_ok = len(window_results) - w_fail
                timeout_rate = sum(bool((r.get("metrics") or {}).get("timeout_count")) for r in window_results) / len(window_results)

                action = "HOLD"
                circuit_break = False
                if w_503 >= 3 and w_ok == 0:
                    action = "CIRCUIT_BREAK_PAUSE_503"
                    circuit_break = True
                elif w_429 or w_503 or timeout_rate >= 0.30:
                    if tier_idx > 0:
                        tier_idx -= 1
                        max_tier_idx = tier_idx
                        action = f"STEP_DOWN_TO_{schedule[tier_idx]}"
                    else:
                        action = "HOLD_MIN_TIER_COOLDOWN"
                    if pending:
                        dispatch_not_before = max(dispatch_not_before, time.time() + 8.0)
                elif not w_to and not w_fail:
                    if tier_idx < max_tier_idx:
                        tier_idx += 1
                        action = f"STEP_UP_TO_{schedule[tier_idx]}"
                    else:
                        action = f"HOLD_MAX_TIER_{schedule[tier_idx]}"

                wave_info = {
                    "wave_no": window_no,
                    "concurrency": target_conc,
                    "patients": [r.get("patient_id") for r in window_results],
                    "ok_count": w_ok,
                    "failed_count": w_fail,
                    "http_429": w_429,
                    "http_503": w_503,
                    "timeouts": w_to,
                    "patient_timeout_rate": round(timeout_rate, 4),
                    "wave_wall_seconds": w_elapsed,
                    "next_action": action,
                }
                wave_history.append(wave_info)
                print(f"[WINDOW {window_no} EVAL] {wave_info}", flush=True)
                window_results = []
                window_t0 = time.monotonic()
                _write_progress(out_dir, all_pids, receipts, wave_history)
                if circuit_break:
                    print("[CIRCUIT BREAKER] Upstream 503 outage detected; halting new dispatches until watchdog detects recovery.", flush=True)
                    pending.clear()
                    retry_failed_once = False

    # Optional single retry pass for any transient failed patients at conservative concurrency
    if retry_failed_once:
        failed_pids = [
            pid for pid in all_pids
            if str(receipts.get(pid, {}).get("error", "")).startswith((
                "GATEWAY_TERMINAL_PROVIDER_ERROR:",
                "GATEWAY_TERMINAL_FAILED:JSONDecodeError",
                "V30_HARNESS_INCOMPLETE_VISIBILITY:",
            ))
        ]
        if failed_pids:
            while (remaining := dispatch_not_before - time.time()) > 0:
                time.sleep(min(30.0, remaining))
            retry_conc = schedule[0]
            window_no += 1
            print(
                f"[RETRY WAVE {window_no}] retrying {len(failed_pids)} failed patients at concurrency={retry_conc}: {failed_pids}",
                flush=True,
            )
            w_t0 = time.monotonic()
            retry_results = []
            with ThreadPoolExecutor(max_workers=retry_conc) as pool:
                futs = {}
                for r_idx, pid in enumerate(failed_pids):
                    p_env, b_env = _pick_key_pair(r_idx + 1)
                    futs[
                        pool.submit(
                            _spawn_patient_subprocess,
                            selection_path=selection_path,
                            patient_id=pid,
                            raw_pdac_dir=raw_pdac_dir,
                            out_dir=out_dir,
                            harness_code_root=harness_code_root,
                            imaging_report_time_csv=supp_csv_path,
                            base_url=base_url,
                            model=model,
                            api_key_env=p_env,
                            backup_key_env=b_env,
                            reasoning_effort=reasoning_effort,
                            timeout_seconds=timeout_seconds,
                            transport_mode=transport_mode,
                            stream_idle_timeout_seconds=stream_idle_timeout_seconds,
                            http_max_attempts=http_max_attempts,
                            max_steps_per_turn=max_steps_per_turn,
                            context_tokens=context_tokens,
                            resume=resume,
                            clear_stale_guards=clear_stale_guards,
                        )
                    ] = pid
                for fut in as_completed(futs):
                    pid = futs[fut]
                    rec = fut.result()
                    receipts[pid] = rec
                    retry_results.append(rec)
                    print(f"  [RETRY] -> {pid} status={rec.get('status')} cps={rec.get('cp_count')} elapsed={rec.get('elapsed_seconds')}s", flush=True)
                    _write_progress(out_dir, all_pids, receipts, wave_history)
            wave_history.append({
                "wave_no": window_no,
                "is_retry_wave": True,
                "concurrency": retry_conc,
                "patients": failed_pids,
                "ok_count": sum(1 for r in retry_results if r.get("status") == "COMPLETE"),
                "failed_count": sum(1 for r in retry_results if r.get("status") != "COMPLETE"),
                "wave_wall_seconds": round(time.monotonic() - w_t0, 2),
                "next_action": "RETRY_COMPLETE",
            })

    summary = _write_progress(out_dir, all_pids, receipts, wave_history)
    summary["batch_total_wall_seconds"] = round(time.monotonic() - batch_t0, 2)
    (out_dir / "harness_batch_progress.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return summary


def probe_minimax_endpoints(
    *,
    base_url: str = DEFAULT_MINIMAX_BASE_URL,
    api_key_env: str = DEFAULT_MINIMAX_API_KEY_ENV,
    backup_key_env: str | None = DEFAULT_MINIMAX_BACKUP_KEY_ENV,
    model: str = DEFAULT_MINIMAX_MODEL,
) -> dict[str, Any]:
    """Check the locked endpoint with a synthetic JSON completion."""
    import httpx

    endpoint = _locked_gateway(base_url, model)
    keys = _resolve_minimax_keys(api_key_env, backup_key_env)
    checks: list[dict[str, Any]] = []
    ok_keys: list[str] = []
    with httpx.Client(timeout=httpx.Timeout(45.0, connect=10.0), trust_env=False, follow_redirects=False) as client:
        for key_env, secret in keys:
            started = time.monotonic()
            row: dict[str, Any] = {"key_env": key_env}
            try:
                response = client.post(
                    f"{endpoint}/chat/completions",
                    headers={"Authorization": f"Bearer {secret}"},
                    json={
                        "model": model,
                        "messages": [{"role": "user", "content": 'Return only {"ready":true} as JSON.'}],
                        "max_tokens": 64,
                        "temperature": DEFAULT_TEMPERATURE,
                        "reasoning_effort": DEFAULT_REASONING_EFFORT,
                        "response_format": {"type": "json_object"},
                    },
                )
                row.update(http_status=response.status_code, retry_after=response.headers.get("retry-after"),
                           request_id=response.headers.get("x-request-id"))
                if response.is_success:
                    body = response.json()
                    row.update(response_model=body.get("model"), usage=body.get("usage"))
                    if row["response_model"] == model and body.get("choices"):
                        ok_keys.append(key_env)
                else:
                    try:
                        error = response.json().get("error") or {}
                    except (ValueError, AttributeError):
                        error = {}
                    if isinstance(error, dict):
                        message = str(error.get("message") or "")
                        for _, configured_secret in keys:
                            message = message.replace(configured_secret, "[redacted]")
                        row.update(provider_error_type=error.get("type"), provider_error_code=error.get("code"),
                                   provider_message=message[:240])
            except (httpx.HTTPError, ValueError, AttributeError) as exc:
                row["error_type"] = type(exc).__name__
            row["elapsed_seconds"] = round(time.monotonic() - started, 2)
            checks.append(row)
    entry = {"base_url": endpoint, "ok_keys": ok_keys, "checks": checks}
    return {
        "probed_at_utc": datetime.now(UTC).isoformat(),
        "model": model,
        "synthetic_no_patient_data": True,
        "ready": bool(ok_keys),
        "recommended": entry if ok_keys else None,
        "endpoints": [entry],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="v3.0.2 MiniMax-M4 LLM Episode Harness Batch Runner")
    parser.add_argument("--probe-only", action="store_true", help="Probe authorized MiniMax-M4 endpoints and exit")
    parser.add_argument("--selection", type=Path, default=None)
    parser.add_argument("--raw-pdac-dir", type=Path, default=DEFAULT_RAW_PDAC_DIR)
    parser.add_argument("--out-dir", type=Path, default=None)
    parser.add_argument("--harness-code-root", type=Path, default=DEFAULT_HARNESS_FROZEN_CODE)
    parser.add_argument(
        "--imaging-report-time-csv",
        type=Path,
        default=None,
        help="Mandatory path to 报告时间补充表.csv (or set PDAC_IMAGING_REPORT_TIME_CSV / private/supplements/报告时间补充表.csv)",
    )
    parser.add_argument("--base-url", default=DEFAULT_MINIMAX_BASE_URL)
    parser.add_argument("--model", default=DEFAULT_MINIMAX_MODEL)
    parser.add_argument("--api-key-env", default=DEFAULT_MINIMAX_API_KEY_ENV)
    parser.add_argument("--backup-key-env", default=DEFAULT_MINIMAX_BACKUP_KEY_ENV)
    parser.add_argument("--reasoning-effort", default=DEFAULT_REASONING_EFFORT)
    parser.add_argument("--timeout-seconds", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    parser.add_argument("--transport-mode", choices=("stream", "nonstream"), default=DEFAULT_TRANSPORT_MODE)
    parser.add_argument("--stream-idle-timeout-seconds", type=float, default=DEFAULT_STREAM_IDLE_TIMEOUT_SECONDS)
    parser.add_argument("--http-max-attempts", type=int, default=DEFAULT_HTTP_MAX_ATTEMPTS)
    parser.add_argument("--max-steps-per-turn", type=int, default=DEFAULT_MAX_STEPS_PER_TURN)
    parser.add_argument("--context-tokens", type=int, default=DEFAULT_CONTEXT_TOKENS)
    parser.add_argument("--schedule", default="3,6,8,10", help="Comma-separated step-up concurrency tiers")
    parser.add_argument("--patients", nargs="*", default=None)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument(
        "--clear-stale-guards",
        action="store_true",
        help="Skip stale IN_FLIGHT ledgers and explicitly retry unresolved EXTERNAL_OUTCOME_UNKNOWN invocations",
    )
    parser.add_argument("--no-retry-failed", action="store_true")
    parser.add_argument("--worker-patient", default=None, help="Internal single-patient worker mode")
    args = parser.parse_args(argv)

    if args.probe_only:
        probe = probe_minimax_endpoints(
            base_url=args.base_url,
            api_key_env=args.api_key_env,
            backup_key_env=args.backup_key_env or None,
            model=args.model,
        )
        print(json.dumps(probe, ensure_ascii=False, indent=2), flush=True)
        return 0 if probe["ready"] else 3

    if args.selection is None or args.out_dir is None:
        parser.error("--selection and --out-dir are required unless --probe-only is set")

    if args.worker_patient:
        sel = json.loads(args.selection.read_text(encoding="utf-8"))
        row = next((r for r in sel.get("patients") or [] if r["phase15_alias"] == args.worker_patient), None)
        if row is None:
            raise KeyError(f"PATIENT_NOT_IN_SELECTION:{args.worker_patient}")
        rec = run_single_patient_worker(
            patient_row=row,
            raw_pdac_dir=args.raw_pdac_dir,
            out_dir=args.out_dir,
            harness_code_root=args.harness_code_root,
            imaging_report_time_csv=args.imaging_report_time_csv,
            base_url=args.base_url,
            model=args.model,
            api_key_env=args.api_key_env,
            backup_key_env=args.backup_key_env or None,
            reasoning_effort=args.reasoning_effort,
            timeout_seconds=args.timeout_seconds,
            transport_mode=args.transport_mode,
            stream_idle_timeout_seconds=args.stream_idle_timeout_seconds,
            http_max_attempts=args.http_max_attempts,
            max_steps_per_turn=args.max_steps_per_turn,
            context_tokens=args.context_tokens,
            resume=args.resume,
            clear_stale_guards=args.clear_stale_guards,
        )
        print(json.dumps({k: v for k, v in rec.items() if k != "traceback"}, ensure_ascii=False, indent=2), flush=True)
        return 0 if rec.get("status") == "COMPLETE" else 2

    schedule = [int(x.strip()) for x in args.schedule.split(",") if x.strip()]
    if not schedule or any(x < 1 for x in schedule):
        raise ValueError(f"INVALID_SCHEDULE:{args.schedule}")
    summary = run_stepped_batch(
        selection_path=args.selection,
        raw_pdac_dir=args.raw_pdac_dir,
        out_dir=args.out_dir,
        harness_code_root=args.harness_code_root,
        imaging_report_time_csv=args.imaging_report_time_csv,
        schedule=schedule,
        patient_ids=args.patients,
        limit=args.limit,
        base_url=args.base_url,
        model=args.model,
        api_key_env=args.api_key_env,
        backup_key_env=args.backup_key_env or None,
        reasoning_effort=args.reasoning_effort,
        timeout_seconds=args.timeout_seconds,
        transport_mode=args.transport_mode,
        stream_idle_timeout_seconds=args.stream_idle_timeout_seconds,
        http_max_attempts=args.http_max_attempts,
        max_steps_per_turn=args.max_steps_per_turn,
        context_tokens=args.context_tokens,
        resume=args.resume,
        clear_stale_guards=args.clear_stale_guards,
        retry_failed_once=not args.no_retry_failed,
    )
    print(
        json.dumps(
            {k: v for k, v in summary.items() if k != "patients"},
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    return 0 if summary["completed_count"] == summary["total_target"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
