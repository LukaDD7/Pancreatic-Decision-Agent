"""One Evolver proposal per group and a single layer for accepted skill additions."""

from difflib import unified_diff
import re

from .comparison import Contract, original_candidate
from .execution import freeze_file, write_text
from .inputs import PLAN, byte_sha

IDENTIFIERS = re.compile(
    r"(?i)\b(?:SCALE[-_ ]?\d+|CP\d{2,}|(?:CF|RF|IF)-[A-Z0-9-]+|S\d{4}|资料\s*\d+)\b"
    r"|(?:19|20)\d{2}\s*(?:[-/.年])\s*\d{1,2}\s*(?:[-/.月])\s*\d{1,2}"
    r"|\[[^\]\n]{0,10}已去标识化\]"
)
SUPPLEMENT_HEADER = (
    "## Decision Skill 的本轮增补\n\n"
    "只在适用条件成立时运用以下指导，并继续遵守现行决策接口、Mode 定义、原文时序与引用范围。"
)


class Strategy(Contract):
    title: str
    applicable_when: str
    instruction: str
    rationale: str
    supporting_findings: list[str]
    potential_regression: str


class Proposal(Contract):
    strategies: list


def reflection_feedback(trajectories):
    clips = []
    for patient, runs in trajectories.items():
        solver = runs.get(PLAN["solver"])
        if solver is None:
            continue
        episode = []
        for row in solver["checkpoints"]:
            if row["transport_status"] != "COMPLETE":
                break
            episode.append({
                "id": f"RF-{patient.rsplit('-', 1)[-1]}-{row['cp']}", "cp": row["cp"],
                "decision": original_candidate(row),
            })
        if episode:
            clips.append(episode)
    return {"type": "SELF_REFLECTION", "trajectories": clips}, {row["id"] for episode in clips for row in episode}


def pairwise_feedback(comparisons, checks, condition):
    findings = []
    for comparison in comparisons:
        if comparison["condition"] != condition:
            continue
        for row in comparison["findings"]:
            check = checks.get(row["id"], {})
            if check.get("passed") is True:
                findings.append({
                    "id": row["id"], **row["finding"],
                    "verified_scope": check["original"]["value"]["verified_scope"],
                })
    return {"type": "VERIFIED_LOCAL_COMPARISONS", "findings": findings}, {row["id"] for row in findings}


def supplement_for(strategies):
    if not strategies:
        return ""
    lines = [SUPPLEMENT_HEADER, ""]
    for row in strategies:
        lines.extend([f"- **{row['title']}**", f"  - 适用条件为{row['applicable_when']}",
                      f"  - {row['instruction']}"])
    return "\n".join(lines) + "\n"


def create_strategy(group, base_skill, feedback, support, gateway, folder, *, proposal_schema=Proposal):
    if group == "Frozen":
        outcome = {"status": "BASELINE"}
    else:
        outcome = gateway.task("evolver", {"decision_skill": base_skill, "feedback": feedback},
                               folder / "call", schema=proposal_schema)
    approved, rejections = [], []
    if outcome["status"] == "COMPLETE":
        proposals = outcome["value"]["strategies"]
        if len(proposals) > PLAN["max_strategies"]:
            rejections.append({"reason": "OVER_STRATEGY_BUDGET"})
            proposals = []
        for i, raw in enumerate(proposals, 1):
            try:
                row = Strategy.model_validate(raw).model_dump(mode="json")
            except ValueError:
                rejections.append({"index": i, "reason": "INVALID_STRATEGY_CONTRACT"})
                continue
            refs = row["supporting_findings"]
            text_fields = [row[k] for k in row.keys() - {"supporting_findings"}]
            if not refs or len(set(refs)) != len(refs) or set(refs) - support:
                rejections.append({"index": i, "reason": "UNBOUND_SUPPORTING_FINDING"})
            elif any(IDENTIFIERS.search(value) for value in text_fields):
                rejections.append({"index": i, "reason": "PATIENT_OR_EXECUTION_IDENTIFIER"})
            else:
                approved.append({"id": f"STR-{group}-{i:02d}", **row})
    supplement = supplement_for(approved)
    full_skill = base_skill + ("\n\n" + supplement if supplement else "")
    diff = "".join(unified_diff(base_skill.splitlines(keepends=True), full_skill.splitlines(keepends=True),
                                fromfile="Frozen/Decision-Skill.md", tofile=f"{group}/Decision-Skill.md"))
    for name, contents in (("Decision-Skill.md", full_skill), ("supplement.md", supplement), ("Decision-Skill.diff", diff)):
        write_text(folder / name, contents)
    result = {
        "group": group, "candidate_status": outcome["status"], "strategies": approved, "rejections": rejections,
        "support_count": len(support), "base_skill_sha256": byte_sha(base_skill.encode()),
        "skill_sha256": byte_sha(full_skill.encode()), "supplement_sha256": byte_sha(supplement.encode()),
        "diff_sha256": byte_sha(diff.encode()), "supplement": supplement,
    }
    if outcome["status"] == "COMPLETE" and "feedback_review" in outcome["value"]:
        result["feedback_review"] = outcome["value"]["feedback_review"]
    freeze_file(folder / "strategy.json", result)
    return result
