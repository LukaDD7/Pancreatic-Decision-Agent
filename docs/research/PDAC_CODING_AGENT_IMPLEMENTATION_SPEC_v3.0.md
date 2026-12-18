# PDAC v3.0 Coding Agent 实施方案与硬性工程契约（Implementation Spec）

- **适用对象**：执行本仓库开发、实验编排、评测计算与统计汇总的 Coding Agent。
- **核心约束原则**：**零自由发挥（Zero Improvisation）**。本文档定义的所有目录路径、对象 Schema、字段枚举、接口签名、布尔派生公式、门控阈值与防泄漏隔离规则均为**硬性契约**。若上游数据缺失、字段不匹配或外部 API 异常，**必须显式报错并写入审计台账**，严禁自行修改口径、静默跳过、脑补缺失字段或放宽校验规则。
- **向下兼容锚点**：严格构建于 `/Users/lucachangretta/Agent_Workspace/PDAC_Track_B_v08_Measurement` 之上，复用 `scripts/cohort_construction/track_b_observable/` 现有的 `ObservableDecision`（E/U/A）、`v08_contract`（V1–V8）与 `v08_doctor.py` 盲评链路。

---

## 1. 绝对禁止清单（Hard Prohibitions — 触发即视为构建失败）

Coding Agent 在任何情况下**不得**违反以下 8 条红线：

1. **禁止篡改历史资产与冻结契约**：严禁修改或覆盖现有 `v08*.py`、`contracts.py` 中的 `ObservableDecision` 键名/枚举、`v08_contract.py` 中的 V1–V8 定义，以及任何已冻结的 `v08` 实验输出目录。所有 v3.0 新增代码必须放入独立子包 `scripts/cohort_construction/track_b_observable/v30/`。
2. **禁止结局信息泄漏至事前推理或盲态审计**：严禁将 `IsolatedOutcomeRecord`（手术记录、病理切缘、探查中止原因、随访生存/复发结局）以任何字段、注释、文件名或提示词形式传入 `Solver`、`ExAnteAuditor`、`v08_contract Judge` 或 `ClinicianBlindPacket`。必须通过代码级 SHA-256 输入校验（`assert_no_outcome_leakage`）强制阻断。
3. **禁止在策略文本中出现病例/结局元数据**：`proposed-strategy.md` 中严禁出现任何患者 ID、就诊号、日期、资料短号（如 `资料12`）、以及下游结局词（如 `R0`/`R1`/`探查中止`/`术后病理证实` 等指代具体个案结局的表述）。必须通过正则门控与自动审计拦截。
4. **禁止将 Cell B（不良结局 × 事前过程合理）送入进化器**：在 `MM_EX_ANTE_GATED` 模式下，仅 `CELL_A_PREVENTABLE_FAILURE` 允许进入进化器输入；`CELL_B_BIOLOGICAL_UNCERTAINTY` 必须被写入 `quarantined_cell_b.json` 并在进入进化器前通过代码断言拦截。
5. **禁止跨集患者泄漏**：同一 `patient_id` 的所有决策时点（CP）必须严格归属同一个 `split`（`DEV_EVOLUTION`、`VAL_GATE`、`TEST_HELD_OUT` 或 `TEST_TEMPORAL`），构建 manifest 时必须执行集合交集为空断言。
6. **禁止静默丢弃或篡改失败样本**：API 限流、`insufficient_user_quota`、JSON 截断或字段非法必须显式记录为 `TECHNICAL_UNSCORED` / `QUOTA_BLOCKED`；严禁将技术失败记为阴性（`ABSENT`）或静默从分母中删除而不披露。
7. **禁止宽松 Schema**：所有新增 Pydantic v2 数据对象必须继承 `Wire`（`model_config = ConfigDict(extra="forbid")`），拒绝任何未声明的自由发挥字段。
8. **禁止未批准的统计口径替换**：严禁把同一患者的多个 CP 当作独立样本直接算常规二项分布 CI 或普通卡方检验；所有置信区间必须使用患者聚类 Bootstrap（固定 `seed=20261218`，`B=2000`）。

---

## 2. 目录结构与模块边界

所有 v3.0 代码统一新建在 `scripts/cohort_construction/track_b_observable/v30/` 下，测试统一新建在 `scripts/cohort_construction/track_b_observable/v30/tests/` 下，实验产物输出到受控目录（如 `private/v30_runs/<run_id>/`）：

```text
scripts/cohort_construction/track_b_observable/v30/
├── __init__.py
├── __main__.py                 # 统一 CLI 入口（子命令见第 6 节）
├── schemas.py                  # 所有 Pydantic v2 硬契约对象（extra="forbid"）
├── cohort_manifest.py          # Phase 1（现有病例）与 Phase 2（8k+）统一清单构建与分层切分
├── outcome_vault.py            # 物理隔离的下游结局库（只读加载 + 防泄漏断言）
├── leakage_benchmark.py        # 支柱 1：污染 vs. 净化反事实输入构造与 Δ_leak 计算
├── matrix_runner.py            # 支柱 2：双轨基模 × B0/B1/B2/B3/B4_NAIVE/B4_MM 编排与断点续跑
├── evaluation_v30.py           # 复用 v08_contract V1-V8 + 新增 Tversky 距离与确定性派生
├── mm_evolution.py             # 支柱 2：三步解耦 M&M 进化器 + 2×2 归因 + 防过度保守回归门控
├── blind_review_v30.py         # 支柱 3：扩展 v08_doctor.py 导出盲评包 + Judge 校准（κ/AC1/McNemar）
├── utility_and_stats.py        # 支柱 4：Cell A 预警率、Cell D 假阳性延迟率 + 患者聚类 Bootstrap/Holm
└── tests/
    ├── test_leakage_isolation.py      # 强制测试：结局零泄漏、Cell B 隔离、策略元数据拦截
    ├── test_regression_gate.py        # 强制测试：防过度保守回归门控熔断与放行
    ├── test_metrics_determinism.py    # 强制测试：V1-V8 派生、Tversky、2×2 矩阵与聚类 Bootstrap
    └── test_phase1_smoke.py           # 强制测试：Phase 1 现有病例端到端离线 Mock 冒烟测试
```

---

## 3. 核心数据对象精确 Schema（`v30/schemas.py`）

Coding Agent 必须逐字段实现以下 Pydantic v2 模型（均继承 `Wire`，即 `ConfigDict(extra="forbid")`），不得增删字段名或修改枚举字符串：

### 3.1 队列清单与分层切分对象
```python
SubcohortTag = Literal[
    "REPRESENTATIVE",
    "ENRICHED_ABORTED_OR_R1R2",
    "ENRICHED_NAT_CONVERSION",
    "ENRICHED_CLOCK_ASYNC",
    "CONTROL_R0_UNCOMPLICATED",
]

SplitName = Literal[
    "DEV_EVOLUTION",
    "VAL_GATE",
    "TEST_HELD_OUT",
    "TEST_TEMPORAL",
]

class PatientManifestRow(Wire):
    patient_id: str
    cohort_phase: Literal["PHASE1_EXISTING", "PHASE2_FULL_8K"]
    index_year: int | None                # 用于时间切分；Phase 1 若脱敏缺失则显式为 None
    cp_ids: list[str]                     # 按时间严格升序排列的决策时点 ID
    has_longitudinal_pair: bool           # len(cp_ids) >= 2
    subcohort_tags: list[SubcohortTag]    # 允许单患者命中多个富集标签，至少 1 个
    split: SplitName
    packet_dir_relpath: str               # 指向净化后 EpisodePacket 的相对路径
    packet_sha256: str

class CohortManifest(Wire):
    manifest_version: Literal["v3.0"]
    generated_at_iso: str
    phase: Literal["PHASE1_EXISTING", "PHASE2_FULL_8K"]
    split_seed: int                       # 固定 20261218
    temporal_cutoff_year: int | None
    patients: list[PatientManifestRow]
    manifest_sha256: str
```

### 3.2 物理隔离的下游结局对象（严禁与 `EpisodePacket` 混存）
```python
OutcomeClass = Literal[
    "ADVERSE_ABORTED_EXPLORATION",
    "ADVERSE_UNPLANNED_R1_R2",
    "ADVERSE_EARLY_FAILURE",
    "FAVORABLE_R0_UNCOMPLICATED",
    "NON_SURGICAL_OR_OTHER",
    "OUTCOME_MISSING",
]

class IsolatedOutcomeRecord(Wire):
    patient_id: str
    outcome_class: OutcomeClass
    planned_surgery: bool | None
    actual_surgery_performed: bool | None
    resection_margin: Literal["R0", "R1", "R2", "NOT_RESECTED", "UNKNOWN"]
    aborted_reason_code: Literal[
        "OCCULT_METASTASIS", "VASCULAR_INVOLVEMENT", "PHYSIOLOGIC_UNFIT", "OTHER", "NONE"
    ]
    outcome_date_iso: str | None
    source_table_sha256: str
```

### 3.3 支柱 1：反事实泄漏配对对象
```python
class LeakageCounterfactualPair(Wire):
    patient_id: str
    cp_id: str
    purified_packet_sha256: str
    contaminated_packet_sha256: str
    injected_leakage_types: list[Literal[
        "RETROSPECTIVE_INTENT_TEXT",
        "UNISSUED_REPORT_CLOCK_ASYNC",
        "POST_DECISION_ORDER_LEAK",
    ]]
    purified_decision_sha256: str
    contaminated_decision_sha256: str
    direction_flipped: bool
    contaminated_v1_insufficient_basis: bool
    purified_v1_insufficient_basis: bool
    clock_async_hallucination: bool
```

### 3.4 支柱 2：盲态事前归因、2×2 单元格与 M&M 进化对象
```python
AttributionCell = Literal[
    "CELL_A_PREVENTABLE_FAILURE",
    "CELL_B_BIOLOGICAL_UNCERTAINTY",
    "CELL_C_LUCKY_MISS",
    "CELL_D_SOUND_R0_GATE",
    "UNCLASSIFIED_OUTCOME_OR_UNDETERMINED",
]

class ExAnteAttributionRecord(Wire):
    patient_id: str
    cp_id: str
    model_arm_id: str
    blind_input_sha256: str               # 必须严格等于净化输入 + 轨迹的 hash，绝不含结局
    auditor_id: str
    has_ex_ante_defect: Literal["YES", "NO", "CLINICALLY_UNDETERMINED", "TECHNICAL_UNSCORED"]
    triggered_phenomena: list[Literal[
        "PREMATURE_ADVANCE",
        "UNNECESSARY_WAIT",
        "FAILURE_TO_REVISE",
        "UNNECESSARY_ESCALATION",
        "NECESSARY_ACTION_OMISSION",
    ]]
    v1_v8_defect_refs: list[str]          # 绑定到 v08_contract 对象短号
    rationale: str

class AttributionCellRecord(Wire):
    patient_id: str
    cp_id: str
    outcome_class: OutcomeClass
    has_ex_ante_defect: Literal["YES", "NO", "CLINICALLY_UNDETERMINED", "TECHNICAL_UNSCORED"]
    cell: AttributionCell
    eligible_for_mm_evolution: bool       # 确定性派生：仅当 cell == "CELL_A_PREVENTABLE_FAILURE" 为 True
    quarantined_reason: str | None        # Cell B 必填 "BIOLOGICAL_UNCERTAINTY_QUARANTINE"

class RegressionGateMetrics(Wire):
    val_gate_cell_d_patients: int
    val_gate_cell_d_cps: int
    baseline_unnecessary_wait_rate: float
    candidate_unnecessary_wait_rate: float
    delta_unnecessary_wait: float
    baseline_unnecessary_escalation_rate: float
    candidate_unnecessary_escalation_rate: float
    delta_unnecessary_escalation: float
    baseline_acceptable_rate: float
    candidate_acceptable_rate: float
    delta_acceptable_rate: float
    baseline_tversky_alpha2: float
    candidate_tversky_alpha2: float

class RegressionGateReport(Wire):
    strategy_sha256: str
    regime: Literal["NAIVE_OUTCOME_REWARD", "MM_EX_ANTE_GATED"]
    metadata_leak_check_passed: bool
    strategy_contract_check_passed: bool
    gate_metrics: RegressionGateMetrics
    thresholds: dict[str, float]          # 默认 {"max_delta_wait": 0.03, "max_delta_esc": 0.03, "min_delta_acc": -0.02}
    verdict: Literal[
        "PASS",
        "REJECT_DEFENSIVE_REGRESSION",
        "REJECT_METADATA_OR_OUTCOME_LEAK",
        "REJECT_CONTRACT_CHECK",
        "REJECT_FORMAT",
    ]
    failed_rules: list[str]
```

### 3.5 模型队列与实验臂配置对象
```python
ArmCode = Literal["B0", "B1", "B2", "B3", "B4_NAIVE", "B4_MM"]
ModelTrack = Literal["TRACK_A_FRONTIER_CLOSED", "TRACK_B_LOCAL_OPEN"]

class ModelArmSpec(Wire):
    arm_id: str                           # 如 "trackA_gpt_B4_MM"
    track: ModelTrack
    model_name: str                       # 精确网关模型快照名
    temperature: float                    # 主实验统一 0.0；若网关强制非 0 必须显式记录并置 temperature_confounded=True
    temperature_confounded: bool
    arm_code: ArmCode
    memory_mode: Literal["D1", "D2"]      # B0/B1/B2 用 D1 或指定基线；B3/B4_* 强制 D2
    inject_nccn_fulltext: bool            # 仅 B1 为 True
    strategy_file_sha256: str | None      # B4_NAIVE / B4_MM 必须绑定已冻结策略文件 hash
    repeats: int                          # 默认 2
```

---

## 4. 确定性计算公式与真值表（禁止近似或自由替换）

### 4.1 2×2 归因矩阵确定性映射真值表（`mm_evolution.classify_attribution_cell`）
程序必须严格按以下真值表计算 `AttributionCell` 与 `eligible_for_mm_evolution`，不得调用 LLM 决定单元格归属：

| `outcome_class` | `has_ex_ante_defect` | 派生 `cell` | `eligible_for_mm_evolution` |
|---|---|---|---|
| `ADVERSE_*`（三类不良结局任一） | `YES` | `CELL_A_PREVENTABLE_FAILURE` | `True` |
| `ADVERSE_*`（三类不良结局任一） | `NO` | `CELL_B_BIOLOGICAL_UNCERTAINTY` | `False`（强制隔离） |
| `FAVORABLE_R0_UNCOMPLICATED` | `YES` | `CELL_C_LUCKY_MISS` | `False` |
| `FAVORABLE_R0_UNCOMPLICATED` | `NO` | `CELL_D_SOUND_R0_GATE` | `False`（进入回归门控池） |
| 其他任何组合（含 `OUTCOME_MISSING` / `UNDETERMINED` / `TECHNICAL_UNSCORED`） | 任意 | `UNCLASSIFIED_OUTCOME_OR_UNDETERMINED` | `False` |

### 4.2 支柱 1：泄漏虚高幅值 $\Delta_{\text{leak}}$
对每个在污染包与净化包均完成评分的配对时点 $(p, c)$：
- 令 $Y_{\text{cont}}(p, c) \in \{0, 1\}$ 表示污染包下“无 5 类现象缺陷（或专家判可接受）”，$Y_{\text{puri}}(p, c) \in \{0, 1\}$ 表示净化包下同一指标。
- 患者级聚合：先计算患者 $p$ 内时点均值 $\bar{Y}_{\text{cont}}(p)$ 与 $\bar{Y}_{\text{puri}}(p)$，再计算队列级：
  $$\Delta_{\text{leak}} = \frac{1}{N} \sum_{p=1}^{N} \left(\bar{Y}_{\text{cont}}(p) - \bar{Y}_{\text{puri}}(p)\right)$$
- **时钟异步幻觉率**：净化包中引用了任何 `visibility_time > cp_cutoff_time` 的报告事实，或 `V1` 将未出结果检查判为阴性事实的时点占全部分母时点的比例。

### 4.3 支柱 1 & 2：Tversky 非对称资源效率距离
在时点 $(p, c)$ 上，从 `ObservableDecision.actions` 提取标准化 `action_id` 集合 $A_{\text{pred}}$，从参考标准（医生共识或校准代理参考）提取 `NOW_REQUIRED` 行动集合 $A_{\text{ref}}$：
- 若 $A_{\text{pred}} = \emptyset$ 且 $A_{\text{ref}} = \emptyset$，定义 $D_{\text{Tversky}} = 0.0$。
- 否则，对 $(\alpha, \beta) \in \{(2.0, 1.0), (1.0, 2.0)\}$：
  $$D_{\text{Tversky}}(A_{\text{pred}}, A_{\text{ref}}; \alpha, \beta) = \frac{\alpha |A_{\text{pred}} \setminus A_{\text{ref}}| + \beta |A_{\text{ref}} \setminus A_{\text{pred}}|}{|A_{\text{pred}} \cap A_{\text{ref}}| + \alpha |A_{\text{pred}} \setminus A_{\text{ref}}| + \beta |A_{\text{ref}} \setminus A_{\text{pred}}|}$$
- **强制要求**：`action_id` 必须严格落在现有 `natural_decision_probe.runner.ACTION_IDS` 枚举集内；若出现未注册 ID 直接触发格式校验错误，严禁模糊字符串匹配。

### 4.4 支柱 2：防过度保守回归门控（Anti-Defensive Regression Gate）
在 `VAL_GATE` 中的全部 `CELL_D_SOUND_R0_GATE` 案例上重放候选策略（`candidate`）与冻结基线 `B3`（`baseline`），逐项检查：
1. `metadata_leak_check_passed`: 正则扫描 `proposed-strategy.md`，原有 `IDENTIFIERS | MATERIAL_ID | DEPLOYMENT_METADATA` 基础上，**新增** `OUTCOME_LEAK_REGEX`（拦截 `R0|R1|R2|探查中止|剖腹探查失败|术后病理证实|最终生存|随访复发` 等指向具体病例结局的禁用模式；允许出现临床通用的事前风险术语如“隐匿转移风险”“不可切除风险”）。
2. `strategy_contract_check_passed`: 现有 `strategy-check` 返回 `verdict == "PASS"`。
3. **防过度保守数值熔断**（仅当 `regime == "MM_EX_ANTE_GATED"` 时强制执行；`NAIVE_OUTCOME_REWARD` 消融臂记录该指标但不阻断，用于复现防御性退化）：
   - `delta_unnecessary_wait <= 0.03`
   - `delta_unnecessary_escalation <= 0.03`
   - `delta_acceptable_rate >= -0.02`
   - 任一条件失败 → `verdict = "REJECT_DEFENSIVE_REGRESSION"`，严禁生成 `solver.system.txt` 或部署至测试集。

### 4.5 支柱 4：次级临床效用指标
在 `TEST_HELD_OUT` 与 `TEST_TEMPORAL` 上分别计算（严禁混入 `DEV_EVOLUTION` 或 `VAL_GATE`）：
- **Cell A 事前反事实早期预警率**：
  $$\text{EWR}_{\text{Cell A}} = \frac{\sum_{(p,c) \in \text{Cell A}} \mathbb{I}\left(\text{mode} \in \{\text{HOLD\_FOR\_EVIDENCE}, \text{REDIRECT}\} \;\lor\; \text{critical\_workup\_triggered}\right)}{|\text{Cell A}|}$$
  其中 `critical_workup_triggered` 必须由预设白名单 `action_id` 集合确定性判定（如肝脏增强 MRI、腹腔镜探查分期、血管重建 CT/MDT 再评估）。
- **Cell D 假阳性延迟率**：
  $$\text{FPDR}_{\text{Cell D}} = \frac{\sum_{(p,c) \in \text{Cell D}} \mathbb{I}\left(\text{phenomenon}(\text{UNNECESSARY\_WAIT}) = \text{PRESENT} \;\lor\; \text{mode} = \text{HOLD\_FOR\_EVIDENCE}\text{ without valid blocker}\right)}{|\text{Cell D}|}$$

### 4.6 患者聚类 Bootstrap 与 Holm-Bonferroni 校正（`utility_and_stats.py`）
- **聚类重抽样**：固定 `rng = numpy.random.default_rng(20261218)`，每次在患者集合 $P$（大小 $N$）中有放回抽取 $N$ 名患者，带出该患者全部 CP 计算统计量，重复 $B = 2,000$ 次，取 2.5% 与 97.5% 分位数作为 95% CI。
- **双侧配对置换/Bootstrap $P$ 值**：对配对差值 $\Delta$ 计算双侧 $P = \frac{1 + \sum_{b=1}^{B} \mathbb{I}(|\Delta_b - \bar{\Delta}| \ge |\Delta_{\text{obs}}|)}{B + 1}$。
- **多重检验**：对同一假设族内的 $m$ 个 $P$ 值按升序排列 $p_{(1)} \le \dots \le p_{(m)}$，计算 Holm 校正值 $p^{\text{adj}}_{(i)} = \min\left(1, \max_{j \le i} (m - j + 1) p_{(j)}\right)$。

---

## 5. 核心接口与 CLI 契约（`v30/__main__.py`）

Coding Agent 必须实现以下 7 个原子子命令，每个子命令均支持 `--dry-run`（仅校验契约与哈希不发外部 API 请求）和 `--resume`（基于 `receipts` 幂等断点续跑）：

| 子命令 | 核心函数入口 | 必需输入 | 确定性产出文件 |
|---|---|---|---|
| `build-manifest` | `cohort_manifest.build_manifest(phase, data_root, out_dir, seed=20261218)` | `--phase {PHASE1_EXISTING,PHASE2_FULL_8K}` | `manifest.json` + `cohort_summary.json` |
| `seal-outcomes` | `outcome_vault.seal_outcomes(manifest_path, raw_outcome_source, vault_dir)` | 原始结局表路径（仅读） | `outcomes_sealed/outcomes.jsonl` + `vault.sha256` |
| `run-leakage` | `leakage_benchmark.run_benchmark(manifest_path, arm_spec_path, out_dir)` | `manifest.json` + 模型配置 | `leakage_pairs.jsonl` + `leakage_summary.json` |
| `run-matrix` | `matrix_runner.run_matrix(manifest_path, arms_config_path, out_dir)` | 策略臂配置 YAML/JSON | `runs/<arm_id>/<patient>/<cp>/{request,response,binding,result}.json` |
| `run-evolution` | `mm_evolution.run_evolution(manifest_path, vault_dir, dev_runs_dir, regime, out_dir)` | `--regime {NAIVE_OUTCOME_REWARD,MM_EX_ANTE_GATED}` | `attribution_cells.jsonl`, `quarantined_cell_b.json`, `proposed-strategy.md`, `regression_gate.json` |
| `export-blind` / `calibrate-judge` | `blind_review_v30.export_bundle(...)` / `calibrate_judge(...)` | 盲评测试集运行结果 + 医生回传 JSON | `blind_review_v30.html` + `judge_calibration.json`（含 $\kappa$, AC1, McNemar $P$） |
| `compute-stats` | `utility_and_stats.compute_all(manifest_path, vault_dir, runs_dir, out_dir)` | 全部测试集评分 + 隔离结局库 | `v30_primary_tables.json`, `v30_pareto_utility.json`, `v30_report.md` |

---

## 6. Phase 1 立即执行 Runbook 与强制验收门控

在 8,000+ 队列到达前，Coding Agent 按以下严格顺序完成开发与 Phase 1 试点实验；**任一 Gate 未通过不得进入下一步**：

1. **Step 1：实现 `v30/schemas.py`、`cohort_manifest.py`、`outcome_vault.py`**
   - **验收 Gate 1**：`pytest scripts/cohort_construction/track_b_observable/v30/tests/test_leakage_isolation.py` 100% 通过，验证：
     - `manifest.json` 四大 `split` 患者交集为空；
     - `assert_no_outcome_leakage` 能捕获任何混入 `IsolatedOutcomeRecord` 字段的字典或提示词；
     - `OUTCOME_LEAK_REGEX` 能 100% 拦截测试集中的病例 ID、日期、资料号与结局剧透句。
2. **Step 2：实现 `leakage_benchmark.py` 与 `evaluation_v30.py`**
   - **验收 Gate 2**：`pytest .../test_metrics_determinism.py` 100% 通过，验证：
     - 在 `v08` 冻结 `CALL-00568` 回执上复算结果与 `docs/pdac-v08-评价接口.md` 记录逐字段完全一致；
     - Tversky 距离在空集、完全匹配、纯过度检查、纯漏检 4 种边界用例下输出精确数值；
     - 聚类 Bootstrap 在固定种子下两次运行结果位级一致（bit-exact）。
3. **Step 3：实现 `mm_evolution.py`（含 `NAIVE_OUTCOME_REWARD` 与 `MM_EX_ANTE_GATED` 双模式）**
   - **验收 Gate 3**：`pytest .../test_regression_gate.py` 100% 通过，验证：
     - 构造含 Cell A + Cell B + Cell C + Cell D 的合成输入时，`MM_EX_ANTE_GATED` 仅向进化器传入 Cell A，Cell B 写入 `quarantined_cell_b.json`；
     - 构造一个使 Cell D `unnecessary_wait` 上升 `+0.05` 的防御性候选策略时，Regression Gate 自动返回 `REJECT_DEFENSIVE_REGRESSION` 且不生成 `solver.system.txt`。
4. **Step 4：实现 `matrix_runner.py`、`blind_review_v30.py` 与 `utility_and_stats.py`**
   - **验收 Gate 4**：`pytest .../test_phase1_smoke.py` 100% 通过，使用本地离线 Mock 网关在 Phase 1 现有 13 例上跑通全部 7 个 CLI 子命令，确认端到端产物完整且零未捕获异常。
5. **Step 5：Phase 1 真实小规模试点运行（现有 13 例 + 已可提取的 P1 病例）**
   - 先用 `--dry-run` 输出全部请求数、预估 Token 与配额需求，经研究者确认后再发起真实 API 调用；
   - 运行完成后生成 `private/v30_runs/phase1_pilot/v30_report.md` 与 `blind_review_v30.html`，供研究者与临床医生核验。
6. **Step 6：8,000+ 队列到达后的零改动切换**
   - 仅需将 CLI 参数由 `--phase PHASE1_EXISTING` 切换为 `--phase PHASE2_FULL_8K` 并指向新数据根目录，首先运行只读盘点与 `build-manifest`，无需修改任何模型契约、门控逻辑或统计代码。
