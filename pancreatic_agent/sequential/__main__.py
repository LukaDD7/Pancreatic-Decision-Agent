from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import sys
from pathlib import Path
from typing import Any

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef, TaskContract
from pancreatic_agent.contracts.pdac_v21.environment import (
    CheckpointTransition,
    ReleasePackage,
    ReplayInput,
)
from pancreatic_agent.contracts.pdac_v21.experiments import ExperimentDefinition
from pancreatic_agent.contracts.pdac_v21.memory_decision import (
    ConditionCommitment,
    DecisionPlan,
    PatientMemorySnapshot,
)
from pancreatic_agent.contracts.pdac_v21.schema_generator import generate

from .contracts import (
    ContractValidationError,
    load_object,
    parse_json_bytes,
    validate_object,
    verify_sealed,
)
from .execution import (
    SequentialDomainExecutor,
    TrajectoryExecutionInput,
    runtime_connection,
)
from .experiments import (
    S0Orchestration,
    validate_b1_b2,
    validate_feedback_definitions,
    validate_s0_orchestration,
    validate_z_definitions,
)
from .graphs import probe_receipt, run_durable_probe
from .model_gateway import (
    OpenAISDKAdapter,
    ProviderAdapter,
    ProviderObservation,
    StaticProviderAdapter,
)
from .persistence import ArtifactRepository, RunRepository
from .replay import object_ref, prepare_replay


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load(model, path: Path):
    value = load_object(model, path.read_bytes())
    verify_sealed(value)
    return value


def _load_many(model, path: Path):
    values = parse_json_bytes(path.read_bytes())
    if not isinstance(values, list):
        raise ContractValidationError("JSON_ARRAY_REQUIRED", str(path))
    result = tuple(validate_object(model, item, external=True) for item in values)
    for item in result:
        verify_sealed(item)
    return result


def _precheck(args) -> dict[str, Any]:
    root = Path(__file__).resolve().parents[2]
    lock = root / "uv.lock"
    if not lock.is_file():
        raise ContractValidationError("DEPENDENCY_LOCK_MISSING", str(lock))
    schemas = generate(check=True)
    packages = {}
    for name in ("pydantic", "jsonschema", "openai", "langgraph", "langgraph-checkpoint-sqlite"):
        try:
            packages[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError as exc:
            raise ContractValidationError("DECLARED_RUNTIME_PACKAGE_MISSING", name) from exc
    return {
        "status": "PASS",
        "scope": "OFFLINE_SCHEMA_AND_ENVIRONMENT_PRECHECK",
        "model_called": False,
        "python": platform.python_version(),
        "dependency_lock_sha256": _file_sha256(lock),
        "pyproject_sha256": _file_sha256(root / "pyproject.toml"),
        "schema_pack_sha256": schemas["schema_pack.json"],
        "schema_file_count": len(schemas),
        "packages": packages,
    }


def _durable_probe(args) -> dict[str, Any]:
    result = run_durable_probe(args.database, args.run_id, args.input_value,
                               resume_record_id=args.resume_record_id)
    receipt = probe_receipt(args.database, args.run_id)
    return {
        "status": "SYNTHETIC_DURABLE_PROBE",
        "data_origin": "SYNTHETIC",
        "model_called": False,
        "result": result,
        "receipt": receipt,
    }


def _replay(args) -> dict[str, Any]:
    replay = _load(ReplayInput, args.replay_input)
    release = _load(ReleasePackage, args.release)
    packet_sha256 = _file_sha256(args.packet) if args.packet else args.packet_sha256
    previous_memory = _load(PatientMemorySnapshot, args.previous_memory) if args.previous_memory else None
    previous_decision = _load(DecisionPlan, args.previous_decision) if args.previous_decision else None
    commitments = _load_many(ConditionCommitment, args.commitments) if args.commitments else ()
    transition = _load(CheckpointTransition, args.transition) if args.transition else None
    bundle = prepare_replay(
        replay, release, packet_sha256=packet_sha256, previous_memory=previous_memory,
        previous_decision=previous_decision, commitments=commitments, transition=transition,
        previous_release=_load(ReleasePackage, args.previous_release) if args.previous_release else None,
        transition_tasks=tuple(_load(TaskContract, path) for path in args.transition_tasks) if args.transition_tasks else None)
    return {
        "status": "REPLAY_INPUT_VALID",
        "model_called": False,
        "new_inference": False,
        "data_origin": replay.data_origin.value,
        "patient_id": replay.patient_id,
        "run_id": replay.run_id,
        "release_ref": object_ref(bundle.release).model_dump(mode="json"),
        "exact_input_sha256": replay.exact_input_sha256,
        "packet_sha256": packet_sha256,
        "previous_memory_ref": object_ref(previous_memory).model_dump(mode="json") if previous_memory else None,
        "previous_decision_ref": object_ref(previous_decision).model_dump(mode="json") if previous_decision else None,
        "commitment_count": len(commitments),
        "transition_ref": object_ref(transition).model_dump(mode="json") if transition else None,
    }


def _s0_orchestration(path: Path) -> S0Orchestration:
    value = parse_json_bytes(path.read_bytes())
    if not isinstance(value, dict):
        raise ContractValidationError("S0_CONFIG_OBJECT_REQUIRED")
    expected = {"call_order", "z0_measurement_mode", "budget_scope", "configuration_freeze_ref"}
    if set(value) != expected:
        raise ContractValidationError("S0_CONFIG_FIELDS_MISMATCH")
    if not isinstance(value["call_order"], list) or not isinstance(value["budget_scope"], list):
        raise ContractValidationError("S0_CONFIG_ARRAY_REQUIRED")
    freeze_ref = validate_object(ArtifactRef, value["configuration_freeze_ref"])
    return S0Orchestration(
        call_order=tuple(value["call_order"]),
        z0_measurement_mode=value["z0_measurement_mode"],
        budget_scope=tuple(value["budget_scope"]),
        configuration_freeze_ref=freeze_ref,
    )


def _validate_experiment(args) -> dict[str, Any]:
    definitions = _load_many(ExperimentDefinition, args.definitions)
    if args.suite == "B":
        ordered = tuple(sorted(definitions, key=lambda item: item.condition))
        if len(ordered) != 2:
            raise ContractValidationError("B_SUITE_REQUIRES_TWO_DEFINITIONS")
        validate_b1_b2(*ordered)
        definitions = ordered
    elif args.suite == "Z":
        validate_z_definitions(definitions, z0_measurement_mode=args.z0_measurement_mode)
    elif args.suite == "F":
        validate_feedback_definitions(definitions)
    else:
        if len(definitions) != 1 or args.s0_config is None:
            raise ContractValidationError("S0_REQUIRES_ONE_DEFINITION_AND_EXPLICIT_ORCHESTRATION")
        validate_s0_orchestration(definitions[0], _s0_orchestration(args.s0_config))
    return {
        "status": "EXPERIMENT_CONFIGURATION_VALID",
        "model_called": False,
        "suite": args.suite,
        "definitions": [
            {"condition": item.condition, "experiment_id": item.experiment_id,
             "content_sha256": item.content_sha256}
            for item in sorted(definitions, key=lambda item: item.condition)
        ],
    }


def _execute_trajectory(args) -> dict[str, Any]:
    os.umask(0o077)
    value = TrajectoryExecutionInput.model_validate_json(args.input.read_bytes(), strict=True)
    adapter: ProviderAdapter
    if args.static_responses is not None:
        responses = parse_json_bytes(args.static_responses.read_bytes())
        if not isinstance(responses, list) or not all(isinstance(item, dict) for item in responses):
            raise ContractValidationError("STATIC_RESPONSES_REQUIRE_JSON_OBJECT_ARRAY")
        from .contracts import canonical_json
        adapter = StaticProviderAdapter([
            ProviderObservation(status="SUCCESS", raw_content=canonical_json(item), parsed_json=item)
            for item in responses
        ])
    else:
        if not args.live:
            raise ContractValidationError("MODEL_EXECUTION_REQUIRES_EXPLICIT_LIVE_OR_STATIC_RESPONSES")
        api_key = os.environ.get("BOYU_API_KEY")
        if not api_key:
            raise ContractValidationError("BOYU_API_KEY_REQUIRED_FOR_LIVE_EXECUTION")
        adapter = OpenAISDKAdapter(api_key=api_key, base_url=os.environ.get("BOYU_API_BASE"))
    artifacts = ArtifactRepository(args.artifacts)
    repository = RunRepository(args.database, artifacts)
    runtime = runtime_connection(args.runtime_database)
    try:
        executor = SequentialDomainExecutor(repository, runtime, adapter)
        receipt = executor.execute_trajectory(value)
        return receipt.model_dump(mode="json")
    finally:
        runtime.close()
        repository.close()


def _emit(receipt: dict[str, Any], output: Path | None) -> None:
    encoded = json.dumps(receipt, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("x", encoding="utf-8") as handle:
            handle.write(encoded)
    sys.stdout.write(encoded)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="PDAC v2.1 validation, replay and explicitly authorized domain execution tools.")
    commands = parser.add_subparsers(dest="command", required=True)

    def output_argument(subparser):
        subparser.add_argument("--output", type=Path, help="New JSON receipt path; existing files are never overwritten.")

    precheck = commands.add_parser("precheck", help="Validate generated schemas and the locked offline environment.")
    precheck.set_defaults(handler=_precheck)
    output_argument(precheck)

    probe = commands.add_parser("durable-probe", help="Run the explicitly synthetic SQLite/LangGraph recovery probe.")
    probe.add_argument("--database", type=Path, required=True)
    probe.add_argument("--run-id", required=True)
    probe.add_argument("--input-value", required=True)
    probe.add_argument("--resume-record-id")
    probe.set_defaults(handler=_durable_probe)
    output_argument(probe)

    replay = commands.add_parser("replay", help="Validate exact replay bindings without calling a model.")
    replay.add_argument("--replay-input", type=Path, required=True)
    replay.add_argument("--release", type=Path, required=True)
    packet = replay.add_mutually_exclusive_group(required=True)
    packet.add_argument("--packet", type=Path)
    packet.add_argument("--packet-sha256")
    replay.add_argument("--previous-memory", type=Path)
    replay.add_argument("--previous-release", type=Path, help="Reviewed parent release for formal sequential replay.")
    replay.add_argument("--transition-tasks", nargs=2, type=Path, metavar=("BEFORE", "AFTER"),
                        help="Sealed endpoint tasks for formal longitudinal replay.")
    replay.add_argument("--previous-decision", type=Path)
    replay.add_argument("--commitments", type=Path, help="JSON array of sealed ConditionCommitment objects.")
    replay.add_argument("--transition", type=Path)
    replay.set_defaults(handler=_replay)
    output_argument(replay)

    experiment = commands.add_parser("validate-experiment", help="Validate frozen B/Z/F/S0 configuration gates offline.")
    experiment.add_argument("--definitions", type=Path, required=True, help="JSON array of sealed ExperimentDefinition objects.")
    experiment.add_argument("--suite", choices=("B", "Z", "F", "S0"), required=True)
    experiment.add_argument("--z0-measurement-mode", choices=("FROZEN_MEASUREMENT_OUTPUT", "ISOLATED_MEASUREMENT_STEP"))
    experiment.add_argument("--s0-config", type=Path)
    experiment.set_defaults(handler=_validate_experiment)
    output_argument(experiment)

    execute = commands.add_parser("execute-trajectory", help="Execute the production Memory/Decision/review/replay domain chain.")
    execute.add_argument("--input", type=Path, required=True, help="TrajectoryExecutionInput JSON.")
    execute.add_argument("--database", type=Path, required=True)
    execute.add_argument("--runtime-database", type=Path, required=True)
    execute.add_argument("--artifacts", type=Path, required=True)
    execute.add_argument("--static-responses", type=Path, help="Ordered synthetic candidate JSON objects; no network calls.")
    execute.add_argument("--live", action="store_true", help="Explicitly permit BOYU OpenAI-compatible model requests.")
    execute.set_defaults(handler=_execute_trajectory)
    output_argument(execute)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        receipt = args.handler(args)
        _emit(receipt, args.output)
        return 0
    except Exception as exc:  # noqa: BLE001
        code = exc.code if isinstance(exc, ContractValidationError) else type(exc).__name__
        sys.stderr.write(json.dumps({"status": "FAILED", "error_code": code, "message": str(exc)},
                                    ensure_ascii=False, sort_keys=True) + "\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
