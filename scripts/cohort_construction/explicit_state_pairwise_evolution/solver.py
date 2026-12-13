"""One Decision Agent maintains State and Decision in the same primary reply."""

from copy import deepcopy

from pancreatic_agent.episode_construction.runtime import digest
from ..natural_decision_probe.runner import (
    _exclusive_run, _replace_receipt, bind_development_run, crossed_completion, decision_issues, now,
)
from ..pairwise_evolution_pilot.execution import freeze_file, response_json
from .inputs import STATE_PROPERTIES, compact, solver_system, text_hash

DECISION_FIELDS = ("mode", "assessment", "next_step", "actions", "conditions")
ACTION_FIELDS = ("action_id", "action", "reason", "sources")


def state_parts(candidate):
    if not isinstance(candidate, dict):
        return {}, list(STATE_PROPERTIES), []
    valid, bad = {}, []
    for key in STATE_PROPERTIES:
        value = candidate.get(key)
        kind_ok = (isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)
                   if key == "unresolved_issues" else isinstance(value, str) and bool(value.strip()))
        if kind_ok:
            valid[key] = value
        else:
            bad.append(key)
    return valid, bad, sorted(candidate.keys() - STATE_PROPERTIES.keys())


def fields_from(raw, sources):
    return decision_issues(raw, sources, action_ids=True)


def decision_fields(candidate):
    if candidate is None:
        return None
    decision = {key: deepcopy(candidate[key]) for key in DECISION_FIELDS}
    decision["actions"] = [{key: action[key] for key in ACTION_FIELDS} for action in decision["actions"]]
    return decision


def read_candidate(raw, sources, condition, repair):
    candidate, decision_errors = fields_from(raw, sources)
    state, missing, extras = state_parts((candidate or {}).get("patient_state")) if condition == "A1" else ({}, [], [])
    original_errors = [*decision_errors, *(f"/patient_state/{field}" for field in missing),
                       *(f"/patient_state/{field}:extra" for field in extras)]
    if condition == "A0" and candidate and "patient_state" in candidate:
        original_errors.append("/patient_state:unexpected_in_A0")
    if decision_errors or missing:
        fields = (list(DECISION_FIELDS) if candidate is None else
                  sorted({path.split("/")[1] for path in decision_errors}))
        repair_fields = {"decision_fields": fields, "patient_state_fields": missing}
        response = repair(repair_fields)
        if response["status"] == "COMPLETE":
            try:
                fix = response_json(response["raw_assistant_text"])
            except ValueError:
                fix = {}
            updated = deepcopy(candidate or {})
            for field in fields:
                if field not in fix:
                    continue
                if field != "actions" or not isinstance(updated.get("actions"), list):
                    updated[field] = fix[field]
                    continue
                # Preserve valid sibling actions when the repair concerns a subset.
                action_errors = [path.split("/")[2] for path in decision_errors if path.startswith("/actions/")]
                if "/actions" in decision_errors:
                    updated[field] = fix[field]
                elif isinstance(fix[field], list) and len(fix[field]) == len(updated[field]):
                    for index in {int(item) for item in action_errors}:
                        updated[field][index] = fix[field][index]
            candidate, decision_errors = fields_from(compact(updated), sources)
            repaired_state, _, _ = state_parts(fix.get("patient_state"))
            state.update({field: repaired_state[field] for field in missing if field in repaired_state})
            missing = [field for field in missing if field not in state]
    return {
        "decision": decision_fields(candidate) if not decision_errors else None,
        "patient_state": state if condition == "A1" and not missing else None,
        **({"partial_patient_state": state} if missing else {}),
        "primary_contract_issues": original_errors,
        "unresolved_contract_issues": [*decision_errors, *(f"/patient_state/{field}" for field in missing)],
    }


def messages_for(system, case, cp, prior, state, condition):
    user = {**case.common_users[cp], "prior_decisions": prior}
    if condition == "A1":
        user["previous_patient_state"] = state
    return [{"role": "system", "content": system}, {"role": "user", "content": compact(user)}]


@_exclusive_run
def _run(turns, scope, route, system, out, send, *, case, condition, strategy, prompts, key):
    release = bind_development_run(scope, route, "track-b-explicit-state-v03")
    run = {"run_key": key, "patient": case.patient, "condition": condition, "route": route,
           "scope": scope, "release_sha256": release, "prompt_sha256": text_hash(system),
           "strategy_sha256": text_hash(strategy), "order": case.order}
    freeze_file(out / "run.json", run)
    prior, checkpoints, state = [], [], None
    for turn in turns:
        cp = turn["cp"]
        directory = out / cp / "primary"
        messages = messages_for(system, case, cp, prior, state, condition)
        request_key = f"{key}/{cp}/primary"
        receipt = crossed_completion(directory, request_key, route, messages, send, resume=directory.exists())
        row = {
            "cp": cp, "permission_sha256": scope["checkpoint_permissions"][cp],
            "licensed_user_sha256": digest(case.common_users[cp]),
            "request_key": request_key, "payload_sha256": digest({**route["parameters"], "messages": messages}),
            "transport_status": receipt["status"], "raw_output": receipt.get("raw_assistant_text"),
            "decision": None, "patient_state": None, "repair": None,
            **{name: receipt.get(name) for name in ("reported_model", "system_fingerprint", "elapsed_seconds", "usage")},
        }
        checkpoints.append(row)
        if receipt["status"] != "COMPLETE":
            break

        def repair(fields):
            repair_dir = out / cp / "repair"
            repair_messages = [*messages, {
                "role": "user",
                "content": compact({"instruction": prompts["repair"], "repair_fields": fields,
                                    "candidate_answer": row["raw_output"]}),
            }]
            fixed = crossed_completion(repair_dir, f"{key}/{cp}/repair", route, repair_messages, send,
                                       resume=repair_dir.exists())
            row["repair"] = {"fields": fields, "status": fixed["status"],
                             "response_sha256": fixed.get("response_sha256")}
            return fixed

        row.update(read_candidate(row["raw_output"], case.active_sources[cp], condition, repair))
        if row["decision"] is None:
            break
        prior.append({"checkpoint": cp, "agent_recommendation": row["decision"]})
        state = row["patient_state"]
    status = "COMPLETE"
    if len(checkpoints) != len(turns) or any(row["decision"] is None for row in checkpoints):
        status = "INCOMPLETE"
    elif condition == "A1" and any(row["patient_state"] is None for row in checkpoints):
        status = "STATE_INCOMPLETE"
    result = {**run, "status": status, "checkpoints": checkpoints}
    artifact = out / "trajectory.json"
    if artifact.is_file():
        old = response_json(artifact.read_text(encoding="utf-8"))
        if {key: value for key, value in old.items() if key != "finished_at_utc"} == result:
            return old
        freeze_file(out / f"trajectory-previous-{digest(old)}.json", old)
    result["finished_at_utc"] = now()
    _replace_receipt(artifact, result)
    return result


def trajectory(case, model, condition, repeat, strategy, gateway, prompts, out, *, stage):
    route = gateway.routes[model]
    key = f"{stage}/{case.patient}/{model}/{condition}/r{repeat}"
    return _run(case.release.turns, case.release.scope, route, solver_system(prompts, strategy, condition), out,
                lambda payload: gateway.send(model, payload),
                case=case, condition=condition, strategy=strategy, prompts=prompts, key=key)
