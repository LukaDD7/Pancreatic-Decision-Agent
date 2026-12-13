"""Solver wire types. Clinical inconsistencies are observations on parsed replies."""

from enum import Enum
import json
from pathlib import Path
from typing import Annotated, Literal

from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError

from ..natural_decision_probe.decision_contract import decision_schema
from ..natural_decision_probe.runner import ACTION_IDS
from ..pairwise_evolution_pilot.execution import response_json

HERE = Path(__file__).resolve().parent
V03_PROMPTS = HERE.parent / "explicit_state_pairwise_evolution/prompts"
BASE_STRATEGY = (V03_PROMPTS / "base-strategy.md").read_text(encoding="utf-8")
GUIDELINES = (HERE.parent / "pairwise_evolution_pilot/prompts/guidelines.md").read_text(encoding="utf-8")
MANAGEMENT = ("assessment", "acceptable_options", "mode", "direction", "next_step", "actions", "conditions")
STATE = ("clinical_evidence", "unresolved_issues")
ARMS = ("D0", "D1", "D2")

Text = Annotated[str, StringConstraints(pattern=r"\S")]


class Wire(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Direction(str, Enum):
    DEFER = "DEFER"
    DIRECT_SURGERY = "DIRECT_SURGERY"
    INITIATE_NAT = "INITIATE_NAT"
    CONTINUE_NAT = "CONTINUE_NAT"
    ADJUST_NAT = "ADJUST_NAT"
    POST_NAT_SURGERY = "POST_NAT_SURGERY"
    ALTERNATIVE = "ALTERNATIVE"
    OTHER_CURATIVE = "OTHER_CURATIVE"


class Evidence(Wire):
    fact: Text
    change: Literal["NEW", "CARRIED", "REVISED", "UNCERTAIN"]


class Issue(Wire):
    issue: Text
    affected_direction: Direction | Literal["OVERALL"]
    role: Literal["BLOCKS_CHOICE", "BLOCKS_EXECUTION", "PARALLEL", "NON_LIMITING", "UNCERTAIN"]
    reason: Text


class Option(Wire):
    direction: Direction
    qualification: str


class Action(Wire):
    action_id: Literal[*sorted(ACTION_IDS)]
    action: Text
    purpose: Text
    timing: Literal["BEFORE_CHOICE", "BEFORE_EXECUTION", "PARALLEL", "NOW", "UNCERTAIN"]
    reason: Text
    sources: list[str]


class Condition(Wire):
    condition: Text
    management_implication: Text


class ObservableDecision(Wire):
    clinical_evidence: list[Evidence]
    unresolved_issues: list[Issue]
    assessment: Text
    acceptable_options: list[Option]
    mode: Literal["ADVANCE", "HOLD_FOR_EVIDENCE", "REDIRECT"]
    direction: Direction
    next_step: Text
    actions: list[Action]
    conditions: list[Condition]


V2_SCHEMA = decision_schema(action_ids=True)
V2_FIELDS = tuple(V2_SCHEMA["properties"])
OBSERVABLE_SCHEMA = ObservableDecision.model_json_schema()


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def compact_contract(schema=OBSERVABLE_SCHEMA):
    def render(node):
        if "$ref" in node:
            return render(schema["$defs"][node["$ref"].rsplit("/", 1)[1]])
        if "anyOf" in node:
            return " | ".join(map(render, node["anyOf"]))
        if "enum" in node:
            return " | ".join(node["enum"])
        if "const" in node:
            return node["const"]
        if node["type"] == "array":
            return "[" + render(node["items"]) + "]"
        if node["type"] == "object":
            return "{" + ", ".join(f"{name}: {render(field)}" for name, field in node["properties"].items()) + "}"
        return node["type"]

    return "\n".join(f"{name}: {render(field)}" for name, field in schema["properties"].items())


def solver_system(frozen_system, arm, strategy=BASE_STRATEGY):
    if arm not in ARMS:
        raise ValueError("TB04_UNKNOWN_ARM")
    if arm == "D0":
        task = frozen_system
    else:
        prefix, _, _ = frozen_system.partition("## 输出\n")
        if not prefix or prefix == frozen_system:
            raise ValueError("TB04_OUTPUT_SECTION_NOT_FOUND")
        instructions = (HERE / "observable-decision.md").read_text(encoding="utf-8")
        task = prefix + "## 输出\n\n" + instructions + "\n" + compact_contract() + "\n"
    return task + "\n## Decision Strategy\n\n" + strategy + "\n## Guideline Context\n\n" + GUIDELINES


def project_output(raw, arm):
    """Keep only named wire properties. The original JSON is never modified."""
    try:
        value = response_json(raw)
    except (TypeError, ValueError):
        return raw, []
    schema = V2_SCHEMA if arm == "D0" else OBSERVABLE_SCHEMA
    removed = []

    def visit(item, node, path):
        if "$ref" in node:
            return visit(item, schema["$defs"][node["$ref"].rsplit("/", 1)[1]], path)
        if isinstance(item, dict) and "properties" in node:
            fields = node["properties"]
            removed.extend([*path, key] for key in item if key not in fields)
            return {key: visit(value, fields[key], [*path, key]) for key, value in item.items() if key in fields}
        if isinstance(item, list) and "items" in node:
            return [visit(value, node["items"], [*path, index]) for index, value in enumerate(item)]
        return item

    return compact(visit(value, schema, [])), removed


def parse_output(raw, arm):
    """Return the raw JSON and field paths that can be clarified without editing siblings."""
    try:
        value = response_json(raw)
    except (TypeError, ValueError):
        return None, [()]
    if arm == "D0":
        paths = [tuple(err.absolute_path) for err in Draft202012Validator(V2_SCHEMA).iter_errors(value)
                 if err.validator != "required"]
        paths.extend((key,) for key in V2_FIELDS if key not in value)
        for i, item in enumerate(value.get("actions", []) if isinstance(value.get("actions"), list) else []):
            if isinstance(item, dict):
                paths.extend(("actions", i, key) for key in V2_SCHEMA["properties"]["actions"]["items"]["required"]
                             if key not in item)
        paths.extend((key,) for key in value.keys() - set(V2_FIELDS))
        return value, list(dict.fromkeys(paths))
    try:
        ObservableDecision.model_validate(value)
    except ValidationError as exc:
        paths = []
        for error in exc.errors(include_input=False, include_url=False, include_context=False):
            path = error["loc"]
            # Union branch labels describe validation, not nodes in the output.
            if path[:1] == ("unresolved_issues",) and path[2:3] == ("affected_direction",):
                path = path[:3]
            paths.append(path)
        return value, list(dict.fromkeys(paths))
    return value, []


def consistency(value):
    """Keep the parsed recommendation even when the mode or stated set disagree."""
    if "direction" not in value:
        return []
    direction = value["direction"]
    expected = {"DEFER": "HOLD_FOR_EVIDENCE", "ALTERNATIVE": "REDIRECT"}.get(direction, "ADVANCE")
    issues = []
    if value["mode"] != expected:
        issues.append("MODE_DIRECTION_CONFLICT")
    if direction not in {item["direction"] for item in value["acceptable_options"]}:
        issues.append("PREFERRED_DIRECTION_ABSENT")
    return issues
