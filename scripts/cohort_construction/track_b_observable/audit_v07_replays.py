"""Recheck actual replay requests against frozen case order and predecessor state."""

from __future__ import annotations

import json
from pathlib import Path

from pancreatic_agent.episode_construction.runtime import digest

from .contracts import solver_system
from .inputs import text_hash
from .solver import Job, messages_for
from .v07 import DEEPSEEK, KIMI, OUT, STRATEGIES, _json, _load_strategy, _out, _sha, load_cases


PATIENTS = ("TRACKA-001", "TRACKA-007")


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def audit_natural_case(patient: str, case, model: str, arm: str, repeat: int) -> dict:
    folder = _out("natural", patient, model, arm, f"r{repeat}")
    run = read_json(folder / "run.json")
    trajectory = read_json(folder / "trajectory.json")
    system = (folder / "system.txt").read_text(encoding="utf-8")
    job = Job(patient, model, arm, repeat, stage="natural", history_in_user=True, natural=True)
    rows = trajectory.get("checkpoints", [])
    observed_order = [row.get("cp") for row in rows]
    checks = []
    for position, turn in enumerate(case.turns):
        cp = turn["cp"]
        row = rows[position] if position < len(rows) else {}
        request_path = folder / cp / "primary" / "request.json"
        if not request_path.is_file():
            checks.append({"cp": cp, "request_present": False})
            continue
        request = read_json(request_path)
        payload = request.get("payload", {})
        actual_messages = payload.get("messages", [])
        expected_messages = messages_for(case, job, system, position, rows[:position])
        actual_record = next((message for message in actual_messages
                              if message.get("role") == "user"
                              and "既往 Agent 记录" in message.get("content", "")), None)
        state_check = "NOT_APPLICABLE"
        if position > case.segment_start(position):
            previous = rows[position - 1]
            expected_predecessor = case.turns[position - 1]["cp"]
            try:
                record = json.loads(actual_record["content"])["既往 Agent 记录"]
                actual_state = record.get("previous_patient_state")
                previous_native = previous.get("native_state") or None
                expected_state = ({key: (previous_native or {}).get(key)
                                   for key in ("clinical_evidence", "unresolved_issues")}
                                  if arm == "D2" else None)
                state_check = "MATCH" if actual_state == expected_state else "MISMATCH"
            except (TypeError, KeyError, ValueError):
                expected_predecessor = case.turns[position - 1]["cp"]
                state_check = "MISSING_OR_UNREADABLE"
        else:
            expected_predecessor = turn.get("episode_adjacent_from")
        previous_checkpoint = (case.turns[position - 1]["cp"]
                               if position > case.segment_start(position) else None)
        checks.append({
            "cp": cp,
            "episode_adjacent_from": turn.get("episode_adjacent_from"),
            "replay_predecessor_cp": previous_checkpoint,
            "request_present": True,
            "request_model_matches": payload.get("model") == model,
            "request_hash_matches_payload": request.get("sha256") == digest(payload),
            "request_messages_match_reconstruction": actual_messages == expected_messages,
            "native_state_predecessor_matches": state_check,
            "payload_sha256_matches_trajectory": row.get("payload_sha256") == digest({
                **{key: value for key, value in payload.items() if key != "messages"},
                "messages": actual_messages,
            }),
        })
    return {
        "patient": patient,
        "model": model,
        "arm": arm,
        "repeat": repeat,
        "expected_order": list(case.order),
        "run_order": run.get("order"),
        "trajectory_order": observed_order,
        "run_order_matches_frozen": run.get("order") == list(case.order),
        "trajectory_order_matches_frozen": observed_order == list(case.order),
        "case_sha256_matches_frozen": run.get("case_sha256") == case.bytes_sha256,
        "system_sha256_matches": run.get("system_sha256") == text_hash(system),
        "checkpoint_checks": checks,
    }


def audit_strategy_replays(patient: str, case, repeat: int) -> list[dict]:
    results = []
    for name, (_, expected_hash) in STRATEGIES.items():
        folder = _out("rq3", name, patient, DEEPSEEK, "D2", f"r{repeat}")
        if not (folder / "run.json").is_file():
            results.append({"patient": patient, "strategy": name, "repeat": repeat,
                            "status": "NOT_RUN"})
            continue
        run = read_json(folder / "run.json")
        trajectory = read_json(folder / "trajectory.json")
        strategy_text = _load_strategy(name)
        system = (folder / "system.txt").read_text(encoding="utf-8")
        results.append({
            "patient": patient,
            "strategy": name,
            "repeat": repeat,
            "status": trajectory.get("status"),
            "expected_order": list(case.order),
            "run_order": run.get("order"),
            "trajectory_order": [row.get("cp") for row in trajectory.get("checkpoints", [])],
            "run_order_matches_frozen": run.get("order") == list(case.order),
            "trajectory_order_matches_frozen": [row.get("cp") for row in trajectory.get("checkpoints", [])] == list(case.order),
            "approved_strategy_hash_matches": _sha(Path(STRATEGIES[name][0]).resolve()) == expected_hash,
            "recorded_strategy_hash_matches": run.get("strategy_sha256") == expected_hash,
            "actual_system_contains_approved_text": strategy_text in system,
            "actual_system_sha256_matches": run.get("system_sha256") == text_hash(system),
        })
    return results


def audit_old_rq3_reviews(patient: str, case) -> list[dict]:
    results = []
    for name in STRATEGIES:
        for repeat in (1, 2):
            for position, turn in enumerate(case.turns):
                cp = turn["cp"]
                folder = _out("rq3", "reviews", name, patient, f"r{repeat}", cp)
                request_path = folder / "request.json"
                if not request_path.is_file():
                    results.append({"patient": patient, "strategy": name, "repeat": repeat,
                                    "cp": cp, "status": "NOT_FOUND"})
                    continue
                payload = read_json(request_path).get("payload", {})
                messages = payload.get("messages", [])
                try:
                    user = json.loads(messages[-1]["content"])
                except (IndexError, KeyError, ValueError, TypeError):
                    user = {}
                expected_previous = case.turns[position - 1]["cp"] if position else None
                results.append({"patient": patient, "strategy": name, "repeat": repeat,
                                "cp": cp, "status": "READ",
                                "contains_source_labels": bool({"original_decision", "new_decision", "strategy"} & set(user)),
                                "contains_predecessor_decisions": bool(
                                    {"previous_checkpoint", "previous_decisions", "previous_candidates"} & set(user)),
                                "expected_previous_checkpoint": expected_previous})
    return results


def audit_rq1_predecessors(patient: str, case, model: str, repeat: int) -> list[dict]:
    results = []
    for position, turn in enumerate(case.turns):
        cp = turn["cp"]
        previous = case.turns[position - 1]["cp"] if position > 0 else None
        row = {"patient": patient, "model": model, "repeat": repeat, "cp": cp,
               "expected_replay_predecessor": previous,
               "expected_episode_predecessor": turn.get("episode_adjacent_from")}
        for stage, field in (("rq1", "previous_checkpoint"),
                             ("rq1-paired", "research_predecessor_cp")):
            path = _out(stage, "tasks", f"{patient}-{model}-r{repeat}-{cp}.json")
            if stage == "rq1-paired":
                path = _out(stage, "tasks", f"{patient}-{model}-r{repeat}-{cp}.json")
            if not path.is_file():
                row[field] = "NOT_FOUND"
                continue
            task = read_json(path)
            row[field] = task.get(field)
        results.append(row)
    return results


def main() -> None:
    cases, audit = load_cases(patients=PATIENTS)
    report = {
        "source_index_sha256": audit["index_sha256"],
        "patients": {},
        "summary": {"natural_trajectories": 0, "natural_requests": 0,
                    "natural_request_mismatches": 0, "strategy_runs": 0,
                    "strategy_order_or_injection_mismatches": 0},
    }
    for patient, case in cases.items():
        patient_report = {"order_and_predecessors": [
            {"position": index + 1, "cp": turn["cp"],
             "replay_predecessor_cp": case.turns[index - 1]["cp"] if index else None,
             "episode_adjacent_from": turn.get("episode_adjacent_from")}
            for index, turn in enumerate(case.turns)],
            "natural_trajectories": [], "rq1_predecessors": [],
            "strategy_replays": [], "old_rq3_review_input_audit": []}
        for model in (DEEPSEEK, KIMI):
            for arm in ("D1", "D2"):
                for repeat in (1, 2):
                    row = audit_natural_case(patient, case, model, arm, repeat)
                    patient_report["natural_trajectories"].append(row)
                    report["summary"]["natural_trajectories"] += 1
                    report["summary"]["natural_requests"] += len(row["checkpoint_checks"])
                    report["summary"]["natural_request_mismatches"] += sum(
                        not (check.get("request_present") and check.get("request_model_matches")
                             and check.get("request_hash_matches_payload")
                             and check.get("request_messages_match_reconstruction")
                             and check.get("native_state_predecessor_matches") in {"MATCH", "NOT_APPLICABLE"}
                             and check.get("payload_sha256_matches_trajectory"))
                        for check in row["checkpoint_checks"])
                    if model == DEEPSEEK:
                        patient_report["rq1_predecessors"].extend(audit_rq1_predecessors(patient, case, model, repeat))
        for repeat in (1, 2):
            rows = audit_strategy_replays(patient, case, repeat)
            patient_report["strategy_replays"].extend(rows)
            report["summary"]["strategy_runs"] += sum(row.get("status") != "NOT_RUN" for row in rows)
            report["summary"]["strategy_order_or_injection_mismatches"] += sum(
                row.get("status") != "NOT_RUN" and not all(row.get(field) for field in (
                    "run_order_matches_frozen", "trajectory_order_matches_frozen",
                    "approved_strategy_hash_matches", "recorded_strategy_hash_matches",
                    "actual_system_contains_approved_text", "actual_system_sha256_matches"))
                for row in rows)
            patient_report["old_rq3_review_input_audit"].extend(audit_old_rq3_reviews(patient, case))
        report["patients"][patient] = patient_report
    output = _out("audit", "actual-replay-chain-v07.json")
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _json(output, report)
    print(json.dumps({"output": str(output.relative_to(OUT.resolve())), **report["summary"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
