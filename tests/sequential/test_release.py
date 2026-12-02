from __future__ import annotations

import copy

import pytest

from pancreatic_agent.contracts.pdac_v21.environment import (
    PermittedCitation,
    SnapshotDisposition,
)
from pancreatic_agent.sequential.contracts import canonical_sha256, seal
from pancreatic_agent.sequential.replay import object_ref
from scripts.cohort_construction.p2_checkpoint_fhir import (
    packet_from_doctor_bundle,
)
from scripts.cohort_construction.p2_checkpoint_harness.release_adapter import (
    ReleaseAdapterError,
    compile_release,
    review_context_sha256,
    doctor_bundle,
    reviewer_html,
)
from scripts.cohort_construction.p2_checkpoint_packet import (
    build_source_manifest,
    compile_partition,
)
from scripts.cohort_construction.p2_checkpoint_packet.compiler import PLACEHOLDER
from scripts.cohort_construction.p2_checkpoint_harness.stages.evidence_ledger import snapshot_members_sha256
from tests.sequential.helpers import artifact, producer, reseal
from tests.sequential.synthetic import checkpoint, evidence, snapshot, task

HIDDEN = "SYNTHETIC_FUTURE_CONTENT_9f42"
VISIBLE = "可见资料。"
RAW = VISIBLE + HIDDEN
TARGET = {
    "checkpoint_id": "CP-1",
    "decision_task_id": "TASK-1",
    "visibility_policy_version": "draft-visibility-1",
}


def questionnaire():
    resource = {
        "resourceType": "Questionnaire",
        "url": "urn:synthetic:pdac-v21-release",
        "version": "1",
        "status": "active",
        "experimental": True,
        "item": [{
            "linkId": "synthetic-question",
            "type": "text",
            "text": "虚构工程题",
            "required": True,
        }],
    }
    return {
        "canonical": resource["url"],
        "version": resource["version"],
        "sha256": canonical_sha256(resource),
        "frozen": True,
        "resource": resource,
    }


def semantic_audit(compiled):
    return {
        "schema_version": "0.2.0",
        "assessment_id": "SA-SYNTHETIC-INDEPENDENT",
        "compiled_sha256": compiled["compiled_sha256"],
        "target": copy.deepcopy(TARGET),
        "status": "PASS",
        "reviewer_id": "synthetic-independent-auditor",
        "reviewer_type": "human",
        "independence_attested": True,
        "assessed_at": "2026-11-29T00:00:00Z",
        "audit_protocol_version": "synthetic-audit-1",
        "review_scope": {
            "scope_status": "COMPLETE",
            "included_source_ids": ["S-1"],
            "excluded_source_ids": [],
            "scope_basis": "Synthetic independent scope.",
        },
        "decision_time_boundary": {
            "basis": "Synthetic supplied event order; not a program time inference.",
            "precision": "event-order",
            "exact_time_known": False,
            "retrospective_reconstruction": True,
            "uncertainties": [],
        },
        "checks": {name: True for name in (
            "segmentation_semantics_reviewed",
            "permitted_information_scope_reviewed",
            "cross_document_restatements_reviewed",
            "required_source_coverage_reviewed",
            "decision_time_boundary_reviewed",
            "all_segments_explicitly_assessed",
        )},
        "segment_assessments": [{
            "source_id": source["source_id"],
            "start": span["start"],
            "end": span["end"],
            "source_sha256": source["source_sha256"],
            "exact_quote": span["text"],
            "original_disposition": span["disposition"],
            "assessment": "ACCEPT",
            "rationale": "Synthetic explicit acceptance.",
            "issue_codes": [],
        } for source in compiled["sources"] for span in source["segments"]],
        "issue_records": [],
        "source_coverage_assessments": [{
            "source_id": "S-1",
            "disposition": "REVIEWED_INCLUDED",
            "rationale": "Synthetic included source.",
            "availability_basis": "Synthetic event order.",
        }],
        "required_actions": [],
    }


def proposal():
    manifest = build_source_manifest("M-SYNTHETIC", [{
        "source_id": "S-1", "source_version": "1", "text": RAW,
    }])
    return {
        "schema_version": "0.1.0",
        "proposal_id": "P-SYNTHETIC",
        "proposal_version": "1",
        "manifest_id": manifest["manifest_id"],
        "target": copy.deepcopy(TARGET),
        "source_bindings": [{key: source[key] for key in (
            "source_id", "source_version", "sha256",
        )} for source in manifest["sources"]],
        "segments": [
            {"segment_id": "keep", "source_id": "S-1", "disposition": "KEEP",
             "quote_locator": {"exact_quote": VISIBLE}},
            {"segment_id": "mask", "source_id": "S-1", "disposition": "MASK",
             "quote_locator": {"exact_quote": HIDDEN}},
        ],
    }


def inputs():
    task_obj = task()
    cp = checkpoint(task_obj=task_obj)
    version = evidence(text=RAW)
    citation = PermittedCitation(
        citation_id="CIT-E-R-1",
        evidence_version_ref=artifact(
            version.evidence_version_id,
            version.model_dump(mode="json"),
            sha256=version.content_sha256,
        ),
        source_id="S-1",
        source_version="1",
        permitted_text_sha256=__import__("hashlib").sha256((VISIBLE + PLACEHOLDER).encode()).hexdigest(),
        start=0,
        end=len(VISIBLE),
        exact_quote=VISIBLE,
    )
    snap = snapshot(versions=[version])
    entry = snap.entries[0].model_copy(update={
        "permitted_citation_ref": artifact(
            citation.citation_id,
            citation.model_dump(mode="json"),
        ),
    })
    members = snapshot_members_sha256(cp.checkpoint_id, cp.checkpoint_revision, snap.visibility_policy_version, (entry,))
    snap = seal(snap.model_copy(update={"entries": (entry,), "snapshot_sha256": members, "content_sha256": None}))
    return cp, task_obj, snap, citation


def compile_it(**overrides):
    cp, task_obj, snap, citation = inputs()
    values = {
        "checkpoint": cp,
        "task": task_obj,
        "snapshot": snap,
        "exact_sources": [{"source_id": "S-1", "source_version": "1", "text": RAW}],
        "split_proposal": proposal(),
        "semantic_audit": None,
        "questionnaire": questionnaire(),
        "citations": [citation],
        "packet_id": "PACKET-SYNTHETIC",
        "packet_version": "1",
        "producer": producer(),
    }
    plan = values["split_proposal"]
    compiled = compile_partition(build_source_manifest(plan["manifest_id"], values["exact_sources"]), plan)
    values["semantic_audit"] = semantic_audit(compiled)
    values.update(overrides)
    values.setdefault("evidence_versions", [evidence(text=RAW)])
    if "semantic_audit" not in overrides:
        values["semantic_audit"]["release_context_sha256"] = review_context_sha256(
            values["checkpoint"], values["task"], values["snapshot"], values["questionnaire"],
            values.get("purpose", "DOCTOR_REVIEW"))
    return compile_release(**values)


def bound_cp(task, cp, snap):
    cp = reseal(cp, task_ref=object_ref(task))
    cp_ref = object_ref(cp).model_copy(update={"revision_id": cp.checkpoint_revision})
    members = snapshot_members_sha256(cp.checkpoint_id, cp.checkpoint_revision, task.visibility_policy_version, snap.entries)
    return cp, reseal(snap, checkpoint_ref=cp_ref, task_ref=object_ref(task), snapshot_sha256=members)


def formal_endpoint(index, boundary):
    task_obj = task(f"TASK-{index}", boundary=boundary)
    cp = checkpoint(f"CP-{index}", task_obj=task_obj)
    cp, snap = bound_cp(task_obj, reseal(cp, revision_id=cp.checkpoint_revision),
                         reseal(inputs()[2], object_id=f"SNAP-{index}"))
    split = proposal()
    split["target"].update(checkpoint_id=cp.checkpoint_id, decision_task_id=task_obj.task_id)
    manifest = build_source_manifest(split["manifest_id"], [{"source_id": "S-1", "source_version": "1", "text": RAW}])
    audit = semantic_audit(compile_partition(manifest, split))
    audit["target"] = split["target"]
    audit["release_context_sha256"] = review_context_sha256(cp, task_obj, snap, questionnaire(), "MODEL_FORMAL")
    result = compile_it(checkpoint=cp, task=task_obj, snapshot=snap, split_proposal=split, semantic_audit=audit,
                        purpose="MODEL_FORMAL")
    return cp, task_obj, snap, result


def test_release_binds_visible_coordinates_and_roundtrips_doctor_fhir_and_html():
    result = compile_it()
    assert result.release.packet_status == "RELEASED"
    assert result.release.permitted_citations[0].exact_quote == VISIBLE
    assert result.packet["materials"][0]["text"].startswith(VISIBLE)
    assert HIDDEN not in str(result.packet)
    bundle = doctor_bundle(result, episode_id="EP-1")
    restored = packet_from_doctor_bundle(
        bundle,
        expected_packet_sha256=result.packet["packet_sha256"],
    )
    assert restored == result.packet
    html = reviewer_html(result, assignment_id="ASSIGN-SYNTHETIC")
    assert HIDDEN not in html
    assert "ASSIGN-SYNTHETIC" in html


def test_mechanical_partition_cannot_release_without_independent_semantic_audit():
    cp, task_obj, snap, citation = inputs()
    with pytest.raises(ReleaseAdapterError, match="EXISTING_PACKET_COMPILER_REJECTED_RELEASE"):
        compile_release(
            cp, task_obj, snap,
            [{"source_id": "S-1", "source_version": "1", "text": RAW}],
            proposal(), {"status": "PENDING"}, questionnaire(), [citation],
            packet_id="P", packet_version="1", producer=producer(),
        )


def test_snapshot_review_and_source_set_mismatch_block_only_this_release():
    _, _, snap, _ = inputs()
    review_entry = snap.entries[0].model_copy(update={
        "disposition": SnapshotDisposition.REVIEW_REQUIRED,
        "permitted_citation_ref": None,
    })
    review = seal(snap.model_copy(update={"entries": (review_entry,), "content_sha256": None}))
    with pytest.raises(ReleaseAdapterError, match="SNAPSHOT_AVAILABILITY_REVIEW_REQUIRED"):
        compile_it(snapshot=review)
    with pytest.raises(ReleaseAdapterError, match="EXACT_SOURCE_SET_DIFFERS_FROM_PERMITTED_SNAPSHOT"):
        compile_it(exact_sources=[])


def test_original_or_cross_hash_citation_coordinates_are_rejected():
    _, _, snap, citation = inputs()
    stale = citation.model_copy(update={"start": len(VISIBLE), "end": len(RAW), "exact_quote": HIDDEN})

    with pytest.raises(ReleaseAdapterError, match="PERMITTED_CITATION_BINDING_MISMATCH"):
        compile_it(citations=[stale])
    rebound = citation.model_copy(update={"start": 1, "end": len(VISIBLE)})
    entry = snap.entries[0].model_copy(update={
        "permitted_citation_ref": artifact(rebound.citation_id, rebound.model_dump(mode="json")),
    })
    changed_snapshot = seal(snap.model_copy(update={"entries": (entry,), "content_sha256": None}))
    with pytest.raises(ReleaseAdapterError, match="CITATION_VISIBLE_COORDINATES_MISMATCH"):
        compile_it(snapshot=changed_snapshot, citations=[rebound])
