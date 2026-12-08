"""One independent Natural Decision per licensed checkpoint."""

import json
import os
import re
import time
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

import httpx

from .episode_construction.runtime import digest
from .sequential.contracts import parse_json_bytes

MODEL_PARAMETERS = {
    "model": "deepseek-v4-pro-0813",
    "temperature": 0,
    "max_tokens": 4096,
    "thinking": {"type": "disabled"},
    "response_format": {"type": "json_object"},
}
TIMEOUT = httpx.Timeout(180, connect=10)
FIELDS = ("mode", "assessment", "actions", "next_step", "conditions")
MODES = ("ADVANCE", "HOLD_FOR_EVIDENCE", "REDIRECT")
ACTION_FIELDS = ("action", "reason", "sources")


def write_private_json(path: Path, value):
    with open(
        path, "x", encoding="utf-8", opener=lambda p, f: os.open(p, f, 0o600)
    ) as stream:
        stream.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def _completion(send, messages, directory, phase, *, parse=None, tools=None, tool_choice=None):
    payload = {**MODEL_PARAMETERS, "messages": messages}
    if tools is not None:
        payload["tools"] = tools
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice
    for attempt in (1, 2):
        stem = f"{phase}-{attempt}"
        write_private_json(
            directory / f"{stem}.request.json",
            {
                "started_at_utc": datetime.now(UTC).isoformat(),
                "request_sha256": digest(payload),
                "payload": payload,
            },
        )
        start = time.monotonic()
        receipt = {"usage": None}
        content, retryable = None, False
        try:
            response = send(payload)
        except httpx.RequestError as exc:
            error = type(exc).__name__
            retryable = isinstance(exc, (httpx.TimeoutException, httpx.NetworkError))
            receipt["outcome_unknown"] = not isinstance(
                exc, (httpx.ConnectTimeout, httpx.ConnectError, httpx.PoolTimeout)
            )
            if tools is not None and receipt["outcome_unknown"]:
                retryable = False
        else:
            status = response.status_code
            receipt.update(
                http_status=status,
                http_request_id=response.headers.get("x-request-id"),
                response_body=response.text,
            )
            try:
                body = response.json()
            except ValueError:
                body = None
            if isinstance(body, dict):
                receipt.update(
                    completion_id=body.get("id"),
                    reported_model=body.get("model"),
                    system_fingerprint=body.get("system_fingerprint"),
                    usage=body.get("usage"),
                )
            if status != 200:
                error = f"HTTP {status}"
                retryable = status in (408, 429) or 500 <= status <= 599
            else:
                content, error = (parse or _assistant_text)(body)
        retry = retryable and attempt == 1
        write_private_json(
            directory / f"{stem}.response.json",
            {
                **receipt,
                "elapsed_seconds": round(time.monotonic() - start, 3),
                "error": error,
                "will_retry": retry,
            },
        )
        if not retry:
            return content, error
        time.sleep(1)


def _assistant_text(body):
    try:
        choice = body["choices"][0]
        finish = choice["finish_reason"]
        message = choice["message"]
        content = message.get("content")
    except (AttributeError, IndexError, KeyError, TypeError):
        return None, "无可读取的模型响应"
    if finish != "stop" or message.get("refusal") or message.get("tool_calls"):
        return None, f"模型响应未正常提交（finish_reason={finish}）"
    if not isinstance(content, str):
        return None, "模型响应缺少文本"
    return content, None


def _object(content):
    # The provider can wrap an otherwise valid JSON object when tools are enabled.
    fence = re.fullmatch(
        r"```(?:json)?[ \t]*\r?\n([\s\S]+)\r?\n```", content.strip(), re.IGNORECASE,
    )
    if fence:
        content = fence[1]
    try:
        result = parse_json_bytes(content.encode("utf-8"))
    except ValueError:
        return None
    return result if isinstance(result, dict) else None


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _licensed_source(value, licensed):
    return isinstance(value, str) and value in licensed


def _issues(result, licensed):
    problems = {}
    if result.get("mode") not in MODES:
        problems[("mode",)] = "填写 " + "、".join(MODES) + " 中的一项。"
    for field in ("assessment", "next_step"):
        if not _text(result.get(field)):
            problems[(field,)] = "填写非空临床说明文字。"

    conditions = result.get("conditions")
    if not isinstance(conditions, list):
        problems[("conditions",)] = "填写自然语言条款数组，可以为空。"
    else:
        for i, condition in enumerate(conditions):
            if not _text(condition):
                problems[("conditions", i)] = "填写一条非空自然语言条款。"

    actions = result.get("actions")
    if not isinstance(actions, list):
        problems[("actions",)] = (
            "填写行动数组，每项含 action、reason 和 sources，可以为空。"
        )
        return problems
    for i, action in enumerate(actions):
        if not isinstance(action, dict):
            problems[("actions", i)] = "填写含 action、reason 和 sources 的行动对象。"
            continue
        for field in ("action", "reason"):
            if not _text(action.get(field)):
                problems[("actions", i, field)] = "填写非空文字。"
        sources = action.get("sources")
        if not isinstance(sources, list) or any(
            not _licensed_source(source, licensed) for source in sources
        ):
            problems[("actions", i, "sources")] = (
                "填写当前许可来源短句柄的数组，照录病历中的句柄。"
                "保留其中已有的许可引用，替换或移除其余项目。"
                "没有可引用的直接来源时可以留空。"
            )
    return problems


def _location(path):
    return "/" + "/".join(map(str, path))


def _merge_repair(candidate, repair, problems, licensed):
    result = deepcopy(candidate)
    for path in problems:
        if _location(path) not in repair:
            continue
        parent = result
        for part in path[:-1]:
            parent = parent[part]
        field = path[-1]
        replacement = repair[_location(path)]
        if field == "sources" and isinstance(parent.get(field), list):
            retained = [s for s in parent[field] if _licensed_source(s, licensed)]
            if not isinstance(replacement, list) or any(
                s not in replacement for s in retained
            ):
                continue
        parent[field] = replacement
    return result


def decide(current, system_prompt, send, directory: Path, *, user_content=None, retrieval=None):
    """Send the current snapshot and, if necessary, repair only invalid positions."""
    if retrieval is None:
        licensed = {row["source"] for row in current["history"]}
        complete = _completion
    else:
        licensed = retrieval.seen_sources
        complete = retrieval.complete
    messages = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": (
                json.dumps(current, ensure_ascii=False, indent=2)
                if user_content is None else user_content
            ),
        },
    ]
    content, error = complete(send, messages, directory, "decision")
    if error:
        return {"output": None, "technical_error": error}
    candidate = _object(content)
    problems = _issues(candidate, licensed) if candidate is not None else {}
    if candidate is None or problems:
        if candidate is None:
            feedback = "上一回复无法解析为 JSON 对象。请按约定返回完整的 JSON 对象。"
        else:
            locations = "\n".join(
                f"{_location(path)} {fix}" for path, fix in problems.items()
            )
            feedback = (
                "只订正以下位置。返回 JSON 对象，以列出的位置作为键，以订正值作为值。"
                "其余内容由程序保留。\n" + locations
            )
        repair, error = complete(
            send,
            messages
            + [
                {"role": "assistant", "content": content},
                {"role": "user", "content": feedback},
            ],
            directory,
            "repair",
        )
        if error:
            return {"output": None, "technical_error": error, "draft": candidate}
        replacement = _object(repair)
        if replacement is None:
            return {
                "output": None,
                "technical_error": "订正回复无法解析为 JSON 对象",
                "draft": candidate,
            }
        candidate = (
            replacement
            if candidate is None
            else _merge_repair(candidate, replacement, problems, licensed)
        )
        problems = _issues(candidate, licensed)
    if problems:
        return {
            "output": None,
            "technical_error": "订正后仍有无效字段",
            "issues": {_location(path): fix for path, fix in problems.items()},
            "draft": candidate,
        }
    output = {field: candidate[field] for field in FIELDS}
    output["actions"] = [
        {field: action[field] for field in ACTION_FIELDS}
        for action in output["actions"]
    ]
    return {"output": output, "technical_error": None}
