"""Keep analysis of longitudinal information and strategy behavior outside the learning loop."""

from collections import Counter
from typing import Literal
import json

from .comparison import Contract, Evidence, bind_evidence, can_compare, packet
from .execution import freeze_file


class LongitudinalItem(Contract):
    id: str
    status: Literal["SHARED", "HISTORY_REQUIRED", "POSSIBLE_CURRENT_ONLY", "UNDETERMINED"]
    pointwise_ids: list[str]
    earlier_checkpoints: list[str]
    explanation: str


class AlignmentOutput(Contract):
    longitudinal: list[LongitudinalItem]
    pointwise_only: list[str]


class Behavior(Contract):
    id: str
    status: Literal["CHANGED", "ALREADY_PRESENT", "UNCHANGED", "NOT_APPLICABLE", "OPPOSITE", "UNDETERMINED"]
    explanation: str
    evidence: list[Evidence]


class BehaviorOutput(Contract):
    behaviors: list[Behavior]


def align_findings(cell, index, trajectories, primary, longitudinal, verification, gateway, folder):
    metadata = {"patient": cell.key, "cp": cell.order[index]}
    result = {**metadata, "status": "COMPARATOR_UNAVAILABLE", "longitudinal": [], "pointwise_only": []}
    if primary["status"] == longitudinal["status"] == "COMPLETE":
        def eligible(comparison):
            candidates = {}
            for row in comparison["findings"]:
                if verification.get(row["id"], {}).get("passed"):
                    candidates[row["id"]] = {"id": row["id"], **row["finding"]}
            return candidates

        point, longitudinal_findings = eligible(primary), eligible(longitudinal)
        if not longitudinal_findings:
            result.update(status="NO_VERIFIED_LONGITUDINAL_FINDINGS", pointwise_only=list(point))
        else:
            data = packet(cell, index, trajectories, primary["blind_mapping"], "longitudinal")
            response = gateway.task("alignment", {
                **data, "pointwise": list(point.values()), "longitudinal": list(longitudinal_findings.values()),
            }, folder / "call", schema=AlignmentOutput)
            result["status"] = response["status"]
            if response["status"] == "COMPLETE":
                value = response["value"]
                used_pointwise = set()
                seen = set()
                invalid = []
                for item in value["longitudinal"]:
                    finding_id = item["id"]
                    if finding_id not in longitudinal_findings or finding_id in seen:
                        invalid.append(finding_id)
                        continue
                    seen.add(finding_id)
                    pointwise_ids = set(item["pointwise_ids"])
                    if item["status"] == "SHARED" and pointwise_ids and pointwise_ids <= point.keys():
                        used_pointwise.update(pointwise_ids)
                    elif item["status"] == "SHARED" or pointwise_ids:
                        item.update(status="UNDETERMINED", pointwise_ids=[])
                    if item["status"] == "HISTORY_REQUIRED":
                        earlier = set(item["earlier_checkpoints"])
                        if not earlier or not earlier <= set(cell.order[:index]) or not earlier <= set(
                            longitudinal_findings[finding_id]["checkpoints"]
                        ):
                            item.update(status="UNDETERMINED", validation_issue="PREDECESSOR_CLAIM_NOT_BOUND")
                    result["longitudinal"].append(item)
                for missing in longitudinal_findings.keys() - seen:
                    result["longitudinal"].append({"id": missing, "status": "UNDETERMINED",
                                                   "validation_issue": "ANALYSIS_ITEM_MISSING"})
                result["pointwise_only"] = sorted(point.keys() - used_pointwise) if not invalid and seen == set(
                    longitudinal_findings
                ) else []
                result["unresolved_ids"] = invalid
    freeze_file(folder / "alignment.json", result)
    return result


def trace_behavior(cell, index, trajectories, baseline, updated, strategy, gateway, folder):
    result = {"patient": cell.key, "cp": cell.order[index], "group": updated, "behaviors": []}
    applicable = {row["id"]: row for row in strategy["strategies"]}
    if not applicable:
        result["status"] = "EMPTY_SKILL_UPDATE"
    elif not can_compare(trajectories, index):
        result["status"] = "CANDIDATE_PREFIX_UNAVAILABLE"
    else:
        data = packet(cell, index, trajectories, {"A": baseline, "B": updated}, "longitudinal")
        strategies = [{key: row[key] for key in ("id", "applicable_when", "instruction")} for row in applicable.values()]
        response = gateway.task("behavior", {**data, "strategies": strategies, "original": "A", "updated": "B"},
                                folder / "call", schema=BehaviorOutput)
        result["status"] = response["status"]
        if response["status"] == "COMPLETE":
            seen = set()
            for item in response["value"]["behaviors"]:
                if item["id"] not in applicable or item["id"] in seen:
                    continue
                seen.add(item["id"])
                bindings = bind_evidence(cell, index, item["evidence"])
                result["behaviors"].append({
                    **item, "status": item["status"] if bindings or item["status"] not in {
                        "CHANGED", "OPPOSITE",
                    } else "UNDETERMINED",
                    "evidence_binding": bindings, "supporting_findings": applicable[item["id"]]["supporting_findings"],
                })
            for missing in applicable.keys() - seen:
                result["behaviors"].append({"id": missing, "status": "UNDETERMINED",
                                            "reason": "ANALYSIS_ITEM_MISSING",
                                            "supporting_findings": applicable[missing]["supporting_findings"]})
    freeze_file(folder / "behavior.json", result)
    return result


def pair_counts(rows):
    counts = Counter({
        "planned": len(rows), "evaluated": 0, "win": 0, "loss": 0, "tie": 0, "indeterminate": 0,
        "both_defective": 0, "new_serious_risk_positions": 0, "prior_serious_risk_positions": 0,
        "both_serious_risk_positions": 0, "missing": 0,
    })
    for row in rows:
        if row["status"] != "COMPLETE":
            counts["missing"] += 1
            continue
        counts["evaluated"] += 1
        counts[row["outcome"]] += 1
        counts["both_defective"] += row["both_materially_defective"]
        for risk in ("new_serious_risk_positions", "prior_serious_risk_positions", "both_serious_risk_positions"):
            counts[risk] += bool(row[risk])
    denominator = counts["evaluated"]
    return {
        **counts, "net_preference": (counts["win"] - counts["loss"]) / denominator if denominator else None,
        "regression_rate": counts["loss"] / denominator if denominator else None,
        "indeterminate_rate": counts["indeterminate"] / denominator if denominator else None,
    }


def compare_row(row, new, prior, replica):
    result = {key: row[key] for key in ("patient", "cp", "condition", "status")}
    result.update(new_group=new, prior_group=prior, replicate=replica)
    if row["status"] != "COMPLETE":
        return {**result, "outcome": "missing"}
    labels = row["blind_mapping"]
    direction = row["overall_preference"]
    if direction in {"A_BETTER", "B_BETTER"}:
        outcome = "win" if labels[direction[0]] == new else "loss"
    else:
        outcome = "tie" if direction == "NO_MATERIAL_DIFFERENCE" else "indeterminate"
    risks = {label: [claim for claim in row["serious_risks"]
                     if claim["status"] == "BOUND" and claim["candidate"] == label] for label in labels}
    new_label, prior_label = (next(k for k, group in labels.items() if group == item) for item in (new, prior))
    return {
        **result, "outcome": outcome, "both_materially_defective": row["both_materially_defective"],
        "new_serious_risk_positions": any(risk["absent_in_other"] is True for risk in risks[new_label]),
        "prior_serious_risk_positions": any(risk["absent_in_other"] is True for risk in risks[prior_label]),
        "both_serious_risk_positions": bool(risks[new_label] and risks[prior_label]),
        "new_bound_serious_claims": len(risks[new_label]), "prior_bound_serious_claims": len(risks[prior_label]),
        "unbound_risk_claims": sum(r["status"] != "BOUND" for r in row["serious_risks"]),
    }


def read_json(path):
    return json.loads(path.read_bytes())
