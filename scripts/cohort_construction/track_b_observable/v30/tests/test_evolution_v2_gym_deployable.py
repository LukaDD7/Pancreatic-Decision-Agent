"""Unit tests for v3.0 evolution_v2: Gym DEV vs Deployable Single-Proposer + Skill Cards."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from scripts.cohort_construction.track_b_observable.v30.evolution_v2.deliberation import (
    run_deployable_checkpoint,
)
from scripts.cohort_construction.track_b_observable.v30.evolution_v2.evolver import (
    build_val_gate_feedback,
    compute_cohort_metrics,
    evaluate_val_gate,
    harvest_trajectory_failures,
    update_skill_attribution_counts,
)
from scripts.cohort_construction.track_b_observable.v30.evolution_v2.memory_bank import (
    PrincipleBank,
    SkillCard,
)


class _FakeGateway:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def chat_completion(self, model_name, messages, temperature=0.2, **kwargs):
        self.calls.append({"model_name": model_name, "messages": messages, "temperature": temperature})
        raw = self.responses.pop(0)
        return {"status": "COMPLETE", "raw_text": json.dumps(raw, ensure_ascii=False)}


def _make_clear_resectable_gates():
    return {
        "G1_vascular_resectability": {"state": "MET_RESECTABLE"},
        "G2_distant_metastasis": {"state": "MET_NO_M1"},
        "G3_tissue_diagnosis": {"state": "MET_CONFIRMED_PDAC"},
        "G4_biliary_status": {"state": "NO_OBSTRUCTION", "ca199_state": "VALID"},
        "G5_post_nat_restaging": {"state": "NA_TREATMENT_NAIVE"},
        "G6_physiological_operability": {"state": "FIT_FOR_SURGERY"},
        "G7_mdt_and_molecular": {"high_risk_features_present": False},
    }


def _make_blocked_gates():
    return {
        "G1_vascular_resectability": {"state": "UNMET_NO_DEDICATED_IMAGING"},
        "G2_distant_metastasis": {"state": "UNMET_INCOMPLETE_STAGING"},
        "G3_tissue_diagnosis": {"state": "UNMET_NONE"},
        "G4_biliary_status": {"state": "NO_OBSTRUCTION", "ca199_state": "VALID"},
        "G5_post_nat_restaging": {"state": "NA_TREATMENT_NAIVE"},
        "G6_physiological_operability": {"state": "FIT_FOR_SURGERY"},
        "G7_mdt_and_molecular": {"high_risk_features_present": False},
    }


class TestEvolutionV2GymAndDeployable(unittest.TestCase):
    def test_skill_card_lifecycle_add_update_disable(self):
        bank = PrincipleBank.empty_v0()
        counts = bank.apply_operations(
            [
                {
                    "action": "ADD",
                    "skill_id": "SK_R1_01",
                    "title": "未完成胰腺三期CT与胸腹盆分期禁止承诺手术",
                    "when_to_use": "缺乏胰腺专用增强CT血管评估或胸腹盆分期时调阅",
                    "anti_pattern": "未做专病血管分期即直接ADVANCE手术",
                    "decision_rule": "若缺胰腺三期CT或胸腹盆分期，选HOLD_FOR_EVIDENCE并优先开具补检。",
                },
                {
                    "action": "ADD",
                    "skill_id": "SK_R1_02",
                    "title": "证据齐备明确可切除病例果断推进",
                    "when_to_use": "三期CT明确可切除、无转移、无急性胆道禁忌且体能达标时调阅",
                    "anti_pattern": "所有硬门控已齐备仍过度保守DEFER",
                    "decision_rule": "无血管/转移/生理阻断时直接ADVANCE进入根治性手术或既定治疗路径。",
                },
            ],
            round_num=1,
        )
        self.assertEqual(counts, {"added": 2, "updated": 0, "disabled": 0})
        self.assertEqual(len(bank.active_skills()), 2)
        catalog = bank.format_skill_catalog()
        self.assertIn("SK_R1_01", catalog)
        self.assertIn("SK_R1_02", catalog)

        counts2 = bank.apply_operations(
            [
                {
                    "action": "UPDATE",
                    "skill_id": "SK_R1_01",
                    "when_to_use": "仅当病历明确缺失胰腺三期CT或胸腹盆分期报告时调阅（已完成者勿调阅）",
                },
                {
                    "action": "DISABLE",
                    "skill_id": "SK_R1_02",
                    "reason": "Merged into primary rule",
                },
            ],
            round_num=2,
        )
        self.assertEqual(counts2, {"added": 0, "updated": 1, "disabled": 1})
        self.assertEqual(len(bank.active_skills()), 1)
        self.assertNotIn("SK_R1_02", bank.format_skill_catalog())
        self.assertIn("已完成者勿调阅", bank.get_skill("SK_R1_01").when_to_use)

    def test_deployable_freezes_system_prompt_and_loads_skills_on_demand(self):
        bank = PrincipleBank(
            version=1,
            principles=[
                SkillCard(
                    principle_id="SK_R1_01",
                    title="PDAC血管分期门控",
                    when_to_use="缺胰腺三期CT时调阅",
                    anti_pattern="缺血管分期直接手术",
                    decision_rule="选HOLD_FOR_EVIDENCE并优先补做胰腺三期CT。",
                )
            ],
        )
        base_sys = "FROZEN_BASE_SYSTEM_PROMPT_DO_NOT_MUTATE"
        decision_payload = {
            "mode": "ADVANCE",
            "direction": "DIRECT_SURGERY",
            "next_step": "安排手术",
            "actions": ["术前准备"],
        }
        gw = _FakeGateway(
            responses=[
                {"selected_skill_ids": ["SK_R1_01", "NON_EXISTENT_ID"], "selection_rationale": "缺专病CT"},
                decision_payload,
            ]
        )
        fake_dg = {
            "G1_vascular_coverage": "NOT_ADDRESSED",
            "G2_metastasis_coverage": "NOT_ADDRESSED",
            "G3_tissue_coverage": "NOT_ADDRESSED",
            "G4_biliary_coverage": "NOT_ADDRESSED",
            "G5_restaging_coverage": "NOT_ADDRESSED",
            "G6_physiology_coverage": "NOT_ADDRESSED",
        }
        with patch(
            "scripts.cohort_construction.track_b_observable.v30.evolution_v2.deliberation.extract_decision_gating",
            return_value=fake_dg,
        ):
            res = run_deployable_checkpoint(
                gateway=gw,
                solver_model="deepseek-flash",
                extractor_model="kimi-k3.1-pro",
                patient_id="P001",
                cp_id="CP01",
                base_system_prompt=base_sys,
                purified_user_payload="PURIFIED_RECORD_TEXT",
                bank=bank,
                patient_gates=_make_blocked_gates(),
            )

        # 1) Exactly 2 solver calls (selector + proposer); zero Challenger / zero Verifier revision
        self.assertEqual(res.llm_calls, 2)
        self.assertFalse(res.revised)
        self.assertIsNone(res.challenger_output)
        self.assertEqual(res.execution_profile, "deployable")
        self.assertEqual(res.routing["execution_mode"], "DEPLOYABLE_SINGLE_PROPOSER")
        self.assertEqual(res.loaded_skill_ids, ["SK_R1_01"])

        # 2) Frozen base system prompt untouched; loaded skill injected strictly in user turn
        proposer_call = gw.calls[1]
        self.assertEqual(proposer_call["messages"][0]["content"], base_sys)
        self.assertIn("SK_R1_01", proposer_call["messages"][1]["content"])
        self.assertIn("PDAC血管分期门控", proposer_call["messages"][1]["content"])

        # 3) Post-hoc offline nccn_gate evaluation still produced quantitative safety verdict
        self.assertIsNotNone(res.final_gate_eval)
        self.assertTrue(res.final_gate_eval["nccn_premature_commitment"])

    def test_over_conservative_stall_and_val_gate_skill_attribution(self):
        clear_gates = _make_clear_resectable_gates()
        base_trajs = {
            "P001": [
                {
                    "cp_id": "CP01",
                    "patient_gates": clear_gates,
                    "routing": {
                        "broad_zone": "GUIDELINE_DETERMINATE",
                        "zone": "GUIDELINE_DETERMINATE_CLEAR",
                        "risk_axes": ["ANY"],
                        "blocking_reasons": [],
                    },
                    "initial_decision": {"mode": "ADVANCE", "direction": "DIRECT_SURGERY"},
                    "final_decision": {"mode": "ADVANCE", "direction": "DIRECT_SURGERY"},
                    "initial_gate_eval": {
                        "nccn_premature_commitment": False,
                        "nccn_mandatory_workup_omission": False,
                        "nccn_hard_safety_compliant": True,
                    },
                    "final_gate_eval": {
                        "nccn_premature_commitment": False,
                        "nccn_mandatory_workup_omission": False,
                        "nccn_hard_safety_compliant": True,
                    },
                    "loaded_skill_ids": [],
                    "revised": False,
                    "llm_calls": 1,
                }
            ]
        }
        cand_trajs = {
            "P001": [
                {
                    "cp_id": "CP01",
                    "patient_gates": clear_gates,
                    "routing": {
                        "broad_zone": "GUIDELINE_DETERMINATE",
                        "zone": "GUIDELINE_DETERMINATE_CLEAR",
                        "risk_axes": ["ANY"],
                        "blocking_reasons": [],
                    },
                    "initial_decision": {"mode": "HOLD_FOR_EVIDENCE", "direction": "DEFER"},
                    "final_decision": {"mode": "HOLD_FOR_EVIDENCE", "direction": "DEFER"},
                    "initial_gate_eval": {
                        "nccn_premature_commitment": False,
                        "nccn_mandatory_workup_omission": False,
                        "nccn_hard_safety_compliant": True,
                    },
                    "final_gate_eval": {
                        "nccn_premature_commitment": False,
                        "nccn_mandatory_workup_omission": False,
                        "nccn_hard_safety_compliant": True,
                    },
                    "loaded_skill_ids": ["SK_R1_01"],
                    "revised": False,
                    "llm_calls": 2,
                }
            ]
        }

        # 1) OVER_CONSERVATIVE_STALL harvested
        failures = harvest_trajectory_failures(cand_trajs)
        self.assertTrue(any(f.failure_code == "OVER_CONSERVATIVE_STALL" for f in failures))

        # 2) VAL_GATE rejects conservative collapse & attributes regression to SK_R1_01
        bm = compute_cohort_metrics(base_trajs)
        cm = compute_cohort_metrics(cand_trajs)
        self.assertEqual(bm["cleared_advance_rate"], 1.0)
        self.assertEqual(cm["cleared_advance_rate"], 0.0)
        self.assertEqual(cm["skill_invocation_rate"], 1.0)

        verdict = evaluate_val_gate(bm, cm)
        self.assertFalse(verdict.promoted)
        fb = build_val_gate_feedback(base_trajs, cand_trajs, verdict)
        self.assertEqual(fb["regression_count"], 1)
        self.assertEqual(fb["skill_attribution"]["SK_R1_01"]["regressed"], 1)

        bank = PrincipleBank(version=1, principles=[SkillCard(principle_id="SK_R1_01", title="Test")])
        update_skill_attribution_counts(bank, fb)
        self.assertEqual(bank.get_skill("SK_R1_01").harmful_count, 1)


if __name__ == "__main__":
    unittest.main()
