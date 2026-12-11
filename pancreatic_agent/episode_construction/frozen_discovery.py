"""Read an explicitly selected Discovery archive for a Construction experiment."""

from __future__ import annotations

import gzip
import json
from collections import defaultdict
from hashlib import sha256
from pathlib import Path

from .runtime import RecordedResponse, digest


def _run_config(directory):
    config = json.loads((directory / "run_config.json").read_bytes())
    config_hash = digest(config)
    lineage = json.loads((directory / "run_lineage" / f"{config_hash}.json").read_bytes())
    if (
        lineage["config_sha256"] != config_hash
        or lineage["source_scope_sha256"] != config["source_scope_sha256"]
    ):
        raise ValueError("FROZEN_DISCOVERY_RUN_LINEAGE_MISMATCH")
    return config, lineage


def _result(directory):
    plain = directory / "result.json"
    path = plain if plain.is_file() else directory / "result.json.gz"
    data = path.read_bytes()
    result = json.loads(gzip.decompress(data) if path.suffix == ".gz" else data)
    content_hash = result.pop("content_sha256")
    if digest(result) != content_hash:
        raise ValueError("FROZEN_DISCOVERY_RESULT_HASH_MISMATCH")
    return result, {"path": str(path), "sha256": sha256(data).hexdigest(), "content_sha256": content_hash}


def _read_call_json(path):
    raw = path.read_bytes()
    return json.loads(gzip.decompress(raw) if path.suffix == ".gz" else raw)


def _call(directory, config, config_hash, unit, ref, *, allow_truncated=False):
    request_path = (directory / ref["request_file"]).resolve()
    result_path = (directory / ref["result_file"]).resolve()
    suffix = ".request.json.gz" if request_path.suffix == ".gz" else ".request.json"
    if (
        request_path.parent != directory / "requests"
        or not request_path.name.endswith(suffix)
        or result_path != request_path.with_name(request_path.name.replace(".request.json", ".result.json"))
    ):
        raise ValueError("FROZEN_DISCOVERY_REQUEST_PATH_MISMATCH")
    wire = _read_call_json(request_path)
    result = _read_call_json(result_path)
    request = wire["request"]
    prompt = [{key: value for key, value in msg.items() if value is not None}
              for msg in request["messages"]]
    raw = result["raw_content"]
    # The standalone recovery journal used the same content digest under an older field name.
    raw_hash = ref.get("raw_content_sha256", ref.get("raw_response_sha256"))
    answered = result["status"] in {"SUCCESS", "PARSE_ERROR"}
    truncated = (
        allow_truncated and result["status"] == "FAILED"
        and result.get("finish_reason") == "length" and result.get("error_code") == "OUTPUT_TRUNCATED"
    )
    if (
        wire["stage"] != "discovery" or wire["unit"] != unit
        or wire["config_hash"] != config_hash
        or wire["provider_profile"] != config["provider_profile"]
        or request["model"] != config["model"]
        or request["request_id"] != ref["request_id"] or result["request_id"] != ref["request_id"]
        or wire["request_sha256"] != ref["request_sha256"]
        or result["request_sha256"] != ref["request_sha256"]
        or digest(request) != ref["request_sha256"]
        or wire["prompt_sha256"] != ref["prompt_sha256"] or digest(prompt) != ref["prompt_sha256"]
        or not (answered or truncated)
        or result["raw_content_sha256"] != raw_hash
        or ("raw_response_sha256" in ref and ref["raw_response_sha256"] != raw_hash)
        or not isinstance(raw, str) or sha256(raw.encode("utf-8")).hexdigest() != raw_hash
    ):
        raise ValueError("FROZEN_DISCOVERY_CALL_INTEGRITY_MISMATCH")
    return prompt, {**ref, "request_file": str(request_path), "result_file": str(result_path)}, request, result


def _replay_origin(producer, producer_config, unit, ref, request, result, producers, journals):
    """Verify the actual provider response behind a historical cross-run cache receipt."""
    if producer not in journals:
        by_request = defaultdict(list)
        for line in (producer / "calls.jsonl").read_bytes().splitlines():
            row = json.loads(line)
            by_request[row["request_id"]].append(row)
        journals[producer] = by_request
    matches = [row["replayed_from"] for row in journals[producer][ref["request_id"]]
               if row.get("replayed_from") and row["stage"] == "discovery" and row["unit"] == unit
               and row["run_id"] == producers[producer][1]["run_id"]
               and row["request_sha256"] == result["request_sha256"]
               and row["invocation_id"] == result["invocation_id"] and row["status"] == result["status"]]
    if not result.get("cache_hit") or len(matches) != 1:
        raise ValueError("FROZEN_DISCOVERY_CACHE_ORIGIN_UNBOUND")
    pointer, = matches
    origin = Path(pointer["experiment"]).resolve()
    if origin not in producers:
        producers[origin] = _run_config(origin)
    config, lineage = producers[origin]
    if (
        pointer["run_id"] != lineage["run_id"]
        or any(config[key] != producer_config[key] for key in (
            "model", "source_scope_sha256", "source_delivery_sha256", "data_origin",
        ))
    ):
        raise ValueError("FROZEN_DISCOVERY_CACHE_SCOPE_MISMATCH")
    path = Path(pointer["request_file"])
    source_wire = _read_call_json(path)
    origin_ref = {
        "request_id": source_wire["request"]["request_id"],
        "request_sha256": pointer["request_sha256"], "prompt_sha256": ref["prompt_sha256"],
        "raw_content_sha256": result["raw_content_sha256"], "request_file": str(path),
        "result_file": str(path.with_name(path.name.replace(".request.json", ".result.json"))),
    }
    _, origin_call, origin_request, origin_result = _call(origin, config, lineage["config_sha256"], unit, origin_ref)
    request_identity = {"request_id", "timeout_seconds"}
    result_identity = {"request_id", "request_sha256", "cache_hit", "provider_invocation_occurred"}
    if (
        not origin_result["provider_invocation_occurred"]
        or origin_result["invocation_id"] != pointer["invocation_id"]
        or origin_result["status"] != pointer["status"]
        or {k: v for k, v in request.items() if k not in request_identity}
        != {k: v for k, v in origin_request.items() if k not in request_identity}
        or {k: v for k, v in result.items() if k not in result_identity}
        != {k: v for k, v in origin_result.items() if k not in result_identity}
    ):
        raise ValueError("FROZEN_DISCOVERY_CACHE_ORIGIN_MISMATCH")
    return {**origin_call, "run_id": lineage["run_id"], "invocation_id": origin_result["invocation_id"]}


def _task_input(prompt, expected_hash):
    for message in prompt:
        if message["role"] != "user":
            continue
        try:
            value = json.loads(message["content"])
        except (KeyError, TypeError, ValueError):
            continue
        if isinstance(value, dict) and value.get("stage") == "discovery":
            if digest(value) == expected_hash:
                return value
    raise ValueError("FROZEN_DISCOVERY_TASK_INPUT_MISMATCH")


def _source_pages(task_input, source_tools):
    for page in task_input["input"]["sources"]:
        handle, start, end = page["source_handle"], page["start"], page["end"]
        if handle not in source_tools.public:
            raise ValueError("FROZEN_DISCOVERY_PAGE_OUTSIDE_SOURCE_SCOPE")
        source = source_tools.source(handle)
        if (
            type(start) is not int or type(end) is not int
            or not 0 <= start <= end <= len(source.text)
            or page["total_characters"] != len(source.text)
            or page["text"] != source.text[start:end]
        ):
            raise ValueError("FROZEN_DISCOVERY_PAGE_SOURCE_MISMATCH")
        yield {"source_handle": handle, "start": start, "end": end, "channel": "DISCOVERY_FULL_PAGE"}


def load_frozen_discovery(directory, *, alias, ingress, source_tools, source_scope_sha256, data_origin):
    directory = Path(directory).expanduser().resolve()
    config, lineage = _run_config(directory)
    result, result_file = _result(directory)
    responses_path = directory / "responses.json"
    response_bytes = responses_path.read_bytes()
    discovery, = [RecordedResponse.model_validate(row) for row in json.loads(response_bytes)
                  if row["stage"] == "discovery"]
    if (
        config["source_scope_sha256"] != source_scope_sha256
        or config["source_delivery_sha256"] != ingress["delivery_file_sha256"]
        or json.loads((directory / "ingress_receipt.json").read_bytes()) != ingress
        or result["patient_alias"] != alias
        or config["data_origin"] != data_origin or result["data_origin"] != data_origin
    ):
        raise ValueError("FROZEN_DISCOVERY_SOURCE_SCOPE_MISMATCH")
    if (
        discovery.origin != "LIVE_MODEL" or discovery.representation != "ADAPTER_NORMALIZED_STAGE_ITEMS"
        or discovery.model != config["model"] or discovery.run_id != lineage["run_id"]
        or result["live_run_id"] != lineage["run_id"]
    ):
        raise ValueError("FROZEN_DISCOVERY_STAGE_LINEAGE_MISMATCH")

    receipts = [row for row in result["live_stage_receipts"] if row["stage"] == "discovery"]
    if not receipts:
        raise ValueError("FROZEN_DISCOVERY_TASKS_MISSING")
    refs = {call["request_id"]: call for call in discovery.source_calls}
    if len(refs) != len(discovery.source_calls):
        raise ValueError("FROZEN_DISCOVERY_DUPLICATE_REQUEST")

    producers = {directory: (config, lineage)}
    journals = {}
    items, pages, calls = [], [], []
    for index, receipt in enumerate(receipts, 1):
        unit = f"{index:03d}"
        name = f"discovery-{unit}.json"
        task = json.loads((directory / "tasks" / name).read_bytes())
        request_ids = receipt["request_ids"]
        if (
            task["receipt"] != receipt or receipt["unit"] != unit or receipt["stop"] != "answered"
            or receipt["run_id"] != discovery.run_id or receipt["config_sha256"] != lineage["config_sha256"]
            or receipt["source_scope_sha256"] != source_scope_sha256
            or receipt["task_input_sha256"] != task["task_input_sha256"]
            or receipt["items_sha256"] != digest(task["items"])
            or receipt["valid_items"] != len(task["items"])
            or not request_ids or not set(request_ids) <= refs.keys()
        ):
            raise ValueError("FROZEN_DISCOVERY_TASK_RECEIPT_MISMATCH")
        reused = receipt.get("reused_from")
        producer = Path(reused["experiment"]).resolve() if reused else directory
        if producer not in producers:
            producers[producer] = _run_config(producer)
        producer_config, producer_lineage = producers[producer]
        if reused:
            original = json.loads((producer / "tasks" / name).read_bytes())
            original_receipt = original["receipt"]
            if (
                producer_lineage["run_id"] != reused["run_id"]
                or producer_config["source_scope_sha256"] != source_scope_sha256
                or producer_config["source_delivery_sha256"] != config["source_delivery_sha256"]
                or producer_config["model"] != discovery.model
                or original_receipt["config_sha256"] != producer_lineage["config_sha256"]
                or original_receipt["run_id"] != reused["run_id"]
                or original_receipt["request_ids"] != request_ids
                or any(original[key] != task[key] for key in ("task_input_sha256", "items", "invalid"))
            ):
                raise ValueError("FROZEN_DISCOVERY_ORIGINAL_TASK_MISMATCH")
        for ordinal, request_id in enumerate(request_ids):
            prompt, call, request, response = _call(
                producer, producer_config, producer_lineage["config_sha256"], unit, refs.pop(request_id),
                allow_truncated=ordinal < len(request_ids) - 1,
            )
            if not response["provider_invocation_occurred"]:
                call["verified_provider_origin"] = _replay_origin(
                    producer, producer_config, unit, call, request, response, producers, journals,
                )
            calls.append(call)
            if ordinal == 0:
                task_input = _task_input(prompt, task["task_input_sha256"])
                if (
                    task_input["input"]["batch_number"] != index
                    or task_input["input"]["total_batches"] != len(receipts)
                    or digest(task_input["item_schema"]) != receipt["schema_sha256"]
                ):
                    raise ValueError("FROZEN_DISCOVERY_TASK_BATCH_MISMATCH")
                pages.extend(_source_pages(task_input, source_tools))
        items.extend(task["items"])
    if refs or items != json.loads(discovery.response_text) or digest(items) != discovery.normalized_input_sha256:
        raise ValueError("FROZEN_DISCOVERY_STAGE_ITEMS_MISMATCH")

    intervals = defaultdict(list)
    for page in pages:
        intervals[page["source_handle"]].append([page["start"], page["end"]])
    if dict(intervals) != result["source_coverage"]["intervals"] or intervals.keys() != source_tools.public.keys():
        raise ValueError("FROZEN_DISCOVERY_SOURCE_COVERAGE_MISMATCH")
    for handle, ranges in intervals.items():
        end = 0
        for start, stop in ranges:
            if start != end:
                raise ValueError("FROZEN_DISCOVERY_SOURCE_COVERAGE_MISMATCH")
            end = stop
        if end != len(source_tools.source(handle).text):
            raise ValueError("FROZEN_DISCOVERY_SOURCE_COVERAGE_MISMATCH")

    return discovery.model_copy(update={"source_calls": calls}), result["discovery"], pages, {
        "experiment": str(directory), "producer_model": discovery.model,
        "run_id": lineage["run_id"], "config_sha256": lineage["config_sha256"],
        "source_scope_sha256": source_scope_sha256,
        "source_delivery_sha256": ingress["delivery_file_sha256"],
        "result": result_file,
        "responses": {"path": str(responses_path), "sha256": sha256(response_bytes).hexdigest()},
        "normalized_items_sha256": discovery.normalized_input_sha256,
        "bound_events_sha256": digest(result["discovery"]), "bound_event_count": len(result["discovery"]),
        "task_count": len(receipts), "original_request_count": len(calls),
    }
