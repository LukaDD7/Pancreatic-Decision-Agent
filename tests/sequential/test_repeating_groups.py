from __future__ import annotations

import copy
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from pancreatic_agent.sequential.contracts import canonical_sha256
from scripts.cohort_construction.p2_checkpoint_fhir import (
    response_bundle_from_submission,
    submission_from_response_bundle,
)
from scripts.cohort_construction.p2_checkpoint_packet import make_review_submission
from scripts.cohort_construction.p2_checkpoint_review import (
    ReviewValidationError,
    validate_questionnaire,
    validate_questionnaire_response,
)
from tests.sequential.test_release import compile_it


def repeating_questionnaire():
    return {
        "resourceType": "Questionnaire",
        "url": "urn:synthetic:repeating-groups",
        "version": "1",
        "status": "active",
        "experimental": True,
        "item": [
            {"linkId": "gate", "type": "boolean", "text": "虚构开关"},
            {"linkId": "issues", "type": "group", "repeats": True, "text": "虚构问题列表",
             "enableWhen": [{"question": "gate", "operator": "=", "answerBoolean": True}],
             "item": [
                 {"linkId": "label", "type": "string", "required": True, "text": "虚构对象名"},
                 {"linkId": "blocking", "type": "boolean", "required": True, "text": "虚构阻断状态"},
                 {"linkId": "detail", "type": "string", "required": True, "text": "虚构条件详情",
                  "enableWhen": [{"question": "blocking", "operator": "=", "answerBoolean": True}]},
                 {"linkId": "actions", "type": "group", "repeats": True, "text": "虚构嵌套动作",
                  "item": [{"linkId": "action", "type": "string", "required": True, "text": "虚构动作"}]},
             ]},
        ],
    }


def instance(instance_id, label, *, blocked=False, nested=()):
    children = [
        {"linkId": "label", "answer": [{"valueString": label}]},
        {"linkId": "blocking", "answer": [{"valueBoolean": blocked}]},
    ]
    if blocked:
        children.append({"linkId": "detail", "answer": [{"valueString": "虚构条件详情"}]})
    children.extend({
        "linkId": "actions", "id": action_id,
        "item": [{"linkId": "action", "answer": [{"valueString": "虚构动作"}]}],
    } for action_id in nested)
    return {"linkId": "issues", "id": instance_id, "item": children}


def repeating_response():
    return {
        "resourceType": "QuestionnaireResponse",
        "questionnaire": "urn:synthetic:repeating-groups|1",
        "status": "completed",
        "authored": "2026-11-29T00:00:00Z",
        "item": [
            {"linkId": "gate", "answer": [{"valueBoolean": True}]},
            instance("issue-1", "甲", nested=("action-1",)),
            instance("issue-2", "乙", blocked=True),
        ],
    }


def assert_error(code, q, r):
    with pytest.raises(ReviewValidationError) as raised:
        validate_questionnaire_response(q, r)
    assert raised.value.code == code


def test_repeating_and_nested_groups_keep_stable_identity_and_allow_delete_and_empty_set():
    q, r = repeating_questionnaire(), repeating_response()
    validate_questionnaire(q)
    receipt = validate_questionnaire_response(q, r)
    assert receipt["item_instance_ids"] == ["issue-1", "action-1", "issue-2"]
    assert receipt["answered_item_count"] == 7
    deleted = copy.deepcopy(r)
    deleted["item"].pop(1)
    assert validate_questionnaire_response(q, deleted)["item_instance_ids"] == ["issue-2"]
    empty = copy.deepcopy(r)
    empty["item"] = [empty["item"][0]]
    assert validate_questionnaire_response(q, empty)["item_instance_ids"] == []


def test_duplicate_or_missing_instance_identity_and_empty_present_instance_fail_closed():
    q, r = repeating_questionnaire(), repeating_response()
    duplicate = copy.deepcopy(r)
    duplicate["item"][2]["id"] = "issue-1"
    assert_error("DUPLICATE_ITEM_INSTANCE_ID", q, duplicate)
    missing = copy.deepcopy(r)
    del missing["item"][1]["id"]
    assert_error("ITEM_INSTANCE_ID_REQUIRED", q, missing)
    empty = copy.deepcopy(r)
    empty["item"][1]["item"] = []
    assert_error("NONEMPTY_ARRAY_REQUIRED", q, empty)
    omitted = copy.deepcopy(r)
    del omitted["item"][1]["item"]
    assert_error("REQUIRED_ANSWER_MISSING", q, omitted)


def test_disabled_parent_or_conditional_child_cannot_leave_ghost_answers():
    q, r = repeating_questionnaire(), repeating_response()
    disabled_parent = copy.deepcopy(r)
    disabled_parent["item"][0]["answer"][0]["valueBoolean"] = False
    assert_error("DISABLED_ITEM_PRESENT", q, disabled_parent)
    disabled_child = copy.deepcopy(r)
    disabled_child["item"][2]["item"][1]["answer"][0]["valueBoolean"] = False
    assert_error("DISABLED_ITEM_PRESENT", q, disabled_child)
    cleaned = copy.deepcopy(disabled_parent)
    cleaned["item"] = [cleaned["item"][0]]
    validate_questionnaire_response(q, cleaned)


def test_conditions_cannot_resolve_across_repeat_instances():
    q = repeating_questionnaire()
    q["item"][1]["item"][0]["enableWhen"] = [{
        "question": "gate", "operator": "=", "answerBoolean": True,
    }]
    with pytest.raises(ReviewValidationError) as raised:
        validate_questionnaire(q)
    assert raised.value.code == "CONDITION_CROSS_REPEAT_SCOPE_UNSUPPORTED"


def test_repeating_response_enters_existing_packet_fhir_response_roundtrip():
    q = repeating_questionnaire()
    frozen = {
        "canonical": q["url"], "version": q["version"],
        "sha256": canonical_sha256(q), "frozen": True, "resource": q,
    }
    result = compile_it(questionnaire=frozen)
    response = repeating_response()
    submission = make_review_submission(
        result.packet,
        response,
        submission_id="SUBMISSION-REPEATING-SYNTHETIC",
        reviewer_assignment_id="ASSIGNMENT-REPEATING-SYNTHETIC",
        submitted_at="2026-11-29T00:00:00Z",
    )
    bundle = response_bundle_from_submission(submission, result.packet)
    restored = submission_from_response_bundle(
        bundle,
        result.packet,
        expected_reviewer_assignment_id="ASSIGNMENT-REPEATING-SYNTHETIC",
    )
    assert restored == submission
    assert restored["questionnaire_response"]["item"][1]["id"] == "issue-1"


NODE = shutil.which("node")
APP = Path(__file__).resolve().parents[2] / "scripts/cohort_construction/p2_checkpoint_review_app/assets/reviewer.js"
JS_PROGRAM = r"""
const fs=require('fs');const api=require(process.argv[1]);
const input=api.parseJsonUnique(fs.readFileSync(0,'utf8'));
const results=input.cases.map(c=>{try{return {receipt:api.validateResponse(c.questionnaire,c.response)};}catch(e){return {error:e.code};}});
process.stdout.write(JSON.stringify(results));
"""


def javascript_cases(cases):
    if NODE is None:
        pytest.skip("Node runtime is required for JavaScript/Python parity")
    result = subprocess.run(
        [NODE, "-e", JS_PROGRAM, str(APP)],
        input=json.dumps({"cases": cases}, ensure_ascii=True),
        text=True,
        capture_output=True,
        check=True,
        timeout=30,
    )
    return json.loads(result.stdout)


def test_javascript_and_python_agree_on_repeating_group_positive_and_negative_controls():
    q, valid = repeating_questionnaire(), repeating_response()
    duplicate = copy.deepcopy(valid)
    duplicate["item"][2]["id"] = "issue-1"
    disabled = copy.deepcopy(valid)
    disabled["item"][0]["answer"][0]["valueBoolean"] = False
    missing = copy.deepcopy(valid)
    del missing["item"][1]["id"]
    cases = [
        {"questionnaire": q, "response": valid},
        {"questionnaire": q, "response": duplicate},
        {"questionnaire": q, "response": disabled},
        {"questionnaire": q, "response": missing},
    ]
    actual = javascript_cases(cases)
    assert actual[0]["receipt"]["item_instance_ids"] == ["issue-1", "action-1", "issue-2"]
    assert actual[0]["receipt"]["answered_item_count"] == 7
    assert [item.get("error") for item in actual[1:]] == [
        "DUPLICATE_ITEM_INSTANCE_ID", "DISABLED_ITEM_PRESENT", "ITEM_INSTANCE_ID_REQUIRED",
    ]
