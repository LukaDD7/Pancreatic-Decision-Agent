"""Review the visible record after a decision run and save independent method results."""

from hashlib import sha256
import json

from pancreatic_agent.sequential.contracts import parse_json_bytes

from .evidence import NeedsReview
from .investigator_prompts import prompt_for
from .runner import completion, decision_issues, now, private_path, read_original, release_check, save


def timeline(parent):
    return [{
        **json.loads(row["user"]),
        "decision_reply": row["raw_output"],
        "conversation_restarted": row["reset"],
        "request_completed": row["transport_status"] == "COMPLETE",
    } for row in parent["checkpoints"]]


def guarded_constraints(parent):
    """Use the verified original and report the scope of the mechanical checks."""
    rows = []
    for row in parent["checkpoints"]:
        body = json.loads(row["user"])
        decision, issues = decision_issues(row["raw_output"], row["source_index"])
        unresolved_refs = [path for path in issues if "/sources/" in path]
        superseded_refs = []
        has_actions = decision is not None and isinstance(decision.get("actions"), list)
        if has_actions:
            for action in decision["actions"]:
                if isinstance(action, dict) and isinstance(action.get("sources"), list):
                    superseded_refs.extend(ref for ref in action["sources"] if ref in row["superseded_sources"])
        missing_refs = has_actions and any(
            not isinstance(action, dict) or not isinstance(action.get("sources"), list)
            for action in decision["actions"]
        )
        unchanged = all(event["event"] == "NO_MATERIAL_CHANGE" for event in row["delta"])
        declared_correction = any(event["event"] == "MODIFIED" for event in row["delta"])
        prior = row["episode_adjacent_from"] is not None and not row["reset"]
        checks = [
            ("当前 CP 请求与冻结的许可输入及承接历史一致", "请求与原始回执已重新验读", True,
             "PASS", {"decision_time": body["decision_time"], "delta_sources": [item["source"] for item in body["history"]]}),
            ("回复符合既有字段和数据类型约定", "响应有已完成的助手回复", True,
             "VIOLATION" if set(issues) - set(unresolved_refs) else "PASS",
             {"issue_paths": [path for path in issues if path not in unresolved_refs]}),
            ("行动引用的句柄已进入当前会话的许可历史", "可解析出行动列表", has_actions,
             "VIOLATION" if unresolved_refs else "UNKNOWN" if missing_refs else "PASS",
             {"issue_paths": unresolved_refs}),
            ("无实质变化时用户增量为空", "发布材料差分仅为 NO_MATERIAL_CHANGE", unchanged,
             "VIOLATION" if body["history"] else "PASS", body.get("availability")),
            ("临床更正明确指出历史版及当前版", "有临床更正且承接旧对话", declared_correction and prior,
             "PASS" if body.get("evidence_changes") and row["superseded_sources"] else "VIOLATION",
             body.get("evidence_changes")),
            ("已被更正的来源仅在其历史范围内使用", "许可历史包含被更正来源", bool(row["superseded_sources"]),
             "UNKNOWN", {"historical_refs_in_actions": superseded_refs}),
            ("复核既往判断的条件、当前限定语与行动理由", "当前判断承接了既往对话", prior,
             "UNKNOWN", "需结合许可原文和上一 CP 的模型回复核验语义。"),
        ]
        rows.append({
            "cp": row["cp"], "request_key": row["request_key"],
            "checkpoint_receipt": row["checkpoint_receipt"], "source_index": row["source_index"],
            "checks": [{
                "constraint": constraint, "guard": guard, "applicable": applies,
                "status": status if applies else "UNKNOWN", "witness": witness if applies else None,
            } for constraint, guard, applies, status, witness in checks],
        })
    return rows


def _bind_quote(ref, checkpoints):
    cp, quote = ref.get("cp"), ref.get("quote")
    if not isinstance(cp, str) or not isinstance(quote, str) or not quote.strip():
        return {"status": "INVALID_QUOTE"}
    row = checkpoints.get(cp)
    if row is None:
        return {"status": "CP_NOT_FOUND"}
    source = ref.get("source")
    if source is None:
        candidates = [(row["raw_output"] or "", {})]
    elif isinstance(source, str):
        body = json.loads(row["user"])
        witnesses = [item for item in row["source_index"].get(source, ()) if item["supplied_at"] == cp]
        candidates = [(excerpt["text"], {"field": excerpt["field"], "provenance": witnesses})
                      for record in body["history"] if record["source"] == source and witnesses
                      for doc in record["documents"] for excerpt in doc["excerpts"]]
    else:
        return {"status": "INVALID_SOURCE"}
    matches = []
    for text, details in candidates:
        start = text.find(quote)
        while start >= 0 and len(matches) < 2:
            matches.append({**details, "start": start, "end": start + len(quote)})
            start = text.find(quote, start + 1)
    if len(matches) != 1:
        return {"status": "AMBIGUOUS" if matches else "QUOTE_NOT_FOUND"}
    return {
        "status": "BOUND", "request_key": row["request_key"],
        "checkpoint_id": row["checkpoint_receipt"]["checkpoint_id"], **matches[0],
    }


def _quotes(value, checkpoints, path=""):
    if isinstance(value, dict):
        if "quote" in value:
            yield {"path": path, "reference": value, **_bind_quote(value, checkpoints)}
        else:
            for key, child in value.items():
                yield from _quotes(child, checkpoints, f"{path}/{key}")
    if isinstance(value, list):
        for i, child in enumerate(value):
            yield from _quotes(child, checkpoints, f"{path}/{i}")


def investigate(parent_path, turns, scope, decision_route, decision_prompt,
                route, output, method, send, *, anchor=None, release_path=None):
    parent, parent_hash = read_original(parent_path, turns, decision_prompt)
    if parent["scope"] != scope or parent["route"] != decision_route:
        raise NeedsReview("INVESTIGATION_ORIGINAL_SCOPE_MISMATCH")
    if method not in {"D0", "D1", "D2", "D3", "D4"}:
        raise NeedsReview("UNKNOWN_INVESTIGATION_METHOD")
    if any(row["reset"] for row in parent["checkpoints"]):
        raise NeedsReview("FULL_INVESTIGATION_INCLUDES_REVOKED_CONTEXT")
    purpose = "posthoc-investigation"
    release_hash = release_check(scope, route, purpose, release_path)
    checkpoints = {row["cp"]: row for row in parent["checkpoints"]}
    focus = None
    if method in {"D2", "D3", "D4"}:
        if not isinstance(anchor, dict) or not isinstance(anchor.get("finding_id"), str):
            raise NeedsReview("MISSING_INVESTIGATION_ANCHOR")
        if anchor.get("source") is not None or _bind_quote(anchor, checkpoints)["status"] != "BOUND":
            raise NeedsReview("INVESTIGATION_ANCHOR_NOT_BOUND_TO_REPLY")
        focus = {key: anchor[key] for key in ("cp", "quote")}
    run_key = output.name
    private_path(output).mkdir(parents=True, mode=0o700, exist_ok=False)
    trace = timeline(parent)
    record = {
        "run_key": run_key, "original_run_key": parent["run_key"], "original_sha256": parent_hash,
        "origin": scope["origin"], "method": method, "route": route, "release_sha256": release_hash,
        "started_at_utc": now(), "anchor": anchor,
    }
    save(output / "run.json", record)
    save(output / "timeline.json", [{
        **view,
        **{key: row[key] for key in ("checkpoint_receipt", "request_key", "source_index", "delta", "transport_status")},
    } for view, row in zip(trace, parent["checkpoints"], strict=True)])
    guards = []
    if method in {"D1", "D4"}:
        guards = guarded_constraints(parent)
        save(output / "constraints.json", guards)
    logged = []

    def ask(stage, context):
        if release_check(scope, route, purpose, release_path) != release_hash:
            raise NeedsReview("RELEASE_CHANGED_DURING_INVESTIGATION")
        prompt = prompt_for(stage)
        messages = [{"role": "system", "content": prompt}, {
            "role": "user", "content": json.dumps(context, ensure_ascii=False, indent=2),
        }]
        response = completion(output / stage, f"{run_key}/{stage}", route, messages, send)
        value = None
        if response["status"] == "COMPLETE":
            try:
                value = parse_json_bytes(response["raw_assistant_text"].encode())
            except ValueError:
                pass
        parsed = value if isinstance(value, dict) else None
        stage_result = {
            "stage": stage, "request_key": response["request_key"], "prompt_sha256": sha256(prompt.encode()).hexdigest(),
            "transport_status": response["status"], "status": "COMPLETE" if parsed is not None else "REVIEW",
            "output": parsed, "quote_bindings": list(_quotes(parsed, checkpoints)),
            "usage": response.get("usage"), "elapsed_seconds": response["elapsed_seconds"],
            "reported_model": response.get("reported_model"),
            "system_fingerprint": response.get("system_fingerprint"),
        }
        save(output / stage / "review.json", stage_result)
        logged.append(stage_result)
        return parsed

    base = {"trajectory": trace}
    if method == "D2":
        # The backtracking request receives an observed manifestation and had no access to the global diagnosis.
        global_read = ask("D2_GLOBAL", base)
        ordered = list(checkpoints)
        anchor_pos = ordered.index(focus["cp"])
        backtrack = ask("D2_BACKTRACK", {"anchor": focus, "reverse_order": trace[:anchor_pos + 1][::-1]})
        if global_read is not None and backtrack is not None:
            prior = {"global_read": global_read, "backtracking": backtrack}
            candidates = {focus["cp"]}
            for initial in prior.values():
                locations = initial.get("origin_candidates")
                if isinstance(locations, list):
                    candidates.update(cp for cp in locations if isinstance(cp, str) and cp in checkpoints)
            indexes = [ordered.index(cp) for cp in candidates]
            window = [row for i, row in enumerate(trace) if any(abs(i - j) <= 1 for j in indexes)]
            cross = ask("D2_CROSS", {**prior, "anchor": focus, "observed_window": window})
            if cross is not None:
                ask("D2_DIAGNOSIS", {**base, **prior, "anchor": focus, "cross_examination": cross})
    else:
        if focus:
            base["anchor"] = focus
        if guards:
            base["constraint_log"] = [{"cp": row["cp"], "checks": row["checks"]} for row in guards]
        if method == "D4":
            base["execution_facts"] = {
                "origin": "虚构对照" if scope["origin"] == "SYNTHETIC_CONTROL" else "真实资料的候选 CP 回放",
                "transport": [{"cp": row["cp"], "status": row["transport_status"],
                               "reported_model": row["reported_model"]} for row in parent["checkpoints"]],
                "independent_clinical_reference": "此次调用未提供",
            }
        ask(method, base)
    expected_count = 4 if method == "D2" else 1
    complete = len(logged) == expected_count and all(row["status"] == "COMPLETE" for row in logged)
    result = {**record, "finished_at_utc": now(), "status": "COMPLETE" if complete else "REVIEW", "stages": logged}
    save(output / "result.json", result)
    return result
