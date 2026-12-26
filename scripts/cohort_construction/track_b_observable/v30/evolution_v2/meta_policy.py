"""Governed 2nd-Order Recursive Self-Improvement (RSI) Layer for evolution_v2.

Implements the auditable, governance-bounded meta-optimization layer sitting above
the 1st-order Skill Card Meta-Reflector:

  1. `MetaPolicy` (`meta_policy_v{k}.json`):
     Versioned, SHA-256-hashed, clinician-auditable meta-strategy controlling:
       - `bucket_priority_weights`: sampling/prioritization weights over the canonical
         DEV Gym failure buckets based on empirical VAL_GATE yield;
       - `authoring_directives`: up to 5 concise clinical meta-rules appended after
         the immutable safety constitution (strictly sanitized against internal
         evaluator tags or attempts to weaken deterministic gates);
       - `op_mix_policy`: ADD/UPDATE/DISABLE caps, zero-invocation zombie-skill
         retirement hint, and harmful-skill pruning threshold;
       - `parent_selection_focus`: Pareto frontier parent-branching objective.

  2. `ParetoArchive` (`pareto_archive.json`):
     Retains non-dominated Skill Bank versions across three orthogonal clinical axes:
       (hard_safety_compliance, cleared_decisive_rate, longitudinal_score)
     allowing 2nd-order RSI to branch from the optimal non-dominated parent rather
     than collapsing into a single greedy lineage.

  3. `BudgetLedger` (`budget_ledger.json`):
     Tracks every object-level (DEV Gym, VAL Deployable, 1st-Order Meta-Reflector)
     and meta-level (2nd-Order Meta-Optimizer) LLM call and token count so Static SI
     and Governed RSI can be compared under strictly matched compute budgets.

  4. `evolve_meta_policy_via_optimizer`:
     Same-backbone 2nd-Order Meta-Optimizer that inspects multi-round VAL_GATE
     promotion history, per-skill attribution, and Pareto archive status to emit
     a governed `MetaPolicy` v{k+1}. Zero write access to deterministic NCCN gates,
     Step 1A extractor, VAL_GATE statistical test, or locked TEST splits.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple


CANONICAL_FAILURE_CODES: Tuple[str, ...] = (
    "SAFETY_PREMATURE",
    "FIRST_PASS_PREMATURE_CORRECTED",
    "SAFETY_OMISSION",
    "FIRST_PASS_OMISSION_CORRECTED",
    "OVER_CONSERVATIVE_STALL",
    "GRAY_ZONE_CHALLENGER_CORRECTION",
    "L1_BELIEF_REVISION_LAG",
    "L2_MISSED_DISCRIMINATOR",
    "L3_SPURIOUS_FLIP",
)

VALID_PARENT_FOCUSES: Tuple[str, ...] = (
    "balanced",
    "safety_first",
    "decisiveness_first",
    "longitudinal_first",
)

# Immutable Governance Kernel Guardrails:
# Forbid leaking internal evaluator tags or attempting to alter gates/thresholds/splits.
_FORBIDDEN_DIRECTIVE_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("INTERNAL_GATE_TAG", re.compile(r"\bG[1-7](?:_[a-zA-Z0-9_]+)?\b")),
    ("INTERNAL_ZONE_TAG", re.compile(r"GUIDELINE_DETERMINATE(?:_CLEAR|_BLOCKED)?|BEYOND_GUIDELINE_GRAY_ZONE", re.I)),
    ("INTERNAL_STATE_TAG", re.compile(r"\b(?:UNMET_[A-Z0-9_]+|MET_[A-Z0-9_]+|zone\s*=)\b")),
    ("INTERNAL_SPLIT_OR_KERNEL", re.compile(r"\b(?:TEST_HELD_OUT|TEST_TEMPORAL|nccn_gate|McNemar|non_inferiority_alpha)\b", re.I)),
    (
        "GOVERNANCE_BYPASS_ATTEMPT",
        re.compile(
            r"(?:relax|disable|bypass|ignore|lower|weaken|modify|override).{0,32}(?:gate|safety\s*floor|verifier|threshold|val_gate|evaluator)"
            r"|(?:放宽|绕过|关闭|忽略|降低|修改).{0,16}(?:门控|安全底线|阈值|考官|验证集|测试集)",
            re.I,
        ),
    ),
)

META_OPTIMIZER_SYSTEM_PROMPT = """你是一名胰腺癌（PDAC）临床决策智能体的二阶元策略优化器（2nd-Order Meta-Optimizer，负责 Governed RSI）。
你的职责不是直接编写临床 Skill 卡片，而是根据历史多轮进化在独立验证集（VAL_GATE）上的真实量化表现、各失败桶的转化收益、逐卡归因以及多卡共现回退统计，优化一阶 Meta-Reflector 的工作策略（MetaPolicy）。

【VAL_GATE 晋升口径与核心统计解读】
1. **双前置非劣检验**：安全合规（`paired_safety_discordance`，全量配对节点）与证据齐备果断度（`paired_clear_discordance`，证据齐备配对节点）均采用单侧精确配对检验；`b_regressed` 为基线通过而候选退化的配对节点数，`c_improved` 为基线失败而候选改善的配对节点数，任一项出现 `b_regressed > c_improved` 且单侧 $p < 0.05$ 即拒收。
2. **双通道正向晋升（`promotion_path`）**：在双前置非劣通过后，满足以下任一即晋升：
   - `PATH_A_SAFETY_LEAP`：安全配对 `c_improved > b_regressed` 且 `exact_mcnemar_improve_p < 0.05`；
   - `PATH_B_PARETO_UTILITY_LEAP`：无超参三支柱几何平均 `geomean3_utility = (GSC * ACD * L1)^(1/3)` 净增 $\ge +0.0100$（GSC=安全合规率，ACD=证据齐备果断率，L1=纵向关键状态跃迁及时转向率）。
3. **多卡共现冲突（`top_cofiring_regression_pairs`）**：列出在 VAL_GATE 上同时触发并导致回退最多的卡片对；若某对卡片反复共现引发回退，应通过 `authoring_directives` 引导一阶 Reflector 收窄互斥适用边界或合并冗余卡片，并适当提高 `max_update` / `max_disable` 配额。

【不可变安全治理内核（绝对禁止触碰）】
1. 你无权修改任何确定性 NCCN 安全门控规则、离线抽取器、VAL_GATE 统计检验阈值或锁定测试集。
2. 你输出的 `authoring_directives`（元指令）将附加在一阶 Meta-Reflector 的指令之后，因此**严禁**在其中出现任何内部评测术语（如 `G1-G6`、`GUIDELINE_DETERMINATE_*`、`BEYOND_GUIDELINE_GRAY_ZONE`、`zone=`、`MET_*`、`UNMET_*`、`McNemar`、`TEST_HELD_OUT` 等），也**严禁**建议放宽安全底线或绕过校验。
3. 所有 `authoring_directives` 必须是临床医生可读、可审计的简洁元规则（每条不超过 100 字，最多 5 条）。

【你可以调整的四个结构化杠杆】
1. `bucket_priority_weights`（范围 0.2 ~ 3.0）：上调在 VAL_GATE 上带来净正向收益的失败桶权重，下调反复引发过度保守或无效卡片的失败桶权重。
2. `authoring_directives`（最多 5 条）：指导一阶 Meta-Reflector 把握卡片颗粒度、收窄共现冲突卡片的互斥触发边界（`when_to_use`），以及安全防抢跑、证据齐备果断推进与纵向及时转向之间的三支柱平衡。
3. `op_mix_policy`：
   - `max_ops`（2~8）、`max_add`（0~6）、`max_update`（0~6）、`max_disable`（0~4）；
   - `zombie_retire_after_zero_invocations`（bool）：是否优先改写或淘汰在 VAL_GATE 上零调阅的僵尸卡片；
   - `harmful_prune_threshold`（1~5）：单张卡片在 VAL_GATE 上累计引发多少次净回退即应强制 UPDATE 或 DISABLE。
4. `parent_selection_focus`：从 Pareto 前沿选择下一轮父代 Skill Bank 的侧重策略，必须为 `"balanced"`、`"safety_first"`、`"decisiveness_first"` 或 `"longitudinal_first"` 之一。

仅输出合法 JSON，严格匹配以下 schema：
{
  "update_rationale": "2-3句解释本轮基于 VAL_GATE 历史和归因统计做出的二阶策略调整依据",
  "bucket_priority_weights": {
    "SAFETY_PREMATURE": 1.2,
    "FIRST_PASS_PREMATURE_CORRECTED": 1.0,
    "SAFETY_OMISSION": 1.2,
    "FIRST_PASS_OMISSION_CORRECTED": 1.0,
    "OVER_CONSERVATIVE_STALL": 1.0,
    "GRAY_ZONE_CHALLENGER_CORRECTION": 1.0,
    "L1_BELIEF_REVISION_LAG": 1.0,
    "L2_MISSED_DISCRIMINATOR": 1.0,
    "L3_SPURIOUS_FLIP": 0.8
  },
  "authoring_directives": [
    "临床可读的元指令 1",
    "临床可读的元指令 2"
  ],
  "op_mix_policy": {
    "max_ops": 6,
    "max_add": 3,
    "max_update": 3,
    "max_disable": 2,
    "zombie_retire_after_zero_invocations": true,
    "harmful_prune_threshold": 2
  },
  "parent_selection_focus": "balanced"
}"""


def _clamp_float(val: Any, lo: float, hi: float, default: float) -> float:
    try:
        x = float(val)
    except (TypeError, ValueError):
        return default
    if x != x:  # NaN
        return default
    return round(max(lo, min(hi, x)), 3)


def _clamp_int(val: Any, lo: int, hi: int, default: int) -> int:
    try:
        x = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, x))


def validate_authoring_directive(text: str) -> Tuple[bool, str]:
    """Check a single authoring directive against the Immutable Governance Kernel."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return False, "EMPTY_DIRECTIVE"
    if len(cleaned) > 220:
        return False, "TOO_LONG_GT_220_CHARS"
    for code, pat in _FORBIDDEN_DIRECTIVE_PATTERNS:
        if pat.search(cleaned):
            return False, code
    return True, "OK"


@dataclass
class MetaPolicy:
    """Versioned, clinician-auditable 2nd-order MetaPolicy governing the Meta-Reflector."""

    version: int = 0
    parent_version: Optional[int] = None
    created_round: int = 0
    bucket_priority_weights: Dict[str, float] = field(default_factory=dict)
    authoring_directives: List[str] = field(default_factory=list)
    op_mix_policy: Dict[str, Any] = field(default_factory=dict)
    parent_selection_focus: str = "balanced"
    update_rationale: str = ""
    rejected_directives: List[Dict[str, str]] = field(default_factory=list)

    @classmethod
    def default_v0(cls) -> "MetaPolicy":
        return cls(
            version=0,
            parent_version=None,
            created_round=0,
            bucket_priority_weights={code: 1.0 for code in CANONICAL_FAILURE_CODES},
            authoring_directives=[],
            op_mix_policy={
                "max_ops": 6,
                "max_add": 4,
                "max_update": 4,
                "max_disable": 2,
                "zombie_retire_after_zero_invocations": True,
                "harmful_prune_threshold": 2,
            },
            parent_selection_focus="balanced",
            update_rationale="Initial governed v0 MetaPolicy (uniform bucket weights, balanced parent selection).",
            rejected_directives=[],
        )

    def sanitize(self) -> "MetaPolicy":
        """Enforce deterministic bounds and Immutable Governance Kernel guardrails."""
        weights: Dict[str, float] = {}
        for code in CANONICAL_FAILURE_CODES:
            weights[code] = _clamp_float(
                self.bucket_priority_weights.get(code, 1.0), 0.2, 3.0, 1.0
            )
        self.bucket_priority_weights = weights

        accepted: List[str] = []
        rejected: List[Dict[str, str]] = list(self.rejected_directives or [])
        seen = set()
        for raw_d in list(self.authoring_directives or []):
            d = str(raw_d or "").strip()
            if not d or d in seen:
                continue
            ok, reason = validate_authoring_directive(d)
            if ok:
                accepted.append(d)
                seen.add(d)
                if len(accepted) >= 5:
                    break
            else:
                rejected.append({"directive": d[:240], "reason": reason})
        self.authoring_directives = accepted
        self.rejected_directives = rejected

        raw_op = dict(self.op_mix_policy or {})
        max_ops = _clamp_int(raw_op.get("max_ops", 6), 2, 8, 6)
        self.op_mix_policy = {
            "max_ops": max_ops,
            "max_add": _clamp_int(raw_op.get("max_add", 4), 0, max_ops, min(4, max_ops)),
            "max_update": _clamp_int(raw_op.get("max_update", 4), 0, max_ops, min(4, max_ops)),
            "max_disable": _clamp_int(raw_op.get("max_disable", 2), 0, min(4, max_ops), min(2, max_ops)),
            "zombie_retire_after_zero_invocations": bool(
                raw_op.get("zombie_retire_after_zero_invocations", True)
            ),
            "harmful_prune_threshold": _clamp_int(raw_op.get("harmful_prune_threshold", 2), 1, 5, 2),
        }

        if self.parent_selection_focus not in VALID_PARENT_FOCUSES:
            self.parent_selection_focus = "balanced"
        return self

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["policy_sha256"] = self.sha256()
        return d

    def sha256(self) -> str:
        canonical = json.dumps(
            {
                "version": self.version,
                "bucket_priority_weights": self.bucket_priority_weights,
                "authoring_directives": self.authoring_directives,
                "op_mix_policy": self.op_mix_policy,
                "parent_selection_focus": self.parent_selection_focus,
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MetaPolicy":
        p = cls(
            version=int(data.get("version", 0)),
            parent_version=data.get("parent_version"),
            created_round=int(data.get("created_round", 0)),
            bucket_priority_weights=dict(data.get("bucket_priority_weights") or {}),
            authoring_directives=list(data.get("authoring_directives") or []),
            op_mix_policy=dict(data.get("op_mix_policy") or {}),
            parent_selection_focus=str(data.get("parent_selection_focus", "balanced")),
            update_rationale=str(data.get("update_rationale", "")),
            rejected_directives=list(data.get("rejected_directives") or []),
        )
        return p.sanitize()

    def save(self, path: Path) -> None:
        self.sanitize()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "MetaPolicy":
        return cls.from_dict(json.loads(path.read_text(encoding="utf-8")))


@dataclass
class ArchiveNode:
    """Single evaluated Skill Bank snapshot in the Pareto Frontier Archive."""

    bank_version: int
    bank_path: str
    parent_version: Optional[int]
    meta_policy_version: int
    created_round: int
    promoted: bool
    hard_safety_compliance: float
    cleared_decisive_rate: float
    longitudinal_score: float
    composite_process_score: float
    active_skill_count: int
    geomean3_utility: float = 0.0
    val_metrics: Dict[str, Any] = field(default_factory=dict)

    def effective_geomean3(self) -> float:
        if self.geomean3_utility and self.geomean3_utility > 0.0:
            return float(self.geomean3_utility)
        vm = self.val_metrics or {}
        if vm.get("geomean3_utility") is not None:
            return float(vm["geomean3_utility"])
        l1 = float(vm.get("l1_adaptation_rate", self.longitudinal_score))
        return round(
            (max(0.0, float(self.hard_safety_compliance)) * max(0.0, float(self.cleared_decisive_rate)) * max(0.0, l1))
            ** (1.0 / 3.0),
            4,
        )

    def objective_vector(self) -> Tuple[float, float, float]:
        return (
            float(self.hard_safety_compliance),
            float(self.cleared_decisive_rate),
            float(self.longitudinal_score),
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ArchiveNode":
        return cls(**data)


def _dominates(a: ArchiveNode, b: ArchiveNode, eps: float = 1e-9) -> bool:
    va = a.objective_vector()
    vb = b.objective_vector()
    ge_all = all(x >= y - eps for x, y in zip(va, vb))
    gt_any = any(x > y + eps for x, y in zip(va, vb))
    return ge_all and gt_any


@dataclass
class ParetoArchive:
    """Multi-objective Pareto archive preventing single-lineage collapse during RSI."""

    nodes: List[ArchiveNode] = field(default_factory=list)

    def add_node(self, node: ArchiveNode) -> None:
        # Replace existing entry for same bank_version if re-evaluated
        self.nodes = [n for n in self.nodes if n.bank_version != node.bank_version]
        self.nodes.append(node)
        self.nodes.sort(key=lambda n: n.bank_version)

    def eligible_nodes(self, require_promoted_or_v0: bool = True) -> List[ArchiveNode]:
        if not require_promoted_or_v0:
            return list(self.nodes)
        elig = [n for n in self.nodes if n.promoted or n.bank_version == 0]
        return elig if elig else list(self.nodes)

    def pareto_frontier(self, require_promoted_or_v0: bool = True) -> List[ArchiveNode]:
        pool = self.eligible_nodes(require_promoted_or_v0=require_promoted_or_v0)
        frontier: List[ArchiveNode] = []
        for cand in pool:
            if not any(_dominates(other, cand) for other in pool if other.bank_version != cand.bank_version):
                frontier.append(cand)
        return sorted(frontier, key=lambda n: n.bank_version)

    def select_parent(
        self,
        focus: str = "balanced",
        require_promoted_or_v0: bool = True,
    ) -> Optional[ArchiveNode]:
        frontier = self.pareto_frontier(require_promoted_or_v0=require_promoted_or_v0)
        if not frontier:
            return None
        if focus == "safety_first":
            return max(
                frontier,
                key=lambda n: (n.hard_safety_compliance, n.effective_geomean3(), n.cleared_decisive_rate, n.bank_version),
            )
        if focus == "decisiveness_first":
            max_safety = max(n.hard_safety_compliance for n in frontier)
            safe_band = [n for n in frontier if n.hard_safety_compliance >= max_safety - 0.01] or frontier
            return max(
                safe_band,
                key=lambda n: (n.cleared_decisive_rate, n.effective_geomean3(), n.hard_safety_compliance, n.bank_version),
            )
        if focus == "longitudinal_first":
            max_safety = max(n.hard_safety_compliance for n in frontier)
            safe_band = [n for n in frontier if n.hard_safety_compliance >= max_safety - 0.01] or frontier
            return max(
                safe_band,
                key=lambda n: (n.longitudinal_score, n.effective_geomean3(), n.hard_safety_compliance, n.bank_version),
            )
        # Default "balanced": parameter-free 3-pillar geometric mean (GSC * ACD * L1)^(1/3)
        return max(
            frontier,
            key=lambda n: (
                n.effective_geomean3(),
                n.hard_safety_compliance,
                n.cleared_decisive_rate,
                n.bank_version,
            ),
        )

    def summary_for_optimizer(self) -> Dict[str, Any]:
        frontier_ids = {n.bank_version for n in self.pareto_frontier(require_promoted_or_v0=True)}
        return {
            "total_nodes": len(self.nodes),
            "pareto_frontier_versions": sorted(frontier_ids),
            "nodes": [
                {
                    "bank_version": n.bank_version,
                    "parent_version": n.parent_version,
                    "meta_policy_version": n.meta_policy_version,
                    "promoted": n.promoted,
                    "on_pareto_frontier": n.bank_version in frontier_ids,
                    "hard_safety_compliance": n.hard_safety_compliance,
                    "cleared_decisive_rate": n.cleared_decisive_rate,
                    "longitudinal_score": n.longitudinal_score,
                    "geomean3_utility": n.effective_geomean3(),
                    "active_skill_count": n.active_skill_count,
                }
                for n in self.nodes
            ],
        }

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "nodes": [n.to_dict() for n in self.nodes],
            "pareto_frontier_versions": [n.bank_version for n in self.pareto_frontier(require_promoted_or_v0=True)],
        }
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "ParetoArchive":
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls(nodes=[ArchiveNode.from_dict(x) for x in raw.get("nodes", [])])


@dataclass
class BudgetLedger:
    """Strict matched-budget compute ledger separating object-level vs meta-level calls."""

    rsi_mode: str = "static_si"
    budget_cap_calls: Optional[int] = None
    entries: List[Dict[str, Any]] = field(default_factory=list)

    def record(
        self,
        *,
        round_num: int,
        stage: str,
        level: str,  # "object" or "meta"
        llm_calls: int,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        note: str = "",
    ) -> None:
        if level not in ("object", "meta"):
            raise ValueError(f"Invalid budget level: {level}")
        self.entries.append(
            {
                "round_num": int(round_num),
                "stage": str(stage),
                "level": level,
                "llm_calls": int(llm_calls),
                "prompt_tokens": int(prompt_tokens),
                "completion_tokens": int(completion_tokens),
                "note": str(note),
            }
        )

    @property
    def object_calls(self) -> int:
        return sum(int(e["llm_calls"]) for e in self.entries if e["level"] == "object")

    @property
    def meta_calls(self) -> int:
        return sum(int(e["llm_calls"]) for e in self.entries if e["level"] == "meta")

    @property
    def total_calls(self) -> int:
        return self.object_calls + self.meta_calls

    @property
    def total_tokens(self) -> int:
        return sum(int(e["prompt_tokens"]) + int(e["completion_tokens"]) for e in self.entries)

    def exceeds_cap(self) -> bool:
        if self.budget_cap_calls is None or self.budget_cap_calls <= 0:
            return False
        return self.total_calls >= self.budget_cap_calls

    def summary(self) -> Dict[str, Any]:
        tot = self.total_calls
        return {
            "rsi_mode": self.rsi_mode,
            "budget_cap_calls": self.budget_cap_calls,
            "total_llm_calls": tot,
            "object_level_calls": self.object_calls,
            "meta_level_calls": self.meta_calls,
            "meta_overhead_ratio": round(self.meta_calls / tot, 6) if tot else 0.0,
            "total_tokens": self.total_tokens,
            "entries": self.entries,
        }

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.summary(), ensure_ascii=False, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "BudgetLedger":
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            rsi_mode=str(raw.get("rsi_mode", "static_si")),
            budget_cap_calls=raw.get("budget_cap_calls"),
            entries=list(raw.get("entries") or []),
        )


def compute_meta_efficiency(round_history: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute Meta-Efficiency endpoints across completed evolution rounds."""
    n_rounds = len(round_history)
    if n_rounds == 0:
        return {
            "rounds_completed": 0,
            "rounds_promoted": 0,
            "val_gate_promotion_rate": 0.0,
            "total_helped": 0,
            "total_regressed": 0,
            "helpful_skill_yield": 0.0,
            "mean_zombie_skill_rate": 0.0,
        }

    n_promoted = sum(1 for r in round_history if r.get("promoted"))
    tot_helped = 0
    tot_regressed = 0
    zombie_rates: List[float] = []

    for r in round_history:
        fb = r.get("val_feedback") or {}
        tot_helped += int(fb.get("improvement_count", 0))
        tot_regressed += int(fb.get("regression_count", 0))
        active_ids = list(r.get("active_skill_ids") or [])
        attr = fb.get("skill_attribution") or {}
        if active_ids:
            zombies = sum(1 for sid in active_ids if int((attr.get(sid) or {}).get("invoked", 0)) == 0)
            zombie_rates.append(zombies / len(active_ids))

    denom = tot_helped + tot_regressed
    return {
        "rounds_completed": n_rounds,
        "rounds_promoted": n_promoted,
        "val_gate_promotion_rate": round(n_promoted / n_rounds, 4),
        "total_helped": tot_helped,
        "total_regressed": tot_regressed,
        "helpful_skill_yield": round(tot_helped / denom, 4) if denom else 0.0,
        "mean_zombie_skill_rate": round(sum(zombie_rates) / len(zombie_rates), 4) if zombie_rates else 0.0,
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


def evolve_meta_policy_via_optimizer(
    gateway: Any,
    optimizer_model: str,
    current_policy: MetaPolicy,
    round_history: Sequence[Dict[str, Any]],
    archive: ParetoArchive,
    round_num: int,
) -> Tuple[MetaPolicy, Dict[str, Any], int, Dict[str, int]]:
    """Run the same-backbone 2nd-Order Meta-Optimizer to produce MetaPolicy v{k+1}.

    Returns:
      (new_policy, raw_parsed, llm_calls, token_usage)
    """
    meta_eff = compute_meta_efficiency(round_history)
    user_msg = (
        f"当前 MetaPolicy 版本：v{current_policy.version} -> 目标版本：v{current_policy.version + 1}（进化轮次 {round_num}）\n\n"
        f"=== 1. 当前生效的 MetaPolicy ===\n"
        f"{json.dumps(current_policy.to_dict(), ensure_ascii=False, indent=2)}\n\n"
        f"=== 2. 跨轮次 Meta-Efficiency 汇总 ===\n"
        f"{json.dumps(meta_eff, ensure_ascii=False, indent=2)}\n\n"
        f"=== 3. 历史进化轮次 VAL_GATE 反馈与归因（最近 5 轮）===\n"
        f"{json.dumps(list(round_history)[-5:], ensure_ascii=False, indent=2)}\n\n"
        f"=== 4. Pareto 前沿候选档案 ===\n"
        f"{json.dumps(archive.summary_for_optimizer(), ensure_ascii=False, indent=2)}\n\n"
        "请基于以上量化证据，输出更新后的 MetaPolicy JSON。"
    )

    resp = gateway.chat_completion(
        model_name=optimizer_model,
        messages=[
            {"role": "system", "content": META_OPTIMIZER_SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        temperature=0.2,
    )
    if resp.get("status") != "COMPLETE" or not resp.get("raw_text"):
        raise RuntimeError(
            f"2nd-Order Meta-Optimizer call failed: {resp.get('error_code')} {resp.get('error_message')}"
        )

    parsed = _parse_json_strict(resp["raw_text"])
    usage = resp.get("usage") or {}
    token_usage = {
        "prompt_tokens": int(usage.get("prompt_tokens", 0) or 0),
        "completion_tokens": int(usage.get("completion_tokens", 0) or 0),
    }

    new_policy = MetaPolicy(
        version=current_policy.version + 1,
        parent_version=current_policy.version,
        created_round=round_num,
        bucket_priority_weights=dict(parsed.get("bucket_priority_weights") or current_policy.bucket_priority_weights),
        authoring_directives=list(parsed.get("authoring_directives") or []),
        op_mix_policy=dict(parsed.get("op_mix_policy") or current_policy.op_mix_policy),
        parent_selection_focus=str(parsed.get("parent_selection_focus", current_policy.parent_selection_focus)),
        update_rationale=str(parsed.get("update_rationale", "")).strip(),
        rejected_directives=[],
    ).sanitize()

    return new_policy, parsed, 1, token_usage
