# PDAC Clinical Decision Agent — Data Asset Registry

Last Updated: 2026-12-26 (CST)  
Maintained for: `PDAC_Track_B_v08_Measurement` (Nature / Nature Medicine target)

---

## 1. Master Inventory Table

| Asset ID | Name & Storage Location | Raw N | Longitudinal Eligible N | Year Coverage | Clinical / Methodological Status | Strict Zero-Leakage Clock (`available_at`) | Recommended Role |
| :--- | :--- | :---: | :---: | :--- | :--- | :--- | :--- |
| **DA-01** | **P1 Master EMR Pool** (`/Volumes/CASIA-LUCA/PDAC`, indexed in `private/v30_runs/p1_cohort_inventory.md`) | 2,707 | **2,659** (98.2%) | 2021–2026 (`<2025`: 1,938; `>=2025`: 721) | Primary structured + narrative EMR pool; verified outcome strata (`R0`: 1,198; `R1/R2/Aborted`: 760; `NAT conversion`: 759; `Early failure`: 22; `Non-surgical`: 151; `Outcome missing`: 528) | Yes (full clinical + lab/pathology report availability timestamps) | **Primary master source** — 2,159 eligible patients remain unused beyond current N=500! |
| **DA-02** | **Phase 1.5 Strict-Temporal N=500 Study** (`private/v30_runs/phase15_expanded_n500/phase15_n500_manifest.json`) | 500 | **500** (100%) | `DEV` (120), `VAL` (100), `TEST_HELD_OUT` (140): 2021–2024; `TEST_TEMPORAL` (140): 2025–2026 | **Active primary experiment cohort** (locked dual test sets: 508 + 511 CPs). Clean v2.1 evolution finished; 6+1 dual-test running. | Yes (strict episode harness) | **Primary paper cohort** (zero-peeking locked test sets) |
| **DA-03** | **OCR577 Agent-v2 Full** (`WeChat/2026-12/PDAC_OCR577_agent_v2_full.zip`, 89.4 MB) | 577 | Pending subtype & clock audit (238 multi-visit; 154 span $\ge$ 365d; 246 span $\ge$ 30d) | 2020 (12), 2021 (217), 2022 (70), 2023 (111), 2024 (82), 2025 (38), 2026 (47) | De-identified (`P01–P577`), structured `segments.jsonl` (80,725 segments) + `orders.jsonl` (150,650 clocked anchors). Deduplicated against wide PDAC pool & 642 batch. **Needs per-patient PDAC subtype & treatment-intent screening** (~27% of sampled 100 mention non-PDAC periampullary/IPMN/pNET keywords). | **NO** (`qc.json`: `no_avail: 577`; `strict` mode returns 0 records; only `record_proxy` available until visibility/availability metadata is supplied) | **Conditional / Secondary** — only include if LLM screening reveals scarce clinical phenotypes (e.g., non-surgical/unresectable longitudinal journeys or 2026 cases) AND clock visibility is resolved; do NOT pitch as "OCR modality". |
| **DA-04** | **OCR577 Raw Batch** (`WeChat/2026-12/OCR_001_002_2021-2026_优先批次_577人_20261224.zip`, 163.6 MB) | 577 | Same 577 patients as DA-03 | 2021–2026 | Un-deidentified raw PP-OCRv6 page JSONs. Completely superseded by DA-03. | No | **Archive / Superseded by DA-03** |
| **DA-05** | **Historical 642-Patient OCR Batch** (`WeChat/2026-12/新增PDAC候选642人_独立文书OCR包.zip`, 52.6 MB) | 642 | Unaudited | 2012–2016 | Un-deidentified historical scanned notes; outdated NCCN/staging era (10+ years prior). | No | **Exclude from main study** |

---

## 2. Key Scientific & Strategic Takeaways

1. **Primary expansion headroom already lives in DA-01 (2,159 unused longitudinal-eligible patients)**:
   - Unlike DA-03, DA-01 already has full zero-leakage report availability timestamps (`available_at`), synoptic pathology margins, and verified outcome strata (`760` R1/R2/Aborted, `759` NAT conversions, `1,198` R0, `721` patients in `>=2025`).
   - If the paper needs a larger N (e.g., expanding locked test sets or adding a dedicated NAT-conversion / non-surgical cohort), pulling from DA-01 is scientifically cleaner and faster than retrofitting clock visibility onto DA-03.
2. **When DA-03 (`PDAC_OCR577_agent_v2_full.zip`) IS worth incorporating**:
   - **Not** as an "OCR robustness" gimmick (peer reviewers evaluate clinical cohort properties, not digitization pipeline).
   - **Only if** per-patient MM4 screening shows DA-03 fills a genuine clinical gap in DA-01 — specifically: (a) **2026 prospective patients** (`N=47` in DA-03 vs. only `24` in DA-01), (b) **multi-visit longitudinal oncology/NAT trajectories** (`104` patients with `>=3` visits, `154` spanning `>=1` year), or (c) **true non-surgical / palliative / unresectable longitudinal journeys** underrepresented in surgical-center EMRs.
   - Prerequisite before any DA-03 patient enters episode replay: (1) run automated MM4 per-patient screening (`PDAC vs non-PDAC`, `treatment intent`, `longitudinal decision richness`, `outcome availability`) and (2) verify whether `available_at` / visibility metadata can be supplied or whether conservative `discharge_day` / `record_proxy` rules are acceptable.

---

## 3. Pending Data Actions

- [ ] Run MM4 per-patient clinical audit script on DA-03 (`PDAC_OCR577_agent_v2_full.zip`, 577 patients) after the active 6+1 dual-test run finishes (~15:30–16:00 CST) to avoid API contention; output `private/v30_runs/ocr577_mm4_screening_registry.jsonl` + summary table.
- [ ] Mount `/Volumes/CASIA-LUCA/PDAC` if/when expanding beyond N=500 from DA-01's 2,159 unused longitudinal-eligible patients.
