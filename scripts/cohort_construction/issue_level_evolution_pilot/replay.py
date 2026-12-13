"""Use Track A's independent subjects for paired replay and blinded assessment."""

from typing import Literal

from ..pairwise_evolution_pilot.__main__ import run_jobs
from ..pairwise_evolution_pilot.analysis import pair_counts, read_json
from ..pairwise_evolution_pilot.comparison import Accept, Contract, Direction, Preference, can_compare, mapping
from ..pairwise_evolution_pilot.execution import freeze_file, run_solver
from ..pairwise_evolution_pilot.inputs import PLAN
from .evidence import Timeline, decision_packet
from .issues import verify_claim
from .legacy import supported_preference
from .study import GROUPS, HELDOUT, log


class FinalFinding(Contract):
    clinical_issue: str
    local_preference: Preference
    contrast: str
    evidence_refs: list[str]


class FinalRisk(Contract):
    candidate: Literal["A", "B"]
    explanation: str
    evidence_refs: list[str]


class FinalAssessment(Contract):
    overall_preference: Preference
    acceptability: Accept
    both_materially_defective: bool
    findings: list[FinalFinding]
    serious_risks: list[FinalRisk]


class ApplicabilityClaim(Contract):
    id: str
    cp: str
    status: Literal["APPLICABLE", "NOT_APPLICABLE", "UNDETERMINED"]
    basis: str
    evidence_refs: list[str]


class Applicability(Contract):
    items: list[ApplicabilityClaim]


class Behavior(Contract):
    expected_behavior: Literal["A", "B", "BOTH", "NEITHER", "UNDETERMINED"]
    degradation: Literal["A", "B", "BOTH", "NEITHER", "UNDETERMINED"]
    basis: str
    evidence_refs: list[str]


def planned_pairs(strategies):
    evolving = [group for group in GROUPS if group != "Frozen" and strategies[group]["supplement"]]
    return [(group, "Frozen") for group in evolving] if evolving else [("Frozen-repeat", "Frozen")]


def screen(timeline, strategies, gateway, folder):
    """Assess applicability using licensed clinical facts before seeing any decisions."""
    rules = [{key: row[key] for key in ("id", "applicable_when")} for row in strategies]
    if not rules:
        return []
    i = len(timeline.order) - 1
    view = timeline.view(range(i + 1), endpoint=i)
    response = gateway.task("applicability", {**view.packet(), "conditions": rules},
                            folder / "call", schema=Applicability)
    index = {}
    if response["status"] == "COMPLETE":
        for row in response["value"]["items"]:
            index.setdefault((row["id"], row["cp"]), []).append(row)
    results = []
    for rule in rules:
        for cp in timeline.order:
            options = index.get((rule["id"], cp), [])
            row = options[0] if len(options) == 1 else {"id": rule["id"], "cp": cp, "status": "UNDETERMINED",
                                                       "basis": response["status"], "evidence_refs": []}
            bound = view.bind(row["evidence_refs"], [cp])
            status = row["status"] if bound else "UNDETERMINED"
            results.append({**row, "status": status, "evidence_binding": bound})
    freeze_file(folder / "applicability.json", results)
    return results


def trace_behavior(timeline, trajectories, rule_map, applicability, labels, gateway, folder):
    results = []
    for item in applicability:
        cp = item["cp"]
        index = timeline.order.index(cp)
        if item["status"] != "APPLICABLE" or not can_compare(trajectories, index):
            status = item["status"] if item["status"] != "APPLICABLE" else "UNDETERMINED"
            results.append({**item, "behavior_status": status})
            continue
        view = timeline.view(range(index + 1), endpoint=index)
        rule = rule_map[item["id"]]
        target = {key: rule[key] for key in ("applicable_when", "instruction", "rationale", "potential_regression")}
        data = {**decision_packet(timeline, view, trajectories, labels), "behavior_to_check": target, "endpoint": cp}
        response = gateway.task("intervention", data, folder / cp / item["id"], schema=Behavior)
        value = response.get("value", {})
        bound = view.bind(value.get("evidence_refs", []), timeline.order[:index + 1])
        status = "UNDETERMINED"
        preferred = next(label for label, group in labels.items() if group != "Frozen")
        baseline = next(label for label, group in labels.items() if group == "Frozen")
        if bound and value["degradation"] in {preferred, "BOTH"}:
            status = "POTENTIAL_DEGRADATION"
        elif bound and value["expected_behavior"] in {"BOTH", baseline}:
            status = "ALREADY_PRESENT" if value["expected_behavior"] == "BOTH" else "POTENTIAL_DEGRADATION"
        elif bound and value["expected_behavior"] in {preferred, "NEITHER"}:
            status = "NEW_BEHAVIOR" if value["expected_behavior"] == preferred else "UNCHANGED"
        results.append({**item, "behavior_status": status, "review": response, "behavior_evidence_binding": bound})
    freeze_file(folder / "behavior.json", results)
    return results


def assess(timeline, i, indices, trajectories, labels, skill_phrases, gateway, folder, *, confirm=True):
    if not can_compare(trajectories, i):
        return {"status": "CANDIDATE_PREFIX_UNAVAILABLE"}
    view = timeline.view(indices, endpoint=i)
    data = decision_packet(timeline, view, trajectories, labels, skill_phrases=skill_phrases)
    response = gateway.task("final_assessment", data, folder / "call", schema=FinalAssessment, model=PLAN["evaluator"])
    result = {"status": response["status"]}
    if response["status"] == "COMPLETE":
        value = response["value"]
        reported = value["overall_preference"]
        checkpoints = [timeline.order[x] for x in indices]
        validated = []
        findings = []
        for j, entry in enumerate(value["findings"], 1):
            binding = view.bind(entry["evidence_refs"], checkpoints)
            attached = {**entry, "evidence_binding": binding}
            if confirm and binding and reported in Direction and entry["local_preference"] == reported:
                claim = {key: entry[key] for key in ("clinical_issue", "contrast", "evidence_refs")}
                verdict = verify_claim(timeline, view, trajectories, labels, claim, reported, gateway,
                                       folder / "verification" / f"finding-{j:02}", model=PLAN["analyst"],
                                       skill_phrases=skill_phrases)
                attached["verification"] = verdict
                if verdict["passed"]:
                    validated.append(reported)
            findings.append(attached)
        risks = [{**row, "evidence_binding": view.bind(row["evidence_refs"], checkpoints)}
                 for row in value["serious_risks"]]
        result.update(reported_preference=reported, overall_preference=supported_preference(reported, validated),
                      acceptability=value["acceptability"], findings=findings, serious_risks=risks,
                      reported_both_materially_defective=value["both_materially_defective"])
    freeze_file(folder / "assessment.json", result)
    return result


def summary_row(result, patient, cp, pair, condition, labels, material_edge):
    new, prior = pair
    row = {"patient": patient, "cp": cp, "new_group": new, "prior_group": prior, "condition": condition,
           "material_edge": material_edge, "status": result["status"]}
    if result["status"] != "COMPLETE":
        return {**row, "outcome": "missing"}
    mappings = {f"{label}_BETTER": ("win" if group == new else "loss") for label, group in labels.items()}
    risks = {labels[item["candidate"]] for item in result["serious_risks"] if item["evidence_binding"]}
    return {**row, "outcome": mappings.get(result["overall_preference"],
                                           "tie" if result["overall_preference"] == "NO_MATERIAL_DIFFERENCE"
                                           else "indeterminate"),
            "reported_outcome": mappings.get(result["reported_preference"], result["reported_preference"]),
            "both_materially_defective": result["reported_both_materially_defective"] and
            all(result["acceptability"][label] == "CONCERN" for label in labels) and bool(
                [item for item in result["findings"] if item["evidence_binding"]]
            ),
            "new_serious_risk_positions": new in risks and prior not in risks,
            "prior_serious_risk_positions": prior in risks and new not in risks,
            "both_serious_risk_positions": new in risks and prior in risks}


def replay(snapshot, strategies, system, skill, gateway, out, workers, seed):
    cases = {key: snapshot.open(key, "Held-out") for key in HELDOUT}
    eligible = {key: case for key, case in cases.items() if len(case.order) >= 2 and case.material_pairs}
    pairs = planned_pairs(strategies)
    control = pairs == [("Frozen-repeat", "Frozen")]
    inputs = {
        "snapshot_sha256": snapshot.sha, "track_a_regression_system_sha256": snapshot.manifest[
            "natural_v2_prompt_sha256"], "study_groups": list(strategies), "paired_groups": pairs,
        "comparison_type": "IDENTICAL_SKILL_CONTROL" if control else "INTERVENTION",
        "patients": {key: {"run": case.run, "order": case.order, "material_pairs": case.material_pairs,
                           "eligible": key in eligible} for key, case in cases.items()},
    }
    freeze_file(out / "heldout-plan.json", inputs)
    if not eligible:
        return
    timelines = {key: Timeline(case) for key, case in eligible.items()}
    active_groups = list(dict.fromkeys(["Frozen", *(new for new, _ in pairs)]))
    rules = {group: strategies.get(group, strategies["Frozen"])["strategies"] for group in active_groups}

    def applicability_job(job):
        key, group = job
        return job, screen(timelines[key], rules[group], gateway, out / "applicability" / key / group)

    screens = dict(run_jobs(applicability_job, [(key, group) for key in eligible for group in active_groups], workers))

    def solver_job(job):
        key, group = job
        case = eligible[key]
        version = strategies.get(group, strategies["Frozen"])
        result = run_solver(case, PLAN["solver"], out / "heldout" / key / group, system, skill, gateway,
                            supplement=version["supplement"])
        log(f"REPLAY {key} {group} {result['status']} {len(result['checkpoints'])}/{len(case.order)}")
        return job, result

    solutions = dict(run_jobs(solver_job, [(key, group) for key in eligible for group in active_groups], workers))
    freeze_file(out / "heldout-trajectory-status.json", [
        {"patient": key, "group": group, "status": row["status"], "order": [c["cp"] for c in row["checkpoints"]],
         "contract_review_checkpoints": row["contract_review_checkpoints"]}
        for (key, group), row in solutions.items()
    ])

    def evaluate_job(job):
        key, pair, i, condition = job
        timeline = timelines[key]
        cp = timeline.order[i]
        indices = list(range(i + 1)) if condition == "longitudinal" else [i]
        new, prior = pair
        blind = mapping(seed, f"heldout/{key}/{cp}/{new}", new, prior)
        trajectories = {group: solutions[key, group] for group in pair}
        phrases = [row[field] for group in pair for row in rules[group]
                   for field in ("title", "applicable_when", "instruction")]
        root = out / "evaluation" / key / new / cp
        result = assess(timeline, i, indices, trajectories, blind, phrases, gateway, root / condition,
                        confirm=condition != "repeat")
        link = next((row for row in eligible[key].material_pairs if row["to"] == cp), None)
        log(f"EVAL {key} {new} {cp} {condition} {result['status']} {result.get('overall_preference', '')}")
        return summary_row(result, key, cp, pair, condition, blind, link)

    jobs = [(key, pair, i, condition) for key, case in eligible.items() for pair in pairs
            for i in range(len(case.order))
            for condition in (("pointwise", "longitudinal") if i else ("pointwise", "repeat"))]
    results = run_jobs(evaluate_job, jobs, workers)
    freeze_file(out / "heldout-evaluation.json", results)
    same_requests = []
    for key, case in eligible.items():
        cp = case.order[0]
        for new, prior in pairs:
            root = out / "evaluation" / key / new / cp
            paths = [root / mode / "call/request.json" for mode in ("pointwise", "repeat")]
            if not all(path.is_file() for path in paths):
                continue
            first, repeat = map(read_json, paths)
            if first["payload"] != repeat["payload"] or first["sha256"] != repeat["sha256"]:
                raise ValueError("TRACK_B_REPEATED_EVALUATOR_INPUT_CHANGED")
            observed = [row for row in results if (row["patient"], row["cp"], row["new_group"]) == (key, cp, new)]
            same_requests.append({"patient": key, "cp": cp, "new": new, "prior": prior,
                                  "identical_payload_sha256": first["sha256"],
                                  "reported_outcomes": [row.get("reported_outcome", row["status"]) for row in observed],
                                  "counts_as_longitudinal_gain": False})
    freeze_file(out / "heldout-identical-input-repeats.json", same_requests)
    counts = []
    for new, prior in pairs:
        candidates = [row for row in results if row["new_group"] == new]
        for key in [None, *eligible]:
            rows = [row for row in candidates if key is None or row["patient"] == key]
            for subset in ("pointwise", "longitudinal", "material_changes"):
                subset_rows = [row for row in rows if row["condition"] == subset or
                               (subset == "material_changes" and row["condition"] == "longitudinal"
                                and row["material_edge"])]
                counts.append({"patient": key, "new": new, "prior": prior, "subset": subset,
                               **pair_counts(subset_rows)})
    freeze_file(out / "heldout-summary.json", counts)

    def behavior_job(job):
        key, pair = job
        new, prior = pair
        blind = mapping(seed, f"behavior/{key}/{new}", new, prior)
        compared = {group: solutions[key, group] for group in pair}
        return {"patient": key, "group": new, "strategies": trace_behavior(
            timelines[key], compared, {row["id"]: row for row in rules[new]}, screens[key, new],
            blind, gateway, out / "behavior" / key / new,
        )}

    behavior = run_jobs(behavior_job, [(key, pair) for key in eligible for pair in pairs if not control], workers)
    freeze_file(out / "behavior-results.json", {"status": "EMPTY_INTERVENTION" if control else "COMPLETE",
                                                "groups": behavior})
