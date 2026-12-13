"""Audit the paid wire receipts against the actual frozen Users and review views."""

import re
from collections import Counter
from itertools import product

from pancreatic_agent.episode_construction.runtime import digest

from ..explicit_state_pairwise_evolution.evolution import MATERIAL_ID
from ..pairwise_evolution_pilot.execution import response_json
from .__main__ import MODELS, REPEATS
from .evidence import Timeline
from .inputs import load, require
from .mechanism import REPLAY_LOCATOR, blind_replay_target
from .solver import Job

CHECKPOINT_SCOPE = re.compile(r"(?<![A-Za-z0-9])SCALE-\d+/CP\d+(?![A-Za-z0-9])")


def proposal_source_bindings(proposal, payload, timelines):
    """Resolve analysis locators from the actual Evolver request without editing its seal."""
    allowed = set()
    for entry in payload["cases"]:
        patient = entry["case"]
        timeline = timelines[patient]
        timeline.assert_prefix(timeline.order[-1], entry["clinical_timeline"])
        for cp in timeline.order:
            allowed.add(f"{patient}/{cp}")
            allowed.update(f"{patient}/{cp}/{ref}" for ref in timeline.turn(cp)["source_index"])
        for key in ("target_trajectories", "alternate_trajectories"):
            for trace in entry.get(key, []):
                allowed.add(trace["trajectory"])
                allowed.update(step["id"] for step in trace["checkpoints"])
        allowed.update(item["id"] for item in entry.get("verified_pairwise_findings", []))

    bindings = []
    for raw in dict.fromkeys(proposal["analysis"]["supporting_material"]):
        locations = {raw} if raw in allowed else set(MATERIAL_ID.findall(raw) or CHECKPOINT_SCOPE.findall(raw))
        candidates = sorted(locations & allowed)
        row = {"reference": raw, "candidates": candidates}
        if len(locations) > 1:
            row["binding"] = "AMBIGUOUS"
        elif candidates:
            row["binding"] = "BOUND_CHECKPOINT" if CHECKPOINT_SCOPE.fullmatch(candidates[0]) else "BOUND_MATERIAL"
        else:
            row["binding"] = "UNRESOLVED"
        bindings.append(row)
    return bindings


def audit(out, cases):
    case_lookup = {case.patient: Timeline(case) for case in cases.values()}
    experiment = load(out / "freeze/experiment.json")
    review_attempts = Counter()
    solver_responses, first_pairs, same_completion = set(), [], []
    proposal_bindings = {}
    solver_rows = 0
    for patient, model, repeat in product(cases, MODELS, REPEATS):
        folders = [out / Job(patient, model, arm, repeat).key / cases[patient].order[0] / "primary"
                   for arm in ("D1", "D2")]
        if all((folder / "request.json").is_file() for folder in folders):
            left, right = [load(folder / "request.json")["payload"] for folder in folders]
            require(left == right, "ACTUAL_D1_D2_FIRST_REQUEST_DIFFERENCE")
            first_pairs.append({"patient": patient, "model": model, "repeat": repeat, "payload_sha256": digest(left)})
    for path in sorted(out.glob("**/attempt-*/request.json")):
        request = load(path)
        payload = request["payload"]
        relative = path.relative_to(out)
        stage = relative.parts[0]
        require(request["sha256"] == digest(payload), "ACTUAL_WIRE_SHA")
        model = payload["model"]
        require(experiment["routes"][model]["parameters"] == {k: v for k, v in payload.items() if k != "messages"},
                "ACTUAL_WIRE_ROUTE")
        reply_path = path.with_name("response.json")
        if stage in {"main", "replay"}:
            solver_rows += 1
            if reply_path.is_file() and (completion_id := load(reply_path).get("completion_id")):
                if completion_id in solver_responses:
                    same_completion.append(relative.as_posix())
                solver_responses.add(completion_id)
            continue
        messages = payload["messages"]
        require([item["role"] for item in messages] == ["system", "user"], "REVIEW_ROLE_ENVELOPE")
        user = response_json(messages[-1]["content"])
        if "clinical_timeline" in user:
            patient = next((part for part in relative.parts if part in case_lookup), None)
            require(patient is not None, "REVIEW_CASE_IDENTITY")
            timeline = case_lookup[patient]
            focus = user.get("focus", timeline.order[-1])
            timeline.assert_prefix(focus, user["clinical_timeline"])
            for field in ("candidates", "current_candidates", "prior_candidates"):
                if user.get(field) is not None:
                    require(set(user[field]) == {"A", "B"}, "REVIEW_BLIND_CANDIDATE_LABELS")
            if stage == "mechanism" and "opportunities" in relative.parts:
                require("current_candidates" not in user, "REVIEW_OPPORTUNITY_HAS_CURRENT_CANDIDATE")
            if stage == "verification":
                require(user["claim_under_review"]["checkpoint"] == focus, "REVIEW_CLAIM_TIME")
            if stage == "replay-review" and "observable_behavior" in user:
                target = load(out / "strategies" / relative.parts[6] / "behavior-target.json")["target"]
                projected = user["observable_behavior"]
                require(projected == blind_replay_target(target), "REPLAY_TARGET_PROJECTION")
                require(not any(REPLAY_LOCATOR.search(text) for text in projected.values()), "REPLAY_TARGET_CONTAINS_CASE_LOCATOR")
        if stage == "strategies":
            if "proposal" in relative.parts:
                group = relative.parts[1]
                require(all("verified_pairwise_findings" in case for case in user["cases"]) == (group == "Pairwise")
                        and all("alternate_trajectories" in case for case in user["cases"]) == (group != "Reflection"),
                        "ACTUAL_EVOLVER_SCOPE")
                seal = out / "strategies" / group / "strategy.json"
                if seal.is_file():
                    strategy = load(seal)
                    if strategy["proposal"] and path.parent.parent == out / strategy["response"]["call"]:
                        require(strategy["input_sha256"] == digest(user), "ACTUAL_EVOLVER_INPUT_IDENTITY")
                        proposal_bindings[group] = proposal_source_bindings(strategy["proposal"], user, case_lookup)
            if "check" in relative.parts:
                require(set(user) == {"fixed_decision_contract", "base_strategy", "proposed_strategy"},
                        "ACTUAL_STRATEGY_CHECK_SCOPE")
        review_attempts[stage] += 1
    return {"solver_physical_attempts_checked": solver_rows, "first_request_pairs_identical": first_pairs,
            "distinct_provider_completion_ids": len(solver_responses),
            "repeated_provider_completion_id_locations": same_completion,
            "review_wire_scope_checks": dict(review_attempts), "proposal_analysis_locations": proposal_bindings}
