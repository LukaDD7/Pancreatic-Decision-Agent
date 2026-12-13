"""Recheck real experiment packets against the frozen source and blind interfaces."""

import json

from pancreatic_agent.episode_construction.runtime import digest
from ..natural_decision_probe.evidence import NeedsReview
from .__main__ import verify_solver_requests
from .inputs import PLAN, text_hash


def load(path):
    return json.loads(path.read_bytes())


def user_message(payload):
    roles = [message["role"] for message in payload["messages"]]
    if roles != ["system", "user"]:
        raise NeedsReview("ES03_AUDIT_MESSAGE_ENVELOPE")
    return json.loads(payload["messages"][1]["content"])


def audit(out, cases):
    plan = load(out / "freeze/experiment.json")
    result = {"solver": {}, "roles": {}, "nested_learning_inputs": None}
    payload_hashes = {}
    for stage in ("experiment-a", "independent-replay"):
        n, completion_ids = 0, []
        for path in sorted((out / stage).glob("**/trajectory.json")):
            run = load(path)
            verify_solver_requests(path.parent, cases[run["patient"]], run)
            for row in run["checkpoints"]:
                directory = path.parent / row["cp"] / "primary"
                receipt = load(directory / "request.json")
                payload = receipt["payload"]
                system = payload["messages"][0]["content"]
                if text_hash(system) != run["prompt_sha256"] or receipt["sha256"] != row["payload_sha256"]:
                    raise NeedsReview("ES03_AUDIT_ACTUAL_SOLVER_PROMPT_BINDING")
                route = plan["routes"][payload["model"]]["parameters"]
                if payload != {**route, "messages": payload["messages"]}:
                    raise NeedsReview("ES03_AUDIT_ACTUAL_SOLVER_PARAMETERS")
                if stage == "experiment-a" and text_hash(system) != plan["effective_system_sha256"][run["condition"]]:
                    raise NeedsReview("ES03_AUDIT_EXPERIMENT_A_PROMPT")
                if stage == "independent-replay":
                    group = path.parent.parent.name
                    actual = load(out / "strategies" / group / "strategy.json")
                    if run["strategy_sha256"] != actual["strategy_sha256"] or text_hash(system) != actual["solver_system_sha256"]:
                        raise NeedsReview("ES03_AUDIT_HELDOUT_STRATEGY_SEAL")
                payload_hashes[row["request_key"]] = receipt["sha256"]
                completion = load(directory / "response.json").get("completion_id")
                if completion:
                    completion_ids.append(completion)
                n += 1
        result["solver"][stage] = {"receipts_rechecked": n, "provider_completion_ids": len(completion_ids),
                                   "distinct_provider_completion_ids": len(set(completion_ids))}
    learning = {}
    stages = {"comparator": "comparator", "verification": "verifier", "final-evaluation": "evaluator",
              "memory-evaluation": "evaluator", "mechanism": "mechanism"}
    for folder in sorted(out.glob("**/attempt-*/request.json")):
        relative = folder.relative_to(out)
        stage = relative.parts[0]
        role = stages.get(stage)
        if stage == "strategies":
            role = {"proposal": "evolver", "check": "strategy-check"}.get(relative.parts[2])
        if role is None:
            continue
        request = load(folder)
        payload = request["payload"]
        user = user_message(payload)
        route = plan["routes"][plan["role_models"][role]]["parameters"]
        if (payload != {**route, "messages": payload["messages"]} or request["sha256"] != digest(payload)
                or text_hash(payload["messages"][0]["content"]) != plan["effective_system_sha256"][role]):
            raise NeedsReview(f"ES03_AUDIT_FROZEN_ROLE_PACKET:{role}")
        name = role if stage == "strategies" else stage
        result["roles"][name] = result["roles"].get(name, 0) + 1
        if role == "evolver":
            group = relative.parts[1]
            if group in learning:
                raise NeedsReview("ES03_AUDIT_MULTIPLE_EVOLVER_ATTEMPTS")
            learning[group] = user
        if role == "evaluator":
            if set(user) != {"decision_contract", "focus", "clinical_timeline", "candidates"}:
                raise NeedsReview("ES03_AUDIT_EVALUATOR_EXTRA_INPUT")
            if any(set(step) != {"checkpoint", "decision"} for chain in user["candidates"].values() for step in chain):
                raise NeedsReview("ES03_AUDIT_EVALUATOR_STATE_LEAK")
    if set(learning) == set(PLAN["groups"][1:]):
        reflection, contrast, pairwise = [learning[group] for group in PLAN["groups"][1:]]
        stripped_pairwise = {**pairwise, "cases": [{key: value for key, value in row.items() if key != "verified_pairwise_findings"}
                                                   for row in pairwise["cases"]]}
        stripped_contrast = {**contrast, "cases": [{key: value for key, value in row.items() if key != "alternate_trajectories"}
                                                   for row in contrast["cases"]]}
        if stripped_pairwise != contrast or stripped_contrast != reflection or {row["patient"] for row in reflection["cases"]} != PLAN["learning"].keys():
            raise NeedsReview("ES03_AUDIT_LEARNING_INPUT_MISMATCH")
        result["nested_learning_inputs"] = {"shared_reflection_sha256": digest(reflection),
                                             "shared_contrast_sha256": digest(contrast),
                                             "pairwise_sha256": digest(pairwise),
                                             "verified_findings": sum(len(row["verified_pairwise_findings"]) for row in pairwise["cases"])}
    result["solver_payload_inventory_sha256"] = digest(payload_hashes)
    return result
