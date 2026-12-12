"""Reuse Natural Decision's transport, request assembly and replay receipts."""

from contextlib import ExitStack
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path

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
