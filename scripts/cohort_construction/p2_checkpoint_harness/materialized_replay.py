"""Adapt a sealed development Visibility delivery to the sequential harness."""

from collections import Counter, defaultdict
from dataclasses import dataclass
import gzip
from hashlib import sha256
from itertools import pairwise
import json
from pathlib import Path

from pancreatic_agent.contracts.pdac_v21.common import (
    ActorType, DataOrigin, FreezeStatus, InputBinding, NextStep, Producer, TaskContract,
)
from pancreatic_agent.contracts.pdac_v21.environment import (
    CheckpointRecord, EpisodeRecord, PermittedCitation, VerificationStatus,
)
from pancreatic_agent.episode_construction.episode_materialization import (
    INCOMPLETE_VISIBILITY_REVIEWS, ObservationScope, decision_interval,
)
from pancreatic_agent.episode_construction.runtime import digest
from pancreatic_agent.episode_construction.visibility_live import Archive
from pancreatic_agent.sequential.contracts import seal
from pancreatic_agent.sequential.episode_harness import EpisodeHarness
from pancreatic_agent.sequential.episode_runner import EpisodeSchedule, ScheduleBlock, navigation_edge
from pancreatic_agent.sequential.replay import object_ref

from .export_research_contract import ContractExport
from .run_batch_decisions import QUESTION, json_ref
from .run_batch_environment_review import check_vote, verify_projection
from .run_batch_sequential import GOAL, POLICY, span_version
from .run_batch_validation import file_hash, read
from .stages.candidate_checkpoints import _action_space
from .stages.evidence_ledger import build_evidence_ledger, build_evidence_snapshot


STATUS = "DEVELOPMENT_PROVISIONAL"
ORIGIN = DataOrigin.REAL_CLINICAL


class MaterializedArchive(Archive):
    """Read the original source bytes from the compacted archive when needed."""

    def read(self, name):
        try:
            return super().read(name)
        except FileNotFoundError:
            if name != "sources":
                raise
        with gzip.open(self.path / "sources.json.gz", "rb") as compressed:
            raw = compressed.read()
        self.hashes["sources.json"] = sha256(raw).hexdigest()
        return json.loads(raw)


@dataclass(frozen=True)
class MaterializedReplay:
    harness: EpisodeHarness
    episode_id: str
    labels: dict
    schedule: EpisodeSchedule
    receipt: dict
    archive: Archive


def _batch_dispositions(run):
    """Locate holds only within the matrix that produced a batch Visibility run."""
    if len(run.parents) < 6 or (run.parent.name, run.parents[1].name) != ("runs", "visibility"):
        return None
    matrix = run.parents[5]  # matrix / lane / patient / model / visibility / runs / run
    while (matrix / "manifest.json").is_file():
        holds = matrix / "audit" / "packet-holds"
        try:
            holds.stat()
        except FileNotFoundError:
            matrix = matrix.parent
            continue
        if not holds.is_dir():
            raise ValueError("INVALID_PACKET_DISPOSITION_DIRECTORY")
        return holds
    return None


def _held_labels(dispositions, run, archive):
    held = {}
    if dispositions is None:
        return held
    for path in sorted(p for p in dispositions.iterdir() if p.suffix == ".json"):
        row = read(path)
        if row["patient"] != archive.alias:
            continue
        if (row["status"], row["packet_sha256"]) != ("HELD_POSTRELEASE_REVIEW", path.stem):
            raise ValueError("INVALID_PACKET_DISPOSITION")
        common_path = Path(row["common_path"])
        if not common_path.is_absolute():
            common_path = dispositions.parent.parent / common_path
        if file_hash(common_path) != row["common_sha256"]:
            raise ValueError("HELD_PACKET_ORIGIN_CHANGED")
        common = read(common_path)
        release = common["release"]
        if (common["label"] != row["checkpoint"] or release["patient_id"] != archive.alias
                or release["content_sha256"] != row["release_sha256"]
                or release["packet_ref"]["sha256"] != path.stem or digest(common["packet"]) != path.stem):
            raise ValueError("HELD_PACKET_BINDING_MISMATCH")
        if Path(common["visibility_run"]).resolve() == run:
            held[row["checkpoint"]] = path.stem
    return held


def _read_review(path, archive, run, label, state_path, material_path):
    review = read(path)
    if (review["alias"] != archive.alias or review["checkpoint"] != label
            or Path(review["visibility_run"]).resolve() != run
            or review["state_sha256"] != file_hash(state_path)
            or review["material_sha256"] != file_hash(material_path)):
        raise ValueError("PACKET_REVIEW_BINDING_MISMATCH")
    if review["status"] == "PROVISIONAL_ELIGIBLE" and check_vote(review["vote"], archive) != "PROVISIONAL_ELIGIBLE":
        raise ValueError("PACKET_REVIEW_VOTE_MISMATCH")
    return review["status"], file_hash(path)


def load_materialized(run, *, review_paths=(), dispositions=None, requested=(), code_commit=None):
    run = run.resolve()
    manifest_path, episode_path = run / "run-manifest.json", run / "research/episode.json"
    manifest, episode = read(manifest_path), read(episode_path)
    if (manifest["policy_version"] != POLICY or manifest["clinical_status"] != STATUS
            or episode["clinical_status"] != STATUS or manifest["formal_historical_replay"]
            or manifest["independent_clinical_review"]
            or manifest["observation_scope"] != episode["observation_scope"]):
        raise ValueError("EXPECTED_PROVISIONAL_VISIBILITY_EPISODE")
    if manifest.get("config_sha256") and digest(read(run / "run_config.json")) != manifest["config_sha256"]:
        raise ValueError("VISIBILITY_CONFIG_CHANGED")
    archive = MaterializedArchive(Path(manifest["archive"]))
    if manifest["archive_file_sha256"] != archive.hashes or manifest["patient_alias"] != archive.alias:
        raise ValueError("VISIBILITY_ARCHIVE_BINDING_MISMATCH")
    scope = ObservationScope.parse(episode["observation_scope"])
    records = episode["checkpoints"]
    order = episode["provisional_order"]
    if (records.keys() != archive.checkpoints.keys()
            or Counter(order) != Counter(k for k, v in records.items() if v["status"] == "PROVISIONAL_READY")):
        raise ValueError("EPISODE_MEMBERSHIP_MISMATCH")
    intervals = {label: decision_interval(cp) for label, cp in archive.checkpoints.items()}
    for label, cp in archive.checkpoints.items():
        row, window = records[label], intervals[label]
        if (row["checkpoint_id"] != cp.checkpoint_id or row["decision_boundary"] != cp.boundary_raw
                or row["construction_status"] != archive.candidate_statuses[label]
                or row["ordering_interval"] != ([window.start.isoformat(), window.end.isoformat()] if window else None)):
            raise ValueError("EPISODE_CHECKPOINT_BINDING_MISMATCH")
    if any(intervals[a].relative_to(intervals[b]) != "BEFORE" for a, b in pairwise(order)):
        raise ValueError("EPISODE_PROVISIONAL_ORDER_MISMATCH")
    if set(requested) - records.keys() or len(set(requested)) != len(requested):
        raise ValueError("UNKNOWN_OR_DUPLICATED_CHECKPOINT")
    review_paths = tuple(review_paths)
    review_labels = {read(path)["checkpoint"]: path for path in review_paths}
    if len(review_labels) != len(review_paths) or review_labels.keys() - records.keys():
        raise ValueError("DUPLICATED_OR_UNKNOWN_PACKET_REVIEW")
    if dispositions is None:
        dispositions = _batch_dispositions(run)
    elif not dispositions.is_dir():
        raise ValueError("PACKET_DISPOSITION_DIRECTORY_MISSING")
    held = _held_labels(dispositions, run, archive)
    projections, exclusions, coverage = {}, {}, {}
    duplicate_groups = {h: group for group, handles in archive.pool.duplicate_groups.items() for h in handles}
    selected = set(requested or records)
    for label, row in records.items():
        cp, window = archive.checkpoints[label], intervals[label]
        if label not in selected:
            continue
        if label in held:
            exclusions[label] = "HELD_POSTRELEASE_REVIEW"
            continue
        if row["status"] != "PROVISIONAL_READY" and row.get("reason") != "CP_ORDER_UNRESOLVED":
            exclusions[label] = row.get("reason", "CP_NOT_READY")
            continue
        if (not window or window.relative_to(scope.window) == "UNKNOWN"
                or window.start < scope.window.start or window.end > scope.window.end
                or cp.boundary_status == "UNRESOLVED" or archive.candidate_statuses[label] != "verified"):
            exclusions[label] = "UNRESOLVED_OR_OUTSIDE_DECLARED_OBSERVATION"
            continue
        state_path, material_path = run / "research" / label / "evidence-state.json", run / "memory" / f"{label}.json"
        try:
            state, material = read(state_path), read(material_path)
            if (label not in manifest["checkpoints"] or state["checkpoint_label"] != label
                    or state["decision_boundary"]["original"] != cp.boundary_raw
                    or state["decision_boundary"]["precision"] != cp.boundary.precision
                    or state["agent"]["status"] != row["visibility_review"]
                    or any(value["clinical_status"] != STATUS or value["policy_version"] != POLICY
                           for value in (state, material))):
                raise ValueError("VISIBILITY_CP_METADATA_MISMATCH")
            if (state["agent"]["status"] in INCOMPLETE_VISIBILITY_REVIEWS
                    or material["status"] != "PROVISIONAL_MATERIAL" or not material["evidence"]):
                exclusions[label] = "NO_ELIGIBLE_VISIBILITY_PROJECTION"
                continue
            if label in order and (row["memory_path"] != f"memory/{label}.json"
                                   or row["memory_content_sha256"] != digest(material)):
                raise ValueError("MATERIALIZED_EPISODE_PACKET_CHANGED")
            review_path = review_labels.get(label)
            review, review_hash = (_read_review(review_path, archive, run, label, state_path, material_path)
                                   if review_path else ("NOT_REVIEWED", None))
            if review not in {"NOT_REVIEWED", "PROVISIONAL_ELIGIBLE"}:
                exclusions[label] = review
                continue
            spans = verify_projection(archive, label, state, material)
            locators = _passage_locators(state, material, duplicate_groups)
        except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
            exclusions[label] = f"PACKET_INTEGRITY_FAILED:{type(error).__name__}:{getattr(error, 'args', ('',))[0]}"
            continue
        projections[label] = locators
        coverage[label] = {"material_sha256": file_hash(material_path), "state_sha256": file_hash(state_path),
                           "material_content_sha256": digest(material), "packet_review_status": review,
                           "packet_review_sha256": review_hash, "passages": len(locators),
                           "verified_source_locations": sum(map(len, spans.values()))}

    receipt = {"clinical_status": STATUS, "visibility_run": manifest.get("run_id"),
               "manifest_sha256": file_hash(manifest_path), "episode_sha256": file_hash(episode_path),
               "archive_sha256": archive.hashes, "observation_scope": scope.declaration(),
               "packets": coverage, "excluded": exclusions, "postrelease_holds": held}
    if not projections:
        return MaterializedReplay(None, None, {}, EpisodeSchedule((), tuple(
            ScheduleBlock(records[label]["checkpoint_id"], reason, ()) for label, reason in exclusions.items())),
            receipt, archive)
    return _assemble(archive, projections, receipt, order, code_commit)


def _passage_locators(state, material, duplicate_groups):
    """Keep one locator per delivered excerpt after validating all source copies."""
    passages = []
    for entry in material["evidence"]:
        by_excerpt = defaultdict(list)
        for row in state["memory_projection"]["provenance"][entry["version"]]:
            by_excerpt[row["excerpt"]].append(row)
        for index, section in enumerate(entry["excerpts"]):
            rows = by_excerpt[index]
            if len({(duplicate_groups[r["source_handle"]], r["start"], r["end"]) for r in rows}) != 1:
                raise ValueError("AMBIGUOUS_PROJECTED_EXCERPT")
            row = min(rows, key=lambda r: int(r["source_handle"][1:]))
            passages.append((row, section["text"]))
    return passages


def _assemble(archive, projections, receipt, order, code_commit):
    configuration = digest(receipt)
    episode_id = "MATERIALIZED-EPISODE-" + configuration[:24]
    producer = Producer(actor_type=ActorType.PROGRAM, actor_id="materialized-episode-replay", run_id=None,
        code_commit=code_commit, model=None, prompt_sha256=None, config_sha256=configuration)
    created_at = "1970-01-01T00:00:00Z"  # Delivery manifest has no issuance timestamp.
    base = {"revision_id": "1", "parent_revision_id": None, "created_at": created_at,
            "producer": producer, "input_bindings": (InputBinding(role="visibility_materialization",
                artifact_id=episode_id, revision_id="1", sha256=configuration),)}
    versions, sources, members = {}, {}, {}
    for label, passages in projections.items():
        ids = set()
        for row, quote in passages:
            version, source = span_version(archive, row, quote, base)
            versions.setdefault(version.evidence_version_id, version)
            sources[(source["source_id"], source["source_version"])] = source
            ids.add(version.evidence_version_id)
        members[label] = ids
    ledger = build_evidence_ledger(list(sources.values()), versions.values(),
        json_ref("ID-" + episode_id, sorted(versions)),
        source_manifest_ref=json_ref("SOURCE-" + episode_id, archive.hashes), producer=producer)
    if ledger.validation_receipt.status != "PASS":
        raise ValueError("MATERIALIZED_SOURCE_BINDING_FAILED")
    catalog = {v.evidence_version_id: PermittedCitation(citation_id="CIT-" + v.evidence_version_id,
        evidence_version_ref=object_ref(v), source_id=v.source_anchor.source_id, source_version=v.source_anchor.source_version,
        permitted_text_sha256=sha256(v.source_anchor.exact_quote.encode()).hexdigest(), start=0,
        end=len(v.source_anchor.exact_quote), exact_quote=v.source_anchor.exact_quote) for v in ledger.versions}
    tasks, checkpoints, snapshots, citations = {}, {}, [], {}
    for label in projections:
        cp = archive.checkpoints[label]
        cp_id, task_id = cp.checkpoint_id, "MATERIALIZED-TASK-" + cp.checkpoint_id
        binding = InputBinding(role="licensed_packet", artifact_id=cp_id, revision_id="1",
                               sha256=digest(receipt["packets"][label]))
        cp_base = {**base, "input_bindings": (*base["input_bindings"], binding)}
        # The research-side construction question can disclose the actual action.
        # Use the approved neutral B1 question, with this CP's exact time boundary.
        task = seal(TaskContract(**cp_base, object_id=task_id, task_id=task_id, task_version="materialized-development-1",
            management_goal=GOAL, management_question_id=episode_id, assessment_purpose=QUESTION,
            task_next_key_step=NextStep(status="UNDETERMINED", description=None, provider_ref=None),
            time_boundary=None, time_boundary_status="REVIEW_REQUIRED", time_boundary_raw=cp.boundary_raw,
            time_boundary_precision=cp.boundary.precision, guideline_id=None, guideline_version=None, guideline_sha256=None,
            allowed_source_policy_version=POLICY, visibility_policy_version=POLICY, task_scope="UNDETERMINED",
            freeze_status=FreezeStatus.DRAFT, data_origin=ORIGIN))
        checkpoint = seal(CheckpointRecord(**cp_base, patient_id=archive.alias, data_origin=ORIGIN,
            object_id=cp_id, checkpoint_id=cp_id, checkpoint_revision="1", episode_id=episode_id,
            task_ref=object_ref(task), historical_event_status=VerificationStatus.NOT_REVIEWED,
            cp_origin="RESEARCH_OPPORTUNITY", opportunity_type="MANAGEMENT_REASSESSMENT", mechanical_status="PASS",
            independent_validity=VerificationStatus.NOT_REVIEWED, packet_status="DRAFT", evaluation_scope="UNDETERMINED",
            evaluation_scope_basis="Provisional Visibility development packet.", source_anchor_refs=(),
            candidate_graph_ref=None, evidence_snapshot_ref=None, packet_ref=None))
        included = {i: catalog[i] for i in sorted(members[label])}
        snapshots.append(build_evidence_snapshot(checkpoint, ledger, task, POLICY, citations=included,
            formal=False, producer=producer, included_version_ids=included,
            frozen_projection_basis=receipt["packets"][label]["material_content_sha256"]))
        tasks[label], checkpoints[label], citations[cp_id] = task, checkpoint, tuple(included.values())

    episode = seal(EpisodeRecord(**base, object_id=episode_id, patient_id=archive.alias, episode_id=episode_id,
        management_goal=GOAL, member_checkpoint_refs=tuple(map(object_ref, checkpoints.values())),
        boundary_proposal_status=VerificationStatus.PROPOSED, independent_validity=VerificationStatus.NOT_REVIEWED,
        data_origin=ORIGIN))
    export = ContractExport(archive.alias, tuple(tasks.values()), tuple(checkpoints.values()), (episode,), (ledger,),
        tuple(snapshots), (), {}, citations, (), (), {}, {"task_action_spaces.json": {"entries": {
            row.checkpoint_id: _action_space() for row in checkpoints.values()}}})
    harness = EpisodeHarness(export, preserve_projection_occurrences=True)
    labels = {label: row.checkpoint_id for label, row in checkpoints.items()}
    steps = []
    previous = None
    for label in order:
        if label not in checkpoints:
            previous = None
            continue
        cp_id = labels[label]
        edge = None
        if previous is not None:
            edge = navigation_edge(harness, checkpoints[previous], checkpoints[label], tasks[label],
                                   basis="Strict materialized ordering intervals; development replay.")
        steps.append((cp_id, labels.get(previous), edge))
        previous = label
    steps.extend((labels[label], None, None) for label in sorted(checkpoints.keys() - set(order)))
    for label, cp_id in labels.items():
        release, _ = harness.development_release(cp_id)
        receipt["packets"][label]["release_sha256"] = release.content_sha256
        receipt["packets"][label]["decision_boundary"] = archive.checkpoints[label].boundary_raw
    receipt["episode_id"] = episode_id
    receipt["navigation"] = [{"checkpoint": cp, "state_parent": parent} for cp, parent, _ in steps]
    frontier = tuple(ScheduleBlock(archive.checkpoints[label].checkpoint_id, reason, ())
                     for label, reason in receipt["excluded"].items())
    return MaterializedReplay(harness, episode_id, labels, EpisodeSchedule(tuple(steps), frontier), receipt, archive)
