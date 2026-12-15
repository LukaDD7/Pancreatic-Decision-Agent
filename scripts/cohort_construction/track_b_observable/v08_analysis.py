"""Audit private receipts and export a text-free, independently recomputable data set."""

from __future__ import annotations

from collections import Counter
from hashlib import sha256
import json
import re
from zipfile import ZipFile

from pancreatic_agent.episode_construction.runtime import digest

from . import v08_contract as c
from . import v08_tables as tables
from .v07 import KIMI, _json
from .v08 import ROOT, file_hash, legacy_rows, read_json
from .v08_comparisons import ACCEPTABILITY, IMPACT, NATURE, STRENGTH, SINGLE_SCHEMA, read_numbered_queue


DOMAINS = ("FACT_STATEMENT", "EVIDENCE_USE", "LONGITUDINAL_UPDATE", "CLINICAL_ROLE", "ACTION_SELECTION",
           "OTHER", "UNCLASSIFIED")
TRANSITIONS = ("ORIGINAL_WRONG_NEW_RIGHT", "ORIGINAL_RIGHT_NEW_WRONG", "BOTH_WRONG", "BOTH_ACCEPTABLE",
               c.UNKNOWN, c.MISSING)
SCOPE_ROLES = ("target", "alternate", "BOTH", "NEITHER", "UNCLEAR")
MACHINE_ID = re.compile(r"I\d+")


def allowed(value, choices):
    return value if value in choices else c.MISSING


def redacted_tree(value, schema, alias, field=None):
    """Keep types and local equality while removing every model-authored string."""
    if "enum" in schema or "const" in schema:
        return value if c.valid(value, schema) else "<invalid>"
    choices = schema.get("oneOf", schema.get("anyOf"))
    if choices:
        for choice in choices:
            if c.valid(value, choice):
                return redacted_tree(value, choice, alias, field)
        for choice in choices:
            if isinstance(value, dict) and set(value) & set(choice.get("properties", {})):
                return redacted_tree(value, choice, alias, field)
        return {}
    if schema.get("type") == "object" and isinstance(value, dict):
        return {key: redacted_tree(child, schema["properties"][key], alias, key)
                for key, child in value.items() if key in schema["properties"]}
    if schema.get("type") == "array" and isinstance(value, list):
        return [redacted_tree(child, schema["items"], alias) for child in value]
    if schema.get("type") == "null" and value is None:
        return None
    if schema.get("type") == "string" and isinstance(value, str):
        if not c.valid(value, schema):
            return ""
        return alias(value.strip()) if field in {"description", "direction_or_action", "purpose"} else "REDACTED"
    return {}


def encode_rq1(pair, result):
    binding = result["binding"]
    directories = {}
    for side, provenance in binding["catalog_provenance"].items():
        kinds = {"direction": "direction", "acceptable_options": "direction_option", "next_step": "next_step",
                 "actions": "action", "clinical_evidence": "fact", "unresolved_issues": "unknown",
                 "conditions": "condition"}
        directories[side] = [
            {"id": local, "time": "current" if source["checkpoint"] == pair.cp else "previous",
             "kind": ("" if source["checkpoint"] == pair.cp else "previous_") + kinds[source["field"]]}
            for local, source in sorted(provenance.items(), key=lambda entry: int(entry[0]))]

    tokens = {}

    def alias(text):
        return tokens.setdefault(text, f"T{len(tokens) + 1:03}")

    answer = {}
    for side, item in result["final_answer"].items():
        catalog = directories[side]
        shapes = c.form(c.catalog_ids(catalog), c.catalog_ids(catalog, previous=True))
        answer[side] = {
            category: [redacted_tree(row, c.row_schema(shapes, category, row), alias)
                         for row in item[category]]
            for category in c.CATEGORIES if category in item}
        if "coverage" in item:
            answer[side]["coverage"] = redacted_tree(item["coverage"], shapes["coverage"], alias)

    short = {field: binding[field] for field in ("key", "subject", "checkpoint", "repeat", "model", "predecessor_status",
                                                 "research_predecessor", "replay_predecessor", "mapping")}
    item = {**short, "answer": answer, "directories": directories}
    recomputed = tables.measure_pair(item)
    for arm, measured in recomputed.items():
        if measured["timepoints"] != result["timepoint_measures"][arm]:
            raise ValueError(f"V08_DEIDENTIFICATION_CHANGED_TIMEPOINT_MEASURE:{pair.key}:{arm}")
        received = [row for row in result["object_measures"] if row["arm"] == arm]
        fields = ("phenomenon", "denominator_status", "event_status", "direct_status", "direct_disagreement", "row_index")
        if [tuple(row.get(field) for field in fields) for row in received] != [
                tuple(row.get(field) for field in fields) for row in measured["objects"]]:
            raise ValueError(f"V08_DEIDENTIFICATION_CHANGED_OBJECT_MEASURE:{pair.key}:{arm}")
    return item


def unavailable_pair(pair, mapping):
    return {"key": pair.key, "subject": pair.subject, "checkpoint": pair.cp, "repeat": pair.repeat,
            "model": pair.model, "predecessor_status": pair.relationship, "research_predecessor": pair.research_cp,
            "replay_predecessor": pair.replay_cp, "mapping": mapping, "answer": {}, "directories": {"A": [], "B": []}}


def encode_rq2(out):
    generation = read_json(out / "rq2/generation-index.json")
    audit_directory = out / "rq2/audit"
    audits = {row["key"]: row for path in sorted(audit_directory.glob("*/*/*/result.json"))
              if (row := read_json(path))}
    targets = []
    for row in generation["targets"]:
        mapping = row["reference_mapping"]
        target_label = next(label for label, role in mapping.items() if role == "target")
        acceptable = row["reference"]["candidate_assessments"][target_label]["acceptability"]
        issues = []
        for issue in row["reference"]["reference_issues"]:
            if not MACHINE_ID.fullmatch(issue["issue_id"]):
                raise ValueError("V08_UNEXPECTED_REFERENCE_ID")
            role = mapping.get(issue["candidate"], issue["candidate"])
            issues.append({"id": issue["issue_id"], "role": allowed(role, SCOPE_ROLES),
                           "nature": allowed(issue["nature"], NATURE), "impact": allowed(issue["management_impact"], IMPACT),
                           "domain": allowed(issue["domain"], DOMAINS)})
        methods = {}
        for method in tables.METHODS:
            gen = row["methods"][method]
            claims = []
            for idx, raw in enumerate(gen.get("findings") or [], 1):
                key = f"{row['key']}/{method}/{idx:02}"
                audit = audits.get(key, {})
                answer = audit.get("answer", {})
                role = allowed(audit.get("subject_role"), SCOPE_ROLES)
                matched_id = answer.get("matched_reference_issue_id")
                if matched_id not in {issue["id"] for issue in issues}:
                    matched_id = None
                claims.append({"index": idx, "strength": allowed(raw.get("strength") if isinstance(raw, dict)
                                                                 else None, STRENGTH),
                               "generated_nature": allowed(raw.get("nature") if isinstance(raw, dict) else None, NATURE),
                               "audit_usable": audit.get("status") == "COMPLETE",
                               "audit_reused": audit.get("reuse_exact", False),
                               "verdict": allowed(answer.get("verdict"), ("SUPPORTED", "NOT_SUPPORTED", c.UNKNOWN)),
                               "nature": allowed(answer.get("finding_type"), NATURE),
                               "role": role, "reference_id": matched_id,
                               "relation": allowed(answer.get("reference_relation"), ("MATCHED_REFERENCE",
                                                   "NEW_POTENTIAL_ISSUE", "REASONABLE_DIFFERENCE", "NO_MATCH", c.UNKNOWN)),
                               "impact": allowed(answer.get("clinical_impact"), IMPACT)})
            methods[method] = {"status": gen["status"], "generation_usable": isinstance(gen.get("findings"), list),
                               "claims": claims}
        targets.append({"key": row["key"], "subject": row["subject"], "checkpoint": row["cp"], "repeat": row["repeat"],
                        "target_acceptability": allowed(acceptable, ACCEPTABILITY), "reference": issues, "methods": methods})

    legacy = read_json(out / "rq2/legacy-dual-audit.json")
    dual = []
    for row in legacy:
        restored = {key: row[key] for key in ("subject", "checkpoint", "repeat", "claim_index", "stable")}
        for orientation in ("original", "swapped"):
            side = row[orientation]
            result = side["result"]
            role = side.get("role")
            restored.update({f"{orientation}_status": side["status"],
                             f"{orientation}_verdict": allowed(result.get("verdict"), ("SUPPORTED", "NOT_SUPPORTED", c.UNKNOWN)),
                             f"{orientation}_nature": allowed(result.get("finding_type"), NATURE),
                             f"{orientation}_role": allowed(role, SCOPE_ROLES),
                             f"{orientation}_impact": allowed(result.get("clinical_impact"), IMPACT)})
        dual.append(restored)
    return targets, audits, dual, generation


def encode_rq3(out):
    index = read_json(out / "rq3/index.json")
    stored = {task["key"]: task for task in index["tasks"]}
    strategies = ("B_Contrast", "C_Contrast", "B_Pairwise", "C_Pairwise")
    entries = []
    for row in index["comparisons"]:
        item = {key: row[key] for key in ("subject", "checkpoint", "repeat", "baseline_task", "strategy_task")}
        item.update(priority=allowed(row["priority"], ("四处冲突", "两处未定")),
                    strategy=allowed(row["strategy"], strategies), old_transition=allowed(row["old_transition"], TRANSITIONS),
                    original_baseline_acceptability=allowed(row["old_baseline"].get("acceptability"), ACCEPTABILITY),
                    original_strategy_acceptability=allowed(row["old_strategy"].get("acceptability"), ACCEPTABILITY))
        item["locked"] = {}
        for role in ("baseline", "strategy"):
            task_key = item[f"{role}_task"]
            task = stored.get(task_key)
            if task and (read_json(out / "rq3/single" / task_key / "locked.json") != task or
                         task["locked_answer"] != row["locked"][role]):
                raise ValueError("V08_SINGLE_REVIEW_WAS_NOT_LOCKED")
            answer = task["locked_answer"] if task else {}
            item["locked"][role] = {
                field: allowed(answer.get(field), SINGLE_SCHEMA["properties"][field]["enum"])
                for field in ("acceptability", "necessary_action_omission", "management_impact")}
            item["locked"][role]["omitted_action_count"] = len(answer.get("omitted_actions", []))
            item["locked"][role]["omission_conflict"] = task.get("omission_conflict") if task else None
        entries.append(item)
    return entries, index


def physical_calls(out):
    rows = []
    for request_path in sorted(out.glob("rq[123]/**/attempt-*/request.json")):
        relative = request_path.relative_to(out).parts
        request = read_json(request_path)
        target = request_path.with_name("response.json")
        response = read_json(target) if target.is_file() else {}
        payload = request["payload"]
        if digest(payload) != request["sha256"] or (response and response["request_key"] != request["request_key"]):
            raise ValueError("V08_PRIVATE_REQUEST_BINDING_MISMATCH")
        if "response_body" in response:
            if sha256(response["response_body"].encode()).hexdigest() != response["response_sha256"]:
                raise ValueError("V08_PRIVATE_RESPONSE_BINDING_MISMATCH")
        study = relative[0]
        if study == "rq1":
            phase = "paired_primary" if relative[2] == "primary" else "paired_local_repair"
        elif study == "rq3":
            phase = "single_primary" if relative[-3] == "primary" else "single_local_repair"
        elif relative[1] == "audit":
            phase = "claim_primary" if relative[-3] == "primary" else "claim_local_repair"
        else:
            phase = "external_same_messages" if relative[1] == "generation-provider-temperature" else "external_model_only"
        usage = response.get("usage") or {}
        status = response.get("status", "NO_LOCAL_RESPONSE_RECEIPT")
        try:
            error_code = json.loads(response.get("response_body", "{}")).get("error", {}).get("code")
        except (AttributeError, ValueError):
            error_code = None
        if error_code not in {"insufficient_user_quota", "invalid_request_error"}:
            error_code = "OTHER_PROVIDER_CODE" if error_code else None
        rows.append({"phase": phase, "model_requested": payload["model"], "canonical_call": "/".join(relative[1:-2]),
                     "attempt": relative[-2], "status": status, "http_status": response.get("http_status"),
                     "provider_error_code": error_code, "finish_reason": response.get("finish_reason"),
                     "request_sha256": request["sha256"], "response_sha256": response.get("response_sha256"),
                     "temperature": payload.get("temperature"), "max_tokens": payload.get("max_tokens"),
                     "prompt_tokens": usage.get("prompt_tokens"), "completion_tokens": usage.get("completion_tokens"),
                     "total_tokens": usage.get("total_tokens"), "elapsed_seconds": response.get("elapsed_seconds"),
                     "private_receipt": "/".join(relative)})
    return rows


def verify_legacy_archives(legacy, pi_review):
    full = legacy / "deliverables-v07/PDAC-v07-full-deidentified-review.zip"
    pi = pi_review / "deliverables/PDAC-v07-PI-review-deidentified.zip"
    anchoring = read_json(legacy / "deliverables-v07/package-receipt.json")
    anchors = read_json(pi_review / "deliverables/交付包校验回执.json")
    with ZipFile(pi) as bundle:
        member, = [name for name in bundle.namelist() if name.endswith(full.name)]
        embedded = sha256(bundle.read(member)).hexdigest()
        for doc in ("PDAC_RQ_v0.7.1.md", "PDAC_v07_Overnight_Codex.md"):
            with ZipFile(full) as source:
                policy, = [name for name in source.namelist() if name.endswith("/" + doc)]
                if sha256(source.read(policy)).hexdigest() != file_hash(pi_review / "work/source" / policy):
                    raise ValueError("V08_STUDY_DEFINITION_BYTES_MISMATCH")
    actual = file_hash(full), file_hash(pi)
    if actual[0] != embedded or actual[0] not in anchoring.values() or actual[1] not in anchors.values():
        raise ValueError("V08_V07_PACKAGE_HASH_MISMATCH")
    return {"frozen_v07_archive_sha256": actual[0], "pi_recalculation_archive_sha256": actual[1],
            "embedded_v07_copy_sha256": embedded, "status": "VERIFIED"}


def generation_parameters(generation):
    observed = Counter()
    for target in generation["targets"]:
        for method, row in target["methods"].items():
            p = row.get("request_parameters")
            if isinstance(p, dict):
                observed[(method, p["model"], p["temperature"], p["max_tokens"],
                          p["thinking"]["type"], p["response_format"]["type"])] += 1
    return [{"method": method, "model_requested": model, "temperature": temperature, "max_tokens": maximum,
             "explicit_thinking": thinking, "response_format": fmt, "targets": count}
            for (method, model, temperature, maximum, thinking, fmt), count in sorted(observed.items())]


def verify_external_requests(generation):
    verified = 0
    for row in generation["targets"]:
        original = row["methods"]["reflection"]
        external = row["methods"]["kimi_reflection"]
        if not external.get("receipt"):
            continue
        request = read_json(ROOT / external["receipt"]["call"] / "request.json")
        payload = request["payload"]
        expected_parameters = {**original["request_parameters"], "model": KIMI}
        if generation.get("protocol", {}).get("provider_required_temperature") is not None:
            expected_parameters["temperature"] = generation["protocol"]["provider_required_temperature"]
        parameters = {key: value for key, value in payload.items() if key != "messages"}
        if (parameters != expected_parameters or parameters != external["request_parameters"]
                or digest(payload["messages"]) != original["messages_sha256"]
                or digest(payload) != external["receipt"]["request_sha256"]):
            raise ValueError(f"V08_EXTERNAL_REFLECTION_REQUEST_MISMATCH:{row['key']}")
        verified += 1
    return verified


def pair_quality(pairs, private, pilot_ids):
    by_key = {row["binding"]["key"]: row for row in private}
    for pair in pairs:
        result = by_key.get(pair.key, {})
        primary = result.get("primary", {})
        initial = result.get("primary_errors", [])
        remaining = result.get("remaining_errors", [])
        uncovered = {"CATALOG_OBJECT_NOT_COVERED", "PRIOR_ISSUE_V6_MISSING"}
        yield {"key": pair.key, "subject": pair.subject, "model": pair.model, "checkpoint": pair.cp,
               "repeat": pair.repeat, "pilot": pair.key in pilot_ids, "transport": primary.get("status"),
               "http_status": primary.get("http_status"), "json_readable": primary.get("json_readable"),
               "initial_schema_valid": bool(result) and not any(p["code"] not in uncovered for p in initial),
               "initial_catalog_complete": bool(result) and not any(p["code"] in uncovered for p in initial)
               and all(isinstance(result.get("original_answer", {}).get(side, {}).get("coverage"), dict)
                       for side in c.SIDES),
               "repair_calls": len(result.get("repairs", [])), "final_status": result.get("status", c.MISSING),
               "remaining_fields_or_ownership_gaps": len(remaining),
               "direct_disagreements": len(result.get("direct_disagreements", []))}


def reused_audit_receipts(legacy, audits, patient_map):
    reused = {key: row for key, row in audits.items() if row.get("reuse_exact")}
    for old in legacy_rows(legacy, "rq2/claim-audit-v3/index.json"):
        subject = patient_map[old["patient"]][-2:]
        key = f"{subject}-r{old['repeat']}-{old['cp']}/{old['method']}/{old['claim_index']:02}"
        source = old.get("original") or {}
        result = reused.pop(key, None)
        if result:
            if result["primary"]["response_sha256"] != source.get("response_sha256"):
                raise ValueError(f"V08_REUSED_AUDIT_SOURCE_RECEIPT_MISMATCH:{key}")
            yield {"claim": result["key"], "source_call": source["call"],
                   "request_sha256": result["primary"]["request_sha256"],
                   "response_sha256": result["primary"]["response_sha256"]}
    if reused:
        raise ValueError("V08_REUSED_AUDIT_SOURCE_LOCATOR_MISSING")


def analyze(out, pairs, legacy, pi_review):
    folder = out / "analysis"
    manifest = read_json(out / "frozen-run.json")
    typed, private = [], []
    for pair in pairs:
        path = out / "rq1" / pair.key / "result.json"
        if not path.is_file():
            typed.append(unavailable_pair(pair, manifest["order"][pair.key]))
            continue
        result = read_json(path)
        if result["binding"]["mapping"] != manifest["order"][pair.key]:
            raise ValueError("V08_RQ1_COLLECTION_MAPPING_MISMATCH")
        private.append(result)
        typed.append(encode_rq1(pair, result))
    rq2, audits, dual, generation = encode_rq2(out)
    rq3, single = encode_rq3(out)
    payload = {"version": c.VERSION, "rq1": typed, "rq2": rq2, "rq2_legacy_dual": dual, "rq3": rq3}
    compiled = tables.tables(payload)
    calls = physical_calls(out)
    native = sum(not row["primary_errors"] for row in private)
    primary_http = Counter(str(row["primary"]["http_status"]) for row in private)
    r1_received = [row for row in private if row["primary"]["transport_complete"]]
    pilot = [row for row in private if row["binding"]["key"] in manifest["pilot"]]
    n_called_repair = sum(bool(row["repairs"]) for row in private)
    r2_gen_new = [row["methods"]["kimi_reflection"] for row in rq2]
    adopted_strategy = legacy_rows(legacy, "rq3/review-v2-index.json")
    counts = {
        "legacy_anchors": verify_legacy_archives(legacy, pi_review),
        "design": {"frozen_natural_decisions": sum(len(pair.current) for pair in pairs),
                   "frozen_strategy_decisions": len(adopted_strategy), "planned_new_main_tasks": 138},
        "rq1": {"planned": len(pairs), "returned_result_records": len(private), "primary_http": dict(primary_http),
                "primary_transport_complete": len(r1_received), "primary_readable": sum(row["primary"]["json_readable"]
                                                                                      for row in private),
                "native_structurally_complete": native,
                "usable_primary_pairs": len(r1_received),
                "complete": sum(row["status"] == "COMPLETE" for row in private),
                "with_local_repair": n_called_repair, "repair_requests": sum(len(row["repairs"]) for row in private),
                "remaining_errors": dict(Counter(problem["code"] for row in r1_received for problem in row["remaining_errors"])),
                "conflicts": sum(len(row["direct_disagreements"]) for row in private),
                "explicit_binary_disagreements": sum(
                    {value["direct_status"], value["event_status"]} == {c.PRESENT, c.ABSENT}
                    for row in private for value in row["direct_disagreements"]),
                "semantic_row_conflicts": sum(len(row["semantic_conflicts"]) for row in private),
                "duplicates_counted_once": sum(row["duplicate_rows_merged"] for row in private),
                "pilot_adopted": len(pilot), "pilot_final_complete": sum(row["status"] == "COMPLETE" for row in pilot),
                "pilot_native_complete": sum(not row["primary_errors"] for row in pilot),
                "pair_predecessor_status": dict(Counter(pair.relationship for pair in pairs)),
                "acceptance_status": read_json(out / "pilot-acceptance.json")["accepted"]},
        "rq2": {"targets": len(rq2), "protocol": {key: value for key, value in generation.get("protocol", {}).items()
                                                if key != "exact_model_only_probe"},
                "external_messages_verified": verify_external_requests(generation),
                "external_usable": sum(row["generation_usable"] for row in r2_gen_new),
                "external_structurally_complete": sum(row["status"] == "COMPLETE" for row in r2_gen_new),
                "audit_planned": sum(len(arm["claims"]) for row in rq2 for arm in row["methods"].values()),
                "audit_complete": sum(row["status"] == "COMPLETE" for row in audits.values()),
                "audit_exact_reuse": sum(row.get("reuse_exact", False) for row in audits.values()),
                "legacy_dual": len(dual), "legacy_dual_stable": sum(row["stable"] for row in dual),
                "physician_disputes_pending": len(read_numbered_queue(pi_review, "RQ2_核心强改待裁决10条.csv"))},
        "rq3": {"planned": single["planned"], "locked_complete": single["completed"],
                "pair_transitions": dict(Counter(row["single_transition"] for row in compiled["table3_independent_review"])),
                "paired_transitions_reproduced": sum(row["agrees_with_paired"] is True for row in
                                                    compiled["table3_independent_review"])},
        "physical_attempts": len(calls),
        "attempts_with_usage": sum(isinstance(row["total_tokens"], int) for row in calls),
        "total_tokens_reported": sum(row["total_tokens"] or 0 for row in calls),
    }
    grouped = []
    for phase, model in sorted({(row["phase"], row["model_requested"]) for row in calls}):
        select = [row for row in calls if (row["phase"], row["model_requested"]) == (phase, model)]
        grouped.append({"phase": phase, "model": model, "physical_attempts": len(select),
                        "http_200": sum(row["http_status"] == 200 for row in select),
                        "http_400": sum(row["http_status"] == 400 for row in select),
                        "http_403_quota": sum(row["provider_error_code"] == "insufficient_user_quota" for row in select),
                        "usable_transport_responses": sum(row["status"] == "COMPLETE" for row in select),
                        "attempts_with_usage": sum(isinstance(row["total_tokens"], int) for row in select),
                        "total_tokens_reported": sum(row["total_tokens"] or 0 for row in select),
                        "status_counts": dict(Counter(row["status"] for row in select))})
    counts["call_breakdown"] = grouped
    _json(folder / "typed_recalculation_input.json", payload)
    _json(folder / "run_summary.json", counts)
    tables.write_tables(folder, compiled)
    disputes = read_numbered_queue(pi_review, "RQ2_核心强改待裁决10条.csv")
    dispute_table = [{"dispute": f"Q{i:02}", "subject": row["研究对象"], "checkpoint": row["时点"],
                      "repeat": int(row["重复"]), "claim_index": int(row["主张序号"]),
                      "prior_audit": allowed(row["代理发现"], ("SUPPORTED", "ORIENTATION_SENSITIVE")),
                      "reference_relation": allowed(row["参考关系"], ("NEW_POTENTIAL_ISSUE", "MATCHED_REFERENCE")),
                      "physician_status": "PENDING"}
                     for i, row in enumerate(disputes, 1)]
    tables.write_tables(folder, {"actual_call_counts": grouped, "rq2_generation_parameters": generation_parameters(generation),
                                 "rq1_review_quality": list(pair_quality(pairs, private, manifest["pilot"])),
                                 "rq2_physician_disputes": dispute_table})
    tables.write_tables(folder / "private", {"actual_request_response_index": calls,
                 "reused_rq2_audit_receipts": list(reused_audit_receipts(legacy, audits, manifest["patient_map"])),
                 "rq1_object_level_clinical_fields": [
                     {"key": row["binding"]["key"], "side": side, "condition": row["binding"]["mapping"][side],
                      "category": category, "object_row": index, "answer": value,
                      "final_errors": [problem for problem in row["remaining_errors"] if
                                       problem["path"][:3] == [side, category, index]]}
                     for row in private for side, profile in row["final_answer"].items() for category in c.CATEGORIES
                     for index, value in enumerate(profile.get(category, []))],
                 "rq1_object_level_measures": [{"key": row["binding"]["key"], **value}
                                               for row in private for value in row["object_measures"]],
                 "rq1_unresolved_contract_fields": [{"key": row["binding"]["key"], **value}
                                                    for row in private for value in row["remaining_errors"]]})
    print(json.dumps(counts, ensure_ascii=False, indent=2), flush=True)
    return counts
