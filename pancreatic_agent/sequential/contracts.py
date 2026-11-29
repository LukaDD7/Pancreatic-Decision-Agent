from __future__ import annotations

import hashlib
import json
from importlib.resources import files
from typing import Any, TypeVar

from jsonschema import Draft202012Validator, FormatChecker
from pydantic import BaseModel, TypeAdapter, ValidationError

from pancreatic_agent.contracts.pdac_v21 import (
    PROTOCOL_VERSION,
    SCHEMA_SEMANTIC_VERSION,
)
from pancreatic_agent.contracts.pdac_v21.common import StageResult, VersionedObject
from pancreatic_agent.contracts.pdac_v21.registry import CONTRACT_MODELS

T = TypeVar("T", bound=BaseModel)
MAX_JSON_BYTES = 4 * 1024 * 1024


class ContractValidationError(ValueError):
    def __init__(self, code: str, details: str = ""):
        self.code = code
        self.details = details
        super().__init__(code + ((":" + details) if details else ""))


def canonical_json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ContractValidationError("NONCANONICAL_JSON") from exc


def canonical_sha256(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ContractValidationError("DUPLICATE_JSON_KEY", key)
        result[key] = value
    return result


def _invalid_constant(value: str):
    raise ContractValidationError("NONFINITE_JSON_NUMBER", value)


def parse_json_bytes(payload: bytes, *, max_bytes: int = MAX_JSON_BYTES) -> Any:
    if len(payload) > max_bytes:
        raise ContractValidationError("JSON_SIZE_LIMIT_EXCEEDED")
    try:
        text = payload.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ContractValidationError("INVALID_UTF8") from exc
    try:
        return json.loads(text, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    except ContractValidationError:
        raise
    except (ValueError, RecursionError) as exc:
        raise ContractValidationError("INVALID_JSON") from exc


def schema_document(name: str) -> dict[str, Any]:
    if name not in CONTRACT_MODELS:
        raise ContractValidationError("UNKNOWN_CONTRACT", name)
    resource = files("pancreatic_agent.contracts.pdac_v21").joinpath("resources", "schemas", name + ".schema.json")
    schema = parse_json_bytes(resource.read_bytes())
    Draft202012Validator.check_schema(schema)
    if schema.get("$schema") != "https://json-schema.org/draft/2020-12/schema":
        raise ContractValidationError("SCHEMA_DIALECT_MISMATCH")
    return schema


def validate_schema(name: str, value: Any) -> None:
    schema = schema_document(name)
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    errors = sorted(validator.iter_errors(value), key=lambda error: list(error.absolute_path))
    if errors:
        error = errors[0]
        path = "/" + "/".join(str(part) for part in error.absolute_path)
        raise ContractValidationError("JSON_SCHEMA_VALIDATION_FAILED", path + ":" + error.message)


def validate_object(model: type[T], value: Any, *, external: bool = False) -> T:
    if external:
        validate_schema(model.__name__, value)
    try:
        if external:
            return model.model_validate_json(canonical_json(value), strict=True)
        return model.model_validate(value, strict=True)
    except ValidationError as exc:
        raise ContractValidationError("PYDANTIC_VALIDATION_FAILED", str(exc.errors(include_url=False, include_input=False))) from exc


def load_object(model: type[T], payload: bytes, *, max_bytes: int = MAX_JSON_BYTES) -> T:
    value = parse_json_bytes(payload, max_bytes=max_bytes)
    return validate_object(model, value, external=True)


def validate_stage_result(value: Any) -> BaseModel:
    try:
        adapter = TypeAdapter(StageResult)
        if isinstance(value, BaseModel):
            return adapter.validate_python(value, strict=True)
        return adapter.validate_json(canonical_json(value), strict=True)
    except ValidationError as exc:
        raise ContractValidationError("STAGE_RESULT_VALIDATION_FAILED", str(exc.errors(include_url=False, include_input=False))) from exc


def model_content_hash(model: VersionedObject) -> str:
    value = model.model_dump(mode="json", exclude_none=False)
    value["content_sha256"] = None
    return canonical_sha256(value)


def seal(model: T) -> T:
    if not isinstance(model, VersionedObject):
        raise ContractValidationError("SEAL_REQUIRES_VERSIONED_OBJECT")
    digest = model_content_hash(model)
    return model.model_copy(update={"content_sha256": digest})


def verify_sealed(model: VersionedObject) -> None:
    if model.content_sha256 is None or model.content_sha256 != model_content_hash(model):
        raise ContractValidationError("OBJECT_CONTENT_HASH_MISMATCH", model.object_id)


def validate_protocol_binding(value: Any) -> None:
    if not isinstance(value, dict):
        raise ContractValidationError("OBJECT_REQUIRED")
    if value.get("schema_version") != SCHEMA_SEMANTIC_VERSION:
        raise ContractValidationError("SCHEMA_VERSION_MISMATCH")
    if value.get("protocol_version") != PROTOCOL_VERSION:
        raise ContractValidationError("PROTOCOL_VERSION_MISMATCH")


def validate_cross_object(*, patient_id: str, object_patient_id: str,
                          expected_ref_sha256: str, actual_ref_sha256: str,
                          permitted_patient_ids: set[str]) -> None:
    if patient_id != object_patient_id or patient_id not in permitted_patient_ids:
        raise ContractValidationError("PATIENT_OR_PURPOSE_BINDING_MISMATCH")
    if expected_ref_sha256 != actual_ref_sha256:
        raise ContractValidationError("ARTIFACT_REVISION_BINDING_MISMATCH")


def migrate_serialized(value: dict[str, Any], *, expected_source_version: str,
                       target_model: type[T], migrator) -> tuple[T, dict[str, Any]]:
    if value.get("schema_version") != expected_source_version:
        raise ContractValidationError("MIGRATION_SOURCE_VERSION_MISMATCH")
    original = json.loads(canonical_json(value))
    migrated = migrator(original)
    validate_protocol_binding(migrated)
    result = validate_object(target_model, migrated, external=True)
    record = {
        "source_schema_version": expected_source_version,
        "target_schema_version": SCHEMA_SEMANTIC_VERSION,
        "source_sha256": canonical_sha256(value),
        "target_sha256": canonical_sha256(migrated),
        "status": "MIGRATED",
        "original_preserved": True,
    }
    return result, record
