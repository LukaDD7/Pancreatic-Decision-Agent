#!/usr/bin/env python3
import argparse
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

from jsonschema import Draft202012Validator

PACKAGE_DIR = Path(__file__).resolve().parent
STANDARD_QUESTION_IDS = tuple(f"DQ{number:02d}" for number in range(1, 15))


class ContractValidationError(ValueError):
    pass


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line]


def asset_bytes(name):
    path = PACKAGE_DIR / name
    if path.exists():
        return path.read_bytes()
    archive = PACKAGE_DIR / "PDAC_CP_Normalization_v0.1.1.zip"
    with ZipFile(archive) as zipped:
        return zipped.read(f"PDAC_CP_Normalization_v0.1.1/{name}")


def load_asset_jsonl(name):
    return [json.loads(line) for line in asset_bytes(name).decode("utf-8").splitlines() if line]


def registry_jsonl_bytes(registry):
    return "".join(
        json.dumps(question, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        for question in registry["questions"]
    ).encode("utf-8")


def derive_domain_id(question_id, registry):
    if question_id not in STANDARD_QUESTION_IDS:
        return None
    return next(question["domain_id"] for question in registry["questions"] if question["question_id"] == question_id)


def validate_instance(instance, *, supplied_evidence_handles, supplied_candidate_handles=None):
    schema = load_json(PACKAGE_DIR / "cp_normalization_output.schema.json")
    validator = Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(instance), key=lambda error: list(error.absolute_path))
    messages = [f"{'.'.join(map(str, error.absolute_path)) or '<root>'}: {error.message}" for error in errors]
    if messages:
        raise ContractValidationError("; ".join(messages))
    supplied = set(supplied_evidence_handles)
    unknown_refs = sorted(set(instance.get("evidence_refs", [])) - supplied)
    if unknown_refs:
        messages.append(f"evidence_refs: unsupplied opaque handles: {unknown_refs}")
    if supplied_candidate_handles is not None and instance.get("candidate_handle") not in set(supplied_candidate_handles):
        messages.append("candidate_handle: handle was not supplied by runtime")
    primary = instance.get("primary_question_id")
    secondary = instance.get("secondary_question_ids", [])
    if primary in secondary:
        messages.append("secondary_question_ids: must not duplicate primary_question_id")
    proposal = instance.get("split_proposal")
    if proposal:
        components = proposal["components"]
        component_questions = [component["primary_question_id"] for component in components]
        if len(component_questions) != len(set(component_questions)):
            messages.append("split_proposal.components: question IDs must be distinct")
        if set(component_questions) != set([primary, *secondary]):
            messages.append("split_proposal.components: question IDs must equal primary plus secondary IDs")
        parent_refs = set(instance.get("evidence_refs", []))
        component_refs = set()
        for index, component in enumerate(components):
            refs = component["evidence_refs"]
            unknown = sorted(set(refs) - supplied)
            if unknown:
                messages.append(f"split_proposal.components.{index}.evidence_refs: unsupplied handles: {unknown}")
            component_refs.update(refs)
        if component_refs != parent_refs:
            messages.append("split_proposal.components: evidence union must equal parent evidence_refs")
    if messages:
        raise ContractValidationError("; ".join(messages))


def resolve_scope_role(instance, profile, *, related_question_ids=()):
    question_id = instance["primary_question_id"]
    related = set(related_question_ids)
    for rule in profile["conditional_rules"]:
        condition = rule["when"]
        if question_id not in condition.get("primary_question_ids", STANDARD_QUESTION_IDS):
            continue
        if instance["candidate_role"] not in condition.get(
            "candidate_roles",
            [
                "POTENTIAL_DECISION_OPPORTUNITY",
                "SUPPORTING_EVIDENCE_OR_EVENT",
                "TREATMENT_CONTEXT",
                "OUTCOME_OR_BOUNDARY",
                "REPEATED_DOCUMENTATION",
                "UNCERTAIN",
            ],
        ):
            continue
        if instance["pathway_relevance"] not in condition.get(
            "pathway_relevance",
            [
                "DIRECT_CURATIVE_RESECTION_PATHWAY",
                "ENABLES_OR_CONSTRAINS_RESECTION_PATHWAY",
                "NAT_OR_TREATMENT_CONTEXT",
                "OUTCOME_OR_EPISODE_BOUNDARY",
                "UNRELATED_TO_CURATIVE_PATHWAY",
                "UNCERTAIN",
            ],
        ):
            continue
        required_related = set(condition.get("related_question_ids", []))
        if condition.get("related_question_match") == "ANY":
            if required_related and related.isdisjoint(required_related):
                continue
        elif not required_related.issubset(related):
            continue
        return rule["resolved_role"]
    role = profile["question_defaults"].get(question_id, "REVIEW_REQUIRED")
    if role == "PRIMARY_DECISION_CANDIDATE":
        guard = profile["primary_candidate_guard"]
        if (
            instance["candidate_role"] not in guard["allowed_candidate_roles"]
            or instance["pathway_relevance"] not in guard["allowed_pathway_relevance"]
        ):
            return guard["otherwise"]
    return role


def materialize_split_children(instance, *, supplied_evidence_handles):
    validate_instance(instance, supplied_evidence_handles=supplied_evidence_handles)
    if instance["unitization_recommendation"] != "SPLIT_INTO_MULTIPLE_CANDIDATES":
        return []
    children = []
    for position, component in enumerate(instance["split_proposal"]["components"], start=1):
        identity_payload = {
            "parent_candidate_handle": instance["candidate_handle"],
            "position": position,
            "primary_question_id": component["primary_question_id"],
            "evidence_refs": sorted(component["evidence_refs"]),
        }
        canonical = json.dumps(identity_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        child_handle = "cpc_" + hashlib.sha256(canonical).hexdigest()[:24]
        children.append({**identity_payload, "child_handle": child_handle})
    return children


def validate_registry_assets():
    registry = load_json(PACKAGE_DIR / "decision_question_registry.json")
    phases = load_json(PACKAGE_DIR / "clinical_phase_registry.json")
    sources = load_json(PACKAGE_DIR / "source_registry.json")
    profile = load_json(PACKAGE_DIR / "research_scope_profile_pdac_curative_resection_v0.1.1.json")
    schema = load_json(PACKAGE_DIR / "cp_normalization_output.schema.json")
    questions = registry["questions"]
    question_ids = tuple(question["question_id"] for question in questions)
    if question_ids != STANDARD_QUESTION_IDS:
        raise ContractValidationError(f"Registry question IDs differ from DQ01-DQ14: {question_ids}")
    domain_ids = {domain["domain_id"] for domain in registry["domains"]}
    if domain_ids != {f"D{number}" for number in range(1, 7)}:
        raise ContractValidationError("Registry must retain D1-D6")
    for domain in registry["domains"]:
        for question_id in domain["question_ids"]:
            if derive_domain_id(question_id, registry) != domain["domain_id"]:
                raise ContractValidationError(f"Domain cross-reference mismatch: {question_id}")
    source_ids = {source["source_id"] for source in sources["sources"]}
    for question in questions:
        unresolved = set(question["source_basis"]) - source_ids
        if unresolved:
            raise ContractValidationError(f"Unresolved source IDs for {question['question_id']}: {sorted(unresolved)}")
    phase_ids = [phase["phase_id"] for phase in phases["phases"]]
    if phase_ids != [f"PH{number:02d}" for number in range(1, 11)] + ["PH99"]:
        raise ContractValidationError("Clinical phase registry must retain PH01-PH10 and PH99")
    if schema["$defs"]["standardQuestionId"]["enum"] != list(STANDARD_QUESTION_IDS):
        raise ContractValidationError("Schema standard question IDs differ from registry")
    if schema["$defs"]["phaseId"]["enum"] != phase_ids:
        raise ContractValidationError("Schema phase IDs differ from registry")
    if asset_bytes("decision_question_registry.jsonl") != registry_jsonl_bytes(registry):
        raise ContractValidationError("JSONL is not the deterministic projection of canonical registry JSON")
    if profile["question_defaults"] != {question["question_id"]: question["default_current_study_role"] for question in questions}:
        raise ContractValidationError("Scope defaults differ from canonical registry defaults")
    allowed_roles = set(profile["roles"])
    if len(allowed_roles) != 6:
        raise ContractValidationError("Scope profile must contain exactly six canonical roles")
    used_roles = set(profile["question_defaults"].values())
    used_roles.update(rule["resolved_role"] for rule in profile["conditional_rules"])
    used_roles.add(profile["primary_candidate_guard"]["otherwise"])
    if not used_roles <= allowed_roles:
        raise ContractValidationError(f"Non-enumerated scope roles: {sorted(used_roles - allowed_roles)}")
    Draft202012Validator.check_schema(schema)
    return {
        "domains": len(registry["domains"]),
        "standard_questions": len(questions),
        "phases": len(phase_ids),
        "sources": len(source_ids),
        "scope_roles": len(allowed_roles),
    }


def validate_examples():
    examples = load_asset_jsonl("examples.jsonl")
    registry = load_json(PACKAGE_DIR / "decision_question_registry.json")
    profile = load_json(PACKAGE_DIR / "research_scope_profile_pdac_curative_resection_v0.1.1.json")
    for example in examples:
        output = example["output"]
        supplied = example["supplied_evidence_handles"]
        validate_instance(
            output,
            supplied_evidence_handles=supplied,
            supplied_candidate_handles=[example["candidate_handle"]],
        )
        for key, value in example["expected"].items():
            if key == "resolved_scope_role":
                actual = resolve_scope_role(
                    output,
                    profile,
                    related_question_ids=example.get("related_question_ids", []),
                )
            elif key == "domain_id":
                actual = derive_domain_id(output["primary_question_id"], registry)
            else:
                actual = output.get(key)
            if actual != value:
                raise ContractValidationError(f"{example['id']}: {key} expected {value!r}, got {actual!r}")
        materialize_split_children(output, supplied_evidence_handles=supplied)
    return {"examples": len(examples)}


def validate_package():
    result = {"status": "PASS", **validate_registry_assets(), **validate_examples()}
    manifest = load_json(PACKAGE_DIR / "manifest.json")
    validation_cases = load_asset_jsonl("validation_cases.jsonl")
    for key in ("domains", "standard_questions", "phases", "examples"):
        if manifest[key] != result[key]:
            raise ContractValidationError(f"Manifest count mismatch for {key}")
    if manifest["validation_cases"] != len(validation_cases):
        raise ContractValidationError("Manifest count mismatch for validation_cases")
    result["validation_cases"] = len(validation_cases)
    return result


def main():
    parser = argparse.ArgumentParser(description="Validate PDAC CP Normalization v0.1.1 contract assets")
    parser.add_argument("--receipt", type=Path)
    args = parser.parse_args()
    result = validate_package()
    rendered = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.receipt:
        args.receipt.write_text(rendered, encoding="utf-8")
    print(rendered, end="")


if __name__ == "__main__":
    main()
