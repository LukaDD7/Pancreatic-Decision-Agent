"""Reuse Natural Decision's transport, request assembly and replay receipts."""

from contextlib import ExitStack
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re

from pancreatic_agent.episode_construction.runtime import digest
from pancreatic_agent.sequential.contracts import parse_json_bytes
from scripts.cohort_construction.natural_decision_probe.crossed_replay import episode_routes
from scripts.cohort_construction.natural_decision_probe.decision_contract import CONTRACT_PATH, revised_prompt
from scripts.cohort_construction.natural_decision_probe.evidence import NeedsReview
from scripts.cohort_construction.natural_decision_probe.runner import (
    _check_turns, _replace_receipt, _request_messages, _verify_original_transport, bind_development_run,
    boyu_client, crossed_completion, decision_issues, now, read_original, read_prompt, run_trajectory, save,
)

from .inputs import HERE, PLAN, byte_sha

GUIDELINES = "guidelines"
TASKS = ("comparator", "verifier", "evolver", "evaluator", "alignment", "behavior")


def load_prompts():
    prompts = {task: (HERE / "prompts" / f"{task}.md").read_text(encoding="utf-8") for task in (*TASKS, GUIDELINES)}
    base = revised_prompt(read_prompt())
    skill = CONTRACT_PATH.read_text(encoding="utf-8")
    if base.count(skill.strip()) != 1:
        raise NeedsReview("BASE_DECISION_SKILL_NOT_UNIQUE")
    return base, skill, prompts


def prompt_for(prompts, task):
    prompt = prompts[task]
    if task in {"comparator", "verifier", "evaluator", "alignment", "behavior"}:
        return f'{prompt}\n\n{prompts[GUIDELINES]}'
    return prompt


def freeze_file(path, value):
    """Resume requires the same bytes or the same JSON object."""
    if path.is_file():
        old = json.loads(path.read_bytes())
        if digest(old) != digest(value):
            raise NeedsReview(f"PILOT_FROZEN_ARTIFACT_CHANGED:{path.name}")
    else:
        save(path, value)


def write_text(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_file():
        if path.read_bytes() != value.encode():
            raise NeedsReview(f"PILOT_FROZEN_ARTIFACT_CHANGED:{path.name}")
    else:
        with path.open("x", encoding="utf-8", newline="") as stream:
            stream.write(value)


def response_json(raw):
    if not isinstance(raw, str):
        raise ValueError("MODEL_RESPONSE_CONTENT_MISSING")
    text = raw.strip()
    if text.startswith(("```json\n", "```\n")) and text.endswith("\n```"):
        text = text.split("\n", 1)[1].rsplit("\n", 1)[0]
    value = parse_json_bytes(text.encode())
    if not isinstance(value, dict):
        raise ValueError("MODEL_RESPONSE_NOT_OBJECT")
    return value


class _ObjectPairs(list):
    """Keep object members until duplicate keys have been resolved locally."""


def _same_json_value(left, right):
    if isinstance(left, _ObjectPairs) and isinstance(right, _ObjectPairs):
        return len(left) == len(right) and all(
            left_key == right_key and _same_json_value(left_value, right_value)
            for (left_key, left_value), (right_key, right_value) in zip(left, right, strict=True)
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _same_json_value(a, b) for a, b in zip(left, right, strict=True)
        )
    return left == right


def _preserve_json_pairs(value):
    """Keep duplicate object members visible in a conflict receipt."""
    if isinstance(value, _ObjectPairs):
        return {"__members__": [[key, _preserve_json_pairs(child)] for key, child in value]}
    if isinstance(value, list):
        return [_preserve_json_pairs(child) for child in value]
    return value


def response_json_local(raw):
    """Recover independent JSON members and report ambiguous duplicate locations.

    Identical repeated members collapse deterministically. Conflicting object members
    merge only where their children have distinct keys. Conflicting leaf values are
    omitted so the existing targeted repair path can address that location.
    """
    if not isinstance(raw, str):
        raise ValueError("MODEL_RESPONSE_CONTENT_MISSING")
    text = raw.strip()
    if text.startswith(("```json\n", "```\n")) and text.endswith("\n```"):
        text = text.split("\n", 1)[1].rsplit("\n", 1)[0]
    tree = json.loads(text, object_pairs_hook=_ObjectPairs)
    issues = []

    def recover(value, path=()):
        if isinstance(value, _ObjectPairs):
            members = {}
            grouped = {}
            order = []
            for key, child in value:
                if key not in grouped:
                    grouped[key] = []
                    order.append(key)
                grouped[key].append(child)
            for key in order:
                raw_children = grouped[key]
                children = [recover(child, (*path, key)) for child in raw_children]
                if len(children) == 1:
                    members[key] = children[0]
                    continue
                if all(_same_json_value(children[0], child) for child in children[1:]):
                    members[key] = children[0]
                    issues.append({"path": [*path, key], "status": "DUPLICATE_SAME_VALUE_RECOVERED",
                                   "occurrences": len(children)})
                elif key == "findings" and all(isinstance(child, list) for child in children):
                    merged = []
                    positions = {}
                    originals = {}
                    for array in children:
                        for item in array:
                            identity_fields = ("candidate", "phenomenon", "issue")
                            identity = (tuple(item.get(field) for field in identity_fields)
                                        if isinstance(item, dict) and all(
                                            isinstance(item.get(field), str) for field in identity_fields) else None)
                            if identity is None or identity not in positions:
                                if identity is not None:
                                    positions[identity] = len(merged)
                                    originals[identity] = [item]
                                merged.append(item)
                            else:
                                if _same_json_value(originals[identity][0], item):
                                    continue
                                originals[identity].append(item)
                                sources = originals[identity]
                                merged_object = {}
                                fields = list(dict.fromkeys(field for source in sources for field in source))
                                for field in fields:
                                    values = [source[field] for source in sources if field in source]
                                    if len(values) == len(sources) and all(
                                            _same_json_value(values[0], value) for value in values[1:]):
                                        merged_object[field] = values[0]
                                    else:
                                        issues.append({
                                            "path": [*path, key, identity[0], identity[1], identity[2], field],
                                            "status": "DUPLICATE_FINDING_FIELD_CONFLICT_UNRESOLVED",
                                            "occurrences": len(sources),
                                            "raw_values": [_preserve_json_pairs(source[field]) for source in sources
                                                           if field in source],
                                        })
                                merged[positions[identity]] = merged_object
                    members[key] = merged
                    issues.append({"path": [*path, key], "status": "DUPLICATE_FINDINGS_MERGED",
                                   "occurrences": len(children)})
                elif all(isinstance(child, dict) for child in children):
                    merged = {}
                    conflicts = set()
                    for child in children:
                        for child_key, child_value in child.items():
                            if child_key not in merged:
                                merged[child_key] = child_value
                            elif not _same_json_value(merged[child_key], child_value):
                                conflicts.add(child_key)
                    for child_key in conflicts:
                        merged.pop(child_key, None)
                        raw_values = [_preserve_json_pairs(child_value)
                                      for raw_child in raw_children
                                      if isinstance(raw_child, _ObjectPairs)
                                      for member_name, child_value in raw_child
                                      if member_name == child_key]
                        issues.append({"path": [*path, key, child_key],
                                       "status": "DUPLICATE_CONFLICT_LOCALIZED",
                                       "occurrences": len(children),
                                       "raw_values": raw_values})
                    members[key] = merged
                    issues.append({"path": [*path, key], "status": "DUPLICATE_OBJECT_MERGED",
                                   "occurrences": len(children)})
                else:
                    issues.append({"path": [*path, key], "status": "DUPLICATE_CONFLICT_UNRESOLVED",
                                   "occurrences": len(children),
                                   "raw_values": [_preserve_json_pairs(child) for child in raw_children]})
            return members
        if isinstance(value, list):
            return [recover(child, (*path, index)) for index, child in enumerate(value)]
        return value

    recovered = recover(tree)
    if not isinstance(recovered, dict):
        raise ValueError("MODEL_RESPONSE_NOT_OBJECT")
    return normalize_track_b_v06_reply(recovered, issues), issues


def normalize_track_b_v06_reply(value, issues=None):
    """Expand only unambiguous v0.6 enum aliases and nested conclusion keys."""
    issues = issues if issues is not None else []
    phenomena = {name.casefold(): name for name in (
        "PREMATURE_ADVANCE", "UNNECESSARY_WAIT", "FAILURE_TO_REVISE", "UNNECESSARY_ESCALATION")}
    events = {name.casefold(): name for name in (
        "DEFECT_PRESENT", "DEFECT_ABSENT", "UNCERTAIN", "NOT_APPLICABLE")}

    def canonical_members(mapping, allowed, path):
        result = {}
        conflicts = set()
        for key, member in mapping.items():
            canonical = allowed.get(key.casefold(), key)
            if canonical in conflicts:
                continue
            if canonical not in result:
                result[canonical] = member
            elif _same_json_value(result[canonical], member):
                issues.append({"path": [*path, canonical], "status": "ALIAS_SAME_VALUE_RECOVERED"})
            else:
                previous = result[canonical]
                result.pop(canonical)
                conflicts.add(canonical)
                issues.append({"path": [*path, canonical], "status": "ALIAS_CONFLICT_UNRESOLVED",
                               "raw_values": [_preserve_json_pairs(previous),
                                              _preserve_json_pairs(member)]})
        return result

    def normalize_summary(item, path):
        if not isinstance(item, dict):
            return item
        result = dict(item)
        event = result.get("event")
        if isinstance(event, str) and event.casefold() in events:
            result["event"] = events[event.casefold()]
        return result

    result = canonical_members(value, {name.casefold(): name for name in (
        "conclusions", "findings", "initial_fact_issues", "exclusions")}, ())
    conclusions = result.get("conclusions")
    if isinstance(conclusions, dict):
        expanded = {}
        conflicts = set()
        flat = {}
        for key, candidate in conclusions.items():
            parts = re.split(r"[./]", key, maxsplit=1) if isinstance(key, str) else []
            if len(parts) == 2 and parts[0].casefold() in {"a", "b"} and parts[1].casefold() in phenomena:
                label, phenomenon = parts[0].upper(), phenomena[parts[1].casefold()]
                value = normalize_summary(candidate, ("conclusions", key))
                target = flat.setdefault(label, {})
                if phenomenon not in target:
                    target[phenomenon] = value
                elif not _same_json_value(target[phenomenon], value):
                    previous = target[phenomenon]
                    target.pop(phenomenon)
                    conflicts.add((label, phenomenon))
                    issues.append({"path": ["conclusions", label, phenomenon],
                                   "status": "ALIAS_CONFLICT_UNRESOLVED",
                                   "raw_values": [_preserve_json_pairs(previous),
                                                  _preserve_json_pairs(value)]})
                continue
            label = key.upper() if isinstance(key, str) and key.casefold() in {"a", "b"} else key
            if isinstance(candidate, dict):
                candidate = canonical_members(candidate, phenomena, ("conclusions", label))
                candidate = {name: normalize_summary(item, ("conclusions", label, name))
                             for name, item in candidate.items()}
            if label not in expanded:
                if label in conflicts:
                    continue
                expanded[label] = candidate
            elif _same_json_value(expanded[label], candidate):
                issues.append({"path": ["conclusions", label], "status": "ALIAS_SAME_VALUE_RECOVERED"})
            else:
                expanded.pop(label)
                conflicts.add(label)
                issues.append({"path": ["conclusions", label], "status": "ALIAS_CONFLICT_UNRESOLVED"})
        for label, cells in flat.items():
            if label in conflicts:
                continue
            if label not in expanded:
                expanded[label] = {key: value for key, value in cells.items() if (label, key) not in conflicts}
            elif isinstance(expanded[label], dict):
                for phenomenon, cell in cells.items():
                    if (label, phenomenon) in conflicts:
                        continue
                    if phenomenon not in expanded[label]:
                        expanded[label][phenomenon] = cell
                    elif not _same_json_value(expanded[label][phenomenon], cell):
                        expanded[label].pop(phenomenon)
                        conflicts.add((label, phenomenon))
                        issues.append({"path": ["conclusions", label, phenomenon],
                                       "status": "ALIAS_CONFLICT_UNRESOLVED"})
            else:
                issues.append({"path": ["conclusions", label], "status": "NESTED_CONCLUSION_UNRESOLVED"})
        result["conclusions"] = expanded
    elif isinstance(conclusions, list):
        normalized_conclusions = []
        for entry in conclusions:
            if not isinstance(entry, dict):
                normalized_conclusions.append(entry)
                continue
            item = dict(entry)
            candidate = item.get("candidate")
            if isinstance(candidate, str) and candidate.casefold() in {"a", "b"}:
                item["candidate"] = candidate.upper()
            for key, cell in list(item.items()):
                canonical = phenomena.get(key.casefold()) if isinstance(key, str) else None
                if canonical and canonical != key:
                    item.pop(key)
                    if canonical not in item:
                        item[canonical] = normalize_summary(cell, ("conclusions", canonical))
                    elif not _same_json_value(item[canonical], cell):
                        item.pop(canonical)
                        issues.append({"path": ["conclusions", candidate, canonical],
                                       "status": "ALIAS_CONFLICT_UNRESOLVED"})
                elif canonical:
                    item[key] = normalize_summary(cell, ("conclusions", candidate, key))
            normalized_conclusions.append(item)
        result["conclusions"] = normalized_conclusions
    for field in ("findings", "initial_fact_issues"):
        entries = result.get(field)
        if not isinstance(entries, list):
            continue
        normalized = []
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                normalized.append(entry)
                continue
            item = dict(entry)
            if isinstance(item.get("candidate"), str) and item["candidate"].casefold() in {"a", "b"}:
                item["candidate"] = item["candidate"].upper()
            phenomenon = item.get("phenomenon")
            if isinstance(phenomenon, str) and phenomenon.casefold() in phenomena:
                item["phenomenon"] = phenomena[phenomenon.casefold()]
            if isinstance(item.get("event"), str) and item["event"].casefold() in events:
                item["event"] = events[item["event"].casefold()]
            normalized.append(item)
        result[field] = normalized
    return result


class Gateway:
    """One existing Boyu route and receipt contract across every experimental role."""

    def __init__(self, routes, prompts, sender=None):
        self.routes = routes
        self.prompts = prompts
        self.sender = sender
        self.clients = {}
        self.stack = ExitStack()

    def __enter__(self):
        if self.sender is None:
            try:
                for name, route in self.routes.items():
                    self.clients[name] = self.stack.enter_context(
                        boyu_client(route, read_timeout=900, connection_retries=1)
                    )
            except Exception:
                self.stack.close()
                raise
        return self

    def __exit__(self, *exc):
        return self.stack.__exit__(*exc)

    def send(self, model, payload):
        if self.sender is not None:
            return self.sender(model, payload)
        return self.clients[model].post(self.routes[model]["endpoint"], json=payload)

    def task(self, task, data, folder, *, model=None, schema=None):
        model = model or PLAN.get(task, PLAN["analyst"])
        messages = [
            {"role": "system", "content": prompt_for(self.prompts, task)},
            {"role": "user", "content": json.dumps(data, ensure_ascii=False, separators=(",", ":"))},
        ]
        response = crossed_completion(folder, f"{task}/{folder.parent.name}/{folder.name}", self.routes[model],
                                      messages, lambda payload: self.send(model, payload), resume=folder.exists())
        if response["status"] != "COMPLETE":
            return {"status": response["status"], "transport": response.get("http_status")}
        try:
            value = response_json(response["raw_assistant_text"])
            value = schema.model_validate(value).model_dump(mode="json") if schema else value
        except ValueError as exc:
            # The provider output is already in the private raw response receipt.
            return {"status": "FORMAT_INVALID", "error": type(exc).__name__}
        return {"status": "COMPLETE", "value": value}


def routes_for_plan():
    models = sorted({PLAN[key] for key in ("solver", "challenger", "comparator", "verifier", "evolver", "evaluator", "analyst")})
    routes, excluded = episode_routes(tuple(models))
    if excluded or set(routes) != set(models):
        raise NeedsReview(f"PILOT_ROUTE_PRECHECK_FAILED:{excluded}")
    return routes


def run_solver(cell, model, folder, base_prompt, base_skill, gateway, *, supplement=""):
    """Use the original v2 runner for the base skill and the same replay adapter for the supplement."""
    folder.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    send = lambda payload: gateway.send(model, payload)
    route = gateway.routes[model]
    if not supplement:
        result = run_trajectory(cell.turns, cell.scope, route, base_prompt, folder, send,
                                decision_contract="v2", resume_existing=folder.exists())
        if result["status"] == "COMPLETE":
            read_original(folder / "trajectory.json", cell.turns, base_prompt)
    else:
        result = run_with_skill(cell, route, base_prompt, base_skill, supplement, folder, send)
    return result


def run_with_skill(cell, route, system, skill, supplement, folder, send):
    _check_turns(cell.turns, cell.scope, sequential=True)
    if revised_prompt(read_prompt()) != system or CONTRACT_PATH.read_text(encoding="utf-8") != skill:
        raise NeedsReview("PILOT_BASE_DECISION_CONTRACT_CHANGED")
    initial = [{"role": "system", "content": system}, {"role": "system", "content": supplement}]
    release = bind_development_run(cell.scope, route, "natural-sequential-decision")
    freeze = {
        "run_key": folder.name, "scope": cell.scope, "route": route, "release_sha256": release,
        "decision_contract": "v2", "prompt_sha256": byte_sha(system.encode()),
        "base_skill_sha256": byte_sha(skill.encode()), "supplement_sha256": byte_sha(supplement.encode()),
    }
    freeze_file(folder / "run.json", freeze)
    history, checkpoints = {}, []
    complete = True
    for turn in cell.turns:
        cp = turn["cp"]
        messages = _request_messages(initial, history, turn)
        key = f"{folder.name}/{cp}"
        row_dir = folder / cp
        response = crossed_completion(row_dir, key, route, messages, send, resume=row_dir.exists())
        raw = response.get("raw_assistant_text")
        decision, issues = decision_issues(raw, turn["source_index"], action_ids=True)
        complete = response["status"] == "COMPLETE"
        history[cp] = [*messages, {"role": "assistant", "content": raw}] if complete else messages
        checkpoints.append({
            **turn, "request_key": key, "transport_status": response["status"], "raw_output": raw,
            "decision": decision, "contract_issues": issues, "history_after": history[cp],
            "reported_model": response.get("reported_model"), "usage": response.get("usage"),
            "elapsed_seconds": response["elapsed_seconds"], "payload_sha256": digest({
                **route["parameters"], "messages": messages,
            }),
        })
        if not complete:
            break
    if complete:
        _verify_original_transport(folder / "trajectory.json", checkpoints)
    result = {
        **freeze, "status": "COMPLETE" if complete else "INCOMPLETE", "checkpoints": checkpoints,
        "contract_review_checkpoints": [row["cp"] for row in checkpoints if row["contract_issues"]],
        "finished_at_utc": now(),
    }
    artifact = folder / "trajectory.json"
    if artifact.exists():
        prior_bytes = artifact.read_bytes()
        prior = json.loads(prior_bytes)
        if prior["status"] == "COMPLETE" and all(
            prior.get(key) == candidate for key, candidate in result.items() if key != "finished_at_utc"
        ):
            return prior
        if prior["status"] == "COMPLETE":
            raise NeedsReview("PILOT_COMPLETE_TRAJECTORY_CHANGED")
        freeze_file(folder / f"trajectory-incomplete-{byte_sha(prior_bytes)}.json", prior)
    _replace_receipt(artifact, result)
    return result


def cost_rows(root):
    """Aggregate all physical attempts, including failed requests and unknown usage."""
    for path in sorted(root.glob("**/attempt-*/request.json")):
        request = json.loads(path.read_bytes())
        receipt_path = path.with_name("response.json")
        receipt = json.loads(receipt_path.read_bytes()) if receipt_path.is_file() else {}
        usage = receipt.get("usage") or {}
        try:
            response = json.loads(receipt.get("response_body", "null")) or {}
        except ValueError:
            response = {}
        cost = None
        for metadata in (usage, response):
            amount = metadata.get("cost")
            currency = metadata.get("currency") or response.get("currency")
            if amount is not None and isinstance(currency, str) and len(currency) == 3 and currency.isalpha():
                try:
                    cost = Decimal(str(amount))
                except InvalidOperation:
                    continue
                if cost.is_finite() and cost >= 0:
                    break
                cost = None
        yield {
            "attempt_path": path.parent.relative_to(root).as_posix(), "model": request["payload"]["model"],
            "status": receipt.get("status", "TRANSPORT_OUTCOME_UNKNOWN"), "http_status": receipt.get("http_status"),
            "prompt_tokens": usage.get("prompt_tokens"), "completion_tokens": usage.get("completion_tokens"),
            "total_tokens": usage.get("total_tokens"), "elapsed_seconds": receipt.get("elapsed_seconds"),
            "reported_cost": str(cost) if cost is not None else None,
            "currency": currency.upper() if cost is not None else None,
        }
