from __future__ import annotations

import hashlib

from pancreatic_agent.contracts.pdac_v21.common import (
    FreezeStatus,
    NextStep,
    TaskContract,
)
from pancreatic_agent.contracts.pdac_v21.environment import (
    AcquisitionStatus,
    AssertionState,
    CheckpointRecord,
    CheckpointTransition,
    ComparabilityAssessment,
    EvidenceSnapshot,
    EvidenceSnapshotEntry,
    EvidenceTime,
    EvidenceVersion,
    ProcessingStatus,
    SnapshotDisposition,
    SourceAnchor,
    SourceMatchStatus,
    TimePrecision,
    TimeRole,
    VerificationStatus,
)
from pancreatic_agent.sequential.contracts import canonical_sha256
from tests.sequential.helpers import ZERO_HASH, artifact, make_object


def task(task_id="TASK-1", question="Q-SAME", boundary="2026-01-02T00:00:00Z"):
    return make_object(TaskContract, task_id, task_id=task_id, task_version="1",
        management_goal="synthetic-goal", management_question_id=question,
        assessment_purpose="synthetic", task_next_key_step=NextStep(status="UNDETERMINED", description=None,
            provider_ref=None, evidence_refs=()), time_boundary=boundary, guideline_id=None,
        guideline_version=None, guideline_sha256=None, allowed_source_policy_version="draft-source-1",
        visibility_policy_version="draft-visibility-1", task_scope="PRIMARY", freeze_status=FreezeStatus.DRAFT)


def evidence(evidence_id="E-R", version_id="E-R-1", text="R1", *, available="2026-01-02T00:00:00Z",
             source_id="S-1", status=VerificationStatus.VALID, relations=(), assertion=AssertionState.POSITIVE,
             acquisition=AcquisitionStatus.OBTAINED):
    anchor = SourceAnchor(anchor_id="A-" + version_id, source_id=source_id, source_version="1",
        source_sha256=hashlib.sha256(text.encode()).hexdigest(), coordinate_unit="UNICODE_CODEPOINT",
        start=0, end=len(text), field_path=None, exact_quote=text)
    clock = EvidenceTime(role=TimeRole.AVAILABLE, value=available, precision=TimePrecision.SECOND,
        source_anchor_ref=artifact("TIME-" + version_id), status=status, basis="synthetic explicit available time",
        supporting_anchor_refs=(artifact("TIME-" + version_id),), conflicting_anchor_refs=())
    return make_object(EvidenceVersion, version_id, patient_id="P", evidence_id=evidence_id,
        evidence_version_id=version_id, clinical_object_id="O-R", source_anchor=anchor, times=(clock,),
        assertion_state=AssertionState(assertion), assertion_scope=None, acquisition_status=AcquisitionStatus(acquisition),
        processing_status=ProcessingStatus.RECOGNIZED, source_match_status=SourceMatchStatus.EXACT,
        source_level="PRIMARY_REPORT", relations=relations, source_binding_status=VerificationStatus.SOURCE_SUPPORTED,
        availability_status=status, independent_evidence_review_ref=None)


def checkpoint(cp_id="CP-1", task_obj=None, *, boundary="2026-01-02T00:00:00Z", valid=VerificationStatus.VALID):
    task_obj = task_obj or task(boundary=boundary)
    return make_object(CheckpointRecord, cp_id, patient_id="P", checkpoint_id=cp_id,
        checkpoint_revision="1", episode_id="EP-1", task_ref=artifact(task_obj.object_id,
            revision_id=task_obj.revision_id, sha256=task_obj.content_sha256),
        historical_event_status=VerificationStatus.SOURCE_SUPPORTED,
        cp_origin="RESEARCH_OPPORTUNITY", opportunity_type="AFTER_EVIDENCE_ARRIVAL",
        mechanical_status="PASS", independent_validity=valid, packet_status="RELEASED",
        evaluation_scope="PRIMARY", evaluation_scope_basis="synthetic independently supplied scope",
        management_event_refs=(), source_anchor_refs=(artifact("ANCHOR-" + cp_id),),
        candidate_graph_ref=None, evidence_snapshot_ref=None, packet_ref=artifact("PACKET-" + cp_id), migration_refs=())


def snapshot(snapshot_id="SNAP-1", cp=None, versions=(), dispositions=None):
    cp = cp or checkpoint()
    entries = []
    for index, version in enumerate(versions):
        disposition = (dispositions or {}).get(version.evidence_version_id, SnapshotDisposition.INCLUDED)
        entries.append(EvidenceSnapshotEntry(evidence_version_ref=artifact(version.evidence_version_id,
            version.model_dump(mode="json"), sha256=version.content_sha256), disposition=disposition,
            reason_code="SYNTHETIC", permitted_citation_ref=artifact("CIT-" + version.evidence_version_id)
            if disposition == SnapshotDisposition.INCLUDED else None, availability_basis="synthetic"))
    body = {"cp": cp.content_sha256, "entries": [entry.model_dump(mode="json") for entry in entries]}
    digest = canonical_sha256(body)
    return make_object(EvidenceSnapshot, snapshot_id, patient_id="P",
        checkpoint_ref=artifact(cp.checkpoint_id, cp.model_dump(mode="json"), sha256=cp.content_sha256,
                                revision_id=cp.checkpoint_revision),
        task_ref=cp.task_ref, visibility_policy_version="draft-visibility-1", entries=tuple(entries),
        snapshot_sha256=digest)


def transition(before, after, before_cp=None, after_cp=None, eligible="ELIGIBLE"):
    before_cp = before_cp or checkpoint("CP-1")
    after_cp = after_cp or checkpoint("CP-2")
    from_ref = artifact(before_cp.checkpoint_id, revision_id=before_cp.revision_id, sha256=before_cp.content_sha256)
    to_ref = artifact(after_cp.checkpoint_id, revision_id=after_cp.revision_id, sha256=after_cp.content_sha256)
    assessment = ComparabilityAssessment(status=VerificationStatus.VALID, reviewer_ref=artifact("REVIEW"),
        basis="synthetic independent review", review_input_sha256=canonical_sha256({
            "from": from_ref.model_dump(mode="json"), "to": to_ref.model_dump(mode="json"),
            "management_question_id": "Q-SAME", "from_snapshot_hash": before.snapshot_sha256,
            "to_snapshot_hash": after.snapshot_sha256}))
    from pancreatic_agent.contracts.pdac_v21.common import ValidationReceipt
    receipt = ValidationReceipt(status="PASS", issues=(), input_sha256=ZERO_HASH, output_sha256=None)
    return make_object(CheckpointTransition, "TRANS-1", patient_id="P", episode_id="EP-1", transition_id="TRANS-1",
        from_checkpoint_ref=from_ref, to_checkpoint_ref=to_ref,
        management_question_id="Q-SAME", relation_type="MANAGEMENT_REASSESSMENT",
        ordering_evidence=(artifact("ORDER"),), dependency_evidence=(), comparability_assessment=assessment,
        mechanical_receipt=receipt, independent_review_ref=artifact("REVIEW"),
        independent_validity=VerificationStatus.VALID, from_snapshot_hash=before.snapshot_sha256,
        to_snapshot_hash=after.snapshot_sha256, analysis_eligibility=eligible)
