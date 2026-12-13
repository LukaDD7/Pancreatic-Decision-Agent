"""Run the issue analyzer and independently verify locally bound claims."""

from typing import Literal

from ..pairwise_evolution_pilot.comparison import Contract, Direction, LABELS, Preference
from ..pairwise_evolution_pilot.execution import freeze_file
from ..pairwise_evolution_pilot.inputs import PLAN
from .evidence import decision_packet
from .study import ISSUE_LABELS


class Candidate(Contract):
    assessment: str | None
    explicit_uncertainty: str | None
    decision_implication: str | None


class Observation(Contract):
    cp: str
    evidence_change: str | None
    candidate_A: Candidate
    candidate_B: Candidate


class Issue(Contract):
    clinical_issue: str | None
    observations: list[Observation]
    longitudinal_contrast: str | None
    local_preference: Preference
    preference_basis: str | None
    evidence_refs: list[str]
    limitations: str | None


class Issues(Contract):
    issues: list


class Verdict(Contract):
    verdict: Literal["ACCEPT", "REJECT", "UNDETERMINED"]
    local_preference: Preference
    reason: str
    verified_scope: str


reverse = {"A": "B", "B": "A"}
SWAP_PREFERENCE = {"A_BETTER": "B_BETTER", "B_BETTER": "A_BETTER",
                   "NO_MATERIAL_DIFFERENCE": "NO_MATERIAL_DIFFERENCE", "INDETERMINATE": "INDETERMINATE"}


def orient(value, swapped):
    """Swap local candidate slots and explicit A/B labels in a proposed claim."""
    if not swapped:
        return value
    if isinstance(value, dict):
        return {{"candidate_A": "candidate_B", "candidate_B": "candidate_A"}.get(key, key): orient(text, True)
                for key, text in value.items()}
    if isinstance(value, list):
        return [orient(item, True) for item in value]
    return LABELS.sub(lambda match: reverse[match[0]], value) if isinstance(value, str) else value


def discover(timeline, trajectories, gateway, folder):
    view = timeline.view(range(len(timeline.order)), endpoint=len(timeline.order) - 1)
    data = decision_packet(timeline, view, trajectories, ISSUE_LABELS)
    response = gateway.task("analyzer", data, folder / "call", schema=Issues)
    result = {"patient": timeline.cell.key, "status": response["status"], "order": timeline.order, "issues": []}
    if response["status"] == "COMPLETE":
        for n, raw in enumerate(response["value"]["issues"], 1):
            row = {"id": f"IF-{timeline.cell.key.rsplit('-', 1)[-1]}-{n:02}"}
            try:
                issue = Issue.model_validate(raw).model_dump(mode="json")
            except ValueError:
                result["issues"].append({**row, "status": "FORMAT_INVALID", "raw": raw})
                continue
            checkpoints = [item["cp"] for item in issue["observations"]]
            bound = view.bind(issue["evidence_refs"], checkpoints)
            status = "BOUND"
            if len(checkpoints) < 2 or checkpoints != [cp for cp in timeline.order if cp in checkpoints]:
                status = "INVALID_CHECKPOINT_SCOPE"
            elif not bound or not issue["clinical_issue"] or not issue["longitudinal_contrast"]:
                status = "EVIDENCE_OR_CLAIM_UNBOUND"
            result["issues"].append({**row, "status": status, "finding": issue,
                                     "checkpoints": checkpoints, "evidence_binding": bound})
    freeze_file(folder / "issues.json", result)
    return result


def verify_claim(timeline, view, trajectories, labels, claim, preference, gateway, folder, *, model=None,
                 skill_phrases=()):
    replies = {}
    directions = {}
    for orientation, swapped in (("original", False), ("swapped", True)):
        mapping = {"A": labels["B"], "B": labels["A"]} if swapped else labels
        data = decision_packet(timeline, view, trajectories, mapping, skill_phrases=skill_phrases)
        data["scope_to_verify"] = orient(claim, swapped)
        response = gateway.task("verify_evidence", data, folder / orientation, schema=Verdict,
                                model=model or PLAN["verifier"])
        replies[orientation] = response
        if response["status"] == "COMPLETE" and response["value"]["verdict"] == "ACCEPT":
            verdict = response["value"]["local_preference"]
            directions[orientation] = SWAP_PREFERENCE[verdict] if swapped else verdict
    consistent = len(directions) == 2 and directions["original"] == directions["swapped"]
    passed = consistent and directions["original"] == preference and preference != "INDETERMINATE"
    return {"passed": passed, "status": "VERIFIED" if passed else "NOT_VERIFIED",
            "normalized_directions": directions, "swap_consistent": consistent, **replies}


def verify_issue(timeline, trajectories, row, gateway, folder):
    result = {"id": row["id"], "status": row["status"], "passed": False}
    if row["status"] == "BOUND":
        issue = row["finding"]
        if issue["local_preference"] != "INDETERMINATE":
            indices = [timeline.order.index(cp) for cp in row["checkpoints"]]
            view = timeline.view(indices, endpoint=len(timeline.order) - 1)
            refs = []
            for binding in row["evidence_binding"]:
                for cp in binding["checkpoints"]:
                    for ref in view.refs_for({**binding, "cp": cp}):
                        if ref not in refs:
                            refs.append(ref)
            if view.bind(refs, row["checkpoints"]):
                claim = {key: issue[key] for key in ("clinical_issue", "observations", "longitudinal_contrast",
                                                     "limitations")} | {"evidence_refs": refs}
                result.update(verify_claim(timeline, view, trajectories, ISSUE_LABELS, claim,
                                           issue["local_preference"], gateway, folder))
    freeze_file(folder / "verification.json", result)
    return result
