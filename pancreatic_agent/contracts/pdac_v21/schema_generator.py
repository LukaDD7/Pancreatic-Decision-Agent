from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pydantic

from . import GENERATOR_VERSION, PROTOCOL_VERSION, SCHEMA_SEMANTIC_VERSION
from .registry import CONTRACT_MODELS

ROOT = Path(__file__).resolve().parents[3]
PUBLIC_DIR = ROOT / "contracts" / "pdac" / "v2.1"
RESOURCE_DIR = Path(__file__).with_name("resources")
SCHEMA_BASE = "https://pancreatic-decision.invalid/contracts/pdac/v2.1/"


def canonical_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def generated_schemas() -> dict[str, dict[str, Any]]:
    result = {}
    for name, model in CONTRACT_MODELS.items():
        schema = model.model_json_schema(mode="serialization")
        schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
        schema["$id"] = SCHEMA_BASE + name + ".schema.json"
        schema["title"] = name
        schema["x-protocol-version"] = PROTOCOL_VERSION
        schema["x-schema-semantic-version"] = SCHEMA_SEMANTIC_VERSION
        schema["x-generator-version"] = GENERATOR_VERSION
        schema["x-pydantic-version"] = pydantic.version.VERSION
        result[name] = schema
    return result


def field_inventory(schemas: dict[str, dict[str, Any]]) -> dict[str, Any]:
    objects = []
    for name, schema in schemas.items():
        required = set(schema.get("required", ()))
        fields = [{"name": field, "required": field in required,
                   "description": definition.get("description"),
                   "schema": definition}
                  for field, definition in schema.get("properties", {}).items()]
        objects.append({"object": name, "schema_id": schema["$id"], "fields": fields})
    return {"format": "pdac-v21-field-inventory-1.0", "objects": objects}


def generate(*, check: bool = False) -> dict[str, str]:
    schemas = generated_schemas()
    files = {f"schemas/{name}.schema.json": canonical_bytes(schema) for name, schema in schemas.items()}
    files["field_inventory.json"] = canonical_bytes(field_inventory(schemas))
    dependencies = {name: sorted(_external_refs(schema)) for name, schema in schemas.items()}
    files["object_dependencies.json"] = canonical_bytes({"format": "pdac-v21-object-dependencies-1.0", "objects": dependencies})
    metric_specs_path = PUBLIC_DIR / "metric_specs.json"
    if metric_specs_path.is_file():
        files["metric_specs.json"] = canonical_bytes(json.loads(metric_specs_path.read_text(encoding="utf-8")))
    semantics_path = ROOT / "pancreatic_agent" / "sequential" / "contracts.py"
    dictionaries_path = PUBLIC_DIR / "dictionaries" / "clinical_draft.json"
    registry = {
        "format": "pdac-v21-schema-pack-1.0",
        "protocol_version": PROTOCOL_VERSION,
        "schema_semantic_version": SCHEMA_SEMANTIC_VERSION,
        "generator_version": GENERATOR_VERSION,
        "pydantic_version": pydantic.version.VERSION,
        "json_schema_dialect": "https://json-schema.org/draft/2020-12/schema",
        "semantic_rules_sha256": sha256_bytes(semantics_path.read_bytes()) if semantics_path.exists() else None,
        "dictionary_sha256": sha256_bytes(dictionaries_path.read_bytes()) if dictionaries_path.exists() else None,
        "files": {},
    }
    for path, content in files.items():
        registry["files"][path] = sha256_bytes(content)
    registry_bytes = canonical_bytes(registry)
    registry["schema_pack_sha256"] = sha256_bytes(registry_bytes)
    files["schema_pack.json"] = canonical_bytes(registry)
    for target_dir in (PUBLIC_DIR, RESOURCE_DIR):
        for relative, content in files.items():
            path = target_dir / relative
            if check:
                if not path.is_file() or path.read_bytes() != content:
                    raise RuntimeError(f"STALE_GENERATED_CONTRACT:{path}")
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
    return {path: sha256_bytes(content) for path, content in files.items()}


def _external_refs(value: Any) -> set[str]:
    refs: set[str] = set()
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "$ref" and isinstance(child, str) and not child.startswith("#"):
                refs.add(child)
            else:
                refs.update(_external_refs(child))
    elif isinstance(value, list):
        for child in value:
            refs.update(_external_refs(child))
    return refs


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    print(json.dumps(generate(check=args.check), ensure_ascii=False, sort_keys=True))
