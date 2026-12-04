import copy
import hashlib
import importlib.util
import json
from pathlib import Path
from zipfile import ZipFile

import pytest

PACKAGE_DIR = Path(__file__).resolve().parents[1] / "configs/pdac_cp_normalization/v0.1"
MODULE_PATH = PACKAGE_DIR / "validate_contract_assets.py"
SPEC = importlib.util.spec_from_file_location("pdac_cp_normalization_contract", MODULE_PATH)
contract = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(contract)

EXAMPLES = {example["id"]: example for example in contract.load_asset_jsonl("examples.jsonl")}
PROFILE = contract.load_json(PACKAGE_DIR / "research_scope_profile_pdac_curative_resection_v0.1.1.json")


def output_for(example_id):
    return copy.deepcopy(EXAMPLES[example_id]["output"])


def supplied_for(example_id):
    return EXAMPLES[example_id]["supplied_evidence_handles"]


def validate(output, example_id):
    contract.validate_instance(output, supplied_evidence_handles=supplied_for(example_id))


def test_package_assets_and_all_examples_validate():
    result = contract.validate_package()
    assert result == {
        "status": "PASS",
        "domains": 6,
        "standard_questions": 14,
        "phases": 11,
        "sources": 8,
        "scope_roles": 6,
        "examples": 12,
        "validation_cases": 22,
    }


def test_all_original_and_added_validation_cases_have_coverage():
    cases = contract.load_asset_jsonl("validation_cases.jsonl")
    assert [case["test_id"] for case in cases] == [f"T{number:02d}" for number in range(1, 23)]
    assert all(case["coverage"] for case in cases)


def test_dq07_dq12_split_has_separate_evidence_and_scope_roles():
    example_id = "EX06_TOXICITY_AND_CURATIVE_EXIT"
    output = output_for(example_id)
    validate(output, example_id)
    children = contract.materialize_split_children(output, supplied_evidence_handles=supplied_for(example_id))
    assert [(child["primary_question_id"], child["evidence_refs"]) for child in children] == [
        ("DQ12", ["ev_ex06_exit"]),
        ("DQ07", ["ev_ex06_toxicity"]),
    ]
    toxicity = output_for("EX03_NAT_DOSE_REDUCTION")
    assert contract.resolve_scope_role(toxicity, PROFILE, related_question_ids=["DQ12"]) == "CONTEXT_ONLY"
    assert contract.resolve_scope_role(output, PROFILE, related_question_ids=["DQ07"]) == "PRIMARY_DECISION_CANDIDATE"


def test_dq07_dq10_split_has_separate_evidence_and_scope_roles():
    example_id = "EX11_NAT_CHANGE_AND_SURGERY_DEFERRAL"
    output = output_for(example_id)
    validate(output, example_id)
    children = contract.materialize_split_children(output, supplied_evidence_handles=supplied_for(example_id))
    assert [(child["primary_question_id"], child["evidence_refs"]) for child in children] == [
        ("DQ10", ["ev_ex11_deferral"]),
        ("DQ07", ["ev_ex11_dose"]),
    ]
    treatment = output_for("EX03_NAT_DOSE_REDUCTION")
    assert contract.resolve_scope_role(treatment, PROFILE, related_question_ids=["DQ10"]) == "CONTEXT_ONLY"
    assert contract.resolve_scope_role(output, PROFILE, related_question_ids=["DQ07"]) == "PRIMARY_DECISION_CANDIDATE"


def test_dq08_restaging_is_not_dq09_even_when_related():
    restaging = output_for("EX04_POST_NAT_SCAN_ONLY")
    exploration = output_for("EX05_POST_NAT_SURGERY_DECISION")
    assert restaging["primary_question_id"] == "DQ08"
    assert exploration["primary_question_id"] == "DQ09"
    assert contract.resolve_scope_role(restaging, PROFILE, related_question_ids=["DQ09"]) == "CONTEXT_ONLY"
    assert contract.resolve_scope_role(exploration, PROFILE, related_question_ids=["DQ08"]) == "PRIMARY_DECISION_CANDIDATE"


def test_dq03_copy_forward_does_not_become_primary():
    output = output_for("EX09_COPY_FORWARD")
    assert output["pathway_relevance"] == "DIRECT_CURATIVE_RESECTION_PATHWAY"
    assert contract.resolve_scope_role(output, PROFILE) == "CONTEXT_ONLY"


def test_other_and_unclassifiable_remain_distinct():
    other = output_for("EX12_OTHER_CLEAR_QUESTION")
    unclassifiable = output_for("EX10_RECORD_ENDS")
    validate(other, "EX12_OTHER_CLEAR_QUESTION")
    validate(unclassifiable, "EX10_RECORD_ENDS")
    assert other["primary_question_id"] == "OTHER"
    assert other["other_question_label"]
    assert "uncertainty_code" not in other
    assert unclassifiable["primary_question_id"] == "UNCLASSIFIABLE"
    assert unclassifiable["uncertainty_code"] == "INSUFFICIENT_EVIDENCE"
    assert "other_question_label" not in unclassifiable


@pytest.mark.parametrize("field", ["other_question_label", "other_question_definition"])
def test_other_requires_label_and_definition(field):
    output = output_for("EX12_OTHER_CLEAR_QUESTION")
    output.pop(field)
    with pytest.raises(contract.ContractValidationError):
        validate(output, "EX12_OTHER_CLEAR_QUESTION")
    output[field] = None
    with pytest.raises(contract.ContractValidationError):
        validate(output, "EX12_OTHER_CLEAR_QUESTION")


def test_unclassifiable_requires_uncertainty_code():
    output = output_for("EX10_RECORD_ENDS")
    output.pop("uncertainty_code")
    output["other_question_label"] = "Not a substitute for uncertainty"
    output["other_question_definition"] = "OTHER metadata does not make UNCLASSIFIABLE valid."
    with pytest.raises(contract.ContractValidationError):
        validate(output, "EX10_RECORD_ENDS")


def test_secondary_questions_are_valid_and_distinct():
    output = output_for("EX01_BASELINE_RESECTABILITY")
    output["secondary_question_ids"] = ["DQ03"]
    with pytest.raises(contract.ContractValidationError, match="must not duplicate"):
        validate(output, "EX01_BASELINE_RESECTABILITY")
    output["secondary_question_ids"] = ["DQ15"]
    with pytest.raises(contract.ContractValidationError):
        validate(output, "EX01_BASELINE_RESECTABILITY")
    output["secondary_question_ids"] = ["UNCLASSIFIABLE"]
    with pytest.raises(contract.ContractValidationError):
        validate(output, "EX01_BASELINE_RESECTABILITY")


def test_all_evidence_refs_must_be_supplied():
    output = output_for("EX01_BASELINE_RESECTABILITY")
    output["evidence_refs"] = ["/local/report.txt"]
    with pytest.raises(contract.ContractValidationError):
        contract.validate_instance(output, supplied_evidence_handles=["/local/report.txt"])
    output["evidence_refs"] = ["ev_not_supplied"]
    with pytest.raises(contract.ContractValidationError, match="unsupplied"):
        validate(output, "EX01_BASELINE_RESECTABILITY")
    split = output_for("EX06_TOXICITY_AND_CURATIVE_EXIT")
    split["split_proposal"]["components"][0]["evidence_refs"] = ["ev_not_supplied"]
    with pytest.raises(contract.ContractValidationError, match="unsupplied"):
        validate(split, "EX06_TOXICITY_AND_CURATIVE_EXIT")


def test_scope_resolution_uses_candidate_role_and_pathway_relevance():
    output = output_for("EX01_BASELINE_RESECTABILITY")
    assert contract.resolve_scope_role(output, PROFILE) == "PRIMARY_DECISION_CANDIDATE"
    output["candidate_role"] = "SUPPORTING_EVIDENCE_OR_EVENT"
    assert contract.resolve_scope_role(output, PROFILE) == "REVIEW_REQUIRED"
    output = output_for("EX01_BASELINE_RESECTABILITY")
    output["pathway_relevance"] = "NAT_OR_TREATMENT_CONTEXT"
    assert contract.resolve_scope_role(output, PROFILE) == "REVIEW_REQUIRED"


def test_dq06_requires_versioned_protocol_amendment():
    output = output_for("EX01_BASELINE_RESECTABILITY")
    output["primary_question_id"] = "DQ06"
    output["clinical_phase_id"] = "PH03"
    assert contract.resolve_scope_role(output, PROFILE) == "CONTEXT_ONLY"
    rule = next(rule for rule in PROFILE["conditional_rules"] if rule["rule_id"] == "DQ06_REQUIRES_PROTOCOL_AMENDMENT")
    assert "versioned study-protocol amendment" in rule["change_control"]


def test_dq11_relationship_does_not_upgrade_original_event():
    complication = output_for("EX07_DELAY_FOR_OPTIMIZATION")
    complication["primary_question_id"] = "DQ11"
    complication["candidate_role"] = "SUPPORTING_EVIDENCE_OR_EVENT"
    complication["pathway_relevance"] = "ENABLES_OR_CONSTRAINS_RESECTION_PATHWAY"
    readiness = output_for("EX07_DELAY_FOR_OPTIMIZATION")
    assert contract.resolve_scope_role(complication, PROFILE, related_question_ids=["DQ10"]) == "CONTEXT_ONLY"
    assert contract.resolve_scope_role(readiness, PROFILE, related_question_ids=["DQ11"]) == "PRIMARY_DECISION_CANDIDATE"


def test_context_only_events_are_retained_in_environment_projection():
    ledger = [
        output_for("EX03_NAT_DOSE_REDUCTION"),
        output_for("EX04_POST_NAT_SCAN_ONLY"),
        output_for("EX09_COPY_FORWARD"),
    ]
    original = copy.deepcopy(ledger)
    projected = [
        {**event, "research_scope_role": contract.resolve_scope_role(event, PROFILE)}
        for event in ledger
    ]
    assert ledger == original
    assert len(projected) == len(original)
    assert {event["research_scope_role"] for event in projected} == {"CONTEXT_ONLY"}
    assert [event["candidate_handle"] for event in projected] == [event["candidate_handle"] for event in original]


def test_no_transition_or_comparable_cp_is_required():
    schema = contract.load_json(PACKAGE_DIR / "cp_normalization_output.schema.json")
    assert not any("transition" in field.lower() or "comparab" in field.lower() for field in schema["required"])
    output = output_for("EX01_BASELINE_RESECTABILITY")
    validate(output, "EX01_BASELINE_RESECTABILITY")
    assert contract.resolve_scope_role(output, PROFILE) == "PRIMARY_DECISION_CANDIDATE"


def test_one_acceptable_action_does_not_invalidate_candidate():
    schema = contract.load_json(PACKAGE_DIR / "cp_normalization_output.schema.json")
    assert not any("action" in field.lower() for field in schema["properties"])
    output = output_for("EX05_POST_NAT_SURGERY_DECISION")
    validate(output, "EX05_POST_NAT_SURGERY_DECISION")
    assert contract.resolve_scope_role(output, PROFILE) == "PRIMARY_DECISION_CANDIDATE"


def test_missing_subsequent_documentation_does_not_infer_termination():
    output = output_for("EX10_RECORD_ENDS")
    assert output["primary_question_id"] == "UNCLASSIFIABLE"
    assert output["primary_question_id"] != "DQ12"
    assert output["clinical_phase_id"] == "PH99"
    assert output["uncertainty_code"] == "INSUFFICIENT_EVIDENCE"


def test_split_shape_and_component_unions_are_executable():
    example_id = "EX06_TOXICITY_AND_CURATIVE_EXIT"
    output = output_for(example_id)
    proposal = output.pop("split_proposal")
    with pytest.raises(contract.ContractValidationError):
        validate(output, example_id)
    output["unitization_recommendation"] = "ONE_CANDIDATE"
    output["split_proposal"] = proposal
    with pytest.raises(contract.ContractValidationError):
        validate(output, example_id)
    output = output_for(example_id)
    output["split_proposal"]["components"][0]["primary_question_id"] = "DQ09"
    with pytest.raises(contract.ContractValidationError, match="primary plus secondary"):
        validate(output, example_id)
    output = output_for(example_id)
    output["evidence_refs"].remove("ev_ex06_toxicity")
    with pytest.raises(contract.ContractValidationError, match="evidence union"):
        validate(output, example_id)


def test_runtime_allocates_stable_child_identities():
    example_id = "EX06_TOXICITY_AND_CURATIVE_EXIT"
    output = output_for(example_id)
    first = contract.materialize_split_children(output, supplied_evidence_handles=supplied_for(example_id))
    second = contract.materialize_split_children(output, supplied_evidence_handles=supplied_for(example_id))
    assert first == second
    assert len({child["child_handle"] for child in first}) == 2
    assert all(child["child_handle"].startswith("cpc_") for child in first)
    schema = contract.load_json(PACKAGE_DIR / "cp_normalization_output.schema.json")
    component_fields = schema["properties"]["split_proposal"]["properties"]["components"]["items"]["properties"]
    assert set(component_fields) == {"primary_question_id", "evidence_refs"}
    assert "child_handle" not in schema["properties"]


def test_registry_jsonl_and_source_integrity():
    registry = contract.load_json(PACKAGE_DIR / "decision_question_registry.json")
    assert contract.asset_bytes("decision_question_registry.jsonl") == contract.registry_jsonl_bytes(registry)
    assert hashlib.sha256((PACKAGE_DIR / "source_registry.json").read_bytes()).hexdigest() == "662c1bd0cf8f4731f8c84bc4423b4bb671709ce3927d29704d18e20dc3d00bf7"
    assert hashlib.sha256((PACKAGE_DIR / "source_crosswalk.txt").read_bytes()).hexdigest() == "8c8d2c63b6dc4c68f7d0a714966ef99e77d3c93df37ab363fc530225dc4f66d7"
    assert not list(PACKAGE_DIR.glob("*.pdf"))


def test_reference_form_matches_frozen_contract():
    with ZipFile(PACKAGE_DIR / "CP_Normalization_Reference_Form_v0.1.1.docx") as archive:
        text = archive.read("word/document.xml").decode("utf-8")
    assert "Reference Form v0.1.1" in text
    assert "CONTEXT_ONLY_PENDING_PROTOCOL" not in text
    assert "CONTEXT_ONLY_UNLESS_LINKED_TO_DQ09" not in text
    assert "CONTEXT_ONLY_UNLESS_SURGICAL_READINESS_DECISION" not in text
    assert "runtime allocates child identities" in text
