"""One proposal per information condition, sealed before same-case replay."""

import re
from difflib import unified_diff
from pathlib import Path

from pancreatic_agent.episode_construction.runtime import digest

from ..explicit_state_pairwise_evolution.evolution import (
    MATERIAL_ID,
    Analysis,
    InterventionCheck,
    Update,
)
from ..pairwise_evolution_pilot.execution import freeze_file, write_text
from ..pairwise_evolution_pilot.strategies import IDENTIFIERS
from .contracts import BASE_STRATEGY, Wire, compact_contract, solver_system
from .inputs import text_hash
from .review import invoke, swap_labels, validated

GROUPS = ("Reflection", "Contrast", "Pairwise")
DEPLOYMENT_METADATA = re.compile(r"##\s*(?:Decision Strategy|Guideline Context|State Instructions)|"
                                 r"(?<!\d)(?:19|20)\d{2}[-/年]\d{1,2}[-/月]\d{1,2}|"
                                 r"(?<![A-Za-z])资料\s*\d{1,4}|"
                                 r"(?<![A-Za-z0-9])[A-Z]{1,3}[- ]?\d{7,}(?![A-Za-z0-9])")


class Proposal(Wire):
    analysis: Analysis
    strategy_update: Update | None
    proposed_strategy: str | None


def raw_trace(run, trace_id):
    return {"trajectory": trace_id, "checkpoints": [
        {"id": f"{trace_id}/{row['cp']}", "checkpoint": row["cp"], "raw_solver_output": row["raw"]}
        for row in run["checkpoints"]
    ]}


def learning_input(group, timelines, results, comparisons, verification, deepseek, kimi, *,
                   clinical_projection=None):
    system = next(iter(timelines.values())).case.system
    decision_contract = system.partition("## 输出\n")[0] + "## 输出\n\n" + compact_contract()
    data = {"固定决策契约": decision_contract, "current_strategy": BASE_STRATEGY,
            "定位说明": "轨迹或时点用所给短号，原文可用病例/CP/资料短号，双向核验用其短号。",
            "cases": []}
    references = set()
    for patient, timeline in timelines.items():
        projection = clinical_projection(timeline) if clinical_projection else timeline.packet(timeline.order[-1])
        entry = {"case": patient, "clinical_timeline": projection,
                 "target_trajectories": []}
        sources = {f"{patient}/{cp}/{ref}" for cp in timeline.order for ref in timeline.turn(cp)["source_index"]}
        references.update(sources)
        for tag, model, key in (("T", deepseek, "target_trajectories"), ("C", kimi, "alternate_trajectories")):
            if tag == "C" and group == "Reflection":
                continue
            for repeat in (1, 2):
                trace = raw_trace(results[patient, model, repeat], f"{tag}{patient[-2:]}-R{repeat}")
                entry.setdefault(key, []).append(trace)
                references.add(trace["trajectory"])
                references.update(step["id"] for step in trace["checkpoints"])
        if group == "Pairwise":
            feedback = []
            for (name, repeat), report in comparisons.items():
                if patient != name or not report.get("labels"):
                    continue
                for item in report["findings"]:
                    checked = verification.get((patient, repeat, item["id"]))
                    if not checked or not checked["passed"]:
                        continue
                    identifier = f"F{patient[-2:]}-R{repeat}-{item['id'][1:]}"
                    references.add(identifier)
                    first, second = checked["original"]["value"], checked["swapped"]["value"]
                    feedback.append({"id": identifier, "repeat": repeat,
                                     "target_candidate": next(label for label, model in report["labels"].items()
                                                              if model == "target"),
                                     "shared_scope": checked["shared_scope"],
                                     "original_reason": first["reason"],
                                     "swapped_reason_normalized": swap_labels(second["reason"])})
            entry["verified_pairwise_findings"] = feedback
        data["cases"].append(entry)
    return data, references


def freeze_strategy(group, timelines, results, comparisons, verification, out, gateway, roles, deepseek, kimi, *,
                    clinical_projection=None, folder_prefix=None):
    folder = out / (folder_prefix or Path()) / "strategies" / group
    data, refs = learning_input(group, timelines, results, comparisons, verification, deepseek, kimi,
                                clinical_projection=clinical_projection)
    response = invoke("evolver", data, folder / "proposal", out, gateway, roles, single=True)
    value, errors = validated(Proposal, response["raw"])
    status, proposed, check, authorized = response["status"], None, None, False
    support = []
    if value is None:
        status = "FORMAT_INVALID" if response["transport_status"] == "COMPLETE" else status
    else:
        requested = value["proposed_strategy"]
        change = value["strategy_update"]
        support = [{"reference": ref, "binding": "BOUND" if ref in refs else "UNRESOLVED"}
                   for ref in dict.fromkeys(value["analysis"]["supporting_material"])]
        if requested is None and change is None:
            status = "NO_UPDATE"
        elif requested is None or change is None or not requested.strip():
            status = "INCONSISTENT_PROPOSAL"
        else:
            proposed = requested.rstrip() + "\n"
            if proposed == BASE_STRATEGY.rstrip() + "\n":
                status = "UNCHANGED"
            elif IDENTIFIERS.search(proposed) or MATERIAL_ID.search(proposed) or DEPLOYMENT_METADATA.search(proposed):
                status = "CASE_OR_CONTRACT_METADATA_IN_PROPOSED_STRATEGY"
            else:
                # Case examples remain in the proposal analysis only.
                data_for_check = {"fixed_decision_contract": data["固定决策契约"], "base_strategy": BASE_STRATEGY,
                                  "proposed_strategy": proposed}
                check = invoke("strategy-check", data_for_check, folder / "check", out, gateway, roles)
                if checked := validated(InterventionCheck, check["raw"])[0]:
                    check["value"] = checked
                authorized = check.get("value", {}).get("verdict") == "PASS"
                status = "ACCEPTED" if authorized else "STRATEGY_CHECK_" + check.get("value", {}).get("verdict", check["status"])
    diff = "".join(unified_diff(BASE_STRATEGY.splitlines(keepends=True), (proposed or BASE_STRATEGY).splitlines(keepends=True),
                                fromfile="Frozen/Decision-Strategy.md", tofile=f"{group}/proposed-strategy.md"))
    write_text(folder / "proposal.diff", diff)
    if proposed is not None:
        write_text(folder / "proposed-strategy.md", proposed)
    result = {"group": group, "status": status, "input_sha256": digest(data), "proposal": value,
              "response": response, "format_issues": errors, "source_binding": support,
              "check": check, "diff_sha256": text_hash(diff), "deployed": authorized,
              "strategy_sha256": text_hash(proposed) if authorized else None}
    freeze_file(folder / "strategy.json", result)
    if authorized:
        system = solver_system(next(iter(timelines.values())).case.system, "D2", proposed)
        write_text(folder / "solver.system.txt", system)
        freeze_file(folder / "behavior-target.json", {
            "strategy_sha256": text_hash(proposed), "solver_system_sha256": text_hash(system),
            "observed_behavior": value["analysis"]["observed_behavior"],
            "learning_opportunity": value["analysis"]["learning_opportunity"],
            "target": value["strategy_update"], "source_binding": support,
        })
    return result
