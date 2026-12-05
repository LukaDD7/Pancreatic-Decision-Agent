"""Fail-closed, read-only reconciliation of the recorded SCALE-01 Discovery run."""

import dataclasses
import fcntl
import json
import sqlite3
import stat
from collections import Counter
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

from pydantic import ValidationError

from pancreatic_agent.contracts.pdac_v21.common import ModelCallResult, ModelRequest
from pancreatic_agent.episode_construction.binding import SourceBinding
from pancreatic_agent.episode_construction.budget import EpisodeBudget
from pancreatic_agent.episode_construction.live import (
    SourceTools,
    budget_envelope,
    translate,
    usage_totals,
)
from pancreatic_agent.episode_construction.normalization import FinalizationRegistry
from pancreatic_agent.episode_construction.pipeline import bind_discovery
from pancreatic_agent.episode_construction.registry import StageSkills
from pancreatic_agent.episode_construction.runtime import SourceRecord, digest
from pancreatic_agent.episode_construction.semantic import (
    DiscoveryStatementV12,
    SourceInventoryAssessment,
)
from pancreatic_agent.sequential.contracts import canonical_sha256
from scripts.cohort_construction.p2_checkpoint_harness.run_episode_live import (
    finalization_plan,
)

RUN_ID = "episode12-pilot-SCALE-01-cfg-854179dd2c97"
ALIAS = "SCALE-01"
BUDGET_SHA = "a417e32cbe099dff3ecde42ce49cfaa2a867993708fbcc2733918683387c8573"
RESERVED = {"SCALE-02", "SCALE-07", "SCALE-08"}
CONFIG_SHA = "854179dd2c972000d172f8e986891e597b8d592a7aa4c1c4748dce0f6a4bea64"
INDEX_SHA = "c3f66cc00a08663349d7fc4386ce8723d0881e8a53f68d8a06fa6b15eb839c2c"
OVERLAY_DIRECTORY = "PI_Adjudication_Overlay"
TASK_NAMES = ("source-inventory-01", *(f"discovery-{i:03d}" for i in range(1, 8)))


class PreflightError(RuntimeError):
    """Error codes and artifact locations suitable for the local console."""


def require(condition, code):
    if not condition:
        raise PreflightError(code)


def read_bytes(path):
    path = Path(path)
    try:
        info = path.stat()
        require(not (getattr(info, "st_flags", 0) & getattr(stat, "SF_DATALESS", 0x40000000)),
                f"HISTORICAL_FILE_DATALESS:{path}")
        return path.read_bytes()
    except OSError as exc:
        raise PreflightError(f"HISTORICAL_FILE_UNREADABLE:{path}:{type(exc).__name__}") from None


def sha_file(path):
    return sha256(read_bytes(path)).hexdigest()


def read(path):
    data = read_bytes(path)
    try:
        return json.loads(data)
    except (ValueError, UnicodeError):
        raise PreflightError(f"HISTORICAL_JSON_INVALID:{path}") from None


def verify_model_document(model, value, path):
    try:
        model.model_validate_json(json.dumps(value, ensure_ascii=False), strict=True)
    except ValidationError:
        raise PreflightError(f"HISTORICAL_MODEL_DOCUMENT_INVALID:{path}") from None


@contextmanager
def pilot_lock(review, *, exclusive=False):
    audit_path = review / "discovery_audit.json"
    audit = read(audit_path)
    auth_path, = (Path(path) for path in audit["artifact_hashes"] if Path(path).name == "pilot_authorization.json")
    require(sha_file(auth_path) == audit["artifact_hashes"][str(auth_path)],
            "AUDIT_ARTIFACT_HASH_MISMATCH:pilot_authorization.json")
    ledger = Path(read(auth_path)["ledger_path"])
    lock_path = ledger.parent / "pilot.lock"
    with lock_path.open("rb") as lock:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(lock.fileno(), mode | fcntl.LOCK_NB)
        except BlockingIOError:
            raise PreflightError(f"PILOT_LOCK_BUSY:{lock_path}") from None
        yield ledger


def verify_historical_files(case, hashes):
    # A historical index may never redirect reads to a new or unrelated path.
    for filename, expected in hashes.items():
        path = case / filename
        require(path.resolve().is_relative_to(case.resolve()), f"ARTIFACT_OUTSIDE_CASE:{filename}")
        require(sha_file(path) == expected, f"HISTORICAL_FILE_SHA256_MISMATCH:{filename}")


def ledger_reconciliation(database, auth, budget, sources, source_tools, ingress, config, requests):
    repository = SimpleNamespace(connection=database, database=auth.ledger_path)
    auth.check(ALIAS, sources, ingress, repository, budget)
    expected_sources = [
        {
            "source_handle": h, "patient_alias": ALIAS, "body_sha256": s.text_sha256,
            "source_version": s.source_version, "deidentification_receipt_sha256": digest(ingress),
            "authorization_basis": s.authorization_basis,
        }
        for h, s in source_tools.binding.sources.items()
    ]
    runs = database.execute("SELECT * FROM runs WHERE patient_id=?", (ALIAS,)).fetchall()
    require(len(runs) == 1 and runs[0]["run_id"] == RUN_ID, "UNEXPECTED_CASE_RUN")
    require(runs[0]["max_model_requests"] == budget.case_request_cap, "LEDGER_CASE_REQUEST_CAP")
    grant_row = database.execute("SELECT * FROM run_authorizations WHERE run_id=?", (RUN_ID,)).fetchone()
    require(grant_row is not None and not grant_row["revoked"], "RUN_GRANT_MISSING_OR_REVOKED")
    grant_scope = json.loads(grant_row["scope"])
    require(
        grant_row["expires_at"] == auth.expires_at == config["pilot_authorization_expiry"]
        and grant_scope["context"]["run_id"] == RUN_ID
        and grant_scope["context"]["patient_id"] == ALIAS
        and grant_scope["purpose"] == "SOURCE_CONSTRUCTION_RETROSPECTIVE"
        and grant_scope["authorized_by"] == auth.authorized_by == config["pilot_authorized_by"]
        and grant_scope["config_hash"] == digest(config)
        and grant_scope["provider_profile"] == config["provider_profile"]
        and grant_scope["model"] == config["model"]
        and grant_scope["ledger"] == canonical_sha256(str(auth.ledger_path.resolve()))
        and grant_scope["sources"] == expected_sources
        and grant_scope["source_scope_sha256"] == canonical_sha256(expected_sources)
        and "EPISODE12_DOMAIN_PROJECTION" in grant_scope["contracts"],
        "RUN_GRANT_SCOPE_MISMATCH",
    )
    namespace = grant_scope["context"]["cache_namespace"] + "-" + grant_row["grant_id"]
    rows = database.execute(
        "SELECT * FROM model_invocations WHERE run_id=? ORDER BY invocation_id", (RUN_ID,)
    ).fetchall()
    require(len(rows) == len(requests) == 12, "UNEXPECTED_CURRENT_EXPERIMENT_CALLS")
    require(
        len({row["request_sha256"] for row in rows}) == 12
        and {row["request_sha256"] for row in rows} == requests.keys(),
        "GATEWAY_LEDGER_REQUEST_IDENTITIES_MISMATCH",
    )
    authorized_count = database.execute(
        "SELECT COUNT(*) FROM authorized_requests WHERE run_id=?", (RUN_ID,)
    ).fetchone()[0]
    require(authorized_count == 12, "GATEWAY_AUTHORIZED_REQUEST_COUNT_MISMATCH")
    for row in rows:
        request, result = requests[row["request_sha256"]]
        approved = database.execute(
            "SELECT releases FROM authorized_requests WHERE run_id=? AND request_sha256=? AND namespace=?",
            (RUN_ID, row["request_sha256"], namespace),
        ).fetchone()
        require(
            approved is not None and approved["releases"] == grant_scope["source_scope_sha256"]
            and row["status"] == result["status"] == "SUCCESS"
            and row["invocation_id"] == result["invocation_id"]
            and row["cache_namespace"] == namespace
            and row["http_attempt_count"] == 1
            and json.loads(row["result_json"]) == result
            and json.loads(row["usage_json"]) == result["usage"]
            and request["request"]["output_contract"] in grant_scope["contracts"],
            f"GATEWAY_SETTLEMENT_MISMATCH:{request['stage']}-{request['unit']}",
        )
    own = usage_totals(repository, run_id=RUN_ID)
    global_usage = usage_totals(repository)
    envelope = budget_envelope(repository)
    remaining_case = budget.case_token_cap - own["reported_tokens"]
    remaining_global = budget.global_token_cap - envelope["accounted_token_envelope"]
    require(own["unknown_usage_invocations"] == 0 and own["reported_tokens"] == 302373, "CASE_USAGE_CHANGED")
    require(global_usage["supplier_requests"] == 19 and global_usage["reported_tokens"] == 380031, "GLOBAL_USAGE_CHANGED")
    require(set(envelope["quarantined_patients"]) == RESERVED and envelope["unknown_case_token_reserve"] == 500000,
            "QUARANTINE_RESERVATION_CHANGED")
    require(all(usage_totals(repository, patient_id=p)["unknown_usage_invocations"] == 1 for p in RESERVED),
            "UNKNOWN_INVOCATIONS_CHANGED")
    require(remaining_case == remaining_global == 197627, "REMAINING_TOKEN_BUDGET_CHANGED")
    return grant_row["grant_id"], grant_scope, {
        "run_grant_scope_sha256": digest(grant_scope),
        "original_grant_expiry": grant_row["expires_at"],
        "settled_http_requests": own["supplier_requests"],
        "case_reported_tokens": own["reported_tokens"],
        "remaining_case_tokens": remaining_case,
        "remaining_global_tokens": remaining_global,
        "remaining_case_requests": budget.case_request_cap - own["supplier_requests"],
        "remaining_global_requests": budget.global_request_cap - global_usage["supplier_requests"],
        "global_accounted_tokens": envelope["accounted_token_envelope"],
        "reservations": {p: envelope["unknown_case_token_reserve"] for p in sorted(RESERVED)},
    }


def preflight(review, repo, locked_ledger):
    """Caller holds the original pilot lock for the full reconciliation."""
    wal = locked_ledger.with_name(locked_ledger.name + "-wal")
    require(not wal.exists() or wal.stat().st_size == 0, "ACTIVE_WAL_PREVENTS_IMMUTABLE_LEDGER_INSPECTION")
    ledger_start = sha_file(locked_ledger)
    audit_path = review / "discovery_audit.json"
    audit = read(audit_path)
    require(audit["run_id"] == RUN_ID and audit["case"] == ALIAS, "AUDIT_RUN_MISMATCH")
    checked = {Path(path): value for path, value in audit["artifact_hashes"].items()}
    for path, expected in checked.items():
        require(sha_file(path) == expected, "AUDIT_ARTIFACT_HASH_MISMATCH:" + path.name)
    files = {path.name: path for path in checked}
    case = files["discovery_result.json"].parent
    snapshot = read(files["discovery_result.json"])
    config = read(files["run_config.json"])
    config_hash = digest(config)
    require(config_hash == CONFIG_SHA == audit["config_sha256"] and RUN_ID.endswith(config_hash[:12]), "RUN_CONFIG_MISMATCH")
    for relative, expected in config["request_contract_sources"].items():
        require(sha_file(repo / relative) == expected, f"ORIGINAL_REQUEST_CONTRACT_CHANGED:{relative}")
    require(
        snapshot["live_run_id"] == RUN_ID and snapshot["schema_version"] == "1.2.1"
        and snapshot["content_sha256"] == audit["snapshot_content_sha256"]
        and digest({k: v for k, v in snapshot.items() if k != "content_sha256"}) == snapshot["content_sha256"]
        and not config["enable_transition_analysis"] and snapshot["transition_analysis"] == "DISABLED_OPTIONAL",
        "SNAPSHOT_IDENTITY_OR_TRANSITION",
    )
    ingress = read(files["ingress_receipt.json"])
    delivery_path = files["aliased_sources.json"]
    delivery = read(delivery_path)
    package = delivery_path.parents[2]
    manifest = package / "packaging/delivery_file_index.json"
    delivery_row, = [
        item for item in read(manifest)["files"]
        if item["file"] == delivery_path.relative_to(package).as_posix()
    ]
    require(
        delivery_row["sha256"] == checked[delivery_path] == ingress["delivery_file_sha256"] == audit["source_delivery_sha256"]
        and delivery_row["byte_size"] == delivery_path.stat().st_size and delivery["patient_alias"] == ALIAS,
        "AUTHORIZED_DELIVERY_MANIFEST_MISMATCH",
    )
    budget = EpisodeBudget(**read(files["episode_budget.json"]))
    require(digest(dataclasses.asdict(budget)) == BUDGET_SHA == audit["budget_sha256"]
            and config["budget"] == dataclasses.asdict(budget), "BUDGET_HASH_MISMATCH")
    auth_path = files["pilot_authorization.json"]
    pilot = Path(read(auth_path)["ledger_path"]).parent
    aliases, _, auth = finalization_plan(auth_path, pilot)
    require(aliases == [ALIAS] and auth.budget_sha256 == BUDGET_SHA
            and auth.delivery_sha256_by_alias == {ALIAS: checked[delivery_path]}
            and case == pilot / "episode-v12-finalization" / checked[auth_path] / ALIAS, "AUTHORIZATION_FILE_MISMATCH")
    sources_json = read(files["sources.json"])
    sources = [SourceRecord.model_validate(row) for row in sources_json]
    require(len(sources) == len(delivery["sources"]) == ingress["delivery_source_count"] == 688
            and digest(sources_json) == config["source_scope_sha256"], "SOURCE_SCOPE_MISMATCH")
    index_path = review / OVERLAY_DIRECTORY / "historical_files.sha256.json"
    index_bytes = read_bytes(index_path)
    require(sha256(index_bytes).hexdigest() == INDEX_SHA, "HISTORICAL_HASH_INDEX_CHANGED")
    index = json.loads(index_bytes)
    hashes = index["case_relative_sha256"]
    expected_task_paths = {f"tasks/{name}.json" for name in TASK_NAMES}
    require(index["run_id"] == RUN_ID and expected_task_paths == {p for p in hashes if p.startswith("tasks/")},
            "HISTORICAL_TASK_HASH_INDEX_MISMATCH")
    handles_file = case / "handle_bindings.json"
    require(sha_file(handles_file) == hashes[handles_file.name], "HISTORICAL_HANDLE_BINDINGS_MISMATCH")
    handles = read(handles_file)
    original = {(row["key"], row["version"]): row for row in delivery["sources"]}
    require(len(original) == len(sources), "DUPLICATE_SOURCE_IN_DELIVERY")
    for target, verified in zip(sources, ingress["delivery_hash_domains"], strict=True):
        key = tuple(json.loads(target.source_id))
        row = original[key]
        require(
            verified["source_id"] == key[0] and key[1] == target.source_version == verified["source_version"]
            and sha256(row["text"].encode()).hexdigest() == verified["delivered_body_sha256"]
            and row["text_sha256"] == verified["upstream_claimed_sha256"] and row["clocks"] == target.clocks,
            "SOURCE_BODY_OR_CLOCKS_CHANGED",
        )
    source_tools = SourceTools(SourceBinding(ALIAS, sources), limits=budget)
    expected_inputs = {
        "source-inventory-01": ("source-inventory", {
            "total_sources": len(sources),
            "clinical_source_types": dict(Counter(s.clinical_source_type or "UNKNOWN" for s in sources)),
            "source_character_count": sum(len(s.text) for s in sources),
            "availability": "UNVERIFIED",
            "task": "评估覆盖与建议检索。完整来源随后逐批进入Discovery，不以数量判断临床机会。",
        }, SourceInventoryAssessment),
    }
    batches = list(source_tools.batches())
    require(len(batches) == 7, "DISCOVERY_BATCH_COUNT_MISMATCH")
    for index, batch in enumerate(batches, 1):
        expected_inputs[f"discovery-{index:03d}"] = ("discovery", {
            "batch_number": index, "total_batches": len(batches), "sources": batch,
        }, DiscoveryStatementV12)
    task_paths = {p.stem: p for p in (case / "tasks").glob("*.json")}
    missing = sorted(expected_inputs.keys() - task_paths.keys())
    require(not missing, "HISTORICAL_TASK_MISSING:" + ",".join(missing))
    require(task_paths.keys() == expected_inputs.keys(), "UNEXPECTED_HISTORICAL_TASK_FILES")
    stage_items = {"source-inventory": [], "discovery": []}
    task_request_ids = []
    task_attestations = {}
    tasks = {}
    invalid = []
    skills = StageSkills(FinalizationRegistry())
    for name, (stage, payload, schema) in expected_inputs.items():
        path = task_paths[name]
        task_file_sha = sha_file(path)
        require(task_file_sha == hashes[f"tasks/{path.name}"], f"HISTORICAL_TASK_FILE_CHANGED:{name}")
        task = read(path)
        for item in task["items"]:
            verify_model_document(schema, item, path)
        tasks[name] = task
        receipt = task["receipt"]
        task_input = {"stage": stage, "input": translate(payload, source_tools.reverse),
                      "item_schema": schema.model_json_schema(), "clinical_reference": None}
        _, local = skills.load(stage)
        require(
            task["task_input_sha256"] == receipt["task_input_sha256"] == digest(task_input)
            and receipt["stage"] == stage and receipt["unit"] == name.rsplit("-", 1)[1]
            and receipt["schema_sha256"] == digest(schema.model_json_schema()) == config["stage_schemas"][stage]
            and receipt in snapshot["live_stage_receipts"]
            and receipt["skill_sha256"] == local["skill_sha256"] == config["skills"][stage]
            and receipt["prompt_sha256"] == local["prompt_sha256"] == config["effective_prompts"][stage]
            and receipt["run_id"] == RUN_ID and receipt["config_sha256"] == config_hash
            and receipt["source_scope_sha256"] == config["source_scope_sha256"]
            and receipt["valid_items"] == len(task["items"]),
            "COMPLETED_TASK_CONFIG_OR_PROMPT_MISMATCH:" + name,
        )
        task_attestations[name] = {
            "task_file_sha256": task_file_sha,
            "task_input_sha256": receipt["task_input_sha256"],
            "persisted_items_sha256": digest(task["items"]),
            "recorded_gateway_request_ids": receipt["request_ids"],
        }
        task_request_ids.extend(receipt["request_ids"])
        stage_items[stage].extend(task["items"])
        invalid.extend(task["invalid"])
    require(invalid == snapshot["local_repair_journal"], "LOCAL_REPAIR_JOURNAL_CHANGED")
    saved_responses = read(case / "responses.json")
    require([row["stage"] for row in saved_responses] == list(stage_items), "RECORDED_STAGES_MISMATCH")
    for row, journal in zip(saved_responses, snapshot["raw_response_journal"], strict=True):
        require(
            row["run_id"] == RUN_ID and row["origin"] == "LIVE_MODEL"
            and json.loads(row["response_text"]) == stage_items[row["stage"]]
            and digest(stage_items[row["stage"]]) == row["normalized_input_sha256"]
            and all(journal[key] == value for key, value in row.items()),
            "PERSISTED_STAGE_RESPONSE_MISMATCH",
        )
    problems = []
    events = bind_discovery(
        [DiscoveryStatementV12.model_validate(row) for row in stage_items["discovery"]],
        source_tools.binding, problems,
    )
    require(not problems and len(events) == 123
            and [event.model_dump(mode="json") for event in events] == snapshot["discovery"],
            "OFFLINE_DISCOVERY_RECONSTRUCTION_MISMATCH")
    requests, by_request_id = {}, {}
    for row in audit["requests"]:
        request_path = Path(row["request_file"])
        response_path = Path(row["response_file"])
        require(request_path.parent == response_path.parent == case / "requests", "REQUEST_OUTSIDE_CASE")
        request, response = read(request_path), read(response_path)
        verify_model_document(ModelRequest, request["request"], request_path)
        verify_model_document(ModelCallResult, response, response_path)
        req_sha = digest(request["request"])
        raw_sha = sha256(response["raw_content"].encode()).hexdigest()
        require(
            request["stage"] == row["stage"] and request["unit"] == row["unit"]
            and request["config_hash"] == config_hash
            and req_sha == request["request_sha256"] == row["request_sha256"]
            and request["request"]["request_id"] == row["request_id"]
            and sha_file(request_path) == row["request_file_sha256"]
            and raw_sha == response["raw_content_sha256"] == row["response_content_sha256"]
            and response["usage"]["total_tokens"] == row["provider_total_tokens"]
            and response["invocation_id"] == row["invocation_id"] and req_sha not in requests,
            "PERSISTED_GATEWAY_ITEMS_MISMATCH",
        )
        requests[req_sha] = (request, response)
        by_request_id[row["request_id"]] = (request, response)
    require(Counter(by_request_id.keys()) == Counter(task_request_ids) and len(by_request_id) == 12
            and len(list((case / "requests").glob("*.json"))) == 24, "GATEWAY_REQUEST_COUNT_MISMATCH")
    for name, attestation in task_attestations.items():
        attestation["gateway_responses"] = []
        for request_id in attestation["recorded_gateway_request_ids"]:
            request, response = by_request_id[request_id]
            require(f"{request['stage']}-{request['unit']}" == name, f"TASK_GATEWAY_OWNER_MISMATCH:{name}")
            stage_response = next(row for row in saved_responses if row["stage"] == request["stage"])
            links = [link for link in stage_response["source_calls"] if link["request_id"] == request_id]
            require(
                len(links) == 1 and links[0]["request_sha256"] == request["request_sha256"]
                and links[0]["prompt_sha256"] == request["prompt_sha256"]
                and links[0]["raw_content_sha256"] == response["raw_content_sha256"],
                f"TASK_STAGE_RESPONSE_LINK_MISMATCH:{name}",
            )
            attestation["gateway_responses"].append({
                "request_sha256": request["request_sha256"],
                "raw_response_sha256": response["raw_content_sha256"],
            })

    require(locked_ledger.resolve() == auth.ledger_path.resolve(), "ORIGINAL_PILOT_LOCK_MISMATCH")
    require(not wal.exists() or wal.stat().st_size == 0, "ACTIVE_WAL_PREVENTS_IMMUTABLE_LEDGER_INSPECTION")
    database = sqlite3.connect(locked_ledger.as_uri() + "?mode=ro&immutable=1", uri=True)
    database.row_factory = sqlite3.Row
    try:
        require(database.execute("PRAGMA quick_check").fetchone()[0] == "ok", "LEDGER_QUICK_CHECK")
        grant_id, scope, ledger = ledger_reconciliation(database, auth, budget, sources, source_tools, ingress, config, requests)
        verify_historical_files(case, hashes)
        require(sha_file(locked_ledger) == ledger_start, "LEDGER_CHANGED_DURING_PREFLIGHT")
        require(not wal.exists() or wal.stat().st_size == 0, "WAL_CHANGED_DURING_PREFLIGHT")
    finally:
        database.close()
    ledger.update(ledger_file_sha256=ledger_start, new_gateway_requests=0)
    receipt = {
        "run_id": RUN_ID, "config_sha256": config_hash, "budget_sha256": BUDGET_SHA,
        "source_scope_sha256": config["source_scope_sha256"], "source_count": len(sources),
        "source_delivery_sha256": sha_file(delivery_path), "source_manifest_sha256": sha_file(manifest),
        "discovery_snapshot_file_sha256": checked[files["discovery_result.json"]],
        "discovery_snapshot_content_sha256": snapshot["content_sha256"],
        "authorization_file_sha256": checked[auth_path], "completed_discovery_batches": len(batches),
        "historical_index_file_sha256": INDEX_SHA,
        "historical_artifacts_checked": len(hashes),
        "tasks": task_attestations, "transition_status": snapshot["transition_analysis"],
        "ledger": ledger,
    }
    return SimpleNamespace(
        review=review, case=case, files=files, snapshot=snapshot, source_tools=source_tools,
        original=original, audit=audit, receipt=receipt, ledger_path=auth.ledger_path, manifest=manifest,
        tasks=tasks, hashes=hashes, handles=handles, config=config, scope=scope, budget=budget, authorization=auth,
        grant_id=grant_id, sources=sources, ingress=ingress, requests=by_request_id,
    )

