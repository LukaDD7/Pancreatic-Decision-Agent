"""One independent trajectory per patient, model, arm and repeat."""

from copy import deepcopy
from dataclasses import dataclass
import re

from pancreatic_agent.episode_construction.runtime import digest

from ..natural_decision_probe.runner import (
    _checked_attempt, _replace_receipt, bind_development_run, crossed_completion, now,
)
from ..pairwise_evolution_pilot.execution import freeze_file, response_json, write_text
from .contracts import BASE_STRATEGY, MANAGEMENT, STATE, V2_FIELDS, compact, consistency, parse_output, project_output, solver_system
from .inputs import load, require, text_hash


@dataclass(frozen=True)
class Job:
    patient: str
    model: str
    arm: str
    repeat: int
    stage: str = "main"
    history_in_user: bool = False
    natural: bool = False

    @property
    def key(self):
        return f"{self.stage}/{self.patient}/{self.model}/{self.arm}/r{self.repeat}"


def messages_for(case, job, system, position, prior):
    require(case.patient == job.patient and len(prior) == position < len(case.turns), "SOLVER_IDENTITY")
    messages = [{"role": "system", "content": system}]
    start = case.segment_start(position)
    management = []
    for index in range(start, position + 1):
        turn = case.turns[index]
        if index == position and management:
            state = (prior[index - 1].get("native_state") or None) if job.arm == "D2" else None
            if job.natural and job.arm == "D2":
                state = {field: (state or {}).get(field) for field in STATE}
            messages.append({"role": "user", "content": compact({"既往 Agent 记录": {
                "prior_management": management, "previous_patient_state": state}})})
        messages.append({"role": "user", "content": turn["user"]})
        if index == position:
            break
        previous = prior[index]
        require(previous["trajectory"] == job.key and previous["cp"] == turn["cp"]
                and previous["output"] is not None, "SOLVER_PREDECESSOR")
        fields = V2_FIELDS if job.arm == "D0" else MANAGEMENT
        if job.history_in_user:
            management.append({key: previous["output"][key] for key in fields})
            continue
        if job.arm == "D2" and index == position - 1:
            fields += STATE
        projected = {key: previous["output"][key] for key in fields}
        messages.append({"role": "assistant", "content": compact(projected)})
    return messages


def call(folder, key, gateway, model, messages):
    return crossed_completion(folder, key, gateway.routes[model], messages,
                              lambda payload: gateway.send(model, payload), resume=folder.exists(),
                              retry_truncation=False)


def source_resolution(refs, source_index, future=()):
    """A source number locates material; it does not prove a clinical assertion."""
    seen, rows = set(), []
    for raw in refs:
        match = re.fullmatch(r"\s*资料[\s\u3000]*(\d+)\s*", raw)
        ref = raw if raw in source_index else (f"资料 {int(match[1])}" if match else raw)
        state = ("BOUND" if ref in source_index else "FUTURE" if ref in future else "UNRESOLVED")
        duplicate = ref in seen
        rows.append({"raw": raw, "reference": ref, "status": "DUPLICATE" if duplicate else state,
                     "bindings": source_index[ref] if state == "BOUND" and not duplicate else []})
        seen.add(ref)
    return rows


def repair_payload(value, paths):
    # Ask for path-local replacements, including explicit deletion of unknown fields.
    # Empty paths mean the response could not be parsed at all.
    return {"原项": value, "待修订位置": [list(path) for path in paths],
            "要求": "只澄清原有表述与格式。保留原有临床方向、证据解释和未定判断。"
                    "不得补出原先没有表达的医学判断。"
                    "返回 {\"修订\":[{\"位置\":[字段名或数组下标],\"值\":原意对应的合法值}]}。"
                    "只移除契约外字段时，使用 {\"位置\":[...],\"删除\":true}。"
                    "无法明确原意时返回空列表。位置为空列表时，值为完整的格式化原对象。"}


def apply_edits(original, paths, edits):
    result = deepcopy(original)
    pending = set(paths)
    for edit in edits:
        if not isinstance(edit, dict) or not isinstance(edit.get("位置"), list):
            return original
        path = tuple(edit["位置"])
        if not all(type(part) in (str, int) for part in path) or path not in pending:
            return original
        pending.remove(path)
        if not path:
            result = edit.get("值")
            continue
        try:
            parent = result
            for part in path[:-1]:
                parent = parent[part]
            if edit.get("删除") is True:
                if not isinstance(parent, dict):
                    return original
                del parent[path[-1]]
            else:
                parent[path[-1]] = edit["值"]
        except (KeyError, TypeError, IndexError):
            return original
    return result


def valid_fields(value, problems, fields):
    if not isinstance(value, dict) or any(not path for path in problems):
        return {}
    invalid = {path[0] for path in problems}
    return {key: value[key] for key in fields if key in value and key not in invalid}


def normalize_reply(receipt, job, turn, position, case, messages, folder, gateway):
    raw = receipt.get("raw_assistant_text")
    if receipt["status"] != "COMPLETE":
        return None, [], None, [], {}, {}
    projected, removed = project_output(raw, job.arm)
    value, issues = parse_output(projected, job.arm)
    initial = [list(path) for path in issues]
    native = valid_fields(value, issues, STATE) if job.history_in_user else {}
    remaining = issues
    repair = None
    if issues and (not job.history_in_user or value is not None and () not in issues):
        feedback = repair_payload(value if value is not None else raw, issues)
        key = f"{job.key}/{turn['cp']}/repair"
        messages_with_feedback = [*messages, {"role": "assistant", "content": raw},
                                  {"role": "user", "content": compact(feedback)}]
        # A pre-normalization run may already have spent the single repair on a wider scope.
        # Reuse only the safe subset of those edits, without a second clinical generation.
        if removed and (prior := folder / "repair/request.json").is_file():
            prior_messages = load(prior)["payload"]["messages"]
            require(prior_messages[:-1] == messages_with_feedback[:-1], "SOLVER_REPAIR_PREFIX")
            fixed = _checked_attempt(prior.parent, key, gateway.routes[job.model], prior_messages)
        else:
            fixed = call(folder / "repair", key, gateway, job.model, messages_with_feedback)
        repair = {"feedback": feedback, "status": fixed["status"],
                  "raw": fixed.get("raw_assistant_text"), "remaining": initial}
        if fixed["status"] == "COMPLETE":
            try:
                edits = response_json(fixed["raw_assistant_text"])["修订"]
                if removed and isinstance(edits, list):
                    edits = [edit for edit in edits if not isinstance(edit, dict) or edit.get("位置") not in removed]
                revised = apply_edits(value, issues, edits) if isinstance(edits, list) else value
                value, remaining = parse_output(compact(revised), job.arm)
            except (KeyError, TypeError, ValueError):
                remaining = issues
            repair["remaining"] = [list(path) for path in remaining]
    if job.history_in_user and job.arm != "D0":
        management = valid_fields(value, remaining, MANAGEMENT)
        supplemental = {k: v for k, v in valid_fields(value, remaining, STATE).items() if k not in native}
        return (management | native if len(management) == len(MANAGEMENT) else None,
                initial, repair, removed, native, supplemental)
    return value if not remaining else None, initial, repair, removed, native, {}


def inspect_run(case, job, folder, system, route, rows):
    """Reconstruct the actual payloads from the sealed User and validated predecessors."""
    reports = []
    for index, row in enumerate(rows):
        if row["status"] == "MISSING_PREDECESSOR":
            require(index > case.segment_start(index) and rows[index - 1]["output"] is None,
                    "MISSING_PREDECESSOR_RECEIPT")
            continue
        cp = case.turns[index]["cp"]
        messages = messages_for(case, job, system, index, rows[:index])
        root = folder / cp / "primary"
        receipt = _checked_attempt(root, f"{job.key}/{cp}/primary", route, messages)
        require(receipt["status"] == row["transport_status"] and receipt.get("raw_assistant_text") == row["raw"],
                "SOLVER_READBACK")
        require(row["payload_sha256"] == digest({**route["parameters"], "messages": messages}), "SOLVER_PAYLOAD")
        reports.append(row["payload_sha256"])
    return reports


def trajectory(case, job, output, gateway, strategy=BASE_STRATEGY):
    require(case.patient == job.patient, "SOLVER_CASE")
    folder = output / job.key
    route = gateway.routes[job.model]
    system = solver_system(case.system, job.arm, strategy, history_in_user=job.history_in_user,
                           clarify_commitment=job.history_in_user, natural=job.natural)
    freeze_file(folder / "run.json", {
        "identity": job.key, "patient": job.patient, "arm": job.arm, "model": job.model,
        "repeat": job.repeat, "stage": job.stage, "case_sha256": case.bytes_sha256, "order": list(case.order),
        "scope_sha256": bind_development_run(case.scope, route, "track-b-v04-solver"),
        "route": route, "system_sha256": text_hash(system), "strategy_sha256": text_hash(strategy),
    })
    write_text(folder / "system.txt", system)
    rows = []
    for index, turn in enumerate(case.turns):
        cp = turn["cp"]
        row = {"trajectory": job.key, "cp": cp, "output": None}
        if index > case.segment_start(index) and rows[-1]["output"] is None:
            rows.append({**row, "status": "MISSING_PREDECESSOR"})
            continue
        messages = messages_for(case, job, system, index, rows)
        directory = folder / cp
        receipt = call(directory / "primary", f"{job.key}/{cp}/primary", gateway, job.model, messages)
        value, paths, repair, removed, native, supplemental = normalize_reply(
            receipt, job, turn, index, case, messages, directory, gateway)
        future = case.turns[-1]["source_index"]
        status = "COMPLETE" if value is not None else (
            "FORMAT_INVALID" if receipt["status"] == "COMPLETE" else receipt["status"])
        row.update(status=status, transport_status=receipt["status"], output=value,
                   raw=receipt.get("raw_assistant_text"), format_issues=paths, repair=repair,
                   excluded_wire_fields=removed,
                   consistency=consistency(value) if value else [],
                   sources=[source_resolution(action["sources"], turn["source_index"], future)
                            for action in value["actions"]] if value else [],
                   usage=receipt.get("usage"), seconds=receipt.get("elapsed_seconds"),
                   completion_id=receipt.get("completion_id"), started=now(),
                   payload_sha256=digest({**route["parameters"], "messages": messages}))
        if job.history_in_user:
            row.update(native_state=native, supplemental_state=supplemental, segment_start=index == case.segment_start(index))
        rows.append(row)
        artifact = directory / "decision.json"
        if artifact.is_file():
            previous = load(artifact)
            if previous["status"] != row["status"] or previous.get("output") != row["output"]:
                freeze_file(directory / f"decision-before-{digest(previous)[:16]}.json", previous)
        _replace_receipt(artifact, row)
        print(f"{job.key}/{cp} {status}", flush=True)
    observed = inspect_run(case, job, folder, system, route, rows)
    outcome = {"identity": job.key, "patient": job.patient, "model": job.model, "arm": job.arm,
               "repeat": job.repeat, "stage": job.stage, "checkpoints": rows,
               "strategy_sha256": text_hash(strategy), "system_sha256": text_hash(system),
               "rechecked_payloads": observed, "status": "COMPLETE" if all(row["output"] for row in rows) else "INCOMPLETE"}
    artifact = folder / "trajectory.json"
    if artifact.is_file():
        previous = load(artifact)
        if previous["status"] != outcome["status"]:
            freeze_file(folder / f"trajectory-before-{digest(previous)[:16]}.json", previous)
    _replace_receipt(artifact, outcome)
    return outcome
