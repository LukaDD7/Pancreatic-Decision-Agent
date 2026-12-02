from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest

from pancreatic_agent.contracts.pdac_v21.common import TaskContract
from pancreatic_agent.contracts.pdac_v21.environment import VerificationStatus
from pancreatic_agent.sequential.contracts import canonical_sha256, load_object
from scripts.cohort_construction.p2_checkpoint_harness.export_research_contract import (
    DELIVERY_FORMAT,
    PACKET_FORMAT,
    MigrationInputError,
    adapt_frozen_run,
    load_delivery_case,
    main,
)
from tests.sequential.synthetic import task

POLICIES = {
    "allowed_source_policy_version": "DRAFT-source-1",
    "visibility_policy_version": "DRAFT-visibility-1",
    "migration_rule_version": "r61-test-1",
    "identity_registry_version": "identity-test-1",
}


def synthetic_case(case_id="SYNTH-01"):
    text = "虚构检查报告"
    source = {
        "source_id": "SOURCE-1",
        "source_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "text": text,
        "clocks": {"report_time": "2026-01-02"},
    }
    packet = {
        "format": PACKET_FORMAT,
        "case_id": case_id,
        "checkpoint_id": "CP-SYNTH-1",
        "episode_id": "EP-SYNTH-1",
        "kind": "AFTER_EVIDENCE_ARRIVAL",
        "management_goal": "虚构根治性切除路径评估",
        "management_question": "虚构新证据后如何管理？",
        "evaluation": {
            "clock": {"value": "2026-01-02", "precision": "date"},
            "scope": "PRIMARY_TASK_PREOPERATIVE_OR_NAT_REASSESSMENT",
            "time_basis": "report_time_as_visibility_proxy",
        },
        "included_sources": [source],
        "action_space": {"allowed_actions": ["SYNTHETIC_ASSESSMENT"]},
        "related_checkpoints": [],
        "not_doctor_release": True,
    }
    packet["content_sha256"] = canonical_sha256(packet)
    episode = {
        "episode_id": "EP-SYNTH-1",
        "goal": "虚构根治性切除路径评估",
        "checkpoint_ids": ["CP-SYNTH-1"],
    }
    manifest = {
        "format": DELIVERY_FORMAT,
        "case_id": case_id,
        "not_doctor_release": True,
        "packets": [{"checkpoint_id": "CP-SYNTH-1", "content_sha256": packet["content_sha256"]}],
        "management_episodes": [episode],
        "input_provenance": {},
    }
    manifest["manifest_sha256"] = canonical_sha256(manifest)
    run = {
        "case_id": case_id,
        "material_manifest": manifest,
        "checkpoint_materials": [packet],
        "created_at": "2026-11-29T00:00:00Z",
        "code_commit": "synthetic-worktree",
        "data_origin": "SYNTHETIC",
    }
    return run


def test_r61_proxy_date_migrates_as_unresolved_without_fabricated_time():
    result = adapt_frozen_run(synthetic_case(), None, POLICIES)
    task = result.tasks[0]
    assert task.time_boundary is None
    assert task.time_boundary_raw == "2026-01-02"
    assert task.time_boundary_precision == "DAY"
    assert task.time_boundary_status == "REVIEW_REQUIRED"
    checkpoint = result.checkpoints[0]
    assert checkpoint.independent_validity == VerificationStatus.NOT_REVIEWED
    assert checkpoint.packet_status == "REVIEW_REQUIRED"
    assert checkpoint.cp_origin == "RESEARCH_OPPORTUNITY"
    assert result.ledgers[0].validation_receipt.status == "PASS"
    assert result.snapshots[0].entries[0].reason_code == "FROZEN_DEVELOPMENT_VISIBILITY_PROJECTION"
    assert "R61_PACKET_MEMBERSHIP_NOT_AVAILABLE_AT_VERIFICATION" in result.snapshots[0].entries[0].availability_basis
    assert result.transitions == ()
    assert result.source_coverage["available_time_verified_versions"] == 0
    assert result.source_coverage["original_source_bundle_independently_re_read"] is False


def test_identical_evidence_sets_share_one_patient_level_ledger():
    run = synthetic_case()
    second = copy.deepcopy(run["checkpoint_materials"][0])
    second["checkpoint_id"] = "CP-SYNTH-2"
    second["content_sha256"] = canonical_sha256({k: v for k, v in second.items() if k != "content_sha256"})
    run["checkpoint_materials"].append(second)
    run["material_manifest"]["packets"].append({"checkpoint_id": "CP-SYNTH-2", "content_sha256": second["content_sha256"]})
    run["material_manifest"]["management_episodes"][0]["checkpoint_ids"].append("CP-SYNTH-2")
    run["material_manifest"]["manifest_sha256"] = canonical_sha256({
        k: v for k, v in run["material_manifest"].items() if k != "manifest_sha256"
    })
    result = adapt_frozen_run(run, None, POLICIES)
    assert len(result.checkpoints) == 2
    assert len(result.ledgers) == 1
    assert len(result.ledgers[0].versions) == 1
    assert len({item.content_sha256 for item in result.snapshots}) == 2


def two_checkpoint_case():
    run = synthetic_case()
    first = run["checkpoint_materials"][0]
    second = copy.deepcopy(first)
    second.update(
        checkpoint_id="CP-SYNTH-2",
        kind="MANAGEMENT_REASSESSMENT",
        management_question="虚构证据到达后是否进入手术流程？",
    )
    second["evaluation"]["clock"] = {"value": "2026-01-03", "precision": "date"}
    new_text = "虚构复查胆红素"
    second["included_sources"] = [*copy.deepcopy(first["included_sources"]), {
        "source_id": "SOURCE-2",
        "source_sha256": hashlib.sha256(new_text.encode()).hexdigest(),
        "text": new_text,
        "clocks": {"report_time": "2026-01-03"},
    }]
    second["global_adjudication"] = {
        "checkpoint_id": "CP-SYNTH-2",
        "disposition": "RETAIN_CP",
        "evolution": "NEW_EVIDENCE_ROUND",
        "comparator_checkpoint_id": "CP-SYNTH-1",
        "evidence_supports": [{"source_id": "SOURCE-2", "quote": new_text}],
    }
    second["content_sha256"] = canonical_sha256({k: v for k, v in second.items() if k != "content_sha256"})
    run["checkpoint_materials"].append(second)
    run["material_manifest"]["packets"].append({"checkpoint_id": "CP-SYNTH-2", "content_sha256": second["content_sha256"]})
    run["material_manifest"]["management_episodes"][0]["checkpoint_ids"].append("CP-SYNTH-2")
    run["material_manifest"]["manifest_sha256"] = canonical_sha256({
        k: v for k, v in run["material_manifest"].items() if k != "manifest_sha256"
    })
    return run


def test_comparator_migration_produces_candidate_delta_across_evolving_subquestions():
    result = adapt_frozen_run(two_checkpoint_case(), None, POLICIES)
    assert len(result.ledgers) == 1
    assert len(result.transitions) == 1
    transition = result.transitions[0]
    assert transition.mechanical_receipt.status == "PASS"
    assert transition.management_question_id.startswith("MQ-PAIR-")
    assert transition.dependency_evidence
    assert transition.analysis_eligibility == "REVIEW_REQUIRED"
    delta = result.delta_results[transition.transition_id]
    assert [item.change_type for item in delta.pending] == ["AVAILABILITY_CHANGED"]
    assert result.checkpoints[1].cp_origin == "DOCUMENTED_MANAGEMENT"


def test_cp_specific_masks_are_processing_copies_not_clinical_revisions():
    run = two_checkpoint_case()
    second = run["checkpoint_materials"][1]
    second["included_sources"][0]["text"] = "虚构检查报告[已遮蔽]"
    second["direct_identifier_deidentification"] = {
        "delivery_clinician_name_supplement": "LENGTH_PRESERVING_LITERAL_REPLACEMENT"}
    second["content_sha256"] = canonical_sha256({k: v for k, v in second.items() if k != "content_sha256"})
    run["material_manifest"]["packets"][1]["content_sha256"] = second["content_sha256"]
    run["material_manifest"]["direct_identifier_deidentification"] = {
        "delivery_clinician_name_supplement": "LENGTH_PRESERVING_LITERAL_REPLACEMENT"}
    run["material_manifest"]["manifest_sha256"] = canonical_sha256({
        k: v for k, v in run["material_manifest"].items() if k != "manifest_sha256"})
    run["delivery_clinician_name_supplement_verified"] = True
    result = adapt_frozen_run(run, None, POLICIES)
    source_versions = [item for item in result.ledgers[0].versions if item.source_anchor.source_id == "SOURCE-1"]
    assert len(source_versions) == 2
    assert len({item.evidence_id for item in source_versions}) == 1
    assert any(item.relations for item in source_versions)
    deltas = [item for value in result.delta_results.values() for item in value.pending]
    assert [item.change_type for item in deltas] == ["AVAILABILITY_CHANGED"]
    assert deltas[0].evidence_id != source_versions[0].evidence_id


def test_unresolved_and_exact_task_boundaries_are_structurally_distinct():
    exact = task()
    assert exact.time_boundary_status == "EXACT"
    unresolved = adapt_frozen_run(synthetic_case(), None, POLICIES).tasks[0]
    restored = load_object(TaskContract, (json.dumps(unresolved.model_dump(mode="json"))).encode())
    assert restored == unresolved
    with pytest.raises(ValueError, match="Unresolved task boundary"):
        TaskContract.model_validate_json(json.dumps({
            **unresolved.model_dump(mode="json"),
            "time_boundary": "2026-01-02T00:00:00Z",
        }), strict=True)


def test_old_hash_or_source_tampering_is_rejected():
    run = synthetic_case()
    run["checkpoint_materials"][0]["management_goal"] = "篡改"
    with pytest.raises(MigrationInputError, match="OLD_CONTENT_HASH_MISMATCH"):
        adapt_frozen_run(run, None, POLICIES)
    run = synthetic_case()
    run["checkpoint_materials"][0]["included_sources"][0]["text"] = "篡改"
    with pytest.raises(MigrationInputError, match="OLD_CONTENT_HASH_MISMATCH"):
        adapt_frozen_run(run, None, POLICIES)


def test_documented_delivery_supplement_uses_separate_coordinate_hash():
    run = synthetic_case()
    packet = run["checkpoint_materials"][0]
    packet["included_sources"][0]["text"] = "虚构医师替换后的检查报告"
    packet["direct_identifier_deidentification"] = {
        "delivery_clinician_name_supplement": "LENGTH_PRESERVING_LITERAL_REPLACEMENT"
    }
    packet["content_sha256"] = canonical_sha256({k: v for k, v in packet.items() if k != "content_sha256"})
    manifest = run["material_manifest"]
    manifest["packets"][0]["content_sha256"] = packet["content_sha256"]
    manifest["manifest_sha256"] = canonical_sha256({k: v for k, v in manifest.items() if k != "manifest_sha256"})
    with pytest.raises(MigrationInputError, match="OLD_SOURCE_HASH_MISMATCH"):
        adapt_frozen_run(run, None, POLICIES)
    run["material_manifest"]["direct_identifier_deidentification"] = {
        "delivery_clinician_name_supplement": "LENGTH_PRESERVING_LITERAL_REPLACEMENT"
    }
    run["material_manifest"]["manifest_sha256"] = canonical_sha256({
        k: v for k, v in run["material_manifest"].items() if k != "manifest_sha256"
    })
    run["delivery_clinician_name_supplement_verified"] = True
    result = adapt_frozen_run(run, None, POLICIES)
    version = result.ledgers[0].versions[0]
    assert version.source_anchor.source_sha256 == hashlib.sha256(
        packet["included_sources"][0]["text"].encode()
    ).hexdigest()
    lineage = result.raw_artifacts["source_lineage.json"]["entries"][0]
    assert lineage["legacy_declared_source_sha256"] == packet["included_sources"][0]["source_sha256"]
    assert lineage["delivery_text_sha256"] == version.source_anchor.source_sha256
    assert result.raw_artifacts["source_lineage.json"]["clinical_delta_created"] is False


def write_delivery(root: Path):
    run = synthetic_case()
    case = root / "SYNTH-01"
    case.mkdir(parents=True)
    (case / "manifest.json").write_text(json.dumps(run["material_manifest"]), encoding="utf-8")
    (case / "CP-SYNTH-1.json").write_text(json.dumps(run["checkpoint_materials"][0]), encoding="utf-8")
    (root / "assembly-receipt.json").write_text(json.dumps({
        "doctor_release": False,
        "candidate_checkpoints": 1,
        "primary_evaluation_checkpoints": 1,
        "cases": [{"case_id": "SYNTH-01"}],
    }), encoding="utf-8")


def test_load_delivery_case_verifies_and_preserves_raw_comparator(tmp_path):
    run = synthetic_case()
    raw = tmp_path / "raw-case-result.json"
    adjudication = {"format": "p2-checkpoint-adjudication-0.4.0", "items": [{
        "checkpoint_id": "CP-SYNTH-1", "disposition": "RETAIN_CP",
        "evolution": "FIRST_VISIBLE", "evidence_supports": [],
    }]}
    raw.write_text(json.dumps({"case_id": "SYNTH-01", "checkpoint_adjudication": adjudication}))
    run["material_manifest"]["input_provenance"] = {
        "case_result": str(raw),
        "case_result_sha256": hashlib.sha256(raw.read_bytes()).hexdigest(),
    }
    delivery = tmp_path / "delivery"
    case = delivery / "SYNTH-01"
    case.mkdir(parents=True)
    manifest = run["material_manifest"]
    manifest["manifest_sha256"] = canonical_sha256({k: v for k, v in manifest.items() if k != "manifest_sha256"})
    (case / "manifest.json").write_text(json.dumps(manifest))
    (case / "CP-SYNTH-1.json").write_text(json.dumps(run["checkpoint_materials"][0]))
    loaded, inputs = load_delivery_case(
        case, created_at="2026-11-29T00:00:00Z", code_commit="test", data_origin="SYNTHETIC")
    assert loaded["checkpoint_adjudication"] == adjudication
    assert loaded["comparator_source_coverage"] == "RAW_CASE_RESULT_VERIFIED"
    assert inputs["raw_case_result"]["status"] == "VERIFIED"
    raw.write_text(json.dumps({"case_id": "SYNTH-01", "checkpoint_adjudication": {"items": []}}))
    with pytest.raises(MigrationInputError, match="RAW_CASE_RESULT_HASH_MISMATCH"):
        load_delivery_case(case, created_at="2026-11-29T00:00:00Z", code_commit="test", data_origin="SYNTHETIC")


def test_cli_writes_new_private_hash_manifest_and_never_overwrites(tmp_path):
    delivery = tmp_path / "delivery"
    write_delivery(delivery)
    output = tmp_path / "export"
    argv = [
        "--delivery-root", str(delivery), "--output-dir", str(output),
        "--created-at", "2026-11-29T00:00:00Z", "--code-commit", "synthetic-worktree",
        "--data-origin", "SYNTHETIC",
    ]
    assert main(argv) == 0
    report = json.loads((output / "migration_report.json").read_text())
    assert report["totals"]["new_checkpoints"] == 1
    assert report["totals"]["doctor_release_count"] == 0
    manifest = json.loads((output / "artifact_manifest.json").read_text())
    for item in manifest["artifacts"]:
        payload = (output / item["path"]).read_bytes()
        assert hashlib.sha256(payload).hexdigest() == item["byte_sha256"]
    assert main(argv) == 2
    assert output.joinpath("migration_report.json").is_file()


def test_cli_missing_input_fails_without_success_output(tmp_path):
    output = tmp_path / "export"
    assert main([
        "--delivery-root", str(tmp_path / "missing"), "--output-dir", str(output),
        "--data-origin", "SYNTHETIC",
    ]) == 2
    assert not output.exists()
