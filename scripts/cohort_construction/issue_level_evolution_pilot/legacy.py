"""Rebind archived Comparator outputs and verify the provenance of existing checks."""

import json

from pancreatic_agent.episode_construction.runtime import digest
from scripts.cohort_construction.natural_decision_probe.evidence import NeedsReview
from scripts.cohort_construction.natural_decision_probe.runner import _checked_attempt

from ..pairwise_evolution_pilot.analysis import read_json
from ..pairwise_evolution_pilot.comparison import (
    ComparatorOutput, Direction, Finding, direction_at, mapping, packet, verification_packet,
)
from ..pairwise_evolution_pilot.execution import response_json
from ..pairwise_evolution_pilot.inputs import PLAN
from .study import BINDING_REGRESSION, MODELS, file_sha


def supported_preference(reported, directions):
    """A checked finding must specifically support the proposed winner."""
    return "INDETERMINATE" if reported in Direction and reported not in directions else reported


def archived_checks(historical, finding_id, preference, routes, context):
    folder = historical / "verification" / finding_id
    stored = read_json(folder / "verification.json")
    directions, seals = {}, {}
    if stored["id"] != finding_id:
        raise NeedsReview("TRACK_B_ARCHIVED_FINDING_ID_MISMATCH")
    prompt = (historical / "freeze/verifier.prompt.md").read_text(encoding="utf-8")
    for orientation in ("original", "swapped"):
        check = stored.get(orientation)
        if not check:
            continue
        root = folder / orientation
        request = read_json(root / "request.json")
        data = verification_packet(*context, swapped=orientation == "swapped")
        messages = [{"role": "system", "content": prompt}, {"role": "user", "content": json.dumps(
            data, ensure_ascii=False, separators=(",", ":"),
        )}]
        receipt = _checked_attempt(root, request["request_key"], routes[PLAN["verifier"]], messages)
        if check["status"] == "COMPLETE":
            if receipt["status"] != "COMPLETE" or response_json(receipt["raw_assistant_text"]) != check["value"]:
                raise NeedsReview("TRACK_B_ARCHIVED_VERIFIER_REPLY_MISMATCH")
            directions[orientation] = direction_at(check)
        seals[orientation] = {f"{name}_file_sha256": file_sha(root / f"{name}.json")
                              for name in ("request", "response")}
    passed = (preference in Direction and directions.get("original") == preference and
              {"A_BETTER": "B_BETTER", "B_BETTER": "A_BETTER"}[preference] == directions.get("swapped"))
    if passed != stored["passed"]:
        raise NeedsReview("TRACK_B_ARCHIVED_VERIFIER_DIRECTION_MISMATCH")
    return stored, seals


def import_comparisons(historical, timelines, trajectories, audits, routes):
    seed = read_json(historical / "freeze/blinding-seed.json")["seed"]
    prompt = (historical / "freeze/comparator.prompt.md").read_text(encoding="utf-8")
    all_rows, repaired = [], []
    for patient, timeline in timelines.items():
        cell = timeline.cell
        for i, cp in enumerate(cell.order):
            labels = mapping(seed, f"development/{patient}/{cp}", *MODELS)
            eligible = audits[patient][i]["learning_prefix_eligible"]
            for condition in PLAN["conditions"]:
                folder = historical / "comparisons" / patient / cp / condition
                stored = read_json(folder / "comparison.json")
                request = read_json(folder / "call/request.json")
                data = packet(cell, i, trajectories[patient], labels, condition)
                messages = [{"role": "system", "content": prompt}, {"role": "user", "content": json.dumps(
                    data, ensure_ascii=False, separators=(",", ":"),
                )}]
                receipt = _checked_attempt(folder / "call", request["request_key"], routes[PLAN["comparator"]], messages)
                if stored["blind_mapping"] != labels or stored["status"] != "COMPLETE" or receipt["status"] != "COMPLETE":
                    raise NeedsReview("TRACK_B_ARCHIVED_COMPARISON_SCOPE_MISMATCH")
                raw = ComparatorOutput.model_validate(response_json(receipt["raw_assistant_text"])).model_dump()
                if stored["overall_preference"] != raw["overall_preference"]:
                    raise NeedsReview("TRACK_B_ARCHIVED_OVERALL_REPLY_MISMATCH")
                row = {"patient": patient, "cp": cp, "condition": condition, "blind_mapping": labels,
                       "request_payload_sha256": digest(request["payload"]), "status": "COMPLETE",
                       "reported_preference": raw["overall_preference"], "findings": [],
                       "learning_prefix_eligible": eligible}
                local = []
                for n, (entry, item) in enumerate(zip(stored["findings"], raw["findings"], strict=True), 1):
                    finding_id = f"CF-{condition[0].upper()}-{patient.split('-')[-1]}-{cp}-{n:02}"
                    if finding_id != entry["id"]:
                        raise NeedsReview("TRACK_B_ARCHIVED_LOCAL_ID_MISMATCH")
                    try:
                        finding = Finding.model_validate(item).model_dump(mode="json")
                    except ValueError:
                        row["findings"].append({"id": finding_id, "status": "FORMAT_INVALID"})
                        continue
                    if finding != entry["finding"]:
                        raise NeedsReview("TRACK_B_ARCHIVED_LOCAL_REPLY_MISMATCH")
                    matches = [timeline.bind_quote(i, ref) for ref in finding["evidence"]]
                    binding = [loc for spans in matches for loc in spans] if matches and all(matches) else []
                    old, seals = archived_checks(
                        historical, finding_id, finding["local_preference"], routes,
                        (cell, i, trajectories[patient], labels, condition, finding),
                    )
                    if old["passed"] and not binding:
                        raise NeedsReview("TRACK_B_ARCHIVED_VERIFIED_FINDING_NO_LONGER_BINDS")
                    if entry["status"] == "EVIDENCE_UNBOUND" and binding:
                        repaired.append({"id": finding_id, "evidence_binding": binding,
                                         "prior_status": entry["status"], "semantic_check_passed": old["passed"]})
                    if old["passed"]:
                        local.append(finding["local_preference"])
                    row["findings"].append({
                        "id": finding_id, "finding": finding, "evidence_binding": binding,
                        "old_binding_status": entry["status"], "status": "BOUND" if binding else "EVIDENCE_UNBOUND",
                        "archived_semantic_passed": old["passed"], "archived_check_file_seals": seals,
                        "verified_scope": old.get("original", {}).get("value", {}).get("verified_scope"),
                        "learning_eligible": eligible and old["passed"],
                    })
                row["historical_preference_supported"] = supported_preference(raw["overall_preference"], local)
                row["learning_preference"] = supported_preference(raw["overall_preference"], local if eligible else ())
                all_rows.append(row)
    return all_rows, repaired


def repetitions(comparisons):
    repeated = {}
    for row in comparisons:
        repeated.setdefault((row["patient"], row["cp"], row["request_payload_sha256"]), []).append(row)
    return [
        {"patient": patient, "cp": cp, "identical_payload_sha256": sha, "evaluations": len(rows),
         "reported_preferences": [r["reported_preference"] for r in rows],
         "supported_preferences": [r["historical_preference_supported"] for r in rows],
         "finding_counts": [len(r["findings"]) for r in rows],
         "verified_counts": [sum(f.get("archived_semantic_passed", False) for f in r["findings"]) for r in rows],
         "counts_as_longitudinal_gain": False}
        for (patient, cp, sha), rows in repeated.items() if len(rows) > 1
    ]


def binding_audit(comparisons, repaired):
    original = next(row for entry in comparisons for row in entry["findings"] if row["id"] == BINDING_REGRESSION)
    repair = next((row for row in repaired if row["id"] == BINDING_REGRESSION), None)
    if not repair or original["old_binding_status"] != "EVIDENCE_UNBOUND" or original["archived_semantic_passed"]:
        raise NeedsReview("PEP01_BIND_001_ACTUAL_RECEIPT_REGRESSION")
    return {"issue": "PEP01-BIND-001", "finding": BINDING_REGRESSION,
            "source_receipt_reproduced": True, "repaired": repaired,
            "mechanism": "Adjacent explicitly supplied source intervals join for lookup only.",
            "clinical_validity_changed": False}
