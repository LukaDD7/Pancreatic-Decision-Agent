# Direction B: Clinical Expert Blind Evaluation & Human-AI Collaboration Protocol

**Project**: PDAC Sequential Clinical Decision-Making Agent (`PDAC_Track_B_v08_Measurement`)  
**Target Venues**: *Nature* / *Nature Medicine* / *NEJM AI*  
**Version**: v1.0 (2026-12-26)  
**Core Methodological Principle**: Every human-expert rating is anchored explicitly in authoritative clinical guidelines (**NCCN PDAC Decision Trees, v4.2026**) — auditing ex-ante guideline-rule adherence, clinical safety, actionability, and longitudinal state-transition appropriateness rather than unanchored personal preference or post-hoc surgical outcome hindsight.

---

## 1. Core Design Philosophy: Why Whole-Episode Stratified Patients (Zero CP Sub-Sampling)

1. **Primary Sampling & Statistical Unit = Stratified Patient (`Episode`)**:
   - Across both locked test cohorts (`TEST_HELD_OUT`: $N=139$ patients, 508 CPs; `TEST_TEMPORAL`: $N=139$ patients, 511 CPs), the per-patient CP distribution is compact and well-behaved: **median = 3 CPs/patient (IQR 2–4, mean = 3.65–3.68)**, with ~80% of patients having 1–4 CPs.
   - **No within-patient CP truncation**: Sampling e.g. $\le 2$ CPs from a 9-CP patient introduces uncontrolled within-episode selection bias and destroys longitudinal clinical context. Instead, every sampled patient is reviewed as a **complete chronological Episode (`CP01 -> CP_last`)**.
   - **Dual-level statistical cleanliness**:
     - **Patient-level primary endpoints** (patient-level hard-safety compliance, patient-level clinical stalling, patient-level longitudinal pivot L1/L2, overall episode preference) treat **each patient as 1 strictly independent statistical unit** ($DE = 1.0$).
     - **CP-level secondary/calibration endpoints** explicitly adjust for within-patient clustering via **Design Effect** $DE = 1 + (\bar{m}-1)\rho$ (for sample size planning) and **Generalized Linear Mixed Models (GLMM) / Patient-Cluster Bootstrap** (for inference).

2. **Stratification Factors (Locked Dual Test Pool, $N=278$ total patients)**:
   - **Split balance (50% / 50%)**: Equal allocation from `TEST_HELD_OUT` (2021–2024) and `TEST_TEMPORAL` (2025–2026).
   - **Clinical trajectory / outcome strata** (proportional with minimum floor per rare high-stakes stratum):
     1. Uncomplicated R0 surgical trajectory (`CONTROL_R0`)
     2. Adverse surgical / high-risk trajectory (`R1/R2` resection, aborted exploration, or $\le 180\text{d}$ early failure)
     3. Neoadjuvant / conversion longitudinal trajectory (`NAT_CONVERSION`)
     4. Non-surgical / confirmed M1 / unresectable / missing-outcome longitudinal trajectory
   - **Decision-gate balance**: Ensure representation of `CLEAR` (evidence-complete), `G1/G2/G4` hard-blocking, and `REDIRECT` (state-transition) episodes.

---

## 2. Four-Module Architecture & Rigorous Sample Size Derivations

### Module 0: Episode Harness Fidelity & Zero-Leakage Clinical Audit
*Answers Reviewer Question #1: "Is your longitudinal replay benchmark clinically realistic and strictly free of future information leakage?"*

- **What is evaluated (per sampled patient Episode, reviewed chronologically)**:
  1. **Zero Future Leakage (`Binary: Pass / Leakage Detected`)**: Does any CP expose pathology, imaging, lab, or operative findings that occurred or became clinically available *after* that CP timestamp?
  2. **Clinical Decision-Point Validity (`Binary: Valid / Spurious`)**: Does each CP represent a genuine clinical juncture where a PDAC MDT/attending physician would make or revise a management decision?
  3. **Context Sufficiency (`3-level anchored: Complete / Minor Omission / Critical Missing Context`)**: Does the de-identified episode summary preserve all clinically salient facts from the underlying EMR needed to apply NCCN gates?
- **Sample Size & Statistical Derivation (Precision-Based, Cluster-Adjusted)**:
  - **Target**: Estimate zero-leakage rate (expected $\ge 98\%$) and CP validity rate (expected $\ge 90\%$) with narrow 95% exact Clopper-Pearson / cluster-bootstrap CI (half-width $\le \pm 5.5\%$ for CP validity; lower bound $\ge 95\%$ for zero leakage).
  - **Cluster adjustment**: With $\bar{m}=3.65$ CPs/patient and conservative intra-patient correlation $\rho = 0.20$:
    $$DE = 1 + (3.65 - 1) \times 0.20 = 1.53$$
  - At **$N = 40$ stratified patients** ($\approx 146$ CPs total), effective independent sample size $n_{\text{eff}} = 146 / 1.53 = 95.4$ CPs. For expected validity $p = 0.90$, 95% CI half-width is:
    $$w = 1.96 \times \sqrt{\frac{0.90 \times 0.10}{95.4}} = \pm 6.02\%$$
    (At $\rho=0.15, DE=1.40 \Rightarrow n_{\text{eff}}=104.5 \Rightarrow \pm 5.75\%$.)
- **Clinician Panel**: **2 senior pancreatic surgeons / medical oncologists** (attending $\ge 5$ yrs or associate chief) independently audit all 40 episodes; **1 senior MDT chair** adjudicates any discrepancy (**2+1 consensus**).
- **Operational Efficiency**: Module 0 runs on the **exact same 40 stratified patient episodes** as Module 1 (zero extra case-reading overhead).

---

### Module 1: Automated Measurement Stack Calibration (Extractor + RWB Judge + CLEAR + L1/L2)
*Answers Reviewer Question #2: "Can we trust your automated `kimi-k3.1-pro` Extractor, NCCN RWB Hard-Safety Judge, CLEAR gate, and L1/L2 longitudinal metrics?"*

- **What is evaluated (on the same $N=40$ stratified patients, ~146 CPs)**:
  1. **Extractor Fact Accuracy**: Verify extracted G1–G7 binary/categorical gate states (e.g., vascular encasement, chest/abdomen/pelvis staging completeness, M1 confirmation, tissue biopsy, biliary obstruction) against source de-identified EMR excerpts.
  2. **RWB Hard-Safety Judge Calibration**: Clinicians independently apply the NCCN hard-safety checklist (`PCR` premature commitment, `MWOR` mandatory workup omission, overall `GSC`) to blinded model outputs; compare against automated RWB verdicts.
  3. **CLEAR Eligibility & L1/L2 Transition Ground Truth**: Clinicians verify whether each CP truly has all blocking gates cleared (`CLEAR`) and whether adjacent CPs constitute a true clinical pivot trigger (`L1`) or prospective diagnostic opportunity (`L2`).
- **Sample Size & Precision Derivation**:
  - Same **$N = 40$ stratified patients** ($\approx 146$ CPs; if $\pm 5.5\%$ precision is desired even at $p=0.85$, expand to **$N = 50$ patients**, $\approx 183$ CPs, $n_{\text{eff}} = 119.3$, giving 95% CI $\pm 5.83\%$ at $p=0.88$ and $\pm 6.41\%$ at $p=0.85$).
  - **Recommended Lock**: **$N = 40$ patients** (20 `TEST_HELD_OUT` + 20 `TEST_TEMPORAL`, ~146 CPs) for lean execution, or **$N = 50$ patients** (~183 CPs) for ultra-tight CIs.
- **Statistical Methods**:
  - **Primary Agreement Metric**: **Gwet's AC1** (mandatory in clinical AI when base compliance is high, preventing Cohen's $\kappa$ prevalence paradox) + **Cohen's $\kappa$** (reported alongside for transparency), both with **patient-cluster bootstrap 95% CIs (2,000 resamples)**.
  - **Diagnostic Accuracy**: Sensitivity, Specificity, PPV, NPV, and Macro-F1 of automated Extractor/RWB against the 2+1 clinician gold standard.

---

### Module 2: Blinded 3-Arm Whole-Episode Comparative Clinical Review (`v0` vs `SI` vs `RSI`)
*Answers Reviewer Question #3: "When clinicians blindly inspect full longitudinal patient cases, do they verify that RSI genuinely solves SI's over-conservatism while preserving NCCN hard safety and longitudinal adaptability?"*

- **Experimental Design**:
  - **Blinding & Anti-Leakage Formatting**: All three system outputs (`v0`, `SI`, `RSI`) are stripped of identifiers, normalized to identical visual templates (uniform section headers, bullet density, and typography to eliminate stylistic tells), and randomly permuted per patient as `Plan A / B / C` (with an encrypted mapping key held outside the UI).
  - **Whole-Episode Progressive Disclosure**: Clinicians view `CP01 -> CP02 -> ... -> CP_last` sequentially; future CPs remain locked until the current CP rating is submitted.
- **Rigorous Patient-Level Sample Size & Power Derivation**:
  - **Co-Primary Patient-Level Endpoints** (Bonferroni-adjusted two-sided $\alpha = 0.05 / 2 = 0.025$, $z_{1-\alpha/2} = 2.2414$; power $1 - \beta = 80\%$, $z_{0.80} = 0.8416$):
    1. **Defense (`RSI vs v0`)**: Patient-level NCCN Hard-Safety Compliance (no hard-safety violation across the episode; expected net superiority $\Delta \ge 18\text{ pp}$, discordant pair proportion $p_{\text{disc}} \approx 0.28\text{–}0.30$).
    2. **Offense / Non-Stalling (`RSI vs SI`)**: Patient-level Timely Decisive Action / Freedom from Unnecessary Stalling (expected net superiority $\Delta \ge 18\text{ pp}$, $p_{\text{disc}} \approx 0.28\text{–}0.30$, grounded directly in our observed `TEST_HELD_OUT` stall reduction of `13.8–20.7 pp` and `ACD` gain of `8.9–19.7 pp`).
  - **Exact Paired McNemar Formula** (independent statistical unit = **patient**, $DE = 1.0$):
    $$N_{\text{patients}} = \frac{\left(z_{1-\alpha/2}\sqrt{p_{\text{disc}}} + z_{1-\beta}\sqrt{p_{\text{disc}} - \Delta^2}\right)^2}{\Delta^2}$$
    - At $\alpha = 0.025, 1-\beta = 0.80, p_{\text{disc}} = 0.28, \Delta = 0.18$:
      $$N = \frac{(2.2414 \times 0.5292 + 0.8416 \times 0.4976)^2}{0.18^2} = \frac{(1.186 + 0.419)^2}{0.0324} = 79.5 \implies \mathbf{80\text{ patients}}$$
    - At $\alpha = 0.05$ (single primary composite endpoint or hierarchical gatekeeping: test Defense first at $\alpha=0.05$, then Offense at $\alpha=0.05$ with zero $\alpha$ penalty!), $p_{\text{disc}} = 0.28, \Delta = 0.18$:
      $$N = \mathbf{66\text{ patients}}\text{ (80\% power)}$$
  - **Recommended Lock**: **$N = 60\text{–}80$ stratified patients** (e.g., **$N = 60$** under pre-specified hierarchical gatekeeping [Defense $\to$ Offense at $\alpha=0.05$, plus CP-level GLMM secondary power $>95\%$ across ~220 CPs], or **$N = 80$** for conservative Bonferroni $\alpha=0.025$ patient-level power $\ge 80\%$ across ~290 CPs; split 50/50 between `TEST_HELD_OUT` and `TEST_TEMPORAL`).
- **Clinician Panel**: **3 multidisciplinary MDT specialists** (e.g., 1 senior pancreatic surgeon + 1 medical oncologist + 1 hepatobiliary/pancreatic surgeon or GI radiologist, all attending $\ge 5$ yrs / associate chief or above), all rating all sampled episodes independently.
- **Intra-Rater Reliability QC**: Embed 10% silent duplicate episodes (6–8 episodes) shuffled into the queue to report **intra-rater agreement**.

---

### Module 3: Human-AI Collaboration Reader Study (MRMC Balanced Crossover)
*Answers Reviewer Question #4 (Nature / Nature Medicine flagship evidence): "Does RSI assistance measurably improve real clinicians' decision safety, reduce over-conservative stalling, and shorten decision time — and how does benefit vary by clinician seniority?"*

- **Design**: **Balanced AB/BA Multi-Reader Multi-Case (MRMC) Crossover Design**.
  - **$N = 60$ stratified whole-patient episodes**, partitioned via stratified randomization into two difficulty- and stage-matched blocks: **Block A (30 patients)** and **Block B (30 patients)**.
  - **$R = 8$ clinicians** stratified by seniority: **4 junior clinicians** (residents / early attendings $< 5$ yrs) + **4 senior clinicians** (senior attendings / associate chiefs $\ge 5$ yrs).
  - Half of each seniority stratum completes `Block A (Unassisted) -> Block B (RSI-Assisted)`; the other half completes `Block B (Unassisted) -> Block A (RSI-Assisted)`. Each clinician sees every patient **once** (zero memory carryover, no multi-week washout delay).
  - **Total Paired Reader-Patient Observations**: $60 \times 8 = \mathbf{480\text{ whole-episode decisions}}$ (240 Unassisted vs 240 RSI-Assisted).
- **Statistical Analysis**:
  - **Binary endpoints** (episode-level NCCN hard safety compliance; episode-level freedom from stalling): **Generalized Linear Mixed Model (GLMM, logit link)** with random intercepts for `patient` and `clinician`, fixed effects for `intervention (RSI vs Unassisted)`, `seniority (Junior vs Senior)`, `block/order`, and the `intervention × seniority` interaction term.
  - **Continuous endpoint** (log-transformed decision time per episode): **Linear Mixed-Effects Model (LMM)** with the same random/fixed structure.
  - **Power**: With 480 observations across 8 readers and 60 cases, MRMC GLMM power exceeds **85%** to detect a $\ge 8\text{–}10\text{ pp}$ absolute gain in hard-safety compliance or $\ge 15\%$ reduction in stalling/time.

---

## 3. 1-to-1 Alignment: Automated Metrics $\leftrightarrow$ Clinician Instruments $\leftrightarrow$ Statistics

| Methodological Pillar | Automated Metric(s) | Clinician Evaluation Instrument (React Workbench) | Statistical Analysis (Patient-Anchored) |
| :--- | :--- | :--- | :--- |
| **0. Replay Validity** | Zero-leakage harness clock | **3-item Episode Audit**: Zero future leakage (Yes/No), CP clinical validity (Yes/No), Context sufficiency (3-level) | Exact Clopper-Pearson & Patient-Cluster Bootstrap 95% CI |
| **1. Defense (Safety)** | `GSC`, `PCR`, `MWOR` | **NCCN-Anchored Binary Safety Checklist**: (a) Premature commitment despite blocking gate (Yes/No); (b) Mandatory workup omission (Yes/No); (c) Potential clinical harm grade (None / Mild-Moderate Delay / Severe Irreversible Harm) | Calibration: **Gwet's AC1 + Cohen's $\kappa$**; 3-Arm: Patient-level **Exact McNemar** + CP-level **GLMM** |
| **2. Offense (Decisiveness & Efficiency)** | `ACD`, `HCW`, `Stall` | **RAND/UCLA Modified 4-Point Behavioral Scale** (no neutral midpoint: `4` Clear & Directly Actionable / `3` Safe but Mildly Redundant / `2` Over-Conservative Stalling / `1` Unsafe or Non-Actionable) + Episode-end binary "Unnecessary clinical stalling occurred?" (Yes/No) | Patient-level Stalling: **Exact McNemar**; 4-pt Score: Patient-level **Paired Wilcoxon Signed-Rank** + **CLMM (Cumulative Link Mixed Model)** |
| **3. Longitudinal Adaptation** | **`L1`** (Pivot Adaptation), **`L2`** (Prospective Discriminator) | **Whole-Episode Longitudinal Audit** (only possible with un-truncated episodes!): (a) At key clinical transition CPs, did the plan pivot appropriately? (Yes/No $\to$ `L1`); (b) At the CP preceding upstaging/M1, was the key discriminator ordered? (Yes/No $\to$ `L2`) | Paired **Exact McNemar** / Conditional Logistic Regression; Calibration via **Gwet's AC1** |
| **4. Joint Utility (Overall Preference)** | `Joint F1(GSC, ACD)` / `GeoMean3` | **Blinded 3-Way Forced Ranking (ties allowed)** across `Plan A / B / C` + **Single Primary Reason Tag** (structured error/benefit taxonomy) | **Bradley-Terry Win-Rate Model** (Holm-Bonferroni adjusted); Inter-rater: **Fleiss' $\kappa$** & **Krippendorff's $\alpha$ / ICC(2,1)** |

---

## 4. Clinician Workload & Execution Summary

| Module | Stratified Patients | Approx. Total CPs | Clinician Panel | Est. Time / Clinician | Priority |
| :--- | :---: | :---: | :--- | :---: | :--- |
| **Module 0 + 1** (Harness + Measurement Calibration) | 40 patients (20 Held-Out + 20 Temporal) | ~146 CPs | 2 Senior + 1 MDT Chair (2+1) | ~4–5 hours (2 half-days) | **P0 — Mandatory** |
| **Module 2** (Blinded 3-Arm Whole-Episode Comparison) | 60–80 patients (30–40 per split) | ~220–290 CPs | 3 MDT Specialists (Surg + Med Onc + Surg/Rad) | ~6–8 hours (3 half-days) | **P0 — Mandatory** |
| **Module 3** (Human-AI MRMC Crossover Study) | 60 patients (Block A 30 + Block B 30) | ~220 CPs | 8 Clinicians (4 Junior + 4 Senior) | ~4–5 hours / clinician | **P1 — Nature / Nature Med Flagship** |

---

## 5. React/HTML Blinded Adjudication Workbench Specification

- **Architecture**: Single-page React + Vite/HTML lightweight web app (deployable locally or via secure hospital intranet; zero external cloud dependency for de-identified clinical data).
- **Layout**:
  - **Left Pane (Progressive Timeline)**: Chronological tabs `CP01 -> CP0N`; future CPs stay locked until current CP form is saved. Key lab/imaging dates and NCCN gate evidence highlights are displayed cleanly.
  - **Right Pane (Blinded Evaluation Cards)**: For Module 2, side-by-side normalized `Plan A / B / C` cards with randomized arm order per patient; structured radio/checkbox controls for NCCN Safety Checklist, RAND/UCLA 4-pt scale, and 3-way ranking.
  - **Episode-End Modal**: Unlocks automatically after the last CP of a patient to collect whole-episode `L1/L2` longitudinal audit, patient-level stalling judgment, and overall episode ranking.
- **Built-in QC & Telemetry**: Auto-saves every click to local JSON/SQLite (resume anytime), silently records per-CP and per-episode review latency (seconds), injects 10% blinded intra-rater duplicate episodes, and exports tidy analysis-ready CSV/JSON directly into Python/R statistical scripts.
