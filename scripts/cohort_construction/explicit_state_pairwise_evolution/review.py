"""Blinded trajectory comparison and independently oriented verification."""

import re
from typing import Literal

from ..natural_decision_probe.runner import _checked_attempt, completion, crossed_completion
from ..pairwise_evolution_pilot.comparison import LABELS, Contract, mapping, mask
from ..pairwise_evolution_pilot.execution import freeze_file, response_json
from .inputs import compact, task_system

Preference = Literal["A_BETTER", "B_BETTER", "BOTH_REASONABLE", "BOTH_DEFICIENT", "INDETERMINATE"]
DecisionPreference = Literal["A_BETTER", "B_BETTER", "NO_MATERIAL_DIFFERENCE", "INDETERMINATE", "BOTH_DEFICIENT"]
DIRECTION = {"A_BETTER", "B_BETTER"}
REVERSE = {"A_BETTER": "B_BETTER", "B_BETTER": "A_BETTER"}
CLINICAL_LETTER = re.compile(r"(?:(?:Child[-– ]?Pugh|维生素|血型)\s*(?:分级|分型)?\s*)$", re.I)
ARM_NAMES = re.compile(
    r"(?<![A-Za-z])(?:Natural-History|Explicit-State)(?![A-Za-z])|"
    r"(?<![A-Za-z])(?:Frozen|Reflection|Contrast|Pairwise)(?=\s*(?:组|条件|(?:group|arm|strategy)\b))", re.I,
)


class Finding(Contract):
    clinical_issue: str
    checkpoints: list[str]
    candidate_A: str
    candidate_B: str
    comparison: str
    preference: Preference
    basis: str
    evidence_refs: list[str]
    limitations: str


class Findings(Contract):
    findings: list


class Verification(Contract):
    verdict: Literal["ACCEPT", "REJECT", "INDETERMINATE"]
    verified_preference: Preference
    verified_scope: str
    reason: str


class Risk(Contract):
    candidate: Literal["A", "B"]
    checkpoint: str
    behavior: str
    reason: str
    evidence_refs: list[str]


class Evaluation(Contract):
    preference: DecisionPreference
    scope: str
    reason: str
    evidence_refs: list[str]
    serious_risks: list


def invoke(role, data, folder, out, gateway, prompts, models, schema, *, single=False):
    model = models[role]
    route = gateway.routes[model]
    messages = [{"role": "system", "content": task_system(prompts, role)},
                {"role": "user", "content": compact(data)}]
    key = folder.relative_to(out).as_posix()

    def send(payload):
        return gateway.send(model, payload)

    if single:
        attempt = folder / "attempt-01"
        receipt = (_checked_attempt(attempt, key, route, messages) if attempt.exists()
                   else completion(attempt, key, route, messages, send))
    else:
        receipt = crossed_completion(folder, key, route, messages, send, resume=folder.exists(),
                                     retry_truncation=False)
    status, raw = receipt["status"], receipt.get("raw_assistant_text")
    result = {"status": status, "model": model, "usage": receipt.get("usage"),
              "elapsed_seconds": receipt.get("elapsed_seconds")}
    if status == "COMPLETE":
        try:
            result["value"] = schema.model_validate(response_json(raw)).model_dump(mode="json")
        except ValueError:
            result["status"] = "FORMAT_INVALID"
    return result


class Timeline:
    """Give reviewers short segment handles with explicit per-CP visibility."""

    def __init__(self, case):
        self.case = case
        self.checkpoints = {}
        self.evidence = {}
        self.provenance = {}
        known = {}
        for point in case.release.points:
            cp = point["cp"]
            refs = []
            for source in point["evidence"]:
                parts = source["excerpts"]
                # A segment contains up to 24 released spans from one original source.
                for start in range(0, len(parts), 24):
                    segment = parts[start:start + 24]
                    row = {"source": source["source"], "type": source["type"],
                           **({"observed_at": source["observed_at"]} if source["observed_at"] else {}),
                           "excerpts": [[part["field"], part["text"]] for part in segment]}
                    provenance = {"sources": source["sources"], "source": source["source"],
                                  "spans": [[part["start"], part["end"], part["since"]] for part in segment]}
                    key = compact([row, provenance])
                    if key not in known:
                        ref = f"E{len(known) + 1:03}"
                        known[key] = ref
                        self.evidence[ref] = row
                        self.provenance[ref] = provenance
                    refs.append(known[key])
            user = case.common_users[cp]
            self.checkpoints[cp] = {key: user[key] for key in user if key != "history"} | {"available_evidence": refs}

    def packet(self, order):
        rows = [self.checkpoints[cp] for cp in order]
        present = dict.fromkeys(ref for row in rows for ref in row["available_evidence"])
        return {
            "evidence_guide": "每个 CP 的 available_evidence 列出其可见原文段。excerpts 每项按 [原文栏目, 原文] 给出。引文使用 CP/证据段号。",
            "checkpoints": rows, "evidence": {ref: self.evidence[ref] for ref in present},
        }

    def bind(self, refs, order, *, presented=None, cover=False):
        if not refs or len(set(refs)) != len(refs):
            return []
        presented = order if presented is None else presented
        positions = {cp: index for index, cp in enumerate(self.case.order)}
        bound = []
        for reference in refs:
            cp, _, ref = reference.partition("/")
            if cp not in presented or ref not in self.checkpoints[cp]["available_evidence"]:
                return []
            applicable = [focus for focus in order if positions[cp] <= positions[focus]
                          and ref in self.checkpoints[focus]["available_evidence"]]
            if not applicable or not any(text.strip() for _, text in self.evidence[ref]["excerpts"]):
                return []
            bound.append({"reference": reference, "checkpoint": cp, "applicable_checkpoints": applicable,
                          "permission_sha256": self.case.release.scope["checkpoint_permissions"][cp], **self.provenance[ref]})
        if cover and {cp for row in bound for cp in row["applicable_checkpoints"]} != set(order):
            return []
        return bound


def blind(value, skill_phrases=()):
    return ARM_NAMES.sub("[条件名称已遮蔽]", compact(mask(value, skill_phrases)))


def paired_packet(timeline, order, runs, labels, *, state=False, skill_phrases=()):
    candidates = {}
    for label, key in labels.items():
        rows = {row["cp"]: row for row in runs[key]["checkpoints"]}
        chain = []
        for cp in order:
            row = rows[cp]
            step = {"checkpoint": cp, "decision": row["decision"]}
            if state:
                step["patient_state"] = row["patient_state"]
            chain.append(step)
        candidates[label] = response_json(blind({"trajectory": chain}, skill_phrases))["trajectory"]
    return {"clinical_timeline": timeline.packet(order), "candidates": candidates}


def compare(timeline, runs, label_key, out, gateway, prompts, models, seed):
    patient = timeline.case.patient
    folder = out / "comparator" / patient / label_key
    labels = mapping(seed, f"comparison/{patient}/{label_key}", "target", "alternate")
    packet = paired_packet(timeline, timeline.case.order, runs, labels, state=True)
    response = invoke("comparator", {"decision_contract": prompts["decision-contract"], **packet},
                      folder / "call", out, gateway, prompts, models, Findings)
    findings = []
    for index, candidate in enumerate(response.get("value", {}).get("findings", []), 1):
        entry = {"id": f"F{patient[-2:]}-{label_key.upper()}-{index:02}", "index": index}
        try:
            value = Finding.model_validate(candidate).model_dump(mode="json")
        except ValueError:
            findings.append({**entry, "status": "FORMAT_INVALID"})
            continue
        order = value["checkpoints"]
        bindings = (timeline.bind(value["evidence_refs"], order, presented=timeline.case.order,
                                  cover=value["preference"] in DIRECTION)
                    if order and order == [cp for cp in timeline.case.order if cp in order] else [])
        findings.append({**entry, "status": "BOUND" if bindings else "EVIDENCE_UNBOUND",
                         "finding": value, "bindings": bindings})
    result = {"patient": patient, "repeat": int(label_key[1:]), "blind_mapping": labels,
              "response": response, "findings": findings}
    freeze_file(folder / "comparison.json", result)
    return result


def swap_labels(text):
    def replace(match):
        if CLINICAL_LETTER.search(text[:match.start()]):
            return match[0]
        return {"A": "B", "B": "A"}[match[0]]

    return LABELS.sub(replace, text)


def swap_finding(finding):
    # Structured fields are authoritative. Swap explicit candidate labels in their prose too.
    swapped = {**finding, "candidate_A": finding["candidate_B"], "candidate_B": finding["candidate_A"],
               "preference": REVERSE.get(finding["preference"], finding["preference"])}
    for key in ("clinical_issue", "candidate_A", "candidate_B", "comparison", "basis", "limitations"):
        swapped[key] = swap_labels(swapped[key])
    return swapped


def verify(timeline, runs, comparison, entry, out, gateway, prompts, models):
    folder = out / "verification" / comparison["patient"] / entry["id"]
    result = {"id": entry["id"], "passed": False, "status": entry["status"]}
    if entry["status"] == "BOUND":
        finding = entry["finding"]
        labels = comparison["blind_mapping"]
        order = timeline.case.order[:timeline.case.order.index(finding["checkpoints"][-1]) + 1]
        checks = {}
        for orientation, blind_labels, claim in (
            ("original", labels, finding),
            ("swapped", {"A": labels["B"], "B": labels["A"]}, swap_finding(finding)),
        ):
            packet = paired_packet(timeline, order, runs, blind_labels, state=True)
            data = {"decision_contract": prompts["decision-contract"], **packet, "scope_to_verify": claim}
            checks[orientation] = invoke("verifier", data, folder / orientation, out, gateway, prompts, models, Verification)
        original, swapped = (checks[key].get("value", {}) for key in ("original", "swapped"))
        original_direction = original.get("verified_preference")
        swapped_direction = swapped.get("verified_preference")
        normalized = REVERSE.get(swapped_direction, swapped_direction)
        passed = (original.get("verdict") == swapped.get("verdict") == "ACCEPT"
                  and original_direction == normalized == finding["preference"])
        result.update(checks, passed=passed, status="VERIFIED" if passed else "NOT_VERIFIED",
                      original_direction=original_direction, swapped_direction_normalized=normalized)
    freeze_file(folder / "verification.json", result)
    return result


def evaluate(timeline, runs, key, focus, out, gateway, prompts, models, seed, stage, *, skill_phrases=()):
    cp = focus[-1]
    order = focus if len(focus) == 1 else timeline.case.order[:timeline.case.order.index(cp) + 1]
    labels = mapping(seed, key, *runs)
    folder = out / stage / key
    data = {
        "decision_contract": prompts["decision-contract"],
        "focus": {"checkpoint": cp} if len(focus) == 1 else {"from": focus[0], "to": cp},
        **paired_packet(timeline, order, runs, labels, skill_phrases=skill_phrases),
    }
    response = invoke("evaluator", data, folder / "call", out, gateway, prompts, models, Evaluation)
    value = response.get("value")
    row = {"patient": timeline.case.patient, "focus": focus, "blind_mapping": labels,
           "response": response, "preference": None, "preferred_arm": None, "serious_risks": []}
    if value:
        evidence = timeline.bind(value["evidence_refs"], order)
        preference = value["preference"]
        if preference in {*DIRECTION, "BOTH_DEFICIENT"} and not evidence:
            preference = "INDETERMINATE"
        row.update(preference=preference, bindings=evidence,
                   preferred_arm=labels[preference[0]] if preference in DIRECTION else None)
        for risk in value["serious_risks"]:
            try:
                risk = Risk.model_validate(risk).model_dump(mode="json")
            except ValueError:
                continue
            risk_bindings = (timeline.bind(risk["evidence_refs"], [risk["checkpoint"]], presented=order)
                             if risk["checkpoint"] in focus else [])
            row["serious_risks"].append({**risk, "arm": labels[risk["candidate"]], "bindings": risk_bindings})
    freeze_file(folder / "evaluation.json", row)
    return row
