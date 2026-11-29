from __future__ import annotations

from collections import Counter
from typing import Any

from pancreatic_agent.contracts.pdac_v21.environment import SnapshotDisposition
from pancreatic_agent.sequential.episode_harness import EpisodeHarness


def _counts(values) -> dict[str, int]:
    return dict(Counter(getattr(value, "value", value) for value in values))


def build_r61_case_audit(run: dict[str, Any], result: Any) -> dict[str, Any]:
    harness = EpisodeHarness(result)
    packets = {item["checkpoint_id"]: item for item in run["checkpoint_materials"]}
    tasks = {item.content_sha256: item for item in result.tasks}
    action_spaces = result.raw_artifacts["task_action_spaces.json"]["entries"]
    provenance = result.raw_artifacts["transition_provenance.json"]
    provenance_by_endpoint = {}
    for item in provenance["entries"]:
        if not item.get("candidate_id"):
            continue
        relation_type = ("MANAGEMENT_REASSESSMENT"
                         if item["relation_origin"] == "EXISTING_COMPARATOR"
                         else "EVIDENCE_DEPENDENCY")
        provenance_by_endpoint[(
            item["projected_comparator_checkpoint_id"], item["checkpoint_id"], relation_type,
        )] = item

    missing_tasks = []
    missing_action_spaces = []
    material_errors = []
    replayable_checkpoint_ids = []
    for checkpoint in result.checkpoints:
        checkpoint_id = checkpoint.checkpoint_id
        task = tasks.get(checkpoint.task_ref.sha256)
        if (task is None or not task.management_goal or not task.assessment_purpose
                or task.time_boundary_status not in {"EXACT", "REVIEW_REQUIRED"}):
            missing_tasks.append(checkpoint_id)
        if not action_spaces.get(checkpoint_id):
            missing_action_spaces.append(checkpoint_id)
        try:
            snapshot_view = harness.get_snapshot(checkpoint_id)
            snapshot = snapshot_view["snapshot"]
            if any(entry.disposition == SnapshotDisposition.REVIEW_REQUIRED for entry in snapshot.entries):
                material_errors.append(checkpoint_id + ":SNAPSHOT_REVIEW_REQUIRED")
                continue
            packet_source_ids = {item["source_id"] for item in packets[checkpoint_id]["included_sources"]}
            citation_source_ids = {item.source_id for item in snapshot_view["permitted_citations"]}
            if citation_source_ids != packet_source_ids:
                material_errors.append(checkpoint_id + ":PACKET_SOURCE_SET_MISMATCH")
                continue
            replayable_checkpoint_ids.append(checkpoint_id)
        except (KeyError, ValueError) as exc:
            material_errors.append(checkpoint_id + ":" + str(exc))

    task_status = "PASS" if not missing_tasks and not missing_action_spaces else "REVIEW_REQUIRED"
    material_status = "PASS" if not material_errors else "REVIEW_REQUIRED"
    transition_entries = []
    compressed_chains = []
    context_errors = []
    for transition in result.transitions:
        from_id = transition.from_checkpoint_ref.artifact_id
        to_id = transition.to_checkpoint_ref.artifact_id
        key = (from_id, to_id, transition.relation_type)
        source = provenance_by_endpoint.get(key)
        if source is None:
            context_errors.append(transition.transition_id + ":PROVENANCE_MISSING")
            continue
        origin = source["relation_origin"]
        context_ids = list(source.get("intermediate_context_ids") or [])
        supports = list(source.get("evidence_supports") or [])
        if origin == "EXISTING_COMPARATOR" and len(transition.dependency_evidence) != len(supports):
            context_errors.append(transition.transition_id + ":EVIDENCE_SUPPORT_NOT_CONSERVED")
        if context_ids:
            compressed_chains.append({
                "transition_id": transition.transition_id,
                "from_checkpoint_id": from_id,
                "to_checkpoint_id": to_id,
                "intermediate_context_ids": context_ids,
                "reason": "CONTEXT_ONLY comparator chain compressed; all evidence_supports retained in researcher provenance.",
            })
        delta = result.delta_results[transition.transition_id]
        transition_entries.append({
            "change": "ADDED_RESEARCH_PROJECTION",
            "transition_id": transition.transition_id,
            "from_checkpoint_id": from_id,
            "to_checkpoint_id": to_id,
            "relation_type": transition.relation_type,
            "relation_origin": origin,
            "reason": ("Existing comparator chain projected without a second clinical adjudication."
                       if origin == "EXISTING_COMPARATOR" else
                       "Existing r61 diagnostic evidence-arrival relation projected as a candidate research transition."),
            "intermediate_context_ids": context_ids,
            "evidence_support_source_ids": [item.get("source_id") for item in supports],
            "ordering_evidence_count": len(transition.ordering_evidence),
            "dependency_evidence_count": len(transition.dependency_evidence),
            "mechanical_status": transition.mechanical_receipt.status,
            "mechanical_issue_codes": [item.code for item in transition.mechanical_receipt.issues],
            "analysis_eligibility": transition.analysis_eligibility,
            "candidate_delta_counts": {
                "clinical": len(delta.deltas),
                "processing": len(delta.processing),
                "pending": len(delta.pending),
            },
        })

    all_deltas = list(result.delta_results.values())
    clinical = [item for delta in all_deltas for item in delta.deltas]
    processing = [item for delta in all_deltas for item in delta.processing]
    pending = [item for delta in all_deltas for item in delta.pending]
    raw_graph = result.raw_artifacts["candidate_graph.json"]["edges"]
    adjudication = result.raw_artifacts["checkpoint_adjudication.json"].get("items", [])
    mechanically_replayable = [
        item for item in result.transitions if item.mechanical_receipt.status == "PASS"
    ]
    development_pass = (
        len(replayable_checkpoint_ids) == len(result.checkpoints)
        and task_status == "PASS" and material_status == "PASS"
        and bool(mechanically_replayable)
    )
    old_ids = [item["checkpoint_id"] for item in run["checkpoint_materials"]]
    new_ids = [item.checkpoint_id for item in result.checkpoints]
    blocked_projections = [{
        "checkpoint_id": item["checkpoint_id"],
        "raw_comparator_checkpoint_id": item.get("raw_comparator_checkpoint_id"),
        "reason": item.get("reason"),
    } for item in provenance["entries"] if item.get("projection_status") == "REVIEW_REQUIRED"
       and not item.get("candidate_id")]
    return {
        "format": "pdac-episode-harness-r61-case-audit-1.0.0",
        "case_id": result.case_id,
        "episode": {
            "count": len(result.episodes),
            "independent_validity": _counts(item.independent_validity for item in result.episodes),
        },
        "task_check": {
            "status": task_status,
            "checkpoint_count": len(result.checkpoints),
            "missing_or_incomplete_task_ids": missing_tasks,
            "missing_action_space_ids": missing_action_spaces,
        },
        "material_boundary_check": {
            "status": material_status,
            "replayable_checkpoint_count": len(replayable_checkpoint_ids),
            "replayable_checkpoint_ids": replayable_checkpoint_ids,
            "errors": material_errors,
            "packet_source_membership_and_citation_hashes_verified": material_status == "PASS",
            "future_information_check": {
                "packet_scope_exclusion_check": material_status,
                "temporal_availability_check": "REVIEW_REQUIRED",
                "basis": "No citation outside the frozen CP packet source set was admitted. r61 available_at was not independently verified, so this is not a certified temporal-leakage review.",
            },
        },
        "transition_check": {
            "candidate_count": len(result.transitions),
            "mechanically_replayable_count": len(mechanically_replayable),
            "mechanical_status_counts": _counts(item.mechanical_receipt.status for item in result.transitions),
            "relation_origin_counts": _counts(item["relation_origin"] for item in transition_entries),
            "ordering_and_dependency_provenance_present": len(transition_entries) == len(result.transitions),
            "context_evidence_status": "PASS" if not context_errors else "REVIEW_REQUIRED",
            "context_evidence_errors": context_errors,
            "compressed_context_chain_count": len(compressed_chains),
            "compressed_context_chains": compressed_chains,
            "blocked_projection_count": len(blocked_projections),
            "blocked_projections": blocked_projections,
        },
        "candidate_evidence_delta": {
            "computed_for_all_candidate_transitions": len(all_deltas) == len(result.transitions),
            "formal_eligibility_required_for_compute": False,
            "clinical_count": len(clinical),
            "processing_count": len(processing),
            "pending_count": len(pending),
            "clinical_change_type_counts": _counts(item.change_type for item in clinical),
            "processing_change_type_counts": _counts(item.change_type for item in processing),
            "pending_change_type_counts": _counts(item.change_type for item in pending),
            "receipt_status_counts": _counts(item.receipt.status for item in all_deltas),
        },
        "r61_diff": {
            "checkpoints": {
                "old_count": len(old_ids),
                "new_count": len(new_ids),
                "identity_conserved": old_ids == new_ids,
                "added": sorted(set(new_ids) - set(old_ids)),
                "deleted": sorted(set(old_ids) - set(new_ids)),
                "merged": [],
                "reason": "One-to-one r61 CP adaptation; no new clinical split, merge or deletion rule was applied.",
            },
            "transitions": {
                "old_research_transition_count": 0,
                "old_candidate_relation_count": len(raw_graph),
                "old_candidate_relation_type_counts": _counts(item.get("relation") for item in raw_graph),
                "old_adjudication_disposition_counts": _counts(item.get("disposition") for item in adjudication),
                "added": transition_entries,
                "deleted": [],
                "merged": [],
                "compressed_comparator_chains": compressed_chains,
                "not_projected": blocked_projections,
                "reason": "r61 delivered candidate relations rather than Research Transition objects. New transitions are traceable projections; non-research and unresolved relations are not silently promoted or counted as deleted research transitions.",
            },
        },
        "development_replay": {
            "status": "PASS" if development_pass else "REVIEW_REQUIRED",
            "qualification": "MODEL_DEVELOPMENT_ONLY_R61_PACKET_PROJECTION",
            "replayable_checkpoint_count": len(replayable_checkpoint_ids),
            "mechanically_replayable_transition_count": len(mechanically_replayable),
            "limitations": [
                "Snapshot membership is inherited from frozen r61 packets; actual available_at remains unverified.",
                "Only mechanical-PASS transitions are eligible for strict development transition replay.",
                "No independent Episode, CP, comparability or clinical-reference review is implied.",
            ],
        },
        "formal_research": {
            "status": "NOT_REVIEWED",
            "eligible_transition_count": sum(item.analysis_eligibility == "ELIGIBLE" for item in result.transitions),
            "doctor_release": False,
            "clinical_reference_created": False,
        },
        "source_coverage": result.source_coverage,
        "issue_counts": dict(Counter(item["code"] for item in result.issues)),
    }
