"""Make one proposal per information condition and freeze the deployable text."""

from difflib import unified_diff
import re
from typing import Literal

from pancreatic_agent.episode_construction.runtime import digest
from ..pairwise_evolution_pilot.comparison import Contract
from ..pairwise_evolution_pilot.execution import freeze_file, write_text
from ..pairwise_evolution_pilot.strategies import IDENTIFIERS
from .inputs import PLAN, solver_system, text_hash
from .review import invoke, swap_labels

MATERIAL_ID = re.compile(r"\b(?:[TC]\d{2}-R[12](?:/CP\d{2})?|F\d{2}-R[12]-\d{2}|E\d{3,})\b")


class Analysis(Contract):
    observed_behavior: str
    learning_opportunity: str
    mechanism_hypothesis: str
    supporting_material: list[str]
    uncertainty: str


class Update(Contract):
    applicable_when: str
    instruction: str
    expected_behavior: str
    potential_regression: str


class Proposal(Contract):
    analysis: Analysis
    strategy_update: Update | None
    decision_strategy: str | None


class InterventionCheck(Contract):
    verdict: Literal["PASS", "REJECT", "INDETERMINATE"]
    reason: str


def original_trajectory(run, trace_id):
    steps = []
    for row in run["checkpoints"]:
        step = {"id": f"{trace_id}/{row['cp']}", "checkpoint": row["cp"], "solver_output": row["raw_output"]}
        if row.get("repair") or row.get("primary_contract_issues"):
            step["format_checked_output"] = {**row["decision"], "patient_state": row["patient_state"]}
        steps.append(step)
    return {"id": trace_id, "steps": steps}


def learning_input(group, timelines, runs, comparisons, verification, prompts):
    data = {
        "decision_contract": prompts["decision-contract"], "state_instructions": prompts["state"],
        "decision_strategy": prompts["base-strategy"],
        "reference_guide": "轨迹及 CP 使用实际提供的 id。证据使用 患者/CP/段号，例如 SCALE-01/CP01/E002。配对发现使用实际提供的 id。",
        "cases": [],
    }
    references = set()
    for patient, timeline in timelines.items():
        target, alternate = [], []
        case = {"patient": patient, "clinical_timeline": timeline.packet(timeline.case.order),
                "target_trajectories": target}
        if group in {"Contrast", "Pairwise"}:
            case["alternate_trajectories"] = alternate
        for repeat in PLAN["repeats"]:
            for tag, dest, model in [("T", target, PLAN["solver"]), ("C", alternate, PLAN["challenger"])]:
                if tag == "C" and "alternate_trajectories" not in case:
                    continue
                trace = original_trajectory(runs[(patient, model, "A1", repeat)], f"{tag}{patient[-2:]}-R{repeat}")
                dest.append(trace)
                references.add(trace["id"])
                references.update(step["id"] for step in trace["steps"])
        references.update(f"{patient}/{cp}/{ref}" for cp in timeline.case.order
                          for ref in timeline.checkpoints[cp]["available_evidence"])
        if group == "Pairwise":
            feedback = []
            for comparison in comparisons:
                if comparison["patient"] != patient:
                    continue
                target_label = next(label for label, name in comparison["blind_mapping"].items() if name == "target")
                for entry in comparison["findings"]:
                    checked = verification[entry["id"]]
                    if checked["passed"]:
                        references.add(entry["id"])
                        finding = entry["finding"]
                        original, swapped = (checked[key]["value"] for key in ("original", "swapped"))
                        feedback.append({"id": entry["id"], "repeat": comparison["repeat"],
                                         "target_candidate": target_label, "clinical_issue": finding["clinical_issue"],
                                         "checkpoints": finding["checkpoints"], "evidence_refs": finding["evidence_refs"],
                                         "verified_preference": original["verified_preference"],
                                         "independently_verified_scope": original["verified_scope"],
                                         "independently_verified_reason": original["reason"],
                                         "swap_verified_scope": swap_labels(swapped["verified_scope"]),
                                         "swap_verified_reason": swap_labels(swapped["reason"])})
            case["verified_pairwise_findings"] = feedback
        data["cases"].append(case)
    return data, references


def evolve(group, timelines, runs, comparisons, verification, out, gateway, prompts, models):
    folder = out / "strategies" / group
    base = prompts["base-strategy"]
    text, analysis, update, check, failure = base, None, None, None, None
    response, input_hash, support = {"status": "BASELINE"}, None, None
    if group != "Frozen":
        data, refs = learning_input(group, timelines, runs, comparisons, verification, prompts)
        input_hash = digest(data)
        response = invoke("evolver", data, folder / "proposal", out, gateway, prompts, models, Proposal, single=True)
        proposal = response.get("value")
        if proposal is None:
            failure = response["status"]
        else:
            analysis, update = proposal["analysis"], proposal["strategy_update"]
            support = {"bound": [ref for ref in analysis["supporting_material"] if ref in refs],
                       "unresolved": [ref for ref in analysis["supporting_material"] if ref not in refs]}
            proposed = proposal["decision_strategy"]
            if (update is None) != (proposed is None) or (proposed is not None and not proposed.strip()):
                failure = "INCONSISTENT_EMPTY_UPDATE"
            elif proposed is not None:
                proposed = proposed.rstrip() + "\n"
                if IDENTIFIERS.search(proposed) or MATERIAL_ID.search(proposed):
                    failure = "PATIENT_OR_EVIDENCE_IDENTIFIER_IN_STRATEGY"
                elif proposed != base:
                    check = invoke("strategy-check", {
                        "decision_contract": prompts["decision-contract"], "state_instructions": prompts["state"],
                        "base_strategy": base, "proposed_strategy": proposed, "claimed_change": update,
                    }, folder / "check", out, gateway, prompts, models, InterventionCheck)
                    if check.get("value", {}).get("verdict") == "PASS":
                        text = proposed
                    else:
                        failure = "INTERVENTION_CHECK_NOT_PASSED"
    diff = "".join(unified_diff(base.splitlines(keepends=True), text.splitlines(keepends=True),
                                fromfile="Frozen/Decision-Strategy.md", tofile=f"{group}/Decision-Strategy.md"))
    system = solver_system(prompts, text, "A1")
    for name, content in (("Decision-Strategy.md", text), ("Decision-Strategy.diff", diff), ("solver.system.txt", system)):
        write_text(folder / name, content)
    result = {"group": group, "input_sha256": input_hash, "response": response, "analysis": analysis,
              "strategy_update": update, "supporting_material": support, "check": check, "failure": failure,
              "deployed": text != base, "strategy_sha256": text_hash(text), "diff_sha256": text_hash(diff),
              "solver_system_sha256": text_hash(system)}
    freeze_file(folder / "strategy.json", result)
    return result
