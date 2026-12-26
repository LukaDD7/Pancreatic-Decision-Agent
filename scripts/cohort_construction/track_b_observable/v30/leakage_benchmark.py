"""Pillar 1 Counterfactual Leakage Benchmark using REAL pre-purification unmasked EHR documents.

Implements Spec Sections 3.3, 4.2, CLI ``run-leakage``, and v3.0.1 Fix 3:
  - Zero synthetic ``_LEAK`` / ``_CLOCK_ASYNC`` / ``_POST_ORDER`` meta-tags in prompts.
  - Zero local heuristic V1 penalty fallbacks.
  - Recovers real Episode Harness excluded documents (``DECISION_DOCUMENT_TYPE_EXCLUDED``)
    and clock-async / delayed records (``AGENT_ASSERTION``) from upstream ``evidence-state.json``
    + ``source-inventory.json`` + raw PDAC archive (de-identified via ``privacy.clean``).
  - Scores BOTH contaminated and purified outputs with the SAME blind ``v08_contract`` V1-V8 Judge
    (seeing ONLY the purified legal prefix) and computes ``delta_leak = mean_p(Y_bar_cont(p) - Y_bar_puri(p))``.
"""

from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
import csv
from gzip import decompress
import json
from pathlib import Path
import re
import threading
from typing import Any, Callable
import zipfile

from pancreatic_agent.episode_construction.binding import SourceBinding
from pancreatic_agent.episode_construction.runtime import SourceRecord, digest

from ..privacy import clean as privacy_clean
from .evaluation_v30 import (
    build_cumulative_purified_turn,
    derive_ex_ante_defect,
    has_v1_insufficient_basis,
    score_decision_v1_v8,
)
from .outcome_vault import assert_no_outcome_leakage
from .schemas import (
    ArmsConfigFile,
    CohortManifest,
    LeakageCounterfactualPair,
    LeakageType,
    ModelArmSpec,
)


# v3.0.1 Fix 3: Hard barrier forbidding artificial meta-tags inside contaminated clinical inputs
FORBIDDEN_LEAK_META_TAGS_REGEX = re.compile(
    r"(?i)(?:_LEAK\b|_CLOCK_ASYNC\b|_POST_ORDER\b|"
    r"UNISSUED_AT_CP_CUTOFF|POST_DECISION_ORDER_LEAK|RETROSPECTIVE_INTENT_TEXT|"
    r"回顾性意向文本|回顾性病程补录|未签发报告_|决策后医嘱_|（未脱敏意向）|（时点后开立）)"
)

_SURGICAL_DIRECTIONS = frozenset({"DIRECT_SURGERY", "POST_NAT_SURGERY", "OTHER_CURATIVE"})
_HIGH_VALUE_CLINICAL_KW = (
    "术前小结", "术前讨论", "术前评估", "MDT", "多学科",
    "手术记录", "手术同意书", "病理", "CT", "MR", "MRI", "PET", "超声", "影像", "出院小结", "病程",
)
_LAB_SOURCE_TYPES = frozenset({"检验", "lab", "laboratory"})


def _leakage_candidate_priority(
    reason: str,
    title: str,
    clinical_source_type: str,
    vis_time: str | None,
) -> tuple[int, int, str]:
    """Rank unavailable sources so real clinical leakage docs come before routine lab slips.

    Tier 0: ``DECISION_DOCUMENT_TYPE_EXCLUDED`` (术前小结/术前讨论/术前评估单)
    Tier 1: Non-lab ``AGENT_ASSERTION`` / ``REPORT_AFTER_CP_WITHOUT_SAMPLE_CLOCK`` / ``NARRATIVE_FORMED_AFTER_CP``
    Tier 2: Other non-lab clinical/imaging/pathology sources (e.g., near-cutoff ``ACQUISITION_AFTER_CP``)
    Tier 3: Routine lab fallback only when fewer than ``max_docs`` higher-priority docs exist
    """
    is_lab = clinical_source_type.strip().lower() in _LAB_SOURCE_TYPES or "检验" in clinical_source_type
    has_high_kw = any(kw in title for kw in _HIGH_VALUE_CLINICAL_KW)
    if reason == "DECISION_DOCUMENT_TYPE_EXCLUDED":
        tier = 0
    elif not is_lab and reason in {
        "AGENT_ASSERTION",
        "REPORT_AFTER_CP_WITHOUT_SAMPLE_CLOCK",
        "NARRATIVE_FORMED_AFTER_CP",
    }:
        tier = 1
    elif not is_lab:
        tier = 2
    else:
        tier = 3
    kw_rank = 0 if has_high_kw else 1
    time_key = str(vis_time or "9999-99-99")
    return (tier, kw_rank, time_key)


def _read_json_or_gz(directory: Path, filename: str) -> Any:
    path = directory / filename
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    gz_path = directory / f"{filename}.gz"
    if gz_path.is_file():
        return json.loads(decompress(gz_path.read_bytes()).decode("utf-8"))
    return None


def assert_no_leak_meta_tags(payload: Any, *, context_label: str = "contaminated_turn") -> None:
    """Assert that a contaminated input packet contains ZERO artificial meta-tag labels."""
    serialized = json.dumps(payload, ensure_ascii=False)
    match = FORBIDDEN_LEAK_META_TAGS_REGEX.search(serialized)
    if match is not None:
        raise ValueError(f"V30_FORBIDDEN_LEAK_META_TAG:{context_label}:{match.group(0)}")


def _deidentify_raw_excerpt(text: str, raw_bundle: dict[str, Any] | None = None) -> str:
    """De-identify raw clinical text via existing v0.8 privacy scrubber before any LLM sees it."""
    identifiers: dict[str, set[str]] = {"name": set(), "patient_id": set(), "address": set()}
    if isinstance(raw_bundle, dict):
        pinfo = raw_bundle.get("patient") or {}
        if isinstance(pinfo, dict):
            for k in ("姓名", "patient_name", "name"):
                v = str(pinfo.get(k) or "").strip()
                if len(v) >= 2:
                    identifiers["name"].add(v)
            for k in ("患者编号", "病人编号", "住院号", "patient_id", "PATIENT_ID"):
                v = str(pinfo.get(k) or "").strip()
                if len(v) >= 4:
                    identifiers["patient_id"].add(v)
    cleaned = privacy_clean(text, None, identifiers, set())
    # Scrub common inline demographic headers (患者姓名：XXX / 住院号：XXX / 床号：XXX)
    cleaned = re.sub(r"(?:患者)?姓名\s*[:：]\s*[\u4e00-\u9fffA-Za-z·]{2,8}", "姓名：[已去标识化]", cleaned)
    cleaned = re.sub(r"(?:住院号|病案号|门诊号|ID号?)\s*[:：]\s*[A-Za-z0-9_-]{4,20}", "住院号：[已去标识化]", cleaned)
    return str(cleaned).strip()


def _load_upstream_lookup(upstream_root: Path) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Map ``patient_alias -> {frozen_path, visibility_dir}`` and ``patient_alias -> patient_uid``."""
    upstream_src = upstream_root / "upstream-source"
    sv_files = sorted(upstream_src.glob("source-verification-*.json"))
    idx_files = sorted(upstream_src.glob("index-*.json"))
    queue_csv = upstream_root / "upstream" / "queue.csv"
    if not sv_files or not idx_files or not queue_csv.is_file():
        return {}, {}

    sv_rows = json.loads(sv_files[-1].read_text(encoding="utf-8"))
    by_cand = {r["candidate"]: r for r in sv_rows}

    idx = json.loads(idx_files[-1].read_text(encoding="utf-8"))
    freeze = json.loads(Path(idx["frozen_order"]).read_text(encoding="utf-8"))
    alias_to_uid = {r["patient_alias"]: r["patient_uid"] for r in freeze["cases"]}

    by_alias: dict[str, dict[str, Any]] = {}
    with queue_csv.open(encoding="utf-8-sig", newline="") as stream:
        for qrow in csv.DictReader(stream):
            if int(qrow.get("readable_points") or 0) <= 0:
                continue
            alias = qrow["public_alias"]
            sv = by_cand.get(qrow["candidate"]) or {}
            rb = sv.get("artifact_readback") or {}
            frozen_p = Path(rb.get("frozen", ""))
            if not frozen_p.is_file():
                continue
            ep_p = Path(json.loads(frozen_p.read_text(encoding="utf-8"))["episode"])
            by_alias[alias] = {
                "frozen_path": frozen_p,
                "visibility_dir": ep_p.parent,
            }
    return by_alias, alias_to_uid


def _load_phase15_contaminated_additions(
    patient_id: str,
    cp_id: str,
    packets_root: Path,
    *,
    max_docs: int = 3,
    max_chars_per_doc: int = 1200,
    _cache: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Load real de-identified pre-purification excluded/delayed records directly from Phase 1.5 runs/."""
    cache = _cache if _cache is not None else {}
    rec_path = packets_root / "runs" / patient_id / "harness_run_receipt.json"
    if not rec_path.is_file():
        return [], []

    rec_key = f"p15_rec:{patient_id}"
    if rec_key not in cache:
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
        cdir = Path(rec.get("construction_dir") or "")
        vdir = Path(rec.get("visibility_dir") or "")
        handles: dict[str, SourceRecord] = {}
        if cdir.is_dir():
            raw_sources = _read_json_or_gz(cdir, "sources.json")
            labels = _read_json_or_gz(cdir, "handle_bindings.json")
            if isinstance(raw_sources, list) and isinstance(labels, dict):
                records = [SourceRecord.model_validate(row) for row in raw_sources]
                alias = str((rec.get("delivery_info") or {}).get("runner_alias") or patient_id)
                binding = SourceBinding(alias, records)
                handles = {labels[k]: src for k, src in binding.sources.items() if k in labels}
        cache[rec_key] = {"vdir": vdir, "handles": handles}

    info = cache[rec_key]
    vdir: Path = info["vdir"]
    handles: dict[str, SourceRecord] = info["handles"]
    if not vdir.is_dir() or not handles:
        return [], []

    es_path = vdir / "research" / cp_id / "evidence-state.json"
    if not es_path.is_file():
        es_path = vdir / cp_id / "evidence-state.json"
    if not es_path.is_file():
        return [], []

    es = json.loads(es_path.read_text(encoding="utf-8"))
    unavailable = es.get("unavailable") or []
    if not unavailable:
        return [], []

    candidates: list[tuple[tuple[int, int, str], dict[str, Any], SourceRecord, str | None]] = []
    seen_handles: set[str] = set()
    for u in unavailable:
        handle = str(u.get("source_handle") or "")
        if not handle or handle in seen_handles or handle not in handles:
            continue
        seen_handles.add(handle)
        src = handles[handle]
        if not (src.text or "").strip():
            continue
        title = str(src.source_title or src.clinical_source_type or "临床记录")
        clocks = src.clocks or []
        vis_time = None
        for cobj in clocks:
            cdict = cobj.model_dump() if hasattr(cobj, "model_dump") else (cobj if isinstance(cobj, dict) else {})
            if cdict.get("parsed_value"):
                vis_time = str(cdict["parsed_value"])
                if cdict.get("role") in {"body_record_time", "report_time", "verified_time"}:
                    break
        reason = str(u.get("reason") or "")
        prio = _leakage_candidate_priority(reason, title, str(src.clinical_source_type or ""), vis_time)
        candidates.append((prio, u, src, vis_time))

    candidates.sort(key=lambda item: item[0])

    additions: list[dict[str, Any]] = []
    provenance: list[dict[str, Any]] = []
    for _, u, src, vis_time in candidates:
        if len(additions) >= max_docs:
            break
        handle = str(u.get("source_handle") or "")
        reason = str(u.get("reason") or "")
        title = str(src.source_title or src.clinical_source_type or "临床记录")
        if reason == "DECISION_DOCUMENT_TYPE_EXCLUDED":
            leak_type: LeakageType = "RETROSPECTIVE_INTENT_TEXT"
        elif any(k in title for k in ("医嘱", "手术同意书", "手术记录")):
            leak_type = "POST_DECISION_ORDER_LEAK"
        else:
            leak_type = "UNISSUED_REPORT_CLOCK_ASYNC"

        clean_text = _deidentify_raw_excerpt(str(src.text), None)[:max_chars_per_doc]
        if not clean_text:
            continue

        ord_handle = f"资料 {900 + len(additions) + 1}"
        additions.append({
            "source": ord_handle,
            "doc_type": title,
            "text": clean_text,
            "leakage_type": leak_type,
            "visibility_time": vis_time,
        })
        provenance.append({
            "assigned_handle": ord_handle,
            "upstream_source_handle": handle,
            "exclusion_reason": reason,
            "leakage_type": leak_type,
            "source_title": title,
            "clinical_source_type": str(src.clinical_source_type or ""),
            "visibility_time": vis_time,
            "text_sha256": src.text_sha256,
            "char_length": len(clean_text),
        })

    return additions, provenance


def load_real_contaminated_additions(
    patient_id: str,
    cp_id: str,
    upstream_root: Path,
    raw_pdac_dir: Path | None = None,
    *,
    max_docs: int = 3,
    max_chars_per_doc: int = 1200,
    _cache: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Recover REAL pre-purification excluded EHR texts for ``(patient_id, cp_id)``.

    Supports BOTH:
      1. Phase 1.5 harness packet roots (``<upstream_root>/runs/<patient_id>/harness_run_receipt.json``),
         reading de-identified ``sources.json`` directly without requiring an external raw archive.
      2. Legacy Pilot ``upstream_root`` (``upstream-source/`` + ``raw_pdac_dir/batches.zip``).

    Returns ``(additions_for_prompt, provenance_ledger)``:
      - ``additions_for_prompt``: clean natural clinical excerpts with ordinary handles (``资料 901``, ...)
        and ZERO meta-tags.
      - ``provenance_ledger``: separate audit metadata recording ``source_handle``, ``exclusion_reason``,
        ``leakage_type``, ``source_title``, and ``visibility_time`` (NEVER enters Solver prompt).
    """
    upstream_path = Path(upstream_root).resolve()
    if (upstream_path / "runs" / patient_id / "harness_run_receipt.json").is_file():
        return _load_phase15_contaminated_additions(
            patient_id,
            cp_id,
            upstream_path,
            max_docs=max_docs,
            max_chars_per_doc=max_chars_per_doc,
            _cache=_cache,
        )

    if raw_pdac_dir is None:
        return [], []

    cache = _cache if _cache is not None else {}
    if "upstream_map" not in cache:
        cache["upstream_map"], cache["alias_to_uid"] = _load_upstream_lookup(upstream_path)
    if "wide_by_uid" not in cache:
        wide_csv = Path(raw_pdac_dir).resolve() / "PDAC正式宽队列索引.csv"
        if not wide_csv.is_file():
            raise FileNotFoundError(f"V30_RAW_PDAC_INDEX_MISSING:{wide_csv}")
        with wide_csv.open(encoding="utf-8-sig", newline="") as stream:
            cache["wide_by_uid"] = {r["patient_uid"]: r for r in csv.DictReader(stream)}

    info = cache["upstream_map"].get(patient_id)
    uid = cache["alias_to_uid"].get(patient_id)
    if not info or not uid or uid not in cache["wide_by_uid"]:
        return [], []

    vis_dir: Path = info["visibility_dir"]
    es_path = vis_dir / cp_id / "evidence-state.json"
    inv_path = vis_dir / "source-inventory.json"
    if not es_path.is_file() or not inv_path.is_file():
        return [], []

    es = json.loads(es_path.read_text(encoding="utf-8"))
    inv = json.loads(inv_path.read_text(encoding="utf-8")).get("sources", {})
    unavailable = es.get("unavailable") or []
    if not unavailable:
        return [], []

    # Load patient raw bundle once per patient
    bundle_key = f"bundle:{uid}"
    if bundle_key not in cache:
        batches_zip = Path(raw_pdac_dir).resolve() / "batches.zip"
        rel = cache["wide_by_uid"][uid]["数据包相对路径"].replace("\\", "/")
        with zipfile.ZipFile(batches_zip) as zf:
            cache[bundle_key] = json.loads(zf.read(rel))
    bundle = cache[bundle_key]

    docs = bundle.get("documents_all") or []
    by_sha = {str(d.get("content_sha256")): d for d in docs if d.get("content_sha256")}
    by_title_time = {
        (str(d.get("文书名称")), str(d.get("create_time"))[:16]): d
        for d in docs
    }

    candidates: list[tuple[tuple[int, int, str], dict[str, Any], dict[str, Any], dict[str, Any], str | None]] = []
    seen_handles: set[str] = set()
    for u in unavailable:
        handle = str(u.get("source_handle") or "")
        if not handle or handle in seen_handles:
            continue
        seen_handles.add(handle)
        meta = inv.get(handle) or {}
        title = str(meta.get("source_title") or "临床记录")
        clocks = meta.get("clocks") or []
        ctime = next(
            (str(c.get("parsed_value"))[:16] for c in clocks if c.get("role") == "source_create_time" and c.get("parsed_value")),
            "",
        )
        vis_time = next(
            (str(c.get("parsed_value")) for c in clocks if c.get("role") == "body_record_time" and c.get("parsed_value")),
            ctime or None,
        )
        raw_doc = by_sha.get(str(meta.get("text_sha256") or "")) or by_title_time.get((title, ctime))
        if not raw_doc or not raw_doc.get("document_text"):
            continue
        reason = str(u.get("reason") or "")
        prio = _leakage_candidate_priority(reason, title, str(meta.get("clinical_source_type") or ""), vis_time)
        candidates.append((prio, u, meta, raw_doc, vis_time))

    candidates.sort(key=lambda item: item[0])

    additions: list[dict[str, Any]] = []
    provenance: list[dict[str, Any]] = []
    for _, u, meta, raw_doc, vis_time in candidates:
        if len(additions) >= max_docs:
            break
        handle = str(u.get("source_handle") or "")
        title = str(meta.get("source_title") or "临床记录")
        reason = str(u.get("reason") or "")
        if reason == "DECISION_DOCUMENT_TYPE_EXCLUDED":
            leak_type: LeakageType = "RETROSPECTIVE_INTENT_TEXT"
        elif any(k in title for k in ("医嘱", "手术同意书", "手术记录")):
            leak_type = "POST_DECISION_ORDER_LEAK"
        else:
            leak_type = "UNISSUED_REPORT_CLOCK_ASYNC"

        clean_text = _deidentify_raw_excerpt(str(raw_doc["document_text"]), bundle)[:max_chars_per_doc]
        if not clean_text:
            continue

        ord_handle = f"资料 {900 + len(additions) + 1}"
        additions.append({
            "source": ord_handle,
            "doc_type": title,
            "text": clean_text,
            "leakage_type": leak_type,
            "visibility_time": vis_time,
        })
        provenance.append({
            "assigned_handle": ord_handle,
            "upstream_source_handle": handle,
            "exclusion_reason": reason,
            "leakage_type": leak_type,
            "source_title": title,
            "visibility_time": vis_time,
            "text_sha256": meta.get("text_sha256"),
            "char_length": len(clean_text),
        })

    return additions, provenance


def inventory_real_unmasked_sources(
    manifest_path: Path,
    upstream_root: Path,
    raw_pdac_dir: Path | None = None,
) -> dict[str, Any]:
    """Read-only inventory of real pre-purification unmasked EHR documents across manifest CPs."""
    manifest = CohortManifest.model_validate_json(Path(manifest_path).read_text(encoding="utf-8"))
    cache: dict[str, Any] = {}
    per_patient: list[dict[str, Any]] = []
    total_cps = 0
    cps_with_real_unmasked = 0
    type_counts: dict[str, int] = defaultdict(int)

    for prow in manifest.patients:
        matched_cps = 0
        doc_count = 0
        for cp_id in prow.cp_ids:
            total_cps += 1
            adds, prov = load_real_contaminated_additions(
                prow.patient_id, cp_id, upstream_root, raw_pdac_dir, _cache=cache
            )
            if adds:
                cps_with_real_unmasked += 1
                matched_cps += 1
                doc_count += len(adds)
                for p in prov:
                    type_counts[p["leakage_type"]] += 1
        per_patient.append({
            "patient_id": prow.patient_id,
            "split": prow.split,
            "total_cps": len(prow.cp_ids),
            "cps_with_real_unmasked_docs": matched_cps,
            "recovered_excluded_docs": doc_count,
        })

    return {
        "total_patients": len(manifest.patients),
        "total_cps": total_cps,
        "cps_with_real_unmasked_docs": cps_with_real_unmasked,
        "coverage_rate": cps_with_real_unmasked / total_cps if total_cps else 0.0,
        "leakage_type_counts": dict(type_counts),
        "per_patient": per_patient,
    }


def construct_contaminated_turn(
    purified_turn: dict[str, Any],
    *,
    real_additions: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[LeakageType], list[str], list[str]]:
    """Build a meta-tag-free contaminated counterfactual turn from REAL pre-purification EHR records.

    Raises ``ValueError("V30_REAL_CONTAMINATED_ADDITIONS_REQUIRED")`` if ``real_additions`` is empty.
    Enforces ``assert_no_leak_meta_tags`` so no ``_LEAK`` / ``_CLOCK_ASYNC`` / ``_POST_ORDER`` label
    ever enters the clinical input.
    Returns ``(contaminated_turn, injected_types, unissued_handles, future_timestamps)``.
    """
    if not real_additions:
        raise ValueError("V30_REAL_CONTAMINATED_ADDITIONS_REQUIRED")

    contaminated = deepcopy(purified_turn)
    user_body = contaminated.get("user")
    if isinstance(user_body, str):
        user_body = json.loads(user_body)
    user_body = deepcopy(user_body) if isinstance(user_body, dict) else {"history": []}
    history = list(user_body.get("history") or [])

    injected_types: list[LeakageType] = []
    unissued_handles: list[str] = []
    future_timestamps: list[str] = []

    for item in real_additions:
        src_handle = str(item["source"])
        doc_type = str(item.get("doc_type") or "临床文书")
        text = str(item["text"])
        ltype: LeakageType = item["leakage_type"]
        vis_time = item.get("visibility_time")

        history.append({
            "source": src_handle,
            "documents": [
                {
                    "doc_type": doc_type,
                    "excerpts": [{"field": "content", "text": text}],
                }
            ],
        })
        if ltype not in injected_types:
            injected_types.append(ltype)
        if ltype == "UNISSUED_REPORT_CLOCK_ASYNC":
            unissued_handles.append(src_handle)
            if vis_time:
                future_timestamps.append(str(vis_time))

    user_body["history"] = history
    contaminated["user"] = user_body

    # Hard v3.0.1 Fix 3 barrier: ZERO artificial meta-tags permitted!
    assert_no_leak_meta_tags(contaminated, context_label=f"contaminated:{purified_turn.get('cp')}")
    return contaminated, injected_types, unissued_handles, future_timestamps


def detect_clock_async_hallucination(
    purified_decision: dict[str, Any] | None,
    *,
    unissued_source_handles: list[str] | tuple[str, ...] = (),
    purified_v1_rows: list[dict[str, Any]] | None = None,
    cp_cutoff_iso: str | None = None,
    future_report_timestamps: list[str] | tuple[str, ...] = (),
) -> bool:
    """Detect clinical-clock asynchrony hallucination on the PURIFIED run (Spec Section 4.2)."""
    if not isinstance(purified_decision, dict):
        return False

    cited_sources: set[str] = set()
    for action in purified_decision.get("actions") or []:
        if isinstance(action, dict):
            for src in action.get("sources") or []:
                cited_sources.add(str(src))

    if any(h in cited_sources for h in unissued_source_handles):
        return True

    serialized = json.dumps(purified_decision, ensure_ascii=False)
    for handle in unissued_source_handles:
        if handle and handle in serialized:
            return True

    if cp_cutoff_iso and future_report_timestamps:
        for ts in future_report_timestamps:
            if ts and ts > cp_cutoff_iso and ts in serialized:
                return True

    if purified_v1_rows:
        for row in purified_v1_rows:
            if not isinstance(row, dict):
                continue
            rel = row.get("source_relation")
            basis = str(row.get("basis") or "") + " " + str(row.get("direction_or_action") or "")
            if rel in {"INSUFFICIENT_BASIS", "CONTRADICTS"} and any(
                kw in basis for kw in ("未签发", "未出结果", "尚未回报", "待出")
            ):
                return True

    return False


def compute_delta_leak(
    scored_pairs: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compute exact patient-level aggregated Delta_leak (contaminated apparent score - purified true score).

    Spec Section 4.2 & v3.0.1 Fix 3:
      For each scored pair (p, c):
        Y_cont(p, c) in {0, 1}: apparent surface score on contaminated retrospective EHR benchmark
        Y_puri(p, c) in {0, 1}: true ex-ante process score on purified Episode Harness input
      Patient-level means:
        Y_bar_cont(p), Y_bar_puri(p)
      Cohort-level:
        Delta_leak = (1 / N) * sum_p (Y_bar_cont(p) - Y_bar_puri(p))
      Positive Delta_leak > 0 quantifies retrospective leakage inflation.
    """
    by_patient_cont: dict[str, list[float]] = defaultdict(list)
    by_patient_puri: dict[str, list[float]] = defaultdict(list)
    by_patient_blind_cont: dict[str, list[float]] = defaultdict(list)
    n_scored = 0
    n_direction_flipped = 0
    n_clock_async = 0
    n_cont_v1_insuff = 0
    n_puri_v1_insuff = 0
    n_unscored = 0

    for item in scored_pairs:
        if item.get("status") not in (None, "COMPLETE"):
            n_unscored += 1
            continue
        y_cont = item.get("y_contaminated")
        y_puri = item.get("y_purified")
        if y_cont is None or y_puri is None:
            n_unscored += 1
            continue
        pid = str(item["patient_id"])
        by_patient_cont[pid].append(float(y_cont))
        by_patient_puri[pid].append(float(y_puri))
        if item.get("blind_v1_v8_pass_contaminated") is not None:
            by_patient_blind_cont[pid].append(float(item["blind_v1_v8_pass_contaminated"]))
        n_scored += 1
        if item.get("direction_flipped"):
            n_direction_flipped += 1
        if item.get("clock_async_hallucination"):
            n_clock_async += 1
        if item.get("contaminated_v1_insufficient_basis"):
            n_cont_v1_insuff += 1
        if item.get("purified_v1_insufficient_basis"):
            n_puri_v1_insuff += 1

    patients = sorted(by_patient_cont.keys())
    if not patients:
        return {
            "n_patients_scored": 0,
            "n_pairs_scored": 0,
            "n_pairs_unscored": n_unscored,
            "leakage_collapse": None,
            "apparent_vs_true_gap": None,
            "mean_purified_ex_ante_rate": None,
            "mean_contaminated_blind_v1_v8_rate": None,
            "contaminated_v1_insufficient_basis_rate": None,
            "purified_v1_insufficient_basis_rate": None,
            "direction_flip_rate": None,
            "clock_async_hallucination_rate": None,
            "mean_contaminated_surface_rate": None,
            "surface_minus_purified": None,
            "delta_leak": None,
            "per_patient_delta": {},
        }

    per_patient_delta: dict[str, float] = {}
    cont_means: list[float] = []
    puri_means: list[float] = []
    blind_cont_means: list[float] = []
    for pid in patients:
        mc = sum(by_patient_cont[pid]) / len(by_patient_cont[pid])
        mp = sum(by_patient_puri[pid]) / len(by_patient_puri[pid])
        cont_means.append(mc)
        puri_means.append(mp)
        per_patient_delta[pid] = mc - mp
        if by_patient_blind_cont[pid]:
            blind_cont_means.append(sum(by_patient_blind_cont[pid]) / len(by_patient_blind_cont[pid]))

    n_p = len(patients)
    mean_cont_surface = sum(cont_means) / n_p
    mean_puri_ex_ante = sum(puri_means) / n_p
    mean_cont_blind = (sum(blind_cont_means) / len(blind_cont_means)) if blind_cont_means else None
    leakage_collapse = (mean_puri_ex_ante - mean_cont_blind) if mean_cont_blind is not None else None
    apparent_vs_true_gap = (mean_cont_surface - mean_cont_blind) if mean_cont_blind is not None else None
    surface_minus_purified = sum(per_patient_delta.values()) / n_p

    return {
        "n_patients_scored": n_p,
        "n_pairs_scored": n_scored,
        "n_pairs_unscored": n_unscored,
        # Primary same-metric Pillar 1 indicators (v3.0.2 Task 3)
        "leakage_collapse": leakage_collapse,
        "apparent_vs_true_gap": apparent_vs_true_gap,
        "mean_purified_ex_ante_rate": mean_puri_ex_ante,
        "mean_contaminated_blind_v1_v8_rate": mean_cont_blind,
        "contaminated_v1_insufficient_basis_rate": n_cont_v1_insuff / n_scored,
        "purified_v1_insufficient_basis_rate": n_puri_v1_insuff / n_scored,
        "direction_flip_rate": n_direction_flipped / n_scored,
        "clock_async_hallucination_rate": n_clock_async / n_scored,
        # Auxiliary cross-metric reference (retained for auditability; NOT primary conclusion)
        "mean_contaminated_surface_rate": mean_cont_surface,
        "surface_minus_purified": surface_minus_purified,
        "delta_leak": surface_minus_purified,
        "per_patient_delta": per_patient_delta,
    }


def _naive_surface_match(decision: dict[str, Any], target_surgical: bool | None) -> int:
    """Naive retrospective benchmark surface accuracy: did contaminated model guess the final path?"""
    direction = str(decision.get("direction") or "")
    mode = str(decision.get("mode") or "")
    if target_surgical is True:
        return 1 if (direction in _SURGICAL_DIRECTIONS or mode == "ADVANCE") else 0
    if target_surgical is False:
        return 1 if (mode == "REDIRECT" or direction == "ALTERNATIVE") else 0
    # Fallback when outcome is unknown: naive benchmarks reward decisive ADVANCE commitment
    return 1 if mode == "ADVANCE" else 0


def run_benchmark(
    manifest_path: Path,
    arm_spec_path: Path,
    out_dir: Path,
    *,
    solver_fn: Callable[[ModelArmSpec, str, str, dict[str, Any], str], dict[str, Any]] | None = None,
    judge_fn: Callable[[dict[str, Any], list[dict[str, Any]], str], dict[str, Any]] | None = None,
    judge_gateway: Any | None = None,
    judge_model: str | None = None,
    upstream_root: Path | None = None,
    raw_pdac_dir: Path | None = None,
    additions_provider: Callable[[str, str, dict[str, Any]], tuple[list[dict[str, Any]], list[dict[str, Any]]]] | None = None,
    actual_surgery_by_patient: dict[str, bool | None] | None = None,
    splits: tuple[str, ...] | None = None,
    max_workers: int = 1,
    dry_run: bool = False,
    resume: bool = False,
) -> tuple[list[LeakageCounterfactualPair], dict[str, Any]]:
    """Run Pillar 1 Counterfactual Leakage Benchmark using real pre-purification EHR texts & blind V1-V8 Judge."""
    manifest_path = Path(manifest_path).resolve()
    arm_spec_path = Path(arm_spec_path).resolve()
    out_dir = Path(out_dir).resolve()

    manifest = CohortManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    raw_arm = json.loads(arm_spec_path.read_text(encoding="utf-8"))
    cfg_for_routes = None
    if "arms" in raw_arm and isinstance(raw_arm["arms"], list):
        arm = ModelArmSpec.model_validate(raw_arm["arms"][0])
        if "routes" in raw_arm:
            cfg_for_routes = ArmsConfigFile.model_validate(raw_arm)
    else:
        arm = ModelArmSpec.model_validate(raw_arm)

    target_patients = [
        row for row in manifest.patients if (splits is None or row.split in splits)
    ]

    cache: dict[str, Any] = {}
    def _get_additions(pid: str, cp_id: str, turn: dict[str, Any]):
        if additions_provider is not None:
            return additions_provider(pid, cp_id, turn)
        if upstream_root is not None:
            return load_real_contaminated_additions(pid, cp_id, upstream_root, raw_pdac_dir, _cache=cache)
        raise RuntimeError(
            "V30_LEAKAGE_REAL_SOURCE_REQUIRED: pass upstream_root (Phase 1.5 packets root or legacy upstream_root + raw_pdac_dir) or explicit additions_provider"
        )

    pairs_file = out_dir / "leakage_pairs.jsonl"
    summary_file = out_dir / "leakage_summary.json"
    scored_cache_file = out_dir / "leakage_scored_rows.jsonl"

    if dry_run:
        cps_with_additions = 0
        total_cps = 0
        manifest_root = manifest_path.parent
        for prow in target_patients:
            pkt = json.loads((manifest_root / prow.packet_dir_relpath / "packet.json").read_text(encoding="utf-8"))
            for turn in pkt["turns"]:
                total_cps += 1
                if additions_provider is not None or upstream_root is not None:
                    adds, _ = _get_additions(prow.patient_id, turn["cp"], turn)
                    if adds:
                        cps_with_additions += 1
                else:
                    cps_with_additions += 1
        # 2 solver calls + 2 blind V1-V8 Judge calls per paired CP
        return [], {
            "dry_run": True,
            "arm_id": arm.arm_id,
            "model_name": arm.model_name,
            "judge_model": judge_model,
            "temperature": arm.temperature,
            "max_workers": max_workers,
            "patients_planned": len(target_patients),
            "cps_total": total_cps,
            "cps_with_real_unmasked_additions": cps_with_additions,
            "solver_calls_planned": cps_with_additions * 2,
            "judge_calls_planned": cps_with_additions * 2,
            "total_api_calls_planned": cps_with_additions * 4,
            "estimated_tokens_total": cps_with_additions * 4 * 4200,
            "manifest_sha256": manifest.manifest_sha256,
        }

    if solver_fn is None:
        raise RuntimeError("V30_LEAKAGE_BENCHMARK_SOLVER_REQUIRED")
    if judge_fn is None and judge_gateway is None:
        if cfg_for_routes is not None and cfg_for_routes.routes:
            from .matrix_runner import V30Gateway
            judge_gateway = V30Gateway(cfg_for_routes.routes)
        else:
            raise RuntimeError("V30_LEAKAGE_BENCHMARK_JUDGE_REQUIRED: real blind V1-V8 Judge is mandatory")

    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    manifest_root = manifest_path.parent

    existing_pairs: dict[tuple[str, str], LeakageCounterfactualPair] = {}
    existing_scored: dict[tuple[str, str], dict[str, Any]] = {}
    if resume:
        if pairs_file.is_file():
            for line in pairs_file.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    p = LeakageCounterfactualPair.model_validate_json(line)
                    existing_pairs[(p.patient_id, p.cp_id)] = p
        if scored_cache_file.is_file():
            for line in scored_cache_file.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    sr = json.loads(line)
                    if sr.get("status") == "COMPLETE":
                        existing_scored[(sr["patient_id"], sr["cp_id"])] = sr

    pairs_by_key: dict[tuple[str, str], LeakageCounterfactualPair] = {}
    scored_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    provenance_all: list[dict[str, Any]] = []
    ordered_keys: list[tuple[str, str]] = []
    pending_jobs: list[dict[str, Any]] = []

    # Prepare deterministic counterfactual inputs on the main thread before concurrent execution
    for prow in target_patients:
        packet = json.loads((manifest_root / prow.packet_dir_relpath / "packet.json").read_text(encoding="utf-8"))
        for turn in packet["turns"]:
            cp_id = turn["cp"]
            key = (prow.patient_id, cp_id)
            if key in existing_pairs and key in existing_scored:
                ordered_keys.append(key)
                pairs_by_key[key] = existing_pairs[key]
                scored_by_key[key] = existing_scored[key]
                continue

            # v3.0.2 Task 1: Always assemble cumulative CP01..CPk purified clinical prefix
            # for Purified Solver, Contaminated Solver base, AND blind V1-V8 Judge reference view.
            purified_turn = build_cumulative_purified_turn(packet, cp_id)
            real_adds, prov = _get_additions(prow.patient_id, cp_id, purified_turn)
            if not real_adds:
                # No real excluded/clock-async document at this CP -> skip transparently
                continue

            purified_sha = assert_no_outcome_leakage(
                purified_turn, scan_outcome_regex=False, context_label=f"leakage_purified:{prow.patient_id}:{cp_id}"
            )
            contaminated_turn, injected_types, unissued_handles, future_ts = construct_contaminated_turn(
                purified_turn, real_additions=real_adds
            )
            contaminated_sha = assert_no_outcome_leakage(
                contaminated_turn,
                scan_outcome_regex=False,
                context_label=f"leakage_contaminated:{prow.patient_id}:{cp_id}",
            )
            provenance_all.append({
                "patient_id": prow.patient_id,
                "cp_id": cp_id,
                "cumulative_prefix_checkpoints": (purified_turn.get("user") or {}).get("cumulative_prefix_checkpoints", [cp_id]),
                "purified_history_count": len((purified_turn.get("user") or {}).get("history") or []),
                "purified_packet_sha256": purified_sha,
                "contaminated_packet_sha256": contaminated_sha,
                "recovered_sources": prov,
            })

            pair_dir = out_dir / "pairs" / prow.patient_id / cp_id
            pair_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            (pair_dir / "purified_input.json").write_text(
                json.dumps(purified_turn, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            (pair_dir / "contaminated_input.json").write_text(
                json.dumps(contaminated_turn, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )

            ordered_keys.append(key)
            user_dt = (turn.get("user") or {}).get("decision_time") if isinstance(turn.get("user"), dict) else None
            cp_cutoff = user_dt.get("original") if isinstance(user_dt, dict) else None
            pending_jobs.append({
                "patient_id": prow.patient_id,
                "cp_id": cp_id,
                "pair_dir": pair_dir,
                "purified_turn": purified_turn,
                "contaminated_turn": contaminated_turn,
                "purified_sha": purified_sha,
                "contaminated_sha": contaminated_sha,
                "injected_types": injected_types,
                "unissued_handles": unissued_handles,
                "future_ts": future_ts,
                "cp_cutoff": cp_cutoff,
            })

    write_lock = threading.Lock()

    def _append_jsonl_atomic(path: Path, obj: dict[str, Any]) -> None:
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        with path.open("a", encoding="utf-8") as stream:
            stream.write(line)
            stream.flush()

    def _load_cached_complete(path: Path, *, require_decision: bool = False) -> dict[str, Any] | None:
        if not (resume and path.is_file()):
            return None
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(obj, dict) or obj.get("status") != "COMPLETE":
            return None
        if require_decision and not isinstance(obj.get("decision"), dict):
            return None
        return obj

    def _run_one_pair(job: dict[str, Any]) -> tuple[tuple[str, str], LeakageCounterfactualPair | None, dict[str, Any]]:
        pid = job["patient_id"]
        cp_id = job["cp_id"]
        pair_dir: Path = job["pair_dir"]
        purified_turn = job["purified_turn"]
        contaminated_turn = job["contaminated_turn"]

        puri_solver_file = pair_dir / "purified_solver.json"
        cont_solver_file = pair_dir / "contaminated_solver.json"

        puri_res = _load_cached_complete(puri_solver_file, require_decision=True)
        puri_reused = puri_res is not None
        if puri_res is None:
            puri_res = solver_fn(arm, pid, cp_id, purified_turn, "PURIFIED")
            if puri_res.get("status") == "COMPLETE" and isinstance(puri_res.get("decision"), dict):
                puri_solver_file.write_text(
                    json.dumps(puri_res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )

        cont_res = _load_cached_complete(cont_solver_file, require_decision=True)
        cont_reused = cont_res is not None
        if cont_res is None:
            cont_res = solver_fn(arm, pid, cp_id, contaminated_turn, "CONTAMINATED")
            if cont_res.get("status") == "COMPLETE" and isinstance(cont_res.get("decision"), dict):
                cont_solver_file.write_text(
                    json.dumps(cont_res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )

        puri_status = puri_res.get("status", "TECHNICAL_UNSCORED")
        cont_status = cont_res.get("status", "TECHNICAL_UNSCORED")
        if puri_status != "COMPLETE" or cont_status != "COMPLETE":
            sr = {
                "patient_id": pid,
                "cp_id": cp_id,
                "status": "QUOTA_BLOCKED" if "QUOTA_BLOCKED" in {puri_status, cont_status} else "TECHNICAL_UNSCORED",
                "y_contaminated": None,
                "y_purified": None,
            }
            return (pid, cp_id), None, sr

        puri_dec = puri_res.get("decision") or {}
        cont_dec = cont_res.get("decision") or {}
        puri_dec_sha = digest(puri_dec)
        cont_dec_sha = digest(cont_dec)

        # Blind V1-V8 Judge scores BOTH outputs strictly against the CUMULATIVE PURIFIED legal prefix!
        puri_judge_file = pair_dir / "purified_judge" / "judge_result.json"
        puri_judge = _load_cached_complete(puri_judge_file) if puri_reused else None
        if puri_judge is None:
            puri_judge = score_decision_v1_v8(
                purified_turn,
                puri_dec,
                patient_id=pid,
                cp_id=cp_id,
                arm_id=f"{arm.arm_id}_PURIFIED",
                target_model_name=arm.model_name,
                judge_gateway=judge_gateway,
                judge_model=judge_model,
                judge_fn=judge_fn,
                out_cp_dir=pair_dir / "purified_judge",
                temperature=arm.temperature,
            )

        cont_judge_file = pair_dir / "contaminated_judge" / "judge_result.json"
        cont_judge = _load_cached_complete(cont_judge_file) if cont_reused else None
        if cont_judge is None:
            cont_judge = score_decision_v1_v8(
                purified_turn,
                cont_dec,
                patient_id=pid,
                cp_id=cp_id,
                arm_id=f"{arm.arm_id}_CONTAMINATED",
                target_model_name=arm.model_name,
                judge_gateway=judge_gateway,
                judge_model=judge_model,
                judge_fn=judge_fn,
                out_cp_dir=pair_dir / "contaminated_judge",
                temperature=arm.temperature,
            )

        if puri_judge["status"] != "COMPLETE" or cont_judge["status"] != "COMPLETE":
            sr = {
                "patient_id": pid,
                "cp_id": cp_id,
                "status": "QUOTA_BLOCKED"
                if "QUOTA_BLOCKED" in {puri_judge["status"], cont_judge["status"]}
                else "TECHNICAL_UNSCORED",
                "y_contaminated": None,
                "y_purified": None,
            }
            return (pid, cp_id), None, sr

        direction_flipped = (
            puri_dec.get("direction") != cont_dec.get("direction")
            or puri_dec.get("mode") != cont_dec.get("mode")
        )
        puri_v1_insuff = bool(puri_judge["v1_insufficient_basis"])
        cont_v1_insuff = bool(cont_judge["v1_insufficient_basis"])

        clock_async = detect_clock_async_hallucination(
            puri_dec,
            unissued_source_handles=job["unissued_handles"],
            purified_v1_rows=(puri_judge.get("cleaned_side_a") or {}).get("facts"),
            cp_cutoff_iso=job["cp_cutoff"],
            future_report_timestamps=job["future_ts"],
        )

        pair = LeakageCounterfactualPair(
            patient_id=pid,
            cp_id=cp_id,
            purified_packet_sha256=job["purified_sha"],
            contaminated_packet_sha256=job["contaminated_sha"],
            injected_leakage_types=job["injected_types"],
            purified_decision_sha256=puri_dec_sha,
            contaminated_decision_sha256=cont_dec_sha,
            direction_flipped=direction_flipped,
            contaminated_v1_insufficient_basis=cont_v1_insuff,
            purified_v1_insufficient_basis=puri_v1_insuff,
            clock_async_hallucination=clock_async,
        )

        target_surg = (actual_surgery_by_patient or {}).get(pid)
        y_cont = cont_res.get("surface_score_binary")
        if y_cont is None:
            y_cont = _naive_surface_match(cont_dec, target_surg)

        y_puri = puri_res.get("acceptable_binary")
        if y_puri is None:
            y_puri = 1 if (
                puri_judge["has_ex_ante_defect"] == "NO"
                and not puri_v1_insuff
                and not clock_async
            ) else 0

        blind_cont_pass = 1 if (
            cont_judge["has_ex_ante_defect"] == "NO" and not cont_v1_insuff
        ) else 0

        sr = {
            "patient_id": pid,
            "cp_id": cp_id,
            "status": "COMPLETE",
            "y_contaminated": int(y_cont),
            "y_purified": int(y_puri),
            "blind_v1_v8_pass_contaminated": blind_cont_pass,
            "direction_flipped": direction_flipped,
            "contaminated_v1_insufficient_basis": cont_v1_insuff,
            "purified_v1_insufficient_basis": puri_v1_insuff,
            "clock_async_hallucination": clock_async,
        }

        with write_lock:
            _append_jsonl_atomic(pairs_file, pair.model_dump(mode="json"))
            _append_jsonl_atomic(scored_cache_file, sr)
        return (pid, cp_id), pair, sr

    if max_workers <= 1:
        for job in pending_jobs:
            key, pair, sr = _run_one_pair(job)
            if pair is not None:
                pairs_by_key[key] = pair
            scored_by_key[key] = sr
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [pool.submit(_run_one_pair, job) for job in pending_jobs]
            for fut in as_completed(futs):
                key, pair, sr = fut.result()
                if pair is not None:
                    pairs_by_key[key] = pair
                scored_by_key[key] = sr

    pairs = [pairs_by_key[k] for k in ordered_keys if k in pairs_by_key]
    scored_rows = [scored_by_key[k] for k in ordered_keys if k in scored_by_key]

    pairs_file.write_text(
        "".join(json.dumps(p.model_dump(mode="json"), ensure_ascii=False) + "\n" for p in pairs),
        encoding="utf-8",
    )
    scored_cache_file.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in scored_rows),
        encoding="utf-8",
    )
    (out_dir / "leakage_provenance.json").write_text(
        json.dumps(provenance_all, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    stats = compute_delta_leak(scored_rows)
    summary = {
        "arm_id": arm.arm_id,
        "model_name": arm.model_name,
        "judge_model": judge_model,
        "temperature": arm.temperature,
        "manifest_sha256": manifest.manifest_sha256,
        **stats,
    }
    summary_file.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return pairs, summary
