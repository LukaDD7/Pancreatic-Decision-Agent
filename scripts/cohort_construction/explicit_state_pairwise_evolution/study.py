"""Dispatch the fixed pairwise learning and independent evaluation plan."""

import re
from itertools import product
from typing import Literal

from pydantic import ConfigDict

from ..pairwise_evolution_pilot.comparison import Contract
from ..pairwise_evolution_pilot.execution import freeze_file
from .__main__ import collect, freeze_implementation, log, verify_solver_requests
from .evolution import evolve
from .inputs import PLAN, text_hash
from .review import Timeline, compare, evaluate, invoke, verify
from .solver import trajectory


class MechanismFinding(Contract):
    checkpoint: str
    repeat: Literal[1, 2]
    status: Literal["BASELINE_ALREADY", "EXPECTED_OBSERVED", "EXPECTED_ABSENT", "NOT_APPLICABLE",
                    "POTENTIAL_REGRESSION", "INDETERMINATE"]
    reason: str
    preserved_behavior: str
    evidence_refs: list[str]


class Mechanism(Contract):
    model_config = ConfigDict(extra="ignore")
    findings: list


def a1_pair(results, patient, repeat):
    return {label: results[(patient, PLAN[role], "A1", repeat)]
            for label, role in (("target", "solver"), ("alternate", "challenger"))}


def comparison_stage(out, timelines, runs, gateway, prompts, models, seed, workers):
    def do_compare(job):
        patient, repeat = job
        result = compare(timelines[patient], a1_pair(runs, patient, repeat), f"r{repeat}",
                         out, gateway, prompts, models, seed)
        log(f"Comparator {patient} r{repeat}: {result['response']['status']} {len(result['findings'])} findings")
        return result

    pair_results = collect(list(product(timelines, PLAN["repeats"])), do_compare, workers)
    by_id = {entry["id"]: (pair, entry) for pair in pair_results.values() for entry in pair["findings"]}

    def do_verify(identifier):
        pair, entry = by_id[identifier]
        patient, repeat = pair["patient"], pair["repeat"]
        return verify(timelines[patient], a1_pair(runs, patient, repeat), pair, entry, out, gateway, prompts, models)

    checked = collect(list(by_id), do_verify, workers)
    freeze_file(out / "comparison-stage.json", {
        "planned_pairs": len(pair_results), "completed_pairs": sum(r["response"]["status"] == "COMPLETE" for r in pair_results.values()),
        "findings": len(by_id), "verified": sum(row["passed"] for row in checked.values()),
    })
    log(f"Verification: {sum(row['passed'] for row in checked.values())}/{len(checked)} findings accepted in both orders")
    return list(pair_results.values()), checked


def strategy_stage(out, timelines, a_runs, comparisons, verified, gateway, prompts, models, workers):
    def proposal(group):
        result = evolve(group, timelines, a_runs, comparisons, verified, out, gateway, prompts, models)
        log(f"Evolver {group}: {result['response']['status']} deployed={result['deployed']} failure={result['failure']}")
        return result

    strategies = collect(PLAN["groups"], proposal, min(workers, 4))
    group_by_hash, group_to_strategy = {}, {}
    for group, spec in strategies.items():
        key = spec["strategy_sha256"]
        group_by_hash.setdefault(key, group)
        group_to_strategy[group] = key
    freeze_file(out / "freeze" / "strategy-lock.json", {"groups": group_to_strategy, "representatives": group_by_hash})
    return strategies, group_to_strategy, group_by_hash


def replay(out, cases, representatives, gateway, prompts, workers):
    texts = {}
    for key, group in representatives.items():
        text = (out / "strategies" / group / "Decision-Strategy.md").read_text(encoding="utf-8")
        if text_hash(text) != key:
            raise ValueError("ES03_FROZEN_STRATEGY_CHANGED")
        texts[key] = text

    def run(job):
        patient, key, repeat = job
        case = cases[patient]
        folder = out / "independent-replay" / patient / representatives[key] / f"r{repeat}"
        response = trajectory(case, PLAN["solver"], "A1", repeat, texts[key], gateway, prompts, folder,
                              stage=f"independent-replay/{representatives[key]}")
        verify_solver_requests(folder, case, response)
        log(f"Replay {patient} {representatives[key]} r{repeat}: {response['status']} {len(response['checkpoints'])}/{len(case.order)}")
        return response

    runs = collect(list(product(cases, representatives, PLAN["repeats"])), run, workers)
    freeze_file(out / "independent-replay.json", [
        {"patient": p, "strategy_sha256": key, "group": representatives[key], "repeat": repeat,
         "status": row["status"], "checkpoints": len(row["checkpoints"])} for (p, key, repeat), row in runs.items()
    ])
    return runs, texts


def focuses(case):
    return [(cp,) for cp in case.order] + [(edge["from"], edge["to"]) for edge in case.material_edges]


def usable(run, focus):
    return all(row["decision"] is not None for row in run["checkpoints"] if row["cp"] in focus) and set(focus) <= {
        row["cp"] for row in run["checkpoints"]}


def assessment_stage(out, a_timeline, a_runs, b_timeline, b_runs, strategies, strategy_texts,
                     gateway, prompts, models, seed, workers):
    work, equivalent = {}, []
    for patient, timeline in a_timeline.items():
        for model, repeat, focus in product((PLAN["solver"], PLAN["challenger"]), PLAN["repeats"], focuses(timeline.case)):
            key = f"{patient}/{model}/r{repeat}/{'-'.join(focus)}"
            work[("memory-evaluation", key)] = (timeline, {condition: a_runs[patient, model, condition, repeat]
                                                           for condition in PLAN["conditions"]}, focus)
    for patient, timeline in b_timeline.items():
        for left, right in PLAN["evaluation_pairs"]:
            if strategies[left] == strategies[right]:
                equivalent.append({"patient": patient, "pair": [left, right], "strategy_sha256": strategies[left]})
                continue
            for repeat, focus in product(PLAN["repeats"], focuses(timeline.case)):
                key = f"{patient}/{left}-vs-{right}/r{repeat}/{'-'.join(focus)}"
                work[("final-evaluation", key)] = (timeline, {group: b_runs[patient, strategies[group], repeat]
                                                              for group in (left, right)}, focus)
        for focus in focuses(timeline.case):
            key = f"{patient}/Frozen-repeat/{'-'.join(focus)}"
            work[("final-evaluation", key)] = (timeline, {f"replicate-{r}": b_runs[patient, strategies['Frozen'], r]
                                                           for r in PLAN["repeats"]}, focus)
    # Clean the blind packet of literal injected-strategy passages if a Solver quotes them.
    phrases = tuple(dict.fromkeys(part.strip() for text in strategy_texts.values()
                                  for part in re.split(r"[。\n]+", text) if part.strip()))

    def run(job):
        stage, key = job
        timeline, runs, focus = work[job]
        required = [focus[0]] if len(focus) == 1 else timeline.case.order[:timeline.case.order.index(focus[-1]) + 1]
        if not all(usable(candidate, required) for candidate in runs.values()):
            return {"status": "CANDIDATE_UNAVAILABLE", "patient": timeline.case.patient,
                    "focus": focus, "preference": None, "serious_risks": []}
        return evaluate(timeline, runs, key, focus, out, gateway, prompts, models, seed, stage,
                        skill_phrases=phrases if stage == "final-evaluation" else ())

    results = collect(list(work), run, workers)
    freeze_file(out / "evaluation-index.json", {"comparisons": [
        {"stage": stage, "key": key, "patient": row["patient"], "focus": row["focus"],
         "status": row.get("status") or row["response"]["status"], "preference": row["preference"],
         "preferred_arm": row.get("preferred_arm"), "serious_risks": len(row["serious_risks"])}
        for (stage, key), row in results.items()
    ], "same_strategy_no_contrast": equivalent})
    log(f"Evaluation: {sum(row['preference'] is not None for row in results.values())}/{len(results)} comparable views")


def checked_mechanism_findings(response, timeline, run_pairs):
    order = timeline.case.order
    findings = []
    for candidate in response.get("value", {}).get("findings", []):
        try:
            value = MechanismFinding.model_validate(candidate).model_dump(mode="json")
        except ValueError:
            continue
        cp, repeat = value["checkpoint"], value["repeat"]
        if cp not in order:
            continue
        bindings = timeline.bind(value["evidence_refs"], order[:order.index(cp) + 1])
        if (not bindings and value["status"] != "INDETERMINATE"
                or not all(usable(run, [cp]) for run in run_pairs[repeat].values())):
            value["unbound_proposed_status"] = value["status"]
            value["status"] = "INDETERMINATE"
        findings.append({**value, "bindings": bindings})
    return findings


def mechanism_stage(out, timelines, b_runs, spec, group_hash, representatives, gateway, prompts, models, workers):
    baseline = group_hash["Frozen"]
    groups = [group for key, group in representatives.items() if key != baseline]

    def check(job):
        group, patient = job
        timeline = timelines[patient]
        order = timeline.case.order
        arms = {"baseline": baseline, "updated": group_hash[group]}
        data = {"decision_contract": prompts["decision-contract"], "clinical_timeline": timeline.packet(order),
                "claimed_behavior": spec[group]["strategy_update"], "fixed_repeats": []}
        run_pairs = {}
        for repeat in PLAN["repeats"]:
            run_pairs[repeat] = {name: b_runs[patient, key, repeat] for name, key in arms.items()}
            data["fixed_repeats"].append({"repeat": repeat, **{
                name: [{field: row[field] for field in ("cp", "decision", "patient_state")}
                       for row in run["checkpoints"]] for name, run in run_pairs[repeat].items()
            }})
        folder = out / "mechanism" / group / patient
        response = invoke("mechanism", data, folder / "call", out, gateway, prompts, models, Mechanism)
        result = {"group": group, "patient": patient, "response": response,
                  "findings": checked_mechanism_findings(response, timeline, run_pairs)}
        freeze_file(folder / "mechanism.json", result)
        return result

    results = collect(list(product(groups, timelines)), check, workers)
    freeze_file(out / "mechanism-index.json", [{"group": group, "patient": patient,
                                                "findings": len(row["findings"]), "status": row["response"]["status"]}
                                               for (group, patient), row in results.items()])


def run_study(out, learning, a_results, evaluation_cases, gateway, prompts, models, seed, workers):
    freeze_implementation(out, "study", ["__main__.py", "review.py", "evolution.py", "study.py"])
    a_timeline = {patient: Timeline(case) for patient, case in learning.items()}
    comparisons, verified = comparison_stage(out, a_timeline, a_results, gateway, prompts, models, seed, workers)
    spec, group_hash, representatives = strategy_stage(out, a_timeline, a_results, comparisons, verified,
                                                        gateway, prompts, models, workers)
    evaluation = evaluation_cases()
    b_runs, texts = replay(out, evaluation, representatives, gateway, prompts, workers)
    b_timeline = {patient: Timeline(case) for patient, case in evaluation.items()}
    assessment_stage(out, a_timeline, a_results, b_timeline, b_runs, group_hash, texts,
                     gateway, prompts, models, seed, workers)
    mechanism_stage(out, b_timeline, b_runs, spec, group_hash, representatives, gateway, prompts, models, workers)
    log("Track B v0.3 model stages complete")
