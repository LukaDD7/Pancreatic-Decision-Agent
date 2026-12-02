from __future__ import annotations

import hashlib

from pancreatic_agent.contracts.pdac_v21.environment import (
    ChangeOrigin,
    PermittedCitation,
    SnapshotDisposition,
    VerificationStatus,
    VersionRelation,
)
from scripts.cohort_construction.p2_checkpoint_harness.stages.evidence_delta import (
    compile_evidence_delta,
)
from scripts.cohort_construction.p2_checkpoint_harness.stages.evidence_ledger import (
    assess_availability,
    build_evidence_ledger,
    build_evidence_snapshot,
)
from scripts.cohort_construction.p2_checkpoint_harness.stages.transitions import (
    validate_transition,
)
from tests.sequential.helpers import artifact, producer, reseal
from tests.sequential.synthetic import checkpoint, evidence, snapshot, task, transition
from tests.sequential.test_release import formal_endpoint


def citation(version, text):
    return PermittedCitation(citation_id="CIT-" + version.evidence_version_id,
        evidence_version_ref=artifact(version.evidence_version_id, sha256=version.content_sha256),
        source_id=version.source_anchor.source_id, source_version="1",
        permitted_text_sha256=hashlib.sha256(text.encode()).hexdigest(), start=0, end=len(text), exact_quote=text)


def test_reg003_availability_requires_explicit_precision_and_verification():
    value = evidence(available="2026-01-02")
    disposition, reason = assess_availability(value, "2026-01-02T00:00:00Z", policy_version="p", formal=True)
    assert disposition == SnapshotDisposition.REVIEW_REQUIRED
    assert reason == "AVAILABILITY_PRECISION_UNRESOLVED"
    future = evidence(available="2026-01-03T00:00:00Z")
    assert assess_availability(future, "2026-01-02T00:00:00Z", policy_version="p", formal=True)[0] == SnapshotDisposition.EXCLUDED
    naive = evidence(available="2026-01-02T00:00:00")
    assert assess_availability(naive, "2026-01-02T00:00:00Z", policy_version="p", formal=True) == (
        SnapshotDisposition.REVIEW_REQUIRED, "INVALID_AVAILABILITY_DATETIME")


def test_reg004_later_secondary_statement_does_not_backfill_earlier_availability():
    value = evidence(source_id="SECONDARY-LATER", available="2026-01-03T00:00:00Z")
    assert assess_availability(value, "2026-01-02T00:00:00Z", policy_version="p", formal=True)[1] == "FUTURE_INFORMATION"


def test_reg005_planned_test_is_not_missing_report_or_negative_fact():
    value = evidence(text="尚待取得R", acquisition="PLANNED_NOT_OBTAINED", assertion="INDETERMINATE")
    assert value.acquisition_status.value == "PLANNED_NOT_OBTAINED"
    assert value.assertion_state.value == "INDETERMINATE"
    assert value.source_match_status.value == "EXACT"


def test_ledger_source_binding_is_local_and_snapshot_projects_only_permitted_entries():
    first = evidence()
    sources = [{"source_id": "S-1", "source_version": "1", "text": "R1", "sha256": hashlib.sha256(b"R1").hexdigest()}]
    ledger = build_evidence_ledger(sources, [first], artifact("IDENTITIES"),
        source_manifest_ref=artifact("SOURCES"), producer=producer())
    assert ledger.versions[0].source_binding_status == VerificationStatus.SOURCE_SUPPORTED
    task_obj = task()
    cp = checkpoint(task_obj=task_obj)
    permitted = citation(first, "R1")
    snap = build_evidence_snapshot(cp, ledger, task_obj, "draft-visibility-1",
        citations={first.evidence_version_id: permitted}, formal=True, producer=producer())
    assert snap.entries[0].disposition == SnapshotDisposition.INCLUDED
    tampered = citation(first, "R2")
    snap2 = build_evidence_snapshot(cp, ledger, task_obj, "draft-visibility-1",
        citations={first.evidence_version_id: tampered}, formal=True, producer=producer())
    assert snap2.entries[0].disposition == SnapshotDisposition.REVIEW_REQUIRED


def delta_transition(before_versions, after_versions):
    before = snapshot("SNAP-BEFORE", versions=before_versions)
    after = snapshot("SNAP-AFTER", cp=checkpoint("CP-2"), versions=after_versions)
    return transition(before, after), before, after


def test_reg006_same_observation_copy_does_not_create_duplicate_added_delta():
    old = evidence()
    copied = evidence(version_id="E-R-COPY", source_id="S-COPY", relations=(VersionRelation(
        relation_type="SAME_OBSERVATION_COPY", target_version_ref=artifact(old.evidence_version_id, sha256=old.content_sha256),
        status=VerificationStatus.VALID, source_anchor_refs=(artifact("COPY-PROOF"),), basis="explicit copy relation"),))
    trans, before, after = delta_transition([old], [old, copied])
    result = compile_evidence_delta(trans, before, after, {"E-R": artifact("MATCH")}, [old], [old, copied])
    assert result.deltas == ()


def test_reg007_different_examination_with_identical_text_remains_a_new_observation():
    old = evidence()
    new = evidence(evidence_id="E-OTHER", version_id="E-OTHER-1")
    trans, before, after = delta_transition([old], [old, new])
    result = compile_evidence_delta(trans, before, after, {"E-R": artifact("MATCH1"), "E-OTHER": artifact("MATCH2")},
                                    [old], [old, new])
    assert len(result.deltas) == 1
    assert result.deltas[0].change_type == "ADDED" and result.deltas[0].evidence_id == "E-OTHER"


def test_reg008_formal_revision_creates_revised_and_preserves_old_snapshot():
    old = evidence()
    new = evidence(version_id="E-R-2", text="R2", available="2026-01-03T00:00:00Z", relations=(VersionRelation(
        relation_type="SUPERSEDES", target_version_ref=artifact(old.evidence_version_id, sha256=old.content_sha256),
        status=VerificationStatus.VALID, source_anchor_refs=(artifact("REVISION-PROOF"),), basis="explicit revised report"),))
    trans, before, after = delta_transition([old], [new])
    result = compile_evidence_delta(trans, before, after, {"E-R": artifact("MATCH")}, [old], [new])
    assert [item.change_type for item in result.deltas] == ["REVISED"]
    assert before.entries[0].evidence_version_ref.sha256 == old.content_sha256


def test_reg010_policy_or_processing_change_is_not_clinical_delta_e():
    old = evidence()
    trans, before, after = delta_transition([old], [old])
    result = compile_evidence_delta(trans, before, after, {"E-R": artifact("MATCH")}, [old], [old],
        origin_resolver=lambda *_: ChangeOrigin.POLICY_REVISION)
    assert result.deltas == ()
    after_dispositions = snapshot("SNAP-POLICY", cp=checkpoint("CP-2"), versions=[old],
                                  dispositions={old.evidence_version_id: SnapshotDisposition.EXCLUDED})
    trans2 = transition(before, after_dispositions)
    result2 = compile_evidence_delta(trans2, before, after_dispositions, {"E-R": artifact("MATCH")}, [old], [old],
        origin_resolver=lambda *_: ChangeOrigin.POLICY_REVISION)
    assert result2.deltas == () and len(result2.processing) == 1


def test_candidate_transition_computes_delta_without_formal_analysis_eligibility():
    old = evidence()
    trans, before, after = delta_transition([], [old])
    trans = transition(before, after, eligible="REVIEW_REQUIRED")
    result = compile_evidence_delta(trans, before, after, {"E-R": artifact("MATCH")}, [], [old])
    assert [item.change_type for item in result.deltas] == ["ADDED"]
    assert trans.analysis_eligibility == "REVIEW_REQUIRED"


def test_existing_ledger_object_becoming_visible_is_clinical_availability_delta():
    value = evidence()
    before = snapshot("SNAP-BEFORE", versions=[value],
                      dispositions={value.evidence_version_id: SnapshotDisposition.EXCLUDED})
    after = snapshot("SNAP-AFTER", cp=checkpoint("CP-2"), versions=[value])
    from pancreatic_agent.sequential.contracts import seal

    before = seal(before.model_copy(update={"entries": (before.entries[0].model_copy(update={
        "reason_code": "FUTURE_INFORMATION"}),)}))
    trans = transition(before, after, eligible="REVIEW_REQUIRED")
    pending = compile_evidence_delta(trans, before, after, {"E-R": artifact("MATCH")}, [value], [value])
    assert [item.verification_basis for item in pending.pending] == ["UNVERIFIED_TIME_CHANGE"]
    result = compile_evidence_delta(trans, before, after, {"E-R": artifact("MATCH")}, [value], [value],
        before_boundary="2026-01-01T00:00:00Z", after_boundary="2026-01-03T00:00:00Z")
    assert [item.change_type for item in result.deltas] == ["AVAILABILITY_CHANGED"]
    assert result.deltas[0].availability_before == "EXCLUDED:FUTURE_INFORMATION"
    assert result.deltas[0].availability_after.startswith("INCLUDED:")
    assert result.deltas[0].verification_basis == "NEWLY_VISIBLE_EVIDENCE"


def test_two_bilirubin_observations_remain_distinct_but_clinically_linked():
    old = evidence(evidence_id="E-BILI-1", version_id="E-BILI-1-V", text="总胆红素220")
    new = evidence(evidence_id="E-BILI-2", version_id="E-BILI-2-V", text="总胆红素65",
                   available="2026-01-03T00:00:00Z")
    trans, before, after = delta_transition([old], [old, new])
    result = compile_evidence_delta(trans, before, after,
        {"E-BILI-1": artifact("MATCH-1"), "E-BILI-2": artifact("MATCH-2")}, [old], [old, new])
    assert [item.change_type for item in result.deltas] == ["ADDED"]
    assert result.deltas[0].evidence_id == "E-BILI-2"
    assert old.clinical_object_id == new.clinical_object_id
    assert old.evidence_id != new.evidence_id


def test_snapshot_update_invalidates_existing_transition_release():
    source, first_task, before, first = formal_endpoint(1, "2026-01-02T00:01:00Z")
    target, last_task, after, last = formal_endpoint(2, "2026-01-03T01:00:00Z")
    trans = transition(before, after, source, target)
    review = {"independent_review_ref": trans.independent_review_ref,
              "review_input_sha256": trans.comparability_assessment.review_input_sha256}
    cps = [source, target]
    endpoints = dict(endpoint_releases=(first.release, last.release), endpoint_tasks=(first_task, last_task))
    assert validate_transition(trans, cps, [before, after], review, **endpoints).analysis_eligibility == "ELIGIBLE"
    changed_after = snapshot("A2", cp=target, versions=[evidence(), evidence(evidence_id="NEW", version_id="NEW-1")])
    for stale in (changed_after, reseal(after, revision_id="reissued")):
        assert validate_transition(trans, cps, [before, stale], review, **endpoints).analysis_eligibility == "REVIEW_REQUIRED"
