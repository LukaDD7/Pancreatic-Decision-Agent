"""Distinguish current evidence, earlier behavior, and the complete pointwise pool."""

from typing import Literal

from ..pairwise_evolution_pilot.comparison import Contract
from ..pairwise_evolution_pilot.execution import freeze_file
from .evidence import decision_packet
from .issues import orient
from .study import ISSUE_LABELS


class Judgment(Contract):
    id: str
    category: Literal[
        "CURRENT_CP_SUFFICIENT",
        "EARLIER_BEHAVIOR_EPISODE_POINTWISE_SUFFICIENT",
        "CROSS_CP_INCREMENT_CANDIDATE",
        "UNDETERMINED",
    ]
    endpoint: str
    earlier_checkpoints: list[str]
    related_pointwise_ids: list[str]
    residual_relation: str | None
    reason: str


class Alignment(Contract):
    judgments: list[Judgment]


def align(timeline, trajectories, comparisons, issues, verification, gateway, folder):
    pool, targets = {}, {}
    for comparison in comparisons:
        for row in comparison["findings"]:
            if not row.get("archived_semantic_passed"):
                continue
            finding = row["finding"]
            record = {"id": row["id"], "endpoint": comparison["cp"], "checkpoints": finding["checkpoints"],
                      "clinical_issue": finding["clinical_issue"],
                      "observed_contrast": finding["contrast"],
                      "citation_context": "HISTORICAL_COMPARATOR_UNDER_OLD_VISIBILITY"}
            record = orient(record, comparison["blind_mapping"] != ISSUE_LABELS)
            (pool if comparison["condition"] == "pointwise" else targets)[row["id"]] = record
    for issue in issues:
        if issue["status"] != "BOUND":
            continue
        value = issue["finding"]
        targets[issue["id"]] = {"id": issue["id"], "endpoint": issue["checkpoints"][-1],
                                "checkpoints": issue["checkpoints"], "clinical_issue": value["clinical_issue"],
                                "observed_contrast": value["longitudinal_contrast"],
                                "citation_context": "INDEPENDENTLY_CONFIRMED" if verification[issue["id"]]["passed"]
                                else "PROPOSED_ONLY"}
    result = {"patient": timeline.cell.key, "status": "NO_TARGETS", "complete_pointwise_pool": list(pool),
              "judgments": []}
    if targets:
        i = len(timeline.order) - 1
        view = timeline.view(range(i + 1), endpoint=i)
        data = decision_packet(timeline, view, trajectories, ISSUE_LABELS)
        response = gateway.task("increment", {**data, "all_pointwise_feedback": list(pool.values()),
                                              "claims_to_align": list(targets.values())},
                                folder / "call", schema=Alignment)
        result["status"] = response["status"]
        if response["status"] == "COMPLETE":
            items, duplicates = {}, set()
            for item in response["value"]["judgments"]:
                key = item["id"]
                if key in items:
                    duplicates.add(key)
                items[key] = item
            for key, target in targets.items():
                item = items.get(key)
                reason = validate_alignment(item, target, pool, timeline.order) if key not in duplicates else "DUPLICATE"
                if reason:
                    result["judgments"].append({"id": key, "category": "UNDETERMINED", "reason": reason,
                                                "unvalidated_reply": item})
                else:
                    result["judgments"].append(item)
    freeze_file(folder / "alignment.json", result)
    return result


def validate_alignment(item, target, pool, order):
    if item is None or item["endpoint"] != target["endpoint"]:
        return "MISSING_OR_WRONG_ENDPOINT"
    before = set(order[:order.index(item["endpoint"])])
    earlier, links = set(item["earlier_checkpoints"]), set(item["related_pointwise_ids"])
    if not earlier <= before.intersection(target["checkpoints"]) or not links <= pool.keys():
        return "INVALID_SCOPE_OR_LINK"
    category = item["category"]
    if category == "CURRENT_CP_SUFFICIENT" and earlier:
        return "CURRENT_OBSERVATION_REFERENCES_EARLIER_BEHAVIOR"
    if category == "EARLIER_BEHAVIOR_EPISODE_POINTWISE_SUFFICIENT" and (
        not earlier or not any(pool[key]["endpoint"] in earlier for key in links)
    ):
        return "EARLIER_POINTWISE_FEEDBACK_UNLINKED"
    if category == "CROSS_CP_INCREMENT_CANDIDATE" and (not earlier or not item["residual_relation"]):
        return "RELATION_NOT_SPECIFIED"
    return None
