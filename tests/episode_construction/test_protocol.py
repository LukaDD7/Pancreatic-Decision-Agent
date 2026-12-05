"""Synthetic program-contract tests; the scripted semantics are not clinical truth."""

from __future__ import annotations

import hashlib
import json
import socket
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from pancreatic_agent.episode_construction.binding import (
    BindingError,
    SourceBinding,
    assert_model_surface,
)
from pancreatic_agent.episode_construction.history import (
    delivered_citation,
    delivered_source,
    preproject_history,
    write_result,
)
from pancreatic_agent.episode_construction.pipeline import (
    read_stage,
    run_construction,
)
from pancreatic_agent.episode_construction.registry import (
    DEFAULT_SKILLS,
    RuleRegistry,
    StageSkills,
)
from pancreatic_agent.episode_construction.runtime import (
    ConstructionInput,
    RecordedResponse,
    SourceRecord,
    VerifiedTime,
    digest,
)
from pancreatic_agent.episode_construction.semantic import Citation, CPAdjudication

ALIAS = "SYNTHETIC-PDAC"


@pytest.fixture(autouse=True)
def no_external_requests(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("External calls are forbidden in offline acceptance")

    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    if openai := sys.modules.get("openai"):
        monkeypatch.setattr(openai, "OpenAI", forbidden)
        monkeypatch.setattr(openai, "AsyncOpenAI", forbidden)


@pytest.fixture
def registry():
    return RuleRegistry(verify_source=False)


def timepoint(hour=10, *, role="DECISION_BOUNDARY", source="S0", day=1):
    return VerifiedTime(
        status="VERIFIED",
        value=f"2020-01-{day:02d}T{hour:02d}:00:00+08:00",
        precision="SECOND",
        role=role,
        verification_origin="SYNTHETIC_CONTROL",
        basis="Controlled synthetic schedule, not derived from report/create clocks",
        supporting_source_ids=[source],
    )


def source(text, sid="S0", *, hour=8, day=1, unknown=False):
    return SourceRecord(
        patient_id=ALIAS,
        source_id=sid,
        source_version="v1",
        text=text,
        authorized=True,
        authorization_basis="SYNTHETIC_FIXTURE",
        availability=VerifiedTime(role="CLINICAL_AVAILABLE")
        if unknown
        else timepoint(hour, role="CLINICAL_AVAILABLE", source=sid, day=day),
    )


def statement(
    sources,
    quote,
    *,
    sid="S0",
    kind="REASSESSMENT",
    phase="NAT_REASSESSMENT",
    signals=None,
    scope="YES",
    question="How to manage the current treatment?",
    assertion="UNKNOWN",
):
    binding = SourceBinding(ALIAS, sources)
    cite = {"source_handle": binding.handle(sid), "quote": quote}
    return {
        "citations": [cite],
        "event_kind": kind,
        "scope": scope,
        "reason": "Scripted semantic fixture",
        "clinical_phase": phase,
        "decision_domain": "UNKNOWN",
        "decision_question": question,
        "trigger": {
            "trigger_type": "PATIENT_STATE",
            "description": quote,
            "signals": signals or [],
            "citations": [cite],
        },
        "evidence_assertion": assertion,
    }


def response(stage, rows, **kw):
    return RecordedResponse(
        stage=stage,
        response_text=json.dumps(rows, ensure_ascii=False),
        origin="SYNTHETIC",
        **kw,
    )


def inputs(sources, rows, **kw):
    # Explicit synthetic semantic outputs replace the frozen keyword projector.
    # These fixture choices are never imported by the production registry.
    from pancreatic_agent.episode_construction.pipeline import bind_discovery
    from pancreatic_agent.episode_construction.semantic import DiscoveryStatement
    binding=SourceBinding(ALIAS,sources)
    events=bind_discovery([DiscoveryStatement.model_validate(r) for r in rows],binding,[])
    projections=[]
    for e in events:
        r=e.semantic
        kinds=["MANAGEMENT_REASSESSMENT"]
        if r.event_kind=="DIAGNOSTIC_EVIDENCE":kinds=["AFTER_EVIDENCE_ARRIVAL"]
        if r.clinical_phase=="INITIAL_STAGING":kinds=["BEFORE_ACQUISITION"]
        for kind in kinds:
            projections.append({"event_handle":e.candidate_handle,"opportunity_type":kind,
                "clinical_phase":r.clinical_phase,"decision_domain":"RESTAGING" if r.clinical_phase in {"POST_NAT","NAT_REASSESSMENT"} else "DIAGNOSTIC_STAGING",
                "cp_origin":"RESEARCH_OPPORTUNITY","decision_question":r.decision_question,
                "preacquisition_basis_status":"SUPPORTED" if r.event_kind=="CONDITIONAL_PLAN" else "UNRESOLVED",
                "citations":[c.model_dump(mode="json") for c in r.citations]})
    extra=kw.pop("responses",[])
    if any(r.stage=="domain-projection" for r in extra) or kw.get("clinical_context"):projections=[]
    return ConstructionInput(patient_alias=ALIAS,data_origin="SYNTHETIC",sources=sources,
        responses=[response("discovery",rows),response("domain-projection",projections),*extra],**kw)


def choose(result, quote, *, kind=None, domain=None):
    event = next(
        e
        for e in result["discovery"]
        if e["semantic"]["citations"][0]["quote"] == quote
    )
    return next(
        c
        for c in result["opportunities"]
        if event["candidate_handle"] in c["event_handles"]
        and (kind is None or c["opportunity_type"] == kind)
        and (domain is None or c["decision_domain"] == domain)
    )


def keep(candidate, *, track="current-treatment", domain=None, comparator=None):
    return {
        "candidate_handle": candidate["candidate_handle"],
        "semantic_disposition": "KEEP_CP",
        "cp_origin": "RESEARCH_OPPORTUNITY",
        "clinical_phase": candidate["clinical_phase"],
        "decision_domain": domain or candidate["decision_domain"],
        "problem_track": track,
        "decision_question": candidate["decision_question"]
        or "Is the current plan appropriate?",
        "trigger": candidate["trigger"],
        "opportunity_test": {
            "opportunity_existence": "EXISTS",
            "trigger_status": "SUPPORTED",
            "decision_variable": "Continuation/timing",
            "action_space_status": "MULTIPLE_IDENTIFIED",
            "reasonable_actions": ["Continue under conditions", "Pause and reassess"],
            "distinctness": "NEW",
            "explanation": "Independent source-backed reassessment in fixture",
        },
        "evidence_change_status": "UNCHANGED",
        "management_change_status": "UNKNOWN",
        "citations": candidate["trigger"]["citations"],
        "reason": "Scripted four-part test passed",
        "comparator_candidate_handle": comparator,
    }


@pytest.mark.parametrize('status,actions',[
    ('SINGLE_IDENTIFIED',['Continue']),('NOT_YET_ENUMERATED',[]),
    ('CONDITIONAL',['Resume if recovered']),('UNKNOWN',[])])
def test_revision_single_or_unenumerated_actions_keep_cp(registry,status,actions):
    """EP11-SEM-001: number of actions does not determine existence."""
    sources=[source('Treatment requires review.')]
    rows=[statement(sources,sources[0].text)]
    base=run_construction(inputs(sources,rows),registry=registry)
    cp=base['opportunities'][0];proposal=keep(cp)
    proposal['opportunity_test'].update(action_space_status=status,reasonable_actions=actions)
    result=run_construction(inputs(sources,rows,responses=[response('cp-adjudication',[proposal])]),registry=registry)
    assert result['opportunities'][0]['semantic_disposition']=='KEEP_CP'
    assert result['opportunities'][0]['adjudication']['opportunity_test']['reasonable_actions']==actions


@pytest.mark.parametrize('revision', [None, 'UNKNOWN', 'CHANGED'])
def test_revision_cp_omission_preserves_prior_semantics_and_explicit_changes(registry, revision):
    """EP11-SEM-015: omission is inheritance, never a model claim of unknown."""
    sources=[source('Reassess current treatment.')]
    rows=[statement(sources,sources[0].text,phase='NAT_REASSESSMENT',question='Resume treatment?')]
    before=run_construction(inputs(sources,rows),registry=registry)['opportunities'][0]
    proposal={'candidate_handle':before['candidate_handle'],'semantic_disposition':'KEEP_CP',
        'opportunity_test':{'opportunity_existence':'EXISTS','trigger_status':'SUPPORTED'},
        'reason':'Independent synthetic reassessment.'}
    inherited=('cp_origin','clinical_phase','decision_domain','decision_question','trigger')
    if revision=='UNKNOWN':
        proposal.update(cp_origin='UNRESOLVED',clinical_phase='UNKNOWN',decision_domain='UNKNOWN',
            decision_question=None,trigger={'trigger_type':'UNKNOWN'})
    elif revision=='CHANGED':
        proposal.update(clinical_phase='REVISED_PHASE',decision_domain='REVISED_DOMAIN',
            decision_question='Revise timing?')
    result=run_construction(inputs(sources,rows,responses=[response('cp-adjudication',[proposal])]),registry=registry)
    after=result['opportunities'][0]
    assert after['semantic_disposition']=='KEEP_CP' and after['mechanical_receipt']['status']=='PASS'
    if revision is None:
        assert all(after[k]==before[k] for k in inherited)
        assert all(k not in after['adjudication'] for k in inherited)
    elif revision=='UNKNOWN':
        assert [after[k] for k in inherited[:4]]==['UNRESOLVED','UNKNOWN','UNKNOWN',None]
        assert after['trigger']['trigger_type']=='UNKNOWN'
        assert after['adjudication']['decision_question'] is None
    else:
        assert after['clinical_phase']=='REVISED_PHASE' and after['decision_domain']=='REVISED_DOMAIN'
        assert after['decision_question']=='Revise timing?'
        assert after['trigger']==before['trigger'] and after['cp_origin']==before['cp_origin']


def test_revision_discovery_optional_hints_preserve_original_event(registry):
    """EP11-SEM-002: no final phase/domain/question required in Discovery."""
    sources=[source('Patient condition changed.')]
    minimal={'citations':[{'source_handle':SourceBinding(ALIAS,sources).handle('S0'),
        'quote':sources[0].text}],'event_kind':'CLINICAL_STATUS_CHANGE','scope':'UNCERTAIN','reason':'Needs further review'}
    result=run_construction(ConstructionInput(patient_alias=ALIAS,data_origin='SYNTHETIC',sources=sources,
        responses=[response('discovery',[minimal])]),registry=registry)
    assert len(result['discovery'])==len(result['opportunities'])==1
    assert result['discovery'][0]['semantic']['clinical_phase']=='UNKNOWN'
    assert result['opportunities'][0]['semantic_disposition']=='UNRESOLVED'


def test_revision_unresolved_and_out_of_scope_membership_remain_proposed(registry):
    """EP11-SEM-007: only the positive KEEP control is a retained member."""
    quotes=['Goal active.','Unresolved review.','Outside scope.','Kept review.']
    sources=[source(' '.join(quotes))];rows=[statement(sources,q) for q in quotes]
    base=run_construction(inputs(sources,rows),registry=registry)
    cps=[choose(base,q) for q in quotes[1:]]
    judgments=[keep(c) for c in cps]
    judgments[0]['semantic_disposition']='UNRESOLVED'
    judgments[1]['semantic_disposition']='OUT_OF_SCOPE'
    event=next(e for e in base['discovery'] if e['semantic']['citations'][0]['quote']==quotes[0])
    proposal=lifecycle(event['candidate_handle'],'START',rows[0]['citations'][0],members=[c['candidate_handle'] for c in cps])
    result=run_construction(inputs(sources,rows,responses=[response('cp-adjudication',judgments),
        response('episode-lifecycle',[proposal])]),registry=registry)
    episode=result['episodes'][0]
    assert episode['member_candidate_handles']==[cps[2]['candidate_handle']]
    assert [a['association_status'] for a in episode['proposed_associations']]==[
        'PROPOSED_ONLY','PROPOSED_ONLY','RETAINED_AGENT_PROVISIONAL']


def test_revision_cross_episode_relation_is_auxiliary_not_transition(registry):
    """EP11-SEM-010: same question/track label cannot bridge attempts."""
    quotes=['First goal active.','Goal ended.','New goal active.']
    sources=[source(' '.join(quotes))];rows=[statement(sources,q) for q in quotes]
    base=run_construction(inputs(sources,rows),registry=registry)
    left,right=choose(base,quotes[0]),choose(base,quotes[2])
    events=[next(e['candidate_handle'] for e in base['discovery'] if e['semantic']['citations'][0]['quote']==q) for q in quotes]
    proposals=[lifecycle(events[0],'START',rows[0]['citations'][0],members=[left['candidate_handle']]),
        lifecycle(events[1],'CLOSE',rows[1]['citations'][0],prev=events[0]),
        lifecycle(events[2],'REOPEN',rows[2]['citations'][0],prev=events[1],members=[right['candidate_handle']])]
    for p,c in [(proposals[0],left),(proposals[2],right)]:
        p['problem_tracks']=[dict(track_handle='same-label',description='Same question',status='SUPPORTED',
            candidate_handles=[c['candidate_handle']],citations=p['citations'])]
    rel=relation(left,right,rows[2]['citations'][0]);rel['track_basis']='SAME_TRACK'
    result=run_construction(inputs(sources,rows,responses=[response('cp-adjudication',[keep(left),keep(right)]),
        response('episode-lifecycle',proposals),response('transition',[rel])]),registry=registry)
    assert len(result['episodes'])==2 and len(result['relations'])==1
    assert 'DIFFERENT_OR_UNKNOWN_EPISODE' in result['relations'][0]['blockers']
    assert result['relations'][0]['research_definition_status']=='NOT_ESTABLISHED'


def test_revision_temporal_and_material_proposals_reach_consumer_without_release(registry):
    """EP11-LIVE-013: proposals have a bound consumer, not release authority."""
    sources=[source('Review with uncertain availability.',unknown=True)]
    rows=[statement(sources,sources[0].text)]
    base=run_construction(inputs(sources,rows),registry=registry)
    cp=base['opportunities'][0];cite=rows[0]['citations'][0]
    temporal=dict(candidate_handle=cp['candidate_handle'],time_status='EVIDENCE_IDENTIFIED',
        citations=[cite],reason='Agent proposes a time clue; no independent clock verification.')
    material=dict(candidate_handle=cp['candidate_handle'],proposed_source_handles=[cite['source_handle']],
        masking_questions=['Check later evidence before release.'],reason='Source proposal only.')
    result=run_construction(inputs(sources,rows,responses=[response('cp-adjudication',[keep(cp)]),
        response('temporal-eligibility',[temporal,{**temporal,'candidate_handle':'missing'}]),
        response('research-material-projection',[material,{**material,'candidate_handle':'missing'}])]),registry=registry)
    m=result['materials'][0]
    from pancreatic_agent.episode_construction.semantic import TemporalAssessment,MaterialProposal
    assert m['agent_temporal_proposals']==[TemporalAssessment.model_validate(temporal).model_dump(mode='json')]
    assert m['agent_source_selection_proposals']==[MaterialProposal.model_validate(material).model_dump(mode='json')]
    assert m['proposal_consumer']=='RESEARCHER_MATERIAL_REVIEW_QUEUE_NOT_DOCTOR_RELEASE'
    assert m['temporal_status']=='REVIEW_REQUIRED' and not m['doctor_release']
    assert m['researcher_temporal_preview']==[]
    assert len([i for i in result['issues'] if i.get('code','').startswith('DEEP-H01')])==2


def lifecycle(handle, operation, citation, *, prev=None, members=(), basis=None):
    return {
        "candidate_handle": handle,
        "semantic_disposition": operation,
        "previous_boundary_handle": prev,
        "candidate_relationships": list(members),
        "boundary_basis": basis
        or {
            "START": "GOAL_ACTIVATED",
            "CONTINUE": "GOAL_CONTINUES",
            "CLOSE": "GOAL_TERMINATED",
            "CENSOR": "OBSERVATION_END",
            "REOPEN": "GOAL_ACTIVATED",
        }[operation],
        "citations": [citation],
        "reason": "Explicit source-backed synthetic lifecycle proposal",
    }


def relation(
    left,
    right,
    citation,
    *,
    kind="REASSESSMENT_OF",
    status="SUPPORTED",
    dependency="NONE",
):
    return {
        "from_handle": left["candidate_handle"],
        "to_handle": right["candidate_handle"],
        "relation_type": kind,
        "semantic_status": status,
        "ordering_status": "SUPPORTED",
        "dependency_status": dependency,
        "citations": [citation],
        "ordering_citations": [citation],
        "reason": "Scripted relationship evidence",
    }


def test_deep_t01_repeated_plan_sources_are_not_string_merged(registry):
    sources = [source("Plan. Plan.")]
    row = statement(sources, "Plan.")
    first = {
        **row,
        "citations": [{**row["citations"][0], "occurrence": 1}],
        "trigger": {
            **row["trigger"],
            "citations": [{**row["citations"][0], "occurrence": 1}],
        },
    }
    second = {
        **row,
        "citations": [{**row["citations"][0], "occurrence": 2}],
        "trigger": {
            **row["trigger"],
            "citations": [{**row["citations"][0], "occurrence": 2}],
        },
    }
    result = run_construction(
        inputs(sources, [first, second, first]), registry=registry
    )
    assert len(result["discovery"]) == 2
    assert {e["anchors"][0]["start"] for e in result["discovery"]} == {0, 6}
    assert len(json.loads(result["raw_response_journal"][0]["response_text"])) == 3
    left, right = result["opportunities"]
    duplicate = keep(right)
    duplicate.update(
        semantic_disposition="DUPLICATE_OF",
        related_candidate_handle=left["candidate_handle"],
    )
    duplicate["opportunity_test"]["distinctness"] = "DUPLICATE"
    revised = run_construction(
        inputs(
            sources,
            [first, second],
            responses=[response("cp-adjudication", [keep(left), duplicate])],
        ),
        registry=registry,
    )
    assert revised["identity_aliases"] == {
        right["candidate_handle"]: left["candidate_handle"]
    }
    assert len(revised["opportunities"]) == 2


def test_deep_t02_composite_and_component_remain_distinct(registry):
    sources = [source("Stage then optimize. Optimize.")]
    rows = [statement(sources, "Stage then optimize."), statement(sources, "Optimize.")]
    base = run_construction(inputs(sources, rows), registry=registry)
    a, b = base["opportunities"]
    result = run_construction(
        inputs(
            sources,
            rows,
            responses=[
                response(
                    "transition",
                    [relation(a, b, rows[0]["citations"][0], kind="CONTAINS")],
                )
            ],
        ),
        registry=registry,
    )
    assert len(result["opportunities"]) == 2
    assert result["relations"][0]["research_definition_status"] == "NOT_ESTABLISHED"
    bad = keep(b)
    bad["semantic_disposition"] = "DUPLICATE_OF"
    bad["related_candidate_handle"] = a["candidate_handle"]
    bad["opportunity_test"]["distinctness"] = "CONTAINS"
    # Distinctness is an independent semantic judgment, not a schema gate.
    assert CPAdjudication.model_validate(bad).opportunity_test.distinctness == "CONTAINS"
    kept=[keep(a),keep(b)]
    kept[1]["opportunity_test"]["distinctness"]="CONTAINS"
    both=run_construction(inputs(sources,rows,responses=[response("cp-adjudication",kept)]),registry=registry)
    assert sum(c["semantic_disposition"]=="KEEP_CP" for c in both["opportunities"])==2


def test_deep_t03_one_episode_multiple_domains(registry):
    sources = [source("Curative goal active. Anatomy review. Fitness review.")]
    rows = [
        statement(sources, q)
        for q in ["Curative goal active.", "Anatomy review.", "Fitness review."]
    ]
    base = run_construction(inputs(sources, rows), registry=registry)
    a, b = choose(base, "Anatomy review."), choose(base, "Fitness review.")
    event = next(
        e
        for e in base["discovery"]
        if e["semantic"]["citations"][0]["quote"] == "Curative goal active."
    )
    start = lifecycle(
        event["candidate_handle"],
        "START",
        rows[0]["citations"][0],
        members=[a["candidate_handle"], b["candidate_handle"]],
    )
    start["problem_tracks"]=[{"track_handle":name,"description":name,"candidate_handles":[c["candidate_handle"]],
        "status":"SUPPORTED","citations":c["trigger"]["citations"]} for name,c in [("vessels",a),("fitness",b)]]
    result = run_construction(
        inputs(
            sources,
            rows,
            responses=[
                response(
                    "cp-adjudication",
                    [
                        keep(a, track="vessels", domain="ANATOMIC"),
                        keep(b, track="fitness", domain="PATIENT_CONDITION"),
                    ],
                ),
                response("episode-lifecycle", [start]),
            ],
        ),
        registry=registry,
    )
    assert len(result["episodes"]) == 1
    assert len(result["problem_tracks"]) == 2
    assert result["relations"] == []


def test_deep_t04_toxicity_without_imaging_can_keep_cp(registry):
    sources = [source("New toxicity while on NAT.")]
    row = statement(
        sources,
        sources[0].text,
        kind="TREATMENT_RESPONSE_TOXICITY",
        signals=["TOXICITY"],
    )
    base = run_construction(inputs(sources, [row]), registry=registry)
    cp = base["opportunities"][0]
    result = run_construction(
        inputs(sources, [row], responses=[response("cp-adjudication", [keep(cp)])]),
        registry=registry,
    )
    assert result["opportunities"][0]["semantic_disposition"] == "KEEP_CP"
    assert result["opportunities"][0]["evidence_change_status"] == "UNCHANGED"


def test_deep_t05_negative_arrival_needs_question_or_milestone(registry):
    sources = [source("No metastatic lesion seen.")]
    row = statement(
        sources,
        sources[0].text,
        kind="DIAGNOSTIC_EVIDENCE",
        phase="POST_NAT",
        assertion="NEGATIVE",
        signals=["DECISION_MILESTONE"],
    )
    result = run_construction(inputs(sources, [row]), registry=registry)
    assert any(
        c["opportunity_type"] == "AFTER_EVIDENCE_ARRIVAL"
        for c in result["opportunities"]
    )
    assert result["clinical_evidence"][0]["evidence_assertion"] == "NEGATIVE"
    report_only = {
        **row,
        "decision_question": None,
        "trigger": {**row["trigger"], "signals": []},
    }
    context = run_construction(inputs(sources, [report_only]), registry=registry)
    assert len(context["opportunities"]) == 1 and len(context["clinical_evidence"]) == 1
    assert context["opportunities"][0]["semantic_disposition"]=="UNRESOLVED"


def test_deep_t06_planned_nat_reassessment_without_tests(registry):
    sources = [source("Planned review after the current cycles.")]
    row = statement(
        sources, sources[0].text, phase="POST_NAT", signals=["PLANNED_NAT_REASSESSMENT"]
    )
    base = run_construction(inputs(sources, [row]), registry=registry)
    cp = choose(base, sources[0].text, domain="RESTAGING")
    result = run_construction(
        inputs(sources, [row], responses=[response("cp-adjudication", [keep(cp)])]),
        registry=registry,
    )
    assert (
        next(
            c
            for c in result["opportunities"]
            if c["candidate_handle"] == cp["candidate_handle"]
        )["semantic_disposition"]
        == "KEEP_CP"
    )


def test_deep_t07_report_cannot_invent_preacquisition_cp(registry):
    sources = [source("MRI result is available.")]
    row = statement(
        sources,
        sources[0].text,
        kind="DIAGNOSTIC_EVIDENCE",
        phase="INITIAL_STAGING",
        signals=["INITIAL_STAGING_NEEDED", "ACQUISITION_NEEDED"],
    )
    result = run_construction(inputs(sources, [row]), registry=registry)
    before = choose(result, sources[0].text, kind="BEFORE_ACQUISITION")
    assert before["projection_status"] == "UNANCHORED_OPPORTUNITY_CANDIDATE"
    material = next(
        m
        for m in result["materials"]
        if m["candidate_handle"] == before["candidate_handle"]
    )
    assert (
        material["temporal_status"] == "REVIEW_REQUIRED"
        and material["researcher_temporal_preview"] == []
    )


def test_deep_t08_prior_concern_anchors_before_and_excludes_result(registry):
    sources = [
        source("Indeterminate lesion; consider dedicated imaging."),
        source("Later MRI result.", "S1", hour=12),
    ]
    row = statement(
        sources,
        sources[0].text,
        kind="CONDITIONAL_PLAN",
        phase="INITIAL_STAGING",
        signals=["INITIAL_STAGING_NEEDED", "ACQUISITION_CONSIDERED"],
    )
    base = run_construction(inputs(sources, [row]), registry=registry)
    cp = choose(base, sources[0].text, kind="BEFORE_ACQUISITION")
    result = run_construction(
        inputs(
            sources,
            [row],
            checkpoint_boundaries={cp["candidate_handle"]: timepoint()},
            acquisition_boundaries={
                cp["candidate_handle"]: timepoint(11, role="ACQUISITION")
            },
            responses=[response("cp-adjudication", [keep(cp)])],
        ),
        registry=registry,
    )
    material = next(
        m
        for m in result["materials"]
        if m["candidate_handle"] == cp["candidate_handle"]
    )
    assert material["temporal_status"] == "PASS"
    assert "Later MRI result" not in json.dumps(material)
    assert material["doctor_release"] is False


def lifecycle_case(registry, quotes, operations, bases=None):
    sources = [source(" ".join(quotes))]
    rows = [statement(sources, q) for q in quotes]
    base = run_construction(inputs(sources, rows), registry=registry)
    handles = [
        next(
            e["candidate_handle"]
            for e in base["discovery"]
            if e["semantic"]["citations"][0]["quote"] == q
        )
        for q in quotes
    ]
    proposals = [
        lifecycle(
            h,
            op,
            rows[i]["citations"][0],
            prev=handles[i - 1] if i else None,
            basis=bases[i] if bases else None,
        )
        for i, (h, op) in enumerate(zip(handles, operations))
    ]
    return run_construction(
        inputs(sources, rows, responses=[response("episode-lifecycle", proposals)]),
        registry=registry,
    )


def test_deep_t09_pause_resume_continues_episode(registry):
    result = lifecycle_case(
        registry,
        ["Goal activated.", "Treatment paused.", "Treatment resumed."],
        ["START", "CONTINUE", "CONTINUE"],
    )
    assert len(result["episodes"]) == 1
    assert result["episodes"][0]["lifecycle_status"] == "OPEN"
    assert result["episodes"][0]["end"] is None


def test_deep_t10_explicit_exit_then_reopen_new_attempt(registry):
    result = lifecycle_case(
        registry,
        ["Goal activated.", "Curative goal abandoned.", "Goal explicitly reactivated."],
        ["START", "CLOSE", "REOPEN"],
    )
    assert [e["lifecycle_status"] for e in result["episodes"]] == ["CLOSED", "OPEN"]
    assert (
        result["episodes"][1]["predecessor_episode_id"]
        == result["episodes"][0]["episode_id"]
    )
    assert len({e["goal_course_id"] for e in result["episodes"]}) == 1


def test_deep_t11_plan_does_not_close_operation_completion_does(registry):
    invalid = lifecycle_case(
        registry,
        ["Goal activated.", "Surgery planned."],
        ["START", "CLOSE"],
        ["GOAL_ACTIVATED", "GOAL_CONTINUES"],
    )
    assert invalid["episodes"][0]["lifecycle_status"] == "OPEN"
    assert invalid["unresolved_boundaries"]
    completed = lifecycle_case(
        registry,
        ["Goal activated.", "Exploration completed."],
        ["START", "CLOSE"],
        ["GOAL_ACTIVATED", "EXPLORATION_COMPLETED"],
    )
    assert completed["episodes"][0]["lifecycle_status"] == "CLOSED"


def test_deep_t12_postop_pathology_never_backfills_preop(registry):
    sources = [
        source("Preoperative reassessment."),
        source("Postoperative pathology: outcome.", "S1", day=2),
    ]
    row = statement(sources, sources[0].text)
    base = run_construction(inputs(sources, [row]), registry=registry)
    cp = base["opportunities"][0]
    result = run_construction(
        inputs(
            sources, [row], checkpoint_boundaries={cp["candidate_handle"]: timepoint()}
        ),
        registry=registry,
    )
    assert "Postoperative pathology" not in json.dumps(result["materials"])
    bad = keep(cp)
    bad["citations"] = [
        {
            "source_handle": SourceBinding(ALIAS, sources).handle("S1"),
            "quote": sources[1].text,
        }
    ]
    contaminated = run_construction(
        inputs(
            sources,
            [row],
            checkpoint_boundaries={cp["candidate_handle"]: timepoint()},
            responses=[response("cp-adjudication", [bad])],
        ),
        registry=registry,
    )
    assert contaminated["materials"][0]["temporal_status"] == "REVIEW_REQUIRED"
    assert contaminated["materials"][0]["researcher_temporal_preview"] == []


def test_deep_t13_same_goal_different_tracks_no_transition(registry):
    sources = [source("Assess anatomy. Assess fitness.")]
    rows = [
        statement(sources, "Assess anatomy."),
        statement(sources, "Assess fitness."),
    ]
    base = run_construction(inputs(sources, rows), registry=registry)
    a, b = base["opportunities"]
    rel = relation(a, b, rows[0]["citations"][0])
    result = run_construction(
        inputs(
            sources,
            rows,
            responses=[
                response(
                    "cp-adjudication",
                    [keep(a, track="anatomy"), keep(b, track="fitness")],
                ),
                response("transition", [rel]),
            ],
        ),
        registry=registry,
    )
    assert "DIFFERENT_OR_UNKNOWN_PROBLEM_TRACK" in result["relations"][0]["blockers"]
    assert result["relations"][0]["formal_transition"] is False


def test_deep_t14_unknown_time_keeps_semantics_blocks_strict(registry):
    sources = [source("Toxicity warrants review.", unknown=True)]
    row = statement(sources, sources[0].text, signals=["TOXICITY"])
    base = run_construction(inputs(sources, [row]), registry=registry)
    cp = base["opportunities"][0]
    result = run_construction(
        inputs(sources, [row], responses=[response("cp-adjudication", [keep(cp)])]),
        registry=registry,
    )
    assert result["opportunities"][0]["semantic_disposition"] == "KEEP_CP"
    assert result["materials"][0]["temporal_status"] == "REVIEW_REQUIRED"
    assert result["materials"][0]["researcher_temporal_preview"] == []


def test_deep_t15_unresolved_relation_preserves_both_nodes(registry):
    sources = [source("First review. Another review.")]
    rows = [statement(sources, "First review."), statement(sources, "Another review.")]
    base = run_construction(inputs(sources, rows), registry=registry)
    a, b = base["opportunities"]
    result = run_construction(
        inputs(
            sources,
            rows,
            responses=[
                response(
                    "transition",
                    [
                        relation(
                            a,
                            b,
                            rows[0]["citations"][0],
                            kind="UNCERTAIN",
                            status="UNRESOLVED",
                        )
                    ],
                )
            ],
        ),
        registry=registry,
    )
    assert len(result["opportunities"]) == 2
    assert result["relations"][0]["agent_semantic_status"] == "UNRESOLVED"
    assert len(result["unassigned_candidates"]) == 2


def test_same_track_comparator_search_does_not_choose_global_nearest(registry):
    sources = [source("A1 review. B1 review. A2 review.")]
    rows = [statement(sources, q) for q in ["A1 review.", "B1 review.", "A2 review."]]
    base = run_construction(inputs(sources, rows), registry=registry)
    a1, b1, a2 = [choose(base, q) for q in ["A1 review.", "B1 review.", "A2 review."]]
    verdicts = [
        keep(a1, track="A"),
        keep(b1, track="B"),
        keep(a2, track="A", comparator=a1["candidate_handle"]),
    ]
    result = run_construction(
        inputs(
            sources,
            rows,
            responses=[response("cp-adjudication", verdicts)],
            checkpoint_boundaries={
                a1["candidate_handle"]: timepoint(9),
                b1["candidate_handle"]: timepoint(10),
                a2["candidate_handle"]: timepoint(11),
            },
        ),
        registry=registry,
    )
    candidates = result["model_inputs"]["transition"]["candidates"]
    last = next(
        c for c in candidates if c["candidate_handle"] == a2["candidate_handle"]
    )
    assert last["candidate_relationships"] == []  # no explicit Episode/Track grouping
    assert not any(i.get("code", "").startswith("DEEP-C12") for i in result["issues"])


def test_available_evidence_is_not_used(registry):
    sources = [source("Report. Review.")]
    row = statement(sources, "Review.")
    base = run_construction(inputs(sources, [row]), registry=registry)
    cp = base["opportunities"][0]
    source_handle = SourceBinding(ALIAS, sources).handle("S0")
    available = {
        "from_handle": source_handle,
        "to_handle": cp["candidate_handle"],
        "relation_type": "EVIDENCE_AVAILABLE_FOR",
        "semantic_status": "SUPPORTED",
        "ordering_status": "UNKNOWN",
        "dependency_status": "AVAILABLE_ONLY",
        "citations": [row["citations"][0]],
        "reason": "Known available, no claim of use",
    }
    used = {**available, "relation_type": "EVIDENCE_USED_BY"}
    result = run_construction(
        inputs(sources, [row], responses=[response("transition", [available, used])]),
        registry=registry,
    )
    statuses = {
        r["semantic_proposal"]["relation_type"]: r["mechanical_receipt"]["status"]
        for r in result["relations"]
    }
    assert statuses == {"EVIDENCE_AVAILABLE_FOR": "PASS", "EVIDENCE_USED_BY": "FAIL"}


def test_no_evidence_increment_transition_and_no_qualification_grant(registry):
    sources = [source("First review. Toxicity review.")]
    rows = [statement(sources, q) for q in ["First review.", "Toxicity review."]]
    base = run_construction(inputs(sources, rows), registry=registry)
    a, b = [choose(base, q) for q in ["First review.", "Toxicity review."]]
    result = run_construction(
        inputs(
            sources,
            rows,
            responses=[
                response("cp-adjudication", [keep(a), keep(b)]),
                response("episode-lifecycle", [{**lifecycle(a["candidate_handle"],"START",rows[0]["citations"][0],members=[a["candidate_handle"],b["candidate_handle"]]),
                    "problem_tracks":[{"track_handle":"treatment","description":"treatment adjustment","candidate_handles":[a["candidate_handle"],b["candidate_handle"]],"status":"SUPPORTED","citations":rows[0]["citations"]}]}]),
                response("transition", [relation(a, b, rows[1]["citations"][0])]),
            ],
            checkpoint_boundaries={
                a["candidate_handle"]: timepoint(9),
                b["candidate_handle"]: timepoint(10),
            },
        ),
        registry=registry,
    )
    r = result["relations"][0]
    assert r["mechanical_receipt"]["status"] == "PASS"
    assert r["research_definition_status"] == "CANDIDATE_SUPPORTED"
    assert r["temporal_status"] == "PASS"
    assert (
        r["independent_research_eligibility"] == "NOT_GRANTED"
        and r["formal_transition"] is False
    )


def test_source_quote_ambiguity_permissions_versions_and_cross_patient():
    src = source("Same. Same.")
    binding = SourceBinding(ALIAS, [src])
    handle = binding.handle("S0")
    with pytest.raises(BindingError, match="occurrence"):
        binding.bind(Citation(source_handle=handle, quote="Same."))
    anchor = binding.bind(Citation(source_handle=handle, quote="Same.", occurrence=2))
    assert (anchor.start, anchor.end) == (6, 11)
    with pytest.raises(BindingError, match="exact quote"):
        binding.bind(Citation(source_handle=handle, quote="Same.Same."))
    with pytest.raises(BindingError, match="coordinates"):
        binding.cite_anchor(
            {
                "source_id": "S0",
                "source_version": "v1",
                "start": 1,
                "end": 6,
                "quote": "Same.",
            }
        )
    with pytest.raises(BindingError, match="cross-patient"):
        SourceBinding("SYNTHETIC-OTHER", [src])
    second = src.model_copy(update={"source_version": "v2"})
    with pytest.raises(BindingError, match="ambiguous"):
        SourceBinding(ALIAS, [src, second]).handle("S0")
    denied = src.model_copy(update={"authorized": False})
    denied_binding = SourceBinding(ALIAS, [denied])
    with pytest.raises(BindingError, match="not authorized"):
        denied_binding.bind(
            Citation(
                source_handle=denied_binding.handle("S0"), quote="Same.", occurrence=1
            )
        )


def test_scope_no_uncertain_and_local_binding_failure_preserved(registry):
    sources = [source("Unrelated. Uncertain. Relevant.")]
    rows = [
        statement(sources, "Unrelated.", scope="NO"),
        statement(sources, "Uncertain.", scope="UNCERTAIN"),
        statement(sources, "Relevant."),
    ]
    wrong = statement(sources, "Not in source.")
    result = run_construction(inputs(sources, [*rows, wrong]), registry=registry)
    assert result["counts"]["scope"] == {"NO": 1, "UNCERTAIN": 1, "YES": 1}
    assert len(result["opportunities"]) == 2
    assert any(
        i["code"].startswith("DEEP-B08") and i["retained_raw"] for i in result["issues"]
    )


def test_model_payload_runtime_fields_blocked_and_stage_skills_loaded(
    registry, tmp_path
):
    sources = [source("Review.")]
    result = run_construction(
        inputs(sources, [statement(sources, "Review.")]), registry=registry
    )
    assert_model_surface(result["model_inputs"])
    assert len(result["stage_receipts"]) == 8
    assert all(
        not r["loaded"]
        and not r["injected"]
        and r["registry_sha256"] == registry.sha256
        and r["skill_version"] == ("1.1.2" if r["stage"] == "cp-adjudication" else "1.1.1")
        for r in result["stage_receipts"]
    )
    assert all(
        r["model_consumption_of_loaded_skill"] == "NOT_ATTESTED_BY_OFFLINE_REPLAY"
        for r in result["stage_receipts"]
    )
    with pytest.raises(BindingError, match="runtime field leaked"):
        assert_model_surface({"candidates": [{"patient_id": "bad"}]})
    with pytest.raises(FileNotFoundError):
        run_construction(
            inputs(sources, []),
            registry=registry,
            skills=StageSkills(registry, tmp_path),
        )
    from shutil import copytree

    copytree(DEFAULT_SKILLS, tmp_path / "skills")
    skill = tmp_path / "skills/discovery/SKILL.md"
    skill.write_text(
        skill.read_text().replace(
            "rule_registry_version: 1.1.0", "rule_registry_version: 0.0.0"
        )
    )
    with pytest.raises(ValueError, match="mismatch"):
        run_construction(
            inputs(sources, []),
            registry=registry,
            skills=StageSkills(registry, tmp_path / "skills"),
        )


def test_recorded_response_targeted_revision_and_conflict_are_explicit():
    old = response(
        "cp-adjudication",
        [
            {"candidate_handle": "a", "reason": "old"},
            {"candidate_handle": "b", "reason": "untouched"},
        ],
    )
    old_hash = hashlib.sha256(old.response_text.encode()).hexdigest()
    repair = response(
        "cp-adjudication",
        [{"candidate_handle": "a", "reason": "revised"}],
        replaces_response_sha256=old_hash,
        target_handles=["a"],
    )
    rows, journal, issues = read_stage([old, repair], "cp-adjudication")
    assert {r["candidate_handle"]: r["reason"] for r in rows} == {
        "a": "revised",
        "b": "untouched",
    }
    assert len(journal) == 2 and not issues
    broad = repair.model_copy(update={"target_handles": ["a", "b"]})
    _, journal, issues = read_stage([old, broad], "cp-adjudication")
    assert issues and journal[-1]["status"] == "REJECTED"
    conflict = response(
        "cp-adjudication", [{"candidate_handle": "a", "reason": "conflicting"}]
    )
    rows, _, issues = read_stage([old, conflict], "cp-adjudication")
    assert {r["candidate_handle"] for r in rows} == {"b"} and issues


def test_censor_is_not_clinical_closure(registry):
    result = lifecycle_case(
        registry,
        ["Goal active.", "Observation ended.", "Observation resumed."],
        ["START", "CENSOR", "CONTINUE"],
    )
    assert len(result["episodes"]) == 1 and result["episodes"][0]["end"] is None
    assert result["episodes"][0]["censor"] is not None
    bad = lifecycle_case(
        registry,
        ["Goal active.", "Observation ended.", "Goal active again."],
        ["START", "CENSOR", "REOPEN"],
    )
    assert len(bad["episodes"]) == 1 and bad["unresolved_boundaries"]


def test_no_timestamp_proxy_or_synthetic_time_for_real_history():
    with pytest.raises(ValidationError, match="verified time"):
        VerifiedTime(
            role="CLINICAL_AVAILABLE",
            status="VERIFIED",
            value="2020-01-01",
            precision="DAY",
        )
    with pytest.raises(ValidationError, match="timezone"):
        timepoint().model_copy(update={}) and VerifiedTime(
            role="CLINICAL_AVAILABLE",
            status="VERIFIED",
            value="2020-01-01T10:00:00",
            precision="SECOND",
            verification_origin="INDEPENDENT_SOURCE_REVIEW",
            basis="Reviewed",
            supporting_source_ids=["S0"],
        )
    with pytest.raises(ValidationError, match="synthetic time"):
        ConstructionInput(
            patient_alias="SCALE-01",
            data_origin="HISTORICAL_REAL_CLINICAL",
            sources=[source("Text").model_copy(update={"patient_id": "SCALE-01"})],
        )


def test_deterministic_ids_hash_and_output_overwrite_refusal(registry, tmp_path):
    sources = [source("Review."), source("Other report.", "S1", hour=12)]
    rows = [statement(sources, "Review.")]
    first = run_construction(inputs(sources, rows), registry=registry)
    second = run_construction(inputs(list(reversed(sources)), rows), registry=registry)
    assert first["content_sha256"] == second["content_sha256"]
    assert first["semantic_content_sha256"] == second["semantic_content_sha256"]
    output = tmp_path / "new"
    write_result(first, output)
    before = (output / "construction.json").read_bytes()
    with pytest.raises(FileExistsError):
        write_result(first, output)
    assert (output / "construction.json").read_bytes() == before
    with pytest.raises(FileExistsError, match="refusing"):
        preproject_history(tmp_path / "no-input", output, registry=registry)


def test_machine_readable_schema_snapshots_match_code():
    from pancreatic_agent.episode_construction import runtime, semantic

    root = Path(semantic.__file__).parent / "schemas"
    for cls in [
        semantic.DiscoveryStatement,
        semantic.ClinicalContext,
        semantic.CPAdjudication,
        semantic.LifecycleProposal,
        semantic.RelationJudgment,
        semantic.ModelCandidate,
        runtime.ConstructionInput,
        runtime.Opportunity,
    ]:
        frozen = json.loads((root / (cls.__name__ + ".schema.json")).read_text())
        active = cls.model_json_schema()
        if cls is runtime.ConstructionInput:
            source_schema = active["$defs"]["SourceRecord"]
            for field in ("clinical_source_type", "source_channel", "source_title"):
                assert field not in source_schema["required"]
                del source_schema["properties"][field]
        assert frozen == active


def test_contextual_questions_in_same_domain_are_not_program_merged(registry):
    sources = [source("Reassess anatomy and occult disease after NAT.")]
    row = statement(sources, sources[0].text, phase="UNKNOWN", question=None)
    initial = run_construction(inputs(sources, [row]), registry=registry)
    handle = initial["discovery"][0]["candidate_handle"]
    contexts = [
        {
            "event_handle": handle,
            "opportunity_type": "MANAGEMENT_REASSESSMENT",
            "clinical_phase": "POST_NAT",
            "decision_domain": "RESTAGING",
            "decision_question": question,
            "citations": row["citations"],
        }
        for question in [
            "Is the anatomy reassessable?",
            "Is additional metastatic assessment needed?",
        ]
    ]
    result = run_construction(
        inputs(sources, [row], clinical_context=contexts), registry=registry
    )
    projected = [
        c for c in result["opportunities"] if c["decision_domain"] == "RESTAGING"
    ]
    assert {c["decision_question"] for c in projected} == {
        c["decision_question"] for c in contexts
    }
    assert len({c["candidate_handle"] for c in projected}) == 2
    assert result["clinical_context"] == contexts


def test_duplicate_identity_cannot_cross_mechanically_blocked_intermediate(registry):
    sources = [source("First. Second. Third.")]
    rows = [statement(sources, q) for q in ["First.", "Second.", "Third."]]
    base = run_construction(inputs(sources, rows), registry=registry)
    a, b, c = [choose(base, q) for q in ["First.", "Second.", "Third."]]
    first, middle = keep(a), keep(b, comparator=c["candidate_handle"])
    for verdict, target in [(first, b), (middle, c)]:
        verdict.update(
            semantic_disposition="DUPLICATE_OF",
            related_candidate_handle=target["candidate_handle"],
        )
        verdict["opportunity_test"]["distinctness"] = "DUPLICATE"
    times = {
        a["candidate_handle"]: timepoint(9),
        b["candidate_handle"]: timepoint(10),
        c["candidate_handle"]: timepoint(11),
    }
    # A comparator disagreement no longer invalidates the CP. Use a real
    # integrity defect to test that duplicate identity cannot cross a broken
    # source binding, and retain the valid comparator as the counterfactual.
    valid_citations = middle["citations"]
    middle["citations"] = [{**valid_citations[0], "quote": "Absent from source."}]
    blocked = run_construction(
        inputs(
            sources,
            rows,
            responses=[response("cp-adjudication", [first, middle, keep(c)])],
            checkpoint_boundaries=times,
        ),
        registry=registry,
    )
    assert blocked["identity_aliases"] == {}
    assert (
        next(
            x
            for x in blocked["opportunities"]
            if x["candidate_handle"] == b["candidate_handle"]
        )["mechanical_receipt"]["status"]
        == "FAIL"
    )
    middle["citations"] = valid_citations
    control = run_construction(
        inputs(
            sources,
            rows,
            responses=[response("cp-adjudication", [first, middle, keep(c)])],
            checkpoint_boundaries=times,
        ),
        registry=registry,
    )
    assert control["identity_aliases"] == {
        a["candidate_handle"]: c["candidate_handle"],
        b["candidate_handle"]: c["candidate_handle"],
    }


def test_relation_temporal_gate_checks_its_own_future_source(registry):
    sources = [
        source("Earlier review. Later review."),
        source("Postoperative explanation.", "S1", day=2),
    ]
    rows = [statement(sources, q) for q in ["Earlier review.", "Later review."]]
    base = run_construction(inputs(sources, rows), registry=registry)
    a, b = [choose(base, q) for q in ["Earlier review.", "Later review."]]
    boundaries = {
        a["candidate_handle"]: timepoint(9),
        b["candidate_handle"]: timepoint(10),
    }
    verdicts = [response("cp-adjudication", [keep(a), keep(b)])]
    future_citation = {
        "source_handle": SourceBinding(ALIAS, sources).handle("S1"),
        "quote": sources[1].text,
    }
    bad = run_construction(
        inputs(
            sources,
            rows,
            checkpoint_boundaries=boundaries,
            responses=[
                *verdicts,
                response("transition", [relation(a, b, future_citation)]),
            ],
        ),
        registry=registry,
    )
    assert all(m["temporal_status"] == "PASS" for m in bad["materials"])
    assert bad["relations"][0]["temporal_status"] == "REVIEW_REQUIRED"
    assert (
        "RELATION_SOURCE_AFTER_TARGET_BOUNDARY"
        in bad["relations"][0]["temporal_blockers"]
    )
    control = run_construction(
        inputs(
            sources,
            rows,
            checkpoint_boundaries=boundaries,
            responses=[
                *verdicts,
                response("transition", [relation(a, b, rows[1]["citations"][0])]),
            ],
        ),
        registry=registry,
    )
    assert control["relations"][0]["temporal_status"] == "PASS"


@pytest.mark.parametrize(
    "proof_source,expected",
    [
        ("MISSING", "TIME_VERIFICATION_SOURCE_NOT_IN_INVENTORY"),
        ("DENIED", "TIME_VERIFICATION_SOURCE_UNAUTHORIZED"),
    ],
)
def test_acquisition_clock_proof_cannot_bypass_source_contract(
    registry, proof_source, expected
):
    sources = [
        source("Clinical concern warrants imaging."),
        source("Restricted time note.", "DENIED", unknown=True).model_copy(
            update={"authorized": False}
        ),
    ]
    row = statement(
        sources,
        sources[0].text,
        kind="CONDITIONAL_PLAN",
        phase="INITIAL_STAGING",
        signals=["INITIAL_STAGING_NEEDED", "ACQUISITION_CONSIDERED"],
    )
    base = run_construction(inputs(sources, [row]), registry=registry)
    cp = choose(base, sources[0].text, kind="BEFORE_ACQUISITION")
    result = run_construction(
        inputs(
            sources,
            [row],
            checkpoint_boundaries={cp["candidate_handle"]: timepoint()},
            acquisition_boundaries={
                cp["candidate_handle"]: timepoint(
                    11, role="ACQUISITION", source=proof_source
                )
            },
        ),
        registry=registry,
    )
    material = next(
        m
        for m in result["materials"]
        if m["candidate_handle"] == cp["candidate_handle"]
    )
    assert (
        expected in material["blockers"]
        and material["researcher_temporal_preview"] == []
    )


@pytest.mark.parametrize("corruption", ["hash", "patient", "version", "coverage"])
def test_real_time_proof_checks_exact_source_version_anchor(registry, corruption):
    sources = [source("Decision time recorded and reviewed.")]
    row = statement(sources, sources[0].text)
    base = run_construction(inputs(sources, [row]), registry=registry)
    cp = base["opportunities"][0]
    binding = SourceBinding(ALIAS, sources)
    anchor = binding.bind(Citation(**row["citations"][0]))
    proof = VerifiedTime(
        **{
            **timepoint().model_dump(),
            "verification_origin": "INDEPENDENT_SOURCE_REVIEW",
            "supporting_anchors": [anchor],
        }
    )
    control = run_construction(
        inputs(sources, [row], checkpoint_boundaries={cp["candidate_handle"]: proof}),
        registry=registry,
    )
    assert control["materials"][0]["temporal_status"] == "PASS"
    updates = {
        "hash": {"source_sha256": "0" * 64},
        "patient": {"patient_id": "SYNTHETIC-OTHER"},
        "version": {"source_version": "not-the-recorded-version"},
        "coverage": {"source_id": "OTHER"},
    }[corruption]
    bad = proof.model_copy(
        update={"supporting_anchors": [anchor.model_copy(update=updates)]}
    )
    result = run_construction(
        inputs(sources, [row], checkpoint_boundaries={cp["candidate_handle"]: bad}),
        registry=registry,
    )
    assert result["materials"][0]["temporal_status"] == "REVIEW_REQUIRED"
    assert result["materials"][0]["researcher_temporal_preview"] == []


def test_real_verified_clock_requires_exact_proof_not_just_free_text():
    with pytest.raises(ValidationError, match="exact source/version anchors"):
        VerifiedTime(
            **{
                **timepoint().model_dump(),
                "verification_origin": "INDEPENDENT_SOURCE_REVIEW",
            }
        )


def test_targeted_revision_rejects_duplicate_handles_and_stale_predecessor():
    original = response(
        "cp-adjudication", [{"candidate_handle": "a", "reason": "original"}]
    )
    predecessor = hashlib.sha256(original.response_text.encode()).hexdigest()
    ambiguous = response(
        "cp-adjudication",
        [
            {"candidate_handle": "a", "reason": "one"},
            {"candidate_handle": "a", "reason": "two"},
        ],
        replaces_response_sha256=predecessor,
        target_handles=["a"],
    )
    rows, journal, issues = read_stage([original, ambiguous], "cp-adjudication")
    assert rows == [{"candidate_handle": "a", "reason": "original"}]
    assert journal[-1]["status"] == "REJECTED" and issues[0]["code"].startswith(
        "DEEP-C14"
    )
    valid = response(
        "cp-adjudication",
        [{"candidate_handle": "a", "reason": "current"}],
        replaces_response_sha256=predecessor,
        target_handles=["a"],
    )
    stale = response(
        "cp-adjudication",
        [{"candidate_handle": "a", "reason": "stale"}],
        replaces_response_sha256=predecessor,
        target_handles=["a"],
    )
    rows, journal, issues = read_stage([original, valid, stale], "cp-adjudication")
    assert rows == [{"candidate_handle": "a", "reason": "current"}]
    assert journal[-1]["status"] == "REJECTED" and issues[0]["code"].startswith(
        "DEEP-C05"
    )


def test_discovery_targeted_revision_preserves_other_original_rows():
    first, second = {"reason": "original one"}, {"reason": "original two"}
    original = response("discovery", [first, second])
    repair = response(
        "discovery",
        [{"reason": "revised one"}],
        replaces_response_sha256=hashlib.sha256(
            original.response_text.encode()
        ).hexdigest(),
        target_handles=[digest(first)],
    )
    rows, journal, issues = read_stage([original, repair], "discovery")
    assert {r["reason"] for r in rows} == {"revised one", "original two"}
    assert not issues and len(journal) == 2


def test_branched_lifecycle_does_not_use_response_order(registry):
    sources = [source("Goal activated. Pause. Stop.")]
    rows = [statement(sources, q) for q in ["Goal activated.", "Pause.", "Stop."]]
    base = run_construction(inputs(sources, rows), registry=registry)
    handles = [
        next(
            e["candidate_handle"]
            for e in base["discovery"]
            if e["semantic"]["citations"][0]["quote"] == q
        )
        for q in ["Goal activated.", "Pause.", "Stop."]
    ]
    proposals = [
        lifecycle(handles[0], "START", rows[0]["citations"][0]),
        lifecycle(handles[1], "CONTINUE", rows[1]["citations"][0], prev=handles[0]),
        lifecycle(handles[2], "CLOSE", rows[2]["citations"][0], prev=handles[0]),
    ]
    one = run_construction(
        inputs(sources, rows, responses=[response("episode-lifecycle", proposals)]),
        registry=registry,
    )
    two = run_construction(
        inputs(
            sources,
            rows,
            responses=[response("episode-lifecycle", list(reversed(proposals)))],
        ),
        registry=registry,
    )
    assert one["episodes"] == two["episodes"]
    assert one["episodes"][0]["lifecycle_status"] == "OPEN"
    assert len(one["unresolved_boundaries"]) == 2


def test_conflicting_membership_cannot_close_new_attempt(registry):
    quotes = ["Goal active.", "Goal ended.", "Goal reactivated.", "Another closure."]
    sources = [source(" ".join(quotes))]
    rows = [statement(sources, q) for q in quotes]
    base = run_construction(inputs(sources, rows), registry=registry)
    handles = [
        next(
            e["candidate_handle"]
            for e in base["discovery"]
            if e["semantic"]["citations"][0]["quote"] == q
        )
        for q in quotes
    ]
    member = choose(base, quotes[0])["candidate_handle"]
    proposals = [
        lifecycle(handles[0], "START", rows[0]["citations"][0], members=[member]),
        lifecycle(handles[1], "CLOSE", rows[1]["citations"][0], prev=handles[0]),
        lifecycle(handles[2], "REOPEN", rows[2]["citations"][0], prev=handles[1]),
        lifecycle(
            handles[3],
            "CLOSE",
            rows[3]["citations"][0],
            prev=handles[2],
            members=[member],
        ),
    ]
    result = run_construction(
        inputs(sources, rows, responses=[response("cp-adjudication",[keep(choose(base,quotes[0]))]), response("episode-lifecycle", proposals)]),
        registry=registry,
    )
    assert [e["lifecycle_status"] for e in result["episodes"]] == ["CLOSED", "OPEN"]
    assert result["episodes"][1]["end"] is None
    assert result["unresolved_boundaries"][0]["code"].startswith("DEEP-L12")


def test_export_hash_domains_do_not_masquerade_as_original_bytes(tmp_path):
    original = "A named source. Review."
    masked = "A ***** source. Review."
    upstream_sha = hashlib.sha256(original.encode()).hexdigest()
    row = {"key": "S0", "version": "v1", "text": masked, "text_sha256": upstream_sha}
    src, domain = delivered_source(ALIAS, row, tmp_path / "aliased_sources.json")
    assert not domain["same_hash"]
    assert domain["upstream_bytes_verification"] == "MISSING_NOT_RECONSTRUCTED"
    assert src.text_sha256 == hashlib.sha256(masked.encode()).hexdigest()
    assert domain["upstream_claimed_body_sha256"] == upstream_sha

    binding = SourceBinding(ALIAS, [src])
    start = masked.index("Review.")
    anchor = {
        "source": "S0",
        "version": "v1",
        "start": start,
        "end": len(masked),
        "exact_quote": "Review.",
        "body_sha256": upstream_sha,
    }
    cite = delivered_citation(binding, anchor, [domain])
    assert binding.bind(cite).source_sha256 == domain["delivered_body_sha256"]
    with pytest.raises(BindingError, match="both declared"):
        delivered_citation(
            binding, {**anchor, "body_sha256": "not-either-hash"}, [domain]
        )
    with pytest.raises(BindingError, match="coordinates"):
        delivered_citation(binding, {**anchor, "start": start + 1}, [domain])
    # The ordinary source contract is still strict; only the explicit delivery
    # adapter separates hashes, with no claim to have recovered original bytes.
    with pytest.raises(ValidationError, match="body hash mismatch"):
        SourceRecord(
            patient_id=ALIAS,
            source_id="S0",
            source_version="v1",
            text=masked,
            text_sha256=upstream_sha,
        )

def test_revision_track_identity_survives_boundary_rows_and_preserves_disagreement(registry):
    sources=[source("Goal activated. Reassess treatment.")]
    rows=[statement(sources,q) for q in ("Goal activated.","Reassess treatment.")]
    base=run_construction(inputs(sources,rows),registry=registry)
    left,right=[choose(base,q) for q in ("Goal activated.","Reassess treatment.")]
    proposals=[lifecycle(left['candidate_handle'],'START',rows[0]['citations'][0],members=[left['candidate_handle']]),
        lifecycle(right['candidate_handle'],'CONTINUE',rows[1]['citations'][0],prev=left['candidate_handle'],members=[right['candidate_handle']])]
    for p,c,r in zip(proposals,(left,right),rows):
        p['problem_tracks']=[dict(track_handle='T1',description='Same continuing clinical question',
            candidate_handles=[c['candidate_handle']],status='SUPPORTED',citations=r['citations'],reason='Explicit semantic grouping')]
    link=relation(left,right,rows[1]['citations'][0]);link['track_basis']='SAME_TRACK'
    def run(link):
        return run_construction(inputs(sources,rows,responses=[response('cp-adjudication',[keep(left),keep(right)]),
            response('episode-lifecycle',proposals),response('transition',[link])]),registry=registry)
    result=run(link)
    tracks=result['episodes'][0]['problem_tracks']
    assert len(tracks)==1 and len(tracks[0]['member_candidate_handles'])==2
    assert len(tracks[0]['proposal_history'])==2
    assert result['relations'][0]['research_definition_status']=='CANDIDATE_SUPPORTED'
    conflict=run({**link,'track_basis':'DIFFERENT_TRACK'})
    assert conflict['relations'][0]['research_definition_status']=='NOT_ESTABLISHED'
    assert 'TRACK_SEMANTIC_DISAGREEMENT' in conflict['relations'][0]['blockers']
    assert len(conflict['relations'])==1


def test_revision_related_target_failure_is_local_to_relation(registry):
    sources=[source('Review current therapy.')]
    rows=[statement(sources,sources[0].text)]
    base=run_construction(inputs(sources,rows),registry=registry)
    candidate=choose(base,sources[0].text)
    adjudication=keep(candidate)
    adjudication['related_candidate_handle']='unresolved-target'
    adjudication['opportunity_test']['distinctness']='CONTAINS'
    result=run_construction(inputs(sources,rows,responses=[response('cp-adjudication',[adjudication]),
        response('episode-lifecycle',[lifecycle(candidate['candidate_handle'],'START',rows[0]['citations'][0],members=[candidate['candidate_handle']])])]),registry=registry)
    cp=result['opportunities'][0]
    assert cp['semantic_disposition']=='KEEP_CP' and cp['mechanical_receipt']['status']=='PASS'
    assert len(result['episodes'][0]['member_candidate_handles'])==1
    assert any('DEEP-C09' in r['code'] for r in result['issues'])


def test_revision_unknown_rule_preserves_each_distinct_source_question(registry):
    sources=[source('Reassess therapy and tolerability.')]
    rows=[statement(sources,sources[0].text)]
    base=run_construction(inputs(sources,rows),registry=registry)
    event=base['discovery'][0]['candidate_handle']
    a=dict(event_handle=event,opportunity_type='MANAGEMENT_REASSESSMENT',decision_question='Question A',citations=rows[0]['citations'])
    b={**a,'decision_question':'Question B','rule_applications':[dict(rule_id='UNKNOWN_RULE',applicability='UNCERTAIN',reason='uncertain mapping')]}
    result=run_construction(inputs(sources,rows,responses=[response('domain-projection',[a,b])]),registry=registry)
    assert {c['decision_question'] for c in result['opportunities']}=={'Question A','Question B'}
    assert 'UNRESOLVED_RULE_REFERENCE' in next(c for c in result['opportunities'] if c['decision_question']=='Question B')['uncertainties']


def test_revision_same_question_different_original_contexts_reach_adjudication(registry):
    sources=[source('Hold NAT for toxicity. Resume after recovery.')]
    rows=[statement(sources,sources[0].text)]
    base=run_construction(inputs(sources,rows),registry=registry)
    event=base['discovery'][0]['candidate_handle']
    common=dict(event_handle=event,opportunity_type='MANAGEMENT_REASSESSMENT',decision_question='Should NAT proceed now?')
    proposals=[{**common,'citations':[{**rows[0]['citations'][0],'quote':q}],'reason':q}
        for q in ('Hold NAT for toxicity.','Resume after recovery.')]
    result=run_construction(inputs(sources,rows,responses=[response('domain-projection',proposals)]),registry=registry)
    assert len(result['opportunities'])==2
    assert all(c['decision_question']=='Should NAT proceed now?' for c in result['opportunities'])


def test_revision_merged_projection_retains_all_rule_explanations_and_unknowns(registry):
    """EP11-SEM-013: exact-copy identity does not erase distinct annotations."""
    sources=[source('Reassess the current plan.')]
    rows=[statement(sources,sources[0].text)]
    base=run_construction(inputs(sources,rows),registry=registry)
    common=dict(event_handle=base['discovery'][0]['candidate_handle'],
        opportunity_type='MANAGEMENT_REASSESSMENT',decision_question='Continue current plan?',
        citations=rows[0]['citations'])
    rules=sorted(registry.rule_ids)[:2]
    proposals=[{**common,'rule_applications':[dict(rule_id=rule,applicability='PARTIAL',
        reason='Distinct explanation '+str(i))],'uncertainties':['Unresolved question '+str(i)]}
        for i,rule in enumerate(rules)]
    # A repeated identical row is a control; different interpretations survive.
    result=run_construction(inputs(sources,rows,responses=[response('domain-projection',
        [*proposals,proposals[0]])]),registry=registry)
    assert len(result['opportunities'])==1
    candidate=result['opportunities'][0]
    assert len(candidate['rule_applications'])==2
    assert candidate['rule_ids']==rules
    model=result['model_inputs']['cp-adjudication']['candidates'][0]
    assert model['rule_applications']==candidate['rule_applications']
    assert {'Unresolved question 0','Unresolved question 1'}<=set(model['uncertainties'])


@pytest.mark.parametrize('kind',['REASSESSMENT_OF','REFINES'])
def test_revision_decision_refinement_uses_same_episode_track_requirements(registry,kind):
    """EP11-SEM-014: refinement is not silently treated as containment."""
    sources=[source('First management review. Refine that plan.')]
    rows=[statement(sources,q) for q in ('First management review.','Refine that plan.')]
    base=run_construction(inputs(sources,rows),registry=registry)
    left,right=[choose(base,r['citations'][0]['quote']) for r in rows]
    members=[left['candidate_handle'],right['candidate_handle']]
    episode=lifecycle(left['candidate_handle'],'START',rows[0]['citations'][0],members=members)
    episode['problem_tracks']=[dict(track_handle='T1',description='Continuing question.',
        candidate_handles=members,status='SUPPORTED',citations=rows[0]['citations'],reason='Synthetic grouping.')]
    link={**relation(left,right,rows[1]['citations'][0],kind=kind),'track_basis':'SAME_TRACK'}
    def run(with_membership):
        return run_construction(inputs(sources,rows,responses=[
            response('cp-adjudication',[keep(left),keep(right)]),
            response('episode-lifecycle',[episode] if with_membership else []),
            response('transition',[link])]),registry=registry)
    accepted=run(True)['relations'][0]
    assert accepted['research_definition_status']=='CANDIDATE_SUPPORTED'
    assert accepted['relation_class']=='DECISION_RELATION'
    assert accepted['formal_transition'] is False
    control=run(False)['relations'][0]
    assert control['research_definition_status']=='NOT_ESTABLISHED'
    assert 'DIFFERENT_OR_UNKNOWN_EPISODE' in control['blockers']
