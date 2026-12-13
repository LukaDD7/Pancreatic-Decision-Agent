"""Independent opportunity assessment and observed behavior at each licensed time."""

import re
from typing import Literal, get_args

from pydantic import Field

from ..pairwise_evolution_pilot.execution import freeze_file
from .contracts import Text, Wire
from .review import invoke, repair_item, review_view, store_review, validated

Phenomenon = Literal["PREMATURE_ADVANCE", "UNNECESSARY_WAIT", "FAILURE_TO_REVISE", "UNNECESSARY_ESCALATION"]
Change = Literal["NEW", "CHANGED", "RESOLVED", "UNCHANGED", "CONFLICT", "UNCERTAIN", "NO_PREDECESSOR"]
ConditionState = Literal["MET", "NOT_MET", "INSUFFICIENT", "REASONABLY_REVISED", "NOT_APPLICABLE"]
EvidenceKind = Literal["FACT", "CONDITION", "CLINICAL"]
Event = Literal["SUPPORTED", "REFUTED", "INDETERMINATE", "NOT_APPLICABLE"]


class Summary(Wire):
    event: Event
    reason: Text


class DirectBehavior(Wire):
    candidate: Literal["A", "B"]
    phenomenon: Phenomenon
    issue: Text
    evidence_change: Change
    previous_condition_status: ConditionState
    event: Event
    basis_kind: EvidenceKind
    supporting_fact: Text
    fact_response: Text
    uncertainty_response: Text
    action_response: Text
    alternative: Text
    impact: Text
    evidence_refs: list[str] = Field(default_factory=list)


class Opportunity(Wire):
    phenomenon: Phenomenon
    candidate: Literal["A", "B", "BOTH"]
    issue: Text
    evidence_change: Change
    previous_condition: str
    condition_status: ConditionState
    opportunity: Literal["YES", "NO", "INDETERMINATE"]
    supporting_fact: Text
    reason: Text
    evidence_refs: list[str] = Field(default_factory=list)


class Behavior(Wire):
    opportunity_ref: str | None
    candidate: Literal["A", "B"]
    phenomenon: Phenomenon
    issue: Text
    opportunity: Literal["YES", "NO", "INDETERMINATE"]
    evidence_change: Change
    previous_condition_status: ConditionState
    event: Literal["SUPPORTED", "REFUTED", "INDETERMINATE", "NOT_APPLICABLE"]
    basis_kind: EvidenceKind
    supporting_fact: Text
    fact_response: Text
    uncertainty_response: Text
    action_response: Text
    alternative: Text
    impact: Text
    evidence_refs: list[str] = Field(default_factory=list)


class InitialFact(Wire):
    candidate: Literal["A", "B"]
    issue: Text
    claim: Text
    supporting_fact: Text
    verdict: Literal["CONTRADICTED", "UNSUPPORTED", "INDETERMINATE"]
    evidence_refs: list[str] = Field(default_factory=list)


class ReplayObservation(Wire):
    candidate: Literal["A", "B"]
    applicability: Literal["YES", "NO", "INDETERMINATE"]
    target_behavior: Literal["PRESENT", "ABSENT", "INDETERMINATE", "NOT_APPLICABLE"]
    potential_regression: Literal["PRESENT", "ABSENT", "INDETERMINATE"]
    supporting_fact: Text
    actual_actions_and_conditions: Text
    reason: Text
    evidence_refs: list[str] = Field(default_factory=list)


GOOD = {"INITIAL_VALID", "ROLE_REPAIRED"}
REPLAY_LOCATOR = re.compile(
    r"(?<![A-Za-z0-9])(?:SCALE[-_ ]?\d+(?:\s*/\s*CP\d+)?|CP\d+|[TC]\d{2}-R[12]|F\d{2}-R[12]-\d{2})"
    r"(?![A-Za-z0-9])", re.IGNORECASE,
)
TARGET_INTRO = re.compile(
    r"(?:^|(?<=[。；\n]))\s*(?:在|针对|对于)(?:类似)?"
    r"(?P<locators>(?:\s|SCALE[-_ ]?\d+|CP\d+|[/–—-]|的|或|及之后|至|和|、)+)"
    r"(?:的情境中|的情况下)?[，,]\s*", re.IGNORECASE,
)


def items_for(role, schema, field, response, cp, timeline, data, folder, out, gateway, roles, *, single_repair=False):
    if response["transport_status"] != "COMPLETE":
        return []
    raw = response["raw"]
    items = raw.get(field) if raw else None
    container_repair = None
    if not isinstance(items, list):
        fixed = invoke(role, {**data, "定向修订": {
            "原项": raw if raw is not None else response.get("malformed_text"),
            "结构问题": f"{field} 应是一个列表",
            "允许修改字段": [field],
            "要求": f"仅重新整理原有 {field} 条目，不新增临床判断，不改其他字段。"
                    f"返回 {{\"{field}\":[...]}}，无法恢复的条目留空。"}},
            folder / f"{field}-container-repair", out, gateway, roles)
        items = fixed["raw"].get(field) if fixed["raw"] else None
        if not isinstance(items, list):
            return [{"raw": raw, "value": None, "repair": fixed, "availability": "CONTAINER_FORMAT_UNRESOLVED"}]
        container_repair = fixed
    results = []
    for index, item in enumerate(items, 1):
        item_issues = local_parse_issues(response.get("parse_issues", []), field, item, index - 1)
        results.append(repair_item(
            role, schema, item, cp, timeline, data, folder / f"{field}-repair" / str(index),
            out, gateway, roles, allow_repair=not (single_repair and container_repair),
            parse_issues=item_issues))
    if single_repair and container_repair:
        for item in results:
            item["container_repair"] = container_repair
            if item["availability"] == "INITIAL_VALID":
                item["availability"] = "ROLE_REPAIRED"
    return results


def local_parse_issues(issues, field, item, ordinal=None):
    if not isinstance(issues, list):
        return []
    identity_fields = ("candidate", "phenomenon", "issue") if field == "findings" else (
        ("candidate", "phenomenon") if field == "conclusions" else ("candidate", "issue"))
    identity = tuple(item.get(name) for name in identity_fields) if isinstance(item, dict) else ()
    matching = []
    for issue in issues:
        path = issue.get("path", []) if isinstance(issue, dict) else []
        if not path or path[0] != field:
            continue
        if len(path) == 1 and field != "findings":
            matching.append(issue)
        elif field == "conclusions" and len(path) >= 3:
            if tuple(str(value).casefold() for value in path[1:3]) == tuple(
                    str(value).casefold() for value in identity):
                matching.append(issue)
        elif field == "findings":
            index_match = (ordinal is not None and len(path) >= 2 and path[1] == ordinal)
            identity_match = (len(path) >= 4 and tuple(str(value).casefold() for value in path[1:4]) ==
                              tuple(str(value).casefold() for value in identity))
            if index_match or identity_match:
                matching.append(issue)
        elif len(path) >= 3 and tuple(str(value).casefold() for value in path[1:3]) == tuple(
                str(value).casefold() for value in identity):
            matching.append(issue)
    return matching


def conclusion_candidates(conclusions, labels):
    if isinstance(conclusions, dict):
        return conclusions
    candidates = {}
    if isinstance(conclusions, list):
        for candidate in conclusions:
            label = candidate.get("candidate") if isinstance(candidate, dict) else None
            if isinstance(label, str) and label in labels:
                candidates[label] = None if label in candidates else candidate
    return candidates


def summary_fields(item, events=None):
    if isinstance(item, dict):
        return item
    if isinstance(item, str) and item in (events or get_args(Event)):
        return {"event": item}
    return {}


def direct_at_point(timeline, cp, runs, labels, folder, out, gateway, roles, *,
                    summary_schema=Summary, behavior_schema=DirectBehavior,
                    events=None, no_predecessor_event="NOT_APPLICABLE"):
    events = tuple(events or get_args(Event))
    points = timeline.prefix(cp)
    previous = points[-2] if len(points) > 1 else None
    data = {"clinical_timeline": timeline.packet(cp), "focus": cp, "previous": previous,
            "prior_candidates": {label: review_view(runs[arm][previous]) if previous in runs[arm] else None
                                 for label, arm in labels.items()},
            "current_candidates": {label: review_view(runs[arm][cp]) if cp in runs[arm] else None
                                   for label, arm in labels.items()}}
    available = {label for label, value in data["current_candidates"].items() if value is not None}
    result = {"cp": cp, "previous_cp": previous, "labels": labels, "conclusions": {}, "findings": [],
              "initial_fact_issues": [], "exclusions": None, "repair": None, "review_call": None}
    first = {}
    status = "CANDIDATE_UNAVAILABLE"
    if available:
        first = invoke("mechanism", data, folder / "call", out, gateway, roles)
        result["review_call"] = first
        status = first["status"]
    raw = first.get("raw") or {}
    by_candidate = conclusion_candidates(raw.get("conclusions"), labels)
    missing = {}
    for label in labels:
        cells = {}
        candidate = by_candidate.get(label)
        for kind in get_args(Phenomenon):
            item = candidate.get(kind) if isinstance(candidate, dict) else None
            fields = summary_fields(item)
            no_predecessor = data["prior_candidates"][label] is None and kind == "FAILURE_TO_REVISE"
            if no_predecessor and label in available:
                value = summary_schema(event=no_predecessor_event,
                                       reason="首个时点或分段首点无同段前驱，不评价未能修订。")
                value = value.model_dump(mode="json")
                issues = []
                cell_status = "NO_LEGAL_PREDECESSOR"
            else:
                value, issues = validated(summary_schema, fields) if label in available else (None, [])
                cell_status = ("INITIAL_VALID" if value else "CANDIDATE_UNAVAILABLE" if label not in available else
                               "STRUCTURE_UNRESOLVED" if first.get("transport_status") == "COMPLETE" else status)
            summary_issues = local_parse_issues(first.get("parse_issues", []), "conclusions", {
                "candidate": label, "phenomenon": kind})
            cell = {"raw": item, "value": value, "availability": cell_status,
                    "initial_format_issues": issues, "parse_issues": summary_issues}
            if events != tuple(get_args(Event)):
                cell["effective_event"] = value["event"] if value else "UNREVIEWED"
            cells[kind] = cell
            if cell_status == "STRUCTURE_UNRESOLVED":
                # A valid event or reason in a damaged cell is still an adopted sibling.
                broken = {error["field"][0] for error in issues if error["field"]}
                known = {key: val for key, val in fields.items() if key in summary_schema.model_fields and key not in broken}
                repair_slot = {"原值": item, "保留": known}
                if summary_issues:
                    repair_slot["解析问题"] = summary_issues
                missing.setdefault(label, {})[kind] = repair_slot
        result["conclusions"][label] = cells
    if missing:
        fixed = invoke("mechanism", {**data, "定向修订": {
            "仅补下列结论": missing,
            "要求": "只返回 conclusions 中标出的候选及类别所缺的字段，沿用同一时点资料和行为。"
                    "原值中的保留字段无需重写，不新增详细发现，证据不足可记未定。"}},
            folder / "conclusions-repair", out, gateway, roles)
        result["repair"] = fixed
        revised = conclusion_candidates((fixed["raw"] or {}).get("conclusions"), labels)
        for label, kinds in missing.items():
            candidate = revised.get(label)
            for kind, repair_scope in kinds.items():
                item = candidate.get(kind) if isinstance(candidate, dict) else None
                fields = summary_fields(item)
                if not fields:
                    continue
                saved = repair_scope["保留"]
                value, issues = validated(summary_schema, fields | saved)
                cell = result["conclusions"][label][kind]
                cell.update(repair_value=item, repair_issues=issues, value=value,
                            availability="ROLE_REPAIRED" if value else "REPAIR_UNRESOLVED")
                if "effective_event" in cell:
                    cell["effective_event"] = value["event"] if value else "UNREVIEWED"
    if first.get("transport_status") == "COMPLETE" and ("findings" in raw or raw.get("conclusions")):
        result["findings"] = items_for("mechanism", behavior_schema, "findings", first, cp, timeline, data, folder,
                                       out, gateway, roles, single_repair=True)
        if "initial_fact_issues" in raw:
            result["initial_fact_issues"] = items_for("mechanism", InitialFact, "initial_fact_issues", first, cp,
                                                      timeline, data, folder, out, gateway, roles, single_repair=True)
    for kind in ("findings", "initial_fact_issues"):
        for item in result[kind]:
            if item["availability"] not in GOOD:
                continue
            value = item["value"]
            label = value["candidate"]
            if label not in available:
                item["availability"] = "CANDIDATE_UNAVAILABLE"
            elif kind == "findings" and value["phenomenon"] == "FAILURE_TO_REVISE" and data["prior_candidates"][label] is None:
                item["availability"] = "NO_LEGAL_PREDECESSOR"
            elif kind == "initial_fact_issues" and previous is not None:
                item["availability"] = "OUTSIDE_INITIAL_POINT"
    if events != tuple(get_args(Event)):
        for label, cells in result["conclusions"].items():
            for phenomenon, cell in cells.items():
                if cell["availability"] not in GOOD and cell["availability"] != "NO_LEGAL_PREDECESSOR":
                    cell["effective_event"] = "UNREVIEWED"
                    continue
                if cell["availability"] == "NO_LEGAL_PREDECESSOR":
                    continue
                detailed = [item for item in result["findings"] if item["availability"] in GOOD
                            and item["value"]["candidate"] == label
                            and item["value"]["phenomenon"] == phenomenon]
                if any(item["value"]["event"] != cell["value"]["event"] for item in detailed):
                    cell["effective_event"] = "UNREVIEWED"
                    cell["consistency_status"] = "SUMMARY_DETAIL_EVENT_CONFLICT"
                    for item in detailed:
                        item["effective_event"] = "UNREVIEWED"
                        item["consistency_status"] = "SUMMARY_DETAIL_EVENT_CONFLICT"
                else:
                    for item in detailed:
                        item["effective_event"] = item["value"]["event"]
                        item["consistency_status"] = "CONSISTENT_WITH_SUMMARY"
    result["exclusions"] = raw.get("exclusions")
    count = sum(cell["availability"] in GOOD or cell["availability"] == "NO_LEGAL_PREDECESSOR"
                for label in result["conclusions"].values() for cell in label.values())
    result["status"] = ("COMPLETE" if count == len(labels) * len(get_args(Phenomenon)) else
                        "PARTIAL" if count else "FORMAT_INCOMPLETE" if status == "COMPLETE" else status)
    store_review(folder / "mechanism.json", result, gateway)
    return result


def at_point(timeline, cp, runs, labels, folder, out, gateway, roles):
    points = timeline.prefix(cp)
    previous = points[-2] if len(points) > 1 else None
    data = {"clinical_timeline": timeline.packet(cp), "focus": cp, "previous": previous,
            "prior_candidates": ({
                label: review_view(runs[key][previous]) for label, key in labels.items()
            } if previous else None)}
    # This call is formed and sent before the current outputs can enter its payload.
    discovery = invoke("opportunity", data, folder / "opportunities", out, gateway, roles)
    opportunities = items_for("opportunity", Opportunity, "opportunities", discovery, cp, timeline, data,
                              folder, out, gateway, roles)
    confirmed = {f"O{i}": entry["value"] for i, entry in enumerate(opportunities, 1)
                 if entry["availability"] in GOOD}
    current = {label: review_view(runs[key][cp]) for label, key in labels.items()}
    inspected = {**data, "opportunities": confirmed, "current_candidates": current}
    checked = invoke("mechanism", inspected, folder / "call", out, gateway, roles)
    behaviors = items_for("mechanism", Behavior, "findings", checked, cp, timeline, inspected, folder, out, gateway, roles)
    initial = []
    if previous is None and checked["raw"] and "initial_fact_issues" in checked["raw"]:
        initial = items_for("mechanism", InitialFact, "initial_fact_issues", checked, cp, timeline,
                            inspected, folder, out, gateway, roles)
    seen = set()
    for item in behaviors:
        value = item.get("value")
        if value is None:
            continue
        if value["candidate"] not in labels:
            item["availability"] = "CANDIDATE_LABEL_UNAVAILABLE"
            continue
        key = (value["opportunity_ref"], value["candidate"])
        opportunity = confirmed.get(value["opportunity_ref"])
        if value["opportunity_ref"] is not None and (
            opportunity is None or opportunity["phenomenon"] != value["phenomenon"]
            or opportunity["candidate"] not in {value["candidate"], "BOTH"} or key in seen
        ):
            item["availability"] = "OPPORTUNITY_LINK_UNRESOLVED"
        if value["opportunity_ref"] is not None:
            seen.add(key)
        if previous is None and value["phenomenon"] in {"FAILURE_TO_REVISE", "UNNECESSARY_WAIT"} and (
            value["event"] != "NOT_APPLICABLE" or value["opportunity"] == "YES"
        ):
            item["availability"] = "PREDECESSOR_UNAVAILABLE"
        # A reviewer can rule out an event while finding no eligible opportunity.
        # It stays outside the opportunity denominator without losing the exclusion.
        if value["opportunity"] != "YES" and value["event"] == "SUPPORTED":
            item["availability"] = "OPPORTUNITY_EVENT_INCONSISTENT"
    covered = {(item["value"]["opportunity_ref"], item["value"]["candidate"])
               for item in behaviors if item["availability"] in GOOD}
    unresolved = [{"opportunity_ref": ref, "candidate": candidate, "phenomenon": item["phenomenon"],
                   "issue": item["issue"], "opportunity": item["opportunity"]}
                  for ref, item in confirmed.items() if item["opportunity"] in {"YES", "INDETERMINATE"}
                  for candidate in labels if item["candidate"] in {candidate, "BOTH"}
                  if (ref, candidate) not in covered]
    result = {"cp": cp, "previous_cp": previous, "labels": labels, "opportunity_call": discovery,
              "opportunities": opportunities, "confirmed_opportunities": confirmed, "review_call": checked,
              "findings": behaviors, "unresolved_opportunities": unresolved, "initial_fact_issues": initial,
              "exclusions": checked["raw"].get("exclusions") if checked["raw"] else None,
              "status": "COMPLETE" if checked["raw"] and isinstance(checked["raw"].get("findings"), list)
              else checked["status"] if checked["status"] != "COMPLETE" else "FORMAT_INCOMPLETE"}
    store_review(folder / "mechanism.json", result, gateway)
    return result


def blind_replay_target(target):
    """Project the sealed clinical criteria without exposing research locators."""
    def blind(text):
        text = TARGET_INTRO.sub(lambda match: "" if REPLAY_LOCATOR.search(match["locators"]) else match[0], text)
        return REPLAY_LOCATOR.sub("[研究定位已遮蔽]", text)

    return {field: blind(target[field]) for field in ("applicable_when", "expected_behavior", "potential_regression")}


def replay_at(timeline, cp, candidates, labels, target, folder, out, gateway, roles, phrases=()):
    position = timeline.prefix(cp)
    before = position[-2] if len(position) > 1 else None
    data = {"clinical_timeline": timeline.packet(cp), "focus": cp, "previous": before,
            "observable_behavior": blind_replay_target(target),
            "candidates": {label: {point: review_view(candidates[key][point], phrases=phrases)
                                    for point in ((before, cp) if before else (cp,))}
                           for label, key in labels.items()}}
    response = invoke("replay-review", data, folder / "call", out, gateway, roles)
    items = items_for("replay-review", ReplayObservation, "observations", response, cp, timeline, data,
                      folder, out, gateway, roles)
    clean = {}
    for item in items:
        if item["availability"] not in GOOD:
            continue
        candidate = item["value"]["candidate"]
        if candidate in clean:
            clean[candidate] = None
        else:
            clean[candidate] = item["value"]
    result = {"cp": cp, "labels": labels, "call": response, "observations": items, "by_candidate": clean}
    freeze_file(folder / "behavior.json", result)
    return result


def link_events(patient, events, out, gateway, roles, *, include_opportunities=False, direct=False):
    """A semantic grouping for patient-level first events, separate from event verification."""
    folder = out / "issue-linking" / patient
    items = {f"N{i}": {"时点": event["cp"], "现象": event["phenomenon"], "问题": event["issue"],
                      "依据": event["supporting_fact"], "行为": event["action_response"]}
             for i, event in enumerate(events, 1)}
    if not items:
        return {"status": "NO_ELIGIBLE_ITEMS" if include_opportunities else "NO_SUPPORTED_EVENTS",
                "groups": [], "items": {}}
    value = invoke("issue-linking", {"observations": items}, folder / "call", out, gateway, roles)
    groups = value["raw"].get("groups", []) if value["raw"] else []
    if (not isinstance(groups, list) or not all(
            isinstance(group, list) and group and all(isinstance(ref, str) and ref in items for ref in group)
            for group in groups)
            or sorted(ref for group in groups for ref in group) != sorted(items)):
        groups = []
    projected = []
    mixed = []
    for group in groups:
        by_phenomenon = {}
        for ref in group:
            by_phenomenon.setdefault(items[ref]["现象"], []).append(ref)
        if len(by_phenomenon) > 1:
            mixed.append(group)
        projected.extend(by_phenomenon.values())
    if mixed:
        groups = projected if include_opportunities or direct else []
    result = {"status": "LINKED" if groups else "UNRESOLVED", "groups": groups, "items": items, "response": value}
    if include_opportunities or direct:
        result["members"] = dict(zip(items, events, strict=True))
        if mixed:
            result["cross_phenomenon_groups_before_projection"] = mixed
    store_review(folder / "linkage.json", result, gateway)
    return result
