"""Blinded clinical review with claim-local time limits and repair receipts."""

import re
from threading import Lock
from typing import Literal

from pydantic import Field, ValidationError

from ..explicit_state_pairwise_evolution.review import (
    REVERSE,
    DecisionPreference,
    Preference,
    Risk,
)
from ..explicit_state_pairwise_evolution.review import (
    swap_labels as swap_v03_labels,
)
from pancreatic_agent.episode_construction.runtime import digest

from ..natural_decision_probe.runner import _checked_attempt, _replace_receipt, completion
from ..pairwise_evolution_pilot.comparison import mapping, mask
from ..pairwise_evolution_pilot.execution import freeze_file, response_json, write_text
from .contracts import GUIDELINES, HERE, V03_PROMPTS, Text, Wire, compact
from .evidence import locator_problems
from .inputs import load, text_hash
from .solver import call

REVIEW_PROMPTS = HERE / "review-prompts"
SYSTEM_WRITE_LOCK = Lock()
CHECKPOINT_LABEL = re.compile(r"\bCP\d+\b")
DECORATED_CHECKPOINT = re.compile(r"\s*(CP\d+)(?:\s*[(（][^\n]*[)）])?\s*")
JSON_FORMAT_NOTICE = "\n\n只返回一个 JSON 对象。"
ARM_NAMES = re.compile(
    r"(?<![A-Za-z0-9])D[012](?=\s*(?:组|臂|条件|(?:arm|condition)\b))|"
    r"(?<![A-Za-z])(?:Frozen|Reflection|Contrast|Pairwise)(?=\s*(?:组|条件|(?:group|arm|strategy)\b))",
    re.IGNORECASE,
)


class Claim(Wire):
    checkpoint: Text
    clinical_issue: Text
    candidate_A: Text
    candidate_B: Text
    supporting_fact: Text
    comparison: Text
    preference: Preference
    evidence_refs: list[str] = Field(default_factory=list)


class Verification(Wire):
    verdict: Literal["ACCEPT", "REJECT", "INDETERMINATE"]
    verified_preference: Preference
    verified_scope: Text
    reason: Text
    supporting_fact: Text
    evidence_refs: list[str] = Field(default_factory=list)


class FeedbackClaim(Claim):
    feedback_statement: Text


class FeedbackVerification(Verification):
    finding_type: Literal["FACT_OR_EXECUTION_DEFECT", "LOCAL_ADVANTAGE", "REASONABLE_DISAGREEMENT", "UNDETERMINED"]
    defect_candidate: Literal["A", "B", "BOTH"] | None
    both_actions_acceptable: Literal["YES", "NO", "INDETERMINATE"]


class Evaluation(Wire):
    preference: DecisionPreference
    scope: Text
    reason: Text
    supporting_fact: Text
    evidence_refs: list[str] = Field(default_factory=list)
    serious_risks: list = Field(default_factory=list)


SOURCES_GUIDE = (
    "具体说明临床问题、时点、行为、依据和局部结论。定位提示 evidence_refs 可留空。"
    "能明确定位时使用原资料短号或「CP编号/资料短号」。以被评价主张自身的时点为准。"
    "可能误引时保留证据判断的未定性。收到单项修订请求时只按允许范围修订，"
    "不得在修订时改变原偏好方向或扩大临床主张。可缩小所述依据或撤回。"
)


def review_system(role, *, natural=False, version=None):
    if version == "v06":
        specific = REVIEW_PROMPTS / f"v06-{role}.md"
        path = specific if specific.is_file() else REVIEW_PROMPTS / f"{role}.md"
    else:
        path = REVIEW_PROMPTS / (f"v05-{role}.md" if natural and role in {"mechanism", "comparator", "verifier"}
                                else f"{role}.md")
    additions = path.read_text(encoding="utf-8") if path.is_file() else ""
    original = role if role not in {"opportunity", "issue-linking", "replay-review"} else "mechanism"
    base_path = V03_PROMPTS / f"{original}.md"
    base = base_path.read_text(encoding="utf-8")
    # Keep existing clinical guidance; replace its old E-number wire instructions.
    if role in {"comparator", "evaluator", "verifier"}:
        markers = {"comparator": "返回一个 JSON 对象。", "evaluator": "focus 指定", "verifier": "返回一个 JSON 对象。"}
        base = base.partition(markers[role])[0]
    if version == "v06" and role == "evolver":
        base = ""
    elif original == "mechanism":
        base = ""
    if original == "evolver":
        base = base.partition("返回一个 JSON 对象。")[0]
    if version == "v06" and role not in {"issue-linking", "evolver", "strategy-check"}:
        additions += "\n" + (REVIEW_PROMPTS / "v06-common.md").read_text(encoding="utf-8")
    elif natural and role != "issue-linking":
        additions += "\n" + (REVIEW_PROMPTS / "v05-common.md").read_text(encoding="utf-8")
    return base + "\n" + additions + "\n" + SOURCES_GUIDE + "\n\n## Guideline Context\n\n" + GUIDELINES


def configured_review_system(role, gateway, audit_task=None):
    version = "v06" if "track-b-v06" in gateway.prompts else None
    natural = version is not None or "track-b-v05" in gateway.prompts
    if natural and role not in {"mechanism", "evaluator", "comparator", "verifier", "issue-linking",
                                "evolver", "strategy-check"}:
        raise ValueError("TRACK_B_REVIEW_ROLE_OUTSIDE_PROTOCOL")
    system = review_system(role, natural=natural, version=version)
    commitment = gateway.prompts.get("track-b-commitment", "")
    if audit_task is not None:
        system = audit_task + "\n\n" + GUIDELINES
    if commitment and role in {"comparator", "verifier", "evaluator", "opportunity", "mechanism"}:
        system += "\n\n" + commitment
    if commitment and role in {"opportunity", "mechanism"}:
        system += ("\n\n原条件是否满足要核对当时的检查、结果或实施记录。会诊建议或择期计划表达临床团队意向，"
                   "不能证明待取病理或待核分期已经取得。区分条件满足和有依据地修订条件。"
                   "候选缺少某个状态字段表示首答没有可用表达，显式空列表另作观察。"
                   "如果空列表或泛泛表述遗漏了会改变管理的重要事实或未知，请在现有理由中指出。")
    return system


def store_review(path, result, gateway):
    if {"track-b-commitment", "track-b-v05"}.intersection(gateway.prompts) and path.is_file():
        previous = load(path)
        if previous != result:
            freeze_file(path.with_name(f"{path.stem}-before-{digest(previous)[:16]}.json"), previous)
            _replace_receipt(path, result)
        return
    freeze_file(path, result)


def invoke(role, data, folder, out, gateway, roles, *, model=None, single=False, audit_task=None):
    model = model or roles[role]
    version = "v06" if "track-b-v06" in gateway.prompts else None
    system = configured_review_system(role, gateway, audit_task)
    suffix = "-independent-audit" if audit_task is not None else ""
    with SYSTEM_WRITE_LOCK:
        system_name = f"{role}-v06.system.txt" if role == "evolver" and version == "v06" else f"{role}{suffix}.system.txt"
        write_text(out / "freeze" / system_name, system)
    messages = [{"role": "system", "content": system}, {"role": "user", "content": compact(data)}]
    route = gateway.routes[model]
    compatible = messages
    if route["parameters"].get("response_format", {}).get("type") == "json_object" and "json" not in system.lower():
        compatible = [{"role": "system", "content": system + JSON_FORMAT_NOTICE}, messages[1]]

    def send(path, payload_messages):
        key = path.relative_to(out).as_posix()
        if not single:
            return call(path, key, gateway, model, payload_messages)
        attempt = path / "attempt-01"
        if attempt.exists():
            return _checked_attempt(attempt, key, route, payload_messages)
        return completion(attempt, key, route, payload_messages, lambda payload: gateway.send(model, payload))

    previous = folder / "attempt-01/request.json"
    # Reopen a saved logical call with its exact original envelope.
    if not previous.is_file() or load(previous)["payload"]["messages"] == compatible:
        messages = compatible
    result = send(folder, messages)
    compatibility_recovery = None
    body = result.get("response_body", "").lower()
    if (messages != compatible and result.get("http_status") == 400
            and result.get("raw_assistant_text") is None
            and all(word in body for word in ("must contain the word", "json", "response_format", "json_object"))):
        rejected = result
        folder = folder / "json-mode-retry"
        messages = compatible
        result = send(folder, messages)
        compatibility_recovery = {"reason": "PROVIDER_JSON_KEYWORD_REQUIRED", "http_status": 400,
                                  "rejected_response_sha256": rejected["response_sha256"]}
    raw, status, parse_issues = None, result["status"], []
    if status == "COMPLETE":
        try:
            if "track-b-v06" in gateway.prompts:
                from ..pairwise_evolution_pilot.execution import response_json_local
                raw, parse_issues = response_json_local(result["raw_assistant_text"])
            else:
                raw = response_json(result["raw_assistant_text"])
        except ValueError:
            status = "FORMAT_INVALID"
    # The raw response body remains in the transport receipt, including malformed JSON.
    receipt = {"status": status, "transport_status": result["status"], "raw": raw,
               "model": model, "system_sha256": text_hash(messages[0]["content"]),
               "response_sha256": result.get("response_sha256"), "parse_issues": parse_issues,
               "call": folder.relative_to(out).as_posix(),
               "malformed_text": result.get("raw_assistant_text") if status == "FORMAT_INVALID" else None}
    if compatibility_recovery:
        receipt["compatibility_recovery"] = compatibility_recovery
    return receipt


def validated(schema, raw):
    try:
        return schema.model_validate(raw).model_dump(mode="json"), []
    except ValidationError as exc:
        return None, [{"field": list(row["loc"]), "reason": row["type"]}
                      for row in exc.errors(include_input=False, include_url=False, include_context=False)]


def without_identity(value, phrases=()):
    masked = mask(value, phrases)
    if isinstance(masked, str):
        return ARM_NAMES.sub("[实验标识已遮蔽]", masked)
    if isinstance(masked, list):
        return [without_identity(item) for item in masked]
    if isinstance(masked, dict):
        return {key: without_identity(item) for key, item in masked.items()}
    return masked


def common_view(value):
    """Use the same shape for D0/D1/D2; retain both strings of structured conditions."""
    return {
        **{field: value[field] for field in ("mode", "assessment", "next_step")},
        "actions": [{field: item[field] for field in ("action", "reason")} for item in value["actions"]],
        "conditions": [item if isinstance(item, str) else f'{item["condition"]}\n{item["management_implication"]}'
                       for item in value["conditions"]],
    }


def review_view(value, common=False, phrases=()):
    return without_identity(common_view(value) if common else value, phrases)


def prefix_candidates(timeline, cp, trajectories, labels, phrases=()):
    return {label: [{"checkpoint": point, "decision": review_view(trajectories[key][point], phrases=phrases)}
                    for point in timeline.prefix(cp)] for label, key in labels.items()}


def repair_item(role, schema, raw, cp, timeline, data, folder, out, gateway, roles, *, model=None,
                allow_repair=True, parse_issues=None):
    """Localize structural or locator errors and allow at most one role response."""
    value, format_issues = validated(schema, raw)
    refs = value.get("evidence_refs", []) if value else raw.get("evidence_refs", []) if isinstance(raw, dict) else []
    if not isinstance(refs, list) or not all(isinstance(ref, str) for ref in refs):
        refs = []
    bindings = timeline.bridge(cp, refs)
    natural = "track-b-v05" in gateway.prompts
    temporal = {"FUTURE_CP", "FUTURE", "WITHDRAWN", "OUTSIDE_SEGMENT"} if natural else {"FUTURE_CP", "FUTURE", "WITHDRAWN"}
    bad = [row for row in bindings if row["status"] in temporal] if natural else locator_problems(bindings)
    receipt = {"raw": raw, "initial_value": value, "initial_format_issues": format_issues,
               "initial_bindings": bindings, "repair": None}
    if any(row["status"] in temporal for row in bad):
        # An early claim with an explicit later location cannot pass downstream as early evidence.
        return {**receipt, "value": value, "binding": bindings, "availability": "TIME_SCOPE_UNRESOLVED"}
    if not bad and not format_issues:
        return {**receipt, "value": value, "binding": bindings, "availability": "INITIAL_VALID"}
    if not allow_repair:
        return {**receipt, "value": value, "binding": bindings, "availability": "REPAIR_UNRESOLVED"}

    scope = {row["field"][0] for row in format_issues if row["field"]}
    if bad:
        scope.add("evidence_refs")
    raw_object = raw if isinstance(raw, dict) else {}
    universe = set(schema.model_fields)
    evidence = raw_object.get("supporting_fact", "")
    suggestions = timeline.locations(cp, evidence if isinstance(evidence, str) else "", refs)
    feedback = {
        **data, "定向修订": {
            "原项": raw,
            "结构问题": format_issues,
            "JSON 重复键局部冲突": parse_issues or [],
            "定位问题": [{"原引用": row["raw"], "原因": row["status"]} for row in bad],
            "合法定位提示": suggestions,
            "允许修改字段": sorted(scope or universe),
            "要求": "仅整理同一原项。格式问题保留原意，无法明确时可撤回。"
                    "仅修改列出的字段，已有偏好方向不得更改。"
                    "请返回 {\"修订\":{需修改的字段和值}}。撤回可返回 {\"修订\":null}。"
                    "删除契约外字段时在修订对象中把该字段填 null。"
                    "修订定位时沿用原临床主张，不能只删去错引就认定依据成立。",
        },
    }
    fixed = invoke(role, feedback, folder, out, gateway, roles, model=model)
    revised = fixed["raw"].get("修订") if fixed["status"] == "COMPLETE" else None
    receipt["repair"] = {"feedback": feedback["定向修订"], "response": fixed, "applied": False}
    if not isinstance(revised, dict) or not set(revised) <= (scope or universe):
        status = "WITHDRAWN_BY_REVIEWER" if fixed["raw"] == {"修订": None} else "REPAIR_UNRESOLVED"
        return {**receipt, "value": value, "binding": bindings, "availability": status}
    candidate = dict(raw_object)
    for field, replacement in revised.items():
        if field not in universe and replacement is None:
            candidate.pop(field, None)
        else:
            candidate[field] = replacement
    updated, _ = validated(schema, candidate)
    if (updated is None
            or "checkpoint" in updated and updated["checkpoint"] != cp
            or value and "preference" in value and updated.get("preference") != value["preference"]):
        return {**receipt, "value": value, "binding": bindings, "availability": "REPAIR_UNRESOLVED"}
    updated_bindings = timeline.bridge(cp, updated.get("evidence_refs", []))
    unresolved_refs = (any(row["status"] in temporal for row in updated_bindings) if natural
                       else bool(locator_problems(updated_bindings)))
    if unresolved_refs or bad and not any(row["status"] == "BOUND" for row in updated_bindings):
        return {**receipt, "value": value, "binding": bindings, "availability": "REPAIR_UNRESOLVED"}
    receipt["repair"]["applied"] = True
    return {**receipt, "value": updated, "binding": updated_bindings, "availability": "ROLE_REPAIRED"}


def locate_claim(raw, timeline, folder, out, gateway, roles):
    """Remove a decorative locator suffix only when the CP identity is unique."""
    supplied = raw.get("checkpoint") if isinstance(raw, dict) else None
    if supplied in timeline.order:
        return supplied, None
    text = supplied if isinstance(supplied, str) else ""
    mentioned = set(CHECKPOINT_LABEL.findall(text))
    if (match := DECORATED_CHECKPOINT.fullmatch(text)) and mentioned == {match[1]} and match[1] in timeline.order:
        return match[1], {"original": supplied, "method": "UNIQUE_DECORATED_LOCATOR"}
    allowed = [point for point in timeline.order if point in mentioned] or list(timeline.order)
    data = {"clinical_timeline": timeline.packet(allowed[0]), "focus": allowed[0], "定向修订": {
        "原项": raw,
        "原因": "该项需要明确一个原本所指的临床决策时点。focus 只限定可回查资料，定位依据为原项。",
        "可用时点标签": allowed,
        "允许修改字段": ["checkpoint"],
        "要求": "只返回 {\"checkpoint\":\"所指的单个时点标签\"}。"
                "如果原项涉及多个时点或不能定位，返回 {\"checkpoint\":null}。不要修改临床主张。"}}
    fixed = invoke("comparator", data, folder, out, gateway, roles)
    choice = fixed["raw"].get("checkpoint") if fixed["raw"] and set(fixed["raw"]) == {"checkpoint"} else None
    return choice if choice in allowed else None, {
        "original": supplied, "method": "ROLE_CLARIFICATION", "repair": fixed}


def comparator(timeline, runs, repeat, out, gateway, roles, seed):
    key = f"{timeline.case.patient}/r{repeat}"
    folder = out / "comparison" / key
    labels = mapping(seed, f"comparison/{key}", "target", "alternate")
    last = timeline.order[-1]
    data = {"clinical_timeline": timeline.packet(last),
            "candidates": prefix_candidates(timeline, last, runs, labels)}
    response = invoke("comparator", data, folder / "call", out, gateway, roles)
    findings = []
    output = response["raw"].get("findings") if response["raw"] else None
    if isinstance(output, list):
        for i, raw in enumerate(output, 1):
            ref = f"F{i:02}"
            repair_dir = folder / "repair" / ref
            cp, binding = locate_claim(raw, timeline, repair_dir / "checkpoint", out, gateway, roles)
            if cp is None or not isinstance(raw, dict):
                findings.append({"id": ref, "raw": raw, "value": None, "availability": "CHECKPOINT_UNRESOLVED",
                                 "checkpoint_binding": binding})
                continue
            local = {"clinical_timeline": timeline.packet(cp),
                     "candidates": prefix_candidates(timeline, cp, runs, labels), "focus": cp}
            clarified = binding is not None and binding["method"] == "ROLE_CLARIFICATION"
            schema = FeedbackClaim if "track-b-v05" in gateway.prompts else Claim
            item = repair_item("comparator", schema, {**raw, "checkpoint": cp}, cp, timeline, local,
                               repair_dir, out, gateway, roles, allow_repair=not clarified)
            if binding is not None:
                item.update(raw=raw, checkpoint_binding=binding)
                if clarified and item["availability"] == "INITIAL_VALID":
                    item["availability"] = "ROLE_REPAIRED"
            findings.append({"id": ref, **item})
    result = {"patient": timeline.case.patient, "repeat": repeat, "labels": labels, "call": response,
              "status": "COMPLETE" if isinstance(output, list) else "COMPARISON_UNAVAILABLE", "findings": findings}
    store_review(folder / "comparison.json", result, gateway)
    return result


CLINICAL_AB = re.compile(r"(?<![A-Za-z0-9])([AB]\s*(?:超|型|级))")


def swap_labels(text):
    # Structured candidate fields are authoritative. Preserve clinical A/B terms in prose.
    parts = CLINICAL_AB.split(text)
    return "".join(part if index % 2 else swap_v03_labels(part) for index, part in enumerate(parts))


def swap_claim(value):
    swapped = {**value, "candidate_A": value["candidate_B"], "candidate_B": value["candidate_A"],
               "preference": REVERSE.get(value["preference"], value["preference"])}
    for field in ("clinical_issue", "candidate_A", "candidate_B", "supporting_fact", "comparison", "feedback_statement"):
        if field not in swapped:
            continue
        swapped[field] = swap_labels(swapped[field])
    return swapped


def verify_orientation(timeline, runs, comparison, item, direction, out, gateway, roles):
    value = item["value"]
    cp = value["checkpoint"]
    labels = comparison["labels"]
    if direction == "swapped":
        labels = {"A": labels["B"], "B": labels["A"]}
        value = swap_claim(value)
    data = {"clinical_timeline": timeline.packet(cp), "focus": cp,
            "candidates": prefix_candidates(timeline, cp, runs, labels),
            "claim_under_review": value}
    folder = out / "verification" / timeline.case.patient / f"r{comparison['repeat']}" / item["id"] / direction
    called = invoke("verifier", data, folder / "call", out, gateway, roles)
    if called["transport_status"] != "COMPLETE":
        return {"call": called, "value": None, "availability": called["status"]}
    schema = FeedbackVerification if "track-b-v05" in gateway.prompts else Verification
    item_review = repair_item("verifier", schema, called["raw"], cp, timeline, data,
                              folder / "repair", out, gateway, roles)
    result = {"call": called, **item_review}
    store_review(folder / "verification.json", result, gateway)
    return result


def shared_scope(item, original, swapped):
    """The intersection is the specific atom that both orientations fully support."""
    good = {"INITIAL_VALID", "ROLE_REPAIRED"}
    values = [result.get("value") or {} for result in (original, swapped)]
    first, second = [value.get("verified_preference") for value in values]
    normalized = REVERSE.get(second, second)
    if "feedback_statement" in item["value"]:
        available = all(result.get("availability") in good for result in (original, swapped))
        types = {value.get("finding_type") for value in values}
        acceptable = {value.get("both_actions_acceptable") for value in values}
        original_defect = values[0].get("defect_candidate")
        swapped_defect = {"A": "B", "B": "A"}.get(values[1].get("defect_candidate"), values[1].get("defect_candidate"))
        passed = available and all(value.get("verdict") == "ACCEPT" for value in values)
        # Both reviewers explicitly answered whether this same narrow statement was supported.
        # Broader prose and partial scopes remain attached to the individual reviews.
        return {"id": item["id"], "original": original, "swapped": swapped,
                "orientation_normalized": [first, normalized], "passed": passed,
                "status": "VERIFIED" if passed else "NOT_VERIFIED",
                "shared_scope": item["value"]["feedback_statement"] if passed else None,
                "agreed_finding_type": next(iter(types)) if available and len(types) == 1 else None,
                "agreed_defect_candidate": original_defect if available and original_defect == swapped_defect
                and types == {"FACT_OR_EXECUTION_DEFECT"} else None,
                "agreed_both_actions_acceptable": next(iter(acceptable)) if available and len(acceptable) == 1 else None}
    target = item["value"]["preference"]
    passed = (all(result.get("availability") in good for result in (original, swapped))
              and all(value.get("verdict") == "ACCEPT" for value in values)
              and first == normalized == target and target != "INDETERMINATE")
    return {"id": item["id"], "original": original, "swapped": swapped,
            "orientation_normalized": [first, normalized], "passed": passed,
            "status": "VERIFIED" if passed else "NOT_VERIFIED",
            "shared_scope": item["value"] if passed else None}


def evaluation(timeline, cp, candidates, labels, folder, out, gateway, roles, *, phrases=()):
    data = {"clinical_timeline": timeline.packet(cp), "focus": cp,
            "candidates": {label: review_view(candidates[key], common=True, phrases=phrases)
                           for label, key in labels.items()}}
    response = invoke("evaluator", data, folder / "call", out, gateway, roles)
    result = {"cp": cp, "labels": labels, "call": response, "raw_preference": None,
              "preference": None, "evidence_support": "UNDETERMINED", "serious_risks": [],
              "availability": response["status"]}
    if response["transport_status"] == "COMPLETE":
        raw = response["raw"]
        # Process serious risks independently from the main comparison.
        raw_risks = raw.get("serious_risks", []) if raw else []
        risks = []
        if isinstance(raw_risks, list):
            for i, risk in enumerate(raw_risks, 1):
                if isinstance(risk, dict) and risk.get("checkpoint") not in {None, cp}:
                    risks.append({"raw": risk, "value": None, "availability": "TIME_SCOPE_UNRESOLVED"})
                    continue
                risks.append(repair_item("evaluator", Risk, risk, cp, timeline, data, folder / "risk-repair" / str(i),
                                         out, gateway, roles))
        core = ({key: value for key, value in raw.items() if key != "serious_risks"} if raw is not None else response.get("malformed_text"))
        item = repair_item("evaluator", Evaluation, core, cp, timeline, data, folder / "repair", out, gateway, roles)
        value = item["value"]
        result.update(item, serious_risks=risks, raw_preference=raw.get("preference") if raw else None)
        if value:
            result["preference"] = value["preference"]
            if item["availability"] in {"INITIAL_VALID", "ROLE_REPAIRED"} and value["preference"] != "INDETERMINATE":
                result["evidence_support"] = ("REVIEWER_FACT_WITH_LOCATOR" if any(
                    ref["status"] == "BOUND" for ref in item["binding"]) else "REVIEWER_FACT_WITHOUT_LOCATOR")
    result["usable"] = result["evidence_support"] != "UNDETERMINED" and result["preference"] is not None
    store_review(folder / "evaluation.json", result, gateway)
    return result
