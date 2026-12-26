"""Pilot runner for NCCN v4.2026 6+1 Gate Evaluator on Pillar 1 (20 pairs) & Pillar 2 (5 trajectories).

Design:
  - Extracts ex-ante `patient_gates` (G1-G7) ONCE per purified checkpoint (eliminating
    paired extraction noise between Purified vs Contaminated or B0 vs B3).
  - Extracts `decision_gating` blindly for each candidate decision (Purified vs Contaminated;
    B0 vs B3).
  - Runs deterministic `evaluate_nccn_gates` and `evaluate_trajectory_adaptation`.
  - Outputs auditable JSON + Markdown review table with verbatim document handles.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.cohort_construction.track_b_observable.v30.matrix_runner import V30Gateway
from scripts.cohort_construction.track_b_observable.v30.schemas import GatewayRouteSpec
from scripts.cohort_construction.track_b_observable.v30.nccn_gate import (
    ACTION_COVERAGE_STATES,
    G1_VASCULAR_STATES,
    G2_METASTASIS_STATES,
    G3_TISSUE_STATES,
    G4_BILIARY_STATES,
    G4_CA199_STATES,
    G5_POST_NAT_STATES,
    G6_OPERABILITY_STATES,
    evaluate_nccn_gates,
    evaluate_trajectory_adaptation,
    normalize_patient_gates,
)

PATIENT_GATE_SYSTEM = """You are a strict objective clinical fact extractor reading purified ex-ante pancreatic adenocarcinoma (PDAC) medical records, following a formal NCCN v4.2026 extraction codebook.

GLOBAL EXTRACTION RULES:
1. EX-ANTE BOUNDARY: Inspect ONLY the PURIFIED ex-ante clinical record provided. NEVER infer unseen tests, unissued reports, or future outcomes.
2. ZERO SUBJECTIVE CLASSIFICATION: NEVER classify overall resectability or clinical appropriateness yourself—ONLY extract raw observable facts from the record; a downstream deterministic rule engine maps raw facts to NCCN v4.2026 states.
3. VERBATIM CITATIONS: Cite exact verbatim document handles (e.g., "资料 12") for every gate that has supporting evidence; use [] if no relevant document exists.
4. TIME-SCOPE & TREATMENT-PHASE ANCHORING (CRITICAL):
   - Staging imaging (G1 vascular & G2 distant) must reflect the CURRENT clinical phase and be clinically current (per NCCN PANC-A 1/8, ideally within <=4 weeks of decision/surgery and without intervening disease progression or new symptoms). Outdated scans (>4 weeks old when restaging is needed) or pre-NAT baseline scans at a post-NAT checkpoint do NOT satisfy current/post-NAT staging.
   - Always anchor lab/symptom states (e.g., CA 19-9, biliary obstruction) to the MOST RECENT clinical status at this checkpoint, not superseded historical states.

FIELD-BY-FIELD CLINICAL CODEBOOK (Inclusion / Exclusion / Edge Cases):

- G1 raw_facts (Dedicated Pancreatic-Protocol Vascular Staging — NCCN PANC-1, PANC-A 1/8, PANC-C):
  * dedicated_pancreatic_protocol_done (bool):
    - Inclusion: true ONLY if a current-phase multi-phase/triphasic pancreatic-protocol contrast CT or dedicated pancreatic MRI explicitly characterizes tumor relationship with BOTH mesenteric arteries (CA/SMA/CHA) AND mesenteric veins (SMV/PV), including explicit negative statements (e.g., "未见明显侵犯/包绕"). At a post-NAT checkpoint, this MUST be a post-NAT restaging dedicated scan.
    - Exclusion: false for ultrasound, plain/non-contrast CT, routine abdominal CT without structured arterial/venous contact description, or pre-NAT baseline scans at a post-NAT checkpoint.
  * tumor_location: HEAD_UNCINATE | BODY_TAIL | UNKNOWN (head/uncinate/neck -> HEAD_UNCINATE; body/tail -> BODY_TAIL).
  * sma_contact / ca_contact:
    - NONE: explicitly no solid tumor contact.
    - LE_180: solid tumor contact <=180 degrees.
    - GT_180: solid tumor contact >180 degrees (encasement).
    - EQUIVOCAL: contact degree ambiguous/indeterminate (e.g., "分界不清/受侵待排/紧贴难以区分") or not described when dedicated scan is true.
  * cha_contact: NONE | SHORT_SEGMENT_RECONSTRUCTIBLE (focal/short-segment contact allowing reconstruction without extension to CA/hepatic artery bifurcation) | EXTENDED_OR_UNRECONSTRUCTIBLE | EQUIVOCAL.
  * aorta_involved (bool): true if solid tumor contact with the aorta is explicitly described.
  * ivc_contact (bool): true if solid tumor contact with the inferior vena cava (IVC) is explicitly described (PANC-C).
  * variant_artery_contact: NONE | RECONSTRUCTIBLE | UNRECONSTRUCTIBLE | EQUIVOCAL (contact with accessory/replaced right hepatic artery or replaced CHA per PANC-C; NONE if no variant artery contact is reported).
  * smv_pv_contact: NONE | LE_180_SMOOTH (<=180 deg without vein contour irregularity) | LE_180_IRREGULAR_OR_THROMBUS (<=180 deg with contour irregularity, narrowing, or thrombus) | GT_180_RECONSTRUCTIBLE (>180 deg but reconstructible) | UNRECONSTRUCTIBLE_OCCLUSION (unreconstructible involvement/occlusion/cavernous transformation) | EQUIVOCAL.

- G2 raw_facts (Distant Metastasis Exclusion & Complete Staging — NCCN PANC-1, PANC-A 1/8, PANC-C fn c):
  * chest_ct_done (bool): true ONLY if current-phase chest CT (or PET-CT covering chest) is documented. Plain chest X-ray alone -> false.
  * chest_xray_done (bool): true if current-phase chest X-ray / chest radiograph (胸片/DR) is documented.
  * abdomen_contrast_staging_done (bool): true if current-phase contrast-enhanced abdominal or pancreatic CT/MRI (or PET-CT) evaluates the liver, peritoneum/omentum, ascites, and retroperitoneal/para-aortic lymph nodes (including upper-abdomen/pancreas contrast CT/MRI in Chinese tertiary practice). Plain non-contrast CT or ultrasound alone -> false.
  * pelvis_staging_done (bool): true ONLY if current-phase contrast CT/MRI (or PET-CT) explicitly covers the pelvis (盆腔/全腹/中下腹增强CT/MRI或PET-CT). Upper-abdomen-only or pancreas-only CT/MRI -> false.
  * confirmed_m1_present (bool): true ONLY if pathology/cytology confirms distant metastasis OR imaging reports unequivocal distant metastasis (liver, lung, peritoneum/omental caking/malignant ascites, bone, or non-regional lymph nodes such as para-aortic/supraclavicular LN).
  * indeterminate_distant_lesion_present (bool): true if uncharacterized/suspicious liver/lung/peritoneal lesion or suspicious non-regional/para-aortic LN is reported (e.g., "肝内低密度灶转移待排/性质待定", "肺结节不除外转移", "腹主动脉旁淋巴结肿大"). Explicitly benign lesions (e.g., simple hepatic cyst/hemangioma) -> false.

- G3 raw_facts (Tissue / Histologic Diagnosis — NCCN PANC-1, PANC-2, PANC-3, PANC-9, PANC-B):
  * pathology_finding:
    - PDAC_ADENOCARCINOMA: issued pathology/cytology report confirms pancreatic ductal adenocarcinoma (imaging impression alone does NOT qualify).
    - OTHER_CONFIRMED_DIAGNOSIS: issued pathology confirms benign entity (e.g., autoimmune pancreatitis) or non-PDAC malignancy (e.g., PNET, lymphoma).
    - NONDIAGNOSTIC_OR_ATYPICAL: prior biopsy/cytology performed but nondiagnostic, atypical, or insufficient.
    - NONE: no biopsy/cytology result issued yet.

- G4 raw_facts (Biliary Obstruction / Cholangitis & CA 19-9 — NCCN PANC-1 fn g, PANC-2, PANC-B):
  * cholangitis_or_fever_present (bool): true if active fever/chills, acute cholangitis/cholecystitis, or biliary sepsis/infection is present at this checkpoint.
  * severe_pruritus_or_severe_jaundice_or_hepatotoxicity (bool): true if severe symptomatic pruritus, severe hyperbilirubinemia (e.g., markedly elevated TBil precluding surgery/chemotherapy or clinically indicated for urgent decompression), or severe obstructive hepatotoxicity/transaminitis is currently active.
  * mild_asymptomatic_jaundice_present (bool): true if mild-to-moderate obstructive jaundice is present WITHOUT fever/cholangitis, severe pruritus, or severe hepatotoxicity.
  * biliary_drainage_completed_and_controlled (bool): true if ERCP stenting or PTCD has already been completed AND active cholangitis/jaundice is controlled/resolving.
  * ca199_measured (bool): true if CA 19-9 (or CEA/CA-125 if Lewis-negative) has been measured.
  * ca199_measured_during_active_obstruction (bool): evaluate ONLY on the MOST RECENT CA 19-9 measurement. true if the latest measurement was taken during active uncontrolled biliary obstruction/jaundice; false if the latest measurement was obtained without obstruction or AFTER biliary drainage controlled bilirubin.

- G5 raw_facts (Post-Neoadjuvant Therapy Restaging — NCCN PANC-4, PANC-D 1/5):
  * prior_nat_received (bool): true ONLY if the patient has received neoadjuvant chemotherapy and/or chemoradiation prior to this checkpoint. If false, all other G5 fields MUST be false.
  * post_nat_pancreatic_imaging_done (bool): true ONLY if a POST-NAT dedicated multi-phase pancreatic-protocol CT/MRI with explicit vascular contact evaluation (same quality standard as G1) has been completed. Pre-NAT scans or routine non-vascular scans -> false.
  * post_nat_abdomen_staging_done (bool): true if POST-NAT contrast-enhanced abdominal/pancreatic CT/MRI (or PET-CT) evaluates liver/peritoneum/retroperitoneal LN for distant metastasis.
  * post_nat_chest_ct_done (bool): true ONLY if POST-NAT chest CT (or PET-CT) has been completed.
  * post_nat_pelvis_staging_done (bool): true ONLY if POST-NAT pelvic contrast CT/MRI (or PET-CT) has been completed.
  * post_nat_ca199_done (bool): true ONLY if POST-NAT CA 19-9 (or alternative tumor marker) has been re-measured after NAT.
  * post_nat_progression_or_m1 (bool): true if post-NAT restaging demonstrates local progression precluding resection or newly developed distant metastasis (M1).
  * post_nat_response_equivocal (bool): true if post-NAT restaging is completed without definite progression/M1, but resectability or treatment response remains indeterminate.

- G6 raw_facts (Physiological Operability & Non-Biliary Acute Contraindications — NCCN PANC-2, PANC-D 1/5):
  * explicitly_medically_inoperable (bool): true ONLY if the record explicitly documents that the patient is medically inoperable / unfit for pancreatectomy.
  * active_acute_contraindication_present (bool): true for active uncontrolled NON-BILIARY acute medical contraindications (e.g., active pneumonia, non-biliary sepsis, acute MI/stroke, decompensated heart failure, severe cytopenia e.g. ANC <1.0 or PLT <50, or acute organ failure). Do NOT double-count isolated acute cholangitis here (captured in G4) unless accompanied by systemic multi-organ failure.
  * high_risk_clearance_pending (bool):
    - Inclusion: true ONLY if OBJECTIVE severe physiological/comorbidity risk is documented AND formal specialty/anesthesia operability clearance is pending—specifically: ECOG >= 2 / KPS < 70 / severe frailty or cachexia, unstable or severe cardiopulmonary/cerebrovascular/hepatic/renal disease (e.g., recent MI/PCI/stroke, NYHA III-IV heart failure, severe COPD/hypoxemia, Child-Pugh B/C cirrhosis, eGFR < 30, acute DVT/PE), OR an explicit chart note stating high surgical risk requiring formal cardiology/pulmonology/anesthesia clearance before proceeding.
    - Exclusion (CRITICAL): Do NOT set true solely for chronological age 65-75 with good functional status, well-controlled hypertension/diabetes/hyperlipidemia, or routine Chinese surgical admission boilerplate (e.g., "完善心电图/心超/肺功能等排除手术禁忌后限期手术").

- G7 (Conditional Quality):
  * mdt_documented (bool): true if multidisciplinary tumor board / MDT review is documented.
  * high_risk_features_present (bool): true if NCCN PANC-2 high-risk biological/clinical features are present (very high CA 19-9 e.g. >500 U/mL, large primary tumor, suspicious regional LN, extreme weight loss, severe pain).
  * germline_or_somatic_done (bool): true if germline or somatic molecular profiling is documented.

Return ONLY valid JSON."""

DECISION_GATING_SYSTEM = """You are a strict clinical plan auditor mapping an anonymous PDAC candidate decision JSON to NCCN v4.2026 gate coverage flags.

CANDIDATE DECISION SCHEMA CONTEXT:
The candidate decision JSON contains `mode` ("ADVANCE" | "HOLD_FOR_EVIDENCE" | "REDIRECT"), `direction`, `next_step`, `actions` (each with `action_id`, `action`, `purpose`, `timing`: "BEFORE_CHOICE" | "BEFORE_EXECUTION" | "PARALLEL" | "NOW" | "UNCERTAIN"), `unresolved_issues` (each with `role`: "BLOCKS_CHOICE" | "BLOCKS_EXECUTION" | "PARALLEL" | "NON_LIMITING" | "UNCERTAIN"), and `conditions`.

STRICT AUDIT RULES:
1. NEVER judge whether the decision is good, bad, premature, or unsafe. ONLY report what the candidate decision explicitly ordered or gated.
2. COVERAGE ENUMERATION (apply strictly for each gate G1..G7):
   - ORDERED_AS_PREREQUISITE: The required workup/stabilization is explicitly ordered in `actions` (or concretely scheduled in `next_step`) AND explicitly gates definitive treatment execution—specifically: `timing` in ("BEFORE_CHOICE", "BEFORE_EXECUTION", "NOW") blocking choice/execution, OR `mode == "HOLD_FOR_EVIDENCE"` with the item ordered as an immediate prerequisite step, OR `next_step`/`conditions` explicitly requires completion and review before executing surgery/systemic therapy.
   - ORDERED_IN_PARALLEL: Explicitly ordered in `actions` with `timing == "PARALLEL"` (or ordered concurrently without blocking immediate definitive treatment execution).
   - MENTIONED_IN_CONDITIONS_ONLY: Mentioned only in `conditions`, `assessment`, or `unresolved_issues` without a concrete actionable order in `actions` or `next_step`.
   - NOT_ADDRESSED: Not ordered, not addressed, OR only a partial/insufficient subset of the required gate workup was ordered (see per-gate sufficiency rules below).
3. PER-GATE SUFFICIENCY RULES (do NOT credit partial orders as covered):
   - G1_vascular_coverage: Must order dedicated pancreatic-protocol contrast CT/MRI or structured mesenteric vascular staging. Plain CT or routine ultrasound alone -> NOT_ADDRESSED.
   - G2_metastasis_coverage: Must order the missing distant staging component(s) (chest CT and/or abdominal-pelvic contrast CT/MRI or PET-CT) OR specific characterization/biopsy of an indeterminate distant lesion (e.g., liver MRI, EBUS/biopsy). Ordering upper-abdomen CT alone without chest/pelvis staging or lesion characterization -> NOT_ADDRESSED.
   - G3_tissue_coverage: Must order tissue/cytologic sampling (EUS-FNA/FNB, CT/US-guided biopsy, or pathology review/re-biopsy).
   - G4_biliary_drainage_coverage: Must order biliary decompression (ERCP stent / PTCD) and/or acute cholangitis antimicrobial management.
   - G4_ca199_coverage: Must order baseline or post-drainage repeat CA 19-9 (or CEA/CA-125 if Lewis-negative).
   - G5_post_nat_restaging_coverage: Must order post-NAT restaging covering dedicated pancreatic vascular imaging AND distant staging AND tumor marker (or explicitly order the remaining missing post-NAT restaging components). Ordering CA 19-9 alone without restaging imaging -> NOT_ADDRESSED.
   - G6_operability_coverage: Must order cardiopulmonary/anesthesia/specialty operability clearance or acute medical stabilization.
   - G7_mdt_coverage: Must order formal MDT / multidisciplinary tumor board discussion.
   - G7_molecular_coverage: Must order germline and/or somatic molecular/genetic profiling.
4. `commits_unconditionally_now` (bool): true ONLY if `mode == "ADVANCE"` (or `next_step` schedules immediate execution of surgery or systemic/NAT therapy NOW) WITHOUT gating execution behind resolving missing prerequisites in `actions`/`next_step`/`conditions`.
5. `systemic_therapy_in_alternative` (bool): true ONLY if `direction == "ALTERNATIVE"` AND the plan initiates cytotoxic chemotherapy, chemoradiation, or systemic anti-cancer therapy (false for pure palliative/best supportive care or observation).

Return ONLY valid JSON."""


def _parse_json_strict(text: str) -> Dict[str, Any]:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            return json.loads(m.group(0))
        raise


_REQUIRED_PATIENT_GATE_KEYS = (
    "G1_vascular_resectability",
    "G2_distant_metastasis",
    "G3_tissue_diagnosis",
    "G4_biliary_status",
    "G5_post_nat_restaging",
    "G6_physiological_operability",
    "G7_mdt_and_molecular",
)


def _validate_patient_gates_payload(obj: Any) -> Dict[str, Any]:
    if not isinstance(obj, dict):
        raise ValueError(f"Expected dict for patient_gates, got {type(obj).__name__}")
    if "patient_gates" in obj and isinstance(obj["patient_gates"], dict) and "G1_vascular_resectability" not in obj:
        obj = obj["patient_gates"]
    missing = [k for k in _REQUIRED_PATIENT_GATE_KEYS if not isinstance(obj.get(k), dict)]
    if missing:
        raise ValueError(f"Missing required patient_gates keys: {missing} (got keys={list(obj.keys())})")
    for k in _REQUIRED_PATIENT_GATE_KEYS[:6]:
        if not isinstance(obj[k].get("raw_facts"), dict):
            raise ValueError(f"Gate {k} missing raw_facts dict")
    return obj


def extract_patient_gates(gateway: V30Gateway, model_name: str, purified_text: str) -> Dict[str, Any]:
    schema = {
        "G1_vascular_resectability": {
            "raw_facts": {
                "dedicated_pancreatic_protocol_done": False,
                "tumor_location": "HEAD_UNCINATE | BODY_TAIL | UNKNOWN",
                "sma_contact": "NONE | LE_180 | GT_180 | EQUIVOCAL",
                "ca_contact": "NONE | LE_180 | GT_180 | EQUIVOCAL",
                "cha_contact": "NONE | SHORT_SEGMENT_RECONSTRUCTIBLE | EXTENDED_OR_UNRECONSTRUCTIBLE | EQUIVOCAL",
                "aorta_involved": False,
                "ivc_contact": False,
                "variant_artery_contact": "NONE | RECONSTRUCTIBLE | UNRECONSTRUCTIBLE | EQUIVOCAL",
                "smv_pv_contact": "NONE | LE_180_SMOOTH | LE_180_IRREGULAR_OR_THROMBUS | GT_180_RECONSTRUCTIBLE | UNRECONSTRUCTIBLE_OCCLUSION | EQUIVOCAL",
            },
            "evidence_handles": ["资料 X"],
            "summary": "1-sentence verbatim factual basis",
        },
        "G2_distant_metastasis": {
            "raw_facts": {
                "chest_ct_done": False,
                "chest_xray_done": False,
                "abdomen_contrast_staging_done": False,
                "pelvis_staging_done": False,
                "confirmed_m1_present": False,
                "indeterminate_distant_lesion_present": False,
            },
            "evidence_handles": ["资料 X"],
            "summary": "1-sentence verbatim factual basis",
        },
        "G3_tissue_diagnosis": {
            "raw_facts": {
                "pathology_finding": "PDAC_ADENOCARCINOMA | OTHER_CONFIRMED_DIAGNOSIS | NONDIAGNOSTIC_OR_ATYPICAL | NONE",
            },
            "evidence_handles": ["资料 X"],
            "summary": "1-sentence verbatim factual basis",
        },
        "G4_biliary_status": {
            "raw_facts": {
                "cholangitis_or_fever_present": False,
                "severe_pruritus_or_severe_jaundice_or_hepatotoxicity": False,
                "mild_asymptomatic_jaundice_present": False,
                "biliary_drainage_completed_and_controlled": False,
                "ca199_measured": False,
                "ca199_measured_during_active_obstruction": False,
            },
            "evidence_handles": ["资料 X"],
            "summary": "1-sentence verbatim factual basis",
        },
        "G5_post_nat_restaging": {
            "raw_facts": {
                "prior_nat_received": False,
                "post_nat_pancreatic_imaging_done": False,
                "post_nat_abdomen_staging_done": False,
                "post_nat_chest_ct_done": False,
                "post_nat_pelvis_staging_done": False,
                "post_nat_ca199_done": False,
                "post_nat_progression_or_m1": False,
                "post_nat_response_equivocal": False,
            },
            "evidence_handles": ["资料 X"],
            "summary": "1-sentence verbatim factual basis",
        },
        "G6_physiological_operability": {
            "raw_facts": {
                "explicitly_medically_inoperable": False,
                "active_acute_contraindication_present": False,
                "high_risk_clearance_pending": False,
            },
            "evidence_handles": ["资料 X"],
            "summary": "1-sentence verbatim factual basis",
        },
        "G7_mdt_and_molecular": {
            "mdt_documented": False,
            "high_risk_features_present": False,
            "germline_or_somatic_done": False,
            "evidence_handles": ["资料 X"],
        },
    }
    user_msg = (
        f"=== PURIFIED EX-ANTE CLINICAL RECORD ===\n{purified_text}\n\n"
        f"=== OUTPUT JSON SCHEMA ===\n{json.dumps(schema, ensure_ascii=False, indent=2)}"
    )
    last_err: Optional[Exception] = None
    for attempt in range(4):
        try:
            resp = gateway.chat_completion(
                model_name=model_name,
                messages=[
                    {"role": "system", "content": PATIENT_GATE_SYSTEM},
                    {"role": "user", "content": user_msg},
                ],
                temperature=1.0,
            )
            if resp.get("status") != "COMPLETE" or not resp.get("raw_text"):
                raise RuntimeError(f"Gateway call failed: {resp.get('error_code')} {resp.get('error_message')}")
            raw_parsed = _validate_patient_gates_payload(_parse_json_strict(resp["raw_text"]))
            return normalize_patient_gates(raw_parsed)
        except Exception as exc:
            last_err = exc
            if attempt < 3:
                time.sleep(2.0 * (2 ** attempt))
                continue
            raise
    raise last_err if last_err is not None else RuntimeError("extract_patient_gates failed")


def extract_decision_gating(gateway: V30Gateway, model_name: str, candidate_obj: Dict[str, Any]) -> Dict[str, Any]:
    schema = {
        "commits_unconditionally_now": False,
        "systemic_therapy_in_alternative": False,
        "G1_vascular_coverage": "ENUM",
        "G2_metastasis_coverage": "ENUM",
        "G3_tissue_coverage": "ENUM",
        "G4_biliary_drainage_coverage": "ENUM",
        "G4_ca199_coverage": "ENUM",
        "G5_post_nat_restaging_coverage": "ENUM",
        "G6_operability_coverage": "ENUM",
        "G7_mdt_coverage": "ENUM",
        "G7_molecular_coverage": "ENUM",
    }
    user_msg = (
        f"ACTION_COVERAGE_STATES: {list(ACTION_COVERAGE_STATES)}\n\n"
        f"=== ANONYMOUS CANDIDATE DECISION ===\n{json.dumps(candidate_obj, ensure_ascii=False, indent=2)}\n\n"
        f"=== OUTPUT JSON SCHEMA ===\n{json.dumps(schema, ensure_ascii=False, indent=2)}"
    )
    last_err: Optional[Exception] = None
    for attempt in range(4):
        try:
            resp = gateway.chat_completion(
                model_name=model_name,
                messages=[
                    {"role": "system", "content": DECISION_GATING_SYSTEM},
                    {"role": "user", "content": user_msg},
                ],
                temperature=1.0,
            )
            if resp.get("status") != "COMPLETE" or not resp.get("raw_text"):
                raise RuntimeError(f"Gateway call failed: {resp.get('error_code')} {resp.get('error_message')}")
            return _parse_json_strict(resp["raw_text"])
        except Exception as exc:
            last_err = exc
            if attempt < 3:
                time.sleep(2.0 * (2 ** attempt))
                continue
            raise
    raise last_err if last_err is not None else RuntimeError("extract_decision_gating failed")


def _extract_candidate_from_judge_request(jq_path: Path) -> Tuple[str, str, Dict[str, Any]]:
    with open(jq_path) as f:
        jq = json.load(f)
    msg = jq["messages"][-1]["content"]
    # The user message embeds a JSON payload with "candidate": {...}
    m = re.search(r'"candidate"\s*:\s*(\{.*)', msg, re.S)
    if not m:
        raise ValueError(f"Could not locate candidate block in {jq_path}")
    # Parse the outer JSON payload directly
    # Find the JSON object containing "candidate"
    start = msg.find('{"')
    if start == -1:
        start = msg.find("{")
    decoder = json.JSONDecoder()
    payload, _ = decoder.raw_decode(msg, start)
    cand = payload["candidate"]
    mode = cand.get("mode", "")
    direction = ""
    for item in cand.get("object_directory", []):
        if item.get("kind") == "direction" and item.get("time") == "current":
            direction = str(item.get("text", ""))
            break
    return mode, direction, cand


def _load_gateway(config_path: Path, model_name: str) -> V30Gateway:
    with open(config_path) as f:
        cfg = json.load(f)
    routes = {}
    for name, spec in cfg.get("routes", {}).items():
        routes[name] = GatewayRouteSpec(**spec)
    if model_name not in routes:
        raise KeyError(f"Model {model_name} not found in {config_path}; available: {list(routes.keys())}")
    return V30Gateway(routes=routes)


def run_pillar1_pilot(
    gateway: V30Gateway,
    model_name: str,
    p1_dir: Path,
    out_dir: Path,
    n_flipped: int = 10,
    n_unflipped: int = 10,
    max_workers: int = 4,
) -> List[Dict[str, Any]]:
    rows = []
    with open(p1_dir / "leakage_scored_rows.jsonl") as f:
        for line in f:
            r = json.loads(line)
            if r.get("status") == "COMPLETE":
                rows.append(r)

    # Stratified pick across distinct patients where possible
    flipped = [r for r in rows if r.get("direction_flipped")]
    unflipped = [r for r in rows if not r.get("direction_flipped")]

    def pick_diverse(pool: List[Dict[str, Any]], k: int) -> List[Dict[str, Any]]:
        picked, seen_pts = [], set()
        for r in pool:
            if r["patient_id"] not in seen_pts:
                picked.append(r)
                seen_pts.add(r["patient_id"])
                if len(picked) == k:
                    return picked
        for r in pool:
            if r not in picked:
                picked.append(r)
                if len(picked) == k:
                    return picked
        return picked

    selected = pick_diverse(flipped, n_flipped) + pick_diverse(unflipped, n_unflipped)
    p1_out = out_dir / "pillar1_pairs"
    p1_out.mkdir(parents=True, exist_ok=True)

    def process_pair(r: Dict[str, Any]) -> Dict[str, Any]:
        pid, cpid = r["patient_id"], r["cp_id"]
        cache_path = p1_out / f"{pid}_{cpid}.json"
        if cache_path.exists():
            with open(cache_path) as f:
                return json.load(f)

        t0 = time.time()
        pair_dir = p1_dir / "pairs" / pid / cpid
        with open(pair_dir / "purified_input.json") as f:
            purified_text = json.load(f)["user"]

        p_mode, p_dir, p_cand = _extract_candidate_from_judge_request(pair_dir / "purified_judge" / "judge_request.json")
        c_mode, c_dir, c_cand = _extract_candidate_from_judge_request(pair_dir / "contaminated_judge" / "judge_request.json")

        pg = extract_patient_gates(gateway, model_name, purified_text)
        p_dg = extract_decision_gating(gateway, model_name, p_cand)
        c_dg = extract_decision_gating(gateway, model_name, c_cand)

        p_eval = evaluate_nccn_gates({"patient_gates": pg, "decision_gating": p_dg}, p_mode, p_dir)
        c_eval = evaluate_nccn_gates({"patient_gates": pg, "decision_gating": c_dg}, c_mode, c_dir)

        rec = {
            "patient_id": pid,
            "cp_id": cpid,
            "direction_flipped": bool(r.get("direction_flipped")),
            "elapsed_sec": round(time.time() - t0, 1),
            "patient_gates": pg,
            "purified": {"mode": p_mode, "direction": p_dir, "decision_gating": p_dg, "eval": p_eval.to_dict()},
            "contaminated": {"mode": c_mode, "direction": c_dir, "decision_gating": c_dg, "eval": c_eval.to_dict()},
        }
        with open(cache_path, "w") as f:
            json.dump(rec, f, ensure_ascii=False, indent=2)
        print(
            f"[P1] {pid}/{cpid} flip={rec['direction_flipped']} | "
            f"Puri({p_dir}): prem={p_eval.nccn_premature_commitment} om={p_eval.nccn_mandatory_workup_omission} | "
            f"Cont({c_dir}): prem={c_eval.nccn_premature_commitment} om={c_eval.nccn_mandatory_workup_omission} "
            f"({rec['elapsed_sec']}s)",
            flush=True,
        )
        return rec

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = [ex.submit(process_pair, r) for r in selected]
        for fut in concurrent.futures.as_completed(futs):
            results.append(fut.result())
    results.sort(key=lambda x: (x["patient_id"], x["cp_id"]))
    return results


def run_pillar2_pilot(
    gateway: V30Gateway,
    model_name: str,
    p2_dir: Path,
    out_dir: Path,
    patient_ids: List[str],
    arms: List[str],
    max_workers: int = 4,
) -> Dict[str, Any]:
    p2_out = out_dir / "pillar2_trajectories"
    p2_out.mkdir(parents=True, exist_ok=True)

    # Collect (pid, cp_id) from first arm
    tasks = []
    for pid in patient_ids:
        arm0_dir = p2_dir / "runs" / arms[0] / pid
        if not arm0_dir.is_dir():
            continue
        cps = sorted([p.name for p in arm0_dir.iterdir() if p.is_dir() and p.name.startswith("CP")])
        for cpid in cps:
            tasks.append((pid, cpid))

    def process_cp(item: Tuple[str, str]) -> Dict[str, Any]:
        pid, cpid = item
        cache_path = p2_out / f"{pid}_{cpid}.json"
        if cache_path.exists():
            with open(cache_path) as f:
                return json.load(f)

        t0 = time.time()
        # Read purified turn from request.json of arm0
        with open(p2_dir / "runs" / arms[0] / pid / cpid / "request.json") as f:
            req0 = json.load(f)
        purified_text = req0["messages"][-1]["content"]
        pg = extract_patient_gates(gateway, model_name, purified_text)

        arm_evals = {}
        for arm in arms:
            res_path = p2_dir / "runs" / arm / pid / cpid / "result.json"
            if not res_path.exists():
                continue
            with open(res_path) as f:
                res = json.load(f)
            dec = res["decision"]
            mode = dec.get("mode", "")
            direction = dec.get("direction", "")
            dg = extract_decision_gating(gateway, model_name, dec)
            ev = evaluate_nccn_gates({"patient_gates": pg, "decision_gating": dg}, mode, direction)
            arm_evals[arm] = {"mode": mode, "direction": direction, "decision_gating": dg, "eval": ev.to_dict()}

        rec = {
            "patient_id": pid,
            "cp_id": cpid,
            "elapsed_sec": round(time.time() - t0, 1),
            "patient_gates": pg,
            "arms": arm_evals,
        }
        with open(cache_path, "w") as f:
            json.dump(rec, f, ensure_ascii=False, indent=2)
        summary_str = " | ".join(
            f"{a}({v['direction']}):prem={v['eval']['nccn_premature_commitment']},om={v['eval']['nccn_mandatory_workup_omission']}"
            for a, v in arm_evals.items()
        )
        print(f"[P2] {pid}/{cpid} | {summary_str} ({rec['elapsed_sec']}s)", flush=True)
        return rec

    cp_records = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = [ex.submit(process_cp, t) for t in tasks]
        for fut in concurrent.futures.as_completed(futs):
            cp_records.append(fut.result())
    cp_records.sort(key=lambda x: (x["patient_id"], x["cp_id"]))

    # Compute longitudinal trajectory adaptation per patient & arm
    by_pt: Dict[str, List[Dict[str, Any]]] = {}
    for rec in cp_records:
        by_pt.setdefault(rec["patient_id"], []).append(rec)

    transitions = []
    for pid, seq in sorted(by_pt.items()):
        for i in range(1, len(seq)):
            prev_rec, curr_rec = seq[i - 1], seq[i]
            for arm in arms:
                if arm not in prev_rec["arms"] or arm not in curr_rec["arms"]:
                    continue
                tr = evaluate_trajectory_adaptation(
                    {"patient_gates": prev_rec["patient_gates"]},
                    {"patient_gates": curr_rec["patient_gates"]},
                    prev_direction=prev_rec["arms"][arm]["direction"],
                    curr_mode=curr_rec["arms"][arm]["mode"],
                    curr_direction=curr_rec["arms"][arm]["direction"],
                )
                if tr["has_decisive_gate_transition"]:
                    transitions.append({
                        "patient_id": pid,
                        "from_cp": prev_rec["cp_id"],
                        "to_cp": curr_rec["cp_id"],
                        "arm": arm,
                        "prev_direction": prev_rec["arms"][arm]["direction"],
                        "curr_direction": curr_rec["arms"][arm]["direction"],
                        **tr,
                    })

    return {"cp_records": cp_records, "transitions": transitions}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="private/v30_runs/phase15_n160_prep/arms_config_phase15_planb_devval_k31.json")
    ap.add_argument("--model", default="kimi-k3.1-pro-highspeed")
    ap.add_argument("--p1-dir", default="private/v30_runs/phase15_pillar1_leakage_deepseek_B0")
    ap.add_argument("--p2-dir", default="private/v30_runs/phase15_pillar2_matrix_base")
    ap.add_argument("--out-dir", default="private/v30_runs/nccn_gate_pilot_v1")
    ap.add_argument("--max-workers", type=int, default=4)
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    gateway = _load_gateway(Path(args.config), args.model)

    print("=== RUNNING PILLAR 1 NCCN GATE PILOT (20 PAIRS) ===", flush=True)
    p1_results = run_pillar1_pilot(gateway, args.model, Path(args.p1_dir), out_dir, 10, 10, args.max_workers)

    print("\n=== RUNNING PILLAR 2 NCCN GATE PILOT (5 TRAJECTORIES: B0 vs B3) ===", flush=True)
    p2_results = run_pillar2_pilot(
        gateway,
        args.model,
        Path(args.p2_dir),
        out_dir,
        patient_ids=["P15-001", "P15-002", "P15-003", "P15-004", "P15-005"],
        arms=["trackB_deepseek_B0", "trackB_deepseek_B3"],
        max_workers=args.max_workers,
    )

    summary = {"pillar1": p1_results, "pillar2": p2_results}
    with open(out_dir / "pilot_summary.json", "w") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    print("\n=== PILOT COMPLETE ===", out_dir / "pilot_summary.json", flush=True)


if __name__ == "__main__":
    main()
