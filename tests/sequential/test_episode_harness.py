from __future__ import annotations

from dataclasses import replace

import pytest

from pancreatic_agent.sequential.contracts import canonical_sha256, seal
from pancreatic_agent.sequential.episode_harness import EpisodeHarness, EpisodeHarnessError
from pancreatic_agent.sequential.replay import object_ref
from scripts.cohort_construction.p2_checkpoint_harness.export_research_contract import adapt_frozen_run
from scripts.cohort_construction.p2_checkpoint_harness.r61_case_audit import build_r61_case_audit
from scripts.cohort_construction.p2_checkpoint_harness.stages.evidence_ledger import snapshot_members_sha256
from tests.sequential.test_migration_export import POLICIES, two_checkpoint_case


def harness():
    return EpisodeHarness(adapt_frozen_run(two_checkpoint_case(), None, POLICIES))


def test_six_downstream_interfaces_share_versioned_objects_and_candidate_delta():
    value = harness()
    episode = value.get_episodes("SYNTH-01")[0]
    checkpoints = value.get_checkpoints(episode.episode_id)
    assert [item.checkpoint_id for item in checkpoints] == ["CP-SYNTH-1", "CP-SYNTH-2"]
    assert value.get_task(checkpoints[0].checkpoint_id)["clinical_answer_prefilled"] is False
    transitions = value.get_transitions(episode.episode_id)
    assert len(transitions) == 1
    delta = value.get_evidence_delta(transitions[0].transition_id)
    assert [item.change_type for item in delta.pending] == ["AVAILABILITY_CHANGED"]
    assert transitions[0].analysis_eligibility == "REVIEW_REQUIRED"


def test_snapshot_excludes_future_text_and_development_release_is_not_formal():
    value = harness()
    before = value.get_snapshot("CP-SYNTH-1")
    after = value.get_snapshot("CP-SYNTH-2")
    assert [item.exact_quote for item in before["permitted_citations"]] == ["虚构检查报告"]
    assert "虚构复查胆红素" not in str(before["permitted_citations"])
    assert {item.exact_quote for item in after["permitted_citations"]} == {
        "虚构检查报告", "虚构复查胆红素"}
    release, packet = value.development_release("CP-SYNTH-1")
    assert release.purpose == "MODEL_DEVELOPMENT"
    assert release.packet_status == "DRAFT"
    assert release.clinical_content_sha256 == packet["packet_sha256"]
    assert release.permitted_citations == before["permitted_citations"]


def test_batch_c_001_preserves_both_licensed_occurrences_in_release():
    exported = adapt_frozen_run(two_checkpoint_case(), None, POLICIES)
    original = EpisodeHarness(exported)
    cp = exported.checkpoints[0]
    snapshot = original.get_snapshot(cp.checkpoint_id)["snapshot"]
    first, = original.development_release(cp.checkpoint_id)[0].permitted_citations
    entry = next(row for row in snapshot.entries if row.evidence_version_ref == first.evidence_version_ref)
    second = first.model_copy(update={"citation_id": "SECOND-LICENSED-OCCURRENCE",
        "evidence_version_ref": first.evidence_version_ref.model_copy(update={"artifact_id": "SECOND-SPAN-VERSION"})})
    second_entry = entry.model_copy(update={"evidence_version_ref": second.evidence_version_ref,
        "permitted_citation_ref": entry.permitted_citation_ref.model_copy(update={"artifact_id": second.citation_id,
            "sha256": canonical_sha256(second.model_dump(mode="json"))})})
    entries = (*snapshot.entries, second_entry)
    expanded = seal(snapshot.model_copy(update={"entries": entries, "snapshot_sha256": snapshot_members_sha256(
        cp.checkpoint_id, cp.checkpoint_revision, snapshot.visibility_policy_version, entries)}))
    supplied = replace(exported, snapshots=(expanded, *exported.snapshots[1:]),
        citations_by_cp={**exported.citations_by_cp, cp.checkpoint_id: (first, second)})

    legacy = EpisodeHarness(supplied)
    exact = EpisodeHarness(supplied, preserve_projection_occurrences=True)
    assert legacy.development_release(cp.checkpoint_id)[0].permitted_citations == (first,)
    release, _ = exact.development_release(cp.checkpoint_id)
    assert release.snapshot_ref == object_ref(expanded)
    assert release.permitted_citations == (first, second)


def test_r61_case_audit_separates_development_replay_from_formal_review():
    run = two_checkpoint_case()
    result = adapt_frozen_run(run, None, POLICIES)
    audit = build_r61_case_audit(run, result)
    assert audit["development_replay"]["status"] == "PASS"
    assert audit["development_replay"]["replayable_checkpoint_count"] == 2
    assert audit["formal_research"] == {
        "status": "NOT_REVIEWED",
        "eligible_transition_count": 0,
        "doctor_release": False,
        "clinical_reference_created": False,
    }
    assert audit["r61_diff"]["checkpoints"]["identity_conserved"] is True
    assert len(audit["r61_diff"]["transitions"]["added"]) == 1
    assert audit["material_boundary_check"]["future_information_check"]["temporal_availability_check"] == "REVIEW_REQUIRED"


def test_unknown_objects_fail_without_returning_unscoped_ledger():
    value = harness()
    with pytest.raises(EpisodeHarnessError, match="UNKNOWN_EPISODE"):
        value.get_checkpoints("EP-UNKNOWN")
    with pytest.raises(EpisodeHarnessError, match="UNKNOWN_SNAPSHOT"):
        value.get_snapshot("CP-UNKNOWN")
    with pytest.raises(EpisodeHarnessError, match="UNKNOWN_TRANSITION"):
        value.get_evidence_delta("TRANS-UNKNOWN")
