"""R1A-004 covers a failed repair and R1A-005 covers physical retries."""

import json

import httpx

from pancreatic_agent.natural_decision import decide

CURRENT = {
    "decision_time": {"original": "2021-01-01", "precision": "DAY"},
    "history": [
        {"source": "资料 1", "documents": []},
        {"source": "资料 2", "documents": []},
    ],
}
OUTPUT = {
    "mode": "HOLD_FOR_EVIDENCE",
    "assessment": "尚有未定问题",
    "actions": [{"action": "补证", "reason": "复核记录的差异", "sources": ["资料 1"]}],
    "next_step": "完成复核后再评估",
    "conditions": ["复核结果若能够解释差异，继续评估根治路径"],
}


def response(body):
    return httpx.Response(
        200,
        json={
            "choices": [
                {"finish_reason": "stop", "message": {"content": json.dumps(body)}}
            ]
        },
    )


def test_r1a_004_blocks_unresolved_citation_and_retains_original_valid_content(
    tmp_path,
):
    draft = {
        **OUTPUT,
        "actions": [{**OUTPUT["actions"][0], "sources": ["资料 1", "资料 99"]}],
    }
    # The replacement is permitted but drops an already valid citation.
    answers = iter([response(draft), response({"/actions/0/sources": ["资料 2"]})])
    result = decide(CURRENT, "test prompt", lambda _: next(answers), tmp_path)
    assert result["output"] is None
    assert result["draft"] == draft
    assert "/actions/0/sources" in result["issues"]
    assert (tmp_path / "decision-1.response.json").is_file()
    assert (tmp_path / "repair-1.response.json").is_file()


def test_r1a_005_records_retry_with_identical_request(tmp_path):
    answers = iter([httpx.Response(503, text="synthetic busy"), response(OUTPUT)])
    result = decide(CURRENT, "test prompt", lambda _: next(answers), tmp_path)
    assert result == {"output": OUTPUT, "technical_error": None}
    first = json.loads((tmp_path / "decision-1.request.json").read_bytes())
    second = json.loads((tmp_path / "decision-2.request.json").read_bytes())
    assert first["request_sha256"] == second["request_sha256"]
    assert first["payload"] == second["payload"]
    retry = json.loads((tmp_path / "decision-1.response.json").read_bytes())
    assert retry["will_retry"] and retry["error"] == "HTTP 503"
    assert retry["usage"] is None
