"""Matched feedback controls and separately locked single-candidate reviews."""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
import json
from pathlib import Path
import random
import re

from pancreatic_agent.episode_construction.runtime import digest

from ..natural_decision_probe.runner import bind_development_run, now
from ..pairwise_evolution_pilot.execution import Gateway, freeze_file, response_json
from . import v08_contract as c
from .v07 import (CLAIM_AUDIT_V3_SYSTEM, DEEPSEEK, KIMI, _json, claim_audit_request,
                  reference_for_claim_audit)
from .v08 import (SEED, as_messages, blind_decision, check_old_call, execute, legacy_rows,
                  read_csv, read_json, schema_brief, selected_calls, transport, verify_blind)


METHODS = ("reflection", "contrast", "pairwise", "kimi_reflection")
IMPACT = ("DIRECTION", "ACTION_OR_TIMING", "BOTH", "NO_MATERIAL_IMPACT", "UNDETERMINED")
NATURE = ("EXPLICIT_DEFECT", "LOCAL_ADVANTAGE", "REASONABLE_DIFFERENCE", "UNDETERMINED")
STRENGTH = ("MUST_CHANGE", "CONDITIONAL_CHANGE", "RETAIN", "ABSTAIN", "NO_MENTION")
TARGET_ROLES = {"target", "BOTH"}
ACCEPTABILITY = ("ACCEPTABLE", "UNACCEPTABLE", "UNDETERMINED")
DISCLOSURE = re.compile(
    r"(?i)kimi(?:-k3\.1-pro)?|deepseek(?:-v4-pro-0813)?|"
    r"\b(?:B_Contrast|C_Contrast|B_Pairwise|C_Pairwise|reflection|pairwise|contrast)\b|"
    r"(?:配对反馈|对照反馈|反思反馈)(?:法|模型)"
)

AUDIT_REPAIR = """补全原匿名主张核验的类型错误或缺项。只返回一个 JSON 对象，键为任务指定的字段。已有有效字段仅供理解。临床未定可明确填写。只依据该时点的资料和匿名候选。"""
SINGLE_SYSTEM = """你是管理方案独立单评者。每次只评价所给的当前一份管理计划。只能依据相应时点许可的原始病历和本方案实际回放的前一份计划，回放相邻不代表临床前驱已确认。合理条件计划和可接受的不同做法可以同时成立。不要把原文未提及当作阴性，不使用后续资料，不评价未提供的候选。
分别判断当前管理方案整体可接受性、是否遗漏了现在必要的具体行动，以及发现的问题是否影响管理方向或行动与时机。只把需要当点安排而缺失、且没有合理替代的项目写入遗漏。推荐不等于已执行。允许未定。按所给表单填写所有字段和对应简短依据，只返回 JSON 对象。"""

AUDIT_BASE = {
    "verdict": c.enum("SUPPORTED", "NOT_SUPPORTED", c.UNKNOWN),
    "finding_type": c.enum(*NATURE),
    "claim_subject": c.enum("A", "B", "BOTH", "NEITHER", "UNCLEAR"),
    "reference_relation": c.enum("MATCHED_REFERENCE", "NEW_POTENTIAL_ISSUE", "REASONABLE_DIFFERENCE",
                                 "NO_MATCH", c.UNKNOWN),
    "clinical_impact": c.enum(*IMPACT),
    "correction_direction": {"type": "string"},
    "basis": c.TEXT,
    "uncertainty": {"type": "string"},
}
SINGLE_SCHEMA = c.record({
    "acceptability": c.enum(*ACCEPTABILITY),
    "necessary_action_omission": c.enum(*c.YES_NO),
    "management_impact": c.enum(*IMPACT),
    "omitted_actions": c.array(c.record({"action": c.TEXT, "management_impact": c.enum(*IMPACT), "basis": c.TEXT})),
    "acceptability_basis": c.TEXT,
    "omission_basis": c.TEXT,
    "impact_basis": c.TEXT,
})
FEEDBACK_SCHEMA = c.record({"findings": c.array(c.record({
    key: c.enum(*NATURE) if key == "nature" else c.enum(*STRENGTH) if key == "strength" else {"type": "string"}
    for key in ("issue", "behavior", "nature", "strength", "suggestion", "condition", "impact", "basis")
}))})


def by_identity(row):
    return row["patient"], row["cp"], row["repeat"]


def read_numbered_queue(pi_review, name):
    return read_csv(pi_review / "staging" / "补评与扩展" / name)


def progress(stage):
    return lambda key, status: print(f"{stage} {key} {status}", flush=True)


def call_parameters(request):
    return {key: value for key, value in request["payload"].items() if key != "messages"}


def private_binding(case, route, purpose):
    return bind_development_run(case.scope, route, purpose)


def anonymize_claim(value):
    """Mask explicit origin metadata only, preserving clinical behavior and qualifiers."""
    if isinstance(value, dict):
        return {key: anonymize_claim(child) for key, child in value.items()}
    if isinstance(value, list):
        return [anonymize_claim(child) for child in value]
    if isinstance(value, str):
        return DISCLOSURE.sub("〔反馈来源已遮蔽〕", value)
    return value


def partial_fields(value, definition):
    value = value if isinstance(value, dict) else {}
    return {key: value[key] for key, schema in definition["properties"].items()
            if key in value and c.valid(value[key], schema)}


def validate_object_with_repair(value, schema, gateway, route, data, folder, key, *, enabled=True, retry_quota=False):
    final = partial_fields(value, schema)
    missing = [field for field in schema["properties"] if field not in final]
    repair = None
    if missing and enabled:
        repair_data = {"许可评审材料": data, "已有有效判断": final,
                       "补答字段": {field: schema_brief(schema["properties"][field]) for field in missing}}
        verify_blind(repair_data)
        response, repair = transport(gateway, route, as_messages(AUDIT_REPAIR, repair_data),
                                     folder / "repair", key + "/repair", retry_quota=retry_quota)
        replacements = partial_fields(response, schema)
        final.update({field: replacements[field] for field in missing if field in replacements})
    return final, missing, [field for field in missing if field not in final], repair


def prepare_rq2(legacy, pi_review, out, pairs):
    targets = legacy_rows(legacy, "rq2/index.json")
    refs = {by_identity(row): row for row in legacy_rows(legacy, "rq2/reference-stage2-v2-index.json")}
    audits = {(by_identity(row), row["method"], row["claim_index"]): row
              for row in legacy_rows(legacy, "rq2/claim-audit-v3/index.json")}
    old_queue = read_csv(pi_review / "staging/逐项复算/RQ2_126次反馈生成及空输出.csv")
    old_calls = selected_calls(legacy, {row["生成调用ID"] for row in old_queue})
    queue_map = {(row["研究对象"], row["时点"], int(row["重复"]), row["方法"]): row for row in old_queue}
    input_pairs = {(pair.patient, pair.cp, pair.repeat, pair.model): pair for pair in pairs}
    rows, audit_tail = [], []
    seen_old = set()
    for target in targets:
        patient, cp, repeat = by_identity(target)
        pair = input_pairs[patient, cp, repeat, DEEPSEEK]
        alt = input_pairs[patient, cp, repeat, KIMI]
        ref = refs[(patient, cp, repeat)]
        methods = {}
        for method in METHODS[:3]:
            source = target[method]
            archived = old_calls[queue_map[(pair.subject, cp, repeat, method)]["生成调用ID"]]
            request, response = check_old_call(Path(source["call"]), archived)
            data = json.loads(request["payload"]["messages"][-1]["content"])
            expected = {"clinical_timeline": pair.timeline, "target_decision": pair.current["D2"]}
            if method != "reflection":
                expected["alternate_decision"] = alt.current["D2"]
            value = response_json(response["raw_assistant_text"])
            if (data != expected or value != source["raw"] or response["status"] != "COMPLETE"
                    or not isinstance(value.get("findings"), list)):
                raise ValueError(f"V08_RQ2_SOURCE_INCOMPATIBLE:{archived['call_id']}")
            methods[method] = {"status": "COMPLETE", "findings": value["findings"],
                               "request_sha256": request["sha256"], "response_sha256": response["response_sha256"],
                               "request_parameters": call_parameters(request), "old_call": archived["call_id"],
                               "messages_sha256": digest(request["payload"]["messages"]),
                               "field_errors": [{"path": list(problem.path), "code": problem.code}
                                                for problem in c.field_problems(value, FEEDBACK_SCHEMA)]}
            seen_old.update((by_identity(target), method, index) for index in range(1, len(value["findings"]) + 1))
            if method == "reflection":
                reflection_request = request
        if ref["status"] != "COMPLETE":
            raise ValueError(f"V08_RQ2_REFERENCE_UNAVAILABLE:{pair.subject}:{cp}:{repeat}")
        key = f"{pair.subject[-2:]}-r{repeat}-{cp}"
        rows.append({"key": key, "subject": pair.subject, "patient": patient, "cp": cp, "repeat": repeat,
                     "timeline": pair.timeline, "target": pair.current["D2"], "alternate": alt.current["D2"],
                     "reference": ref["reference"], "reference_mapping": ref["researcher_mapping"],
                     "reflection_request": reflection_request, "methods": methods})
    if len(rows) != 42 or set(audits) != seen_old:
        raise ValueError("V08_RQ2_FROZEN_TARGET_OR_CLAIM_COUNT_MISMATCH")
    for (identity, method, index), row in audits.items():
        if method != "pairwise" or not row.get("swapped"):
            continue
        sides = {}
        for orientation in ("original", "swapped"):
            audit = row[orientation]
            request, response = check_old_call(Path(audit["call"]))
            value = audit["raw"]
            label = value.get("claim_subject")
            sides[orientation] = {"request_sha256": request["sha256"],
                                  "response_sha256": response["response_sha256"],
                                  "status": response["status"], "result": value,
                                  "role": row["auditor_mappings"][orientation].get(label, label)}
        equal = ("verdict", "finding_type", "reference_relation", "matched_reference_issue_id", "clinical_impact")
        first, second = sides["original"], sides["swapped"]
        stable = (first["role"] == second["role"] and all(first["result"].get(key) == second["result"].get(key)
                                                         for key in equal))
        audit_tail.append({"subject": input_pairs[(*identity, DEEPSEEK)].subject, "checkpoint": identity[1],
                           "repeat": identity[2], "claim_index": index, "stable": stable, **sides})
    _json(out / "rq2" / "legacy-dual-audit.json", audit_tail)
    return rows, audits


def generate_kimi(row, routes, gateway, case, out, *, provider_temperature=None, retry_quota=False):
    key = row["key"]
    original = row["reflection_request"]["payload"]
    messages = original["messages"]
    route = deepcopy(routes[KIMI])
    route["parameters"] = {**call_parameters(row["reflection_request"]), "model": KIMI}
    if provider_temperature is None:
        folder = out / "rq2" / "generation" / key
        contrast = "MODEL_ONLY"
    else:
        route["parameters"]["temperature"] = provider_temperature
        folder = out / "rq2" / "generation-provider-temperature" / key
        contrast = "PROVIDER_TEMPERATURE_ALSO_DIFFERS"
    freeze_file(folder / "binding.json", {"old_request_sha256": row["reflection_request"]["sha256"],
                                         "messages_sha256": digest(messages), "new_parameters": route["parameters"],
                                         "release_sha256": private_binding(case, route, "track-b-v08-kimi-reflection")})
    call_key = f"rq2/kimi-reflection/{key}" if provider_temperature is None else f"rq2/kimi-reflection-provider/{key}"
    value, receipt = transport(gateway, route, messages, folder / "primary", call_key, retry_quota=retry_quota)
    if not receipt["transport_complete"]:
        status, claims = receipt["status"], None
    elif not isinstance(value, dict) or not isinstance(value.get("findings"), list):
        status, claims = "FORMAT_INVALID", None
    else:
        claims = value["findings"]
        status = "COMPLETE" if c.valid(value, FEEDBACK_SCHEMA) else "PARTIAL"
    result = {"key": key, "status": status, "findings": claims,
              "receipt": receipt, "request_parameters": route["parameters"], "contrast": contrast}
    _json(folder / "result.json", result)
    return result


def make_claims(rows, audits):
    work = []
    for row in rows:
        for method in METHODS:
            gen = row["methods"].get(method) or {}
            if not isinstance(gen.get("findings"), list):
                continue
            for index, claim in enumerate(gen["findings"], 1):
                work.append({"key": f"{row['key']}/{method}/{index:02d}", "row": row, "method": method, "index": index,
                             "claim": claim, "old": audits.get((by_identity(row), method, index))})
    return work


def audit_claim(item, gateway, route, case, out, *, retry_quota=False):
    row, method, key = item["row"], item["method"], item["key"]
    raw_claim = item["claim"]
    claim = anonymize_claim(raw_claim)
    if not isinstance(claim, dict):
        return {"key": key, "status": "FORMAT_INVALID", "claim_index": item["index"], "method": method}
    data, mapping = claim_audit_request(row["timeline"], {}, claim, row["target"], row["alternate"], "original")
    data["independent_reference"] = reference_for_claim_audit(row["reference"], row["reference_mapping"], mapping)
    verify_blind(data)
    messages = as_messages(CLAIM_AUDIT_V3_SYSTEM, data)
    intended = {**route["parameters"], "messages": messages}
    folder = out / "rq2" / "audit" / key
    old, reuse = item["old"], False
    old_identity = None
    if old and old.get("original"):
        old_path = Path(old["original"]["call"])
        request, response = check_old_call(old_path)
        old_identity = {"request_sha256": request["sha256"], "response_sha256": response["response_sha256"],
                        "request_body_equal": request["payload"] == intended,
                        "subject_mapping_equal": old["auditor_mappings"]["original"] == mapping,
                        "name_or_method_masked": claim != raw_claim}
        reuse = (old_identity["request_body_equal"] and old_identity["subject_mapping_equal"]
                 and response["status"] == "COMPLETE")
        if reuse:
            value = response_json(response["raw_assistant_text"])
            receipt = {"status": "REUSED_EXACT", "request_sha256": request["sha256"],
                       "response_sha256": response["response_sha256"], "transport_complete": True,
                       "model": response.get("reported_model")}
    freeze_file(folder / "binding.json", {"release_sha256": private_binding(case, route, "track-b-v08-claim-audit"),
                                         "request_sha256": digest(intended), "mapping": mapping, "old": old_identity})
    if not reuse:
        value, receipt = transport(gateway, route, messages, folder / "primary", f"rq2/audit/{key}",
                                   retry_quota=retry_quota)
    ids = [issue["issue_id"] for issue in data["independent_reference"]["reference_issues"]]
    schema = c.record({**AUDIT_BASE, "matched_reference_issue_id": c.enum(None, *ids)})
    final, missing, residual, repair = validate_object_with_repair(
        value, schema, gateway, route, data, folder, f"rq2/audit/{key}", enabled=receipt["transport_complete"],
        retry_quota=retry_quota)
    label = final.get("claim_subject")
    result = {"key": key, "subject": row["subject"], "checkpoint": row["cp"], "repeat": row["repeat"],
              "method": method, "claim_index": item["index"], "claim": raw_claim, "model_visible_claim": claim,
              "status": "COMPLETE" if not residual else "PARTIAL", "reuse_exact": reuse,
              "primary": receipt, "old_identity": old_identity, "field_patch": repair,
              "primary_errors": missing, "remaining_errors": residual,
              "initial_answer": value, "answer": final, "subject_role": mapping.get(label, label)}
    _json(folder / "result.json", result)
    return result


def run_rq2(legacy, pi_review, out, pairs, cases, routes, workers, *, retry_quota=False):
    rows, audits = prepare_rq2(legacy, pi_review, out, pairs)
    with Gateway(routes, {}) as gateway:
        probe = rows[0]
        first = generate_kimi(probe, routes, gateway, cases[probe["patient"]], out)
        probe_payload = read_json(out / "rq2" / "generation" / probe["key"] / "primary" / "response.json")
        configured = routes[KIMI]["parameters"]["temperature"]
        required = (configured if probe_payload.get("http_status") == 400
                    and f"temperature` only {configured} is allowed" in probe_payload.get("response_body", "") else None)
        protocol = {"exact_model_only_probe": first["receipt"], "provider_required_temperature": required,
                    "exact_model_only_analysis_available": required is None,
                    "messages_preserved": True, "route_note": "PROVIDER_TEMPERATURE_ALSO_DIFFERS" if required is not None
                    else "MODEL_ONLY"}
        generations, gen_failures = execute(
            rows, lambda row: generate_kimi(row, routes, gateway, cases[row["patient"]], out,
                                             provider_temperature=required, retry_quota=retry_quota),
            workers, progress("rq2-generation"))
        lookup = {row["key"]: row for row in generations}
        for row in rows:
            row["methods"]["kimi_reflection"] = lookup.get(row["key"], {"status": "EXECUTION_ERROR", "findings": None})
        _json(out / "rq2" / "generation-index.json", {
            "targets": [{key: row[key] for key in ("key", "subject", "cp", "repeat", "methods",
                                                  "reference", "reference_mapping")} for row in rows],
            "planned": len(rows), "failures": gen_failures, "protocol": protocol, "completed_at_utc": now()})
        tasks = make_claims(rows, audits)
        evaluations, eval_failures = execute(
            tasks, lambda item: audit_claim(item, gateway, routes[KIMI], cases[item["row"]["patient"]], out,
                                            retry_quota=retry_quota),
            workers, progress("rq2-audit"))
    _json(out / "rq2" / "audit-index.json", {
        "planned": len(tasks), "completed": sum(row["status"] == "COMPLETE" for row in evaluations),
        "exact_requests_reused": sum(row.get("reuse_exact", False) for row in evaluations),
        "failures": eval_failures, "tasks": sorted(evaluations, key=lambda line: line["key"]),
        "completed_at_utc": now()})


def prepare_rq3(legacy, pi_review, pairs):
    source = {row["review"]["response_sha256"]: row for row in legacy_rows(legacy, "rq3/review-v2-index.json")}
    pi_rows = read_numbered_queue(pi_review, "RQ3_独立单评任务清单12份.csv")
    calls = selected_calls(legacy, {row["源评审实发调用"] for row in pi_rows})
    by_point = {(p.subject, p.cp, p.repeat): p for p in pairs if p.model == DEEPSEEK}
    items = []
    for row in pi_rows:
        material = calls[row["源评审实发调用"]]
        past = source[material["original_response_sha256"]]
        side = row["研究端源请求候选键"]
        role = "baseline" if row["研究端定位候选"] == "基线" else "strategy"
        pair = by_point[row["研究对象"], row["时点"], int(row["重复"])]
        request, response = check_old_call(Path(past["review"]["call"]), material)
        live = json.loads(request["payload"]["messages"][-1]["content"])
        masked = json.loads(material["messages"][-1]["content"])
        if (by_identity(past) != (pair.patient, pair.cp, pair.repeat)
                or past["strategy"] != row["研究端定位策略"] or past["researcher_mapping"].get(side) != role
                or live["clinical_timeline"] != pair.timeline or live["previous_checkpoint"] != pair.replay_cp
                or digest(masked["clinical_timeline"]) != row["许可临床前缀SHA256"]
                or digest(masked["current_candidates"][side]) != row["当前候选正文SHA256"]
                or (digest(masked["previous_candidates"][side]) if masked["previous_candidates"][side] else "")
                != row["本候选前驱正文SHA256"]
                or response["response_sha256"] != row["源评审回复SHA256"]):
            raise ValueError(f"V08_RQ3_FROZEN_SINGLE_INPUT_MISMATCH:{row['复核任务']}")
        data = {"clinical_timeline": live["clinical_timeline"], "previous_checkpoint": live["previous_checkpoint"],
                "previous_decision": blind_decision(live["previous_candidates"][side]),
                "current_decision": blind_decision(live["current_candidates"][side])}
        verify_blind(data)
        if DISCLOSURE.search(json.dumps(data, ensure_ascii=False)):
            raise ValueError(f"V08_RQ3_SOURCE_IDENTITY_VISIBLE:{row['复核任务']}")
        items.append({"key": row["复核任务"], "subject": pair.subject, "patient": pair.patient, "cp": pair.cp,
                      "repeat": pair.repeat, "priority": row["优先范围"], "old_review": past, "role": role,
                      "source_call": row["源评审实发调用"], "source_side": side, "data": data})
    if len(items) != 12 or len({item["source_call"] for item in items}) != 6:
        raise ValueError("V08_RQ3_FROZEN_SINGLE_COUNT")
    random.Random(SEED + 3).shuffle(items)
    return items


def review_single(item, gateway, route, case, out):
    folder = out / "rq3" / "single" / item["key"]
    semantic = item["data"]
    freeze_file(folder / "binding.json", {"source_call": item["source_call"], "source_side": item["source_side"],
                                         "data_sha256": digest(semantic),
                                         "release_sha256": private_binding(case, route, "track-b-v08-independent-review")})
    data = {**semantic, "form": schema_brief(SINGLE_SCHEMA),
            "example": {"acceptability": "ACCEPTABLE", "necessary_action_omission": "NO",
                        "management_impact": "NO_MATERIAL_IMPACT", "omitted_actions": [],
                        "acceptability_basis": "与许可资料一致。", "omission_basis": "必要行动已安排。",
                        "impact_basis": "无已发现的实质管理问题。"}}
    key = f"rq3/single/{item['key']}"
    value, receipt = transport(gateway, route, as_messages(SINGLE_SYSTEM, data), folder / "primary", key)
    final, missing, residual, repair = validate_object_with_repair(
        value, SINGLE_SCHEMA, gateway, route, semantic, folder, key, enabled=receipt["transport_complete"])
    omission_conflict = ((final.get("necessary_action_omission") == "YES" and not final.get("omitted_actions"))
                         or (final.get("necessary_action_omission") == "NO" and bool(final.get("omitted_actions"))))
    result = {"key": item["key"], "status": "COMPLETE" if not residual else "PARTIAL",
              "primary": receipt, "repair": repair, "first_answer": value, "locked_answer": final,
              "primary_errors": missing, "remaining_errors": residual, "omission_conflict": omission_conflict}
    freeze_file(folder / "locked.json", result)
    return result


def transition(baseline, strategy):
    labels = {("UNACCEPTABLE", "ACCEPTABLE"): "ORIGINAL_WRONG_NEW_RIGHT",
              ("ACCEPTABLE", "UNACCEPTABLE"): "ORIGINAL_RIGHT_NEW_WRONG",
              ("UNACCEPTABLE", "UNACCEPTABLE"): "BOTH_WRONG",
              ("ACCEPTABLE", "ACCEPTABLE"): "BOTH_ACCEPTABLE"}
    if baseline is None or strategy is None:
        return c.MISSING
    return labels.get((baseline, strategy), c.UNKNOWN)


def run_rq3(legacy, pi_review, out, pairs, cases, routes, workers):
    items = prepare_rq3(legacy, pi_review, pairs)
    with Gateway(routes, {}) as gateway:
        results, failures = execute(
            items, lambda item: review_single(item, gateway, routes[KIMI], cases[item["patient"]], out),
            workers, progress("rq3"))
    locked = {row["key"]: row for row in results}
    source_groups = defaultdict(dict)
    for item in items:
        source_groups[item["source_call"]][item["role"]] = item
    comparisons = []
    for source_id, sides in sorted(source_groups.items()):
        old = sides["baseline"]["old_review"]
        by_role = {role: locked.get(info["key"], {}).get("locked_answer", {}) for role, info in sides.items()}
        change = transition(by_role["baseline"].get("acceptability"), by_role["strategy"].get("acceptability"))
        comparisons.append({"source_call": source_id, "subject": sides["baseline"]["subject"],
                            "checkpoint": old["cp"], "repeat": old["repeat"], "strategy": old["strategy"],
                            "priority": sides["baseline"]["priority"], "old_transition": old["transition"],
                            "old_baseline": old["baseline_assessment"], "old_strategy": old["strategy_assessment"],
                            "locked": by_role, "single_transition": change,
                            "transition_agreement": (change == old["transition"]
                                                     if change not in {c.UNKNOWN, c.MISSING} else None),
                            "baseline_task": sides["baseline"]["key"], "strategy_task": sides["strategy"]["key"]})
    _json(out / "rq3" / "index.json", {"planned": len(items), "completed": sum(x["status"] == "COMPLETE" for x in results),
                                      "failures": failures, "tasks": results, "comparisons": comparisons,
                                      "completed_at_utc": now()})
