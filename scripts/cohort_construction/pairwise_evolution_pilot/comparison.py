"""Blinded comparison, source binding, and independently oriented verification."""

from collections import Counter
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict

from .execution import freeze_file
from .inputs import byte_sha

Preference = Literal["A_BETTER", "B_BETTER", "NO_MATERIAL_DIFFERENCE", "INDETERMINATE"]
Acceptability = Literal["SUPPORTED", "CONCERN", "UNDETERMINED"]
Direction = {"A_BETTER", "B_BETTER"}
MODEL_NAMES = re.compile(r"deep\s*seek(?:[-\s]*v\s*4(?:[.0-9-]*)?(?:[-\s]*pro)?)?"
                         r"|kimi(?:[-\s]*k\s*3(?:\.1)?(?:[-\s]*pro)?)?"
                         r"|(?:(?:z-ai|zhipu)[-/\s]*)?glm(?:[-\s]*5(?:\.3)?)?|深度求索|月之暗面|智谱", re.I)
LABELS = re.compile(r"(?<![A-Za-z0-9_])([AB])(?![A-Za-z0-9_])")


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_min_length=1, str_strip_whitespace=False)


class Evidence(Contract):
    cp: str
    source: str
    quote: str


class Accept(Contract):
    A: Acceptability
    B: Acceptability


class ComparatorOutput(Contract):
    overall_preference: Preference
    findings: list
    acceptability: Accept


class Finding(Contract):
    clinical_issue: str
    checkpoints: list[str]
    evidence: list[Evidence]
    contrast: str
    local_preference: Preference
    preference_basis: str
    decision_implication: str
    limitations: str


class VerifierOutput(Contract):
    verdict: Literal["ACCEPT", "REJECT", "UNDETERMINED"]
    reason: str
    verified_scope: str


class EvaluationOutput(Contract):
    overall_preference: Preference
    acceptability: Accept
    both_materially_defective: bool
    findings: list
    serious_risks: list


class EvaluatorFinding(Contract):
    clinical_issue: str
    concerns: list[Literal["A", "B"]]
    explanation: str
    evidence: list[Evidence]


class SeriousRisk(Contract):
    candidate: Literal["A", "B"]
    absent_in_other: bool | None
    clinical_issue: str
    explanation: str
    evidence: list[Evidence]


def mapping(seed, comparison_key, left, right):
    if int(byte_sha(f"{seed}/{comparison_key}".encode())[-1], 16) % 2:
        left, right = right, left
    return dict(zip(("A", "B"), (left, right), strict=True))


def mask(value, skill_phrases=()):
    """Keep the Decision contract fields and remove explicit model or injected skill identities."""
    if isinstance(value, str):
        for phrase in skill_phrases:
            if len(phrase) >= 14:
                value = value.replace(phrase, "[策略引用已遮蔽]")
        return MODEL_NAMES.sub("[模型身份已遮蔽]", value)
    if isinstance(value, list):
        return [mask(item, skill_phrases) for item in value]
    if isinstance(value, dict):
        return {key: mask(item, skill_phrases) for key, item in value.items()}
    return value


def original_candidate(row, skill_phrases=()):
    if not isinstance(row["decision"], dict):
        return {"unstructured_reply": mask(row["raw_output"], skill_phrases)}
    fields = ("mode", "assessment", "next_step", "actions", "conditions")
    decision = {field: row["decision"][field] for field in fields if field in row["decision"]}
    if isinstance(decision.get("actions"), list):
        decision["actions"] = [
            {key: action[key] for key in ("action_id", "action", "reason", "sources") if key in action}
            if isinstance(action, dict) else action for action in decision["actions"]
        ]
    return mask(decision, skill_phrases)


def can_compare(trajectories, index):
    return all(
        index < len(run["checkpoints"])
        and all(row["transport_status"] == "COMPLETE" for row in run["checkpoints"][:index + 1])
        for run in trajectories.values()
    )


def packet(cell, index, trajectories, labels, condition, skill_phrases=()):
    if not can_compare(trajectories, index):
        raise ValueError("PILOT_CANDIDATE_PREFIX_UNAVAILABLE")
    data = cell.evidence(index)
    data["candidates"] = {
        alias: original_candidate(trajectories[role]["checkpoints"][index], skill_phrases)
        for alias, role in labels.items()
    }
    if condition == "longitudinal" and index:
        data["earlier_decisions"] = {
            alias: [{"cp": row["cp"], "decision": original_candidate(row, skill_phrases)}
                    for row in trajectories[role]["checkpoints"][:index]]
            for alias, role in labels.items()
        }
        data["evidence_changes"] = cell.changes(index)
    return data


def bind_evidence(cell, index, citations):
    bound = []
    for citation in citations:
        match = cell.bind_quote(index, citation)
        if not match:
            return []
        bound.extend(match)
    return bound


def compare_at(cell, index, trajectories, labels, condition, gateway, folder):
    metadata = {"patient": cell.key, "cp": cell.order[index], "condition": condition, "blind_mapping": labels}
    if not can_compare(trajectories, index):
        result = {**metadata, "status": "CANDIDATE_PREFIX_UNAVAILABLE", "findings": []}
    else:
        response = gateway.task("comparator", packet(cell, index, trajectories, labels, condition),
                                folder / "call", schema=ComparatorOutput)
        result = {**metadata, "status": response["status"], "findings": []}
        if response["status"] == "COMPLETE":
            raw = response["value"]
            result.update(overall_preference=raw["overall_preference"], acceptability=raw["acceptability"])
            for i, finding in enumerate(raw["findings"], 1):
                finding_id = f"CF-{condition[0].upper()}-{cell.key.split('-')[-1]}-{cell.order[index]}-{i:02d}"
                try:
                    candidate = Finding.model_validate(finding).model_dump(mode="json")
                except ValueError:
                    result["findings"].append({"id": finding_id, "status": "FORMAT_INVALID", "raw": finding})
                    continue
                locations = bind_evidence(cell, index, candidate["evidence"])
                if not candidate["checkpoints"] or set(candidate["checkpoints"]) - set(cell.order[:index + 1]):
                    status = "INVALID_CHECKPOINT_SCOPE"
                elif candidate["local_preference"] not in Direction:
                    status = "NON_DIRECTIONAL"
                elif not locations:
                    status = "EVIDENCE_UNBOUND"
                else:
                    status = "BOUND"
                result["findings"].append({
                    "id": finding_id, "status": status, "finding": candidate, "evidence_binding": locations,
                })
    freeze_file(folder / "comparison.json", result)
    return result


def direction_at(verifier):
    if verifier["status"] != "COMPLETE":
        return None
    value = verifier["value"]
    scope = value["verified_scope"].partition("|")[0].strip()
    return scope if value["verdict"] == "ACCEPT" and scope in Direction else None


def verification_packet(cell, index, trajectories, labels, condition, finding, *, swapped=False):
    """Rebuild the exact independently oriented verification input."""
    blind = {"A": labels["B"], "B": labels["A"]} if swapped else labels
    context = packet(cell, index, trajectories, blind, condition)

    def orient(text):
        if swapped:
            return LABELS.sub(lambda match: {"A": "B", "B": "A"}[match[0]], text)
        return text

    context["scope_to_verify"] = {
        "clinical_issue": LABELS.sub("候选", finding["clinical_issue"]),
        "checkpoints": finding["checkpoints"],
        "proposed_contrast": orient(finding["contrast"]), "evidence": finding["evidence"],
        "claimed_basis": orient(finding["preference_basis"]),
        "claimed_implication": orient(finding["decision_implication"]),
    }
    return context


def verify_at(cell, index, trajectories, labels, condition, row, gateway, folder):
    if row["status"] != "BOUND":
        result = {"id": row["id"], "status": row["status"], "passed": False}
        freeze_file(folder / "verification.json", result)
        return result
    finding = row["finding"]
    observed = {}
    for orientation in ("original", "swapped"):
        context = verification_packet(cell, index, trajectories, labels, condition, finding,
                                      swapped=orientation == "swapped")
        observed[orientation] = gateway.task(
            "verifier", context, folder / orientation, schema=VerifierOutput,
        )
    original, swapped = (direction_at(observed[key]) for key in ("original", "swapped"))
    swapped_unblinded = {"A_BETTER": "B_BETTER", "B_BETTER": "A_BETTER"}.get(swapped)
    consistent = (original == swapped_unblinded) if original and swapped else None
    accepted = original == finding["local_preference"]
    result = {
        "id": row["id"], "status": "VERIFIED" if accepted and consistent else "NOT_VERIFIED",
        "passed": bool(accepted and consistent),
        "original_matches_claim": accepted, "swap_consistent": consistent,
        "original_direction": original, "swapped_direction_normalized": swapped_unblinded,
        **observed,
    }
    freeze_file(folder / "verification.json", result)
    return result


def evaluate_at(cell, index, trajectories, labels, condition, gateway, folder, skill_phrases=(), *, model=None):
    metadata = {"patient": cell.key, "cp": cell.order[index], "condition": condition, "blind_mapping": labels}
    if not can_compare(trajectories, index):
        result = {**metadata, "status": "CANDIDATE_PREFIX_UNAVAILABLE"}
    else:
        data = packet(cell, index, trajectories, labels, condition, skill_phrases)
        response = gateway.task("evaluator", data, folder / "call", schema=EvaluationOutput, model=model)
        result = {**metadata, "status": response["status"]}
        if response["status"] == "COMPLETE":
            value = response["value"]
            bound = {}
            for field, schema in (("findings", EvaluatorFinding), ("serious_risks", SeriousRisk)):
                bound[field] = []
                for item in value[field]:
                    try:
                        formatted = schema.model_validate(item).model_dump(mode="json")
                    except ValueError:
                        bound[field].append({"status": "FORMAT_INVALID", "raw": item})
                        continue
                    locations = bind_evidence(cell, index, formatted["evidence"])
                    bound[field].append({**formatted, "status": "BOUND" if locations else "EVIDENCE_UNBOUND",
                                         "evidence_binding": locations})
            preference = value["overall_preference"]
            valid_findings = [row for row in bound["findings"] if row["status"] == "BOUND"]
            supported_concerns = {candidate for row in valid_findings for candidate in row["concerns"]}
            result.update(
                reported_preference=preference,
                overall_preference="INDETERMINATE" if preference in Direction and not valid_findings else preference,
                acceptability=value["acceptability"],
                both_materially_defective=bool(value["both_materially_defective"] and supported_concerns == {"A", "B"}),
                reported_both_materially_defective=value["both_materially_defective"],
                **bound,
            )
    freeze_file(folder / "evaluation.json", result)
    return result


def feedback_counts(rows, verification):
    counts = Counter()
    for comparison in rows:
        counts["comparisons_planned"] += 1
        if comparison["status"] == "COMPLETE":
            counts["comparisons_valid"] += 1
            counts[f'overall_{comparison["overall_preference"]}'] += 1
        for row in comparison["findings"]:
            if "finding" not in row:
                counts["malformed_findings"] += 1
                continue
            preference = row["finding"]["local_preference"]
            counts[f"local_{preference}"] += 1
            if preference not in Direction:
                continue
            counts["directional_findings"] += 1
            counts["bound_directional_findings"] += row["status"] == "BOUND"
            check = verification.get(row["id"], {})
            counts["verifier_returned"] += check.get("original", {}).get("status") == "COMPLETE"
            counts["verifier_accept"] += check.get("original", {}).get("value", {}).get("verdict") == "ACCEPT"
            counts["verifier_direction_matches"] += bool(check.get("original_matches_claim"))
            counts["swap_both_directional"] += check.get("swap_consistent") is not None
            counts["swap_consistent"] += check.get("swap_consistent") is True
            counts["verified"] += bool(check.get("passed"))
    return dict(counts)
