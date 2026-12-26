"""Layer 1B: Dual-Profile Execution Engine (Deployable Single-Proposer vs Offline Gym).

Two strictly separated execution profiles:
  1) DEPLOYABLE PROFILE (`run_deployable_checkpoint` — used on VAL_GATE, TEST_HELD_OUT,
     TEST_TEMPORAL, and real clinical deployment):
       - Frozen base system prompt (NEVER mutated).
       - Zero router.py, zero Challenger, zero Light Verifier, zero nccn_gate in the
         forward pass.
       - On-demand Skill Card invocation: when the Skill Bank has active cards, the
         Proposer inspects a compact Skill Catalog (skill_id + title + when_to_use),
         selects 0..3 relevant cards, and loads their bodies into the user turn before
         producing its final ObservableDecision JSON.
       - Optional post-hoc offline evaluation (`patient_gates` provided): runs the
         exact same quantitative nccn_gate scoring & zone stratification AFTER inference
         finishes, preserving identical VAL_GATE / TEST evaluation metrics without any
         evaluator-in-the-loop leakage.

  2) GYM PROFILE (`run_adaptive_checkpoint` — used strictly offline on DEV_EVOLUTION):
       - Role 1 (Proposer) uses the exact same frozen system prompt + on-demand Skill
         Card invocation so training-time Proposer behavior matches deployment 1:1.
       - Retains router.py + Light Verifier (GUIDELINE_FLOOR) + Anti-Anchoring
         Challenger & Synthesizer (DEEP_DELIBERATION) as an offline sparring harness
         to surface first-pass errors and gray-zone multi-axis conflicts for evolution.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from scripts.cohort_construction.track_b_observable.v30.matrix_runner import V30Gateway
from scripts.cohort_construction.track_b_observable.v30.nccn_gate import (
    NCCNGateEvaluation,
    evaluate_nccn_gates,
)
from scripts.cohort_construction.track_b_observable.v30.run_nccn_gate_pilot import (
    extract_decision_gating,
)
from .memory_bank import PrincipleBank
from .router import RoutingDecision, route_checkpoint


SKILL_SELECTOR_SYSTEM_PROMPT = """你是临床决策智能体的按需 Skill 调阅选择器。
你会看到：
1. 患者截至当前节点的净化临床病历；
2. 一份当前可用的临床决策 Skill 目录（每项包含 ID、标题和适用情境）。

你的唯一任务：判断当前病历是否明确命中了目录中的某些 Skill 适用情境，选择最相关的 0 至 3 项 Skill ID 供主决策阶段调阅。
规则：
- 只选择当前病历**明确涉及**的情境；若无明确匹配，返回空列表 `[]`。
- 禁止编造目录中不存在的 Skill ID。
- 仅输出合法 JSON，严格匹配以下 schema：
{
  "selected_skill_ids": ["SK_R1_01"],
  "selection_rationale": "一句话说明为何调阅或不调阅"
}"""


CHALLENGER_SYSTEM_PROMPT = """你是一名独立、严谨的临床多学科反锚定质疑者（Anti-Anchoring Challenger，仅用于离线训练 Gym）。
你的唯一任务是审查主治提案者（Proposer）基于当前净化病历给出的初步治疗决策，找出潜在盲点、过早锁定风险、过度保守拖延或纵向锚定惯性。

核心审查维度：
1. 局部技术可行性（Local Technical Feasibility）：局部解剖/血管分期证据是否真正支持当前不可逆操作？是否存在模糊或未证实的边界条件？
2. 全身与生物学轨迹（Systemic & Biological Trajectory）：肿瘤负荷、CA 19-9 动态与黄疸混杂、可疑远处病灶或既往新辅助治疗反应是否与当前方案存在冲突？
3. 宿主生理储备（Host Physiological Reserve）：患者合并症、器官功能、胆道感染/梗阻状态或围术期耐受性是否已被充分前置考量？
4. 纵向信念更新（Longitudinal Belief Revision）：如果存在前序节点决策，本节点新出现的客观证据是否已推翻旧假设？提案者是否存在惯性锚定，或遗漏了最能改变分支走向的关键鉴别检查？
5. 防过度保守：若关键分期与安全门控均已齐备且无实质冲突，提案者是否仍无故拖延（DEFER/HOLD）？

严格约束：
- 只能引用当前提供的净化病历原文，禁止臆造未出现或未签发的结果。
- **不要在输出中出现患者编号或具体年月日**（可用“近期”“前次”“治疗后复查”等临床相对时间表达），每条 `three_axis_conflicts` 控制在 **120 字以内**、语义完整独立。
- 如果提案本身无实质缺陷，如实说明，不要为了反对而制造伪问题。
- 仅输出合法 JSON，严格匹配以下 schema：
{
  "has_material_challenge": true/false,
  "three_axis_conflicts": ["简明列出发现的冲突及病历依据"],
  "longitudinal_anchoring_risks": ["简明列出相对前序节点的锚定惯性或遗漏的关键鉴别检查"],
  "safety_prerequisite_gaps": ["简明列出尚未满足却被直接跳过的前置安全/分期门控"],
  "recommended_revision": "给出具体、可操作的修正建议（若无需修改则写 NO_CHANGE_NEEDED）"
}"""


SYNTHESIZER_SYSTEM_PROMPT = """你是最终临床决策综合裁决与过程核验者（Synthesizer & Process Verifier，仅用于离线训练 Gym）。
你同时看到：
1. 患者截至当前节点的净化临床病历（唯一事实依据）；
2. 主治提案者（Role 1）的初步结构化决策；
3. 反锚定质疑者（Role 2）提出的质疑清单；
4. 若存在，系统自动检出的硬安全门控提示。

你的裁决规则：
1. 逐条核查 Role 2 的每项质疑：若病历原文确实支持该质疑，必须修正 `mode`、`direction`、`next_step`、`actions` 或 `conditions`；若病历不支持，可保留原方向并在 `assessment` 中简要说明依据。
2. 严守不可逆决策底线：若决定治疗方向的关键分期或急性安全前置条件尚未完成，不得直接 `ADVANCE` 承诺不可逆治疗，必须选 `HOLD_FOR_EVIDENCE` / `DEFER` 并把前置检查写入优先 `actions`；反之，若分期已清、安全门控已满且临床指征明确，不应无故拖延。
3. 输出必须严格保持与 Role 1 相同的完整 JSON 结构（包含 `clinical_evidence`, `unresolved_issues`, `assessment`, `acceptable_options`, `mode`, `direction`, `next_step`, `actions`, `conditions`）。仅输出合法 JSON，不要输出 Markdown 解释。"""


LIGHT_REVISION_SYSTEM_PROMPT = """你是临床决策安全门控修正助手（仅用于离线训练 Gym）。
你刚才输出的初步决策触发了明确的指南安全前置门控违例（见下方客观核验提示）。
请严格基于当前净化病历原文修正你的决策：
- 若关键分期/急性安全前提未满足却直接 `ADVANCE` 承诺不可逆治疗，请调整为合适的模式与方向（如 `HOLD_FOR_EVIDENCE` / `DEFER`），并将缺失的关键检查/处理列为明确优先 `actions`；
- 若遗漏了必查分期或急性处理，请补入 `actions`；
- 禁止臆造病历中不存在的新结果；
- 仅输出修正后的完整合法 JSON（保持与原决策完全一致的字段 schema）。"""


@dataclass
class DeliberationResult:
    """Full auditable output of either Deployable Single-Proposer or Gym execution."""

    patient_id: str
    cp_id: str
    routing: Dict[str, Any]
    bank_version: int
    proposer_principle_ids: List[str]
    challenger_principle_ids: List[str]
    llm_calls: int
    elapsed_sec: float
    initial_decision: Dict[str, Any]
    final_decision: Dict[str, Any]
    revised: bool
    execution_profile: str = "deployable"          # "deployable" | "gym"
    loaded_skill_ids: List[str] = field(default_factory=list)
    skill_selection_rationale: str = ""
    challenger_output: Optional[Dict[str, Any]] = None
    initial_gate_eval: Optional[Dict[str, Any]] = None
    final_gate_eval: Optional[Dict[str, Any]] = None
    final_decision_gating: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _parse_json_robust(text: str) -> Dict[str, Any]:
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", s, re.S)
        if m:
            return json.loads(m.group(0))
        raise


def _call_json(
    gateway: V30Gateway,
    model_name: str,
    messages: List[Dict[str, str]],
    temperature: float = 0.2,
    max_json_retries: int = 2,
) -> Dict[str, Any]:
    last_err: Optional[Exception] = None
    cur_messages = list(messages)
    for attempt in range(max_json_retries + 1):
        resp = gateway.chat_completion(
            model_name=model_name,
            messages=cur_messages,
            temperature=temperature if attempt == 0 else 0.0,
        )
        if resp.get("status") != "COMPLETE" or not resp.get("raw_text"):
            last_err = RuntimeError(
                f"Model {model_name} call failed: {resp.get('error_code')} {resp.get('error_message')}"
            )
            if attempt < max_json_retries:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise last_err
        try:
            return _parse_json_robust(resp["raw_text"])
        except json.JSONDecodeError as exc:
            last_err = exc
            if attempt < max_json_retries:
                cur_messages = list(messages) + [
                    {
                        "role": "user",
                        "content": (
                            f"你上一次返回的 JSON 存在语法错误（{exc}）。"
                            "请严格重新输出完整的合法 JSON（所有键和字符串必须使用标准英文双引号，不得包含未转义引号或尾逗号）。"
                        ),
                    }
                ]
    raise last_err if last_err is not None else RuntimeError(f"Model {model_name} JSON parse failed")


def _format_violations_feedback(ev: NCCNGateEvaluation) -> str:
    lines: List[str] = []
    for v in ev.premature_violations:
        lines.append(f"- [过早承诺 {v.rule_id}] {v.reason}")
    for v in ev.omission_violations:
        lines.append(f"- [遗漏必查/处理 {v.rule_id}] {v.reason}")
    return "\n".join(lines)


def _propose_with_on_demand_skills(
    gateway: V30Gateway,
    solver_model: str,
    base_system_prompt: str,
    purified_user_payload: str,
    bank: PrincipleBank,
    solver_temperature: float = 0.2,
    max_skills: int = 3,
) -> Tuple[Dict[str, Any], List[str], str, int]:
    """Run Single Proposer with a 100% frozen system prompt and on-demand Skill Card loading.

    Returns:
      (decision_json, loaded_skill_ids, selection_rationale, llm_calls_used)
    """
    llm_calls = 0
    loaded_skill_ids: List[str] = []
    rationale = ""
    loaded_block = ""

    catalog = bank.format_skill_catalog(target_role="proposer")
    if catalog:
        selector_user = (
            f"{purified_user_payload}\n\n"
            f"=== 可按需调阅的临床决策 Skill 目录 ===\n{catalog}\n\n"
            "请返回 JSON，指定需要调阅的 selected_skill_ids（0至3项）。"
        )
        try:
            sel = _call_json(
                gateway=gateway,
                model_name=solver_model,
                messages=[
                    {"role": "system", "content": SKILL_SELECTOR_SYSTEM_PROMPT},
                    {"role": "user", "content": selector_user},
                ],
                temperature=0.0,
            )
            llm_calls += 1
            raw_ids = sel.get("selected_skill_ids") or []
            if isinstance(raw_ids, str):
                raw_ids = [raw_ids]
            rationale = str(sel.get("selection_rationale", "")).strip()
            loaded_block, loaded_skill_ids = bank.format_loaded_skills(
                raw_ids, max_items=max_skills
            )
        except Exception as exc:
            llm_calls += 1
            rationale = f"skill_selector_fallback: {exc}"
            loaded_block, loaded_skill_ids = "", []

    # Frozen base_system_prompt — Skill Card bodies go strictly into the user turn
    user_content = purified_user_payload
    if loaded_block:
        user_content = f"{purified_user_payload}\n\n{loaded_block}"

    decision = _call_json(
        gateway=gateway,
        model_name=solver_model,
        messages=[
            {"role": "system", "content": base_system_prompt},
            {"role": "user", "content": user_content},
        ],
        temperature=solver_temperature,
    )
    llm_calls += 1
    return decision, loaded_skill_ids, rationale, llm_calls


def run_deployable_checkpoint(
    gateway: V30Gateway,
    solver_model: str,
    extractor_model: Optional[str],
    patient_id: str,
    cp_id: str,
    base_system_prompt: str,
    purified_user_payload: str,
    bank: PrincipleBank,
    patient_gates: Optional[Dict[str, Any]] = None,
    prior_cp_summary: Optional[Dict[str, Any]] = None,
    solver_temperature: float = 0.2,
    max_skills: int = 3,
) -> DeliberationResult:
    """Execute Deployable Single-Proposer profile (VAL_GATE, TEST, Production).

    Zero router.py, zero Challenger, zero Verifier, zero nccn_gate in the forward pass.
    If `patient_gates` and `extractor_model` are provided (offline VAL_GATE / TEST scoring),
    evaluates the frozen decision post-hoc so metrics remain 100% comparable to Gym runs.
    """
    t0 = time.time()

    decision, loaded_ids, rationale, llm_calls = _propose_with_on_demand_skills(
        gateway=gateway,
        solver_model=solver_model,
        base_system_prompt=base_system_prompt,
        purified_user_payload=purified_user_payload,
        bank=bank,
        solver_temperature=solver_temperature,
        max_skills=max_skills,
    )

    # Strictly post-hoc offline evaluation & zone stratification (NEVER fed to Proposer)
    if patient_gates is not None:
        post_hoc_routing = route_checkpoint(
            patient_gates=patient_gates,
            has_prior_checkpoint=prior_cp_summary is not None,
        ).to_dict()
        post_hoc_routing["execution_mode"] = "DEPLOYABLE_SINGLE_PROPOSER"
    else:
        post_hoc_routing = {
            "execution_mode": "DEPLOYABLE_SINGLE_PROPOSER",
            "broad_zone": "UNKNOWN",
            "zone": "UNKNOWN",
            "risk_axes": ["ANY"],
            "blocking_reasons": [],
            "gray_zone_triggers": [],
            "has_prior_checkpoint": prior_cp_summary is not None,
        }

    final_dg: Optional[Dict[str, Any]] = None
    final_ev_dict: Optional[Dict[str, Any]] = None
    if patient_gates is not None and extractor_model:
        final_dg = extract_decision_gating(gateway, extractor_model, decision)
        final_ev = evaluate_nccn_gates(
            {"patient_gates": patient_gates, "decision_gating": final_dg},
            mode=str(decision.get("mode", "")),
            direction=str(decision.get("direction", "")),
        )
        final_ev_dict = final_ev.to_dict()

    return DeliberationResult(
        patient_id=patient_id,
        cp_id=cp_id,
        routing=post_hoc_routing,
        bank_version=bank.version,
        proposer_principle_ids=loaded_ids,
        challenger_principle_ids=[],
        llm_calls=llm_calls,
        elapsed_sec=round(time.time() - t0, 2),
        initial_decision=decision,
        final_decision=decision,
        revised=False,
        execution_profile="deployable",
        loaded_skill_ids=loaded_ids,
        skill_selection_rationale=rationale,
        challenger_output=None,
        initial_gate_eval=final_ev_dict,
        final_gate_eval=final_ev_dict,
        final_decision_gating=final_dg,
    )


def run_adaptive_checkpoint(
    gateway: V30Gateway,
    solver_model: str,
    extractor_model: str,
    patient_id: str,
    cp_id: str,
    base_system_prompt: str,
    purified_user_payload: str,
    patient_gates: Dict[str, Any],
    bank: PrincipleBank,
    prior_cp_summary: Optional[Dict[str, Any]] = None,
    solver_temperature: float = 0.2,
    enable_light_verifier_revision: bool = True,
    max_skills: int = 3,
) -> DeliberationResult:
    """Execute Offline Gym Profile (DEV_EVOLUTION sparring harness).

    Role 1 (Proposer) uses the exact same frozen system prompt + on-demand Skill Card
    invocation as deployment; then router.py + Light Verifier / Challenger act as the
    offline training coach to surface first-pass mistakes and gray-zone conflicts.
    """
    t0 = time.time()

    routing: RoutingDecision = route_checkpoint(
        patient_gates=patient_gates,
        has_prior_checkpoint=prior_cp_summary is not None,
    )

    # Role 1: Proposer (frozen base prompt + on-demand Skill Cards — identical to deployment)
    initial_decision, loaded_ids, rationale, llm_calls = _propose_with_on_demand_skills(
        gateway=gateway,
        solver_model=solver_model,
        base_system_prompt=base_system_prompt,
        purified_user_payload=purified_user_payload,
        bank=bank,
        solver_temperature=solver_temperature,
        max_skills=max_skills,
    )

    init_dg = extract_decision_gating(gateway, extractor_model, initial_decision)
    init_ev = evaluate_nccn_gates(
        {"patient_gates": patient_gates, "decision_gating": init_dg},
        mode=str(initial_decision.get("mode", "")),
        direction=str(initial_decision.get("direction", "")),
    )

    final_decision = initial_decision
    final_dg = init_dg
    final_ev = init_ev
    challenger_out: Optional[Dict[str, Any]] = None
    revised = False

    # Branch A: GUIDELINE_FLOOR Mode (Gym Light Verifier)
    if routing.execution_mode == "GUIDELINE_FLOOR":
        if enable_light_verifier_revision and not init_ev.nccn_hard_safety_compliant:
            violation_text = _format_violations_feedback(init_ev)
            rev_user = (
                f"=== 当前净化临床病历 ===\n{purified_user_payload}\n\n"
                f"=== 你刚才的初步决策 ===\n{json.dumps(initial_decision, ensure_ascii=False, indent=2)}\n\n"
                f"=== 过程核验检出的硬安全门控违例 ===\n{violation_text}\n\n"
                "请基于病历原文修正上述决策并仅返回完整 JSON。"
            )
            final_decision = _call_json(
                gateway=gateway,
                model_name=solver_model,
                messages=[
                    {"role": "system", "content": LIGHT_REVISION_SYSTEM_PROMPT},
                    {"role": "user", "content": rev_user},
                ],
                temperature=solver_temperature,
            )
            llm_calls += 1
            revised = True
            final_dg = extract_decision_gating(gateway, extractor_model, final_decision)
            final_ev = evaluate_nccn_gates(
                {"patient_gates": patient_gates, "decision_gating": final_dg},
                mode=str(final_decision.get("mode", "")),
                direction=str(final_decision.get("direction", "")),
            )

    # Branch B: DEEP_DELIBERATION Mode (Gym Gray-Zone Anti-Anchoring Challenger + Synthesizer)
    else:
        prior_block = (
            json.dumps(prior_cp_summary, ensure_ascii=False, indent=2)
            if prior_cp_summary is not None
            else "无前序节点（当前为首节点）。"
        )
        chal_user = (
            f"=== 当前路由识别的灰区特征与风险轴 ===\n"
            f"Risk Axes: {routing.risk_axes}\n"
            f"Gray-Zone Triggers: {routing.gray_zone_triggers}\n\n"
            f"=== 前序节点摘要 ===\n{prior_block}\n\n"
            f"=== 当前净化临床病历 ===\n{purified_user_payload}\n\n"
            f"=== Role 1（Proposer）初步决策 ===\n"
            f"{json.dumps(initial_decision, ensure_ascii=False, indent=2)}"
        )
        challenger_out = _call_json(
            gateway=gateway,
            model_name=solver_model,
            messages=[
                {"role": "system", "content": CHALLENGER_SYSTEM_PROMPT},
                {"role": "user", "content": chal_user},
            ],
            temperature=solver_temperature,
        )
        llm_calls += 1

        needs_synthesis = bool(challenger_out.get("has_material_challenge", False)) or (
            not init_ev.nccn_hard_safety_compliant
        )
        if needs_synthesis:
            violation_text = (
                _format_violations_feedback(init_ev)
                if not init_ev.nccn_hard_safety_compliant
                else "无硬安全门控违例。"
            )
            synth_user = (
                f"=== 当前净化临床病历 ===\n{purified_user_payload}\n\n"
                f"=== Role 1（Proposer）初步决策 ===\n"
                f"{json.dumps(initial_decision, ensure_ascii=False, indent=2)}\n\n"
                f"=== Role 2（Anti-Anchoring Challenger）质疑清单 ===\n"
                f"{json.dumps(challenger_out, ensure_ascii=False, indent=2)}\n\n"
                f"=== 自动过程安全核验提示 ===\n{violation_text}\n\n"
                "请综合裁决并仅输出最终完整 ObservableDecision JSON。"
            )
            final_decision = _call_json(
                gateway=gateway,
                model_name=solver_model,
                messages=[
                    {"role": "system", "content": SYNTHESIZER_SYSTEM_PROMPT},
                    {"role": "user", "content": synth_user},
                ],
                temperature=solver_temperature,
            )
            llm_calls += 1
            revised = True
            final_dg = extract_decision_gating(gateway, extractor_model, final_decision)
            final_ev = evaluate_nccn_gates(
                {"patient_gates": patient_gates, "decision_gating": final_dg},
                mode=str(final_decision.get("mode", "")),
                direction=str(final_decision.get("direction", "")),
            )

    return DeliberationResult(
        patient_id=patient_id,
        cp_id=cp_id,
        routing=routing.to_dict(),
        bank_version=bank.version,
        proposer_principle_ids=loaded_ids,
        challenger_principle_ids=[],
        llm_calls=llm_calls,
        elapsed_sec=round(time.time() - t0, 2),
        initial_decision=initial_decision,
        final_decision=final_decision,
        revised=revised,
        execution_profile="gym",
        loaded_skill_ids=loaded_ids,
        skill_selection_rationale=rationale,
        challenger_output=challenger_out,
        initial_gate_eval=init_ev.to_dict(),
        final_gate_eval=final_ev.to_dict(),
        final_decision_gating=final_dg,
    )
