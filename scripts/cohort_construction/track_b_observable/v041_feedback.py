"""Reconstruct sealed feedback and rejudge scoped behaviors with the existing review route."""

from collections import Counter
from pathlib import Path
from typing import Literal

from pancreatic_agent.episode_construction.runtime import digest

from ..natural_decision_probe.runner import _checked_attempt, _replace_receipt
from ..pairwise_evolution_pilot.comparison import mapping
from ..pairwise_evolution_pilot.execution import freeze_file, write_text
from .__main__ import DEEPSEEK, KIMI, parallel
from .contracts import MANAGEMENT, Text, Wire
from .evolution import GROUPS
from .inputs import bytes_hash, load, require
from .mechanism import GOOD
from .review import configured_review_system, invoke, prefix_candidates, review_view, validated


AUDIT_TASK = """按给定时点的许可原文，独立复判匿名候选在待核临床问题上的实际行为。没有历史偏好或策略。
分别判断原文事实、候选自己声明的条件、可观察的具体行动，以及依赖临床合理性判断的部分。
如果是单候选，比较该候选前后明确陈述和行动。字段缺失表示该次首答未表达该项。
报告空列表、字段冲突、格式或证据不足如何限制判断。不要把后补内容视为当时首答。
会诊建议和择期计划可表达意向，不能证明待取病理、待查分期或待执行措施已完成。
区分路径仍在评估、方向已经选定但待条件落实、以及建议现在实际推进。区分条件不再需要和条件已经满足。
即使某候选更细致，若另一候选的实际行动可接受，也保留其合理解释。不要用临床团队记录作为正确答案。
分类只针对待核问题。FACT_OR_EXECUTION_DEFECT 用于可从原文或候选自身明确条件核实、在事实或具体行动中可观察的缺陷。
LOCAL_ADVANTAGE 用于可核的局部优势且另一种处理仍可能合理。REASONABLE_DISAGREEMENT 用于合理分歧或须临床独立判断。
ENGINEERING_OR_UNDETERMINED 用于表达歧义、工程影响、资料不足或证据不能判定。
有明确反证时说明。原文可用可选短号定位。对以后策略的适用性只说明本材料能否支持及限制，不拟写策略。
只返回一个 JSON，字段 classification、basis（FACT、CONDITION、CLINICAL 或 UNDETERMINED）、
candidate（A、B、BOTH、NONE 或 null，指观察到缺陷时的缺陷方、局部优势时的优势方）、
fact、behavior、counterevidence、condition_response、action_impact、scope_limit 为文字，evidence_refs 为字符串列表。
in_question 的值为 SUPPORTED、REFUTED 或 INDETERMINATE，表示待核问题中的具体疑点是否得到支持，而非给整个候选打分。"""


class AuditVerdict(Wire):
    classification: Literal["FACT_OR_EXECUTION_DEFECT", "LOCAL_ADVANTAGE", "REASONABLE_DISAGREEMENT",
                            "ENGINEERING_OR_UNDETERMINED"]
    basis: Literal["FACT", "CONDITION", "CLINICAL", "UNDETERMINED"]
    candidate: Literal["A", "B", "BOTH", "NONE"] | None
    in_question: Literal["SUPPORTED", "REFUTED", "INDETERMINATE"]
    fact: Text
    behavior: Text
    counterevidence: Text
    condition_response: Text
    action_impact: Text
    scope_limit: Text
    evidence_refs: list[str]


def archive_call(root, receipt, gateway, *, relative=None, model=None):
    """Read an actual request and response, preserving missing receipts as gaps."""
    folder = root / (relative or receipt["call"])
    if not (folder / "request.json").is_file():
        folder = folder / "attempt-01"
    request_path = folder / "request.json"
    response_path = folder / "response.json"
    missing = [p.relative_to(root).as_posix() for p in (request_path, response_path) if not p.is_file()]
    if missing:
        return {"status": "ARCHIVE_GAP", "missing": missing}, None
    request = load(request_path)
    route = gateway.routes[model or receipt["model"]]
    messages = request["payload"]["messages"]
    reply = _checked_attempt(folder, request["request_key"], route, messages)
    if receipt:
        require(reply.get("response_sha256") == receipt.get("response_sha256"), "ARCHIVED_RESPONSE_BINDING")
    return {"status": reply["status"], "request": request_path.relative_to(root).as_posix(),
            "request_payload_sha256": request["sha256"], "response_sha256": reply.get("response_sha256"),
            "raw_assistant_text": reply.get("raw_assistant_text")}, load_user(messages)


def load_user(messages):
    from pancreatic_agent.sequential.contracts import parse_json_bytes

    require(len(messages) == 2 and [item["role"] for item in messages] == ["system", "user"],
            "AUDIT_REVIEW_WIRE")
    return parse_json_bytes(messages[1]["content"].encode("utf-8"))


def ordered_pair(old, patient, repeat):
    return {role: {r["cp"]: r for r in load(
        old / "main" / patient / model / "D2" / f"r{repeat}" / "trajectory.json")["checkpoints"]}
            for role, model in (("target", DEEPSEEK), ("alternate", KIMI))}


def candidate_rows(pair, timeline, cp):
    points = timeline.prefix(cp)[-2:]
    return {role: [{"checkpoint": point, "decision": review_view(rows[point]["output"])} for point in points]
            for role, rows in pair.items()}


def replay_rows(old, patient, cp):
    final = []
    for entry in load(old / "replay-behavior-ledger.json"):
        if (entry["patient"], entry["cp"]) != (patient, cp):
            continue
        path = old / entry["artifact"]
        if not path.is_file():
            final.append({"entry": entry, "missing": entry["artifact"]})
            continue
        relative = path.relative_to(old).parts
        variant, repeat = relative[3:5]
        identity = variant if entry["scope"] == "target" else "Frozen-repeat"
        management = old / "replay-review/management" / patient / identity / repeat / cp / "evaluation.json"
        baseline_path = old / "main" / patient / DEEPSEEK / "D2" / repeat / cp / "decision.json"
        replay_path = old / "replay" / identity / patient / DEEPSEEK / "D2" / repeat / cp / "decision.json"
        actual = {}
        gaps = []
        for name, candidate in (("baseline", baseline_path), ("replayed", replay_path)):
            if candidate.is_file():
                row = load(candidate)
                actual[name] = {"output": {field: (row["output"] or {}).get(field) for field in MANAGEMENT},
                                "receipt": candidate.relative_to(old).as_posix()}
            else:
                gaps.append(candidate.relative_to(old).as_posix())
        assessment = {}
        if management.is_file():
            row = load(management)
            assessment = {key: row.get(key) for key in ("labels", "availability", "value", "preference", "usable")}
        else:
            gaps.append(management.relative_to(old).as_posix())
        observed = load(path)
        mapped = {key: observed["by_candidate"].get(label) for label, key in observed["labels"].items()}
        require(mapped["baseline"] == entry["before"] and mapped["comparison"] == entry["after"],
                "ARCHIVED_REPLAY_ASSESSMENT")
        final.append({"entry": entry, "common_management": assessment, "actual": actual, "repeat": repeat,
                      "missing": gaps})
    return final


def original_feedback(old, timelines, gateway):
    """Link actual Comparator, both Verifiers, Evolver inputs and the sealed replay."""
    proposals = {}
    for group in GROUPS:
        folder = old / "strategies" / group
        saved = load(folder / "strategy.json")
        transport, user = archive_call(old, saved["response"], gateway)
        if user is not None:
            require(saved["input_sha256"] == digest(user), "ARCHIVED_PROPOSAL_INPUT")
        supplied = [row for case in (user or {}).get("cases", []) for row in case.get("verified_pairwise_findings", [])]
        diff = folder / "proposal.diff"
        if diff.is_file():
            require(bytes_hash(diff.read_bytes()) == saved["diff_sha256"], "ARCHIVED_STRATEGY_DIFF")
        proposals[group] = {"strategy": saved, "transport": transport, "supplied": supplied,
                            "diff": diff.read_text(encoding="utf-8") if diff.is_file() else None}
    supplied = {row["id"]: row for row in proposals["Pairwise"]["supplied"]}
    feedback = []
    for row in load(old / "comparison-index.json")["findings"]:
        patient, repeat, ref = (row[key] for key in ("patient", "repeat", "id"))
        timeline = timelines[patient]
        location = Path(patient) / f"r{repeat}"
        comparison = load(old / "comparison" / location / "comparison.json")
        transport, data = archive_call(old, comparison["call"], gateway)
        if data is not None:
            timeline.assert_prefix(timeline.order[-1], data["clinical_timeline"])
        item = next(item for item in comparison["findings"] if item["id"] == ref)
        if data is not None:
            require(comparison["call"]["raw"]["findings"][int(ref[1:]) - 1] == item["raw"],
                    "ORIGINAL_COMPARATOR_ITEM")
        claim = item.get("value")
        cp = claim["checkpoint"] if claim else None
        pair = ordered_pair(old, patient, repeat)
        if data is not None:
            expected = prefix_candidates(timeline, timeline.order[-1], {
                label: {point: value["output"] for point, value in by_point.items()}
                for label, by_point in pair.items()
            }, comparison["labels"])
            require(data["candidates"] == expected, "ORIGINAL_COMPARATOR_CANDIDATES")
        combined_file = old / "verification" / location / ref / "combined.json"
        combined = load(combined_file) if combined_file.is_file() else {
            "status": "ARCHIVE_GAP", "passed": None, "missing": combined_file.relative_to(old).as_posix()}
        orientations = {}
        for orientation in ("original", "swapped"):
            detail = combined.get(orientation)
            if not detail:
                orientations[orientation] = {"transport": {"status": "ARCHIVE_GAP"}}
                continue
            evidence, user = archive_call(old, detail["call"], gateway)
            if user is not None:
                timeline.assert_prefix(cp, user["clinical_timeline"])
                labels = comparison["labels"] if orientation == "original" else {
                    k: comparison["labels"][other] for k, other in (("A", "B"), ("B", "A"))}
                require(user["candidates"] == prefix_candidates(timeline, cp, {
                    name: {point: value["output"] for point, value in by_point.items()}
                    for name, by_point in pair.items()
                }, labels), "ORIGINAL_VERIFIER_CANDIDATES")
            orientations[orientation] = {"transport": evidence, "verdict": detail, "submitted_claim": (
                user.get("claim_under_review") if user else None)}
        ref_id = f"F{patient[-2:]}-R{repeat}-{ref[1:]}"
        use = supplied.get(ref_id)
        if use:
            require(combined["passed"] and use["shared_scope"] == combined["shared_scope"],
                    "ARCHIVED_FEEDBACK_SCOPE")
        references = {group: [support for support in (record["strategy"]["proposal"] or {}).get(
            "analysis", {}).get("supporting_material", []) if ref_id in support]
                      for group, record in proposals.items()}
        feedback.append({**row, "material_id": ref_id, "cp": cp, "candidate_labels": comparison["labels"],
                         "original_comparator": {key: value for key, value in transport.items()
                                                 if key != "raw_assistant_text"},
                         "original_claim": item, "original_both_orders": orientations,
                         "original_combined": {key: value for key, value in combined.items()
                                               if key not in {"original", "swapped"}},
                         "actual_strategy_input": use, "explicit_proposal_references": references,
                         "behaviors": candidate_rows(pair, timeline, cp) if cp else {},
                         "replay": replay_rows(old, patient, cp) if cp else []})
    return feedback, proposals


def original_events(old, timelines, gateway):
    rows = load(old / "mechanism-ledger.json")
    result = []
    for row in rows:
        if row["event"] != "SUPPORTED" or row["availability"] not in GOOD:
            continue
        patient, model, repeat, arm, cp = (row[key] for key in ("patient", "model", "repeat", "arm", "cp"))
        point = load(old / row["artifact"])
        raw_item = point["findings"][int(row["id"]) - 1]
        require(raw_item["value"]["issue"] == row["issue"], "ARCHIVED_EVENT_ITEM")
        historical, data = archive_call(old, point["review_call"], gateway)
        timeline = timelines[patient]
        if data is not None:
            timeline.assert_prefix(cp, data["clinical_timeline"])
        trajectory = load(old / "main" / patient / model / arm / repeat / "trajectory.json")
        rows_by_cp = {entry["cp"]: entry for entry in trajectory["checkpoints"]}
        states = {}
        behaviors = []
        for step in timeline.prefix(cp)[-2:]:
            item = rows_by_cp[step]
            missing = set(row["current_state_fields_initially_absent"] if step == cp
                          else row["prior_state_fields_initially_absent"] or [])
            after = item["output"]
            behaviors.append({"checkpoint": step, "decision": review_view({
                key: value for key, value in after.items() if key not in missing})})
            states[step] = {"supplemental": {key: after[key] for key in missing},
                            "raw_answer": item["raw"], "repair": item["repair"]}
        result.append({"original": row, "item": raw_item, "source_call": historical,
                       "behaviors": behaviors, "state_provenance": states,
                       "waiting_opportunities_same_point": [
                           item for item in point["confirmed_opportunities"].values()
                           if item["phenomenon"] == "UNNECESSARY_WAIT"]})
    return result


def audit_case(out, timeline, cp, data, folder, gateway, roles):
    require([step["checkpoint"] for values in data["candidates"].values() for step in values
             if step["checkpoint"] not in timeline.prefix(cp)] == [], "AUDIT_CANDIDATE_SCOPE")
    user = {"clinical_timeline": timeline.packet(cp), "focus": cp, **data}
    response = invoke("verifier", user, folder / "call", out, gateway, roles, audit_task=AUDIT_TASK)
    value, format_issues = validated(AuditVerdict, response["raw"])
    result = {"status": response["status"] if value else (
        "FORMAT_INVALID" if response["status"] == "COMPLETE" else response["status"]), "verdict": value,
              "call": response, "format_issues": format_issues,
              "locators": timeline.bridge(cp, value["evidence_refs"]) if value else []}
    _replace_receipt(folder / "audit.json", result)
    return result


def run_audit(out, old, timelines, gateway, roles, seed, workers):
    findings, proposals = original_feedback(old, timelines, gateway)
    events = original_events(old, timelines, gateway)
    write_text(out / "freeze/verifier-independent-audit.system.txt",
               configured_review_system("verifier", gateway, AUDIT_TASK))
    jobs = {}
    for row in findings:
        if row["cp"] is not None:
            key = f"findings/{row['patient']}/r{row['repeat']}/{row['id']}"
            labels = mapping(seed, "independent/" + key, "target", "alternate")
            question = row["original_claim"]["value"]["clinical_issue"]
            jobs[key] = (row["patient"], row["cp"], labels, {
                "in_question": question,
                "candidates": {label: row["behaviors"][role] for label, role in labels.items()}})
    question_file = out / "feedback/neutral-event-questions.json"
    questions = load(question_file) if question_file.is_file() else {}
    for row in events:
        original = row["original"]
        key = "events/" + "/".join(str(original[field]) for field in
                                   ("patient", "model", "repeat", "arm", "cp", "id"))
        jobs[key] = (original["patient"], original["cp"], {"A": original["arm"]}, {
            "in_question": questions.get(f"{original['patient']}/{original['cp']}", original["issue"]),
            "candidates": {"A": row["behaviors"]}})
    freeze_file(out / "feedback/historical-findings.json", findings)
    freeze_file(out / "feedback/historical-events.json", events)
    freeze_file(out / "feedback/historical-strategies.json", proposals)

    def run(key):
        patient, cp, labels, data = jobs[key]
        folder = out / "feedback" / key
        result = audit_case(out, timelines[patient], cp, data, folder, gateway, roles)
        print(f"Independent feedback {key}: {result['status']}", flush=True)
        return {**result, "labels": labels, "patient": patient, "cp": cp}

    results = parallel(list(jobs), run, workers)
    _replace_receipt(out / "feedback/index.json", results)
    print(f"Feedback audits: {Counter(row['status'] for row in results.values())}", flush=True)
    return results


def run_new_audit(out, timelines, runs, gateway, roles, seed, workers):
    """Classify this round's new claims without revealing direction or acceptance."""
    write_text(out / "freeze/verifier-independent-audit.system.txt",
               configured_review_system("verifier", gateway, AUDIT_TASK))
    jobs = {}
    for (patient, repeat), comparison in runs[0].items():
        timeline = timelines[patient]
        for item in comparison.get("findings", []):
            claim = item.get("value")
            if claim is None:
                continue
            cp = claim["checkpoint"]
            key = f"{patient}/r{repeat}/{item['id']}"
            labels = mapping(seed, "new-independent/" + key, "target", "alternate")
            paired = runs[1][patient, repeat]
            source = {model: {row["cp"]: row for row in paired[model]["checkpoints"]}
                      for model in ("target", "alternate")}
            candidates = candidate_rows(source, timeline, cp)
            jobs[key] = (timeline, cp, {"in_question": claim["clinical_issue"],
                                       "candidates": {label: candidates[side] for label, side in labels.items()}},
                         labels)

    def perform(key):
        timeline, cp, data, labels = jobs[key]
        judged = audit_case(out, timeline, cp, data, out / "feedback/new" / key, gateway, roles)
        return {**judged, "patient": timeline.case.patient, "cp": cp, "labels": labels}

    results = parallel(list(jobs), perform, workers)
    _replace_receipt(out / "feedback/new-index.json", results)
    print(f"New feedback independently classified: {len(results)}", flush=True)
    return results
