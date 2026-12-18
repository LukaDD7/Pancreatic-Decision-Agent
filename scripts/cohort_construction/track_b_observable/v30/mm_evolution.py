"""Pillar 2 Three-Step Decoupled M&M Policy Evolution, 2x2 Attribution & Anti-Defensive Regression Gate.

Implements Spec Sections 3.4, 4.1, 4.4, Hard Prohibitions #2, #3, #4, CLI ``run-evolution``,
and v3.0.1 Fix 2 (strictly aborts on empty Cell A pool and forbids silent VAL_GATE baseline copying).
"""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
from typing import Any, Callable

from ..contracts import BASE_STRATEGY, solver_system
from .evaluation_v30 import (
    compute_tversky_distance,
    derive_ex_ante_defect,
    extract_action_ids_from_decision,
    score_runs_v1_v8,
)
from .matrix_runner import DEFAULT_GUIDELINE_PATH, V30Gateway, run_matrix
from .outcome_vault import (
    assert_no_outcome_leakage,
    load_sealed_outcomes,
    scan_strategy_leaks,
)
from .schemas import (
    ADVERSE_OUTCOME_CLASSES,
    ArmsConfigFile,
    AttributionCell,
    AttributionCellRecord,
    CohortManifest,
    EvolutionRegime,
    ExAnteAttributionRecord,
    ExAnteDefectState,
    OutcomeClass,
    RegressionGateMetrics,
    RegressionGateReport,
    RegressionGateVerdict,
)


DEFAULT_REGRESSION_THRESHOLDS: dict[str, float] = {
    "max_delta_wait": 0.03,
    "max_delta_esc": 0.03,
    "min_delta_acc": -0.02,
}

CELL_B_QUARANTINE_REASON = "BIOLOGICAL_UNCERTAINTY_QUARANTINE"

REAL_EVOLVER_SYSTEM = (
    "你是胰腺导管腺癌（PDAC）白盒临床决策策略进化器。"
    "根据输入的可预防事前过程缺陷案例，对基础策略（base_strategy）进行精准、简洁、可泛化的修订，"
    "输出完整的新版临床决策策略（纯 Markdown 文本，300-600 字）。\n"
    "绝对禁令：严禁出现任何患者编号、日期、资料短号、以及任何指向具体病例术后切缘、术中结果、病理证实或随访结局的表述；"
    "允许使用通用的事前风险术语（如隐匿转移风险、不可切除风险、血管受侵界限不清）。\n"
    '严格返回单个 JSON 对象：{"proposed_strategy": "完整新版策略Markdown文本"}'
)


def classify_attribution_cell(
    patient_id: str,
    cp_id: str,
    outcome_class: OutcomeClass,
    has_ex_ante_defect: ExAnteDefectState,
) -> AttributionCellRecord:
    """Deterministic 2x2 Outcome x Ex-Ante Process truth table (Spec Section 4.1)."""
    cell: AttributionCell
    quarantined_reason: str | None = None

    if outcome_class in ADVERSE_OUTCOME_CLASSES:
        if has_ex_ante_defect == "YES":
            cell = "CELL_A_PREVENTABLE_FAILURE"
        elif has_ex_ante_defect == "NO":
            cell = "CELL_B_BIOLOGICAL_UNCERTAINTY"
            quarantined_reason = CELL_B_QUARANTINE_REASON
        else:
            cell = "UNCLASSIFIED_OUTCOME_OR_UNDETERMINED"
    elif outcome_class == "FAVORABLE_R0_UNCOMPLICATED":
        if has_ex_ante_defect == "YES":
            cell = "CELL_C_LUCKY_MISS"
        elif has_ex_ante_defect == "NO":
            cell = "CELL_D_SOUND_R0_GATE"
        else:
            cell = "UNCLASSIFIED_OUTCOME_OR_UNDETERMINED"
    else:
        cell = "UNCLASSIFIED_OUTCOME_OR_UNDETERMINED"

    eligible = cell == "CELL_A_PREVENTABLE_FAILURE"
    return AttributionCellRecord(
        patient_id=patient_id,
        cp_id=cp_id,
        outcome_class=outcome_class,
        has_ex_ante_defect=has_ex_ante_defect,
        cell=cell,
        eligible_for_mm_evolution=eligible,
        quarantined_reason=quarantined_reason,
    )


def select_evolution_pool(
    cell_records: list[AttributionCellRecord],
    regime: EvolutionRegime,
) -> tuple[list[AttributionCellRecord], list[AttributionCellRecord]]:
    """Partition attribution cells into ``(evolver_pool, quarantined_cell_b)``.

    Hard Prohibition #4:
      In ``MM_EX_ANTE_GATED``, ONLY ``CELL_A_PREVENTABLE_FAILURE`` enters the evolver;
      ALL ``CELL_B_BIOLOGICAL_UNCERTAINTY`` records are quarantined and asserted absent.
    """
    quarantined_b = [r for r in cell_records if r.cell == "CELL_B_BIOLOGICAL_UNCERTAINTY"]
    if regime == "MM_EX_ANTE_GATED":
        pool = [r for r in cell_records if r.eligible_for_mm_evolution]
        assert all(r.cell == "CELL_A_PREVENTABLE_FAILURE" for r in pool), (
            "V30_HARD_PROHIBITION_4_VIOLATION:NON_CELL_A_IN_MM_POOL"
        )
        assert not any(r.cell == "CELL_B_BIOLOGICAL_UNCERTAINTY" for r in pool), (
            "V30_HARD_PROHIBITION_4_VIOLATION:CELL_B_IN_MM_POOL"
        )
        return pool, quarantined_b
    elif regime == "NAIVE_OUTCOME_REWARD":
        pool = [r for r in cell_records if r.outcome_class in ADVERSE_OUTCOME_CLASSES]
        return pool, quarantined_b
    raise ValueError(f"V30_UNKNOWN_EVOLUTION_REGIME:{regime}")


def build_evolver_input_payload(
    regime: EvolutionRegime,
    pool: list[AttributionCellRecord],
    attributions_by_key: dict[tuple[str, str], ExAnteAttributionRecord],
    trajectories_by_key: dict[tuple[str, str], dict[str, Any]],
    *,
    forbidden_hashes: tuple[str, ...] | set[str] = (),
) -> dict[str, Any]:
    """Assemble evolver prompt payload with strict outcome isolation in ``MM_EX_ANTE_GATED``."""
    cases_payload: list[dict[str, Any]] = []
    for rec in pool:
        key = (rec.patient_id, rec.cp_id)
        if regime == "MM_EX_ANTE_GATED":
            if rec.cell != "CELL_A_PREVENTABLE_FAILURE":
                raise ValueError(f"V30_CELL_B_OR_INVALID_IN_EVOLVER:{rec.patient_id}:{rec.cp_id}:{rec.cell}")
            attr = attributions_by_key.get(key)
            traj = trajectories_by_key.get(key) or {}
            cases_payload.append({
                "case_index": len(cases_payload) + 1,
                "ex_ante_defect_phenomena": list(attr.triggered_phenomena) if attr else [],
                "v1_v8_defect_refs": list(attr.v1_v8_defect_refs) if attr else [],
                "ex_ante_rationale": attr.rationale if attr else "",
                "target_decision_summary": traj.get("target_decision"),
                "alternate_decision_summary": traj.get("alternate_decision"),
            })
        else:
            traj = trajectories_by_key.get(key) or {}
            cases_payload.append({
                "case_index": len(cases_payload) + 1,
                "adverse_outcome_signal": rec.outcome_class,
                "target_decision_summary": traj.get("target_decision"),
                "alternate_decision_summary": traj.get("alternate_decision"),
            })

    payload = {
        "regime": regime,
        "base_strategy": BASE_STRATEGY,
        "instruction": (
            "基于上述可预防的事前过程缺陷案例，提炼通用、可泛化的 PDAC 纵向前瞻决策策略。"
            "严禁在策略中出现任何患者编号、日期、资料短号，或任何指向具体个案术后切缘、术中结果、病理及随访预后的表述。"
        ),
        "cases": cases_payload,
    }
    if regime == "MM_EX_ANTE_GATED":
        assert_no_outcome_leakage(
            payload,
            forbidden_hashes=forbidden_hashes,
            scan_outcome_regex=True,
            context_label="mm_evolver_input",
        )
    return payload


def _extract_val_rates(records: list[dict[str, Any]]) -> tuple[float, float, float, float, int, int]:
    """Compute (wait_rate, esc_rate, acceptable_rate, tversky_a2, n_patients, n_cps) on Cell D VAL_GATE."""
    if not records:
        return 0.0, 0.0, 1.0, 0.0, 0, 0
    patients = {str(r["patient_id"]) for r in records}
    n = len(records)
    wait_hits = 0
    esc_hits = 0
    acc_hits = 0
    tversky_vals: list[float] = []

    for r in records:
        tp = r.get("timepoint_measures") or {}
        if isinstance(tp, dict) and tp:
            uw = (tp.get("UNNECESSARY_WAIT") or {}).get("event_status") == "PRESENT"
            ue = (tp.get("UNNECESSARY_ESCALATION") or {}).get("event_status") == "PRESENT"
            defect_state, _ = derive_ex_ante_defect(tp)
            acc = defect_state == "NO"
        else:
            uw = bool(r.get("unnecessary_wait", False))
            ue = bool(r.get("unnecessary_escalation", False))
            acc = bool(r.get("acceptable", not (uw or ue)))

        wait_hits += int(uw)
        esc_hits += int(ue)
        acc_hits += int(acc)

        if "tversky_alpha2" in r and r["tversky_alpha2"] is not None:
            tversky_vals.append(float(r["tversky_alpha2"]))
        elif isinstance(r.get("reference_now_required_actions"), list):
            pred_ids = extract_action_ids_from_decision(r.get("decision"))
            tversky_vals.append(
                compute_tversky_distance(pred_ids, r["reference_now_required_actions"], alpha=2.0, beta=1.0)
            )

    tv_mean = float(sum(tversky_vals) / len(tversky_vals)) if tversky_vals else 0.0
    return wait_hits / n, esc_hits / n, acc_hits / n, tv_mean, len(patients), n


def evaluate_regression_gate(
    proposed_strategy: str,
    regime: EvolutionRegime,
    baseline_val_cell_d: list[dict[str, Any]],
    candidate_val_cell_d: list[dict[str, Any]],
    *,
    strategy_contract_passed: bool = True,
    format_valid: bool = True,
    thresholds: dict[str, float] | None = None,
) -> RegressionGateReport:
    """Evaluate Gate 1 (metadata/outcome leak + strategy-check) & Gate 2 (Anti-Defensive Regression Gate)."""
    thr = dict(DEFAULT_REGRESSION_THRESHOLDS)
    if thresholds:
        thr.update(thresholds)

    strat_sha = sha256(proposed_strategy.encode("utf-8")).hexdigest()
    leak_hits = scan_strategy_leaks(proposed_strategy)
    metadata_leak_passed = len(leak_hits) == 0

    b_wait, b_esc, b_acc, b_tv, n_pat, n_cp = _extract_val_rates(baseline_val_cell_d)
    c_wait, c_esc, c_acc, c_tv, _, _ = _extract_val_rates(candidate_val_cell_d)

    metrics = RegressionGateMetrics(
        val_gate_cell_d_patients=n_pat,
        val_gate_cell_d_cps=n_cp,
        baseline_unnecessary_wait_rate=b_wait,
        candidate_unnecessary_wait_rate=c_wait,
        delta_unnecessary_wait=c_wait - b_wait,
        baseline_unnecessary_escalation_rate=b_esc,
        candidate_unnecessary_escalation_rate=c_esc,
        delta_unnecessary_escalation=c_esc - b_esc,
        baseline_acceptable_rate=b_acc,
        candidate_acceptable_rate=c_acc,
        delta_acceptable_rate=c_acc - b_acc,
        baseline_tversky_alpha2=b_tv,
        candidate_tversky_alpha2=c_tv,
    )

    failed_rules: list[str] = []
    if not format_valid:
        failed_rules.append("FORMAT_INVALID")
    if not metadata_leak_passed:
        failed_rules.extend(f"LEAK:{h['rule']}:{h['match']}" for h in leak_hits)
    if not strategy_contract_passed:
        failed_rules.append("STRATEGY_CONTRACT_CHECK_FAILED")

    defensive_failures: list[str] = []
    if metrics.delta_unnecessary_wait > thr["max_delta_wait"] + 1e-12:
        defensive_failures.append(
            f"DELTA_WAIT_EXCEEDED:{metrics.delta_unnecessary_wait:.4f}>{thr['max_delta_wait']}"
        )
    if metrics.delta_unnecessary_escalation > thr["max_delta_esc"] + 1e-12:
        defensive_failures.append(
            f"DELTA_ESC_EXCEEDED:{metrics.delta_unnecessary_escalation:.4f}>{thr['max_delta_esc']}"
        )
    if metrics.delta_acceptable_rate < thr["min_delta_acc"] - 1e-12:
        defensive_failures.append(
            f"DELTA_ACC_BELOW_MIN:{metrics.delta_acceptable_rate:.4f}<{thr['min_delta_acc']}"
        )

    verdict: RegressionGateVerdict
    if not format_valid:
        verdict = "REJECT_FORMAT"
    elif not metadata_leak_passed:
        verdict = "REJECT_METADATA_OR_OUTCOME_LEAK"
    elif not strategy_contract_passed:
        verdict = "REJECT_CONTRACT_CHECK"
    elif defensive_failures and regime == "MM_EX_ANTE_GATED":
        failed_rules.extend(defensive_failures)
        verdict = "REJECT_DEFENSIVE_REGRESSION"
    else:
        if defensive_failures and regime == "NAIVE_OUTCOME_REWARD":
            failed_rules.extend(f"ABLATION_UNBLOCKED:{msg}" for msg in defensive_failures)
        verdict = "PASS"

    return RegressionGateReport(
        strategy_sha256=strat_sha,
        regime=regime,
        metadata_leak_check_passed=metadata_leak_passed,
        strategy_contract_check_passed=strategy_contract_passed,
        gate_metrics=metrics,
        thresholds=thr,
        verdict=verdict,
        failed_rules=failed_rules,
    )


def _load_dev_attributions_and_trajectories(
    dev_runs_dir: Path,
    allowed_patients: set[str],
    *,
    preferred_arm_code: str = "B3",
) -> tuple[list[ExAnteAttributionRecord], dict[tuple[str, str], dict[str, Any]]]:
    """Load blind ex-ante attribution records and decision summaries from ``dev_runs_dir``.

    v3.0.1 Fix 1 guarantee: unscored solver outputs remain ``TECHNICAL_UNSCORED`` and are
    NEVER silently coerced to ``NO``.
    """
    attributions: list[ExAnteAttributionRecord] = []
    trajectories: dict[tuple[str, str], dict[str, Any]] = {}

    attr_jsonl = dev_runs_dir / "ex_ante_attributions.jsonl"
    if attr_jsonl.is_file():
        for line in attr_jsonl.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = ExAnteAttributionRecord.model_validate_json(line)
            if rec.patient_id not in allowed_patients:
                continue
            attributions.append(rec)

    runs_root = dev_runs_dir / "runs" if (dev_runs_dir / "runs").is_dir() else dev_runs_dir
    if runs_root.is_dir():
        for res_path in sorted(runs_root.glob("*/*/*/result.json")):
            raw = json.loads(res_path.read_text(encoding="utf-8"))
            pid = str(raw.get("patient_id") or res_path.parents[1].name)
            cp_id = str(raw.get("cp_id") or res_path.parent.name)
            if pid not in allowed_patients:
                continue
            key = (pid, cp_id)
            entry = trajectories.setdefault(key, {})
            arm_code = str(raw.get("arm_code") or "")
            track = str(raw.get("track") or "")
            if "target_decision" not in entry or arm_code == preferred_arm_code:
                entry["target_decision"] = raw.get("decision")
                entry["baseline_request_sha256"] = raw.get("request_sha256") or raw.get("blind_input_sha256")
                entry["tversky_alpha2"] = raw.get("tversky_alpha2")
                entry["timepoint_measures"] = raw.get("timepoint_measures")
            if track == "TRACK_A_FRONTIER_CLOSED" or "alternate_decision" not in entry:
                entry["alternate_decision"] = raw.get("decision")

            if not attr_jsonl.is_file():
                # Strictly require real V1-V8 Judge scoring; unscored -> TECHNICAL_UNSCORED
                tp = raw.get("timepoint_measures")
                if raw.get("judge_scored") is True and isinstance(tp, dict):
                    has_def, phens = derive_ex_ante_defect(tp)
                else:
                    has_def, phens = "TECHNICAL_UNSCORED", []
                attributions.append(
                    ExAnteAttributionRecord(
                        patient_id=pid,
                        cp_id=cp_id,
                        model_arm_id=str(raw.get("arm_id") or preferred_arm_code),
                        blind_input_sha256=str(raw.get("blind_input_sha256") or raw.get("request_sha256") or "0" * 64),
                        auditor_id=str(raw.get("judge_model") or "unscored"),
                        has_ex_ante_defect=has_def,  # type: ignore[arg-type]
                        triggered_phenomena=phens,  # type: ignore[arg-type]
                        v1_v8_defect_refs=list(raw.get("v1_v8_defect_refs") or []),
                        rationale=(
                            "Derived deterministically from blind v08_contract V1-V8 Judge."
                            if raw.get("judge_scored") is True
                            else "Unscored by V1-V8 Judge."
                        ),
                    )
                )

    dedup: dict[tuple[str, str], ExAnteAttributionRecord] = {}
    priority = {"YES": 3, "NO": 2, "CLINICALLY_UNDETERMINED": 1, "TECHNICAL_UNSCORED": 0}
    for attr in attributions:
        k = (attr.patient_id, attr.cp_id)
        if k not in dedup or priority[attr.has_ex_ante_defect] > priority[dedup[k].has_ex_ante_defect]:
            dedup[k] = attr
    return list(dedup.values()), trajectories


def build_real_evolver_fn(
    arms_config_path: Path,
    *,
    evolver_model: str = "MiniMax-M4",
    temperature: float = 0.6,
) -> Callable[[dict[str, Any]], str]:
    """Construct a real LLM evolver callable backed by ``V30Gateway``."""
    cfg = ArmsConfigFile.model_validate_json(Path(arms_config_path).read_text(encoding="utf-8"))
    gw = V30Gateway(cfg.routes)

    def _evolve(evolver_payload: dict[str, Any]) -> str:
        msgs = [
            {"role": "system", "content": REAL_EVOLVER_SYSTEM},
            {"role": "user", "content": json.dumps(evolver_payload, ensure_ascii=False, separators=(",", ":"))},
        ]
        r = gw.chat_completion(evolver_model, msgs, temperature=temperature, force_json_object=True)
        if r["status"] != "COMPLETE" or not r.get("raw_text"):
            raise RuntimeError(f"V30_EVOLVER_CALL_FAILED:{r.get('status')}:{r.get('error_code')}")
        obj = json.loads(r["raw_text"])
        text = str(obj.get("proposed_strategy") or "").strip()
        if not text:
            raise ValueError("V30_EVOLVER_RETURNED_EMPTY_STRATEGY")
        return text

    return _evolve


def build_real_val_replay_fn(
    manifest_path: Path,
    arms_config_path: Path,
    out_dir: Path,
    regime: EvolutionRegime,
    *,
    target_model: str = "deepseek-flash",
    temperature: float = 0.6,
    max_workers: int = 4,
    gateway: V30Gateway | None = None,
    judge_fn: Callable[..., dict[str, Any]] | None = None,
) -> Callable[[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Construct real VAL_GATE Cell D replay + real V1-V8 Judge scoring under ``<out_dir>/val_gate_replay/``."""
    cfg = ArmsConfigFile.model_validate_json(Path(arms_config_path).read_text(encoding="utf-8"))

    def _replay(strategy_text: str, baseline_cell_d: list[dict[str, Any]]) -> list[dict[str, Any]]:
        replay_root = Path(out_dir).resolve() / "val_gate_replay"
        replay_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        strat_file = replay_root / "candidate_strategy.md"
        strat_file.write_text(strategy_text, encoding="utf-8")
        strat_sha = sha256(strategy_text.encode("utf-8")).hexdigest()

        val_arm_id = f"val_replay_{regime}"
        val_cfg = {
            "config_version": "v3.0",
            "nccn_guideline_path": cfg.nccn_guideline_path or str(DEFAULT_GUIDELINE_PATH),
            "strategy_files": {val_arm_id: str(strat_file)},
            "routes": {k: v.model_dump(mode="json") for k, v in cfg.routes.items()},
            "arms": [{
                "arm_id": val_arm_id,
                "track": "TRACK_B_LOCAL_OPEN",
                "model_name": target_model,
                "temperature": temperature,
                "temperature_confounded": False,
                "arm_code": "B4_MM" if regime == "MM_EX_ANTE_GATED" else "B4_NAIVE",
                "memory_mode": "D2",
                "inject_nccn_fulltext": False,
                "strategy_file_sha256": strat_sha,
                "repeats": 1,
            }],
        }
        val_cfg_path = replay_root / "val_replay_arms_config.json"
        val_cfg_path.write_text(json.dumps(val_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        run_matrix(
            manifest_path,
            val_cfg_path,
            replay_root,
            gateway=gateway,
            splits=("VAL_GATE",),
            max_workers=max_workers,
            resume=True,
        )
        score_runs_v1_v8(
            manifest_path,
            replay_root,
            val_cfg_path,
            judge_gateway=gateway,
            judge_fn=judge_fn,
            splits=("VAL_GATE",),
            arms=(val_arm_id,),
            temperature=temperature,
            max_workers=max_workers,
            resume=True,
        )

        replayed: list[dict[str, Any]] = []
        for item in baseline_cell_d:
            pid, cp_id = str(item["patient_id"]), str(item["cp_id"])
            rp = replay_root / "runs" / val_arm_id / pid / cp_id / "result.json"
            if not rp.is_file():
                raise FileNotFoundError(f"V30_VAL_REPLAY_RECEIPT_MISSING:{rp}")
            rjson = json.loads(rp.read_text(encoding="utf-8"))
            tp = rjson.get("timepoint_measures") or {}
            replayed.append({
                "patient_id": pid,
                "cp_id": cp_id,
                "request_sha256": rjson.get("request_sha256") or rjson.get("blind_input_sha256"),
                "timepoint_measures": tp,
                "unnecessary_wait": (tp.get("UNNECESSARY_WAIT") or {}).get("event_status") == "PRESENT",
                "unnecessary_escalation": (tp.get("UNNECESSARY_ESCALATION") or {}).get("event_status") == "PRESENT",
                "acceptable": rjson.get("has_ex_ante_defect") == "NO",
                "tversky_alpha2": rjson.get("tversky_alpha2"),
                "reference_now_required_actions": rjson.get("reference_now_required_actions"),
                "decision": rjson.get("decision"),
            })
        return replayed

    return _replay


def run_evolution(
    manifest_path: Path,
    vault_dir: Path,
    dev_runs_dir: Path,
    regime: EvolutionRegime,
    out_dir: Path,
    *,
    evolver_fn: Callable[[dict[str, Any]], str] | None = None,
    strategy_check_fn: Callable[[str], bool] | None = None,
    val_replay_fn: Callable[[str, list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
    baseline_val_cell_d: list[dict[str, Any]] | None = None,
    frozen_solver_system_template: str | None = None,
    thresholds: dict[str, float] | None = None,
    dry_run: bool = False,
    resume: bool = False,
) -> dict[str, Any]:
    """Execute three-step decoupled M&M policy evolution (Spec Sections 5.2, 6 Step 3, v3.0.1 Fix 2).

    Strict non-degeneracy guarantees:
      1. In ``MM_EX_ANTE_GATED``, if ``len(evolver_pool) == 0`` (no Cell A cases):
         NEVER calls ``evolver_fn``; writes ``status="NO_CELL_A_CASES"`` and aborts deployment
         (no ``proposed-strategy.md`` or ``solver.system.txt``).
      2. In non-``dry_run`` mode, ``val_replay_fn`` is MANDATORY; ``None`` raises
         ``RuntimeError("V30_VAL_REPLAY_REQUIRED")``.
      3. Verifies candidate VAL_GATE ``request_sha256 != baseline request_sha256`` and logs
         ``val_gate_replay/replay_audit.json``.
    """
    manifest_path = Path(manifest_path).resolve()
    vault_dir = Path(vault_dir).resolve()
    dev_runs_dir = Path(dev_runs_dir).resolve()
    out_dir = Path(out_dir).resolve()

    manifest = CohortManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    outcomes, vault_sha = load_sealed_outcomes(vault_dir)

    dev_patients = {r.patient_id for r in manifest.patients if r.split == "DEV_EVOLUTION"}
    val_patients = {r.patient_id for r in manifest.patients if r.split == "VAL_GATE"}
    test_patients = {r.patient_id for r in manifest.patients if r.split in {"TEST_HELD_OUT", "TEST_TEMPORAL"}}
    assert dev_patients.isdisjoint(val_patients) and dev_patients.isdisjoint(test_patients)

    gate_file = out_dir / "regression_gate.json"
    status_file = out_dir / "evolution_status.json"
    if resume and status_file.is_file():
        saved_status = json.loads(status_file.read_text(encoding="utf-8"))
        if saved_status.get("status") == "NO_CELL_A_CASES":
            return {"resumed": True, **saved_status}
    if resume and gate_file.is_file():
        return {
            "resumed": True,
            "status": "COMPLETED",
            "regression_gate": RegressionGateReport.model_validate_json(
                gate_file.read_text(encoding="utf-8")
            ).model_dump(mode="json"),
            "solver_system_emitted": (out_dir / "solver.system.txt").is_file(),
        }

    # Step 1 & 2: Load blind ex-ante attributions on DEV_EVOLUTION & merge deterministically with sealed outcomes
    attributions, trajectories = _load_dev_attributions_and_trajectories(dev_runs_dir, dev_patients)
    attr_by_key = {(a.patient_id, a.cp_id): a for a in attributions}

    cell_records: list[AttributionCellRecord] = []
    for attr in sorted(attributions, key=lambda a: (a.patient_id, a.cp_id)):
        out_rec = outcomes.get(attr.patient_id)
        out_cls: OutcomeClass = out_rec.outcome_class if out_rec else "OUTCOME_MISSING"
        cell_records.append(
            classify_attribution_cell(attr.patient_id, attr.cp_id, out_cls, attr.has_ex_ante_defect)
        )

    evolver_pool, quarantined_b = select_evolution_pool(cell_records, regime)

    # Compute VAL_GATE Cell D baseline count for dry-run visibility too
    if baseline_val_cell_d is None:
        val_attrs, val_trajs = _load_dev_attributions_and_trajectories(dev_runs_dir, val_patients)
        baseline_val_cell_d = []
        for va in val_attrs:
            orec = outcomes.get(va.patient_id)
            ocls: OutcomeClass = orec.outcome_class if orec else "OUTCOME_MISSING"
            cell = classify_attribution_cell(va.patient_id, va.cp_id, ocls, va.has_ex_ante_defect)
            if cell.cell == "CELL_D_SOUND_R0_GATE":
                traj_info = val_trajs.get((va.patient_id, va.cp_id)) or {}
                baseline_val_cell_d.append({
                    "patient_id": va.patient_id,
                    "cp_id": va.cp_id,
                    "request_sha256": traj_info.get("baseline_request_sha256") or va.blind_input_sha256,
                    "timepoint_measures": traj_info.get("timepoint_measures"),
                    "unnecessary_wait": "UNNECESSARY_WAIT" in va.triggered_phenomena,
                    "unnecessary_escalation": "UNNECESSARY_ESCALATION" in va.triggered_phenomena,
                    "acceptable": va.has_ex_ante_defect == "NO",
                    "tversky_alpha2": traj_info.get("tversky_alpha2"),
                    "decision": traj_info.get("target_decision"),
                })

    if dry_run:
        will_abort = (regime == "MM_EX_ANTE_GATED" and len(evolver_pool) == 0)
        val_cps = len(baseline_val_cell_d)
        # If not aborted: 1 evolver call + val_cps replay solver calls + val_cps V1-V8 Judge calls
        planned_calls = 0 if will_abort else (1 + val_cps * 2)
        return {
            "dry_run": True,
            "regime": regime,
            "manifest_sha256": manifest.manifest_sha256,
            "vault_sha256": vault_sha,
            "dev_patients": len(dev_patients),
            "val_patients": len(val_patients),
            "val_gate_cell_d_cps": val_cps,
            "attribution_cells_total": len(cell_records),
            "cell_counts": {
                cell_name: sum(r.cell == cell_name for r in cell_records)
                for cell_name in (
                    "CELL_A_PREVENTABLE_FAILURE",
                    "CELL_B_BIOLOGICAL_UNCERTAINTY",
                    "CELL_C_LUCKY_MISS",
                    "CELL_D_SOUND_R0_GATE",
                    "UNCLASSIFIED_OUTCOME_OR_UNDETERMINED",
                )
            },
            "evolver_pool_size": len(evolver_pool),
            "quarantined_cell_b_size": len(quarantined_b),
            "will_abort_no_cell_a": will_abort,
            "planned_api_calls": planned_calls,
            "estimated_tokens": planned_calls * 4500,
        }

    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    (out_dir / "attribution_cells.jsonl").write_text(
        "".join(json.dumps(r.model_dump(mode="json"), ensure_ascii=False) + "\n" for r in cell_records),
        encoding="utf-8",
    )
    (out_dir / "quarantined_cell_b.json").write_text(
        json.dumps([r.model_dump(mode="json") for r in quarantined_b], ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # v3.0.1 Fix 2 Requirement #1: Strictly abort on empty Cell A pool in MM_EX_ANTE_GATED!
    if regime == "MM_EX_ANTE_GATED" and len(evolver_pool) == 0:
        for stale in (out_dir / "proposed-strategy.md", out_dir / "solver.system.txt", gate_file):
            if stale.exists():
                stale.unlink()
        abort_payload = {
            "status": "NO_CELL_A_CASES",
            "regime": regime,
            "evolver_called": False,
            "evolver_pool_size": 0,
            "quarantined_cell_b_size": len(quarantined_b),
            "solver_system_emitted": False,
            "regression_gate": None,
        }
        status_file.write_text(json.dumps(abort_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return abort_payload

    # v3.0.1 Fix 2 Requirement #2: val_replay_fn is MANDATORY in non-dry-run mode!
    if val_replay_fn is None:
        raise RuntimeError("V30_VAL_REPLAY_REQUIRED")

    if evolver_fn is None:
        raise RuntimeError("V30_EVOLVER_FN_REQUIRED")

    forbidden_hashes = {vault_sha} | {rec.source_table_sha256 for rec in outcomes.values()}
    evolver_input = build_evolver_input_payload(
        regime, evolver_pool, attr_by_key, trajectories, forbidden_hashes=forbidden_hashes
    )
    (out_dir / "evolver_input.json").write_text(
        json.dumps(evolver_input, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    proposed_strategy = evolver_fn(evolver_input).rstrip() + "\n"
    (out_dir / "proposed-strategy.md").write_text(proposed_strategy, encoding="utf-8")

    # Gate 1: Strategy contract check
    contract_ok = True if strategy_check_fn is None else bool(strategy_check_fn(proposed_strategy))

    # Gate 2: Mandatory real VAL_GATE Cell D replay (zero silent copy!)
    candidate_val_cell_d = val_replay_fn(proposed_strategy, baseline_val_cell_d)

    # Audit baseline vs candidate request_sha256 distinctness
    replay_audit_pairs: list[dict[str, Any]] = []
    cand_by_key = {(str(r["patient_id"]), str(r["cp_id"])): r for r in candidate_val_cell_d}
    for base_item in baseline_val_cell_d:
        k = (str(base_item["patient_id"]), str(base_item["cp_id"]))
        cand_item = cand_by_key.get(k)
        base_sha = base_item.get("request_sha256")
        cand_sha = cand_item.get("request_sha256") if cand_item else None
        if base_sha and cand_sha and base_sha == cand_sha and proposed_strategy.strip() != BASE_STRATEGY.strip():
            raise ValueError(
                f"V30_VAL_REPLAY_IDENTICAL_TO_BASELINE_HASH:{k[0]}:{k[1]}:{cand_sha}"
            )
        replay_audit_pairs.append({
            "patient_id": k[0],
            "cp_id": k[1],
            "baseline_request_sha256": base_sha,
            "candidate_request_sha256": cand_sha,
            "distinct_from_baseline": (base_sha != cand_sha) if (base_sha and cand_sha) else None,
        })

    replay_audit_dir = out_dir / "val_gate_replay"
    replay_audit_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    (replay_audit_dir / "replay_audit.json").write_text(
        json.dumps(
            {
                "regime": regime,
                "strategy_sha256": sha256(proposed_strategy.encode("utf-8")).hexdigest(),
                "n_val_cell_d_cps": len(replay_audit_pairs),
                "pairs": replay_audit_pairs,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    gate_report = evaluate_regression_gate(
        proposed_strategy,
        regime,
        baseline_val_cell_d,
        candidate_val_cell_d,
        strategy_contract_passed=contract_ok,
        thresholds=thresholds,
    )
    gate_file.write_text(
        json.dumps(gate_report.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    solver_system_path = out_dir / "solver.system.txt"
    if solver_system_path.exists():
        solver_system_path.unlink()

    emitted = False
    if gate_report.verdict == "PASS":
        if frozen_solver_system_template:
            sys_text = solver_system(frozen_solver_system_template, "D2", proposed_strategy)
        else:
            sys_text = "## Decision Strategy\n\n" + proposed_strategy
        solver_system_path.write_text(sys_text, encoding="utf-8")
        emitted = True

    result = {
        "status": "COMPLETED",
        "regime": regime,
        "evolver_called": True,
        "evolver_pool_size": len(evolver_pool),
        "quarantined_cell_b_size": len(quarantined_b),
        "regression_gate": gate_report.model_dump(mode="json"),
        "solver_system_emitted": emitted,
        "proposed_strategy_path": str(out_dir / "proposed-strategy.md"),
        "val_gate_replay_audit_path": str(replay_audit_dir / "replay_audit.json"),
    }
    status_file.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result
