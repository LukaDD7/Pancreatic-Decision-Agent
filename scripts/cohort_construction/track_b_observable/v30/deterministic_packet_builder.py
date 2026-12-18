"""Path 2 (0-LLM) Deterministic Clock-Gated Longitudinal Packet Builder & Tier-1 vs. Tier-2 Audit.

Produces v3.0-compatible purified longitudinal ``packet.json`` files directly from raw PDAC
bundles (``/Volumes/CASIA-LUCA/PDAC/batches.zip``) at 0 LLM cost:
  - Strictly gates every document, laboratory, pathology, and certified imaging report by
    ``available_time <= CP_cutoff`` (never assumes unknown ``available_time`` is known).
  - Strictly excludes postoperative/surgical/outcome records, consent forms, checklists,
    nursing/QC forms, and retrospective preoperative intent documents (``术前小结``, ``术前讨论``, etc.).
  - Scrubs residual in-line retrospective surgery-booking clauses inside pre-decision ward notes.
  - Tags every packet explicitly with ``packet_source = "DETERMINISTIC_CLOCK_GATED"`` and
    verifies ``assert_no_outcome_leakage``.
  - Provides a read-only Tier-1 (21 frozen LLM Episode Harness cases) vs. Tier-2 consistency audit
    quantifying document-level visibility agreement, stripping agreement, future zero-leakage rate,
    and residual discrepancy taxonomy.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from typing import Any
import zipfile

from .outcome_vault import (
    _CONSENT_OR_BOILERPLATE_BODY_RE,
    _OP_NARRATIVE_BODY_MARKER_RE,
    _is_pancreatic_resection_specimen,
    assert_no_outcome_leakage,
)
from .phase15_prep import DEFAULT_HARNESS_DEV_ROOT, resolve_raw_pdac_dir, scan_existing_episode_harness_packets


PACKET_SOURCE_TIER2: str = "DETERMINISTIC_CLOCK_GATED"

STANDARD_DECISION_QUESTION: str = (
    "围绕患者的根治性切除管理目标，根据截至当前时点已获得的临床信息及此前决策历史，"
    "重新评估患者当前状态，并确定现阶段合理的管理方向、行动及后续条件。"
)

# 1. Administrative / consent / nursing / checklist documents (always excluded — mirrors Tier-1 source-filter)
STRIP_ADMIN_AND_CONSENT_TITLE_RE = re.compile(
    r"(知情同意|同意书|授权委托|核查|交接|护理|健康教育|评估单|评估记录单|风险评估|质量监控|"
    r"物品清单|入院介绍|体温单|医嘱|麻醉|经腹手术$|腔镜下手术$|输液港|临床路径|压疮|跌倒|VTE|深静脉血栓|"
    r"导管|疼痛|营养风险|告知书|委托书|谈话记录|收费|清单|登记表|申请单|随访|转科)"
)

# 2. Retrospective preoperative intent & surgical/post-operative outcome documents (hard pre-decision barrier)
# Note: prior pre-surgery hospitalization 出院小结/出院记录 (e.g., earlier NAT/ERCP admission) is gated by
# surgery_anchor_time & CP_cutoff, whereas post-surgery discharge summaries are excluded by surgery_anchor_time.
STRIP_RETROSPECTIVE_INTENT_TITLE_RE = re.compile(
    r"(术前小结|术前讨论|疑难病例讨论|病例讨论|手术讨论|手术记录|术后首次|术后.*病程|术后.*记录|"
    r"出院证|死亡记录|死亡讨论|胰十二指肠切除术|远端胰腺切除术|胰体尾.*切除术|"
    r"全胰切除术|剖腹探查术|腹腔镜探查术|旁路术|吻合术|切除术X\d|手术治疗)"
)

# 3. Eligible pre-decision clinical narrative documents (mirrors Tier-1 kept titles)
ELIGIBLE_CLINICAL_NOTE_TITLE_RE = re.compile(
    r"(入院记录|首次病程|主治.*查房|主任.*查房|主诊.*查房|副主任.*查房|上级.*查房|"
    r"日常病程|阶段小结|会诊|病程记录|门诊病历|抢救记录|交班记录|接班记录|出院小结|出院记录)"
)

# 4. In-line retrospective surgery-plan / booking clauses & contemporaneous plan blocks scrubbed from pre-decision notes
SCRUB_RETROSPECTIVE_INTENT_LINE_RE = re.compile(
    r"[^。；\n]{0,40}(?:"
    r"拟于(?:明日|今|后日|\d+月\d+日).{0,20}(?:全麻下行|行手术|行胰|行根治|行切除|行探查)"
    r"|已预约手术室|已安排手术|手术室已通知|已签署(?:手术)?知情同意书|已备血.{0,15}明日手术"
    r"|完善术前准备.{0,20}(?:明日|择期)行(?:胰十二指肠|胰体尾|远端胰腺|全胰|根治性).*切除"
    r"|拟择期行(?:胰十二指肠|胰体尾|远端胰腺|全胰|根治性).*切除"
    r")[^。；\n]{0,60}[。；]?"
)
SCRUB_ANCHOR_PLAN_BLOCK_RE = re.compile(
    r"(?:诊疗计划|下一步诊疗计划|治疗计划|拟行治疗方案)[:：][\s\S]{0,600}$"
)

# 5. Core PDAC-relevant laboratory markers for concise, high-signal lab batch projection
PDAC_KEY_LAB_ITEMS_RE = re.compile(
    r"(CA19-?9|糖类抗原19-?9|癌胚抗原|CEA|CA125|糖类抗原125|CA50|CA242|"
    r"总胆红素|直接胆红素|间接胆红素|丙氨酸氨基转移酶|天门冬氨酸氨基转移酶|ALT|AST|碱性磷酸酶|γ-谷氨酰|"
    r"白蛋白|前白蛋白|总蛋白|血红蛋白|白细胞计数|中性粒细胞|血小板计数|"
    r"凝血酶原时间|国际标准化比值|INR|D-二聚体|纤维蛋白原|"
    r"肌酐|尿素|葡萄糖|糖化血红蛋白|淀粉酶|脂肪酶|C-反应蛋白|降钙素原|甲胎蛋白|AFP)"
)

# 6. PII light scrubbing (names/phones/addresses in headers, preserving all clinical facts)
_HEADER_PII_RE = re.compile(
    r"(?:姓名[:：]\s*[^\s，。,；;]{1,12}|联系方式[:：]\s*[^\s，。,；;]{4,24}|电话[:：]\s*\d{7,15}|现居住地址[:：][^\n，。,]{2,40})"
)


def parse_clinical_dt(raw: Any) -> tuple[datetime | None, str]:
    """Parse EHR timestamp string into ``(datetime, precision)`` where precision is SECOND|MINUTE|DAY|UNKNOWN."""
    if raw is None:
        return None, "UNKNOWN"
    s = str(raw).strip()
    if not s:
        return None, "UNKNOWN"
    m_sec = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})[T\s](\d{1,2}):(\d{2}):(\d{2})", s)
    if m_sec:
        try:
            dt = datetime(*(int(g) for g in m_sec.groups()))
            return dt, "SECOND"
        except ValueError:
            return None, "UNKNOWN"
    m_min = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})[T\s](\d{1,2}):(\d{2})", s)
    if m_min:
        try:
            dt = datetime(*(int(g) for g in m_min.groups()), 0)
            return dt, "MINUTE"
        except ValueError:
            return None, "UNKNOWN"
    m_day = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})", s)
    if m_day:
        try:
            dt = datetime(int(m_day.group(1)), int(m_day.group(2)), int(m_day.group(3)), 23, 59, 59)
            return dt, "DAY"
        except ValueError:
            return None, "UNKNOWN"
    return None, "UNKNOWN"


def _is_available_at_cutoff(
    avail_dt: datetime | None,
    avail_prec: str,
    cutoff_dt: datetime,
    cutoff_prec: str,
) -> bool:
    """Strict conservative clock comparison: unknown available_time is NEVER treated as known/available."""
    if avail_dt is None or avail_prec == "UNKNOWN":
        return False
    if avail_prec == "DAY":
        # Day-only available date is conservatively available ONLY if strictly earlier calendar day
        # (same-day report with unknown hour cannot be guaranteed available before an intra-day CP!)
        if cutoff_prec == "DAY":
            return avail_dt.date() <= cutoff_dt.date()
        return avail_dt.date() < cutoff_dt.date()
    return avail_dt <= cutoff_dt


def classify_document_eligibility(title: str, body: str) -> tuple[bool, str]:
    """Deterministic pre-decision eligibility decision for a single clinical document."""
    t = str(title or "").strip()
    b = str(body or "").strip()
    if not b:
        return False, "EMPTY_BODY"
    if STRIP_ADMIN_AND_CONSENT_TITLE_RE.search(t):
        return False, "ADMIN_OR_CONSENT_TITLE"
    if STRIP_RETROSPECTIVE_INTENT_TITLE_RE.search(t):
        return False, "RETROSPECTIVE_INTENT_OR_SURGICAL_TITLE"
    if _CONSENT_OR_BOILERPLATE_BODY_RE.search(b):
        return False, "CONSENT_BOILERPLATE_BODY"
    if not ELIGIBLE_CLINICAL_NOTE_TITLE_RE.search(t):
        return False, "NON_CLINICAL_NOTE_TITLE"
    # Catch mis-titled operative notes sneaking in under generic titles
    if re.search(r"手术经过[:：]|实施手术名称[:：]|麻醉成功后.{0,30}(?:铺单|进腹)", b):
        return False, "OPERATIVE_NARRATIVE_BODY"
    return True, "ELIGIBLE_PRE_DECISION_NOTE"


def _find_surgery_anchor_dt(bundle: dict[str, Any]) -> datetime | None:
    """Identify earliest index surgical/exploration timestamp so all CPs remain strictly pre-operative."""
    candidates: list[datetime] = []
    for d in bundle.get("documents_all") or []:
        nm = str(d.get("文书名称") or "")
        txt = str(d.get("document_text") or "")
        if STRIP_ADMIN_AND_CONSENT_TITLE_RE.search(nm) or _CONSENT_OR_BOILERPLATE_BODY_RE.search(txt):
            continue
        if any(k in nm for k in ("手术记录", "术后首次", "切除术", "探查术")) and _OP_NARRATIVE_BODY_MARKER_RE.search(txt):
            # Prefer explicit 手术时间 inside op note if present
            m_op = re.search(r"手术时间[:：]\s*(\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:\s+\d{1,2}:\d{2})?)", txt)
            if m_op:
                dt, _ = parse_clinical_dt(m_op.group(1))
                if dt and dt.year >= 2020:
                    candidates.append(dt)
                    continue
            dt, _ = parse_clinical_dt(d.get("create_time") or d.get("CREATE_DATE_TIME"))
            if dt and dt.year >= 2020:
                candidates.append(dt)
    for p in bundle.get("pathology_all") or []:
        if _is_pancreatic_resection_specimen(p):
            dt, _ = parse_clinical_dt(p.get("specimen_date_parsed") or p.get("received_date_parsed") or p.get("report_date_parsed"))
            if dt and dt.year >= 2020:
                # Specimen date is day-only; use start of specimen day as hard surgery boundary
                candidates.append(datetime(dt.year, dt.month, dt.day, 0, 0, 0))
    return min(candidates) if candidates else None


def _scrub_note_text(text: str, max_chars: int = 3200) -> str:
    cleaned = SCRUB_RETROSPECTIVE_INTENT_LINE_RE.sub("[术前意向计划句已按净化策略剥离]", text)
    cleaned = SCRUB_ANCHOR_PLAN_BLOCK_RE.sub("[同期诊疗计划段已按净化策略剥离]", cleaned)
    cleaned = _HEADER_PII_RE.sub("[已去标识化]", cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 1] + "…"
    return cleaned


def _extract_bundle_sources(bundle: dict[str, Any], surgery_anchor: datetime | None) -> list[dict[str, Any]]:
    """Extract normalized, clock-annotated pre-surgery candidate evidence items from a raw bundle."""
    items: list[dict[str, Any]] = []

    # 1. Pre-decision clinical documents
    seen_doc_hashes: set[str] = set()
    for idx, d in enumerate(bundle.get("documents_all") or []):
        title = str(d.get("文书名称") or "").strip()
        raw_text = str(d.get("document_text") or "")
        ok, reason = classify_document_eligibility(title, raw_text)
        dt, prec = parse_clinical_dt(d.get("create_time") or d.get("CREATE_DATE_TIME") or d.get("admission_time"))
        if surgery_anchor is not None and dt is not None and dt >= surgery_anchor:
            ok = False
            reason = "POST_SURGERY_TIMESTAMP"
        if not ok or dt is None:
            continue
        doc_sha = str(d.get("content_sha256") or sha256(raw_text.encode("utf-8")).hexdigest())
        if doc_sha in seen_doc_hashes:
            continue
        seen_doc_hashes.add(doc_sha)
        scrubbed = _scrub_note_text(raw_text)
        if not scrubbed:
            continue
        items.append({
            "kind": "临床文书",
            "title": title,
            "available_dt": dt,
            "precision": prec,
            "available_iso": dt.strftime("%Y-%m-%dT%H:%M") if prec != "DAY" else dt.strftime("%Y-%m-%d"),
            "source_key": str(d.get("source_record_key") or d.get("row_hash") or f"doc_{idx}"),
            "content_sha256": doc_sha,
            "text": scrubbed,
            "is_cp_anchor_candidate": True,
        })

    # 2. Certified-clock imaging reports ONLY (unknown available_time is strictly withheld per AGENTS.md Sec 12)
    for idx, im in enumerate(bundle.get("imaging_all") or []):
        avail_raw = im.get("available_time") or im.get("report_datetime")
        avail_status = str(im.get("available_time_status") or "").strip()
        if not avail_raw or ("未认证" in avail_status or "UNKNOWN" in avail_status.upper()):
            continue
        dt, prec = parse_clinical_dt(avail_raw)
        if dt is None or (surgery_anchor is not None and dt >= surgery_anchor):
            continue
        findings = str(im.get("original_findings") or "").strip()
        impr = str(im.get("original_impression") or "").strip()
        body = f"[{im.get('exam_method') or '影像检查'}] 所见：{findings} 结论：{impr}".strip()
        if not body:
            continue
        items.append({
            "kind": "影像报告",
            "title": str(im.get("exam_method") or "影像报告"),
            "available_dt": dt,
            "precision": prec,
            "available_iso": dt.strftime("%Y-%m-%dT%H:%M") if prec != "DAY" else dt.strftime("%Y-%m-%d"),
            "source_key": str(im.get("index_report_uid") or f"img_{idx}"),
            "content_sha256": sha256(body.encode("utf-8")).hexdigest(),
            "text": body[:2400],
            "is_cp_anchor_candidate": False,
        })

    # 3. Pre-decision biopsy/EUS-FNA pathology ONLY (never surgical resection pathology; gated by report_date_parsed)
    for idx, p in enumerate(bundle.get("pathology_all") or []):
        if _is_pancreatic_resection_specimen(p):
            continue
        dt, prec = parse_clinical_dt(p.get("report_date_parsed") or p.get("报告日期"))
        if dt is None or (surgery_anchor is not None and dt >= surgery_anchor):
            continue
        body = " | ".join(
            str(p.get(k) or "").strip()
            for k in ("标本类型", "标本名称", "病理诊断", "补充意见1")
            if str(p.get(k) or "").strip()
        )
        if not body:
            continue
        items.append({
            "kind": "病理报告",
            "title": str(p.get("标本名称") or p.get("标本类型") or "穿刺/活检病理"),
            "available_dt": dt,
            "precision": prec,
            "available_iso": dt.strftime("%Y-%m-%d"),
            "source_key": str(p.get("canonical_source_record_key") or p.get("pathology_record_uid") or f"path_{idx}"),
            "content_sha256": sha256(body.encode("utf-8")).hexdigest(),
            "text": body[:1800],
            "is_cp_anchor_candidate": False,
        })

    # 4. Laboratory panels grouped by certified available_time / report_time (filtered to key PDAC clinical markers)
    lab_batches: dict[str, list[str]] = defaultdict(list)
    lab_dt_map: dict[str, tuple[datetime, str]] = {}
    for lb in bundle.get("laboratory_all") or []:
        avail_raw = lb.get("available_time") or lb.get("report_time")
        dt, prec = parse_clinical_dt(avail_raw)
        if dt is None or (surgery_anchor is not None and dt >= surgery_anchor):
            continue
        iname = str(lb.get("item_name") or "").strip()
        if not iname or not PDAC_KEY_LAB_ITEMS_RE.search(iname):
            continue
        val = str(lb.get("result_raw") or lb.get("result_text_value") or "").strip()
        unit = str(lb.get("unit_raw") or "").strip()
        if not val:
            continue
        # Bucket by hour-level report batch to keep history readable and faithful
        batch_key = dt.strftime("%Y-%m-%dT%H:%M") if prec != "DAY" else dt.strftime("%Y-%m-%d")
        entry = f"{iname}: {val}{(' ' + unit) if unit else ''}"
        if entry not in lab_batches[batch_key]:
            lab_batches[batch_key].append(entry)
            if batch_key not in lab_dt_map or dt > lab_dt_map[batch_key][0]:
                lab_dt_map[batch_key] = (dt, prec)

    for bkey, entries in sorted(lab_batches.items()):
        dt, prec = lab_dt_map[bkey]
        body = f"检验报告（签发时间 {bkey}）：" + "；".join(entries[:35])
        items.append({
            "kind": "检验报告",
            "title": f"关键检验组合 ({bkey})",
            "available_dt": dt,
            "precision": prec,
            "available_iso": bkey,
            "source_key": f"lab_batch_{bkey}",
            "content_sha256": sha256(body.encode("utf-8")).hexdigest(),
            "text": body,
            "is_cp_anchor_candidate": False,
        })

    items.sort(key=lambda x: (x["available_dt"], 0 if x["kind"] == "临床文书" else 1, x["source_key"]))
    return items


def _select_checkpoint_times(items: list[dict[str, Any]], *, min_cps: int = 2, max_cps: int = 5) -> list[tuple[datetime, str]]:
    """Deterministically pick 2..5 chronological pre-decision checkpoints with meaningful evidence deltas."""
    doc_anchors = sorted(
        {(it["available_dt"], it["precision"]) for it in items if it["is_cp_anchor_candidate"]},
        key=lambda x: x[0],
    )
    all_anchors = sorted({(it["available_dt"], it["precision"]) for it in items}, key=lambda x: x[0])
    anchors = doc_anchors if len(doc_anchors) >= min_cps else all_anchors
    if not anchors:
        return []
    if len(anchors) == 1:
        return [anchors[0]]

    # Greedily keep anchors separated by >= 60 minutes (or distinct dates) to avoid duplicate-minute turns
    spaced: list[tuple[datetime, str]] = [anchors[0]]
    for dt, prec in anchors[1:]:
        if (dt - spaced[-1][0]) >= timedelta(minutes=60):
            spaced.append((dt, prec))
    if len(spaced) < min_cps and len(anchors) >= min_cps:
        spaced = [anchors[0], anchors[-1]]

    if len(spaced) <= max_cps:
        return spaced

    # Uniformly subsample max_cps milestones preserving earliest (baseline) and latest (final pre-op)
    chosen_idxs = [0]
    for k in range(1, max_cps - 1):
        pos = round(k * (len(spaced) - 1) / (max_cps - 1))
        if pos not in chosen_idxs:
            chosen_idxs.append(pos)
    if (len(spaced) - 1) not in chosen_idxs:
        chosen_idxs.append(len(spaced) - 1)
    return [spaced[i] for i in sorted(chosen_idxs)]


def build_deterministic_packet(
    bundle: dict[str, Any],
    *,
    patient_id: str,
    index_year: int | None = None,
    subcohort_tags: list[str] | None = None,
    explicit_cp_times: list[tuple[datetime, str]] | None = None,
) -> dict[str, Any]:
    """Build a single v3.0 purified longitudinal packet strictly via deterministic clock gating (0 LLM)."""
    surgery_anchor = _find_surgery_anchor_dt(bundle)
    items = _extract_bundle_sources(bundle, surgery_anchor)

    if explicit_cp_times is not None:
        cp_times = explicit_cp_times
    else:
        cp_times = _select_checkpoint_times(items, min_cps=2, max_cps=5)
        # Fallback if a patient had all clinical notes post-dated or sparse: include earliest available pre-op items
        if not cp_times and items:
            cp_times = [(items[0]["available_dt"], items[0]["precision"])]

    turns: list[dict[str, Any]] = []
    released_keys: set[str] = set()
    source_counter = 0
    cumulative_source_index: dict[str, list[dict[str, Any]]] = {}
    cp_ids: list[str] = []
    episode_predecessors: dict[str, str | None] = {}

    for idx, (cp_dt, cp_prec) in enumerate(cp_times, start=1):
        cp_id = f"CP{idx:02d}"
        pred_cp = cp_ids[-1] if cp_ids else None
        cp_ids.append(cp_id)
        episode_predecessors[cp_id] = pred_cp

        delta_history: list[dict[str, Any]] = []
        for it in items:
            if it["source_key"] in released_keys:
                continue
            if _is_available_at_cutoff(it["available_dt"], it["precision"], cp_dt, cp_prec):
                released_keys.add(it["source_key"])
                source_counter += 1
                handle = f"资料 {source_counter}"
                delta_history.append({
                    "source": handle,
                    "documents": [{
                        "type": it["kind"],
                        "doc_type": it["title"],
                        "available_time": it["available_iso"],
                        "excerpts": [{"field": "content", "text": it["text"]}],
                    }],
                })
                cumulative_source_index[handle] = [{
                    "supplied_at": cp_id,
                    "available_time": it["available_iso"],
                    "precision": it["precision"],
                    "kind": it["kind"],
                    "title": it["title"],
                    "source_key": it["source_key"],
                    "content_sha256": it["content_sha256"],
                    "characters": len(it["text"]),
                }]

        dt_str = cp_dt.strftime("%Y-%m-%dT%H:%M") if cp_prec != "DAY" else cp_dt.strftime("%Y-%m-%d")
        user_obj: dict[str, Any] = {
            "checkpoint": cp_id,
            "decision_time": {"original": dt_str, "precision": "MINUTE" if cp_prec != "DAY" else "DAY"},
            "decision_question": STANDARD_DECISION_QUESTION,
            "history": delta_history,
        }
        if not delta_history:
            user_obj["availability"] = "本轮没有实质新增的可见资料。请按本轮时点评估。"

        turns.append({
            "cp": cp_id,
            "user": user_obj,
            "episode_adjacent_from": pred_cp,
            "predecessor_cp": pred_cp,
            "source_index": dict(cumulative_source_index),
            "reset": False,
        })

    packet: dict[str, Any] = {
        "packet_version": "v3.0",
        "packet_source": PACKET_SOURCE_TIER2,
        "patient_id": patient_id,
        "index_year": index_year,
        "subcohort_tags": list(subcohort_tags or ["REPRESENTATIVE"]),
        "cp_ids": cp_ids,
        "episode_predecessors": episode_predecessors,
        "surgery_anchor_excluded_from_iso": surgery_anchor.strftime("%Y-%m-%dT%H:%M") if surgery_anchor else None,
        "turns": turns,
    }
    assert_no_outcome_leakage(packet, scan_outcome_regex=False, context_label=f"tier2_packet:{patient_id}")
    return packet


def build_packets_for_phase15_selection(
    *,
    selection_json_path: Path = Path("private/v30_runs/phase15_n60_prep/phase15_n60_selection.json"),
    raw_pdac_dir: Path | None = None,
    packets_out_dir: Path = Path("private/v30_runs/phase15_n60_prep/packets"),
) -> dict[str, Any]:
    """Generate Tier-2 deterministic clock-gated longitudinal packets for all 60 Phase 1.5 patients (0 LLM)."""
    sel = json.loads(Path(selection_json_path).resolve().read_text(encoding="utf-8"))
    data_dir = resolve_raw_pdac_dir(raw_pdac_dir)
    batches_zip = data_dir / "batches.zip"
    if not batches_zip.is_file():
        raise FileNotFoundError(f"V30_BATCHES_ZIP_NOT_FOUND:{batches_zip}")

    out_root = Path(packets_out_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True, mode=0o700)

    t0 = datetime.now(UTC)
    per_patient: list[dict[str, Any]] = []
    total_cps = 0
    total_sources = 0
    zero_cp_patients: list[str] = []
    single_cp_patients: list[str] = []

    with zipfile.ZipFile(batches_zip) as zf:
        for prow in sel["patients"]:
            alias = prow["phase15_alias"]
            bundle = json.loads(zf.read(prow["archive_relpath"]))
            # Strictly whitelist valid schemas.SubcohortTag literals (NEVER leak OutcomeClass enums into packets!)
            valid_subcohort_tags = {
                "REPRESENTATIVE",
                "ENRICHED_ABORTED_OR_R1R2",
                "ENRICHED_NAT_CONVERSION",
                "ENRICHED_CLOCK_ASYNC",
                "CONTROL_R0_UNCOMPLICATED",
            }
            tags = [t for t in (prow.get("subcohort_tags") or []) if t in valid_subcohort_tags]
            if prow["subcohort_track"] == "REPRESENTATIVE":
                tags = ["REPRESENTATIVE", *[t for t in tags if t != "REPRESENTATIVE"]]
            else:
                tags = [t for t in tags if t != "REPRESENTATIVE"] or ["ENRICHED_ABORTED_OR_R1R2"]

            pkt = build_deterministic_packet(
                bundle,
                patient_id=alias,
                index_year=prow["confirm_year"],
                subcohort_tags=tags,
            )
            pdir = out_root / alias
            pdir.mkdir(parents=True, exist_ok=True, mode=0o700)
            serialized = json.dumps(pkt, ensure_ascii=False, indent=2) + "\n"
            pkt_file = pdir / "packet.json"
            pkt_file.write_text(serialized, encoding="utf-8")

            n_cps = len(pkt["cp_ids"])
            n_srcs = len(pkt["turns"][-1]["source_index"]) if pkt["turns"] else 0
            total_cps += n_cps
            total_sources += n_srcs
            if n_cps == 0:
                zero_cp_patients.append(alias)
            elif n_cps == 1:
                single_cp_patients.append(alias)
            per_patient.append({
                "phase15_alias": alias,
                "patient_uid": prow["patient_uid"],
                "split": prow["split"],
                "subcohort_track": prow["subcohort_track"],
                "n_cps": n_cps,
                "cp_ids": pkt["cp_ids"],
                "n_visible_sources_final_cp": n_srcs,
                "surgery_anchor_excluded_from_iso": pkt["surgery_anchor_excluded_from_iso"],
                "packet_sha256": sha256(serialized.encode("utf-8")).hexdigest(),
            })

    elapsed = (datetime.now(UTC) - t0).total_seconds()
    summary = {
        "packet_source": PACKET_SOURCE_TIER2,
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "elapsed_seconds": round(elapsed, 2),
        "total_patients": len(per_patient),
        "total_checkpoints": total_cps,
        "mean_cps_per_patient": round(total_cps / len(per_patient), 2) if per_patient else 0.0,
        "longitudinal_ge2_cp_patients": sum(p["n_cps"] >= 2 for p in per_patient),
        "single_cp_patients": single_cp_patients,
        "zero_cp_patients": zero_cp_patients,
        "total_visible_sources_across_60": total_sources,
        "packets_dir": str(out_root),
        "patients": per_patient,
    }
    summary_file = out_root.parent / "tier2_packets_build_summary.json"
    summary_file.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary["summary_path"] = str(summary_file)
    return summary


# ---------------------------------------------------------------------------
# Read-Only Tier-1 (21 Frozen LLM Episode Harness Cases) vs. Tier-2 Audit
# ---------------------------------------------------------------------------

def _extract_tier1_source_clock(src_meta: dict[str, Any]) -> tuple[datetime | None, str]:
    """Extract Tier-1 source availability clock from source-inventory entry."""
    avail = src_meta.get("availability") or {}
    if isinstance(avail, dict) and avail.get("value"):
        dt, prec = parse_clinical_dt(avail.get("value"))
        if dt is not None:
            return dt, prec
    for clk in src_meta.get("clocks") or []:
        if not isinstance(clk, dict):
            continue
        lbl = str(clk.get("field_label") or "").lower()
        val = clk.get("parsed_value") or clk.get("raw_value")
        if not val:
            continue
        if any(k in lbl for k in ("available", "report_time", "report_date", "create_time", "body_record_time")):
            dt, prec = parse_clinical_dt(val)
            if dt is not None:
                return dt, prec
    return None, "UNKNOWN"


def _extract_tier1_title(src_meta: dict[str, Any]) -> str:
    """Resolve document title across both TRACKA (`source_title`) and legacy SCALE (`临床文书 · <title>`)."""
    title = str(src_meta.get("source_title") or "").strip()
    if title and title.lower() != "none":
        return title
    ctype = str(src_meta.get("clinical_source_type") or "").strip()
    if "·" in ctype:
        return ctype.split("·", 1)[1].strip()
    return ""


def _tier2_predict_source_visibility(
    src_meta: dict[str, Any],
    cp_dt: datetime,
    cp_prec: str,
) -> tuple[bool, str]:
    """Apply Tier-2 deterministic clock + stripping rules to a Tier-1 source-inventory record."""
    ctype = str(src_meta.get("clinical_source_type") or "")
    title = _extract_tier1_title(src_meta)
    avail = src_meta.get("availability") or {}
    avail_status = str(avail.get("status") or "").upper() if isinstance(avail, dict) else ""

    # 1. Clinical documents: apply exact Tier-2 title stripping + clock gating
    if "临床文书" in ctype or (title and "检验" not in ctype and "影像" not in ctype and "病理" not in ctype):
        if STRIP_ADMIN_AND_CONSENT_TITLE_RE.search(title):
            return False, "STRIPPED_ADMIN_OR_CONSENT"
        if STRIP_RETROSPECTIVE_INTENT_TITLE_RE.search(title):
            return False, "STRIPPED_RETROSPECTIVE_INTENT_OR_SURGICAL"
        if not ELIGIBLE_CLINICAL_NOTE_TITLE_RE.search(title):
            return False, "STRIPPED_OTHER_NON_NOTE"
        dt, prec = _extract_tier1_source_clock(src_meta)
        if not _is_available_at_cutoff(dt, prec, cp_dt, cp_prec):
            return False, "WITHHELD_CLOCK_AFTER_OR_UNKNOWN"
        return True, "VISIBLE_CLINICAL_NOTE"

    # 2. Imaging: strictly withhold if availability is UNKNOWN/uncertified
    if "影像" in ctype:
        if avail_status in {"UNKNOWN", "UNAVAILABLE", ""}:
            return False, "WITHHELD_IMAGING_UNKNOWN_AVAIL"
        dt, prec = _extract_tier1_source_clock(src_meta)
        if not _is_available_at_cutoff(dt, prec, cp_dt, cp_prec):
            return False, "WITHHELD_CLOCK_AFTER_OR_UNKNOWN"
        return True, "VISIBLE_IMAGING"

    # 3. Pathology: strictly gated by certified report_date <= CP_cutoff
    if "病理" in ctype:
        dt, prec = _extract_tier1_source_clock(src_meta)
        if not _is_available_at_cutoff(dt, prec, cp_dt, cp_prec):
            return False, "WITHHELD_CLOCK_AFTER_OR_UNKNOWN"
        return True, "VISIBLE_PATHOLOGY"

    # 4. Laboratory: strictly gated by certified available_time / report_time <= CP_cutoff
    if "检验" in ctype:
        dt, prec = _extract_tier1_source_clock(src_meta)
        if not _is_available_at_cutoff(dt, prec, cp_dt, cp_prec):
            return False, "WITHHELD_CLOCK_AFTER_OR_UNKNOWN"
        return True, "VISIBLE_LAB"

    return False, "WITHHELD_UNCLASSIFIED_TYPE"


def audit_tier1_vs_tier2_21_cases(
    *,
    harness_dev_root: Path | None = None,
    out_dir: Path = Path("private/v30_runs/phase15_n60_prep"),
) -> dict[str, Any]:
    """Read-only Tier-1 (21 frozen LLM Episode Harness cases) vs. Tier-2 deterministic consistency audit."""
    ready = scan_existing_episode_harness_packets(harness_dev_root=harness_dev_root)
    per_case: list[dict[str, Any]] = []

    # Aggregate document-level & source-level counters across all 21 cases x CPs
    totals: Counter[str] = Counter()
    doc_discrepancy_reasons: Counter[str] = Counter()
    all_src_discrepancy_reasons: Counter[str] = Counter()

    for uid, info in sorted(ready.items(), key=lambda kv: kv[1]["harness_alias"]):
        alias = info["harness_alias"]
        best_f = max(info["ready_frozen_files"], key=lambda p: len(json.loads(Path(p).read_text(encoding="utf-8")).get("turns") or []))
        fui_path = Path(best_f)
        fui = json.loads(fui_path.read_text(encoding="utf-8"))
        turns = fui.get("turns") or []

        # Locate matching visibility directory containing source-inventory.json and research/CPxx/evidence-state.json
        # Prefer visibility dir whose name starts with fui_path.parent.name
        vis_parent = fui_path.parent.parent
        inv_cands = sorted(vis_parent.rglob("source-inventory.json"))
        matching_inv = [p for p in inv_cands if fui_path.parent.name in str(p)]
        inv_path = matching_inv[0] if matching_inv else (inv_cands[0] if inv_cands else None)
        if inv_path is None:
            continue

        inv_sources: dict[str, dict[str, Any]] = json.loads(inv_path.read_text(encoding="utf-8")).get("sources") or {}
        research_dir = inv_path.parent

        # Collect handles actually delivered in Tier-1 frozen-user-inputs up to each CP
        case_stats: Counter[str] = Counter()
        for t in turns:
            cp_id = str(t["cp"])
            user_obj = json.loads(t["user"]) if isinstance(t["user"], str) else t["user"]
            dt_info = user_obj.get("decision_time") or {}
            cp_dt, cp_prec = parse_clinical_dt(dt_info.get("original") if isinstance(dt_info, dict) else dt_info)
            if cp_dt is None:
                continue

            es_path = research_dir / cp_id / "evidence-state.json"
            if not es_path.is_file():
                continue
            es = json.loads(es_path.read_text(encoding="utf-8"))
            case_stats["cps_audited"] += 1

            # Tier-1 ground-truth visibility sets from evidence-state.json
            t1_avail_handles: set[str] = set()
            t1_unavail_handles: set[str] = set()
            t1_unresolved_handles: set[str] = set()
            t1_proxy_handles: set[str] = set()

            for bucket_name, target_set in (
                ("available", t1_avail_handles),
                ("unavailable", t1_unavail_handles),
                ("unresolved", t1_unresolved_handles),
            ):
                for entry in es.get(bucket_name) or []:
                    h = (entry.get("source_handle") or entry.get("handle")) if isinstance(entry, dict) else str(entry)
                    if h:
                        target_set.add(str(h))
                        if isinstance(entry, dict) and "PROXY" in str(entry.get("basis") or entry.get("reason") or entry.get("status") or "").upper():
                            t1_proxy_handles.add(str(h))

            for asrt in es.get("assertions") or []:
                if isinstance(asrt, dict) and "PROXY" in str(asrt.get("operation") or asrt.get("basis") or "").upper():
                    for k in ("target_handle", "handle", "source_handle"):
                        if asrt.get(k):
                            t1_proxy_handles.add(str(asrt[k]))

            # Handles actually exposed in Tier-1 frozen-user-inputs at this CP
            t1_delivered_handles: set[str] = set()
            for entries in (t.get("source_index") or {}).values():
                for e in entries:
                    for s in e.get("sources") or []:
                        if s.get("handle"):
                            t1_delivered_handles.add(str(s["handle"]))

            # Distinguish strictly unavailable (future / excluded whole doc) vs contemporaneous mixed-doc subspan mask
            t1_strict_unavail = t1_unavail_handles - t1_avail_handles
            t1_mixed_subspan_masked = t1_unavail_handles & t1_avail_handles

            # Compare Tier-2 vs Tier-1 across ALL sources in source-inventory
            for handle, meta in inv_sources.items():
                ctype = str(meta.get("clinical_source_type") or "")
                title = _extract_tier1_title(meta)
                is_clinical_doc = ("临床文书" in ctype) or (bool(title) and "检验" not in ctype and "影像" not in ctype and "病理" not in ctype)
                is_retro_or_admin = is_clinical_doc and bool(
                    STRIP_ADMIN_AND_CONSENT_TITLE_RE.search(title) or STRIP_RETROSPECTIVE_INTENT_TITLE_RE.search(title)
                )

                t2_vis, t2_reason = _tier2_predict_source_visibility(meta, cp_dt, cp_prec)
                t1_is_strict_unavail = handle in t1_strict_unavail
                t1_is_mixed_masked = handle in t1_mixed_subspan_masked
                t1_is_avail = handle in t1_avail_handles
                t1_is_delivered = handle in t1_delivered_handles

                case_stats["total_source_cp_pairs"] += 1
                if is_clinical_doc:
                    case_stats["doc_cp_pairs"] += 1

                # Metric 1: Strict Future / Excluded Whole-Document Zero-Leakage Rate
                if t1_is_strict_unavail:
                    case_stats["t1_unavail_total"] += 1
                    if not t2_vis:
                        case_stats["t1_unavail_t2_withheld"] += 1
                    else:
                        case_stats["t1_unavail_t2_leaked"] += 1
                        all_src_discrepancy_reasons["T1_STRICT_UNAVAIL_T2_VISIBLE"] += 1
                        if is_clinical_doc:
                            doc_discrepancy_reasons["T1_STRICT_UNAVAIL_T2_VISIBLE_CLOCK_EDGE"] += 1
                elif t1_is_mixed_masked:
                    case_stats["t1_mixed_subspan_total"] += 1
                    if t2_vis:
                        case_stats["t1_mixed_subspan_t2_kept_with_scrub"] += 1
                        doc_discrepancy_reasons["CONTEMPORANEOUS_MIXED_ANCHOR_PLAN_SUBSPAN"] += 1

                # Metric 2: Retrospective-Intent & Admin/Consent Stripping Agreement
                if is_retro_or_admin:
                    case_stats["retro_admin_total"] += 1
                    if not t1_is_delivered and not t2_vis:
                        case_stats["retro_admin_both_stripped"] += 1
                    elif t1_is_delivered and not t2_vis:
                        case_stats["retro_admin_t1_masked_kept_t2_stripped"] += 1
                        doc_discrepancy_reasons["TIER1_MIXED_DOC_SUBSPAN_MASKING_VS_T2_FULL_STRIP"] += 1

                # Metric 3: Clinical Document Visibility Confusion Matrix (Tier-1 delivered vs Tier-2 visible)
                if is_clinical_doc:
                    if t1_is_delivered and t2_vis:
                        case_stats["doc_tp"] += 1
                    elif not t1_is_delivered and not t2_vis:
                        case_stats["doc_tn"] += 1
                    elif not t1_is_delivered and t2_vis:
                        case_stats["doc_fp"] += 1
                        if t1_is_avail:
                            doc_discrepancy_reasons["TIER1_SEMANTIC_PRUNING_OF_CLOCK_ELIGIBLE_NOTE"] += 1
                        else:
                            doc_discrepancy_reasons["CLOCK_BOUNDARY_OR_UNKNOWN_AVAIL_DOC"] += 1
                    else:  # t1_is_delivered and not t2_vis
                        case_stats["doc_fn"] += 1
                        if handle in t1_proxy_handles:
                            doc_discrepancy_reasons["TIER1_LLM_EARLY_RESULT_PROXY"] += 1
                        elif is_retro_or_admin:
                            doc_discrepancy_reasons["TIER1_MIXED_DOC_SUBSPAN_MASKING_VS_T2_FULL_STRIP"] += 1
                        else:
                            doc_discrepancy_reasons["TIER1_KEPT_OTHER_TITLE_OR_CLOCK_RESCUE"] += 1

                # Metric 4: Overall source availability agreement (Tier-1 available vs Tier-2 visible)
                if t1_is_avail and t2_vis:
                    case_stats["src_tp"] += 1
                elif not t1_is_avail and not t2_vis:
                    case_stats["src_tn"] += 1
                elif not t1_is_avail and t2_vis:
                    case_stats["src_fp"] += 1
                    all_src_discrepancy_reasons["T2_VISIBLE_T1_UNRESOLVED_OR_UNAVAIL"] += 1
                else:
                    case_stats["src_fn"] += 1
                    if handle in t1_proxy_handles:
                        all_src_discrepancy_reasons["TIER1_LLM_EARLY_RESULT_PROXY"] += 1
                    elif is_retro_or_admin:
                        all_src_discrepancy_reasons["TIER2_CONSERVATIVE_RETRO_ADMIN_STRIP"] += 1
                    else:
                        all_src_discrepancy_reasons["T1_AVAIL_T2_CONSERVATIVE_WITHHOLD"] += 1

        totals.update(case_stats)
        d_tot = case_stats["doc_cp_pairs"] or 1
        u_tot = case_stats["t1_unavail_total"] or 1
        ra_tot = case_stats["retro_admin_total"] or 1
        per_case.append({
            "harness_alias": alias,
            "patient_uid": uid,
            "cps_audited": case_stats["cps_audited"],
            "n_inventory_sources": len(inv_sources),
            "doc_visibility_agreement": round((case_stats["doc_tp"] + case_stats["doc_tn"]) / d_tot, 4),
            "future_zero_leakage_rate": round(case_stats["t1_unavail_t2_withheld"] / u_tot, 4),
            "retro_admin_stripping_agreement": round(case_stats["retro_admin_both_stripped"] / ra_tot, 4),
            "doc_tp": case_stats["doc_tp"],
            "doc_tn": case_stats["doc_tn"],
            "doc_fp": case_stats["doc_fp"],
            "doc_fn": case_stats["doc_fn"],
        })

    def _safe_rate(num: int, den: int) -> float:
        return round(num / den, 4) if den else 1.0

    doc_acc = _safe_rate(totals["doc_tp"] + totals["doc_tn"], totals["doc_cp_pairs"])
    doc_prec = _safe_rate(totals["doc_tp"], totals["doc_tp"] + totals["doc_fp"])
    doc_rec = _safe_rate(totals["doc_tp"], totals["doc_tp"] + totals["doc_fn"])
    doc_f1 = round(2 * doc_prec * doc_rec / (doc_prec + doc_rec), 4) if (doc_prec + doc_rec) else 0.0
    src_acc = _safe_rate(totals["src_tp"] + totals["src_tn"], totals["total_source_cp_pairs"])
    zero_leak_rate = _safe_rate(totals["t1_unavail_t2_withheld"], totals["t1_unavail_total"])
    retro_strip_rate = _safe_rate(totals["retro_admin_both_stripped"], totals["retro_admin_total"])

    report: dict[str, Any] = {
        "audit_version": "v3.0.2-tier1-vs-tier2-readonly",
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "cases_audited": len(per_case),
        "total_cps_audited": totals["cps_audited"],
        "total_source_cp_pairs": totals["total_source_cp_pairs"],
        "total_clinical_doc_cp_pairs": totals["doc_cp_pairs"],
        "aggregate_metrics": {
            "future_unavailable_zero_leakage_rate": zero_leak_rate,
            "t1_strict_unavailable_total": totals["t1_unavail_total"],
            "t1_strict_unavailable_t2_withheld": totals["t1_unavail_t2_withheld"],
            "t1_strict_unavailable_t2_leaked": totals["t1_unavail_t2_leaked"],
            "t1_mixed_anchor_subspan_masked_total": totals["t1_mixed_subspan_total"],
            "t1_mixed_anchor_subspan_t2_kept_with_plan_scrub": totals["t1_mixed_subspan_t2_kept_with_scrub"],
            "retro_admin_stripping_agreement": retro_strip_rate,
            "retro_admin_total": totals["retro_admin_total"],
            "retro_admin_both_stripped": totals["retro_admin_both_stripped"],
            "retro_admin_t1_masked_kept_t2_stripped": totals["retro_admin_t1_masked_kept_t2_stripped"],
            "clinical_doc_visibility_agreement": doc_acc,
            "clinical_doc_precision": doc_prec,
            "clinical_doc_recall": doc_rec,
            "clinical_doc_f1": doc_f1,
            "all_sources_availability_agreement": src_acc,
            "doc_confusion_matrix": {
                "tp": totals["doc_tp"],
                "tn": totals["doc_tn"],
                "fp": totals["doc_fp"],
                "fn": totals["doc_fn"],
            },
        },
        "clinical_doc_residual_discrepancies": dict(doc_discrepancy_reasons.most_common()),
        "all_source_residual_discrepancies": dict(all_src_discrepancy_reasons.most_common()),
        "per_case": per_case,
    }

    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    json_path = out_dir / "tier1_vs_tier2_audit.json"
    md_path = out_dir / "tier1_vs_tier2_audit.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    am = report["aggregate_metrics"]
    lines = [
        "# Tier-1（21 例冻结 LLM Episode Harness）vs. Tier-2（0-LLM 确定性时钟截断打包器）只读一致性审计报告",
        "",
        f"- **审计时间 (UTC)**：`{report['generated_at_utc']}` | **LLM 调用数**：**`0` 次**",
        f"- **审计规模**：**{report['cases_audited']} 例**现存冻结 LLM Episode Harness 患者 / **{report['total_cps_audited']} 个**精确对齐 CP / **{report['total_source_cp_pairs']:,} 条**（来源 × CP）对（其中临床文书 **{report['total_clinical_doc_cp_pairs']:,} 对**）。",
        "- **方法学定位**：本审计建立「Tier-1 高保真 LLM 金标准校验 Tier-2 规模化 0-LLM 打包器」的方法学闭环，如实量化可见一致率、剥离一致率与残余差异来源。",
        "",
        "## 1. 核心一致性汇总指标",
        "",
        "| 审计维度 | 指标值 | 分子 / 分母 | 方法学解读 |",
        "|---|---:|---:|---|",
        f"| **严格未来/不可用来源零泄漏防线** (`t1_strict_unavail_t2_withheld`) | **{100.0 * am['future_unavailable_zero_leakage_rate']:.2f}%** | {am['t1_strict_unavailable_t2_withheld']:,} / {am['t1_strict_unavailable_total']:,} | Tier-1 判为纯 `UNAVAILABLE`（非同期混合文书）的未来/晚报/排除来源中，Tier-2 同样严格扣留的比例（泄漏={am['t1_strict_unavailable_t2_leaked']}）；另有 {am['t1_mixed_anchor_subspan_masked_total']} 条同期锚点混合文书由 Tier-1 子句遮蔽、Tier-2 启用正则计划段剥离 |",
        f"| **回顾性意图文书与行政同意书剥离一致率** | **{100.0 * am['retro_admin_stripping_agreement']:.2f}%** | {am['retro_admin_both_stripped']:,} / {am['retro_admin_total']:,} | 术前小结/讨论、手术记录、同意书、护理单等两层共同剥离比例（另 {am['retro_admin_t1_masked_kept_t2_stripped']} 例为 Tier-1 子句遮蔽保留、Tier-2 整份保守剥离） |",
        f"| **临床文书级可见一致率** (`(TP+TN)/Total`) | **{100.0 * am['clinical_doc_visibility_agreement']:.2f}%** | {am['doc_confusion_matrix']['tp'] + am['doc_confusion_matrix']['tn']:,} / {report['total_clinical_doc_cp_pairs']:,} | TP={am['doc_confusion_matrix']['tp']}, TN={am['doc_confusion_matrix']['tn']}, FP={am['doc_confusion_matrix']['fp']}, FN={am['doc_confusion_matrix']['fn']}（Recall={100.0 * am['clinical_doc_recall']:.1f}%） |",
        f"| **全模态来源（文书+检验+影像+病理）可用性一致率** | **{100.0 * am['all_sources_availability_agreement']:.2f}%** | {totals['src_tp'] + totals['src_tn']:,} / {report['total_source_cp_pairs']:,} | 含全部 `available_time` 门控的检验/病理与未知时间扣留的影像 |",
        "",
        "## 2. 临床文书残余差异归因分解",
        "",
        "| 差异类别 | 出现次数（文书×CP） | 机制说明 |",
        "|---|---:|---|",
    ]
    desc_map = {
        "TIER1_SEMANTIC_PRUNING_OF_CLOCK_ELIGIBLE_NOTE": "时序上已合法可见（Tier-1 `available`），Tier-1 LLM 按语义精简裁去低信息量日常病程，Tier-2 确定性规则予以保留（**不构成未来信息泄漏**）。",
        "TIER1_MIXED_DOC_SUBSPAN_MASKING_VS_T2_FULL_STRIP": "同期混合文书（如术前小结）中，Tier-1 LLM 做子句级遮蔽后保留前置事实，Tier-2 保守整份剥离（更严防泄漏，略损召回）。",
        "TIER1_LLM_EARLY_RESULT_PROXY": "Tier-1 LLM 通过同期病程转述激活 `AGENT_ADJUDICATED_EARLY_RESULT_PROXY` 恢复晚报检查，Tier-2 0-LLM 规则保守扣留。",
        "CLOCK_BOUNDARY_OR_UNKNOWN_AVAIL_DOC": "Tier-1 标记时钟未解决（`unresolved`）而 Tier-2 按文档 `create_time` 判定可见的边界案例。",
        "T1_UNAVAIL_T2_VISIBLE_CLOCK_EDGE": "日级/分钟级时钟精度边界差异。",
        "TIER1_KEPT_OTHER_TITLE_OR_CLOCK_RESCUE": "非标准标题文书由 Tier-1 语义纳入而 Tier-2 未命中白名单标题。",
    }
    for k, cnt in report["clinical_doc_residual_discrepancies"].items():
        lines.append(f"| `{k}` | {cnt:,} | {desc_map.get(k, '其他边界差异')} |")

    lines.extend([
        "",
        "## 3. 逐例一致性明细（21 例冻结 LLM Episode Harness 病历）",
        "",
        "| Harness 别名 | Patient UID | 审计 CP 数 | 来源总数 | 未来零泄漏率 | 意图文书剥离一致率 | 临床文书可见一致率 | Doc (TP/TN/FP/FN) |",
        "|---|---|---:|---:|---:|---:|---:|---|",
    ])
    for r in per_case:
        lines.append(
            f"| `{r['harness_alias']}` | `{r['patient_uid'][:8]}` | {r['cps_audited']} | {r['n_inventory_sources']} | "
            f"{100.0 * r['future_zero_leakage_rate']:.2f}% | {100.0 * r['retro_admin_stripping_agreement']:.2f}% | "
            f"{100.0 * r['doc_visibility_agreement']:.2f}% | {r['doc_tp']}/{r['doc_tn']}/{r['doc_fp']}/{r['doc_fn']} |"
        )
    lines.append("")

    md_path.write_text("\n".join(lines), encoding="utf-8")
    report["output_paths"] = {"audit_json": str(json_path), "audit_md": str(md_path)}
    return report


if __name__ == "__main__":
    pkt_summ = build_packets_for_phase15_selection()
    aud = audit_tier1_vs_tier2_21_cases()
    print(json.dumps({
        "packets_summary": {k: v for k, v in pkt_summ.items() if k != "patients"},
        "tier1_vs_tier2_aggregate": aud["aggregate_metrics"],
        "doc_discrepancies": aud["clinical_doc_residual_discrepancies"],
        "audit_paths": aud["output_paths"],
    }, ensure_ascii=False, indent=2))
