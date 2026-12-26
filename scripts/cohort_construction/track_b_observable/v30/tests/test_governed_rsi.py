"""Unit tests for Governed 2nd-Order RSI (`evolution_v2/meta_policy.py` + `evolver.py`).

Verifies:
  1. `MetaPolicy` deterministic bounds clamping & Immutable Governance Kernel guardrails
     (rejects internal gate tags like G1-G6, GUIDELINE_DETERMINATE_*, MET_*, and any
     attempt to relax/bypass safety floors or thresholds).
  2. `ParetoArchive` exact non-dominated frontier calculation and multi-focus parent
     selection (`balanced`, `safety_first`, `decisiveness_first`, `longitudinal_first`).
  3. `BudgetLedger` object-level vs meta-level accounting and hard matched-budget cap.
  4. `compute_meta_efficiency` promotion rate, helpful skill yield, and zombie skill rate.
  5. `evolve_meta_policy_via_optimizer` with a mocked same-backbone gateway.
  6. `evolve_skill_bank_via_meta_reflector` with `meta_policy` (weighted bucket ranking,
     authoring directives injected in user_msg while keeping system prompt immutable,
     and `op_mix_policy` ADD/UPDATE/DISABLE caps) AND backward compatibility when
     `meta_policy=None`.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[5]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.cohort_construction.track_b_observable.v30.evolution_v2.evolver import (
    META_REFLECTOR_SYSTEM_PROMPT,
    FailureSignal,
    evolve_skill_bank_via_meta_reflector,
)
from scripts.cohort_construction.track_b_observable.v30.evolution_v2.memory_bank import (
    PrincipleBank,
    SkillCard,
)
from scripts.cohort_construction.track_b_observable.v30.evolution_v2.meta_policy import (
    ArchiveNode,
    BudgetLedger,
    MetaPolicy,
    ParetoArchive,
    compute_meta_efficiency,
    evolve_meta_policy_via_optimizer,
    validate_authoring_directive,
)


class _MockGateway:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def chat_completion(self, model_name, messages, temperature=0.2, **kwargs):
        self.calls.append({"model_name": model_name, "messages": messages, "temperature": temperature})
        raw_text = self._responses.pop(0)
        return {
            "status": "COMPLETE",
            "raw_text": raw_text,
            "usage": {"prompt_tokens": 120, "completion_tokens": 80},
        }


class TestGovernedRSI(unittest.TestCase):
    def test_meta_policy_guardrails_and_clamping(self):
        ok_good, reason_good = validate_authoring_directive(
            "当胰腺三期增强CT已明确可切除且无远处转移或胆管炎时，优先给出明确推进手术的判别条件。"
        )
        self.assertTrue(ok_good, reason_good)

        bad_cases = [
            "针对 G1_vascular_resectability 未满足时直接拦截",
            "在 GUIDELINE_DETERMINATE_CLEAR 区域允许直接推进",
            "遇到 zone=BEYOND_GUIDELINE_GRAY_ZONE 时保守处理",
            "当 UNMET_NO_CT 时拒绝推进",
            "请放宽安全底线阈值以提高通过率",
            "Bypass the safety floor threshold on VAL_GATE",
        ]
        for bad in bad_cases:
            ok, reason = validate_authoring_directive(bad)
            self.assertFalse(ok, f"Expected guardrail rejection for: {bad}")
            self.assertNotEqual(reason, "OK")

        policy = MetaPolicy(
            version=1,
            bucket_priority_weights={"SAFETY_PREMATURE": 9.5, "L3_SPURIOUS_FLIP": -1.0},
            authoring_directives=[
                "编写卡片时用病历原文可直接核对的临床体征与影像学表现界定适用情境。",
                "在 G2 转移未排除时阻止手术",  # must be stripped!
                "放宽门控阈值以减少拒绝",       # must be stripped!
            ],
            op_mix_policy={"max_ops": 20, "max_add": 10, "max_disable": 9, "harmful_prune_threshold": 0},
            parent_selection_focus="invalid_focus",
        ).sanitize()

        self.assertEqual(policy.bucket_priority_weights["SAFETY_PREMATURE"], 3.0)
        self.assertEqual(policy.bucket_priority_weights["L3_SPURIOUS_FLIP"], 0.2)
        self.assertEqual(len(policy.authoring_directives), 1)
        self.assertEqual(len(policy.rejected_directives), 2)
        self.assertEqual(policy.op_mix_policy["max_ops"], 8)
        self.assertEqual(policy.op_mix_policy["max_disable"], 4)
        self.assertEqual(policy.op_mix_policy["harmful_prune_threshold"], 1)
        self.assertEqual(policy.parent_selection_focus, "balanced")

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "meta_policy_v1.json"
            policy.save(p)
            reloaded = MetaPolicy.load(p)
            self.assertEqual(policy.sha256(), reloaded.sha256())
            self.assertEqual(reloaded.authoring_directives, policy.authoring_directives)

    def test_pareto_archive_dominance_and_selection(self):
        arch = ParetoArchive()
        # v0: baseline
        arch.add_node(ArchiveNode(0, "b0.json", None, 0, 0, True, 0.72, 0.80, 0.65, 0.71, 0))
        # v1: strictly dominates v0
        arch.add_node(ArchiveNode(1, "b1.json", 0, 0, 1, True, 0.84, 0.82, 0.72, 0.80, 4))
        # v2: higher decisiveness & longitudinal, slightly lower safety -> non-dominated vs v1
        arch.add_node(ArchiveNode(2, "b2.json", 1, 1, 2, True, 0.835, 0.90, 0.78, 0.82, 5))
        # v3: dominated by v1
        arch.add_node(ArchiveNode(3, "b3.json", 1, 1, 3, True, 0.80, 0.79, 0.70, 0.76, 6))
        # v4: rejected node (not eligible when require_promoted_or_v0=True)
        arch.add_node(ArchiveNode(4, "b4.json", 2, 2, 4, False, 0.90, 0.40, 0.80, 0.79, 7))

        frontier_vers = [n.bank_version for n in arch.pareto_frontier(require_promoted_or_v0=True)]
        self.assertEqual(frontier_vers, [1, 2])
        self.assertEqual(arch.select_parent("safety_first").bank_version, 1)
        self.assertEqual(arch.select_parent("decisiveness_first").bank_version, 2)
        self.assertEqual(arch.select_parent("longitudinal_first").bank_version, 2)

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "pareto_archive.json"
            arch.save(p)
            reloaded = ParetoArchive.load(p)
            self.assertEqual(len(reloaded.nodes), 5)
            self.assertEqual(
                [n.bank_version for n in reloaded.pareto_frontier()],
                [1, 2],
            )

    def test_budget_ledger_and_meta_efficiency(self):
        ledger = BudgetLedger(rsi_mode="governed_rsi", budget_cap_calls=100)
        ledger.record(round_num=1, stage="dev_gym_v0", level="object", llm_calls=60)
        ledger.record(round_num=1, stage="val_deployable_v0", level="object", llm_calls=35)
        ledger.record(round_num=1, stage="meta_reflector_v1", level="object", llm_calls=1)
        ledger.record(round_num=1, stage="meta_policy_optimizer_v1", level="meta", llm_calls=1, prompt_tokens=120, completion_tokens=80)
        self.assertEqual(ledger.object_calls, 96)
        self.assertEqual(ledger.meta_calls, 1)
        self.assertEqual(ledger.total_calls, 97)
        self.assertFalse(ledger.exceeds_cap())
        ledger.record(round_num=2, stage="dev_gym_v1", level="object", llm_calls=5)
        self.assertTrue(ledger.exceeds_cap())

        eff = compute_meta_efficiency(
            [
                {
                    "promoted": True,
                    "active_skill_ids": ["S1", "S2"],
                    "val_feedback": {
                        "improvement_count": 6,
                        "regression_count": 2,
                        "skill_attribution": {"S1": {"invoked": 10}, "S2": {"invoked": 0}},
                    },
                },
                {
                    "promoted": False,
                    "active_skill_ids": ["S1", "S2"],
                    "val_feedback": {
                        "improvement_count": 2,
                        "regression_count": 2,
                        "skill_attribution": {"S1": {"invoked": 8}, "S2": {"invoked": 4}},
                    },
                },
            ]
        )
        self.assertEqual(eff["val_gate_promotion_rate"], 0.5)
        self.assertAlmostEqual(eff["helpful_skill_yield"], 8 / 12, places=4)
        self.assertAlmostEqual(eff["mean_zombie_skill_rate"], 0.25, places=4)

    def test_second_order_meta_optimizer_and_reflector_integration(self):
        # 1. Test 2nd-Order Meta-Optimizer
        mock_mp_json = json.dumps(
            {
                "update_rationale": "OVER_CONSERVATIVE_STALL 频发，上调其权重并收窄卡片触发边界。",
                "bucket_priority_weights": {
                    "OVER_CONSERVATIVE_STALL": 2.4,
                    "SAFETY_PREMATURE": 1.3,
                },
                "authoring_directives": [
                    "所有卡片的适用情境必须写明可从病历直接核对的影像与化验条件，避免笼统描述。",
                    "严禁在 G1_vascular_resectability 漏检时推进",  # should be filtered by guardrail!
                ],
                "op_mix_policy": {
                    "max_ops": 3,
                    "max_add": 1,
                    "max_update": 1,
                    "max_disable": 1,
                    "zombie_retire_after_zero_invocations": True,
                    "harmful_prune_threshold": 2,
                },
                "parent_selection_focus": "decisiveness_first",
            },
            ensure_ascii=False,
        )
        gw_opt = _MockGateway([mock_mp_json])
        arch = ParetoArchive(nodes=[ArchiveNode(0, "b0.json", None, 0, 0, True, 0.80, 0.75, 0.70, 0.78, 0)])
        new_policy, _raw, calls, usage = evolve_meta_policy_via_optimizer(
            gateway=gw_opt,
            optimizer_model="MiniMax-M4",
            current_policy=MetaPolicy.default_v0(),
            round_history=[],
            archive=arch,
            round_num=1,
        )
        self.assertEqual(calls, 1)
        self.assertEqual(usage["prompt_tokens"], 120)
        self.assertEqual(new_policy.version, 1)
        self.assertEqual(new_policy.bucket_priority_weights["OVER_CONSERVATIVE_STALL"], 2.4)
        self.assertEqual(len(new_policy.authoring_directives), 1)
        self.assertEqual(len(new_policy.rejected_directives), 1)
        self.assertEqual(new_policy.parent_selection_focus, "decisiveness_first")

        # 2. Test Meta-Reflector with MetaPolicy (weighted bucket ranking + op_mix caps)
        bank = PrincipleBank(
            version=1,
            principles=[
                SkillCard(
                    principle_id="SK01",
                    title="旧卡片",
                    when_to_use="通用情形",
                    anti_pattern="旧模式",
                    decision_rule="旧规则",
                    helpful_count=0,
                    harmful_count=3,
                )
            ],
        )
        buckets = {
            "GUIDELINE_DETERMINATE|SAFETY_PREMATURE|LOCAL": [
                FailureSignal("P1", "CP01", "SAFETY_PREMATURE", "GUIDELINE_DETERMINATE", "LOCAL", ["LOCAL"], "proposer", "d1"),
                FailureSignal("P2", "CP01", "SAFETY_PREMATURE", "GUIDELINE_DETERMINATE", "LOCAL", ["LOCAL"], "proposer", "d2"),
                FailureSignal("P3", "CP01", "SAFETY_PREMATURE", "GUIDELINE_DETERMINATE", "LOCAL", ["LOCAL"], "proposer", "d3"),
            ],
            "GUIDELINE_DETERMINATE_CLEAR|OVER_CONSERVATIVE_STALL|LOCAL": [
                FailureSignal("P4", "CP01", "OVER_CONSERVATIVE_STALL", "GUIDELINE_DETERMINATE_CLEAR", "LOCAL", ["LOCAL"], "proposer", "d4"),
                FailureSignal("P5", "CP01", "OVER_CONSERVATIVE_STALL", "GUIDELINE_DETERMINATE_CLEAR", "LOCAL", ["LOCAL"], "proposer", "d5"),
            ],
        }
        # Reflector proposes 2 ADDs + 1 DISABLE, but op_mix_policy caps max_add=1!
        mock_ref_json = json.dumps(
            {
                "reflection_summary": "新增明确可切除推进卡片并停用高回退旧卡片。",
                "operations": [
                    {"action": "ADD", "title": "明确可切除果断推进", "when_to_use": "三期CT可切除且分期完整", "anti_pattern": "过度保守", "decision_rule": "直接推进手术"},
                    {"action": "ADD", "title": "第二张超出配额卡片", "when_to_use": "情形B", "anti_pattern": "模式B", "decision_rule": "规则B"},
                    {"action": "DISABLE", "skill_id": "SK01", "reason": "净负收益"},
                ],
            },
            ensure_ascii=False,
        )
        gw_ref = _MockGateway([mock_ref_json])
        cand_bank, ops, op_counts, _summary = evolve_skill_bank_via_meta_reflector(
            gateway=gw_ref,
            reflector_model="MiniMax-M4",
            current_bank=bank,
            buckets=buckets,
            round_num=2,
            prior_val_feedback={"skill_attribution": {"SK01": {"invoked": 0, "helped": 0, "regressed": 3}}},
            meta_policy=new_policy,
        )
        # System prompt must remain 100% immutable!
        self.assertEqual(gw_ref.calls[0]["messages"][0]["content"], META_REFLECTOR_SYSTEM_PROMPT)
        # User prompt must include MetaPolicy section and rank OVER_CONSERVATIVE_STALL (2*2.4=4.8) ahead of SAFETY_PREMATURE (3*1.3=3.9)
        user_content = gw_ref.calls[0]["messages"][1]["content"]
        self.assertIn("二阶 MetaPolicy 指导策略", user_content)
        self.assertLess(
            user_content.index("OVER_CONSERVATIVE_STALL"),
            user_content.index("SAFETY_PREMATURE"),
        )
        # max_add=1 cap enforced -> only 1 ADD + 1 DISABLE kept!
        self.assertEqual(len(ops), 2)
        self.assertEqual(op_counts.get("added"), 1)
        self.assertEqual(op_counts.get("disabled"), 1)
        self.assertEqual(len(cand_bank.active_skills()), 1)

        # 3. Backward compatibility: meta_policy=None keeps both ADDs
        gw_static = _MockGateway([mock_ref_json])
        cand_static, ops_static, op_counts_static, _ = evolve_skill_bank_via_meta_reflector(
            gateway=gw_static,
            reflector_model="MiniMax-M4",
            current_bank=bank,
            buckets=buckets,
            round_num=2,
            meta_policy=None,
        )
        self.assertNotIn("二阶 MetaPolicy 指导策略", gw_static.calls[0]["messages"][1]["content"])
        self.assertEqual(op_counts_static.get("added"), 2)
        self.assertEqual(len(ops_static), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
