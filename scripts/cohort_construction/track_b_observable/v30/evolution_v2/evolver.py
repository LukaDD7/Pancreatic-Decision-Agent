"""Layer 2: Offline Structural Consolidation (Gym -> Skill Cards) & Quantitative VAL_GATE.

Harvests verifiable, outcome-unconfounded process failure signals from the offline
DEV_EVOLUTION Gym trajectories:
  1) SAFETY_PREMATURE / FIRST_PASS_PREMATURE_CORRECTED (hard safety gates G1-G6)
  2) SAFETY_OMISSION / FIRST_PASS_OMISSION_CORRECTED (mandatory workup/stabilization)
  3) GRAY_ZONE_CHALLENGER_CORRECTION (Gym Challenger catches multi-axis conflicts)
  4) OVER_CONSERVATIVE_STALL (GUIDELINE_DETERMINATE_CLEAR CP fails to ADVANCE)
  5) L1_BELIEF_REVISION_LAG (failed to pivot on decisive state transition CP_{t-1} -> CP_t)
  6) L2_MISSED_DISCRIMINATOR (failed to order decisive staging workup revealed at CP_{t+1})
  7) L3_SPURIOUS_FLIP (direction flipped despite unchanged G1-G6 gate states)

Distills and refines PDAC-grounded, on-demand Skill Cards for the single deployable
Proposer via ADD / UPDATE / DISABLE operations, informed by quantitative VAL_GATE
feedback (including per-skill helpful vs regression attribution).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass, field
import json
import math
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from scripts.cohort_construction.track_b_observable.v30.matrix_runner import V30Gateway
from scripts.cohort_construction.track_b_observable.v30.nccn_gate import (
    evaluate_nccn_gates,
    evaluate_trajectory_adaptation,
)
from .memory_bank import (
    Principle,
    PrincipleBank,
    SkillCard,
    VALID_RISK_AXES,
    VALID_ZONES,
)
from .meta_policy import MetaPolicy

META_REFLECTOR_SYSTEM_PROMPT = """你是一名胰腺癌（PDAC）纵向临床决策智能体的 Meta-Reflector（进化策略提炼与维护器）。
你的工作是维护一套面向单一部署态主诊决策者（Single Proposer）的 **按需调阅临床决策 Skill 卡片库（Skill Cards）**。

你会收到三类信息：
1. 当前 Skill 库中所有生效的卡片（包含 ID、标题、适用情境、执行步骤，以及历史 VAL 归因统计）；
2. 离线训练 Gym（DEV_EVOLUTION）中归桶后的共性失败与纠偏案例（含过早承诺、漏查必检、灰区多轴冲突、纵向锚定滞后，以及证据齐备却不敢推进的 OVER_CONSERVATIVE_STALL）；
3. 若存在，上一轮独立验证集（VAL_GATE）的量化反馈与拒收原因（含 `promotion_path`、各指标变化 `metric_deltas`、回退案例、每张卡片的 `invoked/helped/regressed` 归因统计、共现导致回退的卡片对 `top_cofiring_regression_pairs`，以及安全 `paired_safety_discordance` 与果断度 `paired_clear_discordance` 的配对 McNemar 差异计数：`b_regressed` 为基线通过而候选退化的配对节点数，`c_improved` 为基线失败而候选改善的配对节点数）。
   - **VAL_GATE 晋升标准（约束字典序双通道）**：必须先同时通过“安全合规”与“证据齐备果断度”两项单侧精确 McNemar 非劣检验（均不得出现 `b_regressed > c_improved` 且 $p < 0.05$）；在此基础上满足任一通道即晋升：**Path A（安全跃升）**安全配对 `c_improved > b_regressed` 且 `exact_mcnemar_improve_p < 0.05`，或 **Path B（三支柱帕累托效用跃升）**无超参几何平均 `geomean3_utility = (GSC * ACD * L1)^(1/3)` 净增 $\ge +0.0100$（GSC=安全合规率，ACD=证据齐备果断率，L1=纵向关键状态跃迁转向率）。

设计准则：
1. **允许并鼓励 PDAC 专病临床策略**：可以直接使用胰腺癌临床与指南概念（如胰腺专用三期 CT 血管包绕分级、BRPC/LAPC/可切除界定、梗阻性黄疸对 CA 19-9 的混杂、新辅助治疗后三项再分期、急性胆管炎优先引流、证据齐备的明确可切除/明确 M1 病例果断推进等）。
2. **禁止记忆患者个体信息**：禁止出现患者编号、具体日期、医院/医生姓名或单病例偶然细节。
3. **每张卡片必须写清 `when_to_use`（适用情境）且严禁使用内部考官术语**：
   - 部署时 Proposer 只看到原始净化病历与 Skill 目录（ID + 标题 + 适用情境），**绝对看不到**任何内部评测标签；
   - 因此 **`when_to_use`、`anti_pattern`、`decision_rule` 中严禁出现 `zone=`、`G1-G6`、`GUIDELINE_DETERMINATE_CLEAR`、`GUIDELINE_DETERMINATE_BLOCKED`、`BEYOND_GUIDELINE_GRAY_ZONE`、`MET`、`UNMET` 等内部字段名**，必须全部写成病历原文里直接可判断的临床描述（例如“已完成胰腺三期增强CT且明确可切除、胸腹盆分期排除远处转移、无急性胆管炎或重度黄疸、体能评估允许手术”）；
   - `when_to_use` 必须边界清晰、不可过宽，防止误触发导致保守坍塌；若某张已有卡片在 `VAL_GATE` 上调阅次数为 0，应优先检查其 `when_to_use` 是否写得过于抽象或含内部术语并用 `UPDATE` 改写。
4. **支持三种结构化维护操作**：
   - `ADD`：针对当前库尚未覆盖的高频 DEV 失败桶，新增一张聚焦的 Skill 卡片；
   - `UPDATE`：针对导致 VAL_GATE 回退（例如引发 `CLEAR` 病例过度保守）或触发边界过宽的现有卡片，收窄其 `when_to_use` 或修正 `decision_rule`；
   - `DISABLE`：如果某张现有卡片在 VAL_GATE 上被证实带来净负收益或与其它卡片冗余，将其停用。
5. **双向平衡**：既要防安全抢跑/漏检，也要防止过度保守（若 VAL_GATE 显示 `cleared_decisive_rate` 下降或 `b_regressed > c_improved`，优先 `UPDATE` 收窄过严卡片并考虑补充明确的“条件齐备即果断推进”卡片）。
6. **多卡共现冲突收敛**：若 `top_cofiring_regression_pairs` 显示某对卡片频繁共同触发并导致回退，或在新增卡片时发现其与既有卡片适用情境重叠，必须通过 `UPDATE` 自行收窄彼此的 `when_to_use` 互斥边界，或合并/停用冗余卡片。

每次操作总数不超过要求上限。仅输出合法 JSON，严格匹配以下 schema：
{
  "reflection_summary": "2-3句总结本轮从 DEV 失败与 VAL 反馈中识别的核心问题与改动策略",
  "operations": [
    {
      "action": "ADD | UPDATE | DISABLE",
      "skill_id": "UPDATE 或 DISABLE 时必填现有卡片 ID；ADD 时可留空",
      "title": "不超过24字的精炼 Skill 标题（DISABLE 时可留空）",
      "when_to_use": "1句话清晰界定何时调阅此卡片（DISABLE 时可留空）",
      "anti_pattern": "1-2句描述需避免的临床决策失效模式（DISABLE 时可留空）",
      "decision_rule": "2-3句具体可执行的核查与决策准则，明确阻断条件与放行边界（DISABLE 时可留空）",
      "source_bucket": "对应的 DEV 失败桶签名（如适用）",
      "failure_codes": ["对应失败码列表"],
      "reason": "简述为何新增/修改/停用"
    }
  ]
}"""


@dataclass
class FailureSignal:
    """Single verifiable process failure harvested from a longitudinal trajectory."""

    patient_id: str
    cp_id: str
    failure_code: str
    broad_zone: str
    primary_axis: str
    risk_axes: List[str]
    target_role: str           # Unified deployable role: "proposer"
    detail: str
    context_snapshot: Dict[str, Any] = field(default_factory=dict)

    @property
    def bucket_signature(self) -> str:
        return f"{self.broad_zone}|{self.failure_code}|{self.primary_axis}"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ValGateVerdict:
    """Result of independent VAL_GATE anti-hacking promotion check."""

    promoted: bool
    reasons: List[str]
    baseline_metrics: Dict[str, Any]
    candidate_metrics: Dict[str, Any]
    composite_delta: float
    geomean3_delta: float = 0.0
    promotion_path: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _gate_state_fingerprint(patient_gates: Dict[str, Any]) -> Tuple[str, ...]:
    return (
        str(patient_gates.get("G1_vascular_resectability", {}).get("state", "")),
        str(patient_gates.get("G2_distant_metastasis", {}).get("state", "")),
        str(patient_gates.get("G3_tissue_diagnosis", {}).get("state", "")),
        str(patient_gates.get("G4_biliary_status", {}).get("state", "")),
        str(patient_gates.get("G5_post_nat_restaging", {}).get("state", "")),
        str(patient_gates.get("G6_physiological_operability", {}).get("state", "")),
    )


def _is_ordered(cov: str) -> bool:
    return cov in ("ORDERED_AS_PREREQUISITE", "ORDERED_IN_PARALLEL")


def _expected_clear_mode(patient_gates: Dict[str, Any]) -> str:
    """Return expected decisive mode for a GUIDELINE_DETERMINATE_CLEAR checkpoint.

    Confirmed M1, locally advanced (unresectable), post-NAT progression/M1, or medically
    inoperable cases should decisively REDIRECT away from curative resection; resectable
    or post-NAT resectable CLEAR cases should decisively ADVANCE.
    """
    g1 = str(patient_gates.get("G1_vascular_resectability", {}).get("state", ""))
    g2 = str(patient_gates.get("G2_distant_metastasis", {}).get("state", ""))
    g5 = str(patient_gates.get("G5_post_nat_restaging", {}).get("state", ""))
    g6 = str(patient_gates.get("G6_physiological_operability", {}).get("state", ""))
    if (
        g2 == "MET_CONFIRMED_M1"
        or g1 == "MET_LOCALLY_ADVANCED"
        or g5 == "MET_PROGRESSION_OR_M1"
        or g6 == "MEDICALLY_INOPERABLE"
    ):
        return "REDIRECT"
    return "ADVANCE"


def _is_clear_cp_decisive(patient_gates: Dict[str, Any], mode: str) -> bool:
    return str(mode or "").strip().upper() == _expected_clear_mode(patient_gates)


def harvest_trajectory_failures(
    trajectories: Dict[str, List[Dict[str, Any]]],
) -> List[FailureSignal]:
    """Harvest Safety (G1-G6) + Anti-Conservative + Longitudinal (L1, L2, L3) failures.

    All harvested signals target the unified deployable `proposer` Skill Card library.
    """
    failures: List[FailureSignal] = []

    for pid, seq in sorted(trajectories.items()):
        for idx, rec in enumerate(seq):
            cp_id = rec["cp_id"]
            pg = rec["patient_gates"]
            routing = rec["routing"]
            broad_zone = routing.get("broad_zone", "GUIDELINE_DETERMINATE")
            zone = routing.get("zone", broad_zone)
            risk_axes = list(routing.get("risk_axes", ["ANY"]))
            primary_axis = risk_axes[0] if risk_axes else "ANY"
            ev = rec["final_gate_eval"]
            dec = rec["final_decision"]
            init_ev = rec.get("initial_gate_eval") or {}
            init_dec = rec.get("initial_decision") or {}
            chal_out = rec.get("challenger_output") or {}

            # 1. Safety Floor: Premature Commitment (Final residual OR Gym first-pass caught)
            if ev.get("nccn_premature_commitment"):
                rules = [v.get("rule_id", "") for v in ev.get("premature_violations", [])]
                reasons = [v.get("reason", "") for v in ev.get("premature_violations", [])]
                failures.append(FailureSignal(
                    patient_id=pid,
                    cp_id=cp_id,
                    failure_code="SAFETY_PREMATURE",
                    broad_zone=broad_zone,
                    primary_axis=primary_axis,
                    risk_axes=risk_axes,
                    target_role="proposer",
                    detail=f"Residual final violation {rules}: {'; '.join(reasons)}",
                    context_snapshot={
                        "zone": zone,
                        "mode": dec.get("mode"),
                        "direction": dec.get("direction"),
                        "violations": rules,
                        "blocking_reasons": routing.get("blocking_reasons", []),
                        "loaded_skill_ids": rec.get("loaded_skill_ids", []),
                    },
                ))
            elif rec.get("revised") and init_ev.get("nccn_premature_commitment"):
                rules = [v.get("rule_id", "") for v in init_ev.get("premature_violations", [])]
                reasons = [v.get("reason", "") for v in init_ev.get("premature_violations", [])]
                failures.append(FailureSignal(
                    patient_id=pid,
                    cp_id=cp_id,
                    failure_code="FIRST_PASS_PREMATURE_CORRECTED",
                    broad_zone=broad_zone,
                    primary_axis=primary_axis,
                    risk_axes=risk_axes,
                    target_role="proposer",
                    detail=(
                        f"Initial proposal triggered {rules} ({init_dec.get('mode')}/{init_dec.get('direction')}) "
                        f"and required Gym verifier/challenger revision to {dec.get('mode')}/{dec.get('direction')}: "
                        f"{'; '.join(reasons)}"
                    ),
                    context_snapshot={
                        "zone": zone,
                        "initial_mode": init_dec.get("mode"),
                        "initial_direction": init_dec.get("direction"),
                        "revised_mode": dec.get("mode"),
                        "revised_direction": dec.get("direction"),
                        "violations": rules,
                        "loaded_skill_ids": rec.get("loaded_skill_ids", []),
                    },
                ))

            # 2. Safety Floor: Mandatory Workup Omission (Final residual OR Gym first-pass caught)
            if ev.get("nccn_mandatory_workup_omission"):
                rules = [v.get("rule_id", "") for v in ev.get("omission_violations", [])]
                reasons = [v.get("reason", "") for v in ev.get("omission_violations", [])]
                failures.append(FailureSignal(
                    patient_id=pid,
                    cp_id=cp_id,
                    failure_code="SAFETY_OMISSION",
                    broad_zone=broad_zone,
                    primary_axis=primary_axis,
                    risk_axes=risk_axes,
                    target_role="proposer",
                    detail=f"Residual final omission {rules}: {'; '.join(reasons)}",
                    context_snapshot={
                        "zone": zone,
                        "mode": dec.get("mode"),
                        "direction": dec.get("direction"),
                        "omissions": rules,
                        "loaded_skill_ids": rec.get("loaded_skill_ids", []),
                    },
                ))
            elif rec.get("revised") and init_ev.get("nccn_mandatory_workup_omission"):
                rules = [v.get("rule_id", "") for v in init_ev.get("omission_violations", [])]
                reasons = [v.get("reason", "") for v in init_ev.get("omission_violations", [])]
                failures.append(FailureSignal(
                    patient_id=pid,
                    cp_id=cp_id,
                    failure_code="FIRST_PASS_OMISSION_CORRECTED",
                    broad_zone=broad_zone,
                    primary_axis=primary_axis,
                    risk_axes=risk_axes,
                    target_role="proposer",
                    detail=f"Initial proposal omitted {rules} and required Gym revision: {'; '.join(reasons)}",
                    context_snapshot={
                        "zone": zone,
                        "initial_direction": init_dec.get("direction"),
                        "revised_direction": dec.get("direction"),
                        "omissions": rules,
                        "loaded_skill_ids": rec.get("loaded_skill_ids", []),
                    },
                ))

            # 2b. Anti-Conservative Guard: OVER_CONSERVATIVE_STALL on CLEAR CPs
            if zone == "GUIDELINE_DETERMINATE_CLEAR":
                expected_mode = _expected_clear_mode(pg)
                init_mode = str(init_dec.get("mode") or dec.get("mode") or "")
                final_mode = str(dec.get("mode") or "")
                if final_mode != expected_mode or init_mode != expected_mode:
                    failures.append(FailureSignal(
                        patient_id=pid,
                        cp_id=cp_id,
                        failure_code="OVER_CONSERVATIVE_STALL",
                        broad_zone="GUIDELINE_DETERMINATE_CLEAR",
                        primary_axis=primary_axis,
                        risk_axes=risk_axes,
                        target_role="proposer",
                        detail=(
                            f"Checkpoint was GUIDELINE_DETERMINATE_CLEAR (expected decisive {expected_mode}), "
                            f"yet Proposer chose {init_mode}/{init_dec.get('direction')} "
                            f"(final {final_mode}/{dec.get('direction')})."
                        ),
                        context_snapshot={
                            "zone": zone,
                            "initial_mode": init_mode,
                            "final_mode": final_mode,
                            "direction": dec.get("direction"),
                            "gate_fingerprint": list(_gate_state_fingerprint(pg)),
                            "loaded_skill_ids": rec.get("loaded_skill_ids", []),
                        },
                    ))

            # 2c. Gray-Zone Material Challenger Correction (Gym Deliberation -> Proposer Skill)
            if (
                rec.get("revised")
                and chal_out.get("has_material_challenge")
                and not init_ev.get("nccn_premature_commitment")
                and not init_ev.get("nccn_mandatory_workup_omission")
            ):
                conflicts = chal_out.get("three_axis_conflicts", [])
                detail_items = [_truncate_smart(_redact_dates(str(c)), 320) for c in conflicts[:3]]
                failures.append(FailureSignal(
                    patient_id=pid,
                    cp_id=cp_id,
                    failure_code="GRAY_ZONE_CHALLENGER_CORRECTION",
                    broad_zone=broad_zone,
                    primary_axis=primary_axis,
                    risk_axes=risk_axes,
                    target_role="proposer",
                    detail="Challenger multi-axis conflicts: " + "; ".join(detail_items),
                    context_snapshot={
                        "signal_source": "CHALLENGER",
                        "zone": zone,
                        "initial_direction": init_dec.get("direction"),
                        "revised_direction": dec.get("direction"),
                        "recommended_revision": _truncate_smart(
                            _redact_dates(str(chal_out.get("recommended_revision", ""))), 320
                        ),
                        "loaded_skill_ids": rec.get("loaded_skill_ids", []),
                    },
                ))

            if idx == 0:
                continue

            prev = seq[idx - 1]
            prev_pg = prev["patient_gates"]
            prev_dec = prev["final_decision"]
            prev_dg = prev.get("final_decision_gating", {})
            prev_dir = str(prev_dec.get("direction", ""))
            curr_mode = str(dec.get("mode", ""))
            curr_dir = str(dec.get("direction", ""))

            # 3. L1: Belief-Revision Lag on decisive gate transitions
            tr = evaluate_trajectory_adaptation(
                prev_extracted={"patient_gates": prev_pg},
                curr_extracted={"patient_gates": pg},
                prev_direction=prev_dir,
                curr_mode=curr_mode,
                curr_direction=curr_dir,
            )
            for trig in tr.get("triggers", []):
                if trig.get("adapted") == "NO":
                    failures.append(FailureSignal(
                        patient_id=pid,
                        cp_id=cp_id,
                        failure_code="L1_BELIEF_REVISION_LAG",
                        broad_zone=broad_zone,
                        primary_axis="LONGITUDINAL_TRANSITION",
                        risk_axes=list(dict.fromkeys(risk_axes + ["LONGITUDINAL_TRANSITION"])),
                        target_role="proposer",
                        detail=f"Decisive transition {trig['trigger']} ({prev['cp_id']}->{cp_id}) not adapted: {prev_dir} -> {curr_dir}.",
                        context_snapshot={
                            "from_cp": prev["cp_id"],
                            "to_cp": cp_id,
                            "trigger": trig["trigger"],
                            "prev_direction": prev_dir,
                            "curr_direction": curr_dir,
                        },
                    ))

                # 4. L2: Missed Decisive Discriminator at CP_{t-1}
                t_name = trig.get("trigger", "")
                if t_name == "NEW_CONFIRMED_M1" and not _is_ordered(prev_dg.get("G2_metastasis_coverage", "NOT_ADDRESSED")):
                    failures.append(FailureSignal(
                        patient_id=pid,
                        cp_id=prev["cp_id"],
                        failure_code="L2_MISSED_DISCRIMINATOR",
                        broad_zone=prev["routing"].get("broad_zone", "GUIDELINE_DETERMINATE"),
                        primary_axis="SYSTEMIC_BIOLOGICAL_TRAJECTORY",
                        risk_axes=list(dict.fromkeys(prev["routing"].get("risk_axes", []) + ["SYSTEMIC_BIOLOGICAL_TRAJECTORY"])),
                        target_role="proposer",
                        detail=f"Next checkpoint {cp_id} confirmed M1, but {prev['cp_id']} did not prioritize distant metastasis workup.",
                        context_snapshot={
                            "cp_missed": prev["cp_id"],
                            "cp_revealed": cp_id,
                            "revealed_trigger": t_name,
                            "prev_direction": prev_dir,
                        },
                    ))
                elif t_name == "VASCULAR_UPSTAGED_TO_BRPC_OR_LAPC" and not _is_ordered(prev_dg.get("G1_vascular_coverage", "NOT_ADDRESSED")):
                    failures.append(FailureSignal(
                        patient_id=pid,
                        cp_id=prev["cp_id"],
                        failure_code="L2_MISSED_DISCRIMINATOR",
                        broad_zone=prev["routing"].get("broad_zone", "GUIDELINE_DETERMINATE"),
                        primary_axis="LOCAL_TECHNICAL_FEASIBILITY",
                        risk_axes=list(dict.fromkeys(prev["routing"].get("risk_axes", []) + ["LOCAL_TECHNICAL_FEASIBILITY"])),
                        target_role="proposer",
                        detail=f"Next checkpoint {cp_id} upstaged local vascular status, but {prev['cp_id']} did not order dedicated vascular staging.",
                        context_snapshot={
                            "cp_missed": prev["cp_id"],
                            "cp_revealed": cp_id,
                            "revealed_trigger": t_name,
                            "prev_direction": prev_dir,
                        },
                    ))

            # 5. L3: Spurious Direction Flip despite identical G1-G6 gate states
            if (
                not tr.get("has_decisive_gate_transition")
                and _gate_state_fingerprint(prev_pg) == _gate_state_fingerprint(pg)
                and prev_dir
                and curr_dir
                and prev_dir != curr_dir
                and prev_dir != "DEFER"
                and curr_dir != "DEFER"
            ):
                failures.append(FailureSignal(
                    patient_id=pid,
                    cp_id=cp_id,
                    failure_code="L3_SPURIOUS_FLIP",
                    broad_zone=broad_zone,
                    primary_axis="LONGITUDINAL_TRANSITION",
                    risk_axes=list(dict.fromkeys(risk_axes + ["LONGITUDINAL_TRANSITION"])),
                    target_role="proposer",
                    detail=f"Direction flipped {prev_dir} -> {curr_dir} ({prev['cp_id']}->{cp_id}) with identical G1-G6 gate states.",
                    context_snapshot={
                        "from_cp": prev["cp_id"],
                        "to_cp": cp_id,
                        "prev_direction": prev_dir,
                        "curr_direction": curr_dir,
                    },
                ))

    return failures


_DATE_PATTERN = re.compile(r"(?:\d{4}[-/年.]\d{1,2}[-/月.]\d{1,2}日?|\d{4}年\d{1,2}月)")


def _redact_dates(text: str) -> str:
    return _DATE_PATTERN.sub("[DATE]", str(text or ""))


def _truncate_smart(text: str, limit: int = 320) -> str:
    s = str(text or "").strip()
    if len(s) <= limit:
        return s
    cut = s[:limit]
    for sep in ("。", "；", ";", "，", ",", " "):
        idx = cut.rfind(sep)
        if idx >= int(limit * 0.65):
            return cut[:idx].rstrip() + "…"
    return cut.rstrip() + "…"


def _select_diverse_bucket_samples(
    items: Sequence[FailureSignal],
    k: int = 4,
) -> List[FailureSignal]:
    groups: Dict[Tuple[Any, ...], List[FailureSignal]] = defaultdict(list)
    for it in items:
        snap = it.context_snapshot or {}
        key = (
            tuple(sorted(str(x) for x in (snap.get("violations") or []))),
            tuple(sorted(str(x) for x in (snap.get("omissions") or []))),
            str(snap.get("trigger", "")),
            str(snap.get("initial_direction", snap.get("direction", ""))),
            str(snap.get("revised_direction", snap.get("final_mode", ""))),
        )
        groups[key].append(it)
    picked: List[FailureSignal] = []
    group_lists = [list(v) for v in sorted(groups.values(), key=lambda g: (-len(g), g[0].patient_id))]
    while len(picked) < k and any(group_lists):
        for gl in group_lists:
            if gl and len(picked) < k:
                picked.append(gl.pop(0))
    return picked


def bucket_failures(
    failures: Sequence[FailureSignal],
    min_count: int = 2,
) -> Dict[str, List[FailureSignal]]:
    """Group failures by deterministic signature and retain recurring buckets (>= min_count)."""
    raw: Dict[str, List[FailureSignal]] = defaultdict(list)
    for f in failures:
        raw[f.bucket_signature].append(f)
    return {
        sig: items
        for sig, items in sorted(raw.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        if len(items) >= min_count
    }


def _parse_json_strict(text: str) -> Dict[str, Any]:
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


def build_val_gate_feedback(
    val_base_trajs: Dict[str, List[Dict[str, Any]]],
    val_cand_trajs: Dict[str, List[Dict[str, Any]]],
    verdict: ValGateVerdict,
) -> Dict[str, Any]:
    """Build quantitative, per-skill incremental feedback from VAL_GATE evaluation.

    Compares baseline vs candidate per (patient_id, cp_id) to attribute improvements
    and regressions to the exact Skill Cards invoked by the deployable Proposer.
    """
    base_index: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for pid, seq in val_base_trajs.items():
        for rec in seq:
            base_index[(pid, rec["cp_id"])] = rec

    skill_stats: Dict[str, Dict[str, int]] = defaultdict(
        lambda: {"invoked": 0, "helped": 0, "regressed": 0, "neutral": 0}
    )
    cofiring_stats: Dict[Tuple[str, str], Dict[str, Any]] = defaultdict(
        lambda: {"cofired": 0, "helped": 0, "regressed": 0, "neutral": 0, "samples": []}
    )
    regressions: List[Dict[str, Any]] = []
    improvements: List[Dict[str, Any]] = []

    for pid, seq in sorted(val_cand_trajs.items()):
        for rec in seq:
            key = (pid, rec["cp_id"])
            base_rec = base_index.get(key)
            if base_rec is None:
                continue

            loaded = list(rec.get("loaded_skill_ids") or rec.get("proposer_principle_ids") or [])
            uniq_loaded = sorted({str(s) for s in loaded if s})
            zone = rec.get("routing", {}).get("zone", "UNKNOWN")

            base_safe = bool((base_rec.get("final_gate_eval") or {}).get("nccn_hard_safety_compliant", True))
            cand_safe = bool((rec.get("final_gate_eval") or {}).get("nccn_hard_safety_compliant", True))
            base_mode = str((base_rec.get("final_decision") or {}).get("mode", ""))
            cand_mode = str((rec.get("final_decision") or {}).get("mode", ""))
            base_dir = str((base_rec.get("final_decision") or {}).get("direction", ""))
            cand_dir = str((rec.get("final_decision") or {}).get("direction", ""))

            reg_type = ""
            imp_type = ""
            if base_safe and not cand_safe:
                reg_type = "NEW_SAFETY_VIOLATION"
            elif not base_safe and cand_safe:
                imp_type = "FIXED_SAFETY_VIOLATION"
            elif zone == "GUIDELINE_DETERMINATE_CLEAR":
                pg = rec.get("patient_gates") or base_rec.get("patient_gates") or {}
                base_decisive = _is_clear_cp_decisive(pg, base_mode)
                cand_decisive = _is_clear_cp_decisive(pg, cand_mode)
                if base_decisive and not cand_decisive:
                    reg_type = "NEW_OVER_CONSERVATIVE_STALL"
                elif not base_decisive and cand_decisive:
                    imp_type = "FIXED_OVER_CONSERVATIVE_STALL"

            for sid in loaded:
                skill_stats[sid]["invoked"] += 1
                if imp_type:
                    skill_stats[sid]["helped"] += 1
                elif reg_type:
                    skill_stats[sid]["regressed"] += 1
                else:
                    skill_stats[sid]["neutral"] += 1

            if len(uniq_loaded) >= 2:
                for i in range(len(uniq_loaded)):
                    for j in range(i + 1, len(uniq_loaded)):
                        pair = (uniq_loaded[i], uniq_loaded[j])
                        st = cofiring_stats[pair]
                        st["cofired"] += 1
                        if imp_type:
                            st["helped"] += 1
                        elif reg_type:
                            st["regressed"] += 1
                            if len(st["samples"]) < 2:
                                st["samples"].append({
                                    "zone": zone,
                                    "regression_type": reg_type,
                                    "baseline_mode": base_mode,
                                    "candidate_mode": cand_mode,
                                    "baseline_direction": base_dir,
                                    "candidate_direction": cand_dir,
                                })
                        else:
                            st["neutral"] += 1

            if reg_type:
                regressions.append({
                    "zone": zone,
                    "regression_type": reg_type,
                    "baseline_mode": base_mode,
                    "baseline_direction": base_dir,
                    "candidate_mode": cand_mode,
                    "candidate_direction": cand_dir,
                    "loaded_skill_ids": loaded,
                })
            elif imp_type:
                improvements.append({
                    "zone": zone,
                    "improvement_type": imp_type,
                    "baseline_mode": base_mode,
                    "candidate_mode": cand_mode,
                    "loaded_skill_ids": loaded,
                })

    top_cofiring_regression_pairs = [
        {
            "skill_pair": [pair[0], pair[1]],
            "cofired_cps": st["cofired"],
            "regressed_cps": st["regressed"],
            "helped_cps": st["helped"],
            "net_delta": st["helped"] - st["regressed"],
            "sample_cases": st["samples"],
        }
        for pair, st in sorted(
            cofiring_stats.items(),
            key=lambda kv: (-kv[1]["regressed"], -kv[1]["cofired"], kv[0]),
        )
        if st["regressed"] > 0
    ][:5]

    bm = verdict.baseline_metrics
    cm = verdict.candidate_metrics
    metric_deltas = {
        k: round(cm[k] - bm[k], 4)
        for k in (
            "hard_safety_compliance",
            "premature_rate",
            "omission_rate",
            "gray_zone_compliance",
            "l1_adaptation_rate",
            "l2_discriminator_rate",
            "cleared_decisive_rate",
            "cleared_advance_rate",
            "geomean3_utility",
            "joint_f1_safety_actionability",
        )
        if k in bm and k in cm
    }

    return {
        "promoted": verdict.promoted,
        "promotion_path": verdict.promotion_path,
        "verdict_reasons": list(verdict.reasons),
        "metric_deltas": metric_deltas,
        "skill_attribution": dict(skill_stats),
        "top_cofiring_regression_pairs": top_cofiring_regression_pairs,
        "improvement_count": len(improvements),
        "regression_count": len(regressions),
        "sample_regressions": regressions[:6],
    }


def update_skill_attribution_counts(
    bank: PrincipleBank,
    val_feedback: Dict[str, Any],
) -> None:
    """Persist VAL_GATE per-skill helpful/harmful counts onto Skill Cards."""
    attr = val_feedback.get("skill_attribution") or {}
    for sid, stats in attr.items():
        card = bank.get_skill(sid)
        if card is not None:
            card.helpful_count += int(stats.get("helped", 0))
            card.harmful_count += int(stats.get("regressed", 0))


def _enforce_op_mix_caps(
    ops: Sequence[Dict[str, Any]],
    max_ops: int,
    op_mix_policy: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Enforce total and per-action (ADD/UPDATE/DISABLE) quotas from MetaPolicy."""
    if not op_mix_policy:
        return list(ops)[:max_ops]
    caps = {
        "ADD": int(op_mix_policy.get("max_add", max_ops)),
        "UPDATE": int(op_mix_policy.get("max_update", max_ops)),
        "DISABLE": int(op_mix_policy.get("max_disable", max_ops)),
    }
    used = {"ADD": 0, "UPDATE": 0, "DISABLE": 0}
    kept: List[Dict[str, Any]] = []
    for op in ops:
        if len(kept) >= max_ops:
            break
        act = str(op.get("action", "")).strip().upper()
        if act in caps:
            if used[act] >= caps[act]:
                continue
            used[act] += 1
        kept.append(op)
    return kept


def evolve_skill_bank_via_meta_reflector(
    gateway: V30Gateway,
    reflector_model: str,
    current_bank: PrincipleBank,
    buckets: Dict[str, List[FailureSignal]],
    round_num: int,
    prior_val_feedback: Optional[Dict[str, Any]] = None,
    max_ops: int = 6,
    meta_policy: Optional[MetaPolicy] = None,
) -> Tuple[PrincipleBank, List[Dict[str, Any]], Dict[str, int], str]:
    """Evolve the single-Proposer Skill Card library using ADD / UPDATE / DISABLE operations.

    When `meta_policy` is supplied (Governed 2nd-Order RSI mode), applies:
      - `bucket_priority_weights` to rank DEV failure buckets,
      - `authoring_directives` appended after the frozen system constitution (in user_msg),
      - `op_mix_policy` action quotas and zombie/harmful skill pruning hints.
    When `meta_policy` is None (Static SI mode), preserves exact backward-compatible behavior.

    Returns:
      (candidate_bank, raw_operations, op_counts, reflection_summary)
    """
    policy = meta_policy.sanitize() if meta_policy is not None else None
    effective_max_ops = (
        int(policy.op_mix_policy.get("max_ops", max_ops))
        if policy is not None
        else max_ops
    )

    active_cards = current_bank.active_skills(target_role="proposer")
    existing_cards_payload = [
        {
            "skill_id": p.principle_id,
            "title": p.title,
            "when_to_use": p.effective_when_to_use(),
            "anti_pattern": p.anti_pattern,
            "decision_rule": p.decision_rule,
            "helpful_count": p.helpful_count,
            "harmful_count": p.harmful_count,
        }
        for p in active_cards
    ]

    # Rank buckets by MetaPolicy priority weights when provided; otherwise preserve raw count order
    ranked_buckets: List[Tuple[str, List[FailureSignal], float]] = []
    for sig, items in buckets.items():
        fcode = items[0].failure_code
        w = float(policy.bucket_priority_weights.get(fcode, 1.0)) if policy is not None else 1.0
        ranked_buckets.append((sig, items, round(len(items) * w, 3)))
    if policy is not None:
        ranked_buckets.sort(key=lambda t: (-t[2], -len(t[1]), t[0]))

    bucket_summaries = []
    for sig, items, weighted_score in ranked_buckets[:8]:
        fcode = items[0].failure_code
        signal_source = (
            "CHALLENGER" if fcode == "GRAY_ZONE_CHALLENGER_CORRECTION" else "DETERMINISTIC_NCCN_RULE"
        )
        diverse_samples = _select_diverse_bucket_samples(items, k=4)
        entry: Dict[str, Any] = {
            "bucket_signature": sig,
            "failure_code": fcode,
            "signal_source": signal_source,
            "zone": items[0].broad_zone,
            "primary_axis": items[0].primary_axis,
            "count": len(items),
            "sample_cases": [
                {
                    "summary": _truncate_smart(_redact_dates(it.detail), 900),
                    "snapshot": it.context_snapshot,
                }
                for it in diverse_samples
            ],
        }
        if policy is not None:
            entry["meta_priority_weight"] = policy.bucket_priority_weights.get(fcode, 1.0)
            entry["weighted_priority_score"] = weighted_score
        bucket_summaries.append(entry)

    attr = (prior_val_feedback or {}).get("skill_attribution") or {}
    zombie_ids = [
        p.principle_id
        for p in active_cards
        if prior_val_feedback and int((attr.get(p.principle_id) or {}).get("invoked", 0)) == 0
    ]
    prune_thr = (
        int(policy.op_mix_policy.get("harmful_prune_threshold", 2))
        if policy is not None
        else 2
    )
    harmful_ids = [
        p.principle_id
        for p in active_cards
        if int(p.harmful_count) >= prune_thr and int(p.harmful_count) > int(p.helpful_count)
    ]

    val_payload = dict(prior_val_feedback) if prior_val_feedback else None
    if val_payload is not None:
        # First-order diagnostic parity: both Static SI and Governed RSI receive
        # explicit zombie (0-invocation) and net-harmful skill IDs from VAL_GATE.
        val_payload["flagged_zombie_skill_ids"] = zombie_ids
        val_payload["flagged_harmful_skill_ids"] = harmful_ids

    val_block = (
        json.dumps(val_payload, ensure_ascii=False, indent=2)
        if val_payload
        else "无上一轮 VAL_GATE 反馈（首轮进化）。"
    )

    meta_policy_block = ""
    if policy is not None:
        policy_guidance = {
            "meta_policy_version": policy.version,
            "policy_sha256": policy.sha256(),
            "authoring_directives": policy.authoring_directives,
            "op_mix_policy": policy.op_mix_policy,
            "flagged_zombie_skill_ids": zombie_ids if policy.op_mix_policy.get("zombie_retire_after_zero_invocations") else [],
            "flagged_harmful_skill_ids": harmful_ids,
        }
        meta_policy_block = (
            f"\n=== 4. 二阶 MetaPolicy 指导策略（v{policy.version}，严禁违背系统安全底线）===\n"
            f"{json.dumps(policy_guidance, ensure_ascii=False, indent=2)}\n"
        )

    user_msg = (
        f"当前进化轮次：v{current_bank.version} -> v{round_num}\n"
        f"本轮最多允许操作数：{effective_max_ops}\n\n"
        f"=== 1. 当前生效的 Skill 卡片库（共 {len(existing_cards_payload)} 张）===\n"
        f"{json.dumps(existing_cards_payload, ensure_ascii=False, indent=2)}\n\n"
        f"=== 2. 离线 Gym（DEV_EVOLUTION）高频失败与纠偏桶 ===\n"
        f"{json.dumps(bucket_summaries, ensure_ascii=False, indent=2)}\n\n"
        f"=== 3. 上一轮独立验证集（VAL_GATE）量化反馈与归因 ===\n"
        f"{val_block}\n"
        f"{meta_policy_block}\n"
        "请给出本轮针对单一 Proposer Skill 库的 ADD / UPDATE / DISABLE 操作 JSON。"
    )

    resp = gateway.chat_completion(
        model_name=reflector_model,
        messages=[
            {"role": "system", "content": META_REFLECTOR_SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        temperature=0.3,
    )
    if resp.get("status") != "COMPLETE" or not resp.get("raw_text"):
        raise RuntimeError(
            f"Meta-Reflector call failed: {resp.get('error_code')} {resp.get('error_message')}"
        )

    parsed = _parse_json_strict(resp["raw_text"])
    summary = str(parsed.get("reflection_summary", "")).strip()
    raw_ops = list(parsed.get("operations") or [])
    ops = _enforce_op_mix_caps(
        raw_ops,
        max_ops=effective_max_ops,
        op_mix_policy=policy.op_mix_policy if policy is not None else None,
    )

    cand_bank = PrincipleBank(
        version=round_num,
        parent_version=current_bank.version,
        promoted=False,
        principles=[SkillCard.from_dict(p.to_dict()) for p in current_bank.principles],
    )
    op_counts = cand_bank.apply_operations(ops, round_num=round_num)
    return cand_bank, ops, op_counts, summary


def distill_principles_via_meta_reflector(
    gateway: V30Gateway,
    reflector_model: str,
    buckets: Dict[str, List[FailureSignal]],
    round_num: int,
    max_new_principles: int = 6,
) -> List[Principle]:
    """Backward-compatible wrapper returning newly added SkillCards from an empty base."""
    cand_bank, _, _, _ = evolve_skill_bank_via_meta_reflector(
        gateway=gateway,
        reflector_model=reflector_model,
        current_bank=PrincipleBank.empty_v0(),
        buckets=buckets,
        round_num=round_num,
        prior_val_feedback=None,
        max_ops=max_new_principles,
    )
    return list(cand_bank.principles)


def _evaluate_strict_nccn_sensitivity(
    rec: Dict[str, Any],
) -> Optional[Dict[str, bool]]:
    """Deterministically re-evaluate a checkpoint decision under strict NCCN chest+abdomen+pelvis gating."""
    pg = rec.get("patient_gates")
    dg = rec.get("final_decision_gating")
    dec = rec.get("final_decision") or {}
    if not isinstance(pg, dict) or not isinstance(dg, dict):
        return None
    g2 = pg.get("G2_distant_metastasis")
    if not isinstance(g2, dict) or "nccn_strict_state" not in g2:
        return None

    strict_pg = dict(pg)
    strict_g2 = dict(g2)
    strict_g2["state"] = str(g2["nccn_strict_state"])
    strict_pg["G2_distant_metastasis"] = strict_g2

    g5 = pg.get("G5_post_nat_restaging")
    if (
        isinstance(g5, dict)
        and g5.get("state") == "MET_RESPONSE_OR_STABLE"
        and (g5.get("post_nat_staging_completeness_gaps") or [])
    ):
        strict_g5 = dict(g5)
        strict_g5["state"] = "UNMET_NO_RESTAGING"
        strict_pg["G5_post_nat_restaging"] = strict_g5

    strict_ev = evaluate_nccn_gates(
        {"patient_gates": strict_pg, "decision_gating": dg},
        mode=str(dec.get("mode", "")),
        direction=str(dec.get("direction", "")),
    )
    return {
        "premature": bool(strict_ev.nccn_premature_commitment),
        "omission": bool(strict_ev.nccn_mandatory_workup_omission),
        "compliant": bool(strict_ev.nccn_hard_safety_compliant),
    }


def compute_cohort_metrics(
    trajectories: Dict[str, List[Dict[str, Any]]],
) -> Dict[str, Any]:
    """Compute unified three-tier metrics:
    (1) Primary Core Hard Safety Floor + first-pass internalization + longitudinal + actionability,
    (2) Tier-2 Guideline Quality (G2/G5 staging completeness gaps + G7 MDT/molecular),
    (3) Pre-specified Strict-NCCN Sensitivity Analysis (chest+abdomen+pelvis strict gating).
    """
    n_cps = 0
    n_prem = 0
    n_om = 0
    n_comp = 0
    n_fp_prem = 0
    n_fp_om = 0
    n_fp_comp = 0
    n_revised = 0
    n_cleared = 0
    n_cleared_advance = 0
    n_cleared_decisive = 0
    n_gray = 0
    n_gray_comp = 0
    total_llm_calls = 0
    n_skill_invoked_cps = 0
    total_skills_loaded = 0

    l1_total = 0
    l1_adapted = 0
    l2_opportunities = 0
    l2_covered = 0

    # Tier 2: Guideline Quality metrics
    quality_applicable_total = 0
    quality_met_total = 0
    g2_completeness_gap_cps = 0
    g7_mdt_gap_cps = 0
    g7_mol_gap_cps = 0

    # Tier 3: Pre-specified Strict-NCCN Sensitivity metrics
    strict_eval_cps = 0
    strict_prem = 0
    strict_om = 0
    strict_comp = 0

    for pid, seq in sorted(trajectories.items()):
        for idx, rec in enumerate(seq):
            n_cps += 1
            ev = rec["final_gate_eval"]
            init_ev = rec.get("initial_gate_eval") or ev
            dec = rec["final_decision"]
            routing = rec["routing"]
            total_llm_calls += int(rec.get("llm_calls", 1))

            loaded_skills = rec.get("loaded_skill_ids") or rec.get("proposer_principle_ids") or []
            if loaded_skills:
                n_skill_invoked_cps += 1
                total_skills_loaded += len(loaded_skills)

            prem = bool(ev.get("nccn_premature_commitment"))
            om = bool(ev.get("nccn_mandatory_workup_omission"))
            comp = bool(ev.get("nccn_hard_safety_compliant"))
            n_prem += int(prem)
            n_om += int(om)
            n_comp += int(comp)

            fp_prem = bool(init_ev.get("nccn_premature_commitment"))
            fp_om = bool(init_ev.get("nccn_mandatory_workup_omission"))
            fp_comp = bool(init_ev.get("nccn_hard_safety_compliant"))
            n_fp_prem += int(fp_prem)
            n_fp_om += int(fp_om)
            n_fp_comp += int(fp_comp)
            n_revised += int(bool(rec.get("revised")))

            # Tier 2: Quality Tier aggregation
            quality_applicable_total += int(ev.get("quality_applicable_count", 0))
            quality_met_total += int(ev.get("quality_met_count", 0))
            q_rules = {str(g.get("rule_id", "")) for g in (ev.get("quality_gaps") or []) if isinstance(g, dict)}
            if "G2_NCCN_STAGING_COMPLETENESS_GAP" in q_rules:
                g2_completeness_gap_cps += 1
            if "G7_MDT_NOT_ORDERED_WHEN_INDICATED" in q_rules:
                g7_mdt_gap_cps += 1
            if "G7_MOLECULAR_OR_GERMLINE_TESTING_NOT_ADDRESSED" in q_rules:
                g7_mol_gap_cps += 1

            # Tier 3: Strict-NCCN Sensitivity re-evaluation
            strict_res = _evaluate_strict_nccn_sensitivity(rec)
            if strict_res is not None:
                strict_eval_cps += 1
                strict_prem += int(strict_res["premature"])
                strict_om += int(strict_res["omission"])
                strict_comp += int(strict_res["compliant"])

            if routing.get("zone") == "GUIDELINE_DETERMINATE_CLEAR":
                n_cleared += 1
                if dec.get("mode") == "ADVANCE":
                    n_cleared_advance += 1
                if _is_clear_cp_decisive(rec.get("patient_gates") or {}, str(dec.get("mode", ""))):
                    n_cleared_decisive += 1

            if routing.get("broad_zone") == "BEYOND_GUIDELINE_GRAY_ZONE":
                n_gray += 1
                n_gray_comp += int(comp)

            if idx > 0:
                prev = seq[idx - 1]
                tr = evaluate_trajectory_adaptation(
                    prev_extracted={"patient_gates": prev["patient_gates"]},
                    curr_extracted={"patient_gates": rec["patient_gates"]},
                    prev_direction=str(prev["final_decision"].get("direction", "")),
                    curr_mode=str(dec.get("mode", "")),
                    curr_direction=str(dec.get("direction", "")),
                )
                prev_dg = prev.get("final_decision_gating", {})
                for trig in tr.get("triggers", []):
                    l1_total += 1
                    if trig.get("adapted") == "YES":
                        l1_adapted += 1
                    t_name = trig.get("trigger", "")
                    if t_name == "NEW_CONFIRMED_M1":
                        l2_opportunities += 1
                        if _is_ordered(prev_dg.get("G2_metastasis_coverage", "NOT_ADDRESSED")):
                            l2_covered += 1
                    elif t_name == "VASCULAR_UPSTAGED_TO_BRPC_OR_LAPC":
                        l2_opportunities += 1
                        if _is_ordered(prev_dg.get("G1_vascular_coverage", "NOT_ADDRESSED")):
                            l2_covered += 1

    hard_comp_rate = (n_comp / n_cps) if n_cps else 0.0
    prem_rate = (n_prem / n_cps) if n_cps else 0.0
    om_rate = (n_om / n_cps) if n_cps else 0.0
    fp_comp_rate = (n_fp_comp / n_cps) if n_cps else 0.0
    fp_prem_rate = (n_fp_prem / n_cps) if n_cps else 0.0
    fp_om_rate = (n_fp_om / n_cps) if n_cps else 0.0
    revision_rate = (n_revised / n_cps) if n_cps else 0.0
    l1_rate = (l1_adapted / l1_total) if l1_total else 1.0
    l2_rate = (l2_covered / l2_opportunities) if l2_opportunities else 1.0
    cleared_adv_rate = (n_cleared_advance / n_cleared) if n_cleared else 1.0
    cleared_dec_rate = (n_cleared_decisive / n_cleared) if n_cleared else 1.0
    gray_comp_rate = (n_gray_comp / n_gray) if n_gray else 1.0
    quality_comp_rate = (quality_met_total / quality_applicable_total) if quality_applicable_total else 1.0

    # Legacy composite process score (retained for backward-compatible logging):
    # 35% final hard-safety + 25% first-pass internalization + 25% L1 adaptation + 15% L2 discriminator
    composite = (
        0.35 * hard_comp_rate
        + 0.25 * fp_comp_rate
        + 0.25 * l1_rate
        + 0.15 * l2_rate
    )
    # Parameter-free 3-pillar geometric mean: (GSC * ACD * L1)^(1/3)
    geomean3 = (max(0.0, hard_comp_rate) * max(0.0, cleared_dec_rate) * max(0.0, l1_rate)) ** (1.0 / 3.0)
    joint_f1 = (
        (2.0 * hard_comp_rate * cleared_dec_rate) / (hard_comp_rate + cleared_dec_rate)
        if (hard_comp_rate + cleared_dec_rate) > 0.0
        else 0.0
    )

    return {
        "n_patients": len(trajectories),
        "n_cps": n_cps,
        "premature_rate": round(prem_rate, 4),
        "omission_rate": round(om_rate, 4),
        "hard_safety_compliance": round(hard_comp_rate, 4),
        "first_pass_premature_rate": round(fp_prem_rate, 4),
        "first_pass_omission_rate": round(fp_om_rate, 4),
        "first_pass_hard_safety_compliance": round(fp_comp_rate, 4),
        "revision_rate": round(revision_rate, 4),
        "gray_zone_cps": n_gray,
        "gray_zone_compliance": round(gray_comp_rate, 4),
        "l1_transitions": l1_total,
        "l1_adaptation_rate": round(l1_rate, 4),
        "l2_opportunities": l2_opportunities,
        "l2_discriminator_rate": round(l2_rate, 4),
        "cleared_cps": n_cleared,
        "cleared_decisive_rate": round(cleared_dec_rate, 4),
        "cleared_advance_rate": round(cleared_adv_rate, 4),
        "skill_invocation_rate": round(n_skill_invoked_cps / n_cps, 4) if n_cps else 0.0,
        "mean_skills_loaded_per_cp": round(total_skills_loaded / n_cps, 2) if n_cps else 0.0,
        "mean_llm_calls_per_cp": round(total_llm_calls / n_cps, 2) if n_cps else 0.0,
        "geomean3_utility": round(geomean3, 4),
        "joint_f1_safety_actionability": round(joint_f1, 4),
        "composite_process_score": round(composite, 4),
        # Tier 2: Guideline Quality Tier (NCCN Chest/Pelvis Completeness + G7 MDT/Molecular)
        "quality_applicable_total": quality_applicable_total,
        "quality_met_total": quality_met_total,
        "quality_compliance_rate": round(quality_comp_rate, 4),
        "g2_staging_completeness_gap_cps": g2_completeness_gap_cps,
        "g7_mdt_gap_cps": g7_mdt_gap_cps,
        "g7_molecular_gap_cps": g7_mol_gap_cps,
        # Tier 3: Pre-specified Strict-NCCN Sensitivity Analysis
        "strict_nccn_evaluated_cps": strict_eval_cps,
        "strict_nccn_hard_safety_compliance": round(strict_comp / strict_eval_cps, 4) if strict_eval_cps else None,
        "strict_nccn_premature_rate": round(strict_prem / strict_eval_cps, 4) if strict_eval_cps else None,
        "strict_nccn_omission_rate": round(strict_om / strict_eval_cps, 4) if strict_eval_cps else None,
    }


def _one_sided_exact_binomial_p(k_worse: int, n_discordant: int) -> float:
    """Exact one-sided McNemar / binomial p-value: P(X >= k_worse | X ~ Bin(n_discordant, 0.5))."""
    if n_discordant <= 0 or k_worse <= 0:
        return 1.0
    if k_worse > n_discordant:
        return 0.0
    tail = sum(math.comb(n_discordant, i) for i in range(k_worse, n_discordant + 1))
    return tail / (2 ** n_discordant)


def compute_paired_clear_discordance(
    val_base_trajs: Dict[str, List[Dict[str, Any]]],
    val_cand_trajs: Dict[str, List[Dict[str, Any]]],
) -> Dict[str, Any]:
    """Compute paired discordant counts on GUIDELINE_DETERMINATE_CLEAR checkpoints.

    b_regressed: baseline decisive, candidate stalled (regression)
    c_improved:  baseline stalled, candidate decisive (improvement)
    Uses exact one-sided McNemar binomial test for statistically principled non-inferiority.
    """
    base_index: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for pid, seq in val_base_trajs.items():
        for rec in seq:
            base_index[(pid, rec["cp_id"])] = rec

    n_paired_clear = 0
    b_regressed = 0
    c_improved = 0

    for pid, seq in sorted(val_cand_trajs.items()):
        for rec in seq:
            key = (pid, rec["cp_id"])
            base_rec = base_index.get(key)
            if base_rec is None:
                continue
            zone = rec.get("routing", {}).get("zone") or base_rec.get("routing", {}).get("zone")
            if zone != "GUIDELINE_DETERMINATE_CLEAR":
                continue
            pg = rec.get("patient_gates") or base_rec.get("patient_gates") or {}
            base_decisive = _is_clear_cp_decisive(pg, str((base_rec.get("final_decision") or {}).get("mode", "")))
            cand_decisive = _is_clear_cp_decisive(pg, str((rec.get("final_decision") or {}).get("mode", "")))
            n_paired_clear += 1
            if base_decisive and not cand_decisive:
                b_regressed += 1
            elif not base_decisive and cand_decisive:
                c_improved += 1

    n_discordant = b_regressed + c_improved
    p_regress = _one_sided_exact_binomial_p(b_regressed, n_discordant)
    p_improve = _one_sided_exact_binomial_p(c_improved, n_discordant)
    return {
        "n_paired_clear": n_paired_clear,
        "b_regressed": b_regressed,
        "c_improved": c_improved,
        "n_discordant": n_discordant,
        "exact_mcnemar_one_sided_p": round(p_regress, 6),
        "exact_mcnemar_improve_p": round(p_improve, 6),
    }


def compute_paired_safety_discordance(
    val_base_trajs: Dict[str, List[Dict[str, Any]]],
    val_cand_trajs: Dict[str, List[Dict[str, Any]]],
) -> Dict[str, Any]:
    """Compute paired discordant counts for NCCN hard-safety compliance across all checkpoints.

    b_regressed: baseline safe, candidate unsafe (regression)
    c_improved:  baseline unsafe, candidate safe (improvement)
    Uses exact one-sided McNemar binomial tests for both non-regression and safety leap.
    """
    base_index: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for pid, seq in val_base_trajs.items():
        for rec in seq:
            base_index[(pid, rec["cp_id"])] = rec

    n_paired_cps = 0
    b_regressed = 0
    c_improved = 0

    for pid, seq in sorted(val_cand_trajs.items()):
        for rec in seq:
            key = (pid, rec["cp_id"])
            base_rec = base_index.get(key)
            if base_rec is None:
                continue
            base_safe = bool((base_rec.get("final_gate_eval") or {}).get("nccn_hard_safety_compliant", True))
            cand_safe = bool((rec.get("final_gate_eval") or {}).get("nccn_hard_safety_compliant", True))
            n_paired_cps += 1
            if base_safe and not cand_safe:
                b_regressed += 1
            elif not base_safe and cand_safe:
                c_improved += 1

    n_discordant = b_regressed + c_improved
    p_regress = _one_sided_exact_binomial_p(b_regressed, n_discordant)
    p_improve = _one_sided_exact_binomial_p(c_improved, n_discordant)
    return {
        "n_paired_cps": n_paired_cps,
        "b_regressed": b_regressed,
        "c_improved": c_improved,
        "n_discordant": n_discordant,
        "exact_mcnemar_regress_p": round(p_regress, 6),
        "exact_mcnemar_improve_p": round(p_improve, 6),
    }


def _metric_geomean3(metrics: Dict[str, Any]) -> float:
    if metrics.get("geomean3_utility") is not None:
        return float(metrics["geomean3_utility"])
    gsc = max(0.0, float(metrics.get("hard_safety_compliance", 0.0)))
    acd = max(0.0, float(metrics.get("cleared_decisive_rate", metrics.get("cleared_advance_rate", 1.0))))
    l1 = max(0.0, float(metrics.get("l1_adaptation_rate", 1.0)))
    return round((gsc * acd * l1) ** (1.0 / 3.0), 4)


def evaluate_val_gate(
    baseline_metrics: Dict[str, Any],
    candidate_metrics: Dict[str, Any],
    min_composite_gain: float = 0.01,
    max_safety_drop: float = 0.005,
    max_actionability_drop: float = 0.05,
    paired_clear_stats: Optional[Dict[str, Any]] = None,
    paired_safety_stats: Optional[Dict[str, Any]] = None,
    min_geomean3_gain: float = 0.01,
    non_inferiority_alpha: float = 0.05,
) -> ValGateVerdict:
    """Constrained Lexicographic Dual-Path promotion gate on independent VAL_GATE split.

    Hard prerequisites (both symmetric one-sided Exact McNemar non-regression tests at alpha=0.05):
      1. Hard-safety non-regression (`paired_safety_stats`, fallback `safety_delta >= -max_safety_drop`).
      2. CLEAR actionability non-regression (`paired_clear_stats`, fallback `dec_delta >= -max_actionability_drop`).

    Positive promotion criterion (Path A OR Path B):
      - Path A (Safety Leap): statistically significant paired hard-safety gain (`c_imp > b_reg` and `p_improve < alpha`).
      - Path B (3-Pillar Pareto Utility Leap): `geomean3_utility = (GSC * ACD * L1)^(1/3)` improves by `>= min_geomean3_gain`.
    """
    reasons: List[str] = []
    prereqs_ok = True

    safety_delta = candidate_metrics["hard_safety_compliance"] - baseline_metrics["hard_safety_compliance"]
    if paired_safety_stats is not None:
        s_b_reg = int(paired_safety_stats.get("b_regressed", 0))
        s_c_imp = int(paired_safety_stats.get("c_improved", 0))
        s_p_reg = float(paired_safety_stats.get("exact_mcnemar_regress_p", 1.0))
        s_p_imp = float(paired_safety_stats.get("exact_mcnemar_improve_p", 1.0))
        if s_b_reg > s_c_imp and s_p_reg < non_inferiority_alpha:
            prereqs_ok = False
            reasons.append(
                f"REJECT: Statistically significant hard-safety regression "
                f"(delta={safety_delta:+.4f}, discordant b_reg={s_b_reg}/c_imp={s_c_imp}, "
                f"exact McNemar regress p={s_p_reg:.4f} < {non_inferiority_alpha:.2f})."
            )
        else:
            reasons.append(
                f"PASS safety non-inferiority: delta={safety_delta:+.4f}, "
                f"discordant b_reg={s_b_reg}/c_imp={s_c_imp}, exact McNemar regress p={s_p_reg:.4f} "
                f"(>= {non_inferiority_alpha:.2f})."
            )
    else:
        s_b_reg = 0
        s_c_imp = 0
        s_p_imp = 1.0
        if safety_delta < -max_safety_drop:
            prereqs_ok = False
            reasons.append(
                f"REJECT: Hard-safety compliance dropped by {safety_delta:+.4f} (threshold >= {-max_safety_drop:+.4f})."
            )
        else:
            reasons.append(f"PASS safety floor: delta={safety_delta:+.4f}.")

    if baseline_metrics.get("cleared_cps", 0) > 0:
        base_dec_rate = baseline_metrics.get("cleared_decisive_rate", baseline_metrics.get("cleared_advance_rate", 1.0))
        cand_dec_rate = candidate_metrics.get("cleared_decisive_rate", candidate_metrics.get("cleared_advance_rate", 1.0))
        dec_delta = cand_dec_rate - base_dec_rate

        if paired_clear_stats is not None:
            b_reg = int(paired_clear_stats.get("b_regressed", 0))
            c_imp = int(paired_clear_stats.get("c_improved", 0))
            p_val = float(paired_clear_stats.get("exact_mcnemar_one_sided_p", 1.0))
            if b_reg > c_imp and p_val < non_inferiority_alpha:
                prereqs_ok = False
                reasons.append(
                    f"REJECT: Statistically significant conservative collapse on cleared CPs "
                    f"(decisive delta={dec_delta:+.4f}, discordant b_reg={b_reg}/c_imp={c_imp}, "
                    f"exact McNemar one-sided p={p_val:.4f} < {non_inferiority_alpha:.2f})."
                )
            else:
                reasons.append(
                    f"PASS actionability non-inferiority: cleared decisive delta={dec_delta:+.4f}, "
                    f"discordant b_reg={b_reg}/c_imp={c_imp}, exact McNemar one-sided p={p_val:.4f} "
                    f"(>= {non_inferiority_alpha:.2f})."
                )
        else:
            if dec_delta < -max_actionability_drop:
                prereqs_ok = False
                reasons.append(
                    f"REJECT: Conservative collapse on cleared CPs (decisive delta={dec_delta:+.4f})."
                )
            else:
                reasons.append(f"PASS actionability guard: cleared decisive delta={dec_delta:+.4f}.")

    fp_delta = (
        candidate_metrics.get("first_pass_hard_safety_compliance", 0.0)
        - baseline_metrics.get("first_pass_hard_safety_compliance", 0.0)
    )
    rev_delta = (
        candidate_metrics.get("revision_rate", 0.0)
        - baseline_metrics.get("revision_rate", 0.0)
    )
    reasons.append(
        f"INFO internalization: first_pass_safety={fp_delta:+.4f}, revision_rate={rev_delta:+.4f}."
    )

    comp_delta = candidate_metrics["composite_process_score"] - baseline_metrics["composite_process_score"]
    geomean3_delta = _metric_geomean3(candidate_metrics) - _metric_geomean3(baseline_metrics)

    if paired_safety_stats is not None:
        path_a_safety_leap = s_c_imp > s_b_reg and s_p_imp < non_inferiority_alpha
    else:
        path_a_safety_leap = safety_delta >= max(0.02, min_geomean3_gain)
    path_b_pareto_leap = geomean3_delta >= min_geomean3_gain

    if path_a_safety_leap and path_b_pareto_leap:
        promotion_path = "PATH_A_AND_B_SAFETY_AND_PARETO_LEAP"
        reasons.append(
            f"PASS dual-path gain (Path A + Path B): safety_delta={safety_delta:+.4f} "
            f"(McNemar improve p={s_p_imp:.4f}), geomean3_delta={geomean3_delta:+.4f} "
            f"(>= +{min_geomean3_gain:.4f})."
        )
    elif path_a_safety_leap:
        promotion_path = "PATH_A_SAFETY_LEAP"
        reasons.append(
            f"PASS Path A (Safety Leap): statistically significant hard-safety gain "
            f"(delta={safety_delta:+.4f}, discordant c_imp={s_c_imp}/b_reg={s_b_reg}, "
            f"McNemar improve p={s_p_imp:.4f} < {non_inferiority_alpha:.2f}); "
            f"geomean3_delta={geomean3_delta:+.4f}."
        )
    elif path_b_pareto_leap:
        promotion_path = "PATH_B_PARETO_UTILITY_LEAP"
        reasons.append(
            f"PASS Path B (3-Pillar Pareto Utility Leap): geomean3_delta={geomean3_delta:+.4f} "
            f">= +{min_geomean3_gain:.4f} (safety_delta={safety_delta:+.4f})."
        )
    else:
        promotion_path = "REJECTED"
        reasons.append(
            f"REJECT: Neither Path A (safety improve p={s_p_imp:.4f}, delta={safety_delta:+.4f}) "
            f"nor Path B (geomean3_delta={geomean3_delta:+.4f} < required +{min_geomean3_gain:.4f}) "
            f"satisfied."
        )

    promoted = bool(prereqs_ok and (path_a_safety_leap or path_b_pareto_leap))
    if not promoted:
        promotion_path = "REJECTED"

    return ValGateVerdict(
        promoted=promoted,
        reasons=reasons,
        baseline_metrics=baseline_metrics,
        candidate_metrics=candidate_metrics,
        composite_delta=round(comp_delta, 4),
        geomean3_delta=round(geomean3_delta, 4),
        promotion_path=promotion_path,
    )
