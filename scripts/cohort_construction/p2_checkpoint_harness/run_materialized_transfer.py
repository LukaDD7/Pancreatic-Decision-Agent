"""Paired locator Skill transfer against the sealed parent, on development patients."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef
from pancreatic_agent.contracts.pdac_v21.experiments import FeedbackClaim, LearningUnit, StrategyPatch, VerificationRecord
from pancreatic_agent.episode_construction.live import save_json
from pancreatic_agent.sequential.cognitive_commitments import binding_ref
from pancreatic_agent.sequential.cognitive_audit import verify_operation_checkpoint
from pancreatic_agent.sequential.contracts import canonical_sha256, verify_sealed
from pancreatic_agent.sequential.memory_skills import MemorySkill
from pancreatic_agent.sequential.persistence import ArtifactRepository
from pancreatic_agent.sequential.replay import object_ref

from .audit_cognitive_episode import episode_frames
from .materialized_repair import DEFECT, FOLLOWTHROUGH
from .materialized_replay import load_materialized
from .materialized_strategy import CONDITIONS, SELECTION_ID, read_strategy
from .run_batch_validation import git
from .run_materialized_replay import ROOT, dataset_argument, development_assignment, model_arguments, private_destination, run
from .run_materialized_rsi import _sealed_record, verify_trace_purpose
from .run_development_transition import _safe_error
from .run_ebu_repair import persisted


POLICY = {
    "id": "PDAC21-locator-transfer-development-1",
    "target": "Fewer audited Memory proposals requiring locator repair, with cited observations retained",
    "accept": "Complete matched arms, valid provenance, bound autonomous application, no additional ambiguity and "
              "at least one reduced ambiguity case without dropped baseline evidence passages",
    "clinical": "PENDING",
}


def candidate_strategy(path):
    payload = json.loads(path.read_text(encoding="utf-8"))
    archive = ArtifactRepository(path.parent / "artifacts")
    parent = ArtifactRef.model_validate(payload["parent"])
    candidate = ArtifactRef.model_validate(payload["candidate"])
    patch = StrategyPatch.model_validate_json(json.dumps(payload["patch"]))
    unit = LearningUnit.model_validate_json(json.dumps(payload["learning_unit"]))
    skill = MemorySkill.model_validate_json(json.dumps(payload["skill"]))
    verify_sealed(patch)
    verify_sealed(unit)
    record = "MATERIALIZED-STRATEGY-CANDIDATE"
    if (archive.root / record).is_dir() and payload != _sealed_record(archive, record):
        raise ValueError("SEALED_STRATEGY_CANDIDATE_MISMATCH")
    for obj in (patch, unit):
        if obj.model_dump(mode="json") != _sealed_record(archive, obj.object_id, obj.revision_id):
            raise ValueError("STRATEGY_CANDIDATE_ORIGINAL_ARTIFACT_MISMATCH")
    if skill.model_dump(mode="json") != _sealed_record(archive, "MEMORY-SKILL-" + skill.skill_id, str(skill.version)):
        raise ValueError("STRATEGY_CANDIDATE_ORIGINAL_ARTIFACT_MISMATCH")
    previous, proposed = (read_strategy(archive, ref) for ref in (parent, candidate))
    followthrough = [binding_ref(item) for item in unit.input_bindings if item.role == "locator-followthrough"]
    if (proposed.skill_bank != previous.skill_bank.with_skill(skill) or parent == candidate
            or patch.parent_system_ref != parent or payload["condition"] not in CONDITIONS
            or payload["bank"] != proposed.skill_bank.model_dump(mode="json")
            or previous.content != proposed.content or patch.learning_unit_ids != (unit.learning_unit_id,)
            or not unit.supported_verification_refs or skill.learning_unit_ref != object_ref(unit)
            or skill.verified_feedback_refs != unit.supported_verification_refs
            or len(followthrough) != (1 if payload["condition"] == "S_long" else 0)):
        raise ValueError("TRANSFER_CANDIDATE_BINDING_MISMATCH")
    observation = json.loads(archive.read(followthrough[0])) if followthrough else None
    if observation and (observation["policy"] != FOLLOWTHROUGH
                        or observation["to_checkpoint"] == observation["from_checkpoint"] or not observation["uses"]):
        raise ValueError("TRANSFER_LONGITUDINAL_SIGNAL_MISMATCH")
    return previous, proposed, skill, unit, payload["condition"], observation


def inspect_arm(root, replay, receipt, target_ids, skill):
    artifacts = ArtifactRepository(root / "artifacts")
    sealed = _sealed_record(artifacts, "EPISODE-RECEIPT-" + receipt["run_id"])
    # ScheduleBlock predecessors are tuples in memory and JSON arrays after sealing.
    if canonical_sha256(receipt) != canonical_sha256(sealed):
        raise ValueError("SEALED_TRANSFER_ARM_MISMATCH")
    verify_trace_purpose(root, artifacts, receipt, ("D_accept",), live_use=True)
    frames = episode_frames(replay.harness, root, receipt, allow_trailing_calls=receipt["status"] == "PARTIAL")
    schedule = {cp: (parent, edge) for cp, parent, edge in replay.schedule.steps}
    memory = {}
    rows = {}
    for frame in frames:
        cp = frame.replay.checkpoint_ref.artifact_id
        parent, edge = schedule[cp]
        audit = verify_operation_checkpoint(replay.harness, memory[parent] if parent else None, frame,
                                            artifacts, receipt["decision_access"], transition=edge)
        memory[cp] = frame
        execution = frame.operation_execution
        application = execution["evidence_chronology"]["skill_application"]
        changes = {row["index"]: row for row in execution["changes"]}
        applied = [idx for idx in application["operation_indices"] if changes[idx]["component"] == "E"
                   and changes[idx]["status"] in {"APPLIED", "EXACT_EXISTING_REFERENCE"}]
        loaded = application["loaded_skill"] or {}
        rows[cp] = {"audit": audit, "ambiguities": sum(row["code"] == DEFECT for row in execution["operation_attempts"]),
                    "application": application, "applied_evidence_operations": applied,
                    "bound_application": loaded.get("skill_id") == skill.skill_id and bool(applied),
                    "completion": next(r["decision_completeness"] for r in receipt["checkpoints"] if r["checkpoint_id"] == cp)}
    return {"status": receipt["status"], "scheduled_complete": list(rows) == target_ids,
            "checkpoints": rows, "resource_use": receipt["resource_use"]}, memory


def compare(parent, candidate, before, after):
    complete = parent["scheduled_complete"] and candidate["scheduled_complete"]
    bound = any(row["bound_application"] for row in candidate["checkpoints"].values())
    improved, regressed, coverage = 0, 0, []
    if complete:
        for cp, old in parent["checkpoints"].items():
            current = candidate["checkpoints"][cp]
            improved += current["ambiguities"] < old["ambiguities"]
            regressed += current["ambiguities"] > old["ambiguities"] or (
                old["completion"] == "PASS" and current["completion"] != "PASS")
            previous, present = before[cp].memory.evidence, after[cp].memory.evidence
            quotes = {}
            for item in present:
                quotes.setdefault(item.permitted_citation_id, []).append(item.exact_quote)
            retained = sum(any(item.exact_quote in quote for quote in quotes.get(item.permitted_citation_id, ()))
                           for item in previous)
            coverage.append({"checkpoint": cp, "retained_baseline_excerpts": retained, "baseline_excerpts": len(previous)})
    preserved = bool(coverage) and all(row["retained_baseline_excerpts"] == row["baseline_excerpts"] for row in coverage)
    return {"complete": complete, "bound_application": bound, "improved_checkpoints": improved,
            "regressed_checkpoints": regressed, "baseline_coverage": coverage,
            "decision": "ACCEPT" if complete and bound and improved and not regressed and preserved else "REJECT"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--visibility-run", action="append", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    model_arguments(parser)
    dataset_argument(parser)
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    parent, candidate, skill, unit, condition, observation = candidate_strategy(args.candidate)
    path = private_destination(args.output)
    targets = []
    for source in args.visibility_run:
        replay = load_materialized(source, code_commit=git(ROOT, "rev-parse", "HEAD"))
        development_assignment(args.development_split, replay.archive.alias, "D_accept")
        ids = [cp for cp, _, _ in replay.schedule.steps][:args.limit]
        if not ids or replay.archive.alias in {item[0].archive.alias for item in targets}:
            raise ValueError("TRANSFER_REQUIRES_DISTINCT_ELIGIBLE_DEVELOPMENT_PATIENTS")
        targets.append((replay, ids))
    # Learning patients are identified by the exact immutable verification artifact.
    learning_archive = args.candidate.parent.parent / "artifacts"
    for verification_ref in unit.supported_verification_refs:
        verification = persisted(learning_archive, verification_ref.model_dump(mode="json"), VerificationRecord)
        if verification.status != "SUPPORTED":
            raise ValueError("TRANSFER_VERIFICATION_NOT_SUPPORTED")
        claim = persisted(learning_archive, verification.claim_ref.model_dump(mode="json"), FeedbackClaim)
        development_assignment(args.development_split, claim.patient_id, "D_evo")
        if claim.patient_id in {item[0].archive.alias for item in targets}:
            raise ValueError("TRANSFER_PATIENT_USED_FOR_LEARNING")
        if observation is not None and observation["from_checkpoint"] != claim.subject_ref.artifact_id:
            raise ValueError("TRANSFER_LONGITUDINAL_SIGNAL_MISMATCH")
    path.mkdir(mode=0o700, parents=True, exist_ok=False)
    manifest = {"policy": POLICY, "condition": condition, "parent": parent.ref.model_dump(mode="json"),
                "candidate": candidate.ref.model_dump(mode="json"), "model": args.model,
                "output_budget": args.max_output_tokens, "request_budget": args.max_calls,
                "targets": {r.archive.alias: [r.harness.development_release(cp)[1]["packet_sha256"] for cp in ids]
                            for r, ids in targets}}
    save_json(path / "preflight.json", manifest, immutable=True)

    def arm(replay, ids, label, strategy):
        root = path / replay.archive.alias / label
        try:
            receipt = run(replay, root, args, purpose="D_accept", condition=condition, strategy=strategy)
            return inspect_arm(root, replay, receipt, ids, skill)
        except Exception as exc:
            return {"status": "EXECUTION_OR_AUDIT_FAILED", "error": _safe_error(exc, ""),
                    "scheduled_complete": False, "checkpoints": {}}, {}

    results = {}
    with ThreadPoolExecutor(max_workers=2) as executor:
        for replay, ids in targets:
            prior = executor.submit(arm, replay, ids, "parent", parent)
            trial = executor.submit(arm, replay, ids, "candidate", candidate)
            baseline, before = prior.result()
            modified, after = trial.result()
            case = {"parent_run": baseline, "candidate_run": modified, "paired": compare(baseline, modified, before, after)}
            results[replay.archive.alias] = case
            save_json(path / replay.archive.alias / "comparison.json", case, immutable=True)
    accepted = all(r["paired"]["decision"] == "ACCEPT" for r in results.values())
    active = candidate if accepted else parent
    result = {"status": "ACCEPTED_TECHNICAL" if accepted else "REJECTED",
              "active": active.ref.model_dump(mode="json"), "cases": results,
              "preflight_sha256": canonical_sha256(manifest),
              "clinical": "PENDING"}
    archive = ArtifactRepository(path / "artifacts")
    source = ArtifactRepository(args.candidate.parent / "artifacts")
    body = json.loads(source.read(active.ref))
    if archive.put_immutable(body, artifact_id=active.ref.artifact_id, revision_id=active.ref.revision_id) != active.ref:
        raise ValueError("STRATEGY_COPY_CHANGED_IDENTITY")
    archive.put_immutable(result, artifact_id=SELECTION_ID, revision_id="1")
    save_json(path / "acceptance.json", result, immutable=True)
    print(json.dumps({"status": result["status"],
                      "autonomous_bound_applications": sum(r["paired"]["bound_application"] for r in results.values())}), flush=True)


if __name__ == "__main__":
    main()
