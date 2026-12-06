from __future__ import annotations

from typing import Any

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef
from pancreatic_agent.contracts.pdac_v21.environment import (
    ReleasePackage,
    SnapshotDisposition,
)
from scripts.cohort_construction.p2_checkpoint_harness.stages.evidence_delta import (
    DeltaResult,
)
from scripts.cohort_construction.p2_checkpoint_harness.stages.evidence_ledger import snapshot_members_sha256

from .contracts import canonical_sha256, seal
from .replay import episode_membership_binding, object_ref


class EpisodeHarnessError(ValueError):
    pass


class EpisodeHarness:
    def __init__(self, exported_case: Any, *, preserve_projection_occurrences: bool = False):
        self.case_id = exported_case.case_id
        self._preserve_projection_occurrences = preserve_projection_occurrences
        self._episodes = {item.episode_id: item for item in exported_case.episodes}
        self._checkpoints = {item.checkpoint_id: item for item in exported_case.checkpoints}
        self._tasks = {item.content_sha256: item for item in exported_case.tasks}
        self._ledgers = {item.patient_id: item for item in exported_case.ledgers}
        self._snapshots = {
            item.checkpoint_ref.artifact_id: item for item in exported_case.snapshots
        }
        self._transitions = {item.transition_id: item for item in exported_case.transitions}
        self._deltas = dict(exported_case.delta_results)
        self._raw = dict(exported_case.raw_artifacts)
        if len(self._ledgers) != len(exported_case.ledgers):
            raise EpisodeHarnessError("PATIENT_LEVEL_LEDGER_REQUIRED")
        self._citations = {
            citation.citation_id: citation
            for values in exported_case.citations_by_cp.values()
            for citation in values
        }

    def evidence_ledger(self, patient_id: str):
        return self._ledgers[patient_id]

    def citation_catalog(self, patient_id: str):
        versions = {item.evidence_version_id for item in self.evidence_ledger(patient_id).versions}
        return {value.citation_id: value for value in self._citations.values()
                if value.evidence_version_ref.artifact_id in versions}

    def citation_observations(self, patient_id: str):
        ledger = self.evidence_ledger(patient_id)
        by_version = {item.evidence_version_id: item for item in ledger.versions}
        same = {item.evidence_version_id: item.evidence_id for item in ledger.versions}
        for value in ledger.versions:
            matches = {by_version[relation.target_version_ref.artifact_id].evidence_id
                       for relation in value.relations if relation.relation_type == "SAME_OBSERVATION_COPY"
                       and relation.status.value in {"VALID", "SOURCE_SUPPORTED"}
                       and relation.target_version_ref.artifact_id in by_version
                       and by_version[relation.target_version_ref.artifact_id].content_sha256 == relation.target_version_ref.sha256}
            if len(matches) == 1:
                same[value.evidence_version_id] = next(iter(matches))
        return {citation.citation_id: same[citation.evidence_version_ref.artifact_id]
                for citation in self._citations.values()
                if citation.evidence_version_ref.artifact_id in same}

    def get_episodes(self, patient_id: str):
        return tuple(item for item in self._episodes.values() if item.patient_id == patient_id)

    def get_checkpoints(self, episode_id: str):
        if episode_id not in self._episodes:
            raise EpisodeHarnessError("UNKNOWN_EPISODE:" + episode_id)
        result = []
        for checkpoint in self._checkpoints.values():
            if checkpoint.episode_id != episode_id:
                continue
            snapshot = self._snapshots.get(checkpoint.checkpoint_id)
            if snapshot is None or any(
                    entry.disposition == SnapshotDisposition.REVIEW_REQUIRED
                    for entry in snapshot.entries):
                continue
            result.append(checkpoint)
        return tuple(result)

    def get_task(self, cp_id: str) -> dict[str, Any]:
        checkpoint = self._checkpoints.get(cp_id)
        if checkpoint is None:
            raise EpisodeHarnessError("UNKNOWN_CHECKPOINT:" + cp_id)
        task = self._tasks[checkpoint.task_ref.sha256]
        action_spaces = self._raw.get("task_action_spaces.json", {}).get("entries", {})
        return {
            "task": task,
            "action_space": action_spaces.get(cp_id),
            "development_only": True,
            "clinical_answer_prefilled": False,
        }

    def get_snapshot(self, cp_id: str) -> dict[str, Any]:
        snapshot = self._snapshots.get(cp_id)
        if snapshot is None:
            raise EpisodeHarnessError("UNKNOWN_SNAPSHOT:" + cp_id)
        citations = []
        seen_projections = set()
        for entry in snapshot.entries:
            if entry.disposition != SnapshotDisposition.INCLUDED:
                continue
            if entry.permitted_citation_ref is None:
                raise EpisodeHarnessError("INCLUDED_CITATION_MISSING:" + cp_id)
            citation = self._citations.get(entry.permitted_citation_ref.artifact_id)
            if citation is None:
                raise EpisodeHarnessError("PERMITTED_CITATION_NOT_ACCESSIBLE:" + cp_id)
            actual_hash = canonical_sha256(citation.model_dump(mode="json"))
            if actual_hash != entry.permitted_citation_ref.sha256 or citation.evidence_version_ref != entry.evidence_version_ref:
                raise EpisodeHarnessError("PERMITTED_CITATION_HASH_MISMATCH:" + cp_id)
            # A frozen span projection gives each licensed occurrence its own version.
            projection = (citation.evidence_version_ref if self._preserve_projection_occurrences
                          else (citation.source_id, citation.permitted_text_sha256))
            if projection not in seen_projections:
                citations.append(citation)
                seen_projections.add(projection)
        return {
            "snapshot": snapshot,
            "permitted_citations": tuple(citations),
            "excluded_evidence_version_ids": tuple(
                entry.evidence_version_ref.artifact_id for entry in snapshot.entries
                if entry.disposition == SnapshotDisposition.EXCLUDED
            ),
            "development_only": True,
            "formal_release": False,
        }

    def get_transitions(self, episode_id: str):
        if episode_id not in self._episodes:
            raise EpisodeHarnessError("UNKNOWN_EPISODE:" + episode_id)
        return tuple(item for item in self._transitions.values() if item.episode_id == episode_id)

    def get_evidence_delta(self, transition_id: str) -> DeltaResult:
        if transition_id not in self._transitions:
            raise EpisodeHarnessError("UNKNOWN_TRANSITION:" + transition_id)
        return self._deltas[transition_id]

    def development_release(self, cp_id: str) -> tuple[ReleasePackage, dict[str, Any]]:
        checkpoint = self._checkpoints.get(cp_id)
        if checkpoint is None:
            raise EpisodeHarnessError("UNKNOWN_CHECKPOINT:" + cp_id)
        episode = self._episodes.get(checkpoint.episode_id)
        if (episode is None or episode.patient_id != checkpoint.patient_id
                or object_ref(checkpoint) not in episode.member_checkpoint_refs):
            raise EpisodeHarnessError("CHECKPOINT_EPISODE_MEMBERSHIP_MISMATCH")
        snapshot_view = self.get_snapshot(cp_id)
        snapshot = snapshot_view["snapshot"]
        citations = snapshot_view["permitted_citations"]
        task = self._tasks[checkpoint.task_ref.sha256]
        if (snapshot.patient_id != checkpoint.patient_id or snapshot.checkpoint_ref != object_ref(checkpoint)
                or snapshot.task_ref != object_ref(task) or snapshot.task_ref != checkpoint.task_ref
                or snapshot.visibility_policy_version != task.visibility_policy_version):
            raise EpisodeHarnessError("DEVELOPMENT_SNAPSHOT_BINDING_MISMATCH")
        if any(entry.disposition == SnapshotDisposition.REVIEW_REQUIRED for entry in snapshot.entries):
            raise EpisodeHarnessError("DEVELOPMENT_SNAPSHOT_HAS_UNRESOLVED_MEMBERS")
        if snapshot.snapshot_sha256 != snapshot_members_sha256(cp_id, checkpoint.checkpoint_revision,
                                                              snapshot.visibility_policy_version, snapshot.entries):
            raise EpisodeHarnessError("SNAPSHOT_MEMBER_HASH_MISMATCH")
        if not citations or any(not item.exact_quote for item in citations):
            raise EpisodeHarnessError("EMPTY_PERMITTED_PROJECTION")
        packet = {
            "format": "pdac-episode-harness-development-packet-1.0.0",
            "patient_id": checkpoint.patient_id,
            "checkpoint_id": cp_id,
            "task": task.model_dump(mode="json"),
            "action_space": self.get_task(cp_id)["action_space"],
            "snapshot_sha256": snapshot.snapshot_sha256,
            "permitted_citations": [item.model_dump(mode="json") for item in citations],
            "development_only": True,
        }
        packet_hash = canonical_sha256(packet)
        packet["packet_sha256"] = packet_hash
        packet_ref = ArtifactRef(
            artifact_id="DEV-PACKET-" + cp_id,
            revision_id="1",
            sha256=packet_hash,
            hash_domain="CANONICAL_JSON_SHA256",
            media_type="application/json",
        )
        release = seal(ReleasePackage(
            object_id="DEV-RELEASE-" + cp_id,
            revision_id="1",
            parent_revision_id=None,
            created_at=checkpoint.created_at,
            producer=checkpoint.producer,
            input_bindings=(*checkpoint.input_bindings, episode_membership_binding(
                checkpoint.patient_id, checkpoint.episode_id, object_ref(checkpoint))),
            patient_id=checkpoint.patient_id,
            checkpoint_ref=object_ref(checkpoint),
            task_ref=checkpoint.task_ref,
            snapshot_ref=object_ref(snapshot),
            packet_ref=packet_ref,
            clinical_content_sha256=packet_hash,
            permitted_citations=citations,
            questionnaire_ref=None,
            purpose="MODEL_DEVELOPMENT",
            packet_status="DRAFT",
            data_origin=checkpoint.data_origin,
        ))
        return release, packet
