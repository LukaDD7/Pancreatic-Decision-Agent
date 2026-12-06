"""Independent fixtures for the SCALE-01 continuation. No clinical files are used."""

import asyncio
import json
import stat
import time
from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from pancreatic_agent.contracts.pdac_v21.common import Usage
from pancreatic_agent.episode_construction.binding import (
    BindingError,
    SourceBinding,
    assert_model_surface,
)
from pancreatic_agent.episode_construction.budget import EpisodeBudget
from pancreatic_agent.episode_construction.live import (
    EpisodePilotAuthorization,
    LiveCase,
    SourceTools,
    translate,
)
from pancreatic_agent.episode_construction.pipeline import bind_discovery
from pancreatic_agent.episode_construction.registry import REPO_ROOT
from pancreatic_agent.episode_construction.runtime import (
    SourceRecord,
    canonical,
    digest,
    identity,
)
from pancreatic_agent.episode_construction.semantic import (
    Citation,
    DiscoveryStatementV12,
)
from pancreatic_agent.sequential.model_gateway import (
    ProviderObservation,
    StaticProviderAdapter,
    UnifiedModelGateway,
)
from pancreatic_agent.sequential.persistence import ArtifactRepository, RunRepository
from scripts.cohort_construction.p2_checkpoint_harness import create_overlay as overlay
from scripts.cohort_construction.p2_checkpoint_harness import (
    run_episode_continuation as runner,
)
from scripts.cohort_construction.p2_checkpoint_harness.episode_overlay_preflight import (
    ALIAS,
    OVERLAY_DIRECTORY,
    RUN_ID,
    PreflightError,
    sha_file,
    verify_historical_files,
)


def source_record(index, text, source_type="文书"):
    return SourceRecord(
        patient_id=ALIAS, source_id=canonical([f"fixture-{index}", "1"]), source_version="1",
        text=text, text_sha256=sha256(text.encode()).hexdigest(), source_channel="ORIGINAL",
        clinical_source_type=source_type, authorized=True, authorization_basis="FIXTURE",
    )


@pytest.fixture
def history_and_draft(tmp_path, monkeypatch):
    evidence_specs = {
        "E0003": ("Synthetic pathology report", "DIAGNOSTIC_EVIDENCE", "POSTOPERATIVE"),
        "E0022": ("Synthetic summary of the pathology", "DIAGNOSTIC_EVIDENCE", "POSTOPERATIVE"),
        "E0028": ("Synthetic initial surgical intent", "MANAGEMENT_INTENT", "PREOPERATIVE"),
        "E0033": ("Synthetic venous procedure performed", "EXECUTION", "INTRAOPERATIVE"),
        "E0047": ("Synthetic formal surgical decision", "ACTUAL_DECISION", "PREOPERATIVE"),
        "E0082": ("Synthetic signed acceptance", "PATIENT_PREFERENCE", "PREOPERATIVE"),
        "E0111": ("Synthetic preoperative decision summary", "ACTUAL_DECISION", "PREOPERATIVE"),
        "E0116": ("Synthetic intraoperative finding", "DIAGNOSTIC_EVIDENCE", "INTRAOPERATIVE"),
    }
    sources = [source_record(i, spec[0]) for i, spec in enumerate(evidence_specs.values(), 1)]
    sources.append(source_record(9, "Synthetic lab", "检验"))
    sources.extend(source_record(i, f"Synthetic evidence {i}") for i in range(10, 36))
    sources.append(source_record(36, "repeat node; synthetic vascular relation; repeat node", "CT"))
    tools = SourceTools(SourceBinding(ALIAS, sources))
    body = sources[35].text
    core_quote, repeated = "synthetic vascular relation", "repeat node"
    original = {
        "citations": [{"source_handle": "S0036", "quote": q} for q in (core_quote, repeated)]
    }
    repair = json.loads(json.dumps(original))
    original_error = {"raw": original, "code": "DEEP-B09"}
    repair_error = {"repair_raw": repair, "code": "DEEP-B09"}
    requests, gateway_results = {}, []
    for kind, item in (("ORIGINAL", original), ("REPAIR", repair)):
        text = canonical({"final": {"items": [item]}})
        result = {
            "raw_content": text, "raw_content_sha256": sha256(text.encode()).hexdigest(),
            "invocation_id": f"fixture-{kind}",
        }
        request = {"stage": "discovery", "unit": "001", "request_sha256": digest(kind)}
        requests[kind] = (request, result)
        gateway_results.append({
            "kind": kind, "request_id": kind, "item_zero_based_index": 0, "item_sha256": digest(item),
            "request_sha256": request["request_sha256"], "invocation_id": result["invocation_id"],
            "raw_response_sha256": result["raw_content_sha256"], "response_artifact": f"{kind}.json",
            "response_file_sha256": digest([kind, "file"]),
        })
    hashes = {"tasks/discovery-001.json": digest([original_error, repair_error])}
    hashes.update({r["response_artifact"]: r["response_file_sha256"] for r in gateway_results})
    bindings = {}
    refs = {}
    remaining_labs = 87
    for number in range(1, 124):
        label = f"E{number:04d}"
        scope, kind, source_no = "YES", "UNKNOWN", 10
        if label in evidence_specs:
            source_no = list(evidence_specs).index(label) + 1
            kind = evidence_specs[label][1]
        elif remaining_labs:
            scope, source_no = "UNCERTAIN", 9
            remaining_labs -= 1
        source_handle = f"S{source_no:04d}"
        citation = Citation(source_handle=tools.public[source_handle], quote=sources[source_no - 1].text)
        event, = bind_discovery([DiscoveryStatementV12(
            statement=f"Synthetic statement {label}", scope=scope, event_kind=kind, citations=[citation],
        )], tools.binding, [])
        bindings[label] = event
        if label in evidence_specs:
            anchor, = event.anchors
            refs[label] = {
                "evidence_id": label, "event_id": event.event_id, "candidate_handle": event.candidate_handle,
                "historical_event_sha256": digest(event), "historical_event_kind": kind, "historical_scope": scope,
                "source": overlay.source_reference(tools, source_handle), "clinical_time_position": evidence_specs[label][2],
                "pi_role": "fixture",
                "anchor_refs": [{
                    "anchor_id": anchor.anchor_id, "coordinate_unit": anchor.coordinate_unit,
                    "start": anchor.start, "end": anchor.end, "quote_sha256": sha256(anchor.exact_quote.encode()).hexdigest(),
                }],
            }
    snapshot = {"discovery": [event.model_dump(mode="json") for event in bindings.values()]}
    evidence_handles = {event.candidate_handle: label for label, event in bindings.items()}
    receipt = {key: digest(key) for key in (*overlay.BASELINE_KEYS, "historical_index_file_sha256")}
    state = SimpleNamespace(
        source_tools=tools, snapshot=snapshot, handles=evidence_handles, requests=requests, hashes=hashes, receipt=receipt,
        tasks={"discovery-001": {"invalid": [original_error, repair_error]}},
        original={("fixture-36", "1"): {"channel": "ORIGINAL", "text": body, "text_sha256": sources[35].text_sha256}},
    )
    citation = Citation(source_handle=tools.public["S0036"], quote=core_quote)
    test_archive = {
        "actor": "PROJECT_PI", "actor_basis": "LEGACY_MISLABEL", "status": "LEGACY_MISLABEL",
        "run_id": RUN_ID, "case_alias": ALIAS,
        "baseline": {key: receipt[key] for key in overlay.BASELINE_KEYS} | {"historical_artifact_manifest_sha256": digest(hashes)},
        "sma": {
            "accepted_core": {
                "basis": "PI_APPROVED_CONDITIONAL_EXACT_BINDING", "source": overlay.source_reference(tools, "S0036"),
                "citation": citation.model_dump(mode="json"), "anchor": tools.binding.bind(citation).model_dump(mode="json"),
                "semantic": {"clinical_statement": core_quote, "event_kind": "DIAGNOSTIC_EVIDENCE", "scope": "YES"},
            },
            "independent_unresolved_citation": {
                "status": "UNRESOLVED_AMBIGUOUS", "chosen_occurrence": None,
                "source_sha256": sources[35].text_sha256, "quote_sha256": sha256(repeated.encode()).hexdigest(),
                "candidate_intervals": [[0, 11], [42, 53]],
            },
            "provenance": {
                "task_file_sha256": hashes["tasks/discovery-001.json"], "task_artifact": "tasks/discovery-001.json",
                "original_failed_binding_sha256": digest(original_error), "failed_repair_binding_sha256": digest(repair_error),
                "gateway_results": gateway_results,
            },
        },
        "preoperative_candidate_cp": {
            "status": "ONE_PI_APPROVED_CANDIDATE_CP",
            "candidate_group_id": identity("pi-candidate-cp", RUN_ID, [bindings[key].event_id for key in overlay.GROUP_IDS]),
            "evidence": [refs[label] for label in overlay.GROUP_IDS],
            "same_surgical_decision_opportunity": ["E0047", "E0111"],
            "earlier_evidence_same_management_trajectory": ["E0028"],
        },
        "consent": {
            "evidence": refs["E0082"], "effective_meaning": "DOCUMENTED_PATIENT_SIDE_ACCEPTANCE_OF_SURGERY_AND_RISKS",
            "speaker_or_signer_identity": "UNVERIFIED", "independent_patient_preference": "NOT_ESTABLISHED",
            "exact_consent_anchor": bindings["E0082"].anchors[0].model_dump(mode="json"),
            "separate_family_request": {
                "evidence_id": "E0047", "event_id": bindings["E0047"].event_id,
                "anchor_id": bindings["E0047"].anchors[0].anchor_id,
            },
        },
        "safeguards": {
            "distinct_intraoperative_evidence": {
                "relationship": "DISTINCT_FINDING_AND_PERFORMED_INTERVENTION",
                "finding": refs["E0116"], "venous_resection_and_reconstruction": refs["E0033"],
            },
            "shared_postoperative_pathology": {
                "relationship": "TWO_DOCUMENTS_OF_ONE_PATHOLOGY_RESULT",
                "direct_pathology_report": refs["E0003"], "clinical_document_reporting_pathology": refs["E0022"],
                "independent_confirmations": 1,
            },
            "lab_only_uncertain": {"evidence": [
                {"evidence_id": label, "event_id": event.event_id}
                for label, event in bindings.items() if event.semantic.scope == "UNCERTAIN"
            ]},
        },
    }
    archive_path = tmp_path / overlay.ARCHIVE_NAME
    archive_path.write_bytes(overlay.json_bytes(test_archive))
    monkeypatch.setattr(overlay, "ARCHIVE_SHA256", sha_file(archive_path))
    return state, bindings, archive_path


def classification(event, label, *, role="SUPPORTING_EVIDENCE_OR_EVENT", phase=None, question="DQ10"):
    return {
        "candidate_handle": event.candidate_handle,
        "units": [{
            "primary_question_id": question, "candidate_role": role, "pathway_relevance": "DIRECT_CURATIVE_RESECTION_PATHWAY",
            "evidence_refs": [label + "-Q0001"], "clinical_phase_id": phase,
        }],
    }


def approval_fixture(file_sha):
    return {
        "decision": "APPROVE_EXACT_OVERLAY_FOR_NORMALIZATION", "run_id": RUN_ID,
        "overlay_file_sha256": file_sha, "pi_identity": "TEST_FIXTURE",
        "approved_at": "2026-12-05T05:00:00Z", "approval_reference": "OFFLINE TEST ONLY",
    }


def test_draft_and_source_binding_preserve_discovery(history_and_draft, tmp_path):
    state, historical, archive_path = history_and_draft
    before = overlay.json_bytes(state.snapshot)
    archive_sha = sha_file(archive_path)
    draft = overlay.build_draft(state, archive_path)
    assert draft["preparation"] == {"actor": "AGENT", "status": "DRAFT_PREPARED"}
    assert draft["sma"]["proposed_core"]["basis"] == "EXACT_UNIQUE_SOURCE_MATCH"
    assert draft["preoperative_candidate_cp"]["status"] == "ONE_CANDIDATE_CP_PROPOSED"
    assert "PROJECT_PI" not in canonical(draft) and "PI_APPROVED" not in canonical(draft)
    path = tmp_path / overlay.DRAFT_NAME
    overlay.write_once(path, overlay.json_bytes(draft))
    overlay.write_once(path, overlay.json_bytes(draft))
    bound = overlay.read_overlay(path, state)
    assert bound.overlay_file_sha256 == sha_file(path)
    assert sha_file(archive_path) == archive_sha
    projected = dict(zip(bound.evidence_ids.values(), bound.events, strict=True))
    for label, event in historical.items():
        assert projected[label].event_id == event.event_id
        assert projected[label].anchors == event.anchors
    core = projected["E0124"].anchors[0]
    assert (core.start, core.end) == (13, 40)
    assert (core.exact_quote, core.source_sha256) == ("synthetic vascular relation", state.source_tools.source("S0036").text_sha256)
    assert projected["E0082"].semantic.event_kind == "UNKNOWN"
    assert historical["E0082"].semantic.event_kind == "PATIENT_PREFERENCE"
    assert overlay.json_bytes(state.snapshot) == before
    unresolved = draft["sma"]["independent_unresolved_citation"]
    assert unresolved["status"] == "UNRESOLVED_AMBIGUOUS" and unresolved["chosen_occurrence"] is None

    guarded = ("E0028", "E0111", "E0082", "E0124", *(row["evidence_id"] for row in draft["safeguards"]["lab_only_uncertain"]["evidence"]))
    for label in guarded:
        with pytest.raises(BindingError, match="EP12-PI-003"):
            bound.validate_classification(classification(projected[label], label, role="POTENTIAL_DECISION_OPPORTUNITY"))
    bound.validate_classification(classification(projected["E0082"], "E0082"))
    with pytest.raises(BindingError, match="documented consent"):
        bound.validate_classification(classification(projected["E0082"], "E0082", role="OUTCOME_OR_BOUNDARY"))
    bound.validate_classification(classification(projected["E0047"], "E0047", role="POTENTIAL_DECISION_OPPORTUNITY", phase="PH07"))
    for label, phase in (("E0116", "PH08"), ("E0033", "PH08"), ("E0003", "PH09"), ("E0022", "PH09")):
        bound.validate_classification(classification(projected[label], label, phase=phase))
        with pytest.raises(BindingError, match="clinical phase"):
            bound.validate_classification(classification(projected[label], label, phase="PH07"))
    assert {ref["evidence_id"] for ref in draft["preoperative_candidate_cp"]["evidence"]} == set(overlay.GROUP_IDS)
    assert len({projected[key].anchors[0].source_id for key in overlay.GROUP_IDS}) == 3
    lead = classification(projected["E0047"], "E0047", role="POTENTIAL_DECISION_OPPORTUNITY", phase="PH07")
    lead["units"].append(lead["units"][0] | {"primary_question_id": "DQ06"})
    with pytest.raises(BindingError, match="one surgical decision opportunity"):
        bound.validate_classification(lead)
    assert draft["safeguards"]["shared_postoperative_pathology"]["independent_confirmations"] == 1
    assert draft["consent"]["separate_family_request"]["event_id"] == historical["E0047"].event_id

    model_events = translate(bound.catalog(state.source_tools.binding).inputs(initial_only=True),
                             state.source_tools.reverse | bound.evidence_ids)
    assert_model_surface(model_events)
    assert all(set(event) == {"candidate_handle", "discovery_statement", "evidence", "source_metadata"} for event in model_events)
    assert all(set(quote) == {"evidence_ref", "source_handle", "quote", "occurrence"}
               for event in model_events for quote in event["evidence"])
    assert draft["preoperative_candidate_cp"]["candidate_group_id"] not in canonical(model_events)


@pytest.mark.parametrize("target", ["core_coordinates", "lymph_occurrence", "evidence_identity", "source_hash"])
def test_independent_binding_refuses_mismatches(history_and_draft, target):
    state, _, archive_path = history_and_draft
    draft = overlay.build_draft(state, archive_path)
    changed = deepcopy(draft)
    if target == "core_coordinates":
        changed["sma"]["proposed_core"]["anchor"]["start"] += 1
    elif target == "lymph_occurrence":
        changed["sma"]["independent_unresolved_citation"]["chosen_occurrence"] = 1
    elif target == "evidence_identity":
        changed["preoperative_candidate_cp"]["evidence"][0]["event_id"] = "different-event"
    else:
        changed["sma"]["proposed_core"]["source"]["source_sha256"] = "0" * 64
    with pytest.raises(PreflightError, match="OVERLAY_"):
        overlay.bind_overlay(state, changed, digest(changed))


def test_pi_receipt_is_separate_exact_and_write_once(tmp_path):
    draft = tmp_path / overlay.DRAFT_NAME
    overlay.write_once(draft, b"synthetic immutable draft")
    file_sha = sha_file(draft)
    receipt_path = tmp_path / runner.APPROVAL_NAME
    record = tmp_path / "synthetic_human_attestation.json"
    with pytest.raises(PreflightError, match="EXPLICIT_PI_APPROVAL_RECEIPT_REQUIRED"):
        overlay.read_approval(receipt_path, file_sha)
    record.write_bytes(overlay.json_bytes(approval_fixture("0" * 64)))
    with pytest.raises(PreflightError, match="PI_APPROVAL_OVERLAY_HASH_MISMATCH"):
        overlay.record_approval(receipt_path, record, file_sha)
    assert not receipt_path.exists()
    record.write_bytes(overlay.json_bytes(approval_fixture(file_sha)))
    overlay.record_approval(receipt_path, record, file_sha)
    overlay.record_approval(receipt_path, record, file_sha)
    assert overlay.read_approval(receipt_path, file_sha) == sha_file(receipt_path)
    record.write_bytes(overlay.json_bytes(approval_fixture(file_sha) | {"approval_reference": "REPLACEMENT"}))
    with pytest.raises(PreflightError, match="IMMUTABLE_FILE_CONFLICT"):
        overlay.record_approval(receipt_path, record, file_sha)


@pytest.mark.parametrize(("condition", "reason"), [
    ("missing", "HISTORICAL_FILE_UNREADABLE"),
    ("changed", "HISTORICAL_FILE_SHA256_MISMATCH"),
    ("dataless", "HISTORICAL_FILE_DATALESS"),
])
def test_unavailable_discovery_007_stops_cli_before_provider(tmp_path, monkeypatch, capsys, condition, reason):
    output = tmp_path / OVERLAY_DIRECTORY
    output.mkdir()
    historical = tmp_path / "history"
    (historical / "tasks").mkdir(parents=True)
    task = historical / "tasks/discovery-007.json"
    if condition == "changed":
        task.write_bytes(b"synthetic changed")
    if condition == "dataless":
        task.touch()
        original_stat = Path.stat
        original_read = Path.read_bytes

        def stat_with_placeholder(path, *args, **kwargs):
            if path == task:
                return SimpleNamespace(st_flags=getattr(stat, "SF_DATALESS", 0x40000000))
            return original_stat(path, *args, **kwargs)

        def reject_placeholder_read(path):
            if path == task:
                pytest.fail("The preflight tried to read a dataless placeholder")
            return original_read(path)

        monkeypatch.setattr(Path, "stat", stat_with_placeholder)
        monkeypatch.setattr(Path, "read_bytes", reject_placeholder_read)

    @contextmanager
    def fake_lock(*args, **kwargs):
        yield tmp_path / "fixture.sqlite3"

    def check_history(*args):
        verify_historical_files(historical, {"tasks/discovery-007.json": digest("expected")})

    def unexpected(*args):
        pytest.fail("A failed read-only preflight reached the provider")

    monkeypatch.setattr(runner, "pilot_lock", fake_lock)
    monkeypatch.setattr(runner, "preflight", check_history)
    monkeypatch.setattr(runner, "local_provider", unexpected)
    assert runner.main(["--review", str(tmp_path), "--execute", "--resume", "--stop-after", runner.STAGE]) == 2
    error = capsys.readouterr().err
    assert reason in error and "tasks/discovery-007.json" in error
    assert not (output / "continuation").exists()


def test_normalization_only_reuses_grant_and_exact_task_input(tmp_path, monkeypatch):
    body = "Synthetic consent text from a fixture."
    source = source_record(1, body)
    budget = EpisodeBudget()
    ledger = tmp_path / "runs.sqlite3"
    repository = RunRepository(ledger, ArtifactRepository(tmp_path / "artifacts"))
    repository.create_run("episode11-20261204-fixture", "FIXTURE-HISTORY", "D_evo", max_model_requests=1)
    ingress = {
        "patient_alias": ALIAS, "delivery_file_sha256": digest("synthetic original"),
        "redaction_idempotence": "PASS", "deidentification": {"resources_imported": 1},
        "new_body_manifest": [{"source_id": source.source_id, "source_version": source.source_version, "body_sha256": source.text_sha256}],
    }
    authorization = EpisodePilotAuthorization(
        "FIXTURE", time.time() + 60, ledger, {ALIAS: ingress["delivery_file_sha256"]},
    )
    adapter = StaticProviderAdapter([ProviderObservation(
        status="SUCCESS", raw_content=canonical({"final": {"items": [{
            "candidate_handle": "E0001",
            "units": [{"primary_question_id": "DQ10", "candidate_role": "SUPPORTING_EVIDENCE_OR_EVENT",
                       "pathway_relevance": "ENABLES_OR_CONSTRAINS_RESECTION_PATHWAY", "evidence_refs": ["E0001-Q0001"]}],
        }]}}), usage=Usage(status="REPORTED", prompt_tokens=20, completion_tokens=10, total_tokens=30),
    )])
    history = tmp_path / "history"
    base = LiveCase(alias=ALIAS, sources=[source], ingress=ingress, root=REPO_ROOT, out=history,
                    repository=repository, gateway=UnifiedModelGateway(adapter, repository=repository, max_attempts=1),
                    model="fixture", protocol="1.2", budget=budget, pilot_authorization=authorization)
    grant_id, scope = repository.current_run_authorization(base.run_id)
    binding = base.source_tools.binding
    event, = bind_discovery([DiscoveryStatementV12(
        statement=body, event_kind="UNKNOWN", scope="YES",
        citations=[Citation(source_handle=base.source_tools.public["S0001"], quote=body)],
    )], binding, [])
    preflight_source = "tasks/discovery-007.json"
    (history / "tasks").mkdir()
    historical_task = history / preflight_source
    historical_task.write_bytes(b"synthetic preserved artifact")
    hashes = {preflight_source: sha_file(historical_task), "run_config.json": sha_file(history / "run_config.json")}
    config = json.loads((history / "run_config.json").read_bytes())
    base.harness.close()
    repository.close()
    state = SimpleNamespace(
        ledger_path=ledger, sources=[source], ingress=ingress, budget=budget, authorization=authorization,
        config=config, source_tools=base.source_tools, grant_id=grant_id, scope=scope, hashes=hashes,
        case=history, requests={}, receipt={
            "config_sha256": base.config_hash, "tasks": {"discovery-007": hashes[preflight_source]},
            "ledger": {"ledger_file_sha256": sha_file(ledger), "settled_http_requests": 0,
                       "case_reported_tokens": 0, "reservations": {"SCALE-02": 500_000}},
        },
    )
    draft = overlay.OverlayBinding(
        digest("private fixture overlay"),
        {"baseline": {"config_sha256": base.config_hash}, "preoperative_candidate_cp": {"candidate_group_id": "local-group"}},
        (event,), {event.candidate_handle: "E0001"}, frozenset({"E0001"}), {},
    )
    runtime = runner.compile_runtime(state, draft, REPO_ROOT, model="fixture", provider_profile=config["provider_profile"])
    monkeypatch.setattr(runner, "RUN_ID", base.run_id)
    monkeypatch.setattr(runner, "RESERVED", set())
    approval_path = tmp_path / OVERLAY_DIRECTORY / runner.APPROVAL_NAME
    with pytest.raises(PreflightError, match="EXPLICIT_PI_APPROVAL_RECEIPT_REQUIRED"):
        runner.run_normalization(state, draft, runtime, approval_path, adapter, "fixture", REPO_ROOT)
    assert adapter.calls == []
    overlay.write_once(approval_path, overlay.json_bytes(overlay.approval_payload(
        approval_fixture(draft.overlay_file_sha256), draft.overlay_file_sha256,
    )))
    result_path = runner.run_normalization(state, draft, runtime, approval_path, adapter, "fixture", REPO_ROOT)
    assert len(adapter.calls) == 1
    request, = adapter.calls
    assert request.output_contract == runner.CONTRACT
    task, = [json.loads(m.content) for m in request.messages if m.role == "user" and m.content.startswith("{")]
    assert digest(task) == runtime.revision["task_inputs"]["001"]["task_input_sha256"]
    assert_model_surface(task)
    assert "local-group" not in canonical(task) and draft.overlay_file_sha256 not in canonical(task)
    result = json.loads(result_path.read_bytes())
    assert result["run_id"] == base.run_id and result["normalization_reported_tokens"] == 30
    assert result["transition_status"] == "DISABLED_OPTIONAL"
    assert len(result["opportunities"]) == 1
    assert result["opportunities"][0]["normalization"]["candidate_role"] == "SUPPORTING_EVIDENCE_OR_EVENT"
    verify_historical_files(history, hashes)

    repository = RunRepository(ledger, ArtifactRepository(tmp_path / "artifacts"))
    try:
        assert repository.current_run_authorization(base.run_id) == (grant_id, scope)
        assert repository.connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 2
        gateway = runner.NormalizationGateway(adapter, repository, state)
        for contract in ("EPISODE12_DISCOVERY", "EPISODE12_CP_ADJUDICATION", "EPISODE12_TRANSITION"):
            wrong_request = request.model_copy(update={"output_contract": contract})
            with pytest.raises(PreflightError, match="REFUSES_NON_NORMALIZATION_REQUEST"):
                gateway.bind_source_request(wrong_request, base.context, base.scope, base.config_hash)
            with pytest.raises(PreflightError, match="REFUSES_NON_NORMALIZATION_REQUEST"):
                asyncio.run(gateway.invoke(wrong_request, base.context))
        assert len(adapter.calls) == 1
    finally:
        repository.close()
