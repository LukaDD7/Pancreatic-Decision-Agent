from __future__ import annotations

import pytest

from pancreatic_agent.contracts.pdac_v21.common import (
    FreezeStatus,
    InvocationContext,
    Usage,
)
from pancreatic_agent.contracts.pdac_v21.experiments import (
    DatasetAssignment,
    ExposureEvent,
    ResearchRunManifest,
    RunReceipt,
)
from pancreatic_agent.sequential.isolation import (
    IsolationError,
    PatientIsolation,
    ReaderGrant,
    isolated_run_directory,
    validate_run_manifest,
    validate_run_receipt,
)
from pancreatic_agent.sequential.model_gateway import expected_cache_namespace
from pancreatic_agent.sequential.persistence import ArtifactRepository, RunRepository
from tests.sequential.helpers import ZERO_HASH, artifact, make_object


def assignment(patient="P", dataset="D_evo", role=None):
    return make_object(DatasetAssignment, "ASSIGN-" + patient, patient_id=patient, dataset=dataset,
                       calibration_role=role, assigned_by_ref=artifact("SPLIT"))


def context(patient="P", purpose="D_evo", condition="Z0", repetition=0):
    value = InvocationContext(
        patient_id=patient, purpose=purpose, condition=condition, repetition=repetition,
        run_id="RUN-" + patient + "-" + condition + "-" + str(repetition),
        budget_id="BUDGET-1", cache_namespace="PENDING")
    return value.model_copy(update={"cache_namespace": expected_cache_namespace(value)})


def grant(patient="P", purpose="D_evo", role="MEMORY_DECISION", refs=(), tmp_path=None):
    ctx = context(patient, purpose)
    return ReaderGrant(
        reader_id="synthetic-reader", role=role, patient_id=patient, context=ctx,
        permitted_refs=refs, run_directory=isolated_run_directory(tmp_path, ctx))


def manifest():
    return make_object(
        ResearchRunManifest, "MANIFEST-1", run_id="RUN-PLANNED", patient_ids=("P",),
        purposes=("D_evo",), planned_matrix=(("P", "CP-1", "Z0", 0), ("P", "CP-1", "Z0", 1)),
        checkpoint_refs=(artifact("CP-1"),), transition_refs=(), release_refs=(),
        questionnaire_refs=(), system_version="SYS-1", code_commit="development",
        dependency_lock_sha256=ZERO_HASH, schema_pack_sha256=ZERO_HASH,
        dictionary_sha256=ZERO_HASH, graph_topology_sha256=ZERO_HASH,
        prompt_sha256=ZERO_HASH, provider_config_sha256=ZERO_HASH, tool_config_sha256=ZERO_HASH,
        budget_id="BUDGET-1", max_model_requests=4, max_total_tokens=None, seed=1,
        independent_repetitions=2, planned_evaluation_refs=(), freeze_status=FreezeStatus.DRAFT)


def receipt(status="NOT_RUN"):
    return make_object(
        RunReceipt, "RECEIPT-" + status, planned_run_id="RUN-PLANNED", run_status=status,
        exact_visible_input_sha256=None, permitted_source_catalog_ref=None,
        model_response_raw_ref=None, parsed_output_ref=None, format_feedback_count=0,
        error_path=(), memory_state_ref=None, cache_namespace=context().cache_namespace,
        cache_hit=False, usage=Usage(status="UNKNOWN", prompt_tokens=None,
            completion_tokens=None, total_tokens=None),
        final_output_sha256=ZERO_HASH if status == "COMPLETED" else None,
        no_model_replay=False, runtime_checkpoint_id=None)


def test_reg001_patient_cannot_be_reassigned_to_another_dataset():
    with pytest.raises(IsolationError, match="PATIENT_DATASET_REASSIGNMENT_FORBIDDEN"):
        PatientIsolation([assignment(), assignment(dataset="D_cal", role="CALIBRATION")])


def test_patient_purpose_exact_artifact_and_cache_are_enforced(tmp_path):
    registry = PatientIsolation([assignment()])
    artifacts = ArtifactRepository(tmp_path / "artifacts")
    ledger = RunRepository(tmp_path / "ledger.sqlite", artifacts)
    ledger.create_run(context().run_id, "P", "D_evo", max_model_requests=1)
    ref = artifacts.put_immutable({"synthetic": True}, artifact_id="ALLOWED", revision_id="1")
    ledger.register_artifact(context().run_id, ref)
    allowed = grant(refs=(ref,), tmp_path=tmp_path)
    assert registry.read(allowed, ref, artifacts, ledger) == b'{"synthetic":true}'
    other_revision = ref.model_copy(update={"revision_id": "2"})
    with pytest.raises(IsolationError, match="EXACT_ARTIFACT_REVISION"):
        registry.read(allowed, other_revision, artifacts, ledger)
    with pytest.raises(IsolationError, match="PATIENT_PURPOSE_NOT_ASSIGNED"):
        registry.authorize_grant(grant(purpose="D_transfer", role="INDEPENDENT_EVALUATOR", tmp_path=tmp_path))
    ledger.close()


def test_independent_dataset_cannot_feed_learning_and_exposure_is_recorded(tmp_path):
    registry = PatientIsolation([assignment("P-LOCK", "D_locked")])
    with pytest.raises(IsolationError, match="PATIENT_PURPOSE_NOT_ASSIGNED"):
        registry.authorize_grant(grant("P-LOCK", "D_evo", "RSI_MODIFIER", tmp_path=tmp_path))
    exposure = ExposureEvent(
        exposure_id="EXP-1", patient_id="P-LOCK", exposure_type="OUTPUT_RELEASE",
        actor_ref=artifact("ACTOR"), object_refs=(), occurred_at="2026-11-29T00:00:00Z",
        independent_eligibility_invalidated=True)
    registry.record_exposure(exposure)
    with pytest.raises(IsolationError, match="INDEPENDENCE_INVALIDATED"):
        registry.authorize_grant(grant("P-LOCK", "D_locked", "INDEPENDENT_EVALUATOR", tmp_path=tmp_path))


def test_planned_matrix_retains_not_run_and_failed_receipts():
    registry = PatientIsolation([assignment()])
    plan = manifest()
    validate_run_manifest(plan, registry)
    validate_run_receipt(receipt("NOT_RUN"), plan, ("P", "CP-1", "Z0", 0), context())
    validate_run_receipt(receipt("PROVIDER_ERROR"), plan, ("P", "CP-1", "Z0", 0), context())
    completed = receipt("COMPLETED")
    validate_run_receipt(completed, plan, ("P", "CP-1", "Z0", 0), context())
    with pytest.raises(IsolationError, match="NOT_IN_PLANNED"):
        validate_run_receipt(completed, plan, ("P", "CP-OTHER", "Z0", 0), context())
