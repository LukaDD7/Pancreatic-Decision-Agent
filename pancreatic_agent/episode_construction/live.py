"""Live Episode adapters over the existing Agent/Harness and Model Gateway.

Source construction uses the Gateway's retrospective source scope.
"""
from __future__ import annotations

import asyncio
import dataclasses
import fcntl
import gzip
import hashlib
import json
import math
import os
import re
import sqlite3
import time
import unicodedata
from collections import Counter
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from pancreatic_agent.contracts.pdac_v21.common import InvocationContext, ModelCallResult, ModelRequest
from pancreatic_agent.sequential.model_gateway import UnifiedModelGateway, expected_cache_namespace
from pancreatic_agent.sequential.persistence import (
    EPISODE_DEVELOPMENT_BUDGET_ID, ModelInvocationUnresolved,
)
from scripts.cohort_construction.p2_checkpoint_harness.harness import Harness, HarnessConfig
from scripts.cohort_construction.p2_checkpoint_harness.agent import Agent, Budget
from scripts.cohort_construction.p2_checkpoint_harness.tools import Tool, ToolError
from scripts.cohort_construction.p2_checkpoint_harness import session as S
from scripts.cohort_construction.p2_checkpoint_harness.tokens import TokenMeter, estimate_messages
from scripts.cohort_construction.p2_auto_checkpoint.fhir_io import _deidentify_imported_sources

from .binding import SourceBinding, BindingError, assert_model_surface
from .budget import (CUMULATIVE_BUDGET_FIELDS, DEFAULT_EPISODE_BUDGET, LEGACY_STAGE_INPUT_TOKENS,
                     ORIGINAL_CASE_TOKEN_CAP, EpisodeBudget, EpisodeExecutionProfile)
from .construction_review import (
    SEMANTIC_CONSTRUCTION, TIME_SUPPORT_VALIDATION, V6_DECISION_OPPORTUNITIES, organize_sources, review_construction,
)
from .frozen_discovery import load_frozen_discovery
from .registry import RuleRegistry, StageSkills, STAGES
from .runtime import ConstructionInput, RecordedResponse, SourceRecord, canonical, digest
from .semantic import (SourceInventoryAssessment, DiscoveryStatement, DiscoveryStatementV12, DomainProjection,
    CPAdjudication, LifecycleProposal, RelationJudgment, TemporalAssessment, MaterialProposal)
from .pipeline import run_construction
from .normalization import (ConstructionInputV12Finalization, FinalizationRegistry, CPNormalizationV12,
    CPAdjudicationV12, NormalizationEvidence)
from .runtime import BoundStatement
from .semantic import Citation

SCHEMAS = dict(zip(STAGES, (SourceInventoryAssessment, DiscoveryStatement, DomainProjection,
    CPAdjudication, LifecycleProposal, RelationJudgment, TemporalAssessment, MaterialProposal)))
CASE_REQUEST_CAP = DEFAULT_EPISODE_BUDGET.case_request_cap
CASE_TOKEN_CAP = DEFAULT_EPISODE_BUDGET.case_token_cap
GLOBAL_REQUEST_CAP = DEFAULT_EPISODE_BUDGET.global_request_cap
GLOBAL_TOKEN_CAP = DEFAULT_EPISODE_BUDGET.global_token_cap
PILOT_STOP_STAGES = STAGES[1:5]
DEVELOPMENT_STAGES = ("source-preparation", *STAGES)
DEVELOPMENT_SCOPE = "MANIFEST_VERIFIED_DEIDENTIFIED_DEVELOPMENT_DELIVERY"

LIVE_SYSTEM_PROMPT=("你是PDAC回顾性Episode构建的本阶段Agent。临床判断只由你依据许可原文提出。"
            "程序分配来源与候选句柄、执行引用核验与状态持久化。各阶段职责见本次加载的Skill。"
            "禁止将候选行动当医生Q2 Reference。原文可能包含未来病程；严格回放资格独立门禁。"
            "请结束时使用final.items逐项输出，不调用record_relation（本阶段没有该工具）。")

CONSTRUCTION_SYSTEM_PROMPT = (
    "依据许可纵向病历重建患者特异的临床管理机会。区分临床事件时间、文书形成时间与研究信息截止。"
    "从完整许可原文判断何处值得独立评价。题干问当时的问题，将本次实际行动及回顾结论留在重建依据。"
    "按随请求注入的 Construction Skill 使用 final.items 提交。"
)

def save_json(path, value, *, immutable=False):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if immutable and path.exists():
        if path.read_text() != text: raise ValueError("IMMUTABLE_ARTIFACT_CHANGED:" + path.name)
        return
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w") as stream:
        stream.write(text); stream.flush(); os.fsync(stream.fileno())
    os.replace(temp, path)


def append_json(path, value):
    with Path(path).open("a") as stream:
        stream.write(canonical(value)+"\n"); stream.flush(); os.fsync(stream.fileno())


def source_exclusion_reason(row):
    """Exclude consent forms by metadata or a clear standalone document heading."""
    document_type = row.get("clinical_source_type") or row.get("type")
    document_type = document_type if isinstance(document_type, str) else ""
    title = row.get("source_title") or row.get("title")
    title = title if isinstance(title, str) else ""
    metadata = unicodedata.normalize("NFKC", f"{document_type} {title}").casefold()
    if "样本库" in metadata and any(term in metadata for term in ("同意", "知情")):
        return "UNRELATED_BIOSPECIMEN_CONSENT"
    if any(term in metadata for term in (
        "同意书", "知情同意表", "知情同意单", "知情同意汇总",
        "同意表", "同意单", "同意汇总",
    )) or ("知情同意" in metadata and "汇总" in metadata):
        return "INDEPENDENT_CONSENT_FORM"
    administrative_terms = ("行政", "伦理", "科研", "数据使用", "隐私", "授权")
    if "同意" in metadata and any(term in metadata for term in administrative_terms):
        return "UNRELATED_ADMINISTRATIVE_CONSENT"
    if any(term in metadata for term in ("授权委托书", "授权书")):
        return "UNRELATED_ADMINISTRATIVE_AUTHORIZATION"
    text = row.get("text")
    if isinstance(text, str):
        heading = next((line for line in text.splitlines() if line.strip()), "")
        heading = unicodedata.normalize("NFKC", heading).casefold()
        heading = re.sub(r"[\s\W_]+", "", heading)
        heading = re.sub(r"(?:续上页|续页)$", "", heading)
        narrative_markers = ("患者", "家属", "本人", "病程", "记录", "讨论", "查房", "拒绝", "不同意", "今日")
        if (
            len(heading) <= 40
            and heading.endswith("知情同意书")
            and not any(marker in heading for marker in narrative_markers)
        ):
            return "INDEPENDENT_CONSENT_FORM_EXPLICIT_DOCUMENT_HEADING"
    return None


def prepare_sources(path, output, *, authorization_basis, expected_alias=None):
    """Prepare the filtered research source set before Discovery.

    The bridge is a delivery-source adaptation, not a claim that an original
    hospital FHIR bundle was available. Original clocks remain unverified.
    Consent filtering uses imported metadata and inspects only an explicit first-line
    consent-form heading when generic metadata does not identify the document.
    """
    path, output = Path(path), Path(output)
    raw = path.read_bytes(); delivery = json.loads(raw)
    alias = delivery["patient_alias"]
    if expected_alias is not None and alias != expected_alias:
        raise ValueError("DELIVERY_PATIENT_ALIAS_MISMATCH")
    if alias not in {f"SCALE-{i:02}" for i in range(1,11)} or not authorization_basis:
        raise ValueError("AUTHORIZED_ALIAS_REQUIRED")
    manifest_path=path.parents[2]/"packaging/delivery_file_index.json"
    manifest=json.loads(manifest_path.read_text())
    relative=path.relative_to(path.parents[2]).as_posix()
    expected=next((f for f in manifest["files"] if f["file"]==relative),None)
    if not expected or expected["sha256"]!=hashlib.sha256(raw).hexdigest() or expected["byte_size"]!=len(raw):
        raise ValueError("DELIVERY_FILE_MANIFEST_MISMATCH")
    adapted_all, originals, hash_domains = [], {}, []
    for row in delivery["sources"]:
        delivered_sha=hashlib.sha256(row["text"].encode()).hexdigest()
        hash_domains.append({"source_id":row["key"],"source_version":row["version"],
            "upstream_claimed_sha256":row["text_sha256"],"delivered_body_sha256":delivered_sha,
            "upstream_bytes_verification":"MISSING_NOT_RECONSTRUCTED"})
        sid = canonical([row["key"], row["version"]])
        if sid in originals: raise ValueError("DELIVERY_SOURCE_IDENTITY_DUPLICATE")
        originals[sid] = row
        adapted_all.append(dict(source_id=sid, patient_uid=alias, text=row["text"],
            title="Delivered clinical source", source_sha256=delivered_sha,
            original_fields={}, provenance={"adaptation":"AUTHORIZED_ALIASED_DELIVERY"}, flags=[]))
    excluded = {
        canonical([row["key"], row["version"]]): source_exclusion_reason(row)
        for row in delivery["sources"]
        if source_exclusion_reason(row) is not None
    }
    adapted = [source for source in adapted_all if source["source_id"] not in excluded]
    from scripts.cohort_construction.p2_checkpoint_harness.stages.privacy import collect_identifier_values, deidentify_text
    metadata = {
        sid: {
            "source_channel": row.get("channel"),
            "clinical_source_type": row.get("clinical_source_type") or row.get("type"),
            "source_title": row.get("source_title") or row.get("title"),
        }
        for sid, row in originals.items()
    }
    # Share identifier detection across the delivery and metadata, keeping the
    # established body redaction and its quote coordinates independent.
    metadata_labels = [
        {"title": value}
        for fields in metadata.values() for value in fields.values()
        if isinstance(value, str) and value.strip()
    ]
    # Use the authorized delivery locally for consistent de-identification,
    # while importing only the filtered research sources into the Agent set.
    identifiers = collect_identifier_values([*adapted_all, *metadata_labels])
    bridge = {"entry":[{"resource":{"resourceType":"Patient","id":alias}}]}
    imported, deid = _deidentify_imported_sources(bridge, adapted, alias, 0)
    # The same established detector is checked again after redaction. No
    # undeidentified identity values are written in this new receipt.
    detected = collect_identifier_values(imported)
    unstable = [s["source_id"] for s in imported if deidentify_text(s["text"], detected) != s["text"]]
    if unstable: raise ValueError("DEIDENTIFICATION_NOT_IDEMPOTENT")
    safe_metadata_by_id = {
        sid: {
            name: deidentify_text(value, identifiers).strip()
            if isinstance(value, str) and value.strip() else None
            for name, value in fields.items()
        }
        for sid, fields in metadata.items()
    }
    if any(
        value and deidentify_text(value, identifiers) != value
        for fields in safe_metadata_by_id.values()
        for value in fields.values()
    ):
        raise ValueError("SOURCE_METADATA_DEIDENTIFICATION_NOT_IDEMPOTENT")
    sources = []
    for source in imported:
        sid = source["source_id"]
        safe_metadata = safe_metadata_by_id[sid]
        sources.append(SourceRecord(
            patient_id=alias, source_id=sid, source_version=originals[sid]["version"],
            text=source["text"], text_sha256=source["source_sha256"],
            authorized=True, authorization_basis=authorization_basis,
            clocks=originals[sid].get("clocks", []), file_handle=str(path), **safe_metadata,
        ))
    filter_manifest = {
        "policy_version": "research-source-filter-v2",
        "basis": ["clinical_source_type", "source_title", "explicit_first_line_document_heading"],
        "body_scanned": "FIRST_NONEMPTY_LINE_ONLY_FOR_EXPLICIT_TITLE",
        "delivery_source_count": len(delivery["sources"]),
        "research_input_source_count": len(sources),
        "excluded_source_count": len(excluded),
        "sources": [
            {
                "source_ref": hashlib.sha256(canonical([row["key"], row["version"]]).encode()).hexdigest(),
                "source_version": row["version"],
                "clinical_source_type": safe_metadata_by_id[
                    canonical([row["key"], row["version"]])
                ]["clinical_source_type"],
                "source_title": safe_metadata_by_id[
                    canonical([row["key"], row["version"]])
                ]["source_title"],
                "status": "EXCLUDED" if canonical([row["key"], row["version"]]) in excluded else "RETAINED",
                "reason": excluded.get(canonical([row["key"], row["version"]]))
                or "RETAINED_BY_METADATA_FILTER",
            }
            for row in delivery["sources"]
        ],
    }
    save_json(output / "source-filter.json", filter_manifest, immutable=True)
    receipt = {"classification":"ENGINEERING", "patient_alias":alias,
        "authorization_basis":authorization_basis, "delivery_file_sha256":hashlib.sha256(raw).hexdigest(),
        "delivery_source_count":len(delivery["sources"]),
        "research_input_source_count":len(sources),
        "source_filter_sha256":digest(filter_manifest),
        "source_coverage":"FILTERED_RESEARCH_INPUT",
        "old_projection_used_as_input":False, "deidentification":deid,
        "redaction_idempotence":"PASS", "changed_bodies":sum(s.text != originals[s.source_id]["text"] for s in sources),
        "clock_qualification":"UNVERIFIED_NO_AVAILABILITY_INFERENCE",
        "delivery_hash_domains":hash_domains,
        "new_body_manifest":source_manifest(sources)}
    save_json(output/"ingress_receipt.json",receipt,immutable=True)
    save_json(output/"sources.json",[s.model_dump(mode="json") for s in sources],immutable=True)
    return alias, sources, receipt


def source_manifest(sources):
    return [{"source_id": source.source_id, "source_version": source.source_version,
             "body_sha256": source.text_sha256} for source in sources]


def matches_prepared_sources(alias, sources, ingress, basis):
    return (bool(sources) and bool(ingress.get("delivery_file_sha256"))
            and ingress.get("patient_alias") == alias
            and ingress.get("redaction_idempotence") == "PASS"
            and ingress.get("deidentification", {}).get("resources_imported") == ingress.get(
                "research_input_source_count", ingress.get("delivery_source_count", len(sources))
            ) == len(sources)
            and ingress.get("new_body_manifest") == source_manifest(sources)
            and all(s.authorized and s.authorization_basis == basis for s in sources))


class PilotBudgetStop(RuntimeError): pass


class GatewayLedgerBudget(Budget):
    """Keep the shared Agent budget's counters; dispatch caps live in the ledger.

    A completed final response at cap must still be replayable. The ordinary
    Agent pre-loop counter cannot distinguish replay from a new supplier call.
    Every new supplier request is therefore gated by GatewayTransport instead.
    """
    def exhausted(self):
        return None


def _development_reuse_config_compatible(previous, current, *, legacy_provider_profile=None):
    previous_profile = previous.get("provider_profile")
    if previous_profile != current.get("provider_profile") and (
        legacy_provider_profile is None or previous_profile != legacy_provider_profile
    ):
        return False
    previous_cap = previous.get("budget", {}).get("max_output_tokens")
    current_cap = current.get("budget", {}).get("max_output_tokens")
    budget_fields = set()
    execution_fields = set()
    if current.get("execution_profile") == "development":
        if (previous.get("execution_mode") != current.get("execution_mode")
                or not isinstance(previous_cap, int) or current_cap < previous_cap
                or current["task_input_token_limit"] < previous.get("task_input_token_limit", 0)):
            return False
        budget_fields = set(CUMULATIVE_BUDGET_FIELDS) | {
            "max_output_tokens", "effective_request_tokens", "headroom_tokens",
        }
        execution_fields = {"execution_profile", "request_input_token_limit", "request_output_policy",
                            "task_input_token_limit", "provider_capacity", "usage_warning_thresholds",
                            "timeout_policy", "max_turns_per_agent", "max_tool_calls_per_step",
                            "agent_compaction", "inline_tool_spill"}
    elif previous_cap != current_cap:
        if not isinstance(previous_cap, int) or not isinstance(current_cap, int) or current_cap < previous_cap:
            return False
        if current.get("task_input_token_limit") != previous.get("task_input_token_limit") - (current_cap - previous_cap):
            return False
        previous = {**previous, "budget": {k: v for k, v in previous["budget"].items() if k != "max_output_tokens"}}
        current = {**current, "budget": {k: v for k, v in current["budget"].items() if k != "max_output_tokens"}}
        previous = {k: v for k, v in previous.items() if k != "task_input_token_limit"}
        current = {k: v for k, v in current.items() if k != "task_input_token_limit"}
    if budget_fields:
        previous, current = (
            {**config, "budget": {k: v for k, v in config["budget"].items() if k not in budget_fields}}
            for config in (previous, current)
        )
    task_checked = {"skills", "effective_prompts", "stage_schemas", "enable_transition_analysis"}
    provenance = {"request_contract_sources"}
    transport = {"provider_profile", "http_max_attempts", "unknown_outcome_policy", "timeout_seconds"}
    # Relaxing the step limit does not invalidate
    # previously completed and validated tasks.
    previous_steps = previous.get("max_steps_per_turn", 12)
    current_steps = current.get("max_steps_per_turn", 12)

    if current_steps is not None:
        if previous_steps is None or current_steps < previous_steps:
            return False

    ignored = (
        task_checked
        | provenance
        | transport
        | execution_fields
        | {"max_steps_per_turn"}
    )
    return {k: v for k, v in previous.items() if k not in ignored} == {
        k: v for k, v in current.items() if k not in ignored
    }


def _archived_unresolved_calls(directory, known_invocations):
    """Bind interruptions recorded in SQLite before the call journal was written."""
    database = directory / "runs.sqlite3"
    if not database.is_file():
        return []
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as ledger:
        pending = [row for row in ledger.execute(
            "SELECT invocation_id, request_sha256, status FROM model_invocations "
            "WHERE status IN ('IN_FLIGHT', 'EXTERNAL_OUTCOME_UNKNOWN') ORDER BY created_at",
        ) if row[0] not in known_invocations]
    if not pending:
        return []
    hashes = {row[1] for row in pending}
    requests = {}
    for path in (directory / "requests").glob("*.request.json*"):
        raw = path.read_bytes()
        envelope = json.loads(gzip.decompress(raw) if path.suffix == ".gz" else raw)
        key = envelope.get("request_sha256")
        if key not in hashes:
            continue
        binding = {"stage": envelope["stage"], "unit": envelope["unit"],
                   "request_id": envelope["request"]["request_id"], "request_sha256": key}
        if key != digest(envelope["request"]) or (key in requests and requests[key] != binding):
            raise ValueError("RECOVERY_UNRESOLVED_REQUEST_BINDING_INVALID")
        requests[key] = binding
    if hashes != requests.keys():
        raise ValueError("RECOVERY_UNRESOLVED_REQUEST_BINDING_MISSING")
    return [{**requests[key], "invocation_id": invocation_id, "status": status}
            for invocation_id, key, status in pending]


def _provider_cost_totals(repository, invocations):
    amounts = Counter()
    reported = missing = 0
    for invocation_id, attempts in invocations:
        for number in range(1, attempts + 1):
            directory = repository.artifacts.root / f"{invocation_id}-attempt-{number}" / "1"
            files = list(directory.glob("*.json"))
            cost = None
            if len(files) == 1:
                data = files[0].read_bytes()
                if hashlib.sha256(data).hexdigest() == files[0].stem:
                    cost = json.loads(data).get("provider_cost")
            if cost is None:
                missing += 1
                continue
            amounts[cost["currency"]] += Decimal(cost["amount"])
            reported += 1
    return {
        "status": "PARTIAL" if reported and missing else "REPORTED" if reported else "UNKNOWN",
        "amounts_by_currency": {currency: str(amount) for currency, amount in amounts.items()},
        "attempts_with_reported_cost": reported,
        "attempts_without_reported_cost": missing,
    }


def usage_totals(repository, run_id=None, *, patient_id=None, include_cost=False):
    if run_id and patient_id: raise ValueError("CHOOSE_RUN_OR_PATIENT_SCOPE")
    query=("SELECT m.invocation_id,m.http_attempt_count,m.usage_json,m.status "
           "FROM model_invocations m JOIN runs r ON r.run_id=m.run_id")
    clause,params=(" WHERE m.run_id=?",(run_id,)) if run_id else ((" WHERE r.patient_id=?",(patient_id,)) if patient_id else ("",()))
    rows=repository.connection.execute(query+clause,params).fetchall()
    usages=[json.loads(r["usage_json"]) for r in rows if r["usage_json"]]
    unknown=sum(u.get("total_tokens") is None for u in usages)
    unknown += sum(r["status"] in {"IN_FLIGHT","EXTERNAL_OUTCOME_UNKNOWN"} and not r["usage_json"] for r in rows)
    totals = {"supplier_requests":sum(r["http_attempt_count"] for r in rows),
        "reported_tokens":sum(u["total_tokens"] for u in usages if u.get("total_tokens") is not None),
        "unknown_usage_invocations":unknown,"status_counts":dict(Counter(r["status"] for r in rows))}
    if include_cost:
        totals["provider_cost"] = _provider_cost_totals(
            repository, ((r["invocation_id"], r["http_attempt_count"]) for r in rows))
    return totals


def budget_envelope(repository):
    """Quarantine an uncertain case and reserve its entire 500k token ceiling.

    This never settles unknown usage or permits another send for that patient.
    Independent patients can use only their original ceilings. The global
    ceiling still applies to the known totals plus these conservative reserves.
    """
    patients=[r[0] for r in repository.connection.execute('SELECT DISTINCT patient_id FROM runs')]
    totals={p:usage_totals(repository,patient_id=p) for p in patients}
    return {"accounted_token_envelope":sum(max(ORIGINAL_CASE_TOKEN_CAP,t['reported_tokens']) if t['unknown_usage_invocations'] else t['reported_tokens'] for t in totals.values()),
        "quarantined_patients":[p for p,t in totals.items() if t['unknown_usage_invocations']],
        "unknown_case_token_reserve":ORIGINAL_CASE_TOKEN_CAP,"usage_settled":False if any(t['unknown_usage_invocations'] for t in totals.values()) else True}


class GatewayTransport:
    """Synchronous Agent adapter; all network calls remain in UnifiedModelGateway."""
    def __init__(self, gateway, context, scope, config_hash, model, out, *, contract_prefix="EPISODE11", request_prefix="EP11",
                 limits: EpisodeBudget = DEFAULT_EPISODE_BUDGET, execution: EpisodeExecutionProfile | None = None,
                 runner: asyncio.Runner | None = None):
        self.execution = execution or EpisodeExecutionProfile.for_production(
            limits, http_max_attempts=gateway.max_attempts, adapter=gateway.adapter, model=model,
        )
        self.execution.validate_gateway(gateway, model)
        self.limits = self.execution.budget
        self.development = self.execution.development
        if self.development != (context.budget_id == EPISODE_DEVELOPMENT_BUDGET_ID):
            raise ValueError("EPISODE_EXECUTION_PROFILE_AUTHORIZATION_MISMATCH")
        self.contract_prefix, self.request_prefix = contract_prefix, request_prefix
        self.gateway,self.repository,self.context = gateway,gateway.repository,context
        self.scope,self.config_hash,self.model = scope,config_hash,model
        self.out=Path(out); self.out.mkdir(parents=True,exist_ok=True)
        self.receipts=[]; self.stage=None; self.unit=None; self.budget=None
        self.meter=TokenMeter()
        self.usage_warnings = {}
        self.last_live_prompt = None
        self._run = runner.run if runner is not None else asyncio.run

    @staticmethod
    def wire_messages(messages, tools):
        messages = [dict(message) for message in messages]
        if tools:
            messages[0]["content"] += "\nAvailable read tools (JSON tool_calls protocol):\n" + canonical(tools)
        return messages

    def complete(self, messages, tools=(), task="agent_step", purpose=None):
        # The existing Agent executes JSON tool calls. Advertise their exact
        # schemas as context rather than introducing a parallel tool loop.
        wire_messages = self.wire_messages(messages, tools)
        estimated = self.meter.measure(wire_messages)
        calibration = None
        identity = (self.stage, self.unit)
        if self.development and estimated > self.execution.request_input_tokens:
            prior = self.last_live_prompt
            if prior and prior["identity"] == identity:
                count = prior["message_count"]
                if len(wire_messages) > count and digest(wire_messages[:count]) == prior["messages_sha256"]:
                    suffix = estimate_messages(wire_messages[count:])
                    estimate_with_prefix = prior["prompt_tokens"] + suffix
                    if estimate_with_prefix <= self.execution.request_input_tokens:
                        calibration = {
                            "prior_request_sha256": prior["request_sha256"],
                            "prior_messages_sha256": prior["messages_sha256"],
                            "prior_message_count": count,
                            "prior_provider_prompt_tokens": prior["prompt_tokens"],
                            "estimated_suffix_tokens": suffix,
                            "uncalibrated_input_tokens": estimated,
                        }
                        estimated = estimate_with_prefix
            if calibration is None:
                raise PilotBudgetStop("FULL_REQUEST_CONTEXT_CAP_REQUIRES_EXPLICIT_REBATCH")
        rid=digest([self.context.run_id,self.stage,self.unit,task,wire_messages])
        request=ModelRequest.model_validate_json(canonical(dict(request_id=self.request_prefix+"-"+rid,
            messages=wire_messages, model=self.model, temperature=self.execution.temperature,
            max_output_tokens=self.execution.output_tokens_for(estimated),timeout_seconds=self.execution.timeout_seconds,
            output_contract=self.contract_prefix+"_"+self.stage.replace("-","_").upper(),response_mode="JSON_OBJECT")),strict=True)
        self.gateway.bind_source_request(request,self.context,self.scope,self.config_hash)
        req_hash=digest(request.model_dump(mode="json"))
        grant,_=self.repository.current_run_authorization(self.context.run_id)
        namespace=self.context.cache_namespace+"-"+grant
        self.repository.validate_request_use(self.context.run_id,req_hash,namespace)
        previous=self.repository.connection.execute(
            "SELECT * FROM model_invocations WHERE run_id=? AND request_sha256=? AND cache_namespace=? ORDER BY created_at DESC",
            (self.context.run_id,req_hash,namespace)).fetchone()
        artifact={"request":request.model_dump(mode="json"),"request_sha256":req_hash,
            "prompt_sha256":digest(wire_messages),"stage":self.stage,"unit":self.unit,
            "provider_profile":self.gateway.provider_profile, "config_hash":self.config_hash}
        if self.development:
            artifact["estimated_input_tokens"] = estimated
            if calibration is not None:
                artifact["context_calibration"] = calibration
        save_json(self.out/(rid+".request.json"),artifact,immutable=True)
        before=time.monotonic()
        if previous:
            if previous["status"] in {"IN_FLIGHT","EXTERNAL_OUTCOME_UNKNOWN"}:
                raise ModelInvocationUnresolved("ORIGINAL_REQUEST_UNRESOLVED_NO_REDISPATCH")
            if previous["result_json"]:
                # Terminal parse/refusal/tool outcomes also replay. SUCCESS-only
                # caching would bill the same completed request again on resume.
                result=ModelCallResult.model_validate_json(previous["result_json"],strict=True)
                result=result.model_copy(update={"cache_hit":True,"provider_invocation_occurred":False})
            else: raise PilotBudgetStop("TERMINAL_INVOCATION_WITHOUT_RESULT")
        else:
            attempt_limit = self.check_budget(wire_messages, estimated=estimated)
            options = {"attempt_limit": attempt_limit} if attempt_limit < self.gateway.max_attempts else {}
            result = self._run(self.gateway.invoke(request, self.context, **options))
        # Only actual usage from this unit can price an identical sent prefix.
        prompt_tokens = result.usage.prompt_tokens
        if (self.development and result.status == "SUCCESS" and result.provider_invocation_occurred
                and not result.cache_hit and result.usage.status == "REPORTED" and prompt_tokens):
            self.last_live_prompt = {
                "identity": identity,
                "request_sha256": req_hash,
                "messages_sha256": artifact["prompt_sha256"],
                "message_count": len(wire_messages),
                "prompt_tokens": prompt_tokens,
            }
        else:
            self.last_live_prompt = None
        receipt={"run_id":self.context.run_id,"stage":self.stage,"unit":self.unit,
            "model":self.model,"provider":"boyu","request_id":request.request_id,
            "request_sha256":req_hash,"prompt_sha256":artifact["prompt_sha256"],
            "raw_response_sha256":result.raw_content_sha256,"invocation_id":result.invocation_id,
            "status":result.status,"usage":result.usage.model_dump(mode="json"),
            "latency_seconds":time.monotonic()-before,"latency_scope":"LOCAL_REPLAY" if result.cache_hit else "GATEWAY_DISPATCH",
            "provider_invocation_occurred":result.provider_invocation_occurred,
            "cache_hit":result.cache_hit,"attempts":[a.model_dump(mode="json") for a in result.attempts],
            "error":result.error_code,"provider_cost":_provider_cost_totals(
                self.repository, [(result.invocation_id, len(result.attempts))]),
            "finish_reason": result.finish_reason}
        if self.development:
            unknown_attempts = [a.attempt for a in result.attempts if a.status == "OUTCOME_UNKNOWN"]
            receipt.update(
                unknown_outcome_attempts=unknown_attempts,
                possible_duplicate_execution_or_billing=any(n < len(result.attempts) for n in unknown_attempts),
                usage_warnings=self.observe_usage() if result.provider_invocation_occurred else [],
            )
        if not result.cache_hit:
            save_json(self.out/(rid+".result.json"),result.model_dump(mode="json"),immutable=True)
        append_json(self.out.parent/"calls.jsonl",receipt); self.receipts.append(receipt)
        if not result.provider_invocation_occurred:
            if self.budget: self.budget.spent_requests=max(0,self.budget.spent_requests-1)
            agent_receipt={**receipt,"usage":{}}
        else: agent_receipt=receipt
        if result.status=="EXTERNAL_OUTCOME_UNKNOWN":
            raise ModelInvocationUnresolved("EXTERNAL_OUTCOME_UNKNOWN_NO_REDISPATCH")
        if result.status not in {"SUCCESS","PARSE_ERROR"}:
            raise RuntimeError("GATEWAY_TERMINAL_"+result.status+":"+str(result.error_code))
        return result.raw_content,agent_receipt

    def check_budget(self,messages,*,estimated=None):
        estimated_context = self.meter.measure(messages) if estimated is None else estimated
        if estimated_context>self.execution.request_input_tokens:
            raise PilotBudgetStop("FULL_REQUEST_CONTEXT_CAP_REQUIRES_EXPLICIT_REBATCH")
        if self.development:
            return self.execution.http_max_attempts
        # Historical pilots account for uncertain usage across the old ledger.
        reservation=max(estimated_context*2, len(canonical(messages)))+self.limits.max_output_tokens
        limits_by_scope = (
            (self.context.patient_id, self.limits.case_request_cap, self.limits.case_token_cap),
            (None, self.limits.global_request_cap, self.limits.global_token_cap),
        )
        attempts = self.execution.http_max_attempts
        for patient,rcap,tcap in limits_by_scope:
            totals=usage_totals(self.repository,patient_id=patient)
            if totals["unknown_usage_invocations"] and patient: raise PilotBudgetStop("UNKNOWN_USAGE_REQUIRES_RECONCILIATION")
            if totals["supplier_requests"]>=rcap: raise PilotBudgetStop("SUPPLIER_REQUEST_CAP")
            accounted=totals["reported_tokens"] if patient else budget_envelope(self.repository)["accounted_token_envelope"]
            if accounted+reservation>tcap: raise PilotBudgetStop("TOKEN_RESERVATION_CAP")
            attempts = min(attempts, rcap - totals["supplier_requests"], (tcap - accounted) // reservation)
        return attempts

    def observe_usage(self):
        """Record each first crossing against the case and entire current ledger."""
        crossings = []
        for scope, patient in (("case", self.context.patient_id), ("global", None)):
            totals = None
            for field, metric in (("request", "supplier_requests"), ("token", "reported_tokens")):
                key = f"{scope}_{field}_cap"
                threshold = self.execution.usage_warning_thresholds[key]
                if threshold is None or key in self.usage_warnings:
                    continue
                if totals is None:
                    totals = usage_totals(self.repository, patient_id=patient)
                if totals[metric] >= threshold:
                    warning = {"scope": scope, "metric": metric, "threshold": threshold, "observed": totals[metric]}
                    self.usage_warnings[key] = warning
                    crossings.append(warning)
                    print(self.context.patient_id, "USAGE_WARNING", scope, metric, totals[metric], flush=True)
        return crossings


class SourceTools:
    def __init__(self,binding,*,limits: EpisodeBudget = DEFAULT_EPISODE_BUDGET):
        self.limits=limits
        self.binding=binding
        self.public={"S%04d"%i:h for i,h in enumerate(binding.sources,1)}
        self.reverse={v:k for k,v in self.public.items()}
        self.coverage=[]

    def source(self,h):
        if h not in self.public: raise ToolError("UNKNOWN_SOURCE_HANDLE")
        return self.binding.require(self.public[h])

    def read(self,source_handle,start=0,length=None):
        source=self.source(source_handle)
        max_read=self.limits.source_read_characters
        if length is None:length=max_read
        if start<0 or length<1 or length>max_read or start>len(source.text): raise ToolError("INVALID_SOURCE_PAGE")
        end=min(len(source.text),start+length)
        self.coverage.append({"source_handle":source_handle,"start":start,"end":end,"channel":"TOOL_READ"})
        return {"start":start,"end":end,"total_characters":len(source.text),
            "text":source.text[start:end],"next_start":end if end<len(source.text) else None,
            **self.metadata(source, source_handle)}

    @staticmethod
    def metadata(source, source_handle):
        return source.model_metadata(source_handle)

    def list_sources(self,offset=0,limit=30):
        if offset<0 or not 1<=limit<=30: raise ToolError("INVALID_DIRECTORY_PAGE")
        entries=list(self.public.items())
        rows=[{"total_characters":len(self.binding.require(internal).text),
            **self.metadata(self.binding.require(internal), h)} for h,internal in entries[offset:offset+limit]]
        return {"sources":rows,"total_sources":len(entries),"next_offset":offset+limit if offset+limit<len(entries) else None,
            "scope":"DELIVERED_SOURCE_METADATA_ONLY_NOT_FULL_BODY_OR_DOCUMENT_TYPE_CERTIFICATION"}

    def search(self,query,offset=0,limit=12):
        if not isinstance(query,str) or not query or len(query)>200 or offset<0 or limit<1 or limit>12: raise ToolError("INVALID_SEARCH")
        hits=[]
        for h,internal in self.public.items():
            source=self.binding.require(internal);pos=source.text.find(query)
            if pos>=0:
                a=max(0,pos-100);b=min(len(source.text),pos+len(query)+200)
                hits.append({**self.metadata(source, h),"start":a,"end":b,"text":source.text[a:b]})
        page=hits[offset:offset+limit]
        for h in page:self.coverage.append({"source_handle":h["source_handle"],"start":h["start"],"end":h["end"],"channel":"SEARCH_EXCERPT"})
        return {"matches":page,"total_matches":len(hits),"next_offset":offset+limit if offset+limit<len(hits) else None}

    def install(self,registry):
        registry.register(Tool(name="list_sources",description="Page the complete permitted source metadata directory. Clocks are unverified, not availability.",
            input_schema={"type":"object","additionalProperties":False,"properties":{
                "offset":{"type":"integer","minimum":0},"limit":{"type":"integer","minimum":1,"maximum":30}}},run=self.list_sources))
        registry.register(Tool(name="read_source",description="Read a permitted source by semantic handle with character paging.",
            input_schema={"type":"object","additionalProperties":False,"required":["source_handle"],"properties":{
                "source_handle":{"type":"string"},"start":{"type":"integer","minimum":0},"length":{"type":"integer","minimum":1,"maximum":self.limits.source_read_characters}}},run=self.read))
        registry.register(Tool(name="search_sources",description="Exact search across all permitted source bodies; paginated excerpts, no temporal permission inferred.",
            input_schema={"type":"object","additionalProperties":False,"required":["query"],"properties":{
                "query":{"type":"string","maxLength":200},"offset":{"type":"integer","minimum":0},"limit":{"type":"integer","minimum":1,"maximum":12}}},run=self.search))

    def batches(self,max_characters=None):
        if max_characters is None:max_characters=self.limits.discovery_batch_characters
        page_characters=self.limits.source_page_characters
        batch=[]; n=0
        for handle,internal in self.public.items():
            source=self.binding.require(internal)
            # Split long documents without dropping characters; quotes still
            # bind to the same source and cannot cross a missing page.
            for start in range(0,max(1,len(source.text)),page_characters):
                end=min(len(source.text),start+page_characters)
                item={**self.metadata(source, handle),
                    "start":start,"end":end,"total_characters":len(source.text),"text":source.text[start:end]}
                cost=len(canonical(item))
                if batch and n+cost>max_characters:yield batch;batch=[];n=0
                batch.append(item);n+=cost
        if batch:yield batch


def translate(value,mapping):
    """Only complete semantic handle values are substituted; never quote text."""
    if isinstance(value,list):return [translate(x,mapping) for x in value]
    if isinstance(value,dict):return {k:(v if k in {"quote","text","source_title","clinical_source_type","statement","description","reason","explanation","brief_rationale","other_question_label","other_question_definition","decision_question","note"} else translate(v,mapping)) for k,v in value.items()}
    if isinstance(value,str):return mapping.get(value,value)
    return value


def compact_chunks(rows,max_chars=DEFAULT_EPISODE_BUDGET.candidate_batch_characters):
    chunk=[];size=0
    for row in rows:
        n=len(canonical(row))
        if chunk and size+n>max_chars:yield chunk;chunk=[];size=0
        chunk.append(row);size+=n
    if chunk:yield chunk


def construction_task_input(events, source_tools, token_limit):
    """Use full V6 propositions when they fit, then compact without dropping clocks."""
    meter = TokenMeter()
    full = {
        "stage": "cp-construction-experiment",
        "input": {"sources": organize_sources(events, source_tools)},
    }
    if meter.measure_text(canonical(full)) <= token_limit:
        return full, "FULL_V6_SOURCE_PROPOSITIONS"

    compact = {
        "stage": "cp-construction-experiment",
        "input": {"sources": organize_sources(events, source_tools, compact=True)},
    }
    if meter.measure_text(canonical(compact)) > token_limit:
        raise ValueError("CP_CONSTRUCTION_INPUT_EXCEEDS_CONTEXT")
    return compact, "COMPACT_COMPLETE_SOURCE_CLOCKS"


@dataclasses.dataclass(frozen=True)
class EpisodePilotAuthorization:
    """Local run authorization anchored to the existing request ledger."""

    authorized_by: str
    expires_at: float
    ledger_path: Path
    delivery_sha256_by_alias: dict[str, str]
    budget_sha256: str | None = None

    def check(self, alias, sources, ingress, repository, budget):
        previous_pilot = repository.connection.execute(
            "SELECT 1 FROM runs WHERE run_id GLOB 'episode11-20261204-*' LIMIT 1"
        ).fetchone()
        budget_sha256 = digest(dataclasses.asdict(budget))
        if (
            (self.budget_sha256 != budget_sha256 if self.budget_sha256 is not None
             else budget != DEFAULT_EPISODE_BUDGET)
            or previous_pilot is None
            or not self.authorized_by.strip()
            or not math.isfinite(self.expires_at)
            or self.expires_at <= time.time()
            or repository.database.resolve() != self.ledger_path.resolve()
            or self.delivery_sha256_by_alias.get(alias) != ingress.get("delivery_file_sha256")
            or not matches_prepared_sources(alias, sources, ingress, self.authorized_by)
        ):
            raise ValueError("EP12_PILOT_AUTHORIZATION_OR_INGRESS_MISMATCH")


class LiveCase:
    def __init__(self,*,alias,sources,ingress,root,out,repository,gateway,model,resume=False,
        protocol="1.1", data_origin="HISTORICAL_REAL_CLINICAL", enable_transition_analysis=False,
        budget: EpisodeBudget | None = None,
        pilot_authorization: EpisodePilotAuthorization | None = None,
        execution: EpisodeExecutionProfile | None = None, reuse_from=None, rerun_from=None,
        runner: asyncio.Runner | None = None, retained_run_config=None):
        if protocol not in {"1.1", "1.2"}:
            raise ValueError("UNKNOWN_EPISODE_PROTOCOL")
        if execution is not None and budget is not None:
            raise ValueError("CHOOSE_ONE_EPISODE_EXECUTION_PROFILE")
        self.execution = execution or EpisodeExecutionProfile.for_production(
            budget or DEFAULT_EPISODE_BUDGET, http_max_attempts=gateway.max_attempts,
            adapter=gateway.adapter, model=model,
        )
        self.development = development = self.execution.development
        self.normalization = protocol == "1.2"
        budget = self.execution.budget
        if gateway.repository is not repository:
            raise ValueError("EPISODE_GATEWAY_LEDGER_MISMATCH")
        self.execution.validate_gateway(gateway, model)
        if development:
            offline_fixture = data_origin == "SYNTHETIC" and getattr(
                gateway.adapter, "offline_fixture", False
            )
            if not offline_fixture and not matches_prepared_sources(
                alias, sources, ingress, DEVELOPMENT_SCOPE
            ):
                raise ValueError("DEVELOPMENT_SOURCE_DELIVERY_MISMATCH")
        if not development and self.normalization and usage_totals(repository, patient_id=alias)["unknown_usage_invocations"]:
            raise ModelInvocationUnresolved("QUARANTINED_PATIENT_NO_REPLACEMENT_RUN")
        real_pilot = not development and self.normalization and data_origin != "SYNTHETIC"
        if real_pilot:
            if pilot_authorization is None:
                raise ValueError("EP12_PILOT_RUN_AUTHORIZATION_REQUIRED")
            pilot_authorization.check(alias, sources, ingress, repository, budget)
        self.data_origin, self.enable_transition_analysis = data_origin, enable_transition_analysis
        self.schemas = dict(SCHEMAS)
        if self.normalization:
            self.schemas.update({"discovery":DiscoveryStatementV12,"domain-projection":CPNormalizationV12,"cp-adjudication":CPAdjudicationV12})
        self.limits=budget
        self.task_input_token_limit=self.execution.request_input_tokens
        if (not development and not self.normalization
                and budget.effective_request_tokens == DEFAULT_EPISODE_BUDGET.effective_request_tokens):
            self.task_input_token_limit=min(self.task_input_token_limit, LEGACY_STAGE_INPUT_TOKENS)
        self.alias,self.sources,self.ingress=alias,sources,ingress
        self.root,self.out=Path(root),Path(out); self.out.mkdir(parents=True,exist_ok=True)
        self.repository,self.gateway,self.model=repository,gateway,model
        self.registry=FinalizationRegistry() if self.normalization else RuleRegistry();self.skills=StageSkills(self.registry)
        self.binding=SourceBinding(alias,sources);self.source_tools=SourceTools(self.binding,limits=budget)
        self.protocol_version=self.registry.protocol_version
        self.schema_version=self.registry.version
        self.contract_prefix="EPISODE12" if self.normalization else "EPISODE11"
        self.normalization_evidence=json.loads((self.out/"normalization_evidence.json").read_text()) if (self.out/"normalization_evidence.json").exists() else {}
        budget_id = "episode12-pilot" if real_pilot else (
            "episode12-synthetic" if self.normalization else "episode11-pilot-three-cases"
        )
        base_run_id = (budget_id if self.normalization else "episode11-20261204") + "-" + alias
        self.source_scope_hash=digest([s.model_dump(mode="json") for s in sources])
        self.configured_skills={st:self.skills.load(st)[1] for st in STAGES}
        config={"protocol":self.protocol_version,"schema":self.schema_version,"registry":self.registry.sha256,
            "skills":{st:item["skill_sha256"] for st,item in self.configured_skills.items()},
            "model":model,
            **self.execution.run_config(task_input_token_limit=self.task_input_token_limit,
                wait_for_provider_after_send=getattr(self.gateway.adapter, "wait_for_provider_after_send", False)),
            "adapter_revision":"LIVE_BINDING_3",
            "system_prompt_sha256":digest(LIVE_SYSTEM_PROMPT),
            "source_scope_sha256":self.source_scope_hash,
            "provider_profile":gateway.provider_profile,
            "unknown_outcome_policy":"QUARANTINE_PATIENT_RESERVE_FULL_ORIGINAL_CASE_TOKEN_CEILING",
            "request_contract_sources":{str(p):hashlib.sha256((self.root/p).read_bytes()).hexdigest() for p in (
                Path("pancreatic_agent/episode_construction/live.py"),
                Path("pancreatic_agent/episode_construction/budget.py"),
                Path("scripts/cohort_construction/p2_checkpoint_harness/agent.py"),
                Path("scripts/cohort_construction/p2_checkpoint_harness/session.py")) if (self.root/p).exists()},
            "stage_schemas":{st:digest(sc.model_json_schema()) for st,sc in self.schemas.items()}}
        if self.normalization:
            config.update(enable_transition_analysis=enable_transition_analysis,
                data_origin=data_origin, normalization_assets=self.registry.asset_hashes,
                scope_profile_sha256=self.registry.profile_sha256,
                effective_prompts={st:item["prompt_sha256"] for st,item in self.configured_skills.items()})
        if real_pilot:
            config.update(pilot_authorized_by=pilot_authorization.authorized_by,
                pilot_authorization_expiry=pilot_authorization.expires_at)
        if development:
            budget_id = EPISODE_DEVELOPMENT_BUDGET_ID
            base_run_id = f"{budget_id}-{alias}-{uuid4().hex}"
            config.update(
                execution_mode="INDEPENDENT_RETROSPECTIVE_DEVELOPMENT",
                data_origin=data_origin,
                unknown_outcome_policy="ONE_RETRY_WITH_POSSIBLE_DUPLICATE_EXECUTION_OR_BILLING",
                source_delivery_sha256=ingress.get("delivery_file_sha256"),
                source_filter_sha256=ingress.get("source_filter_sha256"),
            )
            dev_sources = [
                *sorted((self.root / "pancreatic_agent/episode_construction").glob("*.py")),
                *(self.root / path for path in (
                    "pancreatic_agent/sequential/model_gateway.py",
                    "pancreatic_agent/sequential/persistence.py",
                    "config/episode_provider_capabilities.json",
                    "scripts/cohort_construction/model_api.py",
                    "scripts/cohort_construction/p2_checkpoint_harness/harness.py",
                    "scripts/cohort_construction/p2_checkpoint_harness/run_episode_live.py",
                    "scripts/cohort_construction/p2_checkpoint_harness/tokens.py",
                )),
            ]
            config["request_contract_sources"].update({
                str(path.relative_to(self.root)): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in dev_sources if path.is_file()
            })
        if retained_run_config is not None:
            # The independently checked historical continuation must consume
            # the existing grant. Its current implementation is recorded in
            # the continuation receipt rather than written into that grant.
            if not real_pilot or not resume or any(
                config.get(key) != value for key, value in retained_run_config.items()
                if key != "request_contract_sources"
            ):
                raise ValueError("HISTORICAL_RUN_CONFIGURATION_MISMATCH")
            config = retained_run_config
        self.config_hash=digest(config)
        original_path=self.out/"run_config.json"
        original=json.loads(original_path.read_text()) if original_path.exists() else None
        if development and original is not None:
            raise ValueError("DEVELOPMENT_REQUIRES_NEW_EXPERIMENT_DIRECTORY")
        if original is not None and digest(original)!=self.config_hash and not resume:
            raise ValueError("CONFIG_REVISION_REQUIRES_EXPLICIT_RESUME")
        self.run_id=base_run_id
        if not development and (self.normalization or (original is not None and digest(original)!=self.config_hash)):
            self.run_id += "-cfg-"+self.config_hash[:12]
        self.rerun_from = rerun_from
        self.reuse_before = DEVELOPMENT_STAGES.index(rerun_from) if rerun_from else len(DEVELOPMENT_STAGES)
        self.reuse_from = Path(reuse_from).expanduser().resolve() if development and reuse_from else None
        if original is not None:save_json(self.out/"run_configs"/(digest(original)+".json"),original,immutable=True)
        else:save_json(original_path,config,immutable=True)
        save_json(self.out/"run_configs"/(self.config_hash+".json"),config,immutable=True)
        lineage = {
            "run_id":self.run_id,"config_sha256":self.config_hash,"source_scope_sha256":self.source_scope_hash,
        }
        if development:
            lineage.update(reuse_from=str(self.reuse_from) if self.reuse_from else None, rerun_from=rerun_from)
        else:
            lineage.update(
                parent_config_sha256=digest(original) if original is not None and digest(original)!=self.config_hash else None,
                shared_budget_patient_id=alias,
                old_completed_task_policy="REUSE_ONLY_IDENTICAL_TASK_INPUT_SCHEMA_PROMPT_SOURCES_AND_WIRE_CONFIGURATION",
            )
        save_json(self.out/"run_lineage"/(self.config_hash+".json"),lineage,immutable=True)
        repository.ensure_run(self.run_id, alias, "D_evo", max_model_requests=0 if development else budget.case_request_cap)
        ctx=InvocationContext(patient_id=alias,purpose="D_evo",condition="EPISODE_CONSTRUCTION_RETROSPECTIVE",
            repetition=0,run_id=self.run_id,budget_id=budget_id,cache_namespace="pending")
        self.context=ctx.model_copy(update={"cache_namespace":expected_cache_namespace(ctx)})
        self.scope=[{"source_handle":h,"patient_alias":alias,"body_sha256":s.text_sha256,
            "source_version":s.source_version,"deidentification_receipt_sha256":digest(ingress),
            "authorization_basis":s.authorization_basis} for h,s in self.binding.sources.items()]
        authorized_by = pilot_authorization.authorized_by if real_pilot else (
            "SYNTHETIC_OFFLINE_CONTROL" if self.normalization else "PI_USER_20261204_LIVE_EPISODE_PILOT"
        )
        expires_at = pilot_authorization.expires_at if real_pilot else time.time() + 7 * 86400
        if development:
            authorized_by = DEVELOPMENT_SCOPE if data_origin == "HISTORICAL_REAL_CLINICAL" else "SYNTHETIC_OFFLINE_CONTROL"
            expires_at = None
        gateway.start_source_construction(self.context,self.scope,model,
            [self.contract_prefix+"_"+s.replace("-","_").upper() for s in STAGES],self.config_hash,
            resume=resume and repository.has_run_authorization(self.run_id),authorized_by=authorized_by,expires_at=expires_at)
        self.transport=GatewayTransport(gateway,self.context,self.scope,self.config_hash,model,self.out/"requests",contract_prefix=self.contract_prefix,
            request_prefix="EP12" if self.normalization else "EP11",execution=self.execution,runner=runner)
        harness_config=HarnessConfig(context_window=budget.effective_request_tokens,
            output_reservation=1 if development else budget.max_output_tokens,
            headroom_tokens=budget.headroom_tokens,max_requests=budget.case_request_cap,max_total_tokens=budget.case_token_cap,
            max_steps_per_turn=self.execution.max_steps_per_turn,max_inline_tool_tokens=budget.max_inline_tool_tokens,
            max_turns=self.execution.max_turns_per_agent)
        self.harness=Harness(case_id=alias,run_dir=self.out/"harness",cache_dir=self.out/"unused-cache",
            transport=self.transport,config=harness_config,skills_dirs=[self.registry.skills_root])
        self.harness.case_budget=GatewayLedgerBudget(**dataclasses.asdict(self.harness.case_budget))
        self.transport.budget=self.harness.case_budget
        self.responses=[];self.stage_receipts=[];self.invalid=[]
        self.handles=dict(self.source_tools.reverse)
        self.result=None
        self.reuse_config = None
        self.reuse_responses = {}
        self.reused_calls = {}
        self.reuse_unresolved = set()
        if self.reuse_from:
            try:
                previous = json.loads((self.reuse_from / "run_config.json").read_text())
                if (previous.get("source_scope_sha256") != self.source_scope_hash
                        or previous.get("model") != self.model):
                    raise ValueError("Source or model changed")
            except (OSError, ValueError, AttributeError, TypeError):
                print("Reuse skipped (incompatible configuration or missing completed stages).", flush=True)
            else:
                unresolved = []
                quarantine_path = self.reuse_from / "recovery_quarantine.json"
                if quarantine_path.is_file():
                    quarantine = json.loads(quarantine_path.read_text())
                    if quarantine.get("format") != "EPISODE_RECOVERY_QUARANTINE_V1":
                        raise ValueError("Unknown recovery quarantine format")
                    unresolved.extend(quarantine["invocations"])
                calls_path = self.reuse_from / "calls.jsonl"
                if calls_path.is_file():
                    unresolved.extend(
                        call for line in calls_path.read_text().splitlines()
                        for call in [json.loads(line)]
                        if call.get("status") in {"IN_FLIGHT", "EXTERNAL_OUTCOME_UNKNOWN"}
                    )
                by_invocation = {}
                for call in unresolved:
                    previous_call = by_invocation.get(call["invocation_id"])
                    if previous_call is not None and canonical(previous_call) != canonical(call):
                        raise ValueError("Ambiguous recovery quarantine")
                    by_invocation[call["invocation_id"]] = call
                unresolved = [*by_invocation.values(), *_archived_unresolved_calls(self.reuse_from, by_invocation)]
                self.reuse_unresolved = {(call["stage"], call["unit"]) for call in unresolved}
                if unresolved:
                    save_json(self.out / "recovery_quarantine.json", {
                        "format": "EPISODE_RECOVERY_QUARANTINE_V1",
                        "source_experiment": str(self.reuse_from), "invocations": unresolved,
                    })
                if _development_reuse_config_compatible(
                    previous, config, legacy_provider_profile=gateway.legacy_development_provider_profile,
                ):
                    responses_path = self.reuse_from / "responses.json"
                    values = json.loads(responses_path.read_text()) if responses_path.is_file() else []
                    self.reuse_responses = {row.stage: row for row in map(RecordedResponse.model_validate, values)}
                    self.reuse_config = digest(previous)
                else:
                    print("Reuse skipped (incompatible configuration).", flush=True)

    def usage(self, *, include_cost=False):
        if self.development:
            usage = usage_totals(self.repository, self.run_id, include_cost=include_cost)
            return {**usage, "usage_warnings": list(self.transport.usage_warnings.values())}
        return usage_totals(self.repository, patient_id=self.alias, include_cost=include_cost)

    def rebuild(self):
        extra={"normalization_evidence":self.normalization_evidence,
            "enable_transition_analysis":self.enable_transition_analysis} if self.normalization else {}
        inp=(ConstructionInputV12Finalization if self.normalization else ConstructionInput)(
            **extra,patient_alias=self.alias,data_origin=self.data_origin,sources=self.sources,
            responses=self.responses,input_provenance=[{"live_run_id":self.run_id,"ingress_receipt_sha256":digest(self.ingress),
                "time_exposure":"RETROSPECTIVE_FULL_COURSE_NOT_AS_OF"}])
        self.result=run_construction(inp,registry=self.registry,skills=self.skills)
        self.handles=dict(self.source_tools.reverse)
        for i,e in enumerate(self.result["discovery"],1):self.handles[e["candidate_handle"]]="E%04d"%i
        for i,c in enumerate(self.result["opportunities"],1):self.handles[c["candidate_handle"]]="C%04d"%i
        return self.result

    def _standalone_task_calls(self, receipt, stage, unit):
        request_ids = set(receipt["request_ids"])
        if not request_ids:
            raise ValueError("Completed task has no source requests")
        origin = receipt.get("reused_from")
        source_root = Path(origin["experiment"]) if origin else self.reuse_from
        origin_run_id = origin["run_id"] if origin else receipt["run_id"]
        origin_config = json.loads((source_root / "run_config.json").read_text())
        origin_config_hash = digest(origin_config)
        origin_lineage = json.loads((source_root / "run_lineage" / (origin_config_hash + ".json")).read_text())
        if origin_lineage["run_id"] != origin_run_id or origin_lineage["config_sha256"] != origin_config_hash:
            raise ValueError("Original task producer lineage is incompatible")
        ledger = [json.loads(line) for line in (source_root / "calls.jsonl").read_text().splitlines()]
        selected = [call for call in ledger if call.get("request_id") in request_ids]
        if len(selected) != len(request_ids):
            raise ValueError("Task request ledger is incomplete or ambiguous")
        calls = {}
        for call in selected:
            request_id = call["request_id"]
            if (
                call.get("run_id") != origin_run_id
                or call.get("stage") != stage or call.get("unit") != unit
                or call.get("status") not in {"SUCCESS", "PARSE_ERROR"}
                or call.get("model") != self.model
            ):
                raise ValueError("Task source call is unresolved or outside the recovered task")
            matches = []
            for path in (source_root / "requests").glob("*.request.json"):
                request = json.loads(path.read_text())
                if request["request"].get("request_id") == request_id:
                    matches.append((path, request))
            if len(matches) != 1:
                raise ValueError("Task request reference is missing or ambiguous")
            request_path, request = matches[0]
            result_path = request_path.with_name(request_path.name.replace(".request.json", ".result.json"))
            result = json.loads(result_path.read_text())
            model_request = ModelRequest.model_validate_json(canonical(request["request"]), strict=True)
            model_result = ModelCallResult.model_validate_json(canonical(result), strict=True)
            request_hash = digest(model_request.model_dump(mode="json"))
            raw = model_result.raw_content
            if (
                request.get("stage") != stage or request.get("unit") != unit
                or request.get("provider_profile") != origin_config.get("provider_profile")
                or request.get("provider_profile") not in {
                    self.gateway.provider_profile, self.gateway.legacy_development_provider_profile,
                }
                or request.get("config_hash") != origin_config_hash
                or request.get("request_sha256") != request_hash
                or call.get("request_sha256") != request_hash or model_result.request_sha256 != request_hash
                or request.get("prompt_sha256") != digest([m.model_dump(mode="json", exclude_none=True) for m in model_request.messages])
                or call.get("prompt_sha256") != request["prompt_sha256"]
                or model_result.request_id != request_id or model_result.invocation_id != call.get("invocation_id")
                or model_result.status != call["status"]
                or model_result.usage.model_dump(mode="json") != call.get("usage")
                or [a.model_dump(mode="json") for a in model_result.attempts] != call.get("attempts")
                or model_result.raw_content_sha256 != call.get("raw_response_sha256")
                or (raw is not None and hashlib.sha256(raw.encode("utf-8")).hexdigest() != model_result.raw_content_sha256)
            ):
                raise ValueError("Task request/response integrity check failed")
            calls[request_id] = {**call, "request_file": str(request_path), "result_file": str(result_path)}
        return calls

    def _reuse_task(self, stage, unit, task_path, key, local, schema):
        """Reuse a validated task, with strict standalone recovery if its stage was interrupted."""
        response = self.reuse_responses.get(stage)
        stage_index = DEVELOPMENT_STAGES.index(stage)
        if stage_index > self.reuse_before or (response is not None and stage_index == self.reuse_before):
            return None
        try:
            previous = json.loads((self.reuse_from / "tasks" / task_path.name).read_text())
            receipt = previous["receipt"]
            items = previous["items"]
            if response is not None and (
                response.origin != "LIVE_MODEL"
                or response.representation != "ADAPTER_NORMALIZED_STAGE_ITEMS"
                or receipt["run_id"] != response.run_id
            ):
                raise ValueError("Task stage response is incompatible")
            if response is None:
                lineage = json.loads((self.reuse_from / "run_lineage" / (receipt["config_sha256"] + ".json")).read_text())
                if (
                    lineage["run_id"] != receipt["run_id"]
                    or lineage["config_sha256"] != receipt["config_sha256"]
                    or lineage["source_scope_sha256"] != self.source_scope_hash
                ):
                    raise ValueError("Standalone task lineage is incompatible")
            if (
                receipt["config_sha256"] != self.reuse_config
                or receipt["source_scope_sha256"] != self.source_scope_hash
                or receipt["stage"] != stage or receipt["unit"] != unit
                or receipt.get("stop") != "answered"
                or receipt["task_input_sha256"] != key or previous["task_input_sha256"] != key
                or receipt["schema_sha256"] != digest(schema.model_json_schema())
                or any(receipt.get(k) != local[k] for k in ("skill_sha256", "prompt_sha256"))
                or not isinstance(items, list) or receipt["items_sha256"] != digest(items)
                or (stage == "source-inventory" and len(items) != 1)
            ):
                raise ValueError("Task inputs or output changed")
            request_ids = set(receipt["request_ids"])
            if response is None:
                calls = self._standalone_task_calls(receipt, stage, unit)
            else:
                calls = {
                    call["request_id"]: {**call, **{
                        key: str(self.reuse_from / call[key]) for key in ("request_file", "result_file")
                    }}
                    for call in response.source_calls if call["request_id"] in request_ids
                }
            if not request_ids or calls.keys() != request_ids or any(
                not Path(call[key]).is_file()
                for call in calls.values() for key in ("request_file", "result_file")
            ):
                raise ValueError("Request or result reference unavailable")
            invalid = previous["invalid"]
            if not isinstance(invalid, list):
                raise ValueError("Invalid task rejection journal")
            evidence = previous.get("normalization_evidence", {})
            catalog = None
            if self.normalization and stage == "domain-projection":
                if not evidence.keys() <= self.task_parent_handles:
                    raise ValueError("Normalization evidence outside this task")
                catalog = NormalizationEvidence(
                    self.normalization_catalog.events.values(), self.binding,
                    {**self.normalization_evidence, **evidence},
                )
            elif evidence:
                raise ValueError("Unexpected Normalization evidence")
            for row in items:
                schema.model_validate(row)
                if catalog is not None:
                    if row["candidate_handle"] not in self.task_parent_handles:
                        raise ValueError("Normalization parent outside this task")
                    catalog.validate(row)
                else:
                    self.validate_item(stage, row)
        except (OSError, KeyError, ValueError, AttributeError, TypeError):
            print(self.alias, stage, unit, "reuse skipped (incompatible task)", flush=True)
            return None

        if evidence:
            self.normalization_catalog = catalog
            self.normalization_evidence.update(evidence)
            save_json(self.out / "normalization_evidence.json", self.normalization_evidence)
        self.reused_calls.update(calls)
        original_producer = receipt.get("reused_from") or {
            "run_id": response.run_id if response is not None else receipt["run_id"],
            "experiment": str(self.reuse_from),
        }
        receipt = {
            **receipt, "run_id": self.run_id, "config_sha256": self.config_hash,
            "loaded": False, "injected": False, "request_after_load": False,
            "observed_use": "REUSED_COMPLETED_TASK",
            "reused_from": original_producer,
        }
        self.stage_receipts.append(receipt)
        self.invalid.extend(invalid)
        save_json(task_path, {**previous, "receipt": receipt}, immutable=True)
        print(self.alias, stage, unit, "reused", flush=True)
        return items

    def task(self,stage,unit,payload):
        """Rebuild interrupted sessions deterministically; replay exact completed requests."""
        directory=self.out/"tasks";directory.mkdir(exist_ok=True)
        task_path=directory/(stage+"-"+unit+".json")
        schema=self.schemas[stage]
        skill_body,local=self.skills.load(stage)
        prompt_keys=("skill_sha256","prompt_sha256")
        if any(local[k]!=self.configured_skills[stage][k] for k in prompt_keys):
            raise ValueError("TASK_SKILL_CHANGED_SINCE_RUN_CONFIGURATION")
        if stage == "domain-projection" and self.normalization:
            self.task_parent_handles={e["candidate_handle"] for e in payload["events"]}
            self.normalization_catalog=NormalizationEvidence(
                [BoundStatement.model_validate(e) for e in self.result["discovery"]],
                self.binding, self.normalization_evidence)
        elif stage == "cp-adjudication":
            self.task_parent_handles={c["candidate_handle"] for c in payload["candidates"]}
        public_payload=translate(payload,self.handles); assert_model_surface(public_payload)
        task_input={"stage":stage,"input":public_payload,"item_schema":schema.model_json_schema(),
            "clinical_reference":self.registry.model_rules() if stage in {"domain-projection","cp-adjudication"} else None}
        if stage == "cp-adjudication":
            task_input["task_scope"]={
                "target_candidate_handles":[self.handles[c["candidate_handle"]] for c in payload["candidates"]],
                "directory_role":"REFERENCE_ONLY_DO_NOT_ADJUDICATE",
                "instruction":"仅裁决target_candidate_handles；all_candidate_directory仅用于跨批次比较，不得为目录中的其他候选输出item。",
            }
        if TokenMeter().measure_text(canonical(task_input))>self.task_input_token_limit:
            raise PilotBudgetStop("STAGE_CONTEXT_CAP_REQUIRES_EXPLICIT_REBATCH")
        key=digest(task_input)
        if task_path.exists():
            value=json.loads(task_path.read_text())
            if value["task_input_sha256"]!=key:raise ValueError("TASK_INPUT_CHANGED_ON_RESUME")
            if value["receipt"].get("schema_sha256")!=digest(schema.model_json_schema()):
                raise ValueError("COMPLETED_TASK_SCHEMA_CHANGED_REQUIRES_EXPLICIT_MIGRATION")
            receipt=dict(value["receipt"])
            if any(receipt.get(k)!=local[k] for k in prompt_keys):
                raise ValueError("COMPLETED_TASK_SKILL_CHANGED_USE_NEW_EXPERIMENT_OUTPUT")
            if receipt.get("source_scope_sha256")!=self.source_scope_hash:
                raise ValueError("COMPLETED_TASK_SOURCE_PROJECTION_CHANGED")
            if receipt.get("config_sha256")!=self.config_hash or receipt.get("run_id")!=self.run_id:
                raise ValueError("COMPLETED_TASK_WIRE_CONFIGURATION_CHANGED")
            self.stage_receipts.append(receipt)
            self.invalid.extend(value.get("invalid",[]))
            return value["items"]
        if self.reuse_from and self.reuse_config is not None:
            reused = self._reuse_task(stage, unit, task_path, key, local, schema)
            if reused is not None:
                return reused
        if (stage, unit) in self.reuse_unresolved:
            raise ModelInvocationUnresolved("SOURCE_TASK_EXTERNAL_OUTCOME_UNKNOWN_NO_REDISPATCH")
        self.transport.stage,self.transport.unit=stage,unit
        actual=self.usage()
        self.harness.case_budget.spent_requests=actual["supplier_requests"]
        self.harness.case_budget.spent_tokens=actual["reported_tokens"]
        name=stage+"-"+unit
        attempt=1
        while (self.out/"harness/sessions"/(name+"-replay-"+str(attempt)+".jsonl")).exists():attempt+=1
        session=self.harness.session_for(name+"-replay-"+str(attempt))
        registry=self.harness.new_registry(session=session, max_batch=self.execution.max_tool_calls_per_step)
        # All live readers have small deterministic pages. Avoid randomized spill
        # handles when reconstructing a completed tool step after interruption.
        registry.spill=None
        self.source_tools.install(registry)
        if stage == "domain-projection" and self.normalization:
            # Binding allocates evidence handles and persists their journal.
            # Preserve emitted order and identical tool feedback on replay.
            registry.parallel_reads=1
            registry.register(Tool(name="bind_candidate_quote",
                description="Bind an exact quote within this candidate's supplied evidence. Returns a permitted evidence_ref; never classifies or splits.",
                input_schema={"type":"object","additionalProperties":False,
                    "required":["candidate_handle","source_handle","quote"],
                    "properties":{"candidate_handle":{"type":"string"},"source_handle":{"type":"string"},
                        "quote":{"type":"string","minLength":1},"occurrence":{"type":"integer","minimum":1}}},
                run=self.bind_candidate_quote))
        agent=self.harness.agent(registry=registry,system_prompt=LIVE_SYSTEM_PROMPT,session=session)
        agent.compaction=None  # bounded task batches; no implicit summary request
        skill=self.harness.skills.load(self.registry.skill_prefix+stage)
        skill.body=skill_body
        injected="[skill: %s]\n\n%s"%(skill.name,skill.body)
        session.append(S.SKILL_LOAD,{"name":skill.name,"text":injected})
        first=len(self.transport.receipts)
        turn=agent.act(canonical(task_input))
        items=turn.final.get("items")
        if not turn.ok or not isinstance(items,list):
            save_json(directory/(stage+"-"+unit+".partial.json"),{"stop":turn.stop,"final":turn.final,"text":turn.text,"task_input_sha256":key})
            raise RuntimeError("STAGE_NOT_COMPLETE:"+stage+":"+turn.stop)
        if stage == "source-inventory" and len(items) != 1:
            # This is a container contract, never a minimum clinical-event count.
            # Preserve the original final; do not mark an empty inventory complete.
            save_json(directory/(stage+"-"+unit+".partial.json"),{
                "stop":"INVENTORY_ASSESSMENT_CARDINALITY_REQUIRES_REPAIR",
                "final":turn.final,"task_input_sha256":key})
            raise RuntimeError("INVENTORY_ASSESSMENT_CARDINALITY_REQUIRES_REPAIR")
        bound=[];invalid=[];reverse={v:k for k,v in self.handles.items()}
        for index,row in enumerate(items):
            try:
                model=schema.model_validate(row)
                normalized=translate(model.model_dump(mode="json",exclude_unset=stage=="cp-adjudication"),reverse)
                self.validate_item(stage,normalized)
                if self.normalization and stage == "domain-projection" and any(
                    r["candidate_handle"] == normalized["candidate_handle"] for r in bound):
                    raise ValueError("DUPLICATE_NORMALIZATION_PARENT")
                bound.append(normalized)
            except (ValueError,ValidationError) as exc:
                invalid.append({"stage":stage,"unit":unit,"index":index,"raw":row,"code":str(exc)})
        if self.normalization and stage == "domain-projection":
            returned={r["candidate_handle"] for r in bound}
            for h in sorted(self.task_parent_handles - returned):
                public=self.handles[h]
                if not any(r["raw"].get("candidate_handle")==public for r in invalid if isinstance(r.get("raw"),dict)):
                    invalid.append({"stage":stage,"unit":unit,"raw":{"candidate_handle":public},"code":"MISSING_NORMALIZATION_PARENT"})
        # Local repair only: valid siblings remain untouched. One explicit
        # corrective turn; raw rejected candidates remain in the permanent log.
        if invalid:
            repair=agent.act(canonical({"repair_only":invalid,"item_schema":schema.model_json_schema(),
                "instruction":"仅修复以上失败条目的结构/逐字引文；不重生成合法同级输出；语义不足保留UNRESOLVED。返回final.items。"}))
            if repair.ok and isinstance(repair.final.get("items"),list):
                for row in repair.final["items"]:
                    try:
                        normalized=translate(schema.model_validate(row).model_dump(mode="json",exclude_unset=stage=="cp-adjudication"),reverse)
                        self.validate_item(stage,normalized)
                        identity_field={"cp-adjudication":"candidate_handle",
                            "episode-lifecycle":"candidate_handle","temporal-eligibility":"candidate_handle",
                            "research-material-projection":"candidate_handle",
                            **({"domain-projection":"candidate_handle"} if self.normalization else {})}.get(stage)
                        if identity_field and any(r.get(identity_field)==normalized.get(identity_field) for r in bound):
                            raise ValueError("REPAIR_CANNOT_REPLACE_VALID_SIBLING")
                        if identity_field:
                            allowed={r["raw"].get(identity_field) for r in invalid if isinstance(r.get("raw"),dict)}
                            if row.get(identity_field) not in allowed:raise ValueError("REPAIR_TARGET_OUTSIDE_REJECTED_ITEMS")
                        if stage=="domain-projection" and not self.normalization:
                            fields=("event_handle","opportunity_type","decision_question")
                            target=tuple(row.get(k) for k in fields)
                            allowed={tuple(r["raw"].get(k) for k in fields) for r in invalid if isinstance(r.get("raw"),dict)}
                            if target not in allowed:raise ValueError("REPAIR_TARGET_OUTSIDE_REJECTED_ITEMS")
                        if stage=="transition":
                            fields=("from_handle","to_handle","relation_type")
                            target=tuple(row.get(k) for k in fields)
                            allowed={tuple(r["raw"].get(k) for k in fields) for r in invalid if isinstance(r.get("raw"),dict)}
                            if target not in allowed:raise ValueError("REPAIR_TARGET_OUTSIDE_REJECTED_ITEMS")
                        if stage=="discovery":
                            permitted={
                                citation.get("source_handle")
                                for rejected in invalid
                                if isinstance(rejected.get("raw"), dict)
                                and isinstance(rejected["raw"].get("citations"), list)
                                for citation in rejected["raw"]["citations"]
                                if isinstance(citation, dict)
                            }
                            if any(c.get("source_handle") not in permitted for c in row.get("citations",[])):
                                raise ValueError("REPAIR_SOURCE_OUTSIDE_REJECTED_ITEMS")
                        bound.append(normalized)
                    except (ValueError,ValidationError) as exc:
                        invalid.append({"stage":stage,"unit":unit,"repair_raw":row,"code":str(exc)})
        request_receipts=self.transport.receipts[first:]
        if stage == "source-inventory" and len(bound) != 1:
            save_json(directory/(stage+"-"+unit+".partial.json"),{
                "stop":"INVENTORY_ASSESSMENT_INVALID_AFTER_LOCAL_REPAIR",
                "final":turn.final,"invalid":invalid,"task_input_sha256":key})
            raise RuntimeError("INVENTORY_ASSESSMENT_INVALID_AFTER_LOCAL_REPAIR")
        requests=[json.loads(p.read_text()) for p in (self.out/"requests").glob("*.request.json")
            if json.loads(p.read_text()).get("stage")==stage and json.loads(p.read_text()).get("unit")==unit]
        after=any(injected in m["content"] for p in requests for m in p["request"]["messages"] if m.get("content"))
        receipt={**local,"unit":unit,"catalog_present":skill.name in self.harness.skills.names(),
            "loaded":after,"injected":True,"injected_content_sha256":hashlib.sha256(injected.encode()).hexdigest(),
            "injected_body_sha256":hashlib.sha256(skill.body.encode()).hexdigest(),"request_after_load":after,
            "request_ids":[r["request_id"] for r in request_receipts],
            "observed_use":"OUTPUT_SCHEMA_COMPLIANCE" if bound else "REQUEST_INJECTION_ONLY_NO_BOUND_ITEMS",
            "skill_causal_use_proven":False,"valid_items":len(bound),"rejected_original_items":len(invalid),
            "task_input_sha256":key,"note":turn.final.get("note"),"stop":turn.stop,
            "schema_version":self.schema_version,"schema_sha256":digest(schema.model_json_schema()),
            "run_id":self.run_id,"config_sha256":self.config_hash,"source_scope_sha256":self.source_scope_hash,
            "input_scope":"SUMMARY_WITH_PERMITTED_SOURCE_TOOLS" if stage!="discovery" else "CURRENT_EXACT_SOURCE_PAGES_ONLY"}
        self.stage_receipts.append(receipt);self.invalid.extend(invalid)
        task_result = {"task_input_sha256":key,"items":bound,"invalid":invalid,"receipt":receipt}
        if self.development:
            receipt["items_sha256"] = digest(bound)
            if self.normalization and stage == "domain-projection":
                task_result["normalization_evidence"] = {
                    parent: self.normalization_evidence[parent]
                    for parent in sorted(self.task_parent_handles)
                    if parent in self.normalization_evidence
                }
        save_json(task_path, task_result, immutable=True)
        return bound

    def bind_candidate_quote(self,candidate_handle,source_handle,quote,occurrence=None):
        reverse={v:k for k,v in self.handles.items()}
        parent=reverse.get(candidate_handle)
        if parent not in self.task_parent_handles:
            raise ToolError("NORMALIZATION_PARENT_OUTSIDE_CURRENT_REQUEST")
        citation=Citation(source_handle=reverse.get(source_handle,source_handle),quote=quote,occurrence=occurrence)
        try:
            ref=self.normalization_catalog.add(parent,citation)
        except BindingError as exc:
            raise ToolError(str(exc)) from exc
        rows=self.normalization_evidence.setdefault(parent,[])
        value=citation.model_dump(mode="json")
        if value not in rows:
            rows.append(value)
            save_json(self.out/"normalization_evidence.json",self.normalization_evidence)
            append_json(self.out/"normalization_evidence_journal.jsonl",{"parent":parent,"citation":value,"evidence_ref":ref})
        return {"candidate_handle":candidate_handle,"evidence_ref":ref,"quote":quote}

    def validate_item(self,stage,row):
        def citations(value):
            if isinstance(value,dict):
                if {"source_handle","quote"}<=value.keys():
                    from .semantic import Citation
                    self.binding.bind(Citation.model_validate(value))
                else:
                    for v in value.values():citations(v)
            elif isinstance(value,list):
                for v in value:citations(v)
        citations(row)
        if stage=="domain-projection" and not self.normalization and row["event_handle"] not in {e["candidate_handle"] for e in self.result["discovery"]}:
            raise BindingError("UNKNOWN_EVENT_HANDLE")
        if stage=="domain-projection" and self.normalization:
            if row["candidate_handle"] not in self.task_parent_handles:
                raise BindingError("NORMALIZATION_PARENT_OUTSIDE_CURRENT_REQUEST")
            self.normalization_catalog.validate(row)
        if stage in {"cp-adjudication","temporal-eligibility","research-material-projection"} and row["candidate_handle"] not in {c["candidate_handle"] for c in self.result["opportunities"]}:
            raise BindingError("UNKNOWN_CANDIDATE_HANDLE")
        if stage == "cp-adjudication" and row["candidate_handle"] not in self.task_parent_handles:
            raise BindingError("CP_ADJUDICATION_CANDIDATE_OUTSIDE_CURRENT_REQUEST")
        if stage=="research-material-projection":
            for h in row["proposed_source_handles"]:self.binding.require(h)

    def record(self,stage,items):
        receipts=[r for r in self.stage_receipts if r["stage"]==stage]
        request_ids={i for r in receipts for i in r.get("request_ids",[])}
        calls=[self.reused_calls[request_id] for request_id in sorted(request_ids & self.reused_calls.keys())]
        for path in sorted((self.out/"requests").glob("*.request.json")):
            request=json.loads(path.read_text())
            if request["request"]["request_id"] not in request_ids:continue
            result_path=path.with_name(path.name.replace(".request.json",".result.json"))
            result=json.loads(result_path.read_text()) if result_path.exists() else {}
            calls.append({"request_id":request["request"]["request_id"],"request_sha256":request["request_sha256"],
                "prompt_sha256":request["prompt_sha256"],"raw_content_sha256":result.get("raw_content_sha256"),
                "request_file":str(path.relative_to(self.out)),"result_file":str(result_path.relative_to(self.out))})
        self.responses.append(RecordedResponse(stage=stage,response_text=canonical(items),origin="LIVE_MODEL",model=self.model,
            representation="ADAPTER_NORMALIZED_STAGE_ITEMS",source_calls=calls,normalized_input_sha256=digest(items),
            prompt_sha256=calls[0]["prompt_sha256"] if len(calls)==1 else "MULTIPLE_SEE_SOURCE_CALLS" if calls else "NO_REQUEST_EMPTY_STAGE",
            run_id=self.run_id))
        self.rebuild()
        save_json(self.out/"responses.json",[r.model_dump(mode="json") for r in self.responses])

    def _construction_agent(self, task_input, skill_body, *, system_prompt=CONSTRUCTION_SYSTEM_PROMPT):
        if task_input is not None and TokenMeter().measure_text(canonical(task_input)) > self.task_input_token_limit:
            raise ValueError("CP_CONSTRUCTION_INPUT_EXCEEDS_CONTEXT")

        # Reuse the existing authorized Gateway and Agent runtime.
        self.transport.stage = "cp-adjudication"
        self.transport.unit = "construction-experiment"

        actual = self.usage()
        self.harness.case_budget.spent_requests = actual["supplier_requests"]
        self.harness.case_budget.spent_tokens = actual["reported_tokens"]

        session = self.harness.session_for(
            "cp-construction-experiment"
        )

        registry = self.harness.new_registry(session=session, max_batch=self.execution.max_tool_calls_per_step)
        registry.spill = None
        self.source_tools.install(registry)

        agent = Agent(
            session=session,
            transport=self.transport,
            tools=registry,
            skills=None,
            compaction=None,
            meter=self.harness.meter,
            budget=self.harness.case_budget,
            system_prompt=system_prompt,
        )

        session.append(
            S.SKILL_LOAD,
            {
                "name": "cp-construction-experiment",
                "text": "[skill: cp-construction-experiment]\n\n" + skill_body,
            },
        )
        return agent

    def run_semantic_construction(self, *, events=None, historical=None, original_issues=None,
                                  review_targets=None, review_sources=None, input_order="organized",
                                  discovery_only=False, incremental_repair=False, max_repairs=2):
        if not self.development or not self.normalization:
            raise ValueError("SEMANTIC_CONSTRUCTION_DEVELOPMENT_SCOPE_REQUIRED")
        if input_order not in {"original", "organized"}:
            raise ValueError("UNKNOWN_CONSTRUCTION_INPUT_ORDER")
        if events is None:
            events = translate(self.result["model_inputs"]["domain-projection"]["events"], self.handles)
        if input_order == "organized":
            task_input, input_representation = construction_task_input(
                events, self.source_tools, self.task_input_token_limit,
            )
        else:
            task_input = {"stage": "cp-construction-experiment", "input": {"clinical_events": events}}
            input_representation = "ORIGINAL_DISCOVERY_EVENTS"
            if TokenMeter().measure_text(canonical(task_input)) > self.task_input_token_limit:
                raise ValueError("CP_CONSTRUCTION_INPUT_EXCEEDS_CONTEXT")
        if incremental_repair and (historical is None or not review_targets or not original_issues):
            raise ValueError("V6_REPAIR_REQUIRES_EXPLICIT_CANDIDATES_AND_ISSUES")
        incremental_v6 = historical is None or incremental_repair
        revision = {"skill_revision": V6_DECISION_OPPORTUNITIES} if incremental_v6 else {}
        skill_path = self.registry.skill_overrides / "cp-adjudication" / "SEMANTIC_RECONSTRUCTION.md"
        skill_body = skill_path.read_text(encoding="utf-8")

        def write(name, value):
            save_json(self.out / f"{name}.json", value)

        write("cp-construction-input", {
            **revision,
            "input": task_input, "validation_events": events,
            "validation_events_sha256": digest(events),
            "skill": skill_body, "skill_sha256": digest(skill_body),
            "model": self.model, "input_order": input_order,
            "input_representation": input_representation,
            "discovery_sha256": digest(events),
        })
        write("handle_bindings", self.source_tools.reverse)
        # The gateway budgets the assembled focused request. The full index is archived for citation binding.
        agent = self._construction_agent(task_input if review_sources is None else None, skill_body)
        final = review_construction(
            agent, task_input, self.source_tools, write, historical=historical,
            original_issues=original_issues, review_targets=review_targets, review_sources=review_sources,
            discovery_only=discovery_only, max_repairs=max_repairs, incremental_v6=incremental_v6,
            validation_events=events, conservative_time=incremental_v6,
        )
        if discovery_only:
            return final
        result = {
            **revision,
            **({"construction_validation_version": TIME_SUPPORT_VALIDATION} if incremental_v6 else {}),
            "classification": "DEVELOPMENT_EXPERIMENT",
            "clinical_status": "AGENT_PROVISIONAL",
            "construction_version": SEMANTIC_CONSTRUCTION,
            "model": self.model,
            "normalization_used": False,
            "discovery_event_count": len(events),
            "input_sha256": digest(task_input),
            "skill_sha256": digest(skill_body),
            "ok": True,
            "final": final,
            "usage": self.usage(include_cost=True),
        }
        write("cp-construction-experiment", result)
        write("source_coverage", self.coverage())
        return result

    def run_cp_construction_experiment(self):
        """Construct CPs directly from Discovery, without Normalization."""
        events = self.result["model_inputs"]["domain-projection"]["events"]
        payload = translate({"clinical_events": events}, self.handles)
        assert_model_surface(payload)
        skill_path = self.registry.skill_overrides / "cp-adjudication" / "CONSTRUCTION_EXPERIMENT.md"
        skill_body = skill_path.read_text(encoding="utf-8")
        task_input = {"stage": "cp-construction-experiment", "input": payload}
        save_json(self.out / "cp-construction-input.json", {
            "input": task_input, "skill": skill_body, "skill_sha256": digest(skill_body),
            "model": self.model,
        })
        agent = self._construction_agent(
            task_input, skill_body,
            system_prompt=(LIVE_SYSTEM_PROMPT + "\n本次任务是独立的 CP Construction。"
                           "\n完整任务说明已直接注入当前会话。\n不需要加载任何其他 Skill。"
                           "\n只构建决策机会及其成立依据，不构建完整决策时点证据状态。"),
        )

        print(
            self.alias,
            "CP Construction experiment",
            len(events),
            "Discovery events",
            flush=True,
        )


        from datetime import datetime

        # Run the construction task and preserve the original response.
        turn = agent.act(canonical(task_input))

        def snapshot(turn):
            return {
                "classification": "DEVELOPMENT_EXPERIMENT",
                "clinical_status": "AGENT_PROVISIONAL",
                "construction_version": "V6",
                "model": self.model,
                "normalization_used": False,
                "discovery_event_count": len(events),
                "input_sha256": digest(task_input),
                "skill_sha256": digest(skill_body),
                "ok": turn.ok,
                "stop": turn.stop,
                "final": turn.final,
                "usage": self.usage(),
            }

        save_json(
            self.out / "cp-construction-initial.json",
            snapshot(turn),
        )

        def valid_final(turn):
            if not turn.ok or not isinstance(turn.final, dict):
                return False

            items = turn.final.get("items")
            if not isinstance(items, list):
                return False

            if items:
                return True

            # Zero CP is allowed, but must be explicitly justified.
            reason = turn.final.get("no_cp_reason")
            note = turn.final.get("note")
            placeholders = {
                "", "占位", "无", "待完成",
                "placeholder", "none", "n/a",
            }

            return (
                isinstance(reason, str)
                and isinstance(note, str)
                and reason.strip().lower() not in placeholders
                and note.strip().lower() not in placeholders
            )

        if turn.ok and not valid_final(turn):
            turn = agent.act(
                "上一轮未完成有效提交。请继续完成原任务。"
                "如果确实不存在可重建的CP，必须具体说明"
                "no_cp_reason及资料覆盖情况。禁止占位输出。"
            )

        output = snapshot(turn)

        save_json(
            self.out / "cp-construction-experiment.json",
            output,
        )

        if not valid_final(turn):
            raise RuntimeError("CP_CONSTRUCTION_INCOMPLETE_FINAL")

        items = list(turn.final["items"])

        # Construction anchors are NOT the decision-time evidence state.
        reverse = {v: k for k, v in self.handles.items()}

        evidence_index = {
            evidence["evidence_ref"]: {
                "event_handle": event["candidate_handle"],
                "citation": evidence,
            }
            for event in payload["clinical_events"]
            for evidence in event["evidence"]
        }

        def clock_is_later(value, upper):
            # Compare clock hints only; never verify clinical availability.
            if not isinstance(value, str):
                return False
            if not isinstance(upper, str):
                return False

            try:
                a = datetime.fromisoformat(value)
                b = datetime.fromisoformat(upper)

                # Date-only clocks must not imply midnight precision.
                if len(value) == 10 or len(upper) == 10:
                    return a.date() > b.date()

                return a > b

            except (ValueError, TypeError):
                return False

        def validate_cp(item, index):
            if not isinstance(item, dict):
                return {
                    "item_index": index,
                    "item": item,
                    "error": "INVALID_CP_OBJECT",
                    "validation_status": "REJECTED",
                }

            resolved = []
            event_handles = []
            reference_issues = []
            contract_issues = []
            temporal_flags = []
            used_refs = set()

            upper = item.get("decision_window_end")

            if "decision_window_end" not in item:
                contract_issues.append("MISSING_DECISION_WINDOW_END")
            elif upper is not None:
                try:
                    if not isinstance(upper, str):
                        raise ValueError("INVALID_TIME_TYPE")
                    datetime.fromisoformat(upper)
                except ValueError:
                    contract_issues.append("INVALID_DECISION_WINDOW_END")
                    upper = None

            def check_trigger_clock(citation):
                source_handle = citation["source_handle"]
                source = self.binding.require(
                    reverse.get(source_handle, source_handle)
                )

                for clock in source.clocks:
                    role = clock.get("role")
                    value = clock.get("parsed_value")

                    if not clock_is_later(value, upper):
                        continue

                    if role in {"SAMPLED", "EXAMINED"}:
                        temporal_flags.append({
                            "code": "TRIGGER_EVENT_CLOCK_AFTER_CP",
                            "source_handle": source_handle,
                            "evidence_ref": citation.get("evidence_ref"),
                            "role": role,
                            "clock": value,
                            "decision_window_end": upper,
                        })

                    elif role == "REPORTED":
                        temporal_flags.append({
                            "code": "TRIGGER_REPORT_AFTER_CP_UNVERIFIED",
                            "source_handle": source_handle,
                            "evidence_ref": citation.get("evidence_ref"),
                            "clock": value,
                            "decision_window_end": upper,
                        })

            # Resolve existing anchors without rebinding quotations.
            for field, role in (
                ("trigger_refs", "trigger"),
                ("reconstruction_refs", "reconstruction"),
            ):
                refs = item.get(field)

                if not isinstance(refs, list):
                    reference_issues.append(f"INVALID_LIST:{field}")
                    continue

                for ref in refs:
                    if not isinstance(ref, str) or ref not in evidence_index:
                        reference_issues.append(
                            f"UNKNOWN_EVIDENCE_REF:{ref}"
                        )
                        continue

                    # Runtime handles redundant reference identities.
                    if ref in used_refs:
                        continue

                    used_refs.add(ref)

                    entry = evidence_index[ref]
                    citation = {
                        **entry["citation"],
                        "role": role,
                    }

                    resolved.append(citation)

                    handle = entry["event_handle"]
                    if handle not in event_handles:
                        event_handles.append(handle)

                    if role == "trigger":
                        check_trigger_clock(citation)

            # Bind only genuinely new quotations.
            new_citations = item.get("new_citations")

            if not isinstance(new_citations, list):
                reference_issues.append("INVALID_NEW_CITATIONS")
                new_citations = []

            new_bound_anchors = []

            for citation in new_citations:
                try:
                    if not isinstance(citation, dict):
                        raise ValueError("INVALID_CITATION")

                    role = citation.get("role")

                    if role not in {"trigger", "reconstruction"}:
                        raise ValueError("INVALID_CITATION_ROLE")

                    body = {
                        k: v
                        for k, v in citation.items()
                        if k != "role"
                    }

                    bound_anchor = self.binding.bind(
                        Citation.model_validate(
                            translate(body, reverse)
                        )
                    )

                    if citation not in resolved:
                        resolved.append(citation)

                    new_bound_anchors.append({
                        "role": role,
                        "anchor": bound_anchor.model_dump(mode="json"),
                    })

                    if role == "trigger":
                        check_trigger_clock(citation)

                except (ValueError, TypeError, AttributeError) as exc:
                    reference_issues.append({
                        "citation": citation,
                        "error": str(exc),
                    })

            # Check required fields, not clinical correctness.
            for field in (
                "decision_question",
                "clinical_phase",
                "time_basis",
                "trigger",
                "distinctness_reason",
                "observed_management",
            ):
                value = item.get(field)
                if not isinstance(value, str) or not value.strip():
                    contract_issues.append(
                        f"MISSING_OR_INVALID:{field}"
                    )

            if item.get("boundary_status") not in (
                "DISTINCT", "UNRESOLVED"
            ):
                contract_issues.append("INVALID_BOUNDARY_STATUS")

            if not isinstance(item.get("uncertainties"), list):
                contract_issues.append("INVALID_UNCERTAINTIES")

            enriched = {
                **item,
                "item_index": index,

                # Runtime-derived compatibility fields.
                "evidence_refs": [
                    c["evidence_ref"]
                    for c in resolved
                    if "evidence_ref" in c
                ],
                "event_handles": event_handles,
                "resolved_citations": resolved,
                "new_bound_anchors": new_bound_anchors,

                # Explicit separation from clinical replay eligibility.
                "reference_role": "CP_CONSTRUCTION_ONLY",
                "clinical_availability": "UNKNOWN",
                "reference_issues": reference_issues,
                "contract_issues": contract_issues,
                "temporal_flags": temporal_flags,
            }

            if not resolved:
                enriched["validation_status"] = "REJECTED"
                enriched["error"] = "NO_RESOLVABLE_EVIDENCE"

            elif reference_issues or contract_issues or temporal_flags:
                enriched["validation_status"] = "REVIEW_REQUIRED"

            else:
                enriched["validation_status"] = "VERIFIED"

            return enriched

        checked = [
            validate_cp(item, index)
            for index, item in enumerate(items)
        ]

        def validation_artifact(rows):
            return {
                "verified": [
                    r for r in rows
                    if r["validation_status"] == "VERIFIED"
                ],
                "review_required": [
                    r for r in rows
                    if r["validation_status"] == "REVIEW_REQUIRED"
                ],
                "rejected": [
                    r for r in rows
                    if r["validation_status"] == "REJECTED"
                ],
            }

        # Persist valid siblings before attempting any reference repair.
        save_json(
            self.out / "cp-construction-validation-initial.json",
            validation_artifact(checked),
        )

        save_json(
            self.out / "cp-construction-validation.json",
            validation_artifact(checked),
        )

        # Local repair: only failed reference fields, not clinical decisions.
        repair_targets = [
            {
                "item_index": r["item_index"],
                "decision_question": r["decision_question"],
                "reference_issues": r["reference_issues"],
            }
            for r in checked
            if r.get("reference_issues")
            and isinstance(r.get("decision_question"), str)
        ]

        if repair_targets:
            repair = agent.act(canonical({
                "repair_only": repair_targets,
                "instruction": (
                    "仅修复指定CP的引用身份和新引文。"
                    "重新检查输入及必要原文，删除无效、无关引用，"
                    "补充支持同一决策机会的真实引用。"
                    "不得改变决策问题、时间、临床判断或CP数量。"
                    "不得修改未指定的CP。"
                    "通过final.items返回修复对象，字段仅包含"
                    "item_index、trigger_refs、"
                    "reconstruction_refs、new_citations。"
                ),
            }))

            save_json(
                self.out / "cp-construction-reference-repair.json",
                snapshot(repair),
            )

            allowed = {
                r["item_index"]
                for r in repair_targets
            }

            repaired_indices = []

            if repair.ok and isinstance(repair.final, dict):
                patches = repair.final.get("items")

                if isinstance(patches, list):
                    for patch in patches:
                        if not isinstance(patch, dict):
                            continue

                        index = patch.get("item_index")

                        if (
                            type(index) is not int
                            or index not in allowed
                        ):
                            continue

                        fields = (
                            "trigger_refs",
                            "reconstruction_refs",
                            "new_citations",
                        )

                        if not all(k in patch for k in fields):
                            continue

                        candidate = {
                            **items[index],
                            **{k: patch[k] for k in fields},
                        }

                        validated = validate_cp(candidate, index)

                        # Never replace an item with another invalid repair.
                        if (
                            not validated.get("reference_issues")
                            and validated["validation_status"] != "REJECTED"
                        ):
                            items[index] = candidate
                            checked[index] = validated
                            repaired_indices.append(index)
                            allowed.remove(index)

            output["reference_repaired_indices"] = repaired_indices

        validation = validation_artifact(checked)

        save_json(
            self.out / "cp-construction-validation.json",
            validation,
        )

        output["final"] = {
            **turn.final,
            "items": items,
        }

        output["usage"] = self.usage()

        save_json(
            self.out / "cp-construction-experiment.json",
            output,
        )

        print(
            self.alias,
            "CP Construction V6 completed",
            "proposed:", len(items),
            "verified:", len(validation["verified"]),
            "review_required:", len(validation["review_required"]),
            "rejected:", len(validation["rejected"]),
            flush=True,
        )

        # Experimental construction remains outside the formal Pipeline.
        return self._save_run_result("discovery")


    def _import_frozen_discovery(self, path):
        response, events, pages, receipt = load_frozen_discovery(
            path, alias=self.alias, ingress=self.ingress, source_tools=self.source_tools,
            source_scope_sha256=self.source_scope_hash, data_origin=self.data_origin,
        )
        self.responses.append(response)
        self.rebuild()
        if self.result["discovery"] != events:
            raise ValueError("FROZEN_DISCOVERY_BOUND_EVENTS_MISMATCH")
        self.source_tools.coverage.extend(pages)
        save_json(self.out / "responses.json", [response.model_dump(mode="json")], immutable=True)
        save_json(self.out / "frozen-discovery.json", {
            **receipt, "consumer_run_id": self.run_id, "consumer_model": self.model,
            "consumer_config_sha256": self.config_hash,
        }, immutable=True)
        save_json(self.out / "source_coverage.json", self.coverage())

    def run(self, *, stop_after=None, semantic_construction=False, frozen_discovery_from=None):
        if frozen_discovery_from is not None and (
            not self.development or not self.normalization or not semantic_construction
            or self.reuse_from or self.rerun_from or stop_after not in {None, "discovery"}
        ):
            raise ValueError("FROZEN_DISCOVERY_REQUIRES_INDEPENDENT_SEMANTIC_CONSTRUCTION")
        if self.development:
            if stop_after is None:
                stop_after = "transition" if self.enable_transition_analysis else "episode-lifecycle"
                if self.rerun_from and self.reuse_before > DEVELOPMENT_STAGES.index(stop_after):
                    stop_after = self.rerun_from
            if stop_after not in DEVELOPMENT_STAGES:
                raise ValueError("INVALID_DEVELOPMENT_STOP_STAGE")
            if self.rerun_from and self.reuse_before > DEVELOPMENT_STAGES.index(stop_after):
                raise ValueError("RERUN_STAGE_AFTER_STOP_STAGE")
            if stop_after == "transition" and not self.enable_transition_analysis:
                raise ValueError("TRANSITION_ANALYSIS_DISABLED")
            if stop_after == "source-preparation":
                self.rebuild()
                return self._save_run_result(stop_after)
        elif stop_after is not None and stop_after not in PILOT_STOP_STAGES:
            raise ValueError("INVALID_PILOT_STOP_STAGE")
        if not self.development or "source-inventory" in (stop_after, self.rerun_from):
            inventory={"total_sources":len(self.sources),"clinical_source_types":dict(Counter(s.clinical_source_type or "UNKNOWN" for s in self.sources)),
                "source_character_count":sum(len(s.text) for s in self.sources),"availability":"UNVERIFIED",
                "task":"评估覆盖与建议检索。完整来源随后逐批进入Discovery，不以数量判断临床机会。"}
            self.record("source-inventory",self.task("source-inventory","01",inventory))
            if stop_after == "source-inventory":
                return self._save_run_result(stop_after)
        if frozen_discovery_from is not None:
            self._import_frozen_discovery(frozen_discovery_from)
        else:
            batches=list(self.source_tools.batches())
            rows=[]
            for i,batch in enumerate(batches,1):
                rows.extend(self.task("discovery",str(i).zfill(3),{"batch_number":i,"total_batches":len(batches),"sources":batch}))
                self.source_tools.coverage.extend({"source_handle":s["source_handle"],"start":s["start"],"end":s["end"],"channel":"DISCOVERY_FULL_PAGE"} for s in batch)
                save_json(self.out/"source_coverage.json",self.coverage())
                print(self.alias,"discovery",i,"/",len(batches),"bound_events",len(rows),flush=True)
            self.record("discovery",rows)
        if stop_after == "discovery":
            return self._save_run_result(stop_after)

        if semantic_construction:
            self.run_semantic_construction()
            return self._save_run_result("discovery")

        # Independent CP Construction experiment.
        if self.development and os.environ.get("PDAC_CP_CONSTRUCTION_EXPERIMENT") == "1":
            return self.run_cp_construction_experiment()

        rows=[]
        events=self.result["model_inputs"]["domain-projection"]["events"]

        for i,chunk in enumerate(compact_chunks(events,self.limits.candidate_batch_characters),1):rows.extend(self.task("domain-projection",str(i).zfill(3),{"events":chunk}))
        if not events:self.stage_receipts.append({"stage":"domain-projection","real_requests":0,"skip_reason":"NO_SOURCE_BOUND_DISCOVERY_EVENTS","loaded":False,"injected":False})
        self.record("domain-projection",rows)
        if stop_after == "domain-projection":
            return self._save_run_result(stop_after)
        rows=[];all_choices=self.result["model_inputs"]["cp-adjudication"]["candidates"]
        # Cross-batch identity context persists as a compact global directory;
        # every candidate retains exact evidence and can retrieve any source.
        directory=[{k:c[k] for k in ("candidate_handle","decision_question","opportunity_type","evidence_summary")} for c in all_choices]
        for i,chunk in enumerate(compact_chunks(all_choices,self.limits.candidate_batch_characters),1):rows.extend(self.task("cp-adjudication",str(i).zfill(3),{"candidates":chunk,"all_candidate_directory":directory}))
        if not all_choices:self.stage_receipts.append({"stage":"cp-adjudication","real_requests":0,"skip_reason":"NO_SOURCE_BOUND_CANDIDATES","loaded":False,"injected":False})
        self.record("cp-adjudication",rows)
        if stop_after == "cp-adjudication":
            return self._save_run_result(stop_after)
        remaining_stages = STAGES[4:STAGES.index(stop_after) + 1] if stop_after else STAGES[4:]
        for stage in remaining_stages:
            if stage == "transition" and self.normalization and not self.enable_transition_analysis:
                self.stage_receipts.append({"stage":stage,"real_requests":0,
                    "skip_reason":"OPTIONAL_DOWNSTREAM_ANALYSIS_DISABLED","loaded":False,"injected":False})
                self.record(stage,[])
                continue
            payload=self.result["model_inputs"][stage]
            if not self.result["opportunities"]:
                self.stage_receipts.append({"stage":stage,"real_requests":0,"skip_reason":"NO_SOURCE_BOUND_CANDIDATES","loaded":False,"injected":False})
                self.record(stage,[]);continue
            # Lifecycle and Transition see all summaries and original quotes;
            # no date-adjacency or label-equality preselection is applied.
            if stage in {"temporal-eligibility","research-material-projection"}:
                payload={**payload,"strict_gate_preview":[{"candidate_handle":m["candidate_handle"],"temporal_status":m["temporal_status"],"blocking_reasons":m["blockers"]} for m in self.result["materials"]],
                    "sources_available_by_tool":"All retrospective sources only; no as-of access granted."}
            self.record(stage,self.task(stage,"01",payload))
            print(self.alias,stage,self.result["counts"],flush=True)
        return self._save_run_result(stop_after)

    def _save_run_result(self, stop_after):
        result={k:v for k,v in self.result.items() if k!="model_inputs"}
        usage = self.usage(include_cost=True)
        result.update(live_run_id=self.run_id,real_model_requests=usage["supplier_requests"],
            live_stage_receipts=self.stage_receipts,local_repair_journal=self.invalid,
            time_exposure="RETROSPECTIVE_FULL_COURSE_NOT_AS_OF",source_coverage=self.coverage())
        if self.development:
            result.update(completed_through="normalization" if stop_after == "domain-projection" else stop_after,
                          reused_task_count=sum("reused_from" in r for r in self.stage_receipts))
        result.pop("content_sha256",None);result["content_sha256"]=digest(result)
        result_path = self.out / (f"{stop_after}_result.json" if stop_after and not self.development else "result.json")
        if stop_after is None or not result_path.exists():
            save_json(result_path, result, immutable=stop_after is not None)
        save_json(self.out/"usage.json",usage)
        save_json(self.out/"handle_bindings.json",self.handles)
        save_json(self.out/"harness_summary.json",self.harness.close())
        return result

    def coverage(self):
        read={r["source_handle"] for r in self.source_tools.coverage if r["channel"]=="DISCOVERY_FULL_PAGE"}
        intervals={h:[] for h in self.source_tools.public}
        for r in self.source_tools.coverage:
            if r["channel"]=="DISCOVERY_FULL_PAGE":intervals[r["source_handle"]].append([r["start"],r["end"]])
        def complete(h):
            end=0
            for a,b in sorted(intervals[h]):
                if a>end:return False
                end=max(end,b)
            return end==len(self.source_tools.source(h).text)
        return {"source_count":len(intervals),"fully_presented_sources":sum(complete(h) for h in intervals),
            "unread_or_incomplete_handles":[h for h in intervals if not complete(h)],"intervals":intervals,
            "meaning":"Sent in successful Discovery task input, not proof of model attention or clinical evidence use."}
