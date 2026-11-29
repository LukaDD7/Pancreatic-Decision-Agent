from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest
from pydantic import ValidationError

from pancreatic_agent.contracts.pdac_v21.common import (
    CompletedStageResult,
    ModelMessage,
)
from pancreatic_agent.contracts.pdac_v21.environment import (
    EvidenceObject,
    VerificationStatus,
)
from pancreatic_agent.contracts.pdac_v21.registry import CONTRACT_MODELS
from pancreatic_agent.contracts.pdac_v21.schema_generator import generate
from pancreatic_agent.sequential.contracts import (
    ContractValidationError,
    load_object,
    parse_json_bytes,
    schema_document,
    validate_stage_result,
    verify_sealed,
)
from tests.sequential.helpers import artifact, make_object


def test_generated_schemas_are_current_and_draft_202012():
    generate(check=True)
    for name in CONTRACT_MODELS:
        assert schema_document(name)["$schema"] == "https://json-schema.org/draft/2020-12/schema"


def test_tech002_rejects_duplicate_keys_nonfinite_numbers_and_bad_utf8():
    with pytest.raises(ContractValidationError, match="DUPLICATE_JSON_KEY"):
        parse_json_bytes(b'{"object_id":"A","object_id":"B"}')
    for value in (b'{"x":NaN}', b'{"x":Infinity}', b'{"x":-Infinity}'):
        with pytest.raises(ContractValidationError, match="NONFINITE_JSON_NUMBER"):
            parse_json_bytes(value)
    with pytest.raises(ContractValidationError, match="INVALID_UTF8"):
        parse_json_bytes(b"\xff")
    with pytest.raises(ContractValidationError, match="JSON_SIZE_LIMIT_EXCEEDED"):
        parse_json_bytes(b"[]", max_bytes=1)


def test_tech002_strict_types_extra_fields_and_external_schema_share_one_entry():
    value = make_object(EvidenceObject, patient_id="P", evidence_id="E", clinical_object_id="O",
                        encounter_id=None, test_id=None, identity_status=VerificationStatus.PROPOSED).model_dump(mode="json")
    value["object_id"] = 7
    with pytest.raises(ContractValidationError):
        load_object(EvidenceObject, json.dumps(value).encode())
    value["object_id"] = "OBJ-SYNTH"
    value["unexpected"] = True
    with pytest.raises(ContractValidationError, match="JSON_SCHEMA_VALIDATION_FAILED"):
        load_object(EvidenceObject, json.dumps(value).encode())
    del value["unexpected"]
    assert load_object(EvidenceObject, json.dumps(value).encode()).evidence_id == "E"


def test_sealed_object_hash_detects_mutation():
    value = make_object(EvidenceObject, patient_id="P", evidence_id="E", clinical_object_id="O",
                        encounter_id=None, test_id=None, identity_status=VerificationStatus.PROPOSED)
    verify_sealed(value)
    tampered = value.model_copy(update={"evidence_id": "OTHER"})
    with pytest.raises(ContractValidationError, match="OBJECT_CONTENT_HASH_MISMATCH"):
        verify_sealed(tampered)


def test_stage_result_is_current_unit_and_completed_has_required_refs():
    result = validate_stage_result({"run_id": "R", "unit_id": "U2", "attempt_id": "A2",
        "input_sha256": "a" * 64, "partial_refs": (), "status": "COMPLETED",
        "output_ref": artifact("OUT2").model_dump(mode="json"),
        "receipt_ref": artifact("RECEIPT2").model_dump(mode="json")})
    assert isinstance(result, CompletedStageResult)
    with pytest.raises(ContractValidationError):
        validate_stage_result({"run_id": "R", "unit_id": "U2", "attempt_id": "A2",
            "input_sha256": "a" * 64, "partial_refs": (), "status": "FAILED",
            "error_ref": artifact("ERROR").model_dump(mode="json"),
            "output_ref": artifact("STALE").model_dump(mode="json")})


def test_wire_ids_are_not_coerced():
    with pytest.raises(ValidationError):
        ModelMessage(role="user", content=123)


def test_tech001_wheel_package_data_includes_generated_schema_subdirectory():
    root = Path(__file__).resolve().parents[2]
    with (root / "pyproject.toml").open("rb") as handle:
        project = tomllib.load(handle)
    package_data = project["tool"]["setuptools"]["package-data"]
    assert "resources/schemas/*.json" in package_data["pancreatic_agent.contracts.pdac_v21"]
