"""Run PDAC v2.1 on exact Layer 1 materialized development packets."""

import argparse
from copy import deepcopy
from contextlib import closing
import json
from pathlib import Path
import time
from urllib.parse import urlsplit
from uuid import uuid4

from pancreatic_agent.contracts.pdac_v21.common import ActorType, FreezeStatus, ModelMessage, Producer
from pancreatic_agent.contracts.pdac_v21.experiments import ExperimentDefinition
from pancreatic_agent.contracts.pdac_v21.memory_decision import ActionInstance
from pancreatic_agent.episode_construction.budget import EpisodeExecutionProfile
from pancreatic_agent.episode_construction.live import DEVELOPMENT_SCOPE, save_json
from pancreatic_agent.sequential.ablation import ABLATION_POLICY, DECISION_FIELDS, AblationTransitionRunner
from pancreatic_agent.sequential.belief_state import BELIEF_STATE_POLICY
from pancreatic_agent.sequential.cognitive_episode import CognitiveEpisodeRunner
from pancreatic_agent.sequential.contracts import (
    ContractValidationError,
    canonical_json,
    canonical_sha256,
    seal,
    validate_object,
)
from pancreatic_agent.sequential.development import (
    DevelopmentCheckpointResult,
    DevelopmentReplayError,
    DevelopmentReplaySettings,
)
from pancreatic_agent.sequential.cognitive_operations import QUOTE_LAYOUT_POLICY, UNSCOPED_REFRESH_PROJECTION
from pancreatic_agent.sequential.episode_runner import EpisodeRunner, EpisodeSchedule, model_usage
from pancreatic_agent.sequential.historical_evidence import HISTORICAL_S0
from pancreatic_agent.sequential.memory_skills import SkillBank
from pancreatic_agent.sequential.persistence import ArtifactRepository, RunRepository, utc_now
from scripts.cohort_construction.model_api import load_boyu_settings

from .materialized_replay import load_materialized
from .materialized_strategy import active_strategy, retain_strategy
from .run_batch_environment_review import ROOT
from .run_batch_validation import file_hash, git
from .run_development_transition import _safe_error
from .run_longitudinal_development import new_adapter


ACTOR_MODEL = "deepseek-v4-pro-0813"
PROVIDER_HOST = "apicz.boyuerichdata.com"
DEFAULT_DATASET = ROOT / "private/layer23-development-datasets.json"


class FullHistoryEpisodeRunner(EpisodeRunner, AblationTransitionRunner):
    """Use the Z0 Decision contract with only the current CP's released history."""

    def _request(self, *args, **kwargs):
        base = AblationTransitionRunner._request(self, *args, **kwargs)
        original = json.loads(base.messages[1].content)
        visible = {key: original[key] for key in ("task", "action_space")}
        visible["permitted_citations"] = [
            {"citation_id": row["citation_id"], "exact_quote": row["exact_quote"]}
            for row in original["permitted_citations"]]
        prompt = (base.messages[0].content +
                  "\nFor this full-history task, a permitted citation_id can be referenced directly in evidence fields. "
                  "Return the JSON envelope with decisions and local bindings. Use these exact action field names "
                  "for every action: " + ", ".join(ActionInstance.model_fields) + ". "
                  "Refer to a local question using its declared uncertainty_id.")
        return base.model_copy(update={
            "request_id": "REQ-" + canonical_sha256([base.request_id, visible, prompt])[:32],
            "messages": (ModelMessage(role="system", content=prompt),
                         ModelMessage(role="user", content=canonical_json(visible))),
        })

    @staticmethod
    def _wire_error(envelope):
        if envelope is None:
            return "Z_DECISION_WIRE_CONTRACT_INVALID"
        actions = envelope["decision"].get("actions")
        if not isinstance(actions, list):
            return "DECISION_ACTIONS_MUST_BE_ARRAY"
        for index, action in enumerate(actions, 1):
            try:
                validate_object(ActionInstance, action, external=True)
            except ContractValidationError:
                return f"Action {index} does not satisfy the action contract"
        return None

    @staticmethod
    def _decision_envelope(wire):
        if not isinstance(wire, dict) or not isinstance(wire.get("decision"), dict):
            return None
        required = {"decision", "local_evidence", "local_uncertainties"}
        extra = set(wire) - required
        decision = wire["decision"]
        if (not required <= set(wire) or extra - set(DECISION_FIELDS)
                or any(key in decision and wire[key] != decision[key] for key in extra)
                or set(decision) - set(DECISION_FIELDS)
                or any(not isinstance(wire[key], list) for key in required - {"decision"})):
            return None
        return deepcopy({"decision": {**decision, **{key: wire[key] for key in extra}},
                         "local_evidence": wire["local_evidence"], "local_uncertainties": wire["local_uncertainties"]})

    def _call_decision_wire(self, request, bundle):
        call = self._call(request)
        error = self._wire_error(self._decision_envelope(call.parsed_json))
        if error is None:
            return [request], [call]
        self._raw_output(call)
        visible = json.loads(request.messages[1].content)
        visible["your_draft"] = call.parsed_json
        prompt = (request.messages[0].content +
                  "\nValidation issue: " + error + ". Re-encode your draft using the specified decision and binding fields. Keep valid "
                  "actions, clinical conditions and evidence. Put commitments, alternative_pathway and "
                  "reassessment_plan inside decision. Use actions for information acquisition. Supply "
                  "supporting_evidence_refs and unresolved_issue_refs as references to the permitted material "
                  "or declared local bindings. Do not add a rationale or evidence_to_obtain property.")
        corrected = request.model_copy(update={
            "request_id": "REQ-" + canonical_sha256([request.request_id, call.invocation_id, "decision-envelope"])[:32],
            "messages": (ModelMessage(role="system", content=prompt),
                         ModelMessage(role="user", content=canonical_json(visible))),
        })
        retry = self._call(corrected)
        if self._wire_error(self._decision_envelope(retry.parsed_json)) is not None:
            self._raw_output(retry)
            raise DevelopmentReplayError("Z_DECISION_WIRE_CONTRACT_INVALID")
        return [request, corrected], [call, retry]

    def _project_decision_bindings(self, wire, bundle):
        """Resolve a direct citation reference to its exact permitted passage."""
        effective = self._decision_envelope(wire)
        if effective is None:
            return wire
        decision = effective["decision"]
        fields = [(decision, "supporting_evidence_refs")]
        fields += [(row, "evidence_refs") for row in decision.get("actions", ())]
        fields += [(row, "support_evidence_ids") for row in effective["local_uncertainties"]]
        fields += [(row, "depends_on_evidence_ids") for row in decision.get("commitments", ())]
        citations = {row.citation_id: row for row in bundle.release.permitted_citations}
        existing = {row["model_evidence_id"] for row in effective["local_evidence"]}
        bound = {}
        for row, key in fields:
            if not isinstance(row.get(key), list):
                continue
            for index, identifier in enumerate(row[key]):
                if not isinstance(identifier, str) or identifier in existing or identifier not in citations:
                    continue
                if identifier not in bound:
                    citation = citations[identifier]
                    bound[identifier] = "SOURCE-" + canonical_sha256(identifier)[:24]
                    if bound[identifier] in existing:
                        raise ValueError("FULL_HISTORY_SOURCE_BINDING_ID_COLLISION")
                    effective["local_evidence"].append({
                        "model_evidence_id": bound[identifier], "permitted_citation_id": identifier,
                        "exact_quote": citation.exact_quote, "reported_clinical_object": "Cited clinical passage",
                        "assertion_state": "INDETERMINATE", "availability_understanding": "UNKNOWN",
                    })
                row[key][index] = bound[identifier]
        for commitment in decision.get("commitments", ()):
            for predicate in commitment.get("predicates", ()):
                if predicate.get("subject") in bound:
                    predicate["subject"] = bound[predicate["subject"]]
        return effective

    def _execute_checkpoint(self, cp_id, previous, transition, delta):
        if previous is not None or transition is not None:
            raise ValueError("FULL_HISTORY_REQUIRES_INDEPENDENT_CHECKPOINTS")
        release, packet, bundle = self._replay(cp_id, None, None)
        decision, bindings, requests, calls = self._execute_decision(cp_id, bundle, packet, None, None)
        result = DevelopmentCheckpointResult(release, packet, bundle.replay, bindings, decision,
                                             requests, calls, (), bindings)
        self._persist_checkpoint_inputs(result)
        return result

    def _run_metadata(self):
        return {"memory_method": "DECISION_OUTPUT_BINDINGS", "decision_access": "FULL_HISTORY",
                "model": self.settings.model, "max_output_tokens": self.settings.max_output_tokens,
                "max_model_requests": self.settings.max_model_requests,
                "execution_provenance": self.settings.execution_provenance}


def provider_settings(model):
    provider = load_boyu_settings(ROOT, default_model=model or ACTOR_MODEL)
    if urlsplit(provider.api_url).hostname != PROVIDER_HOST:
        raise ValueError("PROVIDER_ENDPOINT_OUTSIDE_DEVELOPMENT_AUTHORIZATION")
    return provider


def private_destination(path):
    path = path.resolve()
    if path.is_relative_to(ROOT) and not path.is_relative_to(ROOT / "private"):
        raise ValueError("DEVELOPMENT_OUTPUT_MUST_BE_PRIVATE")
    return path


def development_assignment(path, patient, purpose):
    """Check the coordinator's private patient roster before any model use."""
    body = json.loads(private_destination(path).read_text(encoding="utf-8"))
    allowed = {"D_evo", "D_accept", "D_cal", "D_transfer", "D_locked", "D_external"}
    if not isinstance(body, dict) or set(body) - allowed or not {"D_evo", "D_accept"} <= body.keys():
        raise ValueError("INVALID_DEVELOPMENT_DATASET_ROSTER")
    assignments = {}
    for role, members in body.items():
        if not isinstance(members, list):
            raise ValueError("INVALID_DEVELOPMENT_DATASET_ROSTER")
        for member in members:
            if not isinstance(member, str) or not member.strip() or member in assignments:
                raise ValueError("DEVELOPMENT_DATASETS_MUST_BE_PATIENT_DISJOINT")
            assignments[member] = role
    if purpose not in {"D_evo", "D_accept"} or assignments.get(patient) != purpose:
        raise ValueError("DEVELOPMENT_PATIENT_OUTSIDE_DATASET_PURPOSE")
    return {"purpose": purpose, "roster_sha256": canonical_sha256(body)}


def dataset_argument(parser):
    parser.add_argument("--development-split", type=Path, default=DEFAULT_DATASET,
                        help="Private JSON roster of disjoint patient assignments")


def make_runner(replay, root, repo, provider, args, *, purpose="D_evo", condition="S0", strategy=None,
                decision_strategy="", progress=None):
    assignment = development_assignment(getattr(args, "development_split", DEFAULT_DATASET), replay.archive.alias, purpose)
    adapter = new_adapter(provider)
    profile = EpisodeExecutionProfile.for_development(adapter, args.model or provider.model,
        max_output_tokens=args.max_output_tokens, http_max_attempts=1)
    provenance = {
        "materialization_sha256": replay.receipt["episode_sha256"],
        "git_head": git(ROOT, "rev-parse", "HEAD"),
        "execution_sha256": {str(path.relative_to(ROOT)): file_hash(path) for path in (
            Path(__file__), Path(__file__).with_name("materialized_replay.py"),
            *(ROOT / "pancreatic_agent/sequential").glob("*.py"),
        )},
        "provider": PROVIDER_HOST, "development_scope": DEVELOPMENT_SCOPE, "dataset_assignment": assignment,
    }
    if strategy is not None:
        provenance["active_strategy_ref"] = strategy.ref.model_dump(mode="json")
        provenance["active_strategy_condition"] = condition
    full_history = condition == "FULL_HISTORY"
    settings = DevelopmentReplaySettings(
        run_id=f"{condition}-{uuid4().hex}", patient_id=replay.harness.case_id, episode_id=replay.episode_id,
        model=args.model or provider.model, system_version=strategy.ref.sha256 if strategy else HISTORICAL_S0,
        memory_policy_version=ABLATION_POLICY if full_history else BELIEF_STATE_POLICY, code_commit=provenance["git_head"],
        provider_thinking=provider.thinking, provider_fresh_client_per_request=True,
        max_output_tokens=profile.budget.max_output_tokens, timeout_seconds=profile.timeout_seconds,
        max_model_requests=args.max_calls or max(64, 14 * len(replay.schedule.steps)),
        execution_provenance=provenance, condition="Z0" if full_history else condition,
        enabled_memory_components=() if full_history else ("E", "B", "U"),
        authorization_ref=DEVELOPMENT_SCOPE, authorization_expires_at=time.time() + 86400,
    )
    if full_history:
        base = {
            "system_version": settings.system_version, "model": settings.model,
            "condition": settings.condition, "max_output_tokens": settings.max_output_tokens,
            "max_model_requests": settings.max_model_requests, "coverage": "current_cp_permitted_history",
        }
        base_ref = repo.artifacts.put_immutable(base, artifact_id="S0", revision_id="1")
        definition = seal(ExperimentDefinition(
            object_id="DEV-Z0-" + settings.run_id, revision_id="1", parent_revision_id=None,
            created_at=utc_now(), producer=Producer(actor_type=ActorType.PROGRAM, actor_id="materialized-z0",
                run_id=settings.run_id, code_commit=settings.code_commit, model=None, prompt_sha256=None,
                config_sha256=canonical_sha256(base)),
            input_bindings=(), experiment_id="materialized-z0", family="A_Z0_Z3", condition="Z0",
            base_system_ref=base_ref, enabled_memory_components=(), guideline_access=False,
            allowed_tool_names=(), measurement_isolated_from_decision=True, critic_affects_current_output=False,
            max_model_requests=settings.max_model_requests, freeze_status=FreezeStatus.DRAFT,
            data_origin=replay.harness.development_release(replay.schedule.steps[0][0])[0].data_origin,
        ))
        runner = FullHistoryEpisodeRunner(replay.harness, settings, repo, adapter,
                                          purpose=purpose, definition=definition, progress=progress)
        runner._store(definition, definition.object_id)
        runner.gateway.record_attempts = True
        return runner
    runner = CognitiveEpisodeRunner(replay.harness, settings, repo, adapter, purpose=purpose,
        memory_method="SNAPSHOT" if condition == "SUMMARY" else "OPERATIONS", decision_access="MEDIATED",
        historical_retrieval=condition != "SUMMARY", focused_dialogue=condition != "SUMMARY",
        quote_layout_policy=QUOTE_LAYOUT_POLICY if condition != "SUMMARY" else None,
        withheld_scope_projection=UNSCOPED_REFRESH_PROJECTION if condition != "SUMMARY" else None,
        skill_bank=None if condition == "SUMMARY" else strategy.skill_bank if strategy else SkillBank(),
        memory_strategy=strategy.content if strategy else "", decision_strategy=decision_strategy, progress=progress)
    if strategy is not None:
        retain_strategy(runner, strategy)
    runner.gateway.record_attempts = True
    return runner


def save_frame(root, step, prior, edge):
    target = root / step.replay.checkpoint_ref.artifact_id
    save_json(target / "observed.json", {
        "release": step.release.model_dump(mode="json"), "packet": step.packet,
        "replay": step.replay.model_dump(mode="json"), "memory": step.memory.model_dump(mode="json"),
        "decision": step.plan.model_dump(mode="json"),
        "commitments": [item.model_dump(mode="json") for item in step.commitments],
        "operation_execution": step.operation_execution, "condition_assessments": step.condition_assessments,
        "requests": [request.model_dump(mode="json") for request in step.requests],
        "calls": [call.model_dump(mode="json") for call in step.calls],
        "state_parent": prior.replay.checkpoint_ref.artifact_id if prior else None,
        "navigation": edge.transition_id if edge else None,
    }, immutable=True)


def run(replay, output, args, *, condition="S0", purpose="D_evo", strategy=None, decision_strategy=""):
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    save_json(output / "environment.json", replay.receipt, immutable=True)
    if not replay.harness:
        return {"status": "BLOCKED_ENVIRONMENT"}
    schedule = replay.schedule
    if condition == "FULL_HISTORY":
        schedule = EpisodeSchedule(tuple((cp, None, None) for cp, _, _ in schedule.steps), schedule.frontier)
    provider = provider_settings(args.model)

    def progress(row):
        print(json.dumps({"condition": condition, **row}), flush=True)

    with closing(RunRepository(output / "runs.sqlite3", ArtifactRepository(output / "artifacts"))) as repo:
        runner = make_runner(replay, output, repo, provider, args, purpose=purpose, condition=condition,
                             strategy=strategy, decision_strategy=decision_strategy, progress=progress)
        try:
            result = runner.execute_episode(schedule_override=schedule, checkpoint_limit=args.limit,
                                           observe=lambda step, prior, edge: save_frame(output, step, prior, edge))
            receipt = result.receipt
        except Exception as error:
            save_json(output / "failure.json", {"status": "EXECUTION_ERROR",
                "run_id": runner.settings.run_id, "detail": _safe_error(error, provider.api_key),
                "resource_use": model_usage(runner._all_calls)}, immutable=True)
            raise
        save_json(output / "episode_receipt.json", receipt, immutable=True)
        return receipt


def source_arguments(parser, *, visibility_required=True):
    parser.add_argument("--visibility-run", type=Path, required=visibility_required)
    parser.add_argument("--checkpoint", action="append", default=[])
    parser.add_argument("--review", type=Path, action="append", default=[])
    parser.add_argument("--dispositions", type=Path)


def model_arguments(parser):
    parser.add_argument("--model", default=ACTOR_MODEL)
    parser.add_argument("--max-output-tokens", type=int, default=16384)
    parser.add_argument("--max-calls", type=int)
    parser.add_argument("--limit", type=int)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source_arguments(parser)
    model_arguments(parser)
    dataset_argument(parser)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--condition", choices=("S0", "MEDIATED", "SUMMARY", "FULL_HISTORY"), default="S0")
    parser.add_argument("--active-from", type=Path, help="Completed development transfer directory with a sealed selection")
    parser.add_argument("--inspect", action="store_true")
    args = parser.parse_args(argv)
    if args.active_from and (args.condition != "S0" or args.inspect):
        parser.error("--active-from supplies the replay condition and requires model execution")
    target = private_destination(args.output)
    replay = load_materialized(args.visibility_run, requested=args.checkpoint, review_paths=args.review,
                               dispositions=args.dispositions, code_commit=git(ROOT, "rev-parse", "HEAD"))
    if args.inspect:
        target.mkdir(mode=0o700, parents=True, exist_ok=False)
        save_json(target / "environment.json", replay.receipt, immutable=True)
        return int(not replay.harness)
    condition, strategy = active_strategy(args.active_from) if args.active_from else (args.condition, None)
    receipt = run(replay, target, args, condition=condition, strategy=strategy)
    print(receipt["status"], flush=True)
    return 0 if receipt["status"] in {"COMPLETED", "PARTIAL"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
