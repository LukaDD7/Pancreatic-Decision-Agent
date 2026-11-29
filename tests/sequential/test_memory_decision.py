from __future__ import annotations

import pytest
from pydantic import ValidationError

from pancreatic_agent.contracts.pdac_v21.common import ActorType
from pancreatic_agent.contracts.pdac_v21.environment import ReplayInput
from pancreatic_agent.contracts.pdac_v21.memory_decision import DecisionMode
from pancreatic_agent.contracts.pdac_v21.review import (
    AnswerStatus,
    AnswerValue,
    RepeatedItemInstance,
)
from pancreatic_agent.sequential.contracts import (
    ContractValidationError,
    seal,
    validate_object,
)
from pancreatic_agent.sequential.decision import (
    DecisionValidationError,
    build_decision,
)
from pancreatic_agent.sequential.memory import MemoryUpdateError, update_memory
from pancreatic_agent.sequential.replay import (
    ReplayPermissionError,
    exact_replay_input_hash,
    object_ref,
    prepare_replay,
)
from pancreatic_agent.sequential.transitions import (
    derive_decision_transition,
    derive_model_transition,
    evaluate_decision_update,
)
from tests.sequential.helpers import artifact, make_object, producer
from tests.sequential.synthetic import checkpoint, snapshot, transition
from tests.sequential.test_release import VISIBLE, compile_it

RAW = artifact("RAW-MEMORY")


def release_at(cp=None):
    result = compile_it()
    release = result.release.model_copy(update={"purpose": "MODEL_DEVELOPMENT"})
    if cp is not None:
        release = release.model_copy(update={"checkpoint_ref": object_ref(cp)})
    return seal(release.model_copy(update={"content_sha256": None})), result.packet


def replay_at(release, packet, *, previous_memory=None, previous_plan=None, commitments=(), relation=None):
    previous_memory_ref = object_ref(previous_memory) if previous_memory else None
    previous_plan_ref = object_ref(previous_plan) if previous_plan else None
    commitment_refs = tuple(object_ref(item) for item in commitments)
    digest = exact_replay_input_hash(
        release, packet["packet_sha256"], previous_memory_ref, previous_plan_ref,
        commitment_refs, "CACHE-SYNTHETIC-ISOLATED")
    replay = make_object(
        ReplayInput,
        patient_id="P",
        run_id="RUN-SYNTH",
        release_ref=object_ref(release),
        checkpoint_ref=release.checkpoint_ref,
        task_ref=release.task_ref,
        previous_memory_ref=previous_memory_ref,
        previous_decision_ref=previous_plan_ref,
        condition_commitment_refs=commitment_refs,
        exact_input_sha256=digest,
        cache_namespace="CACHE-SYNTHETIC-ISOLATED",
    )
    return prepare_replay(
        replay, release, packet_sha256=packet["packet_sha256"],
        previous_memory=previous_memory, previous_decision=previous_plan,
        commitments=commitments, transition=relation)


def memory_candidate(*, with_uncertainty=True):
    evidence = [{
        "model_evidence_id": "ME-1",
        "permitted_citation_id": "CIT-E-R-1",
        "exact_quote": VISIBLE,
        "reported_clinical_object": "虚构对象",
        "assertion_state": "POSITIVE",
        "availability_understanding": "AVAILABLE_NOW",
    }]
    beliefs = [{
        "belief_id": "B-" + dimension,
        "dimension": dimension,
        "dictionary_version": "DRAFT-1",
        "state_value": "NOT_ASSESSED",
        "status": "NOT_ASSESSED",
        "support_evidence_ids": ["ME-1"] if dimension == "ANATOMY" else [],
        "conflict_evidence_ids": [],
        "reason": None,
    } for dimension in ("ANATOMY", "BIOLOGY", "PATIENT_CONDITION")]
    uncertainties = [{
        "uncertainty_id": "U-1",
        "question": "虚构问题",
        "next_key_step": "虚构检查",
        "existence": "PRESENT",
        "status": "UNRESOLVED",
        "blocking": "YES",
        "support_evidence_ids": ["ME-1"],
        "potentially_decisive_evidence": "虚构结果",
    }] if with_uncertainty else []
    objects = [("E", "ME-1"), *(("B", "B-" + item) for item in
               ("ANATOMY", "BIOLOGY", "PATIENT_CONDITION"))]
    if with_uncertainty:
        objects.append(("U", "U-1"))
    return {
        "evidence": evidence,
        "beliefs": beliefs,
        "uncertainties": uncertainties,
        "update_log": [{
            "update_id": "ADD-" + object_id,
            "component": component,
            "previous_object_id": None,
            "current_object_id": object_id,
            "update_type": "ADDED",
            "basis_citation_ids": ["CIT-E-R-1"],
            "reason": "虚构模型明确输出",
        } for component, object_id in objects],
    }


def decision_candidate(mode="HOLD_FOR_EVIDENCE"):
    return {
        "mode": mode,
        "plan_state": "ACTIONS_PROPOSED",
        "actions": [{
            "action_instance_id": "A-1",
            "action_code": "IMAGING",
            "dictionary_version": "DRAFT-1",
            "target": "虚构目标",
            "purpose": "虚构目的",
            "evidence_refs": ["ME-1"],
            "uncertainty_refs": ["U-1"],
            "timing": "虚构时限",
            "depends_on_action_ids": [],
            "prerequisites": [],
            "parallel_group": None,
            "semantic_mapping_status": "MAPPED",
        }, {
            "action_instance_id": "A-2",
            "action_code": "REASSESS",
            "dictionary_version": "DRAFT-1",
            "target": "虚构目标",
            "purpose": "虚构后续目的",
            "evidence_refs": [],
            "uncertainty_refs": ["U-1"],
            "timing": "检查后",
            "depends_on_action_ids": ["A-1"],
            "prerequisites": [],
            "parallel_group": None,
            "semantic_mapping_status": "MAPPED",
        }],
        "proposed_next_step": "虚构下一步",
        "unresolved_issue_refs": ["U-1"],
        "supporting_evidence_refs": ["ME-1"],
        "commitments": [condition_body()],
        "alternative_pathway": "虚构替代方向" if mode == "REDIRECT" else None,
        "reassessment_plan": "虚构再评估" if mode == "REDIRECT" else None,
    }


def condition_body():
    return {
        "commitment_id": "C-1",
        "depends_on_evidence_ids": ["ME-1"],
        "depends_on_uncertainty_ids": ["U-1"],
        "constrained_next_step": "虚构下一步",
        "original_expression": "若虚构结果阳性则转向",
        "predicates": [{
            "predicate_id": "PRED-1",
            "operator": "EQUALS",
            "subject": "ME-1",
            "value": "POSITIVE",
            "unit": None,
            "value_type": "CLINICAL_CATEGORY",
        }],
        "predicate_combination": "ALL",
        "on_satisfied": "转向",
        "on_not_satisfied": "保持",
        "on_undetermined": "补充证据",
        "supersedes_commitment_ref": None,
        "revision_reason": None,
    }


def initial_state():
    cp1 = checkpoint("CP-1")
    release1, packet = release_at(cp1)
    replay1 = replay_at(release1, packet)
    memory1 = update_memory(
        replay1, memory_candidate(), raw_output_ref=RAW, memory_policy_version="DRAFT-1",
        system_version="SYS-1", episode_id="EP-1", producer=producer(ActorType.MODEL),
        created_at="2026-11-29T00:00:00Z")
    decision1 = build_decision(
        replay1, memory1, decision_candidate(), raw_output_ref=RAW,
        producer=producer(ActorType.MODEL), created_at="2026-11-29T00:00:00Z")
    return cp1, release1, packet, replay1, memory1, decision1


def test_nested_fhir_item_instance_ids_survive_contract_and_schema_roundtrip():
    value = RepeatedItemInstance(
        item_instance_id="issue-1", parent_link_id="issues",
        answers=(("label", AnswerValue(answer_status=AnswerStatus.ANSWERED, value="虚构")),),
        children=(RepeatedItemInstance(
            item_instance_id="action-1", parent_link_id="actions", answers=(), children=()),),
    )
    restored = validate_object(RepeatedItemInstance, value.model_dump(mode="json"), external=True)
    assert restored.children[0].item_instance_id == "action-1"
    with pytest.raises(ValidationError):
        RepeatedItemInstance(item_instance_id="bad/id", parent_link_id="issues", answers=())


def test_memory_decision_and_transitions_form_a_replayable_synthetic_chain():
    cp1, _, packet, _, memory1, decision1 = initial_state()
    assert decision1.completeness_receipt.status == "PASS"
    assert decision1.plan.mode == "HOLD_FOR_EVIDENCE"
    assert decision1.plan.actions[1].depends_on_action_ids == ("A-1",)
    assert decision1.commitments[0].output_sha256 == decision1.plan.content_sha256
    cp2 = checkpoint("CP-2", boundary="2026-01-03T00:00:00Z")
    release2, _ = release_at(cp2)
    relation = transition(snapshot(cp=cp1), snapshot(snapshot_id="SNAP-2", cp=cp2), cp1, cp2)
    replay2 = replay_at(release2, packet, previous_memory=memory1,
                        previous_plan=decision1.plan, commitments=decision1.commitments,
                        relation=relation)
    candidate = memory_candidate(with_uncertainty=False)
    kept = [{"component": item, "previous_object_id": object_id, "current_object_id": object_id,
             "update_type": "KEPT", "reason": "虚构明确保持"}
            for item, object_id in (("E", "ME-1"), ("B", "B-ANATOMY"),
                                    ("B", "B-BIOLOGY"), ("B", "B-PATIENT_CONDITION"))]
    candidate["update_log"] = [dict(update_id="KEEP-" + str(index), basis_citation_ids=[], **item)
                               for index, item in enumerate(kept)]
    memory2 = update_memory(
        replay2, candidate, raw_output_ref=artifact("RAW-2"), memory_policy_version="DRAFT-1",
        system_version="SYS-1", episode_id="EP-1", producer=producer(ActorType.MODEL),
        created_at="2026-11-29T01:00:00Z")
    assert memory2.uncertainties[0].status == "UNRESOLVED"
    omitted = next(item for item in memory2.update_log if item.current_object_id == "U-1")
    assert omitted.update_type == "NOT_REASSESSED"
    cognitive = derive_model_transition(
        relation, memory1, memory2, producer=producer(), created_at="2026-11-29T01:00:00Z")
    assert cognitive.perceived_evidence_changes == ()
    second_candidate = decision_candidate("ADVANCE")
    second_candidate["commitments"] = []
    decision2 = build_decision(
        replay2, memory2, second_candidate, raw_output_ref=artifact("RAW-DECISION-2"),
        producer=producer(ActorType.MODEL), created_at="2026-11-29T01:00:00Z")
    assert decision2.commitments == decision1.commitments
    decision_transition = derive_decision_transition(
        object_ref(relation), decision1.plan, decision2.plan, rationale_change="虚构模型明确说明",
        producer=producer(), created_at="2026-11-29T01:00:00Z")
    assert decision_transition.previous_mode == "HOLD_FOR_EVIDENCE"
    assert decision_transition.current_mode == "ADVANCE"


def test_development_replay_uses_candidate_transition_without_formal_eligibility():
    cp1, _, packet, _, memory1, decision1 = initial_state()
    cp2 = checkpoint("CP-2", boundary="2026-01-03T00:00:00Z")
    release2, _ = release_at(cp2)
    draft = seal(release2.model_copy(update={"packet_status": "DRAFT", "content_sha256": None}))
    relation = transition(snapshot(cp=cp1), snapshot(snapshot_id="SNAP-2", cp=cp2),
                          cp1, cp2, eligible="REVIEW_REQUIRED")
    bundle = replay_at(draft, packet, previous_memory=memory1,
                       previous_plan=decision1.plan, commitments=decision1.commitments,
                       relation=relation)
    assert bundle.replay.previous_memory_ref == object_ref(memory1)
    formal = seal(release2.model_copy(update={"purpose": "MODEL_FORMAL", "content_sha256": None}))
    with pytest.raises(ReplayPermissionError, match="TRANSITION_NOT_INDEPENDENTLY_ELIGIBLE"):
        replay_at(formal, packet, previous_memory=memory1,
                  previous_plan=decision1.plan, commitments=decision1.commitments,
                  relation=relation)


def test_verbatim_contiguous_excerpt_from_permitted_citation_is_accepted():
    _, _, _, replay, _, _ = initial_state()
    candidate = memory_candidate()
    candidate["evidence"][0]["exact_quote"] = VISIBLE[:2]
    memory = update_memory(
        replay, candidate, raw_output_ref=RAW, memory_policy_version="DRAFT-1",
        system_version="SYS-1", episode_id="EP-1", producer=producer(ActorType.MODEL),
        created_at="2026-11-29T00:00:00Z")
    assert memory.evidence[0].exact_quote == VISIBLE[:2]


@pytest.mark.parametrize("quote", ["越权引文", "可见越权", ""])
def test_unpermitted_empty_or_noncontiguous_quote_is_rejected(quote):
    _, _, _, replay, _, _ = initial_state()
    candidate = memory_candidate()
    candidate["evidence"][0]["exact_quote"] = quote
    with pytest.raises(MemoryUpdateError, match="QUOTE_DIFFERS"):
        update_memory(replay, candidate, raw_output_ref=RAW, memory_policy_version="DRAFT-1",
                      system_version="SYS-1", episode_id="EP-1", producer=producer(ActorType.MODEL),
                      created_at="2026-11-29T00:00:00Z")


def test_two_previous_uncertainties_cannot_merge_into_one_current_object_ambiguously():
    cp1, _, packet, _, memory1, decision1 = initial_state()
    second = memory1.uncertainties[0].model_copy(update={
        "uncertainty_id": "U-2", "question": "另一个虚构问题"})
    previous = seal(memory1.model_copy(update={
        "uncertainties": (memory1.uncertainties[0], second), "content_sha256": None}))
    cp2 = checkpoint("CP-2", boundary="2026-01-03T00:00:00Z")
    release2, _ = release_at(cp2)
    relation = transition(snapshot(cp=cp1), snapshot(snapshot_id="SNAP-2", cp=cp2), cp1, cp2)
    replay2 = replay_at(release2, packet, previous_memory=previous,
                        previous_plan=decision1.plan, commitments=decision1.commitments,
                        relation=relation)
    candidate = memory_candidate()
    candidate["uncertainties"][0].update({
        "uncertainty_id": "U-MERGED", "question": "合并后的虚构问题"})
    candidate["update_log"] = [
        {
            **item,
            "update_id": "KEPT-" + item["current_object_id"],
            "previous_object_id": item["current_object_id"],
            "update_type": "KEPT",
            "basis_citation_ids": [],
        }
        for item in candidate["update_log"] if item["component"] != "U"
    ] + [
        {
            "update_id": "MERGE-" + previous_id,
            "component": "U",
            "previous_object_id": previous_id,
            "current_object_id": "U-MERGED",
            "update_type": "MODIFIED",
            "basis_citation_ids": ["CIT-E-R-1"],
            "reason": "虚构模型提出多义合并",
        }
        for previous_id in ("U-1", "U-2")
    ]
    with pytest.raises(MemoryUpdateError, match="AMBIGUOUS_CURRENT_OBJECT_MATCH"):
        update_memory(replay2, candidate, raw_output_ref=artifact("RAW-MERGE"),
                      memory_policy_version="DRAFT-1", system_version="SYS-1",
                      episode_id="EP-1", producer=producer(ActorType.MODEL),
                      created_at="2026-11-29T01:00:00Z")


def test_condition_rewrite_requires_locked_parent_hash_and_reason():
    cp1, _, packet, _, memory1, decision1 = initial_state()
    cp2 = checkpoint("CP-2", boundary="2026-01-03T00:00:00Z")
    release2, _ = release_at(cp2)
    relation = transition(snapshot(cp=cp1), snapshot(snapshot_id="SNAP-2", cp=cp2), cp1, cp2)
    replay2 = replay_at(release2, packet, previous_memory=memory1,
                        previous_plan=decision1.plan, commitments=decision1.commitments,
                        relation=relation)
    candidate = decision_candidate()
    memory_candidate_2 = memory_candidate()
    memory_candidate_2["update_log"] = [{
        **item,
        "update_id": "KEPT-" + item["current_object_id"],
        "previous_object_id": item["current_object_id"],
        "update_type": "KEPT",
        "basis_citation_ids": [],
    } for item in memory_candidate_2["update_log"]]
    memory2 = update_memory(
        replay2, memory_candidate_2, raw_output_ref=artifact("RAW-MEMORY-2"),
        memory_policy_version="DRAFT-1", system_version="SYS-1", episode_id="EP-1",
        producer=producer(ActorType.MODEL), created_at="2026-11-29T01:00:00Z")
    candidate["commitments"][0]["original_expression"] = "静默改写"
    with pytest.raises(DecisionValidationError, match="EXPLICITLY_SUPERSEDE"):
        build_decision(replay2, memory2, candidate, raw_output_ref=RAW,
                       producer=producer(ActorType.MODEL), created_at="2026-11-29T01:00:00Z")


def test_mode_completeness_is_separate_from_schema_and_action_cycles_fail():
    _, _, _, replay, memory, _ = initial_state()
    candidate = decision_candidate("REDIRECT")
    candidate["alternative_pathway"] = None
    result = build_decision(replay, memory, candidate, raw_output_ref=RAW,
                            producer=producer(ActorType.MODEL), created_at="2026-11-29T00:00:00Z")
    assert result.completeness_receipt.status == "REVIEW_REQUIRED"
    assert result.completeness_receipt.issues[0].code == "REDIRECT_ALTERNATIVE_PATHWAY_MISSING"
    cyclic = decision_candidate("ADVANCE")
    cyclic["actions"][0]["depends_on_action_ids"] = ["A-2"]
    with pytest.raises(Exception, match="cycle|PYDANTIC"):
        build_decision(replay, memory, cyclic, raw_output_ref=RAW,
                       producer=producer(ActorType.MODEL), created_at="2026-11-29T00:00:00Z")


def test_reg016_decision_update_uses_previous_model_mode_and_two_independent_references():
    cp1, _, _, _, _, decision1 = initial_state()
    cp2 = checkpoint("CP-2", boundary="2026-01-03T00:00:00Z")
    relation = transition(snapshot(cp=cp1), snapshot(snapshot_id="SNAP-2", cp=cp2), cp1, cp2)
    changed_plan = seal(decision1.plan.model_copy(update={"mode": DecisionMode.ADVANCE, "content_sha256": None}))
    failed = derive_decision_transition(
        object_ref(relation), decision1.plan, decision1.plan,
        rationale_change="虚构模型沿用旧Mode", producer=producer(),
        created_at="2026-11-29T01:00:00Z")
    succeeded = derive_decision_transition(
        object_ref(relation), decision1.plan, changed_plan,
        rationale_change="虚构模型进入新Mode", producer=producer(),
        created_at="2026-11-29T01:00:00Z")
    references = {
        "previous_reference_acceptable_modes": frozenset({"HOLD_FOR_EVIDENCE"}),
        "current_reference_acceptable_modes": frozenset({"ADVANCE"}),
    }
    assert evaluate_decision_update(failed, **references) == "FAILURE"
    assert evaluate_decision_update(succeeded, **references) == "SUCCESS"
    assert evaluate_decision_update(
        failed, previous_reference_acceptable_modes=frozenset({"ADVANCE"}),
        current_reference_acceptable_modes=frozenset({"ADVANCE"})) == "NOT_APPLICABLE"


def test_reg034_legacy_mode_and_old_single_action_shape_are_not_automatically_migrated():
    _, _, _, replay, memory, _ = initial_state()
    with pytest.raises(ContractValidationError):
        build_decision(replay, memory, decision_candidate("PAUSE"), raw_output_ref=RAW,
                       producer=producer(ActorType.MODEL), created_at="2026-11-29T00:00:00Z")
    with pytest.raises(DecisionValidationError, match="UNKNOWN_FIELD"):
        build_decision(replay, memory, {"mode": "HOLD_FOR_EVIDENCE", "primary_action": {}},
                       raw_output_ref=RAW, producer=producer(ActorType.MODEL),
                       created_at="2026-11-29T00:00:00Z")


def test_aud002_unchanged_commitments_form_an_explicit_inheritance_chain_across_four_cps():
    cp1, _, packet, _, memory, decision = initial_state()
    previous_cp = cp1
    for index in range(2, 5):
        cp = checkpoint(f"CP-{index}", boundary=f"2026-01-0{index + 1}T00:00:00Z")
        release, _ = release_at(cp)
        relation = transition(
            snapshot(snapshot_id=f"SNAP-{index - 1}", cp=previous_cp),
            snapshot(snapshot_id=f"SNAP-{index}", cp=cp), previous_cp, cp)
        replay = replay_at(
            release, packet, previous_memory=memory, previous_plan=decision.plan,
            commitments=decision.commitments, relation=relation)
        candidate = memory_candidate()
        candidate["update_log"] = [{
            **item,
            "previous_object_id": item["current_object_id"],
            "update_type": "KEPT",
            "basis_citation_ids": [],
        } for item in candidate["update_log"]]
        memory = update_memory(
            replay, candidate, raw_output_ref=artifact(f"RAW-{index}"),
            memory_policy_version="DRAFT-1", system_version="SYS-1", episode_id="EP-1",
            producer=producer(ActorType.MODEL), created_at="2026-11-29T01:00:00Z")
        decision_candidate_body = decision_candidate("ADVANCE")
        decision_candidate_body["commitments"] = []
        decision = build_decision(
            replay, memory, decision_candidate_body, raw_output_ref=artifact(f"DEC-{index}"),
            producer=producer(ActorType.MODEL), created_at="2026-11-29T01:00:00Z")
        assert decision.plan.inherited_commitment_refs == tuple(
            object_ref(item) for item in decision.commitments)
        previous_cp = cp
    assert decision.commitments[0].output_sha256 != decision.plan.content_sha256


def test_aud002_revised_forged_and_cross_patient_commitments_are_distinguished():
    cp1, _, packet, _, memory1, decision1 = initial_state()
    cp2 = checkpoint("CP-2", boundary="2026-01-03T00:00:00Z")
    release2, _ = release_at(cp2)
    relation12 = transition(snapshot(cp=cp1), snapshot(snapshot_id="SNAP-2", cp=cp2), cp1, cp2)
    replay2 = replay_at(
        release2, packet, previous_memory=memory1, previous_plan=decision1.plan,
        commitments=decision1.commitments, relation=relation12)
    candidate = memory_candidate()
    candidate["update_log"] = [{
        **item, "previous_object_id": item["current_object_id"],
        "update_type": "KEPT", "basis_citation_ids": [],
    } for item in candidate["update_log"]]
    memory2 = update_memory(
        replay2, candidate, raw_output_ref=artifact("RAW-2"), memory_policy_version="DRAFT-1",
        system_version="SYS-1", episode_id="EP-1", producer=producer(ActorType.MODEL),
        created_at="2026-11-29T01:00:00Z")
    revised_body = condition_body()
    revised_body.update(
        original_expression="明确修订的合成条件",
        supersedes_commitment_ref=object_ref(decision1.commitments[0]).model_dump(mode="json"),
        revision_reason="独立合成修订理由")
    decision_body = decision_candidate("ADVANCE")
    decision_body["commitments"] = [revised_body]
    revised = build_decision(
        replay2, memory2, decision_body, raw_output_ref=artifact("DEC-2"),
        producer=producer(ActorType.MODEL), created_at="2026-11-29T01:00:00Z")
    cp3 = checkpoint("CP-3", boundary="2026-01-04T00:00:00Z")
    release3, _ = release_at(cp3)
    relation23 = transition(snapshot(snapshot_id="SNAP-2", cp=cp2),
                            snapshot(snapshot_id="SNAP-3", cp=cp3), cp2, cp3)
    replay_at(release3, packet, previous_memory=memory2, previous_plan=revised.plan,
              commitments=revised.commitments, relation=relation23)

    unchanged_body = decision_candidate("ADVANCE")
    unchanged_body["commitments"] = []
    unchanged = build_decision(
        replay2, memory2, unchanged_body, raw_output_ref=artifact("DEC-2-UNCHANGED"),
        producer=producer(ActorType.MODEL), created_at="2026-11-29T01:00:00Z")
    forged = seal(decision1.commitments[0].model_copy(update={
        "original_expression": "伪造继承内容", "content_sha256": None}))
    with pytest.raises(ReplayPermissionError, match="INHERITANCE_CHAIN"):
        replay_at(release3, packet, previous_memory=memory2, previous_plan=unchanged.plan,
                  commitments=(forged,), relation=relation23)
    cross_patient = seal(decision1.commitments[0].model_copy(update={
        "patient_id": "OTHER", "content_sha256": None}))
    with pytest.raises(ReplayPermissionError, match="CROSS_PATIENT"):
        replay_at(release3, packet, previous_memory=memory2, previous_plan=unchanged.plan,
                  commitments=(cross_patient,), relation=relation23)
