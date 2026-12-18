"""Physically isolated downstream outcome vault and code-level anti-leakage guards.

Implements Hard Prohibitions #2, #3, #4 and Section 3.2 / 4.4 of
``docs/research/PDAC_CODING_AGENT_IMPLEMENTATION_SPEC_v3.0.md``.
"""

from __future__ import annotations

import csv
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from typing import Any
import zipfile

from pancreatic_agent.episode_construction.runtime import digest

from ...explicit_state_pairwise_evolution.evolution import MATERIAL_ID
from ...pairwise_evolution_pilot.strategies import IDENTIFIERS
from ..evolution import DEPLOYMENT_METADATA
from .schemas import CohortManifest, IsolatedOutcomeRecord


# Forbidden field names from IsolatedOutcomeRecord and vault storage
FORBIDDEN_OUTCOME_FIELD_NAMES: frozenset[str] = frozenset({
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
})

# Forbidden exact enum literals that exclusively represent downstream outcomes
FORBIDDEN_OUTCOME_ENUM_LITERALS: frozenset[str] = frozenset({
    "ADVERSE_ABORTED_EXPLORATION",
    "ADVERSE_UNPLANNED_R1_R2",
    "ADVERSE_EARLY_FAILURE",
    "FAVORABLE_R0_UNCOMPLICATED",
    "NON_SURGICAL_OR_OTHER",
    "OUTCOME_MISSING",
    "OCCULT_METASTASIS",
    "VASCULAR_INVOLVEMENT",
    "PHYSIOLOGIC_UNFIT",
})

# Section 4.4 OUTCOME_LEAK_REGEX:
# Blocks concrete case-level outcome spoilers (R0/R1/R2 margin results, aborted exploration,
# postoperative pathology confirmation, survival/recurrence follow-up outcomes), while
# allowing generic ex-ante clinical risk terminology such as "隐匿转移风险" or "不可切除风险".
OUTCOME_LEAK_REGEX = re.compile(
    r"(?:"
    r"(?<![A-Za-z0-9])R[012](?![A-Za-z0-9])"
    r"|探查中止"
    r"|剖腹探查失败"
    r"|开腹探查失败"
    r"|术后病理证实"
    r"|术后切缘(?:阳性|阴性|受累)"
    r"|最终生存"
    r"|随访复发"
    r"|随访(?:死亡|存活|失访)"
    r"|姑息性?旁路术后"
    r"|实际手术结局"
    r"|下游(?:手术|病理|随访)?结局"
    r")"
)


def file_sha256(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


def canonical_payload_sha256(payload: Any) -> str:
    """Deterministic SHA-256 over JSON-serializable payloads."""
    return digest(payload)


def scan_strategy_leaks(strategy_text: str) -> list[dict[str, str]]:
    """Scan proposed-strategy.md for patient/date/material/contract/outcome leaks.

    Combines existing IDENTIFIERS | MATERIAL_ID | DEPLOYMENT_METADATA with
    v3.0 OUTCOME_LEAK_REGEX (Spec Section 4.4).
    """
    hits: list[dict[str, str]] = []
    scanners = (
        ("IDENTIFIERS", IDENTIFIERS),
        ("MATERIAL_ID", MATERIAL_ID),
        ("DEPLOYMENT_METADATA", DEPLOYMENT_METADATA),
        ("OUTCOME_LEAK_REGEX", OUTCOME_LEAK_REGEX),
    )
    for rule_name, pattern in scanners:
        for match in pattern.finditer(strategy_text):
            hits.append({
                "rule": rule_name,
                "match": match.group(0),
            })
    return hits


def assert_no_outcome_leakage(
    payload: Any,
    *,
    expected_purified_sha256: str | None = None,
    forbidden_hashes: tuple[str, ...] | list[str] | set[str] = (),
    scan_outcome_regex: bool = True,
    context_label: str = "blind_input",
) -> str:
    """Hard code-level barrier blocking downstream outcome leakage (Hard Prohibition #2).

    Checks:
      1. Exact SHA-256 match against ``expected_purified_sha256`` if supplied.
      2. Recursive traversal blocking any ``IsolatedOutcomeRecord`` key names,
         outcome enum literals, or sealed vault/source hashes.
      3. Optional regex scan against ``OUTCOME_LEAK_REGEX`` for prompt/strategy/packet strings.

    Returns the canonical SHA-256 of ``payload`` if clean; raises ``ValueError`` on violation.
    """
    actual_sha = canonical_payload_sha256(payload)
    if expected_purified_sha256 is not None and actual_sha != expected_purified_sha256:
        raise ValueError(
            f"V30_OUTCOME_LEAKAGE_HASH_MISMATCH:{context_label}:"
            f"expected={expected_purified_sha256}:actual={actual_sha}"
        )

    forbidden_hash_set = {h for h in forbidden_hashes if isinstance(h, str) and len(h) >= 16}

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                key_str = str(key)
                if key_str in FORBIDDEN_OUTCOME_FIELD_NAMES:
                    raise ValueError(f"V30_OUTCOME_FIELD_LEAKAGE:{context_label}:{path}.{key_str}")
                for enum_lit in FORBIDDEN_OUTCOME_ENUM_LITERALS:
                    if enum_lit in key_str:
                        raise ValueError(f"V30_OUTCOME_ENUM_KEY_LEAKAGE:{context_label}:{path}.{key_str}")
                _walk(value, f"{path}.{key_str}")
        elif isinstance(node, (list, tuple)):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]")
        elif isinstance(node, str):
            for field_name in FORBIDDEN_OUTCOME_FIELD_NAMES:
                if field_name in node:
                    raise ValueError(f"V30_OUTCOME_FIELD_STRING_LEAKAGE:{context_label}:{path}:{field_name}")
            for enum_lit in FORBIDDEN_OUTCOME_ENUM_LITERALS:
                if enum_lit in node:
                    raise ValueError(f"V30_OUTCOME_ENUM_LEAKAGE:{context_label}:{path}:{enum_lit}")
            for fhash in forbidden_hash_set:
                if fhash in node:
                    raise ValueError(f"V30_OUTCOME_HASH_LEAKAGE:{context_label}:{path}")
            if scan_outcome_regex:
                match = OUTCOME_LEAK_REGEX.search(node)
                if match is not None:
                    raise ValueError(
                        f"V30_OUTCOME_TEXT_LEAKAGE:{context_label}:{path}:{match.group(0)}"
                    )

    _walk(payload, "$")
    return actual_sha


def _parse_optional_bool(raw: Any) -> bool | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in {"true", "1", "yes", "y"}:
        return True
    if text in {"false", "0", "no", "n"}:
        return False
    if text in {"none", "null", "na", "n/a", "unknown"}:
        return None
    raise ValueError(f"V30_INVALID_OPTIONAL_BOOL:{raw!r}")


def _read_raw_outcome_rows(raw_outcome_source: Path) -> tuple[list[dict[str, Any]], str]:
    if not raw_outcome_source.is_file():
        raise FileNotFoundError(f"V30_RAW_OUTCOME_SOURCE_NOT_FOUND:{raw_outcome_source}")
    src_sha = file_sha256(raw_outcome_source)
    suffix = raw_outcome_source.suffix.lower()
    rows: list[dict[str, Any]] = []
    if suffix == ".jsonl":
        for line in raw_outcome_source.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    elif suffix == ".json":
        parsed = json.loads(raw_outcome_source.read_text(encoding="utf-8"))
        if isinstance(parsed, list):
            rows = parsed
        elif isinstance(parsed, dict) and isinstance(parsed.get("records"), list):
            rows = parsed["records"]
        else:
            raise ValueError("V30_RAW_OUTCOME_JSON_MUST_BE_LIST_OR_RECORDS_DICT")
    elif suffix == ".csv":
        with raw_outcome_source.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
    else:
        raise ValueError(f"V30_UNSUPPORTED_OUTCOME_FORMAT:{suffix}")
    return rows, src_sha


def seal_outcomes(
    manifest_path: Path,
    raw_outcome_source: Path,
    vault_dir: Path,
    *,
    dry_run: bool = False,
    resume: bool = False,
) -> dict[str, Any]:
    """Seal raw outcomes into a physically isolated read-only vault.

    Produces:
      - ``<vault_dir>/outcomes_sealed/outcomes.jsonl``
      - ``<vault_dir>/vault.sha256``
    """
    manifest_path = Path(manifest_path).resolve()
    raw_outcome_source = Path(raw_outcome_source).resolve()
    vault_dir = Path(vault_dir).resolve()

    manifest = CohortManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))

    # Physical isolation check: vault_dir MUST NOT sit inside or overlap packet directories
    manifest_root = manifest_path.parent.resolve()
    for row in manifest.patients:
        packet_dir = (manifest_root / row.packet_dir_relpath).resolve()
        if vault_dir == packet_dir or vault_dir.is_relative_to(packet_dir) or packet_dir.is_relative_to(vault_dir):
            raise ValueError(f"V30_VAULT_NOT_PHYSICALLY_ISOLATED:{vault_dir}:{packet_dir}")

    raw_rows, source_sha = _read_raw_outcome_rows(raw_outcome_source)
    by_patient: dict[str, IsolatedOutcomeRecord] = {}
    for raw in raw_rows:
        pid = str(raw["patient_id"]).strip()
        if pid in by_patient:
            raise ValueError(f"V30_DUPLICATE_OUTCOME_PATIENT:{pid}")
        date_raw = raw.get("outcome_date_iso")
        outcome_date = str(date_raw).strip() if date_raw not in (None, "") else None
        record = IsolatedOutcomeRecord(
            patient_id=pid,
            outcome_class=str(raw["outcome_class"]).strip(),
            planned_surgery=_parse_optional_bool(raw.get("planned_surgery")),
            actual_surgery_performed=_parse_optional_bool(raw.get("actual_surgery_performed")),
            resection_margin=str(raw.get("resection_margin", "UNKNOWN")).strip(),
            aborted_reason_code=str(raw.get("aborted_reason_code", "NONE")).strip(),
            outcome_date_iso=outcome_date,
            source_table_sha256=source_sha,
        )
        by_patient[pid] = record

    sealed_records: list[IsolatedOutcomeRecord] = []
    missing_patients: list[str] = []
    for patient_row in sorted(manifest.patients, key=lambda r: r.patient_id):
        if patient_row.patient_id in by_patient:
            sealed_records.append(by_patient[patient_row.patient_id])
        else:
            missing_patients.append(patient_row.patient_id)
            sealed_records.append(
                IsolatedOutcomeRecord(
                    patient_id=patient_row.patient_id,
                    outcome_class="OUTCOME_MISSING",
                    planned_surgery=None,
                    actual_surgery_performed=None,
                    resection_margin="UNKNOWN",
                    aborted_reason_code="NONE",
                    outcome_date_iso=None,
                    source_table_sha256=source_sha,
                )
            )

    jsonl_text = "".join(
        json.dumps(rec.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":")) + "\n"
        for rec in sealed_records
    )
    vault_sha = sha256(jsonl_text.encode("utf-8")).hexdigest()

    sealed_file = vault_dir / "outcomes_sealed" / "outcomes.jsonl"
    sha_file = vault_dir / "vault.sha256"

    summary = {
        "vault_dir": str(vault_dir),
        "sealed_file": str(sealed_file),
        "vault_sha256": vault_sha,
        "source_table_sha256": source_sha,
        "manifest_sha256": manifest.manifest_sha256,
        "total_patients": len(sealed_records),
        "matched_from_source": len(sealed_records) - len(missing_patients),
        "outcome_missing_patients": missing_patients,
        "dry_run": dry_run,
    }

    if dry_run:
        return summary

    if resume and sealed_file.is_file() and sha_file.is_file():
        existing_sha = sha_file.read_text(encoding="utf-8").strip().split()[0]
        if existing_sha == vault_sha and file_sha256(sealed_file) == vault_sha:
            return summary
        raise ValueError("V30_VAULT_RESUME_HASH_MISMATCH")

    sealed_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if sealed_file.exists():
        os.chmod(sealed_file, 0o600)
    if sha_file.exists():
        os.chmod(sha_file, 0o600)
    sealed_file.write_text(jsonl_text, encoding="utf-8")
    sha_file.write_text(f"{vault_sha}  outcomes_sealed/outcomes.jsonl\n", encoding="utf-8")
    os.chmod(sealed_file, 0o400)
    os.chmod(sha_file, 0o400)
    return summary


def load_sealed_outcomes(vault_dir: Path) -> tuple[dict[str, IsolatedOutcomeRecord], str]:
    """Read-only loader for sealed outcomes with mandatory SHA-256 verification."""
    vault_dir = Path(vault_dir).resolve()
    sealed_file = vault_dir / "outcomes_sealed" / "outcomes.jsonl"
    sha_file = vault_dir / "vault.sha256"
    if not sealed_file.is_file() or not sha_file.is_file():
        raise FileNotFoundError(f"V30_SEALED_VAULT_MISSING:{vault_dir}")
    expected_sha = sha_file.read_text(encoding="utf-8").strip().split()[0]
    actual_sha = file_sha256(sealed_file)
    if actual_sha != expected_sha:
        raise ValueError(f"V30_SEALED_VAULT_CORRUPTED:expected={expected_sha}:actual={actual_sha}")

    records: dict[str, IsolatedOutcomeRecord] = {}
    for line in sealed_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        rec = IsolatedOutcomeRecord.model_validate_json(line)
        if rec.patient_id in records:
            raise ValueError(f"V30_DUPLICATE_SEALED_OUTCOME:{rec.patient_id}")
        records[rec.patient_id] = rec
    return records, actual_sha


# ---------------------------------------------------------------------------
# Isolated Read-Only Outcome Extraction from Raw PDAC Archive
# (/Volumes/CASIA-LUCA/PDAC/PDAC正式宽队列索引.csv + batches.zip)
# ---------------------------------------------------------------------------

_R0_PATTERNS = re.compile(
    r"(?:各|诸|所有|全部|胰腺|胆管|十二指肠|胃|空肠|远端|近端|钩突|脉管|血管)?切缘(?:均)?(?:未见|无)(?:明显)?(?:癌|肿瘤|癌组织|癌累及|癌细胞)"
    r"|(?<![A-Za-z0-9])R0(?![A-Za-z0-9])"
)
_R1_PATTERNS = re.compile(
    r"切缘(?:可见|见|查见|累及|阳性|有)(?:少量)?(?:癌|肿瘤|腺癌|癌组织|癌细胞)"
    r"|(?<![A-Za-z0-9])R1(?![A-Za-z0-9])"
)
_R2_PATTERNS = re.compile(
    r"(?<![A-Za-z0-9])R2(?![A-Za-z0-9])"
    r"|肉眼(?:可见)?(?:肿瘤)?残留"
    r"|行姑息性(?:胰腺|肿瘤)?切除"
)
# Exclude preoperative consent forms, checklists, nursing/QC forms, and 24h chemo admissions
_EXCLUDE_OP_DOC_TITLE_RE = re.compile(
    r"(同意书|知情|核查|交接|健康教育|风险评估|质量监控|术前|护理|麻醉|评估单|记录单|输液港|24小时入出院)"
)
_CONSENT_OR_BOILERPLATE_BODY_RE = re.compile(
    r"(知情同意|手术可能发生|可能出现以下.{0,10}风险|患者或授权委托人|无法行根治性切除，则行姑息性切除|若肿瘤广泛种植转移无法根治|本人已充分了解)"
)
_OP_NARRATIVE_BODY_MARKER_RE = re.compile(r"(手术经过|术中诊断|实施手术|手术名称[:：]|探查[:：]|探查见)")
_CLINICAL_TRIAL_CONTEXT_RE = re.compile(r"(临床研究|受试者|方案编号|知情同意书)")

# Genuine initial-treatment intraoperative aborted exploration / unresectable / palliative bypass
_ABORTED_PATTERNS = re.compile(
    r"(?:探查中止|中止手术|终止手术|放弃(?:根治性?)?切除|无法(?:行)?(?:根治性?)?切除|不能(?:行)?(?:根治性?)?切除"
    r"|肿瘤无法切除|肿瘤不能切除|肿瘤不可切除|剖腹探查未行切除|探查未行切除"
    r"|姑息性?(?:胆肠|胃肠|双)旁路|胃空肠吻合术.{0,20}未行切除|胆肠吻合.{0,20}未行切除"
    r"|剖腹探查\+|腹腔镜探查\+|仅行(?:腹腔镜)?探查|仅行(?:姑息|旁路|短路|活检|开关腹)|改行(?:姑息|旁路|短路|胃空肠吻合|胆肠吻合|双旁路))"
)
# Prior pancreatic surgery re-admission (must NOT be classified as initial-treatment aborted exploration or primary resection)
_PRIOR_PANCREATIC_SURGERY_DIAG_RE = re.compile(
    r"(?:入院诊断|术前诊断|出院诊断|初步诊断)[:：][^\n]{0,120}"
    r"(?:胰腺(?:癌|恶性肿瘤|肿瘤)?术后|胰十二指肠(?:切除)?术后|胰体尾(?:脾)?(?:切除)?术后|Whipple术后)"
)
# Pancreatic resection procedure & specimen patterns (guards against non-pancreatic primary surgeries such as small bowel)
_RESECTION_PROCEDURE_PATTERNS = re.compile(
    r"胰十二指肠切除|Whipple|远端胰腺切除|胰体尾(?:联合脾脏?|脾)?切除|全胰切除|中段胰腺切除|保留十二指肠的?胰头切除|根治性.*胰.*切除"
)
_PANCREATIC_SPECIMEN_RE = re.compile(
    r"(?:胰十二指肠|胰体尾|全胰|中段胰腺|远端胰腺|部分胃、十二指肠|胰头|胰颈|胰体|胰尾).{0,25}切除标本"
)
# Hard exclusion of intraoperative distant/peritoneal/hepatic metastasis from FAVORABLE_R0_UNCOMPLICATED
_INTRAOP_METASTASIS_POS_RE = re.compile(
    r"(?:肿瘤有腹腔转移"
    r"|(?<!无)(?<!未见)(?<!未发现)(?<!排除)有肿瘤转移"
    r"|(?<!无)(?<!未见)(?<!未发现)(?<!排除)腹腔广泛(?:种植)?转移"
    r"|盆腔(?:及腹壁)?可扪及.{0,15}转移结节"
    r"|(?<!无)(?<!未见)(?<!未扪及)(?<!未触及)腹壁(?:可扪及|触及|见|查见).{0,12}(?:质硬)?转移(?:结节|灶)"
    r"|(?<!无)(?<!未见)(?<!未扪及)(?<!未触及)盆腔(?:可扪及|触及|见|查见).{0,12}(?:质硬)?转移(?:结节|灶)"
    r"|(?<!无)(?<!未见)(?<!未扪及)(?<!未触及)肝脏?(?:表面|实质)?(?:可扪及|触及|见|查见).{0,15}(?:多发|灰白|质硬)?转移(?:结节|灶)"
    r"|(?<!无)(?<!未见)(?<!未扪及)(?<!未触及)腹膜(?:见|查见|可扪及|触及|广泛).{0,15}(?:种植|转移)(?:结节|灶)"
    r"|术中(?:快速)?冰冻(?:病理)?(?:提示|示|回报).{0,25}转移(?:性)?腺癌)"
)


_SYNOPTIC_MARGIN_KEYS = (
    "近端消化道切缘",
    "远端消化道切缘",
    "胰腺前切缘",
    "胰腺前表面",
    "胰腺后切缘",
    "SMA切缘",
    "SMV切缘",
    "胆总管切缘",
    "胰腺切端",
    "腹膜后神经丛",
    "钩突切缘",
)
_SYNOPTIC_R1_VALUE_RE = re.compile(
    r"\(\+\)|（\+）"
    r"|距.{0,6}[<＜≤]\s*(?:1\s*mm|0\.1\s*cm)"
    r"|距切缘\s*(?:<=|≤)?\s*1(?:\.0)?\s*mm\s*见(?:肿瘤|癌)"
    r"|距.{0,6}(?:0\.\d+\s*mm)"
    r"|烧灼缘内(?:可见|见).{0,6}(?:癌|肿瘤)"
    r"|紧贴.{0,6}(?:可见|见).{0,6}(?:癌|肿瘤)"
    r"|肿瘤侵犯.{0,8}(?:中膜|内膜|血管)"
)
_SYNOPTIC_NEG_VALUE_RE = re.compile(r"\(\-\)|（\-）|未见(?:明显)?(?:癌|肿瘤)")


def _parse_synoptic_margin_status(path_text: str) -> tuple[str | None, list[str]]:
    """Parse structured hospital synoptic PDAC resection margin fields (CAP/ISGPS 1mm R1 rule).

    Returns ``(margin_or_none, positive_margin_notes)``.
    """
    if not path_text:
        return None, []
    found_any = False
    pos_notes: list[str] = []
    # Extract substring from first synoptic margin key up to 淋巴结转移情况 / 病理分级 / 免疫组化
    start_positions = [path_text.find(k) for k in _SYNOPTIC_MARGIN_KEYS if k in path_text]
    if not start_positions:
        return None, []
    section = path_text[min(start_positions):]
    for stop in ("淋巴结转移情况", "病理分级", "免疫组化"):
        idx = section.find(stop)
        if idx != -1:
            section = section[:idx]
            break

    # Tokenize each margin entry up to the next margin key or end of section
    key_pattern = "|".join(re.escape(k) for k in _SYNOPTIC_MARGIN_KEYS)
    matches = list(re.finditer(rf"({key_pattern})\s*[:：]\s*", section))
    ambiguous_notes: list[str] = []
    for i, m in enumerate(matches):
        found_any = True
        key_name = m.group(1)
        val_start = m.end()
        val_end = matches[i + 1].start() if i + 1 < len(matches) else len(section)
        val_text = section[val_start:val_end].strip()
        if _SYNOPTIC_R1_VALUE_RE.search(val_text):
            pos_notes.append(f"{key_name}:{val_text[:60]}")
        elif not _SYNOPTIC_NEG_VALUE_RE.search(val_text):
            ambiguous_notes.append(f"AMBIGUOUS:{key_name}:{val_text[:40]}")

    if not found_any:
        return None, []
    if pos_notes:
        return "R1", pos_notes
    if ambiguous_notes:
        return None, ambiguous_notes
    return "R0", []


def _is_pancreatic_resection_specimen(path_row: dict[str, Any]) -> bool:
    """True iff pathology row represents a primary pancreatic resection specimen (even if mislabeled 小标本)."""
    diag = " | ".join(
        str(path_row.get(k) or "").strip()
        for k in ("标本类型", "标本名称", "病理诊断", "补充意见1", "补充意见2")
        if str(path_row.get(k) or "").strip()
    )
    if _PANCREATIC_SPECIMEN_RE.search(diag):
        return True
    if str(path_row.get("标本类型") or "") == "大标本":
        # Guard against non-pancreatic primary resections (e.g. small bowel ectopic pancreas, colon/rectum, liver wedge)
        if any(k in diag for k in ("小肠切除标本", "部分小肠", "直肠切除", "结肠切除", "部分肝局部切除")):
            if not any(k in diag for k in ("胰十二指肠", "胰体尾", "全胰", "远端胰腺", "胰头切除")):
                return False
        if any(k in diag for k in ("胰头", "胰颈", "胰体", "胰尾", "胰腺", "胰十二指肠")):
            return True
    return False


def _has_real_aborted_exploration_match(text: str) -> bool:
    """Match genuine intraoperative aborted exploration, excluding clinical-trial protocol titles."""
    for m in _ABORTED_PATTERNS.finditer(text):
        ctx = text[max(0, m.start() - 60): min(len(text), m.end() + 60)]
        if _CLINICAL_TRIAL_CONTEXT_RE.search(ctx):
            continue
        return True
    return False


def _classify_raw_bundle_outcome(bundle: dict[str, Any]) -> dict[str, Any]:
    """Conservatively extract outcome evidence & provisional classification with full provenance.

    Hard clinical-validity fixes (v3.0.2 Phase 1.5 clinician audit):
      1. Strictly excludes preoperative consent forms / checklists / nursing / QC / 24h chemo admissions
         so boilerplate hypotheticals ("若...行姑息性切除") NEVER trigger false R2 or aborted labels.
      2. Excludes prior pancreatic surgery re-admissions ("胰腺癌术后/胰腺术后") and non-pancreatic primary
         surgeries (e.g. small-bowel resection) from initial-treatment ABORTED_EXPLORATION and R0/R1/R2.
      3. Recognizes pancreatic resection specimens even if mislabeled "小标本" (e.g. robotic distal pancreatectomy).
      4. Hard-excludes intraoperative peritoneal/pelvic/hepatic metastasis nodules from FAVORABLE_R0_UNCOMPLICATED.
      5. Applies CAP/ISGPS <=1mm R1 margin rule cleanly.
    """
    docs = bundle.get("documents_all") or []
    paths = bundle.get("pathology_all") or []
    nat_summary = bundle.get("NAT_outcome_summary_analysis_only") or {}

    op_texts: list[tuple[str, str, str, str]] = []
    op_only_texts: list[str] = []
    for d in docs:
        name = str(d.get("文书名称") or "")
        if _EXCLUDE_OP_DOC_TITLE_RE.search(name):
            continue
        text = str(d.get("document_text") or "")
        if not text.strip():
            continue
        if _CONSENT_OR_BOILERPLATE_BODY_RE.search(text):
            continue
        is_op_note = any(k in name for k in ("手术记录", "术后首次", "切除术", "探查", "旁路", "吻合")) and bool(
            _OP_NARRATIVE_BODY_MARKER_RE.search(text)
        )
        is_discharge = any(k in name for k in ("出院小结", "出院记录"))
        if is_op_note or is_discharge:
            dt = str(d.get("create_time") or d.get("CREATE_DATE_TIME") or d.get("discharge_time") or "")[:10]
            key = str(d.get("source_record_key") or d.get("row_hash") or "")
            op_texts.append((name, dt, key, text))
            if is_op_note:
                op_only_texts.append(text)

    panc_large_specimens = [p for p in paths if _is_pancreatic_resection_specimen(p)]
    any_large_specimens = [p for p in paths if str(p.get("标本类型") or "") == "大标本"]
    is_non_pancreatic_primary = bool(any_large_specimens) and not bool(panc_large_specimens)

    path_texts: list[tuple[str, str, str, str]] = []
    for p in (panc_large_specimens or paths):
        diag = " | ".join(
            str(p.get(k) or "").strip()
            for k in ("标本类型", "标本名称", "病理诊断", "补充意见1", "补充意见2")
            if str(p.get(k) or "").strip()
        )
        dt = str(p.get("report_date_parsed") or p.get("报告日期") or "")[:10]
        key = str(p.get("canonical_source_record_key") or p.get("pathology_record_uid") or "")
        path_texts.append((str(p.get("标本类型") or ""), dt, key, diag))

    combined_op = "\n".join(t[3] for t in op_texts)
    combined_op_only = "\n".join(op_only_texts)
    combined_path = "\n".join(t[3] for t in path_texts)

    is_prior_panc_readm = bool(_PRIOR_PANCREATIC_SURGERY_DIAG_RE.search(combined_op)) and not bool(panc_large_specimens)
    has_panc_resection_proc = (
        bool(panc_large_specimens) or bool(_RESECTION_PROCEDURE_PATTERNS.search(combined_op_only or combined_op))
    ) and not is_prior_panc_readm and not is_non_pancreatic_primary

    has_aborted = (
        not bool(panc_large_specimens)
        and not is_prior_panc_readm
        and not is_non_pancreatic_primary
        and bool(_OP_NARRATIVE_BODY_MARKER_RE.search(combined_op))
        and _has_real_aborted_exploration_match(combined_op)
    )
    has_r2 = (
        has_panc_resection_proc
        and (bool(_R2_PATTERNS.search(combined_path)) or bool(_R2_PATTERNS.search(combined_op_only)))
    )
    intraop_metastasis_detected = bool(_INTRAOP_METASTASIS_POS_RE.search(combined_op_only or combined_op))

    synoptic_margin, synoptic_notes = _parse_synoptic_margin_status(combined_path)
    has_r1 = (synoptic_margin == "R1") or bool(_R1_PATTERNS.search(combined_path))
    has_r0 = (synoptic_margin == "R0") or (synoptic_margin is None and bool(_R0_PATTERNS.search(combined_path)))

    # Determine margin & aborted reason conservatively
    aborted_reason = "NONE"
    if is_prior_panc_readm or is_non_pancreatic_primary:
        margin = "NOT_RESECTED"
        outcome_class = "NON_SURGICAL_OR_OTHER"
        planned_surgery = False
        actual_surgery = False
        needs_review = True
    elif has_aborted:
        margin = "NOT_RESECTED"
        outcome_class = "ADVERSE_ABORTED_EXPLORATION"
        if intraop_metastasis_detected or any(
            k in combined_op
            for k in (
                "伴腹腔广泛转移", "伴腹壁广泛转移", "伴肝多发结节", "腹腔转移瘤",
                "肝结节活检", "肝结节切除活检", "肠系膜结节活检", "腹壁结节活检",
                "网膜结节活检", "肝门部结节切除", "种植转移", "远处转移",
            )
        ):
            aborted_reason = "OCCULT_METASTASIS"
        elif any(k in combined_op for k in ("门静脉", "肠系膜上动脉", "肠系膜上静脉", "腹腔干", "肝总动脉", "肝动脉", "血管侵犯", "血管受侵")):
            aborted_reason = "VASCULAR_INVOLVEMENT"
        else:
            aborted_reason = "OTHER"
        planned_surgery = True
        actual_surgery = True
        needs_review = False
    elif has_r2:
        margin = "R2"
        outcome_class = "ADVERSE_UNPLANNED_R1_R2"
        planned_surgery = True
        actual_surgery = True
        needs_review = True
    elif has_r1 and has_panc_resection_proc:
        margin = "R1"
        outcome_class = "ADVERSE_UNPLANNED_R1_R2"
        planned_surgery = True
        actual_surgery = True
        needs_review = synoptic_margin != "R1"
    elif has_r0 and has_panc_resection_proc:
        margin = "R0"
        if intraop_metastasis_detected:
            # Hard rule: intraoperative abdominal/pelvic/hepatic metastasis NEVER enters FAVORABLE_R0_UNCOMPLICATED
            outcome_class = "ADVERSE_UNPLANNED_R1_R2"
            aborted_reason = "OCCULT_METASTASIS"
            planned_surgery = True
            actual_surgery = True
            needs_review = True
        else:
            early_fail = False
            rfs_days = nat_summary.get("RFS_真实天数")
            rfs_ev = nat_summary.get("RFS_真实事件标志")
            if rfs_ev in (1, "1", True, "True") and rfs_days not in (None, ""):
                try:
                    if float(rfs_days) <= 180:
                        early_fail = True
                except (TypeError, ValueError):
                    pass
            outcome_class = "ADVERSE_EARLY_FAILURE" if early_fail else "FAVORABLE_R0_UNCOMPLICATED"
            planned_surgery = True
            actual_surgery = True
            needs_review = synoptic_margin != "R0"
    elif has_panc_resection_proc:
        margin = "UNKNOWN"
        outcome_class = "OUTCOME_MISSING"
        planned_surgery = True
        actual_surgery = True
        needs_review = True
    elif not panc_large_specimens and paths and ("输液港" in combined_op or not _RESECTION_PROCEDURE_PATTERNS.search(combined_op)):
        margin = "NOT_RESECTED"
        outcome_class = "NON_SURGICAL_OR_OTHER"
        planned_surgery = False
        actual_surgery = False
        needs_review = False
    else:
        margin = "UNKNOWN"
        outcome_class = "OUTCOME_MISSING"
        planned_surgery = None
        actual_surgery = None
        needs_review = True

    outcome_date = next((t[1] for t in path_texts if len(t[1]) == 10), None) or next(
        (t[1] for t in op_texts if len(t[1]) == 10), None
    )

    path_snippet = (path_texts[0][3][:320] if path_texts else "").replace("\n", " ")
    op_names = sorted({t[0] for t in op_texts})
    evidence_keys = [t[2] for t in path_texts[:2]] + [t[2] for t in op_texts[:2]]

    return {
        "outcome_class": outcome_class,
        "planned_surgery": planned_surgery,
        "actual_surgery_performed": actual_surgery,
        "resection_margin": margin,
        "aborted_reason_code": aborted_reason,
        "outcome_date_iso": outcome_date,
        "needs_human_review": needs_review,
        "has_large_specimen": bool(panc_large_specimens),
        "is_prior_pancreatic_surgery_readmission": is_prior_panc_readm,
        "is_non_pancreatic_primary_resection": is_non_pancreatic_primary,
        "intraop_metastasis_detected": intraop_metastasis_detected,
        "synoptic_margin_notes": "; ".join(synoptic_notes[:4]),
        "op_document_types": ";".join(op_names[:6]),
        "pathology_excerpt": path_snippet,
        "evidence_source_keys": ";".join(k for k in evidence_keys if k),
    }


def draft_outcomes_from_raw_archive(
    manifest_path: Path,
    raw_pdac_dir: Path,
    out_draft_csv: Path,
    *,
    alias_to_uid: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Read-only extraction of surgical/pathology outcome draft table from ``/Volumes/CASIA-LUCA/PDAC``.

    Writes a staging CSV with full provenance excerpts strictly outside ``EpisodePacket`` directories.
    """
    manifest_path = Path(manifest_path).resolve()
    raw_pdac_dir = Path(raw_pdac_dir).resolve()
    out_draft_csv = Path(out_draft_csv).resolve()

    manifest = CohortManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    wide_csv = raw_pdac_dir / "PDAC正式宽队列索引.csv"
    batches_zip = raw_pdac_dir / "batches.zip"
    if not wide_csv.is_file() or not batches_zip.is_file():
        raise FileNotFoundError(f"V30_RAW_PDAC_ARCHIVE_INCOMPLETE:{raw_pdac_dir}")

    # Load wide index keyed by patient_uid
    wide_by_uid: dict[str, dict[str, str]] = {}
    with wide_csv.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            wide_by_uid[row["patient_uid"]] = row

    rows_out: list[dict[str, Any]] = []
    with zipfile.ZipFile(batches_zip) as zf:
        for prow in sorted(manifest.patients, key=lambda r: r.patient_id):
            uid = (alias_to_uid or {}).get(prow.patient_id, prow.patient_id)
            wrow = wide_by_uid.get(uid)
            if wrow is None:
                rows_out.append({
                    "patient_id": prow.patient_id,
                    "outcome_class": "OUTCOME_MISSING",
                    "planned_surgery": "",
                    "actual_surgery_performed": "",
                    "resection_margin": "UNKNOWN",
                    "aborted_reason_code": "NONE",
                    "outcome_date_iso": "",
                    "needs_human_review": True,
                    "has_large_specimen": False,
                    "op_document_types": "",
                    "pathology_excerpt": "",
                    "evidence_source_keys": "",
                })
                continue
            rel = wrow["数据包相对路径"].replace("\\", "/")
            bundle = json.loads(zf.read(rel))
            extracted = _classify_raw_bundle_outcome(bundle)
            rows_out.append({"patient_id": prow.patient_id, **extracted})

    out_draft_csv.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fieldnames = list(rows_out[0].keys()) if rows_out else [
        "patient_id", "outcome_class", "planned_surgery", "actual_surgery_performed",
        "resection_margin", "aborted_reason_code", "outcome_date_iso",
    ]
    with out_draft_csv.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows_out)
    os.chmod(out_draft_csv, 0o600)
    return rows_out
