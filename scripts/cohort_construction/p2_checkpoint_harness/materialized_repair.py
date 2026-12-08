"""Reproduce a natural Memory locator defect and retry the original Actor locally."""

from contextlib import closing
from dataclasses import replace
import json
import time

from pancreatic_agent.contracts.pdac_v21.common import ActorType, ArtifactRef, DataOrigin
from pancreatic_agent.contracts.pdac_v21.experiments import FeedbackClaim, FeedbackKind, LearningUnit, VerificationRecord
from pancreatic_agent.episode_construction.live import DEVELOPMENT_SCOPE, save_json
from pancreatic_agent.sequential.belief_state import BELIEF_STATE_POLICY
from pancreatic_agent.sequential.chronology_evolution import generate_strategy
from pancreatic_agent.sequential.cognitive_commitments import binding
from pancreatic_agent.sequential.cognitive_episode import CognitiveEpisodeRunner, LOCATOR_PROMPT
from pancreatic_agent.sequential.cognitive_operations import (
    OperationError, SourcePermissions, ambiguous_quote_choices, apply_operations, bind_quote_occurrences,
    read_revisions, working_memory,
)
from pancreatic_agent.sequential.contracts import canonical_sha256, seal
from pancreatic_agent.sequential.critic import require_supported_verification
from pancreatic_agent.sequential.episode_runner import model_usage
from pancreatic_agent.sequential.evidence_chronology import separate_assessments
from pancreatic_agent.sequential.feedback import feedback_dedup_key
from pancreatic_agent.sequential.historical_evidence import HistoricalDialogue, HistoricalEvidence
from pancreatic_agent.sequential.memory_skills import SkillBank
from pancreatic_agent.sequential.persistence import ArtifactRepository, RunRepository
from pancreatic_agent.sequential.replay import object_ref, prepare_replay
from pancreatic_agent.sequential.technical_rsi import Budget, _generic, _request, strategy_version

from .materialized_strategy import read_strategy
from .run_ebu_repair import _one
from .run_development_transition import _safe_error
from .run_longitudinal_development import new_adapter
from .run_materialized_replay import make_runner, provider_settings

DEFECT = "QUOTE_OCCURRENCE_AMBIGUOUS"
LEARN = "PDAC21_LOCATOR_LEARNING_UNIT_V1"
SKILL_PATCH = "PDAC21_CHRONOLOGY_SKILL_PATCH_V1"
REPRODUCTION = "PDAC21-materialized-locator-reproduction-v1"
FOLLOWTHROUGH = "PDAC21-materialized-locator-followthrough-v1"


class RepairArtifacts(ArtifactRepository):
    """Write to the repair branch and resolve sealed historical state from its origin."""

    def __init__(self, root, origin):
        super().__init__(root)
        self.origin = origin

    def read(self, ref, access=None, ledger=None):
        try:
            return super().read(ref, access, ledger)
        except FileNotFoundError:
            return self.origin.read(ref, access, ledger)


def recorded_locator_case(frames, schedule):
    for frame in frames:
        execution = frame.operation_execution
        if execution.get("locator_repair") and any(row["code"] == DEFECT for row in execution["operation_attempts"]):
            cp = frame.replay.checkpoint_ref.artifact_id
            parent, edge = schedule[cp]
            before = next((row for row in frames if row.replay.checkpoint_ref.artifact_id == parent), None)
            return before, frame, edge
    raise ValueError("NO_NATURAL_LOCATOR_REJECTION_IN_AUDITED_TRACE")


def locator_followthrough(replay, frame, frames, schedule, archive):
    """Bind the next checkpoint's observed use or withholding of the same locator anchor."""
    cp = frame.release.checkpoint_ref.artifact_id
    successor = next((row for row in frames if schedule[row.release.checkpoint_ref.artifact_id][0] == cp), None)
    if successor is None or successor.replay.previous_memory_ref != object_ref(frame.memory):
        raise ValueError("LONGITUDINAL_LOCATOR_SIGNAL_REQUIRES_OBSERVED_STATE_PARENT")
    old = read_revisions(frame.memory, archive.read)
    current = read_revisions(successor.memory, archive.read)
    snapshot = replay.harness.get_snapshot(successor.release.checkpoint_ref.artifact_id)["snapshot"]
    scope = SourcePermissions(successor.release, snapshot, replay.harness.evidence_ledger(frame.memory.patient_id))
    visible = working_memory(successor.memory, current, scope, typed=True).ids
    execution = frame.operation_execution
    indices = {row["operation_index"] for row in execution["operation_attempts"] if row["code"] == DEFECT}
    observations = []
    for change in execution["changes"]:
        if change["index"] not in indices or change["component"] != "E" or change["after_ref"] is None:
            continue
        ref = ArtifactRef.model_validate(change["after_ref"])
        identity = ref.artifact_id
        prior = old[identity]
        if prior.ref() != ref or prior != current.get(identity):
            continue
        dependent = [item for item in current.values()
                     if item.component in {"B", "U"} and ref in item.evidence_revision_refs]
        visible_dependents = [item for item in dependent if item.object_id in visible]
        in_plan = identity in successor.plan.supporting_evidence_refs or any(
            identity in action.evidence_refs for action in successor.plan.actions)
        permitted = scope.permits(prior.source)
        if permitted and identity in visible and (visible_dependents or in_plan):
            consequence, affected = "PERMITTED_AND_USED", visible_dependents
        elif not permitted and identity not in visible and dependent and not visible_dependents and not in_plan:
            consequence, affected = "WITHHELD_WITH_DEPENDENCIES", dependent
        else:
            continue
        observations.append({"evidence_ref": ref.model_dump(mode="json"), "consequence": consequence,
                             "cognition_refs": [item.ref().model_dump(mode="json") for item in affected],
                             "plan_cites_evidence": in_plan})
    if not observations:
        raise ValueError("NO_OBSERVED_DOWNSTREAM_LOCATOR_CONSEQUENCE")
    return {"policy": FOLLOWTHROUGH, "from_checkpoint": cp,
            "to_checkpoint": successor.release.checkpoint_ref.artifact_id,
            "from_memory": object_ref(frame.memory).model_dump(mode="json"),
            "to_memory": object_ref(successor.memory).model_dump(mode="json"),
            "to_plan": object_ref(successor.plan).model_dump(mode="json"),
            "uses": observations}


def reconstruct_locator(runner, frame, previous, artifacts, bank):
    release = frame.release
    scope = runner._scope(release)
    revisions = read_revisions(previous, artifacts.read)
    aliases = runner._citation_aliases(release)
    history = HistoricalDialogue(HistoricalEvidence(runner.harness, scope, frame.memory.episode_id),
                                 skills=bank.discover("MEMORY", has_previous_memory=previous is not None),
                                 focused=runner.focused_dialogue)
    execution = frame.operation_execution
    raw_ref = ArtifactRef.model_validate(execution["proposal_ref"])
    proposal = json.loads(artifacts.read(raw_ref))
    for request, call in zip(frame.requests, frame.calls, strict=True):
        if call.raw_content_sha256 == raw_ref.sha256 and call.parsed_json == proposal:
            break
        if call.status == "TOOL_CALLS":
            history.receive(request, call)
    else:
        raise ValueError("ORIGINAL_ACTOR_REPLY_NOT_FOUND")
    core, _, _, _ = separate_assessments(proposal)
    locator_sources = {**aliases, **{key: span.citation for key, span in history.citations.items()}}
    choices = ambiguous_quote_choices(core, locator_sources, typed=True)

    def apply(body):
        operations, assessments, application, moves = separate_assessments(body)
        applied = apply_operations(previous, revisions, operations, scope=scope, aliases=aliases,
                                   historical_aliases=history.citations, run_id=frame.memory.run_id,
                                   policy=BELIEF_STATE_POLICY, quote_layout_policy=execution.get("quote_layout_policy"))
        chronology = history.chronology_receipt(applied, assessments, application, previous, revisions, aliases, moves=moves)
        return applied, chronology

    failure = next(row for row in execution["operation_attempts"] if row["invocation_id"] == call.invocation_id)
    try:
        apply(proposal)
    except OperationError as error:
        if (error.code != DEFECT or failure["code"] != DEFECT or error.index != failure["operation_index"]
                or error.index not in {row["operation_index"] for row in choices}):
            raise ValueError("LOCATOR_REJECTION_DID_NOT_REPRODUCE") from error
    else:
        raise ValueError("LOCATOR_REJECTION_DID_NOT_REPRODUCE")
    repaired = execution["locator_repair"]
    original_locator, original_reply = next((req, result) for req, result in zip(frame.requests, frame.calls, strict=True)
                                             if req.request_id == repaired["request_id"])
    if (json.loads(original_locator.messages[1].content) != {"ambiguous_quotes": choices}
            or bind_quote_occurrences(proposal, original_reply.parsed_json, choices) != repaired["effective_proposal"]):
        raise ValueError("ORIGINAL_LOCATOR_PROJECTION_CHANGED")
    return raw_ref, proposal, choices, apply, original_locator, failure, call


def verify_locator(runner, frame, raw_ref, choices, failure, source_call, original_locator):
    identity = "LOCATOR-CLAIM-" + raw_ref.sha256[:24]
    proof = runner._store({"rejected_proposal": raw_ref.model_dump(mode="json"),
        "fixed_release": object_ref(frame.release).model_dump(mode="json"),
        "fixed_replay_input_sha256": frame.replay.exact_input_sha256,
        "rejection": {key: failure[key] for key in ("ref", "code", "operation_index")},
        "original_request_sha256": source_call.request_sha256, "occurrence_counts": [
            [row["operation_index"], len(row["options"])] for row in choices],
        "locator_request_sha256": canonical_sha256(original_locator.model_dump(mode="json"))}, identity + "-PROOF")
    claim = seal(FeedbackClaim(object_id=identity, revision_id="1", parent_revision_id=None,
        created_at=runner.clock(), producer=runner._producer(ActorType.PROGRAM, "memory-operation-runtime"),
        input_bindings=(), claim_id=identity, patient_id=frame.memory.patient_id, episode_id=frame.memory.episode_id,
        subject_ref=frame.memory.checkpoint_ref, subject_object_id=frame.operation_execution["proposal"]["operations"][
            failure["operation_index"]]["target"], defect_type=DEFECT, feedback_kind=FeedbackKind.FACT,
        field_path=f'/operations/{failure["operation_index"]}/changes/occurrence',
        claim="The Memory proposal used a repeated quotation without a disambiguating location.",
        evidence_refs=(proof,), expected_local_change="Bind the intended occurrence using the permitted source.",
        critic_version="operation-runtime", critic_input_sha256=source_call.request_sha256, condition="F0",
        dedup_key="pending", data_origin=frame.memory.data_origin))
    claim = seal(claim.model_copy(update={"dedup_key": feedback_dedup_key(claim)}))
    verifier = runner._store({"version": REPRODUCTION, "check": "Replay rejected operation and enumerate exact matches."},
                             REPRODUCTION)
    verified = seal(VerificationRecord(object_id="VERIFIED-" + identity, revision_id="1", parent_revision_id=None,
        created_at=runner.clock(), producer=runner._producer(ActorType.PROGRAM, "independent-operation-reproduction"),
        input_bindings=(), claim_ref=object_ref(claim), status="SUPPORTED", verifier_type="INDEPENDENT_PROGRAM",
        verifier_ref=verifier, reference_ref=proof, reason="REJECTION_REPRODUCED_WITH_MULTIPLE_PERMITTED_OCCURRENCES",
        evidence_refs=(proof,), blinded_to_critic_rationale=True, data_origin=frame.memory.data_origin))
    require_supported_verification(claim, verified, permitted_verifier_refs=(verifier,), require_blinded_verifier=True)
    runner._store(claim, identity)
    runner._store(verified, verified.object_id)
    return raw_ref, verified


def repair_locator(replay, before, frame, edge, archive, output, contract, development_split):
    cfg = contract["model_config"]
    provider = provider_settings(contract["model"])
    if cfg["provider_thinking"] != provider.thinking or cfg["temperature"] != 0 or not cfg["fresh_client_per_request"]:
        raise ValueError("ORIGINAL_ACTOR_PROVIDER_CONFIGURATION_CHANGED")
    execution = frame.operation_execution
    bank_ref = ArtifactRef.model_validate(execution["historical_retrieval"]["skill_bank_ref"])
    bank = SkillBank.model_validate_json(archive.read(bank_ref), strict=True)
    from types import SimpleNamespace
    args = SimpleNamespace(model=contract["model"], max_output_tokens=cfg["max_output_tokens"],
                           max_calls=24, development_split=development_split)
    artifacts = RepairArtifacts(output / "artifacts", archive)
    with closing(RunRepository(output / "runs.sqlite3", artifacts)) as repo:
        template = make_runner(replay, output, repo, provider, args)
        settings = replace(template.settings, run_id=frame.replay.run_id, condition=contract["condition"] if
            "condition" in contract else contract["execution_provenance"].get("active_strategy_condition", "S0"),
            system_version=frame.memory.system_version,
            timeout_seconds=cfg["timeout_seconds"])
        runner = CognitiveEpisodeRunner(replay.harness, settings, repo, new_adapter(provider),
            historical_retrieval=True, skill_bank=bank, focused_dialogue=contract.get("focused_dialogue", False),
            quote_layout_policy=contract.get("quote_layout_policy"),
            withheld_scope_projection=contract.get("withheld_scope_projection"),
            memory_strategy=contract["memory_strategy"], decision_strategy=contract["decision_strategy"])
        runner.gateway.record_attempts = True
        previous = before.memory if before else None
        cp = frame.replay.checkpoint_ref.artifact_id
        bundle = prepare_replay(frame.replay, frame.release, packet_sha256=frame.packet["packet_sha256"],
            previous_memory=previous, previous_decision=before.plan if before else None,
            commitments=before.commitments if before else (), transition=edge)
        raw_ref, proposal, choices, apply, request, failure, source_call = reconstruct_locator(runner, frame, previous, archive, bank)
        if (canonical_sha256(runner.decision_prompt) != contract["decision_prompt_sha256"]
                or request.model != settings.model or request.max_output_tokens != settings.max_output_tokens
                or request.timeout_seconds != settings.timeout_seconds or request.messages[0].content != LOCATOR_PROMPT):
            raise ValueError("ORIGINAL_ACTOR_CONFIGURATION_CHANGED")
        _, verified = verify_locator(runner, frame, raw_ref, choices, failure, source_call, request)
        save_json(output / "verification.json", verified.model_dump(mode="json"), immutable=True)
        ids = [before.release.checkpoint_ref.artifact_id, cp] if before else [cp]
        repo.ensure_run(settings.run_id, settings.patient_id, "D_evo", max_model_requests=settings.max_model_requests)
        runner._authorize_run(ids)
        runner._request_releases = (before.release, frame.release) if before else (frame.release,)
        result = {"origin": "NATURAL_ACTOR_OUTPUT", "target": DEFECT,
                  "verification_ref": object_ref(verified).model_dump(mode="json"),
                  "fixed_release": object_ref(frame.release).model_dump(mode="json"),
                  "fixed_state_parent": frame.replay.previous_memory_ref.model_dump(mode="json") if before else None,
                  "fixed_replay_input_sha256": frame.replay.exact_input_sha256,
                  "same_model": settings.model, "clinical_evaluation": "PENDING"}
        try:
            reply = runner._call(request)
            effective = bind_quote_occurrences(proposal, reply.parsed_json, choices)
            applied, chronology = apply(effective)
            expected = execution["locator_repair"]["effective_proposal"]
            same_occurrences = effective == expected
            expected_applied, _ = apply(expected)
            # The comparator was a previous locator choice, without clinical adjudication.
            # Different exact occurrences can propagate new provenance versions to dependent B/U.
            # Keep all clinical statements and operation outcomes fixed and record that drift separately.
            preserved = applied.components == expected_applied.components and all(
                (a["status"], a["operation"], a["target"]) == (b["status"], b["operation"], b["target"])
                for a, b in zip(applied.changes, expected_applied.changes, strict=True)
            )
            changed_revisions = sum(version != expected_applied.revisions[key]
                                    for key, version in applied.revisions.items()) if preserved else None
            result.update(defect_corrected=True, same_occurrences=same_occurrences, non_target_preserved=preserved,
                          changed_dependency_revisions=changed_revisions,
                          clinical_anchor_equivalence="PENDING" if not same_occurrences else "SAME_AS_REPLAY")
            memory, execution_result = runner._persist_applied_memory(cp, bundle, applied, runner._raw_output(reply), effective,
                repair_parent=frame.memory, chronology=chronology)
            decision, _, _ = runner.run_decision(cp, bundle, frame.packet, memory)
            runner._store(decision.plan, decision.plan.object_id, decision.plan.revision_id)
            for item in decision.commitments:
                runner._store(item, item.object_id, item.revision_id)
            result.update(status="REPAIRED" if preserved else "TECHNICALLY_BOUND_REVIEW_REQUIRED",
                memory_ref=object_ref(memory).model_dump(mode="json"), operation_execution_ref=execution_result["execution_ref"],
                plan_ref=object_ref(decision.plan).model_dump(mode="json"),
                decision_completeness=decision.completeness_receipt.status,
                mode_retained=decision.plan.mode == frame.plan.mode,
                action_codes_retained=sorted(item.action_code for item in decision.plan.actions) ==
                                      sorted(item.action_code for item in frame.plan.actions),
                model_reply=reply.model_dump(mode="json"))
        except Exception as error:
            result.update(status="REPAIR_NOT_COMPLETED", error=_safe_error(error, provider.api_key))
        result["resource_use"] = model_usage(runner._all_calls)
        save_json(output / "repair.json", result, immutable=True)
    return result, verified


def learn_locator(replay, frame, repair, verified, output, args, *, condition, contract, origin, followthrough=None):
    if (repair["status"] != "REPAIRED" or repair["decision_completeness"] != "PASS"
            or not repair["non_target_preserved"] or repair["verification_ref"] != object_ref(verified).model_dump(mode="json")):
        raise ValueError("LEARNING_REQUIRES_VERIFIED_AND_SUCCESSFULLY_REPAIRED_ACTOR_OUTPUT")
    if (condition == "S_long") != (followthrough is not None):
        raise ValueError("LOCATOR_LEARNING_CONDITION_AND_FEEDBACK_MISMATCH")
    provenance = contract["execution_provenance"]
    parent_ref = provenance.get("active_strategy_ref")
    parent = read_strategy(origin, ArtifactRef.model_validate(parent_ref)) if parent_ref else None
    original_bank = SkillBank.model_validate_json(origin.read(ArtifactRef.model_validate(contract["skill_bank_ref"])))
    if parent and (parent.ref.sha256 != frame.memory.system_version or parent.skill_bank != original_bank
                   or parent.content != contract["memory_strategy"] or provenance["active_strategy_condition"] != condition):
        raise ValueError("LEARNING_PARENT_DOES_NOT_MATCH_EXECUTED_STRATEGY")
    if not parent and (original_bank.skills or contract["memory_strategy"]):
        raise ValueError("LEARNING_PARENT_REQUIRES_ACTIVE_STRATEGY_ARTIFACT")
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    provider = provider_settings(args.model)
    with closing(RunRepository(output / "runs.sqlite3", ArtifactRepository(output / "artifacts"))) as repo:
        runner = make_runner(replay, output, repo, provider, args, condition=condition, strategy=parent)
        cp = frame.replay.checkpoint_ref.artifact_id
        runner._replay(cp, None, None)
        repo.ensure_run(runner.settings.run_id, runner.settings.patient_id, "D_evo",
                        max_model_requests=runner.settings.max_model_requests)
        runner._authorize_run([cp], extra_contracts=(LEARN, SKILL_PATCH))
        parent = parent or strategy_version(runner, "", "S0", skill_bank=runner.skill_bank)
        repaired_ref = runner._store(repair, "VERIFIED-ACTOR-RETRY")
        runner._store(verified, verified.object_id)
        # Only case-free descriptions cross into the modifier.
        observed = {"trigger": "A clinically relevant quotation occurs more than once in a permitted source.",
                    "failure": "The evidence operation did not distinguish the intended occurrence.",
                    "successful_repair": "The original Memory actor bound an allowed occurrence while preserving accepted clinical statements.",
                    "limits": "Exact binding was verified. Clinical correctness and transfer still require evaluation."}
        learning_bindings = (binding("actor-retry", repaired_ref),)
        if followthrough is not None:
            proof = runner._store(followthrough, FOLLOWTHROUGH)
            learning_bindings += (binding("locator-followthrough", proof),)
            consequences = {item["consequence"] for item in followthrough["uses"]}
            observed["longitudinal_observation"] = [
                detail for kind, detail in (
                    ("PERMITTED_AND_USED", "The unchanged observation still had a permitted anchor at the next "
                     "checkpoint and supported cognition or a decision there."),
                    ("WITHHELD_WITH_DEPENDENCIES", "At the next checkpoint the exact earlier anchor was outside "
                     "the evidence permission. The program withheld it and the cognition still depending on it. "
                     "Earlier incorporation could not establish current availability."),
                ) if kind in consequences
            ]
        _, call = _request(runner, LEARN, "Use the verified failure and successful retry to derive a reusable Memory skill. "
            "Return a JSON object with problem_pattern, evidence_scope, transferable_rule and hypothesis. "
            "Use concise English without digits, identifiers, dates or examples.", observed, maximum=args.max_output_tokens)
        fields = ("problem_pattern", "evidence_scope", "transferable_rule", "hypothesis")
        if set(call.parsed_json) != set(fields):
            raise ValueError("LOCATOR_LEARNING_UNIT_RESPONSE_INVALID")
        lesson = {key: _generic(call.parsed_json[key], maximum=650) for key in fields}
        generation = runner._store(call, call.invocation_id, "model-result")
        identity = "LOCATOR-LU-" + generation.sha256[:24]
        unit = seal(LearningUnit(object_id=identity, revision_id="1", parent_revision_id=None, created_at=runner.clock(),
            producer=runner._producer(ActorType.MODEL, "locator-learning-unit-generator"),
            input_bindings=(*learning_bindings, binding("generation", generation)),
            learning_unit_id=identity, source_dataset="D_evo", supported_verification_refs=(object_ref(verified),),
            patient_fact_refs=(verified.claim_ref,), data_origin=DataOrigin.REAL_CLINICAL,
            **{key: lesson[key] for key in fields[:3]}))
        runner._store(unit, identity)
        instruction = (
            "Teach the Memory Agent to finish its usual evidence assessment and then check the binding of "
            "only quotations that actually repeat in the same licensed passage. Keep the set of clinically relevant "
            "observations and their other fields. Prefer specifying the intended occurrence while retaining the original "
            "verbatim quotation. Avoid a new evidence search unless occurrence identity requires it. "
            "The trigger should distinguish repeated quotation candidates from normal clinical repetition, and can apply "
            "at the first checkpoint. Loading remains optional."
        )
        if followthrough is not None:
            instruction += (" When an anchor already identifies the same observation in permitted prior memory, "
                            "carry it forward. If permission has changed, verify any new support independently. "
                            "A matching phrase alone does not establish observation identity.")
        patch, candidate, skill = generate_strategy(runner, parent, unit, lesson, Budget(), "SKILL",
            task_instruction=instruction,
            maximum=args.max_output_tokens)
        payload = {"parent": parent.ref.model_dump(mode="json"),
            "candidate": candidate.ref.model_dump(mode="json"), "patch": patch.model_dump(mode="json"),
            "learning_unit": unit.model_dump(mode="json"), "skill": skill.model_dump(mode="json"),
            "bank": candidate.skill_bank.model_dump(mode="json"), "condition": condition,
            "resource_use": model_usage(runner._all_calls)}
        runner._store(payload, "MATERIALIZED-STRATEGY-CANDIDATE")
        save_json(output / "candidate.json", payload, immutable=True)
        return candidate
