"""Frozen synthetic semantics exercise the real adapters; no clinical claims or sends."""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import socket

import pytest

from pancreatic_agent.episode_construction.binding import (
    SourceBinding,
    BindingError,
    assert_model_surface,
)
from pancreatic_agent.episode_construction.normalization import (
    ConstructionInputV12,
    NormalizationRegistry,
    CPNormalization,
    CPAdjudicationV12,
    NormalizationEvidence,
    PACKAGE,
    package_validator,
)
from pancreatic_agent.episode_construction.pipeline import (
    run_construction,
    bind_discovery,
    read_stage,
)
from pancreatic_agent.episode_construction.registry import STAGES, StageSkills
from pancreatic_agent.episode_construction.runtime import (
    SourceRecord,
    RecordedResponse,
    VerifiedTime,
    canonical,
)
from pancreatic_agent.episode_construction.semantic import DiscoveryStatement, DiscoveryStatementV12, Citation
from pancreatic_agent.episode_construction.normalization import CPNormalizationV12, NormalizedUnitV12

ALIAS = "SYNTHETIC-NORMALIZATION"
EXAMPLES = package_validator().load_asset_jsonl("examples.jsonl")
BY_ID = {r["id"]: r for r in EXAMPLES}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def forbidden(*a, **kw):
        raise AssertionError("Synthetic acceptance forbids external requests")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


@pytest.fixture
def registry():
    return NormalizationRegistry()


def recorded(stage, items, **kw):
    return RecordedResponse(
        stage=stage, response_text=canonical(items), origin="SYNTHETIC", **kw
    )


def clock(role="DECISION_BOUNDARY", hour=10):
    return VerifiedTime(
        status="VERIFIED",
        value=f"2020-01-01T{hour:02d}:00:00+00:00",
        precision="SECOND",
        role=role,
        verification_origin="SYNTHETIC_CONTROL",
        basis="Controlled synthetic clock",
        supporting_source_ids=["s"],
    )


def fixture(examples, *, unknown_time=False, scopes=None):
    text = "\n".join(r["input"] for r in examples)
    sources = [
        SourceRecord(
            patient_id=ALIAS,
            source_id="s",
            source_version="v1",
            text=text,
            text_sha256=hashlib.sha256(text.encode()).hexdigest(),
            authorized=True,
            authorization_basis="SYNTHETIC",
            availability=VerifiedTime(role="CLINICAL_AVAILABLE")
            if unknown_time
            else clock("CLINICAL_AVAILABLE", 8),
        )
    ]
    binding = SourceBinding(ALIAS, sources)
    rows = [
        dict(
            citations=[dict(source_handle=binding.handle("s"), quote=r["input"])],
            event_kind="REASSESSMENT",
            scope=(scopes or {}).get(r["id"], "YES"),
            reason="Synthetic environment evidence",
        )
        for r in examples
    ]
    events = bind_discovery(
        [DiscoveryStatement.model_validate(r) for r in rows], binding, []
    )
    catalog = NormalizationEvidence(events, binding)
    event_by_quote = {e.anchors[0].exact_quote: e for e in events}
    outputs = []
    for example in examples:
        e = event_by_quote[example["input"]]
        out = deepcopy(example["output"])
        refs = example["supplied_evidence_handles"]
        assert len(refs) == 1, "Split cases use explicit narrower quote fixture"
        out.update(
            candidate_handle=e.candidate_handle,
            evidence_refs=list(catalog.refs(e.candidate_handle)),
        )
        outputs.append(out)
    inp = ConstructionInputV12(
        patient_alias=ALIAS,
        data_origin="SYNTHETIC",
        sources=sources,
        responses=[recorded("discovery", rows), recorded("domain-projection", outputs)],
    )
    return inp, outputs


def adjudication(c, disposition="KEEP_CP"):
    return dict(
        candidate_handle=c["candidate_handle"],
        semantic_disposition=disposition,
        cp_origin="DOCUMENTED_MANAGEMENT",
        opportunity_type="MANAGEMENT_REASSESSMENT",
        opportunity_test={
            "opportunity_existence": "EXISTS" if disposition == "KEEP_CP" else "ABSENT",
            "action_space_status": "SINGLE_IDENTIFIED",
            "reasonable_actions": ["One documented plan"],
        },
        reason="Scripted independent CP review",
    )


@pytest.mark.parametrize(
    "example",
    [e for e in EXAMPLES if not e["output"].get("split_proposal")],
    ids=lambda e: e["id"],
)
def test_frozen_examples_flow_through_normalization_and_scope(registry, example):
    inp, _ = fixture([example])
    result = run_construction(inp, registry=registry)
    c = result["opportunities"][0]
    assert (
        c["normalization"]["primary_question_id"]
        == example["expected"]["primary_question_id"]
    )
    assert c["domain_id"] == example["expected"]["domain_id"]
    assert c["research_scope"]["role"] == example["expected"]["resolved_scope_role"]
    assert (
        c["semantic_disposition"] == "UNRESOLVED"
    )  # classification never decides KEEP_CP
    assert len(result["discovery"]) == len(result["opportunities"]) == 1
    assert result["relations"] == []
    assert (
        result["independent_eligibility_grants"] == result["real_model_requests"] == 0
    )


def test_pathology_outcome_dq14_and_no_automatic_cp(registry):
    example = deepcopy(BY_ID["EX08_ABORTED_EXPLORATION"])
    example["input"] = "Pathology documents residual tumour and margin status."
    example["output"].update(primary_question_id="DQ14", clinical_phase_id="PH09")
    inp, _ = fixture([example])
    result = run_construction(inp, registry=registry)
    c = result["opportunities"][0]
    assert (
        c["domain_id"] == "D6" and c["normalization"]["primary_question_id"] == "DQ14"
    )
    assert c["semantic_disposition"] == "UNRESOLVED"


@pytest.mark.parametrize(
    "example_id,quotes",
    [
        (
            "EX06_TOXICITY_AND_CURATIVE_EXIT",
            [
                "Severe NAT toxicity is recorded",
                "a separate explicit MDT decision abandons curative-intent surgery due to irreversible fitness limitation.",
            ],
        ),
        (
            "EX11_NAT_CHANGE_AND_SURGERY_DEFERRAL",
            [
                "NAT dose is reduced for toxicity",
                "planned surgery is deferred for optimization.",
            ],
        ),
    ],
)
def test_split_scoped_evidence_and_stable_identity_under_reordering(
    registry, example_id, quotes
):
    ex = BY_ID[example_id]
    base = deepcopy(ex)
    base["supplied_evidence_handles"] = [ex["supplied_evidence_handles"][0]]
    base["output"].pop("split_proposal")
    base["output"]["unitization_recommendation"] = "ONE_CANDIDATE"
    inp, rows = fixture([base])
    parent = rows[0]["candidate_handle"]
    cites = [
        Citation(source_handle=SourceBinding(ALIAS, inp.sources).handle("s"), quote=q)
        for q in quotes
    ]
    inp = inp.model_copy(update={"normalization_evidence": {parent: cites}})
    events = bind_discovery(
        [
            DiscoveryStatement.model_validate(
                json.loads(inp.responses[0].response_text)[0]
            )
        ],
        SourceBinding(ALIAS, inp.sources),
        [],
    )
    catalog = NormalizationEvidence(
        events, SourceBinding(ALIAS, inp.sources), {parent: cites}
    )
    by_quote = {a.exact_quote: r for r, a in catalog.refs(parent).items()}
    mapping = dict(zip(ex["supplied_evidence_handles"], [by_quote[q] for q in quotes]))
    out = deepcopy(ex["output"])
    out["candidate_handle"] = parent
    out["evidence_refs"] = [mapping[r] for r in out["evidence_refs"]]
    for part in out["split_proposal"]["components"]:
        part["evidence_refs"] = [mapping[r] for r in part["evidence_refs"]]

    def run(output):
        return run_construction(
            inp.model_copy(
                update={
                    "responses": [
                        inp.responses[0],
                        recorded("domain-projection", [output]),
                    ]
                }
            ),
            registry=registry,
        )

    first = run(out)
    reordered = deepcopy(out)
    reordered["split_proposal"]["components"].reverse()
    reordered["evidence_refs"].reverse()
    second = run(reordered)
    assert [c["candidate_handle"] for c in first["opportunities"]] == [
        c["candidate_handle"] for c in second["opportunities"]
    ]
    assert len({c["checkpoint_id"] for c in first["opportunities"]}) == 2
    assert first["discovery"][0]["anchors"][0]["exact_quote"] == ex["input"]
    for c in first["opportunities"]:
        assert len(c["anchors"]) == 1 and c["anchors"][0]["exact_quote"] in quotes
        assert c["anchors"][0]["exact_quote"] != ex["input"]
        q = c["normalization"]["primary_question_id"]
        assert c["research_scope"]["role"] == (
            "CONTEXT_ONLY" if q == "DQ07" else "PRIMARY_DECISION_CANDIDATE"
        )
        assert c["normalization_provenance"]["parent_event_handle"] == parent
        assert (
            c["normalization_provenance"]["component_metadata_basis"]
            == "PARENT_CLASSIFICATION_INHERITED_NOT_REJUDGED"
        )
    assert all(
        "shared by the parent" in c["classification_basis"]
        for c in first["model_inputs"]["cp-adjudication"]["candidates"]
    )


def test_scope_is_non_destructive_and_candidate_role_matters(registry, tmp_path):
    examples = [
        BY_ID[k]
        for k in (
            "EX01_BASELINE_RESECTABILITY",
            "EX03_NAT_DOSE_REDUCTION",
            "EX09_COPY_FORWARD",
        )
    ]
    inp, _ = fixture(examples)
    first = run_construction(inp, registry=registry)
    assert len(first["opportunities"]) == 3
    roles = {
        c["normalization"]["candidate_role"]: c["research_scope"]["role"]
        for c in first["opportunities"]
    }
    assert roles["REPEATED_DOCUMENTATION"] == "CONTEXT_ONLY"
    # Study context can still be an independent clinical CP. Hold the scripted
    # CP and Lifecycle judgments fixed while changing the study-purpose profile.
    cp = [
        c
        for c in first["opportunities"]
        if c["normalization"]["candidate_role"] != "REPEATED_DOCUMENTATION"
    ]
    repeated = next(c for c in first["opportunities"] if c not in cp)
    life = dict(
        candidate_handle=cp[0]["candidate_handle"],
        semantic_disposition="START",
        boundary_basis="GOAL_ACTIVATED",
        candidate_relationships=[c["candidate_handle"] for c in first["opportunities"]],
        citations=[
            dict(
                source_handle=SourceBinding(ALIAS, inp.sources).handle("s"),
                quote=examples[0]["input"],
            )
        ],
        reason="Same documented synthetic attempt",
    )
    inp = inp.model_copy(
        update={
            "responses": [
                *inp.responses,
                recorded(
                    "cp-adjudication",
                    [
                        *[adjudication(c) for c in cp],
                        adjudication(repeated, "CONTEXT_ONLY"),
                    ],
                ),
                recorded("episode-lifecycle", [life]),
            ]
        }
    )
    first = run_construction(inp, registry=registry)
    nat = next(
        c
        for c in first["opportunities"]
        if c["normalization"]["primary_question_id"] == "DQ07"
    )
    assert (
        nat["research_scope"]["role"] == "CONTEXT_ONLY"
        and nat["semantic_disposition"] == "KEEP_CP"
    )
    assert (
        len(first["episode_membership"]) == 2
        and len(first["episode_context_associations"]) == 1
    )
    profile = deepcopy(registry.profile)
    profile["version"] = "synthetic-amendment"
    profile["question_defaults"]["DQ03"] = "CONTEXT_ONLY"
    p = tmp_path / "profile.json"
    p.write_text(json.dumps(profile))
    changed = run_construction(inp, registry=NormalizationRegistry(profile_path=p))
    assert [c["candidate_handle"] for c in changed["opportunities"]] == [
        c["candidate_handle"] for c in first["opportunities"]
    ]
    assert changed["episode_membership"] == first["episode_membership"]
    assert changed["counts"]["opportunities"] == 3


def test_episode_multi_domain_context_and_no_transition_or_track_dependency(registry):
    examples = [
        BY_ID[k]
        for k in (
            "EX01_BASELINE_RESECTABILITY",
            "EX03_NAT_DOSE_REDUCTION",
            "EX05_POST_NAT_SURGERY_DECISION",
            "EX02_REPORT_ARRIVAL_ONLY",
            "EX09_COPY_FORWARD",
        )
    ]
    inp, _ = fixture(examples)
    base = run_construction(inp, registry=registry)
    cp = []
    context = []
    judgments = []
    for c in base["opportunities"]:
        keep = c["normalization"]["candidate_role"] == "POTENTIAL_DECISION_OPPORTUNITY"
        (cp if keep else context).append(c["candidate_handle"])
        judgments.append(adjudication(c, "KEEP_CP" if keep else "CONTEXT_ONLY"))
    lifecycle = dict(
        candidate_handle=cp[0],
        semantic_disposition="START",
        boundary_basis="GOAL_ACTIVATED",
        candidate_relationships=cp + context,
        citations=[
            {
                "source_handle": SourceBinding(ALIAS, inp.sources).handle("s"),
                "quote": examples[0]["input"],
            }
        ],
        reason="Same documented curative-intent attempt",
    )
    inp = inp.model_copy(
        update={
            "responses": [
                *inp.responses,
                recorded("cp-adjudication", judgments),
                recorded("episode-lifecycle", [lifecycle]),
            ]
        }
    )
    result = run_construction(inp, registry=registry)
    assert result["episodes"][0]["member_candidate_handles"] == sorted(cp)
    assert result["episodes"][0]["context_candidate_handles"] == sorted(context)
    assert (
        len(result["episode_membership"]) == 2
        and len(result["episode_context_associations"]) == 3
    )
    assert {
        c["domain_id"] for c in result["opportunities"] if c["candidate_handle"] in cp
    } == {"D2", "D5"}
    assert result["episodes"][0]["problem_tracks"] == [] and result["relations"] == []
    assert result["unassigned_candidates"] == []
    assert all(m["temporal_status"] == "REVIEW_REQUIRED" for m in result["materials"])
    enabled = run_construction(
        inp.model_copy(update={"enable_transition_analysis": True}), registry=registry
    )
    assert enabled["episode_membership"] == result["episode_membership"]
    assert (
        enabled["episode_context_associations"]
        == result["episode_context_associations"]
    )


def test_unknown_boundaries_and_availability_never_delete_candidates(registry):
    inp, _ = fixture([BY_ID["EX01_BASELINE_RESECTABILITY"]], unknown_time=True)
    base = run_construction(inp, registry=registry)
    c = base["opportunities"][0]
    h = c["candidate_handle"]
    unknown = dict(
        candidate_handle=h,
        semantic_disposition="UNKNOWN",
        boundary_basis="UNKNOWN",
        candidate_relationships=[h],
        reason="No documented activation boundary",
    )
    inp = inp.model_copy(
        update={
            "responses": [
                *inp.responses,
                recorded("cp-adjudication", [adjudication(c)]),
                recorded("episode-lifecycle", [unknown]),
            ],
            "checkpoint_boundaries": {h: clock()},
        }
    )
    result = run_construction(inp, registry=registry)
    assert (
        len(result["opportunities"]) == 1
        and result["opportunities"][0]["semantic_disposition"] == "KEEP_CP"
    )
    assert result["unresolved_boundaries"] and not result["episodes"]
    assert any(
        "SOURCE_AVAILABILITY_UNVERIFIED" in b
        for b in result["materials"][0]["blockers"]
    )
    assert result["materials"][0]["researcher_temporal_preview"] == []


def test_preacquisition_guard_moves_to_cp_without_relaxing_temporal_gate(registry):
    inp, _ = fixture([BY_ID["EX01_BASELINE_RESECTABILITY"]])
    base = run_construction(inp, registry=registry)
    c = base["opportunities"][0]
    h = c["candidate_handle"]
    row = adjudication(c)
    row.update(
        opportunity_type="BEFORE_ACQUISITION", preacquisition_basis_status="SUPPORTED"
    )

    def run(r):
        return run_construction(
            inp.model_copy(
                update={
                    "checkpoint_boundaries": {h: clock()},
                    "acquisition_boundaries": {h: clock("ACQUISITION", 11)},
                    "responses": [*inp.responses, recorded("cp-adjudication", [r])],
                }
            ),
            registry=registry,
        )

    assert "MISSING_PREACQUISITION_BASIS" in run(row)["materials"][0]["blockers"]
    row["citations"] = [
        dict(
            source_handle=SourceBinding(ALIAS, inp.sources).handle("s"),
            quote=inp.sources[0].text,
        )
    ]
    assert run(row)["materials"][0]["temporal_status"] == "PASS"
    row["opportunity_type"] = "UNKNOWN"
    assert (
        "OPPORTUNITY_ACQUISITION_POSITION_UNRESOLVED"
        in run(row)["materials"][0]["blockers"]
    )


def test_parent_specific_evidence_and_current_request_entitlement(registry):
    inp, rows = fixture(
        [BY_ID["EX01_BASELINE_RESECTABILITY"], BY_ID["EX05_POST_NAT_SURGERY_DECISION"]]
    )
    bad = deepcopy(rows)
    bad[0]["evidence_refs"] = bad[1]["evidence_refs"]
    result = run_construction(
        inp.model_copy(
            update={"responses": [inp.responses[0], recorded("domain-projection", bad)]}
        ),
        registry=registry,
    )
    assert len(result["opportunities"]) == 2
    assert sum(c["normalization"] is None for c in result["opportunities"]) == 1
    assert any("unsupplied" in i["code"] for i in result["issues"])
    events = bind_discovery(
        [
            DiscoveryStatement.model_validate(r)
            for r in json.loads(inp.responses[0].response_text)
        ],
        SourceBinding(ALIAS, inp.sources),
        [],
    )
    catalog = NormalizationEvidence(events, SourceBinding(ALIAS, inp.sources))
    first = events[0]
    other = next(e for e in events if e is not first)
    with pytest.raises(BindingError, match="outside supplied"):
        catalog.add(
            first.candidate_handle,
            Citation(
                source_handle=SourceBinding(ALIAS, inp.sources).handle("s"),
                quote=other.anchors[0].exact_quote,
            ),
        )


def test_environment_exclusion_audited_raw_record_preserved(registry):
    ex = deepcopy(BY_ID["EX03_NAT_DOSE_REDUCTION"])
    ex["input"] = "Unrelated routine dental cleaning; no PDAC management information."
    inp, _ = fixture([ex], scopes={ex["id"]: "NO"})
    result = run_construction(inp, registry=registry)
    assert len(result["discovery"]) == len(result["source_inventory"]) == 1
    assert result["environment_exclusions"][0]["raw_event_preserved"]
    assert not result["opportunities"]
    assert result["model_inputs"]["domain-projection"]["events"] == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("patient_id", "SYNTHETIC-X"),
        ("domain_id", "D2"),
        ("storage_path", "private/example"),
        ("schema_sha256", "a" * 64),
    ],
)
def test_model_cannot_output_runtime_metadata(field, value):
    row = deepcopy(EXAMPLES[0]["output"])
    row[field] = value
    with pytest.raises(ValueError):
        CPNormalization.model_validate(row)


def test_local_revision_identity_is_parent_not_mutable_classification():
    first = deepcopy(EXAMPLES[0]["output"])
    second = deepcopy(first)
    second["primary_question_id"] = "DQ04"
    initial = recorded("domain-projection", [first])
    sha = hashlib.sha256(initial.response_text.encode()).hexdigest()
    revised = recorded(
        "domain-projection",
        [second],
        replaces_response_sha256=sha,
        target_handles=[first["candidate_handle"]],
    )
    rows, journal, issues = read_stage(
        [initial, revised], "domain-projection", normalization=True
    )
    assert rows == [second] and not issues and len(journal) == 2
    rows, _, issues = read_stage(
        [recorded("domain-projection", [first, second])],
        "domain-projection",
        normalization=True,
    )
    assert not rows and issues


def test_new_contract_snapshots_and_legacy_contract_separation(registry):
    from scripts.cohort_construction.p2_checkpoint_harness.generate_episode_v12_contracts import (
        contracts,
    )

    root = (
        Path(__file__).resolve().parents[2]
        / "pancreatic_agent/episode_construction/schemas/v1.2.1"
    )
    for name, schema in contracts().items():
        assert json.loads((root / name).read_text()) == schema
    assert CPNormalization.model_json_schema() == json.loads(
        (PACKAGE / "cp_normalization_output.schema.json").read_text()
    )
    assert not {"clinical_phase", "decision_domain"} & set(
        CPAdjudicationV12.model_json_schema()["properties"]
    )
    inp, _ = fixture([EXAMPLES[0]])
    result = run_construction(inp, registry=registry)
    assert result["schema_version"] == "1.2.0" and len(STAGES) == 8
    assert result["model_inputs"]["transition"] == {"optional_analysis": "DISABLED"}
    assert result["model_inputs"]["temporal-eligibility"]["candidates"][0][
        "evidence_summary"
    ]
    for stage, payload in result["model_inputs"].items():
        assert_model_surface(payload)
        assert "profile_sha256" not in canonical(payload)
    prompt, receipt = StageSkills(registry).load("domain-projection")
    assert (
        "split_proposal" in prompt
        and receipt["prompt_sha256"] == hashlib.sha256(prompt.encode()).hexdigest()
    )
    from pancreatic_agent.episode_construction.registry import RuleRegistry

    with pytest.raises(ValueError, match="protocol mismatch"):
        run_construction(inp, registry=RuleRegistry(verify_source=False))


def make_case(tmp_path, observations, *, examples=None, **kw):
    from pancreatic_agent.episode_construction.live import LiveCase
    from pancreatic_agent.sequential.model_gateway import (
        UnifiedModelGateway,
        StaticProviderAdapter,
    )
    from pancreatic_agent.sequential.persistence import (
        RunRepository,
        ArtifactRepository,
    )

    inp, _ = fixture(examples or [EXAMPLES[0]])
    repository = RunRepository(
        tmp_path / "calls.sqlite3", ArtifactRepository(tmp_path / "artifacts")
    )
    gateway = UnifiedModelGateway(
        StaticProviderAdapter(observations), repository=repository, max_attempts=1
    )
    case = LiveCase(
        alias=ALIAS,
        sources=inp.sources,
        ingress={"synthetic": True},
        root=Path(__file__).resolve().parents[2],
        out=tmp_path / "case",
        repository=repository,
        gateway=gateway,
        model="synthetic-test",
        protocol="1.2",
        data_origin="SYNTHETIC",
        **kw,
    )
    return case


def live_discovery(response, binding):
    rows = [
        {**row, "statement": row["citations"][0]["quote"]}
        for row in json.loads(response.response_text)
    ]
    events = bind_discovery(
        [DiscoveryStatementV12.model_validate(row) for row in rows], binding, [],
    )
    return recorded("discovery", rows), events


def wire_unit(row, **updates):
    unit = {
        key: row[key] for key in NormalizedUnitV12.model_fields if key in row and row[key] is not None
    }
    unit.update(updates)
    return unit


def observation(items):
    from pancreatic_agent.sequential.model_gateway import ProviderObservation
    from pancreatic_agent.contracts.pdac_v21.common import Usage

    return ProviderObservation(
        status="SUCCESS",
        raw_content=canonical({"final": {"items": items}}),
        usage=Usage(
            status="REPORTED", prompt_tokens=20, completion_tokens=10, total_tokens=30
        ),
    )


@pytest.mark.parametrize("pause_and_resume", [False, True], ids=["continuous", "stage-resume"])
def test_live_wire_contract_seven_requests_and_optional_transition(tmp_path, pause_and_resume):
    """EP12-PILOT-001 covers a stop and resume across separate ledger sessions."""
    from pancreatic_agent.episode_construction.live import usage_totals

    discovery = {
        "statement": EXAMPLES[0]["input"],
        "citations": [{"source_handle": "S0001", "quote": EXAMPLES[0]["input"]}],
        "event_kind": "REASSESSMENT",
        "scope": "YES",
        "reason": "Synthetic source statement",
    }
    norm = {"candidate_handle": "E0001", "units": [
        wire_unit(EXAMPLES[0]["output"], evidence_refs=["E0001-Q0001"])
    ]}
    cp = adjudication({"candidate_handle": "C0001"})
    cp["opportunity_test"] = {"opportunity_existence": "EXISTS"}
    life = dict(
        candidate_handle="C0001",
        semantic_disposition="START",
        boundary_basis="GOAL_ACTIVATED",
        candidate_relationships=["C0001"],
        citations=discovery["citations"],
        reason="Explicit synthetic attempt",
    )
    observations = [
        observation([{"observation": "Synthetic inventory"}]),
        observation([discovery]),
        observation([norm]),
        observation([cp]),
        observation([life]),
        observation([]),
        observation([]),
    ]
    if pause_and_resume:
        case_dir = tmp_path / "case"
        case = make_case(tmp_path, observations[:2])
        try:
            paused = case.run(stop_after="discovery")
            assert [r["stage"] for r in paused["live_stage_receipts"]] == [
                "source-inventory", "discovery",
            ]
            assert usage_totals(case.repository, case.run_id)["supplier_requests"] == 2
            assert paused["source_coverage"]["fully_presented_sources"] == 1
            assert paused["discovery"][0]["semantic"]["statement"] == discovery["statement"]
            assert not (case_dir / "result.json").exists()
            discovery_result = (case_dir / "discovery_result.json").read_bytes()
            discovery_task = (case_dir / "tasks/discovery-001.json").read_bytes()
        finally:
            case.harness.close()
            case.repository.close()

        resumed = make_case(tmp_path, observations[2:5], resume=True)
        try:
            lifecycle = resumed.run(stop_after="episode-lifecycle")
            assert resumed.run_id == case.run_id
            assert usage_totals(resumed.repository, resumed.run_id)["supplier_requests"] == 5
            assert lifecycle["live_stage_receipts"][-1]["stage"] == "episode-lifecycle"
            assert lifecycle["discovery"] == paused["discovery"]
            assert len(lifecycle["episode_membership"]) == 1
            assert (case_dir / "discovery_result.json").read_bytes() == discovery_result
            assert (case_dir / "tasks/discovery-001.json").read_bytes() == discovery_task
        finally:
            resumed.harness.close()
            resumed.repository.close()
        case = make_case(tmp_path, observations[5:], resume=True)
    else:
        case = make_case(tmp_path, observations)
    result = case.run()
    assert usage_totals(case.repository)["supplier_requests"] == 7
    assert len(result["episode_membership"]) == 1
    assert (
        next(r for r in result["live_stage_receipts"] if r["stage"] == "transition")[
            "real_requests"
        ]
        == 0
    )
    requests = [
        json.loads(p.read_text())
        for p in (tmp_path / "case/requests").glob("*.request.json")
    ]
    normal_request = next(r for r in requests if r["stage"] == "domain-projection")[
        "request"
    ]
    assert normal_request["output_contract"] == "EPISODE12_DOMAIN_PROJECTION"
    task = next(
        json.loads(m["content"])
        for m in normal_request["messages"]
        if m.get("content", "").startswith('{"clinical_reference":')
    )
    assert task["item_schema"] == CPNormalizationV12.model_json_schema()
    assert task["input"]["events"][0]["candidate_handle"] == "E0001"
    assert task["input"]["events"][0]["evidence"][0]["evidence_ref"] == "E0001-Q0001"
    assert all(
        "default_current_study_role" not in q
        for q in task["clinical_reference"]["questions"]
    )
    body = StageSkills(case.registry).load("domain-projection")[0]
    assert any(body in m.get("content", "") for m in normal_request["messages"])
    for r in requests:
        assert "patient_id" not in canonical(r["request"]["messages"])
        assert "profile_sha256" not in canonical(r["request"]["messages"])
    for stage in ("temporal-eligibility", "research-material-projection"):
        r = next(r for r in requests if r["stage"] == stage)
        task = next(
            json.loads(m["content"])
            for m in r["request"]["messages"]
            if m.get("content", "").startswith('{"clinical_reference":')
        )
        candidate = task["input"]["candidates"][0]
        assert candidate["evidence_summary"]
        assert not {"action_space_status", "reasonable_actions"} & candidate["opportunity_test"].keys()
    original = (tmp_path / "case/tasks/domain-projection-001.json").read_bytes()
    assert case.task(
        "domain-projection",
        "001",
        result["model_inputs"]["domain-projection"]
        if "model_inputs" in result
        else case.result["model_inputs"]["domain-projection"],
    )
    assert usage_totals(case.repository)["supplier_requests"] == 7
    assert (tmp_path / "case/tasks/domain-projection-001.json").read_bytes() == original
    case.repository.close()
    # Reconcile the actual synthetic requests, configs and Skill session receipts.
    import shutil
    from scripts.cohort_construction.p2_checkpoint_harness.audit_episode_live import (
        audit,
    )

    audit_root = tmp_path / "audit-input"
    audit_root.mkdir(mode=0o700)
    shutil.copytree(case.out, audit_root / ALIAS)
    shutil.copyfile(tmp_path / "calls.sqlite3", audit_root / "runs.sqlite3")
    (audit_root / "pilot_plan.json").write_text(
        canonical(
            {
                "cases": [{"patient_alias": ALIAS, "discovery_batches": 1}],
                "ceilings": {"per_case_reported_tokens": 500000},
            }
        )
    )
    (audit_root / ALIAS / "sources.json").write_text(
        canonical([s.model_dump(mode="json") for s in case.sources])
    )
    (audit_root / ALIAS / "ingress_receipt.json").write_text(
        canonical({"redaction_idempotence": True, "changed_bodies": 0})
    )
    summary = audit(audit_root, tmp_path / "audit-output")
    assert summary["integrity_checks"] == "PASS" and summary["model_invocations"] == 7
    assert summary["real_model_calls"] == 0
    calls = json.loads((tmp_path / "audit-output/calls_audit.json").read_text())
    assert all(c["skill"]["loaded_and_injected_in_actual_request"] for c in calls)
    assert all(c["skill"]["name"].startswith("episode-protocol-v12-") for c in calls)


def test_live_normalization_repair_preserves_valid_siblings_and_batch_permissions(
    tmp_path,
):
    examples = [
        BY_ID["EX01_BASELINE_RESECTABILITY"],
        BY_ID["EX05_POST_NAT_SURGERY_DECISION"],
    ]
    case = make_case(tmp_path, [], examples=examples)
    inp, rows = fixture(examples)
    from pancreatic_agent.episode_construction.live import SourceTools, usage_totals

    case.source_tools = SourceTools(case.binding)
    response, bound_events = live_discovery(inp.responses[0], case.binding)
    case.responses = [response]
    case.rebuild()
    events = case.result["model_inputs"]["domain-projection"]["events"]
    public = {h: case.handles[h] for h in case.handles}
    by_quote = {example["input"]: example["output"] for example in examples}
    catalog = NormalizationEvidence(bound_events, case.binding)
    by_parent = {
        event.candidate_handle: {
            "candidate_handle": event.candidate_handle,
            "units": [wire_unit(by_quote[event.anchors[0].exact_quote],
                       evidence_refs=list(catalog.refs(event.candidate_handle)))],
        }
        for event in bound_events
    }
    first = deepcopy(by_parent[events[0]["candidate_handle"]])
    second = deepcopy(by_parent[events[1]["candidate_handle"]])
    first["candidate_handle"] = public[first["candidate_handle"]]
    second["candidate_handle"] = public[second["candidate_handle"]]
    bad = deepcopy(second)
    bad["units"][0]["evidence_refs"] = first["units"][0]["evidence_refs"]
    # Repair tries to rewrite the valid sibling before fixing the rejected parent.
    changed = deepcopy(first)
    changed["units"][0]["primary_question_id"] = "DQ04"
    case.gateway.adapter.observations.extend(
        [observation([first, bad]), observation([changed, second])]
    )
    result = case.task("domain-projection", "001", {"events": events})
    assert (
        len(result) == 2
        and result[0]["units"][0]["primary_question_id"] == first["units"][0]["primary_question_id"]
    )
    assert any("REPAIR_CANNOT_REPLACE_VALID_SIBLING" in r["code"] for r in case.invalid)
    # An otherwise valid discovered parent outside the current unit is rejected.
    case.task_parent_handles = {events[0]["candidate_handle"]}
    with pytest.raises(BindingError, match="CURRENT_REQUEST"):
        case.validate_item(
            "domain-projection", by_parent[events[1]["candidate_handle"]]
        )
    assert usage_totals(case.repository)["supplier_requests"] == 2
    case.harness.close()
    case.repository.close()


def test_live_quote_binding_is_parent_scoped_and_persisted(tmp_path):
    case = make_case(tmp_path, [])
    inp, _ = fixture([EXAMPLES[0]])
    response, bound_events = live_discovery(inp.responses[0], case.binding)
    case.responses = [response]
    case.rebuild()
    events = case.result["model_inputs"]["domain-projection"]["events"]
    case.task_parent_handles = {events[0]["candidate_handle"]}
    case.normalization_catalog = NormalizationEvidence(bound_events, case.binding)
    ref = case.bind_candidate_quote("E0001", "S0001", "pancreas-protocol CT")
    assert ref["evidence_ref"] == "E0001-Q0002"
    assert case.bind_candidate_quote("E0001", "S0001", "pancreas-protocol CT") == ref
    assert len(case.normalization_evidence[events[0]["candidate_handle"]]) == 1
    from scripts.cohort_construction.p2_checkpoint_harness.tools import ToolError

    with pytest.raises(ToolError):
        case.bind_candidate_quote("E9999", "S0001", "CT")
    with pytest.raises(ToolError):
        case.bind_candidate_quote("E0001", "S0001", "Not present")
    case.harness.close()
    case.repository.close()


def test_live_v12_quarantine_prevents_any_new_run_or_files(tmp_path, monkeypatch):
    from pancreatic_agent.episode_construction import live
    from pancreatic_agent.sequential.persistence import ModelInvocationUnresolved

    case = make_case(tmp_path, [])
    before = case.repository.connection.execute("SELECT count(*) FROM runs").fetchone()[
        0
    ]
    monkeypatch.setattr(
        live, "usage_totals", lambda *a, **kw: {"unknown_usage_invocations": 1}
    )
    with pytest.raises(ModelInvocationUnresolved, match="NO_REPLACEMENT_RUN"):
        live.LiveCase(
            alias=ALIAS,
            sources=case.sources,
            ingress={},
            root=case.root,
            out=tmp_path / "replacement",
            repository=case.repository,
            gateway=case.gateway,
            model="synthetic-test",
            protocol="1.2",
            data_origin="SYNTHETIC",
        )
    assert not (tmp_path / "replacement").exists()
    assert (
        before
        == case.repository.connection.execute("SELECT count(*) FROM runs").fetchone()[0]
    )
    case.harness.close()
    case.repository.close()


def test_live_split_quote_tool_interruption_resumes_without_new_requests(tmp_path):
    from pancreatic_agent.episode_construction.live import LiveCase, usage_totals
    from pancreatic_agent.sequential.model_gateway import ProviderObservation
    from pancreatic_agent.contracts.pdac_v21.common import Usage

    example = BY_ID["EX06_TOXICITY_AND_CURATIVE_EXIT"]
    base = deepcopy(example)
    base["supplied_evidence_handles"] = base["supplied_evidence_handles"][:1]
    base["output"].pop("split_proposal")
    base["output"]["unitization_recommendation"] = "ONE_CANDIDATE"
    quotes = [
        "Severe NAT toxicity is recorded",
        "a separate explicit MDT decision abandons curative-intent surgery due to irreversible fitness limitation.",
    ]
    tool_calls = {
        "tool_calls": [
            {
                "name": "bind_candidate_quote",
                "arguments": {
                    "candidate_handle": "E0001",
                    "source_handle": "S0001",
                    "quote": q,
                },
            }
            for q in quotes
        ]
    }
    mapping = dict(zip(example["supplied_evidence_handles"], ["E0001-Q0002", "E0001-Q0003"]))
    output = {"candidate_handle": "E0001", "units": [
        wire_unit(example["output"], primary_question_id=component["primary_question_id"],
                  evidence_refs=[mapping[ref] for ref in component["evidence_refs"]])
        for component in example["output"]["split_proposal"]["components"]
    ]}
    tool_observation = ProviderObservation(
        status="SUCCESS",
        raw_content=canonical(tool_calls),
        usage=Usage(
            status="REPORTED", prompt_tokens=20, completion_tokens=10, total_tokens=30
        ),
    )
    case = make_case(
        tmp_path, [tool_observation, observation([output])], examples=[base]
    )
    inp, _ = fixture([base])
    discovery_response, _ = live_discovery(inp.responses[0], case.binding)
    case.responses = [discovery_response]
    case.rebuild()
    payload = case.result["model_inputs"]["domain-projection"]
    original = case.transport.complete

    def interrupt(*args, **kwargs):
        result = original(*args, **kwargs)
        if usage_totals(case.repository)["supplier_requests"] == 2:
            raise RuntimeError("SYNTHETIC_INTERRUPTION_AFTER_PERSISTED_RESPONSE")
        return result

    case.transport.complete = interrupt
    with pytest.raises(RuntimeError, match="SYNTHETIC_INTERRUPTION"):
        case.task("domain-projection", "001", payload)
    persisted = {
        p.name: p.read_bytes() for p in (case.out / "requests").glob("*.result.json")
    }
    case.harness.close()
    resumed = LiveCase(
        alias=ALIAS,
        sources=case.sources,
        ingress=case.ingress,
        root=case.root,
        out=case.out,
        repository=case.repository,
        gateway=case.gateway,
        model=case.model,
        resume=True,
        protocol="1.2",
        data_origin="SYNTHETIC",
    )
    resumed.responses = [discovery_response]
    resumed.rebuild()
    items = resumed.task(
        "domain-projection", "001", resumed.result["model_inputs"]["domain-projection"]
    )
    resumed.record("domain-projection", items)
    children = resumed.result["opportunities"]
    assert len({c["candidate_handle"] for c in children}) == 2
    assert {c["anchors"][0]["exact_quote"] for c in children} == set(quotes)
    assert all(len(c["anchors"]) == 1 for c in children)
    assert usage_totals(case.repository)["supplier_requests"] == 2
    assert {
        p.name: p.read_bytes() for p in (case.out / "requests").glob("*.result.json")
    } == persisted
    resumed.harness.close()
    case.repository.close()


@pytest.mark.parametrize("changed", ["source", "patient", "contract", "purpose"])
def test_v12_authorization_keeps_source_identity_contract_and_release_gates(
    tmp_path, changed
):
    import time
    from pancreatic_agent.sequential.persistence import BindingMismatch

    case = make_case(tmp_path, [])
    with pytest.raises(BindingMismatch):
        case.repository.check_release_scope(
            case.context,
            "formal-episode",
            [],
            case.model,
            case.gateway.provider_profile,
        )
    if changed == "source":
        with pytest.raises(BindingMismatch, match="SCOPE_CHANGED"):
            case.gateway.start_source_construction(
                case.context,
                [{**case.scope[0], "body_sha256": "0" * 64}],
                case.model,
                ["EPISODE12_DISCOVERY"],
                case.config_hash,
                resume=True,
            )
    else:
        scope = (
            [{**case.scope[0], "patient_alias": "DIFFERENT_SYNTHETIC"}]
            if changed == "patient"
            else case.scope
        )
        context = (
            case.context.model_copy(update={"purpose": "D_eval"})
            if changed == "purpose"
            else case.context
        )
        contracts = (
            ["UNAUTHORIZED_DISCOVERY"]
            if changed == "contract"
            else ["EPISODE12_DISCOVERY"]
        )
        with pytest.raises(
            BindingMismatch, match="INVALID_SOURCE_CONSTRUCTION_AUTHORIZATION"
        ):
            case.repository.grant_source_construction_run(
                context,
                sources=scope,
                model=case.model,
                output_contracts=contracts,
                expires_at=time.time() + 300,
                authorized_by="SYNTHETIC",
                provider_profile=case.gateway.provider_profile,
                config_hash=case.config_hash,
            )
    assert (
        case.repository.connection.execute(
            "SELECT count(*) FROM model_invocations"
        ).fetchone()[0]
        == 0
    )
    case.harness.close()
    case.repository.close()
