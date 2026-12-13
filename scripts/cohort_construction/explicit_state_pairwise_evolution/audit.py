"""Recheck real experiment packets against the frozen source and blind interfaces."""

import json

from pancreatic_agent.episode_construction.runtime import digest
from ..natural_decision_probe.evidence import NeedsReview
from .__main__ import verify_solver_requests
from .evolution import learning_input
from .inputs import PLAN, solver_system, text_hash
from .review import Timeline


def load(path):
    return json.loads(path.read_bytes())


def user_message(payload):
    roles = [message["role"] for message in payload["messages"]]
    if roles != ["system", "user"]:
        raise NeedsReview("ES03_AUDIT_MESSAGE_ENVELOPE")
    return json.loads(payload["messages"][1]["content"])


def expected_review_order(timeline, role, user):
    order = timeline.case.order
    if role in {"comparator", "mechanism"}:
        return order
    if role == "verifier":
        scope = user["scope_to_verify"]["checkpoints"]
        if not scope or scope != [cp for cp in order if cp in scope]:
            raise NeedsReview("ES03_AUDIT_VERIFICATION_SCOPE")
        return order[:order.index(scope[-1]) + 1]
    focus = user["focus"]
    if set(focus) == {"checkpoint"} and focus["checkpoint"] in order:
        return [focus["checkpoint"]]
    if focus in timeline.case.material_edges:
        return order[:order.index(focus["to"]) + 1]
    raise NeedsReview("ES03_AUDIT_EVALUATION_SCOPE")


def audit_review_packet(timeline, role, user):
    order = expected_review_order(timeline, role, user)
    if user["clinical_timeline"] != timeline.packet(order):
        raise NeedsReview(f"ES03_AUDIT_REVIEW_EVIDENCE_SCOPE:{role}")
    if role in {"comparator", "verifier", "evaluator"}:
        fields = {"checkpoint", "decision"} | ({"patient_state"} if role != "evaluator" else set())
        if set(user["candidates"]) != {"A", "B"} or any(
            [step["checkpoint"] for step in chain] != order or any(set(step) != fields for step in chain)
            for chain in user["candidates"].values()
        ):
            raise NeedsReview(f"ES03_AUDIT_REVIEW_CANDIDATE_SCOPE:{role}")


def audit(out, cases):
    plan = load(out / "freeze/experiment.json")
    prompts = {name: (out / "freeze" / f"{name}.md").read_text(encoding="utf-8")
               for name in plan["prompt_sha256"]}
    if {name: text_hash(text) for name, text in prompts.items()} != plan["prompt_sha256"]:
        raise NeedsReview("ES03_AUDIT_FROZEN_PROMPT_MODULE_HASH")
    strategy_systems = {}
    lock = out / "freeze/strategy-lock.json"
    if lock.is_file():
        for group, key in load(lock)["groups"].items():
            folder = out / "strategies" / group
            text = (folder / "Decision-Strategy.md").read_text(encoding="utf-8")
            system = solver_system(prompts, text, "A1")
            artifact = load(folder / "strategy.json")
            if (key != text_hash(text) or key != artifact["strategy_sha256"]
                    or text_hash(system) != artifact["solver_system_sha256"]):
                raise NeedsReview("ES03_AUDIT_DEPLOYED_STRATEGY_ONLY")
            strategy_systems[group] = (key, system)
    timelines = {patient: Timeline(case) for patient, case in cases.items()}
    result = {"solver": {}, "roles": {}, "review_timeline_scope_checks": {}, "nested_learning_inputs": None,
              "strategy_only_system_checks": len(strategy_systems)}
    payload_hashes, learning_runs = {}, {}
    for stage in ("experiment-a", "independent-replay"):
        n, completion_ids = 0, []
        for path in sorted((out / stage).glob("**/trajectory.json")):
            run = load(path)
            verify_solver_requests(path.parent, cases[run["patient"]], run)
            if stage == "experiment-a":
                patient, model, condition, repeat = path.parent.relative_to(out / stage).parts
                learning_runs[(patient, model, condition, int(repeat[1:]))] = run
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
                    if (run["strategy_sha256"], system) != strategy_systems[group]:
                        raise NeedsReview("ES03_AUDIT_HELDOUT_STRATEGY_SEAL")
                payload_hashes[row["request_key"]] = receipt["sha256"]
                response = load(directory / "response.json")
                if row["raw_output"] != response.get("raw_assistant_text"):
                    raise NeedsReview("ES03_AUDIT_SOLVER_RAW_REPLY_MISMATCH")
                completion = response.get("completion_id")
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
        if user.get("decision_contract") != prompts["decision-contract"]:
            raise NeedsReview(f"ES03_AUDIT_SHARED_DECISION_CONTRACT:{role}")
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
        if stage in stages:
            patient = relative.parts[2] if role == "mechanism" else relative.parts[1]
            split = "evaluation" if stage in {"final-evaluation", "mechanism"} else "learning"
            if patient not in PLAN[split]:
                raise NeedsReview(f"ES03_AUDIT_REVIEW_PATIENT_SCOPE:{role}")
            audit_review_packet(timelines[patient], role, user)
            checks = result["review_timeline_scope_checks"]
            checks[stage] = checks.get(stage, 0) + 1
    if set(learning) == set(PLAN["groups"][1:]):
        reflection, contrast, pairwise = [learning[group] for group in PLAN["groups"][1:]]
        stripped_pairwise = {**pairwise, "cases": [{key: value for key, value in row.items() if key != "verified_pairwise_findings"}
                                                   for row in pairwise["cases"]]}
        stripped_contrast = {**contrast, "cases": [{key: value for key, value in row.items() if key != "alternate_trajectories"}
                                                   for row in contrast["cases"]]}
        if stripped_pairwise != contrast or stripped_contrast != reflection or {row["patient"] for row in reflection["cases"]} != PLAN["learning"].keys():
            raise NeedsReview("ES03_AUDIT_LEARNING_INPUT_MISMATCH")
        learning_cases = {patient: timelines[patient] for patient in PLAN["learning"]}
        comparisons = [load(out / "comparator" / patient / f"r{repeat}" / "comparison.json")
                       for patient in PLAN["learning"] for repeat in PLAN["repeats"]]
        verification = {path.parent.name: load(path) for path in (out / "verification").glob("*/*/verification.json")}
        for group, user in learning.items():
            expected, _ = learning_input(group, learning_cases, learning_runs, comparisons, verification, prompts)
            if user != expected:
                raise NeedsReview(f"ES03_AUDIT_ACTUAL_EVOLVER_INPUT:{group}")
        result["nested_learning_inputs"] = {"shared_reflection_sha256": digest(reflection),
                                             "shared_contrast_sha256": digest(contrast),
                                             "pairwise_sha256": digest(pairwise),
                                             "verified_findings": sum(len(row["verified_pairwise_findings"]) for row in pairwise["cases"])}
    result["solver_payload_inventory_sha256"] = digest(payload_hashes)
    return result
