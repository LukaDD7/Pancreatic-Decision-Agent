"""S0 categories describe what can be assessed. The executor assigns no clinical state."""

BELIEF_STATE_POLICY = 'PDAC21-cognitive-operations-2'
BELIEF_STATE_DICTIONARY = 'pdac-v21-belief-state-v0-s0'

BELIEF_TYPES = {
    'ANATOMY': {
        'PRIMARY_TUMOR_EXTENT': '原发病灶范围',
        'ARTERIAL_INVOLVEMENT': '动脉受累',
        'VENOUS_INVOLVEMENT_AND_RECONSTRUCTABILITY': '静脉受累与重建可行性',
        'ANATOMICAL_RESECTABILITY': '解剖学可切除性',
    },
    'BIOLOGY': {
        'DIAGNOSTIC_CERTAINTY': '诊断确定性',
        'DISTANT_DISEASE_STATUS': '远处播散状态',
        'TUMOR_MARKER_INTERPRETABILITY': '肿瘤标志物可解释性',
        'RADIOLOGICAL_RESPONSE': '影像学治疗反应',
        'BIOCHEMICAL_RESPONSE': '生化治疗反应',
        'METABOLIC_RESPONSE': '代谢治疗反应',
        'INTEGRATED_TREATMENT_RESPONSE': '综合治疗反应',
        'BIOLOGICAL_RISK': '生物学风险',
    },
    'PATIENT_CONDITION': {
        'FUNCTIONAL_STATUS': '体能及功能状态',
        'BILIARY_OBSTRUCTION_AND_INFECTION': '胆道梗阻及相关感染',
        'NUTRITIONAL_AND_METABOLIC_STATUS': '营养及代谢状态',
        'ORGAN_FUNCTION': '器官功能',
        'TREATMENT_TOLERANCE': '治疗耐受性',
        'PERIOPERATIVE_RISK': '围手术期风险',
    },
}

FULL_BELIEF_FIELDS = frozenset({'state_value', 'status', 'support_evidence_ids', 'conflict_evidence_ids', 'reason'})
TYPED_CONTEXT_FIELDS = frozenset({'assessment_time', 'treatment_context'})
FULL_UNCERTAINTY_FIELDS = frozenset({'question', 'next_key_step', 'existence', 'status', 'blocking',
                                    'support_evidence_ids', 'potentially_decisive_evidence', 'evidence_availability'})
