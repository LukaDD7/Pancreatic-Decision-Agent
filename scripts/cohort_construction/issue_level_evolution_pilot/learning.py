"""Build the one-proposal feedback sets and record use for every available item."""

from ..pairwise_evolution_pilot.comparison import Contract
from ..pairwise_evolution_pilot.execution import freeze_file
from ..pairwise_evolution_pilot.inputs import PLAN
from ..pairwise_evolution_pilot.strategies import Proposal, create_strategy, reflection_feedback
from .study import FOCUS, GROUPS, log


class Review(Contract):
    id: str
    reason: str


class ReviewedProposal(Proposal):
    feedback_review: list[Review]


def feedback_sets(trajectories, audits, comparisons, issues, verification):
    data = {group: {"type": group, "items": []} for group in GROUPS}
    ledger = {group: [] for group in GROUPS}
    prefix = {patient: {row["cp"]: row["learning_prefix_eligible"] for row in rows}
              for patient, rows in audits.items()}
    for patient, runs in trajectories.items():
        feedback, _ = reflection_feedback({patient: runs})
        for episode in feedback["trajectories"]:
            for item in episode:
                allowed = prefix[patient][item["cp"]]
                ledger["Reflection"].append({"id": item["id"], "eligible": allowed,
                                             "reason": "CURRENT_VISIBLE_TRAJECTORY" if allowed else "SOURCE_TIMING"})
                if allowed:
                    data["Reflection"]["items"].append(item)
    for comparison in comparisons:
        group = "Pairwise-P" if comparison["condition"] == "pointwise" else "Pairwise-L"
        for row in comparison["findings"]:
            if not row.get("archived_semantic_passed"):
                continue
            eligible = row["learning_eligible"]
            ledger[group].append({"id": row["id"], "eligible": eligible,
                                  "reason": "VERIFIED_LOCAL_FINDING" if eligible else "SOURCE_TIMING"})
            if eligible:
                data[group]["items"].append({"id": row["id"], **row["finding"],
                                              "verified_scope": row["verified_scope"]})
    for episode in issues:
        for row in episode["issues"]:
            checked = verification[row["id"]]
            eligible = checked["passed"] and all(prefix[episode["patient"]][cp] for cp in row["checkpoints"])
            ledger["Trajectory-directed"].append({
                "id": row["id"], "eligible": eligible,
                "reason": "VERIFIED_PROCESS" if eligible else "SOURCE_TIMING" if checked["passed"] else checked["status"],
            })
            if eligible:
                data["Trajectory-directed"]["items"].append({"id": row["id"], **row["finding"], "verified_scope": [
                    checked[side]["value"]["verified_scope"] for side in ("original", "swapped")
                ]})
    return data, ledger


def evolve(group, skill, feedback, ledger, gateway, out):
    support = {item["id"] for item in feedback["items"]}
    folder = out / "strategies" / group
    outcome = create_strategy(group, skill, feedback, support, gateway, folder, proposal_schema=ReviewedProposal)
    reviews = {item["id"]: item["reason"] for item in outcome.get("feedback_review", []) if item["id"] in support}
    used = {ref for row in outcome["strategies"] for ref in row["supporting_findings"]}
    traced = [{**row, "used": row["id"] in used, "evolver_reason": reviews.get(row["id"]),
               "reason": row["reason"] if not row["eligible"] else "REFERENCED" if row["id"] in used
               else "NOT_REFERENCED"} for row in ledger]
    trace = {"group": group, "feedback": traced,
             "focus": next((row for row in traced if row["id"] == FOCUS), None),
             "strategy_count": len(outcome["strategies"]), "candidate_status": outcome["candidate_status"],
             "strategy_budget": PLAN["max_strategies"]}
    freeze_file(folder / "feedback-trace.json", trace)
    log(f"STRATEGY {group} {outcome['candidate_status']} {len(outcome['strategies'])} supported by {len(support)} inputs")
    return group, outcome
