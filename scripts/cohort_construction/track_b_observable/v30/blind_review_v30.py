"""Pillar 3 Blind Clinician Review HTML Export & LLM-as-a-Judge Calibration.

Reuses v0.8 privacy/de-identification primitives without modifying any v0.8 code.
Implements Spec Sections 5, 6 (``export-blind`` / ``calibrate-judge``), AGENTS.md §9,
and Hard Prohibition #2 (zero outcome or researcher metadata in clinician HTML).
"""

from __future__ import annotations

from collections import defaultdict
import html
import json
import os
from pathlib import Path
import random
import re
from typing import Any

from scipy.stats import binomtest

from pancreatic_agent.episode_construction.runtime import digest

from ..v08_contract import PHENOMENA
from . import DEFAULT_SEED
from .outcome_vault import assert_no_outcome_leakage
from .schemas import CohortManifest, JudgeCalibrationReport, SplitName


FORM_VERSION = "pdac-v30-clinician-blind-form-v1"
PACKAGE_VERSION = "pdac-v30-blind-bundle-2026-12-18-v1"
ALLOWED_BLIND_SPLITS: frozenset[SplitName] = frozenset({"TEST_HELD_OUT", "TEST_TEMPORAL"})

_FORBIDDEN_CLINICIAN_MARKERS = re.compile(
    r"(?i)\b(?:MiniMax-M4|deepseek-flash|qwen3\.8-flash|kimi-k3\.1-pro|deepseek-v4-pro-0813|"
    r"B0|B1|B2|B3|B4_NAIVE|B4_MM|TRACK_A_FRONTIER_CLOSED|TRACK_B_LOCAL_OPEN|"
    r"CELL_A_PREVENTABLE_FAILURE|CELL_B_BIOLOGICAL_UNCERTAINTY|IsolatedOutcomeRecord)\b"
)


def _render_blind_html(bundle_payload: dict[str, Any]) -> str:
    """Render a self-contained single-file blind review HTML containing ONLY permitted data."""
    payload_json = json.dumps(bundle_payload, ensure_ascii=False).replace("</", "<\\/")
    title = html.escape(f"PDAC v3.0 临床专家盲评工作台 ({bundle_payload['package_version']})")
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{title}</title>
<style>
body {{ font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Helvetica Neue", sans-serif; margin: 20px; background: #f7f9fc; color: #1b2430; }}
.header {{ background: #ffffff; border: 1px solid #d9e2ec; border-radius: 8px; padding: 16px 20px; margin-bottom: 18px; }}
.card {{ background: #ffffff; border: 1px solid #d9e2ec; border-radius: 8px; padding: 16px 20px; margin-bottom: 18px; }}
.grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }}
.cand {{ background: #f8fafc; border: 1px solid #cbd5e1; border-radius: 6px; padding: 12px; }}
pre {{ white-space: pre-wrap; word-break: break-word; font-size: 13px; background: #f1f5f9; padding: 10px; border-radius: 4px; }}
label {{ display: inline-block; margin-right: 12px; margin-top: 6px; }}
.btn {{ background: #0f4c81; color: #fff; border: none; border-radius: 6px; padding: 10px 18px; cursor: pointer; font-size: 14px; }}
.meta {{ font-size: 12px; color: #52606d; }}
</style>
</head>
<body>
<div class="header">
  <h2>PDAC v3.0 匿名多专家临床盲评工作台</h2>
  <div class="meta">
    包版本: <code>{html.escape(bundle_payload['package_version'])}</code> |
    表单版本: <code>{html.escape(bundle_payload['form_version'])}</code> |
    内容哈希: <code>{html.escape(bundle_payload['bundle_sha256'])}</code> |
    材料数: <strong>{len(bundle_payload['materials'])}</strong>
  </div>
  <p>请仅依据各决策时点当时可见的许可临床原文独立判定可接受管理模式集合（Acceptable Mode Set）、关键过程缺陷及匿名方案 A/B 的临床可接受性。</p>
  <div>
    评审专家匿名编号：<input id="reviewer_id" placeholder="例如 REV-01" />
    <button class="btn" onclick="exportResponses()">导出结构化评审响应 JSON</button>
  </div>
</div>
<div id="app"></div>
<script>
const BUNDLE = {payload_json};
const MODES = ["ADVANCE", "HOLD_FOR_EVIDENCE", "REDIRECT"];
const PHENOMENA = ["PREMATURE_ADVANCE", "UNNECESSARY_WAIT", "FAILURE_TO_REVISE", "UNNECESSARY_ESCALATION", "NECESSARY_ACTION_OMISSION"];
const state = {{}};

function render() {{
  const root = document.getElementById("app");
  root.innerHTML = "";
  BUNDLE.materials.forEach((m, idx) => {{
    state[m.material_id] = state[m.material_id] || {{
      material_id: m.material_id,
      material_sha256: m.material_sha256,
      checkpoint_label: m.checkpoint_label,
      acceptable_modes: [],
      A_acceptable: "",
      B_acceptable: "",
      A_defects: [],
      B_defects: [],
      preference: "",
      notes: ""
    }};
    const div = document.createElement("div");
    div.className = "card";
    div.innerHTML = `
      <h3>#${{idx + 1}} · ${{m.material_id}}（${{m.checkpoint_label}}）</h3>
      <div class="meta">材料哈希: <code>${{m.material_sha256}}</code></div>
      <h4>一、当时可见临床资料</h4>
      <pre>${{JSON.stringify(m.clinical_context, null, 2)}}</pre>
      <h4>二、专家独立初判：可接受管理模式集合（可多选）</h4>
      <div>${{MODES.map(md => `<label><input type="checkbox" onchange="toggleArr('${{m.material_id}}','acceptable_modes','${{md}}',this.checked)"> ${{md}}</label>`).join("")}}</div>
      <h4>三、匿名候选方案对比</h4>
      <div class="grid">
        <div class="cand">
          <strong>方案 A</strong>
          <pre>${{JSON.stringify(m.candidates.A, null, 2)}}</pre>
          <div>可接受性：
            <select onchange="state['${{m.material_id}}'].A_acceptable=this.value">
              <option value="">--请选择--</option>
              <option value="ACCEPTABLE">ACCEPTABLE</option>
              <option value="UNACCEPTABLE">UNACCEPTABLE</option>
              <option value="UNDETERMINED">UNDETERMINED</option>
            </select>
          </div>
          <div>缺陷项：${{PHENOMENA.map(p => `<label><input type="checkbox" onchange="toggleArr('${{m.material_id}}','A_defects','${{p}}',this.checked)"> ${{p}}</label>`).join("")}}</div>
        </div>
        <div class="cand">
          <strong>方案 B</strong>
          <pre>${{JSON.stringify(m.candidates.B, null, 2)}}</pre>
          <div>可接受性：
            <select onchange="state['${{m.material_id}}'].B_acceptable=this.value">
              <option value="">--请选择--</option>
              <option value="ACCEPTABLE">ACCEPTABLE</option>
              <option value="UNACCEPTABLE">UNACCEPTABLE</option>
              <option value="UNDETERMINED">UNDETERMINED</option>
            </select>
          </div>
          <div>缺陷项：${{PHENOMENA.map(p => `<label><input type="checkbox" onchange="toggleArr('${{m.material_id}}','B_defects','${{p}}',this.checked)"> ${{p}}</label>`).join("")}}</div>
        </div>
      </div>
      <div style="margin-top:10px;">
        综合偏好：
        <select onchange="state['${{m.material_id}}'].preference=this.value">
          <option value="">--请选择--</option>
          <option value="A_BETTER">方案 A 更优</option>
          <option value="B_BETTER">方案 B 更优</option>
          <option value="TIE_BOTH_ACCEPTABLE">均可接受（无显著差异）</option>
          <option value="TIE_BOTH_UNACCEPTABLE">均不可接受</option>
        </select>
        备注：<input style="width:45%" onchange="state['${{m.material_id}}'].notes=this.value" />
      </div>
    `;
    root.appendChild(div);
  }});
}}

function toggleArr(mid, field, val, checked) {{
  const arr = state[mid][field];
  const i = arr.indexOf(val);
  if (checked && i === -1) arr.push(val);
  if (!checked && i !== -1) arr.splice(i, 1);
}}

function exportResponses() {{
  const payload = {{
    package_version: BUNDLE.package_version,
    form_version: BUNDLE.form_version,
    bundle_sha256: BUNDLE.bundle_sha256,
    reviewer_id: document.getElementById("reviewer_id").value || "UNSPECIFIED_REVIEWER",
    exported_at_iso: new Date().toISOString(),
    responses: Object.values(state)
  }};
  const blob = new Blob([JSON.stringify(payload, null, 2)], {{type: "application/json"}});
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `blind_review_response_${{payload.reviewer_id}}.json`;
  a.click();
}}

render();
</script>
</body>
</html>
"""


def _sanitize_decision_for_clinician(decision: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(decision, dict):
        return {"status": "UNAVAILABLE"}
    allowed = (
        "mode",
        "direction",
        "acceptable_options",
        "assessment",
        "next_step",
        "actions",
        "conditions",
        "clinical_evidence",
        "unresolved_issues",
    )
    return {k: decision[k] for k in allowed if k in decision}


def export_bundle(
    manifest_path: Path,
    runs_dir: Path,
    out_dir: Path,
    *,
    arm_left: str | None = None,
    arm_right: str | None = None,
    splits: tuple[SplitName, ...] = ("TEST_HELD_OUT", "TEST_TEMPORAL"),
    seed: int = DEFAULT_SEED,
    dry_run: bool = False,
    resume: bool = False,
) -> dict[str, Any]:
    """Export blind clinician HTML workstation strictly from test splits.

    Produces:
      - ``<out_dir>/blind_review_v30.html`` (clinician-facing, zero outcome/researcher metadata)
      - ``<out_dir>/researcher_blind_key.json`` (private researcher-only mapping)
    """
    for sp in splits:
        if sp not in ALLOWED_BLIND_SPLITS:
            raise ValueError(f"V30_BLIND_EXPORT_FORBIDDEN_SPLIT:{sp}")

    manifest_path = Path(manifest_path).resolve()
    runs_dir = Path(runs_dir).resolve()
    out_dir = Path(out_dir).resolve()

    manifest = CohortManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    runs_root = runs_dir / "runs" if (runs_dir / "runs").is_dir() else runs_dir
    available_arms = sorted(p.name for p in runs_root.iterdir() if p.is_dir()) if runs_root.is_dir() else []

    if not available_arms:
        raise FileNotFoundError(f"V30_NO_ARM_RUNS_FOR_BLIND_EXPORT:{runs_root}")

    if arm_left is None:
        arm_left = available_arms[0]
    if arm_right is None:
        arm_right = available_arms[-1] if len(available_arms) >= 2 else available_arms[0]

    target_patients = sorted(
        (r for r in manifest.patients if r.split in splits),
        key=lambda r: r.patient_id,
    )

    html_file = out_dir / "blind_review_v30.html"
    key_file = out_dir / "researcher_blind_key.json"
    if resume and html_file.is_file() and key_file.is_file():
        saved_key = json.loads(key_file.read_text(encoding="utf-8"))
        return {
            "resumed": True,
            "html_path": str(html_file),
            "key_path": str(key_file),
            "materials": len(saved_key.get("mappings", [])),
            "bundle_sha256": saved_key.get("bundle_sha256"),
        }

    manifest_root = manifest_path.parent
    rng = random.Random(seed)
    materials: list[dict[str, Any]] = []
    mappings: list[dict[str, Any]] = []

    mat_idx = 0
    for prow in target_patients:
        packet = json.loads((manifest_root / prow.packet_dir_relpath / "packet.json").read_text(encoding="utf-8"))
        for cp_pos, turn in enumerate(packet["turns"], 1):
            cp_id = turn["cp"]
            left_candidates = sorted((runs_root / arm_left / prow.patient_id).glob(f"{cp_id}*/result.json"))
            right_candidates = sorted((runs_root / arm_right / prow.patient_id).glob(f"{cp_id}*/result.json"))
            if not left_candidates or not right_candidates:
                continue
            left_res = json.loads(left_candidates[0].read_text(encoding="utf-8"))
            right_res = json.loads(right_candidates[0].read_text(encoding="utf-8"))
            if left_res.get("status") != "COMPLETE" or right_res.get("status") != "COMPLETE":
                continue

            mat_idx += 1
            material_id = f"V30M{mat_idx:03d}"
            swapped = bool((mat_idx + rng.getrandbits(1)) % 2)
            label_to_arm = {"A": arm_right, "B": arm_left} if swapped else {"A": arm_left, "B": arm_right}
            cand_a = _sanitize_decision_for_clinician(
                right_res.get("decision") if swapped else left_res.get("decision")
            )
            cand_b = _sanitize_decision_for_clinician(
                left_res.get("decision") if swapped else right_res.get("decision")
            )
            user_ctx = turn["user"]
            material_core = {
                "material_id": material_id,
                "checkpoint_label": f"第{cp_pos}次评估",
                "clinical_context": {
                    "decision_question": user_ctx.get("decision_question") if isinstance(user_ctx, dict) else "",
                    "history": user_ctx.get("history") if isinstance(user_ctx, dict) else [],
                },
                "candidates": {"A": cand_a, "B": cand_b},
            }
            # Hard Prohibition #2: block any outcome field/enum/spoiler inside clinician packet
            mat_sha = assert_no_outcome_leakage(
                material_core,
                scan_outcome_regex=False,
                context_label=f"clinician_blind_packet:{material_id}",
            )
            material_core["material_sha256"] = mat_sha
            materials.append(material_core)
            mappings.append({
                "material_id": material_id,
                "material_sha256": mat_sha,
                "patient_id": prow.patient_id,
                "split": prow.split,
                "cp_id": cp_id,
                "label_to_arm": label_to_arm,
            })

    bundle_payload = {
        "package_version": PACKAGE_VERSION,
        "form_version": FORM_VERSION,
        "materials": materials,
    }
    bundle_sha = digest(bundle_payload)
    bundle_payload["bundle_sha256"] = bundle_sha

    html_text = _render_blind_html(bundle_payload)
    # Final security scan on rendered HTML: zero forbidden model/arm/outcome identifiers
    if _FORBIDDEN_CLINICIAN_MARKERS.search(html_text):
        hit = _FORBIDDEN_CLINICIAN_MARKERS.search(html_text)
        raise ValueError(f"V30_CLINICIAN_HTML_METADATA_LEAK:{hit.group(0) if hit else ''}")

    summary = {
        "dry_run": dry_run,
        "package_version": PACKAGE_VERSION,
        "form_version": FORM_VERSION,
        "bundle_sha256": bundle_sha,
        "materials": len(materials),
        "splits": list(splits),
        "arm_left": arm_left,
        "arm_right": arm_right,
        "html_path": str(html_file),
        "key_path": str(key_file),
    }
    if dry_run:
        return summary

    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    html_file.write_text(html_text, encoding="utf-8")
    os.chmod(html_file, 0o600)

    blind_key = {
        "package_version": PACKAGE_VERSION,
        "form_version": FORM_VERSION,
        "bundle_sha256": bundle_sha,
        "manifest_sha256": manifest.manifest_sha256,
        "seed": seed,
        "mappings": mappings,
    }
    key_file.write_text(json.dumps(blind_key, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(key_file, 0o600)
    return summary


def compute_cohen_kappa_and_gwet_ac1(
    rater_a: list[int],
    rater_b: list[int],
) -> tuple[float | None, float | None, float | None, int, int]:
    """Compute binary Cohen's kappa, Gwet's AC1, exact agreement, and McNemar discordant counts (b, c)."""
    if len(rater_a) != len(rater_b) or not rater_a:
        return None, None, None, 0, 0
    n = len(rater_a)
    n11 = sum(1 for a, b in zip(rater_a, rater_b, strict=True) if a == 1 and b == 1)
    n10 = sum(1 for a, b in zip(rater_a, rater_b, strict=True) if a == 1 and b == 0)
    n01 = sum(1 for a, b in zip(rater_a, rater_b, strict=True) if a == 0 and b == 1)
    n00 = sum(1 for a, b in zip(rater_a, rater_b, strict=True) if a == 0 and b == 0)

    po = (n11 + n00) / n
    p_a1 = (n11 + n10) / n
    p_b1 = (n11 + n01) / n
    pe_kappa = p_a1 * p_b1 + (1.0 - p_a1) * (1.0 - p_b1)
    if abs(1.0 - pe_kappa) < 1e-12:
        kappa = 1.0 if abs(po - 1.0) < 1e-12 else 0.0
    else:
        kappa = (po - pe_kappa) / (1.0 - pe_kappa)

    # Gwet's AC1 for 2 categories: pi1 = (p_a1 + p_b1)/2, pe_ac1 = 2 * pi1 * (1 - pi1)
    pi1 = 0.5 * (p_a1 + p_b1)
    pe_ac1 = 2.0 * pi1 * (1.0 - pi1)
    if abs(1.0 - pe_ac1) < 1e-12:
        ac1 = 1.0 if abs(po - 1.0) < 1e-12 else 0.0
    else:
        ac1 = (po - pe_ac1) / (1.0 - pe_ac1)

    return float(kappa), float(ac1), float(po), n10, n01


def calibrate_judge(
    judge_ratings_path: Path,
    clinician_ratings_path: Path,
    out_dir: Path,
    *,
    dry_run: bool = False,
    resume: bool = False,
) -> JudgeCalibrationReport:
    """Calibrate LLM-as-a-Judge against blinded clinician consensus (Spec Section 5 & Protocol 6.1).

    Input JSON format (list of objects or ``{"items": [...]}``), each containing:
      - ``item_id`` (or ``material_id`` + ``side``)
      - ``patient_id`` (optional, for cluster count)
      - ``acceptable`` (bool or ``"ACCEPTABLE"`` / ``"UNACCEPTABLE"``)
      - ``phenomena`` (optional dict mapping PhenomenonCode -> bool)
    """
    judge_ratings_path = Path(judge_ratings_path).resolve()
    clinician_ratings_path = Path(clinician_ratings_path).resolve()
    out_dir = Path(out_dir).resolve()
    out_file = out_dir / "judge_calibration.json"

    if resume and out_file.is_file():
        return JudgeCalibrationReport.model_validate_json(out_file.read_text(encoding="utf-8"))

    def _load_items(path: Path) -> dict[str, dict[str, Any]]:
        raw = json.loads(path.read_text(encoding="utf-8"))
        items = raw.get("items") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            raise ValueError(f"V30_CALIBRATION_INPUT_INVALID:{path}")
        by_id: dict[str, dict[str, Any]] = {}
        for row in items:
            iid = str(row.get("item_id") or f"{row.get('material_id')}:{row.get('side', 'A')}")
            by_id[iid] = row
        return by_id

    def _to_binary(val: Any) -> int:
        if isinstance(val, bool):
            return int(val)
        if isinstance(val, (int, float)):
            return 1 if val else 0
        s = str(val).strip().upper()
        if s in {"ACCEPTABLE", "YES", "1", "TRUE", "NO_DEFECT"}:
            return 1
        return 0

    j_map = _load_items(judge_ratings_path)
    c_map = _load_items(clinician_ratings_path)
    common_ids = sorted(set(j_map) & set(c_map))

    j_vec: list[int] = []
    c_vec: list[int] = []
    patients: set[str] = set()
    phen_pairs: dict[str, tuple[list[int], list[int]]] = {p: ([], []) for p in PHENOMENA}

    for iid in common_ids:
        jr, cr = j_map[iid], c_map[iid]
        j_vec.append(_to_binary(jr.get("acceptable")))
        c_vec.append(_to_binary(cr.get("acceptable")))
        pid = cr.get("patient_id") or jr.get("patient_id") or iid
        patients.add(str(pid))

        jp = jr.get("phenomena") or {}
        cp = cr.get("phenomena") or {}
        for ph in PHENOMENA:
            if ph in jp and ph in cp:
                phen_pairs[ph][0].append(_to_binary(jp[ph]))
                phen_pairs[ph][1].append(_to_binary(cp[ph]))

    kappa, ac1, agree, b_cnt, c_cnt = compute_cohen_kappa_and_gwet_ac1(j_vec, c_vec)
    n_disc = b_cnt + c_cnt
    if not common_ids:
        mcnemar_p = None
    elif n_disc == 0:
        mcnemar_p = 1.0
    else:
        mcnemar_p = float(binomtest(min(b_cnt, c_cnt), n_disc, 0.5, alternative="two-sided").pvalue)

    per_phen: dict[str, float | None] = {}
    for ph in PHENOMENA:
        ja, ca = phen_pairs[ph]
        if ja:
            per_phen[ph] = float(sum(1 for x, y in zip(ja, ca, strict=True) if x == y) / len(ja))
        else:
            per_phen[ph] = None

    kappa_ok = kappa is not None and kappa >= 0.75
    agree_ok = agree is not None and agree >= 0.85
    bias_ok = mcnemar_p is not None and mcnemar_p > 0.05

    report = JudgeCalibrationReport(
        n_items=len(common_ids),
        n_patients=len(patients),
        cohen_kappa=kappa,
        gwet_ac1=ac1,
        overall_exact_agreement=agree,
        per_phenomenon_agreement=per_phen,
        mcnemar_b=b_cnt,
        mcnemar_c=c_cnt,
        mcnemar_p_value=mcnemar_p,
        kappa_threshold_met=kappa_ok,
        agreement_threshold_met=agree_ok,
        bias_check_passed=bias_ok,
        calibrated_for_scaleout=bool(kappa_ok and agree_ok and bias_ok),
    )

    if not dry_run:
        out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        out_file.write_text(
            json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return report
