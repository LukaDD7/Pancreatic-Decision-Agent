"""Audit sealed Layer 2 traces and discover independently verifiable development feedback."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import time
from uuid import uuid4

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef
from pancreatic_agent.episode_construction.live import DEVELOPMENT_SCOPE, save_json
from pancreatic_agent.sequential.cognitive_audit import verify_operation_checkpoint
from pancreatic_agent.sequential.cognitive_verification import verify_cognitive_claims
from pancreatic_agent.sequential.critic_execution import DevelopmentCriticRunner, prepare_critic_case
from pancreatic_agent.sequential.episode_runner import model_usage
from pancreatic_agent.sequential.persistence import ArtifactRepository, RunRepository, utc_now
from pancreatic_agent.sequential.replay import object_ref, prepare_replay, release_episode

from .audit_cognitive_episode import episode_frames
from .materialized_repair import learn_locator, locator_followthrough, recorded_locator_case, repair_locator
from .materialized_replay import load_materialized
from .materialized_verification import resume_discovery, review_semantics
from .run_development_transition import _load, _safe_error
from .run_ebu_repair import _one, load_frame
from .run_longitudinal_development import new_adapter
from .run_materialized_replay import (
    DEFAULT_DATASET, dataset_argument, development_assignment, private_destination, provider_settings, source_arguments,
)


def _sealed_record(archive, identity, revision="1"):
    path = _one(archive.root / identity / revision)
    ref = ArtifactRef(artifact_id=identity, revision_id=revision, sha256=path.stem,
                      hash_domain="CANONICAL_JSON_SHA256", media_type="application/json")
    return json.loads(archive.read(ref))


def verify_trace_purpose(source, archive, receipt, purposes, *, live_use=False):
    with closing(RunRepository(source / "runs.sqlite3", archive, read_only=True)) as repo:
        run_id = receipt["run_id"]
        purpose = repo.run_purpose(run_id)
        if purpose not in purposes:
            raise ValueError("TRACE_DATASET_PURPOSE_NOT_PERMITTED")
        repo.authorize_model_invocation(run_id, receipt["patient_id"], purpose)
        if live_use:
            repo.current_run_authorization(run_id)


def _baseline_frames(replay, source, receipt, archive, schedule):
    independent = receipt["memory_method"] == "DECISION_OUTPUT_BINDINGS"
    if receipt["decision_access"] != ("FULL_HISTORY" if independent else "MEDIATED"):
        raise ValueError("BASELINE_ACCESS_MODE_MISMATCH")
    frames = {}
    for row in receipt["checkpoints"]:
        cp = row["checkpoint_id"]
        if cp in frames or cp not in schedule:
            raise ValueError("BASELINE_SCHEDULE_MISMATCH")
        parent, edge = (None, None) if independent else schedule[cp]
        if (row["parent_checkpoint_id"] != parent
                or row["edge_ref"] != (object_ref(edge).model_dump(mode="json") if edge else None)
                or parent is not None and parent not in frames):
            raise ValueError("BASELINE_SCHEDULE_MISMATCH")
        old = frames.get(parent)
        frame = load_frame(replay.harness, source, receipt["run_id"], cp)
        previous = {
            "previous_memory": old.memory if old else None, "previous_decision": old.plan if old else None,
            "commitments": old.commitments if old else (), "transition": edge,
        }
        packet_hash = frame.packet["packet_sha256"]
        prepare_replay(frame.replay, frame.release, packet_sha256=packet_hash, **previous)
        if (release_episode(frame.release) != replay.episode_id
                or frame.plan.checkpoint_ref != frame.release.checkpoint_ref
                or frame.memory.checkpoint_ref != frame.release.checkpoint_ref
                or frame.memory.episode_id != replay.episode_id
                or {frame.memory.patient_id, frame.plan.patient_id} != {replay.archive.alias}
                or {frame.replay.run_id, frame.memory.run_id, frame.plan.run_id} != {receipt["run_id"]}
                or frame.plan.input_packet_hash != packet_hash or frame.memory.input_packet_hash != packet_hash
                or frame.plan.memory_ref != object_ref(frame.memory)
                or row["decision_completeness"] != "PASS" or frame.decision.completeness_receipt.status != "PASS"):
            raise ValueError("BASELINE_EVIDENCE_OR_DECISION_BINDING_MISMATCH")
        archive.read(frame.plan.raw_output_ref)
        frames[cp] = frame
    return tuple(frames.values())


def load_trace(args, *, allow_baselines=False, purposes=("D_evo",), live_use=False):
    source = args.replay.resolve()
    receipt = _load(source / "episode_receipt.json")
    archive = ArtifactRepository(source / "artifacts")
    if receipt != _sealed_record(archive, "EPISODE-RECEIPT-" + receipt["run_id"]):
        raise ValueError("SEALED_EPISODE_RECEIPT_MISMATCH")
    verify_trace_purpose(source, archive, receipt, purposes, live_use=live_use)
    history = _load(source / "environment.json")
    method = receipt["memory_method"]
    if method != "OPERATIONS" and (not allow_baselines or method not in {"SNAPSHOT", "DECISION_OUTPUT_BINDINGS"}):
        raise ValueError("OPERATION_MEMORY_TRACE_REQUIRED")
    contract = receipt if method == "DECISION_OUTPUT_BINDINGS" else _sealed_record(
        archive, "EPISODE-RESUME-CONTRACT-" + receipt["run_id"])
    code_commit = contract["execution_provenance"]["git_head"]
    if live_use:
        assignment = development_assignment(getattr(args, "development_split", DEFAULT_DATASET),
                                             receipt["patient_id"], "D_evo")
        prior_assignment = contract["execution_provenance"].get("dataset_assignment")
        if prior_assignment is not None and assignment != prior_assignment:
            raise ValueError("ORIGINAL_DEVELOPMENT_DATASET_ROSTER_CHANGED")
    replay = load_materialized(args.visibility_run, requested=args.checkpoint,
                               review_paths=args.review, dispositions=args.dispositions, code_commit=code_commit)
    if replay.receipt != history or receipt["patient_id"] != replay.archive.alias or receipt["episode_id"] != replay.episode_id:
        raise ValueError("SEALED_MATERIALIZED_REPLAY_MISMATCH")
    schedule = {cp: (parent, edge) for cp, parent, edge in replay.schedule.steps}
    for row in receipt["checkpoints"]:
        step = "EPISODE-STEP-" + receipt["run_id"] + "-" + row["checkpoint_id"]
        if row != _sealed_record(archive, step):
            raise ValueError("SEALED_EPISODE_STEP_MISMATCH")
    if method != "OPERATIONS":
        frames = _baseline_frames(replay, source, receipt, archive, schedule)
        return replay, frames, archive, schedule, ()
    frames = episode_frames(replay.harness, source, receipt, allow_trailing_calls=receipt["status"] == "PARTIAL")
    by_id = {frame.replay.checkpoint_ref.artifact_id: frame for frame in frames}
    audits = []
    for frame in frames:
        cp = frame.replay.checkpoint_ref.artifact_id
        parent, edge = schedule[cp]
        audits.append(verify_operation_checkpoint(replay.harness, by_id[parent] if parent else None,
                                                  frame, archive, receipt["decision_access"], transition=edge))
    return replay, frames, archive, schedule, audits


def discover(replay, before, after, edge, archive, output, args):
    case = prepare_critic_case(replay.harness, edge, before, after, artifacts=archive)
    provider = provider_settings(args.critic_model)
    with closing(RunRepository(output / "runs.sqlite3", ArtifactRepository(output / "artifacts"))) as repo:
        critic = DevelopmentCriticRunner(case, repo, new_adapter(provider),
            run_id="materialized-critic-" + uuid4().hex, condition=args.condition, model=args.critic_model,
            created_at=utc_now(), code_commit=after.plan.producer.code_commit,
            max_output_tokens=args.max_output_tokens, timeout_seconds=480,
            focus="source-chronology" if args.focus == "chronology" else None,
            compact_actor_review=True,
            authorization_ref=DEVELOPMENT_SCOPE, authorization_expires_at=time.time() + 86400)
        critic.gateway.record_attempts = True
        try:
            summary, _, claims = critic.execute()
            results = verify_cognitive_claims(critic, case, claims, replay.harness, before, after, archive)
            semantic = {}
            pending = [claim for claim, record, _ in results if record is None]
            if pending and args.verifier_model:
                evaluation = review_semantics(case, repo, critic.condition, critic.run_id,
                                              critic.requests[0], critic.calls[0], pending, args, critic.code_commit,
                                              replay.harness.evidence_ledger(case.patient_id))
                save_json(output / "semantic_review.json", evaluation, immutable=True)
                semantic = evaluation["reviews"]
            return {"origin": "NATURAL", "summary": summary, "claims": [
                {"claim": claim.model_dump(mode="json"), "claim_ref": object_ref(claim).model_dump(mode="json"),
                 "verification": record.model_dump(mode="json") if record else None,
                 "status": record.status if record else "PENDING", "method": method,
                 "independent_model_review": semantic.get(claim.claim_id)}
                for claim, record, method in results]}
        except Exception as exc:
            save_json(output / "failure.json", {"status": "CRITIC_FAILED", "error": _safe_error(exc, provider.api_key),
                      "usage": model_usage(critic.calls)}, immutable=True)
            raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source_arguments(parser)
    dataset_argument(parser)
    parser.add_argument("--replay", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--index", type=int, default=2)
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--audit-only", action="store_true")
    operation.add_argument("--verify-discovery", type=Path, help="Read the sealed discovery without repeating it")
    operation.add_argument("--repair-locator", action="store_true")
    parser.add_argument("--learn", action="store_true")
    parser.add_argument("--learning-condition", choices=("S_single", "S_long"), default="S_single")
    parser.add_argument("--condition", choices=("F0", "F2"), default="F2")
    parser.add_argument("--focus", choices=("actor", "chronology"), default="actor")
    parser.add_argument("--critic-model", default="z-ai/glm-5.3")
    parser.add_argument("--verifier-model", help="Distinct model for development semantic review")
    parser.add_argument("--max-output-tokens", type=int, default=32768)
    args = parser.parse_args(argv)
    replay, frames, archive, schedule, audits = load_trace(args, live_use=not args.audit_only)
    output = private_destination(args.output)
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    save_json(output / "audit.json", {"checkpoints": audits, "clinical_review": "PENDING"}, immutable=True)
    print(json.dumps({"audited_checkpoints": len(audits), "clinical_review": "PENDING"}), flush=True)
    if args.audit_only:
        return
    if args.repair_locator:
        before, frame, edge = recorded_locator_case(frames, schedule)
        followthrough = None
        if args.learn and args.learning_condition == "S_long":
            followthrough = locator_followthrough(replay, frame, frames, schedule, archive)
            save_json(output / "locator_followthrough.json", followthrough, immutable=True)
        original = _load(args.replay / "episode_receipt.json")
        contract = _load(_one(args.replay / "artifacts" / ("EPISODE-RESUME-CONTRACT-" + original["run_id"]) / "1"))
        repaired, verified = repair_locator(replay, before, frame, edge, archive, output, contract, args.development_split)
        print(json.dumps({"repair": repaired["status"], "calls": repaired["resource_use"]["provider_calls"]}), flush=True)
        if args.learn and repaired["status"] == "REPAIRED":
            args.model, args.max_calls = contract["model"], 24
            candidate = learn_locator(replay, frame, repaired, verified, output / "learning", args,
                                      condition=args.learning_condition, contract=contract, origin=archive,
                                      followthrough=followthrough)
            print(json.dumps({"candidate": candidate.ref.artifact_id, "status": "PROPOSED"}), flush=True)
        return
    if not 2 <= args.index <= len(frames):
        raise ValueError("DISCOVERY_REQUIRES_A_REPLAYED_STATE_PARENT")
    after = frames[args.index - 1]
    parent, edge = schedule[after.replay.checkpoint_ref.artifact_id]
    if parent is None:
        raise ValueError("DISCOVERY_REQUIRES_A_REPLAYED_STATE_PARENT")
    before = next(row for row in frames if row.replay.checkpoint_ref.artifact_id == parent)
    if args.verify_discovery:
        if not args.verifier_model:
            raise ValueError("INDEPENDENT_VERIFIER_MODEL_REQUIRED")
        bundle, request, call, pending = resume_discovery(args.verify_discovery)
        case = prepare_critic_case(replay.harness, edge, before, after, artifacts=archive)
        with closing(RunRepository(output / "runs.sqlite3", ArtifactRepository(output / "artifacts"))) as repo:
            result = review_semantics(case, repo, args.condition, bundle["summary"]["run_id"],
                                      request, call, pending, args, after.plan.producer.code_commit,
                                      replay.harness.evidence_ledger(case.patient_id))
        save_json(output / "semantic_review.json", result, immutable=True)
        print(json.dumps({"model_judgments": len(result["reviews"]), "pending": len(result["pending"]),
                          "clinical_reference": "PENDING"}), flush=True)
        return
    findings = discover(replay, before, after, edge, archive, output, args)
    save_json(output / "discovery.json", findings, immutable=True)
    print(json.dumps({"claims": len(findings["claims"]),
                      "verified": sum(row["status"] == "SUPPORTED" for row in findings["claims"])}), flush=True)


if __name__ == "__main__":
    main()
