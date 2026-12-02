from __future__ import annotations

import asyncio
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from pancreatic_agent.contracts.pdac_v21.common import (
    ActorType,
    ArtifactRef,
    CompletedStageResult,
    DataOrigin,
    FailedStageResult,
    InvocationContext,
    ModelCallResult,
    ModelMessage,
    ModelRequest,
    Producer,
    TaskContract,
    UnknownStageResult,
    Usage,
)
from pancreatic_agent.contracts.pdac_v21.environment import (
    CheckpointTransition,
    ReleasePackage,
    ReplayInput,
)
from pancreatic_agent.contracts.pdac_v21.experiments import (
    ExperimentDefinition,
    FeedbackClaim,
    LocalRepairAttempt,
    VerificationRecord,
)
from pancreatic_agent.contracts.pdac_v21.memory_decision import (
    CognitiveTransition,
    ConditionCommitment,
    DecisionPlan,
    DecisionTransition,
    PatientMemorySnapshot,
)

from .contracts import (
    canonical_json,
    canonical_sha256,
    seal,
    validate_stage_result,
    verify_sealed,
)
from .decision import build_decision
from .experiments import (
    ConditionDecisionInput,
    StageCost,
    account_experiment_budget,
    build_condition_decision_input,
)
from .graphs import run_business_graph
from .memory import update_memory
from .metrics import QOpportunity, patient_equal_q
from .model_gateway import (
    ProviderAdapter,
    UnifiedModelGateway,
    expected_cache_namespace,
)
from .persistence import ArtifactRepository, AttemptLease, RunRepository, utc_now
from .repair import (
    IndependentRepairEvaluation,
    apply_local_repair,
    evaluate_local_repair,
)
from .replay import exact_replay_input_hash, object_ref, prepare_replay
from .rsi import RSITrajectoryPlan, validate_rsi_pair
from .transitions import derive_decision_transition, derive_model_transition


class ExecutionError(RuntimeError):
    pass


class ExecutionModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ExecutionSettings(ExecutionModel):
    run_id: str
    patient_id: str
    purpose: Literal["D_evo", "D_cal", "D_accept", "D_transfer", "D_locked", "D_external"]
    condition: str
    repetition: int = Field(ge=0)
    definition: ExperimentDefinition
    model: str
    system_version: str
    memory_policy_version: str
    episode_id: str
    max_model_requests: int = Field(ge=0)
    max_total_tokens: int | None = Field(default=None, ge=0)
    max_output_tokens: int = Field(default=8192, gt=0)
    timeout_seconds: float = Field(default=120, gt=0)
    authorization_ref: str | None = None
    authorization_expires_at: float | None = None
    executor_id: str = "pdac-v21-domain-executor"
    code_commit: str = "development"


class RepairInstruction(ExecutionModel):
    claim: FeedbackClaim
    verification: VerificationRecord
    allowed_field_paths: tuple[str, ...]
    patch: tuple[tuple[str, str], ...]
    permitted_verifier_refs: tuple[ArtifactRef, ...]
    evaluation: IndependentRepairEvaluation | None = None
    rerun_config_ref: ArtifactRef


class ReviewSubmission(ExecutionModel):
    submission_id: str
    data_origin: Literal["SYNTHETIC"]
    mode_status: Literal["ACCEPTABLE", "UNACCEPTABLE", "UNDETERMINED"]
    action_status: Literal["ACCEPTABLE", "UNACCEPTABLE", "UNDETERMINED"]


class CheckpointExecutionInput(ExecutionModel):
    release: ReleasePackage
    task: TaskContract | None = None
    packet_sha256: str
    transition: CheckpointTransition | None = None
    decision_rationale_change: str | None = None
    repair: RepairInstruction | None = None
    review: ReviewSubmission | None = None
    resume_submission_id: str | None = None
    guideline_context: dict[str, Any] | None = None
    attempt: int = Field(default=1, ge=1)


class TrajectoryExecutionInput(ExecutionModel):
    settings: ExecutionSettings
    checkpoints: tuple[CheckpointExecutionInput, ...] = Field(min_length=1)


class RepairExecutionRecord(ExecutionModel):
    attempt: LocalRepairAttempt
    outcome: str
    clinical_success_claim_permitted: bool


class CheckpointExecutionRecord(ExecutionModel):
    release: ReleasePackage
    replay: ReplayInput
    memory: PatientMemorySnapshot
    plan: DecisionPlan
    commitments: tuple[ConditionCommitment, ...]
    requests: tuple[ModelRequest, ...]
    model_results: tuple[ModelCallResult, ...]
    repairs: tuple[RepairExecutionRecord, ...]
    condition_input: ConditionDecisionInput
    cognitive_transition: CognitiveTransition | None
    decision_transition: DecisionTransition | None
    review_assignment_id: str


class CheckpointExecutionResult(ExecutionModel):
    status: Literal["COMPLETED", "FAILED", "EXTERNAL_OUTCOME_UNKNOWN"]
    unit_id: str
    attempt_id: str
    input_sha256: str
    review_submission_id: str | None
    record: CheckpointExecutionRecord | None
    error_ref: ArtifactRef | None = None


class TrajectoryExecutionReceipt(ExecutionModel):
    status: Literal["COMPLETED", "WAITING_FOR_REVIEW", "FAILED", "EXTERNAL_OUTCOME_UNKNOWN"]
    data_origin: DataOrigin
    run_id: str
    checkpoints: tuple[CheckpointExecutionResult, ...]
    statistics: dict[str, Any]
    model_called: bool
    synthetic_review_submissions: int


def _producer(settings: ExecutionSettings, actor_type: ActorType, actor_id: str) -> Producer:
    prompt_hash = canonical_sha256({"memory": MEMORY_PROMPT, "decision": DECISION_PROMPT})
    return Producer(
        actor_type=actor_type,
        actor_id=actor_id,
        run_id=settings.run_id,
        code_commit=settings.code_commit,
        model=settings.model if actor_type == ActorType.MODEL else None,
        prompt_sha256=prompt_hash if actor_type == ActorType.MODEL else None,
        config_sha256=canonical_sha256(settings.model_dump(mode="json", exclude={"definition"})),
    )


MEMORY_PROMPT = (
    "PDAC v2.1 Memory construction. Return only one strict JSON object with evidence, beliefs, "
    "uncertainties and update_log. Use only supplied permitted citations; preserve explicit "
    "positive, negative, indeterminate and not-mentioned states. This is a model proposal, not clinical truth."
)
DECISION_PROMPT = (
    "PDAC v2.1 Decision construction. Return only one strict JSON object with mode, plan_state, "
    "actions, proposed_next_step, unresolved_issue_refs, supporting_evidence_refs, commitments, "
    "alternative_pathway and reassessment_plan. Preserve unchanged commitments by omitting them."
)


def _context(settings: ExecutionSettings) -> InvocationContext:
    base = {
        "patient_id": settings.patient_id,
        "purpose": settings.purpose,
        "condition": settings.condition,
        "repetition": settings.repetition,
        "run_id": settings.run_id,
        "budget_id": "BUDGET-" + settings.run_id,
    }
    provisional = InvocationContext(**base, cache_namespace="x")
    return provisional.model_copy(update={"cache_namespace": expected_cache_namespace(provisional)})


def _condition_input(
    settings: ExecutionSettings,
    release: ReleasePackage,
    previous: CheckpointExecutionRecord | None,
) -> ConditionDecisionInput:
    enabled = tuple(
        (component, object_ref(previous.memory) if previous is not None else ArtifactRef(
            artifact_id="INITIAL-MEMORY-" + component + "-" + settings.run_id,
            revision_id="INITIAL",
            sha256=release.content_sha256,
            hash_domain="CANONICAL_JSON_SHA256",
            media_type="application/json",
        ))
        for component in settings.definition.enabled_memory_components
    )
    if settings.condition.startswith("Z"):
        return build_condition_decision_input(
            settings.definition,
            release,
            enabled_memory_refs=enabled,
            measurement_refs=(),
            run_id=settings.run_id,
            repetition=settings.repetition,
            z0_measurement_mode=None,
            development_only=settings.purpose == "D_evo",
        ).decision_input
    return ConditionDecisionInput(
        condition=settings.condition,
        patient_id=settings.patient_id,
        release_ref=object_ref(release),
        permitted_source_refs=tuple(item.evidence_version_ref for item in release.permitted_citations),
        enabled_memory_refs=enabled,
        allowed_tool_names=settings.definition.allowed_tool_names,
        session_namespace=canonical_sha256({
            "run_id": settings.run_id,
            "patient_id": settings.patient_id,
            "condition": settings.condition,
            "repetition": settings.repetition,
        }),
    )


def _request(
    settings: ExecutionSettings,
    item: CheckpointExecutionInput,
    bundle,
    condition_input: ConditionDecisionInput,
    stage: Literal["MEMORY", "DECISION"],
    memory: PatientMemorySnapshot | None = None,
    repair_sequence: int = 0,
) -> ModelRequest:
    replay = bundle.replay
    visible: dict[str, Any] = {
        "release_ref": object_ref(item.release).model_dump(mode="json"),
        "checkpoint_ref": item.release.checkpoint_ref.model_dump(mode="json"),
        "task_ref": item.release.task_ref.model_dump(mode="json"),
        "permitted_citations": [value.model_dump(mode="json") for value in item.release.permitted_citations],
        "condition_input": {
            **condition_input.__dict__,
            "release_ref": condition_input.release_ref.model_dump(mode="json"),
            "permitted_source_refs": [ref.model_dump(mode="json") for ref in condition_input.permitted_source_refs],
            "enabled_memory_refs": [
                [component, ref.model_dump(mode="json")]
                for component, ref in condition_input.enabled_memory_refs
            ],
        },
        "exact_replay_input_sha256": replay.exact_input_sha256,
    }
    visible["previous_memory"] = (
        bundle.previous_memory.model_dump(mode="json") if bundle.previous_memory else None)
    if stage == "DECISION":
        if memory is None:
            raise ExecutionError("DECISION_REQUEST_REQUIRES_CURRENT_MEMORY")
        enabled = set(settings.definition.enabled_memory_components)
        visible["enabled_memory_components"] = settings.definition.enabled_memory_components
        visible["current_memory"] = {
            "checkpoint_ref": memory.checkpoint_ref.model_dump(mode="json"),
            "evidence": [value.model_dump(mode="json") for value in memory.evidence] if "E" in enabled else [],
            "beliefs": [value.model_dump(mode="json") for value in memory.beliefs] if "B" in enabled else [],
            "uncertainties": [value.model_dump(mode="json") for value in memory.uncertainties] if "U" in enabled else [],
        }
        visible["previous_decision"] = (
            bundle.previous_decision.model_dump(mode="json") if bundle.previous_decision else None)
        visible["condition_commitments"] = [
            value.model_dump(mode="json") for value in bundle.commitments]
    if item.guideline_context is not None:
        visible["frozen_guideline_context"] = item.guideline_context
    request_id = "REQ-" + canonical_sha256({
        "run_id": settings.run_id,
        "checkpoint": replay.checkpoint_ref.model_dump(mode="json"),
        "input": replay.exact_input_sha256,
        "stage": stage,
        "repair_sequence": repair_sequence,
    })[:32]
    prompt = MEMORY_PROMPT if stage == "MEMORY" else DECISION_PROMPT
    return ModelRequest(
        request_id=request_id,
        messages=(
            ModelMessage(role="system", content=prompt),
            ModelMessage(role="user", content=canonical_json(visible)),
        ),
        model=settings.model,
        max_output_tokens=settings.max_output_tokens,
        timeout_seconds=settings.timeout_seconds,
        output_contract="PDAC21_" + stage + "_CANDIDATE_V1",
    )


def _store(artifacts: ArtifactRepository, value: Any, artifact_id: str, revision_id: str = "1") -> ArtifactRef:
    return artifacts.put_immutable(value, artifact_id=artifact_id, revision_id=revision_id)


def _invoke_sync(gateway: UnifiedModelGateway, request: ModelRequest, context: InvocationContext) -> ModelCallResult:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(gateway.invoke(request, context))
    raise ExecutionError("SYNCHRONOUS_DOMAIN_EXECUTOR_CANNOT_RUN_INSIDE_AN_EVENT_LOOP")


class SequentialDomainExecutor:
    def __init__(
        self,
        repository: RunRepository,
        runtime_connection: sqlite3.Connection,
        adapter: ProviderAdapter,
        *,
        clock=utc_now,
    ):
        self.repository = repository
        self.artifacts = repository.artifacts
        self.runtime_connection = runtime_connection
        self.gateway = UnifiedModelGateway(adapter, repository=repository)
        self.clock = clock

    def execute_trajectory(
        self,
        value: TrajectoryExecutionInput,
        *,
        rsi_plan: RSITrajectoryPlan | None = None,
        after_commit=None,
    ) -> TrajectoryExecutionReceipt:
        settings = value.settings
        self._validate_settings(value, rsi_plan)
        self.repository.ensure_run(
            settings.run_id,
            settings.patient_id,
            settings.purpose,
            max_model_requests=settings.max_model_requests,
        )
        self.gateway.start_run(_context(settings), settings.episode_id, [item.release for item in value.checkpoints],
            settings.model, {"PDAC21_MEMORY_CANDIDATE_V1", "PDAC21_DECISION_CANDIDATE_V1"},
            canonical_sha256(settings.model_dump(mode="json")), authorized_by=settings.authorization_ref,
            expires_at=settings.authorization_expires_at,
            resume=any(item.resume_submission_id is not None for item in value.checkpoints))
        results: list[CheckpointExecutionResult] = []
        previous: CheckpointExecutionRecord | None = None
        synthetic_reviews = 0
        previous_task = None
        for item in value.checkpoints:
            result, previous = self._execute_checkpoint(
                settings, item, previous, after_commit=after_commit, previous_task=previous_task)
            previous_task = item.task
            results.append(result)
            if result.status != "COMPLETED":
                break
            if result.review_submission_id is None:
                if item.review is None:
                    return self._receipt("WAITING_FOR_REVIEW", settings, results, 0)
                self._submit_synthetic_review(result, item)
                synthetic_reviews += 1
                resumed = run_business_graph(
                    self.repository,
                    self.runtime_connection,
                    run_id=settings.run_id,
                    unit_id=result.unit_id,
                    attempt_id=result.attempt_id,
                    input_sha256=result.input_sha256,
                    executor_id=settings.executor_id,
                    review_assignment_id=previous.review_assignment_id,
                    executor=self._forbidden_rerun,
                    resume_submission_id=item.review.submission_id,
                )
                result = result.model_copy(update={
                    "review_submission_id": resumed["review_submission_id"]})
                results[-1] = result
        status = ("COMPLETED" if len(results) == len(value.checkpoints)
                  and all(item.status == "COMPLETED" for item in results)
                  else results[-1].status)
        return self._receipt(status, settings, results, synthetic_reviews)

    def _execute_checkpoint(self, settings, item, previous, *, after_commit, previous_task=None):
        bundle = self._replay(settings, item, previous, previous_task)
        replay = bundle.replay
        condition_input = _condition_input(settings, item.release, previous)
        unit_id = item.release.checkpoint_ref.artifact_id
        attempt_id = "ATTEMPT-" + canonical_sha256({
            "input": replay.exact_input_sha256, "attempt": item.attempt})[:24]
        assignment_id = "REVIEW-" + canonical_sha256({
            "run": settings.run_id, "unit": unit_id, "input": replay.exact_input_sha256})[:24]
        questionnaire_hash = (
            item.release.questionnaire_ref.sha256 if item.release.questionnaire_ref
            else canonical_sha256({"form": "PDAC21_MODEL_OUTPUT_REVIEW_V1"})
        )
        self.repository.create_review_assignment(
            assignment_id, settings.run_id, item.release.checkpoint_ref,
            item.packet_sha256, questionnaire_hash, item.release.clinical_content_sha256)

        def executor(lease: AttemptLease):
            return self._build_stage_result(
                settings, item, bundle, condition_input, previous, assignment_id, lease, previous_task)

        graph_result = run_business_graph(
            self.repository,
            self.runtime_connection,
            run_id=settings.run_id,
            unit_id=unit_id,
            attempt_id=attempt_id,
            input_sha256=replay.exact_input_sha256,
            executor_id=settings.executor_id,
            review_assignment_id=assignment_id,
            executor=executor,
            resume_submission_id=item.resume_submission_id,
            after_commit=after_commit,
        )
        stage = validate_stage_result(graph_result["stage_result"])
        record = None
        error_ref = None
        if isinstance(stage, CompletedStageResult):
            record = CheckpointExecutionRecord.model_validate_json(
                self.artifacts.read(stage.output_ref))
        elif isinstance(stage, FailedStageResult):
            error_ref = stage.error_ref
        return CheckpointExecutionResult(
            status=stage.status.value,
            unit_id=unit_id,
            attempt_id=attempt_id,
            input_sha256=replay.exact_input_sha256,
            review_submission_id=graph_result.get("review_submission_id"),
            record=record,
            error_ref=error_ref,
        ), record or previous

    def _call(self, settings, release, request):
        context = _context(settings)
        self.gateway.bind_request(request, context, settings.episode_id, [release])
        return _invoke_sync(self.gateway, request, context)

    def _build_stage_result(self, settings, item, bundle, condition_input, previous, assignment_id, lease, previous_task):
        replay = bundle.replay
        requests: list[ModelRequest] = []
        calls: list[ModelCallResult] = []
        try:
            memory_request = _request(settings, item, bundle, condition_input, "MEMORY")
            requests.append(memory_request)
            memory_call = self._call(settings, item.release, memory_request)
            calls.append(memory_call)
            if memory_call.status != "SUCCESS":
                return self._technical_failure(lease, memory_call, "MEMORY_MODEL_CALL_NOT_SUCCESSFUL")
            memory_raw = self._raw_output(memory_call)
            memory = update_memory(
                bundle,
                memory_call.parsed_json or {},
                raw_output_ref=memory_raw,
                memory_policy_version=settings.memory_policy_version,
                system_version=settings.system_version,
                episode_id=settings.episode_id,
                producer=_producer(settings, ActorType.MODEL, "memory-builder"),
                created_at=self.clock(),
            )
            decision_request = _request(
                settings, item, bundle, condition_input, "DECISION", memory=memory)
            requests.append(decision_request)
            decision_call = self._call(settings, item.release, decision_request)
            calls.append(decision_call)
            if decision_call.status != "SUCCESS":
                return self._technical_failure(lease, decision_call, "DECISION_MODEL_CALL_NOT_SUCCESSFUL")
            decision = self._decision(
                settings, bundle, memory, decision_call)
            repairs: list[RepairExecutionRecord] = []
            if item.repair is not None:
                if settings.definition.family == "B_F0_F2" and not settings.definition.critic_affects_current_output:
                    raise ExecutionError("FEEDBACK_CONDITION_CANNOT_REPAIR_CURRENT_OUTPUT")
                repair_record, memory, decision, repair_requests, repair_calls = self._repair(
                    settings, item, bundle, condition_input, memory, decision)
                repairs.append(repair_record)
                requests.extend(repair_requests)
                calls.extend(repair_calls)
            cognitive = None
            decision_transition = None
            if previous is not None and item.transition is not None:
                cognitive = derive_model_transition(
                    item.transition, previous.memory, memory,
                    require_independent_review=item.release.purpose == "MODEL_FORMAL",
                    endpoint_releases=(previous.release, item.release),
                    endpoint_tasks=(previous_task, item.task) if previous_task and item.task else None,
                    producer=_producer(settings, ActorType.PROGRAM, "transition-deriver"),
                    created_at=self.clock())
                decision_transition = derive_decision_transition(
                    object_ref(item.transition), previous.plan, decision.plan,
                    rationale_change=item.decision_rationale_change or "",
                    producer=_producer(settings, ActorType.PROGRAM, "transition-deriver"),
                    created_at=self.clock())
            record = CheckpointExecutionRecord(
                release=item.release,
                replay=replay,
                memory=memory,
                plan=decision.plan,
                commitments=decision.commitments,
                requests=tuple(requests),
                model_results=tuple(calls),
                repairs=tuple(repairs),
                condition_input=condition_input,
                cognitive_transition=cognitive,
                decision_transition=decision_transition,
                review_assignment_id=assignment_id,
            )
            record_ref = _store(
                self.artifacts, record, "CHECKPOINT-EXECUTION-" + lease.key.run_id,
                revision_id=lease.key.attempt_id)
            receipt_ref = _store(self.artifacts, {
                "run_id": settings.run_id,
                "checkpoint_ref": item.release.checkpoint_ref.model_dump(mode="json"),
                "exact_input_sha256": replay.exact_input_sha256,
                "request_sha256": [call.request_sha256 for call in calls],
                "memory_ref": object_ref(memory).model_dump(mode="json"),
                "plan_ref": object_ref(decision.plan).model_dump(mode="json"),
                "completeness": decision.completeness_receipt.model_dump(mode="json"),
                "data_origin": item.release.data_origin.value,
            }, "CHECKPOINT-RECEIPT-" + lease.key.run_id, revision_id=lease.key.attempt_id)
            return CompletedStageResult(
                run_id=lease.key.run_id,
                unit_id=lease.key.unit_id,
                attempt_id=lease.key.attempt_id,
                input_sha256=lease.key.input_sha256,
                partial_refs=(memory_raw,),
                output_ref=record_ref,
                receipt_ref=receipt_ref,
            )
        except Exception as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            error_ref = _store(self.artifacts, {
                "error_type": type(exc).__name__,
                "error_code": str(exc),
                "run_id": settings.run_id,
                "checkpoint_ref": item.release.checkpoint_ref.model_dump(mode="json"),
                "request_sha256": [call.request_sha256 for call in calls],
                "data_origin": item.release.data_origin.value,
            }, "CHECKPOINT-ERROR-" + lease.key.run_id, revision_id=lease.key.attempt_id)
            return FailedStageResult(
                run_id=lease.key.run_id,
                unit_id=lease.key.unit_id,
                attempt_id=lease.key.attempt_id,
                input_sha256=lease.key.input_sha256,
                partial_refs=(),
                error_ref=error_ref,
            )

    def _decision(self, settings, replay, memory, call):
        candidate = call.parsed_json or {}
        enabled = set(settings.definition.enabled_memory_components)
        allowed_evidence = {item.model_evidence_id for item in memory.evidence} if "E" in enabled else set()
        allowed_uncertainties = {item.uncertainty_id for item in memory.uncertainties} if "U" in enabled else set()
        evidence_refs = set(candidate.get("supporting_evidence_refs", []))
        uncertainty_refs = set(candidate.get("unresolved_issue_refs", []))
        for action in candidate.get("actions", []):
            evidence_refs.update(action.get("evidence_refs", []))
            uncertainty_refs.update(action.get("uncertainty_refs", []))
        for commitment in candidate.get("commitments", []):
            evidence_refs.update(commitment.get("depends_on_evidence_ids", []))
            uncertainty_refs.update(commitment.get("depends_on_uncertainty_ids", []))
        if not evidence_refs.issubset(allowed_evidence) or not uncertainty_refs.issubset(allowed_uncertainties):
            raise ExecutionError("DECISION_REFERENCES_MEMORY_DISABLED_FOR_CONDITION")
        return build_decision(
            replay,
            memory,
            candidate,
            raw_output_ref=self._raw_output(call),
            producer=_producer(settings, ActorType.MODEL, "decision-builder"),
            created_at=self.clock(),
        )

    def _repair(self, settings, item, bundle, condition_input, memory, decision):
        replay = bundle.replay
        instruction = item.repair
        assert instruction is not None
        program = _producer(settings, ActorType.PROGRAM, "local-repair-service")
        applied = apply_local_repair(
            memory,
            item.release,
            instruction.claim,
            instruction.verification,
            allowed_field_paths=instruction.allowed_field_paths,
            patch=instruction.patch,
            permitted_verifier_refs=instruction.permitted_verifier_refs,
            require_blinded_verifier=True,
            producer=program,
            created_at=self.clock(),
        )
        evaluation_ref = instruction.evaluation.evaluation_ref if instruction.evaluation else None
        attempt = seal(LocalRepairAttempt(
            object_id="REPAIR-" + canonical_sha256((settings.run_id, replay.exact_input_sha256))[:24],
            revision_id="1",
            parent_revision_id=None,
            created_at=self.clock(),
            producer=program,
            input_bindings=(),
            patient_id=settings.patient_id,
            verification_ref=object_ref(instruction.verification),
            original_output_ref=object_ref(memory),
            allowed_field_paths=instruction.allowed_field_paths,
            patch=instruction.patch,
            unchanged_content_sha256=applied.unchanged_content_sha256,
            fixed_input_ref=object_ref(item.release),
            rerun_config_ref=instruction.rerun_config_ref,
            repaired_output_ref=object_ref(applied.repaired),
            independent_evaluation_ref=evaluation_ref,
            defect_corrected=instruction.evaluation.defect_corrected if instruction.evaluation else None,
            acceptable_plan_preserved=instruction.evaluation.acceptable_plan_preserved if instruction.evaluation else None,
            data_origin=item.release.data_origin,
            content_sha256=None,
        ))
        outcome = evaluate_local_repair(
            attempt,
            memory,
            item.release,
            instruction.claim,
            instruction.verification,
            permitted_verifier_refs=instruction.permitted_verifier_refs,
            require_blinded_verifier=True,
            evaluation=instruction.evaluation,
        )
        repair_request = _request(
            settings, item, bundle, condition_input, "DECISION",
            memory=applied.repaired, repair_sequence=1)
        repair_call = self._call(settings, item.release, repair_request)
        if repair_call.status != "SUCCESS":
            raise ExecutionError("REPAIRED_DECISION_MODEL_CALL_NOT_SUCCESSFUL")
        repaired_decision = self._decision(settings, bundle, applied.repaired, repair_call)
        return (
            RepairExecutionRecord(
                attempt=attempt,
                outcome=outcome.status,
                clinical_success_claim_permitted=outcome.clinical_success_claim_permitted,
            ),
            applied.repaired,
            repaired_decision,
            [repair_request],
            [repair_call],
        )

    def _raw_output(self, call: ModelCallResult) -> ArtifactRef:
        if call.raw_content is None:
            raise ExecutionError("SUCCESSFUL_MODEL_CALL_HAS_NO_RAW_OUTPUT")
        return _store(
            self.artifacts,
            call.raw_content.encode("utf-8"),
            call.invocation_id + "-domain-raw",
        )

    def _technical_failure(self, lease, call, code):
        if call.status == "EXTERNAL_OUTCOME_UNKNOWN":
            invocation_ref = _store(self.artifacts, call, call.invocation_id)
            return UnknownStageResult(
                run_id=lease.key.run_id,
                unit_id=lease.key.unit_id,
                attempt_id=lease.key.attempt_id,
                input_sha256=lease.key.input_sha256,
                partial_refs=(),
                invocation_ref=invocation_ref,
            )
        error_ref = _store(self.artifacts, {"error_code": code, "model_result": call}, call.invocation_id + "-failure")
        return FailedStageResult(
            run_id=lease.key.run_id,
            unit_id=lease.key.unit_id,
            attempt_id=lease.key.attempt_id,
            input_sha256=lease.key.input_sha256,
            partial_refs=(),
            error_ref=error_ref,
        )

    def _replay(self, settings, item, previous, previous_task=None):
        context = _context(settings)
        previous_memory_ref = object_ref(previous.memory) if previous else None
        previous_decision_ref = object_ref(previous.plan) if previous else None
        commitments = previous.commitments if previous else ()
        commitment_refs = tuple(object_ref(value) for value in commitments)
        replay = seal(ReplayInput(
            object_id="REPLAY-" + settings.run_id + "-" + item.release.checkpoint_ref.artifact_id,
            revision_id="REV-" + canonical_sha256((item.release.content_sha256, item.attempt))[:24],
            parent_revision_id=None,
            created_at=self.clock(),
            producer=_producer(settings, ActorType.PROGRAM, "replay-builder"),
            input_bindings=(),
            patient_id=settings.patient_id,
            run_id=settings.run_id,
            release_ref=object_ref(item.release),
            checkpoint_ref=item.release.checkpoint_ref,
            task_ref=item.release.task_ref,
            previous_memory_ref=previous_memory_ref,
            previous_decision_ref=previous_decision_ref,
            condition_commitment_refs=commitment_refs,
            exact_input_sha256=exact_replay_input_hash(
                item.release,
                item.packet_sha256,
                previous_memory_ref,
                previous_decision_ref,
                commitment_refs,
                context.cache_namespace,
            ),
            cache_namespace=context.cache_namespace,
            data_origin=item.release.data_origin,
            content_sha256=None,
        ))
        bundle = prepare_replay(
            replay,
            item.release,
            packet_sha256=item.packet_sha256,
            previous_memory=previous.memory if previous else None,
            previous_release=previous.release if previous else None,
            transition_tasks=(previous_task, item.task) if previous_task and item.task else None,
            previous_decision=previous.plan if previous else None,
            commitments=commitments,
            transition=item.transition,
        )
        return bundle

    def _validate_settings(self, value, rsi_plan):
        settings = value.settings
        verify_sealed(settings.definition)
        if settings.definition.condition != settings.condition:
            raise ExecutionError("EXECUTION_CONDITION_DEFINITION_MISMATCH")
        if settings.definition.max_model_requests != settings.max_model_requests:
            raise ExecutionError("EXECUTION_BUDGET_DEFINITION_MISMATCH")
        if settings.definition.data_origin != DataOrigin.SYNTHETIC and settings.definition.freeze_status != "FROZEN":
            raise ExecutionError("NON_SYNTHETIC_EXECUTION_REQUIRES_FROZEN_DEFINITION")
        if settings.purpose == "D_evo" and any(
                item.release.purpose != "MODEL_DEVELOPMENT" for item in value.checkpoints):
            raise ExecutionError("D_EVO_REQUIRES_DEVELOPMENT_RELEASES")
        for index, item in enumerate(value.checkpoints):
            verify_sealed(item.release)
            if settings.purpose != "D_evo" and item.release.purpose != "MODEL_FORMAL":
                raise ExecutionError("RESEARCH_REQUIRES_FORMAL_RELEASE")
            if item.release.patient_id != settings.patient_id:
                raise ExecutionError("EXECUTION_CROSS_PATIENT_RELEASE")
            if item.review is not None and item.release.data_origin != DataOrigin.SYNTHETIC:
                raise ExecutionError("AUTOMATIC_REVIEW_SUBMISSION_ONLY_FOR_SYNTHETIC_DATA")
            if item.review is not None and item.resume_submission_id is not None:
                raise ExecutionError("AUTOMATIC_REVIEW_AND_EXTERNAL_RESUME_ARE_MUTUALLY_EXCLUSIVE")
            if index == 0 and item.transition is not None:
                raise ExecutionError("FIRST_CHECKPOINT_CANNOT_HAVE_INCOMING_TRANSITION")
            if index > 0 and (item.transition is None or not item.decision_rationale_change):
                raise ExecutionError("SUBSEQUENT_CHECKPOINT_REQUIRES_TRANSITION_AND_RATIONALE")
            if settings.condition == "B2" and item.guideline_context is None:
                raise ExecutionError("B2_REQUIRES_EXPLICIT_FROZEN_GUIDELINE_CONTEXT")
            if settings.condition != "B2" and item.guideline_context is not None:
                raise ExecutionError("GUIDELINE_CONTEXT_NOT_PERMITTED_FOR_CONDITION")
        if rsi_plan is not None and (
                rsi_plan.condition != settings.condition
                or rsi_plan.base_system_ref != settings.definition.base_system_ref
                or settings.patient_id not in rsi_plan.patient_ids
                or rsi_plan.feedback_opportunities != sum(item.repair is not None for item in value.checkpoints)
                or rsi_plan.candidate_version_cap < 1
                or (settings.max_total_tokens is not None and settings.max_total_tokens > rsi_plan.token_budget)):
            raise ExecutionError("RSI_TRAJECTORY_EXECUTION_BINDING_MISMATCH")

    def _submit_synthetic_review(self, result, item):
        review = item.review
        record = result.record
        assert review is not None and record is not None
        assignment_id = record.review_assignment_id
        assignment = self.repository.connection.execute(
            "SELECT * FROM review_assignments WHERE assignment_id=?", (assignment_id,)).fetchone()
        if assignment is None:
            raise ExecutionError("REVIEW_ASSIGNMENT_NOT_FOUND")
        payload = {
            "bindings": {
                "packet_sha256": assignment["packet_sha256"],
                "questionnaire_sha256": assignment["questionnaire_sha256"],
                "clinical_content_sha256": assignment["clinical_content_sha256"],
                "checkpoint_ref": record.release.checkpoint_ref.model_dump(mode="json"),
            },
            "data_origin": DataOrigin.SYNTHETIC.value,
            "mode_status": review.mode_status,
            "action_status": review.action_status,
            "clinical_reference": False,
        }
        self.repository.submit_review(
            assignment_id, review.submission_id, payload, expected_revision=assignment["revision"])

    def _receipt(self, status, settings, results, synthetic_reviews):
        records = [item.record for item in results if item.record is not None]
        costs = self._costs(records)
        budget = account_experiment_budget(
            settings.definition,
            costs,
            maximum_total_tokens=settings.max_total_tokens,
        )
        q_rows = []
        for item in results:
            if item.record is None or item.review_submission_id is None:
                continue
            submission = self.repository.review_submission(
                item.record.review_assignment_id, item.review_submission_id, settings.run_id)
            payload = submission["payload"]
            if payload.get("data_origin") != DataOrigin.SYNTHETIC.value:
                continue
            q_rows.append(QOpportunity(
                patient_id=settings.patient_id,
                checkpoint_id=item.record.release.checkpoint_ref.artifact_id,
                condition=settings.condition,
                repetition=settings.repetition,
                technical_success=item.status == "COMPLETED",
                mode_status=payload["mode_status"],
                action_status=payload["action_status"],
            ))
        estimate = patient_equal_q(tuple(q_rows), metric_id="Q_usable") if q_rows else None
        return TrajectoryExecutionReceipt(
            status=status,
            data_origin=DataOrigin.SYNTHETIC if all(
                item.record is None or item.record.release.data_origin == DataOrigin.SYNTHETIC
                for item in results) else DataOrigin.REAL_CLINICAL,
            run_id=settings.run_id,
            checkpoints=tuple(results),
            statistics={
                "scope": "SYNTHETIC_ENGINEERING_ONLY" if q_rows else "NO_CLINICAL_REFERENCE_SUPPLIED",
                "budget": budget.__dict__,
                "q_usable": estimate.__dict__ if estimate else None,
            },
            model_called=any(
                call.provider_invocation_occurred
                for record in records for call in record.model_results),
            synthetic_review_submissions=synthetic_reviews,
        )

    @staticmethod
    def _costs(records):
        grouped: dict[str, list[ModelCallResult]] = defaultdict(list)
        for record in records:
            for request, call in zip(record.requests, record.model_results, strict=True):
                stage = "MEMORY" if "_MEMORY_" in request.output_contract else "DECISION"
                if call.provider_invocation_occurred:
                    grouped[stage].append(call)
        result = []
        for stage in ("MEMORY", "DECISION"):
            calls = grouped.get(stage, [])
            if not calls:
                continue
            known = all(call.usage.status == "REPORTED" and call.usage.total_tokens is not None for call in calls)
            usage = Usage(
                status="REPORTED" if known else "UNKNOWN",
                prompt_tokens=sum(call.usage.prompt_tokens or 0 for call in calls) if known else None,
                completion_tokens=sum(call.usage.completion_tokens or 0 for call in calls) if known else None,
                total_tokens=sum(call.usage.total_tokens or 0 for call in calls) if known else None,
            )
            result.append(StageCost(stage, sum(len(call.attempts) for call in calls), usage))
        if not result:
            result.append(StageCost("DECISION", 0, Usage(
                status="REPORTED", prompt_tokens=0, completion_tokens=0, total_tokens=0)))
        if not any(item.stage == "DECISION" for item in result):
            result.append(StageCost("DECISION", 0, Usage(
                status="REPORTED", prompt_tokens=0, completion_tokens=0, total_tokens=0)))
        if not any(item.stage == "MEMORY" for item in result):
            result.append(StageCost("MEMORY", 0, Usage(
                status="REPORTED", prompt_tokens=0, completion_tokens=0, total_tokens=0)))
        return tuple(result)

    @staticmethod
    def _forbidden_rerun(_):
        raise ExecutionError("COMMITTED_DOMAIN_EXECUTOR_RERAN")


def execute_rsi_pair(
    executor: SequentialDomainExecutor,
    long_input: TrajectoryExecutionInput,
    long_plan: RSITrajectoryPlan,
    single_input: TrajectoryExecutionInput,
    single_plan: RSITrajectoryPlan,
) -> tuple[TrajectoryExecutionReceipt, TrajectoryExecutionReceipt]:
    validate_rsi_pair(long_plan, single_plan)
    long_result = executor.execute_trajectory(long_input, rsi_plan=long_plan)
    single_result = executor.execute_trajectory(single_input, rsi_plan=single_plan)
    return long_result, single_result


def runtime_connection(path: str | Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(path), check_same_thread=False)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=FULL")
    return connection
