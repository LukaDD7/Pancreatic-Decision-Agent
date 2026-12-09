"""Render the frozen PI decision contract without changing evidence messages."""

import json
from pathlib import Path

from .evidence import NeedsReview
from .runner import ACTION_IDS, MODES


CONTRACT_PATH = Path(__file__).with_name("contracts") / "decision-contract-v2.md"
MODE_START = "从以下三种管理方向中选定一种作为当前主要判断："


def decision_schema(*, action_ids):
    """Represent the historical prose schema and the v2 addition."""
    text = {"type": "string", "pattern": r"\S"}
    action = {
        "action": text,
        "reason": text,
        "sources": {"type": "array", "items": {"type": "string"}},
    }
    if action_ids:
        action = {"action_id": {"type": "string", "enum": sorted(ACTION_IDS)}, **action}
    fields = {
        "mode": {"type": "string", "enum": sorted(MODES)},
        "assessment": text,
        "next_step": text,
        "actions": {"type": "array", "items": {
            "type": "object", "required": list(action), "properties": action,
        }},
        "conditions": {"type": "array", "items": text},
    }
    return {"type": "object", "required": list(fields), "properties": fields}


def revised_prompt(original):
    if original.count(MODE_START) != 1:
        raise NeedsReview("SEALED_DECISION_CONTRACT_MARKER_NOT_UNIQUE")
    task, _ = original.split(MODE_START)
    return (task + CONTRACT_PATH.read_text(encoding="utf-8").strip()
            + "\n\n用自然中文返回一个 JSON 对象，遵守以下结构。\n"
            + json.dumps(decision_schema(action_ids=True), ensure_ascii=False, indent=2) + "\n")
