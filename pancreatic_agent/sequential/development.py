from __future__ import annotations

import asyncio
import copy
import json
import time
from dataclasses import dataclass
from typing import Any, Literal

from pancreatic_agent.contracts.pdac_v21.common import (
    ActorType,
    ArtifactRef,
    InvocationContext,
    ModelCallResult,
    ModelMessage,
    ModelRequest,
    Producer,
)
from pancreatic_agent.contracts.pdac_v21.environment import (
    CheckpointTransition,
    ReplayInput,
)
from pancreatic_agent.contracts.pdac_v21.experiments import FeedbackContentEntry
from pancreatic_agent.contracts.pdac_v21.memory_decision import (
    ActionInstance,
    ConditionCommitment,
    ConditionPredicate,
    DecisionPlan,
    MemoryUpdate,
    ModelBelief,
    ModelEvidence,
    ModelUncertainty,
    PatientMemorySnapshot,
)

from .contracts import canonical_json, canonical_sha256, seal
from .decision import DecisionResult, build_decision, commitment_candidate_schema
from .episode_harness import EpisodeHarness
from .execution import DECISION_PROMPT, MEMORY_PROMPT
from .memory import MemoryUpdateError, update_memory
from .model_gateway import UnifiedModelGateway, expected_cache_namespace
from .persistence import ArtifactRepository, RunRepository, utc_now
from .replay import exact_replay_input_hash, object_ref, prepare_replay
from .transitions import derive_decision_transition, derive_model_transition


class DevelopmentReplayError(RuntimeError):
    pass


@dataclass(frozen=True)
class DevelopmentReplaySettings:
    run_id: str
    patient_id: str
    episode_id: str
    model: str
    system_version: str
    memory_policy_version: str
    code_commit: str | None
    provider_thinking: str | None = None
    provider_fresh_client_per_request: bool = False
    max_output_tokens: int = 6000
    timeout_seconds: float = 300
    inter_request_delay_seconds: float = 0
    max_model_requests: int = 6
    execution_provenance: dict[str, Any] | None = None
    condition: str = "DEVELOPMENT_TRANSITION"
    enabled_memory_components: tuple[str, ...] = ("E", "B", "U")
    repetition: int = 0
    decision_comparison: bool = False
    authorization_ref: str | None = None
    authorization_expires_at: float | None = None


@dataclass(frozen=True)
class DevelopmentCheckpointResult:
    release: Any
    packet: dict[str, Any]
    replay: ReplayInput
    memory: PatientMemorySnapshot
    decision: DecisionResult
    requests: tuple[ModelRequest, ...]
    calls: tuple[ModelCallResult, ...]
    update_type_repairs: tuple[dict[str, Any], ...] = ()
    decision_context_memory: PatientMemorySnapshot | None = None
    operation_execution: dict[str, Any] | None = None
    condition_assessments: tuple[dict[str, Any], ...] = ()

    @property
    def plan(self) -> DecisionPlan:
        return self.decision.plan

    @property
    def commitments(self) -> tuple[ConditionCommitment, ...]:
        return self.decision.commitments


@dataclass(frozen=True)
class DevelopmentTransitionResult:
    before: DevelopmentCheckpointResult
    after: DevelopmentCheckpointResult
    cognitive_transition: Any
    decision_transition: Any
    critic_input_preparation: dict[str, Any]
    receipt: dict[str, Any]


def _invoke_sync(gateway: UnifiedModelGateway, request: ModelRequest,
                 context: InvocationContext) -> ModelCallResult:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(gateway.invoke(request, context))
    raise DevelopmentReplayError("SYNC_DEVELOPMENT_RUNNER_CANNOT_RUN_INSIDE_EVENT_LOOP")


def _sum_reported(reported: list[Any], field: str) -> int | None:
    values = [getattr(item, field) for item in reported if getattr(item, field) is not None]
    return sum(values) if values else None


class DevelopmentTransitionRunner:
    def __init__(self, harness: EpisodeHarness, settings: DevelopmentReplaySettings,
                 repository: RunRepository, adapter: Any, *, clock=utc_now, purpose="D_evo"):
        self.harness = harness
        self.settings = settings
        self.repository = repository
        self.artifacts: ArtifactRepository = repository.artifacts
        self.gateway = UnifiedModelGateway(adapter, repository=repository, max_attempts=1)
        self.clock = clock
        self._call_count = 0
        base: dict[str, Any] = {
            "patient_id": settings.patient_id,
            "purpose": purpose,
            "condition": settings.condition,
            "repetition": settings.repetition,
            "run_id": settings.run_id,
            "budget_id": "BUDGET-" + settings.run_id,
        }
        provisional = InvocationContext(**base, cache_namespace="x")
        self.context = provisional.model_copy(update={
            "cache_namespace": expected_cache_namespace(provisional),
        })
        self.prompt_hash = canonical_sha256({
            "memory": MEMORY_PROMPT,
            "decision": DECISION_PROMPT,
            "development_contract": "PDAC21_DEVELOPMENT_TRANSITION_V1",
        })
        self.config_hash = canonical_sha256(settings.__dict__)
        self._request_releases = ()

    def _model_contracts(self):
        return {"PDAC21_MEMORY_CANDIDATE_V1", "PDAC21_DECISION_CANDIDATE_V1",
                "PDAC21_MEMORY_QUOTE_REPAIR_V2", "PDAC21_MEMORY_LOG_BINDING_REPAIR_V1"}

    def _authorize_run(self, checkpoints, *, resume=False, extra_contracts=()):
        releases = [self.harness.development_release(cp)[0] for cp in checkpoints]
        comparison = None
        if self.settings.decision_comparison:
            alternate = 'AUGMENTED' if self.decision_access == 'MEDIATED' else 'MEDIATED'
            comparison = self.context.model_copy(update={'condition': self.context.condition + '-DECISION-' + alternate})
            comparison = comparison.model_copy(update={'cache_namespace': expected_cache_namespace(comparison)})
        self._request_releases = tuple(releases)
        self.gateway.start_run(self.context, self.settings.episode_id, releases, self.settings.model,
            self._model_contracts() | set(extra_contracts), canonical_sha256([self.prompt_hash, self.config_hash]), resume=resume,
            authorized_by=self.settings.authorization_ref, expires_at=self.settings.authorization_expires_at, comparison_context=comparison)

    def _producer(self, actor_type: ActorType, actor_id: str) -> Producer:
        return Producer(
            actor_type=actor_type,
            actor_id=actor_id,
            run_id=self.settings.run_id,
            code_commit=self.settings.code_commit,
            model=self.settings.model if actor_type == ActorType.MODEL else None,
            prompt_sha256=self.prompt_hash if actor_type == ActorType.MODEL else None,
            config_sha256=self.config_hash,
        )

    def _store(self, value: Any, artifact_id: str, revision_id: str = "1") -> ArtifactRef:
        return self.artifacts.put_immutable(value, artifact_id=artifact_id, revision_id=revision_id)

    def _replay(self, cp_id: str, previous: DevelopmentCheckpointResult | None,
                transition: CheckpointTransition | None):
        release, packet = self.harness.development_release(cp_id)
        previous_memory = previous.memory if previous else None
        previous_decision = previous.plan if previous else None
        commitments = previous.commitments if previous else ()
        previous_memory_ref = object_ref(previous_memory) if previous_memory else None
        previous_decision_ref = object_ref(previous_decision) if previous_decision else None
        commitment_refs = tuple(object_ref(item) for item in commitments)
        exact_hash = exact_replay_input_hash(
            release, packet["packet_sha256"], previous_memory_ref, previous_decision_ref,
            commitment_refs, self.context.cache_namespace)
        replay = seal(ReplayInput(
            object_id="REPLAY-" + self.settings.run_id + "-" + cp_id,
            revision_id="1",
            parent_revision_id=None,
            created_at=self.clock(),
            producer=self._producer(ActorType.PROGRAM, "development-replay-builder"),
            input_bindings=(),
            patient_id=self.settings.patient_id,
            run_id=self.settings.run_id,
            release_ref=object_ref(release),
            checkpoint_ref=release.checkpoint_ref,
            task_ref=release.task_ref,
            previous_memory_ref=previous_memory_ref,
            previous_decision_ref=previous_decision_ref,
            condition_commitment_refs=commitment_refs,
            exact_input_sha256=exact_hash,
            cache_namespace=self.context.cache_namespace,
            data_origin=release.data_origin,
        ))
        bundle = prepare_replay(
            replay, release, packet_sha256=packet["packet_sha256"],
            previous_memory=previous_memory, previous_decision=previous_decision,
            commitments=commitments, transition=transition)
        self._request_releases = (previous.release, release) if previous else (release,)
        return release, packet, bundle

    def _request(self, stage: Literal["MEMORY", "DECISION"], cp_id: str,
                 bundle: Any, packet: dict[str, Any],
                 memory: PatientMemorySnapshot | None,
                 delta: Any, *,
                 memory_components: tuple[str, ...] | None = None) -> ModelRequest:
        components = (self.settings.enabled_memory_components if memory_components is None
                      else memory_components)
        visible: dict[str, Any] = {
            "task": packet["task"],
            "action_space": packet["action_space"],
            "release_ref": object_ref(bundle.release).model_dump(mode="json"),
            "checkpoint_ref": bundle.release.checkpoint_ref.model_dump(mode="json"),
            "task_ref": bundle.release.task_ref.model_dump(mode="json"),
            "permitted_citations": [
                item.model_dump(mode="json") for item in bundle.release.permitted_citations
            ],
            "exact_replay_input_sha256": bundle.replay.exact_input_sha256,
            "previous_memory": (
                bundle.previous_memory.model_dump(mode="json") if bundle.previous_memory else None),
            "enabled_memory_components": list(components),
            "candidate_evidence_delta": delta,
        }
        if stage == "DECISION":
            if memory is None:
                raise DevelopmentReplayError("DECISION_REQUEST_REQUIRES_CURRENT_MEMORY")
            visible["current_memory"] = memory.model_dump(mode="json")
            visible["previous_decision"] = (
                bundle.previous_decision.model_dump(mode="json") if bundle.previous_decision else None)
            visible["condition_commitments"] = [
                item.model_dump(mode="json") for item in bundle.commitments
            ]
            visible["condition_commitment_refs"] = [
                object_ref(item).model_dump(mode="json") for item in bundle.commitments]
            contract = {
                "required_top_level_fields": [
                    "mode", "plan_state", "actions", "proposed_next_step",
                    "unresolved_issue_refs", "supporting_evidence_refs", "commitments",
                    "alternative_pathway", "reassessment_plan",
                ],
                "action_contract": ActionInstance.model_json_schema(),
                "condition_predicate_contract": ConditionPredicate.model_json_schema(),
                "commitment_candidate_contract": commitment_candidate_schema(),
                "rules": [
                    "Reference only current memory evidence and uncertainty IDs.",
                    "Use ACTIONS_PROPOSED with a nonempty acyclic actions array, or NO_NEW_ACTION with an empty array.",
                    "Preserve unchanged prior commitments by omitting them. Any change, including evidence or uncertainty dependency IDs, requires the exact ref from condition_commitment_refs as supersedes_commitment_ref and a concrete revision_reason.",
                    "For HOLD_FOR_EVIDENCE identify a blocking uncertainty, an evidence action and a conditional commitment.",
                    "For REDIRECT provide alternative_pathway and reassessment_plan; otherwise set both to null.",
                ],
            }
        else:
            contract = {
                "required_top_level_fields": ["evidence", "beliefs", "uncertainties", "update_log"],
                "evidence_contract": ModelEvidence.model_json_schema(),
                "belief_contract": (ModelBelief.model_json_schema() if "B" in components
                                    else {"type": "array", "maxItems": 0}),
                "uncertainty_contract": (ModelUncertainty.model_json_schema() if "U" in components
                                          else {"type": "array", "maxItems": 0}),
                "memory_update_contract": MemoryUpdate.model_json_schema(),
                "enabled_components": list(components),
                "disabled_fields_must_equal_empty_array": [
                    field for key, field in (("E", "evidence"), ("B", "beliefs"), ("U", "uncertainties"))
                    if key not in components],
                "rules": [
                    "Use only permitted citation IDs. Each evidence exact_quote must be a nonempty contiguous verbatim substring of that citation's exact_quote; never paraphrase or join disjoint text.",
                    "Select evidence material to the current task and ANATOMY, BIOLOGY or PATIENT_CONDITION; do not enumerate routine administrative details or every normal examination finding, and do not repeat the same observation across multiple evidence items.",
                    ("Provide exactly one belief for each dimension: ANATOMY, BIOLOGY, PATIENT_CONDITION."
                     if "B" in components else "beliefs must be an empty array; B is disabled."),
                    ("U is enabled: report task-relevant uncertainties." if "U" in components else
                     "U is disabled: uncertainties MUST equal [] even when information is missing. Do not produce U objects or U update_log entries."),
                    "All four top-level keys are required. Only enabled_components may contain objects or update logs; each disabled field MUST equal []. Do not construct disabled component objects.",
                    "Every current object requires an update_log entry matching memory_update_contract; every update_id must be unique.",
                    "Use component, current_object_id and update_type exactly; do not emit object_type, object_id or action.",
                    "At the first CP use ADDED with previous_object_id=null.",
                    "Whenever previous_memory is non-null this is a later CP, never a first CP. Every reused previous object ID requires a KEPT or MODIFIED log with previous_object_id set to that same ID; ADDED with previous_object_id=null is invalid for every reused ID, including beliefs and uncertainties.",
                    "At the later CP use KEPT only for byte-identical objects, MODIFIED for changed objects, and ADDED only for IDs absent from previous memory.",
                    "KEPT and MODIFIED entries bind previous_object_id to the supplied previous memory; NOT_REASSESSED keeps the same object ID and has no new basis.",
                    "Do not turn missing, planned or indeterminate information into a negative clinical fact.",
                ],
            }
        prompt = (MEMORY_PROMPT if stage == "MEMORY" else DECISION_PROMPT) + "\n" + canonical_json(contract)
        request_id = "REQ-" + canonical_sha256({
            "run_id": self.settings.run_id,
            "checkpoint": bundle.replay.checkpoint_ref.model_dump(mode="json"),
            "stage": stage,
            "visible": visible,
        })[:32]
        return ModelRequest(
            request_id=request_id,
            messages=(
                ModelMessage(role="system", content=prompt),
                ModelMessage(role="user", content=canonical_json(visible)),
            ),
            model=self.settings.model,
            max_output_tokens=self.settings.max_output_tokens,
            timeout_seconds=self.settings.timeout_seconds,
            output_contract="PDAC21_" + stage + "_CANDIDATE_V1",
        )

    def _call(self, request: ModelRequest, *, allow_tool_calls: bool = False) -> ModelCallResult:
        if not self._request_releases:
            raise DevelopmentReplayError("MODEL_REQUEST_REQUIRES_SCOPED_RELEASES")
        if self._call_count and self.settings.inter_request_delay_seconds > 0:
            time.sleep(self.settings.inter_request_delay_seconds)
        self._call_count += 1
        self._store(request, request.request_id)
        current = tuple(self.harness.development_release(r.checkpoint_ref.artifact_id)[0] for r in self._request_releases)
        if current != self._request_releases:
            raise DevelopmentReplayError("REQUEST_SOURCE_RELEASE_CHANGED")
        self.gateway.bind_request(request, self.context, self.settings.episode_id, current)
        result = _invoke_sync(self.gateway, request, self.context)
        self._store(result, result.invocation_id, revision_id="model-result")
        self._record_call(result)
        if result.status == "TOOL_CALLS" and allow_tool_calls:
            return result
        if result.status != "SUCCESS" or result.parsed_json is None:
            raise DevelopmentReplayError("MODEL_CALL_NOT_SUCCESSFUL:" + result.status)
        return result

    def _record_call(self, call: ModelCallResult) -> None:
        pass

    def _raw_output(self, call: ModelCallResult) -> ArtifactRef:
        if call.raw_content is None:
            raise DevelopmentReplayError("SUCCESSFUL_MODEL_CALL_HAS_NO_RAW_OUTPUT")
        return self._store(call.raw_content.encode("utf-8"), call.invocation_id + "-domain-raw")

    def _quote_repair_request(self, request: ModelRequest, candidate: Any,
                              invalid_invocation_id: str, attempt: int) -> ModelRequest:
        if not isinstance(candidate, dict) or not isinstance(candidate.get("evidence"), list):
            raise DevelopmentReplayError("QUOTE_REPAIR_REQUIRES_STRUCTURED_EVIDENCE")
        visible = json.loads(request.messages[1].content)
        citations = {item["citation_id"]: item["exact_quote"] for item in visible["permitted_citations"]}
        evidence = [{
            "model_evidence_id": item.get("model_evidence_id"),
            "permitted_citation_id": item.get("permitted_citation_id"),
            "exact_quote": item.get("exact_quote"),
        } for item in candidate["evidence"] if isinstance(item, dict) and (
            item.get("permitted_citation_id") not in citations
            or not item.get("exact_quote")
            or item.get("exact_quote") not in citations[item.get("permitted_citation_id")]
        )]
        if not evidence:
            raise DevelopmentReplayError("QUOTE_REPAIR_HAS_NO_INVALID_EVIDENCE")
        request_id = "REQ-" + canonical_sha256({
            "parent_request_id": request.request_id,
            "invalid_invocation_id": invalid_invocation_id,
            "repair": "EXACT_QUOTE_LINE_INTERVAL_V4",
            "attempt": attempt,
        })[:32]
        instruction = {
            "local_validation_error": "EVIDENCE_QUOTE_DIFFERS_FROM_PERMITTED_CITATION",
            "repair_attempt": attempt,
            "citation_line_catalog": [{
                "citation_id": citation_id,
                "lines": [
                    {"line_number": number, "text": text}
                    for number, text in enumerate(exact_quote.splitlines(keepends=True), start=1)
                ],
            } for citation_id, exact_quote in citations.items()],
            "evidence_to_repair": evidence,
            "repair_task": (
                "For every evidence item, select one inclusive 1-based line interval from its matching "
                "citation. The selected lines must contain the intended clinical evidence. Preserve both "
                "IDs. The program, not the model, constructs exact_quote by joining those original lines "
                "byte for byte. Do not return clinical text, beliefs, uncertainties, decisions or update logs."
            ),
            "response_contract": {
                "quotes": [{
                    "model_evidence_id": "string",
                    "permitted_citation_id": "string",
                    "start_line": "integer >= 1",
                    "end_line": "integer >= start_line",
                }],
            },
        }
        prompt = (
            "PDAC development technical citation repair. Return only one strict JSON object with "
            "a quotes array containing exactly one line interval per supplied evidence item."
        )
        return request.model_copy(update={
            "request_id": request_id,
            "messages": (
                ModelMessage(role="system", content=prompt),
                ModelMessage(role="user", content=canonical_json(instruction)),
            ),
            "max_output_tokens": min(2000, self.settings.max_output_tokens),
            "output_contract": "PDAC21_MEMORY_QUOTE_REPAIR_V2",
        })

    @staticmethod
    def _apply_quote_repair(original: Any, repair: Any,
                            citations: dict[str, str]) -> dict[str, Any]:
        if not isinstance(original, dict) or not isinstance(original.get("evidence"), list):
            raise DevelopmentReplayError("QUOTE_REPAIR_REQUIRES_STRUCTURED_EVIDENCE")
        if not isinstance(repair, dict) or set(repair) != {"quotes"} or not isinstance(repair["quotes"], list):
            raise DevelopmentReplayError("QUOTE_REPAIR_INVALID_RESPONSE_CONTRACT")
        required = {"model_evidence_id", "permitted_citation_id", "start_line", "end_line"}
        original_by_binding: dict[tuple[Any, Any], dict[str, Any]] = {}
        for item in original["evidence"]:
            if not isinstance(item, dict):
                raise DevelopmentReplayError("QUOTE_REPAIR_REQUIRES_STRUCTURED_EVIDENCE")
            binding = (item.get("model_evidence_id"), item.get("permitted_citation_id"))
            if binding in original_by_binding:
                raise DevelopmentReplayError("QUOTE_REPAIR_DUPLICATE_ORIGINAL_BINDING")
            original_by_binding[binding] = item
        replacements: dict[tuple[Any, Any], str] = {}
        for item in repair["quotes"]:
            if not isinstance(item, dict) or set(item) != required:
                raise DevelopmentReplayError("QUOTE_REPAIR_INVALID_ITEM_CONTRACT")
            binding = (item["model_evidence_id"], item["permitted_citation_id"])
            if binding not in original_by_binding or binding in replacements:
                raise DevelopmentReplayError("QUOTE_REPAIR_UNKNOWN_OR_DUPLICATE_BINDING")
            citation = citations.get(item["permitted_citation_id"])
            start, end = item["start_line"], item["end_line"]
            if (citation is None or isinstance(start, bool) or isinstance(end, bool)
                    or not isinstance(start, int) or not isinstance(end, int)):
                raise DevelopmentReplayError("QUOTE_REPAIR_INVALID_LINE_INTERVAL")
            lines = citation.splitlines(keepends=True)
            if not 1 <= start <= end <= len(lines):
                raise DevelopmentReplayError("QUOTE_REPAIR_INVALID_LINE_INTERVAL")
            replacements[binding] = "".join(lines[start - 1:end])
        if not replacements:
            raise DevelopmentReplayError("QUOTE_REPAIR_MISSING_EVIDENCE_BINDING")
        repaired = copy.deepcopy(original)
        for item in repaired["evidence"]:
            binding = (item.get("model_evidence_id"), item.get("permitted_citation_id"))
            if binding in replacements:
                item["exact_quote"] = replacements[binding]
        return repaired

    @staticmethod
    def _align_deterministic_update_types(
            candidate: Any, previous: PatientMemorySnapshot | None,
    ) -> tuple[dict[str, Any], tuple[dict[str, Any], ...]]:
        if not isinstance(candidate, dict) or previous is None:
            return candidate, ()
        old_objects = {
            "E": {item.model_evidence_id: item.model_dump(mode="json") for item in previous.evidence},
            "B": {item.belief_id: item.model_dump(mode="json") for item in previous.beliefs},
            "U": {item.uncertainty_id: item.model_dump(mode="json") for item in previous.uncertainties},
        }
        new_objects = {
            "E": {item.get("model_evidence_id"): item for item in candidate.get("evidence") or []
                  if isinstance(item, dict)},
            "B": {item.get("belief_id"): item for item in candidate.get("beliefs") or []
                  if isinstance(item, dict)},
            "U": {item.get("uncertainty_id"): item for item in candidate.get("uncertainties") or []
                  if isinstance(item, dict)},
        }
        repaired = copy.deepcopy(candidate)
        patches: list[dict[str, Any]] = []
        logs = repaired.get("update_log", [])
        if not isinstance(logs, list):
            return candidate, ()
        for log in logs:
            if not isinstance(log, dict):
                continue
            component = log.get("component")
            previous_id, current_id = log.get("previous_object_id"), log.get("current_object_id")
            model_type = log.get("update_type")
            if (component not in old_objects or model_type not in {"KEPT", "MODIFIED"}
                    or previous_id not in old_objects[component]
                    or current_id not in new_objects[component]):
                continue
            program_type = (
                "KEPT" if old_objects[component][previous_id] == new_objects[component][current_id]
                else "MODIFIED")
            if model_type == program_type:
                continue
            patches.append({
                "component": component,
                "previous_object_id": previous_id,
                "current_object_id": current_id,
                "model_update_type": model_type,
                "program_update_type": program_type,
            })
            log["update_type"] = program_type
        return repaired, tuple(patches)

    def _persist_checkpoint_inputs(self, result: DevelopmentCheckpointResult) -> None:
        packet_body = {key: value for key, value in result.packet.items() if key != "packet_sha256"}
        self._store(packet_body, "DEV-PACKET-" + result.replay.checkpoint_ref.artifact_id)
        self._store(result.release, result.release.object_id)
        self._store(result.replay, result.replay.object_id)
        self._store(result.memory, result.memory.object_id, result.memory.revision_id)
        self._store(result.plan, result.plan.object_id, result.plan.revision_id)
        if result.decision_context_memory is not None:
            value = result.decision_context_memory
            self._store(value, value.object_id, value.revision_id)
        for commitment in result.commitments:
            self._store(commitment, commitment.object_id, commitment.revision_id)
        for citation in result.release.permitted_citations:
            self._store(citation, citation.citation_id)

    def _memory_log_repair_request(self, original, candidate, bundle, code):
        visible = json.loads(original.messages[1].content)
        body = {
            "validation_error": code, "locked_candidate": candidate,
            "previous_memory": (bundle.previous_memory.model_dump(mode="json") if bundle.previous_memory else None),
            "enabled_memory_components": visible["enabled_memory_components"],
            "permitted_citation_ids": [item["citation_id"] for item in visible["permitted_citations"]],
            "memory_update_contract": MemoryUpdate.model_json_schema(),
            "rules": [
                "Return only update_log. Every current E/B/U object needs exactly one current_object_id binding.",
                "A reused previous object ID MUST use previous_object_id equal to that ID and KEPT if identical, MODIFIED if changed. Never ADDED for a reused ID.",
                "Use ADDED with previous_object_id=null only for new IDs. Do not change any evidence, belief, uncertainty or their IDs.",
                "Each update_id must be unique. basis_citation_ids must come from permitted_citation_ids. Disabled components have no logs.",
                "Previous objects omitted from the candidate may remain not reassessed; do not invent clinical resolution or correspondence.",
            ],
        }
        return original.model_copy(update={
            "request_id": "REQ-" + canonical_sha256({"parent": original.request_id, "log_repair": body})[:32],
            "messages": (
                ModelMessage(role="system", content="Technical Memory update-log binding repair. Return only a strict JSON object with update_log; clinical object arrays are locked."),
                ModelMessage(role="user", content=canonical_json(body))),
            "output_contract": "PDAC21_MEMORY_LOG_BINDING_REPAIR_V1",
        })

    def _normalize_memory_candidate(self, candidate, bundle):
        return self._align_deterministic_update_types(candidate, bundle.previous_memory)

    def _execute_memory(self, cp_id: str, bundle: Any, release: Any,
                        packet: dict[str, Any], delta: Any, *,
                        components: tuple[str, ...] | None = None):
        components = self.settings.enabled_memory_components if components is None else components
        memory_request = self._request("MEMORY", cp_id, bundle, packet, None, delta,
                                       memory_components=components)
        memory_call = self._call(memory_request)
        memory_requests = [memory_request]
        memory_calls = [memory_call]
        raw_candidate = memory_call.parsed_json or {}
        candidate, update_type_repairs = self._normalize_memory_candidate(raw_candidate, bundle)
        memory_output_ref = self._raw_output(memory_call)
        if update_type_repairs:
            memory_output_ref = self._store(
                candidate, "MEMORY-CANDIDATE-" + cp_id,
                revision_id="RECONSTRUCTED-" + canonical_sha256(candidate)[:24])
        quote_repaired = log_repaired = False
        while True:
            try:
                memory = update_memory(
                    bundle, candidate, raw_output_ref=memory_output_ref,
                    memory_policy_version=self.settings.memory_policy_version,
                    system_version=self.settings.system_version, episode_id=self.settings.episode_id,
                    producer=self._producer(ActorType.MODEL, "development-memory-builder"),
                    created_at=self.clock(), enabled_components=components)
                break
            except MemoryUpdateError as exc:
                code = str(exc)
                if code == "EVIDENCE_QUOTE_DIFFERS_FROM_PERMITTED_CITATION" and not quote_repaired:
                    repair_request = self._quote_repair_request(
                        memory_request, candidate, memory_call.invocation_id, 1)
                    repair_call = self._call(repair_request)
                    candidate = self._apply_quote_repair(
                        candidate, repair_call.parsed_json or {},
                        {item.citation_id: item.exact_quote for item in release.permitted_citations})
                    quote_repaired = True
                elif code in {"CURRENT_OBJECT_MISSING_EXPLICIT_MATCH_LOG", "INVALID_ADDED_MEMORY_BINDING",
                              "NEW_OR_RETAINED_OBJECT_MISSING_UPDATE_LOG"} and not log_repaired:
                    repair_request = self._memory_log_repair_request(memory_request, candidate, bundle, code)
                    repair_call = self._call(repair_request)
                    body = repair_call.parsed_json
                    if not isinstance(body, dict) or set(body) != {"update_log"} or not isinstance(body["update_log"], list):
                        raise DevelopmentReplayError("MEMORY_LOG_REPAIR_OUTSIDE_SCOPE") from exc
                    candidate = copy.deepcopy(candidate)
                    candidate["update_log"] = body["update_log"]
                    log_repaired = True
                else:
                    raise
                memory_requests.append(repair_request)
                memory_calls.append(repair_call)
                candidate, final_patches = self._normalize_memory_candidate(candidate, bundle)
                # Final labels are compared with the original model log, including after quote repair.
                original_types = {item.get("update_id"): item.get("update_type")
                                  for item in raw_candidate.get("update_log", []) if isinstance(item, dict)}
                update_type_repairs = tuple({
                    "component": item.get("component"), "previous_object_id": item.get("previous_object_id"),
                    "current_object_id": item.get("current_object_id"),
                    "model_update_type": original_types[item["update_id"]], "program_update_type": item["update_type"],
                } for item in candidate["update_log"] if item.get("update_id") in original_types
                  and original_types[item["update_id"]] in {"KEPT", "MODIFIED"}
                  and item["update_type"] in {"KEPT", "MODIFIED"}
                  and original_types[item["update_id"]] != item["update_type"])
                if log_repaired:
                    update_type_repairs = final_patches
                memory_output_ref = self._store(
                    candidate, "MEMORY-CANDIDATE-" + cp_id,
                    revision_id="RECONSTRUCTED-" + repair_call.invocation_id)
        return memory, tuple(memory_requests), tuple(memory_calls), update_type_repairs

    def _execute_checkpoint(self, cp_id: str, previous: DevelopmentCheckpointResult | None,
                            transition: CheckpointTransition | None,
                            delta: Any) -> DevelopmentCheckpointResult:
        release, packet, bundle = self._replay(cp_id, previous, transition)
        memory, memory_requests, memory_calls, update_type_repairs = self._execute_memory(
            cp_id, bundle, release, packet, delta)
        decision_request = self._request("DECISION", cp_id, bundle, packet, memory, None)
        decision_call = self._call(decision_request)
        decision = build_decision(
            bundle, memory, decision_call.parsed_json or {},
            raw_output_ref=self._raw_output(decision_call),
            producer=self._producer(ActorType.MODEL, "development-decision-builder"),
            created_at=self.clock())
        result = DevelopmentCheckpointResult(
            release, packet, bundle.replay, memory, decision,
            (*memory_requests, decision_request), (*memory_calls, decision_call), update_type_repairs)
        self._persist_checkpoint_inputs(result)
        return result

    def _critic_input(self, transition: CheckpointTransition,
                      before: DevelopmentCheckpointResult,
                      after: DevelopmentCheckpointResult,
                      delta: Any) -> dict[str, Any]:
        entries: list[FeedbackContentEntry] = []
        content_refs: dict[str, ArtifactRef] = {}
        version_content: dict[str, dict[str, str]] = {"BEFORE": {}, "AFTER": {}}

        def add(content_id: str,
                content_type: Literal["SOURCE_SEGMENT", "FACT_ATTRIBUTE", "OUTPUT_FIELD", "CONDITION_RECORD"],
                value: Any, source_ref: ArtifactRef | None) -> None:
            body = value.model_dump(mode="json") if hasattr(value, "model_dump") else value
            entries.append(FeedbackContentEntry(
                content_id=content_id, content_type=content_type,
                content_sha256=canonical_sha256(body), source_ref=source_ref))
            if source_ref is not None:
                content_refs[content_id] = source_ref

        for label, result in (("BEFORE", before), ("AFTER", after)):
            task = self.harness.get_task(result.replay.checkpoint_ref.artifact_id)["task"]
            add(label + "-TASK", "CONDITION_RECORD", task, result.release.task_ref)
            add(label + "-MEMORY", "OUTPUT_FIELD", result.memory, object_ref(result.memory))
            add(label + "-DECISION", "OUTPUT_FIELD", result.plan, object_ref(result.plan))
            for citation in result.release.permitted_citations:
                content_id = label + "-CITATION-" + citation.citation_id
                citation_ref = ArtifactRef(
                    artifact_id=citation.citation_id,
                    revision_id="1",
                    sha256=canonical_sha256(citation.model_dump(mode="json")),
                    hash_domain="CANONICAL_JSON_SHA256",
                    media_type="application/json",
                )
                add(content_id, "SOURCE_SEGMENT", citation, citation_ref)
                version_content[label][citation.evidence_version_ref.artifact_id] = content_id
        for item in (*delta.deltas, *delta.processing, *delta.pending):
            add("DELTA-" + item.delta_id, "FACT_ATTRIBUTE", item, object_ref(transition))
        alignments = [
            ("BEFORE-TASK", "AFTER-TASK"),
            ("BEFORE-MEMORY", "AFTER-MEMORY"),
            ("BEFORE-DECISION", "AFTER-DECISION"),
        ]
        for item in delta.deltas:
            before_ref = item.before_version_ref.artifact_id if item.before_version_ref else None
            after_ref = item.after_version_ref.artifact_id if item.after_version_ref else None
            before_id = version_content["BEFORE"].get(before_ref) if before_ref else None
            after_id = version_content["AFTER"].get(after_ref) if after_ref else None
            if before_id is not None and after_id is not None:
                pair = (before_id, after_id)
                if pair not in alignments:
                    alignments.append(pair)
        return {
            "format": "pdac-development-critic-input-preparation-1.0.0",
            "status": "PREPARED_AWAITING_INDEPENDENT_PRELIMINARY_JUDGMENTS",
            "patient_id": self.settings.patient_id,
            "transition_ref": object_ref(transition).model_dump(mode="json"),
            "common_content": [item.model_dump(mode="json") for item in entries],
            "common_content_sha256": canonical_sha256([
                item.model_dump(mode="json") for item in entries
            ]),
            "content_refs": {key: value.model_dump(mode="json") for key, value in content_refs.items()},
            "f1_alignment_entries": [],
            "f2_alignment_entries": alignments,
            "f1_session_namespace": self.context.cache_namespace + "-F1",
            "f2_session_namespace": self.context.cache_namespace + "-F2",
            "feedback_manifest_created": False,
            "critic_model_called": False,
            "clinical_evaluation_created": False,
            "note": "Common source/output content is identical for F1/F2; only F2 adds traceable alignment entries. Independent preliminary judgments do not exist yet, so no FeedbackInputManifest is claimed.",
        }

    def _receipt_metadata(self, before, after) -> dict[str, Any]:
        return {}

    def execute(self, transition_id: str) -> DevelopmentTransitionResult:
        transition = next((
            item for item in self.harness.get_transitions(self.settings.episode_id)
            if item.transition_id == transition_id
        ), None)
        if transition is None:
            raise DevelopmentReplayError("UNKNOWN_TRANSITION:" + transition_id)
        if transition.mechanical_receipt.status != "PASS":
            raise DevelopmentReplayError("DEVELOPMENT_TRANSITION_NOT_MECHANICALLY_REPLAYABLE")
        if (transition.patient_id != self.settings.patient_id
                or transition.episode_id != self.settings.episode_id):
            raise DevelopmentReplayError("DEVELOPMENT_TRANSITION_SETTINGS_MISMATCH")
        self.repository.ensure_run(
            self.settings.run_id, self.settings.patient_id, self.context.purpose,
            max_model_requests=self.settings.max_model_requests)
        from_id = transition.from_checkpoint_ref.artifact_id
        to_id = transition.to_checkpoint_ref.artifact_id
        self._authorize_run((from_id, to_id))
        before = self._execute_checkpoint(from_id, None, None, None)
        delta_result = self.harness.get_evidence_delta(transition_id)
        delta = {
            "clinical": [item.model_dump(mode="json") for item in delta_result.deltas],
            "processing": [item.model_dump(mode="json") for item in delta_result.processing],
            "pending": [item.model_dump(mode="json") for item in delta_result.pending],
            "candidate_not_independently_reviewed": True,
        }
        after = self._execute_checkpoint(to_id, before, transition, delta)
        cognitive = derive_model_transition(
            transition, before.memory, after.memory,
            producer=self._producer(ActorType.PROGRAM, "development-transition-deriver"),
            created_at=self.clock(), require_independent_review=False,
            citation_versions=self.harness.citation_observations(self.settings.patient_id))
        decision_transition = derive_decision_transition(
            object_ref(transition), before.plan, after.plan,
            rationale_change="Development derivation from the two locked model plans; no clinical correctness claim.",
            producer=self._producer(ActorType.PROGRAM, "development-transition-deriver"),
            created_at=self.clock(), previous_commitments=before.commitments,
            current_commitments=after.commitments)
        self._store(cognitive, cognitive.object_id, cognitive.revision_id)
        self._store(decision_transition, decision_transition.object_id, decision_transition.revision_id)
        critic = self._critic_input(transition, before, after, delta_result)
        critic_ref = self._store(critic, "CRITIC-INPUT-PREP-" + self.settings.run_id)
        calls = (*before.calls, *after.calls)
        reported = [item.usage for item in calls if item.usage.status == "REPORTED"]
        receipt = {
            "format": "pdac-development-transition-replay-receipt-1.0.0",
            "status": "COMPLETED",
            "data_origin": before.replay.data_origin.value,
            "run_id": self.settings.run_id,
            "patient_id": self.settings.patient_id,
            "episode_id": self.settings.episode_id,
            "transition_ref": object_ref(transition).model_dump(mode="json"),
            "requested_model": self.settings.model,
            "execution_provenance": self.settings.execution_provenance,
            "provider_thinking": self.settings.provider_thinking,
            "provider_fresh_client_per_request": self.settings.provider_fresh_client_per_request,
            "inter_request_delay_seconds": self.settings.inter_request_delay_seconds,
            "logical_model_call_count": len(calls),
            "base_stage_call_count": 4,
            "local_quote_repair_call_count": sum("QUOTE_REPAIR" in request.output_contract
                for item in (before, after) for request in item.requests),
            "local_memory_log_repair_call_count": sum("MEMORY_LOG_BINDING_REPAIR" in request.output_contract
                for item in (before, after) for request in item.requests),
            "local_commitment_binding_repair_call_count": sum("COMMITMENT_BINDING_REPAIR" in request.output_contract
                for item in (before, after) for request in item.requests),
            "local_programmatic_update_type_repair_count": sum(
                len(item.update_type_repairs) for item in (before, after)),
            "local_programmatic_update_type_repairs": {
                "before": list(before.update_type_repairs),
                "after": list(after.update_type_repairs),
            },
            "provider_invocation_count": sum(item.provider_invocation_occurred for item in calls),
            "cache_hit_count": sum(item.cache_hit for item in calls),
            "model_call_statuses": [item.status for item in calls],
            "model_invocation_ids": [item.invocation_id for item in calls],
            "checkpoint_model_invocation_ids": {
                "before": [item.invocation_id for item in before.calls],
                "after": [item.invocation_id for item in after.calls],
            },
            "request_sha256": [item.request_sha256 for item in calls],
            "provider_request_ids": [item.provider_request_id for item in calls],
            "usage": {
                "status": "REPORTED" if len(reported) == len(calls) else "PARTIAL" if reported else "UNKNOWN",
                "prompt_tokens": _sum_reported(reported, "prompt_tokens"),
                "completion_tokens": _sum_reported(reported, "completion_tokens"),
                "total_tokens": _sum_reported(reported, "total_tokens"),
            },
            "before_memory_ref": object_ref(before.memory).model_dump(mode="json"),
            "after_memory_ref": object_ref(after.memory).model_dump(mode="json"),
            "before_decision_ref": object_ref(before.plan).model_dump(mode="json"),
            "after_decision_ref": object_ref(after.plan).model_dump(mode="json"),
            "cognitive_transition_ref": object_ref(cognitive).model_dump(mode="json"),
            "decision_transition_ref": object_ref(decision_transition).model_dump(mode="json"),
            "critic_input_preparation_ref": critic_ref.model_dump(mode="json"),
            "decision_completeness_statuses": [
                before.decision.completeness_receipt.status,
                after.decision.completeness_receipt.status,
            ],
            "critic_model_called": False,
            "clinical_evaluation_created": False,
            "independent_review_status": "NOT_REVIEWED",
            "formal_analysis_eligibility": transition.analysis_eligibility,
            "development_only": True,
            **self._receipt_metadata(before, after),
        }
        receipt_ref = self._store(receipt, "DEVELOPMENT-RECEIPT-" + self.settings.run_id)
        receipt["receipt_ref"] = receipt_ref.model_dump(mode="json")
        return DevelopmentTransitionResult(
            before, after, cognitive, decision_transition, critic, receipt)
